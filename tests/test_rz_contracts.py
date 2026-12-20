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
    base = dict(symbol="BTC/USDT", tf=rz.TF.H1, idx=10,
                open_ts=rz.utc(2026, 1, 5, 10),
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


def test_naive_datetime_rejected():
    with pytest.raises(ValueError) as ei:
        _bar(open_ts=datetime(2026, 1, 5, 10))     # без tzinfo
    assert ei.value.args[0] == "RZ_NAIVE_TIME"


def _stamp(**over):
    base = dict(symbol="BTC/USDT", tf=rz.TF.H1, created_idx=3,
                observed_idx=10,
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


def test_snapshot_active_requires_eq():
    snap = dict(symbol="BTC/USDT", tf=rz.TF.H1, created_idx=1,
                observed_idx=10,
                observed_at_utc=rz.utc(2026, 1, 5, 10),
                as_of_utc=rz.utc(2026, 1, 5, 10),
                segment_id="seg", config_hash="abc",
                range_id="r1", version=1, state=rz.RangeState.ACTIVE,
                side=rz.Side.LONG, parent_ref=None,
                dr_low=D("100"), dr_high=D("106"), eq=D("103"),
                anchor_ref_ts=None, low_idx=1, high_idx=2, bos_idx=3,
                left_low_id=None, left_high_id=None,
                pending_since=3, expires_idx=None, transition=None,
                cause_id="c1")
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


def test_zone_geometry():
    z = dict(symbol="BTC/USDT", tf=rz.TF.H1, created_idx=1,
             observed_idx=10,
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
    rz.ZoneObject(**z)
    with pytest.raises(ValueError) as ei:
        rz.ZoneObject(**{**z, "lo": D("106"), "hi": D("104")})
    assert ei.value.args[0] == "RZ_BAD_ZONE_GEOMETRY"
    # LEVEL — нулевая ширина допустима, OB — нет.
    rz.ZoneObject(**{**z, "zone_kind": rz.ZoneKind.LEVEL,
                     "lo": D("105"), "hi": D("105")})
    with pytest.raises(ValueError) as ei:
        rz.ZoneObject(**{**z, "lo": D("105"), "hi": D("105")})
    assert ei.value.args[0] == "RZ_BAD_ZONE_GEOMETRY"
    with pytest.raises(ValueError) as ei:
        rz.ZoneObject(**{**z, "frozen_atr": D("0")})
    assert ei.value.args[0] == "RZ_BAD_ATR"


def test_filter_decision_plan_ref():
    base = dict(symbol="BTC/USDT", tf=rz.TF.H1, created_idx=1,
                observed_idx=10,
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
