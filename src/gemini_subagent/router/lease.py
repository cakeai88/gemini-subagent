"""基于路径段前缀树的文件租约冲突检测与波次拓扑调度器。"""

from __future__ import annotations

import glob as glob_mod
import os
from dataclasses import dataclass, field
from pathlib import Path

from .models import (
    ConflictPolicy,
    FanoutWave,
    FileLease,
    LeaseConflict,
    LeaseMode,
    LeasePathEscapeError,
    TaskSpec,
)

_GLOB_CHARS = set("*?[")


@dataclass
class _TrieNode:
    children: dict[str, _TrieNode] = field(default_factory=dict)
    exact_leases: list[tuple[str, str, LeaseMode]] = field(default_factory=list)
    subtree_tasks: list[tuple[str, str, LeaseMode]] = field(default_factory=list)


def _modes_conflict(m1: LeaseMode, m2: LeaseMode) -> bool:
    return not (m1 == LeaseMode.READ_SHARED and m2 == LeaseMode.READ_SHARED)


def normalize_and_guard(raw_path: str, root_path: Path) -> Path:
    """规范化路径并强制校验其位于 repo_root 边界之内。"""
    if not raw_path or raw_path.strip() == "":
        raise LeasePathEscapeError(raw_path, str(root_path))

    root_real = os.path.realpath(str(root_path))
    candidate = Path(raw_path)
    if not candidate.is_absolute():
        joined = os.path.join(root_real, raw_path)
    else:
        joined = raw_path

    # 先对词法路径做 normpath 检查，再执行 realpath 解析符号链接
    target_real = os.path.realpath(joined)
    try:
        common = os.path.commonpath([root_real, target_real])
    except ValueError as exc:
        raise LeasePathEscapeError(raw_path, root_real) from exc

    if common != root_real:
        raise LeasePathEscapeError(raw_path, root_real)

    return Path(target_real)


def _static_glob_prefix(pattern: str) -> str:
    """提取 Glob 模式中首个通配符之前的静态目录前缀。"""
    parts = Path(pattern).parts
    static_parts: list[str] = []
    for part in parts:
        if any(ch in _GLOB_CHARS for ch in part):
            break
        static_parts.append(part)
    if not static_parts:
        return "."
    return str(Path(*static_parts))


def _expand_lease(lease: FileLease, root_path: Path) -> list[tuple[Path, LeaseMode]]:
    """展开单条租约，支持 Glob 静态目录兜底与精确匹配文件展开。"""
    if not lease.is_glob and not any(ch in _GLOB_CHARS for ch in lease.path):
        norm = normalize_and_guard(lease.path, root_path)
        return [(norm, lease.mode)]

    expanded: list[tuple[Path, LeaseMode]] = []
    static_prefix = _static_glob_prefix(lease.path)
    prefix_norm = normalize_and_guard(static_prefix, root_path)
    prefix_mode = (
        LeaseMode.READ_SHARED
        if lease.mode == LeaseMode.READ_SHARED
        else LeaseMode.DIR_EXCLUSIVE
    )
    expanded.append((prefix_norm, prefix_mode))

    # 基于 repo_root 展开当前已匹配文件集合
    root_real = os.path.realpath(str(root_path))
    glob_pattern = (
        lease.path
        if os.path.isabs(lease.path)
        else os.path.join(root_real, lease.path)
    )
    for match in sorted(glob_mod.glob(glob_pattern, recursive=True)):
        norm_match = normalize_and_guard(match, root_path)
        if norm_match != prefix_norm:
            expanded.append((norm_match, lease.mode))

    return expanded


def _record_conflict(
    conflicts: list[LeaseConflict],
    seen_pairs: set[tuple[str, str, str, str]],
    task_a: str,
    task_b: str,
    path_a: str,
    path_b: str,
    mode_a: LeaseMode,
    mode_b: LeaseMode,
    reason: str,
) -> None:
    if task_a <= task_b:
        key = (task_a, task_b, path_a, path_b)
        ta, tb, pa, pb, ma, mb = task_a, task_b, path_a, path_b, mode_a, mode_b
    else:
        key = (task_b, task_a, path_b, path_a)
        ta, tb, pa, pb, ma, mb = task_b, task_a, path_b, path_a, mode_b, mode_a
    if key in seen_pairs:
        return
    seen_pairs.add(key)
    conflicts.append(
        LeaseConflict(
            task_a=ta,
            task_b=tb,
            path_a=pa,
            path_b=pb,
            mode_a=ma,
            mode_b=mb,
            reason=reason,
        )
    )


def detect_lease_conflicts(tasks: list[TaskSpec], repo_root: str) -> list[LeaseConflict]:
    """使用路径段前缀树在 O(L * D) 复杂度下检测全部租约互斥冲突。"""
    root_path = Path(os.path.realpath(repo_root))
    trie = _TrieNode()
    conflicts: list[LeaseConflict] = []
    seen_pairs: set[tuple[str, str, str, str]] = set()

    for task in tasks:
        for lease in task.leases:
            for norm, effective_mode in _expand_lease(lease, root_path):
                rel = norm.relative_to(root_path)
                parts = rel.parts
                norm_str = str(rel) if parts else "."

                # 1. 下钻检查：严格祖先节点上已登记的租约
                node = trie
                for part in parts:
                    for anc_tid, anc_path, anc_mode in node.exact_leases:
                        if anc_tid != task.task_id and _modes_conflict(anc_mode, effective_mode):
                            _record_conflict(
                                conflicts,
                                seen_pairs,
                                anc_tid,
                                task.task_id,
                                anc_path,
                                norm_str,
                                anc_mode,
                                effective_mode,
                                "ancestor_descendant_overlap",
                            )
                    node = node.children.setdefault(part, _TrieNode())

                # 2. 同节点检查：完全相同路径上的租约
                for peer_tid, peer_path, peer_mode in node.exact_leases:
                    if peer_tid != task.task_id and _modes_conflict(peer_mode, effective_mode):
                        _record_conflict(
                            conflicts,
                            seen_pairs,
                            peer_tid,
                            task.task_id,
                            peer_path,
                            norm_str,
                            peer_mode,
                            effective_mode,
                            "exact_path_overlap",
                        )

                # 3. 后代检查：当前节点子树下的既有租约
                for sub_tid, sub_path, sub_mode in node.subtree_tasks:
                    if sub_tid != task.task_id and _modes_conflict(sub_mode, effective_mode):
                        _record_conflict(
                            conflicts,
                            seen_pairs,
                            sub_tid,
                            task.task_id,
                            sub_path,
                            norm_str,
                            sub_mode,
                            effective_mode,
                            "descendant_overlap",
                        )

                # 4. 写回当前节点与所有严格祖先的 subtree_tasks 索引
                node.exact_leases.append((task.task_id, norm_str, effective_mode))
                walk = trie
                for part in parts:
                    walk.subtree_tasks.append((task.task_id, norm_str, effective_mode))
                    walk = walk.children[part]

    return conflicts


class LeaseConflictDetector:
    """文件租约冲突检测与贪心图着色波次调度器。"""

    def detect(self, tasks: list[TaskSpec], repo_root: str) -> list[LeaseConflict]:
        return detect_lease_conflicts(tasks, repo_root)

    def schedule_waves(
        self,
        tasks: list[TaskSpec],
        repo_root: str,
        policy: ConflictPolicy = ConflictPolicy.FAIL_FAST,
        channel_map: dict[str, str] | None = None,
    ) -> tuple[list[FanoutWave], list[LeaseConflict]]:
        """返回 (波次列表, 冲突列表)。FAIL_FAST 有冲突时返回空波次列表。"""
        conflicts = self.detect(tasks, repo_root)
        if not tasks:
            return [], conflicts

        if conflicts and policy == ConflictPolicy.FAIL_FAST:
            return [], conflicts

        if not conflicts:
            return [self._build_wave(0, tasks, channel_map)], []

        # WAVE_SCHEDULE：构建冲突图并执行贪心图着色
        adjacency: dict[str, set[str]] = {t.task_id: set() for t in tasks}
        for c in conflicts:
            if c.task_a in adjacency and c.task_b in adjacency:
                adjacency[c.task_a].add(c.task_b)
                adjacency[c.task_b].add(c.task_a)

        order_index = {t.task_id: idx for idx, t in enumerate(tasks)}
        # 按冲突度数降序，度数相同时保持输入顺序
        sorted_ids = sorted(
            adjacency.keys(),
            key=lambda tid: (-len(adjacency[tid]), order_index[tid]),
        )

        colors: dict[str, int] = {}
        for tid in sorted_ids:
            used_colors = {colors[nb] for nb in adjacency[tid] if nb in colors}
            color = 0
            while color in used_colors:
                color += 1
            colors[tid] = color

        num_waves = (max(colors.values()) + 1) if colors else 0
        wave_buckets: list[list[TaskSpec]] = [[] for _ in range(num_waves)]
        for task in tasks:
            wave_buckets[colors[task.task_id]].append(task)

        waves = [
            self._build_wave(idx, bucket, channel_map)
            for idx, bucket in enumerate(wave_buckets)
        ]
        return waves, conflicts

    @staticmethod
    def _build_wave(
        wave_index: int,
        tasks: list[TaskSpec],
        channel_map: dict[str, str] | None,
    ) -> FanoutWave:
        cloud_tasks: list[TaskSpec] = []
        desktop_tasks: list[TaskSpec] = []
        for task in tasks:
            ch = (channel_map or {}).get(task.task_id, "cloud")
            if ch == "desktop":
                desktop_tasks.append(task)
            else:
                cloud_tasks.append(task)
        return FanoutWave(
            wave_index=wave_index,
            cloud_tasks=cloud_tasks,
            desktop_tasks=desktop_tasks,
        )
