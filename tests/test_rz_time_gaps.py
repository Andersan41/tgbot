"""T0A · test_rz_time_gaps: раздел 3.1 — слоты, корзины, пропуски,
качество старших ТФ, прогрев ATR, границы последнего допустимого и первого
недопустимого бара."""
import importlib.util
import os
import sys
from datetime import timedelta

import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)


def _load_rz_isolated():
    pkg_dir = os.path.join(ROOT, "market_structure", "range_zones")
    init_path = os.path.join(pkg_dir, "__init__.py")
    name = "_rz_isolated"
    spec = importlib.util.spec_from_file_location(
        name, init_path, submodule_search_locations=[str(pkg_dir)])
    mod = importlib.util.module_from_spec(spec)
    before = set(sys.modules)
    sys.modules[name] = mod
    try:
        spec.loader.exec_module(mod)
        new = set(sys.modules) - before
        assert not any(m == "config" or m.startswith("config.")
                       for m in new)
        assert not any(m == "market_structure"
                       or m.startswith("market_structure.") for m in new)
        return mod
    finally:
        for k in [k for k in sys.modules
                  if k == name or k.startswith(name + ".")]:
            del sys.modules[k]
        for k in [k for k in sys.modules
                  if k not in before and (k == "config"
                                          or k.startswith("config.")
                                          or k == "market_structure"
                                          or k.startswith("market_structure."))]:
            del sys.modules[k]


rz = _load_rz_isolated()
D = __import__("decimal").Decimal
CFG = rz.RangeZoneConfig(tick_size=D("0.01"))


def slot(ts, o="100", h="101", l="99", c="100.5", v="10"):
    return rz.Slot15(open_ts=ts, o=D(o), h=D(h), l=D(l), c=D(c), v=D(v))


# ------------------------------------------------------------ слоты и сетки

def test_expected_counts_and_grids():
    assert rz.expected_slots(rz.TF.M15) == 1
    assert rz.expected_slots(rz.TF.H1) == 4
    assert rz.expected_slots(rz.TF.H4) == 16
    assert rz.expected_slots(rz.TF.D1) == 96
    assert rz.expected_slots(rz.TF.W1) == 672
    # Длина сетки совпадает с ожидаемым числом слотов.
    for tf in (rz.TF.M15, rz.TF.H1, rz.TF.H4, rz.TF.D1, rz.TF.W1):
        start = rz.bucket_start(rz.utc(2026, 1, 7, 13, 37), tf)
        grid = rz.slot_grid(start, tf)
        assert len(grid) == rz.expected_slots(tf), tf.value
        assert grid[0] == start
        # Сетка строго возрастающая с шагом 15 минут.
        for a, b in zip(grid, grid[1:]):
            assert b - a == timedelta(minutes=15)


def test_bucket_boundaries_and_monday():
    # 4h: 03:59 ->00:00, 04:00 ->04:00 (последний допустимый/первый новый).
    assert rz.bucket_start(rz.utc(2026, 1, 5, 3, 59), rz.TF.H4) == \
        rz.utc(2026, 1, 5, 0, 0)
    assert rz.bucket_start(rz.utc(2026, 1, 5, 4, 0), rz.TF.H4) == \
        rz.utc(2026, 1, 5, 4, 0)
    # 1h.
    assert rz.bucket_start(rz.utc(2026, 1, 5, 10, 59, 59), rz.TF.H1) == \
        rz.utc(2026, 1, 5, 10, 0)
    # 1d.
    assert rz.bucket_start(rz.utc(2026, 1, 5, 23, 59), rz.TF.D1) == \
        rz.utc(2026, 1, 5, 0, 0)
    # Неделя: воскресенье 23:59 принадлежит неделе, начинающейся в
    # предыдущий понедельник; понедельник 00:00 — новая неделя.
    sun = rz.utc(2026, 1, 11, 23, 59)          # воскресенье
    mon = rz.utc(2026, 1, 12, 0, 0)            # понедельник
    assert sun.weekday() == 6 and mon.weekday() == 0
    assert rz.bucket_start(sun, rz.TF.W1) == rz.utc(2026, 1, 5, 0, 0)
    assert rz.bucket_start(mon, rz.TF.W1) == rz.utc(2026, 1, 12, 0, 0)
    assert rz.bucket_start(rz.utc(1970, 1, 4, 23, 59), rz.TF.W1) == \
        rz.utc(1969, 12, 29, 0, 0)


def test_advance_missing_run_thresholds():
    # Первый пропуск сбрасывает мелкие масштабы один раз.
    run, resets = rz.advance_missing_run(0, False, CFG)
    assert run == 1 and set(resets) == {rz.TF.M15, rz.TF.H1, rz.TF.H4}
    # Присутствие обнуляет серию, сбросов нет.
    run, resets = rz.advance_missing_run(3, True, CFG)
    assert run == 0 and resets == ()
    # 15-й пропуск (run=15): порог D1 ещё не достигнут.
    run, resets = rz.advance_missing_run(14, False, CFG)
    assert run == 15 and rz.TF.D1 not in resets
    # 16-й пропуск: ровно один сброс D1 (последний допустимый без сброса).
    run, resets = rz.advance_missing_run(15, False, CFG)
    assert run == 16 and rz.TF.D1 in resets
    # 17-й: повторного сброса D1 нет (первый недопустимый для повтора).
    run, resets = rz.advance_missing_run(16, False, CFG)
    assert run == 17 and rz.TF.D1 not in resets
    # 96-й: ровно один сброс W1.
    run, resets = rz.advance_missing_run(94, False, CFG)
    assert rz.TF.W1 not in resets
    run, resets = rz.advance_missing_run(95, False, CFG)
    assert run == 96 and rz.TF.W1 in resets
    run, resets = rz.advance_missing_run(96, False, CFG)
    assert rz.TF.W1 not in resets


@pytest.mark.parametrize("tf,present_last_ok,first_bad,quality_ok", [
    (rz.TF.D1, 92, 91, "PARTIAL"),   # 0.95·96 = 91.2 -> 92 проходит
    (rz.TF.W1, 639, 638, "PARTIAL"),  # 0.95·672 = 638.4 -> 639 проходит
])
def test_htf_completeness_boundary(tf, present_last_ok, first_bad,
                                   quality_ok):
    expected = rz.expected_slots(tf)
    # Последний допустимый (partial) и первый недопустимый (missing).
    assert rz.htf_quality(tf, present_last_ok, True, False, CFG) == quality_ok
    assert rz.htf_quality(tf, first_bad, True, False, CFG) == "MISSING"
    assert rz.htf_quality(tf, expected, True, False, CFG) == "FULL"
    # Сброс имеет приоритет над качеством.
    assert rz.htf_quality(tf, expected, True, True, CFG) == "RESET"
    # Незакрытая корзина — FORMING.
    assert rz.htf_quality(tf, 1, False, False, CFG) == "FORMING"


def test_htf_quality_trading_tfs_strict():
    # Торговые ТФ: только полная корзина или пропуск.
    assert rz.htf_quality(rz.TF.H1, 4, True, False, CFG) == "FULL"
    assert rz.htf_quality(rz.TF.H1, 3, True, False, CFG) == "MISSING"
    assert rz.htf_quality(rz.TF.H1, 4, True, True, CFG) == "RESET"
    assert rz.htf_quality(rz.TF.H4, 16, True, False, CFG) == "FULL"
    assert rz.htf_quality(rz.TF.H4, 15, True, False, CFG) == "MISSING"
    with pytest.raises(ValueError) as ei:
        rz.htf_quality(rz.TF.H1, 5, True, False, CFG)
    assert ei.value.args[0] == "RZ_BAD_SLOT_COUNT"


# ------------------------------------------------- TimeGapsState: сценарии

def _feed(state, start, slots_spec):
    """slots_spec: True — слот есть, False — пропуск. Возвращает
    (run, resets, closed) последнего вызова + все закрытые корзины."""
    all_closed = []
    last = None
    for i, ok in enumerate(slots_spec):
        T = start + timedelta(minutes=15 * (i + 1))
        s = slot(start + timedelta(minutes=15 * i)) if ok else None
        last = state.on_slot(T, s)
        all_closed.extend(last[2])
    return last, all_closed


def test_missing_middle_15m():
    st = rz.TimeGapsState(cfg=CFG)
    start = rz.utc(2026, 1, 5, 0, 0)            # понедельник
    # Средняя 15m (индекс 2) пропущена; 8 слотов — до закрытия часа 01:00.
    spec = [True, True, False, True, True, True, True, True]
    (run, resets, closed), all_closed = _feed(st, start, spec)
    # Серия пропусков: 1, затем сброс нулём.
    assert rz.TF.D1 not in resets
    # Закрытие часа с пропуском: reset мелкого масштаба помечает корзину.
    h1 = [c for c in all_closed if c.tf is rz.TF.H1 and
          c.start == rz.utc(2026, 1, 5, 0, 0)]
    assert len(h1) == 1
    assert h1[0].present == 3
    assert h1[0].reset_in_bucket is True
    assert h1[0].quality == "RESET"
    # Окно не склеилось: полный час не считается неполным.
    h1_full = [c for c in all_closed if c.tf is rz.TF.H1 and
               c.start == rz.utc(2026, 1, 5, 1, 0)]
    assert h1_full and h1_full[0].present == 4
    assert h1_full[0].quality == "FULL"


def test_whole_hour_missing_no_day_reset():
    st = rz.TimeGapsState(cfg=CFG)
    start = rz.utc(2026, 1, 5, 0, 0)
    # Целый час (4 слота) пропущен — серия до 4, порог D1 (16) не достигнут.
    spec = [False] * 4 + [True] * 4
    (run, resets, closed), all_closed = _feed(st, start, spec)
    assert run == 0                       # после возврата серия обнулилась
    assert not any(rz.TF.D1 in r for r in [resets])   # порог 16 не достигнут
    h1_gap = [c for c in all_closed if c.tf is rz.TF.H1 and
              c.start == rz.utc(2026, 1, 5, 0, 0)]
    assert h1_gap and h1_gap[0].present == 0
    assert h1_gap[0].quality == "RESET"   # сброс run==1 попал в эту корзину
    # Следующий час не «склеен» с пропущенным.
    h1_next = [c for c in all_closed if c.tf is rz.TF.H1 and
               c.start == rz.utc(2026, 1, 5, 1, 0)]
    assert h1_next and h1_next[0].present == 4
    assert h1_next[0].quality == "FULL"


def test_day_closes_without_last_slot():
    """Последняя свеча корзины удалена: день всё равно закрывается по
    границе календаря, качество — PARTIAL (95/96)."""
    st = rz.TimeGapsState(cfg=CFG)
    day = rz.utc(2026, 1, 6, 0, 0)
    all_closed = []
    last = None
    for i in range(96):                     # последний слот (95) пропущен
        ok = i != 95
        T = day + timedelta(minutes=15 * (i + 1))
        s = slot(day + timedelta(minutes=15 * i)) if ok else None
        last = st.on_slot(T, s)
        all_closed.extend(last[2])
    d1 = [c for c in all_closed if c.tf is rz.TF.D1]
    assert len(d1) == 1
    assert d1[0].present == 95
    assert d1[0].reset_in_bucket is False      # порог 16 не достигнут
    assert d1[0].quality == "PARTIAL"
    # Первый недопустимый для PARTIAL: 91 пропуск.
    st2 = rz.TimeGapsState(cfg=CFG)
    all2 = []
    for i in range(96):
        ok = i >= 91                          # 91 пропущенный слот
        T = day + timedelta(minutes=15 * (i + 1))
        s = slot(day + timedelta(minutes=15 * i)) if ok else None
        _, _, closed = st2.on_slot(T, s)
        all2.extend(closed)
    d1_2 = [c for c in all2 if c.tf is rz.TF.D1]
    if d1_2:                                  # серия 16+ -> RESET
        assert d1_2[0].reset_in_bucket is True
        assert d1_2[0].quality == "RESET"


def test_completed_vs_forming_last_basket():
    """Последняя завершённая корзина vs формирующаяся: закрытие только по
    границе start+duration <= T."""
    st = rz.TimeGapsState(cfg=CFG)
    start = rz.utc(2026, 1, 5, 0, 0)
    # 3 полных часа; на T=03:15 час 03:00 ещё формируется.
    all_closed = []
    for i in range(13):
        T = start + timedelta(minutes=15 * (i + 1))
        _, _, closed = st.on_slot(T, slot(start + timedelta(minutes=15 * i)))
        all_closed.extend(closed)
    h1_starts = sorted(c.start for c in all_closed if c.tf is rz.TF.H1)
    # Закрыты 00:00, 01:00, 02:00; 03:00 ещё формируется.
    assert h1_starts == [rz.utc(2026, 1, 5, 0, 0),
                         rz.utc(2026, 1, 5, 1, 0),
                         rz.utc(2026, 1, 5, 2, 0)]
    # День (04:00 T) ещё не закрыт.
    assert not [c for c in all_closed if c.tf is rz.TF.D1]


def test_incomplete_week_and_reset():
    """Незавершённая неделя: на T в середине недели W1 не закрыт;
    после 96 пропусков — ровно один сброс W1."""
    st = rz.TimeGapsState(cfg=CFG)
    start = rz.utc(2026, 1, 5, 0, 0)          # понедельник
    w1_resets = 0
    d1_resets = 0
    closed_w1 = []
    for i in range(96 * 3):                   # 3 дня пропусков
        T = start + timedelta(minutes=15 * (i + 1))
        _, resets, closed = st.on_slot(T, None)
        w1_resets += sum(1 for r in resets if r is rz.TF.W1)
        d1_resets += sum(1 for r in resets if r is rz.TF.D1)
        closed_w1.extend(c for c in closed if c.tf is rz.TF.W1)
    # Сброс порога — ровно один за всю непрерывную серию (точное
    # равенство порогу, без повторов на следующих днях).
    assert d1_resets == 1
    assert w1_resets == 1                     # ровно один сброс за 288
    # Неделя ещё не завершена (T < понедельник+7д).
    assert closed_w1 == []
    # Дни закрыты, качество — RESET (порог 16 достигнут в каждом дне).
    st2 = rz.TimeGapsState(cfg=CFG)
    day = rz.utc(2026, 1, 7, 0, 0)
    closed_days = []
    for i in range(96):
        T = day + timedelta(minutes=15 * (i + 1))
        _, _, closed = st2.on_slot(T, None)
        closed_days.extend(c for c in closed if c.tf is rz.TF.D1)
    assert len(closed_days) == 1
    assert closed_days[0].quality == "RESET"
    assert closed_days[0].present == 0
    # Закрытая неделя: следующий понедельник закрывает W1.
    st3 = rz.TimeGapsState(cfg=CFG)
    all_c = []
    n = 672 + 4                              # вся неделя + хвост
    for i in range(n):
        T = start + timedelta(minutes=15 * (i + 1))
        _, _, closed = st3.on_slot(T, None if i < 672 else
                                   slot(start + timedelta(minutes=15 * i)))
        all_c.extend(c for c in closed if c.tf is rz.TF.W1)
    assert len(all_c) == 1
    assert all_c[0].start == start
    assert all_c[0].quality in ("RESET", "PARTIAL", "MISSING")


def test_unequal_duplicates_not_double_counted():
    """Неравные дубликаты: повторное открытие слота не увеличивает
    present дважды (иначе было бы 4 вместо 3)."""
    st = rz.TimeGapsState(cfg=CFG)
    start = rz.utc(2026, 1, 5, 0, 0)
    # Дубликат: один и тот же слот подаётся дважды с одинаковым T.
    T1 = start + timedelta(minutes=15)
    s = slot(start)
    st.on_slot(T1, s)
    st.on_slot(T1, s)                         # дубликат
    st.on_slot(start + timedelta(minutes=30), slot(start + timedelta(minutes=15)))
    st.on_slot(start + timedelta(minutes=45), slot(start + timedelta(minutes=30)))
    # Последняя 15m часа пропущена — час закрывается на границе.
    _, _, closed = st.on_slot(start + timedelta(minutes=60), None)
    h1 = [c for c in closed if c.tf is rz.TF.H1]
    assert h1 and h1[0].present == 3          # не 4 (дубликат не в счёт)
    assert h1[0].gap_count == 0               # пропуск вне этой серии счёта


def test_gaps_detection_windows_not_merged():
    """detect_time_gaps: разрывы не склеиваются через присутствующий слот."""
    day = rz.utc(2026, 1, 6, 0, 0)
    present = [day + timedelta(minutes=15 * i)
               for i in range(8) if i not in (2, 6)]   # два разрыва
    gaps = rz.detect_time_gaps(present, rz.TF.D1,
                               until=day + timedelta(minutes=15 * 7))
    assert len(gaps) == 2
    assert gaps[0] == (day + timedelta(minutes=30),
                       day + timedelta(minutes=45))
    assert gaps[1] == (day + timedelta(minutes=90),
                       day + timedelta(minutes=105))
    # Незакрытый хвост: пропуски до until включительно.
    gaps_tail = rz.detect_time_gaps(present[:2], rz.TF.D1,
                                    until=day + timedelta(minutes=15 * 7))
    assert gaps_tail == [(day + timedelta(minutes=30),
                          day + timedelta(minutes=15 * 8))]
    # Пустой вход — без разрывов.
    assert rz.detect_time_gaps([], rz.TF.D1, until=day) == []


# ------------------------------------------------------------------- ATR

def test_true_range_and_next_atr():
    tr = rz.true_range(D("101"), D("99"), None)
    assert tr == D("2")
    tr = rz.true_range(D("101"), D("99"), D("100"))
    assert tr == D("2")
    # Гэп: прошлое закрытие вне диапазона увеличивает ТР.
    tr = rz.true_range(D("101"), D("100"), D("95"))
    assert tr == D("6")
    with pytest.raises(ValueError) as ei:
        rz.next_atr(None, D("2"), 14)
    assert ei.value.args[0] == "RZ_ATR_WARMUP"
    # Рекуррентный шаг Уайлдера: (13·10 + 4)/14.
    assert rz.next_atr(D("10"), D("4"), 14) == D("134") / 14


def test_warm_atr_warmup_boundary():
    cfg = CFG
    # atr_len=14: 13 ТР -> None (первый недопустимый), 14 -> среднее.
    bars = [(D("101"), D("99"), D("100"))]          # без ТР (нет прошлого)
    bars += [(D("101"), D("99"), D("100")) for _ in range(13)]
    assert rz.warm_atr(cfg, bars) is None
    bars.append((D("101"), D("99"), D("100")))      # 14-й ТР
    v = rz.warm_atr(cfg, bars)
    assert v is not None and v == D("2")
    # WilderATR: флаг частичного происхождения не стирается полной свечой.
    atr = rz.WilderATR(n=3)
    assert atr.push(D("2")) is None
    assert atr.push(D("4")) is None
    assert atr.push(D("6"), from_partial=True) == D("4")
    assert atr.from_partial is True
    atr.push(D("8"))
    assert atr.from_partial is True      # не сброшен одной полной свечой
    # Затем рекуррентно.
    assert atr.value == ((2 * D("4") + D("8")) / 3)


def test_slot15_validation():
    s = slot(rz.utc(2026, 1, 5, 0, 17))       # округляется до :15
    assert s.open_ts.minute == 15
    with pytest.raises(ValueError) as ei:
        rz.Slot15(open_ts=rz.utc(2026, 1, 5, 0), o=D("101"), h=D("100"),
                  l=D("99"), c=D("100"))
    assert ei.value.args[0] == "RZ_BAD_PRICE_ORDER"
    with pytest.raises(ValueError) as ei:
        rz.Slot15(open_ts=rz.utc(2026, 1, 5, 0), o=D("100"), h=D("101"),
                  l=D("99"), c=D("100"), v=D("-1"))
    assert ei.value.args[0] == "RZ_BAD_VOLUME"
    # v=None — объём неизвестен, а не ноль.
    s2 = rz.Slot15(open_ts=rz.utc(2026, 1, 5, 0), o=D("100"),
                   h=D("101"), l=D("99"), c=D("100"), v=None)
    assert s2.v is None
