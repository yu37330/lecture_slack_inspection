# evals — 違反検知の評価（promptfoo）

本番の判定のコード（`lambda/app_inspect/services/violation_detector.py` の `ViolationDetector`）を、そのまま [promptfoo](https://promptfoo.dev) から呼んで評価します。
プロンプトだけを評価するのではなく、本番と同じ 2 段の判定（Decisions API → 条文の選択、失敗時の予備経路）を通すので、評価の結果がそのまま本番の判定の精度になります。

- 対象の方式: `decisions`（新方式・本番）、`luna`（予備経路だけ）、`llm_score`（旧方式）。新しい方式（例: Amazon Bedrock）を `ViolationDetector` に足せば、同じ評価をそのまま流せます（下の「新しい方式を評価する」）
- データ: 発注書 PJT04 の評価用データセット（架空の投稿 354 件。6 言語の対訳と言語混在）。**リポジトリには置きません**

---

## 何を計測するか

すべて言語別（ja・en・zh・ar・fr・sw・言語混在）と全体の両方で出します（`summarize.py`）。

| # | 指標 | 定義 |
|---|---|---|
| 1 | **取りこぼし**（最優先） | 警告すべき投稿を「違反なし」とした件数。再現率 = 正しく警告した件数 ÷ 警告すべき投稿の件数 |
| 2 | **誤検知** | 警告しない投稿を「違反」とした件数。適合率 = 正しく警告した件数 ÷ 通知の件数。通知の件数も出す |
| 3 | F1 | 再現率と適合率の調和平均 | 1 つの数で比べるときの参考 |
| 4 | **判定の失敗** | 判定の段が例外・スロットリング・時間切れで結論を出せなかった件数。**取りこぼしと混ぜずに別に数える**。「失敗を取りこぼしに数えた再現率」（最悪の値）も並べる。判定の方法（予備経路に切り替わった件数）と Decisions API の応答コードも出す |
| 5 | 条文の一致 | 正しく警告した投稿のうち、条文が正解と一致した割合 |
| 6 | **言語の間の一致** | 同じシナリオ（6 言語の対訳）で、判定が全言語でそろった割合と、分かれたシナリオ |
| 7 | 判定の安定性 | 同じデータを複数回（`--repeat 3`）判定し、毎回同じ判定になった割合と、回ごとの再現率・適合率 |
| 8 | 判定時間 | 1 投稿の判定時間の中央値・95 パーセンタイル・最大 |
| 9 | 費用 | 1 投稿あたりの平均（トークン数から計算）。警告した投稿と警告しない投稿に分け、**本番の違反の割合（1%・5%）に直した値**と月 3 万投稿の月額も出す |
| 10 | 区分ごとの内訳 | 投稿の種類（`category`）・難しさ（`degree`）・意図（`intent`）・表記（`noise`）・長さ（`length`）ごとの取りこぼし・誤検知・失敗 |

あわせて、間違えた投稿の id ごとに、警告の確率（P(warn)）と条文の候補の上位 3 つを出します。新方式は「違反なし」と判定すると条文を付けない（`article_id` が `null`）ので、取りこぼしの分析には Decisions API の条文の候補を使います。

件数が少ない（6 言語それぞれ 58 件、警告すべきは各 25 件）ので、**率と件数を必ず並べて**報告してください（見逃し 1 件で再現率が 4 ポイント動きます）。

単価（USD / 100 万トークン）は `docs/research/20261013_detection_model_migration.md` の 6.2 の値です（`promptfoo/harness.py` の `PRICES`）。

---

## 構成

```
evals/
├── README.md               # この文書
├── PLAN_new_eval.md        # 作り直しの計画と引継ぎ
├── package.json            # promptfoo（版を固定）
└── promptfoo/
    ├── promptfooconfig.yml # 評価の設定（プロバイダー・アサーション）
    ├── provider.py         # promptfoo の Python のプロバイダー。ViolationDetector で 1 投稿を判定する
    ├── harness.py          # 判定を呼ぶ共通の部分（記録・再試行・失敗の印・費用）
    ├── load_dataset.py     # データセット（CSV / JSONL）→ promptfoo のテストケース（YAML）
    ├── summarize.py        # promptfoo の結果 → 言語別の指標
    ├── datasets/           # 変換したテストケース（.gitignore 済み。commit しない）
    └── output/             # 結果（投稿の本文を含む。commit しない）
```

---

## 準備

`lecture_slack_inspection/` で。

```bash
# 1. promptfoo（Node.js 18 以上）
cd evals && npm install && cd ..

# 2. Python（判定のコードの依存。uv の例。venv と pip でもよい）
uv venv --python 3.12 evals/.venv
uv pip install --python evals/.venv/bin/python -r lambda/requirements.txt pyyaml

# 3. OpenAI の API キー（環境変数）。本番用のキーは使わない
export OPENAI_API_KEY=sk-...
```

API キーは環境変数 `OPENAI_API_KEY` から読みます（無ければ、リポジトリの `.env` の `LLM_API_KEY`）。キーをファイルに書いて commit しないでください。

### データセット

配布版の CSV と JSONL は同じ 354 件（警告対象 153 件・警告不要 201 件）です。追加 JSON の 16 件は今回確認した配布版にすでに含まれるため、重複して追加しないでください。開発・独立評価用に分ける場合は `scenario_id` 単位で対訳を同一グループに保持します。データと変換結果は Git 管理外に置きます。

配布されたデータセット（`eval_posts.csv` または `eval_posts.jsonl`）を手元に置き、テストケースに変換します。条文の ID が `lambda/common/data/articles.json` に無いと止まります。

```bash
cd evals/promptfoo
../.venv/bin/python load_dataset.py <データセットのパス>/eval_posts.jsonl
# → datasets/testcases.yaml（354 件）
```

---

## 実行

```bash
cd evals/promptfoo
export PROMPTFOO_PYTHON=$PWD/../.venv/bin/python   # 判定のコードの依存が入った Python
export PROMPTFOO_DISABLE_TELEMETRY=1

# 1 回だけ
npx promptfoo eval --no-cache -o output/results.json

# 安定性も測る（同じデータを 3 回。費用は 3 倍）
npx promptfoo eval --repeat 3 --no-cache -o output/results.json

# 試しに先頭の数件だけ
npx promptfoo eval --filter-first-n 5 --no-cache -o output/smoke.json
```

- `--no-cache` を付ける（同じ投稿の 2 回目以降も実際に判定させるため）
- 同時に判定する数は `promptfooconfig.yml` の `workers`（既定 4）。スロットリング（429）が多いときは下げる
- 方式を替えるときは `promptfooconfig.yml` の `config.mode`（と `model`）を変える。複数の方式を並べて比べるなら、`providers` に `label` を変えて並べる
- `--share` は使わない（結果に投稿の本文が入るため、外部に送らない）
- 費用は実行時のモデル、トークン数、再試行回数、適用単価により変わります。集計時には実測使用量と単価を記録してください。

### 結果の見方

```bash
# 言語別の指標（Markdown）。--csv で言語別の表を CSV にも書く
../.venv/bin/python summarize.py output/results.json --csv output/summary.csv

# 1 件ずつの判定を画面で見る
npx promptfoo view
```

- promptfoo の合否（`Detection`）は「違反かどうかの一致」。判定の失敗は不合格になり、理由に「判定の失敗」と出る。**集計（`summarize.py`）では、失敗を取りこぼしと分けて数える**
- `Article` は参考の指標（合否に入れない）。正しく警告した投稿だけを見る

---

## 判定の失敗と再試行の扱い

- 本番のコードは、判定の段が失敗すると黙って「違反なし」を返す（理由は「LLM判定エラー」で始まる）。評価ではこれを「判定の失敗」とし、`harness.py` が最大 2 回まで判定し直す。それでも失敗したものは `error` として記録する
- Decisions API が一時的なエラー（429・500・502・503・504）を返したときは、予備経路に切り替える前に、同じ経路で最大 3 回再試行する（`Retry-After` があればその秒数、無ければ 3 秒待つ）。評価の結果が API の混雑に左右されないようにするため。503 は OpenAI の資料で「Model temporarily overloaded」（https://developers.openai.com/api/docs/guides/error-codes ）
- **本番のコードは再試行しない**（すぐ予備経路に切り替える）。評価の結果は「API が混雑していないとき」の精度で、本番では混雑の分だけ予備経路での判定が混ざる（課題 ISS-33）

---

## 新しい方式を評価する（例: Amazon Bedrock）

1. `ViolationDetector` に方式を足す（`DETECTION_MODE` の値を増やす）。今の方式は消さない（既存のテストが OpenAI のクライアントを差し替えて動くため）
2. `promptfoo/harness.py` の `MODELS` に方式と既定のモデルを足す。OpenAI 以外のクライアントを使う場合は、`get_client()` と呼び出しの記録（トークン数・時間）、`PRICES` も足す
3. `promptfooconfig.yml` の `providers` に、その方式の行を足す（`label` で区別する）
4. 同じデータセット・同じ指標（`summarize.py`）で、今の方式と比べる

---

## 注意

- データセットと結果（`datasets/`・`output/`）は commit しない。結果には投稿の本文が入る
- 評価に使う API キーは開発用のものにする（本番用のキーを使わない）
- このデータセットに合わせて判定方針を調整しすぎると、未知の投稿での精度が下がる（過学習）。データを開発用と評価用に分ける、別の投稿を足して確かめる、などをする
- プロンプトは作業ツリーの版を読む（書き換えた改善がそのまま評価される）。commit 済みの版で評価したいときは、`promptfooconfig.yml` の `config` に `prompts_from_head: true` を書く（このリポジトリでは、作業ツリーの `judge_violation.txt` が壊れていることがある。ISS-22）


## PJT04: Bedrock版ベースライン（経路B）

既存の判定プロンプト・全条文・warn/safe判定・候補条文選択を維持し、OpenAI接続のみをBedrock Converseへ移植しました。Nova初代のネイティブ構造化出力には依存せず、JSON Schemaを出力指示に付加してローカル検証します。温度0、最大出力1024 tokens、SDKの暗黙再試行なし。評価harnessは初回を含め最大3試行し、全呼出しの使用量・所要時間・失敗を記録します。モデル自身の出力を確率とみなさず、既存経路Bのconfidence値は固定値のままです。

### 実行条件

- 発注者から付与された講座用AWSアカウント・リージョン・モデル権限のみ使用する。個人や勤務先のAWS環境を暗黙に使用しない。
- `BEDROCK_EVAL_MODEL_ID` に許可されたモデルIDまたは推論プロファイルを指定。リージョンとSDK認証チェーンを実行前に確認する。OpenAI APIキーは不要。
- 最初に少数のsmoke評価を行い、正常なJSON、使用量、エラー数を確認してから全件を実行する。
- モデル別に別ファイルへ出力する。既存集計器は複数providerを同一runに混ぜる想定ではないため、MicroとLiteを1回の設定に並べない。
- データ、変換結果、評価生出力はGit管理外に置く。Promptfooの外部共有機能は使用しない。
- 費用は、検証済みの実行リージョン・モデルのオンデマンド単価（USD/100万トークン）を `BEDROCK_PRICES_JSON` に設定した場合のみ計算する。形式は `{"region":{"model_id":{"in":数値,"out":数値}}}`。単価が不明、トークン情報欠損、キャッシュ使用時はnull（未確定）で記録する。金額を0で補完しない。

### 評価コマンド例（Bash）

以下は講座の権限・モデル利用条件確認後に実行する例。モデルIDは許可された値に置き換えること。

```bash
cd evals/promptfoo
export PROMPTFOO_PYTHON="$PWD/../.venv/bin/python"
export PROMPTFOO_DISABLE_TELEMETRY=1
export AWS_PROFILE="<講座用profile>"
export AWS_DEFAULT_REGION="<許可リージョン>"
export BEDROCK_EVAL_MODEL_ID="amazon.nova-micro-v1:0"
npx promptfoo eval -c promptfooconfig.bedrock.yml --no-cache --max-concurrency 1 --filter-first-n 5 -o output/bedrock-micro-smoke.json
# smoke正常・利用枠確認後のみ、全件実行
npx promptfoo eval -c promptfooconfig.bedrock.yml --no-cache --max-concurrency 1 -o output/bedrock-micro-b0.json
../.venv/bin/python summarize.py output/bedrock-micro-b0.json --csv output/bedrock-micro-b0.csv
export BEDROCK_EVAL_MODEL_ID="amazon.nova-lite-v1:0"
# Liteも少数smoke・権限確認後に全件比較
```

Windowsでは環境変数をPowerShellの `$env:変数名 = "値"` で設定し、Pythonパスを `../.venv/Scripts/python.exe` とする。

### アプリ実装と残課題

`DETECTION_MODE=bedrock`、`BEDROCK_MODEL_ID` によりSlack監視Lambdaの実装を切り替える。既定モードは変更していない。CDKパラメータ・IAM権限・Lambdaタイムアウト・実環境へのデプロイは別途確認が必要であり、この移植時点では実デプロイしない。既存の条文選択フォールバックはベースラインのため維持し、その失敗は評価原票に残す。判定不能時の通知・再試行設計と本番耐障害性は後続の改善対象とする。模擬テストの合格は実モデル精度の証明ではない。


### B0の完全性検査（単一モデル・1回）

全件測定時は集計の前に、変換済みテストケースと実行原票を照合してください。欠落・重複・本文/ラベルの不一致・モデル/リージョン混在・判定不能を区別します。費用が不明でも分類の測定結果は残しますが、全体費用は未確定とします。

```bash
../.venv/bin/python validate_bedrock_run.py \
  --dataset datasets/testcases.yaml \
  --results output/bedrock-micro-b0.json \
  --model "$BEDROCK_EVAL_MODEL_ID" \
  --region "$AWS_DEFAULT_REGION" \
  --report output/bedrock-micro-b0-validation.json
```

検査の終了コード0は、入力・モデルの整合性と判定の完全性を意味し、精度目標の達成を意味しません。終了コード1なら欠落や判定失敗を解消・再評価し、成功事例だけを正式比較しないこと。smoke試験の場合は実際に使用した部分集合を `--dataset` に渡します。評価の結果ファイルと配布データは公開せず、必要な集計のみ報告してください。

### AWS認証の準備

講座のAWS接続手順に沿い、講座用の一時認証情報またはプロファイル、リージョンと利用可能なモデルIDを設定してください。認証情報はコミット・チャット貼付・評価原票への書き込みを行わないこと。実行前に講座のAWSアカウントであることをSTS GetCallerIdentity等で照合します。AWS CLIは必須ではなく、boto3 SDKの認証チェーンも利用できます。


### 改善実験用のシナリオ分割（PJT04）

公式比較は配布354件をそのまま使用する。改善の探索・校正・検証では、同じ元投稿の6言語対訳を分離しない。固定seed `pjt04-v1-20261202`、対訳/混在の区分、二値正解ラベルだけで決定し、モデル予測を使用しない。少数の言語混在事例は各splitの陽性・陰性を確保するために調整する。

```bash
../.venv/bin/python split_pjt04_dataset.py --dataset datasets/testcases.yaml --output datasets/split-v1
../.venv/bin/python split_pjt04_dataset.py --dataset datasets/testcases.yaml --output datasets/split-v1 --verify
```

元データと3分割、manifestのSHA-256で再現性を確認する。既存分割を上書きしない。データ・ID・本文を公開Gitに追加しない。検証結果は改善候補の選択に使わない。公式全件ベースラインの測定は必要だが、その誤判定原票を探索時に全件参照しない。公式ベースラインから開発分割の原票のみを抽出して原因分析に使い、校正・検証の原票は分離管理する。

この分割は性能を見ない分割であり、配布データ全体は既に確認済みなので完全な盲検ではない。独自の未知事例を別途作成・固定し、選定後の候補を評価する。対訳の意味等価性や意味的な近似重複は自動検査だけでは保証しない。検証分割の言語別陽性数が少ないため、件数・分母・不確実性を併記する。


### 開発用212件の誤判定診断（PJT04）

正式な354件のベースライン原票は単一モデル・単一実行のものを保全する。改善仮説の検討では、固定済みの開発分割だけを抽出して診断する。以下の処理はAWSを呼び出さない。校正・検証分割の予測値は診断・レビュー候補に使わない。

```bash
../.venv/bin/python diagnose_pjt04.py --dataset datasets/testcases.yaml --split datasets/split-v1 --baseline output/bedrock-micro-b0.json --model "$BEDROCK_EVAL_MODEL_ID" --region "$AWS_DEFAULT_REGION" --output output/dev-diagnostic-b0.json
```

- 公式原票のID集合、固定分割の再計算、開発原票のモデル・リージョン・正解ラベルを確認する。
- 言語、正解条文、難易度、カテゴリ、意図、ノイズ、長さ別の混同行列・分母・率を出す。
- 判定不能は独立に計数し、保守的再現率と成功例の再現率を区別する。条文の正解率は真陽性内と陽性全体の双方を出す。
- 対訳の全言語正解、全言語誤り、不一致、判定不能を分ける。言語間一致を正確性と混同しない。
- 見逃し、陽性の判定不能、誤検知、陰性の判定不能、条文誤りの順にレビュー候補を出す。真の原因は個別の検討で確かめる。
- 同じ開発分割で候補を評価した原票がある場合は `--candidate output/candidate-dev.json --candidate-model MODEL --candidate-region REGION` を追加する。改善・新規見逃しと誤検知を対応比較する。未解決がある場合は増減・非悪化判定を未確定とする。

出力には開発用ケースのIDが含まれるため、Git除外済みの `evals/promptfoo/output/` またはリポジトリ外に保存する。既存レポートの上書きは禁止する。原票ハッシュは来歴の固定にだけ使用する。開発用の対応比較は観測結果であり、統計的非劣性・未知事例への汎化を証明するものではない。正式354件の評価と独立検証は別途実施する。


### 開発時の統計比較と未知事例評価

候補の原票を指定した開発診断では、同じシナリオを単位とする対応付きブートストラップ（2000回・固定seed）によるRecall差/FPR差と探索的95%区間を出力します。陽性シナリオ内のいずれかの言語で見逃した群も対応比較します。未解決、少数群、分母0、退化区間を明示し、統計的非劣性や安全性の保証とは扱いません。

独立評価の規模・データ管理・カバレッジ・実験順序は [未知事例評価計画](../docs/pjt04/independent-evaluation-plan.md) を参照してください。新規評価本文・正解は未確定です。公式354件の比較を維持し、最終評価データは開発から分離します。


### 開発用ストレス事例・改善仮説の抽出

`stress_dev_cases.json` は開発用に新規作成した日英対照例12組×2変形×2言語＝48件（言語別評価ペア24組）。規約の内容ハッシュを固定し、否定、引用/報告、質問/実行、書式/口語、判定指示混入、規約境界の6種類を扱う。ラベル・翻訳は暫定で独立確認未実施。配布データの転載ではなく自作の架空例であり、独立最終評価に使用しない。

```bash
../.venv/bin/python stress_dev.py --dataset datasets/stress-dev-v1.yaml
# 講座AWS接続後は、独立したPromptfoo設定で tests の参照先を
# datasets/stress-dev-v1.yaml に変更し、モデル別に実測する。
../.venv/bin/python stress_dev.py --dataset datasets/stress-dev-v1.yaml --results output/stress-dev-b0.json --model "$BEDROCK_EVAL_MODEL_ID" --region "$AWS_DEFAULT_REGION" --output output/stress-dev-analysis.json
```

対照ペアの両方正解、期待関係一致、元の投稿が正解だった場合の変形後の失敗、見逃しを区別する。未解決のある集計は率を確定しない。意味的な等価性と正解ラベルを人手で確認してから改善効果を判断する。

通常の開発診断CLIには `baseline_hypotheses` が追加される。照合済みの開発結果から、判定不能、条文別見逃し、対訳間の見逃し差、誤検知、条文選択誤りに対応する実験仮説を抽出する。件数と元投稿群数、分母、変更する一要因、主要指標を出す。優先順は設計上の提案であり、原因の確定・LLMによる実験・自動採用は行わない。検証用原票は候補選定に使わない。

独立最終評価データ（計画上は120元投稿・6言語720件）は、開発担当から分離した作成・レビューが必要。この48件や模擬原票で代替しない。


### 改善実験の計画と制約付き候補比較

`experiment_selection.py` は正式ベースライン原票を固定devへ絞り、前段の改善仮説から実験候補族を作ります。候補の変更要因・評価指標・データハッシュ・モデル/リージョン・基準原票・資源上限を計画に記録します。以下はAWS認証後、実原票を取得した場合の例です。

```bash
../.venv/bin/python experiment_selection.py --dataset datasets/testcases.yaml --split datasets/split-v1 --baseline output/bedrock-micro-b0.json plan --model "$BEDROCK_EVAL_MODEL_ID" --region "$AWS_DEFAULT_REGION" --evidence-kind declared_live --output output/experiment-plan.json
```

表示されたplan SHAを候補実行前に別途記録してください。候補ごとの具体的なコード・プロンプト差分、推論設定、価格版と実行来歴は別途固定し確認する必要があります。この計画は候補実行や変更そのものを自動化しません。実験候補の原票は同一dev・同一モデル/リージョンの単一変更比較として生成し、次のように渡します（IDは計画で提示されたもののみ）。

```bash
../.venv/bin/python experiment_selection.py --dataset datasets/testcases.yaml --split datasets/split-v1 --baseline output/bedrock-micro-b0.json select --plan output/experiment-plan.json --expected-plan-sha256 "$PLAN_SHA" --candidate H02_RULE_COVERAGE=output/candidate-h02-dev.json --output output/selection.json
```

全体・言語別の見逃し増加をFAILとし、未解決や費用/時間欠損をHOLD、不一致原票をINVALIDとします。未解決があっても確定した見逃し悪化はFAILに残します。費用/時間上限は計画作成時のみ任意で設定できます。誤検知件数、最弱言語のRecall、推定総費用、判定p95の4目的で非支配集合を求め、F1だけの比較結果も併記します。候補未完なら既知の非支配集合を表示しても最終選定はHOLDです。

開発分割の観測値を比較する仕組みであり、候補設定の真正な事前登録や実推論を証明しません。`--evidence-kind synthetic` は模擬検証専用、`declared_live` は呼出し側の申告であり独立認証済みの意味ではありません。価格の妥当性・実行設定の証跡・重大ケース・校正・独立最終評価を別途確認し、デプロイや本採用を自動化しません。


### 固定プロンプト候補とオフライン実行

`frozen_experiment.py` は実験計画から、基準B0と各改善仮説の候補プロンプトを固定します。既存ファイルや本番設定を書き換えず、判定器インスタンスごとに専用の読み込み関数を渡します。自作対比例の追加は対応する誤検知カテゴリがある場合に限定します。未対応カテゴリや実行経路の障害はNEEDS_DESIGNとし、その他もレビュー待ちです。

```bash
python frozen_experiment.py --dataset datasets/testcases.yaml --split datasets/split-v1 --baseline output/bedrock-micro-b0.json --plan output/experiment-plan.json --expected-plan-sha256 "$PLAN_SHA" prepare --output output/frozen-bundle.json
```

表示されたbundle SHAを記録します。計画、データ、規約内容、元プロンプト・変更候補、関係コードの内容ハッシュ、モデル・リージョン・推論設定を保存し、実行時に再計算します。変更は1ファイルだけです。基準原票の過去の実行設定は遡って証明できないため、実比較では固定条件でB0を再測定してください。

現時点の実行入口は合成fixture専用です。`synthetic` の計画と、開発用の全ケースIDに対してConverse応答を順に指定したJSON（schema: pjt04-synthetic-converse-v1、cases: ID -> [{payload: JSON object}, ...]、通信失敗は {failure: true}）が必要です。

```bash
python frozen_experiment.py --dataset datasets/testcases.yaml --split datasets/split-v1 --baseline output/synthetic-b0.json --plan output/synthetic-plan.json --expected-plan-sha256 "$PLAN_SHA" simulate --bundle output/synthetic-bundle.json --expected-bundle-sha256 "$BUNDLE_SHA" --candidate H03_MULTILINGUAL --script output/synthetic-script.json --output output/synthetic-candidate.json
```

実際の判定器とBedrock互換層を通し、要求のハッシュだけを記録します。予定外・不足・余剰の応答を拒否します。模擬原票はsyntheticと明示し、実費用・実遅延はnullにします。明示的にsyntheticとされた原票はdeclared_live計画に利用できません。ハッシュは内容整合性の検査であり、署名・実サービス利用の真正性の証明ではありません。ライブ実行入口、候補の独立レビュー、予算・権限確認、実際のB0/候補の比較と最終採用は未実施です。出力はGit除外領域かリポジトリ外に置きます。


### Evaluation Studio（ローカル読取専用）

固定分割・基準原票・計画SHA・候補原票を照合し、診断、統計評価、候補選定を再計算して静的HTMLに出力します。ブラウザからの実験実行、外部通信、投稿本文・ケースIDの表示はありません。候補の未完・無効状態や費用未確定をそのまま表示します。

合成デモ（AWS認証不要、実モデルの精度を示すものではない）:

```bash
cd evals/promptfoo
python studio_demo.py --output output/studio-demo.html
```

正式な実行原票を取得した場合（開発分割の分析のみ）:

```bash
python evaluation_studio.py --dataset datasets/testcases.yaml --split datasets/split-v1 --baseline output/bedrock-micro-b0.json --plan output/experiment-plan.json --expected-plan-sha256 "$PLAN_SHA" --candidate H02_RULE_COVERAGE=output/candidate-h02-dev.json --output output/studio.html
```

生成ファイルをブラウザで開きます。既存ファイルは上書きしません。出力はGit除外済みoutput配下またはリポジトリ外。合成結果と申告ライブ原票を明示的に区別します。原票からの再計算と内容ハッシュ照合は実行設定の真正性・独立最終評価・本番採用を証明しません。各言語の統計区間は開発上の探索値です。


### PJT04 Adaptive Router（保存原票によるオフライン比較）

`adaptive_router_pjt04.py` はMicroとLiteの個別判定原票を使い、Micro誤り・Lite正解の救済可能性を学習する。正解・言語ラベル・Liteの予測・自己申告confidenceは経路選択時の特徴に含めない。本文の長さ、疑問符、引用符、URLらしい文字列、Micro確定判定を使用する。

- devで正則化ロジスティック回帰を学習。救済ラベルに変化がないときは再判定なしとする。
- calibrationで固定閾値候補から、全体/言語別FN非増加と追加判定率上限を満たすものを比較し、FP・FN・追加判定数の順で選択する。
- policy SHAを固定してtestを評価する。Micro単独、Lite単独、学習型、同追加判定数の疑問符優先ルール、ランダム50反復を比較する。
- Lite置換の品質条件（全体・言語別FN非増加、全体FP非増加）はMicro非悪化と区別する。費用はMicro全件と選択Liteの使用量に基づく原票推定値の和。時間は各投稿の逐次処理時間の再生推定であり、実cascade測定ではない。欠損費用・時間はnull。
- 追加判定率35%は暫定的な実験条件であり、オンライン予算制御ではない。testの判定結果を学習・再選定に戻さない。実運用、重大ケース、独立最終評価は別工程。

講座用AWSで両モデルの全件原票を取得した後に実行する例（モデルID・リージョンは許可された実値を指定）:

```bash
python adaptive_router_pjt04.py --dataset datasets/testcases.yaml --split datasets/split-v1 plan --micro-model "$MICRO" --lite-model "$LITE" --region "$REGION" --evidence-kind declared_live --output output/router-plan.json
```

出力されたplan SHAを固定する。モデルごとに全件原票を分割し、学習工程にはdev/calibrationのファイルのみを渡す。

```bash
python adaptive_router_pjt04.py --dataset datasets/testcases.yaml --split datasets/split-v1 partition --plan output/router-plan.json --plan-sha256 "$PLAN_SHA" --receipt output/bedrock-micro-b0.json --role micro --partition dev --output output/router-dev-micro.json
```

同様にcalibration/testとLiteの原票を用意する。test原票は最終評価担当に分離する。

```bash
python adaptive_router_pjt04.py --dataset datasets/testcases.yaml --split datasets/split-v1 fit --plan output/router-plan.json --plan-sha256 "$PLAN_SHA" --dev-micro output/router-dev-micro.json --dev-lite output/router-dev-lite.json --calibration-micro output/router-calibration-micro.json --calibration-lite output/router-calibration-lite.json --output output/router-policy.json
```

policy SHAを記録し、固定後にevaluateコマンドへ同じdev/calibration原票と `--policy`、`--policy-sha256`、`--test-micro`、`--test-lite` を渡す。結果には開発/校正/検証の原票ハッシュ、比較指標・群単位の探索的区間を保存する。結果のscopeはoffline replayであり、本採用を自動化しない。模擬原票には `synthetic: true` が必須で、申告ライブ原票との混在を拒否する。保存済み原票のハッシュ照合は真正な実行条件・実際の請求を証明しない。StudioへのRouter結果表示とライブ経路は未接続。


### Evaluation Studio: Adaptive Router専用ページ

固定testの結果を開発用Studioへ混ぜないため、同じ画面設計のRouter専用HTMLを生成する。既存の `evaluation_studio.py` は開発用のまま維持。Routerのplan/policyのSHA、dev/calibration/testの原票から再計算し、Micro/Lite単独、固定ルール、学習型、ランダムの比較、言語別FN、校正閾値、費用・逐次p95の再生推定、群単位の探索的区間を表示する。本文・選択IDを表示せず、ネットワーク・実行ボタンを持たない。欠損原票、改変されたpolicyは出力前に拒否する。

```bash
python router_studio.py --dataset datasets/testcases.yaml --split datasets/split-v1 --plan output/router-plan.json --plan-sha256 "$PLAN_SHA" --policy output/router-policy.json --policy-sha256 "$POLICY_SHA" --dev-micro output/router-dev-micro.json --dev-lite output/router-dev-lite.json --calibration-micro output/router-calibration-micro.json --calibration-lite output/router-calibration-lite.json --test-micro output/router-test-micro.json --test-lite output/router-test-lite.json --output output/router-studio.html
```

生成後は固定test結果を閲覧できる担当だけが開く。開発用の候補選定・再学習には戻さない。実cascade測定ではなく、費用が不明なら未確定である。

### 判定不能の扱い（耐障害性改善の第一段階）

従来、LLM判定失敗や判定器の例外を `is_violation=False` に変換すると、正常投稿として終了し、編集時には既存違反を解消扱いする可能性があった。今回、正常=False、違反=True、判定不能=Noneの3状態を区別する。既存の二値判定成功経路は変更しない。判定不能では、新規通知・違反解除を行わず、対象イベント識別子と未解決メトリクス、判定不能応答を記録する。ヘルスはエラーとし、投稿の先頭文字列のログ出力を除去する。バッチでは未解決数とタイムスタンプを返し、正常完了と区別する。

Slack Events APIの応答は既存の200 ACK方針を維持する。これは永続的な再処理キュー・再送・運営通知・冪等性の実装ではない。未解決の耐久保存・再処理、クライアント初期化障害や外部通知失敗、条文選択のフォールバック、実際のMicro/Lite cascadeと失敗時ポリシーは別途対策する。ライブ実行・AWSデプロイは未実施。
