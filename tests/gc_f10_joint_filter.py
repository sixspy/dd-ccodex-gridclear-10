"""gridclear-10 失败测甲：作废剔除与考核正式累计重写须同事务（路径甲·单写口）。

事故复现夹具：「作废结算仍进考核基数」。
盯点：作废结算键 与 考核正式累计栏 的错位——
作废一条正式结算后，该作废键不得再进入任何 formal 考核累计；
且作废标(settlement_entries.voided) 与 考核累计重写(imbalance_assessment_ledger)
必须在同一数据库事务内可断言，未剔除则整笔事务失败、累计栏不得脏涨。
"""
from __future__ import annotations

import pytest

from conftest import (
    first_period_id,
    formal_ledger_rows,
    lock_congestion,
    settle_formal_period,
)


def _base_ledger(client, headers, period_id):
    return client.get(
        f"/api/imbalance/assessment_base/{period_id}", headers=headers
    ).json()


def test_void_settlement_drops_from_formal_assessment_base(client, auth_headers):
    """作废一条正式结算：formal 考核累计（电量/条数）必须同步下降。"""
    h = auth_headers()
    pid = first_period_id(client, h)
    settle_formal_period(client, h, pid)
    lock_congestion(client, h, pid)

    before = _base_ledger(client, h, pid)
    assert before["formal_base_mwh"] > 0
    assert before["formal_base_rows"] >= 1

    target = formal_ledger_rows(client, h, pid)[0]
    voided = client.post(
        f"/api/settlements/{target['id']}/void",
        headers=h,
        json={"reason": "结算单重复入账，作废联剔"},
    )
    assert voided.status_code == 200
    body = voided.json()

    # 路径甲：返回体须能同时证明作废键与累计栏在同一事务落账
    assert body["voided_entry_id"] == target["id"]
    assert body["ledger"]["period_id"] == pid

    after = _base_ledger(client, h, pid)
    # 作废电量已从 formal 考核基数剔除
    assert after["formal_base_mwh"] == pytest.approx(
        before["formal_base_mwh"] - float(target["energy_mwh"]), abs=1e-6
    )
    assert after["formal_base_rows"] == before["formal_base_rows"] - 1
    assert after["formal_base_mwh"] < before["formal_base_mwh"]


def test_void_key_and_cumulative_column_commit_atomically(client, auth_headers):
    """缝针癸：作废键与累计正式栏同事务可断言（直接读库校验单事务一致性）。"""
    from db import connect

    h = auth_headers()
    pid = first_period_id(client, h)
    settle_formal_period(client, h, pid)
    lock_congestion(client, h, pid)

    target = formal_ledger_rows(client, h, pid)[0]
    resp = client.post(
        f"/api/settlements/{target['id']}/void",
        headers=h,
        json={"reason": "原子联剔校验"},
    )
    assert resp.status_code == 200

    with connect() as conn:
        se = conn.execute(
            "SELECT voided, entry_kind FROM settlement_entries WHERE id=?",
            (target["id"],),
        ).fetchone()
        # 作废键已落正式区
        assert se["voided"] == 1
        assert se["entry_kind"] == "voided"
        # 考核累计分册：正式累计栏只统计未作废 formal 行
        live = conn.execute(
            """SELECT COUNT(*) c, COALESCE(SUM(energy_mwh), 0) e
               FROM settlement_entries
               WHERE period_id=? AND entry_kind='formal' AND COALESCE(voided,0)=0""",
            (pid,),
        ).fetchone()
        ledger = conn.execute(
            """SELECT formal_base_mwh, formal_base_rows
               FROM imbalance_assessment_ledger WHERE period_id=?""",
            (pid,),
        ).fetchone()
        # 两册对读：累计栏与正式区有效行必须一致（同事务刷新，无脏涨）
        assert ledger is not None
        assert ledger["formal_base_rows"] == live["c"]
        assert ledger["formal_base_mwh"] == pytest.approx(live["e"], abs=1e-6)
        # 作废键不得残留在任何 formal 累计行里
        in_formal = conn.execute(
            """SELECT COUNT(*) c FROM settlement_entries
               WHERE id=? AND entry_kind='formal' AND COALESCE(voided,0)=0""",
            (target["id"],),
        ).fetchone()["c"]
        assert in_formal == 0


def test_cannot_void_draft_or_nonexistent_entry(client, auth_headers):
    """非 formal 行或不存在的键不允许走作废写口。"""
    h = auth_headers()
    pid = first_period_id(client, h)
    client.post(
        "/api/settlements/draft",
        headers=h,
        json={
            "period_id": pid,
            "unit_code": "U-TH-01",
            "energy_mwh": 9,
            "price_yuan_mwh": 300,
        },
    )
    draft = [
        r
        for r in client.get("/api/settlements/ledger", headers=h).json()["items"]
        if r["entry_kind"] == "draft"
    ][0]
    bad = client.post(
        f"/api/settlements/{draft['id']}/void", headers=h, json={"reason": "x"}
    )
    assert bad.status_code == 409
    missing = client.post(
        "/api/settlements/999999/void", headers=h, json={"reason": "x"}
    )
    assert missing.status_code == 404
