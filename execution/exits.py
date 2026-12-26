"""
execution/exits.py — чистый обработчик событий исполнения (P0.1, A08/A10).

Контракт по ревизии Astra 1.1 (P0_Remediation_Plan_v1.0.md, п.1.2):

    walk_outcome_events(trade_spec, state, observations, policy)
        -> WalkResult(events, new_state, processed_through, quality_flags, ...)

Никаких обращений к БД, сети, Telegram и глобальному config: чистая функция
над dataclass-ами. Адаптеры (outcome_tracker / backtest) строят входы и
применяют результат одной транзакцией.

Три разных времени (п.1.2):
- event interval — минутный интервал, в котором по OHLC обнаружено касание;
  точная секунда неизвестна (bar_open/bar_close события);
- effective_at — детерминированное модельное время: для свечи — закрытие
  минуты, для тикера — timestamp наблюдения;
- observed_at — когда обработчик фактически получил данные (policy.observed_at).
processed_through — правая исключающая граница полностью обработанных минут
(включая минуты без касаний). resume_from — начало следующего запроса после
принятого пропуска; он НЕ подменяет подтверждённое покрытие processed_through.

Правило касаний одной минуты — п.1.3 ревизии (решение Q1):
- OPEN: исходный SL и активный тейк в одном диапазоне → консервативно SL,
  без PARTIAL, ambiguous=true;
- OPEN: TP1 достигнут, исходный SL не достигнут, новый BE за диапазоном,
  TP2 достигнут → PARTIAL → TP2 в этой же минуте, ambiguous=false;
- OPEN: TP1 достигнут, SL не достигнут, диапазон допускает BE после TP1 →
  PARTIAL → BE консервативно, ambiguous=true (порядок не доказан);
- AFTER_PARTIAL: BE и TP2 доступны → BE, ambiguous=true;
- единственный достижимый активный барьер → событие, ambiguous=false.

Правило открытия свечи (п.1.3, уточнение ревью R2):
- open применяется ПЕРВЫМ как точечное наблюдение с известным временем
  (effective_at = открытие минуты, а не её закрытие). Если позиция
  закрылась на open, последующие high/low к ней не применяются;
- если на open случился PARTIAL, остаток бара продолжает позицию с новыми
  барьерами: порядок первой точки уже доказан, поэтому сам PARTIAL и
  одиночный BE после него не ambiguous лишь из-за смены состояния; порядок
  внутри ОСТАТКА бара остаётся неизвестным (BE против TP2 → консервативно
  BE + ambiguous=true).

Валидация входа (R5) — до выпуска событий; любое нарушение → ValueError
без событий, без продвижения курсора и без побочных эффектов:
- строгий порядок, уникальность и минутное выравнивание свечей; корректный
  полный OHLC-набор и геометрия;
- направление сделки, положение барьеров относительно entry,
  0 < partial_share < 1;
- тикер единственный и его момент в [entry_at, observed_at];
- известная фаза (OPEN/AFTER_PARTIAL/CLOSED) и выровненные курсоры.
Повтор уже обработанного корректного окна идемпотентно отсекается
курсором (already_processed), а не валидацией.
"""
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from math import isfinite
from typing import Optional

# Версия политики исполнения. Меняется при любом изменении правил ниже —
# сохраняется в signal_outcomes.execution_policy_version.
EXECUTION_POLICY_VERSION = "astra-1.1"

MINUTE = timedelta(minutes=1)

KIND_PARTIAL = "PARTIAL"
KIND_SL = "SL"
KIND_BE = "BE"
KIND_TP2 = "TP2"
KIND_EXPIRED = "EXPIRED"
KIND_GAP = "GAP"
TERMINAL_KINDS = frozenset({KIND_SL, KIND_BE, KIND_TP2, KIND_EXPIRED})


def as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def floor_to_minute(dt: datetime) -> datetime:
    dt = as_utc(dt)
    return dt.replace(second=0, microsecond=0)


def ceil_to_minute(dt: datetime) -> datetime:
    dt = as_utc(dt)
    floored = floor_to_minute(dt)
    return floored if dt == floored else floored + MINUTE


@dataclass(frozen=True)
class TradeSpec:
    """Входные параметры сделки для одного прохода обработчика."""
    direction: str                 # BUY / SELL
    entry: float
    entry_at: datetime             # время доступности входа (created_at сигнала)
    sl: float                      # исходный стоп
    tp2: float                     # финальная цель
    tp1: Optional[float] = None    # уровень частичной фиксации (None → без PARTIAL)
    partial_share: float = 0.5     # доля позиции, фиксируемая на TP1
    ttl_deadline: Optional[datetime] = None  # entry_at + OUTCOME_TTL_DAYS


@dataclass(frozen=True)
class OutcomeState:
    """Сохранённое состояние исхода; второй опрос не начинает сделку заново."""
    phase: str = "OPEN"            # OPEN | AFTER_PARTIAL | CLOSED
    processed_through: Optional[datetime] = None
    resume_from: Optional[datetime] = None
    policy_version: Optional[str] = None

    @property
    def coverage_base(self) -> Optional[datetime]:
        """Минута, с которой обрабатываются свечи этого прохода."""
        if self.resume_from is not None:
            return as_utc(self.resume_from)
        if self.processed_through is not None:
            return as_utc(self.processed_through)
        return None


@dataclass(frozen=True)
class Observation:
    """Свечное (source="candle") или точечное (source="ticker") наблюдение."""
    source: str
    at: datetime                   # candle: открытие минуты; ticker: момент
    high: Optional[float] = None
    low: Optional[float] = None
    open: Optional[float] = None
    close: Optional[float] = None
    price: Optional[float] = None

    @classmethod
    def candle(cls, opened: datetime, open_: float, high: float,
               low: float, close: float) -> "Observation":
        return cls(source="candle", at=as_utc(opened), open=open_,
                   high=high, low=low, close=close)

    @classmethod
    def ticker(cls, at: datetime, price: float) -> "Observation":
        return cls(source="ticker", at=as_utc(at), price=price)

    @property
    def bar_close(self) -> datetime:
        return as_utc(self.at) + MINUTE


@dataclass(frozen=True)
class WalkPolicy:
    """Как трактовать этот проход: версия правил + момент наблюдения."""
    version: str = EXECUTION_POLICY_VERSION
    observed_at: Optional[datetime] = None
    # Опциональная политика: активный тейк в OPEN — сразу TP2, PARTIAL не
    # выдаётся (используется тестами/специальными режимами; адаптер трекера
    # его не ставит — истёкший исход закрывается исключением позднего
    # тикера из наблюдений + EXPIRED-фолбэком, см. outcome_tracker).
    suppress_partial: bool = False


@dataclass(frozen=True)
class WalkEvent:
    kind: str
    price: float                   # виртуальная цена = уровень барьера
    share: Optional[float]         # для PARTIAL — зафиксированная доля
    source: str                    # candle | ticker
    bar_open: Optional[datetime]
    bar_close: Optional[datetime]
    effective_at: datetime
    observed_at: datetime
    ambiguous: bool
    reason: str
    seq: int

    def event_key(self) -> str:
        """Устойчивый ключ события (к нему адаптер добавляет outcome_id)."""
        eff = self.effective_at.strftime("%Y%m%dT%H%M%S")
        return f"{self.kind}:{self.source}:{eff}:{self.seq}"


@dataclass
class WalkResult:
    events: list = field(default_factory=list)
    new_state: OutcomeState = field(default_factory=OutcomeState)
    processed_through: Optional[datetime] = None
    quality_flags: frozenset = frozenset()
    gaps: list = field(default_factory=list)      # [(gap_start, gap_end)] минуты
    candle_high: Optional[float] = None           # экстремумы обработанных свечей
    candle_low: Optional[float] = None


class _Phase:
    OPEN = "OPEN"
    AFTER_PARTIAL = "AFTER_PARTIAL"
    CLOSED = "CLOSED"


def _cross(spec: TradeSpec, level: float, high: float, low: float) -> bool:
    """Коснулся ли уровень барьера внутри диапазона наблюдения.

    Сторона определяется ПОЛОЖЕНИЕМ уровня относительно входа, а не
    направлением сделки: тейк у BUY — выше входа (high >= level), стоп —
    ниже (low <= level); у SELL зеркально. Уровень, совпавший с входом
    (безубыток), трактуется по направлению.
    """
    entry = spec.entry
    if level > entry:
        return high >= level
    if level < entry:
        return low <= level
    return low <= level if spec.direction == "BUY" else high >= level


def _candle_disposition(spec: TradeSpec, obs: Observation,
                        observed_at: datetime,
                        base: Optional[datetime]) -> str:
    """Судьба свечи: None — пригодна; иначе причина отбраковки.

    Незакрытая минута и минуты до входа/уже обработанные отбраковываются
    молча; entry_fragment дополнительно помечается в quality (п.1.4).
    Невалидный OHLC закрытой свечи → ValueError (проверка до исполнения).
    """
    if obs.open is None or obs.high is None or obs.low is None or obs.close is None:
        raise ValueError("candle observation missing OHLC fields")
    if obs.bar_close > observed_at:
        return "open_bar"
    entry_at = as_utc(spec.entry_at)
    if obs.bar_close <= entry_at:
        return "before_entry"
    if obs.at < entry_at:
        return "entry_fragment"
    if base is not None and obs.at < base:
        # Обработано предыдущим проходом — повторная обработка запрещена.
        return "already_processed"
    for value in (obs.open, obs.high, obs.low, obs.close):
        if not isfinite(value) or value <= 0:
            raise ValueError("invalid OHLC value in outcome observation")
    if (obs.high < obs.low or obs.high < max(obs.open, obs.close)
            or obs.low > min(obs.open, obs.close)):
        raise ValueError("inconsistent OHLC geometry in outcome observation")
    return None


def _step(spec: TradeSpec, phase: str, high: float, low: float,
          tp_active: float, post_partial_obs: bool) -> tuple[list, str]:
    """Один переход конечного автомата на одном наблюдении.

    post_partial_obs=True — PARTIAL произошёл В ЭТОМ же наблюдении (п.1.3:
    BE после TP1 в одном диапазоне никогда не утверждается как доказанный).
    """
    if phase == _Phase.OPEN:
        sl_hit = _cross(spec, spec.sl, high, low)
        tp_hit = _cross(spec, tp_active, high, low)
        if sl_hit and tp_hit:
            # п.1.3 строка 1: порядок неизвестен → консервативно SL.
            return [(KIND_SL, spec.sl, None, True)], _Phase.CLOSED
        if sl_hit:
            return [(KIND_SL, spec.sl, None, False)], _Phase.CLOSED
        if not tp_hit:
            return [], phase
        if tp_active == spec.tp2:
            # Частичный выход не задан/отключён → единственный активный тейк.
            return [(KIND_TP2, spec.tp2, None, False)], _Phase.CLOSED
        # TP1 достигнут: фиксируем долю и сразу продолжаем с новыми барьерами.
        events = [(KIND_PARTIAL, spec.tp1, spec.partial_share, False)]
        sub, new_phase = _step(spec, _Phase.AFTER_PARTIAL, high, low,
                               tp_active, post_partial_obs=True)
        return events + sub, new_phase

    # _Phase.AFTER_PARTIAL: барьеры — безубыток (entry) и TP2.
    be_hit = _cross(spec, spec.entry, high, low)
    tp2_hit = _cross(spec, spec.tp2, high, low)
    if be_hit and tp2_hit:
        # п.1.3: BE против TP2 → консервативно BE (строки 3 и 4).
        return [(KIND_BE, spec.entry, None, True)], _Phase.CLOSED
    if be_hit:
        # Внутри одного наблюдения с PARTIAL порядок не доказан (строка 3);
        # в последующей минуте BE достигнут однозначно (строка 5).
        return [(KIND_BE, spec.entry, None, post_partial_obs)], _Phase.CLOSED
    if tp2_hit:
        return [(KIND_TP2, spec.tp2, None, False)], _Phase.CLOSED
    return [], phase


def _validate_spec(spec: TradeSpec, observed_at: datetime,
                   entry_at: datetime) -> None:
    """Пригодность плана сделки до обработки (R5)."""
    if spec.direction not in ("BUY", "SELL"):
        raise ValueError(f"invalid trade direction: {spec.direction!r}")
    for name in ("entry", "sl", "tp2"):
        value = getattr(spec, name)
        if value is None or not isfinite(value) or value <= 0:
            raise ValueError(f"invalid {name} price: {value!r}")
    if spec.tp1 is not None and (not isfinite(spec.tp1) or spec.tp1 <= 0):
        raise ValueError(f"invalid tp1 price: {spec.tp1!r}")
    if (spec.partial_share is None or not isfinite(spec.partial_share)
            or not 0 < spec.partial_share < 1):
        raise ValueError(f"invalid partial_share: {spec.partial_share!r}")
    if entry_at > observed_at:
        raise ValueError("trade entry is after the observation time")
    if spec.direction == "BUY":
        if not spec.sl < spec.entry < spec.tp2:
            raise ValueError(
                f"BUY barriers out of order: sl={spec.sl} entry={spec.entry} "
                f"tp2={spec.tp2}"
            )
        if spec.tp1 is not None and not spec.entry < spec.tp1 <= spec.tp2:
            raise ValueError(
                f"BUY tp1 outside (entry, tp2]: entry={spec.entry} "
                f"tp1={spec.tp1} tp2={spec.tp2}"
            )
    else:
        if not spec.sl > spec.entry > spec.tp2:
            raise ValueError(
                f"SELL barriers out of order: sl={spec.sl} entry={spec.entry} "
                f"tp2={spec.tp2}"
            )
        if spec.tp1 is not None and not spec.entry > spec.tp1 >= spec.tp2:
            raise ValueError(
                f"SELL tp1 outside [tp2, entry): entry={spec.entry} "
                f"tp1={spec.tp1} tp2={spec.tp2}"
            )


def _validate_state(state: OutcomeState) -> None:
    """Совместимость входного состояния: известная фаза, выровненные курсоры."""
    if state.phase not in (_Phase.OPEN, _Phase.AFTER_PARTIAL, _Phase.CLOSED):
        raise ValueError(f"invalid outcome phase: {state.phase!r}")
    for name in ("processed_through", "resume_from"):
        value = getattr(state, name)
        if value is None:
            continue
        moment = as_utc(value)
        if moment != floor_to_minute(moment):
            raise ValueError(f"state.{name} is not minute-aligned: {value!r}")


def _split_observations(observations: list, observed_at: datetime,
                        entry_at: datetime) -> tuple:
    """Строгая проверка ПОЛНОГО набора до частичного применения (R5).

    Обратный порядок/дубликаты свечей и тикер вне [entry_at, observed_at]
    — ошибки входа, а не «менее полные данные»: они отклоняются целиком,
    до любого события. Пропуски (дыры) — отдельная ситуация и остаются
    GAP-логикой основного цикла.
    """
    candles: list = []
    ticker_obs: Optional[Observation] = None
    last_open: Optional[datetime] = None
    for obs in observations:
        if obs.source == "candle":
            if ticker_obs is not None:
                raise ValueError("candle observation after ticker")
            at = as_utc(obs.at)
            if at != floor_to_minute(at):
                raise ValueError(f"candle timestamp not minute-aligned: {obs.at!r}")
            if last_open is not None and at <= last_open:
                raise ValueError(
                    "candle observations must be strictly ordered by minute "
                    f"(got {at} after {last_open})"
                )
            last_open = at
            if (obs.open is None or obs.high is None
                    or obs.low is None or obs.close is None):
                raise ValueError("candle observation missing OHLC fields")
            for value in (obs.open, obs.high, obs.low, obs.close):
                if not isfinite(value) or value <= 0:
                    raise ValueError("invalid OHLC value in outcome observation")
            if (obs.high < obs.low or obs.high < max(obs.open, obs.close)
                    or obs.low > min(obs.open, obs.close)):
                raise ValueError("inconsistent OHLC geometry in outcome observation")
            candles.append(obs)
        elif obs.source == "ticker":
            if ticker_obs is not None:
                raise ValueError("duplicate ticker observation")
            if obs.price is None or not isfinite(obs.price) or obs.price <= 0:
                raise ValueError(f"invalid ticker price: {obs.price!r}")
            at = as_utc(obs.at)
            if at < entry_at:
                raise ValueError(
                    f"ticker observation before entry: {at} < {entry_at}"
                )
            if at > observed_at:
                raise ValueError(
                    f"ticker observation in the future: {at} > {observed_at}"
                )
            ticker_obs = obs
        else:
            raise ValueError(f"unknown observation source: {obs.source}")
    return candles, ticker_obs


def _emit_events(events: list, quality: set, step_events: list, *,
                 source: str, bar_open: Optional[datetime],
                 bar_close: Optional[datetime], effective_at: datetime,
                 observed_at: datetime, reason: str) -> None:
    """Добавить события одного перехода автомата, сохранив seq и качество."""
    for kind, price, share, ambiguous in step_events:
        events.append(WalkEvent(
            kind=kind, price=price, share=share, source=source,
            bar_open=bar_open, bar_close=bar_close,
            effective_at=effective_at, observed_at=observed_at,
            ambiguous=ambiguous,
            reason=("one_minute_rule" if ambiguous else reason),
            seq=len(events),
        ))
        if ambiguous:
            quality.add("ambiguous")
        if kind == KIND_PARTIAL:
            quality.add("candle_partial" if source == "candle"
                        else "ticker_partial")


def walk_outcome_events(trade_spec: TradeSpec, state: OutcomeState,
                        observations: list, policy: WalkPolicy) -> WalkResult:
    """Последовательно обработать наблюдения и вернуть события + состояние.

    Весь переданный набор валидируется ДО выпуска событий (R5): невалидный
    вход (обратный порядок/дубликаты свечей, невыровненные метки, доля вне
    (0;1), тикер до входа или после observed_at, неизвестная фаза) →
    ValueError, никаких событий и никакого продвижения курсора. Адаптер
    трактует это как отказ окна, а не как «данные проверены».
    """
    if policy.observed_at is None:
        raise ValueError("WalkPolicy.observed_at is required")
    observed_at = as_utc(policy.observed_at)
    entry_at = as_utc(trade_spec.entry_at)

    _validate_spec(trade_spec, observed_at, entry_at)
    _validate_state(state)
    candles, ticker_obs = _split_observations(observations, observed_at,
                                              entry_at)

    base = state.coverage_base
    if base is None:
        base = ceil_to_minute(entry_at)

    events: list = []
    gaps: list = []
    quality: set = set()
    phase = state.phase
    if trade_spec.entry_at != floor_to_minute(trade_spec.entry_at):
        quality.add("entry_fragment")

    processed_through = (as_utc(state.processed_through)
                         if state.processed_through is not None else base)
    resume_from: Optional[datetime] = (as_utc(state.resume_from)
                                       if state.resume_from is not None else None)

    # Активный тейк в OPEN: TP1 отключён политикой (истёкший исход) или не задан.
    if policy.suppress_partial or trade_spec.tp1 is None:
        tp_active = trade_spec.tp2
    else:
        tp_active = trade_spec.tp1

    ttl_boundary = (ceil_to_minute(trade_spec.ttl_deadline)
                    if trade_spec.ttl_deadline is not None else None)

    candle_high = candle_low = None
    last_candle_open: Optional[datetime] = None
    gap_hit = False

    for obs in candles:
        if phase == _Phase.CLOSED:
            break
        disposition = _candle_disposition(trade_spec, obs, observed_at, base)
        if disposition == "entry_fragment":
            quality.add("entry_fragment")
        if disposition is not None:
            continue

        # ── Пропуски: первая дыра останавливает проход (п.1.4) ─────────────
        if last_candle_open is None:
            if obs.at > base:
                gaps.append((base, obs.at))
                quality.add("gap")
                processed_through = base
                resume_from = obs.at
                gap_hit = True
                break
        elif obs.at > last_candle_open + MINUTE:
            gap_start = last_candle_open + MINUTE
            gaps.append((gap_start, obs.at))
            quality.add("gap")
            processed_through = gap_start
            resume_from = obs.at
            gap_hit = True
            break

        if ttl_boundary is not None and obs.bar_close > ttl_boundary:
            # Граница TTL не покрыта этой свечой: EXPIRED выдаст адаптер по
            # тикеру (degraded) либо следующий проход при полном покрытии.
            break

        # ── Open свечи — первая точка с ИЗВЕСТНЫМ порядком (R2) ────────────
        # Уровень, достигнутый на открытии, применяется раньше последующих
        # high/low: закрытие на open не отменяется более поздним экстремумом.
        # effective_at такого события — момент открытия, а не закрытие
        # минуты (известная точка отделена от неизвестного касания внутри
        # бара). PARTIAL на open продолжает остаток бара с новыми барьерами.
        if phase != _Phase.CLOSED:
            open_events, phase = _step(
                trade_spec, phase, obs.open, obs.open, tp_active,
                post_partial_obs=False,
            )
            _emit_events(
                events, quality, open_events, source="candle",
                bar_open=obs.at, bar_close=obs.bar_close,
                effective_at=obs.at, observed_at=observed_at,
                reason="barrier_open",
            )

        if phase != _Phase.CLOSED:
            # Остаток минуты: порядок high/low внутри него неизвестен.
            # PARTIAL, доказанный на open, порядок ОСТАТКА не подразумевает —
            # post_partial_obs=False здесь корректен, потому что переход
            # OPEN→AFTER_PARTIAL на этой же точке уже произошёл в шаге выше.
            step_events, phase = _step(
                trade_spec, phase, obs.high, obs.low, tp_active,
                post_partial_obs=False,
            )
            _emit_events(
                events, quality, step_events, source="candle",
                bar_open=obs.at, bar_close=obs.bar_close,
                effective_at=obs.bar_close, observed_at=observed_at,
                reason="barrier",
            )

        candle_high = obs.high if candle_high is None else max(candle_high, obs.high)
        candle_low = obs.low if candle_low is None else min(candle_low, obs.low)
        processed_through = obs.bar_close
        last_candle_open = obs.at
        # Продвижение покрытия поглощает ранее принятый пропуск: resume_from
        # живёт только пока после него не обработана ни одна свеча. Иначе
        # устаревший resume_from заставлял бы следующий проход стартовать до
        # processed_through и переобрабатывать уже закрытые минуты.
        resume_from = None

        # ── TTL: барьеры этой минуты приоритетнее, затем истечение ─────────
        if ttl_boundary is not None and obs.bar_close == ttl_boundary:
            if phase != _Phase.CLOSED:
                events.append(WalkEvent(
                    kind=KIND_EXPIRED, price=obs.close, share=None,
                    source="candle", bar_open=obs.at, bar_close=obs.bar_close,
                    effective_at=obs.bar_close, observed_at=observed_at,
                    ambiguous=False, reason="ttl_boundary", seq=len(events),
                ))
                phase = _Phase.CLOSED
            # Более поздние бары не улучшают результат истёкшей позиции.
            break

    # ── Тикер: точечное наблюдение после свечей ─────────────────────────────
    if ticker_obs is not None and phase != _Phase.CLOSED and not gap_hit:
        price = ticker_obs.price
        step_events, phase = _step(trade_spec, phase, price, price,
                                   tp_active, post_partial_obs=False)
        _emit_events(
            events, quality, step_events, source="ticker",
            bar_open=None, bar_close=None,
            effective_at=ticker_obs.at, observed_at=observed_at,
            reason="barrier_ticker",
        )
        if step_events:
            candle_high = price if candle_high is None else max(candle_high, price)
            candle_low = price if candle_low is None else min(candle_low, price)

    # ── PARTIAL по тикеру: свеча, содержащая момент фиксации, не применима
    # к новому BE — следующий свечный старт со следующей минуты (п.1.4) ────
    # Если позиция закрыта в ЭТОМ же наблюдении, «нового свечного состояния»
    # не будет — потерянный фрагмент и resume_from не имеют смысла.
    if (phase != _Phase.CLOSED and resume_from is None and ticker_obs is not None
            and any(e.kind == KIND_PARTIAL and e.source == "ticker" for e in events)):
        tick_floor = floor_to_minute(ticker_obs.at)
        gaps.append((tick_floor, tick_floor + MINUTE))
        quality.add("gap")
        resume_from = tick_floor + MINUTE
        processed_through = min(processed_through, tick_floor)

    if candle_high is None and ticker_obs is not None:
        candle_high = candle_low = ticker_obs.price

    new_state = OutcomeState(
        phase=phase,
        processed_through=processed_through,
        resume_from=resume_from,
        policy_version=policy.version,
    )
    return WalkResult(
        events=events,
        new_state=new_state,
        processed_through=processed_through,
        quality_flags=frozenset(quality),
        gaps=gaps,
        candle_high=candle_high,
        candle_low=candle_low,
    )
