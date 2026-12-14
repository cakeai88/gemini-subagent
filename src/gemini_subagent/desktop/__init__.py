"""Desktop automation engine for gemini-subagent (macOS AX daemon, kqueue watcher, Seatbelt preflight)."""

from .adapter import DesktopChannelAdapter, create_desktop_adapter, detect_gemini_app_path
from .ax_client import AXDaemonClient, default_socket_path, install_sigpipe_immunity, safe_log
from .engine import DesktopEngine, resolve_helper_binary
from .file_watcher import ResultWatcher, WatchResult
from .sandbox_preflight import (
    DEFAULT_MAX_IDLE_CONVS_PER_MOUNT,
    PoolPruneReport,
    VenvPreflightReport,
    assess_pool_health,
    ensure_self_contained_venv,
    inspect_venv_health,
    prune_dead_mounts_and_validate_pool,
)

__all__ = [
    "AXDaemonClient",
    "DEFAULT_MAX_IDLE_CONVS_PER_MOUNT",
    "DesktopChannelAdapter",
    "DesktopEngine",
    "PoolPruneReport",
    "ResultWatcher",
    "VenvPreflightReport",
    "WatchResult",
    "assess_pool_health",
    "create_desktop_adapter",
    "default_socket_path",
    "detect_gemini_app_path",
    "ensure_self_contained_venv",
    "inspect_venv_health",
    "install_sigpipe_immunity",
    "prune_dead_mounts_and_validate_pool",
    "resolve_helper_binary",
    "safe_log",
]
