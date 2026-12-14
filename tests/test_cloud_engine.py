"""gemini-subagent Cloud 100x 零损云端引擎核心测试套件（兼容 macOS Seatbelt 沙箱与宿主机）。"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import socket
import struct
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import httpx
import pytest

from gemini_subagent.cloud import (
    DEFAULT_MAX_TEXT_CHARS,
    HARD_MAX_TEXT_CHARS,
    AuthBundle,
    AuthExpiredError,
    AuthManager,
    CloudConfig,
    CloudEngine,
    CloudWorkerPool,
    ContinuationAssembler,
    EgoLiteCDPProvider,
    EnvFileAuthProvider,
    GenericCDPProvider,
    ModelDowngradeError,
    TransportPool,
    TransportResponse,
    TruncationDetector,
    XsrfEntry,
    assert_model_fidelity,
    execute_with_auth_retry,
    load_upstream_module,
    slice_response_text,
    with_auth_retry,
)
from gemini_subagent.cloud.auth_providers import _cdp_ws_exchange_on_socket


# ---------------------------------------------------------------------------
# 1. HTTP/2 连接池复用与 Cookie 零串扰
# ---------------------------------------------------------------------------
def test_h2_pool_connection_reuse_and_cookie_isolation() -> None:
    seen_requests: list[tuple[str, str]] = []
    req_lock = threading.Lock()

    def _handler(request: httpx.Request) -> httpx.Response:
        ck = request.headers.get("cookie", "")
        with req_lock:
            seen_requests.append((str(request.url), ck))
        return httpx.Response(
            200,
            json={"echo_cookie": ck},
            headers={"set-cookie": "leaked_session=MUST_NOT_PERSIST; Path=/; HttpOnly"},
            extensions={"http_version": b"HTTP/2"},
        )

    pool = TransportPool(mode="httpx", transport=httpx.MockTransport(_handler))
    try:
        def _send(idx: int) -> tuple[int, TransportResponse]:
            cookie = f"__Secure-1PSID=acct_{idx}; SAPISID=sapi_{idx}"
            resp = pool.request(
                "POST",
                "https://gemini.google.com/u/0/_/BardChatUi/data/batchexecute",
                headers={"Cookie": cookie, "X-Test-Id": str(idx)},
                content=f"req={idx}".encode("utf-8"),
            )
            return idx, resp

        with ThreadPoolExecutor(max_workers=12) as ex:
            results = list(ex.map(_send, range(12)))

        for idx, resp in results:
            assert resp.status_code == 200
            assert resp.http_version == "HTTP/2"
            assert resp.used_fallback is False
            data = json.loads(resp.text)
            expected = f"__Secure-1PSID=acct_{idx}; SAPISID=sapi_{idx}"
            assert data["echo_cookie"] == expected
            assert "MUST_NOT_PERSIST" not in data["echo_cookie"]
            assert any("leaked_session=MUST_NOT_PERSIST" in c for c in resp.set_cookies)

        m = pool.get_metrics()
        assert m["h2_requests"] == 12
        assert m["pool_misses"] == 1
        assert m["pool_hits"] == 11
        assert m["origin_reuses"] == 11
        assert m["active_clients"] == 1
        assert len(seen_requests) == 12
    finally:
        pool.close_all()


# ---------------------------------------------------------------------------
# 2. HTTP/2 协议异常零报错回落 curl
# ---------------------------------------------------------------------------
def test_transport_fallback_to_curl_on_h2_error() -> None:
    def _failing_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.RemoteProtocolError("Simulated HTTP/2 GOAWAY / PROTOCOL_ERROR", request=request)

    pool = TransportPool(mode="httpx", transport=httpx.MockTransport(_failing_handler))
    try:
        fallback_calls = 0

        def _curl_fallback() -> TransportResponse:
            nonlocal fallback_calls
            fallback_calls += 1
            return TransportResponse(
                status_code=200,
                headers={"content-type": "application/json"},
                set_cookies=[],
                body=b'{"via":"curl_fallback"}',
                http_version="curl",
                used_fallback=True,
            )

        resp = pool.request(
            "GET",
            "https://gemini.google.com/app",
            headers={"Cookie": "__Secure-1PSID=test"},
            curl_fallback=_curl_fallback,
        )
        assert resp.status_code == 200
        assert resp.used_fallback is True
        assert resp.http_version == "curl"
        assert json.loads(resp.text)["via"] == "curl_fallback"
        assert fallback_calls == 1
        assert pool.metrics["curl_fallbacks"] == 1

        # 显式 force_curl=True 直接走回落
        resp2 = pool.request(
            "GET",
            "https://gemini.google.com/app",
            force_curl=True,
            curl_fallback=_curl_fallback,
        )
        assert resp2.used_fallback is True
        assert pool.metrics["curl_fallbacks"] == 2
    finally:
        pool.close_all()


# ---------------------------------------------------------------------------
# 3. XSRF 热缓存单飞命中与驱逐
# ---------------------------------------------------------------------------
def test_xsrf_hot_cache_hit_and_invalidation() -> None:
    pool = TransportPool(mode="httpx", xsrf_ttl_sec=600.0)
    try:
        fetch_count = 0
        count_lock = threading.Lock()
        barrier = threading.Barrier(8)

        def _fetch() -> XsrfEntry:
            nonlocal fetch_count
            time.sleep(0.02)
            with count_lock:
                fetch_count += 1
                seq = fetch_count
            return XsrfEntry(token=f"xsrf_tok_{seq}", f_sid="123456", bl="boq_test")

        cookie = "__Secure-1PSID=user_a"
        origin = "https://gemini.google.com"

        def _worker(_: int) -> str:
            barrier.wait(timeout=5.0)
            return pool.xsrf_cache.get_or_fetch(cookie, origin, _fetch).token

        with ThreadPoolExecutor(max_workers=8) as ex:
            tokens = list(ex.map(_worker, range(8)))

        assert fetch_count == 1
        assert all(t == "xsrf_tok_1" for t in tokens)
        assert pool.xsrf_cache.hits == 7
        assert pool.xsrf_cache.misses == 1

        pool.xsrf_cache.invalidate(cookie, origin)
        refreshed = pool.xsrf_cache.get_or_fetch(cookie, origin, _fetch)
        assert fetch_count == 2
        assert refreshed.token == "xsrf_tok_2"
    finally:
        pool.close_all()


# ---------------------------------------------------------------------------
# 4. 进程内派发延迟 < 5ms 实测 + SUBAGENT_CLOUD_ISOLATED_WORKER=1 回退
# ---------------------------------------------------------------------------
def test_worker_pool_dispatch_latency_under_5ms(tmp_path: Path) -> None:
    pool = CloudWorkerPool(state_dir=tmp_path / "inproc", max_workers=8, isolated_worker=False)
    try:
        dispatch_times: list[float] = []
        tids: list[str] = []

        def _fast_handler(payload: dict[str, Any], token: Any, _cb: Any) -> dict[str, Any]:
            token.raise_if_cancelled()
            return {"echo": payload["idx"]}

        for i in range(20):
            rec = pool.submit({"idx": i}, _fast_handler)
            assert rec.mode == "in_process"
            dispatch_times.append(rec.dispatch_ms)
            tids.append(rec.task_id)

        sorted_ms = sorted(dispatch_times)
        p95_ms = sorted_ms[int(len(sorted_ms) * 0.95) - 1]
        median_ms = sorted_ms[len(sorted_ms) // 2]
        assert p95_ms < 5.0, f"Expected P95 dispatch < 5ms, got {p95_ms:.3f}ms ({sorted_ms})"
        assert median_ms < 2.5, f"Expected median dispatch < 2.5ms, got {median_ms:.3f}ms"

        for i, tid in enumerate(tids):
            st = pool.wait(tid, timeout=5.0)
            assert st is not None
            assert st["status"] == "completed"
            assert st["result"]["echo"] == i
            disk_data = json.loads(pool.state_path(tid).read_text(encoding="utf-8"))
            assert disk_data["status"] == "completed"
    finally:
        pool.shutdown(wait=True)

    # 验证 SUBAGENT_CLOUD_ISOLATED_WORKER=1 子进程隔离回退
    iso_pool = CloudWorkerPool(
        state_dir=tmp_path / "isolated",
        max_workers=2,
        isolated_worker=True,
        reap_interval_sec=0.2,
    )
    try:
        rec = iso_pool.submit(
            {"cmd": "noop"},
            lambda p, t, cb: {"noop": True},
            isolated_cmd=[sys.executable, "-c", "import sys; sys.exit(0)"],
        )
        assert rec.mode == "isolated_subprocess"
        st = iso_pool.wait(rec.task_id, timeout=5.0)
        assert st is not None
        assert st["status"] == "completed"
        assert iso_pool.metrics()["active_subprocesses"] == 0
    finally:
        iso_pool.shutdown(wait=True)


# ---------------------------------------------------------------------------
# 5. 原子落盘无撕裂 + CancelToken 毫秒级中断清理
# ---------------------------------------------------------------------------
def test_worker_atomic_state_and_cancel_token_reaping(tmp_path: Path) -> None:
    pool = CloudWorkerPool(state_dir=tmp_path / "atomic", max_workers=4, isolated_worker=False)
    try:
        stream_closed = threading.Event()
        started = threading.Event()
        decode_errors: list[str] = []
        stop_reader = threading.Event()

        def _slow_stream_handler(payload: dict[str, Any], token: Any, update_state: Any) -> dict[str, Any]:
            token.register_closer(stream_closed.set)
            started.set()
            chunks = 0
            while not token.is_cancelled:
                chunks += 1
                update_state("running", {"chunks": chunks})
                if token.event.wait(timeout=0.02):
                    break
            token.raise_if_cancelled()
            return {"chunks": chunks}

        rec = pool.submit({"stream": True}, _slow_stream_handler)
        assert started.wait(timeout=3.0)

        def _reader_loop() -> None:
            p = pool.state_path(rec.task_id)
            while not stop_reader.is_set():
                if p.exists():
                    try:
                        json.loads(p.read_text(encoding="utf-8"))
                    except json.JSONDecodeError as exc:
                        decode_errors.append(str(exc))
                time.sleep(0.002)

        reader = threading.Thread(target=_reader_loop, daemon=True)
        reader.start()
        time.sleep(0.06)

        t_cancel = time.perf_counter()
        assert pool.cancel(rec.task_id, reason="user_abort") is True
        st = pool.wait(rec.task_id, timeout=3.0)
        cancel_elapsed_ms = (time.perf_counter() - t_cancel) * 1000.0

        stop_reader.set()
        reader.join(timeout=2.0)

        assert decode_errors == [], f"Atomic JSON torn read detected: {decode_errors}"
        assert stream_closed.is_set()
        assert st is not None
        assert st["status"] == "cancelled"
        assert cancel_elapsed_ms < 250.0
    finally:
        pool.shutdown(wait=True)


# ---------------------------------------------------------------------------
# 6. 8 路并发独立进程撞击 1061 仅触发 1 次刷新（fcntl.flock 防踩踏）
# ---------------------------------------------------------------------------
def test_concurrent_8way_1061_single_refresh_flock(tmp_path: Path) -> None:
    cache_dir = tmp_path / "auth_cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    counter_file = tmp_path / "refresh_counter.txt"
    counter_file.write_text("0", encoding="utf-8")
    ready_dir = tmp_path / "ready"
    ready_dir.mkdir(parents=True, exist_ok=True)
    go_flag = tmp_path / "go.flag"

    # 预先写入一条陈旧凭证，确保 8 个独立进程首轮都拿到同一份 stale_ts 并撞上 1061
    stale_bundle = AuthBundle(
        cookies={"__Secure-1PSID": "stale_token_v0"},
        source="seed",
        fetched_at=time.time() - 60.0,
    )
    (cache_dir / "auth_bundle.json").write_text(
        json.dumps(stale_bundle.to_dict()),
        encoding="utf-8",
    )

    child_script = """
import json, os, sys, time
from pathlib import Path
from gemini_subagent.cloud.auth_providers import AuthBundle, AuthManager, execute_with_auth_retry

idx = int(sys.argv[1])
cache_dir = Path(sys.argv[2])
counter_file = Path(sys.argv[3])
ready_dir = Path(sys.argv[4])
go_flag = Path(sys.argv[5])

class CountingProvider:
    name = "counting_provider"
    def fetch(self):
        # 模拟真实 Keychain/CDP 刷新耗时，制造高并发窗口
        time.sleep(0.08)
        cur = int(counter_file.read_text(encoding="utf-8").strip() or "0")
        nxt = cur + 1
        counter_file.write_text(str(nxt), encoding="utf-8")
        return AuthBundle(
            cookies={"__Secure-1PSID": f"fresh_token_v{nxt}"},
            source="counting_provider",
            fetched_at=time.time(),
        )

mgr = AuthManager(cache_dir=cache_dir, providers=[CountingProvider()], cache_ttl_sec=10.0)
# 预热加载陈旧凭证
_ = mgr.get_bundle()
(ready_dir / f"w_{idx}.ready").write_text("ok", encoding="utf-8")
while not go_flag.exists():
    time.sleep(0.005)

def _rpc(bundle: AuthBundle) -> dict:
    if bundle.cookies.get("__Secure-1PSID", "").startswith("stale_"):
        raise RuntimeError("RPC failed: code=1061 session expired")
    return {"ok": True, "token": bundle.cookies["__Secure-1PSID"]}

res = execute_with_auth_retry(mgr, f"worker_{idx}", _rpc)
print(json.dumps(res))
"""

    env = dict(os.environ)
    src_root = str(Path(__file__).resolve().parents[1] / "src")
    env["PYTHONPATH"] = src_root + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")

    procs = [
        subprocess.Popen(
            [
                sys.executable,
                "-c",
                child_script,
                str(i),
                str(cache_dir),
                str(counter_file),
                str(ready_dir),
                str(go_flag),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        for i in range(8)
    ]

    try:
        deadline = time.monotonic() + 10.0
        while len(list(ready_dir.glob("*.ready"))) < 8 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert len(list(ready_dir.glob("*.ready"))) == 8, "Not all 8 worker processes became ready"

        # 同步放行 8 个进程同时撞击 1061
        go_flag.write_text("GO", encoding="utf-8")

        outputs: list[dict[str, Any]] = []
        for p in procs:
            out, err = p.communicate(timeout=15.0)
            assert p.returncode == 0, f"Child process failed: {err}"
            outputs.append(json.loads(out.strip()))

        refresh_count = int(counter_file.read_text(encoding="utf-8").strip())
        assert refresh_count == 1, f"Expected exactly 1 coalesced refresh across 8 processes, got {refresh_count}"
        assert len(outputs) == 8
        assert all(o["ok"] is True and o["token"] == "fresh_token_v1" for o in outputs)
    finally:
        for p in procs:
            if p.poll() is None:
                p.kill()
                p.wait(timeout=2.0)


# ---------------------------------------------------------------------------
# 7. 全入口 1061 单次透明重试 + 永久 1061 严格终止
# ---------------------------------------------------------------------------
def test_1061_transparent_retry_all_endpoints_and_terminal_stop(tmp_path: Path) -> None:
    version = {"n": 0}

    class _RotatingProvider:
        name = "rotating"

        def fetch(self) -> AuthBundle:
            version["n"] += 1
            return AuthBundle(
                cookies={"__Secure-1PSID": f"tok_{version['n']}"},
                source="rotating",
                fetched_at=time.time(),
            )

    mgr = AuthManager(cache_dir=tmp_path / "retry_cache", providers=[_RotatingProvider()], cache_ttl_sec=10.0)
    xsrf_invalidations = 0

    def _on_retry(_bundle: AuthBundle) -> None:
        nonlocal xsrf_invalidations
        xsrf_invalidations += 1

    # 覆盖 3 个核心入口：conversations_list / conversation_read / send_prompt
    for endpoint in ("conversations_list", "conversation_read", "send_prompt"):
        attempts = 0

        @with_auth_retry(mgr, endpoint, on_before_retry=_on_retry)
        def _ep_call(bundle: AuthBundle, ep: str = endpoint) -> dict[str, Any]:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise RuntimeError(f"{ep} error: code=1061")
            return {"endpoint": ep, "ok": True, "cookie": bundle.cookies["__Secure-1PSID"]}

        res = _ep_call()
        assert res["ok"] is True
        assert res["endpoint"] == endpoint
        assert attempts == 2

    assert xsrf_invalidations == 3

    # 永久返回 1061 的故障桩：严格在 ATTEMPT_2 终止并抛出 AuthExpiredError
    perm_attempts = 0

    def _always_1061(_bundle: AuthBundle) -> dict[str, Any]:
        nonlocal perm_attempts
        perm_attempts += 1
        raise RuntimeError("ERROR_CODE_1061 permanent failure")

    with pytest.raises(AuthExpiredError):
        execute_with_auth_retry(mgr, "permanent_fail", _always_1061)
    assert perm_attempts == 2


# ---------------------------------------------------------------------------
# 8. CDP WebSocket RFC 6455 提取与 EnvFile 多格式解析
# ---------------------------------------------------------------------------
def test_cdp_auth_provider_rfc6455_ws_and_env_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def _ws_rpc_via_socketpair(
        _ws_url: str,
        method: str,
        params: dict[str, Any] | None,
        timeout: float,
    ) -> dict[str, Any]:
        client_sock, server_sock = socket.socketpair()

        def _server() -> None:
            try:
                req = b""
                while b"\r\n\r\n" not in req:
                    req += server_sock.recv(4096)
                key_line = next(
                    line for line in req.decode("ascii").splitlines() if line.lower().startswith("sec-websocket-key:")
                )
                ws_key = key_line.split(":", 1)[1].strip()
                accept = base64.b64encode(
                    hashlib.sha1((ws_key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")).digest()
                ).decode("ascii")
                server_sock.sendall(
                    (
                        "HTTP/1.1 101 Switching Protocols\r\n"
                        "Upgrade: websocket\r\n"
                        "Connection: Upgrade\r\n"
                        f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
                    ).encode("ascii")
                )

                # 解析客户端掩码帧
                hdr = server_sock.recv(2)
                length = hdr[1] & 0x7F
                if length == 126:
                    length = struct.unpack("!H", server_sock.recv(2))[0]
                mask = server_sock.recv(4)
                masked_payload = b""
                while len(masked_payload) < length:
                    masked_payload += server_sock.recv(length - len(masked_payload))
                raw = bytes(b ^ mask[i % 4] for i, b in enumerate(masked_payload))
                rpc_req = json.loads(raw.decode("utf-8"))
                assert rpc_req["method"] == "Network.getAllCookies"

                reply = json.dumps(
                    {
                        "id": rpc_req["id"],
                        "result": {
                            "cookies": [
                                {"name": "__Secure-1PSID", "value": "cdp_psid_val", "domain": ".google.com", "httpOnly": True},
                                {"name": "SAPISID", "value": "cdp_sapi_val", "domain": "gemini.google.com", "secure": True},
                                {"name": "unrelated", "value": "drop_me", "domain": ".example.com"},
                            ]
                        },
                    }
                ).encode("utf-8")
                frame = bytearray([0x81])
                if len(reply) < 126:
                    frame.append(len(reply))
                else:
                    frame.append(126)
                    frame.extend(struct.pack("!H", len(reply)))
                frame.extend(reply)
                server_sock.sendall(bytes(frame))
            finally:
                server_sock.close()

        t = threading.Thread(target=_server, daemon=True)
        t.start()
        try:
            return _cdp_ws_exchange_on_socket(
                client_sock,
                host="127.0.0.1",
                port=9222,
                path="/devtools/browser/test",
                method=method,
                params=params,
                timeout=timeout,
            )
        finally:
            client_sock.close()
            t.join(timeout=2.0)

    provider = EgoLiteCDPProvider(
        discover_fn=lambda: "ws://127.0.0.1:9222/devtools/browser/test",
        rpc_fn=_ws_rpc_via_socketpair,
    )
    bundle = provider.fetch()
    assert bundle is not None
    assert bundle.source == "ego_lite_cdp"
    assert bundle.cookies == {"__Secure-1PSID": "cdp_psid_val", "SAPISID": "cdp_sapi_val"}
    assert "unrelated" not in bundle.cookies
    assert "__Secure-1PSID=cdp_psid_val" in bundle.cookie_header

    # GenericCDPProvider 同步兼容
    g_provider = GenericCDPProvider(
        discover_fn=lambda: "ws://127.0.0.1:9222/devtools/browser/test",
        rpc_fn=_ws_rpc_via_socketpair,
    )
    g_bundle = g_provider.fetch()
    assert g_bundle is not None and g_bundle.cookies["__Secure-1PSID"] == "cdp_psid_val"

    # EnvFileAuthProvider：支持 JSON 文件与环境变量
    ck_file = tmp_path / "cookies.json"
    ck_file.write_text(
        json.dumps([{"name": "__Secure-1PSID", "value": "file_psid", "domain": ".google.com"}]),
        encoding="utf-8",
    )
    monkeypatch.delenv("SUBAGENT_GOOGLE_COOKIES", raising=False)
    ef = EnvFileAuthProvider(cookie_file=ck_file)
    fb = ef.fetch()
    assert fb is not None and fb.cookies["__Secure-1PSID"] == "file_psid"

    monkeypatch.setenv("SUBAGENT_GOOGLE_COOKIES", "__Secure-1PSID=env_psid; SAPISID=env_sapi")
    eb = ef.fetch()
    assert eb is not None and eb.cookies["__Secure-1PSID"] == "env_psid"


# ---------------------------------------------------------------------------
# 9. 模型保真降级拦截 + 48000 默认 / 60000 上限无截断切片
# ---------------------------------------------------------------------------
def test_model_fidelity_guard_and_48k_60k_slicing() -> None:
    # strict 模式：4 Neon -> Hydrogen 必须拦截
    with pytest.raises(ModelDowngradeError) as exc_info:
        assert_model_fidelity("4 Neon", "Hydrogen", policy="strict")
    assert exc_info.value.report.downgraded is True
    assert exc_info.value.report.normalized_requested == "4_neon"
    assert exc_info.value.report.normalized_actual == "hydrogen"

    # warn 模式：放行并标记 downgraded=True
    warn_rep = assert_model_fidelity("neon", "Hydrogen", policy="warn")
    assert warn_rep.downgraded is True
    assert warn_rep.matched is False

    # 显式请求 Hydrogen 返回 Hydrogen：正常放行
    ok_rep = assert_model_fidelity("Hydrogen", "Hydrogen", policy="strict")
    assert ok_rep.matched is True
    assert ok_rep.downgraded is False

    # 48000 默认窗口 & 60000 硬上限 & 无损两段拼装
    full_text = "".join(f"[{i:05d}]" for i in range(10715))[:75000]
    assert len(full_text) == 75000

    # 48000 以内默认无截断
    s_48k = slice_response_text(full_text[:DEFAULT_MAX_TEXT_CHARS])
    assert s_48k.returned_chars == 48000
    assert s_48k.truncated is False
    assert s_48k.next_offset is None

    # 超长文本按默认 48000 + next_offset 两段拼接逐字节无损
    p1 = slice_response_text(full_text)
    assert p1.returned_chars == 48000
    assert p1.truncated is True
    assert p1.next_offset == 48000

    p2 = slice_response_text(full_text, offset=p1.next_offset)
    assert p2.truncated is False
    assert p2.next_offset is None
    assert p1.text + p2.text == full_text

    # 硬上限钳制 60000
    clamped = slice_response_text(full_text, max_text_chars=999999)
    assert clamped.returned_chars == HARD_MAX_TEXT_CHARS == 60000


# ---------------------------------------------------------------------------
# 10. 未闭合代码块 / 截断句尾检测与多轮无损拼装
# ---------------------------------------------------------------------------
def test_truncation_detector_and_continuation_assembler() -> None:
    # 场景 A：未闭合 python 代码块 + 重叠 24 字符与冗余开围栏续写
    initial_code = "下面给出实现：\n```python\ndef compute_total(items):\n    total = 0\n    for x in items:\n        total += x"
    rep_code = TruncationDetector.inspect(initial_code)
    assert rep_code.is_truncated is True
    assert "unclosed_code_fence:python" in rep_code.reasons

    overlap_tail = "for x in items:\n        total += x"
    assembler = ContinuationAssembler(max_rounds=3)
    res_code = assembler.assemble(
        initial_code,
        initial_finish_reason="MAX_TOKENS",
        continue_fn=lambda _prompt: (f"```python\n{overlap_tail}\n    return total\n```\n", "STOP"),
    )
    assert res_code.complete is True
    assert res_code.rounds_used == 1
    assert res_code.text.count("for x in items:") == 1
    assert res_code.text.count("```") == 2
    assert "return total" in res_code.text

    # 场景 B：中文逗号断句检测与续写
    initial_zh = "这是一段超过八十个字符的详细技术分析说明，用于验证自然语言在未完成标点处发生中段截断时可以被精确识别并触发续写机制，核心步骤包括连接池复用、防踩踏锁与状态机，"
    rep_zh = TruncationDetector.inspect(initial_zh)
    assert rep_zh.is_truncated is True
    assert "abrupt_punctuation_end" in rep_zh.reasons

    res_zh = assembler.assemble(
        initial_zh,
        initial_finish_reason=None,
        continue_fn=lambda _p: ("防踩踏锁与状态机，最终实现零损输出。", "STOP"),
    )
    assert res_zh.complete is True
    assert res_zh.text.count("防踩踏锁与状态机") == 1
    assert res_zh.text.endswith("最终实现零损输出。")

    # 场景 C：无增量故障桩在 max_rounds 内安全收敛
    res_stall = assembler.assemble(
        initial_code,
        initial_finish_reason="LENGTH",
        continue_fn=lambda _p: ("", "LENGTH"),
    )
    assert res_stall.complete is False
    assert res_stall.rounds_used == 1


# ---------------------------------------------------------------------------
# 11. CloudEngine 统一外观、154 安全门禁与上游 agx 模块零损导入
# ---------------------------------------------------------------------------
def test_cloud_engine_facade_and_upstream_imports(tmp_path: Path) -> None:
    class _StaticProvider:
        name = "static_test"

        def fetch(self) -> AuthBundle:
            return AuthBundle(
                cookies={"__Secure-1PSID": "engine_psid"},
                source="static_test",
                fetched_at=time.time(),
            )

    cfg = CloudConfig(
        home_dir=tmp_path / "home",
        cache_dir=tmp_path / "cache",
        state_dir=tmp_path / "tasks",
        transport_mode="httpx",
        isolated_worker=False,
        worker_threads=4,
        task_timeout_sec=60.0,
        xsrf_ttl_sec=600.0,
        auth_cache_ttl_sec=10.0,
        auth_chain=("env_file",),
        model_policy="strict",
        max_text_chars=48000,
        max_continuation_rounds=3,
    )
    engine = CloudEngine(cfg, providers=[_StaticProvider()], upstream_enabled=False)
    try:
        st_auth = engine.auth_status(verify=True)
        assert st_auth["authenticated"] is True
        assert st_auth["source"] == "static_test"

        # 派发 48000 字符正文任务，验证默认无截断
        long_text = "A" * 48000
        disp = engine.dispatch(
            "generate 48k",
            wait_seconds=3.0,
            handler=lambda _p, _t, _cb: {"text": long_text, "conversation_id": "c_test123"},
        )
        assert disp["status"] == "completed"
        assert len(disp["display_text"]) == 48000
        assert disp["text_slice"]["truncated"] is False

        # 验证 154 操作确认门禁：未传 user_confirmed=True 必抛 PermissionError
        gate_rec = engine.dispatch(
            "run shell",
            wait_seconds=3.0,
            handler=lambda _p, _t, cb: (
                cb("awaiting_confirmation_154", {"kind": "action_card"}),
                {"text": "Need confirmation", "conversation_id": "c_gate"},
            )[1],
        )
        assert gate_rec["status"] == "awaiting_confirmation_154"
        with pytest.raises(PermissionError):
            engine.reply(gate_rec["task_id"], action_choice="允许", user_confirmed=False)

        approved = engine.reply(
            gate_rec["task_id"],
            action_choice="允许",
            user_confirmed=True,
            wait_seconds=3.0,
            handler=lambda p, _t, _cb: {"text": f"approved:{p['prompt']}"},
        )
        assert approved["status"] == "completed"
        assert approved["display_text"] == "approved:允许"

        # conversations_list / conversation_read / metrics
        clist = engine.conversations_list(rpc_fn=lambda b: {"count": 1, "conversations": [{"id": "c_1"}]})
        assert clist["count"] == 1
        cread = engine.conversation_read("c_1", rpc_fn=lambda b: {"conversation_id": "c_1", "turns": []})
        assert cread["conversation_id"] == "c_1"
        m = engine.metrics()
        assert "transport" in m and "worker_pool" in m and "auth" in m
    finally:
        engine.close()

    # 上游 agx 模块可正常无损 import，且 mcp_server._public_task_view 默认 48000 无截断
    ga = load_upstream_module("agx_cli")
    cc = load_upstream_module("chrome_cookie")
    mcp = load_upstream_module("mcp_server")
    assert hasattr(ga, "stream_gemini_turn")
    assert hasattr(cc, "try_auto_refresh_from_chrome")
    view = mcp._public_task_view({"task_id": "gt_12345678", "status": "completed", "display_text": "X" * 48000})
    assert view["text_truncated"] is False
    assert len(view["display_text"]) == 48000
