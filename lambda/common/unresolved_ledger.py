"""判定不能のメタデータを追跡する追記専用台帳。

外部サービスの実処理の重複防止ではない。再評価に必要な投稿参照だけ保存し、
投稿本文・ユーザーID・推論結果・認証情報は保存しない。
"""
from __future__ import annotations

from datetime import datetime, timezone
from hashlib import sha256
import json
import os
import re

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

from common.observability import emit_metric, log_info

TABLE_ENV = "UNRESOLVED_LEDGER_TABLE"
_SOURCES = {"new_message", "edited_message", "batch"}
_SLACK_ID = re.compile(r"^[A-Za-z0-9]{1,128}$")
_TIMESTAMP = re.compile(r"^[0-9]{1,20}(?:\.[0-9]{1,12})?$")


def record_unresolved(context, *, source, team_id, channel_id, message_ts,
                      revision_ts=None, client=None):
    """台帳の有効時だけ条件付きで書き込む。失敗時も正常判定にはしない。

    同じ投稿版・処理経路の未解決記録を1件にまとめる。版の不明な編集は
    古い版との衝突を避けるため書き込まず、明示的な保存失敗を返す。
    """
    table = os.getenv(TABLE_ENV, "").strip()
    if not table:
        return "disabled"

    try:
        if (source not in _SOURCES or not all(
            isinstance(v, str) and _SLACK_ID.fullmatch(v)
            for v in (team_id, channel_id)
        ) or not isinstance(message_ts, str) or not _TIMESTAMP.fullmatch(message_ts)):
            raise ValueError("invalid event reference")

        revision = (message_ts if source == "new_message" else
                    revision_ts if revision_ts is not None else
                    message_ts if source == "batch" else None)
        if not isinstance(revision, str) or not _TIMESTAMP.fullmatch(revision):
            raise ValueError("missing or invalid event revision")

        key = sha256(json.dumps(
            [source, team_id, channel_id, message_ts, revision],
            separators=(",", ":"), ensure_ascii=True,
        ).encode("utf-8")).hexdigest()
        item = {
            "record_id": {"S": key},
            "status": {"S": "PENDING"},
            "source": {"S": source},
            "team_id": {"S": team_id},
            "channel_id": {"S": channel_id},
            "message_ts": {"S": message_ts},
            "revision_ts": {"S": revision},
            "created_at": {"S": datetime.now(timezone.utc).isoformat()},
        }
        if client is None:
            client = boto3.client("dynamodb", config=Config(
                connect_timeout=2, read_timeout=2,
                retries={"total_max_attempts": 2, "mode": "standard"},
            ))
        client.put_item(
            TableName=table,
            Item=item,
            ConditionExpression="attribute_not_exists(record_id)",
        )
        state = "saved"
    except ClientError as exc:
        state = ("duplicate" if exc.response.get("Error", {}).get("Code")
                 == "ConditionalCheckFailedException" else "failed")
    except Exception:
        # 生の例外やリクエストはログに残さない。
        state = "failed"

    log_info(context, action="unresolved_ledger", result=state)
    if state == "failed":
        emit_metric(context, "UnresolvedLedgerWriteFailed", 1)
    elif state == "saved":
        emit_metric(context, "UnresolvedLedgerSaved", 1)
    return state
