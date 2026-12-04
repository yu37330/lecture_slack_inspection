# PJT04 東京デプロイ準備手順

対象: 本人の講座AWSアカウント、東京 ap-northeast-1。運営の許可条件が最優先。
この手順は講座用検証環境の構築手順。全6業務LambdaのDocker実ビルドとimportは合格済み。AWSアカウント確認中の推論拒否は解消未確認。現在のStudent権限を使用する合成方式を追加し、標準の管理者権限付きbootstrapは使用しない。

## 1. 認証と既存環境（参照のみ）

Windows PowerShell（認証情報自体は出力しない）:

```powershell
$Region = 'ap-northeast-1'
$env:AWS_PAGER = ''
aws sts get-caller-identity --profile chatgpt --region $Region --query Account --output text
aws cloudformation list-stacks --profile chatgpt --region $Region --query 'length(StackSummaries[?StackStatus!=`DELETE_COMPLETE`])'
aws ecr describe-repositories --profile chatgpt --region $Region --query 'length(repositories)'
aws ssm get-parameter --profile chatgpt --region $Region --name /cdk-bootstrap/hnb659fds/version --query Parameter.Value
```

アカウントIDは講座の割当情報と本人が照合する。標準bootstrapパラメータがない場合も、独自設定の有無は運営に確認する。Student権限で実際に作成できることは読み取り結果から推定しない。

## 2. Docker実行環境

WindowsではDocker CLIが検出されなかった。本人が許可されたDocker Desktop/WSL2等のLinuxコンテナ環境、または講座指定の隔離Linux環境を準備する。管理者権限によるインストールやOS変更は自動実行しない。WindowsのAWS SSO認証ファイルやアクセスキーを別環境へコピーしない。

```text
docker version
docker info --format '{{.OSType}} {{.Architecture}}'
docker buildx version
```

Linuxコンテナのデーモン応答、空き容量、必要なネットワークが確認できた場合のみ、ローカルビルドへ進む。既存DockerfileはLambda Python3.12ベース、依存はlambda/requirements.txt。CDKの業務Lambdaは既定x86_64、Dockerアセットはlinux/amd64を明示する。

## 3. オフライン合成とローカルビルド

検証済みmainの固定コミットから作業する。仮想環境にinfra/requirements.txtとrequirements-dev.txtをインストールし、アプリとinfraのpytestを実行する。実AWS認証を使わないテストはダミー認証・外部APIモックを使用する。

```bash
cd infra
npx aws-cdk@2 synth
npx aws-cdk@2 synth -c includeUnresolvedLedger=true -c includeUnresolvedPreview=true
```

合成後、Dockerの起動前に実アセットを検査する。次のコマンドはinfraディレクトリで、依存を導入済みのPython環境から実行する。

```bash
python check_docker_assets.py --assembly cdk.out
```

6種類のアセットとLambdaハンドラの対応、東京リージョン、linux/amd64指定、追跡済みのソースファイル一覧・内容との一致を確認する。元のcheckoutをimport検索パスに加えず、各アセットのみからハンドラをimportする。認証情報は渡さずダミー認証を使用し、ネットワーク接続を監査フックで禁止する。これはホストPythonでの静的・import検査でありLinuxコンテナ内での実行確認ではない。追加・欠落・内容差異を検出した場合はビルドへ進まない。

CDKのDocker ignoreモードとlambda/.dockerignoreにより、Pythonキャッシュ・ローカル仮想環境・典型的な認証ファイルをステージングから除外する。ファイル名だけの除外は秘密の完全な検出ではないため、別途追跡済みソース自体の公開可否を確認する。初期構成とオプション構成のどちらでも検査する。

ローカルのDockerビルドはgitで追跡されたlambda配下だけを専用のクリーンな作業ディレクトリに取り出して行う。実評価データ、.env、認証情報、キャッシュをビルドコンテキストに含めない。例（クリーンなlambdaディレクトリをカレントにした後）:

```bash
docker buildx build --platform linux/amd64 --provenance=false --load -t pjt04-local:smoke .
docker run --rm --network none --entrypoint python pjt04-local:smoke -c 'from app_inspect.handler import lambda_handler; from app_batch.handler import lambda_handler; print("imports OK")'
```

これは統合イメージのローカルimport検査。CDKが生成する6種類のexclude付きアセットのビルド検査、ECR登録、実Lambda動作を保証しない。実際のCDKアセットはsynthのassets manifestのディレクトリとハッシュを確認し、同様の個別検査を行う。秘密情報をマウントしない。実際の外部API呼出しはしない。

## 4. CloudShellでの単件Docker実ビルド検査

AWS公式のDocker対応CloudShellを候補とする。東京の本人環境で `docker info`、`docker buildx version`、`df -h` を確認し、容量不足やデーモン障害の場合は停止する。既存コンテナ・キャッシュを一括削除しない。

GitHubの検証済みmainを新規ディレクトリにcloneし、対象コミットを確認してから以下を実行する（Python 3.12以上、Git、Linux amd64 Dockerデーモンが必要）。

```bash
python3 infra/smoke_docker_image.py --app app_batch
```

Gitの固定HEADから必要な追跡済みファイルのみを一時ディレクトリに取り出し、Lambda E相当（app_batch、app_inspect、common）のローカルイメージを1本ビルドする。作業コピーの未追跡ファイルや変更を使用しない。Lambdaの対応アーキテクチャを指定し、`--provenance=false` と `--load` を使用する。コンテナ内でネットワークを無効にして、ダミー認証でハンドラのimportだけを検証する。AWS API、Slack、Notionへの接続やハンドラ実呼出しは行わない。

成功時はJSONの `docker_build_verified=true`、`container_import_verified=true` を確認する。これは単一イメージのビルド/import確認であり、CDKのpublish、ECR push、AWS Lambda実行を保証しない。別のappを指定すれば残りのイメージも1本ずつ検証できる。検証用の固有イメージタグだけを削除し、共有キャッシュのpruneは行わない。ビルドキャッシュは残る可能性がある。容量が不足する場合は処理を停止する。

参考: https://docs.aws.amazon.com/cloudshell/latest/userguide/working-with-aws-cloudshell.html

## 5. 講座の既存Student認証情報によるCDK構築方式

講座の最終課題用CDK構築は許可されているが、IAMユーザーの作成は禁止。標準bootstrapの管理者実行ロールを作る必要はない。AWS公式の `CliCredentialsStackSynthesizer` を明示選択する。現在のStudent権限で全操作を行い、SCPやセッションポリシーを尊重する。権限拒否の場合は停止し、運営に確認する。独自の高権限実行ロール、別アカウント、別リージョンで回避しない。

```bash
cd infra
# S3/ECRだけの専用アセット格納先を合成（IAMロールなし）
npx aws-cdk@2 --app 'python course_assets.py' synth
# アプリは現在のCLI認証情報でデプロイする合成方式を明示選択
npx aws-cdk@2 synth -c courseCliCredentials=true
python check_docker_assets.py --assembly cdk.out
```

CDKのqualifierは `pjt04`。専用スタック `Pjt04AssetStaging` はS3バケット、S3のTLS強制ポリシー、ECRリポジトリだけ。IAMロール・IAMユーザー・KMSカスタマー鍵・SSMバージョンパラメータは作らない。S3は公開遮断・SSE-S3、ECRは非公開・AES256・タグ不変。ECRはAWS公式の同一アカウントLambda取得用リポジトリポリシーを使用。標準CDKToolkitの共有リソースとは独立した名称を使う。既存同名リソースを勝手に変更しない。

アセットの作成後、CloudShellで合成済みの検査を済ませ、初回は定期実行・DynamoDBなしの基本構成の変更セットを確認する。NotionDbIdには自分の検証DBを指定し、Bedrockモードを明示する。講座の実行許可と評価データの取扱いを尊重する。ECRのタグが既存の場合は上書きせず、デプロイを停止して内容を確認する。Dockerベースのタグは可変なので、実デプロイに使ったdigestは別途記録する。

検証が不要になったらアプリを先に削除し、専用格納先だけに残った必要不要のアセットを本人が確認して削除する。格納先スタックの削除は空のバケット・リポジトリを前提とし、自動で強制削除しない。既存のリソース、共有キャッシュには触れない。

公式: https://docs.aws.amazon.com/ja_jp/cdk/v2/guide/customize-synth.html

## 6. デプロイ前の承認ゲート

- 講座指定のサービス・費用枠を守る。現在のStudent認証情報を利用する方式を優先し、実際の作成権限を確認する。
- 標準bootstrapのAdministratorAccessは使わない。追加の実行ロールが必要な場合は運営承認を得る。
- 既存環境とアカウント/リージョンを照合。未確認のbootstrap・ロール作成・デプロイは実行しない。
- Tokyo Nova Microはモデル利用可否APIでは許可されたが、実Converseはアカウント確認中のAccessDeniedException。運営に状況を確認してから、許可された最小試験を実施する。別リージョンやアカウントで制限を回避しない。
- 差分・変更セットを確認して初期構成を構築し、Schedulerや台帳・プレビューは別の変更セットで検証。
- 自分の検証用Slack/Notionのみ。公式配布評価データや認証情報を公開しない。

具体的なロール・権限の設計候補はdeployment-permission-plan.md。実行用ポリシーは運営の条件確定後にレビューする。

公式参考:
- https://docs.aws.amazon.com/lambda/latest/dg/python-image.html
- https://docs.aws.amazon.com/cdk/v2/guide/bootstrapping-customizing.html
