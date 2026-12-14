"""4+4 双通道错峰并发扇出编排引擎。"""

from __future__ import annotations

import asyncio
import inspect
import time
from typing import Literal

from .concurrency_guard import AccountConcurrencyGuard
from .lease import LeaseConflictDetector
from .models import (
    ConflictPolicy,
    FanoutRequest,
    FanoutResult,
    FanoutWave,
    SubagentError,
    RoutingDecision,
    TaskSpec,
    TaskStatus,
    UnifiedTaskResult,
)
from .router import SubagentRouter


class _ChannelPacer:
    """通道级错峰派发节流器，确保相邻启动间隔不小于 stagger_ms。"""

    def __init__(self, stagger_ms: int) -> None:
        self._stagger_sec = max(0.0, stagger_ms / 1000.0)
        self._lock = asyncio.Lock()
        self._last_start_monotonic: float | None = None

    async def wait_turn(self) -> None:
        async with self._lock:
            now = time.monotonic()
            if self._last_start_monotonic is not None and self._stagger_sec > 0.0:
                elapsed = now - self._last_start_monotonic
                remaining = self._stagger_sec - elapsed
                if remaining > 0.0:
                    await asyncio.sleep(remaining)
                    now = time.monotonic()
            self._last_start_monotonic = now


class FanoutEngine:
    """支持租约冲突门禁、波次拓扑调度与 4+4 错峰并发的扇出引擎。"""

    def __init__(
        self,
        router: SubagentRouter,
        detector: LeaseConflictDetector | None = None,
        concurrency_guard: AccountConcurrencyGuard | None = None,
    ) -> None:
        self.router = router
        self.detector = detector or LeaseConflictDetector()
        self.concurrency_guard = concurrency_guard or AccountConcurrencyGuard(enforce_min_stagger=False)

    def run(self, request: FanoutRequest) -> FanoutResult:
        return asyncio.run(self.run_async(request))

    async def run_async(self, request: FanoutRequest) -> FanoutResult:
        t0 = time.perf_counter_ns()
        if not request.tasks:
            return FanoutResult(ok=True, waves=[], results=[], conflicts=[], wall_time_ms=0.0)

        # 1. 预分类所有任务以确定目标通道分布
        health = self.router.get_health_snapshot()
        decisions: dict[str, RoutingDecision] = {}
        channel_map: dict[str, str] = {}
        for task in request.tasks:
            decision = self.router.classify(task, health=health)
            decisions[task.task_id] = decision
            channel_map[task.task_id] = decision.selected_channel

        # 2. 文件租约冲突检测与波次编排
        waves, conflicts = self.detector.schedule_waves(
            request.tasks,
            request.repo_root,
            policy=request.conflict_policy,
            channel_map=channel_map,
        )
        if conflicts and request.conflict_policy == ConflictPolicy.FAIL_FAST:
            wall_ms = (time.perf_counter_ns() - t0) / 1_000_000.0
            blocked_results = [
                UnifiedTaskResult(
                    task_id=task.task_id,
                    channel=decisions[task.task_id].selected_channel,
                    status=TaskStatus.BLOCKED_CONFLICT,
                    routing=decisions[task.task_id],
                    error_code="ERR_LEASE_CONFLICT",
                    error_message="文件租约冲突，FAIL_FAST 已阻断整批派发",
                )
                for task in request.tasks
            ]
            return FanoutResult(
                ok=False,
                waves=[],
                results=blocked_results,
                conflicts=conflicts,
                wall_time_ms=wall_ms,
                error_code="ERR_LEASE_CONFLICT",
                error_message=f"检测到 {len(conflicts)} 项文件租约冲突",
            )

        # 3. 按账号拓扑与实时风控态计算严格受控的全局与单通道并发上限
        caps = self.concurrency_guard.resolve_caps(
            requested_topology=request.account_topology,
            requested_max_cloud=request.max_cloud_concurrency,
            requested_max_desktop=request.max_desktop_concurrency,
            requested_max_total=request.max_total_concurrency,
            requested_cloud_stagger_ms=request.cloud_stagger_ms,
            requested_desktop_stagger_ms=request.desktop_stagger_ms,
            cloud_account_hash=request.cloud_account_hash,
            desktop_account_hash=request.desktop_account_hash,
            strict_dual_verify=request.strict_dual_verify,
            enforce_min_stagger=request.enforce_min_stagger,
        )

        # 4. 逐波次执行，波次内部同时受全局账号信号量 + Cloud/Desktop 双信号量与错峰节流约束
        results_by_id: dict[str, UnifiedTaskResult] = {}
        abort_remaining = False

        for wave in waves:
            if abort_remaining:
                for pending_task in wave.cloud_tasks + wave.desktop_tasks:
                    results_by_id[pending_task.task_id] = UnifiedTaskResult(
                        task_id=pending_task.task_id,
                        channel=decisions[pending_task.task_id].selected_channel,
                        status=TaskStatus.CANCELLED,
                        routing=decisions[pending_task.task_id],
                        error_code="ERR_FAIL_FAST_ABORTED",
                        error_message="前序波次失败触发 fail_fast_on_error",
                    )
                continue

            wave_caps = self.concurrency_guard.resolve_caps(
                requested_topology=request.account_topology,
                requested_max_cloud=request.max_cloud_concurrency,
                requested_max_desktop=request.max_desktop_concurrency,
                requested_max_total=request.max_total_concurrency,
                requested_cloud_stagger_ms=request.cloud_stagger_ms,
                requested_desktop_stagger_ms=request.desktop_stagger_ms,
                cloud_account_hash=request.cloud_account_hash,
                desktop_account_hash=request.desktop_account_hash,
                strict_dual_verify=request.strict_dual_verify,
                enforce_min_stagger=request.enforce_min_stagger,
            )
            caps = wave_caps

            wave_results = await self._execute_wave(
                wave=wave,
                decisions=decisions,
                max_total=max(1, wave_caps.max_total_in_flight),
                max_cloud=max(1, wave_caps.max_cloud_concurrency),
                max_desktop=max(1, wave_caps.max_desktop_concurrency),
                cloud_stagger_ms=wave_caps.cloud_stagger_ms,
                desktop_stagger_ms=wave_caps.desktop_stagger_ms,
                fail_fast_on_error=request.fail_fast_on_error,
            )
            for res in wave_results:
                results_by_id[res.task_id] = res
            if request.fail_fast_on_error and any(
                r.status != TaskStatus.SUCCEEDED for r in wave_results
            ):
                abort_remaining = True

        ordered_results = [results_by_id[t.task_id] for t in request.tasks]
        all_ok = all(r.status == TaskStatus.SUCCEEDED for r in ordered_results)
        wall_ms = (time.perf_counter_ns() - t0) / 1_000_000.0
        return FanoutResult(
            ok=all_ok,
            waves=waves,
            results=ordered_results,
            conflicts=conflicts,
            wall_time_ms=wall_ms,
            error_code=None if all_ok else "ERR_FANOUT_PARTIAL_FAILURE",
            error_message=None if all_ok else "部分扇出任务执行失败",
            effective_caps=caps,
        )

    async def _execute_wave(
        self,
        *,
        wave: FanoutWave,
        decisions: dict[str, RoutingDecision],
        max_total: int,
        max_cloud: int,
        max_desktop: int,
        cloud_stagger_ms: int,
        desktop_stagger_ms: int,
        fail_fast_on_error: bool,
    ) -> list[UnifiedTaskResult]:
        global_sem = asyncio.Semaphore(max_total)
        cloud_sem = asyncio.Semaphore(max_cloud)
        desktop_sem = asyncio.Semaphore(max_desktop)
        cloud_pacer = _ChannelPacer(cloud_stagger_ms)
        desktop_pacer = _ChannelPacer(desktop_stagger_ms)
        stop_event = asyncio.Event()

        async def _run_one(
            task: TaskSpec,
            channel: Literal["cloud", "desktop"],
            sem: asyncio.Semaphore,
            pacer: _ChannelPacer,
        ) -> UnifiedTaskResult:
            decision = decisions[task.task_id]
            if fail_fast_on_error and stop_event.is_set():
                return UnifiedTaskResult(
                    task_id=task.task_id,
                    channel=channel,
                    status=TaskStatus.CANCELLED,
                    routing=decision,
                    error_code="ERR_FAIL_FAST_ABORTED",
                    error_message="同波次其他任务失败，已取消启动",
                )

            async with global_sem:
                async with sem:
                    if fail_fast_on_error and stop_event.is_set():
                        return UnifiedTaskResult(
                            task_id=task.task_id,
                            channel=channel,
                            status=TaskStatus.CANCELLED,
                            routing=decision,
                            error_code="ERR_FAIL_FAST_ABORTED",
                            error_message="同波次其他任务失败，已取消启动",
                        )
                    await pacer.wait_turn()
                    t_start = time.perf_counter_ns()
                    adapter = (
                        self.router.cloud_adapter
                        if channel == "cloud"
                        else self.router.desktop_adapter
                    )
                    breaker = (
                        self.router.cloud_breaker
                        if channel == "cloud"
                        else self.router.desktop_breaker
                    )
                    if adapter is None:
                        res = UnifiedTaskResult(
                            task_id=task.task_id,
                            channel=channel,
                            status=TaskStatus.FAILED,
                            routing=decision,
                            elapsed_ms=(time.perf_counter_ns() - t_start) / 1_000_000.0,
                            error_code=(
                                "ERR_DESKTOP_UNAVAILABLE"
                                if channel == "desktop"
                                else "ERR_CLOUD_UNAVAILABLE"
                            ),
                            error_message=f"{channel} 适配器未就绪",
                        )
                        if fail_fast_on_error:
                            stop_event.set()
                        return res

                    try:
                        # 在工作线程中执行同步适配器，避免阻塞事件循环中的并发调度
                        if inspect.iscoroutinefunction(adapter.dispatch):
                            res = await adapter.dispatch(task)
                        else:
                            res = await asyncio.to_thread(adapter.dispatch, task)
                        res.routing = decision
                        if res.elapsed_ms <= 0.0:
                            res.elapsed_ms = (time.perf_counter_ns() - t_start) / 1_000_000.0
                        if res.status == TaskStatus.SUCCEEDED:
                            breaker.record_success()
                            self.concurrency_guard.record_success()
                            if channel == "cloud" and res.conversation_id:
                                self.router.cloud_conversation_ids.add(res.conversation_id)
                        else:
                            breaker.record_failure(res.error_message or res.error_code or "task_failed")
                            self.concurrency_guard.record_signal(res.error_code, res.error_message)
                            if fail_fast_on_error:
                                stop_event.set()
                        return res
                    except SubagentError as exc:
                        breaker.record_failure(exc.message)
                        self.concurrency_guard.record_signal(exc.error_code, exc.message)
                        if fail_fast_on_error:
                            stop_event.set()
                        return UnifiedTaskResult(
                            task_id=task.task_id,
                            channel=channel,
                            status=TaskStatus.FAILED,
                            routing=decision,
                            elapsed_ms=(time.perf_counter_ns() - t_start) / 1_000_000.0,
                            error_code=exc.error_code,
                            error_message=exc.message,
                        )
                    except Exception as exc:
                        breaker.record_failure(str(exc))
                        self.concurrency_guard.record_signal("ERR_CHANNEL_EXECUTION", str(exc))
                        if fail_fast_on_error:
                            stop_event.set()
                        return UnifiedTaskResult(
                            task_id=task.task_id,
                            channel=channel,
                            status=TaskStatus.FAILED,
                            routing=decision,
                            elapsed_ms=(time.perf_counter_ns() - t_start) / 1_000_000.0,
                            error_code="ERR_CHANNEL_EXECUTION",
                            error_message=str(exc),
                        )

        coros = [
            _run_one(t, "cloud", cloud_sem, cloud_pacer) for t in wave.cloud_tasks
        ] + [
            _run_one(t, "desktop", desktop_sem, desktop_pacer) for t in wave.desktop_tasks
        ]
        return list(await asyncio.gather(*coros))
