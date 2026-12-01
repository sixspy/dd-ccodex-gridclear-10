"""gridclear-10 失败测乙：偏差考核账册不得把作废结算映成有效基数（假绿）。

事故复现夹具：「作废结算仍进考核基数」。
盯点：偏差考核页 / 考核累计栏 把已作废 formal 行当作有效基数显示为「假绿」。
本测只验偏差考核服务一侧的读出与累计账册，作废写口在测甲（settlements 服务），
两侧分属不同服务，禁止单点救齐。
"""
from __future__ import annotations

import pytest

from conftest import (
    first_period_id,
    formal_ledger_rows,
    lock_congestion,
    settle_formal_period,
)


def test_assessment_base_excludes_voided_rows_no_false_green(client, auth_headers):
    """作废后偏差考核累计栏不得把作废行计为有效基数。"""
    h = auth_headers()
    pid = first_period_id(client, h)
    settle_formal_period(client, h, pid)
    lock_congestion(client, h, pid)

    base_before = client.get(
        f"/api/imbalance/assessment_base/{pid}", headers=h
    ).json()
    assert base_before["voided_base_mwh"] == pytest.approx(0.0, abs=1e-9)
    assert base_before["formal_base_rows"] >= 1

    target = formal_ledger_rows(client, h, pid)[0]
    client.post(
        f"/api/settlements/{target['id']}/void",
        headers=h,
        json={"reason": "剔除假绿源"},
    )

    base_after = client.get(
        f"/api/imbalance/assessment_base/{pid}", headers=h
    ).json()
    # 有效（绿）基数下降
    assert base_after["formal_base_mwh"] == pytest.approx(
        base_before["formal_base_mwh"] - float(target["energy_mwh"]), abs=1e-6
    )
    # 作废电量单独落在作废（红）口径，绝不混入有效绿基
    assert base_after["voided_base_mwh"] == pytest.approx(
        float(target["energy_mwh"]), abs=1e-6
    )
    assert base_after["voided_base_rows"] == 1
    # 有效与作废两口径互斥，求和守恒（不重不漏）
    assert base_after["formal_base_mwh"] + base_after["voided_base_mwh"] == pytest.approx(
        base_before["formal_base_mwh"], abs=1e-6
    )


def test_imbalance_list_marks_joint_filter_ledger(client, auth_headers):
    """偏差考核列表页须带联剔累计账册快照，避免页面映成假绿。"""
    h = auth_headers()
    pid = first_period_id(client, h)
    settle_formal_period(client, h, pid)
    lock_congestion(client, h, pid)

    target = formal_ledger_rows(client, h, pid)[0]
    client.post(
        f"/api/settlements/{target['id']}/void",
        headers=h,
        json={"reason": "页面联剔"},
    )

    listing = client.get("/api/imbalance/list", headers=h).json()
    assert "assessment_base" in listing
    snap = listing["assessment_base"][str(pid)]
    assert snap["formal_base_rows"] >= 0
    # 页面读到的有效绿基严格小于原始 formal 总量（作废行已被剔出）
    assert snap["formal_base_mwh"] < snap["gross_formal_mwh"]
    assert snap["voided_base_rows"] == 1


def test_formal_assessment_still_requires_congestion_lock(client, auth_headers):
    """联剔不得削弱原有阻塞锁闸门：缺锁仍整笔拒写考核。"""
    h = auth_headers()
    pid = first_period_id(client, h)
    settle_formal_period(client, h, pid)
    # 故意不锁阻塞
    blocked = client.post(
        "/api/imbalance/assess_formal",
        headers=h,
        json={"period_id": pid, "assessed_mwh": 5, "penalty_yuan": 1200},
    )
    assert blocked.status_code == 409
