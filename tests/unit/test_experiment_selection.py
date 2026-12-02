"""開発分割の候補計画・制約付きPareto選定を合成原票で検証する。"""
import copy
import json
import sys
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "evals" / "promptfoo"))
from experiment_selection import build_plan, canonical, digest, dominates, select_candidates
from split_pjt04_dataset import DEFAULT_SEED, LANGS, make_outputs

MODEL = "synthetic-offline"
REGION = "offline"


def fixture(tmp_path):
    cases = []
    for label in (True, False):
        for n in range(10):
            gid = f"synthetic-{label}-{n}"
            for lang in sorted(LANGS):
                cases.append({"vars": {
                    "id": f"{gid}-{lang}", "scenario_id": gid, "language": lang,
                    "text": f"fictional {gid} {lang}", "expected_is_violation": label,
                    "expected_article": "rule" if label else "", "category": "boundary",
                }})
    source = yaml.safe_dump(cases, allow_unicode=True).encode("utf-8")
    files, _ = make_outputs(source, DEFAULT_SEED)
    split = tmp_path / "split"
    split.mkdir()
    for name, raw in files.items():
        (split / name).write_bytes(raw)
    dev = yaml.safe_load(files["dev.yaml"])
    positive = sorted({x["vars"]["scenario_id"] for x in dev if x["vars"]["expected_is_violation"]})
    negative = sorted({x["vars"]["scenario_id"] for x in dev if not x["vars"]["expected_is_violation"]})
    miss = positive[0] + "-ja"
    newmiss = positive[1] + "-en"
    othermiss = positive[2] + "-en"
    fp = {negative[0] + "-" + lang for lang in LANGS}
    wrong = positive[3] + "-fr"

    def raw(selected, *, misses=(), fps=(), wrong_article=(), unresolved=(),
            cost=.001, latency=1.0, model=MODEL):
        rows = []
        for c in selected:
            v = copy.deepcopy(c["vars"])
            pid = v["id"]
            expected = v["expected_is_violation"]
            pred = (expected and pid not in misses) or (not expected and pid in fps)
            error = "synthetic failure" if pid in unresolved else None
            rows.append({"vars": v, "response": {"output": {
                "is_violation": None if error else pred, "error": error,
                "article_id": ("other" if pid in wrong_article else v["expected_article"]) if pred else None,
                "method": "Bedrock", "cost_usd": cost, "latency_sec": latency,
                "usage_complete": cost is not None,
                "calls": [{"api": "bedrock", "model": model, "region": REGION, "status": "ok"}],
            }}})
        return canonical({"synthetic": True, "results": {"results": rows}})

    baseline = raw(cases, misses={miss}, fps=fp, wrong_article={wrong})
    return source, split, baseline, dev, raw, miss, newmiss, othermiss, fp


def plan_of(f, **kwargs):
    source, split, baseline, *_ = f
    return build_plan(source, split, baseline, MODEL, REGION,
                      evidence_kind="synthetic", **kwargs)


def select(f, plan, records, lock=None):
    return select_candidates(*f[:3], plan, records,
                             expected_plan_sha256=lock or digest(canonical(plan)))


def test_plan_is_fixed_and_reproducible(tmp_path):
    f = fixture(tmp_path)
    p = plan_of(f)
    assert p == plan_of(f)
    assert p["expected_dev_cases"] == 72
    assert set(p["candidates"]) == {
        "H02_RULE_COVERAGE", "H03_MULTILINGUAL", "H04_SAFE_BOUNDARIES", "H05_ARTICLE_SELECTION"}
    assert p["scope"] == "dev_only" and p["evidence_kind"] == "synthetic"
    assert all(x["state"] == "PROPOSED_NOT_IMPLEMENTED" for x in p["candidates"].values())
    assert "fictional" not in json.dumps(p)


def test_risk_constrained_frontier_rejects_f1_best(tmp_path):
    f = fixture(tmp_path)
    p = plan_of(f)
    _, _, _, dev, raw, miss, newmiss, _, fp = f
    # 比較候補A: 見逃し回復。B: 同じFN数でも別言語に新規FN。
    # F1のみではBが最良になるが、言語別の制約で排除される。
    records = {
        "H02_RULE_COVERAGE": raw(dev, fps=set(sorted(fp)[:3]), cost=.0008, latency=.8),
        "H03_MULTILINGUAL": raw(dev, misses={newmiss}, cost=.0007, latency=.7),
        "H04_SAFE_BOUNDARIES": raw(dev, misses={miss}, fps=set(sorted(fp)[:2]), cost=.0004, latency=.5),
        "H05_ARTICLE_SELECTION": raw(dev, misses={miss}, fps=fp, cost=.001, latency=1.0),
    }
    r = select(f, p, records)
    assert r["status"] == "FRONTIER_AVAILABLE"
    assert r["f1_only_best"] == ["H03_MULTILINGUAL"]
    assert r["rows"]["H03_MULTILINGUAL"]["status"] == "FAIL"
    assert "FN increased: en" in r["rows"]["H03_MULTILINGUAL"]["reasons"]
    assert set(r["observed_frontier"]) == {"H02_RULE_COVERAGE", "H04_SAFE_BOUNDARIES"}
    assert r["rows"]["B0"]["dominated_by"]
    assert r["decision"] == "NO_DEPLOYMENT_DECISION"


def test_incomplete_family_and_missing_objective(tmp_path):
    f = fixture(tmp_path)
    p = plan_of(f)
    _, _, _, dev, raw, *_ = f
    r = select(f, p, {"H02_RULE_COVERAGE": raw(dev, cost=None)})
    assert r["status"] == "HOLD_INCOMPLETE_FAMILY"
    assert r["rows"]["H02_RULE_COVERAGE"]["status"] == "HOLD"
    assert r["rows"]["H02_RULE_COVERAGE"]["objectives"]["estimated_cost_usd"] is None
    assert "H03_MULTILINGUAL" in r["blocked_candidates"]
    assert "H02_RULE_COVERAGE" not in r["observed_frontier"]


def test_known_regression_survives_unresolved(tmp_path):
    f = fixture(tmp_path)
    p = plan_of(f)
    _, _, _, dev, raw, miss, newmiss, othermiss, _ = f
    unknown = next(x["vars"]["id"] for x in dev if not x["vars"]["expected_is_violation"])
    r = select(f, p, {"H02_RULE_COVERAGE": raw(
        dev, misses={miss, newmiss, othermiss}, unresolved={unknown})})
    row = r["rows"]["H02_RULE_COVERAGE"]
    assert row["status"] == "FAIL"
    assert "FN increased: overall" in row["reasons"]
    assert "candidate predictions unresolved" in row["reasons"]


@pytest.mark.parametrize("fault", ["missing", "wrong_model", "extra", "duplicate", "holdout"])
def test_receipt_integrity_faults(tmp_path, fault):
    f = fixture(tmp_path)
    p = plan_of(f)
    _, _, _, dev, raw, *_ = f
    selected = list(dev)
    if fault == "missing":
        selected.pop()
    elif fault == "extra":
        extra = copy.deepcopy(dev[0])
        extra["vars"]["id"] = "extra"
        selected.append(extra)
    elif fault == "duplicate":
        selected.append(copy.deepcopy(dev[0]))
    elif fault == "holdout":
        selected = yaml.safe_load((f[1] / "test.yaml").read_bytes())
    result = select(f, p, {"H02_RULE_COVERAGE": raw(
        selected, model="wrong" if fault == "wrong_model" else MODEL)})
    assert result["rows"]["H02_RULE_COVERAGE"]["status"] == "INVALID"


def test_plan_lock_and_candidate_family(tmp_path):
    f = fixture(tmp_path)
    p = plan_of(f)
    with pytest.raises(ValueError, match="lock"):
        select(f, p, {}, lock="0"*64)
    tampered = copy.deepcopy(p)
    tampered["candidates"].pop("H02_RULE_COVERAGE")
    with pytest.raises(ValueError, match="recomputation"):
        select(f, tampered, {})
    with pytest.raises(ValueError, match="unexpected"):
        select(f, p, {"unregistered": b"{}"})


def test_budget_caps_and_missing_latency(tmp_path):
    f = fixture(tmp_path)
    p = plan_of(f, max_cost_usd=.05, max_p95_sec=.9)
    _, _, _, dev, raw, *_ = f
    result = select(f, p, {"H02_RULE_COVERAGE": raw(dev, cost=.0005, latency=None)})
    assert result["rows"]["B0"]["status"] == "FAIL"
    assert result["rows"]["H02_RULE_COVERAGE"]["status"] == "HOLD"
    assert result["rows"]["H02_RULE_COVERAGE"]["objectives"]["p95_sec"] is None


def test_dominance_requires_strict_improvement():
    a = {"fp": 2, "worst_language_recall": .9, "estimated_cost_usd": .05, "p95_sec": 1}
    assert not dominates(a, a)
    assert dominates({**a, "fp": 1}, a)
    assert not dominates({**a, "fp": 1, "p95_sec": 2}, a)


@pytest.mark.parametrize("cap", [-1, True, float("inf"), float("nan")])
def test_bad_budget_rejected(tmp_path, cap):
    with pytest.raises(ValueError, match="cap"):
        plan_of(fixture(tmp_path), max_cost_usd=cap)
