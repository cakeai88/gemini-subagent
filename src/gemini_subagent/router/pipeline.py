"""三阶段自动联觉流水线（Cloud 蓝图 -> Desktop 编码单测 -> 宿主终验与自愈修复）。"""

from __future__ import annotations

import json
import re
import shlex
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any

from .fanout import FanoutEngine
from .models import (
    ChannelType,
    ConflictPolicy,
    FanoutRequest,
    FileLease,
    HostVerifier,
    LeaseMode,
    PipelineRequest,
    PipelineResult,
    TaskSpec,
    TaskStatus,
    UnifiedTaskResult,
)
from .router import SubagentRouter

_JSON_BLOCK_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL)


class SubprocessHostVerifier:
    """基于本地子进程的默认宿主终验执行器。"""

    def check_clean_git(self, repo_root: str) -> tuple[bool, str]:
        proc = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            return False, proc.stderr.strip() or "git status 执行失败"
        output = proc.stdout.strip()
        if output:
            return False, output
        return True, ""

    def get_head_sha(self, repo_root: str) -> str:
        proc = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=False,
        )
        return proc.stdout.strip() if proc.returncode == 0 else "UNKNOWN"

    def run_tests(self, repo_root: str, test_command: str) -> dict[str, Any]:
        t0 = time.perf_counter_ns()
        args = shlex.split(test_command)
        proc = subprocess.run(
            args,
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=False,
        )
        elapsed_ms = (time.perf_counter_ns() - t0) / 1_000_000.0
        return {
            "passed": proc.returncode == 0,
            "returncode": proc.returncode,
            "stdout": proc.stdout,
            "stderr": proc.stderr,
            "elapsed_ms": round(elapsed_ms, 3),
        }

    def run_hygiene_check(self, repo_root: str) -> dict[str, Any]:
        script_path = Path(repo_root) / "scripts" / "release_hygiene_check.py"
        if not script_path.is_file():
            return {"passed": True, "skipped": True, "reason": "release_hygiene_check.py 不存在"}
        proc = subprocess.run(
            [sys.executable, str(script_path), "--root", repo_root, "--staged"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=False,
        )
        return {
            "passed": proc.returncode == 0,
            "returncode": proc.returncode,
            "stdout": proc.stdout,
            "stderr": proc.stderr,
        }

    def git_diff_summary(self, repo_root: str) -> str:
        proc = subprocess.run(
            ["git", "diff", "--stat"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=False,
        )
        return proc.stdout.strip()


def _parse_blueprint_json(raw_text: str) -> dict[str, Any] | None:
    """解析 Stage 1 输出的 JSON 蓝图，校验核心字段存在。"""
    text = raw_text.strip()
    if not text:
        return None
    candidate = text
    match = _JSON_BLOCK_RE.search(text)
    if match:
        candidate = match.group(1)
    try:
        data = json.loads(candidate)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    if not isinstance(data.get("plan_steps"), list) or not data["plan_steps"]:
        return None
    if not isinstance(data.get("target_files"), list) or not data["target_files"]:
        return None
    return data


def _build_stage2_tasks(
    blueprint: dict[str, Any],
    request: PipelineRequest,
    pipeline_id: str,
) -> list[TaskSpec]:
    """根据 Stage 1 蓝图构造 Stage 2 的 Desktop 子任务列表。"""
    subtasks_raw = blueprint.get("subtasks")
    tasks: list[TaskSpec] = []

    if isinstance(subtasks_raw, list) and subtasks_raw:
        for idx, item in enumerate(subtasks_raw):
            if not isinstance(item, dict):
                continue
            tid = str(item.get("task_id") or f"{pipeline_id}_s2_{idx}")
            prompt = str(item.get("prompt") or item.get("description") or request.objective)
            raw_leases = item.get("leases") or []
            leases: list[FileLease] = []
            for lv in raw_leases:
                if isinstance(lv, dict) and lv.get("path"):
                    mode_str = str(lv.get("mode", LeaseMode.WRITE_EXCLUSIVE.value))
                    try:
                        mode = LeaseMode(mode_str)
                    except ValueError:
                        mode = LeaseMode.WRITE_EXCLUSIVE
                    leases.append(
                        FileLease(
                            path=str(lv["path"]),
                            mode=mode,
                            is_glob=bool(lv.get("is_glob", False)),
                        )
                    )
                elif isinstance(lv, str):
                    leases.append(FileLease(path=lv, mode=LeaseMode.WRITE_EXCLUSIVE))
            if not leases and item.get("target_file"):
                leases.append(
                    FileLease(path=str(item["target_file"]), mode=LeaseMode.WRITE_EXCLUSIVE)
                )
            tasks.append(
                TaskSpec(
                    task_id=tid,
                    prompt=prompt,
                    channel=ChannelType.DESKTOP,
                    model=request.desktop_model,
                    workdir=request.repo_root,
                    leases=leases,
                    requires_local_fs=True,
                    requires_shell_exec=True,
                )
            )

    if not tasks:
        # 蓝图未细分 subtasks 时，按 target_files 自动拆分为互不冲突的并行写任务
        for idx, target in enumerate(blueprint["target_files"]):
            tasks.append(
                TaskSpec(
                    task_id=f"{pipeline_id}_s2_{idx}",
                    prompt=(
                        f"依据蓝图步骤完成目标文件修改并运行局部单测。\n"
                        f"目标文件: {target}\n"
                        f"总体目标: {request.objective}\n"
                        f"蓝图步骤: {json.dumps(blueprint['plan_steps'], ensure_ascii=False)}"
                    ),
                    channel=ChannelType.DESKTOP,
                    model=request.desktop_model,
                    workdir=request.repo_root,
                    leases=[FileLease(path=str(target), mode=LeaseMode.WRITE_EXCLUSIVE)],
                    requires_local_fs=True,
                    requires_shell_exec=True,
                )
            )
    return tasks


class SynergyPipeline:
    """三阶段自动联觉状态机。"""

    def __init__(
        self,
        router: SubagentRouter,
        fanout_engine: FanoutEngine | None = None,
        verifier: HostVerifier | None = None,
    ) -> None:
        self.router = router
        self.fanout_engine = fanout_engine or FanoutEngine(router)
        self.verifier: HostVerifier = verifier or SubprocessHostVerifier()

    def run(self, request: PipelineRequest) -> PipelineResult:
        t0 = time.perf_counter_ns()
        pipeline_id = f"pipe_{uuid.uuid4().hex[:10]}"
        head_sha = self.verifier.get_head_sha(request.repo_root)

        # 前置检查：工作区洁净度
        if request.require_clean_git:
            is_clean, dirty_msg = self.verifier.check_clean_git(request.repo_root)
            if not is_clean:
                return PipelineResult(
                    pipeline_id=pipeline_id,
                    status="failed_stage1",
                    stage3_verification={
                        "error_code": "ERR_DIRTY_GIT_WORKTREE",
                        "message": "工作区存在未提交修改，已中止流水线以保护本地改动",
                        "dirty_files": dirty_msg,
                        "head_sha": head_sha,
                    },
                    total_elapsed_ms=(time.perf_counter_ns() - t0) / 1_000_000.0,
                )

        # Stage 1: Cloud 只读审计与蓝图生成
        stage1_prompt = (
            f"请作为架构审计员针对以下目标输出严格 JSON 蓝图"
            f"（包含 plan_steps, target_files, subtasks, acceptance_criteria）：\n"
            f"目标: {request.objective}\n"
            f"目标路径: {', '.join(request.target_paths)}\n"
            f"{request.audit_prompt_extra}".strip()
        )
        stage1_task = TaskSpec(
            task_id=f"{pipeline_id}_stage1_blueprint",
            prompt=stage1_prompt,
            channel=ChannelType.CLOUD,
            model=request.cloud_model,
            leases=[FileLease(path=p, mode=LeaseMode.READ_SHARED) for p in request.target_paths],
            metadata={"task_kind": "blueprint"},
        )
        stage1_res = self.router.dispatch(stage1_task)
        if stage1_res.status != TaskStatus.SUCCEEDED:
            return PipelineResult(
                pipeline_id=pipeline_id,
                status="failed_stage1",
                stage1_blueprint=stage1_res,
                stage3_verification={"head_sha": head_sha, "reason": "Stage 1 蓝图任务失败"},
                total_elapsed_ms=(time.perf_counter_ns() - t0) / 1_000_000.0,
            )

        blueprint = _parse_blueprint_json(stage1_res.output_text)
        if blueprint is None:
            stage1_res.error_code = "ERR_INVALID_BLUEPRINT_JSON"
            stage1_res.error_message = "Stage 1 输出不是合法的蓝图 JSON 或缺少必需字段"
            return PipelineResult(
                pipeline_id=pipeline_id,
                status="failed_stage1",
                stage1_blueprint=stage1_res,
                stage3_verification={
                    "head_sha": head_sha,
                    "reason": "Stage 1 蓝图 JSON 解析失败，已短路中止",
                },
                total_elapsed_ms=(time.perf_counter_ns() - t0) / 1_000_000.0,
            )

        # Stage 2: Desktop 编码与局部单测（经由 FanoutEngine 自动租约校验与波次调度）
        stage2_tasks = _build_stage2_tasks(blueprint, request, pipeline_id)
        fanout_res = self.fanout_engine.run(
            FanoutRequest(
                tasks=stage2_tasks,
                conflict_policy=ConflictPolicy.WAVE_SCHEDULE,
                repo_root=request.repo_root,
            )
        )
        stage2_execution: list[UnifiedTaskResult] = list(fanout_res.results)
        if not fanout_res.ok:
            return PipelineResult(
                pipeline_id=pipeline_id,
                status="failed_stage2",
                stage1_blueprint=stage1_res,
                stage2_execution=stage2_execution,
                stage3_verification={
                    "head_sha": head_sha,
                    "error_code": fanout_res.error_code,
                    "reason": "Stage 2 编码或租约校验失败",
                    "rollback_hint": f"git checkout -- .  # 或 git reset --hard {head_sha}",
                },
                total_elapsed_ms=(time.perf_counter_ns() - t0) / 1_000_000.0,
            )

        # Stage 3: 宿主终验与定向自愈闭环
        repair_rounds_used = 0
        verification: dict[str, Any] = {}
        while True:
            test_res = self.verifier.run_tests(request.repo_root, request.test_command)
            hygiene_res = self.verifier.run_hygiene_check(request.repo_root)
            all_passed = bool(test_res.get("passed")) and bool(hygiene_res.get("passed"))
            verification = {
                "head_sha": head_sha,
                "test": test_res,
                "hygiene": hygiene_res,
                "passed": all_passed,
            }
            if all_passed:
                return PipelineResult(
                    pipeline_id=pipeline_id,
                    status="passed",
                    stage1_blueprint=stage1_res,
                    stage2_execution=stage2_execution,
                    stage3_verification=verification,
                    repair_rounds_used=repair_rounds_used,
                    total_elapsed_ms=(time.perf_counter_ns() - t0) / 1_000_000.0,
                )

            if repair_rounds_used >= request.max_repair_rounds:
                verification["rollback_hint"] = (
                    f"终验耗尽修复预算，如需回滚请手动执行: git checkout -- . (基线 {head_sha})"
                )
                return PipelineResult(
                    pipeline_id=pipeline_id,
                    status="failed_stage3",
                    stage1_blueprint=stage1_res,
                    stage2_execution=stage2_execution,
                    stage3_verification=verification,
                    repair_rounds_used=repair_rounds_used,
                    total_elapsed_ms=(time.perf_counter_ns() - t0) / 1_000_000.0,
                )

            repair_rounds_used += 1
            diff_summary = self.verifier.git_diff_summary(request.repo_root)
            repair_prompt = (
                f"第 {repair_rounds_used} 轮定向修复：终验未通过。\n"
                f"单测输出:\n{test_res.get('stdout', '')}\n{test_res.get('stderr', '')}\n"
                f"门禁输出:\n{hygiene_res.get('stdout', '')}\n{hygiene_res.get('stderr', '')}\n"
                f"当前 git diff 摘要:\n{diff_summary}"
            )
            repair_task = TaskSpec(
                task_id=f"{pipeline_id}_repair_{repair_rounds_used}",
                prompt=repair_prompt,
                channel=ChannelType.DESKTOP,
                model=request.desktop_model,
                workdir=request.repo_root,
                leases=[
                    FileLease(path=str(p), mode=LeaseMode.WRITE_EXCLUSIVE)
                    for p in blueprint["target_files"]
                ],
                requires_local_fs=True,
                requires_shell_exec=True,
            )
            repair_res = self.router.dispatch(repair_task)
            stage2_execution.append(repair_res)
            if repair_res.status != TaskStatus.SUCCEEDED:
                verification["repair_failed"] = repair_res.error_message
                verification["rollback_hint"] = (
                    f"定向修复执行失败，如需回滚请手动执行: git checkout -- . (基线 {head_sha})"
                )
                return PipelineResult(
                    pipeline_id=pipeline_id,
                    status="failed_stage3",
                    stage1_blueprint=stage1_res,
                    stage2_execution=stage2_execution,
                    stage3_verification=verification,
                    repair_rounds_used=repair_rounds_used,
                    total_elapsed_ms=(time.perf_counter_ns() - t0) / 1_000_000.0,
                )
