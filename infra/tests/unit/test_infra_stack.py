"""AWSへ接続せず、CDKから生成したCloudFormationを検証する。"""
import json
import pytest
import aws_cdk as core
import aws_cdk.assertions as assertions

from stacks.infra_stack import InfraStack


def _make_template(context=None):
    # オフライン検証用のダミー環境。デプロイ先の指定ではない。
    app = core.App(context=context or {})
    stack = InfraStack(app, "infra", env=core.Environment(account="111111111111", region="ap-northeast-1"))
    return assertions.Template.from_stack(stack).to_json()


@pytest.fixture(scope="module")
def template():
    return _make_template()


@pytest.fixture(scope="module")
def scheduled_template():
    return _make_template({"includeReminderRule": "true"})


def resources(template, kind):
    return {k: v for k, v in template["Resources"].items() if v["Type"] == kind}


def business_functions(template):
    return {v["Properties"]["ImageConfig"]["Command"][0]: (k, v)
            for k, v in resources(template, "AWS::Lambda::Function").items()
            if v["Properties"].get("PackageType") == "Image"}


def test_six_business_functions(template):
    assert set(business_functions(template)) == {
        "app_inspect.handler.lambda_handler", "app_alert.handler.lambda_handler",
        "app_oauth.handler.lambda_handler", "app_remind.handler.lambda_handler",
        "app_batch.handler.lambda_handler", "app_admin.handler.lambda_handler",
    }


@pytest.mark.parametrize("handler", ["app_inspect", "app_batch"])
def test_detection_environment(template, handler):
    _, fn = business_functions(template)[handler+".handler.lambda_handler"]
    env = fn["Properties"]["Environment"]["Variables"]
    for name, param in [
        ("SLACK_INSTALLATION_PARAM_PREFIX","SlackInstallationParamPrefix"),
        ("OPENAI_API_KEY_PARAM_NAME","OpenAIApiKeyParamName"),
        ("NOTION_API_KEY_PARAM_NAME","NotionApiKeyParamName"),
        ("DETECTION_MODE","DetectionMode"),("BEDROCK_MODEL_ID","BedrockModelId"),
        ("OPENAI_MODEL","OpenAIModel")]:
        assert env[name] == {"Ref":param}
    assert env["USE_MOCK_OPENAI"] == "false"


def test_model_parameters(template):
    assert "bedrock" in template["Parameters"]["DetectionMode"]["AllowedValues"]
    p = template["Parameters"]["BedrockModelId"]
    assert p["Default"] == "amazon.nova-micro-v1:0"
    assert set(p["AllowedValues"]) == {"amazon.nova-micro-v1:0","amazon.nova-lite-v1:0"}


def test_bedrock_policy_only_selected_model_and_roles(template):
    policies = resources(template,"AWS::IAM::Policy")
    found = [(k,v,s) for k,v in policies.items()
             for s in v["Properties"]["PolicyDocument"]["Statement"]
             if "bedrock:" in json.dumps(s.get("Action"))]
    assert len(found)==1
    _,p,s = found[0]
    assert p["Condition"] == "UseBedrock"
    assert s["Action"] == "bedrock:InvokeModel" or s["Action"] == ["bedrock:InvokeModel"]
    arn = json.dumps(s["Resource"])
    assert "foundation-model/" in arn and "BedrockModelId" in arn
    assert "*" not in arn and "inference-profile" not in arn
    functions = business_functions(template)
    expected = {functions[n+".handler.lambda_handler"][1]["Properties"]["Role"]["Fn::GetAtt"][0]
                for n in ("app_inspect","app_batch")}
    assert {r["Ref"] for r in p["Properties"]["Roles"]} == expected


def test_legacy_secret_permission_condition(template):
    found = [v for v in resources(template,"AWS::IAM::Policy").values()
             if "OpenAIApiKeyParamName" in json.dumps(v["Properties"]["PolicyDocument"])]
    assert len(found) == 1
    assert found[0]["Condition"] == "UseLegacyOpenAI"


def test_default_no_long_lived_access_keys(template):
    assert not resources(template,"AWS::IAM::User")
    assert not resources(template,"AWS::IAM::AccessKey")
    assert "OAuthAllowlistGasCallerAccessKeyId" not in template["Outputs"]


def event_permissions(template):
    return {
        k: v for k, v in resources(template, "AWS::Lambda::Permission").items()
        if v["Properties"].get("Principal") == "events.amazonaws.com"
    }


def test_default_omits_schedule_entirely(template):
    # DISABLEDなルールを作るのではなく、テンプレートから完全に除外する。
    assert not any(v["Type"].startswith(("AWS::Events::", "AWS::Scheduler::"))
                   for v in template["Resources"].values())
    assert not event_permissions(template)
    assert "EnableReminderSchedule" not in template["Parameters"]
    assert "RemindScheduleMinutes" not in template["Parameters"]
    assert "ReminderEnabled" not in template["Conditions"]
    assert "RemindScheduleRule" not in json.dumps(template)


def test_explicit_false_matches_default(template):
    disabled = _make_template({"includeReminderRule": "false"})
    assert disabled["Resources"] == template["Resources"]
    assert disabled["Parameters"] == template["Parameters"]
    assert disabled["Conditions"] == template["Conditions"]


def test_schedule_explicit_opt_in_still_defaults_off(scheduled_template):
    p = scheduled_template["Parameters"]
    assert p["EnableReminderSchedule"]["Default"] == "false"
    assert set(p["EnableReminderSchedule"]["AllowedValues"]) == {"false", "true"}
    assert p["RemindScheduleMinutes"]["Default"] == 5
    assert scheduled_template["Conditions"]["ReminderEnabled"] == {
        "Fn::Equals": [{"Ref": "EnableReminderSchedule"}, "true"]}
    rules = resources(scheduled_template, "AWS::Events::Rule")
    assert len(rules) == 1
    rule_id, rule = next(iter(rules.items()))
    assert rule["Properties"]["State"] == {
        "Fn::If": ["ReminderEnabled", "ENABLED", "DISABLED"]}
    reminder_id, _ = business_functions(scheduled_template)["app_remind.handler.lambda_handler"]
    targets = rule["Properties"]["Targets"]
    assert len(targets) == 1
    assert targets[0]["Arn"] == {"Fn::GetAtt": [reminder_id, "Arn"]}
    permissions = event_permissions(scheduled_template)
    assert len(permissions) == 1
    permission = next(iter(permissions.values()))["Properties"]
    assert permission["Action"] == "lambda:InvokeFunction"
    assert permission["FunctionName"] == {"Fn::GetAtt": [reminder_id, "Arn"]}
    assert permission["SourceArn"] == {"Fn::GetAtt": [rule_id, "Arn"]}


def test_other_resources_unchanged_by_schedule_opt_in(template, scheduled_template):
    # ルールと呼出許可以外の業務リソースは同一。Lambda D本体も残る。
    added = set(resources(scheduled_template, "AWS::Events::Rule")) | set(event_permissions(scheduled_template))
    def comparable(t, excluded):
        return {k: v for k, v in t["Resources"].items()
                if k not in excluded and v["Type"] != "AWS::CDK::Metadata"}
    assert comparable(template, set()) == comparable(scheduled_template, added)
    assert template["Outputs"] == scheduled_template["Outputs"]


def test_invalid_schedule_option_is_rejected():
    with pytest.raises(ValueError, match="includeReminderRule must be true or false"):
        _make_template({"includeReminderRule": "yes"})


def test_apigw_created(template):
    apis = resources(template,"AWS::ApiGateway::RestApi")
    assert len(apis) == 1
    assert next(iter(apis.values()))["Properties"]["Name"] == "slack-bot-api"


def test_legacy_gas_explicit_opt_in():
    app = core.App(context={"enableLegacyGasCaller":"true"})
    stack = InfraStack(app,"legacy",env=core.Environment(account="111111111111",region="ap-southeast-2"))
    template = assertions.Template.from_stack(stack).to_json()
    assert len(resources(template,"AWS::IAM::User")) == 1
    assert len(resources(template,"AWS::IAM::AccessKey")) == 1
    assert "OAuthAllowlistGasCallerAccessKeyId" in template["Outputs"]
