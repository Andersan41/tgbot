#!/usr/bin/env python
"""Инспектор T0B (раздел 5.2 ТЗ): визуальная проверка разметки и замер.

Режимы:
  * графики:  ``--manifest inputs/visual.json --profile inputs/rz_t0.json
    --symbols BTC ETH SOL --count 15 --out <dir>`` — 15 PNG (по 5 на
    символ), ``events.json`` с ID событий, ``index.html``, лист приёмки
    ``review.md``;
  * замер:    ``--manifest ... --profile ... --benchmark BTC --repeat 3
    --out <dir>`` — ``benchmark.json``: фиксация SHA/версий/ЦП/объёма,
    один прогрев, три одинаковых прохода, медиана и свечей/сек,
    паритет Decimal-эталона и float64-ветви.

Выбор окон детерминированный: первая подходящая неповторяющаяся
последовательность после прогрева по каждому виду. При нехватке видов
дефицит фиксируется в протоколе, а синтетические проверки добавляются
отдельно с явной подписью — они не выдаются за реальную разметку.

Ни доходность, ни ``netR`` здесь не вычисляются: только причинность,
геометрия и визуальная маркировка.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import platform
import statistics
import sys
import time
import tracemalloc
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal as D
from pathlib import Path
from typing import Optional

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as mdates  # noqa: E402
import matplotlib.pyplot as plt  # noqa: E402
from matplotlib.patches import Rectangle  # noqa: E402
import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from market_structure.range_zones.candle_volume import (  # noqa: E402
    CandleVolumeEvaluator,
)
from market_structure.range_zones.contracts import (  # noqa: E402
    Bar, RangeZoneConfig, Side, TF, record_id,
)
from market_structure.range_zones.range_engine import (  # noqa: E402
    fractal_high, fractal_low,
)
from market_structure.range_zones.scenarios import (  # noqa: E402
    eq_position, eq_position_f64, fib_grid, fib_grid_f64, plan_geometry,
    plan_geometry_f64, record_id as _rid, zone_entry, zone_entry_f64,
)
from market_structure.range_zones.time_gaps import (  # noqa: E402
    WilderATR, true_range,
)
from market_structure.range_zones.zone_engine import (  # noqa: E402
    detect_fvg, detect_ob,
)
from backtest.cache_ohlcv import MANIFEST_SUFFIX, verify_unified_file  # noqa: E402

# Параметры отображения (не исследовательские пороги): фиксируются в
# протоколе events.json, чтобы визуальная маркировка была воспроизводима.
WINDOW_BARS = 300            # полукол окна вокруг события (баров 15m)
FRACTAL_LR = (2, 2)
ZONE_TTL_BARS = 120          # TTL зоны для отрисовки (совпадает с cfg.zone_ttl)
OB_IMPULSE_ATR = D("1")      # тело OB >= 1 x ATR15 (impulse_atr не задан)
X2_VOLUME_SMA = 20
CHART_KINDS = (
    "plain_dr",
    "stretch_or_break",
    "coinciding_zones",
    "deviation_reclaim",
    "break_retest",
)
KIND_EXPECTED = {
    "plain_dr": "обычный DR: границы, центр, anchor_ref_ts и время "
                "доступности, обе стороны протестированы",
    "stretch_or_break": "растяжение или слом диапазона с отметкой смены "
                        "версии границ/центра",
    "coinciding_zones": "совпадающие зоны OB и FVG одного направления "
                        "с процентами заполнения и состоянием теста",
    "deviation_reclaim": "девиация за границу с возвратом внутрь "
                         "диапазона",
    "break_retest": "пробой зоны с обратным тестом и реакцией",
}


# --------------------------------------------------------------- данные


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def load_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def atomic_write(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "wb") as fh:
        fh.write(payload)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def resolve_dataset(ds: dict, inputs_root: Path) -> Path:
    p = Path(ds["path"])
    return p.resolve() if p.is_absolute() else (inputs_root / p).resolve()


def load_bars(path: Path, symbol: str) -> tuple:
    """Чтение unified-парquet -> (bars, df). Проверки схемы/UTC/порядка."""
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
    bars: list = []
    for i, (ts, row) in enumerate(df.iterrows()):
        v = row["volume"]
        bars.append(Bar(
            symbol=symbol, tf=TF.M15, idx=i,
            open_ts=ts.to_pydatetime(),
            o=D(str(row["open"])), h=D(str(row["high"])),
            l=D(str(row["low"])), c=D(str(row["close"])),
            v=None if pd.isna(v) else D(str(v)),
            present_15m=1,
        ))
    return bars, df[["open", "high", "low", "close", "volume"]]


def atr_series(bars: list, n: int) -> list:
    """ATR Уайлдера по 15m: значение на баре i использует бары <= i."""
    out: list = [None] * len(bars)
    atr = WilderATR(n=n)
    prev_close: Optional[D] = None
    for i, b in enumerate(bars):
        tr = true_range(b.h, b.l, prev_close)
        val = atr.push(tr)
        out[i] = val
        prev_close = b.c
    return out


# ------------------------------------------------------------ события


@dataclass
class Mark:
    kind: str
    idx: int
    ts: datetime
    detail: str = ""
    data: tuple = ()


@dataclass
class ChartEvent:
    event_id: str
    chart_kind: str
    side: str
    idx: int
    ts: datetime
    window: tuple            # (start_idx, end_idx) включительно
    note: str = ""
    extra: dict = field(default_factory=dict)


@dataclass
class RangeVersion:
    version: int
    start_idx: int
    lo: D
    hi: D
    anchor_ts: datetime      # происхождение (момент экстремума-якоря)
    avail_ts: datetime       # момент видимости (закрытие подтверждающего бара)


@dataclass
class ZoneRec:
    zone_id: str
    kind: str                # "OB" | "FVG"
    side: str                # "LONG" | "SHORT"
    lo: D
    hi: D
    created_idx: int
    avail_idx: int
    created_ts: datetime
    state: str = "ACTIVE"
    tests: int = 0
    max_fill: D = D("0")
    first_contact_idx: Optional[int] = None
    break_idx: Optional[int] = None
    retest_idx: Optional[int] = None
    reaction_idx: Optional[int] = None


def window_of(idx: int, n: int) -> tuple:
    lo = max(0, idx - WINDOW_BARS)
    hi = min(n - 1, idx + WINDOW_BARS)
    return lo, hi


def overlaps(a: tuple, b: tuple) -> bool:
    return not (a[1] < b[0] or b[1] < a[0])


# --------------------------------------------------------- детектор DR


def detect_range_events(bars: list, cfg: RangeZoneConfig, *,
                        warmup_end_idx: int) -> tuple:
    """Детекция диапазонов: обычный DR, растяжение/слом, девиация/возврат.

    Возвращает (events, versions) — версии границ/центра с происхождением
    и моментом видимости для отрисовки.
    """
    n = len(bars)
    lows = [b.l for b in bars]
    highs = [b.h for b in bars]
    events: list = []
    versions: list = []
    rng: Optional[dict] = None
    pending: list = []          # подтверждённые фракталы (idx, price, kind)
    out: Optional[dict] = None  # закрытие за границей: {"side", "first_idx"}
    l_r, r_r = FRACTAL_LR

    def create_range(lo_sw, hi_sw, avail_idx: int) -> None:
        nonlocal rng
        lo_p, hi_p = lo_sw[1], hi_sw[1]
        if not (lo_p < hi_p):
            return
        anchor = bars[min(lo_sw[0], hi_sw[0])].open_ts
        avail = bars[avail_idx].open_ts
        rng = {"lo": lo_p, "hi": hi_p, "version": 1,
               "tested_lo": 0, "tested_hi": 0, "created_idx": avail_idx}
        versions.append(RangeVersion(
            version=1, start_idx=avail_idx, lo=lo_p, hi=hi_p,
            anchor_ts=anchor, avail_ts=avail))

    for i in range(n):
        b = bars[i]
        # --- подтверждение фракталов (доступно с закрытия i, окно r=2)
        s = i - r_r
        if s >= l_r:
            if fractal_low(lows, s, l_r, r_r):
                pending.append((s, lows[s], "low"))
            if fractal_high(highs, s, l_r, r_r):
                pending.append((s, highs[s], "high"))
            pending = [p for p in pending if s - p[0] <= 20]
        # --- закрытие за границей: девиация или слом
        if rng is not None:
            lo, hi = rng["lo"], rng["hi"]
            close_inside = lo <= b.c <= hi
            if out is not None:
                age = i - out["first_idx"]
                if close_inside and age <= cfg.max_dev_bars:
                    side = "SHORT" if out["side"] == "above" else "LONG"
                    if i >= warmup_end_idx:
                        events.append(ChartEvent(
                            event_id=record_id("ev", "dev", i, out["side"]),
                            chart_kind="deviation_reclaim", side=side,
                            idx=i, ts=b.open_ts,
                            window=window_of(i, n),
                            note=f"закрытие вернулось внутрь через {age} "
                                 f"бар(ов) после выхода за "
                                 f"{'верхнюю' if out['side'] == 'above' else 'нижнюю'}"
                                 f" границу"))
                    out = None
                elif age > cfg.max_dev_bars:
                    side = "LONG" if out["side"] == "above" else "SHORT"
                    if out["first_idx"] >= warmup_end_idx:
                        events.append(ChartEvent(
                            event_id=record_id("ev", "break",
                                               out["first_idx"],
                                               out["side"]),
                            chart_kind="stretch_or_break", side=side,
                            idx=out["first_idx"],
                            ts=bars[out["first_idx"]].open_ts,
                            window=window_of(out["first_idx"], n),
                            note=f"закрытие за границей дольше "
                                 f"{cfg.max_dev_bars} баров — слом"))
                    rng = None
                    out = None
            if rng is not None:
                if out is None and not close_inside:
                    out = {"side": "above" if b.c > hi else "below",
                           "first_idx": i}
                # --- контакты границ (для обычного DR)
                if b.h >= hi:
                    rng["tested_hi"] += 1
                if b.l <= lo:
                    rng["tested_lo"] += 1
                if (rng["tested_lo"] >= 1 and rng["tested_hi"] >= 1
                        and rng.get("dr_event") is None
                        and rng["version"] == 1
                        and rng["created_idx"] >= warmup_end_idx):
                    rng["dr_event"] = i
                    center = (lo + hi) / 2
                    side = "LONG" if b.c >= center else "SHORT"
                    events.append(ChartEvent(
                        event_id=record_id("ev", "dr", rng["created_idx"]),
                        chart_kind="plain_dr", side=side, idx=i,
                        ts=b.open_ts, window=window_of(i, n),
                        note="обе стороны диапазона протестированы"))
        # --- подтверждённый фрактал за границей при закрытии внутри
        if rng is not None and pending:
            p_idx, p_price, p_kind = pending[-1]
            if p_idx == s:
                lo, hi = rng["lo"], rng["hi"]
                beyond = (p_kind == "low" and p_price < lo) or \
                         (p_kind == "high" and p_price > hi)
                if beyond and lo <= b.c <= hi and out is None:
                    # Растяжение: новый экстремум поглощён, границы
                    # обновляются (смена версии), диапазон жив.
                    if p_kind == "low":
                        new_lo, new_hi = p_price, hi
                    else:
                        new_lo, new_hi = lo, p_price
                    rng.update(lo=new_lo, hi=new_hi,
                               version=rng["version"] + 1)
                    anchor = bars[p_idx].open_ts
                    versions.append(RangeVersion(
                        version=rng["version"], start_idx=i,
                        lo=new_lo, hi=new_hi, anchor_ts=anchor,
                        avail_ts=b.open_ts))
                    if i >= warmup_end_idx:
                        events.append(ChartEvent(
                            event_id=record_id("ev", "stretch", i,
                                               rng["version"]),
                            chart_kind="stretch_or_break",
                            side="LONG" if b.c >= (new_lo + new_hi) / 2
                            else "SHORT",
                            idx=i, ts=b.open_ts, window=window_of(i, n),
                            note=f"растяжение: версия {rng['version']}"))
        # --- новая пара экстремумов -> старт диапазона
        if rng is None and len(pending) >= 2:
            lows_p = [p for p in pending if p[2] == "low"]
            highs_p = [p for p in pending if p[2] == "high"]
            pair = None
            for lp in reversed(lows_p):
                for hp in reversed(highs_p):
                    if abs(lp[0] - hp[0]) <= 20 and lp[1] < hp[1]:
                        pair = (lp, hp)
                        break
                if pair:
                    break
            if pair is None:
                for hp in reversed(highs_p):
                    for lp in reversed(lows_p):
                        if abs(lp[0] - hp[0]) <= 20 and lp[1] < hp[1]:
                            pair = (lp, hp)
                            break
                    if pair:
                        break
            if pair is not None:
                lo_sw, hi_sw = pair
                avail_idx = max(lo_sw[0], hi_sw[0]) + r_r
                if avail_idx < n:
                    create_range(lo_sw, hi_sw, avail_idx)
                    pending = [p for p in pending
                               if p[0] >= avail_idx - 20]
    return events, versions


# --------------------------------------------------------- детектор зон


def detect_zone_events(bars: list, cfg: RangeZoneConfig, atr: list, *,
                       warmup_end_idx: int) -> tuple:
    """Детекция зон (OB/FVG), совпадающих зон и пробоя с обратным тестом.

    Взаимодействия ведутся только с активным окном зон (TTL ``zone_ttl``):
    зона старше TTL не проверяется на каждом баре — полный линейный проход
    без пересканирования истории на каждом T (раздел 5.2).
    """
    n = len(bars)
    events: list = []
    zones: list = []
    seen: set = set()
    impulse_window = cfg.impulse_window
    active: list = []          # открытые зоны для взаимодействий

    def fill_of(z: ZoneRec, b: Bar) -> D:
        width = z.hi - z.lo
        if width <= 0:
            return D("0")
        if z.side == "LONG":
            depth = (z.hi - b.l) / width
        else:
            depth = (b.h - z.lo) / width
        return max(D("0"), min(D("1"), depth))

    for i in range(1, n - 1):
        b = bars[i]
        a = atr[i]
        # --- срок жизни: старые/завершённые зоны уходят из активного окна
        if active:
            active = [z for z in active
                      if i - z.created_idx <= cfg.zone_ttl
                      and z.reaction_idx is None]
        # ---------------- создание зон
        fvg = detect_fvg(bars, i, cfg)
        if fvg is not None and a is not None:
            lo, hi = fvg
            if (hi - lo) >= cfg.fvg_min_atr * a:
                side = "LONG" if bars[i + 1].l > bars[i - 1].h else "SHORT"
                zid = record_id("fvg", i, str(lo), str(hi))
                if zid not in seen:
                    seen.add(zid)
                    z = ZoneRec(
                        zone_id=zid, kind="FVG", side=side, lo=lo, hi=hi,
                        created_idx=i, avail_idx=i + 1,
                        created_ts=bars[i + 1].open_ts)
                    zones.append(z)
                    active.append(z)
        ob = detect_ob(bars, i, cfg)
        if ob is not None and a is not None:
            lo, hi = ob
            body = abs(b.c - b.o)
            if body >= OB_IMPULSE_ATR * a and lo < hi:
                direction = "LONG" if b.c > b.o else "SHORT"
                extreme = hi if direction == "LONG" else lo
                cont = any(
                    (bars[j].c > extreme if direction == "LONG"
                     else bars[j].c < extreme)
                    for j in range(i + 1,
                                   min(n, i + 1 + impulse_window)))
                if cont:
                    zid = record_id("ob", i, str(lo), str(hi))
                    if zid not in seen:
                        seen.add(zid)
                        z = ZoneRec(
                            zone_id=zid, kind="OB", side=direction,
                            lo=lo, hi=hi, created_idx=i, avail_idx=i,
                            created_ts=b.open_ts)
                        zones.append(z)
                        active.append(z)
                        # совпадающие зоны: OB пересекается с активным FVG
                        for other in active:
                            if other is z or other.kind != "FVG":
                                continue
                            if other.side != z.side:
                                continue
                            if max(z.lo, other.lo) < min(z.hi, other.hi):
                                if i >= warmup_end_idx:
                                    events.append(ChartEvent(
                                        event_id=record_id(
                                            "ev", "coincide", i,
                                            other.zone_id),
                                        chart_kind="coinciding_zones",
                                        side=z.side, idx=i,
                                        ts=b.open_ts,
                                        window=window_of(i, n),
                                        note=f"OB и FVG пересекаются: "
                                             f"{z.zone_id[:8]}+"
                                             f"{other.zone_id[:8]}",
                                        extra={"zones": (z.zone_id,
                                                         other.zone_id)}))
                                break
        # ---------------- взаимодействия с активными зонами
        for z in active:
            # зона доступна только после закрытия avail_idx
            if i <= z.avail_idx or z.reaction_idx is not None:
                continue
            touched = not (b.h < z.lo or b.l > z.hi)
            if touched:
                z.tests += 1
                if z.first_contact_idx is None:
                    z.first_contact_idx = i
                z.max_fill = max(z.max_fill, fill_of(z, b))
            broken = (z.side == "LONG" and b.c < z.lo) or \
                     (z.side == "SHORT" and b.c > z.hi)
            if z.state == "ACTIVE" and broken:
                z.state = "BROKEN"
                z.break_idx = i
            elif z.state == "BROKEN" and z.retest_idx is None \
                    and i > (z.break_idx or 0) and touched:
                z.retest_idx = i
                # реакция: отбой от пробитой зоны (закрытие за дальний
                # край в течение reaction_bars баров после теста).
                for j in range(i, min(n, i + cfg.reaction_bars + 1)):
                    bj = bars[j]
                    reject = (z.side == "LONG" and bj.c < z.lo) or \
                             (z.side == "SHORT" and bj.c > z.hi)
                    if j > i and reject:
                        z.reaction_idx = j
                        side = "SHORT" if z.side == "LONG" else "LONG"
                        if i >= warmup_end_idx:
                            events.append(ChartEvent(
                                event_id=record_id("ev", "retest",
                                                   z.zone_id, i),
                                chart_kind="break_retest", side=side,
                                idx=i, ts=b.open_ts,
                                window=window_of(i, n),
                                note=f"обратный тест {z.kind} "
                                     f"{z.side} после пробоя "
                                     f"(реакция на баре {j})",
                                extra={"zone": z.zone_id,
                                       "reaction_idx": j}))
                        break
    return events, zones


# --------------------------------------------------------- X-2 отметки


def detect_x2(bars: list, cfg: RangeZoneConfig) -> dict:
    """Отметки X-2: volume_engulf_confirm по обеим полярностям."""
    ev = CandleVolumeEvaluator(cfg)
    marks: dict = {}
    volumes = [b.v for b in bars]
    for i in range(1, len(bars)):
        prev, cur = bars[i - 1], bars[i]
        base_sma = CandleVolumeEvaluator.sma_base(
            [v for v in volumes[max(0, i - X2_VOLUME_SMA):i]
             if v is not None], X2_VOLUME_SMA)
        for side in (Side.LONG, Side.SHORT):
            res = ev.evaluate(prev, cur, side,
                              vol_base_prev=prev.v,
                              vol_base_sma=base_sma)
            if res["volume_engulf_confirm"] is True:
                marks.setdefault(i, side.value)
                break
    return marks


# ------------------------------------------------------------ выборка


def select_charts(events: list, n_bars: int, warmup_end_idx: int,
                  per_symbol: int) -> tuple:
    """Первая подходящая неповторяющаяся последовательность по видам."""
    chosen: list = []
    taken: list = []
    shortages: list = []
    for kind in CHART_KINDS[:per_symbol]:
        picked = None
        for ev in sorted((e for e in events
                          if e.chart_kind == kind
                          and e.idx >= warmup_end_idx),
                         key=lambda e: (e.idx, e.event_id)):
            if any(overlaps(ev.window, t) for t in taken):
                continue
            picked = ev
            break
        if picked is None:
            shortages.append(kind)
        else:
            chosen.append(picked)
            taken.append(picked.window)
    return chosen, shortages


def synthetic_event(kind: str, base: Optional[ChartEvent], n_bars: int,
                    warmup_end_idx: int) -> ChartEvent:
    """Явно подписанная синтетическая проверка (не реальная разметка)."""
    idx = base.idx if base is not None else min(
        warmup_end_idx + WINDOW_BARS, max(0, n_bars - WINDOW_BARS - 1))
    ts = datetime(1970, 1, 1, tzinfo=timezone.utc)
    return ChartEvent(
        event_id=record_id("synth", kind, idx),
        chart_kind=kind, side="NEUTRAL", idx=idx, ts=ts,
        window=window_of(idx, n_bars),
        note="СИНТЕТИЧЕСКАЯ ПРОВЕРКА — не реальная разметка",
        extra={"synthetic": True})


# -------------------------------------------------------------- рендер


def partial_days(df_index) -> list:
    """Дни в отрезке с неполным числом слотов 15m (0 < count < 96)."""
    days = pd.Series(1, index=df_index).groupby(
        df_index.floor("D")).sum()
    return [(d.to_pydatetime(), int(c))
            for d, c in days.items() if 0 < int(c) < 96]


def render_chart(*, bars: list, df: pd.DataFrame, event: ChartEvent,
                 versions: list, zones: list, x2: dict, gaps: list,
                 symbol: str, dataset: dict, tick_estimated: bool,
                 out_path: Path, window: tuple) -> dict:
    lo_i, hi_i = window
    sl = slice(lo_i, hi_i + 1)
    sub = bars[sl]
    idx0 = sub[0].idx
    tss = [b.open_ts for b in sub]

    fig, (ax1, ax2) = plt.subplots(
        2, 1, figsize=(15, 8.5), sharex=True,
        gridspec_kw={"height_ratios": [3.4, 1]})
    up_c, dn_c = "#26a69a", "#ef5350"

    # --- свечи
    for b in sub:
        color = up_c if b.c >= b.o else dn_c
        ax1.plot([b.open_ts, b.open_ts], [b.l, b.h], color=color,
                 linewidth=0.6, zorder=2)
        body_lo = min(b.o, b.c)
        height = abs(float(b.c - b.o)) or 0.000001
        ax1.add_patch(Rectangle(
            (mdates.date2num(b.open_ts), float(body_lo)),
            15 / 1440, height, facecolor=color, edgecolor=color,
            linewidth=0.4, zorder=3))

    # --- объём + отметки X-2
    vols = [float(b.v) if b.v is not None else 0.0 for b in sub]
    ax2.bar(tss, vols, width=15 / 1440,
            color=[up_c if b.c >= b.o else dn_c for b in sub],
            linewidth=0)
    for i, side in x2.items():
        if lo_i <= i <= hi_i:
            b = bars[i]
            ax2.scatter([b.open_ts],
                        [float(b.v) if b.v is not None else 0.0],
                        marker="^" if side == "LONG" else "v", s=28,
                        color="#1e88e5", zorder=5)

    # --- границы и центр: каждая версия живёт до следующей (без заглядывания)
    ver_sorted = sorted(versions, key=lambda v: v.start_idx)
    active_v = None
    for v in ver_sorted:
        if v.start_idx <= event.idx:
            active_v = v
    ann_versions = 0
    for k, v in enumerate(ver_sorted):
        next_start = (ver_sorted[k + 1].start_idx
                      if k + 1 < len(ver_sorted) else lo_i + len(sub) + 1)
        seg_lo = max(v.start_idx, lo_i)
        seg_hi = min(next_start - 1, hi_i)
        if seg_lo > hi_i or seg_hi < lo_i or seg_lo > seg_hi:
            continue
        x0 = bars[seg_lo].open_ts
        x1 = bars[seg_hi].open_ts
        is_active = v is active_v
        lw = 1.5 if is_active else 0.9
        al = 1.0 if is_active else 0.45
        ax1.hlines(float(v.lo), x0, x1, colors="#3949ab", linewidth=lw,
                   alpha=al, zorder=4)
        ax1.hlines(float(v.hi), x0, x1, colors="#3949ab", linewidth=lw,
                   alpha=al, zorder=4)
        ax1.hlines(float((v.lo + v.hi) / 2), x0, x1, colors="#7e57c2",
                   linewidth=0.9, alpha=al, linestyles=":", zorder=4)
        if v.start_idx >= lo_i and ann_versions < 8:
            ax1.axvline(x0, color="#7e57c2", linewidth=0.7, alpha=0.5)
            ax1.annotate(f"v{v.version}", xy=(x0, float(v.hi)),
                         xytext=(2, 3), textcoords="offset points",
                         fontsize=7.5, color="#7e57c2")
            ann_versions += 1
    ref_v = active_v or (ver_sorted[-1] if ver_sorted else None)
    if ref_v is not None:
        ax1.text(tss[0], float(ref_v.lo), f" DR lo {ref_v.lo}",
                 color="#3949ab", fontsize=8, va="top")
        ax1.text(tss[0], float(ref_v.hi), f" DR hi {ref_v.hi} ",
                 color="#3949ab", fontsize=8, va="bottom")
        ax1.text(tss[0], float((ref_v.lo + ref_v.hi) / 2),
                 f" center {(ref_v.lo + ref_v.hi) / 2} ",
                 color="#7e57c2", fontsize=8, va="bottom")
    # --- происхождение и момент видимости активной версии (разные линии!)
    if active_v is not None:
        for ts_mark, color, label in (
                (active_v.anchor_ts, "#8d6e63",
                 "anchor_ref_ts (происхождение)"),
                (active_v.avail_ts, "#6d4c41", "availability (видимость)")):
            if tss[0] <= ts_mark <= tss[-1]:
                ax1.axvline(ts_mark, color=color, linewidth=1.1,
                            linestyle="--" if "anchor" in label else ":")
                y_mid = float((active_v.lo + active_v.hi) / 2)
                ax1.annotate(label, xy=(ts_mark, y_mid),
                             xytext=(5, -48 if "anchor" in label else 26),
                             textcoords="offset points", fontsize=8,
                             color=color,
                             bbox=dict(facecolor="white", alpha=0.72,
                                       edgecolor="none", pad=0.6))
            else:
                side_txt = "до окна" if ts_mark < tss[0] else "после окна"
                ax1.annotate(f"{label}: {side_txt} ({ts_mark:%Y-%m-%d %H:%M})",
                             xy=(tss[0] if ts_mark < tss[0] else tss[-1],
                                 float(active_v.hi)),
                             xytext=(4, 24 if "anchor" in label else 10),
                             textcoords="offset points", fontsize=7.5,
                             color=color,
                             bbox=dict(facecolor="white", alpha=0.72,
                                       edgecolor="none", pad=0.6))

    # --- исходные OB и FVG рядом с событием (не больше 6, ближайшие)
    z_cands = [z for z in zones
               if lo_i - ZONE_TTL_BARS <= z.created_idx
               <= min(hi_i, event.idx + 20)
               and (z.reaction_idx is None or z.reaction_idx >= lo_i)]
    z_cands.sort(key=lambda z: (abs(z.created_idx - event.idx),
                                z.created_idx, z.zone_id))
    zones_in = sorted(z_cands[:6], key=lambda z: (z.created_idx, z.zone_id))
    marks_text = []
    for z in zones_in:
        color = "#42a5f5" if z.kind == "FVG" else "#ffa726"
        x = mdates.date2num(bars[z.created_idx].open_ts)
        end_idx = min(hi_i, max(z.created_idx + ZONE_TTL_BARS,
                                z.reaction_idx or 0, z.break_idx or 0))
        end_idx = max(end_idx, z.created_idx)
        x_end = mdates.date2num(bars[end_idx].open_ts)
        ax1.add_patch(Rectangle(
            (x, float(z.lo)), max(x_end - x, 15 / 1440),
            float(z.hi - z.lo), facecolor=color, alpha=0.16,
            edgecolor=color, linewidth=0.8, zorder=1))
        fill_pct = int(z.max_fill * 100)
        marks_text.append(
            f"{z.kind} {z.side} {z.zone_id[:6]} tests={z.tests} "
            f"fill={fill_pct}% {z.state}")
        if z.first_contact_idx is not None and \
                lo_i <= z.first_contact_idx <= hi_i:
            cb = bars[z.first_contact_idx]
            ax1.annotate(f"fill {fill_pct}%",
                         xy=(cb.open_ts, float(z.lo)),
                         fontsize=7, color=color, va="top")

    # --- направления (стрелка события)
    arrow = {"LONG": "^", "SHORT": "v", "NEUTRAL": "o"}
    eb = bars[event.idx]
    anchor_price = float(eb.h if event.side == "SHORT" else eb.l)
    ax1.scatter([eb.open_ts], [anchor_price], marker=arrow.get(event.side,
                                                               "o"),
                s=90, color="#d81b60", zorder=6)
    ax1.annotate(f"{event.side}: {event.note}",
                 xy=(eb.open_ts, anchor_price), xytext=(8, 18 if
                     event.side != "SHORT" else -26),
                 textcoords="offset points", fontsize=8.5,
                 color="#d81b60",
                 bbox=dict(facecolor="white", alpha=0.72,
                           edgecolor="none", pad=0.6))

    # --- начало разрешённого входа
    ax1.axvline(eb.open_ts, color="#43a047", linewidth=1.2)
    ax1.annotate("разрешённый вход с этого закрытия",
                 xy=(eb.open_ts, float(eb.l)), xytext=(6, -40),
                 textcoords="offset points", fontsize=8.5,
                 color="#43a047",
                 bbox=dict(facecolor="white", alpha=0.72,
                           edgecolor="none", pad=0.6))

    # --- пропуски данных
    for g in gaps or []:
        try:
            gs = datetime.fromisoformat(g["start"])
            ge = datetime.fromisoformat(g["end"])
        except (KeyError, ValueError):
            continue
        if ge < tss[0] or gs > tss[-1]:
            continue
        ax1.axvspan(max(gs, tss[0]), min(ge, tss[-1]),
                    color="#e53935", alpha=0.10)
        ax1.annotate(f"gap: {g.get('missing_bars', '?')} баров",
                     xy=(max(gs, tss[0]), float(eb.h)), fontsize=8,
                     color="#c62828")

    # --- частичность старшего интервала (дни)
    for day, cnt in partial_days(df.index[lo_i:hi_i + 1]):
        ax1.axvspan(day, datetime(day.year, day.month, day.day,
                                  tzinfo=timezone.utc)
                    + pd.Timedelta(days=1).to_pytimedelta(),
                    color="#bdbdbd", alpha=0.10)
    pd_list = partial_days(df.index[lo_i:hi_i + 1])
    if pd_list:
        ax1.annotate(f"частичные D1: {len(pd_list)} дн. "
                     f"(<96 слотов 15m)",
                     xy=(tss[0], float(eb.h)), xytext=(6, 34),
                     textcoords="offset points", fontsize=8,
                     color="#616161")

    # --- масштаб UTC, оси
    ax1.xaxis.set_major_formatter(mdates.ConciseDateFormatter(
        mdates.AutoDateLocator(), tz=timezone.utc))
    ax2.xaxis.set_major_formatter(mdates.ConciseDateFormatter(
        mdates.AutoDateLocator(), tz=timezone.utc))
    ax1.set_ylabel("price (UTC)")
    ax2.set_ylabel("volume")
    ax1.grid(True, alpha=0.25)
    ax2.grid(True, alpha=0.25)

    synth = bool(event.extra.get("synthetic"))
    title = (f"{symbol} · {event.chart_kind} · "
             f"{'SYNTHETIC CHECK (not real marking)' if synth else 'real'}"
             f" · {event.event_id[:12]}")
    fig.suptitle(title, fontsize=11.5, y=0.995)
    fig.text(0.01, 0.968,
             f"window [{tss[0]:%Y-%m-%d %H:%M} .. {tss[-1]:%Y-%m-%d %H:%M}"
             f"] UTC · bars {len(sub)} · file sha "
             f"{dataset['file']['sha256'][:12]}… · tick "
             f"{dataset['step']['tick_size']}"
             f"{' (estimated=warmup_min_delta, не для T1)' if tick_estimated else ''}",
             fontsize=7.5, color="#424242")
    for li in range(0, min(len(marks_text), 6), 3):
        fig.text(0.01, 0.951 - 0.017 * (li // 3),
                 "  |  ".join(marks_text[li:li + 3]), fontsize=7.5,
                 color="#424242")
    fig.tight_layout(rect=(0, 0.02, 1, 0.93))
    fig.savefig(out_path, dpi=110)
    plt.close(fig)
    return {"file": out_path.name, "window_start": tss[0].isoformat(),
            "window_end": tss[-1].isoformat(), "zones": marks_text,
            "partial_days": len(pd_list)}


# ------------------------------------------------- index.html / review.md


def build_index_html(charts: list, protocol: dict) -> bytes:
    rows = []
    for c in charts:
        rows.append(
            f"<tr><td><a href='{c['file']}'><img src='{c['file']}' "
            f"width='260'></a></td>"
            f"<td>{c['file']}</td><td>{c['symbol']}</td>"
            f"<td>{c['kind']}</td>"
            f"<td>{'SYNTHETIC' if c.get('synthetic') else 'real'}</td>"
            f"<td><code>{c['event_id']}</code></td>"
            f"<td>{c.get('note', '')}</td></tr>")
    shortages = protocol.get("shortages", [])
    html = (
        "<!doctype html><html><head><meta charset='utf-8'>"
        "<title>T0B visual check</title><style>"
        "body{font-family:sans-serif;margin:16px}"
        "table{border-collapse:collapse}td,th{border:1px solid #ccc;"
        "padding:6px;vertical-align:top}</style></head><body>"
        "<h1>T0B · визуальная проверка (15 графиков)</h1>"
        f"<p>Статус: {protocol.get('status')} · окно: "
        f"{protocol.get('window_start')} .. {protocol.get('window_end')} "
        "UTC · лист приёмки: review.md</p>"
        + (f"<p><b>Дефицит реальных видов:</b> {', '.join(shortages)} — "
           "синтетические проверки подписаны отдельно.</p>"
           if shortages else "")
        + "<table><tr><th>график</th><th>файл</th><th>символ</th>"
          "<th>вид</th><th>тип</th><th>event_id</th><th>заметка</th>"
          "</tr>" + "".join(rows) + "</table>"
        + "<h2>Протокол</h2><pre>"
        + json.dumps(protocol, ensure_ascii=False, indent=2, sort_keys=True)
        + "</pre></body></html>")
    return html.encode("utf-8")


def build_review_md(charts: list) -> bytes:
    lines = [
        "# T0B · лист приёмки визуальной проверки",
        "",
        "Заполняется вручную. Заполните «проверил», «дата», «решение» "
        "и при необходимости «расхождение».",
        "",
        "| файл | ожидалось | видно | расхождение | проверил | дата | "
        "решение |",
        "|---|---|---|---|---|---|---|",
    ]
    for c in charts:
        expected = KIND_EXPECTED.get(c["kind"], "")
        if c.get("synthetic"):
            expected = (f"СИНТЕТИЧЕСКАЯ проверка вида «{c['kind']}» — "
                        f"не реальная разметка")
        lines.append(f"| {c['file']} | {expected} | | | | | |")
    lines.append("")
    return "\n".join(lines).encode("utf-8")


# ------------------------------------------------------- режим графиков


def run_charts(manifest_path: Path, profile_path: Path, symbols: list,
               count: int, out_dir: Path) -> int:
    manifest = load_json(manifest_path)
    profile = load_json(profile_path)
    inputs_root = manifest_path.parent
    datasets = {d["symbol"]: d for d in manifest.get("datasets", [])}
    prof_by_sym = {i["symbol"]: i for i in profile.get("instruments", [])}

    full_symbols = []
    for s in symbols:
        if s in datasets:
            full_symbols.append(s)
            continue
        matches = [k for k in datasets if k.split("/")[0] == s]
        if len(matches) == 1:
            full_symbols.append(matches[0])
        else:
            print(f"RZ_FATAL: символ {s} не однозначен: {matches}",
                  file=sys.stderr)
            return 2
    if not full_symbols:
        print("RZ_FATAL: нет символов в манифесте", file=sys.stderr)
        return 2

    window = manifest.get("window") or {}
    warmup = manifest.get("warmup") or {}
    w_start = window.get("start_utc")
    w_end = window.get("end_utc")
    per_symbol = max(1, count // len(full_symbols))

    out_dir.mkdir(parents=True, exist_ok=True)
    charts: list = []
    shortages: list = []
    protocol = {
        "status": manifest.get("status"),
        "window_start": w_start,
        "window_end": w_end,
        "warmup": warmup,
        "selection_rule": manifest.get("selection_rule"),
        "profile_hash": profile.get("profile_hash"),
        "display_params": {
            "window_bars": WINDOW_BARS, "fractal_lr": FRACTAL_LR,
            "ob_impulse_atr": str(OB_IMPULSE_ATR),
            "x2_volume_sma": X2_VOLUME_SMA,
            "note": "пороги отображения, а не исследовательские пороги",
        },
        "shortages": [],
        "charts": [],
    }

    for sym in full_symbols:
        ds = datasets[sym]
        path = resolve_dataset(ds, inputs_root)
        try:
            verify_unified_file(path, expected_timeframe="15m",
                                strict=True, max_tail_age=None)
        except Exception as e:  # noqa: BLE001 — честный отказ по файлу
            print(f"RZ_VERIFY_FAILED {path}: {e}", file=sys.stderr)
            return 2
        bars, df = load_bars(path, sym)
        n = len(bars)
        warmup_end_idx = 0
        if w_start:
            t0 = datetime.fromisoformat(w_start)
            warmup_end_idx = next(
                (i for i, b in enumerate(bars) if b.open_ts >= t0), n)
        cfg = RangeZoneConfig(
            tick_size=D(str(ds["step"]["tick_size"] or "1")),
            volume_kind=ds["volume"]["kind"])
        atr = atr_series(bars, cfg.atr_len)
        rng_events, versions = detect_range_events(
            bars, cfg, warmup_end_idx=warmup_end_idx)
        zone_events, zones = detect_zone_events(
            bars, cfg, atr, warmup_end_idx=warmup_end_idx)
        x2 = detect_x2(bars, cfg)
        events = sorted(rng_events + zone_events,
                        key=lambda e: (e.idx, e.event_id))
        chosen, short = select_charts(events, n, warmup_end_idx,
                                      per_symbol)
        # Синтетические проверки — отдельно и с явной подписью.
        for kind in short:
            base = next((e for e in events if e.chart_kind == kind), None)
            chosen.append(synthetic_event(kind, base, n, warmup_end_idx))
        chosen.sort(key=lambda e: (CHART_KINDS.index(e.chart_kind)
                                   if e.chart_kind in CHART_KINDS else 99,
                                   e.idx))
        for kind in short:
            shortages.append(f"{sym}:{kind}")
        gaps = ds.get("gaps") or []
        prof = prof_by_sym.get(sym, {})
        tick_estimated = bool((ds["step"] or {}).get("estimated"))
        for ev in chosen:
            file_name = (f"SYNTH_{sym.replace('/', '_')}_{ev.chart_kind}_"
                         f"{ev.event_id[:8]}.png"
                         if ev.extra.get("synthetic") else
                         f"{sym.replace('/', '_')}_{ev.chart_kind}_"
                         f"{ev.event_id[:8]}.png")
            info = render_chart(
                bars=bars, df=df, event=ev, versions=versions,
                zones=zones, x2=x2, gaps=gaps, symbol=sym, dataset=ds,
                tick_estimated=tick_estimated,
                out_path=out_dir / file_name, window=ev.window)
            charts.append({
                "file": file_name, "symbol": sym,
                "kind": ev.chart_kind,
                "synthetic": bool(ev.extra.get("synthetic")),
                "event_id": ev.event_id, "side": ev.side,
                "idx": ev.idx, "ts": ev.ts.isoformat(),
                "note": ev.note, "window": list(ev.window),
                "render": info,
            })
        del prof

    protocol["shortages"] = shortages
    protocol["charts"] = [{"file": c["file"], "event_id": c["event_id"],
                           "kind": c["kind"], "symbol": c["symbol"],
                           "synthetic": c["synthetic"]}
                          for c in charts]
    protocol["counts"] = {
        "total": len(charts),
        "real": sum(1 for c in charts if not c["synthetic"]),
        "synthetic": sum(1 for c in charts if c["synthetic"]),
    }
    events_doc = {
        "schema_version": 1,
        "manifest": str(manifest_path.as_posix()),
        "profile_hash": profile.get("profile_hash"),
        "charts": charts,
        "protocol": protocol,
    }
    atomic_write(out_dir / "events.json",
                 (json.dumps(events_doc, sort_keys=True, indent=2,
                             ensure_ascii=False) + "\n").encode("utf-8"))
    atomic_write(out_dir / "index.html",
                 build_index_html(charts, protocol))
    atomic_write(out_dir / "review.md", build_review_md(charts))
    print(f"charts: {len(charts)} "
          f"(real={protocol['counts']['real']} "
          f"synthetic={protocol['counts']['synthetic']}) -> "
          f"{out_dir.as_posix()}")
    if shortages:
        print(f"shortages: {', '.join(shortages)}", file=sys.stderr)
    return 0


# --------------------------------------------------------- режим замера


def parity_suite() -> dict:
    """Паритет Decimal-эталона и float64-ветви на фиксированном наборе.

    Сравнивается: порядок кейсов, доступность (ok/None), статусы и
    признаки (codes/флаги), глубины на границах и округлённые цены.
    При расхождении эталон остаётся Decimal-ветвью.
    """
    cases = []
    for s, E, B, A4, target, tick in (
        (1, "100", "99.7", "0.8", "106", "0.1"),
        (1, "100", "99.7", "0.30", "106", "0.1"),
        (-1, "100", "100.3", "0.8", "94", "0.1"),
        (1, "104.73", "104.10", "0.45", "107.9", "0.01"),
        (-1, "51230.5", "51260.0", "38.4", "51100", "0.1"),
        (1, "0.07962", "0.07930", "0.00045", "0.08200", "0.0001"),
        (1, "100", "96", "0.8", "110", "0.1"),
        (-1, "100", "104", "0.8", "90", "0.1"),
        (1, "100", "99.999", "0.8", "100.001", "0.1"),
        (1, "100", "99.7", "0.8", "100", "0.1"),
        (-1, "100", "100.3", "0.30", "94", "0.1"),
        (1, "7.1609", "7.1500", "0.011", "7.3000", "0.0001"),
    ):
        args = dict(E=D(E), B=D(B), s=s, A4=D(A4), target=D(target),
                    tick=D(tick), sl_buf_atr=D("0.05"),
                    range_atr_floor_pct=D("0.01"),
                    min_stop_atr=D("1"), micro_stop_pct=D("0.006"),
                    max_stop_atr=D("3"))
        args_f = {k: (float(v) if isinstance(v, D) else v)
                  for k, v in args.items()}
        dec = plan_geometry(**args)
        flt = plan_geometry_f64(**args_f)
        cases.append((dec, flt, args))

    mismatches: list = []
    for i, (dec, flt, args) in enumerate(cases):
        tick = args["tick"]

        def _q(v):
            return v.quantize(tick) if v is not None else None

        # статусы и признаки — строгое равенство
        if dec.ok != flt["ok"]:
            mismatches.append({"case": i, "field": "ok",
                               "decimal": dec.ok, "float64": flt["ok"]})
        if tuple(dec.codes) != tuple(flt["codes"]):
            mismatches.append({"case": i, "field": "codes",
                               "decimal": list(dec.codes),
                               "float64": list(flt["codes"])})
        # округлённые цены и глубины — равенство после нормализации к тику
        for name, dv, fv in (("sl", dec.sl, flt["sl"]),
                             ("tp2", dec.tp2, flt["tp2"]),
                             ("d", dec.d, flt["d"])):
            if fv is None:
                continue
            qd, qf = _q(dv), _q(D(str(fv)))
            if qd != qf:
                mismatches.append({"case": i, "field": name,
                                   "decimal": str(dv), "float64": fv})
        # ID: строгая идентичность округлённых цен (после нормализации)
        id_dec = record_id("parity", i, str(_q(dec.sl)), str(_q(dec.tp2)))
        id_flt = record_id("parity", i,
                           str(_q(D(str(flt["sl"]))))
                           if flt["sl"] is not None else "-",
                           str(_q(D(str(flt["tp2"]))))
                           if flt["tp2"] is not None else "-")
        if id_dec != id_flt:
            mismatches.append({"case": i, "field": "record_id",
                               "decimal": id_dec, "float64": id_flt})

    # Направленные примитивы: E(f), eq-позиция, fib-сетка.
    prim = []
    for a, b, f, side in (("94", "106", "0.5", Side.LONG),
                          ("94", "106", "0.5", Side.SHORT),
                          ("0.07", "0.09", "0.6", Side.LONG)):
        d_v = zone_entry(D(a), D(b), D(f), side)
        f_v = zone_entry_f64(float(a), float(b), float(f), side)
        prim.append((str(d_v), f_v))
        if abs(D(str(f_v)) - d_v) > D("0.0000001"):
            mismatches.append({"field": "zone_entry",
                               "decimal": str(d_v), "float64": f_v})
    for d4, u4, x in (("100", "110", "105"), ("0.07", "0.09", "0.08")):
        d_v = eq_position(D(d4), D(u4), D(x))
        f_v = eq_position_f64(float(d4), float(u4), float(x))
        if abs(D(str(f_v)) - d_v) > D("0.0000001"):
            mismatches.append({"field": "eq_position",
                               "decimal": str(d_v), "float64": f_v})
    for lo, hi, f in (("94", "106", "0.6"), ("0.07", "0.09", "0.705")):
        d_v = fib_grid(D(lo), D(hi), D(f), "low", Side.SHORT)
        f_v = fib_grid_f64(float(lo), float(hi), float(f), "low",
                           Side.SHORT)
        if d_v is None and f_v is None:
            continue
        if d_v is None or f_v is None or abs(D(str(f_v)) - d_v) > D("1e-9"):
            mismatches.append({"field": "fib_grid",
                               "decimal": str(d_v), "float64": f_v})

    return {
        "reference": "decimal",
        "float64_implemented": True,
        "cases": len(cases),
        "primitive_checks": len(prim) + 5,
        "match": not mismatches,
        "mismatches": mismatches,
        "note": "при расхождении эталон остаётся Decimal-ветвью; "
                "ускорение не утверждается без замера",
    }


def run_benchmark(manifest_path: Path, profile_path: Path, symbol: str,
                  repeat: int, out_dir: Path) -> int:
    manifest = load_json(manifest_path)
    profile = load_json(profile_path)
    inputs_root = manifest_path.parent
    datasets = {d["symbol"]: d for d in manifest.get("datasets", [])}
    if symbol in datasets:
        sym = symbol
    else:
        matches = [k for k in datasets if k.split("/")[0] == symbol]
        if len(matches) != 1:
            print(f"RZ_FATAL: символ {symbol} не однозначен",
                  file=sys.stderr)
            return 2
        sym = matches[0]
    ds = datasets[sym]
    path = resolve_dataset(ds, inputs_root)
    try:
        verify_unified_file(path, expected_timeframe="15m", strict=True,
                            max_tail_age=None)
    except Exception as e:  # noqa: BLE001
        print(f"RZ_VERIFY_FAILED {path}: {e}", file=sys.stderr)
        return 2

    window = manifest.get("window") or {}
    w_start = datetime.fromisoformat(window["start_utc"])
    w_end = datetime.fromisoformat(window["end_utc"])
    cfg = RangeZoneConfig(
        tick_size=D(str(ds["step"]["tick_size"] or "1")),
        volume_kind=ds["volume"]["kind"])

    def compute(df_part: pd.DataFrame) -> tuple:
        bars, _ = load_bars_from_df(df_part, sym)
        atr = atr_series(bars, cfg.atr_len)
        warmup_end_idx = 0
        rng_events, versions = detect_range_events(
            bars, cfg, warmup_end_idx=warmup_end_idx)
        zone_events, zones = detect_zone_events(
            bars, cfg, atr, warmup_end_idx=warmup_end_idx)
        x2 = detect_x2(bars, cfg)
        events = sorted(rng_events + zone_events,
                        key=lambda e: (e.idx, e.event_id))
        return bars, events, versions, zones, x2

    # один прогрев (вне выборки медианы), с замером памяти
    tracemalloc.start()
    t0 = time.perf_counter()
    df_raw = pd.read_parquet(path)
    df0 = _normalize_df(df_raw)
    part0 = slice_df(df0, w_start, w_end)
    compute(part0)
    warmup_ms = (time.perf_counter() - t0) * 1000
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    read_ms: list = []
    compute_ms: list = []
    rows = 0
    for _ in range(repeat):
        t0 = time.perf_counter()
        raw = pd.read_parquet(path)
        df = _normalize_df(raw)
        part = slice_df(df, w_start, w_end)
        t1 = time.perf_counter()
        bars, events, _versions, _zones, _x2 = compute(part)
        t2 = time.perf_counter()
        rows = len(bars)
        read_ms.append((t1 - t0) * 1000)
        compute_ms.append((t2 - t1) * 1000)

    med_read = statistics.median(read_ms)
    med_compute = statistics.median(compute_ms)
    parity = parity_suite()
    result = {
        "schema_version": 1,
        "symbol": sym,
        "fixed": {
            "file_sha256": ds["file"]["sha256"],
            "manifest_sha256": sha256_file(
                inputs_root / ds["manifest_path"]),
            "versions": {
                "python": platform.python_version(),
                "pandas": pd.__version__,
                "numpy": np.__version__,
                "matplotlib": matplotlib.__version__,
                "pyarrow": __import__("pyarrow").__version__,
            },
            "cpu": {
                "processor": platform.processor() or platform.platform(),
                "logical_cores": os.cpu_count(),
            },
            "interval": {"start_utc": window["start_utc"],
                         "end_utc": window["end_utc"]},
            "rows": rows,
            "warmup": manifest.get("warmup"),
            "profile_hash": profile.get("profile_hash"),
            "tick_size": ds["step"]["tick_size"],
            "tick_estimated": ds["step"]["estimated"],
        },
        "passes": {
            "repeat": repeat,
            "warmup_ms": round(warmup_ms, 3),
            "read_ms": [round(x, 3) for x in read_ms],
            "compute_ms": [round(x, 3) for x in compute_ms],
            "median_read_ms": round(med_read, 3),
            "median_compute_ms": round(med_compute, 3),
            "median_total_ms": round(med_read + med_compute, 3),
            "candles_per_sec_read": round(rows / (med_read / 1000), 1)
            if med_read > 0 else None,
            "candles_per_sec_compute": round(rows / (med_compute / 1000),
                                              1)
            if med_compute > 0 else None,
        },
        "memory": {"peak_bytes_warmup": peak},
        "parity": parity,
        "speedup_claim": None,
        "notes": [
            "один прогрев, затем repeat одинаковых проходов; медиана",
            "полная история на каждом Т не пересканируется: замер на "
            "фиксированном окне манифеста",
            "пик памяти измерен tracemalloc на прогреве (трассировка "
            "замедляет прогрев; в медиану проходов не входит)",
            "ускорение не заявляется: speedup_claim=null",
            "доходность/netR не вычисляются",
        ],
    }
    out_dir.mkdir(parents=True, exist_ok=True)
    atomic_write(out_dir / "benchmark.json",
                 (json.dumps(result, sort_keys=True, indent=2,
                             ensure_ascii=False) + "\n").encode("utf-8"))
    print(f"benchmark: median read={med_read:.1f}ms "
          f"compute={med_compute:.1f}ms "
          f"({rows} bars) parity_match={parity['match']} -> "
          f"{(out_dir / 'benchmark.json').as_posix()}")
    if not parity["match"]:
        print("PARITY_MISMATCH: эталон оставлен Decimal-ветвью",
              file=sys.stderr)
    return 0


def _normalize_df(raw: pd.DataFrame) -> pd.DataFrame:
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
    return df[["open", "high", "low", "close", "volume"]]


def slice_df(df: pd.DataFrame, start: datetime, end: datetime) -> pd.DataFrame:
    return df.loc[(df.index >= pd.Timestamp(start))
                  & (df.index < pd.Timestamp(end))]


def load_bars_from_df(df: pd.DataFrame, symbol: str) -> tuple:
    bars: list = []
    for i, (ts, row) in enumerate(df.iterrows()):
        v = row["volume"]
        bars.append(Bar(
            symbol=symbol, tf=TF.M15, idx=i,
            open_ts=ts.to_pydatetime(),
            o=D(str(row["open"])), h=D(str(row["high"])),
            l=D(str(row["low"])), c=D(str(row["close"])),
            v=None if pd.isna(v) else D(str(v)),
            present_15m=1,
        ))
    return bars, df


# ------------------------------------------------------------------ CLI


def main(argv: Optional[list] = None) -> int:
    ap = argparse.ArgumentParser(
        prog="python -m scripts.inspect_range_zones",
        description="Инспектор T0B: 15 графиков или режим замера.")
    ap.add_argument("--manifest", required=True,
                    help="inputs/visual.json")
    ap.add_argument("--profile", required=True,
                    help="inputs/rz_t0.json")
    ap.add_argument("--symbols", nargs="+", default=["BTC", "ETH", "SOL"])
    ap.add_argument("--count", type=int, default=15)
    ap.add_argument("--benchmark", default=None, metavar="SYMBOL",
                    help="режим замера вместо графиков")
    ap.add_argument("--repeat", type=int, default=3)
    ap.add_argument("--out", required=True)
    args = ap.parse_args(argv)

    manifest_path = Path(args.manifest)
    profile_path = Path(args.profile)
    for p in (manifest_path, profile_path):
        if not p.exists():
            print(f"RZ_FATAL: file not found: {p}", file=sys.stderr)
            return 2
    out_dir = Path(args.out)
    if args.benchmark:
        return run_benchmark(manifest_path, profile_path, args.benchmark,
                             args.repeat, out_dir)
    return run_charts(manifest_path, profile_path, args.symbols,
                      args.count, out_dir)


if __name__ == "__main__":
    sys.exit(main())
