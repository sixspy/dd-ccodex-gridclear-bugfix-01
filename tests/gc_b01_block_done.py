"""gridclear-bugfix-01 红测一（阻塞侧）：未锁阻塞段禁标跑次完成。

埋雷夹具「阻塞未锁却标跑次完成」：
断言未锁时调用完成标记，正式完成表 run_completions 无新行。
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app import app
from db import connect, init_db


@pytest.fixture(autouse=True)
def _db(tmp_path, monkeypatch):
    monkeypatch.setattr("db.DB_PATH", tmp_path / "gc_b01_block.db")
    init_db()
    yield


def _auth(c: TestClient, user: str = "dispatcher", password: str = "grid123") -> dict:
    tok = c.post("/api/login", json={"username": user, "password": password}).json()[
        "token"
    ]
    return {"Authorization": "Bearer " + tok}


def _first_period(c: TestClient, h: dict) -> int:
    return c.get("/api/market/periods", headers=h).json()["items"][0]["id"]


def _formal_run(c: TestClient, h: dict, pid: int) -> int:
    assert c.post(f"/api/gates/{pid}/close", headers=h).status_code == 200
    body = c.post(
        "/api/clearings/run",
        headers=h,
        json={"period_id": pid, "run_mode": "formal"},
    ).json()
    return body["run_id"]


def _formal_done_rows(pid: int) -> int:
    with connect() as conn:
        return conn.execute(
            "SELECT COUNT(*) c FROM run_completions WHERE period_id=?",
            (pid,),
        ).fetchone()["c"]


def test_unlocked_block_must_not_mark_run_done():
    c = TestClient(app)
    h = _auth(c)
    pid = _first_period(c, h)
    run_id = _formal_run(c, h, pid)

    # 夹具：阻塞段保持未锁
    with connect() as conn:
        locked = conn.execute(
            "SELECT locked FROM congestion_locks WHERE period_id=?", (pid,)
        ).fetchone()["locked"]
    assert locked == 0

    before = _formal_done_rows(pid)
    resp = c.post(f"/api/clearings/runs/{run_id}/mark_done", headers=h)

    # 路径甲：未锁则事务失败
    assert resp.status_code == 409
    # 红测一断言：未锁仍增正式完成行（修复前会失败）
    assert _formal_done_rows(pid) == before
    assert _formal_done_rows(pid) == 0

    # 锁态与完成戳必须能同事务对读：锁定后同链路打标成功且落完成戳
    assert c.post(
        f"/api/congestion/{pid}/lock", headers=h, json={"remark": "断面越限"}
    ).status_code == 200
    ok = c.post(f"/api/clearings/runs/{run_id}/mark_done", headers=h)
    assert ok.status_code == 200
    done = ok.json()
    assert done["run_id"] == run_id
    assert done["completion_status"] == "done"
    assert done["locked_at"]
    assert done["completed_at"]
    assert _formal_done_rows(pid) == 1
