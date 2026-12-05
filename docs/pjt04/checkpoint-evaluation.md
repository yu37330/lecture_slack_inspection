# 中断・再開可能なBedrock評価（PJT04）

日次トークン枠が未確認の間は開始しない。基準B0の判定器・プロンプト・全31条文は変更しない。既存Promptfoo設定のアサーションをそのまま使う別経路。東京の直接推論Nova Liteに限定し、Microのクロスリージョン利用は条件確認まで保留する。

## 実行条件と制限

- 1ケースごとにSQLiteへSTARTEDを確定してから最大2回のConverseを呼ぶ。SDK再試行1回（初回のみ）、評価再試行0、逐次実行。1件目のAPI失敗・使用量欠損・第2段階の失敗・入力や版不一致で当該セグメントを止める。判定不能をsafeに変換しない。
- 成功例は再推論せず、同じケースID/本文/ラベル、モデル・リージョン・原本SHA、作業ツリーと依存版を照合する。全試行の使用量、呼出回数、推定費用、処理時間を残す。
- セグメントと全実験のConverse回数を制限する。ケース開始時に2回分を確保、完了後に実呼出記録に基づき不要分を返す。中断や不明な呼出証跡は2回を保守的に計上する。
- トークン・推定USDはケース境界での停止閾値であり、厳密な金額上限ではない。最大1ケース分の超過が起こり得る。単価は確認済みの入力・出力単価（USD/百万token）を両方指定する。未知・キャッシュ課金未評価は不明とする。既知の部分使用量・費用を残し、全体の請求額と混同しない。
- 別日・別セグメントで再開する場合、日次枠の回復を人が確認する。制限を迂回せず、自動再試行しない。全体の呼出上限を増やさない。予測・費用・遅延には再試行履歴を反映し、複数日にまたがる場合は単一時点の測定と区別する。
- 強制終了時の通信結果は不明である。STARTEDを自動再実行しない。旧プロセスが完全停止したことを確認してからrecoverし、消費不明の履歴を保全して明示再試行する。通信とDB書込を原子的に扱う保証・exactly-onceはない。
- 出力・DBは公開Gitの外に置く。ファイルは講座用データを含み得るので共有しない。通常のPromptfooキャッシュやクラウド共有を使わない。既存データの変更や上書きはしない。SQLite DBは一人のローカル実行用。DBや出力を手編集しない。ハッシュ・原票照合は署名による真正性の証明ではない。

## コマンド例（Bash）

以下は**講座の利用枠確認後のみ**。既存のPython 3.12環境・Promptfoo依存を使用。コード版・依存版を途中で変更しない。データパスとローカル保存先を実際の値に置換する。

```bash
cd evals/promptfoo
export AWS_PROFILE=chatgpt
export AWS_DEFAULT_REGION=ap-northeast-1
export PROMPTFOO_DISABLE_TELEMETRY=1
export PROMPTFOO_PYTHON=/path/to/python3.12
export PJT04_CHECKPOINT_DB=/private/local/path/b0.sqlite
export PROMPTFOO_CONFIG_DIR=/private/local/path/promptfoo-state
DATA=/private/local/path/testcases.yaml
ACCOUNT=$(aws sts get-caller-identity --profile "$AWS_PROFILE" --query Account --output text)
# ACCOUNTが割当済み講座アカウントであることを目視照合
# 例: 354件×最大2呼出 + 明示的な再試行用の余裕は利用枠に応じて本人が決定。
"$PROMPTFOO_PYTHON" checkpoint_eval.py --db "$PJT04_CHECKPOINT_DB" init \
  --dataset "$DATA" --profile "$AWS_PROFILE" --account "$ACCOUNT" \
  --max-total-calls 708

# 以下の10回は例。運営の確認済み利用枠に応じて設定する。
# start自体は推論しない。出力のsegment番号を環境変数へ指定する。
"$PROMPTFOO_PYTHON" checkpoint_eval.py --db "$PJT04_CHECKPOINT_DB" start --confirmed-window --max-calls 10
export PJT04_CHECKPOINT_SEGMENT=1
# initしたデータをそのまま指定する。Git内へのコピーは不要。
npx --no-install promptfoo eval -c promptfooconfig.checkpoint.yml --tests "$DATA" --no-cache --max-concurrency 1 --no-share -o /private/local/path/segment-1.json
"$PROMPTFOO_PYTHON" checkpoint_eval.py --db "$PJT04_CHECKPOINT_DB" status
```

次の利用枠確認後、新しいstartでセグメント番号を変更し、同じ全データ・同じ設定で別の出力ファイルへ実行する。既存成功例はSQLiteから返される。失敗例の再試行にはstartの `--retry-failed` が必要。トークン/推定USD停止閾値は `--token-threshold` / `--usd-threshold`（後者はinit時に両単価が必要）。キャッシュがあっても --no-cache を省略しない。

中断状態のrecoverは旧ワーカーが停止した場合だけ:

```bash
"$PROMPTFOO_PYTHON" checkpoint_eval.py --db "$PJT04_CHECKPOINT_DB" recover --acknowledge-unknown-spend
```

全件成功後のネイティブPromptfoo原票を照合する。部分原票は正式B0として採用しない。

```bash
"$PROMPTFOO_PYTHON" checkpoint_eval.py --db "$PJT04_CHECKPOINT_DB" verify-results --results /private/local/path/final.json
"$PROMPTFOO_PYTHON" summarize.py /private/local/path/final.json
```

合成原票は実推論と区別する。価格・呼出情報が欠損した場合、完全な費用は確定しない。初回の本番評価は未実施。

2026-12-05 合成検証: Windows Python 3.12、新規15/15・全アプリ495/495合格。Promptfoo 0.120.19のネイティブCLIで合成4件を2セグメントに分割し、初回2件成功/2件HOLD、2回目4件成功・保存試行4件・模擬Converse6回を確認。合成結果は実測用validate_runで不適格となる。Node側のbetter-sqlite3ネイティブbindings欠落は、隔離環境の該当依存だけnpm rebuildで復旧し、SQLiteメモリDBとCLI起動を確認した。実AWS推論は0回。
