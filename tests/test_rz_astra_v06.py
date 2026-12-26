"""v0.6 · test_rz_astra_v06: регрессии блоков I–IV (A1, A4, A5, A6, A2, A3).

A1 — граница известности цели: опора допустима, только если бар её начала
ОТКРЫЛСЯ не раньше `p.known` (равенство на открытии допустимо; закрытие
того же бара на `p.known` — поздно); полная история эпизодов хранится
отдельно от допустимых опор — исключение кандидата не доказывает
отсутствие ребаланса. Проверяются обе стороны,
оба `anchor_event` (включая строгую FVG-цепочку), cutoff, WAIT_PARENT,
повторный BOS (вторая цель цикла) и сравнение префиксов событий.

A4 — сила strongest_first: окно после возврата `t` до минимума из `b`,
`t+impulse_window` и бара перед началом следующего теста; знаменатель —
ATR, известный перед возвратом (ATR[t-1]); пустое окно и недоказанный
ATR дают None и не участвуют в ранжировании. Геометрия второго края
(seg_high/seg_low) по-прежнему считается по всему участку [a..b].

A5 — left_mode=near: зазор 0<F-H (0<L-F) проверяется у самого первого
подхода (свеча `first_contact_idx`, ATR — с того же бара), а не у
свечи экстремума: внешнее поле не может подменить проверяемый бар.

A6 — внешняя пара seg_high/seg_low не может противоречить известной
истории участка [a..b] (TZ 3.3 «Границы»): известный бар за
заявленным краём доказывает ложь пары и отклоняет опору (no_anchor);
на неполной истории пара остаётся верой производителя.

A2 — согласование T1/T2: первый запуск (`measure_rz_baseline._resolve`)
и восстановление (`range_zone_shadow.resolve_pending`) обязаны применять
одни и те же правила исполнения для одного сценария — min RR 1,5,
strict_net для каскада, границы SL и midpoint для trend. Снимок без
доказанного сценария не получает мягче строжайшей комбинации; снимок,
который не может доказать условие (trend без midpoint), получает
диагностируемый REJECTED, а не молчаливое исполнение.

A3 — до резервирования `range_zone_admission.from_flow` сверяет
кандидата, сохранённое решение, его копию в metadata и замороженный
план: ветвь (branch против candidate.variant_id), тип входа, срок, цены,
доли, min RR, потолок, источник защиты, затраты и привязку к
идентификаторам/профилю (эквивалентные представления Decimal и UTC
допустимы). Подмена NEXT_OPEN на LIMIT и min_rr 3 против 1,5
отклоняются; для невалидных данных стенд остаётся пустым — нет резерва,
записанного сигнала и вызова исполнения. LIMIT остаётся теневым (T1/T2)
и в live-план T3 не проходит: согласованный LIMIT отклоняется с
RZ_SHADOW_LIMIT (R1).

Потоковые тесты идут через закрытые M15 (CloseFlow.on_slot), тесты
границы — через прямой API ядра (RangeEngine.on_bos, _Frame._proofs).
"""
import json
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal as D
from functools import lru_cache
from types import SimpleNamespace

import pytest

from scripts.compare_rz_shadow import journal, shadow
from scripts.measure_rz_baseline import Opportunity, _resolve
from test_rz_ranges import (
    CFG, EPISODES, TICK, _B10, _B10_DOWN, _bos, _ec, _fvg_ep, _hist,
    _slot, _sp, _sweep_ep, bar, engine, to_active, rz,
)
from test_rz_trace import CostParams, future_bar, profile, trace

BASE = rz.utc(1970, 1, 1, 0, 0)
TF = rz.TF.H4
DEFAULT_ROW = (102, 105, 100, 102)

# Сценарий A1: поздняя цель (22, подтверждена закрытием 24) и контроль
# (18, доступна с открытия 21); BOS на 25, свип на 21.
_LATE_ROWS = {16: (102, 105, 98, 102), 21: (102, 106, 95, 103),
              23: (105, 106, 100, 103), 25: (103, 112, 101, 111),
              26: (111, 111, 101, 110), 27: (110, 111, 101, 110),
              22: (103, 110, 100, 105)}
_CONTROL_ROWS = dict(_LATE_ROWS)
del _CONTROL_ROWS[22]
_CONTROL_ROWS[18] = (103, 110, 100, 105)

# Сценарий A4: свипы 21 и 25, BOS на 28, окно impulse_window=3.
_STRENGTH_ROWS = {16: (102, 113, 100, 102), 17: (102, 105, 99, 102),
                  21: (102, 105, 95, 103), 25: (103, 105, 96, 103),
                  28: (103, 120, 101, 118), 29: (118, 119, 101, 110),
                  30: (110, 115, 101, 110)}


def _h4_slot(idx):
    return BASE + rz.TF_DURATION[TF] * int(idx)


def tape(cfg, rows, short, count):
    """Закрытые M15 -> H4-кадр CloseFlow: (flow, движок, список деталей
    BOS-событий, ATR после каждого бара). События берутся как есть —
    префиксные проверки сравнивают их напрямую."""
    flow = rz.CloseFlow(cfg, symbol="BTC/USDT")
    atr = {}
    for i in range(count):
        o, h, l, c = rows.get(i, DEFAULT_ROW)
        if short:
            o, h, l, c = 220 - o, 220 - l, 220 - h, 220 - c
        for j in range(16):
            t = _h4_slot(i) + timedelta(minutes=15 * j)
            values = (o, h, l, c) if not j else (c, c, c, c)
            slot = rz.Slot15(t, *map(D, values), D(10))
            flow.on_slot(t + timedelta(minutes=15), slot)
        atr[i] = flow.frame(TF).before
    bos = [e.as_dict()["details"] for e in flow.events if e.kind == "bos"]
    return flow, flow.frame(TF).r, bos, atr


def _sweep_strengths(bos):
    return {ep["t"]: D(ep["strength"]) for ep in bos["episodes"]
            if ep["kind"] == "sweep"}


# --------------------------------------------------------------- A1 · поток


@pytest.mark.parametrize("short", [False, True])
def test_a1_late_target_cannot_date_earlier_support(short):
    """A1: свип 21 создан до подтверждения цели 22 (known — открытие 25)
    и не может стать опорой DR на BOS 25; ACTIVE не публикуется."""
    _, r, bos, _ = tape(CFG, _LATE_ROWS, short, 28)
    (details,) = bos
    assert details["target"]["idx"] == 22
    assert details["impulse_idx"] == 25
    assert r.state is not rz.RangeState.ACTIVE
    assert r.anchor_ref_ts != _slot(21, TF)


@pytest.mark.parametrize("short", [False, True])
def test_a1_control_target_admits_support_known_at_its_open(short):
    """A1 (контроль): цель 18 доступна с открытия 21 — свип 21
    допустим, диапазон активируется на нём же."""
    _, r, bos, _ = tape(CFG, _CONTROL_ROWS, short, 28)
    (details,) = bos
    assert details["target"]["idx"] == 18
    assert details["impulse_idx"] == 25
    assert r.state is rz.RangeState.ACTIVE
    assert r.anchor_ref_ts == _slot(21, TF)


def test_a1_event_prefix_independent_of_later_bars():
    """Сравнение префиксов: события, доступные не позже открытия бара 25
    (момент известности поздней цели), совпадают при полном и усечённом
    потоке — чтения будущих свечей в префиксе нет."""
    flow_short = tape(CFG, _LATE_ROWS, False, 25)[0]
    flow_full = tape(CFG, _LATE_ROWS, False, 28)[0]
    key = lambda e: (e.event_id, e.kind, e.available_utc, e.reason)
    got_short = [key(e) for e in flow_short.events]
    got_full = [key(e) for e in flow_full.events
                if e.available_utc <= _h4_slot(25)]
    assert got_short == got_full
    assert got_short                       # префикс непуст


# --------------------------------------------------------------- A1 · ядро


def _run_cutoff(cutoff, cfg=None, eps=None, b=None):
    eng = engine(cfg if cfg is not None else CFG)
    _hist(eng, range(5, 10))
    evs = eng.on_bos(b if b is not None else bar(10, "102", "110",
                                                 "101.5", "109"),
                     "up", D("108"), "tgt1",
                     eps if eps is not None else
                     (rz.AnchorEpisode(t=5, extreme_idx=4,
                                       extreme_price=D("95"),
                                       kind="sweep", fill=D("0.3")),),
                     atr_prev=D("2"), anchor_cutoff=cutoff)
    return eng, evs


def test_a1_engine_cutoff_boundary_and_entry_start():
    """A1 (прямой API): начало опоры сверяется по ОТКРЫТИЮ бара начала:
    свеча, открывшаяся ровно на cutoff, допустима (равенство на открытии);
    закрытие бара начала на cutoff (и позже) — уже поздно; начало опоры —
    бар входа (a0), а не экстремума."""
    start = _slot(4, rz.TF.H1)              # открытие бара экстремума
    close = _slot(5, rz.TF.H1)              # закрытие бара экстремума
    eng, evs = _run_cutoff(start)
    assert eng.anchor_ref_ts == start       # датирован свечой опоры
    assert eng.state is rz.RangeState.PENDING_STRETCH
    assert any(e.kind == "ANCHOR" for e in evs)
    # Cutoff = закрытие бара начала (открытие раньше) — опора исключается;
    # на минуту позже — тоже.
    eng, evs = _run_cutoff(close)
    assert eng.anchor_ref_ts is None
    assert eng.state is rz.RangeState.PENDING_STRETCH
    assert any("no_anchor" in (e.detail or "") for e in evs)
    eng, evs = _run_cutoff(close + timedelta(minutes=1))
    assert eng.anchor_ref_ts is None
    assert eng.state is rz.RangeState.PENDING_STRETCH
    assert any("no_anchor" in (e.detail or "") for e in evs)
    # Раньше открытия бара начала — контроль, опора выбирается.
    eng, evs = _run_cutoff(start - timedelta(hours=1))
    assert eng.anchor_ref_ts == start
    assert any(e.kind == "ANCHOR" for e in evs)
    # Начало опоры — entry_idx (a0=3), а не extreme_idx=4: граница
    # сдвигается на открытие бара 3 (равенство на нём допустимо);
    # открытие бара 4 (закрытие бара 3) — уже поздно.
    ep_entry = rz.AnchorEpisode(t=5, extreme_idx=4, extreme_price=D("95"),
                                kind="sweep", fill=D("0.3"), entry_idx=3)
    eng, evs = _run_cutoff(_slot(3, rz.TF.H1), eps=(ep_entry,))
    assert eng.anchor_ref_ts == start
    assert any(e.kind == "ANCHOR" for e in evs)
    eng, evs = _run_cutoff(_slot(4, rz.TF.H1), eps=(ep_entry,))
    assert eng.anchor_ref_ts is None
    assert eng.state is rz.RangeState.PENDING_STRETCH
    assert any("no_anchor" in (e.detail or "") for e in evs)
    eng, evs = _run_cutoff(_slot(4, rz.TF.H1) + timedelta(minutes=1),
                           eps=(ep_entry,))
    assert eng.anchor_ref_ts is None
    assert any("no_anchor" in (e.detail or "") for e in evs)


def test_a1_cutoff_exclusion_does_not_open_fallback():
    """A1: исключение кандидата по известности цели не доказывает
    отсутствие ребаланса — запасная ветвь (first_fvg) не открывается,
    пока в истории остаётся хоть один известный эпизод."""
    cfg = rz.RangeZoneConfig(tick_size=TICK,
                             no_rebalance_fallback="first_fvg")
    close = _slot(5, rz.TF.H1)              # закрытие бара начала опоры
    eng, evs = _run_cutoff(close + timedelta(minutes=1), cfg=cfg)
    assert eng.anchor_ref_ts is None
    assert eng._anchor_from_fallback is False
    assert eng.state is rz.RangeState.PENDING_STRETCH
    assert any("no_anchor" in (e.detail or "") for e in evs)
    # Положительный контроль: cutoff ровно на открытии бара начала —
    # опора выбирается, ветвь fallback не используется.
    eng, evs = _run_cutoff(_slot(4, rz.TF.H1), cfg=cfg)
    assert eng.anchor_ref_ts == _slot(4, rz.TF.H1)
    assert eng._anchor_from_fallback is False
    assert any(e.kind == "ANCHOR" for e in evs)


def test_a1_strict_chain_respects_cutoff():
    """A1/R2 + строгий anchor_event=sweep_after_test: валидная цепочка
    FVG-тест-свип не спасает опору, чей бар начала (фактическое начало
    свипа — a0 proof-а = 6, а не более поздний экстремум 7) открылся
    раньше доступности цели; cutoff ровно на открытии бара начала a0
    допустим (равенство), открытие экстремума/закрытие — поздно.

    Изменение ожидания R1: раньше позитив стоял на cutoff=_slot(7)
    (открытие экстремума), хотя _sp() сообщает a0=6 — при cutoff=7 и
    a0=6 начало свипа до доступности цели, ожидается отказ; положительный
    случай равенства сохранён на согласованном a0=6 и cutoff=6."""
    cfg = rz.RangeZoneConfig(tick_size=TICK,
                             anchor_event="sweep_after_test",
                             no_rebalance_fallback="off")
    a0_open = _slot(6, rz.TF.H1)            # открытие бара начала a0=6
    start = _slot(7, rz.TF.H1)              # открытие бара экстремума
    close = _slot(8, rz.TF.H1)              # закрытие бара экстремума
    eng = engine(cfg)
    evs = eng.on_bos(_B10, "up", D("108"), "tgt1",
                     (_fvg_ep(), _sweep_ep()), atr_prev=D("2"),
                     sweep_proof=_sp(), anchor_cutoff=a0_open)
    assert eng.dr_low == D("93") and eng.low_idx == 7
    assert any(e.kind == "ANCHOR" for e in evs)
    eng2 = engine(cfg)
    evs = eng2.on_bos(_B10, "up", D("108"), "tgt1",
                      (_fvg_ep(), _sweep_ep()), atr_prev=D("2"),
                      sweep_proof=_sp(),
                      anchor_cutoff=close + timedelta(minutes=1))
    assert eng2.dr_low is None
    assert any("no_anchor" in (e.detail or "") for e in evs)
    # Cutoff = закрытие бара экстремума (открытие раньше) — поздно:
    # опора отклонена, цепочка FVG-свип не спасает.
    eng3 = engine(cfg)
    evs = eng3.on_bos(_B10, "up", D("108"), "tgt1",
                      (_fvg_ep(), _sweep_ep()), atr_prev=D("2"),
                      sweep_proof=_sp(), anchor_cutoff=close)
    assert eng3.dr_low is None
    assert any("no_anchor" in (e.detail or "") for e in evs)
    # Cutoff на минуту позже открытия бара начала (a0=6) — тоже поздно.
    eng4 = engine(cfg)
    evs = eng4.on_bos(_B10, "up", D("108"), "tgt1",
                      (_fvg_ep(), _sweep_ep()), atr_prev=D("2"),
                      sweep_proof=_sp(),
                      anchor_cutoff=a0_open + timedelta(minutes=1))
    assert eng4.dr_low is None
    assert any("no_anchor" in (e.detail or "") for e in evs)
    # Cutoff = открытие экстремума 7 при a0=6: начало свипа раньше цели.
    eng5 = engine(cfg)
    evs = eng5.on_bos(_B10, "up", D("108"), "tgt1",
                      (_fvg_ep(), _sweep_ep()), atr_prev=D("2"),
                      sweep_proof=_sp(), anchor_cutoff=start)
    assert eng5.dr_low is None
    assert any("no_anchor" in (e.detail or "") for e in evs)


def test_a1_wait_parent_recovery_respects_cutoff():
    """A1 в WAIT_PARENT: свежий свип восстановления, чей бар начала
    открылся раньше доступности цели, не восстанавливает гипотезу
    (без мутаций); cutoff ровно на открытии бара начала свипа допустим,
    закрытие того же бара (и позже) — поздно."""
    cfg = rz.RangeZoneConfig(tick_size=TICK,
                             dr_break_mode="reclaim_window")
    eng = engine(cfg)
    to_active(eng)
    eng.note_parent(("d1", "parent-1"), lost=False)
    rid = eng.range_id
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
    ep = (rz.AnchorEpisode(t=25, extreme_idx=24, extreme_price=D("93"),
                           kind="sweep", fill=D("0.3")),)
    before = (eng.state, eng.version, eng.range_id, eng.cause_id,
              eng.parent_snapshot, set(eng._consumed_targets))
    # Закрытие бара 24 (= открытие 25) и минута позже — свип с началом
    # раньше cutoff не восстанавливает гипотезу.
    for cutoff in (_slot(25, rz.TF.H1),
                   _slot(25, rz.TF.H1) + timedelta(minutes=1)):
        evs = eng.on_bos(bar(26, "91", "92.5", "90", "91"), "down", D("92"),
                         "tgt2", ep, atr_prev=D("2"), anchor_cutoff=cutoff)
        assert evs == [] and eng.state is rz.RangeState.WAIT_PARENT
        assert (eng.state, eng.version, eng.range_id, eng.cause_id,
                eng.parent_snapshot, set(eng._consumed_targets)) == before
    # Контроль: cutoff ровно на открытии бара начала свипа (24) допустим.
    evs = eng.on_bos(bar(26, "91", "92.5", "90", "91"), "down", D("92"),
                     "tgt2", ep, atr_prev=D("2"),
                     anchor_cutoff=_slot(24, rz.TF.H1))
    assert eng.state in (rz.RangeState.PENDING_STRETCH,
                         rz.RangeState.WAIT_PIVOT)
    assert eng.range_id != rid


def test_a1_second_target_cycle_uses_its_own_known():
    """A1 + цикл с двумя целями: повторный BOS несёт собственную
    известность — вторая цель, доступная только с открытия 11, не
    использует опору, чей бар начала закрывается раньше (4); cutoff
    второй цели на открытии 4 допустим (положительный контроль)."""
    eng, evs = _run_cutoff(_slot(3, rz.TF.H1))
    assert any(e.kind == "ANCHOR" for e in evs)
    assert eng.anchor_ref_ts == _slot(4, rz.TF.H1)
    # Повторный BOS той же стороны с новой целью и поздним cutoff.
    evs2 = eng.on_bos(bar(11, "102", "110", "101.5", "109"), "up",
                      D("108"), "tgtB",
                      (rz.AnchorEpisode(t=5, extreme_idx=4,
                                        extreme_price=D("95"),
                                        kind="sweep", fill=D("0.3")),),
                      atr_prev=D("2"),
                      anchor_cutoff=_slot(11, rz.TF.H1))
    assert eng.anchor_ref_ts is None
    assert eng.state is rz.RangeState.PENDING_STRETCH
    assert any("no_anchor" in (e.detail or "") for e in evs2)
    # Контроль: та же вторая цель с cutoff раньше закрытия бара
    # начала опоры.
    eng3, _ = _run_cutoff(_slot(3, rz.TF.H1))
    evs3 = eng3.on_bos(bar(11, "102", "110", "101.5", "109"), "up",
                       D("108"), "tgtB",
                       (rz.AnchorEpisode(t=5, extreme_idx=4,
                                         extreme_price=D("95"),
                                         kind="sweep", fill=D("0.3")),),
                       atr_prev=D("2"),
                       anchor_cutoff=_slot(3, rz.TF.H1))
    assert eng3.anchor_ref_ts == _slot(4, rz.TF.H1)
    assert any(e.kind == "ANCHOR" for e in evs3)


def test_a1_proofs_known_boundary_keeps_full_history():
    """A1 (_Frame._proofs): свип допустим, только пока бар его начала
    открылся не раньше known (равенство на открытии — допустимо;
    закрытие того же бара на known и позже — отказ); полная история eps
    и сила не зависят от known — исключение опоры не доказывает
    отсутствие ребаланса."""
    flow, _, _, _ = tape(CFG, _STRENGTH_ROWS, False, 31)
    frame = flow.frame(TF)
    b = next(x for x in frame.bars if x.idx == frame.r.bos_idx)
    side, sweep21 = next((s, e) for s, e in frame.episodes
                         if e.kind == "sweep" and e.t == 21)
    begun = (sweep21.entry_idx if sweep21.entry_idx is not None
             else sweep21.extreme_idx)
    start_open = _slot(begun, TF)
    start_close = _slot(begun + 1, TF)
    # Изолируем свип 21: при известной цели 25 proof всегда строится по
    # более позднему свипу и граница не наблюдаема.
    saved = frame.episodes
    frame.episodes = [x for x in saved
                      if not (x[1].kind == "sweep" and x[1].t == 25)]
    try:
        def prove(known):
            p = SimpleNamespace(key="tgt", known=known)
            return frame._proofs(b, p, side)

        eps_before, proof_before, _ = prove(start_open - timedelta(minutes=1))
        eps_edge, proof_edge, _ = prove(start_open)
        eps_close, proof_close, _ = prove(start_close)
        eps_late, proof_late, _ = prove(start_close + timedelta(minutes=1))
        # Полная история не зависит от known.
        assert [(e.t, e.kind) for e in eps_before] \
            == [(e.t, e.kind) for e in eps_edge] \
            == [(e.t, e.kind) for e in eps_close] \
            == [(e.t, e.kind) for e in eps_late]
        # Равенство на открытии бара начала допустимо; закрытие того же
        # бара (и позже) — отказ (пустой набор proof).
        assert proof_before and proof_edge
        assert proof_close == () and proof_late == ()
    finally:
        frame.episodes = saved


# --------------------------------------------------------------- A4 · поток


@pytest.mark.parametrize("short", [False, True])
def test_a4_strength_window_capped_by_impulse_window(short):
    """A4: окно силы ограничено t+impulse_window — при iw=2 свип 25
    видит только бары 26..27 (H=105) и даёт 9/ATR[24] вместо 24/ATR[24]
    с баром b; свип 21 не меняется (10/ATR[20]) и обгоняет 25."""
    cfg = replace(CFG, test_selector="strongest_first", impulse_window=2)
    _, r, bos, atr = tape(cfg, _STRENGTH_ROWS, short, 31)
    (details,) = bos
    expected = {21: D(10) / atr[21], 25: D(9) / atr[25]}
    assert _sweep_strengths(details) == expected
    assert expected[21] > expected[25]
    assert r.state is rz.RangeState.ACTIVE
    assert r.anchor_ref_ts == _slot(21, TF)


@pytest.mark.parametrize("short", [False, True])
def test_a4_strength_window_capped_by_next_test(short):
    """A4: окно силы обрезается баром перед началом следующего теста —
    при iw=8 свип 21 не тянется до b (10/ATR[20], а не 24/ATR[20] с
    баром 28), свип 25 замыкается на b (24/ATR[24]) и остаётся опорой;
    без обрезки 21 обогнал бы 25."""
    cfg = replace(CFG, test_selector="strongest_first", impulse_window=8)
    _, r, bos, atr = tape(cfg, _STRENGTH_ROWS, short, 31)
    (details,) = bos
    expected = {21: D(10) / atr[21], 25: D(24) / atr[25]}
    assert _sweep_strengths(details) == expected
    assert expected[25] > expected[21]
    assert r.state is rz.RangeState.ACTIVE
    assert r.anchor_ref_ts == _slot(25, TF)


@pytest.mark.parametrize("short", [False, True])
def test_a4_selector_modes_keep_strength_contract(short):
    """A4: сила считается одинаково во всех test_selector; режим last
    (по умолчанию) выбирает самый поздний t (25) и активируется, режим
    extreme — экстремум опоры (21: минимум LONG / максимум SHORT)."""
    _, r, bos, atr = tape(CFG, _STRENGTH_ROWS, short, 31)
    (details,) = bos
    expected = {21: D(10) / atr[21], 25: D(24) / atr[25]}
    assert _sweep_strengths(details) == expected
    assert r.state is rz.RangeState.ACTIVE
    assert r.anchor_ref_ts == _slot(25, TF)
    cfg_x = replace(CFG, test_selector="extreme")
    _, r2, bos2, _ = tape(cfg_x, _STRENGTH_ROWS, short, 31)
    (details2,) = bos2
    assert _sweep_strengths(details2) == expected
    assert r2.anchor_ref_ts == _slot(21, TF)


def test_a4_empty_window_and_missing_atr_not_ranked():
    """A4: пустое окно (возврат на баре b) и недоказанный ATR (возврат
    до прогрева WilderATR) дают силу None; реальный свип с непустым
    окном и прогретым ATR силу получает."""
    flow, _, _, _ = tape(CFG, _STRENGTH_ROWS, False, 31)
    frame = flow.frame(TF)
    b = next(x for x in frame.bars if x.idx == frame.r.bos_idx)
    side = next(s for s, e in frame.episodes
                if e.kind == "sweep" and e.t == 21)
    frame.episodes.append((side, rz.AnchorEpisode(
        t=b.idx, extreme_idx=b.idx - 1, extreme_price=D("97"),
        kind="sweep", fill=D("0.3"), object_id="syn_empty")))
    frame.episodes.append((side, rz.AnchorEpisode(
        t=10, extreme_idx=10, extreme_price=D("97"),
        kind="sweep", fill=D("0.3"), object_id="syn_atr")))
    eps, _, _ = frame._proofs(b, SimpleNamespace(key="tgt", known=BASE),
                              side)
    assert next(e for e in eps
                if e.object_id == "syn_empty").strength is None
    assert next(e for e in eps
                if e.object_id == "syn_atr").strength is None
    real = [e for e in eps if e.kind == "sweep" and e.t == 21]
    assert real and real[0].strength is not None


# --------------------------------------------------------------- A5 · ядро


def _a5_flow(bar9_h, first, atr11=D("10")):
    """Сценарий A5 (прямой API, H1): уровень 112.99, первый подход на
    баре 9 (H=bar9_h, ATR[9]=10, допуск 0.1*10=1.0), экстремум бара 11
    (H=112); контакт известен с открытия бара 9."""
    cfg = rz.RangeZoneConfig(tick_size=TICK, anchor_confirm="on_bos",
                             left_mode="near",
                             left_interaction_tol_atr=D("0.1"))
    e = engine(cfg)
    e.on_bar(bar(4, 102, 110, 95, 109), atr_prev=D(2))
    _hist(e, range(5, 9))
    e.on_bar(bar(9, 102, bar9_h, 101.5, 109), atr_prev=D(10))
    _bos(e, contacts=(_ec("low", "L4", 4, 95),))
    obj = replace(_ec("high", "H11", 11, "112.99"), known_utc=_slot(9),
                  first_contact_idx=first)
    e.on_bar(bar(11, 109, 112, 95, 111), atr_prev=atr11,
             edge_contacts=(obj,))
    return e


def test_a5_near_checks_gap_at_first_approach():
    """A5: в near зазор проверяется у самого первого подхода (свеча
    first_contact_idx), ATR берётся с того же бара. Бар 9: максимум 110
    при цене 112.99 — зазор 2.99 > допуска 1.0 (ATR[9]=10): контакт не
    проходит, ссылка и ACTIVE не публикуются. Без first_contact_idx
    проверяется бар экстремума 11 (0.99 <= 1.0) — контроль; первый
    подход с допустым зазором (H[9]=112, 0.99 <= 1.0) — контроль
    адекватности."""
    e = _a5_flow(110, 9)
    assert e.left_high_id is None
    assert e.state is not rz.RangeState.ACTIVE
    e = _a5_flow(110, None)
    assert e.left_high_id == "H11"
    assert e.state is rz.RangeState.ACTIVE
    e = _a5_flow(112, 9)
    assert e.left_high_id == "H11"
    assert e.state is rz.RangeState.ACTIVE


# --------------------------------------------------------------- A6 · ядро


def _a6_long(high8):
    """Сценарий A6 (LONG, H1): история [4..10] полна, заявленная пара
    seg_high=110 @10; H[8]=high8. Контакты L4 и H10."""
    cfg = rz.RangeZoneConfig(tick_size=TICK, anchor_confirm="on_bos")
    e = engine(cfg)
    e.on_bar(bar(4, 102, 110, 95, 109))
    _hist(e, range(5, 8))
    e.on_bar(bar(8, 102, high8, 101, 109))
    _hist(e, [9])
    ep = replace(EPISODES[0], seg_high=D("110"), seg_high_idx=10)
    evs = _bos(e, eps=(ep,), contacts=(_ec("low", "L4", 4, 95),
                                       _ec("high", "H10", 10, 110)))
    return e, evs


def _a6_short(low8):
    """Сценарий A6 (SHORT, H1, зеркало): история [4..10] полна,
    заявленная пара seg_low=101 @10; L[8]=low8."""
    cfg = rz.RangeZoneConfig(tick_size=TICK, anchor_confirm="on_bos")
    e = engine(cfg)
    e.on_bar(bar(4, 115, 115, 102, 107))
    _hist(e, range(5, 8), o="105", h="108", l="103", c="106")
    e.on_bar(bar(8, 105, 108, low8, 106))
    _hist(e, [9], o="105", h="108", l="103", c="106")
    ep = replace(EPISODES[0], extreme_price=D("115"),
                 seg_low=D("101"), seg_low_idx=10)
    evs = _bos(e, eps=(ep,), direction="down", level="104",
               b=_B10_DOWN,
               contacts=(_ec("high", "H4", 4, "115"),
                         _ec("low", "L10", 10, "101")))
    return e, evs


def test_a6_seg_pair_contradicting_history_rejects_anchor():
    """A6 (LONG): H[8]=120 > заявленного seg_high=110 при полной
    истории [4..10] — пара доказательно ложна (TZ: U=max(H[a..b])):
    опора отклоняется (no_anchor), опубликованных границ, ID и ссылок
    нет. Контроль: H[8]=110 — максимум истории равен паре, опора
    принимается и активируется с контактами L4/H10."""
    e, evs = _a6_long(120)
    assert any("no_anchor" in (x.detail or "") for x in evs)
    assert e.state is not rz.RangeState.ACTIVE
    assert e.dr_high is None and e.anchor_ref_ts is None
    assert e.left_high_id is None and not e.range_id
    e, evs = _a6_long(110)
    assert e.state is rz.RangeState.ACTIVE
    assert e.dr_high == D("110") and e.high_idx == 10
    assert e.left_high_id == "H10"


def test_a6_seg_pair_contradicting_history_rejects_anchor_short():
    """A6 (SHORT, зеркало): L[8]=100 < заявленного seg_low=101 при
    полной истории [4..10] — опора отклоняется, границ и ссылок нет.
    Контроль: L[8]=103 — минимум истории равен паре (101), опора
    принимается и активируется."""
    e, evs = _a6_short(100)
    assert any("no_anchor" in (x.detail or "") for x in evs)
    assert e.state is not rz.RangeState.ACTIVE
    assert e.dr_low is None and e.anchor_ref_ts is None
    assert e.left_low_id is None and not e.range_id
    e, evs = _a6_short(103)
    assert e.state is rz.RangeState.ACTIVE
    assert e.dr_low == D("101") and e.low_idx == 10
    assert e.left_low_id == "L10"


def test_a6_seg_pair_kept_when_history_incomplete():
    """A6 (контроль): без истории баров 5..9 лжи не доказать — пара
    seg_high=120 @8 принимается как раньше (граница остаётся верой
    производителя, активации без контакта второго края нет)."""
    cfg = rz.RangeZoneConfig(tick_size=TICK, anchor_confirm="on_bos")
    e = engine(cfg)
    ep = replace(EPISODES[0], seg_high=D("120"), seg_high_idx=8)
    _bos(e, eps=(ep,))
    assert e.dr_high == D("120") and e.high_idx == 8
    assert e._missing_edge is None
    assert e.state is not rz.RangeState.ACTIVE
    assert e.anchor_ref_ts is not None


# --------------------------------------------------------------- A2 · T1/T2
#
# T1 — прямой scripts/measure_rz_baseline._resolve (замер), T2 — запись
# плана в журнал (ShadowWorker + storage/range_zone_audit) и
# scheduler/range_zone_shadow.resolve_pending (восстановление). Для одного
# сценария оба пути обязаны применять одни и те же правила исполнения.


@lru_cache(maxsize=None)
def _a2_event(short):
    """Событие кандидата синтетического траектора test_rz_trace.

    FlowEvent неизменяем, поэтому один и тот же экземпляр безопасно
    переиспользовать во всех параметризациях."""
    return trace(short)[1]


def _a2_op(event, bar, *, cancel_at=None):
    """Opportunity T1: сценарий и midpoint — те же, что пишет журнал."""
    data = event.as_dict()
    return Opportunity(event.candidate.candidate_id, bar.symbol,
                       event.available_utc, event.candidate.side.value,
                       event.plan, D(".01"), event.plan.reference_entry,
                       scenario=event.candidate.scenario_id.value,
                       midpoint=D(data["dr"]["eq"]), cancel_at=cancel_at)


def _a2_shadow(event, bars, costs, tmp_path, *, as_of, strip=(), cancel_at=None):
    """T2: одна запись плана в журнале, затем resolve_pending.

    `strip` вычищает ключи из записи плана — так воспроизводится снимок
    старого формата (без сценария/ветки или без midpoint)."""
    store = journal.AuditStore(tmp_path)
    try:
        worker = shadow.ShadowWorker(profile(event))
        worker.observe(b"ICT", event)
        worker.drain(store)
        ref, payload, _ = store.pending()[0]
        if strip:
            kept = {k: v for k, v in json.loads(payload).items() if k not in strip}
            store.db.execute("UPDATE rz_plans SET payload=? WHERE plan_ref=?",
                             (journal.dump(kept), ref))
            store.db.commit()
        return shadow.resolve_pending(
            store, {event.candidate.symbol: tuple(bars)}, as_of=as_of, costs=costs,
            cancellations={ref: cancel_at} if cancel_at is not None else None)
    finally:
        store.close()


def _a2_when(value):
    """datetime T1 и ISO-строка T2 -> одно и то же значение."""
    if value is None or isinstance(value, datetime):
        return value
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _a2_d(value):
    return None if value is None else D(str(value))


def _a2_state(row):
    """Общее представление результата T1 (Decimal/datetime) и T2 (JSON):
    status, reason, цены, времена, ноги, флаги и net_r."""
    return dict(
        status=row["status"], reason=row["reason"], fill=_a2_d(row["fill"]),
        filled_at=_a2_when(row["filled_at"]), exit_at=_a2_when(row["exit_at"]),
        observed_at=_a2_when(row["observed_at"]), net_r=_a2_d(row["net_r"]),
        cost_r=_a2_d(row["cost_r"]), risk_pct=_a2_d(row["risk_pct"]),
        flags=list(row["flags"]),
        legs=[dict(price=_a2_d(l["price"]), utc=_a2_when(l["utc"]),
                   share=_a2_d(l["share"]), reason=l["reason"])
              for l in row["legs"]])


@pytest.mark.parametrize("paid", [False, True])
@pytest.mark.parametrize("amount", [0, 2])
@pytest.mark.parametrize("short", [False, True])
def test_a2_t1_t2_identical_execution_rules(short, amount, paid, tmp_path):
    """A2: T1 и T2 применяют одни правила для одного сценария — min RR 1,5,
    strict_net каскада, границы SL и midpoint для trend. Открытие 110 из
    аудита даёт EMERGENCY и 0 R на обоих путях, исходное открытие 108/112 —
    TP2; status, reason, цены, времена, ноги и net_r совпадают при нулевых
    и ненулевых расходах."""
    event = _a2_event(short)
    opened = event.plan.reference_entry + (-D(amount) if short else D(amount))
    bar = replace(future_bar(event), o=opened)
    costs = CostParams(fee_rate=0.0005) if paid else CostParams()
    direct = _resolve(_a2_op(event, bar), [bar], costs)
    (row,) = _a2_shadow(event, [bar], costs, tmp_path,
                        as_of=bar.open_ts + timedelta(minutes=15))
    assert direct["reason"] == ("EMERGENCY" if amount else "TP2")
    assert _a2_state(row) == _a2_state(direct)


@pytest.mark.parametrize("amount", [0, 2])
def test_a2_snapshot_without_scenario_keeps_hard_rules(amount, tmp_path):
    """A2: снимок без данных о сценарии не получает мягче строжайших
    правил — T2 совпадает с T1 (EMERGENCY на открытии 110, TP2 на
    исходном), а не резолвит план мягче прежнего."""
    event = _a2_event(False)
    bar = replace(future_bar(event), o=event.plan.reference_entry + D(amount))
    costs = CostParams()
    direct = _resolve(_a2_op(event, bar), [bar], costs)
    (row,) = _a2_shadow(event, [bar], costs, tmp_path,
                        as_of=bar.open_ts + timedelta(minutes=15),
                        strip=("scenario", "branch"))
    assert direct["reason"] == ("EMERGENCY" if amount else "TP2")
    assert _a2_state(row) == _a2_state(direct)


def test_a2_trend_snapshot_without_midpoint_rejected(tmp_path):
    """A2: у trend-снимка без midpoint условие середины недоказуемо — T2
    возвращает диагностируемый REJECTED RZ_MISSING_MID и не записывает
    исполнение, вместо того чтобы молча резолвить план."""
    event = _a2_event(False)
    bar = replace(future_bar(event), o=event.plan.reference_entry)
    (row,) = _a2_shadow(event, [bar], CostParams(), tmp_path,
                        as_of=bar.open_ts + timedelta(minutes=15),
                        strip=("midpoint",))
    assert (row["status"], row["reason"]) == ("REJECTED", "RZ_MISSING_MID")
    assert row["net_r"] is None and row["fill"] is None


def test_a2_shared_execution_gates():
    """A2: правила исполнения считает одна функция — каскад получает
    strict_net и границы SL, ICT только границы, неизвестный сценарий
    (старый снимок) — строжайшую комбинацию, не мягче."""
    from scripts.rz_replay import execution_gates
    cascade = execution_gates("SCENARIO_DR_V2_CASCADE")
    ict = execution_gates("ICT_REVERSAL")
    unknown = execution_gates(None)
    assert cascade["base_min_rr"] == ict["base_min_rr"] == unknown["base_min_rr"] == D("1.5")
    assert (cascade["strict_net"], cascade["check_bounds"]) == (True, True)
    assert (ict["strict_net"], ict["check_bounds"]) == (False, False)
    assert (unknown["strict_net"], unknown["check_bounds"]) == (True, True)


def test_a2_t1_t2_forward_identical_gates(monkeypatch, tmp_path):
    """A2: _resolve и resolve_pending передают replay одинаковые пороги
    (base_min_rr, strict_net, check_bounds) для одного сценария —
    совпадение достигается общими правилами, а не случайностью."""
    import scripts.measure_rz_baseline as base
    import scripts.rz_replay as rr
    from scripts.rz_replay import execution_gates

    seen = []
    real_base, real_rr = base.replay, rr.replay

    def spy_t1(*args, **kw):
        seen.append(("T1", kw))
        return real_base(*args, **kw)

    def spy_t2(*args, **kw):
        seen.append(("T2", kw))
        return real_rr(*args, **kw)

    monkeypatch.setattr(base, "replay", spy_t1)
    monkeypatch.setattr(rr, "replay", spy_t2)
    event = _a2_event(False)
    bar = replace(future_bar(event), o=event.plan.reference_entry)
    costs = CostParams()
    _resolve(_a2_op(event, bar), [bar], costs)
    _a2_shadow(event, [bar], costs, tmp_path,
               as_of=bar.open_ts + timedelta(minutes=15))
    gates = ("base_min_rr", "strict_net", "check_bounds")
    t1 = [kw for tag, kw in seen if tag == "T1"]
    t2 = [kw for tag, kw in seen if tag == "T2" and "_mirror" not in kw]
    assert t1 and len(t2) == 1
    expected = execution_gates(event.candidate.scenario_id.value)
    assert all({k: kw[k] for k in gates} == expected for kw in t1 + t2)


@pytest.mark.parametrize("mode", ["gap", "cancel"])
def test_a2_t1_t2_parity_gap_and_cancel(mode, tmp_path):
    """A2: при гэпе и при отмене T1 и T2 дают одинаковые status, reason,
    времена и net_r — восстановление не обходит отмену и не выдаёт
    отсутствующую свечу за исполнение."""
    event = _a2_event(False)
    bar = replace(future_bar(event), o=event.plan.reference_entry)
    costs = CostParams()
    if mode == "gap":
        # Первая свеча заполняется, но не доходит до цели: gэп — вторая.
        first = replace(bar, h=D("115"), c=D("110"))
        later = replace(first, idx=first.idx + 2,
                        open_ts=first.open_ts + timedelta(minutes=30))
        bars, as_of, cancel_at = [first, later], first.open_ts + timedelta(minutes=45), None
        direct = _resolve(_a2_op(event, first), bars, costs)
        expected = ("CENSORED_GAP", "RZ_DATA_GAP")
    else:
        bars, as_of = [bar], bar.open_ts + timedelta(minutes=15)
        cancel_at = event.available_utc
        direct = _resolve(_a2_op(event, bar, cancel_at=cancel_at), bars, costs)
        expected = ("CANCELLED", "RZ_VERSION")
    (row,) = _a2_shadow(event, bars, costs, tmp_path, as_of=as_of,
                        cancel_at=cancel_at)
    assert (direct["status"], direct["reason"]) == expected
    assert _a2_state(row) == _a2_state(direct)


def test_a2_t1_t2_parity_partial_exit(tmp_path):
    """A2: частичный выход (tp1) доходит до T2 тем же планом — T1 и T2
    дают одинаковые ноги, цены, времена и net_r."""
    event = _a2_event(False)
    plan = replace(event.plan, tp1=D("114.37"), partial_share=D("0.5"))
    data = json.loads(event.payload)
    data["decision"]["plan"] = json.loads(rz.canonical_json(plan))
    event = replace(event, payload=json.dumps(data),
                    candidate=replace(event.candidate, plan=plan))
    # 1) заполнение без касания tp1; 2) касание tp1 (стоп -> вход, low выше
    # входа — иначе BE на той же свече); 3) касание tp2 на остатке.
    first = replace(future_bar(event), h=D("110"), l=D("105"), c=D("109"))
    second = replace(first, idx=first.idx + 1,
                     open_ts=first.open_ts + timedelta(minutes=15),
                     o=D("114"), h=D("115"), l=D("109"), c=D("114"))
    third = replace(first, idx=first.idx + 2,
                    open_ts=first.open_ts + timedelta(minutes=30),
                    o=D("114"), h=D("122"), l=D("112"), c=D("121"))
    bars = [first, second, third]
    costs = CostParams()
    direct = _resolve(_a2_op(event, first), bars, costs)
    (row,) = _a2_shadow(event, bars, costs, tmp_path,
                        as_of=third.open_ts + timedelta(minutes=15))
    assert direct["reason"] == "TP2" and len(direct["legs"]) == 2
    assert _a2_state(row) == _a2_state(direct)


# --------------------------------------------------------------- A3 · admission
#
# from_flow обязан до резервирования отклонять рассогласование кандидата,
# сохранённого решения, его копии в metadata и замороженного плана.
# Негативные примеры аудита: подмена NEXT_OPEN на LIMIT (другая цена и
# срок) только у кандидата и min_rr=3 в решении при 1.5 у кандидата —
# на каждой стороне. Эквивалентные представления Decimal и UTC остаются
# эквивалентными; согласованный LIMIT принимается (LIMIT остаётся
# теневым — отклоняется только рассогласование).


def _a3_ctx(short=False):
    """Событие синтетической ленты + grant/estimate для from_flow (как в checks)."""
    import test_rz_admission as lab
    _, event = trace(short)
    code = event.candidate.config_hash
    grant = replace(lab.GRANT, symbols=frozenset({event.candidate.symbol}),
                    profile_sha256=code, passed_t0_t1_t2=(code,) * 3,
                    costs_id=event.plan.cost_snapshot_id,
                    valid_from=event.available_utc,
                    until=event.available_utc + timedelta(hours=1))
    estimate = lab.rz.Estimate(event.candidate.candidate_id, grant.calibration_id,
                               D(".61"), D(".60"), D(74))
    return lab, event, grant, estimate


def _a3_open(lab, event, grant):
    """Открытый стенд с часами на момент события: guard проходит, но плана нет."""
    b = lab.Bench(grant)
    b.now = event.available_utc
    b.health = replace(b.health, observed_at=b.now, profile_sha256=grant.profile_sha256)
    b.risk = lab.RiskAdapter(b, CostParams(), costs_id=grant.costs_id,
                             calibration_id=grant.calibration_id)
    return b, b.open()


def _a3_nothing_happened(lab, b, event, grant, sandbox):
    """Доказательство для невалидных данных: нет резерва, записанного
    сигнала и вызова исполнения."""
    snap = sandbox.snapshot()
    assert snap["orders"] == [] and snap["signals"] == []
    assert b.calls == []
    stamp = lab.rz.Stamp(event.candidate.symbol, event.available_utc,
                         grant.profile_sha256, grant.release, grant.generation)
    assert sandbox.rehearse_handoff(stamp, "no-plan").reason == "RZ_NO_RESERVE"
    assert sandbox.reconcile("no-plan", filled=D(1), protected=True).reason == "RZ_RECONCILE_DENIED"
    assert sandbox.snapshot()["signals"] == []


@pytest.mark.parametrize("kind", ["limit", "min_rr"])
@pytest.mark.parametrize("short", [False, True])
def test_a3_distorted_plan_rejected_before_reserve(kind, short):
    """A3: подмена NEXT_OPEN на LIMIT (другая цена и срок) и min_rr 3 против
    1,5 отклоняются в from_flow до резервирования — на обеих сторонах;
    стенд остаётся пустым: резерва, записанного сигнала и вызова
    исполнения нет."""
    lab, event, grant, estimate = _a3_ctx(short)
    if kind == "limit":
        distorted = replace(
            event, candidate=replace(event.candidate, plan=replace(
                event.plan, entry_kind=rz.Entry.LIMIT,
                limit_price=event.plan.reference_entry + (1 if short else -1),
                limit_deadline_utc=event.available_utc + timedelta(hours=1))))
    else:
        data = json.loads(event.payload)
        for d in (data["decision"], data["metadata"]["rz"]):
            d["plan"]["min_rr"] = "3"
        distorted = replace(event, payload=json.dumps(data))
    b, sandbox = _a3_open(lab, event, grant)
    with sandbox:
        with pytest.raises(ValueError, match="RZ_PLAN_MISMATCH"):
            lab.rz.from_flow(distorted, grant, estimate, CostParams())
        _a3_nothing_happened(lab, b, event, grant, sandbox)


def test_a3_metadata_copy_divergence_rejected():
    """A3: копия решения в metadata, разошедшаяся с самим решением, —
    недоказуемая привязка: RZ_UNBOUND_EVENT до резервирования, стенд
    пуст."""
    lab, event, grant, estimate = _a3_ctx(False)
    data = json.loads(event.payload)
    data["metadata"]["rz"]["plan"]["min_rr"] = "2"  # решение и кандидат согласованы
    broken = replace(event, payload=json.dumps(data))
    b, sandbox = _a3_open(lab, event, grant)
    with sandbox:
        with pytest.raises(ValueError, match="RZ_UNBOUND_EVENT"):
            lab.rz.from_flow(broken, grant, estimate, CostParams())
        _a3_nothing_happened(lab, b, event, grant, sandbox)


def test_a3_equivalent_decimal_and_utc_representations_accepted():
    """A3: эквивалентные представления Decimal («1.5» и 1.5) и UTC («Z» и
    «+00:00») не считаются расхождением — корректный план принимается."""
    lab, event, grant, estimate = _a3_ctx(False)
    data = json.loads(event.payload)
    frozen = dict(data["decision"]["plan"])
    frozen["min_rr"] = float(frozen["min_rr"])
    frozen["reference_entry"] = int(frozen["reference_entry"])
    frozen["earliest_open_utc"] = frozen["earliest_open_utc"].replace("Z", "+00:00")
    data["decision"]["plan"] = frozen
    data["metadata"]["rz"]["plan"] = frozen
    relaxed = replace(event, payload=json.dumps(data))
    plan = lab.rz.from_flow(relaxed, grant, estimate, CostParams())
    assert plan.candidate_id == event.candidate.candidate_id


def test_a3_consistent_limit_rejected_for_live_with_shadow_reason():
    """A3 (R1): LIMIT остаётся теневым — согласованный LIMIT (кандидат,
    решение, metadata и замороженный план) отклоняется уже в from_flow с
    RZ_SHADOW_LIMIT до риска и резерва.

    Изменение ожидания v0.6: раньше тест требовал принятия согласованного
    LIMIT в from_flow, но Plan не хранил тип заявки, и теневой LIMIT
    доходил до RZ_RESERVED (T3). Причина — ТЗ R1 III: путь LIMIT к
    резерву закрывается отклонением при конвертации для live; симуляция
    LIMIT в T1/T2 не отключена. Заменяющий контроль — сквозной
    test_a3_limit_end_to_end_never_reserved в tests/test_rz_r1.py."""
    lab, event, grant, estimate = _a3_ctx(False)
    limit_plan = replace(event.plan, entry_kind=rz.Entry.LIMIT,
                         limit_price=event.plan.reference_entry - 1,
                         limit_deadline_utc=event.available_utc + timedelta(hours=1))
    frozen = json.loads(rz.canonical_json(limit_plan))
    data = json.loads(event.payload)
    data["decision"]["plan"] = frozen
    data["metadata"]["rz"]["plan"] = frozen
    consistent = replace(event, payload=json.dumps(data),
                         candidate=replace(event.candidate, plan=limit_plan))
    with pytest.raises(ValueError, match="RZ_SHADOW_LIMIT"):
        lab.rz.from_flow(consistent, grant, estimate, CostParams())
