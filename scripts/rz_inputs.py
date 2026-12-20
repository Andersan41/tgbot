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
BINANCE_KLINE_DOC = (
    "https://developers.binance.com/en/docs/catalog/"
    "core-trading-spot-trading/api/rest-api/market"
)
CODE_PATH_REF = "backtest/cache_ohlcv.py:update_history->data/exchange_client"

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
                   requested_to: Optional[datetime]) -> list:
    path = entry["path"]
    issues: list = []
    try:
        verify_unified_file(
            path,
            expected_exchange=expected_exchange,
            expected_market=expected_market,
            expected_symbol=None,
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


def volume_kind_of(manifest: dict) -> tuple:
    source = manifest.get("source")
    exchange = manifest.get("exchange")
    if source in TRADING_SOURCES and exchange in TRADING_EXCHANGES:
        kind = "trades"
        unit = TRADING_EXCHANGES[exchange]
        ref = (f"{CODE_PATH_REF}; {exchange} kline; {BINANCE_KLINE_DOC}")
        return kind, unit, ref
    return "unavailable", None, (
        f"source={source!r} exchange={exchange!r}: семантика ряда "
        f"не доказана (раздел 5.2, «Неопределённое происхождение»)")


def volume_shares(df: pd.DataFrame) -> dict:
    vol = df["volume"]
    total = int(len(vol))
    unknown = int(vol.isna().sum())
    known_nonzero = int((vol.fillna(-1) > 0).sum())
    zero = total - unknown - known_nonzero
    return {"known": share(known_nonzero, total),
            "unknown": share(unknown, total),
            "zero": share(zero, total),
            "rows": total}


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
                  instrument_spec: Optional[dict]) -> dict:
    set_issues: list = []
    cfg_probe = RangeZoneConfig(tick_size=D("1"))
    warmup_bars, warmup_composition = warmup_plan(cfg_probe)
    warmup_delta = warmup_bars * TF_15M

    entries = collect_datasets(cache_dir)
    if not entries:
        set_issues.append(make_issue(str(cache_dir.as_posix()),
                                     "RZ_CACHE_EMPTY",
                                     "*_15m.parquet не найдены"))
    # Согласованность состава: спецификация владельца или консенсус.
    expected_exchange = None
    expected_market = None
    if universe_spec:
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
    window_spec = (universe_spec or {}).get("window")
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
    if instrument_spec:
        rows = instrument_spec if isinstance(instrument_spec, list) \
            else instrument_spec.get("instruments", [])
        for row in rows:
            key = (row.get("exchange"), row.get("market_type"),
                   row.get("symbol"), row.get("timeframe"))
            inst_spec_map[key] = row
    if not inst_spec_map:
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
        # Тик: подтверждённая спецификация или оценка на прогреве.
        tick = None
        tick_source = None
        estimated = True
        tick_effective_from = None
        prefix = None
        spec_row = inst_spec_map.get(e["identity"])
        if spec_row is not None:
            try:
                tick = D(str(spec_row["tick_size"]))
                if not tick.is_finite() or tick <= 0:
                    raise ValueError("RZ_BAD_TICK")
            except (KeyError, ValueError) as err:
                e["issues"].append(make_issue(
                    str(e["path"].as_posix()), "RZ_TICK_SPEC_INVALID",
                    str(err)))
                tick = None
            if tick is not None:
                tick_source = "confirmed_spec"
                estimated = False
                try:
                    tick_effective_from = parse_iso(
                        spec_row["tick_effective_from"])
                except (KeyError, ValueError) as err:
                    e["issues"].append(make_issue(
                        str(e["path"].as_posix()), "RZ_TICK_SPEC_INVALID",
                        f"tick_effective_from: {err}"))
                    tick = None
        # Подтверждённый тик всё равно сверяется с фактической сеткой ряда:
        # нарушение фиксируется на первом слоте, прошлое не меняется.
        if spec_row is not None and tick is not None and df is not None:
            viol = find_grid_violation(df, tick)
            if viol is not None:
                idx_v, ts_v, p_v = viol
                e["issues"].append(make_issue(
                    str(e["path"].as_posix()), "RZ_TICK_GRID_LATE",
                    f"первое нарушение кратности на idx={idx_v} "
                    f"ts={iso(ts_v.to_pydatetime())} price={p_v} "
                    f"tick={tick}"))
        if tick is None and df is not None and warmup_start is not None:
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
        if tick is None and spec_row is None and df is not None:
            # Нет ни подтверждённой спецификации, ни пригодного прогрева.
            if not any(i["code"] == "RZ_TICK_UNKNOWN"
                       for i in e["issues"]):
                e["issues"].append(make_issue(
                    str(e["path"].as_posix()), "RZ_TICK_UNKNOWN",
                    "тиковая спецификация не подтверждена"))
        # Объём.
        vol_kind, vol_unit, vol_ref = volume_kind_of(m)
        shares = volume_shares(df) if df is not None else None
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
        "issues": [i for i in set_issues
                   if i["code"] == "RZ_INSTRUMENT_SPEC_ABSENT"],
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

    return {
        "visual.json": visual,
        "rz_t0.json": profile,
        "universe35.json": universe,
    }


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
    ap.add_argument("--require-ready", choices=("universe35", "visual"),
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

    outputs = build_outputs(cache_dir, out_dir, universe_spec,
                            instrument_spec)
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
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
