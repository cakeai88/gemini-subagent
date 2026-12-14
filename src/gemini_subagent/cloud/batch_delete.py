"""Sub-second pure-HTTP Gemini conversation batch deletion via batchexecute RPC (`GzXR5e`).

Zero GUI, zero Accessibility tree traversal, zero focus steal.
Works cross-platform (macOS / Windows / Linux) using Python stdlib (`urllib` + `ThreadPoolExecutor`).
"""

from __future__ import annotations

import concurrent.futures
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable


DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def normalize_conv_id(raw_id: str) -> str:
    """Normalize a Desktop/Web conversation identifier to bare `c_...` form."""
    cid = str(raw_id or "").strip()
    if cid.startswith("sidebar.conversation."):
        cid = cid[len("sidebar.conversation.") :]
    return cid


def _extract_wiz_field(html: str, key: str) -> str:
    pattern = rf'"{re.escape(key)}"\s*:\s*"([^"\\]*(?:\\.[^"\\]*)*)"'
    m = re.search(pattern, html)
    if not m:
        return ""
    try:
        return json.loads(f'"{m.group(1)}"')
    except Exception:
        return m.group(1)


def read_cookie_header_from_files(extra_paths: list[Path] | None = None) -> tuple[str, str]:
    """Read raw Cookie header from local `cookie.txt` (0600) candidates."""
    candidates: list[Path] = []
    if extra_paths:
        candidates.extend(extra_paths)
    env_cfg = os.environ.get("GEMINI_SUBAGENT_CONFIG_DIR", "").strip()
    if env_cfg:
        candidates.append(Path(env_cfg).expanduser() / "cookie.txt")
    agx_home = os.environ.get("AGX_HOME", "").strip()
    if agx_home:
        candidates.append(Path(agx_home).expanduser() / "cookie.txt")
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    cfg_root = Path(xdg).expanduser() if xdg else (Path.home() / ".config")
    candidates.append(cfg_root / "gemini-subagent" / "cookie.txt")
    candidates.append(cfg_root / "agx" / "cookie.txt")

    seen: set[Path] = set()
    for path in candidates:
        resolved = path.expanduser()
        if resolved in seen or not resolved.is_file():
            continue
        seen.add(resolved)
        try:
            text = resolved.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            continue
        if "__Secure-1PSID=" in text:
            line = text.splitlines()[0].strip()
            if line:
                return line, str(resolved)
    return "", ""


def fetch_gemini_rpc_session(
    cookie_header: str,
    *,
    authuser: str = "0",
    timeout_s: float = 15.0,
    opener: Callable[[urllib.request.Request, float], tuple[int, str]] | None = None,
) -> dict[str, Any]:
    """Fetch `SNlM0e` (`at`), `cfb2h` (`bl`), `FdrFJe` (`f.sid`), and `oPEP7c` (email) via pure HTTP."""
    au = str(authuser or "0").strip()
    if not au.isdigit():
        au = "0"
    url = f"https://gemini.google.com/u/{au}/app" if au != "0" else "https://gemini.google.com/app"
    req = urllib.request.Request(
        url,
        headers={
            "Cookie": cookie_header,
            "User-Agent": DEFAULT_USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        },
        method="GET",
    )
    if opener is not None:
        status, html = opener(req, timeout_s)
    else:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            status = int(getattr(resp, "status", 200))
            html = resp.read().decode("utf-8", errors="replace")

    snlm0e = _extract_wiz_field(html, "SNlM0e")
    bl = _extract_wiz_field(html, "cfb2h")
    fsid = _extract_wiz_field(html, "FdrFJe")
    email = _extract_wiz_field(html, "oPEP7c")
    rpc_prefix = f"/u/{au}/_/BardChatUi" if au != "0" else "/_/BardChatUi"
    return {
        "ok": bool(status == 200 and snlm0e),
        "status": status,
        "authuser": au,
        "rpc_prefix": rpc_prefix,
        "snlm0e": snlm0e,
        "bl": bl,
        "fsid": fsid,
        "email": email,
    }


def _delete_single_via_http(
    raw_conv_id: str,
    *,
    cookie_header: str,
    rpc_prefix: str,
    snlm0e: str,
    bl: str,
    fsid: str,
    timeout_s: float = 15.0,
    opener: Callable[[urllib.request.Request, float], tuple[int, str]] | None = None,
) -> tuple[str, bool, int, str]:
    bare = normalize_conv_id(raw_conv_id)
    if not bare:
        return raw_conv_id, False, 0, "empty_conv_id"
    payload = json.dumps([bare], separators=(",", ":"))
    freq = json.dumps([[["GzXR5e", payload, None, "generic"]]], separators=(",", ":"))
    form = urllib.parse.urlencode({"f.req": freq, "at": snlm0e}).encode("utf-8")
    qs = urllib.parse.urlencode(
        {
            "rpcids": "GzXR5e",
            "bl": bl,
            "f.sid": fsid,
            "hl": "zh-CN",
            "rt": "c",
        }
    )
    url = f"https://gemini.google.com{rpc_prefix}/data/batchexecute?{qs}"
    req = urllib.request.Request(
        url,
        data=form,
        headers={
            "Cookie": cookie_header,
            "User-Agent": DEFAULT_USER_AGENT,
            "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
            "Origin": "https://gemini.google.com",
            "Referer": "https://gemini.google.com/",
        },
        method="POST",
    )
    try:
        if opener is not None:
            status, text = opener(req, timeout_s)
        else:
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                status = int(getattr(resp, "status", 200))
                text = resp.read().decode("utf-8", errors="replace")
        ok = status == 200 and "GzXR5e" in text and '["er",' not in text
        return raw_conv_id, ok, status, "" if ok else text[:160]
    except urllib.error.HTTPError as exc:
        return raw_conv_id, False, int(exc.code), f"HTTP {exc.code}"
    except Exception as exc:
        return raw_conv_id, False, 0, str(exc)[:160]


def batch_delete_conversations_http(
    conv_ids: list[str],
    *,
    cookie_header: str,
    authuser: str = "0",
    max_workers: int = 10,
    timeout_s: float = 15.0,
    expected_email: str | None = None,
    opener: Callable[[urllib.request.Request, float], tuple[int, str]] | None = None,
) -> dict[str, Any]:
    """Delete multiple Gemini conversations concurrently via pure HTTP `GzXR5e` (~1s for 15+ convs)."""
    t0 = time.perf_counter()
    deduped: list[str] = []
    seen: set[str] = set()
    for cid in conv_ids:
        c = str(cid or "").strip()
        if c and c not in seen:
            seen.add(c)
            deduped.append(c)

    if not deduped:
        return {
            "ok": True,
            "transport": "http_gzxr5e",
            "authuser": str(authuser or "0"),
            "elapsed_ms": 0,
            "deleted_ids": [],
            "failed_ids": [],
            "deleted_count": 0,
        }

    if not cookie_header.strip():
        return {
            "ok": False,
            "transport": "http_gzxr5e",
            "authuser": str(authuser or "0"),
            "elapsed_ms": int((time.perf_counter() - t0) * 1000),
            "deleted_ids": [],
            "failed_ids": deduped,
            "deleted_count": 0,
            "error": "missing_cookie_header",
        }

    sess = fetch_gemini_rpc_session(
        cookie_header,
        authuser=authuser,
        timeout_s=timeout_s,
        opener=opener,
    )
    if not sess.get("ok"):
        return {
            "ok": False,
            "transport": "http_gzxr5e",
            "authuser": sess.get("authuser", str(authuser or "0")),
            "elapsed_ms": int((time.perf_counter() - t0) * 1000),
            "deleted_ids": [],
            "failed_ids": deduped,
            "deleted_count": 0,
            "error": f"snlm0e_unavailable(status={sess.get('status')})",
        }

    sess_email = str(sess.get("email") or "").strip().lower()
    if expected_email and sess_email and expected_email.strip().lower() != sess_email:
        return {
            "ok": False,
            "transport": "http_gzxr5e",
            "authuser": sess["authuser"],
            "elapsed_ms": int((time.perf_counter() - t0) * 1000),
            "deleted_ids": [],
            "failed_ids": deduped,
            "deleted_count": 0,
            "error": "account_mismatch",
        }

    deleted_ids: list[str] = []
    failed_ids: list[str] = []
    errors: dict[str, str] = {}
    workers = max(1, min(int(max_workers), len(deduped), 16))
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        futs = [
            pool.submit(
                _delete_single_via_http,
                cid,
                cookie_header=cookie_header,
                rpc_prefix=str(sess["rpc_prefix"]),
                snlm0e=str(sess["snlm0e"]),
                bl=str(sess["bl"]),
                fsid=str(sess["fsid"]),
                timeout_s=timeout_s,
                opener=opener,
            )
            for cid in deduped
        ]
        for fut in futs:
            cid, ok, status, err = fut.result()
            if ok:
                deleted_ids.append(cid)
            else:
                failed_ids.append(cid)
                errors[cid] = err or f"status={status}"

    elapsed_ms = int((time.perf_counter() - t0) * 1000)
    return {
        "ok": len(failed_ids) == 0,
        "transport": "http_gzxr5e",
        "authuser": sess["authuser"],
        "elapsed_ms": elapsed_ms,
        "deleted_ids": deleted_ids,
        "failed_ids": failed_ids,
        "deleted_count": len(deleted_ids),
        "errors": errors if errors else None,
    }


__all__ = [
    "normalize_conv_id",
    "read_cookie_header_from_files",
    "fetch_gemini_rpc_session",
    "batch_delete_conversations_http",
]
