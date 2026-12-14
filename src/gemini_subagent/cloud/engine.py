"""gemini-subagent Cloud 100x 统一外观引擎（CloudConfig + CloudEngine + 上游无损挂载）。

供 `router/` 懒加载调用，整合 4 大核心优化模块：
- `TransportPool`（HTTP/2 持久长连接池 + XSRF 热缓存 + curl 零报错回落）
- `CloudWorkerPool`（进程内 < 1ms 派发 + 原子落盘 + CancelToken + 隔离回退）
- `AuthManager`（多源插件自愈 + 跨进程 flock 防踩踏 + 10s 共享缓存 + 1061 单次透明重试）
- `integrity`（模型保真断言 + 48K/60K 无截断分页 + 中段截断多轮续写拼装）
"""

from __future__ import annotations

import importlib
import os
import sys
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .auth_providers import (
    AuthBundle,
    AuthManager,
    AuthProvider,
    build_default_providers,
    execute_with_auth_retry,
    is_1061_error,
)
from .integrity import (
    DEFAULT_MAX_TEXT_CHARS,
    HARD_MAX_TEXT_CHARS,
    ContinuationAssembler,
    assert_model_fidelity,
    slice_response_text,
)
from .transport_pool import TransportPool
from .worker_pool import CancelToken, CloudWorkerPool, TaskHandler, TaskStateCallback

_UPSTREAM_DIR = Path(__file__).resolve().parent / "upstream"
_UPSTREAM_PATH_LOCK = threading.Lock()


def _env_int(key: str, default: int, lo: int, hi: int) -> int:
    raw = os.environ.get(key)
    if raw is None:
        return default
    try:
        return max(lo, min(hi, int(raw)))
    except ValueError:
        return default


def _env_float(key: str, default: float, lo: float, hi: float) -> float:
    raw = os.environ.get(key)
    if raw is None:
        return default
    try:
        return max(lo, min(hi, float(raw)))
    except ValueError:
        return default


@dataclass(frozen=True, slots=True)
class CloudConfig:
    """全部基于 `Path.home()` 与环境变量派生的云端引擎配置（零硬编码本机隐私路径）。"""

    home_dir: Path
    cache_dir: Path
    state_dir: Path
    transport_mode: str            # "httpx" | "curl"
    isolated_worker: bool          # SUBAGENT_CLOUD_ISOLATED_WORKER=1 时回退 Popen _mcp-worker
    worker_threads: int            # 默认 min(16, max(4, cpu*2))
    task_timeout_sec: float        # 默认 900.0
    xsrf_ttl_sec: float            # 默认 600.0
    auth_cache_ttl_sec: float      # 默认 10.0（跨进程共享防踩踏窗口）
    auth_chain: tuple[str, ...]    # 默认 ("chromium_keychain", "ego_lite_cdp", "generic_cdp", "env_file")
    model_policy: str              # "strict" | "warn" | "off"
    max_text_chars: int            # 默认 48000，硬上限 60000
    max_continuation_rounds: int   # 默认 3

    @classmethod
    def from_env(cls) -> CloudConfig:
        base_home = Path(os.environ.get("SUBAGENT_HOME", str(Path.home() / ".gemini-subagent"))).expanduser()
        cache_dir = Path(
            os.environ.get("SUBAGENT_CLOUD_CACHE_DIR", str(Path.home() / ".cache" / "gemini-subagent"))
        ).expanduser()
        state_dir = Path(os.environ.get("SUBAGENT_CLOUD_STATE_DIR", str(base_home / "tasks"))).expanduser()
        chain_raw = os.environ.get(
            "SUBAGENT_CLOUD_AUTH_CHAIN",
            "chromium_keychain,ego_lite_cdp,generic_cdp,env_file",
        )
        default_threads = min(16, max(4, (os.cpu_count() or 4) * 2))
        return cls(
            home_dir=base_home,
            cache_dir=cache_dir,
            state_dir=state_dir,
            transport_mode=os.environ.get("SUBAGENT_CLOUD_TRANSPORT", "httpx").strip().lower(),
            isolated_worker=os.environ.get("SUBAGENT_CLOUD_ISOLATED_WORKER", "0") == "1",
            worker_threads=_env_int("SUBAGENT_CLOUD_WORKER_THREADS", default_threads, 1, 64),
            task_timeout_sec=_env_float("SUBAGENT_CLOUD_TASK_TIMEOUT_SEC", 900.0, 10.0, 7200.0),
            xsrf_ttl_sec=_env_float("SUBAGENT_CLOUD_XSRF_TTL_SEC", 600.0, 10.0, 3600.0),
            auth_cache_ttl_sec=_env_float("SUBAGENT_CLOUD_AUTH_CACHE_TTL_SEC", 10.0, 1.0, 120.0),
            auth_chain=tuple(s.strip() for s in chain_raw.split(",") if s.strip()),
            model_policy=os.environ.get("SUBAGENT_CLOUD_MODEL_POLICY", "strict").strip().lower(),
            max_text_chars=_env_int("SUBAGENT_CLOUD_MAX_TEXT_CHARS", DEFAULT_MAX_TEXT_CHARS, 1000, HARD_MAX_TEXT_CHARS),
            max_continuation_rounds=_env_int("SUBAGENT_CLOUD_MAX_CONT_ROUNDS", 3, 0, 10),
        )


def load_upstream_module(module_name: str) -> Any:
    """按需懒加载 `src/gemini_subagent/cloud/upstream/` 下的上游模块，保持 100% 原始兼容。"""
    upstream_str = str(_UPSTREAM_DIR)
    with _UPSTREAM_PATH_LOCK:
        if upstream_str not in sys.path:
            sys.path.insert(0, upstream_str)
    return importlib.import_module(module_name)


def patch_upstream(transport_pool: TransportPool | None = None) -> dict[str, bool]:
    """可选一键挂载：将 HTTP/2 池与 XSRF 热缓存无损挂接至上游 `agx_cli`（失败时静默保持原路径）。"""
    status = {"agx_cli_loaded": False, "xsrf_cache_attached": False, "transport_attached": False}
    try:
        ga = load_upstream_module("agx_cli")
        status["agx_cli_loaded"] = True
    except Exception:  # noqa: BLE001
        return status

    pool = transport_pool or TransportPool()
    setattr(ga, "_subagent_transport_pool", pool)
    status["transport_attached"] = True

    if hasattr(ga, "fetch_graphql_xsrf") and not getattr(ga, "_subagent_xsrf_patched", False):
        orig_fetch = ga.fetch_graphql_xsrf

        def _cached_fetch_graphql_xsrf(*args: Any, **kwargs: Any) -> Any:
            try:
                cookie_header = str(args[0] if args else kwargs.get("cookie_str", ""))
                if not cookie_header:
                    return orig_fetch(*args, **kwargs)
                entry = pool.xsrf_cache.get_or_fetch(
                    cookie_header,
                    "https://gemini.google.com",
                    lambda: _wrap_xsrf_result(orig_fetch(*args, **kwargs)),
                )
                return entry.token
            except Exception:  # noqa: BLE001
                return orig_fetch(*args, **kwargs)

        setattr(ga, "_subagent_orig_fetch_graphql_xsrf", orig_fetch)
        setattr(ga, "fetch_graphql_xsrf", _cached_fetch_graphql_xsrf)
        setattr(ga, "_subagent_xsrf_patched", True)
        status["xsrf_cache_attached"] = True
    elif getattr(ga, "_subagent_xsrf_patched", False):
        status["xsrf_cache_attached"] = True

    return status


def _wrap_xsrf_result(raw: Any) -> Any:
    from .transport_pool import XsrfEntry

    if isinstance(raw, XsrfEntry):
        return raw
    return XsrfEntry(token=str(raw or ""))


class CloudEngine:
    """统一云端引擎外观类，暴露给 `router/` 懒加载调用。"""

    def __init__(
        self,
        config: CloudConfig | None = None,
        *,
        transport_pool: TransportPool | None = None,
        worker_pool: CloudWorkerPool | None = None,
        auth_manager: AuthManager | None = None,
        providers: list[AuthProvider] | None = None,
        upstream_enabled: bool = True,
    ) -> None:
        self.config = config or CloudConfig.from_env()
        self.transport_pool = transport_pool or TransportPool(
            mode=self.config.transport_mode,
            xsrf_ttl_sec=self.config.xsrf_ttl_sec,
        )
        self.worker_pool = worker_pool or CloudWorkerPool(
            state_dir=self.config.state_dir,
            max_workers=self.config.worker_threads,
            isolated_worker=self.config.isolated_worker,
            task_timeout_sec=self.config.task_timeout_sec,
        )
        self.auth_manager = auth_manager or AuthManager(
            cache_dir=self.config.cache_dir,
            providers=providers if providers is not None else build_default_providers(self.config.auth_chain),
            cache_ttl_sec=self.config.auth_cache_ttl_sec,
        )
        self.assembler = ContinuationAssembler(max_rounds=self.config.max_continuation_rounds)
        self._upstream_enabled = upstream_enabled
        self._lock = threading.RLock()
        self._task_context: dict[str, dict[str, Any]] = {}

    def _invalidate_xsrf(self, _bundle: AuthBundle) -> None:
        self.transport_pool.xsrf_cache.invalidate()

    def auth_status(self, *, verify: bool = False) -> dict[str, Any]:
        """检查多源认证健康度（可选触发一次同步验证），并兼容上游 agx 状态字段。"""
        base = self.auth_manager.status()
        if verify and not base["authenticated"]:
            try:
                self.auth_manager.refresh()
                base = self.auth_manager.status()
            except Exception as exc:  # noqa: BLE001
                base["verify_error"] = f"{type(exc).__name__}: {exc}"

        if self._upstream_enabled and not base["authenticated"]:
            try:
                mcp = load_upstream_module("mcp_server")
                up_status = mcp._tool_auth_status({"verify": verify})
                base["upstream"] = up_status
                if up_status.get("logged_in"):
                    base["authenticated"] = True
                    base["source"] = base["source"] or "upstream_agx"
            except Exception:  # noqa: BLE001
                pass
        return base

    def _default_upstream_task_handler(
        self,
        payload: dict[str, Any],
        token: CancelToken,
        update_state: TaskStateCallback,
    ) -> dict[str, Any]:
        """默认云端执行处理器：通过 1061 重试机调用上游 `agx_cli.stream_gemini_turn` 并执行模型保真校验。"""
        ga = load_upstream_module("agx_cli")
        isup = load_upstream_module("interactive_support")

        def _invoke(bundle: AuthBundle) -> dict[str, Any]:
            state = ga.load_state() or {}
            cookie_str = bundle.cookie_header or ga.load_cookie()
            conv_id = str(payload.get("conversation_id") or "")
            parent_req_id = str(payload.get("parent_request_id") or "")
            parent_resp_id = str(payload.get("parent_response_id") or "")
            conv_target = str(payload.get("conversation") or "").strip()
            if conv_target and not conv_id:
                resolved = isup.resolve_conversation_target(
                    conv_target, state, cookie_str, load_turns=True, history_limit=4
                )
                conv_id = str(resolved.get("conversation_id") or "")
                parent_req_id = str(resolved.get("parent_request_id") or "")
                parent_resp_id = str(resolved.get("parent_response_id") or "")
            return ga.stream_gemini_turn(
                str(payload["prompt"]),
                state,
                cookie_str,
                model=payload.get("model"),
                effort=payload.get("effort"),
                transport=payload.get("transport"),
                feature_mode=payload.get("feature_mode"),
                conversation_id=conv_id,
                parent_request_id=parent_req_id,
                parent_response_id=parent_resp_id,
                timeout=int(payload.get("timeout") or 600),
                allow_unauth=False,
                persist_conversation=False,
                cancel_event=token.event,
            )

        def _res_is_1061(res: dict[str, Any]) -> bool:
            summary = res.get("summary") or {}
            for err in summary.get("errors") or []:
                if is_1061_error(err):
                    return True
            return is_1061_error(res)

        raw = execute_with_auth_retry(
            self.auth_manager,
            "send_prompt",
            _invoke,
            on_before_retry=self._invalidate_xsrf,
            result_is_1061=_res_is_1061,
        )
        summary = raw.get("summary") or {}
        prompts = list(summary.get("interactive_prompts") or [])
        if any(p.get("kind") == "action_card" for p in prompts):
            update_state("awaiting_confirmation_154", {"interactive_prompts": prompts})
        elif any(p.get("kind") == "questionnaire" for p in prompts):
            update_state("awaiting_questionnaire_151", {"interactive_prompts": prompts})

        actual_model = str(
            summary.get("modelAttributionName") or (raw.get("meta") or {}).get("model_display") or ""
        )
        fidelity = assert_model_fidelity(
            payload.get("model"),
            actual_model,
            policy=self.config.model_policy,
            thinking_depth_requested=payload.get("effort"),
        )
        text = str(summary.get("display_text") if summary.get("display_text") is not None else summary.get("text") or "")
        return {
            "conversation_id": str(summary.get("conversationId") or payload.get("conversation_id") or ""),
            "parent_request_id": str(summary.get("requestId") or ""),
            "parent_response_id": str(summary.get("responseId") or ""),
            "model_actual": actual_model,
            "model_fidelity": {
                "matched": fidelity.matched,
                "downgraded": fidelity.downgraded,
                "policy": fidelity.policy,
            },
            "text": text,
            "interactive_prompts": prompts,
            "ok": bool(raw.get("ok")),
        }

    def dispatch(
        self,
        prompt: str,
        *,
        model: str | None = None,
        effort: str | None = None,
        transport: str | None = None,
        feature_mode: str | None = None,
        conversation: str | None = None,
        timeout: int | None = None,
        wait_seconds: float = 0.0,
        handler: TaskHandler | None = None,
    ) -> dict[str, Any]:
        """异步派发云端任务（进程内 < 1ms 派发），支持自定义 handler 或上游默认执行器。"""
        clean_prompt = str(prompt or "").strip()
        if not clean_prompt:
            raise ValueError("prompt must not be empty")
        task_id = f"cn_{int(time.time())}_{uuid.uuid4().hex[:8]}"
        payload: dict[str, Any] = {
            "prompt": clean_prompt,
            "model": model,
            "effort": effort,
            "transport": transport,
            "feature_mode": feature_mode,
            "conversation": conversation or "",
            "timeout": timeout or int(self.config.task_timeout_sec),
        }
        with self._lock:
            self._task_context[task_id] = dict(payload)

        rec = self.worker_pool.submit(
            payload,
            handler or self._default_upstream_task_handler,
            task_id=task_id,
        )
        if wait_seconds and wait_seconds > 0:
            self.worker_pool.wait(task_id, timeout=float(wait_seconds))
        return self.status(task_id)

    def status(
        self,
        task_id: str | None = None,
        *,
        wait_seconds: float = 0.0,
        max_text_chars: int | None = None,
        offset: int = 0,
    ) -> dict[str, Any]:
        """查询任务状态并按默认 48000 / 上限 60000 字符执行无损分页切片。"""
        if not task_id:
            tasks = self.worker_pool.list_tasks(limit=20)
            return {"count": len(tasks), "tasks": tasks}
        if wait_seconds and wait_seconds > 0:
            self.worker_pool.wait(task_id, timeout=float(wait_seconds))
        rec = self.worker_pool.get_status(task_id)
        if rec is None:
            raise KeyError(f"Unknown task_id: {task_id}")

        view = dict(rec)
        result = view.get("result")
        if isinstance(result, dict) and isinstance(result.get("text"), str):
            limit = max_text_chars if max_text_chars is not None else self.config.max_text_chars
            sliced = slice_response_text(result["text"], max_text_chars=limit, offset=offset)
            view["display_text"] = sliced.text
            view["text_slice"] = {
                "offset": sliced.offset,
                "returned_chars": sliced.returned_chars,
                "total_chars": sliced.total_chars,
                "truncated": sliced.truncated,
                "next_offset": sliced.next_offset,
            }
        return view

    def reply(
        self,
        task_id: str,
        *,
        prompt: str | None = None,
        questionnaire_answers: list[str] | None = None,
        action_choice: str | None = None,
        user_confirmed: bool = False,
        elicitation_index: int | None = None,
        model: str | None = None,
        effort: str | None = None,
        transport: str | None = None,
        feature_mode: str | None = None,
        timeout: int | None = None,
        wait_seconds: float = 0.0,
        handler: TaskHandler | None = None,
    ) -> dict[str, Any]:
        """对已有任务续发回复；严格保留 154 操作确认卡 `user_confirmed=True` 安全门禁。"""
        prev = self.worker_pool.get_status(task_id)
        if prev is None:
            raise KeyError(f"Unknown task_id: {task_id}")
        if prev.get("status") in ("awaiting_confirmation_154", "needs_approval"):
            if not user_confirmed:
                raise PermissionError(
                    "154 action confirmation gate: explicit user_confirmed=True is required before submitting action_choice."
                )
            reply_text = str(action_choice or prompt or "").strip()
        elif questionnaire_answers:
            reply_text = "\n".join(str(x) for x in questionnaire_answers)
        elif elicitation_index is not None:
            reply_text = f"Option {int(elicitation_index)}"
        else:
            reply_text = str(prompt or "").strip()

        if not reply_text:
            raise ValueError("reply requires prompt, questionnaire_answers, action_choice, or elicitation_index")

        with self._lock:
            prev_ctx = dict(self._task_context.get(task_id) or {})
        prev_result = prev.get("result") if isinstance(prev.get("result"), dict) else {}
        new_payload: dict[str, Any] = {
            "prompt": reply_text,
            "model": model or prev_ctx.get("model"),
            "effort": effort or prev_ctx.get("effort"),
            "transport": transport or prev_ctx.get("transport"),
            "feature_mode": feature_mode or prev_ctx.get("feature_mode"),
            "conversation": str(prev_result.get("conversation_id") or prev_ctx.get("conversation") or ""),
            "conversation_id": str(prev_result.get("conversation_id") or ""),
            "parent_request_id": str(prev_result.get("parent_request_id") or ""),
            "parent_response_id": str(prev_result.get("parent_response_id") or ""),
            "timeout": timeout or prev_ctx.get("timeout") or int(self.config.task_timeout_sec),
        }
        new_task_id = f"{task_id}_r{int(time.time())}"
        with self._lock:
            self._task_context[new_task_id] = dict(new_payload)
        self.worker_pool.submit(
            new_payload,
            handler or self._default_upstream_task_handler,
            task_id=new_task_id,
        )
        if wait_seconds and wait_seconds > 0:
            self.worker_pool.wait(new_task_id, timeout=float(wait_seconds))
        return self.status(new_task_id)

    def cancel(self, task_id: str, *, reason: str = "user_cancelled") -> dict[str, Any]:
        """毫秒级取消运行中任务。"""
        cancelled = self.worker_pool.cancel(task_id, reason=reason)
        rec = self.worker_pool.get_status(task_id)
        return {
            "task_id": task_id,
            "cancelled": cancelled,
            "status": rec.get("status") if isinstance(rec, dict) else "unknown",
        }

    def conversations_list(
        self,
        *,
        limit: int = 25,
        include_all: bool = True,
        query: str = "",
        page_token: str | None = None,
        rpc_fn: Callable[[AuthBundle], dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """列出云端历史会话，内置 1061 单次透明重试。"""
        if rpc_fn is not None:
            return execute_with_auth_retry(
                self.auth_manager,
                "conversations_list",
                rpc_fn,
                on_before_retry=self._invalidate_xsrf,
                result_is_1061=is_1061_error,
            )

        ga = load_upstream_module("agx_cli")
        isup = load_upstream_module("interactive_support")

        def _call(bundle: AuthBundle) -> dict[str, Any]:
            state = ga.load_state() or {}
            res = isup.fetch_account_conversations(
                state,
                bundle.cookie_header or ga.load_cookie(),
                limit=max(1, min(int(limit), 50)),
                include_all=include_all,
                page_token=page_token,
            )
            convs = list(res.get("conversations") or [])
            q = query.strip().lower()
            if q:
                convs = [
                    c
                    for c in convs
                    if q in str(c.get("title") or "").lower() or q in str(c.get("id") or "").lower()
                ]
            return {
                "http_status": res.get("http_status", ""),
                "count": len(convs),
                "conversations": convs,
                "next_page_token": res.get("next_page_token") or "",
                "auth_expired": bool(res.get("auth_expired")),
            }

        return execute_with_auth_retry(
            self.auth_manager,
            "conversations_list",
            _call,
            on_before_retry=self._invalidate_xsrf,
            result_is_1061=is_1061_error,
        )

    def conversation_read(
        self,
        conversation: str,
        *,
        limit: int = 8,
        max_chars_per_turn: int | None = None,
        include_thoughts: bool = False,
        rpc_fn: Callable[[AuthBundle], dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """读取云端指定会话，内置 1061 单次透明重试与 48K/60K 无截断默认上限。"""
        target = str(conversation or "").strip()
        if not target:
            raise ValueError("conversation must not be empty")
        if rpc_fn is not None:
            return execute_with_auth_retry(
                self.auth_manager,
                "conversation_read",
                rpc_fn,
                on_before_retry=self._invalidate_xsrf,
                result_is_1061=is_1061_error,
            )

        ga = load_upstream_module("agx_cli")
        isup = load_upstream_module("interactive_support")
        cap = max_chars_per_turn if max_chars_per_turn is not None else self.config.max_text_chars

        def _call(bundle: AuthBundle) -> dict[str, Any]:
            state = ga.load_state() or {}
            resolved = isup.resolve_conversation_target(
                target,
                state,
                bundle.cookie_header or ga.load_cookie(),
                load_turns=True,
                history_limit=max(1, min(int(limit), 20)),
            )
            turns: list[dict[str, Any]] = []
            for idx, turn in enumerate(resolved.get("turns") or [], 1):
                a_txt = str(turn.get("display_text") or "")
                sliced = slice_response_text(a_txt, max_text_chars=cap, offset=0)
                item: dict[str, Any] = {
                    "turn_index": idx,
                    "request_id": turn.get("requestId") or "",
                    "response_id": turn.get("responseId") or "",
                    "user_text": str(turn.get("user_text") or "")[:cap],
                    "assistant_text": sliced.text,
                    "assistant_truncated": sliced.truncated,
                    "assistant_next_offset": sliced.next_offset,
                    "interactive_prompts": list(turn.get("interactive_prompts") or []),
                }
                if include_thoughts:
                    item["thoughts"] = list(turn.get("thoughts") or [])
                turns.append(item)
            return {
                "conversation_id": resolved.get("conversation_id") or target,
                "title": resolved.get("title") or "",
                "turns_count": len(turns),
                "turns": turns,
            }

        return execute_with_auth_retry(
            self.auth_manager,
            "conversation_read",
            _call,
            on_before_retry=self._invalidate_xsrf,
            result_is_1061=is_1061_error,
        )

    def metrics(self) -> dict[str, Any]:
        """汇总传输连接池、进程内工作池与认证防踩踏的实时观测指标。"""
        return {
            "transport": self.transport_pool.get_metrics(),
            "worker_pool": self.worker_pool.metrics(),
            "auth": self.auth_manager.status()["metrics"],
            "config": {
                "transport_mode": self.config.transport_mode,
                "isolated_worker": self.config.isolated_worker,
                "model_policy": self.config.model_policy,
                "max_text_chars": self.config.max_text_chars,
            },
        }

    def close(self) -> None:
        self.worker_pool.shutdown(wait=False)
        self.transport_pool.close_all()
