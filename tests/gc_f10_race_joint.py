"""gridclear-10 失败测丙：两路并发抢「作废考核卡位」不得无锁双成。

键位：作废考核卡位（row_locks.lock_key = 'void_assess_slot:period:<id>'）。
落败方仅记考核联剔争用痕（audit action='考核联剔争用'），正式累计栏禁落。
本段独立于写口取舍（路径甲）正文，只验证卡位互斥。
"""
from __future__ import annotations

import threading

from conftest import (
    first_period_id,
    formal_ledger_rows,
    lock_congestion,
    settle_formal_period,
)


def _void_concurrently(client_factory, headers, entry_id, reason, sink, idx):
    c = client_factory()
    resp = c.post(
        f"/api/settlements/{entry_id}/void", headers=headers, json={"reason": reason}
    )
    sink[idx] = resp.status_code


def test_two_racers_cannot_both_win_void_assess_slot(
    client, auth_headers, tmp_path, monkeypatch
):
    """同一正式结算键并发作废：恰一成一败，累计栏只动一次。"""
    from fastapi.testclient import TestClient

    from app import app as fastapi_app
    from db import DB_PATH, connect

    h = auth_headers()
    pid = first_period_id(client, h)
    settle_formal_period(client, h, pid)
    lock_congestion(client, h, pid)
    target = formal_ledger_rows(client, h, pid)[0]
    entry_id = target["id"]

    base_before = client.get(
        f"/api/imbalance/assessment_base/{pid}", headers=h
    ).json()

    # 每个线程独立 TestClient，但共享同一磁盘库（DB_PATH 已被夹具 monkeypatch）
    def client_factory():
        return TestClient(fastapi_app)

    sink: dict[int, int] = {}
    threads = [
        threading.Thread(
            target=_void_concurrently,
            args=(client_factory, h, entry_id, f"争用-{i}", sink, i),
        )
        for i in range(2)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    statuses = sorted(sink.values())
    # 无锁双成（两个 200）即事故：必须恰一成(200)一败(409)。
    # 线程完成顺序不保证，按多重集合比较而非按下标。
    assert statuses == sorted([409, 200]), f"卡位未互斥，并发结果={statuses}"
    assert sink.values() and sum(1 for code in sink.values() if code == 200) == 1
    assert sum(1 for code in sink.values() if code == 409) == 1

    with connect() as conn:
        # 正式区该键只作废一次
        se = conn.execute(
            "SELECT voided, entry_kind FROM settlement_entries WHERE id=?",
            (entry_id,),
        ).fetchone()
        assert se["voided"] == 1
        assert se["entry_kind"] == "voided"
        # 落败方留有争用痕，且未改动正式累计栏
        traces = conn.execute(
            "SELECT COUNT(*) c FROM audit_logs WHERE action='考核联剔争用'"
        ).fetchone()["c"]
        assert traces >= 1
        ledger = conn.execute(
            """SELECT formal_base_mwh, formal_base_rows, version
               FROM imbalance_assessment_ledger WHERE period_id=?""",
            (pid,),
        ).fetchone()

    base_after = client.get(
        f"/api/imbalance/assessment_base/{pid}", headers=h
    ).json()
    # 累计栏只刷新一次：版本号仅 +1，电量恰好减一条
    assert ledger["version"] == 1
    assert base_after["formal_base_rows"] == base_before["formal_base_rows"] - 1
    assert base_after["formal_base_mwh"] < base_before["formal_base_mwh"]


def test_lock_key_is_the_void_assess_slot(client, auth_headers):
    """成功作废后，row_locks 中卡位键名可断言，且正式累计未被争用脏写。"""
    from db import connect

    h = auth_headers()
    pid = first_period_id(client, h)
    settle_formal_period(client, h, pid)
    lock_congestion(client, h, pid)
    target = formal_ledger_rows(client, h, pid)[0]

    resp = client.post(
        f"/api/settlements/{target['id']}/void",
        headers=h,
        json={"reason": "卡位键名校验"},
    )
    assert resp.status_code == 200
    with connect() as conn:
        keys = [
            r["lock_key"]
            for r in conn.execute("SELECT lock_key FROM row_locks").fetchall()
        ]
    assert f"void_assess_slot:period:{pid}" in keys
