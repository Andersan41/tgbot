from dataclasses import replace
from decimal import Decimal as D
import json
import subprocess
import sys

import pytest

from scripts.measure_rz_baseline import REGISTRY, load_registry, read_bundle, synthetic_inputs
from scripts.measure_rz_scenarios import h002_difference, synthetic_bars, tape, video_profile
from scripts.rz_replay import ROOT, rz


def run(module, *args, code=0):
    r = subprocess.run([sys.executable, "-m", "scripts."+module, *map(str, args)],
                       cwd=ROOT, capture_output=True, text=True, errors="replace")
    assert r.returncode == code, r.stderr
    return r


def test_profile_and_family_before_replay():
    reg = load_registry()
    assert len(reg["family"]) == 10 and "H-002" not in reg["profiles"]
    cfg, video = video_profile(reg, D(".05"))
    assert video and cfg.anchor_event == "sweep_after_test"
    assert cfg.eq_policy == "strict" and cfg.no_rebalance_fallback == "first_fvg"
    assert not cfg.fallback_exempt and cfg.entry_mode == "h1_edge"
    direct, _ = video_profile(reg, D(".05"), "DIRECT_LIMIT")
    assert direct == replace(cfg, entry_mode="direct")
    old = synthetic_inputs(reg)[0]
    assert h002_difference(old, None)["blocked"] == "RZ_NO_H002_REFERENCE"
    assert h002_difference(old, old)["blocked"] == "RZ_H002_DUPLICATE"
    assert h002_difference(old, old[1:])["added"] == 1


def test_real_closeflow_prefix_is_stable():
    bars = list(synthetic_bars())
    cfg, video = video_profile(load_registry(), D(".05"))
    prefix = tape(bars[:432], cfg, video=video)
    full = tape(bars, cfg, video=video)
    assert len(full) > len(prefix) > 0
    assert tuple(e.as_dict() for e in prefix) == tuple(
        e.as_dict() for e in full if e.available_utc <= bars[432].open_ts)


@pytest.mark.parametrize("manifest", [
    {"status": "BLOCKED"}, {"status": "READY", "expected_symbols": ["S"]},
    {"status": "READY", "expected_symbols": [str(i) for i in range(35)]},
])
def test_real_measurement_is_closed(tmp_path, manifest):
    source = tmp_path/"universe35.json"
    source.write_text(json.dumps(manifest))
    result = run("measure_rz_baseline", "--manifest", source, "--out", tmp_path/"base", code=2)
    assert "BLOCKED" in result.stderr and not (tmp_path/"base").exists()


def test_cli_machine_checked_inputs_and_separate_ledgers(tmp_path):
    base = tmp_path/"base"
    run("measure_rz_baseline", "--synthetic", "--out", base)
    reg = load_registry()
    for key in ("opportunities", "plans", "fills", "outcomes"):
        assert len(json.loads((base/(key+".json")).read_bytes())) == 10
    for branch in ("filters", "scenarios"):
        run("measure_rz_"+branch, "--base", base, "--out", tmp_path/branch)
        assert read_bundle(tmp_path/branch, reg, branch)["synthetic"]
    scenarios = read_bundle(tmp_path/"scenarios", reg, "scenarios")
    for name in ("H-006", "H-007", "H-009"):
        assert any(r["status"] == "RESOLVED" for r in scenarios["variants"][name]["rows"])
    assert "RZ_NO_H002_REFERENCE" in scenarios["variants"]["H-008"]["blockers"]
    video = scenarios["synthetic_video_pairs"]
    for direction in ("LONG", "SHORT"):
        positive, = video[direction]["VIDEO_BASELINE_V1"]["rows"]
        assert positive["side"] == direction and positive["reason"] == "TP2"
        assert video[direction+"_MISS"]["VIDEO_BASELINE_V1"]["rows"] == []
        direct, = video[direction+"_MISS"]["DIRECT_LIMIT"]["rows"]
        assert direct["plan"]["entry_kind"] == "limit"
    run("rz_statistics", "--run", tmp_path, "--registry", REGISTRY)
    report = json.loads((tmp_path/"statistics"/"bundle.json").read_bytes())
    assert len(report["variants"]) == 7 and len(report["holm"]) == 10
    assert {x["status"] for x in report["variants"].values()} == {"BLOCKED"}
    assert report["variants"]["H-003"]["metrics"]["n"] == 7
    (base/"plans.json").write_text("[]")
    with pytest.raises(ValueError, match="HASH"):
        read_bundle(base, reg, "base")
