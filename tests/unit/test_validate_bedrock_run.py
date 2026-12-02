"""PJT04評価原票の集計完全性を合成データで検証する。"""
import copy
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "evals" / "promptfoo"))
from validate_bedrock_run import validate_run

MODEL = "amazon.nova-micro-v1:0"
REGION = "ap-northeast-1"


def fixtures():
    cases = [
        {"vars": {"id": "case1", "scenario_id": "s1", "language": "ja",
                  "text": "synthetic safe", "expected_is_violation": False, "expected_article": ""}},
        {"vars": {"id": "case2", "scenario_id": "s2", "language": "en",
                  "text": "synthetic warn", "expected_is_violation": True, "expected_article": "11-xvi"}},
    ]
    rows = [{"vars": copy.deepcopy(c["vars"]), "response": {"output": {
        "is_violation": c["vars"]["expected_is_violation"],
        "method": "Bedrock", "error": None, "cost_usd": 0.001,
        "usage_complete": True, "calls": [{"api": "bedrock", "model": MODEL,
                                            "region": REGION, "status": "ok"}]}}}
        for c in cases]
    return cases, rows


def test_valid_run_and_language_metrics():
    cases, rows = fixtures()
    r = validate_run(cases, rows, MODEL, REGION)
    assert r["integrity_pass"] and r["prediction_complete"] and r["cost_complete"]
    assert r["total_cost_usd"] == pytest.approx(0.002)
    assert r["by_language"]["ja"]["tn"] == 1
    assert r["by_language"]["en"]["tp"] == 1


@pytest.mark.parametrize("mutation,key", [
    ("missing", "missing"),
    ("duplicate", "duplicate"),
    ("unexpected", "unexpected"),
    ("label", "input_mismatch"),
    ("text", "input_mismatch"),
    ("model", "model_mismatch"),
    ("region", "region_mismatch"),
    ("method", "method_mismatch"),
    ("calls", "missing_call_evidence"),
])
def test_structural_faults(mutation, key):
    cases, rows = fixtures()
    o = rows[0]["response"]["output"]
    if mutation == "missing":
        rows.pop()
    elif mutation == "duplicate":
        rows.append(copy.deepcopy(rows[0]))
    elif mutation == "unexpected":
        rows[0]["vars"]["id"] = "other"
    elif mutation == "label":
        rows[0]["vars"]["expected_is_violation"] = True
    elif mutation == "text":
        rows[0]["vars"]["text"] = "changed"
    elif mutation == "model":
        o["calls"][0]["model"] = "wrong"
    elif mutation == "region":
        o["calls"][0]["region"] = "wrong"
    elif mutation == "method":
        o["method"] = "Luna"
    elif mutation == "calls":
        o["calls"] = []
    r = validate_run(cases, rows, MODEL, REGION)
    assert not r["integrity_pass"] and not r["prediction_complete"]
    assert r["counts"][key] >= 1 and r["total_cost_usd"] is None


@pytest.mark.parametrize("kind", ["error", "null", "string"])
def test_unresolved_prediction_is_not_safe(kind):
    cases, rows = fixtures()
    o = rows[0]["response"]["output"]
    if kind == "error":
        o["error"] = "failure"
    elif kind == "null":
        o["is_violation"] = None
    else:
        o["is_violation"] = "false"
    r = validate_run(cases, rows, MODEL, REGION)
    assert r["integrity_pass"] and not r["prediction_complete"]
    assert r["counts"]["unresolved"] == 1
    assert r["by_language"]["ja"].get("tn", 0) == 0


def test_unknown_cost_is_not_zero():
    cases, rows = fixtures()
    rows[0]["response"]["output"]["cost_usd"] = None
    r = validate_run(cases, rows, MODEL, REGION)
    assert r["prediction_complete"] and not r["cost_complete"]
    assert r["total_cost_usd"] is None and r["counts"]["cost_unknown"] == 1


def test_incorrect_prediction_is_still_valid_measurement():
    cases, rows = fixtures()
    rows[1]["response"]["output"]["is_violation"] = False
    r = validate_run(cases, rows, MODEL, REGION)
    assert r["prediction_complete"]
    assert r["by_language"]["en"]["fn"] == 1


def test_empty_expected_is_rejected():
    with pytest.raises(ValueError, match="empty"):
        validate_run([], [], MODEL)


def test_summary_cli_uses_utf8_on_windows_codepage(tmp_path):
    import json
    import os
    import subprocess

    _, rows = fixtures()
    # 正例なしの言語で未定義の比率「—」が出る。
    result = tmp_path / "receipt.json"
    result.write_text(json.dumps({"results": {"results": rows}}, ensure_ascii=False),
                      encoding="utf-8")
    script = Path(__file__).resolve().parents[2] / "evals" / "promptfoo" / "summarize.py"
    env = dict(os.environ, PYTHONIOENCODING="cp932")
    p = subprocess.run([sys.executable, str(script), str(result)],
                       env=env, capture_output=True)
    assert p.returncode == 0, p.stderr.decode("cp932", errors="replace")
    assert "再現率" in p.stdout.decode("utf-8")
    assert "—" in p.stdout.decode("utf-8")
