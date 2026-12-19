"""Final R3-P2 acceptance: unchanged production modules, isolated SQLite."""
import asyncio
import contextlib
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import types

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
WT = Path(r"C:\Users\Scanters\.local\share\opencode\worktree\474e51\codex\p0-1-outcome-events")
OLD = HERE.parent / "p0_1_recheck"
sys.dont_write_bytecode = True


def fingerprints():
    tracked = subprocess.check_output(["git", "ls-files", "-z"], cwd=ROOT).decode().split("\0")
    extra = [".env", "execution/exits.py", "execution/__init__.py",
             "tests/test_outcome_events.py", "tests/test_outcome_events_review.py"]
    result = {}
    for label, base in (("root", ROOT), ("worktree", WT)):
        digest, count = hashlib.sha256(), 0
        for name in sorted(set(tracked + extra) - {""}):
            path = base / name
            if path.is_file():
                digest.update(name.encode())
                digest.update(hashlib.sha256(path.read_bytes()).digest())
                count += 1
        result[label] = {"sha256": digest.hexdigest(), "files": count}
    return result


before = fingerprints()
# Relocate ONLY evidence output; preserve prior review files and results.
review = types.ModuleType("recheck")
review.__file__ = str(HERE / "relocated_recheck.py")
sys.modules["recheck"] = review
exec(compile((OLD / "recheck.py").read_text(encoding="utf-8"),
             str(OLD / "recheck.py"), "exec"), review.__dict__)
probe = {"__name__": "prior_adapter_probe", "__file__": str(OLD / "stale_snapshot_probe.py")}
exec(compile((OLD / "stale_snapshot_probe.py").read_text(encoding="utf-8"),
             str(OLD / "stale_snapshot_probe.py"), "exec"), probe)
asyncio.run(probe["adapter_probe"]())
adapter = json.loads((HERE / "stale_adapter.json").read_text(encoding="utf-8"))
assert adapter["apply_results"] == {"newer": True, "older": False}
assert adapter["before_older_commit"] == adapter["after_older_commit"]
assert adapter["after_older_commit"]["execution_quality"] == "degraded"
review.pure_checks()
assert all(c["passed"] for c in review.checks)

import pytest


class OfflinePolicyPlugin:
    @pytest.fixture(scope="session")
    def event_loop_policy(self):
        return review.helpers["PollingPolicy"]()


args = [str(WT / "tests" / name) for name in (
    "test_outcome_events_review.py", "test_outcome_events.py",
    "test_outcome_tracker.py", "test_database.py")]
args += ["-q", "-p", "pytest_asyncio.plugin", "-p", "no:cacheprovider",
         "--basetemp", str(HERE / "runtime" / "pytest_final")]
with (HERE / "tests.txt").open("w", encoding="utf-8") as output:
    with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
        code = pytest.main(args, plugins=[OfflinePolicyPlugin()])
after = fingerprints()
validation = {
    "date": "2026-12-01", "timezone": "Europe/Minsk",
    "before": before, "after": after, "unchanged": before == after,
    "pytest_exit_code": int(code), "adapter_stale_batch_rejected": True,
    "pure_checks": review.checks,
    "runtime": "socket-free asyncio policy; real SQLAlchemy/aiosqlite/SQLite; network mocked",
    "full_suite_repeated": False,
}
(HERE / "validation.json").write_text(json.dumps(validation, indent=2, ensure_ascii=False)+"\n", encoding="utf-8")
print((HERE / "tests.txt").read_text(encoding="utf-8"))
print(json.dumps({"unchanged": before == after, "pytest_exit_code": int(code),
                  "adapter_stale_batch_rejected": True, "pure_checks_passed": len(review.checks)}))
assert before == after
raise SystemExit(code)
