"""未解決プレビューをAWS/Slack/LLM接続なしで検証する。"""
import hashlib
import json
from unittest.mock import MagicMock, patch

import pytest

from app_batch.services.unresolved_preview import preview_batch_unresolved
from app_inspect.services.models import normalize_result


@pytest.fixture(autouse=True)
def env(monkeypatch):
    monkeypatch.setenv("ENABLE_UNRESOLVED_PREVIEW", "true")
    monkeypatch.setenv("UNRESOLVED_LEDGER_TABLE", "synthetic-ledger")
    monkeypatch.setenv("DETECTION_MODE", "bedrock")
    monkeypatch.setenv("USE_MOCK_OPENAI", "false")


def setup_case(source="batch", status="PENDING", revision="2.0"):
    fields = dict(source=source, team_id="T1", channel_id="C1",
                  message_ts="1.0", revision_ts=revision)
    key = hashlib.sha256(json.dumps(list(fields.values()), separators=(",", ":"),
                                   ensure_ascii=True).encode()).hexdigest()
    fields.update(record_id=key, status=status)
    ddb = MagicMock()
    ddb.get_item.return_value = {"Item": {k: {"S": v} for k,v in fields.items()}}
    slack = MagicMock()
    slack.auth_test.return_value = {"ok": True, "team_id": "T1"}
    msg = {"type":"message", "ts":"1.0", "text":"synthetic text"}
    if revision != "1.0":
        msg["edited"] = {"ts": revision}
    slack.conversations_history.return_value = {"ok": True, "messages": [msg]}
    judge = MagicMock(return_value=normalize_result({"is_violation": False}))
    return {"mode":"preview_unresolved","record_id":key},ddb,slack,judge


def run(case):
    event,ddb,slack,judge=case
    return preview_batch_unresolved(event, ddb_factory=lambda:ddb,
                                    slack_factory=lambda _:slack, judge=judge)


@pytest.mark.parametrize("verdict",[False,True])
def test_preview_exact_one_record_no_side_effects(verdict):
    case=setup_case()
    event,ddb,slack,judge=case
    judge.return_value=normalize_result({"is_violation":verdict,
                                        "rationale":"private model rationale"})
    assert run(case)=={"ok":True,"status":"VERDICT_PREVIEW",
                      "is_violation":verdict,"preview_only":True}
    ddb.get_item.assert_called_once_with(TableName="synthetic-ledger",
        Key={"record_id":{"S":event["record_id"]}},ConsistentRead=True)
    assert len(ddb.mock_calls)==1
    assert [c[0] for c in slack.mock_calls]==[
        "auth_test","conversations_history","conversations_history"]
    assert all(c.kwargs==dict(channel="C1",latest="1.0",inclusive=True,limit=1)
               for c in slack.conversations_history.call_args_list)
    judge.assert_called_once_with("synthetic text")


@pytest.mark.parametrize("name,value",[
    ("ENABLE_UNRESOLVED_PREVIEW","false"),("UNRESOLVED_LEDGER_TABLE",""),
    ("DETECTION_MODE","auto"),("USE_MOCK_OPENAI","true")])
def test_disabled_before_any_io(monkeypatch,name,value):
    monkeypatch.setenv(name,value)
    case=setup_case()
    assert run(case)["status"]=="DISABLED"
    for client in case[1:]:
        assert not client.mock_calls


@pytest.mark.parametrize("changes",[
    {"record_id":"invalid"},{"dry_run":False},{"team_id":"T2"},
    {"mode":"different"},{"record_id":None}])
def test_invalid_request_no_io(changes):
    case=setup_case()
    case[0].update(changes)
    assert run(case)["status"]=="INVALID_REQUEST"
    for client in case[1:]:
        assert not client.mock_calls


@pytest.mark.parametrize("source,status,expected",[
    ("new_message","PENDING","HOLD_NON_BATCH"),
    ("edited_message","PENDING","HOLD_NON_BATCH"),
    ("batch","RESOLVED","NOT_PENDING")])
def test_ineligible_no_slack_or_inference(source,status,expected):
    case=setup_case(source,status)
    assert run(case)["status"]==expected
    assert not case[2].mock_calls and not case[3].mock_calls


def test_missing_record():
    case=setup_case()
    case[1].get_item.return_value={}
    assert run(case)["status"]=="NOT_FOUND"
    assert not case[2].mock_calls


def test_record_integrity():
    case=setup_case()
    case[1].get_item.return_value["Item"]["channel_id"]={"S":"C2"}
    assert run(case)["status"]=="INVALID_RECORD"
    assert not case[2].mock_calls


def test_storage_failure_sanitized():
    case=setup_case()
    case[1].get_item.side_effect=RuntimeError("secret")
    result=run(case)
    assert result["status"]=="STORAGE_FAILED" and "secret" not in str(result)
    assert not case[2].mock_calls


def test_wrong_workspace():
    case=setup_case()
    case[2].auth_test.return_value={"ok":True,"team_id":"T2"}
    assert run(case)["status"]=="WORKSPACE_MISMATCH"
    case[2].conversations_history.assert_not_called()
    case[3].assert_not_called()


@pytest.mark.parametrize("msg,expected",[
    ({"ts":"0.9","text":"other"},"UNAVAILABLE"),
    ({"ts":"1.0","text":"edited","edited":{"ts":"3.0"}},"STALE"),
    ({"ts":"1.0","text":"unknown","edited":{}},"UNAVAILABLE"),
    ({"ts":"1.0","text":"bot","bot_id":"B1"},"UNAVAILABLE"),
    ({"ts":"1.0","text":" ","edited":{"ts":"2.0"}},"UNAVAILABLE")])
def test_missing_or_stale_before_judge(msg,expected):
    case=setup_case()
    case[2].conversations_history.return_value={"ok":True,"messages":[msg]}
    assert run(case)["status"]==expected
    case[3].assert_not_called()


@pytest.mark.parametrize("second,expected",[
    ({"ok":True,"messages":[{"ts":"1.0","text":"changed","edited":{"ts":"3.0"}}]},"STALE"),
    ({"ok":True,"messages":[{"ts":"1.0","text":"changed","edited":{"ts":"2.0"}}]},"STALE"),
    ({"ok":True,"messages":[]},"UNAVAILABLE"),
    ({"ok":False,"messages":[]},"SOURCE_FAILED")])
def test_recheck_after_inference(second,expected):
    case=setup_case()
    history=case[2].conversations_history
    history.side_effect=[history.return_value,second]
    result=run(case)
    assert result["status"]==expected and result["is_violation"] is None
    case[3].assert_called_once()


@pytest.mark.parametrize("failure",[False,True])
def test_inference_failure_never_safe(failure):
    case=setup_case()
    if failure:
        case[3].side_effect=RuntimeError("private model error")
    else:
        case[3].return_value=normalize_result({"is_violation":None})
    result=run(case)
    assert result["status"]=="UNRESOLVED" and result["is_violation"] is None


def test_preview_handler_separate_from_normal_batch():
    from app_batch.handler import lambda_handler
    event={"mode":"preview_unresolved","record_id":"x"}
    with patch("app_batch.handler.preview_batch_unresolved",return_value={"ok":False}) as preview, \
         patch("app_batch.handler.load_config") as cfg, \
         patch("app_batch.handler.iter_channel_messages") as scanner, \
         patch("app_batch.handler.NotionClient") as notion, \
         patch("app_batch.handler.record_unresolved") as ledger:
        assert lambda_handler(event,None)=={"ok":False}
    preview.assert_called_once_with(event)
    for client in (cfg,scanner,notion,ledger):
        client.assert_not_called()
