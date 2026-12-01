"""扣湿系数。"""
from __future__ import annotations

import time

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from auth import current_user, require_roles
from db import audit, connect, row_to_dict, rows_to_list, record_change
from locks import record_denied, try_acquire

router = APIRouter(prefix="/api/moisture", tags=["moisture"])


class MoistureBody(BaseModel):
    code: str = Field(min_length=2, max_length=32)
    lot_id: int
    cut_pct: float
    note: str = ""


def moisture_lock_key(lot_id: int) -> str:
    return f"moisture-lock:lot:{lot_id}"


def _named(locked_by) -> bool:
    return bool((locked_by or "").strip())


@router.get("")
def list_moisture(user=Depends(current_user), lot_id: int | None = Query(None)):
    with connect() as conn:
        q = (
            "SELECT m.*, l.code lot_code FROM moisture_cuts m "
            "JOIN ore_lots l ON l.id=m.lot_id WHERE 1=1"
        )
        args: list = []
        if lot_id:
            q += " AND m.lot_id=?"
            args.append(lot_id)
        q += " ORDER BY m.id DESC"
        rows = rows_to_list(conn.execute(q, args).fetchall())
    for r in rows:
        # locked 但缺锁定人 = 无名锁，页面不得当齐套。
        r["locked_by_named"] = r["status"] == "locked" and _named(r.get("locked_by"))
        r["nameless_lock"] = r["status"] == "locked" and not _named(r.get("locked_by"))
    return rows


@router.post("")
def create_moisture_draft(body: MoistureBody, user=Depends(require_roles("assayer", "admin"))):
    with connect() as conn:
        lot = conn.execute("SELECT * FROM ore_lots WHERE id=?", (body.lot_id,)).fetchone()
        if not lot:
            raise HTTPException(404, "矿批不存在")
        if conn.execute("SELECT id FROM moisture_cuts WHERE code=?", (body.code,)).fetchone():
            raise HTTPException(409, "扣湿单号重复")
        cur = conn.execute(
            "INSERT INTO moisture_cuts(code,lot_id,status,cut_pct,note) VALUES(?,?,?,?,?)",
            (body.code, body.lot_id, "draft", body.cut_pct, body.note),
        )
        mid = cur.lastrowid
        audit(conn, user["username"], "moisture.draft", body.code, f"{body.cut_pct}%")
        conn.commit()
        return row_to_dict(conn.execute("SELECT * FROM moisture_cuts WHERE id=?", (mid,)).fetchone())


@router.post("/{cut_id}/lock")
def lock_moisture(cut_id: int, user=Depends(require_roles("assayer", "admin"))):
    """draft→locked：同一笔写里落 locked_by 与 locked_at，禁无名锁。"""
    holder = (user.get("username") or "").strip()
    if not holder:
        raise HTTPException(409, "缺锁定人：扣湿锁拒绝写入")

    with connect() as conn:
        row = conn.execute("SELECT * FROM moisture_cuts WHERE id=?", (cut_id,)).fetchone()
        if not row:
            raise HTTPException(404, "扣湿单不存在")
        if row["status"] != "draft":
            raise HTTPException(409, "仅草稿可锁定")

        key = moisture_lock_key(row["lot_id"])
        if not try_acquire(conn, key, holder, "扣湿锁定"):
            # 争用败方：只留痕，不写正式锁。
            record_denied(conn, key, holder, "扣湿锁争用失败")
            raise HTTPException(409, f"扣湿锁被占用：{key}")

        now = time.time()
        cur = conn.execute(
            "UPDATE moisture_cuts SET status='locked', locked_at=?, locked_by=? "
            "WHERE id=? AND status='draft'",
            (now, holder, cut_id),
        )
        if cur.rowcount != 1:
            # 同窗内被他人抢先升正：整笔回滚，正式锁零增。
            conn.rollback()
            raise HTTPException(409, "扣湿单已被抢占锁定")

        record_change(conn, "moisture_cuts", cut_id, "status", "draft", "locked", holder)
        record_change(conn, "moisture_cuts", cut_id, "locked_by", "", holder, holder)
        audit(conn, holder, "moisture.lock", row["code"], f"扣湿锁定·锁人 {holder}")
        conn.commit()
        return row_to_dict(conn.execute("SELECT * FROM moisture_cuts WHERE id=?", (cut_id,)).fetchone())
