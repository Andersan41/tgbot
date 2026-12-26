"""v0.6.2 R2 · test_rz_r2: независимые регрессии повторной приёмки R2.

Блок 1 (A1/A6): фактическое начало свипа — entry_idx, а для свипа с
proof — a0 proof-а (более поздний extreme_idx не подменяет начало);
равенство на открытии допустимо; рассогласование entry_idx и a0,
противоречивые/чужие proof-ы и выход за время цели или контакта
родителя — отказ; совместимость вызова без источника начала сохранена.
В WAIT_PARENT пригодность кандидата (включая геометрию края с текущим
баром b без записи b в историю) проверяется ДО мутаций состояния,
цикла и consumed_targets: невалидный кандидат не потребляет цель,
исправленный повтор на той же цели проходит, валидная альтернатива в
той же подаче выбирается. Проверяются оба направления.
"""
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D
import json
from types import SimpleNamespace

import pytest

import test_rz_astra_v06 as v
import test_rz_ranges as q
import test_rz_r1 as s


# --------------------------------------------------------------- 1 · A1 · старт и proof


def _a1_engine(anchor_event="sweep_after_test"):
    e = q.engine(replace(q.CFG, anchor_event=anchor_event,
                         anchor_confirm="on_bos"))
    e.on_bar(q.bar(7, 101, 107, 93, 105), atr_prev=D(2))
    q._hist(e, range(8, 10), h=108, c=107)
    return e


def _a1_sweep(**kw):
    base = dict(entry_idx=None, seg_high=D(110), seg_high_idx=10)
    base.update(kw)
    return q._sweep_ep(**base)


def _a1_submit(e, cutoff, *, ep=None, proof=None):
    return e.on_bos(q._B10, "up", D(108), "tgt1",
                    (q._fvg_ep(), ep if ep is not None else _a1_sweep()),
                    atr_prev=D(2), sweep_proof=proof, anchor_cutoff=cutoff,
                    edge_contacts=(q._ec("low", "L7", 7, 93),
                                   q._ec("high", "H10", 10, 110)))


@pytest.mark.parametrize("cutoff,allowed", [(6, True), (7, False), (8, False)])
def test_r2_a1_proof_a0_is_actual_start(cutoff, allowed):
    """R2 A1: при entry_idx=None начало свипа задаёт a0 proof-а (6), а не
    более поздний extreme_idx=7: равенство на открытии 6 допустимо,
    открытие 7/8 (начало раньше цели) — отказ без ANCHOR/ACTIVE."""
    e = _a1_engine()
    evs = _a1_submit(e, q._slot(cutoff), proof=q._sp(a0=6))
    assert any(x.kind == "ANCHOR" for x in evs) == allowed
    assert (e.state == q.rz.RangeState.ACTIVE) == allowed


def test_r2_a1_start_conflict_and_legacy_compat():
    """R2 A1: без proof и entry_idx — прежняя совместимость (начало =
    extreme_idx 7); known entry_idx=6 без proof — начало 6; совпадающие
    entry_idx=6 и a0=6 — допуск; рассогласование entry_idx=7 против
    a0=6 и противоречивые proof-ы (a0=6 и a0=7) — отказ; чужой ID
    эпизод не датирует."""
    # Совместимость старого вызова (расширенный режим, источника начала
    # нет: ни entry_idx, ни proof) → extreme_idx=7.
    e = _a1_engine("sweep_or_fvg")
    evs = _a1_submit(e, q._slot(7))
    assert any(x.kind == "ANCHOR" for x in evs)
    assert e.state is q.rz.RangeState.ACTIVE
    # entry_idx=6 без proof: cutoff 7 поздно, cutoff 6 — равенство.
    e2 = _a1_engine("sweep_or_fvg")
    evs = _a1_submit(e2, q._slot(7), ep=_a1_sweep(entry_idx=6))
    assert not any(x.kind == "ANCHOR" for x in evs)
    assert e2.state is not q.rz.RangeState.ACTIVE
    e3 = _a1_engine("sweep_or_fvg")
    evs = _a1_submit(e3, q._slot(6), ep=_a1_sweep(entry_idx=6))
    assert any(x.kind == "ANCHOR" for x in evs)
    # Согласованные entry_idx=6 и a0=6.
    e4 = _a1_engine()
    evs = _a1_submit(e4, q._slot(6), ep=_a1_sweep(entry_idx=6),
                     proof=q._sp(a0=6))
    assert any(x.kind == "ANCHOR" for x in evs)
    # Рассогласование entry_idx=7 и a0=6 — отказ даже при cutoff=6,
    # который пропустил бы каждый из них по отдельности.
    e5 = _a1_engine()
    evs = _a1_submit(e5, q._slot(6), ep=_a1_sweep(entry_idx=7),
                     proof=q._sp(a0=6))
    assert not any(x.kind == "ANCHOR" for x in evs)
    assert e5.state is not q.rz.RangeState.ACTIVE
    # Противоречивые доказательства одного свипа: a0=6 и a0=7.
    e6 = _a1_engine()
    evs = _a1_submit(e6, q._slot(6),
                     proof=(q._sp(a0=6), q._sp(a0=7)))
    assert not any(x.kind == "ANCHOR" for x in evs)
    # Чужой ID proof-а эпизод не датирует (в расширенном режиме):
    # start остаётся extreme_idx=7, cutoff 7 по-прежнему допустим.
    ext = _a1_engine("sweep_or_fvg")
    evs = ext.on_bos(q._B10, "up", D(108), "tgt1",
                     (q._fvg_ep(), _a1_sweep()), atr_prev=D(2),
                     sweep_proof=q._sp(sweep_id="sX", a0=6),
                     anchor_cutoff=q._slot(7),
                     edge_contacts=(q._ec("low", "L7", 7, 93),
                                    q._ec("high", "H10", 10, 110)))
    assert any(x.kind == "ANCHOR" for x in evs)


def test_r2_a1_journal_keeps_valid_winner_proof_order_independent():
    """R2 A1/A4: при перестановке proof-ов (валидный + чужой) победитель
    и журнальный proof детерминированы; в журнал попадает только факт,
    выдержавший ограничения победителя (ID/T/цепочка/cutoff)."""
    good = q._sp(a0=6)
    foreign = q._sp(sweep_id="sX", a0=6)
    for order in ((good, foreign), (foreign, good)):
        e = _a1_engine()
        evs = _a1_submit(e, q._slot(6), proof=order)
        assert any(x.kind == "ANCHOR" for x in evs)
        assert e._sweep_proof == good
        assert e.state is q.rz.RangeState.ACTIVE


# --------------------------------------------------------------- 1 · WAIT_PARENT · атомарность


def _r2_engine():
    return s._wait_parent_engine(replace(q.CFG, dr_break_mode="reclaim_window"))


def _r2_state(e):
    return (e.state, e.range_id, e.version, e.cause_id, e.parent_snapshot,
            e._cycle_count, e._cycle_dir, frozenset(e._consumed_targets))


def _r2_submit(e, *eps):
    return e.on_bos(q.bar(26, 91, 92.5, 90, 91), "down", D(92),
                    "new-target", eps, atr_prev=D(2),
                    anchor_cutoff=q._slot(22))


def _r2_ep(**kw):
    base = dict(t=25, extreme_idx=24, extreme_price=D(93), kind="sweep",
                entry_idx=24, fill=D(".3"), object_id="w",
                seg_low=D(90), seg_low_idx=26)
    base.update(kw)
    return q.rz.AnchorEpisode(**base)


@pytest.mark.parametrize("bad", [
    {"entry_idx": 23},            # открытие 23 раньше контакта родителя 24
    {"seg_low_idx": 23},          # индекс края вне участка [24..26]
    {"seg_low": D(91)},           # край выше минимума текущего бара b (90)
])
def test_r2_recovery_rejects_before_mutation_and_retry(bad):
    """R2 A1/A6: единственный невалидный кандидат в WAIT_PARENT не
    меняет состояние/цикл/consumed_targets и не пишет бар b в историю;
    исправленный повтор на той же цели проходит."""
    e = _r2_engine()
    before = _r2_state(e)
    good = _r2_ep()
    assert _r2_submit(e, replace(good, **bad)) == []
    assert _r2_state(e) == before
    assert "new-target" not in e._consumed_targets
    assert 26 not in e._bars            # бар b не записан при отказе
    evs = _r2_submit(e, good)
    assert any(x.kind in ("WAIT_PIVOT", "ANCHOR") for x in evs)
    assert "new-target" in e._consumed_targets


def test_r2_recovery_valid_alternative_same_submission():
    """R2: валидная альтернатива в той же подаче рядом с невалидным
    кандидатом выбирается; отказ по невалидному не блокирует выбор."""
    e = _r2_engine()
    good = _r2_ep()
    bad = replace(good, object_id="bad", entry_idx=23)
    evs = _r2_submit(e, bad, good)
    assert any(x.kind in ("WAIT_PIVOT", "ANCHOR") for x in evs)
    assert "new-target" in e._consumed_targets
    assert e.anchor_ref_ts == q._slot(24)


@pytest.mark.parametrize("bad", [
    {"entry_idx": 23},
    {"seg_high_idx": 23},
    {"seg_high": D("116")},       # заниженный верх: H текущего бара 117.5
])
def test_r2_recovery_mirror_long_direction(bad):
    """R2 (зеркало, LONG/H4 вверх): то же правило начала и геометрии
    края с текущим баром b, без мутаций при отказе и с повтором."""
    up = q.bar(26, "114", "117.5", "113.5", "117", tf=q.rz.TF.H4)
    good = q.rz.AnchorEpisode(t=25, extreme_idx=24,
                              extreme_price=D("101"), kind="sweep",
                              entry_idx=24, fill=D(".5"), object_id="u",
                              seg_high=D("117.5"), seg_high_idx=26)
    e = q._wait_parent_h4_up()
    assert q._contact(e, q._CONTACT_B1, price="96") is True
    rid = e.range_id
    before = (e.state, e.range_id, e.version, e.cause_id,
              e.parent_snapshot, frozenset(e._consumed_targets))
    evs = e.on_bos(up, "up", D("116"), "tgt2",
                   (replace(good, **bad),), atr_prev=D(2))
    assert evs == []
    assert (e.state, e.range_id, e.version, e.cause_id,
            e.parent_snapshot, frozenset(e._consumed_targets)) == before
    assert 26 not in e._bars
    evs2 = e.on_bos(up, "up", D("116"), "tgt2", (good,), atr_prev=D(2))
    assert any(x.kind in ("WAIT_PIVOT", "ANCHOR") for x in evs2)
    assert "tgt2" in e._consumed_targets and e.range_id != rid


# --------------------------------------------------------------- 2 · A4 · sweep_or_fvg


def test_r2_a4_extended_proofs_for_each_sweep_unit():
    """R2 A4: в расширенном режиме _Frame._proofs выдаёт собственное
    доказательство КАЖДОГО подходящего свипа (автономные свипы без FVG
    сохраняют k=r=-1 и собственный ID), а не только первого по порядку."""
    cfg = replace(q.CFG, anchor_event="sweep_or_fvg")
    flow, _, _, _ = v.tape(cfg, v._STRENGTH_ROWS, False, 31)
    frame = flow.frame(v.TF)
    b = next(x for x in frame.bars if x.idx == frame.r.bos_idx)
    eps, proofs, _ = frame._proofs(
        b, SimpleNamespace(key="tgt", known=q._slot(0, v.TF)),
        q.rz.Side.LONG)
    sweeps = [e for e in eps if e.kind == "sweep"]
    assert {e.t for e in sweeps} == {21, 25}
    assert {(pr.t, pr.sweep_id) for pr in proofs} == {
        (e.t, e.object_id) for e in sweeps}
    assert all(pr.a0 == pr.t and pr.k == -1 and pr.r == -1 for pr in proofs)


@pytest.mark.parametrize("short", [False, True])
@pytest.mark.parametrize("selector", ["last", "extreme", "strongest_first"])
@pytest.mark.parametrize("recover", [False, True])
def test_r2_a4_extended_selector_and_journal(short, selector, recover):
    """R2 A4: в обычном потоке и при восстановлении WAIT_PARENT в
    расширенном режиме все три селектора выбирают своего победителя
    (last — поздний возврат 32, extreme/strongest_first — глубокий 28),
    журнал BOS несёт proof именно победителя, оба направления."""
    cfg = replace(q.CFG, anchor_event="sweep_or_fvg",
                  test_selector=selector, impulse_window=2)
    rows = {i + 7: x for i, x in v._STRENGTH_ROWS.items()}
    f, _, _, _ = v.tape(cfg, rows, short, 22)
    if recover:
        frame = f.frame(v.TF)
        frame.r = q._wait_parent_h4(cfg)
        assert frame.r.note_parent_contact(
            at_utc=q._slot(22, v.TF), price=D(94),
            parent_low=D(90), parent_high=D(100))
    for i in range(22, 38):
        o, h, l, c = rows.get(i, v.DEFAULT_ROW)
        if short:
            o, h, l, c = 220 - o, 220 - l, 220 - h, 220 - c
        for j in range(16):
            t = q._slot(i, v.TF) + timedelta(minutes=15 * j)
            values = (o, h, l, c) if j == 0 else (c, c, c, c)
            f.on_slot(t + timedelta(minutes=15),
                      q.rz.Slot15(t, *map(D, values), D(10)))
    bos, = [e.as_dict()["details"] for e in f.events if e.kind == "bos"]
    r = f.frame(v.TF).r
    sweeps = {ep["t"]: ep for ep in bos["episodes"] if ep["kind"] == "sweep"}
    assert D(sweeps[28]["strength"]) > D(sweeps[32]["strength"]) > 0
    winner = 32 if selector == "last" else 28
    assert r.state == q.rz.RangeState.ACTIVE
    assert r.anchor_ref_ts == q._slot(winner, v.TF)
    assert bos["sweep"] and bos["sweep"]["sweep_id"] == sweeps[winner]["object_id"]


def test_r2_a4_fvg_or_no_anchor_gets_no_foreign_proof():
    """R2 A4: при выборе FVG-опоры и при отсутствии опоры журнальный
    proof не присваивается (свип не датирует FVG и no_anchor)."""
    ext = replace(q.CFG, anchor_event="sweep_or_fvg",
                  anchor_confirm="on_bos", test_selector="last")
    # FVG-эпизод позднее свипа (t=9 > t=8) — селектор last берёт FVG.
    fvg9 = replace(q._fvg_ep(), t=9, extreme_idx=8, extreme_price=D("96"),
                   entry_idx=8, confirm_idx=7)
    e = q.engine(ext)
    e.on_bar(q.bar(7, 101, 107, 93, 105))
    q._hist(e, range(8, 10), h=108, c=107)
    evs = q._bos(e, eps=(q._sweep_ep(), fvg9), sweep_proof=q._sp(a0=6),
                 contacts=(q._ec("low", "L7", 7, 93),
                           q._ec("high", "H10", 10, 110)))
    assert any(x.kind == "ANCHOR" and x.detail == "fvg" for x in evs)
    assert e._sweep_proof is None
    # Нет валидной опоры (будущий эпизод) — proof не присвоен.
    e2 = q.engine(ext)
    e2.on_bar(q.bar(7, 101, 107, 93, 105))
    q._hist(e2, range(8, 10), h=108, c=107)
    evs2 = q._bos(e2, eps=(replace(q._fvg_ep(), t=11),),
                  sweep_proof=q._sp(a0=6))
    assert any("no_anchor" in (x.detail or "") for x in evs2)
    assert e2._sweep_proof is None


def test_r2_a4_winner_proof_order_independent():
    """R2 A4: при перестановке набора proof-ов (два валидных свипа)
    победитель и журнальный proof не зависят от порядка подачи."""
    fvg = q._fvg_ep()
    deep = q._sweep_ep(t=8, extreme_idx=7, extreme_price=D("91"),
                       object_id="sDeep", strength=D("5"))
    shallow = q._sweep_ep(t=9, extreme_idx=8, extreme_price=D("93"),
                          object_id="sShallow", strength=D("2"))
    p_deep = q._sp(sweep_id="sDeep", t=8)
    p_shallow = q._sp(sweep_id="sShallow", t=9)
    ext = replace(q.CFG, anchor_event="sweep_or_fvg", test_selector="last")
    for order in ((p_deep, p_shallow), (p_shallow, p_deep)):
        e = q.engine(ext)
        q._hist(e, range(5, 10))
        evs = q._bos(e, eps=(fvg, deep, shallow), sweep_proof=order)
        assert any(x.kind == "ANCHOR" for x in evs)
        assert e.anchor_ref_ts == q._slot(8)
        assert e._sweep_proof == p_shallow


# --------------------------------------------------------------- 3 · A2 · ветка и midpoint


@pytest.mark.parametrize("short", [False, True])
@pytest.mark.parametrize("branch", [None, "", "  ", "trend", "unknown/x",
                                    "counter/fib_only"])
def test_r2_a2_branch_forms_recover_or_reject(short, branch, tmp_path):
    """R2 A2: отсутствующая, пустая, нераспознанная или противоречащая
    источнику ветка при midpoint=None не снимает фильтр: при применимом
    источнике правила и midpoint восстанавливаются (T2 = T1, EMERGENCY),
    иначе — диагностируемый отказ без исполнения."""
    tr, event, b, eq = s._a2_mid_event(short)
    costs = tr.CostParams(fee_rate=.0006)
    direct = v._resolve(v._a2_op(event, b), [b], costs)
    assert direct["reason"] == "EMERGENCY"

    def change(store, record):
        record.update(branch=branch, midpoint=None)

    row = s._a2_resolve(tr, event, b, eq, costs, short, tmp_path, change)
    if row["status"] == "REJECTED":
        assert row["reason"] and row["fill"] is None and row["net_r"] is None
    else:
        assert row["reason"] == direct["reason"]
        assert D(row["net_r"]) == direct["net_r"]


@pytest.mark.parametrize("branch", [None, "", "trend", "unknown/x"])
def test_r2_a2_unknown_branch_without_source_requires_midpoint(branch, tmp_path):
    """R2 A2: произвольная/пустая/неизвестная строка без проверяемого
    источника не делает запись «не trend» — правило середины требуется,
    без midpoint возвращается REJECTED RZ_MISSING_MID без исполнения."""
    tr, event, b, eq = s._a2_mid_event(False)
    costs = tr.CostParams(fee_rate=.0006)

    def change(store, record):
        record.update(branch=branch, midpoint=None)
        store.db.execute("DELETE FROM rz_events")

    row = s._a2_resolve(tr, event, b, eq, costs, False, tmp_path, change)
    assert (row["status"], row["reason"]) == ("REJECTED", "RZ_MISSING_MID")
    assert row["fill"] is None and row["net_r"] is None


@pytest.mark.parametrize("short", [False, True])
def test_r2_a2_valid_counter_branch_not_trend(short, tmp_path):
    """R2 A2: корректная counter-ветка (согласованная с источником,
    midpoint=None по построению) не превращается в trend: правило
    середины не требуется, запись исполняется, а не отклоняется
    RZ_MISSING_MID."""
    tr, event, b, eq = s._a2_mid_event(short)
    costs = tr.CostParams(fee_rate=.0006)

    def change(store, record):
        record.update(branch="counter/fib_only", midpoint=None)
        qrow = store.db.execute(
            "SELECT payload FROM rz_events WHERE json_extract(payload,"
            "'$.kind')='candidate' LIMIT 1").fetchone()
        ev = json.loads(qrow[0])
        ev["decision"]["branch"] = "counter/fib_only"
        ev["metadata"]["rz"]["branch"] = "counter/fib_only"
        store.db.execute("UPDATE rz_events SET payload=? WHERE payload=?",
                         (v.journal.dump(ev), qrow[0]))

    row = s._a2_resolve(tr, event, b, eq, costs, short, tmp_path, change)
    assert row["status"] == "RESOLVED" and row["reason"] == "TP2"
    assert row["fill"] is not None and row["net_r"] is not None


@pytest.mark.parametrize("case", ["symbol", "side", "plan", "version", "profile"])
def test_r2_a2_inapplicable_source_not_used(case, tmp_path):
    """R2 A2: проверяемый источник применяется только при совпадении
    идентичности кандидата, профиля, инструмента, стороны, версии и
    плана: испорченный источник не восстанавливает правила, ветка
    остаётся недоказанной → REJECTED RZ_MISSING_MID без исполнения."""
    tr, event, b, eq = s._a2_mid_event(False)
    costs = tr.CostParams(fee_rate=.0006)

    def change(store, record):
        record.update(branch=None, midpoint=None)
        qrow = store.db.execute(
            "SELECT payload, config_hash FROM rz_events WHERE json_extract("
            "payload,'$.kind')='candidate' LIMIT 1").fetchone()
        ev = json.loads(qrow[0])
        if case == "symbol":
            ev["symbol"] = ev["decision"]["symbol"] = "OTHER/USDT"
            store.db.execute("UPDATE rz_events SET payload=? WHERE payload=?",
                             (v.journal.dump(ev), qrow[0]))
        elif case == "side":
            other = "SHORT" if ev["side"] == "LONG" else "LONG"
            ev["side"] = ev["decision"]["side"] = other
            store.db.execute("UPDATE rz_events SET payload=? WHERE payload=?",
                             (v.journal.dump(ev), qrow[0]))
        elif case == "plan":
            ev["decision"]["plan"]["sl"] = "1"
            store.db.execute("UPDATE rz_events SET payload=? WHERE payload=?",
                             (v.journal.dump(ev), qrow[0]))
        elif case == "version":
            ev["decision"]["schema"] = 2
            store.db.execute("UPDATE rz_events SET payload=? WHERE payload=?",
                             (v.journal.dump(ev), qrow[0]))
        else:  # profile: config_hash строки события не совпадает
            store.db.execute("UPDATE rz_events SET config_hash=? WHERE config_hash=?",
                             ("other-profile", qrow[1]))

    row = s._a2_resolve(tr, event, b, eq, costs, False, tmp_path, change)
    assert (row["status"], row["reason"]) == ("REJECTED", "RZ_MISSING_MID")
    assert row["fill"] is None and row["net_r"] is None


# --------------------------------------------------------------- 4 · A2 · совместимость v0.5


@pytest.mark.parametrize("short", [False, True])
@pytest.mark.parametrize("legacy", [False, True])
def test_r2_a2_same_event_replay_before_and_after_resolution(short, legacy, tmp_path):
    """R2 A2: повторная доставка неизменённого события — до и после
    разрешения — не останавливает очередь; старый payload v0.5 (без
    scenario/branch) совместим при совпадении исходных фактов: одна
    запись, один исход, без дублей; ранее записанный исход и ноги
    сохраняются."""
    from scripts.compare_rz_shadow import shadow
    event = v._a2_event(short)
    profile = v.profile(event)
    store = v.journal.AuditStore(tmp_path)
    try:
        store.append(event.as_dict(), profile)
        ref, payload, _ = store.pending()[0]
        if legacy:
            old = json.loads(payload)
            old.pop("scenario", None)
            old.pop("branch", None)
            store.db.execute("UPDATE rz_plans SET payload=? WHERE plan_ref=?",
                             (v.journal.dump(old), ref))
            store.db.commit()
    finally:
        store.close()
    store = v.journal.AuditStore(tmp_path)
    try:
        worker = shadow.ShadowWorker(profile)
        worker.observe(b"ICT", event)
        worker.drain(store)
        assert not worker.halted and not worker.counts["storage_error"]
        assert len(store.pending()) == 1 and store.pending()[0][0] == ref
        for t in ("rz_events", "rz_plans", "rz_outcomes"):
            assert store.db.execute("SELECT COUNT(*) FROM " + t).fetchone()[0] == 1
        bar = v.future_bar(event)
        (row,) = shadow.resolve_pending(store, {bar.symbol: (bar,)},
                                        as_of=bar.open_ts + timedelta(minutes=15),
                                        costs=v.CostParams())
        assert row["status"] == "RESOLVED"
    finally:
        store.close()
    store = v.journal.AuditStore(tmp_path)
    try:
        outcome = store.db.execute(
            "SELECT status,payload FROM rz_outcomes WHERE plan_ref=?",
            (ref,)).fetchone()
        legs = store.db.execute("SELECT COUNT(*) FROM rz_legs").fetchone()[0]
        worker = shadow.ShadowWorker(profile)
        worker.observe(b"ICT", event)
        worker.drain(store)
        assert not worker.halted and not worker.counts["storage_error"]
        assert store.db.execute(
            "SELECT status,payload FROM rz_outcomes WHERE plan_ref=?",
            (ref,)).fetchone() == outcome
        assert store.db.execute("SELECT COUNT(*) FROM rz_legs").fetchone()[0] == legs
        assert store.pending() == []
        for t in ("rz_events", "rz_plans", "rz_outcomes"):
            assert store.db.execute("SELECT COUNT(*) FROM " + t).fetchone()[0] == 1
    finally:
        store.close()


@pytest.mark.parametrize("short", [False, True])
def test_r2_a2_real_plan_change_still_conflicts(short, tmp_path):
    """R2 A2: действительное изменение плана в повторно доставленном
    событии — по-прежнему RZ_KEY_CONFLICT и остановка очереди; общий
    _put не ослаблен."""
    from scripts.compare_rz_shadow import shadow
    event = v._a2_event(short)
    profile = v.profile(event)
    store = v.journal.AuditStore(tmp_path)
    try:
        store.append(event.as_dict(), profile)
    finally:
        store.close()
    data = event.as_dict()
    data["decision"]["plan"]["sl"] = "1"
    data["metadata"]["rz"]["plan"]["sl"] = "1"
    changed = replace(event, payload=json.dumps(data),
                      candidate=replace(event.candidate,
                                        plan=replace(event.candidate.plan,
                                                     sl=D("1"))))
    store = v.journal.AuditStore(tmp_path)
    try:
        worker = shadow.ShadowWorker(profile)
        worker.observe(b"ICT", changed)
        worker.drain(store)
        assert worker.halted and worker.counts["storage_error"] == 1
    finally:
        store.close()
