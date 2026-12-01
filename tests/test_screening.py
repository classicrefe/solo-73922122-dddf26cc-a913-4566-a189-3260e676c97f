"""补考筛查服务自测：

- 配对有歧义时的结论与证据背页；
- 候选更正后的再次筛查；
- 缺分（待录页）、冲突、容量与入参校验；
- 查询快照隔离：推算期间的更正/录分照常入库但不影响本次结果；
- 与暴力枚举全部完美匹配的结果对拍（随机小图）。
"""

from __future__ import annotations

import itertools
import random
import threading

import pytest
from fastapi.testclient import TestClient

from app.db import Database
from app.main import create_app
from app.screening import compute_screening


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


def screen(client, exam, passline=60):
    return client.get(f"/exams/{exam}/screening", params={"passline": passline})


def results_by_number(payload):
    return {r["exam_number"]: r for r in payload["results"]}


# ---------- 基本判定 ----------

def test_passed_and_makeup_forced_matching(client):
    put_front(client, "e1", "A01", 45)
    put_front(client, "e1", "A02", 30)
    put_candidates(client, "e1", "S1", ["A01"])
    put_candidates(client, "e1", "S2", ["A02"])
    put_back_score(client, "e1", "S1", 20)   # A01: 45+20=65 及格
    put_back_score(client, "e1", "S2", 25)   # A02: 30+25=55 不及格

    payload = screen(client, "e1").json()
    assert payload["status"] == "ok"
    assert payload["summary"] == {"total": 2, "passed": 1, "makeup": 1,
                                  "ambiguous": 0, "pending": 0}
    res = results_by_number(payload)
    assert res["A01"]["verdict"] == "passed"
    assert res["A01"]["totals_by_scan_id"] == {"S1": 65}
    assert res["A02"]["verdict"] == "makeup"
    assert res["A02"]["totals_by_scan_id"] == {"S2": 55}


def test_ambiguous_matching_gives_both_evidence_pages(client):
    # A01/A02 都可能配到 S1 或 S2：一个配法及格、另一个不及格
    put_front(client, "e2", "A01", 45)
    put_front(client, "e2", "A02", 45)
    put_candidates(client, "e2", "S1", ["A01", "A02"])
    put_candidates(client, "e2", "S2", ["A01", "A02"])
    put_back_score(client, "e2", "S1", 20)   # 配到 S1 -> 65 及格
    put_back_score(client, "e2", "S2", 8)    # 配到 S2 -> 53 不及格

    payload = screen(client, "e2").json()
    assert payload["status"] == "ok"
    assert payload["summary"]["ambiguous"] == 2
    for number in ("A01", "A02"):
        r = results_by_number(payload)[number]
        assert r["verdict"] == "ambiguous"
        assert r["pass_evidence_scan_id"] == "S1"   # 能得出及格结论的背页
        assert r["fail_evidence_scan_id"] == "S2"   # 能得出不及格结论的背页
        assert r["totals_by_scan_id"] == {"S1": 65, "S2": 53}


def test_pending_lists_only_unscored_pages(client):
    put_front(client, "e3", "A01", 45)
    put_front(client, "e3", "A02", 45)
    put_candidates(client, "e3", "S1", ["A01", "A02"])
    put_candidates(client, "e3", "S2", ["A01", "A02"])
    put_back_score(client, "e3", "S1", 20)
    # S2 未录分 -> 两个考号都只能列待录页
    payload = screen(client, "e3").json()
    assert payload["summary"]["pending"] == 2
    for number in ("A01", "A02"):
        r = results_by_number(payload)[number]
        assert r["verdict"] == "pending"
        assert r["pending_scan_ids"] == ["S2"]
        assert r["front_score_missing"] is False
        assert "totals_by_scan_id" not in r


def test_pending_when_front_score_missing(client):
    put_front(client, "e3b", "A01")          # 只登记，未录分
    put_front(client, "e3b", "A02", 40)
    put_candidates(client, "e3b", "S1", ["A01"])
    put_candidates(client, "e3b", "S2", ["A02"])
    put_back_score(client, "e3b", "S1", 30)
    put_back_score(client, "e3b", "S2", 30)
    payload = screen(client, "e3b").json()
    res = results_by_number(payload)
    assert res["A01"]["verdict"] == "pending"
    assert res["A01"]["front_score_missing"] is True
    assert res["A01"]["pending_scan_ids"] == []
    assert res["A02"]["verdict"] == "passed"   # 40+30=70


# ---------- 冲突 ----------

def test_conflict_when_counts_differ_and_scores_are_kept(client):
    put_front(client, "e4", "A01", 50)
    put_front(client, "e4", "A02", 50)
    put_candidates(client, "e4", "S1", ["A01", "A02"])
    put_back_score(client, "e4", "S1", 10)

    payload = screen(client, "e4").json()
    assert payload["status"] == "conflict"
    assert payload["conflict"]["reason"] == "front_back_count_mismatch"
    assert payload["conflict"]["front_count"] == 2
    assert payload["conflict"]["back_count"] == 1

    # 已录分照留
    overview = client.get("/exams/e4").json()
    assert {f["exam_number"]: f["score"] for f in overview["fronts"]} == {
        "A01": 50, "A02": 50}
    assert overview["backs"][0]["score"] == 10


def test_conflict_when_no_complete_matching(client):
    put_front(client, "e5", "A01", 50)
    put_front(client, "e5", "A02", 50)
    put_candidates(client, "e5", "S1", ["A01"])
    put_candidates(client, "e5", "S2", ["A01"])   # 两张背页都只认 A01
    put_back_score(client, "e5", "S1", 10)
    put_back_score(client, "e5", "S2", 10)

    payload = screen(client, "e5").json()
    assert payload["status"] == "conflict"
    conflict = payload["conflict"]
    assert conflict["reason"] == "no_complete_matching"
    assert conflict["matched_pairs"] == 1
    assert conflict["unmatched_exam_numbers"] == ["A02"]
    assert len(conflict["unmatched_scan_ids"]) == 1


# ---------- 更正 ----------

def test_candidate_correction_changes_verdicts(client):
    put_front(client, "e6", "A01", 45)
    put_front(client, "e6", "A02", 45)
    put_candidates(client, "e6", "S1", ["A01", "A02"])
    put_candidates(client, "e6", "S2", ["A01", "A02"])
    put_back_score(client, "e6", "S1", 20)
    put_back_score(client, "e6", "S2", 8)
    before = screen(client, "e6").json()
    assert before["summary"]["ambiguous"] == 2

    # 教务员查原卷后更正：S2 其实只可能是 A02
    resp = put_candidates(client, "e6", "S2", ["A02"])
    assert resp.status_code == 200
    after = screen(client, "e6").json()
    res = results_by_number(after)
    assert res["A01"]["verdict"] == "passed"   # 45+20=65
    assert res["A02"]["verdict"] == "makeup"   # 45+8=53
    assert after["summary"] == {"total": 2, "passed": 1, "makeup": 1,
                                "ambiguous": 0, "pending": 0}


def test_score_correction(client):
    put_front(client, "e7", "A01", 40)
    put_candidates(client, "e7", "S1", ["A01"])
    put_back_score(client, "e7", "S1", 10)
    assert results_by_number(screen(client, "e7").json())["A01"]["verdict"] == "makeup"
    put_back_score(client, "e7", "S1", 25)     # 更正背页分数
    assert results_by_number(screen(client, "e7").json())["A01"]["verdict"] == "passed"


# ---------- 快照隔离 ----------

def test_screening_uses_snapshot_while_writes_still_lands(client):
    put_front(client, "e8", "A01", 45)
    put_front(client, "e8", "A02", 45)
    put_candidates(client, "e8", "S1", ["A01", "A02"])
    put_candidates(client, "e8", "S2", ["A01", "A02"])
    put_back_score(client, "e8", "S1", 20)
    put_back_score(client, "e8", "S2", 8)

    entered = threading.Event()
    release = threading.Event()
    write_error = []

    def hook():
        # 快照已取走、推算尚未开始：此时另一连接照常更正候选并录分
        entered.set()
        assert release.wait(10)

    client.app_under_test.state.after_snapshot_hook = hook

    outcome = {}

    def run_screening():
        outcome["resp"] = screen(client, "e8")

    t = threading.Thread(target=run_screening)
    t.start()
    assert entered.wait(10)
    try:
        # 推算期间：更正候选 + 改分，必须照常入库（WAL 下写不被读快照阻塞）
        r1 = put_candidates(client, "e8", "S2", ["A02"])
        r2 = put_back_score(client, "e8", "S2", 25)
        if r1.status_code != 200 or r2.status_code != 200:
            write_error.append((r1.status_code, r2.status_code))
    finally:
        release.set()
        t.join(10)

    assert not t.is_alive()
    assert write_error == []

    # 本次查询仍使用开始时的旧快照：两个考号都是歧义结论
    payload = outcome["resp"].json()
    assert payload["summary"]["ambiguous"] == 2

    # 但更正已经入库：再次查询按新数据判定
    followup = screen(client, "e8").json()
    res = results_by_number(followup)
    assert res["A01"]["verdict"] == "passed"   # 45+20=65
    assert res["A02"]["verdict"] == "passed"   # 45+25=70
    client.app_under_test.state.after_snapshot_hook = None


def test_database_is_in_wal_mode(client):
    row = client.db._connect().execute("PRAGMA journal_mode").fetchone()
    assert row[0] == "wal"


# ---------- 容量与入参校验 ----------

def test_capacity_limits(client):
    for i in range(120):
        assert put_front(client, "e9", f"F{i:03d}").status_code == 200
    resp = put_front(client, "e9", "F120")
    assert resp.status_code == 409

    put_front(client, "e9b", "ONLY")
    for i in range(120):
        assert put_candidates(client, "e9b", f"B{i:03d}", ["ONLY"]).status_code == 200
    resp = put_candidates(client, "e9b", "B120", ["ONLY"])
    assert resp.status_code == 409


def test_candidates_validation(client):
    put_front(client, "e10", "A01")
    # 超过 8 个候选
    resp = put_candidates(client, "e10", "S1",
                          ["A01"] * 0 + [f"X{i}" for i in range(9)])
    assert resp.status_code == 422
    # 重复候选
    resp = put_candidates(client, "e10", "S1", ["A01", "A01"])
    assert resp.status_code == 422
    # 未登记的候选考号
    resp = put_candidates(client, "e10", "S1", ["A02"])
    assert resp.status_code == 422
    assert "A02" in resp.json()["detail"]


def test_unknown_exam_and_delete(client):
    assert screen(client, "nope").status_code == 404
    assert client.get("/exams/nope").status_code == 404
    put_front(client, "e11", "A01", 1)
    assert client.delete("/exams/e11").status_code == 200
    assert client.get("/exams/e11").status_code == 404


# ---------- 与暴力枚举对拍 ----------

def _brute_force_verdicts(fronts, backs, passline):
    """枚举全部完美匹配，逐考号给出期望结论；无完整配法返回 None。"""
    front_numbers = sorted(fronts)
    scan_ids = sorted(backs)
    n = len(front_numbers)
    if n != len(scan_ids):
        return None
    possible = {f: set() for f in front_numbers}
    found = False
    for perm in itertools.permutations(range(n)):
        ok = True
        for i, f in enumerate(front_numbers):
            if f not in backs[scan_ids[perm[i]]]["candidates"]:
                ok = False
                break
        if not ok:
            continue
        found = True
        for i, f in enumerate(front_numbers):
            possible[f].add(scan_ids[perm[i]])
    if not found:
        return None
    verdicts = {}
    for f in front_numbers:
        cand = possible[f]
        if fronts[f] is None or any(backs[b]["score"] is None for b in cand):
            verdicts[f] = ("pending", cand)
            continue
        totals = {b: fronts[f] + backs[b]["score"] for b in cand}
        if all(t >= passline for t in totals.values()):
            verdicts[f] = ("passed", cand)
        elif all(t < passline for t in totals.values()):
            verdicts[f] = ("makeup", cand)
        else:
            verdicts[f] = ("ambiguous", cand)
    return verdicts


def test_against_brute_force_random_instances():
    rng = random.Random(20261201)
    for case in range(300):
        n = rng.randint(1, 5)
        fronts = {f"F{i}": rng.choice([None, rng.randint(0, 50)]) for i in range(n)}
        backs = {}
        for j in range(n):
            k = rng.randint(1, min(3, n))
            cands = rng.sample([f"F{i}" for i in range(n)], k)
            backs[f"B{j}"] = {"score": rng.choice([None, rng.randint(0, 50)]),
                              "candidates": cands}
        snapshot = {"exam_id": "rand", "fronts": fronts, "backs": backs}
        passline = rng.choice([40, 50, 60])
        got = compute_screening(snapshot, passline)
        expected = _brute_force_verdicts(fronts, backs, passline)
        if expected is None:
            assert got["status"] == "conflict", f"case {case}: 应为冲突"
            continue
        assert got["status"] == "ok", f"case {case}: 应有完整配法"
        by_number = {r["exam_number"]: r for r in got["results"]}
        for f, (verdict, cand) in expected.items():
            r = by_number[f]
            assert r["verdict"] == verdict, f"case {case} {f}: {r['verdict']} != {verdict}"
            assert set(r["possible_scan_ids"]) == cand, f"case {case} {f}: 可配背页不符"
            if verdict == "ambiguous":
                pe = r["pass_evidence_scan_id"]
                fe = r["fail_evidence_scan_id"]
                assert pe in cand and fe in cand
                assert fronts[f] + backs[pe]["score"] >= passline
                assert fronts[f] + backs[fe]["score"] < passline
