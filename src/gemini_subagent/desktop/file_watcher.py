"""Event-driven result.md watcher using macOS/BSD select.kqueue() with poll fallback."""

from __future__ import annotations

import os
import select
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable


@dataclass(frozen=True)
class WatchResult:
    status: str  # "done" | "timeout" | "dead_process"
    path: Path
    elapsed_ms: float
    backend: str  # "kqueue" | "poll" | "instant"
    detail: str = ""


class ResultWatcher:
    """Sub-5ms kqueue(KQ_FILTER_VNODE) watcher for trailing DONE marker in result.md.

    Supports:
      - Watching the parent directory when result.md does not exist yet
      - Following atomic os.replace() / rename() swaps by re-arming on KQ_NOTE_RENAME | KQ_NOTE_DELETE
      - Periodic liveness checks to converge cleanly on dead processes without hanging
      - Automatic fallback to short-interval polling on non-BSD platforms
    """

    def __init__(
        self,
        result_path: str | Path,
        done_marker: str = "DONE",
        poll_fallback_sec: float = 0.05,
        liveness_interval_sec: float = 2.0,
        dead_grace_sec: float = 1.5,
        force_poll: bool = False,
    ) -> None:
        self.result_path = Path(result_path)
        self.done_marker = done_marker
        self.poll_fallback_sec = max(0.005, float(poll_fallback_sec))
        self.liveness_interval_sec = max(0.02, float(liveness_interval_sec))
        self.dead_grace_sec = max(0.0, float(dead_grace_sec))
        self.use_kqueue = (not force_poll) and hasattr(select, "kqueue")

    def has_done_marker(self) -> bool:
        """Inspect only the last 4KB of result_path to check whether the last non-empty line is DONE."""
        try:
            with self.result_path.open("rb") as f:
                f.seek(0, os.SEEK_END)
                size = f.tell()
                if size == 0:
                    return False
                read_len = min(size, 4096)
                f.seek(size - read_len)
                tail = f.read(read_len).decode("utf-8", errors="ignore")
            for line in reversed(tail.splitlines()):
                stripped = line.strip()
                if stripped:
                    cleaned = stripped.strip("`*_ \t\r")
                    return stripped == self.done_marker or cleaned == self.done_marker
            return False
        except OSError:
            return False

    def wait(
        self,
        timeout_sec: float = 300.0,
        liveness_check: Callable[[], bool] | None = None,
    ) -> WatchResult:
        t0 = time.monotonic()
        deadline = t0 + max(0.0, float(timeout_sec))
        if self.has_done_marker():
            return WatchResult("done", self.result_path, (time.monotonic() - t0) * 1000.0, "instant")

        if self.use_kqueue:
            return self._wait_kqueue(t0, deadline, liveness_check)
        return self._wait_poll(t0, deadline, liveness_check)

    def _check_dead(
        self,
        liveness_check: Callable[[], bool] | None,
        last_check_at: float,
        dead_since: float | None,
    ) -> tuple[float, float | None, bool]:
        if liveness_check is None:
            return last_check_at, dead_since, False
        now = time.monotonic()
        if now - last_check_at < self.liveness_interval_sec:
            return last_check_at, dead_since, False
        alive = True
        try:
            alive = bool(liveness_check())
        except Exception:
            alive = True
        if alive:
            return now, None, False
        if dead_since is None:
            return now, now, (self.dead_grace_sec <= 0.0)
        return now, dead_since, (now - dead_since) >= self.dead_grace_sec

    def _open_watch_fd(self, path: Path) -> int:
        flags = getattr(os, "O_EVTONLY", os.O_RDONLY)
        return os.open(str(path), flags)

    def _wait_kqueue(
        self,
        t0: float,
        deadline: float,
        liveness_check: Callable[[], bool] | None,
    ) -> WatchResult:
        kq = select.kqueue()
        watch_fd: int | None = None
        watching_file = False
        last_liveness = t0
        dead_since: float | None = None

        vnode_file_flags = (
            select.KQ_NOTE_WRITE
            | select.KQ_NOTE_EXTEND
            | select.KQ_NOTE_RENAME
            | select.KQ_NOTE_DELETE
            | select.KQ_NOTE_ATTRIB
        )
        vnode_dir_flags = select.KQ_NOTE_WRITE | select.KQ_NOTE_RENAME

        def close_watch_fd() -> None:
            nonlocal watch_fd
            if watch_fd is not None:
                try:
                    os.close(watch_fd)
                except OSError:
                    pass
                watch_fd = None

        def arm_watcher() -> None:
            nonlocal watch_fd, watching_file
            close_watch_fd()
            if self.result_path.exists():
                try:
                    watch_fd = self._open_watch_fd(self.result_path)
                    watching_file = True
                    ev = select.kevent(
                        watch_fd,
                        filter=select.KQ_FILTER_VNODE,
                        flags=select.KQ_EV_ADD | select.KQ_EV_ENABLE | select.KQ_EV_CLEAR,
                        fflags=vnode_file_flags,
                    )
                    kq.control([ev], 0, 0)
                    return
                except OSError:
                    close_watch_fd()

            parent = self.result_path.parent
            parent.mkdir(parents=True, exist_ok=True)
            watch_fd = self._open_watch_fd(parent)
            watching_file = False
            ev = select.kevent(
                watch_fd,
                filter=select.KQ_FILTER_VNODE,
                flags=select.KQ_EV_ADD | select.KQ_EV_ENABLE | select.KQ_EV_CLEAR,
                fflags=vnode_dir_flags,
            )
            kq.control([ev], 0, 0)

        try:
            arm_watcher()
            if self.has_done_marker():
                return WatchResult("done", self.result_path, (time.monotonic() - t0) * 1000.0, "kqueue")

            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    if self.has_done_marker():
                        return WatchResult("done", self.result_path, (time.monotonic() - t0) * 1000.0, "kqueue")
                    return WatchResult("timeout", self.result_path, (time.monotonic() - t0) * 1000.0, "kqueue")

                wait_slice = min(remaining, self.liveness_interval_sec)
                events = kq.control(None, 4, wait_slice)

                if events:
                    rearm_needed = False
                    for ev in events:
                        if not watching_file and self.result_path.exists():
                            rearm_needed = True
                        elif watching_file and (ev.fflags & (select.KQ_NOTE_RENAME | select.KQ_NOTE_DELETE)):
                            rearm_needed = True
                    if self.has_done_marker():
                        return WatchResult("done", self.result_path, (time.monotonic() - t0) * 1000.0, "kqueue")
                    if rearm_needed:
                        arm_watcher()
                        if self.has_done_marker():
                            return WatchResult("done", self.result_path, (time.monotonic() - t0) * 1000.0, "kqueue")

                last_liveness, dead_since, is_dead = self._check_dead(liveness_check, last_liveness, dead_since)
                if is_dead:
                    if self.has_done_marker():
                        return WatchResult("done", self.result_path, (time.monotonic() - t0) * 1000.0, "kqueue")
                    return WatchResult(
                        "dead_process",
                        self.result_path,
                        (time.monotonic() - t0) * 1000.0,
                        "kqueue",
                        detail="process_or_session_terminated_without_done",
                    )
        finally:
            close_watch_fd()
            kq.close()

    def _wait_poll(
        self,
        t0: float,
        deadline: float,
        liveness_check: Callable[[], bool] | None,
    ) -> WatchResult:
        last_liveness = t0
        dead_since: float | None = None
        while True:
            if self.has_done_marker():
                return WatchResult("done", self.result_path, (time.monotonic() - t0) * 1000.0, "poll")
            now = time.monotonic()
            if now >= deadline:
                return WatchResult("timeout", self.result_path, (now - t0) * 1000.0, "poll")
            last_liveness, dead_since, is_dead = self._check_dead(liveness_check, last_liveness, dead_since)
            if is_dead:
                if self.has_done_marker():
                    return WatchResult("done", self.result_path, (time.monotonic() - t0) * 1000.0, "poll")
                return WatchResult(
                    "dead_process",
                    self.result_path,
                    (time.monotonic() - t0) * 1000.0,
                    "poll",
                    detail="process_or_session_terminated_without_done",
                )
            time.sleep(min(self.poll_fallback_sec, max(0.005, deadline - now)))
