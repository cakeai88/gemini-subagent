"""gemini-subagent 路由层核心数据契约、异常与通道协议定义。"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any, Literal, Protocol, runtime_checkable

from .concurrency_guard import (
    AccountTopology,
    EffectiveConcurrencyCaps,
    SINGLE_ACCOUNT_MAX_CLOUD,
    SINGLE_ACCOUNT_MAX_DESKTOP,
    SINGLE_ACCOUNT_MAX_TOTAL,
    SINGLE_ACCOUNT_MIN_CLOUD_STAGGER_MS,
    SINGLE_ACCOUNT_MIN_DESKTOP_STAGGER_MS,
)


class ChannelType(str, Enum):
    CLOUD = "cloud"
    DESKTOP = "desktop"
    AUTO = "auto"


class LeaseMode(str, Enum):
    READ_SHARED = "read_shared"
    WRITE_EXCLUSIVE = "write_exclusive"
    DIR_EXCLUSIVE = "dir_exclusive"


class ConflictPolicy(str, Enum):
    FAIL_FAST = "fail_fast"
    WAVE_SCHEDULE = "wave_schedule"


class TaskStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    BLOCKED_CONFLICT = "blocked_conflict"


class HealthLevel(str, Enum):
    HEALTHY = "HEALTHY"
    DEGRADED = "DEGRADED"
    UNAVAILABLE = "UNAVAILABLE"


class SubagentError(Exception):
    """控制平面统一异常基类，携带稳定错误码。"""

    def __init__(
        self,
        error_code: str,
        message: str,
        *,
        hint: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.message = message
        self.hint = hint
        self.details = details or {}


class LeasePathEscapeError(SubagentError):
    """文件租约路径越界异常。"""

    def __init__(self, path: str, repo_root: str) -> None:
        super().__init__(
            "ERR_LEASE_PATH_ESCAPE",
            f"租约路径越出仓库根目录边界: {path}",
            details={"path": path, "repo_root": repo_root},
        )


class LeaseConflictError(SubagentError):
    """文件租约互斥冲突异常。"""

    def __init__(self, conflicts: list[LeaseConflict]) -> None:
        super().__init__(
            "ERR_LEASE_CONFLICT",
            f"检测到 {len(conflicts)} 项文件租约冲突",
            details={"conflicts": [c.to_dict() for c in conflicts]},
        )
        self.conflicts = conflicts


class ChannelUnavailableError(SubagentError):
    """目标通道不可用且禁止降级异常。"""

    def __init__(
        self,
        channel: str,
        reason: str,
        hint: str | None = None,
        error_code: str | None = None,
    ) -> None:
        code = error_code or (
            "ERR_DESKTOP_UNAVAILABLE"
            if channel == "desktop"
            else "ERR_CLOUD_UNAVAILABLE"
        )
        default_hint = "请运行 `gemini-subagent doctor --deep` 检查通道状态并修复。"
        super().__init__(
            code,
            f"{channel} 通道不可用: {reason}",
            hint=hint or default_hint,
            details={"channel": channel, "reason": reason},
        )


class TaskNotFoundError(SubagentError):
    """任务不存在异常。"""

    def __init__(self, task_id: str) -> None:
        super().__init__("ERR_TASK_NOT_FOUND", f"未找到任务: {task_id}", details={"task_id": task_id})


class TaskTimeoutError(SubagentError):
    """任务超时异常。"""

    def __init__(self, task_id: str, timeout_sec: float) -> None:
        super().__init__(
            "ERR_TASK_TIMEOUT",
            f"任务 {task_id} 执行超时 ({timeout_sec}s)",
            details={"task_id": task_id, "timeout_sec": timeout_sec},
        )


class TaskCancelledError(SubagentError):
    """任务被取消异常。"""

    def __init__(self, task_id: str) -> None:
        super().__init__("ERR_TASK_CANCELLED", f"任务 {task_id} 已取消", details={"task_id": task_id})


@dataclass(frozen=True, slots=True)
class FileLease:
    path: str
    mode: LeaseMode = LeaseMode.WRITE_EXCLUSIVE
    is_glob: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {"path": self.path, "mode": self.mode.value, "is_glob": self.is_glob}


@dataclass(slots=True)
class TaskSpec:
    task_id: str
    prompt: str
    channel: ChannelType = ChannelType.AUTO
    model: str | None = None
    workdir: str | None = None
    leases: list[FileLease] = field(default_factory=list)
    requires_local_fs: bool = False
    requires_shell_exec: bool = False
    requires_web_search: bool = False
    timeout_sec: float = 300.0
    conversation_id: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class RoutingDecision:
    selected_channel: Literal["cloud", "desktop"]
    rule_id: str
    confidence: float
    reasons: tuple[str, ...]
    fallback_applied: bool = False
    fallback_from: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "selected_channel": self.selected_channel,
            "rule_id": self.rule_id,
            "confidence": self.confidence,
            "reasons": list(self.reasons),
            "fallback_applied": self.fallback_applied,
            "fallback_from": self.fallback_from,
        }


@dataclass(slots=True)
class FanoutRequest:
    tasks: list[TaskSpec]
    max_cloud_concurrency: int = SINGLE_ACCOUNT_MAX_CLOUD
    max_desktop_concurrency: int = SINGLE_ACCOUNT_MAX_DESKTOP
    max_total_concurrency: int | None = SINGLE_ACCOUNT_MAX_TOTAL
    account_topology: AccountTopology = AccountTopology.SINGLE_ACCOUNT
    cloud_account_hash: str = ""
    desktop_account_hash: str = ""
    strict_dual_verify: bool = True
    enforce_min_stagger: bool = False
    cloud_stagger_ms: int = SINGLE_ACCOUNT_MIN_CLOUD_STAGGER_MS
    desktop_stagger_ms: int = SINGLE_ACCOUNT_MIN_DESKTOP_STAGGER_MS
    conflict_policy: ConflictPolicy = ConflictPolicy.FAIL_FAST
    repo_root: str = "."
    fail_fast_on_error: bool = False


@dataclass(slots=True)
class LeaseConflict:
    task_a: str
    task_b: str
    path_a: str
    path_b: str
    mode_a: LeaseMode
    mode_b: LeaseMode
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_a": self.task_a,
            "task_b": self.task_b,
            "path_a": self.path_a,
            "path_b": self.path_b,
            "mode_a": self.mode_a.value,
            "mode_b": self.mode_b.value,
            "reason": self.reason,
        }


@dataclass(slots=True)
class FanoutWave:
    wave_index: int
    cloud_tasks: list[TaskSpec] = field(default_factory=list)
    desktop_tasks: list[TaskSpec] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "wave_index": self.wave_index,
            "cloud_task_ids": [t.task_id for t in self.cloud_tasks],
            "desktop_task_ids": [t.task_id for t in self.desktop_tasks],
        }


@dataclass(slots=True)
class UnifiedTaskResult:
    task_id: str
    channel: Literal["cloud", "desktop"]
    status: TaskStatus
    output_text: str = ""
    conversation_id: str | None = None
    routing: RoutingDecision | None = None
    elapsed_ms: float = 0.0
    error_code: str | None = None
    error_message: str | None = None
    artifacts: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.status == TaskStatus.SUCCEEDED,
            "task_id": self.task_id,
            "channel": self.channel,
            "status": self.status.value,
            "output_text": self.output_text,
            "conversation_id": self.conversation_id,
            "routing": self.routing.to_dict() if self.routing else None,
            "elapsed_ms": round(self.elapsed_ms, 3),
            "error_code": self.error_code,
            "error_message": self.error_message,
            "artifacts": list(self.artifacts),
        }


@dataclass(slots=True)
class FanoutResult:
    ok: bool
    waves: list[FanoutWave] = field(default_factory=list)
    results: list[UnifiedTaskResult] = field(default_factory=list)
    conflicts: list[LeaseConflict] = field(default_factory=list)
    wall_time_ms: float = 0.0
    error_code: str | None = None
    error_message: str | None = None
    effective_caps: EffectiveConcurrencyCaps | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "error_code": self.error_code,
            "error_message": self.error_message,
            "waves": [w.to_dict() for w in self.waves],
            "results": [r.to_dict() for r in self.results],
            "conflicts": [c.to_dict() for c in self.conflicts],
            "wall_time_ms": round(self.wall_time_ms, 3),
            "effective_caps": self.effective_caps.to_dict() if self.effective_caps else None,
        }


@dataclass(slots=True)
class PipelineRequest:
    objective: str
    repo_root: str
    target_paths: list[str]
    test_command: str = "pytest -q"
    audit_prompt_extra: str = ""
    max_repair_rounds: int = 2
    cloud_model: str | None = None
    desktop_model: str | None = None
    require_clean_git: bool = True


@dataclass(slots=True)
class PipelineResult:
    pipeline_id: str
    status: Literal["passed", "failed_stage1", "failed_stage2", "failed_stage3"]
    stage1_blueprint: UnifiedTaskResult | None = None
    stage2_execution: list[UnifiedTaskResult] = field(default_factory=list)
    stage3_verification: dict[str, Any] = field(default_factory=dict)
    repair_rounds_used: int = 0
    total_elapsed_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.status == "passed",
            "error_code": None if self.status == "passed" else f"ERR_{self.status.upper()}",
            "pipeline_id": self.pipeline_id,
            "status": self.status,
            "stage1_blueprint": self.stage1_blueprint.to_dict() if self.stage1_blueprint else None,
            "stage2_execution": [r.to_dict() for r in self.stage2_execution],
            "stage3_verification": dict(self.stage3_verification),
            "repair_rounds_used": self.repair_rounds_used,
            "total_elapsed_ms": round(self.total_elapsed_ms, 3),
        }


@dataclass(slots=True)
class ChannelHealth:
    channel: Literal["cloud", "desktop"]
    status: HealthLevel = HealthLevel.HEALTHY
    active_tasks: int = 0
    max_concurrency: int = 4
    p95_latency_ms: float = 100.0
    consecutive_failures: int = 0
    reason: str = ""
    metrics: dict[str, Any] = field(default_factory=dict)

    @property
    def active_ratio(self) -> float:
        if self.max_concurrency <= 0:
            return 1.0
        return min(1.0, max(0.0, self.active_tasks / float(self.max_concurrency)))

    def to_dict(self) -> dict[str, Any]:
        return {
            "channel": self.channel,
            "status": self.status.value,
            "active_tasks": self.active_tasks,
            "max_concurrency": self.max_concurrency,
            "p95_latency_ms": round(self.p95_latency_ms, 3),
            "consecutive_failures": self.consecutive_failures,
            "reason": self.reason,
            "metrics": dict(self.metrics),
        }


@dataclass(slots=True)
class ChannelHealthSnapshot:
    cloud: ChannelHealth = field(default_factory=lambda: ChannelHealth(channel="cloud"))
    desktop: ChannelHealth = field(default_factory=lambda: ChannelHealth(channel="desktop"))
    cloud_conversation_ids: set[str] = field(default_factory=set)

    def to_dict(self) -> dict[str, Any]:
        return {
            "cloud": self.cloud.to_dict(),
            "desktop": self.desktop.to_dict(),
        }


@dataclass(slots=True)
class DoctorCheckItem:
    component: str
    status: Literal["OK", "DEGRADED", "CRITICAL"]
    message: str
    metrics: dict[str, Any] = field(default_factory=dict)
    remediation: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class DoctorReport:
    overall_status: Literal["HEALTHY", "DEGRADED", "CRITICAL"]
    checks: list[DoctorCheckItem] = field(default_factory=list)
    remediations: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.overall_status == "HEALTHY",
            "error_code": None if self.overall_status != "CRITICAL" else "ERR_DOCTOR_CRITICAL",
            "overall_status": self.overall_status,
            "checks": [c.to_dict() for c in self.checks],
            "remediations": list(self.remediations),
        }


@runtime_checkable
class CloudAdapter(Protocol):
    """Cloud 通道抽象适配器协议。"""

    def dispatch(self, task: TaskSpec) -> UnifiedTaskResult: ...

    def auth_status(self) -> dict[str, Any]: ...

    def task_start(
        self,
        prompt: str,
        *,
        model: str | None = None,
        files: list[str] | None = None,
        conversation_id: str | None = None,
    ) -> dict[str, Any]: ...

    def task_status(self, task_id: str) -> dict[str, Any]: ...

    def task_reply(
        self,
        conversation_id: str,
        prompt: str,
        *,
        model: str | None = None,
        files: list[str] | None = None,
    ) -> dict[str, Any]: ...

    def task_cancel(self, task_id: str) -> dict[str, Any]: ...

    def list_conversations(
        self,
        *,
        limit: int = 20,
        cursor: str | None = None,
    ) -> dict[str, Any]: ...

    def read_conversation(self, conversation_id: str) -> dict[str, Any]: ...

    def health_probe(self, *, deep: bool = False) -> ChannelHealth: ...


@runtime_checkable
class DesktopAdapter(Protocol):
    """Desktop 通道抽象适配器协议。"""

    def dispatch(self, task: TaskSpec) -> UnifiedTaskResult: ...

    def followup(
        self,
        task_id: str,
        prompt: str,
        *,
        session_id: str | None = None,
        wait: bool = True,
    ) -> dict[str, Any]: ...

    def batch_status(self, task_ids: list[str]) -> dict[str, dict[str, Any]]: ...

    def health_probe(self, *, deep: bool = False) -> ChannelHealth: ...


@runtime_checkable
class HostVerifier(Protocol):
    """宿主终验执行器协议（Git 检查、单测与隐私门禁）。"""

    def check_clean_git(self, repo_root: str) -> tuple[bool, str]: ...

    def get_head_sha(self, repo_root: str) -> str: ...

    def run_tests(self, repo_root: str, test_command: str) -> dict[str, Any]: ...

    def run_hygiene_check(self, repo_root: str) -> dict[str, Any]: ...

    def git_diff_summary(self, repo_root: str) -> str: ...


CloudChannelPort = CloudAdapter
DesktopChannelPort = DesktopAdapter
HostVerifierPort = HostVerifier
