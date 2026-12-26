from dataclasses import replace
from datetime import timedelta

import pytest

from test_rz_admission import Bench, candidate, CLEAR, STAMP, T


def test_one_switch_revokes_queued_work_and_no_restart_with_old_grant():
    b = Bench()
    with b.open() as lab:
        assert lab.reserve(STAMP, CLEAR, (candidate(),)).reason == "RZ_RESERVED"
        b.flags["RZ_ENABLED"] = False
        assert lab.rehearse_handoff(STAMP, "one").reason == "RZ_REVOKED"
        b.flags["RZ_ENABLED"] = True
        assert lab.rehearse_handoff(STAMP, "one").reason == "RZ_OFF"
        assert lab.snapshot()["orders"][0]["state"] == "ABORTED"


def test_permission_version_rechecked_inside_reservation_after_risk():
    b = Bench()

    def changed(**inputs):
        b.flags["RZ_PROFILE_SHA256"] = "c" * 64
        return b.answer

    b.evaluate = changed
    with b.open() as lab:
        assert lab.reserve(STAMP, CLEAR, (candidate(),)).reason == "RZ_REVOKED"
        assert lab.snapshot()["orders"] == []


def test_control_source_failure_revokes_access():
    b = Bench()

    def read():
        if b.now != T:
            raise OSError("mock control failure")
        return b.flags

    with b.open(read_controls=read) as lab:
        assert lab.reserve(STAMP, CLEAR, (candidate(),)).reason == "RZ_RESERVED"
        b.advance(1)
        assert lab.rehearse_handoff(STAMP, "one").reason == "RZ_REVOKED"
        assert lab.snapshot()["orders"][0]["state"] == "ABORTED"


@pytest.mark.parametrize("changes,reason", [
    (dict(release="unknown"), "RZ_DRIFT_VERSION"),
    (dict(observed_at=T - timedelta(minutes=15)), "RZ_STALE_HEALTH"),
    (dict(observed_at=T + timedelta(seconds=1)), "RZ_STALE_HEALTH"),
    (dict(queue_depth=20), "RZ_QUEUE"), (dict(lag_ms=2001), "RZ_LATENCY"),
    (dict(audit_errors=1), "RZ_AUDIT_ERROR"), (dict(duplicates=1), "RZ_DUPLICATE"),
    (dict(limits_ok=False), "RZ_LIMITS"), (dict(source_ok=False), "RZ_SOURCE"),
    (dict(stops_ok=False), "RZ_UNPROTECTED"), (dict(orders_reconciled=False), "RZ_UNRESOLVED"),
])
def test_cycle_health_stops_new_tasks(changes, reason):
    b = Bench()
    with b.open() as lab:
        b.health = replace(b.health, **changes)
        assert lab.heartbeat().reason == reason
        assert lab.snapshot()["control"][0]["enabled"] == 0
        assert lab.reserve(STAMP, CLEAR, (candidate(),)).reason == "RZ_OFF"


def test_new_job_expired_while_queued_cannot_cross_boundary():
    b = Bench()
    with b.open() as lab:
        assert lab.reserve(STAMP, CLEAR, (candidate(),)).reason == "RZ_RESERVED"
        b.advance(15)
        assert lab.rehearse_handoff(STAMP, "one").reason == "RZ_STALE_TASK"
        b.advance(24 * 60 - 15)
        assert lab.heartbeat().reason == "RZ_WINDOW"
