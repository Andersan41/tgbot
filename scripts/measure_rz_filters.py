"""One-factor projections of the same frozen ICT opportunities."""
from decimal import Decimal as D

from scripts.measure_rz_baseline import (
    Control, assert_single_factor, branch_cli, portfolio, synthetic_inputs,
)
from scripts.rz_replay import rz, sign


def evidence(*, side, day_position, previous, current, decision, volume_verified,
             causal_level, reclaim, segment, tick):
    """Turn frozen detector facts into one tri-state observation per factor."""
    side = rz.Side(side)
    d1 = None if day_position is None else (
        0 <= day_position <= 1 and sign(side)*(D(".5")-day_position) > 0)
    x2 = None
    if (volume_verified is True and previous and current
            and previous.symbol == current.symbol and current.tf == previous.tf
            and current.open_ts + rz.duration(current.tf) == decision
            and previous.open_ts + rz.duration(current.tf) == current.open_ts):
        cfg = rz.RangeZoneConfig(tick_size=tick, volume_kind="trades", spike_policy="off",
                                 volume_mode="previous", vol_mult=D("1.5"), engulf_mode="body_close")
        result = rz.CandleVolumeEvaluator(cfg).evaluate(
            previous, current, side, vol_base_prev=previous.v, vol_kind="trades")
        x2 = result["volume_engulf_confirm"]
    proof = None
    if reclaim is not None and causal_level is not None and current:
        proof = bool(reclaim.get("event_id") and reclaim["symbol"] == current.symbol
                     and reclaim["segment"] == segment and reclaim["side"] == side
                     and reclaim["level"] == causal_level and reclaim["known_at"] <= decision
                     and reclaim["role_unchanged"] is True and reclaim["continuous"] is True
                     and reclaim["kind"] == "DEVIATION_RECLAIM")
    return {"d1_zone_aligned": d1, "volume_engulf_confirm": x2, "deviation_reclaim": proof}


def measure(reg, base, boundary, *, inputs=None, volume_verified=None):
    if volume_verified is None:
        volume_verified = inputs is None  # known only for the embedded test fixture
    opportunities, streams = inputs if inputs is not None else synthetic_inputs(reg)
    result = {}
    for name, factor in reg["factors"].items():
        assert_single_factor(reg["control"], reg["profiles"][name], factor)
        blocked = name == "H-004" and volume_verified is not True
        decisions = {}
        for op in opportunities:
            value = None if blocked else op.factors.get(factor)
            decisions[op.id] = "PASS" if value is True else "BLOCK" if value is False else "UNKNOWN"
        result[name] = {
            "factor": factor, "decisions": decisions, "base": base["rows"],
            "blockers": ["RZ_UNVERIFIED_VOLUME"] if blocked else [],
            "rows": [] if blocked else portfolio(opportunities, streams, boundary, Control(reg), decisions)}
    return {"variants": result}


def main(argv=None):
    branch_cli("filters", measure, argv)


if __name__ == "__main__":
    main()
