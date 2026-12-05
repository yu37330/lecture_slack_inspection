"""原典を保全した構造化候補と既存判定器の模擬回帰。実推論はしない。"""
import copy
import json
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "evals/promptfoo"))
import harness
import policy_contract as pc
import policy_structure as ps
from frozen_experiment import NAMES, _prompts, ScriptedRuntime
from stress_dev import RULES, STRESS, load_design


def source():
    return json.loads(ps.DESIGN.read_bytes()), RULES.read_bytes(), pc.read_sources()


def test_structure_coverage_and_source_preservation():
    design, rules, sources = source()
    candidate, report = ps.render(design, rules, sources)
    original = sources[ps.TARGET]
    original_lines = iter(original.splitlines(keepends=True))
    wanted = next(original_lines, None)
    for line in candidate.splitlines(keepends=True):
        if line == wanted:
            wanted = next(original_lines, None)
    assert wanted is None
    # 原典行は順序・文言・件数を維持する。挿入箇所は判断方針内に限定。
    prefix, post = original.split("### 警告する (warn)", 1)
    assert candidate.startswith(prefix + "### 警告する (warn)")
    assert candidate.split("## 投稿内容", 1)[1] == original.split("## 投稿内容", 1)[1]
    assert candidate.count("{{articles_text}}") == original.count("{{articles_text}}") == 1
    assert candidate.count("(input の投稿)") == original.count("(input の投稿)") == 1
    assert report["article_count"] == 31
    assert len(design["warn_groups"]) == 4 and len(design["safe_conditions"]) == 6
    assert len([i for g in design["warn_groups"] for i in g["condition_lines"]]) == 14
    assert candidate.count("対照確認先:") == 4
    # 確認観点が原典と同じ表現の場合は、その既存出現を許す。新規注入だけを検出する。
    assert all(candidate.count(p) == original.count(p)
               for g in design["warn_groups"] for p in g["review_points"])
    assert ps.bundle() == ps.bundle()
    assert ps.bundle()["state"] == "PROPOSED_REVIEW_REQUIRED"


@pytest.mark.parametrize("fault", [
    "version", "rule", "scope", "missing_condition", "group_order", "duplicate_condition",
    "invalid_comparison", "missing_safe", "safe_order", "fallback", "unknown_guide",
    "priority", "duplicate_id", "empty_review",
])
def test_invalid_structure_rejected(fault):
    design, rules, sources = source()
    if fault == "version":
        sources[ps.TARGET] += "\nchanged"
    elif fault == "rule":
        design["rule_sha256"] = "bad"
    elif fault == "scope":
        design["scope"] = "production"
    elif fault == "missing_condition":
        design["warn_groups"][0]["condition_lines"].pop()
    elif fault == "group_order":
        design["warn_groups"].reverse()
    elif fault == "duplicate_condition":
        design["warn_groups"][0]["condition_lines"].append(11)
    elif fault == "invalid_comparison":
        design["warn_groups"][0]["compare_safe"].append("S99")
    elif fault == "missing_safe":
        design["safe_conditions"].pop()
    elif fault == "safe_order":
        design["safe_conditions"].reverse()
    elif fault == "fallback":
        design["fallback_line"] = 27
    elif fault == "unknown_guide":
        design["warn_groups"][0]["guide_lines"] = [99]
    elif fault == "priority":
        design["guide_priority_lines"] = [15]
    elif fault == "duplicate_id":
        design["warn_groups"][1]["id"] = design["warn_groups"][0]["id"]
    elif fault == "empty_review":
        design["warn_groups"][0]["review_points"] = []
    with pytest.raises(ValueError):
        ps.render(design, rules, sources)


class TraceRuntime(ScriptedRuntime):
    def __init__(self, steps):
        super().__init__(steps, "offline")
        self.requests = []

    def converse(self, **request):
        self.requests.append(copy.deepcopy(request))
        return super().converse(**request)


def steps_for(case):
    v = case["vars"]
    warn = v["expected_is_violation"]
    aid = v["expected_article"] if warn else "11-xiii"
    steps = [{"payload": {"decision": "warn" if warn else "safe",
                          "candidates": [aid], "reason": "synthetic"}}]
    if warn:
        steps.append({"payload": {"article_id": aid, "reason": "synthetic"}})
    return steps


def run_case(case, prompts):
    rt = TraceRuntime(steps_for(case))

    def factory(**kw):
        return harness.BedrockChatClient(rt, max_tokens=1024, temperature=0.0, **kw)

    def loader(name, default=""):
        return prompts[name]

    out = harness._detect_bedrock(case["vars"]["text"], "synthetic-offline", 0, False,
                                  prompt_loader=loader, client_factory=factory)
    assert rt.index == len(rt.steps) and not rt.exhausted
    assert out["error"] is None
    return out, rt.requests


def test_actual_detector_first_stage_only_on_six_languages(monkeypatch):
    def forbid(**kw):
        pytest.fail("actual AWS connection forbidden")

    monkeypatch.setattr(harness.BedrockChatClient, "from_environment", forbid)
    old = _prompts()
    new = dict(old, **{ps.TARGET: ps.bundle()["candidate_prompt"]})
    assert [k for k in NAMES if old[k] != new[k]] == [ps.TARGET]
    articles = json.loads(RULES.read_bytes())["articles"]
    full_rules = harness.vd._articles_text(articles)
    cases, _ = load_design(STRESS.with_name("policy_boundary_cases.json").read_bytes(), RULES.read_bytes())
    assert len(cases) == 48
    count = 0
    for case in cases:
        before, req_a = run_case(case, old)
        after, req_b = run_case(case, new)
        assert before["is_violation"] == after["is_violation"] == case["vars"]["expected_is_violation"]
        assert before["article_id"] == after["article_id"]
        assert len(req_a) == len(req_b)
        assert req_a[0]["modelId"] == req_b[0]["modelId"]
        assert req_a[0]["inferenceConfig"] == req_b[0]["inferenceConfig"]
        a = req_a[0]["messages"][0]["content"][0]["text"]
        b = req_b[0]["messages"][0]["content"][0]["text"]
        assert full_rules in a and full_rules in b
        assert case["vars"]["text"] in a and case["vars"]["text"] in b
        schema = "\n\nReturn only a JSON object matching this JSON Schema (no markdown):\n"
        assert a.split(schema)[1] == b.split(schema)[1]
        assert before["calls"][0]["request_sha256"] != after["calls"][0]["request_sha256"]
        if len(req_a) == 2:
            # 条文選択の候補と模擬応答が同一の場合、第2段階の要求は完全一致。
            assert req_a[1] == req_b[1]
            assert before["calls"][1]["request_sha256"] == after["calls"][1]["request_sha256"]
        count += len(req_a)
    assert count == 72
    assert _prompts() == old


def test_workspace_rule_kept_in_both_variants():
    old = _prompts()
    new = dict(old, **{ps.TARGET: ps.bundle()["candidate_prompt"]})
    extra = {"id": "ws-fictional-rule", "article": "架空の追加規則",
             "content": "合成試験用のワークスペース独自規則", "category": "synthetic"}
    for prompts in (old, new):
        rt = TraceRuntime([{"payload": {"decision": "warn", "candidates": [extra["id"]],
                                        "reason": "synthetic"}},
                           {"payload": {"article_id": extra["id"], "reason": "synthetic"}}])
        det = harness.vd.ViolationDetector(
            openai_client=harness.BedrockChatClient(rt), judge_model="synthetic-offline",
            detection_mode="bedrock", prompt_loader=lambda name, default="": prompts[name],
        )
        out = det.detect("synthetic test post", extra_articles=[extra])
        assert out.is_violation is True and out.article_id == extra["id"]
        for req in rt.requests:
            body = req["messages"][0]["content"][0]["text"]
            assert extra["content"] in body
        assert "ワークスペース独自のルールに直接当たる場合は、そのルールの ID を優先する。" in rt.requests[0]["messages"][0]["content"][0]["text"]
