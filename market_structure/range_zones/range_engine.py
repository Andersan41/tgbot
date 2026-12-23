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
    Bar, Interaction, RangeState, RangeZoneConfig, Side, TF, as_utc, duration,
    record_id, _slot_open,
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
    # Движение от экстремума в единицах ATR до возврата (A03,
    # strongest_first). None — пустое окно, эпизод не участвует.
    strength: Optional[D] = None
    # Второй край участка [a..b]: D=L[a], U=max(H[a..b]) и обратно (A03).
    seg_high: Optional[D] = None
    seg_low: Optional[D] = None
    seg_high_idx: Optional[int] = None
    seg_low_idx: Optional[int] = None

    def sort_key(self, tie: str = "last") -> tuple:
        # Базово: самый поздний t, затем бар экстремума по extreme_tie
        # (по умолчанию поздний), затем минимальный канонический ID.
        ex = -self.extreme_idx if tie == "last" else self.extreme_idx
        return (-self.t, ex, self.object_id)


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
        # Бар, с которого подтверждение обеих сторон опоры достаточно (A03).
        self._pivot_need: Optional[int] = None
        # окно отклонения (reclaim_window, A06)
        self._atr_prev: Optional[D] = None          # A последнего BOS
        self._last_positive_atr: Optional[D] = None  # последний положительный ATR
        self._deviation_start: Optional[int] = None  # d — первый выход
        self._deviation_dir: Optional[str] = None   # "above" | "below"
        self._deviation_run: int = 0                # серия за буфером
        self._deviation_atr: Optional[D] = None     # A, заморожен на d
        self._deviation_high: Optional[D] = None    # максимум H эпизода
        self._deviation_low: Optional[D] = None     # минимум L эпизода
        self._deviation_high_idx: Optional[int] = None
        self._deviation_low_idx: Optional[int] = None
        # A05: явный запрет новых входов после гэпа до новой разметки.
        self.gap_ban = False
        # контекст родителя (каскад)
        self._parent_lost = False
        self._parent_contact_done = False
        self.parent_snapshot: Optional[dict] = None
        self._parent_wait_utc: Optional[datetime] = None
        self.parent_contact_utc: Optional[datetime] = None
        # R1-01.2: известный ТФ родителя — для вывода UTC контакта по
        # абсолютному индексу (закрытие слота родителя).
        self._parent_tf: Optional[TF] = None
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

    def _reset_contact_proof(self) -> None:
        """R1-01.5: доказательство контакта привязано к версии родителя —
        при замене версии или потере оно сбрасывается."""
        self._parent_contact_done = False
        self.parent_contact_utc = None

    def note_parent(self, parent_ref: Optional[tuple],
                    lost: bool, *, w1_parent_ref: Optional[tuple] = None,
                    parent_tf: Optional[TF] = None) -> None:
        """Родительский контекст (каскад). lost=True — родитель потерян.

        A07: при утрате D1 поднимаем проверку к живой W1 (`w1_parent_ref`);
        если пригодного родителя нет — SEEK.

        R1-01.5: замена ссылки на родителя (в т.ч. подъём D1->W1) и
        потеря сбрасывают доказательство контакта прежней версии.
        `parent_tf` — известный ТФ родителя для вывода UTC контакта по
        абсолютному индексу (R1-01.2); без него UTC не выводится."""
        if lost and w1_parent_ref is not None:
            # Подъём на W1 — новая версия родителя: прежний контакт D1
            # не доказывает контакт W1; ТФ родителя меняется на W1 (если
            # не задан явно — прежний D1-TF невалиден и очищается).
            self._reset_contact_proof()
            self.parent_ref = w1_parent_ref
            self._parent_lost = False
            self._parent_tf = parent_tf
            return
        ref_changed = parent_ref != self.parent_ref
        tf_changed = parent_tf is not None and parent_tf != self._parent_tf
        self.parent_ref = parent_ref
        self._parent_lost = lost
        if parent_tf is not None:
            self._parent_tf = parent_tf
        elif parent_ref is None:
            self._parent_tf = None
        if lost or ref_changed or tf_changed:
            self._reset_contact_proof()
        if lost and self.state is RangeState.WAIT_PARENT:
            self.state = RangeState.SEEK
            self.cause_id = "PARENT_LOST"

    def note_parent_contact(self, *, at_idx: Optional[int] = None,
                            at_utc: Optional[datetime] = None,
                            price: Optional[D] = None,
                            parent_low: Optional[D] = None,
                            parent_high: Optional[D] = None) -> bool:
        """Закрытый контакт родителя (D1/W1) в нужной половине (A07).

        LONG — нижняя половина, SHORT — верхняя.

        R1-01.2: время контакта обязано быть доказано по UTC — явный
        `at_utc` либо вывод из известного ТФ родителя
        (`note_parent(parent_tf=...)`) и абсолютного индекса (закрытие
        слота родителя). Без достоверного UTC контакт не принимается,
        включая `active_known`; прямое сравнение сырых индексов разных
        ТФ не используется. `fresh_only` требует контакт строго позже
        закрытия бара слома; `active_known` допускает прежний контакт с
        доказанным временем (доступность к закрытию BOS проверяет
        on_bos). Возвращает True, только если контакт принят."""
        if self.state is not RangeState.WAIT_PARENT:
            return False
        if price is None or parent_low is None or parent_high is None:
            return False
        if parent_high < parent_low or not (parent_low <= price <= parent_high):
            return False
        # R1-01.2: доказанное время контакта (UTC).
        if at_utc is not None:
            contact_utc = as_utc(at_utc)
        elif at_idx is not None and self._parent_tf is not None:
            # Закрытый контакт: известен на закрытии слота родителя.
            contact_utc = (_slot_open(at_idx, self._parent_tf)
                           + duration(self._parent_tf))
        else:
            return False
        if self.cfg.parent_contact == "fresh_only":
            if self._parent_wait_utc is None:
                return False
            if contact_utc <= self._parent_wait_utc:
                return False
        mid = (parent_low + parent_high) / 2
        if self.side is Side.LONG:
            if price > mid:              # LONG: только нижняя половина D1
                return False
        else:
            if price < mid:              # SHORT: только верхняя половина D1
                return False
        self._parent_contact_done = True
        self.parent_contact_utc = contact_utc
        return True

    def _fresh_recovery_sweeps(self, episodes: Sequence[AnchorEpisode],
                               cutoff: datetime, bar: Bar,
                               b_close: datetime) -> list:
        """R1-01.1: новые свипы для восстановления в WAIT_PARENT.

        Допустим только свежий свип (3.3 «затем новый свип и BOS»):
        `extreme_idx <= t < b`; открытия и бара экстремума, и бара
        возврата не раньше cutoff (свеча, открывшаяся ровно на cutoff,
        допустима; свеча, закрывшаяся ровно на cutoff, недопустима — на
        сетке её открытие раньше cutoff и оно отклоняется); закрытие
        возврата строго раньше закрытия b. cutoff = max(закрытие слома,
        доступность контакта родителя).

        a0 (начало свипа) в AnchorEpisode не хранится и не выдумывается:
        проверка a0 возложена на T0B при построении реальных эпизодов.
        """
        dur = duration(self.tf)
        fresh: list = []
        for ep in episodes:
            if ep.kind != "sweep":
                continue
            if not (ep.extreme_idx <= ep.t < bar.idx):
                continue
            open_extreme = _slot_open(ep.extreme_idx, self.tf)
            open_t = _slot_open(ep.t, self.tf)
            close_t = open_t + dur
            if open_extreme < cutoff:
                continue
            if open_t < cutoff:
                continue
            if close_t >= b_close:
                continue
            fresh.append(ep)
        return fresh

    # ---------------------------------------------------- окна pivot (A04)

    def _pivot_edges(self, anchor: AnchorEpisode, side: Side) -> list:
        """Рёбра опоры, чьи окна должны быть доказаны: (idx, price, high)."""
        if side is Side.LONG:
            edges = [(anchor.extreme_idx, anchor.extreme_price, False)]
            if anchor.seg_high is not None and anchor.seg_high_idx is not None:
                edges.append((anchor.seg_high_idx, anchor.seg_high, True))
            return edges
        edges = [(anchor.extreme_idx, anchor.extreme_price, True)]
        if anchor.seg_low is not None and anchor.seg_low_idx is not None:
            edges.append((anchor.seg_low_idx, anchor.seg_low, False))
        return edges

    def _pivot_window_violated(self, bar: Bar, anchor: AnchorEpisode,
                               side: Side) -> bool:
        """Правый бар в окне pivot нарушает экстремум (окно ложно)."""
        r = self.cfg.fractal_lr[1]
        for idx, price, is_high in self._pivot_edges(anchor, side):
            if idx < bar.idx <= idx + r:
                if is_high:
                    if bar.h >= price:
                        return True
                elif bar.l <= price:
                    return True
        return False

    # ------------------------------------------------------------- BOS

    def on_bos(self, bar: Bar, direction: str, level: D,
               target_id: str, episodes: Sequence[AnchorEpisode],
               left_low_id: Optional[str] = None,
               left_high_id: Optional[str] = None,
               atr_prev: Optional[D] = None,
               buf_override: Optional[D] = None) -> list:
        """Пробой: заморозка цели, цикл, выбор опоры и переходы SEEK."""
        out: list = []
        # R1-01: в WAIT_PARENT BOS допустим только после закрытого
        # контакта родителя (доступного к закрытию этого бара) и только
        # со свежим новым свипом (3.3: контакт -> новый свип -> BOS).
        # Все сравнения — по UTC через сетку ТФ, сырые индексы разных ТФ
        # не сравниваются. Отклонённый BOS не меняет состояние, версию,
        # range_id, причину, снимок и не потребляет цель (R1-01.3).
        if self.state is RangeState.WAIT_PARENT:
            if not self._parent_contact_done:
                return out
            contact_utc = self.parent_contact_utc
            if contact_utc is None or self._parent_wait_utc is None:
                return out
            bar_open = as_utc(bar.open_ts)
            bar_close = bar_open + duration(self.tf)
            # Бар BOS строго после слома (по UTC сетки, не по индексам).
            if bar_open < self._parent_wait_utc:
                return out
            # Контакт должен быть доступен к закрытию обрабатываемого H4
            # (contact_utc <= h4_close_utc).
            if contact_utc > bar_close:
                return out
            cutoff = max(self._parent_wait_utc, contact_utc)
            fresh = self._fresh_recovery_sweeps(episodes, cutoff, bar,
                                                bar_close)
            if not fresh:
                return out
            episodes = fresh
        # Потреблённая цель не переиспользуется ни в одном состоянии (A03):
        # цикл считает только разные цели.
        if target_id in self._consumed_targets:
            return out
        if not bos_confirmed(bar.c, bar.o, bar.h, bar.l,
                             max(bar.o, bar.c), min(bar.o, bar.c),
                             level, atr_prev, self.cfg, direction,
                             buf_override=buf_override):
            return out
        # Известный ATR версии — база заморозки u/v окна отклонения (A06).
        if atr_prev is not None:
            self._atr_prev = atr_prev
            if atr_prev > 0:
                self._last_positive_atr = atr_prev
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

        # Новый BOS — новая гипотеза: прежние границы, маски и ожидания
        # сбрасываются до выбора опоры, чтобы WAIT/PENDING не хранили
        # состояние старой версии (A03).
        self.dr_low = None
        self.dr_high = None
        self.eq = None
        self.low_idx = None
        self.high_idx = None
        self._missing_edge = None
        self._fixed_edge = None
        self._pending_u = None
        self._pending_d = None
        self._pending_anchor = None
        self._pivot_need = None
        self._both_established_at = None
        self._stretch_from = None
        self.pending_since = None
        self.expires_idx = None
        # A03: новая гипотеза не наследует ID/сроки/окно прежней версии.
        self.range_id = ""
        self.transition = None
        self._deviation_start = None
        self._deviation_dir = None
        self._deviation_run = 0
        self._deviation_atr = None
        self._deviation_high = None
        self._deviation_low = None
        self._deviation_high_idx = None
        self._deviation_low_idx = None
        self.gap_ban = False

        side = Side.LONG if direction == "up" else Side.SHORT
        self.side = side
        self.left_low_id = left_low_id
        self.left_high_id = left_high_id
        # Выбор опорного эпизода (last_interaction_stretch и др.)
        anchor = self._select_anchor(episodes, bar, side)
        if anchor is None:
            self.anchor_ref_ts = None
            self.state = RangeState.PENDING_STRETCH
            self._stretch_from = bar.idx
            self._missing_edge = "both"
            self._both_established_at = None
            self.pending_since = bar.idx
            out.append(self._emit(Interaction.SWEEP.value, bar.idx,
                                  "no_anchor"))
            return out
        # A03: происхождение диапазона датировано опорной свечей
        # (открытие бара экстремума опоры), а не баром BOS.
        self.anchor_ref_ts = bar.open_ts - duration(self.tf) * (
            bar.idx - anchor.extreme_idx)
        # Оба края требуют реального подтверждения правыми барами
        # (anchor_confirm=both_pivots); on_bos даёт границы сразу (A03).
        if self.cfg.anchor_confirm == "both_pivots":
            # A04: окно pivot должно быть истинно уже на баре b; иначе
            # опора не доказана и гипотеза не получает ID/ACTIVE.
            if self._pivot_window_violated(bar, anchor, side):
                self.state = RangeState.PENDING_STRETCH
                self._stretch_from = bar.idx
                self._missing_edge = "both"
                self._both_established_at = None
                self.pending_since = bar.idx
                out.append(self._emit(Interaction.SWEEP.value, bar.idx,
                                      "no_anchor"))
                return out
            edges = self._pivot_edges(anchor, side)
            need = max([bar.idx] +
                       [i + self.cfg.fractal_lr[1] for i, _, _ in edges])
            if need > bar.idx:
                self.range_id = self._new_range_id(bar.idx, side, target_id)
                self.state = RangeState.WAIT_PIVOT
                self._pending_anchor = anchor
                self._pivot_need = need
                self._stretch_from = bar.idx
                self.pending_since = bar.idx
                self.expires_idx = bar.idx + self.cfg.stretch_ttl
                out.append(self._emit("WAIT_PIVOT", bar.idx, "right_bars"))
                return out
        self.range_id = self._new_range_id(bar.idx, side, target_id)
        # Границы по опоре и весь участок [a..b] — сразу на открытии b.
        self._set_bounds_from_anchor(anchor, side)
        self.pending_since = bar.idx
        self.expires_idx = bar.idx + self.cfg.stretch_ttl
        # Контакт левой стороны уже доказан опорой; ждём второй контакт.
        self.state = RangeState.PENDING_STRETCH
        self._stretch_from = bar.idx
        self._both_established_at = None
        out.append(self._emit("ANCHOR", bar.idx, anchor.kind))
        return out

    def _select_anchor(self, episodes: Sequence[AnchorEpisode],
                       bar: Bar, side: Side) -> Optional[AnchorEpisode]:
        """last_interaction_stretch: известные неповреждённые опоры с
        достаточным заполнением и возвратом строго до b. По убыванию t,
        затем экстремума, затем по возрастанию ID; extreme — минимум LONG
        / максимум SHORT; strongest_first — максимум движения в ATR, равная
        сила решает в пользу раннего эпизода. Запасная ветвь допустима
        только при доказанном отсутствии ребаланса вплоть до b включительно
        (любой известный тест её исключает) (A03)."""
        b = self.bos_idx if self.bos_idx is not None else 0
        known = [e for e in episodes if e.t <= b]
        cands = [e for e in known
                 if e.t < b and not e.broken
                 and e.fill >= self.cfg.anchor_min_fill]
        if not cands:
            # Плохой или сломанный тест до b включительно всё равно
            # исключает запасную ветвь — только полное отсутствие
            # известных опор доказывает отсутствие ребаланса.
            if not known and self.cfg.no_rebalance_fallback != "off":
                # A03: запасная ветвь — только доказанная история (t<=b),
                # никогда по будущим эпизодам.
                return self._fallback_anchor(known, b, bar, side)
            return None
        if self.cfg.test_selector == "extreme":
            # Самый низкий минимум LONG, самый высокий максимум SHORT;
            # равный экстремум решает extreme_tie (по умолчанию поздний
            # бар), затем минимальный канонический ID.
            tie = self.cfg.extreme_tie
            if side is Side.SHORT:
                return min(cands, key=lambda e: (
                    -e.extreme_price,
                    -e.extreme_idx if tie == "last" else e.extreme_idx,
                    e.object_id))
            return min(cands, key=lambda e: (
                e.extreme_price,
                -e.extreme_idx if tie == "last" else e.extreme_idx,
                e.object_id))
        if self.cfg.test_selector == "strongest_first":
            scored = [e for e in cands if e.strength is not None]
            if not scored:
                return None              # пустые окна не участвуют
            return min(scored,
                       key=lambda e: (-e.strength, e.t, e.object_id))
        return min(cands, key=lambda e: e.sort_key(self.cfg.extreme_tie))

    def _fallback_anchor(self, episodes: Sequence[AnchorEpisode],
                         b: int, bar: Bar,
                         side: Side) -> Optional[AnchorEpisode]:
        mode = self.cfg.no_rebalance_fallback
        if mode == "off":
            return None
        if mode == "bos_bar":
            # Реальные цены самого бара b и режим on_bos (A03); при
            # both_pivots единственный бар не подтверждает обе стороны.
            if self.cfg.anchor_confirm != "on_bos":
                return None
            if self.cfg.anchor_basis == "body":
                lo = min(bar.o, bar.c)
                hi = max(bar.o, bar.c)
            else:
                lo, hi = bar.l, bar.h
            if side is Side.LONG:
                return AnchorEpisode(t=b, extreme_idx=b, extreme_price=lo,
                                     kind="bos_bar",
                                     seg_high=hi, seg_high_idx=b)
            return AnchorEpisode(t=b, extreme_idx=b, extreme_price=hi,
                                 kind="bos_bar",
                                 seg_low=lo, seg_low_idx=b)
        if mode == "first_fvg":
            fvgs = [e for e in episodes if e.kind == "fvg" and e.t <= b]
            if not fvgs:
                return None
            return min(fvgs, key=lambda e: e.t)
        if mode == "last_opposite":
            past = [e for e in episodes if e.t <= b]
            if not past:
                return None
            return max(past, key=lambda e: e.t)
        if mode == "leg_base":
            past = [e for e in episodes if e.t <= b]
            if not past:
                return None
            return min(past, key=lambda e: e.extreme_idx)
        return None

    def _set_bounds_from_anchor(self, anchor: AnchorEpisode,
                                side: Side) -> None:
        """Границы вверх: D=L[a], U=max(H[a..b]); вниз зеркально, с
        реальными индексами обоих краёв. Если второй край участка
        известен — он задаётся сразу и недостающих краёв нет; иначе
        недостающий край дотягивается растяжением (A03)."""
        if side is Side.LONG:
            self.dr_low = anchor.extreme_price
            self.low_idx = anchor.extreme_idx
            self._fixed_edge = "low"
            if anchor.seg_high is not None:
                self.dr_high = anchor.seg_high
                self.high_idx = anchor.seg_high_idx
                self._missing_edge = None
            else:
                self.dr_high = None
                self.high_idx = None
                self._missing_edge = "high"
            self._pending_u = None
        else:
            self.dr_high = anchor.extreme_price
            self.high_idx = anchor.extreme_idx
            self._fixed_edge = "high"
            if anchor.seg_low is not None:
                self.dr_low = anchor.seg_low
                self.low_idx = anchor.seg_low_idx
                self._missing_edge = None
            else:
                self.dr_low = None
                self.low_idx = None
                self._missing_edge = "low"
            self._pending_d = None
        if self.dr_low is not None and self.dr_high is not None:
            self._recompute_eq()

    # -------------------------------------------------------------- бары

    def on_bar(self, bar: Bar, atr_prev: Optional[D] = None) -> list:
        """Шаг по закрытому бару собственного ТФ. Возвращает события."""
        out: list = []
        self._events = out
        # A06: положительный ATR[d-1] — база заморозки окна при выходе.
        if atr_prev is not None and atr_prev > 0:
            self._last_positive_atr = atr_prev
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
            out.extend(self._on_active_bar(bar, atr_prev))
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
        # Приоритет: потеря родителя прежде подтверждения опоры,
        # последнего контакта и дедлайна (3.3, «Ожидание»).
        if self._parent_lost:
            self.state = RangeState.SEEK
            out.append(self._emit("PARENT_LOST", bar.idx))
            return out
        if self.state is RangeState.WAIT_PIVOT:
            # Общий крайний срок b+stretch_ttl: строго за его пределами
            # время уже вышло, независимо от подтверждения (A04).
            if self.expires_idx is not None and bar.idx > self.expires_idx:
                self.state = RangeState.EXPIRED
                out.append(self._emit(Interaction.EXPIRED.value, bar.idx,
                                      "pivot_timeout"))
                return out
            # Подтверждение опоры правыми барами -> растяжение. Обе
            # стороны должны быть подтверждены реально: need хранит
            # max(b, idx+правых баров) по обоим краям (A04).
            if self._pending_anchor is None:
                return out
            if self._pivot_window_violated(bar, self._pending_anchor,
                                           self.side):
                # Окно pivot ложно: опора не доказана, маска both —
                # гипотеза без опоры не может стать ACTIVE и истекает.
                self._pending_anchor = None
                self._pivot_need = None
                self.state = RangeState.PENDING_STRETCH
                self._missing_edge = "both"
                self._fixed_edge = None
                self._both_established_at = None
                self.range_id = ""
                self.anchor_ref_ts = None
                self.dr_low = None
                self.dr_high = None
                self.eq = None
                self.low_idx = None
                self.high_idx = None
                out.append(self._emit("WAIT_PIVOT", bar.idx,
                                      "pivot_false"))
            else:
                need = self._pivot_need
                if need is None:
                    need = max(
                        [self._stretch_from or bar.idx] +
                        [i + self.cfg.fractal_lr[1]
                         for i, _, _ in self._pivot_edges(
                             self._pending_anchor, self.side)])
                if bar.idx < need:
                    # Дедлайн без подтверждения: на b+stretch_ttl ожидание
                    # закрывается тем же сроком, что и растяжение (A04).
                    if self.expires_idx is not None and \
                            bar.idx >= self.expires_idx:
                        self.state = RangeState.EXPIRED
                        out.append(self._emit(Interaction.EXPIRED.value,
                                              bar.idx, "pivot_timeout"))
                    return out
                anchor = self._pending_anchor
                self._pending_anchor = None
                self._pivot_need = None
                self._set_bounds_from_anchor(anchor, self.side)
                self.state = RangeState.PENDING_STRETCH
                # Срок НЕ продлевается: _stretch_from хранит исходный b,
                # новые экстремумы таймер не сдвигают (A04).
                out.append(self._emit("WAIT_PIVOT", bar.idx,
                                      "pivot_confirmed"))
        # Растяжение краёв по экстремумам баров (A05: индекс края
        # обновляется вместе с ценой). Фиксированный край опоры не
        # растягивается; после установки растягиваемый край продолжает
        # следовать новым экстремумам до контакта.
        stretch_high = self._missing_edge in ("high", "both") or (
            self._missing_edge is None and self._fixed_edge != "high")
        stretch_low = self._missing_edge in ("low", "both") or (
            self._missing_edge is None and self._fixed_edge != "low")
        if stretch_high:
            if self.dr_high is None or bar.h > self.dr_high:
                self.dr_high = bar.h
                self.high_idx = bar.idx
        if stretch_low:
            if self.dr_low is None or bar.l < self.dr_low:
                self.dr_low = bar.l
                self.low_idx = bar.idx
        # Край дотянут из баров — считаем его установленным (A04: маска
        # both без опоры не снимается фактом заполнения цен).
        if self._missing_edge in ("high", "low") and \
                self.dr_low is not None and self.dr_high is not None:
            self._missing_edge = None
            if self._fixed_edge is None:
                self._both_established_at = bar.idx
        # Нарушение фиксированного края — строго до проверки контакта:
        # контакт на баре, сломавший неизменный край, не принимается (A04).
        out.extend(self._check_fixed_edge(bar))
        if self.state is not RangeState.PENDING_STRETCH:
            return out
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
        # Дедлайн растяжения: k = b + stretch_ttl, крайний срок общий.
        if self._stretch_from is not None and \
                bar.idx == self._stretch_from + self.cfg.stretch_ttl:
            if self.dr_low is not None and self.dr_high is not None and \
                    self._missing_edge is None and \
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

    def _check_fixed_edge(self, bar: Bar) -> list:
        """Нарушение неизменного (фиксированного) края в ожидании.

        Закрытие за краем отменяет гипотезу. При выходе только тенью
        `missing_only` отменяет, `both_until_contact` сбрасывает связь
        этой стороны и принимает новый экстремум к проверке (3.3)."""
        out: list = []
        if self._fixed_edge is None:
            return out
        if self._fixed_edge == "low":
            if self.dr_low is None:
                return out
            if bar.c < self.dr_low:
                self.state = RangeState.SEEK
                self.version += 1
                out.append(self._emit("EDGE_CANCEL", bar.idx,
                                      "close_broke_fixed"))
                return out
            if bar.l < self.dr_low:
                if self.cfg.stretch_side == "both_until_contact":
                    # A04: замена начала движения после BOS требует
                    # свежего BOS за новой целью.
                    self.dr_low = min(self.dr_low, bar.l)
                    self.low_idx = bar.idx
                    self._missing_edge = None
                    self._fixed_edge = None
                    self._pending_anchor = None
                    self._pivot_need = None
                    self.state = RangeState.SEEK
                    self.version += 1
                    out.append(self._emit("EDGE_RESET", bar.idx,
                                          "wick_both_until_contact"))
                else:
                    self.state = RangeState.SEEK
                    self.version += 1
                    out.append(self._emit("EDGE_CANCEL", bar.idx,
                                          "wick_missing_only"))
            return out
        # Фиксированный верх (SHORT) — зеркально.
        if self.dr_high is None:
            return out
        if bar.c > self.dr_high:
            self.state = RangeState.SEEK
            self.version += 1
            out.append(self._emit("EDGE_CANCEL", bar.idx,
                                  "close_broke_fixed"))
            return out
        if bar.h > self.dr_high:
            if self.cfg.stretch_side == "both_until_contact":
                self.dr_high = max(self.dr_high, bar.h)
                self.high_idx = bar.idx
                self._missing_edge = None
                self._fixed_edge = None
                self._pending_anchor = None
                self._pivot_need = None
                self.state = RangeState.SEEK
                self.version += 1
                out.append(self._emit("EDGE_RESET", bar.idx,
                                      "wick_both_until_contact"))
            else:
                self.state = RangeState.SEEK
                self.version += 1
                out.append(self._emit("EDGE_CANCEL", bar.idx,
                                      "wick_missing_only"))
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
    def _on_active_bar(self, bar: Bar, atr_prev: Optional[D] = None) -> list:
        out: list = []
        assert self.dr_low is not None and self.dr_high is not None
        d, u = self.dr_low, self.dr_high
        # Тело (O, C) классифицируется по СТАРЫМ краям до любого
        # расширения; применяется ровно одна ветвь (A05, 3.3).
        if bar.c > u:
            if self.cfg.dr_break_mode == "reclaim_window":
                return self._break_or_deviate(bar, "above", atr_prev)
            if self.side is Side.LONG:
                # Завершение по направлению на этом же закрытии — без
                # ручного complete() и без расширения края.
                self.state = RangeState.COMPLETED
                self.gap_ban = False
                self.version += 1
                out.append(self._emit("COMPLETED", bar.idx,
                                      "close_above"))
                return out
            return self._invalidate(bar, "close_above")
        if bar.c < d:
            if self.cfg.dr_break_mode == "reclaim_window":
                return self._break_or_deviate(bar, "below", atr_prev)
            if self.side is Side.SHORT:
                self.state = RangeState.COMPLETED
                self.gap_ban = False
                self.version += 1
                out.append(self._emit("COMPLETED", bar.idx,
                                      "close_below"))
                return out
            return self._invalidate(bar, "close_below")
        # D ≤ C ≤ U: гэп только при открытии снаружи, без ветви тени.
        # A05 (3.3): старые края сохраняются, ACTIVE остаётся, но новые
        # входы явно запрещены до новой разметки.
        if bar.o < d:
            self.gap_ban = True
            out.append(self._emit("GAP", bar.idx, "open_below"))
            return out
        if bar.o > u:
            self.gap_ban = True
            out.append(self._emit("GAP", bar.idx, "open_above"))
            return out
        # Оба конца тела внутри включительно — ветви теней (A05: индекс
        # края обновляется вместе с ценой и версией).
        above = bar.h > u
        below = bar.l < d
        if above and below:
            if self.cfg.both_wicks == "pause":
                self.state = RangeState.SEEK
                self.gap_ban = False
                self.version += 1
                out.append(self._emit(Interaction.EXPAND.value, bar.idx,
                                      "both_wicks_pause"))
            else:  # expand_both: оба края на тень, без входа на этом баре
                self.dr_high = bar.h
                self.dr_low = bar.l
                self.high_idx = bar.idx
                self.low_idx = bar.idx
                self.gap_ban = False
                self._recompute_eq()
                self.version += 1
                self.cause_id = record_id("wick", self.range_id,
                                          str(self.version), "expand_both",
                                          str(bar.idx))
                out.append(self._emit(Interaction.EXPAND.value, bar.idx,
                                      "expand_both"))
            return out
        if above:
            self.dr_high = bar.h
            self.high_idx = bar.idx
            self.gap_ban = False
            self._recompute_eq()
            self.version += 1
            self.cause_id = record_id("wick", self.range_id,
                                      str(self.version), "wick_high",
                                      str(bar.idx))
            out.append(self._emit(Interaction.EXPAND.value, bar.idx,
                                  "wick_high"))
            return out
        if below:
            self.dr_low = bar.l
            self.low_idx = bar.idx
            self.gap_ban = False
            self._recompute_eq()
            self.version += 1
            self.cause_id = record_id("wick", self.range_id,
                                      str(self.version), "wick_low",
                                      str(bar.idx))
            out.append(self._emit(Interaction.EXPAND.value, bar.idx,
                                  "wick_low"))
            return out
        return out   # оба внутри без выхода тенью: версию сохранить

    def _break_or_deviate(self, bar: Bar, where: str,
                          atr_prev: Optional[D] = None) -> list:
        out: list = []
        if self.cfg.dr_break_mode == "immediate":
            return self._invalidate(bar, f"close_{where}")
        # reclaim_window -> DEVIATING со старыми краями. A06: на первом
        # выходе d один раз замораживаем положительный ATR[d-1] (u, v),
        # срок и экстремумы эпизода считаются от старой границы.
        if atr_prev is not None and atr_prev > 0:
            a = atr_prev
        elif self._last_positive_atr is not None and \
                self._last_positive_atr > 0:
            a = self._last_positive_atr
        else:
            raise ValueError("RZ_ATR_REQUIRED")
        v = self.cfg.break_buf_atr * a
        beyond = (bar.c > self.dr_high + v) if where == "above" \
            else (bar.c < self.dr_low - v)
        self.state = RangeState.DEVIATING
        self.transition = Interaction.RANGE_DEV
        self.gap_ban = False
        self._deviation_start = bar.idx
        self._deviation_dir = where
        self._deviation_atr = a
        self._deviation_high = bar.h
        self._deviation_low = bar.l
        self._deviation_high_idx = bar.idx
        self._deviation_low_idx = bar.idx
        self._deviation_run = 1 if beyond else 0
        self.version += 1
        out.append(self._emit("DEVIATING", bar.idx, f"close_{where}"))
        return out

    # -- DEVIATING
    def _on_deviating_bar(self, bar: Bar) -> list:
        out: list = []
        d = self._deviation_start
        assert d is not None
        assert self.dr_low is not None and self.dr_high is not None
        dlo, dhi = self.dr_low, self.dr_high          # старые края (заморозка)
        a = self._deviation_atr if self._deviation_atr is not None else D("0")
        v = self.cfg.break_buf_atr * a               # буфер от старой границы
        u = self.cfg.max_dev_atr * a                 # предел глубины e
        n = self.cfg.max_dev_bars                    # серия и срок возврата
        above = self._deviation_dir == "above"
        # Экстремум эпизода — обе тени с момента первого выхода.
        if bar.h > self._deviation_high:
            self._deviation_high = bar.h
            self._deviation_high_idx = bar.idx
        if bar.l < self._deviation_low:
            self._deviation_low = bar.l
            self._deviation_low_idx = bar.idx
        # 1) Приоритет подтверждённого пробоя: серия строго за буфером
        #    (равенство и полоса серию гасят, но не подтверждают).
        if (bar.c > dhi + v) if above else (bar.c < dlo - v):
            self._deviation_run += 1
            if self._deviation_run > n:
                with_dir = (above and self.side is Side.LONG) or \
                           (not above and self.side is Side.SHORT)
                if with_dir:
                    self.version += 1
                    self.state = RangeState.COMPLETED
                    out.append(self._emit("COMPLETED", bar.idx, "dev_break"))
                    return out
                # A07: тот же переход слома, что и в immediate (эскалация
                # WAIT_PARENT при живом родителе).
                return self._invalidate(bar, "dev_break")
            return out
        self._deviation_run = 0
        # 2) Возврат через весь DR за противоположную сторону отменяет
        #    гипотезу без сделки (3.3); утрата противоположного края
        #    эпизодом также запрещает возврат (A06).
        opposite_lost = (self._deviation_low < dlo) if above \
            else (self._deviation_high > dhi)
        if ((bar.c < dlo) if above else (bar.c > dhi)) or opposite_lost:
            self.state = RangeState.SEEK
            out.append(self._emit("DEV_CANCEL", bar.idx, "through_dr"))
            return out
        # 3) Возврат: старый уровень реально пересечён баром и цена
        #    внутри, не дальше противоположного (A06).
        if above:
            crossed = dlo <= bar.c < dhi and bar.h >= dhi
        else:
            crossed = dlo < bar.c <= dhi and bar.l <= dlo
        if crossed:
            if bar.idx > d + n:
                # Запоздалое решение: срок считается только от первого выхода.
                self.state = RangeState.SEEK
                out.append(self._emit("DEV_EXPIRED", bar.idx,
                                      "late_reclaim"))
                return out
            e = (self._deviation_high - dhi) if above \
                else (dlo - self._deviation_low)
            if not (D("0") < e <= u):
                # Глубина вне замороженного ATR-коридора -> отмена.
                self.state = RangeState.SEEK
                out.append(self._emit("DEV_CANCEL", bar.idx, "too_deep"))
                return out
            # Возврат доказан: поглощаем экстремум эпизода, новая версия.
            self.dr_low = min(dlo, self._deviation_low)
            self.dr_high = max(dhi, self._deviation_high)
            if above and self._deviation_high_idx is not None:
                self.high_idx = self._deviation_high_idx
            if not above and self._deviation_low_idx is not None:
                self.low_idx = self._deviation_low_idx
            self._recompute_eq()
            self.state = RangeState.ACTIVE
            self.transition = Interaction.RANGE_DEV
            self.version += 1
            self._deviation_start = None
            out.append(self._emit(Interaction.RANGE_DEV.value, bar.idx,
                                  "reclaim"))
            return out
        # Равенство с краем возврата и полоса буфера: не событие (строгие
        # сравнения; равенство закрытия краю не подтверждает пересечение).
        return out

    # -- терминальные состояния

    def _invalidate(self, bar: Bar, detail: str) -> list:
        """Пробой против гипотезы: INVALIDATED либо эскалация WAIT_PARENT.

        При `escalate_x_plus_1` с живым родителем слом фиксируется одним
        событием, снимок сломанной версии сохраняется, состояние уходит
        в `WAIT_PARENT` до нового контакта родителя (A07)."""
        out: list = []
        self.version += 1
        self.transition = Interaction.INVALID
        self.gap_ban = False
        if (self.cfg.invalidation_policy == "escalate_x_plus_1"
                and self.parent_ref is not None and not self._parent_lost):
            out.append(self._emit(Interaction.INVALID.value, bar.idx, detail))
            snap = dict(self.snapshot(bar))
            snap["state"] = RangeState.INVALIDATED
            snap["break_idx"] = bar.idx
            self.parent_snapshot = snap
            self.state = RangeState.WAIT_PARENT
            self._parent_contact_done = False
            self._parent_wait_utc = bar.open_ts + duration(self.tf)
            self.parent_contact_utc = None
            return out
        self.state = RangeState.INVALIDATED
        out.append(self._emit(Interaction.INVALID.value, bar.idx, detail))
        return out

    def _on_terminal_bar(self, bar: Bar) -> list:
        """Терминальные состояния молчат: повторная инвалидация не
        доказывает новую структуру (A07)."""
        return []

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
            "gap_ban": self.gap_ban,
        }

    def complete(self, bar: Bar, new_side: Optional[Side] = None) -> list:
        """Завершение по направлению (COMPLETED)."""
        out: list = []
        self.state = RangeState.COMPLETED
        self.gap_ban = False
        self.version += 1
        if new_side is not None:
            self.side = new_side
        out.append(self._emit("COMPLETED", bar.idx, "by_direction"))
        return out
