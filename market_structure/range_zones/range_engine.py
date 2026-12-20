"""Раздел 3.2/3.3 ТЗ: фракталы, BOS с замороженной целью, RangeEngine.

Только чистые детекторы и детерминированный автомат. Никакого I/O,
системных часов, случайных чисел и глобального config.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime
from decimal import Decimal as D
from typing import Optional, Sequence

from .contracts import (
    Bar, Interaction, RangeState, RangeZoneConfig, Side, TF, record_id,
)

__all__ = [
    "fractal_low", "fractal_high", "true_fractal_low", "true_fractal_high",
    "bos_level_ready", "bos_confirmed", "AnchorEpisode", "RangeEvent",
    "RangeEngine",
]


# ------------------------------------------------------------- фракталы 3.2


def fractal_low(lows: Sequence[D], i: int, l: int, r: int,
                rightmost: bool = False) -> bool:
    """Фрактал-минимум окна (l,r). Строгое неравенство справа всегда;
    в rightmost равенство допустимо только слева (i-l..i-1)."""
    if i - l < 0 or i + r + 1 > len(lows):
        return False
    left = min(lows[i - l:i])
    right = min(lows[i + 1:i + r + 1])
    me = lows[i]
    left_ok = me <= left if rightmost else me < left
    return left_ok and me < right


def fractal_high(highs: Sequence[D], i: int, l: int, r: int,
                 rightmost: bool = False) -> bool:
    """Фрактал-максимум: равенство слева допустимо только в rightmost."""
    if i - l < 0 or i + r + 1 > len(highs):
        return False
    left = max(highs[i - l:i])
    right = max(highs[i + 1:i + r + 1])
    me = highs[i]
    left_ok = me >= left if rightmost else me > left
    return left_ok and me > right


def true_fractal_low(lows: Sequence[D], i: int, l: int, r: int,
                     rightmost: bool = False) -> bool:
    """Доступность: признак известен только с закрытия i+r."""
    return fractal_low(lows, i, l, r, rightmost)


def true_fractal_high(highs: Sequence[D], i: int, l: int, r: int,
                      rightmost: bool = False) -> bool:
    return fractal_high(highs, i, l, r, rightmost)


# ------------------------------------------------------------------- BOS 3.2


def bos_level_ready(level: Optional[D], impulse_idx: int,
                    frozen_level: Optional[D], frozen_leg: Optional[str],
                    target_id: str) -> tuple:
    """Заморозка последнего непогашенного уровня до открытия импульса m.

    В пределах одной ноги уровень не меняется; новая цель — новый target_id.
    """
    if frozen_level is not None and frozen_leg == target_id:
        return frozen_level, frozen_leg
    if level is None:
        raise ValueError("RZ_NO_BOS_LEVEL")
    return level, target_id


def bos_confirmed(close: D, open_: D, high: D, low: D, bh: D, bl: D,
                  level: D, atr_prev: Optional[D], cfg: RangeZoneConfig,
                  direction: str, *, buf_override: Optional[D] = None,
                  require_cross: Optional[bool] = None) -> bool:
    """BOS по закрытию: C[k] > F+δ (вверх) / C[k] < F-δ (вниз).

    δ = bos_buf_atr·ATR[k-1]; для 4h применяется h4_bos_buf_atr, если задан.
    Полное тело: BL[k]>F+δ / BH[k]<F-δ. Равенство не проходит.
    require_cross (gap_bos=require_cross) дополнительно требует
    O[k]≤F вверх или O[k]≥F вниз; гэп без пересечения погашает цель
    без сигнала.
    """
    if atr_prev is None or atr_prev <= 0:
        raise ValueError("RZ_ATR_REQUIRED")
    buf = buf_override if buf_override is not None else cfg.bos_buf_atr
    delta = buf * atr_prev
    if direction == "up":
        if close <= level + delta:
            return False
        if cfg.bos_ref.endswith("full_body") and bl <= level + delta:
            return False
        if require_cross is None:
            require_cross = cfg.gap_bos == "require_cross"
        if require_cross and open_ > level:
            return False
        return True
    if direction == "down":
        if close >= level - delta:
            return False
        if cfg.bos_ref.endswith("full_body") and bh >= level - delta:
            return False
        if require_cross is None:
            require_cross = cfg.gap_bos == "require_cross"
        if require_cross and open_ < level:
            return False
        return True
    raise ValueError("RZ_BAD_DIRECTION")


# ------------------------------------------------------- опорные эпизоды 3.3


@dataclass(frozen=True)
class AnchorEpisode:
    """Эпизод опоры, завершённый до пробоя b."""
    t: int                       # бар возврата (закрытие эпизода)
    extreme_idx: int             # бар экстремума на эпизоде
    extreme_price: D
    kind: str                    # "fvg" | "sweep" | "contact"
    fill: D = D("0")             # глубина теста опоры (anchor_min_fill)
    broken: bool = False         # опора сломана до b
    object_id: str = ""

    def sort_key(self, tie: str) -> tuple:
        # Базово: самый поздний t, затем поздний бар экстремума, затем ID.
        return (self.t, self.extreme_idx, self.object_id)


@dataclass(frozen=True)
class RangeEvent:
    kind: str                    # Interaction.value или служебная метка
    idx: int
    range_id: str
    version: int
    side: Optional[str] = None
    detail: str = ""
    dr_low: Optional[D] = None
    dr_high: Optional[D] = None
    eq: Optional[D] = None
    cause_id: str = ""


# ------------------------------------------------------------ RangeEngine


@dataclass
class _Internal:
    pass


class RangeEngine:
    """Автомат диапазонов (раздел 3.3).

    Один шаг принимает закрытый бар и возвращает следующее состояние и
    упорядоченные события. Состояние неизменяемое снаружи: on_bar возвращает
    новый список событий и обновляет атрибуты детерминированно.
    """

    def __init__(self, cfg: RangeZoneConfig, *, symbol: str, tf: TF,
                 segment_id: str, config_hash: str) -> None:
        self.cfg = cfg
        self.symbol = symbol
        self.tf = TF(tf)
        self.segment_id = segment_id
        self.config_hash = config_hash
        self.state = RangeState.SEEK
        self.version = 1
        self.side: Optional[Side] = None
        self.dr_low: Optional[D] = None
        self.dr_high: Optional[D] = None
        self.eq: Optional[D] = None
        self.low_idx: Optional[int] = None
        self.high_idx: Optional[int] = None
        self.bos_idx: Optional[int] = None
        self.left_low_id: Optional[str] = None
        self.left_high_id: Optional[str] = None
        self.pending_since: Optional[int] = None
        self.expires_idx: Optional[int] = None
        self.anchor_ref_ts: Optional[datetime] = None
        self.parent_ref: Optional[tuple] = None
        self.transition: Optional[Interaction] = None
        self.cause_id = ""
        self.range_id = ""
        # цикл BOS
        self._cycle_dir: Optional[str] = None
        self._cycle_count = 0
        self._consumed_targets: set = set()
        # растяжение
        self._stretch_from: Optional[int] = None
        self._missing_edge: Optional[str] = None   # "high" | "low" | "both"
        # Фиксированный (опорный) край: касание его подтверждает активацию.
        self._fixed_edge: Optional[str] = None
        # Когда оба края дотянуты из баров (случай без опоры).
        self._both_established_at: Optional[int] = None
        # Опора, ожидающая подтверждения правыми барами (WAIT_PIVOT).
        self._pending_anchor: Optional[AnchorEpisode] = None
        self._pending_u: Optional[D] = None
        self._pending_d: Optional[D] = None
        # контекст родителя (каскад)
        self._parent_lost = False
        self._parent_contact_done = False
        self._events: list = []

    # ------------------------------------------------------------- утилиты

    def _emit(self, kind: str, idx: int, detail: str = "",
              cause_id: str = "") -> RangeEvent:
        ev = RangeEvent(
            kind=kind, idx=idx, range_id=self.range_id,
            version=self.version,
            side=self.side.value if self.side else None,
            detail=detail, dr_low=self.dr_low, dr_high=self.dr_high,
            eq=self.eq, cause_id=cause_id or self.cause_id,
        )
        return ev

    def _recompute_eq(self) -> None:
        if self.dr_low is not None and self.dr_high is not None:
            self.eq = (self.dr_low + self.dr_high) / 2

    def _new_range_id(self, bos_idx: int, side: Side,
                      target_id: str) -> str:
        return record_id("range", self.symbol, self.tf.value,
                         self.segment_id, side.value,
                         str(self.anchor_ref_ts), target_id, str(bos_idx))

    # --------------------------------------------------------- вход событий

    def note_parent(self, parent_ref: Optional[tuple],
                    lost: bool) -> None:
        """Родительский контекст (каскад). lost=True — родитель потерян."""
        self.parent_ref = parent_ref
        self._parent_lost = lost
        if lost and self.state is RangeState.WAIT_PARENT:
            self.state = RangeState.SEEK
            self.cause_id = "PARENT_LOST"

    def note_parent_contact(self) -> None:
        """Закрытый контакт родителя (1d) зафиксирован."""
        self._parent_contact_done = True

    # ------------------------------------------------------------- BOS

    def on_bos(self, bar: Bar, direction: str, level: D,
               target_id: str, episodes: Sequence[AnchorEpisode],
               left_low_id: Optional[str] = None,
               left_high_id: Optional[str] = None,
               atr_prev: Optional[D] = None,
               buf_override: Optional[D] = None) -> list:
        """Пробой: заморозка цели, цикл, выбор опоры и переходы SEEK."""
        out: list = []
        if target_id in self._consumed_targets and \
                self.state not in (RangeState.SEEK, RangeState.COMPLETED):
            return out
        if not bos_confirmed(bar.c, bar.o, bar.h, bar.l,
                             max(bar.o, bar.c), min(bar.o, bar.c),
                             level, atr_prev, self.cfg, direction,
                             buf_override=buf_override):
            return out
        # Цикл: противоположный BOS обнуляет серию.
        if self._cycle_dir is not None and self._cycle_dir != direction:
            self._cycle_count = 0
            self._cycle_dir = None
        if self._cycle_dir is None:
            self._cycle_dir = direction
            self._cycle_count = 1
        elif self._cycle_count < self.cfg.cycle_bos_count:
            self._cycle_count += 1
        self._consumed_targets.add(target_id)
        self.bos_idx = bar.idx
        self.cause_id = record_id("bos", target_id, str(bar.idx))
        if self._cycle_count < self.cfg.cycle_bos_count:
            return out  # нужна серия разных целей того же направления

        side = Side.LONG if direction == "up" else Side.SHORT
        self.side = side
        self.left_low_id = left_low_id
        self.left_high_id = left_high_id
        self.anchor_ref_ts = bar.open_ts
        # Выбор опорного эпизода (last_interaction_stretch и др.)
        anchor = self._select_anchor(episodes)
        if anchor is None:
            self.state = RangeState.PENDING_STRETCH
            self._stretch_from = bar.idx
            self._missing_edge = "both"
            self._fixed_edge = None
            self._both_established_at = None
            self._pending_anchor = None
            self.dr_low = None
            self.dr_high = None
            self.eq = None
            self.pending_since = bar.idx
            out.append(self._emit(Interaction.SWEEP.value, bar.idx,
                                  "no_anchor"))
            return out
        self.range_id = self._new_range_id(bar.idx, side, target_id)
        if anchor.extreme_idx >= bar.idx:
            self.state = RangeState.WAIT_PIVOT
            self._pending_anchor = anchor
            self.pending_since = bar.idx
            self.expires_idx = bar.idx + self.cfg.stretch_ttl
            out.append(self._emit("WAIT_PIVOT", bar.idx, "right_bars"))
            return out
        # Границы по экстремуму выбранного эпизода.
        self._set_bounds_from_anchor(anchor, side)
        self.low_idx = anchor.extreme_idx if side is Side.SHORT else None
        self.high_idx = anchor.extreme_idx if side is Side.LONG else None
        self.pending_since = bar.idx
        self.expires_idx = bar.idx + self.cfg.stretch_ttl
        # Контакт левой стороны уже доказан опорой; ждём второй контакт.
        self.state = RangeState.PENDING_STRETCH
        self._stretch_from = bar.idx
        self._both_established_at = None
        out.append(self._emit("ANCHOR", bar.idx, anchor.kind))
        return out

    def _select_anchor(self,
                       episodes: Sequence[AnchorEpisode]) -> Optional[AnchorEpisode]:
        """last_interaction_stretch: эпизоды после подтверждения опорной
        цели, завершённые до пробоя; исключить сломанные опоры и тесты
        мельче anchor_min_fill. Базово — самый поздний t, затем поздний
        экстремум, затем минимальный канонический ID."""
        b = self.bos_idx if self.bos_idx is not None else 0
        cands = [e for e in episodes
                 if e.t <= b and not e.broken
                 and e.fill >= self.cfg.anchor_min_fill]
        if not cands:
            if self.cfg.no_rebalance_fallback == "off" or \
                    self.cfg.fallback_exempt:
                return None
            return self._fallback_anchor(episodes, b)
        if self.cfg.test_selector == "extreme":
            if self.side is Side.SHORT or self._cycle_dir == "down":
                return min(cands, key=lambda e: (e.extreme_price,
                                                 e.extreme_idx))
            return max(cands, key=lambda e: (e.extreme_price, -e.extreme_idx))
        cands.sort(key=lambda e: (e.t, e.extreme_idx, e.object_id),
                   reverse=True)
        # reverse по ID не детерминирован по «минимальному ID» — уточняем:
        top = [c for c in cands if (c.t, c.extreme_idx) ==
               (cands[0].t, cands[0].extreme_idx)]
        return min(top, key=lambda e: e.object_id)

    def _fallback_anchor(self, episodes: Sequence[AnchorEpisode],
                         b: int) -> Optional[AnchorEpisode]:
        mode = self.cfg.no_rebalance_fallback
        if mode == "off":
            return None
        if mode == "bos_bar":
            return AnchorEpisode(t=b, extreme_idx=b,
                                 extreme_price=D(0), kind="bos_bar")
        if mode == "first_fvg":
            fvgs = [e for e in episodes if e.kind == "fvg"]
            if not fvgs:
                return None
            return min(fvgs, key=lambda e: e.t)
        if mode == "last_opposite":
            if not episodes:
                return None
            return max(episodes, key=lambda e: e.t)
        if mode == "leg_base":
            if not episodes:
                return None
            return min(episodes, key=lambda e: e.extreme_idx)
        return None

    def _set_bounds_from_anchor(self, anchor: AnchorEpisode,
                                side: Side) -> None:
        """Границы вверх: D=L[a], U=max(H[a..b]); вниз зеркально.
        Здесь хранится только выбранный край опоры — верх дотягивается
        растяжением (PENDING_STRETCH)."""
        if side is Side.LONG:
            self.dr_low = anchor.extreme_price
            self._missing_edge = "high"
            self._fixed_edge = "low"
            self._pending_u = None
        else:
            self.dr_high = anchor.extreme_price
            self._missing_edge = "low"
            self._fixed_edge = "high"
            self._pending_d = None

    # -------------------------------------------------------------- бары

    def on_bar(self, bar: Bar, atr_prev: Optional[D] = None) -> list:
        """Шаг по закрытому бару собственного ТФ. Возвращает события."""
        out: list = []
        self._events = out
        st = self.state
        if st in (RangeState.INVALIDATED, RangeState.EXPIRED,
                  RangeState.COMPLETED):
            out.extend(self._on_terminal_bar(bar))
            return out
        if st is RangeState.WAIT_PARENT:
            out.extend(self._on_wait_parent(bar))
            return out
        if st in (RangeState.PENDING_STRETCH, RangeState.WAIT_PIVOT):
            out.extend(self._on_pending_bar(bar))
            return out
        if st is RangeState.ACTIVE:
            out.extend(self._on_active_bar(bar))
            return out
        if st is RangeState.DEVIATING:
            out.extend(self._on_deviating_bar(bar))
            return out
        if st is RangeState.SEEK:
            out.extend(self._on_seek_bar(bar))
        return out

    # -- SEEK: ничего не ждём, кроме новых BOS (on_bos вызывается снаружи)
    def _on_seek_bar(self, bar: Bar) -> list:
        return []

    # -- PENDING_STRETCH / WAIT_PIVOT
    def _on_pending_bar(self, bar: Bar) -> list:
        out: list = []
        if self.state is RangeState.WAIT_PIVOT:
            # Таймаут ожидания правых баров опоры.
            if self.expires_idx is not None and bar.idx > self.expires_idx:
                self.state = RangeState.EXPIRED
                out.append(self._emit(Interaction.EXPIRED.value, bar.idx,
                                      "pivot_timeout"))
                return out
            # Подтверждение опоры правыми барами -> растяжение.
            if self._pending_anchor is None:
                return out
            need = self._pending_anchor.extreme_idx + self.cfg.fractal_lr[1]
            if bar.idx < need:
                return out
            anchor = self._pending_anchor
            self._pending_anchor = None
            self._set_bounds_from_anchor(anchor, self.side)
            self.state = RangeState.PENDING_STRETCH
            self._stretch_from = bar.idx
            out.append(self._emit("WAIT_PIVOT", bar.idx,
                                  "pivot_confirmed"))
        # Потеря родителя или обратный BOS — отмена до проверки контакта.
        if self._parent_lost:
            self.state = RangeState.SEEK
            out.append(self._emit("PARENT_LOST", bar.idx))
            return out
        # Растяжение недостающего края по экстремумам баров.
        if self._missing_edge in ("high", "both"):
            if self.dr_high is None:
                self.dr_high = bar.h
            else:
                self.dr_high = max(self.dr_high, bar.h)
        if self._missing_edge in ("low", "both"):
            if self.dr_low is None:
                self.dr_low = bar.l
            else:
                self.dr_low = min(self.dr_low, bar.l)
        # Край дотянут из баров — считаем его установленным.
        if self._missing_edge is not None and \
                self.dr_low is not None and self.dr_high is not None:
            self._missing_edge = None
            if self._fixed_edge is None:
                self._both_established_at = bar.idx
        # Касание подтверждённого края (см. _touching_pending).
        touched = self._touching_pending(bar)
        if touched and self.dr_low is not None and self.dr_high is not None \
                and self._missing_edge is None:
            self._recompute_eq()
            self.state = RangeState.ACTIVE
            self.transition = Interaction.CONTACT
            out.append(self._emit(Interaction.CONTACT.value, bar.idx,
                                  "active"))
            return out
        # Дедлайн растяжения: k = b + stretch_ttl.
        if self._stretch_from is not None and \
                bar.idx == self._stretch_from + self.cfg.stretch_ttl:
            if self.dr_low is not None and self.dr_high is not None and \
                    self._touching_pending(bar):
                self._recompute_eq()
                self.state = RangeState.ACTIVE
                out.append(self._emit(Interaction.CONTACT.value, bar.idx,
                                      "stretch_deadline"))
            else:
                self.state = RangeState.EXPIRED
                out.append(self._emit(Interaction.EXPIRED.value, bar.idx,
                                      "stretch_ttl"))
            return out
        if self._stretch_from is not None and \
                bar.idx > self._stretch_from + self.cfg.stretch_ttl:
            self.state = RangeState.EXPIRED
            out.append(self._emit(Interaction.EXPIRED.value, bar.idx,
                                  "stretch_ttl"))
        return out

    def _touching_pending(self, bar: Bar) -> bool:
        """Касание подтверждённого края при активации диапазона.

        При наличии опоры активирует только касание опорного (фиксированного)
        края: растягиваемый край по построению входит в диапазон каждого
        бара. Без опоры (оба края из баров) — касание следующим баром после
        установки обоих краёв.
        """
        if self._fixed_edge == "low" and self.dr_low is not None:
            return bar.l <= self.dr_low <= bar.h
        if self._fixed_edge == "high" and self.dr_high is not None:
            return bar.l <= self.dr_high <= bar.h
        if self._both_established_at is not None \
                and bar.idx > self._both_established_at:
            return self._touching(bar)
        return False

    def _touching(self, bar: Bar) -> bool:
        """Касание подтверждённого края: диапазон бара пересекает край."""
        if self.dr_low is not None and bar.l <= self.dr_low <= bar.h:
            return True
        if self.dr_high is not None and bar.l <= self.dr_high <= bar.h:
            return True
        return False

    # -- ACTIVE
    def _on_active_bar(self, bar: Bar) -> list:
        out: list = []
        assert self.dr_low is not None and self.dr_high is not None
        bh, bl = max(bar.o, bar.c), min(bar.o, bar.c)
        above = bar.h > self.dr_high
        below = bar.l < self.dr_low
        # Выход закрытием — инвалидация/девиация.
        if self.side is Side.LONG and bar.c < self.dr_low:
            out.extend(self._break_or_deviate(bar, "below"))
            return out
        if self.side is Side.SHORT and bar.c > self.dr_high:
            out.extend(self._break_or_deviate(bar, "above"))
            return out
        # Гэп: открытие за краем, закрытие внутри — метка гэпа
        # (не отменяет расширение по тени).
        if bar.o < self.dr_low and self.dr_low <= bar.c <= self.dr_high:
            out.append(self._emit("GAP", bar.idx, "open_below"))
        if bar.o > self.dr_high and self.dr_low <= bar.c <= self.dr_high:
            out.append(self._emit("GAP", bar.idx, "open_above"))
        # Двойная тень / одинарная — WICK_EXPANSION.
        if above and below:
            if self.cfg.both_wicks == "pause":
                self.state = RangeState.SEEK
                self.version += 1
                out.append(self._emit(Interaction.EXPAND.value, bar.idx,
                                      "both_wicks_pause"))
            else:  # expand_both: оба края на тень, без входа на этом баре
                self.dr_high = bar.h
                self.dr_low = bar.l
                self._recompute_eq()
                self.version += 1
                out.append(self._emit(Interaction.EXPAND.value, bar.idx,
                                      "expand_both"))
            return out
        if above:
            self.dr_high = bar.h
            self._recompute_eq()
            self.version += 1
            out.append(self._emit(Interaction.EXPAND.value, bar.idx,
                                  "wick_high"))
            return out
        if below:
            self.dr_low = bar.l
            self._recompute_eq()
            self.version += 1
            out.append(self._emit(Interaction.EXPAND.value, bar.idx,
                                  "wick_low"))
            return out
        return out

    def _break_or_deviate(self, bar: Bar, where: str) -> list:
        out: list = []
        if self.cfg.dr_break_mode == "immediate":
            self.state = RangeState.INVALIDATED
            self.transition = Interaction.INVALID
            self.version += 1
            out.append(self._emit(Interaction.INVALID.value, bar.idx,
                                  f"close_{where}"))
            return out
        # reclaim_window -> DEVIATING со старыми краями.
        self.state = RangeState.DEVIATING
        self.transition = Interaction.RANGE_DEV
        self._deviation_start = bar.idx
        self.version += 1
        out.append(self._emit("DEVIATING", bar.idx, f"close_{where}"))
        return out

    # -- DEVIATING
    def _on_deviating_bar(self, bar: Bar) -> list:
        out: list = []
        d = getattr(self, "_deviation_start", None)
        assert d is not None
        deadline = d + self.cfg.max_dev_bars      # последний допустимый бар
        # Продолжение пробоя за пределом срока -> подтверждённая инвалидация.
        if self.side is Side.LONG and bar.c < self.dr_low:
            if bar.idx > deadline:
                self.state = RangeState.INVALIDATED
                self.transition = Interaction.INVALID
                out.append(self._emit(Interaction.INVALID.value, bar.idx,
                                      "dev_break"))
                return out
            # В пределах срока — терпимое отклонение.
            return out
        if self.side is Side.SHORT and bar.c > self.dr_high:
            if bar.idx > deadline:
                self.state = RangeState.INVALIDATED
                self.transition = Interaction.INVALID
                out.append(self._emit(Interaction.INVALID.value, bar.idx,
                                      "dev_break"))
                return out
            return out
        # Возврат к прежнему диапазону.
        if self.side is Side.LONG and bar.c >= self.dr_low:
            if bar.idx > deadline:
                # Недопустимый возврат без доказанного пробоя -> SEEK.
                self.state = RangeState.SEEK
                out.append(self._emit("DEV_EXPIRED", bar.idx,
                                      "late_reclaim"))
                return out
            self.state = RangeState.ACTIVE
            self.transition = Interaction.RANGE_DEV
            self.version += 1
            out.append(self._emit(Interaction.RANGE_DEV.value, bar.idx,
                                  "reclaim"))
            return out
        if self.side is Side.SHORT and bar.c <= self.dr_high:
            if bar.idx > deadline:
                self.state = RangeState.SEEK
                out.append(self._emit("DEV_EXPIRED", bar.idx,
                                      "late_reclaim"))
                return out
            self.state = RangeState.ACTIVE
            self.transition = Interaction.RANGE_DEV
            self.version += 1
            out.append(self._emit(Interaction.RANGE_DEV.value, bar.idx,
                                  "reclaim"))
            return out
        return out

    # -- терминальные состояния
    def _on_terminal_bar(self, bar: Bar) -> list:
        out: list = []
        if self.state is RangeState.COMPLETED and self.side is not None:
            # Перебитие по направлению: ищем следующую цель (on_bos снаружи).
            pass
        if self.state is RangeState.INVALIDATED:
            out.append(self._emit(Interaction.INVALID.value, bar.idx,
                                  "terminal"))
        return out

    def _on_wait_parent(self, bar: Bar) -> list:
        out: list = []
        if self._parent_lost:
            self.state = RangeState.SEEK
            out.append(self._emit("PARENT_LOST", bar.idx,
                                  "refuse_without_parent"))
        return out

    # ------------------------------------------------------ публикация версии

    def snapshot(self, bar: Bar) -> dict:
        """Неизменяемый снимок состояния для публикации новой версии."""
        return {
            "range_id": self.range_id,
            "version": self.version,
            "state": self.state,
            "side": self.side,
            "dr_low": self.dr_low,
            "dr_high": self.dr_high,
            "eq": self.eq,
            "anchor_ref_ts": self.anchor_ref_ts,
            "low_idx": self.low_idx,
            "high_idx": self.high_idx,
            "bos_idx": self.bos_idx,
            "left_low_id": self.left_low_id,
            "left_high_id": self.left_high_id,
            "pending_since": self.pending_since,
            "expires_idx": self.expires_idx,
            "transition": self.transition,
            "cause_id": self.cause_id,
            "parent_ref": self.parent_ref,
        }

    def complete(self, bar: Bar, new_side: Optional[Side] = None) -> list:
        """Завершение по направлению (COMPLETED)."""
        out: list = []
        self.state = RangeState.COMPLETED
        self.version += 1
        if new_side is not None:
            self.side = new_side
        out.append(self._emit("COMPLETED", bar.idx, "by_direction"))
        return out
