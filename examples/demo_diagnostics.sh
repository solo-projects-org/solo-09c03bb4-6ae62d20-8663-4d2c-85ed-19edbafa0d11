#!/usr/bin/env bash
# =============================================================================
# 全文库检索诊断 API —— 可试跑演示（迟到回报 + 索引错源）
#
# 前置：先启动服务（任选其一）
#   docker compose up --build -d
#   或本地：  pip install -r requirements.txt && ARCHIVE_DB=./data/demo.db \
#             python3 -m uvicorn app.main:app --host 0.0.0.0 --port 8000
#
# 运行：
#   bash examples/demo_diagnostics.sh                       # 默认 http://127.0.0.1:8000
#   bash examples/demo_diagnostics.sh http://localhost:8001
#
# 剧情（一张 6 盒抽查单，抽中 3 个架位，每个架位登记 1 页）：
#   页 A  索引回执先于 OCR 到达（迟到的识别回报）         -> 先挂“回报未到”疑点，后转健康
#   页 B  索引串到同架位另一页的结果号                    -> 串页，可用本页结果重建索引
#   页 C  补扫换了扫描件，索引仍指向旧扫描件的 OCR 结果    -> 旧扫描件，先提示补跑 OCR，
#                                                          补跑后改为可重建索引
#   另演示：OCR 同号改来源退回、回执同页同序号改指退回、原样重报幂等。
# =============================================================================
set -euo pipefail

BASE_URL="${BASE_URL:-${1:-http://127.0.0.1:8000}}"
TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT

ok()    { printf '\033[1;32m%s\033[0m\n' "$*"; }
title() { printf '\n\033[1;36m==== %s ====\033[0m\n' "$*"; }
put()   { curl -sS -X PUT  "$BASE_URL$1" -H 'Content-Type: application/json' --data @"$2"; }

for _ in $(seq 1 40); do
  if curl -fsS "$BASE_URL/health" >/dev/null 2>&1; then break; fi
  sleep 0.5
done

title "0. 健康检查  GET /health"
curl -sS "$BASE_URL/health" | python3 -m json.tool --no-ensure-ascii

title "1. 发抽查单（6 盒抽 3，固定种子）POST /api/sampling-orders"
cat > "$TMP_DIR/order.json" <<'JSON'
{"box_numbers": ["DX-01", "DX-02", "DX-03", "DX-04", "DX-05", "DX-06"],
 "k": 3, "seed": 20261207}
JSON
curl -sS -X POST "$BASE_URL/api/sampling-orders" -H 'Content-Type: application/json' \
  --data @"$TMP_DIR/order.json" -o "$TMP_DIR/order_resp.json"
python3 - "$TMP_DIR/order_resp.json" <<'PY'
import json, sys
o = json.load(open(sys.argv[1]))
print("单号：", o["order_no"], "| 抽中架位：", o["sampled_positions"],
      "| 抽中盒：", o["sampled_boxes"])
PY
ORDER_NO="$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["order_no"])' "$TMP_DIR/order_resp.json")"
read -r PA PB PC < <(python3 -c 'import json,sys;print(*json.load(open(sys.argv[1]))["sampled_positions"])' "$TMP_DIR/order_resp.json")
ok "ORDER_NO=$ORDER_NO 架位 A=$PA B=$PB C=$PC"

title "2. 登记三页（C 页当前扫描件先登记为 SCAN-C-OLD，稍后补扫换号）PUT .../pages"
cat > "$TMP_DIR/pages1.json" <<JSON
{"pages": [
  {"position": $PA, "page_no": "PAGE-A", "current_scan_no": "SCAN-A"},
  {"position": $PB, "page_no": "PAGE-B1", "current_scan_no": "SCAN-B"},
  {"position": $PB, "page_no": "PAGE-B2", "current_scan_no": "SCAN-B"},
  {"position": $PC, "page_no": "PAGE-C", "current_scan_no": "SCAN-C-OLD"}
]}
JSON
put "/api/sampling-orders/$ORDER_NO/pages" "$TMP_DIR/pages1.json" | python3 -m json.tool --no-ensure-ascii

title "3. 补扫：C 页扫描件换成 SCAN-C-NEW（同页换编号 -> updated）"
cat > "$TMP_DIR/pages2.json" <<JSON
{"pages": [
  {"position": $PC, "page_no": "PAGE-C", "current_scan_no": "SCAN-C-NEW"}
]}
JSON
put "/api/sampling-orders/$ORDER_NO/pages" "$TMP_DIR/pages2.json" | python3 -m json.tool --no-ensure-ascii

title "4. OCR 回报（注意：A 页 OCR 先不报，模拟识别回报迟到）POST .../ocr-reports"
ocr() { curl -sS -X POST "$BASE_URL/api/sampling-orders/$ORDER_NO/ocr-reports" \
  -H 'Content-Type: application/json' --data @"$1" | python3 -m json.tool --no-ensure-ascii; }
cat > "$TMP_DIR/ocr.json" <<JSON
{"position": $PB, "page_no": "PAGE-B1", "scan_no": "SCAN-B", "result_no": "OCR-B1"}
JSON
ocr "$TMP_DIR/ocr.json"
cat > "$TMP_DIR/ocr.json" <<JSON
{"position": $PB, "page_no": "PAGE-B2", "scan_no": "SCAN-B", "result_no": "OCR-B2"}
JSON
ocr "$TMP_DIR/ocr.json"
# C 页只有旧扫描件的 OCR 结果（补扫后的新扫描件尚未识别）
cat > "$TMP_DIR/ocr.json" <<JSON
{"position": $PC, "page_no": "PAGE-C", "scan_no": "SCAN-C-OLD", "result_no": "OCR-C-OLD"}
JSON
ocr "$TMP_DIR/ocr.json"

title "5. 原样重报 OCR 只记一次；同结果号改来源（换扫描件）被退回"
cat > "$TMP_DIR/ocr.json" <<JSON
{"position": $PB, "page_no": "PAGE-B1", "scan_no": "SCAN-B", "result_no": "OCR-B1"}
JSON
echo "-- 原样重报："
ocr "$TMP_DIR/ocr.json"
cat > "$TMP_DIR/ocr.json" <<JSON
{"position": $PB, "page_no": "PAGE-B1", "scan_no": "SCAN-TAMPERED", "result_no": "OCR-B1"}
JSON
echo "-- 同号改来源（HTTP 422）："
curl -sS -w '\nHTTP 状态码：%{http_code}\n' -X POST \
  "$BASE_URL/api/sampling-orders/$ORDER_NO/ocr-reports" \
  -H 'Content-Type: application/json' --data @"$TMP_DIR/ocr.json"

title "6. 索引回执：A 页先于 OCR 到达；B1 串页指到 B2 的结果；C 指向旧扫描件结果"
rcpt() { curl -sS -X POST "$BASE_URL/api/sampling-orders/$ORDER_NO/index-receipts" \
  -H 'Content-Type: application/json' --data @"$1" | python3 -m json.tool --no-ensure-ascii; }
cat > "$TMP_DIR/rcpt.json" <<JSON
{"position": $PA, "page_no": "PAGE-A", "seq": 1, "result_no": "OCR-A-LATE"}
JSON
rcpt "$TMP_DIR/rcpt.json"
cat > "$TMP_DIR/rcpt.json" <<JSON
{"position": $PB, "page_no": "PAGE-B1", "seq": 1, "result_no": "OCR-B2"}
JSON
rcpt "$TMP_DIR/rcpt.json"
cat > "$TMP_DIR/rcpt.json" <<JSON
{"position": $PB, "page_no": "PAGE-B2", "seq": 1, "result_no": "OCR-B2"}
JSON
rcpt "$TMP_DIR/rcpt.json"
cat > "$TMP_DIR/rcpt.json" <<JSON
{"position": $PC, "page_no": "PAGE-C", "seq": 1, "result_no": "OCR-C-OLD"}
JSON
rcpt "$TMP_DIR/rcpt.json"

title "7. 同页同序号改指另一结果被退回（HTTP 422）；原样重报幂等"
cat > "$TMP_DIR/rcpt.json" <<JSON
{"position": $PB, "page_no": "PAGE-B1", "seq": 1, "result_no": "OCR-B1"}
JSON
curl -sS -w '\nHTTP 状态码：%{http_code}\n' -X POST \
  "$BASE_URL/api/sampling-orders/$ORDER_NO/index-receipts" \
  -H 'Content-Type: application/json' --data @"$TMP_DIR/rcpt.json"
cat > "$TMP_DIR/rcpt.json" <<JSON
{"position": $PB, "page_no": "PAGE-B1", "seq": 1, "result_no": "OCR-B2"}
JSON
echo "-- 原样重报："
rcpt "$TMP_DIR/rcpt.json"

title "8. 首次诊断 GET .../diagnostics：回报未到（等待）/ 串页（可重建）/ 旧扫描件（先补跑 OCR）"
curl -sS "$BASE_URL/api/sampling-orders/$ORDER_NO/diagnostics" | python3 -m json.tool --no-ensure-ascii

title "9. 迟到的 A 页 OCR 回报到达 -> A 页疑点消除"
cat > "$TMP_DIR/ocr.json" <<JSON
{"position": $PA, "page_no": "PAGE-A", "scan_no": "SCAN-A", "result_no": "OCR-A-LATE"}
JSON
ocr "$TMP_DIR/ocr.json"

title "10. C 页对补扫后的新扫描件补跑 OCR -> 建议从“补跑 OCR”变为“重建索引”"
cat > "$TMP_DIR/ocr.json" <<JSON
{"position": $PC, "page_no": "PAGE-C", "scan_no": "SCAN-C-NEW", "result_no": "OCR-C-NEW"}
JSON
ocr "$TMP_DIR/ocr.json"

title "11. 再次诊断：只剩 B1 串页、C 旧扫描件两个已坐实问题，均给出可用结果号"
curl -sS "$BASE_URL/api/sampling-orders/$ORDER_NO/diagnostics" | python3 -m json.tool --no-ensure-ascii

title "12. 索引修正：B1 用 OCR-B1、C 用 OCR-C-NEW 以更大序号 seq=2 重报，再查应全部健康"
cat > "$TMP_DIR/rcpt.json" <<JSON
{"position": $PB, "page_no": "PAGE-B1", "seq": 2, "result_no": "OCR-B1"}
JSON
rcpt "$TMP_DIR/rcpt.json"
cat > "$TMP_DIR/rcpt.json" <<JSON
{"position": $PC, "page_no": "PAGE-C", "seq": 2, "result_no": "OCR-C-NEW"}
JSON
rcpt "$TMP_DIR/rcpt.json"
curl -sS "$BASE_URL/api/sampling-orders/$ORDER_NO/diagnostics" | python3 -m json.tool --no-ensure-ascii

ok "诊断演示完成。Swagger 文档：$BASE_URL/docs"
