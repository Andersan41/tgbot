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
    # Закрытый хвост: последняя 15m потеряна, но корзина закрыта по
    # календарной границе и несёт согласованный OHLCV по 95 слотам.
    assert d1[0].o == D("100") and d1[0].h == D("101")
    assert d1[0].l == D("99") and d1[0].c == D("100.5")
    assert d1[0].v == D("950")                 # 95 · 10, без масштаба
    assert d1[0].first_seen_open_utc == day
    assert d1[0].last_seen_open_utc == day + timedelta(minutes=15 * 94)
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


def test_duplicate_slot_is_noop_and_changed_duplicate_conflicts():
    """A02 (2.1 п.1): точный повтор слота ничего не меняет, а действительно
    изменённый дубль того же T — конфликт, блокирующий сегмент.

    Прежний тест передавал один и тот же объект и не проверял ни неравный
    дубль, ни идемпотентность («неравный» дубль был равен по факту)."""
    st = rz.TimeGapsState(cfg=CFG)
    start = rz.utc(2026, 1, 5, 0, 0)
    T1 = start + timedelta(minutes=15)
    r1 = st.on_slot(T1, slot(start))
    # Повтор того же слота другим объектом с теми же значениями — no-op.
    r2 = st.on_slot(T1, slot(start))
    assert r2 == (r1[0], (), ())
    assert st.run == r1[0]
    st.on_slot(start + timedelta(minutes=30), slot(start + timedelta(minutes=15)))
    st.on_slot(start + timedelta(minutes=45), slot(start + timedelta(minutes=30)))
    # Последняя 15m часа пропущена — час закрывается на границе.
    _, _, closed = st.on_slot(start + timedelta(minutes=60), None)
    h1 = [c for c in closed if c.tf is rz.TF.H1]
    assert h1 and h1[0].present == 3          # не 4 (дубликат не в счёт)
    assert h1[0].gap_count == 0               # пропуск вне этой серии счёта
    # Действительно изменённый дубль того же T: конфликт, состояние не тронуто.
    st2 = rz.TimeGapsState(cfg=CFG)
    st2.on_slot(T1, slot(start))
    with pytest.raises(ValueError) as ei:
        st2.on_slot(T1, slot(start, c="101"))
    assert ei.value.args[0] == "RZ_SLOT_CONFLICT"
    assert st2.run == 0                      # после конфликта состояние прежнее


def test_repeat_missing_slot_does_not_advance_run():
    """A02 (2.1 п.1): повтор пропуска не двигает серию — иначе 15 реальных
    пропусков с повтором последнего дали бы сброс D1 раньше времени."""
    st = rz.TimeGapsState(cfg=CFG)
    start = rz.utc(2026, 1, 5, 0, 0)
    for i in range(15):
        T = start + timedelta(minutes=15 * (i + 1))
        run, resets, _ = st.on_slot(T, None)
        assert run == i + 1
        assert rz.TF.D1 not in resets
        # Точный повтор того же пропуска ничего не меняет.
        assert st.on_slot(T, None) == (run, (), ())
    assert st.run == 15
    # 16-й пропуск — ровно один сброс D1; его повтор сброса не даёт.
    T16 = start + timedelta(minutes=15 * 16)
    run, resets, _ = st.on_slot(T16, None)
    assert run == 16 and rz.TF.D1 in resets
    assert st.on_slot(T16, None) == (16, (), ())


def test_on_slot_rejects_off_grid_label():
    """A02 (2.1 п.1): метка T вне сетки 15m отклоняется, не округляется."""
    st = rz.TimeGapsState(cfg=CFG)
    start = rz.utc(2026, 1, 5, 0, 0)
    with pytest.raises(ValueError) as ei:
        st.on_slot(start + timedelta(minutes=17), None)
    assert ei.value.args[0] == "RZ_SLOT_TIME"
    assert st.run == 0                      # состояние не изменено
    # Слот, не заканчивающийся ровно в T, тоже отклоняется.
    with pytest.raises(ValueError) as ei:
        st.on_slot(start + timedelta(minutes=30),
                   rz.Slot15(open_ts=start, o=D("100"), h=D("101"),
                             l=D("99"), c=D("100.5"), v=D("10")))
    assert ei.value.args[0] == "RZ_SLOT_TIME"
    # Порядок курсора T: более раннее T после более позднего не принимается.
    st.on_slot(start + timedelta(minutes=15), None)
    st.on_slot(start + timedelta(minutes=30), None)
    with pytest.raises(ValueError) as ei:
        st.on_slot(start + timedelta(minutes=15), None)
    assert ei.value.args[0] == "RZ_TIME_ORDER"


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
    # Хвост закрывается на T: слот, открывающийся в T, ещё не завершён
    # и в разрыв не попадает (A02, единая граница open<T; прежнее
    # включительное ожидание (30m, 2h) относилось к слоту в T).
    gaps_tail = rz.detect_time_gaps(present[:2], rz.TF.D1,
                                    until=day + timedelta(minutes=15 * 7))
    assert gaps_tail == [(day + timedelta(minutes=30),
                          day + timedelta(minutes=15 * 7))]
    # Пустой вход — без разрывов.
    assert rz.detect_time_gaps([], rz.TF.D1, until=day) == []


def test_detect_time_gaps_exclusive_until_and_grid():
    """A02 (2.1 п.1): граница open<T — слот в момент T ещё формируется;
    метки вне сетки 15m отклоняются, а не округляются."""
    day = rz.utc(2026, 1, 6, 0, 0)
    # Слот, открывающийся в T, не считается пропуском (прежний код давал
    # ложный разрыв (T, T+15m)).
    assert rz.detect_time_gaps([day], rz.TF.D1,
                               until=day + timedelta(minutes=15)) == []
    # Хвост закрывается ровно на T включительно как конец интервала.
    assert rz.detect_time_gaps([day], rz.TF.D1,
                               until=day + timedelta(hours=2)) == [
        (day + timedelta(minutes=15), day + timedelta(hours=2))]
    # Метка T вне сетки — ошибка без округления.
    with pytest.raises(ValueError) as ei:
        rz.detect_time_gaps([day], rz.TF.D1,
                            until=day + timedelta(minutes=17))
    assert ei.value.args[0] == "RZ_SLOT_TIME"
    # Метка слота вне сетки — ошибка без округления.
    with pytest.raises(ValueError) as ei:
        rz.detect_time_gaps([day + timedelta(minutes=17)], rz.TF.D1,
                            until=day + timedelta(hours=1))
    assert ei.value.args[0] == "RZ_SLOT_TIME"
    # Нормальная сетка работает.
    assert rz.detect_time_gaps([day, day + timedelta(minutes=15)],
                               rz.TF.D1,
                               until=day + timedelta(minutes=30)) == []


def test_detect_time_gaps_truncated_start_not_gaps():
    """A02 (2.1 п.2): обрезанная левая граница источника не превращается
    в пропуски до первого наблюдённого слота — разрывы только внутри
    проверенного интервала."""
    day = rz.utc(2026, 1, 6, 0, 0)
    # Наблюдение начинается в 13:00: 13:00, 13:15, 13:45 (13:30 потерян).
    present = [day + timedelta(hours=13) + timedelta(minutes=15 * i)
               for i in (0, 1, 3)]
    gaps = rz.detect_time_gaps(present, rz.TF.D1,
                               until=day + timedelta(hours=14))
    assert gaps == [(day + timedelta(hours=13, minutes=30),
                     day + timedelta(hours=13, minutes=45))]
    # До 13:00 пропусков нет.
    assert all(g[0] >= day + timedelta(hours=13) for g in gaps)


def test_left_truncated_source_no_artificial_bucket():
    """A02 (2.1 п.2): корзина, начавшаяся раньше первого наблюдения, —
    обрезка источника, а не пропуски: искусственная корзина не выдаётся,
    первая полная календарная область выдаётся целиком."""
    st = rz.TimeGapsState(cfg=CFG)
    start = rz.utc(2026, 1, 6, 13, 0)          # вторник, источник с 13:00
    all_closed = []
    for i in range(44):                        # слоты 13:00..23:45
        T = start + timedelta(minutes=15 * (i + 1))
        _, _, closed = st.on_slot(T, slot(start + timedelta(minutes=15 * i)))
        all_closed.extend(closed)
    # Обрезанный слева вторник не порождает дневной корзины.
    assert not [c for c in all_closed if c.tf is rz.TF.D1]
    # Час 13:00 начинается ровно с начала наблюдения — полная область.
    h1_first = [c for c in all_closed if c.tf is rz.TF.H1
                and c.start == rz.utc(2026, 1, 6, 13, 0)]
    assert len(h1_first) == 1 and h1_first[0].present == 4
    assert h1_first[0].quality == "FULL"
    # Час 12:00 и H4 12:00 до начала наблюдения — искусственные, не выданы.
    assert not [c for c in all_closed if c.tf is rz.TF.H1
                and c.start == rz.utc(2026, 1, 6, 12, 0)]
    assert not [c for c in all_closed if c.tf is rz.TF.H4
                and c.start == rz.utc(2026, 1, 6, 12, 0)]
    # Следующий полный день выдаётся целиком.
    day2 = rz.utc(2026, 1, 7, 0, 0)
    for i in range(96):
        T = day2 + timedelta(minutes=15 * (i + 1))
        _, _, closed = st.on_slot(T, slot(day2 + timedelta(minutes=15 * i)))
        all_closed.extend(closed)
    d1 = [c for c in all_closed if c.tf is rz.TF.D1]
    assert len(d1) == 1 and d1[0].start == day2
    assert d1[0].present == 96 and d1[0].quality == "FULL"


def test_bucket_close_carries_full_ohlcv():
    """A02 (2.1 п.2): закрытая корзина несёт O первого, max H, min L,
    C последнего, ненормированную сумму V, число слотов, первую и
    последнюю метки и качество — а не только счётчики."""
    st = rz.TimeGapsState(cfg=CFG)
    start = rz.utc(2026, 1, 5, 0, 0)
    spec = [
        ("90", "95", "88", "92", "10"),
        ("92", "120", "91", "118", "20"),      # max H = 120
        ("118", "119", "70", "115", "30"),     # min L = 70
        ("115", "116", "97", "99", "40"),      # C последнего = 99
    ]
    closed = []
    for i, (o, h, l, c, v) in enumerate(spec):
        T = start + timedelta(minutes=15 * (i + 1))
        s = rz.Slot15(open_ts=start + timedelta(minutes=15 * i),
                      o=D(o), h=D(h), l=D(l), c=D(c), v=D(v))
        _, _, cl = st.on_slot(T, s)
        closed.extend(cl)
    h1 = [b for b in closed if b.tf is rz.TF.H1]
    assert len(h1) == 1
    b = h1[0]
    assert b.o == D("90") and b.h == D("120") and b.l == D("70")
    assert b.c == D("99") and b.v == D("100")     # 10+20+30+40, без масштаба
    assert b.present == 4
    assert b.first_seen_open_utc == start
    assert b.last_seen_open_utc == start + timedelta(minutes=45)
    assert b.quality == "FULL" and b.reset_in_bucket is False

    # Неизвестный объём одной свечи делает сумму неизвестной, а не нулём.
    st2 = rz.TimeGapsState(cfg=CFG)
    closed2 = []
    for i in range(4):
        T = start + timedelta(minutes=15 * (i + 1))
        v = None if i == 2 else D("10")
        s = rz.Slot15(open_ts=start + timedelta(minutes=15 * i),
                      o=D("100"), h=D("101"), l=D("99"), c=D("100.5"), v=v)
        _, _, cl = st2.on_slot(T, s)
        closed2.extend(cl)
    h1b = [b for b in closed2 if b.tf is rz.TF.H1]
    assert len(h1b) == 1 and h1b[0].v is None
    # Час без единого слота: OHLCV не выдумываются.
    st3 = rz.TimeGapsState(cfg=CFG)
    closed3 = []
    for i in range(4):
        T = start + timedelta(minutes=15 * (i + 1))
        _, _, cl = st3.on_slot(T, None)
        closed3.extend(cl)
    h1c = [b for b in closed3 if b.tf is rz.TF.H1]
    assert len(h1c) == 1 and h1c[0].present == 0
    assert (h1c[0].o, h1c[0].h, h1c[0].l, h1c[0].c, h1c[0].v) == \
        (None, None, None, None, None)


@pytest.mark.parametrize("tf,present,quality", [
    (rz.TF.D1, 96, "FULL"), (rz.TF.D1, 95, "PARTIAL"),
    (rz.TF.D1, 92, "PARTIAL"), (rz.TF.D1, 91, "MISSING"),
    (rz.TF.W1, 672, "FULL"), (rz.TF.W1, 671, "PARTIAL"),
    (rz.TF.W1, 639, "PARTIAL"), (rz.TF.W1, 638, "MISSING"),
])
def test_quality_flags_96_95_92_91_and_672_671_639_638(tf, present,
                                                        quality):
    """A02 (3.1): признаки корзин на последнем допустимом и первом
    недопустимом значении; без округления процента."""
    assert rz.classify_bucket(tf, present, True, False, CFG) == quality
    # Сброс приоритетнее процента.
    assert rz.classify_bucket(tf, present, True, True, CFG) == "RESET"


def test_day_quality_missing_scattered_without_reset():
    """A02 (3.1): 91/96 без серии 16 — признак MISSING, а не RESET;
    качество корзины читается из фактического закрытия."""
    st = rz.TimeGapsState(cfg=CFG)
    day = rz.utc(2026, 1, 6, 0, 0)
    all_closed = []
    for i in range(96):
        T = day + timedelta(minutes=15 * (i + 1))
        ok = i >= 5                          # 5 разбросанных пропусков
        s = slot(day + timedelta(minutes=15 * i)) if ok else None
        _, _, closed = st.on_slot(T, s)
        all_closed.extend(closed)
    d1 = [c for c in all_closed if c.tf is rz.TF.D1]
    assert len(d1) == 1
    assert d1[0].present == 91
    assert d1[0].reset_in_bucket is False
    assert d1[0].quality == "MISSING"


def test_reset_thresholds_across_midnight():
    """A02 (3.1): серия пропусков через границу суток — сброс D1 ровно на
    16-м пропуске, W1 ровно на 96-м; 15 и 95 сброса не дают."""
    st = rz.TimeGapsState(cfg=CFG)
    start = rz.utc(2026, 1, 5, 0, 0)          # понедельник
    d1_fires, w1_fires, closed_d1 = [], [], []
    for i in range(192):                      # два полных дня
        T = start + timedelta(minutes=15 * (i + 1))
        ok = i < 81                           # 81 слот есть, дальше пропуски
        s = slot(start + timedelta(minutes=15 * i)) if ok else None
        run, resets, closed = st.on_slot(T, s)
        if rz.TF.D1 in resets:
            d1_fires.append(run)
        if rz.TF.W1 in resets:
            w1_fires.append(run)
        closed_d1.extend(c for c in closed if c.tf is rz.TF.D1)
    assert d1_fires == [16]                   # ровно один, на 16-м пропуске
    assert w1_fires == [96]                   # ровно один, на 96-м пропуске
    assert st.run == 96 + 15
    # День 1 закрыт до 16-го пропуска: без сброса, 81/96 — MISSING.
    day1 = [c for c in closed_d1 if c.start == start]
    assert len(day1) == 1 and day1[0].present == 81
    assert day1[0].reset_in_bucket is False
    assert day1[0].quality == "MISSING"
    # День 2 целиком пропущен и закрыт со сбросом, достигнутым через
    # полночь.
    day2 = [c for c in closed_d1 if c.start == start + timedelta(days=1)]
    assert len(day2) == 1 and day2[0].present == 0
    assert day2[0].reset_in_bucket is True
    assert day2[0].quality == "RESET"


def test_week_accumulates_directly_from_m15():
    """A02 (2.1 п.2): неделя накапливается непосредственно из потока M15
    (672/672) и закрывается с полным OHLCV."""
    st = rz.TimeGapsState(cfg=CFG)
    start = rz.utc(2026, 1, 5, 0, 0)          # понедельник
    all_closed = []
    for i in range(672):
        T = start + timedelta(minutes=15 * (i + 1))
        o, h, l, c = "100", "101", "99", "100.5"
        if i == 0:
            o, l = "95", "90"                 # O первого
        if i == 100:
            h = "150"                         # max H
        if i == 200:
            l = "80"                          # min L
        if i == 671:
            h, c = "125", "120"               # C последнего
        s = rz.Slot15(open_ts=start + timedelta(minutes=15 * i),
                      o=D(o), h=D(h), l=D(l), c=D(c), v=D("10"))
        _, _, closed = st.on_slot(T, s)
        all_closed.extend(closed)
    w1 = [b for b in all_closed if b.tf is rz.TF.W1]
    assert len(w1) == 1
    b = w1[0]
    assert b.start == start and b.end == start + timedelta(days=7)
    assert b.present == 672 and b.quality == "FULL"
    assert b.reset_in_bucket is False
    assert b.o == D("95") and b.h == D("150") and b.l == D("80")
    assert b.c == D("120") and b.v == D("6720")   # 672 · 10, без масштаба
    assert b.first_seen_open_utc == start
    assert b.last_seen_open_utc == start + timedelta(minutes=15 * 671)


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
    # A02 (2.1 п.1): метка вне сетки 15m отклоняется, а не округляется
    # (прежний тест закреплял молчаливое округление 00:17 -> 00:15).
    with pytest.raises(ValueError) as ei:
        slot(rz.utc(2026, 1, 5, 0, 17))
    assert ei.value.args[0] == "RZ_SLOT_TIME"
    with pytest.raises(ValueError) as ei:
        rz.Slot15(open_ts=rz.utc(2026, 1, 5, 0, 15, 1), o=D("100"),
                  h=D("101"), l=D("99"), c=D("100.5"), v=D("10"))
    assert ei.value.args[0] == "RZ_SLOT_TIME"
    s = slot(rz.utc(2026, 1, 5, 0, 15))
    assert s.open_ts == rz.utc(2026, 1, 5, 0, 15)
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


def test_on_slot_rejects_jump_without_mutation():
    """A02: после старта шаг строго 15 минут либо точная идемпотентная
    доставка. Скачок 00:15 -> 00:45 (через 00:30) отвергается до
    изменения состояния; явный пропуск slot=None доставляет шаг."""
    st = rz.TimeGapsState(cfg=CFG)
    start = rz.utc(2026, 1, 5, 0, 0)
    T1 = start + timedelta(minutes=15)
    T3 = start + timedelta(minutes=45)
    r1 = st.on_slot(T1, slot(start))
    before = (st.run, st.obs_start, dict(st.present_slots),
              dict(st.missing_slots))
    # Прыжок со слотом.
    with pytest.raises(ValueError) as ei:
        st.on_slot(T3, slot(start + timedelta(minutes=30)))
    assert ei.value.args[0] == "RZ_SLOT_JUMP"
    assert (st.run, st.obs_start, dict(st.present_slots),
            dict(st.missing_slots)) == before
    assert st._last_T == T1
    # Прыжок без явного пропуска (slot=None) тоже отвергается до мутации.
    with pytest.raises(ValueError) as ei:
        st.on_slot(T3, None)
    assert ei.value.args[0] == "RZ_SLOT_JUMP"
    assert (st.run, st.obs_start, dict(st.present_slots),
            dict(st.missing_slots)) == before
    assert st._last_T == T1
    # Явный пропуск 00:30 доставляет шаг 00:15 -> 00:30.
    run2, _, _ = st.on_slot(start + timedelta(minutes=30), None)
    assert run2 == 1
    assert st._last_T == start + timedelta(minutes=30)
    # Следующий слот 00:30 закрывается ровно в 00:45.
    run3, _, _ = st.on_slot(T3, slot(start + timedelta(minutes=30)))
    assert run3 == 0 and st.run == 0
    # Изменённый дубль того же T — конфликт, состояние прежнее.
    with pytest.raises(ValueError) as ei:
        st.on_slot(T3, slot(start + timedelta(minutes=30), c="101"))
    assert ei.value.args[0] == "RZ_SLOT_CONFLICT"
    # Повтор None на T слота — тоже конфликт изменённого дубля.
    st2 = rz.TimeGapsState(cfg=CFG)
    st2.on_slot(T1, slot(start))
    with pytest.raises(ValueError) as ei:
        st2.on_slot(T1, None)
    assert ei.value.args[0] == "RZ_SLOT_CONFLICT"
    assert st2.run == 0
    # Точный повтор (слот и пропуск) идемпотентен и не двигает состояние.
    assert st2.on_slot(T1, slot(start)) == (0, (), ())
    st3 = rz.TimeGapsState(cfg=CFG)
    st3.on_slot(T1, None)
    run_before = st3.run
    assert st3.on_slot(T1, None) == (run_before, (), ())
    assert st3.run == run_before


def test_on_slot_first_delivery_no_step_constraint_and_skip_chain():
    """A02: ограничение шага действует только после старта; явная цепочка
    пропусков slot=None принимается с шагом 15 минут подряд."""
    st = rz.TimeGapsState(cfg=CFG)
    start = rz.utc(2026, 1, 6, 0, 0)
    # Старт произвольной корректной границей 04:00 (без ограничения 00:00).
    st.on_slot(start + timedelta(hours=4), None)
    assert st.run == 1
    assert st.obs_start == start + timedelta(hours=3, minutes=45)
    run, _, _ = st.on_slot(start + timedelta(hours=4, minutes=15), None)
    assert run == 2
    with pytest.raises(ValueError) as ei:
        st.on_slot(start + timedelta(hours=4, minutes=45), None)
    assert ei.value.args[0] == "RZ_SLOT_JUMP"
    assert st.run == 2
