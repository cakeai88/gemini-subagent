"""全新 GitHub 用户多环境模拟与跨平台（macOS / Windows / Linux）回归测试套件。"""

from __future__ import annotations

import builtins
import hashlib
import importlib
import io
import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from gemini_subagent.cloud import (
    CHROME_DOWNLOAD_URL,
    CloudChannelAdapter,
    create_cloud_adapter,
    detect_browser_environment,
    launch_chrome_cdp,
    parse_cookies_from_text,
)
from gemini_subagent.cloud.adapter import _harden_windows_file_acl
from gemini_subagent.cloud.browser_detect import _pick_available_port, wait_for_cdp_cookies
from gemini_subagent.desktop import DesktopChannelAdapter, create_desktop_adapter, resolve_helper_binary
from gemini_subagent.router import (
    ChannelHealth,
    ChannelUnavailableError,
    HealthLevel,
    SubagentDoctor,
    SubagentRouter,
    TaskSpec,
    UnifiedMCPServer,
)
from gemini_subagent.router.cli import _run_login, build_mcp_config, build_parser, main as cli_main


# =========================================================================
# 1. 浏览器探测与 Chrome 默认优先 + Ego Lite 推荐矩阵
# =========================================================================


def test_macos_new_user_chrome_only_no_ego_lite() -> None:
    """场景 A：全新 macOS 用户仅有 Google Chrome，没有安装 Ego Lite。"""
    chrome_bin = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
    benv = detect_browser_environment(
        platform_name="darwin",
        path_exists_fn=lambda p: p == chrome_bin,
        which_fn=lambda _b: None,
        default_browser_override="chrome",
        probe_cdp=False,
    )
    assert benv.chrome_installed is True
    assert benv.ego_lite_installed is False
    assert benv.needs_chrome_install is False
    assert benv.recommended_chromium_order[0] == "chrome"
    assert benv.recommended_auth_chain[0] == "chromium_keychain"
    assert benv.primary_strategy == "chrome_keychain_wal"
    joined = "\n".join(benv.guidance_lines)
    assert "Google Chrome" in joined
    assert "Ego Lite" in joined


def test_macos_default_brave_prioritized_then_chrome() -> None:
    """场景 A2：用户系统默认浏览器是 Brave 且同时装了 Chrome，默认浏览器排第一、Chrome 紧随其后。"""
    present = {
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
    }
    benv = detect_browser_environment(
        platform_name="darwin",
        path_exists_fn=lambda p: p in present,
        which_fn=lambda _b: None,
        default_browser_override="brave",
        probe_cdp=False,
    )
    assert benv.recommended_chromium_order[:2] == ["brave", "chrome"]
    assert benv.needs_chrome_install is False


def test_macos_safari_only_prompts_chrome_download_and_ego_lite_recommendation(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """场景 B：macOS 新用户只有 Safari（无 Chrome、无 Ego Lite），清晰提示下载 Chrome、推荐 Ego Lite 与剪贴板兜底。"""
    safari_bin = "/Applications/Safari.app/Contents/MacOS/Safari"
    benv = detect_browser_environment(
        platform_name="darwin",
        path_exists_fn=lambda p: p == safari_bin,
        which_fn=lambda _b: None,
        default_browser_override="safari",
        probe_cdp=False,
    )
    assert benv.chrome_installed is False
    assert benv.ego_lite_installed is False
    assert benv.needs_chrome_install is True
    assert any("google-chrome" in cmd for cmd in benv.install_commands)
    joined = "\n".join(benv.guidance_lines)
    assert CHROME_DOWNLOAD_URL in joined
    assert "Ego Lite" in joined
    assert "--clipboard" in joined

    # CLI login 在无受支持浏览器且无本地 Cookie 时返回 ERR_NO_SUPPORTED_BROWSER
    monkeypatch.setenv("GEMINI_SUBAGENT_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setenv("AGX_HOME", str(tmp_path / "agx"))
    monkeypatch.delenv("SUBAGENT_GOOGLE_COOKIES", raising=False)
    monkeypatch.delenv("SUBAGENT_COOKIE_FILE", raising=False)

    parser = build_parser()
    args = parser.parse_args(["login", "--json"])
    rc = _run_login(args, browser_env=benv)
    assert rc == 1
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is False
    assert out["error_code"] == "ERR_NO_SUPPORTED_BROWSER"
    assert len(out["install_commands"]) >= 1

    # launch_chrome_cdp 在无 Chrome 时也给出友好错误而非异常崩溃
    launch_res = launch_chrome_cdp(browser_env=benv)
    assert launch_res["ok"] is False
    assert launch_res["error_code"] == "ERR_NO_SUPPORTED_BROWSER"


def test_macos_ego_lite_user_detected_and_supported() -> None:
    """场景 C：macOS 用户装有 Ego Lite，自动识别为推荐协同浏览器且不要求强制安装 Chrome。"""
    ego_bin = "/Applications/Ego Lite.app/Contents/MacOS/Ego Lite"
    benv = detect_browser_environment(
        platform_name="darwin",
        path_exists_fn=lambda p: p == ego_bin,
        which_fn=lambda _b: None,
        default_browser_override="safari",
        probe_cdp=True,
        cdp_probe_fn=lambda port: (
            {"Browser": "Ego Lite/1.0", "webSocketDebuggerUrl": "ws://127.0.0.1:9229/devtools/browser/1"}
            if port == 9229
            else None
        ),
    )
    assert benv.ego_lite_installed is True
    assert benv.ego_lite_cdp_port == 9229
    assert benv.needs_chrome_install is False
    assert benv.recommended_auth_chain[0] == "ego_lite_cdp"


# =========================================================================
# 2. Windows 模拟用户场景（Cloud-Only / 无 fcntl / Chrome v20 CDP & cURL）
# =========================================================================


def test_windows_simulated_imports_zero_fcntl_crash() -> None:
    """场景 D1：模拟 Windows 缺失 fcntl/pwd/termios 时，核心与上游模块均可无报错导入。"""
    real_import = builtins.__import__

    def _no_posix_import(name: str, *args: Any, **kwargs: Any) -> Any:
        if name in ("fcntl", "pwd", "termios", "grp", "resource"):
            raise ModuleNotFoundError(f"No module named '{name}'")
        return real_import(name, *args, **kwargs)

    targets = [
        "gemini_subagent",
        "gemini_subagent.cloud.file_lock",
        "gemini_subagent.cloud.browser_detect",
        "gemini_subagent.cloud.auth_providers",
        "gemini_subagent.cloud.worker_pool",
        "gemini_subagent.cloud.upstream.agx_cli",
        "gemini_subagent.cloud.upstream.mcp_server",
        "gemini_subagent.cloud.upstream.mcp_http",
        "gemini_subagent.desktop.ax_client",
        "gemini_subagent.desktop.runner",
        "gemini_subagent.desktop.engine",
        "gemini_subagent.desktop.adapter",
    ]
    saved: dict[str, Any] = {}
    try:
        for mod_name in ("fcntl", "pwd", *targets):
            if mod_name in sys.modules:
                saved[mod_name] = sys.modules.pop(mod_name)
        builtins.__import__ = _no_posix_import
        for mod_name in targets:
            loaded = importlib.import_module(mod_name)
            assert loaded is not None
    finally:
        builtins.__import__ = real_import
        for mod_name in targets:
            sys.modules.pop(mod_name, None)
        sys.modules.update(saved)


def test_windows_cloud_only_browser_detection_and_cdp_launcher(tmp_path: Path) -> None:
    """场景 D2：Windows 有/无 Chrome 的检测、winget 引导、独立 CDP 启动参数与 Desktop 降级。"""
    # Windows 无任何 Chromium 浏览器（仅 Firefox）
    win_ff = detect_browser_environment(
        platform_name="win32",
        env={"LOCALAPPDATA": r"C:\Users\alice\AppData\Local", "PROGRAMFILES": r"C:\Program Files"},
        path_exists_fn=lambda p: p.endswith("firefox.exe"),
        which_fn=lambda _b: None,
        default_browser_override="firefox",
        probe_cdp=False,
    )
    assert win_ff.needs_chrome_install is True
    assert any("winget install" in c for c in win_ff.install_commands)
    assert win_ff.recommended_auth_chain[0] == "generic_cdp"

    # Windows 安装了 Chrome：支持 --launch-chrome-cdp，且不传递 POSIX 专属 start_new_session
    chrome_exe = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
    win_chrome = detect_browser_environment(
        platform_name="win32",
        env={"LOCALAPPDATA": r"C:\Users\alice\AppData\Local", "PROGRAMFILES": r"C:\Program Files"},
        path_exists_fn=lambda p: p == chrome_exe,
        which_fn=lambda _b: None,
        default_browser_override="chrome",
        probe_cdp=False,
    )
    assert win_chrome.chrome_installed is True
    assert win_chrome.needs_chrome_install is False
    spawned: list[tuple[list[str], dict[str, Any]]] = []
    res = launch_chrome_cdp(
        browser="auto",
        port=9222,
        profile_dir=tmp_path / "win-cdp",
        browser_env=win_chrome,
        spawn_fn=lambda cmd, **kw: spawned.append((cmd, kw)),
        port_probe_fn=lambda _p: True,
    )
    assert res["ok"] is True
    assert spawned[0][0][0] == chrome_exe
    assert "--remote-debugging-port=9222" in spawned[0][0]
    assert "--remote-allow-origins=*" not in spawned[0][0]
    assert "start_new_session" not in spawned[0][1]

    # Desktop 通道在 Windows 下清晰返回 ERR_DESKTOP_MACOS_ONLY
    desk = DesktopChannelAdapter(platform_override="win32")
    health = desk.health_probe()
    assert health.status == HealthLevel.UNAVAILABLE
    assert "ERR_DESKTOP_MACOS_ONLY" in health.reason
    with pytest.raises(ChannelUnavailableError) as ei:
        desk.dispatch(TaskSpec(task_id="t_win", prompt="edit file"))
    assert "ERR_DESKTOP_MACOS_ONLY" in ei.value.message


def test_windows_cmd_curl_clipboard_login_roundtrip(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """场景 D3：Windows Chrome Copy as cURL (cmd) 剪贴板导入 -> 落盘 0600 -> Router 自动认证成功。"""
    monkeypatch.setenv("SUBAGENT_HOME", str(tmp_path / "subagent_home"))
    monkeypatch.setenv("SUBAGENT_CLOUD_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("GEMINI_SUBAGENT_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setenv("AGX_HOME", str(tmp_path / "agx"))

    win_curl = (
        'curl ^"https://gemini.google.com/app^" ^\n'
        '  -H ^"cookie: __Secure-1PSID=win_psid_1; SAPISID=win_sapi_2^" ^\n'
        '  -H ^"user-agent: Mozilla/5.0^"'
    )
    parsed = parse_cookies_from_text(win_curl)
    assert parsed["__Secure-1PSID"] == "win_psid_1"
    assert parsed["SAPISID"] == "win_sapi_2"

    parser = build_parser()
    args = parser.parse_args(["login", "--clipboard", "--json"])
    rc = _run_login(args, clipboard_reader=lambda: win_curl)
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["source"] == "clipboard"
    assert (tmp_path / "cfg" / "cookie.txt").is_file()

    # 随后全新无参 SubagentRouter() 自动懒加载 CloudChannelAdapter 并直接识别已认证状态
    router = SubagentRouter(platform_override="win32")
    assert router.cloud_adapter is not None
    assert router.cloud_adapter.auth_status()["authenticated"] is True
    doc = SubagentDoctor(router, repo_root=str(tmp_path))
    report = doc.run(deep_check=False)
    assert any(c.component == "cloud_auth" and c.status == "OK" for c in report.checks)
    assert any(c.component == "desktop_channel" and "Cloud-only" in c.message for c in report.checks)
    # Windows Cloud-only 在 Cloud 认证正常时不应报 CRITICAL（应为 DEGRADED）
    assert report.overall_status == "DEGRADED"


# =========================================================================
# 3. Linux Cloud-Only 与生产适配器零参接线验收
# =========================================================================


def test_linux_firefox_only_vs_chromium_detection() -> None:
    """场景 E：Linux 无 Chrome 时给出 Chromium/Chrome 下载提示，装有 Chromium 时自动优先对接。"""
    linux_ff = detect_browser_environment(
        platform_name="linux",
        path_exists_fn=lambda p: p == "/usr/bin/firefox",
        which_fn=lambda _b: None,
        default_browser_override="firefox",
        probe_cdp=False,
    )
    assert linux_ff.needs_chrome_install is True
    assert any("chromium" in c for c in linux_ff.install_commands)

    linux_cr = detect_browser_environment(
        platform_name="linux",
        path_exists_fn=lambda p: p == "/usr/bin/chromium",
        which_fn=lambda _b: None,
        default_browser_override="chromium",
        probe_cdp=False,
    )
    assert linux_cr.needs_chrome_install is False
    assert linux_cr.recommended_chromium_order[0] == "chromium"


def test_default_router_lazy_loads_real_cloud_and_desktop_adapters(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验收修复：全新无参 SubagentRouter() 自动装配真实 CloudChannelAdapter 与 DesktopChannelAdapter。"""
    monkeypatch.setenv("SUBAGENT_HOME", str(tmp_path / "h"))
    monkeypatch.setenv("SUBAGENT_CLOUD_CACHE_DIR", str(tmp_path / "c"))
    monkeypatch.setenv("GEMINI_SUBAGENT_CONFIG_DIR", str(tmp_path / "cfg"))

    c_adapter = create_cloud_adapter()
    d_adapter = create_desktop_adapter()
    assert isinstance(c_adapter, CloudChannelAdapter)
    assert isinstance(d_adapter, DesktopChannelAdapter)

    router = SubagentRouter()
    assert router.cloud_adapter is not None
    assert router.desktop_adapter is not None

    # resolve_helper_binary 优先发现仓库 native/macos/gemini-ax-helper
    fake_repo = tmp_path / "repo"
    fake_pkg = fake_repo / "src" / "gemini_subagent" / "desktop"
    fake_pkg.mkdir(parents=True)
    native_bin = fake_repo / "native" / "macos" / "gemini-ax-helper"
    native_bin.parent.mkdir(parents=True)
    native_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    monkeypatch.delenv("GEMINI_APP_RUN_HELPER_BIN", raising=False)
    resolved = resolve_helper_binary(pkg_dir=fake_pkg)
    assert resolved == native_bin


def test_cli_login_detect_only_and_file_import(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """验收 CLI `login --detect-only` 与 `login --file` 端到端链路。"""
    monkeypatch.setenv("SUBAGENT_HOME", str(tmp_path / "h"))
    monkeypatch.setenv("SUBAGENT_CLOUD_CACHE_DIR", str(tmp_path / "c"))
    monkeypatch.setenv("GEMINI_SUBAGENT_CONFIG_DIR", str(tmp_path / "cfg"))

    assert cli_main(["login", "--detect-only", "--json"]) == 0
    detect_doc = json.loads(capsys.readouterr().out)
    assert "browser_environment" in detect_doc

    cookie_src = tmp_path / "exported_cookies.json"
    cookie_src.write_text(
        json.dumps({"__Secure-1PSID": "psid_1", "SAPISID": "sapi_2"}),
        encoding="utf-8",
    )
    assert cli_main(["login", "--file", str(cookie_src), "--json"]) == 0
    import_doc = json.loads(capsys.readouterr().out)
    assert import_doc["ok"] is True
    assert import_doc["cookie_keys"] == 2


# =========================================================================
# 4. 安全与零摩擦登录配置加固（原子 0600 / CDP 等待 / stdin / mcp-config / stdio 守卫）
# =========================================================================


def test_atomic_0600_cookie_save_fingerprint_and_windows_acl(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验收 1：原子 0600 落盘无临时文件残留、记录 cookie_fingerprint、指纹变化清除旧 SNlM0e 与 Windows ACL。"""
    monkeypatch.setenv("SUBAGENT_HOME", str(tmp_path / "h"))
    monkeypatch.setenv("SUBAGENT_CLOUD_CACHE_DIR", str(tmp_path / "c"))
    monkeypatch.setenv("GEMINI_SUBAGENT_CONFIG_DIR", str(tmp_path / "cfg"))
    agx_dir = tmp_path / "agx"
    agx_dir.mkdir(parents=True)
    monkeypatch.setenv("AGX_HOME", str(agx_dir))

    state_file = agx_dir / "session_state.json"
    state_file.write_text(
        json.dumps(
            {
                "snlm0e": "old_snlm",
                "SNlM0e": "old_snlm",
                "cookie_fingerprint": "000000000000",
            }
        ),
        encoding="utf-8",
    )

    open_modes: list[int] = []
    real_open = os.open

    def _spy_open(path: Any, flags: int, mode: int = 0o777, *args: Any, **kwargs: Any) -> int:
        if ".cookie.txt." in str(path):
            open_modes.append(mode)
        return real_open(path, flags, mode, *args, **kwargs)

    monkeypatch.setattr(os, "open", _spy_open)

    adapter = CloudChannelAdapter()
    bundle = adapter.save_cookie_bundle(
        {"__Secure-1PSID": "psid_a1", "SAPISID": "sapi_a1"},
        source="unit_test",
    )
    expected_fp = hashlib.sha256(b"psid_a1").hexdigest()[:12]
    assert bundle.diagnostics["cookie_fingerprint"] == expected_fp
    assert bundle.diagnostics["session_state_sync"] == "cleared_stale_snlm0e"
    assert open_modes == [0o600]

    cookie_file = tmp_path / "cfg" / "cookie.txt"
    assert cookie_file.is_file()
    assert not list((tmp_path / "cfg").glob(".cookie.txt.*.tmp"))
    if sys.platform != "win32":
        assert stat.S_IMODE(cookie_file.stat().st_mode) == 0o600

    updated_state = json.loads(state_file.read_text(encoding="utf-8"))
    assert updated_state["cookie_fingerprint"] == expected_fp
    assert updated_state["snlm0e"] == ""
    assert updated_state["SNlM0e"] == ""

    # 同一账号再次写入时指纹未变，不重复清空已刷新出的有效 snlm0e
    updated_state["snlm0e"] = "fresh_tok"
    state_file.write_text(json.dumps(updated_state), encoding="utf-8")
    same_bundle = adapter.save_cookie_bundle(
        {"__Secure-1PSID": "psid_a1", "SAPISID": "sapi_a1"},
        source="unit_test",
    )
    assert same_bundle.diagnostics["session_state_sync"] == "unchanged"
    assert json.loads(state_file.read_text(encoding="utf-8"))["snlm0e"] == "fresh_tok"

    # 切换账号后指纹变化，再次清除旧 snlm0e
    other_bundle = adapter.save_cookie_bundle(
        {"__Secure-1PSID": "psid_b2", "SAPISID": "sapi_b2"},
        source="unit_test",
    )
    expected_fp2 = hashlib.sha256(b"psid_b2").hexdigest()[:12]
    assert other_bundle.diagnostics["cookie_fingerprint"] == expected_fp2
    assert other_bundle.diagnostics["session_state_sync"] == "cleared_stale_snlm0e"
    assert json.loads(state_file.read_text(encoding="utf-8"))["snlm0e"] == ""

    # Windows ACL 加固：非 win32 返回 False；模拟 win32 调用 icacls (shell=False) 且失败不抛错
    if sys.platform != "win32":
        assert _harden_windows_file_acl(cookie_file) is False

    seen_calls: list[tuple[list[str], dict[str, Any]]] = []

    def _fake_run(cmd: list[str], **kwargs: Any) -> Any:
        seen_calls.append((cmd, kwargs))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("USERNAME", "alice")
    monkeypatch.setattr(subprocess, "run", _fake_run)
    assert _harden_windows_file_acl(cookie_file) is True
    assert seen_calls[0][0] == ["icacls", str(cookie_file), "/inheritance:r", "/grant:r", "alice:(R,W)"]
    assert seen_calls[0][1].get("shell") is False

    def _fail_run(*_args: Any, **_kwargs: Any) -> Any:
        raise FileNotFoundError("icacls missing")

    monkeypatch.setattr(subprocess, "run", _fail_run)
    assert _harden_windows_file_acl(cookie_file) is False


def test_cdp_port_fallback_and_wait_for_cdp_cookies(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """验收 2：CDP 端口占用自动回退，且 wait_for_cdp_cookies 前 2 次空、第 3 次返回有效 Cookie 自动捕获。"""
    picked_free = _pick_available_port(9222, probe_fn=lambda p: p == 9222)
    assert picked_free == 9222
    picked_fallback = _pick_available_port(9222, probe_fn=lambda p: p != 9222)
    assert picked_fallback != 9222 and picked_fallback > 0

    chrome_bin = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
    benv = detect_browser_environment(
        platform_name="darwin",
        path_exists_fn=lambda p: p == chrome_bin,
        which_fn=lambda _b: None,
        default_browser_override="chrome",
        probe_cdp=False,
    )
    spawned: list[list[str]] = []
    launch_res = launch_chrome_cdp(
        browser="auto",
        port=9222,
        profile_dir=tmp_path / "cdp-prof",
        browser_env=benv,
        spawn_fn=lambda cmd, **_kw: spawned.append(cmd),
        port_probe_fn=lambda p: p != 9222,
    )
    assert launch_res["ok"] is True
    assert launch_res["port_fallback_applied"] is True
    assert launch_res["port"] != 9222
    assert f"--remote-debugging-port={launch_res['port']}" in spawned[0]
    assert "--remote-allow-origins=*" not in spawned[0]

    # wait_for_cdp_cookies：第 1 次 None、第 2 次缺必需键、第 3 次返回有效 Cookie
    responses: list[dict[str, str] | None] = [
        None,
        {"SAPISID": "only_sapi"},
        {"__Secure-1PSID": "psid_cdp1", "SAPISID": "sapi_cdp1"},
    ]
    seen_ports: list[int] = []

    def _fake_fetch(port: int) -> dict[str, str] | None:
        seen_ports.append(port)
        idx = min(len(seen_ports) - 1, len(responses) - 1)
        return responses[idx]

    captured = wait_for_cdp_cookies(
        9333,
        timeout_s=2.0,
        poll_interval_s=0.0,
        fetch_fn=_fake_fetch,
    )
    assert captured == {"__Secure-1PSID": "psid_cdp1", "SAPISID": "sapi_cdp1"}
    assert seen_ports == [9333, 9333, 9333]

    # 超时返回 None
    assert (
        wait_for_cdp_cookies(
            9333,
            timeout_s=0.01,
            poll_interval_s=0.005,
            fetch_fn=lambda _p: None,
        )
        is None
    )

    # login --launch-chrome-cdp --wait 端到端自动等待落盘
    monkeypatch.setenv("SUBAGENT_HOME", str(tmp_path / "h"))
    monkeypatch.setenv("SUBAGENT_CLOUD_CACHE_DIR", str(tmp_path / "c"))
    monkeypatch.setenv("GEMINI_SUBAGENT_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setenv("AGX_HOME", str(tmp_path / "agx"))

    parser = build_parser()
    args = parser.parse_args(["login", "--launch-chrome-cdp", "--wait", "--wait-timeout", "5", "--json"])
    rc = _run_login(
        args,
        browser_env=benv,
        cdp_launcher=lambda **_kw: {
            "ok": True,
            "browser": "chrome",
            "display_name": "Google Chrome",
            "port": 9444,
            "cdp_url": "http://127.0.0.1:9444",
            "next_step": "done",
        },
        cdp_waiter=lambda p, timeout_s: {"__Secure-1PSID": "psid_w1", "SAPISID": "sapi_w1"} if p == 9444 else None,
    )
    assert rc == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["ok"] is True
    assert doc["waited"] is True
    assert doc["port"] == 9444
    assert doc["source"] == "cdp:9444"
    assert (tmp_path / "cfg" / "cookie.txt").is_file()


def test_cli_login_stdin_json_import(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """验收 3：无头 Linux 通过 `login --stdin --json` 从标准输入导入 Copy as cURL。"""
    monkeypatch.setenv("SUBAGENT_HOME", str(tmp_path / "h"))
    monkeypatch.setenv("SUBAGENT_CLOUD_CACHE_DIR", str(tmp_path / "c"))
    monkeypatch.setenv("GEMINI_SUBAGENT_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setenv("AGX_HOME", str(tmp_path / "agx"))

    curl_payload = (
        "curl 'https://gemini.google.com/app' "
        "-H 'cookie: __Secure-1PSID=psid_in1; SAPISID=sapi_in2'"
    )
    monkeypatch.setattr(sys, "stdin", io.StringIO(curl_payload))
    rc = cli_main(["login", "--stdin", "--json"])
    assert rc == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["ok"] is True
    assert doc["source"] == "stdin"
    assert doc["cookie_keys"] == 2
    assert doc["cookie_fingerprint"] == hashlib.sha256(b"psid_in1").hexdigest()[:12]
    assert (tmp_path / "cfg" / "cookie.txt").is_file()


def test_cli_mcp_config_cursor_outputs_valid_json_with_real_executable(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """验收 4：`mcp-config --client cursor` 输出纯净合法 JSON，含真实可执行路径与单账号拓扑变量。"""
    rc = cli_main(["mcp-config", "--client", "cursor"])
    assert rc == 0
    raw = capsys.readouterr().out
    doc = json.loads(raw)
    assert "mcpServers" in doc
    assert "gemini-subagent" in doc["mcpServers"]
    entry = doc["mcpServers"]["gemini-subagent"]
    assert os.path.isabs(entry["command"])
    assert Path(entry["command"]).is_file()
    assert entry["args"][-5:] == ["mcp-serve", "--transport", "stdio", "--compat-only", "all"]
    assert entry["env"] == {
        "SUBAGENT_ACCOUNT_TOPOLOGY": "single_account",
        "PYTHONUNBUFFERED": "1",
    }

    # 无独立命令行脚本时准确回落至 sys.executable -m gemini_subagent.router.cli
    fallback_cfg = build_mcp_config("claude-code", which_fn=lambda _name: None, executable=sys.executable)
    fb_entry = fallback_cfg["mcpServers"]["gemini-subagent"]
    assert Path(fb_entry["command"]).is_file()
    if fb_entry["command"] == os.path.abspath(sys.executable):
        assert fb_entry["args"] == [
            "-m",
            "gemini_subagent.router.cli",
            "mcp-serve",
            "--transport",
            "stdio",
            "--compat-only",
            "all",
        ]


def test_mcp_serve_stdio_isolates_print_noise_to_stderr(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验收 5：`UnifiedMCPServer.serve_stdio` 期间内部 print('noise') 落入 stderr，绝不污染 JSON-RPC 输出流。"""

    class _NoisyCloudStub:
        def auth_status(self) -> dict[str, Any]:
            print("noise")
            return {"authenticated": True, "ttl_sec": 60}

        def health_probe(self, *, deep: bool = False) -> ChannelHealth:
            del deep
            return ChannelHealth(channel="cloud", status=HealthLevel.HEALTHY)

    router = SubagentRouter(cloud_adapter=_NoisyCloudStub(), desktop_adapter=None, lazy_load=False)
    server = UnifiedMCPServer(router)

    requests = "\n".join(
        [
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "agx_auth_status", "arguments": {}},
                }
            ),
        ]
    ) + "\n"

    proto_in = io.StringIO(requests)
    proto_out = io.StringIO()
    captured_err = io.StringIO()
    monkeypatch.setattr(sys, "stderr", captured_err)

    server.serve_stdio(stdin=proto_in, stdout=proto_out)

    raw_out = proto_out.getvalue()
    assert "noise" not in raw_out
    assert "noise" in captured_err.getvalue()

    lines = [ln for ln in raw_out.splitlines() if ln.strip()]
    assert len(lines) == 2
    resp_init = json.loads(lines[0])
    resp_call = json.loads(lines[1])
    assert resp_init["id"] == 1
    assert resp_init["result"]["serverInfo"]["name"] == "gemini-subagent"
    assert resp_call["id"] == 2
    tool_payload = json.loads(resp_call["result"]["content"][0]["text"])
    assert tool_payload["ok"] is True
    assert tool_payload["authenticated"] is True


# =========================================================================
# 5. 多账号绑定、跨平台 bind-folder、自适应挂载计划与 doctor 诊断
# =========================================================================


def test_cli_bind_folder_cross_platform_and_path_gates(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """验收 bind-folder：非 macOS 返回 ERR_DESKTOP_MACOS_ONLY，macOS 拦截高危目录与受控网络卷，放行外接 SSD。"""
    # 1. 非 macOS 宿主（Windows / Linux）返回 ERR_DESKTOP_MACOS_ONLY
    win_router = SubagentRouter(platform_override="win32", lazy_load=False)
    rc_win = cli_main(["bind-folder", "--dir", str(tmp_path), "--json"], router=win_router)
    assert rc_win == 1
    doc_win = json.loads(capsys.readouterr().out)
    assert doc_win["ok"] is False
    assert doc_win["error_code"] == "ERR_DESKTOP_MACOS_ONLY"

    desk_win = DesktopChannelAdapter(platform_override="win32")
    rm_win = desk_win.resolve_mount_info(tmp_path)
    assert rm_win["ok"] is False
    assert rm_win["error_code"] == "ERR_DESKTOP_MACOS_ONLY"

    # 2. macOS 拦截高危系统根目录 (/Applications)
    mac_router = SubagentRouter(platform_override="darwin", lazy_load=False)
    rc_app = cli_main(["bind-folder", "--dir", "/Applications", "--json"], router=mac_router)
    assert rc_app == 1
    doc_app = json.loads(capsys.readouterr().out)
    assert doc_app["ok"] is False
    assert doc_app["error_code"] == "ERR_FORBIDDEN_MOUNT_PATH"

    # 3. macOS 显式开启 GEMINI_SUBAGENT_BLOCK_NETWORK_MOUNTS=1 时拦截网络卷
    monkeypatch.setenv("GEMINI_SUBAGENT_BLOCK_NETWORK_MOUNTS", "1")
    rc_net = cli_main(["bind-folder", "--dir", "/mnt/nas/shared-repo", "--json"], router=mac_router)
    assert rc_net == 1
    doc_net = json.loads(capsys.readouterr().out)
    assert doc_net["ok"] is False
    assert doc_net["error_code"] == "ERR_FORBIDDEN_MOUNT_PATH"
    monkeypatch.delenv("GEMINI_SUBAGENT_BLOCK_NETWORK_MOUNTS", raising=False)

    # 4. macOS 外接 SSD 路径默认放行并支持 --exact 与自动推荐父级工作区
    from gemini_subagent.desktop import runner as desktop_runner

    seen_calls: list[tuple[Path, float, bool]] = []

    def _fake_guided(target: Path, *, wait_sec: float = 120.0, auto_root: bool = True, **_kw: Any) -> dict[str, Any]:
        seen_calls.append((target, wait_sec, auto_root))
        return {
            "ok": True,
            "code": 0,
            "bound": True,
            "folder_mode": "exact" if not auto_root else "parent",
            "mount_dir": str(target),
            "target_dir": str(target),
            "active_user_alias": "user1",
            "polls": 1,
        }

    monkeypatch.setattr(desktop_runner, "guided_connect_folder", _fake_guided)
    rc_ssd = cli_main(
        ["bind-folder", "--dir", "/Volumes/MySSD/my-project", "--wait-sec", "15", "--exact", "--json"],
        router=mac_router,
    )
    assert rc_ssd == 0
    doc_ssd = json.loads(capsys.readouterr().out)
    assert doc_ssd["ok"] is True
    assert doc_ssd["bound"] is True
    assert seen_calls == [(Path("/Volumes/MySSD/my-project"), 15.0, False)]


def test_desktop_adapter_build_mount_plan_and_doctor_deep_multi_account(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验收 DesktopChannelAdapter.build_mount_plan 与 doctor --deep 多账号诊断。"""
    workspace = tmp_path / "Projects"
    project = workspace / "new-app"
    project.mkdir(parents=True)

    desk = DesktopChannelAdapter(platform_override="darwin")
    monkeypatch.setattr(
        desk,
        "resolve_mount_info",
        lambda _dir: {
            "ok": True,
            "folder_mode": "unconnected",
            "mount_dir": "",
            "active_user_alias": "user1",
            "other_accounts_with_dir": ["user2"],
            "network_mounted_folders": ["/mnt/nas/archive"],
        },
    )
    plan = desk.build_mount_plan(project)
    assert plan["ok"] is False
    ap = plan["adaptive_plan"]
    assert ap["status"] == "switch_account_or_bind"
    assert ap["scope"] == "workspace_parent"
    assert ap["suggested_root"] == str(workspace.resolve())
    assert ap["other_accounts_with_dir"] == ["user2"]
    assert ap["network_mounted_folders"] == ["/mnt/nas/archive"]
    assert "gemini-subagent bind-folder --dir" in ap["recommended_command"]

    # doctor --deep 在 macOS 下整合 resolve_mount_info 并回报多账号与网络卷字段
    class _CloudStub:
        def auth_status(self) -> dict[str, Any]:
            return {"authenticated": True, "ttl_sec": 3600}

        def health_probe(self, *, deep: bool = False) -> ChannelHealth:
            del deep
            return ChannelHealth(channel="cloud", status=HealthLevel.HEALTHY)

    monkeypatch.setattr(
        desk,
        "health_probe",
        lambda *, deep=False: ChannelHealth(channel="desktop", status=HealthLevel.HEALTHY),
    )
    router = SubagentRouter(
        cloud_adapter=_CloudStub(),
        desktop_adapter=desk,
        platform_override="darwin",
        lazy_load=False,
    )
    doc = SubagentDoctor(router, repo_root=str(project))
    report = doc.run(deep_check=True)
    mount_checks = [c for c in report.checks if c.component == "desktop_mount"]
    assert len(mount_checks) == 1
    mc = mount_checks[0]
    assert mc.status == "DEGRADED"
    assert mc.metrics["active_user_alias"] == "user1"
    assert mc.metrics["other_accounts_with_dir"] == ["user2"]
    assert mc.metrics["network_mounted_folders"] == ["/mnt/nas/archive"]
    assert "user2" in mc.message
    assert mc.remediation and "bind-folder" in mc.remediation


def test_login_explicit_authuser_updates_upstream_rpc_prefix_and_clears_snlm0e(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """验收显式 --authuser 2：更新上游 session_state.json 的 authuser/rpc_prefix 并清除旧 SNlM0e。"""
    agx_dir = tmp_path / "agx"
    agx_dir.mkdir(parents=True)
    state_file = agx_dir / "session_state.json"
    state_file.write_text(
        json.dumps({"authuser": "0", "rpc_prefix": "/_/BardChatUi", "SNlM0e": "old_xsrf_1"}),
        encoding="utf-8",
    )
    monkeypatch.setenv("AGX_HOME", str(agx_dir))
    monkeypatch.setenv("SUBAGENT_HOME", str(tmp_path / "sub_home"))
    monkeypatch.setenv("SUBAGENT_CLOUD_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("GEMINI_SUBAGENT_CONFIG_DIR", str(tmp_path / "cfg"))

    parser = build_parser()
    args = parser.parse_args(["login", "--stdin", "--authuser", "2", "--json"])
    rc = _run_login(args, stdin_reader=lambda: '{"__Secure-1PSID": "au2_val", "SAPISID": "sapi_2"}')
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True
    assert out["authuser"] == "2"

    updated = json.loads(state_file.read_text(encoding="utf-8"))
    assert updated["authuser"] == "2"
    assert updated["rpc_prefix"] == "/u/2/_/BardChatUi"
    assert updated["SNlM0e"] == ""


def test_login_authuser_fresh_install_initializes_state_and_wipes_stale_fields(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """B1 回归门禁：全新环境无 session_state.json 时 --authuser 自动落盘，切号时清空所有旧账号令牌/身份字段，非法值被 CLI 拒绝。"""
    agx_dir = tmp_path / "fresh_agx"
    monkeypatch.setenv("AGX_HOME", str(agx_dir))
    monkeypatch.setenv("SUBAGENT_HOME", str(tmp_path / "sub_home"))
    monkeypatch.setenv("SUBAGENT_CLOUD_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("GEMINI_SUBAGENT_CONFIG_DIR", str(tmp_path / "cfg"))

    parser = build_parser()
    # 非法 --authuser 必须被 argparse 直接拒绝
    with pytest.raises(SystemExit) as bad_au:
        parser.parse_args(["login", "--stdin", "--authuser", "abc"])
    assert bad_au.value.code == 2

    # 全新环境无 session_state.json，指定 --authuser 2 必须自动初始化
    args = parser.parse_args(["login", "--stdin", "--authuser", "2", "--json"])
    rc = _run_login(args, stdin_reader=lambda: '{"__Secure-1PSID": "au2_f1", "SAPISID": "sapi_f1"}')
    assert rc == 0
    _ = capsys.readouterr()
    state_file = agx_dir / "session_state.json"
    assert state_file.is_file()
    st1 = json.loads(state_file.read_text(encoding="utf-8"))
    assert st1["authuser"] == "2"
    assert st1["rpc_prefix"] == "/u/2/_/BardChatUi"

    # 写入旧账号敏感缓存字段后切换到 --authuser 3，必须全部清零防串号
    st1.update(
        {
            "SNlM0e": "old_sn",
            "graphql_xsrf": "old_gql",
            "f_sid": "old_fsid",
            "server_token": "old_srv",
            "email": "old@example.com",
            "account_masked": "old....test",
            "gaia_id": "12345",
            "available_models": [{"id": "old"}],
        }
    )
    state_file.write_text(json.dumps(st1), encoding="utf-8")
    args2 = parser.parse_args(["login", "--stdin", "--authuser", "3", "--json"])
    rc2 = _run_login(args2, stdin_reader=lambda: '{"__Secure-1PSID": "au3_f2", "SAPISID": "sapi_f2"}')
    assert rc2 == 0
    _ = capsys.readouterr()
    st2 = json.loads(state_file.read_text(encoding="utf-8"))
    assert st2["authuser"] == "3"
    assert st2["rpc_prefix"] == "/u/3/_/BardChatUi"
    for k in ("SNlM0e", "graphql_xsrf", "f_sid", "server_token", "email", "account_masked", "gaia_id"):
        assert st2[k] == ""
    assert st2["available_models"] == []


def test_router_non_macos_desktop_raises_err_desktop_macos_only() -> None:
    """M3 回归门禁：在 Windows/Linux 上强派 Desktop 通道必须返回 ERR_DESKTOP_MACOS_ONLY。"""
    from gemini_subagent.router.models import ChannelType, FileLease, LeaseMode, TaskSpec

    class _CloudHealthy:
        def health_probe(self, *, deep: bool = False) -> ChannelHealth:
            return ChannelHealth(channel="cloud", status=HealthLevel.HEALTHY)

    router = SubagentRouter(
        cloud_adapter=_CloudHealthy(),
        desktop_adapter=None,
        platform_override="win32",
        lazy_load=False,
    )
    task = TaskSpec(
        task_id="win_desk",
        prompt="修改本地代码",
        channel=ChannelType.DESKTOP,
        leases=[FileLease("src/app.py", LeaseMode.WRITE_EXCLUSIVE)],
    )
    with pytest.raises(ChannelUnavailableError) as ei:
        router.dispatch(task)
    assert ei.value.error_code == "ERR_DESKTOP_MACOS_ONLY"
