#!/usr/bin/env python3
"""
gemini-app-run: 把本机 /Applications/Gemini.app 任务模式当作纯后台 CLI 帮手使用。

用法:
  gemini-app-run --dir <项目文件夹> --brief <任务书文件> [--timeout 分钟] [--poll 秒] [--allow-folder-menu]
  gemini-app-run prepare-pool --dir <父目录> [--count N]
  gemini-app-run pool-status
  gemini-app-run pool-free --dir <项目文件夹> [--json]
  gemini-app-run setup-roots [父目录 ...]
  gemini-app-run connect-folder --dir <父目录>
  gemini-app-run resolve-mount --dir <项目文件夹> [--json]
  gemini-app-run status [--all]
  gemini-app-run check
  gemini-app-run dump
  gemini-app-run dismiss-backup-prompt
"""

from __future__ import annotations

import argparse
import contextlib
import datetime
import itertools
import json
import math
import os
import platform
import re
import shutil
import signal
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

try:
    import fcntl
except ImportError:
    fcntl = None  # type: ignore[assignment]

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

try:
    from run_status import read_json
except ImportError:
    def read_json(path: Path) -> dict:
        try:
            return json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, ValueError):
            return {}

try:
    from .ax_client import AXDaemonClient, install_sigpipe_immunity
    from .file_watcher import ResultWatcher
except ImportError:
    try:
        from ax_client import AXDaemonClient, install_sigpipe_immunity
        from file_watcher import ResultWatcher
    except ImportError:
        AXDaemonClient = None  # type: ignore[assignment]
        ResultWatcher = None  # type: ignore[assignment]
        def install_sigpipe_immunity() -> bool:
            if hasattr(signal, "SIGPIPE"):
                try:
                    signal.signal(signal.SIGPIPE, signal.SIG_IGN)
                    return True
                except (OSError, ValueError):
                    return False
            return False

install_sigpipe_immunity()

_LOCAL_HELPER_SRC = SCRIPT_DIR / "ax_helper.swift"
_REPO_HELPER_SRC = SCRIPT_DIR.parents[2] / "native" / "macos" / "ax_helper.swift" if len(SCRIPT_DIR.parents) >= 3 else _LOCAL_HELPER_SRC
HELPER_SRC = _LOCAL_HELPER_SRC if _LOCAL_HELPER_SRC.exists() else _REPO_HELPER_SRC
_DEFAULT_HELPER_CANDIDATES = [
    SCRIPT_DIR.parents[2] / "native" / "macos" / "gemini-ax-helper" if len(SCRIPT_DIR.parents) >= 3 else SCRIPT_DIR / "gemini-ax-helper",
    SCRIPT_DIR / "gemini-ax-helper",
    Path.home() / ".local" / "bin" / "gemini-ax-helper",
    Path.home() / ".local" / "share" / "geminidock" / "gemini-ax-helper",
]
_AUTO_HELPER_BIN = next((p for p in _DEFAULT_HELPER_CANDIDATES if p.is_file()), _DEFAULT_HELPER_CANDIDATES[0])
HELPER_BIN = Path(os.environ.get("GEMINI_APP_RUN_HELPER_BIN", str(_AUTO_HELPER_BIN)))
STATE_DIR = Path(
    os.environ.get("GEMINI_APP_RUN_STATE_DIR", str(Path(tempfile.gettempdir()) / "gemini-app-run-state"))
)
TASKS_DIR = STATE_DIR / "tasks"
LOCK_FILE = STATE_DIR / "dispatch.lock"
LOCK_QUEUE_DIR = STATE_DIR / "lock_queue"
LOCK_HOLD_LOG_FILE = STATE_DIR / "lock_hold.jsonl"
HELPER_METRICS_FILE = STATE_DIR / "helper_metrics.jsonl"
APP_HEALTH_STATE_FILE = STATE_DIR / "app_health.json"
POOL_FILE = STATE_DIR / "conv_pool.json"


def _default_parent_roots() -> list[str]:
    raw = os.environ.get("GEMINI_APP_RUN_PARENT_ROOTS", "").strip()
    if raw:
        parts = [p.strip() for p in re.split(r"[:,]", raw) if p.strip()]
        if parts:
            return parts
    return [
        str(Path.home() / "work"),
        str(Path.home() / "Projects"),
    ]


# 默认推荐父目录（可通过 GEMINI_APP_RUN_PARENT_ROOTS 覆盖）
DEFAULT_PARENT_ROOTS = _default_parent_roots()

NETWORK_FS_TYPES = frozenset(
    {
        "smbfs",
        "nfs",
        "nfs4",
        "afpfs",
        "cifs",
        "webdav",
        "sshfs",
        "fuse.sshfs",
        "osxfuse_sshfs",
        "ftpfs",
        "ncpfs",
        "fuse.rclone",
    }
)
_NETWORK_MOUNT_PREFIXES = (
    "/mnt/nas",
    "/mnt/smb",
    "/mnt/nfs",
    "/mnt/cifs",
    "/net",
    "/Network",
)
_NETWORK_URI_SCHEMES = ("smb://", "nfs://", "afp://", "cifs://", "webdav://")
_MOUNT_LINE_RE = re.compile(r"^.+? on (/.*) \(([^,)]+)")


def is_block_network_mounts_enabled() -> bool:
    """检查用户是否显式开启了网络卷硬拦截开关。"""
    for env_key in ("GEMINI_SUBAGENT_BLOCK_NETWORK_MOUNTS", "GEMINI_APP_RUN_BLOCK_NETWORK_MOUNTS"):
        raw = os.environ.get(env_key, "").strip().lower()
        if raw in ("1", "true", "yes", "on"):
            return True
    return False


def _detect_mount_fstype(canon_path: str) -> tuple[str, str]:
    """只读解析当前系统挂载表，返回命中路径最长前缀的 (mount_point, fstype)，绝不触发网络卷磁盘 I/O。"""
    if not canon_path or not canon_path.startswith("/"):
        return "", ""
    entries: list[tuple[str, str]] = []
    if sys.platform == "darwin":
        try:
            res = subprocess.run(
                ["/sbin/mount"],
                capture_output=True,
                text=True,
                timeout=2.0,
            )
            if res.returncode == 0:
                for line in res.stdout.splitlines():
                    m = _MOUNT_LINE_RE.match(line.strip())
                    if m:
                        entries.append((m.group(1), m.group(2).strip().lower()))
        except Exception:
            return "", ""
    elif sys.platform.startswith("linux"):
        try:
            for line in Path("/proc/mounts").read_text(encoding="utf-8", errors="ignore").splitlines():
                parts = line.split()
                if len(parts) >= 3:
                    mp = parts[1].replace("\\040", " ")
                    entries.append((mp, parts[2].strip().lower()))
        except OSError:
            return "", ""
    else:
        return "", ""

    best_mp = ""
    best_fs = ""
    for mp, fs in entries:
        mp_norm = "/" if mp == "/" else mp.rstrip("/")
        if mp_norm == "/":
            matched = True
        else:
            matched = canon_path == mp_norm or canon_path.startswith(mp_norm + "/")
        if matched and len(mp_norm) > len(best_mp):
            best_mp = mp_norm
            best_fs = fs
    return best_mp, best_fs


def is_network_mount_path(path_str: str, *, mount_fstype_fn: Any = None) -> tuple[bool, str]:
    """识别网络挂载卷（SMB / NFS / AFP / CIFS / 常见网络挂载根），不误伤本地外接 SSD（如 /Volumes/MySSD）。"""
    raw = str(path_str or "").strip()
    if not raw:
        return False, ""
    lower_raw = raw.lower()
    if any(lower_raw.startswith(scheme) for scheme in _NETWORK_URI_SCHEMES):
        return True, f"路径使用网络共享协议 ({raw})"
    if (raw.startswith("//") and not raw.startswith("///")) or raw.startswith("\\\\"):
        return True, f"路径指向网络共享目录 ({raw})"

    expanded = os.path.expanduser(raw)
    norm_path = os.path.normpath(os.path.abspath(expanded))
    canon_path = os.path.realpath(expanded)
    for candidate in (norm_path, canon_path):
        for prefix in _NETWORK_MOUNT_PREFIXES:
            if candidate == prefix or candidate.startswith(prefix + "/"):
                return True, f"路径位于网络挂载目录 ({prefix})"

    if mount_fstype_fn is not None:
        try:
            fstype = str(mount_fstype_fn(canon_path) or "").strip().lower()
        except Exception:
            fstype = ""
        if fstype in NETWORK_FS_TYPES:
            return True, f"文件系统类型为网络卷 ({fstype})"
        return False, ""

    mp, fstype = _detect_mount_fstype(canon_path)
    if fstype in NETWORK_FS_TYPES:
        return True, f"路径位于网络挂载卷 ({mp}, {fstype})"
    return False, ""


def is_forbidden_mount_path(
    path_str: str,
    *,
    block_network_mounts: bool | None = None,
    mount_fstype_fn: Any = None,
) -> tuple[bool, str]:
    """校验目录是否禁止挂载。

    默认仅硬拦截高危系统根目录（/、$HOME、/Applications、/System、/Library、/tmp、/private/tmp），
    放行本地外接高速 SSD（如 /Volumes/WorkSSD/...）；当显式开启网络卷拦截环境变量时才硬拦截网络卷。
    """
    raw = str(path_str or "").strip()
    if not raw:
        return True, "挂载目录路径不能为空。"

    expanded = os.path.expanduser(raw)
    norm_path = os.path.normpath(os.path.abspath(expanded))
    canon_path = os.path.realpath(expanded)

    home_norm = os.path.normpath(os.path.abspath(str(Path.home())))
    home_canon = os.path.realpath(home_norm)
    high_risk_roots = {
        "/": "根目录 (/) 范围过大，禁止直接挂载给 Gemini.app。",
        home_norm: "用户主目录 ($HOME) 包含凭据与系统配置，禁止直接挂载，请改绑具体项目或父工作目录。",
        home_canon: "用户主目录 ($HOME) 包含凭据与系统配置，禁止直接挂载，请改绑具体项目或父工作目录。",
        "/Applications": "系统应用目录 (/Applications) 禁止直接挂载。",
        "/System": "系统核心目录 (/System) 禁止直接挂载。",
        "/Library": "系统资源库目录 (/Library) 禁止直接挂载。",
        "/Volumes": "系统卷挂载总目录 (/Volumes) 禁止直接挂载，请改绑具体磁盘内的项目或工作区目录。",
        "/tmp": "系统共享临时根目录 (/tmp) 禁止直接挂载，请指定独立子目录。",
        "/private/tmp": "系统共享临时根目录 (/private/tmp) 禁止直接挂载，请指定独立子目录。",
    }
    for candidate in (norm_path, canon_path):
        if candidate in high_risk_roots:
            return True, high_risk_roots[candidate]

    should_block_net = (
        is_block_network_mounts_enabled()
        if block_network_mounts is None
        else bool(block_network_mounts)
    )
    if should_block_net:
        is_net, net_reason = is_network_mount_path(raw, mount_fstype_fn=mount_fstype_fn)
        if is_net:
            return True, f"已启用网络卷拦截开关，拒绝绑定网络挂载路径：{net_reason}"

    return False, ""


def _extract_network_mounted_folders(data: dict) -> list[str]:
    """读取 resolve-mount / check 返回的网络挂载目录列表（兼容旧字段 nas_connected_folders）。"""
    raw = data.get("network_mounted_folders")
    if raw is None:
        raw = data.get("nas_connected_folders")
    if not isinstance(raw, list):
        return []
    return [str(x).strip() for x in raw if str(x).strip()]


def _extract_other_accounts_with_dir(data: dict) -> list[Any]:
    """读取已绑定目标目录的其他账号列表。"""
    raw = data.get("other_accounts_with_dir")
    if not isinstance(raw, list):
        return []
    return list(raw)


def _format_other_account_aliases(items: list[Any]) -> list[str]:
    """将 other_accounts_with_dir 规范化为可读账号别名列表（兼容字符串或对象格式）。"""
    aliases: list[str] = []
    for item in items:
        if isinstance(item, dict):
            alias = str(item.get("user_alias") or item.get("account") or "").strip()
            if alias and alias not in aliases:
                aliases.append(alias)
        else:
            alias = str(item or "").strip()
            if alias and alias not in aliases:
                aliases.append(alias)
    return aliases


def copy_text_to_clipboard(text: str) -> tuple[bool, str]:
    """将路径写入剪贴板（macOS 默认使用 pbcopy）。"""
    if sys.platform == "darwin":
        pbcopy = shutil.which("pbcopy") or "/usr/bin/pbcopy"
        try:
            proc = subprocess.run(
                [pbcopy],
                input=text,
                text=True,
                capture_output=True,
                timeout=5.0,
            )
            if proc.returncode == 0:
                return True, "pbcopy"
            return False, (proc.stderr or "").strip() or f"pbcopy exit {proc.returncode}"
        except Exception as exc:
            return False, str(exc)
    return False, f"unsupported_platform:{sys.platform}"


_NON_PROMOTABLE_PARENT_DIRS = frozenset(
    {
        "/",
        "/Volumes",
        "/Users",
        "/home",
        "/mnt",
        "/var",
        "/private",
        "/private/var",
        "/opt",
        "/usr",
        "/etc",
        *_NETWORK_MOUNT_PREFIXES,
    }
)


def suggest_bind_root(target_dir: Path | str) -> dict[str, Any]:
    """智能推断最适合一次性绑定的目录（优先安全父级工作区，高危或顶层挂载父目录自动退回单项目）。"""
    raw = str(target_dir)
    target = Path(raw).expanduser().resolve(strict=False)
    target_str = str(target)
    parent = target.parent
    parent_str = str(parent)
    norm_target = os.path.normpath(os.path.abspath(os.path.expanduser(raw)))
    parent_norm = str(Path(norm_target).parent)

    parent_forbidden = (
        is_forbidden_mount_path(parent_str)[0]
        or is_forbidden_mount_path(parent_norm)[0]
    )
    can_promote_parent = (
        parent != target
        and not parent_forbidden
        and parent != Path("/Volumes")
        and parent_str not in _NON_PROMOTABLE_PARENT_DIRS
        and parent_norm not in _NON_PROMOTABLE_PARENT_DIRS
    )
    if can_promote_parent:
        return {
            "suggested_root": parent_str,
            "scope": "workspace_parent",
            "target_dir": target_str,
            "alternatives": [target_str],
            "reason": (
                f"推荐绑定父级工作区目录 {parent_str}：绑定该父级工作区后，"
                "日后切到同目录下任意新项目均自动复用，无需再次手动绑定。"
            ),
        }
    return {
        "suggested_root": target_str,
        "scope": "single_project",
        "target_dir": target_str,
        "alternatives": [],
        "reason": (
            f"父目录 {parent_str} 属于系统根目录或顶层挂载目录，"
            f"为保障安全最小化授权范围，自动选择绑定项目目录本身 {target_str}。"
        ),
    }


def guided_connect_folder(
    target: Path,
    *,
    wait_sec: float = 120.0,
    poll_interval: float = 0.5,
    auto_root: bool = True,
    resolve_fn: Any = None,
    copy_fn: Any = None,
    sleep_fn: Any = None,
    now_fn: Any = None,
    emit_guidance: bool = True,
) -> dict[str, Any]:
    """一键剪贴板引导绑定（零弹窗、不碰鼠标、纯只读轮询收敛；默认智能推荐安全父级工作区）。"""
    raw_target = str(target)
    forbidden, reason = is_forbidden_mount_path(raw_target)
    if forbidden:
        return {
            "ok": False,
            "code": 13,
            "error_code": "ERR_FORBIDDEN_MOUNT_PATH",
            "error": reason,
            "target_dir": raw_target,
        }

    target_path = Path(target).expanduser().resolve(strict=False)
    target_str = str(target_path)
    suggestion = suggest_bind_root(target_path)
    if auto_root:
        bind_root_str = str(suggestion["suggested_root"])
        bind_scope = str(suggestion["scope"])
        alternatives = list(suggestion.get("alternatives") or [])
    else:
        bind_root_str = target_str
        bind_scope = "single_project"
        alternatives = (
            [str(suggestion["suggested_root"])]
            if suggestion["suggested_root"] != target_str
            else []
        )

    is_net_target, _net_reason = is_network_mount_path(raw_target)

    def _default_resolve(p: Path) -> dict[str, Any]:
        rc, data = run_helper_json(["resolve-mount", "--dir", str(p)])
        if rc != 0 and not data.get("ok"):
            data.setdefault("ok", False)
            data.setdefault("code", rc)
        return data

    resolver = resolve_fn or _default_resolve
    sleeper = sleep_fn or time.sleep
    clock = now_fn or time.monotonic

    initial = resolver(target_path) or {}
    init_mode = str(initial.get("folder_mode") or "unconnected")
    active_user_alias = str(initial.get("active_user_alias") or "").strip()
    other_accounts = _extract_other_accounts_with_dir(initial)
    net_folders = _extract_network_mounted_folders(initial)
    if is_net_target and target_str not in net_folders:
        net_folders.append(target_str)
    net_warning = (
        f"检测到网络挂载目录 ({', '.join(net_folders)})，建议优先使用本地 SSD 目录以获得最佳性能与稳定性。"
        if net_folders
        else ""
    )

    if init_mode in ("exact", "parent"):
        mount_dir = str(initial.get("mount_dir") or target_str)
        return {
            "ok": True,
            "code": 0,
            "already_connected": True,
            "bound": False,
            "folder_mode": init_mode,
            "mount_dir": mount_dir,
            "target_dir": target_str,
            "suggested_bind_root": bind_root_str,
            "bind_scope": bind_scope,
            "alternatives": alternatives,
            "active_user_alias": active_user_alias,
            "other_accounts_with_dir": other_accounts,
            "network_mounted_folders": net_folders,
            "network_mount_warning": net_warning,
            "polls": 0,
        }

    clipboard_copied = False
    clipboard_note = ""
    if copy_fn is not None:
        try:
            copy_res = copy_fn(bind_root_str)
            if isinstance(copy_res, tuple):
                clipboard_copied = bool(copy_res[0])
                clipboard_note = str(copy_res[1]) if len(copy_res) > 1 else ""
            elif copy_res is None:
                clipboard_copied = True
            else:
                clipboard_copied = bool(copy_res)
        except Exception as exc:
            clipboard_copied = False
            clipboard_note = str(exc)
    else:
        clipboard_copied, clipboard_note = copy_text_to_clipboard(bind_root_str)

    other_aliases = _format_other_account_aliases(other_accounts)
    acct_desc = active_user_alias or "当前激活账号"
    other_account_hint = (
        f"当前激活账号 {acct_desc} 尚未连接该目录，账号 {', '.join(other_aliases)} 已绑定；"
        f"可切回 {', '.join(other_aliases)}，或按以下步骤为 {acct_desc} 完成绑定。"
        if other_aliases
        else ""
    )
    scope_note = (
        f"（已智能推荐父级工作区 {bind_root_str}，绑定后同目录下任意新项目均可自动复用；如需仅授权当前目录可加 --exact）"
        if bind_scope == "workspace_parent" and bind_root_str != target_str
        else ""
    )
    guidance_steps = [
        "1. 在 Gemini.app 打开「设置 -> 已连接的文件夹」，点击添加文件夹按钮。",
        f"2. 在系统目录选择框中按 Cmd+Shift+G，再按 Cmd+V 粘贴路径（{bind_root_str}）并按回车。",
        "3. 点击确认允许访问；本工具正每 0.5 秒只读轮询绑定结果（零弹窗、不碰鼠标），完成后自动返回。",
    ]

    if emit_guidance:
        if other_account_hint:
            eprint(f"[gemini-app-run] 提示：{other_account_hint}")
        if net_warning:
            eprint(f"[gemini-app-run] 告警：{net_warning}")
        clip_status = "已自动复制到剪贴板" if clipboard_copied else f"剪贴板写入未就绪（{clipboard_note}），请手动复制路径"
        eprint(f"[gemini-app-run] 推荐绑定目录：{bind_root_str}（{clip_status}）{scope_note}")
        for step_line in guidance_steps:
            eprint(f"  {step_line}")

    start_ts = float(clock())
    deadline = start_ts + max(0.0, float(wait_sec))
    step_sec = max(0.0, float(poll_interval))
    polls = 0
    latest_user = active_user_alias
    latest_other = other_accounts
    latest_net = net_folders

    while True:
        now_ts = float(clock())
        remaining = deadline - now_ts
        if remaining <= 0.0:
            break
        sleep_dur = min(step_sec, remaining) if step_sec > 0.0 else 0.0
        sleeper(sleep_dur)
        polls += 1
        cur = resolver(target_path) or {}
        cur_mode = str(cur.get("folder_mode") or "unconnected")
        latest_user = str(cur.get("active_user_alias") or latest_user or "").strip()
        cur_other = _extract_other_accounts_with_dir(cur)
        if cur_other:
            latest_other = cur_other
        cur_net = _extract_network_mounted_folders(cur)
        if cur_net:
            latest_net = cur_net
            if is_net_target and target_str not in latest_net:
                latest_net.append(target_str)
        if cur_mode in ("exact", "parent"):
            mount_dir = str(cur.get("mount_dir") or bind_root_str)
            return {
                "ok": True,
                "code": 0,
                "bound": True,
                "already_connected": False,
                "folder_mode": cur_mode,
                "mount_dir": mount_dir,
                "target_dir": target_str,
                "suggested_bind_root": bind_root_str,
                "bind_scope": bind_scope,
                "alternatives": alternatives,
                "active_user_alias": latest_user,
                "clipboard_copied": clipboard_copied,
                "other_accounts_with_dir": latest_other,
                "network_mounted_folders": latest_net,
                "network_mount_warning": net_warning,
                "other_account_hint": other_account_hint,
                "guidance_steps": guidance_steps,
                "polls": polls,
            }

    return {
        "ok": False,
        "code": 13,
        "error_code": "ERR_BIND_TIMEOUT",
        "error": f"等待在 Gemini.app 绑定目录超时（已等待 {wait_sec:.1f}s，轮询 {polls} 次）：{bind_root_str}",
        "bound": False,
        "already_connected": False,
        "folder_mode": "unconnected",
        "mount_dir": "",
        "target_dir": target_str,
        "suggested_bind_root": bind_root_str,
        "bind_scope": bind_scope,
        "alternatives": alternatives,
        "active_user_alias": latest_user,
        "clipboard_copied": clipboard_copied,
        "other_accounts_with_dir": latest_other,
        "network_mounted_folders": latest_net,
        "network_mount_warning": net_warning,
        "other_account_hint": other_account_hint,
        "guidance_steps": guidance_steps,
        "polls": polls,
    }
# 依据: 继承原默认等待上限; 实测: 常规任务 0.5-15 分钟完成; 未验证: 超大任务由调用方传 --timeout 覆盖
DEFAULT_TIMEOUT_MIN = 15.0
# 依据: 平衡结果落盘响应延迟与磁盘轮询开销; 实测: 2s 轮询 CPU 占用可忽略; 未验证: 15 并发下 2s 轮询无瓶颈
DEFAULT_POLL_SEC = 2.0
# 依据: 防止极小 --poll 参数引发忙等空转; 实测: 0.5s 足够快; 未验证: 无
MIN_POLL_SEC = 0.5
# 依据: 二次确认 result.md 写入已落盘,避免读到半截写缓冲; 实测: 0.3s 稳定; 未验证: 大文件刷盘耗时
DONE_RECHECK_DELAY_SEC = 0.3
# 依据: 等待 result.md 期间定期后台检查晚弹的备份上限提示卡片,兼顾响应速度与 AX 查询开销; 实测: 单次检查 <50ms 且非阻塞拿锁不卡并发派发; 未验证: 15 并发满载下最优检查间隔
BACKUP_CHECK_INTERVAL_SEC = 4.0
# 依据: 允许单元测试调低备份提示巡检间隔,防止极小值引发忙等; 实测: 0.2s 足够快; 未验证: 无
MIN_BACKUP_CHECK_INTERVAL_SEC = 0.2
# 依据: 每 60 秒用侧边栏 desc / 正文 stop_button 轻量检查本件会话是否仍在跑,2 分钟内发现提前结束且巡检成本低; 实测: 单次 AX 轻量查询 <50ms,无截屏无全量 dump; 未验证: 15 并发满载下最优巡检间隔
CONTINUE_CHECK_INTERVAL_SEC = 60.0
# 依据: 允许单元测试调低续跑巡检间隔,防止极小值引发忙等; 实测: 0.2s 足够快; 未验证: 无
MIN_CONTINUE_CHECK_INTERVAL_SEC = 0.2
# 依据: 同一对话无进展最多连续续跑 2 次,续 2 次仍无进展且无 DONE 按失败交回不死循环; 未验证: 超大批量任务是否需要放宽上限
MAX_CONTINUE_COUNT = 2
# 依据: 防止有进展但长期未写 DONE 时无限续跑刷屏，按 60 分钟任务每 5 分钟续跑 1 次估算总续跑硬上限 12 次
MAX_TOTAL_CONTINUE_COUNT = 12
# 依据: 任务书约定续跑连续发送失败 3 次即判定当前会话不可用，改开新对话重派一次，不再无限空转
MAX_CONTINUE_SEND_FAILS = 3
MAX_LIVE_CONV_CHECKS = 3  # 依据: 12-11 17:40 实测池里 73 个空闲对话逐个 conv-status(每个 10-35 秒)占着派发锁 30 分钟,堵住 10 件派发;找到 1 个健康的就停,最多查 3 个,都不行改开新对话
# 依据: 任务书约定续跑或派发连续发送失败后最多改开新对话重派 1 次，避免无限开新对话刷屏
MAX_REDISPATCH_NEW_CONV = 1
# 依据: 续跑达到上限仍未出现 DONE 的独立退出码,与原超时退出码 124 明确区分; 未验证: 上游调用方分流策略
EXIT_CODE_CONTINUE_EXHAUSTED = 16
# 依据: 紧接续跑耗尽退出码 16，独立标识对话停在「需要注意」(等人确认)超时的失败退出码
EXIT_CODE_NEEDS_ATTENTION = 17
# 依据: 任务书约定对话停在「需要注意」(等人确认)连续满 5 分钟(300 秒)自动失败交回，不再当成进行中干等 60 分钟超时
NEEDS_ATTENTION_FAIL_SEC = 300.0
# 依据: 允许单元测试通过环境变量调低需要注意失败阈值，防止 0 或负数误触发
MIN_NEEDS_ATTENTION_FAIL_SEC = 0.2
# 依据: brief 约定 conv_found:false 连续超过 10 分钟且任务目录 10 分钟无文件变动时记 app_state="lost"; 未验证: 上线后按实际丢失分布微调
CONV_LOST_THRESHOLD_SEC = 600.0
# 依据: 允许单元测试调低 lost 判定阈值,避免单测等待 10 分钟; 实测: 0.2s 足够快
MIN_CONV_LOST_THRESHOLD_SEC = 0.2
# 在任务目录写 .alive 心跳时间戳文件，供外部监控识别 App 仍在干活
ALIVE_FILENAME = ".alive"
# 依据: 紧接退出码 17，独立标识追问目标会话不健康（需要注意/在跑/找不到），提示调用方改用新派
EXIT_CODE_CONV_UNHEALTHY = 18
# 依据: App 已确认失联有独立退出码，沿用现有 18 后的空位。
EXIT_CODE_CONV_LOST = 19
# 依据: 外层 TERM 到 KILL 留 10 秒，给 AX 停止 6 秒并为归档留余量。
STOP_HELPER_TIMEOUT_SEC = 6
# 依据: 任务书约定最近 10 分钟(600 秒)内有心跳 .alive 更新或结果文件变大即判仍在产出
EXTEND_ACTIVE_WINDOW_SEC = 600.0
# 依据: 完工槽位默认立即回到空闲复用池（0 秒硬锁）避免反复触发 prepare-pool 弹窗抢焦点，并由 60 秒非阻塞软保护排序兜底紧接追问；可设 GEMINI_APP_RUN_RESERVE_SEC 覆写
RESERVE_SECONDS = 0
# 依据: 非阻塞软保护窗口（60s），完工槽位立即可复用且绝不触发 prepare-pool，但排序排在更老空闲槽位之后以保护紧随其后的 followup
SOFT_RESERVE_SECONDS = 60.0
# 依据: 超过 24 小时(86400 秒)的未来 reserved_until 视为脏时钟异常，由分类器惰性归零
MAX_RESERVE_AHEAD_SECONDS = 86400.0
# 依据: 2026-12-11 任务书定侧栏标题总长不超过 28 字，避免被侧栏截断
MAX_CONV_TITLE_CHARS = 28
# 依据: 侧栏改名仅做菜单定位与输入确认，10 秒超时足够且失败不拖慢派发
RENAME_HELPER_TIMEOUT_SEC = 10.0
# 侧栏编号取运行目录名生成的 4 位短号
APP_TAG_LEN = 4
# 依据: 任务书约定仍在产出时每次自动延长 30 分钟(1800 秒)
EXTEND_STEP_SEC = 1800.0
# 依据: 任务书约定自动延时最多延到原时限的 3 倍
MAX_TIMEOUT_MULTIPLIER = 3.0
# 依据: 允许单元测试调低延时步长与活跃窗口阈值，防止 0 或负数误触发
MIN_EXTEND_TEST_SEC = 0.05
# 依据: 单次 gemini-ax-helper 调用上限,防止 AX 卡死长期占锁;12-11 20:1x 实测 App 侧栏约 300 会话时 dump 7.8s、conv-status 25s,60s 派发大批超时 → 放到 150s
HELPER_CALL_TIMEOUT_SEC = 150.0
# 依据: 12-11 20:1x 实测 conv-status 单次 25s(侧栏约 300 会话),20s 上限让轮询件查不到会话、10 分钟后误记 lost → 放到 60s
HELPER_CONV_STATUS_TIMEOUT_SEC = 60.0
# 依据: 允许单元测试调低单次 helper 调用超时阈值，防止 0 或负数误触发
MIN_HELPER_CALL_TIMEOUT_SEC = 0.2
# 派发阶段整体上限 8 分钟(480 秒)，超时仍未拿到 conv_id 即放锁退 13
DISPATCH_TIMEOUT_SEC = 480.0
# 依据: 允许单元测试调低派发阶段整体超时阈值，防止 0 或负数误触发
MIN_DISPATCH_TIMEOUT_SEC = 0.2
# 依据: 非阻塞轮询 dispatch.lock 的重试间隔 0.1 秒，兼顾快速拿锁与低 CPU 占用
LOCK_POLL_INTERVAL_SEC = 0.1
# 依据: 12-11 FDE 报急 34 并发下轮询/停对话饿死；0 级高优专供 conv-status/stop-conv/dismiss-backup/release-lease 短动作插队
LOCK_PRIORITY_HIGH = 0
# 依据: 12-11 FDE 报急 34 并发下长动作排队；1 级低优用于 dispatch/continue-conv/steer-conv/conv-health 等，同级严格 FCFS
LOCK_PRIORITY_LOW = 1
# 依据: 排队票据轮询间隔 50ms，比原 0.2s 更快抢到释放空档且单进程 CPU < 0.1%
LOCK_QUEUE_POLL_SEC = 0.05
# 依据: 票据文件写入后留 0.5s 宽限再判死票，避免跨进程创建瞬间被误删
LOCK_TICKET_GRACE_SEC = 0.5
# 连续 300s(5 分钟) 均抢不到锁时记录本地告警；可用 GEMINI_APP_LOCK_BUSY_ALERT_SECS 覆盖
LOCK_BUSY_ALERT_SEC = 300.0
# 依据: 允许单元测试通过环境变量调低连续锁忙告警阈值，防止 0 或负数误触发
MIN_LOCK_BUSY_ALERT_SEC = 0.2
# 依据: 允许每挂载目录保留最多 8 个空闲对话（匹配多路并发调度需求），多余条目从 conv_pool.json 摘除，防止池膨胀或槽位饥饿
MAX_IDLE_CONVS_PER_MOUNT = 8
# 依据: 允许单元测试通过环境变量调整单挂载目录空闲上限，最小保留 1 个
MIN_IDLE_CONVS_PER_MOUNT = 1
# 依据: 保留最近 200 条 conv-status/dispatch 耗时记录（远大于 5 次判据窗口），控制滚动文件体积 <30KB
HELPER_METRICS_MAX_LINES = 200
# 依据: 超过 200 条时截断保留最新 100 条，避免每次写入都重写文件
HELPER_METRICS_KEEP_LINES = 100
# 依据: 取最近 5 次 conv-status 耗时求中位数，既过滤单次偶发抖动又能及时发现 App 变慢
SLOW_CONV_STATUS_WINDOW = 5
# 依据: 12-11 20:35 重启后实测 conv-status 正常约 3.1s，28h 卡顿期实测 25s；取 15.0s（正常约 5 倍、卡顿 60%）作为中位数慢阈值
SLOW_CONV_STATUS_MEDIAN_SEC = 15.0
# 依据: 12-11 20:1x 实测卡顿期派发 helper 150s 仍超时；连续 2 次 dispatch 超时说明 App AX 已卡死，立即重启恢复
SLOW_DISPATCH_TIMEOUT_STREAK = 2
# 依据: 两次自动重启间隔下限 30 分钟(1800s)；12-11 实测重启后正常可持续数小时，既防反复重启抖动又能在半小时内兜底再次卡死
APP_RESTART_COOLDOWN_SEC = 1800.0
# 依据: 允许单元测试通过环境变量调低重启冷却时间，防止 0 或负数误触发
MIN_APP_RESTART_COOLDOWN_SEC = 0.1
# 依据: 12-11 实测 Gemini App 连跑 28 小时(100800s)后 RSS 达 1GB、CPU 55-77% 且 AX 严重卡顿；取 20 小时(72000s，约 28h 的 71%)作为无 busy 会话时的预防性重启阈值
APP_MAX_UPTIME_SEC = 72000.0
# 依据: 允许单元测试通过环境变量调低运行时长阈值，防止 0 或负数误触发
MIN_APP_MAX_UPTIME_SEC = 0.1
# 依据: osascript quit 指令正常 <1s，预留 10s 防止 UI 阻塞超时
APP_QUIT_CMD_TIMEOUT_SEC = 10.0
# 依据: 12-11 实测 Gemini App RSS 1GB 时退出落盘需数秒，给足 20s 优雅退出窗口再兜底强杀
APP_QUIT_WAIT_SEC = 20.0
# 依据: SIGKILL 强杀后等待内核回收进程窗口 5s
APP_KILL_WAIT_SEC = 5.0
# 依据: Gemini.app 冷启动并渲染主窗口预留 30s 上限（ax_helper 冷启动 15s + 主窗口就绪缓冲）
APP_LAUNCH_WAIT_SEC = 30.0
# 依据: 重启期间等待进程退出与主窗口就绪的轮询间隔 0.5s，兼顾响应速度与低 CPU
APP_RESTART_POLL_SEC = 0.5
# 依据: 重启后探活(dump/conv-status)单次超时 20s，正常重启后实测 3.1s 内返回
APP_POST_RESTART_PROBE_TIMEOUT_SEC = 20.0
# 依据: brief 约定结果交回自检不合格时同会话最多自动追问 2 轮，仍不达标则降级为 partial 交回主线，避免无限循环
MAX_QUALITY_FOLLOWUPS = 2
# 依据: 统一交回五段式必填章节（与 Codex 交付规范对齐）
QUALITY_REQUIRED_SECTIONS = ("结果", "改动", "验证", "没做完", "要我接手")
# 依据: brief 约定首行含 [重] 或 [方案] 时切最强思考档，其余用默认档
MODEL_TIER_HEAVY_MARKERS = ("[重]", "[方案]")

# 退出码约定:
# 0   - 成功 (result.md 出现末行 DONE)
# 2   - 参数或文件错误
# 10  - 缺少 macOS 辅助功能权限
# 11  - Gemini.app 未安装或无法打开主窗口
# 12  - 无法新建任务或切换到任务模式
# 13  - 连接项目文件夹失败（或目标目录未在已连接父目录内）
# 14  - 写入提示词或发送失败
# 15  - 辅助程序编译/执行异常
# 16  - 对话提前停止，续跑达到上限仍未产出末行 DONE（与超时 124 区分）
# 17  - 对话停在「需要注意」(等人确认)持续超过阈值，自动失败交回
# 18  - 追问目标会话不健康（找不到/在跑/已被占用），提示改用新派
# 19  - 对话在侧栏持续找不到，且任务文件无动静
# 124 - 等待 result.md 末行 DONE 超时
# 130 - 用户中断 (SIGINT/SIGTERM)


def eprint(*args, **kwargs):
    try:
        print(*args, file=sys.stderr, **kwargs)
    except (BrokenPipeError, OSError):
        pass


def ensure_state_dirs():
    TASKS_DIR.mkdir(parents=True, exist_ok=True)


def _helper_matches_host_arch(binary: Path) -> bool:
    """Check whether a compiled Mach-O helper binary supports the current CPU arch."""
    host_arch = platform.machine()
    if not host_arch:
        return True
    lipo = shutil.which("lipo")
    if not lipo:
        return True
    try:
        res = subprocess.run([lipo, "-archs", str(binary)], capture_output=True, text=True, timeout=5)
        if res.returncode != 0:
            return False
        return host_arch in res.stdout.split()
    except Exception:
        return True


def _helper_is_quarantined(binary: Path) -> bool:
    """Return True if macOS Gatekeeper attached com.apple.quarantine to the binary."""
    xattr = shutil.which("xattr")
    if not xattr:
        return False
    try:
        res = subprocess.run([xattr, "-p", "com.apple.quarantine", str(binary)], capture_output=True, text=True, timeout=5)
        return res.returncode == 0
    except Exception:
        return False


def ensure_helper_binary() -> Path:
    if os.environ.get("GEMINI_APP_RUN_HELPER_BIN"):
        return HELPER_BIN
    need_build = not HELPER_BIN.exists()
    if not need_build and HELPER_SRC.exists():
        if HELPER_SRC.stat().st_mtime > HELPER_BIN.stat().st_mtime:
            need_build = True
        elif not _helper_matches_host_arch(HELPER_BIN):
            need_build = True
        elif _helper_is_quarantined(HELPER_BIN) and shutil.which("swiftc"):
            need_build = True
    if need_build:
        if not HELPER_SRC.exists():
            eprint(f"错误：找不到辅助程序源码 {HELPER_SRC}")
            sys.exit(15)
        swiftc = shutil.which("swiftc")
        if not swiftc:
            eprint(
                "错误：未检测到 swiftc，无法为当前 Mac 架构编译 gemini-ax-helper。\n"
                "请先安装 Xcode Command Line Tools：xcode-select --install"
            )
            sys.exit(15)
        eprint(f"正在为 {platform.machine()} 编译 macOS 辅助功能助手 gemini-ax-helper ...")
        tmp_bin = HELPER_BIN.with_name(f".gemini-ax-helper.tmp.{os.getpid()}")
        try:
            res = subprocess.run(
                [
                    swiftc,
                    "-O",
                    "-framework",
                    "Cocoa",
                    "-framework",
                    "ApplicationServices",
                    str(HELPER_SRC),
                    "-o",
                    str(tmp_bin),
                ],
                capture_output=True,
                text=True,
            )
            if res.returncode != 0:
                eprint(f"错误：编译 gemini-ax-helper 失败：\n{res.stderr.strip()}")
                sys.exit(15)
            os.chmod(tmp_bin, 0o755)
            os.replace(tmp_bin, HELPER_BIN)
        finally:
            if tmp_bin.exists():
                try:
                    tmp_bin.unlink()
                except OSError:
                    pass
    return HELPER_BIN


def get_helper_call_timeout_sec() -> float:
    raw = os.environ.get("GEMINI_APP_RUN_HELPER_TIMEOUT_SEC", "").strip()
    if raw:
        try:
            return max(MIN_HELPER_CALL_TIMEOUT_SEC, float(raw))
        except ValueError:
            pass
    return HELPER_CALL_TIMEOUT_SEC


def get_helper_conv_status_timeout_sec() -> float:
    raw = os.environ.get("GEMINI_APP_RUN_CONV_STATUS_TIMEOUT_SEC", "").strip()
    if raw:
        try:
            return max(MIN_HELPER_CALL_TIMEOUT_SEC, float(raw))
        except ValueError:
            pass
    return HELPER_CONV_STATUS_TIMEOUT_SEC


def get_dispatch_timeout_sec() -> float:
    raw = os.environ.get("GEMINI_APP_RUN_DISPATCH_TIMEOUT_SEC", "").strip()
    if raw:
        try:
            return max(MIN_DISPATCH_TIMEOUT_SEC, float(raw))
        except ValueError:
            pass
    return DISPATCH_TIMEOUT_SEC


def get_max_idle_convs_per_mount() -> int:
    for env_key in ("GEMINI_SUBAGENT_MAX_IDLE_CONVS_PER_MOUNT", "GEMINI_APP_RUN_MAX_IDLE_PER_MOUNT"):
        raw = os.environ.get(env_key, "").strip()
        if raw:
            try:
                return max(MIN_IDLE_CONVS_PER_MOUNT, int(raw))
            except ValueError:
                pass
    return MAX_IDLE_CONVS_PER_MOUNT


_TICKET_SEQ = itertools.count(1)
_HELD_LOCK_DEPTH = 0


def get_lock_busy_alert_sec() -> float:
    raw = os.environ.get("GEMINI_APP_LOCK_BUSY_ALERT_SECS", "").strip()
    if raw:
        try:
            return max(MIN_LOCK_BUSY_ALERT_SEC, float(raw))
        except ValueError:
            pass
    return LOCK_BUSY_ALERT_SEC


def record_local_alert(kind: str, text: str) -> bool:
    """将告警或重启记录追加到本地 alerts.jsonl 并输出到 stderr，不依赖外部消息系统。"""
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        entry = {
            "ts": datetime.datetime.now().isoformat(timespec="seconds"),
            "kind": kind,
            "text": text,
        }
        with (STATE_DIR / "alerts.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception:
        pass
    eprint(f"[gemini-app-run] {text}")
    return True


def record_lock_busy_alert(task_id: str, conv_id: str, busy_sec: float) -> bool:
    """连续抢不到派发锁超过阈值时，记录一次本地告警。"""
    mins = busy_sec / 60.0
    text = (
        f"Gemini App 派发锁拥堵｜任务：{task_id}｜会话：{conv_id or '(未知)'}｜"
        f"已连续 {mins:.1f} 分钟({int(busy_sec)}s) 抢不到 dispatch.lock，请排查是否卡死或并发过高"
    )
    return record_local_alert("lock_busy", text)


def record_app_restart_event(
    reason: str,
    before_timing: str,
    after_timing: str,
    resumed_count: int,
    total_busy: int,
) -> bool:
    """Gemini App 自动重启后记录本地恢复事件（原因、前后耗时、续跑数）。"""
    text = (
        f"Gemini App 自动重启恢复｜原因：{reason}｜"
        f"耗时：{before_timing} -> {after_timing}｜"
        f"续跑会话：{resumed_count}/{total_busy}"
    )
    return record_local_alert("app_restart", text)


def get_app_restart_cooldown_sec() -> float:
    raw = os.environ.get("GEMINI_APP_RESTART_COOLDOWN_SECS", "").strip()
    if raw:
        try:
            return max(MIN_APP_RESTART_COOLDOWN_SEC, float(raw))
        except ValueError:
            pass
    return APP_RESTART_COOLDOWN_SEC


def get_app_max_uptime_sec() -> float:
    raw = os.environ.get("GEMINI_APP_MAX_UPTIME_SECS", "").strip()
    if raw:
        try:
            return max(MIN_APP_MAX_UPTIME_SEC, float(raw))
        except ValueError:
            pass
    return APP_MAX_UPTIME_SEC


def is_auto_restart_enabled() -> bool:
    if os.environ.get("GEMINI_APP_RUN_DISABLE_AUTO_RESTART", "").strip() == "1":
        return False
    if os.environ.get("GEMINI_APP_RUN_ENABLE_AUTO_RESTART", "").strip() == "1":
        return True
    # 依据: 若测试替换了 GEMINI_APP_RUN_HELPER_BIN 且未显式开启，默认不触发真实 App 重启，避免误关宿主机 Gemini.app
    if os.environ.get("GEMINI_APP_RUN_HELPER_BIN", "").strip():
        return False
    return True


def record_helper_metric(subcmd: str, duration_sec: float, ok: bool, timeout: bool, code: int) -> None:
    """将 conv-status / dispatch 的调用耗时追加记入滚动文件 helper_metrics.jsonl。"""
    if subcmd not in ("conv-status", "dispatch"):
        return
    try:
        HELPER_METRICS_FILE.parent.mkdir(parents=True, exist_ok=True)
        entry = {
            "ts": round(time.time(), 4),
            "subcmd": subcmd,
            "duration_sec": round(max(0.0, float(duration_sec)), 4),
            "ok": bool(ok),
            "timeout": bool(timeout),
            "code": int(code),
        }
        with open(HELPER_METRICS_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        lines = HELPER_METRICS_FILE.read_text(encoding="utf-8").splitlines()
        if len(lines) > HELPER_METRICS_MAX_LINES:
            kept = "\n".join(lines[-HELPER_METRICS_KEEP_LINES:]) + "\n"
            tmp = HELPER_METRICS_FILE.with_suffix(".tmp")
            tmp.write_text(kept, encoding="utf-8")
            tmp.replace(HELPER_METRICS_FILE)
    except OSError:
        pass


def load_helper_metrics(since_ts: float = 0.0) -> list[dict]:
    """读取 helper_metrics.jsonl 中 since_ts 之后的记录。"""
    if not HELPER_METRICS_FILE.exists():
        return []
    out: list[dict] = []
    try:
        for line in HELPER_METRICS_FILE.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(item, dict):
                continue
            if float(item.get("ts") or 0.0) <= since_ts:
                continue
            out.append(item)
    except OSError:
        return []
    return out


def load_app_health_state() -> dict:
    if not APP_HEALTH_STATE_FILE.exists():
        return {}
    try:
        data = json.loads(APP_HEALTH_STATE_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return {}


def save_app_health_state(state: dict) -> None:
    try:
        APP_HEALTH_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = APP_HEALTH_STATE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(APP_HEALTH_STATE_FILE)
    except OSError:
        pass


def evaluate_app_slow(
    metrics: list[dict] | None = None,
    *,
    since_ts: float | None = None,
) -> tuple[bool, str, dict]:
    """根据最近 helper 调用耗时判定 Gemini App 是否变慢。
    判据：
    1) 最近 SLOW_CONV_STATUS_WINDOW(5) 次 conv-status 耗时中位数 > SLOW_CONV_STATUS_MEDIAN_SEC(15.0s)
    2) 连续 SLOW_DISPATCH_TIMEOUT_STREAK(2) 次 dispatch 超时
    """
    if metrics is None:
        if since_ts is None:
            since_ts = float(load_app_health_state().get("last_restart_ts") or 0.0)
        metrics = load_helper_metrics(since_ts=since_ts)

    cs_samples = [
        float(m.get("duration_sec") or 0.0)
        for m in metrics
        if m.get("subcmd") == "conv-status"
    ]
    recent_cs = cs_samples[-SLOW_CONV_STATUS_WINDOW:]
    cs_median = statistics.median(recent_cs) if recent_cs else 0.0

    if len(recent_cs) >= SLOW_CONV_STATUS_WINDOW and cs_median > SLOW_CONV_STATUS_MEDIAN_SEC:
        return (
            True,
            f"最近 {len(recent_cs)} 次 conv-status 中位数 {cs_median:.1f}s > {SLOW_CONV_STATUS_MEDIAN_SEC:.1f}s",
            {
                "reason_type": "conv_status_slow",
                "conv_status_median_sec": round(cs_median, 2),
                "sample_count": len(recent_cs),
            },
        )

    dp_samples = [m for m in metrics if m.get("subcmd") == "dispatch"]
    recent_dp = dp_samples[-SLOW_DISPATCH_TIMEOUT_STREAK:]
    if len(recent_dp) >= SLOW_DISPATCH_TIMEOUT_STREAK and all(bool(m.get("timeout")) for m in recent_dp):
        return (
            True,
            f"连续 {len(recent_dp)} 次 dispatch 超时",
            {
                "reason_type": "dispatch_timeout_streak",
                "timeout_streak": len(recent_dp),
                "conv_status_median_sec": round(cs_median, 2),
                "sample_count": len(recent_cs),
            },
        )

    return (
        False,
        "ok",
        {
            "conv_status_median_sec": round(cs_median, 2),
            "sample_count": len(recent_cs),
        },
    )


def parse_ps_etime_sec(etime_str: str) -> float:
    """解析 macOS `ps -o etime=` 输出（[[dd-]hh:]mm:ss）为秒数。"""
    s = (etime_str or "").strip()
    if not s:
        return 0.0
    days = 0
    if "-" in s:
        d_part, s = s.split("-", 1)
        try:
            days = int(d_part)
        except ValueError:
            return 0.0
    parts = s.split(":")
    try:
        nums = [int(p) for p in parts]
    except ValueError:
        return 0.0
    if len(nums) == 2:
        hours, mins, secs = 0, nums[0], nums[1]
    elif len(nums) == 3:
        hours, mins, secs = nums[0], nums[1], nums[2]
    else:
        return 0.0
    return float(days * 86400 + hours * 3600 + mins * 60 + secs)


def get_gemini_app_pids() -> list[tuple[int, float]]:
    """返回当前运行的 /Applications/Gemini.app/Contents/MacOS/Gemini 主进程列表 [(pid, uptime_sec)]。"""
    try:
        res = subprocess.run(
            ["ps", "-eo", "pid=,etime=,comm="],
            capture_output=True,
            text=True,
            timeout=5,  # 依据: ps 查询进程列表正常 <50ms，预留 5s 防止极端负载卡住
        )
        if res.returncode != 0:
            return []
    except Exception:
        return []
    out: list[tuple[int, float]] = []
    for line in res.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split(None, 2)
        if len(parts) < 3:
            continue
        pid_s, etime_s, comm = parts
        if comm.strip() == "/Applications/Gemini.app/Contents/MacOS/Gemini":
            try:
                pid = int(pid_s)
            except ValueError:
                continue
            out.append((pid, parse_ps_etime_sec(etime_s)))
    return out


def get_gemini_app_uptime_sec() -> float | None:
    procs = get_gemini_app_pids()
    if not procs:
        return None
    return max(up for _pid, up in procs)


def has_busy_pool_convs(pool: dict) -> bool:
    """检查池里是否有存活进程占用的 busy 会话。"""
    convs = pool.get("conversations") or {}
    for entry in convs.values():
        if not isinstance(entry, dict):
            continue
        if entry.get("status") == "busy":
            bpid = int(entry.get("busy_pid") or 0)
            if pid_alive(bpid):
                return True
    return False


def restart_gemini_app_process(probe_conv_id: str = "") -> tuple[bool, str, float]:
    """执行 Gemini App 重启：osascript quit -> 等退出 -> open -g -j -a Gemini -> 等主窗口就绪。
    返回 (ok, after_timing_str, elapsed_sec)。
    """
    t0 = time.monotonic()
    try:
        subprocess.run(
            ["osascript", "-e", 'tell application "Gemini" to quit'],
            capture_output=True,
            text=True,
            timeout=APP_QUIT_CMD_TIMEOUT_SEC,
        )
    except Exception as exc:
        eprint(f"[gemini-app-run] 警告：osascript quit Gemini 异常：{exc}")

    quit_deadline = time.monotonic() + APP_QUIT_WAIT_SEC
    while time.monotonic() < quit_deadline:
        if not get_gemini_app_pids():
            break
        time.sleep(APP_RESTART_POLL_SEC)

    remaining_pids = get_gemini_app_pids()
    if remaining_pids:
        for pid, _up in remaining_pids:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        kill_deadline = time.monotonic() + APP_KILL_WAIT_SEC
        while time.monotonic() < kill_deadline:
            if not get_gemini_app_pids():
                break
            time.sleep(APP_RESTART_POLL_SEC)

    try:
        subprocess.run(
            ["open", "-g", "-j", "-a", "/Applications/Gemini.app"],
            capture_output=True,
            text=True,
            timeout=APP_QUIT_CMD_TIMEOUT_SEC,
        )
    except Exception as exc:
        elapsed = max(0.0, time.monotonic() - t0)
        return False, f"启动失败({exc})", elapsed

    launch_deadline = time.monotonic() + APP_LAUNCH_WAIT_SEC
    window_ready = False
    probe_sec = 0.0  # 依据: 探活耗时初值置 0，随后由单调时钟差值覆写
    probe_name = "dump"
    while time.monotonic() < launch_deadline:
        if get_gemini_app_pids():
            p0 = time.monotonic()
            d_code, d_data = run_helper_json(["dump"], timeout_sec=APP_POST_RESTART_PROBE_TIMEOUT_SEC)
            probe_sec = max(0.0, time.monotonic() - p0)
            if d_code == 0 and d_data.get("ok"):
                window_ready = True
                break
        time.sleep(APP_RESTART_POLL_SEC)

    if window_ready and probe_conv_id:
        p0 = time.monotonic()
        c_code, c_data = run_helper_json(
            ["conv-status", "--conv-id", probe_conv_id],
            timeout_sec=APP_POST_RESTART_PROBE_TIMEOUT_SEC,
        )
        cs_sec = max(0.0, time.monotonic() - p0)
        if c_code == 0 and c_data.get("ok"):
            probe_name = "conv-status"
            probe_sec = cs_sec

    elapsed = max(0.0, time.monotonic() - t0)
    if not window_ready:
        return False, f"主窗口未就绪(重启耗时 {elapsed:.1f}s)", elapsed
    return True, f"重启后 {probe_name} {probe_sec:.1f}s（总重启耗时 {elapsed:.1f}s）", elapsed


def _project_dir_for_task(task_id: str, fallback_mount: str) -> Path:
    if task_id:
        sf = TASKS_DIR / f"{task_id}.json"
        if sf.exists():
            try:
                st = json.loads(sf.read_text(encoding="utf-8"))
                pdir = st.get("project_dir") or ""
                if pdir:
                    return Path(pdir)
            except Exception:
                pass
    return Path(fallback_mount or ".")


def resume_busy_conversations_locked(pool: dict) -> tuple[int, int]:
    """重启后对池里状态为 busy 的会话逐个触发续跑。返回 (成功续跑数, 总 busy 数)。"""
    convs = pool.get("conversations") or {}
    busy_items: list[tuple[str, dict]] = []
    for cid, entry in convs.items():
        if not isinstance(entry, dict):
            continue
        if entry.get("status") == "busy" and pid_alive(int(entry.get("busy_pid") or 0)):
            busy_items.append((cid, entry))

    resumed = 0
    for cid, entry in busy_items:
        mount_dir = str(entry.get("mount_dir") or "")
        task_id = str(entry.get("task_id") or "")
        project_dir = _project_dir_for_task(task_id, mount_dir)
        cont_prompt = build_continue_prompt(project_dir, mount_dir or str(project_dir), task_id)
        c_code, c_data = continue_conv_locked(cid, mount_dir or str(project_dir), cont_prompt)
        if c_code == 0 and c_data.get("ok") and (c_data.get("continued") or c_data.get("in_progress")):
            resumed += 1
            eprint(f"[gemini-app-run] App 重启后已触发会话 {cid}（任务 {task_id or '未知'}）续跑。")
        else:
            eprint(
                f"[gemini-app-run] 警告：App 重启后触发会话 {cid} 续跑未确认成功："
                f"{c_data.get('error') or c_code}"
            )
    return resumed, len(busy_items)


def should_attempt_auto_restart(now_ts: float | None = None) -> bool:
    """无锁快速预判当前是否满足慢阈值且已过冷却期，避免轮询循环无谓抢锁。"""
    if not is_auto_restart_enabled():
        return False
    now = time.time() if now_ts is None else now_ts
    health = load_app_health_state()
    last_ts = float(health.get("last_restart_ts") or 0.0)
    if last_ts > 0.0 and (now - last_ts) < get_app_restart_cooldown_sec():
        return False
    is_slow, _reason, _details = evaluate_app_slow(since_ts=last_ts)
    return is_slow


def maybe_auto_restart_gemini_app_locked(
    pool: dict,
    *,
    trigger: str = "dispatch",
    now_ts: float | None = None,
) -> tuple[bool, dict]:
    """在持有 dispatch.lock 时检查 App 健康度并按需执行自动重启恢复。
    触发条件（冷却期外）：
    1) evaluate_app_slow() 命中（无论是否有 busy 会话，重启后会自动续跑 busy 会话）
    2) App 进程运行时长超过 APP_MAX_UPTIME_SEC 且当前无 busy 会话（主动预防）
    """
    if not is_auto_restart_enabled():
        return False, {"skipped": "disabled"}

    now = time.time() if now_ts is None else now_ts
    health = load_app_health_state()
    last_ts = float(health.get("last_restart_ts") or 0.0)
    cooldown = get_app_restart_cooldown_sec()
    if last_ts > 0.0 and (now - last_ts) < cooldown:
        return False, {"skipped": "cooldown", "remaining_sec": round(cooldown - (now - last_ts), 1)}

    is_slow, slow_reason, details = evaluate_app_slow(since_ts=last_ts)
    reason = ""
    before_timing = ""
    if is_slow:
        reason = slow_reason
        if details.get("reason_type") == "conv_status_slow":
            before_timing = f"conv-status 中位数 {details['conv_status_median_sec']:.1f}s"
        else:
            before_timing = f"连续 {details.get('timeout_streak', SLOW_DISPATCH_TIMEOUT_STREAK)} 次 dispatch 超时"
    else:
        uptime_sec = get_gemini_app_uptime_sec()
        max_uptime = get_app_max_uptime_sec()
        if uptime_sec is not None and uptime_sec >= max_uptime and not has_busy_pool_convs(pool):
            reason = f"主动预防：App 已连续运行 {fmt_duration(uptime_sec)}（超过 {fmt_duration(max_uptime)}）且无 busy 会话"
            cs_med = details.get("conv_status_median_sec")
            cs_cnt = int(details.get("sample_count") or 0)
            cs_note = f"conv-status 中位数 {cs_med:.1f}s" if cs_cnt > 0 else "无近期样本"
            before_timing = f"运行时长 {fmt_duration(uptime_sec)}（{cs_note}）"
        else:
            return False, {"skipped": "healthy"}

    busy_cids = [
        cid for cid, entry in (pool.get("conversations") or {}).items()
        if isinstance(entry, dict) and entry.get("status") == "busy" and pid_alive(int(entry.get("busy_pid") or 0))
    ]
    probe_cid = busy_cids[0] if busy_cids else ""
    eprint(f"[gemini-app-run] 触发 Gemini App 自动重启（入口={trigger}）：{reason}")
    ok, after_timing, elapsed = restart_gemini_app_process(probe_conv_id=probe_cid)

    restart_ts = time.time()
    health["last_restart_ts"] = round(restart_ts, 4)
    health["last_restart_at"] = datetime.datetime.fromtimestamp(restart_ts).isoformat(timespec="seconds")
    health["last_restart_reason"] = reason
    health["last_restart_ok"] = bool(ok)
    health["restart_count"] = int(health.get("restart_count") or 0) + 1
    save_app_health_state(health)

    resumed_count, total_busy = (0, len(busy_cids))
    if ok and busy_cids:
        resumed_count, total_busy = resume_busy_conversations_locked(pool)

    record_app_restart_event(
        reason=reason,
        before_timing=before_timing,
        after_timing=after_timing,
        resumed_count=resumed_count,
        total_busy=total_busy,
    )
    return ok, {
        "restarted": ok,
        "reason": reason,
        "before_timing": before_timing,
        "after_timing": after_timing,
        "elapsed_sec": round(elapsed, 2),
        "resumed_count": resumed_count,
        "total_busy": total_busy,
    }


def record_lock_hold(action: str, priority: int, wait_sec: float, hold_sec: float) -> None:
    """将每次持锁等待与持有时长追加记入 lock_hold.jsonl，便于排障与分布统计。"""
    try:
        LOCK_HOLD_LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        entry = {
            "ts": round(time.time(), 4),
            "pid": os.getpid(),
            "action": action,
            "priority": priority,
            "wait_sec": round(wait_sec, 4),
            "hold_sec": round(hold_sec, 4),
        }
        with open(LOCK_HOLD_LOG_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError:
        pass


def _parse_ticket_pid(ticket_name: str) -> int:
    if not ticket_name.endswith(".ticket"):
        return 0
    parts = ticket_name[:-7].split("_")
    if len(parts) < 4:
        return 0
    try:
        return int(parts[2])
    except ValueError:
        return 0


def _list_live_tickets(now_ts: float) -> list[Path]:
    """返回按优先级+入队时间排序的存活排队票据，并清理已死进程的残留票据。"""
    if not LOCK_QUEUE_DIR.exists():
        return []
    live: list[Path] = []
    try:
        candidates = sorted(LOCK_QUEUE_DIR.glob("*.ticket"), key=lambda p: p.name)
    except OSError:
        return []
    for p in candidates:
        t_pid = _parse_ticket_pid(p.name)
        if t_pid > 0 and not pid_alive(t_pid):
            try:
                st = p.stat()
                if (now_ts - st.st_mtime) >= LOCK_TICKET_GRACE_SEC:
                    p.unlink(missing_ok=True)
                    continue
            except OSError:
                continue
        live.append(p)
    return live


def has_high_priority_waiting() -> bool:
    """判断当前是否有高优短动作（0 级）正在排队等待 dispatch.lock。"""
    now_ts = time.time()
    prefix = f"{LOCK_PRIORITY_HIGH}_"
    for p in _list_live_tickets(now_ts):
        if p.name.startswith(prefix):
            t_pid = _parse_ticket_pid(p.name)
            if t_pid != os.getpid():
                return True
    return False


@contextlib.contextmanager
def fair_lock(
    action: str,
    priority: int = LOCK_PRIORITY_LOW,
    *,
    deadline_ts: float | None = None,
    wait_sec: float | None = None,
):
    """两级优先级 + 先来先服务(FCFS)排队锁，底层仍由 dispatch.lock 互斥并记录每次持锁时长。"""
    global _HELD_LOCK_DEPTH
    ensure_state_dirs()
    LOCK_QUEUE_DIR.mkdir(parents=True, exist_ok=True)
    # 依据: 若同进程在持锁期间收到 SIGTERM/SIGINT 触发信号处理器内的 stop_active_conversation/release_pool_lease，
    # 必须直接重入复用已持有的锁，否则会在自身持锁帧上自我死锁直到 STOP_LOCK_WAIT_SEC 超时。
    if _HELD_LOCK_DEPTH > 0:
        _HELD_LOCK_DEPTH += 1
        t0 = time.time()
        try:
            yield True
        finally:
            _HELD_LOCK_DEPTH -= 1
            record_lock_hold(action=action, priority=priority, wait_sec=0.0, hold_sec=max(0.0, time.time() - t0))  # 依据: 同进程重入直接复用已持有的锁，等待时间为 0
        return

    if deadline_ts is None and wait_sec is not None:
        deadline_ts = time.time() + max(0.0, float(wait_sec))

    # 纯非阻塞模式（如后台顺手点备份提示）：仅当队列为空且 flock 立即可得时拿锁
    if wait_sec == 0.0:
        with open(LOCK_FILE, "a+") as lf:
            if _list_live_tickets(time.time()):
                yield False
                return
            try:
                if fcntl is not None:
                    fcntl.flock(lf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield False
                return
            acquired_ts = time.time()
            _HELD_LOCK_DEPTH += 1
            try:
                yield True
            finally:
                _HELD_LOCK_DEPTH -= 1
                hold_sec = max(0.0, time.time() - acquired_ts)
                try:
                    if fcntl is not None:
                        fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
                record_lock_hold(action=action, priority=priority, wait_sec=0.0, hold_sec=hold_sec)  # 依据: 非阻塞模式不排队等待，wait_sec 恒为 0
        return

    seq = next(_TICKET_SEQ)
    enqueue_ts = time.time()
    ticket_name = f"{priority}_{time.time_ns():019d}_{os.getpid()}_{seq:06d}.ticket"
    ticket_path = LOCK_QUEUE_DIR / ticket_name
    tmp_ticket = LOCK_QUEUE_DIR / f".{ticket_name}.{os.getpid()}.tmp"
    try:
        tmp_ticket.write_text(f"{os.getpid()} {action}\n", encoding="utf-8")
        os.replace(tmp_ticket, ticket_path)
    except OSError:
        tmp_ticket.unlink(missing_ok=True)
        # 退化到直接写 ticket
        try:
            ticket_path.write_text(f"{os.getpid()} {action}\n", encoding="utf-8")
        except OSError:
            pass

    acquired = False
    acquired_ts = 0.0
    wait_actual = 0.0  # 依据: 实际等锁耗时初值为 0
    try:
        with open(LOCK_FILE, "a+") as lf:
            while True:
                now_ts = time.time()
                live = _list_live_tickets(now_ts)
                is_head = (not live) or (live[0].name == ticket_name) or (ticket_path not in live)
                if is_head:
                    try:
                        if fcntl is not None:
                            fcntl.flock(lf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                        acquired = True
                        acquired_ts = time.time()
                        wait_actual = max(0.0, acquired_ts - enqueue_ts)
                        break
                    except BlockingIOError:
                        pass
                if deadline_ts is not None:
                    remaining = deadline_ts - time.time()
                    if remaining <= 0:
                        yield False
                        return
                    time.sleep(min(LOCK_QUEUE_POLL_SEC, remaining))
                else:
                    time.sleep(LOCK_QUEUE_POLL_SEC)
            _HELD_LOCK_DEPTH += 1
            try:
                yield True
            finally:
                _HELD_LOCK_DEPTH -= 1
                hold_sec = max(0.0, time.time() - acquired_ts)
                try:
                    if fcntl is not None:
                        fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
                record_lock_hold(action=action, priority=priority, wait_sec=wait_actual, hold_sec=hold_sec)
    finally:
        try:
            ticket_path.unlink(missing_ok=True)
        except OSError:
            pass


def acquire_dispatch_lock(lf, deadline_ts: float) -> bool:
    """带截止时间的非阻塞轮询获取 dispatch.lock，超时返回 False，避免长期卡在 dispatching。"""
    while True:
        try:
            if fcntl is not None:
                fcntl.flock(lf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            remaining = deadline_ts - time.time()
            if remaining <= 0:
                return False
            time.sleep(min(LOCK_POLL_INTERVAL_SEC, remaining))


def run_helper_json(args: list[str], timeout_sec: float | None = None) -> tuple[int, dict]:
    helper = ensure_helper_binary()
    if timeout_sec is not None:
        effective_timeout = max(MIN_HELPER_CALL_TIMEOUT_SEC, float(timeout_sec))
    elif args and args[0] == "conv-status":
        effective_timeout = get_helper_conv_status_timeout_sec()
    else:
        effective_timeout = get_helper_call_timeout_sec()
    subcmd = args[0] if args else "helper"
    t0 = time.monotonic()
    try:
        res = subprocess.run([str(helper)] + args, capture_output=True, text=True, timeout=effective_timeout)
    except subprocess.TimeoutExpired:
        elapsed = max(0.0, time.monotonic() - t0)
        record_helper_metric(subcmd=subcmd, duration_sec=elapsed, ok=False, timeout=True, code=13)
        return 13, {
            "ok": False,
            "code": 13,
            "timeout": True,
            "error": f"gemini-ax-helper {subcmd} 超时（超过 {effective_timeout:.1f}s）",
        }
    elapsed = max(0.0, time.monotonic() - t0)
    raw = res.stdout.strip()
    data = {}
    if raw:
        for line in reversed(raw.splitlines()):
            line = line.strip()
            if line.startswith("{") and line.endswith("}"):
                try:
                    data = json.loads(line)
                    break
                except json.JSONDecodeError:
                    pass
    if not data:
        data = {
            "ok": res.returncode == 0,
            "code": res.returncode,
            "error": res.stderr.strip() or raw or f"gemini-ax-helper 异常退出（退出码 {res.returncode}）",
        }
    record_helper_metric(
        subcmd=subcmd,
        duration_sec=elapsed,
        ok=(res.returncode == 0 and bool(data.get("ok"))),
        timeout=bool(data.get("timeout")),
        code=res.returncode,
    )
    return res.returncode, data


def create_task_dir(project_dir: Path) -> tuple[str, Path]:
    """原子创建 .gemini-task/<task_id> 目录，避免同秒并发触发 FileExistsError。"""
    base = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    task_root = project_dir / ".gemini-task"
    task_root.mkdir(parents=True, exist_ok=True)
    candidate = base
    idx = 1
    while True:
        task_dir = task_root / candidate
        try:
            task_dir.mkdir(parents=False, exist_ok=False)
            return candidate, task_dir
        except FileExistsError:
            candidate = f"{base}-{idx:02d}"
            idx += 1


def build_prompt(
    project_dir: Path,
    mount_dir: str,
    task_id: str,
    task_title: str = "",
    is_reused_slot: bool = False,
) -> str:
    """根据实际挂载根目录生成给 Gemini 的开场词（绝不弹窗或抢占鼠标）。

    - 新建对话（is_reused_slot=False）：首行带「任务主题：<标题>」，由 Gemini 原生自动命名；
    - 复用槽位（is_reused_slot=True）：首行带「[TASK <task_id> | <标题>]」（无标题时为「[TASK <task_id>]」），
      标清同一复用会话内各次任务边界；
    - 若挂载根目录就是 project_dir，保持原有短格式开头，并补充挂载路径与分批落盘指令；
    - 若挂载的是已预连父目录（如 ~/work 或 ~/Projects），用相对路径精确指向子目录的 .gemini-task，
      同时明确限定工作目录，避免误改父目录内其他项目。
    """
    proj_canon = os.path.realpath(str(project_dir))
    mount_canon = os.path.realpath(mount_dir) if mount_dir else proj_canon
    clean_title = " ".join(str(task_title or "").split()).strip()[:MAX_CONV_TITLE_CHARS]
    if is_reused_slot:
        title_prefix = f"[TASK {task_id} | {clean_title}]\n" if clean_title else f"[TASK {task_id}]\n"
    else:
        title_prefix = f"任务主题：{clean_title}\n" if clean_title else ""
    if mount_canon == proj_canon:
        return (
            f"{title_prefix}"
            f"读 .gemini-task/{task_id}/brief.md 照做（工作目录 {proj_canon}），"
            f"分批写同目录 result.md，每做完一项追加，全部做完最后一行写 DONE；"
            f"回合要结束前先写当前进度（未全部完成不要写 DONE）。"
            f"（独立新任务：忽略本对话此前所有历史消息，仅按本次 brief.md 执行）"
        )
    rel_dir = os.path.relpath(proj_canon, mount_canon)
    rel_task = f"{rel_dir}/.gemini-task/{task_id}"
    return (
        f"{title_prefix}"
        f"项目工作目录是 {rel_dir}（绝对路径 {proj_canon}），仅在该目录内读写。"
        f"读 {rel_task}/brief.md 照做，分批写同目录 {rel_task}/result.md，"
        f"每做完一项追加，全部做完最后一行写 DONE；回合要结束前先写当前进度（未全部完成不要写 DONE）。"
        f"（独立新任务：忽略本对话此前所有历史消息，仅按本次 brief.md 执行）"
    )


def build_continue_prompt(project_dir: Path, mount_dir: str, task_id: str) -> str:
    """生成同会话续跑提示词。"""
    proj_canon = os.path.realpath(str(project_dir))
    mount_canon = os.path.realpath(mount_dir) if mount_dir else proj_canon
    if mount_canon == proj_canon:
        return (
            f"继续按 .gemini-task/{task_id}/brief.md 做完剩下的项，"
            f"接着往 result.md 追加，全部做完最后一行写 DONE。"
        )
    rel_dir = os.path.relpath(proj_canon, mount_canon)
    rel_task = f"{rel_dir}/.gemini-task/{task_id}"
    return (
        f"继续按 {rel_task}/brief.md 做完剩下的项，"
        f"接着往 {rel_task}/result.md 追加，全部做完最后一行写 DONE。"
    )


def build_followup_prompt(project_dir: Path, mount_dir: str, task_id: str) -> str:
    """生成同一对话追问的提示词（保留本对话上下文，结果写入新任务目录的 result.md）。"""
    proj_canon = os.path.realpath(str(project_dir))
    mount_canon = os.path.realpath(mount_dir) if mount_dir else proj_canon
    if mount_canon == proj_canon:
        return (
            f"【追问】沿用本对话上下文，读 .gemini-task/{task_id}/brief.md 照做（工作目录 {proj_canon}），"
            f"把本次追问的结果分批写进新的 .gemini-task/{task_id}/result.md，"
            f"全部做完最后一行单独写 DONE；回合要结束前先写当前进度（未全部完成不要写 DONE）。"
        )
    rel_dir = os.path.relpath(proj_canon, mount_canon)
    rel_task = f"{rel_dir}/.gemini-task/{task_id}"
    return (
        f"【追问】沿用本对话上下文，项目工作目录是 {rel_dir}（绝对路径 {proj_canon}），仅在该目录内读写。"
        f"读 {rel_task}/brief.md 照做，把本次追问的结果分批写进新的 {rel_task}/result.md，"
        f"全部做完最后一行单独写 DONE；回合要结束前先写当前进度（未全部完成不要写 DONE）。"
    )


def build_steer_prompt(project_dir: Path, mount_dir: str, task_id: str, steer_msg: str) -> str:
    """生成中途打断改派的提示词。"""
    proj_canon = os.path.realpath(str(project_dir))
    mount_canon = os.path.realpath(mount_dir) if mount_dir else proj_canon
    result_abs = f"{proj_canon}/.gemini-task/{task_id}/result.md"
    if mount_canon == proj_canon:
        rel_result = f".gemini-task/{task_id}/result.md"
    else:
        rel_result = f"{os.path.relpath(proj_canon, mount_canon)}/.gemini-task/{task_id}/result.md"
    return (
        f"停下手上的,改做:\n{steer_msg}\n\n"
        f"请按新指令继续执行，把最终结果写进 {rel_result}（绝对路径 {result_abs}），全部做完最后一行单独写 DONE。"
    )


def check_result_done(result_path: Path) -> tuple[bool, str]:
    """检查 result.md 是否存在且最后一条非空行为 DONE。"""
    if not result_path.exists() or not result_path.is_file():
        return False, "result.md 尚未生成"
    try:
        text = result_path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return False, f"读取 result.md 失败：{exc}"
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines:
        return False, "result.md 已创建但内容为空"
    last = lines[-1]
    cleaned = last.strip("`*_ \t\r")
    if cleaned == "DONE":
        return True, "DONE"
    return False, f"result.md 已生成但尚未写完（当前末行：{last[:60]}）"


def detect_brief_model_tier(brief_path: Path) -> str:
    """根据任务书首行是否含 [重] 或 [方案] 决定期望档位：strongest 或 default。"""
    env_first = os.environ.get("GEMINI_APP_BRIEF_FIRST_LINE", "").strip()
    candidates = []
    if env_first:
        candidates.append(env_first)
    try:
        text = brief_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        text = ""
    for ln in text.splitlines():
        s = ln.strip()
        if s:
            candidates.append(s)
            break
    lines = text.splitlines()
    for idx, ln in enumerate(lines):
        if ln.strip() in ("---", "## 任务书", "## 任务"):
            for nxt in lines[idx + 1:]:
                if nxt.strip():
                    candidates.append(nxt.strip())
                    break
    for c in candidates:
        if any(m in c for m in MODEL_TIER_HEAVY_MARKERS):
            return "strongest"
    return "default"


def probe_model_tier() -> dict:
    """只读探测 Gemini.app 当前模型/思考档位；若 AX 不可读则返回 model_readable=False，绝不猜测。"""
    code, data = run_helper_json(["read-model"], timeout_sec=min(5.0, get_helper_call_timeout_sec()))
    if code == 0 and data.get("ok"):
        return {
            "model_readable": bool(data.get("model_readable", False)),
            "model_tier": str(data.get("model_tier") or ""),
            "message": str(data.get("message") or ""),
        }
    return {
        "model_readable": False,
        "model_tier": "",
        "message": str(data.get("error") or f"read-model 不可读（退出码 {code}）"),
    }


def _should_enable_quality_gate(args, brief_path: Path) -> bool:
    env_val = os.environ.get("GEMINI_APP_QUALITY_GATE", "").strip().lower()
    if getattr(args, "quality_gate", False) or env_val in ("1", "true", "yes", "on"):
        return True
    if env_val in ("0", "false", "no", "off"):
        return False
    try:
        text = brief_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return "状态: ok|partial|blocked" in text


def check_result_quality(result_path: Path, brief_path: Path, project_dir: Path) -> tuple[bool, list[str]]:
    """机检 result.md：首行状态、五段式章节、以及任务书「怎么算过」中可机检的文件存在性与数字验证证据。"""
    issues: list[str] = []
    try:
        text = result_path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return False, [f"无法读取 result.md：{exc}"]
    non_empty = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not non_empty:
        return False, ["result.md 内容为空"]
    first_line = non_empty[0]
    if not re.match(r"^(?:[#>*\-\s]*)状态\s*[:：]\s*(ok|partial|blocked|完成|部分完成|停下|关卡|没做成)\b", first_line, re.IGNORECASE):
        issues.append(f"首行缺少规范状态（需为「状态: ok|partial|blocked」，当前首行：{first_line[:50]}）")
    missing_sections = []
    for sec in QUALITY_REQUIRED_SECTIONS:
        if not re.search(rf"(?m)^\s*(?:#{{1,4}}\s*|\*\*|[-*]\s*)?{re.escape(sec)}(?:\*\*|\s*[:：]|\s*$)", text):
            missing_sections.append(sec)
    if missing_sections:
        issues.append(f"缺少五段式章节：{'、'.join(missing_sections)}")

    try:
        brief_text = brief_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        brief_text = ""
    if brief_text:
        m = re.search(r"(?ms)^##\s*(?:怎么算过|验收标准|验收)\s*$(.*?)(?:^##\s+|\Z)", brief_text)
        if m:
            criteria = m.group(1)
            file_candidates = re.findall(r"`([A-Za-z0-9_./-]+\.(?:txt|diff|json|csv|md|py|sh|swift|yaml|yml|toml))`", criteria)
            checked_files: set[str] = set()
            for rel in file_candidates:
                if rel in checked_files or rel.startswith("/") or ".." in rel or "*" in rel:
                    continue
                base_name = os.path.basename(rel)
                if base_name in ("brief.md", "result.md"):
                    continue
                checked_files.add(rel)
                if not (project_dir / rel).exists():
                    issues.append(f"验收要求的文件不存在：{rel}")
            if re.search(r"(测试|单测|pytest|test|通过)", criteria, re.IGNORECASE):
                ver_m = re.search(r"(?ms)^\s*(?:#{1,4}}\s*|\*\*|[-*]\s*)?验证(?:\*\*|\s*[:：]|\s*$)(.*?)(?:^\s*(?:#{1,4}\s*|\*\*|[-*]\s*)?(?:没做完|要我接手)(?:\*\*|\s*[:：]|\s*$)|\Z)", text)
                ver_body = ver_m.group(1) if ver_m else text
                if not re.search(r"\d+", ver_body):
                    issues.append("「验证」段缺少具体数字/命令验证证据")
    return len(issues) == 0, issues


def strip_trailing_done(result_path: Path) -> None:
    """去掉 result.md 末行 DONE，便于同会话追问补全后再由模型写回 DONE。"""
    try:
        lines = result_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return
    while lines and not lines[-1].strip():
        lines.pop()
    if lines and lines[-1].strip().strip("`*_ \t\r") == "DONE":
        lines.pop()
    try:
        result_path.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
    except OSError:
        pass


def build_quality_followup_prompt(project_dir: Path, mount_dir: str, task_id: str, issues: list[str], round_idx: int) -> str:
    """生成交回自检不合格时的同会话追问词。"""
    proj_canon = os.path.realpath(str(project_dir))
    mount_canon = os.path.realpath(mount_dir) if mount_dir else proj_canon
    rel_result = f".gemini-task/{task_id}/result.md" if mount_canon == proj_canon else f"{os.path.relpath(proj_canon, mount_canon)}/.gemini-task/{task_id}/result.md"
    bullet_issues = "；".join(issues)
    return (
        f"【交回自检未过·第 {round_idx}/{MAX_QUALITY_FOLLOWUPS} 轮追问】"
        f"请对照 brief.md 修复以下缺失项：{bullet_issues}。"
        f"请更新 {rel_result}（首行必须为「状态: ok|partial|blocked」，含「结果 / 改动 / 验证 / 没做完 / 要我接手」五段），"
        f"补全后最后一行单独写 DONE。"
    )


def downgrade_result_to_partial(result_path: Path, issues: list[str]) -> None:
    """追问达到上限仍不合格时，把 result.md 首行降级为「状态: partial」并注明未过项。"""
    try:
        text = result_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return
    lines = text.splitlines()
    while lines and not lines[-1].strip():
        lines.pop()
    has_done = bool(lines and lines[-1].strip().strip("`*_ \t\r") == "DONE")
    if has_done:
        lines.pop()
    first_idx = next((i for i, ln in enumerate(lines) if ln.strip()), None)
    if first_idx is not None and re.match(r"^(?:[#>*\-\s]*)状态\s*[:：]", lines[first_idx].strip()):
        lines[first_idx] = "状态: partial"
    else:
        lines.insert(0, "状态: partial")
    lines.append("")
    lines.append(f"[自动自检降级] 追问 {MAX_QUALITY_FOLLOWUPS} 轮后仍未满足：{'；'.join(issues)}")
    lines.append("DONE")
    try:
        result_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    except OSError:
        pass


def save_state(state_file: Path, state: dict):
    tmp = state_file.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(state_file)


def load_pool() -> dict:
    if not POOL_FILE.exists():
        return {"conversations": {}}
    try:
        data = json.loads(POOL_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("conversations"), dict):
            return data
    except Exception:
        pass
    return {"conversations": {}}


def get_reserve_sec() -> float:
    raw = os.environ.get("GEMINI_APP_RUN_RESERVE_SEC", "").strip()
    if raw:
        try:
            return max(0.0, float(raw))
        except ValueError:
            pass
    return float(RESERVE_SECONDS)


def format_conv_title(line: str, brief_short: str, app_tag: str) -> str:
    """构造侧栏标题「<线名>·<件名短>·#<4位编号>」，总长严格不超过 MAX_CONV_TITLE_CHARS(28)。"""
    clean_line = " ".join(str(line or "").split()).strip() or "默认"
    clean_brief = " ".join(str(brief_short or "").split()).strip() or "任务"
    clean_tag = "".join(ch for ch in str(app_tag or "") if ch.isalnum())[-APP_TAG_LEN:] or "0000"
    suffix = f"·#{clean_tag}"
    # 依据: 保留后缀(6字)和中间分隔符(1字)后，剩余字数按线名与件名分配，确保总长 <= 28
    budget = MAX_CONV_TITLE_CHARS - len(suffix) - 1
    if len(clean_line) + len(clean_brief) > budget:
        # 依据: 线名最多占 10 字，留出余量给件名短标题，两者都能一眼辨认
        max_line = min(len(clean_line), 10)
        if budget - max_line < 1:
            max_line = max(1, budget - 1)
        clean_line = clean_line[:max_line]
        clean_brief = clean_brief[:max(1, budget - len(clean_line))]
    return f"{clean_line}·{clean_brief}{suffix}"[:MAX_CONV_TITLE_CHARS]


def extract_conv_title_from_brief(brief_path: Path, fallback_stem: str = "") -> str:
    """从任务书首行标题自动提炼可读侧栏会话名，彻底取代无意义的「初始化」默认名。"""
    candidate = ""
    try:
        for raw_ln in brief_path.read_text(encoding="utf-8", errors="replace").splitlines()[:16]:
            s = raw_ln.strip()
            if not s or s.startswith("---"):
                continue
            s = re.sub(r"^[>#\s]+", "", s)
            s = re.sub(r"^(?:【[^】]{1,24}】|\[[^\]]{1,24}\])\s*", "", s)
            s = s.replace("`", "").strip()
            s = " ".join(s.split())
            s = re.sub(r"\s*[（(]\s*Slot[\s_-]*\d+(?:\s*/\s*\d+)?\s*[）)]\s*$", "", s, flags=re.IGNORECASE).strip()
            if len(s) >= 2:
                candidate = s
                break
    except OSError:
        pass
    if not candidate:
        candidate = " ".join(str(fallback_stem or "任务").replace("_", " ").replace("-", " ").split()).strip()
    return (candidate or "任务")[:MAX_CONV_TITLE_CHARS]


def rename_conversation_best_effort(conv_id: str, conv_title: str) -> tuple[bool, str]:
    """调用 helper 给侧栏会话改名；失败只记警告、不抛异常、不影响派活。"""
    cid = (conv_id or "").strip()
    title = (conv_title or "").strip()[:MAX_CONV_TITLE_CHARS]
    if not cid or not title:
        return False, ""
    r_code, r_resp = run_helper_json(
        ["rename-conv", "--conv-id", cid, "--title", title],
        timeout_sec=RENAME_HELPER_TIMEOUT_SEC,
    )
    if r_code == 0 and r_resp.get("ok"):
        return True, ""
    err = str(r_resp.get("error") or r_resp.get("message") or f"exit {r_code}")
    eprint(f"[gemini-app-run] 警告：重命名会话 {cid} 为「{title}」失败（code={r_code}：{err}），不影响任务继续。")
    return False, err


def prune_idle_pool_entries(pool: dict, max_idle_per_mount: int | None = None) -> int:
    """按 (user_alias, mount_dir) 独立裁剪空闲槽位，每个账号每个挂载目录最多保留 K 个空闲对话，互不误杀；活跃 busy 与保留期内对话不动。"""
    limit = get_max_idle_convs_per_mount() if max_idle_per_mount is None else max(MIN_IDLE_CONVS_PER_MOUNT, int(max_idle_per_mount))
    convs = pool.get("conversations")
    if not isinstance(convs, dict) or len(convs) <= limit:
        return 0
    now = time.time()
    by_account_mount: dict[tuple[str, str], list[tuple[int, float, int, str]]] = {}
    for cid, entry in list(convs.items()):
        if not isinstance(entry, dict):
            continue
        bpid = int(entry.get("busy_pid") or 0)
        if entry.get("status") == "busy" and pid_alive(bpid):
            continue
        try:
            if float(entry.get("reserved_until") or 0.0) > now:
                continue
        except (ValueError, TypeError):
            pass
        user_key = str(entry.get("user_alias") or "").strip()
        mount_raw = entry.get("mount_dir") or ""
        mount_key = os.path.realpath(mount_raw) if mount_raw else ""
        last_done = entry.get("last_done")
        last_outcome = str(entry.get("last_outcome") or "")
        healthy = (last_done is not False) and (last_outcome in ("", "done"))
        by_account_mount.setdefault((user_key, mount_key), []).append((
            0 if healthy else 1,
            -float(entry.get("last_used_ts") or 0.0),
            int(entry.get("turns") or 0),
            cid,
        ))
    pruned = 0
    pending_del = pool.get("_pending_delete_ids")
    if not isinstance(pending_del, list):
        pending_del = []
    pending_set = {x for x in pending_del if isinstance(x, str) and x}
    for entries in by_account_mount.values():
        if len(entries) <= limit:
            continue
        entries.sort()
        for _health_rank, _neg_ts, _turns, cid in entries[limit:]:
            if cid in convs:
                del convs[cid]
                pruned += 1
                if cid not in pending_set:
                    pending_del.append(cid)
                    pending_set.add(cid)
    if pending_del:
        pool["_pending_delete_ids"] = pending_del[-100:]
    elif "_pending_delete_ids" in pool:
        pool["_pending_delete_ids"] = []
    return pruned


def save_pool(pool: dict):
    ensure_state_dirs()
    prune_idle_pool_entries(pool)
    tmp = POOL_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(pool, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(POOL_FILE)


def reap_dead_pool_leases(pool: dict) -> bool:
    """回收已退出进程占用的会话槽位，防止异常退出导致死锁；若任务记录未写 DONE，则由 _latest_task_unfinished_conv_ids 排除复用。"""
    changed = False
    convs = pool.setdefault("conversations", {})
    for cid, entry in convs.items():
        if not isinstance(entry, dict):
            continue
        if entry.get("status") == "busy":
            bpid = int(entry.get("busy_pid") or 0)
            if not pid_alive(bpid):
                entry["status"] = "idle"
                entry["busy_pid"] = 0
                entry["task_id"] = ""
                changed = True
    return changed


def _latest_task_unfinished_conv_ids() -> set[str]:
    """扫描 TASKS_DIR，找出最近一次记录状态非 done（含未写 DONE / needs_attention / 异常中断）的会话 ID。"""
    latest: dict[str, tuple[float, str, str]] = {}
    if not TASKS_DIR.is_dir():
        return set()
    for sf in TASKS_DIR.glob("*.json"):
        try:
            st = json.loads(sf.read_text(encoding="utf-8"))
        except Exception:
            continue
        cid = str(st.get("conv_id") or "")
        if not cid:
            continue
        ts = float(st.get("started_ts") or 0.0)
        prev = latest.get(cid)
        if prev is None or ts >= prev[0]:
            latest[cid] = (ts, str(st.get("status") or ""), str(st.get("app_state") or ""))
    return {
        cid for cid, (_ts, status, app_state) in latest.items()
        if status != "done" or app_state == "needs_attention"
    }


def classify_pool_slots(
    pool: dict,
    mount_dir: str,
    now_ts: float | None = None,
    unfinished_convs: set[str] | None = None,
    user_alias: str | None = None,
) -> dict:
    """统一槽位分类器与惰性租约清理（Lazy Lease GC，支持按 user_alias 严格账号隔离）。

    将属于目标 mount_dir 的会话槽位严格划分为正交集合：
    - usable_idle_ids: 可立即派发的健康空闲槽位（按 (turns, last_used_ts) 升序）
    - busy_ids: status == "busy" 且 pid_alive(busy_pid) 的槽位
    - reserved_ids: status == "idle" 且仍在有效保留期 (now_ts < reserved_until <= now_ts + 86400) 内的槽位
    - unhealthy_idle_ids: 因 last_done is False、last_outcome 非空且非 "done" 或在 unfinished_convs 中被排除的槽位
    - other_account_ids: 指定 user_alias 时，归属于其他非空 user_alias 的槽位（严禁跨账号复用）
    """
    mount_canon = os.path.realpath(mount_dir) if mount_dir else ""
    now = float(time.time() if now_ts is None else now_ts)
    unfinished = _latest_task_unfinished_conv_ids() if unfinished_convs is None else set(unfinished_convs)
    target_alias = str(user_alias or "").strip()

    usable_candidates: list[tuple[int, float, str]] = []
    busy_ids: list[str] = []
    reserved_ids: list[str] = []
    unhealthy_idle_ids: list[str] = []
    other_account_ids: list[str] = []
    excluded: set[str] = set()
    reasons: dict[str, int] = {}
    mutated = False

    convs = pool.get("conversations", {})
    if not isinstance(convs, dict):
        convs = {}

    for cid, entry in convs.items():
        if not isinstance(entry, dict):
            continue
        emount_raw = entry.get("mount_dir") or ""
        emount = os.path.realpath(str(emount_raw)) if emount_raw else ""
        same_mount = bool(mount_canon and emount == mount_canon)
        other_mount = bool(emount and mount_canon and emount != mount_canon)

        entry_alias = str(entry.get("user_alias") or "").strip()
        if target_alias and entry_alias and entry_alias != target_alias:
            excluded.add(cid)
            if same_mount:
                other_account_ids.append(cid)
                reasons["other_account"] = reasons.get("other_account", 0) + 1
            continue

        status = str(entry.get("status") or "idle")
        try:
            bpid = int(entry.get("busy_pid") or 0)
        except (ValueError, TypeError):
            bpid = 0

        if status == "busy" and pid_alive(bpid):
            excluded.add(cid)
            if same_mount:
                busy_ids.append(cid)
                reasons["busy_active"] = reasons.get("busy_active", 0) + 1
            continue

        raw_reserved = entry.get("reserved_until")
        reserved_until = 0.0
        if raw_reserved is not None:
            try:
                reserved_until = float(raw_reserved)
            except (ValueError, TypeError):
                reserved_until = 0.0
                if status == "idle":
                    entry["reserved_until"] = 0.0
                    mutated = True
            else:
                if not math.isfinite(reserved_until):
                    reserved_until = 0.0
                    if status == "idle":
                        entry["reserved_until"] = 0.0
                        mutated = True
                elif status == "idle" and reserved_until != 0.0 and (
                    reserved_until <= now or reserved_until > now + MAX_RESERVE_AHEAD_SECONDS
                ):
                    entry["reserved_until"] = 0.0
                    reserved_until = 0.0
                    mutated = True

        if now < reserved_until <= now + MAX_RESERVE_AHEAD_SECONDS:
            excluded.add(cid)
            if same_mount:
                reserved_ids.append(cid)
                reasons["reserved_active"] = reasons.get("reserved_active", 0) + 1
            continue

        last_done = entry.get("last_done")
        last_outcome = str(entry.get("last_outcome") or "")
        if last_done is False or (last_outcome not in ("", "done")) or (cid in unfinished):
            excluded.add(cid)
            if same_mount:
                unhealthy_idle_ids.append(cid)
                reasons["unhealthy_last_outcome"] = reasons.get("unhealthy_last_outcome", 0) + 1
            continue

        if same_mount:
            try:
                turns = int(entry.get("turns") or 0)
            except (ValueError, TypeError):
                turns = 0
            try:
                last_used_ts = float(entry.get("last_used_ts") or 0.0)
            except (ValueError, TypeError):
                last_used_ts = 0.0
            in_soft_cooldown = 1 if (turns > 0 and last_used_ts > 0.0 and 0.0 <= (now - last_used_ts) < SOFT_RESERVE_SECONDS) else 0
            usable_candidates.append((in_soft_cooldown, turns, last_used_ts, cid))
        elif other_mount:
            excluded.add(cid)

    usable_candidates.sort(key=lambda x: (x[0], x[1], x[2], x[3]))
    usable_idle_ids = [x[3] for x in usable_candidates]
    busy_ids.sort()
    reserved_ids.sort()
    unhealthy_idle_ids.sort()
    other_account_ids.sort()
    excluded_reasons = {k: v for k, v in reasons.items() if v > 0}

    return {
        "mount_dir": mount_canon,
        "user_alias": target_alias,
        "usable_idle_ids": usable_idle_ids,
        "busy_ids": busy_ids,
        "reserved_ids": reserved_ids,
        "unhealthy_idle_ids": unhealthy_idle_ids,
        "other_account_ids": other_account_ids,
        "other_account_count": len(other_account_ids),
        "excluded_ids": sorted(excluded),
        "excluded_reasons": excluded_reasons,
        "mutated": mutated,
    }


def pool_candidates_for_mount(
    pool: dict,
    mount_dir: str,
    user_alias: str | None = None,
) -> tuple[list[str], list[str]]:
    """返回 (preferred_idle_conv_ids, excluded_conv_ids)。
    - preferred: 属于 mount_dir（且匹配 user_alias）、空闲、未在原主人保留期内且上一件已写 DONE 的会话，按历史轮数升序、最近使用时间升序排列。
    - excluded: 正被活跃进程占用、仍在原主人保留期内(reserved_until > now)、上一件未写 DONE/处于 needs_attention、归属其他账号、或登记为其他 mount_dir 的会话。
    """
    classified = classify_pool_slots(pool, mount_dir, user_alias=user_alias)
    return classified["usable_idle_ids"], classified["excluded_ids"]


def filter_preferred_convs_live(
    preferred_convs: list[str],
    excluded_convs: list[str],
    pool: dict,
    dispatch_deadline_ts: float | None = None,
) -> tuple[list[str], list[str], bool]:
    """派发前对候选复用会话做实时 conv-status 校验，排除 needs_attention / in_progress / 超时的会话。"""
    if not preferred_convs:
        return [], excluded_convs, False
    filtered: list[str] = []
    excluded_set = set(excluded_convs)
    pool_dirty = False
    convs = pool.setdefault("conversations", {})
    checks = 0
    for cid in preferred_convs:
        if filtered or checks >= MAX_LIVE_CONV_CHECKS:
            filtered.append(cid)  # 不再逐个实时查,保持原顺序交给派发;发不出去另有换新对话兜底
            continue
        chk_timeout = get_helper_conv_status_timeout_sec()
        if dispatch_deadline_ts is not None:
            rem = dispatch_deadline_ts - time.time()
            if rem <= 0:
                break
            chk_timeout = min(chk_timeout, max(MIN_HELPER_CALL_TIMEOUT_SEC, rem))
        checks += 1
        chk_code, chk_data = run_helper_json(["conv-status", "--conv-id", cid], timeout_sec=chk_timeout)
        if chk_data.get("timeout"):
            excluded_set.add(cid)
            eprint(f"[gemini-app-run] 跳过候选复用会话 {cid}：实时 conv-status 查询超时。")
            continue
        if chk_code == 0 and chk_data.get("ok") and chk_data.get("conv_found"):
            if chk_data.get("needs_attention"):
                excluded_set.add(cid)
                entry = convs.get(cid)
                if isinstance(entry, dict):
                    entry["last_done"] = False
                    entry["last_outcome"] = "needs_attention"
                    pool_dirty = True
                eprint(f"[gemini-app-run] 跳过候选复用会话 {cid}：实时状态为「需要注意」(等人确认)。")
                continue
            if chk_data.get("in_progress"):
                excluded_set.add(cid)
                eprint(f"[gemini-app-run] 跳过候选复用会话 {cid}：实时状态仍为「进行中」。")
                continue
        filtered.append(cid)
    return filtered, sorted(excluded_set), pool_dirty


def release_pool_lease(
    conv_id: str | None,
    owner_pid: int,
    last_done: bool | None = None,
    last_outcome: str = "",
):
    if not conv_id:
        return
    ensure_state_dirs()
    try:
        with fair_lock("release-lease", LOCK_PRIORITY_HIGH):
            pool = load_pool()
            entry = pool.get("conversations", {}).get(conv_id)
            if isinstance(entry, dict) and int(entry.get("busy_pid") or 0) == owner_pid:
                now = time.time()
                entry["status"] = "idle"
                entry["busy_pid"] = 0
                entry["task_id"] = ""
                entry["last_used_ts"] = now
                if last_done is not None:
                    entry["last_done"] = bool(last_done)
                if last_outcome:
                    entry["last_outcome"] = last_outcome
                if last_done is True or last_outcome == "done":
                    reserve_sec = get_reserve_sec()
                    entry["reserved_until"] = (now + reserve_sec) if reserve_sec > 0 else 0.0
                save_pool(pool)
                pending_snapshot = list(pool.get("_pending_delete_ids") or [])
            else:
                pending_snapshot = []
    except OSError:
        pending_snapshot = []
    if pending_snapshot and os.environ.get("GEMINI_APP_RUN_AUTO_DELETE_EXCESS", "1") != "0":
        try:
            drain_pending_delete_ids(max_batch=5)
        except Exception:
            pass


def _apply_stale_preferred_pruning(
    pool: dict,
    stale_ids: object,
    local_excluded: set[str] | None = None,
) -> bool:
    """安全淘汰确认无目录芯片的脏槽位：从未成功跑过的 turns==0 槽位立即清理，已验证健康的 turns>=1 槽位需连续 2 次未命中才淘汰。"""
    if not isinstance(stale_ids, list) or not stale_ids:
        return False
    convs = pool.get("conversations", {})
    if not isinstance(convs, dict):
        return False
    mutated = False
    for scid in stale_ids:
        if not isinstance(scid, str) or scid not in convs:
            continue
        entry = convs.get(scid)
        if not isinstance(entry, dict):
            continue
        if local_excluded is not None:
            local_excluded.add(scid)
        try:
            turns = int(entry.get("turns") or 0)
        except (ValueError, TypeError):
            turns = 0
        if turns <= 0:
            del convs[scid]
            mutated = True
        else:
            misses = int(entry.get("stale_miss_count") or 0) + 1
            if misses >= 2:
                del convs[scid]
            else:
                entry["stale_miss_count"] = misses
            mutated = True
    return mutated


def dispatch_new_conversation_locked(
    project_dir: Path,
    mount_dir: str,
    prompt: str,
    task_id: str,
    my_pid: int,
    extra_excluded: set[str],
    allow_open_panel: bool,
    conv_title: str = "",
    app_tag: str = "",
    model: str = "",
    user_alias: str = "",
    allow_folder_menu: bool = False,
) -> tuple[int, dict, str]:
    """在 dispatch.lock 保护下重派任务：默认零弹窗复用其他空闲健康槽位，仅在显式 allow_folder_menu=True 时才允许弹出文件夹菜单建槽。"""
    ensure_state_dirs()
    new_cid = ""
    with fair_lock("dispatch-new", LOCK_PRIORITY_LOW):
        pool = load_pool()
        if reap_dead_pool_leases(pool):
            save_pool(pool)
        helper_args = ["dispatch", "--dir", str(project_dir), "--prompt", prompt, "--skip-post-wait"]
        if mount_dir:
            helper_args += ["--mount-dir", mount_dir]
        if model and model.lower() != "none":
            helper_args += ["--model", model]
        if allow_folder_menu:
            all_excluded = sorted(set(pool.get("conversations", {}).keys()) | set(extra_excluded))
            for cid in all_excluded:
                helper_args += ["--exclude-conv", cid]
            helper_args.append("--allow-folder-menu")
        else:
            classified = classify_pool_slots(
                pool,
                mount_dir or str(project_dir),
                user_alias=user_alias or None,
            )
            if classified["mutated"]:
                save_pool(pool)
            excl = sorted(set(classified["excluded_ids"]) | set(extra_excluded))
            prefs = [c for c in classified["usable_idle_ids"] if c not in extra_excluded]
            for cid in prefs:
                helper_args += ["--preferred-conv", cid]
            for cid in excl:
                helper_args += ["--exclude-conv", cid]
        if allow_open_panel:
            helper_args.append("--allow-open-panel")
        code, resp = run_helper_json(helper_args)
        if _apply_stale_preferred_pruning(pool, resp.get("stale_preferred_conv_ids")):
            save_pool(pool)
        if code == 0 and resp.get("ok"):
            new_cid = resp.get("conv_id") or ""
            actual_mount_now = os.path.realpath(resp.get("mount_dir") or mount_dir or str(project_dir))
            eff_user_alias = str(resp.get("active_user_alias") or user_alias or "").strip()
            if new_cid:
                convs = pool.setdefault("conversations", {})
                prev_turns = int((convs.get(new_cid) or {}).get("turns") or 0)
                convs[new_cid] = {
                    "mount_dir": actual_mount_now,
                    "user_alias": eff_user_alias,
                    "status": "busy",
                    "busy_pid": my_pid,
                    "task_id": task_id,
                    "turns": prev_turns + 1,
                    "last_used_ts": time.time(),
                    "last_done": False,
                    "last_outcome": "running",
                }
                if conv_title:
                    convs[new_cid]["conv_title"] = conv_title
                if app_tag:
                    convs[new_cid]["app_tag"] = app_tag
                save_pool(pool)
    return code, resp, new_cid


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def fmt_duration(sec: float) -> str:
    sec = max(0, int(sec))
    m, s = divmod(sec, 60)
    h, m = divmod(m, 60)
    if h > 0:
        return f"{h}h{m:02d}m{s:02d}s"
    if m > 0:
        return f"{m}m{s:02d}s"
    return f"{s}s"


def cmd_check(_args) -> int:
    code, data = run_helper_json(["check"])
    if data.get("ok"):
        print(data.get("message", "状态正常"))
        print("  辅助功能权限: 已授权")
        print(f"  Gemini.app: {'运行中' if data.get('gemini_running') else '已安装（未运行，派活时将后台启动）'}")
        active_user = data.get("active_user_alias")
        if active_user:
            print(f"  当前账号: {active_user}")
        connected = data.get("connected_folders") or []
        print(f"  已连接目录数: {len(connected)}")
        rec = data.get("recommended_roots") or {}
        if rec:
            parts = [f"{k}({'已连' if v else '未连'})" for k, v in sorted(rec.items())]
            print(f"  推荐父目录: {', '.join(parts)}")
        net_folders = _extract_network_mounted_folders(data)
        if net_folders:
            print(f"  网络挂载告警: {', '.join(net_folders)}（建议优先使用本地 SSD 目录）")
        return 0
    eprint(f"检查未通过（退出码 {code}）：{data.get('error', '未知错误')}")
    return code if code != 0 else 1


def get_backup_check_interval_sec() -> float:
    raw = os.environ.get("GEMINI_APP_RUN_BACKUP_CHECK_SEC")
    if raw:
        try:
            return max(MIN_BACKUP_CHECK_INTERVAL_SEC, float(raw))
        except ValueError:
            pass
    return BACKUP_CHECK_INTERVAL_SEC


def get_continue_check_interval_sec() -> float:
    raw = os.environ.get("GEMINI_APP_RUN_CONTINUE_CHECK_SEC")
    if raw:
        try:
            return max(MIN_CONTINUE_CHECK_INTERVAL_SEC, float(raw))
        except ValueError:
            pass
    return CONTINUE_CHECK_INTERVAL_SEC


def get_conv_lost_threshold_sec() -> float:
    raw = os.environ.get("GEMINI_APP_RUN_CONV_LOST_SEC")
    if raw:
        try:
            return max(MIN_CONV_LOST_THRESHOLD_SEC, float(raw))
        except ValueError:
            pass
    return CONV_LOST_THRESHOLD_SEC


def get_needs_attention_fail_sec() -> float:
    raw = os.environ.get("GEMINI_APP_RUN_NEEDS_ATTENTION_SEC")
    if raw:
        try:
            return max(MIN_NEEDS_ATTENTION_FAIL_SEC, float(raw))
        except ValueError:
            pass
    return NEEDS_ATTENTION_FAIL_SEC


def touch_alive_file(task_dir: Path, ts: float | None = None) -> Path:
    """在任务目录写入/刷新 .alive 心跳时间戳，供外层沉默监控识别侧边栏 in_progress 仍在干活。"""
    now_ts = time.time() if ts is None else float(ts)
    alive_path = task_dir / ALIVE_FILENAME
    try:
        alive_path.write_text(f"{now_ts:.3f}\n", encoding="utf-8")
    except OSError:
        pass
    return alive_path


def latest_task_dir_mtime(task_dir: Path) -> float:
    """返回任务目录及其内部所有文件（不含 .alive 心跳）的最新修改时间戳。"""
    latest = 0.0
    try:
        latest = max(latest, task_dir.stat().st_mtime)
        for p in task_dir.rglob("*"):
            if p.name == ALIVE_FILENAME:
                continue
            try:
                latest = max(latest, p.stat().st_mtime)
            except OSError:
                pass
    except OSError:
        pass
    return latest


# 依据: 12-11 19:5x 实测 34 个 App 进程排队派发,轮询件单次非阻塞抢锁 40 分钟一次没抢到(FDE SWITCH2 心跳停在 19:10);改成高优排队等待一段时间再放弃
STATUS_LOCK_WAIT_SEC = 45.0
# 依据: 停会话关系到正式切换不能留孤儿,给更长的抢锁时间
STOP_LOCK_WAIT_SEC = 120.0
# 依据: 允许单元测试调低高优抢锁等待阈值，防止测试干等 45s/120s
MIN_LOCK_WAIT_TEST_SEC = 0.05


def get_status_lock_wait_sec() -> float:
    raw = os.environ.get("GEMINI_APP_STATUS_LOCK_WAIT_SEC", "").strip()
    if raw:
        try:
            return max(MIN_LOCK_WAIT_TEST_SEC, float(raw))
        except ValueError:
            pass
    return STATUS_LOCK_WAIT_SEC


def get_stop_lock_wait_sec() -> float:
    raw = os.environ.get("GEMINI_APP_STOP_LOCK_WAIT_SEC", "").strip()
    if raw:
        try:
            return max(MIN_LOCK_WAIT_TEST_SEC, float(raw))
        except ValueError:
            pass
    return STOP_LOCK_WAIT_SEC


def _flock_with_wait(lf, wait_sec: float) -> bool:
    deadline = time.time() + wait_sec
    while True:
        try:
            if fcntl is not None:
                fcntl.flock(lf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            if time.time() >= deadline:
                return False
            time.sleep(0.2)  # 依据: 派发一次持锁几十秒,0.2 秒探一次足够抢到释放空档又不占 CPU


def try_check_conv_status_nonblocking(conv_id: str, *, allow_tool: bool = False) -> tuple[bool, dict]:
    """高优排队获取 dispatch.lock 后轻量查询本件会话是否仍在进行中（仅读侧边栏/正文 stop_button）。"""
    ensure_state_dirs()
    if os.environ.get("GEMINI_APP_USE_UDS_DAEMON") == "1" and not allow_tool and AXDaemonClient is not None:
        try:
            client = AXDaemonClient(helper_bin=HELPER_BIN, auto_spawn=True)
            try:
                data = client.conv_status(conv_id, allow_tool=False)
                if data.get("ok"):
                    return True, data
            finally:
                client.close()
        except Exception:
            pass
    with fair_lock("conv-status", LOCK_PRIORITY_HIGH, wait_sec=get_status_lock_wait_sec()) as locked:
        if not locked:
            return False, {"ok": True, "lock_busy": True}
        argv = ["conv-status", "--conv-id", conv_id]
        if allow_tool:
            argv.append("--allow-tool-confirmation")
        code, data = run_helper_json(argv)
    return (code == 0 and bool(data.get("ok"))), data


def stop_active_conversation(conv_id: str) -> bool:
    if not conv_id:
        return False
    with fair_lock("stop-conv", LOCK_PRIORITY_HIGH, wait_sec=get_stop_lock_wait_sec()) as locked:
        if not locked:
            eprint(f"[gemini-app-run] 暂不能核实会话 {conv_id} 已停：派发锁忙")
            return False
        code, data = run_helper_json(["click-stop", "--conv-id", conv_id], timeout_sec=STOP_HELPER_TIMEOUT_SEC)
        if code == 2 or (code != 0 and not data.get("stopped") and "click-stop" in str(data.get("error") or "").lower()):
            code, data = run_helper_json(["stop-conv", "--conv-id", conv_id], timeout_sec=STOP_HELPER_TIMEOUT_SEC)
    stopped = code == 0 and bool(data.get("stopped"))
    if not stopped:
        eprint(f"[gemini-app-run] 未核实会话 {conv_id} 已停：{data.get('error') or code}")
    return stopped


def get_extend_active_window_sec() -> float:
    raw = os.environ.get("GEMINI_APP_ACTIVE_WINDOW_SECS", "").strip()
    if raw:
        try:
            return max(MIN_EXTEND_TEST_SEC, float(raw))
        except ValueError:
            pass
    return EXTEND_ACTIVE_WINDOW_SEC


def get_extend_step_sec() -> float:
    raw = os.environ.get("GEMINI_APP_EXTEND_STEP_SECS", "").strip()
    if raw:
        try:
            return max(MIN_EXTEND_TEST_SEC, float(raw))
        except ValueError:
            pass
    return EXTEND_STEP_SEC


def check_conv_health_locked(conv_id: str, pool: dict) -> tuple[bool, int, str, dict]:
    """在调用方持有 dispatch.lock 时校验目标会话是否健康可追问。"""
    entry = (pool.get("conversations") or {}).get(conv_id)
    if isinstance(entry, dict) and entry.get("status") == "busy":
        busy_pid = int(entry.get("busy_pid") or 0)
        if busy_pid and pid_alive(busy_pid):
            return (False, EXIT_CODE_CONV_UNHEALTHY, f"原会话 {conv_id} 仍在运行中（PID {busy_pid}），无法追问，请改用新派", {"conv_id": conv_id, "in_progress": True})
    code, data = run_helper_json(["conv-status", "--conv-id", conv_id])
    if code != 0 or not data.get("ok") or not data.get("conv_found"):
        return (False, EXIT_CODE_CONV_UNHEALTHY, f"原会话 {conv_id} 未找到或不可用，无法追问，请改用新派", data)
    if data.get("needs_attention"):
        return (False, EXIT_CODE_NEEDS_ATTENTION, f"原会话 {conv_id} 处于「需要注意」(等人确认)，无法追问，请改用新派", data)
    if data.get("in_progress"):
        return (False, EXIT_CODE_CONV_UNHEALTHY, f"原会话 {conv_id} 仍在运行中，无法追问，请改用新派", data)
    return (True, 0, "ok", data)


def cmd_conv_health(args) -> int:
    """校验指定 conv_id 是否健康且空闲（供 followup 派发前快速检查）。"""
    if not args.conv_id:
        eprint("错误：conv-health 需要 --conv-id <会话ID>")
        return 2
    ensure_state_dirs()
    with fair_lock("conv-health", LOCK_PRIORITY_LOW):
        pool = load_pool()
        if reap_dead_pool_leases(pool):
            save_pool(pool)
        healthy, code, msg, data = check_conv_health_locked(args.conv_id, pool)
    if getattr(args, "json", False):
        print(json.dumps({"ok": healthy, "code": code, "conv_id": args.conv_id, "message": msg, "status": data}, ensure_ascii=False))
    elif not healthy:
        eprint(f"错误：{msg}")
    return 0 if healthy else code


def steer_conv_locked(conv_id: str, mount_dir: str, prompt: str, *, model: str = "") -> tuple[bool, str, dict]:
    """在 dispatch.lock 保护下：先 conv-status 确认在跑，若在跑则 stop-conv 等停下，再 continue-conv 发新指令。"""
    ensure_state_dirs()
    with fair_lock("steer-conv", LOCK_PRIORITY_LOW):
        st_code, st_data = run_helper_json(["conv-status", "--conv-id", conv_id])
        if st_code != 0 or not st_data.get("ok") or not st_data.get("conv_found"):
            return (False, st_data.get("error") or f"侧边栏未找到会话 {conv_id}", st_data)
        if st_data.get("in_progress"):
            stop_code, stop_data = run_helper_json(["stop-conv", "--conv-id", conv_id])
            if stop_code != 0 or not stop_data.get("ok") or not stop_data.get("stopped"):
                return (False, stop_data.get("error") or f"停止会话 {conv_id} 失败", stop_data)
        argv = [
            "continue-conv",
            "--conv-id", conv_id,
            "--mount-dir", mount_dir,
            "--prompt", prompt,
        ]
        if model and model.lower() != "none":
            argv += ["--model", model]
        c_code, c_data = run_helper_json(argv)
        if c_code == 0 and c_data.get("ok") and c_data.get("continued"):
            return (True, "ok", c_data)
        return (False, c_data.get("error") or c_data.get("message") or "发送中途插话指令失败", c_data)


def continue_conv_locked(conv_id: str, mount_dir: str, prompt: str, *, model: str = "") -> tuple[int, dict]:
    """在 dispatch.lock 保护下向本件租用的 conv_id 发送续跑提示（含防串话护栏）。"""
    ensure_state_dirs()
    with fair_lock("continue-conv", LOCK_PRIORITY_LOW):
        argv = [
            "continue-conv",
            "--conv-id", conv_id,
            "--mount-dir", mount_dir,
            "--prompt", prompt,
        ]
        if model and model.lower() != "none":
            argv += ["--model", model]
        return run_helper_json(argv)


def try_dismiss_backup_prompt_nonblocking() -> tuple[bool, dict]:
    """非阻塞获取 dispatch.lock 后后台检查并点击备份上限卡片的「继续」。
    若其他进程正在派发或排队中，立刻跳过本次检查，避免阻塞并发派发。
    """
    ensure_state_dirs()
    with fair_lock("dismiss-backup", LOCK_PRIORITY_HIGH, wait_sec=0.0) as locked:
        if not locked:
            return False, {"ok": True, "backup_skipped": False, "lock_busy": True}
        code, data = run_helper_json(["dismiss-backup-prompt"])
    return (code == 0 and bool(data.get("backup_skipped"))), data


def cmd_dismiss_backup_prompt(_args) -> int:
    ensure_state_dirs()
    with fair_lock("dismiss-backup", LOCK_PRIORITY_HIGH):
        code, data = run_helper_json(["dismiss-backup-prompt"])
    print(json.dumps(data, ensure_ascii=False))
    return code if code != 0 else (0 if data.get("ok") else 1)


def cmd_dump(_args) -> int:
    helper = ensure_helper_binary()
    res = subprocess.run([str(helper), "dump"])
    return res.returncode


def cmd_resolve_mount(args) -> int:
    if not args.dir:
        eprint("错误：resolve-mount 必须指定 --dir <项目文件夹>")
        return 2
    target = Path(args.dir).expanduser().resolve()
    code, data = run_helper_json(["resolve-mount", "--dir", str(target)])
    if args.json:
        print(json.dumps(data, ensure_ascii=False))
        return code
    if not data.get("ok"):
        eprint(f"解析失败（退出码 {code}）：{data.get('error', '未知错误')}")
        return code if code != 0 else 1
    mode = data.get("folder_mode", "unconnected")
    mount_dir = data.get("mount_dir", "")
    active_user = data.get("active_user_alias")
    if active_user:
        print(f"当前账号: {active_user}")
    print(f"目标目录: {data.get('target_dir', target)}")
    print(f"匹配方式: {mode}")
    print(f"挂载目录: {mount_dir or '（无，需先预连父目录）'}")
    other_aliases = _format_other_account_aliases(_extract_other_accounts_with_dir(data))
    if mode == "unconnected" and other_aliases:
        acct_desc = active_user or "当前激活账号"
        print(
            f"多账号提示: 当前激活账号 {acct_desc} 尚未连接该目录，账号 {', '.join(other_aliases)} 已绑定；"
            f"可切回 {', '.join(other_aliases)} 或运行 `gemini-subagent bind-folder --dir {target}` 引导绑定。"
        )
    net_folders = _extract_network_mounted_folders(data)
    if net_folders:
        print(f"网络挂载告警: {', '.join(net_folders)}（建议优先使用本地 SSD 目录）")
    return 0


def cmd_connect_folder(args) -> int:
    if not args.dir:
        eprint("错误：connect-folder 必须指定 --dir <父目录>")
        return 2
    as_json = bool(getattr(args, "json", False))
    raw_dir = str(args.dir)
    if getattr(args, "guided", False):
        forbidden, reason = is_forbidden_mount_path(raw_dir)
        if forbidden:
            err_payload = {
                "ok": False,
                "code": 13,
                "error_code": "ERR_FORBIDDEN_MOUNT_PATH",
                "error": reason,
                "target_dir": raw_dir,
            }
            if as_json:
                print(json.dumps(err_payload, ensure_ascii=False))
            else:
                eprint(f"连接被拒绝（退出码 13）：{reason}")
            return 13
        target = Path(raw_dir).expanduser().resolve()
        if not target.exists() or not target.is_dir():
            err_msg = f"目录不存在或不是文件夹：{target}"
            if as_json:
                print(json.dumps({"ok": False, "code": 2, "error": err_msg, "target_dir": str(target)}, ensure_ascii=False))
            else:
                eprint(f"错误：{err_msg}")
            return 2
        wait_sec = float(getattr(args, "wait_sec", 120.0) if getattr(args, "wait_sec", None) is not None else 120.0)
        auto_root = not bool(getattr(args, "exact", False))
        res = guided_connect_folder(
            target,
            wait_sec=wait_sec,
            auto_root=auto_root,
            emit_guidance=not as_json,
        )
        if as_json:
            print(json.dumps(res, ensure_ascii=False))
        elif res.get("ok"):
            if res.get("already_connected"):
                print(
                    f"[gemini-app-run] 目录已连接（账号={res.get('active_user_alias') or 'default'}，"
                    f"mode={res.get('folder_mode', '')}，mount={res.get('mount_dir', '')}）"
                )
            else:
                print(
                    f"[gemini-app-run] 目录绑定成功（账号={res.get('active_user_alias') or 'default'}，"
                    f"mode={res.get('folder_mode', '')}，mount={res.get('mount_dir', '')}，轮询={res.get('polls', 0)}次）"
                )
        else:
            eprint(f"引导绑定失败（退出码 {res.get('code', 13)}）：{res.get('error', '未知错误')}")
        return 0 if res.get("ok") else int(res.get("code") or 13)

    forbidden, reason = is_forbidden_mount_path(raw_dir)
    if forbidden:
        err_payload = {
            "ok": False,
            "code": 13,
            "error_code": "ERR_FORBIDDEN_MOUNT_PATH",
            "error": reason,
            "target_dir": raw_dir,
        }
        if as_json:
            print(json.dumps(err_payload, ensure_ascii=False))
        else:
            eprint(f"连接被拒绝（退出码 13）：{reason}")
        return 13
    target = Path(raw_dir).expanduser().resolve()
    if not target.exists() or not target.is_dir():
        eprint(f"错误：目录不存在或不是文件夹：{target}")
        return 2
    ensure_state_dirs()
    with fair_lock("connect-folder", LOCK_PRIORITY_LOW):
        code, data = run_helper_json(["connect-folder", "--dir", str(target)])
    if as_json:
        print(json.dumps(data, ensure_ascii=False))
        return 0 if (code == 0 and data.get("ok")) else (code if code != 0 else 13)
    if code == 0 and data.get("ok"):
        print(
            f"[gemini-app-run] {data.get('message', '连接完成')} "
            f"(mode={data.get('folder_mode', '')}, 前台={data.get('foreground_sec', 0.0):.2f}s)"
        )
        return 0
    eprint(f"连接失败（退出码 {code}）：{data.get('error', '未知错误')}")
    return code if code != 0 else 13


def cmd_setup_roots(args) -> int:
    roots = args.roots if args.roots else DEFAULT_PARENT_ROOTS
    ensure_state_dirs()
    failed = 0
    for raw in roots:
        target = Path(raw).expanduser().resolve()
        if not target.exists() or not target.is_dir():
            eprint(f"[gemini-app-run] 跳过不存在的目录：{target}")
            continue
        with fair_lock("setup-roots", LOCK_PRIORITY_LOW):
            code, data = run_helper_json(["connect-folder", "--dir", str(target)])
        if code == 0 and data.get("ok"):
            print(
                f"[gemini-app-run] 父目录就绪：{target} "
                f"(mode={data.get('folder_mode', '')}, 前台={data.get('foreground_sec', 0.0):.2f}s)"
            )
        else:
            eprint(f"[gemini-app-run] 连接父目录失败 {target}（退出码 {code}）：{data.get('error', '未知错误')}")
            failed += 1
    return 0 if failed == 0 else 13


def cmd_pool_status(_args) -> int:
    ensure_state_dirs()
    now = time.time()
    unfinished_convs = _latest_task_unfinished_conv_ids()
    with fair_lock("pool-status", LOCK_PRIORITY_HIGH):
        pool = load_pool()
        reaped = reap_dead_pool_leases(pool)
        gc_mutated = classify_pool_slots(pool, "", now_ts=now, unfinished_convs=unfinished_convs)["mutated"]
        if reaped or gc_mutated:
            save_pool(pool)
    convs = pool.get("conversations", {})
    if not convs:
        print("当前会话复用池为空（首次派活会自动发现已挂载父目录的空闲历史会话，或运行 prepare-pool --dir <父目录> 预建）。")
        return 0
    seen_mounts = {
        os.path.realpath(str(e.get("mount_dir") or ""))
        for e in convs.values()
        if isinstance(e, dict) and e.get("mount_dir")
    }
    reserved_all: set[str] = set()
    unhealthy_all: set[str] = set()
    for m in sorted(seen_mounts):
        cls = classify_pool_slots(pool, m, now_ts=now, unfinished_convs=unfinished_convs)
        reserved_all.update(cls["reserved_ids"])
        unhealthy_all.update(cls["unhealthy_idle_ids"])

    print(f"会话复用池（共 {len(convs)} 个槽位）：")
    for cid, entry in sorted(convs.items()):
        if not isinstance(entry, dict):
            continue
        status = str(entry.get("status") or "idle")
        entry_user = str(entry.get("user_alias") or "").strip() or "legacy"
        parts = [
            f"  - {cid}",
            f"账号={entry_user}",
            f"挂载={entry.get('mount_dir')}",
            f"状态={status}",
            f"PID={entry.get('busy_pid', 0)}",
            f"轮数={entry.get('turns', 0)}",
        ]
        if status == "idle":
            try:
                reserved_until = float(entry.get("reserved_until") or 0.0)
            except (ValueError, TypeError):
                reserved_until = 0.0
            rem_sec = reserved_until - now
            if cid in reserved_all or (not entry.get("mount_dir") and 0.0 < rem_sec <= MAX_RESERVE_AHEAD_SECONDS):
                parts.append(f"保留剩余={fmt_duration(max(1.0, rem_sec))}")
            last_done = entry.get("last_done")
            last_outcome = str(entry.get("last_outcome") or "")
            is_unhealthy = (
                cid in unhealthy_all
                or last_done is False
                or (last_outcome not in ("", "done"))
                or (cid in unfinished_convs)
            )
            if is_unhealthy:
                parts.append("待恢复(last_done=False)")
        conv_title = str(entry.get("conv_title") or "").strip()
        if conv_title:
            parts.append(f"标题={conv_title}")
        print(" | ".join(parts))
    return 0


def cmd_pool_free(args) -> int:
    """检查目标目录所在挂载父目录在 conv_pool.json 中是否有空闲（idle）可复用对话。
    全程只读 plist + conv_pool.json，不碰 Gemini UI、不抢前台、毫秒级返回：有空闲退 0，否则退 1。
    """
    if not args.dir:
        eprint("错误：pool-free 必须指定 --dir <项目文件夹>")
        return 2
    target = Path(args.dir).expanduser().resolve()
    res_code, res_mount = run_helper_json(["resolve-mount", "--dir", str(target)])
    mount_mode = res_mount.get("folder_mode", "unconnected") if res_code == 0 and res_mount.get("ok") else "unconnected"
    mount_dir = res_mount.get("mount_dir", "") if mount_mode in ("exact", "parent") else ""
    mount_canon = os.path.realpath(mount_dir) if mount_dir else ""
    active_user_alias = str(res_mount.get("active_user_alias") or "").strip() if res_code == 0 else ""
    other_accounts_with_dir = _extract_other_accounts_with_dir(res_mount) if res_code == 0 else []
    network_mounted_folders = _extract_network_mounted_folders(res_mount) if res_code == 0 else []

    if not mount_canon:
        pool_unconn = load_pool()
        cls_unconn = classify_pool_slots(
            pool_unconn,
            str(target),
            user_alias=active_user_alias or None,
        )
        other_account_count = int(cls_unconn.get("other_account_count", 0))
        payload = {
            "ok": False,
            "free_count": 0,
            "usable_idle_count": 0,
            "busy_count": 0,
            "reserved_count": 0,
            "unhealthy_idle_count": 0,
            "other_account_count": other_account_count,
            "total_for_mount": 0,
            "excluded_reasons": cls_unconn.get("excluded_reasons", {}),
            "folder_mode": mount_mode,
            "mount_dir": "",
            "target_dir": str(target),
            "active_user_alias": active_user_alias,
            "other_accounts_with_dir": other_accounts_with_dir,
            "network_mounted_folders": network_mounted_folders,
            "free_conv_ids": [],
        }
        if args.json:
            print(json.dumps(payload, ensure_ascii=False))
        else:
            acct_part = f" account={active_user_alias}" if active_user_alias else ""
            other_part = f" other_account={other_account_count}" if other_account_count > 0 else ""
            print(f"idle=0 total=0{other_part}{acct_part} mount=(未连接) target={target}")
            other_aliases = _format_other_account_aliases(other_accounts_with_dir)
            if other_aliases:
                acct_desc = active_user_alias or "当前激活账号"
                print(
                    f"提示: 当前激活账号 {acct_desc} 尚未连接该目录，账号 {', '.join(other_aliases)} 已绑定；"
                    f"可切回 {', '.join(other_aliases)}，或运行 `gemini-subagent bind-folder --dir {target}`"
                    f"（或 `connect-folder --guided --dir {target}`）引导绑定。"
                )
            else:
                print(
                    f"提示: 可运行 `gemini-subagent bind-folder --dir {target}`"
                    f"（或 `connect-folder --guided --dir {target}`）引导绑定。"
                )
            if network_mounted_folders:
                print(
                    f"告警: 检测到网络挂载目录 ({', '.join(network_mounted_folders)})，建议优先使用本地 SSD 目录。"
                )
        return 1

    pool = load_pool()
    classified = classify_pool_slots(pool, mount_canon, user_alias=active_user_alias or None)
    preferred = classified["usable_idle_ids"]
    free_count = len(preferred)
    busy_count = len(classified["busy_ids"])
    reserved_count = len(classified["reserved_ids"])
    unhealthy_idle_count = len(classified["unhealthy_idle_ids"])
    other_account_count = int(classified.get("other_account_count", 0))
    total_for_mount = free_count + busy_count + reserved_count + unhealthy_idle_count
    excluded_reasons = classified["excluded_reasons"]
    payload = {
        "ok": free_count > 0,
        "free_count": free_count,
        "usable_idle_count": free_count,
        "busy_count": busy_count,
        "reserved_count": reserved_count,
        "unhealthy_idle_count": unhealthy_idle_count,
        "other_account_count": other_account_count,
        "total_for_mount": total_for_mount,
        "excluded_reasons": excluded_reasons,
        "folder_mode": mount_mode,
        "mount_dir": mount_canon,
        "target_dir": str(target),
        "active_user_alias": active_user_alias,
        "other_accounts_with_dir": other_accounts_with_dir,
        "network_mounted_folders": network_mounted_folders,
        "free_conv_ids": preferred,
    }
    if args.json:
        print(json.dumps(payload, ensure_ascii=False))
    else:
        acct_part = f" account={active_user_alias}" if active_user_alias else ""
        other_part = f" other_account={other_account_count}" if other_account_count > 0 else ""
        line = (
            f"idle={free_count} busy={busy_count} reserved={reserved_count} "
            f"unhealthy={unhealthy_idle_count}{other_part} total={total_for_mount}{acct_part} mount={mount_canon}"
        )
        if free_count == 0 and (reserved_count > 0 or unhealthy_idle_count > 0 or other_account_count > 0):
            reason_parts = []
            if reserved_count > 0:
                reason_parts.append(f"reserved_active={reserved_count}(原主人保留期)")
            if unhealthy_idle_count > 0:
                reason_parts.append(f"unhealthy_last_outcome={unhealthy_idle_count}(上次未完成/不健康)")
            if busy_count > 0:
                reason_parts.append(f"busy_active={busy_count}(运行中)")
            if other_account_count > 0:
                reason_parts.append(f"other_account={other_account_count}(归属其他账号)")
            line += f" | 不可复用原因: {', '.join(reason_parts)}"
        print(line)
        if network_mounted_folders:
            print(
                f"告警: 检测到网络挂载目录 ({', '.join(network_mounted_folders)})，建议优先使用本地 SSD 目录。"
            )
    return 0 if free_count > 0 else 1



def _load_all_task_records() -> list[dict]:
    records: list[dict] = []
    if not TASKS_DIR.is_dir():
        return records
    for path in sorted(TASKS_DIR.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if isinstance(data, dict):
            records.append(data)
    return records


def select_cleanup_conv_ids(
    pool: dict,
    task_records: list[dict],
    *,
    target_date: str | None = None,
    all_tracked: bool = False,
    mount_dir: str = "",
    user_alias: str = "",
    keep_slots: int = 4,
    now_ts: float | None = None,
) -> dict:
    """安全筛选待批量删除的自动化会话 ID（严格仅限本工具追踪的会话，绝不触碰人类私聊与活跃 busy 任务）。"""
    date_str = "" if all_tracked else (target_date or datetime.date.today().isoformat()).strip()
    mount_canon = os.path.realpath(mount_dir) if mount_dir else ""
    target_alias = str(user_alias or "").strip()
    keep_n = max(0, int(keep_slots))
    now = float(time.time() if now_ts is None else now_ts)

    convs = pool.get("conversations", {})
    if not isinstance(convs, dict):
        convs = {}

    # 1. 识别所有活跃 busy 会话（绝对禁止删除）
    protected_busy: set[str] = set()
    for cid, entry in convs.items():
        if not isinstance(entry, dict):
            continue
        try:
            bpid = int(entry.get("busy_pid") or 0)
        except (ValueError, TypeError):
            bpid = 0
        if entry.get("status") == "busy" and pid_alive(bpid):
            protected_busy.add(cid)

    # 2. 确定要保留的健康复用池槽位（按 turns 升序、最近使用降序优先保留健康低轮数槽位）
    keep_candidates: list[tuple[int, int, float, str]] = []
    for cid, entry in convs.items():
        if cid in protected_busy or not isinstance(entry, dict):
            continue
        e_alias = str(entry.get("user_alias") or "").strip()
        if target_alias and e_alias and e_alias != target_alias:
            continue
        emount = os.path.realpath(str(entry.get("mount_dir") or "")) if entry.get("mount_dir") else ""
        if mount_canon and emount and emount != mount_canon:
            continue
        last_done = entry.get("last_done")
        last_outcome = str(entry.get("last_outcome") or "")
        healthy = (last_done is not False) and (last_outcome in ("", "done"))
        if not healthy:
            continue
        try:
            turns = int(entry.get("turns") or 0)
        except (ValueError, TypeError):
            turns = 0
        try:
            ts = float(entry.get("last_used_ts") or 0.0)
        except (ValueError, TypeError):
            ts = 0.0
        keep_candidates.append((0, turns, -ts, cid))
    keep_candidates.sort()
    kept_pool_ids = [x[3] for x in keep_candidates[:keep_n]]
    kept_set = set(kept_pool_ids)

    # 3. 汇总候选集合：tasks/*.json + conv_pool.json + _pending_delete_ids
    candidates: list[str] = []
    seen: set[str] = set()

    def _add_candidate(cid: str) -> None:
        if not cid or cid in seen or cid in protected_busy or cid in kept_set:
            return
        seen.add(cid)
        candidates.append(cid)

    # 3a. 已被池淘汰但尚未从 Gemini.app 删除的溢出槽位（始终纳入清理）
    pending_overflow: list[str] = []
    for cid in pool.get("_pending_delete_ids") or []:
        if isinstance(cid, str) and cid and cid not in protected_busy and cid not in kept_set:
            pending_overflow.append(cid)
            _add_candidate(cid)

    # 3b. tasks/*.json 中记录的自动化会话（精准按日期、目录、账号过滤）
    for rec in task_records:
        cid = str(rec.get("conv_id") or "").strip()
        if not cid:
            continue
        rec_alias = str(rec.get("user_alias") or "").strip()
        if target_alias and rec_alias and rec_alias != target_alias:
            continue
        rec_mount = str(rec.get("mount_dir") or rec.get("dir") or "").strip()
        if mount_canon and rec_mount and os.path.realpath(rec_mount) != mount_canon:
            continue
        if date_str:
            started_at = str(rec.get("started_at") or "").strip()
            if not started_at.startswith(date_str):
                continue
        _add_candidate(cid)

    # 3c. conv_pool.json 中未进入 kept_set 的剩余空闲/异常槽位
    for cid, entry in convs.items():
        if cid in protected_busy or cid in kept_set or not isinstance(entry, dict):
            continue
        e_alias = str(entry.get("user_alias") or "").strip()
        if target_alias and e_alias and e_alias != target_alias:
            continue
        emount = os.path.realpath(str(entry.get("mount_dir") or "")) if entry.get("mount_dir") else ""
        if mount_canon and emount and emount != mount_canon:
            continue
        if date_str:
            try:
                ts = float(entry.get("last_used_ts") or 0.0)
            except (ValueError, TypeError):
                ts = 0.0
            if ts > 0:
                used_date = datetime.datetime.fromtimestamp(ts).date().isoformat()
                if used_date != date_str:
                    continue
        _add_candidate(cid)

    return {
        "target_date": date_str or "ALL_TRACKED",
        "mount_dir": mount_canon,
        "user_alias": target_alias,
        "keep_slots": keep_n,
        "candidate_ids": candidates,
        "kept_pool_ids": kept_pool_ids,
        "protected_busy_ids": sorted(protected_busy),
        "pending_overflow_ids": pending_overflow,
        "evaluated_at": now,
    }


def _remove_convs_from_pool_locked(pool: dict, conv_ids: list[str]) -> bool:
    if not conv_ids:
        return False
    target_set = set(conv_ids)
    changed = False
    convs = pool.get("conversations")
    if isinstance(convs, dict):
        for cid in list(target_set):
            if cid in convs:
                del convs[cid]
                changed = True
    pending = pool.get("_pending_delete_ids")
    if isinstance(pending, list):
        new_pending = [x for x in pending if x not in target_set]
        if len(new_pending) != len(pending):
            pool["_pending_delete_ids"] = new_pending
            changed = True
    return changed



def _read_local_gemini_cookie_header() -> tuple[str, str]:
    candidates: list[Path] = []
    for env_key in ("GEMINI_SUBAGENT_CONFIG_DIR", "AGX_HOME"):
        val = os.environ.get(env_key, "").strip()
        if val:
            candidates.append(Path(val).expanduser() / "cookie.txt")
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    cfg_root = Path(xdg).expanduser() if xdg else (Path.home() / ".config")
    candidates.append(cfg_root / "gemini-subagent" / "cookie.txt")
    candidates.append(cfg_root / "agx" / "cookie.txt")
    seen: set[Path] = set()
    for p in candidates:
        rp_c = p.expanduser()
        if rp_c in seen or not rp_c.is_file():
            continue
        seen.add(rp_c)
        try:
            txt = rp_c.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            continue
        if "__Secure-1PSID=" in txt:
            line = txt.splitlines()[0].strip()
            if line:
                return line, str(rp_c)
    return "", ""


def _http_batch_delete_convs(
    conv_ids: list[str],
    *,
    authuser: str | None = None,
    max_workers: int = 10,
    timeout_sec: float = 15.0,
) -> dict:
    """纯 HTTP 并发调用 Gemini Web batchexecute (GzXR5e) 批量删除会话（秒级完成，零 GUI / 零抢焦点）。"""
    import concurrent.futures
    import urllib.error
    import urllib.parse
    import urllib.request

    t0 = time.time()
    cookie_header, cookie_src = _read_local_gemini_cookie_header()
    if not cookie_header:
        return {"ok": False, "transport": "http_gzxr5e", "error": "no_local_cookie_txt", "deleted_ids": [], "failed_ids": list(conv_ids)}

    au = str(authuser if authuser is not None else os.environ.get("GEMINI_APP_RUN_DELETE_AUTHUSER", "0")).strip()
    if not au.isdigit():
        au = "0"
    ua = (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    )
    app_url = f"https://gemini.google.com/u/{au}/app" if au != "0" else "https://gemini.google.com/app"
    rpc_prefix = f"/u/{au}/_/BardChatUi" if au != "0" else "/_/BardChatUi"
    try:
        req = urllib.request.Request(
            app_url,
            headers={"Cookie": cookie_header, "User-Agent": ua, "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"},
            method="GET",
        )
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            html = resp.read().decode("utf-8", errors="replace")
    except Exception as exc:
        return {"ok": False, "transport": "http_gzxr5e", "authuser": au, "error": f"fetch_app_failed:{exc}", "deleted_ids": [], "failed_ids": list(conv_ids)}

    def _wiz(key: str) -> str:
        m = re.search(rf'"{re.escape(key)}"\s*:\s*"([^"\\]*(?:\\.[^"\\]*)*)"', html)
        if not m:
            return ""
        try:
            return json.loads(f'"{m.group(1)}"')
        except Exception:
            return m.group(1)

    snlm0e = _wiz("SNlM0e")
    bl = _wiz("cfb2h")
    fsid = _wiz("FdrFJe")
    if not snlm0e:
        return {"ok": False, "transport": "http_gzxr5e", "authuser": au, "error": "snlm0e_missing_or_expired", "deleted_ids": [], "failed_ids": list(conv_ids)}

    def _del_one(raw_cid: str) -> tuple[str, bool, str]:
        bare = raw_cid[len("sidebar.conversation."):] if raw_cid.startswith("sidebar.conversation.") else raw_cid
        if not bare:
            return raw_cid, False, "empty_id"
        payload = json.dumps([bare], separators=(",", ":"))
        freq = json.dumps([[["GzXR5e", payload, None, "generic"]]], separators=(",", ":"))
        body = urllib.parse.urlencode({"f.req": freq, "at": snlm0e}).encode("utf-8")
        qs = urllib.parse.urlencode({"rpcids": "GzXR5e", "bl": bl, "f.sid": fsid, "hl": "zh-CN", "rt": "c"})
        url = f"https://gemini.google.com{rpc_prefix}/data/batchexecute?{qs}"
        dreq = urllib.request.Request(
            url,
            data=body,
            headers={
                "Cookie": cookie_header,
                "User-Agent": ua,
                "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
                "Origin": "https://gemini.google.com",
                "Referer": "https://gemini.google.com/",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(dreq, timeout=timeout_sec) as dresp:
                txt = dresp.read().decode("utf-8", errors="replace")
                ok_one = getattr(dresp, "status", 200) == 200 and "GzXR5e" in txt and '["er",' not in txt
                return raw_cid, ok_one, "" if ok_one else txt[:120]
        except Exception as exc:
            return raw_cid, False, str(exc)[:120]

    deleted_ids: list[str] = []
    failed_ids: list[str] = []
    last_err = ""
    workers = max(1, min(int(max_workers), len(conv_ids), 16))
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
        for raw_cid, ok_one, err_one in ex.map(_del_one, conv_ids):
            if ok_one:
                deleted_ids.append(raw_cid)
            else:
                failed_ids.append(raw_cid)
                if err_one:
                    last_err = err_one
    return {
        "ok": len(failed_ids) == 0,
        "transport": "http_gzxr5e",
        "authuser": au,
        "cookie_source": cookie_src,
        "elapsed_ms": int((time.time() - t0) * 1000),
        "deleted_ids": deleted_ids,
        "not_found_ids": [],
        "skipped_busy_ids": [],
        "failed_ids": failed_ids,
        "deleted_count": len(deleted_ids),
        "error": last_err or None,
    }


def drain_pending_delete_ids(max_batch: int = 12) -> dict:
    """后台秒级批量删除已被槽位池淘汰的溢出对话：优先纯 HTTP GzXR5e（约 1 秒），无本地 Cookie 时回落单趟 AX。"""
    ensure_state_dirs()
    with fair_lock("delete-convs-auto", LOCK_PRIORITY_LOW):
        pool = load_pool()
        pending = [x for x in (pool.get("_pending_delete_ids") or []) if isinstance(x, str) and x]
        if not pending:
            return {"ok": True, "transport": "none", "deleted_ids": [], "not_found_ids": [], "skipped_busy_ids": [], "failed_ids": []}
        convs = pool.get("conversations", {})
        active_busy = {
            cid for cid, e in (convs.items() if isinstance(convs, dict) else [])
            if isinstance(e, dict) and e.get("status") == "busy" and pid_alive(int(e.get("busy_pid") or 0))
        }
        batch = [cid for cid in pending if cid not in active_busy][: max(1, int(max_batch))]
        if not batch:
            return {"ok": True, "transport": "none", "deleted_ids": [], "not_found_ids": [], "skipped_busy_ids": list(active_busy), "failed_ids": []}

        # 优先纯 HTTP GzXR5e 秒级并发删除（零 GUI / 零抢焦点）
        http_res = _http_batch_delete_convs(batch)
        if http_res.get("ok") or http_res.get("deleted_ids"):
            done_ids = list(http_res.get("deleted_ids") or [])
            if done_ids and _remove_convs_from_pool_locked(pool, done_ids):
                save_pool(pool)
            return http_res

        argv = ["delete-convs"]
        for cid in batch:
            argv += ["--conv-id", cid]
        code, resp = run_helper_json(argv, timeout_sec=min(45.0, max(15.0, 5.0 * len(batch))))
        done_ids = list(resp.get("deleted_ids") or []) + list(resp.get("not_found_ids") or [])
        if done_ids and _remove_convs_from_pool_locked(pool, done_ids):
            save_pool(pool)
        return {
            "ok": code == 0 and bool(resp.get("ok")),
            "transport": "ax_fallback",
            "deleted_ids": list(resp.get("deleted_ids") or []),
            "not_found_ids": list(resp.get("not_found_ids") or []),
            "skipped_busy_ids": list(resp.get("skipped_busy_ids") or []),
            "failed_ids": list(resp.get("failed_ids") or []),
        }


def cmd_delete_conv(args) -> int:
    cid = (getattr(args, "conv_id", None) or "").strip()
    if not cid:
        eprint("错误：delete-conv 必须指定 --conv-id <会话ID>")
        return 2
    ensure_state_dirs()
    with fair_lock("delete-conv", LOCK_PRIORITY_LOW):
        pool = load_pool()
        if reap_dead_pool_leases(pool):
            save_pool(pool)
        entry = (pool.get("conversations") or {}).get(cid)
        if isinstance(entry, dict) and entry.get("status") == "busy" and pid_alive(int(entry.get("busy_pid") or 0)):
            out = {"ok": False, "code": 13, "error": f"会话 {cid} 正在运行中，禁止删除", "skipped_busy_ids": [cid]}
            print(json.dumps(out, ensure_ascii=False))
            return 13
        code, resp = run_helper_json(["delete-conv", "--conv-id", cid], timeout_sec=20.0)
        done_ids = list(resp.get("deleted_ids") or []) + list(resp.get("not_found_ids") or [])
        if done_ids and _remove_convs_from_pool_locked(pool, done_ids):
            save_pool(pool)
    if getattr(args, "json", False):
        print(json.dumps(resp, ensure_ascii=False))
    else:
        print(resp.get("message") or resp.get("error") or f"exit {code}")
    return 0 if (code == 0 and resp.get("ok")) else (code or 14)


def cmd_cleanup_convs(args) -> int:
    """批量清理当天（或指定日期/全部已追踪）未复用与溢出自动化会话，释放 Gemini.app 侧栏与内存。"""
    ensure_state_dirs()
    all_tracked = bool(getattr(args, "all_tracked", False))
    target_date = (getattr(args, "date", None) or "").strip() or None
    mount_dir = str(Path(args.dir).expanduser().resolve()) if getattr(args, "dir", None) else ""
    keep_slots = int(getattr(args, "keep", 4) if getattr(args, "keep", None) is not None else 4)
    dry_run = bool(getattr(args, "dry_run", False))
    as_json = bool(getattr(args, "json", False))

    active_alias = ""
    try:
        rc_a, resp_a = run_helper_json(["resolve-mount", "--dir", mount_dir or str(Path.home())], timeout_sec=8.0)
        if rc_a == 0 and isinstance(resp_a, dict):
            active_alias = str(resp_a.get("active_user_alias") or "").strip()
    except Exception:
        active_alias = ""

    with fair_lock("cleanup-convs", LOCK_PRIORITY_LOW):
        pool = load_pool()
        if reap_dead_pool_leases(pool):
            save_pool(pool)
        records = _load_all_task_records()
        plan = select_cleanup_conv_ids(
            pool,
            records,
            target_date=target_date,
            all_tracked=all_tracked,
            mount_dir=mount_dir,
            user_alias=active_alias,
            keep_slots=keep_slots,
        )
        candidates = plan["candidate_ids"]
        if dry_run or not candidates:
            result = {
                "ok": True,
                "dry_run": dry_run,
                "target_date": plan["target_date"],
                "active_user_alias": active_alias,
                "keep_slots": plan["keep_slots"],
                "kept_pool_ids": plan["kept_pool_ids"],
                "protected_busy_ids": plan["protected_busy_ids"],
                "candidate_ids": candidates,
                "deleted_ids": [],
                "not_found_ids": [],
                "skipped_busy_ids": [],
                "failed_ids": [],
                "deleted_count": 0,
                "message": (
                    f"[dry-run] 计划清理 {len(candidates)} 条会话（保留复用池 {len(plan['kept_pool_ids'])} 条，保护运行中 {len(plan['protected_busy_ids'])} 条）"
                    if dry_run
                    else f"无需清理：当前匹配日期 {plan['target_date']} 无冗余自动化会话（保留复用池 {len(plan['kept_pool_ids'])} 条，保护运行中 {len(plan['protected_busy_ids'])} 条）"
                ),
            }
            if as_json:
                print(json.dumps(result, ensure_ascii=False))
            else:
                print(result["message"])
            return 0

        # 1. 优先走纯 Web HTTP batchexecute (GzXR5e) 并发批量删除（15 条约 1 秒，零 GUI / 零抢焦点）
        deleted_ids: list[str] = []
        not_found_ids: list[str] = []
        skipped_busy_ids: list[str] = []
        failed_ids: list[str] = []
        last_err = ""
        transport_used = "http_gzxr5e"
        ax_only = bool(getattr(args, "ax_only", False))
        explicit_authuser = getattr(args, "authuser", None)
        remaining_for_ax = list(candidates)

        if not ax_only:
            http_res = _http_batch_delete_convs(candidates, authuser=explicit_authuser)
            if http_res.get("ok") or http_res.get("deleted_ids"):
                deleted_ids.extend(http_res.get("deleted_ids") or [])
                remaining_for_ax = list(http_res.get("failed_ids") or [])
                if deleted_ids and _remove_convs_from_pool_locked(pool, deleted_ids):
                    save_pool(pool)
                if not remaining_for_ax:
                    last_err = ""
            else:
                transport_used = "ax_fallback"

        # 2. 仅在无可用 Web Cookie、显式 --ax-only 或存在少量 HTTP 失败项时回落单趟 AX 删除
        if remaining_for_ax:
            if not deleted_ids:
                transport_used = "ax_fallback"
            else:
                transport_used = "http_gzxr5e+ax_fallback"
            batch_size = 12
            for idx in range(0, len(remaining_for_ax), batch_size):
                chunk = remaining_for_ax[idx : idx + batch_size]
                argv = ["delete-convs"]
                for cid in chunk:
                    argv += ["--conv-id", cid]
                code, resp = run_helper_json(argv, timeout_sec=max(30.0, 6.0 * len(chunk)))
                deleted_ids.extend(resp.get("deleted_ids") or [])
                not_found_ids.extend(resp.get("not_found_ids") or [])
                skipped_busy_ids.extend(resp.get("skipped_busy_ids") or [])
                failed_ids.extend(resp.get("failed_ids") or [])
                if code != 0 and resp.get("error"):
                    last_err = str(resp.get("error"))
                done_chunk = list(resp.get("deleted_ids") or []) + list(resp.get("not_found_ids") or [])
                if done_chunk and _remove_convs_from_pool_locked(pool, done_chunk):
                    save_pool(pool)

    ok_all = len(failed_ids) == 0
    result = {
        "ok": ok_all,
        "transport": transport_used,
        "dry_run": False,
        "target_date": plan["target_date"],
        "active_user_alias": active_alias,
        "keep_slots": plan["keep_slots"],
        "kept_pool_ids": plan["kept_pool_ids"],
        "protected_busy_ids": plan["protected_busy_ids"],
        "candidate_ids": candidates,
        "deleted_ids": deleted_ids,
        "not_found_ids": not_found_ids,
        "skipped_busy_ids": skipped_busy_ids,
        "failed_ids": failed_ids,
        "deleted_count": len(deleted_ids),
        "error": last_err or None,
        "message": (
            f"批量清理完成（日期={plan['target_date']}）：已删除 {len(deleted_ids)} 条，"
            f"侧栏已不存在 {len(not_found_ids)} 条，跳过运行中 {len(skipped_busy_ids)} 条，"
            f"保留复用池 {len(plan['kept_pool_ids'])} 条，失败 {len(failed_ids)} 条"
        ),
    }
    if as_json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        print(result["message"])
    return 0 if ok_all else 14

def cmd_prepare_pool(args) -> int:
    if not args.dir:
        eprint("错误：prepare-pool 必须指定 --dir <父目录>")
        return 2
    target = Path(args.dir).expanduser().resolve()
    if not target.exists() or not target.is_dir():
        eprint(f"错误：目录不存在或不是文件夹：{target}")
        return 2
    count = max(1, int(args.count or 1))
    target_model = (getattr(args, "model", None) or os.environ.get("GEMINI_APP_RUN_MODEL") or "Neon").strip()
    ensure_state_dirs()
    rm_code, rm_data = run_helper_json(["resolve-mount", "--dir", str(target)])
    active_user_alias = str(rm_data.get("active_user_alias") or "").strip() if rm_code == 0 else ""
    created = 0
    for idx in range(count):
        slot_title = f"{target.name or 'repo'} 后台任务槽 #{idx + 1}"[:MAX_CONV_TITLE_CHARS]
        with fair_lock("prepare-pool", LOCK_PRIORITY_LOW):
            helper_argv = ["prepare-pool-slot", "--dir", str(target), "--title", slot_title]
            if target_model and target_model.lower() != "none":
                helper_argv += ["--model", target_model]
            code, data = run_helper_json(helper_argv)
            if code == 0 and data.get("ok"):
                cid = data.get("conv_id") or ""
                mount_dir = data.get("mount_dir") or str(target)
                slot_user_alias = str(data.get("active_user_alias") or active_user_alias or "").strip()
                if cid:
                    slot_title = f"{Path(mount_dir).name or 'repo'} 后台任务槽 #{idx + 1}"[:MAX_CONV_TITLE_CHARS]
                    pool = load_pool()
                    reap_dead_pool_leases(pool)
                    pool.setdefault("conversations", {})[cid] = {
                        "mount_dir": os.path.realpath(mount_dir),
                        "user_alias": slot_user_alias,
                        "status": "idle",
                        "busy_pid": 0,
                        "task_id": "",
                        "turns": 0,
                        "conv_title": slot_title,
                        "last_used_ts": time.time(),
                    }
                    save_pool(pool)
                created += 1
                acct_note = f" 账号={slot_user_alias}" if slot_user_alias else ""
                print(f"[gemini-app-run] 槽位 {idx + 1}/{count} 就绪：conv={cid or '(待发现)'}{acct_note} mount={mount_dir}")
            else:
                eprint(f"预建槽位 {idx + 1}/{count} 失败（退出码 {code}）：{data.get('error', '未知错误')}")
                return code if code != 0 else 13
    return 0 if created == count else 13


def reconcile_dead_task_done(state_file: Path, st: dict) -> bool:
    """自愈已退出任务状态：若 PID 已死且 result.md 末行已有 DONE，则回写 done 并释放租约；否则标为 exited。"""
    status = st.get("status", "unknown")
    if status not in ("queued", "dispatching", "running"):
        return False
    if pid_alive(int(st.get("pid", 0))):
        return False
    res_p = Path(st.get("result_path", "")) if st.get("result_path") else None
    done_ok, _ = check_result_done(res_p) if (res_p and res_p.is_file()) else (False, "")
    if done_ok:
        st["status"] = "done"
        st["app_state"] = "done"
        done_iso = datetime.datetime.now().isoformat(timespec="seconds")
        st["finished_at"] = st.get("finished_at") or done_iso
        st["app_checked_at"] = done_iso
        cid_done = str(st.get("conv_id") or "")
        if cid_done:
            release_pool_lease(cid_done, int(st.get("pid", 0)), last_done=True, last_outcome="done")
    else:
        st["status"] = "exited"
        st["error"] = st.get("error") or "轮询进程已异常退出"
    try:
        save_state(state_file, st)
    except OSError:
        pass
    return True


def cmd_status(args) -> int:
    ensure_state_dirs()
    files = sorted(TASKS_DIR.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    running = []
    recent = []
    now = time.time()

    for f in files:
        try:
            st = json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            continue
        status = st.get("status", "unknown")
        if status in ("queued", "dispatching", "running"):
            if reconcile_dead_task_done(f, st):
                recent.append(st)
            else:
                running.append(st)
        else:
            recent.append(st)

    queued = sorted((st for st in running if not st.get("conv_id") and st.get("status") != "running"),
                    key=lambda st: (st.get("queued_at", st.get("started_ts", 0)), st.get("pid", 0)))
    for position, st in enumerate(queued, start=1):
        since = float(st.get("queued_at", st.get("started_ts", now)))
        start_label = time.strftime("%H:%M:%S", time.localtime(since))
        print(f"排队第 {position} · 从 {start_label} 起 · [{st.get('task_id')}] {st.get('dir')}")
    running = [st for st in running if st not in queued]
    if running:
        print(f"正在运行的任务（{len(running)} 个）：")
        for st in running:
            elapsed = fmt_duration(now - float(st.get("dispatched_at", st.get("started_ts", now))))
            res_path = Path(st.get("result_path", ""))
            done_flag, detail = check_result_done(res_path) if st.get("result_path") else (False, "")
            print(
                f"  - [{st.get('task_id')}] PID={st.get('pid')} 状态={st.get('status')} "
                f"已跑={elapsed} 超时={st.get('timeout_min')}分钟"
            )
            print(f"    目录: {st.get('dir')} (挂载={st.get('mount_dir') or st.get('dir')})")
            print(f"    结果: {st.get('result_path')} ({'已完成' if done_flag else detail})")
    else:
        print("当前没有正在运行的任务。")

    show_recent = recent if args.all else recent[:5]
    if show_recent:
        print(f"\n最近任务记录（显示 {len(show_recent)} / {len(recent)} 条）：")
        for st in show_recent:
            elapsed = st.get("elapsed_sec")
            dur = fmt_duration(elapsed) if elapsed is not None else "-"
            extra = f" 原因={st['error']}" if st.get("error") else ""
            print(
                f"  - [{st.get('task_id')}] 状态={st.get('status')} 耗时={dur} "
                f"目录={st.get('dir')}{extra}"
            )
    return 0


def cmd_run(args) -> int:
    ensure_state_dirs()

    project_dir = Path(args.dir).expanduser().resolve()
    if not project_dir.exists() or not project_dir.is_dir():
        eprint(f"错误：项目文件夹不存在或不是目录：{project_dir}")
        return 2

    brief_src = Path(args.brief).expanduser().resolve()
    if not brief_src.exists() or not brief_src.is_file():
        eprint(f"错误：任务书文件不存在：{brief_src}")
        return 2

    if args.timeout <= 0:
        eprint("错误：--timeout 必须大于 0（单位：分钟）")
        return 2

    allow_open_panel = bool(
        args.allow_open_panel or os.environ.get("GEMINI_APP_RUN_ALLOW_OPEN_PANEL") == "1"
    )
    allow_folder_menu = bool(
        args.allow_folder_menu or os.environ.get("GEMINI_APP_RUN_ALLOW_FOLDER_MENU") == "1"
    )

    # 先只读解析最深已连接父目录（不碰 Gemini UI、不抢前台）
    queued_ts = time.time()
    dispatch_timeout_sec = get_dispatch_timeout_sec()
    dispatch_deadline_ts = queued_ts + dispatch_timeout_sec
    res_code, res_mount = run_helper_json(
        ["resolve-mount", "--dir", str(project_dir)],
        timeout_sec=min(get_helper_call_timeout_sec(), dispatch_timeout_sec),
    )
    mount_mode = res_mount.get("folder_mode", "unconnected") if res_code == 0 and res_mount.get("ok") else "unconnected"
    mount_dir = res_mount.get("mount_dir", "") if mount_mode in ("exact", "parent") else ""
    active_user_alias = str(res_mount.get("active_user_alias") or "").strip() if res_code == 0 else ""
    other_accounts_with_dir = _extract_other_accounts_with_dir(res_mount) if res_code == 0 else []
    network_mounted_folders = _extract_network_mounted_folders(res_mount) if res_code == 0 else []

    try:
        task_id, task_dir = create_task_dir(project_dir)
        brief_dst = task_dir / "brief.md"
        result_path = task_dir / "result.md"
        shutil.copy2(brief_src, brief_dst)
    except OSError as exc:
        eprint(f"错误：创建任务目录或拷贝任务书失败：{exc}")
        return 2

    target_conv_id = (getattr(args, "conv_id", None) or "").strip()
    target_model = (getattr(args, "model", None) or os.environ.get("GEMINI_APP_RUN_MODEL") or "Neon").strip()
    line_name = (getattr(args, "line", None) or "").strip()
    app_tag = (getattr(args, "app_tag", None) or "").strip()
    conv_title = (getattr(args, "conv_title", None) or "").strip()[:MAX_CONV_TITLE_CHARS]
    if not conv_title:
        if line_name:
            conv_title = format_conv_title(line_name, brief_src.stem, app_tag or task_id[-APP_TAG_LEN:])
        else:
            conv_title = extract_conv_title_from_brief(brief_dst, brief_src.stem)
    prompt = (
        build_followup_prompt(project_dir, mount_dir, task_id)
        if target_conv_id
        else build_prompt(project_dir, mount_dir, task_id, task_title=conv_title)
    )
    requested_model_tier = detect_brief_model_tier(brief_dst)
    model_probe = {"model_readable": False, "model_tier": "", "message": "probe_disabled"} if os.environ.get("GEMINI_APP_PROBE_MODEL") == "0" else probe_model_tier()
    if requested_model_tier == "strongest" and not model_probe.get("model_readable"):
        eprint(f"[gemini-app-run] 提示：任务书标记 [重]/[方案]（期望最强思考档），但 Gemini.app 模型档位 AX 不可读：{model_probe.get('message')}")
    quality_gate_enabled = _should_enable_quality_gate(args, brief_dst)

    started_ts = queued_ts
    # 依据: --timeout 单位为分钟，换算为秒（60.0）作为基础时限。
    base_timeout_sec = args.timeout * 60.0
    rename_ok = False
    rename_err = ""
    state_file = TASKS_DIR / f"{task_id}-{os.getpid()}.json"
    state = {
        "line": line_name,
        "app_tag": app_tag,
        "conv_title": conv_title,
        "task_id": task_id,
        "pid": os.getpid(),
        "status": "queued",
        "app_state": "queued",
        "continue_count": 0,  # 依据: 续跑次数初值为 0
        "steered": 0,  # 依据: 中途插话次数初值为 0
        "extended": 0,  # 依据: 自动延时次数初值为 0
        "quality_followups": 0,  # 依据: 交回自检追问轮数初值为 0
        "requested_model_tier": requested_model_tier,
        "model_readable": bool(model_probe.get("model_readable", False)),
        "model_tier": str(model_probe.get("model_tier") or ""),
        "model_note": str(model_probe.get("message") or ""),
        "app_checked_at": "",
        "dir": str(project_dir),
        "mount_dir": mount_dir or str(project_dir),
        "user_alias": active_user_alias,
        "brief_src": str(brief_src),
        "brief_copy": str(brief_dst),
        "result_path": str(result_path),
        "prompt": prompt,
        "timeout_min": args.timeout,
        "started_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "started_ts": started_ts,
        "queued_at": queued_ts,
    }
    save_state(state_file, state)

    # 未命中任何已连接父目录且未显式允许 open-panel：在碰 UI 之前直接快速失败，保证零前台打扰
    if mount_mode == "unconnected" and not allow_open_panel:
        connected = res_mount.get("connected_folders") or []
        other_aliases = _format_other_account_aliases(other_accounts_with_dir)
        suggestion = suggest_bind_root(project_dir)
        acct_hint = ""
        if other_aliases:
            acct_desc = active_user_alias or "当前激活账号"
            acct_hint = (
                f"当前激活账号 {acct_desc} 尚未连接该目录，账号 {', '.join(other_aliases)} 已绑定；"
                f"可切回 {', '.join(other_aliases)}，或运行 `gemini-subagent bind-folder --dir {project_dir}` 引导绑定。"
            )
        net_hint = (
            f" 另检测到网络挂载目录 ({', '.join(network_mounted_folders)})，建议优先使用本地 SSD 目录。"
            if network_mounted_folders
            else ""
        )
        err_msg = (
            f"目标目录 {project_dir} 不在任何已连接父目录内（当前已连接 {len(connected)} 个）。"
            f"{acct_hint}"
            f"为避免弹出系统选择框抢占前台，默认禁止走 open-panel；"
            f"推荐运行 `gemini-subagent bind-folder --dir {project_dir}`"
            f"（智能推荐绑定目录：{suggestion['suggested_root']}）"
            f"或 `{SCRIPT_DIR / 'gemini-app-run'} connect-folder --guided --dir {project_dir}`"
            f"（亦可使用 setup-roots 预连 {' 与 '.join(DEFAULT_PARENT_ROOTS)}，或显式加 --allow-open-panel）。{net_hint}"
        )
        state["status"] = "failed"
        state["app_state"] = "failed"
        state["app_checked_at"] = datetime.datetime.now().isoformat(timespec="seconds")
        state["error"] = err_msg
        state["exit_code"] = 13
        state["elapsed_sec"] = round(time.time() - started_ts, 2)
        save_state(state_file, state)
        eprint(f"派发失败（退出码 13）：{err_msg}")
        return 13

    leased_conv_id: str | None = None
    my_pid = os.getpid()
    def handle_signal(signum, _frame):
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        not_started = not (leased_conv_id or state.get("conv_id"))
        if signum == signal.SIGTERM and not_started:
            state["status"] = "failed"
            state["app_state"] = "failed"
            state["app_checked_at"] = datetime.datetime.now().isoformat(timespec="seconds")
            state["exit_code"] = 13
            state["error"] = f"派发未开工前收到信号 {signum} 中断，退出 13 供上层重试或回落"
            state["elapsed_sec"] = round(time.time() - started_ts, 2)
            try:
                save_state(state_file, state)
            except OSError:
                pass
            eprint(f"\n派发未开工前收到信号 {signum}，退出 13 供上层重试或回落（任务 {task_id}）")
            sys.exit(13)
        state["stop_verified"] = stop_active_conversation(leased_conv_id or state.get("conv_id", ""))
        release_pool_lease(leased_conv_id, my_pid, last_done=False, last_outcome="cancelled")
        state["status"] = "cancelled"
        state["error"] = f"收到信号 {signum} 中断"
        state["exit_code"] = 130
        elapsed_now = round(time.time() - started_ts, 2)
        state["elapsed_sec"] = elapsed_now
        state["generate_seconds"] = elapsed_now
        try:
            save_state(state_file, state)
        except OSError:
            pass
        eprint(f"\n已中断任务 {task_id}（信号 {signum}）")
        sys.exit(130)

    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)

    poll_sec = max(MIN_POLL_SEC, float(args.poll))

    # 串行化 UI 派发 + 原子租用 conv_pool 槽位，避免多进程（最多 15 并发槽）同时操作 AX 树或串话
    code = 13
    resp: dict = {}
    redispatch_count = 0
    force_new_conv = False
    local_excluded_convs: set[str] = set()
    dispatch_enter_ts: float | None = None
    if target_conv_id:
        with fair_lock("followup-dispatch", LOCK_PRIORITY_LOW, deadline_ts=dispatch_deadline_ts) as locked:
            if not locked:
                code = 13
                resp = {"ok": False, "code": 13, "error": f"等待派发锁超时（超过 {fmt_duration(dispatch_timeout_sec)} 未拿到会话）"}
            else:
                if dispatch_enter_ts is None:
                    dispatch_enter_ts = time.time()
                pool = load_pool()
                if reap_dead_pool_leases(pool):
                    save_pool(pool)
                restarted_app, _restart_info = maybe_auto_restart_gemini_app_locked(pool, trigger="dispatch")
                if restarted_app:
                    pool = load_pool()
                    if reap_dead_pool_leases(pool):
                        save_pool(pool)
                healthy, h_code, h_err, _ = check_conv_health_locked(target_conv_id, pool)
                if not healthy:
                    code = h_code
                    resp = {"ok": False, "code": h_code, "error": h_err, "conv_id": target_conv_id}
                else:
                    rem_dispatch = dispatch_deadline_ts - time.time()
                    if rem_dispatch <= 0:
                        code = 13
                        resp = {"ok": False, "code": 13, "error": f"派发阶段超时（超过 {fmt_duration(dispatch_timeout_sec)} 未拿到会话）"}
                    else:
                        target_mount = mount_dir or str(project_dir)
                        c_code, c_resp = run_helper_json([
                            "continue-conv",
                            "--conv-id", target_conv_id,
                            "--mount-dir", target_mount,
                            "--prompt", prompt,
                            "--model", target_model,
                        ], timeout_sec=min(get_helper_call_timeout_sec(), rem_dispatch))
                        if c_code == 0 and c_resp.get("ok") and c_resp.get("continued"):
                            code = 0
                            resp = dict(c_resp)
                            resp["dispatch_mode"] = "followup"
                            resp["conv_id"] = target_conv_id
                            resp.setdefault("mount_dir", target_mount)
                            actual_mount_now = os.path.realpath(resp.get("mount_dir") or target_mount)
                            convs = pool.setdefault("conversations", {})
                            prev_entry = convs.get(target_conv_id) or {}
                            prev_turns = int(prev_entry.get("turns") or 0)
                            eff_user_alias = str(
                                c_resp.get("active_user_alias")
                                or active_user_alias
                                or prev_entry.get("user_alias")
                                or ""
                            ).strip()
                            convs[target_conv_id] = {
                                "mount_dir": actual_mount_now,
                                "user_alias": eff_user_alias,
                                "status": "busy",
                                "busy_pid": my_pid,
                                "task_id": task_id,
                                "turns": prev_turns + 1,
                                "last_used_ts": time.time(),
                                "last_done": False,
                                "last_outcome": "running",
                            }
                            eff_title = conv_title or str(prev_entry.get("conv_title") or "")
                            eff_tag = app_tag or str(prev_entry.get("app_tag") or "")
                            if eff_title:
                                convs[target_conv_id]["conv_title"] = eff_title
                            if eff_tag:
                                convs[target_conv_id]["app_tag"] = eff_tag
                            save_pool(pool)
                            leased_conv_id = target_conv_id
                        else:
                            if c_resp.get("timeout"):
                                code = 13
                                err_f = c_resp.get("error") or f"派发阶段超时（超过 {fmt_duration(dispatch_timeout_sec)} 未拿到会话）"
                            elif c_resp.get("needs_attention"):
                                code = EXIT_CODE_NEEDS_ATTENTION
                                err_f = f"原会话 {target_conv_id} 处于「需要注意」(等人确认)，无法追问，请改用新派"
                            elif c_resp.get("in_progress"):
                                code = EXIT_CODE_CONV_UNHEALTHY
                                err_f = f"原会话 {target_conv_id} 仍在运行中，无法追问，请改用新派"
                            else:
                                code = c_code if c_code != 0 else EXIT_CODE_CONV_UNHEALTHY
                                err_f = f"{c_resp.get('error') or c_resp.get('message') or '同一对话追问失败'}，请改用新派"
                            resp = {"ok": False, "code": code, "error": err_f, "conv_id": target_conv_id}
    else:
        while True:
            if time.time() >= dispatch_deadline_ts:
                code = 13
                resp = {"ok": False, "code": 13, "error": f"派发阶段超时（超过 {fmt_duration(dispatch_timeout_sec)} 未拿到会话）"}
                break

            # 第 1 步（短锁）：读取会话池并回收死租约，立刻放锁
            pref_candidates: list[str] = []
            excl_candidates: list[str] = []
            with fair_lock("pool-read", LOCK_PRIORITY_LOW, deadline_ts=dispatch_deadline_ts) as locked:
                if not locked:
                    code = 13
                    resp = {"ok": False, "code": 13, "error": f"等待派发锁超时（超过 {fmt_duration(dispatch_timeout_sec)} 未拿到会话）"}
                    break
                if dispatch_enter_ts is None:
                    dispatch_enter_ts = time.time()
                pool = load_pool()
                if reap_dead_pool_leases(pool):
                    save_pool(pool)
                restarted_app, _restart_info = maybe_auto_restart_gemini_app_locked(pool, trigger="dispatch")
                if restarted_app:
                    pool = load_pool()
                    if reap_dead_pool_leases(pool):
                        save_pool(pool)
                classified_read = classify_pool_slots(
                    pool,
                    mount_dir or str(project_dir),
                    user_alias=active_user_alias or None,
                )
                if classified_read["mutated"]:
                    save_pool(pool)
                pref_candidates = classified_read["usable_idle_ids"]
                excl_candidates = classified_read["excluded_ids"]
                if force_new_conv:
                    pref_candidates = []
                    excl_candidates = sorted(set(excl_candidates) | set(pool.get("conversations", {}).keys()) | local_excluded_convs)

            # 第 2 步（分步短锁）：候选预检每次只占一把单次查询锁，查完立刻放锁让高优状态/停对话插队
            prechecked_bad: set[str] = set()
            if not force_new_conv and pref_candidates:
                checks_done = 0
                found_healthy = False
                for cid in pref_candidates:
                    if found_healthy or checks_done >= MAX_LIVE_CONV_CHECKS:
                        break
                    rem = dispatch_deadline_ts - time.time()
                    if rem <= 0:
                        break
                    chk_timeout = min(get_helper_conv_status_timeout_sec(), max(MIN_HELPER_CALL_TIMEOUT_SEC, rem))
                    checks_done += 1
                    with fair_lock("precheck-conv-status", LOCK_PRIORITY_LOW, deadline_ts=dispatch_deadline_ts) as locked_chk:
                        if not locked_chk:
                            break
                        chk_code, chk_data = run_helper_json(["conv-status", "--conv-id", cid], timeout_sec=chk_timeout)
                        if chk_data.get("timeout"):
                            prechecked_bad.add(cid)
                            eprint(f"[gemini-app-run] 跳过候选复用会话 {cid}：实时 conv-status 查询超时。")
                        elif chk_code == 0 and chk_data.get("ok") and chk_data.get("conv_found"):
                            if chk_data.get("needs_attention"):
                                prechecked_bad.add(cid)
                                p_now = load_pool()
                                entry = p_now.get("conversations", {}).get(cid)
                                if isinstance(entry, dict):
                                    entry["last_done"] = False
                                    entry["last_outcome"] = "needs_attention"
                                    save_pool(p_now)
                                eprint(f"[gemini-app-run] 跳过候选复用会话 {cid}：实时状态为「需要注意」(等人确认)。")
                            elif chk_data.get("in_progress"):
                                prechecked_bad.add(cid)
                                eprint(f"[gemini-app-run] 跳过候选复用会话 {cid}：实时状态仍为「进行中」。")
                            else:
                                found_healthy = True
                        else:
                            found_healthy = True

            if time.time() >= dispatch_deadline_ts:
                code = 13
                resp = {"ok": False, "code": 13, "error": f"派发阶段超时（超过 {fmt_duration(dispatch_timeout_sec)} 未拿到会话）"}
                break

            # 第 3 步（短锁派发）：重新读池过滤间隙被抢走的会话，--skip-post-wait 把等生成开始移出锁外
            with fair_lock("dispatch", LOCK_PRIORITY_LOW, deadline_ts=dispatch_deadline_ts) as locked:
                if not locked:
                    code = 13
                    resp = {"ok": False, "code": 13, "error": f"等待派发锁超时（超过 {fmt_duration(dispatch_timeout_sec)} 未拿到会话）"}
                    break
                pool = load_pool()
                if reap_dead_pool_leases(pool):
                    save_pool(pool)
                restarted_app, _restart_info = maybe_auto_restart_gemini_app_locked(pool, trigger="dispatch")
                if restarted_app:
                    pool = load_pool()
                    if reap_dead_pool_leases(pool):
                        save_pool(pool)
                classified_dispatch = classify_pool_slots(
                    pool,
                    mount_dir or str(project_dir),
                    user_alias=active_user_alias or None,
                )
                if classified_dispatch["mutated"]:
                    save_pool(pool)
                preferred_convs = classified_dispatch["usable_idle_ids"]
                excluded_convs = classified_dispatch["excluded_ids"]
                if force_new_conv:
                    preferred_convs = []
                    excluded_convs = sorted(set(excluded_convs) | set(pool.get("conversations", {}).keys()) | local_excluded_convs)
                else:
                    excluded_set = set(excluded_convs) | set(excl_candidates) | local_excluded_convs | prechecked_bad
                    preferred_convs = [c for c in preferred_convs if c not in excluded_set]
                    excluded_convs = sorted(excluded_set)

                rem_dispatch = dispatch_deadline_ts - time.time()
                if rem_dispatch <= 0:
                    code = 13
                    resp = {"ok": False, "code": 13, "error": f"派发阶段超时（超过 {fmt_duration(dispatch_timeout_sec)} 未拿到会话）"}
                else:
                    will_reuse_slot = (not force_new_conv) and bool(preferred_convs)
                    dispatch_prompt = build_prompt(
                        project_dir,
                        mount_dir,
                        task_id,
                        task_title=conv_title,
                        is_reused_slot=will_reuse_slot,
                    )
                    state["prompt"] = dispatch_prompt
                    helper_args = ["dispatch", "--dir", str(project_dir), "--prompt", dispatch_prompt, "--skip-post-wait", "--model", target_model]
                    if mount_dir:
                        helper_args += ["--mount-dir", mount_dir]
                    for cid in preferred_convs:
                        helper_args += ["--preferred-conv", cid]
                    for cid in excluded_convs:
                        helper_args += ["--exclude-conv", cid]
                    if allow_folder_menu or force_new_conv:
                        helper_args.append("--allow-folder-menu")
                    if allow_open_panel:
                        helper_args.append("--allow-open-panel")

                    code, resp = run_helper_json(
                        helper_args,
                        timeout_sec=min(get_helper_call_timeout_sec(), rem_dispatch),
                    )
                    if _apply_stale_preferred_pruning(pool, resp.get("stale_preferred_conv_ids"), local_excluded_convs):
                        save_pool(pool)
                    if code == 0 and resp.get("ok"):
                        cid = resp.get("conv_id") or ""
                        actual_mount_now = os.path.realpath(resp.get("mount_dir") or mount_dir or str(project_dir))
                        if cid:
                            convs = pool.setdefault("conversations", {})
                            prev_entry = convs.get(cid) or {}
                            prev_turns = int(prev_entry.get("turns") or 0)
                            eff_user_alias = str(
                                resp.get("active_user_alias")
                                or active_user_alias
                                or prev_entry.get("user_alias")
                                or ""
                            ).strip()
                            convs[cid] = {
                                "mount_dir": actual_mount_now,
                                "user_alias": eff_user_alias,
                                "status": "busy",
                                "busy_pid": my_pid,
                                "task_id": task_id,
                                "turns": prev_turns + 1,
                                "last_used_ts": time.time(),
                                "last_done": False,
                                "last_outcome": "running",
                                "stale_miss_count": 0,
                            }
                            if conv_title:
                                convs[cid]["conv_title"] = conv_title
                            if app_tag:
                                convs[cid]["app_tag"] = app_tag
                            save_pool(pool)
                            leased_conv_id = cid
                    elif code == 14 and resp.get("dispatch_mode", "reuse") != "new_menu" and redispatch_count < MAX_REDISPATCH_NEW_CONV:
                        bad_cid = resp.get("conv_id") or ""
                        if bad_cid:
                            local_excluded_convs.add(bad_cid)
                            entry = pool.get("conversations", {}).get(bad_cid)
                            if isinstance(entry, dict):
                                entry["last_done"] = False
                                entry["last_outcome"] = "failed"
                                save_pool(pool)

            if code == 0 and resp.get("ok"):
                break
            if time.time() >= dispatch_deadline_ts:
                code = 13
                if not resp.get("error"):
                    resp = {"ok": False, "code": 13, "error": f"派发阶段超时（超过 {fmt_duration(dispatch_timeout_sec)} 未拿到会话）"}
                break
            if code == 14 and resp.get("dispatch_mode", "reuse") != "new_menu" and redispatch_count < MAX_REDISPATCH_NEW_CONV:
                redispatch_count += 1
                if allow_folder_menu:
                    force_new_conv = True
                    mode_hint = "改开新对话重派"
                else:
                    force_new_conv = False
                    mode_hint = "零弹窗改换其他空闲槽位重派"
                eprint(
                    f"[gemini-app-run] 警告：任务 {task_id} 派发发送失败（退出码 14），"
                    f"{mode_hint}（第 {redispatch_count}/{MAX_REDISPATCH_NEW_CONV} 次）。"
                )
                continue
            if code == 13 and resp.get("pool_all_busy") and time.time() < dispatch_deadline_ts:
                # 依据: 启用 steer-file 时轮询间隔上限 2.0s，确保中途插话及时响应且不过度占 CPU。
                time.sleep(min(poll_sec, 2.0))
                continue
            break

    if code == 0 and resp.get("ok") and not (leased_conv_id or resp.get("conv_id")):
        code = 13
        resp = {"ok": False, "error": "派发未拿到 conv_id"}
    if code != 0 or not resp.get("ok"):
        release_pool_lease(leased_conv_id, my_pid, last_done=False, last_outcome="failed")
        err_msg = resp.get("error") or f"派发任务失败（退出码 {code}）"
        state["status"] = "failed"
        state["app_state"] = "failed"
        state["app_checked_at"] = datetime.datetime.now().isoformat(timespec="seconds")
        state["error"] = err_msg
        state["exit_code"] = code if code != 0 else 14
        state["redispatch_count"] = redispatch_count
        state["elapsed_sec"] = round(time.time() - started_ts, 2)
        save_state(state_file, state)
        eprint(f"派发失败（退出码 {state['exit_code']}）：{err_msg}")
        return state["exit_code"]

    fg_sec = float(resp.get("foreground_sec", 0.0) or 0.0)
    folder_mode = resp.get("folder_mode", "")
    actual_mount = resp.get("mount_dir") or mount_dir or str(project_dir)
    backup_skipped = bool(resp.get("backup_skipped", False))
    dispatch_mode = resp.get("dispatch_mode", "reuse")
    started_ts = time.time()
    if dispatch_enter_ts is None:
        dispatch_enter_ts = queued_ts
    queue_wait_sec_val = round(max(0.0, dispatch_enter_ts - queued_ts), 2)
    dispatch_sec_val = round(max(0.0, started_ts - dispatch_enter_ts), 2)
    queue_sec_val = round(max(0.0, started_ts - queued_ts), 2)
    deadline_ts = started_ts + base_timeout_sec
    max_deadline_ts = started_ts + base_timeout_sec * MAX_TIMEOUT_MULTIPLIER
    state.update(dispatched_at=started_ts, started_ts=started_ts, deadline_ts=deadline_ts,
                 started_at=datetime.datetime.now().isoformat(timespec="seconds"),
                 queue_seconds=queue_sec_val, queue_wait_seconds=queue_wait_sec_val,
                 dispatch_seconds=dispatch_sec_val)
    state["status"] = "running"
    state["app_state"] = "working"
    state["app_checked_at"] = datetime.datetime.now().isoformat(timespec="seconds")
    state["foreground_sec"] = fg_sec
    state["folder_mode"] = folder_mode
    state["dispatch_mode"] = dispatch_mode
    state["target_model"] = target_model
    if resp.get("model_tier"):
        state["model_tier"] = str(resp["model_tier"])
        state["model_readable"] = bool(resp.get("model_readable", True))
        state["model_note"] = "读取到模型档位控件"
    state["conv_id"] = leased_conv_id or resp.get("conv_id") or ""
    state["conv_title"] = conv_title
    state["app_tag"] = app_tag
    if conv_title:
        state["rename_ok"] = rename_ok
        if rename_err:
            state["rename_error"] = rename_err
    state["mount_dir"] = actual_mount
    state["prev_app"] = resp.get("prev_app", "")
    state["backup_skipped"] = backup_skipped
    state["backup_skipped_count"] = 1 if backup_skipped else 0
    state["continue_count"] = 0
    touch_alive_file(task_dir)
    desktop_restored = bool(resp.get("desktop_restored", False))
    gemini_prev_state = resp.get("gemini_prev_state") or ""
    restore_steps = resp.get("restore_steps") or []
    restore_sec = resp.get("restore_sec")
    state["desktop_restored"] = desktop_restored
    state["gemini_prev_state"] = gemini_prev_state
    state["restore_steps"] = restore_steps
    if restore_sec is not None:
        state["restore_sec"] = restore_sec
    save_state(state_file, state)

    skip_note = "，已后台跳过备份上限提示" if backup_skipped else ""
    conv_note = f"，会话={leased_conv_id}" if leased_conv_id else ""
    restore_note = ""
    if dispatch_mode == "new_menu" or desktop_restored:
        rsec_str = f"{float(restore_sec):.2f}s" if restore_sec is not None else "0.00s"
        steps_str = ",".join(restore_steps) if restore_steps else "none"
        restore_note = f"，桌面恢复={desktop_restored}(原态={gemini_prev_state or 'unknown'},步骤={steps_str},耗时={rsec_str})"
    eprint(
        f"[gemini-app-run] 任务 {task_id} 已后台派发（模式={dispatch_mode}，目录挂载={folder_mode} -> {actual_mount}"
        f"{conv_note}，占用前台 {fg_sec:.2f}s{skip_note}{restore_note}），等待 {result_path} 出现末行 DONE（超时 {args.timeout} 分钟）..."
    )

    backup_check_sec = max(10.0, get_backup_check_interval_sec())
    last_backup_check_ts = time.time()
    backup_checks_done = 0
    max_backup_checks = int(os.environ.get("GEMINI_APP_RUN_MAX_BACKUP_CHECKS", "3") or "3")
    continue_check_sec = get_continue_check_interval_sec()
    conv_lost_threshold_sec = get_conv_lost_threshold_sec()
    needs_attention_fail_sec = get_needs_attention_fail_sec()
    last_continue_check_ts = time.time()
    conv_not_found_since: float | None = None
    needs_attention_since: float | None = None
    lock_busy_since: float | None = None
    lock_busy_alerted = False
    lock_busy_alert_sec = get_lock_busy_alert_sec()
    continue_count = 0
    no_progress_continue_count = 0
    # 依据: 环境变量仅用于单测覆盖总续跑硬上限，默认 12 次且至少 1 次
    max_total_continue_count = max(1, int(os.environ.get("GEMINI_APP_RUN_MAX_TOTAL_CONTINUE", str(MAX_TOTAL_CONTINUE_COUNT))))
    continue_send_fail_count = 0
    steered_count = 0  # 依据: 中途插话次数初值为 0
    extended_count = 0  # 依据: 自动延时次数初值为 0
    quality_followup_count = 0  # 依据: 交回自检追问轮数初值为 0
    active_conv_id = leased_conv_id or resp.get("conv_id") or ""
    steer_file_raw = (getattr(args, "steer_file", None) or os.environ.get("GEMINI_APP_STEER_FILE", "")).strip()
    steer_file = Path(steer_file_raw) if steer_file_raw else None
    extend_active_window_sec = get_extend_active_window_sec()
    extend_step_sec = get_extend_step_sec()
    alive_path = task_dir / ALIVE_FILENAME
    initial_alive_mtime = alive_path.stat().st_mtime if alive_path.is_file() else 0.0
    last_result_size = result_path.stat().st_size if result_path.is_file() else 0
    last_result_grow_ts = 0.0
    activity_file = os.environ.get("GEMINI_APP_ACTIVITY_FILE")
    last_checked_file_activity = latest_task_dir_mtime(task_dir)
    last_progress_result_size = last_result_size
    last_progress_file_activity = last_checked_file_activity
    lease_last_done = False
    lease_last_outcome = "unfinished"
    try:
        while True:
            if result_path.is_file():
                try:
                    cur_sz = result_path.stat().st_size
                    if cur_sz > last_result_size:
                        last_result_size = cur_sz
                        last_result_grow_ts = time.time()
                        if cur_sz > last_progress_result_size and no_progress_continue_count > 0:
                            no_progress_continue_count = 0
                            last_progress_result_size = cur_sz
                except OSError:
                    pass
            done, detail = check_result_done(result_path)
            if done:
                time.sleep(DONE_RECHECK_DELAY_SEC)
                done2, _ = check_result_done(result_path)
                if done2:
                    if quality_gate_enabled:
                        q_ok, q_issues = check_result_quality(result_path, brief_dst, project_dir)
                        if not q_ok:
                            if quality_followup_count < MAX_QUALITY_FOLLOWUPS and active_conv_id:
                                quality_followup_count += 1
                                strip_trailing_done(result_path)
                                q_prompt = build_quality_followup_prompt(project_dir, actual_mount, task_id, q_issues, quality_followup_count)
                                q_code, q_data = continue_conv_locked(active_conv_id, actual_mount, q_prompt)
                                state["quality_followups"] = quality_followup_count
                                state["quality_issues"] = q_issues
                                state["app_checked_at"] = datetime.datetime.now().isoformat(timespec="seconds")
                                if q_code == 0 and q_data.get("ok") and q_data.get("continued"):
                                    touch_alive_file(task_dir)
                                    state["app_state"] = "working"
                                    save_state(state_file, state)
                                    eprint(f"[gemini-app-run] 任务 {task_id} 交回自检未过（{'；'.join(q_issues)}），已同会话追问第 {quality_followup_count}/{MAX_QUALITY_FOLLOWUPS} 轮。")
                                    continue
                                eprint(f"[gemini-app-run] 警告：任务 {task_id} 交回自检追问发送失败（退出码 {q_code}），降级为 partial 交回。")
                            downgrade_result_to_partial(result_path, q_issues)
                            state["quality_downgraded"] = True
                            state["quality_issues"] = q_issues
                            eprint(f"[gemini-app-run] 任务 {task_id} 追问 {quality_followup_count}/{MAX_QUALITY_FOLLOWUPS} 轮后仍未达标，已降级为 状态: partial 交回主线。")
                    lease_last_done = True
                    lease_last_outcome = "done"
                    elapsed = round(time.time() - started_ts, 2)
                    done_iso = datetime.datetime.now().isoformat(timespec="seconds")
                    state["status"] = "done"
                    state["app_state"] = "done"
                    state["app_checked_at"] = done_iso
                    state["finished_at"] = done_iso
                    state["elapsed_sec"] = elapsed
                    state["generate_seconds"] = elapsed
                    state["continue_count"] = continue_count
                    state["redispatch_count"] = redispatch_count
                    state["steered"] = steered_count
                    state["extended"] = extended_count
                    state["quality_followups"] = quality_followup_count
                    save_state(state_file, state)
                    eprint(f"[gemini-app-run] 任务 {task_id} 完成，耗时 {fmt_duration(elapsed)}（排队 {queue_sec_val:.1f}s / 派发 {dispatch_sec_val:.1f}s / 生成 {elapsed:.1f}s）。")
                    print(str(result_path))
                    return 0

            if steer_file and steer_file.is_file() and active_conv_id:
                try:
                    steer_msg = steer_file.read_text(encoding="utf-8", errors="replace").strip()
                except OSError:
                    steer_msg = ""
                consumed_name = steer_file.with_name(f"{steer_file.name}.{steered_count + 1}.done")
                try:
                    steer_file.replace(consumed_name)
                except OSError:
                    try:
                        steer_file.unlink()
                    except OSError:
                        pass
                if steer_msg:
                    steer_prompt = build_steer_prompt(project_dir, actual_mount, task_id, steer_msg)
                    ok_s, err_s, _ = steer_conv_locked(active_conv_id, actual_mount, steer_prompt)
                    if ok_s:
                        steered_count += 1
                        state["steered"] = steered_count
                        state["app_state"] = "working"
                        state["app_checked_at"] = datetime.datetime.now().isoformat(timespec="seconds")
                        touch_alive_file(task_dir)
                        save_state(state_file, state)
                        eprint(f"[gemini-app-run] 任务 {task_id} 已执行第 {steered_count} 次中途插话（会话={active_conv_id}），继续等待结果...")
                    else:
                        eprint(f"[gemini-app-run] 警告：任务 {task_id} 中途插话失败：{err_s}")

            now = time.time()
            if now >= deadline_ts:
                cur_alive_mtime = 0.0
                if alive_path.is_file():
                    try:
                        cur_alive_mtime = alive_path.stat().st_mtime
                    except OSError:
                        cur_alive_mtime = 0.0
                alive_recent = cur_alive_mtime > initial_alive_mtime and (now - cur_alive_mtime) <= extend_active_window_sec
                result_recent = last_result_grow_ts > 0.0 and (now - last_result_grow_ts) <= extend_active_window_sec
                file_at = read_json(Path(activity_file)).get("at", 0) if activity_file else 0
                files_recent = file_at >= started_ts and (now - file_at) <= extend_active_window_sec
                # 依据: 1e-6 为浮点边界容差，防止浮点舍入导致超过 3 倍上限后再延一次。
                if (alive_recent or result_recent or files_recent) and deadline_ts < max_deadline_ts - 1e-6:
                    deadline_ts = min(max_deadline_ts, deadline_ts + extend_step_sec)
                    extended_count += 1
                    state["extended"] = extended_count
                    state["deadline_ts"] = deadline_ts
                    save_state(state_file, state)
                    eprint(
                        f"[gemini-app-run] 任务 {task_id} 仍在产出，自动延长时限"
                        f"（第 {extended_count} 次，延长至总计 {fmt_duration(deadline_ts - started_ts)}）。"
                    )
                    continue
                lease_last_done = False
                lease_last_outcome = "timeout"
                state["stop_verified"] = stop_active_conversation(active_conv_id)
                elapsed = round(now - started_ts, 2)
                reason = f"等待超时（已等 {args.timeout} 分钟，实际 {fmt_duration(elapsed)}）：{detail}"
                state["status"] = "timeout"
                if state.get("app_state") != "lost":
                    state["app_state"] = "failed"
                state["app_checked_at"] = datetime.datetime.now().isoformat(timespec="seconds")
                state["error"] = reason
                state["exit_code"] = 124
                state["continue_count"] = continue_count
                state["redispatch_count"] = redispatch_count
                state["steered"] = steered_count
                state["extended"] = extended_count
                state["quality_followups"] = quality_followup_count
                state["elapsed_sec"] = elapsed
                state["generate_seconds"] = elapsed
                save_state(state_file, state)
                eprint(f"错误（退出码 124）：{reason}")
                eprint(f"  任务书副本：{brief_dst}")
                eprint(f"  期望结果路径：{result_path}")
                return 124

            # 备份上限卡片只会在派发初期出现；一旦 result.md 已有产出或已完成前 3 次检查即停止轮询，避免每 5s 持续刷 AX IPC 拖累系统输入法
            result_has_output = result_path.is_file() and result_path.stat().st_size > 0
            if (not result_has_output) and backup_checks_done < max_backup_checks and (now - last_backup_check_ts >= backup_check_sec):
                last_backup_check_ts = now
                backup_checks_done += 1
                skipped_late, _ = try_dismiss_backup_prompt_nonblocking()
                if skipped_late:
                    state["backup_skipped"] = True
                    state["backup_skipped_count"] = int(state.get("backup_skipped_count", 0)) + 1
                    save_state(state_file, state)
                    eprint(f"[gemini-app-run] 任务 {task_id} 等待期间检测到备份上限提示，已后台点击「继续」跳过备份。")

            if active_conv_id and now - last_continue_check_ts >= continue_check_sec:
                last_continue_check_ts = now
                chk_ok, chk_data = try_check_conv_status_nonblocking(active_conv_id, allow_tool=True)
                if should_attempt_auto_restart():
                    with fair_lock("app-restart", LOCK_PRIORITY_LOW, wait_sec=get_status_lock_wait_sec()) as r_locked:
                        if r_locked:
                            pool_now = load_pool()
                            if reap_dead_pool_leases(pool_now):
                                save_pool(pool_now)
                            maybe_auto_restart_gemini_app_locked(pool_now, trigger="poll")
                work_file_at = read_json(Path(activity_file)).get("at", 0) if activity_file else 0
                latest_file_activity = max(latest_task_dir_mtime(task_dir), work_file_at)
                files_moved = latest_file_activity > last_checked_file_activity
                last_checked_file_activity = latest_file_activity
                checked_iso = datetime.datetime.now().isoformat(timespec="seconds")
                if not chk_ok and chk_data.get("lock_busy"):
                    if lock_busy_since is None:
                        lock_busy_since = now
                    lock_busy_dur = now - lock_busy_since
                    result_recent_now = last_result_grow_ts > 0.0 and (now - last_result_grow_ts) <= extend_active_window_sec
                    dir_recent_now = latest_file_activity > started_ts and (now - latest_file_activity) <= extend_active_window_sec
                    state["lock_busy"] = True
                    state["lock_busy_since"] = datetime.datetime.fromtimestamp(lock_busy_since).isoformat(timespec="seconds")
                    if (files_moved or result_recent_now or dir_recent_now) and state.get("app_state") != "needs_attention":
                        touch_alive_file(task_dir, now)
                        state["app_state"] = "working"
                    if not lock_busy_alerted and lock_busy_dur >= lock_busy_alert_sec:
                        lock_busy_alerted = True
                        state["lock_busy_alerted"] = True
                        record_lock_busy_alert(task_id, active_conv_id, lock_busy_dur)
                    save_state(state_file, state)
                    continue
                if chk_ok:
                    lock_busy_since = None
                    lock_busy_alerted = False
                    state.pop("lock_busy", None)
                    state.pop("lock_busy_since", None)
                    state.pop("lock_busy_alerted", None)
                if chk_ok and not chk_data.get("conv_found"):
                    needs_attention_since = None
                    state.pop("needs_attention_since", None)
                    state["app_checked_at"] = checked_iso
                    state["continue_count"] = continue_count
                    if conv_not_found_since is None:
                        conv_not_found_since = now
                    no_found_sec = now - conv_not_found_since
                    idle_dir_sec = now - latest_file_activity
                    if no_found_sec >= conv_lost_threshold_sec and idle_dir_sec >= conv_lost_threshold_sec:
                        state["app_state"] = "lost"
                        state["app_state_lost_at"] = checked_iso
                        state["status"] = "failed"
                        state["exit_code"] = EXIT_CODE_CONV_LOST
                        state["elapsed_sec"] = round(now - started_ts, 2)
                        lease_last_outcome = "lost"
                        eprint(
                            f"[gemini-app-run] 警告：任务 {task_id} 会话 {active_conv_id} 连续 {fmt_duration(no_found_sec)} 未在侧边栏找到"
                            f"且任务目录 {task_dir} 无文件变动，已记录 app_state=lost。"
                        )
                        save_state(state_file, state)
                        return EXIT_CODE_CONV_LOST
                    save_state(state_file, state)
                elif chk_ok and chk_data.get("conv_found"):
                    conv_not_found_since = None
                    state["app_checked_at"] = checked_iso
                    if files_moved or latest_file_activity > last_progress_file_activity or last_result_size > last_progress_result_size:
                        last_progress_file_activity = max(last_progress_file_activity, latest_file_activity)
                        last_progress_result_size = max(last_progress_result_size, last_result_size)
                        if no_progress_continue_count > 0:
                            no_progress_continue_count = 0
                    state["continue_count"] = continue_count
                    if chk_data.get("tool_allowed"):
                        eprint(f"[gemini-app-run] [{checked_iso}] 会话 {active_conv_id} 已允许工具 {chk_data['tool_allowed']}")
                        if no_progress_continue_count > 0:
                            no_progress_continue_count = 0
                        last_progress_file_activity = max(last_progress_file_activity, latest_file_activity)
                        last_progress_result_size = max(last_progress_result_size, last_result_size)
                        needs_attention_since = None
                        state.pop("needs_attention_since", None)
                        state["app_state"] = "working"
                        touch_alive_file(task_dir, now)
                        save_state(state_file, state)
                    elif chk_data.get("needs_attention"):
                        state["app_state"] = "needs_attention"
                        if needs_attention_since is None:
                            needs_attention_since = now
                            state["needs_attention_since"] = checked_iso
                            eprint(
                                f"[gemini-app-run] 警告：任务 {task_id} 会话 {active_conv_id} 处于「需要注意」(等人确认)，"
                                f"不写 .alive 心跳，满 {fmt_duration(needs_attention_fail_sec)} 仍未完成将按失败交回。"
                            )
                        done_now, _ = check_result_done(result_path)
                        if done_now:
                            save_state(state_file, state)
                            continue
                        if now - needs_attention_since >= needs_attention_fail_sec:
                            lease_last_done = False
                            lease_last_outcome = "needs_attention"
                            state["stop_verified"] = stop_active_conversation(active_conv_id)
                            elapsed = round(now - started_ts, 2)
                            reason = f"Gemini App 对话在等人确认(需要注意),会话 {active_conv_id}"
                            state["status"] = "failed"
                            state["app_state"] = "needs_attention"
                            state["finished_at"] = checked_iso
                            state["error"] = reason
                            state["exit_code"] = EXIT_CODE_NEEDS_ATTENTION
                            state["elapsed_sec"] = elapsed
                            save_state(state_file, state)
                            eprint(f"错误（退出码 {EXIT_CODE_NEEDS_ATTENTION}）：{reason}")
                            return EXIT_CODE_NEEDS_ATTENTION
                        save_state(state_file, state)
                    elif chk_data.get("in_progress"):
                        if needs_attention_since is not None:
                            needs_attention_since = None
                            state.pop("needs_attention_since", None)
                        if no_progress_continue_count > 0:
                            no_progress_continue_count = 0
                        last_progress_file_activity = max(last_progress_file_activity, latest_file_activity)
                        last_progress_result_size = max(last_progress_result_size, last_result_size)
                        continue_send_fail_count = 0
                        touch_alive_file(task_dir, now)
                        state["app_state"] = "working"
                        save_state(state_file, state)
                    else:
                        if needs_attention_since is not None:
                            needs_attention_since = None
                            state.pop("needs_attention_since", None)
                        done_now, detail_now = check_result_done(result_path)
                        if done_now:
                            save_state(state_file, state)
                            continue
                        if files_moved:
                            # 侧栏暂报空闲但文件还在变化，先继续观察此件，避免重复发起写入。
                            state["app_state"] = "working"
                            save_state(state_file, state)
                            continue
                        if no_progress_continue_count < MAX_CONTINUE_COUNT and continue_count < max_total_continue_count:
                            state["app_state"] = "stopped_retrying"
                            save_state(state_file, state)
                            cont_prompt = build_continue_prompt(project_dir, actual_mount, task_id)
                            c_code, c_data = continue_conv_locked(active_conv_id, actual_mount, cont_prompt)
                            if c_data.get("backup_skipped"):
                                state["backup_skipped"] = True
                                state["backup_skipped_count"] = int(state.get("backup_skipped_count", 0)) + 1
                                save_state(state_file, state)
                            if c_code == 0 and c_data.get("ok") and c_data.get("needs_attention"):
                                needs_attention_since = time.time()
                                state["app_state"] = "needs_attention"
                                state["app_checked_at"] = datetime.datetime.now().isoformat(timespec="seconds")
                                state["needs_attention_since"] = state["app_checked_at"]
                                save_state(state_file, state)
                            elif c_code == 0 and c_data.get("ok") and c_data.get("in_progress"):
                                continue_send_fail_count = 0
                                no_progress_continue_count = 0
                                touch_alive_file(task_dir, time.time())
                                state["app_state"] = "working"
                                state["app_checked_at"] = datetime.datetime.now().isoformat(timespec="seconds")
                                save_state(state_file, state)
                            elif c_code == 0 and c_data.get("ok") and c_data.get("continued"):
                                continue_send_fail_count = 0
                                continue_count += 1
                                no_progress_continue_count += 1
                                last_progress_result_size = last_result_size
                                last_progress_file_activity = latest_file_activity
                                touch_alive_file(task_dir, time.time())
                                state["continue_count"] = continue_count
                                state["no_progress_continue_count"] = no_progress_continue_count
                                state["app_state"] = "stopped_retrying"
                                state["app_checked_at"] = datetime.datetime.now().isoformat(timespec="seconds")
                                state["last_continue_at"] = state["app_checked_at"]
                                save_state(state_file, state)
                                last_continue_check_ts = time.time()
                                eprint(
                                    f"[gemini-app-run] 任务 {task_id} 检测到会话 {active_conv_id} 已停止且 result.md 末行无 DONE，"
                                    f"已在同会话发送第 {continue_count}/{MAX_CONTINUE_COUNT} 次续跑提示。"
                                )
                            else:
                                continue_send_fail_count += 1
                                err_detail = c_data.get("error") or f"续跑发送失败（退出码 {c_code}）"
                                state["app_state"] = "stopped_retrying"
                                state["app_checked_at"] = datetime.datetime.now().isoformat(timespec="seconds")
                                state["last_continue_error"] = err_detail
                                save_state(state_file, state)
                                eprint(
                                    f"[gemini-app-run] 警告：任务 {task_id} 尝试在会话 {active_conv_id} 续跑失败"
                                    f"（连续第 {continue_send_fail_count}/{MAX_CONTINUE_SEND_FAILS} 次）：{err_detail}"
                                )
                                if continue_send_fail_count >= MAX_CONTINUE_SEND_FAILS:
                                    if redispatch_count < MAX_REDISPATCH_NEW_CONV:
                                        old_cid = active_conv_id
                                        redispatch_count += 1
                                        local_excluded_convs.add(old_cid)
                                        release_pool_lease(leased_conv_id, my_pid, last_done=False, last_outcome="failed")
                                        leased_conv_id = ""
                                        r_code, r_resp, new_cid = dispatch_new_conversation_locked(
                                            project_dir,
                                            mount_dir,
                                            prompt,
                                            task_id,
                                            my_pid,
                                            local_excluded_convs,
                                            allow_open_panel,
                                            conv_title=conv_title,
                                            app_tag=app_tag,
                                            model=target_model,
                                            user_alias=active_user_alias,
                                            allow_folder_menu=allow_folder_menu,
                                        )
                                        if r_code == 0 and r_resp.get("ok"):
                                            leased_conv_id = new_cid
                                            active_conv_id = new_cid or r_resp.get("conv_id") or ""
                                            actual_mount = r_resp.get("mount_dir") or actual_mount
                                            continue_send_fail_count = 0
                                            continue_count = 0
                                            no_progress_continue_count = 0
                                            needs_attention_since = None
                                            conv_not_found_since = None
                                            state.pop("needs_attention_since", None)
                                            touch_alive_file(task_dir, time.time())
                                            state["conv_id"] = active_conv_id
                                            state["dispatch_mode"] = r_resp.get("dispatch_mode", "new_menu" if allow_folder_menu else "reuse")
                                            state["redispatch_count"] = redispatch_count
                                            state["app_state"] = "working"
                                            state["app_checked_at"] = datetime.datetime.now().isoformat(timespec="seconds")
                                            save_state(state_file, state)
                                            last_continue_check_ts = time.time()
                                            eprint(
                                                f"[gemini-app-run] 任务 {task_id} 在会话 {old_cid} 连续 {MAX_CONTINUE_SEND_FAILS} 次续跑发送失败，"
                                                f"已{'改开新对话' if allow_folder_menu else '零弹窗改换槽位'} {active_conv_id} 重派（第 {redispatch_count}/{MAX_REDISPATCH_NEW_CONV} 次）。"
                                            )
                                        else:
                                            exit_code = r_code if r_code != 0 else 14
                                            elapsed = round(time.time() - started_ts, 2)
                                            reason = (
                                                f"会话 {old_cid} 连续 {MAX_CONTINUE_SEND_FAILS} 次续跑发送失败，"
                                                f"改开新对话重派仍失败：{r_resp.get('error') or f'退出码 {exit_code}'}"
                                            )
                                            lease_last_done = False
                                            lease_last_outcome = "failed"
                                            state["status"] = "failed"
                                            state["app_state"] = "failed"
                                            state["app_checked_at"] = datetime.datetime.now().isoformat(timespec="seconds")
                                            state["error"] = reason
                                            state["exit_code"] = exit_code
                                            state["redispatch_count"] = redispatch_count
                                            state["elapsed_sec"] = elapsed
                                            save_state(state_file, state)
                                            eprint(f"错误（退出码 {exit_code}）：{reason}")
                                            return exit_code
                                    else:
                                        exit_code = c_code if c_code != 0 else EXIT_CODE_CONTINUE_EXHAUSTED
                                        elapsed = round(time.time() - started_ts, 2)
                                        reason = (
                                            f"会话 {active_conv_id} 连续 {continue_send_fail_count} 次续跑发送失败"
                                            f"（已换新对话重派 {redispatch_count}/{MAX_REDISPATCH_NEW_CONV} 次仍失败）：{err_detail}"
                                        )
                                        lease_last_done = False
                                        lease_last_outcome = "continue_exhausted"
                                        state["status"] = "failed"
                                        state["app_state"] = "failed"
                                        state["app_checked_at"] = datetime.datetime.now().isoformat(timespec="seconds")
                                        state["error"] = reason
                                        state["exit_code"] = exit_code
                                        state["continue_count"] = continue_count
                                        state["redispatch_count"] = redispatch_count
                                        state["elapsed_sec"] = elapsed
                                        save_state(state_file, state)
                                        eprint(f"错误（退出码 {exit_code}）：{reason}")
                                        return exit_code
                        else:
                            final_chk_ok, final_chk_data = try_check_conv_status_nonblocking(active_conv_id, allow_tool=True)
                            if final_chk_ok and final_chk_data.get("conv_found"):
                                if final_chk_data.get("tool_allowed") or final_chk_data.get("in_progress"):
                                    no_progress_continue_count = 0
                                    state["no_progress_continue_count"] = no_progress_continue_count
                                    state["app_state"] = "working"
                                    state["app_checked_at"] = datetime.datetime.now().isoformat(timespec="seconds")
                                    touch_alive_file(task_dir, time.time())
                                    save_state(state_file, state)
                                    eprint(
                                        f"[gemini-app-run] 任务 {task_id} 判停前复核会话 {active_conv_id} 仍在运行，重置续跑额度并继续等待。"
                                    )
                                    continue
                                if final_chk_data.get("needs_attention"):
                                    if needs_attention_since is None:
                                        needs_attention_since = time.time()
                                        state["needs_attention_since"] = datetime.datetime.now().isoformat(timespec="seconds")
                                    state["app_state"] = "needs_attention"
                                    state["app_checked_at"] = datetime.datetime.now().isoformat(timespec="seconds")
                                    save_state(state_file, state)
                                    continue
                            lease_last_done = False
                            lease_last_outcome = "continue_exhausted"
                            elapsed = round(time.time() - started_ts, 2)
                            reason = (
                                f"会话 {active_conv_id} 提前停止，已续跑 {no_progress_continue_count}/{MAX_CONTINUE_COUNT} 次"
                                f"（累计 {continue_count}/{max_total_continue_count} 次）仍未写出末行 DONE"
                                f"（已运行 {fmt_duration(elapsed)}）：{detail_now}"
                            )
                            state["status"] = "failed"
                            state["app_state"] = "failed"
                            state["app_checked_at"] = datetime.datetime.now().isoformat(timespec="seconds")
                            state["error"] = reason
                            state["exit_code"] = EXIT_CODE_CONTINUE_EXHAUSTED
                            state["continue_count"] = continue_count
                            state["no_progress_continue_count"] = no_progress_continue_count
                            state["redispatch_count"] = redispatch_count
                            state["elapsed_sec"] = elapsed
                            save_state(state_file, state)
                            eprint(f"错误（退出码 {EXIT_CODE_CONTINUE_EXHAUSTED}）：{reason}")
                            eprint(f"  任务书副本：{brief_dst}")
                            eprint(f"  期望结果路径：{result_path}")
                            return EXIT_CODE_CONTINUE_EXHAUSTED

            sleep_for = min(poll_sec, max(0.2, deadline_ts - now))
            if os.environ.get("GEMINI_APP_USE_KQUEUE", "1") != "0" and ResultWatcher is not None:
                try:
                    ResultWatcher(result_path, poll_fallback_sec=min(0.25, sleep_for)).wait(timeout_sec=sleep_for)
                except Exception:
                    time.sleep(sleep_for)
            else:
                time.sleep(sleep_for)
    finally:
        release_pool_lease(leased_conv_id, my_pid, last_done=lease_last_done, last_outcome=lease_last_outcome)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="gemini-app-run",
        description="纯后台调用本机 /Applications/Gemini.app 任务模式派活，在项目目录 .gemini-task/<时间戳>/ 交接。",
    )
    p.add_argument(
        "command",
        nargs="?",
        choices=["status", "check", "dump", "resolve-mount", "connect-folder", "setup-roots", "prepare-pool", "pool-status", "pool-free", "dismiss-backup-prompt", "conv-health", "conv-activity", "rename-conv", "delete-conv", "cleanup-convs", "read-model", "set-model"],
        help="子命令：status / check / dump / resolve-mount / connect-folder / setup-roots / prepare-pool / pool-status / pool-free / dismiss-backup-prompt / conv-health / rename-conv / read-model / set-model",
    )
    p.add_argument("roots", nargs="*", help="配合 setup-roots 使用，自定义要预连的父目录列表")
    p.add_argument("--dir", help="项目文件夹路径（或 connect-folder / resolve-mount / prepare-pool / pool-free 的目标目录）")
    p.add_argument("--brief", help="任务书文件路径（将拷贝到 <项目文件夹>/.gemini-task/<时间戳>/brief.md）")
    p.add_argument("--model", default=None, help="指定目标模型（默认 Neon；可传 Neon / Hydrogen / Auto / none）")
    p.add_argument("--conv-id", help="指定复用或检查的会话 ID（followup 追问或 conv-health / rename-conv 使用）")
    p.add_argument("--conv-title", help="派发后把侧栏会话改成的标题（≤28 字）")
    p.add_argument("--title", help="配合 rename-conv 子命令使用的目标标题")
    p.add_argument("--app-tag", help="运行目录对应的 4 位短编号（写进任务状态与池记录）")
    p.add_argument("--line", help="派活所属线名（未显式传 --conv-title 时可自动拼标题）")
    p.add_argument("--steer-file", help="中途插话信号文件路径（steer --now 写入，由本进程消费并停+发新指令）")
    p.add_argument("--quality-gate", action="store_true", help="启用交回自检与自动追问（最多 2 轮，仍不达标降级为 partial）")
    p.add_argument("--count", type=int, default=1, help="配合 prepare-pool 使用，预建复用会话槽位数（默认 1）")
    p.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_MIN, help="等待 result.md 末行 DONE 的超时时间（单位：分钟，默认 15）")
    p.add_argument("--poll", type=float, default=DEFAULT_POLL_SEC, help="轮询 result.md 的间隔秒数（默认 2）")
    p.add_argument("--allow-folder-menu", action="store_true", help="无空闲已挂载会话时显式允许弹出文件夹菜单新建槽位（默认禁止，保证零浮窗零抢焦点）")
    p.add_argument("--allow-open-panel", action="store_true", help="兼容旧参数：透传给 helper")
    p.add_argument("--guided", action="store_true", help="配合 connect-folder 使用，自动复制推荐目录至剪贴板并只读轮询等待在 Gemini.app 确认绑定（零弹窗、不抢鼠标）")
    p.add_argument("--wait-sec", type=float, default=120.0, help="配合 connect-folder --guided 使用，等待手动绑定的超时秒数（默认 120）")
    p.add_argument("--exact", action="store_true", help="配合 connect-folder --guided 使用，强制仅绑定精确项目目录而不自动推荐父级工作区")
    p.add_argument("--all", action="store_true", help="配合 status 使用，显示全部历史任务记录")
    p.add_argument("--today", action="store_true", help="配合 cleanup-convs 使用，仅清理当天（默认行为）的未复用/溢出自动化会话")
    p.add_argument("--date", help="配合 cleanup-convs 使用，指定清理日期（YYYY-MM-DD）")
    p.add_argument("--all-tracked", action="store_true", help="配合 cleanup-convs 使用，清理全部已追踪历史自动化会话（不限当天）")
    p.add_argument("--keep", type=int, default=4, help="配合 cleanup-convs 使用，保留最健康的复用池槽位数（默认 4；传 0 删除全部空闲会话）")
    p.add_argument("--dry-run", action="store_true", help="配合 cleanup-convs 使用，仅预览待删清单不执行删除")
    p.add_argument("--authuser", default=None, help="配合 cleanup-convs / delete-conv 使用，指定 Web HTTP GzXR5e 删除对应的 Google 账号编号（默认 0）")
    p.add_argument("--ax-only", action="store_true", help="配合 cleanup-convs 使用，跳过 Web HTTP GzXR5e 强制走本地 AX 单趟删除")
    p.add_argument("--json", action="store_true", help="配合 resolve-mount / connect-folder / pool-free / conv-health / rename-conv / read-model 使用，输出原始 JSON")
    return p


def main() -> int:
    if hasattr(signal, "SIGPIPE"):
        try:
            signal.signal(signal.SIGPIPE, signal.SIG_IGN)
        except OSError:
            pass
    parser = build_parser()
    args = parser.parse_args()

    if args.command == "status":
        return cmd_status(args)
    if args.command == "check":
        return cmd_check(args)
    if args.command == "dump":
        return cmd_dump(args)
    if args.command == "resolve-mount":
        return cmd_resolve_mount(args)
    if args.command == "connect-folder":
        return cmd_connect_folder(args)
    if args.command == "setup-roots":
        return cmd_setup_roots(args)
    if args.command == "prepare-pool":
        return cmd_prepare_pool(args)
    if args.command == "pool-status":
        return cmd_pool_status(args)
    if args.command == "pool-free":
        return cmd_pool_free(args)
    if args.command == "dismiss-backup-prompt":
        return cmd_dismiss_backup_prompt(args)
    if args.command == "conv-health":
        return cmd_conv_health(args)
    if args.command == "delete-conv":
        return cmd_delete_conv(args)
    if args.command == "cleanup-convs":
        return cmd_cleanup_convs(args)
    if args.command == "rename-conv":
        title = (args.title or args.conv_title or "").strip()[:MAX_CONV_TITLE_CHARS]
        if not args.conv_id or not title:
            parser.error("rename-conv 需要 --conv-id 和 --title")
        with fair_lock("rename-conv", LOCK_PRIORITY_LOW):
            r_code, r_resp = run_helper_json(["rename-conv", "--conv-id", args.conv_id, "--title", title], timeout_sec=RENAME_HELPER_TIMEOUT_SEC)
        print(json.dumps(r_resp, ensure_ascii=False))
        return 0 if (r_code == 0 and r_resp.get("ok")) else (r_code or 14)
    if args.command == "read-model":
        info = probe_model_tier()
        print(json.dumps(info, ensure_ascii=False))
        return 0 if info.get("model_readable") else 1
    if args.command == "set-model":
        target = (args.model or os.environ.get("GEMINI_APP_RUN_MODEL") or "Neon").strip()
        with fair_lock("set-model", LOCK_PRIORITY_HIGH):
            m_code, m_resp = run_helper_json(["set-model", "--model", target], timeout_sec=min(10.0, get_helper_call_timeout_sec()))
        print(json.dumps(m_resp, ensure_ascii=False))
        return 0 if (m_code == 0 and m_resp.get("ok")) else (m_code or 12)
    if args.command == "conv-activity":
        if not args.conv_id:
            parser.error("conv-activity 需要 --conv-id")
        ok, data = try_check_conv_status_nonblocking(args.conv_id)
        print(json.dumps(data, ensure_ascii=False))
        return 0 if ok else 1

    if not args.dir or not args.brief:
        eprint("错误：派活必须同时指定 --dir <项目文件夹> 和 --brief <任务书文件>（或使用子命令 status / check / dump / resolve-mount / connect-folder / setup-roots）。")
        parser.print_help(sys.stderr)
        return 2

    return cmd_run(args)


if __name__ == "__main__":
    sys.exit(main())
