"""Adaptive Routerの学習・校正・固定評価を架空データで検証する。"""
import copy
import json
import sys
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "evals/promptfoo"))
from adaptive_router_pjt04 import build_plan, fit_policy, evaluate_frozen, features, partition_receipt
from experiment_selection import canonical, digest
from split_pjt04_dataset import DEFAULT_SEED, LANGS, make_outputs

IDENTITIES = {
    "micro": {"model": "synthetic-micro", "region": "offline"},
    "lite": {"model": "synthetic-lite", "region": "offline"},
}


@pytest.fixture(scope="module")
def sample(tmp_path_factory):
    root = tmp_path_factory.mktemp("router")
    cases = []
    for label in (True, False):
        for n in range(10):
            gid = f"fictional-{int(label)}-{n}"
            for lang in sorted(LANGS):
                # 疑問符にMicroの誤りが集中する意図的な合成分布。
                suffix = "?" if lang in ("ja", "en") else "."
                cases.append({"vars": {
                    "id": f"{gid}-{lang}", "scenario_id": gid, "language": lang,
                    "text": f"Synthetic case {gid} {lang}{suffix}",
                    "expected_is_violation": label, "expected_article": "reg-3" if label else "",
                }})
    raw = yaml.safe_dump(cases, allow_unicode=True).encode()
    files, _ = make_outputs(raw, DEFAULT_SEED)
    split = root / "split"
    split.mkdir()
    for name, body in files.items():
        (split / name).write_bytes(body)

    def receipt(part, role, *, alter=None, cost_missing=False):
        items = []
        for c in yaml.safe_load(files[part + ".yaml"]):
            v = copy.deepcopy(c["vars"])
            correct = v["expected_is_violation"]
            pred = (not correct if role == "micro" and "?" in v["text"] else correct)
            if alter is not None:
                pred = alter(v, pred)
            out = {
                "error": None, "is_violation": pred,
                "article_id": v["expected_article"] if pred else None,
                "method": "Bedrock", "cost_usd": None if cost_missing else (.0004 if role == "micro" else .001),
                "latency_sec": .4 if role == "micro" else 1.0,
                "usage_complete": not cost_missing,
                "calls": [{"api": "bedrock", "model": IDENTITIES[role]["model"], "region": "offline", "status": "ok"}],
            }
            items.append({"vars": v, "response": {"output": out}})
        return canonical({"synthetic": True, "results": {"results": items}})

    records = {s: {role: receipt(s, role) for role in IDENTITIES}
               for s in ("dev", "calibration", "test")}
    plan = build_plan(raw, split, IDENTITIES, evidence_kind="synthetic")
    lock = digest(canonical(plan))
    policy = fit_policy(raw, split, plan, lock, records["dev"], records["calibration"])
    return raw, split, plan, lock, policy, records, receipt


def evaluate(sample, *, policy=None, plan=None, test=None, lock=None, policy_lock=None):
    raw, split, p, l, frozen, records, _ = sample
    p = p if plan is None else plan
    frozen = frozen if policy is None else policy
    return evaluate_frozen(raw, split, p, l if lock is None else lock, frozen,
                           digest(canonical(frozen)) if policy_lock is None else policy_lock,
                           records["dev"], records["calibration"],
                           records["test"] if test is None else test)


def test_features_are_online_only():
    assert features("question?", False) == [9/400,1.,0.,0.,0.]
    assert features('https://example.invalid "x"', True)[2:] == [1.,1.,1.]
    with pytest.raises(ValueError, match="online"):
        features("abc", 1)


def test_fit_and_frozen_replay(sample):
    _, _, _, _, policy, _, _ = sample
    assert policy["training_status"] == "TRAINED"
    assert policy["dev_cases"] == 72 and policy["dev_rescue_cases"] == 24
    assert policy["selected_trial"]["lite_posts"] == 8
    r = evaluate(sample)
    methods = r["methods"]
    assert r["test_cases"] == 24 and methods["learned"]["lite_posts"] == 8
    assert methods["learned"]["micro_posts"] == 24
    assert methods["micro_only"]["metrics"]["fn"] == 4
    assert methods["micro_only"]["metrics"]["fp"] == 4
    assert methods["learned"]["metrics"]["fn"] == methods["learned"]["metrics"]["fp"] == 0
    assert r["observed_micro_gate"] == r["observed_lite_quality_gate"] == "PASS"
    assert r["same_routes_as_fixed"] is True
    assert r["random_same_routes"]["lite_posts_each"] == 8
    assert r["random_same_routes"]["repeats"] == 50
    assert r["decision"] == "NO_DEPLOYMENT_DECISION"


def test_cascade_cost_counts_both_models(sample):
    r = evaluate(sample)
    a = r["methods"]["learned"]
    assert a["replayed_api_calls"] == 32
    assert a["replayed_estimated_cost_usd"] == pytest.approx(24*.0004+8*.001)
    assert a["replayed_serial_p95_sec"] == pytest.approx(1.4)
    assert r["replayed_cost_saving_vs_lite"] == pytest.approx((.024-.0176)/.024)


def test_lite_replacement_is_not_micro_gate(sample):
    *_, records, receipt = sample
    # Liteが未選択の非疑問文だけを救済できるよう、Microの追加FNを注入。
    test = dict(records["test"])
    test["micro"] = receipt("test","micro",alter=lambda v,p: False if v["expected_is_violation"]
                             and "?" not in v["text"] else p)
    r = evaluate(sample,test=test)
    # frozen経路は判定値の変化で変わり得る。実際の品質は両基準から別々に評価する。
    assert r["methods"]["learned"]["vs_lite"]["overall_fn_delta"] > 0
    assert r["observed_lite_quality_gate"] == "FAIL"


def test_lite_output_changes_do_not_change_routes(sample):
    *_, records, receipt = sample
    before = evaluate(sample)
    test = dict(records["test"])
    test["lite"] = receipt("test","lite",alter=lambda v,p: not p)
    after = evaluate(sample,test=test)
    assert before["methods"]["learned"]["selected_ids"] == after["methods"]["learned"]["selected_ids"]
    assert before["policy_sha256"] == after["policy_sha256"]
    assert after["observed_lite_quality_gate"] in ("PASS","FAIL")


def test_missing_cost_not_zero(sample):
    *_, records, receipt = sample
    test = dict(records["test"])
    test["lite"] = receipt("test","lite",cost_missing=True)
    r = evaluate(sample,test=test)
    assert r["methods"]["learned"]["replayed_estimated_cost_usd"] is None
    assert r["replayed_cost_saving_vs_lite"] is None


def test_policy_and_plan_tampering(sample):
    _, _, plan, _, policy, _, _ = sample
    with pytest.raises(ValueError,match="policy lock"):
        evaluate(sample,policy_lock="0"*64)
    changed = copy.deepcopy(policy)
    changed["threshold"] = 1.
    with pytest.raises(ValueError,match="policy recomputation"):
        evaluate(sample,policy=changed)
    p = copy.deepcopy(plan)
    p["thresholds"] = [1.]
    with pytest.raises(ValueError,match="plan recomputation"):
        evaluate(sample,plan=p,lock=digest(canonical(p)))


@pytest.mark.parametrize("fault", ["missing","wrong_model","unresolved","dev_in_test"])
def test_invalid_test_receipt(sample, fault):
    *_, records, _ = sample
    test = dict(records["test"])
    obj = json.loads(test["lite"])
    if fault == "missing":
        obj["results"]["results"].pop()
    elif fault == "wrong_model":
        obj["results"]["results"][0]["response"]["output"]["calls"][0]["model"] = "wrong"
    elif fault == "unresolved":
        obj["results"]["results"][0]["response"]["output"]["is_violation"] = None
    elif fault == "dev_in_test":
        obj = json.loads(records["dev"]["lite"])
    test["lite"] = canonical(obj)
    with pytest.raises(ValueError,match="router receipt"):
        evaluate(sample,test=test)


def test_zero_budget_and_no_rescue(sample):
    raw, split, _, _, _, records, receipt = sample
    p = build_plan(raw,split,IDENTITIES,evidence_kind="synthetic",max_route_rate=0)
    lock = digest(canonical(p))
    frozen = fit_policy(raw,split,p,lock,records["dev"],records["calibration"])
    assert frozen["threshold"] == 1
    # Microが全件正解なら救済ラベルが一種類となり、学習はしない。
    dev = dict(records["dev"])
    dev["micro"] = receipt("dev","micro",alter=lambda v,p: v["expected_is_violation"])
    frozen = fit_policy(raw,split,p,lock,dev,records["calibration"])
    assert frozen["training_status"] == "NO_CLASS_VARIATION"
    assert frozen["model"] is None and frozen["threshold"] == 1


def test_live_plan_refuses_synthetic(sample):
    raw,split,_,_,_,records,_ = sample
    p=build_plan(raw,split,IDENTITIES,evidence_kind="declared_live")
    with pytest.raises(ValueError,match="synthetic"):
        fit_policy(raw,split,p,digest(canonical(p)),records["dev"],records["calibration"])


def test_full_receipt_partition(sample):
    raw, split, plan, lock, _, records, _ = sample
    items = []
    for name in ("dev", "calibration", "test"):
        items.extend(json.loads(records[name]["micro"])["results"]["results"])
    full = canonical({"synthetic": True, "results": {"results": items}})
    part = partition_receipt(raw,split,plan,lock,full,"micro","calibration")
    assert part["partition"] == "calibration" and part["source_receipt_sha256"] == digest(full)
    assert part["results"] == json.loads(records["calibration"]["micro"])["results"]
    items.pop()
    with pytest.raises(ValueError,match="coverage"):
        partition_receipt(raw,split,plan,lock,canonical({"synthetic":True,"results":{"results":items}}),
                          "micro","dev")


def test_router_studio_verified_and_private(sample,tmp_path):
    from router_studio import render
    raw, split, plan, lock, policy, records, _ = sample
    target=tmp_path/"router.html"
    render(raw,split,plan,lock,policy,digest(canonical(policy)),records["dev"],
           records["calibration"],records["test"],target)
    html=target.read_text(encoding="utf-8")
    assert "Adaptive Router" in html and "合成デモ・実モデル未測定" in html
    assert "固定test専用" in html and "26.7%" in html
    assert "Synthetic case" not in html and "fictional-1-0-ja" not in html
    assert "<script>" not in html and "default-src 'none'" in html
    assert "本採用判断なし" in html
    with pytest.raises(FileExistsError):
        render(raw,split,plan,lock,policy,digest(canonical(policy)),records["dev"],
               records["calibration"],records["test"],target)


def test_router_studio_rejects_tampered_policy(sample,tmp_path):
    from router_studio import render
    raw, split, plan, lock, policy, records, _ = sample
    target=tmp_path/"invalid.html"
    tampered=copy.deepcopy(policy)
    tampered["threshold"]=.99
    with pytest.raises(ValueError,match="policy lock"):
        render(raw,split,plan,lock,tampered,digest(canonical(policy)),records["dev"],
               records["calibration"],records["test"],target)
    assert not target.exists()


def test_router_studio_no_invalid_receipt_output(sample,tmp_path):
    from router_studio import render
    raw,split,plan,lock,policy,records,_=sample
    test=dict(records["test"])
    broken=json.loads(test["lite"])
    broken["results"]["results"][0]["response"]["output"]["is_violation"]=None
    test["lite"]=canonical(broken)
    target=tmp_path/"invalid.html"
    with pytest.raises(ValueError,match="router receipt"):
        render(raw,split,plan,lock,policy,digest(canonical(policy)),records["dev"],
               records["calibration"],test,target)
    assert not target.exists()
