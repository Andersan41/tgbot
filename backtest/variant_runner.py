"""
backtest/variant_runner.py — протокол проверки вариантов стратегии (P2).

Аудит, раздел «Порядок исправлений» (P2): для проверки улучшений нужны
ЗАРАНЕЕ заданные варианты, НЕИЗМЕННАЯ контрольная группа и хронологическая
проверка вне подбора. Этот модуль фиксирует протокол:

  * ``PREDECLARED_VARIANTS`` — конечный список объяснимых вариантов
    (контроль + входные + выходные + риск). Список не меняется по ходу
    прогона: добавление нового варианта — отдельное решение и отдельный
    контрольный период;
  * варианты отличаются от контроля ТОЛЬКО явными overrides конфигурации
    (``apply_overrides``), которые восстанавливаются после прогона — фоновая
    конфигурация не мутируется;
  * метрики считаются по ЧИСТОМУ net PnL/R после издержек (P1.3), отдельно
    по in-sample и out-of-sample частям (хронологический split по индексу
    свечей, а не по сделкам);
  * «цена отказа»: сколько сделок и нетто-R контроль теряет/приобретает
    относительно варианта — положительный результат на одном подобранном
    отрезке недостаточен.

Это инструмент измерения, а не доказательство прибыльности: приёмка требует
реального прогона на проверенных данных (P0.2), которого в unit-тестах нет.

CLI:
    python -m backtest.variant_runner --symbols BTC/USDT,ETH/USDT \\
        --timeframe 15m --split 0.7 --output variant_report.json
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator, Optional, Sequence

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from config.settings import config

REPORT_VERSION = "astra-p2-protocol"


@dataclass(frozen=True)
class VariantSpec:
    """Один заранее заданный вариант эксперимента."""

    name: str
    group: str                     # control | entry | exit | risk
    description: str
    overrides: tuple[tuple[str, Any], ...] = ()

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "group": self.group,
            "description": self.description,
            "overrides": [[path, value] for path, value in self.overrides],
        }


# Контроль — текущий формально зафиксированный вход ПОСЛЕ исправлений P0/P1.
# Варианты не переопределяют контроль; результат на подобранном отрезке не
# считается доказательством.
PREDECLARED_VARIANTS: tuple[VariantSpec, ...] = (
    VariantSpec(
        name="control",
        group="control",
        description="Текущий формально зафиксированный вход после P0/P1",
        overrides=(),
    ),
    VariantSpec(
        name="continuation_zone",
        group="entry",
        description="Continuation только с активной OB/FVG-зоной направления",
        overrides=(("pattern_engine.continuation_require_zone", True),),
    ),
    VariantSpec(
        name="entry_zone_required",
        group="entry",
        description="Вход только после фактического возврата в зону",
        overrides=(("require_entry_zone", True),),
    ),
    VariantSpec(
        name="htf_hard_contra",
        group="entry",
        description="Continuation против HTF всегда блокируется",
        overrides=(("htf_hard_gate", True),),
    ),
    VariantSpec(
        name="exit_2r",
        group="exit",
        description="Потолок цели 2R",
        overrides=(("trading.max_tp_rr", 2.0),),
    ),
    VariantSpec(
        name="exit_3r",
        group="exit",
        description="Потолок цели 3R",
        overrides=(("trading.max_tp_rr", 3.0),),
    ),
    VariantSpec(
        name="sl_cap_2atr",
        group="risk",
        description="SL не шире 2 ATR",
        overrides=(("trading.max_sl_atr", 2.0),),
    ),
)


def _resolve_owner(path: str):
    parts = path.split(".")
    owner = config
    for part in parts[:-1]:
        owner = getattr(owner, part)
    return owner, parts[-1]


@contextmanager
def apply_overrides(overrides: Iterable[tuple[str, Any]]) -> Iterator[None]:
    """Временно применить overrides конфигурации и восстановить их.

    Путь — точечная нотация от `config` (``trading.max_tp_rr``,
    ``pattern_engine.continuation_require_zone``). Неизвестный путь — ошибка
    (лучше упасть, чем молча измерить не тот вариант).
    """
    saved: list[tuple[Any, str, Any]] = []
    try:
        for path, value in overrides:
            owner, attr = _resolve_owner(path)
            if not hasattr(owner, attr):
                raise AttributeError(f"config override path not found: {path}")
            saved.append((owner, attr, getattr(owner, attr)))
            setattr(owner, attr, value)
        yield
    finally:
        for owner, attr, old in reversed(saved):
            setattr(owner, attr, old)


@dataclass(frozen=True)
class TradeNet:
    """Сделка в единицах net: ключ для сопоставления вариантов + net R."""

    key: tuple
    net_pct: float
    net_r: Optional[float]
    entry_index: int


def trade_net_rows(trades: Sequence) -> list[TradeNet]:
    """Перевести BacktestTrade в net-метрики (R — от дистанции исходного SL)."""
    rows: list[TradeNet] = []
    for trade in trades:
        entry = float(getattr(trade, "entry_price", 0.0) or 0.0)
        sl = float(getattr(trade, "sl", 0.0) or 0.0)
        risk_pct = abs(entry - sl) / entry * 100.0 if entry > 0 else 0.0
        net_pct = float(getattr(trade, "net_pnl_pct", 0.0) or 0.0)
        net_r = net_pct / risk_pct if risk_pct > 0 else None
        rows.append(TradeNet(
            key=(int(getattr(trade, "entry_index", -1)),
                 str(getattr(trade, "direction", ""))),
            net_pct=net_pct,
            net_r=net_r,
            entry_index=int(getattr(trade, "entry_index", -1)),
        ))
    return rows


@dataclass(frozen=True)
class SegmentMetrics:
    trades: int
    net_win_rate_pct: Optional[float]
    sum_net_pct: float
    avg_net_pct: Optional[float]
    sum_net_r: float
    avg_net_r: Optional[float]
    profit_factor_net: Optional[float]
    max_drawdown_net_r: float

    def to_dict(self) -> dict:
        return {
            "trades": self.trades,
            "net_win_rate_pct": self.net_win_rate_pct,
            "sum_net_pct": self.sum_net_pct,
            "avg_net_pct": self.avg_net_pct,
            "sum_net_r": self.sum_net_r,
            "avg_net_r": self.avg_net_r,
            "profit_factor_net": self.profit_factor_net,
            "max_drawdown_net_r": self.max_drawdown_net_r,
        }


def compute_metrics(rows: Sequence[TradeNet]) -> SegmentMetrics:
    """Net-метрики сегмента (win — только net_pct > 0, P1.5)."""
    trades = len(rows)
    wins = [row.net_pct for row in rows if row.net_pct > 0]
    losses = [row.net_pct for row in rows if row.net_pct < 0]
    r_values = [row.net_r for row in rows if row.net_r is not None]
    gross_profit = sum(wins)
    gross_loss = abs(sum(losses))

    cumulative = 0.0
    peak = 0.0
    max_dd = 0.0
    for value in r_values:
        cumulative += value
        peak = max(peak, cumulative)
        max_dd = max(max_dd, peak - cumulative)

    return SegmentMetrics(
        trades=trades,
        net_win_rate_pct=(100.0 * len(wins) / trades) if trades else None,
        sum_net_pct=sum(row.net_pct for row in rows),
        avg_net_pct=(sum(row.net_pct for row in rows) / trades) if trades else None,
        sum_net_r=sum(r_values),
        avg_net_r=(sum(r_values) / len(r_values)) if r_values else None,
        profit_factor_net=(gross_profit / gross_loss) if gross_loss > 0 else None,
        max_drawdown_net_r=round(max_dd, 6),
    )


def split_by_index(
    rows: Sequence[TradeNet], threshold: int,
) -> tuple[list[TradeNet], list[TradeNet]]:
    """Хронологический split по индексу свечи (не по сделкам)."""
    in_sample = [row for row in rows if row.entry_index < threshold]
    out_of_sample = [row for row in rows if row.entry_index >= threshold]
    return in_sample, out_of_sample


@dataclass
class VariantResult:
    name: str
    group: str
    split_index: int
    rows: list[TradeNet] = field(default_factory=list)
    all: Optional[SegmentMetrics] = None
    in_sample: Optional[SegmentMetrics] = None
    out_of_sample: Optional[SegmentMetrics] = None

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "group": self.group,
            "split_index": self.split_index,
            "all": self.all.to_dict() if self.all else None,
            "in_sample": self.in_sample.to_dict() if self.in_sample else None,
            "out_of_sample": (
                self.out_of_sample.to_dict() if self.out_of_sample else None
            ),
        }


async def run_variant(
    spec: VariantSpec,
    df,
    *,
    symbol: str,
    timeframe: str,
    split_ratio: float = 0.7,
) -> VariantResult:
    """Прогнать ОДИН вариант на неизменном наборе данных."""
    from backtest.engine import BacktestEngine

    if not 0.0 < split_ratio < 1.0:
        raise ValueError(f"split_ratio must be in (0, 1), got {split_ratio}")

    with apply_overrides(spec.overrides):
        engine = BacktestEngine(symbol=symbol, timeframe=timeframe, source="local")
        result = await engine.run(df=df)

    rows = trade_net_rows(result.trades)
    threshold = int(len(df) * split_ratio)
    in_sample, out_of_sample = split_by_index(rows, threshold)
    return VariantResult(
        name=spec.name,
        group=spec.group,
        split_index=threshold,
        rows=rows,
        all=compute_metrics(rows),
        in_sample=compute_metrics(in_sample),
        out_of_sample=compute_metrics(out_of_sample),
    )


def compare_variant(control: VariantResult, variant: VariantResult) -> dict:
    """Сравнение с контролем: изменения метрик и цена отказа.

    ``lost_*`` — сделки контроля, которых нет в варианте (цена отказа);
    ``added_*`` — новые сделки варианта. Ключ — (entry_index, direction).
    """
    control_keys = {row.key for row in control.rows}
    variant_keys = {row.key for row in variant.rows}
    lost = [row for row in control.rows if row.key not in variant_keys]
    added = [row for row in variant.rows if row.key not in control_keys]

    def _sum_r(rows: Sequence[TradeNet]) -> float:
        return sum(row.net_r or 0.0 for row in rows)

    return {
        "name": variant.name,
        "group": variant.group,
        "delta_trades": variant.all.trades - control.all.trades,
        "delta_avg_net_r": _delta(variant.all.avg_net_r, control.all.avg_net_r),
        "delta_sum_net_r": variant.all.sum_net_r - control.all.sum_net_r,
        "delta_profit_factor": _delta(
            variant.all.profit_factor_net, control.all.profit_factor_net
        ),
        "delta_max_drawdown_net_r": (
            variant.all.max_drawdown_net_r - control.all.max_drawdown_net_r
        ),
        "delta_oos_avg_net_r": _delta(
            variant.out_of_sample.avg_net_r, control.out_of_sample.avg_net_r
        ),
        "lost_trades": len(lost),
        "lost_net_r": _sum_r(lost),
        "added_trades": len(added),
        "added_net_r": _sum_r(added),
    }


def _delta(value: Optional[float], base: Optional[float]) -> Optional[float]:
    if value is None or base is None:
        return None
    return value - base


def build_report(
    variants: Sequence[VariantResult],
    symbol: str,
    timeframe: str,
    split_ratio: float,
) -> dict:
    """Полный отчёт: варианты, сегменты, сравнения с контролем."""
    control = next((v for v in variants if v.group == "control"), None)
    comparisons = [
        compare_variant(control, variant)
        for variant in variants if control is not None and variant is not control
    ]
    return {
        "report_version": REPORT_VERSION,
        "symbol": symbol,
        "timeframe": timeframe,
        "split_ratio": split_ratio,
        "protocol": [spec.to_dict() for spec in PREDECLARED_VARIANTS],
        "variants": [variant.to_dict() for variant in variants],
        "comparisons": comparisons,
        "note": (
            "Это измерение, а не доказательство прибыльности. Положительный "
            "результат на одном подобранном отрезке недостаточен; варианты "
            "зафиксированы заранее, контроль не меняется."
        ),
    }


def print_report(report: dict) -> None:
    print(
        f"Variant report ({report['report_version']}): "
        f"{report['symbol']} {report['timeframe']} "
        f"split={report['split_ratio']:.0%}"
    )
    print(
        f"{'variant':<22} {'trades':>7} {'netR':>9} {'avgR':>8} "
        f"{'PF':>6} {'DD_R':>7} {'OOS avgR':>9}"
    )
    for variant in report["variants"]:
        allm = variant["all"] or {}
        oosm = variant["out_of_sample"] or {}
        print(
            f"{variant['name']:<22} {allm.get('trades', 0):>7} "
            f"{allm.get('sum_net_r', 0.0):>9.3f} "
            f"{_fmt(allm.get('avg_net_r')):>8} "
            f"{_fmt(allm.get('profit_factor_net')):>6} "
            f"{allm.get('max_drawdown_net_r', 0.0):>7.3f} "
            f"{_fmt(oosm.get('avg_net_r')):>9}"
        )
    print("Цена отказа относительно контроля:")
    for comp in report["comparisons"]:
        print(
            f"  {comp['name']:<20} lost={comp['lost_trades']} "
            f"({comp['lost_net_r']:+.3f}R) added={comp['added_trades']} "
            f"({comp['added_net_r']:+.3f}R) ΔOOS_avgR={_fmt(comp['delta_oos_avg_net_r'])}"
        )


def _fmt(value) -> str:
    return "n/a" if value is None else f"{value:.3f}"


def load_frame(symbol: str, timeframe: str, market_type: str,
               start: Optional[datetime] = None,
               end: Optional[datetime] = None):
    """Загрузить проверенный кэш P0.2 (15m) и при необходимости ресемплировать."""
    import pandas as pd

    from backtest.cache_ohlcv import load_unified, unified_cache_path, verify_unified_file
    from backtest.resampler import resample_ohlcv

    path = unified_cache_path(symbol, market_type, "15m")
    if not path.exists():
        raise FileNotFoundError(
            f"15m cache missing for {symbol} ({market_type}): {path.name}"
        )
    verify_unified_file(
        path, expected_market=market_type, expected_symbol=symbol,
        expected_timeframe="15m", strict=True,
        requested_from=start, requested_to=end,
    )
    frame = load_unified(symbol, market_type, "15m")
    if frame is None or frame.empty:
        raise ValueError(f"empty 15m cache for {symbol}")
    if start is not None:
        frame = frame[frame.index >= start]
    if end is not None:
        frame = frame[frame.index <= end]
    if timeframe != "15m":
        frame = resample_ohlcv(frame, timeframe)
    return frame


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="P2 variant protocol runner (net metrics, chronological split)"
    )
    parser.add_argument("--symbols", required=True,
                        help="comma-separated, e.g. BTC/USDT,ETH/USDT")
    parser.add_argument("--timeframe", default="15m")
    parser.add_argument("--market-type", default="swap")
    parser.add_argument("--split", type=float, default=0.7,
                        help="in-sample fraction by candle index (default 0.7)")
    parser.add_argument("--from", dest="date_from", default=None)
    parser.add_argument("--to", dest="date_to", default=None)
    parser.add_argument("--output", type=Path, default=None)
    return parser


def _parse_dt(value: Optional[str]) -> Optional[datetime]:
    if value is None:
        return None
    import pandas as pd

    ts = pd.Timestamp(value)
    ts = ts.tz_localize("UTC") if ts.tzinfo is None else ts.tz_convert("UTC")
    return ts.to_pydatetime()


async def run(args: argparse.Namespace) -> int:
    symbols = [s.strip() for s in args.symbols.split(",") if s.strip()]
    start, end = _parse_dt(args.date_from), _parse_dt(args.date_to)
    reports = []
    exit_code = 0

    for symbol in symbols:
        try:
            frame = load_frame(symbol, args.timeframe, args.market_type, start, end)
        except (FileNotFoundError, ValueError) as exc:
            print(f"[error] {symbol}: {exc}")
            exit_code = 1
            continue

        variants = []
        for spec in PREDECLARED_VARIANTS:
            variants.append(await run_variant(
                spec, frame, symbol=symbol, timeframe=args.timeframe,
                split_ratio=args.split,
            ))
        report = build_report(variants, symbol, args.timeframe, args.split)
        print_report(report)
        reports.append(report)

    if args.output is not None:
        args.output.write_text(
            json.dumps(reports if len(reports) != 1 else reports[0],
                       indent=2, default=str),
            encoding="utf-8",
        )
    return exit_code


def main(argv: list[str] | None = None) -> int:
    return asyncio.run(run(build_parser().parse_args(argv)))


if __name__ == "__main__":
    raise SystemExit(main())
