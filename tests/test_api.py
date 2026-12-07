"""HTTP 层端到端测试：发单、精确概率、退回指出盒号、换报快照不变、HT 回推、持久化。"""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from app.main import app


def test_health(client):
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"
    assert r.json()["database"] == "ok"


def test_full_flow_roster_then_order_and_reretrieve(client):
    boxes = ["盒甲", "盒乙", "盒丙", "盒丁"]
    r = client.put(
        "/api/shelves/SHELF-1/roster",
        json={"box_numbers": boxes},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["version"] == 1
    assert body["n"] == 4
    assert body["box_numbers"] == boxes

    # 也接受 POST 换报别名
    r2 = client.post("/api/shelves/SHELF-1/roster", json={"boxes": boxes})
    assert r2.status_code == 200
    assert r2.json()["version"] == 2

    r = client.post(
        "/api/shelves/SHELF-1/orders",
        json={"k": 2, "seed": 20261206},
    )
    assert r.status_code == 200, r.text
    order = r.json()
    assert order["ok"] is True
    order_no = order["order_no"]
    assert order_no.startswith("SP-")
    assert order["n"] == 4 and order["k"] == 2
    assert order["total_valid_combinations"] == "3"
    assert order["inclusion_probability_fractions"] == ["2/3", "1/3", "1/3", "2/3"]
    assert [p["box_no"] for p in order["probabilities"]] == boxes
    # 抽中组合法：位置不相邻
    pos = order["sampled_positions"]
    assert all(b - a >= 2 for a, b in zip(pos, pos[1:]))
    assert [boxes[p - 1] for p in pos] == order["sampled_boxes"]

    # 同种子可复现
    r_again = client.post(
        "/api/shelves/SHELF-1/orders", json={"k": 2, "seed": 20261206}
    )
    assert r_again.json()["sampled_positions"] == pos

    # 按单号重取：内容与发单返回一致
    g = client.get(f"/api/sampling-orders/{order_no}")
    assert g.status_code == 200
    assert g.json()["order_no"] == order_no
    assert g.json()["box_numbers"] == boxes
    assert g.json()["inclusion_probability_fractions"] == ["2/3", "1/3", "1/3", "2/3"]
    assert g.json()["sampled_positions"] == pos

    # 别名路由同样可取
    assert client.get(f"/api/orders/{order_no}").status_code == 200
    assert client.get(f"/api/sampling/{order_no}").status_code == 200


def test_reject_unsamplable_boxes_names_them(client):
    r = client.post(
        "/api/sampling-orders",
        json={"box_numbers": ["A", "B", "C"], "k": 2},
    )
    assert r.status_code == 422
    body = r.json()
    assert body["code"] == "UNSAMPLABLE_BOXES"
    assert body["unsamplable_boxes"] == ["B"]
    assert body["unsamplable_positions"] == [2]
    assert "B" in body["message"]

    # 拒绝后不应产生单号
    assert "order_no" not in body


def test_reject_k_too_large(client):
    r = client.post(
        "/api/sampling-orders",
        json={"box_numbers": ["A", "B", "C"], "sample_size": 3},
    )
    assert r.status_code == 422
    body = r.json()
    assert body["code"] == "NO_VALID_COMBINATION"
    assert body["max_feasible_k"] == 2


def test_reject_empty_and_too_many(client):
    r = client.post("/api/sampling-orders", json={"box_numbers": [], "k": 1})
    assert r.status_code == 422

    too_many = [f"B{i:03d}" for i in range(101)]
    r = client.post("/api/sampling-orders", json={"boxes": too_many, "count": 1})
    assert r.status_code == 422
    assert "100" in r.text


def test_numeric_box_numbers_normalized(client):
    r = client.post(
        "/api/sampling-orders",
        json={"box_numbers": [1, 2, 3, 4], "k": 2, "seed": 1},
    )
    assert r.status_code == 200, r.text
    order = r.json()
    assert order["box_numbers"] == ["1", "2", "3", "4"]
    assert all(isinstance(p["box_no"], str) for p in order["probabilities"])


def test_roster_replacement_keeps_old_order_snapshot(client):
    v1_boxes = ["V1-A", "V1-B", "V1-C", "V1-D"]
    r = client.put("/api/shelves/SHELF-SNAP/roster", json={"box_numbers": v1_boxes})
    assert r.json()["version"] == 1

    o1 = client.post(
        "/api/shelves/SHELF-SNAP/orders", json={"k": 2, "seed": 7}
    ).json()
    no1 = o1["order_no"]
    assert o1["roster_version"] == 1
    assert o1["inclusion_probability_fractions"] == ["2/3", "1/3", "1/3", "2/3"]

    # 整架换报为 6 盒新版本
    v2_boxes = [f"V2-{i}" for i in range(1, 7)]
    r = client.put("/api/shelves/SHELF-SNAP/roster", json={"box_numbers": v2_boxes})
    assert r.status_code == 200
    assert r.json()["version"] == 2
    assert r.json()["box_numbers"] == v2_boxes

    # 当前底册已是 v2
    cur = client.get("/api/shelves/SHELF-SNAP/roster").json()
    assert cur["version"] == 2 and cur["box_numbers"] == v2_boxes

    # 旧单重取：仍是 v1 的盒号与概率
    old = client.get(f"/api/sampling-orders/{no1}").json()
    assert old["box_numbers"] == v1_boxes
    assert old["roster_version"] == 1
    assert old["inclusion_probability_fractions"] == ["2/3", "1/3", "1/3", "2/3"]
    assert old["sampled_boxes"] == o1["sampled_boxes"]

    # 新单基于 v2：n=6,k=3 共 C(4,3)=4 组合，概率和为 3
    o2 = client.post(
        "/api/shelves/SHELF-SNAP/orders", json={"k": 3, "seed": 8}
    ).json()
    assert o2["n"] == 6 and o2["total_valid_combinations"] == "4"
    frac_sum = sum(
        __import__("fractions").Fraction(p["numerator"], p["denominator"])
        for p in o2["probabilities"]
    )
    assert frac_sum == 3


def test_inline_order_with_shelf_id_registers_roster(client):
    payload = {"shelf_id": "SHELF-INLINE", "box_numbers": ["X1", "X2", "X3", "X4"], "k": 2}
    r = client.post("/api/sampling-orders", json=payload)
    assert r.status_code == 200, r.text
    order = r.json()
    assert order["shelf_id"] == "SHELF-INLINE"
    assert order["roster_version"] == 1
    roster = client.get("/api/shelves/SHELF-INLINE/roster")
    assert roster.status_code == 200
    assert roster.json()["box_numbers"] == payload["box_numbers"]

    # 列表接口能看到档架与单据
    shelves = client.get("/api/shelves").json()["shelves"]
    assert any(s["shelf_id"] == "SHELF-INLINE" for s in shelves)
    orders = client.get("/api/sampling-orders", params={"shelf_id": "SHELF-INLINE"}).json()
    assert orders["count"] >= 1
    assert orders["orders"][0]["order_no"] == order["order_no"]


def test_get_missing_order_404(client):
    r = client.get("/api/sampling-orders/SP-NOPE-00000000")
    assert r.status_code == 404
    assert r.json()["code"] == "ORDER_NOT_FOUND"


def test_ht_estimate_roundtrip(client):
    boxes = ["H1", "H2", "H3", "H4"]
    order = client.post(
        "/api/sampling-orders", json={"box_numbers": boxes, "k": 2, "seed": 3}
    ).json()
    sampled = order["sampled_boxes"]
    probs = {p["box_no"]: p["inclusion_probability"] for p in order["probabilities"]}

    # 两个抽中盒：一个有错录（value=1），一个无错录（value=0）
    observations = [
        {"box_no": sampled[0], "misrecorded": True},
        {"box_no": sampled[1], "error_records": 2, "records_checked": 4},
    ]
    r = client.post(
        f"/api/sampling-orders/{order['order_no']}/ht-estimate",
        json={"observations": observations},
    )
    assert r.status_code == 200, r.text
    est = r.json()
    from fractions import Fraction

    expected_total = Fraction(1, 1) / Fraction(probs[sampled[0]]) + Fraction(2, 4) / Fraction(
        probs[sampled[1]]
    )

    def frac_text(f: Fraction) -> str:
        return str(f.numerator) if f.denominator == 1 else f"{f.numerator}/{f.denominator}"

    assert est["estimated_total"] == frac_text(expected_total)
    assert est["estimated_rate_float"] == pytest.approx(float(expected_total / 4))

    # 缺少一个抽中盒的观测 -> 422
    r2 = client.post(
        f"/api/sampling-orders/{order['order_no']}/ht-estimate",
        json={"observations": [{"box_no": sampled[0], "value": 1}]},
    )
    assert r2.status_code == 422
    assert r2.json()["code"] == "MISSING_AUDIT_OBSERVATIONS"

    # 给未抽中的盒录观测 -> 422
    other = next(b for b in boxes if b not in sampled)
    r3 = client.post(
        f"/api/sampling-orders/{order['order_no']}/ht-estimate",
        json={"observations": [
            {"box_no": b, "value": 0} for b in sampled
        ] + [{"box_no": other, "value": 1}]},
    )
    assert r3.status_code == 422
    assert r3.json()["code"] == "BOX_NOT_IN_SAMPLE"


def test_order_persists_across_client_restart(db_file):
    # 第一个“进程”：发单
    with TestClient(app) as c1:
        r = c1.post(
            "/api/sampling-orders",
            json={"box_numbers": ["P1", "P2", "P3"], "k": 1, "seed": 5},
        )
        assert r.status_code == 200
        no = r.json()["order_no"]
        snapshot = r.json()

    # 第二个“进程”：新连接同一 SQLite 文件，单号仍可重取且快照一致
    with TestClient(app) as c2:
        g = c2.get(f"/api/sampling-orders/{no}")
        assert g.status_code == 200
        got = g.json()
        assert got["box_numbers"] == snapshot["box_numbers"]
        assert got["probabilities"] == snapshot["probabilities"]
        assert got["sampled_boxes"] == snapshot["sampled_boxes"]


def test_openapi_docs_available(client):
    assert client.get("/docs").status_code == 200
    spec = client.get("/openapi.json").json()
    paths = set(spec["paths"])
    for required in [
        "/api/shelves/{shelf_id}/roster",
        "/api/shelves/{shelf_id}/orders",
        "/api/sampling-orders",
        "/api/sampling-orders/{order_no}",
        "/api/sampling-orders/{order_no}/ht-estimate",
        "/health",
    ]:
        assert required in paths, required


def test_compose_and_dockerfile_present_and_valid():
    import pathlib

    import yaml

    root = pathlib.Path(__file__).resolve().parents[1]
    compose = yaml.safe_load((root / "docker-compose.yml").read_text(encoding="utf-8"))
    assert "archive-sampling" in compose["services"]
    svc = compose["services"]["archive-sampling"]
    assert svc["ports"] == ["8000:8000"]
    assert "archive-data" in compose.get("volumes", {})
    dockerfile = (root / "Dockerfile").read_text(encoding="utf-8")
    assert "FROM python:3.12-slim" in dockerfile
    assert '"uvicorn", "app.main:app"' in dockerfile
    reqs = (root / "requirements.txt").read_text(encoding="utf-8")
    assert "fastapi" in reqs and "uvicorn" in reqs


def test_order_on_unknown_shelf_404(client):
    r = client.post("/api/shelves/NO-SUCH/orders", json={"k": 1})
    assert r.status_code == 404
    assert r.json()["code"] == "ROSTER_NOT_FOUND"


def test_invalid_shelf_id_rejected(client):
    r = client.put("/api/shelves/bad%20shelf!/roster", json={"box_numbers": ["A"]})
    assert r.status_code == 422
    assert r.json()["code"] == "INVALID_SHELF_ID"


def test_string_seed_and_object_form_boxes(client):
    r = client.post(
        "/api/sampling-orders",
        json={
            "box_numbers": [
                {"box_no": "OBJ-1"}, {"box_no": "OBJ-2"},
                {"box_no": "OBJ-3"}, {"box_no": "OBJ-4"},
            ],
            "k": 2,
            "seed": "archive-seed-x",
        },
    )
    assert r.status_code == 200, r.text
    order = r.json()
    assert order["box_numbers"] == ["OBJ-1", "OBJ-2", "OBJ-3", "OBJ-4"]
    assert order["seed"] == "archive-seed-x"
    assert order["inclusion_probability_fractions"] == ["2/3", "1/3", "1/3", "2/3"]


def test_max_100_boxes_accepted(client):
    boxes = [f"M{i:03d}" for i in range(100)]
    r = client.post("/api/sampling-orders", json={"box_numbers": boxes, "k": 50, "seed": 1})
    assert r.status_code == 200, r.text
    order = r.json()
    assert order["n"] == 100 and len(order["probabilities"]) == 100
    assert len(order["sampled_positions"]) == 50


def test_ledger_and_sampling_route_aliases(client):
    r = client.put("/api/ledgers/LEDGER-1", json={"box_numbers": ["L1", "L2", "L3", "L4"]})
    assert r.status_code == 200, r.text
    assert r.json()["version"] == 1
    g = client.get("/api/ledgers/LEDGER-1")
    assert g.status_code == 200 and g.json()["box_numbers"] == ["L1", "L2", "L3", "L4"]

    r = client.post("/api/sampling", json={"boxes": ["A", "B", "C", "D"], "count": 2})
    assert r.status_code == 200, r.text
    no = r.json()["order_no"]
    g2 = client.get(f"/api/sampling/{no}")
    assert g2.status_code == 200 and g2.json()["order_no"] == no
