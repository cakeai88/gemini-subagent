"""单入口统一 MCP 服务器，暴露 4 个 subagent_* 工具与 10 个双上游无损兼容别名。"""

from __future__ import annotations

from gemini_subagent import __version__

import contextlib
import json
import sys
import uuid
from dataclasses import dataclass
from typing import Any, Callable, TextIO

from .concurrency_guard import (
    AccountTopology,
    SINGLE_ACCOUNT_MAX_CLOUD,
    SINGLE_ACCOUNT_MAX_DESKTOP,
    SINGLE_ACCOUNT_MAX_TOTAL,
    SINGLE_ACCOUNT_MIN_CLOUD_STAGGER_MS,
    SINGLE_ACCOUNT_MIN_DESKTOP_STAGGER_MS,
    default_account_topology_from_env,
)
from .doctor import SubagentDoctor
from .fanout import FanoutEngine
from .models import (
    ChannelType,
    ChannelUnavailableError,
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


@dataclass(frozen=True, slots=True)
class ToolDefinition:
    name: str
    category: str
    description: str
    input_schema: dict[str, Any]
    handler: Callable[[dict[str, Any]], dict[str, Any]]

    def to_mcp_schema(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "inputSchema": self.input_schema,
        }


def _parse_leases(raw_leases: Any) -> list[FileLease]:
    if not isinstance(raw_leases, list):
        return []
    leases: list[FileLease] = []
    for item in raw_leases:
        if isinstance(item, dict) and item.get("path"):
            mode_val = str(item.get("mode", LeaseMode.WRITE_EXCLUSIVE.value))
            try:
                mode = LeaseMode(mode_val)
            except ValueError:
                mode = LeaseMode.WRITE_EXCLUSIVE
            leases.append(
                FileLease(
                    path=str(item["path"]),
                    mode=mode,
                    is_glob=bool(item.get("is_glob", False)),
                )
            )
        elif isinstance(item, str) and item.strip():
            leases.append(FileLease(path=item.strip(), mode=LeaseMode.WRITE_EXCLUSIVE))
    return leases


def _parse_task_spec(raw: dict[str, Any], default_channel: ChannelType = ChannelType.AUTO) -> TaskSpec:
    ch_str = str(raw.get("channel", default_channel.value)).lower()
    try:
        channel = ChannelType(ch_str)
    except ValueError:
        channel = default_channel
    return TaskSpec(
        task_id=str(raw.get("task_id") or f"task_{uuid.uuid4().hex[:8]}"),
        prompt=str(raw.get("prompt", "")),
        channel=channel,
        model=raw.get("model"),
        workdir=raw.get("workdir"),
        leases=_parse_leases(raw.get("leases")),
        requires_local_fs=bool(raw.get("requires_local_fs", False)),
        requires_shell_exec=bool(raw.get("requires_shell_exec", False)),
        requires_web_search=bool(raw.get("requires_web_search", False)),
        timeout_sec=float(raw.get("timeout_sec", 300.0)),
        conversation_id=raw.get("conversation_id"),
        metadata=dict(raw.get("metadata") or {}),
    )


class UnifiedMCPServer:
    """统一 MCP 服务器：单进程注册 4 个 subagent_* 工具、7 个 agx_* 与 3 个 desktop_* 兼容工具。"""

    def __init__(
        self,
        router: SubagentRouter,
        *,
        fanout_engine: FanoutEngine | None = None,
        pipeline: SynergyPipeline | None = None,
        doctor: SubagentDoctor | None = None,
        compat_only: str = "all",
        repo_root: str = ".",
    ) -> None:
        self.router = router
        self.fanout_engine = fanout_engine or FanoutEngine(router)
        self.pipeline = pipeline or SynergyPipeline(router, self.fanout_engine)
        self.doctor = doctor or SubagentDoctor(router, repo_root=repo_root)
        self.compat_only = compat_only
        self._tools: dict[str, ToolDefinition] = {}
        self._register_all_tools()

    def _register(self, tool: ToolDefinition) -> None:
        if tool.name in self._tools:
            raise ValueError(f"重复注册 MCP 工具: {tool.name}")
        self._tools[tool.name] = tool

    def _register_all_tools(self) -> None:
        # 4 个新一代统一工具
        self._register(
            ToolDefinition(
                name="subagent_dispatch",
                category="subagent",
                description="自动分流单任务至 Cloud 或 Desktop 通道并返回路由决策轨迹。",
                input_schema={
                    "type": "object",
                    "properties": {
                        "task_id": {"type": "string"},
                        "prompt": {"type": "string"},
                        "channel": {"type": "string", "enum": ["auto", "cloud", "desktop"]},
                        "model": {"type": "string"},
                        "workdir": {"type": "string"},
                        "leases": {"type": "array"},
                        "requires_local_fs": {"type": "boolean"},
                        "requires_shell_exec": {"type": "boolean"},
                        "requires_web_search": {"type": "boolean"},
                        "timeout_sec": {"type": "number"},
                        "conversation_id": {"type": "string"},
                        "metadata": {"type": "object"},
                    },
                    "required": ["prompt"],
                },
                handler=self._handle_subagent_dispatch,
            )
        )
        self._register(
            ToolDefinition(
                name="subagent_fanout",
                category="subagent",
                description="双通道并发扇出（默认 single_account 安全模式：Cloud+Desktop 合计 <= 3，单通道 <= 2；仅双账号隔离显式开启 dual_account 时放开至 4+4），强制经过前缀树租约冲突校验与风控退避。",
                input_schema={
                    "type": "object",
                    "properties": {
                        "tasks": {"type": "array"},
                        "account_topology": {
                            "type": "string",
                            "enum": ["single_account", "dual_account"],
                            "default": "single_account",
                        },
                        "max_total_concurrency": {"type": "integer", "default": SINGLE_ACCOUNT_MAX_TOTAL},
                        "max_cloud_concurrency": {"type": "integer", "default": SINGLE_ACCOUNT_MAX_CLOUD},
                        "max_desktop_concurrency": {"type": "integer", "default": SINGLE_ACCOUNT_MAX_DESKTOP},
                        "cloud_stagger_ms": {"type": "integer", "default": SINGLE_ACCOUNT_MIN_CLOUD_STAGGER_MS},
                        "desktop_stagger_ms": {"type": "integer", "default": SINGLE_ACCOUNT_MIN_DESKTOP_STAGGER_MS},
                        "cloud_account_hash": {"type": "string", "default": ""},
                        "desktop_account_hash": {"type": "string", "default": ""},
                        "conflict_policy": {
                            "type": "string",
                            "enum": ["fail_fast", "wave_schedule"],
                            "default": "fail_fast",
                        },
                        "repo_root": {"type": "string", "default": "."},
                        "fail_fast_on_error": {"type": "boolean", "default": False},
                    },
                    "required": ["tasks"],
                },
                handler=self._handle_subagent_fanout,
            )
        )
        self._register(
            ToolDefinition(
                name="subagent_pipeline",
                category="subagent",
                description="三阶段自动联觉流水线：Cloud 蓝图 -> Desktop 编码单测 -> 宿主终验与自愈。",
                input_schema={
                    "type": "object",
                    "properties": {
                        "objective": {"type": "string"},
                        "repo_root": {"type": "string"},
                        "target_paths": {"type": "array", "items": {"type": "string"}},
                        "test_command": {"type": "string", "default": "pytest -q"},
                        "audit_prompt_extra": {"type": "string", "default": ""},
                        "max_repair_rounds": {"type": "integer", "default": 2},
                        "cloud_model": {"type": "string"},
                        "desktop_model": {"type": "string"},
                        "require_clean_git": {"type": "boolean", "default": True},
                    },
                    "required": ["objective", "repo_root", "target_paths"],
                },
                handler=self._handle_subagent_pipeline,
            )
        )
        self._register(
            ToolDefinition(
                name="subagent_doctor",
                category="subagent",
                description="全栈双通道健康诊断，检查 Auth、连接池、UDS Daemon、kqueue 与 Git 洁净度。",
                input_schema={
                    "type": "object",
                    "properties": {
                        "deep_check": {"type": "boolean", "default": False},
                    },
                },
                handler=self._handle_subagent_doctor,
            )
        )

        if self.compat_only == "none":
            return

        # 7 个 Cloud 兼容工具 (agx_*)
        self._register(
            ToolDefinition(
                name="agx_auth_status",
                category="agx_compat",
                description="兼容上游 agx：查询 Cloud 认证状态与剩余 TTL。",
                input_schema={"type": "object", "properties": {}},
                handler=self._handle_agx_auth_status,
            )
        )
        self._register(
            ToolDefinition(
                name="agx_task_start",
                category="agx_compat",
                description="兼容上游 agx：提交异步 Cloud 任务。",
                input_schema={
                    "type": "object",
                    "properties": {
                        "prompt": {"type": "string"},
                        "model": {"type": "string"},
                        "files": {"type": "array", "items": {"type": "string"}},
                        "conversation_id": {"type": "string"},
                    },
                    "required": ["prompt"],
                },
                handler=self._handle_agx_task_start,
            )
        )
        self._register(
            ToolDefinition(
                name="agx_task_status",
                category="agx_compat",
                description="兼容上游 agx：查询 Cloud 任务状态与输出。",
                input_schema={
                    "type": "object",
                    "properties": {"task_id": {"type": "string"}},
                    "required": ["task_id"],
                },
                handler=self._handle_agx_task_status,
            )
        )
        self._register(
            ToolDefinition(
                name="agx_task_reply",
                category="agx_compat",
                description="兼容上游 agx：在指定云端会话中续写多轮对话。",
                input_schema={
                    "type": "object",
                    "properties": {
                        "conversation_id": {"type": "string"},
                        "prompt": {"type": "string"},
                        "model": {"type": "string"},
                        "files": {"type": "array", "items": {"type": "string"}},
                    },
                    "required": ["conversation_id", "prompt"],
                },
                handler=self._handle_agx_task_reply,
            )
        )
        self._register(
            ToolDefinition(
                name="agx_task_cancel",
                category="agx_compat",
                description="兼容上游 agx：协作取消运行中的 Cloud 任务。",
                input_schema={
                    "type": "object",
                    "properties": {"task_id": {"type": "string"}},
                    "required": ["task_id"],
                },
                handler=self._handle_agx_task_cancel,
            )
        )
        self._register(
            ToolDefinition(
                name="agx_conversations_list",
                category="agx_compat",
                description="兼容上游 agx：分页列出云端会话摘要。",
                input_schema={
                    "type": "object",
                    "properties": {
                        "limit": {"type": "integer", "default": 20},
                        "cursor": {"type": "string"},
                    },
                },
                handler=self._handle_agx_conversations_list,
            )
        )
        self._register(
            ToolDefinition(
                name="agx_conversation_read",
                category="agx_compat",
                description="兼容上游 agx：读取指定云端会话完整消息历史。",
                input_schema={
                    "type": "object",
                    "properties": {"conversation_id": {"type": "string"}},
                    "required": ["conversation_id"],
                },
                handler=self._handle_agx_conversation_read,
            )
        )

        # 3 个 Desktop 兼容工具 (desktop_*)
        self._register(
            ToolDefinition(
                name="desktop_dispatch",
                category="desktop_compat",
                description="兼容上游 geminidock：向本机桌面通道派发任务。",
                input_schema={
                    "type": "object",
                    "properties": {
                        "prompt": {"type": "string"},
                        "workdir": {"type": "string"},
                        "wait": {"type": "boolean", "default": True},
                        "task_id": {"type": "string"},
                    },
                    "required": ["prompt"],
                },
                handler=self._handle_desktop_dispatch,
            )
        )
        self._register(
            ToolDefinition(
                name="desktop_followup",
                category="desktop_compat",
                description="兼容上游 geminidock：在既有桌面会话中续写追问。",
                input_schema={
                    "type": "object",
                    "properties": {
                        "task_id": {"type": "string"},
                        "session_id": {"type": "string"},
                        "prompt": {"type": "string"},
                        "wait": {"type": "boolean", "default": True},
                    },
                    "required": ["prompt"],
                },
                handler=self._handle_desktop_followup,
            )
        )
        self._register(
            ToolDefinition(
                name="desktop_status",
                category="desktop_compat",
                description="兼容上游 geminidock：通过 UDS batch-status 查询单条或批量桌面任务状态。",
                input_schema={
                    "type": "object",
                    "properties": {
                        "task_id": {"type": "string"},
                        "task_ids": {"type": "array", "items": {"type": "string"}},
                    },
                },
                handler=self._handle_desktop_status,
            )
        )

    def list_tools(self) -> list[dict[str, Any]]:
        return [tool.to_mcp_schema() for tool in self._tools.values()]

    def tool_names(self) -> list[str]:
        return list(self._tools.keys())

    def call_tool_dict(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        tool = self._tools.get(name)
        if tool is None:
            return {
                "ok": False,
                "error_code": "ERR_UNKNOWN_TOOL",
                "error_message": f"未知 MCP 工具: {name}",
            }
        try:
            payload = tool.handler(arguments or {})
            payload.setdefault("ok", True)
            payload.setdefault("error_code", None)
            return payload
        except SubagentError as exc:
            resp: dict[str, Any] = {
                "ok": False,
                "error_code": exc.error_code,
                "error_message": exc.message,
            }
            if exc.hint:
                resp["hint"] = exc.hint
            if exc.details:
                resp["details"] = exc.details
            return resp
        except Exception as exc:
            return {
                "ok": False,
                "error_code": "ERR_INTERNAL",
                "error_message": str(exc),
            }

    def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> str:
        """执行工具调用并返回结构化 JSON 字符串（顶层必含 ok 与 error_code）。"""
        return json.dumps(self.call_tool_dict(name, arguments), ensure_ascii=False)

    # ---------- 新一代 subagent_* 处理器 ----------

    def _handle_subagent_dispatch(self, args: dict[str, Any]) -> dict[str, Any]:
        task = _parse_task_spec(args, default_channel=ChannelType.AUTO)
        res = self.router.dispatch(task)
        return res.to_dict()

    def _handle_subagent_fanout(self, args: dict[str, Any]) -> dict[str, Any]:
        raw_tasks = args.get("tasks") or []
        tasks = [_parse_task_spec(item) for item in raw_tasks if isinstance(item, dict)]
        policy_str = str(args.get("conflict_policy", ConflictPolicy.FAIL_FAST.value))
        try:
            policy = ConflictPolicy(policy_str)
        except ValueError:
            policy = ConflictPolicy.FAIL_FAST
        topo_raw = args.get("account_topology")
        try:
            topology = AccountTopology(str(topo_raw)) if topo_raw else default_account_topology_from_env()
        except ValueError:
            topology = AccountTopology.SINGLE_ACCOUNT
        req = FanoutRequest(
            tasks=tasks,
            account_topology=topology,
            max_total_concurrency=(
                int(args["max_total_concurrency"])
                if args.get("max_total_concurrency") is not None
                else None
            ),
            max_cloud_concurrency=int(args.get("max_cloud_concurrency", SINGLE_ACCOUNT_MAX_CLOUD)),
            max_desktop_concurrency=int(args.get("max_desktop_concurrency", SINGLE_ACCOUNT_MAX_DESKTOP)),
            cloud_stagger_ms=int(args.get("cloud_stagger_ms", SINGLE_ACCOUNT_MIN_CLOUD_STAGGER_MS)),
            desktop_stagger_ms=int(args.get("desktop_stagger_ms", SINGLE_ACCOUNT_MIN_DESKTOP_STAGGER_MS)),
            cloud_account_hash=str(args.get("cloud_account_hash", "")),
            desktop_account_hash=str(args.get("desktop_account_hash", "")),
            enforce_min_stagger=bool(args.get("enforce_min_stagger", False)),
            conflict_policy=policy,
            repo_root=str(args.get("repo_root", ".")),
            fail_fast_on_error=bool(args.get("fail_fast_on_error", False)),
        )
        return self.fanout_engine.run(req).to_dict()

    def _handle_subagent_pipeline(self, args: dict[str, Any]) -> dict[str, Any]:
        req = PipelineRequest(
            objective=str(args["objective"]),
            repo_root=str(args["repo_root"]),
            target_paths=[str(p) for p in (args.get("target_paths") or [])],
            test_command=str(args.get("test_command", "pytest -q")),
            audit_prompt_extra=str(args.get("audit_prompt_extra", "")),
            max_repair_rounds=int(args.get("max_repair_rounds", 2)),
            cloud_model=args.get("cloud_model"),
            desktop_model=args.get("desktop_model"),
            require_clean_git=bool(args.get("require_clean_git", True)),
        )
        return self.pipeline.run(req).to_dict()

    def _handle_subagent_doctor(self, args: dict[str, Any]) -> dict[str, Any]:
        report = self.doctor.run(deep_check=bool(args.get("deep_check", False)))
        return report.to_dict()

    # ---------- agx_* Cloud 兼容处理器 ----------

    def _require_cloud(self) -> Any:
        adapter = self.router.cloud_adapter
        if adapter is None:
            raise ChannelUnavailableError("cloud", "Cloud 适配器未就绪")
        return adapter

    def _handle_agx_auth_status(self, _args: dict[str, Any]) -> dict[str, Any]:
        res = dict(self._require_cloud().auth_status())
        res.setdefault("authenticated", False)
        res.setdefault("ttl_sec", 0)
        res["ok"] = True
        res["error_code"] = None
        return res

    def _handle_agx_task_start(self, args: dict[str, Any]) -> dict[str, Any]:
        res = dict(
            self._require_cloud().task_start(
                str(args["prompt"]),
                model=args.get("model"),
                files=args.get("files"),
                conversation_id=args.get("conversation_id"),
            )
        )
        res.setdefault("status", "running")
        if res.get("conversation_id"):
            self.router.cloud_conversation_ids.add(str(res["conversation_id"]))
        res["ok"] = True
        res["error_code"] = None
        return res

    def _handle_agx_task_status(self, args: dict[str, Any]) -> dict[str, Any]:
        res = dict(self._require_cloud().task_status(str(args["task_id"])))
        res["ok"] = True
        res["error_code"] = None
        return res

    def _handle_agx_task_reply(self, args: dict[str, Any]) -> dict[str, Any]:
        conv_id = str(args["conversation_id"])
        res = dict(
            self._require_cloud().task_reply(
                conv_id,
                str(args["prompt"]),
                model=args.get("model"),
                files=args.get("files"),
            )
        )
        self.router.cloud_conversation_ids.add(conv_id)
        res["ok"] = True
        res["error_code"] = None
        return res

    def _handle_agx_task_cancel(self, args: dict[str, Any]) -> dict[str, Any]:
        res = dict(self._require_cloud().task_cancel(str(args["task_id"])))
        res.setdefault("cancelled", False)
        res["ok"] = True
        res["error_code"] = None
        return res

    def _handle_agx_conversations_list(self, args: dict[str, Any]) -> dict[str, Any]:
        res = dict(
            self._require_cloud().list_conversations(
                limit=int(args.get("limit", 20)),
                cursor=args.get("cursor"),
            )
        )
        res.setdefault("conversations", [])
        res["ok"] = True
        res["error_code"] = None
        return res

    def _handle_agx_conversation_read(self, args: dict[str, Any]) -> dict[str, Any]:
        res = dict(self._require_cloud().read_conversation(str(args["conversation_id"])))
        res.setdefault("messages", [])
        res["ok"] = True
        res["error_code"] = None
        return res

    # ---------- desktop_* Desktop 兼容处理器 ----------

    def _require_desktop(self) -> Any:
        adapter = self.router.desktop_adapter
        if adapter is None:
            raise ChannelUnavailableError("desktop", "Desktop 适配器未就绪")
        return adapter

    def _handle_desktop_dispatch(self, args: dict[str, Any]) -> dict[str, Any]:
        task = TaskSpec(
            task_id=str(args.get("task_id") or f"desk_{uuid.uuid4().hex[:8]}"),
            prompt=str(args["prompt"]),
            channel=ChannelType.DESKTOP,
            workdir=args.get("workdir"),
            requires_local_fs=True,
            metadata={"wait": bool(args.get("wait", True))},
        )
        res = self.router.dispatch(task)
        return {
            "ok": res.status.value == "succeeded",
            "error_code": res.error_code,
            "task_id": res.task_id,
            "status": res.status.value,
            "output_text": res.output_text,
            "elapsed_ms": round(res.elapsed_ms, 3),
        }

    def _handle_desktop_followup(self, args: dict[str, Any]) -> dict[str, Any]:
        target_id = str(args.get("task_id") or args.get("session_id") or "")
        if not target_id:
            raise SubagentError("ERR_INVALID_ARGUMENT", "desktop_followup 需要提供 task_id 或 session_id")
        res = dict(
            self._require_desktop().followup(
                target_id,
                str(args["prompt"]),
                session_id=args.get("session_id"),
                wait=bool(args.get("wait", True)),
            )
        )
        res["ok"] = True
        res["error_code"] = None
        return res

    def _handle_desktop_status(self, args: dict[str, Any]) -> dict[str, Any]:
        adapter = self._require_desktop()
        raw_ids = args.get("task_ids")
        single_id = args.get("task_id")

        if isinstance(raw_ids, list):
            ids = [str(x) for x in raw_ids]
            batch = adapter.batch_status(ids)
            return {
                "ok": True,
                "error_code": None,
                "mode": "batch",
                "tasks": batch,
            }
        if single_id:
            tid = str(single_id)
            batch = adapter.batch_status([tid])
            entry = batch.get(tid)
            if entry is None:
                raise SubagentError("ERR_TASK_NOT_FOUND", f"未找到桌面任务: {tid}")
            return {
                "ok": True,
                "error_code": None,
                "mode": "single",
                "task_id": tid,
                **entry,
            }
        raise SubagentError("ERR_INVALID_ARGUMENT", "desktop_status 需要提供 task_id 或 task_ids")

    # ---------- JSON-RPC 2.0 stdio 传输层 ----------

    def handle_jsonrpc_message(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        """处理单条 MCP JSON-RPC 2.0 请求消息。"""
        req_id = msg.get("id")
        method = msg.get("method")
        params = msg.get("params") or {}

        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": "2024-11-05",
                    "serverInfo": {"name": "gemini-subagent", "version": __version__},
                    "capabilities": {"tools": {}},
                },
            }
        if method == "notifications/initialized":
            return None
        if method == "tools/list":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"tools": self.list_tools()},
            }
        if method == "tools/call":
            tool_name = str(params.get("name", ""))
            tool_args = params.get("arguments") or {}
            text = self.call_tool(tool_name, tool_args)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": text}],
                },
            }
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }

    def serve_stdio(
        self,
        *,
        stdin: TextIO | None = None,
        stdout: TextIO | None = None,
    ) -> None:
        """以标准输入输出 JSON-RPC 行协议运行 MCP 服务（重定向内部 stdout 噪音至 stderr）。"""
        proto_in = stdin if stdin is not None else sys.stdin
        proto_out = stdout if stdout is not None else sys.stdout
        with contextlib.redirect_stdout(sys.stderr):
            for line in proto_in:
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    msg = json.loads(stripped)
                except json.JSONDecodeError:
                    continue
                resp = self.handle_jsonrpc_message(msg)
                if resp is not None:
                    proto_out.write(json.dumps(resp, ensure_ascii=False) + "\n")
                    proto_out.flush()


MCPServer = UnifiedMCPServer
