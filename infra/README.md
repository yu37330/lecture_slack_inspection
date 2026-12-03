# Infra（AWS CDK / Python）

このディレクトリは、AWS CDK（Python）でインフラを定義します。  
チーム内で CDK CLI のバージョン差異によるトラブルを避けるため、コマンドは **`npx aws-cdk@2`** に統一します。

---

## 前提（共通）

- **Python**（推奨: 3.11 以上）
- **Node.js**（`npx` を使うため）
<!--
- **AWS 認証情報**（`deploy` や `diff` をする人のみ）
  - 例：AWS SSO / IAMユーザーのアクセスキー / Assume Role など
-->

---

## セットアップ（共通の流れ）

1. 仮想環境 `.venv` を作る
2. `.venv` を有効化（activate）
3. 依存関係をインストール
4. `synth`（テンプレ生成）で動作確認

---

## セットアップ（Windows / PowerShell）

```powershell
cd infra

python -m venv .venv
.venv\Scripts\activate

python -m pip install -U pip
python -m pip install -r requirements.txt

# Synth（テンプレ生成）
npx aws-cdk@2 synth
```


## セットアップ（macOS / Linux）

```bash
cd infra

python3 -m venv .venv
source .venv/bin/activate

python -m pip install -U pip
python -m pip install -r requirements.txt

# Synth（テンプレ生成）
npx aws-cdk@2 synth
```


## PJT04 講座AWS環境向けのBedrock構成

元のCDK構成（業務Lambda 6本、API Gateway、SSM、IAM）を維持する。EventBridgeの定期実行は明示的に選択した場合のみ構築する。Terraformへの置換は行わない。

### 設定

| CloudFormationパラメータ | 設定 |
|---|---|
| DetectionMode | 講座環境では `bedrock` を明示する（互換性のため既定値は元の `auto`） |
| BedrockModelId | `amazon.nova-micro-v1:0`（既定）、または `amazon.nova-lite-v1:0` |
| EnableReminderSchedule | `-c includeReminderRule=true` または `-c includeReminderScheduler=true` の場合のみ定義。既定 `false`。テスト用Slack/Notion環境の準備後にのみ有効化 |
| RemindScheduleMinutes | `-c includeReminderRule=true` の場合のみ定義。既定5分 |
| SchedulerIntervalMinutes | `-c includeReminderScheduler=true` の場合のみ定義。既定 `5`、正の整数の文字列 |
| OpenAIModel | 旧OpenAIモード専用 |
| NotionDbId | 自分の検証用DB IDを指定（既定なし） |

Lambda A/Eは共通の選択モデルを使用する。BedrockモードではOpenAI APIキーの取得は不要。条件付きIAMポリシーは、デプロイ先リージョンの選択済み基盤モデルに対する `bedrock:InvokeModel` のみをA/Eに付与する。クロスリージョン推論・他のモデルの権限は付与しない。SDKはLambda実行ロールの認証チェーンを使用する。

長期アクセスキーを持つ旧GAS連携用IAMユーザーは既定では生成しない。既存運用の移行を行う管理者のみ `-c enableLegacyGasCaller=true` を明示して旧構成を選択できる。既存スタックを更新する場合、この変更によるIAMユーザー/キーの削除や定期実行停止を差分で確認すること。講座用の新規環境では有効化しない。

### EventBridgeを必要としない初期構成

Studentロールでの読み取り操作は確認できたが、`events:PutRule` / `events:PutTargets` はIAMシミュレーション上 `implicitDeny` だった（実際のCloudFormation実行ロールの権限は未確認）。不要な定期実行リソースを避けるため、CDKコンテキスト `includeReminderRule` の既定をfalseとする。

```bash
# 講座用の初期構成: ルール・ターゲット・EventBridgeからのLambda呼出許可を生成しない
npx aws-cdk@2 synth
# 権限承認後に従来の構成を合成する場合のみ
npx aws-cdk@2 synth -c includeReminderRule=true
```

後者は従来のルール名・ターゲットを維持し、定期実行自体は `EnableReminderSchedule=false` のまま。ルールを無効にするだけでも作成権限は必要なので、初期構成ではルール自体を生成しない。Lambda D本体は両構成で残すが、定期実行なしでは自動リマインドは動作しない。手動実行も権限と検証用接続先が確認できた場合に限る。

初期構成では `EnableReminderSchedule`、`RemindScheduleMinutes`、`SchedulerIntervalMinutes` をデプロイパラメータに渡さない。既存スタックに初期構成を適用すると既存ルールや呼出許可が削除される可能性があるため、必ず差分を確認する。既存の定期実行構成を維持する場合は明示opt-inを使用する。

### EventBridge Schedulerを選択する場合

講座用Studentロールの確認結果では、インラインポリシーに `scheduler:*` と `scheduler.amazonaws.com` 向けの `iam:PassRole` が含まれていた。SCP・実際の作成権限・CloudFormation実行ロールの許可は別途確認する。Rulesを利用する権限がないことを回避する目的ではなく、講座で明示的に認められたサービスの採用を前提とする。

```bash
# 承認後に利用するScheduler構成のオフライン合成
npx aws-cdk@2 synth -c includeReminderScheduler=true
```

追加されるリソースは専用Schedule Group、Schedule、Scheduler実行ロールの3つ。信頼ポリシーは同一アカウント・専用グループのARNに限定し、実行ポリシーはLambda Dの `lambda:InvokeFunction` のみ。旧EventBridge Rulesとの同時選択はエラーにする。Scheduler選択時も初期状態は無効で、実際の有効化には `EnableReminderSchedule=true` が別途必要。既定5分、1分の場合は単数形のrate式を生成する。

既存Rulesから切り替える場合、既存ルールを停止し、重複通知を避けてからSchedulerを有効化すること。差分確認を必須とする。初期検証向けにScheduler側の配送再試行を0回、最大イベント経過時間60秒に設定した。Lambda非同期実行側の再試行、重複処理対策、DLQ、失敗の永続化は別途検証が必要であり、この構成でexactly-onceや配送成功を保証するものではない。判定不能台帳は後述の別オプションで追加できる。

参考: [Schedulerの信頼ポリシー](https://docs.aws.amazon.com/scheduler/latest/UserGuide/cross-service-confused-deputy-prevention.html)、[RetryPolicy](https://docs.aws.amazon.com/AWSCloudFormation/latest/TemplateReference/aws-properties-scheduler-schedule-retrypolicy.html)。

### DynamoDB判定不能台帳（明示選択）

```bash
npx aws-cdk@2 synth -c includeUnresolvedLedger=true
```

台帳は初期構成では生成しない。選択時はオンデマンド課金のテーブル1本、AWS所有鍵による保存時暗号化、Retainを使用する。未解決の識別子は自動期限切れにしないため、講座のデータ保持条件を確認し、検証終了後に権限を持つ担当者が削除する。スタック削除だけではテーブルは消えない。

Lambda A/Eには当該テーブルの `dynamodb:PutItem` のみ追加する。既定では読み取り・更新・削除・一覧権限を付与しない。単件プレビューを選択した場合に限りEへ当該テーブルのGetItemを追加する。レコードはチーム/チャンネル/投稿時刻・投稿版・処理経路、ハッシュID、PENDING状態、記録時刻のみ。本文、ユーザーID、推論出力、認証情報を保存しない。これらの識別子も非公開情報として扱う。

`attribute_not_exists(record_id)` による条件付き書き込みで、同一経路・同一投稿版の再記録を上書きしない。編集版の識別子が欠ける場合は記録失敗とする。バッチのdry_runは台帳へ書かない。書込失敗は正常判定にせず、メトリクス・応答で区別する。Slack再送回避の既存ACK200方針は維持するため、台帳障害時の耐久保存は保証できない。実際の投稿再取得、再判定、状態遷移、通知側の冪等性、初期化・外部連携障害の記録は後続。異なる処理経路間での重複排除は行わない。

### バッチ未解決レコードの単件再判定プレビュー

```bash
npx aws-cdk@2 synth -c includeUnresolvedLedger=true -c includeUnresolvedPreview=true
```

初期状態ではプレビューも無効。台帳を選択しない場合のプレビュー選択はエラーになる。プレビュー選択時だけLambda Eに当該テーブルの `dynamodb:GetItem` を追加する。Scan、UpdateItem、DeleteItem、他テーブルへのアクセスは付与しない。

運営の許可済み検証環境にデプロイし、Bedrock実推論が可能になった後、Lambda Eに本人が明示的に指定する台帳のレコードID（64桁のSHA-256）1件を以下の形式で渡す。実行権限は従来のLambda E呼出主体に限定し、公開APIは増設しない。

```json
{"mode":"preview_unresolved","record_id":"<実際の64桁レコードID>"}
```

台帳を強い整合性のGetItemで読み、PENDING状態とレコードのハッシュを照合する。今回はバッチ由来のレコードのみ対象。リアルタイム監視はワークスペース固有ルールを使うため、同じ文脈が保証できず `HOLD_NON_BATCH` とする。ワークスペースを認証照合した上でSlack履歴から対象時刻を指定して1件取得し、投稿版を判定前後で照合する。別投稿・版不明・編集・取得不能は採用しない。スレッド返信など履歴APIで取得できない投稿は未確認扱い（削除確定ではない）。判定結果は現在のモデル・共通条文で再評価した参考値であり、当時のモデルやプロンプトとの完全一致は保証しない。

結果は `VERDICT_PREVIEW`、`STALE`、`UNAVAILABLE`、`UNRESOLVED` 等の状態と判定値のみ。投稿本文・ID・推論理由・生の例外は応答に含めない。台帳はPENDINGのまま維持し、通知・Notion更新・自動再処理・既存の違反解除は行わない。再判定の同時実行や繰返し呼出による推論重複は今回防止しない。Slackは判定前後に照合するが、後続編集との原子的な排他は保証しない。

参考: [Slack conversations.history](https://docs.slack.dev/reference/methods/conversations.history/)、[DynamoDB GetItem](https://docs.aws.amazon.com/amazondynamodb/latest/APIReference/API_GetItem.html)。

### デプロイ前のオフライン検査

`infra/` から、分離したPython環境で `requirements.txt` と `requirements-dev.txt` をインストールする。

```bash
python -m pytest tests/ -q
# CloudFormationテンプレートの生成のみ。bootstrap/deployは行わない。
npx aws-cdk@2 synth
```

CLIを使わないローカル検査の場合は `CDK_OUTDIR` を新規の出力先に指定して `python app.py` でも合成できる。テンプレート生成はAWSでの作成権限、Dockerイメージのビルド・push、実際のAPI接続を保証しない。

### 講座環境の確認・停止条件

CloudShellの本人のStudent認証で、対象アカウント・講座指定リージョンを確認する。CloudShellの初期リージョンだったシドニー（ap-southeast-2）のNova Micro/Liteは利用可否APIが許可を返したが、実推論は日次トークン制限により拒否された。Service Quotas一覧もSCP明示拒否。上限値・残量・解除時刻は未確認。東京（ap-northeast-1）とシドニーの両方で標準名のCDKToolkitとbootstrapバージョンパラメータが見つからなかった。本人確認により講座指定の構築先は東京（ap-northeast-1）に確定。infra/app.pyも東京に固定し、アカウントはCDK認証環境から取得する。別リージョンや別アカウントによる制限の迂回は行わない。

```bash
aws sts get-caller-identity
# 講座指定の東京リージョン
REGION=ap-northeast-1
export AWS_REGION="$REGION" AWS_DEFAULT_REGION="$REGION"
aws cloudformation describe-stacks --stack-name CDKToolkit --region "${REGION:?set the approved region}" --query 'Stacks[0].{Name:StackName,Status:StackStatus}'
aws ssm get-parameter --name /cdk-bootstrap/hnb659fds/version --region "$REGION" --query 'Parameter.Value' --output text
```

`aws iam list-policies --scope Local --query 'length(Policies)'` の結果は0。現時点では講座専用のカスタマー管理実行ポリシーが確認できない。標準CDK bootstrapの既定AdministratorAccessは使用せず、講座が認めるCloudFormation実行ポリシーまたは既存の実行ロールを確認する。Studentポリシーを無断で複製したり、権限を広げるポリシーを作成したりしない。

一覧・参照操作の成功は作成権限を意味しない。講座で許可されたbootstrap、デプロイ実行ロール、IAM、アセット保存先、費用枠を確認するまで `cdk bootstrap` / `cdk deploy` を実行しない。共有環境・既存スタックに対して勝手に更新しない。秘密情報をGitHub、評価原票、チャット、CloudFormation出力へ記録しない。Slack/Notion連携は自分の検証環境のみ。

東京のNova Micro/Liteは利用可否APIでAUTHORIZED/AVAILABLEを確認済み。東京Nova Microへの最小Converse試験はアカウント確認中のAccessDeniedExceptionで拒否されたため、推論を停止した。運営による解消確認まで再試行・別リージョンでの迂回は行わない。

Lambda Aの既存30秒タイムアウトと同期イベント処理は今回維持した。推論時間・Slackの応答期限・未解決の耐久保存/再処理は別途検証する。実測ベースラインと実環境のE2Eは未実施。

CloudFormation実行権限とbootstrapの分離は [権限設計レビュー案](deployment-permission-plan.md) を参照。これは運営確認用であり、付与・デプロイ済みのポリシーではない。

Dockerと東京デプロイの事前確認は [構築準備手順](deployment-runbook.md) を参照。
