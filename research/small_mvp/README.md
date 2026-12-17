# Small MVP — 日本株の独立したオフライン研究

合成データだけで、CSV検証 → 学習 → 検証期間で最大2候補を比較 → モデル固定 → 未使用の保留期間を評価 → 固定モデルの予測記録、まで動く最初の実装です。Core6 Official / 08:45、Frozen 500 Scanner / 08:15、過去実験のコード・データ・モデル・保存先を参照しません。US市場・ニュース・Excel・Windows・外部サービスへの依存はありません。

**実データ取得、実際の上場確認、利用規約の確認、ライブ予測、注文機能は実装していません。** どの出力も `forward_eligible=false` / `pit_verified=false` です。

## そのまま実行

リポジトリ直下から、既存の `.venv` を使用します。インストールや通信は不要です。

```bash
PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -B -m research.small_mvp.cli demo --name demo
PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -B -m unittest discover -s research/small_mvp/tests -t . -v
```

`demo` は架空の10銘柄・220平日セッションと架空の分割証拠1件を作り、70セッションの初期履歴、学習60対象日、検証40対象日、保留50対象日で実行します。この平日は日本の取引所カレンダーではなく、コードや価格も上場・実相場を表しません。正の成績が出ても投資上の根拠にはなりません。

出力先はこのディレクトリ配下のGit除外済み `local_results/` に限定します。名前は先頭が英数字、以降は英数字・`_`・`-`、最大64文字です。任意パス、`../`、symlinkは拒否します。

```text
local_results/
  datasets/demo/{source.json,bars.csv,events.csv}
  runs/demo/
    freeze.json
    report.json
    manifest.json
    forward/SESSION__small-mvp-v1.json
```

同一内容の再実行はファイルを変更せず、完了済みrunを再学習・再評価しません。既存ファイルと異なる入力・設定・実装で同じrun名を使うと失敗します。実装を更新した場合は新しいrun名を使い、過去のfreezeや予測を上書きしません。不完全なfreezeだけが残ったrunも再学習で埋めず、証拠を保持したまま新しい名前で実行します。

分けて実行する例です。`generate` の標準220セッションでは下記の境界になります。

```bash
PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -B -m research.small_mvp.cli generate --dataset sample
PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -B -m research.small_mvp.cli run \
  --dataset sample --run experiment \
  --train-end 2024-07-03 --validation-end 2024-08-28
PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -B -m research.small_mvp.cli forward \
  --dataset sample --run experiment --as-of 2024-08-28 --target-session 2024-08-29
```

`--fee-per-side` は円単位の固定手数料（標準0）、`--signal-threshold` は見送りの固定閾値（標準0.0005）。設定は検証前に指定し、保留成績を見て調整しない運用が必要です。多数のrunを試した後の保留成績を「未使用」と呼ぶことはできません。

## ローカル入力契約

`local_results/datasets/NAME/` に明示的に用意した以下のファイルだけを読みます。認証情報・環境ファイル・HTTP client・自動adapter discoveryはありません。既存scannerのparserやstorageもimportしません。生成された `source.json` が完全なスキーマ例です。

### bars.csv（必須）

ヘッダーは次の順序に完全一致させます。

```csv
session_date,ticker,raw_open,raw_high,raw_low,raw_close,raw_volume,tick_size,adjustment_factor,split_status
```

- `session_date`: `YYYY-MM-DD`。行は日付・tickerの昇順、重複禁止。入力を勝手に並べ替えません。
- `ticker`: 末尾`0`を含む普通株の5文字コードを明示指定。4文字から推測変換しません。10〜20銘柄の固定universe外の行は拒否します。
- `raw_*`: 当時実際に取引された未調整OHLCと出来高。調整済み価格によるRawの代用は禁止です。
- `tick_size`: その日の仮想約定に使う明示的な1ティック。取引所の価格帯別ティック表は実装せず、adapter側が意味を検証する契約です。
- `adjustment_factor`: **当日のRaw株価 / 前日の同等株価** のイベント倍率。通常日は`1`、1:2分割なら権利落ち日に`0.5`。累積調整係数ではありません。
- `split_status`: `NONE` / `EVENT` / `UNKNOWN`。`NONE`でも倍率が1でない場合やイベント証拠が矛盾する場合は使用しません。

欠損・非数値・非有限・非正の価格、出来高、tick、極端な数値（許容範囲1e-9〜1e15）、OHLC大小関係違反は行を利用不能にします。補完しません。スキーマ不一致、未知日付・銘柄、重複、順序違反は入力全体を拒否します。取引停止を0円約定にはしません。

### source.json（必須）

`data.py:SOURCE_FIELDS` のフィールドに完全一致させます。主な意味は以下です。

| フィールド | 契約 |
|---|---|
| `contract_version` | `small-mvp-v1` |
| `provider`, `transfer_mode`, `synthetic` | 生成例は `SYNTHETIC`, `SYNTHETIC_LOCAL`, `true` |
| `price_basis` | `RAW_AS_TRADED` のみ |
| `adjustment_basis` | `EVENT_PREVIOUS_CLOSE_MULTIPLIER` のみ |
| `tick_size_basis` | `EXPLICIT_PER_BAR` のみ |
| `rights_verified`, `rights_evidence` | 保存・ローカル利用・該当転送が許されるとの呼出側の確認と証拠参照。未確認は拒否 |
| `retrieved_at` | timezone付き取得時刻。初回公開時刻とは別 |
| `provider_data_through` | 供給元の収録最終日。CSV行の最終許容日 |
| `available_at`, `pit_verified` | この版は `null`, `false` 固定。取得時刻から公開時刻を作らない |
| `universe`, `universe_as_of`, `universe_evidence` | 昇順の固定10〜20銘柄と現在上場確認の基準日・証拠参照。自動確認しない |
| `sessions`, `calendar_evidence` | 明示的な昇順・重複なしの取引日一覧と証拠参照。欠損行によって取引日を詰めない |
| `split_coverage_evidence` | 期間全体のイベント有無・定義を確認した独立証拠への参照 |

検証済みフラグや証拠文字列はローカル入力の表明であり、このソフトが利用許諾・上場状態・イベント網羅性を認証するものではありません。現在上場の固定集合には生存者バイアスが残ります。記載のない分割を価格だけから確定する機能はありません。倍率・状態・独立イベント情報が不明なら `UNKNOWN` とし、使用しないことが契約です。

### events.csv（任意、EVENT行を使うには必要）

```csv
session_date,ticker,price_factor,verified_at,evidence_id
```

日付・tickerの昇順、重複禁止。`price_factor` はbarの倍率と一致する非1の正値。`evidence_id` は供給元の調整系列とは独立したイベント確認資料の参照、`verified_at` はその確認時刻です。イベントを跨ぐ特徴量には、情報基準日tの15:30 JSTまでに確認済みの証拠だけを使います。翌日イベントの約定可否にもtまでの確認を要求します。取得時刻より未来の確認時刻は拒否します。

既知イベントの各日の倍率から隣接リターンを `RawClose[t] / (RawClose[t-1] * factor[t]) - 1` として計算し、出来高も同じ既知イベントで基準日株数に換算します。最新の調整済み系列を逆算して過去の価格vintageやPITデータを作る処理はありません。独立証拠なし・倍率不一致・確認時刻が未来・UNKNOWNを含む70セッション窓はSKIPします。

## 学習・評価の固定ルール

- 特徴量はtまでの5/20/60日株価リターン、実現日次ボラ20日/60日、t出来高/過去20日平均の5個。履歴70セッションが揃ってから使います。60日ボラ0もSKIPです。
- 目的変数は **翌取引日RawClose / RawOpen − 1**。分割日のRaw寄付・引けによる約定と、イベント正規化した過去特徴量を区別します。
- 対象日がtrain_end以下のラベルだけで学習します。標準化もTrainのみ。Validationはその後、Holdoutはvalidation_end後です。境界で次期ラベルが学習側へ入ることはありません。
- 候補は固定5日反転 `signal = -0.10 * return_5` とNumPyによる標準化ridge（alpha=10固定）の最大2つ。NumPyがなければ固定反転のみで動作し、追加インストールしません。sklearnは不要です。
- Validationの保守的・手数料後・簡易税後損益で1候補を選び、同点は固定反転。最大でも0以下なら全見送りを固定します。Train+Validationでの再学習はありません。
- `freeze.json` をcreate-onlyで保存・fsync・readbackしてからHoldoutを実行します。freezeには設定、重み、Train標準化、開発期間の入力hash、実装hash、選択規則を含めます。Holdout値の変更はfreezeや選択に影響しません。全入力ファイルのSHA-256は別の `manifest.json` に記録します。
- 保留期間では固定モデルと無取引・銘柄コード順の単純ベンチマークを比較します。ベンチマークはモデル候補追加や保留期間からの選択には使いません。

## 仮想取引と会計

初期資金150,000円、ロング100株1単元、1日最大1銘柄。tで計算した正の閾値超えsignal順（同点はticker昇順）に、翌日Raw寄付で費用込みの購入可能性を判定します。最も高い購入可能signalだけを選び、なければ見送ります。未知の翌日寄付をt時点で既知としていません。forward記録は順位であり、売買命令や購入可能性の保証ではありません。

楽観ケースはRaw寄付で買い、Raw引けで売り。保守ケースは買いに1tick加算、売りから1tick減算し、両側固定手数料を加えます。両ケースは別々の現金残高で追跡します。約定数量・流動性・寄付オークション成立の保証はなく、OHLCの順序が不明なストップロスは使いません。

翌日引け・高安・出来高は銘柄選択に使いません。選ばれた寄付きの後で決済データが利用不能なら `UNRESOLVED_OUTCOME` として評価を停止し、最終資金・損益を`null`にします。他銘柄への後付け変更、欠損約定の捏造、未知ポジションのままの現金再利用を防ぐためです。

税は `max(0,期間の費用後実現損益合計)*20.315%` の**期末感度分析**のみ。円の小数2桁に丸め、日次購入可能資金から税を先取りしません。実際の口座区分・損益通算・徴収時期は再現しません。drawdownは税引前の日次決済後資金ベース。+1,600円の表示は保留期間全体の探索的目印であり、1か月の利益予測や確実性を示しません。

UP/FLAT/DOWNは、分割を正規化した**実現close-to-closeの件数診断**だけです。予測クラスや売買損益の代用品ではなく、取引モデルの学習・選択に使いません。

## Freezeとforwardログの境界

`forward` は保存済みfreezeのintegrity・実装hash・開発期間入力hashを確認し、tの特徴量から次の明示的sessionへの研究予測を作ります。fitは呼びません。t+1以降のbarは予測や履歴hashに使いません。`retrieved_at` は出力しても `available_at` に昇格させません。

各runのログのファイルキーはsession+contract version。同一内容のretryはno-op、異なる内容・別freezeによる同じキーの書換えは禁止、新規キーは日付順のみ。Linuxのdirectory flockで同時appendを直列化します。別runは別の研究実験であり、本番の唯一の予測として統合しません。OSの通常のローカルファイルであり、管理者による改変を防ぐWORMや電子署名ではありません。途中障害で不完全ファイルが残れば再実行もfail closedします。

本実装は過去データの **OFFLINE_REPLAY_ONLY** です。時計ベースのライブcutoff、当時の初回配信時刻、訂正前vintage、現時点の上場状態を認証しません。過去日付のreplayログを本番forwardの実績として扱わないでください。

## 将来のソース境界：A / B / C

| 選択 | 境界 |
|---|---|
| A: 許可されたローカル転送 | 保存・利用・Linux転送を独立確認してから、既に用意されたCSVだけを `JQUANTS_FREE_LOCAL` または `RAKUTEN_LOCAL` / `PERMITTED_LOCAL_TRANSFER` として読み得る契約。HTTP・RSS・転送コードはない |
| B: Windows側でローカル推論のみ | 転送権がない場合の将来案。Linux入力の `WINDOWS_LOCAL_ONLY` は拒否。Windows実装は今回含まない |
| C: RSS不使用 | RSSの権利やRaw価格基準が確認できなければ使わない。`NO_RSS` をLinux価格入力に変換しない |

JQuants Freeは依頼仕様上およそ12週間遅延した約2年分の履歴を想定しており、今日の価格ではありません。全期間取得、利用規約・プラン・価格定義の最新確認、現在上場10〜20銘柄の選定と独立確認はこの実装の範囲外です。この作業ではネットワークで確認していません。Aの受入契約は認可済みのライブ統合を意味しません。US・ニュースの障害でこの日本株の処理が止まる依存関係はありません。

## ファイルと確認

`data.py`: 入力・証拠・特徴量、`core.py`: 学習・評価・予測、`artifacts.py`: 保存境界、`cli.py`: 実行入口、`synthetic.py`: 架空fixture、`tests/`: unittest。テスト一時ファイルもこの配下の `local_results/` 内に作成・削除します。

変更をレビューするための読み取り専用Gitコマンドです。新規ファイルは通常の `git diff` にまだ出ません。

```bash
git status --short -- research/small_mvp/
git ls-files --others --exclude-standard -- research/small_mvp/
git diff --no-index -- /dev/null research/small_mvp/core.py
git check-ignore research/small_mvp/local_results/runs/demo/manifest.json
```

この実装作業でgit add / commit / push、既存コードの整形、定期実行設定、API接続、認証情報の参照は行いません。
