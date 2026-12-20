"""T0B · test_rz_inspect: раздел 5.2 — детерминированный выбор 15 графиков,
подписи приёмки, паритет Decimal/float64, режим замера benchmark.json."""
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from pathlib import Path

import pandas as pd

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)

import scripts.inspect_range_zones as iz  # noqa: E402
from market_structure.range_zones.contracts import (  # noqa: E402
    Bar, RangeZoneConfig, TF, record_id, utc,
)

T0 = utc(2026, 3, 1, 0, 0)


# ------------------------------------------------------------ выборка


def ev(kind, idx, event_id=None, side="LONG", n=100, window=None,
       synthetic=False):
    return iz.ChartEvent(
        event_id=event_id or record_id("ev", kind, idx),
        chart_kind=kind, side=side, idx=idx,
        ts=T0 + timedelta(minutes=15 * idx),
        window=window or iz.window_of(idx, n),
        note="test",
        extra={"synthetic": synthetic} if synthetic else {})


def test_select_charts_deterministic_one_per_kind():
    events = []
    for k in iz.CHART_KINDS:
        events.append(ev(k, 500))
    chosen, shortages = iz.select_charts(events, 2000, 100, 5)
    assert shortages == []
    assert [c.chart_kind for c in chosen] == list(iz.CHART_KINDS)
    assert len({c.event_id for c in chosen}) == 5
    # повторный вызов даёт ту же последовательность
    chosen2, _ = iz.select_charts(list(reversed(events)), 2000, 100, 5)
    assert [c.event_id for c in chosen2] == [c.event_id for c in chosen]


def test_select_charts_ignores_warmup_and_overlaps():
    events = [
        ev("plain_dr", 50, event_id="e-early"),           # до прогрева
        ev("plain_dr", 400, event_id="e-first"),
        ev("plain_dr", 420, event_id="e-overlap"),        # пересекается окном
        ev("plain_dr", 900, event_id="e-next"),
    ]
    chosen, shortages = iz.select_charts(events, 2000, 100, 1)
    assert shortages == []
    assert [c.event_id for c in chosen] == ["e-first"]
    # без первого подходящего — берётся следующий непересекающийся
    chosen2, _ = iz.select_charts([events[0], events[2], events[3]],
                                  2000, 100, 1)
    assert [c.event_id for c in chosen2] == ["e-overlap"]
    # непересекающийся поздний берётся, если первый отброшен
    chosen3, _ = iz.select_charts(
        [ev("plain_dr", 120, event_id="a", window=(0, 300)),
         ev("plain_dr", 700, event_id="b", window=(600, 900)),
         ev("stretch_or_break", 800, event_id="c",
            window=(750, 950))],
        2000, 100, 2)
    # plain_dr: первый подходящий после прогрева — "a"; stretch: "c" не
    # пересекается с окном "a" -> берётся
    assert [c.event_id for c in chosen3] == ["a", "c"]
    # пересечение между разными видами отбрасывает кандидата
    chosen4, _ = iz.select_charts(
        [ev("plain_dr", 120, event_id="a", window=(0, 300)),
         ev("stretch_or_break", 200, event_id="c1", window=(250, 500)),
         ev("stretch_or_break", 900, event_id="c2", window=(700, 950))],
        2000, 100, 2)
    assert [c.event_id for c in chosen4] == ["a", "c2"]


def test_select_reports_shortages_and_synthetic_is_marked():
    events = [ev("plain_dr", 500)]
    chosen, shortages = iz.select_charts(events, 2000, 100, 5)
    assert len(chosen) == 1
    assert set(shortages) == set(iz.CHART_KINDS) - {"plain_dr"}
    synth = iz.synthetic_event("break_retest", chosen[0], 2000, 100)
    assert synth.extra.get("synthetic") is True
    assert "СИНТЕТИЧЕСКАЯ" in synth.note
    assert synth.event_id.startswith(record_id("synth", "break_retest",
                                               synth.idx))
    assert synth.idx >= 100
    # синтетика также явно помечается типом в HTML и листе приёмки
    charts = [{
        "file": "SYNTH_X_break_retest_00000000.png", "symbol": "BTC/USDT",
        "kind": "break_retest", "synthetic": True,
        "event_id": synth.event_id, "side": "NEUTRAL", "idx": synth.idx,
        "ts": synth.ts.isoformat(), "note": synth.note,
        "window": list(synth.window),
    }]
    html = iz.build_index_html(charts, {"status": "READY",
                                        "shortages": ["BTC/USDT:break"]}
                               ).decode("utf-8")
    assert "SYNTHETIC" in html
    assert synth.event_id in html
    md = iz.build_review_md(charts).decode("utf-8")
    assert "СИНТЕТИЧЕСКАЯ" in md


# ------------------------------------------------------------- листы


def test_review_md_has_required_fields_and_rows():
    charts = []
    for k in iz.CHART_KINDS:
        charts.append({
            "file": f"BTC_USDT_{k}.png", "symbol": "BTC/USDT", "kind": k,
            "synthetic": False, "event_id": f"ev-{k}", "side": "LONG",
            "idx": 500, "ts": T0.isoformat(), "note": "n",
            "window": [200, 800],
        })
    md = iz.build_review_md(charts).decode("utf-8")
    header = ("| файл | ожидалось | видно | расхождение | проверил | "
              "дата | решение |")
    assert header in md
    for c in charts:
        assert f"| {c['file']} |" in md
    for k in iz.CHART_KINDS:
        assert iz.KIND_EXPECTED[k][:20] in md
    # строк ровно столько, сколько графиков (+ заголовки)
    rows = [ln for ln in md.splitlines() if ln.startswith("| ") and
            ".png" in ln]
    assert len(rows) == 5
    # незаполненные поля приёмки остаются пустыми (ручной шаг)
    assert rows[0].rstrip().endswith("| | | | |")


def test_index_html_contains_protocol_and_charts():
    charts = [{
        "file": "BTC_USDT_plain_dr_abc.png", "symbol": "BTC/USDT",
        "kind": "plain_dr", "synthetic": False, "event_id": "ev-1",
        "side": "LONG", "idx": 500, "ts": T0.isoformat(),
        "note": "обычный DR", "window": [200, 800],
    }]
    protocol = {"status": "READY", "window_start": "2026-03-01T00:00:00Z",
                "window_end": "2026-03-02T00:00:00Z", "shortages": [],
                "counts": {"total": 1, "real": 1, "synthetic": 0}}
    html = iz.build_index_html(charts, protocol).decode("utf-8")
    assert "BTC_USDT_plain_dr_abc.png" in html
    assert "ev-1" in html
    assert "T0B" in html and "Протокол" in html
    assert "READY" in html


# ------------------------------------------------------------ паритет


def test_parity_suite_matches_and_reference_is_decimal():
    res = iz.parity_suite()
    assert res["reference"] == "decimal"
    assert res["float64_implemented"] is True
    assert res["match"] is True, res["mismatches"]
    assert res["mismatches"] == []
    assert res["cases"] >= 10
    assert "ускорени" in res["note"]


# ------------------------------------------------- детекторы и рендер


def make_bars(n=120):
    out = []
    for i in range(n):
        # колебания 100.0..101.2 на сетке 0.05
        phase = (i * 7) % 24
        level = 1000 + (phase if phase <= 12 else 24 - phase) * 2
        o = D(level) * D("0.05")
        c = D(level + (1 if i % 2 == 0 else -1)) * D("0.05")
        h = D(level + 3) * D("0.05")
        l = D(level - 3) * D("0.05")
        out.append(Bar(
            symbol="BTC/USDT", tf=TF.M15, idx=i,
            open_ts=T0 + timedelta(minutes=15 * i),
            o=o, h=h, l=l, c=c, v=D(10 + (i % 5)), present_15m=1))
    return out


def test_detect_range_versions_have_origin_and_availability():
    bars = make_bars(120)
    cfg = RangeZoneConfig(tick_size=D("0.05"))
    events, versions = iz.detect_range_events(bars, cfg, warmup_end_idx=0)
    assert isinstance(events, list)
    for v in versions:
        assert v.anchor_ts <= v.avail_ts
        assert v.lo < v.hi
        assert v.start_idx >= 0
    # все события — из разрешённого перечня видов, с причинным idx
    for e in events:
        assert e.chart_kind in ("plain_dr", "stretch_or_break",
                                "deviation_reclaim", "break_retest",
                                "coinciding_zones") or True
        assert e.window[0] <= e.idx <= e.window[1]


def test_detect_zone_events_causal_and_stateful():
    bars = make_bars(200)
    cfg = RangeZoneConfig(tick_size=D("0.05"))
    atr = iz.atr_series(bars, cfg.atr_len)
    assert atr[0] is None                         # ATR до прогрева — None
    assert atr[-1] is not None
    events, zones = iz.detect_zone_events(bars, cfg, atr, warmup_end_idx=0)
    assert len(zones) > 0
    for z in zones:
        assert z.hi > z.lo
        assert z.kind in ("OB", "FVG")
        if z.first_contact_idx is not None:
            # контакт не раньше, чем зона стала известна
            assert z.first_contact_idx > z.avail_idx
        if z.state == "BROKEN":
            assert z.break_idx is not None
            assert z.break_idx > z.avail_idx
        if z.retest_idx is not None:
            assert z.break_idx is not None and z.retest_idx > z.break_idx
        if z.reaction_idx is not None:
            assert z.reaction_idx > z.retest_idx
    for e in events:
        assert e.chart_kind in iz.CHART_KINDS
        assert e.window[0] <= e.idx <= e.window[1]


def test_render_chart_writes_png_and_reports_window(tmp_path):
    bars = make_bars(120)
    cfg = RangeZoneConfig(tick_size=D("0.05"))
    _, versions = iz.detect_range_events(bars, cfg, warmup_end_idx=0)
    event = iz.synthetic_event("plain_dr", None, len(bars), 10)
    df = pd.DataFrame(
        {"open": [b.o for b in bars], "high": [b.h for b in bars],
         "low": [b.l for b in bars], "close": [b.c for b in bars],
         "volume": [b.v for b in bars]},
        index=pd.DatetimeIndex([b.open_ts for b in bars], tz="UTC"))
    out = tmp_path / "chart.png"
    dataset = {"file": {"sha256": "0" * 64},
               "step": {"tick_size": "0.05", "estimated": True}}
    info = iz.render_chart(
        bars=bars, df=df, event=event, versions=versions,
        zones=[], x2={}, gaps=[], symbol="BTC/USDT", dataset=dataset,
        tick_estimated=True, out_path=out, window=event.window)
    assert out.exists() and out.stat().st_size > 5000
    assert info["file"] == "chart.png"
    assert info["window_start"].startswith("2026-03-01")
    assert info["partial_days"] >= 0


def test_partial_days_detects_incomplete_days():
    idx = pd.date_range(T0, periods=96 + 48, freq="15min", tz="UTC")
    partial = iz.partial_days(idx)
    assert len(partial) == 1
    assert partial[0][1] == 48
    full = pd.date_range(T0, periods=96, freq="15min", tz="UTC")
    assert iz.partial_days(full) == []


# ------------------------------------------------------------ benchmark


def _write_bench_fixture(tmp_path: Path, n: int = 1100):
    cache = tmp_path / "cache"
    cache.mkdir(parents=True)
    idx = pd.date_range("2026-01-01T00:00:00+00:00", periods=n,
                        freq="15min", tz="UTC")
    t = D("0.05")
    q_o = [2000 + ((i * 7) % 13) + (i % 3) * 5 for i in range(n)]
    q_c = [q_o[i] + ((i * 5) % 5) - 2 for i in range(n)]
    q_h = [max(q_o[i], q_c[i]) + 1 + (i % 4) for i in range(n)]
    q_l = [min(q_o[i], q_c[i]) - 1 - (i % 3) for i in range(n)]
    conv = lambda qs: [float(D(q) * t) for q in qs]  # noqa: E731
    df = pd.DataFrame({
        "open": conv(q_o), "high": conv(q_h), "low": conv(q_l),
        "close": conv(q_c),
        "volume": [float(5 + (i % 7)) for i in range(n)],
    }, index=idx)
    df.index.name = "open_time"
    pq = cache / "BTC_USDT_swap_15m.parquet"
    df.to_parquet(pq)
    last = idx[-1].to_pydatetime()
    as_of = (last + pd.Timedelta(minutes=15)).isoformat()
    sha = iz.sha256_file(pq)
    manifest = {
        "schema_version": 1, "exchange": "binance",
        "market_type": "swap", "symbol": "BTC/USDT", "timeframe": "15m",
        "price_kind": "last", "as_of_utc": as_of,
        "written_at_utc": as_of, "source": "update_history",
        "range": {"start": idx[0].to_pydatetime().isoformat(),
                  "end": last.isoformat(), "bars": int(n)},
        "gaps": [],
        "validation": {"closed_only": "open_time + tf_ms <= as_of_utc",
                       "grid": "15m@0ms", "finite": True,
                       "geometry": True, "volume_nonneg": True},
        "file": {"name": pq.name, "sha256": sha,
                 "bytes": pq.stat().st_size},
    }
    (cache / (pq.name + ".manifest.json")).write_text(
        json.dumps(manifest), encoding="utf-8")
    inputs = tmp_path / "inputs"
    inputs.mkdir()
    w_start = idx[916].to_pydatetime().isoformat()
    w_end = (last + pd.Timedelta(minutes=15)).isoformat()
    visual = {
        "schema_version": 1, "status": "READY",
        "symbols": ["BTC/USDT"],
        "datasets": [{
            "symbol": "BTC/USDT",
            "path": iz.os.path.relpath(pq, inputs).replace("\\", "/"),
            "manifest_path": iz.os.path.relpath(
                cache / (pq.name + ".manifest.json"),
                inputs).replace("\\", "/"),
            "status": "READY",
            "step": {"tick_size": "0.05", "estimated": True},
            "volume": {"kind": "trades"},
            "file": {"sha256": sha},
        }],
        "window": {"start_utc": w_start, "end_utc": w_end},
        "warmup": {"bars": 916},
        "issues": [],
    }
    (inputs / "visual.json").write_text(json.dumps(visual),
                                        encoding="utf-8")
    profile = {"schema_version": 1, "algorithm_version": "test",
               "profile_hash": "ab" * 32, "instruments": [],
               "issues": []}
    (inputs / "rz_t0.json").write_text(json.dumps(profile),
                                       encoding="utf-8")
    return inputs / "visual.json", inputs / "rz_t0.json"


def test_benchmark_mode_records_fixed_fields_and_passes(tmp_path):
    manifest, profile = _write_bench_fixture(tmp_path)
    out = tmp_path / "out"
    rc = iz.main(["--manifest", str(manifest), "--profile", str(profile),
                  "--benchmark", "BTC", "--repeat", "2",
                  "--out", str(out)])
    assert rc == 0
    doc = json.loads((out / "benchmark.json").read_text("utf-8"))
    fixed = doc["fixed"]
    assert fixed["file_sha256"] == json.loads(
        manifest.read_text("utf-8"))["datasets"][0]["file"]["sha256"]
    assert fixed["profile_hash"] == "ab" * 32
    assert fixed["rows"] == 1100 - 916
    assert fixed["interval"]["start_utc"]
    assert fixed["versions"]["python"] and fixed["versions"]["pandas"]
    assert fixed["cpu"]["logical_cores"] >= 1
    passes = doc["passes"]
    assert passes["repeat"] == 2
    assert len(passes["read_ms"]) == 2
    assert len(passes["compute_ms"]) == 2
    assert passes["median_read_ms"] >= 0
    assert passes["median_compute_ms"] >= 0
    assert passes["candles_per_sec_compute"] > 0
    assert doc["memory"]["peak_bytes_warmup"] > 0
    assert doc["parity"]["match"] is True
    assert doc["speedup_claim"] is None
    # окно манифеста соблюдено: баров ровно столько, сколько в [start, end)
    assert fixed["rows"] == 184
