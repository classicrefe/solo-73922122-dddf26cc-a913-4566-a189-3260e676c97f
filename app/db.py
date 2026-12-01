"""SQLite 持久层。

要点：
- WAL 模式 + busy_timeout：查询（读事务）进行中，更正与录分（写事务）照常入库；
- 筛查查询在同一个读事务里取走全部候选与分数，得到查询开始时刻的一致性快照，
  该读事务一直持有到推算结束，期间并发写入不影响快照内容；
- 写操作一律 BEGIN IMMEDIATE，容量检查与插入对并发写互斥。
"""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager

MAX_FRONTS = 120      # 每场考试至多 120 个正面考号
MAX_BACKS = 120       # 等量（至多 120 个）背面扫描编号
MAX_CANDIDATES = 8    # 每张背面至多 8 个候选考号

SCHEMA = """
CREATE TABLE IF NOT EXISTS exams (
    exam_id    TEXT PRIMARY KEY,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
CREATE TABLE IF NOT EXISTS fronts (
    exam_id     TEXT NOT NULL REFERENCES exams(exam_id) ON DELETE CASCADE,
    exam_number TEXT NOT NULL,
    score       REAL,
    updated_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    PRIMARY KEY (exam_id, exam_number)
);
CREATE TABLE IF NOT EXISTS backs (
    exam_id    TEXT NOT NULL REFERENCES exams(exam_id) ON DELETE CASCADE,
    scan_id    TEXT NOT NULL,
    score      REAL,
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    PRIMARY KEY (exam_id, scan_id)
);
CREATE TABLE IF NOT EXISTS candidates (
    exam_id     TEXT NOT NULL,
    scan_id     TEXT NOT NULL,
    exam_number TEXT NOT NULL,
    PRIMARY KEY (exam_id, scan_id, exam_number),
    FOREIGN KEY (exam_id, scan_id)     REFERENCES backs(exam_id, scan_id)     ON DELETE CASCADE,
    FOREIGN KEY (exam_id, exam_number) REFERENCES fronts(exam_id, exam_number) ON DELETE CASCADE
);
"""

_NOW = "strftime('%Y-%m-%dT%H:%M:%fZ','now')"


class CapacityError(Exception):
    """超过 120 个考号 / 120 个扫描编号上限。"""


class UnknownCandidateError(Exception):
    """候选考号不在已登记的正面考号之中。"""

    def __init__(self, unknown: list[str]):
        super().__init__(", ".join(unknown))
        self.unknown = unknown


class Database:
    def __init__(self, path: str):
        self.path = path
        directory = os.path.dirname(os.path.abspath(path))
        os.makedirs(directory, exist_ok=True)
        conn = self._connect()
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(SCHEMA)
            conn.commit()
        finally:
            conn.close()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=30.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=30000")
        return conn

    # ---------- 写操作 ----------

    def upsert_front(self, exam_id: str, exam_number: str, score: float | None) -> None:
        """登记/更新正面考号及其分数（score=None 表示只登记、暂不录分）。"""
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("INSERT OR IGNORE INTO exams(exam_id) VALUES (?)", (exam_id,))
            row = conn.execute(
                "SELECT 1 FROM fronts WHERE exam_id=? AND exam_number=?",
                (exam_id, exam_number),
            ).fetchone()
            if row is None:
                cnt = conn.execute(
                    "SELECT COUNT(*) AS c FROM fronts WHERE exam_id=?", (exam_id,)
                ).fetchone()["c"]
                if cnt >= MAX_FRONTS:
                    raise CapacityError(f"每场考试至多 {MAX_FRONTS} 个正面考号")
                conn.execute(
                    "INSERT INTO fronts(exam_id, exam_number, score) VALUES (?,?,?)",
                    (exam_id, exam_number, score),
                )
            else:
                conn.execute(
                    f"UPDATE fronts SET score=?, updated_at={_NOW} "
                    "WHERE exam_id=? AND exam_number=?",
                    (score, exam_id, exam_number),
                )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def upsert_back_score(self, exam_id: str, scan_id: str, score: float | None) -> None:
        """按扫描编号给背面录分（背面尚未登记时先登记）。"""
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("INSERT OR IGNORE INTO exams(exam_id) VALUES (?)", (exam_id,))
            self._ensure_back(conn, exam_id, scan_id)
            conn.execute(
                f"UPDATE backs SET score=?, updated_at={_NOW} "
                "WHERE exam_id=? AND scan_id=?",
                (score, exam_id, scan_id),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def replace_candidates(self, exam_id: str, scan_id: str, candidates: list[str]) -> None:
        """整体替换一张背面的候选考号（填错可改，重复提交以最后一次为准）。"""
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("INSERT OR IGNORE INTO exams(exam_id) VALUES (?)", (exam_id,))
            self._ensure_back(conn, exam_id, scan_id)
            unknown = [
                c for c in candidates
                if conn.execute(
                    "SELECT 1 FROM fronts WHERE exam_id=? AND exam_number=?",
                    (exam_id, c),
                ).fetchone() is None
            ]
            if unknown:
                raise UnknownCandidateError(unknown)
            conn.execute(
                "DELETE FROM candidates WHERE exam_id=? AND scan_id=?", (exam_id, scan_id)
            )
            conn.executemany(
                "INSERT INTO candidates(exam_id, scan_id, exam_number) VALUES (?,?,?)",
                [(exam_id, scan_id, c) for c in candidates],
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    @staticmethod
    def _ensure_back(conn: sqlite3.Connection, exam_id: str, scan_id: str) -> None:
        row = conn.execute(
            "SELECT 1 FROM backs WHERE exam_id=? AND scan_id=?", (exam_id, scan_id)
        ).fetchone()
        if row is None:
            cnt = conn.execute(
                "SELECT COUNT(*) AS c FROM backs WHERE exam_id=?", (exam_id,)
            ).fetchone()["c"]
            if cnt >= MAX_BACKS:
                raise CapacityError(f"每场考试至多 {MAX_BACKS} 个背面扫描编号")
            conn.execute(
                "INSERT INTO backs(exam_id, scan_id) VALUES (?,?)", (exam_id, scan_id)
            )

    def delete_exam(self, exam_id: str) -> bool:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute("DELETE FROM exams WHERE exam_id=?", (exam_id,))
            conn.commit()
            return cur.rowcount > 0
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    # ---------- 一致性快照读 ----------

    @contextmanager
    def read_snapshot(self, exam_id: str):
        """在同一读事务内取出该考试全部候选与分数；事务持有到 with 块结束。

        WAL 模式下，快照读取期间其它连接的更正/录分仍可正常提交，
        但本快照看到的内容固定为事务开始时的已提交状态。
        """
        conn = self._connect()
        try:
            conn.execute("BEGIN")
            row = conn.execute(
                "SELECT exam_id FROM exams WHERE exam_id=?", (exam_id,)
            ).fetchone()
            if row is None:
                yield None
                return
            fronts = {
                r["exam_number"]: r["score"]
                for r in conn.execute(
                    "SELECT exam_number, score FROM fronts WHERE exam_id=?", (exam_id,)
                )
            }
            backs: dict[str, dict] = {}
            for r in conn.execute(
                "SELECT scan_id, score FROM backs WHERE exam_id=?", (exam_id,)
            ):
                backs[r["scan_id"]] = {"score": r["score"], "candidates": []}
            for r in conn.execute(
                "SELECT scan_id, exam_number FROM candidates WHERE exam_id=? "
                "ORDER BY scan_id, exam_number",
                (exam_id,),
            ):
                backs[r["scan_id"]]["candidates"].append(r["exam_number"])
            yield {"exam_id": exam_id, "fronts": fronts, "backs": backs}
        finally:
            conn.rollback()  # 只读事务，释放快照
            conn.close()

    def overview(self, exam_id: str) -> dict | None:
        with self.read_snapshot(exam_id) as snap:
            if snap is None:
                return None
            return {
                "exam_id": exam_id,
                "front_count": len(snap["fronts"]),
                "back_count": len(snap["backs"]),
                "fronts": [
                    {"exam_number": k, "score": snap["fronts"][k]}
                    for k in sorted(snap["fronts"])
                ],
                "backs": [
                    {
                        "scan_id": k,
                        "score": snap["backs"][k]["score"],
                        "candidates": snap["backs"][k]["candidates"],
                    }
                    for k in sorted(snap["backs"])
                ],
            }
