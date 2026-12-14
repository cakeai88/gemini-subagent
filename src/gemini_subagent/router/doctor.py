"""双通道全栈健康探针（Auth 态、浏览器生态、连接池、UDS Daemon、kqueue、Git 洁净度）。"""

from __future__ import annotations

import os
import select
import subprocess
import sys
from typing import Any, Literal

from ..cloud.browser_detect import BrowserEnvironment, detect_browser_environment
from .concurrency_guard import default_account_topology_from_env
from .models import DoctorCheckItem, DoctorReport, HealthLevel
from .router import SubagentRouter


class SubagentDoctor:
    """全栈双通道健康诊断器（跨平台：macOS 双通道 / Windows 与 Linux Cloud-only）。"""

    def __init__(
        self,
        router: SubagentRouter,
        *,
        repo_root: str = ".",
        browser_env: BrowserEnvironment | None = None,
    ) -> None:
        self.router = router
        self.repo_root = repo_root
        self._browser_env = browser_env

    def run(self, *, deep_check: bool = False) -> DoctorReport:
        checks: list[DoctorCheckItem] = []
        remediations: list[str] = []

        snapshot = self.router.get_health_snapshot(deep=deep_check)
        benv = self._browser_env or detect_browser_environment(
            platform_name=self.router.platform,
            probe_cdp=deep_check,
        )
        authenticated = False

        # 1. Cloud 认证与连接池探针
        cloud_adapter = self.router.cloud_adapter
        if cloud_adapter is None:
            item = DoctorCheckItem(
                component="cloud_channel",
                status="CRITICAL",
                message="Cloud 通道适配器未加载",
                remediation="请确认 gemini_subagent.cloud 模块已安装或已注入 CloudAdapter。",
            )
            checks.append(item)
            remediations.append(item.remediation or "")
        else:
            auth_info: dict[str, Any] = {}
            try:
                auth_info = cloud_adapter.auth_status()
            except Exception as exc:
                auth_info = {"authenticated": False, "error": str(exc)}

            authenticated = bool(auth_info.get("authenticated", False))
            ttl_sec = auth_info.get("ttl_sec", 0)
            if not authenticated:
                rem = (
                    "请先安装 Google Chrome（推荐）或 Ego Lite，登录后运行 `gemini-subagent login`；"
                    "或从任意浏览器复制 cURL 执行 `gemini-subagent login --clipboard`。"
                    if benv.needs_chrome_install
                    else "请运行 `gemini-subagent login` 自动连接默认浏览器（Chrome 优先，支持 Ego Lite）后再次执行 `gemini-subagent doctor`。"
                )
                item = DoctorCheckItem(
                    component="cloud_auth",
                    status="CRITICAL",
                    message="Cloud 凭据未认证或已过期",
                    metrics=auth_info,
                    remediation=rem,
                )
                checks.append(item)
                remediations.append(rem)
            elif isinstance(ttl_sec, (int, float)) and 0 < ttl_sec < 300:
                rem = "建议尽快运行 `gemini-subagent login` 刷新 Cloud 会话以防并发触发 1061。"
                item = DoctorCheckItem(
                    component="cloud_auth",
                    status="DEGRADED",
                    message=f"Cloud 凭据即将过期 (剩余 {ttl_sec}s)",
                    metrics=auth_info,
                    remediation=rem,
                )
                checks.append(item)
                remediations.append(rem)
            else:
                checks.append(
                    DoctorCheckItem(
                        component="cloud_auth",
                        status="OK",
                        message="Cloud 凭据有效",
                        metrics=auth_info,
                    )
                )

            cloud_status = self._map_health_level(snapshot.cloud.status)
            cloud_rem = (
                "请检查 Cloud 网络代理与连接池状态，必要时重新运行 `gemini-subagent login`。"
                if cloud_status != "OK"
                else None
            )
            checks.append(
                DoctorCheckItem(
                    component="cloud_pool",
                    status=cloud_status,
                    message=snapshot.cloud.reason or "Cloud 连接池健康",
                    metrics=snapshot.cloud.to_dict(),
                    remediation=cloud_rem,
                )
            )
            if cloud_rem:
                remediations.append(cloud_rem)

        # 2. 浏览器自动化探测（Chrome 默认优先 + Ego Lite 推荐 + 缺失下载引导）
        browser_metrics = {
            "platform": benv.platform,
            "python_version": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
            "default_browser": benv.default_browser,
            "chrome_installed": benv.chrome_installed,
            "ego_lite_installed": benv.ego_lite_installed,
            "chromium_browsers": list(benv.chromium_browsers),
            "recommended_chromium_order": list(benv.recommended_chromium_order),
            "recommended_auth_chain": list(benv.recommended_auth_chain),
            "primary_strategy": benv.primary_strategy,
            "account_topology": default_account_topology_from_env().value,
        }
        if benv.needs_chrome_install and not authenticated:
            rem = " ".join(benv.guidance_lines)
            item = DoctorCheckItem(
                component="browser_automation",
                status="DEGRADED",
                message="未检测到 Google Chrome、其他 Chromium 浏览器或 Ego Lite",
                metrics={**browser_metrics, "install_commands": benv.install_commands},
                remediation=rem,
            )
            checks.append(item)
            remediations.append(rem)
        else:
            if benv.chrome_installed and benv.ego_lite_installed:
                b_msg = "检测到默认首选 Google Chrome 与推荐的 Ego Lite 浏览器"
            elif benv.chrome_installed:
                b_msg = "检测到默认首选 Google Chrome（支持零配置登录，亦可选配 Ego Lite）"
            elif benv.chromium_browsers:
                b_msg = f"检测到受支持的 Chromium 浏览器 ({', '.join(benv.chromium_browsers)})"
            elif benv.ego_lite_installed:
                b_msg = "检测到推荐的 Ego Lite 浏览器"
            else:
                b_msg = "已通过手工/环境变量凭据认证（未检测到本地 Chrome 或 Ego Lite）"
            checks.append(
                DoctorCheckItem(
                    component="browser_automation",
                    status="OK",
                    message=b_msg,
                    metrics=browser_metrics,
                )
            )

        # 3. Desktop OS 平台与 UDS Daemon 探针
        if self.router.platform != "darwin":
            rem = (
                "当前为 Cloud-only 模式：本地文件改写与 macOS Gemini.app 桌面控制仅支持 macOS；"
                "Windows / Linux 用户可继续使用 Cloud 通道执行深度推理、审计与规划。"
            )
            item = DoctorCheckItem(
                component="desktop_channel",
                status="DEGRADED",
                message=f"当前平台 ({self.router.platform}) 为 Cloud-only 模式，Desktop 通道需 macOS + Gemini.app",
                metrics={"platform": self.router.platform, "desktop_supported": False},
                remediation=rem,
            )
            checks.append(item)
            remediations.append(rem)
        elif self.router.desktop_adapter is None:
            rem = "请确认 gemini_subagent.desktop 模块已安装并运行 `bash install.sh` 编译 gemini-ax-helper。"
            item = DoctorCheckItem(
                component="desktop_channel",
                status="CRITICAL",
                message="Desktop 通道适配器未加载",
                remediation=rem,
            )
            checks.append(item)
            remediations.append(rem)
        else:
            d_health = snapshot.desktop
            d_status = self._map_health_level(d_health.status)
            d_rem = None
            if d_status != "OK":
                d_rem = (
                    d_health.reason
                    if d_health.reason
                    else "请检查 Gemini.app 安装、辅助功能权限与 Desktop UDS Daemon 状态。"
                )
                remediations.append(d_rem)
            checks.append(
                DoctorCheckItem(
                    component="desktop_uds_daemon",
                    status=d_status,
                    message=d_health.reason or "Desktop UDS Daemon 健康",
                    metrics=d_health.to_dict(),
                    remediation=d_rem,
                )
            )

            # 3b. 深度检查：多账号激活态、目标仓库绑定状态与网络挂载卷诊断
            resolve_mount_fn = getattr(self.router.desktop_adapter, "resolve_mount_info", None)
            if deep_check and callable(resolve_mount_fn):
                try:
                    mount_info = resolve_mount_fn(self.repo_root)
                except Exception as exc:  # noqa: BLE001
                    mount_info = {"ok": False, "error": str(exc)}
                if isinstance(mount_info, dict):
                    folder_mode = str(mount_info.get("folder_mode") or "unconnected")
                    active_user_alias = str(mount_info.get("active_user_alias") or "").strip()
                    mount_dir = str(mount_info.get("mount_dir") or "").strip()
                    other_raw = mount_info.get("other_accounts_with_dir")
                    other_accounts = list(other_raw) if isinstance(other_raw, list) else []
                    net_raw = mount_info.get("network_mounted_folders")
                    if net_raw is None:
                        net_raw = mount_info.get("nas_connected_folders")
                    net_folders = list(net_raw) if isinstance(net_raw, list) else []

                    other_aliases: list[str] = []
                    for item_acct in other_accounts:
                        if isinstance(item_acct, dict):
                            alias = str(item_acct.get("user_alias") or item_acct.get("account") or "").strip()
                        else:
                            alias = str(item_acct or "").strip()
                        if alias and alias not in other_aliases:
                            other_aliases.append(alias)

                    mount_metrics = {
                        "repo_root": self.repo_root,
                        "folder_mode": folder_mode,
                        "mount_dir": mount_dir,
                        "active_user_alias": active_user_alias,
                        "other_accounts_with_dir": other_accounts,
                        "network_mounted_folders": net_folders,
                    }
                    m_rem: str | None = None
                    if not mount_info.get("ok"):
                        m_status: Literal["OK", "DEGRADED", "CRITICAL"] = "DEGRADED"
                        m_msg = str(mount_info.get("error") or "无法读取 Gemini.app 目录挂载状态")
                        m_rem = "请检查 Gemini.app 与 gemini-ax-helper 是否就绪后重新执行 `gemini-subagent doctor --deep`。"
                    elif folder_mode in ("exact", "parent"):
                        if net_folders:
                            m_status = "DEGRADED"
                            m_msg = (
                                f"当前账号 {active_user_alias or 'default'} 已连接目录 ({mount_dir})，"
                                f"但检测到网络挂载目录 ({', '.join(str(x) for x in net_folders)})"
                            )
                            m_rem = "检测到网络挂载卷，建议优先使用本地 SSD 目录以获得最佳稳定性。"
                        else:
                            m_status = "OK"
                            m_msg = f"当前账号 {active_user_alias or 'default'} 已连接目录 ({folder_mode}: {mount_dir})"
                    else:
                        m_status = "DEGRADED"
                        acct_desc = active_user_alias or "当前激活账号"
                        if other_aliases:
                            m_msg = f"当前激活账号 {acct_desc} 尚未连接该目录，账号 {', '.join(other_aliases)} 已绑定"
                            m_rem = (
                                f"可切回 {', '.join(other_aliases)}，或运行 "
                                f"`gemini-subagent bind-folder --dir {self.repo_root}` 引导绑定。"
                            )
                        else:
                            m_msg = f"当前激活账号 {acct_desc} 尚未连接目录 ({self.repo_root})"
                            m_rem = f"请运行 `gemini-subagent bind-folder --dir {self.repo_root}` 引导绑定项目目录。"
                        if net_folders:
                            m_rem += f" 另检测到网络挂载目录 ({', '.join(str(x) for x in net_folders)})，建议优先使用本地 SSD。"
                    checks.append(
                        DoctorCheckItem(
                            component="desktop_mount",
                            status=m_status,
                            message=m_msg,
                            metrics=mount_metrics,
                            remediation=m_rem,
                        )
                    )
                    if m_rem:
                        remediations.append(m_rem)

        # 3b. 跨通道同号检测（当配置双方账号哈希且一致时显式预警，强制维持单账号并发 <= 3）
        cloud_hash = os.environ.get("SUBAGENT_CLOUD_ACCOUNT_HASH", "").strip()
        desktop_hash = os.environ.get("SUBAGENT_DESKTOP_ACCOUNT_HASH", "").strip()
        if cloud_hash and desktop_hash and cloud_hash == desktop_hash:
            rem = (
                "检测到 Cloud 与 Desktop 当前为同一 Google 账号（SAME_ACCOUNT_DETECTED）："
                "系统已自动按 single_account 将双通道合并并发上限锁在 <= 3；如需双号高并发，请让两端登录不同账号。"
            )
            checks.append(
                DoctorCheckItem(
                    component="account_isolation",
                    status="DEGRADED",
                    message="SAME_ACCOUNT_DETECTED: Cloud 与 Desktop 指向同一账号，合并并发已强制锁在 <= 3",
                    metrics={"same_account_detected": True, "enforced_topology": "single_account"},
                    remediation=rem,
                )
            )
            remediations.append(rem)

        # 4. 内核事件唤醒后端（kqueue / epoll）
        if hasattr(select, "kqueue"):
            event_backend = "kqueue"
            checks.append(
                DoctorCheckItem(
                    component="event_watcher",
                    status="OK",
                    message="内核 kqueue 事件唤醒可用",
                    metrics={"backend": event_backend},
                )
            )
        elif hasattr(select, "epoll"):
            event_backend = "epoll"
            checks.append(
                DoctorCheckItem(
                    component="event_watcher",
                    status="OK",
                    message="内核 epoll 事件唤醒可用",
                    metrics={"backend": event_backend},
                )
            )
        else:
            rem = "当前平台无 kqueue/epoll，将自动使用跨平台轮询模式（Cloud 通道不受影响）。"
            item = DoctorCheckItem(
                component="event_watcher",
                status="DEGRADED",
                message="未检测到 kqueue/epoll，将回退至轮询模式",
                remediation=rem,
            )
            checks.append(item)
            remediations.append(rem)

        # 5. 深度检查：Git 工作区洁净度
        if deep_check:
            proc = subprocess.run(
                ["git", "status", "--porcelain"],
                cwd=self.repo_root,
                capture_output=True,
                text=True,
                check=False,
            )
            if proc.returncode == 0:
                dirty_lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
                if dirty_lines:
                    rem = "运行三阶段流水线前建议先提交或暂存本地改动。"
                    item = DoctorCheckItem(
                        component="git_worktree",
                        status="DEGRADED",
                        message=f"Git 工作区存在 {len(dirty_lines)} 项未提交变更",
                        metrics={"dirty_count": len(dirty_lines)},
                        remediation=rem,
                    )
                    checks.append(item)
                    remediations.append(rem)
                else:
                    checks.append(
                        DoctorCheckItem(
                            component="git_worktree",
                            status="OK",
                            message="Git 工作区洁净",
                            metrics={"dirty_count": 0},
                        )
                    )

        overall = self._aggregate_overall(checks)
        return DoctorReport(
            overall_status=overall,
            checks=checks,
            remediations=remediations,
        )

    @staticmethod
    def _map_health_level(level: HealthLevel) -> Literal["OK", "DEGRADED", "CRITICAL"]:
        if level == HealthLevel.HEALTHY:
            return "OK"
        if level == HealthLevel.DEGRADED:
            return "DEGRADED"
        return "CRITICAL"

    @staticmethod
    def _aggregate_overall(
        checks: list[DoctorCheckItem],
    ) -> Literal["HEALTHY", "DEGRADED", "CRITICAL"]:
        if any(c.status == "CRITICAL" for c in checks):
            return "CRITICAL"
        if any(c.status == "DEGRADED" for c in checks):
            return "DEGRADED"
        return "HEALTHY"
