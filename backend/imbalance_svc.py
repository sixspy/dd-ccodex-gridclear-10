"""偏差考核：正式入账须先有阻塞锁。"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from auth import AuthHeader, require_dispatcher
from db import (
    congestion_is_locked,
    connect,
    joint_filter_base,
    now_iso,
    write_audit,
)

router = APIRouter(tags=["imbalance"])


class AssessFormalIn(BaseModel):
    period_id: int
    assessed_mwh: float
    penalty_yuan: float


class AssessDraftIn(BaseModel):
    period_id: int
    assessed_mwh: float
    penalty_yuan: float


@router.get("/api/imbalance/list")
def list_assessments(authorization: AuthHeader):
    from auth import require_user

    require_user(authorization)
    with connect() as conn:
        rows = conn.execute(
            """SELECT ia.*, dp.period_code, md.trade_date
               FROM imbalance_assessments ia
               JOIN delivery_periods dp ON dp.id=ia.period_id
               JOIN market_days md ON md.id=dp.market_day_id
               ORDER BY ia.id DESC"""
        ).fetchall()
        # 联剔账册快照：偏差考核页据此区分有效绿基与作废红口径，杜绝假绿。
        ledger_rows = conn.execute(
            "SELECT * FROM imbalance_assessment_ledger ORDER BY period_id"
        ).fetchall()
        period_ids = {r["period_id"] for r in rows} | {
            r["period_id"] for r in ledger_rows
        }
        base_map = {
            str(pid): joint_filter_base(conn, pid) for pid in sorted(period_ids)
        }
    return {
        "items": [dict(r) for r in rows],
        "assessment_base": base_map,
    }


@router.get("/api/imbalance/assessment_base/{period_id}")
def assessment_base(period_id: int, authorization: AuthHeader):
    """考核基数对读：有效 formal 绿基与作废红口径互斥守恒（gridclear-10 防假绿）。"""
    from auth import require_user

    require_user(authorization)
    with connect() as conn:
        if not conn.execute(
            "SELECT id FROM delivery_periods WHERE id=?", (period_id,)
        ).fetchone():
            raise HTTPException(404, "交割时段不存在")
        base = joint_filter_base(conn, period_id)
        ledger = conn.execute(
            "SELECT version, refreshed_at, refreshed_by FROM imbalance_assessment_ledger WHERE period_id=?",
            (period_id,),
        ).fetchone()
    if ledger:
        base["ledger_version"] = ledger["version"]
        base["refreshed_at"] = ledger["refreshed_at"]
        base["refreshed_by"] = ledger["refreshed_by"]
    else:
        base["ledger_version"] = 0
        base["refreshed_at"] = None
        base["refreshed_by"] = None
    return base


@router.post("/api/imbalance/draft")
def assess_draft(body: AssessDraftIn, authorization: AuthHeader):
    user = require_dispatcher(authorization)
    with connect() as conn:
        cur = conn.execute(
            """INSERT INTO imbalance_assessments(period_id,assessed_mwh,penalty_yuan,
               assessment_kind,created_at,created_by)
               VALUES (?,?,?,?,?,?)""",
            (
                body.period_id,
                body.assessed_mwh,
                body.penalty_yuan,
                "draft",
                now_iso(),
                user,
            ),
        )
        write_audit(conn, user, "考核草案", f"period:{body.period_id}", {})
        conn.commit()
    return {"id": cur.lastrowid, "assessment_kind": "draft"}


@router.post("/api/imbalance/assess_formal")
def assess_formal(body: AssessFormalIn, authorization: AuthHeader):
    user = require_dispatcher(authorization)
    with connect() as conn:
        if not congestion_is_locked(conn, body.period_id):
            raise HTTPException(409, "阻塞段未锁定，禁止正式偏差考核入账")
        cur = conn.execute(
            """INSERT INTO imbalance_assessments(period_id,assessed_mwh,penalty_yuan,
               assessment_kind,created_at,created_by)
               VALUES (?,?,?,?,?,?)""",
            (
                body.period_id,
                body.assessed_mwh,
                body.penalty_yuan,
                "formal",
                now_iso(),
                user,
            ),
        )
        write_audit(conn, user, "正式偏差考核", f"period:{body.period_id}", {})
        conn.commit()
    return {"id": cur.lastrowid, "assessment_kind": "formal"}