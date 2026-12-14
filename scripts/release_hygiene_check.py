#!/usr/bin/env python3
"""gemini-subagent 零隐私泄露发布门禁脚本（纯 Python 3.10+ 标准库，零第三方依赖）。"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import subprocess
import sys
from collections import Counter
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Iterable

EXCLUDED_DIRS = frozenset(
    {
        ".git",
        ".venv",
        ".blueprints",
        ".gemini-task",
        "__pycache__",
        ".pytest_cache",
        "node_modules",
    }
)

SAFE_HOME_USERS = frozenset(
    {"yourname", "alice", "bob", "runner", "user", "example"}
)

SAFE_EMAIL_DOMAINS = (
    "@example.com",
    "@example.org",
    "@users.noreply.github.com",
    "@localhost",
)

FORBIDDEN_FILENAMES = frozenset(
    {
        "session_state.json",
        "cookies.json",
        ".env",
        ".env.local",
        "id_rsa",
        "auth_cache.json",
    }
)

FORBIDDEN_EXTENSIONS = (".pem", ".key")

PUBLIC_UPSTREAM_ALLOWLIST = (
    "xsser/agx",
    "hejingzhouai/geminidock",
)

FIXTURE_SUPPRESSION_TAG = "# hygiene: allow-test-fixture"

RE_USER_HOME = re.compile(
    r"(?:/Users/([A-Za-z0-9._-]+)|/home/([A-Za-z0-9._-]+)|C:\\Users\\([A-Za-z0-9._-]+))"
)
RE_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
RE_GOOGLE_COOKIE = re.compile(
    r"(__Secure-1PSID|__Secure-1PSIDTS|__Secure-1PSIDCC|SAPISID|APISID|HSID|SSID)"
    r"\s*[:=]\s*[\"']?([A-Za-z0-9_.\-]{16,})"
)
RE_API_TOKENS = re.compile(
    r"(AIzaSy[0-9A-Za-z_\-]{25,}|ANboWQ[0-9A-Za-z_\-]{10,}|"
    r"ghp_[0-9A-Za-z]{30,}|github_pat_[0-9A-Za-z_]{30,}|"
    r"sk-[0-9A-Za-z_\-]{20,}|xox[baprs]-[0-9A-Za-z\-]{10,})"
)
RE_PRIVATE_KEY = re.compile(
    r"-----BEGIN (?:RSA |EC |OPENSSH |DSA |PGP )?PRIVATE KEY-----"
)
RE_HIGH_ENTROPY_ASSIGN = re.compile(
    r"(?i)\b(?:token|secret|password|cookie|apikey|api_key)\s*[:=]\s*[\"']([^\"']{24,})[\"']"
)


@dataclass(frozen=True)
class Violation:
    rule_id: str
    path: str
    line: int
    masked_match: str
    message: str


def mask_secret(value: str) -> str:
    """严格脱敏：仅保留前 4 字符与后 2 字符，中间替换为 ***REDACTED***。"""
    if len(value) <= 6:
        return "***REDACTED***"
    return f"{value[:4]}***REDACTED***{value[-2:]}"


def shannon_entropy(text: str) -> float:
    if not text:
        return 0.0
    counts = Counter(text)
    length = float(len(text))
    return -sum((c / length) * math.log2(c / length) for c in counts.values())


def _is_binary_file(file_path: Path) -> bool:
    try:
        with open(file_path, "rb") as fh:
            chunk = fh.read(8192)
        return b"\x00" in chunk
    except OSError:
        return True


def _is_under_tests_fixtures(rel_path: str) -> bool:
    norm = rel_path.replace("\\", "/").lstrip("./")
    return norm.startswith("tests/fixtures/")


def _load_deny_patterns(root: Path) -> list[str]:
    patterns: list[str] = []
    denylist_file = root / ".hygiene-denylist"
    if denylist_file.is_file():
        for line in denylist_file.read_text(encoding="utf-8", errors="ignore").splitlines():
            stripped = line.strip()
            if stripped and not stripped.startswith("#"):
                patterns.append(stripped)
    env_raw = os.environ.get("HYGIENE_DENY_PATTERNS", "")
    if env_raw:
        for part in re.split(r"[,;\n]+", env_raw):
            stripped = part.strip()
            if stripped:
                patterns.append(stripped)
    return patterns


def check_forbidden_filename(rel_path: str) -> Violation | None:
    name = Path(rel_path).name
    if name == ".env.example":
        return None
    if name in FORBIDDEN_FILENAMES or any(name.endswith(ext) for ext in FORBIDDEN_EXTENSIONS):
        return Violation(
            rule_id="HYG_006_FORBIDDEN_FILE",
            path=rel_path,
            line=0,
            masked_match=mask_secret(name),
            message=f"命中敏感状态文件名黑名单: {name}",
        )
    return None


def scan_text_lines(
    rel_path: str,
    lines: Iterable[str],
    *,
    deny_patterns: list[str],
) -> list[Violation]:
    violations: list[Violation] = []
    allow_fixture_dir = _is_under_tests_fixtures(rel_path)

    for lineno, raw_line in enumerate(lines, start=1):
        line = raw_line.rstrip("\r\n")
        has_fixture_tag = FIXTURE_SUPPRESSION_TAG in line and allow_fixture_dir

        # HYG_001: 硬编码用户目录
        for m in RE_USER_HOME.finditer(line):
            username = m.group(1) or m.group(2) or m.group(3) or ""
            if username.lower() not in SAFE_HOME_USERS:
                violations.append(
                    Violation(
                        rule_id="HYG_001_USER_HOME",
                        path=rel_path,
                        line=lineno,
                        masked_match=mask_secret(m.group(0)),
                        message="检测到硬编码本机用户家目录路径",
                    )
                )

        # HYG_002: 私有邮箱
        for m in RE_EMAIL.finditer(line):
            email = m.group(0)
            lower_email = email.lower()
            if not any(lower_email.endswith(dom) for dom in SAFE_EMAIL_DOMAINS):
                violations.append(
                    Violation(
                        rule_id="HYG_002_PRIVATE_EMAIL",
                        path=rel_path,
                        line=lineno,
                        masked_match=mask_secret(email),
                        message="检测到未脱敏私有邮箱地址",
                    )
                )

        # HYG_003: Google 会话凭证（无豁免）
        for m in RE_GOOGLE_COOKIE.finditer(line):
            violations.append(
                Violation(
                    rule_id="HYG_003_GOOGLE_COOKIE",
                    path=rel_path,
                    line=lineno,
                    masked_match=mask_secret(m.group(0)),
                    message=f"检测到 Google 会话凭证字段 {m.group(1)}",
                )
            )

        # HYG_004: 常见 API 密钥与 Token（仅 tests/fixtures/ + 标记豁免）
        if not has_fixture_tag:
            for m in RE_API_TOKENS.finditer(line):
                violations.append(
                    Violation(
                        rule_id="HYG_004_API_TOKENS",
                        path=rel_path,
                        line=lineno,
                        masked_match=mask_secret(m.group(1)),
                        message="检测到疑似 API 密钥或访问 Token",
                    )
                )

        # HYG_005: 私钥块（严禁豁免）
        for m in RE_PRIVATE_KEY.finditer(line):
            violations.append(
                Violation(
                    rule_id="HYG_005_PRIVATE_KEY",
                    path=rel_path,
                    line=lineno,
                    masked_match=mask_secret(m.group(0)),
                    message="检测到私钥块头",
                )
            )

        # HYG_007: 私有项目/仓库残留名（通过 .hygiene-denylist 或 HYGIENE_DENY_PATTERNS 注入）
        if deny_patterns:
            sanitized_line = line
            for allowed in PUBLIC_UPSTREAM_ALLOWLIST:
                sanitized_line = sanitized_line.replace(allowed, "")
            lower_sanitized = sanitized_line.lower()
            for pat in deny_patterns:
                if pat.lower() in lower_sanitized:
                    violations.append(
                        Violation(
                            rule_id="HYG_007_PRIVATE_REPO",
                            path=rel_path,
                            line=lineno,
                            masked_match=mask_secret(pat),
                            message="命中私有项目/域名黑名单关键字",
                        )
                    )

        # HYG_008: 高熵赋值兜底（仅 tests/fixtures/ + 标记豁免）
        if not has_fixture_tag:
            for m in RE_HIGH_ENTROPY_ASSIGN.finditer(line):
                val = m.group(1)
                if shannon_entropy(val) > 4.2:
                    violations.append(
                        Violation(
                            rule_id="HYG_008_HIGH_ENTROPY",
                            path=rel_path,
                            line=lineno,
                            masked_match=mask_secret(val),
                            message="检测到高熵敏感赋值字符串",
                        )
                    )

    return violations


def _is_excluded_rel(rel_path: str) -> bool:
    parts = Path(rel_path).parts
    return any(part in EXCLUDED_DIRS for part in parts)


def _collect_all_files(root: Path) -> list[str]:
    files: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in EXCLUDED_DIRS)
        for fname in sorted(filenames):
            full = Path(dirpath) / fname
            rel = str(full.relative_to(root))
            if not _is_excluded_rel(rel):
                files.append(rel)
    return files


def _collect_staged_files(root: Path) -> tuple[bool, list[str]]:
    proc = subprocess.run(
        ["git", "diff", "--cached", "--name-only", "--diff-filter=ACMR"],
        cwd=str(root),
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return False, []
    result = [
        ln.strip()
        for ln in proc.stdout.splitlines()
        if ln.strip() and not _is_excluded_rel(ln.strip())
    ]
    return True, result


def _scan_recent_history(root: Path, count: int, deny_patterns: list[str]) -> tuple[bool, list[Violation]]:
    proc = subprocess.run(
        ["git", "log", f"-n{count}", "-p", "--format=commit %H%n%B"],
        cwd=str(root),
        capture_output=True,
        text=True,
        errors="ignore",
        check=False,
    )
    if proc.returncode != 0:
        return False, []
    violations = scan_text_lines(
        f"<git-history-head-{count}>",
        proc.stdout.splitlines(),
        deny_patterns=deny_patterns,
    )
    return True, violations


def run_hygiene_scan(
    root: Path,
    *,
    staged: bool = False,
    check_history_head: int = 0,
) -> tuple[int, list[Violation], int]:
    root = root.resolve()
    if not root.is_dir():
        return 2, [], 0

    deny_patterns = _load_deny_patterns(root)
    violations: list[Violation] = []

    if staged:
        ok, rel_files = _collect_staged_files(root)
        if not ok:
            return 2, [], 0
    else:
        rel_files = _collect_all_files(root)

    for rel in rel_files:
        fname_v = check_forbidden_filename(rel)
        if fname_v is not None:
            violations.append(fname_v)
        full_path = root / rel
        if not full_path.is_file() or _is_binary_file(full_path):
            continue
        try:
            content = full_path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        violations.extend(
            scan_text_lines(rel, content.splitlines(), deny_patterns=deny_patterns)
        )

    if check_history_head > 0:
        ok, hist_v = _scan_recent_history(root, check_history_head, deny_patterns)
        if not ok:
            return 2, violations, len(rel_files)
        violations.extend(hist_v)

    exit_code = 1 if violations else 0
    return exit_code, violations, len(rel_files)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="gemini-subagent 零隐私泄露发布门禁")
    parser.add_argument("--root", default=".", help="待扫描仓库根目录")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--all", action="store_true", help="扫描全仓受控与新增文件（默认）")
    mode.add_argument("--staged", action="store_true", help="仅扫描 Git 暂存区变更文件")
    parser.add_argument("--check-history-head", type=int, default=0, help="额外扫描最近 N 个提交")
    parser.add_argument("--json", action="store_true", dest="as_json", help="输出 JSON 格式报告")
    args = parser.parse_args(argv)

    exit_code, violations, scanned_count = run_hygiene_scan(
        Path(args.root),
        staged=args.staged,
        check_history_head=args.check_history_head,
    )

    if args.as_json:
        print(
            json.dumps(
                {
                    "ok": exit_code == 0,
                    "exit_code": exit_code,
                    "scanned_files": scanned_count,
                    "violation_count": len(violations),
                    "violations": [asdict(v) for v in violations],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        if exit_code == 2:
            print("[ERROR] 无效的仓库路径或非 Git 仓库", file=sys.stderr)
        elif violations:
            for v in violations:
                loc = f"{v.path}:{v.line}" if v.line > 0 else v.path
                print(f'[FAIL] {v.rule_id} {loc} -> "{v.masked_match}" ({v.message})')
            print(f"[BLOCKED] 共扫描 {scanned_count} 个文件，发现 {len(violations)} 项隐私/凭据违规。")
        else:
            print(f"[PASS] 共扫描 {scanned_count} 个文件，零隐私泄露风险。")

    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
