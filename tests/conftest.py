"""gridclear-10 联剔测试共享夹具与编排助手。

主链路：结算正式区与偏差考核账册联剔。
写口钉死路径甲（单数据库事务）：作废剔除与考核正式累计重写同事务，
未剔除则事务失败、考核正式累计栏不得脏涨。
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app import app
from db import init_db


@pytest.fixture()
def client(tmp_path, monkeypatch):
    # 每个用例独立临时库，避免污染现网 data/gridclear.db
    monkeypatch.setattr("db.DB_PATH", tmp_path / "gc_f10.db")
    init_db()
    return TestClient(app)


@pytest.fixture()
def auth_headers(client):
    def _auth(user: str = "dispatcher", password: str = "grid123") -> dict:
        tok = client.post(
            "/api/login", json={"username": user, "password": password}
        ).json()["token"]
        return {"Authorization": "Bearer " + tok}

    return _auth


def first_period_id(client, headers) -> int:
    return client.get("/api/market/periods", headers=headers).json()["items"][0]["id"]


def settle_formal_period(client, headers, period_id: int) -> dict:
    """关闸 → 正式出清 → 封存 → 正式结算回写，并返回正式结算行。"""
    assert client.post(f"/api/gates/{period_id}/close", headers=headers).status_code == 200
    run = client.post(
        "/api/clearings/run",
        headers=headers,
        json={"period_id": period_id, "run_mode": "formal"},
    ).json()
    snap_id = run["snapshot_id"]
    assert (
        client.post(f"/api/snapshots/{snap_id}/seal", headers=headers).status_code
        == 200
    )
    posted = client.post(
        "/api/settlements/post_formal", headers=headers, json={"period_id": period_id}
    )
    assert posted.status_code == 200
    return posted.json()


def lock_congestion(client, headers, period_id: int) -> None:
    assert (
        client.post(
            f"/api/congestion/{period_id}/lock",
            headers=headers,
            json={"remark": "断面越限联剔"},
        ).status_code
        == 200
    )


def formal_ledger_rows(client, headers, period_id: int):
    rows = client.get("/api/settlements/ledger", headers=headers).json()["items"]
    return [
        r
        for r in rows
        if r["period_id"] == period_id and r["entry_kind"] == "formal"
    ]
