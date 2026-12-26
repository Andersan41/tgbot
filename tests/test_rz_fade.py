from decimal import Decimal as D

from scripts.rz_replay import fade
from test_rz_execution_15m import TICK, bar, sim, plan


def test_fade_has_own_risk_and_preserves_fill():
    rows = [bar(0, h=104, l=99)]
    direct = sim(rows)
    inv = fade(plan(), "LONG", rows, direct, tick=TICK)
    assert inv.fill == direct.fill and inv.filled_at == direct.filled_at
    assert inv.net_r == -1 and inv.risk_pct == 4
    decline = [bar(0, l=99)]
    inv = fade(plan(), "LONG", decline, sim(decline), tick=TICK)
    assert inv.net_r == D(".25")
    inv = fade(plan(split=True), "LONG", decline, sim(decline, split=True), tick=TICK)
    assert inv.legs[0].price == D("99.5") and inv.reason == "BE"


def test_no_fade_if_no_entry_and_no_backdated_profit():
    assert fade(plan(), "LONG", [], sim([]), tick=TICK).status == "REJECTED"
    rows = [bar(0, 101, 101, 99)]
    inv = fade(plan(True), "LONG", rows, sim(rows, limit=True), tick=TICK)
    assert inv.net_r is None and "AMBIGUOUS_TOUCH" in inv.flags
