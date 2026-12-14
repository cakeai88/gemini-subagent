"""DesktopEngine -> SubagentRouter DesktopAdapter 生产桥接适配器（非 macOS 优雅降级）。"""

from __future__ import annotations

import shutil
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from ..router.models import (
    ChannelHealth,
    ChannelUnavailableError,
    HealthLevel,
    TaskSpec,
    TaskStatus,
    UnifiedTaskResult,
)
from .engine import DesktopEngine


def detect_gemini_app_path() -> Path | None:
    """检查 macOS 本机是否已安装 Gemini.app。"""
    if sys.platform != "darwin":
        return None
    for candidate in (
        Path("/Applications/Gemini.app"),
        Path.home() / "Applications" / "Gemini.app",
    ):
        if candidate.is_dir():
            return candidate
    return None


class DesktopChannelAdapter:
    """将 `DesktopEngine` 无损适配为 `SubagentRouter` 所需的 `DesktopAdapter` 协议。"""

    def __init__(
        self,
        engine: DesktopEngine | None = None,
        *,
        platform_override: str | None = None,
    ) -> None:
        self._platform_override = platform_override
        self._engine = engine

    @property
    def platform(self) -> str:
        return self._platform_override or sys.platform

    @property
    def engine(self) -> DesktopEngine:
        if self._engine is None:
            self._engine = DesktopEngine(auto_spawn_daemon=(self.platform == "darwin"))
        return self._engine

    def _ensure_macos(self) -> None:
        if self.platform != "darwin":
            raise ChannelUnavailableError(
                "desktop",
                f"ERR_DESKTOP_MACOS_ONLY: Desktop 通道仅支持 macOS + Gemini.app（当前平台: {self.platform}）",
                hint="Windows 与 Linux 宿主请使用 Cloud 通道（`--channel cloud` 或自动路由纯推理/审计任务）。",
            )

    def dispatch(self, task: TaskSpec) -> UnifiedTaskResult:
        self._ensure_macos()
        t0 = time.perf_counter_ns()
        project_dir = Path(task.workdir or ".").expanduser().resolve()
        brief_dir = Path(tempfile.gettempdir()) / "gemini-subagent-briefs"
        brief_dir.mkdir(parents=True, exist_ok=True)
        brief_path = brief_dir / f"{task.task_id}.md"
        brief_path.write_text(task.prompt, encoding="utf-8")

        res = self.engine.dispatch(
            project_dir,
            brief_path,
            model=task.model or "Neon",
            timeout_min=max(1.0, float(task.timeout_sec or 300.0) / 60.0),
        )
        elapsed_ms = (time.perf_counter_ns() - t0) / 1_000_000.0
        if res.get("ok"):
            return UnifiedTaskResult(
                task_id=task.task_id,
                channel="desktop",
                status=TaskStatus.SUCCEEDED,
                output_text=str(res.get("stdout") or ""),
                elapsed_ms=elapsed_ms,
            )
        return UnifiedTaskResult(
            task_id=task.task_id,
            channel="desktop",
            status=TaskStatus.FAILED,
            output_text=str(res.get("stdout") or ""),
            elapsed_ms=elapsed_ms,
            error_code="ERR_DESKTOP_EXECUTION",
            error_message=str(res.get("error") or res.get("stderr") or "desktop_dispatch_failed"),
        )

    def followup(
        self,
        task_id: str,
        prompt: str,
        *,
        session_id: str | None = None,
        wait: bool = True,
    ) -> dict[str, Any]:
        del wait
        self._ensure_macos()
        brief_dir = Path(tempfile.gettempdir()) / "gemini-subagent-briefs"
        brief_dir.mkdir(parents=True, exist_ok=True)
        brief_path = brief_dir / f"followup_{task_id}.md"
        brief_path.write_text(prompt, encoding="utf-8")
        return self.engine.followup(
            Path(".").resolve(),
            brief_path,
            conv_id=session_id or task_id,
        )

    def batch_status(self, task_ids: list[str]) -> dict[str, dict[str, Any]]:
        self._ensure_macos()
        return self.engine.batch_conv_status(task_ids)

    def health_probe(self, *, deep: bool = False) -> ChannelHealth:
        if self.platform != "darwin":
            return ChannelHealth(
                channel="desktop",
                status=HealthLevel.UNAVAILABLE,
                reason=f"ERR_DESKTOP_MACOS_ONLY: 当前平台 ({self.platform}) 仅运行 Cloud-only 模式",
                metrics={"platform": self.platform, "desktop_supported": False},
            )

        app_path = detect_gemini_app_path()
        helper_exists = self.engine.helper_bin.is_file()
        swiftc_available = bool(shutil.which("swiftc"))
        daemon_alive = False
        uds_latency_ms = 0.0

        if deep and helper_exists:
            t0 = time.perf_counter_ns()
            try:
                daemon_alive = bool(self.engine.ax_client.ping())
                uds_latency_ms = (time.perf_counter_ns() - t0) / 1_000_000.0
            except Exception:  # noqa: BLE001
                daemon_alive = False

        metrics: dict[str, Any] = {
            "platform": self.platform,
            "gemini_app_installed": app_path is not None,
            "gemini_app_path": str(app_path) if app_path else "",
            "helper_bin": str(self.engine.helper_bin),
            "helper_exists": helper_exists,
            "swiftc_available": swiftc_available,
            "daemon_alive": daemon_alive,
        }
        if uds_latency_ms > 0.0:
            metrics["uds_latency_ms"] = round(uds_latency_ms, 2)

        if app_path is None:
            return ChannelHealth(
                channel="desktop",
                status=HealthLevel.DEGRADED,
                reason="未检测到 /Applications/Gemini.app（Desktop 通道待安装，Cloud 通道可独立使用）",
                metrics=metrics,
            )
        if not helper_exists:
            hint = (
                "请运行 `bash install.sh` 编译 native/macos/ax_helper.swift"
                if swiftc_available
                else "未检测到 swiftc，请先执行 `xcode-select --install` 再运行 `bash install.sh`"
            )
            return ChannelHealth(
                channel="desktop",
                status=HealthLevel.DEGRADED,
                reason=f"缺少已编译的 gemini-ax-helper（{hint}）",
                metrics=metrics,
            )
        return ChannelHealth(
            channel="desktop",
            status=HealthLevel.HEALTHY,
            reason="Gemini.app 与 gemini-ax-helper 二进制就绪" + ("（UDS Daemon 已在线）" if daemon_alive else ""),
            metrics=metrics,
        )


def create_desktop_adapter() -> DesktopChannelAdapter:
    """`SubagentRouter` 默认懒加载工厂函数。"""
    return DesktopChannelAdapter()
