"""跨平台浏览器探测、Chrome 默认优先策略、Ego Lite 推荐支持与多格式剪贴板登录导入。

设计目标（面向全新 GitHub 用户零假设）：
1. 默认对接用户系统默认浏览器与 Google Chrome（以及 Canary / Brave / Arc / Edge / Chromium）。
2. 同时原生探测并推荐 Ego Lite（AI Agent 协同浏览器，内置 CDP，免 macOS 钥匙串弹窗）。
3. 若本机未安装 Chrome 也未安装任何受支持的 Chromium 浏览器或 Ego Lite：
   给出清晰可执行提示，引导下载 Google Chrome（或安装推荐的 Ego Lite），并提供
   Safari / Firefox / 任意浏览器通用的 `gemini-subagent login --clipboard`（Copy as cURL）兜底。
4. 全模块纯 Python 标准库实现，兼容 macOS、Linux 与 Windows（Cloud-only 模式）。
"""

from __future__ import annotations

import inspect
import json
import os
import plistlib
import re
import shlex
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping

CHROME_DOWNLOAD_URL = "https://www.google.com/chrome/"
GEMINI_WEB_URL = "https://gemini.google.com"
CHROMIUM_PRIORITY_ORDER: tuple[str, ...] = ("chrome", "canary", "brave", "arc", "edge", "chromium")
GOOGLE_AUTH_DOMAINS: tuple[str, ...] = (".google.com", "google.com", "gemini.google.com")

_MACOS_BUNDLE_MAP: dict[str, str] = {
    "com.google.chrome": "chrome",
    "com.google.chrome.canary": "canary",
    "com.brave.browser": "brave",
    "company.thebrowser.browser": "arc",
    "com.microsoft.edgemac": "edge",
    "org.chromium.chromium": "chromium",
    "com.apple.safari": "safari",
    "org.mozilla.firefox": "firefox",
    "com.ego.browser": "ego_lite",
    "com.ego.lite": "ego_lite",
    "ai.ego.lite": "ego_lite",
}

_WINDOWS_PROGID_MAP: dict[str, str] = {
    "chromehtml": "chrome",
    "chromebeta": "chrome",
    "chromecanary": "canary",
    "bravehtml": "brave",
    "msedgehtm": "edge",
    "chromiumhtm": "chromium",
    "firefoxurl": "firefox",
    "egolitehtml": "ego_lite",
}

_LINUX_DESKTOP_MAP: dict[str, str] = {
    "google-chrome": "chrome",
    "google-chrome-beta": "chrome",
    "chromium": "chromium",
    "chromium-browser": "chromium",
    "brave-browser": "brave",
    "microsoft-edge": "edge",
    "firefox": "firefox",
    "ego-lite": "ego_lite",
    "ego-browser": "ego_lite",
}


@dataclass(slots=True)
class BrowserCandidate:
    browser_id: str
    display_name: str
    family: str  # "chromium" | "ego_lite" | "non_chromium"
    installed: bool
    executable_path: str = ""
    profile_dir: str = ""
    supports_keychain_wal: bool = False
    supports_cdp: bool = False
    is_default: bool = False
    is_recommended: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class BrowserEnvironment:
    platform: str
    default_browser: str | None
    installed_browsers: list[BrowserCandidate] = field(default_factory=list)
    chromium_browsers: list[str] = field(default_factory=list)
    chrome_installed: bool = False
    ego_lite_installed: bool = False
    ego_lite_cdp_port: int | None = None
    active_cdp_ports: list[int] = field(default_factory=list)
    recommended_chromium_order: list[str] = field(default_factory=list)
    recommended_auth_chain: list[str] = field(default_factory=list)
    needs_chrome_install: bool = False
    primary_strategy: str = "chrome_keychain_wal"
    install_commands: list[str] = field(default_factory=list)
    guidance_lines: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "platform": self.platform,
            "default_browser": self.default_browser,
            "installed_browsers": [b.to_dict() for b in self.installed_browsers],
            "chromium_browsers": list(self.chromium_browsers),
            "chrome_installed": self.chrome_installed,
            "ego_lite_installed": self.ego_lite_installed,
            "ego_lite_cdp_port": self.ego_lite_cdp_port,
            "active_cdp_ports": list(self.active_cdp_ports),
            "recommended_chromium_order": list(self.recommended_chromium_order),
            "recommended_auth_chain": list(self.recommended_auth_chain),
            "needs_chrome_install": self.needs_chrome_install,
            "primary_strategy": self.primary_strategy,
            "install_commands": list(self.install_commands),
            "guidance_lines": list(self.guidance_lines),
        }


def _probe_cdp_port(port: int, timeout: float = 0.25) -> dict[str, Any] | None:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
            return data if isinstance(data, dict) else None
    except Exception:  # noqa: BLE001
        return None


def detect_default_browser(
    *,
    platform_name: str | None = None,
    home: Path | None = None,
) -> str | None:
    """探测操作系统当前默认 HTTPS 浏览器标识。"""
    plat = (platform_name or sys.platform).lower()
    user_home = home or Path.home()

    if plat == "darwin":
        plist_path = (
            user_home
            / "Library"
            / "Preferences"
            / "com.apple.LaunchServices"
            / "com.apple.launchservices.secure.plist"
        )
        if not plist_path.is_file():
            return None
        try:
            with plist_path.open("rb") as fp:
                doc = plistlib.load(fp)
            handlers = doc.get("LSHandlers") or []
            for item in handlers:
                if not isinstance(item, dict):
                    continue
                scheme = str(item.get("LSHandlerURLScheme") or "").lower()
                if scheme in ("https", "http"):
                    bundle_id = str(item.get("LSHandlerRoleAll") or "").lower().strip()
                    if bundle_id in _MACOS_BUNDLE_MAP:
                        return _MACOS_BUNDLE_MAP[bundle_id]
                    if "ego" in bundle_id:
                        return "ego_lite"
                    if "chrome" in bundle_id:
                        return "chrome"
        except Exception:  # noqa: BLE001
            return None
        return None

    if plat.startswith("win"):
        try:
            import winreg  # type: ignore[import-not-found]

            key_path = r"Software\Microsoft\Windows\Shell\Associations\UrlAssociations\https\UserChoice"
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path) as key:
                prog_id, _ = winreg.QueryValueEx(key, "ProgId")
                norm = str(prog_id or "").lower().strip()
                for prefix, bid in _WINDOWS_PROGID_MAP.items():
                    if norm.startswith(prefix):
                        return bid
        except Exception:  # noqa: BLE001
            return None
        return None

    if plat.startswith("linux"):
        try:
            proc = subprocess.run(
                ["xdg-settings", "get", "default-web-browser"],
                capture_output=True,
                text=True,
                timeout=1.5,
                check=False,
            )
            if proc.returncode == 0:
                val = proc.stdout.strip().lower().removesuffix(".desktop")
                for key, bid in _LINUX_DESKTOP_MAP.items():
                    if key in val:
                        return bid
        except Exception:  # noqa: BLE001
            return None
    return None


def _candidate_specs(plat: str, user_home: Path, env: Mapping[str, str]) -> list[dict[str, Any]]:
    if plat == "darwin":
        return [
            {
                "id": "chrome",
                "name": "Google Chrome",
                "family": "chromium",
                "execs": [
                    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                    str(user_home / "Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
                ],
                "bins": ["google-chrome"],
                "profiles": [str(user_home / "Library/Application Support/Google/Chrome")],
                "wal": True,
                "cdp": True,
                "recommended": True,
            },
            {
                "id": "canary",
                "name": "Google Chrome Canary",
                "family": "chromium",
                "execs": [
                    "/Applications/Google Chrome Canary.app/Contents/MacOS/Google Chrome Canary",
                ],
                "bins": [],
                "profiles": [str(user_home / "Library/Application Support/Google/Chrome Canary")],
                "wal": True,
                "cdp": True,
                "recommended": False,
            },
            {
                "id": "brave",
                "name": "Brave Browser",
                "family": "chromium",
                "execs": ["/Applications/Brave Browser.app/Contents/MacOS/Brave Browser"],
                "bins": ["brave-browser"],
                "profiles": [str(user_home / "Library/Application Support/BraveSoftware/Brave-Browser")],
                "wal": True,
                "cdp": True,
                "recommended": False,
            },
            {
                "id": "arc",
                "name": "Arc",
                "family": "chromium",
                "execs": ["/Applications/Arc.app/Contents/MacOS/Arc"],
                "bins": [],
                "profiles": [str(user_home / "Library/Application Support/Arc/User Data")],
                "wal": True,
                "cdp": True,
                "recommended": False,
            },
            {
                "id": "edge",
                "name": "Microsoft Edge",
                "family": "chromium",
                "execs": ["/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"],
                "bins": ["microsoft-edge"],
                "profiles": [str(user_home / "Library/Application Support/Microsoft Edge")],
                "wal": True,
                "cdp": True,
                "recommended": False,
            },
            {
                "id": "chromium",
                "name": "Chromium",
                "family": "chromium",
                "execs": ["/Applications/Chromium.app/Contents/MacOS/Chromium"],
                "bins": ["chromium"],
                "profiles": [str(user_home / "Library/Application Support/Chromium")],
                "wal": True,
                "cdp": True,
                "recommended": False,
            },
            {
                "id": "ego_lite",
                "name": "Ego Lite",
                "family": "ego_lite",
                "execs": [
                    "/Applications/Ego Lite.app/Contents/MacOS/Ego Lite",
                    str(user_home / "Applications/Ego Lite.app/Contents/MacOS/Ego Lite"),
                    str(user_home / ".local/bin/ego-browser"),
                ],
                "bins": ["ego-browser", "ego-lite"],
                "profiles": [str(user_home / "Library/Application Support/Ego Lite")],
                "wal": False,
                "cdp": True,
                "recommended": True,
            },
            {
                "id": "safari",
                "name": "Safari",
                "family": "non_chromium",
                "execs": ["/Applications/Safari.app/Contents/MacOS/Safari"],
                "bins": [],
                "profiles": [],
                "wal": False,
                "cdp": False,
                "recommended": False,
            },
            {
                "id": "firefox",
                "name": "Firefox",
                "family": "non_chromium",
                "execs": ["/Applications/Firefox.app/Contents/MacOS/firefox"],
                "bins": ["firefox"],
                "profiles": [],
                "wal": False,
                "cdp": False,
                "recommended": False,
            },
        ]

    if plat.startswith("win"):
        local_app = env.get("LOCALAPPDATA") or str(user_home / "AppData" / "Local")
        prog_files = env.get("PROGRAMFILES") or r"C:\Program Files"
        prog_x86 = env.get("PROGRAMFILES(X86)") or r"C:\Program Files (x86)"
        return [
            {
                "id": "chrome",
                "name": "Google Chrome",
                "family": "chromium",
                "execs": [
                    f"{prog_files}\\Google\\Chrome\\Application\\chrome.exe",
                    f"{prog_x86}\\Google\\Chrome\\Application\\chrome.exe",
                    f"{local_app}\\Google\\Chrome\\Application\\chrome.exe",
                ],
                "bins": ["chrome", "chrome.exe"],
                "profiles": [f"{local_app}\\Google\\Chrome\\User Data"],
                "wal": False,
                "cdp": True,
                "recommended": True,
            },
            {
                "id": "edge",
                "name": "Microsoft Edge",
                "family": "chromium",
                "execs": [
                    f"{prog_x86}\\Microsoft\\Edge\\Application\\msedge.exe",
                    f"{prog_files}\\Microsoft\\Edge\\Application\\msedge.exe",
                ],
                "bins": ["msedge", "msedge.exe"],
                "profiles": [f"{local_app}\\Microsoft\\Edge\\User Data"],
                "wal": False,
                "cdp": True,
                "recommended": False,
            },
            {
                "id": "brave",
                "name": "Brave Browser",
                "family": "chromium",
                "execs": [
                    f"{prog_files}\\BraveSoftware\\Brave-Browser\\Application\\brave.exe",
                    f"{local_app}\\BraveSoftware\\Brave-Browser\\Application\\brave.exe",
                ],
                "bins": ["brave", "brave.exe"],
                "profiles": [f"{local_app}\\BraveSoftware\\Brave-Browser\\User Data"],
                "wal": False,
                "cdp": True,
                "recommended": False,
            },
            {
                "id": "chromium",
                "name": "Chromium",
                "family": "chromium",
                "execs": [f"{local_app}\\Chromium\\Application\\chrome.exe"],
                "bins": ["chromium"],
                "profiles": [f"{local_app}\\Chromium\\User Data"],
                "wal": False,
                "cdp": True,
                "recommended": False,
            },
            {
                "id": "ego_lite",
                "name": "Ego Lite",
                "family": "ego_lite",
                "execs": [f"{local_app}\\Ego Lite\\Ego Lite.exe"],
                "bins": ["ego-browser", "ego-lite"],
                "profiles": [f"{local_app}\\Ego Lite"],
                "wal": False,
                "cdp": True,
                "recommended": True,
            },
            {
                "id": "firefox",
                "name": "Firefox",
                "family": "non_chromium",
                "execs": [
                    f"{prog_files}\\Mozilla Firefox\\firefox.exe",
                    f"{prog_x86}\\Mozilla Firefox\\firefox.exe",
                ],
                "bins": ["firefox"],
                "profiles": [],
                "wal": False,
                "cdp": False,
                "recommended": False,
            },
        ]

    # Linux / POSIX
    return [
        {
            "id": "chrome",
            "name": "Google Chrome",
            "family": "chromium",
            "execs": ["/usr/bin/google-chrome", "/usr/bin/google-chrome-stable"],
            "bins": ["google-chrome", "google-chrome-stable"],
            "profiles": [str(user_home / ".config/google-chrome")],
            "wal": True,
            "cdp": True,
            "recommended": True,
        },
        {
            "id": "chromium",
            "name": "Chromium",
            "family": "chromium",
            "execs": ["/usr/bin/chromium", "/usr/bin/chromium-browser", "/snap/bin/chromium"],
            "bins": ["chromium", "chromium-browser"],
            "profiles": [str(user_home / ".config/chromium")],
            "wal": True,
            "cdp": True,
            "recommended": False,
        },
        {
            "id": "brave",
            "name": "Brave Browser",
            "family": "chromium",
            "execs": ["/usr/bin/brave-browser"],
            "bins": ["brave-browser"],
            "profiles": [str(user_home / ".config/BraveSoftware/Brave-Browser")],
            "wal": True,
            "cdp": True,
            "recommended": False,
        },
        {
            "id": "edge",
            "name": "Microsoft Edge",
            "family": "chromium",
            "execs": ["/usr/bin/microsoft-edge", "/usr/bin/microsoft-edge-stable"],
            "bins": ["microsoft-edge", "microsoft-edge-stable"],
            "profiles": [str(user_home / ".config/microsoft-edge")],
            "wal": True,
            "cdp": True,
            "recommended": False,
        },
        {
            "id": "ego_lite",
            "name": "Ego Lite",
            "family": "ego_lite",
            "execs": [str(user_home / ".local/bin/ego-browser")],
            "bins": ["ego-browser", "ego-lite"],
            "profiles": [str(user_home / ".config/ego-lite")],
            "wal": False,
            "cdp": True,
            "recommended": True,
        },
        {
            "id": "firefox",
            "name": "Firefox",
            "family": "non_chromium",
            "execs": ["/usr/bin/firefox"],
            "bins": ["firefox"],
            "profiles": [],
            "wal": False,
            "cdp": False,
            "recommended": False,
        },
    ]


def detect_browser_environment(
    *,
    platform_name: str | None = None,
    home: Path | None = None,
    env: Mapping[str, str] | None = None,
    path_exists_fn: Callable[[str], bool] | None = None,
    which_fn: Callable[[str], str | None] | None = None,
    default_browser_override: str | None = None,
    probe_cdp: bool = False,
    cdp_probe_fn: Callable[[int], dict[str, Any] | None] | None = None,
) -> BrowserEnvironment:
    """全面探测当前机器浏览器生态并生成 Chrome 优先 + Ego Lite 推荐的登录策略。"""
    plat = (platform_name or sys.platform).lower()
    user_home = home or Path.home()
    env_map = env if env is not None else os.environ
    exists = path_exists_fn or (lambda p: Path(p).exists())
    which = which_fn or shutil.which
    default_b = (
        default_browser_override
        if default_browser_override is not None
        else detect_default_browser(platform_name=plat, home=user_home)
    )

    installed: list[BrowserCandidate] = []
    chromium_ids: list[str] = []
    chrome_installed = False
    ego_installed = False

    for spec in _candidate_specs(plat, user_home, env_map):
        found_exec = ""
        for p in spec["execs"]:
            if exists(p):
                found_exec = p
                break
        if not found_exec:
            for b in spec["bins"]:
                resolved = which(b)
                if resolved:
                    found_exec = resolved
                    break
        found_profile = ""
        for pd in spec["profiles"]:
            if exists(pd):
                found_profile = pd
                break
        is_present = bool(found_exec or found_profile)
        if not is_present:
            continue
        bid = str(spec["id"])
        cand = BrowserCandidate(
            browser_id=bid,
            display_name=str(spec["name"]),
            family=str(spec["family"]),
            installed=True,
            executable_path=found_exec,
            profile_dir=found_profile,
            supports_keychain_wal=bool(spec["wal"]),
            supports_cdp=bool(spec["cdp"]),
            is_default=(default_b == bid),
            is_recommended=bool(spec["recommended"]),
        )
        installed.append(cand)
        if cand.family == "chromium":
            chromium_ids.append(bid)
            if bid == "chrome":
                chrome_installed = True
        elif cand.family == "ego_lite":
            ego_installed = True

    active_cdp_ports: list[int] = []
    ego_cdp_port: int | None = None
    if probe_cdp:
        prober = cdp_probe_fn or _probe_cdp_port
        for port in (9222, 9223, 9229):
            meta = prober(port)
            if meta and meta.get("webSocketDebuggerUrl"):
                active_cdp_ports.append(port)
                browser_str = str(meta.get("Browser") or "").lower()
                if "ego" in browser_str or (ego_installed and port == 9229):
                    ego_cdp_port = port
                    ego_installed = True

    # 排序规则：默认浏览器若是 Chromium 家族则置顶，其次始终 Google Chrome 第一，再按 Chromium 家族排序
    ordered_chromium: list[str] = []
    if default_b in chromium_ids:
        ordered_chromium.append(default_b)
    for bid in CHROMIUM_PRIORITY_ORDER:
        if bid in chromium_ids and bid not in ordered_chromium:
            ordered_chromium.append(bid)
    if not ordered_chromium:
        ordered_chromium = list(CHROMIUM_PRIORITY_ORDER)

    needs_chrome_install = (not chrome_installed) and (not chromium_ids) and (not ego_installed)

    if plat.startswith("win"):
        auth_chain = ["generic_cdp", "ego_lite_cdp", "env_file"]
        primary_strategy = (
            "windows_chrome_cdp_or_clipboard"
            if (chrome_installed or chromium_ids or ego_installed)
            else "install_chrome_or_clipboard"
        )
    else:
        # macOS / Linux：默认优先 Chrome / 默认 Chromium 钥匙串 WAL，其次 Ego Lite CDP，其次通用 CDP 与文件
        if ego_cdp_port is not None and not chromium_ids:
            auth_chain = ["ego_lite_cdp", "generic_cdp", "chromium_keychain", "env_file"]
            primary_strategy = "ego_lite_cdp"
        else:
            auth_chain = ["chromium_keychain", "ego_lite_cdp", "generic_cdp", "env_file"]
            primary_strategy = (
                "chrome_keychain_wal"
                if chromium_ids
                else ("ego_lite_cdp" if ego_installed else "install_chrome_or_clipboard")
            )

    install_commands: list[str] = []
    guidance: list[str] = []

    if needs_chrome_install:
        if plat == "darwin":
            install_commands = [
                "brew install --cask google-chrome",
                f"open {CHROME_DOWNLOAD_URL}",
            ]
            guidance = [
                f"未检测到 Google Chrome、其他 Chromium 浏览器或 Ego Lite（当前默认浏览器: {default_b or '未识别'}）。",
                f"方案 1（默认推荐）：安装 Google Chrome（`brew install --cask google-chrome` 或访问 {CHROME_DOWNLOAD_URL}），登录后执行 `gemini-subagent login` 即可零配置直连。",
                "方案 2（AI 协同推荐）：安装 Ego Lite 浏览器，开箱复用日常登录态并免 macOS 钥匙串授权弹窗，执行 `gemini-subagent login --browser ego` 即可连接。",
                "方案 3（免安装兜底，支持 Safari / Firefox / 任意浏览器）：在浏览器登录 gemini.google.com，打开开发者工具 Network 面板右键请求选择 Copy as cURL，然后执行 `gemini-subagent login --clipboard`。",
            ]
        elif plat.startswith("win"):
            install_commands = [
                "winget install --id Google.Chrome -e",
                f"start {CHROME_DOWNLOAD_URL}",
            ]
            guidance = [
                f"未检测到 Google Chrome、Edge / Brave 或 Ego Lite（当前默认浏览器: {default_b or '未识别'}）。",
                f"方案 1（默认推荐）：安装 Google Chrome（`winget install --id Google.Chrome -e` 或访问 {CHROME_DOWNLOAD_URL}），再运行 `gemini-subagent login --launch-chrome-cdp` 一键拉起本地调试窗口登录。",
                "方案 2（AI 协同推荐）：安装 Ego Lite 并开启本地 CDP 后运行 `gemini-subagent login --browser ego`。",
                "方案 3（任意浏览器免安装兜底）：在浏览器登录 gemini.google.com，DevTools Network 右键选择 Copy as cURL (cmd/bash)，执行 `gemini-subagent login --clipboard`。",
            ]
        else:
            install_commands = [
                "sudo apt install -y chromium || sudo dnf install -y chromium",
                CHROME_DOWNLOAD_URL,
            ]
            guidance = [
                f"未检测到 Google Chrome、Chromium、Brave / Edge 或 Ego Lite（当前默认浏览器: {default_b or '未识别'}）。",
                f"方案 1（默认推荐）：安装 Google Chrome（{CHROME_DOWNLOAD_URL}）或 Chromium，登录 gemini.google.com 后运行 `gemini-subagent login`。",
                "方案 2（AI 协同推荐）：若环境已安装 Ego Lite / CDP 浏览器，可运行 `gemini-subagent login --cdp-port 9222`。",
                "方案 3（任意浏览器免安装兜底）：在浏览器复制 gemini.google.com 请求为 cURL 后运行 `gemini-subagent login --clipboard` 或 `gemini-subagent login --file <path>`。",
            ]
    else:
        primary_label = (
            "Google Chrome"
            if chrome_installed
            else (
                installed[0].display_name
                if installed
                else "Chromium"
            )
        )
        if plat.startswith("win"):
            guidance = [
                f"已检测到 {primary_label}（Windows 为 Cloud-only 模式；Chrome v127+ 启用 App-Bound Encryption，推荐使用 CDP 或剪贴板导入）。",
                "方式 A（一键 Chrome CDP 登录）：运行 `gemini-subagent login --launch-chrome-cdp` 打开独立调试窗口登录 gemini.google.com，再运行 `gemini-subagent login --cdp-port 9222`。",
                "方式 B（Copy as cURL 剪贴板秒连）：在 Chrome / Edge 开发者工具复制 gemini.google.com 请求为 cURL，运行 `gemini-subagent login --clipboard`。",
            ]
        elif chrome_installed:
            guidance = [
                "已检测到默认首选浏览器 Google Chrome：直接运行 `gemini-subagent login` 即可自动读取 `.google.com` 登录态并开启 1061 过期自愈。",
            ]
            if ego_installed:
                guidance.append(
                    "同时检测到推荐的 Ego Lite 浏览器：也可通过 `gemini-subagent login --browser ego` 无弹窗直连复用日常登录态。"
                )
            else:
                guidance.append(
                    "可选进阶推荐：若高频使用 AI Agent 自动化且希望免除 macOS 钥匙串授权弹窗，也可配合使用 Ego Lite 浏览器（`gemini-subagent login --browser ego`）。"
                )
        elif chromium_ids:
            first_c = chromium_ids[0]
            guidance = [
                f"未检测到 Google Chrome，但已检测到受支持的 Chromium 浏览器（{', '.join(chromium_ids)}）：可直接运行 `gemini-subagent login --browser {first_c}` 自动连接。",
                f"如需默认基准体验可安装 Google Chrome（{CHROME_DOWNLOAD_URL}）；若偏好免钥匙串弹窗协同体验，也推荐使用 Ego Lite。",
            ]
        else:
            guidance = [
                "已检测到推荐的 Ego Lite 浏览器：运行 `gemini-subagent login --browser ego` 即可直接同步登录态。",
                f"若需在常规浏览器下使用，也可安装 Google Chrome（{CHROME_DOWNLOAD_URL}）作为默认回退。",
            ]

    return BrowserEnvironment(
        platform=plat,
        default_browser=default_b,
        installed_browsers=installed,
        chromium_browsers=chromium_ids,
        chrome_installed=chrome_installed,
        ego_lite_installed=ego_installed,
        ego_lite_cdp_port=ego_cdp_port,
        active_cdp_ports=active_cdp_ports,
        recommended_chromium_order=ordered_chromium,
        recommended_auth_chain=auth_chain,
        needs_chrome_install=needs_chrome_install,
        primary_strategy=primary_strategy,
        install_commands=install_commands,
        guidance_lines=guidance,
    )


def format_browser_guidance(env: BrowserEnvironment) -> str:
    """将浏览器探测结果格式化为对新用户友好的多行说明。"""
    return "\n".join(env.guidance_lines)


def read_clipboard_text(*, platform_name: str | None = None) -> str:
    """跨平台读取系统剪贴板文本（macOS pbpaste / Windows PowerShell / Linux wl-paste|xclip|xsel）。"""
    plat = (platform_name or sys.platform).lower()
    if plat == "darwin":
        cmds: list[list[str]] = [["pbpaste"]]
    elif plat.startswith("win"):
        cmds = [
            ["powershell", "-NoProfile", "-Command", "Get-Clipboard"],
            ["pwsh", "-NoProfile", "-Command", "Get-Clipboard"],
        ]
    else:
        cmds = [
            ["wl-paste", "--no-newline"],
            ["xclip", "-o", "-selection", "clipboard"],
            ["xsel", "--clipboard", "--output"],
        ]
    env = dict(os.environ)
    env.setdefault("LANG", "en_US.UTF-8")
    env.setdefault("LC_CTYPE", "en_US.UTF-8")
    for cmd in cmds:
        if not shutil.which(cmd[0]):
            continue
        try:
            proc = subprocess.run(cmd, capture_output=True, env=env, timeout=5, check=False)
            if proc.returncode == 0 and proc.stdout:
                return proc.stdout.decode("utf-8", errors="replace")
        except OSError:
            continue
    return ""


def _normalize_windows_cmd_curl(raw: str) -> str:
    """将 Windows Chrome Copy as cURL (cmd) 的 ^ 续行与 ^" 转义还原为标准形式。"""
    text = raw.replace("\r\n", "\n")
    text = re.sub(r"\^\n\s*", " ", text)
    text = text.replace('^"', '"').replace("^%", "%").replace("^&", "&").replace("^|", "|")
    return text


def _parse_cookie_pairs(header_val: str) -> dict[str, str]:
    out: dict[str, str] = {}
    cleaned = header_val.strip()
    if cleaned.lower().startswith("cookie:"):
        cleaned = cleaned.split(":", 1)[1].strip()
    for part in cleaned.split(";"):
        chunk = part.strip()
        if not chunk or "=" not in chunk:
            continue
        k, v = chunk.split("=", 1)
        k = k.strip().strip("'\"")
        v = v.strip().strip("'\"")
        if k and v:
            out[k] = v
    return out


def parse_cookies_from_text(raw: str) -> dict[str, str]:
    """从 Copy as cURL (bash/cmd)、JSON、Netscape cookies.txt 或原始 Cookie Header 提取 Cookie 字典。"""
    text = (raw or "").strip()
    if not text:
        return {}

    # 1. JSON dict 或 JSON cookie 数组
    if text[0] in ("{", "["):
        try:
            obj = json.loads(text)
            if isinstance(obj, dict):
                if isinstance(obj.get("cookies"), dict):
                    return {str(k): str(v) for k, v in obj["cookies"].items() if v}
                return {
                    str(k): str(v)
                    for k, v in obj.items()
                    if isinstance(v, (str, int, float)) and str(v).strip()
                }
            if isinstance(obj, list):
                out: dict[str, str] = {}
                for item in obj:
                    if isinstance(item, dict) and item.get("name") and item.get("value"):
                        dom = str(item.get("domain") or ".google.com").lower()
                        if any(dom.endswith(d.lstrip(".")) for d in GOOGLE_AUTH_DOMAINS):
                            out[str(item["name"])] = str(item["value"])
                if out:
                    return out
        except json.JSONDecodeError:
            pass

    # 2. Copy as cURL (bash / Windows cmd)
    norm = _normalize_windows_cmd_curl(text)
    stripped_curl = re.sub(r"^\s*[$%#>]\s+(?=curl\b)", "", norm, flags=re.I)
    if re.search(r"^\s*curl\b", stripped_curl, re.I):
        # 优先使用 shlex 解析，失败则退回正则抓取 -b / -H cookie
        extracted: dict[str, str] = {}
        try:
            tokens = shlex.split(stripped_curl.replace("\\\n", " "))
            i = 0
            while i < len(tokens):
                tok = tokens[i]
                if tok in ("-b", "--cookie") and i + 1 < len(tokens):
                    extracted.update(_parse_cookie_pairs(tokens[i + 1]))
                    i += 2
                    continue
                if tok in ("-H", "--header") and i + 1 < len(tokens):
                    hdr = tokens[i + 1]
                    if hdr.lower().startswith("cookie:"):
                        extracted.update(_parse_cookie_pairs(hdr))
                    i += 2
                    continue
                i += 1
        except ValueError:
            pass
        if not extracted:
            for pat in (
                r"""(?:^|\s)(?:-b|--cookie)\s+['"]([^'"]+)['"]""",
                r"""(?:-H|--header)\s+['"]\s*cookie\s*:\s*([^'"]+)['"]""",
            ):
                for m in re.finditer(pat, stripped_curl, flags=re.I):
                    extracted.update(_parse_cookie_pairs(m.group(1)))
        if extracted:
            return extracted

    # 3. Netscape cookies.txt
    if "\t" in text:
        out = {}
        for line in text.splitlines():
            ln = line.strip()
            if not ln or ln.startswith("#"):
                continue
            cols = ln.split("\t")
            if len(cols) >= 7:
                dom = cols[0].lower()
                if any(dom.endswith(d.lstrip(".")) for d in GOOGLE_AUTH_DOMAINS):
                    out[cols[5].strip()] = cols[6].strip()
        if out:
            return out

    # 4. Request Headers 中的 cookie: 行或纯 k=v; 串
    for line in text.splitlines():
        if line.lower().strip().startswith("cookie:"):
            pairs = _parse_cookie_pairs(line)
            if pairs:
                return pairs
    return _parse_cookie_pairs(text)


def _is_tcp_port_free(port: int) -> bool:
    """通过绑定 127.0.0.1:<port> 探测本机 TCP 端口是否空闲。"""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", int(port)))
            return True
    except OSError:
        return False


def _pick_available_port(
    preferred: int = 9222,
    *,
    probe_fn: Callable[[int], bool] | None = None,
) -> int:
    """若 preferred 端口已被占用，则自动退化为系统分配的 127.0.0.1 空闲高端口。"""
    pref = int(preferred)
    checker = probe_fn or _is_tcp_port_free
    if pref > 0 and checker(pref):
        return pref
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            candidate = int(sock.getsockname()[1])
        if probe_fn is None or probe_fn(candidate):
            return candidate
    except OSError:
        pass
    base = pref if pref > 0 else 9222
    for offset in range(1, 200):
        cand = base + offset
        if cand <= 65535 and checker(cand):
            return cand
    return pref


def _default_fetch_cdp_cookies(target_port: int) -> dict[str, str] | None:
    from .auth_providers import GenericCDPProvider

    provider = GenericCDPProvider(
        name=f"cdp:{int(target_port)}",
        cdp_url=f"http://127.0.0.1:{int(target_port)}",
        ports=(int(target_port),),
        timeout=1.0,
    )
    bundle = provider.fetch()
    if bundle is not None and bundle.cookies:
        return dict(bundle.cookies)
    return None


def _invoke_cdp_fetch(fn: Callable[..., Any], target_port: int) -> dict[str, str] | None:
    try:
        sig = inspect.signature(fn)
        positional = [
            p
            for p in sig.parameters.values()
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        has_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in sig.parameters.values())
        raw = fn() if (not positional and not has_varargs) else fn(target_port)
    except (ValueError, TypeError):
        raw = fn(target_port)
    return raw if isinstance(raw, dict) else None


def wait_for_cdp_cookies(
    port: int,
    *,
    timeout_s: float = 180.0,
    poll_interval_s: float = 1.5,
    fetch_fn: Callable[..., dict[str, str] | None] | None = None,
    sleep_fn: Callable[[float], None] | None = None,
) -> dict[str, str] | None:
    """轮询本机 CDP 端口，直到捕获包含 __Secure-1PSID 的有效 Cookie 字典或超时返回 None。"""
    target_port = int(port)
    deadline = time.monotonic() + max(0.0, float(timeout_s))
    interval = max(0.0, float(poll_interval_s))
    sleeper = sleep_fn or time.sleep
    fetcher = fetch_fn or _default_fetch_cdp_cookies

    while True:
        try:
            cookies = _invoke_cdp_fetch(fetcher, target_port)
        except Exception:  # noqa: BLE001
            cookies = None
        if isinstance(cookies, dict) and str(cookies.get("__Secure-1PSID") or "").strip():
            return {
                str(k): str(v)
                for k, v in cookies.items()
                if str(k).strip() and str(v).strip()
            }
        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            return None
        if interval > 0.0:
            sleeper(min(interval, remaining))


def launch_chrome_cdp(
    *,
    browser: str = "auto",
    port: int = 9222,
    url: str = GEMINI_WEB_URL,
    profile_dir: Path | None = None,
    browser_env: BrowserEnvironment | None = None,
    spawn_fn: Callable[..., Any] | None = None,
    auto_fallback_port: bool = True,
    port_probe_fn: Callable[[int], bool] | None = None,
) -> dict[str, Any]:
    """使用独立配置目录在 127.0.0.1:<port> 启动 Chrome / Chromium 调试窗口供用户登录 Gemini。"""
    env = browser_env or detect_browser_environment(probe_cdp=False)
    want = browser.strip().lower()
    chosen: BrowserCandidate | None = None
    if want in ("auto", "default"):
        for bid in env.recommended_chromium_order:
            for cand in env.installed_browsers:
                if cand.browser_id == bid and cand.executable_path:
                    chosen = cand
                    break
            if chosen is not None:
                break
        if chosen is None:
            for cand in env.installed_browsers:
                if cand.supports_cdp and cand.executable_path:
                    chosen = cand
                    break
    else:
        aliases = {"ego": "ego_lite", "ego-lite": "ego_lite"}
        target_id = aliases.get(want, want)
        for cand in env.installed_browsers:
            if cand.browser_id == target_id and cand.executable_path:
                chosen = cand
                break

    if chosen is None:
        return {
            "ok": False,
            "error_code": "ERR_NO_SUPPORTED_BROWSER",
            "message": "未找到可启动 CDP 调试的 Google Chrome、Chromium 或 Ego Lite 可执行文件。",
            "install_commands": list(env.install_commands),
            "guidance": list(env.guidance_lines),
        }

    requested_port = int(port)
    chosen_port = (
        _pick_available_port(requested_port, probe_fn=port_probe_fn)
        if auto_fallback_port
        else requested_port
    )

    prof = profile_dir or (Path.home() / ".config" / "gemini-subagent" / "chrome-cdp-profile")
    prof.mkdir(parents=True, exist_ok=True)
    # 严禁追加 --remote-allow-origins=*，仅监听本机回环地址
    cmd = [
        chosen.executable_path,
        f"--remote-debugging-port={chosen_port}",
        "--remote-debugging-address=127.0.0.1",
        f"--user-data-dir={prof}",
        "--no-first-run",
        url,
    ]
    spawner = spawn_fn or subprocess.Popen
    popen_kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    if env.platform.startswith("win"):
        popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        popen_kwargs["start_new_session"] = True
    spawner(cmd, **popen_kwargs)
    return {
        "ok": True,
        "browser": chosen.browser_id,
        "display_name": chosen.display_name,
        "executable": chosen.executable_path,
        "port": chosen_port,
        "requested_port": requested_port,
        "port_fallback_applied": chosen_port != requested_port,
        "cdp_url": f"http://127.0.0.1:{chosen_port}",
        "profile_dir": str(prof),
        "next_step": f"请在弹出的 {chosen.display_name} 窗口完成 Google / Gemini 登录，然后运行 `gemini-subagent login --cdp-port {chosen_port}` 同步会话。",
    }
