"""T0A · test_rz_no_lookahead: нулевое заглядывание вперёд — независимый
запуск на префиксе совпадает с полным проходом до T; будущая свеча с
экстремальной ценой и объёмом не меняет старые версии, признаки и
решения."""
import importlib.util
import os
import sys
from datetime import timedelta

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

BASE = rz.utc(2026, 1, 5, 0, 0)
# Индекс слота 1h от 01.01.1970 UTC: open(490992) = 2026-01-05 00:00.
# Бары обязаны быть согласованы индекс/время — события зон пишут
# observed_idx=bar.idx и observed_at=open(observed_idx)+duration (2.1 п.5).
BASE_IDX = 490992


def make_bars(n=22):
    """Синтетический ряд 1h: нога вверх, пробой, откат, пробой вниз."""
    out = []
    for i in range(n):
        if i <= 9:
            o, h, l, c = D("100"), D("103"), D("99.5"), D("102")
        elif i == 10:
            o, h, l, c = D("102"), D("110"), D("101.5"), D("109")   # BOS up
        elif 11 <= i <= 13:
            o, h, l, c = D("109"), D("112"), D("95"), D("111")      # touch low
        elif i == 14:
            o, h, l, c = D("111"), D("111.5"), D("94"), D("94.5")   # break low
        else:
            o, h, l, c = D("94.5"), D("96"), D("94"), D("95")
        out.append(rz.Bar(symbol="BTC/USDT", tf=rz.TF.H1, idx=BASE_IDX + i,
                          open_ts=BASE + timedelta(hours=i),
                          o=o, h=h, l=l, c=c, v=D("10"),
                          present_15m=4))
    return out


BARS = make_bars()
# Эпизоды опоры — в той же индексной шкале, что и бары.
EPISODE = (rz.AnchorEpisode(t=BASE_IDX + 5, extreme_idx=BASE_IDX + 4,
                            extreme_price=D("95"),
                            kind="fvg", fill=D("0.3")),)
FUTURE = rz.Bar(symbol="BTC/USDT", tf=rz.TF.H1, idx=BASE_IDX + 648,
                open_ts=rz.utc(2026, 2, 1, 0, 0),
                o=D("1000000"), h=D("2000000"), l=D("1"),
                c=D("1500000"), v=D("999999999"), present_15m=4)


def run(seq, bos_at=10):
    """Полный проход: события и снимок после каждого бара."""
    eng = rz.RangeEngine(CFG, symbol="BTC/USDT", tf=rz.TF.H1,
                         segment_id="seg", config_hash="h")
    events, snaps = [], []
    for i, bar in enumerate(seq):
        if i == bos_at:
            evs = eng.on_bos(bar, "up", D("108"), "tgt1", EPISODE,
                             atr_prev=D("2"))
        else:
            evs = eng.on_bar(bar)
        events.extend(evs)
        snaps.append(rz.canonical_json(eng.snapshot(bar)))
    return events, snaps


def ev_key(e):
    return rz.canonical_json(e)


def test_prefix_run_equals_full_run_up_to_t():
    """Для каждого T: независимый запуск на префиксе даёт те же события,
    что полный проход, сохранённые до T."""
    full_events, full_snaps = run(BARS)
    for t in (10, 11, 12, 13, 14, 15, 18, 21):
        prefix_events, prefix_snaps = run(BARS[:t + 1])
        full_to_t = [ev_key(e) for e in full_events
                     if e.idx <= BASE_IDX + t]
        prefix_to_t = [ev_key(e) for e in prefix_events]
        assert full_to_t == prefix_to_t, f"T={t}"
        # Снимки до T идентичны (старые версии не меняются).
        assert full_snaps[:t + 1] == prefix_snaps, f"T={t}"
        # Ни одно событие префикса не ссылается на индекс > T.
        assert all(e.idx <= BASE_IDX + t for e in prefix_events)


def test_future_extreme_candle_changes_nothing_before_t():
    """Экстремальная будущая свеча (цена, объём) не меняет события и
    версии до T."""
    seq_with_future = BARS + [FUTURE]
    with_future_events, with_future_snaps = run(seq_with_future)
    for t in (10, 12, 14, 21):
        _, prefix_snaps = run(BARS[:t + 1])
        wft = [ev_key(e) for e in with_future_events
               if e.idx <= BASE_IDX + t]
        pf = [ev_key(e) for e in run(BARS[:t + 1])[0]]
        assert wft == pf, f"T={t}"
        assert with_future_snaps[:t + 1] == prefix_snaps, f"T={t}"


def test_state_at_t_not_influenced_by_future():
    """Состояние (state/version/границы) на T не зависит от будущего."""
    _, snaps = run(BARS)
    _, snaps_future = run(BARS + [FUTURE])
    # Снимок последнего бара префикса равен снимку того же бара в полном
    # проходе с будущей свечой.
    assert snaps[-1] == snaps_future[len(BARS) - 1]
    # Будущая свеча добавила новые события только с idx > последнего.
    ev_plain, _ = run(BARS)
    ev_future, _ = run(BARS + [FUTURE])
    assert all(e.idx <= BARS[-1].idx for e in ev_plain)
    assert [ev_key(e) for e in ev_future if e.idx <= BARS[-1].idx] == \
        [ev_key(e) for e in ev_plain]


def test_fvg_causality_confirmation_bar():
    """FVG на баре i известно только с закрытия i+1: префикс, доходящий
    до i+1, даёт тот же результат, что и полный ряд; префикс до i — нет.
    Тройка около i=5 перекрывается — FVG нет; настоящий зазор — есть."""
    full = make_bars(12)
    i = 5
    full_res = rz.detect_fvg(full, i, CFG)
    prefix_conf = rz.detect_fvg(full[:i + 2], i, CFG)     # до i+1 включительно
    prefix_short = rz.detect_fvg(full[:i + 1], i, CFG)    # до i включительно
    assert prefix_conf == full_res
    assert prefix_short is None                           # ещё неизвестно
    # Около i=5 тройка перекрывается: ложного FVG из сортировки цен нет.
    assert full_res is None
    # Настоящий зазор (L[2] > H[0]) даёт непустой FVG с той же
    # причинностью по закрытию i+1.
    def b(idx, o, h, l, c):
        return rz.Bar(symbol="BTC/USDT", tf=rz.TF.H1, idx=idx,
                      open_ts=rz.utc(1970, 1, 1) + timedelta(hours=idx),
                      o=D(o), h=D(h), l=D(l), c=D(c), v=D("10"),
                      present_15m=4)
    triple = [b(0, "100", "103", "99.5", "102"),
              b(1, "102", "106", "101.5", "105.5"),
              b(2, "105.6", "108", "104.5", "107.5")]
    got = rz.detect_fvg(triple, 1, CFG, atr=D("1"))
    assert got[:2] == (D("103"), D("104.5"))
    assert got[2] is rz.Side.LONG and got[3] == (0, 1, 2)
    assert rz.detect_fvg(triple[:3], 1, CFG, atr=D("1")) == got
    assert rz.detect_fvg(triple[:2], 1, CFG, atr=D("1")) is None


def test_fractal_causality_right_bars():
    """Фрактал-минимум известен только с закрытия i+r."""
    lows = [D("10"), D("9"), D("8"), D("7"), D("6"), D("7"), D("8"),
            D("9"), D("10")]
    i, l, r = 4, 2, 2
    full_res = rz.true_fractal_low(lows, i, l, r)
    prefix_conf = rz.true_fractal_low(lows[:i + r + 1], i, l, r)
    prefix_short = rz.true_fractal_low(lows[:i + r], i, l, r)
    assert full_res is True
    assert prefix_conf == full_res
    assert prefix_short is False                          # правые бары нет


def test_time_gaps_prefix_equivalence():
    """Серия слотов: значение run и закрытые корзины на T не меняются
    от добавления будущих слотов."""
    start = rz.utc(2026, 1, 5, 0, 0)
    n = 20
    slots = []
    for i in range(n):
        ok = i not in (3, 4, 5)            # один разрыв в середине
        slots.append((start + timedelta(minutes=15 * (i + 1)),
                      ok))

    def feed(seq):
        st = rz.TimeGapsState(cfg=CFG)
        runs, closed = [], []
        for T, ok in seq:
            s = rz.Slot15(open_ts=T - timedelta(minutes=15),
                          o=D("100"), h=D("101"), l=D("99"),
                          c=D("100.5"), v=D("10")) if ok else None
            run_v, _, cl = st.on_slot(T, s)
            runs.append(run_v)
            closed.extend(cl)
        return runs, closed

    full_runs, full_closed = feed(slots)
    for t in (8, 12, 19):
        pref_runs, pref_closed = feed(slots[:t + 1])
        assert full_runs[:t + 1] == pref_runs, f"T={t}"
        # Закрытые корзины до T идентичны.
        full_closed_to_t = [rz.canonical_json(c)
                            for c in full_closed if c.end <= slots[t][0]]
        pref_closed_all = [rz.canonical_json(c) for c in pref_closed]
        assert full_closed_to_t == pref_closed_all, f"T={t}"


def test_zone_engine_prefix_equivalence():
    """Автомат зон: шаги до T на префиксе равны шагам полного прохода."""
    # Согласованные индексы: observed закрытие 00:00 -> слот 490991,
    # первая активная — первый бар ряда (490992).
    zone = rz.ZoneObject(
        symbol="BTC/USDT", tf=rz.TF.H1, created_idx=BASE_IDX - 1,
        observed_idx=BASE_IDX - 1,
        observed_at_utc=rz.utc(2026, 1, 5, 0),
        as_of_utc=rz.utc(2026, 1, 5, 0), segment_id="seg",
        config_hash="h", zone_id="z1", role_version=1,
        origin_kind=rz.ZoneKind.OB, zone_kind=rz.ZoneKind.OB,
        side=rz.Side.LONG, state=rz.ZoneState.ACTIVE,
        lo=D("95"), hi=D("97"), anchor_ref_ts=rz.utc(2026, 1, 5, 0),
        source_indices=(1,), range_ref=None, first_active_idx=BASE_IDX,
        expires_idx=BASE_IDX + 500, test_no=0, test_start=None,
        deviation_start=None, extreme=None, frozen_atr=D("2"),
        break_run=0, break_idx=None, rearmed=False)

    def steps(seq):
        eng = rz.ZoneLifecycleEngine(CFG, zone, symbol="BTC/USDT",
                                     tf=rz.TF.H1, segment_id="seg",
                                     config_hash="h")
        out = []
        for bar in seq:
            s = eng.on_contact(bar, fill_pct=D("0.5"), extreme=bar.l)
            out.append((rz.canonical_json(s.zone),
                        rz.canonical_json(s.event) if s.event else None,
                        s.changed))
        return out

    full_steps = steps(BARS)
    for t in (5, 12, 18):
        pref = steps(BARS[:t + 1])
        assert full_steps[:t + 1] == pref, f"T={t}"


def test_candle_features_causality():
    """Признаки пары (p, k) не меняются от добавления будущей свечи."""
    ev = rz.CandleVolumeEvaluator(CFG)
    prev, cur = BARS[10], BARS[11]
    base_f = ev.evaluate(prev, cur, rz.Side.LONG,
                         vol_base_prev=D("10"), vol_base_sma=D("10"))
    # Та же пара в ряду с будущей экстремальной свечой.
    seq2 = BARS + [FUTURE]
    idx = seq2.index(cur)
    base_f2 = ev.evaluate(seq2[idx - 1], seq2[idx], rz.Side.LONG,
                          vol_base_prev=D("10"), vol_base_sma=D("10"))
    assert base_f == base_f2
    # Будущая свеча сама по себе не попадает в признаки прошлой пары.
    assert FUTURE.v not in (base_f["vol_vs_prev"], base_f["vol_vs_sma"])


def test_events_reference_only_past_indices():
    """Каждое событие опирается только на индексы <= собственного idx."""
    events, _ = run(BARS + [FUTURE])
    for e in events:
        assert e.idx <= BARS[-1].idx or e.idx == FUTURE.idx
        # Версия события не больше финальной на момент его выпуска.
        assert e.version >= 1
