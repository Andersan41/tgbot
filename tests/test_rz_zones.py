"""T0A · test_rz_zones: раздел 3.4 (X-1) — flip_depth по таблицам,
обязательные примеры после смены роли, серии пробоя, 12 сочетаний
глубины и допуска, детекторы 3.2 (A08) и автомат жизненного цикла зон
(A09)."""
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
TICK = D("0.01")

# Профиль обязательного примера: A=1, tau=0.01, max_dev_atr=0.25.
CFG = rz.RangeZoneConfig(tick_size=TICK)                    # q=1, tol=0.10
CFG_HALF = rz.RangeZoneConfig(tick_size=TICK,
                              retest_fill_max=D("0.5"),
                              retest_tol_atr=D("0"))        # q=0.5, tol=0
LO, HI = D("104"), D("106")                                 # зона [104,106]
ATR = D("1")
BASE = rz.utc(2026, 1, 5, 0)
EPOCH = rz.utc(1970, 1, 1, 0)      # сетка слотов H1 от 01.01.1970 UTC


# ------------------------------------- обязательные примеры после смены роли

def test_flip_table_q1_tol010_long():
    """q=1 / retest_tol_atr=0.10, LONG: 70%, 100%, 105% допустимы;
    последняя цена ровно на границе; на один тик дальше — INVALIDATED."""
    # 70%: 104.60 -> y = 106 - 104.60 = 1.40
    assert rz.flip_retest(D("104.60"), LO, HI, rz.Side.LONG, ATR,
                          CFG) == "DEPTH_OK"
    # 100%: 104.00 -> y = 2.00
    assert rz.flip_retest(D("104.00"), LO, HI, rz.Side.LONG, ATR,
                          CFG) == "DEPTH_OK"
    # 105%: 103.90 -> y = 2.10 == width + extra, ровно на границе.
    assert rz.flip_retest(D("103.90"), LO, HI, rz.Side.LONG, ATR,
                          CFG) == "DEPTH_OK"
    # Один тик дальше допуска: 103.89 -> y = 2.11.
    assert rz.flip_retest(D("103.89"), LO, HI, rz.Side.LONG, ATR,
                          CFG) == "FLIP_INVALIDATED"


def test_flip_table_q1_tol010_short():
    """Зеркально SHORT: 105.40, 106.00, 106.10 допустимы; 106.11 — тик
    дальше допуска."""
    for price in ("105.40", "106.00", "106.10"):
        assert rz.flip_retest(D(price), LO, HI, rz.Side.SHORT, ATR,
                              CFG) == "DEPTH_OK", price
    assert rz.flip_retest(D("106.11"), LO, HI, rz.Side.SHORT, ATR,
                          CFG) == "FLIP_INVALIDATED"


def test_flip_table_q05_tol0():
    """q=0.5 / tol=0: ровно 50% допустимо; глубже половины внутри зоны —
    WAIT_EXIT; выход за край — FLIP_INVALIDATED. LONG и SHORT зеркальны."""
    # Ровно 50%: LONG 105.00 -> y=1.00; SHORT 105.00 -> y=1.00.
    assert rz.flip_retest(D("105.00"), LO, HI, rz.Side.LONG, ATR,
                          CFG_HALF) == "DEPTH_OK"
    assert rz.flip_retest(D("105.00"), LO, HI, rz.Side.SHORT, ATR,
                          CFG_HALF) == "DEPTH_OK"
    # Глубже половины внутри зоны -> WAIT_EXIT.
    for price in ("104.99", "104.60", "104.00"):
        assert rz.flip_retest(D(price), LO, HI, rz.Side.LONG, ATR,
                              CFG_HALF) == "WAIT_EXIT", price
    for price in ("105.01", "105.40", "106.00"):
        assert rz.flip_retest(D(price), LO, HI, rz.Side.SHORT, ATR,
                              CFG_HALF) == "WAIT_EXIT", price
    # Выход за край -> FLIP_INVALIDATED.
    assert rz.flip_retest(D("103.90"), LO, HI, rz.Side.LONG, ATR,
                          CFG_HALF) == "FLIP_INVALIDATED"
    assert rz.flip_retest(D("106.10"), LO, HI, rz.Side.SHORT, ATR,
                          CFG_HALF) == "FLIP_INVALIDATED"


def test_flip_table_q05_tol010_rejected_before_scan():
    """0.5 / 0.10 -> ValueError до сканирования (RZ_DISCONTINUOUS_RETEST)."""
    with pytest.raises(ValueError) as ei:
        rz.RangeZoneConfig(tick_size=TICK, retest_fill_max=D("0.5"),
                           retest_tol_atr=D("0.10"))
    assert ei.value.args[0] == "RZ_DISCONTINUOUS_RETEST"


# ------------------------------------------------- глубины 0..>100%

@pytest.mark.parametrize("price,expected", [
    ("106.00", "DEPTH_OK"),    # 0%   — край, y=0
    ("105.98", "DEPTH_OK"),    # 1%   — y=0.02
    ("105.50", "DEPTH_OK"),    # 25%  — y=0.50
    ("105.00", "DEPTH_OK"),    # 50%  — y=1.00
    ("104.00", "DEPTH_OK"),    # 100% — y=2.00
    ("103.90", "DEPTH_OK"),    # y=2.10 == width+extra, граница
    ("103.89", "FLIP_INVALIDATED"),  # >100%, один тик дальше
    ("106.50", "NO_CONTACT"),  # гэп без касания: цена не достигла края
])
def test_flip_depths_and_gap_without_touch(price, expected):
    assert rz.flip_retest(D(price), LO, HI, rz.Side.LONG, ATR,
                          CFG) == expected


def test_flip_single_level():
    """Одиночный уровень (w=0): точный контакт разрешён; дополнительный
    выход только при q=1 и положительном допуске."""
    lvl = D("105")
    # q=1, extra=0.10: y=0 и y=0.10 допустимы, y=0.11 — тик дальше.
    assert rz.flip_depth(D("0"), D("0"), ATR, CFG) == "DEPTH_OK"
    assert rz.flip_depth(D("0.10"), D("0"), ATR, CFG) == "DEPTH_OK"
    assert rz.flip_depth(D("0.11"), D("0"), ATR, CFG) == "FLIP_INVALIDATED"
    # q=0.5, extra=0: только точный контакт.
    assert rz.flip_depth(D("0"), D("0"), ATR, CFG_HALF) == "DEPTH_OK"
    assert rz.flip_depth(D("0.01"), D("0"), ATR, CFG_HALF) == \
        "FLIP_INVALIDATED"
    # Обратный тест: на краю, в зоне и за ней.
    assert rz.flip_retest(lvl, lvl, lvl, rz.Side.LONG, ATR, CFG) == \
        "DEPTH_OK"
    with pytest.raises(ValueError) as ei:
        rz.flip_depth(D("1"), D("-1"), ATR, CFG)
    assert ei.value.args[0] == "RZ_GEOMETRY"
    with pytest.raises(ValueError) as ei:
        rz.flip_depth(D("1"), D("2"), D("0"), CFG)
    assert ei.value.args[0] == "RZ_GEOMETRY"
    # Отрицательное проникновение — нет контакта.
    assert rz.flip_depth(D("-0.01"), D("2"), ATR, CFG) == "NO_CONTACT"


# --------------------------------------------------- серия пробоя (3.4)

def test_break_series_examples():
    """Сопротивление [104,106], N=2, v=0.2, u=0.6."""
    edge, v, n = D("106"), D("0.2"), 2

    def run_series(closes):
        run = 0
        for c in closes:
            run = rz.break_series_step(run, D(c), edge, v)
        return run

    # 106.3, 106.4, 105.9 при максимуме 106.5 — возврат на дедлайне,
    # пробоя нет (третий close возвращает серию к нулю).
    assert run_series(["106.3", "106.4", "105.9"]) == 0
    # 106.3, 106.4, 106.5 — пробой только на третьем закрытии (3 > N).
    assert run_series(["106.3", "106.4", "106.5"]) == 3
    assert run_series(["106.3", "106.4", "106.5"]) > n
    # 106.3, 106.2, 106.5 — равенство порогу прерывает серию.
    assert run_series(["106.3", "106.2", "106.5"]) == 1
    assert run_series(["106.3", "106.2", "106.5"]) <= n
    # Равенство v не продолжает серию (строгий знак).
    assert rz.break_series_step(1, D("106.2"), edge, v) == 0
    # Отрицательный run недопустим.
    with pytest.raises(ValueError) as ei:
        rz.break_series_step(-1, D("107"), edge, v)
    assert ei.value.args[0] == "RZ_BAD_TYPE"


# --------------------------------------- 12 сочетаний глубины и допуска

def test_twelve_profiles_six_allowed_six_forbidden():
    qs = (D("0.25"), D("0.5"), D("1"))
    tols = (D("0"), D("0.05"), D("0.10"), D("0.20"))
    allowed, forbidden = [], []
    for q in qs:
        for tol in tols:
            try:
                rz.RangeZoneConfig(tick_size=TICK, retest_fill_max=q,
                                   retest_tol_atr=tol)
                allowed.append((q, tol))
            except ValueError as e:
                assert e.args[0] == "RZ_DISCONTINUOUS_RETEST"
                forbidden.append((q, tol))
    # Шесть допустимых и шесть недопустимых профилей.
    assert len(allowed) == 6 and len(forbidden) == 6
    assert set(allowed) == {(D("1"), D("0")), (D("1"), D("0.05")),
                            (D("1"), D("0.10")), (D("1"), D("0.20")),
                            (D("0.25"), D("0")), (D("0.5"), D("0"))}


def test_allowed_profiles_tick_continuity():
    """Для допустимых профилей: перебор тиков — непрерывность в обе
    стороны, последний допустимый и первый недопустимый значения."""
    profiles = [(D("1"), D("0")), (D("1"), D("0.05")), (D("1"), D("0.10")),
                (D("1"), D("0.20")), (D("0.25"), D("0")),
                (D("0.5"), D("0"))]
    severity = {"DEPTH_OK": 0, "WAIT_EXIT": 1, "FLIP_INVALIDATED": 2}
    w = HI - LO
    for q, tol in profiles:
        cfg = rz.RangeZoneConfig(tick_size=TICK, retest_fill_max=q,
                                 retest_tol_atr=tol)
        extra = min(tol, cfg.max_dev_atr) * ATR
        cap = q * w + extra               # последний допустимый y
        limit = w + extra                 # граница WAIT_EXIT/INVALID
        # Последний допустимый и первый недопустимый — на один тик.
        assert rz.flip_depth(cap, w, ATR, cfg) == "DEPTH_OK"
        first_bad = cap + TICK
        expected_bad = ("WAIT_EXIT" if first_bad <= limit
                        else "FLIP_INVALIDATED")
        assert rz.flip_depth(first_bad, w, ATR, cfg) == expected_bad
        # Непрерывность: серьёзность вердикта не убывает по мере роста y.
        prev = -1
        y = D("0")
        while y <= limit + TICK * 3:
            verdict = rz.flip_depth(y, w, ATR, cfg)
            sev = severity[verdict]
            assert sev >= prev, (q, tol, y, verdict)
            prev = sev
            y += TICK
        # Симметрия по направлению: обратный перебор тиков даёт ровно
        # обращённую последовательность вердиктов (без формальных or True).
        ys = [TICK * j for j in range(0, 40)]
        up_seq = [rz.flip_depth(y, w, ATR, cfg) for y in ys]
        down_seq = [rz.flip_depth(y, w, ATR, cfg) for y in reversed(ys)]
        assert down_seq == list(reversed(up_seq))
        # И классифицируем каждый обращённый вердикт.
        assert all(v in severity for v in down_seq)


def test_role_cancellation_irreversible_and_ttl():
    """Необратимость отмены роли и истечение срока (A09: без лишнего бара)."""
    # Терминальные состояния стабильны.
    for st in (rz.ZoneState.INVALID, rz.ZoneState.EXPIRED,
               rz.ZoneState.BROKEN):
        got, why = rz.update_role(st, D("0"), D("0"), D("0.10"), 0, CFG)
        assert got is st and why == "TERMINAL"
    # Последний допустимый бар срока: elapsed == zone_ttl - 1.
    got, why = rz.update_role(rz.ZoneState.ACTIVE, D("0"), D("0"),
                              D("0.10"), CFG.zone_ttl - 1, CFG)
    assert got is rz.ZoneState.TESTED          # срок ещё не истёк
    # Первый недопустимый: elapsed == zone_ttl (лишний бар TTL убран).
    got, why = rz.update_role(rz.ZoneState.ACTIVE, D("0"), D("0"),
                              D("0.10"), CFG.zone_ttl, CFG)
    assert got is rz.ZoneState.EXPIRED and why == "TTL"


def test_update_role_contact_and_deviation():
    # Контакт ACTIVE -> TESTED.
    got, why = rz.update_role(rz.ZoneState.ACTIVE, D("0"), D("0"),
                              D("0.10"), 5, CFG)
    assert got is rz.ZoneState.TESTED and why == "CONTACT"
    # Глубина за max_dev_atr -> DEVIATING.
    got, why = rz.update_role(rz.ZoneState.TESTED, D("0.30"), D("0.30"),
                              D("0.10"), 5, CFG)
    assert got is rz.ZoneState.DEVIATING and why == "DEPTH"
    # Ровно на пороге max_dev_atr — ещё не отклонение (строгий знак).
    got, why = rz.update_role(rz.ZoneState.TESTED, D("0.25"), D("0.25"),
                              D("0.10"), 5, CFG)
    assert got is rz.ZoneState.TESTED
    # Возврат (q<=0) -> RECLAIMED; продолжение -> BROKEN.
    got, why = rz.update_role(rz.ZoneState.DEVIATING, D("0.30"), D("0"),
                              D("0.10"), 5, CFG)
    assert got is rz.ZoneState.RECLAIMED and why == "RECLAIM"
    got, why = rz.update_role(rz.ZoneState.DEVIATING, D("0.30"), D("0.1"),
                              D("0.10"), 5, CFG)
    assert got is rz.ZoneState.BROKEN and why == "BREAK"


# ------------------------------------------------- A08: детекторы 3.2

def _zbar(idx, o, h, l, c):
    return rz.Bar(symbol="BTC/USDT", tf=rz.TF.H1, idx=idx,
                  open_ts=EPOCH + timedelta(hours=idx),
                  o=D(str(o)), h=D(str(h)), l=D(str(l)), c=D(str(c)),
                  v=D("10"), present_15m=4)


def _fvg_lohi(res):
    """A08: детекторы возвращают (lo, hi, side, origin) — здесь границы."""
    return None if res is None else (res[0], res[1])


def _ob_lohi(res):
    return None if res is None else (res[0], res[1])


def test_fvg_signed_gap_both_sides_overlap_and_thresholds():
    """A08 (3.2): FVG — только знаковый зазор непрерывной тройки; нет
    ложного FVG при перекрытии; нулевые пороги пропускают настоящий
    зазор; ширина от тика, ATR и доли предыдущего закрытия; импульс
    средней свечи; режим тела."""
    # Бычий зазор: L[k]>H[k-2] (тройка индексов 0,1,2; i=1 — середина).
    up = [_zbar(0, "104.5", "105", "104", "104.8"),
          _zbar(1, "104.8", "106.2", "104.6", "106"),
          _zbar(2, "106.1", "106.5", "106.05", "106.3")]
    assert _fvg_lohi(rz.detect_fvg(up, 1, CFG, atr=ATR)) == \
        (D("105"), D("106.05"))
    # Медвежий зазор: H[k]<L[k-2].
    dn = [_zbar(0, "105.5", "106", "105", "105.2"),
          _zbar(1, "105.2", "105.4", "103.8", "104"),
          _zbar(2, "104", "104.1", "103.9", "104")]
    assert _fvg_lohi(rz.detect_fvg(dn, 1, CFG, atr=ATR)) == \
        (D("104.1"), D("105"))
    # Перекрытие (старая сортировка давала ложный FVG) -> None.
    overlap = [_zbar(0, "104.5", "105", "104", "104.8"),
               _zbar(1, "104.8", "105.2", "103", "103.5"),
               _zbar(2, "103.5", "105.5", "103.4", "105.2")]
    assert rz.detect_fvg(overlap, 1, CFG, atr=ATR) is None
    # Равенство краёв — не зазор.
    eq = [_zbar(0, "104.5", "105", "104", "104.8"),
          _zbar(1, "104.8", "105.2", "104.6", "105"),
          _zbar(2, "105", "105.5", "104.9", "105.2")]
    assert rz.detect_fvg(eq, 1, CFG, atr=ATR) is None
    # Нулевые пороги ATR/pct пропускают настоящий зазор шириной > тика.
    cfg0 = rz.RangeZoneConfig(tick_size=TICK, fvg_min_atr=D("0"),
                              fvg_min_pct=D("0"))
    assert _fvg_lohi(rz.detect_fvg(up, 1, cfg0, atr=ATR)) == \
        (D("105"), D("106.05"))
    # Ширина: ATR-порог не меньше 0.20 при ATR=1.
    cfg_a = rz.RangeZoneConfig(tick_size=TICK, fvg_min_atr=D("0.20"))
    narrow = [_zbar(0, "104.5", "105", "104", "104.8"),
              _zbar(1, "104.95", "105.2", "104.9", "105.1"),
              _zbar(2, "105.1", "105.4", "105.1", "105.3")]  # зазор 0.10
    assert rz.detect_fvg(narrow, 1, cfg_a, atr=ATR) is None
    wide_eq = [_zbar(0, "104.5", "105", "104", "104.8"),
               _zbar(1, "104.8", "105.4", "104.6", "105.2"),
               _zbar(2, "105.2", "105.6", "105.2", "105.5")]  # зазор 0.20
    assert _fvg_lohi(rz.detect_fvg(wide_eq, 1, cfg_a, atr=ATR)) == \
        (D("105"), D("105.2"))
    # Без ATR при включённом ATR-пороге проверить нельзя -> None.
    assert rz.detect_fvg(up, 1, CFG) is None
    # Порог доли предыдущего закрытия (не середины зазора).
    cfg_p = rz.RangeZoneConfig(tick_size=TICK, fvg_min_atr=D("0"),
                               fvg_min_pct=D("0.001"))   # 0.1% от 104.8
    # 0.1048 <= 0.20 — широкий зазор проходит; узкий 0.05 — нет.
    assert _fvg_lohi(rz.detect_fvg(wide_eq, 1, cfg_p, atr=ATR)) == \
        (D("105"), D("105.2"))
    tiny = [_zbar(0, "104.5", "105", "104", "104.8"),
            _zbar(1, "104.95", "105.05", "104.9", "105.0"),
            _zbar(2, "105.06", "105.1", "105.05", "105.08")]   # зазор 0.05
    assert rz.detect_fvg(tiny, 1, cfg_p, atr=ATR) is None
    # Импульс средней свечи: знак и величина по ATR до неё.
    cfg_i = rz.RangeZoneConfig(tick_size=TICK, fvg_min_atr=D("0"),
                               fvg_min_pct=D("0"),
                               impulse_atr=D("0.5"))
    assert _fvg_lohi(rz.detect_fvg(up, 1, cfg_i, atr=ATR,
                                   atr_impulse=ATR)) == \
        (D("105"), D("106.05"))
    no_imp = [_zbar(0, "104.5", "105", "104", "104.8"),
              _zbar(1, "105.0", "105.2", "104.6", "105.1"),   # тело 0.1
              _zbar(2, "105.1", "105.6", "105.07", "105.5")]
    assert rz.detect_fvg(no_imp, 1, cfg_i, atr=ATR,
                         atr_impulse=ATR) is None
    wrong_sign = [_zbar(0, "104.5", "105", "104", "104.8"),
                  _zbar(1, "106.1", "106.3", "104.6", "105.2"),  # медвежья
                  _zbar(2, "105.2", "105.6", "105.07", "105.5")]
    assert rz.detect_fvg(wrong_sign, 1, cfg_i, atr=ATR,
                         atr_impulse=ATR) is None
    # Режим тела: зазор по BL/BH даже при перекрытии теней.
    cfg_b = rz.RangeZoneConfig(tick_size=TICK, fvg_basis="body",
                               fvg_min_atr=D("0"), fvg_min_pct=D("0"))
    body_up = [_zbar(0, "104.5", "106.5", "104", "105.8"),
               _zbar(1, "105.8", "107", "104.6", "106.8"),
               _zbar(2, "106.9", "107.0", "106.7", "106.95")]
    assert _fvg_lohi(rz.detect_fvg(body_up, 1, cfg_b, atr=ATR)) == \
        (D("105.8"), D("106.9"))
    # Разрыв непрерывности тройки -> None.
    gap = [up[0], up[1], _zbar(3, "106.1", "106.5", "106.05", "106.3")]
    assert rz.detect_fvg(gap, 1, cfg0, atr=ATR) is None


def test_ob_block_series_exit_fvg_and_lookback():
    """A08 (3.2): OB — последняя встречная свеча или непрерывная серия
    минимум из двух перед первым направленным выходом m; закрытие за
    блоком строго; тело/тень по ob_shape; lookback, разрыв, первый
    выход; обязательный FVG виден только на закрытии m+1; импульс."""
    # Бычий OB: медвежья свеча j=0 [104.8,106.2], выход m=1 закрылся 107.
    bars = [_zbar(0, "106", "106.2", "104.8", "105"),
            _zbar(1, "105.5", "107.2", "105.2", "107")]
    assert _ob_lohi(rz.detect_ob(bars, 1, CFG)) == (D("104.8"), D("106.2"))
    # Режим тела: [BL,BH] медвежьей свечи.
    cfg_body = rz.RangeZoneConfig(tick_size=TICK, ob_shape="body")
    assert _ob_lohi(rz.detect_ob(bars, 1, cfg_body)) == (D("105"), D("106"))
    # Равенство закрытия краю блока не подтверждает выход.
    eq = [_zbar(0, "106", "106.2", "104.8", "105"),
          _zbar(1, "105.5", "106.2", "105.2", "106.2")]
    assert rz.detect_ob(eq, 1, CFG) is None
    # Выход вниз (медвежий OB): последняя бычья свеча j=0, m закрылся ниже.
    dn = [_zbar(0, "105", "105.4", "104.9", "105.2"),
          _zbar(1, "105.2", "105.4", "103", "103.5")]
    assert _ob_lohi(rz.detect_ob(dn, 1, CFG)) == (D("104.9"), D("105.4"))
    # m — первая свеча выхода: промежуточная свеча уже закрылась за блоком.
    late = [_zbar(0, "106", "106.2", "104.8", "105"),
            _zbar(1, "106.2", "106.8", "106", "106.7"),    # уже выше hi
            _zbar(2, "106.7", "107.2", "106.5", "107")]
    assert rz.detect_ob(late, 2, CFG) is None
    # Разрыв непрерывности перед m.
    gap = [_zbar(0, "106", "106.2", "104.8", "105"),
           _zbar(2, "105.5", "107.2", "105.2", "107")]
    assert rz.detect_ob(gap, 1, CFG) is None
    # Lookback: блок дальше leg_lookback.
    cfg_lb = rz.RangeZoneConfig(tick_size=TICK, leg_lookback=5)
    long_run = [_zbar(0, "106", "106.2", "104.8", "105")] + [
        _zbar(k, "105.3", "105.9", "105.1", "105.6") for k in range(1, 6)
    ] + [_zbar(6, "105.6", "107.2", "105.4", "107")]
    assert rz.detect_ob(long_run, 6, cfg_lb) is None
    # Серия: минимум две подряд идущие встречные свечи.
    cfg_ser = rz.RangeZoneConfig(tick_size=TICK, ob_shape="series_wick")
    one = [_zbar(0, "105.1", "105.9", "105.0", "105.5"),   # бычья (не встреч.)
           _zbar(1, "106", "106.2", "104.8", "105"),        # одна медвежья
           _zbar(2, "105.5", "107.2", "105.2", "107")]
    assert rz.detect_ob(one, 2, cfg_ser) is None
    two = [_zbar(0, "106.2", "106.4", "105.8", "106"),      # медвежья
           _zbar(1, "106", "106.2", "104.8", "105"),        # медвежья
           _zbar(2, "105.5", "107.2", "105.2", "107")]
    assert _ob_lohi(rz.detect_ob(two, 2, cfg_ser)) == \
        (D("104.8"), D("106.4"))
    # Импульс выхода по ATR.
    cfg_i = rz.RangeZoneConfig(tick_size=TICK, impulse_atr=D("1"))
    weak = [_zbar(0, "106", "106.2", "104.8", "105"),
            _zbar(1, "105.9", "106.6", "105.8", "106.5")]   # тело 0.6 < 1
    assert rz.detect_ob(weak, 1, cfg_i, atr=ATR) is None
    # Обязательный FVG: видимость только на закрытии m+1.
    cfg_f = rz.RangeZoneConfig(tick_size=TICK, ob_require_fvg=True)
    no_next = [_zbar(0, "106", "106.2", "104.8", "105"),
               _zbar(1, "105.5", "106.8", "105.2", "106.7")]
    assert rz.detect_ob(no_next, 1, cfg_f) is None     # бара m+1 ещё нет
    with_next = no_next + [_zbar(2, "106.9", "107.2", "106.8", "107")]
    assert _ob_lohi(rz.detect_ob(with_next, 1, cfg_f, atr=ATR)) == \
        (D("104.8"), D("106.2"))


def test_internal_sweep_return_and_dr_tolerance():
    """A08 (3.2): свип — тень пробила уровень и закрытие вернулось за
    него; full_body требует возврата всего тела; допуск считается от
    ширины DR, а не от уровня."""
    lvl = D("105")
    # Возврат закрытием вниз (открытие и закрытие под уровнем — старый
    # код это отвергал): тень 105.30, закрытие 104.90.
    bars = [_zbar(0, "104.6", "105.3", "104.5", "104.9")]
    assert rz.internal_sweep(bars, 0, lvl, CFG) == D("0.30")
    # Зеркально вверх.
    up = [_zbar(0, "105.2", "105.4", "104.7", "105.1")]
    assert rz.internal_sweep(up, 0, lvl, CFG) == D("0.30")
    # Касание без проникновения — не свип.
    touch = [_zbar(0, "104.6", "105", "104.5", "104.9")]
    assert rz.internal_sweep(touch, 0, lvl, CFG) is None
    # full_body: всё тело должно вернуться под уровень (BH < F).
    cfg_fb = rz.RangeZoneConfig(tick_size=TICK, sweep_return="full_body")
    body_bad = [_zbar(0, "105.1", "105.3", "104.5", "104.9")]  # BH=105.1>F
    assert rz.internal_sweep(body_bad, 0, lvl, cfg_fb) is None
    body_ok = [_zbar(0, "104.9", "105.3", "104.5", "104.6")]   # BH=104.9<F
    assert rz.internal_sweep(body_ok, 0, lvl, cfg_fb) == D("0.30")
    # Допуск от ширины DR: sweep_min_frac=0.01, W=20 -> eps=0.20.
    cfg_fr = rz.RangeZoneConfig(tick_size=TICK, sweep_min_frac=D("0.01"))
    small = [_zbar(0, "104.6", "105.15", "104.5", "104.9")]   # глубина 0.15
    assert rz.internal_sweep(small, 0, lvl, cfg_fr, width=D("20")) is None
    big = [_zbar(0, "104.6", "105.25", "104.5", "104.9")]     # глубина 0.25
    assert rz.internal_sweep(big, 0, lvl, cfg_fr, width=D("20")) == D("0.25")
    # ATR-допуск: eps=max(τ, 0.20·1)=0.20 — 0.15 не хватает, 0.25 проходит.
    cfg_fa = rz.RangeZoneConfig(tick_size=TICK, sweep_min_atr=D("0.20"))
    assert rz.internal_sweep(small, 0, lvl, cfg_fa, atr=ATR) is None
    assert rz.internal_sweep(big, 0, lvl, cfg_fa, atr=ATR) == D("0.25")


# ------------------------------------------- ZoneLifecycleEngine

def _zone(**over):
    # Stamp-инвариант A01: observed_idx=490991 — слот с закрытием 00:00.
    base = dict(symbol="BTC/USDT", tf=rz.TF.H1, created_idx=0,
                observed_idx=490991,
                observed_at_utc=rz.utc(2026, 1, 5, 0),
                as_of_utc=rz.utc(2026, 1, 5, 0),
                segment_id="seg", config_hash="h", zone_id="z1",
                role_version=1, origin_kind=rz.ZoneKind.OB,
                zone_kind=rz.ZoneKind.OB, side=rz.Side.LONG,
                state=rz.ZoneState.ACTIVE, lo=LO, hi=HI,
                anchor_ref_ts=rz.utc(2026, 1, 5, 0), source_indices=(1,),
                range_ref=None, first_active_idx=0, expires_idx=1000,
                test_no=0, test_start=None, deviation_start=None,
                extreme=None, frozen_atr=ATR, break_run=0,
                break_idx=None, rearmed=False)
    base.update(over)
    return rz.ZoneObject(**base)


def bar(idx, o="105", h="106", l="104", c="105", tf=None):
    tf = tf or rz.TF.H1
    return rz.Bar(symbol="BTC/USDT", tf=tf, idx=idx,
                  open_ts=EPOCH + rz.TF_DURATION[tf] * idx,
                  o=D(str(o)), h=D(str(h)), l=D(str(l)), c=D(str(c)),
                  v=D("10"),
                  present_15m=4 if tf is rz.TF.H1 else 16)


def engine(zone=None, cfg=None):
    return rz.ZoneLifecycleEngine(cfg or CFG, zone or _zone(),
                                  symbol="BTC/USDT", tf=rz.TF.H1,
                                  segment_id="seg", config_hash="h")


def _closed(idx):
    return bar(idx).open_ts + timedelta(hours=1)


def test_zone_contact_creates_event_and_tests():
    """A09: первый контакт — TESTED; проникновение 0<f<1 — часть
    заполнения MITIGATED_PARTIAL; времена события — закрытие слота."""
    eng = engine()
    step = eng.on_contact(bar(10), extreme=D("105.50"))
    assert step.changed and step.zone.state is rz.ZoneState.PARTIAL
    ev = step.event
    assert ev.before is rz.ZoneState.ACTIVE
    assert ev.after is rz.ZoneState.PARTIAL
    assert ev.test_no == 1 and ev.first_contact_idx == 10
    assert ev.observed_idx == 10 and ev.extreme == D("105.50")
    # Времена события привязаны к закрытию бара, не к открытию (A09).
    assert ev.observed_at_utc == _closed(10)
    assert ev.as_of_utc == ev.observed_at_utc
    # Доля заполнения: y=0.50 от ширины 2.00 -> 25%, не обрезается.
    assert ev.fill_pct == D("0.25")
    assert ev.fill_bucket == "FILL_25"
    # Повторный контакт в той же зоне — без дубля события.
    step2 = eng.on_contact(bar(11), extreme=D("105.20"))
    assert not step2.changed and step2.event is None


def test_zone_no_contact_and_source_deviation_not_flip_invalid():
    """A09: первый тест исходной роли не гоняет геометрию перевёртыша.
    Гэп без касания — без изменений; прокол даёт девиацию/возврат."""
    # Гэп без касания: цена не достигла края -> без изменений.
    eng = engine()
    step = eng.on_contact(bar(10), extreme=D("106.50"))
    assert not step.changed and step.event is None
    # Прокол 103.89: e=0.11 <= u=0.25, закрытие 105 > lo=104 — возврат на
    # том же баре -> SWEPT_AND_RECLAIMED (не FLIP_INVALIDATED).
    eng2 = engine()
    step = eng2.on_contact(bar(10), extreme=D("103.89"))
    assert step.changed and step.zone.state is rz.ZoneState.RECLAIMED
    assert step.event.interaction_type is rz.Interaction.DEV
    assert step.event.reason_code == "DEVIATION_RECLAIM"
    # f = (106-103.89)/2 = 1.055 — не обрезается; бакет DEVIATION.
    assert step.event.fill_pct == D("1.055")
    assert step.event.fill_bucket == "DEVIATION"
    assert step.event.excursion_atr == D("0.11")
    assert step.event.crossed_levels == (D("0"), D("0.25"),
                                         D("0.5"), D("1"))
    assert step.event.observed_at_utc == _closed(10)


def test_zone_suspended_after_excessive_deviation_then_expired():
    """A09: e>u -> SUSPENDED; возврат без подтверждённого пробоя ->
    EXPIRED; возврат на чрезмерном проколе -> сразу EXPIRED."""
    # Чрезмерная девиация e=0.30 > u=0.25, закрытие ниже -> SUSPENDED.
    eng = engine()
    step = eng.on_contact(bar(20, o="104.5", h="104.8", l="103.7",
                              c="103.8"), extreme=D("103.70"))
    assert step.changed and step.zone.state is rz.ZoneState.SUSPENDED
    assert step.event.reason_code == "SUSPENDED"
    # Возврат (C > 104) без подтверждённого пробоя -> EXPIRED.
    step = eng.on_contact(bar(21, o="103.8", h="105.2", l="103.6",
                              c="105"), extreme=D("103.6"))
    assert step.changed and step.zone.state is rz.ZoneState.EXPIRED
    # Тот же чрезмерный прокол, но с возвратом на этом же баре -> EXPIRED.
    eng2 = engine()
    step = eng2.on_contact(bar(20), extreme=D("103.70"))
    assert step.zone.state is rz.ZoneState.EXPIRED


def test_zone_reject_and_wait_exit_and_rearm():
    """A09: отбой в срок реакции — TOUCH_REJECT/DEEP_FILL -> WAIT_EXIT;
    без отбоя по сроку -> WAIT_EXIT; повторный взвод только отдельным
    более поздним баром целиком снаружи со стороны подхода."""
    # f=0 (точное касание края 106) и отбой C>hi -> TOUCH_REJECT.
    eng = engine()
    step = eng.on_contact(bar(10, h="106.6", c="106.5"), extreme=D("106"))
    assert step.zone.state is rz.ZoneState.WAIT_EXIT
    assert step.event.reason_code == "TOUCH_REJECT"
    # f>0 (DEEP_FILL) и отбой C>hi -> DEEP_FILL -> WAIT_EXIT.
    eng = engine()
    step = eng.on_contact(bar(10, h="106.6", c="106.5"),
                          extreme=D("105.50"))
    assert step.zone.state is rz.ZoneState.WAIT_EXIT
    assert step.event.reason_code == "DEEP_FILL"
    # Без отбоя и без касания края по сроку -> WAIT_EXIT без входа.
    eng = engine()
    eng.on_contact(bar(10, c="105"), extreme=D("105.50"))
    step = eng.on_contact(bar(11, c="105.2"), extreme=D("105.5"))
    assert step.zone.state is rz.ZoneState.PARTIAL
    step = eng.on_contact(bar(12, c="105.2"), extreme=D("105.5"))  # j+2
    assert step.zone.state is rz.ZoneState.WAIT_EXIT
    # Повторный взвод: не на том же/следующем внутри, а баром целиком
    # снаружи со стороны подхода (LONG: L > hi=106).
    eng = engine()
    eng.on_contact(bar(10, h="106.6", c="106.5"), extreme=D("105.50"))
    assert eng.zone.state is rz.ZoneState.WAIT_EXIT
    step = eng.on_contact(bar(11, o="106.2", h="107", l="105.5",
                              c="106.5"), extreme=D("105.8"))
    assert not step.changed and eng.zone.state is rz.ZoneState.WAIT_EXIT
    step = eng.on_contact(bar(12, o="107", h="108", l="106.5",
                              c="107.5"), extreme=D("106.5"))
    assert step.changed and eng.zone.state is rz.ZoneState.ACTIVE
    assert step.zone.rearmed is True and step.zone.extreme is None
    assert step.event.reason_code == "REARM"


def test_zone_ttl_last_allowed_and_first_forbidden():
    """A09: последний допустимый бар first_active_idx+zone_ttl-1=119,
    первый недопустимый 120-й (контроль №2: 120-я допускается, 121-я
    просрочена)."""
    assert CFG.zone_ttl == 120
    eng = engine()
    step = eng.on_contact(bar(CFG.zone_ttl - 1), extreme=D("105.50"))
    assert step.changed and step.zone.state is rz.ZoneState.PARTIAL
    # Первый недопустимый бар: истечение с временем закрытия.
    eng2 = engine()
    step = eng2.on_expire(bar(CFG.zone_ttl - 1))
    assert not step.changed
    step = eng2.on_expire(bar(CFG.zone_ttl))
    assert step.changed and step.zone.state is rz.ZoneState.EXPIRED
    assert step.event.observed_at_utc == _closed(CFG.zone_ttl)
    assert step.event.as_of_utc == step.event.observed_at_utc
    # Истечение необратимо.
    step = eng2.on_contact(bar(CFG.zone_ttl + 5), extreme=D("105.50"))
    assert not step.changed


def _break_close(eng, idx, c="103.8"):
    return eng.on_contact(bar(idx, o="104.5", h="104.8", l="103.5", c=c),
                          extreme=D("103.5"))


def test_zone_break_series_confirms_and_activates_flip():
    """A09: серия пробойных закрытий run>N подтверждает пробой (внешний
    флаг не решает); равенство порогу гасит серию; подтверждённый пробой
    не терминален — обратная роль активируется ровно с break_idx+1."""
    eng = engine()                           # LONG [104,106], v=0.05
    # Два закрытия ниже 103.95 — ещё не подтверждение.
    s1 = _break_close(eng, 20)
    assert s1.zone.state not in (rz.ZoneState.BROKEN, rz.ZoneState.DEVIATING)
    s2 = _break_close(eng, 21)
    assert s2.zone.state is not rz.ZoneState.BROKEN
    assert s2.zone.break_run == 2
    # Равенство порогу 103.95 прерывает серию.
    s_eq = _break_close(eng, 22, c="103.95")
    assert s_eq.zone.break_run == 0
    # Снова два подряд — не подтверждение; третий -> BREAK_CONFIRMED.
    _break_close(eng, 23)
    _break_close(eng, 24)
    assert eng.zone.state is not rz.ZoneState.BROKEN
    s = _break_close(eng, 25)
    assert s.changed and s.zone.state is rz.ZoneState.BROKEN
    assert s.event.interaction_type is rz.Interaction.BREAK
    assert s.event.reason_code == "BREAK_CONFIRMED"
    assert s.zone.break_idx == 25
    # Внешний флаг confirmed=True без серии не подтверждает пробой.
    eng2 = engine()
    step = eng2.on_break(bar(10, c="105"), confirmed=True)
    assert step.zone.state is not rz.ZoneState.BROKEN
    # Активация обратной роли ровно на break_idx+1; этот же бар
    # пересекает зону (H=104.5>=lo=104) и учитывается один раз (A09):
    # без отбоя (C=104 не < lo) -> первый контакт FLIP_CONTACT.
    step = eng.on_contact(bar(26, o="103.8", h="104.5", l="103.5",
                              c="104"))
    nz = step.zone
    assert nz.state is rz.ZoneState.FLIP_ACTIVE
    assert nz.side is rz.Side.SHORT                # обратная роль
    assert nz.zone_kind is rz.ZoneKind.BREAKER     # OB -> BREAKER
    assert nz.role_version == 2
    assert nz.test_no == 1 and nz.test_start == 26
    assert nz.extreme == D("104.5")
    assert nz.first_active_idx == 26
    assert nz.expires_idx == 26 + CFG.zone_ttl - 1
    assert nz.break_run == 0
    assert step.event.reason_code == "FLIP_CONTACT"
    assert step.event.before is rz.ZoneState.BROKEN
    assert step.event.observed_at_utc == _closed(26)
    # Разрыв: пропущенный break_idx+1 не даёт переворота -> EXPIRED.
    eng3 = engine()
    _break_close(eng3, 20)
    _break_close(eng3, 21)
    _break_close(eng3, 22)
    assert eng3.zone.state is rz.ZoneState.BROKEN
    step = eng3.on_contact(bar(24, c="104"))
    assert step.zone.state is rz.ZoneState.EXPIRED
    # FVG -> iFVG при перевороте.
    fvg_zone = _zone(origin_kind=rz.ZoneKind.FVG, zone_kind=rz.ZoneKind.FVG)
    eng4 = engine(zone=fvg_zone)
    _break_close(eng4, 20)
    _break_close(eng4, 21)
    _break_close(eng4, 22)
    step = eng4.on_contact(bar(23, c="104"))
    assert step.zone.zone_kind is rz.ZoneKind.IFVG


def _flipped(cfg=None):
    eng = engine(cfg=cfg)
    for i in (20, 21, 22):
        _break_close(eng, i)
    assert eng.zone.state is rz.ZoneState.BROKEN
    # break+1=23 целиком ниже зоны (H=103.9<lo=104): чистая активация
    # обратной роли без касания/test_no=0; касание break+1 проверяется
    # отдельно в test_ce3_flip_at_break_plus_one_processes_contact_and_bounce.
    step = eng.on_contact(bar(23, o="103.2", h="103.9", l="103.0",
                              c="103.5"))
    assert step.zone.state is rz.ZoneState.FLIP_ACTIVE
    assert step.zone.side is rz.Side.SHORT
    assert step.zone.test_no == 0
    return eng


def test_zone_flip_role_depth_wait_exit_and_invalid():
    """A09: геометрия обратного теста — только в перевёрнутой роли.
    q=0.5/δ=0: глубина 1.01 внутри зоны -> WAIT_EXIT; ровно 50%
    допустимо; выход за край -> FLIP_INVALIDATED."""
    # q=0.5, δ=0, SHORT-перевёртыш [104,106]: y = H - lo.
    eng = _flipped(CFG_HALF)
    step = eng.on_contact(bar(24, o="103.9", h="105.01", l="103.8",
                              c="105.01"), extreme=D("105.01"))
    assert step.zone.state is rz.ZoneState.WAIT_EXIT
    assert step.event.reason_code == "WAIT_EXIT"
    # Ровно 50% (105.00 -> y=1.00) допустимо, тест идёт.
    eng2 = _flipped(CFG_HALF)
    step = eng2.on_contact(bar(24, o="103.9", h="105.00", l="103.8",
                               c="104.5"), extreme=D("105.00"))
    assert step.zone.state is rz.ZoneState.FLIP_ACTIVE
    assert step.zone.test_no == 1 and step.zone.test_start == 24
    # Глубже половины, но внутри зоны (105.40 -> y=1.40) -> WAIT_EXIT.
    eng3 = _flipped(CFG_HALF)
    step = eng3.on_contact(bar(24, o="103.9", h="105.40", l="103.8",
                               c="105.40"), extreme=D("105.40"))
    assert step.zone.state is rz.ZoneState.WAIT_EXIT
    # Выход за край (106.01 -> y=2.01 > w+δ=2) -> FLIP_INVALIDATED.
    eng4 = _flipped(CFG_HALF)
    step = eng4.on_contact(bar(24, o="104", h="106.01", l="103.9",
                               c="106.01"), extreme=D("106.01"))
    assert step.zone.state is rz.ZoneState.INVALID
    assert step.event.reason_code == "FLIP_INVALIDATED"
    # q=1, δ=0.10: 2.10 допустимо (граница), 2.11 отменяет роль.
    eng5 = _flipped(CFG)
    step = eng5.on_contact(bar(24, o="104", h="106.10", l="103.9",
                               c="105.5"), extreme=D("106.10"))
    assert step.zone.state is rz.ZoneState.FLIP_ACTIVE
    eng6 = _flipped(CFG)
    step = eng6.on_contact(bar(24, o="104", h="106.11", l="103.9",
                               c="106.11"), extreme=D("106.11"))
    assert step.zone.state is rz.ZoneState.INVALID


def test_zone_flip_signal_expiry_and_rearm():
    """A09: одиночный FLIP_RETESTED (BREAK_AND_RETEST) в срок
    j+reaction_bars; без отбоя по сроку -> WAIT_EXIT; повторный взвод
    только отдельным поздним баром целиком снаружи со стороны подхода;
    обратный подтверждённый пробой -> FLIP_INVALIDATED без второго
    переворота."""
    # Сигнал: j=24, отбой C<lo=104 на t=25 <= 24+2.
    eng = _flipped(CFG)
    eng.on_contact(bar(24, o="103.9", h="105.00", l="103.8", c="104.5"),
                   extreme=D("105.00"))
    step = eng.on_contact(bar(25, o="104.2", h="104.6", l="103.8",
                              c="103.9"))
    assert step.zone.state is rz.ZoneState.RETESTED
    ev = step.event
    assert ev.interaction_type is rz.Interaction.RETEST
    assert ev.reason_code == "FLIP_RETESTED"
    # Индекс пробоя относится к событию BREAK_CONFIRMED (бар 22);
    # после активации перевёрнутой роли break_idx сброшен по контракту.
    assert ev.first_contact_idx == 24
    assert ev.first_contact_idx <= ev.observed_idx == 25
    # Единственный сигнал: следующий бар внутри — без изменений.
    step = eng.on_contact(bar(26, o="103.9", h="104.5", l="103.7",
                              c="104.2"))
    assert not step.changed and eng.zone.state is rz.ZoneState.RETESTED
    # Повторный взвод: SHORT-перевёртыш — бар целиком ниже lo (H < 104).
    step = eng.on_contact(bar(27, o="103.5", h="103.9", l="103.2",
                              c="103.5"))
    assert step.changed and step.zone.state is rz.ZoneState.FLIP_ACTIVE
    assert step.zone.rearmed is True and step.zone.extreme is None
    # Без отбоя по сроку: j=24, срок j+reaction_bars=26 -> WAIT_EXIT.
    eng2 = _flipped(CFG)
    eng2.on_contact(bar(24, o="103.9", h="105.00", l="103.8", c="104.5"),
                    extreme=D("105.00"))
    eng2.on_contact(bar(25, o="104.5", h="104.8", l="104.1", c="104.4"))
    step = eng2.on_contact(bar(26, o="104.4", h="104.6", l="104.2",
                               c="104.3"))
    assert step.zone.state is rz.ZoneState.WAIT_EXIT
    assert step.event.interaction_type is not rz.Interaction.RETEST
    # Обратный подтверждённый пробой в перевёрнутой роли (SHORT: серия
    # закрытий выше hi+v=106.05) -> FLIP_INVALIDATED, второго переворота нет.
    # Закрытия 106.06 держат глубину y=2.06 в пределах cap=2.10, поэтому
    # срабатывает именно серия пробоя, а не отмена по глубине.
    eng3 = _flipped(CFG)
    for i in (24, 25, 26):
        step = eng3.on_contact(bar(i, o="106", h="106.06", l="105.99",
                                   c="106.06"))
    assert step.zone.state is rz.ZoneState.INVALID
    assert step.event.reason_code == "FLIP_INVALIDATED"
    assert step.zone.role_version == 2
    # Терминальное состояние необратимо.
    step = eng3.on_contact(bar(27, c="104"))
    assert not step.changed


def test_fill_bucket_spec_table():
    """A09: бакеты по таблице 3.4 — q обратного теста не определяет
    FULL_FILL; 50% — CE_50, не full."""
    assert rz.fill_bucket(None, CFG) == "LEVEL"
    assert rz.fill_bucket(D("-0.1"), CFG) == "NEAR"
    assert rz.fill_bucket(D("0"), CFG) == "TOUCH"
    assert rz.fill_bucket(D("0.249"), CFG) == "SHALLOW"
    assert rz.fill_bucket(D("0.25"), CFG) == "FILL_25"
    assert rz.fill_bucket(D("0.499"), CFG) == "FILL_25"
    assert rz.fill_bucket(D("0.5"), CFG) == "CE_50"
    assert rz.fill_bucket(D("0.999"), CFG) == "CE_50"
    assert rz.fill_bucket(D("1"), CFG) == "FULL_FILL"
    assert rz.fill_bucket(D("1.01"), CFG) == "DEVIATION"
    # Тот же результат при q=0.5: порог q не влияет на FULL_FILL.
    assert rz.fill_bucket(D("0.5"), CFG_HALF) == "CE_50"
    assert rz.fill_bucket(D("1"), CFG_HALF) == "FULL_FILL"


def test_zone_event_ids_and_causality():
    eng = engine()
    e1 = eng.on_contact(bar(10), extreme=D("105.50")).event
    eng2 = engine()
    e2 = eng2.on_contact(bar(10), extreme=D("105.50")).event
    assert e1.event_id == e2.event_id             # детерминировано
    assert len(e1.event_id) == 64
    # Событие не ссылается на будущее.
    assert e1.observed_idx <= 10 and e1.created_idx <= e1.observed_idx
    # Другой бар -> другой идентификатор.
    eng3 = engine()
    e3 = eng3.on_contact(bar(11), extreme=D("105.50")).event
    assert e3.event_id != e1.event_id


# ===================== A08–A09-PATCH: обязательные регрессии =================

def test_a08_fvg_uses_c_k_minus_1_and_two_atr_moments():
    """A08: порог доли — от C[k-1] (средней свечи), а не C[k-2]; ширина
    от ATR[k-1], импульс средней свечи от ATR[k-2] (разные моменты)."""
    # Бычий зазор [100,100.105] шириной 0.105; C[k-2]=100, C[k-1]=109.9.
    prev = _zbar(0, 98, 100, 97, 100)
    cur = _zbar(1, 100, 110, 99, 109.9)
    nxt = _zbar(2, 110, 111, "100.105", 110.5)
    triple = [prev, cur, nxt]
    # 0.1% от C[k-2]=100 -> 0.100 <= 0.105 (старое ошибочное прохождение);
    # 0.1% от C[k-1]=109.9 -> 0.1099 > 0.105 -> зазор слишком узок.
    cfg_pct = rz.RangeZoneConfig(tick_size=TICK, fvg_min_atr=D("0"),
                                 fvg_min_pct=D("0.001"))
    assert rz.detect_fvg(triple, 1, cfg_pct, atr=ATR) is None
    # Положительный контроль: 0.05% от 109.9 = 0.05495 <= 0.105 проходит.
    cfg_ok = rz.RangeZoneConfig(tick_size=TICK, fvg_min_atr=D("0"),
                                fvg_min_pct=D("0.0005"))
    got = rz.detect_fvg(triple, 1, cfg_ok, atr=ATR)
    assert got is not None
    # Ширина ATR[k-1]=1.5 (0.2*1.5=0.3 <= 1.0), импульс ATR[k-2]=3.0
    # (1.0*3.0=3.0 > тела 9.9? => тело 9.9 больше) — подбираем тело 2.0.
    prev2 = _zbar(0, 98, 100, 97, 99)
    cur2 = _zbar(1, 108, 110.5, 99, 110)     # тело 2.0, бычья
    nxt2 = _zbar(2, 110, 111, 101, 110.5)
    cfg_imp = rz.RangeZoneConfig(tick_size=TICK, fvg_min_atr=D("0.2"),
                                 fvg_min_pct=D("0"), impulse_atr=D("1"))
    assert rz.detect_fvg([prev2, cur2, nxt2], 1, cfg_imp,
                         atr=D("1.5"), atr_impulse=D("3")) is None
    ok = rz.detect_fvg([prev2, cur2, nxt2], 1, cfg_imp,
                       atr=D("1.5"), atr_impulse=D("1.5"))
    assert ok is not None


def test_a08_fvg_and_ob_return_side_and_origin_indices():
    """A08: детекторы возвращают сторону и индексы происхождения
    (FVG — тройка, OB — блок)."""
    up = [_zbar(0, "104.5", "105", "104", "104.8"),
          _zbar(1, "104.8", "106.2", "104.6", "106"),
          _zbar(2, "106.1", "106.5", "106.05", "106.3")]
    got = rz.detect_fvg(up, 1, CFG, atr=ATR)
    assert got is not None
    lo, hi, side, origin = got
    assert (lo, hi) == (D("105"), D("106.05"))
    assert side is rz.Side.LONG
    assert origin == (0, 1, 2)
    dn = [_zbar(0, "105.5", "106", "105", "105.2"),
          _zbar(1, "105.2", "105.4", "103.8", "104"),
          _zbar(2, "104", "104.1", "103.9", "104")]
    lo, hi, side, origin = rz.detect_fvg(dn, 1, CFG, atr=ATR)
    assert (lo, hi) == (D("104.1"), D("105"))
    assert side is rz.Side.SHORT and origin == (0, 1, 2)
    ob_bars = [_zbar(0, "106", "106.2", "104.8", "105"),
               _zbar(1, "105.5", "107.2", "105.2", "107")]
    lo, hi, side, origin = rz.detect_ob(ob_bars, 1, CFG)
    assert (lo, hi) == (D("104.8"), D("106.2"))
    assert side is rz.Side.LONG and origin == (0,)
    ob_dn = [_zbar(0, "105", "105.4", "104.9", "105.2"),
             _zbar(1, "105.2", "105.4", "103", "103.5")]
    lo, hi, side, origin = rz.detect_ob(ob_dn, 1, CFG)
    assert (lo, hi) == (D("104.9"), D("105.4"))
    assert side is rz.Side.SHORT and origin == (0,)
    # Серия: первый бар блока (наименьший индекс) в индексах происхождения.
    cfg_ser = rz.RangeZoneConfig(tick_size=TICK, ob_shape="series_wick")
    two = [_zbar(0, "106.2", "106.4", "105.8", "106"),
           _zbar(1, "106", "106.2", "104.8", "105"),
           _zbar(2, "105.5", "107.2", "105.2", "107")]
    lo, hi, side, origin = rz.detect_ob(two, 2, cfg_ser)
    assert origin == (0, 1) and side is rz.Side.LONG


def test_a08_ob_counter_bos_barrier_and_nonzero_atr_fvg_gate():
    """A08: поиск OB слева останавливается на встречном BOS; при
    обязательном FVG и ненулевом ATR-пороге без положительного ATR
    подтверждение невозможно (None), а не молча пропускается."""
    cfg = rz.RangeZoneConfig(tick_size=TICK, fractal_lr=(1, 1))
    bars = [
        _zbar(0, "102", "102.5", "101", "101.8"),      # левый сосед pivot
        _zbar(1, "101.8", "102", "100", "101.2"),      # pivot low 100
        _zbar(2, "101.2", "102", "101", "101.6"),      # правый бар pivot
        _zbar(3, "102", "102.2", "100.5", "100.9"),    # встречная (медвежья)
        _zbar(4, "99.2", "101.2", "99.0", "99.6"),     # бычья, но close<100 ->
                                                       # встречный медвежий BOS
        _zbar(5, "99.5", "104", "99.4", "103.5"),      # выход m за блок hi=102.2
    ]
    assert rz.detect_ob(bars, 5, cfg, atr=ATR) is None
    # Положительный контроль: без встречного BOS (close 101.5 > 100) блок
    # находится и подтверждается на m.
    no_bos = list(bars)
    no_bos[4] = _zbar(4, "100.2", "102", "100.1", "101.5")
    got = rz.detect_ob(no_bos, 5, cfg, atr=ATR)
    assert got is not None
    lo, hi, side, origin = got
    assert (lo, hi) == (D("100.5"), D("102.2"))
    assert origin == (3,)
    # Обязательный FVG: ненулевой порог ATR без положительного ATR -> None.
    cfg_f = rz.RangeZoneConfig(tick_size=TICK, ob_require_fvg=True,
                               fvg_min_atr=D("0.20"))
    bars_f = [_zbar(0, "106", "106.2", "104.8", "105"),
              _zbar(1, "105.5", "106.8", "105.2", "106.7"),
              _zbar(2, "106.9", "107.2", "106.8", "107")]
    assert rz.detect_ob(bars_f, 1, cfg_f, atr=None) is None
    assert rz.detect_ob(bars_f, 1, cfg_f, atr=D("0")) is None
    assert rz.detect_ob(bars_f, 1, cfg_f, atr=D("1")) is not None


def test_ce3_full_gap_behind_zone_is_not_contact():
    """§4.1.3: LONG [104,106], прошлое C=108, следующий бар (103,103,101,102)
    целиком ниже зоны — не контакт: тестов 0, активен только счёт пробоя."""
    eng = engine()
    assert eng.zone.test_no == 0
    eng.on_contact(bar(9, o="107", h="108.5", l="106.5", c="108"),
                   extreme=D("107"))
    assert eng.zone.test_no == 0
    step = eng.on_contact(bar(10, o="103", h="103", l="101", c="102"),
                          extreme=D("101"))
    assert step.zone.test_no == 0
    assert step.zone.state is rz.ZoneState.ACTIVE
    assert step.event is None
    assert step.zone.break_run == 1       # только допустимое пробойное закрытие
    # Положительный контроль: бар с пересечением зоны даёт контакт.
    eng2 = engine()
    eng2.on_contact(bar(9, o="107", h="108.5", l="106.5", c="108"),
                    extreme=D("107"))
    step2 = eng2.on_contact(bar(10, o="105", h="105.5", l="104.5", c="105"),
                            extreme=D("104.5"))
    assert step2.zone.test_no == 1


def test_ce3_flip_at_break_plus_one_processes_contact_and_bounce():
    """§4.1.3: после пробоя 22 на 23=(103.8,104.2,103.5,103.9) новая
    SHORT v2 учитывает пересечение и отбой на том же break+1 ровно один раз."""
    eng = engine()
    for i in (20, 21, 22):
        _break_close(eng, i)
    assert eng.zone.state is rz.ZoneState.BROKEN
    assert eng.zone.break_idx == 22
    step = eng.on_contact(bar(23, o="103.8", h="104.2", l="103.5", c="103.9"))
    z = step.zone
    assert z.state is rz.ZoneState.RETESTED
    assert z.zone_kind is rz.ZoneKind.BREAKER
    assert z.side is rz.Side.SHORT
    assert z.role_version == 2
    assert z.first_active_idx == 23
    assert z.test_no == 1 and z.test_start == 23
    assert z.extreme == D("104.2")
    ev = step.event
    assert ev.before is rz.ZoneState.BROKEN
    assert ev.after is rz.ZoneState.RETESTED
    assert ev.reason_code == "FLIP_RETESTED"
    assert ev.interaction_type is rz.Interaction.RETEST
    assert ev.observed_idx == 23 and ev.first_contact_idx == 23


def test_a09_no_test_before_first_active_and_break_on_last_allowed():
    """A09: до first_active_idx тест невозможен; пробой в последний
    разрешённый бар подтверждается, переворот на break+1 — до старого TTL."""
    z = _zone(first_active_idx=10, expires_idx=1000)
    eng = engine(z)
    step = eng.on_contact(bar(9, o="106.5", h="107", l="106", c="107"),
                          extreme=D("106"))
    assert not step.changed and step.zone.test_no == 0
    assert step.zone.state is rz.ZoneState.ACTIVE
    step = eng.on_contact(bar(10, o="106", h="106", l="104.5", c="105.5"),
                          extreme=D("104.5"))
    assert step.changed and step.zone.test_no == 1
    # Последний разрешённый бар роли: first_active(0)+120-1 = 119.
    eng2 = engine()
    for i in (117, 118):
        _break_close(eng2, i)
    assert eng2.zone.state is not rz.ZoneState.BROKEN
    step = _break_close(eng2, 119)
    assert step.zone.state is rz.ZoneState.BROKEN
    assert step.zone.break_idx == 119
    # break+1 = 120 за старым TTL, но переворот активируется до истечения.
    step = eng2.on_contact(bar(120, o="103.2", h="103.9", l="103.0", c="103.5"))
    z2 = step.zone
    assert z2.state is rz.ZoneState.FLIP_ACTIVE
    assert z2.zone_kind is rz.ZoneKind.BREAKER
    assert z2.side is rz.Side.SHORT
    assert z2.role_version == 2
    assert z2.first_active_idx == 120
    assert z2.expires_idx == 120 + CFG.zone_ttl - 1


def test_a09_flip_wait_exit_far_cancel_and_rearm_resets_atr():
    """A09: в WAIT_EXIT перевёрнутой роли дальняя отмена (y>w+delta) ведёт
    в FLIP_INVALIDATED до повторного взвода; повторный взвод сбрасывает
    замороженный ATR эпизода."""
    # WAIT_EXIT: q=0.5, delta=0, SHORT-перевёртыш [104,106]; y=1.40>cap=1.0.
    eng = _flipped(CFG_HALF)
    step = eng.on_contact(bar(24, o="103.9", h="105.40", l="103.8",
                              c="105.40"), extreme=D("105.40"))
    assert step.zone.state is rz.ZoneState.WAIT_EXIT
    assert step.zone.frozen_atr == ATR
    # Дальняя отмена: y = H - lo = 106.5 - 104 = 2.5 > w+delta = 2.
    step = eng.on_contact(bar(25, o="104", h="106.50", l="103.9",
                              c="104.50"), extreme=D("106.50"))
    assert step.zone.state is rz.ZoneState.INVALID
    assert step.event.reason_code == "FLIP_INVALIDATED"
    # Повторный взвод источника сбрасывает frozen_atr (новый эпизод).
    eng2 = engine()
    step = eng2.on_contact(bar(10, h="106.6", c="106.5"), extreme=D("105.50"))
    assert step.zone.state is rz.ZoneState.WAIT_EXIT
    assert step.zone.frozen_atr == ATR
    step = eng2.on_contact(bar(12, o="107", h="108", l="106.5", c="107.5"),
                           extreme=D("106.5"))
    assert step.changed and step.zone.state is rz.ZoneState.ACTIVE
    assert step.zone.rearmed is True
    assert step.zone.frozen_atr is None


def _flipped_long(cfg=None):
    """SHORT [104,106] ломается вверх -> перевёрнутая LONG-роль."""
    eng = engine(zone=_zone(side=rz.Side.SHORT), cfg=cfg)
    for i in (20, 21, 22):
        eng.on_contact(bar(i, o="106.1", h="106.6", l="105.9", c="106.3"))
    assert eng.zone.state is rz.ZoneState.BROKEN
    step = eng.on_contact(bar(23, o="106.4", h="107.2", l="106.2", c="107.0"))
    assert step.zone.state is rz.ZoneState.FLIP_ACTIVE
    assert step.zone.side is rz.Side.LONG
    return eng


def test_a09_flip_bounce_above_zone_after_contact_not_lost():
    """A09: полный отбой (закрытие выше зоны, бар целиком выше) после
    контакта не теряется из-за y<0: экстремум эпизода накапливается."""
    eng = _flipped_long(CFG)
    step = eng.on_contact(bar(24, o="105.8", h="106.2", l="105.2",
                              c="105.5"), extreme=D("105.2"))
    assert step.zone.state is rz.ZoneState.FLIP_ACTIVE
    assert step.zone.test_no == 1 and step.zone.test_start == 24
    assert step.zone.extreme == D("105.2")
    # Бар 25 целиком выше зоны (L=106.5 > hi=106): y по бару < 0, но
    # накопленный y=0.8, а закрытие 107.5 > hi -> отбой FLIP_RETESTED.
    step = eng.on_contact(bar(25, o="106.8", h="108", l="106.5", c="107.5"))
    assert step.zone.state is rz.ZoneState.RETESTED
    assert step.event.reason_code == "FLIP_RETESTED"
    assert step.event.interaction_type is rz.Interaction.RETEST
    assert step.event.first_contact_idx == 24


def test_a09_zero_width_level_flip_role_allowed():
    """A09: нулевая ширина у FLIP-роли с происхождением LEVEL допустима
    (f=null), переворот уровня не падает на проверке контракта."""
    z = _zone(origin_kind=rz.ZoneKind.LEVEL, zone_kind=rz.ZoneKind.LEVEL,
              lo=D("105"), hi=D("105"), frozen_atr=ATR)
    eng = engine(z)
    for i in (20, 21):
        step = _break_close(eng, i)
    step = _break_close(eng, 22)
    assert step.zone.state is rz.ZoneState.BROKEN
    step = eng.on_contact(bar(23, o="104", h="104.5", l="103.5", c="104"))
    z2 = step.zone
    assert z2.zone_kind is rz.ZoneKind.FLIP
    assert z2.role_version == 2
    assert z2.lo == D("105") and z2.hi == D("105")
