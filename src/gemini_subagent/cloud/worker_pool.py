"""进程内异步任务调度引擎（毫秒级派发、原子落盘、取消令牌与防僵尸清理）。

默认使用进程内 ThreadPoolExecutor（派发延迟 < 1ms），当设置环境变量
`SUBAGENT_CLOUD_ISOLATED_WORKER=1` 或构造参数 `isolated_worker=True` 时，
无缝回退至独立子进程隔离模式。
"""

from __future__ import annotations

import atexit
import json
import os
import subprocess
import tempfile
import threading
import time
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable


def write_json_atomic(
    target: Path,
    payload: dict[str, Any],
    *,
    fsync: bool = True,
    mode: int | None = None,
) -> None:
    """POSIX 原子落盘：同目录临时文件写入后 `os.replace`，杜绝并发读取到半写 JSON。"""
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=str(target.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        with os.fdopen(fd, "wb") as fp:
            fp.write(raw)
            fp.flush()
            if fsync:
                os.fsync(fp.fileno())
        if mode is not None:
            try:
                os.chmod(tmp_path, mode)
            except OSError:
                pass
        os.replace(tmp_path, target)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


class CancelledTaskError(RuntimeError):
    """任务被取消或超时中断时抛出。"""


class CancelToken:
    """线程安全取消令牌，支持注册底层流/子进程关闭钩子实现毫秒级中断。"""

    def __init__(self) -> None:
        self._event = threading.Event()
        self._lock = threading.Lock()
        self._reason: str | None = None
        self._closers: list[Callable[[], None]] = []

    @property
    def event(self) -> threading.Event:
        """暴露底层 threading.Event，直接兼容上游 stream_gemini_turn(cancel_event=...)。"""
        return self._event

    @property
    def is_cancelled(self) -> bool:
        return self._event.is_set()

    @property
    def reason(self) -> str | None:
        return self._reason

    def register_closer(self, closer: Callable[[], None]) -> None:
        immediate = False
        with self._lock:
            if self._event.is_set():
                immediate = True
            else:
                self._closers.append(closer)
        if immediate:
            try:
                closer()
            except Exception:
                pass

    def cancel(self, reason: str = "user_cancelled") -> bool:
        with self._lock:
            if self._event.is_set():
                return False
            self._reason = reason
            self._event.set()
            closers = list(self._closers)
            self._closers.clear()
        for cb in closers:
            try:
                cb()
            except Exception:
                pass
        return True

    def raise_if_cancelled(self) -> None:
        if self._event.is_set():
            raise CancelledTaskError(self._reason or "cancelled")


@dataclass(slots=True)
class TaskRecord:
    task_id: str
    status: str
    created_at: float
    updated_at: float
    dispatch_ms: float
    mode: str  # "in_process" | "isolated_subprocess"
    result: dict[str, Any] | None = None
    error: str | None = None
    gate_payload: dict[str, Any] | None = None  # 151 问卷或 154 操作确认载荷
    meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "status": self.status,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "dispatch_ms": round(self.dispatch_ms, 3),
            "mode": self.mode,
            "result": self.result,
            "error": self.error,
            "gate_payload": self.gate_payload,
            "meta": self.meta,
        }


TaskStateCallback = Callable[[str, dict[str, Any] | None], None]
TaskHandler = Callable[[dict[str, Any], CancelToken, TaskStateCallback], dict[str, Any]]

_TERMINAL_STATUSES = frozenset({"completed", "failed", "cancelled", "timed_out"})
_GATE_STATUSES = frozenset(
    {"awaiting_confirmation_154", "awaiting_questionnaire_151", "needs_approval", "needs_input"}
)


class CloudWorkerPool:
    """进程内异步任务调度引擎，兼容 `SUBAGENT_CLOUD_ISOLATED_WORKER=1` 子进程回退。"""

    def __init__(
        self,
        *,
        state_dir: Path,
        max_workers: int = 8,
        isolated_worker: bool | None = None,
        task_timeout_sec: float = 900.0,
        reap_interval_sec: float = 5.0,
    ) -> None:
        self._state_dir = Path(state_dir)
        self._state_dir.mkdir(parents=True, exist_ok=True)
        if isolated_worker is None:
            isolated_worker = os.environ.get("SUBAGENT_CLOUD_ISOLATED_WORKER", "0") == "1"
        self._isolated = bool(isolated_worker)
        self._timeout = float(task_timeout_sec)
        self._executor = ThreadPoolExecutor(
            max_workers=max(1, int(max_workers)),
            thread_name_prefix="subagent-cloud-worker",
        )
        self._guard = threading.RLock()
        self._records: dict[str, TaskRecord] = {}
        self._task_locks: dict[str, threading.Lock] = {}
        self._tokens: dict[str, CancelToken] = {}
        self._futures: dict[str, Future[Any]] = {}
        self._procs: dict[str, subprocess.Popen[Any]] = {}
        self._dispatch_count = 0
        self._dispatch_total_ms = 0.0
        self._closed = False
        self._stop_reaper = threading.Event()
        self._reaper = threading.Thread(
            target=self._reap_loop,
            args=(max(0.2, float(reap_interval_sec)),),
            name="subagent-cloud-reaper",
            daemon=True,
        )
        self._reaper.start()
        atexit.register(self.shutdown)

    @property
    def isolated_worker(self) -> bool:
        return self._isolated

    @property
    def state_dir(self) -> Path:
        return self._state_dir

    def state_path(self, task_id: str) -> Path:
        return self._state_dir / f"{task_id}.json"

    def submit(
        self,
        payload: dict[str, Any],
        handler: TaskHandler,
        *,
        task_id: str | None = None,
        isolated_cmd: list[str] | None = None,
    ) -> TaskRecord:
        t0 = time.perf_counter()
        tid = task_id or uuid.uuid4().hex
        token = CancelToken()
        now = time.time()

        if self._isolated and isolated_cmd is not None:
            rec = TaskRecord(
                task_id=tid,
                status="running",
                created_at=now,
                updated_at=now,
                dispatch_ms=0.0,
                mode="isolated_subprocess",
            )
            with self._guard:
                self._records[tid] = rec
                self._tokens[tid] = token
                self._task_locks.setdefault(tid, threading.Lock())
            self._persist_record(tid, rec, fsync=False)
            popen_kwargs: dict[str, Any] = {
                "stdin": subprocess.DEVNULL,
                "stdout": subprocess.DEVNULL,
                "stderr": subprocess.DEVNULL,
            }
            if os.name == "nt":
                popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            else:
                popen_kwargs["start_new_session"] = True
            proc = subprocess.Popen(
                isolated_cmd,
                **popen_kwargs,
            )
            rec.dispatch_ms = (time.perf_counter() - t0) * 1000.0
            token.register_closer(proc.terminate)
            with self._guard:
                self._procs[tid] = proc
                self._dispatch_count += 1
                self._dispatch_total_ms += rec.dispatch_ms
            self._persist_record(tid, rec, fsync=False)
            return rec

        rec = TaskRecord(
            task_id=tid,
            status="queued",
            created_at=now,
            updated_at=now,
            dispatch_ms=0.0,
            mode="in_process",
        )
        with self._guard:
            self._records[tid] = rec
            self._tokens[tid] = token
            self._task_locks.setdefault(tid, threading.Lock())

        def _runner() -> None:
            self._transition(tid, "running", fsync=False)
            try:
                token.raise_if_cancelled()
                res = handler(
                    payload,
                    token,
                    lambda st, gate=None: self._transition(tid, st, gate_payload=gate, fsync=True),
                )
                token.raise_if_cancelled()
                cur_status = self._records[tid].status if tid in self._records else "running"
                final_status = cur_status if cur_status in _GATE_STATUSES else "completed"
                self._transition(tid, final_status, result=res, fsync=True)
            except CancelledTaskError as exc:
                st = "timed_out" if str(exc) == "timeout" else "cancelled"
                self._transition(tid, st, error=str(exc), fsync=True)
            except Exception as exc:  # noqa: BLE001
                if token.is_cancelled:
                    st = "timed_out" if token.reason == "timeout" else "cancelled"
                    self._transition(tid, st, error=token.reason or str(exc), fsync=True)
                else:
                    self._transition(tid, "failed", error=f"{type(exc).__name__}: {exc}", fsync=True)

        fut = self._executor.submit(_runner)
        rec.dispatch_ms = (time.perf_counter() - t0) * 1000.0
        with self._guard:
            self._futures[tid] = fut
            self._dispatch_count += 1
            self._dispatch_total_ms += rec.dispatch_ms
        # 原子写入初始快照（跳过 fsync 保持 < 1ms 派发延迟，终态写盘执行 fsync）
        self._persist_record(tid, rec, fsync=False)
        return rec

    def _transition(
        self,
        task_id: str,
        status: str,
        *,
        result: dict[str, Any] | None = None,
        error: str | None = None,
        gate_payload: dict[str, Any] | None = None,
        fsync: bool = True,
    ) -> None:
        with self._guard:
            lock = self._task_locks.setdefault(task_id, threading.Lock())
            rec = self._records.get(task_id)
        if rec is None:
            return
        with lock:
            if rec.status in _TERMINAL_STATUSES and status not in _TERMINAL_STATUSES:
                return
            rec.status = status
            rec.updated_at = time.time()
            if result is not None:
                rec.result = result
            if error is not None:
                rec.error = error
            if gate_payload is not None:
                rec.gate_payload = gate_payload
            write_json_atomic(self.state_path(task_id), rec.to_dict(), fsync=fsync, mode=0o600)

    def _persist_record(self, task_id: str, rec: TaskRecord, *, fsync: bool = False) -> None:
        with self._guard:
            lock = self._task_locks.setdefault(task_id, threading.Lock())
        with lock:
            write_json_atomic(self.state_path(task_id), rec.to_dict(), fsync=fsync, mode=0o600)

    def get_status(self, task_id: str) -> dict[str, Any] | None:
        with self._guard:
            rec = self._records.get(task_id)
            lock = self._task_locks.get(task_id)
        if rec is not None:
            if lock is not None:
                with lock:
                    return rec.to_dict()
            return rec.to_dict()
        p = self.state_path(task_id)
        if not p.exists():
            return None
        return json.loads(p.read_text(encoding="utf-8"))

    def list_tasks(self, *, limit: int = 20) -> list[dict[str, Any]]:
        with self._guard:
            recs = list(self._records.values())
        recs.sort(key=lambda r: r.updated_at, reverse=True)
        return [r.to_dict() for r in recs[: max(1, limit)]]

    def wait(self, task_id: str, *, timeout: float | None = None) -> dict[str, Any] | None:
        with self._guard:
            fut = self._futures.get(task_id)
            proc = self._procs.get(task_id)
        if fut is not None:
            try:
                fut.result(timeout=timeout)
            except Exception:
                pass
        elif proc is not None:
            try:
                code = proc.wait(timeout=timeout)
                with self._guard:
                    self._procs.pop(task_id, None)
                if code == 0:
                    self._transition(task_id, "completed", fsync=True)
                else:
                    self._transition(task_id, "failed", error=f"worker_exit_{code}", fsync=True)
            except subprocess.TimeoutExpired:
                pass
        return self.get_status(task_id)

    def cancel(self, task_id: str, reason: str = "user_cancelled") -> bool:
        with self._guard:
            token = self._tokens.get(task_id)
            fut = self._futures.get(task_id)
            proc = self._procs.get(task_id)
        if token is None:
            return False
        fired = token.cancel(reason)
        if fut is not None and fut.cancel():
            self._transition(task_id, "cancelled", error=reason, fsync=True)
        if proc is not None:
            try:
                if proc.poll() is None:
                    proc.terminate()
            except OSError:
                pass
            self._transition(task_id, "cancelled", error=reason, fsync=True)
        return fired

    def metrics(self) -> dict[str, Any]:
        with self._guard:
            status_counts: dict[str, int] = {}
            for rec in self._records.values():
                status_counts[rec.status] = status_counts.get(rec.status, 0) + 1
            count = self._dispatch_count
            avg_ms = (self._dispatch_total_ms / count) if count else 0.0
            active_procs = len(self._procs)
        return {
            "mode": "isolated_subprocess" if self._isolated else "in_process",
            "dispatched": count,
            "avg_dispatch_ms": round(avg_ms, 3),
            "active_subprocesses": active_procs,
            "status_counts": status_counts,
        }

    def _reap_loop(self, interval: float) -> None:
        while not self._stop_reaper.wait(interval):
            now = time.time()
            with self._guard:
                items = list(self._records.items())
                procs = list(self._procs.items())
            for tid, rec in items:
                if rec.status in ("queued", "running") and (now - rec.created_at) > self._timeout:
                    self.cancel(tid, reason="timeout")
            for tid, proc in procs:
                code = proc.poll()
                if code is not None:
                    with self._guard:
                        self._procs.pop(tid, None)
                    if code == 0:
                        self._transition(tid, "completed", fsync=True)
                    else:
                        self._transition(tid, "failed", error=f"worker_exit_{code}", fsync=True)

    def shutdown(self, wait: bool = False) -> None:
        with self._guard:
            if self._closed:
                return
            self._closed = True
            tokens = list(self._tokens.values())
            procs = list(self._procs.items())
            self._procs.clear()
        self._stop_reaper.set()
        for tk in tokens:
            tk.cancel("pool_shutdown")
        for _, proc in procs:
            if proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=2.0)
                except Exception:
                    try:
                        proc.kill()
                        proc.wait(timeout=1.0)
                    except Exception:
                        pass
        self._executor.shutdown(wait=wait, cancel_futures=True)
