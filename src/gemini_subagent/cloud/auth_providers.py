"""插件式多源认证自愈引擎：Keychain WAL + Ego Lite CDP + 通用 CDP + 文件/环境变量。

核心能力：
- 插件化 `AuthProvider` 链（按 `SUBAGENT_CLOUD_AUTH_CHAIN` 顺序尝试）
- 跨进程 `fcntl.flock` 防踩踏合并 + `10s` 共享磁盘缓存（`0o600` 权限）
- `1061` 全链路单次无感重试执行器（`execute_with_auth_retry`）与装饰器（`with_auth_retry`）
"""

from __future__ import annotations

import base64
import functools
import json
import os
import socket
import struct
import threading
import time
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Protocol, TypeVar
from urllib.parse import urlparse

from .browser_detect import (
    detect_browser_environment,
    format_browser_guidance,
    parse_cookies_from_text,
)
from .file_lock import lock_fd, unlock_fd
from .worker_pool import write_json_atomic

T = TypeVar("T")

REQUIRED_COOKIE_KEYS: tuple[str, ...] = ("__Secure-1PSID",)
GOOGLE_AUTH_DOMAINS: tuple[str, ...] = (".google.com", "google.com", "gemini.google.com")


class AuthExpiredError(RuntimeError):
    """经过全链路单次刷新重试后仍认证失败或所有 Provider 耗尽时抛出。"""


@dataclass(slots=True)
class AuthBundle:
    cookies: dict[str, str]
    source: str
    fetched_at: float
    user_agent: str | None = None
    diagnostics: dict[str, str] = field(default_factory=dict)

    @property
    def cookie_header(self) -> str:
        return "; ".join(f"{k}={v}" for k, v in self.cookies.items())

    def to_dict(self) -> dict[str, Any]:
        return {
            "cookies": self.cookies,
            "source": self.source,
            "fetched_at": self.fetched_at,
            "user_agent": self.user_agent,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AuthBundle:
        return cls(
            cookies=dict(data.get("cookies") or {}),
            source=str(data.get("source") or "cache"),
            fetched_at=float(data.get("fetched_at") or 0.0),
            user_agent=data.get("user_agent"),
        )


class AuthProvider(Protocol):
    name: str

    def fetch(self) -> AuthBundle | None: ...


def _parse_cookie_header_string(raw: str) -> dict[str, str]:
    cookies: dict[str, str] = {}
    for part in raw.split(";"):
        chunk = part.strip()
        if not chunk or "=" not in chunk:
            continue
        k, v = chunk.split("=", 1)
        k = k.strip()
        v = v.strip()
        if k and v:
            cookies[k] = v
    return cookies


def _parse_cookie_file(path: Path) -> dict[str, str]:
    text = path.read_text(encoding="utf-8", errors="replace").strip()
    if not text:
        return {}
    return parse_cookies_from_text(text)


def _cdp_ws_exchange_on_socket(
    sock: socket.socket,
    *,
    host: str,
    port: int,
    path: str,
    method: str,
    params: dict[str, Any] | None = None,
    timeout: float = 3.0,
) -> dict[str, Any]:
    """在已连接的 socket 上执行 RFC 6455 握手与单次 CDP JSON-RPC 调用（支持 TCP 与 socketpair）。"""
    sock.settimeout(timeout)
    key = base64.b64encode(os.urandom(16)).decode("ascii")
    handshake = (
        f"GET {path} HTTP/1.1\r\n"
        f"Host: {host}:{port}\r\n"
        f"Upgrade: websocket\r\n"
        f"Connection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {key}\r\n"
        f"Sec-WebSocket-Version: 13\r\n\r\n"
    ).encode("ascii")
    sock.sendall(handshake)

    resp_buf = b""
    while b"\r\n\r\n" not in resp_buf:
        chunk = sock.recv(4096)
        if not chunk:
            raise ConnectionError("CDP websocket handshake closed")
        resp_buf += chunk
    if b"101 " not in resp_buf.split(b"\r\n", 1)[0]:
        raise ConnectionError("CDP websocket upgrade rejected")

    # 客户端发送帧必须掩码（RFC 6455 Section 5.1）
    payload = json.dumps({"id": 1, "method": method, "params": params or {}}).encode("utf-8")
    mask = os.urandom(4)
    header = bytearray([0x81])
    n = len(payload)
    if n < 126:
        header.append(0x80 | n)
    elif n < 65536:
        header.append(0x80 | 126)
        header.extend(struct.pack("!H", n))
    else:
        header.append(0x80 | 127)
        header.extend(struct.pack("!Q", n))
    header.extend(mask)
    masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
    sock.sendall(bytes(header) + masked)

    buf = bytearray(resp_buf.split(b"\r\n\r\n", 1)[1])

    def _recv_exact(size: int) -> bytes:
        while len(buf) < size:
            more = sock.recv(65536)
            if not more:
                raise ConnectionError("CDP websocket truncated")
            buf.extend(more)
        out = bytes(buf[:size])
        del buf[:size]
        return out

    fragments = bytearray()
    while True:
        b1, b2 = _recv_exact(2)
        fin = bool(b1 & 0x80)
        opcode = b1 & 0x0F
        masked_srv = bool(b2 & 0x80)
        length = b2 & 0x7F
        if length == 126:
            length = struct.unpack("!H", _recv_exact(2))[0]
        elif length == 127:
            length = struct.unpack("!Q", _recv_exact(8))[0]
        srv_mask = _recv_exact(4) if masked_srv else b""
        data = _recv_exact(length)
        if masked_srv:
            data = bytes(b ^ srv_mask[i % 4] for i, b in enumerate(data))
        if opcode in (0x1, 0x0):
            fragments.extend(data)
            if fin:
                return json.loads(fragments.decode("utf-8"))
        elif opcode == 0x8:
            raise ConnectionError("CDP websocket closed by peer")


def _cdp_ws_rpc(
    ws_url: str,
    method: str,
    params: dict[str, Any] | None = None,
    timeout: float = 3.0,
) -> dict[str, Any]:
    """零外部依赖的最小 RFC 6455 客户端，用于本机 loopback CDP Cookie 提取。"""
    parsed = urlparse(ws_url)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or 80
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"
    with socket.create_connection((host, port), timeout=timeout) as sock:
        return _cdp_ws_exchange_on_socket(
            sock,
            host=host,
            port=port,
            path=path,
            method=method,
            params=params,
            timeout=timeout,
        )


def _filter_cdp_cookies(raw_cookies: list[dict[str, Any]], domains: tuple[str, ...]) -> dict[str, str]:
    filtered: dict[str, str] = {}
    for item in raw_cookies:
        if not isinstance(item, dict):
            continue
        dom = str(item.get("domain") or "").lower()
        name = str(item.get("name") or "").strip()
        value = str(item.get("value") or "").strip()
        if not name or not value:
            continue
        if any(dom == d.lstrip(".") or dom.endswith("." + d.lstrip(".")) or dom == d for d in domains):
            filtered[name] = value
    return filtered


class ChromiumKeychainProvider:
    """封装上游 Chrome/Brave/Arc/Edge Keychain + SQLite WAL 只读快照提取器。

    默认自动探测系统默认浏览器（若属 Chromium 家族）并优先尝试 Google Chrome，
    随后回落至 Canary、Brave、Arc、Edge、Chromium。
    """

    def __init__(
        self,
        name: str = "chromium_keychain",
        *,
        browsers: tuple[str, ...] | None = None,
        profile: str | None = None,
    ) -> None:
        self.name = name
        self._explicit_browsers = browsers
        self._profile = profile

    def _resolve_browser_order(self) -> tuple[str, ...]:
        if self._explicit_browsers is not None:
            return self._explicit_browsers
        try:
            benv = detect_browser_environment(probe_cdp=False)
            if benv.recommended_chromium_order:
                return tuple(benv.recommended_chromium_order)
        except Exception:  # noqa: BLE001
            pass
        return ("chrome", "canary", "brave", "arc", "edge", "chromium")

    def fetch(self) -> AuthBundle | None:
        try:
            from .upstream import chrome_cookie as cc
        except Exception:  # noqa: BLE001
            return None
        if not cc.is_supported_platform():
            return None
        for browser in self._resolve_browser_order():
            try:
                sessions = cc.scan_chrome_google_sessions(browser=browser, profile=self._profile)
            except Exception:  # noqa: BLE001
                continue
            if sessions:
                best = sessions[0]
                cookies = dict(best.get("cookies") or {})
                if cookies:
                    return AuthBundle(
                        cookies=cookies,
                        source=f"{self.name}:{best.get('browser', browser)}/{best.get('profile_id', 'Default')}",
                        fetched_at=time.time(),
                    )
        return None


class GenericCDPProvider:
    """通用 Chromium 本地 CDP Cookie 提取器。"""

    def __init__(
        self,
        name: str = "generic_cdp",
        *,
        cdp_url: str | None = None,
        ports: tuple[int, ...] = (9222, 9223),
        domains: tuple[str, ...] = GOOGLE_AUTH_DOMAINS,
        timeout: float = 1.5,
        discover_fn: Callable[[], str | None] | None = None,
        rpc_fn: Callable[[str, str, dict[str, Any] | None, float], dict[str, Any]] | None = None,
    ) -> None:
        self.name = name
        self._cdp_url = cdp_url if cdp_url is not None else os.environ.get("SUBAGENT_CDP_URL")
        if ports == (9222, 9223) and os.environ.get("SUBAGENT_CDP_PORTS"):
            parsed_ports = tuple(
                int(p.strip()) for p in os.environ["SUBAGENT_CDP_PORTS"].split(",") if p.strip().isdigit()
            )
            self._ports = parsed_ports or ports
        else:
            self._ports = ports
        self._domains = domains
        self._timeout = float(timeout)
        self._discover_fn = discover_fn
        self._rpc_fn = rpc_fn or _cdp_ws_rpc

    def _discover_ws_url(self) -> str | None:
        if self._discover_fn is not None:
            return self._discover_fn()
        candidates: list[str] = []
        if self._cdp_url:
            candidates.append(self._cdp_url.rstrip("/"))
        else:
            candidates.extend(f"http://127.0.0.1:{p}" for p in self._ports)
        for base in candidates:
            if base.startswith("ws://") or base.startswith("wss://"):
                return base
            try:
                with urllib.request.urlopen(f"{base}/json/version", timeout=self._timeout) as resp:
                    meta = json.loads(resp.read().decode("utf-8"))
                    ws = meta.get("webSocketDebuggerUrl")
                    if ws:
                        return str(ws)
            except Exception:  # noqa: BLE001
                continue
        return None

    def fetch(self) -> AuthBundle | None:
        ws_url = self._discover_ws_url()
        if not ws_url:
            return None
        for method in ("Network.getAllCookies", "Storage.getCookies"):
            try:
                msg = self._rpc_fn(ws_url, method, {}, self._timeout)
                raw_cookies = msg.get("result", {}).get("cookies", [])
                filtered = _filter_cdp_cookies(raw_cookies, self._domains)
                if filtered:
                    return AuthBundle(cookies=filtered, source=self.name, fetched_at=time.time())
            except Exception:  # noqa: BLE001
                continue
        return None


class EgoLiteCDPProvider(GenericCDPProvider):
    """Ego Lite 内置浏览器 CDP Cookie 提取器。"""

    def __init__(
        self,
        name: str = "ego_lite_cdp",
        *,
        cdp_url: str | None = None,
        ports: tuple[int, ...] | None = None,
        domains: tuple[str, ...] = GOOGLE_AUTH_DOMAINS,
        timeout: float = 0.8,
        discover_fn: Callable[[], str | None] | None = None,
        rpc_fn: Callable[[str, str, dict[str, Any] | None, float], dict[str, Any]] | None = None,
    ) -> None:
        resolved_url = cdp_url if cdp_url is not None else os.environ.get("SUBAGENT_EGO_CDP_URL")
        if ports is None:
            raw_ports = os.environ.get("SUBAGENT_EGO_CDP_PORTS", "9222,9229")
            ports = tuple(int(p.strip()) for p in raw_ports.split(",") if p.strip().isdigit()) or (9222, 9229)
        super().__init__(
            name=name,
            cdp_url=resolved_url,
            ports=ports,
            domains=domains,
            timeout=timeout,
            discover_fn=discover_fn,
            rpc_fn=rpc_fn,
        )


class EnvFileAuthProvider:
    """环境变量与文件 Cookie 导入提供者（支持 Copy as cURL、原始 Header、JSON 与 Netscape cookies.txt）。"""

    def __init__(
        self,
        name: str = "env_file",
        *,
        env_var: str = "SUBAGENT_GOOGLE_COOKIES",
        file_env_var: str = "SUBAGENT_COOKIE_FILE",
        cookie_file: Path | None = None,
        fallback_default_files: bool = True,
    ) -> None:
        self.name = name
        self._env_var = env_var
        self._file_env_var = file_env_var
        self._cookie_file = cookie_file
        self._fallback_default_files = fallback_default_files

    def fetch(self) -> AuthBundle | None:
        raw_env = os.environ.get(self._env_var, "").strip()
        if raw_env:
            cookies = parse_cookies_from_text(raw_env)
            if cookies:
                return AuthBundle(cookies=cookies, source=f"{self.name}:env", fetched_at=time.time())

        candidates: list[Path] = []
        if self._cookie_file is not None:
            candidates.append(self._cookie_file)
        else:
            raw_path = os.environ.get(self._file_env_var, "").strip()
            if raw_path:
                candidates.append(Path(raw_path).expanduser())
            if self._fallback_default_files:
                cfg_dir = Path(
                    os.environ.get("GEMINI_SUBAGENT_CONFIG_DIR", str(Path.home() / ".config" / "gemini-subagent"))
                ).expanduser()
                candidates.append(cfg_dir / "cookie.txt")
                agx_home = os.environ.get("AGX_HOME", "").strip()
                if agx_home:
                    candidates.append(Path(agx_home).expanduser() / "cookie.txt")
                else:
                    candidates.append(Path.home() / ".config" / "agx" / "cookie.txt")

        for file_path in candidates:
            if file_path.is_file():
                cookies = _parse_cookie_file(file_path)
                if cookies:
                    return AuthBundle(
                        cookies=cookies,
                        source=f"{self.name}:{file_path.name}",
                        fetched_at=time.time(),
                    )
        return None


def build_default_providers(
    chain: tuple[str, ...] = ("chromium_keychain", "ego_lite_cdp", "generic_cdp", "env_file"),
) -> list[AuthProvider]:
    registry: dict[str, Callable[[], AuthProvider]] = {
        "chromium_keychain": ChromiumKeychainProvider,
        "ego_lite_cdp": EgoLiteCDPProvider,
        "generic_cdp": GenericCDPProvider,
        "env_file": EnvFileAuthProvider,
    }
    providers: list[AuthProvider] = []
    for name in chain:
        factory = registry.get(name.strip().lower())
        if factory is not None:
            providers.append(factory())
    return providers


class AuthManager:
    """多源认证调度器：跨进程 fcntl.flock 防踩踏 + 10s 共享缓存 + 1061 全链路单次重试。"""

    def __init__(
        self,
        *,
        cache_dir: Path,
        providers: list[AuthProvider] | None = None,
        cache_ttl_sec: float = 10.0,
        required_keys: tuple[str, ...] = REQUIRED_COOKIE_KEYS,
    ) -> None:
        self._cache_dir = Path(cache_dir)
        self._cache_dir.mkdir(parents=True, exist_ok=True)
        self._cache_file = self._cache_dir / "auth_bundle.json"
        self._lock_file = self._cache_dir / "auth_refresh.lock"
        self._providers = list(providers) if providers is not None else build_default_providers()
        self._ttl = float(cache_ttl_sec)
        self._required_keys = tuple(required_keys)
        self._thread_lock = threading.RLock()
        self._mem_bundle: AuthBundle | None = None
        self.metrics: dict[str, int] = {
            "refresh_calls": 0,
            "coalesced_hits": 0,
            "provider_fetches": 0,
            "errors": 0,
        }

    def _is_valid(self, bundle: AuthBundle | None) -> bool:
        if bundle is None or not bundle.cookies:
            return False
        return all(bool(bundle.cookies.get(k)) for k in self._required_keys)

    def _read_disk_cache(self) -> AuthBundle | None:
        if not self._cache_file.exists():
            return None
        try:
            data = json.loads(self._cache_file.read_text(encoding="utf-8"))
            bundle = AuthBundle.from_dict(data)
            return bundle if self._is_valid(bundle) else None
        except Exception:  # noqa: BLE001
            return None

    def _write_disk_cache(self, bundle: AuthBundle) -> None:
        write_json_atomic(self._cache_file, bundle.to_dict(), fsync=True, mode=0o600)

    def get_bundle(self) -> AuthBundle:
        with self._thread_lock:
            if self._is_valid(self._mem_bundle):
                assert self._mem_bundle is not None
                return self._mem_bundle
            disk = self._read_disk_cache()
            if self._is_valid(disk):
                assert disk is not None
                self._mem_bundle = disk
                return disk
        return self.refresh(min_after=0.0)

    def refresh(self, *, min_after: float = 0.0) -> AuthBundle:
        """跨进程防踩踏刷新：拿锁后二次检查 10s 共享缓存，合并并发 1061 刷新风暴。"""
        with self._thread_lock:
            self.metrics["refresh_calls"] += 1
            if (
                self._mem_bundle is not None
                and self._mem_bundle.fetched_at > min_after
                and (time.time() - self._mem_bundle.fetched_at) < self._ttl
                and self._is_valid(self._mem_bundle)
            ):
                self.metrics["coalesced_hits"] += 1
                return self._mem_bundle

            lock_fd_num = os.open(str(self._lock_file), os.O_CREAT | os.O_RDWR, 0o600)
            try:
                lock_fd(lock_fd_num, non_blocking=False)

                # 拿到跨进程锁后二次校验磁盘共享缓存
                disk = self._read_disk_cache()
                now = time.time()
                if (
                    disk is not None
                    and disk.fetched_at > min_after
                    and (now - disk.fetched_at) < self._ttl
                ):
                    self._mem_bundle = disk
                    self.metrics["coalesced_hits"] += 1
                    return disk

                diag: dict[str, str] = {}
                for provider in self._providers:
                    try:
                        self.metrics["provider_fetches"] += 1
                        fresh = provider.fetch()
                    except Exception as exc:  # noqa: BLE001
                        diag[provider.name] = f"error:{type(exc).__name__}:{exc}"
                        continue
                    if self._is_valid(fresh):
                        assert fresh is not None
                        fresh.fetched_at = max(time.time(), min_after + 1e-3)
                        fresh.diagnostics = diag
                        self._write_disk_cache(fresh)
                        self._mem_bundle = fresh
                        return fresh
                    diag[provider.name] = "empty_or_missing_required_keys"

                self.metrics["errors"] += 1
                hint = ""
                try:
                    hint = "\n" + format_browser_guidance(detect_browser_environment(probe_cdp=False))
                except Exception:  # noqa: BLE001
                    pass
                raise AuthExpiredError(f"All auth providers exhausted: {diag}{hint}")
            finally:
                try:
                    unlock_fd(lock_fd_num)
                finally:
                    os.close(lock_fd_num)

    def status(self) -> dict[str, Any]:
        with self._thread_lock:
            bundle = self._mem_bundle or self._read_disk_cache()
            metrics_snap = dict(self.metrics)
        valid = self._is_valid(bundle)
        return {
            "authenticated": valid,
            "source": bundle.source if bundle else "",
            "fetched_at": bundle.fetched_at if bundle else 0.0,
            "cookie_keys": len(bundle.cookies) if bundle else 0,
            "providers": [p.name for p in self._providers],
            "metrics": metrics_snap,
        }


def is_1061_error(err: BaseException | dict[str, Any] | str) -> bool:
    """统一判定 1061 认证失效指纹，覆盖 RPC 异常、JSON 载荷与 HTTP 401/403 登录跳转。"""
    if isinstance(err, dict):
        if err.get("code") == 1061 or err.get("error_code") == 1061 or err.get("auth_expired") is True:
            return True
        status = err.get("status_code") or err.get("http_status")
        if status in (401, 403, "401", "403"):
            return True
        text = json.dumps(err, ensure_ascii=False)
    else:
        text = str(err)
    return (
        "code=1061" in text
        or '"code":1061' in text
        or '"code": 1061' in text
        or "ERROR_CODE_1061" in text
    )


def execute_with_auth_retry(
    auth_manager: AuthManager,
    op_name: str,
    call: Callable[[AuthBundle], T],
    *,
    on_before_retry: Callable[[AuthBundle], None] | None = None,
    result_is_1061: Callable[[T], bool] | None = None,
) -> T:
    """全链路单次透明重试状态机（覆盖 send_prompt、conversations_list、conversation_read 等全部入口）。"""
    bundle = auth_manager.get_bundle()
    stale_ts = bundle.fetched_at

    # ATTEMPT_1
    try:
        res = call(bundle)
        if result_is_1061 is None or not result_is_1061(res):
            return res
    except Exception as exc:
        if not is_1061_error(exc):
            raise

    # REFRESHING（单次跨进程防踩踏刷新）
    fresh_bundle = auth_manager.refresh(min_after=stale_ts)
    if on_before_retry is not None:
        on_before_retry(fresh_bundle)

    # ATTEMPT_2（唯一一次透明重试）
    try:
        res2 = call(fresh_bundle)
        if result_is_1061 is not None and result_is_1061(res2):
            raise AuthExpiredError(f"{op_name} still returned code=1061 after single refresh")
        return res2
    except AuthExpiredError:
        raise
    except Exception as exc:
        if is_1061_error(exc):
            raise AuthExpiredError(f"{op_name} failed with code=1061 after single refresh") from exc
        raise


def with_auth_retry(
    auth_manager: AuthManager,
    op_name: str,
    *,
    on_before_retry: Callable[[AuthBundle], None] | None = None,
    result_is_1061: Callable[[Any], bool] | None = None,
) -> Callable[[Callable[..., T]], Callable[..., T]]:
    """1061 全链路单次透明重试装饰器。被装饰函数首参接收 `AuthBundle`。"""

    def _decorator(fn: Callable[..., T]) -> Callable[..., T]:
        @functools.wraps(fn)
        def _wrapped(*args: Any, **kwargs: Any) -> T:
            return execute_with_auth_retry(
                auth_manager,
                op_name,
                lambda bundle: fn(bundle, *args, **kwargs),
                on_before_retry=on_before_retry,
                result_is_1061=result_is_1061,
            )

        return _wrapped

    return _decorator
