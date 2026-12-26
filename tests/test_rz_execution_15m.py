"""M15 fixtures exercise model time and event precedence, including long/short."""
from dataclasses import replace
from decimal import Decimal as D

import pytest

from scripts.rz_replay import STEP, TTL, replay, rz

T = rz.utc(2026, 1, 1, 12)
TICK = D(".05")


def plan(limit=False, split=False):
    return rz.Plan(rz.Entry.LIMIT if limit else rz.Entry.NEXT_OPEN, D(100),
                   D(100) if limit else None, T, T + 4 * STEP if limit else None,
                   D(99), "swing_point", D(1), D(104), D(99), D(102) if split else None,
                   D(104), D(".5") if split else D(0), D("1.5"), D(6), "synthetic")


def bar(idx, o=100, h=101, l=100, c=100):
    t = T + idx * STEP
    return rz.Bar("SYN", rz.TF.M15, int(t.timestamp()) // 900, t,
                  *(D(str(v)) for v in (o, h, l, c)), None, present_15m=1)


def sim(rows, *, limit=False, split=False, short=False, **kw):
    p = plan(limit, split)
    if short:
        rows = [replace(x, o=200-x.o, h=200-x.l, l=200-x.h, c=200-x.c) for x in rows]
        p = replace(p, sl=D(101), tp2=D(96), tp1=D(98) if split else None)
    return replay(p, "SHORT" if short else "LONG", rows, tick=TICK,
                  signal_close=D(99 if short else 101), **kw)


@pytest.mark.parametrize("short", [False, True])
def test_next_open_and_closed_clock(short):
    rows = [bar(-1, h=111), bar(0, h=104, l=99)]
    assert sim(rows, short=short, as_of=T).fill is None
    r = sim(rows, short=short, as_of=T + STEP)
    assert (r.reason, r.filled_at, r.exit_at, r.net_r) == ("SL", T, T+STEP, -1)


@pytest.mark.parametrize("short", [False, True])
def test_limit_ttl_and_touch(short):
    no = [bar(i, 101, 102, "100.05", 101) for i in range(4)]
    assert sim(no[:3], limit=True, short=short, as_of=T+3*STEP).status == "PENDING"
    assert sim(no + [bar(4)], limit=True, short=short).status == "UNFILLED"
    r = sim(no[:3] + [bar(3, 101, 104), bar(4, h=104)], limit=True, short=short)
    assert "LIMIT_TOUCH" in r.flags and "AMBIGUOUS_TOUCH" in r.flags
    assert r.filled_at == T + 3*STEP and r.exit_at == T + 5*STEP
    assert sim([bar(0, h=104, l=99)], limit=True, short=short).net_r == -1


@pytest.mark.parametrize("short", [False, True])
def test_open_price_priority(short):
    r = sim([bar(0), bar(1, 105, 106, 98)], short=short, split=True)
    assert r.reason == "TP2" and r.exit_at == T+STEP and r.net_r == 3
    assert sim([bar(0), bar(1, 98, 106, 98)], short=short).net_r == -2
    r = sim([bar(0, h=104)], short=short, split=True)
    assert r.reason == "BE" and r.net_r == 1
    assert [x.reason for x in r.legs] == ["TP1", "BE"]
    assert sim([bar(0), bar(1, 102, 104, 99)], short=short, split=True).net_r == 1


def test_gap_limit_and_cancel():
    r = sim([bar(0, 98, 104, 97)], limit=True)
    assert r.net_r == 0 and r.risk_pct == 1 and "RZ_GAP_THROUGH_SL" in r.flags
    assert sim([bar(0, "99.5", 103, 99)], limit=True).fill == D("99.5")
    assert sim([bar(0)], limit=True, cancel_at=T).status == "CANCELLED"
    assert sim([bar(0, 101, 104, 101, 101)], limit=True).reason == "RZ_TARGET_FIRST"
    assert replay(plan(True), "LONG", [bar(0)], signal_close=D(100), tick=TICK).reason == "RZ_LIMIT_SIDE"
    assert replay(plan(True), "LONG", [bar(-1, c=101), bar(0)], tick=TICK).fill == 100


def test_gaps_and_maturity():
    assert sim([bar(1)]).reason == "RZ_DATA_GAP"
    assert sim([bar(0), bar(2)]).status == "CENSORED_GAP"
    assert sim([bar(0)]).status == "CENSORED_END"
    assert sim([bar(0)], as_of=T+2*STEP).status == "CENSORED_GAP"
    rows = [bar(i) for i in range(TTL // STEP)]
    assert sim(rows).status == "CENSORED_TTL"
    assert sim(rows[:-1] + [bar(len(rows)-1, h=104)]).net_r == 4
    assert sim([bar(0, h=102)], split=True, as_of=T+STEP).status == "RESOLVED"
    pending = sim([bar(0), bar(1, 101, 103, 101, 102)], split=True)
    assert len(pending.legs) == 1 and pending.net_r is None


def test_bad_stream_or_tick():
    with pytest.raises(ValueError, match="STREAM"):
        sim([bar(0), bar(0)])
    with pytest.raises(ValueError, match="GRID"):
        sim([bar(0, h="101.01")])
    r = replay(plan(), "LONG", [bar(0), bar(1, h=102)], tick=lambda t: D(1 if t == T else 2))
    assert r.reason == "RZ_GRID_CHANGE" and r.net_r is None


@pytest.mark.parametrize("short", [False, True])
@pytest.mark.parametrize("low", [99, 100])
def test_barrier_order_matches_pure_exit_step(short, low):
    # Compare a set of crossed barriers, without synthesizing minute candles.
    from execution.exits import TradeSpec, _step
    s = -1 if short else 1
    reference = TradeSpec("SELL" if short else "BUY", 100., T, 100-s, 100+4*s, 100+2*s)
    high, bottom = (200-low, 96) if short else (104, low)
    exits, phase = _step(reference, "OPEN", high, bottom, reference.tp1, False)
    out = sim([bar(0, h=104, l=low)], short=short, split=True)
    assert phase == "CLOSED"
    assert [leg.price for leg in out.legs] == [x[1] for x in exits]
    assert out.reason == ("SL" if low == 99 else "BE")
