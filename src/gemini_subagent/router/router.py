"""智能双通道路由分类器、健康态熔断器与懒加载门面。"""

from __future__ import annotations

import asyncio
import importlib
import inspect
import sys
import time
from collections import deque
from typing import Any, Literal

from .models import (
    ChannelHealth,
    ChannelHealthSnapshot,
    ChannelType,
    ChannelUnavailableError,
    CloudAdapter,
    DesktopAdapter,
    HealthLevel,
    LeaseMode,
    SubagentError,
    RoutingDecision,
    TaskSpec,
    TaskStatus,
    UnifiedTaskResult,
)

_LOCAL_ONLY_KEYWORDS = (
    "macos 桌面",
    "桌面应用",
    "本地调试",
    "未提交 diff",
    "未提交更改",
    "applescript",
    "xcode",
    "local debugger",
    "uncommitted diff",
    "macos desktop",
)

_READONLY_AUDIT_KEYWORDS = (
    "审计",
    "架构",
    "蓝图",
    "推演",
    "方案",
    "对比",
    "综述",
    "总结",
    "分析",
    "评估",
    "audit",
    "architecture",
    "blueprint",
    "synthesis",
    "compare",
    "comparison",
    "review",
    "analyze",
    "analysis",
    "summarize",
)


class ChannelCircuitBreaker:
    """单通道滑动窗口熔断器（60 秒窗口内连续 3 次失败触发熔断）。"""

    def __init__(
        self,
        channel: Literal["cloud", "desktop"],
        *,
        window_sec: float = 60.0,
        failure_threshold: int = 3,
    ) -> None:
        self.channel = channel
        self.window_sec = window_sec
        self.failure_threshold = failure_threshold
        self._failure_timestamps: deque[float] = deque()
        self._consecutive_failures: int = 0
        self._forced_status: HealthLevel | None = None
        self._forced_reason: str = ""

    def _prune(self, now: float) -> None:
        cutoff = now - self.window_sec
        while self._failure_timestamps and self._failure_timestamps[0] < cutoff:
            self._failure_timestamps.popleft()
        if not self._failure_timestamps:
            self._consecutive_failures = 0

    def record_success(self) -> None:
        self._failure_timestamps.clear()
        self._consecutive_failures = 0
        if self._forced_status == HealthLevel.DEGRADED:
            self._forced_status = None
            self._forced_reason = ""

    def record_failure(self, reason: str = "") -> None:
        now = time.monotonic()
        self._prune(now)
        self._failure_timestamps.append(now)
        self._consecutive_failures += 1
        if reason:
            self._forced_reason = reason

    def force_state(self, status: HealthLevel | None, reason: str = "") -> None:
        self._forced_status = status
        self._forced_reason = reason

    def evaluate(self) -> tuple[HealthLevel, int, str]:
        now = time.monotonic()
        self._prune(now)
        if self._forced_status is not None:
            return self._forced_status, self._consecutive_failures, self._forced_reason
        if self._consecutive_failures >= self.failure_threshold:
            return (
                HealthLevel.UNAVAILABLE,
                self._consecutive_failures,
                self._forced_reason or f"60s 内连续失败 {self._consecutive_failures} 次触发熔断",
            )
        if self._consecutive_failures > 0:
            return (
                HealthLevel.DEGRADED,
                self._consecutive_failures,
                self._forced_reason or f"近期失败 {self._consecutive_failures} 次",
            )
        return HealthLevel.HEALTHY, 0, ""


class RouteClassifier:
    """双通道确定性规则引擎 + 启发式负载均衡 + 健康态安全降级。"""

    def decide(
        self,
        task: TaskSpec,
        health: ChannelHealthSnapshot | None = None,
    ) -> RoutingDecision:
        snapshot = health or ChannelHealthSnapshot()
        preferred, rule_id, confidence, reasons, non_degradable = self._select_primary(
            task, snapshot
        )
        return self._apply_health_and_fallback(
            preferred=preferred,
            rule_id=rule_id,
            confidence=confidence,
            reasons=reasons,
            non_degradable=non_degradable,
            health=snapshot,
        )

    def _select_primary(
        self,
        task: TaskSpec,
        health: ChannelHealthSnapshot,
    ) -> tuple[Literal["cloud", "desktop"], str, float, list[str], bool]:
        # P0: 显式指定通道
        if task.channel == ChannelType.CLOUD:
            return "cloud", "R0_EXPLICIT_CHANNEL", 1.0, ["调用方显式指定 cloud 通道"], True
        if task.channel == ChannelType.DESKTOP:
            return "desktop", "R0_EXPLICIT_CHANNEL", 1.0, ["调用方显式指定 desktop 通道"], True

        # P1: 本地文件写入、目录独占或本地 Shell 执行
        has_write_lease = any(
            lease.mode in (LeaseMode.WRITE_EXCLUSIVE, LeaseMode.DIR_EXCLUSIVE)
            for lease in task.leases
        )
        if task.requires_local_fs or task.requires_shell_exec or has_write_lease:
            reasons: list[str] = []
            if task.requires_local_fs:
                reasons.append("任务声明需要本地文件系统访问")
            if task.requires_shell_exec:
                reasons.append("任务声明需要本地 Shell 执行")
            if has_write_lease:
                reasons.append("任务持有写租约或目录独占租约")
            return "desktop", "R1_LOCAL_WRITE_OR_EXEC", 1.0, reasons, True

        # P2: 仅本机桌面具备的 OS 能力或未提交 Diff 上下文
        prompt_lower = task.prompt.lower()
        meta_local_only = bool(
            task.metadata.get("requires_macos_app")
            or task.metadata.get("requires_local_debugger")
            or task.metadata.get("requires_uncommitted_diff")
        )
        matched_local_kw = [kw for kw in _LOCAL_ONLY_KEYWORDS if kw in prompt_lower]
        if meta_local_only or matched_local_kw:
            reasons = ["任务依赖仅本机桌面具备的 OS 能力或本地未提交上下文"]
            if matched_local_kw:
                reasons.append(f"命中本地能力关键词: {', '.join(matched_local_kw)}")
            return "desktop", "R2_LOCAL_ONLY_OS_CAP", 0.95, reasons, True

        # P3: 联网检索或已有云端会话续写
        is_cloud_conv = bool(
            task.conversation_id
            and (
                task.conversation_id.startswith("c_")
                or task.conversation_id in health.cloud_conversation_ids
            )
        )
        if task.requires_web_search or is_cloud_conv:
            reasons = []
            if task.requires_web_search:
                reasons.append("任务需要联网检索")
            if is_cloud_conv:
                reasons.append(f"命中云端会话粘性: {task.conversation_id}")
            return "cloud", "R3_WEB_OR_CLOUD_CONV", 0.98, reasons, True

        # P4: 纯只读审计、架构推演与多文档综合
        task_kind = str(task.metadata.get("task_kind", "")).lower()
        is_audit_meta = task_kind in ("audit", "synthesis", "review", "research", "blueprint")
        matched_audit_kw = [kw for kw in _READONLY_AUDIT_KEYWORDS if kw in prompt_lower]
        if is_audit_meta or matched_audit_kw:
            reasons = ["无写租约且无 Shell 需求，优先路由至 Cloud 释放桌面槽位"]
            if matched_audit_kw:
                reasons.append(f"命中只读分析关键词: {', '.join(matched_audit_kw[:3])}")
            return "cloud", "R4_READONLY_AUDIT_SYNTHESIS", 0.85, reasons, False

        # P5: 中性任务负载动态均衡
        cloud_score = self._load_score(health.cloud)
        desktop_score = self._load_score(health.desktop)
        if desktop_score < cloud_score:
            return (
                "desktop",
                "R5_QUEUE_LOAD_BALANCE",
                0.7,
                [f"动态负载均衡选中 desktop (desktop={desktop_score:.3f} < cloud={cloud_score:.3f})"],
                False,
            )
        return (
            "cloud",
            "R5_QUEUE_LOAD_BALANCE",
            0.7,
            [f"动态负载均衡选中 cloud (cloud={cloud_score:.3f} <= desktop={desktop_score:.3f})"],
            False,
        )

    @staticmethod
    def _load_score(ch: ChannelHealth) -> float:
        p95_norm = min(1.0, max(0.0, ch.p95_latency_ms / 5000.0))
        return ch.active_ratio * 0.6 + p95_norm * 0.4

    @staticmethod
    def _apply_health_and_fallback(
        *,
        preferred: Literal["cloud", "desktop"],
        rule_id: str,
        confidence: float,
        reasons: list[str],
        non_degradable: bool,
        health: ChannelHealthSnapshot,
    ) -> RoutingDecision:
        primary_health = health.cloud if preferred == "cloud" else health.desktop
        alt_channel: Literal["cloud", "desktop"] = "desktop" if preferred == "cloud" else "cloud"
        alt_health = health.desktop if preferred == "cloud" else health.cloud

        if primary_health.status != HealthLevel.UNAVAILABLE:
            return RoutingDecision(
                selected_channel=preferred,
                rule_id=rule_id,
                confidence=confidence,
                reasons=tuple(reasons),
                fallback_applied=False,
                fallback_from=None,
            )

        if non_degradable:
            explicit_code = (
                "ERR_DESKTOP_MACOS_ONLY"
                if preferred == "desktop" and primary_health.reason == "unsupported_os"
                else None
            )
            raise ChannelUnavailableError(
                preferred,
                primary_health.reason or f"规则 {rule_id} 禁止越界降级",
                hint=(
                    "Desktop 通道仅支持 macOS Gemini.app；在 Windows/Linux 请使用 Cloud 通道或本机直接编辑。"
                    if explicit_code == "ERR_DESKTOP_MACOS_ONLY"
                    else "请运行 `gemini-subagent doctor --deep` 修复目标通道后再试。"
                ),
                error_code=explicit_code,
            )

        if alt_health.status != HealthLevel.UNAVAILABLE:
            fallback_reasons = list(reasons) + [
                f"首选通道 {preferred} 不可用({primary_health.reason or '熔断'})，已安全降级至 {alt_channel}"
            ]
            return RoutingDecision(
                selected_channel=alt_channel,
                rule_id=rule_id,
                confidence=max(0.5, confidence - 0.15),
                reasons=tuple(fallback_reasons),
                fallback_applied=True,
                fallback_from=preferred,
            )

        raise ChannelUnavailableError(
            preferred,
            f"首选通道 {preferred} 与备选通道 {alt_channel} 均不可用",
            hint="请运行 `gemini-subagent doctor --deep` 检查双通道连接与凭据状态。",
        )


def _lazy_load_adapter(module_name: str, factory_names: tuple[str, ...]) -> Any | None:
    """懒加载尚未落盘或按需安装的具体通道模块，缺失时优雅返回 None。"""
    try:
        mod = importlib.import_module(module_name)
    except Exception:
        return None
    for name in factory_names:
        factory = getattr(mod, name, None)
        if callable(factory):
            try:
                return factory()
            except Exception:
                return None
    return None


class SubagentRouter:
    """gemini-subagent 双通道统一路由与派发门面。"""

    def __init__(
        self,
        *,
        cloud_adapter: CloudAdapter | None = None,
        desktop_adapter: DesktopAdapter | None = None,
        classifier: RouteClassifier | None = None,
        platform_override: str | None = None,
        lazy_load: bool = True,
    ) -> None:
        self._cloud_adapter = cloud_adapter
        self._desktop_adapter = desktop_adapter
        self._lazy_load = lazy_load
        self._cloud_lazy_checked = cloud_adapter is not None
        self._desktop_lazy_checked = desktop_adapter is not None
        self.classifier = classifier or RouteClassifier()
        self.cloud_breaker = ChannelCircuitBreaker("cloud")
        self.desktop_breaker = ChannelCircuitBreaker("desktop")
        self._platform_override = platform_override
        self.cloud_conversation_ids: set[str] = set()

    @property
    def platform(self) -> str:
        return self._platform_override or sys.platform

    @property
    def cloud_adapter(self) -> CloudAdapter | None:
        if self._cloud_adapter is None and self._lazy_load and not self._cloud_lazy_checked:
            self._cloud_lazy_checked = True
            self._cloud_adapter = _lazy_load_adapter(
                "gemini_subagent.cloud",
                ("create_cloud_adapter", "CloudChannelAdapter", "get_default_adapter"),
            )
        return self._cloud_adapter

    @property
    def desktop_adapter(self) -> DesktopAdapter | None:
        if self._desktop_adapter is None and self._lazy_load and not self._desktop_lazy_checked:
            self._desktop_lazy_checked = True
            self._desktop_adapter = _lazy_load_adapter(
                "gemini_subagent.desktop",
                ("create_desktop_adapter", "DesktopChannelAdapter", "get_default_adapter"),
            )
        return self._desktop_adapter

    def get_health_snapshot(self, *, deep: bool = False) -> ChannelHealthSnapshot:
        cloud_h = self._probe_cloud_health(deep=deep)
        desktop_h = self._probe_desktop_health(deep=deep)
        return ChannelHealthSnapshot(
            cloud=cloud_h,
            desktop=desktop_h,
            cloud_conversation_ids=set(self.cloud_conversation_ids),
        )

    def _probe_cloud_health(self, *, deep: bool) -> ChannelHealth:
        breaker_level, failures, breaker_reason = self.cloud_breaker.evaluate()
        adapter = self.cloud_adapter
        if adapter is None:
            return ChannelHealth(
                channel="cloud",
                status=HealthLevel.UNAVAILABLE,
                consecutive_failures=failures,
                reason=breaker_reason or "cloud 适配器未配置",
            )
        try:
            probed = adapter.health_probe(deep=deep)
        except Exception as exc:
            return ChannelHealth(
                channel="cloud",
                status=HealthLevel.UNAVAILABLE,
                consecutive_failures=failures + 1,
                reason=f"cloud 健康探针异常: {exc}",
            )
        status = probed.status
        reason = probed.reason
        if breaker_level == HealthLevel.UNAVAILABLE:
            status = HealthLevel.UNAVAILABLE
            reason = breaker_reason or reason
        elif breaker_level == HealthLevel.DEGRADED and status == HealthLevel.HEALTHY:
            status = HealthLevel.DEGRADED
            reason = breaker_reason or reason
        return ChannelHealth(
            channel="cloud",
            status=status,
            active_tasks=probed.active_tasks,
            max_concurrency=probed.max_concurrency,
            p95_latency_ms=probed.p95_latency_ms,
            consecutive_failures=max(probed.consecutive_failures, failures),
            reason=reason,
            metrics=dict(probed.metrics),
        )

    def _probe_desktop_health(self, *, deep: bool) -> ChannelHealth:
        if self.platform != "darwin":
            return ChannelHealth(
                channel="desktop",
                status=HealthLevel.UNAVAILABLE,
                reason="unsupported_os",
                metrics={"platform": self.platform},
            )
        breaker_level, failures, breaker_reason = self.desktop_breaker.evaluate()
        adapter = self.desktop_adapter
        if adapter is None:
            return ChannelHealth(
                channel="desktop",
                status=HealthLevel.UNAVAILABLE,
                consecutive_failures=failures,
                reason=breaker_reason or "desktop 适配器未配置",
            )
        try:
            probed = adapter.health_probe(deep=deep)
        except Exception as exc:
            return ChannelHealth(
                channel="desktop",
                status=HealthLevel.UNAVAILABLE,
                consecutive_failures=failures + 1,
                reason=f"desktop 健康探针异常: {exc}",
            )
        status = probed.status
        reason = probed.reason
        uds_ms = probed.metrics.get("uds_latency_ms")
        if isinstance(uds_ms, (int, float)) and uds_ms > 500.0 and status == HealthLevel.HEALTHY:
            status = HealthLevel.DEGRADED
            reason = f"Desktop UDS 探测超时 ({uds_ms:.1f}ms > 500ms)"
        if breaker_level == HealthLevel.UNAVAILABLE:
            status = HealthLevel.UNAVAILABLE
            reason = breaker_reason or reason
        elif breaker_level == HealthLevel.DEGRADED and status == HealthLevel.HEALTHY:
            status = HealthLevel.DEGRADED
            reason = breaker_reason or reason
        return ChannelHealth(
            channel="desktop",
            status=status,
            active_tasks=probed.active_tasks,
            max_concurrency=probed.max_concurrency,
            p95_latency_ms=probed.p95_latency_ms,
            consecutive_failures=max(probed.consecutive_failures, failures),
            reason=reason,
            metrics=dict(probed.metrics),
        )

    def classify(
        self,
        task: TaskSpec,
        health: ChannelHealthSnapshot | None = None,
    ) -> RoutingDecision:
        snapshot = health or self.get_health_snapshot()
        return self.classifier.decide(task, snapshot)

    def dispatch(
        self,
        task: TaskSpec,
        *,
        health: ChannelHealthSnapshot | None = None,
    ) -> UnifiedTaskResult:
        t0 = time.perf_counter_ns()
        decision = self.classify(task, health=health)
        target = decision.selected_channel
        adapter = self.cloud_adapter if target == "cloud" else self.desktop_adapter
        breaker = self.cloud_breaker if target == "cloud" else self.desktop_breaker
        if adapter is None:
            raise ChannelUnavailableError(target, f"{target} 适配器未就绪")

        try:
            result = adapter.dispatch(task)
            if inspect.isawaitable(result):
                raise RuntimeError("同步 dispatch 收到协程，请调用 dispatch_async")
            result.routing = decision
            if result.elapsed_ms <= 0.0:
                result.elapsed_ms = (time.perf_counter_ns() - t0) / 1_000_000.0
            if result.status == TaskStatus.SUCCEEDED:
                breaker.record_success()
                if target == "cloud" and result.conversation_id:
                    self.cloud_conversation_ids.add(result.conversation_id)
            else:
                breaker.record_failure(result.error_message or result.error_code or "task_failed")
            return result
        except SubagentError:
            breaker.record_failure("subagent_error")
            raise
        except Exception as exc:
            breaker.record_failure(str(exc))
            elapsed_ms = (time.perf_counter_ns() - t0) / 1_000_000.0
            return UnifiedTaskResult(
                task_id=task.task_id,
                channel=target,
                status=TaskStatus.FAILED,
                routing=decision,
                elapsed_ms=elapsed_ms,
                error_code="ERR_CHANNEL_EXECUTION",
                error_message=str(exc),
            )

    async def dispatch_async(
        self,
        task: TaskSpec,
        *,
        health: ChannelHealthSnapshot | None = None,
    ) -> UnifiedTaskResult:
        t0 = time.perf_counter_ns()
        decision = self.classify(task, health=health)
        target = decision.selected_channel
        adapter = self.cloud_adapter if target == "cloud" else self.desktop_adapter
        breaker = self.cloud_breaker if target == "cloud" else self.desktop_breaker
        if adapter is None:
            raise ChannelUnavailableError(target, f"{target} 适配器未就绪")

        try:
            maybe_coro = adapter.dispatch(task)
            if inspect.isawaitable(maybe_coro):
                result = await maybe_coro
            else:
                result = await asyncio.to_thread(lambda r=maybe_coro: r)
            result.routing = decision
            if result.elapsed_ms <= 0.0:
                result.elapsed_ms = (time.perf_counter_ns() - t0) / 1_000_000.0
            if result.status == TaskStatus.SUCCEEDED:
                breaker.record_success()
                if target == "cloud" and result.conversation_id:
                    self.cloud_conversation_ids.add(result.conversation_id)
            else:
                breaker.record_failure(result.error_message or result.error_code or "task_failed")
            return result
        except SubagentError:
            breaker.record_failure("subagent_error")
            raise
        except Exception as exc:
            breaker.record_failure(str(exc))
            elapsed_ms = (time.perf_counter_ns() - t0) / 1_000_000.0
            return UnifiedTaskResult(
                task_id=task.task_id,
                channel=target,
                status=TaskStatus.FAILED,
                routing=decision,
                elapsed_ms=elapsed_ms,
                error_code="ERR_CHANNEL_EXECUTION",
                error_message=str(exc),
            )
