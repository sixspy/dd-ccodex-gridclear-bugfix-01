"""出清演算：正式须已关闸；试算不写正式快照。"""
from __future__ import annotations

import json
import sqlite3

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from auth import AuthHeader, require_dispatcher
from clearing_engine import merit_order_clear, replay_clearing_audit, validate_segment_curve
from db import (
    connect,
    fetch_lock_and_completion,
    gate_is_closed,
    now_iso,
    write_audit,
)

router = APIRouter(tags=["clearing"])


class RunClearingIn(BaseModel):
    period_id: int
    run_mode: str = Field(pattern="^(formal|trial)$")
    price_cap: float = 1500.0


@router.get("/api/clearings/runs")
def list_runs(authorization: AuthHeader):
    from auth import require_user

    require_user(authorization)
    with connect() as conn:
        rows = conn.execute(
            """SELECT cr.*, dp.period_code, md.trade_date,
                      rc.completion_status, rc.completed_at, rc.completed_by
               FROM clearing_runs cr
               JOIN delivery_periods dp ON dp.id=cr.period_id
               JOIN market_days md ON md.id=dp.market_day_id
               LEFT JOIN run_completions rc ON rc.run_id=cr.id
               ORDER BY cr.id DESC LIMIT 100"""
        ).fetchall()
    return {"items": [dict(r) for r in rows]}


@router.post("/api/clearings/run")
def run_clearing(body: RunClearingIn, authorization: AuthHeader):
    user = require_dispatcher(authorization)
    with connect() as conn:
        per = conn.execute(
            "SELECT id, demand_mwh FROM delivery_periods WHERE id=?",
            (body.period_id,),
        ).fetchone()
        if not per:
            raise HTTPException(404, "交割时段不存在")

        if body.run_mode == "formal" and not gate_is_closed(conn, body.period_id):
            raise HTTPException(409, "申报闸未关，禁止正式出清")

        segments = conn.execute(
            """SELECT unit_code, segment_no, price_yuan_mwh, quantity_mwh
               FROM bid_segments WHERE period_id=? AND bid_status='submitted'""",
            (body.period_id,),
        ).fetchall()
        seg_list = [dict(s) for s in segments]
        issues = validate_segment_curve(seg_list)
        if issues:
            raise HTTPException(400, "报价段校验失败: " + "; ".join(issues[:3]))

        demand_slices = [
            {
                "participant_key": "grid_demand",
                "demand_mwh": float(per["demand_mwh"]),
                "max_price_yuan_mwh": body.price_cap,
            }
        ]
        outcome = merit_order_clear(seg_list, demand_slices, price_cap=body.price_cap)
        audit_pack = replay_clearing_audit(outcome)
        payload = {
            "outcome": audit_pack,
            "slices": [
                {
                    "unit_code": s.unit_code,
                    "segment_no": s.segment_no,
                    "cleared_mwh": s.cleared_mwh,
                    "offer_price": s.offer_price,
                }
                for s in outcome.slices
            ],
            "supply_stack": list(outcome.supply_stack),
        }

        cur = conn.execute(
            """INSERT INTO clearing_runs(period_id,run_mode,marginal_price,total_cleared_mwh,
               runner,created_at,payload_json)
               VALUES (?,?,?,?,?,?,?)""",
            (
                body.period_id,
                body.run_mode,
                outcome.marginal_price,
                outcome.total_cleared_mwh,
                user,
                now_iso(),
                json.dumps(payload, ensure_ascii=False),
            ),
        )
        run_id = cur.lastrowid

        snapshot_status = "trial" if body.run_mode == "trial" else "pending_seal"
        snap_cur = conn.execute(
            """INSERT INTO clearing_snapshots(run_id,period_id,snapshot_status,marginal_price,
               total_cleared_mwh,detail_json,created_at)
               VALUES (?,?,?,?,?,?,?)""",
            (
                run_id,
                body.period_id,
                snapshot_status,
                outcome.marginal_price,
                outcome.total_cleared_mwh,
                json.dumps(payload, ensure_ascii=False),
                now_iso(),
            ),
        )
        snapshot_id = snap_cur.lastrowid
        write_audit(
            conn,
            user,
            "跑出清",
            f"period:{body.period_id}",
            {"mode": body.run_mode, "run_id": run_id, "snapshot_id": snapshot_id},
        )
        conn.commit()

    return {
        "run_id": run_id,
        "snapshot_id": snapshot_id,
        "run_mode": body.run_mode,
        "marginal_price_yuan_mwh": outcome.marginal_price,
        "total_cleared_mwh": outcome.total_cleared_mwh,
        "persisted_formal_snapshot": body.run_mode == "formal",
        "audit": audit_pack,
    }


class RunDoneOut(BaseModel):
    run_id: int
    period_id: int
    completion_status: str
    completed_by: str
    completed_at: str
    locked_at: str


@router.post("/api/clearings/runs/{run_id}/mark_done", response_model=RunDoneOut)
def mark_run_done(run_id: int, authorization: AuthHeader):
    """路径甲（单一写口）：阻塞锁定核验与跑次完成标记同事务。

    未锁阻塞段 → 整笔事务失败，正式完成表 run_completions 无新行；
    「跑次完成卡位」已被占 → 409，败方仅写争用失败修痕，正式完成位禁写。
    """
    user = require_dispatcher(authorization)
    with connect() as conn:
        run = conn.execute(
            "SELECT id, period_id, run_mode FROM clearing_runs WHERE id=?",
            (run_id,),
        ).fetchone()
        if not run:
            raise HTTPException(404, "出清跑次不存在")
        if run["run_mode"] != "formal":
            raise HTTPException(409, "试算跑次不可标记正式完成")

        period_id = run["period_id"]
        target = f"run_completion:{run_id}"

        # 锁态与完成戳同事务对读，杜绝中间脏读
        state = fetch_lock_and_completion(conn, period_id)
        if not state["locked"]:
            write_audit(
                conn,
                user,
                "完成标记拒写",
                target,
                {"reason": "阻塞段未锁定", "period_id": period_id},
            )
            conn.commit()
            raise HTTPException(409, "阻塞段未锁定，禁止标记跑次完成")

        if state["completion_status"] == "done":
            write_audit(
                conn,
                user,
                "争用失败",
                target,
                {
                    "reason": "跑次完成卡位已占",
                    "holder": state["completed_by"],
                    "period_id": period_id,
                },
            )
            conn.commit()
            raise HTTPException(409, "跑次完成卡位已被占用")

        ts = now_iso()
        try:
            conn.execute(
                """INSERT INTO run_completions(run_id,period_id,completion_status,
                   completed_by,completed_at,locked_at,created_at)
                   VALUES (?,?,?,?,?,?,?)""",
                (
                    run_id,
                    period_id,
                    "done",
                    user,
                    ts,
                    state["locked_at"],
                    ts,
                ),
            )
        except sqlite3.IntegrityError:
            # 并发抢卡位：唯一索引兜底，败方只记修痕，正式完成位禁写
            write_audit(
                conn,
                user,
                "争用失败",
                target,
                {"reason": "完成卡位唯一约束", "period_id": period_id},
            )
            conn.commit()
            raise HTTPException(409, "跑次完成卡位争抢失败") from None

        write_audit(
            conn,
            user,
            "跑次完成",
            target,
            {
                "period_id": period_id,
                "locked_at": state["locked_at"],
                "completed_at": ts,
            },
        )
        conn.commit()

    return RunDoneOut(
        run_id=run_id,
        period_id=period_id,
        completion_status="done",
        completed_by=user,
        completed_at=ts,
        locked_at=state["locked_at"],
    )
