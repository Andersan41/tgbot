"""Probe a batch calculated before another writer changes only metadata.

No worktree edits or live data access: use the same isolated review helpers.
"""
import asyncio
import json
from contextvars import ContextVar
from datetime import timedelta
from unittest.mock import AsyncMock, patch
import recheck as review

h = review.helpers


async def main():
    engine = await h["new_db"]("stale_snapshot")
    _, oid = await h["seed"]()
    snapshot = await h["reload"](oid)
    base = h["BASE"]
    common = dict(expected_status="OPEN", expected_has_partial=False,
                  expected_processed_through=snapshot.processed_through,
                  expected_resume_from=snapshot.resume_from)
    # Both adapter decisions were calculated from this same OPEN snapshot.
    # A slow older pass has no quality flags; B observes a failed history
    # request and successfully records its degraded fallback first.
    old_updates = dict(checked_at=base+timedelta(seconds=20),
                       processed_through=base, resume_from=None,
                       execution_policy_version="astra-1.1", execution_quality="ok")
    new_updates = dict(checked_at=base+timedelta(seconds=40),
                       processed_through=base, resume_from=None,
                       execution_policy_version="astra-1.1", execution_quality="degraded")
    newer = await h["storage"].db.apply_outcome_events(oid, [], new_updates, **common)
    before_stale = await h["reload"](oid)
    older = await h["storage"].db.apply_outcome_events(oid, [], old_updates, **common)
    after_stale = await h["reload"](oid)
    payload = {
        "case": "stale adapter snapshot; unchanged cursor and resume_from",
        "newer_applied": newer,
        "older_applied": older,
        "expected_older_applied": False,
        "before_stale": {
            "checked_at": str(before_stale.checked_at),
            "execution_quality": before_stale.execution_quality,
            "processed_through": str(before_stale.processed_through),
        },
        "after_stale": {
            "checked_at": str(after_stale.checked_at),
            "execution_quality": after_stale.execution_quality,
            "processed_through": str(after_stale.processed_through),
        },
    }
    await engine.dispose()
    (review.HERE / "stale_snapshot.json").write_text(
        json.dumps(payload, indent=2, ensure_ascii=False)+"\n", encoding="utf-8")
    print(json.dumps(payload, indent=2, ensure_ascii=False))


async def adapter_probe():
    engine = await h["new_db"]("stale_adapter")
    _, oid = await h["seed"]()
    tracker, db = h["tracker"], h["storage"].db
    base = h["BASE"]
    role = ContextVar("review_pass", default="older")

    class ContextClock(h["datetime"]):
        @classmethod
        def now(cls, tz=None):
            return base + timedelta(seconds=20 if role.get() == "older" else 40)

    async def window(*args, **kwargs):
        if role.get() == "newer":
            raise ValueError("history unavailable")
        # Current minute is present but not yet closed: coverage is unchanged.
        return [(base, dict(open=101, high=102, low=100.5, close=101.5))]

    ready, release = asyncio.Event(), asyncio.Event()
    original_apply = db.apply_outcome_events
    outcomes = {}

    async def delayed_apply(*args, **kwargs):
        if role.get() == "older":
            ready.set()
            await release.wait()
        result = await original_apply(*args, **kwargs)
        outcomes[role.get()] = result
        return result

    with patch.object(tracker, "datetime", ContextClock), \
         patch.object(tracker, "load_outcome_window", window), \
         patch.object(tracker.exchange_client, "fetch_ticker_price", AsyncMock(return_value=101)), \
         patch.object(db, "apply_outcome_events", delayed_apply), \
         patch.object(tracker, "_send_partial_notification", AsyncMock()), \
         patch.object(tracker, "_send_close_notification", AsyncMock()):
        role.set("older")
        older_task = asyncio.create_task(tracker.check_open_outcomes())
        await asyncio.wait_for(ready.wait(), timeout=10)
        tracker._window_failures[oid] = tracker.WINDOW_FAILURE_LIMIT - 1
        role.set("newer")
        await tracker.check_open_outcomes()
        newer_row = await h["reload"](oid)
        release.set()
        await asyncio.wait_for(older_task, timeout=10)
        final_row = await h["reload"](oid)

    payload = {
        "case": "two actual check_open_outcomes calls; older delayed before apply",
        "apply_results": outcomes,
        "before_older_commit": {
            "checked_at": str(newer_row.checked_at),
            "execution_quality": newer_row.execution_quality,
            "processed_through": str(newer_row.processed_through),
        },
        "after_older_commit": {
            "checked_at": str(final_row.checked_at),
            "execution_quality": final_row.execution_quality,
            "processed_through": str(final_row.processed_through),
        },
        "expected": "older batch rejected; checked_at=00:00:40 and degraded retained",
    }
    await engine.dispose()
    (review.HERE / "stale_adapter.json").write_text(
        json.dumps(payload, indent=2, ensure_ascii=False)+"\n", encoding="utf-8")
    print(json.dumps(payload, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    asyncio.run(main())
    asyncio.run(adapter_probe())
