"""Independent repeat acceptance of P0.1. All writes stay in this directory.

Reuses the original review helpers with a relocated __file__; their old
evidence is preserved. The real worktree modules are imported unchanged.
The socket-free event loop permits asyncio/aiosqlite in the review sandbox.
"""
from __future__ import annotations

import asyncio
import faulthandler
import json
from pathlib import Path
import sys
from datetime import timedelta

HERE = Path(__file__).resolve().parent
OLD = HERE.parent / "p0_1_review"
sys.dont_write_bytecode = True
sys.path.insert(0, str(OLD))
helpers = {"__name__": "original_review_helpers",
           "__file__": str(HERE / "relocated_helpers.py")}
exec(compile((OLD / "review_probes.py").read_text(encoding="utf-8"),
             str(OLD / "review_probes.py"), "exec"), helpers)

BASE, M = helpers["BASE"], helpers["M"]
Observation, OutcomeState = helpers["Observation"], helpers["OutcomeState"]
spec, walk, quiet = helpers["spec"], helpers["run_walk"], helpers["quiet"]
serialize = helpers["events"]
checks = []


def record(name, passed, details):
    checks.append({"name": name, "passed": bool(passed), "details": details})


def reject(name, trade, observations):
    try:
        result = walk(trade, observations)
    except ValueError as exc:
        record(name, True, {"exception": type(exc).__name__, "message": str(exc)})
    else:
        record(name, False, {"events": serialize(result)})


def pure_checks():
    opened = Observation.candle(BASE, 111.0, 112.0, 94.0, 98.0)
    for name, trade, state in (
        ("R2_known_open_full_tp", spec(tp1=None), OutcomeState()),
        ("R2_known_open_after_partial_tp2", spec(), OutcomeState(phase="AFTER_PARTIAL")),
    ):
        result = walk(trade, [opened], state)
        record(name, len(result.events) == 1 and result.events[0].kind == "TP2"
               and result.events[0].effective_at == BASE
               and not result.events[0].ambiguous, serialize(result))
    reject("R5_unsorted_window", spec(), [quiet(0), quiet(1), quiet(0)])
    duplicate = [Observation.candle(BASE, 101, 106, 101, 105),
                 Observation.candle(BASE, 101, 106, 99, 101)]
    reject("R5_conflicting_duplicate", spec(), duplicate)
    reject("R5_partial_share_150_percent", spec(partial_share=1.5), duplicate[:1])
    reject("R5_future_ticker", spec(), [Observation.ticker(BASE + 20*M, 106)])
    # Confirm the legitimate ticker-partial cursor transition mentioned in R3.
    result = walk(spec(entry_at=BASE + timedelta(seconds=10)),
                  [Observation.ticker(BASE + timedelta(seconds=20), 106)],
                  OutcomeState(processed_through=BASE+M))
    record("R3_ticker_partial_can_return_to_entry_minute",
           result.processed_through == BASE
           and result.new_state.resume_from == BASE+M
           and [e.kind for e in result.events] == ["PARTIAL"],
           {"events": serialize(result), "cursor": str(result.processed_through),
            "resume_from": str(result.new_state.resume_from)})


async def independent_checks():
    pure_checks()
    for name in ("concurrent_different_batches", "early_ttl", "production_creation_and_crash"):
        await helpers[name]()
    previous = helpers["results"]
    race = previous["different_concurrent_batches_both_commit"]
    record("R3_two_distinct_concurrent_partial_batches",
           sorted(race["apply_results"]) == [False, True]
           and race["partial_event_count"] == 1 and race["shares"] == [0.5], race)
    ttl = previous["ttl_adapter_expires_before_rounded_boundary"]
    record("R4_no_expiry_before_rounded_boundary", ttl["observed_status"] == "OPEN"
           and ttl["closed_effective_at"] == "None", ttl)
    crash = previous["production_creation_missing_cursor_and_nonatomic_fallback"]
    record("R1_production_creation_and_failed_batch",
           crash["checked_before"] == crash["checked_after_failed_batch"]
           and crash["restart_cursor"] == crash["expected_restart_cursor"]
           and not crash["legacy"]
           and crash["initial_cursor"] == crash["persisted_cursor_after_failed_batch"], crash)


def run_tests(mode):
    import pytest
    selections = {
        "review-tests": ["test_outcome_events_review.py"],
        "accepted-tests": ["test_outcome_events.py"],
        "compat-tests": ["test_outcome_tracker.py", "test_database.py"],
    }
    wt, runtime = helpers["WT"], helpers["RUN"]
    args = [str(wt / "tests" / name) for name in selections[mode]]
    args += ["-q", "-p", "pytest_asyncio.plugin", "-p", "no:cacheprovider",
             "--basetemp", str(runtime / ("pytest_" + mode))]
    # Explicit fixture prevents pytest-asyncio from selecting a socket loop.
    class OfflinePolicyPlugin:
        @pytest.fixture(scope="session")
        def event_loop_policy(self):
            return helpers["PollingPolicy"]()
    return pytest.main(args, plugins=[OfflinePolicyPlugin()])


if __name__ == "__main__":
    faulthandler.dump_traceback_later(180, exit=True)
    mode = sys.argv[1] if len(sys.argv) > 1 else "probes"
    if mode != "probes":
        raise SystemExit(run_tests(mode))
    asyncio.run(independent_checks())
    payload = {"passed": sum(c["passed"] for c in checks), "total": len(checks),
               "checks": checks}
    (HERE / "reproductions.json").write_text(
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps(payload, indent=2, ensure_ascii=False))
    faulthandler.cancel_dump_traceback_later()
    raise SystemExit(0 if all(c["passed"] for c in checks) else 1)
