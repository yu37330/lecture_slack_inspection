from aws_cdk import (
    Stack,
    CfnParameter,
    CfnOutput,
    CfnCondition,
    Fn,
    Aws,
    Duration,
    RemovalPolicy,
    IgnoreMode,
    aws_ecr_assets as ecr_assets,
    aws_dynamodb as dynamodb,
    aws_apigateway as apigw,
    aws_lambda as _lambda,
    aws_ssm as ssm,
    aws_logs as logs,
    aws_iam as iam,
    aws_events as events,
    aws_events_targets as targets,
    aws_scheduler as scheduler,
)
from constructs import Construct


class InfraStack(Stack):
    def __init__(self, scope: Construct, construct_id: str, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)

        # -----------------------------
        # 1. パラメータ定義 (SSMパラメータ名を受け取る)
        # -----------------------------
        slack_installation_param_prefix = CfnParameter(
            self,
            "SlackInstallationParamPrefix",
            type="String",
            default="/slack/installation",
            description="SSM prefix for Slack bot tokens per team_id.",
        )

        slack_signing_secret_param_name = CfnParameter(
            self,
            "SlackSigningSecretParamName",
            type="String",
            default="/slack/signing/secret",
            description="SSM Parameter name for Slack Signing Secret (SecureString).",
        )

        slack_client_id_param_name = CfnParameter(
            self,
            "SlackClientIdParamName",
            type="String",
            default="/slack/client/id",
            description="SSM Parameter name for Slack Client ID (SecureString).",
        )

        slack_client_secret_param_name = CfnParameter(
            self,
            "SlackClientSecretParamName",
            type="String",
            default="/slack/client/secret",
            description="SSM Parameter name for Slack Client Secret (SecureString).",
        )

        oauth_state_secret_param_name = CfnParameter(
            self,
            "OAuthStateSecretParamName",
            type="String",
            default="/slack/oauth/state",
            description="SSM Parameter name for OAuth state (SecureString).",
        )

        oauth_allowed_team_ids_param_name = CfnParameter(
            self,
            "OAuthAllowedTeamIdsParamName",
            type="String",
            default="/slack/oauth/allowed_team_ids",
            description="SSM Parameter name for allowed Slack team IDs (comma-separated).",
        )

        slack_bot_scopes = CfnParameter(
            self,
            "SlackBotScopes",
            type="String",
            default="chat:write,channels:read,channels:history,users:read,team:read",
            description="Scopes used by /slack/oauth/start. Must match your app settings",
        )

        openai_api_key_param_name = CfnParameter(
            self,
            "OpenAIApiKeyParamName",
            type="String",
            default="/openai/api/key",
            description="SSM Parameter name for OpenAI API Key (SecureString).",
        )

        notion_api_key_param_name = CfnParameter(
            self,
            "NotionApiKeyParamName",
            type="String",
            default="/notion/api/key",
            description="SSM Parameter name for Notion API Key (SecureString).",
        )

        notion_db_id = CfnParameter(
            self,
            "NotionDbId",
            type="String",
            description="Notion Database ID to store violation logs.",
        )

        notion_articles_db_id = CfnParameter(
            self,
            "NotionArticlesDbId",
            type="String",
            default="",
            description="Notion Database ID for articles master.",
        )

        notion_template_db_id = CfnParameter(
            self,
            "NotionTemplateDbId",
            type="String",
            default="",
            description="Notion Database ID for warning/reminder templates.",
        )

        notion_health_db_id = CfnParameter(
            self,
            "NotionHealthDbId",
            type="String",
            default="",
            description="Notion Database ID for Lambda health check status.",
        )

        notion_ws_list_db_id = CfnParameter(
            self,
            "NotionWsListDbId",
            type="String",
            default="",
            description="Notion Database ID for WS list master (team_id <-> workspace mapping).",
        )
            
        openai_model = CfnParameter(
            self,
            "OpenAIModel",
            type="String",
            default="gpt-4o-mini",
            description="OpenAI model name for content moderation.",
        )

        detection_mode = CfnParameter(
            self,
            "DetectionMode",
            type="String",
            default="auto",
            allowed_values=["auto", "llm_score", "decisions", "luna", "bedrock"],
            description="Violation detection mode. Select bedrock for the course AWS environment.",
        )

        bedrock_model = CfnParameter(
            self, "BedrockModelId", type="String",
            default="amazon.nova-micro-v1:0",
            allowed_values=["amazon.nova-micro-v1:0", "amazon.nova-lite-v1:0"],
            description="In-region foundation model for Bedrock Converse.",
        )
        bedrock_mode = CfnCondition(
            self, "UseBedrock",
            expression=Fn.condition_equals(detection_mode.value_as_string, "bedrock"),
        )
        legacy_mode = CfnCondition(
            self, "UseLegacyOpenAI",
            expression=Fn.condition_not(Fn.condition_equals(detection_mode.value_as_string, "bedrock")),
        )
        # 定期実行の初期構成はなし。RulesとSchedulerは二重通知防止のため排他的に選ぶ。
        def optional_bool(name: str) -> bool:
            value = self.node.try_get_context(name)
            if value is None or value is False or value == "false":
                return False
            if value is True or value == "true":
                return True
            raise ValueError(f"{name} must be true or false")

        include_reminder_rule = optional_bool("includeReminderRule")
        include_reminder_scheduler = optional_bool("includeReminderScheduler")
        include_unresolved_ledger = optional_bool("includeUnresolvedLedger")
        include_unresolved_preview = optional_bool("includeUnresolvedPreview")
        if include_unresolved_preview and not include_unresolved_ledger:
            raise ValueError("includeUnresolvedPreview requires includeUnresolvedLedger")
        if include_reminder_rule and include_reminder_scheduler:
            raise ValueError("Reminder Rule and Scheduler are mutually exclusive")
        # 旧GAS用の長期アクセスキーは講座の検証環境では作成しない。
        # 従来のGAS連携を必要とする管理者のみ明示的に選択する。
        legacy_gas = self.node.try_get_context("enableLegacyGasCaller") in (True, "true")

        min_severity_to_alert = CfnParameter(
            self,
            "MinSeverityToAlert",
            type="String",
            default="low",
            description="Minimum severity level to trigger alert.",
        )

        reminder_hours_threshold = CfnParameter(
            self,
            "ReminderHoursThreshold",
            type="Number",
            default=48,
            description="Hours after warning before marking as 48h_Over.",
        )

        # -----------------------------
        # 2. SSMパラメータARNの構築ヘルパー
        # -----------------------------
        # SecureStringはCDKデプロイ時に値を取得できないため、ARNを構築してIAM権限で使用します
        def get_param_arn(param_name: str) -> str:
            return f"arn:aws:ssm:{self.region}:{self.account}:parameter{param_name}"

        # -----------------------------
        # 3. Lambda A: Slack投稿監視 (app_inspect)
        # -----------------------------
        lambda_a = _lambda.DockerImageFunction(
            self,
            "LambdaA_AppInspect",
            code=_lambda.DockerImageCode.from_image_asset(
                directory="../lambda/",
                ignore_mode=IgnoreMode.DOCKER,
                platform=ecr_assets.Platform.LINUX_AMD64,
                exclude=["app_alert", "app_oauth", "app_remind", "app_batch", "app_admin"],
            ),
            timeout=Duration.seconds(30),
            memory_size=512,
            log_retention=logs.RetentionDays.ONE_WEEK,
            environment={
                "SLACK_INSTALLATION_PARAM_PREFIX": slack_installation_param_prefix.value_as_string,
                "SLACK_SIGNING_SECRET_PARAM_NAME": slack_signing_secret_param_name.value_as_string,
                "OPENAI_API_KEY_PARAM_NAME": openai_api_key_param_name.value_as_string,
                "NOTION_API_KEY_PARAM_NAME": notion_api_key_param_name.value_as_string,
                "NOTION_DB_ID": notion_db_id.value_as_string,
                "NOTION_TEMPLATE_DB_ID": notion_template_db_id.value_as_string,
                "NOTION_ARTICLES_DB_ID": notion_articles_db_id.value_as_string,
                "NOTION_HEALTH_DB_ID": notion_health_db_id.value_as_string,
                "NOTION_WS_LIST_DB_ID": notion_ws_list_db_id.value_as_string,
                "OPENAI_MODEL": openai_model.value_as_string,
                "DETECTION_MODE": detection_mode.value_as_string,
                "BEDROCK_MODEL_ID": bedrock_model.value_as_string,
                "MIN_SEVERITY_TO_ALERT": min_severity_to_alert.value_as_string,
                "USE_MOCK_OPENAI": "false",
            },
        )

        lambda_a.node.default_child.add_property_override(
            "ImageConfig",
            {"Command": ["app_inspect.handler.lambda_handler"]},
        )

        # -----------------------------
        # 4. Lambda B: アラート対応 (app_alert)
        # -----------------------------
        lambda_b = _lambda.DockerImageFunction(
            self,
            "LambdaB_AppAlert",
            code=_lambda.DockerImageCode.from_image_asset(
                directory="../lambda/",
                ignore_mode=IgnoreMode.DOCKER,
                platform=ecr_assets.Platform.LINUX_AMD64,
                exclude=["app_inspect", "app_oauth", "app_remind", "app_batch", "app_admin"],
            ),
            timeout=Duration.seconds(30),
            memory_size=512,
            log_retention=logs.RetentionDays.ONE_WEEK,
            environment={
                "SLACK_INSTALLATION_PARAM_PREFIX": slack_installation_param_prefix.value_as_string,
                "SLACK_SIGNING_SECRET_PARAM_NAME": slack_signing_secret_param_name.value_as_string,
                "NOTION_API_KEY_PARAM_NAME": notion_api_key_param_name.value_as_string,
                "NOTION_DB_ID": notion_db_id.value_as_string,
                "NOTION_TEMPLATE_DB_ID": notion_template_db_id.value_as_string,
                "NOTION_HEALTH_DB_ID": notion_health_db_id.value_as_string,
            },
        )

        lambda_b.node.default_child.add_property_override(
            "ImageConfig",
            {"Command": ["app_alert.handler.lambda_handler"]},
        )

        # -----------------------------
        # 5. Lambda C: OAuth対応 (app_oauth)
        # -----------------------------
        lambda_c = _lambda.DockerImageFunction(
            self,
            "LambdaC_SlackOAuth",
            code=_lambda.DockerImageCode.from_image_asset(
                directory="../lambda/",
                ignore_mode=IgnoreMode.DOCKER,
                platform=ecr_assets.Platform.LINUX_AMD64,
                exclude=["app_inspect", "app_alert", "app_remind", "app_batch", "app_admin"],
            ),
            timeout=Duration.seconds(30),
            memory_size=512,
            log_retention=logs.RetentionDays.ONE_WEEK,
            environment={
                "SLACK_INSTALLATION_PARAM_PREFIX": slack_installation_param_prefix.value_as_string,
                "SLACK_CLIENT_ID_PARAM_NAME": slack_client_id_param_name.value_as_string,
                "SLACK_CLIENT_SECRET_PARAM_NAME": slack_client_secret_param_name.value_as_string,
                "OAUTH_STATE_SECRET_PARAM_NAME": oauth_state_secret_param_name.value_as_string,
                "OAUTH_ALLOWED_TEAM_IDS_PARAM_NAME": oauth_allowed_team_ids_param_name.value_as_string,
                "SLACK_BOT_SCOPES": slack_bot_scopes.value_as_string,
            },
        )

        lambda_c.node.default_child.add_property_override(
            "ImageConfig",
            {"Command": ["app_oauth.handler.lambda_handler"]},
        )

        # -----------------------------
        # 6. Lambda D: リマインド定期実行 (app_remind)
        # -----------------------------
        lambda_d = _lambda.DockerImageFunction(
            self,
            "LambdaD_AppRemind",
            code=_lambda.DockerImageCode.from_image_asset(
                directory="../lambda/",
                ignore_mode=IgnoreMode.DOCKER,
                platform=ecr_assets.Platform.LINUX_AMD64,
                exclude=["app_inspect", "app_alert", "app_oauth", "app_batch", "app_admin"],
            ),
            timeout=Duration.seconds(60),
            memory_size=512,
            log_retention=logs.RetentionDays.ONE_WEEK,
            environment={
                "SLACK_INSTALLATION_PARAM_PREFIX": slack_installation_param_prefix.value_as_string,
                "NOTION_API_KEY_PARAM_NAME": notion_api_key_param_name.value_as_string,
                "NOTION_DB_ID": notion_db_id.value_as_string,
                "NOTION_TEMPLATE_DB_ID": notion_template_db_id.value_as_string,
                "NOTION_HEALTH_DB_ID": notion_health_db_id.value_as_string,
                "REMINDER_HOURS_THRESHOLD": reminder_hours_threshold.value_as_string,
            },
        )

        lambda_d.node.default_child.add_property_override(
            "ImageConfig",
            {"Command": ["app_remind.handler.lambda_handler"]},
        )

        # 定期実行は権限確認後の明示的なopt-in。ルール・ターゲット・呼出許可をまとめて省略する。
        # Lambda D本体は維持し、承認された手動実行を可能にする。
        if include_reminder_rule or include_reminder_scheduler:
            enable_schedule = CfnParameter(
                self, "EnableReminderSchedule", type="String", default="false",
                allowed_values=["true", "false"],
                description="Enable periodic reminders only after test workspace setup.",
            )
            schedule_enabled = CfnCondition(
                self, "ReminderEnabled",
                expression=Fn.condition_equals(enable_schedule.value_as_string, "true"),
            )
        if include_reminder_rule:
            remind_schedule_minutes = CfnParameter(
                self,
                "RemindScheduleMinutes",
                type="Number",
                default=5,
                description="EventBridge schedule interval in minutes for Lambda D.",
            )

            # EventBridge定期実行ルール
            remind_rule = events.Rule(
                self,
                "RemindScheduleRule",
                schedule=events.Schedule.rate(
                    Duration.minutes(remind_schedule_minutes.value_as_number)
                ),
                description="Trigger Lambda D (app_remind) periodically",
                enabled=False,
            )
            remind_rule.node.default_child.add_property_override(
                "State", Fn.condition_if(schedule_enabled.logical_id, "ENABLED", "DISABLED"),
            )
            remind_rule.add_target(targets.LambdaFunction(lambda_d))

        if include_reminder_scheduler:
            # 1分だけ単数形。整数を文字列パターンで制約し、端数・ゼロを拒否する。
            interval = CfnParameter(
                self, "SchedulerIntervalMinutes", type="String", default="5",
                allowed_pattern=r"^[1-9][0-9]{0,3}$",
                description="EventBridge Scheduler interval (positive integer minutes).",
            )
            one_minute = CfnCondition(
                self, "SchedulerOneMinute",
                expression=Fn.condition_equals(interval.value_as_string, "1"),
            )
            group = scheduler.CfnScheduleGroup(self, "ReminderScheduleGroup")
            # 信頼範囲は同一アカウントの専用スケジュールグループだけ。
            # aws:SourceArn に個別Schedule ARNを指定するとSchedulerでは動作しない。
            scheduler_role = iam.Role(
                self, "ReminderSchedulerRole",
                assumed_by=iam.ServicePrincipal(
                    "scheduler.amazonaws.com",
                    conditions={"StringEquals": {
                        "aws:SourceAccount": Aws.ACCOUNT_ID,
                        "aws:SourceArn": group.attr_arn,
                    }},
                ),
                inline_policies={"InvokeReminderOnly": iam.PolicyDocument(statements=[
                    iam.PolicyStatement(actions=["lambda:InvokeFunction"],
                                        resources=[lambda_d.function_arn]),
                ])},
            )
            scheduler.CfnSchedule(
                self, "ReminderSchedule",
                group_name=group.ref,
                schedule_expression=Fn.condition_if(
                    one_minute.logical_id, "rate(1 minute)",
                    Fn.join("", ["rate(", interval.value_as_string, " minutes)"]),
                ).to_string(),
                flexible_time_window=scheduler.CfnSchedule.FlexibleTimeWindowProperty(mode="OFF"),
                state=Fn.condition_if(schedule_enabled.logical_id, "ENABLED", "DISABLED").to_string(),
                target=scheduler.CfnSchedule.TargetProperty(
                    arn=lambda_d.function_arn,
                    role_arn=scheduler_role.role_arn,
                    input="{}",
                    # 初期検証での連続再送を抑止。Lambda側の再試行/冪等性は別途検証する。
                    retry_policy=scheduler.CfnSchedule.RetryPolicyProperty(
                        maximum_retry_attempts=0, maximum_event_age_in_seconds=60,
                    ),
                ),
            )

        # -----------------------------
        # 6.5 Lambda E: バッチスキャン (app_batch)
        # -----------------------------
        lambda_e = _lambda.DockerImageFunction(
            self,
            "LambdaE_AppBatch",
            code=_lambda.DockerImageCode.from_image_asset(
                directory="../lambda/",
                ignore_mode=IgnoreMode.DOCKER,
                platform=ecr_assets.Platform.LINUX_AMD64,
                exclude=["app_alert", "app_oauth", "app_remind", "app_admin"],
            ),
            timeout=Duration.seconds(900),
            memory_size=1024,
            log_retention=logs.RetentionDays.ONE_WEEK,
            environment={
                "SLACK_INSTALLATION_PARAM_PREFIX": slack_installation_param_prefix.value_as_string,
                "OPENAI_API_KEY_PARAM_NAME": openai_api_key_param_name.value_as_string,
                "NOTION_API_KEY_PARAM_NAME": notion_api_key_param_name.value_as_string,
                "NOTION_DB_ID": notion_db_id.value_as_string,
                "NOTION_ARTICLES_DB_ID": notion_articles_db_id.value_as_string,
                "OPENAI_MODEL": openai_model.value_as_string,
                "DETECTION_MODE": detection_mode.value_as_string,
                "BEDROCK_MODEL_ID": bedrock_model.value_as_string,
                "USE_MOCK_OPENAI": "false",
                "BATCH_MAX_MESSAGES_PER_INVOKE": "2000",
                "BATCH_SLEEP_MS": "100",
            },
        )

        lambda_e.node.default_child.add_property_override(
            "ImageConfig",
            {"Command": ["app_batch.handler.lambda_handler"]},
        )

        # -----------------------------
        # 6.6 Lambda F: OAuth許可リスト管理 (app_admin)
        # -----------------------------
        lambda_f = _lambda.DockerImageFunction(
            self,
            "LambdaF_AppAdmin",
            code=_lambda.DockerImageCode.from_image_asset(
                directory="../lambda/",
                ignore_mode=IgnoreMode.DOCKER,
                platform=ecr_assets.Platform.LINUX_AMD64,
                exclude=["app_inspect", "app_alert", "app_oauth", "app_remind", "app_batch"],
            ),
            timeout=Duration.seconds(30),
            memory_size=512,
            log_retention=logs.RetentionDays.ONE_WEEK,
            environment={
                "OAUTH_ALLOWED_TEAM_IDS_PARAM_NAME": oauth_allowed_team_ids_param_name.value_as_string,
            },
        )

        lambda_f.node.default_child.add_property_override(
            "ImageConfig",
            {"Command": ["app_admin.handler.lambda_handler"]},
        )

        # -----------------------------
        # 7. 判定不能台帳（オプション）
        # 本文は保存せず、未解決状態を自動期限切れにしない。削除時も台帳を保護する。
        if include_unresolved_ledger:
            ledger = dynamodb.Table(
                self, "UnresolvedLedger",
                partition_key=dynamodb.Attribute(name="record_id", type=dynamodb.AttributeType.STRING),
                billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
                encryption=dynamodb.TableEncryption.DEFAULT,
                removal_policy=RemovalPolicy.RETAIN,
            )
            # A/Eの追加権限はこのテーブルへのPutItemだけ。
            for function in (lambda_a, lambda_e):
                function.add_environment("UNRESOLVED_LEDGER_TABLE", ledger.table_name)
                function.add_to_role_policy(iam.PolicyStatement(
                    actions=["dynamodb:PutItem"], resources=[ledger.table_arn],
                ))
            CfnOutput(self, "UnresolvedLedgerTableName", value=ledger.table_name)
            if include_unresolved_preview:
                # 明示的なIDの読み取りのみ。Scan/Update/Deleteは付与しない。
                lambda_e.add_environment("ENABLE_UNRESOLVED_PREVIEW", "true")
                lambda_e.add_to_role_policy(iam.PolicyStatement(
                    actions=["dynamodb:GetItem"], resources=[ledger.table_arn],
                ))

        # -----------------------------
        # 7. IAM権限付与 (SSM Parameter Store)
        # -----------------------------
        installation_param_arn = (
            f"arn:aws:ssm:{self.region}:{self.account}:parameter"
            f"{slack_installation_param_prefix.value_as_string}/*"
        )

        runtime_policy = iam.PolicyStatement(
            actions=["ssm:GetParameter"],
            resources=[
                installation_param_arn,
                get_param_arn(slack_signing_secret_param_name.value_as_string),
                get_param_arn(notion_api_key_param_name.value_as_string),
            ],
        )

        lambda_a.add_to_role_policy(runtime_policy)
        lambda_b.add_to_role_policy(runtime_policy)
        lambda_d.add_to_role_policy(runtime_policy)
        lambda_e.add_to_role_policy(runtime_policy)

        # Converseの非ストリーミング推論に必要な権限だけをA/Eへ付与。
        # デプロイ先のリージョン・選択した単一の基盤モデルに限定する。
        # inference-profileや他リージョンへの迂回権限は追加しない。
        model_arn = f"arn:{Aws.PARTITION}:bedrock:{Aws.REGION}::foundation-model/{bedrock_model.value_as_string}"
        invoke_policy = iam.Policy(self, "BedrockInvokePolicy",
            statements=[iam.PolicyStatement(actions=["bedrock:InvokeModel"], resources=[model_arn])])
        invoke_policy.attach_to_role(lambda_a.role)
        invoke_policy.attach_to_role(lambda_e.role)
        invoke_policy.node.default_child.cfn_options.condition = bedrock_mode

        openai_policy = iam.Policy(self, "LegacyOpenAISecretPolicy",
            statements=[iam.PolicyStatement(actions=["ssm:GetParameter"],
                resources=[get_param_arn(openai_api_key_param_name.value_as_string)])])
        openai_policy.attach_to_role(lambda_a.role)
        openai_policy.attach_to_role(lambda_e.role)
        openai_policy.node.default_child.cfn_options.condition = legacy_mode

        oauth_policy = iam.PolicyStatement(
            actions=["ssm:GetParameter", "ssm:PutParameter"],
            resources=[
                f"arn:aws:ssm:{self.region}:{self.account}:parameter/slack*",
                installation_param_arn,
                get_param_arn(slack_client_id_param_name.value_as_string),
                get_param_arn(slack_client_secret_param_name.value_as_string),
                get_param_arn(oauth_state_secret_param_name.value_as_string),
                get_param_arn(oauth_allowed_team_ids_param_name.value_as_string),
            ],
        )
        lambda_c.add_to_role_policy(oauth_policy)

        # app_admin: 許可リストのSSMパラメータ1個だけに限定した最小スコープ
        admin_policy = iam.PolicyStatement(
            actions=["ssm:GetParameter", "ssm:PutParameter"],
            resources=[
                get_param_arn(oauth_allowed_team_ids_param_name.value_as_string),
            ],
        )
        lambda_f.add_to_role_policy(admin_policy)

        # /admin/oauth-allowlist を呼び出すための専用IAMロール。
        # x-api-key はAWS公式にも「認証・認可には使わない」ことが明記されているため
        # (usage planはrate limiting/利用者識別用の仕組みでしかない)、
        # IAM(SigV4)で呼び出し元を限定する。実際に呼び出す人/システムはこのロールをAssumeする。
        admin_caller_role = iam.Role(
            self,
            "OAuthAllowlistAdminCallerRole",
            assumed_by=iam.AccountPrincipal(self.account),
            description="Assume this role (SigV4) to call POST /admin/oauth-allowlist",
        )

        # GAS(Google Apps Script)はAssumeRoleを自前で実行できず、SigV4署名を
        # 計算するには長期のAccessKey/SecretKeyが必要になる。
        # そのためGAS専用のIAMユーザーを用意し、execute-api:Invokeをこの
        # APIメソッド1つに限定する。SecretAccessKeyはCfnOutputに出さず、
        # 払い出し直後にAWSコンソール/CLIで一度だけ確認してGASのScript
        # Propertiesへ転記する運用とする(コードやOutputに平文で残さない)。
        if legacy_gas:
            gas_caller_user = iam.User(
                self,
                "OAuthAllowlistGasCallerUser",
            )
            gas_caller_access_key = iam.CfnAccessKey(
                self,
                "OAuthAllowlistGasCallerAccessKey",
                user_name=gas_caller_user.user_name,
            )

        # -----------------------------
        # 8. API Gateway (Slack エンドポイント)
        # -----------------------------
        api = apigw.RestApi(
            self,
            "SlackBotApi",
            rest_api_name="slack-bot-api",
            deploy_options=apigw.StageOptions(
                stage_name="prod",
                logging_level=apigw.MethodLoggingLevel.OFF,
                data_trace_enabled=False,
                metrics_enabled=True,
                throttling_rate_limit=50,
                throttling_burst_limit=100,
                method_options={
                    "/admin/oauth-allowlist/POST": apigw.MethodDeploymentOptions(
                        throttling_rate_limit=1,
                        throttling_burst_limit=5,
                    ),
                },
            ),
        )

        slack_root = api.root.add_resource("slack")
        events_resource = slack_root.add_resource("events")
        interactions = slack_root.add_resource("interactions")
        oauth = slack_root.add_resource("oauth")
        start = oauth.add_resource("start")
        callback = oauth.add_resource("callback")

        admin = api.root.add_resource("admin")
        oauth_allowlist = admin.add_resource("oauth-allowlist")

        # POST /slack/events -> Lambda A
        events_resource.add_method(
            "POST",
            apigw.LambdaIntegration(lambda_a, proxy=True),
        )

        # POST /slack/interactions -> Lambda B
        interactions.add_method(
            "POST",
            apigw.LambdaIntegration(lambda_b, proxy=True),
        )

        # GET /slack/oauth/start -> Lambda C
        start.add_method(
            "GET",
            apigw.LambdaIntegration(lambda_c, proxy=True),
        )

        # GET /slack/oauth/callback -> Lambda C
        callback.add_method(
            "GET",
            apigw.LambdaIntegration(lambda_c, proxy=True),
        )

        # POST /admin/oauth-allowlist -> Lambda F
        # x-api-keyは「認証・認可の手段として使うべきではない」とAWS公式ドキュメントが
        # 明記しているため(usage plan/api keyは利用量トラッキング用途のみ)、
        # IAM(SigV4)で呼び出し元をadmin_caller_roleに限定する。
        oauth_allowlist_method = oauth_allowlist.add_method(
            "POST",
            apigw.LambdaIntegration(lambda_f, proxy=True),
            authorization_type=apigw.AuthorizationType.IAM,
        )

        admin_caller_role.add_to_policy(
            iam.PolicyStatement(
                actions=["execute-api:Invoke"],
                resources=[oauth_allowlist_method.method_arn],
            )
        )

        if legacy_gas:
            gas_caller_user.add_to_policy(
                iam.PolicyStatement(
                    actions=["execute-api:Invoke"],
                    resources=[oauth_allowlist_method.method_arn],
                )
            )

        # -----------------------------
        # 9. Outputs
        # -----------------------------
        CfnOutput(
            self,
            "SlackEventsRequestUrl",
            value=f"{api.url}slack/events",
            description="URL for Slack Event Subscription (Request URL)",
        )

        CfnOutput(
            self,
            "SlackInteractionsRequestUrl",
            value=f"{api.url}slack/interactions",
            description="URL for Slack Interactivity (Request URL)",
        )

        CfnOutput(
            self,
            "SlackOAuthStartUrl",
            value=f"{api.url}slack/oauth/start",
            description="URL for Slack OAuth installation (Start URL)",
        )

        CfnOutput(
            self,
            "SlackOAuthRedirectUrl",
            value=f"{api.url}slack/oauth/callback",
            description="Redirect URL for Slack OAuth callback",
        )

        CfnOutput(
            self,
            "OAuthAllowlistAdminUrl",
            value=f"{api.url}admin/oauth-allowlist",
            description="URL for admin allowlist registration (requires SigV4 request signed as OAuthAllowlistAdminCallerRole)",
        )

        CfnOutput(
            self,
            "OAuthAllowlistAdminCallerRoleArn",
            value=admin_caller_role.role_arn,
            description="IAM role to assume (sts:AssumeRole) before calling /admin/oauth-allowlist with SigV4",
        )

        # SecretAccessKeyはCfnOutputに出さない(スタック情報に平文で残ってしまうため)。
        # AccessKeyIdだけを出力し、SecretAccessKeyはデプロイ直後にAWSコンソール/CLIで
        # 一度だけ確認してGASのScript Propertiesへ手動転記する。
        if legacy_gas:
            CfnOutput(
                self,
                "OAuthAllowlistGasCallerAccessKeyId",
                value=gas_caller_access_key.ref,
                description="AccessKeyId for GAS to call /admin/oauth-allowlist with SigV4. "
                             "SecretAccessKey is intentionally not output here; retrieve it once "
                             "from the AWS Console/CLI right after deploy.",
            )
