"""Offline T3 guardrails. No clock, logger, exchange or scheduler imports."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal as D


@dataclass(frozen=True)
class Health:
    observed_at: datetime
    release: str
    profile_sha256: str
    lag_ms: int
    queue_depth: int
    audit_errors: int
    duplicates: int
    limits_ok: bool
    source_ok: bool
    stops_ok: bool
    orders_reconciled: bool

    def failure(self, now, release, profile_sha256, *, max_lag_ms, queue_limit):
        """Missing or malformed mandatory evidence is a hard failure."""
        if self.release != release or self.profile_sha256 != profile_sha256:
            return "RZ_DRIFT_VERSION"
        if not _utc(self.observed_at) or not _utc(now):
            return "RZ_CLOCK"
        if not timedelta(0) <= now - self.observed_at < timedelta(minutes=15):
            return "RZ_STALE_HEALTH"
        for value, bound, reason in (
            (self.lag_ms, max_lag_ms, "RZ_LATENCY"),
            (self.queue_depth, queue_limit - 1, "RZ_QUEUE"),
            (self.audit_errors, 0, "RZ_AUDIT_ERROR"),
            (self.duplicates, 0, "RZ_DUPLICATE"),
        ):
            if type(value) is not int or not 0 <= value <= bound:
                return reason
        for ok, reason in (
            (self.limits_ok, "RZ_LIMITS"),
            (self.source_ok, "RZ_SOURCE"),
            (self.stops_ok, "RZ_UNPROTECTED"),
            (self.orders_reconciled, "RZ_UNRESOLVED"),
        ):
            if ok is not True:
                return reason
        return None


def _utc(value):
    return isinstance(value, datetime) and value.utcoffset() == timedelta(0)


@dataclass(frozen=True)
class Window:
    profile_sha256: str
    symbols: frozenset[str]
    opportunities: int
    admitted: int
    filled: int
    # Ordered UTC hourly closes, latency in ms. T2 supplies its reference p95.
    p95: tuple[tuple[datetime, D], ...]
    # Closed outcomes only, oldest first.
    net_r: tuple[D, ...]

    def valid(self):
        return (
            bool(self.profile_sha256 and self.symbols)
            and all(type(x) is int for x in (self.opportunities, self.admitted, self.filled))
            and 0 <= self.filled <= self.admitted <= self.opportunities
            and all(isinstance(x, D) and x.is_finite() for x in self.net_r)
            and all(_utc(t) and not (t.minute or t.second or t.microsecond)
                    and isinstance(p, D) and p.is_finite() and p > 0
                    for t, p in self.p95)
            and all(a[0] < b[0] for a, b in zip(self.p95, self.p95[1:]))
        )


@dataclass(frozen=True)
class Drift:
    status: str
    reasons: tuple[str, ...]


def compare(t2: Window, current: Window, *, full_days: int) -> Drift:
    """Same cohort only. REVIEW requests a human decision and grants no access."""
    if (not t2.valid() or not current.valid() or type(full_days) is not int
            or full_days < 0 or current.symbols != t2.symbols
            or current.profile_sha256 != t2.profile_sha256):
        return Drift("DISABLE", ("RZ_COHORT",))
    triggers, missing = [], []
    if min(t2.opportunities, current.opportunities) < 100:
        missing.append("RZ_SMALL_N")
    else:
        for field in ("admitted", "filled"):
            old = D(getattr(t2, field)) / t2.opportunities
            new = D(getattr(current, field)) / current.opportunities
            if abs(new - old) > D("0.10"):
                triggers.append("RZ_DRIFT_" + field.upper())
    if (not t2.p95 or len(current.p95) < 2 or
            current.p95[-1][0] - current.p95[-2][0] != timedelta(hours=1)):
        missing.append("RZ_P95_GAP")
    elif all(p > t2.p95[-1][1] * D("1.05") for _, p in current.p95[-2:]):
        triggers.append("RZ_DRIFT_P95")
    if len(t2.net_r) < 100 or len(current.net_r) < 50:
        missing.append("RZ_MISSING_RETURNS")
    elif sum(current.net_r[-50:]) / 50 < sum(t2.net_r) / len(t2.net_r) - D("0.25"):
        triggers.append("RZ_DRIFT_NET_R")
    if full_days < 28 or len(current.net_r) < 100:
        missing.append("RZ_REVIEW_NOT_DUE")
    if triggers:
        return Drift("DISABLE", tuple(triggers))
    return Drift("HOLD" if missing else "REVIEW", tuple(missing))
