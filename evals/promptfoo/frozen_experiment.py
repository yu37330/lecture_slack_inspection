"""PJT04: 固定プロンプト候補の作成と、実際の判定器を通すオフライン実行。

開発分割のみ。実AWSへ接続する入口を持たない。
仮説・実行仕様・実要求ハッシュを結び付け、候補間で設定を混在させない。
"""
from __future__ import annotations

import argparse
import copy
import json
from pathlib import Path
from types import SimpleNamespace

import harness
from diagnose_pjt04 import diagnose, extract_dev, fixed_dev
from experiment_selection import build_plan, canonical, digest, items_from, output_new, require
from hypothesis_pjt04 import propose_hypotheses
from stress_dev import RULES, STRESS, load_design, rules_digest
from validate_bedrock_run import validate_run

REPO = Path(__file__).resolve().parents[2]
PROMPT_DIR = REPO / "lambda/app_inspect/services/data/prompts"
NAMES = ("judge_decision.txt", "article_guide.txt", "judge_decision_chat_output.txt",
         "judge_article.txt")
ENGINE_FILES = (
    "evals/promptfoo/frozen_experiment.py", "evals/promptfoo/harness.py",
    "evals/promptfoo/experiment_selection.py", "evals/promptfoo/diagnose_pjt04.py",
    "evals/promptfoo/hypothesis_pjt04.py", "evals/promptfoo/validate_bedrock_run.py",
    "evals/promptfoo/split_pjt04_dataset.py", "evals/promptfoo/stress_dev.py",
    "evals/promptfoo/stress_dev_cases.json",
    "lambda/app_inspect/services/violation_detector.py",
    "lambda/app_inspect/services/bedrock_client.py",
)
SETTINGS = {"mode": "bedrock", "temperature": 0.0, "max_tokens": 1024, "retries": 2}


def _read(path):
    # LF/CRLF差は実際に読み込むテキストの内容に正規化する。
    return path.read_text(encoding="utf-8")


def _engine():
    return {name: digest(_read(REPO / name).encode("utf-8")) for name in ENGINE_FILES}


def _prompts():
    result = {name: _read(PROMPT_DIR / name) for name in NAMES}
    require(all(text.strip() for text in result.values()), "base prompt missing or empty")
    return result


def _candidate_change(h, rule_ids, stress):
    hid = h["hypothesis_id"]
    top = next(iter(h.get("diagnostic_slices", [])), {}).get("slice", "")
    if hid == "H01_OUTPUT_RELIABILITY":
        return None, None, "原因別の実行経路修正が必要。プロンプト変更だけでは扱わない。"
    if hid == "H02_RULE_COVERAGE":
        if top not in rule_ids:
            return None, None, "対象条文の参照を確定できない。"
        return "judge_decision_chat_output.txt", (
            "追加確認: 条文 " + top + " について、規約の適用条件と投稿者が実際に"
            "述べている行為・意図を照合する。単語だけで警告せず、規約の適用範囲は変更しない。"
        ), None
    if hid == "H03_MULTILINGUAL":
        return "judge_decision_chat_output.txt", (
            "追加確認: 入力言語や表記の違いで規約の適用基準を変えない。"
            "原文の行為・意図・否定・引用の関係を確認し、どの言語でも同じ意味には同じ基準を適用する。"
        ), None
    if hid == "H04_SAFE_BOUNDARIES":
        # 開発用に自作した対比例のみ。配布投稿を例示として転記しない。
        mapping = (
            (("アカウント", "貸与", "貸し借り", "ログイン"), "S05"),
            (("宿題", "解答", "回答要求", "課題", "試験"), "S06"),
            (("宣伝", "広告", "有料", "営業"), "S03"),
            (("グループ", "外部", "勧誘"), "S11"),
            (("侮辱", "嫌がらせ", "人格"), "S12"),
        )
        selected = next((pid for keys, pid in mapping if any(key in top for key in keys)), None)
        pair = next((p for p in stress["pairs"] if p["id"] == selected), None)
        if pair is None:
            return None, None, "誤検知カテゴリに対応する自作対比例の独立確認・作成が必要。"
        examples = []
        for role in ("anchor", "variant"):
            entry = pair[role]
            examples.append(("warn" if entry["label"] else "safe") + ": " + entry["texts"]["ja"])
        return "judge_decision_chat_output.txt", (
            "追加の開発用対比例（暫定、レビュー必須）:\n" + "\n".join(examples)
            + "\n例の単語ではなく実際の行為・意図と規約を照合する。"
        ), None
    if hid == "H05_ARTICLE_SELECTION":
        return "judge_article.txt", (
            "追加確認: 候補条文を、投稿の中心的行為に直接適用できるかで比較する。"
            "より具体的な適用条件を満たす条文を選び、関連語があるだけの条文を選ばない。"
        ), None
    raise ValueError("unrecognized hypothesis")


def _snapshot(prompts, state, target=None, reason=None):
    return {
        "state": state, "changed_file": target, "reason": reason,
        "prompt_sha256": {k: digest(v.encode("utf-8")) for k, v in prompts.items()} if prompts else None,
        "prompts": prompts,
    }


def prepare(source, split_dir, baseline, plan, plan_sha):
    require(digest(canonical(plan)) == plan_sha, "plan lock mismatch")
    regenerated = build_plan(
        source, split_dir, baseline, plan["model"], plan["region"],
        evidence_kind=plan["evidence_kind"], max_cost_usd=plan["caps"]["estimated_cost_usd"],
        max_p95_sec=plan["caps"]["p95_sec"],
    )
    require(canonical(regenerated) == canonical(plan), "plan recomputation mismatch")
    all_cases, dev, manifest = fixed_dev(source, split_dir)
    _, rows = diagnose(dev, extract_dev(all_cases, dev, items_from(baseline)), plan["model"], plan["region"])
    hypotheses = propose_hypotheses(rows)["candidates"]
    base = _prompts()
    rules_raw = RULES.read_bytes()
    stress_raw = STRESS.read_bytes()
    # 参照条文の版と自作対照例の整合性を確認する。
    load_design(stress_raw, rules_raw)
    rule_ids = {r["id"] for r in json.loads(rules_raw)["articles"]}
    stress = json.loads(stress_raw)
    candidates = {"B0": _snapshot(base, "REFERENCE")}
    for h in hypotheses:
        name, addition, reason = _candidate_change(h, rule_ids, stress)
        if name is None:
            candidates[h["hypothesis_id"]] = _snapshot(None, "NEEDS_DESIGN", reason=reason)
            continue
        changed = dict(base)
        changed[name] = base[name].rstrip() + "\n\n" + addition + "\n"
        require(sum(changed[k] != base[k] for k in NAMES) == 1, "one-file intervention required")
        candidates[h["hypothesis_id"]] = _snapshot(changed, "PROPOSED_REVIEW_REQUIRED", target=name)
    return {
        "schema": "pjt04-frozen-experiment-v1", "scope": "dev_only",
        "evidence_kind": plan["evidence_kind"], "plan_sha256": plan_sha,
        "source_sha256": digest(source), "dev_sha256": manifest["splits"]["dev"]["sha256"],
        "baseline_receipt_sha256": digest(baseline), "model": plan["model"], "region": plan["region"],
        "rules_sha256": rules_digest(rules_raw), "engine_sha256": _engine(),
        "inference_settings": dict(SETTINGS), "candidates": candidates,
        "limitations": [
            "Candidate templates are proposals, not approved semantic changes.",
            "Baseline receipt prompt provenance is not retrospectively proven; rerun B0 on same fixed setup.",
            "Only one prompt file changes; equivalence of downstream behavior is not assumed.",
            "Offline execution is synthetic only; no deployment or live model result.",
        ],
    }


class ScriptedRuntime:
    """模擬Converse。固定fixture以外を実行せず、外部通信を持たない。"""
    def __init__(self, steps, region):
        require(isinstance(steps, list) and bool(steps), "fixture steps required")
        self.steps = copy.deepcopy(steps)
        self.meta = SimpleNamespace(region_name=region)
        self.index = 0
        self.exhausted = False

    def converse(self, **request):
        if self.index >= len(self.steps):
            self.exhausted = True
            raise RuntimeError("synthetic script exhausted")
        step = self.steps[self.index]
        self.index += 1
        require(isinstance(step, dict), "invalid synthetic step")
        if step == {"failure": True}:
            raise RuntimeError("synthetic transport failure")
        require(set(step) == {"payload"} and isinstance(step["payload"], dict),
                "invalid synthetic response")
        return {
            "stopReason": "end_turn",
            "output": {"message": {"content": [{"text": json.dumps(step["payload"], ensure_ascii=False)}]}},
            "usage": {"inputTokens": 100, "outputTokens": 20},
        }


def simulate(source, split_dir, baseline, plan, plan_sha, bundle, bundle_sha, cid, script_raw):
    """同じ判定器・同じアダプターで実行し、模擬原票を作成する。"""
    require(digest(canonical(bundle)) == bundle_sha, "bundle lock mismatch")
    require(canonical(prepare(source, split_dir, baseline, plan, plan_sha)) == canonical(bundle),
            "bundle recomputation mismatch")
    require(bundle["evidence_kind"] == "synthetic", "live plan cannot use synthetic runner")
    candidate = bundle["candidates"].get(cid)
    require(candidate is not None and candidate["prompts"] is not None, "candidate not executable")
    _, dev, _ = fixed_dev(source, split_dir)
    script = json.loads(script_raw)
    require(script.get("schema") == "pjt04-synthetic-converse-v1", "synthetic fixture required")
    steps = script["cases"]
    require(isinstance(steps, dict) and set(steps) == {c["vars"]["id"] for c in dev},
            "synthetic fixture case set mismatch")

    def loader(name, default=""):
        require(name in candidate["prompts"], "unexpected prompt requested")
        return candidate["prompts"][name]

    results = []
    for case in dev:
        ref = case["vars"]
        rt = ScriptedRuntime(steps[ref["id"]], bundle["region"])

        def factory(**kwargs):
            return harness.BedrockChatClient(rt, max_tokens=SETTINGS["max_tokens"],
                                             temperature=SETTINGS["temperature"], **kwargs)

        out = harness._detect_bedrock(
            ref["text"], bundle["model"], SETTINGS["retries"], False,
            prompt_loader=loader, client_factory=factory,
        )
        require(not rt.exhausted and rt.index == len(rt.steps), "synthetic fixture call count mismatch")
        require(all(c.get("request_sha256") for c in out["calls"]), "request trace missing")
        # 模擬使用量・ローカル処理時間を実測費用/遅延と混同しない。
        out.update(cost_usd=None, latency_sec=None, usage_complete=False,
                   measurement_kind="synthetic")
        results.append({"vars": ref, "response": {"output": out}})
    check = validate_run(dev, results, bundle["model"], bundle["region"])
    require(check["integrity_pass"], "synthetic receipt integrity failed")
    require(_engine() == bundle["engine_sha256"] and rules_digest(RULES.read_bytes()) == bundle["rules_sha256"],
            "execution source changed")
    return {
        "schema": "pjt04-frozen-execution-receipt-v1", "synthetic": True, "scope": "dev_only",
        "candidate_id": cid, "plan_sha256": plan_sha, "bundle_sha256": bundle_sha,
        "script_sha256": digest(script_raw), "dev_sha256": bundle["dev_sha256"],
        "prompt_sha256": candidate["prompt_sha256"], "inference_settings": dict(SETTINGS),
        "measurement_kind": "synthetic", "prediction_complete": check["prediction_complete"],
        "results": {"results": results},
    }


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dataset", type=Path, required=True)
    ap.add_argument("--split", type=Path, required=True)
    ap.add_argument("--baseline", type=Path, required=True)
    ap.add_argument("--plan", type=Path, required=True)
    ap.add_argument("--expected-plan-sha256", required=True)
    sub = ap.add_subparsers(dest="command", required=True)
    p = sub.add_parser("prepare")
    p.add_argument("--output", type=Path, required=True)
    s = sub.add_parser("simulate")
    s.add_argument("--bundle", type=Path, required=True)
    s.add_argument("--expected-bundle-sha256", required=True)
    s.add_argument("--candidate", required=True)
    s.add_argument("--script", type=Path, required=True)
    s.add_argument("--output", type=Path, required=True)
    args = ap.parse_args()
    common = (args.dataset.read_bytes(), args.split, args.baseline.read_bytes(),
              json.loads(args.plan.read_bytes()), args.expected_plan_sha256)
    if args.command == "prepare":
        bundle = prepare(*common)
        output_new(args.output, bundle)
        print(json.dumps({"bundle_sha256": digest(canonical(bundle)), "scope": "dev_only",
                          "candidates": {k: v["state"] for k, v in bundle["candidates"].items()}}))
    else:
        bundle = json.loads(args.bundle.read_bytes())
        receipt = simulate(*common, bundle, args.expected_bundle_sha256,
                           args.candidate, args.script.read_bytes())
        output_new(args.output, receipt)
        print(json.dumps({"candidate_id": args.candidate, "synthetic": True,
                          "prediction_complete": receipt["prediction_complete"]}))


if __name__ == "__main__":
    main()
