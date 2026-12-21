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
from market_structure.range_zones import range_engine as RE  # noqa: E402
from market_structure.range_zones import zone_engine as ZE  # noqa: E402
from market_structure.range_zones import candle_volume as CV  # noqa: E402
from market_structure.range_zones import scenarios as SC  # noqa: E402

SCHEMA_VERSION = 2
ALGORITHM_VERSION = "rz_t0b_closeflow_h4_1"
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

def load_instrument(manifest_path: Path, profile_path: Path,
                    symbol: str) -> dict:
    """Полный проверенный профиль инструмента из rz_t0.json (B01/B16).

    Тик обязателен (никакой подстановки ``tick=1``); режим DR — из профиля."""
    visual = load_json(manifest_path)
    profile = load_json(profile_path)
    ds = next((d for d in visual.get("datasets", [])
               if d.get("symbol") == symbol), None)
    if ds is None:
        raise ValueError(f"RZ_NO_DATASET: {symbol}")
    prof = next((i for i in profile.get("instruments", [])
                 if i.get("symbol") == symbol), None)
    if prof is None or not prof.get("tick_size"):
        raise ValueError(f"RZ_TICK_REQUIRED: {symbol} (B16: без подмены тика)")
    tick = D(str(prof["tick_size"]))
    if not tick.is_finite() or tick <= 0:
        raise ValueError(f"RZ_BAD_TICK: {symbol}")
    defaults = dict((profile.get("defaults") or {}).get("range_zone_config")
                    or {})
    kw = {}
    for k, v in defaults.items():
        if isinstance(v, str):
            try:
                kw[k] = D(v)
            except Exception:  # noqa: BLE001
                kw[k] = v
        elif isinstance(v, list):
            kw[k] = tuple(v)
        else:
            kw[k] = v
    kw["tick_size"] = tick
    kw["volume_kind"] = prof.get("volume_kind") or "unavailable"
    cfg = C.RangeZoneConfig(**kw)
    base_dir = manifest_path.parent
    ds_path = (base_dir / ds["path"]).resolve()
    return {
        "symbol": symbol,
        "dataset": ds,
        "profile": prof,
        "file_path": ds_path,
        "manifest_sha256": sha256_file(manifest_path),
        "profile_hash": profile.get("profile_hash"),
        "tick": tick,
        "tick_source": prof.get("tick_source"),
        "tick_estimated": bool(prof.get("estimated")),
        "tick_effective_from": prof.get("tick_effective_from"),
        "seg_sha256": sha256_file(ds_path),
        "segment_id": "seg",
        "config_hash": str(profile.get("profile_hash") or "")[:16] or "h",
        "cfg": cfg,
        "window": visual.get("window") or {},
        "warmup": visual.get("warmup") or {},
    }


def read_slots(path: Path, start: datetime, end: datetime):
    """Чтение 15m слотов [start, end): Decimal, UTC, порядок обязателен."""
    df = pd.read_parquet(path)
    if not isinstance(df.index, pd.DatetimeIndex):
        if "timestamp" in df.columns:
            df = df.set_index("timestamp")
        elif "open_time" in df.columns:
            df = df.set_index("open_time")
    if not isinstance(df.index, pd.DatetimeIndex):
        raise ValueError("RZ_SCHEMA_COLUMNS")
    if df.index.tz is None:
        df.index = df.index.tz_localize("UTC")
    else:
        df.index = df.index.tz_convert("UTC")
    if not df.index.is_monotonic_increasing:
        raise ValueError("RZ_UNSORTED")
    mask = (df.index >= pd.Timestamp(start)) & (df.index < pd.Timestamp(end))
    df = df.loc[mask]
    out = []
    for ts, row in df.iterrows():
        t = ts.to_pydatetime().astimezone(timezone.utc)
        v = row["volume"]
        out.append((TG.Slot15(
            open_ts=t,
            o=D(str(row["open"])), h=D(str(row["high"])),
            l=D(str(row["low"])), c=D(str(row["close"])),
            v=(None if pd.isna(v) else D(str(v))),
        ), t + TF15))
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


def _fractal_high(highs, i, l, r) -> bool:
    if i - l < 0 or i + r >= len(highs):
        return False
    v = highs[i]
    left = highs[i - l:i]
    right = highs[i + 1:i + r + 1]
    return all(v > x for x in left) and all(v > x for x in right)


def _fractal_low(lows, i, l, r) -> bool:
    if i - l < 0 or i + r >= len(lows):
        return False
    v = lows[i]
    left = lows[i - l:i]
    right = lows[i + 1:i + r + 1]
    return all(v < x for x in left) and all(v < x for x in right)


def run_pass(inst: dict, *, publish_from: datetime,
             spy=None) -> PassResult:
    """Единый проход по M15-слотам через CloseFlow на H4.

    Используется и генерацией графиков, и --benchmark (без рисования
    внутри). События публикуются только с H4-закрытий не раньше
    ``publish_from`` (после прогрева); сам прогрев прогоняется штатно."""
    cfg = inst["cfg"]
    sym = inst["symbol"]
    window = inst["window"]
    warmup = inst["warmup"]
    w_start = parse_iso(window["start_utc"])
    w_end = parse_iso(window["end_utc"])
    warm_start = parse_iso(warmup["start_utc"])
    pr = PassResult(symbol=sym, cfg=cfg, tick=str(inst["tick"]),
                    tick_source=str(inst["tick_source"]))

    flow = SC.CloseFlow(cfg, symbol=sym, tf=C.TF.H4,
                        segment_id=inst["segment_id"],
                        config_hash=inst["config_hash"])
    rng = RE.RangeEngine(cfg, symbol=sym, tf=C.TF.H4,
                         segment_id=inst["segment_id"],
                         config_hash=inst["config_hash"])
    candle = CV.CandleVolumeEvaluator(cfg)

    slots = read_slots(inst["file_path"], warm_start, w_end)

    # состояние H4/ям
    highs, lows = [], []
    h4_idx: dict = {}
    last_fh = None          # (i, price)
    last_fl = None
    consumed_fh = None
    consumed_fl = None
    last_atr = None
    tr_seed: list = []
    prev_close = None
    from market_structure.range_zones.time_gaps import true_range, next_atr
    active_zones: list = []          # [(engine, zone_obj, info)]
    archive_zones: list = []         # истёкшие роли: только аудит, не обходятся
    zone_meta: dict = {}
    recent_zone_events: dict = {}    # zone_id -> last state dict
    volumes: list = []

    def emit(kind: str, bar, payload: dict, *, idx: int):
        base = {
            "kind": kind, "symbol": sym, "tf": "H4",
            "segment_id": inst["segment_id"],
            "created_idx": payload.get("bos_idx") or payload.get("created_idx")
            or idx,
            "observed_idx": bar.idx,
            "observed_at_utc": iso(bar.open_ts + TF4H),
            "as_of_utc": iso(bar.open_ts + TF4H),
            "anchor_ref_ts": payload.get("anchor_ref_ts"),
            "range_id": payload.get("range_id"),
            "version": payload.get("version"),
            "zone_id": payload.get("zone_id"),
            "role_version": payload.get("role_version") or payload.get("version"),
            "cause_ids": [payload.get("cause_id") or "",
                          payload.get("cause") or ""],
            "test_no": payload.get("test_no"),
            "fill_pct": payload.get("fill_pct"),
            "fill_bucket": payload.get("fill_bucket"),
            "state": payload.get("state_after") or payload.get("after"),
            "reason_code": payload.get("reason_code") or payload.get("detail"),
            "htf_quality": dict(pr.last_htf),
            "tick": str(inst["tick"]),
            "tick_source": inst["tick_source"],
        }
        base.update(payload)
        base["event_id"] = C.record_id("ev", kind, sym, str(idx),
                                       str(base.get("cause", "")))
        pr.events.append(base)

    # -------- обработка закрытия H4
    def on_h4(bar: C.Bar, publish: bool):
        nonlocal last_fh, last_fl, consumed_fh, consumed_fl, last_atr, prev_close
        k = len(pr.h4)
        pr.h4.append(bar)
        pr.h4_times.append(bar.open_ts)
        pr.h4_atr.append(last_atr)
        h4_idx[bar.idx] = k
        if pr.first_h4_idx is None:
            pr.first_h4_idx = bar.idx
        pr.last_h4_idx = bar.idx
        highs.append(bar.h)
        lows.append(bar.l)
        fr_l, fr_r = cfg.fractal_lr
        # ATR (Wilder) по H4: сид из первых atr_len TR, затем сглаживание
        tr = true_range(bar.h, bar.l, prev_close)
        tr_seed.append(tr)
        if last_atr is None:
            if len(tr_seed) >= cfg.atr_len:
                last_atr = sum(tr_seed[:cfg.atr_len], D(0)) / cfg.atr_len
        else:
            last_atr = next_atr(last_atr, tr, cfg.atr_len)
        atr_before = pr.h4_atr[k]
        # фракталы
        if k - fr_r >= 0:
            i = k - fr_r
            if _fractal_high(highs, i, fr_l, fr_r):
                last_fh = (i, highs[i])
            if _fractal_low(lows, i, fr_l, fr_r):
                last_fl = (i, lows[i])
        # --- RangeEngine: BOS и события
        prev_snap = {
            "state": rng.state.value if rng.state is not None else None,
            "version": rng.version, "dr_low": rng.dr_low,
            "dr_high": rng.dr_high, "eq": rng.eq,
        }
        bos_events = None
        if atr_before is None:
            pass                      # ATR ещё не прогрет: BOS не решается
        elif last_fh is not None and bar.c > last_fh[1] and consumed_fh != last_fh:
            consumed_fh = last_fh
            i0, lvl = last_fh
            seg_lo = min(lows[i0:k + 1]); lo_i = i0 + lows[i0:k + 1].index(seg_lo)
            seg_hi = max(highs[i0:k + 1]); hi_i = i0 + highs[i0:k + 1].index(seg_hi)
            ep = (RE.AnchorEpisode(
                t=bar.idx, extreme_idx=bar.idx - (k - lo_i),
                extreme_price=seg_lo, kind="sweep", fill=D("0.5"),
                seg_high=seg_hi, seg_high_idx=bar.idx - (k - hi_i),
                seg_low=seg_lo, seg_low_idx=bar.idx - (k - lo_i)),)
            bos_events = rng.on_bos(bar, "up", lvl, f"t-fh-{bar.idx}", ep,
                                    atr_prev=atr_before)
        elif last_fl is not None and bar.c < last_fl[1] and consumed_fl != last_fl:
            consumed_fl = last_fl
            i0, lvl = last_fl
            seg_lo = min(lows[i0:k + 1]); lo_i = i0 + lows[i0:k + 1].index(seg_lo)
            seg_hi = max(highs[i0:k + 1]); hi_i = i0 + highs[i0:k + 1].index(seg_hi)
            ep = (RE.AnchorEpisode(
                t=bar.idx, extreme_idx=bar.idx - (k - hi_i),
                extreme_price=seg_hi, kind="sweep", fill=D("0.5"),
                seg_high=seg_hi, seg_high_idx=bar.idx - (k - hi_i),
                seg_low=seg_lo, seg_low_idx=bar.idx - (k - lo_i)),)
            bos_events = rng.on_bos(bar, "down", lvl, f"t-fl-{bar.idx}", ep,
                                    atr_prev=atr_before)
        evs = list(bos_events or [])
        if bos_events is None:
            evs.extend(rng.on_bar(bar, atr_prev=atr_before))
        snap = {
            "state": rng.state.value if rng.state is not None else None,
            "range_id": rng.range_id, "version": rng.version,
            "side": rng.side.value if rng.side else None,
            "dr_low": rng.dr_low, "dr_high": rng.dr_high, "eq": rng.eq,
            "anchor_ref_ts": iso(rng.anchor_ref_ts) if rng.anchor_ref_ts else None,
            "bos_idx": rng.bos_idx,
        }
        for e in evs:
            d = {
                "ev_kind": e.kind, "detail": e.detail,
                "range_id": e.range_id, "version": e.version,
                "side": e.side, "dr_low": e.dr_low, "dr_high": e.dr_high,
                "eq": e.eq, "cause_id": e.cause_id,
                "dr_break_mode": cfg.dr_break_mode,
                "state_after": snap["state"],
                "state_before": prev_snap["state"],
                "bounds_before": {"dr_low": prev_snap["dr_low"],
                                  "dr_high": prev_snap["dr_high"],
                                  "eq": prev_snap["eq"],
                                  "version": prev_snap["version"]},
                "anchor_ref_ts": snap["anchor_ref_ts"],
                "bos_idx": snap["bos_idx"],
            }
            if not publish:
                continue
            if e.kind == "CONTACT":
                emit("plain_dr", bar, dict(
                    d, cause=f"dr-{rng.range_id}-{rng.version}",
                    entry_allowed_from_utc=iso(bar.open_ts + TF4H)), idx=bar.idx)
            elif e.kind in ("EDGE_CANCEL", "EDGE_RESET", "WICK_EXPANSION",
                            "COMPLETED", "RANGE_INVALIDATED", "DEVIATING",
                            "RANGE_DEVIATION_RECLAIM", "EXPIRED",
                            "PARENT_LOST", "ANCHOR", "WAIT_PIVOT",
                            "SWEEP"):
                if e.kind == "ANCHOR" or e.kind == "SWEEP" or e.kind == "WAIT_PIVOT":
                    continue
                emit("stretch_or_break", bar,
                     dict(d, cause=f"st-{rng.range_id}-{e.kind}-{bar.idx}"), idx=bar.idx)
        # --- зоны: никогда не старше TTL в активном наборе (control №6)
        if k >= 2:
            a_mid = pr.h4_atr[k - 1]
            fvg = ZE.detect_fvg(pr.h4, k - 1, cfg, atr=a_mid)
            if fvg is not None:
                lo, hi = fvg
                side = C.Side.LONG if pr.h4[k].l > pr.h4[k - 2].h else C.Side.SHORT
                _add_zone("FVG", side, lo, hi, bar, k - 1, publish)
        ob = ZE.detect_ob(pr.h4, k, cfg, atr=atr_before)
        if ob is not None:
            lo, hi = ob
            side = C.Side.LONG if bar.c > bar.o else C.Side.SHORT
            _add_zone("OB", side, lo, hi, bar, k, publish)
        # --- обновление активных ролей: ровно один шаг на бар
        updates = 0
        still = []
        for eng, z, info in active_zones:
            step = eng.on_contact(bar)
            updates += 1
            pr.zone_steps += 1
            if step.event is not None:
                _zone_event(step, eng, info, bar, publish)
            zstate = step.zone.state
            if zstate in (C.ZoneState.INVALID, C.ZoneState.EXPIRED):
                archive_zones.append((eng, step.zone, info))
                info["dead"] = True
                continue
            still.append((eng, step.zone, info))
        active_zones[:] = still
        pr.archive_len = len(archive_zones)
        pr.updates_per_bar.append(updates)
        pr.max_updates_per_bar = max(pr.max_updates_per_bar, updates)
        # X-2 по паре H4 (k-1, k)
        if k >= 1:
            vols = [b.v for b in pr.h4[:-1]]
            sma = CV.CandleVolumeEvaluator.sma_base(vols, cfg.vol_sma_len)
            feats = candle.evaluate(pr.h4[k - 1], bar, C.Side.LONG,
                                    vol_base_prev=pr.h4[k - 1].v,
                                    vol_base_sma=sma)
            pr.x2[bar.idx] = {
                "volume_engulf_confirm": feats["volume_engulf_confirm"],
                "climax": feats["climax"],
                "body_ratio": feats["body_ratio"],
            }
        prev_close = bar.c

    def _add_zone(kind, side, lo, hi, bar, origin_k, publish):
        zid = C.record_id("zn", kind, sym, str(bar.idx), str(lo), str(hi))
        z = C.ZoneObject(
            symbol=sym, tf=C.TF.H4, created_idx=bar.idx, observed_idx=bar.idx,
            observed_at_utc=bar.open_ts + TF4H, as_of_utc=bar.open_ts + TF4H,
            segment_id=inst["segment_id"], config_hash=inst["config_hash"],
            zone_id=zid, role_version=1, origin_kind=C.ZoneKind(kind),
            zone_kind=C.ZoneKind(kind), side=side, lo=lo, hi=hi,
            state=C.ZoneState.ACTIVE,
            anchor_ref_ts=bar.open_ts, source_indices=(origin_k, k_now()),
            range_ref=None, first_active_idx=bar.idx + 1,
            expires_idx=bar.idx + cfg.zone_ttl, test_no=0, test_start=None,
            deviation_start=None, extreme=None,
            frozen_atr=pr.h4_atr[-1] if pr.h4_atr[-1] is not None else D("1"),
            break_run=0, break_idx=None, rearmed=False)
        eng = ZE.ZoneLifecycleEngine(cfg, z, symbol=sym, tf=C.TF.H4,
                                     segment_id=inst["segment_id"],
                                     config_hash=inst["config_hash"])
        info = {"zone_id": zid, "kind": kind, "side": side.value, "lo": lo,
                "hi": hi, "created_idx": bar.idx, "avail_idx": bar.idx,
                "avail_ts": iso(bar.open_ts + TF4H), "dead": False,
                "state": "ACTIVE", "role_version": 1, "fill_history": []}
        zone_meta[zid] = info
        active_zones.append((eng, z, info))
        # coinciding_zones: пересечение с живой противоположной моделью
        if publish:
            for zid2, inf2 in zone_meta.items():
                if zid2 == zid or inf2["kind"] == kind or inf2["dead"]:
                    continue
                if inf2["side"] != side.value:
                    continue
                if max(lo, inf2["lo"]) < min(hi, inf2["hi"]):
                    emit("coinciding_zones", bar, {
                        "cause": f"cz-{zid}-{zid2}",
                        "zones": [
                            {"zone_id": zid, "kind": kind,
                             "side": side.value, "lo": lo, "hi": hi,
                             "created_idx": bar.idx,
                             "avail_ts": info["avail_ts"],
                             "role_version": 1, "state": "ACTIVE"},
                            {"zone_id": zid2, "kind": inf2["kind"],
                             "side": inf2["side"], "lo": inf2["lo"],
                             "hi": inf2["hi"],
                             "created_idx": inf2["created_idx"],
                             "avail_ts": inf2["avail_ts"],
                             "role_version": 1,
                             "state": inf2["state"]}],
                        "entry_allowed_from_utc": iso(bar.open_ts + TF4H),
                    }, idx=bar.idx)
                    break

    def k_now():
        return len(pr.h4) - 1

    def _zone_event(step, eng, info, bar, publish):
        ev = step.event
        info["state"] = step.zone.state.value
        info["fill_history"].append(
            (bar.idx, None if ev.fill_pct is None else str(ev.fill_pct),
             ev.after.value, step.zone.test_no))
        if not publish:
            return
        base = {
            "cause": f"ze-{info['zone_id']}-{ev.reason_code}-{bar.idx}",
            "zone_id": info["zone_id"], "zone_kind": info["kind"],
            "side": ev.side.value if ev.side else info["side"],
            "role_version": ev.role_version or step.zone.role_version,
            "before": ev.before.value, "after": ev.after.value,
            "reason_code": ev.reason_code,
            "interaction_type": ev.interaction_type.value,
            "test_no": ev.test_no,
            "first_contact_idx": ev.first_contact_idx,
            "extreme": ev.extreme,
            "fill_pct": (None if ev.fill_pct is None else str(ev.fill_pct)),
            "fill_bucket": ev.fill_bucket,
            "break_idx": step.zone.break_idx,
            "zone_lo": info["lo"], "zone_hi": info["hi"],
            "x2": pr.x2.get(bar.idx),
            "entry_allowed_from_utc": iso(bar.open_ts + TF4H),
        }
        if ev.reason_code == "DEVIATION_RECLAIM":
            emit("deviation_reclaim", bar, base, idx=bar.idx)
        elif ev.reason_code == "FLIP_RETESTED":
            if (step.zone.break_idx is not None
                    and ev.first_contact_idx is not None
                    and step.zone.break_idx < ev.first_contact_idx
                    <= bar.idx):
                emit("break_retest", bar, base, idx=bar.idx)

    # -------- основной цикл по закрытым 15m-слотам
    for slot, T in slots:
        if spy is not None:
            spy(T, slot is not None)
        res = flow.on_slot(T, slot)
        for cl in res.closures:
            key = {"1h": "h1", "4h": "h4", "1d": "d1", "1w": "w1"}.get(
                cl.tf.value)
            if key:
                pr.closures[key] += 1
            q = (cl.quality or "").lower()
            if q in pr.closures:
                pr.closures[q] += 1
            if cl.tf in (C.TF.D1, C.TF.W1):
                partial = cl.bar.partial_htf_bucket if cl.bar is not None else None
                pr.last_htf["d1" if cl.tf is C.TF.D1 else "w1"] = {
                    "quality": cl.quality, "partial": partial,
                    "start_utc": iso(cl.bucket.start)}
                if cl.quality == "PARTIAL" or partial is True:
                    pr.htf_partial.append({"tf": cl.tf.value,
                                           "start_utc": iso(cl.bucket.start),
                                           "quality": cl.quality,
                                           "partial": partial})
            if cl.tf is C.TF.H4 and cl.bar is not None:
                pub = cl.bar.open_ts >= w_start
                on_h4(cl.bar, publish=pub)

    # plain_dr: действующий DR с двумя сторонами одной версии и без
    # растяжения/слома/девиации в подтверждающем эпизоде (следующий бар).
    by_ver: dict = {}
    for ev in pr.events:
        key = (ev.get("range_id"), ev.get("version"))
        by_ver.setdefault(key, []).append(ev)
    dirty = set()
    dirty_kinds = ("WICK_EXPANSION", "COMPLETED", "RANGE_INVALIDATED",
                   "DEVIATING", "EDGE_CANCEL", "EDGE_RESET", "EXPIRED",
                   "RANGE_DEVIATION_RECLAIM")
    for ev in pr.events:
        if ev["kind"] != "plain_dr":
            continue
        key = (ev.get("range_id"), ev.get("version"))
        nxt = [x for x in by_ver.get(key, [])
               if x["observed_idx"] == ev["observed_idx"] + 1
               and x is not ev]
        if any(x.get("ev_kind") in dirty_kinds for x in nxt):
            dirty.add(ev["event_id"])
        if ev.get("state_after") != "ACTIVE" or ev.get("dr_low") is None \
                or ev.get("dr_high") is None:
            dirty.add(ev["event_id"])
    pr.events = [e for e in pr.events if e["event_id"] not in dirty]

    # каноническая лента для сверки режимов
    pr.tape = sorted(
        [jdump({"e": ev["kind"], "i": ev["observed_idx"],
                "id": ev["event_id"], "s": ev.get("state_after") or ev.get("after")})
         for ev in pr.events])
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


def build_chart_events(pr: PassResult) -> list:
    """Преобразовать события прохода в кандидаты графиков (H4-индекс)."""
    out = []
    w_start_ts = None
    for i, t in enumerate(pr.h4_times):
        if pr.first_h4_idx is not None and pr.h4[i].open_ts >= pr.h4_times[0]:
            pass
    h4_ids = [b.idx for b in pr.h4]
    pos_of = {idx: i for i, idx in enumerate(h4_ids)}
    for ev in pr.events:
        idx = ev["observed_idx"]
        p = pos_of.get(idx)
        if p is None:
            continue
        kind = ev["kind"]
        lo = max(0, p - 50)
        hi = min(len(h4_ids) - 1, lo + DEFAULT_CHARTS - 1)
        lo = max(0, hi - DEFAULT_CHARTS + 1)
        side = ev.get("side") or None
        out.append(ChartEvent(
            event_id=ev["event_id"], chart_kind=kind,
            side=side or "NEUTRAL", idx=p,
            ts=pr.h4[p].open_ts + TF4H,
            window=(lo, hi),
            note=f"{kind} {ev.get('detail') or ev.get('reason_code') or ''}".strip(),
            payload=ev,
            extra={"h4_index": p, "h4_ids": h4_ids,
                   "entry_allowed_from_utc": ev.get("entry_allowed_from_utc"),
                   "x2": pr.x2.get(idx), "closes": []},
        ))
    return out


def select_charts(events: list, n_bars: int, warmup_end_idx: int,
                  per_kind_needed: int) -> tuple:
    """Детерминированный выбор первой неповторяющейся последовательности.

    Сортировка по доступности UTC, затем по каноническому ID; окна
    выбранных графиков не пересекаются; по одному виду — первая пригодная."""
    chosen = []
    chosen_windows = []

    def overlaps(a, b):
        return not (a[1] < b[0] or b[1] < a[0])

    ordered = sorted(events, key=lambda e: (e.ts, e.event_id))
    shortages = []
    for kind in CHART_KINDS:
        picked = 0
        for e in ordered:
            if e.chart_kind != kind:
                continue
            if e.idx < warmup_end_idx:
                continue
            if e.window[0] < warmup_end_idx:
                continue
            if any(overlaps(e.window, w) for w in chosen_windows):
                continue
            chosen.append(e)
            chosen_windows.append(e.window)
            picked += 1
            if picked >= per_kind_needed:
                break
        if picked < per_kind_needed:
            shortages.append(f"{kind}: {picked}/{per_kind_needed}")
    return chosen, shortages


# ------------------------------------------------------------- рендер PNG

def partial_days(idx) -> list:
    """Дни с числом 15m-меток, отличным от 96 (полный поток)."""
    out = []
    if len(idx) == 0:
        return out
    s = pd.Series(1, index=pd.DatetimeIndex(idx).tz_convert("UTC"))
    per_day = s.groupby(s.index.floor("D")).sum()
    for day, cnt in per_day.items():
        if int(cnt) != 96:
            out.append((day, int(cnt)))
    return out


def render_chart(*, h4: list, event: ChartEvent, out_path: Path,
                 window: tuple, zones: list, symbol: str,
                 profile: dict, x2: dict) -> dict:
    """Две панели (цена H4 и объём H4 по UTC), только причинные зоны,
    подписи разнесены по строкам без наложения (B06–B07)."""
    a, b = max(0, window[0]), min(len(h4) - 1, window[1])
    bars = h4[a:b + 1]
    n = len(bars)
    xs = list(range(n))
    fig, (ax, axv) = plt.subplots(
        2, 1, figsize=(14, 7.5), sharex=True,
        gridspec_kw={"height_ratios": [3, 1]})
    for i, br in enumerate(bars):
        o, h, l, c = float(br.o), float(br.h), float(br.l), float(br.c)
        col = "#1a7f37" if c >= o else "#c62828"
        ax.vlines(i, l, h, color=col, linewidth=0.9)
        ax.add_patch(Rectangle((i - 0.32, min(o, c)), 0.64,
                               max(abs(c - o), 1e-9), color=col, alpha=0.8))
        v = float(br.v) if br.v is not None else 0.0
        axv.bar(i, v, width=0.7,
                color="#1a7f37" if c >= o else "#c62828", alpha=0.7)
    # причинные зоны (только переданные; не «6 ближайших»)
    for z in zones:
        lo, hi = float(z["lo"]), float(z["hi"])
        for i, br in enumerate(bars):
            if br.idx >= z["avail_idx"] and a + i <= event.extra.get("h4_index", b) + 60:
                ax.add_patch(Rectangle(
                    (i - 0.4, lo), max(b - i + 0.8, 1), hi - lo,
                    facecolor="#1565c0", alpha=0.10, edgecolor="#1565c0",
                    linewidth=0.8))
    # границы DR и вертикальные метки
    p = event.payload
    lines = []
    for name, key, color in (("D", "dr_low", "#6a1b9a"),
                             ("U", "dr_high", "#6a1b9a"),
                             ("M", "eq", "#00695c")):
        v = p.get(key)
        if v is not None:
            ax.axhline(float(v), color=color, linewidth=0.9, linestyle="--")
            lines.append(f"{name}={v} (v{p.get('version')})")
    ev_pos = event.extra.get("h4_index", 0) - a
    if 0 <= ev_pos < n:
        ax.axvline(ev_pos, color="#212121", linewidth=1.0)
    anchor = p.get("anchor_ref_ts")
    if anchor:
        try:
            at = parse_iso(anchor)
            for i, br in enumerate(bars):
                if br.open_ts >= at:
                    ax.axvline(i, color="#8e24aa", linewidth=0.8, linestyle=":")
                    break
        except Exception:  # noqa: BLE001
            pass
    allowed = p.get("entry_allowed_from_utc")
    if allowed:
        try:
            at = parse_iso(allowed)
            for i, br in enumerate(bars):
                if br.open_ts + TF4H >= at:
                    ax.axvline(i, color="#ef6c00", linewidth=0.9, linestyle="-.")
                    break
        except Exception:  # noqa: BLE001
            pass
    # подписи — в свободных строках слева сверху, без наложения
    rows = [
        f"{symbol} H4 | {event.chart_kind} | {event.ts.strftime('%Y-%m-%d %H:%M')}Z | "
        f"pid={p.get('range_id') or p.get('zone_id') or ''} v{p.get('role_version') or p.get('version') or ''}",
        f"anchor_ref_ts={anchor or '—'} | observed_at={iso(event.ts)}",
    ]
    if lines:
        rows.append(" | ".join(lines))
    if p.get("state_after") or p.get("after"):
        rows.append(f"state={p.get('state_after') or p.get('after')} "
                    f"reason={p.get('reason_code') or p.get('detail') or ''} "
                    f"mode={p.get('dr_break_mode') or ''}")
    if x2:
        rows.append(f"X-2: confirm={x2.get('volume_engulf_confirm')} "
                    f"climax={x2.get('climax')}")
    rows.append(f"вход разрешён с: {allowed}" if allowed
                else "вход не разрешён (нет допуска)")
    for j, txt in enumerate(rows[:7]):
        ax.text(0.01, 0.97 - 0.055 * j, txt, transform=ax.transAxes,
                fontsize=7.2, va="top", ha="left",
                bbox=dict(facecolor="white", alpha=0.75, edgecolor="none",
                          pad=0.6))
    ax.set_title(f"{symbol} H4 — {event.chart_kind} — {event.event_id[:16]}")
    ax.set_ylabel("price")
    axv.set_ylabel("volume")
    axv.set_xlabel("H4 UTC")
    step = max(1, n // 8)
    axv.set_xticks(xs[::step])
    axv.set_xticklabels([bars[i].open_ts.strftime("%m-%d %H:%M")
                         for i in xs[::step]], rotation=30, fontsize=7)
    fig.tight_layout()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_path, dpi=90)
    plt.close(fig)
    return {
        "file": out_path.name,
        "window_start": iso(bars[0].open_ts),
        "window_end": iso(bars[-1].open_ts + TF4H),
        "bars": n,
    }


# ------------------------------------------------------------- листы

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
    rows = "\n".join(
        f"<tr><td>{c['file']}</td><td>{c['symbol']}</td><td>{c['kind']}</td>"
        f"<td>{c.get('event_id', '')}</td>"
        f"<td>{'SYNTHETIC' if c.get('synthetic') else 'REAL'}</td></tr>"
        for c in charts)
    body = f"""<!doctype html><meta charset="utf-8">
<title>T0B инспектор</title><h1>T0B · Протокол просмотра</h1>
<p>Статус: {protocol.get('status')}</p>
<p>Окно: {protocol.get('window_start')} .. {protocol.get('window_end')}</p>
<p>Графиков: {len(charts)}; недочёт: {protocol.get('shortages')}</p>
<table border=1><tr><th>файл</th><th>символ</th><th>вид</th>
<th>event_id</th><th>тип</th></tr>{rows}</table>"""
    return body.encode("utf-8")


# --------------------------------------------------------- один режим графиков

def run_charts(manifest_path: Path, profile_path: Path, symbols: list,
               count: int, out_dir: Path) -> int:
    visual = load_json(manifest_path)
    profile = load_json(profile_path)
    w_start = parse_iso(visual["window"]["start_utc"])
    w_end = parse_iso(visual["window"]["end_utc"])
    per_kind = max(1, count // max(1, len(symbols))) if count % 5 == 0 \
        else 1
    per_kind = max(1, count // (len(CHART_KINDS) * max(1, len(symbols))))
    charts = []
    all_events = []
    by_symbol = {}
    for sym in symbols:
        inst = load_instrument(manifest_path, profile_path, sym)
        pr = run_pass(inst, publish_from=w_start)
        by_symbol[sym] = (inst, pr)
        evs = build_chart_events(pr)
        # прогрев: индексы H4 до окна исключаются (warmup_end_idx в H4-позиции)
        evs = [e for e in evs if e.ts >= w_start]
        all_events.extend(evs)
    # per-kind по каждому символу: первая неповторяющаяся последовательность
    chosen = []
    shortages = []
    for sym in symbols:
        inst, pr = by_symbol[sym]
        evs = [e for e in all_events if e.payload.get("symbol") == sym]
        chosen_s, short_s = select_charts(evs, DEFAULT_CHARTS, 0, per_kind)
        chosen.extend((sym, e) for e in chosen_s)
        shortages.extend(f"{sym}:{s}" for s in short_s)
    protocol = {
        "status": "PENDING_REVIEW" if not shortages else "BLOCKED",
        "window_start": iso(w_start), "window_end": iso(w_end),
        "shortages": shortages,
    }
    sel_ids = {e.event_id for _, e in chosen}
    events_doc = {
        "schema_version": SCHEMA_VERSION,
        "algorithm_version": ALGORITHM_VERSION,
        "manifest_sha256": sha256_file(manifest_path),
        "profile_sha256": sha256_file(profile_path),
        "profile_hash": profile.get("profile_hash"),
        "window": visual["window"],
        "warmup": visual["warmup"],
        "counts": {"selected": len(chosen), "shortages": shortages},
        "events": [e.payload for _, e in chosen],
        "profile_quality": {
            sym: {"tick": str(by_symbol[sym][0]["tick"]),
                  "tick_source": by_symbol[sym][0]["tick_source"],
                  "estimated": by_symbol[sym][0]["tick_estimated"],
                  "htf_partial": by_symbol[sym][1].htf_partial}
            for sym in symbols},
    }
    atomic_write(out_dir / "events.json",
                 (json.dumps(jsonable(events_doc), sort_keys=True, indent=2,
                             ensure_ascii=False) + "\n").encode("utf-8"))
    index_rows = []
    for sym, e in chosen:
        inst, pr = by_symbol[sym]
        out_png = out_dir / f"{sym.replace('/', '_')}_{e.chart_kind}_{e.event_id[:8]}.png"
        # причинные зоны: только относящиеся к событию
        zones = []
        p = e.payload
        if e.chart_kind == "coinciding_zones":
            for z in p.get("zones", []):
                zz = dict(z)
                zz["avail_idx"] = p.get("observed_idx", e.idx)
                zones.append(zz)
        elif p.get("zone_id"):
            zones.append({"zone_id": p["zone_id"], "lo": p.get("zone_lo"),
                          "hi": p.get("zone_hi"), "kind": p.get("zone_kind"),
                          "avail_idx": p.get("observed_idx", e.idx)})
        info = render_chart(h4=pr.h4, event=e, out_path=out_png,
                            window=e.window, zones=zones, symbol=sym,
                            profile=inst["profile"], x2=pr.x2.get(e.payload.get("observed_idx")))
        row = {"file": info["file"], "symbol": sym, "kind": e.chart_kind,
               "synthetic": False, "event_id": e.event_id,
               "side": e.side, "idx": e.idx, "ts": e.ts.isoformat(),
               "note": e.note, "window": list(e.window)}
        index_rows.append(row)
    status = "PENDING_REVIEW" if not shortages and \
        len(index_rows) == len(symbols) * len(CHART_KINDS) else "BLOCKED"
    protocol["status"] = status
    atomic_write(out_dir / "index.html",
                 build_index_html(index_rows, protocol))
    atomic_write(out_dir / "review.md", build_review_md(index_rows, status=status))
    print(f"charts: {len(index_rows)} (real={len(index_rows)} synthetic=0) -> "
          f"{out_dir.as_posix()}")
    if shortages or status == "BLOCKED":
        return EXIT_NOT_READY
    return EXIT_OK


# ------------------------------------------------------------- benchmark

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


def _fmt_key(d):
    return jdump(d)


def run_benchmark(manifest_path: Path, profile_path: Path, symbol: str,
                  repeat: int, out_dir: Path) -> int:
    visual = load_json(manifest_path)
    profile = load_json(profile_path)
    inst = load_instrument(manifest_path, profile_path, symbol)
    w_start = parse_iso(visual["window"]["start_utc"])
    w_end = parse_iso(visual["window"]["end_utc"])
    warm_start = parse_iso(visual["warmup"]["start_utc"])

    def one_pass():
        t0 = time.perf_counter()
        slots = read_slots(inst["file_path"], warm_start, w_end)
        read_ms = (time.perf_counter() - t0) * 1000.0
        n_rows = len(slots)
        flow = SC.CloseFlow(inst["cfg"], symbol=symbol, tf=C.TF.H4,
                            segment_id=inst["segment_id"],
                            config_hash=inst["config_hash"])
        c_rd = {"h1": 0, "h4": 0, "d1": 0, "w1": 0}
        t1 = time.perf_counter()
        warm_n = 0
        for slot, T in slots:
            if T <= w_start:
                flow.on_slot(T, slot)
                warm_n += 1
        warm_ms = (time.perf_counter() - t1) * 1000.0
        t2 = time.perf_counter()
        comp_n = 0
        c_rd = {"h1": 0, "h4": 0, "d1": 0, "w1": 0}
        for slot, T in slots:
            if T <= w_start:
                continue
            res = flow.on_slot(T, slot)
            comp_n += 1
            for cl in res.closures:
                k = {"1h": "h1", "4h": "h4", "1d": "d1", "1w": "w1"}.get(cl.tf.value)
                if k:
                    c_rd[k] += 1
        comp_ms = (time.perf_counter() - t2) * 1000.0
        return {"read_ms": read_ms, "warmup_ms": warm_ms,
                "compute_ms": comp_ms, "total_ms": read_ms + warm_ms + comp_ms,
                "rows": n_rows, "warm_slots": warm_n, "comp_slots": comp_n,
                "closures": c_rd}

    # 1 разогрев процесса вне медианы (полный проход)
    one_pass()
    passes = [one_pass() for _ in range(repeat)]
    # событийный проход для счётчиков/ленты (тот же CloseFlow)
    t0 = time.perf_counter()
    tracemalloc.start()
    pr = run_pass(inst, publish_from=w_start)
    ta = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    pass_ev_ms = (time.perf_counter() - t0) * 1000.0

    def med(vals):
        s = sorted(vals)
        n = len(s)
        return s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2.0

    ev_kinds = {}
    for e in pr.events:
        ev_kinds[e["kind"]] = ev_kinds.get(e["kind"], 0) + 1
    tape_hash = hashlib.sha256("\n".join(pr.tape).encode("utf-8")).hexdigest()
    parity = parity_suite()
    fixed = {
        "file_sha256": inst["seg_sha256"],
        "manifest_sha256": inst["manifest_sha256"],
        "profile_hash": inst["profile_hash"],
        "rows": visual["warmup"]["bars"],
        "window": visual["window"],
        "warmup": visual["warmup"],
        "interval": {"start_utc": iso(w_start), "end_utc": iso(w_end)},
        "tick_size": str(inst["tick"]),
        "tick_estimated": inst["tick_estimated"],
        "dr_break_mode": inst["cfg"].dr_break_mode,
        "versions": {"python": sys.version.split()[0],
                     "pandas": pd.__version__},
        "cpu": {"logical_cores": os.cpu_count() or 1},
    }
    # Закрытия H1/H4/D1/W1 — строго в окне измерения (после прогрева);
    # качество корзин — по всему проходу (прогрев + окно).
    closures = dict(passes[0]["closures"])
    for q in ("full", "partial", "missing", "reset"):
        closures[q] = pr.closures[q]
    doc = {
        "schema_version": SCHEMA_VERSION,
        "algorithm_version": ALGORITHM_VERSION,
        "symbol": symbol,
        "fixed": fixed,
        "input_15m_rows": passes[0]["rows"],
        "passes": {
            "repeat": repeat,
            "read_ms": [round(p["read_ms"], 3) for p in passes],
            "warmup_ms": [round(p["warmup_ms"], 3) for p in passes],
            "compute_ms": [round(p["compute_ms"], 3) for p in passes],
            "total_ms": [round(p["total_ms"], 3) for p in passes],
            "median_read_ms": round(med([p["read_ms"] for p in passes]), 3),
            "median_warmup_ms": round(med([p["warmup_ms"] for p in passes]), 3),
            "median_compute_ms": round(med([p["compute_ms"] for p in passes]), 3),
            "median_total_ms": round(med([p["total_ms"] for p in passes]), 3),
            "candles_per_sec_compute": round(
                passes[0]["comp_slots"] / max(passes[0]["compute_ms"] / 1000.0, 1e-9), 1),
            "m15_per_sec_compute": round(
                passes[0]["comp_slots"] / max(passes[0]["compute_ms"] / 1000.0, 1e-9), 1),
            "h4_per_sec_compute": round(
                passes[0]["closures"]["h4"] / max(passes[0]["compute_ms"] / 1000.0, 1e-9), 2),
            "warmup_slots": passes[0]["warm_slots"],
            "window_slots": passes[0]["comp_slots"],
        },
        "closures": closures,
        "events_by_kind": ev_kinds,
        "active_visits": pr.zone_steps,
        "zone_steps": pr.zone_steps,
        "max_updates_per_bar": pr.max_updates_per_bar,
        "memory": {"peak_bytes": int(ta[1]),
                   "method": "tracemalloc peak в событийном проходе CloseFlow"},
        "parity": parity,
        "speedup_claim": None,
        "feed_hash": tape_hash,
        "events_pass_ms": round(pass_ev_ms, 3),
        "notes": "один и тот же проход CloseFlow(on H4) в обоих режимах; "
                 "total = медиана попарных сумм read+warmup+compute одного "
                 "прохода; полного float64-прохода ленты нет",
    }
    atomic_write(out_dir / "benchmark.json",
                 (json.dumps(jsonable(doc), sort_keys=True, indent=2,
                             ensure_ascii=False) + "\n").encode("utf-8"))
    print(f"benchmark: median read={doc['passes']['median_read_ms']}ms "
          f"warmup={doc['passes']['median_warmup_ms']}ms "
          f"compute={doc['passes']['median_compute_ms']}ms "
          f"(rows={doc['input_15m_rows']} h4={closures['h4']}) "
          f"parity_match={parity['match']} -> {out_dir.as_posix()}")
    return EXIT_OK


# ------------------------------------------------------------------ CLI

def main(argv: Optional[list] = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m scripts.inspect_range_zones")
    ap.add_argument("--manifest", required=True)
    ap.add_argument("--profile", required=True)
    ap.add_argument("--benchmark", default=None)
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
            return run_benchmark(mp, pp, sym, max(1, args.repeat), out_dir)
        syms = [s if "/" in s else f"{s.upper()}/USDT" for s in args.symbols]
        return run_charts(mp, pp, syms, args.count, out_dir)
    except ValueError as e:
        print(f"RZ_FATAL: {e}", file=sys.stderr)
        return EXIT_FATAL


if __name__ == "__main__":
    sys.exit(main())
