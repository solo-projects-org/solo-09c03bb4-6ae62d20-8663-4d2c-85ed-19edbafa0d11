# 档案馆档架「不相邻盒」数字化抽查采样服务

用 **FastAPI + SQLite** 实现：接收单个档架按摆放顺序排列的盒号（**最多 100 盒**），
按给定盒数 `k` 从**所有不含相邻盒的组合**中等概率抽一组，返回**每盒的精确入样概率**
（分数 + 小数 + 分子分母），供 Horvitz–Thompson 回推整架错录率；
若存在**永远抽不到（入样概率为 0）的盒**，请求被退回（422）并**指出盒号与架位**；
底册支持整架换报（版本化），已发抽查单按单号重取时**永远返回发单当时的盒号与概率快照**。

在此基础上提供**全文库检索诊断 API**：抽查单发出后，按单号与发单时抽中的架位登记
页码与当前扫描件编号（补扫可换编号），接收 OCR 识别回报与索引端回执并做对账，
在全文库搜不到档案页时帮助馆员判断该**补跑 OCR** 还是**重建索引**（见第 8 节）。

---

## 1. 业务规则与数学模型

把架上盒按摆放顺序编号为位置 `1..n`（`n ≤ 100`）。合法样本是 `k` 元位置子集，
任意两个被选位置不相邻（差 ≥ 2）。

**等概率抽样的双射**：对合法组合 `x₁ < … < xₖ`（`xⱼ₊₁ ≥ xⱼ+2`），令

```
yⱼ = xⱼ − (j − 1)
```

则 `{y}` 是 `[1, n−k+1]` 的一个普通 `k` 元组合，且一一对应。
因此在 `[1, n−k+1]` 上用 `random.sample` 均匀抽 `k` 个再逆映射
`xⱼ = yⱼ + (j−1)`，即得到全部合法组合上的均匀抽样；无需枚举可能高达 `10¹⁹` 量级的组合数。

- 合法组合总数：`T = C(n−k+1, k)`（Python 大整数精确计算）。
- 第 `i` 盒的入样概率：`pᵢ = Nᵢ / T`，其中 `Nᵢ` 为包含位置 `i` 的合法组合数，
  按左右两段不相邻组合计数求和：

  ```
  L = max(0, i−2)，R = max(0, n−i−1)
  Nᵢ = Σ_{a=0..k−1} C(L−a+1, a) · C(R−(k−1−a)+1, k−1−a)
  ```

  结果以 `fractions.Fraction` 约分，响应同时给出 `"2/3"` 这样的精确文本、
  `numerator/denominator` 与展示用 `probability` 浮点。恒有 `Σ pᵢ = k`。
- **永远抽不到的盒**：当 `pᵢ = 0`（等价于包含该位的最大合法样本量 `< k`）时，
  该盒不可能出现在任何合法抽组中。典型例子：`n=3, k=2` 只有 `{1,3}`，
  第 2 位盒 `乙` 的 `p=0` → 退回并点名 `["档案盒-乙"]`。
  若 `k > ⌈n/2⌉`（如 `n=3,k=3`）则根本不存在合法组合，返回 `NO_VALID_COMBINATION`
  并告知最大可抽数 `⌈n/2⌉`。
- **回推整架错录率（Horvitz–Thompson）**：对抽中盒录入实测值 `yᵢ`
  （0/1 错录指示，或盒内错录率），则

  ```
  整架估计总量  Ŷ = Σ_{i∈样本} yᵢ / pᵢ
  整架错录率    R̂ = Ŷ / n
  ```

  服务内置 `POST /api/sampling-orders/{order_no}/ht-estimate` 直接给出精确分数结果。

---

## 2. 目录结构

```
/workspace
├── app/
│   ├── main.py         # FastAPI 路由、异常处理、生命周期
│   ├── domain.py       # 盒号校验、组合计数、精确概率、均匀抽样、HT 估计（纯标准库）
│   ├── diagnostics.py  # OCR/索引对账诊断：四类问题判定、最大序号对账、字段规范化（纯标准库）
│   ├── db.py           # SQLite schema、底册版本表、抽查单快照表、诊断三表与仓储函数
│   ├── schemas.py      # Pydantic 请求模型（兼容 k/sample_size/count、boxes 等别名）
│   └── service.py      # 用例编排：发单快照、换报、HT 校验与计算、诊断登记/回报/对账
├── tests/
│   ├── test_domain.py       # 穷举对照 + 概率/分布/边界（参数化 100+ 用例）
│   ├── test_api.py          # TestClient 端到端：全流程、退回、快照、持久化、HT、Compose 校验
│   ├── test_diagnostics.py  # 诊断纯逻辑：四类问题、最大序号、等待语义、规范化
│   └── test_diagnostic_api.py # 诊断 API 端到端：幂等/退回/迟到/四类问题/3000 页规模/持久化
├── examples/
│   ├── demo.sh              # 抽样主流程端到端 curl 演示（9 个步骤）
│   └── demo_diagnostics.sh  # 诊断演示：迟到回报、索引串页/旧扫描件、退回与重建（12 个步骤）
├── Dockerfile         # python:3.12-slim，非 root 之外的标准运行镜像 + HEALTHCHECK
├── docker-compose.yml # 一键启动，端口 8000，命名卷持久化 SQLite
├── requirements.txt
├── pytest.ini
└── README.md
```

---

## 3. 用 Docker Compose 启动（推荐）

```bash
cd /workspace
docker compose up --build -d      # 构建并后台启动
docker compose logs -f            # 查看日志
docker compose ps                 # 健康状态（内置 healthcheck）
```

启动后：

- API 根信息：<http://localhost:8000/>
- 交互式 Swagger 文档：<http://localhost:8000/docs>
- ReDoc：<http://localhost:8000/redoc>
- 健康检查：<http://localhost:8000/health> → `{"status":"ok","database":"ok"}`

SQLite 数据库位于容器内 `/data/archive.db`，由命名卷 `archive-sampling-data`
持久化；`docker compose restart` / `up --build` 重建容器后，底册版本与历史抽查单仍在。
停止服务：`docker compose down`（加 `-v` 会同时删除数据卷）。

> 若宿主机没有 Docker，也可本地直接跑：
>
> ```bash
> python3 -m venv .venv && source .venv/bin/activate
> pip install -r requirements.txt
> ARCHIVE_DB=./data/archive.db python3 -m uvicorn app.main:app --host 0.0.0.0 --port 8000
> ```

---

## 4. 可试跑的 API 请求

### 4.1 一键演示脚本

服务启动后执行（脚本只用 `curl` + `python3` 做格式化）：

```bash
bash examples/demo.sh                      # 默认 http://127.0.0.1:8000
BASE_URL=http://localhost:8000 bash examples/demo.sh
```

脚本依次演示：健康检查 → 12 盒底册上报 → `k=4` 发单（固定种子可复现）→
打印每盒精确概率表 → 按单号重取 → `3 盒抽 2` 退回并点名 → 整架换报为 10 盒第 2 版 →
旧单重取快照不变 → 新底册发新单 → HT 回推整架错录率。

诊断对账（迟到回报、索引串页/旧扫描件）的端到端演示见第 8 节与
`examples/demo_diagnostics.sh`（12 个步骤）。

### 4.2 手工 curl（可逐条复制）

```bash
BASE=http://localhost:8000

# (1) 整架底册上报 / 整架换报（PUT 覆盖；POST 同路径等价）
curl -X PUT "$BASE/api/shelves/SHELF-01/roster" \
  -H 'Content-Type: application/json' \
  -d '{"box_numbers":["DA-001","DA-002","DA-003","DA-004","DA-005","DA-006"]}'

# (2) 对当前底册发抽查单：k=3，可选 seed 保证可复现
curl -X POST "$BASE/api/shelves/SHELF-01/orders" \
  -H 'Content-Type: application/json' \
  -d '{"k":3,"seed":20261206}'

# (3) 也可以不登记底册，直接提交盒号发单（带 shelf_id 时会顺带登记/换报该架底册）
curl -X POST "$BASE/api/sampling-orders" \
  -H 'Content-Type: application/json' \
  -d '{"box_numbers":["A","B","C","D"],"k":2}'

# (4) 按单号重取（返回发单当时的盒号、精确概率与抽中结果快照）
curl "$BASE/api/sampling-orders/SP-20261206-XXXXXXXX"

# (5) 退回示例：3 盒抽 2，第 2 盒永远抽不到 → HTTP 422 并指出盒号
curl -i -X POST "$BASE/api/sampling-orders" \
  -H 'Content-Type: application/json' \
  -d '{"box_numbers":["档案盒-甲","档案盒-乙","档案盒-丙"],"k":2}'

# (6) 底册换报后查当前版本；列出档架 / 单据
curl "$BASE/api/shelves/SHELF-01/roster"
curl "$BASE/api/shelves"
curl "$BASE/api/sampling-orders?shelf_id=SHELF-01"

# (7) 录入抽中盒实测，回推整架错录率（需覆盖全部抽中盒）
curl -X POST "$BASE/api/sampling-orders/SP-20261206-XXXXXXXX/ht-estimate" \
  -H 'Content-Type: application/json' \
  -d '{"observations":[
        {"box_no":"DA-002","misrecorded":true},
        {"box_no":"DA-004","error_records":3,"records_checked":10},
        {"box_no":"DA-007","value":0},
        {"box_no":"DA-009","value":0} ]}'
```

请求字段兼容别名：盒号列表可用 `box_numbers / boxes / box_nos / box_list / roster`
（元素可为字符串、整数，或 `{"box_no": "..."}` 对象）；盒数可用
`k / sample_size / sample_count / num_boxes / box_count / count / size`。

---

## 5. API 一览与响应约定

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/health` | 健康检查（含 SQLite 连通性） |
| PUT/POST | `/api/shelves/{shelf_id}/roster` | 整架换报底册，生成新版本（1..100 盒） |
| GET | `/api/shelves/{shelf_id}/roster` | 取当前底册 |
| GET | `/api/shelves` | 列出档架及当前版本 |
| POST | `/api/shelves/{shelf_id}/orders` | 用当前底册发单 `{k, seed?}` |
| POST | `/api/sampling-orders` | 自带盒号发单 `{box_numbers, k, seed?, shelf_id?}` |
| GET | `/api/sampling-orders/{order_no}` | 按单号重取**不可变快照** |
| GET | `/api/sampling-orders?shelf_id=&limit=` | 列出单据 |
| POST | `/api/sampling-orders/{order_no}/ht-estimate` | HT 整架错录率回推 |
| PUT/POST | `/api/sampling-orders/{order_no}/pages` | 登记页码与当前扫描件编号（抽中架位；补扫换编号、原样幂等） |
| GET | `/api/sampling-orders/{order_no}/pages` | 列出已登记页 |
| POST | `/api/sampling-orders/{order_no}/ocr-reports` | OCR 回报（架位/页码/扫描件编号/唯一结果号） |
| POST | `/api/sampling-orders/{order_no}/index-receipts` | 索引回执（架位/页码/采用结果号/序号，可先于 OCR 到达） |
| GET | `/api/sampling-orders/{order_no}/diagnostics` | 对账诊断：只列问题页，区分四类问题并给处置建议 |
| 别名 | `/api/ledgers/{id}`、`/api/sampling`、`/api/orders`、`/api/orders/{no}`、`/api/sampling/{no}` | 等价路由，方便不同对接习惯 |

发单成功响应关键字段：

```json
{
  "order_no": "SP-20261206-38CD40FA",
  "status": "issued",
  "shelf_id": "SHELF-DEMO-2026",
  "roster_version": 1,
  "n": 12, "k": 4, "seed": "20261206",
  "total_valid_combinations": "126",
  "box_numbers": ["DA-2026-001", "..."],
  "probabilities": [
    {"position": 1, "box_no": "DA-2026-001",
     "numerator": 4, "denominator": 9,
     "inclusion_probability": "4/9",
     "probability": 0.4444444444444444,
     "ht_weight": "9/4"}
  ],
  "inclusion_probability_fractions": ["4/9", "5/18", "..."],
  "sampled_positions": [2, 4, 7, 9],
  "sampled_boxes": ["DA-2026-002", "DA-2026-004", "DA-2026-007", "DA-2026-009"],
  "sample": [{"position": 2, "box_no": "DA-2026-002"}]
}
```

错误响应为扁平 JSON 且带稳定 `code`，例如退回：

```json
HTTP 422
{
  "code": "UNSAMPLABLE_BOXES",
  "message": "给定 k=2 时，1 个盒……入样概率为 0（永远抽不到），已退回：第2位《档案盒-乙》",
  "unsamplable_boxes": ["档案盒-乙"],
  "unsamplable_positions": [2],
  "unsamplable": [{"position": 2, "box_no": "档案盒-乙"}]
}
```

错误码：`EMPTY_ROSTER`、`TOO_MANY_BOXES`、`INVALID_BOX_NO`、`INVALID_K`、
`NO_VALID_COMBINATION`、`UNSAMPLABLE_BOXES`、`INVALID_SHELF_ID`、
`ROSTER_NOT_FOUND`(404)、`ORDER_NOT_FOUND`(404)、`BOX_NOT_IN_SAMPLE`、
`MISSING_AUDIT_OBSERVATIONS`、`DUPLICATE_OBSERVATION` 等；
请求体结构不合规仍由 FastAPI/Pydantic 返回标准 422 校验明细。

**快照语义**：`sampling_orders` 表在发单时把全量盒号顺序、每盒精确概率、
抽中位置/盒号、`k`、`seed`、组合总数与时间戳整体 JSON 固化；底册换报只追加
`roster_versions` 新版本并移动 `shelves.current_version`，不改写历史单据。
数据库文件直接检查可见六张表：`shelves / roster_versions / sampling_orders`
以及诊断用的 `order_pages / ocr_reports / index_receipts`（详见第 8 节）。

---

## 6. 全文库检索诊断 API（补跑 OCR 还是重建索引）

### 6.1 数据模型与判定规则

一张抽查单发出后，围绕“发单时抽中的架位”维护三张诊断表（均在 `init_db` 时
`CREATE TABLE IF NOT EXISTS` 自动建表，旧库启动即平滑升级）：

| 表 | 键 | 含义 |
|---|---|---|
| `order_pages` | `(order_no, position, page_no)` | 登记页：抽中架位上的页码与**当前扫描件编号**；补扫后同键覆盖换编号 |
| `ocr_reports` | `(order_no, result_no)` | OCR 回报：所读架位、页码、扫描件编号与**唯一结果号**（单号内唯一） |
| `index_receipts` | `(order_no, position, page_no, seq)` | 索引回执：该页第 `seq` 次实际采用的结果号；**对账只取每页最大序号** |

关键规则：

1. **页登记**：只允许给发单时抽中的架位登记（非抽中架位 422
   `POSITION_NOT_SAMPLED`）；同页原样重报幂等（`unchanged`），换扫描件编号即更新
   （`updated`），支持一批多页、分批补登，单批内重复登记 422
   `DUPLICATE_PAGE_REGISTRATION`。
2. **OCR 回报**：结果号在单号内唯一。**原样重报只记一次**（返回
   `duplicate_ignored`，不新增行、不改时间戳）；**同结果号改指别的架位/页码/扫描件
   一律退回** 422 `OCR_RESULT_SOURCE_CONFLICT`，已提交记录不被改写。
3. **索引回执**：**允许先于 OCR 回报到达**。同页同序号原样重报幂等；
   **同页同序号改指另一结果号退回** 422 `INDEX_RECEIPT_RESULT_CONFLICT`；
   新一次索引请递增 `seq`。对账（诊断）时**每页只采用收到的最大序号**。
4. **诊断只列有问题的页**，健康页只计数不展开。四类问题码：

   | issue_code | 中文 | 类别 | 触发条件（对每页最大序号回执） |
   |---|---|---|---|
   | `MISSING_INDEX_RECEIPT` | 缺索引回执 | 等待类 | 该登记页没有任何回执 |
   | `REFERENCED_OCR_NOT_ARRIVED` | 所引用的识别回报未到 | 等待类 | 回执引用的结果号尚无 OCR 回报（含回执先到、OCR 迟到） |
   | `INDEX_CROSSED_PAGE` | 索引串页 | 已坐实 | 采用的结果号属于别的架位/页码 |
   | `INDEX_USED_OLD_SCAN` | 索引用了旧扫描件 | 已坐实 | 结果号确属本页，但来源扫描件编号 ≠ 该页当前扫描件 |

5. **处置建议（action）**：两个等待类一律 `AWAITING_REPORTS`——
   **等待回报的页先保留疑点**，不下补跑/重建结论；两个已坐实问题再看
   本页“当前扫描件”有没有 OCR 结果：有则 `REBUILD_INDEX` 并在
   `available_result_nos` 列出**可用结果号供重建索引**；没有则 `RERUN_OCR`
   **提示补跑 OCR**。
6. 诊断端点是**纯只读**计算，基于请求开始时同一已提交快照；一单数千页、馆员反复
   查整单，每次只看已提交状态、结果逐字节稳定（实测 3000 页单次诊断约 0.05 秒）。

### 6.2 诊断端点

```
GET /api/sampling-orders/{order_no}/diagnostics
```

响应（只列问题页；`summary.by_issue/by_action` 给出聚合计数）：

```json
{
  "ok": true,
  "order_no": "SP-...",
  "registered_pages": 4,
  "problem_count": 3,
  "healthy_pages": 1,
  "problem_pages": [
    {"position": 1, "page_no": "PAGE-A", "current_scan_no": "SCAN-A",
     "issue_code": "REFERENCED_OCR_NOT_ARRIVED", "issue": "所引用的识别回报未到",
     "adopted_seq": 1, "referenced_result_no": "OCR-A-LATE",
     "action": "AWAITING_REPORTS", "available_result_nos": [],
     "recommendation": "等待回报，先保留疑点"},
    {"position": 3, "page_no": "PAGE-B1", "current_scan_no": "SCAN-B",
     "issue_code": "INDEX_CROSSED_PAGE", "issue": "索引串页",
     "referenced_result_no": "OCR-B2", "result_actual_page_no": "PAGE-B2",
     "action": "REBUILD_INDEX", "available_result_nos": ["OCR-B1"],
     "recommendation": "用当前扫描件 SCAN-B 的 OCR 结果号 OCR-B1 重建本页索引"},
    {"position": 5, "page_no": "PAGE-C", "current_scan_no": "SCAN-C-NEW",
     "issue_code": "INDEX_USED_OLD_SCAN", "issue": "索引用了旧扫描件",
     "indexed_scan_no": "SCAN-C-OLD",
     "action": "RERUN_OCR", "available_result_nos": [],
     "recommendation": "本页当前扫描件 SCAN-C-NEW 没有任何 OCR 结果，请先补跑 OCR"}
  ],
  "summary": {"by_issue": {"MISSING_INDEX_RECEIPT": 0, "...": 0},
              "by_action": {"AWAITING_REPORTS": 1, "REBUILD_INDEX": 1, "RERUN_OCR": 1},
              "pending_pages": 1}
}
```

### 6.3 可试跑请求（演示迟到回报与索引错源）

服务启动后直接运行（脚本只用 `curl` + `python3`，12 个步骤）：

```bash
bash examples/demo_diagnostics.sh                     # 默认 http://127.0.0.1:8000
BASE_URL=http://localhost:8000 bash examples/demo_diagnostics.sh
```

剧情：A 页索引回执先于 OCR 到达（先挂“回报未到”疑点，迟到 OCR 到达后转健康）；
B1 页索引串到同架位 B2 的结果号（串页，列出本页 `OCR-B1` 供重建）；C 页补扫换了
扫描件而索引仍指向旧扫描件结果（先提示补跑 OCR，对新扫描件补跑后改为可重建）；
最后用更大序号 `seq=2` 重报正确回执，整单问题清零。手工 curl 等价写法：

```bash
BASE=http://localhost:8000
NO=SP-20261207-XXXXXXXX          # 用实际发单返回的单号
P=3                              # 必须是该单发单时抽中的架位

# (1) 登记页（页码 + 当前扫描件编号）；补扫换号时同键再 PUT 即可
curl -X PUT "$BASE/api/sampling-orders/$NO/pages" -H 'Content-Type: application/json' \
  -d '{"pages":[{"position":'"$P"',"page_no":"PAGE-B1","current_scan_no":"SCAN-B"}]}'

# (2) OCR 回报（结果号单号内唯一；原样重报只记一次，同号改来源 422）
curl -X POST "$BASE/api/sampling-orders/$NO/ocr-reports" -H 'Content-Type: application/json' \
  -d '{"position":'"$P"',"page_no":"PAGE-B1","scan_no":"SCAN-B","result_no":"OCR-B1"}'

# (3) 索引回执（可先于 OCR；同页同序号改指 422，重新索引请递增 seq）
curl -X POST "$BASE/api/sampling-orders/$NO/index-receipts" -H 'Content-Type: application/json' \
  -d '{"position":'"$P"',"page_no":"PAGE-B1","seq":1,"result_no":"OCR-B1"}'

# (4) 诊断（只读，只列问题页）
curl "$BASE/api/sampling-orders/$NO/diagnostics"

# (5) 查看已登记页
curl "$BASE/api/sampling-orders/$NO/pages"
```

字段兼容别名：页码可用 `page_no/pageNo/page/page_number`；扫描件编号可用
`scan_no/scanNo/scan/current_scan_no`；结果号可用 `result_no/resultNo/result`；
架位可用 `position/pos/slot`；序号可用 `seq/sequence/order/version`。
页码、扫描件编号、结果号均接受整数（规范化为字符串）或非空字符串。

---

## 7. 自测结果（完工前对照改动实测）

测试与运行环境：Python 3.11（本地）/ 目标镜像 Python 3.12-slim；
依赖 FastAPI 0.165、Pydantic 2.14、pytest 9、httpx（TestClient）。

### 7.1 自动化测试

```bash
pip install -r requirements.txt pytest httpx pyyaml
python3 -m pytest tests/           # 实测：153 passed（抽样基线 128 + 诊断 25）
```

覆盖内容：

- **穷举对照**：`n=1..9, k` 合法范围内，用 `itertools.combinations` 枚举全部合法组合，
  逐一核对组合总数、每盒包含计数、约分概率、`Σpᵢ=k`；
- **关键案例**：`n=4,k=2 → p=[2/3,1/3,1/3,2/3]`；`n=3,k=2 → [1,0,1]` 退回点名第 2 位；
  `n=5,k=3 → [1,0,1,0,1]` 点名第 2、4 位；单盒 `p=1`；
- **均匀性**：`n=6,k=3`（共 4 组）固定随机种子抽 40000 次，各组频次均在
  期望 ±4.5σ 内；同种子结果可复现；
- **规模**：`n=100,k=50` 精确总数 `C(51,50)=51`、概率和为 50、抽组 50 个且不相邻；
  101 盒被拒；
- **HTTP 端到端**：底册上报/换报版本、发单、别名路由、按单号重取、退回响应字段、
  `k` 过大、数字/对象式盒号规范化、非法档架号、未知档架 404、
  **换报后旧单快照不变**、**跨 TestClient（模拟进程重启）从同一 SQLite 文件重取一致**、
  HT 估计精确分数与缺观测/越界盒校验、`/docs` 与 OpenAPI 路径、
  `docker-compose.yml`/`Dockerfile` 结构校验。
- **诊断纯逻辑（`test_diagnostics.py`，13 例）**：四类问题判定、回执先到/OCR 迟到的
  等待与解除、**每页按最大序号对账**（旧错序号被新正确序号覆盖、反之亦然）、
  串页（跨页码/跨架位）与旧扫描件在“有/无当前扫描件 OCR 结果”下分别给
  `REBUILD_INDEX`/`RERUN_OCR`、问题页稳定排序与同状态反复查询结果一致、字段规范化；
- **诊断 API（`test_diagnostic_api.py`，12 例）**：非抽中架位登记 422、
  登记幂等/补扫换编号/同批重复 422、OCR 原样重报 `duplicate_ignored` 与同号改来源
  422 且原记录不变、回执迟到全流程、同页同序号改指 422、四类问题端到端联动、
  未知单号 404、OpenAPI 路径齐全；
  **3000 页规模用例**：50 个抽中架位 × 60 页分批登记、混合 OCR/回执，
  整单诊断结果跨反复查询与跨“进程重启”完全一致。

### 7.2 真实 uvicorn + curl 端到端实测

在本机以 `ARCHIVE_DB=/tmp/archive-demo/demo.db python3 -m uvicorn app.main:app`
启动后执行 `examples/demo.sh`，全部 9 步成功。关键实测输出：

- `PUT` 12 盒底册 → 版本 1；`POST .../orders {"k":4,"seed":20261206}` →
  单号 `SP-20261206-38CD40FA`，`T=126`，抽中位置 `[2,4,7,9]`
  （`DA-2026-002/004/007/009`），位置差均 ≥2；
- 精确概率表与手算一致，例如 `p₁=56/126=4/9`、`p₂=35/126=5/18`、
  `p₃=41/126`、中部 `p=40/126=20/63`，**概率之和实测 = 4**；
- 退回 `3 盒 k=2`：HTTP 422，体含
  `"unsamplable_boxes":["档案盒-乙"],"unsamplable_positions":[2]`；
- 整架换报 10 盒 → 版本 2（`T=C(8,3)=56`，新单抽中 `[5,8,10]`）；
  随后重取旧单仍为 12 盒、版本 1、旧概率 `['4/9','5/18','41/126','20/63',...]` 与旧抽组；
- HT 演示：观测 `{DA-002: 1}`、`{DA-004: 3/10}`、其余 0
  → `estimated_total=909/200=4.545`，`estimated_rate=303/800=0.37875`
  （手算 `1/(5/18)+(3/10)/(20/63)=18/5+189/200=909/200`，除以 n=12 得 `303/800`）；
- 直接查询 SQLite：表与两行底册版本、三张单据快照 JSON 均正确落库；
  `/docs`、`/openapi.json` 经 HTTP 返回 200。
- 脚本定稿后又在**全新数据库**上以新端口冷启动 uvicorn 复跑
  `bash examples/demo.sh http://127.0.0.1:8001`，退出码 0、9 步全过；
  同一 `seed=20261206` 在空库上复现出完全相同的抽组 `[2,4,7,9]`，
  HT 结果仍为 `estimated_rate=303/800`。

诊断演示 `examples/demo_diagnostics.sh` 另以独立新库冷启动复跑，退出码 0、12 步全过。
关键实测输出（6 盒抽 3，抽中架位 `[1,3,5]`，单号 `SP-20261207-9A17873B`）：

- 4 页登记后补扫换号：首次 `created=4`，同键换扫描件再报 `updated=1`、原样再报
  `unchanged=1`；
- OCR 同号改来源（`SCAN-B` → `SCAN-TAMPERED`）实测 **HTTP 422
  `OCR_RESULT_SOURCE_CONFLICT`**，返回体同时带 `existing_report` 与 `rejected_report`，
  库内原记录扫描件仍为 `SCAN-B`；原样重报返回 `duplicate_ignored` 且不新增行；
- 索引回执先于 OCR 到达：首次诊断该页为
  `REFERENCED_OCR_NOT_ARRIVED / AWAITING_REPORTS`（等待类、保留疑点）；
  迟到 OCR 到达后同页转健康、从问题清单消失；
- 同页同序号改指另一结果实测 **HTTP 422 `INDEX_RECEIPT_RESULT_CONFLICT`**；
- 首次诊断 3 个问题页分类精确为：回报未到（等待）、串页
  （`REBUILD_INDEX`，可用结果号 `["OCR-B1"]`）、旧扫描件（`RERUN_OCR`）；
  C 页对新扫描件补跑 OCR 后建议自动变为 `REBUILD_INDEX` + `["OCR-C-NEW"]`；
- 以更大序号 `seq=2` 重报正确回执后，再查 `problem_count=0、healthy_pages=4`，
  直接查 SQLite 可见 `index_receipts` 同页保留 seq=1/2 两行、对账采用 seq=2；
- **规模实测**：3000 页（50 架位 × 60 页）登记约 0.34 秒，连续 5 次整单诊断
  单次 0.034–0.070 秒，问题清单在反复查询与跨重启间逐字节一致。

### 7.3 对照需求的自查

| 需求 | 实现位置 | 自测 |
|---|---|---|
| FastAPI + SQLite 接收单架有序盒号、≤100 | `app/main.py`、`app/domain.py::coerce_box_list` | 100 通过 / 101 拒绝实测 |
| 所有不含相邻盒组合中等概率抽一组 | `domain.draw_positions`（双射 + `random.sample`） | 穷举 + 4 万次分布检验 |
| 每盒精确入样概率 | `domain.build_probabilities`（Fraction） | 穷举逐位核对、Σp=k |
| 有盒永远抽不到就退回并指出盒号 | `domain.draw_sample` → 422 `UNSAMPLABLE_BOXES` | 3 盒 k=2 等案例 + 活体 curl |
| 底册整架换报 | `PUT /api/shelves/{id}/roster` + `roster_versions` | 版本 1→2 实测 |
| 按单号重取仍返回当时盒号和概率 | `sampling_orders` JSON 快照 + `GET .../{order_no}` | 换报后重取 + 跨重启测试 |
| 按单号+抽中架位登记页码/扫描件，补扫可换号 | `PUT .../pages`、`order_pages`、`service.register_order_pages` | 幂等/换号/非抽中架位 422 实测 |
| OCR 回报四要素+唯一结果号；原样只记一次、同号改来源退回 | `POST .../ocr-reports`、`ocr_reports` 唯一约束 | 冲突 422 + 库内不被改写实测 |
| 索引回执可先到；同页同序号改指退回；按最大序号对账 | `POST .../index-receipts`、`diagnostics.diagnose_order` | 迟到全流程 + seq 覆盖实测 |
| 四类问题分清；等待页保留疑点；可重建给结果号、缺结果提示补跑 OCR | `app/diagnostics.py` | 四类联动端到端 + 演示脚本实测 |
| 只列问题页；数千页反复查同一已提交状态 | `GET .../diagnostics`（纯只读） | 3000 页 0.05 秒级、重复查询一致 |
| Docker Compose 启动 + 演示迟到回报/索引错源的请求 | `Dockerfile`、`docker-compose.yml`、`examples/demo_diagnostics.sh`、第 6/8 节 | uvicorn 真机 12 步全过（Docker 见余项） |

---

## 8. 余项与已知边界（如实说明）

1. **本构建沙箱没有 Docker 运行时**（无 `docker`/`podman`、无 `/var/run/docker.sock`、
   无 sudo，rootless 容器所需 `newuidmap` 也缺失），因此**未能在本环境实际执行
   `docker compose up --build`**。已完成的替代验证：`docker-compose.yml` 经 PyYAML
   解析并由 pytest 断言服务/端口/命名卷结构，`Dockerfile` 的基础镜像、CMD、
   HEALTHCHECK 经静态检查；应用代码用与容器相同的启动命令
   （`uvicorn app.main:app`，Python 3.11 实测；镜像为 3.12-slim）经 uvicorn 真机
   起服并跑完 demo 与 128 个测试。在具备 Docker 的环境中执行第 3 节命令即可一键启动；
   若构建环境无法访问 PyPI/Docker Hub，需配置镜像源或预装基础镜像。
2. 服务面向档案馆内网/单机使用，**未加鉴权与多租户隔离**；SQLite 配合 WAL 与
   `busy_timeout` 适合单实例低并发，不适合多副本水平扩展。
3. 抽样使用操作系统熵的 `random.Random()`（不传 seed）；`seed` 仅用于调用方主动
   复现/演练，生产发单建议不传 seed。固定 seed 的复现依赖 Python `random.sample`
   在同一大版本上的稳定性；单据本身已持久化抽中结果，重取不依赖随机过程。
4. HT 端点约定 `value ∈ [0,1]` 的盒级测量量（错录指示或盒内错录率），并要求
   覆盖全部抽中盒；若审计只覆盖盒内部分记录，可用 `error_records/records_checked`
   表达盒内比率；若需要按“盒内记录数”做总量加权，可在后续版本扩展 `box_record_count`。
5. 盒号按字符串处理（数字盒号会规范化为十进制字符串）；未强制架内盒号唯一，
   因为相邻约束只取决于摆放位置；若业务要求盒号全局唯一，可在底册校验中加唯一约束。
6. 诊断三表随应用启动自动 `CREATE TABLE IF NOT EXISTS`，**对已有 SQLite 库平滑升级**，
   不影响历史抽查单；诊断数据按 `order_no` 关联并随单据长期保留，暂不提供清理/归档接口。
7. 页登记限定在发单时**抽中的架位**上（需求边界）；同一架位可登记多个页码，
   页码、扫描件编号、结果号均按字符串键处理，因此 `01` 与 `1` 视为不同页码，
   对接方需保持编码口径一致。
8. 诊断为单实例只读对账，索引回执的 `seq` 由索引端保证同页递增；服务端只强校验
   “同页同序号不可改指”，不代为重排序号。
