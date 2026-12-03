# PJT04 東京リージョン・CDK実行権限レビュー案

状態: 設計候補 / 運営承認・実環境検証前。実行用IAMポリシーJSONではない。
対象: ap-northeast-1、本人の講座アカウント、新規のPJT04検証環境のみ。

## 1. 確認済みの境界

- 本人確認: 講座指定リージョンは東京。
- Student SSOロールのCloudFormation作成・IAMロール作成等はシミュレーション上許可。PassRoleはサービス指定時に許可。
- インラインポリシーにはscheduler、dynamodbの操作許可がある。events:PutRule/PutTargetsのシミュレーションは暗黙的拒否。
- SCPによる制約も存在する。Service Quotas一覧・ECS一覧は拒否された。許可ポリシーの存在は実環境の認可を保証しない。
- 東京の標準CDKToolkitと標準bootstrapバージョンパラメータは見つからず、カスタマー管理ポリシー一覧は0件。
- シドニーでのBedrock日次制限は観測済みだが、東京の実推論は未確認。講座のクォータを迂回しない。

## 2. 実行主体を分離する

| 主体 | 用途 | 承認すべき範囲 |
|---|---|---|
| Student SSO | 本人の開発・差分確認 | 既存の許可範囲。権限昇格を目的としたロール作成はしない |
| Bootstrap実行主体 | CDKToolkitの初回作成・更新 | 運営承認のテンプレート・アセット格納先・CDKロールのみ |
| CDK deployロール | CloudFormation変更セット | 本人の検証スタックと承認済み実行ロールへのPassRole |
| Image/File publishingロール | Dockerイメージ・アセット登録 | 指定ECRリポジトリ・S3バケットだけ |
| CloudFormation実行ロール | 業務リソースの作成・更新・削除 | 下記のリソース構成と運営指定の境界 |
| Lambda A/E | AI判定 | 選択済みの同リージョンBedrock基盤モデル、必要なSSM、オプションの台帳へのPutItem |
| Scheduler実行ロール | リマインド | 専用グループの信頼条件とLambda DへのInvokeFunctionのみ |

CDK bootstrapは既定でAdministratorAccessのCloudFormation実行ロールを作る。Studentロールの付与済みAWS管理ポリシーをそのまま複製せず、講座指定の実行ポリシーARN、信頼条件、permissions boundaryの有無を運営に確認する。実際の運用ではbootstrapのロール引受け、CloudFormationへのPassRoleと、CloudFormationから業務ロールへのPassRoleは別の認可になる。

## 3. CloudFormation実行ポリシーの検討範囲

下記は必要な操作の候補リスト（全ライフサイクルを実測した網羅的な最小権限ではない）。承認済みのリソース名/ARN、タグ、境界、API Gatewayの作成時に決まるID等を確定してから管理者がJSONを作成・検証する。作成前に物理名が未確定な操作は、対応するサービスのリソース・条件キーの仕様に従い承認範囲を限定する。

| リソース | 作成・更新・削除の候補 | 制限方針 |
|---|---|---|
| Lambda 6本とCDKログ保持用プロバイダ | CreateFunction / GetFunction / GetFunctionConfiguration / UpdateFunctionCode / UpdateFunctionConfiguration / DeleteFunction / AddPermission / RemovePermission / TagResource / UntagResource / ListTags | PJT04新規スタック由来の関数、承認済み実行ロール |
| IAM Role・Policy | CreateRole / GetRole / DeleteRole / UpdateAssumeRolePolicy / PutRolePolicy / DeleteRolePolicy / AttachRolePolicy / DetachRolePolicy / GetRolePolicy / ListRolePolicies / ListAttachedRolePolicies / TagRole / UntagRole | PJT04のロール・ポリシー、承認境界、許可されたサービスに限るPassRole。Student SSOや組織管理ロールの編集を含めない |
| API Gateway REST API | GET / POST / PUT / PATCH / DELETE | PJT04 REST APIと子リソースのみ。サービスリンクロールが必要な場合は管理者確認 |
| CloudWatch Logs | CreateLogGroup / DescribeLogGroups / PutRetentionPolicy / DeleteRetentionPolicy / DeleteLogGroup / TagResource / UntagResource | PJT04ロググループのみ。現CDKのログ保持はカスタムリソース経由の場合があるため、そのLambda実行権限も別途確認 |
| アセット参照 | s3:GetObject / s3:ListBucket、ecr:DescribeImages / ecr:BatchGetImage / ecr:GetDownloadUrlForLayer、ssm:GetParameter | 承認済みbootstrapアセットとバージョンパラメータのみ。アップロード操作はPublishing主体で分離 |
| Scheduler（選択時） | CreateScheduleGroup / GetScheduleGroup / DeleteScheduleGroup / CreateSchedule / GetSchedule / UpdateSchedule / DeleteSchedule / TagResource / UntagResource / ListTagsForResource | 専用グループ・スケジュール。PassRoleはscheduler.amazonaws.comへの専用ロールのみ |
| DynamoDB（選択時） | CreateTable / DescribeTable / UpdateTable / DeleteTable / TagResource / UntagResource / ListTagsOfResource | PJT04専用台帳のみ。Retainを使用し、実行ロールに投稿データの読取りを広げない |

基本構成はEventBridge Rules、ECS、SQS、IAM User/AccessKey、新規カスタマー管理KMS鍵を必要としない。定期実行や台帳の追加は承認された場合だけ選択する。Bedrockの推論はアプリ実行主体の権限であり、CloudFormation実行ロールに推論権限を付ける理由にはしない。

## 4. 承認後の検証順序

1. 講座が指定するCDK実行ポリシー/ロール・bootstrap方法・予算を確認する。
2. 本人のSSO認証、対象アカウント、東京を照合する。別アカウント/リージョンへ操作しない。
3. 最新mainの固定SHAからCDK synthを実行し、デフォルト構成のリソース一覧・ポリシーをレビューする。
4. 運営が認めるbootstrap設定・テンプレートのみ承認された主体で実施する。管理者権限付きの標準設定や無断のポリシー複製は不可。
5. CDKアセットのビルド/登録、変更セットのレビュー、初期構成の構築を行う。実連携のためのSlack/Notion設定は自分の検証用のみ。
6. モデル利用可否の確認と許可された少量の実推論が成功してから、費用・クォータに沿って基準評価を実行する。
7. Scheduler・台帳は別の変更セットで検証し、実行失敗・重複・保存失敗・削除/残置を検収する。

AWS実環境に対する操作は本設計に含まない。作成権限の確定、ロール引受け、AWSへのsynth成果の適用、課金、Dockerビルド、実推論の確認が未完了。

公式仕様:
- https://docs.aws.amazon.com/cdk/v2/guide/bootstrapping-customizing.html
- https://docs.aws.amazon.com/cdk/v2/guide/best-practices-security.html
- https://docs.aws.amazon.com/cdk/v2/guide/customize-permissions-boundaries.html
- https://docs.aws.amazon.com/amazondynamodb/latest/APIReference/API_PutItem.html
