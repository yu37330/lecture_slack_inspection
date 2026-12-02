"""判定不能時に正常扱い・違反解除をしない回帰試験。外部通信なし。"""
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from app_inspect.services.models import normalize_result, InspectEvent
from app_inspect.services.moderation import run_moderation
from app_inspect.services.inspection_flow import handle_new_message, handle_edited_message
from app_inspect.services.violation_transition import decide_edit_transition


@pytest.mark.parametrize("value", [None, "false", 0, 1, "true", []])
def test_invalid_binary_is_unresolved(value):
    assert normalize_result({"is_violation": value}).is_violation is None


@pytest.mark.parametrize("value", [True, False])
def test_valid_binary_unchanged(value):
    assert normalize_result({"is_violation": value}).is_violation is value


def test_detector_error_is_not_safe():
    with patch("app_inspect.services.moderation.ViolationDetector") as detector:
        detector.return_value.detect.return_value = SimpleNamespace(
            is_violation=False, confidence=0., reason="LLM判定エラー: private-data",
            method="Bedrock", article_id=None, category=None)
        result = run_moderation(MagicMock(), "model", "fictional post")
        assert result.is_violation is None
        assert "private-data" not in result.rationale


def test_exception_is_not_safe():
    with patch("app_inspect.services.moderation.ViolationDetector",
               side_effect=RuntimeError("private-data")):
        result = run_moderation(MagicMock(), "model", "fictional post")
        assert result.is_violation is None
        assert "private-data" not in result.rationale


@pytest.mark.parametrize("kind,handler", [
    ("new_message",handle_new_message),("edited_message",handle_edited_message)])
def test_unresolved_flow_has_no_violation_side_effects(kind,handler):
    event = InspectEvent(kind=kind,team_id="T1",channel_id="C1",
                         user_id="U1",message_ts="123.45",text="fictional")
    slack, notion = MagicMock(), MagicMock()
    with patch("app_inspect.services.inspection_flow.log_info") as log, \
         patch("app_inspect.services.inspection_flow.emit_metric") as metric:
        result = handler(context=MagicMock(),cfg=MagicMock(),inspect_event=event,
                         slack_client=slack,notion=notion,
                         moderate_text=lambda _:normalize_result({"is_violation":None}))
        assert result == {"statusCode":200,"body":"moderation_unresolved"}
        assert log.call_args.kwargs["message_ts"] == "123.45"
        assert log.call_args.kwargs["result"] == "unresolved"
        assert metric.call_args.args[1:] == ("ModerationUnresolved",1)
    assert not slack.mock_calls
    assert not notion.mock_calls


def test_unresolved_edit_transition_does_not_close():
    page={"properties":{"対応ステータス":{"select":{"name":"警告済み"}}}}
    result=decide_edit_transition(existing_page=page,
        result=normalize_result({"is_violation":None}),min_severity_to_alert="low")
    assert result.action=="no_action"


def test_batch_reports_unresolved_and_keeps_scanning():
    from app_batch.handler import lambda_handler
    cfg=SimpleNamespace(use_mock_openai=True,max_messages_per_invoke=10,sleep_ms=0,
        slack_bot_token="mock",notion_api_key="mock",notion_db_id="mock",
        notion_articles_db_id="mock")
    with patch("app_batch.handler.load_config",return_value=cfg), \
         patch("app_batch.handler.WebClient"), \
         patch("app_batch.handler.NotionClient") as notion, \
         patch("app_batch.handler.iter_channel_messages",return_value=iter([
             {"ts":"1.0","text":"fictional unresolved"},
             {"ts":"2.0","text":"fictional safe"}])), \
         patch("app_batch.handler._moderate",side_effect=[
             normalize_result({"is_violation":None}),normalize_result({"is_violation":False})]):
        result=lambda_handler({"team_id":"T1","channel_id":"C1","dry_run":True},
            SimpleNamespace(aws_request_id="mock",function_name="mock"))
    assert result["ok"] is False
    assert result["unresolved_count"]==1 and result["unresolved_message_ts"]==["1.0"]
    assert result["scanned"]==2 and result["violations"]==0
    notion.assert_not_called()
