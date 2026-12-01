#!/usr/bin/env bash
# 演示脚本：与 Swagger UI(/docs) 中的手工操作一一对应。
# 用法：先启动服务（docker compose up 或 python3 -m uvicorn app.main:app），
#       再执行 bash scripts/demo.sh
set -euo pipefail
BASE="${BASE:-http://127.0.0.1:8000}"
pp() { python3 -m json.tool --no-ensure-ascii 2>/dev/null || cat; }

echo "== 0. 清空演示考试（如已存在） =="
curl -s -X DELETE "$BASE/exams/demo-2026" | pp || true

echo; echo "== 1. 登记 4 个正面考号并按考号录分 =="
curl -s -X PUT "$BASE/exams/demo-2026/fronts/A01" -H 'Content-Type: application/json' -d '{"score": 45}' | pp
curl -s -X PUT "$BASE/exams/demo-2026/fronts/A02" -H 'Content-Type: application/json' -d '{"score": 45}' | pp
curl -s -X PUT "$BASE/exams/demo-2026/fronts/A03" -H 'Content-Type: application/json' -d '{"score": 30}' | pp
curl -s -X PUT "$BASE/exams/demo-2026/fronts/A04" -H 'Content-Type: application/json' -d '{"score": 52}' | pp

echo; echo "== 2. 登记 4 张背面的候选考号（S01/S02 都填了 A01、A02：配对有歧义） =="
curl -s -X PUT "$BASE/exams/demo-2026/backs/S01/candidates" -H 'Content-Type: application/json' -d '{"candidates": ["A01", "A02"]}' | pp
curl -s -X PUT "$BASE/exams/demo-2026/backs/S02/candidates" -H 'Content-Type: application/json' -d '{"candidates": ["A01", "A02"]}' | pp
curl -s -X PUT "$BASE/exams/demo-2026/backs/S03/candidates" -H 'Content-Type: application/json' -d '{"candidates": ["A03"]}' | pp
curl -s -X PUT "$BASE/exams/demo-2026/backs/S04/candidates" -H 'Content-Type: application/json' -d '{"candidates": ["A04"]}' | pp

echo; echo "== 3. 按扫描编号给背面录分（S04 暂不录，演示待录页） =="
curl -s -X PUT "$BASE/exams/demo-2026/backs/S01/score" -H 'Content-Type: application/json' -d '{"score": 20}' | pp
curl -s -X PUT "$BASE/exams/demo-2026/backs/S02/score" -H 'Content-Type: application/json' -d '{"score": 8}' | pp
curl -s -X PUT "$BASE/exams/demo-2026/backs/S03/score" -H 'Content-Type: application/json' -d '{"score": 25}' | pp

echo; echo "== 4. 筛查（及格线 60）：A01/A02 歧义、A03 补考、A04 待录 =="
curl -s "$BASE/exams/demo-2026/screening?passline=60" | pp

echo; echo "== 5. 教务员查原卷后更正候选：S02 只可能是 A02 =="
curl -s -X PUT "$BASE/exams/demo-2026/backs/S02/candidates" -H 'Content-Type: application/json' -d '{"candidates": ["A02"]}' | pp

echo; echo "== 6. 再次筛查：歧义消除（A01 通过、A02 补考），A04 仍待录 =="
curl -s "$BASE/exams/demo-2026/screening?passline=60" | pp

echo; echo "== 7. 补录 S04 分数后再查：A04 通过 =="
curl -s -X PUT "$BASE/exams/demo-2026/backs/S04/score" -H 'Content-Type: application/json' -d '{"score": 10}' | pp
curl -s "$BASE/exams/demo-2026/screening?passline=60" | pp

echo; echo "== 8. 冲突演示：两张背页都只认 B01，配不齐 =="
curl -s -X DELETE "$BASE/exams/conflict-demo" >/dev/null || true
curl -s -X PUT "$BASE/exams/conflict-demo/fronts/B01" -H 'Content-Type: application/json' -d '{"score": 50}' >/dev/null
curl -s -X PUT "$BASE/exams/conflict-demo/fronts/B02" -H 'Content-Type: application/json' -d '{"score": 50}' >/dev/null
curl -s -X PUT "$BASE/exams/conflict-demo/backs/T01/candidates" -H 'Content-Type: application/json' -d '{"candidates": ["B01"]}' >/dev/null
curl -s -X PUT "$BASE/exams/conflict-demo/backs/T02/candidates" -H 'Content-Type: application/json' -d '{"candidates": ["B01"]}' >/dev/null
curl -s -X PUT "$BASE/exams/conflict-demo/backs/T01/score" -H 'Content-Type: application/json' -d '{"score": 10}' >/dev/null
curl -s "$BASE/exams/conflict-demo/screening?passline=60" | pp

echo; echo "== 9. 冲突后已录分照留（查看考试数据） =="
curl -s "$BASE/exams/conflict-demo" | pp

echo; echo "== 10. 批量补录演示：登记 3 个考号与 3 张背页，T02 人工已录 8 分 =="
curl -s -X DELETE "$BASE/exams/batch-demo" >/dev/null || true
curl -s -X PUT "$BASE/exams/batch-demo/fronts/C01" -H 'Content-Type: application/json' -d '{"score": 45}' >/dev/null
curl -s -X PUT "$BASE/exams/batch-demo/fronts/C02" -H 'Content-Type: application/json' -d '{"score": 45}' >/dev/null
curl -s -X PUT "$BASE/exams/batch-demo/fronts/C03" -H 'Content-Type: application/json' -d '{"score": 30}' >/dev/null
curl -s -X PUT "$BASE/exams/batch-demo/backs/T01/candidates" -H 'Content-Type: application/json' -d '{"candidates": ["C01"]}' >/dev/null
curl -s -X PUT "$BASE/exams/batch-demo/backs/T02/candidates" -H 'Content-Type: application/json' -d '{"candidates": ["C02"]}' >/dev/null
curl -s -X PUT "$BASE/exams/batch-demo/backs/T03/candidates" -H 'Content-Type: application/json' -d '{"candidates": ["C03"]}' >/dev/null
curl -s -X PUT "$BASE/exams/batch-demo/backs/T02/score" -H 'Content-Type: application/json' -d '{"score": 8}' >/dev/null

echo; echo "== 11. 一批上传 4 个扫描号：T01/T03 补录成功、T02 已有分数（不覆盖）、T99 未登记 =="
curl -s -X PUT "$BASE/exams/batch-demo/back-score-batches/BATCH-01" -H 'Content-Type: application/json' \
  -d '{"items": [{"scan_id": "T01", "score": 20}, {"scan_id": "T02", "score": 99}, {"scan_id": "T03", "score": 25}, {"scan_id": "T99", "score": 15}]}' | pp

echo; echo "== 12. 同批号同内容重发（顺序打乱）：直接读回原回执 replayed=true =="
curl -s -X PUT "$BASE/exams/batch-demo/back-score-batches/BATCH-01" -H 'Content-Type: application/json' \
  -d '{"items": [{"scan_id": "T99", "score": 15}, {"scan_id": "T03", "score": 25}, {"scan_id": "T01", "score": 20}, {"scan_id": "T02", "score": 99}]}' | pp

echo; echo "== 13. 同批号换内容：退回 409 =="
curl -s -X PUT "$BASE/exams/batch-demo/back-score-batches/BATCH-01" -H 'Content-Type: application/json' \
  -d '{"items": [{"scan_id": "T01", "score": 21}]}' | pp

echo; echo "== 14. 读回 BATCH-01 回执 + 整批提交后的筛查结果（C01 通过、C02/C03 补考） =="
curl -s "$BASE/exams/batch-demo/back-score-batches/BATCH-01" | pp
curl -s "$BASE/exams/batch-demo/screening?passline=60" | pp
