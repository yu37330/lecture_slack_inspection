# PJT04 東京デプロイ準備手順

対象: 本人の講座AWSアカウント、東京 ap-northeast-1。運営の許可条件が最優先。
この手順は準備・オフライン確認用。AWSアカウント確認中の推論拒否、承認済みCDK実行ポリシー/ロールの未確定、Docker実機未確認が残る。リソース作成・権限変更・本番接続は行っていない。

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

## 4. デプロイ前の承認ゲート

- 運営が認めるCDK bootstrap実行主体・CloudFormation実行ポリシー・permissions boundary・費用枠を確定。
- 標準bootstrapのAdministratorAccessは使わない。承認されたmanaged policy ARNまたは講座指定テンプレートに従う。
- 既存環境とアカウント/リージョンを照合。未確認のbootstrap・ロール作成・デプロイは実行しない。
- Tokyo Nova Microはモデル利用可否APIでは許可されたが、実Converseはアカウント確認中のAccessDeniedException。運営に状況を確認してから、許可された最小試験を実施する。別リージョンやアカウントで制限を回避しない。
- 差分・変更セットを確認して初期構成を構築し、Schedulerや台帳・プレビューは別の変更セットで検証。
- 自分の検証用Slack/Notionのみ。公式配布評価データや認証情報を公開しない。

具体的なロール・権限の設計候補はdeployment-permission-plan.md。実行用ポリシーは運営の条件確定後にレビューする。

公式参考:
- https://docs.aws.amazon.com/lambda/latest/dg/python-image.html
- https://docs.aws.amazon.com/cdk/v2/guide/bootstrapping-customizing.html
