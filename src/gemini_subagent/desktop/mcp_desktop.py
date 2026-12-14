#!/usr/bin/env python3
"""Minimal stdio MCP server for gemini-app-run (zero third-party dependencies, Python 3.9+)."""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
_DEFAULT_BIN = SCRIPT_DIR / "gemini-app-run"
CLI_BIN = Path(os.environ.get("GEMINI_APP_RUN_BIN") or (str(_DEFAULT_BIN) if _DEFAULT_BIN.exists() else (shutil.which("gemini-app-run") or str(_DEFAULT_BIN))))
STATE_DIR = Path(
    os.environ.get("GEMINI_APP_RUN_STATE_DIR", str(Path(tempfile.gettempdir()) / "gemini-app-run-state"))
)


def _install_sigpipe_immunity() -> None:
    if hasattr(signal, "SIGPIPE"):
        try:
            signal.signal(signal.SIGPIPE, signal.SIG_IGN)
        except (OSError, ValueError):
            pass


def _cli_cmd_prefix() -> list[str]:
    if CLI_BIN.exists():
        return [str(CLI_BIN)]
    runner_py = SCRIPT_DIR / "runner.py"
    if runner_py.exists():
        return [sys.executable, str(runner_py)]
    return [str(CLI_BIN)]

_STANDARD_PATHS = [
    "/opt/homebrew/bin",
    "/opt/homebrew/sbin",
    "/usr/local/bin",
    str(Path.home() / ".local" / "bin"),
    "/usr/bin",
    "/bin",
    "/usr/sbin",
    "/sbin",
]


def _subprocess_env() -> dict[str, str]:
    env = os.environ.copy()
    cur = [p for p in env.get("PATH", "").split(":") if p]
    for p in _STANDARD_PATHS:
        if p not in cur:
            cur.append(p)
    env["PATH"] = ":".join(cur)
    return env

SERVER_INFO = {"name": "gemini-app", "version": "1.1.0"}
PROTOCOL_VERSION = "2024-11-05"

TOOLS = [
    {
        "name": "dispatch",
        "description": "向本机 Gemini App 任务模式派发一件新任务并等待 result.md 完成。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "dir": {"type": "string", "description": "目标项目文件夹绝对路径"},
                "brief_text": {"type": "string", "description": "任务书正文内容"},
                "timeout": {"type": "number", "description": "超时时间（分钟），默认 15", "default": 15},
                "model": {"type": "string", "description": "目标模型（默认 Neon；可选 Neon / Hydrogen / Auto）", "default": "Neon"},
            },
            "required": ["dir", "brief_text"],
        },
    },
    {
        "name": "followup",
        "description": "在已有 Gemini App 对话（conv_id）中继续追问并等待结果。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "conv_id": {"type": "string", "description": "要追问的会话 ID"},
                "dir": {"type": "string", "description": "目标项目文件夹绝对路径"},
                "text": {"type": "string", "description": "追问内容"},
                "timeout": {"type": "number", "description": "超时时间（分钟），默认 15", "default": 15},
                "model": {"type": "string", "description": "可选目标模型（默认保持会话模型；可选 Neon / Hydrogen / Auto）", "default": ""},
            },
            "required": ["conv_id", "dir", "text"],
        },
    },
    {
        "name": "status",
        "description": "查看 gemini-app-run 当前在跑和最近的任务状态。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "all": {"type": "boolean", "description": "是否包含全部历史任务", "default": False},
            },
        },
    },
]


def _find_conv_id_for_result(result_path: str) -> str:
    tasks_dir = STATE_DIR / "tasks"
    if not tasks_dir.is_dir():
        return ""
    for path in sorted(tasks_dir.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if data.get("result_path") == result_path and data.get("conv_id"):
                return str(data["conv_id"])
        except Exception:
            continue
    return ""


def _run_dispatch(project_dir: str, brief_text: str, timeout: float, conv_id: str = "", model: str = "Neon") -> dict:
    with tempfile.NamedTemporaryFile("w", suffix=".md", prefix="mcp-brief-", delete=False, encoding="utf-8") as tf:
        tf.write(brief_text)
        brief_path = tf.name
    try:
        cmd = [*_cli_cmd_prefix(), "--dir", project_dir, "--brief", brief_path, "--timeout", str(timeout)]
        if model:
            cmd.extend(["--model", model])
        if conv_id:
            cmd.extend(["--conv-id", conv_id])
        proc = subprocess.run(cmd, capture_output=True, text=True, env=_subprocess_env())
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
            return {"isError": True, "content": [{"type": "text", "text": f"执行失败 (exit {proc.returncode}): {err}"}]}
        result_path = (proc.stdout or "").strip().splitlines()[-1] if (proc.stdout or "").strip() else ""
        result_text = ""
        if result_path and Path(result_path).is_file():
            result_text = Path(result_path).read_text(encoding="utf-8", errors="replace")
        found_cid = conv_id or (_find_conv_id_for_result(result_path) if result_path else "")
        payload = {
            "result_path": result_path,
            "conv_id": found_cid,
            "result": result_text,
        }
        return {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}]}
    finally:
        try:
            os.unlink(brief_path)
        except OSError:
            pass


def _run_status(show_all: bool = False) -> dict:
    cmd = [*_cli_cmd_prefix(), "status"]
    if show_all:
        cmd.append("--all")
    proc = subprocess.run(cmd, capture_output=True, text=True, env=_subprocess_env())
    text = (proc.stdout or proc.stderr or "").strip()
    return {
        "isError": proc.returncode != 0,
        "content": [{"type": "text", "text": text or f"exit {proc.returncode}"}],
    }


def handle_request(req: dict) -> dict | None:
    method = req.get("method")
    req_id = req.get("id")
    params = req.get("params") or {}

    if method == "notifications/initialized" or req_id is None:
        return None

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": SERVER_INFO,
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        name = params.get("name")
        args = params.get("arguments") or {}
        if name == "dispatch":
            res = _run_dispatch(args["dir"], args["brief_text"], float(args.get("timeout", 15)), model=str(args.get("model") or "Neon"))
        elif name == "followup":
            res = _run_dispatch(args["dir"], args["text"], float(args.get("timeout", 15)), conv_id=args["conv_id"], model=str(args.get("model") or ""))
        elif name == "status":
            res = _run_status(bool(args.get("all", False)))
        else:
            return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Unknown tool: {name}"}}
        return {"jsonrpc": "2.0", "id": req_id, "result": res}

    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}


def _safe_write_stdout(payload: dict) -> bool:
    try:
        sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
        sys.stdout.flush()
        return True
    except (BrokenPipeError, OSError):
        return False


def main() -> int:
    _install_sigpipe_immunity()
    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError as exc:
            resp = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {exc}"}}
            if not _safe_write_stdout(resp):
                return 0
            continue
        resp = handle_request(req)
        if resp is not None:
            if not _safe_write_stdout(resp):
                return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
