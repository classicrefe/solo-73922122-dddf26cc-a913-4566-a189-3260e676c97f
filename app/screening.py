"""补考筛查判定逻辑（纯函数，输入为查询开始时刻的一致性快照）。

判定规则（对每个正面考号）：
- 取其"在所有完整配法中可能配到的背页"集合 B；
- B 中任一背页缺分（或正面本身缺分）→ pending，只列待录页；
- 所有配法总分都 >= 及格线 → passed（通过）；
- 所有配法总分都 <  及格线 → makeup（列入补考名单）；
- 两种结论都可能 → ambiguous，各给一张能得出该结论的背页作为证据。
正面考号数与背面扫描编号数不等，或候选关系配不成完美匹配 → conflict（冲突）。
"""

from __future__ import annotations

from .matching import allowed_right_vertices, max_matching


def compute_screening(snapshot: dict, passline: float) -> dict:
    exam_id = snapshot["exam_id"]
    fronts: dict[str, float | None] = snapshot["fronts"]
    backs: dict[str, dict] = snapshot["backs"]

    front_numbers = sorted(fronts)
    scan_ids = sorted(backs)
    n, m = len(front_numbers), len(scan_ids)
    base = {"exam_id": exam_id, "passline": passline}

    if n != m:
        return {
            **base,
            "status": "conflict",
            "conflict": {
                "reason": "front_back_count_mismatch",
                "detail": f"正面考号 {n} 个、背面扫描编号 {m} 个，数量不等，无法一一配齐；已录分数保留。",
                "front_count": n,
                "back_count": m,
                "matched_pairs": None,
                "unmatched_exam_numbers": [],
                "unmatched_scan_ids": [],
            },
        }

    f_idx = {f: i for i, f in enumerate(front_numbers)}
    adj: list[list[int]] = [[] for _ in range(n)]
    for j, scan_id in enumerate(scan_ids):
        for cand in backs[scan_id]["candidates"]:
            i = f_idx.get(cand)
            if i is not None:
                adj[i].append(j)
    for a in adj:
        a.sort()

    match_l, match_r, size = max_matching(n, m, adj)
    if size < n:
        return {
            **base,
            "status": "conflict",
            "conflict": {
                "reason": "no_complete_matching",
                "detail": f"按当前候选最多只能配成 {size} 对（共 {n} 个考号），不存在完整配法；已录分数保留。",
                "front_count": n,
                "back_count": m,
                "matched_pairs": size,
                "unmatched_exam_numbers": [front_numbers[i] for i in range(n) if match_l[i] == -1],
                "unmatched_scan_ids": [scan_ids[j] for j in range(m) if match_r[j] == -1],
            },
        }

    allowed = allowed_right_vertices(n, m, adj, match_l, match_r)

    results = []
    counts = {"passed": 0, "makeup": 0, "ambiguous": 0, "pending": 0}
    for i, exam_number in enumerate(front_numbers):
        possible = sorted(scan_ids[j] for j in allowed[i])
        front_score = fronts[exam_number]
        missing = [b for b in possible if backs[b]["score"] is None]

        if front_score is None or missing:
            results.append({
                "exam_number": exam_number,
                "verdict": "pending",
                "front_score": front_score,
                "possible_scan_ids": possible,
                "pending_scan_ids": missing,
                "front_score_missing": front_score is None,
            })
            counts["pending"] += 1
            continue

        raw_totals = {b: front_score + backs[b]["score"] for b in possible}
        passes = sorted(b for b in possible if raw_totals[b] >= passline)
        fails = sorted(b for b in possible if raw_totals[b] < passline)
        if not fails:
            verdict = "passed"
        elif not passes:
            verdict = "makeup"
        else:
            verdict = "ambiguous"
        counts[verdict] += 1

        item = {
            "exam_number": exam_number,
            "verdict": verdict,
            "front_score": front_score,
            "possible_scan_ids": possible,
            "totals_by_scan_id": {b: round(raw_totals[b], 6) for b in possible},
        }
        if verdict == "ambiguous":
            item["pass_evidence_scan_id"] = passes[0]
            item["fail_evidence_scan_id"] = fails[0]
        results.append(item)

    return {
        **base,
        "status": "ok",
        "summary": {"total": n, **counts},
        "results": results,
        "conflict": None,
    }
