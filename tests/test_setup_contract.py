"""P1.1 — единый контракт сетапа: причинный уровень, триггер, зона, отмена.

Проверяется:
  * reversal-контракт связывает ТОТ ЖЕ sweep, который выбрал Pattern Engine
    (`select_causal_sweep`), а не «ближайший подходящий» из списка;
  * continuation-контракт связывает конкретный BOS;
  * зона входа — подтверждение Pattern Engine (OB/FVG), иначе ближайшая
    активная зона НУЖНОГО направления (чужая сторона не подставляется);
  * возраст триггера и флаг свежести считаются по последней свече;
  * основание отмены маппится из `Invalidation`;
  * неполный контракт явно перечисляет missing-части;
  * Trade Engine прикрепляет контракт к TradePlan (гейты не меняются).
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from indicators.engine import IndicatorValues
from liquidity.fvg import FairValueGap
from liquidity.order_blocks import OrderBlock
from liquidity.sweep import SweepEvent
from market_structure.structure import BOS, CHoCH, StructureState
from strategy.invalidation import Invalidation
from strategy.setup_contract import (
    SETUP_CONTRACT_VERSION,
    EntryZone,
    build_setup_contract,
    fvg_ref,
    ob_ref,
    sweep_ref,
)
from strategy.trade_engine import TradeEngine

T0 = datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc)


def _sweep(type_="bullish", swept=99.0, idx=10, vol=2.0, reclaim=1) -> SweepEvent:
    return SweepEvent(
        type=type_, swept_level=swept, sweep_low=swept - 0.5,
        sweep_high=swept + 0.2, reclaim_candles=reclaim, volume_ratio=vol,
        timestamp=T0, candle_index=idx,
    )


def _mss(type_="bullish", idx=15) -> CHoCH:
    return CHoCH(type=type_, level=101.0, timestamp=T0, candle_index=idx,
                 strength="mss")


def _bos(type_="bullish", level=101.0, idx=15) -> BOS:
    return BOS(type=type_, level=level, timestamp=T0, candle_index=idx)


def _ob(type_="bullish", high=101.0, low=99.0, idx=12,
        mitigated=False) -> OrderBlock:
    return OrderBlock(type=type_, high=high, low=low, timestamp=T0,
                      mitigated=mitigated, candle_index=idx)


def _fvg(type_="bullish", top=102.0, bottom=100.0, idx=14) -> FairValueGap:
    return FairValueGap(type=type_, top=top, bottom=bottom, timestamp=T0,
                        index=idx)


def _invalidation(type_="sweep_extreme", level=98.0) -> Invalidation:
    return Invalidation(level=level, type=type_, reason="idea breaks here",
                        buffer_pct=0.1, distance_pct=2.0)


def _contract(**overrides):
    kwargs = dict(
        direction="buy",
        entry_price=100.0,
        timeframe="4h",
        structure=None,
        sweeps=[],
        order_blocks=[],
        fvgs=[],
        invalidation=None,
        setup=None,
        current_index=None,
        created_at=T0,
        max_trigger_age=None,
    )
    kwargs.update(overrides)
    return build_setup_contract(**kwargs)


class TestReversalContract:
    def test_binds_exact_causal_sweep(self):
        structure = StructureState(
            trend="bullish", last_mss=_mss(), last_choch=_mss(),
        )
        causal_sweep = _sweep(swept=99.0, idx=10)
        decoy = _sweep(type_="bearish", swept=105.0, idx=2)
        setup = SimpleNamespace(setup_type="reversal", has_ob=True, has_fvg=False)

        contract = _contract(
            structure=structure, sweeps=[decoy, causal_sweep],
            order_blocks=[_ob()], invalidation=_invalidation(),
            setup=setup, current_index=20, max_trigger_age=40,
        )

        assert contract.causal.kind == "sweep"
        assert contract.causal.ref == sweep_ref(causal_sweep)
        assert contract.causal.price == pytest.approx(99.0)
        assert contract.causal.age_bars == 10
        assert contract.trigger.kind == "sweep"
        assert contract.trigger.fresh is True
        assert contract.trigger.max_age_bars == 40
        assert contract.is_complete
        assert contract.missing == []

    def test_causality_window_is_respected(self):
        # mss на 15-й свече: sweep на 10-й причинный, на 3-й — уже нет.
        structure = StructureState(trend="bullish", last_mss=_mss(idx=15),
                                   last_choch=_mss(idx=15))
        causal = _sweep(swept=99.0, idx=10)
        stale = _sweep(swept=97.0, idx=3)
        contract = _contract(
            structure=structure, sweeps=[stale, causal],
            order_blocks=[_ob()], invalidation=_invalidation(),
            setup=SimpleNamespace(setup_type="reversal", has_ob=True),
        )
        assert contract.causal.ref == sweep_ref(causal)
        assert contract.causal.ref != sweep_ref(stale)

    def test_invalidation_basis_mapping(self):
        structure = StructureState(trend="bullish", last_mss=_mss(),
                                   last_choch=_mss())
        for kind in ("sweep_extreme", "ob_boundary", "structure_break",
                     "swing_point", "atr"):
            contract = _contract(
                structure=structure, sweeps=[_sweep()],
                order_blocks=[_ob()], invalidation=_invalidation(kind, 97.5),
                setup=SimpleNamespace(setup_type="reversal", has_ob=True),
            )
            assert contract.invalidation.kind == kind
            assert contract.invalidation.level == pytest.approx(97.5)
            assert contract.invalidation.ref.startswith(f"invalidation:{kind}")
            assert contract.invalidation.buffer_pct == pytest.approx(0.1)


class TestContinuationContract:
    def test_binds_bos_and_zone(self):
        structure = StructureState(trend="bullish", last_bos=_bos(idx=15))
        ob = _ob(idx=16)
        contract = _contract(
            structure=structure, order_blocks=[ob],
            invalidation=_invalidation("structure_break", 99.0),
            setup=SimpleNamespace(setup_type="continuation", has_ob=True,
                                  has_fvg=False),
            current_index=18, max_trigger_age=10,
        )
        assert contract.setup_type == "continuation"
        assert contract.causal.kind == "bos"
        assert contract.causal.price == pytest.approx(101.0)
        assert contract.causal.age_bars == 3
        assert contract.trigger.kind == "bos"
        assert contract.trigger.fresh is True
        assert contract.zone.kind == "ob"
        assert contract.zone.ref == ob_ref(ob)
        assert contract.is_complete

    def test_zone_uses_engine_confirmation_fvg(self):
        structure = StructureState(trend="bullish", last_bos=_bos())
        gap = _fvg()
        contract = _contract(
            structure=structure, order_blocks=[], fvgs=[gap],
            invalidation=_invalidation(),
            setup=SimpleNamespace(setup_type="continuation", has_ob=False,
                                  has_fvg=True),
        )
        assert contract.zone.kind == "fvg"
        assert contract.zone.ref == fvg_ref(gap)
        assert contract.zone.midpoint == pytest.approx(101.0)

    def test_freshness_flag_uses_max_age(self):
        structure = StructureState(trend="bullish", last_bos=_bos(idx=10))
        contract = _contract(
            structure=structure, order_blocks=[_ob()],
            invalidation=_invalidation(),
            setup=SimpleNamespace(setup_type="continuation", has_ob=True),
            current_index=60, max_trigger_age=40,
        )
        assert contract.trigger.age_bars == 50
        assert contract.trigger.fresh is False


class TestZoneSelection:
    def test_wrong_direction_zone_is_not_substituted(self):
        structure = StructureState(trend="bullish", last_bos=_bos())
        far_bullish = _ob(high=103.0, low=102.0, idx=11)      # нужно направление
        near_bearish = _ob(type_="bearish", high=100.1, low=99.9, idx=12)
        contract = _contract(
            structure=structure, order_blocks=[near_bearish, far_bullish],
            invalidation=_invalidation(),
            setup=SimpleNamespace(setup_type="continuation", has_ob=True),
        )
        assert contract.zone.kind == "ob"
        assert contract.zone.ref == ob_ref(far_bullish)

    def test_no_zone_makes_contract_incomplete(self):
        structure = StructureState(trend="bullish", last_bos=_bos())
        contract = _contract(
            structure=structure,
            order_blocks=[_ob(type_="bearish", high=100.1, low=99.9)],
            invalidation=_invalidation(),
            setup=SimpleNamespace(setup_type="continuation", has_ob=True),
        )
        assert contract.zone is None
        assert not contract.is_complete
        assert contract.missing == ["zone"]

    def test_no_causal_level_and_trigger_are_listed(self):
        contract = _contract(structure=StructureState(trend="ranging"))
        assert contract.causal is None
        assert contract.trigger is None
        assert set(contract.missing) == {
            "causal_level", "trigger", "zone", "invalidation",
        }

    def test_mitigated_zone_is_skipped(self):
        structure = StructureState(trend="bullish", last_bos=_bos())
        mitigated = _ob(idx=11, mitigated=True)
        active = _ob(high=102.0, low=101.0, idx=12)
        contract = _contract(
            structure=structure, order_blocks=[mitigated, active],
            invalidation=_invalidation(),
            setup=SimpleNamespace(setup_type="continuation", has_ob=True),
        )
        assert contract.zone.ref == ob_ref(active)


class TestContractSerialization:
    def test_to_dict_snapshot_is_jsonable(self):
        structure = StructureState(trend="bullish", last_mss=_mss(),
                                   last_choch=_mss())
        contract = _contract(
            structure=structure, sweeps=[_sweep()], order_blocks=[_ob()],
            invalidation=_invalidation(),
            setup=SimpleNamespace(setup_type="reversal", has_ob=True),
            current_index=20, max_trigger_age=40,
        )
        payload = contract.to_dict()
        text = json.dumps(payload)
        assert payload["version"] == SETUP_CONTRACT_VERSION
        assert payload["complete"] is True
        assert payload["missing"] == []
        assert payload["causal_level"]["ref"].startswith("sweep:")
        assert payload["zone"]["kind"] == "ob"
        assert payload["invalidation"]["kind"] == "sweep_extreme"
        assert len(text) > 0

    def test_zone_validation(self):
        with pytest.raises(ValueError, match="bottom"):
            EntryZone(kind="ob", top=99.0, bottom=100.0)
        with pytest.raises(ValueError, match="kind"):
            EntryZone(kind="unknown", top=101.0, bottom=99.0)

    def test_invalid_inputs_rejected(self):
        with pytest.raises(ValueError, match="direction"):
            _contract(direction="hold")
        with pytest.raises(ValueError, match="entry price"):
            _contract(entry_price=0.0)


# ---------------------------------------------------------------------------
# Интеграция с Trade Engine
# ---------------------------------------------------------------------------

def _indicator_values(**overrides) -> IndicatorValues:
    fields = dict(
        symbol="BTC/USDT", timeframe="4h", close=100.0, high=101.0, low=99.0,
        volume=1000.0, ema_fast=100.1, ema_slow=100.0, ema_trend=99.5,
        ema_fast_prev=100.05, ema_slow_prev=99.98, rsi=55.0, macd=0.1,
        macd_signal=0.05, macd_hist=0.05, macd_hist_prev=0.04, adx=25.0,
        dmi_plus=20.0, dmi_minus=15.0, atr=1.0, supertrend=99.0,
        supertrend_direction=1, volume_sma=900.0,
    )
    fields.update(overrides)
    return IndicatorValues(**fields)


class TestTradeEngineAttachesContract:
    def test_reversal_plan_has_complete_contract(self):
        structure = StructureState(
            trend="bullish", last_mss=_mss(), last_choch=_mss(),
        )
        sweep = _sweep(swept=99.4, idx=10)
        entry_ob = _ob(high=101.0, low=99.0, idx=12)
        target_ob = _ob(type_="bearish", high=110.0, low=108.0, idx=13)
        plan = TradeEngine().build_trade_plan(
            _indicator_values(), "buy",
            structure=structure, sweeps=[sweep],
            order_blocks=[entry_ob, target_ob], fvgs=[], df=None,
            timeframe="4h",
            setup=SimpleNamespace(setup_type="reversal", has_ob=True,
                                  has_fvg=False),
        )

        contract = plan.setup_contract
        assert contract is not None
        assert plan.contract_complete
        assert contract.causal.kind == "sweep"
        assert contract.causal.ref == sweep_ref(sweep)
        assert contract.zone.kind == "ob"
        assert contract.invalidation is not None
        # контракт не объявляет план невалидным сам по себе (гейт — P2)
        assert plan.rejection_reason == "" or "RR" in plan.rejection_reason
        assert "Causal:" in plan.format_summary()

    def test_plan_without_structure_reports_incomplete_contract(self):
        plan = TradeEngine().build_trade_plan(
            _indicator_values(), "buy",
            sweeps=[_sweep(swept=99.4)], order_blocks=[], fvgs=[], df=None,
            timeframe="4h",
        )
        assert plan.setup_contract is not None
        assert plan.contract_complete is False
        assert "Contract incomplete" in plan.format_summary()
