"""批量补录背面分数自测：

- 回执分列 补录成功/已有分数/未登记，只给已登记且缺分的背页补分；
- 同批号同内容重发（顺序可变）读回原回执；重启后、他站持写锁时也能读回；
- 同号换内容退回 409，失败批次什么都不落库；
- 校验清单后他人抢先录分：提交事务内权威分类，不覆盖、不重复计；
- 整批原子可见：考试详情只能看到整批提交前或提交后的分数；
- 入参校验：0/121 张、重复扫描号、负分、NaN/Inf、空扫描号。
"""

from __future__ import annotations

import threading
import time

import pytest
from fastapi.testclient import TestClient

from app.db import BatchConflictError, Database
from app.main import create_app


@pytest.fixture()
def client(tmp_path):
    db = Database(str(tmp_path / "test.db"))
    app = create_app(db)
    with TestClient(app) as c:
        c.app_under_test = app
        c.db = db
        yield c


def put_front(client, exam, number, score=None):
    return client.put(f"/exams/{exam}/fronts/{number}", json={"score": score})


def put_candidates(client, exam, scan_id, candidates):
    return client.put(f"/exams/{exam}/backs/{scan_id}/candidates",
                      json={"candidates": candidates})


def put_back_score(client, exam, scan_id, score):
    return client.put(f"/exams/{exam}/backs/{scan_id}/score", json={"score": score})


def put_batch(client, exam, batch_id, items):
    return client.put(
        f"/exams/{exam}/back-score-batches/{batch_id}",
        json={"items": [{"scan_id": s, "score": sc} for s, sc in items]},
    )


def screen(client, exam, passline=60):
    return client.get(f"/exams/{exam}/screening", params={"passline": passline})


def results_by_number(payload):
    return {r["exam_number"]: r for r in payload["results"]}


def backs_score_map(client, exam):
    data = client.get(f"/exams/{exam}").json()
    return {b["scan_id"]: b["score"] for b in data["backs"]}


# ---------- 基本批量补录 ----------

def test_batch_fill_receipt_and_visibility(client):
    exam = "batch-basic"
    put_front(client, exam, "A01", 45)
    put_front(client, exam, "A02", 45)
    put_front(client, exam, "A03", 30)
    put_candidates(client, exam, "S01", ["A01"])
    put_candidates(client, exam, "S02", ["A02"])
    put_candidates(client, exam, "S03", ["A03"])
    put_back_score(client, exam, "S02", 8)    # S02 已有分数；S01/S03 缺分；S04 未登记

    r = put_batch(client, exam, "B1",
                  [("S01", 20), ("S02", 99), ("S03", 25), ("S04", 15)])
    assert r.status_code == 200
    body = r.json()
    assert body["exam_id"] == exam and body["batch_id"] == "B1"
    assert body["replayed"] is False
    assert body["filled"] == ["S01", "S03"]        # 补录成功
    assert body["already_scored"] == ["S02"]       # 已有分数，不覆盖
    assert body["unregistered"] == ["S04"]         # 未登记

    # 考试详情看到整批提交后的分数：S02 仍是人工录的 8，S04 不存在
    assert backs_score_map(client, exam) == {"S01": 20, "S02": 8, "S03": 25}

    # 补考筛查同样按整批提交后的分数判定
    res = results_by_number(screen(client, exam).json())
    assert res["A01"]["verdict"] == "passed"   # 45+20=65
    assert res["A02"]["verdict"] == "makeup"   # 45+8=53
    assert res["A03"]["verdict"] == "makeup"   # 30+25=55


def test_batch_on_exam_without_backs_all_unregistered(client):
    r = put_batch(client, "no-backs", "B1", [("X2", 20), ("X1", 10)])
    assert r.status_code == 200
    body = r.json()
    assert body["filled"] == [] and body["already_scored"] == []
    assert body["unregistered"] == ["X1", "X2"]
    # 重发（顺序打乱）读回同一回执
    r2 = put_batch(client, "no-backs", "B1", [("X1", 10), ("X2", 20)])
    assert r2.json()["replayed"] is True
    assert r2.json()["unregistered"] == ["X1", "X2"]


def test_exactly_120_items_accepted(client):
    exam = "full120"
    for i in range(120):
        client.db.upsert_back_score(exam, f"S{i:03d}", None)   # 登记缺分背页
    r = put_batch(client, exam, "B1", [(f"S{i:03d}", i % 50) for i in range(120)])
    assert r.status_code == 200
    assert len(r.json()["filled"]) == 120


# ---------- 幂等：重发读回原回执 ----------

def test_resend_same_content_replays_original_receipt(client):
    exam = "replay"
    for s in ("S1", "S2", "S3"):
        client.db.upsert_back_score(exam, s, None)
    r1 = put_batch(client, exam, "B1", [("S1", 11), ("S2", 22), ("S3", 33)])
    assert r1.status_code == 200 and r1.json()["replayed"] is False

    # 首次提交后人工更正 S1：重放不得重新套用批内旧分
    put_back_score(client, exam, "S1", 55)

    # 顺序打乱重发 -> 读回原回执
    r2 = put_batch(client, exam, "B1", [("S3", 33), ("S1", 11), ("S2", 22)])
    assert r2.status_code == 200
    b1, b2 = r1.json(), r2.json()
    assert b2["replayed"] is True
    for key in ("filled", "already_scored", "unregistered"):
        assert b2[key] == b1[key]
    # 重放不重写分数：人工更正保留，其余仍是批内分数
    assert backs_score_map(client, exam) == {"S1": 55, "S2": 22, "S3": 33}

    # GET 也能读回同一回执；未知批号 404
    g = client.get(f"/exams/{exam}/back-score-batches/B1")
    assert g.status_code == 200 and g.json()["filled"] == b1["filled"]
    assert client.get(f"/exams/{exam}/back-score-batches/nope").status_code == 404


def test_replay_after_restart(tmp_path):
    path = str(tmp_path / "restart.db")
    with TestClient(create_app(Database(path))) as c1:
        c1.put("/exams/ex/backs/S1/score", json={"score": None})
        r1 = put_batch(c1, "ex", "B1", [("S1", 12)])
        assert r1.json()["replayed"] is False
    # 模拟重启：同一数据库文件重新建库、建应用
    with TestClient(create_app(Database(path))) as c2:
        r2 = put_batch(c2, "ex", "B1", [("S1", 12)])
        assert r2.status_code == 200 and r2.json()["replayed"] is True
        # 读回的是原回执（仍记录当初补录成功，而非"已有分数"）
        assert r2.json()["filled"] == r1.json()["filled"] == ["S1"]
        g = c2.get("/exams/ex/back-score-batches/B1")
        assert g.status_code == 200 and g.json()["filled"] == ["S1"]


def test_same_batch_id_different_content_rejected(client):
    exam = "conflict-id"
    for s in ("S1", "S2"):
        client.db.upsert_back_score(exam, s, None)
    assert put_batch(client, exam, "B1", [("S1", 10)]).status_code == 200
    # 同号换分数 / 同号换扫描号：都退回 409
    assert put_batch(client, exam, "B1", [("S1", 99)]).status_code == 409
    assert put_batch(client, exam, "B1", [("S2", 10)]).status_code == 409
    # 被拒批次不落库：S2 仍缺分，S1 仍是 10
    assert backs_score_map(client, exam) == {"S1": 10, "S2": None}
    # 原内容重发仍读回原回执
    r = put_batch(client, exam, "B1", [("S1", 10)])
    assert r.status_code == 200 and r.json()["replayed"] is True


def test_failed_batch_leaves_no_partial_writes(tmp_path):
    db = Database(str(tmp_path / "t.db"))
    db.upsert_back_score("ex", "S1", None)
    db.upsert_back_score("ex", "S2", None)
    receipt, replayed = db.apply_back_score_batch("ex", "B1", [("S1", 10.0)])
    assert receipt["filled"] == ["S1"] and replayed is False
    # 同号换内容：整批退回，S2 的 20 分不得落库
    with pytest.raises(BatchConflictError):
        db.apply_back_score_batch("ex", "B1", [("S1", 10.0), ("S2", 20.0)])
    with db.read_snapshot("ex") as snap:
        assert snap["backs"]["S1"]["score"] == 10
        assert snap["backs"]["S2"]["score"] is None


def test_batch_forgotten_with_exam(client):
    exam = "bye"
    client.db.upsert_back_score(exam, "S1", None)
    assert put_batch(client, exam, "B1", [("S1", 10)]).json()["filled"] == ["S1"]
    assert client.delete(f"/exams/{exam}").status_code == 200
    assert client.get(f"/exams/{exam}/back-score-batches/B1").status_code == 404
    # 清空后同批号同内容按新批处理；背页已随考试清空 -> 全部未登记
    r = put_batch(client, exam, "B1", [("S1", 10)])
    assert r.json()["replayed"] is False
    assert r.json()["unregistered"] == ["S1"]


# ---------- 并发与事务 ----------

def test_manual_score_between_validation_and_commit_is_not_overwritten(client):
    exam = "race"
    for s in ("S1", "S2", "S3"):
        client.db.upsert_back_score(exam, s, None)

    def hook():
        # 校验清单之后、提交事务之前：另一工位人工抢先给 S2 录分（照常入库）
        client.db.upsert_back_score(exam, "S2", 77)

    client.app_under_test.state.batch_before_commit_hook = hook
    try:
        r = put_batch(client, exam, "B1", [("S1", 10), ("S2", 20), ("S3", 30)])
    finally:
        client.app_under_test.state.batch_before_commit_hook = None
    assert r.status_code == 200
    body = r.json()
    # 提交事务内权威分类：被抢先录入的 S2 归为已有分数，不覆盖、不重复计
    assert body["filled"] == ["S1", "S3"]
    assert body["already_scored"] == ["S2"]
    assert body["unregistered"] == []
    assert backs_score_map(client, exam) == {"S1": 10, "S2": 77, "S3": 30}


def test_replay_and_reads_while_write_lock_held(client):
    exam = "locked"
    client.db.upsert_back_score(exam, "S1", None)
    r1 = put_batch(client, exam, "B1", [("S1", 42)])
    assert r1.json()["filled"] == ["S1"]

    # 另一工位持有写锁（未提交）
    lock_conn = client.db._connect()
    lock_conn.execute("BEGIN IMMEDIATE")
    lock_conn.execute("INSERT OR IGNORE INTO exams(exam_id) VALUES ('lock-holder')")
    try:
        # 持写锁期间：同批号同内容重发直接读回原回执
        r2 = put_batch(client, exam, "B1", [("S1", 42)])
        assert r2.status_code == 200 and r2.json()["replayed"] is True
        assert r2.json()["filled"] == ["S1"]
        # 只读接口同样可用：批次回执、考试详情、补考筛查
        assert client.get(f"/exams/{exam}/back-score-batches/B1").status_code == 200
        overview = client.get(f"/exams/{exam}")
        assert overview.status_code == 200
        assert {b["scan_id"]: b["score"] for b in overview.json()["backs"]} == {"S1": 42}
        assert screen(client, exam).status_code == 200
    finally:
        lock_conn.rollback()
        lock_conn.close()


def test_concurrent_same_batch_same_content(client):
    exam = "conc-same"
    for s in ("S1", "S2"):
        client.db.upsert_back_score(exam, s, None)
    barrier = threading.Barrier(2)
    results = []

    def send():
        barrier.wait()
        results.append(put_batch(client, exam, "B1", [("S1", 1), ("S2", 2)]))

    threads = [threading.Thread(target=send) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert [r.status_code for r in results] == [200, 200]
    bodies = [r.json() for r in results]
    # 回执一致；恰好一个是最初提交、另一个是读回
    assert sorted(b["replayed"] for b in bodies) == [False, True]
    for key in ("filled", "already_scored", "unregistered"):
        assert bodies[0][key] == bodies[1][key]
    assert backs_score_map(client, exam) == {"S1": 1, "S2": 2}


def test_concurrent_same_batch_different_content(client):
    exam = "conc-diff"
    for s in ("S1", "S2"):
        client.db.upsert_back_score(exam, s, None)
    barrier = threading.Barrier(2)
    results = {}

    def send(name, items):
        barrier.wait()
        results[name] = put_batch(client, exam, "B1", items)

    t1 = threading.Thread(target=send, args=("a", [("S1", 1)]))
    t2 = threading.Thread(target=send, args=("b", [("S2", 2)]))
    t1.start(); t2.start(); t1.join(10); t2.join(10)
    assert not t1.is_alive() and not t2.is_alive()
    # 一个成交、一个退回；只有成交批的分数落库
    assert sorted(r.status_code for r in results.values()) == [200, 409]
    winner = "a" if results["a"].status_code == 200 else "b"
    expected = {"S1": 1, "S2": None} if winner == "a" else {"S1": None, "S2": 2}
    assert backs_score_map(client, exam) == expected


def test_overview_sees_only_whole_batches(client):
    exam = "atomic"
    n_batches, per_batch = 5, 10
    batches = [[f"B{b}S{i:02d}" for i in range(per_batch)] for b in range(n_batches)]
    for batch in batches:
        for s in batch:
            client.db.upsert_back_score(exam, s, None)

    done = threading.Event()
    violations = []

    def reader():
        # 提交期间反复读考试详情：已录分背页数只能是整批的倍数
        while not done.is_set():
            data = client.get(f"/exams/{exam}").json()
            scored = sum(1 for b in data["backs"] if b["score"] is not None)
            if scored % per_batch != 0:
                violations.append(scored)

    def writer():
        for b, batch in enumerate(batches):
            client.db.apply_back_score_batch(
                exam, f"batch-{b}", [(s, 30.0) for s in batch])
            time.sleep(0.005)
        done.set()

    t_r = threading.Thread(target=reader)
    t_w = threading.Thread(target=writer)
    t_r.start(); t_w.start()
    t_w.join(30); done.set(); t_r.join(30)
    assert not t_w.is_alive()
    assert violations == []
    final = client.get(f"/exams/{exam}").json()
    assert sum(1 for b in final["backs"] if b["score"] is not None) == n_batches * per_batch


# ---------- 入参校验 ----------

def test_batch_request_validation(client):
    exam = "val"
    url = f"/exams/{exam}/back-score-batches/B1"
    # 0 张 / 121 张
    assert client.put(url, json={"items": []}).status_code == 422
    items = [{"scan_id": f"S{i:03d}", "score": 1} for i in range(121)]
    assert client.put(url, json={"items": items}).status_code == 422
    # 重复扫描号
    dup = [{"scan_id": "S1", "score": 1}, {"scan_id": "S1", "score": 2}]
    assert client.put(url, json={"items": dup}).status_code == 422
    # 空扫描号
    assert client.put(url, json={"items": [{"scan_id": "", "score": 1}]}).status_code == 422
    # 负分
    assert client.put(url, json={"items": [{"scan_id": "S1", "score": -1}]}).status_code == 422
    # NaN / Infinity（非有限数）
    for bad in ("NaN", "Infinity", "-Infinity"):
        r = client.put(url, content='{"items": [{"scan_id": "S1", "score": %s}]}' % bad,
                       headers={"Content-Type": "application/json"})
        assert r.status_code == 422, bad
    # 校验失败不产生任何数据
    assert client.get(f"/exams/{exam}").status_code == 404


def test_single_score_endpoints_reject_non_finite(client):
    # 单笔录分同样只收非负有限分数
    for bad in ("NaN", "Infinity", "-Infinity"):
        r = client.put("/exams/inf1/fronts/A01", content='{"score": %s}' % bad,
                       headers={"Content-Type": "application/json"})
        assert r.status_code == 422, bad
        r = client.put("/exams/inf1/backs/S1/score", content='{"score": %s}' % bad,
                       headers={"Content-Type": "application/json"})
        assert r.status_code == 422, bad
