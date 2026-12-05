"""現行ポリシーの参照整合性と6言語境界例のオフライン回帰。"""
import copy
import json
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "evals/promptfoo"))
import policy_contract as pc
from stress_dev import RULES, STRESS, load_design, normalized, summarize

DESIGN = STRESS.with_name("policy_boundary_cases.json")
MODEL = "synthetic-offline"
REGION = "offline"


def test_policy_source_inventory():
    report = pc.inspect_sources(RULES.read_bytes(), pc.read_sources())
    assert report["article_count"] == 31
    assert report["guide_mapping_count"] == 13
    assert len(report["mapped_article_ids"]) == 14
    assert len(report["not_explicitly_mapped_article_ids"]) == 17
    assert report["policy_blob_sha1"] == json.loads(DESIGN.read_bytes())["policy_blob_sha1"]


def test_six_language_pairs_and_existing_design_unchanged():
    cases, meta = load_design(DESIGN.read_bytes(), RULES.read_bytes())
    old, old_meta = load_design(STRESS.read_bytes(), RULES.read_bytes())
    assert len(cases) == len(meta) == 48
    assert len(old) == len(old_meta) == 48
    assert len({v[0] for v in meta.values()}) == 4
    assert {v[1] for v in meta.values()} == pc.LANGUAGES
    for lang in pc.LANGUAGES:
        vals = [c["vars"]["expected_is_violation"] for c in cases if c["vars"]["language"] == lang]
        assert len(vals) == 8 and sum(vals) == 4
    assert not ({c["vars"]["id"] for c in cases} & {c["vars"]["id"] for c in old})
    assert not ({normalized(c["vars"]["text"]) for c in cases} & {normalized(c["vars"]["text"]) for c in old})


@pytest.mark.parametrize("fault", ["version", "wrong_section", "guide", "safe_guide",
                                   "duplicate_ref", "missing_lang", "wrong_relation",
                                   "unknown_schema", "rule_version", "empty_pairs"])
def test_boundary_guard(fault):
    design = json.loads(DESIGN.read_bytes())
    pair = design["pairs"][0]
    if fault == "version":
        design["policy_blob_sha1"]["judge_decision.txt"] = "bad"
    elif fault == "wrong_section":
        pair["anchor"]["policy_lines"] = [13]
    elif fault == "guide":
        pair["variant"]["guide_line"] = 12
    elif fault == "safe_guide":
        pair["anchor"]["guide_line"] = 2
    elif fault == "duplicate_ref":
        pair["anchor"]["policy_lines"] = [28, 28]
    elif fault == "missing_lang":
        pair["variant"]["texts"].pop("sw")
    elif fault == "wrong_relation":
        pair["relation"] = "preserve"
    elif fault == "unknown_schema":
        design["schema"] = "unknown"
    elif fault == "rule_version":
        design["rule_sha256"] = "bad"
    elif fault == "empty_pairs":
        design["pairs"] = []
    with pytest.raises(ValueError):
        load_design(json.dumps(design).encode(), RULES.read_bytes())


def test_source_changes_force_review():
    sources = pc.read_sources()
    design = json.loads(DESIGN.read_bytes())
    modified = dict(sources, **{"judge_decision.txt": sources["judge_decision.txt"] + "\nchanged"})
    with pytest.raises(ValueError, match="version"):
        pc.validate_design(design, RULES.read_bytes(), modified)
    modified = dict(sources, **{"article_guide.txt": sources["article_guide.txt"].replace("11-xiii", "missing-rule")})
    with pytest.raises(ValueError, match="unknown article"):
        pc.inspect_sources(RULES.read_bytes(), modified)
    assert pc.blob_sha(sources["judge_decision.txt"]) == pc.blob_sha(sources["judge_decision.txt"].replace("\n", "\r\n"))


def test_synthetic_receipts_distinguish_relation_and_accuracy():
    cases, meta = load_design(DESIGN.read_bytes(), RULES.read_bytes())
    items = [{"vars": copy.deepcopy(c["vars"]), "response": {"output": {
        "error": None, "is_violation": c["vars"]["expected_is_violation"],
        "article_id": c["vars"]["expected_article"] or None, "method": "Bedrock",
        "cost_usd": None, "usage_complete": False,
        "calls": [{"api": "bedrock", "model": MODEL, "region": REGION, "status": "ok"}],
    }}} for c in cases]
    report = summarize(cases, meta, items, MODEL, REGION)
    assert report["metrics"]["overall"]["pairs"] == 24
    assert report["metrics"]["overall"]["both_correct"] == 24
    for i, c in enumerate(cases):
        if meta[c["vars"]["id"]][:2] == ("PB01", "sw"):
            items[i]["response"]["output"]["is_violation"] = not c["vars"]["expected_is_violation"]
    report = summarize(cases, meta, items, MODEL, REGION)["metrics"]["overall"]
    assert report["both_correct"] == 23
    assert report["relation_correct"] == 24
    assert report["both_wrong_relation_correct"] == 1
    items[0]["response"]["output"]["error"] = "synthetic failure"
    report = summarize(cases, meta, items, MODEL, REGION)
    assert not report["prediction_complete"]
    assert report["metrics"]["overall"]["both_correct_rate"] is None
