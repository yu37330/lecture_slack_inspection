"""PJT04開発分割限定の比較実験計画と制約付き候補選定。

事前研究ai-evaluation-engineの実験登録・Pareto設計を移植した小規模版。
実行やプロンプト変更は行わない。原票を再計算し、予定候補だけを比較する。
"""
from __future__ import annotations

import argparse
from fractions import Fraction
import hashlib
import json
import math
from pathlib import Path

from diagnose_pjt04 import diagnose, extract_dev, fixed_dev, metrics, bucket
from hypothesis_pjt04 import propose_hypotheses
from validate_bedrock_run import validate_run

REPO = Path(__file__).resolve().parents[2]
SCHEMA = "pjt04-experiment-plan-v1"
BASELINE = "B0"
OBJECTIVES = {
    "fp": "min", "worst_language_recall": "max",
    "estimated_cost_usd": "min", "p95_sec": "min",
}


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def canonical(obj):
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, allow_nan=False,
                      separators=(",", ":")).encode("utf-8")


def require(ok, msg):
    if not ok:
        raise ValueError(msg)


def valid_number(value):
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def valid_cap(value):
    return value is None or valid_number(value)


def items_from(raw):
    items = json.loads(raw)["results"]["results"]
    require(isinstance(items, list), "receipt results must be a list")
    return items


def build_plan(source, split_dir, baseline_raw, model, region, *,
               evidence_kind, max_cost_usd=None, max_p95_sec=None):
    """診断の根拠から候補族・比較条件を固定する。実行仕様は後で具体化する。"""
    require(evidence_kind in ("synthetic", "declared_live"), "explicit evidence kind required")
    require(evidence_kind != "declared_live" or json.loads(baseline_raw).get("synthetic") is not True,
            "synthetic baseline cannot be declared live")
    require(all(isinstance(x, str) and x.strip() for x in (model, region)), "model/region required")
    require(valid_cap(max_cost_usd) and valid_cap(max_p95_sec), "invalid resource cap")
    all_cases, dev, manifest = fixed_dev(source, split_dir)
    base_items = extract_dev(all_cases, dev, items_from(baseline_raw))
    report, rows = diagnose(dev, base_items, model, region)
    hypotheses = propose_hypotheses(rows)
    return {
        "schema": SCHEMA, "scope": "dev_only", "evidence_kind": evidence_kind,
        "dataset_sha256": digest(source), "dev_sha256": manifest["splits"]["dev"]["sha256"],
        "baseline_receipt_sha256": digest(baseline_raw),
        "baseline_id": BASELINE, "model": model, "region": region,
        "expected_dev_cases": len(dev),
        "baseline_prediction_complete": report["prediction_complete"],
        "candidates": {h["hypothesis_id"]: {
            "hypothesis_id": h["hypothesis_id"], "single_change": h["single_change"],
            "primary_metric": h["primary_metric"], "observed_evidence": h["observed_evidence"],
            "priority": h["priority"], "state": "PROPOSED_NOT_IMPLEMENTED",
        } for h in hypotheses["candidates"]},
        "constraints": ["overall FN nonincrease", "per-language FN nonincrease",
                        "complete and consistent receipts", "complete cost and latency for Pareto ranking"],
        "objectives": dict(OBJECTIVES),
        "caps": {"estimated_cost_usd": max_cost_usd, "p95_sec": max_p95_sec},
        "limits": ["Fixed candidate family and same model/region for this one-factor experiment.",
                   "Plan hash is not proof of prior timing or authentic execution.",
                   "Concrete prompt/config diffs and runtime provenance must be verified separately.",
                   "Critical-case designation and final independent evaluation are not established."],
    }


def _quantile(values, q):
    ordered = sorted(values)
    position = (len(ordered) - 1) * q
    lo, hi = math.floor(position), math.ceil(position)
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (position - lo)


def _measurement(dev, items, model, region):
    check = validate_run(dev, items, model, region)
    require(check["integrity_pass"], "receipt integrity failed")
    report, rows = diagnose(dev, items, model, region)
    overall = report["overall"]
    languages = report["language"]
    recalls = [Fraction(m["tp"], m["positive"]) for m in languages.values() if m["positive"]]
    require(bool(recalls), "positive support required")
    objectives = {
        "fp": overall["fp"] if check["prediction_complete"] else None,
        "worst_language_recall": float(min(recalls)) if check["prediction_complete"] else None,
        "estimated_cost_usd": check["total_cost_usd"],
        "p95_sec": None,
    }
    latency = []
    for item in items:
        out = (item.get("response") or {}).get("output")
        value = out.get("latency_sec") if isinstance(out, dict) else None
        if valid_number(value):
            latency.append(value)
    if check["prediction_complete"] and len(latency) == len(dev):
        objectives["p95_sec"] = _quantile(latency, 0.95)
    tp, fp, fn = (overall[k] for k in ("tp", "fp", "fn"))
    denom = 2 * tp + fp + fn
    f1 = 2 * tp / denom if denom and check["prediction_complete"] else None
    return {"measurement": report["overall"], "languages": languages,
            "prediction_complete": check["prediction_complete"],
            "cost_complete": check["cost_complete"], "failed_calls": check["failed_calls"],
            "latency_complete": len(latency) == len(dev), "objectives": objectives,
            "f1": f1}


def _quality(base, candidate):
    """欠損があっても既に確定した悪化を隠さない。"""
    reasons, holds = [], []
    for name, b, c in [("overall", base["measurement"], candidate["measurement"])] + [
        (lang, b, candidate["languages"][lang]) for lang, b in base["languages"].items()
    ]:
        require(b["positive"] == c["positive"], "reference support mismatch")
        if not b["positive"]:
            continue
        # 基準の未解決陽性が全部FNでも候補の確定FNが多ければ悪化確定。
        if c["fn"] > b["fn"] + b["unresolved_positive"]:
            reasons.append("FN increased: " + name)
    if not base["prediction_complete"]:
        holds.append("baseline predictions unresolved")
    if not candidate["prediction_complete"]:
        holds.append("candidate predictions unresolved")
    return reasons, holds


def dominates(a, b):
    av = [a[k] if direction == "min" else -a[k] for k, direction in OBJECTIVES.items()]
    bv = [b[k] if direction == "min" else -b[k] for k, direction in OBJECTIVES.items()]
    return all(x <= y for x, y in zip(av, bv)) and any(x < y for x, y in zip(av, bv))


def select_candidates(source, split_dir, baseline_raw, plan, candidate_raws, *, expected_plan_sha256):
    """候補全件を照合し、観測品質制約を通る既知の非支配集合を返す。"""
    require(digest(canonical(plan)) == expected_plan_sha256, "plan lock mismatch")
    require(plan.get("schema") == SCHEMA and plan.get("scope") == "dev_only", "invalid plan scope")
    regenerated = build_plan(source, split_dir, baseline_raw, plan["model"], plan["region"],
                             evidence_kind=plan["evidence_kind"],
                             max_cost_usd=plan["caps"]["estimated_cost_usd"],
                             max_p95_sec=plan["caps"]["p95_sec"])
    require(canonical(regenerated) == canonical(plan), "plan differs from recomputation")
    require(isinstance(candidate_raws, dict) and set(candidate_raws) <= set(plan["candidates"]),
            "unexpected candidate")
    all_cases, dev, _ = fixed_dev(source, split_dir)
    base_items = extract_dev(all_cases, dev, items_from(baseline_raw))
    base = _measurement(dev, base_items, plan["model"], plan["region"])
    rows = {}
    for cid in [BASELINE, *sorted(plan["candidates"])]:
        if cid != BASELINE and cid not in candidate_raws:
            rows[cid] = {"status": "HOLD", "reasons": ["missing candidate receipt"],
                         "objectives": None, "dominated_by": []}
            continue
        raw = baseline_raw if cid == BASELINE else candidate_raws[cid]
        try:
            require(plan["evidence_kind"] != "declared_live" or json.loads(raw).get("synthetic") is not True,
                    "synthetic receipt cannot be declared live")
            record = base if cid == BASELINE else _measurement(
                dev, items_from(raw), plan["model"], plan["region"])
            fail, hold = _quality(base, record)
            if not all(v is not None for v in record["objectives"].values()):
                hold.append("one or more objectives unavailable")
            for key, cap in plan["caps"].items():
                value = record["objectives"][key]
                if cap is not None and value is not None and value > cap:
                    fail.append(key + " cap exceeded")
            status = "FAIL" if fail else "HOLD" if hold else "FEASIBLE"
            rows[cid] = {**record, "status": status, "reasons": sorted(set(fail + hold)),
                         "receipt_sha256": digest(raw), "dominated_by": []}
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            # 不正原票に本文が含まれていても出力へ転記しない。
            rows[cid] = {"status": "INVALID", "reasons": ["receipt rejected: " + type(exc).__name__],
                         "objectives": None, "dominated_by": []}

    feasible = {k: row["objectives"] for k, row in rows.items() if row["status"] == "FEASIBLE"}
    for cid, obj in feasible.items():
        rows[cid]["dominated_by"] = sorted(k for k, other in feasible.items()
                                          if k != cid and dominates(other, obj))
    frontier = sorted(cid for cid in feasible if not rows[cid]["dominated_by"])
    f1 = {k: row["f1"] for k, row in rows.items() if row.get("f1") is not None}
    best_f1 = sorted(k for k, score in f1.items() if score == max(f1.values())) if f1 else []
    blocked = sorted(k for k, row in rows.items() if row["status"] in ("HOLD", "INVALID"))
    return {
        "schema": "pjt04-experiment-selection-v1", "scope": "dev_only",
        "evidence_kind": plan["evidence_kind"], "plan_sha256": expected_plan_sha256,
        "objectives": dict(OBJECTIVES), "rows": rows,
        "observed_frontier": frontier, "f1_only_best": best_f1,
        "blocked_candidates": blocked,
        "status": "HOLD_INCOMPLETE_FAMILY" if blocked else
                  "FRONTIER_AVAILABLE" if frontier else "NO_FEASIBLE_CANDIDATE",
        "decision": "NO_DEPLOYMENT_DECISION",
        "limitations": ["Frontier covers known feasible registered candidates only.",
                        "Cost is a receipt-based estimate, not a bill or independently audited price.",
                        "Observed FN constraints do not establish statistical noninferiority.",
                        "Declared live provenance is not independently authenticated.",
                        "Final data, critical-case review and actual candidate config verification are separate."],
    }


def output_new(path, value):
    target = path.resolve()
    ignored = REPO / "evals" / "promptfoo" / "output"
    require(not target.is_relative_to(REPO) or target.is_relative_to(ignored),
            "repo output must be under ignored output")
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("x", encoding="utf-8") as f:
        json.dump(value, f, ensure_ascii=False, indent=2, allow_nan=False)
        f.write("\n")


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dataset", type=Path, required=True)
    ap.add_argument("--split", type=Path, required=True)
    ap.add_argument("--baseline", type=Path, required=True)
    sub = ap.add_subparsers(dest="command", required=True)
    p = sub.add_parser("plan")
    p.add_argument("--model", required=True)
    p.add_argument("--region", required=True)
    p.add_argument("--evidence-kind", choices=("synthetic", "declared_live"), required=True)
    p.add_argument("--max-cost-usd", type=float)
    p.add_argument("--max-p95-sec", type=float)
    p.add_argument("--output", type=Path, required=True)
    s = sub.add_parser("select")
    s.add_argument("--plan", type=Path, required=True)
    s.add_argument("--expected-plan-sha256", required=True)
    s.add_argument("--candidate", action="append", default=[], metavar="ID=PATH")
    s.add_argument("--output", type=Path, required=True)
    args = ap.parse_args()
    raw, base = args.dataset.read_bytes(), args.baseline.read_bytes()
    if args.command == "plan":
        result = build_plan(raw, args.split, base, args.model, args.region,
                            evidence_kind=args.evidence_kind, max_cost_usd=args.max_cost_usd,
                            max_p95_sec=args.max_p95_sec)
        output_new(args.output, result)
        print(json.dumps({"plan_sha256": digest(canonical(result)),
                          "candidates": len(result["candidates"]), "scope": result["scope"]}))
    else:
        plan = json.loads(args.plan.read_bytes())
        records = {}
        for item in args.candidate:
            cid, sep, path = item.partition("=")
            require(sep and cid and path and cid not in records, "invalid/duplicate candidate argument")
            records[cid] = Path(path).read_bytes()
        result = select_candidates(raw, args.split, base, plan, records,
                                   expected_plan_sha256=args.expected_plan_sha256)
        output_new(args.output, result)
        print(json.dumps({"status": result["status"], "frontier": result["observed_frontier"]}))


if __name__ == "__main__":
    main()
