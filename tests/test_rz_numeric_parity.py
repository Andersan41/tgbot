"""T0B · test_rz_numeric_parity: раздел 4.2 — геометрия плана Decimal и
паритет с float64-ветвью, шаг 0.05, округление SL/TP, оценка тика."""
import importlib.util
import os
import sys
from decimal import Decimal as D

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
                                          or k.startswith(
                                              "market_structure."))]:
            del sys.modules[k]


rz = _load_rz_isolated()
Side = rz.Side


def geom_kw(E="100", B="99.7", s=1, A4="0.8", target="106",
            tick="0.1", sl_buf="0.05", floor_pct="0.01",
            min_stop="1", micro="0.006", max_stop="3", **extra):
    return dict(E=D(E), B=D(B), s=s, A4=D(A4), target=D(target),
                tick=D(tick), sl_buf_atr=D(sl_buf),
                range_atr_floor_pct=D(floor_pct),
                min_stop_atr=D(min_stop), micro_stop_pct=D(micro),
                max_stop_atr=D(max_stop), **extra)


def f64_of(kw):
    return {k: (float(v) if isinstance(v, D) else v) for k, v in kw.items()}


# ------------------------------------------------------------ примеры ТЗ


def test_plan_geometry_spec_example_long():
    g = rz.plan_geometry(**geom_kw())
    assert g.ok is True
    assert g.codes == ()
    assert g.sl == D("99.0")
    assert g.d == D("1.0")
    assert g.tp2 == D("106")
    assert g.gain == D("6")


def test_plan_geometry_floor_above_cap_refused():
    # A4=0.30: floor 1.0 > cap max_stop_atr*A4 = 0.90 -> RZ_SL_CAP
    g = rz.plan_geometry(**geom_kw(A4="0.30"))
    assert g.ok is False
    assert "RZ_SL_CAP" in g.codes


def test_plan_geometry_short_mirror():
    g = rz.plan_geometry(**geom_kw(B="100.3", s=-1, target="94"))
    assert g.ok is True
    assert g.sl == D("101.0")
    assert g.d == D("1.0")
    assert g.tp2 == D("94")


def test_plan_geometry_decimal_required():
    kw = geom_kw()
    kw["tick"] = 0.1                         # float вместо Decimal
    try:
        rz.plan_geometry(**kw)
        raise AssertionError("RZ_DECIMAL_REQUIRED не поднят")
    except ValueError as e:
        assert str(e) == "RZ_DECIMAL_REQUIRED"


def test_plan_geometry_no_target_and_bad_tp():
    g = rz.plan_geometry(**geom_kw(target="99"))
    assert g.ok is False
    assert "RZ_NO_TARGET" in g.codes
    # цель ближе одного тика к входу -> RZ_BAD_TP
    g2 = rz.plan_geometry(**geom_kw(target="100.01"))
    assert g2.ok is False
    assert "RZ_BAD_TP" in g2.codes


def test_plan_geometry_effective_cap():
    g = rz.plan_geometry(**geom_kw(use_cap=True, effective_cap=D("0.9")))
    assert g.ok is True
    assert g.gain == D("0.90")
    assert g.tp2 == D("100.9")
    f = rz.plan_geometry_f64(**f64_of(
        geom_kw(use_cap=True, effective_cap=D("0.9"))))
    assert f["ok"] is True
    assert f["tp2"] == float(g.tp2)


# ----------------------------------------------------------- шаг 0.05


def test_round_helpers_tick_005():
    # ТЗ §4.2: SL покупки вниз, продажи вверх; цель покупки вниз, продажи
    # вверх. Правило шага 4: число тиков, затем умножение на тик.
    assert rz.round_away_from_entry(D("99.97"), D("0.05"), 1) == D("99.95")
    assert rz.round_towards_entry(D("100.03"), D("0.05"), 1) == D("100.00")
    # SHORT (s=-1): всё вверх
    assert rz.round_away_from_entry(D("100.03"), D("0.05"), -1) == D("100.05")
    assert rz.round_towards_entry(D("99.97"), D("0.05"), -1) == D("100.00")
    # SL и TP покупки округляются вниз, точное на сетке не меняется
    assert rz.round_towards_entry(D("99.97"), D("0.05"), 1) == D("99.95")
    assert rz.round_away_from_entry(D("99.95"), D("0.05"), 1) == D("99.95")
    assert rz.round_towards_entry(D("100.05"), D("0.05"), 1) == D("100.05")


def test_plan_geometry_tick_005_sl_and_tp():
    # floor_d = max(0.17, 0.001*100=0.1, 1*0.83=0.83) = 0.83 -> 99.17
    # SL округляется от входа вниз до сетки 0.05 -> 99.15, d = 0.85
    kw = geom_kw(B="99.83", A4="0.83", target="106.03", tick="0.05",
                 floor_pct="0.001")
    g = rz.plan_geometry(**kw)
    assert g.ok is True
    assert g.floor_d == D("0.83")
    assert g.sl == D("99.15")
    assert g.d == D("0.85")
    assert g.d % D("0.05") == 0
    # цель к входу вниз до сетки 0.05 -> 106.00
    assert g.tp2 == D("106.00")
    assert g.tp2 % D("0.05") == 0
    f = rz.plan_geometry_f64(**f64_of(kw))
    assert f["ok"] is g.ok
    assert tuple(f["codes"]) == g.codes
    assert f["sl"] == float(g.sl)
    assert f["tp2"] == float(g.tp2)
    assert f["d"] == float(kw["E"]) - f["sl"]
    assert D(str(kw["E"])) - D(str(f["sl"])) == g.d


def test_rounding_away_can_breach_cap():
    # floor_d = max(0.001*100=0.1, 1*0.5=0.5) = 0.5 <= cap 1.3*0.5=0.65,
    # но округление SL вниз до сетки 0.3 даёт d=0.7 > 0.65 -> RZ_SL_CAP
    kw = geom_kw(A4="0.5", tick="0.3", B="99.5", target="102",
                 floor_pct="0.001", max_stop="1.3")
    g = rz.plan_geometry(**kw)
    assert g.ok is False
    assert "RZ_SL_CAP" in g.codes
    assert g.d == D("0.7")
    assert g.d > D("0.65")
    f = rz.plan_geometry_f64(**f64_of(kw))
    assert f["ok"] is False
    assert "RZ_SL_CAP" in f["codes"]


# ---------------------------------------------- паритет Decimal / float64


PARITY_CASES = [
    geom_kw(),
    geom_kw(A4="0.30"),
    geom_kw(B="100.3", s=-1, target="94"),
    geom_kw(B="99.83", A4="0.83", target="106.03", tick="0.05",
            floor_pct="0.001"),
    geom_kw(B="104.10", E="104.73", A4="0.45", target="107.9",
            tick="0.01"),
    geom_kw(E="51230.5", B="51260.0", s=-1, A4="38.4",
            target="51100", tick="0.1", sl_buf="0.05",
            floor_pct="0.01"),
    geom_kw(E="0.07962", B="0.07930", A4="0.00045", target="0.08200",
            tick="0.0001", floor_pct="0.0001"),
    geom_kw(E="7.1609", B="7.1500", A4="0.011", target="7.3000",
            tick="0.0001", floor_pct="0.001"),
    geom_kw(target="99"),
    geom_kw(target="100.01"),
    geom_kw(use_cap=True, effective_cap=D("0.9")),
    geom_kw(E="100", B="99.999", A4="0.8", target="100.001", tick="0.1"),
]


def test_decimal_vs_float64_parity():
    mismatches = []
    for i, kw in enumerate(PARITY_CASES):
        dec = rz.plan_geometry(**kw)
        flt = rz.plan_geometry_f64(**f64_of(kw))
        tick = kw["tick"]
        if dec.ok != flt["ok"]:
            mismatches.append((i, "ok", dec.ok, flt["ok"]))
        if tuple(dec.codes) != tuple(flt["codes"]):
            mismatches.append((i, "codes", dec.codes, flt["codes"]))
        for name, dv in (("sl", dec.sl), ("tp2", dec.tp2)):
            fv = flt[name]
            assert (dv is None) == (fv is None)
            if dv is not None:
                assert dv % tick == 0
                # Compare exact IEEE product of the integer tick count,
                # not a tolerance large enough to hide price drift.
                count = int(dv / tick)
                assert fv == count * float(tick)
                assert round(fv / float(tick)) == count
        assert flt["d"] == kw["s"] * (float(kw["E"]) - flt["sl"])
        assert dec.d == kw["s"] * (kw["E"] - dec.sl)
        # ID по округлённым ценам совпадает (нормализация до тика)
        def _norm(v):
            return str(v.quantize(tick)) if v is not None else "-"
        id_d = rz.record_id("parity", i, _norm(dec.sl), _norm(dec.tp2))
        id_f = rz.record_id("parity", i,
                            _norm(D(str(flt["sl"])))
                            if flt["sl"] is not None else "-",
                            _norm(D(str(flt["tp2"])))
                            if flt["tp2"] is not None else "-")
        if id_d != id_f:
            mismatches.append((i, "record_id", id_d, id_f))
    assert mismatches == []


def test_zone_entry_parity():
    for a, b, f, side in ((D("94"), D("106"), D("0.5"), Side.LONG),
                          (D("94"), D("106"), D("0.5"), Side.SHORT),
                          (D("0.07"), D("0.09"), D("0.6"), Side.LONG),
                          (D("0.07"), D("0.09"), D("0"), Side.SHORT)):
        dv = rz.zone_entry(a, b, f, side)
        fv = rz.zone_entry_f64(float(a), float(b), float(f), side)
        assert abs(D(str(fv)) - dv) < D("1e-9")
    # LONG: f=0 -> верх, f=1 -> низ
    assert rz.zone_entry(D("94"), D("106"), D("0"), Side.LONG) == D("106")
    assert rz.zone_entry(D("94"), D("106"), D("1"), Side.LONG) == D("94")
    # SHORT зеркально
    assert rz.zone_entry(D("94"), D("106"), D("0"), Side.SHORT) == D("94")


def test_eq_position_and_fib_grid_parity():
    for d4, u4, x in ((D("100"), D("110"), D("105")),
                      (D("0.07"), D("0.09"), D("0.08"))):
        dv = rz.eq_position(d4, u4, x)
        fv = rz.eq_position_f64(float(d4), float(u4), float(x))
        assert abs(D(str(fv)) - dv) < D("1e-9")
    for lo, hi, f in ((D("94"), D("106"), D("0.6")),
                      (D("0.07"), D("0.09"), D("0.705")),
                      (D("94"), D("106"), D("0.5"))):
        for side in (Side.LONG, Side.SHORT):
            dv = rz.fib_grid(lo, hi, f, "low", side)
            fv = rz.fib_grid_f64(float(lo), float(hi), float(f), "low",
                                 side)
            if dv is None or fv is None:
                assert dv is None and fv is None
            else:
                assert abs(D(str(fv)) - dv) < D("1e-9")


# ------------------------------------------------------------ оценка тика


def test_estimate_tick_min_delta():
    assert rz.estimate_tick_min_delta(
        [D("100.05"), D("100.10"), D("100.15")]) == D("0.05")
    # дубликаты не обнуляют минимум
    assert rz.estimate_tick_min_delta(
        [D("100.05"), D("100.05"), D("100.10")]) == D("0.05")
    # плоский ряд -> None (RZ_TICK_UNKNOWN)
    assert rz.estimate_tick_min_delta([D("100"), D("100")]) is None
    assert rz.estimate_tick_min_delta([]) is None
    # порядок входа не важен (уникальные сортируются)
    assert rz.estimate_tick_min_delta(
        [D("100.30"), D("100.05"), D("100.10")]) == D("0.05")
    # оценка не зависит от «будущих» значений: в прогреве их нет
    warm = [D("100.0"), D("100.5"), D("101.0")]
    assert rz.estimate_tick_min_delta(warm) == D("0.5")


def test_grid_consistent():
    assert rz.grid_consistent([D("100.05"), D("100.10")], D("0.05")) is True
    assert rz.grid_consistent([D("100.03"), D("100.10")],
                              D("0.05")) is False
    assert rz.grid_consistent([D("0"), D("100.10")], D("0.05")) is False
    assert rz.grid_consistent([D("-1")], D("0.05")) is False
    assert rz.grid_consistent([D("100.05")], D("0")) is False


# -------------------------------- B08: канонические ленты, Decimal эталон

def test_tape_parity_exact_statuses_values_prices_ids_and_tamper():
    """B08: сравнение лент — точное совпадение статусов, наличия значений
    (None отдельно), округлённых цен и ID; подмена одного события ловится
    и отвергает быстрый режим с возвратом к Decimal."""
    import scripts.inspect_range_zones as iz
    from market_structure.range_zones import record_id

    def rec(i, status, price):
        return {"event_id": record_id("ev", "tape", "BTC/USDT", str(i)),
                "status": status, "price": price}

    tape = [rec(1, "ACTIVE", "100.05"),
            rec(2, "BLOCKED", None),
            rec(3, "READY", "99.90")]
    assert iz.tape_diff(tape, list(tape)) == []
    ok = iz.parity_check(tape, list(tape))
    assert ok["match"] is True and ok["reference"] == "decimal"
    # подмена цены на один тик -> расхождение, быстрый режим отвергнут
    bad = [dict(x) for x in tape]
    bad[0]["price"] = "100.06"
    res = iz.parity_check(tape, bad)
    assert res["match"] is False
    assert res["reference"] == "decimal" and res["fallback"] == "decimal"
    # None против значения — различие наличия значения
    bad2 = [dict(x) for x in tape]
    bad2[1]["price"] = "0"
    assert iz.parity_check(tape, bad2)["match"] is False
    # разный статус и разный ID — тоже расхождение
    bad3 = [dict(x) for x in tape]
    bad3[2]["status"] = "READY "  # пробел не скрывается
    assert iz.parity_check(tape, bad3)["match"] is False
    bad4 = [dict(x) for x in tape]
    bad4[2]["event_id"] = "x" * 64
    assert iz.parity_check(tape, bad4)["match"] is False
    # нет полного float64-прохода всей ленты — паритет не заявляется
    ps = iz.parity_suite()
    assert ps["reference"] == "decimal"
    assert ps["float64_implemented"] is False
    assert ps["match"] is None
    # округлённые цены Decimal/float64: точное совпадение на контрольных
    # значениях и отказ быстрого режима на несовместимом тике
    assert rz.zone_entry_f64(100.0, 101.0, 0.25, rz.Side.LONG) == \
        float(rz.zone_entry(D("100"), D("101"), D("0.25"), rz.Side.LONG))
    assert rz.grid_consistent([D("100.05")], D("0.05")) is True
    for side, expected in ((rz.Side.LONG, "100.75"), (rz.Side.SHORT, "100.25")):
        dec = rz.zone_entry(D("100"), D("101"), D("0.25"), side)
        assert dec == D(expected) and dec % D("0.05") == 0
        assert rz.zone_entry_f64(100.0, 101.0, 0.25, side) == float(dec)
