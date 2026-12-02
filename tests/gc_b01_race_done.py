"""gridclear-bugfix-01 红测三（阻塞+演算并发侧）：双修抢「跑次完成卡位」。

两路并发对同一阻塞段的跑次发起完成标记：
只许一方占卡写入正式完成表，败方只记修痕（争用失败审计），正式完成位禁写。
无锁场景下并发双方都不得成（无锁双成即脏写）。
"""
from __future__ import annotations

import threading

import pytest
from fastapi.testclient import TestClient

from app import app
from db import connect, init_db


@pytest.fixture(autouse=True)
def _db(tmp_path, monkeypatch):
    monkeypatch.setattr("db.DB_PATH", tmp_path / "gc_b01_race.db")
    init_db()
    yield


def _token() -> str:
    c = TestClient(app)
    return c.post(
        "/api/login", json={"username": "dispatcher", "password": "grid123"}
    ).json()["token"]


def _setup_period() -> tuple[int, int]:
    c = TestClient(app)
    h = {"Authorization": "Bearer " + _token()}
    pid = c.get("/api/market/periods", headers=h).json()["items"][0]["id"]
    c.post(f"/api/gates/{pid}/close", headers=h)
    run_id = c.post(
        "/api/clearings/run",
        headers=h,
        json={"period_id": pid, "run_mode": "formal"},
    ).json()["run_id"]
    return pid, run_id


def _fire(run_id: int, outcomes: list, barrier: threading.Barrier) -> None:
    c = TestClient(app)
    h = {"Authorization": "Bearer " + _token()}
    barrier.wait()
    resp = c.post(f"/api/clearings/runs/{run_id}/mark_done", headers=h)
    outcomes.append((resp.status_code, resp.json() if resp.content else {}))


def test_unlocked_concurrent_double_completion_both_rejected():
    pid, run_id = _setup_period()

    outcomes: list = []
    barrier = threading.Barrier(2)
    t1 = threading.Thread(target=_fire, args=(run_id, outcomes, barrier))
    t2 = threading.Thread(target=_fire, args=(run_id, outcomes, barrier))
    t1.start()
    t2.start()
    t1.join(timeout=30)
    t2.join(timeout=30)

    # 红测三断言（无锁双成）：未锁并发，任何一方都不得占卡
    assert len(outcomes) == 2
    assert all(code == 409 for code, _ in outcomes)
    with connect() as conn:
        done_rows = conn.execute(
            "SELECT COUNT(*) c FROM run_completions WHERE period_id=?", (pid,)
        ).fetchone()["c"]
    assert done_rows == 0


def test_locked_concurrent_slot_single_winner():
    c = TestClient(app)
    h = {"Authorization": "Bearer " + _token()}
    pid, run_id = _setup_period()
    assert c.post(
        f"/api/congestion/{pid}/lock", headers=h, json={"remark": "断面越限"}
    ).status_code == 200

    outcomes: list = []
    barrier = threading.Barrier(2)
    t1 = threading.Thread(target=_fire, args=(run_id, outcomes, barrier))
    t2 = threading.Thread(target=_fire, args=(run_id, outcomes, barrier))
    t1.start()
    t2.start()
    t1.join(timeout=30)
    t2.join(timeout=30)

    # 红测三断言（完成卡位双成）：恰好一方成功，败方 409 且正式完成位仍只一行
    assert len(outcomes) == 2
    codes = sorted(code for code, _ in outcomes)
    assert codes == [200, 409]
    winner = [body for code, body in outcomes if code == 200]
    assert len(winner) == 1
    assert winner[0]["completion_status"] == "done"

    with connect() as conn:
        rows = conn.execute(
            "SELECT run_id, completed_by, completed_at FROM run_completions WHERE period_id=?",
            (pid,),
        ).fetchall()
        audit_lost = conn.execute(
            "SELECT COUNT(*) c FROM audit_logs WHERE action='争用失败' AND target=?",
            (f"run_completion:{run_id}",),
        ).fetchone()["c"]
    assert len(rows) == 1
    assert rows[0]["run_id"] == run_id
    assert rows[0]["completed_by"] == "dispatcher"
    assert rows[0]["completed_at"]
    # 败方只记修痕
    assert audit_lost == 1

    # 卡位已占后再打标仍被拒，正式完成表不增行
    again = c.post(f"/api/clearings/runs/{run_id}/mark_done", headers=h)
    assert again.status_code == 409
    with connect() as conn:
        cnt = conn.execute(
            "SELECT COUNT(*) c FROM run_completions WHERE period_id=?", (pid,)
        ).fetchone()["c"]
    assert cnt == 1
