#!/usr/bin/env python3
"""Gemini Agent Stdio MCP Server 与脱离进程组持久化后台任务引擎。

核心设计：
- 零第三方依赖（仅 Python 3 标准库 + 同目录 agx_cli / interactive_support）。
- 严格遵循 MCP stdio JSON-RPC 2.0 换行分帧协议（stdout 仅输出 JSON-RPC 消息，零杂音）。
- 兼容长驻 MCP 客户端与短生命周期按需 stdio 调用器：
  每个异步任务均写入 0600 持久化账本并使用独立脱离会话（start_new_session=True）子进程执行，
  单次 stdio 进程退出后，后台 Worker 仍可稳定跑完长程 Carbon Deep Think 任务。
- 安全门禁：遇到 154 高危操作确认卡时任务强制进入 `needs_approval`，必须显式传
  `user_confirmed=true` 才允许提交决定，严禁 MCP 层静默代签。
- 本地文件隔离契约：MCP 层严格不解析、不自动内联提示词中的 `@file` 本地路径，
  防止远端网页内容通过间接提示词注入诱导读取本地源码外传。
"""

from __future__ import annotations

import datetime
import json
import os
import re
import signal
import subprocess
import sys
import time
import traceback
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

try:
    import fcntl
except ImportError:
    fcntl = None  # type: ignore[assignment]

import agx_cli as ga
import interactive_support as isup

SERVER_NAME = "agx-mcp"
SERVER_VERSION = "1.0.0"
SUPPORTED_PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")

TASK_ID_RE = re.compile(r"^[a-z0-9_-]{8,64}$")
TASK_TTL_SECONDS = 7 * 86400
MAX_TIMEOUT_SECONDS = 3600
MIN_TIMEOUT_SECONDS = 30
MAX_WAIT_SECONDS = 25.0

_REDACT_KEYS = tuple(ga.GOOGLE_SESSION_COOKIE_KEYS) + ("X-Framework-XSRF-Token", "SNlM0e")
_SENSITIVE_TEXT_RE = re.compile(
    r"(?:" + "|".join(re.escape(k) for k in _REDACT_KEYS) + r")\s*[:=]\s*[^\s;\"',}]+",
    re.I,
)


def _utc_now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _redact_diagnostic(text: str) -> str:
    if not text:
        return ""
    return _SENSITIVE_TEXT_RE.sub("[REDACTED_CREDENTIAL]", text)


def _tasks_dir() -> Path:
    d = ga.BASE_DIR / "mcp_tasks"
    d.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(d, 0o700)
    except OSError:
        pass
    return d


def _validate_task_id(task_id: str) -> str:
    tid = str(task_id or "").strip()
    if not TASK_ID_RE.fullmatch(tid):
        raise ValueError("无效的 task_id（仅允许 8-64 位小写字母、数字、下划线或连字符）。")
    return tid


def _task_json_path(task_id: str) -> Path:
    tid = _validate_task_id(task_id)
    return _tasks_dir() / f"{tid}.json"


def _task_lock_path(task_id: str) -> Path:
    tid = _validate_task_id(task_id)
    return _tasks_dir() / f"{tid}.lock"


def _task_log_path(task_id: str) -> Path:
    tid = _validate_task_id(task_id)
    return _tasks_dir() / f"{tid}.worker.log"


@contextmanager
def _task_flock(task_id: str) -> Iterator[None]:
    lp = _task_lock_path(task_id)
    fd = os.open(str(lp), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        os.chmod(lp, 0o600)
    except OSError:
        pass
    try:
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _read_task_unlocked(task_id: str) -> dict[str, Any] | None:
    p = _task_json_path(task_id)
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:  # noqa: BLE001
        return None


def _write_task_unlocked(task_id: str, data: dict[str, Any]) -> None:
    p = _task_json_path(task_id)
    tmp = p.with_name(f".{p.name}.tmp.{os.getpid()}.{uuid.uuid4().hex[:6]}")
    payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, payload.encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)
    os.chmod(tmp, 0o600)
    os.replace(tmp, p)


def _is_expected_worker_alive(pid: int, task_id: str) -> bool:
    """校验 PID 存活且命令行确实对应当前 task_id 的 _mcp-worker（防止 OS PID 复用误判/误杀）。"""
    if not isinstance(pid, int) or pid <= 1:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return False
    except OSError:
        return False
    try:
        proc = subprocess.run(
            ["ps", "-p", str(pid), "-o", "command="],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
        cmd = (proc.stdout or "").strip()
        return ("_mcp-worker" in cmd) and (task_id in cmd)
    except Exception:  # noqa: BLE001
        return False


def _reconcile_task_unlocked(task_id: str, task: dict[str, Any]) -> dict[str, Any]:
    """检测僵死或已异常退出的 Worker，将悬挂 running 状态收敛为 failed。"""
    if task.get("status") != "running":
        return task
    if task_id in _INPROC_CANCEL_EVENTS and not _INPROC_CANCEL_EVENTS[task_id].is_set():
        return task
    pid = int(task.get("worker_pid") or 0)
    started_ts = float(task.get("round_started_ts") or 0.0)
    # 给刚拉起的子进程短暂宽限期（2 秒），避免 spawn 瞬间误判
    if pid > 1 and _is_expected_worker_alive(pid, task_id):
        return task
    if started_ts > 0 and (time.time() - started_ts) < 2.0:
        return task
    tail = ""
    log_p = _task_log_path(task_id)
    if log_p.is_file():
        try:
            tail = _redact_diagnostic(log_p.read_text(encoding="utf-8", errors="replace")[-500:].strip())
        except OSError:
            pass
    task["status"] = "failed"
    task["worker_pid"] = 0
    task["updated_at"] = _utc_now_iso()
    err_msg = "后台 Worker 进程已非正常退出。" + (f" 诊断日志: {tail}" if tail else "")
    errs = list(task.get("errors") or [])
    if err_msg not in errs:
        errs.append(err_msg)
    task["errors"] = errs
    _write_task_unlocked(task_id, task)
    return task


def _cleanup_expired_tasks() -> None:
    """清理超过 7 天的已结束历史任务账本。"""
    now = time.time()
    try:
        d = _tasks_dir()
    except OSError:
        return
    for p in d.glob("*.json"):
        try:
            st = p.stat()
            if (now - st.st_mtime) < TASK_TTL_SECONDS:
                continue
            tid = p.stem
            if not TASK_ID_RE.fullmatch(tid):
                continue
            with _task_flock(tid):
                data = _read_task_unlocked(tid)
                if data and data.get("status") == "running":
                    if _is_expected_worker_alive(int(data.get("worker_pid") or 0), tid):
                        continue
                for target in (_task_json_path(tid), _task_log_path(tid), _task_lock_path(tid)):
                    try:
                        target.unlink(missing_ok=True)
                    except OSError:
                        pass
        except OSError:
            continue


_INPROC_POOL_LOCK = __import__("threading").Lock()
_INPROC_WORKER_POOL: Any = None
_INPROC_CANCEL_EVENTS: dict[str, Any] = {}


def _get_inprocess_worker_pool() -> Any:
    """按需初始化进程内 CloudWorkerPool；当 SUBAGENT_CLOUD_ISOLATED_WORKER=1 或不可用时返回 None。"""
    global _INPROC_WORKER_POOL
    if os.environ.get("SUBAGENT_CLOUD_ISOLATED_WORKER", "0") == "1":
        return None
    with _INPROC_POOL_LOCK:
        if _INPROC_WORKER_POOL is not None:
            return _INPROC_WORKER_POOL
        try:
            from gemini_subagent.cloud.worker_pool import CloudWorkerPool

            _INPROC_WORKER_POOL = CloudWorkerPool(
                state_dir=_tasks_dir() / ".pool_meta",
                isolated_worker=False,
            )
            return _INPROC_WORKER_POOL
        except Exception:  # noqa: BLE001
            return None


def _spawn_detached_worker(task_id: str, worker_token: str) -> int:
    """默认走进程内 CloudWorkerPool 毫秒级派发；当 SUBAGENT_CLOUD_ISOLATED_WORKER=1 时回退独立子进程。"""
    pool = _get_inprocess_worker_pool()
    if pool is not None:
        def _inproc_handler(_payload: dict[str, Any], token: Any, _cb: Any) -> dict[str, Any]:
            _INPROC_CANCEL_EVENTS[task_id] = token.event
            try:
                code = run_detached_worker(task_id, worker_token, cancel_event=token.event)
                return {"exit_code": code}
            finally:
                _INPROC_CANCEL_EVENTS.pop(task_id, None)

        pool.submit({"task_id": task_id}, _inproc_handler, task_id=f"inproc_{task_id}_{worker_token[:6]}")
        return os.getpid()

    script_path = ga.get_self_entrypoint_path()
    log_p = _task_log_path(task_id)
    log_fd = os.open(str(log_p), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.chmod(log_p, 0o600)
    except OSError:
        pass
    env = dict(os.environ)
    env["AGX_HOME"] = str(ga.BASE_DIR)
    try:
        proc = subprocess.Popen(
            [sys.executable, str(script_path), "_mcp-worker", task_id, worker_token],
            stdin=subprocess.DEVNULL,
            stdout=log_fd,
            stderr=log_fd,
            start_new_session=True,
            close_fds=True,
            env=env,
        )
        return int(proc.pid)
    finally:
        os.close(log_fd)


def _derive_terminal_status(ok: bool, prompts: list[dict[str, Any]], cancelled: bool) -> str:
    if cancelled:
        return "cancelled"
    if not ok:
        return "failed"
    if any(p.get("kind") == "action_card" for p in prompts):
        return "needs_approval"
    if any(p.get("kind") == "questionnaire" for p in prompts):
        return "needs_input"
    return "completed"


def run_detached_worker(task_id: str, worker_token: str, *, cancel_event: Any = None) -> int:
    """独立后台 Worker 入口（兼容进程内线程池与 `agx _mcp-worker <task_id> <token>` 隔离模式）。"""
    tid = _validate_task_id(task_id)
    if cancel_event is None:
        cancel_event = _make_sigterm_cancel_event()

    with _task_flock(tid):
        task = _read_task_unlocked(tid)
        if not task or task.get("worker_token") != worker_token:
            return 0
        req_cfg = dict(task.get("pending_request") or {})
        conv_id = str(task.get("conversation_id") or "")
        parent_req_id = str(task.get("parent_request_id") or "")
        parent_resp_id = str(task.get("parent_response_id") or "")
        task["worker_pid"] = os.getpid()
        task["updated_at"] = _utc_now_iso()
        _write_task_unlocked(tid, task)

    prompt_text = str(req_cfg.get("prompt") or "")
    if not prompt_text:
        with _task_flock(tid):
            t = _read_task_unlocked(tid)
            if t and t.get("worker_token") == worker_token:
                t["status"] = "failed"
                t["errors"] = ["任务提示词为空。"]
                t["worker_pid"] = 0
                t["updated_at"] = _utc_now_iso()
                _write_task_unlocked(tid, t)
        return 1

    last_flush_ts = 0.0
    live_thoughts: list[str] = []
    live_statuses: list[str] = []
    live_text = ""

    def _on_frame(snap: dict[str, Any], _raw: dict[str, Any]) -> None:
        nonlocal last_flush_ts, live_text
        changed = False
        for th in snap.get("thoughts") or []:
            s = str(th).strip()
            if s and s not in live_thoughts:
                live_thoughts.append(s)
                changed = True
        for st in snap.get("status_updates") or []:
            s = str(st).strip()
            if s and s not in live_statuses:
                live_statuses.append(s)
                changed = True
        if snap.get("text"):
            nt = str(snap["text"])
            if len(nt) >= len(live_text):
                live_text = nt
                changed = True
        now = time.monotonic()
        if changed and (now - last_flush_ts >= 1.0):
            last_flush_ts = now
            with _task_flock(tid):
                cur = _read_task_unlocked(tid)
                if cur and cur.get("worker_token") == worker_token and cur.get("status") == "running":
                    cur["live_thoughts"] = live_thoughts[-12:]
                    cur["live_statuses"] = live_statuses[-12:]
                    cur["live_text_preview"] = live_text[-1200:]
                    if snap.get("conversationId"):
                        cur["conversation_id"] = str(snap["conversationId"])
                    cur["updated_at"] = _utc_now_iso()
                    _write_task_unlocked(tid, cur)

    try:
        state, cookie_str = _load_auth_or_auto_refresh(sync_if_missing=True)
        if not state.get("logged_in"):
            raise RuntimeError("当前未登录 Gemini Agent，请先在终端运行 `agx login` 连接本机 Chrome 或导入 Cookie。")

        # 若指定了目标会话/URL/分享链接且尚无父坐标，先解析一次
        raw_conv_target = str(req_cfg.get("conversation_target") or "").strip()
        if raw_conv_target and not conv_id:
            resolved = isup.resolve_conversation_target(raw_conv_target, state, cookie_str, load_turns=True, history_limit=4)
            conv_id = str(resolved["conversation_id"])
            parent_req_id = str(resolved.get("parent_request_id") or "")
            parent_resp_id = str(resolved.get("parent_response_id") or "")
            with _task_flock(tid):
                cur = _read_task_unlocked(tid)
                if cur and cur.get("worker_token") == worker_token:
                    cur["conversation_id"] = conv_id
                    cur["parent_request_id"] = parent_req_id
                    cur["parent_response_id"] = parent_resp_id
                    cur["updated_at"] = _utc_now_iso()
                    _write_task_unlocked(tid, cur)

        result = ga.stream_gemini_turn(
            prompt_text,
            state,
            cookie_str,
            model=req_cfg.get("model") or None,
            effort=req_cfg.get("effort") or None,
            transport=req_cfg.get("transport") or None,
            feature_mode=req_cfg.get("feature_mode") or None,
            conversation_id=conv_id,
            parent_request_id=parent_req_id,
            parent_response_id=parent_resp_id,
            timeout=int(req_cfg.get("timeout") or 600),
            allow_unauth=False,
            persist_conversation=False,
            on_frame=_on_frame,
            cancel_event=cancel_event,
        )
        summary = result.get("summary") or {}
        prompts = list(summary.get("interactive_prompts") or [])
        cancelled = bool(result.get("cancelled") or cancel_event.is_set())
        ok = bool(result.get("ok")) and not cancelled
        final_status = _derive_terminal_status(ok, prompts, cancelled)

        err_list: list[str] = []
        for e in summary.get("errors") or []:
            if isinstance(e, dict):
                cs = ga.format_error_code(e)
                msg = _redact_diagnostic(str(e.get("message") or e))
                hint = ga.error_hint_for_code(cs)
                err_list.append(f"code={cs} {msg}{hint}")
            else:
                err_list.append(_redact_diagnostic(str(e)))
        if result.get("timed_out"):
            err_list.append(f"流式请求达到 {req_cfg.get('timeout', 600)}s 超时限制。")
        if not ok and not cancelled and not err_list:
            err_list.append(_redact_diagnostic(str(result.get("stderr_text") or result.get("raw_preview") or "未知错误")[:300]))

        raw_ans = str(summary.get("text") or "")
        disp_ans = str(summary.get("display_text") if summary.get("display_text") is not None else raw_ans)
        code_blocks = ga.extract_code_blocks(raw_ans)

        with _task_flock(tid):
            cur = _read_task_unlocked(tid)
            if not cur or cur.get("worker_token") != worker_token:
                return 0
            if summary.get("conversationId"):
                cur["conversation_id"] = str(summary["conversationId"])
            if summary.get("requestId"):
                cur["parent_request_id"] = str(summary["requestId"])
            if summary.get("responseId"):
                cur["parent_response_id"] = str(summary["responseId"])
            cur["status"] = final_status
            cur["worker_pid"] = 0
            cur["model_actual"] = str(summary.get("modelAttributionName") or (result.get("meta") or {}).get("model_display") or "")
            cur["elapsed"] = round(float(result.get("elapsed") or 0.0), 2)
            cur["text"] = raw_ans
            cur["display_text"] = disp_ans
            cur["thoughts"] = list(summary.get("thoughts") or live_thoughts)
            cur["status_updates"] = list(summary.get("status_updates") or live_statuses)
            cur["code_blocks"] = code_blocks
            cur["interactive_prompts"] = prompts
            cur["errors"] = err_list
            cur["updated_at"] = _utc_now_iso()
            rounds = list(cur.get("rounds") or [])
            rounds.append({
                "round": len(rounds) + 1,
                "prompt_preview": prompt_text[:200],
                "status": final_status,
                "elapsed": cur["elapsed"],
                "request_id": cur.get("parent_request_id") or "",
                "response_id": cur.get("parent_response_id") or "",
                "completed_at": cur["updated_at"],
            })
            cur["rounds"] = rounds[-20:]
            _write_task_unlocked(tid, cur)
        return 0 if ok else 1
    except Exception as exc:  # noqa: BLE001
        err_detail = _redact_diagnostic(f"{type(exc).__name__}: {exc}")
        with _task_flock(tid):
            cur = _read_task_unlocked(tid)
            if cur and cur.get("worker_token") == worker_token:
                cur["status"] = "cancelled" if cancel_event.is_set() else "failed"
                cur["worker_pid"] = 0
                cur["errors"] = [err_detail]
                cur["updated_at"] = _utc_now_iso()
                _write_task_unlocked(tid, cur)
        traceback.print_exc(file=sys.stderr)
        return 1


def _make_sigterm_cancel_event() -> Any:
    import threading

    ev = threading.Event()

    def _handle(_signum: int, _frame: Any) -> None:
        ev.set()

    signal.signal(signal.SIGTERM, _handle)
    signal.signal(signal.SIGINT, _handle)
    return ev


def _wait_task_briefly(task_id: str, wait_seconds: float) -> dict[str, Any]:
    """在安全上限内短暂等待任务收敛，兼顾短任务单次完成与长任务不超时。"""
    cap = max(0.0, min(float(wait_seconds or 0.0), MAX_WAIT_SECONDS))
    deadline = time.monotonic() + cap
    while True:
        with _task_flock(task_id):
            t = _read_task_unlocked(task_id)
            if t is None:
                raise ValueError(f"未找到任务: {task_id}")
            t = _reconcile_task_unlocked(task_id, t)
        if t.get("status") != "running" or time.monotonic() >= deadline:
            return t
        time.sleep(min(0.4, max(0.05, deadline - time.monotonic())))


def _public_task_view(task: dict[str, Any], *, max_text_chars: int = 48000) -> dict[str, Any]:
    """生成给 MCP 调用方的干净结构化任务视图（无内部令牌、限制超长正文防爆上下文）。"""
    status = str(task.get("status") or "unknown")
    disp = str(task.get("display_text") or task.get("text") or "")
    truncated = False
    if max_text_chars > 0 and len(disp) > max_text_chars:
        disp = disp[:max_text_chars] + f"\n... (共 {len(disp)} 字符，已截断；可用 agx_conversation_read 或调大 max_text_chars 查看)"
        truncated = True
    view: dict[str, Any] = {
        "task_id": task.get("task_id"),
        "status": status,
        "conversation_id": task.get("conversation_id") or "",
        "parent_request_id": task.get("parent_request_id") or "",
        "parent_response_id": task.get("parent_response_id") or "",
        "model": task.get("model_actual") or (task.get("pending_request") or {}).get("model") or "",
        "elapsed": task.get("elapsed", 0.0),
        "round_count": len(task.get("rounds") or []),
        "updated_at": task.get("updated_at") or "",
    }
    if status == "running":
        view["live_thoughts"] = list(task.get("live_thoughts") or [])[-6:]
        view["live_statuses"] = list(task.get("live_statuses") or [])[-6:]
        view["live_text_preview"] = str(task.get("live_text_preview") or "")[-600:]
        view["next_action"] = "任务仍在云端运行，请稍后再次调用 agx_task_status 轮询。"
    else:
        view["display_text"] = disp
        view["text_truncated"] = truncated
        view["thoughts"] = list(task.get("thoughts") or [])[-12:]
        view["status_updates"] = list(task.get("status_updates") or [])[-12:]
        view["code_blocks"] = list(task.get("code_blocks") or [])
        view["interactive_prompts"] = list(task.get("interactive_prompts") or [])
        view["errors"] = list(task.get("errors") or [])
        if status == "needs_approval":
            view["next_action"] = (
                "云端沙盒弹出了 154 操作确认卡片。请先向终端用户完整展示 interactive_prompts 中的警告与命令详情，"
                "获得用户明确指示后再调用 agx_task_reply(task_id=..., action_choice=..., user_confirmed=true)。"
            )
        elif status == "needs_input":
            view["next_action"] = (
                "服务端弹出了 151 选择题问卷。请调用 agx_task_reply(task_id=..., questionnaire_answers=[...]) 提交答案继续。"
            )
    return view


# ---------------------------------------------------------------------------
# MCP 工具实现
# ---------------------------------------------------------------------------

def _tool_auth_status(args: dict[str, Any]) -> dict[str, Any]:
    verify = bool(args.get("verify", False))
    state = ga.load_state()
    cookie_str = ga.load_cookie()
    sync_error = ""
    if cookie_str and (verify or not state.get("synced_at")):
        try:
            state = ga.perform_sync(allow_unauth=False, quiet=True)
        except Exception as exc:  # noqa: BLE001
            sync_error = _redact_diagnostic(str(exc))
    if sync_error or not state.get("logged_in"):
        try:
            import chrome_cookie as _cc

            ok_ref, new_ck, new_st = _cc.try_auto_refresh_from_chrome(state)
            if ok_ref and new_ck:
                cookie_str, state = new_ck, new_st
                sync_error = ""
        except Exception:  # noqa: BLE001
            pass
    cookies = ga.cookie_to_dict(cookie_str)
    health = ga.check_cookie_health(cookies)
    defaults = ga.get_effective_defaults(state)
    models = [
        {
            "display": ga.model_display_name_from_record(m),
            "aliases": ga.model_short_aliases(m),
            "mode_id": m.get("id", ""),
            "category": m.get("mode_category", ""),
        }
        for m in (state.get("available_models") or [])
        if isinstance(m, dict)
    ]
    return {
        "logged_in": bool(state.get("logged_in")),
        "synced_at": state.get("synced_at") or "",
        "account_masked": ga.mask_secret(str(state.get("email") or ""), False),
        "authuser": state.get("authuser", "0"),
        "cookie_keys": health.get("total_keys", 0),
        "cookie_core_ok": bool(health.get("core_ok")),
        "webchannel_signing_ok": bool(health.get("signing_ok")),
        "defaults": defaults,
        "available_models": models,
        "sync_error": sync_error,
        "remediation": "" if state.get("logged_in") else "请在终端运行 `agx login` 导入并同步最新浏览器 Cookie。",
    }


def _load_auth_or_auto_refresh(*, sync_if_missing: bool = False) -> tuple[dict[str, Any], str]:
    """加载会话态与 Cookie；若缓存已标记掉线但绑定了本机 Chrome，后台无感刷新一次。"""
    state = ga.load_state()
    cookie_str = ga.load_cookie()
    sync_failed = False
    if sync_if_missing and cookie_str and not state.get("synced_at"):
        try:
            state = ga.perform_sync(allow_unauth=False, quiet=True)
        except Exception:  # noqa: BLE001
            sync_failed = True
    if sync_failed or not state.get("logged_in"):
        try:
            import chrome_cookie as _cc

            ok_ref, new_ck, new_st = _cc.try_auto_refresh_from_chrome(state)
            if ok_ref and new_ck:
                return new_st, new_ck
        except Exception:  # noqa: BLE001
            pass
    return state, cookie_str


def _tool_conversations_list(args: dict[str, Any]) -> dict[str, Any]:
    state, cookie_str = _load_auth_or_auto_refresh()
    if not state.get("logged_in"):
        raise RuntimeError("当前未登录或 Cookie 已过期，请先在终端运行 `agx login` 连接本机 Chrome。")
    limit = max(1, min(int(args.get("limit", 25) or 25), 50))
    include_all = bool(args.get("include_all", True))
    page_token = str(args.get("page_token") or "").strip() or None
    query = str(args.get("query") or "").strip().lower()

    res = isup.fetch_account_conversations(
        state,
        cookie_str,
        limit=limit,
        include_all=include_all,
        page_token=page_token,
    )
    if res.get("auth_expired") and not res.get("conversations"):
        raise RuntimeError("当前登录 Cookie 已过期失效，请在宿主机终端运行一次 `agx login` 连接本机 Chrome。")
    convs = list(res.get("conversations") or [])
    if query:
        convs = [c for c in convs if query in str(c.get("title") or "").lower() or query in str(c.get("id") or "").lower()]
    return {
        "http_status": res.get("http_status", ""),
        "count": len(convs),
        "conversations": convs,
        "next_page_token": res.get("next_page_token") or "",
        "refreshed_from_chrome": bool(res.get("refreshed_from_chrome")),
    }


def _tool_conversation_read(args: dict[str, Any]) -> dict[str, Any]:
    target = str(args.get("conversation") or "").strip()
    if not target:
        raise ValueError("缺少必填参数 `conversation`（支持 c_xxx、网页 URL 或 share.gemini.google 分享短链）。")
    state, cookie_str = _load_auth_or_auto_refresh()
    if not state.get("logged_in"):
        raise RuntimeError("当前未登录或 Cookie 已过期，请先在终端运行 `agx login` 连接本机 Chrome。")
    limit = max(1, min(int(args.get("limit", 8) or 8), 20))
    max_chars = max(200, min(int(args.get("max_chars_per_turn", 4000) or 4000), 30000))
    include_thoughts = bool(args.get("include_thoughts", False))

    resolved = isup.resolve_conversation_target(target, state, cookie_str, load_turns=True, history_limit=limit)
    out_turns: list[dict[str, Any]] = []
    for idx, t in enumerate(resolved.get("turns") or [], 1):
        u_txt = str(t.get("user_text") or "")
        a_txt = str(t.get("display_text") or "")
        item: dict[str, Any] = {
            "turn_index": idx,
            "request_id": t.get("requestId") or "",
            "response_id": t.get("responseId") or "",
            "user_text": u_txt[:max_chars],
            "assistant_text": a_txt[:max_chars],
            "assistant_truncated": len(a_txt) > max_chars,
            "code_blocks": ga.extract_code_blocks(str(t.get("assistant_text") or "")),
            "interactive_prompts": list(t.get("interactive_prompts") or []),
        }
        if include_thoughts:
            item["thoughts"] = list(t.get("thoughts") or [])
        out_turns.append(item)
    return {
        "conversation_id": resolved["conversation_id"],
        "title": resolved.get("title") or "",
        "source": resolved.get("source") or "",
        "parent_request_id": resolved.get("parent_request_id") or "",
        "parent_response_id": resolved.get("parent_response_id") or "",
        "turns_count": len(out_turns),
        "turns": out_turns,
    }


def _tool_task_start(args: dict[str, Any]) -> dict[str, Any]:
    _cleanup_expired_tasks()
    prompt = str(args.get("prompt") or "").strip()
    if not prompt:
        raise ValueError("缺少必填参数 `prompt`。")

    # 校验模型/effort/通道/子模式参数，早失败不建脏任务
    state, _ = _load_auth_or_auto_refresh()
    if not state.get("logged_in"):
        raise RuntimeError("当前未登录或 Cookie 已过期，请先在终端运行 `agx login` 连接本机 Chrome。")

    model_arg = str(args.get("model") or "").strip() or None
    effort_arg = str(args.get("effort") or "").strip() or None
    transport_arg = str(args.get("transport") or "").strip().lower() or None
    feature_arg = str(args.get("feature_mode") or "").strip().lower() or None
    if model_arg is not None:
        ga.resolve_model_spec(model_arg, "", state)
    if effort_arg is not None:
        ga.resolve_effort_spec(effort_arg)
    if transport_arg is not None and transport_arg not in ("http", "webchannel"):
        raise ValueError("`transport` 仅支持 'http' 或 'webchannel'。")
    if feature_arg is not None and feature_arg not in ga.FEATURE_MODE_MAP:
        raise ValueError(f"`feature_mode` 仅支持: {', '.join(ga.FEATURE_MODE_MAP.keys())}。")

    timeout_s = max(MIN_TIMEOUT_SECONDS, min(int(args.get("timeout", 600) or 600), MAX_TIMEOUT_SECONDS))
    wait_s = max(0.0, min(float(args.get("wait_seconds", 0.0) or 0.0), MAX_WAIT_SECONDS))
    conv_target = str(args.get("conversation") or "").strip()

    task_id = f"gt_{int(time.time())}_{uuid.uuid4().hex[:8]}"
    worker_token = uuid.uuid4().hex
    now_iso = _utc_now_iso()

    task_doc: dict[str, Any] = {
        "task_id": task_id,
        "status": "running",
        "created_at": now_iso,
        "updated_at": now_iso,
        "round_started_ts": time.time(),
        "worker_pid": 0,
        "worker_token": worker_token,
        "conversation_id": conv_target if isup.CONV_ID_RE.match(conv_target) else "",
        "parent_request_id": str(args.get("parent_request_id") or "").strip(),
        "parent_response_id": str(args.get("parent_response_id") or "").strip(),
        "pending_request": {
            "prompt": prompt,
            "conversation_target": conv_target,
            "model": model_arg,
            "effort": effort_arg,
            "transport": transport_arg,
            "feature_mode": feature_arg,
            "timeout": timeout_s,
        },
        "rounds": [],
        "live_thoughts": [],
        "live_statuses": [],
        "live_text_preview": "",
        "errors": [],
    }

    with _task_flock(task_id):
        _write_task_unlocked(task_id, task_doc)
        pid = _spawn_detached_worker(task_id, worker_token)
        task_doc["worker_pid"] = pid
        _write_task_unlocked(task_id, task_doc)

    if wait_s > 0:
        task_doc = _wait_task_briefly(task_id, wait_s)
    return _public_task_view(task_doc)


def _tool_task_status(args: dict[str, Any]) -> dict[str, Any]:
    raw_tid = str(args.get("task_id") or "").strip()
    if not raw_tid:
        # 列出近期所有本地 MCP 任务摘要
        items: list[dict[str, Any]] = []
        for p in sorted(_tasks_dir().glob("*.json"), key=lambda x: x.stat().st_mtime, reverse=True)[:20]:
            tid = p.stem
            if not TASK_ID_RE.fullmatch(tid):
                continue
            with _task_flock(tid):
                t = _read_task_unlocked(tid)
                if t is None:
                    continue
                t = _reconcile_task_unlocked(tid, t)
                items.append({
                    "task_id": tid,
                    "status": t.get("status"),
                    "conversation_id": t.get("conversation_id") or "",
                    "rounds": len(t.get("rounds") or []),
                    "updated_at": t.get("updated_at") or "",
                })
        return {"count": len(items), "tasks": items}

    tid = _validate_task_id(raw_tid)
    wait_s = max(0.0, min(float(args.get("wait_seconds", 0.0) or 0.0), MAX_WAIT_SECONDS))
    max_chars = max(500, min(int(args.get("max_text_chars", 48000) or 48000), 60000))
    task = _wait_task_briefly(tid, wait_s)
    return _public_task_view(task, max_text_chars=max_chars)


def _tool_task_reply(args: dict[str, Any]) -> dict[str, Any]:
    tid = _validate_task_id(str(args.get("task_id") or ""))
    wait_s = max(0.0, min(float(args.get("wait_seconds", 0.0) or 0.0), MAX_WAIT_SECONDS))

    with _task_flock(tid):
        task = _read_task_unlocked(tid)
        if task is None:
            raise ValueError(f"未找到任务: {tid}")
        task = _reconcile_task_unlocked(tid, task)
        cur_status = str(task.get("status") or "")
        if cur_status == "running":
            raise RuntimeError(f"任务 {tid} 仍在运行中，请等待完成或先调用 agx_task_cancel。")

        prompts = list(task.get("interactive_prompts") or [])
        reply_text = ""

        # 分支 1：154 操作确认卡片强制安全门禁
        if cur_status == "needs_approval":
            action_card = next((p for p in prompts if p.get("kind") == "action_card"), None)
            if not bool(args.get("user_confirmed", False)):
                raise PermissionError(
                    "安全门禁拦截：当前任务处于 `needs_approval`（154 操作确认卡片）。"
                    "必须先向终端用户展示风险提示与完整命令详情并取得明确确认，然后携带 `user_confirmed: true` 与 `action_choice` 提交。"
                )
            choice = str(args.get("action_choice") or args.get("prompt") or "").strip()
            if not choice:
                raise ValueError("请提供 `action_choice`（例如卡片中的 '允许' 或 '不允许'）。")
            if action_card:
                valid_vals = {
                    str(o.get("value") or "").strip()
                    for o in (action_card.get("options") or [])
                } | {
                    str(o.get("label") or "").strip()
                    for o in (action_card.get("options") or [])
                }
                if valid_vals and choice not in valid_vals:
                    raise ValueError(f"`action_choice` 必须是卡片提供的按钮之一: {sorted(valid_vals)}")
            reply_text = choice

        # 分支 2：151 多题选择问卷结构化作答
        elif args.get("questionnaire_answers") is not None:
            q_answers = args.get("questionnaire_answers")
            if not isinstance(q_answers, list) or not q_answers:
                raise ValueError("`questionnaire_answers` 必须是非空字符串数组。")
            q_card = next((p for p in prompts if p.get("kind") == "questionnaire"), None)
            if not q_card:
                raise ValueError("当前任务末轮没有待回答的 151 选择题问卷。")
            qs = q_card.get("questions") or []
            if len(q_answers) != len(qs):
                raise ValueError(f"题目数量不匹配：需要 {len(qs)} 个答案，实际收到 {len(q_answers)} 个。")
            reply_text = isup.format_questionnaire_answer(qs, [str(x) for x in q_answers])

        # 分支 3：按编号选中 Elicitations 推荐方向
        elif args.get("elicitation_index") is not None:
            idx = int(args["elicitation_index"])
            el_card = next((p for p in prompts if p.get("kind") == "elicitations"), None)
            if not el_card:
                raise ValueError("当前任务末轮没有推荐追问选项。")
            opts = el_card.get("options") or []
            if not (1 <= idx <= len(opts)):
                raise ValueError(f"`elicitation_index` 超出范围（可选 1-{len(opts)}）。")
            reply_text = str(opts[idx - 1]["value"])

        # 分支 4：常规续聊追问
        else:
            reply_text = str(args.get("prompt") or "").strip()

        if not reply_text:
            raise ValueError("缺少回复内容：请提供 `prompt`、`questionnaire_answers`、`action_choice` 或 `elicitation_index`。")

        prev_req = dict(task.get("pending_request") or {})
        timeout_s = max(
            MIN_TIMEOUT_SECONDS,
            min(int(args.get("timeout") or prev_req.get("timeout") or 600), MAX_TIMEOUT_SECONDS),
        )
        worker_token = uuid.uuid4().hex
        task["status"] = "running"
        task["round_started_ts"] = time.time()
        task["worker_token"] = worker_token
        task["updated_at"] = _utc_now_iso()
        task["live_thoughts"] = []
        task["live_statuses"] = []
        task["live_text_preview"] = ""
        task["errors"] = []
        task["pending_request"] = {
            "prompt": reply_text,
            "conversation_target": str(task.get("conversation_id") or ""),
            "model": str(args.get("model") or prev_req.get("model") or "").strip() or None,
            "effort": str(args.get("effort") or prev_req.get("effort") or "").strip() or None,
            "transport": str(args.get("transport") or prev_req.get("transport") or "").strip() or None,
            "feature_mode": str(args.get("feature_mode") or prev_req.get("feature_mode") or "").strip() or None,
            "timeout": timeout_s,
        }
        _write_task_unlocked(tid, task)
        pid = _spawn_detached_worker(tid, worker_token)
        task["worker_pid"] = pid
        _write_task_unlocked(tid, task)

    if wait_s > 0:
        task = _wait_task_briefly(tid, wait_s)
    return _public_task_view(task)


def _tool_task_cancel(args: dict[str, Any]) -> dict[str, Any]:
    tid = _validate_task_id(str(args.get("task_id") or ""))
    killed = False
    inproc_ev = _INPROC_CANCEL_EVENTS.get(tid)
    if inproc_ev is not None:
        inproc_ev.set()
        killed = True
    with _task_flock(tid):
        task = _read_task_unlocked(tid)
        if task is None:
            raise ValueError(f"未找到任务: {tid}")
        pid = int(task.get("worker_pid") or 0)
        if not killed and pid > 1 and _is_expected_worker_alive(pid, tid):
            try:
                pgid = os.getpgid(pid)
                if pgid == pid and pgid != os.getpgrp():
                    os.killpg(pgid, signal.SIGTERM)
                else:
                    os.kill(pid, signal.SIGTERM)
                killed = True
            except OSError:
                pass
        task["status"] = "cancelled"
        task["worker_pid"] = 0
        task["worker_token"] = uuid.uuid4().hex  # 使旧 Worker 后续写回失效
        task["updated_at"] = _utc_now_iso()
        _write_task_unlocked(tid, task)
    return {"task_id": tid, "status": "cancelled", "signal_sent": killed}


TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "agx_auth_status",
        "description": "只读检查本机 agx（Gemini 网页版 Agent）登录状态、Cookie 健康度、默认配置与账号实时可用模型清单。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "verify": {"type": "boolean", "description": "是否联网重新同步并验证登录态（默认 false）", "default": False},
            },
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
    },
    {
        "name": "agx_conversations_list",
        "description": "只读列出账号在 Gemini 网页版中的历史聊天列表（支持关键字过滤与分页游标）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 25, "description": "每页拉取条数"},
                "include_all": {"type": "boolean", "default": True, "description": "是否包含非 Agent 的全部普通网页会话"},
                "query": {"type": "string", "description": "可选：按标题或会话 ID 子串过滤"},
                "page_token": {"type": "string", "description": "可选：上一页返回的 next_page_token"},
            },
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
    },
    {
        "name": "agx_conversation_read",
        "description": "只读读取指定 Gemini 网页历史对话内容、父坐标、代码块与交互卡片（支持 c_xxx、网页 URL 或 share.gemini.google 分享短链）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "conversation": {"type": "string", "description": "必填：会话 ID（c_xxx）、gemini.google.com 会话链接或 share.gemini.google 分享短链"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 20, "default": 8, "description": "拉取最近轮数"},
                "max_chars_per_turn": {"type": "integer", "minimum": 200, "maximum": 30000, "default": 4000, "description": "每轮正文最大返回字符数"},
                "include_thoughts": {"type": "boolean", "default": False, "description": "是否返回思考过程摘要"},
            },
            "required": ["conversation"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
    },
    {
        "name": "agx_task_start",
        "description": "向 Gemini 网页版 Agent/云端容器异步派发任务或续聊，立即返回 task_id（兼容长程 Carbon Deep Think，不受短超时或 stdio 进程回收影响）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt": {"type": "string", "description": "必填：任务描述或提问内容"},
                "conversation": {"type": "string", "description": "可选：续聊目标（c_xxx、网页 URL 或分享短链）"},
                "model": {"type": "string", "description": "可选：模型代号（carbon / neon / hydrogen / auto），默认沿用 agx 全局配置"},
                "effort": {"type": "string", "description": "可选：思考强度（auto / low / medium / high / max）"},
                "feature_mode": {"type": "string", "enum": ["remy", "janus", "vesper"], "description": "可选：Agent 子模式（remy 标准 / janus 设备操控 / vesper）"},
                "transport": {"type": "string", "enum": ["http", "webchannel"], "description": "可选：传输通道"},
                "timeout": {"type": "integer", "minimum": 30, "maximum": 3600, "default": 600, "description": "后台任务流式空闲超时秒数（默认 600，持续收到思考或正文期间自动续期）"},
                "wait_seconds": {"type": "number", "minimum": 0, "maximum": 25, "default": 0, "description": "可选：启动后短暂等待秒数（0 表示立即异步返回，>0 可让短任务一次拿结果）"},
            },
            "required": ["prompt"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": True},
    },
    {
        "name": "agx_task_status",
        "description": "只读查询异步任务进度与结果（状态：running / needs_input / needs_approval / completed / failed / cancelled）；不传 task_id 则列出近期本地任务。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "可选：任务 ID；省略时列出近期任务摘要"},
                "wait_seconds": {"type": "number", "minimum": 0, "maximum": 25, "default": 0, "description": "可选：长轮询等待秒数（最多 25s）"},
                "max_text_chars": {"type": "integer", "minimum": 500, "maximum": 60000, "default": 48000, "description": "返回正文最大字符数"},
            },
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    },
    {
        "name": "agx_task_reply",
        "description": "对已有任务续发下一轮消息、提交 151 选择题答案或经用户确认后响应 154 操作确认卡（154 确认卡强制要求 user_confirmed=true）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "必填：目标任务 ID"},
                "prompt": {"type": "string", "description": "常规续聊文本"},
                "questionnaire_answers": {"type": "array", "items": {"type": "string"}, "description": "回答 151 多题选择问卷的有序答案数组"},
                "action_choice": {"type": "string", "description": "响应 154 操作确认卡的按钮文本（如 '允许' 或 '不允许'）"},
                "user_confirmed": {"type": "boolean", "default": False, "description": "154 安全确认门禁：仅在已向终端用户展示完整风险并获明确同意后才可设为 true"},
                "elicitation_index": {"type": "integer", "minimum": 1, "description": "按 1-based 编号选中推荐追问选项"},
                "model": {"type": "string", "description": "可选：续聊时热切换模型代号（carbon / neon / hydrogen / auto）"},
                "effort": {"type": "string", "description": "可选：续聊时覆盖思考强度（auto / low / medium / high / max）"},
                "feature_mode": {"type": "string", "enum": ["remy", "janus", "vesper"], "description": "可选：覆盖 Agent 子模式"},
                "transport": {"type": "string", "enum": ["http", "webchannel"], "description": "可选：覆盖传输通道"},
                "timeout": {"type": "integer", "minimum": 30, "maximum": 3600, "description": "可选：覆盖本轮流式空闲超时秒数"},
                "wait_seconds": {"type": "number", "minimum": 0, "maximum": 25, "default": 0, "description": "可选：短暂等待秒数"},
            },
            "required": ["task_id"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": True},
    },
    {
        "name": "agx_task_cancel",
        "description": "终止正在运行的后台任务 Worker，保留已完成的会话上下文坐标。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "必填：要终止的任务 ID"},
            },
            "required": ["task_id"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    },
]

READONLY_TOOL_NAMES: frozenset[str] = frozenset({
    "agx_auth_status",
    "agx_conversations_list",
    "agx_conversation_read",
    "agx_task_status",
})

_TOOL_HANDLERS = {
    "agx_auth_status": _tool_auth_status,
    "agx_conversations_list": _tool_conversations_list,
    "agx_conversation_read": _tool_conversation_read,
    "agx_task_start": _tool_task_start,
    "agx_task_status": _tool_task_status,
    "agx_task_reply": _tool_task_reply,
    "agx_task_cancel": _tool_task_cancel,
}


def _emit_jsonrpc(payload: dict[str, Any]) -> None:
    wire = json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
    sys.stdout.write(wire)
    sys.stdout.flush()


def _handle_jsonrpc_message(msg: dict[str, Any], *, readonly: bool = False) -> dict[str, Any] | None:
    msg_id = msg.get("id")
    method = str(msg.get("method") or "")
    params = msg.get("params") if isinstance(msg.get("params"), dict) else {}

    # 通知消息无 id，不返回响应
    if msg_id is None:
        return None

    if method == "initialize":
        client_ver = str(params.get("protocolVersion") or "").strip()
        chosen_ver = client_ver if client_ver in SUPPORTED_PROTOCOL_VERSIONS else SUPPORTED_PROTOCOL_VERSIONS[0]
        mode_note = "（当前会话受限于 readonly 只读安全策略）" if readonly else ""
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "protocolVersion": chosen_ver,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                "instructions": (
                    f"通过 agx MCP 调用本机已登录的 Gemini 网页版 Agent/云端容器{mode_note}。"
                    "长任务请用 agx_task_start + agx_task_status 异步轮询；"
                    "若状态返回 needs_approval（154 操作确认卡），必须先向用户展示风险与命令原文并取得同意后再调 agx_task_reply(user_confirmed=true)。"
                ),
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {}}

    if method == "tools/list":
        visible_tools = (
            [t for t in TOOL_DEFINITIONS if t["name"] in READONLY_TOOL_NAMES]
            if readonly
            else TOOL_DEFINITIONS
        )
        return {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": visible_tools}}

    if method == "tools/call":
        tool_name = str(params.get("name") or "")
        tool_args = params.get("arguments")
        if tool_args is None:
            tool_args = {}
        if not isinstance(tool_args, dict):
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "isError": True,
                    "content": [{"type": "text", "text": "参数错误: arguments 必须是 JSON 对象。"}],
                },
            }
        if readonly and tool_name not in READONLY_TOOL_NAMES:
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "isError": True,
                    "content": [{
                        "type": "text",
                        "text": f"安全策略拦截: 当前令牌或远程网关处于只读模式 (readonly)，禁止调用写操作工具 `{tool_name}`。",
                    }],
                },
            }
        handler = _TOOL_HANDLERS.get(tool_name)
        if handler is None:
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "error": {"code": -32601, "message": f"未知工具: {tool_name}"},
            }
        try:
            result_obj = handler(tool_args)
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "isError": False,
                    "content": [{"type": "text", "text": json.dumps(result_obj, ensure_ascii=False, indent=2)}],
                    "structuredContent": result_obj,
                },
            }
        except Exception as exc:  # noqa: BLE001
            err_msg = _redact_diagnostic(f"{type(exc).__name__}: {exc}")
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "isError": True,
                    "content": [{"type": "text", "text": err_msg}],
                },
            }

    return {
        "jsonrpc": "2.0",
        "id": msg_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def serve_stdio() -> int:
    """运行标准 stdio JSON-RPC 2.0 MCP Server（严格保持 stdout 纯净）。"""
    for raw_line in sys.stdin:
        line = raw_line.lstrip("\ufeff").strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError as exc:
            _emit_jsonrpc({
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": f"Parse error: {exc}"},
            })
            continue
        if isinstance(msg, list):
            for item in msg:
                if isinstance(item, dict):
                    resp = _handle_jsonrpc_message(item)
                    if resp is not None:
                        _emit_jsonrpc(resp)
        elif isinstance(msg, dict):
            resp = _handle_jsonrpc_message(msg)
            if resp is not None:
                _emit_jsonrpc(resp)
    return 0
