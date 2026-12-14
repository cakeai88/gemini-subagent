"""CloudEngine -> SubagentRouter CloudAdapter 生产桥接适配器。"""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any

from ..router.models import ChannelHealth, HealthLevel, TaskSpec, TaskStatus, UnifiedTaskResult
from .auth_providers import AuthBundle, REQUIRED_COOKIE_KEYS
from .browser_detect import detect_browser_environment
from .engine import CloudConfig, CloudEngine


class CloudChannelAdapter:
    """将 `CloudEngine` 无损适配为 `SubagentRouter` 所需的 `CloudAdapter` 协议。"""

    def __init__(self, engine: CloudEngine | None = None) -> None:
        self.engine = engine or CloudEngine(CloudConfig.from_env())

    def auth_status(self) -> dict[str, Any]:
        status = self.engine.auth_status(verify=False)
        status.setdefault("ttl_sec", 0)
        return status

    def save_cookie_bundle(
        self,
        cookies: dict[str, str],
        *,
        source: str,
        config_dir: Path | None = None,
    ) -> AuthBundle:
        """持久化 Cookie 至 0600 配置文件并刷新 AuthManager 磁盘缓存。"""
        missing = [k for k in REQUIRED_COOKIE_KEYS if not cookies.get(k)]
        if missing:
            raise ValueError(f"缺少必需的 Google 会话 Cookie 字段: {', '.join(missing)}")
        bundle = AuthBundle(cookies=dict(cookies), source=source, fetched_at=time.time())
        cfg_dir = config_dir or Path(
            os.environ.get("GEMINI_SUBAGENT_CONFIG_DIR", str(Path.home() / ".config" / "gemini-subagent"))
        ).expanduser()
        cfg_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(cfg_dir, 0o700)
        except OSError:
            pass
        cookie_file = cfg_dir / "cookie.txt"
        cookie_file.write_text(bundle.cookie_header + "\n", encoding="utf-8")
        try:
            os.chmod(cookie_file, 0o600)
        except OSError:
            pass
        self.engine.auth_manager._write_disk_cache(bundle)
        self.engine.auth_manager._mem_bundle = bundle
        return bundle

    def dispatch(self, task: TaskSpec) -> UnifiedTaskResult:
        t0 = time.perf_counter_ns()
        effort = str(task.metadata.get("effort") or "") or None
        feature_mode = str(task.metadata.get("feature_mode") or "") or None
        wait_sec = float(task.metadata.get("wait_seconds", task.timeout_sec or 300.0))
        rec = self.engine.dispatch(
            task.prompt,
            model=task.model,
            effort=effort,
            feature_mode=feature_mode,
            conversation=task.conversation_id,
            timeout=int(task.timeout_sec or 300),
            wait_seconds=wait_sec,
        )
        elapsed_ms = (time.perf_counter_ns() - t0) / 1_000_000.0
        status_str = str(rec.get("status") or "failed")
        result_obj = rec.get("result") if isinstance(rec.get("result"), dict) else {}
        text = str(rec.get("display_text") or result_obj.get("text") or "")
        conv_id = str(result_obj.get("conversation_id") or task.conversation_id or "") or None

        if status_str == "completed":
            return UnifiedTaskResult(
                task_id=task.task_id,
                channel="cloud",
                status=TaskStatus.SUCCEEDED,
                output_text=text,
                conversation_id=conv_id,
                elapsed_ms=elapsed_ms,
            )
        if status_str in ("queued", "running"):
            return UnifiedTaskResult(
                task_id=task.task_id,
                channel="cloud",
                status=TaskStatus.RUNNING,
                output_text=text,
                conversation_id=conv_id,
                elapsed_ms=elapsed_ms,
            )
        if status_str == "cancelled":
            return UnifiedTaskResult(
                task_id=task.task_id,
                channel="cloud",
                status=TaskStatus.CANCELLED,
                output_text=text,
                conversation_id=conv_id,
                elapsed_ms=elapsed_ms,
                error_code="ERR_TASK_CANCELLED",
                error_message=str(rec.get("error") or "cancelled"),
            )
        return UnifiedTaskResult(
            task_id=task.task_id,
            channel="cloud",
            status=TaskStatus.FAILED,
            output_text=text,
            conversation_id=conv_id,
            elapsed_ms=elapsed_ms,
            error_code="ERR_CLOUD_EXECUTION",
            error_message=str(rec.get("error") or f"cloud_status:{status_str}"),
        )

    def task_start(
        self,
        prompt: str,
        *,
        model: str | None = None,
        files: list[str] | None = None,
        conversation_id: str | None = None,
    ) -> dict[str, Any]:
        del files
        return self.engine.dispatch(
            prompt,
            model=model,
            conversation=conversation_id,
            wait_seconds=0.0,
        )

    def task_status(self, task_id: str) -> dict[str, Any]:
        return self.engine.status(task_id)

    def task_reply(
        self,
        conversation_id: str,
        prompt: str,
        *,
        model: str | None = None,
        files: list[str] | None = None,
    ) -> dict[str, Any]:
        del files
        return self.engine.dispatch(
            prompt,
            model=model,
            conversation=conversation_id,
            wait_seconds=0.0,
        )

    def task_cancel(self, task_id: str) -> dict[str, Any]:
        return self.engine.cancel(task_id)

    def list_conversations(
        self,
        *,
        limit: int = 20,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        return self.engine.conversations_list(limit=limit, page_token=cursor)

    def read_conversation(self, conversation_id: str) -> dict[str, Any]:
        res = self.engine.conversation_read(conversation_id)
        turns = res.get("turns") or []
        res.setdefault("messages", turns)
        return res

    def health_probe(self, *, deep: bool = False) -> ChannelHealth:
        auth = self.auth_status()
        metrics = self.engine.metrics()
        pool_metrics = metrics.get("worker_pool") or {}
        active = int((pool_metrics.get("status_counts") or {}).get("running", 0))
        if auth.get("authenticated"):
            return ChannelHealth(
                channel="cloud",
                status=HealthLevel.HEALTHY,
                active_tasks=active,
                max_concurrency=4,
                p95_latency_ms=float(pool_metrics.get("avg_dispatch_ms") or 1.0),
                reason="Cloud 引擎与会话凭据就绪",
                metrics={"auth_source": auth.get("source", ""), **metrics},
            )
        benv = detect_browser_environment(probe_cdp=deep)
        if benv.needs_chrome_install:
            reason = "未登录且未检测到 Google Chrome / Ego Lite，请安装 Chrome 或使用 `gemini-subagent login --clipboard`"
        else:
            reason = "Cloud 引擎已就绪但尚未登录，请运行 `gemini-subagent login` 同步浏览器会话"
        return ChannelHealth(
            channel="cloud",
            status=HealthLevel.DEGRADED,
            active_tasks=active,
            max_concurrency=4,
            p95_latency_ms=0.0,
            reason=reason,
            metrics={"auth_source": "", "browser_strategy": benv.primary_strategy, **metrics},
        )


def create_cloud_adapter() -> CloudChannelAdapter:
    """`SubagentRouter` 默认懒加载工厂函数。"""
    return CloudChannelAdapter()
