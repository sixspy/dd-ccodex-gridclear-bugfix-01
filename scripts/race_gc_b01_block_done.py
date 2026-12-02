"""gridclear-bugfix-01 并发压测：两路并发抢「跑次完成卡位」。

用法：
  python scripts/race_gc_b01_block_done.py [base_url]
默认 http://127.0.0.1:8000，登录沿用线上调度席 dispatcher/grid123。

口径（路径甲，单一写口）：
- 场景A 阻塞未锁：两路并发打标都必须 409，正式完成表零行；
- 场景B 阻塞已锁：恰好一路 200 占卡，败方 409 且仅留争用修痕，正式完成位只一行。
任一断言被破坏即退出码 1。仅用标准库，可在隔离目录外直接运行。
"""
from __future__ import annotations

import json
import sys
import threading
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

BASE_URL = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
DISPATCHER = ("dispatcher", "grid123")


def _request(method: str, path: str, token: str | None = None, body: dict | None = None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(BASE_URL + path, data=data, method=method)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", "Bearer " + token)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8") or "{}"
        try:
            return exc.code, json.loads(raw)
        except json.JSONDecodeError:
            return exc.code, {"raw": raw}


def login() -> str:
    _, body = _request(
        "POST", "/api/login",
        body={"username": DISPATCHER[0], "password": DISPATCHER[1]},
    )
    return body["token"]


def first_period_id(token: str) -> int:
    _, body = _request("GET", "/api/market/periods", token)
    return body["items"][0]["id"]


def make_formal_run(token: str, pid: int) -> int:
    code, _ = _request("POST", f"/api/gates/{pid}/close", token)
    assert code == 200, f"关闸失败: {code}"
    code, body = _request(
        "POST", "/api/clearings/run", token,
        {"period_id": pid, "run_mode": "formal"},
    )
    assert code == 200, f"正式出清失败: {code} {body}"
    return body["run_id"]


def completion_count(token: str, pid: int) -> int:
    # 经审计/跑次侧间接核验：看板完成态与 runs 列表均须反映正式完成表
    _, board = _request("GET", f"/api/market/dashboard/{pid}", token)
    _, runs = _request("GET", "/api/clearings/runs", token)
    done_runs = [
        r for r in runs["items"]
        if r["period_id"] == pid and r.get("completion_status") == "done"
    ]
    board_done = 1 if board.get("run_completion_status") == "done" else 0
    assert len(done_runs) == board_done, "看板与跑次列表完成态不一致"
    return len(done_runs)


def concurrent_mark(run_id: int) -> list[tuple[int, dict]]:
    barrier = threading.Barrier(2)

    def worker():
        token = login()
        barrier.wait()
        return _request("POST", f"/api/clearings/runs/{run_id}/mark_done", token)

    with ThreadPoolExecutor(max_workers=2) as pool:
        return list(pool.map(lambda _: worker(), range(2)))


def main() -> int:
    failures: list[str] = []

    # 场景A：未锁并发，双拒且零完成行
    token = login()
    pid_a = first_period_id(token)
    run_a = make_formal_run(token, pid_a)
    results_a = concurrent_mark(run_a)
    codes_a = sorted(code for code, _ in results_a)
    print(f"[场景A 未锁] 并发结果码={codes_a}")
    if codes_a != [409, 409]:
        failures.append(f"场景A 期望双 409，实得 {codes_a}")
    if completion_count(token, pid_a) != 0:
        failures.append("场景A 未锁却出现正式完成行（脏写）")

    # 场景B：锁定后并发，单胜单败且完成位唯一
    code, _ = _request(
        "POST", f"/api/congestion/{pid_a}/lock", token, {"remark": "断面越限"}
    )
    assert code == 200, f"阻塞锁定失败: {code}"
    results_b = concurrent_mark(run_a)
    codes_b = sorted(code for code, _ in results_b)
    print(f"[场景B 已锁] 并发结果码={codes_b}")
    if codes_b != [200, 409]:
        failures.append(f"场景B 期望 [200,409]，实得 {codes_b}")
    if completion_count(token, pid_a) != 1:
        failures.append("场景B 正式完成位不唯一（卡位双成）")

    # 卡位已占后再打标仍须拒写
    code, _ = _request("POST", f"/api/clearings/runs/{run_a}/mark_done", token)
    print(f"[场景B 补打] 结果码={code}")
    if code != 409 or completion_count(token, pid_a) != 1:
        failures.append("卡位已占后补打未被正确拒绝")

    if failures:
        print("\n并发压测失败：")
        for f in failures:
            print(" -", f)
        return 1
    print("\n并发压测通过：未锁零写入、已锁单卡单成、败方仅留痕。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
