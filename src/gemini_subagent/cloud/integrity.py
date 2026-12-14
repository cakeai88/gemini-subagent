"""模型保真断言守卫、48K/60K 无截断分页读取与中段截断自动续写拼装器。"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Callable

DEFAULT_MAX_TEXT_CHARS = 48000
HARD_MAX_TEXT_CHARS = 60000

_MODEL_ALIASES: dict[str, str] = {
    "4 neon": "4_neon",
    "4-neon": "4_neon",
    "4_neon": "4_neon",
    "neon": "4_neon",
    "4 carbon": "4_carbon",
    "4-carbon": "4_carbon",
    "4_carbon": "4_carbon",
    "carbon": "4_carbon",
    "hydrogen": "hydrogen",
}

_MODEL_TIER: dict[str, int] = {
    "4_neon": 3,
    "4_carbon": 2,
    "hydrogen": 1,
}


def normalize_model_name(name: str | None) -> str:
    if not name:
        return ""
    key = re.sub(r"\s+", " ", name.strip().lower())
    return _MODEL_ALIASES.get(key, key.replace("-", "_").replace(" ", "_"))


@dataclass(slots=True)
class ModelFidelityReport:
    requested: str
    actual: str
    normalized_requested: str
    normalized_actual: str
    matched: bool
    downgraded: bool
    policy: str
    thinking_depth_requested: str | None = None
    thinking_depth_actual: str | None = None


class ModelDowngradeError(RuntimeError):
    """当请求高阶模型（如 4 Neon）却静默降级至低阶模型（如 Hydrogen）且策略为 strict 时抛出。"""

    def __init__(self, report: ModelFidelityReport) -> None:
        self.report = report
        super().__init__(
            f"Silent model downgrade detected: requested={report.requested!r}, "
            f"actual={report.actual!r} (policy={report.policy})"
        )


def assert_model_fidelity(
    requested: str | None,
    actual: str | None,
    *,
    policy: str = "strict",
    thinking_depth_requested: str | None = None,
    thinking_depth_actual: str | None = None,
) -> ModelFidelityReport:
    req_norm = normalize_model_name(requested)
    act_norm = normalize_model_name(actual)
    req_tier = _MODEL_TIER.get(req_norm)
    act_tier = _MODEL_TIER.get(act_norm)

    matched = (not req_norm) or (req_norm == act_norm)
    if req_tier is not None and act_tier is not None:
        downgraded = act_tier < req_tier
    else:
        downgraded = bool(req_norm and act_norm and req_norm != act_norm and act_norm == "hydrogen")

    report = ModelFidelityReport(
        requested=requested or "",
        actual=actual or "",
        normalized_requested=req_norm,
        normalized_actual=act_norm,
        matched=matched,
        downgraded=downgraded,
        policy=policy,
        thinking_depth_requested=thinking_depth_requested,
        thinking_depth_actual=thinking_depth_actual,
    )
    if downgraded and policy == "strict":
        raise ModelDowngradeError(report)
    return report


@dataclass(slots=True)
class TextSliceResult:
    text: str
    offset: int
    returned_chars: int
    total_chars: int
    truncated: bool
    next_offset: int | None


def slice_response_text(
    full_text: str,
    *,
    max_text_chars: int = DEFAULT_MAX_TEXT_CHARS,
    offset: int = 0,
) -> TextSliceResult:
    limit = max(1000, min(HARD_MAX_TEXT_CHARS, int(max_text_chars)))
    start = max(0, int(offset))
    total = len(full_text)
    chunk = full_text[start : start + limit]
    end = start + len(chunk)
    truncated = end < total
    return TextSliceResult(
        text=chunk,
        offset=start,
        returned_chars=len(chunk),
        total_chars=total,
        truncated=truncated,
        next_offset=end if truncated else None,
    )


@dataclass(slots=True)
class TruncationReport:
    is_truncated: bool
    reasons: list[str] = field(default_factory=list)
    unclosed_fence_marker: str | None = None
    unclosed_fence_lang: str | None = None


_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})([^\s`~]*)?\s*$")
_TERMINAL_CHARS = frozenset("。！？；…」”\"'.!?)]}`")


class TruncationDetector:
    """多维度响应完整性检测：协议信号 + 代码块围栏栈 + 截断句尾。"""

    @staticmethod
    def inspect(text: str, *, finish_reason: str | None = None) -> TruncationReport:
        reasons: list[str] = []
        if finish_reason and finish_reason.upper() in ("MAX_TOKENS", "LENGTH", "TRUNCATED", "UNEXPECTED_EOF"):
            reasons.append(f"finish_reason:{finish_reason.upper()}")

        # 1. Markdown 代码块围栏开闭栈校验
        fence_marker: str | None = None
        fence_lang: str | None = None
        for line in text.splitlines():
            m = _FENCE_RE.match(line)
            if not m:
                continue
            marker, lang = m.group(1), (m.group(2) or "").strip()
            if fence_marker is None:
                fence_marker = marker
                fence_lang = lang or None
            elif marker[0] == fence_marker[0] and len(marker) >= len(fence_marker) and not lang:
                fence_marker = None
                fence_lang = None

        if fence_marker is not None:
            reasons.append(f"unclosed_code_fence:{fence_lang or 'plain'}")

        # 2. 自然语言/结构化截断句尾校验（仅在无未闭合围栏且有实质正文时检查）
        stripped = text.rstrip()
        if fence_marker is None and len(stripped) >= 20:
            last_line = stripped.splitlines()[-1].strip()
            last_char = stripped[-1]
            is_heading = last_line.startswith("#")
            if not is_heading and last_char not in _TERMINAL_CHARS:
                if last_char in (",", "，", "、", ":", "：", "(", "（", "[", "{", "\\", "-", "+"):
                    reasons.append("abrupt_punctuation_end")
                elif len(stripped) >= 80 and len(last_line) >= 24:
                    reasons.append("abrupt_sentence_end")

        return TruncationReport(
            is_truncated=bool(reasons),
            reasons=reasons,
            unclosed_fence_marker=fence_marker,
            unclosed_fence_lang=fence_lang,
        )


def merge_continuation(
    base: str,
    chunk: str,
    *,
    unclosed_fence_marker: str | None = None,
    min_overlap: int = 8,
    max_window: int = 512,
) -> str:
    """无损重叠去重拼接：自动剥离冗余代码块开围栏并消除首尾重复文本。"""
    if not chunk:
        return base
    cleaned = chunk
    if unclosed_fence_marker:
        first_nl = cleaned.find("\n")
        first_line = cleaned if first_nl == -1 else cleaned[:first_nl]
        m = _FENCE_RE.match(first_line)
        if m and m.group(1)[0] == unclosed_fence_marker[0]:
            cleaned = "" if first_nl == -1 else cleaned[first_nl + 1 :]

    tail = base[-max_window:]
    max_k = min(len(tail), len(cleaned))
    overlap = 0
    for k in range(max_k, min_overlap - 1, -1):
        if tail.endswith(cleaned[:k]):
            overlap = k
            break
    return base + cleaned[overlap:]


@dataclass(slots=True)
class AssemblyResult:
    text: str
    complete: bool
    rounds_used: int
    last_report: TruncationReport


class ContinuationAssembler:
    """自动多轮续写拼装器：检测到中段截断后锚定尾部无缝续写并收敛。"""

    def __init__(self, *, max_rounds: int = 3, anchor_chars: int = 160) -> None:
        self._max_rounds = max(0, int(max_rounds))
        self._anchor_chars = max(40, int(anchor_chars))

    def build_continuation_prompt(self, current_text: str, report: TruncationReport) -> str:
        anchor = current_text[-self._anchor_chars :]
        fence_hint = ""
        if report.unclosed_fence_marker:
            lang = report.unclosed_fence_lang or ""
            fence_hint = (
                f"当前处于未闭合的 {report.unclosed_fence_marker}{lang} 代码块内部，"
                "请勿重复输出开围栏，直接继续输出剩余代码并在代码结束时闭合围栏。"
            )
        return (
            "你上一轮输出在中段被截断。请紧接以下精确尾部锚点之后无缝继续输出剩余内容，"
            "严禁重复锚点之前的任何文字，也不要添加开场白。\n"
            f"{fence_hint}\n"
            f"<<<ANCHOR>>>\n{anchor}\n<<<END_ANCHOR>>>"
        )

    def assemble(
        self,
        initial_text: str,
        *,
        initial_finish_reason: str | None,
        continue_fn: Callable[[str], tuple[str, str | None]],
    ) -> AssemblyResult:
        text = initial_text
        report = TruncationDetector.inspect(text, finish_reason=initial_finish_reason)
        rounds = 0

        while report.is_truncated and rounds < self._max_rounds:
            prompt = self.build_continuation_prompt(text, report)
            next_chunk, next_reason = continue_fn(prompt)
            merged = merge_continuation(
                text,
                next_chunk,
                unclosed_fence_marker=report.unclosed_fence_marker,
            )
            rounds += 1
            if len(merged) <= len(text):
                # 无净增量，立即收敛防死循环
                break
            text = merged
            report = TruncationDetector.inspect(text, finish_reason=next_reason)

        return AssemblyResult(
            text=text,
            complete=not report.is_truncated,
            rounds_used=rounds,
            last_report=report,
        )
