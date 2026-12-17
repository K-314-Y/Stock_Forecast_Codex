# Stock Forecast Codex

日本株の価格データを用いて、値動きの確率予測、モデル比較、時系列検証を行う研究用ソフトウェアです。自動売買や投資助言を行うシステムではありません。

## 現在の状態（2026-12-17）

主要実装を公開版 main に統合済みです。実装の存在、回帰テストの成功、実市場での予測性能はそれぞれ別のものとして扱います。実データの整備、新しいモデルの学習・精度検証、継続的な日次稼働の確認は未完了です。

| 機能 | 内容 | 状態 |
|---|---|---|
| Core6 Official | 日次3クラス確率予測（UP / FLAT / DOWN）、保存、Freeze | 実装・回帰検証済み。実行には認可済み入力が必要 |
| Core6 Shadow | ロジスティック回帰・LightGBMの比較 | 実装済み。適格な学習済みartifactが必要 |
| Scanner | 候補銘柄の抽出・ランキング・研究用評価 | コード・回帰検証済み。実運用や成績は未確定 |
| Small MVP | 小規模銘柄群の仮想取引・オフライン検証 | 実装・回帰検証済み。実履歴での学習認可は別工程 |
| V3暫定研究 | ニュース・適時開示・イベント・Jev処理 | 合成データの回帰検証済み。Officialへの自動統合なし |
| Personal Shadow | 個別研究設定、提案・学習準備状況の確認 | 実装・回帰検証済み。正式予測や運用開始を意味しない |

V9/V10の追加研究・個人用データ・ローカル実験は、この公開版と区別します。公開mainに含まれていない研究ブランチの内容を統合済みとは扱いません。

## 構成

| パス | 役割 |
|---|---|
| engine/ | 予測エンジン、入力判定、学習・保存・評価の基盤 |
| models/ | 予測モデルの実装 |
| config/ | モデル・provider登録、研究用設定 |
| providers/ | 外部データ接続の実装 |
| scripts/ | CLI、検証、データ登録、運用補助 |
| research/scanner/ | 銘柄抽出・Forward Shadow研究 |
| research/small_mvp/ | 小規模オフライン検証 |
| テスト/v3_provisional/ | ニュース・イベントの独立研究 |
| tests/ | 回帰テスト |
| docs/ | 設計・運用資料 |

Core6の対象は 6857、7203、8306、1605、9433、3197。その他の研究の対象銘柄と混同しません。モデルと入力の定義は [モデル登録](config/model_registry.json)、[provider登録](config/provider_registry.json) を参照してください。

## 実行・テスト

リポジトリ直下でPython環境を作り、必要な依存関係を導入します。今回の検証ではPython 3.14を利用しました。

~~~bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements-parallel-models.txt
.venv/bin/python -m scripts.run_daily_forward --help
~~~

ヘルプ表示は取得・予測生成を実行しません。テストの入口は以下です。

~~~bash
.venv/bin/python -m unittest discover -s tests -p 'test_*.py'
.venv/bin/python -m unittest discover -s 'テスト/v3_provisional' -p 'test_*.py'
node --test tests/test_download_jpx_visible_chrome.cjs
~~~

一部の既存テストはGit管理外の市場カレンダー・過去検証ファイル・ローカル入力を必要とします。公開リポジトリのcloneだけで全件が通るとは限りません。欠損を架空の実データで補完しないでください。

### 2026-12-17 ローカル検証実績

| テスト | 結果 |
|---|---:|
| 本番リポジトリのPython全体回帰 | 1,344件合格 |
| V3暫定機能 | 1,237件合格 |
| Scanner | 327件合格 / 2件スキップ |
| Small MVP | 104件合格 |
| 公開向けパス修正後のPython追加回帰 | 47件合格 |
| Node.js | 17件合格 |

対象範囲は重複し得るため、合計を独立したテスト件数として扱いません。これは過去の実行ログに基づく結果であり、最新の市場予測精度を示すものではありません。

## V10：株価取得とデータセット更新

J-Quantsの取得可能期間内で未取得の日足を計画し、保存済みのデータを再取得せず、不変のデータセット版へ差分登録できる研究用モジュールを追加しました。取得処理とカタログ更新は現時点では別の入口です。公式カレンダーを用いた取得、保存、差分追加、再実行時の重複防止を合成データで検証しています。

- [自動取得の実行方法・承認条件](docs/JQUANTS_AUTO_ACQUISITION.md)
- 自動取得：`research.small_mvp.jquants_auto_acquisition`
- データセット更新：`research.small_mvp.jquants_incremental_dataset`

実APIによる新規取得・保存と定期実行は未検証・未有効化です。直接APIの経路承認、契約範囲、利用権、既存タスクとの排他を別途確認する必要があります。既存のMCP限定運用を無断変更しません。自動再学習はこの変更に含みません。

## データと予測の運用

- Core6 Officialの予測は対象立会日08:45 JSTより前に行い、保存・チェックサム・Freeze receiptの確認を経て確定します。これは予測仕様の締切であり、開発作業の時間制限ではありません。
- JPXの過去履歴とBigdata/FMPのFresh入力を区別し、provider・銘柄・立会日・利用可能時刻を検証します。研究用J-Quants経路の実データ整備・学習資格は個別に確認します。
- PIT（Point-in-Time、当時利用可能だった情報だけを用いる時点整合性）を保ち、未来情報・欠損・遅着を無条件に補完しません。
- 入力不足は対象銘柄またはモデル単位で停止します。時計異常など全体の信頼性が壊れる場合のみ全体停止します。
- Forecast生成、Freeze、Outcome評価、モデル学習は別工程です。研究結果やShadowをOfficialに自動昇格させません。

公開Gitにはコード、設定例、合成テストを置き、認証情報、個人用設定、権利未確認の生データ、正式予測・結果・モデルartifactはローカル管理とします。

## 開発方針

mainを公開版の基準とし、新規実装は用途別の短命な開発ブランチで行います。統合済みブランチは整理し、未統合の研究と過去の基準は識別して保持します。テストに失敗した変更を合格として扱わず、履歴の強制上書きを行いません。

次の優先順位は、利用条件を満たす実株価の整備、時系列学習データの検証、試験学習、アウトオブサンプル（学習に使っていない期間）での比較です。実市場の精度は検証後に記録します。

## 参照

- [運用の入口](00_START_HERE.md)
- [設計](docs/ARCHITECTURE.md)
- [Bigdata / FMP接続](docs/BIGDATA_FMP_LIVE_ADAPTER.md)
- [Gemini/Agyレビュー運用](docs/GEMINI_BEFORE_IMPLEMENTATION.md)
