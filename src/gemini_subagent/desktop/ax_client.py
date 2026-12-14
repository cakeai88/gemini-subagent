"""Persistent Unix Domain Socket (NDJSON) client for gemini-ax-helper with CLI fallback."""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Sequence

try:
    import fcntl
except ImportError:  # Windows 兼容
    fcntl = None  # type: ignore[assignment]


def install_sigpipe_immunity() -> None:
    """Ignore SIGPIPE so a closed parent stdout/stderr pipe never kills background pollers."""
    if hasattr(signal, "SIGPIPE"):
        try:
            signal.signal(signal.SIGPIPE, signal.SIG_IGN)
        except (ValueError, OSError):
            # Ignore when invoked outside the main thread or on restricted platforms.
            pass


def safe_log(msg: str) -> None:
    """Write a diagnostic line to stderr while remaining completely immune to BrokenPipeError."""
    try:
        sys.stderr.write(msg.rstrip("\n") + "\n")
        sys.stderr.flush()
    except (BrokenPipeError, OSError):
        pass


def default_socket_path() -> str:
    env_sock = os.environ.get("GEMINI_SUBAGENT_AX_SOCKET", "").strip()
    if env_sock:
        return env_sock
    uid = os.getuid() if hasattr(os, "getuid") else (os.environ.get("USERNAME") or "user")
    return str(Path(tempfile.gettempdir()) / f"gemini-subagent-ax-{uid}.sock")


class AXDaemonClient:
    """Persistent UDS NDJSON client with flock-deduplicated auto-spawn and 3-tier fallback.

    Fallback ladder for `batch_conv_status`:
      L1 (<10ms): persistent UDS NDJSON `batch-status`
      L2 (~80-250ms): one-shot CLI `gemini-ax-helper batch-status --conv-ids ...`
      L3 (legacy): per-conversation CLI `gemini-ax-helper conv-status --conv-id ...`
    """

    def __init__(
        self,
        helper_bin: str = "gemini-ax-helper",
        socket_path: str | None = None,
        connect_timeout: float = 0.25,
        io_timeout: float = 1.5,
        spawn_wait_timeout: float = 1.2,
        circuit_cooldown_sec: float = 30.0,
        auto_spawn: bool = True,
        idle_timeout_sec: int = 600,
        socket_factory: Callable[[], socket.socket] | None = None,
    ) -> None:
        install_sigpipe_immunity()
        self.helper_bin = str(helper_bin)
        self.socket_path = str(socket_path) if socket_path else default_socket_path()
        self.lock_path = self.socket_path + ".spawn.lock"
        self.connect_timeout = float(connect_timeout)
        self.io_timeout = float(io_timeout)
        self.spawn_wait_timeout = float(spawn_wait_timeout)
        self._socket_factory = socket_factory
        self.circuit_cooldown_sec = float(circuit_cooldown_sec)
        self.auto_spawn = bool(auto_spawn)
        self.idle_timeout_sec = int(idle_timeout_sec)

        self._lock = threading.RLock()
        self._sock: socket.socket | None = None
        self._rfile: Any = None
        self._uds_disabled_until: float = 0.0
        self._consecutive_uds_failures: int = 0
        self._batch_cli_supported: bool = True

    def __enter__(self) -> "AXDaemonClient":
        return self

    def __exit__(self, _exc_type: Any, _exc: Any, _tb: Any) -> None:
        self.close()

    def close(self) -> None:
        with self._lock:
            self._close_locked()

    def _close_locked(self) -> None:
        if self._rfile is not None:
            try:
                self._rfile.close()
            except OSError:
                pass
            self._rfile = None
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None

    def _connect_locked(self) -> bool:
        if self._sock is not None:
            return True
        if time.monotonic() < self._uds_disabled_until:
            return False

        if self._try_raw_connect():
            self._consecutive_uds_failures = 0
            return True

        if self.auto_spawn and self._spawn_daemon_with_lock():
            if self._try_raw_connect():
                self._consecutive_uds_failures = 0
                return True

        self._consecutive_uds_failures += 1
        self._uds_disabled_until = time.monotonic() + self.circuit_cooldown_sec
        return False

    def _try_raw_connect(self) -> bool:
        if self._socket_factory is not None:
            try:
                sock = self._socket_factory()
                sock.settimeout(self.io_timeout)
                self._sock = sock
                self._rfile = sock.makefile("rb")
                return True
            except OSError:
                return False
        if not hasattr(socket, "AF_UNIX"):
            return False
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.connect_timeout)
        try:
            sock.connect(self.socket_path)
            sock.settimeout(self.io_timeout)
            self._sock = sock
            self._rfile = sock.makefile("rb")
            return True
        except OSError:
            try:
                sock.close()
            except OSError:
                pass
            return False

    def _spawn_daemon_with_lock(self) -> bool:
        lock_fd: int | None = None
        try:
            Path(self.lock_path).parent.mkdir(parents=True, exist_ok=True)
            lock_fd = os.open(self.lock_path, os.O_CREAT | os.O_RDWR, 0o600)
            if fcntl is not None:
                fcntl.flock(lock_fd, fcntl.LOCK_EX)
            # Re-probe under lock so concurrent callers do not spawn duplicate daemons.
            if self._try_raw_connect():
                self._close_locked()
                return True

            popen_kwargs: dict[str, Any] = {
                "stdin": subprocess.DEVNULL,
                "stdout": subprocess.DEVNULL,
                "stderr": subprocess.DEVNULL,
                "close_fds": True,
            }
            if sys.platform != "win32":
                popen_kwargs["start_new_session"] = True
            subprocess.Popen(
                [
                    self.helper_bin,
                    "daemon",
                    "--socket",
                    self.socket_path,
                    "--idle-timeout",
                    str(self.idle_timeout_sec),
                ],
                **popen_kwargs,
            )
            deadline = time.monotonic() + self.spawn_wait_timeout
            while time.monotonic() < deadline:
                if (self._socket_factory is not None or os.path.exists(self.socket_path)) and self._try_raw_connect():
                    self._close_locked()
                    return True
                time.sleep(0.02)
            return False
        except OSError as exc:
            safe_log(f"[ax_client] daemon spawn error: {exc}")
            return False
        finally:
            if lock_fd is not None:
                try:
                    if fcntl is not None:
                        fcntl.flock(lock_fd, fcntl.LOCK_UN)
                    os.close(lock_fd)
                except OSError:
                    pass

    def request_uds(self, payload: dict[str, Any]) -> dict[str, Any] | None:
        """Send one NDJSON request over UDS with a single transparent reconnect retry."""
        with self._lock:
            req = dict(payload)
            req.setdefault("id", uuid.uuid4().hex[:8])
            wire = (json.dumps(req, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")

            for attempt in range(2):
                if not self._connect_locked():
                    return None
                try:
                    assert self._sock is not None and self._rfile is not None
                    self._sock.sendall(wire)
                    line = self._rfile.readline(65537)
                    if not line:
                        raise ConnectionResetError("uds_eof")
                    resp = json.loads(line.decode("utf-8"))
                    if not isinstance(resp, dict):
                        raise ValueError("uds_non_dict_response")
                    if resp.get("id") not in (None, req["id"]):
                        raise ConnectionResetError("uds_id_mismatch")
                    self._consecutive_uds_failures = 0
                    return resp
                except (OSError, json.JSONDecodeError, ValueError):
                    self._close_locked()
                    if attempt == 1:
                        self._consecutive_uds_failures += 1
                        if self._consecutive_uds_failures >= 2:
                            self._uds_disabled_until = time.monotonic() + self.circuit_cooldown_sec
                        return None
            return None

    def ping(self) -> bool:
        resp = self.request_uds({"cmd": "ping"})
        return bool(resp and resp.get("ok"))

    def shutdown(self) -> bool:
        resp = self.request_uds({"cmd": "shutdown"})
        self.close()
        return bool(resp and resp.get("ok"))

    def read_model(self) -> dict[str, Any]:
        resp = self.request_uds({"cmd": "read-model"})
        if resp and resp.get("ok"):
            return {
                "ok": True,
                "model_tier": str(resp.get("model_tier") or ""),
                "model_readable": bool(resp.get("model_readable", False)),
                "transport": "uds",
            }
        cli = self._cli_json(
            ["read-model"],
            fallback_default={"ok": False, "model_tier": "", "model_readable": False},
        )
        cli.setdefault("transport", "cli")
        return cli

    def conv_status(self, conv_id: str, allow_tool: bool = False) -> dict[str, Any]:
        if not conv_id:
            return {"ok": False, "conv_found": False, "in_progress": False, "needs_attention": False}
        resp = self.request_uds(
            {
                "cmd": "conv-status",
                "conv_id": conv_id,
                "allow_tool_confirmation": bool(allow_tool),
            }
        )
        if resp and resp.get("ok"):
            out = dict(resp)
            out.setdefault("transport", "uds")
            return out
        argv = ["conv-status", "--conv-id", conv_id]
        if allow_tool:
            argv.append("--allow-tool-confirmation")
        cli = self._cli_json(
            argv,
            fallback_default={
                "ok": False,
                "conv_id": conv_id,
                "conv_found": False,
                "in_progress": False,
                "needs_attention": False,
            },
        )
        cli.setdefault("transport", "cli")
        return cli

    def batch_conv_status(self, conv_ids: Sequence[str]) -> dict[str, dict[str, Any]]:
        """Query multiple conversations in one pass: UDS -> CLI batch-status -> legacy conv-status."""
        unique_ids = list(dict.fromkeys(cid for cid in conv_ids if cid))
        if not unique_ids:
            return {}

        resp = self.request_uds({"cmd": "batch-status", "conv_ids": unique_ids})
        if resp and resp.get("ok"):
            payload_map = resp.get("statuses") if isinstance(resp.get("statuses"), dict) else resp.get("results")
            if isinstance(payload_map, dict):
                return payload_map

        if self._batch_cli_supported:
            cli_resp = self._cli_json(["batch-status", "--conv-ids", ",".join(unique_ids)])
            if cli_resp and cli_resp.get("ok"):
                cli_map = cli_resp.get("statuses") if isinstance(cli_resp.get("statuses"), dict) else cli_resp.get("results")
                if isinstance(cli_map, dict):
                    return cli_map
            if cli_resp and cli_resp.get("_unsupported"):
                self._batch_cli_supported = False

        merged: dict[str, dict[str, Any]] = {}
        for cid in unique_ids:
            single = self._cli_json(["conv-status", "--conv-id", cid])
            merged[cid] = single if single else {"state": "unknown", "conv_found": False, "matched_id": cid}
        return merged

    def _cli_json(
        self,
        args: list[str],
        timeout: float = 5.0,
        fallback_default: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        try:
            proc = subprocess.run(
                [self.helper_bin, *args],
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
            if proc.returncode != 0:
                stderr_lower = (proc.stderr or "").lower()
                stdout_lower = (proc.stdout or "").lower()
                if "unknown" in stderr_lower or "未知子命令" in (proc.stdout or "") or "unknown" in stdout_lower:
                    return {"ok": False, "_unsupported": True}
                return dict(fallback_default) if fallback_default is not None else {}
            raw = (proc.stdout or "").strip()
            for line in reversed(raw.splitlines()):
                line = line.strip()
                if line.startswith("{") and line.endswith("}"):
                    parsed = json.loads(line)
                    if isinstance(parsed, dict):
                        return parsed
            return dict(fallback_default) if fallback_default is not None else {}
        except (OSError, subprocess.SubprocessError, json.JSONDecodeError) as exc:
            safe_log(f"[ax_client] cli fallback error ({args[0] if args else 'helper'}): {exc}")
            return dict(fallback_default) if fallback_default is not None else {}
