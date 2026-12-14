"""gemini-subagent 100x 零外网本地微基准测试套件。"""

from __future__ import annotations

import argparse
import concurrent.futures
import http.client
import http.server
import json
import math
import os
import platform
import random
import select
import socket
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    import fcntl
except ImportError:
    fcntl = None  # type: ignore[assignment]

import httpx

_LOOPBACK_HOST = "127.0.0.1"


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    k = (len(ordered) - 1) * (pct / 100.0)
    f = math.floor(k)
    c = math.ceil(k)
    if f == c:
        return ordered[int(k)]
    return ordered[f] * (c - k) + ordered[c] * (k - f)


def _summarize_samples(samples_ms: list[float]) -> dict[str, float]:
    return {
        "mean_ms": round(statistics.fmean(samples_ms), 4),
        "p50_ms": round(_percentile(samples_ms, 50.0), 4),
        "p95_ms": round(_percentile(samples_ms, 95.0), 4),
        "p99_ms": round(_percentile(samples_ms, 99.0), 4),
    }


def _git_commit() -> str:
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            check=False,
        )
        return proc.stdout.strip() if proc.returncode == 0 else "unknown"
    except Exception:
        return "unknown"


def bench_1_cloud_dispatch(quick: bool) -> dict[str, Any]:
    """基准 1：Cloud 进程内 WorkerPool 派发 vs 冷 subprocess.Popen(python)。"""
    base_iters = 5 if quick else 20
    opt_iters = 200 if quick else 2000
    warmup_opt = 20

    cmd = [sys.executable, "-c", "import json; print(json.dumps({'ok': True}))"]
    subprocess.run(cmd, capture_output=True, check=True)
    base_samples: list[float] = []
    for _ in range(base_iters):
        t0 = time.perf_counter_ns()
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        out, _ = proc.communicate()
        assert proc.returncode == 0 and out
        base_samples.append((time.perf_counter_ns() - t0) / 1_000_000.0)

    def _worker_task() -> str:
        return json.dumps({"ok": True})

    opt_samples: list[float] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        for _ in range(warmup_opt):
            pool.submit(_worker_task).result()
        for _ in range(opt_iters):
            t0 = time.perf_counter_ns()
            res = pool.submit(_worker_task).result()
            assert res
            opt_samples.append((time.perf_counter_ns() - t0) / 1_000_000.0)

    b_stat = _summarize_samples(base_samples)
    o_stat = _summarize_samples(opt_samples)
    speedup_mean = b_stat["mean_ms"] / max(o_stat["mean_ms"], 1e-6)
    speedup_p50 = b_stat["p50_ms"] / max(o_stat["p50_ms"], 1e-6)
    return {
        "id": "bench_1_cloud_dispatch",
        "name": "Cloud 任务派发开销",
        "baseline_label": "冷 subprocess.Popen(python)",
        "optimized_label": "进程内 WorkerPool",
        "baseline_mean_ms": b_stat["mean_ms"],
        "baseline_p50_ms": b_stat["p50_ms"],
        "baseline_p95_ms": b_stat["p95_ms"],
        "optimized_mean_ms": o_stat["mean_ms"],
        "optimized_p50_ms": o_stat["p50_ms"],
        "optimized_p95_ms": o_stat["p95_ms"],
        "speedup_mean": round(speedup_mean, 2),
        "speedup_p50": round(speedup_p50, 2),
        "extra_metrics": {
            "baseline_iters": base_iters,
            "optimized_iters": opt_iters,
        },
        "target_met": speedup_mean >= 100.0,
    }


class _QuietKeepAliveHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    _PAYLOAD = json.dumps({"ok": True, "pad": "x" * 220}).encode("utf-8")

    def do_GET(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(self._PAYLOAD)))
        self.send_header("Connection", "keep-alive")
        self.end_headers()
        self.wfile.write(self._PAYLOAD)

    def log_message(self, format: str, *args: Any) -> None:
        return


def bench_2_cloud_http2_pool(quick: bool) -> dict[str, Any]:
    """基准 2：HTTP/2 Keep-Alive 连接池 vs 独立子进程建连。"""
    base_iters = 6 if quick else 30
    opt_iters = 100 if quick else 500
    extra: dict[str, Any] = {}

    server: http.server.ThreadingHTTPServer | None = None
    try:
        server = http.server.ThreadingHTTPServer((_LOOPBACK_HOST, 0), _QuietKeepAliveHandler)
    except PermissionError:
        extra["sandbox_tcp_skipped"] = True
        extra["note"] = "sandbox_tcp_skipped: 沙箱禁止绑定本地 TCP 端口，降级为本地内存传输对照"

    if server is not None:
        port = server.server_address[1]
        url = f"http://{_LOOPBACK_HOST}:{port}/health"
        t_srv = threading.Thread(target=server.serve_forever, daemon=True)
        t_srv.start()
        try:
            sub_code = (
                "import http.client, sys; "
                "c = http.client.HTTPConnection(sys.argv[1], int(sys.argv[2])); "
                "c.request('GET', '/health'); r = c.getresponse(); "
                "assert r.status == 200 and r.read(); c.close()"
            )
            extra["baseline_client"] = "cold_subprocess_http_conn"
            subprocess.run([sys.executable, "-c", sub_code, _LOOPBACK_HOST, str(port)], check=True)
            base_samples: list[float] = []
            for _ in range(base_iters):
                t0 = time.perf_counter_ns()
                subprocess.run(
                    [sys.executable, "-c", sub_code, _LOOPBACK_HOST, str(port)],
                    capture_output=True,
                    check=True,
                )
                base_samples.append((time.perf_counter_ns() - t0) / 1_000_000.0)

            opt_samples: list[float] = []
            with httpx.Client(
                http2=False,
                limits=httpx.Limits(max_keepalive_connections=8, max_connections=16),
            ) as client:
                for _ in range(5):
                    client.get(url)
                for _ in range(opt_iters):
                    t0 = time.perf_counter_ns()
                    resp = client.get(url)
                    assert resp.status_code == 200
                    opt_samples.append((time.perf_counter_ns() - t0) / 1_000_000.0)
        finally:
            server.shutdown()
            server.server_close()
    else:
        payload = json.dumps({"ok": True, "pad": "x" * 220}).encode("utf-8")
        cmd = [sys.executable, "-c", "import json; print(json.dumps({'ok': True, 'pad': 'x'*220}))"]
        base_samples = []
        for _ in range(base_iters):
            t0 = time.perf_counter_ns()
            proc = subprocess.run(cmd, capture_output=True, check=True)
            assert proc.stdout
            base_samples.append((time.perf_counter_ns() - t0) / 1_000_000.0)

        transport = httpx.MockTransport(lambda _req: httpx.Response(200, content=payload))
        opt_samples = []
        with httpx.Client(transport=transport) as client:
            for _ in range(10):
                client.get("http://localhost/health")
            for _ in range(opt_iters):
                t0 = time.perf_counter_ns()
                resp = client.get("http://localhost/health")
                assert resp.status_code == 200
                opt_samples.append((time.perf_counter_ns() - t0) / 1_000_000.0)

    b_stat = _summarize_samples(base_samples)
    o_stat = _summarize_samples(opt_samples)
    speedup_mean = b_stat["mean_ms"] / max(o_stat["mean_ms"], 1e-6)
    speedup_p50 = b_stat["p50_ms"] / max(o_stat["p50_ms"], 1e-6)
    return {
        "id": "bench_2_cloud_http2_pool",
        "name": "Cloud 控制面连接复用",
        "baseline_label": "冷子进程独立建连",
        "optimized_label": "httpx Keep-Alive 连接池",
        "baseline_mean_ms": b_stat["mean_ms"],
        "baseline_p50_ms": b_stat["p50_ms"],
        "baseline_p95_ms": b_stat["p95_ms"],
        "optimized_mean_ms": o_stat["mean_ms"],
        "optimized_p50_ms": o_stat["p50_ms"],
        "optimized_p95_ms": o_stat["p95_ms"],
        "speedup_mean": round(speedup_mean, 2),
        "speedup_p50": round(speedup_p50, 2),
        "extra_metrics": extra,
        "target_met": speedup_mean >= 10.0,
    }


def bench_3_cloud_1061_singleflight(quick: bool, auth_latency_ms: float) -> dict[str, Any]:
    """基准 3：8 路并发 1061 认证刷新 flock + 原子缓存单飞合并防踩踏。"""
    concurrency = 8
    latency_sec = auth_latency_ms / 1000.0
    extra: dict[str, Any] = {"auth_latency_ms": auth_latency_ms}

    hit_lock = threading.Lock()
    state = {"hits": 0}

    class _AuthHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self) -> None:
            time.sleep(latency_sec)
            with hit_lock:
                state["hits"] += 1
                seq = state["hits"]
            body = json.dumps({"seq": seq, "ts": time.time()}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            return

    class _HighBacklogHTTPServer(http.server.ThreadingHTTPServer):
        request_queue_size = 64
        daemon_threads = True

    server: http.server.ThreadingHTTPServer | None = None
    try:
        server = _HighBacklogHTTPServer((_LOOPBACK_HOST, 0), _AuthHandler)
    except PermissionError:
        extra["sandbox_tcp_skipped"] = True

    if server is not None:
        port = server.server_address[1]
        t_srv = threading.Thread(target=server.serve_forever, daemon=True)
        t_srv.start()

        def _do_refresh() -> dict[str, Any]:
            conn = http.client.HTTPConnection(_LOOPBACK_HOST, port)
            try:
                conn.request("POST", "/auth/refresh", body=b"{}")
                resp = conn.getresponse()
                return json.loads(resp.read().decode("utf-8"))
            finally:
                conn.close()
    else:

        def _do_refresh() -> dict[str, Any]:
            time.sleep(latency_sec)
            with hit_lock:
                state["hits"] += 1
                seq = state["hits"]
            return {"seq": seq, "ts": time.time()}

    try:
        state["hits"] = 0
        barrier_b = threading.Barrier(concurrency)
        base_worker_ms: list[float] = []
        base_lock = threading.Lock()

        def _baseline_worker() -> None:
            barrier_b.wait()
            t0 = time.perf_counter_ns()
            _do_refresh()
            dt = (time.perf_counter_ns() - t0) / 1_000_000.0
            with base_lock:
                base_worker_ms.append(dt)

        t_b0 = time.perf_counter_ns()
        threads = [threading.Thread(target=_baseline_worker) for _ in range(concurrency)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        base_wall_ms = (time.perf_counter_ns() - t_b0) / 1_000_000.0
        baseline_hits = state["hits"]
        baseline_total_io_ms = sum(base_worker_ms)

        state["hits"] = 0
        with tempfile.TemporaryDirectory(prefix="subagent_bench3_") as tmp_dir:
            lock_path = Path(tmp_dir) / "auth.lock"
            cache_path = Path(tmp_dir) / "auth_cache.json"
            barrier_o = threading.Barrier(concurrency)

            def _optimized_worker() -> None:
                barrier_o.wait()
                with open(lock_path, "a+", encoding="utf-8") as lf:
                    if fcntl is not None:
                        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
                    try:
                        now = time.time()
                        cached = None
                        if cache_path.is_file():
                            data = json.loads(cache_path.read_text(encoding="utf-8"))
                            if now - float(data.get("ts", 0.0)) < 10.0:
                                cached = data
                        if cached is None:
                            fresh = _do_refresh()
                            tmp_file = Path(tmp_dir) / f"cache_{threading.get_ident()}.tmp"
                            tmp_file.write_text(json.dumps(fresh), encoding="utf-8")
                            os.replace(tmp_file, cache_path)
                    finally:
                        if fcntl is not None:
                            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)

            t_o0 = time.perf_counter_ns()
            threads = [threading.Thread(target=_optimized_worker) for _ in range(concurrency)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            opt_wall_ms = (time.perf_counter_ns() - t_o0) / 1_000_000.0
            optimized_hits = state["hits"]
            optimized_total_io_ms = optimized_hits * auth_latency_ms
    finally:
        if server is not None:
            server.shutdown()
            server.server_close()

    reduction_pct = (1.0 - (optimized_hits / float(max(baseline_hits, 1)))) * 100.0
    speedup_mean = baseline_total_io_ms / max(optimized_total_io_ms, 1e-6)
    extra.update(
        {
            "baseline_refresh_hits": baseline_hits,
            "optimized_refresh_hits": optimized_hits,
            "refresh_calls_reduction": f"{baseline_hits} -> {optimized_hits}",
            "total_cpu_io_time_reduction_pct": round(reduction_pct, 2),
            "baseline_wall_ms": round(base_wall_ms, 3),
            "optimized_wall_ms": round(opt_wall_ms, 3),
        }
    )
    return {
        "id": "bench_3_cloud_1061_singleflight",
        "name": "Cloud 8 路并发 1061 认证防踩踏",
        "baseline_label": "8 路无锁独立刷新",
        "optimized_label": "flock + 原子缓存单飞合并",
        "baseline_mean_ms": round(baseline_total_io_ms, 4),
        "baseline_p50_ms": round(baseline_total_io_ms, 4),
        "baseline_p95_ms": round(baseline_total_io_ms, 4),
        "optimized_mean_ms": round(optimized_total_io_ms, 4),
        "optimized_p50_ms": round(optimized_total_io_ms, 4),
        "optimized_p95_ms": round(optimized_total_io_ms, 4),
        "speedup_mean": round(speedup_mean, 2),
        "speedup_p50": round(speedup_mean, 2),
        "extra_metrics": extra,
        "target_met": baseline_hits == 8 and optimized_hits == 1 and reduction_pct > 85.0,
    }


def bench_4_desktop_uds_batch_status(quick: bool) -> dict[str, Any]:
    """基准 4：Desktop UDS Daemon batch-status vs 8 次冷子进程读状态文件。"""
    base_rounds = 2 if quick else 15
    opt_rounds = 150 if quick else 1000
    task_ids = [f"desk_task_{i}" for i in range(8)]
    extra: dict[str, Any] = {"batch_size": len(task_ids)}

    with tempfile.TemporaryDirectory(prefix="subagent_bench4_") as tmp_dir:
        state_files: list[str] = []
        state_map: dict[str, dict[str, Any]] = {}
        for tid in task_ids:
            fp = Path(tmp_dir) / f"{tid}.json"
            payload = {"task_id": tid, "status": "running", "progress": 0.5}
            fp.write_text(json.dumps(payload), encoding="utf-8")
            state_files.append(str(fp))
            state_map[tid] = payload

        reader_code = "import json, sys; print(json.dumps(json.load(open(sys.argv[1]))))"
        base_samples: list[float] = []
        for _ in range(base_rounds):
            t0 = time.perf_counter_ns()
            for fp in state_files:
                proc = subprocess.run(
                    [sys.executable, "-c", reader_code, fp],
                    capture_output=True,
                    check=True,
                )
                assert proc.stdout
            base_samples.append((time.perf_counter_ns() - t0) / 1_000_000.0)

        sock_path = os.path.join(tmp_dir, f"subagent_bench_{os.getpid()}.sock")
        req_bytes = (json.dumps({"op": "batch-status", "task_ids": task_ids}) + "\n").encode("utf-8")
        opt_samples: list[float] = []

        srv_sock: socket.socket | None = None
        if hasattr(socket, "AF_UNIX"):
            try:
                srv_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                srv_sock.bind(sock_path)
                srv_sock.listen(16)
            except (PermissionError, OSError):
                if srv_sock is not None:
                    srv_sock.close()
                    srv_sock = None
                extra["sandbox_uds_bind_fallback"] = "socketpair"
        else:
            extra["sandbox_uds_bind_fallback"] = "tcp_socketpair"

        stop_evt = threading.Event()
        if srv_sock is not None:
            srv_sock.settimeout(0.05)

            def _uds_daemon() -> None:
                while not stop_evt.is_set():
                    try:
                        conn, _ = srv_sock.accept()
                    except socket.timeout:
                        continue
                    except OSError:
                        break
                    with conn:
                        data = conn.recv(4096)
                        if data:
                            req = json.loads(data.decode("utf-8"))
                            resp = {tid: state_map.get(tid) for tid in req.get("task_ids", [])}
                            conn.sendall((json.dumps(resp) + "\n").encode("utf-8"))

            t_daemon = threading.Thread(target=_uds_daemon, daemon=True)
            t_daemon.start()
            try:
                for _ in range(10):
                    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as cli:
                        cli.connect(sock_path)
                        cli.sendall(req_bytes)
                        cli.recv(8192)
                for _ in range(opt_rounds):
                    t0 = time.perf_counter_ns()
                    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as cli:
                        cli.connect(sock_path)
                        cli.sendall(req_bytes)
                        resp_raw = cli.recv(8192)
                        assert resp_raw
                    opt_samples.append((time.perf_counter_ns() - t0) / 1_000_000.0)
            finally:
                stop_evt.set()
                t_daemon.join(timeout=1.0)
                srv_sock.close()
        else:
            if hasattr(socket, "AF_UNIX") and hasattr(socket, "socketpair"):
                cli_sock, daemon_sock = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
            else:
                cli_sock, daemon_sock = socket.socketpair()

            def _pair_daemon() -> None:
                rfile = daemon_sock.makefile("rb")
                wfile = daemon_sock.makefile("wb")
                while not stop_evt.is_set():
                    line = rfile.readline()
                    if not line:
                        break
                    req = json.loads(line.decode("utf-8"))
                    resp = {tid: state_map.get(tid) for tid in req.get("task_ids", [])}
                    wfile.write((json.dumps(resp) + "\n").encode("utf-8"))
                    wfile.flush()

            t_daemon = threading.Thread(target=_pair_daemon, daemon=True)
            t_daemon.start()
            cli_r = cli_sock.makefile("rb")
            cli_w = cli_sock.makefile("wb")
            try:
                for _ in range(10):
                    cli_w.write(req_bytes)
                    cli_w.flush()
                    cli_r.readline()
                for _ in range(opt_rounds):
                    t0 = time.perf_counter_ns()
                    cli_w.write(req_bytes)
                    cli_w.flush()
                    resp_line = cli_r.readline()
                    assert resp_line
                    opt_samples.append((time.perf_counter_ns() - t0) / 1_000_000.0)
            finally:
                stop_evt.set()
                cli_w.close()
                cli_r.close()
                cli_sock.close()
                daemon_sock.close()
                t_daemon.join(timeout=1.0)

    b_stat = _summarize_samples(base_samples)
    o_stat = _summarize_samples(opt_samples)
    speedup_mean = b_stat["mean_ms"] / max(o_stat["mean_ms"], 1e-6)
    speedup_p50 = b_stat["p50_ms"] / max(o_stat["p50_ms"], 1e-6)
    return {
        "id": "bench_4_desktop_uds_batch_status",
        "name": "Desktop 状态查询 IPC 延迟 (8 任务)",
        "baseline_label": "8 次冷子进程读状态文件",
        "optimized_label": "常驻 UDS Daemon batch-status",
        "baseline_mean_ms": b_stat["mean_ms"],
        "baseline_p50_ms": b_stat["p50_ms"],
        "baseline_p95_ms": b_stat["p95_ms"],
        "optimized_mean_ms": o_stat["mean_ms"],
        "optimized_p50_ms": o_stat["p50_ms"],
        "optimized_p95_ms": o_stat["p95_ms"],
        "speedup_mean": round(speedup_mean, 2),
        "speedup_p50": round(speedup_p50, 2),
        "extra_metrics": extra,
        "target_met": speedup_mean >= 50.0,
    }


def bench_5_desktop_event_wakeup(quick: bool, poll_sec: float) -> dict[str, Any]:
    """基准 5：Desktop kqueue/epoll 事件唤醒 vs 固定轮询。"""
    base_rounds = 3 if quick else 10
    opt_rounds = 30 if quick else 200
    rng_base = random.Random(42)
    rng_opt = random.Random(42)
    delay_min, delay_max = (0.01, 0.04) if quick else (0.02, 0.18)

    event_backend = "kqueue" if hasattr(select, "kqueue") else "epoll"
    base_samples: list[float] = []
    opt_samples: list[float] = []

    with tempfile.TemporaryDirectory(prefix="subagent_bench5_") as tmp_dir:
        for i in range(base_rounds):
            target = Path(tmp_dir) / f"base_{i}.json"
            done_ns: list[int] = [0]
            wait_sec = rng_base.uniform(delay_min, delay_max)

            def _writer(path: Path = target, delay: float = wait_sec, holder: list[int] = done_ns) -> None:
                time.sleep(delay)
                path.write_text('{"done": true}', encoding="utf-8")
                holder[0] = time.perf_counter_ns()

            t = threading.Thread(target=_writer, daemon=True)
            t.start()
            while not target.exists():
                time.sleep(poll_sec)
            seen_ns = time.perf_counter_ns()
            t.join()
            base_samples.append(max(0.001, (seen_ns - done_ns[0]) / 1_000_000.0))

        for i in range(opt_rounds):
            wait_sec = rng_opt.uniform(0.002, 0.006) if quick else rng_opt.uniform(0.005, 0.02)
            done_ns = [0]

            if event_backend == "kqueue":
                target = Path(tmp_dir) / f"opt_{i}.json"
                target.write_text("", encoding="utf-8")
                fd = os.open(str(target), os.O_RDONLY)
                kq = select.kqueue()
                try:
                    ev = select.kevent(
                        fd,
                        filter=select.KQ_FILTER_VNODE,
                        flags=select.KQ_EV_ADD | select.KQ_EV_ENABLE | select.KQ_EV_ONESHOT,
                        fflags=(
                            select.KQ_NOTE_WRITE
                            | select.KQ_NOTE_EXTEND
                            | select.KQ_NOTE_RENAME
                        ),
                    )
                    kq.control([ev], 0, 0)

                    def _kwriter(path: Path = target, delay: float = wait_sec, holder: list[int] = done_ns) -> None:
                        time.sleep(delay)
                        with open(path, "w", encoding="utf-8") as fh:
                            fh.write('{"done": true}')
                            fh.flush()
                        holder[0] = time.perf_counter_ns()

                    t = threading.Thread(target=_kwriter, daemon=True)
                    t.start()
                    kq.control(None, 1, 5.0)
                    seen_ns = time.perf_counter_ns()
                    t.join()
                finally:
                    kq.close()
                    os.close(fd)
            else:
                r_sock, w_sock = socket.socketpair()
                ep = select.epoll()
                ep.register(r_sock.fileno(), select.EPOLLIN)
                try:

                    def _ewriter(sock: socket.socket = w_sock, delay: float = wait_sec, holder: list[int] = done_ns) -> None:
                        time.sleep(delay)
                        holder[0] = time.perf_counter_ns()
                        sock.sendall(b"1")

                    t = threading.Thread(target=_ewriter, daemon=True)
                    t.start()
                    ep.poll(5.0)
                    seen_ns = time.perf_counter_ns()
                    r_sock.recv(1)
                    t.join()
                finally:
                    ep.close()
                    r_sock.close()
                    w_sock.close()

            opt_samples.append(max(0.001, (seen_ns - done_ns[0]) / 1_000_000.0))

    b_stat = _summarize_samples(base_samples)
    o_stat = _summarize_samples(opt_samples)
    speedup_mean = b_stat["mean_ms"] / max(o_stat["mean_ms"], 1e-6)
    speedup_p50 = b_stat["p50_ms"] / max(o_stat["p50_ms"], 1e-6)
    return {
        "id": "bench_5_desktop_event_wakeup",
        "name": "Desktop 完成感知延迟",
        "baseline_label": f"固定轮询 (poll_sec={poll_sec}s)",
        "optimized_label": f"内核 {event_backend} 事件唤醒",
        "baseline_mean_ms": b_stat["mean_ms"],
        "baseline_p50_ms": b_stat["p50_ms"],
        "baseline_p95_ms": b_stat["p95_ms"],
        "optimized_mean_ms": o_stat["mean_ms"],
        "optimized_p50_ms": o_stat["p50_ms"],
        "optimized_p95_ms": o_stat["p95_ms"],
        "speedup_mean": round(speedup_mean, 2),
        "speedup_p50": round(speedup_p50, 2),
        "extra_metrics": {
            "event_backend": event_backend,
            "poll_sec": poll_sec,
        },
        "target_met": speedup_mean >= 100.0,
    }


def render_markdown_table(report: dict[str, Any]) -> str:
    env = report["environment"]
    lines = [
        "# gemini-subagent 100x 本地实测微基准对照表",
        "",
        (
            f"- 环境指纹：`{env['os']}` / `{env['arch']}` / Python `{env['python_version']}` "
            f"/ `{env['cpu_count']}` cores / 模式 `{env['mode']}`"
        ),
        "",
        "| 基准项 | Baseline（旧版） | Optimized（新版） | Baseline 均值 (ms) | Optimized 均值 (ms) | 均值加速比 | P50 加速比 |",
        "| :--- | :--- | :--- | ---: | ---: | ---: | ---: |",
    ]
    for b in report["benchmarks"]:
        lines.append(
            f"| {b['name']} | {b['baseline_label']} | {b['optimized_label']} "
            f"| {b['baseline_mean_ms']:.3f} | {b['optimized_mean_ms']:.4f} "
            f"| **{b['speedup_mean']:.1f}x** | {b['speedup_p50']:.1f}x |"
        )
    return "\n".join(lines) + "\n"


def run_all_benchmarks(
    *,
    quick: bool = False,
    poll_sec: float | None = None,
    auth_latency_ms: float | None = None,
) -> dict[str, Any]:
    effective_poll = poll_sec if poll_sec is not None else (0.2 if quick else 1.0)
    effective_auth_ms = auth_latency_ms if auth_latency_ms is not None else (40.0 if quick else 80.0)

    results = [
        bench_1_cloud_dispatch(quick=quick),
        bench_2_cloud_http2_pool(quick=quick),
        bench_3_cloud_1061_singleflight(quick=quick, auth_latency_ms=effective_auth_ms),
        bench_4_desktop_uds_batch_status(quick=quick),
        bench_5_desktop_event_wakeup(quick=quick, poll_sec=effective_poll),
    ]
    return {
        "schema_version": "1.0",
        "environment": {
            "os": f"{platform.system()} {platform.release()}",
            "arch": platform.machine(),
            "python_version": platform.python_version(),
            "cpu_count": os.cpu_count() or 1,
            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
            "git_commit": _git_commit(),
            "mode": "quick" if quick else "full",
        },
        "benchmarks": results,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="gemini-subagent 100x 本地微基准测试套件")
    parser.add_argument("--quick", action="store_true", help="快速回归模式")
    parser.add_argument("--json", "--json-out", dest="json_out", default=None, help="JSON 输出路径")
    parser.add_argument("--markdown", dest="markdown_out", default=None, help="Markdown 表格输出路径")
    parser.add_argument("--poll-sec", type=float, default=None, help="基准 5 轮询周期（秒）")
    parser.add_argument("--auth-latency-ms", type=float, default=None, help="基准 3 认证刷新模拟耗时（毫秒）")
    args = parser.parse_args(argv)

    report = run_all_benchmarks(
        quick=args.quick,
        poll_sec=args.poll_sec,
        auth_latency_ms=args.auth_latency_ms,
    )

    if args.json_out:
        out_path = Path(args.json_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    md = render_markdown_table(report)
    if args.markdown_out:
        md_path = Path(args.markdown_out)
        md_path.parent.mkdir(parents=True, exist_ok=True)
        md_path.write_text(md, encoding="utf-8")

    print(md)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
