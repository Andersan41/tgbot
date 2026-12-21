#!/usr/bin/env python
"""Сборщик входных JSON T0B (раздел 5.2 ТЗ) из локального кэша OHLCV.

Только чтение источника: сетевое обновление и автоматическое восстановление
исходной истории запрещены. Выходные JSON пишутся атомарно, с сортировкой
ключей и без меняющегося системного времени в значимой части — при
идентичном вводе результат побайтово воспроизводим.

Выходы:
  * ``inputs/visual.json``     — визуальный набор (BTC, ETH, SOL);
  * ``inputs/rz_t0.json``      — профиль T0 с тиком/объёмом по инструментам;
  * ``inputs/universe35.json`` — набор H-002 (35 пар) + статус H-004.

Каждая проблема фиксируется списком ``issues`` с точным путём и кодом
причины (``RZ_*``). Вызов без ``--require-ready`` формирует
диагностические результаты; ``--require-ready universe35`` завершает
команду ненулевым кодом без допуска исследовательского набора.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D, ROUND_HALF_UP
from pathlib import Path
from typing import Optional

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import pandas as pd  # noqa: E402

from backtest.cache_ohlcv import (  # noqa: E402
    MANIFEST_SCHEMA_VERSION, MANIFEST_SUFFIX, OhlcvValidationError,
    parse_unified_name, verify_unified_file,
)
from market_structure.range_zones.contracts import (  # noqa: E402
    EXPECTED_15M, MATRIX_ALLOWED, RangeZoneConfig, TF, to_canonical,
)
from market_structure.range_zones.scenarios import (  # noqa: E402
    estimate_tick_min_delta, grid_consistent,
)

SCHEMA_VERSION = 1
ALGORITHM_VERSION = "range_zones_t0_1"
EXPECTED_TIMEFRAME = "15m"
TF_15M = timedelta(minutes=15)

# Визуальный набор раздела 5.2 (сокращения разрешены только при
# однозначном соответствии рынку и контракту — сверяется ниже).
VISUAL_SYMBOLS = ("BTC/USDT", "ETH/USDT", "SOL/USDT")

# Объём: подтверждённые торговые свечи Binance/Bybit (раздел 5.2,
# строка «Подтверждённый торговый объём»). Имя биржи само по себе не
# доказывает семантику: требуется источник, добывающий OHLCV штатным
# запросом свечей у этой биржи.
TRADING_SOURCES = frozenset({"update_history", "fetch_full_history"})
TRADING_EXCHANGES = {"binance": "base_asset"}
# B16: для Binance USDⓈ-M swap — ссылка на USDⓈ-M Kline Data (не Spot).
BINANCE_KLINE_DOC = (
    "https://developers.binance.com/docs/derivatives/usds-margined-futures/"
    "market-data/rest-api/Kline-Candlestick-Data"
)
BINANCE_SPOT_DOC = (
    "https://developers.binance.com/en/docs/catalog/"
    "core-trading-spot-trading/api/rest-api/market"
)
CODE_PATH_REF = "backtest/cache_ohlcv.py:update_history->data/exchange_client"

# Схема 2 входов (раздел 2.5/2.6).
SPEC_SCHEMA_VERSION = 2
WARMUP_BARS_REQUIRED = 916
# Пулы исследовательского набора (раздел 2.6); выбор не автоматический.
_POOL_A29 = (
    "1000PEPE/USDT", "AAVE/USDT", "ADA/USDT", "APE/USDT", "APT/USDT",
    "ARB/USDT", "ATOM/USDT", "AVAX/USDT", "BCH/USDT", "BNB/USDT",
    "BTC/USDT", "CRV/USDT", "DOGE/USDT", "DOT/USDT", "ETH/USDT",
    "FET/USDT", "INJ/USDT", "LDO/USDT", "LINK/USDT", "LTC/USDT",
    "NEAR/USDT", "OP/USDT", "PENDLE/USDT", "SNX/USDT", "SOL/USDT",
    "SUI/USDT", "UNI/USDT", "XRP/USDT", "ZEC/USDT",
)
_POOL_B34 = tuple(sorted(set(_POOL_A29) | {
    "POL/USDT", "TAO/USDT", "TIA/USDT", "WIF/USDT", "ZRO/USDT",
}))
POOLS = {
    "A29": {
        "symbols": _POOL_A29,
        "window": {"start_utc": "2023-08-27T08:00:00Z",
                   "end_utc": "2026-12-17T13:15:00Z"},
        "warmup_bars": WARMUP_BARS_REQUIRED,
    },
    "B34": {
        "symbols": _POOL_B34,
        "window": {"start_utc": "2024-09-23T04:00:00Z",
                   "end_utc": "2026-12-17T13:15:00Z"},
        "warmup_bars": WARMUP_BARS_REQUIRED,
    },
}

# Проверенный исторический отчёт с зафиксированным составом H-002
# (раздел 5.2 п.5: «привязать к известному набору эксперимента H-002»).
COMPOSITION_REPORT = "reports/dealing_range/H-002_mode_b_1d.json"

EXIT_OK = 0
EXIT_NOT_READY = 1
EXIT_FATAL = 2
EXIT_CONFLICT = 3


# --------------------------------------------------------------- утилиты


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def make_issue(path: str, code: str, detail: str = "",
               severity: str = "blocking") -> dict:
    return {"path": path, "code": code, "detail": detail,
            "severity": severity}


def iso(value: datetime) -> str:
    t = value.astimezone(timezone.utc)
    if t.microsecond:
        return t.strftime("%Y-%m-%dT%H:%M:%S.%f") + "+00:00"
    return t.strftime("%Y-%m-%dT%H:%M:%S+00:00")


def parse_iso(value: str) -> datetime:
    t = datetime.fromisoformat(value)
    if t.tzinfo is None or t.utcoffset() is None:
        raise ValueError("RZ_NAIVE_TIME")
    return t.astimezone(timezone.utc)


def share(count: int, total: int) -> str:
    if total <= 0:
        return "0"
    v = D(count) / D(total)
    return format(v.quantize(D("0.000001"), rounding=ROUND_HALF_UP), "f")


def rel_to(path: Path, root: Path) -> str:
    """Путь относительно корня входов/выходов; на разных дисках —
    абсолютный (иначе os.path.relpath падает на Windows)."""
    try:
        return Path(os.path.relpath(path, root)).as_posix()
    except ValueError:
        return Path(path).resolve().as_posix()


def atomic_write_json(path: Path, obj: dict) -> bytes:
    payload = (json.dumps(obj, sort_keys=True, indent=2,
                          ensure_ascii=False) + "\n").encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "wb") as fh:
        fh.write(payload)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)
    return payload


def read_frame(path: Path) -> pd.DataFrame:
    """Чтение unified-парquet с проверками схемы, UTC и порядка.

    Сортировка молча не выполняется: несортированный ряд — дефект.
    """
    raw = pd.read_parquet(path)
    if isinstance(raw.index, pd.DatetimeIndex):
        df = raw
    elif "timestamp" in raw.columns:
        df = raw.set_index("timestamp")
    else:
        raise ValueError("RZ_SCHEMA_COLUMNS")
    if df.index.tz is None:
        df.index = df.index.tz_localize("UTC")
    else:
        df.index = df.index.tz_convert("UTC")
    if not df.index.is_monotonic_increasing:
        raise ValueError("RZ_UNSORTED")
    for col in ("open", "high", "low", "close", "volume"):
        if col not in df.columns:
            raise ValueError("RZ_SCHEMA_COLUMNS")
    return df[["open", "high", "low", "close", "volume"]]


def warmup_plan(cfg: RangeZoneConfig) -> tuple:
    """Прогрев до начала измерений: полная недельная корзина + прогрев
    ATR по H4 + скользящее среднее объёма (в слотах 15m)."""
    bars = (EXPECTED_15M[TF.W1]
            + cfg.atr_len * EXPECTED_15M[TF.H4]
            + cfg.vol_sma_len)
    composition = (
        f"W1 bucket {EXPECTED_15M[TF.W1]} + "
        f"H4 ATR({cfg.atr_len}) x {EXPECTED_15M[TF.H4]} + "
        f"volume SMA({cfg.vol_sma_len})"
    )
    return bars, composition


def warmup_prefix_hash(df: pd.DataFrame) -> str:
    """Хеш префикса прогрева (каноническое представление строк)."""
    h = hashlib.sha256()
    for ts, row in df.iterrows():
        line = "|".join([
            iso(ts.to_pydatetime()),
            str(to_canonical(D(str(row["open"])))),
            str(to_canonical(D(str(row["high"])))),
            str(to_canonical(D(str(row["low"])))),
            str(to_canonical(D(str(row["close"])))),
            "na" if pd.isna(row["volume"]) else str(to_canonical(D(str(row["volume"])))),
        ])
        h.update(line.encode("utf-8"))
        h.update(b"\n")
    return h.hexdigest()


def ohlc_prices(df: pd.DataFrame) -> list:
    prices = set()
    for col in ("open", "high", "low", "close"):
        for v in df[col].tolist():
            if v is None or (isinstance(v, float) and pd.isna(v)):
                continue
            prices.add(D(str(v)))
    return sorted(prices)


# ------------------------------------------------------- фаза A: манифесты


def load_manifest(path: Path, issues: list) -> Optional[dict]:
    mpath = path.with_name(path.name + MANIFEST_SUFFIX)
    rel = mpath.name
    if not mpath.exists():
        issues.append(make_issue(str(mpath.as_posix()), "RZ_MANIFEST_MISSING",
                                 "sidecar manifest отсутствует"))
        return None
    try:
        manifest = json.loads(mpath.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        issues.append(make_issue(str(mpath.as_posix()),
                                 "RZ_MANIFEST_UNREADABLE", str(e)))
        return None
    if not isinstance(manifest, dict):
        issues.append(make_issue(str(mpath.as_posix()),
                                 "RZ_MANIFEST_UNREADABLE", "not an object"))
        return None
    if manifest.get("schema_version") != MANIFEST_SCHEMA_VERSION:
        issues.append(make_issue(
            str(mpath.as_posix()), "RZ_MANIFEST_SCHEMA",
            f"schema_version={manifest.get('schema_version')!r}, "
            f"expected {MANIFEST_SCHEMA_VERSION}"))
        return None
    required = ("exchange", "market_type", "symbol", "timeframe",
                "price_kind", "source", "as_of_utc", "range", "gaps",
                "validation", "file")
    missing = [k for k in required if k not in manifest]
    if missing:
        issues.append(make_issue(
            str(mpath.as_posix()), "RZ_MANIFEST_FIELD_MISSING",
            ", ".join(missing)))
        return None
    rng = manifest["range"] or {}
    for k in ("start", "end", "bars"):
        if k not in rng:
            issues.append(make_issue(
                str(mpath.as_posix()), "RZ_MANIFEST_FIELD_MISSING",
                f"range.{k}"))
            return None
    fmeta = manifest["file"] or {}
    sha = fmeta.get("sha256")
    if not isinstance(sha, str) or not sha.strip():
        issues.append(make_issue(str(mpath.as_posix()), "RZ_EMPTY_SHA",
                                 "file.sha256 пуст"))
        return None
    if not isinstance(fmeta.get("bytes"), int) or fmeta["bytes"] <= 0:
        issues.append(make_issue(str(mpath.as_posix()),
                                 "RZ_MANIFEST_FIELD_MISSING",
                                 "file.bytes"))
        return None
    if manifest.get("timeframe") != EXPECTED_TIMEFRAME:
        issues.append(make_issue(
            str(mpath.as_posix()), "RZ_CONTRACT_MISMATCH",
            f"timeframe={manifest.get('timeframe')!r}"))
        return None
    if manifest.get("price_kind") != "last":
        issues.append(make_issue(
            str(mpath.as_posix()), "RZ_PRICE_KIND_UNSUPPORTED",
            f"price_kind={manifest.get('price_kind')!r}"))
        return None
    return manifest


def collect_datasets(cache_dir: Path) -> tuple:
    """Фаза A: обнаружение файлов, манифесты, дедупликация идентичностей."""
    issues: list = []
    entries: list = []
    paths = sorted(cache_dir.glob(f"*_{EXPECTED_TIMEFRAME}.parquet"))
    for path in paths:
        local: list = []
        manifest = load_manifest(path, local)
        parsed = parse_unified_name(path)
        if parsed is None:
            local.append(make_issue(str(path.as_posix()), "RZ_NAME_PARSE",
                                    "имя файла не даёт symbol/market/tf"))
        elif manifest is not None:
            for key in ("symbol", "market_type", "timeframe"):
                if manifest.get(key) != parsed[key]:
                    local.append(make_issue(
                        str(path.as_posix()), "RZ_NAME_MISMATCH",
                        f"manifest.{key}={manifest.get(key)!r} != "
                        f"filename {parsed[key]!r}"))
        identity = None
        if manifest is not None:
            identity = (manifest["exchange"], manifest["market_type"],
                        manifest["symbol"], manifest["timeframe"])
            # Сверка размера и SHA-256 с фактическим файлом.
            actual_sha = sha256_file(path)
            if actual_sha != manifest["file"]["sha256"]:
                local.append(make_issue(
                    str(path.as_posix()), "RZ_SHA_MISMATCH",
                    f"manifest={manifest['file']['sha256'][:16]}... "
                    f"actual={actual_sha[:16]}..."))
            actual_bytes = path.stat().st_size
            if actual_bytes != manifest["file"]["bytes"]:
                local.append(make_issue(
                    str(path.as_posix()), "RZ_BYTES_MISMATCH",
                    f"manifest={manifest['file']['bytes']} "
                    f"actual={actual_bytes}"))
        entries.append({
            "path": path,
            "manifest": manifest,
            "identity": identity,
            "issues": local,
        })
    # Дубликаты идентичностей не допускаются в подтверждённую выборку.
    groups: dict = {}
    for e in entries:
        if e["identity"] is not None:
            groups.setdefault(e["identity"], []).append(e)
    for ident, members in sorted(groups.items(), key=lambda kv: kv[0]):
        if len(members) > 1:
            for e in members:
                e["issues"].append(make_issue(
                    str(e["path"].as_posix()), "RZ_DUPLICATE_INSTRUMENT",
                    "identity=" + "|".join(map(str, ident))))
    return entries


def consensus(entries: list, key: int) -> Optional[str]:
    counts = Counter(e["identity"][key] for e in entries
                     if e["identity"] is not None)
    if not counts:
        return None
    ranked = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    if len(ranked) > 1 and ranked[0][1] == ranked[1][1]:
        return None                      # ничья — согласованности нет
    return ranked[0][0]


# ------------------------------------------------------- фаза B: проверки


def verify_dataset(entry: dict, *, expected_exchange: Optional[str],
                   expected_market: Optional[str],
                   requested_from: Optional[datetime],
                   requested_to: Optional[datetime],
                   expected_symbol: Optional[str] = None) -> list:
    """Строгая проверка выбранного файла (B15): полный expected_symbol,
    биржа, рынок, ТФ и интервал передаются в verify_unified_file."""
    path = entry["path"]
    sym = expected_symbol
    if sym is None:
        m = entry.get("manifest") or {}
        sym = m.get("symbol") or (parse_unified_name(path) or {}).get("symbol")
    issues: list = []
    if sym is None:
        issues.append(make_issue(str(path.as_posix()), "RZ_VERIFY_FAILED",
                                 "expected_symbol не определён"))
        return issues
    try:
        verify_unified_file(
            path,
            expected_exchange=expected_exchange,
            expected_market=expected_market,
            expected_symbol=sym,
            expected_timeframe=EXPECTED_TIMEFRAME,
            strict=True,
            max_tail_age=None,
            requested_from=requested_from,
            requested_to=requested_to,
        )
    except OhlcvValidationError as e:
        issues.append(make_issue(str(path.as_posix()), "RZ_VERIFY_FAILED",
                                 str(e)))
    except (OSError, ValueError) as e:
        issues.append(make_issue(str(path.as_posix()), "RZ_VERIFY_FAILED",
                                 f"{type(e).__name__}: {e}"))
    return issues


def find_grid_violation(df: pd.DataFrame, tick: D) -> Optional[tuple]:
    """Первое (по времени) нарушение кратности тику: (idx, ts, price)."""
    cols = ["open", "high", "low", "close"]
    violating = set()
    for p in ohlc_prices(df):
        if p <= 0 or (p / tick) != (p / tick).to_integral_value():
            violating.add(p)
    if not violating:
        return None
    for idx, ts in enumerate(df.index):
        for col in cols:
            v = df[col].iloc[idx]
            if v is None or (isinstance(v, float) and pd.isna(v)):
                continue
            p = D(str(v))
            if p in violating:
                return idx, ts, p
    return None


def derive_tick(df: pd.DataFrame, warmup_df: pd.DataFrame,
                warmup_start: datetime, warmup_end: datetime,
                path: Path, issues: list) -> tuple:
    """Оценка шага цены строго на прогреве до начала измерений."""
    prices = ohlc_prices(warmup_df)
    prefix_sha = warmup_prefix_hash(warmup_df) if len(warmup_df) else None
    prefix = {
        "start_utc": iso(warmup_start),
        "end_utc": iso(warmup_end),
        "bars": int(len(warmup_df)),
        "sha256": prefix_sha,
    }
    tick = estimate_tick_min_delta(prices)
    if tick is None or tick <= 0:
        issues.append(make_issue(
            str(path.as_posix()), "RZ_TICK_UNKNOWN",
            "плоский прогрев: положительных разностей нет"))
        return None, prefix
    if not grid_consistent(prices, tick):
        issues.append(make_issue(
            str(path.as_posix()), "RZ_TICK_UNKNOWN",
            f"прогрев несовместим с сеткой tick={tick}"))
        return None, prefix
    # Позднее нарушение кратности: фиксируем слот, прошлое не изменяем.
    viol = find_grid_violation(df, tick)
    if viol is not None:
        idx_v, ts_v, p_v = viol
        issues.append(make_issue(
            str(path.as_posix()), "RZ_TICK_GRID_LATE",
            f"первое нарушение кратности на idx={idx_v} "
            f"ts={iso(ts_v.to_pydatetime())} price={p_v} tick={tick}"))
        return None, prefix
    return tick, prefix


def volume_kind_of(manifest: dict,
                   spec_volume: Optional[dict] = None) -> tuple:
    """Доказательство объёма (B16).

    При подтверждённой записи `volume` схемы 2 (kind trades/ticks,
    unit base_asset, field volume, проверенный provenance) — trades.
    Иначе для Binance USDⓈ-M swap источник и поле доказываются только
    USDⓈ-M Kline Data; без доказательств — unavailable."""
    source = manifest.get("source")
    exchange = manifest.get("exchange")
    market = manifest.get("market_type")
    if spec_volume is not None:
        # Схема 2: объём доказывается ТОЛЬКО записью volume (B16).
        proven = (isinstance(spec_volume, dict)
                  and spec_volume.get("kind") in ("trades", "ticks")
                  and spec_volume.get("unit") == "base_asset"
                  and spec_volume.get("field") == "volume"
                  and spec_volume.get("provenance_ok"))
        if not proven or exchange not in TRADING_EXCHANGES \
                or source not in TRADING_SOURCES:
            return "unavailable", None, (
                f"source={source!r} exchange={exchange!r}: семантика ряда "
                f"объёма не доказана (раздел 5.2, «Неопределённое "
                f"происхождение»)")
        ref = (f"{CODE_PATH_REF}; {exchange} {market} USDⓈ-M kline "
               f"field=volume; {BINANCE_KLINE_DOC}; "
               f"provenance={spec_volume.get('provenance_ref')}")
        return str(spec_volume["kind"]), "base_asset", ref
    if source in TRADING_SOURCES and exchange in TRADING_EXCHANGES \
            and market in (None, "swap"):
        kind = "trades"
        unit = TRADING_EXCHANGES[exchange]
        ref = (f"{CODE_PATH_REF}; {exchange} {market or 'swap'} USDⓈ-M kline "
               f"field=volume; {BINANCE_KLINE_DOC}")
        return kind, unit, ref
    return "unavailable", None, (
        f"source={source!r} exchange={exchange!r}: семантика ряда "
        f"не доказана (раздел 5.2, «Неопределённое происхождение»)")


def volume_shares(df: pd.DataFrame, *,
                  interval: Optional[tuple] = None) -> dict:
    """Доли объёма: known / unknown / zero + явный счётчик zero_count.

    При заданном ``interval=(start, end)`` — строго по окну [start, end)
    (неизвестный объём отделён от нулевого) (B16)."""
    sub = df
    if interval is not None:
        start, end = interval
        sub = df.loc[(df.index >= pd.Timestamp(start))
                     & (df.index < pd.Timestamp(end))]
    vol = sub["volume"]
    total = int(len(vol))
    unknown = int(vol.isna().sum())
    zero_count = int((~vol.isna() & (vol == 0)).sum())
    known_nonzero = total - unknown - zero_count
    return {"known": share(known_nonzero, total),
            "unknown": share(unknown, total),
            "zero": share(zero_count, total),
            "zero_count": zero_count,
            "rows": total}


# ------------------------------------- схема 2: instrument-spec и selected

def _parse_utc_z(value) -> datetime:
    if not isinstance(value, str) or not value.endswith("Z"):
        raise ValueError("RZ_TIME_FORMAT")
    return parse_iso(value)


def _sha_ok(ref_dir: Path, row: dict, issues: list, where: str,
            severity: str = "blocking") -> bool:
    """provenance_ref (локальный путь) и provenance_sha256 (64 hex lower)."""
    ref = row.get("provenance_ref")
    sha = row.get("provenance_sha256")
    if ref is None or sha is None:
        issues.append(make_issue(where, "RZ_PROVENANCE_MISSING",
                                 "provenance_ref/provenance_sha256 отсутствуют",
                                 severity=severity))
        return False
    if (not isinstance(sha, str) or len(sha) != 64
            or any(c not in "0123456789abcdef" for c in sha)):
        issues.append(make_issue(where, "RZ_PROVENANCE_SHA_BAD", str(sha),
                                 severity=severity))
        return False
    if not isinstance(ref, str) or not ref.strip() or os.path.isabs(ref):
        issues.append(make_issue(where, "RZ_PROVENANCE_REF_BAD", str(ref),
                                 severity=severity))
        return False
    base = ref_dir.resolve()
    p = (base / ref).resolve()
    try:
        p.relative_to(base)
    except ValueError:
        issues.append(make_issue(where, "RZ_PROVENANCE_REF_BAD",
                                 "вне каталога спецификации",
                                 severity=severity))
        return False
    if not p.is_file():
        issues.append(make_issue(where, "RZ_PROVENANCE_MISSING",
                                 f"файл {ref} не найден", severity=severity))
        return False
    if sha256_file(p) != sha:
        issues.append(make_issue(where, "RZ_PROVENANCE_SHA_MISMATCH", ref,
                                 severity=severity))
        return False
    return True


def load_instrument_spec(spec, spec_dir: Path) -> tuple:
    """Схема 2 ``--instrument-spec`` (раздел 2.5, B13/B16).

    Возвращает (map[(exchange,market,symbol,tf)] -> entry, issues).
    Плоская схема 1 не выдаёт исследовательского допуска."""
    issues: list = []
    res: dict = {}
    if not isinstance(spec, dict):
        issues.append(make_issue("instrument_spec", "RZ_SPEC_INVALID",
                                 "не объект"))
        return res, issues
    if spec.get("schema_version") != SPEC_SCHEMA_VERSION:
        issues.append(make_issue(
            "instrument_spec", "RZ_SPEC_SCHEMA_V1",
            f"schema_version={spec.get('schema_version')!r}: плоская схема 1 "
            "не даёт исследовательского допуска без миграции доказательств"))
        return res, issues
    rows = spec.get("instruments")
    if not isinstance(rows, list) or not rows:
        issues.append(make_issue("instrument_spec", "RZ_SPEC_EMPTY",
                                 "instruments пуст"))
        return res, issues
    required = ("exchange", "market_type", "symbol", "exchange_symbol",
                "contract_type", "timeframe", "price_kind", "source",
                "tick_intervals", "volume")
    seen: set = set()
    dup_keys: set = set()
    for idx, row in enumerate(rows):
        where = f"instrument_spec.instruments[{idx}]"
        if not isinstance(row, dict):
            issues.append(make_issue(where, "RZ_SPEC_INVALID", "не объект"))
            continue
        missing = [k for k in required if row.get(k) is None]
        if missing:
            issues.append(make_issue(where, "RZ_SPEC_FIELD_MISSING",
                                     ", ".join(missing)))
            continue
        key = (row["exchange"], row["market_type"], row["symbol"],
               row["timeframe"])
        if key in seen:
            issues.append(make_issue(where, "RZ_DUPLICATE_INSTRUMENT_KEY",
                                     "|".join(map(str, key))))
            dup_keys.add(key)
            res.pop(key, None)
            continue
        seen.add(key)
        ok = True
        # volume: доказательство источника, поля и единицы (B16)
        vol = row.get("volume")
        if not isinstance(vol, dict):
            issues.append(make_issue(where + ".volume", "RZ_SPEC_FIELD_MISSING",
                                     "volume не объект"))
            continue
        vol_ok = (vol.get("kind") in ("trades", "ticks")
                  and vol.get("unit") == "base_asset"
                  and vol.get("field") == "volume")
        prov_ok = _sha_ok(spec_dir, vol, issues, where + ".volume",
                          severity="warning")
        if not (vol_ok and prov_ok):
            if not (vol_ok and not prov_ok):
                issues.append(make_issue(where + ".volume",
                                         "RZ_VOLUME_KIND_UNPROVEN",
                                         "volume не доказан (kind/unit/field)",
                                         severity="warning"))
            # H-004 блокируется, но тик инструмента не обязан падать.
        vol = dict(vol, provenance_ok=bool(vol_ok and prov_ok))
        # tick_intervals: непустой, отсортированный, без дыр/перекрытий
        ivs = row.get("tick_intervals")
        if not isinstance(ivs, list) or not ivs:
            issues.append(make_issue(where, "RZ_TICK_INTERVALS_EMPTY",
                                     "пустой массив tick_intervals"))
            continue
        parsed: list = []
        for j, iv in enumerate(ivs):
            iwhere = f"{where}.tick_intervals[{j}]"
            if not isinstance(iv, dict):
                issues.append(make_issue(iwhere, "RZ_TICK_INTERVAL_INVALID",
                                         "не объект"))
                ok = False
                continue
            try:
                start = _parse_utc_z(iv.get("effective_from_utc"))
                end = _parse_utc_z(iv.get("effective_to_utc"))
                if not start < end:
                    raise ValueError("RZ_TICK_INTERVAL_ORDER")
                tick = D(str(iv.get("tick_size")))
                if not tick.is_finite() or tick <= 0:
                    raise ValueError("RZ_BAD_TICK")
                if not isinstance(iv.get("tick_source"), str) \
                        or not iv["tick_source"]:
                    raise ValueError("RZ_TICK_SOURCE_MISSING")
                if iv.get("change_ref") is not None \
                        and not isinstance(iv["change_ref"], str):
                    raise ValueError("RZ_CHANGE_REF_BAD")
            except (ValueError, ArithmeticError) as err:
                issues.append(make_issue(iwhere, "RZ_TICK_INTERVAL_INVALID",
                                         str(err)))
                ok = False
                continue
            if not _sha_ok(spec_dir, iv, issues, iwhere):
                ok = False
            parsed.append((start, end, tick, iv))
        ordered = sorted(parsed, key=lambda x: x[0])
        if [p[0] for p in parsed] != [p[0] for p in ordered]:
            issues.append(make_issue(where, "RZ_TICK_INTERVALS_UNSORTED",
                                     "интервалы не отсортированы"))
            ok = False
        for a, b in zip(ordered, ordered[1:]):
            if a[1] > b[0]:
                issues.append(make_issue(
                    where, "RZ_TICK_INTERVAL_OVERLAP",
                    f"{iso(a[1])} > {iso(b[0])}"))
                ok = False
            elif a[1] < b[0]:
                issues.append(make_issue(
                    where, "RZ_TICK_INTERVAL_GAP",
                    f"{iso(a[1])} .. {iso(b[0])}"))
                ok = False
        res[key] = {"row": row, "intervals": tuple(ordered),
                    "volume": vol, "ok": ok}
    for key in dup_keys:
        res.pop(key, None)
    return res, issues


def tick_at(intervals: tuple, ts: datetime) -> Optional[D]:
    t = ts.replace(tzinfo=timezone.utc) if ts.tzinfo is None \
        else ts.astimezone(timezone.utc)
    for start, end, tick, _ in intervals:
        if start <= t < end:
            return tick
    return None


def active_intervals(intervals: tuple, warmup_start: Optional[datetime],
                     window_end: Optional[datetime]) -> list:
    """Хеш-активная часть интервалов: только пересекающие [warmup, end)."""
    out = []
    for start, end, tick, _ in intervals:
        lo = max(start, warmup_start) if warmup_start is not None else start
        hi = min(end, window_end) if window_end is not None else end
        if lo < hi:
            out.append({"effective_from_utc": iso(lo),
                        "effective_to_utc": iso(hi),
                        "tick_size": str(tick)})
    return out


def check_tick_intervals(df: pd.DataFrame, intervals: tuple, *,
                         warmup_start: Optional[datetime],
                         window_end: Optional[datetime],
                         path: Path, issues: list) -> bool:
    """Покрытие и проверка O/H/L/C по тику на открытие 15m-слота (B13).

    На границе effective_from_utc действует новый тик; смена внутри 15m
    без доказуемой разбивки блокирует слот; старые экстремумы не
    перепроверяются по новой сетке (действует тик своего слота)."""
    if warmup_start is not None and intervals[0][0] > warmup_start:
        issues.append(make_issue(str(path.as_posix()),
                                 "RZ_TICK_INTERVAL_COVERAGE",
                                 f"нет покрытия от {iso(warmup_start)}"))
        return False
    if window_end is not None and intervals[-1][1] < window_end:
        issues.append(make_issue(str(path.as_posix()),
                                 "RZ_TICK_INTERVAL_COVERAGE",
                                 f"нет покрытия до {iso(window_end)}"))
        return False
    boundaries = [iv[0] for iv in intervals[1:]]
    lo = pd.Timestamp(warmup_start) if warmup_start is not None else None
    hi = pd.Timestamp(window_end) if window_end is not None else None
    for idx, ts in enumerate(df.index):
        if lo is not None and ts < lo:
            continue
        if hi is not None and ts >= hi:
            continue
        t = ts.to_pydatetime()
        t = t.replace(tzinfo=timezone.utc) if t.tzinfo is None \
            else t.astimezone(timezone.utc)
        tick = tick_at(intervals, t)
        if tick is None:
            issues.append(make_issue(str(path.as_posix()),
                                     "RZ_TICK_INTERVAL_COVERAGE",
                                     f"слот {iso(t)} вне интервалов"))
            return False
        for bnd in boundaries:
            if t < bnd < t + TF_15M:
                issues.append(make_issue(
                    str(path.as_posix()), "RZ_TICK_SPLIT_SLOT",
                    f"смена тика {iso(bnd)} внутри 15m слота {iso(t)}"))
                return False
        for col in ("open", "high", "low", "close"):
            v = df[col].iloc[idx]
            if v is None or (isinstance(v, float) and pd.isna(v)):
                continue
            p = D(str(v))
            if p <= 0 or (p / tick) != (p / tick).to_integral_value():
                issues.append(make_issue(
                    str(path.as_posix()), "RZ_TICK_GRID_LATE",
                    f"первое нарушение кратности на idx={idx} "
                    f"ts={iso(t)} price={p} tick={tick}"))
                return False
    return True


# ------------------------------------------------------------ сборка выхода


def load_json_arg(path_str: Optional[str], what: str) -> Optional[dict]:
    if path_str is None:
        return None
    p = Path(path_str)
    if not p.exists():
        print(f"RZ_FATAL: {what} not found: {p}", file=sys.stderr)
        raise SystemExit(EXIT_FATAL)
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except ValueError as e:
        print(f"RZ_FATAL: {what} unreadable: {e}", file=sys.stderr)
        raise SystemExit(EXIT_FATAL)


def composition_symbols(issues: list) -> Optional[tuple]:
    """Состав H-002 из проверенного исторического отчёта + его хеш."""
    p = ROOT / COMPOSITION_REPORT
    if not p.exists():
        issues.append(make_issue(COMPOSITION_REPORT,
                                 "RZ_COMPOSITION_SOURCE_MISSING",
                                 "отчёт H-002 не найден"))
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        raw_symbols = data["symbols"]
        if not isinstance(raw_symbols, list) or not raw_symbols:
            raise ValueError("состав symbols пуст или не список")
        symbols = tuple(raw_symbols)
    except (ValueError, KeyError, TypeError) as e:
        issues.append(make_issue(COMPOSITION_REPORT,
                                 "RZ_COMPOSITION_SOURCE_MISSING",
                                 f"состав не прочитан: {e}"))
        return None
    return symbols, sha256_file(p)


def dataset_entry(entry: dict, *, out_dir: Path,
                  tick, tick_source: str,
                  estimated: bool, tick_effective_from: Optional[datetime],
                  vol_kind: str, vol_unit, vol_ref: str,
                  shares: Optional[dict],
                  warmup_prefix: Optional[dict]) -> dict:
    path = entry["path"]
    manifest = entry["manifest"]
    rel = lambda p: rel_to(p, out_dir)  # noqa: E731
    blocking = [i for i in entry["issues"] if i["severity"] == "blocking"]
    status = "BLOCKED" if (blocking or tick is None) else "READY"
    return {
        "exchange": manifest["exchange"],
        "market_type": manifest["market_type"],
        "symbol": manifest["symbol"],
        "timeframe": manifest["timeframe"],
        "path": rel(path),
        "manifest_path": rel(path.with_name(path.name + MANIFEST_SUFFIX)),
        "file": {"sha256": manifest["file"]["sha256"],
                 "bytes": manifest["file"]["bytes"]},
        "range": {"start": manifest["range"]["start"],
                  "end": manifest["range"]["end"],
                  "bars": manifest["range"]["bars"]},
        "source": manifest["source"],
        "price_kind": manifest["price_kind"],
        "as_of_utc": manifest["as_of_utc"],
        "gaps": manifest["gaps"],
        "step": {
            "tick_size": str(tick) if tick is not None else None,
            "tick_source": tick_source,
            "tick_effective_from": iso(tick_effective_from)
            if tick_effective_from is not None else None,
            "estimated": estimated,
            "warmup_prefix": warmup_prefix,
        },
        "volume": {"kind": vol_kind, "unit": vol_unit,
                   "provenance_ref": vol_ref, "shares": shares},
        "status": status,
        "issues": entry["issues"],
    }


def build_outputs(cache_dir: Path, out_dir: Path,
                  universe_spec: Optional[dict],
                  instrument_spec: Optional[dict], *,
                  instrument_spec_dir: Optional[Path] = None,
                  universe_spec_dir: Optional[Path] = None) -> dict:
    set_issues: list = []
    cfg_probe = RangeZoneConfig(tick_size=D("1"))
    warmup_bars, warmup_composition = warmup_plan(cfg_probe)
    warmup_delta = warmup_bars * TF_15M

    entries = collect_datasets(cache_dir)
    if not entries:
        set_issues.append(make_issue(str(cache_dir.as_posix()),
                                     "RZ_CACHE_EMPTY",
                                     "*_15m.parquet не найдены"))
    # Новый вход --universe-spec схемы 2 (выбранный пул A29/B34) отделён
    # от исходной сверки H-002 (B14).
    uni_is_selected = isinstance(universe_spec, dict) and (
        universe_spec.get("schema_version") == SPEC_SCHEMA_VERSION
        or "pool_id" in universe_spec)
    # Согласованность состава: спецификация владельца или консенсус.
    expected_exchange = None
    expected_market = None
    if universe_spec and not uni_is_selected:
        expected_exchange = universe_spec.get("exchange")
        expected_market = universe_spec.get("market_type")
    else:
        expected_exchange = consensus(entries, 0)
        expected_market = consensus(entries, 1)
    ex_counts = Counter(e["identity"][0] for e in entries
                        if e["identity"] is not None)
    if len(ex_counts) > 1:
        set_issues.append(make_issue(
            str(cache_dir.as_posix()), "RZ_EXCHANGE_MIXED",
            ", ".join(f"{k}={v}" for k, v in sorted(ex_counts.items()))))
    # Явная сверка манифестов с ожидаемой биржей/контрактом.
    for e in entries:
        m = e["manifest"]
        if m is None:
            continue
        if expected_exchange and m["exchange"] != expected_exchange:
            e["issues"].append(make_issue(
                str(e["path"].as_posix()), "RZ_EXCHANGE_MISMATCH",
                f"manifest={m['exchange']} expected={expected_exchange}"))
        if expected_market and m["market_type"] != expected_market:
            e["issues"].append(make_issue(
                str(e["path"].as_posix()), "RZ_CONTRACT_MISMATCH",
                f"manifest={m['market_type']} expected={expected_market}"))

    # ------------------------------------------------- проверка файлов
    for e in entries:
        if e["manifest"] is None or e["identity"] is None:
            continue
        dup = any(i["code"] == "RZ_DUPLICATE_INSTRUMENT"
                  for i in e["issues"])
        if dup:
            continue                       # дубликат не в подтверждённой выборке
        e["issues"].extend(verify_dataset(
            e, expected_exchange=expected_exchange,
            expected_market=expected_market,
            requested_from=None, requested_to=None))

    # ------------------------------------------------------- окна
    window = None
    window_spec = None
    if universe_spec and not uni_is_selected:
        window_spec = universe_spec.get("window")
    if window_spec:
        window = {"start_utc": window_spec["start_utc"],
                  "end_utc": window_spec["end_utc"]}
    visual_entries = [e for e in entries
                      if e["manifest"] is not None
                      and e["manifest"]["symbol"] in VISUAL_SYMBOLS]
    # Индекс по символу: и манифест, и имя файла (без манифеста тоже
    # попадает в индекс — его статус разберётся отдельно).
    by_symbol: dict = {}
    for e in entries:
        m = e["manifest"]
        sym = m["symbol"] if m is not None else \
            (parse_unified_name(e["path"]) or {}).get("symbol")
        if sym:
            by_symbol.setdefault(sym, []).append(e)
    visual_ok = True
    for sym in VISUAL_SYMBOLS:
        members = by_symbol.get(sym, [])
        if len(members) != 1:
            visual_ok = False
            set_issues.append(make_issue(
                str(cache_dir.as_posix()), "RZ_AMBIGUOUS_SYMBOL",
                f"{sym}: файлов {len(members)} (нужен ровно один)"))
    if visual_ok and not window_spec and visual_entries:
        starts = [parse_iso(e["manifest"]["range"]["start"])
                  for e in visual_entries]
        ends = [parse_iso(e["manifest"]["range"]["end"])
                for e in visual_entries]
        w_start = max(starts) + warmup_delta
        w_end = min(ends) + TF_15M
        if w_start >= w_end:
            set_issues.append(make_issue(
                str(cache_dir.as_posix()), "RZ_WINDOW_EMPTY",
                f"start={iso(w_start)} end={iso(w_end)}"))
            visual_ok = False
        else:
            window = {"start_utc": iso(w_start), "end_utc": iso(w_end)}
    if window is None:
        window = {"start_utc": None, "end_utc": None}
    # Окно визуального набора дополнительно подтверждается непосредственно
    # по слотам (раздел 5.2 п.3): непокрытые бары = дефект окна.
    if window["start_utc"] is not None:
        w_start = parse_iso(window["start_utc"])
        w_end = parse_iso(window["end_utc"])
        for e in visual_entries:
            if any(i["severity"] == "blocking" for i in e["issues"]):
                continue
            e["issues"].extend(verify_dataset(
                e, expected_exchange=expected_exchange,
                expected_market=expected_market,
                requested_from=w_start, requested_to=w_end))
    warmup = {"start_utc": None, "end_utc": None, "bars": warmup_bars,
              "composition": warmup_composition}
    if window["start_utc"] is not None:
        ws = parse_iso(window["start_utc"])
        warmup = {"start_utc": iso(ws - warmup_delta),
                  "end_utc": window["start_utc"],
                  "bars": warmup_bars,
                  "composition": warmup_composition}

    # ------------------------------------------- тик/объём по инструментам
    inst_spec_map: dict = {}
    spec_set_issues: list = []
    if instrument_spec is not None:
        spec_dir = instrument_spec_dir or Path(".")
        inst_spec_map, spec_set_issues = load_instrument_spec(
            instrument_spec, spec_dir)
        blocking_spec = [i for i in spec_set_issues
                         if i["severity"] == "blocking"]
        set_issues.extend(blocking_spec)
        if blocking_spec:
            inst_spec_map = {}           # спецификация не прошла проверку
        if instrument_spec is not None and not inst_spec_map:
            set_issues.append(make_issue(
                "rz_t0.json", "RZ_SPEC_UNUSABLE",
                "переданная спецификация не прошла проверку; молчаливая "
                "оценка тика не подставляется"))
    else:
        set_issues.append(make_issue(
            "rz_t0.json", "RZ_INSTRUMENT_SPEC_ABSENT",
            "спецификация свойств инструментов не передана: тик оценивается "
            "на прогреве (estimated=true) и не переносится в T1",
            severity="warning"))

    warmup_start = None
    warmup_end = None
    if window["start_utc"] is not None:
        ws = parse_iso(window["start_utc"])
        warmup_start, warmup_end = ws - warmup_delta, ws

    profile_instruments: list = []
    for e in entries:
        m = e["manifest"]
        if m is None:
            # Без манифеста идентичность берётся из имени файла.
            parsed = parse_unified_name(e["path"]) or {}
            profile_instruments.append({
                "exchange": None,
                "market_type": parsed.get("market_type"),
                "symbol": parsed.get("symbol"),
                "timeframe": parsed.get("timeframe"),
                "path": rel_to(e["path"], out_dir),
                "manifest_path": None,
                "status": "BLOCKED",
                "tick_size": None, "tick_source": None,
                "tick_effective_from": None, "estimated": None,
                "volume_kind": None, "volume_unit": None,
                "provenance_ref": None, "config": None,
                "warmup_prefix": None, "volume_shares": None,
                "issues": e["issues"],
            })
            continue
        if any(i["code"] == "RZ_DUPLICATE_INSTRUMENT"
               for i in e["issues"]):
            # Дубликат: тик/объём не подтверждаются для этой копии.
            e["issues"].append(make_issue(
                str(e["path"].as_posix()), "RZ_NOT_CONFIRMED",
                "дубликат идентичности исключён из подтверждённой выборки"))
        blocking_now = any(i["severity"] == "blocking" for i in e["issues"])
        df = None
        if not blocking_now:
            try:
                df = read_frame(e["path"])
            except (OSError, ValueError) as err:
                e["issues"].append(make_issue(
                    str(e["path"].as_posix()), "RZ_READ_FAILED",
                    str(err)))
                blocking_now = True
            # B15: повторная сверка SHA-256 ПОСЛЕ чтения (защита от
            # подмены файла между проверкой и чтением).
            if df is not None and sha256_file(e["path"]) != m["file"]["sha256"]:
                e["issues"].append(make_issue(
                    str(e["path"].as_posix()), "RZ_SHA_MISMATCH_AFTER_READ",
                    "содержимое файла изменено между проверкой и чтением"))
                blocking_now = True
                df = None
        # Тик: подтверждённая спецификация схемы 2 или оценка на прогреве.
        tick = None
        tick_source = None
        estimated = True
        tick_effective_from = None
        prefix = None
        active_ivs = None
        spec_entry = inst_spec_map.get(e["identity"])
        if instrument_spec is not None and spec_entry is None:
            # Переданная спецификация не покрывает инструмент: молчаливая
            # оценка не подставляется (B13).
            e["issues"].append(make_issue(
                str(e["path"].as_posix()), "RZ_SPEC_INSTRUMENT_MISSING",
                "нет записи в --instrument-spec для " + "|".join(
                    map(str, e["identity"]))))
            blocking_now = True
        if spec_entry is not None:
            row = spec_entry["row"]
            if m["price_kind"] != row["price_kind"] or \
                    m["source"] != row["source"]:
                e["issues"].append(make_issue(
                    str(e["path"].as_posix()), "RZ_SPEC_MANIFEST_MISMATCH",
                    f"price_kind/source manifest={m['price_kind']}/"
                    f"{m['source']} != spec={row['price_kind']}/{row['source']}"))
            if not spec_entry["ok"]:
                e["issues"].append(make_issue(
                    str(e["path"].as_posix()), "RZ_TICK_SPEC_INVALID",
                    "запись --instrument-spec не прошла проверку"))
                tick = None
            elif df is not None:
                intervals = spec_entry["intervals"]
                w_end = parse_iso(window["end_utc"]) \
                    if window["end_utc"] else None
                ok_iv = check_tick_intervals(
                    df, intervals, warmup_start=warmup_start,
                    window_end=w_end, path=e["path"],
                    issues=e["issues"])
                if ok_iv:
                    t0 = parse_iso(window["start_utc"]) \
                        if window["start_utc"] is not None \
                        else (warmup_start or intervals[0][0])
                    tick = tick_at(intervals, t0)
                    if tick is not None:
                        tick_source = "confirmed_spec"
                        estimated = False
                        tick_effective_from = next(
                            iv[0] for iv in intervals
                            if iv[0] <= t0 < iv[1])
                        active_ivs = active_intervals(
                            intervals, warmup_start, w_end)
        # Подтверждённый тик указанного вида тоже сверяется с фактической
        # сеткой ряда: нарушение фиксируется на первом слоте. При переданной
        # спецификации молчаливая оценка тика не подставляется (B13).
        if tick is None and df is not None and warmup_start is not None \
                and instrument_spec is None:
            mask = ((df.index >= pd.Timestamp(warmup_start))
                    & (df.index < pd.Timestamp(warmup_end)))
            warm_df = df.loc[mask]
            if len(warm_df) == 0:
                e["issues"].append(make_issue(
                    str(e["path"].as_posix()), "RZ_TICK_UNKNOWN",
                    "строки прогрева отсутствуют"))
            else:
                if len(warm_df) < warmup_bars:
                    e["issues"].append(make_issue(
                        str(e["path"].as_posix()), "RZ_WARMUP_SHORT",
                        f"строк прогрева {len(warm_df)} < {warmup_bars}",
                        severity="warning"))
                tick, prefix = derive_tick(
                    df, warm_df, warmup_start, warmup_end, e["path"],
                    e["issues"])
                if tick is not None:
                    tick_source = "warmup_min_delta"
                    estimated = True
                    tick_effective_from = warmup_start
        if tick is None and spec_entry is None and df is not None:
            # Нет ни подтверждённой спецификации, ни пригодного прогрева.
            if not any(i["code"] == "RZ_TICK_UNKNOWN"
                       for i in e["issues"]):
                e["issues"].append(make_issue(
                    str(e["path"].as_posix()), "RZ_TICK_UNKNOWN",
                    "тиковая спецификация не подтверждена"))
        # Объём: доказательство схемы 2 либо происхождение манифеста (B16).
        spec_vol = spec_entry.get("volume") if spec_entry is not None else None
        vol_kind, vol_unit, vol_ref = volume_kind_of(m, spec_vol)
        inter = None
        if window["start_utc"] is not None and window["end_utc"] is not None:
            inter = (parse_iso(window["start_utc"]),
                     parse_iso(window["end_utc"]))
        shares = volume_shares(df, interval=inter) if df is not None else None
        # Покрытие прогрева 916 и окна — по фактическим слотам (B14).
        if df is not None and window["start_utc"] is not None \
                and window["end_utc"] is not None:
            ws_p = pd.Timestamp(parse_iso(window["start_utc"]))
            we_p = pd.Timestamp(parse_iso(window["end_utc"]))
            e["_window_rows"] = int(((df.index >= ws_p) & (df.index < we_p)).sum())
            if warmup_start is not None:
                wu_p = pd.Timestamp(warmup_start)
                e["_warmup_rows"] = int(((df.index >= wu_p)
                                         & (df.index < ws_p)).sum())
        if vol_kind != "trades" and shares is not None:
            e["issues"].append(make_issue(
                str(e["path"].as_posix()), "RZ_VOLUME_KIND_UNPROVEN",
                vol_ref, severity="warning"))
        # Разрешённый конфигурационный хеш без фиктивного тика.
        config_obj = None
        if tick is not None and not any(
                i["severity"] == "blocking" for i in e["issues"]):
            config_obj = to_canonical(RangeZoneConfig(
                tick_size=tick, volume_kind=vol_kind))
        blocking = any(i["severity"] == "blocking" for i in e["issues"])
        if tick is None:
            blocking = True
        profile_instruments.append({
            "exchange": m["exchange"],
            "market_type": m["market_type"],
            "symbol": m["symbol"],
            "timeframe": m["timeframe"],
            "path": rel_to(e["path"], out_dir),
            "manifest_path": rel_to(e["path"].with_name(
                e["path"].name + MANIFEST_SUFFIX), out_dir),
            "status": "BLOCKED" if blocking else "READY",
            "tick_size": str(tick) if tick is not None else None,
            "tick_source": tick_source,
            "tick_effective_from": iso(tick_effective_from)
            if tick_effective_from is not None else None,
            "estimated": estimated if tick is not None else None,
            "volume_kind": vol_kind,
            "volume_unit": vol_unit,
            "provenance_ref": vol_ref,
            "config": config_obj,
            "warmup_prefix": prefix,
            "volume_shares": shares,
            "tick_intervals": active_ivs,
            "issues": e["issues"],
        })

    # ------------------------------------------------- визуальный набор
    visual_datasets = []
    for sym in VISUAL_SYMBOLS:
        members = by_symbol.get(sym, [])
        if len(members) != 1:
            continue
        e = members[0]
        m = e["manifest"]
        if m is None:
            continue
        prof = next(p for p in profile_instruments
                    if p["symbol"] == sym
                    and p["path"] == rel_to(e["path"], out_dir))
        visual_datasets.append(dataset_entry(
            e, out_dir=out_dir,
            tick=D(prof["tick_size"]) if prof["tick_size"] else None,
            tick_source=prof["tick_source"] or "unknown",
            warmup_prefix=prof["warmup_prefix"],
            estimated=bool(prof["estimated"]),
            tick_effective_from=parse_iso(prof["tick_effective_from"])
            if prof["tick_effective_from"] else None,
            vol_kind=prof["volume_kind"], vol_unit=prof["volume_unit"],
            vol_ref=prof["provenance_ref"] or "",
            shares=prof["volume_shares"]))
    visual_blocking = [i for i in set_issues if i["severity"] == "blocking"]
    for d in visual_datasets:
        if d["status"] != "READY":
            visual_blocking = visual_blocking + [
                dict(i, path=d["path"]) for i in d["issues"]
                if i["severity"] == "blocking"]
    visual_status = ("READY"
                     if len(visual_datasets) == len(VISUAL_SYMBOLS)
                     and window["start_utc"] is not None
                     and not visual_blocking
                     else "BLOCKED")
    visual = {
        "schema_version": SCHEMA_VERSION,
        "status": visual_status,
        "symbols": list(VISUAL_SYMBOLS),
        "datasets": visual_datasets,
        "window": window,
        "warmup": warmup,
        "selection_rule": {
            "kinds": ["plain_dr", "stretch_or_break", "coinciding_zones",
                      "deviation_reclaim", "break_retest"],
            "per_symbol": 5,
            "total": 15,
            "rule": "first_suitable_non_repeating_after_warmup",
        },
        "issues": set_issues,
    }

    # ------------------------------------------------------- профиль T0
    profile = {
        "schema_version": SCHEMA_VERSION,
        "algorithm_version": ALGORITHM_VERSION,
        "defaults": {
            "range_zone_config": {
                name: to_canonical(val)
                for name, val in vars(cfg_probe).items()
                if name not in ("tick_size", "volume_kind")
            },
            "matrix_allowed": to_canonical(MATRIX_ALLOWED),
            "warmup_bars_15m": warmup_bars,
            "warmup_composition": warmup_composition,
        },
        "instruments": profile_instruments,
        "issues": ([i for i in set_issues
                    if i["code"] in ("RZ_INSTRUMENT_SPEC_ABSENT",
                                     "RZ_SPEC_UNUSABLE")]
                   + [dict(i) for i in spec_set_issues]),
    }
    profile["profile_hash"] = hashlib.sha256(
        json.dumps({k: v for k, v in profile.items()
                    if k != "issues"},
                   sort_keys=True, separators=(",", ":"),
                   ensure_ascii=False).encode("utf-8")).hexdigest()

    # --------------------------------------------------------- universe35
    uni_issues: list = list(set_issues)
    comp = composition_symbols(uni_issues)
    expected_symbols = list(comp[0]) if comp else None
    composition_ref = None
    if comp:
        composition_ref = {"path": COMPOSITION_REPORT, "sha256": comp[1]}
    universe_datasets = []
    missing_fields = []
    if expected_symbols is None:
        missing_fields.append("expected_symbols")
    # Окно набора задаётся только спецификацией владельца.
    uni_window = {"start_utc": None, "end_utc": None}
    if universe_spec and universe_spec.get("window"):
        uni_window = {"start_utc": universe_spec["window"]["start_utc"],
                      "end_utc": universe_spec["window"]["end_utc"]}
    else:
        missing_fields.extend(["window.start_utc", "window.end_utc"])
        uni_issues.append(make_issue(
            "universe35.json", "RZ_UNIVERSE_SPEC_MISSING",
            "период исследовательского набора не зафиксирован: передайте "
            "--universe-spec с exchange/market_type/symbols/window"))
    if not instrument_spec:
        uni_issues.append(make_issue(
            "universe35.json", "RZ_TICK_SPEC_UNCONFIRMED",
            "подтверждённой спецификации цен нет: шаги оценены на прогреве "
            "(estimated=true), для T1 недостаточно",
            severity="warning"))
    for sym in (expected_symbols or []):
        members = by_symbol.get(sym, [])
        if not members:
            parsed_name = sym.replace("/", "_") + f"_{expected_market or 'swap'}_{EXPECTED_TIMEFRAME}.parquet"
            universe_datasets.append({
                "exchange": expected_exchange,
                "market_type": expected_market,
                "symbol": sym,
                "timeframe": EXPECTED_TIMEFRAME,
                "path": None, "manifest_path": None,
                "file": None, "range": None, "source": None,
                "price_kind": None, "as_of_utc": None, "gaps": None,
                "step": None, "volume": None,
                "status": "BLOCKED",
                "issues": [make_issue(
                    str((cache_dir / parsed_name).as_posix()),
                    "RZ_FILE_MISSING", "файла набора нет в кэше")],
            })
            continue
        if len(members) != 1:
            universe_datasets.append({
                "exchange": expected_exchange,
                "market_type": expected_market,
                "symbol": sym,
                "timeframe": EXPECTED_TIMEFRAME,
                "path": None, "manifest_path": None,
                "file": None, "range": None, "source": None,
                "price_kind": None, "as_of_utc": None, "gaps": None,
                "step": None, "volume": None,
                "status": "BLOCKED",
                "issues": [make_issue(
                    str(cache_dir.as_posix()), "RZ_AMBIGUOUS_SYMBOL",
                    f"{sym}: файлов {len(members)}")],
            })
            continue
        e = members[0]
        m = e["manifest"]
        if m is None:
            universe_datasets.append({
                "exchange": None, "market_type": None, "symbol": sym,
                "timeframe": EXPECTED_TIMEFRAME,
                "path": rel_to(e["path"], out_dir),
                "manifest_path": None,
                "file": None, "range": None, "source": None,
                "price_kind": None, "as_of_utc": None, "gaps": None,
                "step": None, "volume": None,
                "status": "BLOCKED",
                "issues": list(e["issues"]),
            })
            continue
        prof = next((p for p in profile_instruments
                     if p["symbol"] == m["symbol"]
                     and p["exchange"] == m["exchange"]
                     and p["market_type"] == m["market_type"]), None)
        universe_datasets.append(dataset_entry(
            e, out_dir=out_dir,
            tick=D(prof["tick_size"]) if prof and prof["tick_size"] else None,
            tick_source=(prof or {}).get("tick_source") or "unknown",
            warmup_prefix=(prof or {}).get("warmup_prefix"),
            estimated=bool((prof or {}).get("estimated")),
            tick_effective_from=parse_iso(prof["tick_effective_from"])
            if prof and prof.get("tick_effective_from") else None,
            vol_kind=(prof or {}).get("volume_kind") or "unavailable",
            vol_unit=(prof or {}).get("volume_unit"),
            vol_ref=(prof or {}).get("provenance_ref") or "",
            shares=(prof or {}).get("volume_shares")))

    # H-004: статус доступности отдельно от состава набора.
    h004_codes = []
    h004_shares = {}
    for d in universe_datasets:
        sym = d["symbol"]
        if d.get("volume") and d["volume"].get("shares"):
            h004_shares[sym] = d["volume"]["shares"]
        # H-004 зависит от происхождения объёма, а не от статуса тика.
        if not d.get("volume") or d["volume"]["kind"] != "trades":
            h004_codes.append(f"{sym}:RZ_VOLUME_KIND_UNPROVEN")
    h004 = {
        "status": "READY" if (expected_symbols
                              and len(h004_shares) == len(expected_symbols)
                              and not h004_codes) else "BLOCKED",
        "reason_codes": sorted(set(h004_codes)),
        "shares": h004_shares,
        "note": "доли известных/неизвестных нулевых объёмов по инструментам; "
                "измерение не выполнялось",
    }

    universe_status = "READY"
    if missing_fields:
        universe_status = "BLOCKED"
    if expected_symbols is None:
        universe_status = "BLOCKED"
    for d in universe_datasets:
        if d["status"] != "READY":
            universe_status = "BLOCKED"
    if not instrument_spec:
        # Подтверждённой спецификации цен нет — допуск набора закрыт.
        universe_status = "BLOCKED"
    if universe_spec and expected_symbols is not None:
        spec_symbols = list(universe_spec.get("symbols") or [])
        if sorted(spec_symbols) != sorted(expected_symbols):
            universe_status = "BLOCKED"
            uni_issues.append(make_issue(
                "universe35.json", "RZ_UNIVERSE_COMPOSITION_MISMATCH",
                "состав --universe-spec не совпадает с отчётом H-002"))
            if "expected_symbols" not in missing_fields:
                missing_fields.append("expected_symbols")
    if universe_spec and expected_symbols is None:
        if "expected_symbols" not in missing_fields:
            missing_fields.append("expected_symbols")

    if uni_window["start_utc"] is not None:
        uni_warmup = {
            "start_utc": iso(parse_iso(uni_window["start_utc"])
                             - warmup_delta),
            "end_utc": uni_window["start_utc"],
            "bars": warmup_bars,
            "composition": warmup_composition,
        }
    else:
        uni_warmup = {"start_utc": None, "end_utc": None,
                      "bars": warmup_bars,
                      "composition": warmup_composition}
    universe = {
        "schema_version": SCHEMA_VERSION,
        "status": universe_status,
        "datasets": universe_datasets,
        "expected_symbols": expected_symbols,
        "exchange": expected_exchange,
        "market_type": expected_market,
        "window": uni_window,
        "warmup": uni_warmup,
        "profile_hash": profile["profile_hash"],
        "composition_source": composition_ref,
        "h004": h004,
        "missing_fields": missing_fields,
        "issues": uni_issues,
    }

    selected = _build_selected(
        universe_spec, uni_is_selected=uni_is_selected,
        entries=entries, by_symbol=by_symbol,
        profile_instruments=profile_instruments, out_dir=out_dir,
        warmup_delta=warmup_delta, set_issues=set_issues,
        expected_symbols=list(comp[0]) if comp else None,
        profile_hash=profile["profile_hash"])

    return {
        "visual.json": visual,
        "rz_t0.json": profile,
        "universe35.json": universe,
        "universe_selected.json": selected,
    }


def _build_selected(universe_spec, *, uni_is_selected: bool,
                    entries: list, by_symbol: dict,
                    profile_instruments: list, out_dir: Path,
                    warmup_delta: timedelta, set_issues: list,
                    expected_symbols: Optional[list],
                    profile_hash: str) -> dict:
    """Отдельный результат --universe-spec (раздел 2.6, B14).

    Без утверждённого решения (approval_ref) или без спецификации —
    BLOCKED, pool_id=null; автовыбора A29/B34 нет."""
    issues: list = []
    sel: dict = {
        "schema_version": SPEC_SCHEMA_VERSION,
        "status": "BLOCKED",
        "pool_id": None,
        "approval_ref": None,
        "exchange": None,
        "market_type": None,
        "timeframe": EXPECTED_TIMEFRAME,
        "price_kind": None,
        "symbols": [],
        "expected_symbols": [],
        "excluded": [],
        "window": {"start_utc": None, "end_utc": None},
        "warmup_bars": WARMUP_BARS_REQUIRED,
        "warmup": {"start_utc": None, "end_utc": None,
                   "bars": WARMUP_BARS_REQUIRED},
        "datasets": [],
        "approval_sha256": None,
        "spec_sha256": None,
        "profile_hash": profile_hash,
        "h004": {"status": "BLOCKED", "reason_codes": [], "shares": {}},
        "issues": issues,
    }
    if not uni_is_selected:
        issues.append(make_issue(
            "universe_selected.json", "RZ_UNIVERSE_SPEC_MISSING",
            "утверждённый --universe-spec схемы 2 не передан: выбор "
            "A29/B34 не делается автоматически"))
        return sel
    if not isinstance(universe_spec, dict) or \
            universe_spec.get("schema_version") != SPEC_SCHEMA_VERSION:
        issues.append(make_issue(
            "universe_selected.json", "RZ_UNIVERSE_SPEC_SCHEMA",
            "нужна схема 2"))
        return sel
    approval = universe_spec.get("approval_ref")
    pool_id = universe_spec.get("pool_id")
    if not isinstance(approval, str) or not approval.strip():
        issues.append(make_issue(
            "universe_selected.json", "RZ_APPROVAL_MISSING",
            "approval_ref=null: состав не утверждён владельцем"))
        return sel
    if pool_id not in POOLS:
        issues.append(make_issue(
            "universe_selected.json", "RZ_POOL_UNKNOWN",
            f"pool_id={pool_id!r}"))
        return sel
    pool = POOLS[pool_id]
    required = ("exchange", "market_type", "timeframe", "price_kind",
                "symbols", "window", "warmup_bars")
    missing = [k for k in required if universe_spec.get(k) is None]
    if missing:
        issues.append(make_issue(
            "universe_selected.json", "RZ_SPEC_FIELD_MISSING",
            ", ".join(missing)))
        return sel
    syms = universe_spec["symbols"]
    if (not isinstance(syms, list)
            or any(not isinstance(s, str) for s in syms)
            or syms != sorted(set(syms))
            or tuple(syms) != tuple(pool["symbols"])):
        issues.append(make_issue(
            "universe_selected.json", "RZ_POOL_COMPOSITION",
            "состав не совпадает с утверждённым пулом"))
        return sel
    if type(universe_spec["warmup_bars"]) is not int or \
            universe_spec["warmup_bars"] != WARMUP_BARS_REQUIRED:
        issues.append(make_issue(
            "universe_selected.json", "RZ_WARMUP_BARS",
            f"warmup_bars={universe_spec['warmup_bars']!r}, нужно 916"))
        return sel
    win = universe_spec.get("window") or {}
    try:
        w_start = _parse_utc_z(win.get("start_utc"))
        w_end = _parse_utc_z(win.get("end_utc"))
    except ValueError as err:
        issues.append(make_issue(
            "universe_selected.json", "RZ_WINDOW_FORMAT", str(err)))
        return sel
    if not (w_start < w_end) or \
            int((w_end - w_start).total_seconds()) % 900 != 0:
        issues.append(make_issue(
            "universe_selected.json", "RZ_WINDOW_GRID",
            "границы окна не на сетке 15m"))
        return sel
    if win.get("start_utc") != pool["window"]["start_utc"] or \
            win.get("end_utc") != pool["window"]["end_utc"]:
        issues.append(make_issue(
            "universe_selected.json", "RZ_POOL_WINDOW",
            "окно не совпадает с решением пула"))
        return sel
    sel.update(
        pool_id=pool_id, approval_ref=approval,
        exchange=universe_spec["exchange"],
        market_type=universe_spec["market_type"],
        timeframe=universe_spec["timeframe"],
        price_kind=universe_spec["price_kind"],
        symbols=list(syms), expected_symbols=list(syms),
        excluded=sorted(set(expected_symbols or ()) - set(syms)),
        window={"start_utc": win["start_utc"], "end_utc": win["end_utc"]},
        warmup={"start_utc": iso(w_start - warmup_delta),
                "end_utc": win["start_utc"],
                "bars": WARMUP_BARS_REQUIRED},
        approval_sha256=hashlib.sha256(json.dumps(
            universe_spec, sort_keys=True, separators=(",", ":"),
            ensure_ascii=False).encode("utf-8")).hexdigest(),
        spec_sha256=profile_hash,
    )
    n_win = int((w_end - w_start).total_seconds() // 900)
    datasets: list = []
    h004_codes: list = []
    h004_shares: dict = {}
    for sym in syms:
        members = by_symbol.get(sym, [])
        if len(members) != 1:
            datasets.append({
                "exchange": sel["exchange"],
                "market_type": sel["market_type"], "symbol": sym,
                "timeframe": EXPECTED_TIMEFRAME, "path": None,
                "manifest_path": None, "file": None, "range": None,
                "source": None, "price_kind": None, "as_of_utc": None,
                "gaps": None, "step": None, "volume": None,
                "status": "BLOCKED",
                "issues": [make_issue(
                    sym, "RZ_AMBIGUOUS_SYMBOL" if members
                    else "RZ_FILE_MISSING",
                    f"файлов {len(members)}: нужен ровно один")],
            })
            h004_codes.append(f"{sym}:RZ_FILE_MISSING")
            continue
        e = members[0]
        m = e["manifest"]
        if m is None:
            datasets.append({
                "exchange": None, "market_type": None, "symbol": sym,
                "timeframe": EXPECTED_TIMEFRAME,
                "path": rel_to(e["path"], out_dir), "manifest_path": None,
                "file": None, "range": None, "source": None,
                "price_kind": None, "as_of_utc": None, "gaps": None,
                "step": None, "volume": None, "status": "BLOCKED",
                "issues": list(e["issues"]),
            })
            h004_codes.append(f"{sym}:RZ_MANIFEST_MISSING")
            continue
        prof = next((p for p in profile_instruments
                     if p["symbol"] == m["symbol"]
                     and p["exchange"] == m["exchange"]
                     and p["market_type"] == m["market_type"]), None)
        issue_list = list(e["issues"])
        if not prof or prof.get("estimated") is not False or \
                prof.get("tick_source") != "confirmed_spec":
            issue_list.append(make_issue(
                str(e["path"].as_posix()), "RZ_TICK_ESTIMATED",
                "оценочный или неподтверждённый тик не допускается в "
                "исследовательский набор"))
        if int(e.get("_warmup_rows", 0)) < WARMUP_BARS_REQUIRED:
            issue_list.append(make_issue(
                str(e["path"].as_posix()), "RZ_WARMUP_SHORT",
                f"строк прогрева {int(e.get('_warmup_rows', 0))} "
                f"< {WARMUP_BARS_REQUIRED}"))
        if int(e.get("_window_rows", 0)) != n_win:
            issue_list.append(make_issue(
                str(e["path"].as_posix()), "RZ_COVERAGE_SHORT",
                f"строк окна {int(e.get('_window_rows', 0))} != {n_win}"))
        tmp_entry = dict(e, issues=issue_list)
        ds = dataset_entry(
            tmp_entry, out_dir=out_dir,
            tick=D(prof["tick_size"]) if prof and prof["tick_size"] else None,
            tick_source=(prof or {}).get("tick_source") or "unknown",
            warmup_prefix=(prof or {}).get("warmup_prefix"),
            estimated=bool((prof or {}).get("estimated")),
            tick_effective_from=parse_iso(prof["tick_effective_from"])
            if prof and prof.get("tick_effective_from") else None,
            vol_kind=(prof or {}).get("volume_kind") or "unavailable",
            vol_unit=(prof or {}).get("volume_unit"),
            vol_ref=(prof or {}).get("provenance_ref") or "",
            shares=(prof or {}).get("volume_shares"))
        datasets.append(ds)
        if ds.get("volume") and ds["volume"].get("shares"):
            h004_shares[sym] = ds["volume"]["shares"]
        if not ds.get("volume") or ds["volume"]["kind"] != "trades":
            h004_codes.append(f"{sym}:RZ_VOLUME_KIND_UNPROVEN")
    set_blocking = [i for i in set_issues if i["severity"] == "blocking"]
    all_ready = (len(datasets) == len(syms)
                 and all(d["status"] == "READY" for d in datasets))
    h004_ready = bool(all_ready and not h004_codes)
    sel["datasets"] = datasets
    sel["h004"] = {"status": "READY" if h004_ready else "BLOCKED",
                   "reason_codes": sorted(set(h004_codes)),
                   "shares": h004_shares}
    sel["status"] = "READY" if (not set_blocking and all_ready
                                and h004_ready) else "BLOCKED"
    if set_blocking:
        issues.extend(dict(i) for i in set_blocking)
    return sel


# ------------------------------------------------------------------ CLI


def main(argv: Optional[list] = None) -> int:
    ap = argparse.ArgumentParser(
        prog="python -m scripts.rz_inputs",
        description="Сборка входных JSON T0B из локального кэша OHLCV "
                    "(только чтение).")
    ap.add_argument("--cache-dir", required=True,
                    help="каталог с *_15m.parquet и манифестами")
    ap.add_argument("--out-dir", required=True,
                    help="каталог выходных JSON (новый при конфликте)")
    ap.add_argument("--universe-spec", default=None,
                    help="локальное описание состава владельца (JSON); "
                         "создавать из предположений запрещено")
    ap.add_argument("--instrument-spec", default=None,
                    help="локальные свойства инструментов (JSON)")
    ap.add_argument("--require-ready",
                    choices=("universe35", "visual", "selected"),
                    default=None,
                    help="ненулевой выход, если набор не READY")
    args = ap.parse_args(argv)

    cache_dir = Path(args.cache_dir)
    if not cache_dir.is_dir():
        print(f"RZ_FATAL: cache dir not found: {cache_dir}",
              file=sys.stderr)
        return EXIT_FATAL
    out_dir = Path(args.out_dir)
    universe_spec = load_json_arg(args.universe_spec, "universe-spec")
    instrument_spec = load_json_arg(args.instrument_spec, "instrument-spec")
    inst_dir = Path(args.instrument_spec).parent \
        if args.instrument_spec else None
    uni_dir = Path(args.universe_spec).parent if args.universe_spec else None

    outputs = build_outputs(cache_dir, out_dir, universe_spec,
                            instrument_spec,
                            instrument_spec_dir=inst_dir,
                            universe_spec_dir=uni_dir)
    # Конфликт с уже сохранённым другим набором -> новый каталог вывода.
    payloads = {}
    for name, obj in outputs.items():
        payload = (json.dumps(obj, sort_keys=True, indent=2,
                              ensure_ascii=False) + "\n").encode("utf-8")
        payloads[name] = payload
        target = out_dir / name
        if target.exists() and target.read_bytes() != payload:
            print(f"RZ_OUTPUT_CONFLICT: {target} уже содержит другой набор; "
                  f"укажите новый каталог вывода", file=sys.stderr)
            return EXIT_CONFLICT
    for name, obj in outputs.items():
        atomic_write_json(out_dir / name, obj)
        print(f"wrote {Path(args.out_dir).joinpath(name).as_posix()}")

    if args.require_ready == "universe35":
        if outputs["universe35.json"]["status"] != "READY":
            print("RZ_NOT_READY: universe35 не допущен (см. issues)",
                  file=sys.stderr)
            return EXIT_NOT_READY
    if args.require_ready == "visual":
        if outputs["visual.json"]["status"] != "READY":
            print("RZ_NOT_READY: visual не допущен (см. issues)",
                  file=sys.stderr)
            return EXIT_NOT_READY
    if args.require_ready == "selected":
        sel = outputs["universe_selected.json"]
        if sel["status"] != "READY" or \
                (sel.get("h004") or {}).get("status") != "READY":
            print("RZ_NOT_READY: universe_selected не допущен "
                  f"(status={sel['status']}, "
                  f"h004={(sel.get('h004') or {}).get('status')})",
                  file=sys.stderr)
            return EXIT_NOT_READY
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
