"""单账号全局并发安全上限与自适应风控退避守卫。

默认按公开发布的「单 Google 账号共用 Web + Desktop」假设实行 Fail-Closed 硬上限：
- single_account（默认）：Cloud + Desktop 合并在途并发 <= 3（Cloud <= 2，Desktop <= 2），
  错峰起步间隔 Cloud >= 1500ms、Desktop >= 3000ms，严防单账号并发过高触发 Google 风控。
- dual_account（仅在显式配置且核验为两个独立账号后启用）：每独立账号 <= 4（合计最高 4+4）。
- 任意通道命中 429 / 8 / 1030 / 1037 / 1087 / RESOURCE_EXHAUSTED / 验证码风控时，
  立即动态将全局并发压降至 1 并开启冷却窗，杜绝重试风暴。
"""

from __future__ import annotations

import hashlib
import os
import re
import threading
import time
from dataclasses import dataclass
from enum import Enum
from typing import Any


class AccountTopology(str, Enum):
    SINGLE_ACCOUNT = "single_account"
    DUAL_ACCOUNT = "dual_account"


# 经上游协议核实与线上保守经验锁定的硬安全上限（始终低于触发风控阈值）
SINGLE_ACCOUNT_MAX_TOTAL = 3
SINGLE_ACCOUNT_MAX_CLOUD = 2
SINGLE_ACCOUNT_MAX_DESKTOP = 2
SINGLE_ACCOUNT_MIN_CLOUD_STAGGER_MS = 1500
SINGLE_ACCOUNT_MIN_DESKTOP_STAGGER_MS = 3000

DUAL_ACCOUNT_MAX_TOTAL = 8
DUAL_ACCOUNT_MAX_CLOUD = 4
DUAL_ACCOUNT_MAX_DESKTOP = 4
DUAL_ACCOUNT_MIN_CLOUD_STAGGER_MS = 500
DUAL_ACCOUNT_MIN_DESKTOP_STAGGER_MS = 2000

_RATE_LIMIT_RE = re.compile(
    r"(?:\b429\b|code\s*=\s*(?:429|8|1030|1037|1087)\b|RESOURCE_EXHAUSTED|rate[_\s-]?limit|too\s+many\s+requests|recaptcha|captcha|风控|频控)",
    re.IGNORECASE,
)


def hash_account_identity(identity: str | None) -> str:
    """将账号标识单向摘要为 16 位十六进制指纹（永不记录或暴露明文邮箱）。"""
    cleaned = (identity or "").strip().lower()
    if not cleaned:
        return ""
    return hashlib.sha256(f"gemini-subagent-acct:{cleaned}".encode("utf-8")).hexdigest()[:16]


def is_rate_limit_signal(error_code: str | None, error_message: str | None) -> bool:
    """判断错误码或报错文本是否命中 Google 频控/风控信号。"""
    code = (error_code or "").strip().upper()
    if code in {"429", "8", "1030", "1037", "1087", "RESOURCE_EXHAUSTED", "ERR_RATE_LIMITED"}:
        return True
    blob = f"{error_code or ''} {error_message or ''}"
    return bool(_RATE_LIMIT_RE.search(blob))


def default_account_topology_from_env() -> AccountTopology:
    """从环境变量读取账号拓扑；默认严格回落至 single_account。"""
    raw = os.environ.get("SUBAGENT_ACCOUNT_TOPOLOGY", "single_account").strip().lower()
    if raw in ("dual", "dual_account", "isolated"):
        return AccountTopology.DUAL_ACCOUNT
    return AccountTopology.SINGLE_ACCOUNT


@dataclass(frozen=True, slots=True)
class EffectiveConcurrencyCaps:
    requested_topology: str
    effective_topology: str
    max_total_in_flight: int
    max_cloud_concurrency: int
    max_desktop_concurrency: int
    cloud_stagger_ms: int
    desktop_stagger_ms: int
    clamped: bool
    downgraded_to_single_account: bool
    risk_throttled: bool
    cooldown_remaining_sec: float
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "requested_topology": self.requested_topology,
            "effective_topology": self.effective_topology,
            "max_total_in_flight": self.max_total_in_flight,
            "max_cloud_concurrency": self.max_cloud_concurrency,
            "max_desktop_concurrency": self.max_desktop_concurrency,
            "cloud_stagger_ms": self.cloud_stagger_ms,
            "desktop_stagger_ms": self.desktop_stagger_ms,
            "clamped": self.clamped,
            "downgraded_to_single_account": self.downgraded_to_single_account,
            "risk_throttled": self.risk_throttled,
            "cooldown_remaining_sec": round(self.cooldown_remaining_sec, 2),
            "reason": self.reason,
        }


class AccountConcurrencyGuard:
    """跨通道（Cloud + Desktop）账号级全局并发护栏与自适应风控退避器。"""

    def __init__(
        self,
        *,
        cooldown_sec: float | None = None,
        enforce_min_stagger: bool = True,
    ) -> None:
        env_cd = os.environ.get("SUBAGENT_RATE_COOLDOWN_SEC", "").strip()
        if cooldown_sec is not None:
            self._cooldown_sec = max(1.0, float(cooldown_sec))
        elif env_cd:
            try:
                self._cooldown_sec = max(1.0, float(env_cd))
            except ValueError:
                self._cooldown_sec = 120.0
        else:
            self._cooldown_sec = 120.0
        self._enforce_min_stagger = enforce_min_stagger
        self._lock = threading.Lock()
        self._risk_events = 0
        self._cooldown_until_monotonic = 0.0
        self._last_risk_signal = ""

    def record_signal(self, error_code: str | None, error_message: str | None) -> bool:
        """若命中频控/风控信号则进入降速冷却态并返回 True。"""
        if not is_rate_limit_signal(error_code, error_message):
            return False
        now = time.monotonic()
        with self._lock:
            self._risk_events += 1
            # 指数退避，上限 600s
            backoff = min(600.0, self._cooldown_sec * (2 ** min(self._risk_events - 1, 3)))
            self._cooldown_until_monotonic = max(self._cooldown_until_monotonic, now + backoff)
            self._last_risk_signal = f"{error_code or ''}:{(error_message or '')[:80]}".strip(":")
        return True

    def record_success(self) -> None:
        """冷却期结束后由连续成功逐步复位风控计数。"""
        now = time.monotonic()
        with self._lock:
            if now >= self._cooldown_until_monotonic and self._risk_events > 0:
                self._risk_events = max(0, self._risk_events - 1)

    def cooldown_remaining(self) -> float:
        now = time.monotonic()
        with self._lock:
            return max(0.0, self._cooldown_until_monotonic - now)

    def snapshot(self) -> dict[str, Any]:
        rem = self.cooldown_remaining()
        with self._lock:
            return {
                "risk_throttled": rem > 0.0,
                "cooldown_remaining_sec": round(rem, 2),
                "risk_events": self._risk_events,
                "last_risk_signal": self._last_risk_signal,
            }

    def resolve_caps(
        self,
        *,
        requested_topology: AccountTopology = AccountTopology.SINGLE_ACCOUNT,
        requested_max_cloud: int = SINGLE_ACCOUNT_MAX_CLOUD,
        requested_max_desktop: int = SINGLE_ACCOUNT_MAX_DESKTOP,
        requested_max_total: int | None = None,
        requested_cloud_stagger_ms: int = SINGLE_ACCOUNT_MIN_CLOUD_STAGGER_MS,
        requested_desktop_stagger_ms: int = SINGLE_ACCOUNT_MIN_DESKTOP_STAGGER_MS,
        cloud_account_hash: str = "",
        desktop_account_hash: str = "",
        strict_dual_verify: bool = True,
        enforce_min_stagger: bool | None = None,
    ) -> EffectiveConcurrencyCaps:
        """按账号拓扑与实时风控态计算严格受控的有效并发上限。"""
        eff_topology = requested_topology
        downgraded = False
        reasons: list[str] = []

        if requested_topology == AccountTopology.DUAL_ACCOUNT:
            if cloud_account_hash and desktop_account_hash and cloud_account_hash == desktop_account_hash:
                eff_topology = AccountTopology.SINGLE_ACCOUNT
                downgraded = True
                reasons.append("检测到 Web 与 Desktop 为同一 Google 账号指纹，强制回落至 single_account 安全上限")
            elif strict_dual_verify and (not cloud_account_hash or not desktop_account_hash):
                eff_topology = AccountTopology.SINGLE_ACCOUNT
                downgraded = True
                reasons.append("未核验双端独立账号指纹，按 Fail-Closed 原则强制回落至 single_account 安全上限")

        if eff_topology == AccountTopology.SINGLE_ACCOUNT:
            hard_total = SINGLE_ACCOUNT_MAX_TOTAL
            hard_cloud = SINGLE_ACCOUNT_MAX_CLOUD
            hard_desktop = SINGLE_ACCOUNT_MAX_DESKTOP
            min_c_stagger = SINGLE_ACCOUNT_MIN_CLOUD_STAGGER_MS
            min_d_stagger = SINGLE_ACCOUNT_MIN_DESKTOP_STAGGER_MS
        else:
            hard_total = DUAL_ACCOUNT_MAX_TOTAL
            hard_cloud = DUAL_ACCOUNT_MAX_CLOUD
            hard_desktop = DUAL_ACCOUNT_MAX_DESKTOP
            min_c_stagger = DUAL_ACCOUNT_MIN_CLOUD_STAGGER_MS
            min_d_stagger = DUAL_ACCOUNT_MIN_DESKTOP_STAGGER_MS

        req_c = max(1, int(requested_max_cloud))
        req_d = max(1, int(requested_max_desktop))
        req_t = max(1, int(requested_max_total)) if requested_max_total is not None else (req_c + req_d)

        eff_c = min(req_c, hard_cloud)
        eff_d = min(req_d, hard_desktop)
        eff_t = min(req_t, hard_total, eff_c + eff_d)
        clamped = (eff_c < req_c) or (eff_d < req_d) or (eff_t < req_t) or downgraded

        use_min_stagger = self._enforce_min_stagger if enforce_min_stagger is None else enforce_min_stagger
        eff_c_stagger = max(requested_cloud_stagger_ms, min_c_stagger) if use_min_stagger else max(0, requested_cloud_stagger_ms)
        eff_d_stagger = max(requested_desktop_stagger_ms, min_d_stagger) if use_min_stagger else max(0, requested_desktop_stagger_ms)
        if eff_c_stagger > requested_cloud_stagger_ms or eff_d_stagger > requested_desktop_stagger_ms:
            clamped = True

        rem_cd = self.cooldown_remaining()
        risk_throttled = rem_cd > 0.0
        if risk_throttled:
            eff_c = 1
            eff_d = 1
            eff_t = 1
            eff_c_stagger = max(eff_c_stagger, 3000) if use_min_stagger else eff_c_stagger
            eff_d_stagger = max(eff_d_stagger, 5000) if use_min_stagger else eff_d_stagger
            clamped = True
            reasons.append(f"触发风控冷却窗（剩余 {rem_cd:.1f}s），并发强制降至 1")

        if not reasons:
            if clamped:
                reasons.append(
                    f"已按 {eff_topology.value} 硬上限钳位至 total<={eff_t}, cloud<={eff_c}, desktop<={eff_d}"
                )
            else:
                reasons.append(f"处于 {eff_topology.value} 安全并发区间内")

        return EffectiveConcurrencyCaps(
            requested_topology=requested_topology.value,
            effective_topology=eff_topology.value,
            max_total_in_flight=eff_t,
            max_cloud_concurrency=eff_c,
            max_desktop_concurrency=eff_d,
            cloud_stagger_ms=eff_c_stagger,
            desktop_stagger_ms=eff_d_stagger,
            clamped=clamped,
            downgraded_to_single_account=downgraded,
            risk_throttled=risk_throttled,
            cooldown_remaining_sec=rem_cd,
            reason="；".join(reasons),
        )
