"""T0B · test_rz_inspect: единый проход CloseFlow(H4), B01–B08.

Контрольные последовательности №3 (шпион на оба режима + исключение из
ядра), №4 (частичные старшие корзины и пропуск H4), №5 (≤14 примеров →
BLOCKED, детерминизм), №6 (линейная работа и ≤1 обновление роли на бар).
"""
import json
import math
import os
import sys
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from pathlib import Path

import pandas as pd
import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)

import scripts.inspect_range_zones as iz  # noqa: E402
import scripts.rz_inputs as rz_in  # noqa: E402
from market_structure.range_zones import contracts as C  # noqa: E402
from market_structure.range_zones import scenarios as SC  # noqa: E402
from market_structure.range_zones import zone_engine as ZE  # noqa: E402


def _q(x):
    return float(D(round(x / 0.05)) * D("0.05"))


def make_df(n=1500, start="2026-01-01T00:00:00+00:00", seed=0.0):
    """H4-совместимый M15 ряд: волны (BOS), резкие гэпы (FVG), тела (OB),
    объёмы; всё на сетке 0.05."""
    idx = pd.date_range(start, periods=n, freq="15min", tz="UTC")
    rows = []
    for i in range(n):
        base = 100.0 + 3.0 * math.sin((i + seed) / 41.0) + 0.004 * i
        o = _q(base)
        c = _q(base + (0.7 if (i // 3) % 2 == 0 else -0.7))
        h = _q(max(o, c) + 0.3 + (0.5 if i % 37 == 5 else 0.0))
        l = _q(min(o, c) - 0.3 - (0.5 if i % 53 == 7 else 0.0))
        rows.append((o, h, l, c, 10.0 + (i % 9) + (30 if i % 211 == 0 else 0)))
    df = pd.DataFrame(rows, columns=["open", "high", "low", "close", "volume"],
                      index=idx)
    df.index.name = "open_time"
    return df


def write_dataset(cache: Path, df: pd.DataFrame, symbol="BTC/USDT"):
    cache.mkdir(parents=True, exist_ok=True)
    pq = cache / f"{symbol.replace('/', '_')}_swap_15m.parquet"
    df.to_parquet(pq)
    last = df.index[-1].to_pydatetime()
    as_of = (last + pd.Timedelta(minutes=15)).isoformat()
    m = {
        "schema_version": 1, "exchange": "binance", "market_type": "swap",
        "symbol": symbol, "timeframe": "15m", "price_kind": "last",
        "as_of_utc": as_of, "written_at_utc": as_of,
        "source": "update_history",
        "range": {"start": df.index[0].to_pydatetime().isoformat(),
                  "end": last.isoformat(), "bars": int(len(df))},
        "gaps": rz_in.gap_records(df.index),
        "validation": {"closed_only": "x", "grid": "15m@0ms",
                       "finite": True, "geometry": True,
                       "volume_nonneg": True},
        "file": {"name": pq.name, "sha256": rz_in.sha256_file(pq),
                 "bytes": pq.stat().st_size},
    }
    (cache / (pq.name + rz_in.MANIFEST_SUFFIX)).write_text(
        json.dumps(m), encoding="utf-8")
    return pq


def build_inputs(tmp_path: Path, df=None, n=1500, symbol="BTC/USDT",
                 profile_from=None):
    cache = tmp_path / "cache"
    df = df if df is not None else make_df(n)
    for sym in ("BTC/USDT", "ETH/USDT", "SOL/USDT"):
        write_dataset(cache, df, sym)
    inp = tmp_path / "inputs"
    inp.mkdir(exist_ok=True)
    outputs = rz_in.build_outputs(cache, inp, None, None)
    if profile_from is not None:
        outputs["rz_t0.json"]["instruments"] = profile_from["instruments"]
    for name, obj in outputs.items():
        rz_in.atomic_write_json(inp / name, obj)
    return inp / "visual.json", inp / "rz_t0.json", df


# -------------------------------------------------------- выборка/листы

def ev(kind, idx, event_id=None, side="LONG", n=100, window=None, ts=None):
    return iz.ChartEvent(
        event_id=event_id or C.record_id("ev", kind, idx),
        chart_kind=kind, side=side, idx=idx,
        ts=ts or (rz_utc(2026, 3, 1) + timedelta(hours=4 * idx)),
        window=window or iz.window_of(idx, n), note="test")


def rz_utc(*args):
    return datetime(*args, tzinfo=timezone.utc)


def test_select_charts_deterministic_unique_episodes():
    events = [ev(k, 500 + i * 300) for i, k in enumerate(iz.CHART_KINDS)]
    chosen, shortages = iz.select_charts(events, 100, 100, 1)
    assert shortages == []
    assert [c.chart_kind for c in chosen] == list(iz.CHART_KINDS)
    chosen2, _ = iz.select_charts(list(reversed(events)), 100, 100, 1)
    assert [c.event_id for c in chosen2] == [c.event_id for c in chosen]
    # Перекрытие окон допустимо, повтор эпизода запрещён.
    e1 = ev("plain_dr", 400, event_id="a", window=(0, 100))
    e2 = ev("plain_dr", 430, event_id="b", window=(30, 130))
    e3 = ev("plain_dr", 900, event_id="c", window=(800, 900))
    chosen3, _ = iz.select_charts([e1, e2, e3], 100, 0, 2)
    assert [c.event_id for c in chosen3] == ["a", "b"]
    dup, _ = iz.select_charts([e1, e1, e2], 100, 0, 2)
    assert [c.event_id for c in dup] == ["a", "b"]
    assert any("INSUFFICIENT_CONTEXT" in x for x in iz.select_charts(events, 79, 0, 1)[1])
    # дефицит вида честно перечисляется
    chosen4, short4 = iz.select_charts([e1], 100, 0, 3)
    assert len(chosen4) == 1 and any("plain_dr" in s for s in short4)


def test_review_md_and_index_html_contract():
    charts = [{"file": f"BTC_{k}.png", "symbol": "BTC/USDT", "kind": k,
               "synthetic": False, "event_id": f"ev-{k}", "side": "LONG",
               "idx": 10, "ts": "2026-03-01T00:00:00Z", "note": "n",
               "window": [0, 100]} for k in iz.CHART_KINDS]
    md = iz.build_review_md(charts).decode("utf-8")
    assert "| файл | ожидалось | видно | расхождение | проверил | дата | решение |" in md
    assert "PENDING_REVIEW" in md
    rows = [ln for ln in md.splitlines()
            if ln.startswith("| ") and ".png" in ln]
    assert len(rows) == 5 and rows[0].rstrip().endswith("| | | | |")
    for k in iz.CHART_KINDS:
        assert iz.KIND_EXPECTED[k][:20] in md
    html = iz.build_index_html(charts, {"status": "PENDING_REVIEW",
                                        "window_start": "A",
                                        "window_end": "B",
                                        "shortages": []}).decode("utf-8")
    assert "BTC_plain_dr.png" in html and "Протокол" in html


# ------------------------------------------- контроль №3: шпион и сбой ядра

def test_control3_spy_and_kernel_failure_abort_both_modes(tmp_path,
                                                          monkeypatch):
    v, p, _ = build_inputs(tmp_path)
    calls = {"n": 0}

    def spy_slot(self, T, slot, **kwargs):
        calls["n"] += 1
        return orig_slot(self, T, slot, **kwargs)

    orig_slot = SC.CloseFlow.on_slot
    monkeypatch.setattr(SC.CloseFlow, "on_slot", spy_slot)
    bench = tmp_path / "bench"
    rc_b = iz.main(["--manifest", str(v), "--profile", str(p),
                    "--benchmark", "BTC", "--repeat", "1",
                    "--out", str(bench)])
    assert rc_b == 0
    n_bench = calls["n"]
    assert n_bench == 3 * 1500  # warm-up + timed pass + memory
    calls["n"] = 0
    charts = tmp_path / "charts"
    rc_c = iz.main(["--manifest", str(v), "--profile", str(p),
                    "--symbols", "BTC", "--count", "5",
                    "--out", str(charts)])
    # графики — ровно один проход тем же CloseFlow (1500 слотов)
    assert calls["n"] == 1500
    assert rc_c in (0, iz.EXIT_NOT_READY)

    # Принудительное исключение из ядра прерывает оба режима.
    def broken(self, T, slot, **kwargs):
        raise RuntimeError("RZ_KERNEL_FAILURE")

    monkeypatch.setattr(SC.CloseFlow, "on_slot", broken)
    with pytest.raises(RuntimeError):
        iz.main(["--manifest", str(v), "--profile", str(p),
                 "--benchmark", "BTC", "--repeat", "1",
                 "--out", str(tmp_path / "b2")])
    with pytest.raises(RuntimeError):
        iz.main(["--manifest", str(v), "--profile", str(p),
                 "--symbols", "BTC", "--count", "5",
                 "--out", str(tmp_path / "c2")])


# ------------------------------------- контроль №4: частичные D1 и пропуск H4

def test_control4_partials_and_h4_skip(tmp_path):
    """Обрезка границ PNG/окна не даёт partial; пропуск одной внутренней
    M15 даёт 1 помеченный D1 на календарном закрытии и пропуск H4;
    91/96 — ниже порога (без бара D1)."""
    df = make_df(1500)
    v, p, _ = build_inputs(tmp_path / "clean", df=df)
    inst = iz.load_instrument(v, p, "BTC/USDT")
    w_start = iz.parse_iso(json.loads(v.read_text("utf-8"))["window"]["start_utc"])
    pr = iz.run_pass(inst, publish_from=w_start)
    # чистый ряд: реальных частичных D1/W1 нет
    assert pr.htf_partial == []
    assert pr.closures["d1"] >= 10 and pr.closures["h4"] >= 80
    # пропуск одной внутренней M15 (idx=1400, внутри дня 2026-01-15)
    df_drop = df.drop(df.index[1400])
    v2, p2, _ = build_inputs(tmp_path / "drop1", df=df_drop)
    inst2 = iz.load_instrument(v2, p2, "BTC/USDT")
    pr2 = iz.run_pass(inst2, publish_from=w_start)
    partial_days = [x for x in pr2.htf_partial if x["tf"] == "1d"]
    assert len(partial_days) == 1
    assert partial_days[0]["partial"] is True
    assert partial_days[0]["start_utc"].startswith("2026-01-15")
    # пропуск H4: 15 слотов из 16 -> MISSING, бар H4 не создан
    assert pr2.closures["missing"] + pr2.closures["reset"] >= 1
    assert len(pr2.h4) == len(pr.h4) - 1
    # 91/96: пять пропусков в одном дне -> ниже порога 0.95 -> без бара
    df_bad = df.drop(df.index[1395:1400])
    v3, p3, _ = build_inputs(tmp_path / "drop5", df=df_bad)
    inst3 = iz.load_instrument(v3, p3, "BTC/USDT")
    pr3 = iz.run_pass(inst3, publish_from=w_start)
    assert [x for x in pr3.htf_partial if x["tf"] == "1d"] == []
    # Cropping the frame cannot alter feed quality. Altering manifests to use
    # non-grid or inverted calculation bounds is a distinct, invalid operation.
    for end in ("2026-01-10T11:07:00+00:00", "2026-01-10T09:00:00+00:00"):
        vis = json.loads(v.read_text("utf-8"))
        vis["window"]["end_utc"] = end
        v4 = v.parent / "vis_trim.json"
        v4.write_text(json.dumps(vis), encoding="utf-8")
        with pytest.raises(ValueError):
            iz.load_instrument(v4, p, "BTC/USDT")
    # Missing last M15 of an internal UTC day still closes the D1 bucket.
    vm, pm, _ = build_inputs(tmp_path / "drop_midnight", df=df.drop(df.index[1439]))
    missing = iz.run_pass(iz.load_instrument(vm, pm, "BTC/USDT"), publish_from=w_start)
    assert [x["start_utc"] for x in missing.htf_partial if x["tf"] == "1d"] == [
        "2026-01-15T00:00:00Z"]
    assert missing.metrics["window"]["gaps"] == 1
    # пропуск последнего слота: искусственных корзин/partial нет
    df_last = df.iloc[:-1]
    v6, p6, _ = build_inputs(tmp_path / "drop_last", df=df_last)
    pr6 = iz.run_pass(iz.load_instrument(v6, p6, "BTC/USDT"),
                      publish_from=w_start)
    assert pr6.htf_partial == []
    assert pr6.closures["missing"] == 0 and pr6.closures["reset"] == 0
    assert pr.closures["w1"] == 1
    assert pr6.closures["w1"] == 1


# ------------------------------------ контроль №5: ≤14 примеров, детерминизм

def test_control5_shortage_blocks_and_determinism_and_png(tmp_path):
    v, p, _ = build_inputs(tmp_path)
    out1, out2 = tmp_path / "o1", tmp_path / "o2"
    rc1 = iz.main(["--manifest", str(v), "--profile", str(p),
                   "--symbols", "BTC", "--count", "15",
                   "--out", str(out1)])
    rc2 = iz.main(["--manifest", str(v), "--profile", str(p),
                   "--symbols", "BTC", "--count", "15",
                   "--out", str(out2)])
    assert rc1 == rc2 == iz.EXIT_NOT_READY
    assert (out1 / "events.json").read_bytes() == \
        (out2 / "events.json").read_bytes()
    md = (out1 / "review.md").read_text("utf-8")
    assert "BLOCKED" in md
    doc = json.loads((out1 / "events.json").read_text("utf-8"))
    assert doc["events"]
    for e in doc["events"]:
        assert e["symbol"] == "BTC/USDT" and e["tf"] == "4h"
        assert e["created_idx"] <= e["observed_idx"]
        assert e["cause_ids"] and all(e["cause_ids"])
        assert e["frame"]["bars"] >= 80
        assert e["frame"]["limits"] == [-0.5, e["frame"]["bars"] - 0.5]
        assert e["snapshot_ref"] in (out1 / "index.html").read_text("utf-8")
        assert (out1 / e["file"]).stat().st_size > 5000
        assert e["event_id"] and e["observed_at_utc"] and e["as_of_utc"]
        assert "created_idx" in e and "cause_ids" in e
        assert e["tick"] and e["tick_source"]
        assert "htf_quality" in e and "dr_break_mode" in e
    # рендер PNG: две панели, 80–120 H4, только причинные зоны
    inst = iz.load_instrument(v, p, "BTC/USDT")
    w_start = iz.parse_iso(json.loads(v.read_text("utf-8"))["window"]["start_utc"])
    pr = iz.run_pass(inst, publish_from=w_start)
    assert len(pr.h4) >= 10
    ce = iz.ChartEvent(event_id="ev-test", chart_kind="plain_dr",
                       side="LONG", idx=5, ts=pr.h4[5].open_ts + iz.TF4H,
                       window=(0, min(len(pr.h4) - 1, 99)), note="t",
                       payload={"range_id": "r1", "version": 1,
                                "dr_low": D("100"), "dr_high": D("103"),
                                "eq": D("101.5"),
                                "entry_allowed_from_utc": iz.iso(pr.h4[5].open_ts + iz.TF4H)})
    out_png = tmp_path / "chart.png"
    info = iz.render_chart(h4=pr.h4, event=ce, out_path=out_png,
                           window=ce.window, zones=[], symbol="BTC/USDT",
                           profile=inst["profile"], x2=None)
    assert out_png.exists() and out_png.stat().st_size > 5000
    assert info["bars"] == min(len(pr.h4), 100)
    assert 80 <= info["bars"] <= 120


# --------------------------- контроль №6: линейная работа и ≤1 шаг на роль

def test_control6_linear_work_once_per_role(tmp_path, monkeypatch):
    steps = {"per_bar": {}, "calls": 0}

    orig = ZE.ZoneLifecycleEngine.on_contact

    def spy(self, bar, *a, **kw):
        key = (self.zone.zone_id, bar.tf, bar.idx)
        steps["per_bar"][key] = steps["per_bar"].get(key, 0) + 1
        steps["calls"] += 1
        return orig(self, bar, *a, **kw)

    monkeypatch.setattr(ZE.ZoneLifecycleEngine, "on_contact", spy)
    for mult in (1, 2, 4):
        steps["per_bar"].clear()
        base = make_df(1500 * mult, seed=3.0)
        v, p, _ = build_inputs(tmp_path / f"s{mult}", df=base)
        inst = iz.load_instrument(v, p, "BTC/USDT")
        w_start = iz.parse_iso(
            json.loads(v.read_text("utf-8"))["window"]["start_utc"])
        pr = iz.run_pass(inst, publish_from=w_start)
        assert len(pr.h4) > 0
        assert pr.stats["slots"] == len(base)
        assert pr.stats["role_visits"] == sum(pr.updates_per_bar)
        # One previous-volume read and the bounded SMA deque, starting
        # after the first H4. Zero archive work is allowed.
        assert pr.stats["volume_reads"] == sum(
            min(n, pr.cfg.vol_sma_len) + 1 for n in range(1, len(pr.h4)))
        assert pr.stats["range_calls"] == len(pr.h4)
        assert pr.stats["active_len"] <= 2 * pr.cfg.zone_ttl
        # каждая активная роль обновляется не более 1 раза за закрытие H4
        assert max(steps["per_bar"].values()) == 1
        assert pr.max_updates_per_bar <= 64
        if mult >= 4:
            # после насыщения TTL (≥120 H4): работа на бар не растёт с
            # возрастом архива истёкших ролей
            ups = pr.updates_per_bar
            q1 = int(len(ups) * 0.5)
            q2 = int(len(ups) * 0.75)
            mid = sum(ups[q1:q2]) / max(1, q2 - q1)
            tail = sum(ups[q2:]) / max(1, len(ups) - q2)
            assert pr.archive_len > 0
            assert tail <= mid * 1.15 + 1e-9
        elif mult == 2:
            assert pr.archive_len > 0


# --------------------------------------------- benchmark (B08, §3.4)

def test_benchmark_fields_and_decimal_only_parity(tmp_path):
    v, p, _ = build_inputs(tmp_path)
    out = tmp_path / "out"
    rc = iz.main(["--manifest", str(v), "--profile", str(p),
                  "--benchmark", "BTC", "--repeat", "2", "--out", str(out)])
    assert rc == 0
    doc = json.loads((out / "benchmark.json").read_text("utf-8"))
    fixed = doc["fixed"]
    vis = json.loads(v.read_text("utf-8"))
    assert fixed["file_sha256"] == vis["datasets"][0]["file"]["sha256"]
    assert fixed["profile_hash"] == json.loads(
        p.read_text("utf-8"))["profile_hash"]
    assert doc["input_15m_rows"] == 1500      # строки [warmup.start, window.end)
    assert fixed["versions"]["python"] and fixed["versions"]["pandas"]
    assert fixed["cpu"]["logical_cores"] >= 1
    passes = doc["passes"]
    assert passes["repeat"] == 2 and len(passes["read_ms"]) == 2
    assert len(passes["warmup_ms"]) == 2 and len(passes["compute_ms"]) == 2
    assert passes["median_total_ms"] >= passes["median_compute_ms"]
    # общее время — медиана попарных сумм, не сумма медиан
    for t, r, w, c in zip(passes["total_ms"], passes["read_ms"],
                          passes["warmup_ms"], passes["compute_ms"]):
        assert abs(t - (r + w + c)) < 0.01
    assert doc["closures"]["h4"] > 0 and doc["closures"]["h1"] > 0
    assert doc["input_15m_rows"] > doc["closures"]["h4"]
    assert doc["memory"]["peak_bytes"] > 0 and doc["memory"]["method"]
    assert doc["parity"]["reference"] == "decimal"
    assert doc["parity"]["float64_implemented"] is False
    assert doc["parity"]["match"] is None
    assert doc["speedup_claim"] is None
    assert len(doc["feed_hash"]) == 64
    # тот же проход, что и графики: хеш ленты совпадает при повторе
    out2 = tmp_path / "out2"
    iz.main(["--manifest", str(v), "--profile", str(p),
             "--benchmark", "BTC", "--repeat", "1", "--out", str(out2)])
    doc2 = json.loads((out2 / "benchmark.json").read_text("utf-8"))
    assert doc2["feed_hash"] == doc["feed_hash"]
    assert doc2["events_by_kind"] == doc["events_by_kind"]
    charts = tmp_path / "charts"
    assert iz.main(["--manifest", str(v), "--profile", str(p), "--symbols", "BTC",
                    "--out", str(charts)]) == iz.EXIT_NOT_READY
    observed = json.loads((charts / "events.json").read_text("utf-8"))["instruments"]["BTC/USDT"]
    assert observed["feed_hash"] == doc["feed_hash"]
    assert observed["event_counts"] == doc["events_by_kind"]
    # без тика инструмент не читается (нет подмены tick=1, B16)
    prof = json.loads(p.read_text("utf-8"))
    for i in prof["instruments"]:
        i["tick_size"] = None
    p_bad = tmp_path / "p_bad.json"
    p_bad.write_text(json.dumps(prof), encoding="utf-8")
    with pytest.raises((ValueError, SystemExit)):
        iz.load_instrument(v, p_bad, "BTC/USDT")


def test_control5_causal_zones_at_T_no_future_fill():
    """Контроль №5: одновременно OB и FVG + 3-я близкая зона; в снимке на
    момент T — ровно причинные ID и глубины на T; позднее заполнение
    другой зоны не переносится в прошлое."""
    meta = {
        "z-ob": {"kind": "OB", "side": "LONG", "lo": D("100"),
                 "hi": D("102"), "created_idx": 10, "avail_idx": 10,
                 "avail_ts": "T10", "role_version": 1, "state": "ACTIVE",
                 "fill_history": [(12, "0.25", "TESTED", 1),
                                  (40, "0.90", "PARTIAL", 2)]},
        "z-fvg": {"kind": "FVG", "side": "LONG", "lo": D("101"),
                  "hi": D("103"), "created_idx": 11, "avail_idx": 11,
                  "avail_ts": "T11", "role_version": 1, "state": "ACTIVE",
                  "fill_history": [(13, "0.10", "TESTED", 1)]},
        "z-third": {"kind": "OB", "side": "LONG", "lo": D("100.5"),
                    "hi": D("101.5"), "created_idx": 12, "avail_idx": 12,
                    "avail_ts": "T12", "role_version": 1, "state": "ACTIVE",
                    "fill_history": [(20, "0.50", "TESTED", 1)]},
    }
    ev = {"kind": "coinciding_zones", "observed_idx": 30,
          "zones": [{"zone_id": "z-ob"}, {"zone_id": "z-fvg"}]}
    zones = iz.causal_zones_for_event(ev, meta, at_idx=30)
    assert [z["zone_id"] for z in zones] == ["z-ob", "z-fvg"]
    # глубина на T=30: 0.25 у OB; позднейшее 0.90 на 40 не перенесено
    assert zones[0]["fill_pct_at_T"] == "0.25"
    assert zones[0]["state"] == "TESTED"
    assert zones[1]["fill_pct_at_T"] == "0.10"
    assert "z-third" not in {z["zone_id"] for z in zones}
    assert iz.causal_zones_for_event(ev, meta, at_idx=45)[0][
        "fill_pct_at_T"] == "0.90"

def synthetic_market(n=120):
    """Deterministic 16-slot OHLC paths with jumps and quote-grid wicks."""
    import random
    randoms = random.Random(17)
    price = 4000
    rows = []
    for _ in range(n):
        opening = price + randoms.randint(-10, 10)
        price = opening + randoms.randint(-45, 45)
        for j in range(16):
            a = opening + (price - opening) * j // 16
            b = opening + (price - opening) * (j + 1) // 16
            rows.append((a/20, (max(a, b) + randoms.randint(1, 6))/20,
                         (min(a, b) - randoms.randint(1, 6))/20, b/20, 100+j))
    return pd.DataFrame(rows, columns=["open", "high", "low", "close", "volume"],
                        index=pd.date_range("2025-01-01", periods=len(rows), tz="UTC",
                                            freq="15min", name="open_time"))

def test_synthetic_run03_and_video_matrix(tmp_path):
    """Offline only. Exercise the actual feed, detectors and plotted geometry."""
    cache = tmp_path / "cache"
    base = synthetic_market(115)
    for sym in rz_in.VISUAL_SYMBOLS:
        write_dataset(cache, base, sym)
    inputs = tmp_path / "inputs"
    out = tmp_path / "run03"
    assert rz_in.main(["--cache-dir", str(cache), "--out-dir", str(inputs),
                       "--require-ready", "visual"]) == 0
    args = ["--manifest", str(inputs / "visual.json"),
            "--profile", str(inputs / "rz_t0.json")]
    normal = args + ["--out", str(out)]
    assert iz.main(normal + ["--benchmark", "BTC", "--repeat", "3"]) == 0
    assert iz.main(normal) == 0
    first = iz.load_json(out / "events.json")
    benchmark = iz.load_json(out / "benchmark.json")
    assert benchmark["feed_hash"] == first["instruments"]["BTC/USDT"]["feed_hash"]
    assert first["protocol"]["status"] == "PENDING_REVIEW"
    assert len(first["events"]) == 15
    assert len(set(iz.sha256_file(p) for p in out.glob("*.png"))) == 15
    assert len(list(out.iterdir())) == 19
    assert first["instruments"]["BTC/USDT"]["stats"]["overlap_comparisons"] > 0
    for record in first["events"]:
        chart = record["frame"]
        assert chart["centers"] == list(range(100))
        assert chart["limits"] == [-.5, 99.5]
        assert all(-.5 <= b["x"][0] < b["x"][1] <= chart["decision_x"]
                   for b in chart["bands"])
        if record["kind"] == "coinciding_zones":
            assert {z["zone_id"] for z in record["zones"]} == set(record["cause_ids"])
            for band in chart["bands"]:
                z = next(z for z in record["zones"] if z["zone_id"] == band["zone_id"])
                assert all(band[k] == z[k] for k in ("side", "lo", "hi", "fill_pct"))
        elif record["kind"] == "break_retest":
            assert [b["role_version"] for b in chart["bands"]] == [1, 2]
            assert record["prior_roles"][0]["side"] != record["zones"][0]["side"]
            assert chart["bands"][0]["x"][1] == chart["bands"][1]["x"][0]
        elif record["kind"] == "plain_dr":
            assert record["dr"]["left_low_id"] and record["dr"]["left_high_id"]
    assert iz.main(normal) == 0
    assert iz.load_json(out / "events.json") == first
    video = tmp_path / "run03_video"
    assert iz.main(args + ["--video-audit", "--symbols", "BTC",
                          "--out", str(video)]) == iz.EXIT_NOT_READY
    audit = iz.load_json(video / "events.json")
    assert audit["protocol"]["shortages"]
    assert {e["frame_tf"] for e in audit["events"]} == {"H1", "H4"}
    assert len({e["event_id"] for e in audit["events"]}) == 1
    assert len({e["as_of_utc"] for e in audit["events"]}) == 1
    assert iz.main(normal + ["--video-audit"]) == iz.EXIT_FATAL
    # One missing cell, keeping all 3 instruments and the actual M15 engine.
    sol = base.copy()
    sol.iloc[106*16:, :4] = [200, 201, 199, 200]
    write_dataset(cache, sol, "SOL/USDT")
    short_dir = tmp_path / "short_inputs"
    assert rz_in.main(["--cache-dir", str(cache), "--out-dir", str(short_dir),
                       "--require-ready", "visual"]) == 0
    partial = tmp_path / "short"
    shortage = ["--manifest", str(short_dir / "visual.json"),
                "--profile", str(short_dir / "rz_t0.json"), "--out", str(partial)]
    assert iz.main(shortage) == iz.EXIT_NOT_READY
    doc = iz.load_json(partial / "events.json")
    assert len(doc["events"]) == 14
    assert "SOL/USDT plain_dr 0/1 NO_PROVEN_EVENT" in doc["protocol"]["shortages"]
    assert first["instruments"]["BTC/USDT"]["feed_hash"] == doc["instruments"]["BTC/USDT"]["feed_hash"]


def test_inspector_blocks_mutations_before_flow(tmp_path, monkeypatch):
    v, p, _ = build_inputs(tmp_path)
    def forbidden(*args, **kwargs):
        pytest.fail("unverified input reached CloseFlow")
    monkeypatch.setattr(SC.CloseFlow, "on_slot", forbidden)
    for i, field in enumerate(("status", "file", "profile", "market", "window")):
        doc, profile = iz.load_json(v), iz.load_json(p)
        if field == "status":
            doc["status"] = "BLOCKED"
        elif field == "file":
            doc["datasets"][0]["file"]["sha256"] = "0" * 64
        elif field == "profile":
            profile["instruments"][0]["config"]["anchor_confirm"] = "on_bos"
        elif field == "market":
            doc["datasets"][0]["market_type"] = "spot"
        else:
            doc["window"]["start_utc"] = doc["window"]["end_utc"]
        va, pa = v.parent / "v2.json", v.parent / "p2.json"
        rz_in.atomic_write_json(va, doc)
        rz_in.atomic_write_json(pa, profile)
        for mode in (["--benchmark", "BTC"], ["--symbols", "BTC", "ETH", "SOL"]):
            assert iz.main(["--manifest", str(va), "--profile", str(pa),
                            "--out", str(tmp_path / f"out{i}"), *mode]) == iz.EXIT_FATAL
    read = rz_in.read_frame
    def tamper(path):
        data = read(path)
        sidecar = path.with_name(path.name + rz_in.MANIFEST_SUFFIX)
        sidecar.write_bytes(sidecar.read_bytes() + b" ")
        return data
    monkeypatch.setattr(rz_in, "read_frame", tamper)
    with pytest.raises(ValueError, match="RZ_SHA_MISMATCH_AFTER_READ"):
        iz.load_instrument(v, p, "BTC/USDT")


@pytest.mark.parametrize("engine,method", [
    (SC.RangeEngine, "on_bar"), (ZE.ZoneLifecycleEngine, "on_contact"),
    (SC.CandleVolumeEvaluator, "evaluate")])
def test_both_modes_propagate_actual_kernel_failure(tmp_path, monkeypatch, engine, method):
    v, p, _ = build_inputs(tmp_path)
    def fail(*args, **kwargs):
        raise RuntimeError("injected failure")
    monkeypatch.setattr(engine, method, fail)
    for mode in (["--benchmark", "BTC"], ["--symbols", "BTC"]):
        with pytest.raises(RuntimeError, match="injected failure"):
            iz.main(["--manifest", str(v), "--profile", str(p),
                     "--out", str(tmp_path / "out"), *mode])


def test_canonical_tape_exact_order_and_prefix(tmp_path):
    df = synthetic_market(115)
    v, p, _ = build_inputs(tmp_path / "all", df=df)
    inst = iz.load_instrument(v, p, "BTC/USDT")
    start = iz.parse_iso(inst["window"]["start_utc"])
    series = iz.run_pass(inst, publish_from=start)
    v2, p2, _ = build_inputs(tmp_path / "prefix", df=df.iloc[:100*16])
    prefix = iz.run_pass(iz.load_instrument(v2, p2, "BTC/USDT"), publish_from=start)
    assert len(series.tape) > len(prefix.tape) > 0
    assert prefix.tape == series.tape[:len(prefix.tape)]
    published = [json.loads(line)["event"] for line in prefix.tape if '"event":' in line]
    event = next(e for e in published if e["kind"] == "break_retest")
    z = event["zones"][0]
    for changed in (dict(event, event_id="tampered"), dict(event, reason="other"),
                    dict(event, tick="0.10"), dict(event, decision=None),
                    dict(event, zones=[dict(z, state="INVALID")]),
                    dict(event, zones=[dict(z, role_version=1)])):
        assert iz.tape_diff([event], [changed])
    assert iz.tape_diff(published, published[::-1])
