#!/usr/bin/env python3
"""gridclear-10 并发双请求脚本：两路抢同一「作废考核卡位」。

用途：在真实 HTTP 进程（uvicorn）下对同一条正式结算键并发发起两次作废，
断言恰一成(200)一败(409)，无锁双成即联剔缺口复现。

用法（独立空目录运行，避免解释器受当前目录污染）：
    python -I scripts/race_gc_f10_settle_imb.py
可选环境变量：
    GC_BASE_URL   已运行的服务地址（提供则跳过自起服务）
    GC_DB_PATH    自起服务使用的临时库路径（默认系统临时目录）
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import urllib.error
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _http(method: str, url: str, token: str | None = None, body: dict | None = None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", "Bearer " + token)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as exc:
        try:
            payload = json.loads(exc.read().decode("utf-8") or "{}")
        except json.JSONDecodeError:
            payload = {}
        return exc.code, payload


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _wait_healthy(base: str, proc: subprocess.Popen, timeout: float = 30) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError("uvicorn 提前退出")
        try:
            status, _ = _http("GET", base + "/api/health")
            if status == 200:
                return
        except OSError:
            pass
        time.sleep(0.3)
    raise RuntimeError("服务健康检查超时")


def _start_server() -> tuple[str, subprocess.Popen]:
    port = _free_port()
    base = f"http://127.0.0.1:{port}"
    workdir = Path(tempfile.mkdtemp(prefix="gc_f10_race_"))
    db_path = os.environ.get("GC_DB_PATH") or str(workdir / "race.db")
    # 通过启动钩子把 DB_PATH 重指到独立可写临时库；源码 DB_PATH 常量仍维持现网路径。
    site_dir = workdir / "sitecustomize_dir"
    site_dir.mkdir(parents=True, exist_ok=True)
    hook = site_dir / "sitecustomize.py"
    hook.write_text(
        "import db as _db\n"
        f"_db.DB_PATH = {db_path!r}\n",
        encoding="utf-8",
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = str(site_dir) + os.pathsep + str(ROOT / "backend")
    env["GC_RACE_DB_PATH"] = db_path
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "app:app",
            "--app-dir",
            str(ROOT / "backend"),
            "--port",
            str(port),
            "--host",
            "127.0.0.1",
        ],
        cwd=str(workdir),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    _wait_healthy(base, proc)
    return base, proc


def _seed_formal_entry(base: str, token: str) -> tuple[int, int]:
    """关闸→正式出清→封存→正式结算→阻塞锁，返回 (period_id, entry_id)。"""
    periods = _http("GET", base + "/api/market/periods", token)[1]["items"]
    pid = periods[0]["id"]
    _http("POST", f"{base}/api/gates/{pid}/close", token)
    run = _http(
        "POST",
        base + "/api/clearings/run",
        token,
        {"period_id": pid, "run_mode": "formal"},
    )[1]
    snap_id = run["snapshot_id"]
    _http("POST", f"{base}/api/snapshots/{snap_id}/seal", token)
    _http("POST", base + "/api/settlements/post_formal", token, {"period_id": pid})
    _http(
        "POST",
        f"{base}/api/congestion/{pid}/lock",
        token,
        {"remark": "race 联剔"},
    )
    ledger = _http("GET", base + "/api/settlements/ledger", token)[1]["items"]
    entry_id = next(
        r["id"] for r in ledger if r["period_id"] == pid and r["entry_kind"] == "formal"
    )
    return pid, entry_id


def main() -> int:
    own_server = False
    base = os.environ.get("GC_BASE_URL")
    proc = None
    try:
        if not base:
            base, proc = _start_server()
            own_server = True

        token = _http(
            "POST",
            base + "/api/login",
            body={"username": "dispatcher", "password": "grid123"},
        )[1]["token"]
        pid, entry_id = _seed_formal_entry(base, token)

        results: dict[int, tuple[int, dict]] = {}

        def fire(idx: int) -> None:
            results[idx] = _http(
                "POST",
                f"{base}/api/settlements/{entry_id}/void",
                token,
                {"reason": f"race-racer-{idx}"},
            )

        threads = [threading.Thread(target=fire, args=(i,)) for i in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        statuses = sorted(code for code, _ in results.values())
        base_after = _http(
            "GET", f"{base}/api/imbalance/assessment_base/{pid}", token
        )[1]
        report = {
            "period_id": pid,
            "entry_id": entry_id,
            "void_status_codes": statuses,
            "assessment_base_after": base_after,
            "double_success": statuses == [200, 200],
        }
        print(json.dumps(report, ensure_ascii=False, indent=2))

        if report["double_success"]:
            print("结论：两路无锁双成，联剔卡位缺口复现（事故）。", file=sys.stderr)
            return 2
        # 恰一成(200)一败(409)即卡位互斥生效，与线程完成顺序无关。
        if sorted(statuses) == [200, 409]:
            print("结论：卡位互斥生效，恰一成一败。")
            return 0
        print(f"结论：意外的并发结果 {statuses}", file=sys.stderr)
        return 3
    finally:
        if own_server and proc is not None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()


if __name__ == "__main__":
    raise SystemExit(main())
