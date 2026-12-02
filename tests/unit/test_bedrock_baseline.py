"""Bedrock移行の回帰試験。全て模擬応答でありAWSへ接続しない。"""
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from app_inspect.services.bedrock_client import BedrockChatClient
from app_inspect.services.violation_detector import ViolationDetector

MODEL = "amazon.nova-micro-v1:0"


def reply(data, *, stop="end_turn", usage=True):
    return {
        "output": {"message": {"role": "assistant", "content": [
            {"text": data if isinstance(data, str) else json.dumps(data)}]}},
        "stopReason": stop,
        "usage": {"inputTokens": 100, "outputTokens": 20} if usage else {},
    }


def runtime(*responses):
    return SimpleNamespace(converse=Mock(side_effect=list(responses)),
                           meta=SimpleNamespace(region_name="ap-northeast-1"))


def detector(rt, calls):
    return ViolationDetector(BedrockChatClient(rt, observer=calls.append), MODEL,
                             detection_mode="bedrock")


def test_safe_single_call():
    rt = runtime(reply({"decision": "safe", "candidates": ["11-xvi"], "reason": "safe"}))
    calls = []
    result = detector(rt, calls).detect("synthetic test")
    assert not result.is_violation and result.method == "Bedrock"
    assert result.article_id is None
    assert rt.converse.call_count == 1
    assert calls[0]["usage_known"] and calls[0]["in"] == 100
    assert rt.converse.call_args.kwargs["modelId"] == MODEL
    assert rt.converse.call_args.kwargs["inferenceConfig"]["temperature"] == 0.0
    assert "synthetic test" in rt.converse.call_args.kwargs["messages"][0]["content"][0]["text"]


def test_warn_two_calls():
    rt = runtime(reply({"decision": "warn", "candidates": ["11-xvi"], "reason": "warn"}),
                 reply({"article_id": "11-xvi", "reason": "article"}))
    calls = []
    result = detector(rt, calls).detect("synthetic test")
    assert result.is_violation and result.article_id == "11-xvi"
    assert rt.converse.call_count == 2 and all(c["status"] == "ok" for c in calls)


@pytest.mark.parametrize("bad", [
    "not json",
    '{"decision":"safe","decision":"warn","candidates":[],"reason":"x"}',
    {"decision": "uncertain", "candidates": [], "reason": "x"},
    {"decision": "safe", "candidates": ["nonexistent"], "reason": "x"},
    {"decision": "safe", "candidates": [], "reason": 4},
    {"decision": "safe", "reason": "x"},
    {"decision": "safe", "candidates": [], "reason": "x", "extra": True},
])
def test_invalid_response_is_not_silent_success(bad):
    rt = runtime(reply(bad))
    calls = []
    result = detector(rt, calls).detect("synthetic")
    assert result.reason.startswith("LLM判定エラー")
    assert calls[0]["status"] == "error"


def test_incomplete_output():
    rt = runtime(reply({"decision": "safe", "candidates": [], "reason": "x"}, stop="max_tokens"))
    calls = []
    assert detector(rt, calls).detect("x").reason.startswith("LLM判定エラー")
    assert calls[0]["stop_reason"] == "max_tokens"


def test_article_fallback_is_observable():
    rt = runtime(reply({"decision": "warn", "candidates": ["11-xvi"], "reason": "x"}),
                 reply({"article_id": "invalid", "reason": "x"}))
    calls = []
    result = detector(rt, calls).detect("x")
    assert result.is_violation and result.article_id == "11-xvi"
    assert calls[1]["status"] == "error"


@pytest.fixture
def harness_module(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "evals" / "promptfoo"))
    import harness
    return harness


def test_harness_retries_and_unknown_cost(monkeypatch, harness_module):
    h = harness_module
    rt = runtime(reply("invalid"), reply({"decision": "safe", "candidates": [], "reason": "x"}))
    monkeypatch.setattr(h.BedrockChatClient, "from_environment",
                        lambda **kw: BedrockChatClient(rt, **kw))
    monkeypatch.setattr(h, "get_client", Mock(side_effect=AssertionError("must not use OpenAI")))
    monkeypatch.delenv("BEDROCK_PRICES_JSON", raising=False)
    result = h.detect("x", mode="bedrock", retries=1)
    assert result["error"] is None and result["attempts"] == 2
    assert result["failed_calls"] == 1 and len(result["calls"]) == 2
    assert result["cost_usd"] is None


def test_cost_with_explicit_rates(monkeypatch, harness_module):
    h = harness_module
    monkeypatch.setenv("BEDROCK_PRICES_JSON", json.dumps(
        {"ap-northeast-1": {MODEL: {"in": 1.0, "out": 2.0}}}))
    calls = [{"usage_known": True, "region": "ap-northeast-1", "model": MODEL,
              "in": 100, "out": 20, "cached": 0, "cache_write": 0}]
    assert h.bedrock_cost(calls) == pytest.approx(0.00014)
    calls[0]["usage_known"] = False
    assert h.bedrock_cost(calls) is None


def test_real_sdk_request_contract_without_network():
    import boto3
    from botocore.stub import Stubber

    client = boto3.client("bedrock-runtime", region_name="ap-northeast-1",
                          aws_access_key_id="testing", aws_secret_access_key="testing")
    schema = {"type": "object", "properties": {"decision": {"type": "string", "enum": ["safe", "warn"]}},
              "required": ["decision"], "additionalProperties": False}
    response = {
        "output": {"message": {"role": "assistant", "content": [{"text": '{"decision":"safe"}'}]}},
        "stopReason": "end_turn",
        "usage": {"inputTokens": 100, "outputTokens": 20, "totalTokens": 120},
        "metrics": {"latencyMs": 10},
    }
    expected = {"modelId": MODEL, "messages": [{"role": "user", "content": [{"text":
        "synthetic\n\nReturn only a JSON object matching this JSON Schema (no markdown):\n"
        + json.dumps(schema, ensure_ascii=False, separators=(",", ":"))}]}],
        "inferenceConfig": {"maxTokens": 1024, "temperature": 0.0}}
    with Stubber(client) as stub:
        stub.add_response("converse", response, expected)
        calls = []
        result = BedrockChatClient(client, observer=calls.append).create(
            model=MODEL, messages=[{"role": "user", "content": "synthetic"}],
            response_format={"type": "json_schema", "json_schema": {"schema": schema}})
        assert json.loads(result.choices[0].message.content) == {"decision": "safe"}
        assert calls[0]["usage_known"] and calls[0]["region"] == "ap-northeast-1"
        stub.assert_no_pending_responses()


def test_promptfoo_provider_with_bedrock(monkeypatch, harness_module):
    import provider

    h = harness_module
    rt = runtime(reply({"decision": "safe", "candidates": [], "reason": "synthetic"}))
    monkeypatch.setattr(h.BedrockChatClient, "from_environment",
                        lambda **kw: BedrockChatClient(rt, **kw))
    monkeypatch.setattr(h, "get_client", Mock(side_effect=AssertionError("must not use OpenAI")))
    monkeypatch.setenv("BEDROCK_EVAL_MODEL_ID", "amazon.nova-lite-v1:0")
    monkeypatch.delenv("BEDROCK_PRICES_JSON", raising=False)
    result = provider.call_api("synthetic", {"config": {"mode": "bedrock"}}, {})
    assert result["output"]["is_violation"] is False
    assert "cost" not in result
    assert result["tokenUsage"]["total"] == 120
    assert rt.converse.call_args.kwargs["modelId"] == "amazon.nova-lite-v1:0"


def test_missing_usage_is_not_counted_as_zero(monkeypatch, harness_module):
    import provider

    h = harness_module
    rt = runtime(reply({"decision": "safe", "candidates": [], "reason": "synthetic"}, usage=False))
    monkeypatch.setattr(h.BedrockChatClient, "from_environment",
                        lambda **kw: BedrockChatClient(rt, **kw))
    result = provider.call_api("synthetic", {"config": {"mode": "bedrock"}}, {})
    assert result["output"]["is_violation"] is False
    assert result["output"]["usage_complete"] is False
    assert "tokenUsage" not in result and "cost" not in result
