"""Shared synthetic fixtures and T3 permission checks. No live package bootstrap."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from pathlib import Path
from types import SimpleNamespace
import sys

import pytest

# scheduler.__init__ imports scanner and the live app. Load only the two new
# files by their standalone entry points, then restore the search path.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scheduler"))
try:
    import range_zone_admission as rz
    from range_zone_risk import Inputs, Limits, RiskAdapter
finally:
    del sys.path[0]

T = datetime(2025, 1, 7, 12, 0, tzinfo=timezone.utc)
HASH = "a" * 64
SYMBOL = "TEST/USDT"
ALTERNATE = "OTHER/USDT"
STAMP = rz.Stamp(SYMBOL, T, HASH, "drill-v2", 3)
REVERSAL = rz.ReversalKey(STAMP, "signal-1", "1h", "LONG")
CLEAR = {"1h": "CLEAR", "4h": "CLEAR"}
GRANT = rz.Grant(
    HASH, STAMP.release, "drill-v1", STAMP.generation, "DR_V2_CASCADE", "live",
    frozenset({SYMBOL, ALTERNATE}), T - timedelta(hours=1), T + timedelta(days=1),
    "test-operator", "synthetic-approval", (HASH,) * 3, Limits(), 2000, 20,
    rollback_tested=True, release_checked=True, matured=True, days=28, resolved=100,
    execution_verified=True, atomic_reservation_verified=True,
    stop_control_verified=True, calibration_id="test-only", costs_id="fixed-test-costs")
HEALTH = rz.Health(T, STAMP.release, HASH, 100, 1, 0, 0, True, True, True, True)


def candidate(key="one", side="LONG", stamp=STAMP, *, rr="2", tf="1h", level=None):
    sl, tp, tp1 = ((98, 106, 103) if side == "LONG" else (102, 94, 97))
    inputs = Inputs(D(100), D(sl), D(tp), D(2), D(2), "sweep", D(".61"), D(".60"),
                    D(74), "test-only", D(tp1), D(".5"))
    return rz.Plan(key, stamp, GRANT.branch, side, tf, D(rr), inputs, level)


class Bench:
    def __init__(self, grant=GRANT):
        self.now, self.grant, self.health = T, grant, HEALTH
        self.flags = grant.controls()
        self.costs = object()
        self.calls = []
        self.answer = SimpleNamespace(should_trade=True, risk_pct=.5)
        self.risk = RiskAdapter(self, self.costs, costs_id="fixed-test-costs",
                                calibration_id="test-only")

    def evaluate(self, **kwargs):
        self.calls.append(kwargs)
        return self.answer

    def open(self, **kwargs):
        options = dict(clock=lambda: self.now, read_controls=lambda: self.flags,
                       read_health=lambda: self.health, risk=self.risk)
        return rz.AdmissionLab(self.grant, **{**options, **kwargs})

    def advance(self, minutes):
        self.now += timedelta(minutes=minutes)
        self.health = replace(self.health, observed_at=self.now)
        return replace(STAMP, close=self.now)


def test_off_and_shadow_do_not_touch_baseline_or_create_storage():
    def forbidden():
        raise AssertionError("Unexpected extension access")

    with rz.AdmissionLab(read_controls=forbidden, read_health=forbidden) as off:
        assert off.reserve(STAMP, CLEAR, (candidate(),)).reason == "RZ_OFF"
        assert not off.ict_veto(REVERSAL, evidence_key=REVERSAL, branch="D1", blocked=True)
        assert off.snapshot() == {}
    with Bench(replace(GRANT, mode="shadow")).open(read_controls=forbidden) as shadow:
        assert shadow.snapshot() == {}


@pytest.mark.parametrize("changes", [
    dict(execution_verified=False), dict(atomic_reservation_verified=False),
    dict(stop_control_verified=False), dict(rollback_tested=False), dict(matured=False),
    dict(days=27), dict(resolved=99), dict(owner=""), dict(approval_id=""),
    dict(release_checked=False), dict(branch="D1"), dict(calibration_id="unknown"),
    dict(costs_id="wrong"), dict(profile_sha256=""), dict(passed_t0_t1_t2=(HASH,) * 2),
    dict(approved_limits=replace(Limits(), active=6)),
    dict(approved_limits=replace(Limits(), per_symbol=2)),
    dict(approved_limits=replace(Limits(), portfolio_pct=D("3.1"))),
])
def test_no_unreviewed_release(changes):
    with Bench(replace(GRANT, **changes)).open() as lab:
        assert lab.reserve(STAMP, CLEAR, (candidate(),)).reason == "RZ_OFF"


@pytest.mark.parametrize("change", [
    dict(symbol="UNLISTED"), dict(generation=2), dict(profile_sha256="b" * 64),
    dict(release="stale"), dict(close=T - rz.BAR), dict(close=T + rz.BAR),
    dict(close=T.replace(tzinfo=None)), dict(close=T - timedelta(seconds=1)),
])
def test_stamp_binds_task_to_release_and_current_closed_slot(change):
    with Bench().open() as lab:
        assert lab.reserve(replace(STAMP, **change), CLEAR, (candidate(),)).reason == "RZ_STALE_TASK"
        assert lab.snapshot()["orders"] == []


def test_veto_only_exact_fresh_reversal_evidence_and_verified_trace():
    grant = replace(GRANT, mode="veto", branch="D1", trace_contract_verified=True)
    b = Bench(grant)
    with b.open() as lab:
        assert lab.reserve(STAMP, CLEAR, (candidate(),)).reason == "RZ_OFF"
        for fact, branch, block in [(None, "D1", True), (REVERSAL, "H4_DEPTH", True),
                                    (replace(REVERSAL, base_key="signal-2"), "D1", True),
                                    (replace(REVERSAL, tf="4h"), "D1", True),
                                    (replace(REVERSAL, side="SHORT"), "D1", True),
                                    (REVERSAL, "D1", None), (REVERSAL, "D1", False)]:
            assert not lab.ict_veto(REVERSAL, evidence_key=fact, branch=branch, blocked=block)
        assert lab.ict_veto(REVERSAL, evidence_key=REVERSAL, branch="D1", blocked=True)
        b.flags["RZ_ENABLED"] = False
        assert not lab.ict_veto(REVERSAL, evidence_key=REVERSAL, branch="D1", blocked=True)
        assert not b.calls
    with Bench(replace(grant, trace_contract_verified=False)).open() as lab:
        assert not lab.ict_veto(REVERSAL, evidence_key=REVERSAL, branch="D1", blocked=True)


def test_no_multiple_modes_or_missing_flags_at_boot():
    for flags in ({"RZ_ENABLED": True}, {**GRANT.controls(), "RZ_FILTER_D1": "veto"},
                  {**GRANT.controls(), "RZ_ENABLED": 1}):
        with Bench().open(read_controls=lambda: flags) as lab:
            assert lab.snapshot() == {}


@pytest.mark.parametrize("short", [False, True])
def test_closed_m15_event_to_sandbox_and_revoke_before_handoff(short):
    from execution.costs import CostParams
    from test_rz_trace import trace

    flow, event = trace(short)
    assert any(ev.kind == "h1_confirm" for ev in flow.events)
    profile = event.candidate.config_hash
    grant = replace(GRANT, symbols=frozenset({event.candidate.symbol}), profile_sha256=profile,
                    passed_t0_t1_t2=(profile,) * 3, costs_id=event.plan.cost_snapshot_id,
                    valid_from=event.available_utc, until=event.available_utc + timedelta(hours=1))
    # All estimates and permissions are for this rehearsal only.
    estimate = rz.Estimate(event.candidate.candidate_id, grant.calibration_id,
                           D(".61"), D(".60"), D("74"))
    costs = CostParams()
    plan = rz.from_flow(event, grant, estimate, costs)
    b = Bench(grant)
    b.risk = RiskAdapter(b, costs, costs_id=grant.costs_id, calibration_id=grant.calibration_id)
    b.health = replace(b.health, observed_at=event.available_utc, profile_sha256=profile)
    b.now = event.available_utc
    with b.open() as lab:
        result = lab.reserve(plan.stamp, CLEAR, (plan,))
        assert result.reason == "RZ_RESERVED" and result.key == event.candidate.candidate_id
        assert plan.trigger_tf == "1h" and plan.side == ("SHORT" if short else "LONG")
        assert b.calls[0]["entry_price"] == float(event.plan.reference_entry)
        b.flags["RZ_ENABLED"] = False
        assert lab.rehearse_handoff(plan.stamp, result.key).reason == "RZ_REVOKED"
        assert lab.snapshot()["signals"] == []
    with pytest.raises(ValueError, match="RZ_UNBOUND_EVENT"):
        rz.from_flow(event, grant, replace(estimate, candidate_id="another"), costs)
