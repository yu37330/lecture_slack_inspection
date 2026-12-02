"""固定候補・要求ハッシュ・模擬実行の回帰試験。外部通信は行わない。"""
import copy
import json
import sys
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "evals" / "promptfoo"))
import harness
from experiment_selection import build_plan, canonical, digest, select_candidates
from frozen_experiment import NAMES, prepare, simulate
from split_pjt04_dataset import LANGS, DEFAULT_SEED, make_outputs

MODEL = "synthetic-offline"
REGION = "offline"


@pytest.fixture
def setup(tmp_path):
    cases = []
    for label in (True, False):
        for n in range(5):
            gid = f"fiction-{label}-{n}"
            for lang in sorted(LANGS):
                cases.append({"vars": {
                    "id": f"{gid}-{lang}", "scenario_id": gid, "language": lang,
                    "text": f"original fictional {gid} {lang}",
                    "expected_is_violation": label,
                    "expected_article": "reg-3" if label else "",
                    "category": "アカウント貸与の境界",
                }})
    source = yaml.safe_dump(cases, allow_unicode=True).encode()
    files, _ = make_outputs(source, DEFAULT_SEED)
    split = tmp_path / "split"
    split.mkdir()
    for name, raw in files.items():
        (split / name).write_bytes(raw)
    dev = yaml.safe_load(files["dev.yaml"])
    pg = sorted({c["vars"]["scenario_id"] for c in dev if c["vars"]["expected_is_violation"]})
    ng = sorted({c["vars"]["scenario_id"] for c in dev if not c["vars"]["expected_is_violation"]})
    items = []
    for c in cases:
        v = c["vars"]
        pid = v["id"]
        label = v["expected_is_violation"]
        got = (label and pid != pg[0]+"-ja") or pid == ng[0]+"-ja"
        error = "synthetic failure" if pid == ng[1]+"-en" else None
        items.append({"vars": v, "response": {"output": {
            "error": error, "is_violation": None if error else got,
            "article_id": ("11-xvi" if pid == pg[1]+"-fr" else v["expected_article"]) if got else None,
            "method": "Bedrock", "latency_sec": 1, "cost_usd": .001, "usage_complete": True,
            "calls": [{"api": "bedrock", "model": MODEL, "region": REGION, "status": "ok"}],
        }}})
    base = canonical({"synthetic": True, "results": {"results": items}})
    plan = build_plan(source, split, base, MODEL, REGION, evidence_kind="synthetic")
    lock = digest(canonical(plan))
    common = (source, split, base, plan, lock)
    bundle = prepare(*common)
    script = {"schema": "pjt04-synthetic-converse-v1", "cases": {}}
    for case in dev:
        v = case["vars"]
        label = v["expected_is_violation"]
        steps = [{"payload": {"decision": "warn" if label else "safe",
                              "candidates": ["reg-3"], "reason": "synthetic"}}]
        if label:
            steps.append({"payload": {"article_id": "reg-3", "reason": "synthetic"}})
        script["cases"][v["id"]] = steps
    return common, bundle, script, dev


def run(setup, candidate="B0", *, script=None, bundle=None, lock=None):
    common, original, original_script, _ = setup
    b = bundle if bundle is not None else original
    return simulate(*common, b, lock or digest(canonical(b)), candidate,
                    canonical(script if script is not None else original_script))


def test_bundle_reproducible_and_one_file_change(setup):
    common, bundle, _, _ = setup
    assert prepare(*common) == bundle
    candidates = bundle["candidates"]
    assert set(candidates) == {"B0", "H01_OUTPUT_RELIABILITY", "H02_RULE_COVERAGE",
                               "H03_MULTILINGUAL", "H04_SAFE_BOUNDARIES", "H05_ARTICLE_SELECTION"}
    assert candidates["H01_OUTPUT_RELIABILITY"]["state"] == "NEEDS_DESIGN"
    assert candidates["H01_OUTPUT_RELIABILITY"]["prompts"] is None
    base = candidates["B0"]["prompts"]
    assert set(base) == set(NAMES)
    for cid, candidate in candidates.items():
        if cid == "B0" or candidate["prompts"] is None:
            continue
        assert candidate["state"] == "PROPOSED_REVIEW_REQUIRED"
        assert [k for k in NAMES if candidate["prompts"][k] != base[k]] == [candidate["changed_file"]]
    assert "reg-3" in candidates["H02_RULE_COVERAGE"]["prompts"]["judge_decision_chat_output.txt"]
    assert "warn:" in candidates["H04_SAFE_BOUNDARIES"]["prompts"]["judge_decision_chat_output.txt"]
    assert "original fictional" not in json.dumps(bundle)


def test_real_detector_and_adapter_no_network_and_request_isolation(setup, monkeypatch):
    def forbidden(**kwargs):
        raise AssertionError("network factory must not be called")
    monkeypatch.setattr(harness.BedrockChatClient, "from_environment", forbidden)
    base = run(setup)
    multilingual = run(setup, "H03_MULTILINGUAL")
    article = run(setup, "H05_ARTICLE_SELECTION")
    assert base["prediction_complete"] and multilingual["prediction_complete"] and article["prediction_complete"]
    for recs in zip(base["results"]["results"], multilingual["results"]["results"],
                    article["results"]["results"]):
        x, y, z = [r["response"]["output"] for r in recs]
        assert x["is_violation"] == y["is_violation"] == z["is_violation"]
        assert x["calls"][0]["request_sha256"] != y["calls"][0]["request_sha256"]
        assert x["calls"][0]["request_sha256"] == z["calls"][0]["request_sha256"]
        if x["is_violation"]:
            assert x["calls"][1]["request_sha256"] == y["calls"][1]["request_sha256"]
            assert x["calls"][1]["request_sha256"] != z["calls"][1]["request_sha256"]
        for out in (x, y, z):
            assert out["cost_usd"] is None and out["latency_sec"] is None
            assert out["usage_complete"] is False and out["measurement_kind"] == "synthetic"
    rerun = run(setup)
    hashes = lambda result: [[c["request_sha256"] for c in r["response"]["output"]["calls"]]
                             for r in result["results"]["results"]]
    assert hashes(base) == hashes(rerun)
    assert base["synthetic"] is True


@pytest.mark.parametrize("fault", ["lock", "prompt", "rules", "engine", "model", "scope"])
def test_bundle_tampering_rejected(setup, fault):
    _, bundle, _, _ = setup
    b = copy.deepcopy(bundle)
    if fault == "prompt":
        b["candidates"]["B0"]["prompts"]["judge_article.txt"] += " altered"
    elif fault == "rules":
        b["rules_sha256"] = "0"*64
    elif fault == "engine":
        b["engine_sha256"] = {}
    elif fault == "model":
        b["model"] = "wrong"
    elif fault == "scope":
        b["scope"] = "test"
    with pytest.raises(ValueError, match="lock|recomputation"):
        run(setup, bundle=b, lock="0"*64 if fault == "lock" else None)


@pytest.mark.parametrize("fault", ["missing", "extra", "unused", "exhausted", "schema"])
def test_synthetic_fixture_failures(setup, fault):
    _, _, script, dev = setup
    s = copy.deepcopy(script)
    pid = dev[0]["vars"]["id"]
    if fault == "missing":
        s["cases"].pop(pid)
    elif fault == "extra":
        s["cases"]["unexpected"] = s["cases"][pid]
    elif fault == "unused":
        s["cases"][pid].append({"failure": True})
    elif fault == "exhausted":
        s["cases"][pid] = [{"failure": True}]
    elif fault == "schema":
        s["schema"] = "wrong"
    with pytest.raises(ValueError, match="fixture"):
        run(setup, script=s)


def test_blocked_hypothesis_not_executable(setup):
    with pytest.raises(ValueError, match="not executable"):
        run(setup, "H01_OUTPUT_RELIABILITY")


def test_retry_request_is_traced(setup):
    _, _, script, dev = setup
    s = copy.deepcopy(script)
    pid = dev[0]["vars"]["id"]
    s["cases"][pid].insert(0, {"failure": True})
    result = run(setup, script=s)
    out = result["results"]["results"][0]["response"]["output"]
    assert out["attempts"] == 2
    assert out["failed_calls"] == 1
    assert out["calls"][0]["request_sha256"] == out["calls"][1]["request_sha256"]


def test_synthetic_live_mixing_rejected(setup):
    common, _, _, _ = setup
    source, split, baseline, plan, _ = common
    with pytest.raises(ValueError, match="synthetic baseline"):
        build_plan(source, split, baseline, MODEL, REGION, evidence_kind="declared_live")
    declared_base = json.loads(baseline)
    declared_base.pop("synthetic")
    raw = canonical(declared_base)
    live = build_plan(source, split, raw, MODEL, REGION, evidence_kind="declared_live")
    lock = digest(canonical(live))
    bundle = prepare(source, split, raw, live, lock)
    with pytest.raises(ValueError, match="live plan"):
        simulate(source, split, raw, live, lock, bundle, digest(canonical(bundle)), "B0", b"{}")
    mock = canonical(run(setup, "H03_MULTILINGUAL"))
    result = select_candidates(source, split, raw, live, {"H03_MULTILINGUAL": mock},
                               expected_plan_sha256=lock)
    assert result["rows"]["H03_MULTILINGUAL"]["status"] == "INVALID"
