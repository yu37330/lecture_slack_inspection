"""AWSへ接続しない未解決台帳の契約・障害テスト。"""
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from botocore.exceptions import ClientError
import pytest

from common.unresolved_ledger import record_unresolved, TABLE_ENV
from common.observability import ObsContext
from app_inspect.services.models import InspectEvent, normalize_result
from app_inspect.services.inspection_flow import handle_new_message, handle_edited_message


@pytest.fixture(autouse=True)
def ledger_env(monkeypatch):
    monkeypatch.setenv(TABLE_ENV, "synthetic-ledger")


def context():
    # 実行時と同じ観測コンテキストを使用し、ログ出力も検証する。
    return ObsContext(service="test", trace_id="synthetic",
                      request_id="synthetic-request", function_name="synthetic-function")


def write(client, **changes):
    params = dict(source="new_message", team_id="T1", channel_id="C1", message_ts="123.456")
    params.update(changes)
    return record_unresolved(context(), client=client, **params)


def error(code):
    return ClientError({"Error": {"Code": code, "Message": "private error data"}}, "PutItem")


def test_disabled_never_initializes_client(monkeypatch):
    monkeypatch.delenv(TABLE_ENV)
    with patch("common.unresolved_ledger.boto3.client") as client:
        assert record_unresolved(context(), source="new_message", team_id="T1",
                                 channel_id="C1", message_ts="1.0") == "disabled"
        client.assert_not_called()


def test_conditional_insert_metadata_only():
    client = MagicMock()
    assert write(client) == "saved"
    request = client.put_item.call_args.kwargs
    assert request["TableName"] == "synthetic-ledger"
    assert request["ConditionExpression"] == "attribute_not_exists(record_id)"
    item = request["Item"]
    assert set(item) == {"record_id", "status", "source", "team_id", "channel_id",
                         "message_ts", "revision_ts", "created_at"}
    assert item["status"]["S"] == "PENDING"
    assert len(item["record_id"]["S"]) == 64


def test_duplicate_is_not_overwrite():
    client = MagicMock()
    existing = {}

    def put(**request):
        key = request["Item"]["record_id"]["S"]
        assert request["ConditionExpression"] == "attribute_not_exists(record_id)"
        if key in existing:
            raise error("ConditionalCheckFailedException")
        existing[key] = request["Item"]
        return {}

    client.put_item.side_effect = put
    assert write(client) == "saved"
    assert write(client, revision_ts="123.999") == "duplicate"
    assert len(existing) == 1


def test_revision_and_workspace_distinction():
    client = MagicMock()
    for kwargs in [
        {"source": "edited_message", "revision_ts": "124.1"},
        {"source": "edited_message", "revision_ts": "125.1"},
        {"source": "edited_message", "revision_ts": "124.1", "team_id": "T2"},
        {"source": "batch", "revision_ts": "124.1"},
        {"source": "batch", "revision_ts": "125.1"},
    ]:
        assert write(client, **kwargs) == "saved"
    keys = [c.kwargs["Item"]["record_id"]["S"] for c in client.put_item.call_args_list]
    assert len(set(keys)) == 5


@pytest.mark.parametrize("kwargs", [
    {"source":"edited_message"},
    {"source":"batch","revision_ts":""},
    {"team_id":""},
    {"channel_id":"invalid/identifier"},
    {"message_ts":"not-a-timestamp"},
    {"source":"unknown"},
])
def test_invalid_reference_not_written(kwargs):
    client = MagicMock()
    assert write(client, **kwargs) == "failed"
    client.put_item.assert_not_called()


@pytest.mark.parametrize("code", ["AccessDeniedException", "ThrottlingException",
                                 "ResourceNotFoundException", "InternalServerError"])
def test_write_failure_is_not_duplicate_or_success(code, capsys):
    client = MagicMock()
    client.put_item.side_effect = error(code)
    assert write(client) == "failed"
    captured = capsys.readouterr()
    assert "private error data" not in captured.out + captured.err


@pytest.mark.parametrize("kind,handler", [
    ("new_message",handle_new_message),("edited_message",handle_edited_message)])
@pytest.mark.parametrize("state", ["saved", "duplicate", "failed"])
def test_inspection_unresolved_persistence(kind,handler,state):
    event = InspectEvent(kind=kind,team_id="T1",channel_id="C1",
                         user_id="U1",message_ts="1.0",text="fictional",event_ts="2.0")
    slack, notion = MagicMock(), MagicMock()
    with patch("app_inspect.services.inspection_flow.record_unresolved", return_value=state) as save:
        result = handler(context=context(), cfg=MagicMock(), inspect_event=event,
                         slack_client=slack, notion=notion,
                         moderate_text=lambda _:normalize_result({"is_violation":None}))
    expected = "moderation_unresolved_ledger_failed" if state=="failed" else "moderation_unresolved"
    assert result == {"statusCode":200,"body":expected}
    assert save.call_args.kwargs == dict(source=kind,team_id="T1",channel_id="C1",
                                        message_ts="1.0",revision_ts="2.0")
    assert not slack.mock_calls and not notion.mock_calls


@pytest.mark.parametrize("dry_run,state", [(True,"saved"),(False,"saved"),(False,"failed")])
def test_batch_dry_run_never_persists(dry_run,state):
    from app_batch.handler import lambda_handler
    cfg=SimpleNamespace(use_mock_openai=True,max_messages_per_invoke=10,sleep_ms=0,
        slack_bot_token="mock",notion_api_key="mock",notion_db_id="mock",
        notion_articles_db_id="mock")
    with patch("app_batch.handler.load_config",return_value=cfg), \
         patch("app_batch.handler.WebClient"), \
         patch("app_batch.handler.NotionClient"), \
         patch("app_batch.handler.iter_channel_messages",return_value=iter([
             {"ts":"1.0","text":"fictional","edited":{"ts":"2.0"}}])), \
         patch("app_batch.handler._moderate",return_value=normalize_result({"is_violation":None})), \
         patch("app_batch.handler.record_unresolved",return_value=state) as save:
        result=lambda_handler({"team_id":"T1","channel_id":"C1","dry_run":dry_run},
            SimpleNamespace(aws_request_id="mock",function_name="mock"))
    assert result["ok"] is False
    assert result["unresolved_count"] == 1
    assert result["unresolved_ledger_failures"] == int(not dry_run and state=="failed")
    if dry_run:
        save.assert_not_called()
    else:
        assert save.call_args.kwargs["revision_ts"] == "2.0"
