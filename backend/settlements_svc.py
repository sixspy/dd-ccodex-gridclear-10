"""结算流水：正式须已封存快照；支持草案与升正。"""
from __future__ import annotations

import json

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from auth import AuthHeader, require_dispatcher
from db import (
    connect,
    now_iso,
    record_joint_filter_contention,
    refresh_assessment_ledger,
    sealed_snapshot_for_period,
    try_acquire_void_assess_slot,
    void_assess_slot_key,
    write_audit,
)

router = APIRouter(tags=["settlements"])


class FormalPostIn(BaseModel):
    period_id: int


class DraftIn(BaseModel):
    period_id: int
    unit_code: str
    energy_mwh: float
    price_yuan_mwh: float


class PromoteIn(BaseModel):
    period_id: int


class VoidIn(BaseModel):
    reason: str = ""


def _amount(energy: float, price: float) -> float:
    return round(energy * price, 2)


@router.get("/api/settlements/ledger")
def ledger(authorization: AuthHeader):
    from auth import require_user

    require_user(authorization)
    with connect() as conn:
        rows = conn.execute(
            """SELECT se.*, dp.period_code, md.trade_date
               FROM settlement_entries se
               JOIN delivery_periods dp ON dp.id=se.period_id
               JOIN market_days md ON md.id=dp.market_day_id
               ORDER BY se.id DESC LIMIT 200"""
        ).fetchall()
    return {"items": [dict(r) for r in rows]}


@router.post("/api/settlements/draft")
def draft_settlement(body: DraftIn, authorization: AuthHeader):
    user = require_dispatcher(authorization)
    amt = _amount(body.energy_mwh, body.price_yuan_mwh)
    with connect() as conn:
        if not conn.execute(
            "SELECT id FROM delivery_periods WHERE id=?", (body.period_id,)
        ).fetchone():
            raise HTTPException(404, "交割时段不存在")
        cur = conn.execute(
            """INSERT INTO settlement_entries(period_id,unit_code,energy_mwh,price_yuan_mwh,
               amount_yuan,entry_kind,snapshot_id,created_at,created_by)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (
                body.period_id,
                body.unit_code,
                body.energy_mwh,
                body.price_yuan_mwh,
                amt,
                "draft",
                None,
                now_iso(),
                user,
            ),
        )
        write_audit(conn, user, "结算草案", f"period:{body.period_id}", {"id": cur.lastrowid})
        conn.commit()
    return {"id": cur.lastrowid, "entry_kind": "draft", "amount_yuan": amt}


@router.post("/api/settlements/promote")
def promote_drafts(body: PromoteIn, authorization: AuthHeader):
    user = require_dispatcher(authorization)
    with connect() as conn:
        sealed = sealed_snapshot_for_period(conn, body.period_id)
        if not sealed:
            raise HTTPException(409, "无已封存出清快照，不可升正")
        drafts = conn.execute(
            """SELECT id, unit_code, energy_mwh, price_yuan_mwh, amount_yuan
               FROM settlement_entries WHERE period_id=? AND entry_kind='draft'""",
            (body.period_id,),
        ).fetchall()
        if not drafts:
            raise HTTPException(404, "无可升正草案")
        promoted = 0
        for d in drafts:
            conn.execute(
                """UPDATE settlement_entries SET entry_kind='formal', snapshot_id=?, created_by=?
                   WHERE id=?""",
                (sealed["id"], user, d["id"]),
            )
            promoted += 1
        write_audit(
            conn,
            user,
            "草案升正",
            f"period:{body.period_id}",
            {"count": promoted, "snapshot_id": sealed["id"]},
        )
        conn.commit()
    return {"promoted": promoted, "snapshot_id": sealed["id"]}


@router.post("/api/settlements/post_formal")
def post_formal(body: FormalPostIn, authorization: AuthHeader):
    user = require_dispatcher(authorization)
    with connect() as conn:
        sealed = sealed_snapshot_for_period(conn, body.period_id)
        if not sealed:
            raise HTTPException(409, "未封存边际出清快照，禁止正式结算回写")

        before = conn.execute(
            """SELECT COUNT(*) c, COALESCE(SUM(energy_mwh),0) e
               FROM settlement_entries WHERE period_id=? AND entry_kind='formal'""",
            (body.period_id,),
        ).fetchone()

        detail = json.loads(sealed["detail_json"])
        slices = detail.get("slices") or []
        if not slices:
            raise HTTPException(400, "封存快照无出清段")

        inserted = 0
        for sl in slices:
            energy = float(sl["cleared_mwh"])
            price = float(sealed["marginal_price"])
            conn.execute(
                """INSERT INTO settlement_entries(period_id,unit_code,energy_mwh,price_yuan_mwh,
                   amount_yuan,entry_kind,snapshot_id,created_at,created_by)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                (
                    body.period_id,
                    sl["unit_code"],
                    energy,
                    price,
                    _amount(energy, price),
                    "formal",
                    sealed["id"],
                    now_iso(),
                    user,
                ),
            )
            inserted += 1

        after = conn.execute(
            """SELECT COUNT(*) c, COALESCE(SUM(energy_mwh),0) e
               FROM settlement_entries WHERE period_id=? AND entry_kind='formal'""",
            (body.period_id,),
        ).fetchone()

        write_audit(
            conn,
            user,
            "正式结算入账",
            f"period:{body.period_id}",
            {"inserted": inserted, "snapshot_id": sealed["id"]},
        )
        conn.commit()

    return {
        "inserted": inserted,
        "formal_rows_before": before["c"],
        "formal_rows_after": after["c"],
        "formal_mwh_before": before["e"],
        "formal_mwh_after": after["e"],
        "snapshot_id": sealed["id"],
    }


@router.post("/api/settlements/{entry_id}/void")
def void_formal_entry(entry_id: int, body: VoidIn, authorization: AuthHeader):
    """gridclear-10 单写口（路径甲）：作废剔除与考核正式累计重写捆进同一事务。

    - 先抢「作废考核卡位」，落败方仅记争用痕、整笔 409，正式累计栏禁落；
    - 仅允许作废未作废的 formal 行；
    - 作废标(settlement_entries) 与考核累计(imbalance_assessment_ledger) 在同一
      数据库事务内提交，未剔除则事务失败、累计栏不得脏涨。
    """
    user = require_dispatcher(authorization)
    with connect() as conn:
        try:
            entry = conn.execute(
                "SELECT * FROM settlement_entries WHERE id=?", (entry_id,)
            ).fetchone()
            if not entry:
                raise HTTPException(404, "结算流水不存在")
            period_id = entry["period_id"]

            # 1) 抢卡位（键位：作废考核卡位）。落败只记痕，不动正式累计。
            if not try_acquire_void_assess_slot(conn, period_id, user):
                holder = conn.execute(
                    "SELECT holder FROM row_locks WHERE lock_key=?",
                    (void_assess_slot_key(period_id),),
                ).fetchone()
                holder_name = holder["holder"] if holder else "unknown"
                record_joint_filter_contention(
                    conn, period_id, user, holder_name, entry_id
                )
                write_audit(
                    conn,
                    user,
                    "考核联剔争用",
                    f"period:{period_id}",
                    {"entry_id": entry_id, "holder": holder_name},
                )
                conn.commit()
                raise HTTPException(409, "作废考核卡位已被占用，联剔争用落败")

            # 2) 业务校验：只作废正式行，且不可重复作废。
            if entry["entry_kind"] != "formal" or entry["voided"] == 1:
                raise HTTPException(409, "仅未作废的正式结算可作废联剔")

            # 3) 作废剔除（结算正式区分册落作废键）。
            cur = conn.execute(
                """UPDATE settlement_entries
                   SET entry_kind='voided', voided=1, voided_at=?, voided_by=?,
                       void_reason=?
                   WHERE id=? AND entry_kind='formal' AND COALESCE(voided,0)=0""",
                (now_iso(), user, body.reason, entry_id),
            )
            # 防御：UPDATE 未命中说明已被并发剔除，整笔失败、累计不脏涨。
            if cur.rowcount != 1:
                raise HTTPException(409, "结算键已被剔除，联剔中止")

            # 4) 同事务重写偏差考核正式累计栏（跨表联剔可断言）。
            ledger = refresh_assessment_ledger(conn, period_id, user)

            write_audit(
                conn,
                user,
                "结算作废联剔",
                f"period:{period_id}",
                {
                    "entry_id": entry_id,
                    "unit_code": entry["unit_code"],
                    "energy_mwh": entry["energy_mwh"],
                    "reason": body.reason,
                    "formal_base_mwh": ledger["formal_base_mwh"],
                    "voided_base_mwh": ledger["voided_base_mwh"],
                    "version": ledger["version"],
                },
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise

    return {
        "voided_entry_id": entry_id,
        "period_id": period_id,
        "entry_kind": "voided",
        "ledger": ledger,
    }