"""BUGFIX-08 争用红灯：并发争抢「扣湿锁人修锁」，败方不得升正式。

并发位：扣湿锁人以矿批为争用键（moisture-lock:lot:<id>）。
    双请求同窗争抢时，只允许一方落正式锁且必须具名；
    败方只留 denied 痕，不得把草稿升成 locked，也不得写无名锁；
    争用键可稽（acquire 与 denied 都在 lock_events 留痕）。
"""
from __future__ import annotations

import os
import sqlite3
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("PYTHONPATH", str(ROOT / "backend"))

import db as dbmod

DB_FILE = ROOT / "data" / "test_bug_moist_by_race.db"

from app import app  # noqa: E402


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


def auth(client, user, password):
    r = client.post("/api/auth/login", json={"username": user, "password": password})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def _ro():
    conn = sqlite3.connect(DB_FILE)
    conn.row_factory = sqlite3.Row
    return conn


def race_bug_moist_by(client):
    """并发双请求：保证金批扣湿锁只落一具名正式锁，败方零升。"""
    admin = auth(client, "admin", "admin123")
    assayer = auth(client, "assayer", "assay123")
    stamp = int(time.time() * 1000)

    lot = client.post(
        "/api/lots",
        headers=admin,
        json={
            "code": f"LOT-RACE-{stamp}",
            "mine_id": 1,
            "ore_kind": "铜精矿",
            "gross_tonnes": 3000,
        },
    ).json()
    lot_id = lot["id"]

    cuts = []
    for i, h in enumerate((assayer, admin)):
        mc = client.post(
            "/api/moisture",
            headers=h,
            json={"code": f"MC-RACE-{stamp}-{i}", "lot_id": lot_id, "cut_pct": 7.0 + i},
        ).json()
        cuts.append(mc["id"])

    users = [("assayer", assayer), ("admin", admin)]
    results: dict[int, int] = {}
    barrier = threading.Barrier(len(cuts))

    def hit(idx: int):
        cut_id, (_, h) = cuts[idx], users[idx]
        barrier.wait(timeout=10)
        r = client.post(f"/api/moisture/{cut_id}/lock", headers=h)
        results[cut_id] = r.status_code

    threads = [threading.Thread(target=hit, args=(i,)) for i in range(len(cuts))]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15)

    assert len(results) == 2, "并发请求未全部返回"
    codes = sorted(results.values())
    assert codes == [200, 409], f"争用结果应为一胜一败，实际 {codes}"

    winner_cut = next(cid for cid, sc in results.items() if sc == 200)
    loser_cut = next(cid for cid, sc in results.items() if sc == 409)

    conn = _ro()
    try:
        w = conn.execute("SELECT * FROM moisture_cuts WHERE id=?", (winner_cut,)).fetchone()
        l = conn.execute("SELECT * FROM moisture_cuts WHERE id=?", (loser_cut,)).fetchone()
        assert w["status"] == "locked", "胜方未落正式锁"
        assert (w["locked_by"] or "").strip() in ("assayer", "admin"), "胜方锁缺锁定人"
        assert w["locked_at"], "胜方锁缺时刻"
        # 败方不得升正式
        assert l["status"] == "draft", "争用败方升了正式锁"
        assert not (l["locked_by"] or "").strip(), "争用败方写了锁定人"

        nameless = conn.execute(
            "SELECT COUNT(*) FROM moisture_cuts WHERE status='locked' "
            "AND TRIM(COALESCE(locked_by,''))=''"
        ).fetchone()[0]
        assert nameless == 0, "争用后出现无名正式锁"

        key = f"moisture-lock:lot:{lot_id}"
        ev = conn.execute(
            "SELECT holder,action FROM lock_events WHERE resource_key=? ORDER BY id", (key,)
        ).fetchall()
        acquires = [e for e in ev if e["action"] == "acquire"]
        denied = [e for e in ev if e["action"] == "denied"]
        assert len(acquires) == 1, "争用键应只留一条正式占用"
        assert acquires[0]["holder"] == (w["locked_by"] or "").strip()
        assert len(denied) >= 1, "争用败方未留痕（争用键不可稽）"
        assert denied[-1]["holder"] and denied[-1]["holder"] != acquires[0]["holder"]
    finally:
        conn.close()


def test_race_bug_moist_by(client):
    race_bug_moist_by(client)
