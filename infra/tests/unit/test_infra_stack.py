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
    assert "SchedulerIntervalMinutes" not in template["Parameters"]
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


@pytest.fixture(scope="module")
def scheduler_template():
    return _make_template({"includeReminderScheduler": "true"})


def test_scheduler_is_opt_in_and_disabled(scheduler_template):
    p = scheduler_template["Parameters"]
    assert p["EnableReminderSchedule"]["Default"] == "false"
    assert p["SchedulerIntervalMinutes"]["Default"] == "5"
    assert p["SchedulerIntervalMinutes"]["AllowedPattern"] == r"^[1-9][0-9]{0,3}$"
    assert "RemindScheduleMinutes" not in p
    assert not resources(scheduler_template, "AWS::Events::Rule")
    assert not event_permissions(scheduler_template)
    assert not resources(scheduler_template, "AWS::IAM::User")
    assert not resources(scheduler_template, "AWS::IAM::AccessKey")
    assert len(business_functions(scheduler_template)) == 6
    groups = resources(scheduler_template, "AWS::Scheduler::ScheduleGroup")
    assert len(groups) == 1
    group_id = next(iter(groups))
    schedules = resources(scheduler_template, "AWS::Scheduler::Schedule")
    assert len(schedules) == 1
    props = next(iter(schedules.values()))["Properties"]
    assert props["GroupName"] == {"Ref": group_id}
    assert props["State"] == {"Fn::If": ["ReminderEnabled", "ENABLED", "DISABLED"]}
    assert props["FlexibleTimeWindow"] == {"Mode": "OFF"}
    assert props["Target"]["Input"] == "{}"
    assert props["Target"]["RetryPolicy"] == {
        "MaximumEventAgeInSeconds": 60, "MaximumRetryAttempts": 0}
    assert scheduler_template["Conditions"]["SchedulerOneMinute"] == {
        "Fn::Equals": [{"Ref": "SchedulerIntervalMinutes"}, "1"]}
    assert props["ScheduleExpression"]["Fn::If"][:2] == ["SchedulerOneMinute", "rate(1 minute)"]
    assert props["ScheduleExpression"]["Fn::If"][2] == {
        "Fn::Join": ["", ["rate(", {"Ref": "SchedulerIntervalMinutes"}, " minutes)"]]}


def test_scheduler_trust_and_target_are_minimal(scheduler_template):
    group_id = next(iter(resources(scheduler_template, "AWS::Scheduler::ScheduleGroup")))
    props = next(iter(resources(scheduler_template, "AWS::Scheduler::Schedule").values()))["Properties"]
    reminder_id, _ = business_functions(scheduler_template)["app_remind.handler.lambda_handler"]
    assert props["Target"]["Arn"] == {"Fn::GetAtt": [reminder_id, "Arn"]}
    role_id = props["Target"]["RoleArn"]["Fn::GetAtt"][0]
    role = resources(scheduler_template, "AWS::IAM::Role")[role_id]["Properties"]
    trust = role["AssumeRolePolicyDocument"]["Statement"]
    assert len(trust) == 1
    assert trust[0]["Principal"] == {"Service": "scheduler.amazonaws.com"}
    assert trust[0]["Action"] == "sts:AssumeRole"
    conditions = trust[0]["Condition"]["StringEquals"]
    assert conditions["aws:SourceArn"] == {"Fn::GetAtt": [group_id, "Arn"]}
    assert conditions["aws:SourceAccount"] in ({"Ref": "AWS::AccountId"}, "111111111111")
    assert not role.get("ManagedPolicyArns")
    policies = role["Policies"]
    assert len(policies) == 1
    statements = policies[0]["PolicyDocument"]["Statement"]
    assert statements == [{"Action": "lambda:InvokeFunction", "Effect": "Allow",
                           "Resource": {"Fn::GetAtt": [reminder_id, "Arn"]}}]


def test_scheduler_does_not_change_other_resources(template, scheduler_template):
    old = {k: v for k,v in template["Resources"].items() if v["Type"] != "AWS::CDK::Metadata"}
    new = {k: v for k,v in scheduler_template["Resources"].items() if v["Type"] != "AWS::CDK::Metadata"}
    assert {k: new[k] for k in old} == old
    assert sorted(new[k]["Type"] for k in set(new)-set(old)) == [
        "AWS::IAM::Role", "AWS::Scheduler::Schedule", "AWS::Scheduler::ScheduleGroup"]
    assert template["Outputs"] == scheduler_template["Outputs"]


def test_schedule_backends_mutually_exclusive():
    with pytest.raises(ValueError, match="mutually exclusive"):
        _make_template({"includeReminderRule": "true", "includeReminderScheduler": "true"})


def test_invalid_scheduler_option():
    with pytest.raises(ValueError, match="includeReminderScheduler must be true or false"):
        _make_template({"includeReminderScheduler": "yes"})


@pytest.fixture(scope="module")
def ledger_template():
    return _make_template({"includeUnresolvedLedger": "true"})


def test_ledger_default_absent(template):
    assert not resources(template, "AWS::DynamoDB::Table")
    assert "UnresolvedLedgerTableName" not in template["Outputs"]
    for _,fn in business_functions(template).values():
        assert "UNRESOLVED_LEDGER_TABLE" not in fn["Properties"]["Environment"]["Variables"]


def test_ledger_retains_metadata_table(ledger_template):
    tables = resources(ledger_template,"AWS::DynamoDB::Table")
    assert len(tables)==1
    table_id, table = next(iter(tables.items()))
    assert table["DeletionPolicy"]=="Retain"
    assert table["UpdateReplacePolicy"]=="Retain"
    props = table["Properties"]
    assert props["BillingMode"]=="PAY_PER_REQUEST"
    assert props["KeySchema"]==[{"AttributeName":"record_id","KeyType":"HASH"}]
    assert props["AttributeDefinitions"]==[{"AttributeName":"record_id","AttributeType":"S"}]
    assert "TimeToLiveSpecification" not in props and "StreamSpecification" not in props
    assert not resources(ledger_template,"AWS::KMS::Key")
    assert ledger_template["Outputs"]["UnresolvedLedgerTableName"]["Value"]=={"Ref":table_id}


def test_ledger_write_role_scope(ledger_template):
    table_id = next(iter(resources(ledger_template,"AWS::DynamoDB::Table")))
    roles = set()
    for command,(_,fn) in business_functions(ledger_template).items():
        env = fn["Properties"]["Environment"]["Variables"]
        if command in ("app_inspect.handler.lambda_handler","app_batch.handler.lambda_handler"):
            assert env["UNRESOLVED_LEDGER_TABLE"]=={"Ref":table_id}
            roles.add(fn["Properties"]["Role"]["Fn::GetAtt"][0])
        else:
            assert "UNRESOLVED_LEDGER_TABLE" not in env
    grants = []
    for p in resources(ledger_template,"AWS::IAM::Policy").values():
        for s in p["Properties"]["PolicyDocument"]["Statement"]:
            if "dynamodb:" in json.dumps(s["Action"]):
                assert s["Action"]=="dynamodb:PutItem"
                assert s["Resource"]=={"Fn::GetAtt":[table_id,"Arn"]}
                grants.extend(r["Ref"] for r in p["Properties"]["Roles"])
    assert len(grants)==2 and set(grants)==roles


def test_invalid_ledger_option():
    with pytest.raises(ValueError,match="includeUnresolvedLedger must be true or false"):
        _make_template({"includeUnresolvedLedger":"yes"})


def test_preview_requires_ledger():
    with pytest.raises(ValueError, match="requires includeUnresolvedLedger"):
        _make_template({"includeUnresolvedPreview":"true"})


def test_preview_default_disabled(ledger_template):
    for _,fn in business_functions(ledger_template).values():
        assert "ENABLE_UNRESOLVED_PREVIEW" not in fn["Properties"]["Environment"]["Variables"]


def test_preview_read_permission_only_batch():
    t=_make_template({"includeUnresolvedLedger":"true","includeUnresolvedPreview":"true"})
    table_id=next(iter(resources(t,"AWS::DynamoDB::Table")))
    fns=business_functions(t)
    batch_role=fns["app_batch.handler.lambda_handler"][1]["Properties"]["Role"]["Fn::GetAtt"][0]
    for command,(_,fn) in fns.items():
        env=fn["Properties"]["Environment"]["Variables"]
        if command=="app_batch.handler.lambda_handler":
            assert env["ENABLE_UNRESOLVED_PREVIEW"]=="true"
        else:
            assert "ENABLE_UNRESOLVED_PREVIEW" not in env
    get_roles=[]
    for p in resources(t,"AWS::IAM::Policy").values():
        for s in p["Properties"]["PolicyDocument"]["Statement"]:
            actions=s["Action"] if isinstance(s["Action"],list) else [s["Action"]]
            for action in actions:
                if action.startswith("dynamodb:"):
                    assert action in ("dynamodb:GetItem","dynamodb:PutItem")
                    assert s["Resource"]=={"Fn::GetAtt":[table_id,"Arn"]}
                    if action=="dynamodb:GetItem":
                        get_roles.extend(r["Ref"] for r in p["Properties"]["Roles"])
    assert get_roles==[batch_role]
    assert not resources(t,"AWS::Events::Rule")
    assert not resources(t,"AWS::Scheduler::Schedule")
    assert not resources(t,"AWS::IAM::AccessKey")
