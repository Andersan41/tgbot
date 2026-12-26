"""
OHLCV cache layer for deterministic A/B/n backtests.

Fetches data once from BingX, saves to disk as parquet files.
Subsequent runs load from cache instead of fetching live.

Usage:
    # Cache all symbols (3900 candles each)
    python -m backtest.cache_ohlcv

    # Cache specific symbols
    python -m backtest.cache_ohlcv --symbols BTC/USDT,ETH/USDT

    # Use cached data in run_abn (monkey-patches exchange_client)
    # Just import and call patch_exchange() before running presets
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sys
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterator, Optional

import numpy as np
import pandas as pd
from loguru import logger

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from config.settings import config
from data.exchange_client import exchange_client

# ── Legacy fixed-count cache (reports/abn/ohlcv_cache/) ──────────────────────
CACHE_DIR = Path(__file__).parent.parent / "reports" / "abn" / "ohlcv_cache"

# ── Unified OHLCV cache (ohlcv_cache/) ───────────────────────────────────────
# Базовый таймфрейм 15m хранится здесь. Остальные TF строятся ресемплингом.
OHLCV_CACHE_DIR = Path(__file__).parent.parent / "ohlcv_cache"
BASE_TIMEFRAME = "15m"
PARQUET_COMPRESSION = "zstd"

# Колонки, хранимые в unified-кэше (порядок фиксирован).
UNIFIED_OHLCV_COLUMNS = ["open", "high", "low", "close", "volume"]

DEFAULT_SYMBOLS = [
    "BTC/USDT", "ETH/USDT", "XRP/USDT", "SOL/USDT", "DOGE/USDT",
    "AVAX/USDT", "LINK/USDT", "ADA/USDT", "DOT/USDT", "UNI/USDT",
    "NEAR/USDT", "APT/USDT", "ARB/USDT", "OP/USDT", "SUI/USDT",
    "INJ/USDT", "WIF/USDT", "FLOKI/USDT", "FIL/USDT", "GRT/USDT",
]

TIMEFRAME = "1h"
CONFIRM_TIMEFRAME = "15m"
DEFAULT_CANDLES = 3900
# For 15m confirm TF, we need more candles to cover the same time period
# 3900 candles on 1h = ~162 days; 162 days on 15m = ~162 * 24 * 4 = 15,552 candles
# BingX max per request is 998, so we need ~16 pages
CONFIRM_CANDLES = 15552


def _cache_path(symbol: str, timeframe: str, candles: int) -> Path:
    """Return cache file path for a given symbol/timeframe/candles."""
    safe_symbol = symbol.replace("/", "_")
    return CACHE_DIR / f"{safe_symbol}_{timeframe}_{candles}.parquet"


def load_cached(symbol: str, timeframe: str, candles: int) -> pd.DataFrame | None:
    """Load cached OHLCV data if available.

    Raises ValueError if the cached file exists but does not contain a
    DatetimeIndex — this means the file was written with ``index=False``
    and is therefore invalid (time-alignment cannot be guaranteed).
    """
    path = _cache_path(symbol, timeframe, candles)
    if path.exists():
        df = pd.read_parquet(path)
        if not isinstance(df.index, pd.DatetimeIndex):
            raise ValueError(
                f"Cache file {path.name} has {type(df.index).__name__} index "
                f"instead of DatetimeIndex. Delete the file and re-cache."
            )
        if len(df) >= candles * 0.9:  # Allow 10% tolerance
            return df
    return None


def save_cached(symbol: str, timeframe: str, candles: int, df: pd.DataFrame) -> None:
    """Save OHLCV data to cache with DatetimeIndex preserved.

    P0.2 (§2.2 п.1): перед записью — та же нормализация/проверки, что в
    ``save_unified`` (UTC, сетка timeframe, конечность OHLCV, геометрия
    OHLC, volume >= 0, только закрытые бары); запись атомарная (временный
    файл + os.replace) под lock-файлом — сбой не уничтожает старый файл.
    """
    path = _cache_path(symbol, timeframe, candles)
    prepared = normalize_ohlcv(df, timeframe, as_of_utc=datetime.now(timezone.utc))
    with _file_lock(path):
        _atomic_to_parquet(prepared, path, index=True)


# ── Max-history cache ──────────────────────────────────────────────────────
# The fixed-count cache above keys files by requested candle count and requires
# >=90% of that count on load. For multi-year training the usable depth varies
# per symbol (some altcoins are recent listings — see scripts/probe_history_depth.py),
# so a fixed request would perpetually cache-miss on shallow symbols. The max cache
# stores "as deep as the exchange served" under a stable `<sym>_<tf>_max.parquet`
# name and accepts whatever was stored, validated by DatetimeIndex rather than count.


def _max_cache_path(symbol: str, timeframe: str) -> Path:
    """Return the max-history cache file path for a symbol/timeframe."""
    safe_symbol = symbol.replace("/", "_")
    return CACHE_DIR / f"{safe_symbol}_{timeframe}_max.parquet"


def load_cached_max(symbol: str, timeframe: str) -> pd.DataFrame | None:
    """Load the deepest-available cached OHLCV series if present.

    Unlike ``load_cached`` there is no candle-count threshold — the file holds
    whatever depth the exchange served at cache time. Raises ValueError if the
    file exists but lacks a DatetimeIndex (written with ``index=False``).
    """
    path = _max_cache_path(symbol, timeframe)
    if not path.exists():
        return None
    df = pd.read_parquet(path)
    if not isinstance(df.index, pd.DatetimeIndex):
        raise ValueError(
            f"Cache file {path.name} has {type(df.index).__name__} index "
            f"instead of DatetimeIndex. Delete the file and re-cache."
        )
    return df


def save_cached_max(symbol: str, timeframe: str, df: pd.DataFrame) -> None:
    """Save the deepest-available OHLCV series with DatetimeIndex preserved.

    P0.2: та же нормализация/проверки и атомарная запись, что в ``save_cached``.
    """
    path = _max_cache_path(symbol, timeframe)
    prepared = normalize_ohlcv(df, timeframe, as_of_utc=datetime.now(timezone.utc))
    with _file_lock(path):
        _atomic_to_parquet(prepared, path, index=True)


async def fetch_and_cache_max(symbol: str, timeframe: str, cap_candles: int) -> pd.DataFrame | None:
    """Fetch as much history as the exchange serves (up to cap) and cache it.

    Reuses the existing cached file when present (no re-fetch). ``cap_candles``
    is only a safety ceiling; the paginator stops earlier when the exchange runs
    out of history.
    """
    cached = load_cached_max(symbol, timeframe)
    if cached is not None:
        print(f"  [CACHE HIT] {symbol} {timeframe} max → {len(cached)} rows "
              f"({cached.index[0]} → {cached.index[-1]})")
        return cached

    print(f"  [FETCH] {symbol} {timeframe} max (cap={cap_candles})...", end=" ", flush=True)
    t0 = time.time()
    df = await exchange_client.fetch_ohlcv_paginated(
        symbol, timeframe, total_limit=cap_candles, page_size=998,
    )
    elapsed = time.time() - t0
    if df is None or df.empty:
        print(f"NO DATA ({elapsed:.1f}s)")
        return None
    print(f"{len(df)} rows, {df.index[0]} → {df.index[-1]} ({elapsed:.1f}s)")

    save_cached_max(symbol, timeframe, df)
    return df


def validate_time_overlap(
    df_1h: pd.DataFrame,
    df_15m: pd.DataFrame,
    min_overlap_pct: float = 0.90,
) -> None:
    """Validate that 1h and 15m DataFrames have sufficient temporal overlap.

    Raises ValueError if the overlap is below *min_overlap_pct* of the
    1h time range.

    The overlap is computed as:
        overlap_hours = length of intersection([1h_start, 1h_end], [15m_start, 15m_end])
        overlap_pct  = overlap_hours / (1h_end - 1h_start in hours)
    """
    if not isinstance(df_1h.index, pd.DatetimeIndex) or not isinstance(df_15m.index, pd.DatetimeIndex):
        raise ValueError("Both DataFrames must have DatetimeIndex for overlap validation")

    h_start, h_end = df_1h.index.min(), df_1h.index.max()
    m_start, m_end = df_15m.index.min(), df_15m.index.max()

    overlap_start = max(h_start, m_start)
    overlap_end = min(h_end, m_end)

    if overlap_start >= overlap_end:
        raise ValueError(
            f"No temporal overlap between 1h ({h_start} → {h_end}) and "
            f"15m ({m_start} → {m_end}) data"
        )

    total_hours = (h_end - h_start).total_seconds() / 3600
    overlap_hours = (overlap_end - overlap_start).total_seconds() / 3600
    overlap_pct = overlap_hours / total_hours if total_hours > 0 else 0.0

    if overlap_pct < min_overlap_pct:
        raise ValueError(
            f"Temporal overlap {overlap_pct:.1%} is below threshold {min_overlap_pct:.0%}. "
            f"1h range: {h_start} → {h_end} ({total_hours:.0f}h). "
            f"15m range: {m_start} → {m_end}. "
            f"Overlap: {overlap_start} → {overlap_end} ({overlap_hours:.0f}h = {overlap_pct:.1%})"
        )


async def fetch_and_cache(symbol: str, timeframe: str, candles: int) -> pd.DataFrame:
    """Fetch OHLCV from exchange (with pagination) and cache to disk."""
    # Check cache first
    cached = load_cached(symbol, timeframe, candles)
    if cached is not None:
        print(f"  [CACHE HIT] {symbol} {timeframe} {candles}c → {len(cached)} rows")
        return cached

    # Fetch with pagination
    print(f"  [FETCH] {symbol} {timeframe} {candles}c...", end=" ", flush=True)
    t0 = time.time()
    df = await exchange_client.fetch_ohlcv_paginated(
        symbol, timeframe, total_limit=candles, page_size=998,
    )
    elapsed = time.time() - t0
    print(f"{len(df)} rows ({elapsed:.1f}s)")

    # Save to cache
    save_cached(symbol, timeframe, candles, df)
    return df


def patch_exchange_for_cache(symbol: str, timeframe: str, candles: int):
    """
    Monkey-patch exchange_client.fetch_ohlcv to use cached data.
    Call this before creating BacktestEngine.
    """
    cached = load_cached(symbol, timeframe, candles)
    if cached is None:
        raise FileNotFoundError(f"No cache for {symbol} {timeframe} {candles}")

    _orig_fetch = exchange_client.fetch_ohlcv

    async def _fetch_cached(s, tf, limit=200):
        if s == symbol and tf == timeframe:
            return cached.iloc[-limit:].copy() if limit < len(cached) else cached.copy()
        return await _orig_fetch(s, tf, limit)

    exchange_client.fetch_ohlcv = _fetch_cached
    return _orig_fetch


async def cache_all(symbols: list[str], timeframe: str, candles: int, confirm_tf: str = None, confirm_candles: int = None):
    """Fetch and cache OHLCV for all symbols."""
    CACHE_DIR.mkdir(parents=True, exist_ok=True)

    # Connect to exchange first
    await exchange_client.connect()

    print(f"Caching {len(symbols)} symbols × {candles} candles ({timeframe})")
    if confirm_tf:
        print(f"Also caching {confirm_tf} data ({confirm_candles} candles)")
    print(f"Cache dir: {CACHE_DIR}")

    total_rows = 0
    for i, symbol in enumerate(symbols, 1):
        print(f"\n[{i}/{len(symbols)}] {symbol}")
        # Cache primary timeframe
        df = await fetch_and_cache(symbol, timeframe, candles)
        if df is not None and not df.empty:
            total_rows += len(df)
        
        # Cache confirmation timeframe if specified
        if confirm_tf and confirm_candles:
            df_confirm = await fetch_and_cache(symbol, confirm_tf, confirm_candles)
            if df_confirm is not None and not df_confirm.empty:
                total_rows += len(df_confirm)
        
        await asyncio.sleep(0.5)  # Rate limit

    print(f"\nDone: {total_rows:,} total rows cached")
    await exchange_client.close()


# ── Unified history cache (ohlcv_cache/{SYMBOL}_{market}_15m.parquet) ───────
# Только базовый таймфрейм 15m хранится на диске. 1h/2h/4h/1d/1w строятся
# ресемплингом на лету (backtest/resampler.py).

HISTORY_PAGE_SIZE = 998
HISTORY_MAX_BATCHES = 5000
HISTORY_MAX_EMPTY_BATCHES = 5
HISTORY_RETRY_ATTEMPTS = 5
HISTORY_RETRY_BACKOFF = [1, 2, 4, 8]  # секунды между попытками


# ── P0.2: нормализация на границе записи, manifest, безопасная запись ───────
#
# Требования плана §2.2:
#  * единые проверки на границе записи (save_unified + legacy save_cached/
#    save_cached_max): UTC, сетка timeframe, уникальность, конечность OHLCV,
#    геометрия OHLC, volume >= 0 — и только закрытые бары
#    (open_time + tf_ms <= as_of_utc);
#  * перекрытие хвоста OVERLAP_BARS при обновлении — новая строка побеждает;
#  * атомарная запись (временный файл + os.replace) под межпроцессным
#    lock-файлом: ремонт и scheduler не пишут один файл одновременно;
#  * manifest происхождения данных рядом с parquet (биржа, рынок, символ,
#    вид цены, TF, UTC-диапазон, gaps, момент записи, параметры проверки,
#    хеш файла) — имя файла биржи не содержит, поэтому биржи/рынки
#    разводятся в manifest;
#  * строгая проверка чтения (verify_unified_file) — read-only.

OVERLAP_BARS = 6                  # K: баров перекрытия хвоста (техпараметр, §2.2 п.2)
MANIFEST_SUFFIX = ".manifest.json"
LOCK_SUFFIX = ".lock"
LOCK_STALE_SECONDS = 600          # lock старше — считается брошенным
TAIL_STALENESS_WARN = timedelta(days=1)   # «устаревший хвост» → только warning
FLOAT_ABS_TOL = 1e-6              # допуск float при сравнении (ремонт/verify)
FLOAT_REL_TOL = 1e-6
MANIFEST_SCHEMA_VERSION = 1
ONE_MINUTE_DEFAULT_DAYS = 30      # дефолт глубины для 1m (многолетняя минутинка не качается)
DEFAULT_HISTORY_YEARS = 3


class OhlcvValidationError(ValueError):
    """Нарушение проверок качества/границы записи OHLCV-кэша (P0.2)."""


def _coerce_as_of(as_of_utc) -> pd.Timestamp:
    """Граница записи → tz-aware UTC Timestamp (None → сейчас, локальный clock)."""
    if as_of_utc is None:
        as_of_utc = datetime.now(timezone.utc)
    ts = pd.Timestamp(as_of_utc)
    if ts.tzinfo is None:
        ts = ts.tz_localize("UTC")
    else:
        ts = ts.tz_convert("UTC")
    return ts


def _grid_offset_ms(timeframe: str) -> int:
    """Смещение сетки от epoch: неделя стартует с понедельника 1970-01-05."""
    return 4 * 86_400_000 if timeframe.strip().lower().endswith("w") else 0


def _index_ms(index: pd.DatetimeIndex) -> np.ndarray:
    """Epoch-миллисекунды DatetimeIndex.

    Независимо от внутренних единиц pandas (ns/us/… — ``asi8`` в pandas 3.x
    возвращает единицы индекса), поэтому через разницу с epoch, а не деление.
    """
    return np.asarray(
        (index - pd.Timestamp("1970-01-01", tz="UTC")) // pd.Timedelta("1ms"),
        dtype=np.int64,
    )


def _off_grid_mask(index: pd.DatetimeIndex, timeframe: str) -> np.ndarray:
    """True для баров, не лежащих на UTC-сетке *timeframe*."""
    tf_ms = _timeframe_to_ms(timeframe)
    ms = _index_ms(index)
    return ((ms - _grid_offset_ms(timeframe)) % tf_ms) != 0


def normalize_ohlcv(
    df: pd.DataFrame,
    timeframe: str,
    *,
    as_of_utc=None,
    require_ohlcv: bool = True,
) -> pd.DataFrame:
    """Единая нормализация и проверка на границе записи (P0.2 §2.2 п.1).

    Индекс приводится к DatetimeIndex UTC (naive трактуется как UTC); далее
    проверяются: сетка *timeframe*, конечность OHLCV, геометрия OHLC,
    volume >= 0, уникальность времён. Пишутся только закрытые бары:
    ``open_time + tf_ms <= as_of_utc`` («незакрытая свеча» не попадает в файл).

    Дубликаты: одинаковые строки схлопываются; противоречивые разрешаются в
    пользу строки, полученной ПОЗЖЕ (keep="last" — приоритет времени
    получения, а не случайный keep-first) с предупреждением в лог.

    Raises:
        OhlcvValidationError: любое нарушение проверок, включая случай, когда
            после фильтра закрытых баров не осталось ни одной строки.
    """
    if not isinstance(df, pd.DataFrame):
        raise OhlcvValidationError(f"expected DataFrame, got {type(df).__name__}")
    tf_ms = _timeframe_to_ms(timeframe)
    as_of = _coerce_as_of(as_of_utc)

    out = df
    if not isinstance(out.index, pd.DatetimeIndex):
        if "timestamp" in out.columns:
            out = out.set_index("timestamp")
        try:
            out.index = pd.to_datetime(out.index, utc=True)
        except (TypeError, ValueError) as e:
            raise OhlcvValidationError(
                f"index is not datetime-like ({type(df.index).__name__}): {e}"
            ) from e
    else:
        out = out.copy()
        out.index = (
            out.index.tz_localize("UTC") if out.index.tz is None
            else out.index.tz_convert("UTC")
        )

    if len(out) == 0:
        raise OhlcvValidationError("refusing to write an empty OHLCV frame")

    if require_ohlcv:
        missing = [c for c in UNIFIED_OHLCV_COLUMNS if c not in out.columns]
        if missing:
            raise OhlcvValidationError(f"missing OHLCV columns: {missing}")

    off = _off_grid_mask(out.index, timeframe)
    if off.any():
        bad = list(out.index[off][:3])
        raise OhlcvValidationError(
            f"{int(off.sum())} bars off the {timeframe} UTC grid (e.g. {bad})"
        )

    if require_ohlcv:
        try:
            vals = out[UNIFIED_OHLCV_COLUMNS].to_numpy(dtype=float)
        except (TypeError, ValueError) as e:
            raise OhlcvValidationError(f"non-numeric OHLCV columns: {e}") from e
        if not np.isfinite(vals).all():
            raise OhlcvValidationError("non-finite OHLCV values (NaN/inf)")
        o, h, l, c = (out[k].to_numpy() for k in ("open", "high", "low", "close"))
        bad_geom = int(((h < l) | (h < o) | (h < c) | (l > o) | (l > c)).sum())
        if bad_geom:
            raise OhlcvValidationError(
                f"{bad_geom} bars violate OHLC geometry (high/low vs open/close)"
            )
        if (out["volume"] < 0).any():
            raise OhlcvValidationError("negative volume values")

    # Граница записи: только бары, закрытые к as_of (§2.2 п.1).
    as_of_ms = int(as_of.value // 10**6)
    closed = (_index_ms(out.index) + tf_ms) <= as_of_ms
    if not closed.any():
        raise OhlcvValidationError(
            f"no bars closed by as_of={as_of.isoformat()} — nothing to write"
        )
    out = out[closed]

    # Дубликаты: keep="last" — поздняя запись (более свежее получение) побеждает.
    if out.index.has_duplicates:
        dup = out.reset_index()
        ts_col = dup.columns[0]
        d = dup[dup.duplicated(subset=[ts_col], keep=False)]
        d_unique = d.drop_duplicates()
        n_conflict = int(len(d_unique) - d_unique[ts_col].nunique())
        if n_conflict:
            logger.warning(
                f"normalize_ohlcv({timeframe}): {n_conflict} timestamps with "
                f"conflicting duplicate rows — resolved keep-last (receipt order)"
            )
        out = out[~out.index.duplicated(keep="last")]

    return out.sort_index()


def _compute_gaps(index: pd.DatetimeIndex, tf_ms: int) -> list[dict]:
    """Недостающие интервалы внутри [min, max] — объявленные gaps (§2.2 п.4)."""
    if len(index) < 2:
        return []
    ms = _index_ms(index)
    delta = np.diff(ms)
    gaps: list[dict] = []
    for i in np.flatnonzero(delta > tf_ms):
        gaps.append({
            "start": pd.Timestamp(int(ms[i]) + tf_ms, unit="ms", tz="UTC").isoformat(),
            "end": pd.Timestamp(int(ms[i + 1]) - tf_ms, unit="ms", tz="UTC").isoformat(),
            "missing_bars": int(delta[i] // tf_ms - 1),
        })
    return gaps


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _atomic_to_parquet(
    df: pd.DataFrame,
    path: Path,
    *,
    index: bool,
    compression: str = "snappy",
) -> None:
    """Временный файл рядом с целью + атомарный ``os.replace`` (§2.2 п.3).

    Сбой записи/замены не уничтожает существующий файл; временный файл
    удаляется. Вызывать под ``_file_lock(path)``.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=path.name + ".", suffix=".tmp", dir=str(path.parent),
    )
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        df.to_parquet(tmp, index=index, compression=compression)
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _atomic_write_text(path: Path, text: str) -> None:
    """Атомарная запись текстового sidecar (manifest) — как _atomic_to_parquet."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=path.name + ".", suffix=".tmp", dir=str(path.parent),
    )
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


@contextmanager
def _file_lock(path: Path, timeout: float = 60.0,
               stale_after: float = LOCK_STALE_SECONDS) -> Iterator[None]:
    """Межпроцессная блокировка одного файла кэша (P0.2 §2.2 п.3).

    ``repair_ohlcv_cache.py`` и scheduler не должны писать один файл
    одновременно. Lock-файл создаётся рядом с целью (``O_CREAT|O_EXCL``);
    брошенный lock старше *stale_after* освобождается с предупреждением;
    ожидание дольше *timeout* завершается ``OhlcvValidationError``.
    Один lock в другой не вкладывается (см. ``_write_unified``).
    """
    lock = path.with_name(path.name + LOCK_SUFFIX)
    lock.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + timeout
    while True:
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            try:
                age = time.time() - lock.stat().st_mtime
            except OSError:
                continue  # как раз освободили
            if age > stale_after:
                logger.warning(
                    f"breaking stale OHLCV lock {lock.name} (age {age:.0f}s)"
                )
                try:
                    lock.unlink()
                except OSError:
                    pass
                continue
            if time.monotonic() > deadline:
                raise OhlcvValidationError(
                    f"timeout waiting for OHLCV lock {lock.name}"
                )
            time.sleep(0.05)
            continue
        with os.fdopen(fd, "w") as fh:
            fh.write(str(os.getpid()))
        break
    try:
        yield
    finally:
        try:
            lock.unlink(missing_ok=True)
        except OSError:
            pass


def manifest_path(path: Path) -> Path:
    """Sidecar-манифест происхождения данных для unified-файла."""
    return Path(path).with_name(Path(path).name + MANIFEST_SUFFIX)


def _write_manifest(
    path: Path,
    frame: pd.DataFrame,
    *,
    symbol: str,
    market_type: str,
    timeframe: str,
    as_of_utc: pd.Timestamp,
    source: str,
    price_kind: str,
    file_sha256: str,
    file_bytes: int,
    requested_range: dict | None = None,
) -> dict:
    """Записать manifest происхождения рядом с parquet (атомарно).

    Поля (§2.2 п.4): биржа, рынок/контракт, символ, вид цены, TF,
    UTC-диапазон, gaps, момент записи, параметры проверки, хеш файла.
    """
    idx = pd.DatetimeIndex(pd.to_datetime(frame["timestamp"], utc=True))
    tf_ms = _timeframe_to_ms(timeframe)
    manifest: dict = {
        "schema_version": MANIFEST_SCHEMA_VERSION,
        "exchange": getattr(config.exchange, "name", "unknown"),
        "market_type": market_type,
        "symbol": symbol,
        "timeframe": timeframe,
        "price_kind": price_kind,
        "as_of_utc": pd.Timestamp(as_of_utc).isoformat(),
        "written_at_utc": _coerce_as_of(None).isoformat(),
        "source": source,
        "range": {
            "start": idx[0].isoformat(),
            "end": idx[-1].isoformat(),
            "bars": int(len(idx)),
        },
        "gaps": _compute_gaps(idx, tf_ms),
        "validation": {
            "closed_only": "open_time + tf_ms <= as_of_utc",
            "grid": f"{timeframe}@{_grid_offset_ms(timeframe)}ms",
            "finite": True,
            "geometry": True,
            "volume_nonneg": True,
            "dedup": "keep_last_by_receipt_order",
        },
        "file": {
            "name": path.name,
            "sha256": file_sha256,
            "bytes": int(file_bytes),
        },
    }
    if requested_range is not None:
        manifest["requested_range"] = requested_range
    _atomic_write_text(manifest_path(path), json.dumps(manifest, indent=2, ensure_ascii=False))
    return manifest


def parse_unified_name(path: Path) -> dict[str, str] | None:
    """``{safe}_{market}_{tf}.parquet`` → symbol/market_type/timeframe.

    Имя файла биржи не содержит (§2.2 п.4) — сверяется с manifest.
    """
    name = Path(path).name
    if not name.endswith(".parquet"):
        return None
    parts = name[: -len(".parquet")].split("_")
    if len(parts) < 3:
        return None
    timeframe, market = parts[-1], parts[-2]
    symbol = "_".join(parts[:-2]).replace("_", "/")
    if not symbol or not market or not timeframe:
        return None
    return {"symbol": symbol, "market_type": market, "timeframe": timeframe}


@dataclass
class VerifyReport:
    """Результат read-only проверки unified-файла (P0.2 §2.2 п.5)."""

    path: str
    ok: bool
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    rows: int = 0
    manifest: dict | None = None


def verify_unified_file(
    path: Path,
    *,
    expected_exchange: str | None = None,
    expected_market: str | None = None,
    expected_symbol: str | None = None,
    expected_timeframe: str | None = None,
    strict: bool = False,
    max_tail_age: timedelta | None = TAIL_STALENESS_WARN,
    requested_from=None,
    requested_to=None,
) -> VerifyReport:
    """Строгая проверка чтения unified-файла — только чтение (§2.2 п.5).

    Ошибки (strict → ``OhlcvValidationError``):
      * manifest отсутствует/не читается — происхождение/покрытие
        непроверены;
      * расхождение источника: exchange/market/symbol/timeframe в manifest
        против ожидаемых значений и против имени файла;
      * невалидные данные: дубликаты, off-grid, несортированность,
        нефинитовые OHLCV, геометрия, отрицательный volume;
      * «незакрытая свеча»: бар с ``open_time + tf_ms > manifest.as_of_utc``;
      * непроверенное покрытие: данные не совпадают с manifest.range/gaps
        (файл менялся без manifest), либо при ``requested_from/to`` —
        непокрытые бары в запрошенном диапазоне (включая области до
        начала данных — листинг/недокачка; пустая выгрузка не считается
        «расхождений нет»).

    Предупреждения (никогда не исключение — только для просмотра):
      * «устаревший хвост» — последний бар закрыт раньше *max_tail_age*
        (отдельная проверка, не путать с «незакрытой свечой»).

    Ничего не пишет и файл не блокирует.
    """
    path = Path(path)
    errors: list[str] = []
    warnings: list[str] = []
    manifest: dict | None = None
    rows = 0
    df: pd.DataFrame | None = None

    # 1. Данные.
    try:
        raw = pd.read_parquet(path)
    except Exception as e:  # noqa: BLE001 — любой сбой чтения = дефект
        errors.append(f"unreadable parquet: {e}")
        raw = None
    if raw is not None:
        if isinstance(raw.index, pd.DatetimeIndex):
            df = raw
        elif "timestamp" in raw.columns:
            df = raw.set_index("timestamp")
        else:
            errors.append(
                f"index is {type(raw.index).__name__} and no timestamp column"
            )
        if df is not None:
            try:
                if df.index.tz is None:
                    df.index = df.index.tz_localize("UTC")
                else:
                    df.index = df.index.tz_convert("UTC")
            except (TypeError, ValueError) as e:
                errors.append(f"index is not UTC-datetime: {e}")
                df = None

    # 2. Manifest (источник/покрытие).
    mpath = manifest_path(path)
    if not mpath.exists():
        errors.append("manifest missing (provenance/coverage unverified)")
    else:
        try:
            manifest = json.loads(mpath.read_text(encoding="utf-8"))
        except Exception as e:  # noqa: BLE001
            errors.append(f"manifest unreadable: {e}")

    # Хеш файла из manifest: файл менялся без перезаписи manifest?
    if manifest:
        fsha = (manifest.get("file") or {}).get("sha256")
        if fsha:
            try:
                actual = _sha256_file(path)
            except OSError as e:
                errors.append(f"cannot hash file: {e}")
            else:
                if actual != fsha:
                    errors.append(
                        "file sha256 differs from manifest "
                        "(file changed without manifest)"
                    )

    tf_name = (manifest or {}).get("timeframe") or expected_timeframe
    if tf_name is None:
        parsed = parse_unified_name(path)
        tf_name = parsed["timeframe"] if parsed else None
    tf_ms: int | None = None
    if tf_name is not None:
        try:
            tf_ms = _timeframe_to_ms(tf_name)
        except ValueError:
            errors.append(f"unknown timeframe {tf_name!r}")

    if df is not None:
        rows = len(df)
        if not df.index.is_monotonic_increasing:
            errors.append("index not sorted ascending")
            df = df.sort_index()
        if df.index.has_duplicates:
            errors.append(
                f"duplicate timestamps: {int(df.index.duplicated().sum())}"
            )
        if tf_ms is not None:
            off = _off_grid_mask(df.index, tf_name)
            if off.any():
                errors.append(
                    f"{int(off.sum())} bars off the {tf_name} UTC grid"
                )
        missing = [c for c in UNIFIED_OHLCV_COLUMNS if c not in df.columns]
        if missing:
            errors.append(f"missing OHLCV columns: {missing}")
        else:
            try:
                vals = df[UNIFIED_OHLCV_COLUMNS].to_numpy(dtype=float)
            except (TypeError, ValueError) as e:
                errors.append(f"non-numeric OHLCV columns: {e}")
                vals = None
            if vals is not None:
                if not np.isfinite(vals).all():
                    errors.append("non-finite OHLCV values (NaN/inf)")
                o, h, l, c = (df[k].to_numpy() for k in ("open", "high", "low", "close"))
                bad_geom = int(((h < l) | (h < o) | (h < c) | (l > o) | (l > c)).sum())
                if bad_geom:
                    errors.append(f"{bad_geom} bars violate OHLC geometry")
                n_neg = int((df["volume"] < 0).sum())
                if n_neg:
                    errors.append(f"{n_neg} bars with negative volume")

        # «Незакрытая свеча» — отдельная проверка против manifest.as_of_utc.
        if manifest and tf_ms is not None and "as_of_utc" in manifest:
            as_of_ms = int(pd.Timestamp(manifest["as_of_utc"]).value // 10**6)
            unclosed = int(((_index_ms(df.index) + tf_ms) > as_of_ms).sum())
            if unclosed:
                errors.append(
                    f"unclosed bars (open_time + tf > manifest.as_of_utc): {unclosed}"
                )

        # «Устаревший хвост» — отдельная проверка, только warning.
        if max_tail_age is not None and tf_ms is not None and rows:
            last_close = df.index.max() + pd.Timedelta(milliseconds=tf_ms)
            age = _coerce_as_of(None) - _coerce_as_of(last_close)
            if age > max_tail_age:
                warnings.append(
                    f"stale tail: last bar closed {age} ago (> {max_tail_age})"
                )

        # Покрытие: данные обязаны совпадать с manifest.range/gaps.
        if manifest:
            rng = manifest.get("range") or {}
            gaps_m = manifest.get("gaps")
            if not rng or gaps_m is None:
                errors.append("manifest has no verified coverage (range/gaps missing)")
            elif tf_ms is not None:
                try:
                    m_start = pd.Timestamp(rng["start"])
                    m_end = pd.Timestamp(rng["end"])
                except Exception as e:  # noqa: BLE001
                    errors.append(f"manifest.range unreadable: {e}")
                else:
                    if (
                        df.index.min() != m_start
                        or df.index.max() != m_end
                        or rows != rng.get("bars")
                    ):
                        errors.append(
                            "file content does not match manifest.range "
                            "(written without manifest?)"
                        )
                    if _compute_gaps(df.index, tf_ms) != gaps_m:
                        errors.append(
                            "data gaps differ from manifest.gaps "
                            "(coverage not verified)"
                        )

            # Запрошенный диапазон: каждый бар либо в данных, либо в gaps.
            if (
                requested_from is not None
                and requested_to is not None
                and tf_ms is not None
                and gaps_m is not None
            ):
                off = _grid_offset_ms(tf_name)
                f_ms = int(_coerce_as_of(requested_from).value // 10**6)
                t_ms = int(_coerce_as_of(requested_to).value // 10**6)
                first = f_ms + ((off - f_ms) % tf_ms)
                # Граница записи та же, что при записи: бар закрыт к to
                # (open + tf_ms <= to) — слот open-времени, не закрытия.
                slots: set[int] = set()
                s = first
                while s + tf_ms <= t_ms:
                    slots.add(s)
                    s += tf_ms
                have = set(_index_ms(df.index).tolist())
                for g in gaps_m:
                    gs = int(pd.Timestamp(g["start"]).value // 10**6)
                    ge = int(pd.Timestamp(g["end"]).value // 10**6)
                    have.update(range(gs, ge + 1, tf_ms))
                missing_slots = sorted(slots - have)
                if missing_slots:
                    first_ms = missing_slots[0]
                    errors.append(
                        f"incomplete coverage in requested range: "
                        f"{len(missing_slots)} bars missing "
                        f"(first {pd.Timestamp(first_ms, unit='ms', tz='UTC').isoformat()}; "
                        f"pre-listing/unfetched regions count as missing)"
                    )

    # 3. Сверка источника: manifest ↔ имя файла ↔ ожидаемые значения.
    if manifest:
        parsed = parse_unified_name(path)
        if parsed:
            for key in ("symbol", "market_type", "timeframe"):
                mval, fname_val = manifest.get(key), parsed[key]
                if mval and mval != fname_val:
                    errors.append(
                        f"source mismatch: manifest.{key}={mval!r} != file name {fname_val!r}"
                    )
        for key, exp in (
            ("exchange", expected_exchange),
            ("market_type", expected_market),
            ("symbol", expected_symbol),
            ("timeframe", expected_timeframe),
        ):
            if exp is not None and manifest.get(key) != exp:
                errors.append(
                    f"source mismatch: manifest.{key}={manifest.get(key)!r} "
                    f"!= expected {exp!r}"
                )

    report = VerifyReport(
        path=str(path),
        ok=not errors,
        errors=errors,
        warnings=warnings,
        rows=rows,
        manifest=manifest,
    )
    for w in warnings:
        logger.warning(f"verify {path.name}: {w}")
    if strict and errors:
        raise OhlcvValidationError(
            f"verify failed for {path.name}: " + "; ".join(errors)
        )
    return report


def unified_cache_path(
    symbol: str,
    market_type: str,
    timeframe: str = BASE_TIMEFRAME,
    cache_dir: Path | None = None,
) -> Path:
    """Return ohlcv_cache/{safe_symbol}_{market_type}_{timeframe}.parquet.

    Имя файла не содержит биржи (разведение источников — в manifest,
    см. ``_write_manifest``). *cache_dir* — для repair-скрипта с --output-dir.
    """
    safe_symbol = symbol.replace("/", "_")
    d = OHLCV_CACHE_DIR if cache_dir is None else Path(cache_dir)
    return d / f"{safe_symbol}_{market_type}_{timeframe}.parquet"


def _to_unified_df(df: pd.DataFrame) -> pd.DataFrame:
    """Normalise a DataFrame into the unified on-disk format.

    Returns columns [timestamp, open, high, low, close, volume], sorted by
    timestamp ascending, deduped on timestamp (P0.2: keep="last" — поздняя
    запись побеждает, а не случайный keep-first). ``timestamp`` is tz-aware UTC.

    Note: запись идёт через ``save_unified``/``normalize_ohlcv``; хелпер
    оставлен для совместимости и тестов.
    """
    if not isinstance(df.index, pd.DatetimeIndex):
        if "timestamp" in df.columns:
            df = df.set_index("timestamp")
        df.index = pd.to_datetime(df.index, utc=True)
    elif df.index.tz is None:
        df.index = df.index.tz_localize("UTC")
    else:
        df.index = df.index.tz_convert("UTC")

    cols = [c for c in UNIFIED_OHLCV_COLUMNS if c in df.columns]
    out = df[cols].copy()
    out = out.reset_index(drop=True)  # убрать индекс (может называться 'timestamp')
    out["timestamp"] = df.index
    out = out[["timestamp"] + cols]
    out["timestamp"] = pd.to_datetime(out["timestamp"], utc=True)
    out = out.drop_duplicates(subset=["timestamp"], keep="last").sort_values("timestamp")
    return out.reset_index(drop=True)


def load_unified(
    symbol: str,
    market_type: str,
    timeframe: str = BASE_TIMEFRAME,
    *,
    verify: bool = False,
) -> Optional[pd.DataFrame]:
    """Load a unified-cache parquet as a DataFrame with DatetimeIndex (UTC).

    ``verify=True`` — перед чтением строгая read-only проверка
    (``verify_unified_file``): расхождение источника, невалидные бары,
    «незакрытая свеча», непроверенное покрытие → ``OhlcvValidationError``.
    """
    path = unified_cache_path(symbol, market_type, timeframe)
    if not path.exists():
        return None
    if verify:
        verify_unified_file(
            path,
            expected_market=market_type,
            expected_symbol=symbol,
            expected_timeframe=timeframe,
            strict=True,
        )
    df = pd.read_parquet(path)
    if isinstance(df.index, pd.DatetimeIndex):
        if df.index.tz is None:
            df.index = df.index.tz_localize("UTC")
        else:
            df.index = df.index.tz_convert("UTC")
    elif "timestamp" in df.columns:
        df = df.set_index("timestamp")
        df.index = pd.to_datetime(df.index, utc=True)
    df = df.sort_index()
    cols = [c for c in UNIFIED_OHLCV_COLUMNS if c in df.columns]
    if cols:
        df = df[cols]
    return df


def save_unified(
    df: pd.DataFrame,
    symbol: str,
    market_type: str,
    timeframe: str = BASE_TIMEFRAME,
    *,
    as_of_utc=None,
    source: str = "save_unified",
    price_kind: str = "last",
    requested_range: dict | None = None,
) -> Path:
    """Save a DataFrame to the unified parquet (zstd, validated, atomic).

    P0.2 (§2.2): нормализация и проверки на границе записи — см.
    ``normalize_ohlcv`` (только закрытые бары относительно *as_of_utc*,
    UTC, сетка, уникальность, конечность, геометрия, volume >= 0);
    запись временным файлом с атомарной заменой под lock-файлом (ремонт и
    scheduler не гоняются за один файл); рядом пишется manifest
    происхождения данных (биржа, рынок, символ, вид цены, TF, диапазон,
    gaps, параметры проверки, хеш файла).
    """
    path = unified_cache_path(symbol, market_type, timeframe)
    with _file_lock(path):
        return _write_unified(
            df, symbol, market_type, timeframe,
            as_of_utc=as_of_utc, source=source, price_kind=price_kind,
            requested_range=requested_range,
        )


def _write_unified(
    df: pd.DataFrame,
    symbol: str,
    market_type: str,
    timeframe: str = BASE_TIMEFRAME,
    *,
    as_of_utc=None,
    source: str = "save_unified",
    price_kind: str = "last",
    requested_range: dict | None = None,
) -> Path:
    """Записать unified-файл + manifest. Вызывать под ``_file_lock(path)``.

    Скачанное/полученное проверяется ДО подмены старого файла: любой
    ``OhlcvValidationError`` выходит до ``os.replace`` — исходный файл цел.
    """
    as_of = _coerce_as_of(as_of_utc)
    # Сузить до OHLCV до нормализации: лишние колонки не участвуют в dedup.
    cols = [c for c in UNIFIED_OHLCV_COLUMNS if c in df.columns]
    narrow = df[cols] if len(cols) == len(UNIFIED_OHLCV_COLUMNS) else df
    prepared = normalize_ohlcv(narrow, timeframe, as_of_utc=as_of)

    out = prepared.reset_index()
    out = out.rename(columns={out.columns[0]: "timestamp"})
    out["timestamp"] = pd.to_datetime(out["timestamp"], utc=True)
    out = out[["timestamp"] + UNIFIED_OHLCV_COLUMNS]

    path = unified_cache_path(symbol, market_type, timeframe)
    _atomic_to_parquet(out, path, index=False, compression=PARQUET_COMPRESSION)
    _write_manifest(
        path, out,
        symbol=symbol, market_type=market_type, timeframe=timeframe,
        as_of_utc=as_of, source=source, price_kind=price_kind,
        file_sha256=_sha256_file(path), file_bytes=path.stat().st_size,
        requested_range=requested_range,
    )
    return path


def _marker_path(path: Path) -> Path:
    """Sidecar-маркер «файл скачан целиком» (рядом с parquet)."""
    return path.with_suffix(path.suffix + ".done")


def _marker_exists(path: Path) -> bool:
    """True, если для кэша был создан маркер полной загрузки."""
    return _marker_path(path).exists()


def _write_marker(path: Path) -> None:
    """Пометить файл как полностью скачанный (не обрезанный/частичный).

    P0.2 (§2.2 п.3): ``.done`` — маркер ЗАВЕРШЕНИЯ скачивания, а не
    сертификат проверки данных; проверка — отдельно, ``verify_unified_file``
    / ``repair_ohlcv_cache.py --verify``. Ставится только после успешной
    записи файла и manifest.
    """
    _marker_path(path).write_text(
        f"download_complete at {datetime.now(timezone.utc).isoformat()}\n"
        "(download-completion marker only — NOT a data-verification "
        "certificate; use verify_unified_file / repair_ohlcv_cache.py --verify)\n",
        encoding="utf-8",
    )


def _timeframe_to_ms(tf: str) -> int:
    """Convert a bot timeframe ('15m', '1h', '4h', '1d', '1w') to milliseconds."""
    tf = tf.strip().lower()
    unit = tf[-1]
    mult = {"m": 60_000, "h": 3_600_000, "d": 86_400_000, "w": 604_800_000}
    if unit not in mult:
        raise ValueError(f"Unsupported timeframe '{tf}'")
    return int(tf[:-1]) * mult[unit]


def _fmt_ms(ms: int) -> str:
    """Format a millisecond timestamp for log messages (UTC)."""
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M")


async def _fetch_batch_with_retry(
    symbol: str,
    timeframe: str,
    end_time_ms: int,
    limit: int = HISTORY_PAGE_SIZE,
) -> Optional[pd.DataFrame]:
    """Fetch one page of history (ending before *end_time_ms*) with retry.

    Использует ``endTime`` (backward-пагинацию), а не ``since``: BingX
    не отдаёт глубокую историю через ``since``, но корректно работает
    с ``endTime``; Binance поддерживает оба. Батч возвращается отсортированным
    по возрастанию, последняя (самая свежая) свеча — на границе ``end_time``.

    Retries ONLY on ccxt.NetworkError / ccxt.RateLimitExceeded with delays
    1, 2, 4, 8 s — максимум ``HISTORY_RETRY_ATTEMPTS`` попыток на батч.
    Пустой ответ (None) не ретраится — он интерпретируется как конец истории.
    """
    import ccxt as ccxt_sync

    for attempt in range(1, HISTORY_RETRY_ATTEMPTS + 1):
        try:
            return await exchange_client.fetch_ohlcv(
                symbol, timeframe, limit=limit, drop_last=False,
                end_time=end_time_ms,
            )
        except (ccxt_sync.NetworkError, ccxt_sync.RateLimitExceeded) as e:
            if attempt >= HISTORY_RETRY_ATTEMPTS:
                logger.error(
                    f"fetch_history {symbol} {timeframe}: failed after "
                    f"{HISTORY_RETRY_ATTEMPTS} attempts at end={_fmt_ms(end_time_ms)} "
                    f"({e.__class__.__name__}: {e})"
                )
                raise
            delay = HISTORY_RETRY_BACKOFF[min(attempt - 1, len(HISTORY_RETRY_BACKOFF) - 1)]
            logger.warning(
                f"fetch_history {symbol} {timeframe}: batch attempt {attempt}/"
                f"{HISTORY_RETRY_ATTEMPTS} failed at end={_fmt_ms(end_time_ms)}, "
                f"retrying in {delay}s"
            )
            await asyncio.sleep(delay)
    return None


async def _fetch_backward(
    symbol: str,
    timeframe: str,
    end_ms: int,
    start_ms: int,
    page_size: int = HISTORY_PAGE_SIZE,
) -> tuple[Optional[pd.DataFrame], int]:
    """Backward-paginate candles from *end_ms* back to *start_ms*.

    Возвращает (combined DataFrame | None, число батчей). Каждый батч
    запрашивается с ``endTime`` и отсекается снизу до ``start_ms``.
    Стопы:
      - батч пуст (история закончилась) → break
      - последняя (самая старая) свеча батча <= ``start_ms`` → цель достигнута
      - ``end_time`` не продвинулся назад (защита от зацикливания) → break
    """
    all_dfs: list[pd.DataFrame] = []
    end = end_ms
    prev_oldest: int | None = None
    batch_num = 0

    while batch_num < HISTORY_MAX_BATCHES:
        batch_num += 1
        df = await _fetch_batch_with_retry(symbol, timeframe, end, page_size)

        if df is None or df.empty:
            break  # история закончилась

        # отсекаем всё, что старше целевого начала
        df = df[df.index >= pd.to_datetime(start_ms, unit="ms", utc=True)]
        if len(df) == 0:
            break

        oldest = int(df.index[0].timestamp() * 1000)
        newest = int(df.index[-1].timestamp() * 1000)

        # защита от зацикливания: батч не ушёл в прошлое
        if prev_oldest is not None and oldest >= prev_oldest:
            logger.warning(
                f"fetch_history {symbol} {timeframe}: no backward progress "
                f"(oldest={_fmt_ms(oldest)}), stopping"
            )
            break

        all_dfs.append(df)
        prev_oldest = oldest

        if batch_num % 10 == 0:
            logger.info(
                f"fetch_history {symbol} {timeframe}: {batch_num} batches, "
                f"{df.index[0]} → {df.index[-1]}, "
                f"{sum(len(d) for d in all_dfs):,} candles"
            )

        # цель достигнута — дошли до самого старого бара
        if oldest <= start_ms:
            break

        if len(df) < page_size:
            break  # биржа выдала меньше лимита — история закончилась

        # следующий батч — строго до самой старой свечи текущего
        end = oldest - 1
        await asyncio.sleep(0.05)  # rate limit guard

    if not all_dfs:
        return None, batch_num
    combined = pd.concat(all_dfs)
    # P0.2 (§2.2 п.2): приоритет времени получения — позднейший батч
    # (keep="last"), а не случайный keep-first; идентичные дубликаты
    # схлопываются тем же правилом.
    combined = combined[~combined.index.duplicated(keep="last")].sort_index()
    return combined, batch_num


async def fetch_full_history(
    symbol: str,
    years: int | None = None,
    timeframe: str = BASE_TIMEFRAME,
    market_type: str = "swap",
    page_size: int = HISTORY_PAGE_SIZE,
) -> None:
    """Download full history for a symbol into ohlcv_cache/ (P0.2 §2.3).

    Скачивает запрошенный ``timeframe`` как есть (раньше принудительно
    писался 15m — исправлено: так нужна настоящая 1m-загрузка для P0.3).
    ``years=None`` → глубина по умолчанию: ``DEFAULT_HISTORY_YEARS`` для
    старших TF и ``ONE_MINUTE_DEFAULT_DAYS`` для 1m — многолетняя
    минутинка по умолчанию не качается (явный ``years`` её разрешает).

    Ничего не возвращает — пишет parquet напрямую: нормализация на границе
    записи (только закрытые бары) + manifest, атомарно, под lock-файлом.
    Идемпотентно. Пустая выгрузка ≠ успех: файл и маркер не пишутся.

    Note: BingX отдаёт 15m только ~6 мес; Binance — 3+ года. Глубина реально
    ограничена тем, что отдаёт биржа. Полная загрузка помечается sidecar-
    маркером ``.done`` — это маркер завершения скачивания, НЕ сертификат
    проверки (см. ``_write_marker``, ``verify_unified_file``).
    """
    if timeframe != BASE_TIMEFRAME:
        logger.info(
            f"fetch_full_history: storing requested timeframe '{timeframe}' "
            f"(base cache timeframe is {BASE_TIMEFRAME})"
        )

    if years is not None:
        depth = timedelta(days=365 * years)
    elif timeframe == "1m":
        depth = timedelta(days=ONE_MINUTE_DEFAULT_DAYS)
    else:
        depth = timedelta(days=365 * DEFAULT_HISTORY_YEARS)

    await exchange_client.connect()

    as_of = _coerce_as_of(datetime.now(timezone.utc))
    now_ms = int(as_of.value // 10**6)
    start_ms = int((as_of - depth).value // 10**6)

    combined, batch_num = await _fetch_backward(symbol, timeframe, now_ms, start_ms, page_size)
    if combined is None or combined.empty:
        # Пустая страница ≠ «данные в порядке»: ни файла, ни .done.
        logger.warning(
            f"fetch_full_history {symbol} {timeframe}: no data fetched "
            f"({batch_num} batches)"
        )
        return

    path = unified_cache_path(symbol, market_type, timeframe)
    with _file_lock(path):
        _write_unified(
            combined, symbol, market_type, timeframe,
            as_of_utc=as_of, source="fetch_full_history", price_kind="last",
        )
        _write_marker(path)
    logger.info(
        f"fetch_full_history {symbol} {timeframe}: {len(combined):,} candles "
        f"({combined.index[0]} → {combined.index[-1]}) in {batch_num} batches "
        f"→ {path.name} (marked complete)"
    )


async def update_history(
    symbol: str,
    timeframe: str = BASE_TIMEFRAME,
    market_type: str = "swap",
    years: int | None = None,
    page_size: int = HISTORY_PAGE_SIZE,
) -> int:
    """Incrementally update the cached history for a symbol (P0.2 §2.2 п.2).

    Файл отсутствует/пуст/без маркера → полная загрузка. Иначе докачивается
    ХВОСТ с перекрытием ``OVERLAP_BARS`` баров:
    ``start = max_old_ts - (K-1)*tf_ms``. Фильтр ``new > max_old_ts`` и
    ранний return при «актуальном» хвосте убраны — хвост всегда проверяется
    и уточняется (T4), приоритет у окончательной НОВОЙ строки во всех слоях
    (T3): дубликаты перекрытия разрешаются keep="last" в ``normalize_ohlcv``.

    Замена скачивается и валидируется ДО подмены старого файла; запись —
    атомарная, под lock-файлом (гонка repair/scheduler исключена).
    Пустая выгрузка или бары без единого закрытого → возврат 0 без записи.

    Returns:
        Количество добавленных ИЛИ уточнённых (заменённых) свечей.
    """
    path = unified_cache_path(symbol, market_type, timeframe)
    if not path.exists():
        await fetch_full_history(symbol, years=years, timeframe=timeframe, market_type=market_type)
        df = load_unified(symbol, market_type, timeframe)
        return len(df) if df is not None else 0

    old = load_unified(symbol, market_type, timeframe)
    if old is None or len(old) == 0 or not _marker_exists(path):
        # файл пуст или скачан частично (до появления backward-pagination) —
        # полная перезагрузка вместо долива
        await fetch_full_history(symbol, years=years, timeframe=timeframe, market_type=market_type)
        df = load_unified(symbol, market_type, timeframe)
        return len(df) if df is not None else 0

    tf_ms = _timeframe_to_ms(timeframe)
    as_of = _coerce_as_of(datetime.now(timezone.utc))
    as_of_ms = int(as_of.value // 10**6)
    max_old_ts = int(old.index.max().value // 10**6)

    # Перекрытие K баров: хвост уточняется, даже когда кэш выглядит
    # актуальным (ранний return при max_old >= now - tf убран — §2.2 п.2).
    start_ms = max(0, max_old_ts - (OVERLAP_BARS - 1) * tf_ms)
    if start_ms >= as_of_ms:
        return 0  # в кэше бары не старше as_of — брать нечего

    if not exchange_client._markets_loaded:
        await exchange_client.connect()

    # докачиваем хвост с перекрытием: endTime=as_of, начало — K баров назад
    new_df, _ = await _fetch_backward(
        symbol, timeframe, as_of_ms, start_ms, page_size,
    )
    if new_df is None or new_df.empty:
        logger.debug(
            f"update_history {symbol} {timeframe}: tail fetch empty "
            f"(checked to {as_of.isoformat()})"
        )
        return 0

    # Валидация ЗАМЕНЫ до какой-либо записи: только закрытые бары,
    # остальные проверки — в normalize_ohlcv (OhlcvValidationError → файл цел).
    closed = (_index_ms(new_df.index) + tf_ms) <= as_of_ms
    if not closed.any():
        logger.debug(
            f"update_history {symbol} {timeframe}: tail has only open bars "
            f"— nothing closed yet"
        )
        return 0
    new_norm = normalize_ohlcv(new_df, timeframe, as_of_utc=as_of)

    added = 0
    with _file_lock(path):
        # Перечитываем под локом: repair мог перезаписать файл, пока мы
        # качали хвост; union с приоритетом новой строки.
        current = load_unified(symbol, market_type, timeframe)
        if current is None or len(current) == 0:
            current = old
        new_only = new_norm.index.difference(current.index)
        overlap = new_norm.index.intersection(current.index)
        replaced = sum(
            1 for ts in overlap
            if not current.loc[ts].equals(new_norm.loc[ts])
        )
        added = int(len(new_only)) + replaced
        if added:
            # concat: new_norm ПОСЛЕДНИЙ → keep="last" в нормализации → новое побеждает
            _write_unified(
                pd.concat([current, new_norm]),
                symbol, market_type, timeframe,
                as_of_utc=as_of, source="update_history", price_kind="last",
            )
        else:
            logger.debug(
                f"update_history {symbol} {timeframe}: tail checked, no changes"
            )

    if added:
        logger.info(
            f"update_history {symbol} {timeframe}: +{len(new_norm) - overlap.size}"
            f" new / {replaced} refined, total {len(current) + len(new_only)}"
        )
    return added


async def cache_all_max(symbols: list[str], timeframe: str, cap_candles: int):
    """Fetch and cache the deepest-available history for all symbols.

    Used by the self-learning feasibility spike to build a multi-year corpus.
    ``cap_candles`` is a safety ceiling (e.g. ~5y of 1h ≈ 45000); each symbol
    keeps whatever depth the exchange actually served.
    """
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    await exchange_client.connect()

    print(f"Caching MAX history for {len(symbols)} symbols ({timeframe}), cap={cap_candles} candles")
    print(f"Cache dir: {CACHE_DIR}")

    total_rows = 0
    for i, symbol in enumerate(symbols, 1):
        print(f"\n[{i}/{len(symbols)}] {symbol}")
        df = await fetch_and_cache_max(symbol, timeframe, cap_candles)
        if df is not None and not df.empty:
            total_rows += len(df)
        await asyncio.sleep(0.5)  # Rate limit

    print(f"\nDone: {total_rows:,} total rows cached")
    await exchange_client.close()


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Cache OHLCV data for deterministic backtests")
    parser.add_argument("--symbols", type=str, default=None)
    parser.add_argument("--candles", type=int, default=DEFAULT_CANDLES)
    parser.add_argument("--timeframe", type=str, default=TIMEFRAME)
    parser.add_argument("--confirm-tf", type=str, default=CONFIRM_TIMEFRAME,
                        help="Confirmation timeframe to cache (default: 15m)")
    parser.add_argument("--confirm-candles", type=int, default=CONFIRM_CANDLES,
                        help="Number of candles for confirmation timeframe")
    parser.add_argument("--max-history", action="store_true",
                        help="Cache the deepest-available history per symbol "
                             "(stored as <sym>_<tf>_max.parquet); --candles is the safety cap")
    args = parser.parse_args()

    symbols = args.symbols.split(",") if args.symbols else DEFAULT_SYMBOLS
    if args.max_history:
        # For --max-history, --candles acts as the paging safety ceiling.
        cap = args.candles if args.candles > DEFAULT_CANDLES else 45000
        asyncio.run(cache_all_max(symbols, args.timeframe, cap))
    else:
        asyncio.run(cache_all(symbols, args.timeframe, args.candles, args.confirm_tf, args.confirm_candles))
