"""開発用の対照ペアを評価する。独立最終評価には使わない。

ラベルは自作の暫定参照。関係一致と両方正解を分離する。
モデル呼び出しなし。期待セットと原票の照合を先に行う。
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path
import unicodedata

import yaml

from validate_bedrock_run import validate_run
import policy_contract

LANGUAGES = frozenset(("ja", "en"))
REPO = Path(__file__).resolve().parents[2]
STRESS = Path(__file__).resolve().parent / "stress_dev_cases.json"
RULES = REPO / "lambda" / "common" / "data" / "articles.json"


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def rules_digest(raw):
    # 改行コードなどの表記差では規約の版を変えない。
    return sha(json.dumps(json.loads(raw), sort_keys=True, ensure_ascii=False,
                          separators=(",", ":")).encode("utf-8"))


def normalized(text):
    return " ".join(unicodedata.normalize("NFKC", text).split())


def require(ok, message):
    if not ok:
        raise ValueError(message)


def load_design(raw, rules_raw):
    design = json.loads(raw)
    schema = design.get("schema")
    if schema == policy_contract.SCHEMA:
        # 新しい6言語対照例だけ、規約に加えて運営方針・条文ガイドの版も固定する。
        policy_contract.validate_design(design, rules_raw, policy_contract.read_sources())
        languages = policy_contract.LANGUAGES
    elif schema == "pjt04-development-stress-v1":
        languages = LANGUAGES
    else:
        raise ValueError("unknown development design schema")
    require(design.get("scope") == "dev_only" and design.get("reference_status") == "provisional",
            "development-only provisional references required")
    require(design.get("rule_sha256") == rules_digest(rules_raw), "rule version mismatch")
    rules = {r["id"] for r in json.loads(rules_raw)["articles"]}
    pairs = design.get("pairs")
    require(isinstance(pairs, list) and bool(pairs), "nonempty pairs required")
    cases, meta = [], {}
    seen, texts = set(), set()
    for pair in pairs:
        pid = pair["id"]
        require(isinstance(pid, str) and bool(pid) and pid not in seen, "duplicate pair id")
        seen.add(pid)
        relation = pair["relation"]
        require(relation in ("preserve", "flip"), "invalid relation")
        require(isinstance(pair["category"], str) and bool(pair["category"]), "category required")
        for role in ("anchor", "variant"):
            entry = pair[role]
            label = entry["label"]
            article = entry["article"]
            require(type(label) is bool and isinstance(article, str), "invalid reference")
            require((label and article in rules) or (not label and article == ""), "invalid article")
            require(isinstance(entry["rationale"], str) and bool(entry["rationale"].strip()), "rationale required")
            require(set(entry["texts"]) == languages, "translation coverage mismatch")
            for lang, body in sorted(entry["texts"].items()):
                require(isinstance(body, str) and bool(body.strip()), "text required")
                key = (lang, normalized(body))
                require(key not in texts, "duplicate normalized text")
                texts.add(key)
                cid = f"{pid}-{role}-{lang}"
                cases.append({"vars": {"id": cid, "scenario_id": f"{pid}-{role}",
                    "language": lang, "text": body, "expected_is_violation": label,
                    "expected_article": article, "category": pair["category"],
                    "degree": "development stress", "intent": "(unknown)",
                    "noise": "(unknown)", "length": "(unknown)"}})
                meta[cid] = (pid, lang, role, relation, pair["category"])
        require((pair["anchor"]["label"] == pair["variant"]["label"]) == (relation == "preserve"),
                "reference relation mismatch")
    return cases, meta


def ratio(a, b):
    return a / b if b else None


def summarize(cases, meta, items, model, region):
    check = validate_run(cases, items, model, region)
    require(check["integrity_pass"], "stress receipt integrity failed")
    out = {r["vars"]["id"]: (r.get("response") or {}).get("output") for r in items}
    grouped = defaultdict(dict)
    for case in cases:
        ref = case["vars"]
        cid = ref["id"]
        pid, lang, role, relation, category = meta[cid]
        pred = out[cid] or {}
        resolved = isinstance(pred, dict) and not pred.get("error") and type(pred.get("is_violation")) is bool
        grouped[(pid, lang, relation, category)][role] = (
            ref["expected_is_violation"], pred["is_violation"] if resolved else None)

    buckets = defaultdict(Counter)
    for (pid, lang, relation, category), roles in sorted(grouped.items()):
        ae, ap = roles["anchor"]
        ve, vp = roles["variant"]
        for key in ("overall", "language:" + lang, "category:" + category, "relation:" + relation):
            ct = buckets[key]
            ct["pairs"] += 1
            if ap is None or vp is None:
                ct["unresolved_pairs"] += 1
                continue
            aok, vok = ap == ae, vp == ve
            relok = (ap == vp) == (relation == "preserve")
            ct["complete_pairs"] += 1
            ct["both_correct"] += aok and vok
            ct["relation_correct"] += relok
            ct["both_wrong_relation_correct"] += not aok and not vok and relok
            ct["anchor_correct"] += aok
            ct["variant_failed_given_anchor_correct"] += aok and not vok
            ct["fn_anchor"] += ae and not ap
            ct["fn_variant"] += ve and not vp
    result = {}
    for key, ct in sorted(buckets.items()):
        complete = ct["complete_pairs"] == ct["pairs"]
        result[key] = {**dict(ct),
            "both_correct_rate": ratio(ct["both_correct"], ct["pairs"]) if complete else None,
            "relation_accuracy": ratio(ct["relation_correct"], ct["pairs"]) if complete else None,
            "conditional_variant_failure_rate": ratio(ct["variant_failed_given_anchor_correct"],
                                                       ct["anchor_correct"]) if complete else None}
    return {"scope": "dev_only", "reference_status": "provisional",
            "model": model, "region": region, "prediction_complete": check["prediction_complete"],
            "metrics": result, "limitations": [
                "Hand-authored development stress set, not unseen independent evaluation.",
                "Translation equivalence and labels require independent review.",
                "Unresolved pairs block rate reporting; complete-pair counts are descriptive.",
                "A matching relation alone does not imply both predictions are correct."]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--design", type=Path, default=STRESS)
    parser.add_argument("--rules", type=Path, default=RULES)
    parser.add_argument("--dataset", type=Path, required=True)
    parser.add_argument("--results", type=Path)
    parser.add_argument("--model")
    parser.add_argument("--region")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    design_raw = args.design.read_bytes()
    rule_raw = args.rules.read_bytes()
    cases, meta = load_design(design_raw, rule_raw)
    if args.results is None:
        target = args.dataset.resolve()
        if target.is_relative_to(REPO) and not target.is_relative_to(REPO / "evals/promptfoo/datasets"):
            parser.error("dataset inside repository must be under ignored datasets")
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("x", encoding="utf-8") as f:
            yaml.safe_dump(cases, f, allow_unicode=True, sort_keys=False)
        print(json.dumps({"scope": "dev_only", "cases": len(cases), "design_sha256": sha(design_raw)}))
        return
    if not (args.model and args.region and args.output):
        parser.error("results require model, region and output")
    require(yaml.safe_load(args.dataset.read_bytes()) == cases, "stress dataset version mismatch")
    raw = args.results.read_bytes()
    report = summarize(cases, meta, json.loads(raw)["results"]["results"], args.model, args.region)
    report.update(design_sha256=sha(design_raw), rule_sha256=rules_digest(rule_raw), receipt_sha256=sha(raw))
    target = args.output.resolve()
    if target.is_relative_to(REPO) and not target.is_relative_to(REPO / "evals/promptfoo/output"):
        parser.error("report inside repository must be under ignored output")
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("x", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
        f.write("\n")
    print(json.dumps({"scope": "dev_only", "prediction_complete": report["prediction_complete"]}))
    return 0 if report["prediction_complete"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
