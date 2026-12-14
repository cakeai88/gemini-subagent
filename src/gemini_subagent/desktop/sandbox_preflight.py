"""Seatbelt sandbox .venv self-containment preflight and conversation pool governance."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DEFAULT_MAX_IDLE_CONVS_PER_MOUNT = max(
    1,
    min(16, int(os.environ.get("GEMINI_SUBAGENT_MAX_IDLE_CONVS_PER_MOUNT", "8"))),
)


@dataclass(frozen=True)
class VenvPreflightReport:
    status: str  # "healthy" | "repaired" | "needs_repair" | "missing_venv" | "failed"
    venv_dir: Path
    original_target: str | None
    repaired_target: str | None
    detail: str = ""


@dataclass(frozen=True)
class PoolPruneReport:
    max_idle_per_mount: int
    kept_mounts: int
    removed_mounts: list[str]
    removed_slots: int


def _is_inside(child: Path, parent: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def _copy_tree_cow_or_fallback(src: Path, dst: Path) -> None:
    if dst.exists() or dst.is_symlink():
        shutil.rmtree(dst)
    # Prefer macOS APFS Copy-on-Write clone (fast, near-zero extra disk usage).
    cp = subprocess.run(
        ["cp", "-cR", str(src), str(dst)],
        capture_output=True,
        text=True,
        check=False,
    )
    if cp.returncode == 0:
        return
    if dst.exists():
        shutil.rmtree(dst)
    shutil.copytree(src, dst, symlinks=True)


def _internalize_symlinks(embedded_root: Path, ext_prefix: Path) -> None:
    """Rewrite absolute symlinks inside embedded_root that still point into ext_prefix."""
    ext_prefix_resolved = ext_prefix.resolve()
    embedded_resolved = embedded_root.resolve()
    for dirpath, _dirnames, filenames in os.walk(embedded_resolved):
        cur_dir = Path(dirpath)
        for name in filenames:
            p = cur_dir / name
            if not p.is_symlink():
                continue
            raw_target = os.readlink(p)
            if not os.path.isabs(raw_target):
                continue
            target_path = Path(raw_target).resolve()
            if _is_inside(target_path, ext_prefix_resolved):
                rel_from_prefix = target_path.relative_to(ext_prefix_resolved)
                new_target = embedded_resolved / rel_from_prefix
                if new_target.exists() or new_target.is_symlink():
                    rel_link = os.path.relpath(new_target, cur_dir)
                    p.unlink()
                    os.symlink(rel_link, p)


def _rewrite_pyvenv_cfg(venv_dir: Path, new_home: Path) -> None:
    cfg_path = venv_dir / "pyvenv.cfg"
    lines: list[str] = []
    replaced = False
    if cfg_path.exists():
        for raw in cfg_path.read_text(encoding="utf-8").splitlines():
            if raw.strip().startswith("home") and "=" in raw:
                lines.append(f"home = {new_home}")
                replaced = True
            else:
                lines.append(raw)
    if not replaced:
        lines.insert(0, f"home = {new_home}")
    tmp = cfg_path.with_suffix(".cfg.tmp")
    tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.replace(tmp, cfg_path)


def inspect_venv_health(repo_root: str | Path, venv_rel: str = ".venv") -> VenvPreflightReport:
    """Read-only check whether .venv/bin/python escapes repo_root via external symlinks."""
    root = Path(repo_root).resolve()
    venv_dir = (root / venv_rel).resolve()
    bin_dir = venv_dir / "bin"
    py_entry = bin_dir / "python"
    if not py_entry.exists() and not py_entry.is_symlink():
        py_entry = bin_dir / "python3"
    if not py_entry.exists() and not py_entry.is_symlink():
        return VenvPreflightReport("missing_venv", venv_dir, None, None, "no_python_in_venv")

    real_py = Path(os.path.realpath(py_entry))
    if _is_inside(real_py, root):
        return VenvPreflightReport("healthy", venv_dir, str(real_py), str(real_py), "already_self_contained")
    return VenvPreflightReport("needs_repair", venv_dir, str(real_py), None, "external_symlink_escapes_mount")


def ensure_self_contained_venv(repo_root: str | Path, venv_rel: str = ".venv") -> VenvPreflightReport:
    """Detect and repair external Python symlinks escaping repo_root to avoid Seatbelt exit 126."""
    root = Path(repo_root).resolve()
    venv_dir = (root / venv_rel).resolve()
    bin_dir = venv_dir / "bin"
    py_entry = bin_dir / "python"
    if not py_entry.exists() and not py_entry.is_symlink():
        py_entry = bin_dir / "python3"
    if not py_entry.exists() and not py_entry.is_symlink():
        return VenvPreflightReport("missing_venv", venv_dir, None, None, "no_python_in_venv")

    real_py = Path(os.path.realpath(py_entry))
    if _is_inside(real_py, root):
        return VenvPreflightReport("healthy", venv_dir, str(real_py), str(real_py), "already_self_contained")

    ext_bin_dir = real_py.parent
    ext_prefix = ext_bin_dir.parent if ext_bin_dir.name == "bin" else ext_bin_dir
    embedded_root = venv_dir / "_python"
    staging_root = venv_dir / "_python.staging"

    try:
        _copy_tree_cow_or_fallback(ext_prefix, staging_root)
        _internalize_symlinks(staging_root, ext_prefix)
        if embedded_root.exists():
            shutil.rmtree(embedded_root)
        os.replace(staging_root, embedded_root)

        rel_bin_sub = "bin" if ext_bin_dir.name == "bin" else ""
        embedded_bin = embedded_root / rel_bin_sub if rel_bin_sub else embedded_root
        target_exe_name = real_py.name
        embedded_exe = embedded_bin / target_exe_name
        if not embedded_exe.exists():
            return VenvPreflightReport(
                "failed",
                venv_dir,
                str(real_py),
                None,
                f"embedded_exe_missing:{embedded_exe}",
            )

        rel_target = os.path.relpath(embedded_exe, bin_dir)
        for name in dict.fromkeys(("python", "python3", target_exe_name)):
            link_path = bin_dir / name
            if link_path.exists() or link_path.is_symlink():
                link_path.unlink()
            os.symlink(rel_target, link_path)

        _rewrite_pyvenv_cfg(venv_dir, embedded_bin)

        final_real = Path(os.path.realpath(bin_dir / "python"))
        if not _is_inside(final_real, root):
            return VenvPreflightReport("failed", venv_dir, str(real_py), str(final_real), "still_outside_root")

        return VenvPreflightReport("repaired", venv_dir, str(real_py), str(final_real), "self_contained_ok")
    except OSError as exc:
        if staging_root.exists():
            shutil.rmtree(staging_root, ignore_errors=True)
        return VenvPreflightReport("failed", venv_dir, str(real_py), None, f"repair_error:{exc}")


def _mount_is_alive(mount_path: str) -> bool:
    if not mount_path:
        return False
    p = Path(mount_path)
    return p.exists() and p.is_dir() and os.access(p, os.R_OK | os.W_OK)


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def prune_dead_mounts_and_validate_pool(
    pool_state_path: str | Path,
    max_idle_per_mount: int = DEFAULT_MAX_IDLE_CONVS_PER_MOUNT,
    stale_ttl_sec: float = 1800.0,
) -> PoolPruneReport:
    """Validate pool health, enforce idle slot capacity, and atomically prune dead mounts/slots.

    Supports both:
      - `conv_pool.json` (`{"conversations": {conv_id: {mount_dir, status, ...}}}`)
      - `pool_state.json` (`{"mounts": {mount_path: {"slots": [...]}}}`)
    """
    state_file = Path(pool_state_path)
    if not state_file.exists():
        return PoolPruneReport(max_idle_per_mount, 0, [], 0)

    data: dict[str, Any] = json.loads(state_file.read_text(encoding="utf-8"))
    now = time.time()
    removed_mounts: list[str] = []
    removed_slots = 0

    if isinstance(data.get("mounts"), dict):
        mounts: dict[str, Any] = data.get("mounts", {})
        cleaned_mounts: dict[str, Any] = {}
        for mount_path, entry in mounts.items():
            if not _mount_is_alive(mount_path):
                removed_mounts.append(mount_path)
                removed_slots += len(entry.get("slots", [])) if isinstance(entry, dict) else 0
                continue

            slots = entry.get("slots", []) if isinstance(entry, dict) else []
            healthy_slots = []
            for slot in slots:
                status = slot.get("status", "idle")
                last_seen = float(slot.get("last_seen_ts", now))
                if status == "broken" or (status == "busy" and (now - last_seen) > stale_ttl_sec):
                    removed_slots += 1
                    continue
                healthy_slots.append(slot)

            idle_count = 0
            bounded_slots = []
            for slot in healthy_slots:
                if slot.get("status", "idle") == "idle":
                    idle_count += 1
                    if idle_count > max_idle_per_mount:
                        removed_slots += 1
                        continue
                bounded_slots.append(slot)

            entry_copy = dict(entry)
            entry_copy["slots"] = bounded_slots
            entry_copy["max_idle_convs"] = max_idle_per_mount
            cleaned_mounts[mount_path] = entry_copy

        data["max_idle_convs_per_mount"] = max_idle_per_mount
        data["mounts"] = cleaned_mounts
        _atomic_write_json(state_file, data)
        return PoolPruneReport(
            max_idle_per_mount=max_idle_per_mount,
            kept_mounts=len(cleaned_mounts),
            removed_mounts=removed_mounts,
            removed_slots=removed_slots,
        )

    # conv_pool.json schema: {"conversations": {cid: {mount_dir, status, busy_pid, ...}}}
    convs = data.get("conversations")
    if not isinstance(convs, dict):
        return PoolPruneReport(max_idle_per_mount, 0, [], 0)

    dead_mount_set: set[str] = set()
    alive_mount_set: set[str] = set()
    kept_convs: dict[str, Any] = {}
    idle_by_mount: dict[str, list[tuple[float, str]]] = {}

    for cid, entry in convs.items():
        if not isinstance(entry, dict):
            removed_slots += 1
            continue
        mount_path = str(entry.get("mount_dir") or "")
        if not _mount_is_alive(mount_path):
            if mount_path:
                dead_mount_set.add(mount_path)
            removed_slots += 1
            continue
        alive_mount_set.add(os.path.realpath(mount_path))
        status = str(entry.get("status") or "idle")
        last_ts = float(entry.get("last_used_ts") or now)
        if status == "broken" or (status == "busy" and (now - last_ts) > stale_ttl_sec):
            removed_slots += 1
            continue
        kept_convs[cid] = entry
        if status == "idle":
            mkey = os.path.realpath(mount_path)
            idle_by_mount.setdefault(mkey, []).append((-last_ts, cid))

    for entries in idle_by_mount.values():
        if len(entries) <= max_idle_per_mount:
            continue
        entries.sort()
        for _neg_ts, cid in entries[max_idle_per_mount:]:
            if cid in kept_convs:
                del kept_convs[cid]
                removed_slots += 1

    data["max_idle_convs_per_mount"] = max_idle_per_mount
    data["conversations"] = kept_convs
    _atomic_write_json(state_file, data)

    return PoolPruneReport(
        max_idle_per_mount=max_idle_per_mount,
        kept_mounts=len(alive_mount_set),
        removed_mounts=sorted(dead_mount_set),
        removed_slots=removed_slots,
    )


def assess_pool_health(pool_state_path: str | Path) -> dict[str, Any]:
    """Read-only health summary for conv_pool.json or pool_state.json."""
    state_file = Path(pool_state_path)
    if not state_file.exists():
        return {
            "exists": False,
            "total_slots": 0,
            "alive_mounts": 0,
            "dead_mounts": [],
            "max_idle_per_mount": DEFAULT_MAX_IDLE_CONVS_PER_MOUNT,
        }
    data = json.loads(state_file.read_text(encoding="utf-8"))
    dead_mounts: set[str] = set()
    alive_mounts: set[str] = set()
    total_slots = 0

    if isinstance(data.get("mounts"), dict):
        for mount_path, entry in data["mounts"].items():
            slots = entry.get("slots", []) if isinstance(entry, dict) else []
            total_slots += len(slots)
            if _mount_is_alive(mount_path):
                alive_mounts.add(mount_path)
            else:
                dead_mounts.add(mount_path)
    elif isinstance(data.get("conversations"), dict):
        for entry in data["conversations"].values():
            if not isinstance(entry, dict):
                continue
            total_slots += 1
            mount_path = str(entry.get("mount_dir") or "")
            if _mount_is_alive(mount_path):
                alive_mounts.add(os.path.realpath(mount_path))
            elif mount_path:
                dead_mounts.add(mount_path)

    return {
        "exists": True,
        "total_slots": total_slots,
        "alive_mounts": len(alive_mounts),
        "dead_mounts": sorted(dead_mounts),
        "max_idle_per_mount": int(data.get("max_idle_convs_per_mount") or DEFAULT_MAX_IDLE_CONVS_PER_MOUNT),
    }
