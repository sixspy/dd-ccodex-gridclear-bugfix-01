"""gridclear-bugfix-01 红测二（出清演算/看板侧）：出清看板不得把未锁跑次刷成完成假通。

埋雷夹具「阻塞未锁却标跑次完成」的看板面：
看板完成态只能取自正式完成表 run_completions，未锁零写入时必须呈现未完成。
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app import app
from db import connect, init_db


@pytest.fixture(autouse=True)
def _db(tmp_path, monkeypatch):
    monkeypatch.setattr("db.DB_PATH", tmp_path / "gc_b01_mirage.db")
    init_db()
    yield


def _auth(c: TestClient, user: str = "dispatcher", password: str = "grid123") -> dict:
    tok = c.post("/api/login", json={"username": user, "password": password}).json()[
        "token"
    ]
    return {"Authorization": "Bearer " + tok}


def _first_period(c: TestClient, h: dict) -> int:
    return c.get("/api/market/periods", headers=h).json()["items"][0]["id"]


def test_board_must_not_paint_unlocked_run_as_done():
    c = TestClient(app)
    h = _auth(c)
    pid = _first_period(c, h)
    assert c.post(f"/api/gates/{pid}/close", headers=h).status_code == 200
    run = c.post(
        "/api/clearings/run",
        headers=h,
        json={"period_id": pid, "run_mode": "formal"},
    ).json()
    run_id = run["run_id"]

    # 未锁打标必被拒
    blocked = c.post(f"/api/clearings/runs/{run_id}/mark_done", headers=h)
    assert blocked.status_code == 409

    # 红测二断言：出清看板把未锁跑次刷成完成假通（修复前会失败）
    board = c.get(f"/api/market/dashboard/{pid}", headers=h).json()
    assert board["congestion_locked"] is False
    assert board["run_completion_status"] != "done"
    assert board["run_completion_status"] in (None, "pending")
    assert board["run_completed_at"] is None

    runs = c.get("/api/clearings/runs", headers=h).json()["items"]
    mine = next(r for r in runs if r["id"] == run_id)
    assert mine["completion_status"] != "done"
    assert mine["completed_at"] is None

    # 正式完成表确无新行，看板与库态一致
    with connect() as conn:
        cnt = conn.execute(
            "SELECT COUNT(*) c FROM run_completions WHERE period_id=?", (pid,)
        ).fetchone()["c"]
    assert cnt == 0

    # 锁定并打标后，看板才允许转完成，且带服务端完成戳
    c.post(f"/api/congestion/{pid}/lock", headers=h, json={"remark": "断面越限"})
    assert c.post(f"/api/clearings/runs/{run_id}/mark_done", headers=h).status_code == 200
    board2 = c.get(f"/api/market/dashboard/{pid}", headers=h).json()
    assert board2["congestion_locked"] is True
    assert board2["run_completion_status"] == "done"
    assert board2["run_completed_at"]
    runs2 = c.get("/api/clearings/runs", headers=h).json()["items"]
    mine2 = next(r for r in runs2 if r["id"] == run_id)
    assert mine2["completion_status"] == "done"
    assert mine2["completed_at"]
