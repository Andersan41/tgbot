"""Bundle the Astra review offline. No GitHub, bot imports or working Git index."""
from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import re
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
BASE = HERE / "ASTRA_BASE.zip"
OUT = ROOT / "ASTRA_RETURN.zip"
REPORT = HERE / "REPORT.md"
CHECKPOINT = "59da50ffe27fac2379c0909a12d05aade5d66048"
PATTERNS = (
    "market_structure/range_zones/*.py", "tests/test_rz_*.py",
    "scripts/rz_*.py", "scripts/rz_experiments.json",
    "scripts/inspect_range_zones.py", "scripts/measure_rz_*.py",
    "scripts/compare_rz_shadow.py", "docs/range_zone_*.md",
    "config/range_zone_runtime.py", "scheduler/range_zone_*.py",
    "monitoring/range_zone_health.py", "storage/range_zone_audit.py",
    "storage/migrations/rz_audit_v*.sql",
)
PINNED = {
    "market_structure/range_zones/range_engine.py": "265bc0b73924c6bcac7793308d717ae646e18b64",
    "tests/test_rz_ranges.py": "40e4177b0a8545f97a38bbf6fde4754308240209",
    "tests/test_rz_no_lookahead.py": "18efb6698d6b1447c6a46c8435b224692c170ceb",
}


def read_text(path: Path) -> bytes:
    if path.resolve() != path or not path.is_file():
        raise SystemExit(f"Unexpected path: {path}")
    return path.read_bytes().decode("utf-8").replace("\r\n", "\n").encode()


def sources():
    result = {}
    for pattern in PATTERNS:
        for path in ROOT.glob(pattern):
            name = path.relative_to(ROOT).as_posix()
            if not re.fullmatch(r"[a-zA-Z0-9_./-]+", name):
                raise SystemExit(f"Unexpected name: {name}")
            result[name] = read_text(path)
    return dict(sorted(result.items()))


def digest(data):
    return hashlib.sha256(data).hexdigest() if data is not None else None


def prepare():
    if BASE.exists():
        raise SystemExit("Baseline exists. Keep it and use pack after editing.")
    before = sources()
    for name, blob in PINNED.items():
        data = before[name]
        header = f"blob {len(data)}\0".encode()
        if hashlib.sha1(header + data).hexdigest() != blob:
            raise SystemExit(f"Wrong starting version: {name}. Use a clean copy.")
    with ZipFile(BASE, "x", ZIP_DEFLATED) as z:
        for name, data in before.items():
            z.writestr(name, data)
    print(f"Captured {len(before)} sources in {BASE.name}. Keep this file local.")


def patch_for(name, old, new):
    # Text-only transfer. Preserve a missing final newline explicitly for git apply.
    start = f"diff --git a/{name} b/{name}\n"
    if old is None:
        start += "new file mode 100644\n"
    a = (old or b"").decode().splitlines(keepends=True)
    b = new.decode().splitlines(keepends=True)
    lines = difflib.unified_diff(a, b, f"a/{name}" if old is not None else "/dev/null", f"b/{name}")
    return start + "".join(line if line.endswith("\n") else
                            line + "\n\\ No newline at end of file\n" for line in lines)


def pack():
    if not BASE.exists():
        raise SystemExit("Missing ASTRA_BASE.zip. Recover it from a clean starting copy.")
    if OUT.exists():
        raise SystemExit("Move the previous ASTRA_RETURN.zip before building another.")
    report = read_text(REPORT)
    if not report.strip():
        raise SystemExit("Write REPORT.md first.")
    with ZipFile(BASE) as z:
        before = {name: z.read(name) for name in z.namelist()}
    after = sources()
    missing = set(before) - set(after)
    if missing:
        raise SystemExit(f"Restore deleted files: {sorted(missing)}")
    changes = {name: data for name, data in after.items() if before.get(name) != data}
    if not changes:
        raise SystemExit("No changed sources. Return a blocker report if implementation failed.")
    patch = "".join(patch_for(n, before.get(n), v) for n, v in changes.items()).encode()
    manifest = {
        "checkpoint": CHECKPOINT, "encoding": "utf-8, LF",
        "patch_sha256": digest(patch), "report_sha256": digest(report),
        "files": [{"path": n, "before_sha256": digest(before.get(n)),
                   "after_sha256": digest(v)} for n, v in changes.items()],
    }
    with ZipFile(OUT, "x", ZIP_DEFLATED) as z:
        z.writestr("REPORT.md", report)
        z.writestr("changes.patch", patch)
        z.writestr("manifest.json", json.dumps(manifest, indent=2) + "\n")
        for name, data in changes.items():
            z.writestr("files/" + name, data)
    with ZipFile(OUT) as z:
        if z.testzip() is not None:
            raise SystemExit("Archive verification failed.")
    print(*changes, sep="\n")
    print(f"{OUT.name}  SHA256={digest(OUT.read_bytes())}")


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("action", choices=("prepare", "pack"))
    args = cli.parse_args()
    (prepare if args.action == "prepare" else pack)()
