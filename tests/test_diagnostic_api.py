"""诊断 API 端到端测试：登记/补扫、OCR 幂等与冲突、回执迟到与冲突、四类问题、规模与持久化。"""

from __future__ import annotations

from fastapi.testclient import TestClient

from app.main import app


def _issue_order(client, boxes=None, k=2, seed=20261206, shelf=None):
    boxes = boxes or ["B1", "B2", "B3", "B4"]
    payload = {"box_numbers": boxes, "k": k, "seed": seed}
    if shelf:
        payload["shelf_id"] = shelf
    r = client.post("/api/sampling-orders", json=payload)
    assert r.status_code == 200, r.text
    return r.json()


# ---------------------------------------------------------------------------
# 页登记
# ---------------------------------------------------------------------------

def test_register_pages_requires_sampled_position(client):
    order = _issue_order(client)
    positions = order["sampled_positions"]
    bad_position = next(p for p in range(1, 5) if p not in positions)

    r = client.put(
        f"/api/sampling-orders/{order['order_no']}/pages",
        json={"pages": [{"position": bad_position, "page_no": "1", "scan_no": "SC-1"}]},
    )
    assert r.status_code == 422
    assert r.json()["code"] == "POSITION_NOT_SAMPLED"
    assert r.json()["sampled_positions"] == positions


def test_register_pages_idempotent_and_rescan_updates(client):
    order = _issue_order(client)
    pos = order["sampled_positions"][0]
    no = order["order_no"]
    url = f"/api/sampling-orders/{no}/pages"

    r = client.put(url, json={"pages": [
        {"position": pos, "page_no": "001", "current_scan_no": "SCAN-A"},
    ]})
    assert r.status_code == 200, r.text
    assert r.json()["created"] == 1

    # 原样重报：unchanged，不产生新状态
    r = client.put(url, json={"pages": [
        {"position": pos, "page_no": "001", "current_scan_no": "SCAN-A"},
    ]})
    body = r.json()
    assert body["unchanged"] == 1 and body["updated"] == 0

    # 补扫换编号：updated
    r = client.put(url, json={"pages": [
        {"position": pos, "page_no": "001", "current_scan_no": "SCAN-B"},
    ]})
    body = r.json()
    assert body["updated"] == 1 and body["created"] == 0
    assert body["pages"][0]["current_scan_no"] == "SCAN-B"

    # 同请求重复登记同一页 -> 422
    r = client.put(url, json={"pages": [
        {"position": pos, "page_no": "009", "scan_no": "S"},
        {"position": pos, "page_no": "009", "scan_no": "S"},
    ]})
    assert r.status_code == 422
    assert r.json()["code"] == "DUPLICATE_PAGE_REGISTRATION"

    # 空批次 -> 422
    r = client.put(url, json={"pages": []})
    assert r.status_code == 422

    # 列表接口
    listed = client.get(url).json()
    assert listed["count"] == 1
    assert listed["pages"][0]["page_no"] == "001"
    assert listed["pages"][0]["current_scan_no"] == "SCAN-B"

    # 未知单号 -> 404
    assert client.put(
        "/api/sampling-orders/SP-NOPE-00000000/pages",
        json={"pages": [{"position": pos, "page_no": "1", "scan_no": "S"}]},
    ).status_code == 404


def test_register_accepts_aliases_and_integer_codes(client):
    order = _issue_order(client)
    pos = order["sampled_positions"][0]
    r = client.post(
        f"/api/sampling-orders/{order['order_no']}/pages",
        json={"items": [{"pos": pos, "page": 7, "scan": 9001}]},
    )
    assert r.status_code == 200, r.text
    row = r.json()["pages"][0]
    assert row["page_no"] == "7" and row["current_scan_no"] == "9001"


# ---------------------------------------------------------------------------
# OCR 回报：幂等与同号改来源退回
# ---------------------------------------------------------------------------

def test_ocr_report_idempotent_and_source_conflict_rejected(client):
    order = _issue_order(client)
    pos = order["sampled_positions"][0]
    no = order["order_no"]
    url = f"/api/sampling-orders/{no}/ocr-reports"

    r = client.post(url, json={
        "position": pos, "page_no": "001", "scan_no": "SCAN-A", "result_no": "OCR-1",
    })
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "recorded"

    # 原样重报：只记一次
    r = client.post(url, json={
        "position": pos, "page_no": "001", "scan_no": "SCAN-A", "result_no": "OCR-1",
    })
    assert r.status_code == 200
    assert r.json()["status"] == "duplicate_ignored"

    # 同号改来源（换扫描件）-> 退回，原记录保持不变
    r = client.post(url, json={
        "position": pos, "page_no": "001", "scan_no": "SCAN-Z", "result_no": "OCR-1",
    })
    assert r.status_code == 422
    body = r.json()
    assert body["code"] == "OCR_RESULT_SOURCE_CONFLICT"
    assert body["existing_report"]["scan_no"] == "SCAN-A"
    assert body["rejected_report"]["scan_no"] == "SCAN-Z"

    # 同号改架位/页码同样退回
    other_pos = order["sampled_positions"][1]
    r = client.post(url, json={
        "position": other_pos, "page_no": "002", "scan_no": "SCAN-A", "result_no": "OCR-1",
    })
    assert r.status_code == 422
    assert r.json()["code"] == "OCR_RESULT_SOURCE_CONFLICT"


def test_ocr_rejects_out_of_range_position_and_blank_codes(client):
    order = _issue_order(client)
    no = order["order_no"]
    r = client.post(f"/api/sampling-orders/{no}/ocr-reports", json={
        "position": 99, "page_no": "1", "scan_no": "S", "result_no": "R",
    })
    assert r.status_code == 422
    assert r.json()["code"] == "POSITION_OUT_OF_RANGE"

    r = client.post(f"/api/sampling-orders/{no}/ocr-reports", json={
        "position": order["sampled_positions"][0],
        "page_no": "1", "scan_no": "  ", "result_no": "R",
    })
    assert r.status_code == 422
    assert r.json()["code"] == "INVALID_SCAN_NO"


# ---------------------------------------------------------------------------
# 索引回执：迟到、幂等、同页同序号改指退回
# ---------------------------------------------------------------------------

def test_index_receipt_late_arrival_then_resolves(client):
    order = _issue_order(client)
    pos = order["sampled_positions"][0]
    no = order["order_no"]

    client.put(f"/api/sampling-orders/{no}/pages", json={"pages": [
        {"position": pos, "page_no": "001", "current_scan_no": "SCAN-A"},
    ]})

    # 回执先于 OCR 到达
    r = client.post(f"/api/sampling-orders/{no}/index-receipts", json={
        "position": pos, "page_no": "001", "seq": 1, "result_no": "OCR-LATE",
    })
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "recorded"

    diag = client.get(f"/api/sampling-orders/{no}/diagnostics").json()
    assert diag["problem_count"] == 1
    prob = diag["problem_pages"][0]
    assert prob["issue_code"] == "REFERENCED_OCR_NOT_ARRIVED"
    assert prob["action"] == "AWAITING_REPORTS"

    # 同页同序号原样重报 -> 幂等
    r = client.post(f"/api/sampling-orders/{no}/index-receipts", json={
        "position": pos, "page_no": "001", "seq": 1, "result_no": "OCR-LATE",
    })
    assert r.json()["status"] == "duplicate_ignored"

    # 同页同序号改指另一结果 -> 退回
    r = client.post(f"/api/sampling-orders/{no}/index-receipts", json={
        "position": pos, "page_no": "001", "seq": 1, "result_no": "OCR-OTHER",
    })
    assert r.status_code == 422
    assert r.json()["code"] == "INDEX_RECEIPT_RESULT_CONFLICT"
    assert r.json()["existing_result_no"] == "OCR-LATE"

    # 迟到的 OCR 回报到达 -> 页面转健康，问题清单清空
    r = client.post(f"/api/sampling-orders/{no}/ocr-reports", json={
        "position": pos, "page_no": "001", "scan_no": "SCAN-A", "result_no": "OCR-LATE",
    })
    assert r.status_code == 200
    diag = client.get(f"/api/sampling-orders/{no}/diagnostics").json()
    assert diag["problem_count"] == 0
    assert diag["healthy_pages"] == 1


def test_max_seq_wins_in_diagnostics(client):
    order = _issue_order(client)
    pos = order["sampled_positions"][0]
    no = order["order_no"]
    client.put(f"/api/sampling-orders/{no}/pages", json={"pages": [
        {"position": pos, "page_no": "001", "current_scan_no": "SCAN-A"},
    ]})
    for result in ("OCR-1", "OCR-2"):
        client.post(f"/api/sampling-orders/{no}/ocr-reports", json={
            "position": pos, "page_no": "001", "scan_no": "SCAN-A", "result_no": result,
        })

    # seq=1 正确，seq=2 串到别的结果 -> 最大序号 2 生效，判问题
    client.post(f"/api/sampling-orders/{no}/index-receipts", json={
        "position": pos, "page_no": "001", "seq": 1, "result_no": "OCR-1",
    })
    client.post(f"/api/sampling-orders/{no}/index-receipts", json={
        "position": pos, "page_no": "001", "seq": 2, "result_no": "OCR-GHOST",
    })
    diag = client.get(f"/api/sampling-orders/{no}/diagnostics").json()
    assert diag["problem_pages"][0]["issue_code"] == "REFERENCED_OCR_NOT_ARRIVED"
    assert diag["problem_pages"][0]["adopted_seq"] == 2


# ---------------------------------------------------------------------------
# 四类问题端到端 + 建议
# ---------------------------------------------------------------------------

def test_full_four_issue_diagnostics(client):
    boxes = ["B1", "B2", "B3", "B4", "B5", "B6"]
    order = _issue_order(client, boxes=boxes, k=3, seed=42)
    positions = order["sampled_positions"]
    p1, p2, p3, p4 = positions[0], positions[0], positions[1], positions[2]
    no = order["order_no"]

    # 登记 4 页：p1 两页（a/b），p2 一页 c，p3 一页 d
    client.put(f"/api/sampling-orders/{no}/pages", json={"pages": [
        {"position": p1, "page_no": "a", "current_scan_no": "S"},
        {"position": p1, "page_no": "b", "current_scan_no": "S"},
        {"position": p2, "page_no": "c", "current_scan_no": "S2"},
        {"position": p3, "page_no": "d", "current_scan_no": "S"},
    ]})

    # OCR：a 有结果 RA；b 有结果 RB；c 只有旧扫描件 S1 的结果 RC-OLD；d 有 RD
    for payload in [
        {"position": p1, "page_no": "a", "scan_no": "S", "result_no": "RA"},
        {"position": p1, "page_no": "b", "scan_no": "S", "result_no": "RB"},
        {"position": p2, "page_no": "c", "scan_no": "S1", "result_no": "RC-OLD"},
        {"position": p3, "page_no": "d", "scan_no": "S", "result_no": "RD"},
    ]:
        assert client.post(f"/api/sampling-orders/{no}/ocr-reports", json=payload).status_code == 200

    # 回执：a 缺（缺索引回执）；b 串页指到 RA；c 用旧扫描件 RC-OLD；d 健康
    for payload in [
        {"position": p1, "page_no": "b", "seq": 1, "result_no": "RA"},
        {"position": p2, "page_no": "c", "seq": 1, "result_no": "RC-OLD"},
        {"position": p3, "page_no": "d", "seq": 1, "result_no": "RD"},
    ]:
        assert client.post(f"/api/sampling-orders/{no}/index-receipts", json=payload).status_code == 200

    diag = client.get(f"/api/sampling-orders/{no}/diagnostics").json()
    assert diag["registered_pages"] == 4
    assert diag["healthy_pages"] == 1
    by_page = {p["page_no"]: p for p in diag["problem_pages"]}
    assert set(by_page) == {"a", "b", "c"}

    # ① 缺索引回执：等待
    assert by_page["a"]["issue_code"] == "MISSING_INDEX_RECEIPT"
    assert by_page["a"]["action"] == "AWAITING_REPORTS"

    # ③ 串页：本页当前扫描件有 RB 可重建
    assert by_page["b"]["issue_code"] == "INDEX_CROSSED_PAGE"
    assert by_page["b"]["result_actual_page_no"] == "a"
    assert by_page["b"]["action"] == "REBUILD_INDEX"
    assert by_page["b"]["available_result_nos"] == ["RB"]

    # ④ 旧扫描件：当前 S2 无 OCR -> 补跑 OCR
    assert by_page["c"]["issue_code"] == "INDEX_USED_OLD_SCAN"
    assert by_page["c"]["indexed_scan_no"] == "S1"
    assert by_page["c"]["current_scan_no"] == "S2"
    assert by_page["c"]["action"] == "RERUN_OCR"

    # 给 c 的当前扫描件补跑 OCR 并再查 -> 转为可重建
    assert client.post(f"/api/sampling-orders/{no}/ocr-reports", json={
        "position": p2, "page_no": "c", "scan_no": "S2", "result_no": "RC-NEW",
    }).status_code == 200
    diag2 = client.get(f"/api/sampling-orders/{no}/diagnostics").json()
    c2 = next(p for p in diag2["problem_pages"] if p["page_no"] == "c")
    assert c2["action"] == "REBUILD_INDEX"
    assert c2["available_result_nos"] == ["RC-NEW"]


def test_diagnostics_only_lists_problem_pages(client):
    order = _issue_order(client)
    pos = order["sampled_positions"][0]
    no = order["order_no"]
    client.put(f"/api/sampling-orders/{no}/pages", json={"pages": [
        {"position": pos, "page_no": "1", "current_scan_no": "S"},
    ]})
    client.post(f"/api/sampling-orders/{no}/ocr-reports", json={
        "position": pos, "page_no": "1", "scan_no": "S", "result_no": "R1",
    })
    client.post(f"/api/sampling-orders/{no}/index-receipts", json={
        "position": pos, "page_no": "1", "seq": 1, "result_no": "R1",
    })
    diag = client.get(f"/api/sampling-orders/{no}/diagnostics").json()
    assert diag["problem_pages"] == []
    assert diag["problem_count"] == 0 and diag["healthy_pages"] == 1


def test_diagnostics_unknown_order_404(client):
    r = client.get("/api/sampling-orders/SP-NOPE-00000000/diagnostics")
    assert r.status_code == 404
    assert r.json()["code"] == "ORDER_NOT_FOUND"


# ---------------------------------------------------------------------------
# 数千页规模 + 反复查询只读一致 + 跨重启持久化
# ---------------------------------------------------------------------------

def test_large_order_thousands_of_pages_repeated_queries(db_file):
    n_boxes = 100
    boxes = [f"BOX-{i:03d}" for i in range(n_boxes)]
    with TestClient(app) as c:
        order = _issue_order(c, boxes=boxes, k=50, seed=2026)
        positions = order["sampled_positions"]
        no = order["order_no"]
        # 每个抽中架位登记 60 页 -> 50 * 60 = 3000 页
        pages = [
            {"position": pos, "page_no": f"P-{pos:03d}-{seq:03d}", "current_scan_no": "SC-1"}
            for pos in positions for seq in range(60)
        ]
        # 分批提交
        for i in range(0, len(pages), 400):
            r = c.put(f"/api/sampling-orders/{no}/pages", json={"pages": pages[i:i + 400]})
            assert r.status_code == 200, r.text

        # 部分 OCR / 部分回执，制造混合状态
        for pos in positions[:25]:
            for seq in range(60):
                page_no = f"P-{pos:03d}-{seq:03d}"
                c.post(f"/api/sampling-orders/{no}/ocr-reports", json={
                    "position": pos, "page_no": page_no,
                    "scan_no": "SC-1", "result_no": f"R-{pos}-{seq}",
                })
        for pos in positions[:10]:
            for seq in range(60):
                c.post(f"/api/sampling-orders/{no}/index-receipts", json={
                    "position": pos, "page_no": f"P-{pos:03d}-{seq:03d}",
                    "seq": 1, "result_no": f"R-{pos}-{seq}",
                })

        diag1 = c.get(f"/api/sampling-orders/{no}/diagnostics").json()
        assert diag1["registered_pages"] == 3000
        # 前 10 架位 600 页健康；其余 2400 页有问题（缺 OCR/缺回执）
        assert diag1["healthy_pages"] == 600
        assert diag1["problem_count"] == 2400
        assert len(diag1["problem_pages"]) == 2400

        # 馆员反复查询：同一已提交状态下结果逐字节稳定
        diag2 = c.get(f"/api/sampling-orders/{no}/diagnostics").json()
        assert diag2["problem_pages"] == diag1["problem_pages"]
        assert diag2["summary"] == diag1["summary"]

    # 跨“进程重启”：数据持久化，诊断结果仍一致
    with TestClient(app) as c2:
        diag3 = c2.get(f"/api/sampling-orders/{no}/diagnostics").json()
        assert diag3["registered_pages"] == 3000
        assert diag3["problem_pages"] == diag1["problem_pages"]
        listed = c2.get(f"/api/sampling-orders/{no}/pages").json()
        assert listed["count"] == 3000


def test_diagnostic_paths_in_openapi(client):
    spec = client.get("/openapi.json").json()
    for path in [
        "/api/sampling-orders/{order_no}/pages",
        "/api/sampling-orders/{order_no}/ocr-reports",
        "/api/sampling-orders/{order_no}/index-receipts",
        "/api/sampling-orders/{order_no}/diagnostics",
    ]:
        assert path in spec["paths"], path


def test_legacy_database_upgrades_without_data_loss(tmp_path):
    """旧版本数据库（只有抽样三表）启动新版应用后，诊断三表自动补齐且旧数据无损。"""
    import sqlite3

    from app import db

    legacy = tmp_path / "legacy.db"
    conn = sqlite3.connect(legacy)
    # 手工建旧版三表（与新 SCHEMA 中的定义保持兼容的最小结构）
    conn.executescript(
        """
        CREATE TABLE shelves (
            shelf_id TEXT PRIMARY KEY, current_version INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
        CREATE TABLE roster_versions (
            shelf_id TEXT NOT NULL, version INTEGER NOT NULL,
            box_numbers TEXT NOT NULL, n INTEGER NOT NULL,
            source TEXT NOT NULL DEFAULT 'api', created_at TEXT NOT NULL,
            PRIMARY KEY (shelf_id, version));
        CREATE TABLE sampling_orders (
            order_no TEXT PRIMARY KEY, shelf_id TEXT, roster_version INTEGER,
            status TEXT NOT NULL DEFAULT 'issued', n INTEGER NOT NULL, k INTEGER NOT NULL,
            seed TEXT, total_combinations TEXT NOT NULL, box_numbers TEXT NOT NULL,
            probabilities TEXT NOT NULL, sampled_positions TEXT NOT NULL,
            sampled_boxes TEXT NOT NULL, source TEXT NOT NULL DEFAULT 'inline',
            created_at TEXT NOT NULL);
        INSERT INTO shelves VALUES ('SHELF-OLD', 1, 't0', 't0');
        """
    )
    conn.commit()
    conn.close()

    # 新版应用在同一文件上 init_db（lifespan 也会执行一次，IF NOT EXISTS 幂等）
    conn = db.connect(str(legacy))
    db.init_db(conn)
    names = {
        r[0]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
        )
    }
    assert {"shelves", "roster_versions", "sampling_orders",
            "order_pages", "ocr_reports", "index_receipts"} <= names
    # 旧数据原样保留
    assert conn.execute(
        "SELECT current_version FROM shelves WHERE shelf_id='SHELF-OLD'"
    ).fetchone()[0] == 1
    conn.close()

    # 通过 HTTP 再确认升级后的库可正常使用诊断接口
    import os

    os.environ["ARCHIVE_DB"] = str(legacy)
    with TestClient(app) as c:
        order = _issue_order(c, boxes=["U1", "U2", "U3", "U4"], k=2, seed=1)
        pos = order["sampled_positions"][0]
        r = c.put(
            f"/api/sampling-orders/{order['order_no']}/pages",
            json={"pages": [{"position": pos, "page_no": "1", "scan_no": "S"}]},
        )
        assert r.status_code == 200, r.text
        diag = c.get(f"/api/sampling-orders/{order['order_no']}/diagnostics").json()
        assert diag["registered_pages"] == 1
