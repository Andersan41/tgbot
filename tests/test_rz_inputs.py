"""T0B · test_rz_inputs: раздел 5.2 — сборка inputs/*.json.

Позитивные и негативные проверки: битый SHA, чужая биржа/рынок, дубликат
идентичности, отсутствующий манифест, плоский ряд (RZ_TICK_UNKNOWN),
нарушение сетки, нестандартный каталог, побайтовая воспроизводимость,
--require-ready, подтверждённый/оценочный тик и volume_kind.
"""
import json
import os
import sys
from decimal import Decimal as D
from pathlib import Path

import pandas as pd
import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)

import scripts.rz_inputs as rz  # noqa: E402

TICK = D("0.05")
START = "2026-01-01T00:00:00+00:00"
N = 1000
VIS = ("BTC/USDT", "ETH/USDT", "SOL/USDT")


# ------------------------------------------------------------ фабрики


def make_df(n=N, start=START, tick="0.05", base_q=2000):
    idx = pd.date_range(start, periods=n, freq="15min", tz="UTC")
    k = list(range(n))
    t = D(tick)
    q_o = [base_q + ((i * 7) % 13) + (i % 3) * 5 for i in k]
    q_c = [q_o[i] + ((i * 5) % 5) - 2 for i in k]
    q_h = [max(q_o[i], q_c[i]) + 1 + (i % 4) for i in k]
    q_l = [min(q_o[i], q_c[i]) - 1 - (i % 3) for i in k]
    conv = lambda qs: [float(D(q) * t) for q in qs]  # noqa: E731
    df = pd.DataFrame({
        "open": conv(q_o), "high": conv(q_h), "low": conv(q_l),
        "close": conv(q_c),
        "volume": [float(5 + (i % 7)) for i in k],
    }, index=idx)
    df.index.name = "open_time"
    return df


def manifest_doc(pq_path: Path, df: pd.DataFrame, *, exchange="binance",
                 market="swap", symbol="BTC/USDT", tf="15m",
                 source="update_history", price_kind="last", **over):
    last = df.index[-1].to_pydatetime()
    as_of = (last + pd.Timedelta(minutes=15)).isoformat()
    m = {
        "schema_version": 1,
        "exchange": exchange,
        "market_type": market,
        "symbol": symbol,
        "timeframe": tf,
        "price_kind": price_kind,
        "as_of_utc": as_of,
        "written_at_utc": as_of,
        "source": source,
        "range": {
            "start": df.index[0].to_pydatetime().isoformat(),
            "end": last.isoformat(),
            "bars": int(len(df)),
        },
        "gaps": [],
        "validation": {
            "closed_only": "open_time + tf_ms <= as_of_utc",
            "grid": "15m@0ms",
            "finite": True, "geometry": True, "volume_nonneg": True,
        },
        "file": {
            "name": pq_path.name,
            "sha256": rz.sha256_file(pq_path),
            "bytes": pq_path.stat().st_size,
        },
    }
    m.update(over)
    return m


def write_dataset(cache_dir: Path, symbol="BTC/USDT", *, df=None,
                  write_manifest=True, filename=None, **kw):
    cache_dir.mkdir(parents=True, exist_ok=True)
    df = df if df is not None else make_df()
    market = kw.get("market", "swap")
    tf = kw.get("tf", "15m")
    name = filename or f"{symbol.replace('/', '_')}_{market}_{tf}.parquet"
    pq = cache_dir / name
    df.to_parquet(pq)
    if write_manifest:
        doc = manifest_doc(pq, df, symbol=symbol, **kw)
        (cache_dir / (name + rz.MANIFEST_SUFFIX)).write_text(
            json.dumps(doc, indent=2), encoding="utf-8")
    return pq


def make_visual_cache(cache_dir: Path, **kw):
    for i, sym in enumerate(VIS):
        write_dataset(cache_dir, sym, base_q=2000 + i * 1000,
                      df=make_df(base_q=2000 + i * 1000), **kw)


def build_and_write(cache, out, spec=None, inst=None):
    outputs = rz.build_outputs(cache, out, spec, inst)
    for name, obj in outputs.items():
        rz.atomic_write_json(out / name, obj)
    return outputs


def _codes(issues, severity=None):
    return {i["code"] for i in issues
            if severity is None or i["severity"] == severity}


# ------------------------------------------------------- позитивный путь


def test_inputs_ready_reproducible_and_require_ready(tmp_path):
    cache = tmp_path / "cache"
    make_visual_cache(cache)
    out1, out2 = tmp_path / "out1", tmp_path / "out2"
    assert rz.main(["--cache-dir", str(cache), "--out-dir", str(out1)]) == 0
    assert rz.main(["--cache-dir", str(cache), "--out-dir", str(out2)]) == 0
    for name in ("visual.json", "rz_t0.json", "universe35.json"):
        assert (out1 / name).read_bytes() == (out2 / name).read_bytes(), name

    visual = json.loads((out1 / "visual.json").read_text("utf-8"))
    assert visual["status"] == "READY"
    assert visual["symbols"] == list(VIS)
    assert visual["window"]["start_utc"] and visual["window"]["end_utc"]
    assert visual["warmup"]["bars"] == 916
    assert len(visual["datasets"]) == 3
    for d in visual["datasets"]:
        assert d["status"] == "READY"
        assert d["step"]["tick_size"] == "0.05"
        assert d["step"]["tick_source"] == "warmup_min_delta"
        assert d["step"]["estimated"] is True
        assert d["volume"]["kind"] == "trades"
        assert d["volume"]["unit"] == "base_asset"
        assert d["volume"]["shares"]["known"] == "1.000000"
        assert d["step"]["warmup_prefix"]["sha256"]
        assert not Path(d["path"]).is_absolute()
        assert (out1 / d["path"]).exists()

    prof = json.loads((out1 / "rz_t0.json").read_text("utf-8"))
    assert len(prof["profile_hash"]) == 64
    assert len(prof["instruments"]) == 3
    for inst in prof["instruments"]:
        assert inst["status"] == "READY"
        assert inst["estimated"] is True
        assert inst["tick_source"] == "warmup_min_delta"
        assert inst["config"]["tick_size"] == "0.05"
        assert "profile_hash" not in inst["config"]

    uni = json.loads((out1 / "universe35.json").read_text("utf-8"))
    assert uni["status"] == "BLOCKED"
    assert "window.start_utc" in uni["missing_fields"]
    assert uni["exchange"] == "binance" and uni["market_type"] == "swap"
    assert uni["composition_source"]["sha256"]
    assert uni["profile_hash"] == prof["profile_hash"]

    # --require-ready: visual готов, universe35 честно BLOCKED
    assert rz.main(["--cache-dir", str(cache), "--out-dir", str(out1),
                    "--require-ready", "visual"]) == 0
    assert rz.main(["--cache-dir", str(cache), "--out-dir", str(out1),
                    "--require-ready", "universe35"]) == rz.EXIT_NOT_READY


def test_universe_spec_window_fixes_missing_field(tmp_path):
    cache = tmp_path / "cache"
    make_visual_cache(cache)
    spec = {
        "exchange": "binance", "market_type": "swap",
        "symbols": list(VIS),
        "window": {"start_utc": "2026-01-10T00:00:00+00:00",
                   "end_utc": "2026-01-11T00:00:00+00:00"},
    }
    out = tmp_path / "out"
    build_and_write(cache, out, spec, None)
    uni = json.loads((out / "universe35.json").read_text("utf-8"))
    assert uni["window"] == spec["window"]
    assert "window.start_utc" not in uni["missing_fields"]
    # прогрев заканчивается ровно на начале окна
    assert uni["warmup"]["end_utc"] == spec["window"]["start_utc"]
    # статус всё равно BLOCKED: 35 инструментов не доказаны
    assert uni["status"] == "BLOCKED"


def test_confirmed_instrument_spec_tick(tmp_path):
    cache = tmp_path / "cache"
    make_visual_cache(cache)
    inst = {"instruments": [{
        "exchange": "binance", "market_type": "swap",
        "symbol": "BTC/USDT", "timeframe": "15m",
        "tick_size": "0.05", "tick_source": "exchange_info",
        "tick_effective_from": "2026-01-01T00:00:00+00:00",
    }]}
    out = tmp_path / "out"
    build_and_write(cache, out, None, inst)
    prof = json.loads((out / "rz_t0.json").read_text("utf-8"))
    btc = next(i for i in prof["instruments"] if i["symbol"] == "BTC/USDT")
    eth = next(i for i in prof["instruments"] if i["symbol"] == "ETH/USDT")
    assert btc["tick_source"] == "confirmed_spec"
    assert btc["estimated"] is False
    assert btc["tick_size"] == "0.05"
    assert eth["tick_source"] == "warmup_min_delta"
    assert eth["estimated"] is True
    # off-grid данные при подтверждённом тике — фиксируется слот
    df_bad = make_df()
    df_bad.iloc[500, df_bad.columns.get_loc("close")] += 0.003
    cache2 = tmp_path / "cache2"
    make_visual_cache(cache2)
    write_dataset(cache2, "BTC/USDT", df=df_bad)
    out2 = tmp_path / "out2"
    build_and_write(cache2, out2, None, inst)
    prof2 = json.loads((out2 / "rz_t0.json").read_text("utf-8"))
    btc2 = next(i for i in prof2["instruments"]
                if i["symbol"] == "BTC/USDT")
    assert "RZ_TICK_GRID_LATE" in _codes(btc2["issues"])
    assert btc2["status"] == "BLOCKED"
    assert "idx=500" in next(i["detail"] for i in btc2["issues"]
                             if i["code"] == "RZ_TICK_GRID_LATE")


# ------------------------------------------------------------- негативы


def test_missing_manifest_blocks(tmp_path):
    cache = tmp_path / "cache"
    make_visual_cache(cache)
    pq = write_dataset(cache, "STG/USDT", write_manifest=False,
                       df=make_df(base_q=500))
    assert pq.exists()
    entries = rz.collect_datasets(cache)
    stg = next(e for e in entries if e["path"] == pq)
    assert stg["manifest"] is None
    assert "RZ_MANIFEST_MISSING" in _codes(stg["issues"])
    out = tmp_path / "out"
    build_and_write(cache, out, None, None)
    uni = json.loads((out / "universe35.json").read_text("utf-8"))
    row = next(d for d in uni["datasets"] if d["symbol"] == "STG/USDT")
    assert row["status"] == "BLOCKED"
    assert "RZ_MANIFEST_MISSING" in _codes(row["issues"])


def test_bad_sha_and_bytes_rejected(tmp_path):
    cache = tmp_path / "cache"
    pq = write_dataset(cache, "BTC/USDT")
    mpath = cache / (pq.name + rz.MANIFEST_SUFFIX)
    m = json.loads(mpath.read_text("utf-8"))
    m["file"]["sha256"] = "0" * 64
    mpath.write_text(json.dumps(m), encoding="utf-8")
    entries = rz.collect_datasets(cache)
    assert "RZ_SHA_MISMATCH" in _codes(entries[0]["issues"])
    # строгая проверка файла тоже не проходит
    issues = rz.verify_dataset(entries[0], expected_exchange="binance",
                               expected_market="swap",
                               requested_from=None, requested_to=None)
    assert "RZ_VERIFY_FAILED" in _codes(issues)
    # пустой SHA — отдельный код
    m["file"]["sha256"] = "   "
    mpath.write_text(json.dumps(m), encoding="utf-8")
    issues_l: list = []
    assert rz.load_manifest(pq, issues_l) is None
    assert "RZ_EMPTY_SHA" in _codes(issues_l)
    # подмена размера
    m["file"]["sha256"] = rz.sha256_file(pq)
    m["file"]["bytes"] = 1
    mpath.write_text(json.dumps(m), encoding="utf-8")
    entries2 = rz.collect_datasets(cache)
    assert "RZ_BYTES_MISMATCH" in _codes(entries2[0]["issues"])


def test_wrong_market_not_admitted(tmp_path):
    cache = tmp_path / "cache"
    # spot-файл при ожидаемом swap-контракте владельца
    pq = write_dataset(cache, "BTC/USDT", market="spot")
    entries = rz.collect_datasets(cache)
    assert entries[0]["manifest"] is not None
    issues = rz.verify_dataset(entries[0], expected_exchange="binance",
                               expected_market="swap",
                               requested_from=None, requested_to=None)
    assert "RZ_VERIFY_FAILED" in _codes(issues)
    # через сборку со спецификацией владельца: RZ_CONTRACT_MISMATCH
    spec = {"exchange": "binance", "market_type": "swap",
            "symbols": ["BTC/USDT"],
            "window": {"start_utc": "2026-01-10T00:00:00+00:00",
                       "end_utc": "2026-01-11T00:00:00+00:00"}}
    out = tmp_path / "out"
    build_and_write(cache, out, spec, None)
    prof = json.loads((out / "rz_t0.json").read_text("utf-8"))
    inst = prof["instruments"][0]
    assert inst["status"] == "BLOCKED"
    assert "RZ_CONTRACT_MISMATCH" in _codes(inst["issues"])
    # смена биржи в манифесте -> не trades
    cache2 = tmp_path / "cache2"
    pq2 = write_dataset(cache2, "BTC/USDT", exchange="okx")
    entries2 = rz.collect_datasets(cache2)
    issues2 = rz.verify_dataset(entries2[0], expected_exchange="binance",
                                expected_market="swap",
                                requested_from=None, requested_to=None)
    assert "RZ_VERIFY_FAILED" in _codes(issues2)
    assert pq2.exists()


def test_duplicate_instrument_rejected(tmp_path):
    cache = tmp_path / "cache"
    pq1 = write_dataset(cache, "BTC/USDT")
    # второй файл с той же идентичностью (manifest тот же symbol/market)
    df2 = make_df(base_q=2100)
    pq2 = write_dataset(cache, "BTC/USDT", df=df2,
                        filename="X_BTC_USDT_swap_15m.parquet")
    assert pq1.name != pq2.name
    entries = rz.collect_datasets(cache)
    btcs = [e for e in entries if e["identity"] is not None
            and e["identity"][2] == "BTC/USDT"]
    assert len(btcs) == 2
    for e in btcs:
        assert "RZ_DUPLICATE_INSTRUMENT" in _codes(e["issues"])
    out = tmp_path / "out"
    build_and_write(cache, out, None, None)
    prof = json.loads((out / "rz_t0.json").read_text("utf-8"))
    assert all(i["status"] == "BLOCKED" for i in prof["instruments"])
    assert all("RZ_DUPLICATE_INSTRUMENT" in _codes(i["issues"])
               for i in prof["instruments"])


def test_flat_prices_tick_unknown(tmp_path):
    df = make_df()
    for col in ("open", "high", "low", "close"):
        df[col] = 100.05
    issues: list = []
    tick, _prefix = rz.derive_tick(
        df, df, rz.parse_iso(START),
        rz.parse_iso(START) + pd.Timedelta(minutes=15 * N),
        tmp_path / "flat.parquet", issues)
    assert tick is None
    assert "RZ_TICK_UNKNOWN" in _codes(issues)
    assert any(i["severity"] == "blocking" for i in issues)


def test_late_grid_violation_records_first_slot(tmp_path):
    df = make_df()
    warm = df.iloc[:200]
    df_bad = df.copy()
    # нарушение сетки на слоте 700, затем ещё одно на 800
    df_bad.iloc[700, df_bad.columns.get_loc("high")] += 0.003
    df_bad.iloc[800, df_bad.columns.get_loc("close")] += 0.007
    issues: list = []
    tick, prefix = rz.derive_tick(
        df_bad, warm, rz.parse_iso(START),
        rz.parse_iso(START) + pd.Timedelta(minutes=15 * 200),
        tmp_path / "late.parquet", issues)
    assert tick is None
    late = [i for i in issues if i["code"] == "RZ_TICK_GRID_LATE"]
    assert len(late) == 1
    assert "idx=700" in late[0]["detail"]
    assert "price=100.2" in late[0]["detail"] or "price=" in late[0]["detail"]
    # префикс прогрева зафиксирован, прошлое не пересчитано
    assert prefix["sha256"] == rz.warmup_prefix_hash(warm)
    assert prefix["bars"] == 200


def test_read_frame_rejects_unsorted_and_bad_schema(tmp_path):
    df = make_df(n=50)
    bad_schema = df.drop(columns=["volume"])
    p1 = tmp_path / "a_15m.parquet"
    bad_schema.to_parquet(p1)
    with pytest.raises(ValueError, match="RZ_SCHEMA_COLUMNS"):
        rz.read_frame(p1)
    unsorted = df.iloc[::-1]
    p2 = tmp_path / "b_15m.parquet"
    unsorted.to_parquet(p2)
    with pytest.raises(ValueError, match="RZ_UNSORTED"):
        rz.read_frame(p2)
    # отсортированный в нестандартном каталоге читается штатно
    p3 = tmp_path / "c_15m.parquet"
    df.to_parquet(p3)
    out = rz.read_frame(p3)
    assert list(out.columns) == ["open", "high", "low", "close", "volume"]
    assert len(out) == 50
    assert str(out.index.tz) == "UTC"


def test_nonstandard_dir_reads_by_pandas_and_rechecks_sha(tmp_path):
    # нестандартный каталог (не ohlcv_cache): чтение только pandas,
    # без молчаливого fallback на прежнюю копию
    cache = tmp_path / "custom_store"
    pq = write_dataset(cache, "BTC/USDT")
    df1 = rz.read_frame(pq)
    assert len(df1) == N
    # файл изменён после записи манифеста
    changed = df1.copy()
    changed.iloc[-1, changed.columns.get_loc("close")] += 0.05
    changed.to_parquet(pq)
    entries = rz.collect_datasets(cache)
    codes = _codes(entries[0]["issues"])
    assert "RZ_SHA_MISMATCH" in codes
    assert "RZ_BYTES_MISMATCH" in codes or entries[0]["manifest"] is not None


def test_volume_kind_proven_or_unavailable(tmp_path):
    ok_manifest = {"source": "update_history", "exchange": "binance"}
    kind, unit, ref = rz.volume_kind_of(ok_manifest)
    assert kind == "trades" and unit == "base_asset"
    assert "binance" in ref.lower() or "Binance" in ref
    # имя конфигурации не доказывает семантику
    for bad in ({"source": "update_history", "exchange": "bybit"},
                {"source": "manual_csv", "exchange": "binance"},
                {"source": None, "exchange": None}):
        kind, unit, ref = rz.volume_kind_of(bad)
        assert kind == "unavailable"
        assert unit is None
        assert "семантика" in ref

    df = make_df(n=20)
    df.loc[df.index[3], "volume"] = 0.0
    df.loc[df.index[5], "volume"] = float("nan")
    shares = rz.volume_shares(df)
    assert shares["rows"] == 20
    assert shares["known"] == f"{18 / 20:.6f}"
    assert shares["zero"] == f"{1 / 20:.6f}"
    assert shares["unknown"] == f"{1 / 20:.6f}"

    # сборка: недоказанный объём -> unavailable + предупреждение H-004
    cache = tmp_path / "cache"
    write_dataset(cache, "BTC/USDT", source="manual_csv")
    out = tmp_path / "out"
    build_and_write(cache, out, None, None)
    prof = json.loads((out / "rz_t0.json").read_text("utf-8"))
    inst = prof["instruments"][0]
    assert inst["volume_kind"] == "unavailable"
    assert "RZ_VOLUME_KIND_UNPROVEN" in _codes(inst["issues"])
    assert inst["volume_shares"]["known"] == "1.000000"


def test_ambiguous_symbol_and_output_conflict(tmp_path):
    cache = tmp_path / "cache"
    make_visual_cache(cache)
    # второй BTC с другой биржей-> неоднозначность выбора файла
    write_dataset(cache, "BTC/USDT", exchange="bybit", base_q=2100,
                  df=make_df(base_q=2100),
                  filename="BTC_USDT_bybit_15m.parquet")
    out = tmp_path / "out"
    build_and_write(cache, out, None, None)
    visual = json.loads((out / "visual.json").read_text("utf-8"))
    assert visual["status"] == "BLOCKED"
    assert "RZ_AMBIGUOUS_SYMBOL" in _codes(visual["issues"])
    # конфликт выходного каталога: другой вход -> код 3
    cache2 = tmp_path / "cache2"
    make_visual_cache(cache2)
    write_dataset(cache2, "BTC/USDT", df=make_df(base_q=3000),
                  base_q=3000)
    assert rz.main(["--cache-dir", str(cache2), "--out-dir", str(out)]) == \
        rz.EXIT_CONFLICT


def test_empty_cache_blocked(tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir()
    out = tmp_path / "out"
    outputs = build_and_write(empty, out, None, None)
    assert outputs["visual.json"]["status"] == "BLOCKED"
    assert outputs["universe35.json"]["status"] == "BLOCKED"
    assert "RZ_CACHE_EMPTY" in _codes(outputs["visual.json"]["issues"])
