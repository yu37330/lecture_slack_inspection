"""バッチ由来の未解決レコード1件を再評価する読取り専用プレビュー。

Slack/Notionへの通知・更新、台帳の状態更新、自動巡回は行わない。
リアルタイム監視由来のレコードには別途ローカルルールの再現が必要。
"""
from __future__ import annotations

import hashlib
import json
import os
import re

import boto3
from botocore.config import Config
from slack_sdk import WebClient

from common.secret_manager import get_parameter_by_name
from common.unresolved_ledger import TABLE_ENV
from app_inspect.services.bedrock_client import BedrockChatClient, DEFAULT_MODEL
from app_inspect.services.moderation import run_moderation

MODE = "preview_unresolved"
ENABLE_ENV = "ENABLE_UNRESOLVED_PREVIEW"
_ID = re.compile(r"^[A-Za-z0-9]{1,128}$")
_TS = re.compile(r"^[0-9]{1,20}(?:\.[0-9]{1,12})?$")
_KEY = re.compile(r"^[0-9a-f]{64}$")


def _result(status, verdict=None):
    # 本文、識別子、モデルの自由文・例外メッセージは応答に含めない。
    return {"ok": status == "VERDICT_PREVIEW", "status": status,
            "is_violation": verdict, "preview_only": True}


def _read_record(client, table, record_id):
    response = client.get_item(
        TableName=table, Key={"record_id": {"S": record_id}},
        ConsistentRead=True,
    )
    item = response.get("Item")
    if item is None:
        return None
    if not isinstance(item, dict):
        raise ValueError("invalid record")
    fields = {}
    for name in ("record_id", "source", "status", "team_id", "channel_id",
                 "message_ts", "revision_ts"):
        field = item.get(name)
        if not isinstance(field, dict) or not isinstance(field.get("S"), str):
            raise ValueError("invalid record field")
        fields[name] = field["S"]
    if fields["record_id"] != record_id:
        raise ValueError("record id mismatch")
    if not all(_ID.fullmatch(fields[k]) for k in ("team_id", "channel_id")):
        raise ValueError("invalid identity")
    if not all(_TS.fullmatch(fields[k]) for k in ("message_ts", "revision_ts")):
        raise ValueError("invalid timestamp")
    expected = hashlib.sha256(json.dumps(
        [fields[k] for k in ("source", "team_id", "channel_id",
                             "message_ts", "revision_ts")],
        separators=(",", ":"), ensure_ascii=True,
    ).encode("utf-8")).hexdigest()
    if expected != record_id:
        raise ValueError("record hash mismatch")
    return fields


def _fetch_snapshot(slack, record):
    # 時刻の上限と一致確認により、隣の投稿を誤って再判定しない。
    response = slack.conversations_history(
        channel=record["channel_id"], latest=record["message_ts"],
        inclusive=True, limit=1,
    )
    messages = response.get("messages")
    if response.get("ok") is not True or not isinstance(messages, list):
        return "SOURCE_FAILED", None
    if len(messages) != 1 or not isinstance(messages[0], dict):
        return "UNAVAILABLE", None
    message = messages[0]
    if message.get("ts") != record["message_ts"]:
        return "UNAVAILABLE", None
    if message.get("type") not in (None, "message") or message.get("bot_id") or message.get("subtype"):
        return "UNAVAILABLE", None
    edited = message.get("edited")
    if edited is not None and (not isinstance(edited, dict) or
                               not isinstance(edited.get("ts"), str)):
        return "UNAVAILABLE", None
    revision = edited["ts"] if edited is not None else message["ts"]
    if revision != record["revision_ts"]:
        return "STALE", None
    text = message.get("text")
    if not isinstance(text, str) or not text.strip():
        return "UNAVAILABLE", None
    return "MATCH", text.strip()


def preview_batch_unresolved(event, *, ddb_factory=None, slack_factory=None, judge=None):
    """明示opt-inされたBedrockモードでだけ、1件を再判定する。

    版を判定前後で照合する。結果は参考値であり、最終判定や通知ではない。
    依存性注入は外部接続のない単体試験用。
    """
    table = os.getenv(TABLE_ENV, "").strip()
    if (os.getenv(ENABLE_ENV) != "true" or not table or
            os.getenv("DETECTION_MODE", "").strip().lower() != "bedrock" or
            os.getenv("USE_MOCK_OPENAI", "false").strip().lower() != "false"):
        return _result("DISABLED")
    if not isinstance(event, dict) or set(event) != {"mode", "record_id"} or event.get("mode") != MODE:
        return _result("INVALID_REQUEST")
    record_id = event.get("record_id")
    if not isinstance(record_id, str) or not _KEY.fullmatch(record_id):
        return _result("INVALID_REQUEST")

    try:
        client = ddb_factory() if ddb_factory is not None else boto3.client(
            "dynamodb", config=Config(connect_timeout=2, read_timeout=2,
                                     retries={"total_max_attempts": 1}))
        record = _read_record(client, table, record_id)
    except ValueError:
        return _result("INVALID_RECORD")
    except Exception:
        return _result("STORAGE_FAILED")

    if record is None:
        return _result("NOT_FOUND")
    if record["status"] != "PENDING":
        return _result("NOT_PENDING")
    if record["source"] != "batch":
        # Aのワークスペース固有条文を省略して判定しない。
        return _result("HOLD_NON_BATCH")

    try:
        if slack_factory is None:
            prefix = os.getenv("SLACK_INSTALLATION_PARAM_PREFIX", "/slack/installation").rstrip("/")
            token = get_parameter_by_name(f'{prefix}/{record["team_id"]}/bot_token')
            if not token:
                return _result("SOURCE_FAILED")
            slack = WebClient(token=token, timeout=5, retry_handlers=[])
        else:
            slack = slack_factory(record["team_id"])
        identity = slack.auth_test()
        if identity.get("ok") is not True or identity.get("team_id") != record["team_id"]:
            return _result("WORKSPACE_MISMATCH")
        status, before = _fetch_snapshot(slack, record)
        if status != "MATCH":
            return _result(status)
    except Exception:
        return _result("SOURCE_FAILED")

    try:
        if judge is None:
            # 元のバッチ経路と同じ共通条文・モデルで判定する。
            model = os.getenv("BEDROCK_MODEL_ID") or DEFAULT_MODEL
            result = run_moderation(BedrockChatClient.from_environment(), model, before)
        else:
            result = judge(before)
        verdict = result.is_violation
        if type(verdict) is not bool:
            return _result("UNRESOLVED")
    except Exception:
        return _result("UNRESOLVED")

    try:
        status, after = _fetch_snapshot(slack, record)
        if status != "MATCH":
            return _result(status)
        if before != after:
            return _result("STALE")
    except Exception:
        return _result("SOURCE_FAILED")
    return _result("VERDICT_PREVIEW", verdict)
