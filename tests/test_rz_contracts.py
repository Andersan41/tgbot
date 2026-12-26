"""T0A · test_rz_contracts: контракты разделов 1–2 (изоляция импорта,
RangeZoneConfig, неизменяемые записи, сериализация, граничные значения)."""
import hashlib
import importlib.util
import json
import os
import sys
from datetime import datetime, timezone

import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)


def _load_rz_isolated():
    """Изолированная загрузка подпакета (раздел 1.2 ТЗ): по пути, без
    родительского пакета market_structure и глобального config.
    Восстановление sys.modules — в finally."""
    pkg_dir = os.path.join(ROOT, "market_structure", "range_zones")
    init_path = os.path.join(pkg_dir, "__init__.py")
    name = "_rz_isolated"
    spec = importlib.util.spec_from_file_location(
        name, init_path, submodule_search_locations=[str(pkg_dir)])
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    before = set(sys.modules)
    sys.modules[name] = mod
    try:
        spec.loader.exec_module(mod)
        new = set(sys.modules) - before
        # Ни config, ни родительский пакет не должны были загрузиться.
        assert not any(m == "config" or m.startswith("config.")
                       for m in new), f"config loaded: {new}"
        assert not any(m == "market_structure"
                       or m.startswith("market_structure.") for m in new), \
            f"parent package loaded: {new}"
        return mod
    finally:
        for k in [k for k in sys.modules
                  if k == name or k.startswith(name + ".")]:
            del sys.modules[k]
        # Подстраховка: убрать всё новое из закрытых пространств имён.
        for k in [k for k in sys.modules
                  if k not in before and (k == "config"
                                          or k.startswith("config.")
                                          or k == "market_structure"
                                          or k.startswith("market_structure."))]:
            del sys.modules[k]


rz = _load_rz_isolated()
D = __import__("decimal").Decimal

CFG = rz.RangeZoneConfig(tick_size=D("0.01"))


# ------------------------------------------------------- изоляция импорта

def test_isolated_import_no_side_effects():
    mod = _load_rz_isolated()
    assert len(mod.__all__) >= 60
    # Повторная загрузка идентична.
    mod2 = _load_rz_isolated()
    assert mod.__all__ == mod2.__all__


def test_package_exports_match_modules():
    for attr in ("RangeZoneConfig", "Bar", "RangeEngine",
                 "ZoneLifecycleEngine", "CandleVolumeEvaluator",
                 "TimeGapsState"):
        assert hasattr(rz, attr), attr


# --------------------------------------------------------- RangeZoneConfig

def test_config_field_count_and_required_tick():
    import dataclasses
    fields = dataclasses.fields(rz.RangeZoneConfig)
    assert len(fields) == 107
    with pytest.raises(TypeError):
        rz.RangeZoneConfig()          # tick_size обязателен
    cfg = rz.RangeZoneConfig(tick_size=D("0.01"))
    assert cfg.atr_len == 14
    assert cfg.d1_gap_reset_bars_15m == 16
    assert cfg.w1_gap_reset_bars_15m == 96
    assert cfg.htf_min_completeness == D("0.95")
    assert cfg.detect_time_gaps is True


@pytest.mark.parametrize("kwargs,code", [
    ({"tick_size": D("0")}, "RZ_BAD_TICK"),
    ({"tick_size": D("-1")}, "RZ_BAD_TICK"),
    ({"tick_size": D("0.01"), "retest_fill_max": D("0.4")},
     "RZ_BAD_DEPTH"),
    ({"tick_size": D("0.01"), "retest_tol_atr": D("0.07")},
     "RZ_BAD_TOLERANCE"),
    ({"tick_size": D("0.01"), "retest_fill_max": D("0.5"),
      "retest_tol_atr": D("0.10")}, "RZ_DISCONTINUOUS_RETEST"),
    ({"tick_size": D("0.01"), "detect_time_gaps": False}, "RZ_GAP_POLICY"),
    ({"tick_size": D("0.01"), "d1_gap_reset_bars_15m": 15}, "RZ_GAP_POLICY"),
    ({"tick_size": D("0.01"), "htf_min_completeness": D("0.9")},
     "RZ_GAP_POLICY"),
    ({"tick_size": D("0.01"), "atr_len": 15}, "RZ_BAD_VALUE"),
    ({"tick_size": D("0.01"), "max_dev_bars": 5}, "RZ_BAD_VALUE"),
    ({"tick_size": D("0.01"), "volume_mode": "climax"}, "RZ_BAD_VALUE"),
    ({"tick_size": D("0.01"), "atr_len": "14"}, "RZ_BAD_TYPE"),
    ({"tick_size": D("0.01"), "close_third": 1}, "RZ_BAD_TYPE"),
    # float вместо Decimal в обязательном поле
    ({"tick_size": 0.01}, "RZ_DECIMAL_REQUIRED"),
    # неизвестный ключ
    ({"tick_size": D("0.01"), "no_such_field": 1}, None),
])
def test_config_negative_examples(kwargs, code):
    if code is None:
        with pytest.raises(TypeError):
            rz.RangeZoneConfig(**kwargs)
        return
    with pytest.raises(ValueError) as ei:
        rz.RangeZoneConfig(**kwargs)
    assert ei.value.args[0] == code


def test_config_contradictions():
    with pytest.raises(ValueError) as ei:
        rz.RangeZoneConfig(tick_size=D("0.01"),
                           bos_ref="wick_full_body",
                           gap_bos="require_cross")
    assert ei.value.args[0] == "RZ_INCOMPATIBLE_BOS"
    with pytest.raises(ValueError) as ei:
        rz.RangeZoneConfig(tick_size=D("0.01"),
                           entry_mode="h1_close",
                           h1_ob_entry="limit")
    assert ei.value.args[0] == "RZ_BAD_H1_ENTRY"
    with pytest.raises(ValueError) as ei:
        rz.RangeZoneConfig(tick_size=D("0.01"),
                           entry_mode="h1_edge",
                           h1_ob_entry="reaction_close")
    assert ei.value.args[0] == "RZ_BAD_H1_ENTRY"


def test_config_frozen_and_matrix_defaults():
    import dataclasses
    assert all(f.init for f in dataclasses.fields(rz.RangeZoneConfig))
    with pytest.raises(Exception):
        CFG.atr_len = 10          # frozen
    # Все значения по умолчанию входят в матрицу 2.2.
    for f in dataclasses.fields(rz.RangeZoneConfig):
        allowed = rz.MATRIX_ALLOWED.get(f.name)
        if allowed is None:
            continue
        assert getattr(CFG, f.name) in allowed, f.name


def test_matrix_keys_are_real_fields():
    """Каждый ключ матрицы 2.2 — реальное поле dataclass; покрытие полей
    полное (106 полей + tick_size вне матрицы)."""
    import dataclasses
    names = {f.name for f in dataclasses.fields(rz.RangeZoneConfig)}
    assert set(rz.MATRIX_ALLOWED) == names - {"tick_size"}
    assert len(names) == 107


@pytest.mark.parametrize("name,bad,code", [
    # False == D(0) и True == D(1): bool проходил в слоты Decimal.
    ("sweep_min_atr", False, "RZ_BAD_VALUE"),
    ("pullback_frac", False, "RZ_BAD_VALUE"),
    ("eq_band", False, "RZ_BAD_VALUE"),
    ("fvg_min_pct", False, "RZ_BAD_VALUE"),
    ("fvg_min_atr", False, "RZ_BAD_VALUE"),
    ("min_body_ratio", False, "RZ_BAD_VALUE"),
    ("sl_buf_atr", False, "RZ_BAD_VALUE"),
    ("break_buf_atr", False, "RZ_BAD_VALUE"),
    ("bos_buf_atr", False, "RZ_BAD_VALUE"),
    ("left_interaction_tol_atr", False, "RZ_BAD_VALUE"),
    ("anchor_min_fill", False, "RZ_BAD_VALUE"),
    ("sweep_min_frac", False, "RZ_BAD_VALUE"),
    ("entry_fill_frac", True, "RZ_BAD_VALUE"),
    ("entry_fill_frac", False, "RZ_BAD_VALUE"),
    ("min_rr", True, "RZ_BAD_VALUE"),
    ("vol_mult", True, "RZ_BAD_VALUE"),
    ("min_stop_atr", True, "RZ_BAD_VALUE"),
    ("max_fib_depth", True, "RZ_BAD_VALUE"),
    ("impulse_atr", True, "RZ_BAD_VALUE"),
    ("h4_bos_buf_atr", False, "RZ_BAD_VALUE"),
    # Целые поля ловит строгая проверка типа ещё до матрицы.
    ("order_ttl", True, "RZ_BAD_TYPE"),
    ("max_dev_bars", True, "RZ_BAD_TYPE"),
    # Обязательный Decimal и поля, проверяемые до матрицы.
    ("tick_size", False, "RZ_DECIMAL_REQUIRED"),
    ("retest_fill_max", False, "RZ_DECIMAL_REQUIRED"),
    ("retest_tol_atr", False, "RZ_DECIMAL_REQUIRED"),
    ("htf_min_completeness", False, "RZ_DECIMAL_REQUIRED"),
])
def test_config_rejects_bool_in_decimal_matrix_slots(name, bad, code):
    """A01: равенство Python не пропускает bool вместо Decimal/целого."""
    kw = {name: bad} if name == "tick_size" else \
        {"tick_size": D("0.01"), name: bad}
    with pytest.raises(ValueError) as ei:
        rz.RangeZoneConfig(**kw)
    assert ei.value.args[0] == code


# Снятие противоречий 2.1, чтобы штатное значение можно было подставить
# в одиночку (иначе сработает _validate_contradictions, а не матрица).
_MATRIX_EXTRA_KW = {
    ("h1_ob_entry", "reaction_close"): {"entry_mode": "h1_close"},
    ("entry_mode", "h1_close"): {"h1_ob_entry": "reaction_close"},
    ("retest_fill_max", D("0.25")): {"retest_tol_atr": D("0")},
    ("retest_fill_max", D("0.5")): {"retest_tol_atr": D("0")},
}


def test_matrix_all_allowed_values_accepted():
    """A01 (положительный): строгая проверка типа не отвергает ни одного
    значения из матрицы 2.2 — валидные типы проходят."""
    for name, allowed in rz.MATRIX_ALLOWED.items():
        if name == "tick_size":
            continue
        for v in allowed:
            kw = {name: v}
            kw.update(_MATRIX_EXTRA_KW.get((name, v), {}))
            try:
                rz.RangeZoneConfig(tick_size=D("0.01"), **kw)
            except ValueError as e:                       # pragma: no cover
                pytest.fail(f"{name}={v!r} отклонено: {e.args[0]}")


# ------------------------------------------------------------ перечисления

def test_enum_values_exact():
    assert rz.TF.M15.value == "15m"
    assert rz.TF.H1.value == "1h"
    assert rz.TF.H4.value == "4h"
    assert rz.TF.D1.value == "1d"
    assert rz.TF.W1.value == "1w"
    assert rz.RangeState.INVALIDATED.value == "RANGE_INVALIDATED"
    assert rz.RangeState.SEEK.value == "SEEK"
    assert rz.ZoneState.PARTIAL.value == "MITIGATED_PARTIAL"
    assert rz.ZoneState.RECLAIMED.value == "SWEPT_AND_RECLAIMED"
    assert rz.ZoneState.BROKEN.value == "BREAK_CONFIRMED"
    assert rz.Interaction.DEV.value == "DEVIATION_RECLAIM"
    assert rz.Interaction.RANGE_DEV.value == "RANGE_DEVIATION_RECLAIM"
    assert rz.ZoneKind.EDGE.value == "DR_EDGE"
    assert rz.ZoneKind.FLIP.value == "FLIP_ZONE"
    assert rz.Scenario.ICT.value == "ICT_REVERSAL"
    assert rz.Mode.SHADOW.value == "shadow"
    assert rz.Decision.WOULDBLOCK.value == "WOULD_BLOCK"
    assert rz.Entry.NEXT_OPEN.value == "next_15m_open"
    assert rz.EXPECTED_15M == {rz.TF.M15: 1, rz.TF.H1: 4, rz.TF.H4: 16,
                               rz.TF.D1: 96, rz.TF.W1: 672}


# ------------------------------------------------------- неизменяемые записи

def _bar(**over):
    tf = over.get("tf", rz.TF.H1)
    idx = over.get("idx", 10)
    start = rz.utc(1970, 1, 5) if tf is rz.TF.W1 else rz.utc(1970, 1, 1)
    base = dict(symbol="BTC/USDT", tf=tf, idx=idx,
                open_ts=start + rz.TF_DURATION[tf] * idx,
                o=D("100"), h=D("101"), l=D("99"), c=D("100.5"),
                v=D("10"), present_15m=4)
    base.update(over)
    return rz.Bar(**base)


def test_bar_validation():
    b = _bar()
    assert b.h == D("101")
    with pytest.raises(ValueError) as ei:
        _bar(o=D("102"))                    # o > h
    assert ei.value.args[0] == "RZ_BAD_PRICE_ORDER"
    with pytest.raises(ValueError) as ei:
        _bar(c=D("0"))
    assert ei.value.args[0] == "RZ_BAD_PRICE"
    with pytest.raises(ValueError) as ei:
        _bar(v=D("-1"))
    assert ei.value.args[0] == "RZ_BAD_VOLUME"
    # 1h всегда ровно 4 слота; частичный бар запрещён.
    with pytest.raises(ValueError) as ei:
        _bar(present_15m=3)
    assert ei.value.args[0] == "RZ_BAD_SLOT_COUNT"
    with pytest.raises(ValueError) as ei:
        _bar(present_15m=4, partial_htf_bucket=True)
    assert ei.value.args[0] == "RZ_BAD_SLOT_COUNT"
    # 1d: 95/96 частичный допустим с флагом, 96/96 — без флага.
    d1_ok = _bar(tf=rz.TF.D1, present_15m=95, partial_htf_bucket=True)
    assert d1_ok.partial_htf_bucket is True
    d1_full = _bar(tf=rz.TF.D1, present_15m=96)
    assert d1_full.partial_htf_bucket is False
    with pytest.raises(ValueError) as ei:
        _bar(tf=rz.TF.D1, present_15m=95)   # флаг обязателен
    assert ei.value.args[0] == "RZ_PARTIAL_REQUIRED"
    with pytest.raises(ValueError) as ei:
        _bar(tf=rz.TF.D1, present_15m=97)
    assert ei.value.args[0] == "RZ_BAD_SLOT_COUNT"
    with pytest.raises(ValueError) as ei:
        _bar(idx=-1)
    assert ei.value.args[0] == "RZ_BAD_INDEX"


def test_bar_partial_htf_thresholds():
    """A01 (2.1 п.3): ниже 95% слотов (D1<92, W1<639) — RZ_HTF_INSUFFICIENT
    без Bar независимо от флага; границы 92/96 и 639/672 строго."""
    # 1d: порог 0.95·96 = 91.2 -> 91 отклоняется, 92 принимается.
    with pytest.raises(ValueError) as ei:
        _bar(tf=rz.TF.D1, present_15m=91, partial_htf_bucket=True)
    assert ei.value.args[0] == "RZ_HTF_INSUFFICIENT"
    # Флаг не спасает ниже порога и не требуется для рассмотрения порога.
    with pytest.raises(ValueError) as ei:
        _bar(tf=rz.TF.D1, present_15m=91)
    assert ei.value.args[0] == "RZ_HTF_INSUFFICIENT"
    d1_ok = _bar(tf=rz.TF.D1, present_15m=92, partial_htf_bucket=True)
    assert d1_ok.present_15m == 92 and d1_ok.partial_htf_bucket is True
    # 96/96 полный: с флагом — ошибка, без флага — норма.
    _bar(tf=rz.TF.D1, present_15m=96)
    with pytest.raises(ValueError) as ei:
        _bar(tf=rz.TF.D1, present_15m=96, partial_htf_bucket=True)
    assert ei.value.args[0] == "RZ_BAD_SLOT_COUNT"
    with pytest.raises(ValueError) as ei:
        _bar(tf=rz.TF.D1, present_15m=97, partial_htf_bucket=True)
    assert ei.value.args[0] == "RZ_BAD_SLOT_COUNT"
    # 1w: порог 0.95·672 = 638.4 -> 638 отклоняется, 639 принимается.
    with pytest.raises(ValueError) as ei:
        _bar(tf=rz.TF.W1, present_15m=638, partial_htf_bucket=True)
    assert ei.value.args[0] == "RZ_HTF_INSUFFICIENT"
    _bar(tf=rz.TF.W1, present_15m=639, partial_htf_bucket=True)
    _bar(tf=rz.TF.W1, present_15m=672)
    with pytest.raises(ValueError) as ei:
        _bar(tf=rz.TF.W1, present_15m=672, partial_htf_bucket=True)
    assert ei.value.args[0] == "RZ_BAD_SLOT_COUNT"
    with pytest.raises(ValueError) as ei:
        _bar(tf=rz.TF.W1, present_15m=673, partial_htf_bucket=True)
    assert ei.value.args[0] == "RZ_BAD_SLOT_COUNT"
    # Нижняя граница диапазона счётчика.
    with pytest.raises(ValueError) as ei:
        _bar(tf=rz.TF.D1, present_15m=-1, partial_htf_bucket=True)
    assert ei.value.args[0] == "RZ_BAD_SLOT_COUNT"


def test_bar_partial_flag_type_strict():
    """A01: partial_htf_bucket — строго bool, никаких truthy-значений."""
    with pytest.raises(ValueError) as ei:
        _bar(tf=rz.TF.D1, present_15m=95, partial_htf_bucket=1)
    assert ei.value.args[0] == "RZ_BAD_TYPE"
    with pytest.raises(ValueError) as ei:
        _bar(tf=rz.TF.D1, present_15m=95, partial_htf_bucket="yes")
    assert ei.value.args[0] == "RZ_BAD_TYPE"
    with pytest.raises(ValueError) as ei:
        _bar(present_15m=4, partial_htf_bucket="yes")
    assert ei.value.args[0] == "RZ_BAD_TYPE"


def test_naive_datetime_rejected():
    with pytest.raises(ValueError) as ei:
        _bar(open_ts=datetime(2026, 1, 5, 10))     # без tzinfo
    assert ei.value.args[0] == "RZ_NAIVE_TIME"


# Индексы слотов 1h нумеруются от 01.01.1970 UTC (2.1 п.5):
# open(491001) = 2026-01-05 09:00 -> закрытие 10:00.
IDX_10 = 491001


def _stamp(**over):
    base = dict(symbol="BTC/USDT", tf=rz.TF.H1, created_idx=3,
                observed_idx=IDX_10,
                observed_at_utc=rz.utc(2026, 1, 5, 10),
                as_of_utc=rz.utc(2026, 1, 5, 10),
                segment_id="seg", config_hash="abc")
    base.update(over)
    return rz.Stamp(**base)


def test_stamp_ordering():
    _stamp()
    with pytest.raises(ValueError) as ei:
        _stamp(observed_idx=2)            # created > observed
    assert ei.value.args[0] == "RZ_BAD_INDEX_ORDER"
    with pytest.raises(ValueError) as ei:
        _stamp(as_of_utc=rz.utc(2026, 1, 5, 9))
    assert ei.value.args[0] == "RZ_TIME_ORDER"


def test_stamp_index_utc_consistency():
    """A01 (2.1 п.5): observed_at_utc == open(observed_idx)+duration(tf)
    <= as_of_utc. Неверный индекс при правильном UTC отклоняется."""
    _stamp()                               # согласованный случай
    # 491000 закрывается в 09:00, а запись наблюдалась в 10:00.
    with pytest.raises(ValueError) as ei:
        _stamp(observed_idx=491000)
    assert ei.value.args[0] == "RZ_INDEX_TIME_MISMATCH"
    # Время наблюдения вне сетки закрытия бара: 10:30 != open+1h.
    with pytest.raises(ValueError) as ei:
        _stamp(observed_at_utc=rz.utc(2026, 1, 5, 10, 30),
               as_of_utc=rz.utc(2026, 1, 5, 11))
    assert ei.value.args[0] == "RZ_INDEX_TIME_MISMATCH"
    # Порядок времени проверяется раньше расхождения индекса и времени.
    with pytest.raises(ValueError) as ei:
        _stamp(observed_idx=491000, as_of_utc=rz.utc(2026, 1, 5, 9))
    assert ei.value.args[0] == "RZ_TIME_ORDER"
    # Неделя нумеруется от 05.01.1970: индекс 0 закрывается 12.01.1970.
    _stamp(tf=rz.TF.W1, created_idx=0, observed_idx=0,
           observed_at_utc=rz.utc(1970, 1, 12),
           as_of_utc=rz.utc(1970, 1, 12))
    with pytest.raises(ValueError) as ei:
        _stamp(tf=rz.TF.W1, created_idx=0, observed_idx=1,
               observed_at_utc=rz.utc(1970, 1, 12),
               as_of_utc=rz.utc(1970, 1, 12))
    assert ei.value.args[0] == "RZ_INDEX_TIME_MISMATCH"
    # created_idx/observed_idx обязаны быть целыми, а не bool.
    with pytest.raises(ValueError) as ei:
        _stamp(created_idx=True)
    assert ei.value.args[0] == "RZ_BAD_INDEX"
    # Флаг частичной корзины — строго bool.
    with pytest.raises(ValueError) as ei:
        _stamp(partial_htf_bucket=1)
    assert ei.value.args[0] == "RZ_BAD_TYPE"


def _snap_kwargs(**over):
    base = dict(symbol="BTC/USDT", tf=rz.TF.H1, created_idx=1,
                observed_idx=IDX_10,
                observed_at_utc=rz.utc(2026, 1, 5, 10),
                as_of_utc=rz.utc(2026, 1, 5, 10),
                segment_id="seg", config_hash="abc",
                range_id="r1", version=1, state=rz.RangeState.ACTIVE,
                side=rz.Side.LONG, parent_ref=None,
                dr_low=D("100"), dr_high=D("106"), eq=D("103"),
                anchor_ref_ts=rz.utc(2026, 1, 5, 5),
                low_idx=1, high_idx=2, bos_idx=3,
                left_low_id=None, left_high_id=None,
                pending_since=3, expires_idx=None, transition=None,
                cause_id="c1")
    base.update(over)
    return base


def _snap(**over):
    return rz.RangeSnapshot(**_snap_kwargs(**over))


def test_snapshot_active_requires_eq():
    snap = _snap_kwargs()
    rz.RangeSnapshot(**snap)
    # Отклонение на один тик в eq -> ошибка.
    with pytest.raises(ValueError) as ei:
        rz.RangeSnapshot(**{**snap, "eq": D("103.01")})
    assert ei.value.args[0] == "RZ_BAD_EQ"
    # eq с точностью до тика возвращает тот же результат (деление без потерь).
    s2 = rz.RangeSnapshot(**{**snap, "dr_low": D("100"), "dr_high": D("106"),
                             "eq": D("103")})
    assert s2.eq * 2 == s2.dr_low + s2.dr_high
    # Инвертированные границы недопустимы ни в одном состоянии.
    with pytest.raises(ValueError) as ei:
        rz.RangeSnapshot(**{**snap, "state": rz.RangeState.SEEK,
                            "dr_low": D("106"), "dr_high": D("100"),
                            "eq": None})
    assert ei.value.args[0] == "RZ_BAD_RANGE"
    # ACTIVE без границ.
    with pytest.raises(ValueError) as ei:
        rz.RangeSnapshot(**{**snap, "dr_low": None, "dr_high": None,
                            "eq": None})
    assert ei.value.args[0] == "RZ_RANGE_BOUNDS_REQUIRED"
    # Версия >= 1.
    with pytest.raises(ValueError) as ei:
        rz.RangeSnapshot(**{**snap, "version": 0})
    assert ei.value.args[0] == "RZ_BAD_VERSION"


def test_snapshot_string_enum_bypass_rejected():
    """A01: строковые перечисления не обходят проверки через is-сравнение
    (строка 'ACTIVE' раньше миновала ветвь обязательных полей)."""
    snap = _snap_kwargs()
    # Строка вместо RangeState: ветвь ACTIVE не должна срабатывать молча.
    with pytest.raises(ValueError) as ei:
        rz.RangeSnapshot(**{**snap, "state": "ACTIVE", "dr_low": None,
                            "dr_high": None, "eq": None})
    assert ei.value.args[0] == "RZ_BAD_TYPE"
    with pytest.raises(ValueError) as ei:
        rz.RangeSnapshot(**{**snap, "side": "LONG"})
    assert ei.value.args[0] == "RZ_BAD_TYPE"
    with pytest.raises(ValueError) as ei:
        rz.RangeSnapshot(**{**snap, "transition": "CONTACT"})
    assert ei.value.args[0] == "RZ_BAD_TYPE"


def test_snapshot_active_requires_side():
    """A01 (2.3): ACTIVE без обязательной стороны не допускается;
    нерабочие состояния могут быть без стороны."""
    with pytest.raises(ValueError) as ei:
        _snap(side=None)
    assert ei.value.args[0] == "RZ_RANGE_SIDE_REQUIRED"
    seek = _snap(state=rz.RangeState.SEEK, side=None, dr_low=None,
                 dr_high=None, eq=None, pending_since=None)
    assert seek.state is rz.RangeState.SEEK and seek.side is None


def _zone_kwargs(**over):
    base = dict(symbol="BTC/USDT", tf=rz.TF.H1, created_idx=1,
                observed_idx=IDX_10,
                observed_at_utc=rz.utc(2026, 1, 5, 10),
                as_of_utc=rz.utc(2026, 1, 5, 10),
                segment_id="seg", config_hash="abc", zone_id="z1",
                role_version=1, origin_kind=rz.ZoneKind.OB,
                zone_kind=rz.ZoneKind.OB, side=rz.Side.LONG,
                state=rz.ZoneState.ACTIVE, lo=D("104"), hi=D("106"),
                anchor_ref_ts=rz.utc(2026, 1, 5, 5), source_indices=(1, 2),
                range_ref=None, first_active_idx=1, expires_idx=121,
                test_no=0, test_start=None, deviation_start=None,
                extreme=None, frozen_atr=None, break_run=0, break_idx=None,
                rearmed=False)
    base.update(over)
    return base


def test_zone_geometry():
    z = _zone_kwargs()
    rz.ZoneObject(**z)
    with pytest.raises(ValueError) as ei:
        rz.ZoneObject(**{**z, "lo": D("106"), "hi": D("104")})
    assert ei.value.args[0] == "RZ_BAD_ZONE_GEOMETRY"
    # LEVEL — нулевая ширина допустима (с тем же происхождением), OB — нет.
    rz.ZoneObject(**{**z, "origin_kind": rz.ZoneKind.LEVEL,
                     "zone_kind": rz.ZoneKind.LEVEL,
                     "lo": D("105"), "hi": D("105")})
    with pytest.raises(ValueError) as ei:
        rz.ZoneObject(**{**z, "lo": D("105"), "hi": D("105")})
    assert ei.value.args[0] == "RZ_BAD_ZONE_GEOMETRY"
    with pytest.raises(ValueError) as ei:
        rz.ZoneObject(**{**z, "frozen_atr": D("0")})
    assert ei.value.args[0] == "RZ_BAD_ATR"


def test_zone_string_enum_bypass_rejected():
    """A01: строковые перечисления ZoneObject отклоняются до геометрии
    (строка 'LEVEL' миновала проверку нулевой ширины через in)."""
    z = _zone_kwargs()
    for field_name, s in (("origin_kind", "OB"), ("zone_kind", "OB"),
                          ("side", "LONG"), ("state", "ACTIVE")):
        with pytest.raises(ValueError) as ei:
            rz.ZoneObject(**{**z, field_name: s})
        assert ei.value.args[0] == "RZ_BAD_TYPE", field_name
    # Нулевая ширина со строковым kind не должна проходить как LEVEL.
    with pytest.raises(ValueError) as ei:
        rz.ZoneObject(**{**z, "zone_kind": "LEVEL",
                         "lo": D("105"), "hi": D("105")})
    assert ei.value.args[0] == "RZ_BAD_TYPE"
    # Строгие типы индексов и счётчиков.
    with pytest.raises(ValueError) as ei:
        rz.ZoneObject(**{**z, "first_active_idx": True})
    assert ei.value.args[0] == "RZ_BAD_TYPE"


def test_filter_decision_plan_ref():
    base = dict(symbol="BTC/USDT", tf=rz.TF.H1, created_idx=1,
                observed_idx=IDX_10,
                observed_at_utc=rz.utc(2026, 1, 5, 10),
                as_of_utc=rz.utc(2026, 1, 5, 10),
                segment_id="seg", config_hash="abc",
                candidate_id="cand1", stage="pre_entry",
                filter_id="RZ_FILTER_MIN_RR", mode=rz.Mode.SHADOW,
                result=rz.Decision.WOULDBLOCK, reason_code="RZ_MIN_RR",
                measured=D("1.4"), threshold=D("1.5"),
                would_block=True, blocks_live=False,
                synthetic_plan=True, plan_ref=None)
    with pytest.raises(ValueError) as ei:
        rz.FilterDecision(**base)
    assert ei.value.args[0] == "RZ_PLAN_REF_REQUIRED"
    fd = rz.FilterDecision(**{**base, "plan_ref": "plan1"})
    assert fd.would_block is True
    with pytest.raises(ValueError) as ei:
        rz.FilterDecision(**{**base, "plan_ref": "p", "would_block": 1})
    assert ei.value.args[0] == "RZ_BAD_TYPE"


# ------------------------------------------------------------ сериализация

def test_canonical_json_rules():
    s = rz.canonical_json({"b": D("0.50"), "a": rz.TF.H4,
                           "t": rz.utc(2026, 1, 2, 3, 4, 5)})
    assert s == '{"a":"4h","b":"0.5","t":"2026-01-02T03:04:05Z"}'
    # Ноль канонически "0"; экспонициальный вид исключён.
    assert rz.canonical_json(D("0")) == '"0"'
    assert rz.canonical_json(D("1E+2")) == '"100"'
    assert rz.canonical_json(D("-0.000001")) == '"-0.000001"'
    # Микросекунды сохраняются.
    assert rz.canonical_json(rz.utc(2026, 1, 2, 3, 4, 5)
                             .replace(microsecond=123456)).endswith(
                                 '.123456Z"')
    # Float в каноническом представлении запрещён.
    with pytest.raises(ValueError) as ei:
        rz.canonical_json({"x": 1.5})
    assert ei.value.args[0] == "RZ_FLOAT_IN_CANONICAL"
    # Неконечный Decimal запрещён.
    with pytest.raises(ValueError) as ei:
        rz.canonical_json(D("NaN"))
    assert ei.value.args[0] == "RZ_NONFINITE_JSON"
    # Сортировка ключей и плотные разделители.
    assert rz.canonical_json({"z": 1, "a": 2, "m": 3}) == \
        '{"a":2,"m":3,"z":1}'


def test_record_id_sha256_stable():
    ident = rz.record_id("range", "BTC/USDT", "1h", "seg", "LONG")
    assert len(ident) == 64
    assert all(c in "0123456789abcdef" for c in ident)
    # Детерминировано и не зависит от hash() процесса.
    assert ident == rz.record_id("range", "BTC/USDT", "1h", "seg", "LONG")
    assert ident != rz.record_id("range", "BTC/USDT", "1h", "seg", "SHORT")
    # Соответствует sha256 канонического UTF-8.
    payload = rz.canonical_json(
        ["range", "BTC/USDT", "1h", "seg", "LONG"]).encode("utf-8")
    assert ident == hashlib.sha256(payload).hexdigest()
    # Один тик в числе меняет идентификатор.
    assert rz.record_id(D("100")) != rz.record_id(D("100.01"))


def test_canonical_enum_and_tuple():
    s = rz.canonical_json([rz.Side.LONG, (rz.ZoneState.ACTIVE, D("1"))])
    assert s == '["LONG",["ACTIVE","1"]]'
    obj = rz.canonical_json({"k": rz.Mode.OFF, "n": None, "i": 3})
    assert json.loads(obj) == {"k": "off", "n": None, "i": 3}


def test_utc_helpers():
    t = rz.utc(2026, 3, 1, 2, 30)
    assert t.tzinfo is not None and t.utcoffset().total_seconds() == 0
    assert rz.floor_15m_utc(t) == rz.utc(2026, 3, 1, 2, 30)
    assert rz.floor_15m_utc(rz.utc(2026, 3, 1, 2, 44, 59)) == \
        rz.utc(2026, 3, 1, 2, 30)
    with pytest.raises(ValueError):
        rz.as_utc(datetime(2026, 1, 1))
    # duration по ТФ.
    assert rz.duration(rz.TF.W1).days == 7
    assert rz.duration("4h").total_seconds() == 4 * 3600


# ------------------------------------------- A01-PATCH: сетка, ACTIVE, роли

def _grid_open(idx, tf):
    start = rz.utc(1970, 1, 5) if tf is rz.TF.W1 else rz.utc(1970, 1, 1)
    return start + rz.TF_DURATION[tf] * idx


def _grid_bar(tf=rz.TF.H1, idx=10, **over):
    present = {rz.TF.M15: 1, rz.TF.H1: 4, rz.TF.H4: 16,
               rz.TF.D1: 96, rz.TF.W1: 672}[tf]
    base = dict(symbol="BTC/USDT", tf=tf, idx=idx,
                open_ts=_grid_open(idx, tf),
                o=D("100"), h=D("101"), l=D("99"), c=D("100.5"),
                v=D("10"), present_15m=present)
    base.update(over)
    return rz.Bar(**base)


def test_bar_index_time_grid_every_tf():
    """A01 (2.1 п.5): открытие бара совпадает с его абсолютным idx на
    сетке ТФ (эпоха 01.01.1970 UTC, для W1 — понедельник 05.01.1970).
    Неверное открытие H4/индекс отвергаются независимо от прочих полей."""
    assert _grid_bar(rz.TF.H1, 491001).open_ts == rz.utc(2026, 1, 5, 9)
    assert _grid_bar(rz.TF.H4, 2).open_ts == rz.utc(1970, 1, 1, 8)
    assert _grid_bar(rz.TF.D1, 0).open_ts == rz.utc(1970, 1, 1, 0)
    assert _grid_bar(rz.TF.W1, 0).open_ts == rz.utc(1970, 1, 5, 0)
    # H4, открытый в 10:00 вместо 08:00 (idx=2).
    with pytest.raises(ValueError) as ei:
        _grid_bar(rz.TF.H4, 2, open_ts=rz.utc(1970, 1, 1, 10))
    assert ei.value.args[0] == "RZ_INDEX_TIME_MISMATCH"
    # Верное время, но чужой idx.
    with pytest.raises(ValueError) as ei:
        _grid_bar(rz.TF.H4, 3, open_ts=rz.utc(1970, 1, 1, 8))
    assert ei.value.args[0] == "RZ_INDEX_TIME_MISMATCH"
    # H1 с idx на час меньше при том же открытии.
    with pytest.raises(ValueError) as ei:
        _grid_bar(rz.TF.H1, 491000, open_ts=rz.utc(2026, 1, 5, 9))
    assert ei.value.args[0] == "RZ_INDEX_TIME_MISMATCH"
    # D1 и W1: сдвиг на слот отвергается.
    with pytest.raises(ValueError) as ei:
        _grid_bar(rz.TF.D1, 1, open_ts=rz.utc(1970, 1, 1))
    assert ei.value.args[0] == "RZ_INDEX_TIME_MISMATCH"
    with pytest.raises(ValueError) as ei:
        _grid_bar(rz.TF.W1, 1, open_ts=rz.utc(1970, 1, 5))
    assert ei.value.args[0] == "RZ_INDEX_TIME_MISMATCH"
    # Порядок прежних проверок сохранён: naive -> RZ_NAIVE_TIME до сетки,
    # idx=-1 -> RZ_BAD_INDEX до сверки времени.
    with pytest.raises(ValueError) as ei:
        _grid_bar(rz.TF.H1, 10, open_ts=datetime(2026, 1, 5, 10))
    assert ei.value.args[0] == "RZ_NAIVE_TIME"
    with pytest.raises(ValueError) as ei:
        _grid_bar(rz.TF.H4, -1, open_ts=rz.utc(1970, 1, 1, 0))
    assert ei.value.args[0] == "RZ_BAD_INDEX"


def test_snapshot_active_requires_id_anchor_and_edges():
    """A01: публикуемая ACTIVE обязана иметь непустой range_id, опору
    (anchor_ref_ts либо обе левые ссылки) и оба индекса краёв. Прежние
    проверки стороны/границ/eq сохраняют приоритет."""
    snap = _snap_kwargs()
    snap["anchor_ref_ts"] = rz.utc(2026, 1, 5, 5)
    rz.RangeSnapshot(**snap)
    with pytest.raises(ValueError) as ei:
        rz.RangeSnapshot(**{**snap, "range_id": ""})
    assert ei.value.args[0] == "RZ_RANGE_ID_REQUIRED"
    with pytest.raises(ValueError) as ei:
        rz.RangeSnapshot(**{**snap, "anchor_ref_ts": None})
    assert ei.value.args[0] == "RZ_ANCHOR_REQUIRED"
    # Одной левой ссылки недостаточно.
    with pytest.raises(ValueError) as ei:
        rz.RangeSnapshot(**{**snap, "anchor_ref_ts": None,
                            "left_low_id": "a", "left_high_id": None})
    assert ei.value.args[0] == "RZ_ANCHOR_REQUIRED"
    # Обе левые ссылки заменяют anchor_ref_ts.
    rz.RangeSnapshot(**{**snap, "anchor_ref_ts": None,
                        "left_low_id": "a", "left_high_id": "b"})
    with pytest.raises(ValueError) as ei:
        rz.RangeSnapshot(**{**snap, "low_idx": None})
    assert ei.value.args[0] == "RZ_EDGE_IDX_REQUIRED"
    with pytest.raises(ValueError) as ei:
        rz.RangeSnapshot(**{**snap, "high_idx": None})
    assert ei.value.args[0] == "RZ_EDGE_IDX_REQUIRED"
    # Старые проверки срабатывают раньше новых кодов.
    with pytest.raises(ValueError) as ei:
        rz.RangeSnapshot(**{**snap, "range_id": "", "eq": D("103.01")})
    assert ei.value.args[0] == "RZ_BAD_EQ"
    with pytest.raises(ValueError) as ei:
        rz.RangeSnapshot(**{**snap, "range_id": "", "side": None})
    assert ei.value.args[0] == "RZ_RANGE_SIDE_REQUIRED"
    with pytest.raises(ValueError) as ei:
        rz.RangeSnapshot(**{**snap, "range_id": "",
                            "dr_low": None, "dr_high": None, "eq": None})
    assert ei.value.args[0] == "RZ_RANGE_BOUNDS_REQUIRED"
    # Не-ACTIVE снимок вправе не иметь ID/опоры/индексов.
    seek = _snap(state=rz.RangeState.SEEK, side=None, dr_low=None,
                 dr_high=None, eq=None, pending_since=None, range_id="",
                 anchor_ref_ts=None, low_idx=None, high_idx=None)
    assert seek.range_id == "" and seek.low_idx is None


def test_zone_role_version_and_time_order():
    """A01: validate_zone проверяет совместимость версии роли
    (происхождение, состояние, вид) и порядок сроков; нулевая ширина
    разрешена только LEVEL/DR_EDGE либо FLIP с таким происхождением."""
    z = _zone_kwargs()
    rz.ZoneObject(**z)                                # v1 OB/OB ACTIVE
    # role_version < 1.
    with pytest.raises(ValueError) as ei:
        rz.ZoneObject(**{**z, "role_version": 0})
    assert ei.value.args[0] == "RZ_ZONE_ROLE_INCOMPATIBLE"
    # v1: вид роли обязан совпадать с происхождением.
    with pytest.raises(ValueError) as ei:
        rz.ZoneObject(**{**z, "zone_kind": rz.ZoneKind.LEVEL})
    assert ei.value.args[0] == "RZ_ZONE_ROLE_INCOMPATIBLE"
    # v1: перевёрнутые состояния запрещены (общие WAIT_EXIT/EXPIRED можно).
    for st in (rz.ZoneState.FLIP_ACTIVE, rz.ZoneState.RETESTED,
               rz.ZoneState.INVALID):
        with pytest.raises(ValueError) as ei:
            rz.ZoneObject(**{**z, "state": st})
        assert ei.value.args[0] == "RZ_ZONE_ROLE_INCOMPATIBLE", st
    rz.ZoneObject(**{**z, "state": rz.ZoneState.WAIT_EXIT})
    rz.ZoneObject(**{**z, "state": rz.ZoneState.EXPIRED})
    # v2: перевёрнутые состояния обязаны нести обратный вид по таблице.
    v2 = {**z, "role_version": 2, "state": rz.ZoneState.FLIP_ACTIVE,
          "zone_kind": rz.ZoneKind.BREAKER, "side": rz.Side.SHORT}
    rz.ZoneObject(**v2)
    with pytest.raises(ValueError) as ei:
        rz.ZoneObject(**{**v2, "zone_kind": rz.ZoneKind.IFVG})
    assert ei.value.args[0] == "RZ_ZONE_ROLE_INCOMPATIBLE"
    for st in (rz.ZoneState.RETESTED, rz.ZoneState.INVALID):
        rz.ZoneObject(**{**v2, "state": st})
    rz.ZoneObject(**{**z, "role_version": 2,
                     "origin_kind": rz.ZoneKind.FVG,
                     "zone_kind": rz.ZoneKind.IFVG,
                     "state": rz.ZoneState.FLIP_ACTIVE})
    with pytest.raises(ValueError) as ei:
        rz.ZoneObject(**{**z, "role_version": 2,
                         "origin_kind": rz.ZoneKind.FVG,
                         "zone_kind": rz.ZoneKind.BREAKER,
                         "state": rz.ZoneState.FLIP_ACTIVE})
    assert ei.value.args[0] == "RZ_ZONE_ROLE_INCOMPATIBLE"
    # Нулевая ширина: LEVEL/EDGE или FLIP(ZERO-origin LEVEL/EDGE) только.
    rz.ZoneObject(**{**z, "origin_kind": rz.ZoneKind.LEVEL,
                     "zone_kind": rz.ZoneKind.LEVEL,
                     "lo": D("105"), "hi": D("105")})
    rz.ZoneObject(**{**z, "role_version": 2,
                     "origin_kind": rz.ZoneKind.LEVEL,
                     "zone_kind": rz.ZoneKind.FLIP,
                     "state": rz.ZoneState.FLIP_ACTIVE,
                     "lo": D("105"), "hi": D("105")})
    with pytest.raises(ValueError) as ei:
        rz.ZoneObject(**{**z, "role_version": 2,
                         "origin_kind": rz.ZoneKind.OB,
                         "zone_kind": rz.ZoneKind.FLIP,
                         "state": rz.ZoneState.FLIP_ACTIVE,
                         "lo": D("105"), "hi": D("105")})
    assert ei.value.args[0] == "RZ_BAD_ZONE_GEOMETRY"
    # Сроки: first_active_idx <= expires_idx; старт теста/девиации/пробоя
    # не раньше first_active_idx.
    with pytest.raises(ValueError) as ei:
        rz.ZoneObject(**{**z, "first_active_idx": 200, "expires_idx": 121})
    assert ei.value.args[0] == "RZ_ZONE_TIME_ORDER"
    with pytest.raises(ValueError) as ei:
        rz.ZoneObject(**{**z, "test_start": 0})
    assert ei.value.args[0] == "RZ_ZONE_TIME_ORDER"
    with pytest.raises(ValueError) as ei:
        rz.ZoneObject(**{**z, "deviation_start": 0})
    assert ei.value.args[0] == "RZ_ZONE_TIME_ORDER"
    with pytest.raises(ValueError) as ei:
        rz.ZoneObject(**{**z, "break_idx": 0})
    assert ei.value.args[0] == "RZ_ZONE_TIME_ORDER"
    # Граница включительно допустима.
    rz.ZoneObject(**{**z, "test_start": 1, "deviation_start": 1,
                     "break_idx": 1})


# ------------------------------------ R1-02: матрица совместимости ролей

_R1_V1_KINDS = (rz.ZoneKind.OB, rz.ZoneKind.FVG,
                rz.ZoneKind.LEVEL, rz.ZoneKind.EDGE)
_R1_V1_STATES = (rz.ZoneState.ACTIVE, rz.ZoneState.TESTED,
                 rz.ZoneState.PARTIAL, rz.ZoneState.DEVIATING,
                 rz.ZoneState.RECLAIMED, rz.ZoneState.BROKEN,
                 rz.ZoneState.WAIT_EXIT, rz.ZoneState.SUSPENDED,
                 rz.ZoneState.EXPIRED)
_R1_V2_STATES = (rz.ZoneState.FLIP_ACTIVE, rz.ZoneState.RETESTED,
                 rz.ZoneState.INVALID, rz.ZoneState.WAIT_EXIT,
                 rz.ZoneState.EXPIRED)
# Состояния исходной роли, недопустимые в v2 (WAIT_EXIT/EXPIRED общие).
_R1_V1_ONLY_STATES = (rz.ZoneState.ACTIVE, rz.ZoneState.TESTED,
                      rz.ZoneState.PARTIAL, rz.ZoneState.DEVIATING,
                      rz.ZoneState.RECLAIMED, rz.ZoneState.BROKEN,
                      rz.ZoneState.SUSPENDED)
_R1_V2_KIND = {rz.ZoneKind.OB: rz.ZoneKind.BREAKER,
               rz.ZoneKind.FVG: rz.ZoneKind.IFVG,
               rz.ZoneKind.LEVEL: rz.ZoneKind.FLIP,
               rz.ZoneKind.EDGE: rz.ZoneKind.FLIP}
_R1_OTHER_KINDS = tuple(k for k in rz.ZoneKind
                        if k not in _R1_V1_KINDS)   # IFVG, BREAKER, FLIP


@pytest.mark.parametrize("state", _R1_V1_STATES)
@pytest.mark.parametrize("origin", _R1_V1_KINDS)
def test_r102_v1_matrix_accepted(origin, state):
    """R1-02 (положительный): v1 — origin из {OB,FVG,LEVEL,EDGE},
    zone_kind == origin_kind, состояние исходной роли (в т.ч. общие
    WAIT_EXIT/EXPIRED)."""
    rz.ZoneObject(**_zone_kwargs(origin_kind=origin, zone_kind=origin,
                                 state=state))


@pytest.mark.parametrize("state", _R1_V2_STATES)
@pytest.mark.parametrize("origin", _R1_V1_KINDS)
def test_r102_v2_matrix_accepted(origin, state):
    """R1-02 (положительный): v2 — строгое отображение OB→BREAKER,
    FVG→IFVG, LEVEL/EDGE→FLIP и состояния перевёрнутой роли."""
    rz.ZoneObject(**_zone_kwargs(role_version=2, origin_kind=origin,
                                 zone_kind=_R1_V2_KIND[origin],
                                 state=state))


@pytest.mark.parametrize("state", _R1_V1_ONLY_STATES)
@pytest.mark.parametrize("origin", _R1_V1_KINDS)
def test_r102_v2_with_source_states_rejected(origin, state):
    """R1-02 (отрицательный): состояния исходной роли запрещены в v2."""
    with pytest.raises(ValueError) as ei:
        rz.ZoneObject(**_zone_kwargs(role_version=2, origin_kind=origin,
                                     zone_kind=_R1_V2_KIND[origin],
                                     state=state))
    assert ei.value.args[0] == "RZ_ZONE_ROLE_INCOMPATIBLE"


@pytest.mark.parametrize("state", (rz.ZoneState.FLIP_ACTIVE,
                                   rz.ZoneState.RETESTED,
                                   rz.ZoneState.INVALID))
@pytest.mark.parametrize("origin", _R1_V1_KINDS)
def test_r102_v1_with_flip_states_rejected(origin, state):
    """R1-02 (отрицательный): перевёрнутые состояния запрещены в v1."""
    with pytest.raises(ValueError) as ei:
        rz.ZoneObject(**_zone_kwargs(origin_kind=origin, zone_kind=origin,
                                     state=state))
    assert ei.value.args[0] == "RZ_ZONE_ROLE_INCOMPATIBLE"


@pytest.mark.parametrize("zone", tuple(k for k in rz.ZoneKind
                                       if k is not rz.ZoneKind.OB))
def test_r102_v1_kind_must_equal_origin(zone):
    """R1-02 (отрицательный): в v1 zone_kind обязан равняться
    происхождению (в т.ч. обратные виды IFVG/BREAKER/FLIP)."""
    with pytest.raises(ValueError) as ei:
        rz.ZoneObject(**_zone_kwargs(zone_kind=zone))
    assert ei.value.args[0] == "RZ_ZONE_ROLE_INCOMPATIBLE"


@pytest.mark.parametrize("origin", _R1_V1_KINDS)
@pytest.mark.parametrize("zone", rz.ZoneKind)
def test_r102_v2_strict_kind_mapping(origin, zone):
    """R1-02 (отрицательный): в v2 допустим ровно один вид роли на
    происхождение; любой другой (в т.ч. zone==origin) отклоняется."""
    if zone is _R1_V2_KIND[origin]:
        return                                  # положительный случай
    with pytest.raises(ValueError) as ei:
        rz.ZoneObject(**_zone_kwargs(role_version=2, origin_kind=origin,
                                     zone_kind=zone,
                                     state=rz.ZoneState.FLIP_ACTIVE))
    assert ei.value.args[0] == "RZ_ZONE_ROLE_INCOMPATIBLE"


@pytest.mark.parametrize("origin", _R1_OTHER_KINDS)
def test_r102_non_source_origin_rejected(origin):
    """R1-02 (отрицательный): IFVG/BREAKER/FLIP не бывают происхождением
    роли ни в v1, ни в v2 — вторая смена роли запрещена (3.4)."""
    with pytest.raises(ValueError) as ei:
        rz.ZoneObject(**_zone_kwargs(origin_kind=origin, zone_kind=origin))
    assert ei.value.args[0] == "RZ_ZONE_ROLE_INCOMPATIBLE"
    with pytest.raises(ValueError) as ei:
        rz.ZoneObject(**_zone_kwargs(role_version=2, origin_kind=origin,
                                     zone_kind=rz.ZoneKind.FLIP,
                                     state=rz.ZoneState.FLIP_ACTIVE))
    assert ei.value.args[0] == "RZ_ZONE_ROLE_INCOMPATIBLE"


@pytest.mark.parametrize("bad_version", (0, -1, 3))
def test_r102_role_version_out_of_range_rejected(bad_version):
    """R1-02: role_version строго int из {1, 2} (вторая смена роли
    запрещена 3.4); прочие значения, включая 3, отклоняются."""
    with pytest.raises(ValueError) as ei:
        rz.ZoneObject(**_zone_kwargs(role_version=bad_version,
                                     zone_kind=rz.ZoneKind.BREAKER,
                                     state=rz.ZoneState.FLIP_ACTIVE))
    assert ei.value.args[0] == "RZ_ZONE_ROLE_INCOMPATIBLE"


def test_r102_repro_ob_ifvg_v2_active_rejected():
    """R1-02 (репро аудита): origin_kind=OB, zone_kind=IFVG,
    role_version=2, state=ACTIVE раньше создавался без исключения —
    теперь отклоняется (и по виду, и по состоянию)."""
    with pytest.raises(ValueError) as ei:
        rz.ZoneObject(**_zone_kwargs(role_version=2,
                                     origin_kind=rz.ZoneKind.OB,
                                     zone_kind=rz.ZoneKind.IFVG,
                                     state=rz.ZoneState.ACTIVE))
    assert ei.value.args[0] == "RZ_ZONE_ROLE_INCOMPATIBLE"


def test_r102_strict_side_type_preserved():
    """R1-02.4: строгая проверка типа side сохранена — строка не проходит
    ни при каком role_version (новые поля в схему не добавляются)."""
    for rv in (1, 2):
        over = {"role_version": rv}
        if rv == 2:
            over.update(zone_kind=rz.ZoneKind.BREAKER,
                        state=rz.ZoneState.FLIP_ACTIVE)
        with pytest.raises(ValueError) as ei:
            rz.ZoneObject(**_zone_kwargs(side="LONG", **over))
        assert ei.value.args[0] == "RZ_BAD_TYPE"
