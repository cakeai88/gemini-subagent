"""High-level Desktop automation engine facade for gemini-subagent.

Unifies the persistent AX UDS daemon client, kqueue result watcher,
Seatbelt sandbox preflight self-healing, and the legacy-compatible runner.
"""

from __future__ import annotations

import dataclasses
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable

from .ax_client import AXDaemonClient, default_socket_path, install_sigpipe_immunity
from .file_watcher import ResultWatcher, WatchResult
from .sandbox_preflight import (
    DEFAULT_MAX_IDLE_CONVS_PER_MOUNT,
    assess_pool_health,
    ensure_self_contained_venv,
    inspect_venv_health,
    prune_dead_mounts_and_validate_pool,
)


def resolve_helper_binary(
    explicit: Path | str | None = None,
    *,
    pkg_dir: Path | None = None,
) -> Path:
    """按优先级自动定位已编译的 gemini-ax-helper 二进制文件。"""
    if explicit:
        return Path(explicit).expanduser()
    env_bin = os.environ.get("GEMINI_APP_RUN_HELPER_BIN", "").strip()
    if env_bin:
        return Path(env_bin).expanduser()

    base_pkg = pkg_dir or Path(__file__).resolve().parent
    candidates: list[Path] = []
    if len(base_pkg.parents) >= 3:
        candidates.append(base_pkg.parents[2] / "native" / "macos" / "gemini-ax-helper")
    candidates.append(base_pkg / "gemini-ax-helper")
    candidates.append(Path.home() / ".local" / "bin" / "gemini-ax-helper")
    which_bin = shutil.which("gemini-ax-helper")
    if which_bin:
        candidates.append(Path(which_bin))
    candidates.append(Path.home() / ".local" / "share" / "geminidock" / "gemini-ax-helper")

    for cand in candidates:
        if cand.is_file():
            return cand
    return candidates[0]


class DesktopEngine:
    """Facade coordinating AX UDS daemon, kqueue watcher, preflight, and runner."""

    def __init__(
        self,
        *,
        helper_bin: Path | str | None = None,
        socket_path: Path | str | None = None,
        state_dir: Path | str | None = None,
        auto_spawn_daemon: bool = True,
        runner_script: Path | str | None = None,
    ) -> None:
        install_sigpipe_immunity()
        self._pkg_dir = Path(__file__).resolve().parent
        self.helper_bin = resolve_helper_binary(helper_bin, pkg_dir=self._pkg_dir)
        self.socket_path = Path(socket_path) if socket_path else Path(default_socket_path())
        self.state_dir = Path(
            state_dir
            or os.environ.get("GEMINI_APP_RUN_STATE_DIR")
            or (Path(tempfile.gettempdir()) / "gemini-app-run-state")
        )
        self.runner_script = Path(runner_script) if runner_script else (self._pkg_dir / "runner.py")
        self.ax_client = AXDaemonClient(
            helper_bin=str(self.helper_bin),
            socket_path=str(self.socket_path),
            auto_spawn=auto_spawn_daemon,
        )

    def close(self) -> None:
        self.ax_client.close()

    def __enter__(self) -> "DesktopEngine":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    @property
    def pool_file(self) -> Path:
        return self.state_dir / "conv_pool.json"

    @property
    def tasks_dir(self) -> Path:
        return self.state_dir / "tasks"

    def check(self) -> dict[str, Any]:
        """Return health summary of helper binary, UDS daemon, and conversation pool."""
        daemon_alive = False
        daemon_error = ""
        try:
            daemon_alive = bool(self.ax_client.ping())
        except Exception as exc:
            daemon_error = str(exc)
        pool_health = assess_pool_health(self.pool_file)
        return {
            "ok": bool(self.helper_bin.exists() or daemon_alive),
            "helper_bin": str(self.helper_bin),
            "helper_exists": self.helper_bin.exists(),
            "socket_path": str(self.socket_path),
            "daemon": {"ok": daemon_alive, "error": daemon_error},
            "pool": pool_health,
            "max_idle_convs_per_mount": DEFAULT_MAX_IDLE_CONVS_PER_MOUNT,
        }

    def read_model(self) -> dict[str, Any]:
        """Read current Gemini.app model tier via UDS daemon with CLI fallback."""
        res = self.ax_client.read_model()
        if res.get("ok"):
            return res
        if self.helper_bin.exists():
            return self._run_helper_cli(["read-model"], timeout_sec=10.0)
        return res

    def set_model(self, model: str = "Neon") -> dict[str, Any]:
        """Switch Gemini.app model tier via UDS daemon with CLI fallback."""
        res = self.ax_client.request_uds({"cmd": "set-model", "model": model})
        if isinstance(res, dict) and res.get("ok"):
            return res
        if self.helper_bin.exists():
            return self._run_helper_cli(["set-model", "--model", model], timeout_sec=12.0)
        return res if isinstance(res, dict) else {"ok": False, "error": "daemon_unavailable"}

    def conv_status(self, conv_id: str, *, allow_tool: bool = False) -> dict[str, Any]:
        """Query single conversation status via AXDaemonClient."""
        return self.ax_client.conv_status(conv_id, allow_tool=allow_tool)

    def batch_conv_status(self, conv_ids: list[str]) -> dict[str, dict[str, Any]]:
        """Query multiple conversations in one batch via 3-tier AX fallback."""
        return self.ax_client.batch_conv_status(conv_ids)

    def watch_result(
        self,
        result_path: Path | str,
        *,
        timeout_sec: float = 900.0,
        liveness_check: Callable[[], bool] | None = None,
        dead_grace_sec: float = 1.5,
        poll_fallback_sec: float = 0.05,
    ) -> WatchResult:
        """Wait for a task's result.md to finish with DONE using kqueue."""
        watcher = ResultWatcher(
            Path(result_path),
            poll_fallback_sec=poll_fallback_sec,
            dead_grace_sec=dead_grace_sec,
        )
        return watcher.wait(timeout_sec=timeout_sec, liveness_check=liveness_check)

    def preflight_sandbox(
        self,
        project_dir: Path | str,
        *,
        pool_file: Path | str | None = None,
        repair_venv: bool = True,
        prune_pool: bool = True,
        max_idle_per_mount: int | None = None,
    ) -> dict[str, Any]:
        """Run Seatbelt .venv self-healing and dead mount pool pruning."""
        proj = Path(project_dir).resolve()
        venv_report = (
            ensure_self_contained_venv(proj)
            if repair_venv
            else inspect_venv_health(proj)
        )
        target_pool = Path(pool_file) if pool_file else self.pool_file
        pool_report = (
            prune_dead_mounts_and_validate_pool(
                target_pool,
                max_idle_per_mount=max_idle_per_mount or DEFAULT_MAX_IDLE_CONVS_PER_MOUNT,
            )
            if prune_pool
            else None
        )
        venv_ok = venv_report.status in ("healthy", "repaired", "missing_venv", "missing", "absent")
        venv_dict = dataclasses.asdict(venv_report)
        venv_dict["venv_dir"] = str(venv_report.venv_dir)
        pool_dict = dataclasses.asdict(pool_report) if pool_report is not None else None
        return {
            "ok": venv_ok,
            "project_dir": str(proj),
            "venv": venv_dict,
            "pool": pool_dict,
        }

    def pool_status(self) -> dict[str, Any]:
        """Return structured pool health and conversation counts."""
        return assess_pool_health(self.pool_file)

    def prepare_pool(
        self,
        target_dir: Path | str,
        *,
        count: int = 1,
        model: str = "Neon",
        timeout_sec: float = 180.0,
    ) -> dict[str, Any]:
        """Pre-warm reusable mounted conversation slots via runner CLI."""
        argv = [
            "prepare-pool",
            "--dir",
            str(Path(target_dir).expanduser().resolve()),
            "--count",
            str(max(1, int(count))),
        ]
        if model:
            argv += ["--model", model]
        return self._run_runner_cli(argv, timeout_sec=timeout_sec)

    def dispatch(
        self,
        project_dir: Path | str,
        brief_path: Path | str,
        *,
        model: str = "Neon",
        timeout_min: float = 15.0,
        conv_title: str = "",
        extra_args: list[str] | None = None,
    ) -> dict[str, Any]:
        """Dispatch a new task to Gemini.app via runner CLI."""
        argv = [
            "--dir",
            str(Path(project_dir).expanduser().resolve()),
            "--brief",
            str(Path(brief_path).expanduser().resolve()),
            "--timeout",
            str(timeout_min),
        ]
        if model:
            argv += ["--model", model]
        if conv_title:
            argv += ["--conv-title", conv_title]
        if extra_args:
            argv.extend(extra_args)
        return self._run_runner_cli(argv, timeout_sec=max(60.0, timeout_min * 60.0 + 30.0))

    def followup(
        self,
        project_dir: Path | str,
        brief_path: Path | str,
        conv_id: str,
        *,
        model: str = "Neon",
        timeout_min: float = 15.0,
        extra_args: list[str] | None = None,
    ) -> dict[str, Any]:
        """Send a follow-up task into an existing conversation via runner CLI."""
        argv = [
            "--dir",
            str(Path(project_dir).expanduser().resolve()),
            "--brief",
            str(Path(brief_path).expanduser().resolve()),
            "--conv-id",
            conv_id,
            "--timeout",
            str(timeout_min),
        ]
        if model:
            argv += ["--model", model]
        if extra_args:
            argv.extend(extra_args)
        return self._run_runner_cli(argv, timeout_sec=max(60.0, timeout_min * 60.0 + 30.0))

    def status(self, *, show_all: bool = False) -> dict[str, Any]:
        """Inspect task states in state_dir/tasks, self-healing dead tasks with DONE."""
        from . import runner as _runner

        tasks_dir = self.tasks_dir
        if not tasks_dir.exists():
            return {"ok": True, "running": [], "recent": [], "total_recent": 0}
        files = sorted(tasks_dir.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
        running: list[dict[str, Any]] = []
        recent: list[dict[str, Any]] = []
        for f in files:
            try:
                st = json.loads(f.read_text(encoding="utf-8"))
            except Exception:
                continue
            status_val = st.get("status", "unknown")
            if status_val in ("queued", "dispatching", "running"):
                if _runner.reconcile_dead_task_done(f, st):
                    recent.append(st)
                else:
                    running.append(st)
            else:
                recent.append(st)
        return {
            "ok": True,
            "running": running,
            "recent": recent if show_all else recent[:5],
            "total_recent": len(recent),
        }

    def _run_helper_cli(self, args: list[str], *, timeout_sec: float = 15.0) -> dict[str, Any]:
        t0 = time.monotonic()
        try:
            proc = subprocess.run(
                [str(self.helper_bin), *args],
                capture_output=True,
                text=True,
                timeout=timeout_sec,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return {
                "ok": False,
                "error": str(exc),
                "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 2),
            }
        raw = (proc.stdout or "").strip()
        try:
            data = json.loads(raw) if raw else {"ok": proc.returncode == 0}
        except json.JSONDecodeError:
            data = {"ok": False, "error": f"non_json_helper_output: {raw[:200]}"}
        data.setdefault("exit_code", proc.returncode)
        return data

    def _run_runner_cli(self, args: list[str], *, timeout_sec: float = 120.0) -> dict[str, Any]:
        env = os.environ.copy()
        env["GEMINI_APP_RUN_STATE_DIR"] = str(self.state_dir)
        env["GEMINI_APP_RUN_HELPER_BIN"] = str(self.helper_bin)
        t0 = time.monotonic()
        try:
            proc = subprocess.run(
                [sys.executable, str(self.runner_script), *args],
                capture_output=True,
                text=True,
                timeout=timeout_sec,
                env=env,
            )
            return {
                "ok": proc.returncode == 0,
                "exit_code": proc.returncode,
                "stdout": proc.stdout,
                "stderr": proc.stderr,
                "elapsed_sec": round(time.monotonic() - t0, 3),
            }
        except subprocess.TimeoutExpired as exc:
            return {
                "ok": False,
                "exit_code": 124,
                "error": f"runner_timeout_after_{timeout_sec}s",
                "stdout": (exc.stdout or "") if isinstance(exc.stdout, str) else "",
                "stderr": (exc.stderr or "") if isinstance(exc.stderr, str) else "",
                "elapsed_sec": round(time.monotonic() - t0, 3),
            }
        except OSError as exc:
            return {
                "ok": False,
                "exit_code": 1,
                "error": str(exc),
                "elapsed_sec": round(time.monotonic() - t0, 3),
            }
