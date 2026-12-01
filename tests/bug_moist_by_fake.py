"""BUGFIX-08 乙路径红灯：总览不得把「无名锁」当齐套假绿。

口径（乙路径）：
    把无名锁视为锁意图影子草案的线索；正式口径零改，不计入齐套。
    本文件只造反绿断言，不落功能修复；不得与甲路径整笔拒写口径混用。

红灯断言：
    - 有 status='locked' 但 locked_by 为空/空白的扣湿单时，总览扣湿锁定数
      不得把它计入「已锁定齐套」；
    - 总览须单独暴露无名锁计数，供页面与交割口径对账；
    - 页面口径若把无名锁显示为 row-ok 等同齐套，即属假绿。
"""
from __future__ import annotations

import os
import sqlite3
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("PYTHONPATH", str(ROOT / "backend"))

import db as dbmod

dbmod.DB_PATH = ROOT / "data" / "test_bug_moist_by_fake.db"
if dbmod.DB_PATH.exists():
    dbmod.DB_PATH.unlink()

from app import app  # noqa: E402

FRONTEND_VIEW = ROOT / "frontend" / "js" / "views"


@pytest.fixture(scope="module")
def client():
    dbmod.init_db()
    with TestClient(app) as c:
        yield c


def auth(client, user="assayer", password="assay123"):
    r = client.post("/api/auth/login", json={"username": user, "password": password})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def test_dashboard_excludes_nameless_locked(client):
    """直接注入一行无名锁，总览不得把它当齐套。"""
    h = auth(client)
    code = f"MC-FAKE-{int(time.time())}"
    cut_pct = 5.5
    lot_id = 4

    conn = sqlite3.connect(dbmod.DB_PATH)
    try:
        cur = conn.execute(
            "INSERT INTO moisture_cuts(code,lot_id,status,cut_pct,locked_at,locked_by,note) "
            "VALUES(?,?,?,?,?,?,?)",
            (code, lot_id, "locked", cut_pct, time.time(), "", "无名锁埋点"),
        )
        cut_id = cur.lastrowid
        total_locked = conn.execute(
            "SELECT COUNT(*) FROM moisture_cuts WHERE status='locked'"
        ).fetchone()[0]
        conn.commit()
    finally:
        conn.close()

    d = client.get("/api/dashboard", headers=h).json()
    assert d["moisture_locked"] < total_locked, "总览把无名锁计入齐套（假绿）"
    assert d.get("moisture_locked_nameless", 0) >= 1, "总览未暴露无名锁计数"

    rows = client.get("/api/moisture", headers=h).json()
    row = next(r for r in rows if r["id"] == cut_id)
    assert row["status"] == "locked"
    assert not (row.get("locked_by") or "").strip()
    assert row.get("locked_by_named") is False, "扣湿台账未标注无名锁"
    assert row.get("nameless_lock") is True, "扣湿台账未把无名锁标记出来"


def test_moisture_view_does_not_green_nameless_lock():
    """页面侧：无名锁不得只凭 status 判为齐套绿。"""
    src = (FRONTEND_VIEW / "moisture_view.js").read_text(encoding="utf-8")
    assert "locked_by" in src, "扣湿页未展示锁定人"
    row_class = src.split("rowClass(row)", 1)[1].split("},", 1)[0]
    assert "locked_by_named" in row_class, "rowClass 未按锁定人判齐套"
    assert '=== "locked"' in row_class and 'return "row-ok"' in row_class, "rowClass 结构异常"
