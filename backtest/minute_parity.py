"""
backtest/minute_parity.py — минутный backtest-адаптер для паритета P0.3.

Использует ТОТ ЖЕ чистый обработчик `execution/exits.walk_outcome_events` и
ТУ ЖЕ модель издержек `execution/costs.py`, что и live-адаптер
(`scheduler/outcome_tracker.py`), но с минутным источником наблюдений и
замороженным `ParityProfile`. Именно это делает прогон сравнимым с live по
событиям/долям/статусам/effective times/остатку/gross-net/funding.

Границы честности (план §3.2–3.3):
  * генерация сигналов и выбор входов вне P0 — адаптер принимает готовые
    замороженные ``TradeSpec`` (entry/entry_at/SL/TP1/TP2/доли/TTL);
  * источник минут — ТОЛЬКО реальные 1m-бары (P0.2, strict-verify); 15m/4h
    молча не подставляются. ``approximate_15m`` — отдельный режим с честным
    именем, в паритет не входит;
  * ``MAX_TRADE_DURATION_BARS`` в профиле принудительно 0 (``ParityProfile``):
    bar-count выход не эквивалентен live и не может называться паритетом;
  * ``eob`` (конец данных) помечается ``censored=True`` — техническое
    закрытие, не TP и не TTL;
  * агрегаты считаются по СУММАРНОМУ net PnL сделки (обе ноги), win —
    только по net; реализованный net R = net_pct / дистанция SL в процентах.

CLI (для отчёта по кэшу P0.2):
    python -m backtest.minute_parity --specs specs.json [--market-type swap]
        [--no-verify] [--output report.json]

specs.json — список замороженных сделок:
    [{"direction": "BUY", "entry": 100.0, "entry_at": "2026-01-01T00:00:00Z",
      "sl": 95.0, "tp2": 110.0, "tp1": 105.0, "partial_share": 0.5,
      "ttl_deadline": "2026-01-08T00:00:00Z", "symbol": "BTC/USDT"}]
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Sequence

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from execution.costs import ExitLeg, position_costs
from execution.exits import (
    KIND_BE,
    KIND_EXPIRED,
    KIND_PARTIAL,
    KIND_SL,
    KIND_TP2,
    TERMINAL_KINDS,
    Observation,
    OutcomeState,
    TradeSpec,
    WalkEvent,
    WalkPolicy,
    as_utc,
    ceil_to_minute,
    walk_outcome_events,
)
from execution.parity_profile import ParityProfile

# Публичные статусы — тот же явный маппинг, что в live-адаптере (§3.3).
STATUS_BY_KIND = {
    KIND_SL: "HIT_SL",
    KIND_BE: "HIT_BE",
    KIND_TP2: "HIT_TP",
    KIND_EXPIRED: "EXPIRED",
}
REASON_BY_KIND = {
    KIND_SL: "sl",
    KIND_BE: "be",
    KIND_TP2: "tp",
    KIND_EXPIRED: "expired",
}
STATUS_EOB = "EOB"
REASON_EOB = "eob"


@dataclass(frozen=True)
class MinuteEvent:
    """Событие исполнения на минутных данных (без журнала БД)."""

    kind: str
    price: float | None
    share: float | None
    effective_at: datetime | None
    source: str
    ambiguous: bool

    @classmethod
    def from_walk(cls, ev: WalkEvent) -> "MinuteEvent":
        return cls(
            kind=ev.kind,
            price=ev.price,
            share=ev.share,
            effective_at=ev.effective_at,
            source=ev.source,
            ambiguous=ev.ambiguous,
        )


@dataclass
class MinuteTradeResult:
    """Итог одной сделки на минутных наблюдениях (backtest-сторона паритета)."""

    spec: TradeSpec
    status: str                    # HIT_TP / HIT_BE / HIT_SL / EXPIRED / EOB
    exit_reason: str               # tp / be / sl / expired / eob
    events: list[MinuteEvent] = field(default_factory=list)
    partial_share: float = 0.0         # зафиксировано на TP1 (0 — без partial)
    remaining_share: float = 1.0
    partial_effective_at: datetime | None = None
    closed_effective_at: datetime | None = None
    gross_pct: float = 0.0
    fee_pct: float = 0.0
    funding_pct: float = 0.0
    net_pct: float = 0.0
    net_r: float | None = None
    censored: bool = False             # eob / technical close, не TP/TTL
    quality_flags: tuple[str, ...] = ()
    processed_through: datetime | None = None
    profile_version: str = ""

    @property
    def terminal_kind(self) -> str | None:
        return self.events[-1].kind if self.events else None


def observations_from_frame(df: pd.DataFrame) -> list[Observation]:
    """DataFrame с DatetimeIndex (UTC) → минутные Observation (candle)."""
    if df is None or len(df) == 0:
        return []
    if not isinstance(df.index, pd.DatetimeIndex):
        raise ValueError("minute frame requires a DatetimeIndex")
    out: list[Observation] = []
    for opened, row in df.sort_index().iterrows():
        at = opened.to_pydatetime() if hasattr(opened, "to_pydatetime") else opened
        out.append(Observation.candle(
            at, float(row["open"]), float(row["high"]),
            float(row["low"]), float(row["close"]),
        ))
    return out


def _as_list(value, count: int, default=None) -> list:
    if value is None:
        return [default] * count
    if isinstance(value, (list, tuple)):
        if len(value) != count:
            raise ValueError(
                f"expected {count} poll values, got {len(value)}"
            )
        return list(value)
    return [value] * count


def _chunk_bounds(total: int, poll_sizes: Sequence[int] | None) -> list[tuple[int, int]]:
    if not poll_sizes:
        return [(0, total)]
    sizes = [int(size) for size in poll_sizes]
    if any(size <= 0 for size in sizes):
        raise ValueError("poll sizes must be positive")
    if sum(sizes) < total:
        sizes.append(total - sum(sizes))
    bounds: list[tuple[int, int]] = []
    start = 0
    for size in sizes:
        end = min(total, start + size)
        if end > start:
            bounds.append((start, end))
        start = end
    return bounds


def run_minute_trade(
    spec: TradeSpec,
    observations: Sequence[Observation],
    profile: ParityProfile,
    *,
    tickers=None,
    observed_ats=None,
    poll_sizes: Sequence[int] | None = None,
) -> MinuteTradeResult:
    """Прогнать сделку по минутным наблюдениям (с опциональным разбиением на опросы).

    ``tickers``/``observed_ats`` — по одному значению на опрос (или одно
    значение на все опросы): тикер — точечное наблюдение ПОСЛЕ свечей, как в
    live. ``poll_sizes`` моделирует несколько опросов/рестарт: каждый опрос
    получает свою порцию свечей и продолжает курсор предыдущего.
    """
    candles = [o for o in observations if o.source == "candle"]
    bounds = _chunk_bounds(len(candles), poll_sizes)
    poll_count = len(bounds)
    ticker_values = _as_list(tickers, poll_count)
    observed_values = _as_list(observed_ats, poll_count)
    last_obs = candles[-1] if candles else None

    state = OutcomeState(
        phase="OPEN", processed_through=ceil_to_minute(spec.entry_at),
    )
    events: list[WalkEvent] = []
    quality: set[str] = set()
    processed_through = state.processed_through
    last_price: float | None = None
    last_at: datetime | None = None

    for index, (start, end) in enumerate(bounds):
        chunk = list(candles[start:end])
        if not chunk:
            continue
        at = observed_values[index]
        observed_at = as_utc(at) if at is not None else chunk[-1].bar_close
        ticker_price = ticker_values[index]
        if ticker_price is not None:
            chunk = chunk + [Observation.ticker(observed_at, float(ticker_price))]
        result = walk_outcome_events(
            spec, state, chunk, WalkPolicy(observed_at=observed_at),
        )
        state = result.new_state
        events.extend(result.events)
        quality.update(result.quality_flags)
        processed_through = result.processed_through
        last_price = chunk[-1].price if chunk[-1].source == "ticker" else chunk[-1].close
        last_at = chunk[-1].at if chunk[-1].source == "ticker" else chunk[-1].bar_close
        if state.phase == "CLOSED":
            break

    terminal = next((ev for ev in events if ev.kind in TERMINAL_KINDS), None)
    partial = next((ev for ev in events if ev.kind == KIND_PARTIAL), None)

    if terminal is not None:
        status = STATUS_BY_KIND[terminal.kind]
        reason = REASON_BY_KIND[terminal.kind]
        closed_effective_at = terminal.effective_at
        censored = False
        exit_price, exit_at = terminal.price, terminal.effective_at
    else:
        # Конец данных: техническое закрытие, НЕ TP и НЕ TTL.
        status, reason = STATUS_EOB, REASON_EOB
        closed_effective_at = None
        censored = True
        exit_price = last_price if last_price is not None else spec.entry
        exit_at = last_at if last_at is not None else as_utc(spec.entry_at)
        quality.add("eob_censored")

    partial_share = float(partial.share) if partial is not None else 0.0
    remaining_share = 1.0 - partial_share
    legs = []
    if partial is not None:
        legs.append(ExitLeg(partial.price, partial.effective_at, partial_share))
    legs.append(ExitLeg(exit_price, exit_at, remaining_share))
    costs = position_costs(
        profile.costs,
        direction=spec.direction,
        entry_price=spec.entry,
        entry_at=spec.entry_at,
        legs=legs,
    )
    sl_pct = abs(spec.entry - spec.sl) / spec.entry * 100.0
    net_r = costs.net_pct / sl_pct if sl_pct > 0 else None

    return MinuteTradeResult(
        spec=spec,
        status=status,
        exit_reason=reason,
        events=[MinuteEvent.from_walk(ev) for ev in events],
        partial_share=partial_share,
        remaining_share=remaining_share,
        partial_effective_at=(partial.effective_at if partial is not None else None),
        closed_effective_at=closed_effective_at,
        gross_pct=costs.gross_pct,
        fee_pct=costs.fee_pct,
        funding_pct=costs.funding_pct,
        net_pct=costs.net_pct,
        net_r=net_r,
        censored=censored,
        quality_flags=tuple(sorted(quality)),
        processed_through=processed_through,
        profile_version=profile.to_dict()["profile_version"],
    )


def aggregate_net(trades: Iterable[MinuteTradeResult]) -> dict:
    """Агрегаты по СУММАРНОМУ net PnL закрытых сделок (win — только по net)."""
    trades = list(trades)
    closed = [t for t in trades if not t.censored]
    nets = [t.net_pct for t in closed]
    wins = [p for p in nets if p > 0]
    losses = [p for p in nets if p <= 0]
    gross_profit = sum(wins)
    gross_loss = abs(sum(losses))
    r_values = [t.net_r for t in closed if t.net_r is not None]
    return {
        "trades_total": len(trades),
        "closed_trades": len(closed),
        "censored_eob": len(trades) - len(closed),
        "wins_net": len(wins),
        "losses_net": len(losses),
        "win_rate_net_pct": (len(wins) / len(closed) * 100.0) if closed else None,
        "gross_profit_pct": gross_profit,
        "gross_loss_pct": gross_loss,
        "profit_factor_net": (gross_profit / gross_loss) if gross_loss > 0 else None,
        "total_net_pct": sum(nets),
        "avg_net_pct": (sum(nets) / len(nets)) if nets else None,
        "total_net_r": sum(r_values),
        "win_definition": "net_pct > 0 (after costs)",
    }


def print_parity_report(trades: Sequence[MinuteTradeResult]) -> None:
    """Текстовый отчёт по сделкам + агрегаты (net)."""
    print(f"Minute-parity trades: {len(trades)}")
    for trade in trades:
        spec = trade.spec
        net_r_txt = f"{trade.net_r:+.3f}" if trade.net_r is not None else "n/a"
        print(
            f"  {spec.direction} entry={spec.entry} at {as_utc(spec.entry_at).isoformat()} "
            f"SL={spec.sl} TP1={spec.tp1} TP2={spec.tp2} -> {trade.status} "
            f"gross={trade.gross_pct:+.4f}% fee={trade.fee_pct:.4f}% "
            f"funding={trade.funding_pct:.4f}% net={trade.net_pct:+.4f}% "
            f"netR={net_r_txt}"
        )
        for ev in trade.events:
            print(
                f"    {ev.kind} price={ev.price} share={ev.share} "
                f"effective_at={ev.effective_at} source={ev.source} "
                f"ambiguous={ev.ambiguous}"
            )
        if trade.censored:
            print("    censored: technical close at end of data (not TP/TTL)")
        print(f"    quality={','.join(trade.quality_flags) or 'ok'}")
    stats = aggregate_net(trades)
    print("Aggregates (net-based):")
    for key, value in stats.items():
        print(f"  {key}: {value}")


# ---------------------------------------------------------------------------
# Минутный источник (кэш P0.2) и CLI-отчёт
# ---------------------------------------------------------------------------

def load_minute_observations(
    symbol: str,
    market_type: str,
    from_utc: datetime,
    to_utc: datetime,
    *,
    verify: bool = True,
) -> list[Observation]:
    """Реальные 1m-бары из unified-кэша P0.2 (без подмены 15m/4h).

    ``verify=True`` — строгая read-only проверка (manifest/sha/покрытие):
    неполное покрытие запрошенного диапазона — ошибка, а не «сойдёт».
    """
    from backtest.cache_ohlcv import (
        load_unified,
        unified_cache_path,
        verify_unified_file,
    )

    path = unified_cache_path(symbol, market_type, "1m")
    if not path.exists():
        raise FileNotFoundError(
            f"1m cache missing for {symbol} ({market_type}): {path.name} — "
            "download it with fetch_full_history(timeframe='1m'); 15m is not "
            "silently substituted"
        )
    if verify:
        verify_unified_file(
            path,
            expected_market=market_type,
            expected_symbol=symbol,
            expected_timeframe="1m",
            strict=True,
            requested_from=from_utc,
            requested_to=to_utc,
            max_tail_age=None,
        )
    df = load_unified(symbol, market_type, "1m")
    if df is None or df.empty:
        return []
    from_ts, to_ts = as_utc(from_utc), as_utc(to_utc)
    window = df[(df.index >= from_ts) & (df.index <= to_ts)]
    return observations_from_frame(window)


def _spec_from_dict(data: dict) -> TradeSpec:
    def _dt(value):
        if value is None:
            return None
        ts = pd.Timestamp(value)
        return ts.tz_localize("UTC") if ts.tzinfo is None else ts.tz_convert("UTC")

    return TradeSpec(
        direction=str(data["direction"]).upper(),
        entry=float(data["entry"]),
        entry_at=_dt(data["entry_at"]).to_pydatetime(),
        sl=float(data["sl"]),
        tp2=float(data["tp2"]),
        tp1=None if data.get("tp1") is None else float(data["tp1"]),
        partial_share=float(data.get("partial_share", 0.5)),
        ttl_deadline=_dt(data.get("ttl_deadline")),
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Minute-level parity run (P0.3): frozen TradeSpecs + real 1m cache, "
            "shared exit walker and costs; eob is censored, aggregates are net-based."
        )
    )
    parser.add_argument("--specs", required=True,
                        help="JSON file with frozen TradeSpec list")
    parser.add_argument("--market-type", default="swap")
    parser.add_argument("--no-verify", action="store_true",
                        help="skip strict 1m coverage verification (debug only)")
    parser.add_argument("--output", type=Path, default=None,
                        help="optional JSON report path")
    return parser


def run(args: argparse.Namespace) -> int:
    from config.settings import config

    profile = ParityProfile.from_config(config)
    specs_data = json.loads(Path(args.specs).read_text(encoding="utf-8"))
    if not isinstance(specs_data, list):
        raise SystemExit("--specs must contain a JSON list of frozen trades")

    trades: list[MinuteTradeResult] = []
    exit_code = 0
    for item in specs_data:
        spec = _spec_from_dict(item)
        symbol = item.get("symbol")
        try:
            observations = load_minute_observations(
                symbol, args.market_type,
                spec.entry_at,
                spec.ttl_deadline or (spec.entry_at + timedelta(days=7)),
                verify=not args.no_verify,
            )
        except (FileNotFoundError, ValueError) as exc:
            print(f"[error] {symbol}: {exc}")
            exit_code = 1
            continue
        trades.append(run_minute_trade(spec, observations, profile))

    print_parity_report(trades)
    if args.output is not None:
        payload = {
            "profile": profile.to_dict(),
            "aggregates": aggregate_net(trades),
            "trades": [
                {
                    "status": t.status,
                    "exit_reason": t.exit_reason,
                    "partial_share": t.partial_share,
                    "remaining_share": t.remaining_share,
                    "gross_pct": t.gross_pct,
                    "fee_pct": t.fee_pct,
                    "funding_pct": t.funding_pct,
                    "net_pct": t.net_pct,
                    "net_r": t.net_r,
                    "censored": t.censored,
                    "quality_flags": list(t.quality_flags),
                }
                for t in trades
            ],
        }
        args.output.write_text(
            json.dumps(payload, indent=2, default=str), encoding="utf-8"
        )
    return exit_code


def main(argv: list[str] | None = None) -> int:
    return run(build_parser().parse_args(argv))


if __name__ == "__main__":
    raise SystemExit(main())
