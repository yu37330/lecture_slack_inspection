"""対応付き群ブートストラップ・標本数計算の検証（合成データのみ）。"""
import copy
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "evals" / "promptfoo"))
from paired_statistics import (LANGS, minimum_zero_miss_groups, paired_statistics,
                               sample_size_plan, zero_miss_upper_bound)


def pairs():
    baseline, candidate = [], []
    for gid, positive, bo, co in (
        ("p1", True, "fn", "tp"), ("p2", True, "tp", "fn"),
        ("p3", True, "tp", "tp"), ("p4", True, "fn", "fn"),
        ("n1", False, "fp", "tn"), ("n2", False, "tn", "fp"),
        ("n3", False, "tn", "tn"), ("n4", False, "fp", "tn"),
    ):
        for lang in sorted(LANGS):
            row = {"id": f"{gid}-{lang}", "scenario_id": gid, "language": lang,
                   "language_bucket": lang, "expected_rule": "rule" if positive else "(safe)"}
            baseline.append({**row, "outcome": bo})
            candidate.append({**row, "outcome": co})
    return baseline, candidate


def test_point_estimate_and_group_count():
    b, c = pairs()
    r = paired_statistics(b, c, repetitions=1000)
    p = r["overall"]["recall"]
    assert p["cases"] == 24 and p["scenario_groups"] == 4
    assert p["baseline_rate"] == p["candidate_rate"] == 0.5
    assert p["delta"] == 0
    assert p["exploratory_interval_95"][0] < 0 < p["exploratory_interval_95"][1]
    q = r["overall"]["false_positive_rate"]
    assert q["delta"] == -0.25
    assert r["language"]["ja"]["recall"]["cases"] == 4
    assert r["positive_group_risk"]["positive_groups"] == 4
    assert r["positive_group_risk"]["newly_missed_groups"] == 1
    assert r["positive_group_risk"]["recovered_groups"] == 1


def test_reproducible_and_order_invariant():
    b, c = pairs()
    assert paired_statistics(b, c) == paired_statistics(list(reversed(b)), list(reversed(c)))


def test_translation_correlation_preserved():
    b, c = pairs()
    r = paired_statistics(b, c, repetitions=3000)
    # 6言語の結果が各群で全く同じため、全体と各言語の再標本化結果が一致する。
    assert r["overall"]["recall"]["exploratory_interval_95"] == r["language"]["ja"]["recall"]["exploratory_interval_95"]


def test_no_variation_is_not_proof():
    b, _ = pairs()
    r = paired_statistics(b, copy.deepcopy(b))
    assert r["overall"]["recall"]["status"] == "DEGENERATE_INTERVAL"
    assert r["overall"]["recall"]["delta"] == 0
    assert r["overall"]["recall"]["exploratory_interval_95"] is None


def test_unresolved_blocks_only_affected_metric():
    b, c = pairs()
    c[0]["outcome"] = "unresolved_positive"
    r = paired_statistics(b, c)
    assert r["overall"]["recall"]["status"] == "HOLD_UNRESOLVED"
    assert r["overall"]["recall"]["delta"] is None
    assert r["overall"]["false_positive_rate"]["delta"] == -0.25
    assert r["positive_group_risk"]["unresolved_groups"] == 1


def test_no_positive_group_and_one_negative_group():
    b, c = pairs()
    b, c = [r for r in b if r["scenario_id"] == "n1"], [r for r in c if r["scenario_id"] == "n1"]
    r = paired_statistics(b, c)
    assert r["overall"]["recall"]["status"] == "NOT_APPLICABLE"
    assert r["overall"]["false_positive_rate"]["status"] == "INSUFFICIENT_GROUPS"


def test_mixed_stratum_and_language():
    b, c = pairs()
    row = {"id": "mix", "scenario_id": "mixed", "language": "ja+en",
           "language_bucket": "mixed", "expected_rule": "rule"}
    b.append({**row, "outcome": "fn"})
    c.append({**row, "outcome": "tp"})
    r = paired_statistics(b, c)
    assert r["overall"]["recall"]["cases"] == 25
    assert r["overall"]["recall"]["strata_groups"] == {"mixed": 1, "parallel": 4}
    assert r["overall"]["recall"]["delta"] == pytest.approx(1/25)
    assert r["language"]["mixed"]["recall"]["status"] == "INSUFFICIENT_GROUPS"


@pytest.mark.parametrize("mutation", ["missing", "duplicate", "label", "rule", "group", "language", "bucket"])
def test_invalid_pairs_rejected(mutation):
    b, c = pairs()
    if mutation == "missing":
        c.pop()
    elif mutation == "duplicate":
        c.append(copy.deepcopy(c[0]))
    elif mutation == "label":
        c[0]["outcome"] = "tn"
    elif mutation == "rule":
        c[0]["expected_rule"] = "wrong"
    elif mutation == "group":
        c[0]["scenario_id"] = "wrong"
    elif mutation == "language":
        c[0]["language"] = "wrong"
    elif mutation == "bucket":
        c[0]["language_bucket"] = "wrong"
    with pytest.raises(ValueError):
        paired_statistics(b, c)


def test_incomplete_scenario_rejected():
    b, c = pairs()
    with pytest.raises(ValueError, match="translation"):
        paired_statistics(b[:-1], c[:-1])


@pytest.mark.parametrize("risk,family,n", [(0.05,1,59),(0.01,1,299),(0.05,5,90),(0.01,5,459)])
def test_sample_size_minimality(risk, family, n):
    assert minimum_zero_miss_groups(risk, 0.05, family) == n
    assert zero_miss_upper_bound(n, 0.05, family) <= risk
    assert zero_miss_upper_bound(n-1, 0.05, family) > risk


def test_six_groups_not_six_translations_as_independent():
    assert zero_miss_upper_bound(6) == pytest.approx(0.393037768997)
    assert sample_size_plan()["scope"].startswith("planning illustration")


@pytest.mark.parametrize("risk,error,family", [(0,.05,1),(1,.05,1),(.05,0,1),(.05,1,1),(.05,.05,0),(.05,.05,True)])
def test_invalid_plan_inputs(risk,error,family):
    with pytest.raises(ValueError):
        minimum_zero_miss_groups(risk,error,family)


@pytest.mark.parametrize("repetitions,seed", [(0,1),(20001,1),(True,1),(1000,"seed")])
def test_invalid_bootstrap_parameters(repetitions,seed):
    b,c = pairs()
    with pytest.raises(ValueError):
        paired_statistics(b,c,repetitions=repetitions,seed=seed)


def test_diagnostic_cli_includes_statistics(tmp_path):
    import json
    import subprocess
    import yaml
    from split_pjt04_dataset import make_outputs, DEFAULT_SEED

    baseline, candidate = pairs()
    cases = []
    for row in baseline:
        positive = row["outcome"] in ("tp", "fn")
        cases.append({"vars": {
            "id": row["id"], "scenario_id": row["scenario_id"],
            "language": row["language"], "text": "synthetic " + row["id"],
            "expected_is_violation": positive,
            "expected_article": "rule" if positive else "",
        }})
    source = yaml.safe_dump(cases, allow_unicode=True).encode("utf-8")
    src = tmp_path / "synthetic.yaml"
    src.write_bytes(source)
    files, manifest = make_outputs(source, DEFAULT_SEED)
    split = tmp_path / "split"
    split.mkdir()
    for name, body in files.items():
        (split / name).write_bytes(body)
    dev = yaml.safe_load(files["dev.yaml"])

    def receipt(selected, rows):
        by_id = {r["id"]: r for r in rows}
        return {"synthetic": True, "results": {"results": [
            {"vars": c["vars"], "response": {"output": {
                "is_violation": by_id[c["vars"]["id"]]["outcome"] in ("tp", "fp"),
                "article_id": c["vars"]["expected_article"],
                "method": "Bedrock", "error": None, "cost_usd": None,
                "usage_complete": False,
                "calls": [{"api": "bedrock", "model": "synthetic-offline",
                           "region": "offline", "status": "ok"}],
            }}} for c in selected
        ]}}

    b = tmp_path / "synthetic_baseline.json"
    c = tmp_path / "synthetic_candidate.json"
    b.write_text(json.dumps(receipt(cases, baseline)), encoding="utf-8")
    c.write_text(json.dumps(receipt(dev, candidate)), encoding="utf-8")
    output = tmp_path / "synthetic_report.json"
    script = Path(__file__).resolve().parents[2] / "evals" / "promptfoo" / "diagnose_pjt04.py"
    p = subprocess.run([
        sys.executable, str(script), "--dataset", str(src), "--split", str(split),
        "--baseline", str(b), "--model", "synthetic-offline", "--region", "offline",
        "--candidate", str(c), "--candidate-model", "synthetic-offline",
        "--candidate-region", "offline", "--output", str(output),
    ], capture_output=True, text=True, encoding="utf-8")
    assert p.returncode == 0, p.stderr
    report = json.loads(output.read_text(encoding="utf-8"))
    stats = report["statistical_comparison"]
    assert stats["scope"].startswith("development-only")
    assert stats["overall"]["recall"]["scenario_groups"] == 2
    assert stats["overall"]["false_positive_rate"]["scenario_groups"] == 2
    assert report["dev_sha256"] == manifest["splits"]["dev"]["sha256"]
    assert report["independent_evaluation_sample_plan"]["minimum_groups"][0]["positive_groups"] == 59
