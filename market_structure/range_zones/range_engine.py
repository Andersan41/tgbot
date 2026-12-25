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
    "RangeEngine", "EdgeContact", "SweepProof", "NoRebalanceProof",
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
    # R3-01: происхождение запасного основания (режим
    # no_rebalance_fallback). "" — обычная опора; маркер для
    # fallback_exempt, kind не подменяет.
    basis: str = ""
    # B2.1: бар подтверждения FVG (k в SweepProof) — отдельный
    # проверяемый факт самого объекта, не равный закрытию эпизода
    # возврата `t`. None — факт не передан: в строгом режиме
    # отсутствие факта не является доказательством. Для T0B: поле
    # заполняется построителем эпизодов FVG по бару подтверждения;
    # обратно совместимо (значение по умолчанию — None).
    confirm_idx: Optional[int] = None
    # B2.1: бар входа теста в зону (r в SweepProof) — время, когда
    # объект уже известен и тест начался. Независимо проверяемый факт
    # самого эпизода: значение не копируется из SweepProof.r. Для
    # завершённого FVG-эпизода обязательны оба времени (`confirm_idx`,
    # `entry_idx`) и цепочка k < r <= extreme_idx <= t <= b; None —
    # факт не передан (обратно совместимо), в строгом режиме
    # отсутствие факта не является доказательством. Для T0B: источник
    # — бар входа теста из построителя эпизодов FVG.
    entry_idx: Optional[int] = None

    def sort_key(self, tie: str = "last") -> tuple:
        # Базово: самый поздний t, затем бар экстремума по extreme_tie
        # (по умолчанию поздний), затем минимальный канонический ID.
        ex = -self.extreme_idx if tie == "last" else self.extreme_idx
        return (-self.t, ex, self.object_id)


@dataclass(frozen=True)
class EdgeContact:
    """R3-03/C2: доказательство касания края диапазона.

    object_id — левая ссылка края (left_low_id/left_high_id), связь с
    соответствующим экстремумом; known_utc — момент, когда объект стал
    известен (не позже открытия свечи экстремума); touch_utc —
    доступность касания: не раньше открытия свечи экстремума и не позже
    закрытия обрабатываемого бара (C2.1: известность и доступность
    сообщения проверяются целиком).

    touch_price (C2.1) — цена уровня левого объекта F на свече
    extreme_idx: для нижнего края (`edge="low"`) — старый минимум или
    верх бычьего FVG, для верхнего (`edge="high"`) — максимум или низ
    медвежьего FVG. Проверяется по фактическим OHLC свечи extreme_idx
    по правилу `left_mode` (ТЗ 3.3 «Левая сторона»): touch — F в
    диапазоне свечи L <= F <= H либо фактическое пересечение зоны
    [zone_lo, zone_hi]; pierce_reclaim — строгий прокол и закрытие с
    нужной стороны; near — touch либо допустимый недоход 0 < L-F <= tol
    (нижний) / 0 < F-H <= tol (верхний), tol = left_interaction_tol_atr *
    A по известному на момент решения ATR; ce — для зоны достижение
    середины и закрытие не за дальним краем, для фрактала (без зоны) —
    touch. None в touch_price — цена не передана: при известной свече
    подтверждения нет.

    zone_lo/zone_hi (C2.1, необязательные, обратно совместимые) —
    границы зоны левого объекта для `ce` и фактического пересечения
    зоны в `touch`; None у обоих — объект-уровень/фрактал."""
    edge: str                     # "low" | "high"
    object_id: str
    extreme_idx: int
    known_utc: datetime
    touch_utc: datetime
    touch_price: Optional[D] = None
    zone_lo: Optional[D] = None
    zone_hi: Optional[D] = None


@dataclass(frozen=True)
class SweepProof:
    """R3-02: связанная последовательность FVG -> тест -> свип.

    k — бар подтверждения FVG (факт `confirm_idx` эпизода, а не время
    возврата `t` FVG-эпизода), r — бар входа теста (факт `entry_idx`
    эпизода), a0 — начало свипа, t — бар возврата свипа. Цепочка:
    k < r <= a0 <= t < b и a0 <= extreme_idx <= t; связь с FVG
    сверяется с конкретным завершённым эпизодом (object_id,
    confirm_idx = k, entry_idx = r, цепочка k < r <= extreme_idx_fvg
    <= t_fvg <= b). Значение по умолчанию k=-1 не доказывает известное
    время подтверждения."""
    fvg_id: str = ""
    sweep_id: str = ""
    k: int = -1
    r: int = -1
    a0: int = -1
    t: int = -1


@dataclass(frozen=True)
class NoRebalanceProof:
    """R3-01 + A1/A2: доказательство отсутствия ребаланса вплоть до b.

    Факты формирования FVG (k, fvg_confirmed), свечей текущей ноги
    (candles: (idx, low, high); ohlc: (idx, open, high, low, close)) и
    завершённые эпизоды возврата (completed) передаются отдельно от
    эпизодов опоры; всё доступно на b в том же инструменте/ТФ/сегменте/
    ноге. Будущие факты (idx > b) решение не меняют. k — бар
    подтверждения FVG (может не совпадать с basis_idx, например bos_bar
    при k < b); basis_idx — ожидаемое основание (>=0 — сверяется с
    расчётом). ohlc нужен для fvg_basis/anchor_basis=body и направления
    встречной свечи (last_opposite). m — первая свеча направленного
    выхода за блок, leg_base_idx — последнее известное основание ноги
    (leg_base), counter_bos_idx — бар встречного BOS (граница поиска
    last_opposite; -1 — не задано). Недостаток необходимых фактов —
    отказ."""
    instrument: str = ""
    timeframe: str = ""
    segment_id: str = ""
    leg_id: str = ""
    history_complete: bool = False
    available_utc: Optional[datetime] = None
    k: int = -1
    basis_idx: int = -1
    fvg_confirmed: bool = False
    candles: tuple = ()
    # A-5: completed — устаревшее справочное поле завершённых возвратов;
    # движок его НЕ читает и не использует как фильтр/доказательство
    # отсутствия возврата. Источник сведений о тестах до b — эпизоды,
    # переданные в on_bos(episodes): любой эпизод с t <= b (тест до BOS
    # включительно) закрывает запасную ветвь в _select_anchor.
    completed: tuple = ()
    ohlc: tuple = ()
    m: int = -1
    leg_base_idx: int = -1
    # A-5: counter_bos_idx > b (будущий факт на момент b) игнорируется:
    # барьер применяется только если 0 <= counter_bos_idx <= b.
    counter_bos_idx: int = -1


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
        # C2.2: опора получена внутренним путём _fallback_anchor (не по
        # внешнему полю AnchorEpisode.basis); только она даёт исключение
        # fallback_exempt и пропуск both_pivots-проверок.
        self._anchor_from_fallback: bool = False
        self._pending_anchor_is_basis: bool = False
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
        # R3: история закрытых баров — окна правых баров (R3-04) и
        # сверка фактов запасного основания (R3-01).
        self._bars: dict[int, Bar] = {}
        # R3-03/C1: доказательства касаний краёв по (сторона, индекс
        # экстремума) и маска ожидания (не самоочищается — отсутствие
        # доказательств ≠ проверка). C1.1a: каждое сообщение хранится
        # целиком как отдельный кандидат; публикуется только доступный
        # для решения контакт текущего экстремума.
        self._edge_contacts: dict[str, dict[int, list]] = {}
        self._contact_missing: Optional[str] = None
        # C1.1d: закрытие текущего обрабатываемого бара — момент решения
        # для доступности контактов (touch_utc <= закрытие). Отклонённый
        # и повторный BOS его не продвигают.
        self._cur_close_utc: Optional[datetime] = None
        # C1.1b: индекс, для которого действительна текущая публичная
        # привязка края (None — привязки нет). Привязка другого индекса
        # приоритета не имеет.
        self._link_bound: dict[str, Optional[int]] = {"low": None,
                                                      "high": None}
        # R3-01/02: доказательства текущего BOS — выбор опоры и
        # повторная проверка stretch_exit=try_fallback на дедлайне.
        self._no_rebalance_proof: Optional[NoRebalanceProof] = None
        self._sweep_proof: Optional[SweepProof] = None
        self._bos_episodes: tuple = ()
        self._bos_bar: Optional[Bar] = None
        self._bos_target_id: str = ""
        # R3-01: край-основание настоящего запасного основания
        # ("low"/"high"/"") — только для fallback_exempt.
        self._fallback_basis_edge: str = ""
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

        R1-01.5/R1-05: доказательство контакта привязано к фактически
        выбранной живой версии родителя — реальная смена версии, ТФ или
        потеря сбрасывают его; повторная передача той же живой версии
        (неизменного D1 либо того же W1-fallback) доказательство
        сохраняет. R1-04: при смене ссылки прежний `parent_tf`
        очищается, если новый ТФ не передан явно; при неизменной ссылке
        без нового ТФ ранее доказанный ТФ сохраняется.
        `parent_tf` — известный ТФ родителя для вывода UTC контакта по
        абсолютному индексу (R1-01.2); без него UTC не выводится."""
        if lost and w1_parent_ref is not None:
            # Подъём на W1 — выбран родитель w1_parent_ref (живой):
            # прежний контакт D1 не доказывает контакт W1.
            ref_changed = w1_parent_ref != self.parent_ref
            tf_given = parent_tf is not None
            tf_changed = tf_given and parent_tf != self._parent_tf
            if ref_changed or tf_changed:
                self._reset_contact_proof()
            if tf_given:
                self._parent_tf = parent_tf
            elif ref_changed:
                # Прежний D1-TF невалиден для новой ссылки (R1-04).
                self._parent_tf = None
            # Повтор той же живой версии W1 (R1-05) ничего не меняет.
            self.parent_ref = w1_parent_ref
            self._parent_lost = False
            return
        ref_changed = parent_ref != self.parent_ref
        tf_changed = parent_tf is not None and parent_tf != self._parent_tf
        if parent_tf is not None:
            self._parent_tf = parent_tf
        elif ref_changed:
            # R1-04: новая ссылка без явного ТФ не наследует прежний.
            self._parent_tf = None
        self.parent_ref = parent_ref
        self._parent_lost = lost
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
        # R1-03: отсутствие parent_ref (и заявленная потеря) — не живой
        # родитель; контакт не регистрируется ни при какой политике,
        # пока пригодного родителя нет.
        if self.parent_ref is None or self._parent_lost:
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

    def _anchor_usable(self, ep: AnchorEpisode) -> bool:
        """R1-06: пригодность эпизода как опоры по выбранной политике
        (`anchor_policy`, единственная — last_interaction_stretch):
        неповреждённый (`broken=False`) и с заполнением не ниже
        `anchor_min_fill`. Одно правило и для выбора опоры, и для фильтра
        восстанавливающих свипов в WAIT_PARENT — без дублирования;
        обычная логика no_anchor вне WAIT_PARENT не меняется."""
        return not ep.broken and ep.fill >= self.cfg.anchor_min_fill

    def _anchor_selectable(self, ep: AnchorEpisode) -> bool:
        """R2-07: участие эпизода в выборе опоры при текущем
        test_selector. `strongest_first` выбирает только эпизоды с
        известной силой (пустое окно не участвует — 3.3); нулевая сила
        (`strength=0`, не None) участвует. `last` и `extreme` силу не
        требуют. Общее правило для обычного BOS и для отказа в
        восстановлении WAIT_PARENT — без дублирования."""
        return (self.cfg.test_selector != "strongest_first"
                or ep.strength is not None)

    def _sweep_proof_ok(self, proof: Optional[SweepProof],
                        ep: AnchorEpisode, episodes: Sequence[AnchorEpisode],
                        b: int, *, cutoff: Optional[datetime] = None,
                        require_fvg: bool = True) -> bool:
        """R3-02/B2: свип — связанная последовательность FVG-тест-свип.

        Цепочка k < r <= a0 <= t < b и a0 <= extreme_idx <= t; свип
        должен совпадать с эпизодом (t, при заданном sweep_id — и
        object_id), FVG — с конкретным завершённым fvg-эпизодом:
        тот же object_id, закрытие эпизода доступно к b (t_fvg <= b),
        явный факт подтверждения совпадает с k (confirm_idx = k) и
        факт входа теста — с r (entry_idx = r), плюс цепочка самого
        эпизода k < r <= extreme_idx_fvg <= t_fvg <= b (B2.1: r
        сверяется с фактом входа самого эпизода, а не только с a0; k
        не приравнивается ко времени возврата t; незаданные индексы
        обязательных фактов (None/-1) не доказывают известное время;
        порядок эпизодов не важен — подходит любой полностью
        подходящий эпизод, эпизоды чужого по времени теста и будущие
        (t > b) не участвуют). В строгом режиме (require_fvg)
        непустые fvg_id и sweep_id обязательны (B2.2): пустой
        sweep_id не является универсальным совпадением. B2.2b: для
        самостоятельного свипа без связи с FVG (fvg_id пуст,
        расширенный режим) k и r необязательны — при незаданных k=-1
        и r=-1 порядок k < r не требуется (достаточно r <= a0 <= t < b
        с тривиальным r=-1, привязки к свипу и a0 <= extreme_idx <= t);
        если оба k и r заданы (>= 0) — k < r проверяется; при указанной
        связи с FVG цепочка k < r <= a0 <= t < b проверяется полностью.
        cutoff — минимальное открытие a0: не раньше max(закрытие слома,
        доступность контакта родителя). Отсутствие доказательств ≠
        проверка."""
        if proof is None:
            return not require_fvg
        if ep.kind != "sweep" or ep.t != proof.t:
            return False
        if require_fvg and not proof.sweep_id:
            return False
        if proof.sweep_id and ep.object_id != proof.sweep_id:
            return False
        if proof.fvg_id:
            if not (proof.k < proof.r <= proof.a0 <= proof.t < b):
                return False
        else:
            # B2.2b: самостоятельный свип — k/r необязательны.
            if not (proof.r <= proof.a0 <= proof.t < b):
                return False
            if (proof.k >= 0 and proof.r >= 0
                    and not proof.k < proof.r):
                return False
        if not (proof.a0 <= ep.extreme_idx <= proof.t):
            return False
        if proof.fvg_id:
            # B2.1: заявленная связь должна быть истинной на фактах
            # самого эпизода — подтверждение и вход конкретного FVG.
            # Значение по умолчанию (k=-1) не доказывает известное
            # время; любой полностью подходящий эпизод проверяется
            # независимо от порядка подачи (any, а не первый по
            # порядку); эпизод с незаданным фактом не участвует.
            if proof.k < 0:
                return False
            if not any(
                    e.kind == "fvg" and e.object_id == proof.fvg_id
                    and e.t <= b
                    and e.confirm_idx is not None
                    and e.confirm_idx == proof.k
                    and e.entry_idx is not None
                    and e.entry_idx == proof.r
                    and proof.k < e.entry_idx <= e.extreme_idx <= e.t <= b
                    for e in episodes):
                return False
        elif require_fvg:
            return False
        if cutoff is not None and _slot_open(proof.a0, self.tf) < cutoff:
            return False
        return True

    def _anchor_event_ok(self, ep: AnchorEpisode,
                         sweep_proof: Optional[SweepProof],
                         episodes: Sequence[AnchorEpisode], b: int) -> bool:
        """R3-02: событие опоры по `anchor_event`.

        `sweep_or_fvg` — самостоятельный валидный возврат от известного
        FVG или снятие фрактала (одиночный тест без возврата не
        подходит). C1 (вход): самостоятельный свип (kind="sweep") обязан
        иметь `0 <= extreme_idx <= t < b` — невозможный эпизод
        исключается до выбора опоры (не даёт ANCHOR/ID/WAIT_PIVOT и не
        вытесняет корректный); поля FVG у свипа не требуются. B2.2/B2.2a:
        для самостоятельного FVG хронология известных событий
        проверяется до ранжирования и независимо от наличия
        необязательных полей: всегда `0 <= extreme_idx <= t < b`; при
        заданном `entry_idx` — `0 <= entry_idx <= extreme_idx`; при
        заданном `confirm_idx` — неотрицателен и строго раньше входа, а
        без входа — раньше экстремума. None не подменяется выдуманным
        значением: старые вызовы без обоих полей сохраняют прежнее
        поведение. Невозможный кандидат исключается до ранжирования и не
        открывает fallback (известный тест блокирует запасную ветвь).
        `sweep_after_test` — только доказанный свип после теста (полная
        строгая цепочка B2.1)."""
        if self.cfg.anchor_event == "sweep_or_fvg":
            if ep.kind == "sweep":
                # C1: экстремум самостоятельного свипа в пределах
                # [0, t] и возврат строго до BOS.
                if not (0 <= ep.extreme_idx <= ep.t < b):
                    return False
            if ep.kind == "fvg":
                # B2.2a: хронология известных событий FVG — до
                # ранжирования; без confirm_idx известные entry_idx и
                # extreme_idx всё равно проверяются.
                if not (0 <= ep.extreme_idx <= ep.t < b):
                    return False
                entry = ep.entry_idx
                if entry is not None:
                    if entry < 0 or not (0 <= entry <= ep.extreme_idx):
                        return False
                confirm = ep.confirm_idx
                if confirm is not None:
                    if confirm < 0:
                        return False
                    bound = entry if entry is not None else ep.extreme_idx
                    if not (confirm < bound):
                        return False
            return ep.kind in ("fvg", "sweep")
        return self._sweep_proof_ok(sweep_proof, ep, episodes, b,
                                    require_fvg=True)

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
        доступность контакта родителя). Непригодные как опора эпизоды
        (сломанные, ниже anchor_min_fill — R1-06) исключаются до
        принятия любого решения о мутации WAIT_PARENT.

        a0 (начало свипа) в AnchorEpisode не хранится и не выдумывается:
        проверка a0 возложена на T0B при построении реальных эпизодов.
        """
        dur = duration(self.tf)
        fresh: list = []
        for ep in episodes:
            if ep.kind != "sweep":
                continue
            # R1-06: сломанный/недозаполненный свип не доказывает
            # восстановление — до любой мутации WAIT_PARENT.
            if not self._anchor_usable(ep):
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
               buf_override: Optional[D] = None, *,
               no_rebalance: Optional[NoRebalanceProof] = None,
               sweep_proof: Optional[SweepProof] = None,
               edge_contacts: Sequence[EdgeContact] = None) -> list:
        """Пробой: заморозка цели, цикл, выбор опоры и переходы SEEK.

        R3: no_rebalance — доказательство отсутствия ребаланса (R3-01),
        sweep_proof — связанная последовательность FVG-тест-свип
        (R3-02), edge_contacts — доказательства касаний краёв (R3-03);
        все три — только именованные, обратно совместимы."""
        out: list = []
        # R1-01: в WAIT_PARENT BOS допустим только после закрытого
        # контакта родителя (доступного к закрытию этого бара) и только
        # со свежим новым свипом (3.3: контакт -> новый свип -> BOS).
        # Все сравнения — по UTC через сетку ТФ, сырые индексы разных ТФ
        # не сравниваются. Отклонённый BOS не меняет состояние, версию,
        # range_id, причину, снимок и не потребляет цель (R1-01.3).
        # R3-B: pool — пул кандидатов выбора опоры; вне WAIT_PARENT
        # не ограничивает (None), в WAIT_PARENT — только свежие свипы.
        recovery_pool: Optional[Sequence[AnchorEpisode]] = None
        if self.state is RangeState.WAIT_PARENT:
            # R1-03: без живого родителя восстановление запрещено —
            # отсутствие parent_ref не является живым родителем.
            if self.parent_ref is None or self._parent_lost:
                return out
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
            # R2-07: strongest_first выбирает только эпизоды с известной
            # силой — без выбираемого свипа отказ до мутаций (цикл, цель,
            # снимок). Нулевая сила участвует; last/extreme не требуют
            # силу (правило общей проверкой _anchor_selectable).
            fresh = [e for e in fresh if self._anchor_selectable(e)]
            if not fresh:
                return out
            # R3-02: доказательство связанной последовательности и
            # начала свипа a0 (не раньше cutoff) проверяется до
            # потребления цели; строгий режим требует proof.
            strict = self.cfg.anchor_event == "sweep_after_test"
            if strict and sweep_proof is None:
                return out
            # R3-B (B1.3): proof привязывается к конкретным допустимым
            # свипам до любых мутаций — дальше в выбор попадают только
            # прошедшие проверку свежие свипы (свой ID, цепочка, факт
            # подтверждения FVG, cutoff); «любой свежий» через any не
            # разрешает выбор неподтверждённого. Без proof (расширенный
            # режим) кандидаты — все свежие свипы. Полный набор
            # эпизодов (факты, включая FVG) сохраняется: повторный
            # выбор и перепроверка запасной ветви не теряют проверенный
            # FVG (B1.1).
            if sweep_proof is not None:
                fresh = [e for e in fresh if self._sweep_proof_ok(
                    sweep_proof, e, episodes, bar.idx, cutoff=cutoff,
                    require_fvg=strict)]
                if not fresh:
                    return out
            recovery_pool = fresh
        # Потреблённая цель не переиспользуется ни в одном состоянии (A03):
        # цикл считает только разные цели.
        if target_id in self._consumed_targets:
            return out
        if not bos_confirmed(bar.c, bar.o, bar.h, bar.l,
                             max(bar.o, bar.c), min(bar.o, bar.c),
                             level, atr_prev, self.cfg, direction,
                             buf_override=buf_override):
            return out
        # C1.1d: момент решения для доступности контактов — только для
        # принятого BOS (отклонённый и повторный BOS состояние, включая
        # _cur_close_utc, не меняют).
        self._cur_close_utc = as_utc(bar.open_ts) + duration(self.tf)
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
        self._pending_anchor_is_basis = False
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
        # R3: доказательства и факты нового BOS; прежние доказательства
        # краёв и маска ожидания новой гипотезе не наследуются.
        self._no_rebalance_proof = None
        self._sweep_proof = None
        self._bos_episodes = ()
        self._bos_bar = None
        self._bos_target_id = ""
        self._edge_contacts = {}
        self._link_bound = {"low": None, "high": None}
        self._contact_missing = None
        self._fallback_basis_edge = ""
        self._anchor_from_fallback = False
        self._pending_anchor_is_basis = False

        side = Side.LONG if direction == "up" else Side.SHORT
        self.side = side
        self.left_low_id = left_low_id
        self.left_high_id = left_high_id
        # R3: история баров пополняется принятым BOS (отклонённый BOS
        # не мутирует состояние); доказательства доступны выбору опоры
        # и повторной проверке try_fallback на дедлайне.
        self._bars[bar.idx] = bar
        self._no_rebalance_proof = no_rebalance
        self._sweep_proof = sweep_proof
        self._bos_episodes = tuple(episodes)
        self._bos_bar = bar
        self._bos_target_id = target_id
        if edge_contacts:
            self._store_edge_contacts(edge_contacts)
        # Выбор опорного эпизода (last_interaction_stretch и др.);
        # в WAIT_PARENT пул — только свежие свипы (recovery_pool),
        # факты эпизодов остаются полными (B1).
        anchor = self._select_anchor(episodes, bar, side,
                                     sweep_proof=sweep_proof,
                                     only=recovery_pool)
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
        # C2.2: признак запасного основания — только внутренний результат
        # успешной проверки _fallback_anchor (внешнее AnchorEpisode.basis
        # и имя kind не доверяются).
        is_basis = self._anchor_from_fallback
        # Оба края требуют реального подтверждения правыми барами
        # (anchor_confirm=both_pivots); on_bos даёт границы сразу (A03).
        # R3-01: запасное основание по доказательству уже доказано
        # фактами до b — окна обоих краёв проверяются при активации
        # (R3-04), отдельный WAIT_PIVOT для него не вводится; это
        # правило действует только для настоящего запасного основания.
        if self.cfg.anchor_confirm == "both_pivots" and not is_basis:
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
                self._pending_anchor_is_basis = is_basis
                self._pivot_need = need
                self._stretch_from = bar.idx
                self.pending_since = bar.idx
                self.expires_idx = bar.idx + self.cfg.stretch_ttl
                out.append(self._emit("WAIT_PIVOT", bar.idx, "right_bars"))
                return out
        self.range_id = self._new_range_id(bar.idx, side, target_id)
        # Границы по опоре и весь участок [a..b] — сразу на открытии b.
        self._set_bounds_from_anchor(anchor, side, is_basis)
        self.pending_since = bar.idx
        self.expires_idx = bar.idx + self.cfg.stretch_ttl
        # Контакт левой стороны уже доказан опорой; ждём второй контакт.
        self.state = RangeState.PENDING_STRETCH
        self._stretch_from = bar.idx
        self._both_established_at = None
        out.append(self._emit("ANCHOR", bar.idx, anchor.kind))
        return out

    def _select_anchor(self, episodes: Sequence[AnchorEpisode],
                       bar: Bar, side: Side,
                       sweep_proof: Optional[SweepProof] = None,
                       upto_idx: Optional[int] = None,
                       only: Optional[Sequence[AnchorEpisode]] = None
                       ) -> Optional[AnchorEpisode]:
        """last_interaction_stretch: известные неповреждённые опоры с
        достаточным заполнением и возвратом строго до b. По убыванию t,
        затем экстремума, затем по возрастанию ID; extreme — минимум LONG
        / максимум SHORT; strongest_first — максимум движения в ATR, равная
        сила решает в пользу раннего эпизода. Запасная ветвь допустима
        только при доказанном отсутствии ребаланса вплоть до b включительно
        (любой известный тест её исключает) (A03, R3-01: пустой known без
        доказательства ≠ доказательство). Событие опоры ограничено
        `anchor_event` (R3-02). `only` ограничивает пул кандидатов — в
        WAIT_PARENT это свежие свипы, прошедшие привязку proof (B1.3);
        факты `episodes` при этом остаются полными для привязки события
        опоры и поиска FVG (B1.1, B2.1)."""
        b = self.bos_idx if self.bos_idx is not None else 0
        pool = episodes if only is None else only
        known = [e for e in pool if e.t <= b]
        cands = [e for e in known
                 if e.t < b and self._anchor_usable(e)
                 and self._anchor_event_ok(e, sweep_proof, episodes, b)]
        self._anchor_from_fallback = False
        if not cands:
            # Плохой или сломанный тест до b включительно всё равно
            # исключает запасную ветвь — только полное отсутствие
            # известных опор доказывает отсутствие ребаланса.
            if not known and self.cfg.no_rebalance_fallback != "off":
                # A03: запасная ветвь — только доказанная история (t<=b),
                # никогда по будущим эпизодам.
                fb = self._fallback_anchor(known, b, bar, side,
                                           upto_idx=upto_idx)
                self._anchor_from_fallback = fb is not None
                return fb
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
            scored = [e for e in cands if self._anchor_selectable(e)]
            if not scored:
                return None              # пустые окна не участвуют
            return min(scored,
                       key=lambda e: (-e.strength, e.t, e.object_id))
        return min(cands, key=lambda e: e.sort_key(self.cfg.extreme_tie))

    def _proof_facts(self, proof: NoRebalanceProof, cur: int):
        """A1/A2: факты свечей для запасного основания.

        proof.candles — (idx, low, high), proof.ohlc — (idx, open, high,
        low, close); факты proof из будущего (idx > b) отбрасываются до
        выбора. История движка _bars используется до текущего бара cur
        (на b — сам BOS и подававшаяся история, на дедлайне — до
        текущего бара). Расхождение источников по одному бару —
        отказ (fail-closed)."""
        b = self.bos_idx if self.bos_idx is not None else 0
        facts: dict = {}

        def add(idx, o=None, h=None, l=None, c=None):
            if idx > cur:
                return True
            cur_f = facts.setdefault(idx, {})
            for key, val in (("o", o), ("h", h), ("l", l), ("c", c)):
                if val is None:
                    continue
                old = cur_f.get(key)
                if old is not None and old != val:
                    return False
                cur_f[key] = val
            return True

        for item in proof.candles:
            if not item or len(item) < 3:
                return None
            idx, lo, hi = item[0], item[1], item[2]
            if idx <= b and not add(idx, h=hi, l=lo):
                return None
        for item in proof.ohlc:
            if not item or len(item) < 5:
                return None
            idx, o, h, l, c = item[:5]
            if idx <= b and not add(idx, o=o, h=h, l=l, c=c):
                return None
        for idx, hb in self._bars.items():
            if idx <= cur and not add(idx, o=hb.o, h=hb.h, l=hb.l,
                                      c=hb.c):
                return None
        return facts

    @staticmethod
    def _fact_vals(fact: Optional[dict], basis: str):
        """A1/A2: (lo, hi) свечи по базису wick/body; None — нехватка
        необходимых фактов (fail-closed)."""
        if not fact:
            return None
        if basis == "body":
            o, c = fact.get("o"), fact.get("c")
            if o is None or c is None:
                return None
            return min(o, c), max(o, c)
        l, h = fact.get("l"), fact.get("h")
        if l is None or h is None:
            return None
        return l, h

    def _fallback_anchor(self, episodes: Sequence[AnchorEpisode],
                         b: int, bar: Bar, side: Side, *,
                         upto_idx: Optional[int] = None
                         ) -> Optional[AnchorEpisode]:
        """R3-01 + A1/A2: запасное основание только по доказательству
        отсутствия ребаланса (NoRebalanceProof).

        Пустой known ≠ доказательство: без proof, с чужой
        идентичностью, при неполной истории или доступности после
        закрытия b — отказ. Во всех режимах (включая bos_bar) требуется
        формирование FVG (k <= b, fvg_confirmed) и отсутствие возврата в
        зону: для LONG все L[j] > hi, для SHORT все H[j] < lo,
        k < j <= b, где hi = L[k]/BL[k], lo = H[k]/BH[k] — ближняя
        граница зоны FVG по fvg_basis (независимо от опорной свечи).
        Основание: first_fvg — k-2, bos_bar — b (k не обязан равняться
        b), last_opposite — последняя реальная встречная свеча перед m,
        leg_base — направленный край на [leg_base_idx..m]. Границы по
        anchor_basis, равные экстремумы — по extreme_tie. FVG — только
        непрерывная тройка k-2, k-1, k (средняя свеча обязательна в
        фактах или истории до ветвления по основанию, A-6). Сведения из
        будущего (idx > b) отбрасываются до выбора; counter_bos_idx > b
        не применяется (A-5); completed не читается. При upto_idx >
        b (дедлайн try_fallback) границы считаются по актуальной истории
        до upto_idx, без восстановления старых границ; для bos_bar
        фиксировано основание b, а подвижный край и его индекс — по
        [b..upto_idx] (A-4)."""
        mode = self.cfg.no_rebalance_fallback
        if mode == "off":
            return None
        proof = self._no_rebalance_proof
        if proof is None:
            return None              # отсутствие доказательств — отказ
        if proof.instrument != self.symbol \
                or proof.timeframe != self.tf.value \
                or proof.segment_id != self.segment_id \
                or proof.leg_id != self._bos_target_id:
            return None
        if not proof.history_complete:
            return None
        b_close = _slot_open(b, self.tf) + duration(self.tf)
        if proof.available_utc is None or proof.available_utc > b_close:
            return None
        if mode not in ("first_fvg", "last_opposite", "leg_base",
                        "bos_bar"):
            return None
        if mode == "bos_bar" and self.cfg.anchor_confirm != "on_bos":
            return None
        # A2: формирование FVG — отдельное доказательство во всех режимах.
        k = proof.k
        if not proof.fvg_confirmed or k < 0 or k > b or k - 2 < 0:
            return None
        cur = b if upto_idx is None else upto_idx
        facts = self._proof_facts(proof, cur)
        if facts is None:
            return None
        # A-6: FVG — непрерывная тройка k-2, k-1, k (ТЗ 3.2: только на
        # закрытии k при трёх непрерывных слотах). Полнота всех трёх
        # свечей по fvg_basis проверяется до ветвления по основанию;
        # средняя свеча k-1 может быть дополнена историей движка.
        fvg_basis = self.cfg.fvg_basis
        triple = []
        for j in (k - 2, k - 1, k):
            vals_j = self._fact_vals(facts.get(j), fvg_basis)
            if vals_j is None:
                return None
            triple.append(vals_j)
        lo_prev, hi_prev = triple[0]
        lo_k, hi_k = triple[2]
        # A1: геометрия FVG по fvg_basis; ближняя граница зоны —
        # L[k]/BL[k] (LONG) или H[k]/BH[k] (SHORT), независимо от
        # выбранной опорной свечи.
        if side is Side.LONG:
            if not lo_k > hi_prev:
                return None          # FVG не сформирован (gap)
            near = lo_k
        else:
            if not hi_k < lo_prev:
                return None
            near = hi_k
        # Окно (k, b]: строго вне зоны (LONG L[j] > hi, SHORT H[j] < lo).
        for j in range(k + 1, b + 1):
            fj = facts.get(j)
            if fj is None or fj.get("l") is None or fj.get("h") is None:
                return None
            if side is Side.LONG:
                if fj["l"] <= near:
                    return None
            elif fj["h"] >= near:
                return None
        tie = self.cfg.extreme_tie
        ab = self.cfg.anchor_basis
        if mode == "bos_bar":
            # A-4: основание bos_bar — b (фиксированный край по бару b),
            # но подвижный край и его индекс считаются по актуальной
            # истории [b..cur], а не только по бару b; при пропуске
            # истории в (b..cur] расчёт ниже отклоняет основание.
            a = b
            if proof.basis_idx >= 0 and proof.basis_idx != a:
                return None
        elif mode == "first_fvg":
            a = k - 2
        elif mode == "last_opposite":
            # A2: последняя реальная встречная свеча перед m (не время
            # готового эпизода): LONG — C<O, SHORT — C>O; поиск от m-1
            # влево не более leg_lookback, до разрыва фактов/встречного
            # BOS. Нехватка O/C — отказ (fail-closed).
            m = proof.m
            if m < 0 or m > b:
                return None
            lower = max(0, m - self.cfg.leg_lookback)
            # A-5: будущий counter_bos_idx (> b) не влияет на прошлое;
            # известный барьер (0 <= idx <= b) сохраняется.
            if 0 <= proof.counter_bos_idx <= b:
                lower = max(lower, proof.counter_bos_idx + 1)
            a = -1
            for j in range(m - 1, lower - 1, -1):
                fj = facts.get(j)
                if fj is None:
                    break            # разрыв фактов — поиск остановлен
                o, c = fj.get("o"), fj.get("c")
                if o is None or c is None:
                    return None      # направление свечи не доказать
                if (c < o) if side is Side.LONG else (c > o):
                    a = j
                    break
            if a < 0:
                return None
        else:                        # leg_base
            # A2: направленный край на участке от известного основания
            # ноги до m (LONG — минимум, SHORT — максимум; по
            # anchor_basis, равные — по extreme_tie).
            m = proof.m
            start = proof.leg_base_idx
            if m < 0 or start < 0 or start > m or m > b:
                return None
            a = -1
            best = None
            for j in range(start, m + 1):
                vals = self._fact_vals(facts.get(j), ab)
                if vals is None:
                    return None      # нехватка фактов ноги
                edge = vals[0] if side is Side.LONG else vals[1]
                better = best is None or (
                    edge < best if side is Side.LONG else edge > best)
                if better:
                    best = edge
                    a = j
                elif edge == best and tie == "last":
                    a = j
            if a < 0:
                return None
        if proof.basis_idx >= 0 and proof.basis_idx != a:
            return None
        t_val = b if mode == "bos_bar" else k
        # Границы по [a..cur] с anchor_basis и extreme_tie (для bos_bar
        # a = b: фиксированный край основания и подвижный край [b..cur]).
        if side is Side.LONG:
            vals_a = self._fact_vals(facts.get(a), ab)
            if vals_a is None:
                return None
            d_val = vals_a[0]
            u_val = None
            hi_idx = None
            for j in range(a, cur + 1):
                vals = self._fact_vals(facts.get(j), ab)
                if vals is None:
                    return None
                h_val = vals[1]
                if u_val is None or h_val > u_val or (
                        h_val == u_val and tie == "last"):
                    u_val = h_val
                    hi_idx = j
            return AnchorEpisode(t=t_val, extreme_idx=a, extreme_price=d_val,
                                 kind=mode, basis=mode,
                                 seg_high=u_val, seg_high_idx=hi_idx)
        vals_a = self._fact_vals(facts.get(a), ab)
        if vals_a is None:
            return None
        u_val = vals_a[1]
        d_val = None
        lo_idx = None
        for j in range(a, cur + 1):
            vals = self._fact_vals(facts.get(j), ab)
            if vals is None:
                return None
            l_val = vals[0]
            if d_val is None or l_val < d_val or (
                    l_val == d_val and tie == "last"):
                d_val = l_val
                lo_idx = j
        return AnchorEpisode(t=t_val, extreme_idx=a, extreme_price=u_val,
                             kind=mode, basis=mode,
                             seg_low=d_val, seg_low_idx=lo_idx)

    def _set_bounds_from_anchor(self, anchor: AnchorEpisode,
                                side: Side, is_basis: bool = False) -> None:
        """Границы вверх: D=L[a], U=max(H[a..b]); вниз зеркально, с
        реальными индексами обоих краёв. Если второй край участка
        известен — он задаётся сразу и недостающих краёв нет; иначе
        недостающий край дотягивается растяжением (A03).

        C2.2: `is_basis` — опора получена внутренним путём
        `_fallback_anchor` (не по внешнему `AnchorEpisode.basis`); только
        тогда выставляется `_fallback_basis_edge` для `fallback_exempt` и
        допускается работа с фактами proof."""
        if side is Side.LONG:
            self.dr_low = anchor.extreme_price
            self.low_idx = anchor.extreme_idx
            self._fixed_edge = "low"
            # R3-01: край-основание настоящего запасного основания —
            # только оно подпадает под fallback_exempt (LONG — нижний).
            self._fallback_basis_edge = "low" if is_basis else ""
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
            self._fallback_basis_edge = "high" if is_basis else ""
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
        # C1: ссылки краёв привязаны к текущим экстремумам.
        self._sync_edge_link("low")
        self._sync_edge_link("high")

    def _prune_bars(self) -> None:
        """R3: окна правых баров живут в пределах stretch_ttl (<=24) от
        b; история держит ~1024 бара относительно максимального idx."""
        if len(self._bars) <= 1024:
            return
        hi = max(self._bars)
        for i in [i for i in self._bars if i < hi - 1024]:
            del self._bars[i]

    # -------------------------------------------------------------- бары

    def on_bar(self, bar: Bar, atr_prev: Optional[D] = None, *,
               edge_contacts: Sequence[EdgeContact] = None) -> list:
        """Шаг по закрытому бару собственного ТФ. Возвращает события.

        R3-03: edge_contacts — доказательства касаний краёв, доступные
        к закрытию этого бара (только именованный)."""
        out: list = []
        self._events = out
        # R3: история закрытых баров — окна правых баров и сверка
        # фактов; пишется до диспетчеризации (каузально, бар уже закрыт).
        self._bars[bar.idx] = bar
        self._prune_bars()
        # C1.1: момент решения для доступности контактов — закрытие бара.
        self._cur_close_utc = as_utc(bar.open_ts) + duration(self.tf)
        # A06: положительный ATR[d-1] — база заморозки окна при выходе.
        if atr_prev is not None and atr_prev > 0:
            self._last_positive_atr = atr_prev
        st = self.state
        if st in (RangeState.INVALIDATED, RangeState.EXPIRED,
                  RangeState.COMPLETED):
            # C1.2: терминальный диапазон молчит; поздние контакты старой
            # версии не принимаются (новый принятый BOS принимает свои
            # контакты в on_bos после очистки прежних доказательств).
            out.extend(self._on_terminal_bar(bar))
            return out
        if edge_contacts:
            self._store_edge_contacts(edge_contacts)
        if st is RangeState.WAIT_PARENT:
            out.extend(self._on_wait_parent(bar))
        elif st in (RangeState.PENDING_STRETCH, RangeState.WAIT_PIVOT):
            out.extend(self._on_pending_bar(bar))
        elif st is RangeState.ACTIVE:
            out.extend(self._on_active_bar(bar, atr_prev))
        elif st is RangeState.DEVIATING:
            out.extend(self._on_deviating_bar(bar))
        elif st is RangeState.SEEK:
            out.extend(self._on_seek_bar(bar))
        # C1.1c: доступность контакта могла наступить по времени на этом
        # закрытии без нового сообщения и без новой тени — ссылка края
        # синхронизируется с текущим экстремумом на каждом закрытии (кроме
        # перехода в терминальное состояние).
        if self.state not in (RangeState.INVALIDATED, RangeState.EXPIRED,
                              RangeState.COMPLETED):
            self._sync_links()
        return out

    # -- SEEK: ничего не ждём, кроме новых BOS (on_bos вызывается снаружи)
    def _on_seek_bar(self, bar: Bar) -> list:
        return []

    # -- PENDING_STRETCH / WAIT_PIVOT
    def _store_edge_contact(self, c: EdgeContact) -> None:
        """C1.1a: приём одного сообщения-кандидата контакта края.

        Сторона, непустой ID и неотрицательный целый индекс проверяются
        до сохранения. Каждое сообщение хранится целиком со своими
        known_utc и touch_utc (времена разных сообщений не склеиваются);
        доступность оценивается по каждому кандидату отдельно при выборе
        (`_pick_edge_contact`), поэтому недоступное сообщение не вытесняет
        доступное и не блокирует исправление. Точные дубликаты не
        дублируются. Синхронизацию ссылок выполняет `_store_edge_contacts`
        (набор) или `on_bos`/`on_bar` после обработки набора."""
        if c is None or c.edge not in ("low", "high") or not c.object_id:
            return
        if not isinstance(c.extreme_idx, int) or isinstance(c.extreme_idx,
                                                            bool) \
                or c.extreme_idx < 0:
            return
        bucket = self._edge_contacts.setdefault(c.edge, {})
        cand = bucket.setdefault(c.extreme_idx, [])
        if c not in cand:
            cand.append(c)

    def _store_edge_contacts(self, seq) -> None:
        """C1.1b: приём набора кандидатов одного вызова без зависимости
        от порядка: все сообщения сохраняются, затем ссылки обоих краёв
        синхронизируются один раз с приоритетом привязки, действительной
        до обработки набора (она сохраняется, только если относится к
        тому же краю и текущему индексу и доступна; иначе действует
        правило по known_utc, touch_utc, object_id ко всем доступным
        кандидатам сразу). Внутри набора промежуточный выбор ссылки не
        становится приоритетом для остальных сообщений."""
        if not seq:
            return
        prior = {"low": (self.left_low_id, self._link_bound.get("low")),
                 "high": (self.left_high_id, self._link_bound.get("high"))}
        for c in seq:
            self._store_edge_contact(c)
        for edge in ("low", "high"):
            self._sync_edge_link(edge, prefer=prior[edge])

    def _pick_edge_contact(self, edge: str, idx: int, *,
                           prefer_id: Optional[str] = None,
                           close_utc: Optional[datetime] = None
                           ) -> Optional[EdgeContact]:
        """C1.1: доступный для решения контакт действующего экстремума.

        Требуются: сторона `edge`, непустой ID, индекс == idx, известность
        не позже открытия бара экстремума (`known_utc <= slot_open(idx)`) и
        касание не позже текущего закрытия (`touch_utc <= close_utc`) — для
        каждого сообщения целиком. Если уже действительная привязка
        `prefer_id` среди доступных — сохраняется; иначе воспроизводимое
        правило ничьей: раньше known_utc, затем раньше touch_utc, затем
        лексикографически минимальный object_id (выбор не зависит от
        порядка подачи)."""
        close = self._cur_close_utc if close_utc is None else close_utc
        if close is None or idx is None or idx < 0:
            return None
        cand = (self._edge_contacts.get(edge) or {}).get(idx) or ()
        avail = [c for c in cand
                 if c.edge == edge and c.object_id
                 and c.extreme_idx == idx
                 and c.known_utc <= _slot_open(idx, self.tf)
                 and _slot_open(idx, self.tf) <= c.touch_utc <= close
                 and self._contact_left_ok(c, idx)]
        if not avail:
            return None
        if prefer_id is not None:
            for c in avail:
                if c.object_id == prefer_id:
                    return c
        return min(avail, key=lambda c: (c.known_utc, c.touch_utc,
                                         c.object_id))

    def _sync_edge_link(self, edge: str,
                        prefer: Optional[tuple] = None) -> None:
        """C1.1: публичная ссылка края — только доступный для решения
        контакт текущего экстремума (сторона, непустой ID, индекс,
        known_utc <= открытие экстремума, touch_utc <= текущее закрытие);
        иначе None (старая или недоступная ссылка не публикуется). Пока
        край не установлен (индекс None), объявленная на BOS ссылка
        сохраняется как есть.

        `prefer` — (object_id, индекс), для которого привязка была
        действительна: сохраняется, только если относится к тому же краю
        и текущему индексу и доступна; по умолчанию — текущая привязка
        края (`_link_bound`). Привязка другого индекса приоритета не
        имеет."""
        idx = self.low_idx if edge == "low" else self.high_idx
        if idx is None:
            return
        if prefer is None:
            prefer = (self.left_low_id if edge == "low"
                      else self.left_high_id,
                      self._link_bound.get(edge))
        pref_id = prefer[0] if prefer[1] == idx else None
        c = self._pick_edge_contact(edge, idx, prefer_id=pref_id)
        link = c.object_id if c is not None else None
        if edge == "low":
            self.left_low_id = link
        else:
            self.left_high_id = link
        self._link_bound[edge] = idx if link is not None else None

    def _sync_links(self) -> None:
        """C1.1: синхронизировать ссылки обоих краёв с текущими
        экстремумами (привязка сохраняется, только если применима к тому
        же краю и индексу и доступна)."""
        self._sync_edge_link("low")
        self._sync_edge_link("high")

    def _contact_proof_ok(self, edge: str, obj_id: Optional[str],
                          idx: Optional[int],
                          close_utc: datetime) -> bool:
        """R3-03/C1: подтверждение края — доступный для решения контакт
        текущего экстремума с тем же объектом (сторона, индекс,
        известность к открытию свечи экстремума, касание к закрытию
        бара). Прежнее доказательство при переносе не наследуется."""
        if not obj_id or idx is None:
            return False
        picked = self._pick_edge_contact(edge, idx, prefer_id=obj_id,
                                         close_utc=close_utc)
        return picked is not None and picked.object_id == obj_id

    def _contacts_ready(self, bar: Bar) -> bool:
        """R3-03: контакты отдельно для каждого края; при
        fallback_exempt край-основание настоящего запасного основания
        не требуется, второй край обязателен всегда. Отсутствие
        доказательств сохраняет маску ожидания (≠ проверка)."""
        close_utc = as_utc(bar.open_ts) + duration(self.tf)
        missing = []
        for edge in ("low", "high"):
            if edge == "low":
                obj, idx = self.left_low_id, self.low_idx
            else:
                obj, idx = self.left_high_id, self.high_idx
            if self.cfg.fallback_exempt and \
                    self._fallback_basis_edge == edge:
                continue
            if not self._contact_proof_ok(edge, obj, idx, close_utc):
                missing.append(edge)
        if not missing:
            self._contact_missing = None
        elif len(missing) == 2:
            self._contact_missing = "both"
        else:
            self._contact_missing = missing[0]
        return not missing

    def _history_lh(self, j: int):
        """R3-04 + A1/A2: (low, high) бара j из истории движка; для
        настоящего запасного основания по доказательству допускаются
        факты свечей proof (candles или ohlc, участок до b, сверен в
        _fallback_anchor). Конфликт фактов с историей или отсутствие
        бара — None (fail-closed)."""
        hist = self._bars.get(j)
        cand = None
        if self._fallback_basis_edge:
            proof = self._no_rebalance_proof
            b = self.bos_idx if self.bos_idx is not None else 0
            if proof is not None and j <= b:
                for c in proof.candles:
                    if c and c[0] == j:
                        cand = (c[1], c[2])
                        break
                for c in proof.ohlc:
                    if c and c[0] == j:
                        lh = (c[3], c[2])
                        if cand is not None and cand != lh:
                            return None
                        cand = lh
                        break
        if hist is not None and cand is not None:
            if cand[0] != hist.l or cand[1] != hist.h:
                return None
        if hist is not None:
            return hist.l, hist.h
        if cand is not None:
            return cand[0], cand[1]
        return None

    def _history_ohlc(self, j: int):
        """C2.1: факты свечи j для проверки контакта — (o, h, l, c) из
        истории движка (фактические OHLC, не границы тела). Для
        настоящего запасного основания допускается proof.ohlc (j <= b)
        при совпадении с историей движка; иначе None (fail-closed)."""
        hist = self._bars.get(j)
        res = None
        if hist is not None:
            res = (hist.o, hist.h, hist.l, hist.c)
        if self._fallback_basis_edge:
            proof = self._no_rebalance_proof
            b = self.bos_idx if self.bos_idx is not None else 0
            if proof is not None and j <= b:
                for item in proof.ohlc:
                    if item and item[0] == j and len(item) >= 5:
                        cand = (item[1], item[2], item[3], item[4])
                        if res is not None and res != cand:
                            return None
                        res = cand
                        break
        return res

    def _contact_left_ok(self, c: EdgeContact, idx: int) -> bool:
        """C2.1: проверка касания левого объекта по свече extreme_idx по
        правилу `left_mode` (ТЗ 3.3 «Левая сторона»). touch_price — цена
        уровня F на свече extreme_idx.

        - `touch`: уровень в диапазоне свечи L <= F <= H либо фактическое
          пересечение зоны [zone_lo, zone_hi]; без бара extreme_idx в
          истории (старые вызовы) — допуск по времени и ID (цену сверить
          нечем; требуется лишь переданная цена);
        - `pierce_reclaim`: строгий прокол и закрытие с нужной стороны —
          нижний край L < F < C, верхний H > F > C (нужны OHLC);
        - `near`: touch либо допустимый недоход 0 < L - F <= tol (нижний)
          / 0 < F - H <= tol (верхний), tol = left_interaction_tol_atr *
          A, A — известный на момент решения ATR (без будущего ATR);
        - `ce`: зона [zone_lo, zone_hi] — достижение середины и закрытие
          не за дальним краем (нижний: l <= mid и c >= zone_lo; верхний:
          h >= mid и c <= zone_hi); фрактал/уровень (без зоны) — touch.

        Если обязательное условие режима подтвердить нечем (нет бара или
        OHLC/ATR/границ зоны) — False: подтверждение только по ID не
        выдаётся."""
        mode = self.cfg.left_mode
        price = c.touch_price
        ohlc = self._history_ohlc(idx)
        lh = (ohlc[2], ohlc[1]) if ohlc is not None else self._history_lh(
            idx)
        has_zone = c.zone_lo is not None or c.zone_hi is not None
        zone_ok = (has_zone and c.zone_lo is not None
                   and c.zone_hi is not None and c.zone_lo <= c.zone_hi)

        def touch_ok():
            if lh is None:
                return price is not None      # legacy: время и ID
            lo, hi = lh
            if has_zone:
                return zone_ok and lo <= c.zone_hi and hi >= c.zone_lo
            if price is None:
                return False
            return lo <= price <= hi

        if mode == "touch":
            return touch_ok()
        if mode == "pierce_reclaim":
            if ohlc is None or price is None:
                return False
            o, h, lo, cl = ohlc
            if c.edge == "low":
                return lo < price < cl
            return h > price > cl
        if mode == "near":
            if touch_ok():
                return True
            if lh is None or price is None or has_zone:
                return False
            a = self._last_positive_atr
            if a is None or a <= 0:
                return False
            tol = self.cfg.left_interaction_tol_atr * a
            if tol <= 0:
                return False
            if c.edge == "low":
                return D("0") < lh[0] - price <= tol
            return D("0") < price - lh[1] <= tol
        if mode == "ce":
            if not has_zone:
                return touch_ok()             # фрактал — touch
            if not zone_ok or ohlc is None:
                return False
            mid = (c.zone_lo + c.zone_hi) / 2
            if c.edge == "low":
                return ohlc[2] <= mid and ohlc[3] >= c.zone_lo
            return ohlc[1] >= mid and ohlc[3] <= c.zone_hi
        return False

    def _right_bars_ready(self, bar: Bar) -> bool:
        """R3-04: реальные окна обоих текущих экстремумов по истории до
        max(b, low_idx+r, high_idx+r), включая участок до b; отсутствие
        бара в окне — окно не доказано (fail-closed). Для on_bos правых
        баров нет."""
        if self.cfg.anchor_confirm != "both_pivots":
            return True
        if self.low_idx is None or self.high_idx is None \
                or self.dr_low is None or self.dr_high is None:
            return False
        r = self.cfg.fractal_lr[1]
        bos = self.bos_idx if self.bos_idx is not None else 0
        if bar.idx < max(bos, self.low_idx + r, self.high_idx + r):
            return False
        for idx, price, is_high in ((self.low_idx, self.dr_low, False),
                                    (self.high_idx, self.dr_high, True)):
            for j in range(idx + 1, min(bar.idx, idx + r) + 1):
                lh = self._history_lh(j)
                if lh is None:
                    return False
                lo_j, hi_j = lh
                if is_high:
                    if hi_j >= price:
                        return False
                elif lo_j <= price:
                    return False
        return True

    def _activation_ready(self, bar: Bar) -> bool:
        """R3-03 + R3-04: контакты обоих краёв и правые бары текущих
        экстремумов — обе проверки обязательны перед ACTIVE."""
        contacts = self._contacts_ready(bar)
        right = self._right_bars_ready(bar)
        return contacts and right

    def _pending_history_complete(self, bar: Bar) -> bool:
        """A-4 (итерация 3): непрерывность закрытых баров собственного
        ТФ с исходного b по текущую свечу для ожидающего запасного
        основания. Пропуск любого закрытого бара в [b..bar.idx] запрещает
        допуск (ACTIVE) в обеих ветвях активации, включая обычный путь до
        вызова _try_fallback; на дедлайне без полной истории -> EXPIRED.
        Учитывается исходный b (bos_idx), даже если подвижный край уже
        перенесён. Проверка относится только к текущему ожиданию
        запасного основания (_fallback_basis_edge) и не является
        глобальным сбросом при пропуске вне него; отсутствующие бары не
        синтезируются."""
        if not self._fallback_basis_edge:
            return True
        b = self.bos_idx if self.bos_idx is not None else 0
        for j in range(b, bar.idx + 1):
            if j not in self._bars:
                return False
        return True

    def _try_fallback(self, bar: Bar) -> None:
        """R3-01 + A3: повторная проверка запасного основания на
        дедлайне при stretch_exit=try_fallback.

        Старые границы и ссылки не восстанавливаются: опора
        пересчитывается по фактам и актуальной истории до текущего бара
        (актуальные экстремумы по anchor_basis/extreme_tie; для bos_bar
        фиксировано основание b, подвижный край — по [b..cur], A-4), с
        проверкой права на fallback (proof валиден, нет известных тестов
        до b), разрешённого исключения, контактов и окон. Пропуск истории
        в (b..cur] или НЕПОЛНАЯ тройка k-2, k-1, k отклоняют пересчёт.
        Фиксированный край основания не подменяется; срок НЕ продлевается
        (_stretch_from не сдвигается)."""
        if self.side is None or self._bos_bar is None:
            return
        if self.cfg.no_rebalance_fallback == "off":
            return
        anchor = self._select_anchor(self._bos_episodes, self._bos_bar,
                                     self.side,
                                     sweep_proof=self._sweep_proof,
                                     upto_idx=bar.idx)
        if anchor is None or not self._anchor_from_fallback:
            return                  # только запасное основание по фактам
        basis_idx = (self.low_idx if self.side is Side.LONG
                     else self.high_idx)
        basis_price = (self.dr_low if self.side is Side.LONG
                       else self.dr_high)
        if anchor.extreme_idx != basis_idx \
                or anchor.extreme_price != basis_price:
            return                  # край основания не подменяется
        self._set_bounds_from_anchor(anchor, self.side, True)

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
                self._pending_anchor_is_basis = False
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
                is_basis = self._pending_anchor_is_basis
                self._pending_anchor_is_basis = False
                self._pivot_need = None
                self._set_bounds_from_anchor(anchor, self.side, is_basis)
                self.state = RangeState.PENDING_STRETCH
                # Срок НЕ продлевается: _stretch_from хранит исходный b,
                # новые экстремумы таймер не сдвигают (A04).
                out.append(self._emit("WAIT_PIVOT", bar.idx,
                                      "pivot_confirmed"))
        # Растяжение краёв по экстремумам баров (A05: индекс края
        # обновляется вместе с ценой). Фиксированный край опоры не
        # растягивается; после установки растягиваемый край продолжает
        # следовать новым экстремумам до контакта.
        # A-7: та же политика границы, что и на BOS — anchor_basis
        # (wick: L/H; body: BL/BH, выступающая тень не новый экстремум
        # тела) и extreme_tie (равенство: first — ранний индекс
        # сохраняется, last — переносится на последний бар). Правила
        # расширения уже активного DR не меняются.
        if self.cfg.anchor_basis == "body":
            bar_hi = max(bar.o, bar.c)
            bar_lo = min(bar.o, bar.c)
        else:
            bar_hi, bar_lo = bar.h, bar.l
        tie = self.cfg.extreme_tie
        stretch_high = self._missing_edge in ("high", "both") or (
            self._missing_edge is None and self._fixed_edge != "high")
        stretch_low = self._missing_edge in ("low", "both") or (
            self._missing_edge is None and self._fixed_edge != "low")
        if stretch_high:
            if self.dr_high is None:
                self.dr_high = bar_hi
                self.high_idx = bar.idx
            elif bar_hi > self.dr_high or (
                    bar_hi == self.dr_high and tie == "last"):
                self.dr_high = bar_hi
                self.high_idx = bar.idx
        if stretch_low:
            if self.dr_low is None:
                self.dr_low = bar_lo
                self.low_idx = bar.idx
            elif bar_lo < self.dr_low or (
                    bar_lo == self.dr_low and tie == "last"):
                self.dr_low = bar_lo
                self.low_idx = bar.idx
        # Край дотянут из баров — считаем его установленным (A04: маска
        # both без опоры не снимается фактом заполнения цен).
        if self._missing_edge in ("high", "low") and \
                self.dr_low is not None and self.dr_high is not None:
            self._missing_edge = None
            if self._fixed_edge is None:
                self._both_established_at = bar.idx
        # C1: перенос/установка экстремума — ссылка края относится к
        # текущему индексу (старое доказательство не наследуется).
        self._sync_edge_link("low")
        self._sync_edge_link("high")
        # Нарушение фиксированного края — строго до проверки контакта:
        # контакт на баре, сломавший неизменный край, не принимается (A04).
        out.extend(self._check_fixed_edge(bar))
        if self.state is not RangeState.PENDING_STRETCH:
            return out
        # Касание подтверждённого края (см. _touching_pending).
        # R3-03/R3-04: контакт обоих краёв и правые бары обязательны;
        # A-4: закрытие обязано быть внутри итоговых границ, а история
        # ожидающего запасного основания — непрерывной от b до текущей
        # свечи (включая обычный путь до _try_fallback).
        history_complete = self._pending_history_complete(bar)
        touched = self._touching_pending(bar)
        if touched and self.dr_low is not None and self.dr_high is not None \
                and self._missing_edge is None and \
                self.dr_low <= bar.c <= self.dr_high and \
                history_complete and \
                self._activation_ready(bar):
            self._recompute_eq()
            self.state = RangeState.ACTIVE
            self.transition = Interaction.CONTACT
            out.append(self._emit(Interaction.CONTACT.value, bar.idx,
                                  "active"))
            return out
        # Дедлайн растяжения: k = b + stretch_ttl, крайний срок общий.
        if self._stretch_from is not None and \
                bar.idx == self._stretch_from + self.cfg.stretch_ttl:
            # R3-01: try_fallback — повторная проверка запасного
            # основания на том же баре; срок не продлевается.
            if self.cfg.stretch_exit == "try_fallback":
                self._try_fallback(bar)
            if self.dr_low is not None and self.dr_high is not None and \
                    self._missing_edge is None and \
                    self.dr_low <= bar.c <= self.dr_high and \
                    self._pending_history_complete(bar) and \
                    self._touching_pending(bar) and \
                    self._activation_ready(bar):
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
                    self._sync_edge_link("low")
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
                self._sync_edge_link("high")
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
                # C1: оба края перенесены на бар — ссылки только по
                # контактам этого экстремума (иначе None).
                self._sync_edge_link("low")
                self._sync_edge_link("high")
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
            # C1: новый экстремум верха — ссылка по его контакту/None.
            self._sync_edge_link("high")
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
            # C1: новый экстремум низа — ссылка по его контакту/None.
            self._sync_edge_link("low")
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
            # C1: при возврате из DEVIATING изменённый экстремум эпизода
            # получает согласованную ссылку (контакт его индекса/None).
            self._sync_edge_link("low")
            self._sync_edge_link("high")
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
