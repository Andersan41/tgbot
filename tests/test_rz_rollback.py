from decimal import Decimal as D

from test_rz_admission import ALTERNATE, Bench, candidate, CLEAR, STAMP, T


def test_partial_fill_keep_protection_request_only_own_remainder(tmp_path):
    b = Bench()
    with b.open() as lab:
        with lab._tx() as con:
            con.execute("""INSERT INTO orders(key,source,symbol,side,slot,state,risk,filled,protected)
                           VALUES('native','ICT',?,'SHORT',?,'OPEN','0.2','1',1)""",
                        (ALTERNATE, T.isoformat()))
        native = lab.snapshot()["orders"][0]
        assert lab.reserve(STAMP, CLEAR, (candidate(),)).reason == "RZ_RESERVED"
        lab.rehearse_handoff(STAMP, "one")
        assert lab.reconcile("one", filled=D(".4"), protected=True).reason == "RZ_PARTIAL"
        b.flags["RZ_ENABLED"] = False
        assert lab.heartbeat().reason == "RZ_REVOKED"
        assert lab.reconcile("native", filled=D(0), protected=False,
                             cancelled=True).reason == "RZ_RECONCILE_DENIED"
        before = lab.snapshot()["orders"]
        assert before[0] == native
        assert before[1]["cancel_requested"] and before[1]["protected"]
        assert before[1]["risk"] == "0.5"
        assert lab.reconcile("one", filled=D(".4"), protected=True,
                             cancelled=True).reason == "RZ_OPEN"
        after = lab.snapshot()["orders"]
        assert after[0] == native and after[1]["protected"] and not after[1]["cancel_requested"]
        assert after[1]["state"] == "OPEN" and after[1]["filled"] == "0.4"
        assert lab.heartbeat().reason == "RZ_OFF"
        record = tmp_path / "reports" / "range_zones" / "T3" / "synthetic" / "rollback.md"
        record.parent.mkdir(parents=True)
        record.write_text(lab.rollback_record(), encoding="utf-8")
        assert all(s in record.read_text(encoding="utf-8")
                   for s in ("RZ_REVOKED", "test-operator", T.isoformat(), "drill-v2",
                             "drill-v1", "native", "OPEN", "OFF"))


def test_no_fill_requires_positive_cancellation_acknowledgement():
    with Bench().open() as lab:
        lab.reserve(STAMP, CLEAR, (candidate(),))
        lab.rehearse_handoff(STAMP, "one")
        lab.stop()
        row = lab.snapshot()["orders"][0]
        assert row["cancel_requested"] and row["state"] == "UNCONFIRMED"
        assert lab.reconcile("one", filled=D(0), protected=False, cancelled=True).reason == "RZ_CANCELLED"
        assert not lab.snapshot()["signals"] and not lab.snapshot()["swept"]


def test_unknown_late_fill_is_never_erased_and_missing_stop_is_fatal():
    with Bench().open() as lab:
        lab.reserve(STAMP, CLEAR, (candidate(),))
        lab.rehearse_handoff(STAMP, "one")
        assert lab.reconcile("one", filled=D(1), protected=False).reason == "RZ_UNPROTECTED"
        row = lab.snapshot()["orders"][0]
        assert row["state"] == "OPEN" and row["filled"] == "1"
        assert lab.heartbeat().reason == "RZ_OFF"


def test_protection_can_be_reconciled_off_without_rearming():
    with Bench().open() as lab:
        lab.reserve(STAMP, CLEAR, (candidate(),))
        lab.rehearse_handoff(STAMP, "one")
        assert lab.reconcile("one", filled=D(1), protected=False).reason == "RZ_UNPROTECTED"
        assert lab.confirm_protection("one").reason == "RZ_PROTECTED"
        assert lab.snapshot()["orders"][0]["protected"] == 1
        assert lab.heartbeat().reason == "RZ_OFF"
