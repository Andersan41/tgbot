from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D

import pytest

from scripts.measure_rz_baseline import (
    assert_single_factor, load_registry, synth_base, synthetic_inputs,
)
from scripts.measure_rz_filters import evidence, measure
from scripts.rz_replay import rz
from scripts.rz_statistics import stamp


def test_one_difference_and_volume_blocked_separately():
    reg = load_registry()
    with pytest.raises(ValueError, match="NON_SINGLE"):
        assert_single_factor(reg["control"], dict(reg["profiles"]["H-003"], deviation_reclaim=True),
                             "d1_zone_aligned")
    base = synth_base(reg)
    result = measure(reg, base, stamp(base["boundary"]), volume_verified=False)["variants"]
    assert len(result) == 3
    assert result["H-004"]["blockers"] == ["RZ_UNVERIFIED_VOLUME"]
    assert set(result["H-004"]["decisions"].values()) == {"UNKNOWN"}
    assert not result["H-003"]["blockers"]
    assert result["H-003"]["decisions"]["SYN-1"] == "BLOCK"
    assert result["H-005"]["rows"][1]["reason"] == "RZ_FACTOR_BLOCK"
    assert result["H-005"]["rows"][0]["net_r"] == base["rows"][0]["net_r"]


def test_directional_filter_boundaries_and_unknown_proof():
    ops, bars = synthetic_inputs(load_registry())
    a = bars[ops[0].id][0]
    p = replace(a, o=D(99), c=D(98), l=D(98), h=D(99))
    b = replace(p, o=D(98), c=D(100), h=D(100), v=D(15), idx=p.idx+1,
                open_ts=p.open_ts + timedelta(minutes=15))
    t = b.open_ts + timedelta(minutes=15)
    args = dict(side="LONG", day_position=D(".5"), previous=p, current=b, decision=t,
                volume_verified=True, causal_level=D(99), segment="s", tick=D(".05"), reclaim=None)
    values = evidence(**args)
    assert values == {"d1_zone_aligned": False, "volume_engulf_confirm": False, "deviation_reclaim": None}
    args.update(current=replace(b, v=D(16)), day_position=D(".49"))
    assert evidence(**args)["volume_engulf_confirm"] and evidence(**args)["d1_zone_aligned"]
    args.update(volume_verified=False, side="SHORT")
    assert evidence(**args)["volume_engulf_confirm"] is None
    assert evidence(**args)["d1_zone_aligned"] is False


def test_unknown_keeps_ict_but_cannot_be_a_measured_skip():
    reg = load_registry()
    ops, bars = synthetic_inputs(reg)
    base = synth_base(reg)
    ops[0] = replace(ops[0], factors={})
    result = measure(reg, base, stamp(base["boundary"]), inputs=(ops, bars))["variants"]
    assert result["H-004"]["rows"] == []
    r = result["H-003"]["rows"][0]
    assert r["factor"] == "UNKNOWN" and r["technical_warning"] == "RZ_NO_CONTEXT"
    assert r["net_r"] == base["rows"][0]["net_r"]
