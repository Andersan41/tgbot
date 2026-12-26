from datetime import timedelta
from decimal import Decimal as D
import random

import pytest

from scripts.measure_rz_baseline import load_registry
from scripts.rz_replay import STEP, rz
from scripts.rz_statistics import (
    evaluate, holm, paired_effect, partition, split_time, student_sf, summarize, weekly,
)

T = rz.utc(2025, 1, 6)
W = timedelta(weeks=1)


def row(i, score=1, *, name=None):
    t = T + W*i
    return {"id": str(i), "decision": t, "filled_at": t, "exit_at": t + STEP,
            "status": "RESOLVED", "net_r": D(score), "symbol": name or str(i % 5),
            "fade_r": D("-1"), "fade_exit": t+STEP, "cost_r": D(".1")}


@pytest.mark.parametrize("t,df,p", [(0, 5, .5), (1, 1, .25), (-1, 1, .75),
                                    (.5, 2, 1/3), (.25, 3, .409364611214414),
                                    (2.2281388519649385, 10, .025),
                                    (1.66023432606575, 100, .05)])
def test_one_sided_student(t, df, p):
    assert student_sf(t, df) == pytest.approx(p, abs=1e-9)


def test_holm_stepdown_monotone_and_all_hypotheses():
    assert holm({"A": .015, "B": .01, "C": .04, "D": 1.}) == pytest.approx(
        {"A": .045, "B": .04, "C": .08, "D": 1.})
    report = evaluate(load_registry(), {}, T)
    assert len(report["holm"]) == 10 and set(report["holm"].values()) == {1}
    assert {x["status"] for x in report["variants"].values()} == {"BLOCKED"}


def test_purge_utc_week_and_split():
    rows = [row(i) for i in range(10)]
    split = split_time([x["filled_at"] for x in rows])
    assert split == T+6*W
    assert split_time([T]*5 + [T+W]*4 + [T+2*W]) == T+W
    with pytest.raises(ValueError, match="SPLIT"):
        split_time([T]*10)
    assert partition(dict(rows[5], exit_at=split), split) == "PURGED"
    assert partition(dict(rows[6], decision=split-STEP), split) == "PURGED"
    assert partition(rows[6], split) == "OOS"
    assert weekly([(T, D(1)), (T+W, D(1))])["t"] is None
    stats = weekly([(T, D(1)), (T+STEP, D(3)), (T+W, D(4))])
    assert stats["W"] == 2 and stats["t"] == pytest.approx(3)


def test_ties_ex_top_drawdown_and_costs():
    rows = [row(i, x) for i, x in enumerate([4, 4, 4, -3, 1])]
    rows += [dict(row(5), status="CENSORED_TTL", net_r=None)]
    result = summarize(rows, T+2*W)
    assert result["ex_top_3"] == ["0", "1", "2"] and result["ex_mean"] == -1
    assert result["max_drawdown_r"] == 3 and result["cost_r"] == D(".5")
    assert result["n"] == 5 and result["fade_coverage"] == 1
    with pytest.raises(ValueError, match="DUPLICATE"):
        summarize(rows+rows, T)


def test_filter_delta_excludes_unknown_and_uses_new_portfolio():
    rows = [row(i, x) for i, x in enumerate([4, -2, -3, 1])]
    delta = paired_effect(rows, {"1": "BLOCK", "2": "UNKNOWN", "3": "PASS"}, rows[3:], T+W)
    assert delta["mean_delta"] == 1 and delta["portfolio_delta"] == 5
    assert delta["unknown"] == ["2"] and delta["n"] == 2


def test_gates_are_conjunctive_per_variant():
    rng = random.Random(42)
    rows = [row(i, rng.randint(1, 3)) for i in range(300)]
    reg = load_registry()
    split = T + 180*W
    def result(data, **extra):
        data = {"rows": data, "parity": True, "data_verified": True, **extra}
        return evaluate(reg, {"H-006": data}, split, approved=True)["variants"]["H-006"]

    assert result(rows)["status"] == "GO"
    assert result(rows[:-1])["status"] == "REJECT"
    assert "FADE" in result([dict(r, fade_r=1) for r in rows])["reasons"]
    assert "FADE" in result([dict(r, fade_r=None) for r in rows])["reasons"]
    assert result(rows, parity=False)["status"] == "BLOCKED"
    assert result(rows, data_verified=False)["status"] == "BLOCKED"
    assert "WEEKLY_T" in result([dict(r, net_r=1) for r in rows])["reasons"]
