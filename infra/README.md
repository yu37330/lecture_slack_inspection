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
| EnableReminderSchedule | `-c includeReminderRule=true` の場合のみ定義。既定 `false`。テスト用Slack/Notion環境の準備後にのみ有効化 |
| RemindScheduleMinutes | `-c includeReminderRule=true` の場合のみ定義。既定5分 |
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

初期構成では `EnableReminderSchedule`、`RemindScheduleMinutes` をデプロイパラメータに渡さない。既存スタックに初期構成を適用すると既存ルールや呼出許可が削除される可能性があるため、必ず差分を確認する。既存の定期実行構成を維持する場合は明示opt-inを使用する。

### デプロイ前のオフライン検査

`infra/` から、分離したPython環境で `requirements.txt` と `requirements-dev.txt` をインストールする。

```bash
python -m pytest tests/ -q
# CloudFormationテンプレートの生成のみ。bootstrap/deployは行わない。
npx aws-cdk@2 synth
```

CLIを使わないローカル検査の場合は `CDK_OUTDIR` を新規の出力先に指定して `python app.py` でも合成できる。テンプレート生成はAWSでの作成権限、Dockerイメージのビルド・push、実際のAPI接続を保証しない。

### 講座環境の確認・停止条件

CloudShellの本人のStudent認証で、対象アカウント・講座指定リージョンを確認する。CloudShellの初期リージョンだったシドニー（ap-southeast-2）のNova Micro/Liteは利用可否APIが許可を返したが、実推論は日次トークン制限により拒否された。Service Quotas一覧もSCP明示拒否。上限値・残量・解除時刻は未確認。東京（ap-northeast-1）とシドニーの両方で標準名のCDKToolkitとbootstrapバージョンパラメータが見つからなかった。これらは観測結果であり、構築先は講座指定を確認して確定する。別リージョンや別アカウントによる制限の迂回は行わない。

```bash
aws sts get-caller-identity
# REGIONは講座が指定するリージョンを設定してから実行する
aws cloudformation describe-stacks --stack-name CDKToolkit --region "${REGION:?set the approved region}" --query 'Stacks[0].{Name:StackName,Status:StackStatus}'
aws ssm get-parameter --name /cdk-bootstrap/hnb659fds/version --region "$REGION" --query 'Parameter.Value' --output text
```

一覧・参照操作の成功は作成権限を意味しない。講座で許可されたbootstrap、デプロイ実行ロール、IAM、アセット保存先、費用枠を確認するまで `cdk bootstrap` / `cdk deploy` を実行しない。共有環境・既存スタックに対して勝手に更新しない。秘密情報をGitHub、評価原票、チャット、CloudFormation出力へ記録しない。Slack/Notion連携は自分の検証環境のみ。

Lambda Aの既存30秒タイムアウトと同期イベント処理は今回維持した。推論時間・Slackの応答期限・未解決の耐久保存/再処理は別途検証する。実測ベースラインと実環境のE2Eは未実施。
