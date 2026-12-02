#!/usr/bin/env python
"""repair_ohlcv_cache.py — ремонт unified OHLCV-кэша (P0.2, план §2.3 / Q5).

Чинит ВЕСЬ указанный диапазон ``--from..--to`` (прогрев + удержание —
без «30 дней по умолчанию»): свежая выгрузка с биржи заменяет старые бары
в диапазоне, всё вне диапазона сохраняется. Работает только с базовым
кэшем (по умолчанию 15m); 1h/4h строятся ресемплингом (backtest/resampler.py),
а настоящая 1m-загрузка — ``fetch_full_history(timeframe="1m")``.

Режимы:
  (default)    dry-run: показать расхождения и что изменится; exit 1, если
               есть дефекты (или покрытие непроверено), иначе 0.
  --apply      применить: атомарная запись (временный файл + os.replace) под
               lock-файлом — гонка со scheduler на один файл исключена;
               идемпотентно (повторный запуск: 0 изменений). exit 0 при
               успехе, 1 при сбое fetch/записи/непроверенном покрытии.
  --verify     read-only строгая проверка (verify_unified_file): exit 1 при
               расхождениях или неполном покрытии; файл не изменяется.

Правила честности (§2.3):
  * допуск float объявляется заранее: abs=1e-6, rel=1e-6 — им сравниваются
    и цена, и volume; volume-расхождения ПУБЛИКУЮТСЯ отдельным списком,
    а не скрываются;
  * пустая страница биржи ≠ «расхождений нет»: это «покрытие НЕ ПРОВЕРЕНО»
    (defect, exit 1), а не успех;
  * gaps и границы листинга фиксируются явно в manifest (``gaps``,
    ``range``) и печатаются в отчёте; бары старого файла, которых нет в
    свежей выгрузке, перечисляются и удаляются при apply (свежая выгрузка —
    источник истины для диапазона), а не теряются молча.

Использование:
    python scripts/repair_ohlcv_cache.py --from 2026-01-01 --to 2026-06-01 \\
        --symbols BTC/USDT,ETH/USDT [--timeframe 15m] [--market-type swap] \\
        [--output-dir ohlcv_cache] [--apply | --verify]
"""
from __future__ import annotations

import argparse
import asyncio
import math
import os
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
from loguru import logger

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backtest.cache_ohlcv import (  # noqa: E402
    BASE_TIMEFRAME,
    FLOAT_ABS_TOL,
    FLOAT_REL_TOL,
    HISTORY_PAGE_SIZE,
    OHLCV_CACHE_DIR,
    OhlcvValidationError,
    VerifyReport,
    _compute_gaps,
    _fetch_backward,
    _file_lock,
    _index_ms,
    _timeframe_to_ms,
    _write_unified,
    exchange_client,
    normalize_ohlcv,
    unified_cache_path,
    verify_unified_file,
)

PRICE_COLS = ("open", "high", "low", "close")
TOLERANCE_NOTE = (
    f"float tolerance: abs={FLOAT_ABS_TOL:g} rel={FLOAT_REL_TOL:g} "
    f"(price AND volume use the same tolerance; volume mismatches are "
    f"listed separately, never hidden)"
)


def _close(a: float, b: float) -> bool:
    """Сравнение float с заранее объявленным допуском (§2.3)."""
    return math.isclose(a, b, rel_tol=FLOAT_REL_TOL, abs_tol=FLOAT_ABS_TOL)


async def _fetch_range(
    symbol: str,
    timeframe: str,
    start_ms: int,
    end_ms: int,
    page_size: int,
) -> tuple[pd.DataFrame | None, int]:
    """Свежая выгрузка диапазона [start_ms, end_ms] (backward-пагинация).

    Точки подмены для тестов (fake exchange).
    """
    return await _fetch_backward(symbol, timeframe, end_ms, start_ms, page_size)


def _read_existing(path: Path) -> pd.DataFrame | None:
    """Прочитать существующий unified-файл (lenient, DatetimeIndex UTC)."""
    if not path.exists():
        return None
    raw = pd.read_parquet(path)
    if not isinstance(raw.index, pd.DatetimeIndex):
        if "timestamp" not in raw.columns:
            raise OhlcvValidationError(f"{path.name}: no timestamp index/column")
        raw = raw.set_index("timestamp")
    raw.index = pd.to_datetime(raw.index, utc=True)
    return raw.sort_index()


@dataclass
class SymbolReport:
    """Итог по одному символу для отчёта/exit code."""

    symbol: str
    mode: str
    fetched_bars: int = 0
    fetch_batches: int = 0
    fetch_empty: bool = False
    added: int = 0
    unchanged: int = 0
    price_mismatches: list[str] = field(default_factory=list)
    volume_mismatches: list[str] = field(default_factory=list)
    old_only: list[str] = field(default_factory=list)
    gaps: list[dict] = field(default_factory=list)
    defects: list[str] = field(default_factory=list)
    applied: bool = False
    verify: VerifyReport | None = None

    @property
    def has_defects(self) -> bool:
        return bool(
            self.defects
            or self.fetch_empty
            or self.added
            or self.price_mismatches
            or self.volume_mismatches
            or self.old_only
            or (self.verify is not None and not self.verify.ok)
        )


def _fmt_ts(ms: int) -> str:
    return pd.Timestamp(ms, unit="ms", tz="UTC").isoformat()


async def repair_symbol(
    symbol: str,
    *,
    timeframe: str,
    market_type: str,
    from_ms: int | None,
    to_ms: int | None,
    output_dir: Path,
    apply: bool,
    verify_only: bool,
    page_size: int = HISTORY_PAGE_SIZE,
) -> SymbolReport:
    """Проверить (и опционально починить) один символ.

    apply=False, verify_only=False → dry-run; apply=True → атомарная
    замена диапазона; verify_only=True → только чтение.
    """
    mode = "verify" if verify_only else ("apply" if apply else "dry-run")
    report = SymbolReport(symbol=symbol, mode=mode)
    path = unified_cache_path(symbol, market_type, timeframe, cache_dir=output_dir)

    # ── read-only verify ────────────────────────────────────────────────
    if verify_only:
        report.verify = verify_unified_file(
            path,
            expected_market=market_type,
            expected_symbol=symbol,
            expected_timeframe=timeframe,
            strict=False,
            requested_from=None if from_ms is None else pd.Timestamp(from_ms, unit="ms", tz="UTC"),
            requested_to=None if to_ms is None else pd.Timestamp(to_ms, unit="ms", tz="UTC"),
        )
        if not report.verify.ok:
            report.defects.extend(report.verify.errors)
        return report

    if from_ms is None or to_ms is None:
        report.defects.append("--from and --to are required for dry-run/apply")
        return report

    # ── 1. Скачать и проверить ЗАМЕНУ до удаления старого диапазона ─────
    if not exchange_client._markets_loaded:
        await exchange_client.connect()
    fresh, batches = await _fetch_range(symbol, timeframe, from_ms, to_ms, page_size)
    report.fetch_batches = batches
    if fresh is None or fresh.empty:
        # Пустая страница ≠ «расхождений нет» — покрытие не проверено.
        report.fetch_empty = True
        report.defects.append(
            "exchange returned NO data for the requested range — coverage "
            "UNVERIFIED (empty page is not 'no discrepancies')"
        )
        return report
    # Граница записи: закрытые бары относительно min(now, to).
    as_of = min(
        pd.Timestamp(datetime.now(timezone.utc)),
        pd.Timestamp(to_ms, unit="ms", tz="UTC"),
    )
    try:
        fresh_norm = normalize_ohlcv(fresh, timeframe, as_of_utc=as_of)
    except OhlcvValidationError as e:
        report.defects.append(f"fetched replacement failed validation: {e}")
        return report
    report.fetched_bars = len(fresh_norm)

    # ── 2. Сравнение со старым файлом (допуск объявлен заранее) ─────────
    old = _read_existing(path)
    fresh_ts = set(int(v) for v in _index_ms(fresh_norm.index))
    if old is not None and len(old):
        old_ms_arr = _index_ms(old.index)
        in_range_mask = (old_ms_arr >= from_ms) & (old_ms_arr <= to_ms)
        old_in_range = old[in_range_mask]
        old_in_ts = set(int(v) for v in old_ms_arr[in_range_mask])
    else:
        old_in_range = None
        old_in_ts = set()

    if old_in_range is not None and len(old_in_range):
        for ts, tsm in zip(fresh_norm.index, _index_ms(fresh_norm.index)):
            if int(tsm) not in old_in_ts:
                report.added += 1
                continue
            o = old_in_range.loc[ts]
            n = fresh_norm.loc[ts]
            price_diff = [
                f"{c} {float(o[c])} -> {float(n[c])}"
                for c in PRICE_COLS
                if not _close(float(o[c]), float(n[c]))
            ]
            vol_diff = not _close(float(o["volume"]), float(n["volume"]))
            if price_diff:
                report.price_mismatches.append(f"{ts.isoformat()}: {', '.join(price_diff)}")
            if vol_diff:
                report.volume_mismatches.append(
                    f"{ts.isoformat()}: volume {float(o['volume'])} -> {float(n['volume'])}"
                )
            if not price_diff and not vol_diff:
                report.unchanged += 1
        # бары старого файла, которых нет в свежей выгрузке
        fresh_only_ms = fresh_ts
        for ts, tsm in zip(old_in_range.index, _index_ms(old_in_range.index)):
            if int(tsm) not in fresh_only_ms:
                report.old_only.append(pd.Timestamp(int(tsm), unit="ms", tz="UTC").isoformat())
    else:
        report.added = len(fresh_norm)

    # gaps будущего результата — явно, включая границу листинга (range.start)
    if old is not None and len(old):
        old_outside = old[
            (_index_ms(old.index) < from_ms) | (_index_ms(old.index) > to_ms)
        ]
        merged_preview = pd.concat([old_outside, fresh_norm])
    else:
        merged_preview = fresh_norm
    report.gaps = _compute_gaps(merged_preview.index, _timeframe_to_ms(timeframe))

    # ── 3. dry-run: только отчёт ────────────────────────────────────────
    if not apply:
        return report

    # ── 4. apply: атомарная запись под lock-файлом ──────────────────────
    try:
        with _file_lock(path):
            _write_unified(
                merged_preview,
                symbol,
                market_type,
                timeframe,
                as_of_utc=as_of,
                source="repair",
                price_kind="last",
                requested_range={
                    "from": pd.Timestamp(from_ms, unit="ms", tz="UTC").isoformat(),
                    "to": pd.Timestamp(to_ms, unit="ms", tz="UTC").isoformat(),
                },
            )
    except (OSError, OhlcvValidationError) as e:
        report.defects.append(f"write failed (original file untouched): {e}")
        return report
    report.applied = True

    # read-only перепроверка результата (покрытие диапазона включительно)
    report.verify = verify_unified_file(
        path,
        expected_market=market_type,
        expected_symbol=symbol,
        expected_timeframe=timeframe,
        strict=False,
        requested_from=pd.Timestamp(from_ms, unit="ms", tz="UTC"),
        requested_to=pd.Timestamp(to_ms, unit="ms", tz="UTC"),
    )
    if not report.verify.ok:
        report.defects.extend(report.verify.errors)
    return report


def print_report(report: SymbolReport) -> None:
    """Печать отчёта по одному символу (честно и без сокрытия объёмов)."""
    print(f"[repair] {report.symbol} mode={report.mode}")
    print(f"  {TOLERANCE_NOTE}")
    if report.mode == "verify":
        v = report.verify
        if v is None:
            print("  verify: no report")
            return
        print(f"  verify: {'OK' if v.ok else 'FAILED'} ({v.rows} rows)")
        for e in v.errors:
            print(f"    ERROR: {e}")
        for w in v.warnings:
            print(f"    warning: {w}")
        return
    if report.fetch_empty:
        print("  fetch: EMPTY — coverage UNVERIFIED")
    else:
        print(
            f"  fetch: {report.fetched_bars} bars in {report.fetch_batches} batch(es)"
        )
    print(f"  unchanged: {report.unchanged}")
    print(f"  added (missing in cache): {report.added}")
    print(f"  price mismatches: {len(report.price_mismatches)}")
    for line in report.price_mismatches:
        print(f"    {line}")
    print(f"  volume mismatches: {len(report.volume_mismatches)}")
    for line in report.volume_mismatches:
        print(f"    {line}")
    print(
        f"  old bars absent from fresh fetch (dropped on apply): {len(report.old_only)}"
    )
    for line in report.old_only:
        print(f"    {line}")
    print(f"  gaps in result (declared in manifest): {len(report.gaps)}")
    for g in report.gaps:
        print(f"    {g['start']}..{g['end']} missing {g['missing_bars']}")
    if report.applied:
        print("  applied: rewritten atomically (source=repair), then re-verified")
    if report.verify is not None:
        print(f"  post-verify: {'OK' if report.verify.ok else 'FAILED'}")
        for e in report.verify.errors:
            print(f"    ERROR: {e}")
        for w in report.verify.warnings:
            print(f"    warning: {w}")
    pre = (
        report.added
        + len(report.price_mismatches)
        + len(report.volume_mismatches)
        + len(report.old_only)
    )
    if report.mode == "apply":
        state = "fixed by apply" if report.applied else "NOT applied"
        print(f"  pre-apply discrepancies: {pre} ({state})")
    else:
        print(f"  defects: {'YES' if report.has_defects else 'no'}")
    for d in report.defects:
        print(f"  DEFECT: {d}")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description=(
            "Repair the unified OHLCV cache for a date range (P0.2 §2.3). "
            + TOLERANCE_NOTE
        )
    )
    p.add_argument("--from", dest="date_from", default=None,
                   help="range start, UTC: YYYY-MM-DD[ HH:MM] (required unless --verify)")
    p.add_argument("--to", dest="date_to", default=None,
                   help="range end, UTC: YYYY-MM-DD[ HH:MM] (required unless --verify)")
    p.add_argument("--symbols", required=True,
                   help="comma-separated symbols, e.g. BTC/USDT,ETH/USDT")
    p.add_argument("--timeframe", default=BASE_TIMEFRAME,
                   help=f"base timeframe to repair (default {BASE_TIMEFRAME}; 1h/4h are resampled, not repaired)")
    p.add_argument("--market-type", default="swap")
    p.add_argument("--output-dir", type=Path, default=None,
                   help=f"cache directory (default {OHLCV_CACHE_DIR})")
    p.add_argument("--page-size", type=int, default=HISTORY_PAGE_SIZE)
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true",
                      help="write the repaired range (atomic, under a lock file)")
    mode.add_argument("--verify", action="store_true",
                      help="read-only strict verification; exit 1 on any defect/incomplete coverage")
    return p


def _parse_ms(value: str | None, label: str) -> int | None:
    if value is None:
        return None
    ts = pd.Timestamp(value)
    if ts.tzinfo is None:
        ts = ts.tz_localize("UTC")
    else:
        ts = ts.tz_convert("UTC")
    return int(ts.value // 10**6)


async def run(args: argparse.Namespace) -> int:
    symbols = [s.strip() for s in args.symbols.split(",") if s.strip()]
    if not symbols:
        print("no symbols given", file=sys.stderr)
        return 2
    from_ms = _parse_ms(args.date_from, "--from")
    to_ms = _parse_ms(args.date_to, "--to")
    if not args.verify and (from_ms is None or to_ms is None):
        print("--from and --to are required (repair targets an explicit range)", file=sys.stderr)
        return 2
    if from_ms is not None and to_ms is not None and from_ms >= to_ms:
        print("--from must be earlier than --to", file=sys.stderr)
        return 2
    output_dir = Path(args.output_dir) if args.output_dir else Path(OHLCV_CACHE_DIR)

    print(TOLERANCE_NOTE)
    exit_code = 0
    for symbol in symbols:
        report = await repair_symbol(
            symbol,
            timeframe=args.timeframe,
            market_type=args.market_type,
            from_ms=from_ms,
            to_ms=to_ms,
            output_dir=output_dir,
            apply=args.apply,
            verify_only=args.verify,
            page_size=args.page_size,
        )
        print_report(report)
        if args.apply:
            # apply: ненулевой exit только если дефекты ОСТАЛИСЬ (сбой
            # fetch/записи, непроверенное покрытие, пост-verify FAILED);
            # найденные и исправленные расхождения — успех.
            if (
                report.fetch_empty
                or report.defects
                or not report.applied
                or (report.verify is not None and not report.verify.ok)
            ):
                exit_code = 1
        elif report.has_defects:
            exit_code = 1
    return exit_code


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return asyncio.run(run(args))


if __name__ == "__main__":
    raise SystemExit(main())
