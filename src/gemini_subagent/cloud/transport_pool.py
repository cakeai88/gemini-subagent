"""HTTP/2 持久长连接池、零拷贝流适配、XSRF 热缓存与 curl 零报错回落。

核心契约：
- 线程安全连接复用：按 `(proxy, verify)` 池化 `httpx.Client(http2=True)` 并记录按 Origin 复用命中率。
- Cookie 零串扰：禁用 `httpx.Client` 内置 CookieJar 自动持久化，全部 Cookie 显式通过 `headers["Cookie"]`
  逐请求零损透传，响应 `Set-Cookie` 仅经 `TransportResponse.set_cookies` 返回给调用方。
- 零报错回落：当 `httpx`/`h2` 不可用、`mode="curl"`、`force_curl=True` 或运行时发生网络/协议异常时，
  记录 `curl_fallbacks` 指标并无缝回落 `curl_fallback`。
"""

from __future__ import annotations

import atexit
import hashlib
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Iterator, Mapping
from urllib.parse import urlparse

try:
    import httpx

    _HTTPX_READY = True
except Exception:  # noqa: BLE001
    httpx = None  # type: ignore[assignment]
    _HTTPX_READY = False

try:
    import h2  # noqa: F401

    _H2_READY = True
except Exception:  # noqa: BLE001
    _H2_READY = False

_HTTPX_H2_READY = _HTTPX_READY and _H2_READY


def _extract_origin(url: str) -> str:
    parsed = urlparse(url)
    scheme = (parsed.scheme or "https").lower()
    netloc = (parsed.netloc or "").lower()
    return f"{scheme}://{netloc}"


if _HTTPX_READY:

    class _NoOpCookieJar:
        """兼容 httpx.Cookies 内部 jar 接口的空实现，确保多账号并发请求零 Cookie 串扰。"""

        def extract_cookies(self, response: Any, request: Any) -> None:  # noqa: ARG002
            return None

        def add_cookie_header(self, request: Any) -> None:  # noqa: ARG002
            return None

        def clear(self, *args: Any, **kwargs: Any) -> None:  # noqa: ARG002
            return None

        def __iter__(self) -> Iterator[Any]:
            return iter(())

        def __len__(self) -> int:
            return 0


@dataclass(slots=True)
class TransportResponse:
    status_code: int
    headers: dict[str, str]
    set_cookies: list[str]
    body: bytes
    http_version: str  # "HTTP/2" | "HTTP/1.1" | "curl"
    used_fallback: bool = False
    elapsed_ms: float = 0.0

    @property
    def text(self) -> str:
        return self.body.decode("utf-8", errors="replace")


@dataclass(slots=True)
class XsrfEntry:
    token: str
    f_sid: str | None = None
    bl: str | None = None
    fetched_at: float = field(default_factory=time.monotonic)


class XsrfHotCache:
    """按 `(account_key, origin)` 缓存 XSRF 与页面会话参数，内置单飞锁防并发击穿。"""

    def __init__(self, ttl_sec: float = 600.0) -> None:
        self._ttl = float(ttl_sec)
        self._guard = threading.RLock()
        self._entries: dict[tuple[str, str], XsrfEntry] = {}
        self._key_locks: dict[tuple[str, str], threading.Lock] = {}
        self.hits = 0
        self.misses = 0

    @staticmethod
    def account_key(cookie_header: str) -> str:
        return hashlib.sha256(cookie_header.encode("utf-8")).hexdigest()[:16]

    def get_or_fetch(
        self,
        cookie_header: str,
        origin: str,
        fetcher: Callable[[], XsrfEntry],
        force_refresh: bool = False,
    ) -> XsrfEntry:
        key = (self.account_key(cookie_header), origin)
        now = time.monotonic()
        if not force_refresh:
            with self._guard:
                cached = self._entries.get(key)
                if cached and (now - cached.fetched_at) < self._ttl:
                    self.hits += 1
                    return cached

        with self._guard:
            lock = self._key_locks.setdefault(key, threading.Lock())

        with lock:
            now = time.monotonic()
            if not force_refresh:
                with self._guard:
                    cached = self._entries.get(key)
                    if cached and (now - cached.fetched_at) < self._ttl:
                        self.hits += 1
                        return cached
            fresh = fetcher()
            with self._guard:
                self._entries[key] = fresh
                self.misses += 1
            return fresh

    def invalidate(self, cookie_header: str | None = None, origin: str | None = None) -> None:
        with self._guard:
            if cookie_header is None and origin is None:
                self._entries.clear()
                return
            ak = self.account_key(cookie_header) if cookie_header is not None else None
            dead = [
                k
                for k in self._entries
                if (ak is None or k[0] == ak) and (origin is None or k[1] == origin)
            ]
            for k in dead:
                self._entries.pop(k, None)

    def stats(self) -> dict[str, int]:
        with self._guard:
            return {
                "hits": self.hits,
                "misses": self.misses,
                "cached_entries": len(self._entries),
            }


class ZeroCopyStreamAdapter:
    """将 httpx 流式响应适配为兼容上游 Popen.stdout 的零拷贝只读流，支持取消令牌即时打断。"""

    def __init__(self, stream_ctx: Any, response: Any, chunk_size: int = 16384) -> None:
        self._ctx = stream_ctx
        self._resp = response
        self._iter: Iterator[bytes] = response.iter_bytes(chunk_size=chunk_size)
        self._buf = bytearray()
        self._closed = False
        self._lock = threading.Lock()

    @property
    def status_code(self) -> int:
        return int(self._resp.status_code)

    @property
    def headers(self) -> dict[str, str]:
        return dict(self._resp.headers)

    @property
    def closed(self) -> bool:
        return self._closed

    def iter_chunks(self) -> Iterator[bytes]:
        try:
            for chunk in self._iter:
                if self._closed:
                    break
                if chunk:
                    yield chunk
        finally:
            self.close()

    def read(self, size: int = -1) -> bytes:
        if self._closed:
            return b""
        if size is None or size < 0:
            parts = [bytes(self._buf)] if self._buf else []
            self._buf.clear()
            for chunk in self.iter_chunks():
                parts.append(chunk)
            return b"".join(parts)
        while not self._closed and len(self._buf) < size:
            try:
                chunk = next(self._iter)
            except StopIteration:
                break
            if chunk:
                self._buf.extend(chunk)
        out = bytes(self._buf[:size])
        del self._buf[:size]
        return out

    def readline(self) -> bytes:
        while not self._closed:
            nl = self._buf.find(b"\n")
            if nl != -1:
                out = bytes(self._buf[: nl + 1])
                del self._buf[: nl + 1]
                return out
            try:
                chunk = next(self._iter)
            except StopIteration:
                if self._buf:
                    out = bytes(self._buf)
                    self._buf.clear()
                    return out
                return b""
            if chunk:
                self._buf.extend(chunk)
        return b""

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
        try:
            self._resp.close()
        except Exception:
            pass
        finally:
            try:
                self._ctx.__exit__(None, None, None)
            except Exception:
                pass


class TransportPool:
    """线程安全 HTTP/2 连接池，按 Origin 自动复用连接，异常或不可用时零报错回落 curl。"""

    def __init__(
        self,
        *,
        mode: str = "httpx",
        max_connections: int = 64,
        max_keepalive: int = 32,
        keepalive_expiry: float = 90.0,
        xsrf_ttl_sec: float = 600.0,
        transport: Any | None = None,
    ) -> None:
        self._mode = mode.strip().lower()
        self._max_connections = int(max_connections)
        self._max_keepalive = int(max_keepalive)
        self._keepalive_expiry = float(keepalive_expiry)
        self._custom_transport = transport
        self._clients: dict[tuple[str | None, bool], Any] = {}
        self._seen_origins: dict[tuple[str | None, bool], set[str]] = {}
        self._lock = threading.RLock()
        self.xsrf_cache = XsrfHotCache(ttl_sec=xsrf_ttl_sec)
        self.metrics: dict[str, int] = {
            "h2_requests": 0,
            "h1_requests": 0,
            "curl_fallbacks": 0,
            "pool_hits": 0,
            "pool_misses": 0,
            "origin_reuses": 0,
        }
        atexit.register(self.close_all)

    @property
    def is_http2_ready(self) -> bool:
        return _HTTPX_H2_READY and self._mode == "httpx"

    def _can_use_httpx(self, force_curl: bool) -> bool:
        return (not force_curl) and self._mode == "httpx" and _HTTPX_READY

    def _get_client(self, proxy: str | None, verify: bool, origin: str = "") -> Any:
        bucket = (proxy, verify)
        with self._lock:
            client = self._clients.get(bucket)
            if client is not None and not client.is_closed:
                self.metrics["pool_hits"] += 1
                if origin:
                    seen = self._seen_origins.setdefault(bucket, set())
                    if origin in seen:
                        self.metrics["origin_reuses"] += 1
                    else:
                        seen.add(origin)
                return client

            self.metrics["pool_misses"] += 1
            kwargs: dict[str, Any] = {
                "http2": _H2_READY,
                "follow_redirects": False,
                "trust_env": True,
            }
            if self._custom_transport is not None:
                kwargs["transport"] = self._custom_transport
            else:
                kwargs["limits"] = httpx.Limits(
                    max_connections=self._max_connections,
                    max_keepalive_connections=self._max_keepalive,
                    keepalive_expiry=self._keepalive_expiry,
                )
                kwargs["proxy"] = proxy
                kwargs["verify"] = verify

            client = httpx.Client(**kwargs)
            # 替换底层 CookieJar 为空实现，确保多账号/多会话并发零 Cookie 串扰
            client._cookies = httpx.Cookies(_NoOpCookieJar())  # type: ignore[arg-type]
            self._clients[bucket] = client
            seen = self._seen_origins.setdefault(bucket, set())
            if origin:
                seen.add(origin)
            return client

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        content: bytes | str | None = None,
        data: Mapping[str, Any] | None = None,
        params: Mapping[str, Any] | None = None,
        timeout: float = 30.0,
        proxy: str | None = None,
        verify: bool = True,
        force_curl: bool = False,
        curl_fallback: Callable[[], TransportResponse] | None = None,
    ) -> TransportResponse:
        t0 = time.monotonic()
        origin = _extract_origin(url)
        if self._can_use_httpx(force_curl):
            try:
                client = self._get_client(proxy, verify, origin=origin)
                req_headers = dict(headers) if headers else {}
                resp = client.request(
                    method=method.upper(),
                    url=url,
                    headers=req_headers,
                    content=content,
                    data=data,
                    params=params,
                    timeout=timeout,
                )
                ver = resp.http_version or "HTTP/1.1"
                with self._lock:
                    if ver == "HTTP/2":
                        self.metrics["h2_requests"] += 1
                    else:
                        self.metrics["h1_requests"] += 1
                set_cookies = resp.headers.get_list("set-cookie")
                return TransportResponse(
                    status_code=resp.status_code,
                    headers=dict(resp.headers),
                    set_cookies=set_cookies,
                    body=resp.content,
                    http_version=ver,
                    used_fallback=False,
                    elapsed_ms=(time.monotonic() - t0) * 1000.0,
                )
            except Exception:
                if curl_fallback is None:
                    raise
                with self._lock:
                    self.metrics["curl_fallbacks"] += 1
                fb = curl_fallback()
                fb.used_fallback = True
                return fb

        if curl_fallback is None:
            raise RuntimeError("httpx HTTP/2 unavailable and no curl_fallback provided")
        with self._lock:
            self.metrics["curl_fallbacks"] += 1
        fb = curl_fallback()
        fb.used_fallback = True
        return fb

    def open_stream(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        content: bytes | str | None = None,
        data: Mapping[str, Any] | None = None,
        timeout: float = 300.0,
        proxy: str | None = None,
        verify: bool = True,
        chunk_size: int = 16384,
    ) -> ZeroCopyStreamAdapter:
        if not self._can_use_httpx(force_curl=False):
            raise RuntimeError("HTTP/2 stream path disabled; caller should use curl stream")
        origin = _extract_origin(url)
        client = self._get_client(proxy, verify, origin=origin)
        ctx = client.stream(
            method=method.upper(),
            url=url,
            headers=dict(headers) if headers else {},
            content=content,
            data=data,
            timeout=httpx.Timeout(connect=15.0, read=timeout, write=30.0, pool=15.0),
        )
        resp = ctx.__enter__()
        return ZeroCopyStreamAdapter(ctx, resp, chunk_size=chunk_size)

    def get_metrics(self) -> dict[str, Any]:
        with self._lock:
            snap = dict(self.metrics)
            snap["active_clients"] = len(self._clients)
        snap["xsrf_cache"] = self.xsrf_cache.stats()
        return snap

    def close_all(self) -> None:
        with self._lock:
            clients = list(self._clients.values())
            self._clients.clear()
            self._seen_origins.clear()
        for c in clients:
            try:
                c.close()
            except Exception:
                pass
