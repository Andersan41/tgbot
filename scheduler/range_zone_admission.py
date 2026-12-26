"""T3 rehearsal only. Private transient SQLite, no network or sending API.

All permitted states below are simulated. Clocks, controls, diagnostics and
the risk evaluator are explicit dependencies. There is no default approval.
"""
from __future__ import annotations

import re
import sqlite3
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal as D
from pathlib import Path

from monitoring.range_zone_health import Drift, Health

if __package__:
    from .range_zone_risk import Inputs, Limits, RiskAdapter, finite
else:  # Test entry point avoids scheduler/__init__.py and its live imports.
    from range_zone_risk import Inputs, Limits, RiskAdapter, finite


SCENARIOS = frozenset({"DEVIATION_RECLAIM", "BREAK_AND_RETEST", "DR_V2_CASCADE"})
FILTERS = frozenset({"D1", "H4_DEPTH", "VOLUME", "ANTI_CLIMAX", "RECLAIM", "MIN_RR", "RETESTS"})
BAR = timedelta(minutes=15)
TF = "4h"


def utc(t):
    return isinstance(t, datetime) and t.utcoffset() == timedelta(0)


@dataclass(frozen=True)
class Grant:
    profile_sha256: str
    release: str
    previous_release: str
    generation: int
    branch: str
    mode: str
    symbols: frozenset[str]
    valid_from: datetime
    until: datetime
    owner: str
    approval_id: str
    passed_t0_t1_t2: tuple[str, str, str]
    approved_limits: Limits
    max_lag_ms: int
    queue_limit: int
    rollback_tested: bool = False
    release_checked: bool = False
    matured: bool = False
    days: int = 0
    resolved: int = 0
    execution_verified: bool = False
    atomic_reservation_verified: bool = False
    stop_control_verified: bool = False
    calibration_id: str = ""
    costs_id: str = ""
    trace_contract_verified: bool = False
    ob_first_2_7: bool = False

    def valid(self):
        if (not all(isinstance(s, str) and s.strip() for s in (
                self.release, self.previous_release, self.owner, self.approval_id))
                or not isinstance(self.profile_sha256, str)
                or not re.fullmatch("[0-9a-f]{64}", self.profile_sha256)
                or self.passed_t0_t1_t2 != (self.profile_sha256,) * 3
                or not isinstance(self.symbols, frozenset) or not self.symbols
                or not all(isinstance(s, str) and s.strip() for s in self.symbols)
                or not utc(self.valid_from) or not utc(self.until)
                or not self.valid_from < self.until
                or not all(type(i) is int and i > 0 for i in
                           (self.generation, self.max_lag_ms, self.queue_limit,
                            self.days, self.resolved))
                or self.days < 28 or self.resolved < 100
                or not all(x is True for x in
                           (self.release_checked, self.rollback_tested, self.matured))
                or not isinstance(self.approved_limits, Limits)
                or not self.approved_limits.bounded_by(Limits())):
            return False
        if self.mode == "veto":
            return (self.branch in FILTERS and self.trace_contract_verified is True
                    and self.ob_first_2_7 is False)
        return (self.mode == "live" and self.branch in SCENARIOS
                and all(x is True for x in (self.execution_verified,
                                            self.atomic_reservation_verified,
                                            self.stop_control_verified))
                and bool(self.calibration_id and self.costs_id)
                and (self.ob_first_2_7 is False or
                     (self.ob_first_2_7 is True and self.branch == "DR_V2_CASCADE")))

    def controls(self):
        """Expected reduced control snapshot. Additional modes must stay off."""
        return {
            "RZ_ENABLED": True, "RZ_SHADOW_AUDIT": True, "RZ_LIVE_ALLOWED": True,
            "RZ_REVERSAL_TAGS": self.mode == "veto",
            "RZ_PROFILE_SHA256": self.profile_sha256,
            **{"RZ_SCENARIO_" + k: self.mode if k == self.branch else "off" for k in SCENARIOS},
            **{"RZ_FILTER_" + k: self.mode if k == self.branch else "off" for k in FILTERS},
        }


@dataclass(frozen=True)
class Stamp:
    symbol: str
    close: datetime
    profile_sha256: str
    release: str
    generation: int


@dataclass(frozen=True)
class Plan:
    candidate_id: str
    stamp: Stamp
    branch: str
    side: str
    trigger_tf: str
    rr_net: D
    risk: Inputs
    causal_level: D | None = None
    kind: str = "FVG"


@dataclass(frozen=True)
class ReversalKey:
    stamp: Stamp
    base_key: str
    tf: str
    side: str


@dataclass(frozen=True)
class Estimate:
    candidate_id: str
    source: str
    p_tp: D
    confidence: D
    mss_quality: D


def _same_frozen(actual, stored):
    """Поле кандидата против его замороженной JSON-копии (A3).

    Эквивалентные представления: Decimal — «1.5», 1.5 и D("1.5"); UTC —
    любой осознанный формат одного и того же момента («…Z», «…+00:00»).
    Числа и строки, не сводимые к значению поля, — расхождение.
    """
    if (actual is None) != (stored is None):
        return False
    if actual is None:
        return True
    if isinstance(actual, D):
        if isinstance(stored, bool) or not isinstance(stored, (str, int, float, D)):
            return False
        try:
            return D(str(stored)) == actual
        except (ValueError, ArithmeticError):
            return False
    if isinstance(actual, datetime):
        if not isinstance(stored, str):
            return False
        try:
            moment = datetime.fromisoformat(stored)
        except ValueError:
            return False
        return (moment.utcoffset() is not None and actual.utcoffset() is not None
                and moment == actual)
    return type(stored) is str and stored == actual


def from_flow(event, grant, estimate, costs, *, causal_level=None) -> Plan:
    """Bind a published decision to its reviewed estimate and frozen costs.

    Accept no baseline ICT event, cancellation, stale profile or partial
    execution data. The resulting plan still needs reserve and handoff checks.

    A3: the candidate, the saved decision, its metadata copy and the frozen
    plan must agree — branch, entry kind, deadline, prices, shares, min RR,
    cap, protection source, costs and identity/profile binding, Decimal and
    UTC equivalents included — before anything can be reserved. LIMIT is a
    shadow branch (T1/T2): a live plan (T3) is never produced from it — a
    consistent LIMIT is rejected here with RZ_SHADOW_LIMIT before risk and
    reserve, while a disagreement still fails as RZ_UNBOUND_EVENT /
    RZ_PLAN_MISMATCH.
    """
    data, cand, p = event.as_dict(), event.candidate, event.plan
    d = data.get("decision", {})
    quality = d.get("quality", {})

    def full(tf):
        row = quality.get(tf) if isinstance(quality, dict) else None
        return (isinstance(row, dict) and row.get("status") == "FULL"
                and row.get("present") == {"4h": 16, "1h": 4}.get(tf))

    if (not grant.valid() or grant.mode != "live" or not cand or not p
            or event.kind != "candidate" or data.get("kind") != "candidate"
            or not event.event_id or event.event_id != data.get("event_id")
            or not data.get("cause_ids") or data.get("eligible") is not True
            or d.get("allowed") is not True or not d.get("plan")
            or data.get("partial_htf_bucket") is not False
            or not full("4h") or not full(cand.tf.value)
            or d.get("config_hash") != grant.profile_sha256
            or data.get("config_hash") != grant.profile_sha256
            or cand.config_hash != grant.profile_sha256
            or cand.symbol not in grant.symbols
            or data.get("symbol") != cand.symbol or data.get("tf") != cand.tf.value
            or data.get("segment_id") != cand.segment_id
            or data.get("side") != cand.side.value
            or data.get("candidate_id") != cand.candidate_id
            or d.get("candidate_id") != cand.candidate_id
            or d.get("scenario") != "SCENARIO_" + grant.branch
            or cand.scenario_id.value != d.get("scenario")
            or event.available_utc != cand.as_of_utc
            or p.earliest_open_utc != event.available_utc
            or estimate.candidate_id != cand.candidate_id
            or estimate.source != grant.calibration_id
            or p.cost_snapshot_id != grant.costs_id):
        raise ValueError("RZ_UNBOUND_EVENT")
    # A3: решение, его копия в metadata и замороженный план обязаны
    # совпадать с кандидатом — иначе условие недоказуемо и план
    # отклоняется до резервирования, а не исполняется мягче.
    if (data.get("metadata") or {}).get("rz") != d:
        raise ValueError("RZ_UNBOUND_EVENT")
    # A3 (R1): ветвь решения обязана совпадать с candidate.variant_id
    # самого объекта события — подмена branch в JSON не делает план
    # доказуемым (и не ослабляет trend/counter правила).
    if (not isinstance(cand.variant_id, str) or not cand.variant_id
            or d.get("branch") != cand.variant_id):
        raise ValueError("RZ_UNBOUND_EVENT")
    frozen = d["plan"]
    if not isinstance(frozen, dict):
        raise ValueError("RZ_PLAN_MISMATCH")
    for name, value in (
            ("entry_kind", p.entry_kind.value),
            ("reference_entry", p.reference_entry),
            ("limit_price", p.limit_price),
            ("earliest_open_utc", p.earliest_open_utc),
            ("limit_deadline_utc", p.limit_deadline_utc),
            ("sl_raw", p.sl_raw),
            ("sl_source", p.sl_source),
            ("atr_4h", p.atr_4h),
            ("structural_target", p.structural_target),
            ("sl", p.sl),
            ("tp1", p.tp1),
            ("tp2", p.tp2),
            ("partial_share", p.partial_share),
            ("min_rr", p.min_rr),
            ("max_rr_cap", p.max_rr_cap),
            ("cost_snapshot_id", p.cost_snapshot_id)):
        if name not in frozen or not _same_frozen(value, frozen[name]):
            raise ValueError("RZ_PLAN_MISMATCH")
    if frozen.get("cost_snapshot_id") != grant.costs_id:
        raise ValueError("RZ_PLAN_MISMATCH")
    # A3 (R1): LIMIT — теневая ветвь (T1/T2); в live-план и резерв T3 не
    # проходит: конвертация для live отклоняет его до риска и резерва,
    # чтобы теневой LIMIT не мог получить RZ_RESERVED и запись сигнала.
    if p.entry_kind.value == "limit":
        raise ValueError("RZ_SHADOW_LIMIT")
    for f in d.get("filters", ()):
        if f["blocks_live"] or (f["mode"] in ("live", "veto") and f["result"] == "UNKNOWN"):
            raise ValueError("RZ_BLOCKED_EVENT")
    entry = p.reference_entry
    risk = abs(entry - p.sl)
    rate = D(str(costs.round_trip_rate))
    if risk <= 0 or entry <= 0 or not finite(rate) or rate < 0:
        raise ValueError("RZ_BAD_COSTS_OR_RISK")
    sign = 1 if cand.side.value == "LONG" else -1
    gain = sign * ((1 - p.partial_share) * (p.tp2 - entry)
                   + p.partial_share * ((p.tp1 or entry) - entry))
    round_trip = entry * rate
    net = (gain - round_trip) / (risk + round_trip)
    if net < p.min_rr:
        raise ValueError("RZ_RR_NET_LOW")
    inputs = Inputs(entry, p.sl, p.tp2, p.atr_4h, 100 * p.atr_4h / entry, p.sl_source,
                    estimate.p_tp, estimate.confidence, estimate.mss_quality,
                    estimate.source, p.tp1, p.partial_share)
    stamp = Stamp(cand.symbol, event.available_utc, cand.config_hash,
                  grant.release, grant.generation)
    zones = data.get("zones") or ()
    kind = zones[-1]["zone_kind"] if zones else "LEVEL"
    return Plan(cand.candidate_id, stamp, grant.branch, cand.side.value, cand.tf.value,
                net, inputs, causal_level, kind)


@dataclass(frozen=True)
class Decision:
    reason: str
    key: str = ""
    lost: tuple[tuple[str, str], ...] = ()
    dedup_minutes: int | None = None


def dedup_block_window(last_signal_time, now, last_direction, new_direction,
                       timeframe, base_cooldown_minutes, cooldown_tf_multiplier):
    """Pure stand-in for strategy.signal_evaluator (which imports settings)."""
    window = max(base_cooldown_minutes,
                 int({"1h": 60, "4h": 240}[timeframe] * cooldown_tf_multiplier))
    if last_direction != new_direction:
        window //= 2
    return window if now - last_signal_time < timedelta(minutes=window) else None


def choose(plans, grant):
    """Rank once. An actual risk rejection must not promote the runner-up."""
    if len({p.side for p in plans}) > 1:
        return None, tuple((p.candidate_id, "RZ_SIDE_CONFLICT") for p in plans)
    ranked = sorted(plans, key=lambda p: (
        grant.ob_first_2_7 and p.kind != "OB", -p.rr_net, p.candidate_id))
    return ranked[0], tuple((p.candidate_id, "RZ_LOST_PRIORITY") for p in ranked[1:])


_SCHEMA = """
CREATE TABLE control (enabled INTEGER, reason TEXT, at_utc TEXT);
INSERT INTO control VALUES(1, '', '');
CREATE TABLE orders (
    key TEXT PRIMARY KEY, source TEXT, symbol TEXT, side TEXT, slot TEXT,
    state TEXT, risk TEXT, level TEXT, filled TEXT DEFAULT '0',
    protected INTEGER DEFAULT 0, cancel_requested INTEGER DEFAULT 0
);
CREATE UNIQUE INDEX one_symbol ON orders(symbol)
    WHERE state NOT IN ('ABORTED', 'CANCELLED', 'CLOSED');
CREATE TABLE consumed (symbol TEXT, slot TEXT, PRIMARY KEY(symbol, slot));
CREATE TABLE signals (symbol TEXT, tf TEXT, side TEXT, sent TEXT, created TEXT);
CREATE TABLE swept (symbol TEXT, tf TEXT, side TEXT, level TEXT, expires TEXT);
CREATE TABLE pnl (day TEXT, pct TEXT);
CREATE TABLE events (at_utc TEXT, key TEXT, reason TEXT);
"""


class AdmissionLab:
    """One grant per release. No connection string, user database or re-enable method."""

    def __init__(self, grant=None, *, clock=None, read_controls=None,
                 read_health=None, risk=None, dedup=dedup_block_window, limits=Limits()):
        self._grant = grant
        self._clock = clock
        self._controls = read_controls
        self._health = read_health
        self._risk = risk
        self._dedup = dedup
        self._limits = limits
        self._tmp = None
        self._failed = False
        if (not isinstance(grant, Grant) or not grant.valid()
                or not isinstance(limits, Limits) or not limits.bounded_by(grant.approved_limits)):
            return
        if grant.mode == "live" and not self._risk_matches():
            return
        # Initial OFF does not create even a shadow queue or database.
        if not self._match_controls():
            return
        self._tmp = tempfile.TemporaryDirectory(prefix="rz-admission-drill-")
        try:
            with self._tx() as con:
                con.executescript(_SCHEMA)
        except sqlite3.Error:
            self.close()

    def _risk_matches(self):
        return (isinstance(self._risk, RiskAdapter)
                and self._risk.calibration_id == self._grant.calibration_id
                and self._risk.costs_id == self._grant.costs_id)

    def _match_controls(self):
        try:
            actual = self._controls()
            expected = self._grant.controls()
            return (isinstance(actual, dict) and actual == expected and
                    all(type(actual[k]) is type(v) for k, v in expected.items()))
        except Exception:
            return False

    @contextmanager
    def _tx(self):
        # A separate connection per operation exercises SQLite writer isolation.
        con = sqlite3.connect(Path(self._tmp.name) / "rehearsal.sqlite", timeout=3)
        con.row_factory = sqlite3.Row
        try:
            with con:
                con.execute("BEGIN IMMEDIATE")
                yield con
        finally:
            con.close()

    def __enter__(self):
        return self

    def __exit__(self, *unused):
        self.close()

    def close(self):
        if self._tmp is not None:
            self._tmp.cleanup()
            self._tmp = None

    def _revoke(self, con, now, reason):
        con.execute("UPDATE control SET enabled=0, reason=?, at_utc=? WHERE enabled=1",
                    (reason, now.isoformat()))
        # Unsent tasks can be dropped. Unknown or partly executed orders retain
        # the entire reservation until independent cancellation confirmation.
        con.execute("UPDATE orders SET state='ABORTED' WHERE source='RZ' AND state='RESERVED'")
        con.execute("""UPDATE orders SET cancel_requested=1 WHERE source='RZ'
                       AND state IN ('UNCONFIRMED','PARTIAL')""")
        return reason

    def _guard(self, con, stamp):
        g = self._grant
        if not con.execute("SELECT enabled FROM control").fetchone()[0]:
            return "RZ_OFF"
        now = self._clock()
        if not utc(now):
            raise ValueError("RZ_CLOCK")
        if not self._match_controls():
            return self._revoke(con, now, "RZ_REVOKED")
        if not g.valid_from <= now < g.until:
            return self._revoke(con, now, "RZ_WINDOW")
        if g.mode == "live" and not self._risk_matches():
            return self._revoke(con, now, "RZ_SOURCE")
        try:
            h = self._health()
            failure = (h.failure(now, g.release, g.profile_sha256,
                                 max_lag_ms=g.max_lag_ms, queue_limit=g.queue_limit)
                       if isinstance(h, Health) else "RZ_HEALTH_UNKNOWN")
        except Exception:
            failure = "RZ_HEALTH_UNKNOWN"
        if failure:
            return self._revoke(con, now, failure)
        # Expire only work that never crossed even the mock handoff.
        # An uncertain order is not a stale job and must retain its reserve.
        con.execute("""UPDATE orders SET state='ABORTED' WHERE source='RZ'
                       AND state='RESERVED' AND slot<=?""", ((now - BAR).isoformat(),))
        if stamp is None:  # cycle heartbeat, without an entry
            return None
        if (not isinstance(stamp, Stamp) or stamp.symbol not in g.symbols
                or stamp.profile_sha256 != g.profile_sha256 or stamp.release != g.release
                or type(stamp.generation) is not int or stamp.generation != g.generation
                or not utc(stamp.close) or stamp.close.minute % 15
                or stamp.close.second or stamp.close.microsecond
                or stamp.close < g.valid_from or not timedelta(0) <= now - stamp.close < BAR):
            return "RZ_STALE_TASK"
        return None

    def _run(self, action):
        if not self._tmp or self._failed:
            return Decision("RZ_OFF")
        try:
            with self._tx() as con:
                result = action(con)
                con.execute("INSERT INTO events VALUES(?,?,?)",
                            (self._clock().isoformat(), result.key, result.reason))
                return result
        except (sqlite3.Error, ArithmeticError, ValueError, TypeError, AttributeError,
                RuntimeError, OSError):
            self._failed = True
            return Decision("RZ_STORAGE_OR_INPUT_FAILURE")

    def heartbeat(self, drift: Drift | None = None):
        def check(con):
            reason = self._guard(con, None)
            if reason:
                return Decision(reason)
            if drift is not None and drift.status not in ("HOLD", "REVIEW"):
                return Decision(self._revoke(con, self._clock(), "RZ_DRIFT"))
            return Decision("RZ_MONITOR_ONLY")
        return self._run(check)

    def stop(self):
        return self._run(lambda con: Decision(self._revoke(con, self._clock(), "RZ_KILL")))

    def ict_veto(self, key, *, evidence_key, branch, blocked):
        """False preserves the complete baseline path. No synthetic trace gate."""
        if (not self._tmp or self._grant.mode != "veto" or blocked is not True
                or branch != self._grant.branch or not isinstance(key, ReversalKey)
                or not isinstance(key.stamp, Stamp) or not key.base_key
                or key.tf not in ("1h", "4h") or key.side not in ("LONG", "SHORT")
                or evidence_key != key):
            return False
        def check(con):
            reason = self._guard(con, key.stamp)
            return Decision(reason or "RZ_VETO", key.base_key)
        return self._run(check).reason == "RZ_VETO"

    def reserve(self, stamp: Stamp, ict: dict[str, str], plans: tuple[Plan, ...]):
        """Take finalized results of both base scans of this symbol and close."""
        def arbitrate(con):
            reason = self._guard(con, stamp)
            if reason:
                return Decision(reason)
            g = self._grant
            if g.mode != "live" or not isinstance(stamp, Stamp):
                return Decision("RZ_OFF")
            if not isinstance(ict, dict) or set(ict) != {"1h", "4h"}:
                return Decision("RZ_BASE_INCOMPLETE")
            slot = stamp.close.isoformat()
            if not con.execute("INSERT OR IGNORE INTO consumed VALUES(?,?)",
                               (stamp.symbol, slot)).rowcount:
                return Decision("RZ_SLOT_CONSUMED")
            if "SAVED" in ict.values():
                return Decision("RZ_BASE_PRIORITY")
            if any(value != "CLEAR" for value in ict.values()):
                return Decision("RZ_BASE_INCOMPLETE")
            if (not plans or any(p.stamp != stamp or p.branch != g.branch or
                                 not isinstance(p.candidate_id, str) or not p.candidate_id.strip()
                                 or p.side not in ("LONG", "SHORT")
                                 or p.trigger_tf not in ("1h", "4h")
                                 or (p.causal_level is not None and
                                     (not finite(p.causal_level) or p.causal_level <= 0))
                                 for p in plans)):
                return Decision("RZ_BAD_PLAN")
            if len({p.candidate_id for p in plans}) != len(plans):
                return Decision("RZ_DUPLICATE")
            eligible = tuple(p for p in plans
                             if finite(p.rr_net) and p.rr_net >= self._limits.min_rr_net)
            if not eligible:
                return Decision("RZ_RR_NET_LOW")
            winner, lost = choose(eligible, g)
            lost += tuple((p.candidate_id, "RZ_RR_NET_LOW") for p in plans if p not in eligible)
            if winner is None:
                return Decision("RZ_SIDE_CONFLICT", lost=lost)
            return self._reserve_one(con, winner, lost)
        return self._run(arbitrate)

    def _reserve_one(self, con, p, lost):
        key, symbol, now = p.candidate_id, p.stamp.symbol, self._clock()
        limits = self._limits

        def deny(reason, window=None):
            return Decision(reason, key, lost, window)

        if con.execute("SELECT 1 FROM orders WHERE key=?", (key,)).fetchone():
            return deny("RZ_DUPLICATE")
        rows = con.execute("""SELECT * FROM orders
                              WHERE state NOT IN ('ABORTED','CANCELLED','CLOSED')""").fetchall()
        if any(r["symbol"] == symbol for r in rows):
            return deny("RZ_SYMBOL_BUSY")
        if len(rows) >= limits.active:
            return deny("RZ_ACTIVE_LIMIT")
        amounts = [D(r["risk"]) for r in rows]
        if any(not finite(x) or x <= 0 for x in amounts):
            return deny("RZ_UNKNOWN_RISK")
        total = sum(amounts, D(0))
        directional = sum((amount for amount, r in zip(amounts, rows)
                           if r["side"] == p.side), D(0))
        realized = sum((D(row[0]) for row in con.execute(
            "SELECT pct FROM pnl WHERE day=?", (now.date().isoformat(),))), D(0))
        if not finite(realized) or realized <= -limits.daily_loss_pct:
            return deny("RZ_DAILY_LIMIT")

        # Structural TF is 4h even for an hourly confirmation.
        last = con.execute("""SELECT * FROM signals WHERE symbol=? AND tf=?
                             ORDER BY COALESCE(sent,created) DESC LIMIT 1""",
                           (symbol, TF)).fetchone()
        if last:
            sent = datetime.fromisoformat(last["sent"] or last["created"])
            window = self._dedup(sent, now, last["side"], p.side, TF, 45, 2.0)
            if window is not None:
                return deny("RZ_COOLDOWN", window)
            if now - sent < timedelta(minutes=480):
                return deny("RZ_PERSISTED_COOLDOWN")
        if p.causal_level is not None:
            tol = p.causal_level * D("0.0015")
            levels = con.execute("""SELECT level FROM swept
                                  WHERE symbol=? AND tf=? AND side=? AND expires>?""",
                                 (symbol, TF, p.side, now.isoformat()))
            if any(abs(D(r[0]) - p.causal_level) <= tol for r in levels):
                return deny("RZ_ALREADY_SWEPT")
        assessment = self._risk.assess(p.risk, p.side, limits, len(rows), total)
        amount = assessment.risk_pct
        if amount is None:
            return deny(assessment.reason)
        if directional + amount > limits.directional_pct:
            return deny("RZ_DIRECTIONAL_LIMIT")
        # Also check after the evaluator, inside this same transaction.
        reason = self._guard(con, p.stamp)
        if reason:
            return deny(reason)
        con.execute("""INSERT INTO orders(key,source,symbol,side,slot,state,risk,level)
                       VALUES(?,'RZ',?,?,?,'RESERVED',?,?)""",
                    (key, symbol, p.side, p.stamp.close.isoformat(), str(amount),
                     str(p.causal_level) if p.causal_level is not None else None))
        return Decision("RZ_RESERVED", key, lost)

    def rehearse_handoff(self, stamp: Stamp, key: str):
        """Only simulate an unacknowledged entry. Does not expose any IO adapter."""
        def update(con):
            reason = self._guard(con, stamp)
            if reason:
                return Decision(reason)
            if not isinstance(stamp, Stamp):
                return Decision("RZ_STALE_TASK")
            changed = con.execute("""UPDATE orders SET state='UNCONFIRMED'
                                  WHERE key=? AND symbol=? AND slot=? AND state='RESERVED'
                                  AND source='RZ'""", (key, stamp.symbol, stamp.close.isoformat()))
            return Decision("RZ_UNCONFIRMED" if changed.rowcount else "RZ_NO_RESERVE", key)
        return self._run(update)

    def reconcile(self, key: str, *, filled: D, protected: bool, cancelled=False):
        """Cumulative fills can arrive even after revocation. Protect them first."""
        def update(con):
            row = con.execute("SELECT * FROM orders WHERE key=? AND source='RZ'", (key,)).fetchone()
            if (row is None or row["state"] not in ("UNCONFIRMED", "PARTIAL")
                    or type(cancelled) is not bool or type(protected) is not bool
                    or not finite(filled) or not D(row["filled"]) <= filled <= 1):
                return Decision("RZ_RECONCILE_DENIED", key)
            now = self._clock()
            state = ("CANCELLED" if cancelled and not filled else
                     "OPEN" if cancelled or filled == 1 else
                     "PARTIAL" if filled else "UNCONFIRMED")
            if filled and not D(row["filled"]):
                # One successful entry, one cooldown, one causal sweep.
                con.execute("INSERT INTO signals VALUES(?,?,?,?,?)",
                            (row["symbol"], TF, row["side"], now.isoformat(), now.isoformat()))
                if row["level"] is not None:
                    con.execute("INSERT INTO swept VALUES(?,?,?,?,?)",
                                (row["symbol"], TF, row["side"], row["level"],
                                 (now + timedelta(hours=4 * 50)).isoformat()))
            con.execute("""UPDATE orders SET filled=?, protected=?, state=?,
                          cancel_requested=CASE WHEN ? IN ('OPEN','CANCELLED') THEN 0
                                                ELSE cancel_requested END WHERE key=?""",
                        (str(filled), protected, state, state, key))
            if filled and not protected:
                return Decision(self._revoke(con, now, "RZ_UNPROTECTED"), key)
            return Decision("RZ_" + state, key)
        return self._run(update)

    def confirm_protection(self, key: str):
        """Accept verified protection of an existing fill even after shutdown."""
        def confirm(con):
            changed = con.execute("""UPDATE orders SET protected=1 WHERE key=? AND
                                  source='RZ' AND state IN ('OPEN','PARTIAL')""", (key,))
            return Decision("RZ_PROTECTED" if changed.rowcount else "RZ_NO_FILL", key)
        return self._run(confirm)

    def snapshot(self):
        """Read the private sandbox even after the permission has been withdrawn."""
        if not self._tmp:
            return {}
        with self._tx() as con:
            return {table: [dict(r) for r in con.execute(f"SELECT * FROM {table}")]
                    for table in ("control", "orders", "signals", "swept", "events")}

    def rollback_record(self):
        snapshot = self.snapshot()
        if not snapshot or snapshot["control"][0]["enabled"]:
            raise ValueError("RZ_NO_ROLLBACK")
        control = snapshot["control"][0]
        risks = [f"- {r['symbol']} / {r['source']} / {r['key']} / {r['state']} / "
                 f"{r['risk']}% / защита {r['protected']} / отмена остатка {r['cancel_requested']}"
                 for r in snapshot["orders"] if r["state"] not in ("ABORTED", "CANCELLED", "CLOSED")]
        last = next((e["at_utc"] for e in reversed(snapshot["events"])
                     if e["reason"] in ("RZ_RESERVED", "RZ_VETO")), "нет")
        return ("# Учение T3 · синтетический стенд\n\n"
                f"Ответственный {self._grant.owner}. Последний допуск {last}.\n\n"
                f"Сборка {self._grant.release}, резервная {self._grant.previous_release}, "
                f"поколение {self._grant.generation}, профиль {self._grant.profile_sha256}.\n\n"
                f"Отключение {control['at_utc']} по причине {control['reason']}.\n\n"
                "## Открытые риски\n\n" + ("\n".join(risks) or "Нет.") +
                "\n\nОставить OFF. Сверить остатки и защиту. Для нового допуска нужен отдельный выпуск.\n")
