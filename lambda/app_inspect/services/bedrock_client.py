"""既存の経路BをBedrock Converseで実行するための互換層。

判定ルールは変更しない。Nova初代のネイティブ構造化出力には依存せず、
既存JSONスキーマをプロンプトに付加し、応答をローカルで検査する。
"""
from __future__ import annotations

import json
import hashlib
import time
from types import SimpleNamespace
from typing import Callable

import boto3
from botocore.config import Config

DEFAULT_MODEL = "amazon.nova-micro-v1:0"


def _validate(value, schema):
    """この判定系が使用するJSON Schemaの部分集合を厳密に検査する。"""
    if "enum" in schema and value not in schema["enum"]:
        raise ValueError("output value outside allowed enum")
    kind = schema.get("type")
    if kind == "object":
        if not isinstance(value, dict):
            raise ValueError("output must be a JSON object")
        props = schema.get("properties", {})
        if set(schema.get("required", [])) - value.keys():
            raise ValueError("output missing required fields")
        if schema.get("additionalProperties") is False and value.keys() - props.keys():
            raise ValueError("output contains unexpected fields")
        for key in value.keys() & props.keys():
            _validate(value[key], props[key])
    elif kind == "array":
        if not isinstance(value, list):
            raise ValueError("output must be an array")
        for item in value:
            _validate(item, schema.get("items", {}))
    elif kind == "string":
        if not isinstance(value, str):
            raise ValueError("output must be a string")
    elif kind is not None:
        raise ValueError("unsupported schema type")


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _reject_constant(value):
    raise ValueError("invalid JSON constant")


class BedrockChatClient:
    """経路Bで使用する chat.completions.create のみを提供する。"""

    def __init__(self, runtime, *, observer: Callable | None = None,
                 max_tokens: int = 1024, temperature: float = 0.0):
        self.runtime = runtime
        self.observer = observer
        self.max_tokens = max_tokens
        self.temperature = temperature
        self.chat = SimpleNamespace(completions=self)

    @classmethod
    def from_environment(cls, **kwargs):
        # SDKの既定認証チェーンを使用。OpenAIキーを要求しない。
        # SDKによる暗黙再試行を止め、評価側で試行回数を追跡する。
        runtime = boto3.client(
            "bedrock-runtime",
            config=Config(connect_timeout=10, read_timeout=60,
                          retries={"total_max_attempts": 1, "mode": "standard"}),
        )
        return cls(runtime, **kwargs)

    def create(self, *, model, messages, response_format):
        if response_format.get("type") != "json_schema":
            raise ValueError("Bedrock baseline requires existing JSON schema")
        schema = response_format["json_schema"]["schema"]
        converted = []
        for message in messages:
            if message["role"] not in ("user", "assistant") or not isinstance(message["content"], str):
                raise ValueError("unsupported baseline message")
            converted.append({"role": message["role"], "content": [{"text": message["content"]}]})
        # 元の判定プロンプトを維持し、出力契約だけを明示する。
        if not converted or converted[-1]["role"] != "user":
            raise ValueError("baseline requires a final user message")
        converted[-1]["content"][0]["text"] += (
            "\n\nReturn only a JSON object matching this JSON Schema (no markdown):\n"
            + json.dumps(schema, ensure_ascii=False, separators=(",", ":"))
        )
        record = {"api": "bedrock", "model": model, "region": getattr(
            getattr(self.runtime, "meta", None), "region_name", None),
            "in": 0, "out": 0, "cached": 0, "cache_write": 0,
            "usage_known": False, "status": "error"}
        start = time.monotonic()
        try:
            request = {
                "modelId": model, "messages": converted,
                "inferenceConfig": {"maxTokens": self.max_tokens, "temperature": self.temperature},
            }
            # 送信内容を保存せず、実際にSDKへ渡した要求のハッシュだけ記録する。
            record["request_sha256"] = hashlib.sha256(json.dumps(
                request, sort_keys=True, ensure_ascii=False, allow_nan=False,
                separators=(",", ":")).encode("utf-8")).hexdigest()
            response = self.runtime.converse(**request)
            usage = response.get("usage", {})
            record.update({"in": usage.get("inputTokens", 0),
                           "out": usage.get("outputTokens", 0),
                           "cached": usage.get("cacheReadInputTokens", 0),
                           "cache_write": usage.get("cacheWriteInputTokens", 0),
                           "usage_known": all(type(usage.get(k)) is int and usage[k] >= 0
                                              for k in ("inputTokens", "outputTokens"))})
            stop = response.get("stopReason")
            record["stop_reason"] = stop
            if stop != "end_turn":
                raise ValueError("Bedrock did not finish a complete answer")
            blocks = response["output"]["message"]["content"]
            if not blocks or any(not isinstance(b.get("text"), str) for b in blocks):
                raise ValueError("non-text Bedrock output")
            raw = "".join(b["text"] for b in blocks)
            result = json.loads(raw, object_pairs_hook=_unique_object,
                                parse_constant=_reject_constant)
            _validate(result, schema)
            record["status"] = "ok"
            return SimpleNamespace(choices=[SimpleNamespace(
                message=SimpleNamespace(content=json.dumps(result, ensure_ascii=False)))])
        except Exception as exc:
            # 本文・認証情報・APIの生エラーをログや評価原票へ転記しない。
            record["error_type"] = type(exc).__name__
            if hasattr(exc, "response"):
                record["error_code"] = exc.response.get("Error", {}).get("Code")
            raise RuntimeError("Bedrock call or output validation failed: " + type(exc).__name__) from None
        finally:
            record["sec"] = round(time.monotonic() - start, 6)
            if self.observer is not None:
                self.observer(record)
