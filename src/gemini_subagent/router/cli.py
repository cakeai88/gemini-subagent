"""gemini-subagent 统一 CLI 入口（login / bind-folder / doctor / mcp-serve / mcp-config / dispatch / fanout / pipeline）。"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import uuid
from pathlib import Path
from typing import Any, Sequence

from ..cloud.adapter import CloudChannelAdapter
from ..cloud.auth_providers import (
    AuthExpiredError,
    AuthManager,
    AuthProvider,
    ChromiumKeychainProvider,
    EgoLiteCDPProvider,
    EnvFileAuthProvider,
    GenericCDPProvider,
    REQUIRED_COOKIE_KEYS,
)
from ..cloud.browser_detect import (
    BrowserEnvironment,
    detect_browser_environment,
    launch_chrome_cdp,
    parse_cookies_from_text,
    read_clipboard_text,
    wait_for_cdp_cookies,
)
from ..cloud.engine import CloudConfig
from .concurrency_guard import (
    AccountTopology,
    SINGLE_ACCOUNT_MAX_CLOUD,
    SINGLE_ACCOUNT_MAX_DESKTOP,
    SINGLE_ACCOUNT_MAX_TOTAL,
    default_account_topology_from_env,
)
from .doctor import SubagentDoctor
from .fanout import FanoutEngine
from .mcp_unified import UnifiedMCPServer
from .models import (
    ChannelType,
    ConflictPolicy,
    FanoutRequest,
    FileLease,
    LeaseMode,
    SubagentError,
    PipelineRequest,
    TaskSpec,
)
from gemini_subagent import __version__
from .pipeline import SynergyPipeline
from .router import SubagentRouter


def _parse_lease_flag(raw: str) -> FileLease:
    if ":" in raw:
        path_part, mode_part = raw.rsplit(":", 1)
        try:
            mode = LeaseMode(mode_part.strip())
        except ValueError:
            mode = LeaseMode.WRITE_EXCLUSIVE
        return FileLease(path=path_part.strip(), mode=mode)
    return FileLease(path=raw.strip(), mode=LeaseMode.WRITE_EXCLUSIVE)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="gemini-subagent",
        description="gemini-subagent 统一双通道控制平面 CLI",
    )
    parser.add_argument(
        "-V",
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # login
    p_login = sub.add_parser(
        "login",
        help="连接默认浏览器（Chrome 优先，推荐 Ego Lite）或剪贴板导入 Gemini 会话",
    )
    p_login.add_argument(
        "--browser",
        choices=["auto", "chrome", "canary", "brave", "arc", "edge", "chromium", "ego", "cdp"],
        default="auto",
        help="指定登录来源：默认 auto（系统默认 Chromium / Chrome 优先 -> Ego Lite CDP -> 通用 CDP -> 本地文件）",
    )
    p_login.add_argument("--profile", default=None, help="可选浏览器 Profile 名称或邮箱关键词")
    def _parse_authuser(raw: str) -> str:
        val = str(raw).strip()
        if not val.isdigit():
            raise argparse.ArgumentTypeError(f"--authuser 必须为非负整数（如 0、1、2），收到: {raw!r}")
        return val

    p_login.add_argument(
        "--authuser",
        type=_parse_authuser,
        default=None,
        help="显式指定 Google 多账号编号（如 0 / 1 / 2，对应 gemini.google.com/u/<N>，便于把云端与桌面端显式绑定到不同账号）",
    )
    p_login.add_argument("--cdp-port", type=int, default=None, help="连接指定本机 127.0.0.1 CDP 端口（如 9222）")
    p_login.add_argument(
        "--launch-chrome-cdp",
        action="store_true",
        help="以独立配置目录在 127.0.0.1 启动 Chrome/Chromium 调试窗口（Windows Chrome v20 推荐）",
    )
    p_login.add_argument(
        "--wait",
        action="store_true",
        help="配合 --launch-chrome-cdp 或 --cdp-port 自动等待登录完成并落盘 Cookie",
    )
    p_login.add_argument(
        "--wait-timeout",
        type=float,
        default=180.0,
        help="等待 CDP 登录捕获的超时秒数（默认 180 秒）",
    )
    p_login.add_argument(
        "--clipboard",
        action="store_true",
        help="从系统剪贴板导入 Copy as cURL (bash/cmd)、Cookie Header、JSON 或 cookies.txt",
    )
    p_login.add_argument(
        "--stdin",
        action="store_true",
        help="从标准输入 (stdin) 导入 Copy as cURL、Cookie Header、JSON 或 cookies.txt（无头 Linux 推荐）",
    )
    p_login.add_argument("--file", default=None, help="从指定文件导入 cURL / Cookie / JSON / cookies.txt")
    p_login.add_argument("--detect-only", action="store_true", help="仅探测本机浏览器生态并输出登录建议")
    p_login.add_argument("--quiet", action="store_true", help="安静模式（成功时仅输出最简结果）")
    p_login.add_argument("--json", action="store_true", dest="as_json")

    # mcp-serve
    p_mcp = sub.add_parser("mcp-serve", help="启动统一 MCP 服务器")
    p_mcp.add_argument("--transport", choices=["stdio", "sse"], default="stdio")
    p_mcp.add_argument("--port", type=int, default=8765)
    p_mcp.add_argument("--compat-only", choices=["none", "all"], default="all")

    # mcp-config
    p_cfg = sub.add_parser("mcp-config", help="输出可直接粘贴的 MCP 客户端 JSON 配置")
    p_cfg.add_argument(
        "--client",
        choices=["claude-code", "cursor", "codex", "antigravity", "generic"],
        default="generic",
        help="目标 MCP 客户端（claude-code / cursor / codex / antigravity / generic）",
    )
    p_cfg.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="以纯净合法 JSON 输出（默认即为纯 JSON）",
    )

    # dispatch
    p_disp = sub.add_parser("dispatch", help="单任务智能分流执行")
    p_disp.add_argument("--prompt", required=True)
    p_disp.add_argument("--channel", choices=["auto", "cloud", "desktop"], default="auto")
    p_disp.add_argument("--lease", action="append", default=[], help="格式: path:mode")
    p_disp.add_argument("--workdir", default=None)
    p_disp.add_argument("--json", action="store_true", dest="as_json")

    # fanout
    p_fan = sub.add_parser("fanout", help="双通道安全并发扇出（默认单账号合并上限 <= 3）")
    p_fan.add_argument("--spec", required=True, help="任务清单 JSON 文件路径")
    p_fan.add_argument(
        "--account-topology",
        choices=["single_account", "dual_account"],
        default=None,
        help="账号拓扑：single_account（默认，Web+Desktop 共用单账号 <=3）或 dual_account（双独立账号最高 4+4）",
    )
    p_fan.add_argument("--total-max", type=int, default=None, help="跨通道全局在途上限（默认按账号拓扑自动钳位）")
    p_fan.add_argument("--cloud-max", type=int, default=SINGLE_ACCOUNT_MAX_CLOUD)
    p_fan.add_argument("--desktop-max", type=int, default=SINGLE_ACCOUNT_MAX_DESKTOP)
    p_fan.add_argument("--cloud-account-hash", default="")
    p_fan.add_argument("--desktop-account-hash", default="")
    p_fan.add_argument("--policy", choices=["fail_fast", "wave_schedule"], default="fail_fast")
    p_fan.add_argument("--repo", default=".")
    p_fan.add_argument("--json", action="store_true", dest="as_json")

    # pipeline
    p_pipe = sub.add_parser("pipeline", help="执行三阶段自动联觉流水线")
    p_pipe.add_argument("--objective", required=True)
    p_pipe.add_argument("--repo", required=True)
    p_pipe.add_argument("--paths", required=True, help="逗号分隔的目标路径")
    p_pipe.add_argument("--test-cmd", default="pytest -q")
    p_pipe.add_argument("--max-repair-rounds", type=int, default=2)
    p_pipe.add_argument("--allow-dirty", action="store_true")
    p_pipe.add_argument("--json", action="store_true", dest="as_json")

    # bind-folder
    p_bind = sub.add_parser(
        "bind-folder",
        help="macOS Gemini.app 一键剪贴板引导绑定项目目录（零弹窗、不抢鼠标，自动推荐安全父级工作区）",
    )
    p_bind.add_argument("--dir", required=True, help="目标项目目录路径")
    p_bind.add_argument(
        "--wait-sec",
        type=float,
        default=120.0,
        help="等待在 Gemini.app 手动完成绑定的超时秒数（默认 120 秒）",
    )
    p_bind.add_argument(
        "--exact",
        action="store_true",
        help="强制仅绑定精确项目目录，不自动推荐父级工作区目录",
    )
    p_bind.add_argument("--json", action="store_true", dest="as_json")

    # cleanup
    p_clean = sub.add_parser(
        "cleanup",
        help="批量删除当天（或指定日期）未复用/溢出的 Gemini.app 自动化会话，防止侧栏与内存膨胀",
    )
    p_clean.add_argument("--today", action="store_true", help="仅清理当天（默认）的未复用/溢出自动化会话")
    p_clean.add_argument("--date", default=None, help="指定清理日期（YYYY-MM-DD）")
    p_clean.add_argument("--all-tracked", action="store_true", help="清理全部已追踪历史自动化会话")
    p_clean.add_argument("--dir", default=None, help="可选：仅清理指定项目目录对应的会话")
    p_clean.add_argument("--keep", type=int, default=4, help="保留最健康的复用池槽位数（默认 4；传 0 删除全部空闲会话）")
    p_clean.add_argument("--authuser", default=None, help="指定 Web HTTP GzXR5e 批量删除使用的 Google 账号编号（默认 0）")
    p_clean.add_argument("--ax-only", action="store_true", help="跳过 Web HTTP GzXR5e 强制走 macOS 本地 AX 删除")
    p_clean.add_argument("--dry-run", action="store_true", help="仅预览待删清单不执行删除")
    p_clean.add_argument("--json", dest="as_json", action="store_true", default=False, help="以 JSON 输出清理结果")

    # doctor
    p_doc = sub.add_parser("doctor", help="全栈双通道健康诊断")
    p_doc.add_argument("--deep", action="store_true")
    p_doc.add_argument("--repo", default=".")
    p_doc.add_argument("--json", action="store_true", dest="as_json")

    return parser


def _emit(data: dict[str, Any], as_json: bool) -> None:
    if as_json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        print(json.dumps(data, ensure_ascii=False))


def _resolve_mcp_command(
    *,
    which_fn: Any = None,
    executable: str | None = None,
) -> tuple[str, list[str]]:
    """探测 gemini-subagent 可执行文件绝对路径，缺失时回落至当前 Python 模块入口。"""
    base_args = ["mcp-serve", "--transport", "stdio", "--compat-only", "all"]
    py_exec = os.path.abspath(executable or sys.executable)
    exe_name = "gemini-subagent.exe" if sys.platform == "win32" else "gemini-subagent"
    sibling = Path(py_exec).parent / exe_name
    if sibling.is_file() and (sys.platform == "win32" or os.access(sibling, os.X_OK)):
        return str(sibling), base_args
    finder = which_fn or shutil.which
    found = finder("gemini-subagent")
    if found:
        return os.path.abspath(found), base_args
    return py_exec, ["-m", "gemini_subagent.router.cli", *base_args]


def build_mcp_config(
    client: str = "generic",
    *,
    which_fn: Any = None,
    executable: str | None = None,
) -> dict[str, Any]:
    """生成可直接粘贴至主流 MCP 客户端的纯净配置字典。"""
    del client
    command, args = _resolve_mcp_command(which_fn=which_fn, executable=executable)
    return {
        "mcpServers": {
            "gemini-subagent": {
                "command": command,
                "args": args,
                "env": {
                    "SUBAGENT_ACCOUNT_TOPOLOGY": "single_account",
                    "PYTHONUNBUFFERED": "1",
                },
            }
        }
    }


def _run_login(
    args: argparse.Namespace,
    *,
    browser_env: BrowserEnvironment | None = None,
    clipboard_reader: Any = None,
    stdin_reader: Any = None,
    cdp_launcher: Any = None,
    cdp_waiter: Any = None,
) -> int:
    should_probe_cdp = not (
        args.detect_only
        or args.clipboard
        or args.file
        or getattr(args, "stdin", False)
        or args.launch_chrome_cdp
    )
    benv = browser_env or detect_browser_environment(probe_cdp=should_probe_cdp)

    if args.detect_only:
        payload = {
            "ok": not benv.needs_chrome_install,
            "error_code": "ERR_NO_SUPPORTED_BROWSER" if benv.needs_chrome_install else None,
            "browser_environment": benv.to_dict(),
        }
        if args.as_json:
            _emit(payload, True)
        else:
            print(
                f"[gemini-subagent] OS={benv.platform} | default={benv.default_browser or 'unknown'} | "
                f"chrome={'yes' if benv.chrome_installed else 'no'} | "
                f"ego_lite={'yes' if benv.ego_lite_installed else 'no'} | "
                f"chromium={benv.chromium_browsers or []}"
            )
            for line in benv.guidance_lines:
                print(f"  - {line}")
        return 0

    if args.launch_chrome_cdp:
        port = int(args.cdp_port or 9222)
        launcher = cdp_launcher or launch_chrome_cdp
        res = launcher(browser=args.browser, port=port, browser_env=benv)
        if not res.get("ok"):
            if args.as_json:
                _emit(res, True)
            else:
                print(f"[gemini-subagent][WARN] {res.get('message')}", file=sys.stderr)
                for line in res.get("guidance") or []:
                    print(f"  - {line}", file=sys.stderr)
            return 1

        if getattr(args, "wait", False):
            actual_port = int(res.get("port") or port)
            wait_timeout = float(getattr(args, "wait_timeout", 180.0))
            if not args.as_json and not args.quiet:
                print(
                    f"[gemini-subagent] 已启动 {res['display_name']} 调试窗口 ({res['cdp_url']})，"
                    f"正在等待完成 Gemini 登录（超时 {int(wait_timeout)} 秒）...",
                    file=sys.stderr,
                )
            waiter = cdp_waiter or wait_for_cdp_cookies
            cookies = waiter(actual_port, timeout_s=wait_timeout)
            if not cookies:
                err_payload = {
                    "ok": False,
                    "error_code": "ERR_CDP_WAIT_TIMEOUT",
                    "error_message": f"等待端口 {actual_port} 登录超时（{int(wait_timeout)} 秒内未捕获有效 __Secure-1PSID Cookie）。",
                    "port": actual_port,
                    "cdp_url": res.get("cdp_url", f"http://127.0.0.1:{actual_port}"),
                    "next_step": res.get("next_step", ""),
                }
                if args.as_json:
                    _emit(err_payload, True)
                else:
                    print(f"[gemini-subagent][WARN] {err_payload['error_message']}", file=sys.stderr)
                return 1
            adapter = CloudChannelAdapter()
            bundle = adapter.save_cookie_bundle(
                cookies,
                source=f"cdp:{actual_port}",
                authuser=getattr(args, "authuser", None),
            )
            out = {
                "ok": True,
                "source": bundle.source,
                "cookie_keys": len(bundle.cookies),
                "cookie_fingerprint": bundle.diagnostics.get("cookie_fingerprint", ""),
                "authuser": bundle.diagnostics.get("authuser", ""),
                "browser": res.get("browser", ""),
                "display_name": res.get("display_name", ""),
                "port": actual_port,
                "cdp_url": res.get("cdp_url", f"http://127.0.0.1:{actual_port}"),
                "waited": True,
                "platform": benv.platform,
            }
            if not args.quiet or args.as_json:
                _emit(out, args.as_json)
            return 0

        if args.as_json:
            _emit(res, True)
        else:
            print(f"[gemini-subagent] 已启动 {res['display_name']} 调试窗口 ({res['cdp_url']})")
            print(f"  -> {res['next_step']}")
        return 0

    adapter = CloudChannelAdapter()

    # 1. 剪贴板、标准输入或文件手工导入（Safari / Firefox / 无头 Linux / Windows Chrome v20 通用）
    if args.clipboard or args.file or getattr(args, "stdin", False):
        if args.file:
            p = Path(args.file).expanduser()
            if not p.is_file():
                _emit(
                    {
                        "ok": False,
                        "error_code": "ERR_COOKIE_FILE_NOT_FOUND",
                        "error_message": f"未找到 Cookie / cURL 文件: {p}",
                    },
                    args.as_json,
                )
                return 1
            raw_text = p.read_text(encoding="utf-8", errors="replace")
            src = f"file:{p.name}"
        elif getattr(args, "stdin", False):
            reader = stdin_reader or sys.stdin.read
            raw_text = reader()
            src = "stdin"
        else:
            reader = clipboard_reader or read_clipboard_text
            raw_text = reader()
            src = "clipboard"

        cookies = parse_cookies_from_text(raw_text)
        missing = [k for k in REQUIRED_COOKIE_KEYS if not cookies.get(k)]
        if missing:
            _emit(
                {
                    "ok": False,
                    "error_code": "ERR_INVALID_COOKIE_PAYLOAD",
                    "error_message": f"未能从 {src} 解析出必需的 Google 登录态键 ({', '.join(missing)})。",
                    "hint": "请在浏览器登录 gemini.google.com，打开 DevTools Network 面板右键请求选择 Copy as cURL 后重试。",
                },
                args.as_json,
            )
            return 1
        bundle = adapter.save_cookie_bundle(
            cookies,
            source=src,
            authuser=getattr(args, "authuser", None),
        )
        out = {
            "ok": True,
            "source": bundle.source,
            "cookie_keys": len(bundle.cookies),
            "cookie_fingerprint": bundle.diagnostics.get("cookie_fingerprint", ""),
            "authuser": bundle.diagnostics.get("authuser", ""),
            "platform": benv.platform,
        }
        if not args.quiet or args.as_json:
            _emit(out, args.as_json)
        return 0

    # 1b. 指定 --cdp-port 搭配 --wait 时轮询等待有效 Cookie
    if getattr(args, "wait", False) and args.cdp_port:
        actual_port = int(args.cdp_port)
        wait_timeout = float(getattr(args, "wait_timeout", 180.0))
        waiter = cdp_waiter or wait_for_cdp_cookies
        cookies = waiter(actual_port, timeout_s=wait_timeout)
        if not cookies:
            err_payload = {
                "ok": False,
                "error_code": "ERR_CDP_WAIT_TIMEOUT",
                "error_message": f"等待端口 {actual_port} 登录超时（{int(wait_timeout)} 秒内未捕获有效 __Secure-1PSID Cookie）。",
                "port": actual_port,
            }
            if args.as_json:
                _emit(err_payload, True)
            else:
                print(f"[gemini-subagent][WARN] {err_payload['error_message']}", file=sys.stderr)
            return 1
        bundle = adapter.save_cookie_bundle(
            cookies,
            source=f"cdp:{actual_port}",
            authuser=getattr(args, "authuser", None),
        )
        out = {
            "ok": True,
            "source": bundle.source,
            "cookie_keys": len(bundle.cookies),
            "cookie_fingerprint": bundle.diagnostics.get("cookie_fingerprint", ""),
            "authuser": bundle.diagnostics.get("authuser", ""),
            "port": actual_port,
            "waited": True,
            "platform": benv.platform,
        }
        if not args.quiet or args.as_json:
            _emit(out, args.as_json)
        return 0

    # 2. 自动浏览器连接（Chrome 默认优先 -> 其他 Chromium -> Ego Lite CDP -> 通用 CDP）
    providers: list[AuthProvider] = []
    if args.cdp_port:
        providers.append(GenericCDPProvider(name=f"cdp:{args.cdp_port}", ports=(int(args.cdp_port),)))
    elif args.browser == "ego":
        providers.append(EgoLiteCDPProvider())
    elif args.browser == "cdp":
        providers.append(GenericCDPProvider(ports=(9222, 9223, 9229)))
    elif args.browser != "auto":
        providers.append(ChromiumKeychainProvider(browsers=(args.browser,), profile=args.profile))
        providers.append(GenericCDPProvider(ports=(9222, 9223)))
    else:
        if benv.needs_chrome_install and not benv.active_cdp_ports:
            # 仍检查是否已有现存环境变量/手工 Cookie 文件
            existing = EnvFileAuthProvider().fetch()
            if existing is None or not all(existing.cookies.get(k) for k in REQUIRED_COOKIE_KEYS):
                payload = {
                    "ok": False,
                    "error_code": "ERR_NO_SUPPORTED_BROWSER",
                    "error_message": "未检测到 Google Chrome、其他 Chromium 浏览器或 Ego Lite，无法自动提取登录态。",
                    "install_commands": benv.install_commands,
                    "guidance": benv.guidance_lines,
                }
                if args.as_json:
                    _emit(payload, True)
                else:
                    print(f"[gemini-subagent][WARN] {payload['error_message']}", file=sys.stderr)
                    for line in benv.guidance_lines:
                        print(f"  - {line}", file=sys.stderr)
                return 1
        if not benv.platform.startswith("win"):
            providers.append(
                ChromiumKeychainProvider(
                    browsers=tuple(benv.recommended_chromium_order),
                    profile=args.profile,
                )
            )
        providers.append(EgoLiteCDPProvider())
        providers.append(GenericCDPProvider(ports=(9222, 9223, 9229)))
        providers.append(EnvFileAuthProvider())

    cfg = CloudConfig.from_env()
    mgr = AuthManager(cache_dir=cfg.cache_dir, providers=providers, cache_ttl_sec=0.0)
    try:
        bundle = mgr.refresh(min_after=0.0)
        saved = adapter.save_cookie_bundle(
            bundle.cookies,
            source=bundle.source,
            authuser=getattr(args, "authuser", None),
        )
        out = {
            "ok": True,
            "source": saved.source,
            "cookie_keys": len(saved.cookies),
            "cookie_fingerprint": saved.diagnostics.get("cookie_fingerprint", ""),
            "authuser": saved.diagnostics.get("authuser", ""),
            "browser_environment": {
                "chrome_installed": benv.chrome_installed,
                "ego_lite_installed": benv.ego_lite_installed,
                "default_browser": benv.default_browser,
            },
        }
        if not args.quiet or args.as_json:
            _emit(out, args.as_json)
        return 0
    except AuthExpiredError as exc:
        payload = {
            "ok": False,
            "error_code": "ERR_AUTH_LOGIN_FAILED",
            "error_message": str(exc),
            "install_commands": benv.install_commands,
            "guidance": benv.guidance_lines,
        }
        if args.as_json:
            _emit(payload, True)
        else:
            print(f"[gemini-subagent][ERROR] 自动登录未获取到有效 Gemini Cookie。", file=sys.stderr)
            for line in benv.guidance_lines:
                print(f"  - {line}", file=sys.stderr)
        return 1


def _run_bind_folder(
    args: argparse.Namespace,
    *,
    platform_name: str | None = None,
    guided_connect_fn: Any = None,
) -> int:
    eff_platform = platform_name or sys.platform
    as_json = bool(getattr(args, "as_json", False))
    if eff_platform != "darwin":
        payload = {
            "ok": False,
            "code": 1,
            "error_code": "ERR_DESKTOP_MACOS_ONLY",
            "error_message": f"ERR_DESKTOP_MACOS_ONLY: bind-folder 仅支持 macOS + Gemini.app（当前平台: {eff_platform}）",
            "hint": "Windows 与 Linux 宿主请直接使用 Cloud 通道，无需绑定 Gemini.app 目录。",
            "platform": eff_platform,
        }
        if as_json:
            _emit(payload, True)
        else:
            print(f"[gemini-subagent][ERROR] {payload['error_message']}", file=sys.stderr)
            print(f"  -> {payload['hint']}", file=sys.stderr)
        return 1

    from ..desktop import runner as desktop_runner

    connect_fn = guided_connect_fn or desktop_runner.guided_connect_folder
    wait_sec = float(getattr(args, "wait_sec", 120.0))
    auto_root = not bool(getattr(args, "exact", False))
    res = connect_fn(
        Path(args.dir),
        wait_sec=wait_sec,
        auto_root=auto_root,
        emit_guidance=not as_json,
    )
    if not isinstance(res, dict):
        res = {"ok": False, "code": 13, "error_code": "ERR_BIND_FAILED", "error": "invalid_bind_result"}
    if not res.get("ok") and res.get("error") and "error_message" not in res:
        res["error_message"] = str(res["error"])

    if as_json:
        _emit(res, True)
    elif res.get("ok"):
        acct = res.get("active_user_alias") or "default"
        if res.get("already_connected"):
            print(
                f"[gemini-subagent] 目录已连接（账号={acct}，"
                f"mode={res.get('folder_mode', '')}，mount={res.get('mount_dir', '')}）"
            )
        else:
            print(
                f"[gemini-subagent] 目录绑定成功（账号={acct}，"
                f"mode={res.get('folder_mode', '')}，mount={res.get('mount_dir', '')}，"
                f"轮询={res.get('polls', 0)}次）"
            )
    else:
        print(
            f"[gemini-subagent][ERROR] {res.get('error_code', 'ERR_BIND_FAILED')}: "
            f"{res.get('error_message') or res.get('error') or '目录绑定失败'}",
            file=sys.stderr,
        )
    return 0 if res.get("ok") else 1


def main(
    argv: Sequence[str] | None = None,
    *,
    router: SubagentRouter | None = None,
) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "login":
        return _run_login(args)

    if args.command == "bind-folder":
        eff_platform = router.platform if router is not None else sys.platform
        return _run_bind_folder(args, platform_name=eff_platform)

    if args.command == "mcp-config":
        cfg = build_mcp_config(client=args.client)
        _emit(cfg, True)
        return 0

    active_router = router or SubagentRouter()

    try:
        if args.command == "mcp-serve":
            server = UnifiedMCPServer(active_router, compat_only=args.compat_only)
            if args.transport == "stdio":
                server.serve_stdio()
                return 0
            print(
                json.dumps(
                    {
                        "ok": False,
                        "error_code": "ERR_SSE_NOT_CONFIGURED",
                        "error_message": f"SSE 传输需要外部 ASGI 宿主绑定端口 {args.port}",
                    },
                    ensure_ascii=False,
                ),
                file=sys.stderr,
            )
            return 1

        if args.command == "dispatch":
            task = TaskSpec(
                task_id=f"cli_{uuid.uuid4().hex[:8]}",
                prompt=args.prompt,
                channel=ChannelType(args.channel),
                workdir=args.workdir,
                leases=[_parse_lease_flag(lv) for lv in args.lease],
            )
            res = active_router.dispatch(task)
            _emit(res.to_dict(), args.as_json)
            return 0 if res.status.value == "succeeded" else 1

        if args.command == "fanout":
            spec_data = json.loads(Path(args.spec).read_text(encoding="utf-8"))
            raw_tasks = spec_data if isinstance(spec_data, list) else spec_data.get("tasks", [])
            tasks: list[TaskSpec] = []
            for idx, item in enumerate(raw_tasks):
                leases = [
                    FileLease(
                        path=str(lv["path"]),
                        mode=LeaseMode(lv.get("mode", "write_exclusive")),
                        is_glob=bool(lv.get("is_glob", False)),
                    )
                    for lv in (item.get("leases") or [])
                ]
                tasks.append(
                    TaskSpec(
                        task_id=str(item.get("task_id") or f"fan_{idx}"),
                        prompt=str(item.get("prompt", "")),
                        channel=ChannelType(item.get("channel", "auto")),
                        workdir=item.get("workdir"),
                        leases=leases,
                        requires_local_fs=bool(item.get("requires_local_fs", False)),
                        requires_shell_exec=bool(item.get("requires_shell_exec", False)),
                        requires_web_search=bool(item.get("requires_web_search", False)),
                    )
                )
            engine = FanoutEngine(active_router)
            topology = (
                AccountTopology(args.account_topology)
                if args.account_topology
                else default_account_topology_from_env()
            )
            res = engine.run(
                FanoutRequest(
                    tasks=tasks,
                    account_topology=topology,
                    max_total_concurrency=args.total_max,
                    max_cloud_concurrency=args.cloud_max,
                    max_desktop_concurrency=args.desktop_max,
                    cloud_account_hash=args.cloud_account_hash,
                    desktop_account_hash=args.desktop_account_hash,
                    conflict_policy=ConflictPolicy(args.policy),
                    repo_root=args.repo,
                )
            )
            _emit(res.to_dict(), args.as_json)
            return 0 if res.ok else 1

        if args.command == "pipeline":
            pipe = SynergyPipeline(active_router)
            paths = [p.strip() for p in args.paths.split(",") if p.strip()]
            res = pipe.run(
                PipelineRequest(
                    objective=args.objective,
                    repo_root=args.repo,
                    target_paths=paths,
                    test_command=args.test_cmd,
                    max_repair_rounds=args.max_repair_rounds,
                    require_clean_git=not args.allow_dirty,
                )
            )
            _emit(res.to_dict(), args.as_json)
            return 0 if res.status == "passed" else 1

        if args.command == "cleanup":
            desk = DesktopChannelAdapter()
            res = desk.cleanup_conversations(
                target_date=args.date,
                all_tracked=bool(args.all_tracked),
                project_dir=args.dir,
                keep_slots=int(args.keep),
                dry_run=bool(args.dry_run),
                authuser=getattr(args, "authuser", None),
                ax_only=bool(getattr(args, "ax_only", False)),
            )
            if args.as_json:
                _emit(res, True)
            else:
                print(res.get("message") or json.dumps(res, ensure_ascii=False))
            return 0 if res.get("ok") else 1

        if args.command == "doctor":
            doc = SubagentDoctor(active_router, repo_root=args.repo)
            report = doc.run(deep_check=args.deep)
            _emit(report.to_dict(), args.as_json)
            return 1 if report.overall_status == "CRITICAL" else 0

    except SubagentError as exc:
        _emit(
            {
                "ok": False,
                "error_code": exc.error_code,
                "error_message": exc.message,
                "hint": exc.hint,
            },
            getattr(args, "as_json", True),
        )
        return 1

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
