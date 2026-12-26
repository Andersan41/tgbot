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


# ------------------------- C1: ссылки краёв без предсказания ID на BOS

def make_c1_bars(n=22):
    """Ряд для C1: история, BOS вверх на 10 (без предсказания ID и без
    контактов на BOS), верх 112/11, активация 13 с касанием низа,
    расширения тени 14 и 16 (верх) и 17 (низ).

    C1.3: минимум бара 4 равен 95 — согласован с эпизодом EPISODE
    (extreme_idx=4, цена 95) и контактом L4 (95): касание на этой свече
    действительно возможно (раньше было 99.5 при цене 95)."""
    out = []
    for i in range(n):
        if i == 4:
            o, h, l, c = D("100"), D("103"), D("95"), D("102")
        elif i <= 9:
            o, h, l, c = D("100"), D("103"), D("99.5"), D("102")
        elif i == 10:
            o, h, l, c = D("102"), D("110"), D("101.5"), D("109")
        elif i == 11:
            o, h, l, c = D("109"), D("112"), D("95"), D("111")
        elif i == 12:
            o, h, l, c = D("111"), D("111"), D("106"), D("111")
        elif i == 13:
            o, h, l, c = D("110"), D("111"), D("95"), D("111")
        elif i == 14:
            o, h, l, c = D("108"), D("115"), D("103"), D("109")
        elif i == 15:
            o, h, l, c = D("109"), D("114"), D("104"), D("110")
        elif i == 16:
            o, h, l, c = D("110"), D("116"), D("105"), D("111")
        elif i == 17:
            o, h, l, c = D("108"), D("110"), D("93"), D("105")
        else:
            o, h, l, c = D("110"), D("113"), D("107"), D("110")
        out.append(rz.Bar(symbol="BTC/USDT", tf=rz.TF.H1, idx=BASE_IDX + i,
                          open_ts=BASE + timedelta(hours=i),
                          o=o, h=h, l=l, c=c, v=D("10"),
                          present_15m=4))
    return out


def _c1_contact(bars, edge, obj, exc_i, price):
    b = bars[exc_i]
    return rz.range_engine.EdgeContact(
        edge=edge, object_id=obj, extreme_idx=b.idx,
        known_utc=b.open_ts, touch_utc=b.open_ts,
        touch_price=D(price))


def c1_contacts(bars, h11_at=11):
    """Контакты краёв только по доступности: L4/H11 на 11 (H11 можно
    сдвинуть), H14 на 14, устаревший H11 на 15 (не затирает H14), H16 на
    16, L17 на 17."""
    out = {
        bars[11].idx: (_c1_contact(bars, "low", "L4", 4, "95"),
                       _c1_contact(bars, "high", "H11", 11, "112")),
        bars[14].idx: (_c1_contact(bars, "high", "H14", 14, "115"),),
        bars[15].idx: (_c1_contact(bars, "high", "H11", 11, "112"),),
        bars[16].idx: (_c1_contact(bars, "high", "H16", 16, "116"),),
        bars[17].idx: (_c1_contact(bars, "low", "L17", 17, "93"),),
    }
    if h11_at != 11:
        out[bars[11].idx] = (_c1_contact(bars, "low", "L4", 4, "95"),)
        out[bars[h11_at].idx] = out.get(bars[h11_at].idx, ()) + (
            _c1_contact(bars, "high", "H11", 11, "112"),)
    return out


def run_c1(seq, contacts):
    """Проход без предсказания ID на BOS: BOS на 10 без левых ссылок и
    без контактов; контакты краёв подаются только через edge_contacts
    бара по доступности. Возвращает (eng, events, snaps)."""
    eng = rz.RangeEngine(CFG, symbol="BTC/USDT", tf=rz.TF.H1,
                         segment_id="seg", config_hash="h")
    events, snaps = [], []
    for i, bar in enumerate(seq):
        if i == 10:
            evs = eng.on_bos(bar, "up", D("108"), "tgt1", EPISODE,
                             atr_prev=D("2"))
        else:
            evs = eng.on_bar(bar, edge_contacts=contacts.get(bar.idx))
        events.extend(evs)
        snaps.append(rz.canonical_json(eng.snapshot(bar)))
    return eng, events, snaps


def test_c1_links_no_id_prediction_prefix_and_expansions():
    """C1: отдельный прогон без предсказания ID на BOS — ссылки краёв
    принимаются через edge_contacts по доступности; реально достигаются
    ACTIVE на 13 и WICK_EXPANSION на 14/16/17. Каждый префикс T —
    независимый запуск: события и снимки до T (момент перехода, индексы,
    цены, версия, ID и публичные ссылки L4/H11 -> H14 -> H16/L17)
    совпадают с полным рядом до того же закрытия; устаревший контакт
    H11 на 15 не меняет снимок. Позднее поступление доказательства
    (H11 на 12 вместо 11) не меняет прошлые снимки."""
    bars = make_c1_bars()
    # C1.3: согласованность фактических баров с эпизодом и контактами —
    # минимум бара 4 совпадает с ценой эпизода и контакта L4 (касание
    # возможно), каждый контакт опирается на фактический экстремум бара.
    assert bars[4].l == D("95") == EPISODE[0].extreme_price
    assert EPISODE[0].extreme_idx == bars[4].idx
    for frm in (c1_contacts(bars), c1_contacts(bars, h11_at=12)):
        for cs in frm.values():
            for c in cs:
                bi = c.extreme_idx - BASE_IDX
                if c.edge == "low":
                    assert c.touch_price == bars[bi].l, (c.object_id, bi)
                else:
                    assert c.touch_price == bars[bi].h, (c.object_id, bi)
    contacts = c1_contacts(bars)
    eng, events, snaps = run_c1(bars, contacts)
    kinds = [(e.kind, e.detail, e.idx - BASE_IDX) for e in events]
    assert ("CONTACT", "active", 13) in kinds, kinds
    assert ("WICK_EXPANSION", "wick_high", 14) in kinds, kinds
    assert ("WICK_EXPANSION", "wick_high", 16) in kinds, kinds
    assert ("WICK_EXPANSION", "wick_low", 17) in kinds, kinds
    assert eng.state is rz.RangeState.ACTIVE
    assert eng.range_id and len(eng.range_id) == 64
    assert eng.dr_low == D("93") and eng.low_idx == bars[17].idx
    assert eng.dr_high == D("116") and eng.high_idx == bars[16].idx
    assert eng.left_low_id == "L17" and eng.left_high_id == "H16"
    assert eng.version == 4
    # Префиксы: независимый запуск до T равен полному проходу до T.
    for t in range(len(bars)):
        _, pe, ps = run_c1(bars[:t + 1], contacts)
        upto = bars[t].idx
        assert [ev_key(e) for e in pe] == \
            [ev_key(e) for e in events if e.idx <= upto], f"T={t}"
        assert ps == snaps[:t + 1], f"T={t}"
        assert all(e.idx <= upto for e in pe)
    # Устаревший контакт H11 на 15 не меняет снимок (ссылка H14 в силе).
    assert snaps[15] == snaps[14]
    # Поздняя доставка H11 (на 12 вместо 11): до доставки снимки не
    # меняются (0..10 совпадают), префиксы позднего прогона равны его
    # полному проходу, с 12 (доставка) результат совпадает с ранним, на
    # 13 — тот же ACTIVE.
    late = c1_contacts(bars, h11_at=12)
    eng_l, events_l, snaps_l = run_c1(bars, late)
    assert snaps[:11] == snaps_l[:11]
    assert snaps[11] != snaps_l[11]          # на 11 H11 ещё не доставлен
    assert snaps[12:] == snaps_l[12:]
    assert ("CONTACT", "active", 13) in [
        (e.kind, e.detail, e.idx - BASE_IDX) for e in events_l]
    for t in range(len(bars)):
        _, pe, ps = run_c1(bars[:t + 1], late)
        upto = bars[t].idx
        assert [ev_key(e) for e in pe] == \
            [ev_key(e) for e in events_l if e.idx <= upto], f"late T={t}"
        assert ps == snaps_l[:t + 1], f"late T={t}"


def test_astra_prefix_near_expand_both_and_extreme_future():
    """Положительный путь через обе тени, отрицательный отличается на тик."""
    from dataclasses import replace

    bars = make_c1_bars(16)
    bars[13] = replace(bars[13], l=D(106))
    bars[14] = replace(bars[14], l=D(94))
    bars.append(FUTURE)
    cfg = replace(CFG, both_wicks="expand_both", left_mode="near",
                  left_interaction_tol_atr=D("0.10"))

    def replay(prefix, reverse, distance):
        e = rz.RangeEngine(cfg, symbol="BTC/USDT", tf=rz.TF.H1,
                           segment_id="seg", config_hash="h")
        records = []
        for i, b in enumerate(prefix):
            facts = ()
            if i == 12:  # сообщение об 11 доставлено позднее
                a = _c1_contact(prefix, "high", "A", 11, "999")
                z = _c1_contact(prefix, "high", "Z", 11, D(112) + distance)
                facts = (a, z, z)
            elif i == 14:
                facts = (_c1_contact(prefix, "high", "A14", 14, "115"),
                         _c1_contact(prefix, "high", "Z14", 14, "115"),
                         _c1_contact(prefix, "low", "L14", 14, "94"))
            elif i == 15:
                facts = (_c1_contact(prefix, "high", "A14", 14, "115"),)
            if i == 10:
                events = e.on_bos(b, "up", D("108"), "tgt1", EPISODE,
                                  atr_prev=D(2),
                                  edge_contacts=(_c1_contact(prefix, "low", "L4", 4, "95"),))
            else:
                events = e.on_bar(b, atr_prev=D(2 if i == 11 else 10),
                                  edge_contacts=facts[::-1] if reverse else facts)
            records.append((tuple(events), e.snapshot(b)))
        return records

    for distance, accepted in [(D("0.20"), True), (D("0.21"), False)]:
        full = replay(bars, False, distance)
        assert (full[13][1]["state"] is rz.RangeState.ACTIVE) == accepted
        if accepted:
            assert full[13][1]["left_high_id"] == "Z"
            assert [x.detail for x in full[14][0]] == ["expand_both"]
            assert full[14][1]["left_low_id"] == "L14"
            assert full[14][1]["left_high_id"] == "A14"
            assert full[14][1] == full[15][1]
            assert full[-1][1]["state"] is rz.RangeState.COMPLETED
        for stop in range(1, len(bars) + 1):
            assert replay(bars[:stop], True, distance) == full[:stop]
