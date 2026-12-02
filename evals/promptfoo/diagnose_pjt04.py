"""PJT04の開発分割だけを使う誤判定診断。実モデルの呼び出しは行わない。

全件ベースライン原票から固定済みdevのみ抽出する。校正・検証の
予測値や誤判定は診断・比較・レビュー候補に利用しない。
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path

import yaml

from split_pjt04_dataset import DEFAULT_SEED, LANGS, digest, make_outputs
from validate_bedrock_run import validate_run
from paired_statistics import paired_statistics, sample_size_plan
from hypothesis_pjt04 import propose_hypotheses

TAGS = ("category", "degree", "intent", "noise", "length")
OUTCOMES = ("tp", "fp", "tn", "fn", "unresolved_positive", "unresolved_negative")


def fixed_dev(source: bytes, split_dir: Path):
    """分割の再計算と照合。別の分割や改変されたmanifestは拒否。"""
    files, manifest = make_outputs(source, DEFAULT_SEED)
    for name, raw in files.items():
        if (split_dir / name).read_bytes() != raw:
            raise ValueError("frozen split or manifest mismatch")
    return yaml.safe_load(source), yaml.safe_load(files["dev.yaml"]), manifest


def extract_dev(cases, dev, items):
    """公式全件原票のID集合を確認し、dev以外の予測には触れない。"""
    expected = [c["vars"]["id"] for c in cases]
    ids = [item["vars"]["id"] for item in items]
    if len(expected) != len(set(expected)) or Counter(ids) != Counter(expected):
        raise ValueError("official receipt coverage mismatch")
    dev_ids = {c["vars"]["id"] for c in dev}
    return [item for item in items if item["vars"]["id"] in dev_ids]


def safe_ratio(num, den):
    return num / den if den else None


def outcome(ref, out):
    positive = ref["expected_is_violation"]
    if out.get("error") or type(out.get("is_violation")) is not bool:
        return "unresolved_positive" if positive else "unresolved_negative"
    if positive:
        return "tp" if out["is_violation"] else "fn"
    return "fp" if out["is_violation"] else "tn"


def metrics(rows):
    ct = Counter(row["outcome"] for row in rows)
    tp, fp, tn, fn, up, un = (ct[k] for k in OUTCOMES)
    positives = tp + fn + up
    negatives = tn + fp + un
    article_correct = sum(row["article_correct"] is True for row in rows)
    return {
        "rows": len(rows), "positive": positives, "negative": negatives,
        **{k: ct[k] for k in OUTCOMES},
        "recall_resolved": safe_ratio(tp, tp + fn),
        "recall_conservative": safe_ratio(tp, positives),
        "precision": safe_ratio(tp, tp + fp),
        "fpr_resolved": safe_ratio(fp, fp + tn),
        "fpr_all_negative": safe_ratio(fp, negatives),
        "resolved_fraction": safe_ratio(tp + fp + tn + fn, len(rows)),
        "article_correct": article_correct,
        "article_wrong_among_tp": tp - article_correct,
        "article_accuracy_among_tp": safe_ratio(article_correct, tp),
        "article_recall_all_positive": safe_ratio(article_correct, positives),
    }


def bucket(rows, key):
    groups = defaultdict(list)
    for row in rows:
        groups[row[key]].append(row)
    return {k: metrics(v) for k, v in sorted(groups.items())}


def paired_language_groups(rows):
    grouped = defaultdict(list)
    for row in rows:
        grouped[row["scenario_id"]].append(row)
    counts = Counter()
    for group in grouped.values():
        if len(group) != 6 or {r["language"] for r in group} != LANGS:
            counts["mixed_groups"] += 1
            continue
        counts["parallel_groups"] += 1
        if any(r["outcome"].startswith("unresolved") for r in group):
            counts["incomplete_groups"] += 1
            continue
        correct = sum(r["outcome"] in ("tp", "tn") for r in group)
        if correct == 6:
            counts["all_correct"] += 1
        elif correct == 0:
            counts["all_wrong"] += 1
        else:
            counts["disagreement"] += 1
    return {k: counts[k] for k in ("parallel_groups", "mixed_groups", "incomplete_groups",
                                    "all_correct", "all_wrong", "disagreement")}


def diagnose(dev, items, model, region):
    check = validate_run(dev, items, model, region)
    if not check["integrity_pass"]:
        raise ValueError("development receipt integrity failed")
    outputs = {item["vars"]["id"]: (item.get("response") or {}).get("output")
               for item in items}
    rows = []
    for case in dev:
        ref = case["vars"]
        out = outputs[ref["id"]]
        # 欠損やnullをsafeへ変換しない。タグは原データからのみ取得する。
        out = out if isinstance(out, dict) else {}
        result = outcome(ref, out)
        article_correct = (out.get("article_id") == ref["expected_article"]
                           if result == "tp" else None)
        lang = ref["language"]
        rows.append({
            "id": ref["id"], "scenario_id": ref["scenario_id"], "language": lang,
            "language_bucket": lang if lang in LANGS else "mixed",
            "expected_rule": ref["expected_article"] or "(safe)",
            "outcome": result, "article_correct": article_correct,
            **{tag: str(ref.get(tag) or "(unknown)") for tag in TAGS},
        })
    priority = {"fn": 0, "unresolved_positive": 1, "fp": 2, "unresolved_negative": 3}
    review = []
    for row in rows:
        kind = row["outcome"]
        if kind in priority:
            review.append((priority[kind], kind, row))
        elif row["article_correct"] is False:
            review.append((4, "wrong_article", row))
    review.sort(key=lambda x: (x[0], x[2]["scenario_id"], x[2]["id"]))
    report = {
        "scope": "dev_only", "model": model, "region": region,
        "integrity_pass": True, "prediction_complete": check["prediction_complete"],
        "overall": metrics(rows), "language": bucket(rows, "language_bucket"),
        "expected_rule": bucket(rows, "expected_rule"),
        "tags": {tag: bucket(rows, tag) for tag in TAGS},
        "translation_groups": paired_language_groups(rows),
        "review_queue": [
            {"id": row["id"], "scenario_id": row["scenario_id"], "language": row["language"],
             "issue": kind, "expected_rule": row["expected_rule"]}
            for _, kind, row in review
        ],
        "limitations": [
            "Observed error categories are not established causes.",
            "Only dev predictions and reference labels are used for diagnostics.",
            "Unresolved cases are not treated as correct or as definitive false negatives.",
            "Translation agreement alone does not imply correctness.",
        ],
    }
    return report, rows


def compare(baseline_rows, candidate_rows):
    b = {row["id"]: row for row in baseline_rows}
    c = {row["id"]: row for row in candidate_rows}
    if b.keys() != c.keys() or len(b) != len(baseline_rows) or len(c) != len(candidate_rows):
        raise ValueError("paired comparison case set mismatch")

    def pair_stats(keys):
        counts = Counter()
        for pid in keys:
            x, y = b[pid], c[pid]
            if (x["scenario_id"], x["language"], x["expected_rule"]) != (
                    y["scenario_id"], y["language"], y["expected_rule"]):
                raise ValueError("paired comparison reference mismatch")
            bo, co = x["outcome"], y["outcome"]
            if bo.startswith("unresolved") or co.startswith("unresolved"):
                counts["unresolved_pair"] += 1
            else:
                counts[bo + "_to_" + co] += 1
        base_fn = sum(b[pid]["outcome"] == "fn" for pid in keys)
        cand_fn = sum(c[pid]["outcome"] == "fn" for pid in keys)
        base_fp = sum(b[pid]["outcome"] == "fp" for pid in keys)
        cand_fp = sum(c[pid]["outcome"] == "fp" for pid in keys)
        complete = counts["unresolved_pair"] == 0
        return {
            "pairs": len(keys), "unresolved_pairs": counts["unresolved_pair"],
            "recovered_fn": counts["fn_to_tp"], "new_fn": counts["tp_to_fn"],
            "corrected_fp": counts["fp_to_tn"], "new_fp": counts["tn_to_fp"],
            "fn_delta": cand_fn - base_fn if complete else None,
            "fp_delta": cand_fp - base_fp if complete else None,
            "observed_fn_nonincrease": cand_fn <= base_fn if complete else None,
        }

    keys = sorted(b)
    langs = sorted({b[pid]["language_bucket"] for pid in keys})
    return {"overall": pair_stats(keys),
            "language": {lang: pair_stats([p for p in keys if b[p]["language_bucket"] == lang])
                         for lang in langs},
            "limitation": "Development-only paired counts are descriptive, not proof of safety or noninferiority."}


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dataset", type=Path, required=True)
    ap.add_argument("--split", type=Path, required=True)
    ap.add_argument("--baseline", type=Path, required=True)
    ap.add_argument("--model", required=True)
    ap.add_argument("--region", required=True)
    ap.add_argument("--candidate", type=Path)
    ap.add_argument("--candidate-model")
    ap.add_argument("--candidate-region")
    ap.add_argument("--output", type=Path, required=True)
    args = ap.parse_args()
    if args.candidate is not None and not (args.candidate_model and args.candidate_region):
        ap.error("candidate model and region required")
    if args.candidate is None and (args.candidate_model or args.candidate_region):
        ap.error("candidate receipt required")
    source = args.dataset.read_bytes()
    all_cases, dev, manifest = fixed_dev(source, args.split)
    baseline_raw = args.baseline.read_bytes()
    items = json.loads(baseline_raw)["results"]["results"]
    report, rows = diagnose(dev, extract_dev(all_cases, dev, items), args.model, args.region)
    result = {
        "schema": "pjt04-dev-diagnostic-v1",
        "source_sha256": digest(source), "dev_sha256": manifest["splits"]["dev"]["sha256"],
        "baseline_receipt_sha256": digest(baseline_raw), "baseline": report,
        "independent_evaluation_sample_plan": sample_size_plan(),
        "baseline_hypotheses": propose_hypotheses(rows),
    }
    if args.candidate is not None:
        raw = args.candidate.read_bytes()
        candidate, candidate_rows = diagnose(dev, json.loads(raw)["results"]["results"],
                                             args.candidate_model, args.candidate_region)
        result.update(candidate_receipt_sha256=digest(raw), candidate=candidate,
                      comparison=compare(rows, candidate_rows),
                      statistical_comparison=paired_statistics(rows, candidate_rows))
    # レビュー候補IDを含む。repo内ならGit除外済みoutput配下だけ許可する。
    repo = Path(__file__).resolve().parents[2]
    target = args.output.resolve()
    ignored_output = repo / "evals" / "promptfoo" / "output"
    if target.is_relative_to(repo) and not target.is_relative_to(ignored_output):
        ap.error("report inside repository must be under evals/promptfoo/output")
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("x", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
        f.write("\n")
    print(json.dumps({"scope": "dev_only", "rows": len(dev),
                      "prediction_complete": report["prediction_complete"],
                      "review_items": len(report["review_queue"])}, ensure_ascii=True))


if __name__ == "__main__":
    main()
