from decimal import Decimal as D
from types import SimpleNamespace as NS

import pytest

from execution.costs import cost_params_from_config, live_cost_params
from scripts.rz_replay import plan_economics
from test_rz_execution_15m import bar, sim, plan


def test_economics_single_debit_and_duration():
    cfg = NS(trading=NS(exchange_fee_pct=.05, slippage_pct=.05),
             derivatives=NS(funding_rate_pct_8h=.01), exchange=NS(market_type="swap"))
    costs = cost_params_from_config(cfg)
    assert costs == live_cost_params(cfg, environ={"FUNDING_RATE_8H": ".0001"})
    x = plan_economics(plan(split=True), "LONG", costs, p_tp=D(".5"))
    assert x.cost_r == D(".2") and x.payout_r == 3 and x.rr_net == D("2.8") / D("1.2")
    assert x.ev == D(".8") and x.kelly == D(".2")
    r = sim([bar(0), bar(1, 101, 103, 101, 102), bar(2, 101, 104, 101, 103)], split=True, costs=costs)
    assert float(r.cost_r) == pytest.approx(.2 + .01 * 2.5 / 32)
    assert float(r.net_r) == pytest.approx(3 - float(r.cost_r))
    g = sim([bar(0, 98, 99, 98, 99)], limit=True, costs=costs)
    assert g.net_r == D("-.2") and g.cost_r == D(".2")
