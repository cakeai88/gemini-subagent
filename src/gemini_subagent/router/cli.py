"""gemini-subagent 统一 CLI 入口（login / doctor / mcp-serve / dispatch / fanout / pipeline）。"""

from __future__ import annotations

import argparse
import json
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
    p_login.add_argument("--cdp-port", type=int, default=None, help="连接指定本机 127.0.0.1 CDP 端口（如 9222）")
    p_login.add_argument(
        "--launch-chrome-cdp",
        action="store_true",
        help="以独立配置目录在 127.0.0.1 启动 Chrome/Chromium 调试窗口（Windows Chrome v20 推荐）",
    )
    p_login.add_argument(
        "--clipboard",
        action="store_true",
        help="从系统剪贴板导入 Copy as cURL (bash/cmd)、Cookie Header、JSON 或 cookies.txt",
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


def _run_login(
    args: argparse.Namespace,
    *,
    browser_env: BrowserEnvironment | None = None,
    clipboard_reader: Any = None,
) -> int:
    benv = browser_env or detect_browser_environment(probe_cdp=not args.detect_only)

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
        res = launch_chrome_cdp(browser=args.browser, port=port, browser_env=benv)
        if args.as_json:
            _emit(res, True)
        else:
            if res.get("ok"):
                print(f"[gemini-subagent] 已启动 {res['display_name']} 调试窗口 ({res['cdp_url']})")
                print(f"  -> {res['next_step']}")
            else:
                print(f"[gemini-subagent][WARN] {res.get('message')}", file=sys.stderr)
                for line in res.get("guidance") or []:
                    print(f"  - {line}", file=sys.stderr)
        return 0 if res.get("ok") else 1

    adapter = CloudChannelAdapter()

    # 1. 剪贴板或文件手工导入（Safari / Firefox / Windows Chrome v20 通用）
    if args.clipboard or args.file:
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
        bundle = adapter.save_cookie_bundle(cookies, source=src)
        out = {
            "ok": True,
            "source": bundle.source,
            "cookie_keys": len(bundle.cookies),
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
        adapter.save_cookie_bundle(bundle.cookies, source=bundle.source)
        out = {
            "ok": True,
            "source": bundle.source,
            "cookie_keys": len(bundle.cookies),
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


def main(
    argv: Sequence[str] | None = None,
    *,
    router: SubagentRouter | None = None,
) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "login":
        return _run_login(args)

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
