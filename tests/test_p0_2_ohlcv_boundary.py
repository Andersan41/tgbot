"""P0.2 acceptance tests — T1..T7 (план §2.4) + manifest/строгая проверка (§2.2).

Все тесты работают на временных каталогах и поддельной бирже (монки-patch
``_fetch_backward`` / ``_fetch_range``), без .env, рабочих БД/логов и сети.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock

import pandas as pd
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import backtest.cache_ohlcv as ohlcv_cache
import scripts.repair_ohlcv_cache as repair
from backtest.cache_ohlcv import (
    FLOAT_ABS_TOL,
    OVERLAP_BARS,
    OhlcvValidationError,
    _index_ms,
    _write_marker,
    fetch_full_history,
    load_unified,
    manifest_path,
    normalize_ohlcv,
    parse_unified_name,
    save_cached,
    save_unified,
    unified_cache_path,
    verify_unified_file,
)
from backtest.resampler import resample_ohlcv

TF_MS = 15 * 60_000
SYMBOL = "TEST/USDT"
MARKET = "swap"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _frame(idx: pd.DatetimeIndex, *, close=100.0, volume=1000.0) -> pd.DataFrame:
    """Валидные бары: геометрия (low<=open,close<=high), volume>=0, сетка ок."""
    return pd.DataFrame(
        {"open": 100.0, "high": 115.0, "low": 95.0, "close": close, "volume": volume},
        index=idx,
    )


def _seed(
    tmp_path: Path,
    monkeypatch,
    df: pd.DataFrame,
    *,
    symbol: str = SYMBOL,
    market: str = MARKET,
    tf: str = "15m",
    marker: bool = True,
) -> Path:
    monkeypatch.setattr(ohlcv_cache, "OHLCV_CACHE_DIR", tmp_path)
    save_unified(df, symbol, market, tf)
    path = unified_cache_path(symbol, market, tf)
    if marker:
        _write_marker(path)
    return path


def _no_network(monkeypatch) -> None:
    monkeypatch.setattr(ohlcv_cache.exchange_client, "connect", AsyncMock())
    monkeypatch.setattr(ohlcv_cache.exchange_client, "_markets_loaded", True)


def _fake_backward(records: list, make_df):
    """Поддельный _fetch_backward: записывает параметры, отдаёт make_df()."""

    async def fake(symbol, timeframe, end_ms, start_ms, page_size=ohlcv_cache.HISTORY_PAGE_SIZE):
        records.append(
            {"symbol": symbol, "timeframe": timeframe,
             "end_ms": end_ms, "start_ms": start_ms, "page_size": page_size}
        )
        return make_df(), 1

    return fake


class _FixedDatetime(datetime):
    """datetime с фиксированным now (для границы записи)."""

    _now: datetime = datetime(2025, 1, 1, 12, 0, 0, tzinfo=timezone.utc)

    @classmethod
    def now(cls, tz=None):
        return cls._now if tz else cls._now.replace(tzinfo=None)


@pytest.fixture(autouse=True)
def _reset_fixed_now():
    """Сбрасывать _now перед каждым тестом: T4 мутирует класс-атрибут."""
    _FixedDatetime._now = datetime(2025, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    yield


# ---------------------------------------------------------------------------
# T1 — промежуточный close=100→110 заменяется (обновление хвоста)
# ---------------------------------------------------------------------------

class TestT1IntermediateBarRefined:
    @pytest.mark.asyncio
    async def test_intermediate_close_replaced(self, tmp_path, monkeypatch):
        n = 24
        idx = pd.date_range("2025-01-01", periods=n, freq="15min", tz="UTC")
        _seed(tmp_path, monkeypatch, _frame(idx, close=100.0))
        _no_network(monkeypatch)

        # свежая выгрузка: перекрытие K баров + одна новая свеча;
        # промежуточный бар idx[-3] уточняется: close 100 → 110
        fresh_idx = idx[-OVERLAP_BARS:].append(
            pd.DatetimeIndex([idx[-1] + timedelta(minutes=15)])
        )
        fresh = _frame(fresh_idx, close=100.0)
        fresh.loc[idx[-3], "close"] = 110.0

        records: list = []
        monkeypatch.setattr(
            ohlcv_cache, "_fetch_backward",
            _fake_backward(records, lambda: fresh),
        )

        added = await ohlcv_cache.update_history(SYMBOL, "15m", MARKET)

        df = load_unified(SYMBOL, MARKET, "15m")
        assert df.loc[idx[-3], "close"] == 110.0          # T1: заменён, не keep-first
        assert len(df) == n + 1                            # +1 новая свеча
        assert df.index.is_unique
        # 1 уточнённый + 1 новая = 2 (стальные5 баров перекрытия идентичны)
        assert added == 2
        assert len(records) == 1


# ---------------------------------------------------------------------------
# T2 — открытый бар не сохраняется, только что закрытый — да; UTC
# ---------------------------------------------------------------------------

class TestT2ClosedBarBoundary:
    def test_open_bar_excluded_closed_included_utc(self, tmp_path, monkeypatch):
        monkeypatch.setattr(ohlcv_cache, "OHLCV_CACHE_DIR", tmp_path)
        monkeypatch.setattr(ohlcv_cache, "datetime", _FixedDatetime)  # now = 12:00
        idx = pd.DatetimeIndex(
            ["2025-01-01 11:30", "2025-01-01 11:45", "2025-01-01 12:00"],
            tz="UTC",
        )
        save_unified(_frame(idx), SYMBOL, MARKET, "15m")

        df = load_unified(SYMBOL, MARKET, "15m")
        # 11:45 только что закрылся (11:45+15m == as_of=12:00) → пишется;
        # 12:00 открыт (12:00+15m > as_of) → не пишется.
        assert list(df.index) == [idx[0], idx[1]]
        assert df.index.tz is not None and str(df.index.tz) == "UTC"

    def test_normalize_boundary_explicit_as_of(self):
        idx = pd.DatetimeIndex(
            ["2025-01-01 11:45", "2025-01-01 12:00", "2025-01-01 12:15"], tz="UTC"
        )
        out = normalize_ohlcv(
            _frame(idx), "15m", as_of_utc=datetime(2025, 1, 1, 12, 0, tzinfo=timezone.utc)
        )
        assert list(out.index) == [idx[0]]

    @pytest.mark.parametrize(
        "mutate,match",
        [
            (lambda d: d.assign(volume=-1.0), "negative volume"),
            (lambda d: d.assign(high=90.0), "geometry"),
            (lambda d: d.assign(close=float("nan")), "non-finite"),
        ],
    )
    def test_invalid_data_rejected_on_write(self, mutate, match):
        idx = pd.date_range("2025-01-01", periods=3, freq="15min", tz="UTC")
        with pytest.raises(OhlcvValidationError, match=match):
            normalize_ohlcv(mutate(_frame(idx)), "15m",
                            as_of_utc=datetime(2025, 1, 2, tzinfo=timezone.utc))

    def test_off_grid_rejected(self):
        idx = pd.DatetimeIndex(["2025-01-01 00:00", "2025-01-01 00:07"], tz="UTC")
        with pytest.raises(OhlcvValidationError, match="grid"):
            normalize_ohlcv(_frame(idx), "15m",
                            as_of_utc=datetime(2025, 1, 2, tzinfo=timezone.utc))


# ---------------------------------------------------------------------------
# T3 — перекрытие K баров, новое побеждает во всех слоях
# ---------------------------------------------------------------------------

class TestT3OverlapNewWins:
    @pytest.mark.asyncio
    async def test_overlap_window_and_new_wins(self, tmp_path, monkeypatch):
        n = 24
        idx = pd.date_range("2025-01-01", periods=n, freq="15min", tz="UTC")
        _seed(tmp_path, monkeypatch, _frame(idx, close=100.0))
        _no_network(monkeypatch)

        # перекрытие ровно K баров: idx[18..23] + одна новая
        fresh_idx = idx[-OVERLAP_BARS:].append(
            pd.DatetimeIndex([idx[-1] + timedelta(minutes=15)])
        )
        fresh = _frame(fresh_idx, close=110.0)

        records: list = []
        monkeypatch.setattr(
            ohlcv_cache, "_fetch_backward",
            _fake_backward(records, lambda: fresh),
        )
        await ohlcv_cache.update_history(SYMBOL, "15m", MARKET)

        rec = records[0]
        # старт перекрытия: max_old - (K-1)*tf (§2.2 п.2)
        max_old_ms = int(idx[-1].value // 10**6)
        assert rec["start_ms"] == max_old_ms - (OVERLAP_BARS - 1) * TF_MS
        assert rec["end_ms"] > max_old_ms                # хвост докачивается
        # фильтра new > max_old_ts больше нет — вернулся весь диапазон
        assert rec["start_ms"] < max_old_ms

        df = load_unified(SYMBOL, MARKET, "15m")
        # новое побеждает во всём окне перекрытия…
        overlap = df.loc[idx[-OVERLAP_BARS]:idx[-1]]
        assert (overlap["close"] == 110.0).all()
        # …а старые бары вне перекрытия не тронуты
        assert (df.loc[idx[0]:idx[-OVERLAP_BARS - 1], "close"] == 100.0).all()
        assert len(df) == n + 1

    def test_new_wins_in_normalize_layers(self):
        idx = pd.DatetimeIndex(["2025-01-01 00:00", "2025-01-01 00:15"], tz="UTC")
        old, new = _frame(idx, close=100.0), _frame(idx, close=110.0)

        # слой 1: merge обновления (старое → новое, keep="last")
        merged = normalize_ohlcv(pd.concat([old, new]), "15m",
                                 as_of_utc=datetime(2025, 1, 2, tzinfo=timezone.utc))
        assert (merged["close"] == 110.0).all()

        # слой 2: противоречивые дубликаты внутри одной выгрузки —
        # побеждает строка, полученная ПОЗЖЕ (порядок = время получения)
        first_then_second = pd.concat([old.iloc[[0]].assign(close=100.0),
                                       old.iloc[[0]].assign(close=110.0)])
        out = normalize_ohlcv(first_then_second, "15m",
                              as_of_utc=datetime(2025, 1, 2, tzinfo=timezone.utc))
        assert len(out) == 1 and out.iloc[0]["close"] == 110.0

        second_then_first = first_then_second.iloc[::-1]
        out2 = normalize_ohlcv(second_then_first, "15m",
                               as_of_utc=datetime(2025, 1, 2, tzinfo=timezone.utc))
        assert out2.iloc[0]["close"] == 100.0            # последняя запись побеждает

        # идентичные дубликаты схлопываются без потери строки
        dup_identical = pd.concat([old, old.iloc[[0]]])
        out3 = normalize_ohlcv(dup_identical, "15m",
                               as_of_utc=datetime(2025, 1, 2, tzinfo=timezone.utc))
        assert len(out3) == 2


# ---------------------------------------------------------------------------
# T4 — update не выходит без проверки хвоста (ранний return убран)
# ---------------------------------------------------------------------------

class TestT4TailAlwaysChecked:
    @pytest.mark.asyncio
    async def test_tail_fetched_and_refined_even_when_current(
        self, tmp_path, monkeypatch
    ):
        fixed_now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
        _FixedDatetime._now = fixed_now
        monkeypatch.setattr(ohlcv_cache, "datetime", _FixedDatetime)
        monkeypatch.setattr(ohlcv_cache, "OHLCV_CACHE_DIR", tmp_path)
        monkeypatch.setattr(ohlcv_cache.exchange_client, "connect", AsyncMock())
        monkeypatch.setattr(ohlcv_cache.exchange_client, "_markets_loaded", True)

        # кэш «актуален»: последний бар = только что закрытый (now - 15m) —
        # старый ранний return (max_old >= now - tf) сработал бы без fetch
        idx = pd.date_range(fixed_now - timedelta(minutes=15 * 10),
                            periods=10, freq="15min", tz="UTC")
        save_unified(_frame(idx, close=100.0), SYMBOL, MARKET, "15m")
        _write_marker(unified_cache_path(SYMBOL, MARKET, "15m"))
        max_old = idx[-1]
        assert int(max_old.value // 10**6) >= int(fixed_now.timestamp() * 1000) - TF_MS

        # хвост возвращается с уточнением последнего бара: close 100 → 110
        tail_idx = pd.date_range(max_old - timedelta(minutes=15 * (OVERLAP_BARS - 1)),
                                 periods=OVERLAP_BARS, freq="15min", tz="UTC")
        fresh = _frame(tail_idx, close=100.0)
        fresh.loc[max_old, "close"] = 110.0

        records: list = []
        monkeypatch.setattr(
            ohlcv_cache, "_fetch_backward",
            _fake_backward(records, lambda: fresh),
        )

        added = await ohlcv_cache.update_history(SYMBOL, "15m", MARKET)

        # T4: хвост ПРОВЕРЕН (fetch был), а не «кэш актуален → выходим»
        assert len(records) == 1
        assert records[0]["end_ms"] == int(fixed_now.timestamp() * 1000)
        assert records[0]["start_ms"] == int(max_old.value // 10**6) - (
            OVERLAP_BARS - 1
        ) * TF_MS
        assert added == 1                                # уточнён последний бар
        df = load_unified(SYMBOL, MARKET, "15m")
        assert df.loc[max_old, "close"] == 110.0


# ---------------------------------------------------------------------------
# T5 — сбой записи: старый файл цел, ложного .done нет, tmp/lock не остаётся
# ---------------------------------------------------------------------------

class TestT5WriteFailureSafety:
    @pytest.mark.asyncio
    async def test_failure_keeps_original_and_no_false_done(
        self, tmp_path, monkeypatch
    ):
        _no_network(monkeypatch)
        idx = pd.date_range("2025-01-01", periods=8, freq="15min", tz="UTC")
        path = _seed(tmp_path, monkeypatch, _frame(idx, close=100.0))
        original_bytes = path.read_bytes()
        original_manifest = manifest_path(path).read_bytes()
        orig_to_parquet = pd.DataFrame.to_parquet

        def _raiser(*_a, **_k):
            raise OSError("disk full")

        # (a) сбой записи не уничтожает пригодный исходный файл
        monkeypatch.setattr(pd.DataFrame, "to_parquet", _raiser)
        with pytest.raises(OSError, match="disk full"):
            save_unified(_frame(idx + timedelta(days=1), close=110.0),
                         SYMBOL, MARKET, "15m")
        assert path.read_bytes() == original_bytes
        # manifest не перезаписан (write упал до него)
        assert manifest_path(path).read_bytes() == original_manifest
        assert list(tmp_path.glob("*.tmp")) == []
        assert list(tmp_path.glob("*.lock")) == []
        # файл по-прежнему читается
        assert load_unified(SYMBOL, MARKET, "15m") is not None

        # (b) сбой полной загрузки: ни файла, ни ложного .done
        monkeypatch.setattr(ohlcv_cache, "datetime",
                            type("D", (datetime,), {"now": classmethod(
                                lambda cls, tz=None: datetime(
                                    2025, 1, 2, tzinfo=timezone.utc if tz else None)
                            )}))
        # бары должны быть закрыты к подделанному now (2025-01-02)
        new_idx = pd.date_range("2025-01-01 06:00", periods=4, freq="15min", tz="UTC")
        monkeypatch.setattr(
            ohlcv_cache, "_fetch_backward",
            _fake_backward([], lambda: _frame(new_idx)),
        )
        fail_path = unified_cache_path("FAIL/USDT", MARKET, "15m")
        with pytest.raises(OSError, match="disk full"):
            await fetch_full_history("FAIL/USDT", years=1, market_type=MARKET)
        assert not fail_path.exists()
        assert not ohlcv_cache._marker_exists(fail_path)
        assert list(tmp_path.glob("*.tmp")) == []
        assert list(tmp_path.glob("*.lock")) == []

        # восстановление: файл снова пишется штатно
        monkeypatch.setattr(pd.DataFrame, "to_parquet", orig_to_parquet)
        monkeypatch.setattr(ohlcv_cache, "datetime", datetime)
        save_unified(_frame(idx, close=100.0), SYMBOL, MARKET, "15m")
        assert path.exists()


# ---------------------------------------------------------------------------
# T6 — ремонт: dry-run/apply/verify, идемпотентность, read-only verify
# ---------------------------------------------------------------------------

RANGE_FROM = "2025-01-01 00:00"
RANGE_TO = "2025-01-01 04:00"
RANGE_FROM_MS = int(pd.Timestamp(RANGE_FROM, tz="UTC").value // 10**6)
RANGE_TO_MS = int(pd.Timestamp(RANGE_TO, tz="UTC").value // 10**6)


def _repair_args(*extra: str) -> argparse.Namespace:
    return repair.build_parser().parse_args(
        ["--symbols", SYMBOL, "--from", RANGE_FROM, "--to", RANGE_TO,
         "--output-dir", str(_REPAIR_DIR), *extra]
    )


_REPAIR_DIR: Path = Path()


def _fresh_16() -> pd.DataFrame:
    """Полный диапазон 00:00..03:45 (16 баров, все закрыты к 04:00)."""
    return _frame(pd.date_range("2025-01-01", periods=16, freq="15min", tz="UTC"),
                  close=100.0)


def _write_raw_unvalidated(path: Path, df: pd.DataFrame) -> None:
    """Записать parquet мимо нормализации — как выглядит битый/легаси файл."""
    frame = df.rename_axis("timestamp").reset_index()
    frame.to_parquet(path, index=False, compression="zstd")


class TestT6RepairScript:
    @pytest.fixture(autouse=True)
    def _setup(self, tmp_path, monkeypatch):
        global _REPAIR_DIR
        _REPAIR_DIR = tmp_path
        monkeypatch.setattr(ohlcv_cache, "OHLCV_CACHE_DIR", tmp_path)
        monkeypatch.setattr(ohlcv_cache.exchange_client, "connect", AsyncMock())
        monkeypatch.setattr(ohlcv_cache.exchange_client, "_markets_loaded", True)

        # дефектный кэш: пробитый бар (gap), close-расхождение, volume-расхождение
        fresh = _fresh_16()
        old = fresh.drop(index=fresh.index[4])          # gap: нет 01:00
        old.loc[fresh.index[8], "close"] = 999.0         # price mismatch
        old.loc[fresh.index[12], "volume"] = 5.0         # volume mismatch
        path = unified_cache_path(SYMBOL, MARKET, "15m", cache_dir=tmp_path)
        _write_raw_unvalidated(path, old)

        async def fake_fetch(symbol, timeframe, start_ms, end_ms, page_size):
            assert (start_ms, end_ms) == (RANGE_FROM_MS, RANGE_TO_MS)
            return fresh, 1

        monkeypatch.setattr(repair, "_fetch_range", fake_fetch)
        return fresh

    async def test_dry_run_reports_all_defects(self, capsys):
        rc = await repair.run(_repair_args())
        out = capsys.readouterr().out
        assert rc == 1                                  # дефекты найдены
        assert "added (missing in cache): 1" in out      # gap
        assert "price mismatches: 1" in out
        assert "999.0 -> 100.0" in out
        assert "volume mismatches: 1" in out            # volume не скрыт
        assert "5.0 -> 1000.0" in out
        assert "float tolerance: abs=1e-06 rel=1e-06" in out
        assert "defects: YES" in out

    async def test_apply_fixes_and_is_idempotent(self, capsys):
        # apply: диапазон починен, exit 0 (найденные расхождения исправлены)
        rc = await repair.run(_repair_args("--apply"))
        out = capsys.readouterr().out
        assert rc == 0
        assert "applied: rewritten atomically" in out
        assert "post-verify: OK" in out

        df = load_unified(SYMBOL, MARKET, "15m")
        assert len(df) == 16
        assert (df["close"] == 100.0).all()
        assert (df["volume"] == 1000.0).all()
        assert df.index.is_unique and df.index.is_monotonic_increasing

        # manifest ремонта: источник, gaps, запрошенный диапазон
        m = json.loads(manifest_path(
            unified_cache_path(SYMBOL, MARKET, "15m", cache_dir=_REPAIR_DIR)
        ).read_text(encoding="utf-8"))
        assert m["source"] == "repair"
        assert m["gaps"] == []
        assert m["range"]["bars"] == 16
        assert "requested_range" in m and m["requested_range"]["from"].startswith("2025-01-01")

        # идемпотентность: повторный apply — 0 изменений, exit 0
        rc2 = await repair.run(_repair_args("--apply"))
        out2 = capsys.readouterr().out
        assert rc2 == 0
        assert "added (missing in cache): 0" in out2
        assert "price mismatches: 0" in out2
        assert "volume mismatches: 0" in out2
        assert "pre-apply discrepancies: 0" in out2

    async def test_verify_clean_then_detects_duplicate_read_only(self, capsys):
        # чистый файл после apply → verify OK
        assert await repair.run(_repair_args("--apply")) == 0
        capsys.readouterr()
        rc = await repair.run(_repair_args("--verify"))
        out = capsys.readouterr().out
        assert rc == 0
        assert "verify: OK" in out

        # инъекция дубликата (файл меняется без manifest)
        path = unified_cache_path(SYMBOL, MARKET, "15m", cache_dir=_REPAIR_DIR)
        raw = pd.read_parquet(path)
        pd.concat([raw, raw.iloc[[0]]]).to_parquet(path, index=False, compression="zstd")
        before = path.read_bytes()

        rc2 = await repair.run(_repair_args("--verify"))
        out2 = capsys.readouterr().out
        assert rc2 == 1
        assert "duplicate timestamps" in out2
        # read-only: файл verify не тронул
        assert path.read_bytes() == before

    async def test_verify_detects_wrong_market_in_manifest(self, capsys):
        assert await repair.run(_repair_args("--apply")) == 0
        capsys.readouterr()
        path = unified_cache_path(SYMBOL, MARKET, "15m", cache_dir=_REPAIR_DIR)
        mpath = manifest_path(path)
        m = json.loads(mpath.read_text(encoding="utf-8"))
        m["market_type"] = "linear"                      # другой рынок/контракт
        mpath.write_text(json.dumps(m), encoding="utf-8")
        before = path.read_bytes()

        rc = await repair.run(_repair_args("--verify"))
        out = capsys.readouterr().out
        assert rc == 1
        assert "source mismatch" in out and "market_type" in out
        assert path.read_bytes() == before               # read-only

    async def test_verify_detects_gap_vs_manifest(self, capsys):
        assert await repair.run(_repair_args("--apply")) == 0
        capsys.readouterr()
        path = unified_cache_path(SYMBOL, MARKET, "15m", cache_dir=_REPAIR_DIR)
        raw = pd.read_parquet(path)
        # удалить средний бар: данные разошлись с manifest (gaps/range)
        raw = raw.drop(index=raw.index[6])
        raw.to_parquet(path, index=False, compression="zstd")

        rc = await repair.run(_repair_args("--verify"))
        out = capsys.readouterr().out
        assert rc == 1
        assert "manifest.range" in out or "manifest.gaps" in out

    async def test_empty_page_is_not_no_discrepancies(self, capsys, monkeypatch):
        async def empty_fetch(symbol, timeframe, start_ms, end_ms, page_size):
            return None, 0

        monkeypatch.setattr(repair, "_fetch_range", empty_fetch)
        rc = await repair.run(_repair_args())
        out = capsys.readouterr().out
        assert rc == 1
        assert "coverage UNVERIFIED" in out
        assert "EMPTY" in out


# ---------------------------------------------------------------------------
# T7 — 15m→1h/4h без неполных агрегатов + настоящая 1m-загрузка
# ---------------------------------------------------------------------------

class TestT7ResampleAndReal1m:
    def test_partial_1h_and_4h_buckets_dropped(self):
        # полный час (4×15m) + неполный час (2×15m) → только полный час
        idx = list(pd.date_range("2025-01-01 00:00", periods=4, freq="15min", tz="UTC"))
        idx += list(pd.date_range("2025-01-01 01:00", periods=2, freq="15min", tz="UTC"))
        r = resample_ohlcv(_frame(pd.DatetimeIndex(idx)), "1h")
        assert list(r.index) == [pd.Timestamp("2025-01-01 00:00", tz="UTC")]
        assert not r.isna().any().any()

        # 4h: 15 из 16 баров (пробит один) → агрегат не появляется
        idx4 = pd.date_range("2025-01-01", periods=16, freq="15min", tz="UTC")
        df4 = _frame(idx4).drop(index=idx4[5])
        r4 = resample_ohlcv(df4, "4h")
        assert len(r4) == 0

        # контроль: полные 16 баров → ровно один 4h-агрегат
        r4_ok = resample_ohlcv(_frame(idx4), "4h")
        assert len(r4_ok) == 1

    @pytest.mark.asyncio
    async def test_fetch_full_history_stores_real_1m(self, tmp_path, monkeypatch):
        monkeypatch.setattr(ohlcv_cache, "OHLCV_CACHE_DIR", tmp_path)
        monkeypatch.setattr(ohlcv_cache.exchange_client, "connect", AsyncMock())

        now_ms = int(datetime.now(timezone.utc).timestamp() // 60 * 60 * 1000)
        start_1m = now_ms - 10 * 60_000
        idx = pd.date_range(pd.to_datetime(start_1m, unit="ms", utc=True),
                            periods=10, freq="1min", tz="UTC")
        records: list = []

        async def fake(symbol, timeframe, end_ms, start_ms, page_size=998):
            records.append((timeframe, start_ms, end_ms))
            return _frame(idx), 1

        monkeypatch.setattr(ohlcv_cache, "_fetch_backward", fake)

        await fetch_full_history("TEST/USDT", timeframe="1m", market_type=MARKET)

        # настоящая 1m-загрузка: файл _1m.parquet, сетка 1m, manifest timeframe=1m
        path = unified_cache_path("TEST/USDT", MARKET, "1m")
        assert path.exists()
        df = load_unified("TEST/USDT", MARKET, "1m")
        assert len(df) == 10
        assert all(int(v) % 60_000 == 0 for v in _index_ms(df.index))
        m = json.loads(manifest_path(path).read_text(encoding="utf-8"))
        assert m["timeframe"] == "1m"
        assert records[0][0] == "1m"

        # глубина по умолчанию для 1m — не многолетняя (≤ ONE_MINUTE_DEFAULT_DAYS)
        depth_ms = records[0][2] - records[0][1]
        depth_days = depth_ms / 86_400_000
        assert 29 <= depth_days <= ohlcv_cache.ONE_MINUTE_DEFAULT_DAYS + 1

    @pytest.mark.asyncio
    async def test_default_depth_15m_is_three_years(self, tmp_path, monkeypatch):
        monkeypatch.setattr(ohlcv_cache, "OHLCV_CACHE_DIR", tmp_path)
        monkeypatch.setattr(ohlcv_cache.exchange_client, "connect", AsyncMock())

        records: list = []
        now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)

        async def fake(symbol, timeframe, end_ms, start_ms, page_size=998):
            records.append((timeframe, start_ms, end_ms))
            return None, 1   # пусто → файла не будет, интересует только глубина

        monkeypatch.setattr(ohlcv_cache, "_fetch_backward", fake)
        await fetch_full_history("TEST/USDT", market_type=MARKET)

        depth_days = (records[0][2] - records[0][1]) / 86_400_000
        assert abs(depth_days - 365 * ohlcv_cache.DEFAULT_HISTORY_YEARS) <= 2


# ---------------------------------------------------------------------------
# §2.2 п.4-5 — manifest происхождения и строгая проверка чтения
# ---------------------------------------------------------------------------

class TestManifestAndStrictRead:
    def test_save_writes_provenance_manifest(self, tmp_path, monkeypatch):
        idx = pd.date_range("2025-01-01", periods=8, freq="15min", tz="UTC")
        # один пробитый бар → manifest обязан объявить gap явно
        df = _frame(idx).drop(index=idx[3])
        path = _seed(tmp_path, monkeypatch, df, marker=False)

        m = json.loads(manifest_path(path).read_text(encoding="utf-8"))
        assert m["schema_version"] == 1
        assert m["exchange"]                       # биржа зафиксирована
        assert m["market_type"] == MARKET          # рынок/контракт
        assert m["symbol"] == SYMBOL
        assert m["price_kind"] == "last"           # вид цены
        assert m["timeframe"] == "15m"
        assert m["range"]["bars"] == 7
        assert m["range"]["start"].startswith("2025-01-01")
        assert len(m["gaps"]) == 1 and m["gaps"][0]["missing_bars"] == 1
        assert m["as_of_utc"] and m["written_at_utc"]
        assert m["validation"]["closed_only"] == "open_time + tf_ms <= as_of_utc"
        assert m["file"]["sha256"] and m["file"]["bytes"] > 0
        # имя файла биржи не содержит — источник только в manifest
        assert "bingx" not in path.name and parse_unified_name(path)["symbol"] == SYMBOL

    def test_strict_verify_detects_unclosed_bar(self, tmp_path, monkeypatch):
        monkeypatch.setattr(ohlcv_cache, "OHLCV_CACHE_DIR", tmp_path)
        monkeypatch.setattr(ohlcv_cache, "datetime", _FixedDatetime)  # as_of=12:00
        idx = pd.DatetimeIndex(
            ["2025-01-01 11:30", "2025-01-01 11:45"], tz="UTC"
        )
        path = _seed(tmp_path, monkeypatch, _frame(idx), marker=False)

        # «незакрытая свеча»: дописать бар позже manifest.as_of мимо записи
        raw = pd.read_parquet(path)
        extra = _frame(pd.DatetimeIndex(["2025-01-01 12:00"], tz="UTC"))
        pd.concat([raw, extra.rename_axis("timestamp").reset_index()]).to_parquet(
            path, index=False, compression="zstd"
        )

        report = verify_unified_file(path, strict=False, max_tail_age=None)
        assert not report.ok
        assert any("unclosed bars" in e for e in report.errors)

        with pytest.raises(OhlcvValidationError, match="unclosed bars"):
            verify_unified_file(path, strict=True, max_tail_age=None)

    def test_stale_tail_is_warning_only(self, tmp_path, monkeypatch):
        # данные 2025-го, «сейчас» реальное → устаревший хвост, но не ошибка
        idx = pd.date_range("2025-01-01", periods=8, freq="15min", tz="UTC")
        path = _seed(tmp_path, monkeypatch, _frame(idx), marker=False)

        report = verify_unified_file(path, strict=True, max_tail_age=timedelta(days=1))
        assert report.ok                              # strict не бросает
        assert any("stale tail" in w for w in report.warnings)
        assert report.errors == []

    def test_load_unified_verify_flag(self, tmp_path, monkeypatch):
        idx = pd.date_range("2025-01-01", periods=4, freq="15min", tz="UTC")
        path = _seed(tmp_path, monkeypatch, _frame(idx), marker=False)

        # без verify — читает даже подделанный manifest
        m = json.loads(manifest_path(path).read_text(encoding="utf-8"))
        m["symbol"] = "HACKED/USDT"
        manifest_path(path).write_text(json.dumps(m), encoding="utf-8")
        assert load_unified(SYMBOL, MARKET, "15m") is not None

        with pytest.raises(OhlcvValidationError, match="source mismatch"):
            load_unified(SYMBOL, MARKET, "15m", verify=True)

    @pytest.mark.parametrize(
        "mutate,match",
        [
            (lambda d: d.assign(volume=-1.0), "negative volume"),
            (lambda d: d.assign(high=90.0), "geometry"),
        ],
    )
    def test_legacy_save_validates_too(self, tmp_path, monkeypatch, mutate, match):
        # legacy save_cached/save_cached_max — та же граница записи (§2.2 п.1)
        monkeypatch.setattr(ohlcv_cache, "CACHE_DIR", tmp_path)
        idx = pd.date_range("2025-01-01", periods=4, freq="1h", tz="UTC")
        with pytest.raises(OhlcvValidationError, match=match):
            save_cached("TEST/USDT", "1h", 4, mutate(_frame(idx)))

    def test_legacy_save_off_grid_rejected(self, tmp_path, monkeypatch):
        monkeypatch.setattr(ohlcv_cache, "CACHE_DIR", tmp_path)
        idx = pd.DatetimeIndex(["2025-01-01 00:00", "2025-01-01 00:07"], tz="UTC")
        with pytest.raises(OhlcvValidationError, match="grid"):
            save_cached("TEST/USDT", "1h", 2, _frame(idx))
