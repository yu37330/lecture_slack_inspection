"""PJT04 Adaptive Router: 保存済みMicro/Lite原票のオフライン対応比較。

devで救済可能性を学習し、calibrationで閾値を選び、固定後にtestを評価する。
オンライン特徴は投稿本文とMicroの確定判定だけ。実API・実デプロイは行わない。
"""
from __future__ import annotations

import argparse
from collections import defaultdict
import json
import math
from pathlib import Path
import random
import statistics

import yaml

from diagnose_pjt04 import diagnose, compare, metrics, bucket, extract_dev
from experiment_selection import canonical, digest, items_from, output_new, require, valid_number
from paired_statistics import paired_statistics
from split_pjt04_dataset import DEFAULT_SEED, make_outputs
from validate_bedrock_run import validate_run

REPO = Path(__file__).resolve().parents[2]
ROLES = ("micro", "lite")
FEATURES = ("length", "question", "quotation", "url_like", "micro_warn")
ENGINE_FILES = (
    "evals/promptfoo/adaptive_router_pjt04.py",
    "evals/promptfoo/diagnose_pjt04.py",
    "evals/promptfoo/experiment_selection.py",
    "evals/promptfoo/paired_statistics.py",
    "evals/promptfoo/split_pjt04_dataset.py",
    "evals/promptfoo/validate_bedrock_run.py",
)
THRESHOLDS = tuple(i / 20 for i in range(1, 21))


def _engine():
    return {p: digest((REPO / p).read_text(encoding="utf-8").encode("utf-8")) for p in ENGINE_FILES}


def _splits(source, directory):
    files, manifest = make_outputs(source, DEFAULT_SEED)
    require(all((directory / name).read_bytes() == body for name, body in files.items()),
            "fixed split mismatch")
    return {s: yaml.safe_load(files[s + ".yaml"]) for s in ("dev", "calibration", "test")}, manifest


def build_plan(source, split_dir, identities, *, evidence_kind, max_route_rate=.35, seed=20261202):
    require(evidence_kind in ("synthetic", "declared_live"), "explicit evidence kind required")
    require(type(seed) is int, "integer seed required")
    require(valid_number(max_route_rate) and max_route_rate <= 1, "invalid route budget")
    require(isinstance(identities, dict) and set(identities) == set(ROLES), "two model identities required")
    for identity in identities.values():
        require(set(identity) == {"model", "region"} and
                all(isinstance(v, str) and v.strip() for v in identity.values()), "invalid model identity")
    require(identities["micro"]["model"] != identities["lite"]["model"], "distinct models required")
    _, manifest = _splits(source, split_dir)
    return {
        "schema": "pjt04-router-plan-v1", "scope": "offline_replay_only",
        "evidence_kind": evidence_kind, "source_sha256": digest(source),
        "split_sha256": {s: x["sha256"] for s, x in manifest["splits"].items()},
        "engine_sha256": _engine(), "identities": json.loads(canonical(identities)),
        "max_route_rate": max_route_rate, "thresholds": list(THRESHOLDS),
        "features": list(FEATURES), "seed": seed, "steps": 500,
        "learning_rate": .2, "l2": .01, "random_repeats": 50,
        "limitations": [
            "Saved predictions, not actual cascade execution.",
            "The route budget counts posts sent to Lite, not API calls or money.",
            "No online budget enforcement or production policy.",
            "Model identity and receipt consistency do not authenticate prompt/runtime provenance.",
        ],
    }


def check_plan(source, split_dir, plan, lock):
    require(digest(canonical(plan)) == lock, "plan lock mismatch")
    expected = build_plan(source, split_dir, plan["identities"], evidence_kind=plan["evidence_kind"],
                          max_route_rate=plan["max_route_rate"], seed=plan["seed"])
    require(canonical(expected) == canonical(plan), "plan recomputation mismatch")


def _read_pair(cases, records, plan):
    require(set(records) == set(ROLES), "both model receipts required")
    output = {}
    for role in ROLES:
        raw = records[role]
        obj = json.loads(raw)
        require((obj.get("synthetic") is True) == (plan["evidence_kind"] == "synthetic"),
                "synthetic evidence kind mismatch")
        identity = plan["identities"][role]
        items = items_from(raw)
        check = validate_run(cases, items, identity["model"], identity["region"])
        require(check["integrity_pass"] and check["prediction_complete"],
                "incomplete or inconsistent router receipt: " + role)
        _, rows = diagnose(cases, items, identity["model"], identity["region"])
        out = {item["vars"]["id"]: item["response"]["output"] for item in items}
        output[role] = (rows, out)
    return output


def partition_receipt(source, split_dir, plan, lock, full_raw, role, partition):
    """全件原票から指定分割のみ抽出。学習側にtest予測を渡さない。"""
    check_plan(source, split_dir, plan, lock)
    require(role in ROLES and partition in ("dev", "calibration", "test"),
            "invalid role or partition")
    parts, _ = _splits(source, split_dir)
    obj = json.loads(full_raw)
    require((obj.get("synthetic") is True) == (plan["evidence_kind"] == "synthetic"),
            "synthetic evidence kind mismatch")
    all_cases = [c for s in ("dev", "calibration", "test") for c in parts[s]]
    selected = extract_dev(all_cases, parts[partition], items_from(full_raw))
    identity = plan["identities"][role]
    check = validate_run(parts[partition], selected, identity["model"], identity["region"])
    require(check["integrity_pass"] and check["prediction_complete"],
            "incomplete or inconsistent partition receipt")
    return {
        "schema": "pjt04-router-partition-v1", "scope": "offline_replay_only",
        "synthetic": obj.get("synthetic") is True, "role": role, "partition": partition,
        "plan_sha256": lock, "source_receipt_sha256": digest(full_raw),
        "split_sha256": plan["split_sha256"][partition],
        "results": {"results": selected},
    }


def features(text, micro_warn):
    # 言語ラベル、正解、他言語の予測、Lite結果、自己申告confidenceは入力しない。
    require(isinstance(text, str) and type(micro_warn) is bool, "invalid online features")
    return [min(len(text), 400) / 400, float("?" in text or "？" in text),
            float(any(c in text for c in ('"', '「', '」', '“', '”', "'"))),
            float("://" in text or "www." in text.lower()), float(micro_warn)]


def _sigmoid(z):
    return 1 / (1 + math.exp(-max(-40., min(40., z))))


def _fit(xs, ys, plan):
    # 救済可能例がない、または全て救済可能な小標本は学習不可。
    if set(ys) != {0, 1}:
        return None
    w = [0.] * len(FEATURES)
    bias = 0.
    for _ in range(plan["steps"]):
        err = [_sigmoid(bias + sum(a*b for a,b in zip(w,x))) - y for x,y in zip(xs,ys)]
        bias -= plan["learning_rate"] * sum(err) / len(xs)
        w = [v - plan["learning_rate"] *
             (sum(e*x[j] for e,x in zip(err,xs))/len(xs) + plan["l2"]*v)
             for j,v in enumerate(w)]
    return {"weights": w, "bias": bias}


def score_online(model, text, micro_warn):
    require(model is not None and len(model["weights"]) == len(FEATURES) and
            all(type(x) in (int,float) and math.isfinite(x) for x in model["weights"]+[model["bias"]]),
            "invalid router model")
    return _sigmoid(model["bias"] + sum(a*b for a,b in zip(model["weights"], features(text,micro_warn))))


def _routes(cases, small, model, threshold):
    if model is None or threshold == 1:
        return set()
    return {c["vars"]["id"] for c in cases if score_online(
        model, c["vars"]["text"], small[c["vars"]["id"]]["is_violation"]) >= threshold}


def _quality(base, candidate):
    comparison = compare(base, candidate)
    overall = comparison["overall"]
    langs = comparison["language"]
    return {
        "status": "PASS" if overall["observed_fn_nonincrease"] is True and
                  all(v["observed_fn_nonincrease"] is True for v in langs.values()) else "FAIL",
        "overall_fn_delta": overall["fn_delta"],
        "language_fn_delta": {k:v["fn_delta"] for k,v in langs.items()},
        "new_fn": overall["new_fn"], "recovered_fn": overall["recovered_fn"],
        "fp_delta": overall["fp_delta"],
    }


def _p95(xs):
    xs = sorted(xs)
    p = (len(xs)-1)*.95
    lo, hi = math.floor(p), math.ceil(p)
    return xs[lo] + (xs[hi]-xs[lo])*(p-lo)


def _measure(pair, selected, *, lite_only=False):
    sm, so = pair["micro"]
    lg, lo = pair["lite"]
    by_l = {r["id"]:r for r in lg}
    all_ids = set(by_l)
    require(selected <= all_ids, "unknown route ID")
    final = lg if lite_only else [by_l[r["id"]] if r["id"] in selected else r for r in sm]
    used = [(pid, "lite") for pid in sorted(all_ids)] if lite_only else (
        [(pid, "micro") for pid in sorted(all_ids)] + [(pid,"lite") for pid in sorted(selected)])
    cost_values = []
    times = defaultdict(list)
    calls = 0
    costs_known = True
    times_known = True
    for pid, role in used:
        out = (so if role == "micro" else lo)[pid]
        calls += len(out["calls"])
        cost = out.get("cost_usd")
        if valid_number(cost) and out.get("usage_complete") is True:
            cost_values.append(cost)
        else:
            costs_known = False
        time = out.get("latency_sec")
        if valid_number(time):
            times[pid].append(time)
        else:
            times_known = False
    return {
        "metrics": metrics(final), "language": bucket(final, "language_bucket"),
        "micro_posts": 0 if lite_only else len(sm),
        "lite_posts": len(all_ids) if lite_only else len(selected),
        "route_rate": 1.0 if lite_only else len(selected)/len(sm),
        "replayed_api_calls": calls,
        "replayed_estimated_cost_usd": round(sum(cost_values), 9) if costs_known else None,
        "replayed_serial_p95_sec": _p95([sum(x) for x in times.values()]) if times_known else None,
        "vs_micro": _quality(sm, final), "vs_lite": _quality(lg, final),
        "selected_ids": sorted(all_ids if lite_only else selected),
    }, final


def fit_policy(source, split_dir, plan, lock, dev_records, calibration_records):
    check_plan(source, split_dir, plan, lock)
    parts, _ = _splits(source, split_dir)
    dev = _read_pair(parts["dev"], dev_records, plan)
    cal = _read_pair(parts["calibration"], calibration_records, plan)
    sm, so = dev["micro"]
    lg, _ = dev["lite"]
    by_l = {r["id"]:r for r in lg}
    by_text = {c["vars"]["id"]:c["vars"]["text"] for c in parts["dev"]}
    xs = [features(by_text[r["id"]], so[r["id"]]["is_violation"]) for r in sm]
    ys = [int(r["outcome"] in ("fn","fp") and by_l[r["id"]]["outcome"] in ("tp","tn")) for r in sm]
    model = _fit(xs, ys, plan)
    trials = []
    for th in plan["thresholds"] if model is not None else [1.0]:
        selected = _routes(parts["calibration"], cal["micro"][1], model, th)
        result, _ = _measure(cal, selected)
        trials.append({
            "threshold": th, "lite_posts": result["lite_posts"], "route_rate": result["route_rate"],
            "fn": result["metrics"]["fn"], "fp": result["metrics"]["fp"],
            "quality": result["vs_micro"]["status"],
            "budget": "PASS" if result["route_rate"] <= plan["max_route_rate"] else "FAIL",
        })
    eligible = [t for t in trials if t["quality"] == t["budget"] == "PASS"]
    require(bool(eligible), "no eligible calibration policy")
    best = min(eligible, key=lambda t: (t["fp"],t["fn"],t["lite_posts"],-t["threshold"]))
    return {
        "schema":"pjt04-router-policy-v1","plan_sha256":lock,
        "scope":"frozen_dev_calibration_only","model":model,
        "training_status":"TRAINED" if model is not None else "NO_CLASS_VARIATION",
        "dev_cases":len(sm),"dev_rescue_cases":sum(ys),
        "threshold":best["threshold"],"selected_trial":best,"calibration_trials":trials,
        "input_sha256":{split:{role:digest(raw) for role,raw in records.items()}
                        for split,records in (("dev",dev_records),("calibration",calibration_records))},
    }


def evaluate_frozen(source, split_dir, plan, lock, policy, policy_lock,
                    dev_records, calibration_records, test_records):
    require(digest(canonical(policy)) == policy_lock, "policy lock mismatch")
    require(canonical(fit_policy(source,split_dir,plan,lock,dev_records,calibration_records)) ==
            canonical(policy), "policy recomputation mismatch")
    parts,_ = _splits(source,split_dir)
    cases = parts["test"]
    pair = _read_pair(cases,test_records,plan)
    selected = _routes(cases,pair["micro"][1],policy["model"],policy["threshold"])
    k = len(selected)
    # 同じ追加投稿数で疑問符優先の固定ルールとランダムを比較する。
    ranked = sorted(cases,key=lambda c: (not any(x in c["vars"]["text"] for x in ("?","？")),
                                         c["vars"]["id"]))
    fixed = {c["vars"]["id"] for c in ranked[:k]}
    micro,mrows = _measure(pair,set())
    lite,lrows = _measure(pair,set(),lite_only=True)
    learned,rrows = _measure(pair,selected)
    rule,frows = _measure(pair,fixed)
    ids = sorted(r["id"] for r in mrows)
    rng = random.Random(plan["seed"])
    random_trials = []
    for _ in range(plan["random_repeats"]):
        result,_ = _measure(pair,set(rng.sample(ids,k)))
        random_trials.append({"fn":result["metrics"]["fn"],"fp":result["metrics"]["fp"],
                              "quality":result["vs_micro"]["status"]})
    budget = learned["route_rate"] <= plan["max_route_rate"]
    # Lite置換の判断は別に行う。Micro非悪化だけではLite相当とは言えない。
    lite_quality = learned["vs_lite"]["status"] == "PASS" and learned["vs_lite"]["fp_delta"] <= 0
    a,b = learned["replayed_estimated_cost_usd"],lite["replayed_estimated_cost_usd"]
    saving = (b-a)/b if a is not None and b is not None and b > 0 else None
    return {
        "schema":"pjt04-router-replay-v1","scope":"offline_test_replay",
        "evidence_kind":plan["evidence_kind"],"plan_sha256":lock,"policy_sha256":policy_lock,
        "test_sha256":{r:digest(v) for r,v in test_records.items()},
        "test_cases":len(cases),"threshold":policy["threshold"],
        "methods":{"micro_only":micro,"lite_only":lite,"learned":learned,"fixed_same_routes":rule},
        "random_same_routes":{"repeats":len(random_trials),"lite_posts_each":k,
            "mean_fn":statistics.mean(x["fn"] for x in random_trials),
            "mean_fp":statistics.mean(x["fp"] for x in random_trials),
            "micro_quality_passes":sum(x["quality"]=="PASS" for x in random_trials)},
        "paired_intervals":{"learned_minus_micro":paired_statistics(mrows,rrows),
                            "learned_minus_fixed":paired_statistics(frows,rrows)},
        "same_routes_as_fixed":selected==fixed,
        "route_budget":"PASS" if budget else "FAIL",
        "observed_micro_gate":"PASS" if budget and learned["vs_micro"]["status"]=="PASS" else "FAIL",
        "observed_lite_quality_gate":"PASS" if lite_quality else "FAIL",
        "replayed_cost_saving_vs_lite":saving,
        "decision":"NO_DEPLOYMENT_DECISION",
        "limitations":["Test split is fixed but not independently blind.",
                       "Replayed sequential cost and latency are estimates; no live cascade executed.",
                       "Routing fraction is a batch observation, not an online limit.",
                       "No critical-case policy, statistical noninferiority or production approval."],
    }


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--dataset",type=Path,required=True)
    p.add_argument("--split",type=Path,required=True)
    sub=p.add_subparsers(dest="command",required=True)
    a=sub.add_parser("plan")
    a.add_argument("--micro-model",required=True)
    a.add_argument("--lite-model",required=True)
    a.add_argument("--region",required=True)
    a.add_argument("--evidence-kind",choices=("synthetic","declared_live"),required=True)
    a.add_argument("--max-route-rate",type=float,default=.35)
    a=sub.add_parser("partition")
    a.add_argument("--plan",type=Path,required=True)
    a.add_argument("--plan-sha256",required=True)
    a.add_argument("--receipt",type=Path,required=True)
    a.add_argument("--role",choices=ROLES,required=True)
    a.add_argument("--partition",choices=("dev","calibration","test"),required=True)
    for name in ("fit","evaluate"):
        a=sub.add_parser(name)
        a.add_argument("--plan",type=Path,required=True)
        a.add_argument("--plan-sha256",required=True)
        for split in ("dev","calibration") + (("test",) if name=="evaluate" else ()):
            for role in ROLES:
                a.add_argument("--"+split+"-"+role,type=Path,required=True)
        if name=="evaluate":
            a.add_argument("--policy",type=Path,required=True)
            a.add_argument("--policy-sha256",required=True)
    for a in sub.choices.values():
        a.add_argument("--output",type=Path,required=True)
    args=p.parse_args()
    source=args.dataset.read_bytes()
    if args.command=="plan":
        result=build_plan(source,args.split,{
            "micro":{"model":args.micro_model,"region":args.region},
            "lite":{"model":args.lite_model,"region":args.region}},
            evidence_kind=args.evidence_kind,max_route_rate=args.max_route_rate)
    else:
        plan=json.loads(args.plan.read_bytes())
        records=lambda split:{role:getattr(args,split+"_"+role).read_bytes() for role in ROLES}
        if args.command=="partition":
            result=partition_receipt(source,args.split,plan,args.plan_sha256,args.receipt.read_bytes(),
                                     args.role,args.partition)
        elif args.command=="fit":
            result=fit_policy(source,args.split,plan,args.plan_sha256,records("dev"),records("calibration"))
        else:
            result=evaluate_frozen(source,args.split,plan,args.plan_sha256,
                json.loads(args.policy.read_bytes()),args.policy_sha256,
                records("dev"),records("calibration"),records("test"))
    output_new(args.output,result)
    print(json.dumps({"schema":result["schema"],"sha256":digest(canonical(result))}))


if __name__=="__main__":
    main()
