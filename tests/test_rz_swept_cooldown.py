from datetime import timedelta
from decimal import Decimal as D

import pytest

from test_rz_admission import Bench, candidate, CLEAR, STAMP, SYMBOL, T


@pytest.mark.parametrize("side,minutes,reason,dedup", [
    ("LONG", 479, "RZ_COOLDOWN", 480),
    ("SHORT", 239, "RZ_COOLDOWN", 240),
    ("SHORT", 240, "RZ_PERSISTED_COOLDOWN", None),
    ("LONG", 480, "RZ_RESERVED", None),
    ("SHORT", 480, "RZ_RESERVED", None),
])
def test_structural_cooldown_4h_even_for_hourly_trigger(side, minutes, reason, dedup):
    with Bench().open() as lab:
        with lab._tx() as con:
            con.execute("INSERT INTO signals VALUES(?, '4h', 'LONG', NULL, ?)",
                        (SYMBOL, (T - timedelta(minutes=minutes)).isoformat()))
        result = lab.reserve(STAMP, CLEAR, (candidate(side=side, tf="1h"),))
        assert (result.reason, result.dedup_minutes) == (reason, dedup)


@pytest.mark.parametrize("price,hours,side,reason", [
    ("100.15", 199, "LONG", "RZ_ALREADY_SWEPT"),
    ("99.85", 199, "LONG", "RZ_ALREADY_SWEPT"),
    ("100.16", 199, "LONG", "RZ_RESERVED"),
    ("100", 200, "LONG", "RZ_RESERVED"),
    ("100", 199, "SHORT", "RZ_RESERVED"),
])
def test_swept_level_tolerance_inclusive_ttl_exclusive(price, hours, side, reason):
    with Bench().open() as lab:
        with lab._tx() as con:
            con.execute("INSERT INTO swept VALUES(?, '4h', 'LONG', ?, ?)",
                        (SYMBOL, price, (T + timedelta(hours=200 - hours)).isoformat()))
        result = lab.reserve(STAMP, CLEAR, (candidate(side=side, level=D(100)),))
        assert result.reason == reason


def test_only_winner_causal_level_and_once_on_confirmed_fill():
    with Bench().open() as lab:
        plans = (candidate("a", level=D(91)), candidate("b", level=D(88)))
        assert lab.reserve(STAMP, CLEAR, plans).reason == "RZ_RESERVED"
        lab.rehearse_handoff(STAMP, "a")
        assert not lab.snapshot()["swept"] and not lab.snapshot()["signals"]
        lab.reconcile("a", filled=D(".4"), protected=True)
        lab.reconcile("a", filled=D(1), protected=True)
        snapshot = lab.snapshot()
        assert len(snapshot["signals"]) == len(snapshot["swept"]) == 1
        assert snapshot["swept"][0] == dict(symbol=SYMBOL, tf="4h", side="LONG",
                                             level="91", expires=(T + timedelta(hours=200)).isoformat())
