"""gemini-subagent 路由、兼容层、文件租约、4+4 并发扇出、三阶段流水线、微基准与隐私门禁端到端验收测试。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from gemini_subagent.router import (
    ChannelHealth,
    ChannelType,
    ChannelUnavailableError,
    ConflictPolicy,
    FanoutEngine,
    FanoutRequest,
    FileLease,
    HealthLevel,
    LeaseConflictDetector,
    LeaseMode,
    LeasePathEscapeError,
    SubagentDoctor,
    SubagentRouter,
    PipelineRequest,
    SynergyPipeline,
    TaskCancelledError,
    TaskNotFoundError,
    TaskSpec,
    TaskStatus,
    TaskTimeoutError,
    UnifiedMCPServer,
    UnifiedTaskResult,
)
from gemini_subagent.router.cli import main as cli_main

REPO_ROOT = Path(__file__).resolve().parents[1]
BENCH_SCRIPT = REPO_ROOT / "benchmarks" / "bench_100x.py"
HYGIENE_SCRIPT = REPO_ROOT / "scripts" / "release_hygiene_check.py"


class FakeCloudAdapter:
    """内存模拟 Cloud 通道适配器，支持并发观测、错峰时间戳与全量 agx 兼容接口。"""

    def __init__(self, *, work_sec: float = 0.0) -> None:
        self.work_sec = work_sec
        self.health = ChannelHealth(channel="cloud", status=HealthLevel.HEALTHY, p95_latency_ms=80.0)
        self.auth_info: dict[str, Any] = {"authenticated": True, "ttl_sec": 3600}
        self.tasks: dict[str, dict[str, Any]] = {}
        self.conversations: dict[str, list[dict[str, str]]] = {}
        self.dispatch_override: Any = None
        self._lock = threading.Lock()
        self.active = 0
        self.peak_active = 0
        self.start_times: list[float] = []
        self.dispatched_ids: list[str] = []

    def dispatch(self, task: TaskSpec) -> UnifiedTaskResult:
        with self._lock:
            self.active += 1
            self.peak_active = max(self.peak_active, self.active)
            self.start_times.append(time.monotonic())
            self.dispatched_ids.append(task.task_id)
        try:
            if self.work_sec > 0:
                time.sleep(self.work_sec)
            if callable(self.dispatch_override):
                return self.dispatch_override(task)
            conv_id = task.conversation_id or f"c_{task.task_id}"
            return UnifiedTaskResult(
                task_id=task.task_id,
                channel="cloud",
                status=TaskStatus.SUCCEEDED,
                output_text=f"cloud_ok:{task.task_id}",
                conversation_id=conv_id,
            )
        finally:
            with self._lock:
                self.active -= 1

    def auth_status(self) -> dict[str, Any]:
        return dict(self.auth_info)

    def task_start(
        self,
        prompt: str,
        *,
        model: str | None = None,
        files: list[str] | None = None,
        conversation_id: str | None = None,
    ) -> dict[str, Any]:
        tid = f"agx_t_{len(self.tasks) + 1}"
        cid = conversation_id or f"c_conv_{len(self.conversations) + 1}"
        self.tasks[tid] = {
            "task_id": tid,
            "status": "running",
            "output": f"cloud_reply:{prompt}",
            "conversation_id": cid,
            "model": model,
            "files": files or [],
        }
        self.conversations.setdefault(cid, []).append({"role": "user", "content": prompt})
        self.conversations[cid].append({"role": "assistant", "content": f"cloud_reply:{prompt}"})
        return {"task_id": tid, "status": "running", "conversation_id": cid}

    def task_status(self, task_id: str) -> dict[str, Any]:
        if task_id == "timeout_task":
            raise TaskTimeoutError(task_id, 30.0)
        if task_id == "cancelled_task":
            raise TaskCancelledError(task_id)
        if task_id not in self.tasks:
            raise TaskNotFoundError(task_id)
        entry = dict(self.tasks[task_id])
        entry["status"] = "succeeded"
        return entry

    def task_reply(
        self,
        conversation_id: str,
        prompt: str,
        *,
        model: str | None = None,
        files: list[str] | None = None,
    ) -> dict[str, Any]:
        if conversation_id not in self.conversations:
            raise TaskNotFoundError(conversation_id)
        tid = f"agx_reply_{len(self.tasks) + 1}"
        reply_text = f"reply:{prompt}"
        self.conversations[conversation_id].append({"role": "user", "content": prompt})
        self.conversations[conversation_id].append({"role": "assistant", "content": reply_text})
        self.tasks[tid] = {
            "task_id": tid,
            "status": "succeeded",
            "output": reply_text,
            "conversation_id": conversation_id,
        }
        return {"task_id": tid, "conversation_id": conversation_id, "output": reply_text}

    def task_cancel(self, task_id: str) -> dict[str, Any]:
        if task_id not in self.tasks:
            raise TaskNotFoundError(task_id)
        self.tasks[task_id]["status"] = "cancelled"
        return {"task_id": task_id, "cancelled": True}

    def list_conversations(
        self,
        *,
        limit: int = 20,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        items = [
            {"conversation_id": cid, "turn_count": len(msgs)}
            for cid, msgs in list(self.conversations.items())[:limit]
        ]
        return {"conversations": items, "next_cursor": None}

    def read_conversation(self, conversation_id: str) -> dict[str, Any]:
        if conversation_id not in self.conversations:
            raise TaskNotFoundError(conversation_id)
        return {
            "conversation_id": conversation_id,
            "messages": list(self.conversations[conversation_id]),
        }

    def health_probe(self, *, deep: bool = False) -> ChannelHealth:
        return self.health


class FakeDesktopAdapter:
    """内存模拟 Desktop 通道适配器，支持并发观测、错峰时间戳与 UDS batch_status 计数。"""

    def __init__(self, *, work_sec: float = 0.0) -> None:
        self.work_sec = work_sec
        self.health = ChannelHealth(
            channel="desktop",
            status=HealthLevel.HEALTHY,
            p95_latency_ms=120.0,
            metrics={"uds_latency_ms": 2.5},
        )
        self.tasks: dict[str, dict[str, Any]] = {}
        self.batch_status_calls: list[list[str]] = []
        self.dispatch_override: Any = None
        self._lock = threading.Lock()
        self.active = 0
        self.peak_active = 0
        self.start_times: list[float] = []
        self.dispatched_ids: list[str] = []

    def dispatch(self, task: TaskSpec) -> UnifiedTaskResult:
        with self._lock:
            self.active += 1
            self.peak_active = max(self.peak_active, self.active)
            self.start_times.append(time.monotonic())
            self.dispatched_ids.append(task.task_id)
        try:
            if self.work_sec > 0:
                time.sleep(self.work_sec)
            if callable(self.dispatch_override):
                res = self.dispatch_override(task)
            else:
                res = UnifiedTaskResult(
                    task_id=task.task_id,
                    channel="desktop",
                    status=TaskStatus.SUCCEEDED,
                    output_text=f"desktop_ok:{task.task_id}",
                )
            self.tasks[task.task_id] = {
                "status": res.status.value,
                "output_text": res.output_text,
            }
            return res
        finally:
            with self._lock:
                self.active -= 1

    def followup(
        self,
        task_id: str,
        prompt: str,
        *,
        session_id: str | None = None,
        wait: bool = True,
    ) -> dict[str, Any]:
        if task_id not in self.tasks:
            raise TaskNotFoundError(task_id)
        delta = f"followup_ok:{prompt}"
        self.tasks[task_id]["output_text"] += f"\n{delta}"
        return {"task_id": task_id, "status": "succeeded", "delta_text": delta}

    def batch_status(self, task_ids: list[str]) -> dict[str, dict[str, Any]]:
        self.batch_status_calls.append(list(task_ids))
        return {tid: dict(self.tasks[tid]) for tid in task_ids if tid in self.tasks}

    def health_probe(self, *, deep: bool = False) -> ChannelHealth:
        return self.health


class FakeHostVerifier:
    """可编程宿主终验桩，用于验证三阶段流水线首轮失败与自愈修复闭环。"""

    def __init__(self, test_outcomes: list[bool], *, clean_git: bool = True) -> None:
        self._outcomes = list(test_outcomes)
        self.clean_git = clean_git
        self.test_calls = 0

    def check_clean_git(self, repo_root: str) -> tuple[bool, str]:
        return (True, "") if self.clean_git else (False, " M dirty.py")

    def get_head_sha(self, repo_root: str) -> str:
        return "deadbeef01"

    def run_tests(self, repo_root: str, test_command: str) -> dict[str, Any]:
        idx = min(self.test_calls, len(self._outcomes) - 1)
        passed = self._outcomes[idx]
        self.test_calls += 1
        return {
            "passed": passed,
            "returncode": 0 if passed else 1,
            "stdout": "1 passed" if passed else "FAILED test_sample.py::test_fn",
            "stderr": "",
        }

    def run_hygiene_check(self, repo_root: str) -> dict[str, Any]:
        return {"passed": True, "returncode": 0, "stdout": "[PASS]", "stderr": ""}

    def git_diff_summary(self, repo_root: str) -> str:
        return " src/demo.py | 4 ++--"


def _make_router(
    *,
    cloud: FakeCloudAdapter | None = None,
    desktop: FakeDesktopAdapter | None = None,
    platform_override: str = "darwin",
) -> tuple[SubagentRouter, FakeCloudAdapter, FakeDesktopAdapter]:
    c = cloud or FakeCloudAdapter()
    d = desktop or FakeDesktopAdapter()
    r = SubagentRouter(
        cloud_adapter=c,
        desktop_adapter=d,
        platform_override=platform_override,
        lazy_load=False,
    )
    return r, c, d


# =========================================================================
# 7.1 路由分类与降级验收（6 项）
# =========================================================================


def test_dispatch_explicit_channel_overrides_heuristics() -> None:
    router, _, _ = _make_router()
    # 即使带写租约，显式指定 CLOUD 仍命中 R0_EXPLICIT_CHANNEL
    t_cloud = TaskSpec(
        task_id="t1",
        prompt="修改文件并运行 pytest",
        channel=ChannelType.CLOUD,
        leases=[FileLease("src/a.py", LeaseMode.WRITE_EXCLUSIVE)],
    )
    res_c = router.dispatch(t_cloud)
    assert res_c.routing is not None
    assert res_c.routing.rule_id == "R0_EXPLICIT_CHANNEL"
    assert res_c.channel == "cloud"

    t_desk = TaskSpec(
        task_id="t2",
        prompt="深度架构审计与方案对比",
        channel=ChannelType.DESKTOP,
    )
    res_d = router.dispatch(t_desk)
    assert res_d.routing is not None
    assert res_d.routing.rule_id == "R0_EXPLICIT_CHANNEL"
    assert res_d.channel == "desktop"


def test_dispatch_local_write_routes_to_desktop_without_fallback() -> None:
    router, _, desktop = _make_router()
    task = TaskSpec(
        task_id="t_write",
        prompt="更新模块代码并跑单测",
        leases=[FileLease("src/mod.py", LeaseMode.WRITE_EXCLUSIVE)],
        requires_shell_exec=True,
    )
    res = router.dispatch(task)
    assert res.channel == "desktop"
    assert res.routing is not None
    assert res.routing.rule_id == "R1_LOCAL_WRITE_OR_EXEC"

    # 当 Desktop 不可用时，禁止降级到 Cloud，必须直接抛出 ERR_DESKTOP_UNAVAILABLE
    desktop.health = ChannelHealth(
        channel="desktop",
        status=HealthLevel.UNAVAILABLE,
        reason="uds_down",
    )
    with pytest.raises(ChannelUnavailableError) as exc_info:
        router.dispatch(task)
    assert exc_info.value.error_code == "ERR_DESKTOP_UNAVAILABLE"


def test_dispatch_readonly_audit_prefers_cloud_and_falls_back() -> None:
    router, cloud, _ = _make_router()
    task = TaskSpec(
        task_id="t_audit",
        prompt="请对当前仓库执行只读架构审计与方案对比",
        leases=[FileLease("README.md", LeaseMode.READ_SHARED)],
    )
    res_ok = router.dispatch(task)
    assert res_ok.channel == "cloud"
    assert res_ok.routing is not None
    assert res_ok.routing.rule_id == "R4_READONLY_AUDIT_SYNTHESIS"
    assert res_ok.routing.fallback_applied is False

    # Cloud 熔断时，只读审计安全降级至 Desktop
    cloud.health = ChannelHealth(
        channel="cloud",
        status=HealthLevel.UNAVAILABLE,
        reason="1061_circuit_open",
    )
    res_fb = router.dispatch(task)
    assert res_fb.channel == "desktop"
    assert res_fb.routing is not None
    assert res_fb.routing.fallback_applied is True
    assert res_fb.routing.fallback_from == "cloud"


def test_dispatch_cloud_conversation_id_sticky() -> None:
    router, _, _ = _make_router()
    task = TaskSpec(
        task_id="t_sticky",
        prompt="继续上一轮讨论",
        conversation_id="c_existing_123",
    )
    res = router.dispatch(task)
    assert res.channel == "cloud"
    assert res.routing is not None
    assert res.routing.rule_id == "R3_WEB_OR_CLOUD_CONV"


def test_dispatch_load_balance_neutral_task() -> None:
    router, cloud, desktop = _make_router()
    cloud.health = ChannelHealth(
        channel="cloud",
        status=HealthLevel.HEALTHY,
        active_tasks=4,
        max_concurrency=4,
        p95_latency_ms=4000.0,
    )
    desktop.health = ChannelHealth(
        channel="desktop",
        status=HealthLevel.HEALTHY,
        active_tasks=0,
        max_concurrency=4,
        p95_latency_ms=100.0,
    )
    task = TaskSpec(task_id="t_neutral", prompt="帮我把这段文本改得更简洁")
    res = router.dispatch(task)
    assert res.channel == "desktop"
    assert res.routing is not None
    assert res.routing.rule_id == "R5_QUEUE_LOAD_BALANCE"


def test_doctor_reports_degraded_and_healthy_states(tmp_path: Path) -> None:
    router, cloud, desktop = _make_router()
    doctor = SubagentDoctor(router, repo_root=str(tmp_path))

    healthy_report = doctor.run(deep_check=False)
    assert healthy_report.overall_status == "HEALTHY"
    assert healthy_report.remediations == []

    # 模拟 Desktop UDS 超时 (> 500ms) -> DEGRADED
    desktop.health = ChannelHealth(
        channel="desktop",
        status=HealthLevel.HEALTHY,
        metrics={"uds_latency_ms": 620.0},
    )
    degraded_report = doctor.run(deep_check=False)
    assert degraded_report.overall_status == "DEGRADED"
    assert len(degraded_report.remediations) >= 1

    # 模拟 Cloud Auth 过期 -> CRITICAL
    cloud.auth_info = {"authenticated": False, "ttl_sec": 0}
    crit_report = doctor.run(deep_check=False)
    assert crit_report.overall_status == "CRITICAL"
    assert any(c.component == "cloud_auth" and c.status == "CRITICAL" for c in crit_report.checks)
    # CLI doctor 在 CRITICAL 时返回退出码 1
    assert cli_main(["doctor", "--json"], router=router) == 1


# =========================================================================
# 7.2 向后兼容别名验收（4 项）
# =========================================================================


def test_mcp_registry_exposes_all_14_tools() -> None:
    router, _, _ = _make_router()
    server = UnifiedMCPServer(router)
    names = server.tool_names()
    expected = {
        "subagent_dispatch",
        "subagent_fanout",
        "subagent_pipeline",
        "subagent_doctor",
        "agx_auth_status",
        "agx_task_start",
        "agx_task_status",
        "agx_task_reply",
        "agx_task_cancel",
        "agx_conversations_list",
        "agx_conversation_read",
        "desktop_dispatch",
        "desktop_followup",
        "desktop_status",
    }
    assert len(names) == 14
    assert set(names) == expected
    schemas = server.list_tools()
    assert all("name" in s and "inputSchema" in s for s in schemas)


def test_agx_compat_lifecycle_roundtrip() -> None:
    router, _, _ = _make_router()
    server = UnifiedMCPServer(router)

    auth = json.loads(server.call_tool("agx_auth_status", {}))
    assert auth["ok"] is True
    assert auth["authenticated"] is True
    assert auth["ttl_sec"] == 3600

    started = json.loads(server.call_tool("agx_task_start", {"prompt": "hello cloud"}))
    assert started["ok"] is True
    tid = started["task_id"]
    cid = started["conversation_id"]
    assert started["status"] == "running"

    st = json.loads(server.call_tool("agx_task_status", {"task_id": tid}))
    assert st["ok"] is True
    assert st["conversation_id"] == cid
    assert "cloud_reply:hello cloud" in st["output"]

    rep = json.loads(
        server.call_tool("agx_task_reply", {"conversation_id": cid, "prompt": "follow up"})
    )
    assert rep["ok"] is True
    assert rep["output"] == "reply:follow up"

    convs = json.loads(server.call_tool("agx_conversations_list", {"limit": 10}))
    assert convs["ok"] is True
    assert any(c["conversation_id"] == cid for c in convs["conversations"])

    hist = json.loads(server.call_tool("agx_conversation_read", {"conversation_id": cid}))
    assert hist["ok"] is True
    assert len(hist["messages"]) == 4

    cancelled = json.loads(server.call_tool("agx_task_cancel", {"task_id": tid}))
    assert cancelled["ok"] is True
    assert cancelled["cancelled"] is True


def test_desktop_compat_dispatch_followup_and_batch_status() -> None:
    router, _, desktop = _make_router()
    server = UnifiedMCPServer(router)

    d1 = json.loads(
        server.call_tool("desktop_dispatch", {"task_id": "d_1", "prompt": "edit file 1"})
    )
    d2 = json.loads(
        server.call_tool("desktop_dispatch", {"task_id": "d_2", "prompt": "edit file 2"})
    )
    assert d1["ok"] is True and d1["status"] == "succeeded"
    assert d2["ok"] is True and d2["status"] == "succeeded"

    fu = json.loads(server.call_tool("desktop_followup", {"task_id": "d_1", "prompt": "add test"}))
    assert fu["ok"] is True
    assert "followup_ok:add test" in fu["delta_text"]

    single = json.loads(server.call_tool("desktop_status", {"task_id": "d_1"}))
    assert single["ok"] is True
    assert single["mode"] == "single"
    assert single["task_id"] == "d_1"

    batch = json.loads(server.call_tool("desktop_status", {"task_ids": ["d_1", "d_2"]}))
    assert batch["ok"] is True
    assert batch["mode"] == "batch"
    assert set(batch["tasks"].keys()) == {"d_1", "d_2"}
    assert ["d_1", "d_2"] in desktop.batch_status_calls


def test_compat_error_codes_preserved() -> None:
    router, _, _ = _make_router()
    server = UnifiedMCPServer(router)

    missing = json.loads(server.call_tool("agx_task_status", {"task_id": "no_such_id"}))
    assert missing["ok"] is False
    assert missing["error_code"] == "ERR_TASK_NOT_FOUND"
    assert "Traceback" not in json.dumps(missing)

    timed_out = json.loads(server.call_tool("agx_task_status", {"task_id": "timeout_task"}))
    assert timed_out["ok"] is False
    assert timed_out["error_code"] == "ERR_TASK_TIMEOUT"

    cancelled = json.loads(server.call_tool("agx_task_status", {"task_id": "cancelled_task"}))
    assert cancelled["ok"] is False
    assert cancelled["error_code"] == "ERR_TASK_CANCELLED"


# =========================================================================
# 7.3 文件租约冲突检测与 4+4 并发扇出验收（7 项）
# =========================================================================


def test_lease_allows_multiple_shared_reads_same_file(tmp_path: Path) -> None:
    (tmp_path / "README.md").write_text("hi", encoding="utf-8")
    detector = LeaseConflictDetector()
    tasks = [
        TaskSpec("r1", "read 1", leases=[FileLease("README.md", LeaseMode.READ_SHARED)]),
        TaskSpec("r2", "read 2", leases=[FileLease("README.md", LeaseMode.READ_SHARED)]),
        TaskSpec("r3", "read 3", leases=[FileLease("README.md", LeaseMode.READ_SHARED)]),
    ]
    waves, conflicts = detector.schedule_waves(tasks, str(tmp_path), ConflictPolicy.FAIL_FAST)
    assert conflicts == []
    assert len(waves) == 1
    assert len(waves[0].cloud_tasks) + len(waves[0].desktop_tasks) == 3


def test_lease_blocks_write_write_and_read_write_same_file(tmp_path: Path) -> None:
    (tmp_path / "app.py").write_text("x = 1", encoding="utf-8")
    router, _, _ = _make_router()
    engine = FanoutEngine(router)

    # 双写冲突
    res_ww = engine.run(
        FanoutRequest(
            tasks=[
                TaskSpec("w1", "edit 1", leases=[FileLease("app.py", LeaseMode.WRITE_EXCLUSIVE)]),
                TaskSpec("w2", "edit 2", leases=[FileLease("app.py", LeaseMode.WRITE_EXCLUSIVE)]),
            ],
            conflict_policy=ConflictPolicy.FAIL_FAST,
            repo_root=str(tmp_path),
        )
    )
    assert res_ww.ok is False
    assert res_ww.error_code == "ERR_LEASE_CONFLICT"
    assert len(res_ww.conflicts) == 1
    assert res_ww.conflicts[0].reason == "exact_path_overlap"

    # 读写冲突
    res_rw = engine.run(
        FanoutRequest(
            tasks=[
                TaskSpec("r1", "read", leases=[FileLease("app.py", LeaseMode.READ_SHARED)]),
                TaskSpec("w1", "write", leases=[FileLease("app.py", LeaseMode.WRITE_EXCLUSIVE)]),
            ],
            conflict_policy=ConflictPolicy.FAIL_FAST,
            repo_root=str(tmp_path),
        )
    )
    assert res_rw.ok is False
    assert len(res_rw.conflicts) == 1


def test_lease_detects_parent_dir_and_child_file_overlap(tmp_path: Path) -> None:
    sub = tmp_path / "src" / "gemini_subagent" / "router"
    sub.mkdir(parents=True)
    (sub / "cli.py").write_text("", encoding="utf-8")

    detector = LeaseConflictDetector()
    tasks = [
        TaskSpec(
            "task_a",
            "refactor dir",
            leases=[FileLease("src/gemini_subagent", LeaseMode.DIR_EXCLUSIVE)],
        ),
        TaskSpec(
            "task_b",
            "edit cli",
            leases=[FileLease("src/gemini_subagent/router/cli.py", LeaseMode.WRITE_EXCLUSIVE)],
        ),
    ]
    conflicts = detector.detect(tasks, str(tmp_path))
    assert len(conflicts) == 1
    assert conflicts[0].reason == "ancestor_descendant_overlap"


def test_lease_rejects_path_traversal_escape(tmp_path: Path) -> None:
    detector = LeaseConflictDetector()
    t_escape = TaskSpec("bad", "escape", leases=[FileLease("../../etc/passwd", LeaseMode.READ_SHARED)])
    with pytest.raises(LeasePathEscapeError) as exc_info:
        detector.detect([t_escape], str(tmp_path))
    assert exc_info.value.error_code == "ERR_LEASE_PATH_ESCAPE"

    # 指向仓外的符号链接同样拦截
    outside = tmp_path.parent / f"outside_{os.getpid()}.txt"
    outside.write_text("secret", encoding="utf-8")
    link = tmp_path / "escape_link.txt"
    link.symlink_to(outside)
    try:
        t_sym = TaskSpec("bad_sym", "symlink", leases=[FileLease("escape_link.txt", LeaseMode.READ_SHARED)])
        with pytest.raises(LeasePathEscapeError) as sym_exc:
            detector.detect([t_sym], str(tmp_path))
        assert sym_exc.value.error_code == "ERR_LEASE_PATH_ESCAPE"
    finally:
        outside.unlink(missing_ok=True)


def test_lease_wave_schedule_splits_conflicting_tasks(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("", encoding="utf-8")
    (tmp_path / "c.py").write_text("", encoding="utf-8")
    detector = LeaseConflictDetector()
    tasks = [
        TaskSpec("A", "write a", leases=[FileLease("a.py", LeaseMode.WRITE_EXCLUSIVE)]),
        TaskSpec("B", "write a again", leases=[FileLease("a.py", LeaseMode.WRITE_EXCLUSIVE)]),
        TaskSpec("C", "write c", leases=[FileLease("c.py", LeaseMode.WRITE_EXCLUSIVE)]),
    ]
    waves, conflicts = detector.schedule_waves(tasks, str(tmp_path), ConflictPolicy.WAVE_SCHEDULE)
    assert len(conflicts) == 1
    assert len(waves) == 2
    w0_ids = {t.task_id for t in waves[0].cloud_tasks + waves[0].desktop_tasks}
    w1_ids = {t.task_id for t in waves[1].cloud_tasks + waves[1].desktop_tasks}
    assert w0_ids == {"A", "C"}
    assert w1_ids == {"B"}


def test_fanout_4_plus_4_concurrency_and_stagger(tmp_path: Path) -> None:
    cloud = FakeCloudAdapter(work_sec=0.05)
    desktop = FakeDesktopAdapter(work_sec=0.05)
    router, _, _ = _make_router(cloud=cloud, desktop=desktop)
    engine = FanoutEngine(router)

    tasks: list[TaskSpec] = []
    for i in range(4):
        tasks.append(TaskSpec(f"c_{i}", f"架构审计 {i}", channel=ChannelType.CLOUD))
    for i in range(4):
        fname = f"file_{i}.py"
        (tmp_path / fname).write_text("", encoding="utf-8")
        tasks.append(
            TaskSpec(
                f"d_{i}",
                f"修改 {fname}",
                channel=ChannelType.DESKTOP,
                leases=[FileLease(fname, LeaseMode.WRITE_EXCLUSIVE)],
            )
        )

    res = engine.run(
        FanoutRequest(
            tasks=tasks,
            max_cloud_concurrency=4,
            max_desktop_concurrency=4,
            cloud_stagger_ms=25,
            desktop_stagger_ms=35,
            conflict_policy=ConflictPolicy.FAIL_FAST,
            repo_root=str(tmp_path),
        )
    )
    assert res.ok is True
    assert [r.task_id for r in res.results] == [t.task_id for t in tasks]
    assert cloud.peak_active <= 4
    assert desktop.peak_active <= 4
    # 验证同通道相邻启动错峰间隔（容忍 4ms 调度抖动）
    c_sorted = sorted(cloud.start_times)
    d_sorted = sorted(desktop.start_times)
    assert all((c_sorted[i + 1] - c_sorted[i]) * 1000.0 >= 20.0 for i in range(len(c_sorted) - 1))
    assert all((d_sorted[i + 1] - d_sorted[i]) * 1000.0 >= 30.0 for i in range(len(d_sorted) - 1))


def test_pipeline_three_stage_pass_and_repair_loop(tmp_path: Path) -> None:
    target = tmp_path / "src" / "demo.py"
    target.parent.mkdir(parents=True)
    target.write_text("x = 1\n", encoding="utf-8")

    cloud = FakeCloudAdapter()
    desktop = FakeDesktopAdapter()
    router, _, _ = _make_router(cloud=cloud, desktop=desktop)

    # 1. Stage 1 输出合法蓝图 -> Stage 2 修改文件 -> Stage 3 首轮单测失败触发 1 轮修复后通过
    blueprint_json = json.dumps(
        {
            "plan_steps": ["修复 demo.py 中的返回值"],
            "target_files": ["src/demo.py"],
            "subtasks": [
                {
                    "task_id": "s2_edit_demo",
                    "prompt": "修改 src/demo.py",
                    "leases": [{"path": "src/demo.py", "mode": "write_exclusive"}],
                }
            ],
            "acceptance_criteria": ["pytest 通过"],
        },
        ensure_ascii=False,
    )
    cloud.dispatch_override = lambda t: UnifiedTaskResult(
        task_id=t.task_id,
        channel="cloud",
        status=TaskStatus.SUCCEEDED,
        output_text=f"```json\n{blueprint_json}\n```",
    )
    verifier = FakeHostVerifier([False, True])
    pipe = SynergyPipeline(router, verifier=verifier)
    res = pipe.run(
        PipelineRequest(
            objective="修复 demo",
            repo_root=str(tmp_path),
            target_paths=["src/demo.py"],
            max_repair_rounds=2,
        )
    )
    assert res.status == "passed"
    assert res.repair_rounds_used == 1
    assert verifier.test_calls == 2

    # 2. Stage 1 蓝图 JSON 非法时短路返回 failed_stage1
    cloud.dispatch_override = lambda t: UnifiedTaskResult(
        task_id=t.task_id,
        channel="cloud",
        status=TaskStatus.SUCCEEDED,
        output_text="这不是合法的 JSON 蓝图",
    )
    res_bad = pipe.run(
        PipelineRequest(
            objective="非法蓝图测试",
            repo_root=str(tmp_path),
            target_paths=["src/demo.py"],
        )
    )
    assert res_bad.status == "failed_stage1"
    assert res_bad.stage2_execution == []


# =========================================================================
# 7.4 微基准与隐私门禁验收（6 项）
# =========================================================================


def test_bench_100x_quick_mode_runs_offline_and_valid_schema(tmp_path: Path) -> None:
    json_out = tmp_path / "bench.json"
    md_out = tmp_path / "bench.md"
    proc = subprocess.run(
        [
            sys.executable,
            str(BENCH_SCRIPT),
            "--quick",
            "--json-out",
            str(json_out),
            "--markdown",
            str(md_out),
            "--poll-sec",
            "0.1",
            "--auth-latency-ms",
            "20",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert json_out.is_file()
    assert md_out.is_file()

    data = json.loads(json_out.read_text(encoding="utf-8"))
    assert data["schema_version"] == "1.0"
    assert len(data["benchmarks"]) == 5
    for b in data["benchmarks"]:
        assert b["baseline_mean_ms"] > 0
        assert b["optimized_mean_ms"] > 0
        assert b["speedup_mean"] > 1.0

    b3 = next(b for b in data["benchmarks"] if b["id"] == "bench_3_cloud_1061_singleflight")
    assert b3["extra_metrics"]["baseline_refresh_hits"] == 8
    assert b3["extra_metrics"]["optimized_refresh_hits"] == 1


def _init_temp_git_repo(root: Path) -> None:
    subprocess.run(["git", "init", "-q"], cwd=str(root), check=True)
    subprocess.run(["git", "config", "user.name", "Test Runner"], cwd=str(root), check=True)
    subprocess.run(["git", "config", "user.email", "runner@example.com"], cwd=str(root), check=True)


def test_hygiene_blocks_hardcoded_user_home_and_private_email(tmp_path: Path) -> None:
    _init_temp_git_repo(tmp_path)
    bad_home = "/Users/" + "john_doe/work/project"
    bad_email = "john" + "@private-corp.io"
    (tmp_path / "sample.py").write_text(
        f'PATH = "{bad_home}"\nEMAIL = "{bad_email}"\n',
        encoding="utf-8",
    )
    proc = subprocess.run(
        [sys.executable, str(HYGIENE_SCRIPT), "--root", str(tmp_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 1
    assert "HYG_001_USER_HOME" in proc.stdout
    assert "HYG_002_PRIVATE_EMAIL" in proc.stdout


def test_hygiene_blocks_cookies_tokens_and_private_keys(tmp_path: Path) -> None:
    _init_temp_git_repo(tmp_path)
    cookie_val = "A" * 24 + "ZZ"
    google_key = "AIza" + "Sy" + "1234567890abcdefghij1234567890"
    anbo_tok = "ANbo" + "WQ" + "9876543210abcdef"
    gh_tok = "ghp_" + "a1b2c3d4e5f6g7h8i9j0k1l2m3n4o5p6"
    sk_tok = "sk-" + "z9y8x7w6v5u4t3s2r1q0p9o8n7m6"
    pk_head = "-----BEGIN " + "PRIVATE KEY-----"

    (tmp_path / "leaks.txt").write_text(
        "\n".join(
            [
                f"__Secure-1PSID={cookie_val}",
                f"KEY={google_key}",
                f"TOK={anbo_tok}",
                f"GH={gh_tok}",
                f"OPENAI={sk_tok}",
                pk_head,
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    proc = subprocess.run(
        [sys.executable, str(HYGIENE_SCRIPT), "--root", str(tmp_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 1
    assert "HYG_003_GOOGLE_COOKIE" in proc.stdout
    assert "HYG_004_API_TOKENS" in proc.stdout
    assert "HYG_005_PRIVATE_KEY" in proc.stdout
    # 确认输出已严格脱敏，不含任何完整明文凭据
    assert cookie_val not in proc.stdout
    assert google_key not in proc.stdout
    assert gh_tok not in proc.stdout
    assert sk_tok not in proc.stdout
    assert "***REDACTED***" in proc.stdout


def test_hygiene_blocks_forbidden_filenames(tmp_path: Path) -> None:
    _init_temp_git_repo(tmp_path)
    (tmp_path / "session_state.json").write_text("{}", encoding="utf-8")
    (tmp_path / ".env").write_text("DEBUG=1\n", encoding="utf-8")
    subprocess.run(["git", "add", "session_state.json", ".env"], cwd=str(tmp_path), check=True)

    proc = subprocess.run(
        [sys.executable, str(HYGIENE_SCRIPT), "--root", str(tmp_path), "--staged"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 1
    assert "HYG_006_FORBIDDEN_FILE" in proc.stdout


def test_hygiene_allows_clean_repo_and_safe_placeholders(tmp_path: Path) -> None:
    _init_temp_git_repo(tmp_path)
    (tmp_path / ".env.example").write_text("MODEL=gemini-pro\n", encoding="utf-8")
    (tmp_path / "README.md").write_text(
        "示例路径 /Users/yourname/workspace，联系 user@example.com，致谢 xsser/agx。\n",
        encoding="utf-8",
    )
    proc = subprocess.run(
        [sys.executable, str(HYGIENE_SCRIPT), "--root", str(tmp_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_hygiene_fixture_suppression_scoped_to_tests_only(tmp_path: Path) -> None:
    _init_temp_git_repo(tmp_path)
    fake_tok = "ghp_" + "0123456789abcdef0123456789abcdef"

    # 1. tests/fixtures/ 下带豁免标记允许放行
    fix_dir = tmp_path / "tests" / "fixtures"
    fix_dir.mkdir(parents=True)
    (fix_dir / "sample.py").write_text(
        f'FAKE = "{fake_tok}"  # hygiene: allow-test-fixture\n',
        encoding="utf-8",
    )
    proc_ok = subprocess.run(
        [sys.executable, str(HYGIENE_SCRIPT), "--root", str(tmp_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_ok.returncode == 0, proc_ok.stdout

    # 2. src/ 下即使写相同标记也必须硬阻断
    src_dir = tmp_path / "src"
    src_dir.mkdir(parents=True)
    (src_dir / "prod.py").write_text(
        f'REAL = "{fake_tok}"  # hygiene: allow-test-fixture\n',
        encoding="utf-8",
    )
    proc_block = subprocess.run(
        [sys.executable, str(HYGIENE_SCRIPT), "--root", str(tmp_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_block.returncode == 1
    assert "HYG_004_API_TOKENS" in proc_block.stdout


def test_single_account_guard_clamps_4_plus_4_burst_to_safe_cap(tmp_path: Path) -> None:
    """默认 single_account 模式下尝试发起 4+4 并发，必须被硬钳位在 total<=3、单通道<=2。"""
    from gemini_subagent.router import AccountTopology

    active_total = 0
    peak_total = 0
    peak_cloud = 0
    peak_desktop = 0
    active_cloud = 0
    active_desktop = 0
    lock = threading.Lock()

    class _CountingAdapter:
        def __init__(self, ch: str) -> None:
            self.ch = ch

        def health_probe(self, deep: bool = False) -> ChannelHealth:
            return ChannelHealth(channel=self.ch, status=HealthLevel.HEALTHY)

        def dispatch(self, task: TaskSpec) -> UnifiedTaskResult:
            nonlocal active_total, peak_total, active_cloud, peak_cloud, active_desktop, peak_desktop
            with lock:
                active_total += 1
                peak_total = max(peak_total, active_total)
                if self.ch == "cloud":
                    active_cloud += 1
                    peak_cloud = max(peak_cloud, active_cloud)
                else:
                    active_desktop += 1
                    peak_desktop = max(peak_desktop, active_desktop)
            time.sleep(0.04)
            with lock:
                active_total -= 1
                if self.ch == "cloud":
                    active_cloud -= 1
                else:
                    active_desktop -= 1
            return UnifiedTaskResult(task_id=task.task_id, channel=self.ch, status=TaskStatus.SUCCEEDED)

    router = SubagentRouter(
        cloud_adapter=_CountingAdapter("cloud"),
        desktop_adapter=_CountingAdapter("desktop"),
    )
    engine = FanoutEngine(router)
    tasks = [
        TaskSpec(task_id=f"c{i}", prompt="audit", channel=ChannelType.CLOUD)
        for i in range(4)
    ] + [
        TaskSpec(
            task_id=f"d{i}",
            prompt="edit",
            channel=ChannelType.DESKTOP,
            leases=[FileLease(path=f"src/mod_{i}.py")],
        )
        for i in range(4)
    ]
    req = FanoutRequest(
        tasks=tasks,
        account_topology=AccountTopology.SINGLE_ACCOUNT,
        max_cloud_concurrency=4,
        max_desktop_concurrency=4,
        max_total_concurrency=8,
        cloud_stagger_ms=0,
        desktop_stagger_ms=0,
        repo_root=str(tmp_path),
    )
    res = engine.run(req)
    assert res.ok is True
    assert res.effective_caps is not None
    assert res.effective_caps.effective_topology == "single_account"
    assert res.effective_caps.clamped is True
    assert res.effective_caps.max_total_in_flight == 3
    assert res.effective_caps.max_cloud_concurrency == 2
    assert res.effective_caps.max_desktop_concurrency == 2
    assert peak_total <= 3
    assert peak_cloud <= 2
    assert peak_desktop <= 2


def test_dual_account_fail_closed_on_same_or_unverified_hash_and_allows_distinct() -> None:
    """dual_account 若缺失指纹或双端同号必须 Fail-Closed 回落 single_account；确认异号才允许 4+4。"""
    from gemini_subagent.router import AccountConcurrencyGuard, AccountTopology, hash_account_identity

    guard = AccountConcurrencyGuard(enforce_min_stagger=True)
    h1 = hash_account_identity("alice@example.com")
    h2 = hash_account_identity("bob@example.com")

    # 1. 未提供账号指纹 -> 强制回落 single_account
    c_missing = guard.resolve_caps(
        requested_topology=AccountTopology.DUAL_ACCOUNT,
        requested_max_cloud=4,
        requested_max_desktop=4,
    )
    assert c_missing.effective_topology == "single_account"
    assert c_missing.downgraded_to_single_account is True
    assert c_missing.max_total_in_flight == 3

    # 2. 双端指纹一致（同账号）-> 强制回落 single_account
    c_same = guard.resolve_caps(
        requested_topology=AccountTopology.DUAL_ACCOUNT,
        requested_max_cloud=4,
        requested_max_desktop=4,
        cloud_account_hash=h1,
        desktop_account_hash=h1,
    )
    assert c_same.effective_topology == "single_account"
    assert c_same.downgraded_to_single_account is True
    assert c_same.max_total_in_flight == 3

    # 3. 确认不同账号 -> 允许 4+4（每单账号仍受 <=4 约束）
    c_dual = guard.resolve_caps(
        requested_topology=AccountTopology.DUAL_ACCOUNT,
        requested_max_cloud=6,
        requested_max_desktop=6,
        cloud_account_hash=h1,
        desktop_account_hash=h2,
    )
    assert c_dual.effective_topology == "dual_account"
    assert c_dual.downgraded_to_single_account is False
    assert c_dual.max_cloud_concurrency == 4
    assert c_dual.max_desktop_concurrency == 4
    assert c_dual.max_total_in_flight == 8


def test_rate_limit_429_1037_immediately_throttles_concurrency_to_1() -> None:
    """命中 429 / 1037 / RESOURCE_EXHAUSTED 风控码必须立即将并发压降至 1 并开启冷却窗。"""
    from gemini_subagent.router import AccountConcurrencyGuard, AccountTopology, hash_account_identity

    guard = AccountConcurrencyGuard(cooldown_sec=30.0, enforce_min_stagger=True)
    assert guard.record_signal("1037", "RESOURCE_EXHAUSTED rate limit") is True
    caps = guard.resolve_caps(
        requested_topology=AccountTopology.DUAL_ACCOUNT,
        requested_max_cloud=4,
        requested_max_desktop=4,
        cloud_account_hash=hash_account_identity("a@example.com"),
        desktop_account_hash=hash_account_identity("b@example.com"),
    )
    assert caps.risk_throttled is True
    assert caps.max_total_in_flight == 1
    assert caps.max_cloud_concurrency == 1
    assert caps.max_desktop_concurrency == 1
    assert caps.cooldown_remaining_sec > 0.0
