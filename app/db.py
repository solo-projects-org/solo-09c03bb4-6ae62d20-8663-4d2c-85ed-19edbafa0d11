"""SQLite 持久层：档架底册版本与已发抽查单快照。

设计要点
--------
* ``roster_versions`` 保留同一档架的每次整架换报（版本号递增），
  ``shelves.current_version`` 指向当前底册。
* ``sampling_orders`` 在发单时把当时的盒号顺序、每盒精确概率、抽中位置/盒号
  整体 JSON 快照落库；之后底册如何换报，按单号重取都返回发单当时的内容。
"""

from __future__ import annotations

import json
import os
import sqlite3
import uuid
from datetime import datetime, timezone
from typing import Any, Sequence

SCHEMA = """
CREATE TABLE IF NOT EXISTS shelves (
    shelf_id         TEXT PRIMARY KEY,
    current_version  INTEGER NOT NULL DEFAULT 0,
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS roster_versions (
    shelf_id     TEXT NOT NULL,
    version      INTEGER NOT NULL,
    box_numbers  TEXT NOT NULL,          -- JSON 数组：按摆放顺序的盒号
    n            INTEGER NOT NULL,
    source       TEXT NOT NULL DEFAULT 'api',
    created_at   TEXT NOT NULL,
    PRIMARY KEY (shelf_id, version),
    FOREIGN KEY (shelf_id) REFERENCES shelves(shelf_id)
);

CREATE TABLE IF NOT EXISTS sampling_orders (
    order_no             TEXT PRIMARY KEY,
    shelf_id             TEXT,
    roster_version       INTEGER,
    status               TEXT NOT NULL DEFAULT 'issued',
    n                    INTEGER NOT NULL,
    k                    INTEGER NOT NULL,
    seed                 TEXT,
    total_combinations   TEXT NOT NULL,  -- 大整数十进制字符串
    box_numbers          TEXT NOT NULL,  -- 发单时全量盒号顺序快照
    probabilities        TEXT NOT NULL, -- 每盒精确概率快照
    sampled_positions    TEXT NOT NULL,
    sampled_boxes        TEXT NOT NULL,
    source               TEXT NOT NULL DEFAULT 'inline',
    created_at           TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_orders_shelf ON sampling_orders(shelf_id, created_at);
CREATE INDEX IF NOT EXISTS idx_orders_created ON sampling_orders(created_at);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def db_path() -> str:
    return os.environ.get("ARCHIVE_DB", os.path.join(os.getcwd(), "data", "archive.db"))


def connect(path: str | None = None) -> sqlite3.Connection:
    path = path or db_path()
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def init_db(conn: sqlite3.Connection | None = None) -> None:
    own = conn is None
    conn = conn or connect()
    try:
        conn.executescript(SCHEMA)
        conn.commit()
    finally:
        if own:
            conn.close()


# ---------------------------------------------------------------------------
# 底册
# ---------------------------------------------------------------------------

def replace_roster(
    conn: sqlite3.Connection,
    shelf_id: str,
    box_numbers: Sequence[str],
    *,
    source: str = "api",
) -> dict[str, Any]:
    """整架换报：写入一个新版本并把 shelves.current_version 指向它。"""
    ts = now_iso()
    row = conn.execute(
        "SELECT current_version FROM shelves WHERE shelf_id = ?", (shelf_id,)
    ).fetchone()
    if row is None:
        version = 1
        conn.execute(
            "INSERT INTO shelves(shelf_id, current_version, created_at, updated_at) "
            "VALUES (?, ?, ?, ?)",
            (shelf_id, version, ts, ts),
        )
    else:
        version = int(row["current_version"]) + 1
        conn.execute(
            "UPDATE shelves SET current_version = ?, updated_at = ? WHERE shelf_id = ?",
            (version, ts, shelf_id),
        )
    conn.execute(
        "INSERT INTO roster_versions(shelf_id, version, box_numbers, n, source, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (shelf_id, version, json.dumps(list(box_numbers), ensure_ascii=False),
         len(box_numbers), source, ts),
    )
    conn.commit()
    return {
        "shelf_id": shelf_id,
        "version": version,
        "n": len(box_numbers),
        "box_numbers": list(box_numbers),
        "source": source,
        "created_at": ts,
    }


def get_current_roster(conn: sqlite3.Connection, shelf_id: str) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT rv.box_numbers, rv.n, rv.version, rv.created_at, rv.source "
        "FROM roster_versions rv JOIN shelves s ON s.shelf_id = rv.shelf_id "
        "WHERE rv.shelf_id = ? AND rv.version = s.current_version",
        (shelf_id,),
    ).fetchone()
    if row is None:
        return None
    return {
        "shelf_id": shelf_id,
        "version": int(row["version"]),
        "n": int(row["n"]),
        "box_numbers": json.loads(row["box_numbers"]),
        "source": row["source"],
        "created_at": row["created_at"],
    }


def list_shelves(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT s.shelf_id, s.current_version, s.updated_at, rv.n "
        "FROM shelves s LEFT JOIN roster_versions rv "
        "ON rv.shelf_id = s.shelf_id AND rv.version = s.current_version "
        "ORDER BY s.updated_at DESC"
    ).fetchall()
    return [
        {
            "shelf_id": r["shelf_id"],
            "current_version": int(r["current_version"]),
            "n": r["n"],
            "updated_at": r["updated_at"],
        }
        for r in rows
    ]


# ---------------------------------------------------------------------------
# 抽查单
# ---------------------------------------------------------------------------

def generate_order_no(conn: sqlite3.Connection) -> str:
    today = datetime.now(timezone.utc).strftime("%Y%m%d")
    for _ in range(16):
        order_no = f"SP-{today}-{uuid.uuid4().hex[:8].upper()}"
        exists = conn.execute(
            "SELECT 1 FROM sampling_orders WHERE order_no = ?", (order_no,)
        ).fetchone()
        if not exists:
            return order_no
    raise RuntimeError("无法生成唯一抽查单号")


def insert_order(conn: sqlite3.Connection, record: dict[str, Any]) -> dict[str, Any]:
    order_no = record.get("order_no") or generate_order_no(conn)
    conn.execute(
        """
        INSERT INTO sampling_orders(
            order_no, shelf_id, roster_version, status, n, k, seed,
            total_combinations, box_numbers, probabilities,
            sampled_positions, sampled_boxes, source, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            order_no,
            record.get("shelf_id"),
            record.get("roster_version"),
            record.get("status", "issued"),
            record["n"],
            record["k"],
            record.get("seed"),
            str(record["total_combinations"]),
            json.dumps(record["box_numbers"], ensure_ascii=False),
            json.dumps(record["probabilities"], ensure_ascii=False),
            json.dumps(record["sampled_positions"]),
            json.dumps(record["sampled_boxes"], ensure_ascii=False),
            record.get("source", "inline"),
            record["created_at"],
        ),
    )
    conn.commit()
    return get_order(conn, order_no)  # type: ignore[return-value]


def _row_to_order(row: sqlite3.Row) -> dict[str, Any]:
    probabilities = json.loads(row["probabilities"])
    box_numbers = json.loads(row["box_numbers"])
    sampled_positions = json.loads(row["sampled_positions"])
    sampled_boxes = json.loads(row["sampled_boxes"])
    return {
        "order_no": row["order_no"],
        "order_id": row["order_no"],
        "status": row["status"],
        "shelf_id": row["shelf_id"],
        "roster_version": row["roster_version"],
        "created_at": row["created_at"],
        "n": row["n"],
        "k": row["k"],
        "sample_size": row["k"],
        "seed": row["seed"],
        "sampling_method": "uniform_one_combination_among_all_without_adjacent_positions",
        "constraint": "no_two_selected_positions_adjacent",
        "total_valid_combinations": row["total_combinations"],
        "total_combinations": row["total_combinations"],
        "box_numbers": box_numbers,
        "probabilities": probabilities,
        # 便于不同调用方按位置/盒号直接取用
        "inclusion_probabilities": [p["probability"] for p in probabilities],
        "inclusion_probability_fractions": [p["inclusion_probability"] for p in probabilities],
        "probability_by_box": {p["box_no"]: p["inclusion_probability"] for p in probabilities},
        "sampled_positions": sampled_positions,
        "sampled_boxes": sampled_boxes,
        "selected_box_numbers": sampled_boxes,
        "sample": [
            {"position": pos, "box_no": box_no}
            for pos, box_no in zip(sampled_positions, sampled_boxes)
        ],
        "source": row["source"],
        "ht_note": (
            "每盒 inclusion_probability 为该盒在所有合法组合中的精确入样概率；"
            "回推整架错录率可用 Horvitz-Thompson 估计："
            "R_hat = (1/n) * Σ_{i∈抽中} y_i / p_i。"
        ),
    }


def get_order(conn: sqlite3.Connection, order_no: str) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT * FROM sampling_orders WHERE order_no = ?", (order_no,)
    ).fetchone()
    return _row_to_order(row) if row is not None else None


def list_orders(
    conn: sqlite3.Connection, shelf_id: str | None = None, limit: int = 100
) -> list[dict[str, Any]]:
    limit = max(1, min(int(limit), 500))
    if shelf_id:
        rows = conn.execute(
            "SELECT * FROM sampling_orders WHERE shelf_id = ? "
            "ORDER BY created_at DESC, rowid DESC LIMIT ?",
            (shelf_id, limit),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM sampling_orders ORDER BY created_at DESC, rowid DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [_row_to_order(r) for r in rows]
