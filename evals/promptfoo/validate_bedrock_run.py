#!/usr/bin/env python3
"""PJT04の単一モデル・単一回の評価原票を期待データと照合する。

公式集計の前に実行し、欠落・重複・異なるモデル・正解ラベルの変更を検出する。
評価失敗と集計不完全を分離する。投稿本文や認証情報は出力しない。
"""
from __future__ import annotations

import argparse
from collections import Counter
import hashlib
import json
import math
from pathlib import Path

import yaml


def _finite_nonnegative(value):
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def validate_run(cases, items, model, region=None):
    expected = {}
    for case in cases:
        v = case["vars"]
        pid = v["id"]
        if pid in expected or type(v["expected_is_violation"]) is not bool:
            raise ValueError("invalid expected dataset: duplicate id or non-boolean label")
        expected[pid] = v
    if not expected:
        raise ValueError("expected dataset is empty")

    counts = Counter()
    seen = Counter()
    by_language = {}
    all_costs = []
    calls_total = 0
    failed_calls = 0

    for item in items:
        v = item.get("vars") or {}
        pid = v.get("id")
        if not isinstance(pid, str) or pid not in expected:
            counts["unexpected"] += 1
            continue
        seen[pid] += 1
        if seen[pid] > 1:
            counts["duplicate"] += 1
            continue
        ref = expected[pid]
        # 本文も含めて照合するが、結果には本文やIDを含めない。
        keys = ("scenario_id", "language", "text", "expected_is_violation", "expected_article")
        if any(v.get(k) != ref.get(k) for k in keys) or type(v.get("expected_is_violation")) is not bool:
            counts["input_mismatch"] += 1
            continue
        lang = str(ref["language"])
        stat = by_language.setdefault(lang, Counter())
        stat["expected_seen"] += 1
        out = (item.get("response") or {}).get("output")
        if not isinstance(out, dict):
            counts["unresolved"] += 1
            stat["unresolved"] += 1
            continue
        calls = out.get("calls")
        if not isinstance(calls, list) or not calls:
            counts["missing_call_evidence"] += 1
            calls = []
        for call in calls:
            calls_total += 1
            if not isinstance(call, dict):
                counts["invalid_call"] += 1
                continue
            if call.get("api") != "bedrock" or call.get("model") != model:
                counts["model_mismatch"] += 1
            if region is not None and call.get("region") != region:
                counts["region_mismatch"] += 1
            if call.get("status") != "ok":
                failed_calls += 1
        cost = out.get("cost_usd")
        if _finite_nonnegative(cost) and out.get("usage_complete") is True and calls:
            all_costs.append(cost)
        else:
            counts["cost_unknown"] += 1
        if out.get("error") or type(out.get("is_violation")) is not bool:
            counts["unresolved"] += 1
            stat["unresolved"] += 1
            continue
        if out.get("method") != "Bedrock":
            counts["method_mismatch"] += 1
        got = out["is_violation"]
        exp = ref["expected_is_violation"]
        stat["tp" if exp and got else "fn" if exp else "fp" if got else "tn"] += 1
        counts["resolved"] += 1

    counts["missing"] = len(expected.keys() - seen.keys())
    structural = ("unexpected", "duplicate", "input_mismatch", "missing", "missing_call_evidence",
                  "invalid_call", "model_mismatch", "region_mismatch", "method_mismatch")
    integrity = not any(counts[k] for k in structural)
    complete = integrity and counts["resolved"] == len(expected) and not counts["unresolved"]
    cost_complete = complete and len(all_costs) == len(expected)
    return {
        "expected": len(expected), "received": len(items), "matched_unique": len(seen),
        "integrity_pass": integrity, "prediction_complete": complete,
        "cost_complete": cost_complete, "counts": dict(counts),
        "api_calls": calls_total, "failed_calls": failed_calls,
        "total_cost_usd": round(sum(all_costs), 9) if cost_complete else None,
        "by_language": {k: dict(v) for k, v in sorted(by_language.items())},
    }


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dataset", type=Path, required=True)
    ap.add_argument("--results", type=Path, required=True)
    ap.add_argument("--model", required=True)
    ap.add_argument("--region")
    ap.add_argument("--report", type=Path)
    args = ap.parse_args()
    raw_dataset = args.dataset.read_bytes()
    raw_results = args.results.read_bytes()
    report = validate_run(yaml.safe_load(raw_dataset),
                          json.loads(raw_results)["results"]["results"], args.model, args.region)
    report.update(dataset_sha256=hashlib.sha256(raw_dataset).hexdigest(),
                  results_sha256=hashlib.sha256(raw_results).hexdigest(),
                  model=args.model, region=args.region)
    content = json.dumps(report, ensure_ascii=False, indent=2)
    print(content)
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(content + "\n", encoding="utf-8")
    return 0 if report["prediction_complete"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
