"""BUGFIX-08 甲路径红灯：扣湿 lock 缺锁定人不得写入正式锁。

口径（甲路径，扣湿锁人修复口径）：
    无锁定人则扣湿 lock 整笔拒写并回滚，正式锁零增。
    本文件只盯甲路径，不采用影子草案口径（乙路径），两者不得混用。

红灯断言：
    - 夹具「lock 无 locked_by」：lock 过后存储层不得存在 status='locked'
      且 locked_by 为空的行；成功 lock 必须在同一笔写里落下 locked_by 与 locked_at；
    - 交割侧：拿无名锁当已锁定仍回写交割吨，属账实漂移，必须拒写；
    - 拿不到锁人（空/空白用户名）时整笔拒写，不产生正式锁，也不写 lock 事件。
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

DB_FILE = ROOT / "data" / "test_bug_moist_by_red.db"

from app import app  # noqa: E402
from moisture_svc import lock_moisture  # noqa: E402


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


def _draft_cut(lot_id: int) -> sqlite3.Row:
    conn = _ro()
    try:
        row = conn.execute(
            "SELECT * FROM moisture_cuts WHERE lot_id=? AND status='draft' ORDER BY id LIMIT 1",
            (lot_id,),
        ).fetchone()
        assert row is not None, f"夹具缺失：矿批 {lot_id} 无 draft 扣湿单"
        return row
    finally:
        conn.close()


def test_lock_writes_locked_by_same_window(client):
    """复现夹具「lock 无 locked_by」：锁后正式锁必须带锁定人与时刻。"""
    h = auth(client)
    cut = _draft_cut(1)
    cut_id, lot_id = cut["id"], cut["lot_id"]

    conn = _ro()
    try:
        before_locked = conn.execute(
            "SELECT COUNT(*) FROM moisture_cuts WHERE status='locked'"
        ).fetchone()[0]
        before_named = conn.execute(
            "SELECT COUNT(*) FROM moisture_cuts WHERE status='locked' "
            "AND TRIM(COALESCE(locked_by,''))<>''"
        ).fetchone()[0]
    finally:
        conn.close()

    r = client.post(f"/api/moisture/{cut_id}/lock", headers=h)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "locked"
    assert (body["locked_by"] or "").strip() == "assayer", "扣湿锁缺锁定人"
    assert body["locked_at"], "扣湿锁缺锁定时刻"

    conn = _ro()
    try:
        row = conn.execute("SELECT * FROM moisture_cuts WHERE id=?", (cut_id,)).fetchone()
        assert row["status"] == "locked"
        assert (row["locked_by"] or "").strip() == "assayer", "存储层正式锁无锁定人"
        assert row["locked_at"], "存储层正式锁无时刻"

        nameless = conn.execute(
            "SELECT COUNT(*) FROM moisture_cuts WHERE status='locked' "
            "AND TRIM(COALESCE(locked_by,''))=''"
        ).fetchone()[0]
        assert nameless == 0, "存在无锁定人的正式扣湿锁（账实漂移）"

        locked_now = conn.execute(
            "SELECT COUNT(*) FROM moisture_cuts WHERE status='locked'"
        ).fetchone()[0]
        named_now = conn.execute(
            "SELECT COUNT(*) FROM moisture_cuts WHERE status='locked' "
            "AND TRIM(COALESCE(locked_by,''))<>''"
        ).fetchone()[0]
        assert locked_now == before_locked + 1
        assert named_now == before_named + 1

        events = conn.execute(
            "SELECT holder,action FROM lock_events WHERE resource_key=? ORDER BY id",
            (f"moisture-lock:lot:{lot_id}",),
        ).fetchall()
        assert any(
            e["action"] == "acquire" and e["holder"] == "assayer" for e in events
        ), "扣湿锁未登记持锁人"

        changes = conn.execute(
            "SELECT field_name,old_value,new_value FROM change_history "
            "WHERE entity_type='moisture_cuts' AND entity_id=? ORDER BY id",
            (cut_id,),
        ).fetchall()
        by_field = {c["field_name"]: c for c in changes}
        assert "status" in by_field and by_field["status"]["new_value"] == "locked"
        assert "locked_by" in by_field, "变更沿革未记录锁定人"
        assert by_field["locked_by"]["new_value"] == "assayer"
    finally:
        conn.close()


def test_settle_refuses_nameless_lock(client):
    """交割侧甲路径：locked 正式但无 locked_by 仍写入 → 必须拒写。"""
    h = auth(client)
    lot_id, cert_id = 3, 2
    code = f"MC-NAMELESS-{int(time.time())}"
    conn = sqlite3.connect(DB_FILE)
    try:
        cur = conn.execute(
            "INSERT INTO moisture_cuts(code,lot_id,status,cut_pct,locked_at,locked_by,note) "
            "VALUES(?,?,?,?,?,?,?)",
            (code, lot_id, "locked", 8.0, time.time(), "", "无名锁交割埋点"),
        )
        cut_id = cur.lastrowid
        conn.commit()
    finally:
        conn.close()

    r = client.post(
        "/api/settle/post",
        headers=h,
        json={
            "code": f"ST-NAMELESS-{int(time.time())}",
            "lot_id": lot_id,
            "grade_cert_id": cert_id,
            "moisture_cut_id": cut_id,
        },
    )
    assert r.status_code == 409, r.text
    assert "锁定人" in r.text

    conn = _ro()
    try:
        posted = conn.execute(
            "SELECT COUNT(*) FROM settle_tonnes WHERE moisture_cut_id=?", (cut_id,)
        ).fetchone()[0]
        assert posted == 0, "无名锁仍回写交割吨（账实漂移）"
    finally:
        conn.close()


def test_blank_holder_refused_with_rollback(client):
    """禁空锁定人：拿不到锁人时整笔拒写，正式锁零增。"""
    h = auth(client)
    lot_id = 2
    code = f"MC-RED-{int(time.time())}"
    mc = client.post(
        "/api/moisture",
        headers=h,
        json={"code": code, "lot_id": lot_id, "cut_pct": 6.6},
    ).json()
    cut_id = mc["id"]

    conn = _ro()
    try:
        before = conn.execute(
            "SELECT COUNT(*) FROM moisture_cuts WHERE status='locked'"
        ).fetchone()[0]
    finally:
        conn.close()

    with pytest.raises(HTTPException) as ei:
        lock_moisture(cut_id, {"username": "   ", "role": "assayer"})
    assert ei.value.status_code == 409

    conn = _ro()
    try:
        row = conn.execute("SELECT * FROM moisture_cuts WHERE id=?", (cut_id,)).fetchone()
        assert row["status"] == "draft", "空锁人不应升级为正式锁"
        assert not (row["locked_by"] or "").strip()
        after = conn.execute(
            "SELECT COUNT(*) FROM moisture_cuts WHERE status='locked'"
        ).fetchone()[0]
        assert after == before, "拒写后正式锁必须零增（整笔回滚）"
        ev = conn.execute(
            "SELECT COUNT(*) FROM lock_events WHERE resource_key=?",
            (f"moisture-lock:lot:{lot_id}",),
        ).fetchone()[0]
        assert ev == 0, "拒写不得留下扣湿持锁登记"
    finally:
        conn.close()
