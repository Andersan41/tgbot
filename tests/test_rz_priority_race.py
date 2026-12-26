from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier

import pytest

from test_rz_admission import Bench, candidate, CLEAR, GRANT, STAMP


@pytest.mark.parametrize("status,reason", [
    ({"1h": "CLEAR"}, "RZ_BASE_INCOMPLETE"),
    ({"1h": "TIMEOUT", "4h": "CLEAR"}, "RZ_BASE_INCOMPLETE"),
    ({"1h": "UNKNOWN", "4h": "CLEAR"}, "RZ_BASE_INCOMPLETE"),
    ({"1h": "SAVED", "4h": "CLEAR"}, "RZ_BASE_PRIORITY"),
    ({"1h": "CLEAR", "4h": "SAVED"}, "RZ_BASE_PRIORITY"),
])
def test_base_scan_priority(status, reason):
    b = Bench()
    with b.open() as lab:
        assert lab.reserve(STAMP, status, (candidate(),)).reason == reason
        assert lab.snapshot()["orders"] == [] and not b.calls


def test_conflict_then_no_retry_same_close():
    b = Bench()
    with b.open() as lab:
        pair = (candidate("a"), candidate("b", side="SHORT", tf="4h"))
        result = lab.reserve(STAMP, CLEAR, pair)
        assert result.reason == "RZ_SIDE_CONFLICT" and len(result.lost) == 2
        assert lab.reserve(STAMP, CLEAR, pair[:1]).reason == "RZ_SLOT_CONSUMED"
        assert not b.calls


@pytest.mark.parametrize("ob_first,expected", [(True, "z"), (False, "a")])
def test_rank_by_net_then_id_and_only_approved_ob_priority(ob_first, expected):
    pair = (replace(candidate("z", rr="1.6"), kind="OB"),
            candidate("b", tf="4h"), candidate("a", tf="1h"))
    for plans in (pair, pair[::-1]):
        with Bench(replace(GRANT, ob_first_2_7=ob_first)).open() as lab:
            result = lab.reserve(STAMP, CLEAR, plans)
            assert result.reason == "RZ_RESERVED" and result.key == expected
            assert len(result.lost) == 2 and all(x[1] == "RZ_LOST_PRIORITY" for x in result.lost)


def test_two_simultaneous_connections_only_one_symbol_reservation():
    b = Bench()
    with b.open() as lab:
        barrier = Barrier(2)

        def compete(tf):
            barrier.wait(5)
            return lab.reserve(STAMP, CLEAR, (candidate(tf, tf=tf),)).reason

        with ThreadPoolExecutor(max_workers=2) as pool:
            assert sorted(pool.map(compete, ["1h", "4h"])) == ["RZ_RESERVED", "RZ_SLOT_CONSUMED"]
        assert len(lab.snapshot()["orders"]) == 1 and len(b.calls) == 1
        after = b.advance(15)
        # The old task was never handed off and must expire before this slot.
        assert lab.reserve(after, CLEAR, (candidate("next", stamp=after),)).reason == "RZ_RESERVED"
        assert [r["state"] for r in lab.snapshot()["orders"]] == ["ABORTED", "RESERVED"]


def test_uncertain_entry_retains_symbol_until_reconciled():
    b = Bench()
    with b.open() as lab:
        assert lab.reserve(STAMP, CLEAR, (candidate(),)).reason == "RZ_RESERVED"
        assert lab.rehearse_handoff(STAMP, "one").reason == "RZ_UNCONFIRMED"
        assert lab.rehearse_handoff(STAMP, "one").reason == "RZ_NO_RESERVE"
        assert not lab.snapshot()["signals"]
        after = b.advance(15)
        assert lab.reserve(after, CLEAR, (candidate("two", stamp=after),)).reason == "RZ_SYMBOL_BUSY"


def test_existing_native_position_has_symbol_priority_and_is_immutable():
    with Bench().open() as lab:
        with lab._tx() as con:
            con.execute("""INSERT INTO orders(key,source,symbol,side,slot,state,risk,filled,protected)
                           VALUES('base','ICT',?,'SHORT',?,'OPEN','0.2','1',1)""",
                        (STAMP.symbol, STAMP.close.isoformat()))
        before = lab.snapshot()["orders"]
        assert lab.reserve(STAMP, CLEAR, (candidate(),)).reason == "RZ_SYMBOL_BUSY"
        lab.stop()
        assert lab.snapshot()["orders"] == before


def test_unknown_ict_result_consumes_final_slot_even_after_retry():
    with Bench().open() as lab:
        timeout = {"1h": "UNKNOWN", "4h": "CLEAR"}
        assert lab.reserve(STAMP, timeout, (candidate(),)).reason == "RZ_BASE_INCOMPLETE"
        assert lab.reserve(STAMP, CLEAR, (candidate(),)).reason == "RZ_SLOT_CONSUMED"
