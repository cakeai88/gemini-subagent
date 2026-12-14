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
from . import runner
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

    def resolve_mount_info(self, target_dir: Path | str) -> dict[str, Any]:
        """只读查询目标目录在 Gemini.app 当前激活账号下的连接与多账号挂载状态。"""
        target_str = str(Path(target_dir).expanduser().resolve(strict=False))
        if self.platform != "darwin":
            return {
                "ok": False,
                "code": 1,
                "error_code": "ERR_DESKTOP_MACOS_ONLY",
                "error": f"ERR_DESKTOP_MACOS_ONLY: Desktop 通道仅支持 macOS + Gemini.app（当前平台: {self.platform}）",
                "target_dir": target_str,
                "folder_mode": "unconnected",
                "mount_dir": "",
                "active_user_alias": "",
                "other_accounts_with_dir": [],
                "network_mounted_folders": [],
            }
        if not self.engine.helper_bin.is_file():
            return {
                "ok": False,
                "code": 15,
                "error_code": "ERR_HELPER_MISSING",
                "error": f"缺少已编译的 gemini-ax-helper: {self.engine.helper_bin}",
                "target_dir": target_str,
                "folder_mode": "unconnected",
                "mount_dir": "",
                "active_user_alias": "",
                "other_accounts_with_dir": [],
                "network_mounted_folders": [],
            }
        data = self.engine._run_helper_cli(["resolve-mount", "--dir", target_str], timeout_sec=10.0)
        if not isinstance(data, dict):
            data = {"ok": False, "error": "invalid_resolve_mount_response"}
        net_folders = data.get("network_mounted_folders")
        if net_folders is None:
            net_folders = data.get("nas_connected_folders")
        data["network_mounted_folders"] = list(net_folders) if isinstance(net_folders, list) else []
        other_accts = data.get("other_accounts_with_dir")
        data["other_accounts_with_dir"] = list(other_accts) if isinstance(other_accts, list) else []
        data["active_user_alias"] = str(data.get("active_user_alias") or "").strip()
        data.setdefault("folder_mode", "unconnected")
        data.setdefault("mount_dir", "")
        data.setdefault("target_dir", target_str)
        return data

    def build_mount_plan(self, target_dir: Path | str) -> dict[str, Any]:
        """组合只读挂载解析与 AI 自适应根目录推荐，输出结构化 adaptive_plan。"""
        raw_target = str(target_dir)
        target_path = Path(raw_target).expanduser().resolve(strict=False)
        target_str = str(target_path)

        if self.platform != "darwin":
            mount_info = self.resolve_mount_info(target_path)
            return {
                "ok": False,
                "error_code": "ERR_DESKTOP_MACOS_ONLY",
                "error": mount_info.get("error", ""),
                "target_dir": target_str,
                "mount_info": mount_info,
                "adaptive_plan": {
                    "status": "unsupported_os",
                    "suggested_root": "",
                    "scope": "unsupported_os",
                    "other_accounts_with_dir": [],
                    "network_mounted_folders": [],
                    "recommended_command": "",
                    "reason": str(mount_info.get("error") or ""),
                },
            }

        forbidden, forbidden_reason = runner.is_forbidden_mount_path(raw_target)
        if forbidden:
            return {
                "ok": False,
                "error_code": "ERR_FORBIDDEN_MOUNT_PATH",
                "error": forbidden_reason,
                "target_dir": raw_target,
                "adaptive_plan": {
                    "status": "forbidden",
                    "suggested_root": "",
                    "scope": "forbidden",
                    "other_accounts_with_dir": [],
                    "network_mounted_folders": [],
                    "recommended_command": "",
                    "reason": forbidden_reason,
                },
            }

        mount_info = self.resolve_mount_info(target_path)
        suggestion = runner.suggest_bind_root(target_path)
        folder_mode = str(mount_info.get("folder_mode") or "unconnected")
        active_user_alias = str(mount_info.get("active_user_alias") or "").strip()
        mount_dir = str(mount_info.get("mount_dir") or "").strip()
        other_accounts = list(mount_info.get("other_accounts_with_dir") or [])
        net_folders = list(mount_info.get("network_mounted_folders") or [])
        is_net, _ = runner.is_network_mount_path(raw_target)
        if is_net and target_str not in net_folders:
            net_folders.append(target_str)

        if mount_info.get("ok") and folder_mode in ("exact", "parent"):
            status = "ready"
            suggested_root = mount_dir or str(suggestion["suggested_root"])
            recommended_command = ""
            reason = f"目录已在当前账号 ({active_user_alias or 'default'}) 下就绪（{folder_mode}: {suggested_root}）。"
        elif other_accounts:
            status = "switch_account_or_bind"
            suggested_root = str(suggestion["suggested_root"])
            recommended_command = f"gemini-subagent bind-folder --dir {target_str}"
            other_aliases = runner._format_other_account_aliases(other_accounts)
            acct_desc = active_user_alias or "当前激活账号"
            reason = (
                f"当前激活账号 {acct_desc} 尚未连接该目录，账号 {', '.join(other_aliases)} 已绑定；"
                f"可切回 {', '.join(other_aliases)}，或为当前账号一次性绑定 {suggested_root}。"
            )
        else:
            status = "bind_required"
            suggested_root = str(suggestion["suggested_root"])
            recommended_command = f"gemini-subagent bind-folder --dir {target_str}"
            reason = str(suggestion.get("reason") or "")

        return {
            "ok": status == "ready",
            "target_dir": target_str,
            "active_user_alias": active_user_alias,
            "mount_info": mount_info,
            "suggestion": suggestion,
            "adaptive_plan": {
                "status": status,
                "folder_mode": folder_mode,
                "mount_dir": mount_dir,
                "active_user_alias": active_user_alias,
                "suggested_root": suggested_root,
                "scope": str(suggestion["scope"]),
                "alternatives": list(suggestion.get("alternatives") or []),
                "other_accounts_with_dir": other_accounts,
                "network_mounted_folders": net_folders,
                "recommended_command": recommended_command,
                "reason": reason,
            },
        }

    def cleanup_conversations(
        self,
        *,
        target_date: str | None = None,
        all_tracked: bool = False,
        project_dir: str | None = None,
        keep_slots: int = 4,
        dry_run: bool = False,
        authuser: str | None = None,
        ax_only: bool = False,
    ) -> dict[str, Any]:
        """批量删除当天或指定日期的未复用/溢出自动化会话（优先纯 Web HTTP GzXR5e 秒级并发删，回落单趟 AX）。"""
        if ax_only:
            self._ensure_macos()
        import types
        import io
        from contextlib import redirect_stdout

        buf = io.StringIO()
        ns = types.SimpleNamespace(
            date=target_date,
            today=not all_tracked and not target_date,
            all_tracked=all_tracked,
            dir=project_dir,
            keep=keep_slots,
            dry_run=dry_run,
            authuser=authuser,
            ax_only=ax_only,
            json=True,
        )
        with redirect_stdout(buf):
            rc = runner.cmd_cleanup_convs(ns)
        raw = buf.getvalue().strip()
        try:
            payload = __import__("json").loads(raw) if raw else {}
        except Exception:
            payload = {"ok": rc == 0, "raw_output": raw}
        payload.setdefault("ok", rc == 0)
        return payload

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
