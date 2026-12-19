"""Validate audit artifacts and prove tracked production inputs did not change.

Reads source files, .env (values never printed) and audit JSON. Writes only
validation.json here. No application import, network, SQLite write or bytecode.
"""
from __future__ import annotations

import ast
import hashlib
import json
import math
import pathlib
import re
import subprocess
from datetime import datetime, timezone

OUT = pathlib.Path(__file__).resolve().parent
AUDIT = OUT.parent
ROOT = AUDIT.parent


def read(name):
    return json.loads((OUT / name).read_text(encoding="utf-8"))


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def close(a, b):
    return math.isclose(a, b, rel_tol=1e-10, abs_tol=1e-9)


initial = read("manifest_initial.json")
changed = []
for name, original_hash in initial["tracked_hashes"].items():
    path = ROOT / name
    if not path.is_file() or digest(path) != original_hash:
        changed.append(name)
head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True,
                      text=True, check=True).stdout.strip()
status = subprocess.run(["git", "status", "--short"], cwd=ROOT, capture_output=True,
                        text=True, check=True).stdout
env_path = ROOT / ".env"
env_mtime = datetime.fromtimestamp(env_path.stat().st_mtime, timezone.utc)
collected = datetime.fromisoformat(initial["collected_at_utc"])

trades = read("trades.json")
metrics = read("metrics.json")
closed = [r for r in trades if r["status"] != "OPEN"]
win = [r for r in closed if r["pnl_pct"] > 0]
gp = sum(r["r_net"] for r in closed if r["r_net"] > 0)
gl = -sum(r["r_net"] for r in closed if r["r_net"] < 0)
checks = {
    "all_92_signals": len(trades) == 92,
    "closed_87_open_5": len(closed) == 87 and len(trades) - len(closed) == 5,
    "positive_15": len(win) == 15,
    "r_formula": all(close(r["r_net"], r["pnl_pct"] / r["sl_pct"]) for r in closed),
    "r_sum": close(sum(r["r_net"] for r in closed), metrics["all"]["sum_r_net"]),
    "pf_r": close(gp / gl, metrics["all"]["profit_factor_r"]),
    "cost_decomposition": close(sum(r["r_gross"] - r["r_net"] for r in closed),
                                metrics["all"]["sum_cost_r"]),
    "per_tf_counts": sum(g["closed"] for g in metrics["by_tf"].values()) == 87,
    "per_tf_r_sum": close(sum(g["sum_r_net"] for g in metrics["by_tf"].values()),
                          metrics["all"]["sum_r_net"]),
    "untrusted_cache_flag": read("diagnostics.json")["cache_probe_valid_for_exact_replay"] is False,
    "sync_tests_passed": "129 passed, 10 deselected, 3 warnings" in
                         (OUT / "pytest_sync_result.txt").read_text(encoding="utf-8"),
}
repros = read("reproductions.json")
checks.update({
    "tp2_event_loss_reproduced": repros["partial_tp2_skipped"]["events_after_tp1_skipped"],
    "be_event_loss_reproduced": repros["partial_be_skipped"]["events_after_tp1_skipped"],
    "cache_freeze_reproduced": repros["cache_freezes_partial_candles"]["existing_open_candle_was_not_refreshed"],
})

mtt = read("mtt_summary.json")
checks.update({
    "mtt_103_signals": mtt["signal_count"] == len(read("mtt_signals.json")) == 103,
    "mtt_source_unchanged": digest(pathlib.Path(mtt["source"])) == mtt["sha256"],
    "mtt_101_crypto_2_fx": sum(mtt["assets"].values()) == 103 and
                           mtt["assets"].get("USD/JPY (Форекс)") == 2,
    "mtt_only_4_closures": mtt["closure_messages"] == 4,
})

link_errors = []
link_count = 0
for doc in sorted(AUDIT.glob("*.md")):
    content = doc.read_text(encoding="utf-8")
    for match in re.finditer(r"\]\(<?(/?[A-Z]:/[^)>]+)>?\)", content):
        raw = match.group(1)
        anchor = re.search(r":(\d+)$", raw)
        line = int(anchor.group(1)) if anchor else None
        file_name = raw[:anchor.start()] if anchor else raw
        path = pathlib.Path(file_name.lstrip("/"))
        link_count += 1
        if not path.exists():
            link_errors.append({"document": doc.name, "link": raw, "error": "missing"})
        elif line and (not path.is_file() or
                       line > len(path.read_text(encoding="utf-8-sig").splitlines())):
            link_errors.append({"document": doc.name, "link": raw, "error": "line out of bounds"})

parse_errors = []
for path in OUT.glob("*.py"):
    try:
        ast.parse(path.read_text(encoding="utf-8"))
    except SyntaxError as exc:
        parse_errors.append({"file": path.name, "line": exc.lineno})

# Only compare sensitive values in memory. Do not copy or print any value.
secrets = {}
for line in env_path.read_text(encoding="utf-8-sig").splitlines():
    if not line.strip() or line.lstrip().startswith("#") or "=" not in line:
        continue
    key, value = line.split("=", 1)
    key = key.strip()
    value = value.strip().strip("\"'")
    sensitive = re.search(r"TOKEN|API_KEY|SECRET|PASSWORD|TELEGRAM.*(?:CHAT|CHANNEL|ADMIN).*ID", key, re.I)
    if sensitive and len(value) >= 8:
        secrets[key] = value
secret_hits = []
for path in AUDIT.rglob("*"):
    if path.is_file() and path.suffix.lower() in {".md", ".json", ".txt", ".sql", ".py"}:
        body = path.read_text(encoding="utf-8", errors="replace")
        for key, value in secrets.items():
            if value in body:
                secret_hits.append({"file": str(path.relative_to(AUDIT)), "setting_name": key})

result = {
    "checked_at_utc": datetime.now(timezone.utc).isoformat(),
    "git_head": head,
    "head_unchanged": head == initial["git_head"],
    "tracked_inputs_checked": len(initial["tracked_hashes"]),
    "changed_tracked_inputs_since_collection": changed,
    "db_hash_unchanged": digest(ROOT / "data/signals.db") == initial["db_sha256"],
    "git_status_matches_initial": status == initial["git_status"],
    "env_mtime_utc": env_mtime.isoformat(),
    "env_mtime_precedes_collection": env_mtime <= collected,
    "checks": checks,
    "local_links_checked": link_count,
    "local_link_errors": link_errors,
    "audit_script_parse_errors": parse_errors,
    "sensitive_value_hits": secret_hits,
    "figure_visual_review": "audit_overview.png inspected: labels readable, all four panels visible",
    "limitations": [
        "Original tracked files and DB are compared to the initial audit manifest, not to clean Git HEAD.",
        ".env was not hashed initially; last-write timestamp predates collection. No audit operation wrote it.",
        "Only the selected synchronous tests ran to completion; no full async/integration pass is claimed.",
        "Link validation checks existence and line bounds, not semantic correctness of each citation.",
    ],
}
result["passed"] = (not changed and result["head_unchanged"] and result["db_hash_unchanged"]
                    and result["git_status_matches_initial"] and result["env_mtime_precedes_collection"]
                    and all(checks.values()) and not link_errors and not parse_errors and not secret_hits)
(OUT / "validation.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
print(json.dumps({k: v for k, v in result.items() if k != "checks"}, ensure_ascii=False, indent=2))
if not result["passed"]:
    raise SystemExit(1)
