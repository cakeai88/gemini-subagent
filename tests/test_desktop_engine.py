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
