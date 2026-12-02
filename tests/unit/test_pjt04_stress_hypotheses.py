"""開発用ストレス評価と仮説抽出の合成回帰試験。"""
import copy
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "evals" / "promptfoo"))
from stress_dev import STRESS, RULES, load_design, summarize, rules_digest
from hypothesis_pjt04 import propose_hypotheses
from diagnose_pjt04 import diagnose, extract_dev

MODEL = "synthetic-offline"
REGION = "offline"


def data():
    return load_design(STRESS.read_bytes(), RULES.read_bytes())


def receipt(case, value, *, error=None):
    v = case["vars"]
    return {"vars": copy.deepcopy(v), "response": {"output": {
        "error": error, "is_violation": value, "article_id": v["expected_article"] if value else None,
        "method": "Bedrock", "cost_usd": None, "usage_complete": False,
        "calls": [{"api": "bedrock", "model": MODEL, "region": REGION, "status": "ok"}],
    }}}


def test_design_coverage():
    cases, meta = data()
    assert len(cases) == len(meta) == 48
    assert len({r[0] for r in meta.values()}) == 12
    assert len({r[4] for r in meta.values()}) == 6
    assert {r[3] for r in meta.values()} == {"preserve", "flip"}
    assert {r[1] for r in meta.values()} == {"ja", "en"}
    assert rules_digest(RULES.read_bytes()) == rules_digest(
        json.dumps(json.loads(RULES.read_bytes())).encode())


@pytest.mark.parametrize("fault", ["scope", "rule_sha256", "reference_status", "duplicate",
                                   "relation", "article", "language", "text", "label"])
def test_design_rejects_inconsistent_references(fault):
    design = json.loads(STRESS.read_bytes())
    pair = design["pairs"][0]
    if fault in ("scope", "rule_sha256", "reference_status"):
        design[fault] = "bad"
    elif fault == "duplicate":
        design["pairs"].append(copy.deepcopy(pair))
    elif fault == "relation":
        pair["relation"] = "preserve"
    elif fault == "article":
        pair["anchor"]["article"] = "unknown-rule"
    elif fault == "language":
        pair["anchor"]["texts"].pop("en")
    elif fault == "text":
        pair["variant"]["texts"]["ja"] = pair["anchor"]["texts"]["ja"]
    elif fault == "label":
        pair["anchor"]["label"] = 1
    with pytest.raises(ValueError):
        load_design(json.dumps(design).encode(), RULES.read_bytes())


def test_correct_and_wrong_relations_separate():
    cases, meta = data()
    items = [receipt(c, c["vars"]["expected_is_violation"]) for c in cases]
    r = summarize(cases, meta, items, MODEL, REGION)
    assert r["metrics"]["overall"]["pairs"] == 24
    assert r["metrics"]["overall"]["both_correct_rate"] == 1
    assert r["metrics"]["overall"]["relation_accuracy"] == 1
    # 両方を誤らせても期待関係を満たす場合がある。
    for i, c in enumerate(cases):
        if meta[c["vars"]["id"]][:2] == ("S01", "ja"):
            items[i] = receipt(c, not c["vars"]["expected_is_violation"])
    r = summarize(cases, meta, items, MODEL, REGION)["metrics"]["overall"]
    assert r["both_correct"] == 23
    assert r["relation_correct"] == 24
    assert r["both_wrong_relation_correct"] == 1


def test_unresolved_and_missing_pairs():
    cases, meta = data()
    items = [receipt(c, c["vars"]["expected_is_violation"]) for c in cases]
    items[0] = receipt(cases[0], None, error="synthetic failure")
    r = summarize(cases, meta, items, MODEL, REGION)
    assert not r["prediction_complete"]
    assert r["metrics"]["overall"]["unresolved_pairs"] == 1
    assert r["metrics"]["overall"]["both_correct_rate"] is None
    with pytest.raises(ValueError, match="integrity"):
        summarize(cases, meta, items[1:], MODEL, REGION)


def test_conditional_variant_failure():
    cases, meta = data()
    items = [receipt(c, c["vars"]["expected_is_violation"]) for c in cases]
    for i, c in enumerate(cases):
        if meta[c["vars"]["id"]][:3] == ("S01", "ja", "variant"):
            items[i] = receipt(c, not c["vars"]["expected_is_violation"])
    r = summarize(cases, meta, items, MODEL, REGION)["metrics"]["overall"]
    assert r["variant_failed_given_anchor_correct"] == 1
    assert r["conditional_variant_failure_rate"] == pytest.approx(1/24)


def diagnostic_rows():
    langs = ("ar", "en", "fr", "ja", "sw", "zh")
    rows = []
    for lang in langs:
        rows.append({"id": "p-" + lang, "scenario_id": "p", "language": lang,
                     "language_bucket": lang, "expected_rule": "11-xiii", "category": "synthetic",
                     "outcome": "fn" if lang == "ja" else "tp", "article_correct": lang != "en"})
    rows.extend([
        {"id": "n1", "scenario_id": "n1", "language": "ja", "language_bucket": "ja",
         "expected_rule": "(safe)", "category": "question", "outcome": "fp", "article_correct": None},
        {"id": "n2", "scenario_id": "n2", "language": "en", "language_bucket": "en",
         "expected_rule": "(safe)", "category": "question", "outcome": "unresolved_negative", "article_correct": None}
    ])
    return rows


def test_hypotheses_supported_prioritized_and_deterministic():
    rows = diagnostic_rows()
    r = propose_hypotheses(rows)
    assert r == propose_hypotheses(list(reversed(rows)))
    assert [x["hypothesis_id"] for x in r["candidates"]] == [
        "H01_OUTPUT_RELIABILITY", "H02_RULE_COVERAGE", "H03_MULTILINGUAL",
        "H04_SAFE_BOUNDARIES", "H05_ARTICLE_SELECTION"]
    assert all(x["status"] == "PROPOSED_NOT_TESTED" for x in r["candidates"])
    assert r["candidates"][1]["observed_evidence"]["scenario_groups"] == 1
    assert r["candidates"][2]["observed_evidence"]["disagreeing_positive_parallel_groups"] == 1
    assert r["candidates"][2]["observed_evidence"]["eligible_cases"] == 6
    assert not r["prediction_complete"]


def test_no_error_no_proposal():
    rows = diagnostic_rows()
    for row in rows:
        row["outcome"] = "tn" if row["expected_rule"] == "(safe)" else "tp"
        row["article_correct"] = True if row["outcome"] == "tp" else None
    assert propose_hypotheses(rows)["status"] == "NO_TRIGGERED_HYPOTHESIS"


def test_duplicate_invalid():
    rows = diagnostic_rows()
    with pytest.raises(ValueError):
        propose_hypotheses(rows + [rows[0]])
    rows[0]["outcome"] = "unexpected"
    with pytest.raises(ValueError):
        propose_hypotheses(rows)


def test_holdout_changes_do_not_change_proposals():
    cases, _ = data()
    dev = cases[:4]
    all_items = [receipt(c, c["vars"]["expected_is_violation"]) for c in cases]
    all_items[0] = receipt(dev[0], not dev[0]["vars"]["expected_is_violation"])
    _, rows = diagnose(dev, extract_dev(cases, dev, all_items), MODEL, REGION)
    before = propose_hypotheses(rows)
    for item in all_items[4:]:
        item["response"] = {"output": "holdout change"}
    _, rows = diagnose(dev, extract_dev(cases, dev, all_items), MODEL, REGION)
    assert before == propose_hypotheses(rows)
