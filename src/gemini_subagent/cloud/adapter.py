"""CloudEngine -> SubagentRouter CloudAdapter 生产桥接适配器。"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any

from ..router.models import ChannelHealth, HealthLevel, TaskSpec, TaskStatus, UnifiedTaskResult
from .auth_providers import AuthBundle, REQUIRED_COOKIE_KEYS
from .browser_detect import detect_browser_environment
from .engine import CloudConfig, CloudEngine


def _harden_windows_file_acl(path: Path) -> bool:
    """在 Windows 下收紧敏感文件 ACL，仅授予当前用户读写权限；非 Windows 或失败静默返回 False。"""
    if sys.platform != "win32":
        return False
    try:
        username = os.environ.get("USERNAME", "").strip()
        if not username:
            import getpass

            username = getpass.getuser().strip()
        if not username:
            return False
        proc = subprocess.run(
            ["icacls", str(path), "/inheritance:r", "/grant:r", f"{username}:(R,W)"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            shell=False,
        )
        return proc.returncode == 0
    except Exception:  # noqa: BLE001
        return False


def _atomic_write_text_0600(target: Path, content: str) -> None:
    """同目录以 0600 权限原子创建临时文件并 os.replace 替换目标，消除 0644 竞态窗口。"""
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.parent / f".{target.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
    raw_bytes = content.encode("utf-8")
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        if hasattr(os, "fchmod"):
            try:
                os.fchmod(fd, 0o600)
            except OSError:
                pass
        with os.fdopen(fd, "wb") as fp:
            fd = -1
            fp.write(raw_bytes)
            fp.flush()
            try:
                os.fsync(fp.fileno())
            except OSError:
                pass
        os.replace(tmp_path, target)
    except Exception:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    _harden_windows_file_acl(target)


def _resolve_upstream_session_state_path() -> Path:
    agx_home = os.environ.get("AGX_HOME", "").strip()
    if agx_home:
        return Path(agx_home).expanduser() / "session_state.json"
    xdg_cfg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    cfg_root = Path(xdg_cfg).expanduser() if xdg_cfg else (Path.home() / ".config")
    return cfg_root / "agx" / "session_state.json"


def _sync_upstream_session_state(
    cookie_fingerprint: str,
    *,
    authuser: str | None = None,
) -> str:
    """同步上游 session_state.json：新环境指定 authuser 时自动初始化；Cookie 指纹或 authuser 变化时彻底清空旧账号令牌与身份字段防串号。"""
    state_file = _resolve_upstream_session_state_path()
    norm_au = str(authuser).strip() if authuser is not None and str(authuser).strip().isdigit() else None
    created_new = False
    if not state_file.is_file():
        if norm_au is None:
            return ""
        raw: dict[str, Any] = {}
        created_new = True
    else:
        try:
            loaded = json.loads(state_file.read_text(encoding="utf-8", errors="replace"))
        except (OSError, json.JSONDecodeError, ValueError):
            if norm_au is None:
                return ""
            loaded = {}
            created_new = True
        if not isinstance(loaded, dict):
            if norm_au is None:
                return ""
            loaded = {}
            created_new = True
        raw = loaded

    prev_fp = str(raw.get("cookie_fingerprint") or "")
    prev_au = str(raw.get("authuser") or "0").strip()
    au_changed = norm_au is not None and (created_new or norm_au != prev_au)
    if not created_new and prev_fp == cookie_fingerprint and not au_changed:
        return "unchanged"

    had_snlm0e = bool(raw.get("snlm0e") or raw.get("SNlM0e"))
    for stale_key in (
        "snlm0e",
        "SNlM0e",
        "graphql_xsrf",
        "f_sid",
        "server_token",
        "email",
        "account_masked",
        "gaia_id",
    ):
        if stale_key in raw:
            raw[stale_key] = ""
    if "available_models" in raw and isinstance(raw["available_models"], list):
        raw["available_models"] = []
    raw["cookie_fingerprint"] = cookie_fingerprint
    if norm_au is not None:
        raw["authuser"] = norm_au
        raw["rpc_prefix"] = f"/u/{norm_au}/_/BardChatUi" if norm_au != "0" else "/_/BardChatUi"
    try:
        _atomic_write_text_0600(
            state_file,
            json.dumps(raw, ensure_ascii=False, indent=2) + "\n",
        )
    except OSError:
        return "update_failed"
    if created_new:
        return "initialized_session_state"
    return "cleared_stale_snlm0e" if had_snlm0e else "fingerprint_updated"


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
        authuser: str | None = None,
    ) -> AuthBundle:
        """原子持久化 Cookie 至 0600 配置文件、记录指纹与可选 authuser 并刷新 AuthManager 磁盘缓存。"""
        missing = [k for k in REQUIRED_COOKIE_KEYS if not cookies.get(k)]
        if missing:
            raise ValueError(f"缺少必需的 Google 会话 Cookie 字段: {', '.join(missing)}")
        norm_au = str(authuser).strip() if authuser is not None and str(authuser).strip().isdigit() else None
        cookie_fingerprint = hashlib.sha256(
            str(cookies.get("__Secure-1PSID", "")).encode("utf-8")
        ).hexdigest()[:12]
        diag: dict[str, str] = {"cookie_fingerprint": cookie_fingerprint}
        if norm_au is not None:
            diag["authuser"] = norm_au
        bundle = AuthBundle(
            cookies=dict(cookies),
            source=source,
            fetched_at=time.time(),
            diagnostics=diag,
        )
        cfg_dir = config_dir or Path(
            os.environ.get("GEMINI_SUBAGENT_CONFIG_DIR", str(Path.home() / ".config" / "gemini-subagent"))
        ).expanduser()
        cfg_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(cfg_dir, 0o700)
        except OSError:
            pass
        cookie_file = cfg_dir / "cookie.txt"
        _atomic_write_text_0600(cookie_file, bundle.cookie_header + "\n")

        sync_status = _sync_upstream_session_state(cookie_fingerprint, authuser=norm_au)
        if sync_status:
            bundle.diagnostics["session_state_sync"] = sync_status

        self.engine.transport_pool.xsrf_cache.invalidate()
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
