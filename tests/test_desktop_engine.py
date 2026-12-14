"""Comprehensive test suite for gemini-subagent Desktop automation engine (Slot 2/4).

Uses short POSIX UDS paths (< 104 bytes) under /tmp and never binds TCP ports.
Automatically falls back to real kernel `socket.socketpair(AF_UNIX, SOCK_STREAM)`
when macOS Seatbelt sandboxes deny `unix-bind` (`PermissionError`).
"""

from __future__ import annotations

import concurrent.futures
import json
import os
import shutil
import signal
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from gemini_subagent.desktop import (
    AXDaemonClient,
    DEFAULT_MAX_IDLE_CONVS_PER_MOUNT,
    DesktopEngine,
    ResultWatcher,
    ensure_self_contained_venv,
    inspect_venv_health,
    install_sigpipe_immunity,
    prune_dead_mounts_and_validate_pool,
    safe_log,
)
from gemini_subagent.desktop import mcp_desktop, runner


class MockAXUDSServer:
    """Pure-Python mock of the Swift `ax_helper daemon` UDS NDJSON protocol."""

    MAX_FRAME_BYTES = 65536

    def __init__(self, socket_path: str) -> None:
        self.socket_path = socket_path
        self._stop = threading.Event()
        self._sock: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self.request_count = 0
        self._lock = threading.Lock()
        self.use_socketpair = False

    def start(self) -> None:
        if os.path.exists(self.socket_path):
            os.unlink(self.socket_path)
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            srv.bind(self.socket_path)
            os.chmod(self.socket_path, 0o600)
            srv.listen(64)
            srv.settimeout(0.1)
            self._sock = srv
            self._thread = threading.Thread(target=self._serve_loop, daemon=True)
            self._thread.start()
        except PermissionError:
            # macOS Seatbelt sandbox denies unix-bind; use real kernel AF_UNIX socketpair.
            srv.close()
            self.use_socketpair = True

    def connect_client(self) -> socket.socket:
        if self._stop.is_set():
            raise ConnectionRefusedError("server stopped")
        if not self.use_socketpair:
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.connect(self.socket_path)
            return s
        client_sock, server_sock = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        t = threading.Thread(target=self._handle_client, args=(server_sock,), daemon=True)
        t.start()
        return client_sock

    def socket_factory(self):
        return self.connect_client if self.use_socketpair else None

    def stop(self) -> None:
        self._stop.set()
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
        if self._thread is not None:
            self._thread.join(timeout=2.0)
        if os.path.exists(self.socket_path):
            try:
                os.unlink(self.socket_path)
            except OSError:
                pass

    def _serve_loop(self) -> None:
        assert self._sock is not None
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            t = threading.Thread(target=self._handle_client, args=(conn,), daemon=True)
            t.start()

    def _handle_client(self, conn: socket.socket) -> None:
        buf = b""
        discarding = False
        try:
            conn.settimeout(1.0)
            while not self._stop.is_set():
                try:
                    chunk = conn.recv(4096)
                except socket.timeout:
                    continue
                except OSError:
                    break
                if not chunk:
                    break
                buf += chunk
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    if discarding:
                        discarding = False
                        continue
                    if len(line) > self.MAX_FRAME_BYTES:
                        self._send(conn, {"ok": False, "code": 413, "error": "frame_too_large"})
                        continue
                    if not line.strip():
                        continue
                    try:
                        req = json.loads(line.decode("utf-8"))
                    except (UnicodeDecodeError, json.JSONDecodeError):
                        self._send(conn, {"ok": False, "code": 400, "error": "invalid_json"})
                        continue
                    if not isinstance(req, dict):
                        self._send(conn, {"ok": False, "code": 400, "error": "invalid_json"})
                        continue
                    resp = self._dispatch(req)
                    self._send(conn, resp)
                    if req.get("cmd") == "shutdown":
                        self._stop.set()
                        return
                if len(buf) > self.MAX_FRAME_BYTES and not discarding:
                    discarding = True
                    buf = b""
                    self._send(conn, {"ok": False, "code": 413, "error": "frame_too_large"})
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def _dispatch(self, req: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            self.request_count += 1
        cmd = req.get("cmd", "")
        if cmd == "ping":
            resp: dict[str, Any] = {"ok": True, "code": 0, "pong": True, "pid": os.getpid()}
        elif cmd == "read-model":
            resp = {"ok": True, "code": 0, "model_tier": "Neon", "model_readable": True}
        elif cmd == "set-model":
            model = str(req.get("model") or "Neon")
            resp = {"ok": True, "code": 0, "model_tier": model, "model_readable": True}
        elif cmd == "conv-status":
            cid = str(req.get("conv_id") or "")
            resp = {
                "ok": True,
                "code": 0,
                "gemini_running": True,
                "conv_id": cid,
                "conv_found": True,
                "in_progress": cid.endswith("busy"),
                "needs_attention": False,
            }
        elif cmd == "batch-status":
            cids = req.get("conv_ids") or []
            results = {
                cid: {
                    "ok": True,
                    "code": 0,
                    "gemini_running": True,
                    "conv_id": cid,
                    "conv_found": True,
                    "in_progress": cid.endswith("busy"),
                    "needs_attention": False,
                }
                for cid in cids
            }
            resp = {"ok": True, "code": 0, "gemini_running": True, "results": results}
        elif cmd == "shutdown":
            resp = {"ok": True, "code": 0, "shutting_down": True}
        else:
            resp = {"ok": False, "code": 400, "error": f"unknown_cmd:{cmd}"}
        if "id" in req:
            resp["id"] = req["id"]
        return resp

    @staticmethod
    def _send(conn: socket.socket, payload: dict[str, Any]) -> None:
        raw = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
        conn.sendall(raw)


@pytest.fixture
def short_uds_dir() -> Path:
    d = Path(tempfile.mkdtemp(prefix="gnx_", dir="/tmp"))
    try:
        yield d
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_uds_ndjson_concurrent_16_threads_p99_under_10ms(short_uds_dir: Path) -> None:
    sock_path = str(short_uds_dir / "ax.sock")
    assert len(sock_path.encode("utf-8")) < 104
    server = MockAXUDSServer(sock_path)
    server.start()
    try:
        warm = AXDaemonClient(socket_path=sock_path, auto_spawn=False, socket_factory=server.socket_factory())
        assert warm.ping() is True
        warm.close()

        latencies_ms: list[float] = []
        lat_lock = threading.Lock()

        def worker(idx: int) -> None:
            client = AXDaemonClient(socket_path=sock_path, auto_spawn=False, socket_factory=server.socket_factory())
            try:
                for step in range(10):
                    t0 = time.perf_counter()
                    if step % 2 == 0:
                        res = client.batch_conv_status([f"conv_{idx}_busy", f"conv_{idx}_idle"])
                        assert res[f"conv_{idx}_busy"]["in_progress"] is True
                        assert res[f"conv_{idx}_idle"]["in_progress"] is False
                    else:
                        res = client.read_model()
                        assert res["model_tier"] == "Neon"
                    dt_ms = (time.perf_counter() - t0) * 1000.0
                    with lat_lock:
                        latencies_ms.append(dt_ms)
            finally:
                client.close()

        with concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool:
            futs = [pool.submit(worker, i) for i in range(16)]
            for fut in futs:
                fut.result()

        assert len(latencies_ms) == 160
        latencies_ms.sort()
        p99 = latencies_ms[int(len(latencies_ms) * 0.99) - 1]
        assert p99 < 10.0, f"Expected P99 < 10ms, got {p99:.3f}ms"
    finally:
        server.stop()


def test_uds_malformed_and_oversized_frame_resilience(short_uds_dir: Path) -> None:
    sock_path = str(short_uds_dir / "ax_err.sock")
    server = MockAXUDSServer(sock_path)
    server.start()
    try:
        with server.connect_client() as s:
            s.settimeout(2.0)

            s.sendall(b"{broken-json\n")
            resp1 = json.loads(s.recv(4096).decode("utf-8").strip())
            assert resp1["ok"] is False
            assert resp1["code"] == 400

            oversized = b'{"cmd":"ping","pad":"' + (b"x" * 70000) + b'"}\n'
            s.sendall(oversized)
            resp2 = json.loads(s.recv(4096).decode("utf-8").strip())
            assert resp2["ok"] is False
            assert resp2["code"] == 413

            s.sendall(b'{"cmd":"ping","id":42}\n')
            resp3 = json.loads(s.recv(4096).decode("utf-8").strip())
            assert resp3["ok"] is True
            assert resp3["pong"] is True
            assert resp3["id"] == 42
    finally:
        server.stop()


def test_batch_conv_status_three_tier_fallback(short_uds_dir: Path, tmp_path: Path) -> None:
    # Tier 1: UDS daemon
    sock_path = str(short_uds_dir / "t1.sock")
    server = MockAXUDSServer(sock_path)
    server.start()
    try:
        c1 = AXDaemonClient(socket_path=sock_path, auto_spawn=False, socket_factory=server.socket_factory())
        res1 = c1.batch_conv_status(["c_busy", "c_idle"])
        c1.close()
        assert res1["c_busy"]["in_progress"] is True
        assert res1["c_idle"]["in_progress"] is False
    finally:
        server.stop()

    # Tier 2: CLI batch-status fallback
    cli_batch = tmp_path / "fake_helper_batch.py"
    cli_batch.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "args = sys.argv[1:]\n"
        "if args and args[0] == 'batch-status':\n"
        "    cids = args[args.index('--conv-ids') + 1].split(',')\n"
        "    out = {'ok': True, 'code': 0, 'results': {c: {'ok': True, 'conv_id': c, 'conv_found': True, 'in_progress': c == 'c_busy', 'tier': 'cli_batch'} for c in cids}}\n"
        "    print(json.dumps(out))\n"
        "    sys.exit(0)\n"
        "sys.exit(2)\n",
        encoding="utf-8",
    )
    cli_batch.chmod(0o755)
    c2 = AXDaemonClient(helper_bin=str(cli_batch), socket_path=str(short_uds_dir / "missing2.sock"), auto_spawn=False)
    res2 = c2.batch_conv_status(["c_busy", "c_idle"])
    c2.close()
    assert res2["c_busy"]["tier"] == "cli_batch"
    assert res2["c_busy"]["in_progress"] is True
    assert res2["c_idle"]["in_progress"] is False

    # Tier 3: Legacy CLI conv-status fallback
    cli_legacy = tmp_path / "fake_helper_legacy.py"
    cli_legacy.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "args = sys.argv[1:]\n"
        "if args and args[0] == 'batch-status':\n"
        "    print(json.dumps({'ok': False, 'code': 2, 'error': 'unknown subcommand'}))\n"
        "    sys.exit(2)\n"
        "if args and args[0] == 'conv-status':\n"
        "    cid = args[args.index('--conv-id') + 1]\n"
        "    print(json.dumps({'ok': True, 'code': 0, 'conv_id': cid, 'conv_found': True, 'in_progress': cid == 'c_busy', 'tier': 'cli_legacy'}))\n"
        "    sys.exit(0)\n"
        "sys.exit(2)\n",
        encoding="utf-8",
    )
    cli_legacy.chmod(0o755)
    c3 = AXDaemonClient(helper_bin=str(cli_legacy), socket_path=str(short_uds_dir / "missing3.sock"), auto_spawn=False)
    res3 = c3.batch_conv_status(["c_busy", "c_idle"])
    c3.close()
    assert res3["c_busy"]["tier"] == "cli_legacy"
    assert res3["c_busy"]["in_progress"] is True
    assert res3["c_idle"]["in_progress"] is False


def test_flock_daemon_spawn_dedup(short_uds_dir: Path, tmp_path: Path) -> None:
    sock_path = str(short_uds_dir / "spawn.sock")
    ready_marker = tmp_path / "daemon.ready"
    spawn_log = tmp_path / "spawns.log"
    fake_daemon = tmp_path / "fake_daemon_helper.py"
    fake_daemon.write_text(
        f"#!{sys.executable}\n"
        "import os, sys, time\n"
        "args = sys.argv[1:]\n"
        "if not args or args[0] != 'daemon':\n"
        "    sys.exit(2)\n"
        f"with open({str(spawn_log)!r}, 'a', encoding='utf-8') as f:\n"
        "    f.write(f'{os.getpid()}\\n')\n"
        "time.sleep(0.05)\n"
        f"with open({str(ready_marker)!r}, 'w', encoding='utf-8') as rf:\n"
        "    rf.write('ready')\n",
        encoding="utf-8",
    )
    fake_daemon.chmod(0o755)

    fallback_server = MockAXUDSServer(sock_path)
    fallback_server.use_socketpair = True

    def gated_socket_factory() -> socket.socket:
        if not ready_marker.exists():
            raise ConnectionRefusedError("daemon not spawned yet")
        return fallback_server.connect_client()

    def call_ping() -> bool:
        c = AXDaemonClient(
            helper_bin=str(fake_daemon),
            socket_path=sock_path,
            auto_spawn=True,
            spawn_wait_timeout=2.0,
            socket_factory=gated_socket_factory,
        )
        try:
            return c.ping()
        finally:
            c.close()

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: call_ping(), range(8)))

    fallback_server.stop()
    assert all(results), f"Expected all concurrent pings to succeed: {results}"
    lines = [l for l in spawn_log.read_text(encoding="utf-8").splitlines() if l.strip()]
    assert len(lines) == 1, f"Expected flock dedup to spawn exactly 1 daemon, got {len(lines)}"


def test_kqueue_result_watcher_millisecond_done_wakeup(tmp_path: Path) -> None:
    result_file = tmp_path / "result.md"
    result_file.write_text("partial progress...\n", encoding="utf-8")

    def writer() -> None:
        time.sleep(0.08)
        with open(result_file, "a", encoding="utf-8") as f:
            f.write("all checks passed\nDONE\n")

    t = threading.Thread(target=writer, daemon=True)
    t.start()
    watcher = ResultWatcher(result_file, poll_fallback_sec=0.5)
    res = watcher.wait(timeout_sec=3.0)
    t.join(timeout=1.0)

    assert res.status == "done"
    assert res.elapsed_ms < 450.0, f"Expected sub-second kqueue wakeup, took {res.elapsed_ms}ms"
    if sys.platform == "darwin":
        assert res.backend == "kqueue"


def test_kqueue_result_watcher_delayed_creation_and_atomic_replace(tmp_path: Path) -> None:
    result_file = tmp_path / "result.md"
    assert not result_file.exists()

    def writer() -> None:
        time.sleep(0.06)
        result_file.write_text("step 1\n", encoding="utf-8")
        time.sleep(0.06)
        tmp_new = tmp_path / "result.md.tmp"
        tmp_new.write_text("step 1\nstep 2\nDONE\n", encoding="utf-8")
        os.replace(tmp_new, result_file)

    t = threading.Thread(target=writer, daemon=True)
    t.start()
    watcher = ResultWatcher(result_file, poll_fallback_sec=0.4)
    res = watcher.wait(timeout_sec=3.0)
    t.join(timeout=1.0)

    assert res.status == "done"
    assert res.elapsed_ms < 2000.0


def test_kqueue_result_watcher_dead_process_convergence(tmp_path: Path) -> None:
    result_file = tmp_path / "result.md"
    result_file.write_text("still running...\n", encoding="utf-8")
    alive = {"flag": True}

    def killer() -> None:
        time.sleep(0.06)
        alive["flag"] = False

    t = threading.Thread(target=killer, daemon=True)
    t.start()
    watcher = ResultWatcher(result_file, liveness_interval_sec=0.05, dead_grace_sec=0.12)
    res = watcher.wait(timeout_sec=3.0, liveness_check=lambda: alive["flag"])
    t.join(timeout=1.0)

    assert res.status == "dead_process"
    assert res.elapsed_ms < 1000.0


def test_seatbelt_venv_external_symlink_repair_and_idempotency(tmp_path: Path) -> None:
    ext_root = tmp_path / "external_python_prefix"
    ext_bin = ext_root / "bin"
    ext_bin.mkdir(parents=True)
    (ext_bin / "python3").write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    (ext_bin / "python3").chmod(0o755)
    (ext_bin / "python").symlink_to("python3")

    project_dir = tmp_path / "workspace_repo"
    venv_bin = project_dir / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    # Simulate macOS Seatbelt-blocked .venv/bin/python3 pointing outside workspace
    (venv_bin / "python3").symlink_to(ext_bin / "python3")
    (venv_bin / "python").symlink_to("python3")
    (project_dir / ".venv" / "pyvenv.cfg").write_text(
        f"home = {ext_bin}\ninclude-system-site-packages = false\n",
        encoding="utf-8",
    )

    before = inspect_venv_health(project_dir)
    assert before.status == "needs_repair"

    repaired = ensure_self_contained_venv(project_dir)
    assert repaired.status == "repaired"
    assert (project_dir / ".venv" / "_python" / "bin" / "python3").is_file()
    assert (project_dir / ".venv" / "bin" / "python3").resolve().is_relative_to(project_dir.resolve())

    after = ensure_self_contained_venv(project_dir)
    assert after.status == "healthy"


def test_pool_dead_mount_pruning_and_max_idle_8(tmp_path: Path) -> None:
    assert DEFAULT_MAX_IDLE_CONVS_PER_MOUNT == 8
    assert runner.MAX_IDLE_CONVS_PER_MOUNT == 8

    live_mount = tmp_path / "live_project"
    live_mount.mkdir()
    dead_mount = tmp_path / "deleted_project"
    now_ts = time.time()

    # Schema 1: conv_pool.json ({"conversations": {...}})
    conv_pool_path = tmp_path / "conv_pool.json"
    convs: dict[str, Any] = {}
    for i in range(11):
        convs[f"idle_{i}"] = {
            "mount_dir": str(live_mount),
            "status": "idle",
            "busy_pid": 0,
            "last_used_ts": now_ts - 100.0 + i,
        }
    convs["busy_0"] = {
        "mount_dir": str(live_mount),
        "status": "busy",
        "busy_pid": os.getpid(),
        "last_used_ts": now_ts,
    }
    convs["dead_0"] = {
        "mount_dir": str(dead_mount),
        "status": "idle",
        "busy_pid": 0,
        "last_used_ts": now_ts - 50.0,
    }
    conv_pool_path.write_text(json.dumps({"conversations": convs}), encoding="utf-8")

    report1 = prune_dead_mounts_and_validate_pool(conv_pool_path, max_idle_per_mount=8)
    assert str(dead_mount) in report1.removed_mounts
    updated1 = json.loads(conv_pool_path.read_text(encoding="utf-8"))["conversations"]
    assert "dead_0" not in updated1
    assert "busy_0" in updated1
    idle_remaining = [k for k, v in updated1.items() if v["status"] == "idle"]
    assert len(idle_remaining) == 8

    # Schema 2: pool_state.json ({"mounts": {...}})
    pool_state_path = tmp_path / "pool_state.json"
    pool_state_path.write_text(
        json.dumps(
            {
                "mounts": {
                    str(live_mount): {
                        "slots": [{"conv_id": f"s_{i}", "state": "idle", "last_used_ts": now_ts - 50.0 + i} for i in range(10)]
                    },
                    str(dead_mount): {
                        "slots": [{"conv_id": "dead_s", "state": "idle", "last_used_ts": now_ts - 50.0}]
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    report2 = prune_dead_mounts_and_validate_pool(pool_state_path, max_idle_per_mount=8)
    assert report2.kept_mounts == 1
    assert str(dead_mount) in report2.removed_mounts
    updated2 = json.loads(pool_state_path.read_text(encoding="utf-8"))["mounts"]
    assert len(updated2[str(live_mount)]["slots"]) == 8


def test_sigpipe_and_broken_pipe_immunity(monkeypatch: pytest.MonkeyPatch) -> None:
    install_sigpipe_immunity()
    if hasattr(signal, "SIGPIPE"):
        assert signal.getsignal(signal.SIGPIPE) == signal.SIG_IGN

    class BrokenStream:
        def write(self, _data: str) -> int:
            raise BrokenPipeError("pipe closed")

        def flush(self) -> None:
            raise BrokenPipeError("pipe closed")

    monkeypatch.setattr(sys, "stderr", BrokenStream())
    safe_log("test broken pipe immunity")
    runner.eprint("runner broken pipe immunity")


def test_runner_reconcile_dead_task_done_self_heal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runner, "STATE_DIR", tmp_path)
    monkeypatch.setattr(runner, "TASKS_DIR", tmp_path / "tasks")
    monkeypatch.setattr(runner, "POOL_FILE", tmp_path / "conv_pool.json")
    monkeypatch.setattr(runner, "pid_alive", lambda _pid: False)
    (tmp_path / "tasks").mkdir()

    done_res = tmp_path / "res_done.md"
    done_res.write_text("completed output\nDONE\n", encoding="utf-8")
    st_done_file = tmp_path / "tasks" / "t_done.json"
    st_done = {
        "task_id": "t_done",
        "status": "running",
        "pid": 999999,
        "conv_id": "c_heal",
        "result_path": str(done_res),
    }
    st_done_file.write_text(json.dumps(st_done), encoding="utf-8")
    assert runner.reconcile_dead_task_done(st_done_file, st_done) is True
    assert st_done["status"] == "done"
    assert st_done["app_state"] == "done"
    persisted = json.loads(st_done_file.read_text(encoding="utf-8"))
    assert persisted["status"] == "done"

    partial_res = tmp_path / "res_partial.md"
    partial_res.write_text("still writing...\n", encoding="utf-8")
    st_exit_file = tmp_path / "tasks" / "t_exit.json"
    st_exit = {
        "task_id": "t_exit",
        "status": "running",
        "pid": 999998,
        "result_path": str(partial_res),
    }
    st_exit_file.write_text(json.dumps(st_exit), encoding="utf-8")
    assert runner.reconcile_dead_task_done(st_exit_file, st_exit) is True
    assert st_exit["status"] == "exited"


def test_desktop_engine_facade_and_mcp_followup_model(short_uds_dir: Path, tmp_path: Path) -> None:
    sock_path = str(short_uds_dir / "eng.sock")
    server = MockAXUDSServer(sock_path)
    server.start()
    try:
        with DesktopEngine(
            socket_path=sock_path,
            state_dir=tmp_path / "state",
            auto_spawn_daemon=False,
        ) as eng:
            eng.ax_client._socket_factory = server.socket_factory()
            chk = eng.check()
            assert chk["daemon"]["ok"] is True
            assert chk["max_idle_convs_per_mount"] == 8

            model = eng.read_model()
            assert model["model_tier"] == "Neon"

            batch = eng.batch_conv_status(["c_busy", "c_idle"])
            assert batch["c_busy"]["in_progress"] is True
            assert batch["c_idle"]["in_progress"] is False

            pf = eng.preflight_sandbox(tmp_path)
            assert pf["ok"] is True

            st = eng.status()
            assert st["ok"] is True
            assert st["running"] == []
    finally:
        server.stop()

    tools_resp = mcp_desktop.handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert tools_resp is not None
    tools_by_name = {t["name"]: t for t in tools_resp["result"]["tools"]}
    assert "model" in tools_by_name["followup"]["inputSchema"]["properties"]
    prefix = mcp_desktop._cli_cmd_prefix()
    assert len(prefix) >= 1


def test_extract_conv_title_from_brief_eliminates_init_placeholder(tmp_path: Path) -> None:
    """验证源头提示词自动命名：首行注入任务主题且派活全链路严禁自动调用会抢占鼠标的 GUI rename-conv。"""
    import importlib.util

    runner_path = Path(__file__).resolve().parents[1] / "src/gemini_subagent/desktop/runner.py"
    spec = importlib.util.spec_from_file_location("subagent_desktop_runner_title_test", runner_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    brief = tmp_path / "task_brief.md"
    brief.write_text("# [工程/重] `gemini-subagent` 统一路由与单账号风控守卫\n\n正文内容\n", encoding="utf-8")
    title = mod.extract_conv_title_from_brief(brief, "task_brief")
    assert "初始化" not in title
    assert title.startswith("gemini-subagent 统一路由")
    assert len(title) <= mod.MAX_CONV_TITLE_CHARS

    # 源头命名：首条 Prompt 直接以「任务主题：<标题>」开头，由 Gemini 原生自动命名，零弹窗、零抢鼠标
    prompt = mod.build_prompt(tmp_path, str(tmp_path), "task_001", task_title=title)
    assert prompt.startswith(f"任务主题：{title}\n")

    # 物理防回归门禁：派活 / 追问 / 预建槽位均绝不自动调用会弹出 NSMenu 抢占鼠标的 rename_conversation_best_effort
    src = runner_path.read_text(encoding="utf-8")
    assert src.count("rename_conversation_best_effort(") == 1  # 仅保留函数定义，0 处自动调用

    # 预建槽位源头提示词不得包含「初始化」占位词
    swift_src = (Path(__file__).resolve().parents[1] / "native/macos/ax_helper.swift").read_text(encoding="utf-8")
    assert "初始化后台复用会话槽位" not in swift_src
    assert "任务主题：" in swift_src


def test_classify_pool_slots_orthogonal_and_lazy_lease_gc(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(runner, "TASKS_DIR", tmp_path / "empty_tasks")
    mount_a = tmp_path / "mount_a"
    mount_b = tmp_path / "mount_b"
    mount_a.mkdir()
    mount_b.mkdir()
    now = 1_800_000_000.0

    pool: dict[str, Any] = {
        "conversations": {
            "conv_healthy": {
                "mount_dir": str(mount_a),
                "status": "idle",
                "busy_pid": 0,
                "turns": 2,
                "last_used_ts": now - 50.0,
                "last_done": True,
                "last_outcome": "done",
                "reserved_until": 0.0,
            },
            "conv_expired": {
                "mount_dir": str(mount_a),
                "status": "idle",
                "busy_pid": 0,
                "turns": 1,
                "last_used_ts": now - 100.0,
                "last_done": True,
                "last_outcome": "done",
                "reserved_until": now - 30.0,
            },
            "conv_reserved": {
                "mount_dir": str(mount_a),
                "status": "idle",
                "busy_pid": 0,
                "turns": 0,
                "last_used_ts": now - 10.0,
                "last_done": True,
                "last_outcome": "done",
                "reserved_until": now + 1800.0,
            },
            "conv_unhealthy": {
                "mount_dir": str(mount_a),
                "status": "idle",
                "busy_pid": 0,
                "turns": 0,
                "last_used_ts": now - 20.0,
                "last_done": False,
                "last_outcome": "timeout",
                "reserved_until": 0.0,
            },
        }
    }

    res = runner.classify_pool_slots(pool, str(mount_a), now_ts=now, unfinished_convs=set())
    assert res["mount_dir"] == os.path.realpath(str(mount_a))
    assert res["mutated"] is True
    assert pool["conversations"]["conv_expired"]["reserved_until"] == 0.0
    assert res["usable_idle_ids"] == ["conv_expired", "conv_healthy"]
    assert res["busy_ids"] == []
    assert res["reserved_ids"] == ["conv_reserved"]
    assert res["unhealthy_idle_ids"] == ["conv_unhealthy"]
    assert set(res["excluded_ids"]) == {"conv_reserved", "conv_unhealthy"}
    assert res["excluded_reasons"] == {
        "reserved_active": 1,
        "unhealthy_last_outcome": 1,
    }

    # 幂等性校验：已归零租约不再触发 mutated
    res_again = runner.classify_pool_slots(pool, str(mount_a), now_ts=now, unfinished_convs=set())
    assert res_again["mutated"] is False
    assert res_again["usable_idle_ids"] == ["conv_expired", "conv_healthy"]

    # 脏时钟 (> now + 86400)、活跃 busy、unfinished_convs 与其他挂载目录隔离
    pool["conversations"]["conv_dirty_clock"] = {
        "mount_dir": str(mount_a),
        "status": "idle",
        "busy_pid": 0,
        "turns": 0,
        "last_used_ts": now - 200.0,
        "last_done": True,
        "last_outcome": "done",
        "reserved_until": now + 90_000.0,
    }
    pool["conversations"]["conv_busy"] = {
        "mount_dir": str(mount_a),
        "status": "busy",
        "busy_pid": os.getpid(),
        "turns": 3,
        "last_used_ts": now,
        "last_done": False,
        "last_outcome": "running",
    }
    pool["conversations"]["conv_unfinished"] = {
        "mount_dir": str(mount_a),
        "status": "idle",
        "busy_pid": 0,
        "turns": 1,
        "last_used_ts": now - 5.0,
    }
    pool["conversations"]["conv_other_mount"] = {
        "mount_dir": str(mount_b),
        "status": "idle",
        "busy_pid": 0,
        "turns": 0,
        "last_used_ts": now - 10.0,
        "last_done": True,
        "last_outcome": "done",
    }

    res_ext = runner.classify_pool_slots(
        pool,
        str(mount_a),
        now_ts=now,
        unfinished_convs={"conv_unfinished"},
    )
    assert res_ext["mutated"] is True
    assert pool["conversations"]["conv_dirty_clock"]["reserved_until"] == 0.0
    assert res_ext["usable_idle_ids"] == ["conv_dirty_clock", "conv_expired", "conv_healthy"]
    assert res_ext["busy_ids"] == ["conv_busy"]
    assert res_ext["reserved_ids"] == ["conv_reserved"]
    assert res_ext["unhealthy_idle_ids"] == ["conv_unfinished", "conv_unhealthy"]
    assert "conv_other_mount" in res_ext["excluded_ids"]
    assert res_ext["excluded_reasons"] == {
        "busy_active": 1,
        "reserved_active": 1,
        "unhealthy_last_outcome": 2,
    }

    # 向后兼容签名验证：pool_candidates_for_mount 复用 classify_pool_slots
    pref, excl = runner.pool_candidates_for_mount(
        {
            "conversations": {
                "conv_dirty_clock": pool["conversations"]["conv_dirty_clock"],
                "conv_other_mount": pool["conversations"]["conv_other_mount"],
            }
        },
        str(mount_a),
    )
    assert pref == ["conv_dirty_clock"]
    assert "conv_other_mount" in excl


def test_classify_pool_slots_symlink_and_realpath_consistency(tmp_path: Path) -> None:
    real_mount = tmp_path / "real_workspace"
    real_mount.mkdir()
    link_mount = tmp_path / "link_workspace"
    link_mount.symlink_to(real_mount)
    now = 1_800_000_000.0

    pool: dict[str, Any] = {
        "conversations": {
            "c_via_link": {
                "mount_dir": f"{link_mount}/",
                "status": "idle",
                "busy_pid": 0,
                "turns": 1,
                "last_used_ts": now - 40.0,
                "last_done": True,
                "last_outcome": "done",
            },
            "c_via_real": {
                "mount_dir": str(real_mount),
                "status": "idle",
                "busy_pid": 0,
                "turns": 2,
                "last_used_ts": now - 20.0,
                "last_done": True,
                "last_outcome": "done",
            },
        }
    }

    from_link = runner.classify_pool_slots(pool, str(link_mount), now_ts=now, unfinished_convs=set())
    from_real = runner.classify_pool_slots(pool, str(real_mount), now_ts=now, unfinished_convs=set())
    assert from_link["mount_dir"] == from_real["mount_dir"] == os.path.realpath(str(real_mount))
    assert from_link["usable_idle_ids"] == from_real["usable_idle_ids"] == ["c_via_link", "c_via_real"]


def test_cmd_pool_free_and_pool_status_unified_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import types

    state_dir = tmp_path / "state"
    tasks_dir = state_dir / "tasks"
    tasks_dir.mkdir(parents=True)
    mount_dir = tmp_path / "project_root"
    mount_dir.mkdir()

    monkeypatch.setattr(runner, "STATE_DIR", state_dir)
    monkeypatch.setattr(runner, "TASKS_DIR", tasks_dir)
    monkeypatch.setattr(runner, "POOL_FILE", state_dir / "conv_pool.json")
    monkeypatch.setattr(runner, "LOCK_FILE", state_dir / "dispatch.lock")
    monkeypatch.setattr(runner, "LOCK_QUEUE_DIR", state_dir / "lock_queue")
    monkeypatch.setattr(
        runner,
        "run_helper_json",
        lambda _argv, **_kw: (0, {"ok": True, "folder_mode": "exact", "mount_dir": str(mount_dir)}),
    )

    now = time.time()
    pool_data = {
        "conversations": {
            "c_res": {
                "mount_dir": str(mount_dir),
                "status": "idle",
                "busy_pid": 0,
                "turns": 1,
                "last_used_ts": now - 30.0,
                "last_done": True,
                "last_outcome": "done",
                "reserved_until": now + 1200.0,
                "conv_title": "保留中的槽位",
            },
            "c_bad": {
                "mount_dir": str(mount_dir),
                "status": "idle",
                "busy_pid": 0,
                "turns": 2,
                "last_used_ts": now - 60.0,
                "last_done": False,
                "last_outcome": "timeout",
                "reserved_until": 0.0,
                "conv_title": "异常待恢复槽位",
            },
        }
    }
    (state_dir / "conv_pool.json").write_text(json.dumps(pool_data, ensure_ascii=False), encoding="utf-8")

    rc_json = runner.cmd_pool_free(types.SimpleNamespace(dir=str(mount_dir), json=True))
    out_json = json.loads(capsys.readouterr().out)
    assert rc_json == 1
    assert out_json["free_count"] == 0
    assert out_json["usable_idle_count"] == 0
    assert out_json["reserved_count"] == 1
    assert out_json["unhealthy_idle_count"] == 1
    assert out_json["excluded_reasons"] == {
        "reserved_active": 1,
        "unhealthy_last_outcome": 1,
    }

    rc_txt = runner.cmd_pool_free(types.SimpleNamespace(dir=str(mount_dir), json=False))
    out_txt = capsys.readouterr().out
    assert rc_txt == 1
    assert "idle=0" in out_txt
    assert "reserved=1" in out_txt
    assert "unhealthy=1" in out_txt
    assert "不可复用原因" in out_txt

    rc_status = runner.cmd_pool_status(types.SimpleNamespace())
    out_status = capsys.readouterr().out
    assert rc_status == 0
    assert "保留剩余=" in out_status
    assert "待恢复(last_done=False)" in out_status
    assert "标题=保留中的槽位" in out_status
    assert "标题=异常待恢复槽位" in out_status


def test_build_prompt_reused_slot_boundary_and_slot_title_strip(tmp_path: Path) -> None:
    p_new = runner.build_prompt(tmp_path, str(tmp_path), "task_002", task_title="审计单测", is_reused_slot=False)
    assert p_new.startswith("任务主题：审计单测\n")

    p_reused = runner.build_prompt(tmp_path, str(tmp_path), "task_002", task_title="审计单测", is_reused_slot=True)
    assert p_reused.startswith("[TASK task_002 | 审计单测]\n")

    p_reused_empty = runner.build_prompt(tmp_path, str(tmp_path), "task_002", task_title="", is_reused_slot=True)
    assert p_reused_empty.startswith("[TASK task_002]\n")

    # 物理防回归门禁：runner.py 中仅保留函数定义，0 处自动调用 rename_conversation_best_effort
    runner_path = Path(__file__).resolve().parents[1] / "src/gemini_subagent/desktop/runner.py"
    src = runner_path.read_text(encoding="utf-8")
    assert src.count("rename_conversation_best_effort(") == 1

    # 尾部括号槽位标记在截断到 MAX_CONV_TITLE_CHARS 前自动剥离，避免出现截半的「（Slo」
    brief_zh = tmp_path / "slot_zh.md"
    brief_zh.write_text("# [工程/重] Desktop 槽位统一分类器与复用锚点命名加固（Slot 2/2）\n\n正文\n", encoding="utf-8")
    title_zh = runner.extract_conv_title_from_brief(brief_zh, "slot_zh")
    assert title_zh == "Desktop 槽位统一分类器与复用锚点命名加固"
    assert "（Slo" not in title_zh
    assert "Slot" not in title_zh
    assert len(title_zh) <= runner.MAX_CONV_TITLE_CHARS

    brief_en = tmp_path / "slot_en.md"
    brief_en.write_text("# [工程/重] Cloud 与 Router 跨平台引导与回退加固 (Slot 1/2)\n\n正文\n", encoding="utf-8")
    title_en = runner.extract_conv_title_from_brief(brief_en, "slot_en")
    assert title_en == "Cloud 与 Router 跨平台引导与回退加固"
    assert "(Slo" not in title_en
    assert "Slot" not in title_en
    assert len(title_en) <= runner.MAX_CONV_TITLE_CHARS


def test_multi_account_pool_isolation_and_per_account_pruning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """多账号槽位池严格隔离：user1 与 user2 共存互不串槽，分账号裁剪互不误杀。"""
    import types

    state_dir = tmp_path / "state"
    tasks_dir = state_dir / "tasks"
    tasks_dir.mkdir(parents=True)
    mount_dir = tmp_path / "workspace_repo"
    mount_dir.mkdir()
    now = 1_800_000_000.0

    monkeypatch.setattr(runner, "STATE_DIR", state_dir)
    monkeypatch.setattr(runner, "TASKS_DIR", tasks_dir)
    monkeypatch.setattr(runner, "POOL_FILE", state_dir / "conv_pool.json")
    monkeypatch.setattr(runner, "LOCK_FILE", state_dir / "dispatch.lock")
    monkeypatch.setattr(runner, "LOCK_QUEUE_DIR", state_dir / "lock_queue")

    pool: dict[str, Any] = {
        "conversations": {
            "c_u1_a": {
                "mount_dir": str(mount_dir),
                "user_alias": "user1",
                "status": "idle",
                "busy_pid": 0,
                "turns": 1,
                "last_used_ts": now - 50.0,
                "last_done": True,
                "last_outcome": "done",
            },
            "c_u2_a": {
                "mount_dir": str(mount_dir),
                "user_alias": "user2",
                "status": "idle",
                "busy_pid": 0,
                "turns": 0,
                "last_used_ts": now - 10.0,
                "last_done": True,
                "last_outcome": "done",
            },
        }
    }

    cls_u1 = runner.classify_pool_slots(pool, str(mount_dir), now_ts=now, unfinished_convs=set(), user_alias="user1")
    assert cls_u1["usable_idle_ids"] == ["c_u1_a"]
    assert cls_u1["other_account_ids"] == ["c_u2_a"]
    assert cls_u1["other_account_count"] == 1
    assert "c_u2_a" in cls_u1["excluded_ids"]
    assert cls_u1["excluded_reasons"] == {"other_account": 1}

    cls_u2 = runner.classify_pool_slots(pool, str(mount_dir), now_ts=now, unfinished_convs=set(), user_alias="user2")
    assert cls_u2["usable_idle_ids"] == ["c_u2_a"]
    assert cls_u2["other_account_ids"] == ["c_u1_a"]
    assert cls_u2["other_account_count"] == 1
    assert "c_u1_a" in cls_u2["excluded_ids"]

    pref_u1, excl_u1 = runner.pool_candidates_for_mount(pool, str(mount_dir), user_alias="user1")
    assert pref_u1 == ["c_u1_a"]
    assert "c_u2_a" in excl_u1

    # prune_idle_pool_entries 按 (user_alias, mount_dir) 独立裁剪：user1 满槽不误杀 user2
    prune_pool: dict[str, Any] = {"conversations": {}}
    for idx in range(4):
        prune_pool["conversations"][f"u1_{idx}"] = {
            "mount_dir": str(mount_dir),
            "user_alias": "user1",
            "status": "idle",
            "busy_pid": 0,
            "turns": idx,
            "last_used_ts": now - 100.0 + idx * 10.0,
            "last_done": True,
            "last_outcome": "done",
        }
    for idx in range(2):
        prune_pool["conversations"][f"u2_{idx}"] = {
            "mount_dir": str(mount_dir),
            "user_alias": "user2",
            "status": "idle",
            "busy_pid": 0,
            "turns": idx,
            "last_used_ts": now - 500.0 + idx * 10.0,
            "last_done": True,
            "last_outcome": "done",
        }
    pruned = runner.prune_idle_pool_entries(prune_pool, max_idle_per_mount=2)
    assert pruned == 2
    remaining_u1 = sorted(k for k, v in prune_pool["conversations"].items() if v["user_alias"] == "user1")
    remaining_u2 = sorted(k for k, v in prune_pool["conversations"].items() if v["user_alias"] == "user2")
    assert len(remaining_u1) == 2
    assert remaining_u2 == ["u2_0", "u2_1"]

    # cmd_pool_free 与 cmd_pool_status 多账号输出及未连接指引验证
    pool["conversations"]["c_legacy"] = {
        "mount_dir": str(mount_dir),
        "status": "idle",
        "busy_pid": 0,
        "turns": 0,
        "last_used_ts": now - 5.0,
        "last_done": True,
        "last_outcome": "done",
    }
    (state_dir / "conv_pool.json").write_text(json.dumps(pool, ensure_ascii=False), encoding="utf-8")

    monkeypatch.setattr(
        runner,
        "run_helper_json",
        lambda _argv, **_kw: (
            0,
            {
                "ok": True,
                "folder_mode": "unconnected",
                "mount_dir": "",
                "active_user_alias": "user1",
                "other_accounts_with_dir": ["user2"],
                "network_mounted_folders": ["/mnt/nas/shared"],
            },
        ),
    )
    rc_unconn = runner.cmd_pool_free(types.SimpleNamespace(dir=str(mount_dir), json=True))
    out_unconn = json.loads(capsys.readouterr().out)
    assert rc_unconn == 1
    assert out_unconn["active_user_alias"] == "user1"
    assert out_unconn["other_account_count"] == 1
    assert out_unconn["other_accounts_with_dir"] == ["user2"]
    assert out_unconn["network_mounted_folders"] == ["/mnt/nas/shared"]

    rc_unconn_txt = runner.cmd_pool_free(types.SimpleNamespace(dir=str(mount_dir), json=False))
    txt_unconn = capsys.readouterr().out
    assert rc_unconn_txt == 1
    assert "user2" in txt_unconn
    assert "bind-folder" in txt_unconn

    rc_st = runner.cmd_pool_status(types.SimpleNamespace())
    out_st = capsys.readouterr().out
    assert rc_st == 0
    assert "账号=user1" in out_st
    assert "账号=user2" in out_st
    assert "账号=legacy" in out_st


def test_forbidden_mount_path_allows_external_ssd_and_gates_network_mounts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """面向公开用户的通用路径校验：放行外接 SSD，硬拦截高危根目录，按环境变量可选拦截网络卷。"""
    monkeypatch.delenv("GEMINI_SUBAGENT_BLOCK_NETWORK_MOUNTS", raising=False)
    monkeypatch.delenv("GEMINI_APP_RUN_BLOCK_NETWORK_MOUNTS", raising=False)

    # 1. 外接高速 SSD 与常规本地项目目录默认放行
    ext_ssd_proj = "/Volumes/MySSD/my-project"
    assert runner.is_forbidden_mount_path(ext_ssd_proj)[0] is False
    assert runner.is_forbidden_mount_path(str(tmp_path / "local-repo"))[0] is False
    assert runner.is_forbidden_mount_path(str(Path.home() / "Projects" / "demo-app"))[0] is False

    # 2. 高危系统根目录与顶层 /Volumes 默认硬拦截
    for dangerous in (
        "/",
        str(Path.home()),
        "~",
        "/Applications",
        "/System",
        "/Library",
        "/Volumes",
        "/tmp",
        "/private/tmp",
    ):
        blocked, reason = runner.is_forbidden_mount_path(dangerous)
        assert blocked is True, f"Expected {dangerous} to be forbidden"
        assert reason

    # 3. 网络卷默认仅识别告警，不硬拦截；显式设置环境变量后硬拦截（仍不误杀外接 SSD）
    assert runner.is_network_mount_path("/mnt/nas/shared-repo")[0] is True
    assert runner.is_network_mount_path("smb://fileserver/team/repo")[0] is True
    assert runner.is_network_mount_path("/Volumes/OfficeShare/repo", mount_fstype_fn=lambda _p: "smbfs")[0] is True
    assert runner.is_forbidden_mount_path("/mnt/nas/shared-repo")[0] is False

    monkeypatch.setenv("GEMINI_SUBAGENT_BLOCK_NETWORK_MOUNTS", "1")
    net_blocked, net_reason = runner.is_forbidden_mount_path("/mnt/nas/shared-repo")
    assert net_blocked is True
    assert "网络" in net_reason
    assert runner.is_forbidden_mount_path("/Volumes/OfficeShare/repo", mount_fstype_fn=lambda _p: "smbfs")[0] is True
    assert runner.is_forbidden_mount_path(ext_ssd_proj, mount_fstype_fn=lambda _p: "apfs")[0] is False


def test_suggest_bind_root_adaptive_parent_and_safe_fallbacks() -> None:
    """AI 自适应目录推荐：优先安全父级工作区，遇 $HOME 或 /Volumes 自动安全退回单项目。"""
    home = Path.home()

    # ~/Projects/new-app -> 推荐父级工作区 ~/Projects
    s_proj = runner.suggest_bind_root(home / "Projects" / "new-app")
    assert s_proj["scope"] == "workspace_parent"
    assert s_proj["suggested_root"] == str((home / "Projects").resolve(strict=False))
    assert s_proj["alternatives"] == [str((home / "Projects" / "new-app").resolve(strict=False))]

    # ~/top-level-repo -> 父目录为 $HOME，严禁推荐 $HOME，安全退回项目本身
    s_top = runner.suggest_bind_root(home / "top-level-repo")
    assert s_top["scope"] == "single_project"
    assert s_top["suggested_root"] == str((home / "top-level-repo").resolve(strict=False))
    assert s_top["suggested_root"] != str(home.resolve(strict=False))

    # /Volumes/WorkSSD/repos/app-b -> 推荐 /Volumes/WorkSSD/repos
    s_ssd_sub = runner.suggest_bind_root(Path("/Volumes/WorkSSD/repos/app-b"))
    assert s_ssd_sub["scope"] == "workspace_parent"
    assert s_ssd_sub["suggested_root"] == str(Path("/Volumes/WorkSSD/repos").resolve(strict=False))

    # /Volumes/WorkSSD/my-repo -> 绝不推荐 /Volumes；外接盘根本身或项目本身均安全
    s_ssd_repo = runner.suggest_bind_root(Path("/Volumes/WorkSSD/my-repo"))
    assert s_ssd_repo["suggested_root"] != "/Volumes"

    # /Volumes/WorkSSD -> 父目录为 /Volumes，绝不推荐 /Volumes，安全退回 single_project
    s_ssd_root = runner.suggest_bind_root(Path("/Volumes/WorkSSD"))
    assert s_ssd_root["scope"] == "single_project"
    assert s_ssd_root["suggested_root"] == str(Path("/Volumes/WorkSSD").resolve(strict=False))
    assert s_ssd_root["suggested_root"] != "/Volumes"


def test_guided_connect_folder_clipboard_polling_and_error_gates(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """一键引导绑定：高危目录与受控网络卷拦截、剪贴板自动复制 + 轮询第 3 次收敛、超时返回 ERR_BIND_TIMEOUT。"""
    monkeypatch.delenv("GEMINI_SUBAGENT_BLOCK_NETWORK_MOUNTS", raising=False)
    monkeypatch.delenv("GEMINI_APP_RUN_BLOCK_NETWORK_MOUNTS", raising=False)

    # 1. 高危根目录拦截
    res_root = runner.guided_connect_folder(Path("/Applications"), emit_guidance=False)
    assert res_root["ok"] is False
    assert res_root["code"] == 13
    assert res_root["error_code"] == "ERR_FORBIDDEN_MOUNT_PATH"

    # 2. 开启网络卷拦截开关时拦截网络路径
    monkeypatch.setenv("GEMINI_SUBAGENT_BLOCK_NETWORK_MOUNTS", "1")
    res_net = runner.guided_connect_folder(Path("/mnt/nas/shared-repo"), emit_guidance=False)
    assert res_net["ok"] is False
    assert res_net["code"] == 13
    assert res_net["error_code"] == "ERR_FORBIDDEN_MOUNT_PATH"
    monkeypatch.delenv("GEMINI_SUBAGENT_BLOCK_NETWORK_MOUNTS", raising=False)

    # 3. 剪贴板写入推荐父级工作区 + 第 3 次轮询绑定成功
    workspace = tmp_path / "my-workspace"
    project = workspace / "service-a"
    project.mkdir(parents=True)
    copied_texts: list[str] = []
    clock = [0.0]
    calls = {"n": 0}

    def fake_resolve(_p: Path) -> dict[str, Any]:
        calls["n"] += 1
        # call 1 为首次检查，call 2/3 未连接，call 4 为第 3 次轮询命中父级挂载
        if calls["n"] >= 4:
            return {
                "ok": True,
                "folder_mode": "parent",
                "mount_dir": str(workspace.resolve()),
                "active_user_alias": "user1",
                "other_accounts_with_dir": ["user2"],
                "network_mounted_folders": [],
            }
        return {
            "ok": True,
            "folder_mode": "unconnected",
            "mount_dir": "",
            "active_user_alias": "user1",
            "other_accounts_with_dir": ["user2"],
            "network_mounted_folders": [],
        }

    def fake_sleep(dt: float) -> None:
        clock[0] += dt

    res_ok = runner.guided_connect_folder(
        project,
        wait_sec=10.0,
        poll_interval=0.5,
        auto_root=True,
        resolve_fn=fake_resolve,
        copy_fn=lambda txt: copied_texts.append(txt),
        sleep_fn=fake_sleep,
        now_fn=lambda: clock[0],
        emit_guidance=False,
    )
    assert res_ok["ok"] is True
    assert res_ok["bound"] is True
    assert res_ok["polls"] == 3
    assert res_ok["active_user_alias"] == "user1"
    assert res_ok["bind_scope"] == "workspace_parent"
    assert res_ok["suggested_bind_root"] == str(workspace.resolve())
    assert copied_texts == [str(workspace.resolve())]

    # 4. 超时返回 ERR_BIND_TIMEOUT，且 auto_root=False 复制精确项目目录
    copied_exact: list[str] = []
    clock2 = [0.0]
    res_timeout = runner.guided_connect_folder(
        project,
        wait_sec=1.5,
        poll_interval=0.5,
        auto_root=False,
        resolve_fn=lambda _p: {
            "ok": True,
            "folder_mode": "unconnected",
            "mount_dir": "",
            "active_user_alias": "user1",
        },
        copy_fn=lambda txt: copied_exact.append(txt),
        sleep_fn=lambda dt: clock2.__setitem__(0, clock2[0] + dt),
        now_fn=lambda: clock2[0],
        emit_guidance=False,
    )
    assert res_timeout["ok"] is False
    assert res_timeout["code"] == 13
    assert res_timeout["error_code"] == "ERR_BIND_TIMEOUT"
    assert res_timeout["polls"] == 3
    assert copied_exact == [str(project.resolve())]

    # 5. 防回归门禁：runner.py 中 rename_conversation_best_effort( 严格保持为 1（仅定义、0 自动调用）
    runner_src = (Path(__file__).resolve().parents[1] / "src/gemini_subagent/desktop/runner.py").read_text(encoding="utf-8")
    assert runner_src.count("rename_conversation_best_effort(") == 1


def test_zero_focus_steal_pool_defaults_and_no_silent_folder_menu(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """防回归门禁：默认 RESERVE_SECONDS == 0 避免完工槽位冻结 2 小时触发 prepare-pool 抢焦点，且默认重派严禁静默追加 --allow-folder-menu。"""
    # 1. 默认 RESERVE_SECONDS 必须为 0（可用环境变量按需覆写）
    monkeypatch.delenv("GEMINI_APP_RUN_RESERVE_SEC", raising=False)
    assert runner.RESERVE_SECONDS == 0
    assert runner.get_reserve_sec() == 0.0
    monkeypatch.setenv("GEMINI_APP_RUN_RESERVE_SEC", "120")
    assert runner.get_reserve_sec() == 120.0
    monkeypatch.delenv("GEMINI_APP_RUN_RESERVE_SEC", raising=False)

    # 2. release_pool_lease 完工释放后 reserved_until 必须为 0.0，槽位立即可复用
    state_dir = tmp_path / "state"
    tasks_dir = state_dir / "tasks"
    tasks_dir.mkdir(parents=True)
    mount_dir = tmp_path / "repo"
    mount_dir.mkdir()
    monkeypatch.setattr(runner, "STATE_DIR", state_dir)
    monkeypatch.setattr(runner, "TASKS_DIR", tasks_dir)
    monkeypatch.setattr(runner, "POOL_FILE", state_dir / "conv_pool.json")
    monkeypatch.setattr(runner, "LOCK_FILE", state_dir / "dispatch.lock")
    monkeypatch.setattr(runner, "LOCK_QUEUE_DIR", state_dir / "lock_queue")

    pool_init = {
        "conversations": {
            "c_slot_1": {
                "mount_dir": str(mount_dir),
                "user_alias": "user1",
                "status": "busy",
                "busy_pid": 999999,
                "turns": 1,
                "last_used_ts": 1_800_000_000.0,
                "last_done": False,
                "last_outcome": "running",
            },
            "c_slot_2": {
                "mount_dir": str(mount_dir),
                "user_alias": "user1",
                "status": "idle",
                "busy_pid": 0,
                "turns": 0,
                "last_used_ts": 1_799_999_000.0,
                "last_done": True,
                "last_outcome": "done",
            },
        }
    }
    (state_dir / "conv_pool.json").write_text(json.dumps(pool_init, ensure_ascii=False), encoding="utf-8")
    runner.release_pool_lease("c_slot_1", 999999, last_done=True, last_outcome="done")
    reloaded = runner.load_pool()
    assert reloaded["conversations"]["c_slot_1"]["status"] == "idle"
    assert reloaded["conversations"]["c_slot_1"]["reserved_until"] == 0.0
    cls_after = runner.classify_pool_slots(reloaded, str(mount_dir), unfinished_convs=set(), user_alias="user1")
    assert set(cls_after["usable_idle_ids"]) == {"c_slot_1", "c_slot_2"}
    assert cls_after["reserved_ids"] == []

    # 3. dispatch_new_conversation_locked 默认 allow_folder_menu=False 时绝不附加 --allow-folder-menu
    captured_args: list[list[str]] = []

    def fake_run_helper(argv: list[str], **_kw: Any) -> tuple[int, dict[str, Any]]:
        captured_args.append(list(argv))
        return 0, {"ok": True, "conv_id": "c_slot_2", "mount_dir": str(mount_dir), "dispatch_mode": "reuse"}

    monkeypatch.setattr(runner, "run_helper_json", fake_run_helper)
    rc, resp, cid = runner.dispatch_new_conversation_locked(
        mount_dir,
        str(mount_dir),
        "test prompt",
        "t1",
        12345,
        {"c_slot_1"},
        False,
        model="Neon",
        user_alias="user1",
    )
    assert rc == 0 and resp["ok"] is True and cid == "c_slot_2"
    assert len(captured_args) == 1
    assert "--allow-folder-menu" not in captured_args[0]
    assert "--preferred-conv" in captured_args[0] and "c_slot_2" in captured_args[0]
    assert "--exclude-conv" in captured_args[0] and "c_slot_1" in captured_args[0]

    # 4. 仅显式 allow_folder_menu=True 时才允许附带 --allow-folder-menu
    captured_args.clear()
    rc2, resp2, _ = runner.dispatch_new_conversation_locked(
        mount_dir,
        str(mount_dir),
        "test prompt",
        "t2",
        12345,
        {"c_slot_1"},
        False,
        model="Neon",
        user_alias="user1",
        allow_folder_menu=True,
    )
    assert rc2 == 0 and resp2["ok"] is True
    assert "--allow-folder-menu" in captured_args[0]

    # 5. ax_helper.swift 源码结构防回归：AXOutline 跳过与 stale_preferred_conv_ids 回报已就位
    swift_src = (Path(__file__).resolve().parents[1] / "native/macos/ax_helper.swift").read_text(encoding="utf-8")
    assert 'skipRoles: ["AXOutline"]' in swift_src
    assert "stale_preferred_conv_ids" in swift_src
    assert "onMenuClosed" in swift_src
    assert "modelLabelMatchesTarget" in swift_src

    # 6. 非阻塞 60s 软保护排序：刚完工槽位 (turns=1, 5s 前) 排在更老空闲槽位 (turns=3, 300s 前) 之后，但两者均立即可复用不触发 prepare-pool
    now_soft = 1_800_000_500.0
    soft_pool = {
        "conversations": {
            "c_just_finished": {
                "mount_dir": str(mount_dir),
                "user_alias": "user1",
                "status": "idle",
                "busy_pid": 0,
                "turns": 1,
                "last_used_ts": now_soft - 5.0,
                "last_done": True,
                "last_outcome": "done",
            },
            "c_older_idle": {
                "mount_dir": str(mount_dir),
                "user_alias": "user1",
                "status": "idle",
                "busy_pid": 0,
                "turns": 3,
                "last_used_ts": now_soft - 300.0,
                "last_done": True,
                "last_outcome": "done",
            },
            # v1.0.0 存量无 user_alias / 无 reserved_until 旧格式槽位平滑兼容
            "c_v100_legacy": {
                "mount_dir": str(mount_dir),
                "status": "idle",
                "busy_pid": 0,
                "turns": 2,
                "last_used_ts": now_soft - 500.0,
                "last_done": True,
                "last_outcome": "done",
            },
        }
    }
    cls_soft = runner.classify_pool_slots(soft_pool, str(mount_dir), now_ts=now_soft, unfinished_convs=set(), user_alias="user1")
    assert cls_soft["reserved_ids"] == []
    assert cls_soft["usable_idle_ids"] == ["c_v100_legacy", "c_older_idle", "c_just_finished"]

    # 7. _apply_stale_preferred_pruning：turns==0 立即清除，turns>=1 需连续 2 次未命中才淘汰
    prune_pool = {
        "conversations": {
            "c_poison_0": {"mount_dir": str(mount_dir), "turns": 0, "status": "idle"},
            "c_proven_2": {"mount_dir": str(mount_dir), "turns": 2, "status": "idle"},
        }
    }
    excl_set: set[str] = set()
    assert runner._apply_stale_preferred_pruning(prune_pool, ["c_poison_0", "c_proven_2"], excl_set) is True
    assert "c_poison_0" not in prune_pool["conversations"]
    assert prune_pool["conversations"]["c_proven_2"]["stale_miss_count"] == 1
    assert excl_set == {"c_poison_0", "c_proven_2"}
    # 第 2 次连续未命中后才淘汰 c_proven_2
    assert runner._apply_stale_preferred_pruning(prune_pool, ["c_proven_2"], excl_set) is True
    assert "c_proven_2" not in prune_pool["conversations"]


def test_bulk_cleanup_selection_overflow_queue_and_cli(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """验收批量删除与防内存膨胀：溢出槽位自动入队 _pending_delete_ids，cleanup-convs 仅删当天未复用/溢出自动化会话，严格保护运行中任务与保留池。"""
    import types

    state_dir = tmp_path / "state"
    tasks_dir = state_dir / "tasks"
    tasks_dir.mkdir(parents=True)
    mount_dir = tmp_path / "proj"
    mount_dir.mkdir()
    now_ts = 1_797_240_000.0  # 2026-12-14 local time
    today = __import__("datetime").datetime.fromtimestamp(now_ts).date().isoformat()
    yesterday = (
        __import__("datetime").datetime.fromtimestamp(now_ts).date()
        - __import__("datetime").timedelta(days=1)
    ).isoformat()

    monkeypatch.setattr(runner, "STATE_DIR", state_dir)
    monkeypatch.setattr(runner, "TASKS_DIR", tasks_dir)
    monkeypatch.setattr(runner, "POOL_FILE", state_dir / "conv_pool.json")
    monkeypatch.setattr(runner, "LOCK_FILE", state_dir / "dispatch.lock")
    monkeypatch.setattr(runner, "LOCK_QUEUE_DIR", state_dir / "lock_queue")

    # 1. prune_idle_pool_entries 裁剪溢出槽位时必须记入 _pending_delete_ids（不再静默遗弃成僵尸会话）
    pool_over: dict[str, Any] = {"conversations": {}}
    for idx in range(5):
        pool_over["conversations"][f"c_ov_{idx}"] = {
            "mount_dir": str(mount_dir),
            "user_alias": "user1",
            "status": "idle",
            "busy_pid": 0,
            "turns": idx,
            "last_used_ts": now_ts - idx * 60.0,
            "last_done": True,
            "last_outcome": "done",
        }
    evicted_cnt = runner.prune_idle_pool_entries(pool_over, max_idle_per_mount=2)
    assert evicted_cnt == 3
    assert len(pool_over["_pending_delete_ids"]) == 3

    # 2. select_cleanup_conv_ids：保留 keep=2 健康低轮数池槽位 + 保护活跃 busy；删除当天孤儿/溢出/异常会话，不误删前一天或其他账号
    monkeypatch.setattr(runner, "pid_alive", lambda pid: pid == 88888)
    pool_clean: dict[str, Any] = {
        "_pending_delete_ids": ["c_overflow_1"],
        "conversations": {
            "c_busy": {
                "mount_dir": str(mount_dir),
                "user_alias": "user1",
                "status": "busy",
                "busy_pid": 88888,
                "turns": 1,
                "last_used_ts": now_ts,
                "last_done": False,
                "last_outcome": "running",
            },
            "c_keep_1": {
                "mount_dir": str(mount_dir),
                "user_alias": "user1",
                "status": "idle",
                "busy_pid": 0,
                "turns": 1,
                "last_used_ts": now_ts - 10.0,
                "last_done": True,
                "last_outcome": "done",
            },
            "c_keep_2": {
                "mount_dir": str(mount_dir),
                "user_alias": "user1",
                "status": "idle",
                "busy_pid": 0,
                "turns": 2,
                "last_used_ts": now_ts - 20.0,
                "last_done": True,
                "last_outcome": "done",
            },
            "c_extra_pool": {
                "mount_dir": str(mount_dir),
                "user_alias": "user1",
                "status": "idle",
                "busy_pid": 0,
                "turns": 5,
                "last_used_ts": now_ts - 30.0,
                "last_done": True,
                "last_outcome": "done",
            },
            "c_other_acct": {
                "mount_dir": str(mount_dir),
                "user_alias": "user2",
                "status": "idle",
                "busy_pid": 0,
                "turns": 1,
                "last_used_ts": now_ts - 5.0,
                "last_done": True,
                "last_outcome": "done",
            },
        },
    }
    task_records = [
        {"conv_id": "c_orphan_today", "started_at": f"{today}T10:00:00", "mount_dir": str(mount_dir), "user_alias": "user1"},
        {"conv_id": "c_yesterday", "started_at": f"{yesterday}T10:00:00", "mount_dir": str(mount_dir), "user_alias": "user1"},
        {"conv_id": "c_busy", "started_at": f"{today}T11:00:00", "mount_dir": str(mount_dir), "user_alias": "user1"},
    ]
    plan = runner.select_cleanup_conv_ids(
        pool_clean,
        task_records,
        target_date=today,
        mount_dir=str(mount_dir),
        user_alias="user1",
        keep_slots=2,
        now_ts=now_ts,
    )
    assert plan["kept_pool_ids"] == ["c_keep_1", "c_keep_2"]
    assert plan["protected_busy_ids"] == ["c_busy"]
    assert set(plan["candidate_ids"]) == {"c_overflow_1", "c_orphan_today", "c_extra_pool"}
    assert "c_busy" not in plan["candidate_ids"]
    assert "c_yesterday" not in plan["candidate_ids"]
    assert "c_other_acct" not in plan["candidate_ids"]

    # 3. cmd_cleanup_convs 优先走纯 HTTP GzXR5e（秒级删除）并清理池与 _pending_delete_ids
    (state_dir / "conv_pool.json").write_text(json.dumps(pool_clean, ensure_ascii=False), encoding="utf-8")
    (tasks_dir / "t1.json").write_text(json.dumps(task_records[0], ensure_ascii=False), encoding="utf-8")
    seen_helper_calls: list[list[str]] = []

    def fake_helper(argv: list[str], **_kw: Any) -> tuple[int, dict[str, Any]]:
        seen_helper_calls.append(list(argv))
        if argv[0] == "resolve-mount":
            return 0, {"ok": True, "active_user_alias": "user1"}
        if argv[0] == "delete-convs":
            cids = [argv[i + 1] for i in range(len(argv) - 1) if argv[i] == "--conv-id"]
            return 0, {"ok": True, "deleted_ids": cids, "not_found_ids": [], "skipped_busy_ids": [], "failed_ids": [], "deleted_count": len(cids)}
        return 0, {"ok": True}

    monkeypatch.setattr(runner, "run_helper_json", fake_helper)
    monkeypatch.setattr(
        runner,
        "_http_batch_delete_convs",
        lambda cids, **_kw: {
            "ok": True,
            "transport": "http_gzxr5e",
            "deleted_ids": list(cids),
            "not_found_ids": [],
            "skipped_busy_ids": [],
            "failed_ids": [],
            "deleted_count": len(cids),
        },
    )
    rc = runner.cmd_cleanup_convs(
        types.SimpleNamespace(
            date=today,
            today=True,
            all_tracked=False,
            dir=str(mount_dir),
            keep=2,
            dry_run=False,
            json=True,
        )
    )
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True
    assert out["transport"] == "http_gzxr5e"
    assert out["deleted_count"] == 3
    assert set(out["deleted_ids"]) == {"c_overflow_1", "c_orphan_today", "c_extra_pool"}
    # 纯 HTTP 成功时绝不触发慢速 AX delete-convs
    assert not any(call[0] == "delete-convs" for call in seen_helper_calls)
    after_pool = runner.load_pool()
    assert "c_extra_pool" not in after_pool["conversations"]
    assert after_pool.get("_pending_delete_ids", []) == []
    assert "c_keep_1" in after_pool["conversations"]
    assert "c_busy" in after_pool["conversations"]

    # 4. batch_delete_conversations_http 纯 HTTP 并发 RPC (GzXR5e) 单元测试 + 跨账号误删保护
    from gemini_subagent.cloud.batch_delete import batch_delete_conversations_http, normalize_conv_id

    assert normalize_conv_id("sidebar.conversation.c_abc123") == "c_abc123"
    seen_urls: list[str] = []

    def fake_opener(req: Any, _timeout: float) -> tuple[int, str]:
        seen_urls.append(req.full_url)
        if req.get_method() == "GET":
            return 200, '{"SNlM0e":"tok_test_1","cfb2h":"bl_test","FdrFJe":"fs_1","oPEP7c":"user@example.com"}'
        return 200, ')]}\'\n[["wrb.fr","GzXR5e","[]",null,null,null,"generic"]]'

    res_http = batch_delete_conversations_http(
        ["sidebar.conversation.c_1", "c_2"],
        cookie_header="__Secure-1PSID=test_c1",
        authuser="0",
        expected_email="user@example.com",
        opener=fake_opener,
    )
    assert res_http["ok"] is True
    assert res_http["transport"] == "http_gzxr5e"
    assert res_http["deleted_count"] == 2
    assert any("rpcids=GzXR5e" in u for u in seen_urls)

    # expected_email 不匹配时必须 fail-closed 拒绝误删
    res_mismatch = batch_delete_conversations_http(
        ["c_1"],
        cookie_header="__Secure-1PSID=test_c1",
        authuser="0",
        expected_email="other@example.com",
        opener=fake_opener,
    )
    assert res_mismatch["ok"] is False
    assert res_mismatch["error"] == "account_mismatch"

    # 5. ax_helper.swift 源码防回归：批量删除子命令与运行中保护均已就位
    swift_src = (Path(__file__).resolve().parents[1] / "native/macos/ax_helper.swift").read_text(encoding="utf-8")
    assert 'if cmd == "delete-conv" || cmd == "delete-convs"' in swift_src
    assert "deleteSingleConversation" in swift_src
    assert 'axString($0, "AXIdentifier") == "more_button"' in swift_src
