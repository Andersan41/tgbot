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


def build_and_write(cache, out, spec=None, inst=None, **kw):
    outputs = rz.build_outputs(cache, out, spec, inst, **kw)
    for name, obj in outputs.items():
        rz.atomic_write_json(out / name, obj)
    return outputs


def make_prov(tmp_path: Path, text="binance USD-M snapshot tick evidence"):
    p = tmp_path / "prov.txt"
    p.write_text(text, encoding="utf-8")
    return "prov.txt", rz.sha256_file(p)


def iv(start, end, tick="0.05", ref="prov.txt", sha=None, **over):
    d = {"effective_from_utc": start, "effective_to_utc": end,
         "tick_size": tick, "tick_source": "PRICE_FILTER.tickSize",
         "provenance_ref": ref, "provenance_sha256": sha,
         "change_ref": None}
    d.update(over)
    return d


def make_instrument_spec(tmp_path: Path, symbols=("BTC/USDT",), *,
                         tick="0.05", intervals=None, market="swap",
                         exchange="binance", price_kind="last",
                         source="update_history", vol_kind="trades",
                         vol_unit="base_asset", vol_field="volume",
                         vol_ref=True):
    ref, sha = make_prov(tmp_path)
    rows = []
    for sym in symbols:
        ivs = [dict(i) for i in intervals] if intervals is not None else [
            iv("2025-12-01T00:00:00Z", "2027-01-01T00:00:00Z",
               tick=tick, sha=sha)]
        rows.append({
            "exchange": exchange, "market_type": market, "symbol": sym,
            "exchange_symbol": sym.replace("/", ""),
            "contract_type": "PERPETUAL", "timeframe": "15m",
            "price_kind": price_kind, "source": source,
            "tick_intervals": ivs,
            "volume": {
                "kind": vol_kind, "unit": vol_unit, "field": vol_field,
                "provenance_ref": ref if vol_ref else None,
                "provenance_sha256": sha if vol_ref else None,
            },
        })
    # Synthetic registry records are confined to the temporary directory.
    for row in rows:
        proofs = []
        for item in row["tick_intervals"]:
            if len(row["tick_intervals"]) > 1:
                item["change_ref"] = "https://www.binance.com/en/support/announcement/detail/test"
            proofs.append({**{k: row[k] for k in rz._PROOF_KEYS},
                           "effective_from_utc": item["effective_from_utc"],
                           "effective_to_utc": item["effective_to_utc"],
                           "change_ref": item["change_ref"],
                           "PRICE_FILTER": {"tickSize": item["tick_size"]}})
        proofs.append(dict(proofs[0], volume=dict(kind="trades", unit="base_asset",
                                                  field="volume", kline_index=5),
                           adapter=rz.CODE_PATH_REF, volume_source=rz.BINANCE_KLINE_DOC,
                           effective_to_utc=row["tick_intervals"][-1]["effective_to_utc"]))
        raw = json.dumps({"records": proofs}).encode()
        import hashlib
        registry = tmp_path / (hashlib.sha256(raw).hexdigest() + ".json")
        registry.write_bytes(raw)
        for item in [*row["tick_intervals"], row["volume"]]:
            if item.get("provenance_ref"):
                item.update(provenance_ref=registry.name, provenance_sha256=rz.sha256_file(registry))
    return {"schema_version": 2, "instruments": rows}


def approval(tmp_path, spec):
    (tmp_path / spec["approval_ref"]).write_text(
        json.dumps(dict(spec, approved=True, differs_from_h002=True)), encoding="utf-8")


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


def test_confirmed_instrument_spec_v2_tick(tmp_path):
    """B13: схема 2 с версионированными tick_intervals; подтверждённый тик
    без оценки; непокрытый инструмент не оценивается молча."""
    cache = tmp_path / "cache"
    make_visual_cache(cache)
    inst = make_instrument_spec(tmp_path, ("BTC/USDT",), tick="0.05")
    out = tmp_path / "out"
    build_and_write(cache, out, None, inst, instrument_spec_dir=tmp_path)
    prof = json.loads((out / "rz_t0.json").read_text("utf-8"))
    btc = next(i for i in prof["instruments"] if i["symbol"] == "BTC/USDT")
    eth = next(i for i in prof["instruments"] if i["symbol"] == "ETH/USDT")
    assert btc["tick_source"] == "confirmed_spec"
    assert btc["estimated"] is False
    assert btc["tick_size"] == "0.05"
    assert btc["tick_intervals"]
    # ETH нет в спецификации: молчаливой оценки нет, инструмент заблокирован
    assert eth["tick_source"] is None and eth["estimated"] is None
    assert eth["status"] == "BLOCKED"
    assert "RZ_SPEC_INSTRUMENT_MISSING" in _codes(eth["issues"])
    # off-grid данные при подтверждённом тике — фиксируется слот
    df_bad = make_df()
    df_bad.iloc[500, df_bad.columns.get_loc("close")] += 0.003
    cache2 = tmp_path / "cache2"
    make_visual_cache(cache2)
    write_dataset(cache2, "BTC/USDT", df=df_bad)
    out2 = tmp_path / "out2"
    build_and_write(cache2, out2, None, inst,
                    instrument_spec_dir=tmp_path)
    prof2 = json.loads((out2 / "rz_t0.json").read_text("utf-8"))
    btc2 = next(i for i in prof2["instruments"]
                if i["symbol"] == "BTC/USDT")
    assert "RZ_TICK_GRID_LATE" in _codes(btc2["issues"])
    assert btc2["status"] == "BLOCKED"
    late = next(i for i in btc2["issues"]
                if i["code"] == "RZ_TICK_GRID_LATE")
    assert "idx=500" in late["detail"]
    assert "price=" in late["detail"] and "tick=" in late["detail"]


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
    assert rz.volume_kind_of(ok_manifest)[0] == "unavailable"
    kind, unit, ref = rz.volume_kind_of(dict(ok_manifest, market_type="swap"))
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
    assert shares["known"] == f"{19 / 20:.6f}"
    assert shares["positive"] == f"{18 / 20:.6f}"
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


# ---------------------------------------- B13-B16: схема 2 и строгие проверки


def test_spec_v2_rejects_v1_empty_partial_duplicate_and_mismatch(tmp_path):
    """B13: v1 не даёт READY; пустой/частичный spec, дубликат ключа,
    несовпадение source/price_kind с манифестом блокируют допуск."""
    import copy
    cache = tmp_path / "cache"
    make_visual_cache(cache)
    # Старая плоская схема 1 не даёт исследовательского допуска.
    v1 = {"instruments": [{
        "exchange": "binance", "market_type": "swap",
        "symbol": "BTC/USDT", "timeframe": "15m",
        "tick_size": "0.05", "tick_source": "exchange_info",
        "tick_effective_from": "2026-01-01T00:00:00+00:00"}]}
    o1 = build_and_write(cache, tmp_path / "o1", None, v1,
                         instrument_spec_dir=tmp_path)
    assert "RZ_SPEC_SCHEMA_V1" in _codes(o1["rz_t0.json"]["issues"])
    assert all(i["status"] == "BLOCKED"
               for i in o1["rz_t0.json"]["instruments"])
    # Пустой и частичный spec.
    o2 = build_and_write(cache, tmp_path / "o2", None,
                         {"schema_version": 2, "instruments": []},
                         instrument_spec_dir=tmp_path)
    assert "RZ_SPEC_EMPTY" in _codes(o2["rz_t0.json"]["issues"])
    o3 = build_and_write(cache, tmp_path / "o3", None,
                         {"schema_version": 2, "instruments": [
                             {"exchange": "binance"}]},
                         instrument_spec_dir=tmp_path)
    assert "RZ_SPEC_FIELD_MISSING" in _codes(o3["rz_t0.json"]["issues"])
    # Дубликат ключа (exchange,market,symbol,timeframe) запрещён.
    dup = make_instrument_spec(tmp_path, ("BTC/USDT", "ETH/USDT", "SOL/USDT"))
    dup["instruments"].append(copy.deepcopy(dup["instruments"][0]))
    o4 = build_and_write(cache, tmp_path / "o4", None, dup,
                         instrument_spec_dir=tmp_path)
    codes4 = _codes(o4["rz_t0.json"]["issues"])
    assert "RZ_DUPLICATE_INSTRUMENT_KEY" in codes4
    o4_done = json.loads((tmp_path / "o4" / "rz_t0.json").read_text("utf-8"))
    assert all(i["status"] == "BLOCKED" for i in o4_done["instruments"])
    # Несовпадение source/price_kind с манифестом.
    cache_src = tmp_path / "cache_src"
    write_dataset(cache_src, "BTC/USDT", source="manual_csv")
    inst_ok = make_instrument_spec(tmp_path, ("BTC/USDT",),
                                   source="update_history")
    o5 = build_and_write(cache_src, tmp_path / "o5", None, inst_ok,
                         instrument_spec_dir=tmp_path)
    btc5 = next(i for i in o5["rz_t0.json"]["instruments"]
                if i["symbol"] == "BTC/USDT")
    assert "RZ_SPEC_MANIFEST_MISMATCH" in _codes(btc5["issues"])
    assert btc5["status"] == "BLOCKED"


def test_tick_intervals_boundary_split_gap_overlap_and_future_hash(tmp_path):
    """B13: на effective_from_utc действует новый тик; смена внутри 15m
    блокирует слот; дыры/перекрытия/невалидный тик запрещены; хеш
    профиля не зависит от будущих интервалов."""
    cache = tmp_path / "cache"
    make_visual_cache(cache)
    _, sha = make_prov(tmp_path)
    bnd = "2026-01-10T13:00:00Z"       # открытие окна (idx=916)
    ivs = [iv("2025-12-01T00:00:00Z", bnd, "0.05", sha=sha),
           iv(bnd, "2027-01-01T00:00:00Z", "0.10", sha=sha)]
    inst = make_instrument_spec(tmp_path, ("BTC/USDT",), intervals=ivs)
    o1 = build_and_write(cache, tmp_path / "o1", None, inst,
                         instrument_spec_dir=tmp_path)
    btc = next(i for i in o1["rz_t0.json"]["instruments"]
               if i["symbol"] == "BTC/USDT")
    late = [i for i in btc["issues"] if i["code"] == "RZ_TICK_GRID_LATE"]
    assert late and "idx=916" in late[0]["detail"]
    # Смена внутри 15m слота (не на сетке) блокирует слот.
    split = [iv("2025-12-01T00:00:00Z", "2026-01-05T00:07:00Z", "0.05",
                sha=sha),
             iv("2026-01-05T00:07:00Z", "2027-01-01T00:00:00Z", "0.05",
                sha=sha)]
    inst_s = make_instrument_spec(tmp_path, ("BTC/USDT",), intervals=split)
    o2 = build_and_write(cache, tmp_path / "o2", None, inst_s,
                         instrument_spec_dir=tmp_path)
    btc2 = next(i for i in o2["rz_t0.json"]["instruments"]
                if i["symbol"] == "BTC/USDT")
    assert "RZ_TICK_SPLIT_SLOT" in _codes(btc2["issues"])
    # Дыра и перекрытие интервалов.
    gap = [iv("2025-12-01T00:00:00Z", "2026-01-05T00:00:00Z", "0.05",
              sha=sha),
           iv("2026-01-05T01:00:00Z", "2027-01-01T00:00:00Z", "0.05",
              sha=sha)]
    inst_g = make_instrument_spec(tmp_path, ("BTC/USDT",), intervals=gap)
    o3 = build_and_write(cache, tmp_path / "o3", None, inst_g,
                         instrument_spec_dir=tmp_path)
    assert "RZ_TICK_INTERVAL_GAP" in _codes(o3["rz_t0.json"]["issues"])
    overlap = [iv("2025-12-01T00:00:00Z", "2026-01-05T02:00:00Z", "0.05",
                  sha=sha),
               iv("2026-01-05T01:00:00Z", "2027-01-01T00:00:00Z", "0.05",
                  sha=sha)]
    inst_o = make_instrument_spec(tmp_path, ("BTC/USDT",),
                                  intervals=overlap)
    o4 = build_and_write(cache, tmp_path / "o4", None, inst_o,
                         instrument_spec_dir=tmp_path)
    assert "RZ_TICK_INTERVAL_OVERLAP" in _codes(o4["rz_t0.json"]["issues"])
    # Неположительный тик.
    bad = [iv("2025-12-01T00:00:00Z", "2027-01-01T00:00:00Z", "-0.05",
              sha=sha)]
    inst_b = make_instrument_spec(tmp_path, ("BTC/USDT",), intervals=bad)
    o5 = build_and_write(cache, tmp_path / "o5", None, inst_b,
                         instrument_spec_dir=tmp_path)
    assert "RZ_TICK_INTERVAL_INVALID" in _codes(o5["rz_t0.json"]["issues"])
    # Будущий интервал после окна не меняет активный хеш профиля.
    inst_a = make_instrument_spec(tmp_path, VIS, tick="0.05")
    fut = make_instrument_spec(tmp_path, VIS, intervals=[
        iv("2025-12-01T00:00:00Z", "2027-01-01T00:00:00Z"),
        iv("2027-01-01T00:00:00Z", "2028-01-01T00:00:00Z", "0.001")])
    oa = build_and_write(cache, tmp_path / "oa", None, inst_a,
                         instrument_spec_dir=tmp_path)
    ob = build_and_write(cache, tmp_path / "ob", None, fut,
                         instrument_spec_dir=tmp_path)
    # The audit hash may change with registry bytes. The active profile cannot.
    for a, b in zip(oa["rz_t0.json"]["instruments"], ob["rz_t0.json"]["instruments"]):
        assert a["config"] == b["config"] and a["tick_intervals"] == b["tick_intervals"]
        assert a["status"] == b["status"] == "READY"
    assert all(i["status"] == "READY"
               for i in oa["rz_t0.json"]["instruments"])


def test_toctou_rechecks_sha_after_read(tmp_path, monkeypatch):
    """B15: подмена файла между проверкой и чтением ловится повторной
    сверкой SHA-256 после чтения."""
    cache = tmp_path / "cache"
    make_visual_cache(cache)
    orig = rz.read_frame

    def tamper(path):
        df = orig(path)
        if path.name.startswith("BTC_USDT"):
            bad = df.copy()
            bad.iloc[10, bad.columns.get_loc("close")] += 0.05
            bad.to_parquet(path)          # подмена уже после проверки SHA
        return df

    monkeypatch.setattr(rz, "read_frame", tamper)
    out = tmp_path / "out"
    outputs = build_and_write(cache, out, None, None)
    btc = next(i for i in outputs["rz_t0.json"]["instruments"]
               if i["symbol"] == "BTC/USDT")
    assert "RZ_SHA_MISMATCH_AFTER_READ" in _codes(btc["issues"])
    assert btc["status"] == "BLOCKED"


def test_volume_proof_unproven_and_shares_strict_interval(tmp_path):
    """B16: доли known/unknown/zero и счётчик нулей — строго по окну;
    неподтверждённый объём -> unavailable и H-004 BLOCKED; ссылка USD-M."""
    df = make_df(n=40)
    df.loc[df.index[25], "volume"] = 0.0
    df.loc[df.index[30], "volume"] = float("nan")
    df.loc[df.index[2], "volume"] = float("nan")     # вне окна не влияет
    shares = rz.volume_shares(
        df, interval=(df.index[20].to_pydatetime(),
                      (df.index[-1].to_pydatetime()
                       + pd.Timedelta(minutes=15))))
    assert shares["rows"] == 20
    assert shares["zero_count"] == 1
    assert shares["unknown"] == f"{1 / 20:.6f}"
    assert shares["zero"] == f"{1 / 20:.6f}"
    assert shares["known"] == f"{19 / 20:.6f}"
    assert shares["positive"] == f"{18 / 20:.6f}"
    kind, unit, ref = rz.volume_kind_of(
        {"source": "update_history", "exchange": "binance",
         "market_type": "swap"})
    assert kind == "trades" and unit == "base_asset"
    assert "usds-margined-futures" in ref
    assert "catalog" not in ref
    # Неподтверждённый volume схемы 2 -> unavailable + предупреждение.
    cache = tmp_path / "cache"
    make_visual_cache(cache)
    inst = make_instrument_spec(tmp_path, VIS, vol_kind="quote_asset")
    o = build_and_write(cache, tmp_path / "o", None, inst,
                        instrument_spec_dir=tmp_path)
    btc = next(i for i in o["rz_t0.json"]["instruments"]
               if i["symbol"] == "BTC/USDT")
    assert btc["volume_kind"] == "unavailable"
    assert "RZ_VOLUME_KIND_UNPROVEN" in _codes(btc["issues"])


def test_selected_pool_ab_approval_and_require_ready(tmp_path, monkeypatch):
    """B14: A29/B34, approval_ref=null -> BLOCKED/pool_id=null; окно и
    состав точные; --require-ready selected: коды 0/1/3."""
    assert len(rz.POOLS["A29"]["symbols"]) == 29
    assert len(rz.POOLS["B34"]["symbols"]) == 34
    assert "STG/USDT" not in rz.POOLS["A29"]["symbols"]
    assert set(rz.POOLS["A29"]["symbols"]) < set(rz.POOLS["B34"]["symbols"])
    assert rz.POOLS["A29"]["window"]["end_utc"].endswith("T13:15:00Z")
    # Малый тестовый пул A29 под 1000-строчный кэш (окно после 916).
    pool = {"symbols": tuple(sorted(VIS)),
            "window": {"start_utc": "2026-01-10T13:00:00Z",
                       "end_utc": "2026-01-11T10:00:00Z"},
            "warmup_bars": 916}
    monkeypatch.setitem(rz.POOLS, "A29", pool)
    cache = tmp_path / "cache"
    make_visual_cache(cache)
    inst = make_instrument_spec(tmp_path, VIS)
    base = {"schema_version": 2, "pool_id": "A29", "approval_ref": None,
            "exchange": "binance", "market_type": "swap",
            "timeframe": "15m", "price_kind": "last",
            "symbols": list(pool["symbols"]), "window": pool["window"],
            "warmup_bars": 916}
    # Без утверждения: BLOCKED, pool_id null; visual независим и READY.
    o1 = build_and_write(cache, tmp_path / "o1", base, inst,
                         instrument_spec_dir=tmp_path)
    sel1 = o1["universe_selected.json"]
    assert sel1["status"] == "BLOCKED" and sel1["pool_id"] is None
    assert "RZ_APPROVAL_MISSING" in _codes(sel1["issues"])
    assert o1["visual.json"]["status"] == "READY"
    # Утверждённый A29: READY, h004 READY, окно/состав/прогрев точные.
    approved = dict(base, approval_ref="approval-2026-01")
    missing = rz.build_outputs(cache, tmp_path / "missing", approved, inst,
                               instrument_spec_dir=tmp_path, universe_spec_dir=tmp_path)
    assert missing["universe_selected.json"]["pool_id"] is None
    approval(tmp_path, approved)
    o2 = build_and_write(cache, tmp_path / "o2", approved, inst, universe_spec_dir=tmp_path,
                         instrument_spec_dir=tmp_path)
    sel2 = o2["universe_selected.json"]
    assert sel2["status"] == "READY" and sel2["pool_id"] == "A29"
    assert sel2["h004"]["status"] == "READY"
    assert sel2["window"] == pool["window"]
    assert sel2["warmup_bars"] == 916
    assert sel2["expected_symbols"] == list(pool["symbols"])
    assert sel2["approval_ref"] == "approval-2026-01"
    assert len(sel2["datasets"]) == len(pool["symbols"])
    # CLI: --require-ready selected -> 0 READY, 1 BLOCKED, 3 конфликт.
    uspec = tmp_path / "universe_spec.json"
    uspec.write_text(json.dumps(approved), encoding="utf-8")
    ispec = tmp_path / "instrument_spec.json"
    ispec.write_text(json.dumps(inst), encoding="utf-8")
    rc = rz.main(["--cache-dir", str(cache),
                  "--out-dir", str(tmp_path / "cli_out"),
                  "--universe-spec", str(uspec),
                  "--instrument-spec", str(ispec),
                  "--require-ready", "selected"])
    assert rc == 0
    uspec_null = tmp_path / "universe_spec_null.json"
    uspec_null.write_text(json.dumps(
        dict(approved, approval_ref=None, pool_id="B34")), encoding="utf-8")
    rc1 = rz.main(["--cache-dir", str(cache),
                   "--out-dir", str(tmp_path / "cli_out2"),
                   "--universe-spec", str(uspec_null),
                   "--instrument-spec", str(ispec),
                   "--require-ready", "selected"])
    assert rc1 == rz.EXIT_NOT_READY
    rc3 = rz.main(["--cache-dir", str(cache),
                   "--out-dir", str(tmp_path / "o2"),
                   "--universe-spec", str(uspec_null),
                   "--instrument-spec", str(ispec)])
    assert rc3 == rz.EXIT_CONFLICT


def test_short_warmup_with_confirmed_tick_blocks_selected(tmp_path,
                                                          monkeypatch):
    """B14: короткий прогрев блокирует исследовательский READY даже при
    подтверждённом тике; STG-проблема не блокирует visual."""
    pool_syms = ("BTC/USDT", "ETH/USDT", "SOL/USDT", "XRP/USDT")
    pool = {"symbols": pool_syms,
            "window": {"start_utc": "2026-01-10T13:00:00Z",
                       "end_utc": "2026-01-11T10:00:00Z"},
            "warmup_bars": 916}
    monkeypatch.setitem(rz.POOLS, "A29", pool)
    cache = tmp_path / "cache"
    make_visual_cache(cache)
    # XRP (только в пуле, не в visual): 900 строк — прогрев 916 не набран.
    write_dataset(cache, "XRP/USDT", df=make_df(n=900, base_q=3000))
    write_dataset(cache, "STG/USDT", df=make_df(base_q=500),
                  write_manifest=False)
    inst = make_instrument_spec(tmp_path, pool_syms)
    spec = {"schema_version": 2, "pool_id": "A29",
            "approval_ref": "approval-2026-01",
            "exchange": "binance", "market_type": "swap",
            "timeframe": "15m", "price_kind": "last",
            "symbols": list(pool["symbols"]), "window": pool["window"],
            "warmup_bars": 916}
    approval(tmp_path, spec)
    o = build_and_write(cache, tmp_path / "o", spec, inst, universe_spec_dir=tmp_path,
                        instrument_spec_dir=tmp_path)
    xrp_row = next(i for i in o["rz_t0.json"]["instruments"]
                   if i["symbol"] == "XRP/USDT")
    assert xrp_row["tick_source"] == "confirmed_spec"
    assert xrp_row["estimated"] is False
    sel = o["universe_selected.json"]
    assert sel["status"] == "BLOCKED"
    xrp_ds = next(d for d in sel["datasets"] if d["symbol"] == "XRP/USDT")
    assert xrp_ds["status"] == "BLOCKED"
    assert "RZ_WARMUP_SHORT" in _codes(xrp_ds["issues"])
    assert o["visual.json"]["status"] == "READY"
    assert len(o["universe35.json"]["expected_symbols"]) == 35
    stg = next(d for d in o["universe35.json"]["datasets"]
               if d["symbol"] == "STG/USDT")
    assert stg["status"] == "BLOCKED"

@pytest.mark.parametrize("pool_id,count,start", [
    ("A29", 115989, "2023-08-17T19:00:00Z"),
    ("B34", 78277, "2024-09-13T15:00:00Z")])
def test_real_pool_windows_and_registry(tmp_path, pool_id, count, start):
    pool = rz.POOLS[pool_id]
    owner = dict(pool, symbols=list(pool["symbols"]), approval_ref="decision.json",
                 schema_version=2, pool_id=pool_id, exchange="binance",
                 market_type="swap", price_kind="last", timeframe="15m")
    approval(tmp_path, owner)
    cache = tmp_path / "cache"
    # Intentionally longer than the exact selected window, including 16
    # additional M15 slots before warm-up and one extra M15 on the right.
    idx = pd.date_range(pd.Timestamp(start) - pd.Timedelta(hours=4),
                        periods=count + 916 + 17, freq="15min", name="open_time")
    df = pd.DataFrame(dict(open=100.05, high=100.10, low=100, close=100,
                           volume=1.), index=idx)
    df.loc[idx[-2], "volume"] = 0
    for sym in pool["symbols"]:
        write_dataset(cache, sym, df=df)
    write_dataset(cache, "STG/USDT", write_manifest=False)
    spec = make_instrument_spec(tmp_path, pool["symbols"], intervals=[
        iv("2023-01-01T00:00:00Z", "2027-01-01T00:00:00Z")])
    for row in spec["instruments"]:
        if pool_id == "B34" and row["symbol"] == "SOL/USDT":
            row["volume"]["unit"] = "quote_asset"
    outputs = rz.build_outputs(cache, tmp_path / "out", owner, spec,
                               instrument_spec_dir=tmp_path, universe_spec_dir=tmp_path)
    sel = outputs["universe_selected.json"]
    assert sel["status"] == "READY"
    assert sel["h004"]["status"] == ("READY" if pool_id == "A29" else "BLOCKED")
    assert sel["approval_sha256"] == rz.sha256_file(tmp_path / "decision.json")
    assert sel["warmup"]["start_utc"] == rz.iso(rz.parse_iso(start))
    assert all(d["volume"]["shares"]["rows"] == count and
               d["volume"]["shares"]["zero_count"] == 1 for d in sel["datasets"])
    assert outputs["universe35.json"]["status"] == "BLOCKED"
    assert outputs["universe35.json"]["window"]["start_utc"] is None
    assert outputs["visual.json"]["datasets"][0]["volume"]["shares"]["rows"] == count + 17


def test_registry_contents_and_tick_provenance(tmp_path):
    spec = make_instrument_spec(tmp_path, intervals=[
        iv("2025-12-01T00:00:00Z", "2026-01-02T03:15:00Z", "0.05"),
        iv("2026-01-02T03:15:00Z", "2026-01-10T14:15:00Z", "0.01"),
        iv("2026-01-10T14:15:00Z", "2027-01-01T00:00:00Z", "0.005")])
    data, issues = rz.load_instrument_spec(spec, tmp_path)
    assert not issues
    intervals = next(iter(data.values()))["intervals"]
    assert rz.tick_at(intervals, rz.parse_iso("2026-01-10T14:15:00Z")) == D("0.005")
    assert rz.tick_at(intervals, rz.parse_iso("2026-01-10T14:00:00Z")) == D("0.01")
    item = spec["instruments"][0]["tick_intervals"][0]
    item["provenance_ref"], item["provenance_sha256"] = make_prov(tmp_path, "wrong")
    assert "RZ_PROVENANCE_CONTENT" in _codes(rz.load_instrument_spec(spec, tmp_path)[1])
    spec["instruments"][0].update(contract_type="SPOT")
    assert "RZ_CONTRACT_MISMATCH" in _codes(rz.load_instrument_spec(spec, tmp_path)[1])

def test_historical_profiles_in_real_inspection_pass(tmp_path, monkeypatch):
    from scripts import inspect_range_zones as iz
    cache = tmp_path / "cache"
    make_visual_cache(cache)
    changes = [iv("2025-12-01T00:00:00Z", "2026-01-02T03:15:00Z"),
               iv("2026-01-02T03:15:00Z", "2026-01-10T14:15:00Z", "0.01"),
               iv("2026-01-10T14:15:00Z", "2027-01-01T00:00:00Z", "0.005")]
    spec = make_instrument_spec(tmp_path, VIS, intervals=changes)
    out = tmp_path / "out"
    outputs = build_and_write(cache, out, None, spec, instrument_spec_dir=tmp_path)
    assert outputs["visual.json"]["status"] == "READY"
    inst = iz.load_instrument(out / "visual.json", out / "rz_t0.json", "BTC/USDT")
    assert inst["cfg"].tick_size == D("0.05")
    original = iz.SC.CloseFlow.on_slot
    ticks = {}
    def observe(self, T, slot, **kwargs):
        result = original(self, T, slot, **kwargs)
        ticks[T] = self.cfg.tick_size
        return result
    monkeypatch.setattr(iz.SC.CloseFlow, "on_slot", observe)
    result = iz.run_pass(inst, publish_from=iz.parse_iso(inst["window"]["start_utc"]))
    assert result.metrics["warmup"]["rows"] == 916
    for boundary, before, after in [
            ("2026-01-02T03:15:00Z", "0.05", "0.01"),
            ("2026-01-10T14:15:00Z", "0.01", "0.005")]:
        t = rz.parse_iso(boundary)
        assert ticks[t-rz.TF_15M] == D(before) and ticks[t] == D(after)
    assert result.h4[-1].present_15m == 16
    assert ticks[result.h4[-1].open_ts] == D("0.005")
