#!/usr/bin/env python
"""T0B инспектор (B01–B08, раздел 2.1–2.4): единый проход CloseFlow на H4.

Единственный локальный проход по закрытым M15-слотам — ``CloseFlow`` из
``market_structure/range_zones/scenarios.py`` (W1 → D1 → H4 → H1).
Рабочие события, DR, зоны и X-2 берутся строго с H4 через ядро:
RangeEngine, ZoneLifecycleEngine, detect_fvg/detect_ob, CandleVolumeEvaluator.
Никаких локальных копий торговой логики, констант тика и подмены режимов.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
import tracemalloc
import platform
import tempfile
from collections import Counter
from dataclasses import replace
from statistics import median
from html import escape
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from pathlib import Path
from typing import Optional

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import pandas as pd  # noqa: E402
import matplotlib  # noqa: E402
matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
from matplotlib.patches import Rectangle  # noqa: E402

from market_structure.range_zones import contracts as C  # noqa: E402
from market_structure.range_zones import time_gaps as TG  # noqa: E402
from scripts import rz_inputs as inputs
from market_structure.range_zones import scenarios as SC  # noqa: E402

SCHEMA_VERSION = 2
ALGORITHM_VERSION = "rz_closeflow_run03_v2"
TF15 = timedelta(minutes=15)
TF4H = timedelta(hours=4)
H4_N = 16

CHART_KINDS = ("plain_dr", "stretch_or_break", "coinciding_zones",
               "deviation_reclaim", "break_retest")
KIND_EXPECTED = {
    "plain_dr": "действующий H4 DR: обе стороны одной версии, без растяжения/слома/девиации в подтверждающем эпизоде",
    "stretch_or_break": "исходная гипотеза и перенос недостающего края / отмена / завершение: причина и старые границы",
    "coinciding_zones": "одновременно доступные пересекающиеся OB и FVG: оба ID и роли",
    "deviation_reclaim": "подтверждённый DEVIATION_RECLAIM зоны (исходная роль, не возврат DR)",
    "break_retest": "пробой, смена роли, более поздний первый контакт и закрытие реакции (метка на реакции)",
}
TARGET_CHARTS = 80
DEFAULT_CHARTS = 100
MAX_CHARTS = 120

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


def load_json(path: Path) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def atomic_write(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_bytes(payload)
    os.replace(tmp, path)


def iso(value: datetime) -> str:
    return C.as_utc(value).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(value: str) -> datetime:
    t = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    return t.astimezone(timezone.utc)


def rel_to(path: Path, root: Path) -> str:
    return os.path.relpath(Path(path).resolve(), Path(root).resolve()).replace("\\", "/")


def canon(obj) -> object:
    return C.to_canonical(obj)


def jsonable(o):
    """Канонизация без запрета float (для метрик времени)."""
    from enum import Enum
    if isinstance(o, Enum):
        return o.value
    if isinstance(o, D):
        return str(o)
    if isinstance(o, datetime):
        return iso(o)
    if isinstance(o, dict):
        return {str(k): jsonable(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [jsonable(x) for x in o]
    return o


def jdump(obj) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, default=str)


# --------------------------------------------------------- вход из профиля

def digest(obj):
    return hashlib.sha256(jdump(obj).encode()).hexdigest()


def code_hash():
    paths = [Path(__file__), Path(inputs.__file__),
             *sorted((ROOT / "market_structure/range_zones").glob("*.py"))]
    return digest({rel_to(p, ROOT): hashlib.sha256(
        p.read_bytes().replace(b"\\r\\n", b"\\n")).hexdigest() for p in paths})


def _unique(rows, symbol):
    found = [r for r in rows if r["symbol"] == symbol]
    if len(found) != 1 or found[0]["status"] != "READY":
        raise ValueError(f"RZ_NOT_READY: {symbol}")
    return found[0]


def load_instrument(manifest_path: Path, profile_path: Path, symbol: str) -> dict:
    before = tuple(map(sha256_file, (manifest_path, profile_path)))
    visual, profile = load_json(manifest_path), load_json(profile_path)
    fingerprint = digest({k: v for k, v in profile.items()
                          if k not in {"issues", "profile_hash"}})
    if (visual["status"] != "READY" or visual["symbols"] != list(inputs.VISUAL_SYMBOLS)
            or visual["schema_version"] != inputs.SCHEMA_VERSION
            or profile["schema_version"] != inputs.SCHEMA_VERSION
            or profile["algorithm_version"] != inputs.ALGORITHM_VERSION
            or not fingerprint == profile["profile_hash"] == visual["profile_hash"]):
        raise ValueError("RZ_INPUT_INTEGRITY")
    ds = _unique(visual["datasets"], symbol)
    prof = _unique(profile["instruments"], symbol)
    if any(ds[k] != prof[k] for k in
           ("path", "manifest_path", "exchange", "symbol", "market_type", "timeframe")):
        raise ValueError("RZ_PROFILE_MISMATCH")
    base = manifest_path.parent
    pq = base / ds["path"]
    mp = pq.with_name(pq.name + inputs.MANIFEST_SUFFIX)
    m = inputs.load_manifest(pq, [])
    if (not m or mp != base / ds["manifest_path"] or
            any(ds[k] != m[k] for k in ("symbol", "price_kind", "timeframe",
                "exchange", "market_type", "source", "range", "as_of_utc", "gaps")) or
            any(ds["file"][k] != m["file"][k] for k in ("sha256", "bytes"))):
        raise ValueError("RZ_SIDECAR_MISMATCH")
    start = inputs.parse_iso(visual["warmup"]["start_utc"])
    ws = inputs.parse_iso(visual["window"]["start_utc"])
    end = inputs.parse_iso(visual["window"]["end_utc"])
    if (ws != inputs.parse_iso(visual["warmup"]["end_utc"])
            or ws - start != TF15 * inputs.WARMUP_BARS_REQUIRED
            or visual["warmup"]["bars"] != inputs.WARMUP_BARS_REQUIRED or ws >= end):
        raise ValueError("RZ_WARMUP_SHORT")
    df = inputs.checked_frame(dict(path=pq, manifest=m,
                              sidecar_sha256=ds["sidecar_sha256"]), symbol,
                              start=start, end=end)
    df = df.loc[(df.index >= start) & (df.index < end)]
    warm = df.loc[df.index < ws]
    if len(warm) != inputs.WARMUP_BARS_REQUIRED or ws not in df.index:
        raise ValueError("RZ_WARMUP_SHORT")
    issues, intervals, volume = [], (), None
    info = visual.get("instrument_spec")
    if info:
        if info["path"]:
            path = base / info["path"]
            raw = path.read_bytes()
            if hashlib.sha256(raw).hexdigest() != info["sha256"]:
                raise ValueError("RZ_SPEC_MISMATCH")
            spec, root = json.loads(raw), path.parent
        else:
            spec, root = info["inline"], base / info["base"]
            if digest(spec) != info["sha256"]:
                raise ValueError("RZ_SPEC_MISMATCH")
        mapping, issues = inputs.load_instrument_spec(spec, root)
        entry = mapping.get(("binance", "swap", symbol, "15m"))
        if not entry or not entry["ok"] or entry["row"]["source"] != m["source"]:
            raise ValueError("RZ_SPEC_INVALID")
        volume = inputs._covered_volume(entry["volume"], start, end)
        intervals = entry["intervals"]
        if (prof["estimated"] or prof["tick_source"] != "confirmed_spec"
                or prof["tick_intervals"] != inputs.active_intervals(intervals, start, end)
                or not inputs.check_tick_intervals(df, intervals, warmup_start=start,
                                                    window_end=end, path=pq, issues=issues)):
            raise ValueError("RZ_INTERVALS_MISMATCH")
        tick = inputs.tick_at(intervals, ws)
    else:
        tick, prefix = inputs.derive_tick(df, warm, start, ws, pq, issues)
        if (not prof["estimated"] or prof["tick_source"] != "warmup_min_delta"
                or not tick or prefix != prof["warmup_prefix"] or prof["tick_intervals"]):
            raise ValueError("RZ_ESTIMATED_MISMATCH")
    kind, unit, _ = inputs.volume_kind_of(m, volume)
    if (not tick or str(tick) != prof["tick_size"] or kind != prof["volume_kind"]
            or ds["volume"]["unit"] != unit or m["source"] not in inputs.TRADING_SOURCES
            or ds["volume"]["shares"] != prof["volume_shares"]
            or unit != prof["volume_unit"] or ds["volume"]["kind"] != kind
            or any(prof[k] != ds["step"][k] for k in ds["step"])
            or prof["volume_shares"] != inputs.volume_shares(df, interval=(ws, end))):
        raise ValueError("RZ_META_MISMATCH")
    fields = prof["config"].copy()
    for k, v in fields.items():
        if isinstance(v, list):
            fields[k] = tuple(v)
        elif isinstance(v, str) and v[:1].isdigit() and k != "context_tf":
            try:
                fields[k] = D(v)
            except ArithmeticError:
                pass
    cfg = C.RangeZoneConfig(**fields)
    if (canon(cfg) != prof["config"] or cfg.tick_size != tick or cfg.volume_kind != kind
            or before != tuple(map(sha256_file, (manifest_path, profile_path)))):
        raise ValueError("RZ_CONFIG_MISMATCH")
    # The warm-up state sees the first historical tick, never the final one.
    if intervals:
        cfg = replace(cfg, tick_size=inputs.tick_at(intervals, start))
    return dict(symbol=symbol, dataset=ds, profile=prof, file_path=pq,
                manifest_sha256=before[0], profile_hash=fingerprint, tick=tick,
                tick_source=prof["tick_source"], tick_estimated=prof["estimated"],
                tick_effective_from=prof["tick_effective_from"],
                seg_sha256=ds["file"]["sha256"], cfg=cfg,
                segment_id=C.record_id(symbol, start), config_hash=C.record_id(cfg),
                window=visual["window"], warmup=visual["warmup"], intervals=intervals,
                slots=read_slots(pq, start, end, frame=df))


def read_slots(path: Path, start: datetime, end: datetime, *, frame=None):
    df = inputs.read_frame(path) if frame is None else frame
    grid = pd.date_range(start, end, inclusive="left", freq="15min")
    out = []
    for ts, o, h, l, c, v in df.reindex(grid).itertuples(name=None):
        t = ts.to_pydatetime()
        slot = None if pd.isna(o) else TG.Slot15(
            open_ts=t, o=D(str(o)), h=D(str(h)), l=D(str(l)), c=D(str(c)),
            v=None if pd.isna(v) else D(str(v)))
        out.append((slot, t + TF15))
    return out


# ----------------------------------------------------------- проход H4

@dataclass
class PassResult:
    symbol: str
    cfg: object
    events: list = field(default_factory=list)
    h4: list = field(default_factory=list)
    h4_times: list = field(default_factory=list)
    h4_atr: list = field(default_factory=list)
    x2: dict = field(default_factory=dict)
    closures: dict = field(default_factory=lambda: {
        "h1": 0, "h4": 0, "d1": 0, "w1": 0,
        "full": 0, "partial": 0, "missing": 0, "reset": 0})
    htf_partial: list = field(default_factory=list)
    zone_steps: int = 0
    archive_len: int = 0
    max_updates_per_bar: int = 0
    updates_per_bar: list = field(default_factory=list)
    last_htf: dict = field(default_factory=dict)
    tick: str = ""
    tick_source: str = ""
    tape: list = field(default_factory=list)
    first_h4_idx: Optional[int] = None
    last_h4_idx: Optional[int] = None


    h1: list = field(default_factory=list)
    metrics: dict = field(default_factory=dict)
    stats: dict = field(default_factory=dict)
    timings: dict = field(default_factory=dict)


def run_pass(inst: dict, *, publish_from: datetime, video=False) -> PassResult:
    """The inspector observes a single CloseFlow. It never generates facts."""
    pr = PassResult(inst["symbol"], inst["cfg"])
    pr.metrics = {"warmup": Counter(), "window": Counter()}
    flow = SC.CloseFlow(inst["cfg"], symbol=pr.symbol, segment_id=inst["segment_id"],
                        video=video)
    start = parse_iso(inst["warmup"]["start_utc"])
    end = parse_iso(inst["window"]["end_utc"])
    t0 = time.perf_counter()
    latest_roles, latest_dr = {}, {}
    boundary = None
    for slot, T in inst["slots"]:
        publish = publish_from < T <= end
        if publish and boundary is None:
            boundary = time.perf_counter()
        m = pr.metrics["window" if publish else "warmup"]
        m["slots"] += 1
        m["rows" if slot else "gaps"] += 1
        tick = (inputs.tick_at(inst["intervals"], T) if inst["intervals"]
                else inst["tick"])
        if tick is None and T == end:
            # Last closure is observable, a new order at the exclusive end isn't.
            tick = inputs.tick_at(inst["intervals"], T - TF15)
        previous = flow.stats.get("role_visits", 0)
        result = flow.on_slot(T, slot, tick=tick)
        closes = []
        for cl in result.closures:
            tf = cl.tf.value
            key = {"1h": "h1", "4h": "h4", "1d": "d1", "1w": "w1"}[tf]
            if T - C.duration(cl.tf) < start:
                m["cropped"] += 1
                continue
            quality = cl.quality.lower()
            m[key + "_" + quality] += 1
            pr.closures[quality] += 1
            if cl.bar:
                m[key] += 1
                pr.closures[key] += 1
                if cl.tf is C.TF.H4:
                    pr.h4.append(cl.bar)
                    pr.h4_times.append(T)
                elif cl.tf is C.TF.H1:
                    pr.h1.append(cl.bar)
                if quality == "partial":
                    pr.htf_partial.append(dict(tf=tf, partial=True, start_utc=iso(cl.bar.open_ts)))
            if cl.tf in (C.TF.D1, C.TF.W1):
                pr.last_htf[tf] = dict(quality=cl.quality, close=iso(T))
            closes.append({"tf": tf, "quality": cl.quality, "bar": canon(cl.bar)})
        pr.updates_per_bar.append(flow.stats.get("role_visits", 0) - previous)
        # Canonical emission order includes non-chart events and warm-up.
        if closes or not slot:
            pr.tape.append(jdump(dict(seq=len(pr.tape), utc=iso(T),
                                      closures=closes, gap=slot is None, tick=str(tick))))
        for event in result.events:
            e = dict(event.as_dict(), tick_source=inst["tick_source"],
                     htf_quality=dict(pr.last_htf), dr_break_mode=inst["cfg"].dr_break_mode)
            e["x2"] = dict(e.get("x2") or {"reason": "UNAVAILABLE"}, side=e.get("side"))
            # Forward-only index, each wire record is a fresh JSON snapshot.
            prior = []
            for z in e.get("zones", ()):
                key, version = (e["segment_id"], z["zone_id"]), z["role_version"]
                latest_roles[key, version] = dict(z, x2=e["x2"])
                previous_role = latest_roles.get((key, version-1))
                if previous_role:
                    z["break_utc"] = previous_role.get("break_utc")
                    z["break_idx"] = previous_role.get("break_idx")
                    prior.append(dict(previous_role, valid_to_utc=z["avail_ts"]))
            if prior:
                e["prior_roles"] = prior
            dr = e.get("dr") or {}
            if dr.get("range_id"):
                key = (e["segment_id"], dr["range_id"])
                earlier = latest_dr.get(key)
                if earlier and (earlier.get("version"), earlier.get("state")) != (
                        dr.get("version"), dr.get("state")):
                    e["dr_before"] = dict(earlier, valid_to_utc=iso(T))
                dr["avail_ts"] = (earlier["avail_ts"] if earlier and
                                  earlier["version"] == dr["version"] and
                                  earlier["state"] == dr["state"] else iso(T))
                latest_dr[key] = dr.copy()
                if dr.get("state") == "ACTIVE" and dr.get("tf") == "4h":
                    right = inst["cfg"].fractal_lr[1]
                    for edge in ("low", "high"):
                        idx = dr.get(edge + "_idx")
                        if idx is not None:
                            utc = C.utc(1970, 1, 1) + idx * TF4H
                            dr[edge + "_open_utc"] = iso(utc)
                            if inst["cfg"].anchor_confirm == "both_pivots":
                                dr[edge + "_confirmed_utc"] = iso(utc + TF4H * (right + 1))
            e["tick_estimated"] = inst["tick_estimated"]
            e["tick_effective_from"] = next((iso(a) for a, b, _, _ in inst["intervals"]
                                             if a <= T < b), inst["tick_effective_from"])
            if (not e.get("event_id") or not e.get("cause_ids")
                    or not all(e["cause_ids"]) or event.available_utc != T):
                raise ValueError("RZ_EVENT_ID_OR_TIME")
            pr.tape.append(jdump(dict(seq=len(pr.tape), utc=iso(T), event=e)))
            m["events"] += 1
            if publish:
                pr.events.append(e)
    t1 = time.perf_counter()
    boundary = boundary if boundary is not None else t1
    pr.timings = dict(warmup_ms=(boundary - t0) * 1000, compute_ms=(t1 - boundary) * 1000)
    pr.stats = dict(flow.stats)
    pr.zone_steps = pr.stats.get("role_visits", 0)
    pr.archive_len = pr.stats.get("archive_len", 0)
    pr.max_updates_per_bar = max(pr.updates_per_bar, default=0)
    return pr


# --------------------------------------------------------------- выборка

@dataclass(frozen=True)
class ChartEvent:
    event_id: str
    chart_kind: str
    side: str
    idx: int
    ts: datetime
    window: tuple
    note: str = ""
    payload: dict = field(default_factory=dict)
    extra: dict = field(default_factory=dict)


def window_of(idx: int, n: int, *, back: int = 50) -> tuple:
    lo = max(0, idx - back)
    return (lo, lo + n)


def causal_zones_for_event(ev: dict, zone_meta: dict,
                           at_idx: Optional[int] = None) -> list:
    """Причинные зоны события на момент T (без переноса будущего).

    Для coinciding_zones — ровно обе указанные зоны; для остальных — одна
    zone_id. Сторонние/близкие зоны не добавляются; состояние и глубина
    берутся из истории до at_idx включительно (позднейшие обновления не
    переносятся в прошлый снимок)."""
    t = ev.get("observed_idx") if at_idx is None else at_idx
    ids = []
    if ev.get("kind") == "coinciding_zones":
        ids = [z["zone_id"] for z in ev.get("zones", [])]
    elif ev.get("zone_id"):
        ids = [ev["zone_id"]]
    out = []
    for zid in ids:
        meta = zone_meta.get(zid)
        if meta is None:
            # зона из другого прохода/символа: берём из payload события
            for z in ev.get("zones", []):
                if z["zone_id"] == zid:
                    out.append(dict(z))
                    break
            continue
        hist = [h for h in meta.get("fill_history", []) if h[0] <= t]
        state = hist[-1][2] if hist else meta.get("state", "ACTIVE")
        fill = hist[-1][1] if hist else None
        out.append({
            "zone_id": zid, "kind": meta["kind"], "side": meta["side"],
            "lo": meta["lo"], "hi": meta["hi"],
            "created_idx": meta["created_idx"],
            "avail_idx": meta["avail_idx"], "avail_ts": meta["avail_ts"],
            "role_version": meta.get("role_version", 1),
            "state": state, "fill_pct_at_T": fill,
        })
    return out


def _window(p, n):
    left = max(0, min(p - 50, n - DEFAULT_CHARTS))
    return left, min(left + DEFAULT_CHARTS, n) - 1


def build_chart_events(pr: PassResult) -> list:
    at_close = {t: i for i, t in enumerate(pr.h4_times)}
    result = []
    for e in pr.events:
        if e["kind"] not in CHART_KINDS or e["tf"] not in ("H4", "4h"):
            continue
        t = parse_iso(e["as_of_utc"])
        if (t not in at_close or not e["event_id"] or not e["cause_ids"]
                or not all(e["cause_ids"])):
            raise ValueError("RZ_BAD_CHART_CAUSE")
        if e["kind"] == "break_retest":
            z, = e["zones"]
            if not (z.get("break_utc") and z.get("contact_utc") and z.get("reaction_utc")
                    and z["role_version"] > 1 and _utc(z["break_utc"]) <
                    _utc(z["contact_utc"]) <= _utc(z["reaction_utc"]) <= t):
                continue
        if e["kind"] == "coinciding_zones":
            if len(e["zones"]) != 2:
                continue
            a, b = e["zones"]
            if ({a["zone_kind"], b["zone_kind"]} != {"OB", "FVG"}
                    or a["zone_id"] == b["zone_id"]
                    or max(D(a["lo"]), D(b["lo"])) > min(D(a["hi"]), D(b["hi"]))
                    or any(z["role_version"] != 1 or _utc(z["avail_ts"]) > t for z in (a,b))):
                continue
        if e["kind"] == "plain_dr":
            dr = e.get("dr") or {}
            if (not all(dr.get(k) for k in ("range_id", "left_low_id", "left_high_id"))
                    or dr["state"] != "ACTIVE"):
                continue
        p = at_close[t]
        result.append(ChartEvent(e["event_id"], e["kind"], e["side"], p, t,
                                 _window(p, len(pr.h4)), e.get("reason", ""), e))
    return result


def _episode(item):
    e = item.payload
    dr = e.get("dr") or {}
    zones = e.get("zones") or []
    return (e.get("symbol"), item.chart_kind, dr.get("range_id"), dr.get("version"),
            tuple(sorted((z["zone_id"], z.get("role_version"), z.get("test_no"))
                         for z in zones)), e.get("test_no"),
            tuple(e.get("cause_ids") or [item.event_id]))


def select_charts(events: list, n_bars: int, warmup_end_idx: int,
                  per_kind_needed: int) -> tuple:
    chosen, shortages = [], []
    seen = set()
    ordered = sorted(events, key=lambda e: (e.ts, e.event_id))
    for kind in CHART_KINDS:
        n = 0
        for item in ordered:
            if item.chart_kind != kind or item.idx < warmup_end_idx:
                continue
            if not item.event_id or _episode(item) in seen:
                continue
            seen.add(_episode(item))
            chosen.append(item)
            n += 1
            if n == per_kind_needed:
                break
        if n < per_kind_needed:
            shortages.append(f"{kind} {n}/{per_kind_needed} NO_PROVEN_EVENT")
    if n_bars < TARGET_CHARTS:
        shortages.append(f"INSUFFICIENT_CONTEXT {n_bars}/{TARGET_CHARTS}")
    return chosen, shortages


def _utc(t):
    return t if isinstance(t, datetime) else parse_iso(t)


def _first(obj, *names):
    return next((obj[name] for name in names if obj.get(name) is not None), None)


def render_chart(*, h4: list, event: ChartEvent, out_path: Path,
                 window: tuple, zones: list, symbol: str, profile: dict, x2,
                 step=TF4H) -> dict:
    """Render from an immutable snapshot. UTC coordinates include missing slots."""
    left, right = window
    bars = h4[left:right + 1]
    if not event.event_id:
        raise ValueError("RZ_EVENT_ID")
    if not TARGET_CHARTS <= len(bars) <= MAX_CHARTS:
        raise ValueError("RZ_FRAME_SIZE")
    start = bars[0].open_ts
    pos = lambda t: (_utc(t) - start) / step
    centers = [pos(b.open_ts) for b in bars]
    if centers[0] != 0 or any(b - a < 1 for a, b in zip(centers, centers[1:])):
        raise ValueError("RZ_FRAME_GEOMETRY")
    xmin, xmax = -0.5, centers[-1] + 0.5
    x_t = pos(event.ts) - 0.5
    if not xmin <= x_t <= xmax:
        raise ValueError("RZ_FRAME_TIME")
    payload = event.payload
    keys = [(z.get("zone_id"), z.get("role_version"))
            for z in [*payload.get("prior_roles", ()), *zones]]
    if any(not key for key, _ in keys) or len(set(keys)) != len(keys):
        raise ValueError("RZ_ZONE_ID")
    entry = payload.get("entry_allowed_from_utc")
    if entry and _utc(entry) < event.ts:
        raise ValueError("RZ_ENTRY_BEFORE_DECISION")
    fig, (ax, vol) = plt.subplots(2, 1, figsize=(15, 9.5), sharex=True,
                                  gridspec_kw={"height_ratios": [4, 1]})
    fig.subplots_adjust(left=.065, right=.975, top=.89, bottom=.30, hspace=.06)
    navy, blue, amber = "#183451", "#1761ad", "#a6560f"
    fig.suptitle(f"{symbol}  /  {'H4' if step == TF4H else 'H1'}    "
                 f"{event.chart_kind}    {event.side}", x=.066, y=.97,
                 ha="left", fontsize=18, weight="bold", color=navy)
    fig.text(.066, .916, f"T   {iso(event.ts)}     |     {event.event_id}",
             family="monospace", color=navy)
    for pane in (ax, vol):
        pane.grid(axis="y", color="#dae2eb", lw=.55)
        pane.set_axisbelow(True)
        pane.set_xlim(xmin, xmax)
        pane.spines[["right", "top"]].set_visible(False)
        pane.axvspan(x_t, xmax, color="#e8edf4", zorder=-1)
        pane.axvline(x_t, color=navy, lw=1.6, ymax=.83 if pane is ax else 1.)
        for a, b in zip(centers, centers[1:]):
            if b - a > 1:
                pane.axvspan(a + .5, b - .5, color="#ffe1c6", zorder=0)
    for x, b in zip(centers, bars):
        color = "#137870" if b.c >= b.o else "#bf4856"
        ax.vlines(x, float(b.l), float(b.h), color=color, lw=.9)
        if b.o == b.c:
            ax.hlines(float(b.c), x - .31, x + .31, color=color)
        else:
            ax.add_patch(Rectangle((x - .31, float(min(b.o, b.c))), .62,
                                   float(abs(b.c - b.o)), color=color))
        if b.v is not None:
            vol.bar(x, float(b.v), width=.64, color=color, alpha=.8)
    vol.set_ylabel("Volume")
    ax.set_ylabel("USDT")
    ticks = [round((len(bars)-1)*i/6) for i in range(7)]
    vol.set_xticks([centers[i] for i in ticks],
                   [bars[i].open_ts.strftime("%d %b %H:%M") for i in ticks], fontsize=9)
    dr = payload.get("dr") or payload
    low, high, mid = (_first(dr, *keys) for keys in
                      (("low", "dr_low", "D"), ("high", "dr_high", "U"), ("eq", "mid", "M")))
    rows, marks, ranges, objects = [], {}, [], []
    def mark(label, ts, color=blue):
        if not ts:
            return
        x = pos(ts) - .5
        if xmin <= x <= xmax:
            column = marks.setdefault(x, [])
            if label not in [item[0] for item in column]:
                column.append((label, color))
    def interval(obj):
        first = _first(obj, "avail_ts", "available_utc", "valid_from_utc", "active_utc")
        last = _first(obj, "valid_to_utc", "end_utc", "invalidated_utc")
        return max(xmin, pos(first or event.ts) - .5), min(x_t, pos(last or event.ts) - .5)
    earlier = payload.get("dr_before") or {}
    if earlier.get("low") is not None and earlier.get("high") is not None:
        a, b = interval(earlier)
        rows.append(f"Prior DR v{earlier.get('version')}   D {earlier['low']}   M {earlier.get('eq')}   "
                    f"U {earlier['high']}   {earlier.get('state')}   until {earlier['valid_to_utc']}")
        if a < b:
            for price in (earlier["low"], earlier.get("eq"), earlier["high"]):
                if price is not None:
                    ax.hlines(float(price), a, b, color=amber, lw=1.6, ls="--")
    if low is not None and high is not None:
        a, b = interval(dr)
        mark("V", dr.get("avail_ts"))
        mark("A", dr.get("anchor_ref_ts"))
        if dr.get("low_open_utc") and dr.get("high_open_utc"):
            for edge in ("low", "high"):
                mark("A", dr[edge + "_open_utc"])
                mark("P", dr.get(edge + "_confirmed_utc"))
                rows.append(f"{edge}   {dr[edge + '_open_utc']}   "
                            f"pivot {dr.get(edge + '_confirmed_utc') or 'not required'}")
        if mid is None:
            mid = (D(str(low)) + D(str(high))) / 2
        for price in (low, mid, high):
            if a < b:
                ax.hlines(float(price), a, b, color=blue, ls="--", lw=1.1)
            elif xmin <= a <= xmax:
                ax.plot(a, float(price), marker="D", color=blue, ms=4)
        rows.append(f"DR v{dr.get('version')}   D {low}   M {mid}   U {high}    "
                    f"{dr.get('state', '')}    {dr.get('range_id', '')}")
    for z in [*payload.get("prior_roles", ()), *zones]:
        zid, version = z["zone_id"], z.get("role_version")
        a, b = interval(z)
        color = blue if z.get("side") == "LONG" else amber
        lo, hi = float(z["lo"]), float(z["hi"])
        if a < b:
            rect = Rectangle((a, lo), b-a, hi-lo, facecolor=color,
                             edgecolor=color, alpha=.16)
            ax.add_patch(rect)
            objects.append(rect)
            ranges.append(dict(zone_id=zid, role_version=version, x=[a,b], lo=z["lo"],
                               hi=z["hi"], fill_pct=z.get("fill_pct"), side=z.get("side")))
        elif xmin <= a == b <= xmax:
            ax.vlines(a, lo, hi, color=color, lw=3)
        short = zid[:10]
        role = _first(z, "zone_kind", "kind")
        first = _first(z, "avail_ts", "available_utc", "valid_from_utc")
        rows.append(f"{short}  {role} v{version}  {z.get('side')}  {lo:g}–{hi:g}  "
                    f"fill {z.get('fill_pct')}  anchor {z.get('anchor_ref_ts')}  visible {first}")
        labels = []
        for label, keys in [("A", ("anchor_ref_ts",)), ("V", ("avail_ts", "available_utc")),
                            ("B", ("break_utc", "break_ts")),
                            ("C", ("first_contact_utc", "contact_utc")),
                            ("R", ("reaction_utc", "reaction_ts"))]:
            ts = _first(z, *keys)
            if ts:
                mark(label, ts, color)
                if label in "BCR":
                    labels.append(f"{label} {ts}")
        if labels:
            rows.append(short + "     " + "     ".join(labels))
    mark("T", event.ts, navy)
    if x2:
        mark("X", event.ts, navy)
    if entry:
        mark("E", entry, "#217544")
    # Reserve a marker strip so no glyph covers a candlestick.
    floor, ceiling = ax.get_ylim()
    ax.set_ylim(floor, ceiling + (ceiling-floor)*.24)
    for x, labels in marks.items():
        ax.axvline(x, color=labels[0][1], lw=.65, ls=":", ymax=.83)
        ax.text(x, .985, "\n".join(a for a, _ in labels), ha="center", va="top",
                transform=ax.get_xaxis_transform(), fontsize=7, color=navy,
                bbox=dict(boxstyle="square,pad=.1", fc="white", ec="none"))
    decision = (f"E  {entry}   price {payload.get('entry_price') or (payload.get('plan') or {}).get('entry')}"
                if entry else f"No entry   {payload.get('reason') or event.note or 'NO_ADMISSION'}")
    signals = [name for name, val in (x2 or {}).items() if val is True]
    x2_label = ", ".join(signals) or (x2 or {}).get("reason", "none")
    rows += [f"X-2   {event.side}   {x2_label}", decision]
    fig.text(.066, .239, "UTC   |   A anchor   P pivot   V visible   B break   C contact   R reaction   "
             "T observed   X X-2   E eligible   |   Grey = after T   ·   Tan = gap",
             color=navy, weight="bold", fontsize=9)
    spacing = min(.024, .193 / max(1, len(rows)-1))
    for i, row in enumerate(rows):
        fig.text(.066, .211 - i*spacing, row[:163], family="monospace", fontsize=8.5, color=navy)
    try:
        if (tuple(ax.get_xlim()) != (xmin, xmax)
                or any(r.get_x() < xmin or r.get_x()+r.get_width() > xmax for r in objects)):
            raise ValueError("RZ_PLOT_SCALE")
        out_path.parent.mkdir(parents=True, exist_ok=True)
        fig.savefig(out_path, dpi=110)
    finally:
        plt.close(fig)
    return jsonable(dict(bars=len(bars), centers=centers, limits=[xmin,xmax],
                         decision_x=x_t, bands=ranges, candles=canon(bars),
                         post_T_from=iso(event.ts), row_labels=rows))


REVIEW_STATUS = "PENDING_REVIEW"


def build_review_md(charts: list, *, status: str = REVIEW_STATUS) -> bytes:
    lines = [
        "# T0B · лист ручной визуальной приёмки",
        "",
        f"Статус: **{status}**",
        "",
        "Поля «проверил», «дата», «решение» заполняются вручную.",
        "",
        "| файл | ожидалось | видно | расхождение | проверил | дата | решение |",
        "|---|---|---|---|---|---|---|",
    ]
    for c in charts:
        exp = KIND_EXPECTED.get(c["kind"], "") if c["kind"] in KIND_EXPECTED \
            else "—"
        lines.append(f"| {c['file']} | {exp} | | | | | |")
    return ("\n".join(lines) + "\n").encode("utf-8")


def build_index_html(charts: list, protocol: dict) -> bytes:
    rows = []
    for i, row in enumerate(charts):
        image = escape(row["file"])
        rows.append(f'<tr id="frame-{i}"><td><a href="{image}">{image}</a></td>'
                    f'<td>{escape(row["symbol"])}</td><td>{escape(row["kind"])}</td>'
                    f'<td><a href="events.json#/events/{i}">{escape(row["event_id"])}</a></td></tr>')
    body = f"""<!doctype html><html lang="ru"><meta charset="utf-8">
<title>Range Zones · Протокол просмотра</title>
<style>body{{font:16px system-ui;color:#173550;margin:3em}}td,th{{padding:.6em;text-align:left}}
tr:nth-child(odd){{background:#eef4f9}}a{{color:#145a99;overflow-wrap:anywhere}}</style>
<h1>Range Zones · Протокол просмотра</h1>
<p>{escape(protocol["status"])} · {escape(protocol["window_start"])} — {escape(protocol["window_end"])}</p>
<p><a href="review.md">Лист проверки</a> · <a href="events.json">Все снимки</a></p>
<ul>{''.join('<li>'+escape(s)+'</li>' for s in protocol["shortages"])}</ul>
<table><tr><th>График</th><th>Пара</th><th>Событие</th><th>Снимок</th></tr>
{''.join(rows)}</table></html>"""
    return body.encode()


def _publish(stage, out):
    """Reject mixed, stale or overwritten artifacts before committing any files."""
    outputs = {f.name for f in stage.iterdir()}
    previous = {f.name for f in out.iterdir()} if out.exists() else set()
    if previous - outputs - {"benchmark.json"}:
        return EXIT_CONFLICT
    for name in outputs & previous:
        if not (out / name).is_file() or sha256_file(stage / name) != sha256_file(out / name):
            return EXIT_CONFLICT
    out.mkdir(parents=True, exist_ok=True)
    for name in sorted(outputs - previous):
        os.replace(stage / name, out / name)
    return EXIT_OK


def _hash_tape(pr):
    h = hashlib.sha256()
    for line in pr.tape:
        h.update(line.encode())
        h.update(b"\n")
    return h.hexdigest()


def _video_cases(pr):
    result = {}
    for e in pr.events:
        kind = e["kind"]
        if kind in {"no_rebalance", "missing_contact", "midpoint", "cancel"}:
            result.setdefault(kind, e)
        if kind == "candidate" and e.get("entry_allowed_from_utc"):
            midpoint = (e.get("dr") or {}).get("eq")
            price = e.get("entry_price")
            if price and midpoint:
                if e["side"] == "LONG" and D(price) < D(midpoint):
                    result.setdefault("discount", e)
                elif e["side"] == "SHORT" and D(price) > D(midpoint):
                    result.setdefault("premium", e)
    return result


def _video_frame(pr, e):
    import bisect
    t = parse_iso(e["as_of_utc"])
    h4_times = [bar.open_ts + TF4H for bar in pr.h4]
    h1_times = [bar.open_ts + C.duration(C.TF.H1) for bar in pr.h1]
    # Frame selection uses the last fully known candle. If T falls within
    # the next H4, render that candle as right-hand history, never in the facts.
    for bars, times, duration in [(pr.h4, h4_times, TF4H), (pr.h1, h1_times, TF4H / 4)]:
        p = bisect.bisect_right(times, t) - 1
        if p < 0 or len(bars) < TARGET_CHARTS:
            continue
        yield bars, duration, ChartEvent(e["event_id"], e["kind"], e["side"], p,
                                         t, _window(p, len(bars)), e["reason"], e)


def run_charts(manifest_path: Path, profile_path: Path, symbols: list,
               count: int, out_dir: Path, *, video_audit=False) -> int:
    visual = load_json(manifest_path)
    start = parse_iso(visual["window"]["start_utc"])
    end = parse_iso(visual["window"]["end_utc"])
    shortages = []
    if len(set(symbols)) != len(symbols) or not set(symbols) <= set(inputs.VISUAL_SYMBOLS):
        return EXIT_NOT_READY
    if video_audit and (out_dir.name != "run03_video" or "run03" in out_dir.resolve().parts
                        or (out_dir / "benchmark.json").exists()):
        raise ValueError("RZ_VIDEO_SEPARATE_DIRECTORY")
    if not video_audit and (count != 15 or set(symbols) != set(inputs.VISUAL_SYMBOLS)):
        shortages.append("RZ_EXPECTED_BTC_ETH_SOL_15")
    protocol = dict(window_start=iso(start), window_end=iso(end), shortages=shortages)
    doc = dict(schema_version=SCHEMA_VERSION, algorithm_version=ALGORITHM_VERSION,
               mode="video" if video_audit else "run03",
               code_sha256=code_hash(), manifest_sha256=sha256_file(manifest_path),
               profile_sha256=sha256_file(profile_path), profile_hash=visual["profile_hash"],
               window=visual["window"], warmup=visual["warmup"],
               publication="start < close_utc <= end, including bars opened in warmup",
               instruments={}, events=[], protocol=protocol)
    benchmark_path = out_dir / "benchmark.json"
    charts, cases = [], {}
    out_dir.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out_dir.parent) as tmp:
        stage = Path(tmp)
        for symbol in symbols:
            inst = load_instrument(manifest_path, profile_path, symbol)
            if inst["manifest_sha256"] != doc["manifest_sha256"]:
                raise ValueError("RZ_SOURCE_CHANGED")
            pr = run_pass(inst, publish_from=start, video=video_audit)
            feed = _hash_tape(pr)
            doc["instruments"][symbol] = dict(file_sha256=inst["seg_sha256"],
                feed_hash=feed, metrics=pr.metrics, stats=pr.stats,
                event_counts=Counter(e["kind"] for e in pr.events))
            if video_audit:
                local = _video_cases(pr)
                for name, e in local.items():
                    cases.setdefault(name, e)
                frames = list(_video_frame(pr, next(iter(local.values())))) if local else []
                if len(frames) != 2:
                    frames = []
            else:
                if symbol == "BTC/USDT":
                    if not benchmark_path.is_file():
                        shortages.append("RZ_BENCHMARK_REQUIRED")
                    else:
                        bench = load_json(benchmark_path)
                        if (bench["feed_hash"] != feed or bench["code_sha256"] != doc["code_sha256"]
                                or bench["fixed"]["manifest_sha256"] != doc["manifest_sha256"]
                                or bench["fixed"]["profile_hash"] != doc["profile_hash"]):
                            raise ValueError("RZ_BENCHMARK_DIVERGED")
                        if bench["passes"]["repeat"] != 3:
                            shortages.append("RZ_BENCHMARK_REQUIRES_THREE")
                chosen, short = select_charts(build_chart_events(pr), len(pr.h4), 0, 1)
                shortages.extend(f"{symbol} {s}" for s in short)
                frames = [(pr.h4, TF4H, item) for item in chosen if len(pr.h4) >= TARGET_CHARTS]
            for bars, step, item in frames:
                tf = "H4" if step == TF4H else "H1"
                name = f"{symbol.split('/')[0]}_{item.chart_kind}_{tf}_{item.event_id[:10]}.png"
                payload = item.payload
                if (item.ts < bars[item.window[0]].open_ts
                        or item.ts > bars[item.window[1]].open_ts + step):
                    shortages.append(f"{symbol} {item.chart_kind} FRAME_TIME")
                    continue
                geometry = render_chart(h4=bars, event=item, out_path=stage / name,
                                        window=item.window, zones=payload.get("zones") or [],
                                        symbol=symbol, profile=inst["profile"],
                                        x2=payload.get("x2"), step=step)
                t0, t1 = (bars[item.window[0]].open_ts, bars[item.window[1]].open_ts + step)
                chronology = [e for e in pr.events if t0 < parse_iso(e["as_of_utc"]) <= t1]
                record = dict(payload, file=name, frame_tf=tf, frame=geometry,
                              snapshot_ref=f"events.json#/events/{len(charts)}",
                              frame_start=iso(t0), frame_end=iso(t1),
                              known_ids=[e["event_id"] for e in chronology
                                         if parse_iso(e["as_of_utc"]) <= item.ts],
                              later_events=[e for e in chronology if parse_iso(e["as_of_utc"]) > item.ts])
                doc["events"].append(record)
                charts.append(record)
        if video_audit:
            doc["video_cases"] = cases
            for name in ("no_rebalance", "missing_contact", "discount", "premium", "midpoint", "cancel"):
                if name not in cases:
                    shortages.append(f"{name} NO_PROVEN_EVENT")
            if not 2 <= len(charts) <= 6:
                shortages.append("NO_SYNCHRONIZED_PAIR")
        elif len({c["file"] for c in charts}) != 15:
            shortages.append(f"RZ_CHARTS {len(charts)}/15")
        protocol["status"] = "BLOCKED" if shortages else REVIEW_STATUS
        doc["counts"] = dict(selected=len(charts), shortages=shortages)
        if code_hash() != doc["code_sha256"]:
            raise ValueError("RZ_CODE_CHANGED")
        atomic_write(stage / "events.json", (jdump(jsonable(doc)) + "\n").encode())
        atomic_write(stage / "review.md", build_review_md(charts, status=protocol["status"]))
        atomic_write(stage / "index.html", build_index_html(charts, protocol))
        rc = _publish(stage, out_dir)
        if rc:
            return rc
    return EXIT_NOT_READY if shortages else EXIT_OK


def parity_suite() -> dict:
    """Паритет лент: эталон Decimal; полного float64-прохода всей ленты
    нет — ускорение не заявляется (B08/§3.4)."""
    return {
        "reference": "decimal",
        "float64_implemented": False,
        "match": None,
        "cases": 0,
        "mismatches": [],
        "note": "полного float64-прохода канонической ленты нет; ускорение "
                "и паритет лент не заявляются (speedup_claim=null)",
    }


def tape_diff(expected: list, got: list) -> list:
    """Точное сравнение канонических лент: статусы, наличие значений,
    округлённые цены и ID. Пустой список — полное совпадение."""
    diffs = []
    if len(expected) != len(got):
        diffs.append({"len": [len(expected), len(got)]})
    for i, (a, b) in enumerate(zip(expected, got)):
        if jdump(a) != jdump(b):
            diffs.append({"i": i, "expected": a, "got": b})
    return diffs


def parity_check(expected: list, got: list) -> dict:
    """Сверка ленты с эталоном Decimal; при расхождении быстрый режим
    отвергается и возврат к Decimal (B08)."""
    diffs = tape_diff(expected, got)
    return {
        "reference": "decimal",
        "match": not diffs,
        "mismatches": diffs,
        "fallback": "decimal" if diffs else None,
    }


def run_benchmark(manifest_path: Path, profile_path: Path, symbol: str,
                  repeat: int, out_dir: Path) -> int:
    if symbol != "BTC/USDT" or repeat < 1:
        raise ValueError("RZ_BENCHMARK_ARGUMENTS")
    source_sha = code_hash()
    def one():
        t0 = time.perf_counter()
        inst = load_instrument(manifest_path, profile_path, symbol)
        read = (time.perf_counter() - t0) * 1000
        pr = run_pass(inst, publish_from=parse_iso(inst["window"]["start_utc"]))
        times = dict(read_ms=read, **pr.timings)
        times["total_ms"] = sum(times.values())
        return inst, pr, times

    # One warm-up. Timed runs and memory pass independently revalidate input
    # and rebuild state, including the complete canonical trace before selection.
    def summary():
        inst, pr, durations = one()
        observed = (_hash_tape(pr), inst["manifest_sha256"], inst["profile_hash"])
        return observed, durations
    reference, _ = summary()
    passes = []
    for _ in range(repeat):
        observed, durations = summary()
        if observed != reference:
            raise ValueError("RZ_REPLAY_DIVERGED")
        passes.append(durations)
    tracemalloc.start()
    try:
        inst, pr, _ = one()
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    if ((_hash_tape(pr), inst["manifest_sha256"], inst["profile_hash"]) != reference
            or source_sha != code_hash()):
        raise ValueError("RZ_MEMORY_PASS_DIVERGED")
    measured = dict(repeat=repeat, denominator="compute_ms / 1000",
                    warmup_slots=pr.metrics["warmup"]["slots"],
                    window_slots=pr.metrics["window"]["slots"])
    for k in passes[0]:
        measured[k] = [p[k] for p in passes]
        measured["median_" + k] = median(measured[k])
    for label, counter in [("m15", "rows"), ("h4", "h4")]:
        measured[label + "_per_sec_compute"] = median(
            pr.metrics["window"][counter] * 1000 / p["compute_ms"] for p in passes)
    fixed = dict(file_sha256=inst["seg_sha256"], manifest_sha256=inst["manifest_sha256"],
                 profile_hash=inst["profile_hash"], window=inst["window"], warmup=inst["warmup"],
                 sidecar_sha256=inst["dataset"]["sidecar_sha256"],
                 tick_source=inst["tick_source"], dr_break_mode=inst["cfg"].dr_break_mode,
                 versions=dict(python=platform.python_version(), pandas=pd.__version__,
                               matplotlib=matplotlib.__version__, os=platform.platform()),
                 cpu=dict(logical_cores=os.cpu_count() or 1, model=platform.processor()),
                 source_clean=None, source_note="Source fingerprint verified before and after. Git state not inferred.")
    doc = dict(schema_version=SCHEMA_VERSION, algorithm_version=ALGORITHM_VERSION,
               symbol=symbol, fixed=fixed, code_sha256=source_sha,
               input_15m_rows=sum(m["rows"] for m in pr.metrics.values()),
               passes=measured, closures=pr.metrics["window"], metrics=pr.metrics,
               events_by_kind=Counter(e["kind"] for e in pr.events), engines=pr.stats,
               memory=dict(peak_bytes=peak, method="tracemalloc, separate full read and pass"),
               parity=parity_suite(), speedup_claim=None, feed_hash=reference[0])
    target = out_dir / "benchmark.json"
    if target.exists():
        old = load_json(target)
        if (old["feed_hash"] != doc["feed_hash"] or old["fixed"] != doc["fixed"]
                or old["code_sha256"] != source_sha or old["passes"]["repeat"] != repeat):
            return EXIT_CONFLICT
        return EXIT_OK
    if out_dir.exists() and any(out_dir.iterdir()):
        return EXIT_CONFLICT
    atomic_write(target, (json.dumps(doc, sort_keys=True, indent=2) + "\n").encode())
    return EXIT_OK


# ------------------------------------------------------------------ CLI

def main(argv: Optional[list] = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m scripts.inspect_range_zones")
    ap.add_argument("--manifest", required=True)
    ap.add_argument("--profile", required=True)
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--benchmark", default=None)
    mode.add_argument("--video-audit", action="store_true")
    ap.add_argument("--repeat", type=int, default=3)
    ap.add_argument("--symbols", nargs="+", default=["BTC", "ETH", "SOL"])
    ap.add_argument("--count", type=int, default=15)
    ap.add_argument("--out", required=True)
    args = ap.parse_args(argv)
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    mp, pp = Path(args.manifest), Path(args.profile)
    try:
        if args.benchmark:
            sym = args.benchmark if "/" in args.benchmark \
                else f"{args.benchmark.upper()}/USDT"
            return run_benchmark(mp, pp, sym, args.repeat, out_dir)
        syms = [s if "/" in s else f"{s.upper()}/USDT" for s in args.symbols]
        return run_charts(mp, pp, syms, args.count, out_dir, video_audit=args.video_audit)
    except (ValueError, OSError, KeyError) as e:
        print(f"RZ_FATAL: {e}", file=sys.stderr)
        return EXIT_FATAL


if __name__ == "__main__":
    sys.exit(main())
