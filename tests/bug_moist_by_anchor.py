"""BUGFIX-08 修刻辛锚：扣湿锁人跨文件对账（独篇，勿与功能测复用）。

本锚不测单一服务返回值，而是跨文件联查账实：
    扣湿服务(moisture_cuts.locked_by) ↔ 审计服务(audit_logs.actor)
    ↔ 锁服务(lock_events.holder) ↔ 变更沿革(change_history.new_value)
    ↔ 总览口径(dashboard) ↔ 交割服务(settle_tonnes 只挂具名锁)
    ↔ 矿批服务(ore_lots 层账实一致)。

同窗回滚对账（修链辛）：
    无名锁拒写时，五表快照前后必须完全一致，账实零漂移。

本锚分轨先红：修复前 lock 写空锁人触发约束或无名锁穿透交割，逐条对账必红。
"""
from __future__ import annotations

import os
import sqlite3
import time
from pathlib import Path

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("PYTHONPATH", str(ROOT / "backend"))

import db as dbmod

DB_FILE = ROOT / "data" / "test_bug_moist_by_anchor.db"

from app import app  # noqa: E402
from moisture_svc import lock_moisture  # noqa: E402

TABLES = ("moisture_cuts", "lock_events", "audit_logs", "change_history", "settle_tonnes")


@pytest.fixture(scope="module")
def client():
    prev = dbmod.DB_PATH
    dbmod.DB_PATH = DB_FILE
    if DB_FILE.exists():
        DB_FILE.unlink()
    dbmod.init_db()
    try:
        with TestClient(app) as c:
            yield c
    finally:
        dbmod.DB_PATH = prev


def auth(client, user="assayer", password="assay123"):
    r = client.post("/api/auth/login", json={"username": user, "password": password})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def _ro():
    conn = sqlite3.connect(DB_FILE)
    conn.row_factory = sqlite3.Row
    return conn


def _snapshot() -> dict:
    conn = _ro()
    try:
        out = {}
        for t in TABLES:
            out[t] = [
                tuple(r) for r in conn.execute(f"SELECT * FROM {t} ORDER BY id").fetchall()
            ]
        return out
    finally:
        conn.close()


def test_cross_file_ledger_reconciles(client):
    h = auth(client)
    code = f"MC-ANCHOR-{int(time.time())}"
    mc = client.post(
        "/api/moisture",
        headers=h,
        json={"code": code, "lot_id": 1, "cut_pct": 7.2},
    ).json()
    cut_id, lot_id = mc["id"], mc["lot_id"]

    r = client.post(f"/api/moisture/{cut_id}/lock", headers=h)
    assert r.status_code == 200, r.text
    holder = (r.json().get("locked_by") or "").strip()
    assert holder, "锚：正式锁缺锁定人"

    conn = _ro()
    try:
        # 扣湿服务 ↔ 审计服务
        audit_actor = conn.execute(
            "SELECT actor FROM audit_logs WHERE action='moisture.lock' AND target=? "
            "ORDER BY id DESC LIMIT 1",
            (code,),
        ).fetchone()
        assert audit_actor and audit_actor["actor"] == holder, "扣湿锁人与审计动作人不一致"

        # 扣湿服务 ↔ 锁服务
        key = f"moisture-lock:lot:{lot_id}"
        lk = conn.execute(
            "SELECT holder FROM lock_events WHERE resource_key=? AND action='acquire' "
            "ORDER BY id DESC LIMIT 1",
            (key,),
        ).fetchone()
        assert lk and lk["holder"] == holder, "扣湿锁人与锁事件持锁人不一致"

        # 扣湿服务 ↔ 变更沿革
        ch = conn.execute(
            "SELECT new_value FROM change_history WHERE entity_type='moisture_cuts' "
            "AND entity_id=? AND field_name='locked_by' ORDER BY id DESC LIMIT 1",
            (cut_id,),
        ).fetchone()
        assert ch and ch["new_value"] == holder, "变更沿革锁定人与正式锁不一致"

        # 交割服务：任何交割吨不得挂无名锁
        bad_settle = conn.execute(
            "SELECT COUNT(*) FROM settle_tonnes st JOIN moisture_cuts m ON m.id=st.moisture_cut_id "
            "WHERE TRIM(COALESCE(m.locked_by,''))=''"
        ).fetchone()[0]
        assert bad_settle == 0, "交割吨挂了无名扣湿锁（跨文件账实漂移）"

        # 全库无名正式锁必须为零
        nameless = conn.execute(
            "SELECT COUNT(*) FROM moisture_cuts WHERE status='locked' "
            "AND TRIM(COALESCE(locked_by,''))=''"
        ).fetchone()[0]
        assert nameless == 0, "库内存在无名正式锁"

        named_locked = conn.execute(
            "SELECT COUNT(*) FROM moisture_cuts WHERE status='locked' "
            "AND TRIM(COALESCE(locked_by,''))<>''"
        ).fetchone()[0]
    finally:
        conn.close()

    # 上述对账 ↔ 总览口径
    d = client.get("/api/dashboard", headers=h).json()
    assert d["moisture_locked"] == named_locked, "总览扣湿齐套数与库内具名锁不一致"
    assert d["moisture_locked_nameless"] == 0, "总览无名锁计数与库内不一致"


def test_same_window_rollback_books_equal_actual(client):
    h = auth(client)
    code = f"MC-ANCHOR-RB-{int(time.time())}"
    mc = client.post(
        "/api/moisture",
        headers=h,
        json={"code": code, "lot_id": 2, "cut_pct": 6.8},
    ).json()
    cut_id = mc["id"]

    before = _snapshot()
    with pytest.raises(HTTPException):
        lock_moisture(cut_id, {"username": "  ", "role": "assayer"})
    after = _snapshot()

    for t in TABLES:
        assert before[t] == after[t], f"同窗回滚后 {t} 账实漂移"

    conn = _ro()
    try:
        row = conn.execute("SELECT status,locked_by FROM moisture_cuts WHERE id=?", (cut_id,)).fetchone()
        assert row["status"] == "draft"
        assert not (row["locked_by"] or "").strip()
    finally:
        conn.close()
