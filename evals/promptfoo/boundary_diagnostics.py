"""PJT04 開発用境界事例の対応比較。B0/P01の実行・採用は行わない。"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path

from diagnose_pjt04 import compare, diagnose, metrics
import policy_contract as pc
import policy_structure as ps
from stress_dev import REPO, RULES, load_design, require, rules_digest


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def receipt_items(raw, evidence_kind):
    receipt = json.loads(raw)
    require(isinstance(receipt, dict), "receipt object required")
    if evidence_kind == "synthetic":
        require(receipt.get("synthetic") is True, "synthetic marker required")
    elif evidence_kind == "unverified_receipts":
        require(receipt.get("synthetic") is not True, "synthetic receipt cannot be declared non-synthetic")
    else:
        raise ValueError("explicit evidence kind required")
    items = receipt["results"]["results"]
    require(isinstance(items, list), "receipt results must be a list")
    return items


def pair_condition_tags(design, structure, rules_raw):
    # 古い日英データには原典の行参照がない。推測でW番号を割当てない。
    if design["schema"] != pc.SCHEMA:
        return {pair["id"]: () for pair in design["pairs"]}
    ps.validate_design(structure, rules_raw, pc.read_sources())
    tags = {}
    for pair in design["pairs"]:
        refs = {line for role in ("anchor", "variant") if pair[role]["label"]
                for line in pair[role]["policy_lines"]}
        groups = tuple(g["id"] for g in structure["warn_groups"]
                       if refs.intersection(g["condition_lines"]))
        require(bool(groups), "warning condition reference missing")
        tags[pair["id"]] = groups
    return tags


def _slice(b, c, ids, meta):
    # 既存の対応比較・診断指標を再利用。未解決をsafeに変換しない。
    left, right = [b[i] for i in ids], [c[i] for i in ids]
    transitions = compare(left, right)["overall"]
    common_tp = [i for i in ids if b[i]["outcome"] == c[i]["outcome"] == "tp"]
    articles = Counter((b[i]["article_correct"], c[i]["article_correct"]) for i in common_tp)
    return {
        "pair_families": len({meta[i][0] for i in ids}),
        "baseline": metrics(left), "candidate": metrics(right),
        "transitions": transitions,
        "article_on_common_tp": {
            "cases": len(common_tp),
            "corrected": articles[False, True], "new_wrong": articles[True, False],
            "both_correct": articles[True, True], "both_wrong": articles[False, False],
        },
    }


def _pair_transitions(b, c, meta):
    groups = defaultdict(list)
    for cid, (pid, lang, role, relation, category) in meta.items():
        groups[(pid, lang)].append(cid)
    counts = Counter()
    for ids in groups.values():
        require(len(ids) == 2 and {meta[i][2] for i in ids} == {"anchor", "variant"},
                "incomplete contrast pair")
        if any(row[i]["outcome"].startswith("unresolved") for i in ids for row in (b, c)):
            counts["unresolved"] += 1
            continue
        x = all(b[i]["outcome"] in ("tp", "tn") for i in ids)
        y = all(c[i]["outcome"] in ("tp", "tn") for i in ids)
        counts[x, y] += 1
    return {"pair_language_units": len(groups), "unresolved": counts["unresolved"],
            "both_correct_in_both": counts[True, True],
            "both_correct_recovered": counts[False, True],
            "both_correct_lost": counts[True, False],
            "not_both_correct_in_either": counts[False, False]}


def compare_boundary(design_raw, rules_raw, structure_raw, baseline_raw, candidate_raw,
                     model, region, *, evidence_kind):
    """同一の固定設計・モデル・地域で原票を比較する（実行来歴は別途確認）。"""
    require(all(isinstance(x, str) and x.strip() for x in (model, region)), "model/region required")
    cases, meta = load_design(design_raw, rules_raw)
    design = json.loads(design_raw)
    structure = json.loads(structure_raw)
    tags = pair_condition_tags(design, structure, rules_raw)
    # 同一設計を両側に使用し、既存の原票完全性検査で本文・正解・ID等を照合する。
    b_items = receipt_items(baseline_raw, evidence_kind)
    c_items = receipt_items(candidate_raw, evidence_kind)
    br, b_rows = diagnose(cases, b_items, model, region)
    cr, c_rows = diagnose(cases, c_items, model, region)
    b = {r["id"]: r for r in b_rows}
    c = {r["id"]: r for r in c_rows}
    ids = sorted(meta)
    require(set(b) == set(c) == set(ids), "case set mismatch")
    slices = defaultdict(list)
    for cid in ids:
        pid, lang, role, relation, category = meta[cid]
        # 非警告側にも対照組としての条件を付ける。警告条件を満たすという意味ではない。
        exact = "+".join(tags[pid]) or "UNMAPPED"
        for dimension, key in (("language", lang), ("category", category), ("pair", pid),
                               ("condition_set", exact), ("condition_set_language", exact + ":" + lang)):
            slices[(dimension, key)].append(cid)
        for tag in tags[pid]:
            slices[("condition_overlap", tag)].append(cid)
    result = defaultdict(dict)
    for (dimension, key), subset in sorted(slices.items()):
        result[dimension][key] = _slice(b, c, subset, meta)
    overall = _slice(b, c, ids, meta)
    complete = br["prediction_complete"] and cr["prediction_complete"]
    language_fn = [x["transitions"]["observed_fn_nonincrease"] for x in result["language"].values()]
    # 条文比較と二値判定は別。失敗した呼出しの有無も原票から集計する。
    def failed_case_count(items):
        return sum(any(call.get("status") != "ok" for call in
                       (((item.get("response") or {}).get("output") or {}).get("calls") or []))
                   for item in items if isinstance((item.get("response") or {}).get("output"), dict))
    queue = []
    for cid in ids:
        x, y = b[cid], c[cid]
        if (x["outcome"] != y["outcome"] or x["outcome"] not in ("tp", "tn")
                or x["article_correct"] is False or y["article_correct"] is False):
            pid, lang, role, relation, category = meta[cid]
            queue.append({"id": cid, "pair": pid, "language": lang, "role": role,
                          "condition_set": "+".join(tags[pid]) or "UNMAPPED",
                          "baseline": x["outcome"], "candidate": y["outcome"],
                          "baseline_article_correct": x["article_correct"],
                          "candidate_article_correct": y["article_correct"]})
    return {
        "schema": "pjt04-boundary-diagnostics-v1", "scope": "dev_only",
        "reference_status": "provisional", "evidence_kind": evidence_kind,
        "variant_identity": "caller-declared B0/P01; prompt and execution provenance not verified",
        "adoption_eligible": False, "model": model, "region": region,
        "design_sha256": sha(design_raw), "rule_sha256": rules_digest(rules_raw),
        "structure_sha256": sha(structure_raw),
        "baseline_receipt_sha256": sha(baseline_raw), "candidate_receipt_sha256": sha(candidate_raw),
        "prediction_complete": complete,
        "observed_fn_nonincrease_overall_and_languages":
            all([overall["transitions"]["observed_fn_nonincrease"], *language_fn]) if complete else None,
        "failed_call_cases": {"baseline": failed_case_count(b_items), "candidate": failed_case_count(c_items)},
        "overall": overall, "slices": dict(result), "contrast_pairs": _pair_transitions(b, c, meta),
        "review_queue": queue,
        "limitations": [
            "Development examples and provisional references; no final evaluation or adoption.",
            "Condition tags are reference-pair context, not detected causes or labels of every post.",
            "condition_set buckets are disjoint; condition_overlap buckets overlap and cannot be summed.",
            "Older stress design lacks policy line references and stays UNMAPPED.",
            "Translations and contrast roles are dependent; counts are descriptive, not independent samples.",
            "End-to-end binary output and common-TP article accuracy are not isolated stage-1 accuracy.",
            "Same data/model/region checked; prompt variant, run settings and execution provenance not independently verified.",
            "Unresolved pairs block comparison deltas; net FN nonincrease is not proof of safety.",
        ],
    }


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--design", type=Path, required=True)
    ap.add_argument("--baseline", type=Path, required=True)
    ap.add_argument("--candidate", type=Path, required=True)
    ap.add_argument("--model", required=True)
    ap.add_argument("--region", required=True)
    ap.add_argument("--evidence-kind", choices=("synthetic", "unverified_receipts"), required=True)
    ap.add_argument("--output", type=Path, required=True)
    args = ap.parse_args()
    target = args.output.resolve()
    require(not target.is_relative_to(REPO) or target.is_relative_to(REPO / "evals/promptfoo/output"),
            "output must be outside repository or ignored output directory")
    report = compare_boundary(args.design.read_bytes(), RULES.read_bytes(), ps.DESIGN.read_bytes(),
                              args.baseline.read_bytes(), args.candidate.read_bytes(),
                              args.model, args.region, evidence_kind=args.evidence_kind)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("x", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
        f.write("\n")
    print(json.dumps({"scope": "dev_only", "prediction_complete": report["prediction_complete"],
                      "adoption_eligible": False, "cases": report["overall"]["baseline"]["rows"]}))
    return 0 if report["prediction_complete"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
