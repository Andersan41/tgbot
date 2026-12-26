"""v0.6.1 R1 · test_rz_r1: независимые регрессии повторной сдачи.

Блок I (A1, A4):
- A1: граница известности цели сверяет ОТКРЫТИЕ бара начала эпизода
  (`entry_idx`, иначе `extreme_idx`) с `known` конкретной цели:
  равенство на открытии допустимо, закрытие того же бара уже поздно.
  Проверяются _Frame._proofs, RangeEngine._anchor_start_ok, фильтр
  WAIT_PARENT; полная история эпизодов хранится отдельно — исключение
  по границе не доказывает отсутствие ребаланса и не открывает
  fallback.
- A4: в anchor_event=sweep_after_test proof связывается с каждым
  допустимым свипом ДО селектора: last/extreme/strongest_first
  выбирают своего кандидата, журнал BOS несёт proof фактического
  победителя; одиночный proof (обратно совместимый вызов on_bos)
  сохраняет проверку ID — чужой свип не доходит до выбора.
"""
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D
import json
from types import SimpleNamespace

import pytest

from test_rz_astra_v06 import TF, _STRENGTH_ROWS, tape
from test_rz_ranges import (CFG, EPISODES, TICK, _bos, _ec, _fvg_ep, _hist,
                            _slot, _sp, _sweep_ep, bar, engine, to_active, rz)

# Сценарий A4 (две строгие опоры): тест-FVG 22, свипы 23 и 25, BOS на
# 26; вверх от базового ряда — тот же ряд, что в checks_r1, но
# независимая копия для собственных позитивных/негативных контролей.
_A4_ROWS = {i: (104, 106, 103, 104) for i in range(16)}
_A4_ROWS.update(enumerate([
    (104, 110, 103, 106), (106, 107, 104, 105), (105, 106, 101, 102),
    (102, 103, 101.5, 102), (102, 107, 102, 106), (106, 108, 105, 107),
    (107, 108, 104, 106), (106, 107, 95, 105), (105, 109, 105, 106),
    (106, 109, 100, 106), (106, 112, 105, 111), (111, 111, 105, 107),
    (107, 108, 105, 106)], 16))


# --------------------------------------------------------------- A1 · _proofs


def _proofs_with_known(known):
    """_Frame._proofs при заданной известности цели: (бар начала,
    полная история, proof-ы). Свип 25 изолируется — иначе граница по
    свипу 21 не наблюдаема (более поздний свип даёт proof всегда)."""
    flow, _, _, _ = tape(CFG, _STRENGTH_ROWS, False, 31)
    frame = flow.frame(TF)
    b = next(x for x in frame.bars if x.idx == frame.r.bos_idx)
    side, sweep21 = next((s, e) for s, e in frame.episodes
                         if e.kind == "sweep" and e.t == 21)
    begun = (sweep21.entry_idx if sweep21.entry_idx is not None
             else sweep21.extreme_idx)
    saved = frame.episodes
    frame.episodes = [x for x in saved
                      if not (x[1].kind == "sweep" and x[1].t == 25)]
    try:
        eps, proofs, _ = frame._proofs(
            b, SimpleNamespace(key="tgt", known=known), side)
        return begun, [(e.t, e.kind) for e in eps], proofs
    finally:
        frame.episodes = saved


def test_a1_frame_proof_open_boundary():
    """A1 (_Frame._proofs): равенство ОТКРЫТИЯ бара начала и known
    допустимо; закрытие того же бара (следующая сетка) и позже —
    отказ. Полная история eps не зависит от known — исключение по
    границе не доказывает отсутствие ребаланса и не отбрасывает
    факты, нужные для проверки истории."""
    begun, hist_early, p_early = _proofs_with_known(_slot(0, TF))
    start = _slot(begun, TF)                 # открытие бара начала
    close = _slot(begun + 1, TF)             # закрытие бара начала
    _, hist_before, p_before = _proofs_with_known(
        start - timedelta(minutes=1))
    _, hist_eq, p_eq = _proofs_with_known(start)
    _, hist_close, p_close = _proofs_with_known(close)
    _, hist_late, p_late = _proofs_with_known(close + timedelta(minutes=1))
    # Полная история не зависит от known.
    assert hist_early == hist_before == hist_eq == hist_close == hist_late
    # Раньше открытия и равенство на открытии — допустимо.
    assert len(p_early) == 1 and len(p_before) == 1 and len(p_eq) == 1
    # Закрытие бара начала ровно на known — уже поздно; позже — тем
    # более. Доказательство привязано к изолированному свипу 21.
    assert p_close == () and p_late == ()
    assert p_eq[0].t == 21


# --------------------------------------------------------------- A1 · WAIT_PARENT


def _wait_parent_engine(cfg):
    """Движок в WAIT_PARENT: активный диапазон, живой родитель,
    слом на баре 22 и закрытый контакт родителя."""
    eng = engine(cfg)
    to_active(eng)
    eng.note_parent(("d1", "parent-1"), lost=False)
    eng.on_bar(bar(20, "95", "95.5", "93", "94"))
    eng.on_bar(bar(21, "94", "94.5", "93.5", "93.8"))
    eng.on_bar(bar(22, "94", "94.5", "92", "92.5"))
    assert eng.state is rz.RangeState.WAIT_PARENT
    break_bar = bar(22, "94", "94.5", "92", "92.5")
    wait_utc = break_bar.open_ts + rz.TF_DURATION[rz.TF.H1]
    contact_utc = wait_utc + timedelta(hours=1)
    assert eng.note_parent_contact(at_idx=23, at_utc=contact_utc,
                                   price=D("94"), parent_low=D("90"),
                                   parent_high=D("100")) is True
    return eng


def test_a1_wait_parent_open_boundary():
    """A1 в WAIT_PARENT: свежий свип, чей бар начала ОТКРЫЛСЯ раньше
    доступности цели, не восстанавливает гипотезу (без мутаций —
    состояние, версия, ID, причина, снимок и потребление цели
    сохраняются); равенство на открытии бара 24 допустимо, закрытие
    того же бара (= открытие 25) — поздно."""
    cfg = rz.RangeZoneConfig(tick_size=TICK, dr_break_mode="reclaim_window")
    ep = (rz.AnchorEpisode(t=25, extreme_idx=24, extreme_price=D("93"),
                           kind="sweep", fill=D("0.3")),)
    bos_bar = bar(26, "91", "92.5", "90", "91")
    eng = _wait_parent_engine(cfg)
    rid = eng.range_id
    before = (eng.state, eng.version, eng.range_id, eng.cause_id,
              eng.parent_snapshot, set(eng._consumed_targets))
    # Отрицательный контроль: закрытие бара 24 (= открытие 25) поздно.
    evs = eng.on_bos(bos_bar, "down", D("92"), "tgt2", ep,
                     atr_prev=D("2"), anchor_cutoff=_slot(25))
    assert evs == [] and eng.state is rz.RangeState.WAIT_PARENT
    assert (eng.state, eng.version, eng.range_id, eng.cause_id,
            eng.parent_snapshot, set(eng._consumed_targets)) == before
    # Положительный контроль: равенство на открытии бара 24.
    evs2 = eng.on_bos(bos_bar, "down", D("92"), "tgt2", ep,
                      atr_prev=D("2"), anchor_cutoff=_slot(24))
    assert any(e.kind == "ANCHOR" for e in evs2)
    assert eng.state in (rz.RangeState.PENDING_STRETCH,
                         rz.RangeState.WAIT_PIVOT)
    assert eng.range_id != rid


# --------------------------------------------------------------- A4 · поток


@pytest.mark.parametrize("short", [False, True])
@pytest.mark.parametrize("selector,expected", [("last", 25),
                                               ("extreme", 23),
                                               ("strongest_first", 23)])
def test_a4_strict_sweeps_reach_selector(selector, expected, short):
    """A4 (поток): в sweep_after_test оба строгих свипа (23 и 25)
    связываются собственными proof-ами до селектора — last выбирает
    поздний возврат (25), extreme и strongest_first — свип 23
    (глубже/сильнее); журнал BOS несёт proof фактического победителя,
    а не первого по порядку."""
    cfg = replace(CFG, anchor_event="sweep_after_test",
                  test_selector=selector)
    _, r, bos, _ = tape(cfg, _A4_ROWS, short, len(_A4_ROWS))
    (details,) = bos
    assert details["target"]["idx"] == 16 and details["impulse_idx"] == 26
    scores = {e["t"]: D(e["strength"]) for e in details["episodes"]
              if e["kind"] == "sweep"}
    assert scores[23] > scores[25] > 0
    assert r.state is rz.RangeState.ACTIVE
    assert r.anchor_ref_ts == _slot(expected, TF)
    winner, = [e for e in details["episodes"]
               if e["kind"] == "sweep" and e["t"] == expected]
    assert details["sweep"]["sweep_id"] == winner["object_id"]


# --------------------------------------------------------------- A4 · ядро


def _strict_two_sweep_eps():
    """История с двумя строгими свипами на одном FVG-тесте: глубокий
    (91@7, возврат 8, сила 5) и мелкий (93@8, возврат 9, сила 2)."""
    fvg = _fvg_ep()                       # f1: k=5, r=6, t=6
    deep = _sweep_ep(t=8, extreme_idx=7, extreme_price=D("91"),
                     object_id="sDeep", strength=D("5"))
    shallow = _sweep_ep(t=9, extreme_idx=8, extreme_price=D("93"),
                        object_id="sShallow", strength=D("2"))
    return fvg, deep, shallow


def test_a4_single_proof_keeps_id_gate():
    """A4 (ядро): одиночный proof (обратно совместимый вызов on_bos)
    не admittance чужой свип — проверка ID не снята: с proof только
    свипа sShallow до селектора доходит лишь он, даже при extreme.
    Два proof-а — оба кандидата у штатного селектора: extreme берёт
    более глубокий экстремум, last — более поздний возврат,
    strongest_first — большую силу."""
    fvg, deep, shallow = _strict_two_sweep_eps()
    eps = (fvg, deep, shallow)
    p_deep = _sp(sweep_id="sDeep", t=8)
    p_shallow = _sp(sweep_id="sShallow", t=9)
    strict = replace(CFG, anchor_event="sweep_after_test")
    # Один proof: только свип с этим ID.
    eng = engine(replace(strict, test_selector="extreme"))
    _hist(eng, range(5, 10))
    _bos(eng, eps=eps, sweep_proof=p_shallow)
    assert eng.anchor_ref_ts == _slot(8)
    # Оба proof-а + extreme: глубокий экстремум 91 на баре 7.
    eng2 = engine(replace(strict, test_selector="extreme"))
    _hist(eng2, range(5, 10))
    _bos(eng2, eps=eps, sweep_proof=(p_deep, p_shallow))
    assert eng2.anchor_ref_ts == _slot(7)
    # last: более поздний возврат t=9 (экстремум мелкого свипа — 8).
    eng3 = engine(replace(strict, test_selector="last"))
    _hist(eng3, range(5, 10))
    _bos(eng3, eps=eps, sweep_proof=(p_deep, p_shallow))
    assert eng3.anchor_ref_ts == _slot(8)
    # strongest_first: сила 5 у глубокого свипа.
    eng4 = engine(replace(strict, test_selector="strongest_first"))
    _hist(eng4, range(5, 10))
    _bos(eng4, eps=eps, sweep_proof=(p_deep, p_shallow))
    assert eng4.anchor_ref_ts == _slot(7)


# --------------------------------------------------------------- A5 · удержание near


def _a5_near_cfg(tol="0.1"):
    return replace(CFG, anchor_confirm="on_bos", left_mode="near",
                   left_interaction_tol_atr=D(tol))


def _a5_high_setup(tol="0.1"):
    """ACTIVE-диапазон [95, 112]: верхний край (idx=12, цена 112)
    подтверждён near-контактом Y с первым подходом на баре 11."""
    e = engine(_a5_near_cfg(tol))
    e.on_bar(bar(4, 102, 110, 95, 109), atr_prev=D(2))
    _hist(e, range(5, 10))
    _bos(e, contacts=(_ec("low", "L4", 4, 95),))
    e.on_bar(bar(11, 109, 111.5, 100, 111), atr_prev=D(10))
    contact = replace(_ec("high", "Y", 12, "112.2"), known_utc=_slot(11),
                      first_contact_idx=11)
    e.on_bar(bar(12, 109, 112, 100, 111), atr_prev=D(10),
             edge_contacts=(contact,))
    return e


def _a5_low_setup():
    """Зеркало: ACTIVE-диапазон [108, 125], нижний край (idx=12, цена
    108) подтверждён near-контактом Y, первый подход на баре 11
    (цена 107.8 в 0.7 от минимума 108.5)."""
    e = engine(_a5_near_cfg())
    e.on_bar(bar(4, 118, 125, 110, 111), atr_prev=D(2))
    _hist(e, range(5, 10), o="118", h="118.5", l="110", c="111")
    ep = (rz.AnchorEpisode(t=5, extreme_idx=4, extreme_price=D("125"),
                           kind="fvg", fill=D("0.3")),)
    _bos(e, eps=ep, direction="down", level="112",
         contacts=(_ec("high", "L4", 4, 125),),
         b=bar(10, 118, 118.5, 110, 111))
    e.on_bar(bar(11, 111, 120, 108.5, 109), atr_prev=D(10))
    contact = replace(_ec("low", "Y", 12, "107.8"), known_utc=_slot(11),
                      first_contact_idx=11)
    e.on_bar(bar(12, 111, 120, 108, 109), atr_prev=D(10),
             edge_contacts=(contact,))
    return e


@pytest.mark.parametrize("side", ["high", "low"])
def test_a5_near_first_contact_survives_history_roll(side):
    """A5: доказанный первый подход near (first_contact_idx=11) удерживает
    собственную свечу после ухода за 1024-барное окно: ссылка края не
    пропадает на прокатке истории; окно остаётся ограниченным, свеча
    держится в _edge_bars, а не в _bars."""
    e = _a5_high_setup() if side == "high" else _a5_low_setup()
    link = "left_high_id" if side == "high" else "left_low_id"
    idx = "high_idx" if side == "high" else "low_idx"
    assert e.state is rz.RangeState.ACTIVE and getattr(e, link) == "Y"
    assert getattr(e, idx) == 12
    roll = ((lambda i: bar(i, 108, 111, 100, 110)) if side == "high"
            else (lambda i: bar(i, 112, 120, 109, 112)))
    for i in range(13, 1040):
        e.on_bar(roll(i), atr_prev=D(4))
        assert e.state is rz.RangeState.ACTIVE
        assert getattr(e, idx) == 12
        assert getattr(e, link) == "Y", i
    # Окно истории ограничено; свеча первого подхода удержана отдельно.
    assert 11 in e._edge_bars and 11 not in e._bars
    assert len(e._bars) <= 1025 and len(e._edge_bars) <= 8


def test_a5_near_exact_touch_and_edge_replacement():
    """A5: точное касание первым подходом доказывается и без допуска
    (tol=0) и переживает очистку истории; подход вне допуска (tol=0,
    зазор 0.7) отклоняется; замена экстремума края снимает прежнюю
    ссылку и отпускает удержанную свечу (перенос на новый край
    невозможен)."""
    # Точное касание первым подходом: высокий бар 11 ровно 111.5.
    e2 = engine(_a5_near_cfg("0"))
    e2.on_bar(bar(4, 102, 110, 95, 109), atr_prev=D(2))
    _hist(e2, range(5, 10))
    _bos(e2, contacts=(_ec("low", "L4", 4, 95),))
    e2.on_bar(bar(11, 109, 111.5, 100, 111), atr_prev=D(10))
    touch = replace(_ec("high", "Y", 12, "111.5"), known_utc=_slot(11),
                    first_contact_idx=11)
    e2.on_bar(bar(12, 109, 112, 100, 111), atr_prev=D(10),
              edge_contacts=(touch,))
    assert e2.state is rz.RangeState.ACTIVE and e2.left_high_id == "Y"
    for i in range(13, 1040):
        e2.on_bar(bar(i, 108, 111, 100, 110), atr_prev=D(4))
    assert e2.left_high_id == "Y" and e2.high_idx == 12
    # Замена экстремума края: новый верх 113 на баре 1040.
    e2.on_bar(bar(1040, 108, 113, 100, 112), atr_prev=D(4))
    assert e2.high_idx == 1040 and e2.left_high_id is None
    e2.on_bar(bar(1041, 108, 111, 100, 110), atr_prev=D(4))
    assert 11 not in e2._edge_bars          # удержание снято
    # Негатив: тот же подход 112.2 при допуске 0 — зазор 0.7 не доказан,
    # ссылка не публикуется и диапазон не активируется.
    e3 = _a5_high_setup(tol="0")
    assert e3.left_high_id is None
    assert e3.state is rz.RangeState.PENDING_STRETCH


# --------------------------------------------------------------- A6 · границы участка


def _a6_engine(tie="last", basis="wick"):
    return engine(replace(CFG, anchor_confirm="on_bos", extreme_tie=tie,
                          anchor_basis=basis))


def _a6_long(tie="last", basis="wick", claimed=("110", 10), extra=()):
    """История [4..10] полна: H[8]=110 и H[10]=110 — истинный seg_high
    (wick) равен 110 с индексом 8 (first) или 10 (last); тела 5..10
    дают 109; claimed=(цена, индекс) пары; extra — альтернативные
    кандидаты-эпизоды."""
    e = _a6_engine(tie, basis)
    e.on_bar(bar(4, 102, 108, 95, 107))
    _hist(e, range(5, 8), h="109")
    e.on_bar(bar(8, 102, 110, 101, 109))
    _hist(e, [9], h="109")
    price, idx = D(claimed[0]), claimed[1]
    anchor = D("102") if basis == "body" else D("95")
    ep = replace(EPISODES[0], extreme_price=anchor,
                 seg_high=price, seg_high_idx=idx)
    evs = _bos(e, eps=(ep,) + tuple(extra),
               contacts=(_ec("low", "L4", 4, anchor),
                         _ec("high", f"H{idx}", idx, price)))
    return e, evs


def _a6_short(tie="last", basis="wick", claimed=("110", 10)):
    """SHORT-зеркало (220-p): L[8]=110 и L[10]=110 — истинный seg_low
    110 с индексом 8 (first) или 10 (last); тела 5..10 дают 111."""
    e = _a6_engine(tie, basis)
    e.on_bar(bar(4, 118, 125, 112, 113))
    _hist(e, range(5, 8), o="118", h="118.5", l="111", c="111")
    e.on_bar(bar(8, 118, 119, 110, 111))
    _hist(e, [9], o="118", h="118.5", l="111", c="111")
    price, idx = D(claimed[0]), claimed[1]
    anchor = D("118") if basis == "body" else D("125")
    ep = replace(EPISODES[0], extreme_price=anchor,
                 seg_low=price, seg_low_idx=idx)
    evs = _bos(e, eps=(ep,), direction="down", level="112",
               b=bar(10, 118, 118.5, 110, 111),
               contacts=(_ec("high", "L4", 4, anchor),
                         _ec("low", f"L{idx}", idx, price)))
    return e, evs


@pytest.mark.parametrize("side", ["long", "short"])
@pytest.mark.parametrize("tie,idx", [("first", 8), ("last", 10)])
def test_a6_segment_claim_valid_index_price(side, tie, idx):
    """A6: истинная пара (цена 110, индекс 8 при first / 10 при last)
    принимается; зеркала LONG/SHORT дают границы, индекс и ссылку края."""
    run = _a6_long if side == "long" else _a6_short
    e, evs = run(tie=tie, claimed=("110", idx))
    assert e.state is rz.RangeState.ACTIVE
    assert any(x.kind == "ANCHOR" for x in evs)
    link = "left_high_id" if side == "long" else "left_low_id"
    idx_attr = "high_idx" if side == "long" else "low_idx"
    edge = "dr_high" if side == "long" else "dr_low"
    assert getattr(e, idx_attr) == idx
    assert getattr(e, edge) == D("110")
    assert getattr(e, link) == (f"H{idx}" if side == "long" else f"L{idx}")


@pytest.mark.parametrize("side", ["long", "short"])
@pytest.mark.parametrize("tie,claimed", [
    ("first", ("110", 10)),   # чужой индекс: первый максимум на 8
    ("last", ("110", 8)),     # чужой индекс: последний максимум на 10
    ("last", ("112", 10)),    # завышенная цена
    ("last", ("108", 10)),    # заниженная цена
    ("last", ("110", 2)),     # индекс вне участка [4..10]
    ("last", ("110", 12)),    # индекс вне участка [4..10]
])
def test_a6_segment_claim_conflict_rejects_anchor(side, tie, claimed):
    """A6: конфликт заявленной пары с полной историей [4..10] (индекс
    вне участка, чужой индекс экстремума, завышенная или заниженная
    цена) — опора отклонена (no_anchor), границ, ID и ссылок нет."""
    run = _a6_long if side == "long" else _a6_short
    e, evs = run(tie=tie, claimed=claimed)
    assert any("no_anchor" in (x.detail or "") for x in evs)
    assert e.state is not rz.RangeState.ACTIVE
    assert not e.range_id and e.anchor_ref_ts is None
    assert e.dr_high is None and e.dr_low is None
    assert e.left_high_id is None and e.left_low_id is None


@pytest.mark.parametrize("side", ["long", "short"])
def test_a6_segment_claim_body_basis_mirror(side):
    """A6 (body): в режиме тела истинный край — BH/BL свечей; пара по
    фитилям (110@8/110@10) для тела завышена (тела дают 109/111), а
    корректная body-пара (109@5 first..10 last для LONG, 111 для SHORT)
    принимается."""
    run = _a6_long if side == "long" else _a6_short
    wick_price = D("110")
    body_price = D("109" if side == "long" else "111")
    # Пара по фитилям в body-режиме конфликтует с историей тел.
    e, evs = run(tie="last", basis="body",
                 claimed=(str(wick_price), 10))
    assert any("no_anchor" in (x.detail or "") for x in evs)
    assert e.state is not rz.RangeState.ACTIVE
    # Корректная body-пара: максимум/минимум тел 5..10, последний — 10.
    e2, evs2 = run(tie="last", basis="body",
                   claimed=(str(body_price), 10))
    assert e2.state is rz.RangeState.ACTIVE
    edge = "dr_high" if side == "long" else "dr_low"
    assert getattr(e2, edge) == body_price
    # first: первое появление тела 109/111 — бар 5.
    e3, evs3 = run(tie="first", basis="body",
                   claimed=(str(body_price), 5))
    assert e3.state is rz.RangeState.ACTIVE
    e4, evs4 = run(tie="first", basis="body",
                   claimed=(str(body_price), 10))
    assert any("no_anchor" in (x.detail or "") for x in evs4)
    assert e4.state is not rz.RangeState.ACTIVE


def test_a6_lying_candidate_keeps_valid_alternative():
    """A6: лживый кандидат (поздний t=6, чужой индекс 8 при last)
    отсеивается до селектора — корректный альтернативный кандидат
    (t=5, индекс 10) выбирается и даёт границы/ссылку; ID создаётся
    только на верных данных."""
    lie = replace(EPISODES[0], t=6, object_id="lie",
                  seg_high=D("110"), seg_high_idx=8)     # last ждёт 10
    good = replace(EPISODES[0], t=5, object_id="good",
                   seg_high=D("110"), seg_high_idx=10)
    e = _a6_engine("last")
    e.on_bar(bar(4, 102, 108, 95, 107))
    _hist(e, range(5, 8), h="109")
    e.on_bar(bar(8, 102, 110, 101, 109))
    _hist(e, [9], h="109")
    evs = _bos(e, eps=(good, lie),
               contacts=(_ec("low", "L4", 4, 95),
                         _ec("high", "H10", 10, 110)))
    assert e.state is rz.RangeState.ACTIVE
    assert e.high_idx == 10 and e.left_high_id == "H10"
    assert e.anchor_ref_ts == _slot(4)          # опора — good (extreme 4)
    assert any(x.kind == "ANCHOR" for x in evs)
    # Негатив: только лживый кандидат (t=6) — опоры нет.
    e2 = _a6_engine("last")
    e2.on_bar(bar(4, 102, 108, 95, 107))
    _hist(e2, range(5, 8), h="109")
    e2.on_bar(bar(8, 102, 110, 101, 109))
    _hist(e2, [9], h="109")
    evs2 = _bos(e2, eps=(lie,),
                contacts=(_ec("low", "L4", 4, 95),
                          _ec("high", "H8", 8, 110)))
    assert any("no_anchor" in (x.detail or "") for x in evs2)
    assert e2.state is not rz.RangeState.ACTIVE and not e2.range_id


# --------------------------------------------------------------- A3 · теневой LIMIT


@pytest.mark.parametrize("mirror", [False, True])
def test_a3_limit_end_to_end_never_reserved(mirror):
    """A3 (R1, сквозной): настоящий H-009 LIMIT из синтетической ленты
    (test_rz_counter.run) отклоняется from_flow с RZ_SHADOW_LIMIT до
    риска и резерва: на стенде T3 нет заказов, сигналов, вызовов риска
    и имитации передачи/сверки. Положительный контроль — NEXT_OPEN из
    test_rz_trace проходит тот же путь до RZ_RESERVED с вызовом риска."""
    import test_rz_admission as lab
    import test_rz_counter as counter
    from test_rz_trace import CostParams, trace

    def grant_for(event):
        code = event.candidate.config_hash
        return replace(lab.GRANT,
                       symbols=frozenset({event.candidate.symbol}),
                       profile_sha256=code, passed_t0_t1_t2=(code,) * 3,
                       costs_id=event.plan.cost_snapshot_id,
                       valid_from=event.available_utc,
                       until=event.available_utc + timedelta(hours=1))

    def bench(grant, event, costs):
        b = lab.Bench(grant)
        b.now = event.available_utc
        b.health = replace(b.health, observed_at=b.now,
                           profile_sha256=grant.profile_sha256)
        b.risk = lab.RiskAdapter(b, costs, costs_id=grant.costs_id,
                                 calibration_id=grant.calibration_id)
        return b

    costs = CostParams()
    limit_event, = counter.run(mirror)[1]
    assert limit_event.plan.entry_kind == rz.Entry.LIMIT
    grant = grant_for(limit_event)
    estimate = lab.rz.Estimate(limit_event.candidate.candidate_id,
                               grant.calibration_id, D(".61"), D(".60"), D(74))
    b = bench(grant, limit_event, costs)
    with b.open() as sandbox:
        with pytest.raises(ValueError, match="RZ_SHADOW_LIMIT"):
            lab.rz.from_flow(limit_event, grant, estimate, costs)
        snap = sandbox.snapshot()
        assert snap["orders"] == [] and snap["signals"] == []
        assert not b.calls                      # риск не вызывался
        stamp = lab.rz.Stamp(limit_event.candidate.symbol,
                             limit_event.available_utc,
                             grant.profile_sha256, grant.release,
                             grant.generation)
        assert sandbox.rehearse_handoff(stamp, "limit").reason == "RZ_NO_RESERVE"
        assert sandbox.reconcile("limit", filled=D(1),
                                 protected=True).reason == "RZ_RECONCILE_DENIED"
        assert sandbox.snapshot()["signals"] == []
        assert not b.calls
    # Положительный NEXT_OPEN: from_flow -> reserve RZ_RESERVED, риск вызван.
    _, normal = trace(mirror)
    assert normal.plan.entry_kind == rz.Entry.NEXT_OPEN
    grant2 = grant_for(normal)
    estimate2 = lab.rz.Estimate(normal.candidate.candidate_id,
                                grant2.calibration_id, D(".61"), D(".60"), D(74))
    plan = lab.rz.from_flow(normal, grant2, estimate2, costs)
    b2 = bench(grant2, normal, costs)
    with b2.open() as sandbox2:
        result = sandbox2.reserve(plan.stamp, lab.CLEAR, (plan,))
        assert result.reason == "RZ_RESERVED"
        assert result.key == normal.candidate.candidate_id
        assert len(b2.calls) == 1
        assert sandbox2.snapshot()["orders"] and sandbox2.snapshot()["signals"] == []


# --------------------------------------------------------------- A2 · восстановление


def _a2_mid_event(short):
    """Событие trace с trend-планом, у которого открытие ровно на EQ
    даёт прямой путь EMERGENCY (midpoint обязателен)."""
    import test_rz_trace as tr
    _, event = tr.trace(short)
    raw = event.as_dict()
    sl = D("115.5" if short else "104.5")
    p = replace(event.plan, sl=sl, sl_raw=sl)
    frozen = json.loads(tr.rz.canonical_json(p))
    raw["decision"]["plan"] = raw["metadata"]["rz"]["plan"] = frozen
    event = replace(event, candidate=replace(event.candidate, plan=p),
                    payload=json.dumps(raw))
    bar = replace(tr.future_bar(event), o=D(raw["dr"]["eq"]))
    return tr, event, bar, D(raw["dr"]["eq"])


def _a2_resolve(tr, event, bar, eq, costs, short, tmp_path, tamper):
    """Записать событие в журнал, испортить запись плана, переоткрыть
    БД и вернуть результат resolve_pending (+ повторный вызов)."""
    from scripts.compare_rz_shadow import journal, shadow
    store = journal.AuditStore(tmp_path)
    try:
        worker = shadow.ShadowWorker(tr.profile(event))
        worker.observe(b"ICT", event)
        worker.drain(store)
        ref, payload, _ = store.pending()[0]
        record = json.loads(payload)
        tamper(store, record)
        store.db.execute("UPDATE rz_plans SET payload=? WHERE plan_ref=?",
                         (journal.dump(record), ref))
        store.db.commit()
    finally:
        store.close()
    store = journal.AuditStore(tmp_path)
    try:
        (row,) = shadow.resolve_pending(store, {bar.symbol: (bar,)},
                                        as_of=bar.open_ts + timedelta(minutes=15),
                                        costs=costs)
    finally:
        store.close()
    # Идемпотентность: после фиксации исхода запись не исполняется вновь.
    store = journal.AuditStore(tmp_path)
    try:
        again = shadow.resolve_pending(store, {bar.symbol: (bar,)},
                                       as_of=bar.open_ts + timedelta(minutes=15),
                                       costs=costs)
    finally:
        store.close()
    assert again == []
    return row


@pytest.mark.parametrize("short", [False, True])
@pytest.mark.parametrize("case", ["unknown", "missing_meta", "missing_mid"])
def test_a2_incomplete_journal_recovery(short, case, tmp_path):
    """A2 (R1): неизвестный сценарий не ослабляет strict_net (EMERGENCY
    как у T1); пропажа scenario/branch/midpoint восстанавливается из
    проверяемого события (rz_events с совпадающим планом) — T2 совпадает
    с T1; trend-запись без midpoint при наличии ветки — REJECTED
    RZ_MISSING_MID без исполнения. Повторное открытие БД идемпотентно."""
    from scripts.measure_rz_baseline import Opportunity, _resolve
    from scripts.rz_replay import execution_gates
    assert execution_gates("SCENARIO_FUTURE") == dict(
        base_min_rr=D("1.5"), strict_net=True, check_bounds=True)
    tr, event, bar, eq = _a2_mid_event(short)
    costs = tr.CostParams(fee_rate=.0006)
    c = event.candidate
    op = Opportunity(c.candidate_id, bar.symbol, event.available_utc,
                     c.side.value, event.plan, D(".01"),
                     event.plan.reference_entry, scenario=c.scenario_id.value,
                     midpoint=eq)
    direct = _resolve(op, [bar], costs)
    assert direct["reason"] == "EMERGENCY"

    def tamper(store, record):
        if case == "unknown":
            record["scenario"] = "SCENARIO_FUTURE"
        elif case == "missing_meta":
            for k in ("scenario", "branch", "midpoint"):
                record.pop(k, None)
        else:
            record.pop("midpoint", None)

    row = _a2_resolve(tr, event, bar, eq, costs, short, tmp_path, tamper)
    if case == "missing_mid":
        assert (row["status"], row["reason"]) == ("REJECTED", "RZ_MISSING_MID")
        assert row["fill"] is None and row["net_r"] is None
    else:
        assert (row["reason"], D(row["net_r"])) == (direct["reason"],
                                                    direct["net_r"])


@pytest.mark.parametrize("keep_mid", [True, False])
def test_a2_missing_branch_without_source_needs_midpoint(keep_mid, tmp_path):
    """A2 (R1): без проверяемого источника (событие удалено из журнала)
    пропажа scenario/branch не доказывает отсутствие trend-фильтра:
    правило середины требуется; с midpoint запись исполняется (EMERGENCY
    как T1), без midpoint — REJECTED RZ_MISSING_MID без исполнения."""
    tr, event, bar, eq = _a2_mid_event(False)
    costs = tr.CostParams()

    def tamper(store, record):
        for k in ("scenario", "branch"):
            record.pop(k, None)
        if not keep_mid:
            record.pop("midpoint", None)
        store.db.execute("DELETE FROM rz_events")

    row = _a2_resolve(tr, event, bar, eq, costs, False, tmp_path, tamper)
    if keep_mid:
        assert row["reason"] == "EMERGENCY"
        assert row["status"] == "RESOLVED"
    else:
        assert (row["status"], row["reason"]) == ("REJECTED", "RZ_MISSING_MID")
        assert row["fill"] is None and row["net_r"] is None
