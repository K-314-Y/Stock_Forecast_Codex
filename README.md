# Stock_Forecast_Codex

日本株Core6を対象に、**UP / FLAT / DOWN の3クラス確率を日次で予測し、固定・保存・後日評価する研究用システム**です。
市場研究・確率予測・モデル比較・事後評価を目的とし、自動売買・売買推奨・投資助言は目的としません。

## What this project does

対象立会日の寄付きから大引けまでの値動きを、検証済み履歴・前立会日のFresh価格・固定済みモデル設定から予測します。
必要入力が揃った銘柄・モデルだけを実行し、使用入力・model/version・git commitとともにForecastを保存・Freezeします。
Outcome確定後の評価は別工程です。日次入口は履歴取得・学習・Scoringまで自動実行しません。

## Core6

| Code | Company |
|---|---|
| 6857 | Advantest |
| 7203 | Toyota Motor |
| 8306 | Mitsubishi UFJ Financial Group |
| 1605 | INPEX |
| 9433 | KDDI |
| 3197 | Skylark Holdings |

## Design principle

**問題が起きた範囲だけ止める。** 独立して実行できる他の銘柄・モデルは継続します。

| 問題の範囲 | 扱い |
|---|---|
| target固有の入力失敗 | `TARGET_SKIP` |
| model固有の入力不足・モデル利用不能 | `MODEL_SKIP` |
| 未使用データの不足 | `WARN` / ignore |
| システム全体の信頼性が壊れた場合のみ | Global Stop (`GLOBAL_STOP`) |

時刻異常・時計の巻き戻りは全体停止の対象です。個別入力や個別Freezeの失敗を全体停止へ広げません。
必要入力だけを検証し、欠損を推測や補間で埋めません。

## Current architecture

```text
run_daily
  ↓
parallel_runner
  ↓
Model Registry
  ↓
Input Resolver
  ↓
required_inputs判定
  ↓
OFFICIAL_MODEL / SHADOW_MODEL
  ↓
Forecast保存
  ↓
Freeze
  ↓
local_results共有出力
```

日次入口は `scripts.run_daily_forward.run_daily`、低水準APIは `engine.parallel_runner.run_forward`。
Registryがモデルと必要入力を宣言し、Resolverが認可済みrouteからその入力を解決します。
詳細は [ARCHITECTURE](docs/ARCHITECTURE.md) を参照してください。

## Models

[Model Registry](config/model_registry.json) の現在の `ACTIVE` モデルです。
Roleは運用上の名称で、JSONの `role` はそれぞれ `OFFICIAL` / `SHADOW` です。

| Role | Model ID | Version | Status | Required Inputs |
|---|---|---|---|---|
| OFFICIAL_MODEL | equal-linear-pool-v1 | equal-linear-pool-v2 | ACTIVE | `JP_EQUITY_PRICE_FEATURES`, `FROZEN_BASELINE_TABLES` |
| SHADOW_MODEL | multinomial-logistic-v1 | multinomial-logistic-v1 | ACTIVE | `JP_EQUITY_PRICE_FEATURES` |
| SHADOW_MODEL | lightgbm-multiclass-v1 | lightgbm-multiclass-v1 | ACTIVE | `JP_EQUITY_PRICE_FEATURES` |

Officialは正式評価用、Shadowは比較・研究用です。**ShadowはOfficialの自動代替ではありません。**
Officialが実行不能でも適格なShadowは継続できます。Shadowには既存の適格な学習済みFreeze artifactの明示指定が必要で、未指定なら `MODEL_SKIP` です。通常CLIはShadow artifactを指定しません。

## Data sources

### Historical

```text
JPX official acquisition → validation → OFFICIAL_VALIDATED
  → retention → historical_close_bridge → Forward history
```

正式JPX sourceを使い、source・hash・session・schema・Core6を検証します。
retention登録はcreate-onlyで、同一内容はidempotent、conflictは上書きしません。
取得・retention登録・bridge登録・Forward history更新は明示的な別操作です。日次Forecastは登録済みの認証済み履歴を読みます。

### Fresh

```text
bigdata-fmp-fresh → live adapter → Bigdata tool host
  → find_securities → bigdata_company_tearsheet
  → normalized Fresh → Fresh validation
```

現在の外部価格routeはBigdata/FMPです。前立会日の価格を取得し、銘柄・session・provider・通貨・時刻・予測時点での利用可能性を検証します。
`providers.jp.bigdata.live:fetch_company_overview` はrepository内部の同期callbackです。
外部公開toolは `find_securities` と `bigdata_company_tearsheet` で、callback名とは区別します。
providerのraw responseは保存せず、Freshは当該実行のメモリ内で一度だけ使います。
実応答が検証を通るかは取得時に判定します。詳細は [Live Adapter](docs/BIGDATA_FMP_LIVE_ADAPTER.md) を参照してください。

## Official Forecast lifecycle

**Forecast生成だけではOfficialではありません。**

```text
generate → save → Freeze成功
```

保存・checksum/readback・時刻確認・永続化・Freeze receiptの検証を完了したものだけが正式Forecastです。
Freeze失敗targetは `UNFROZEN` 等として扱い、Official成立には数えません。
同一session / targetのFreeze済みOfficialはimmutableで、モデル変更や再実行でも上書き・差替えしません。
通常入口に訂正再計算・replay用の実行APIはありません。

## Time and cutoff

- 内部timestamp: **UTC**。市場ルール・session日付判定: **Asia/Tokyo**。
- Official cutoff: **08:45 JST**。境界を含む08:45以降の新規Official生成・Freezeは禁止です。
- 対象立会日のcutoff前だけ実行でき、過去sessionのOfficial backfillは禁止です。Shadow Forwardにも同じ時間制約を適用します。
- naive datetimeはfail-closed。UTC/JSTを未変換のcalendar dateで比較しません。

timezone・Fresh時刻検証の詳細は [DAILY_FORECAST_REFACTOR](docs/DAILY_FORECAST_REFACTOR.md) を参照してください。

## Running

repository rootで、設定済みのPython環境 `.venv` と認可済みBigdata toolsを利用します。
検証済みcalendar・登録済みhistory・固定済みthreshold/baseline等のlocal入力も必要です。Git checkoutだけではruntime入力は揃いません。
CLIの確認は取得を伴いません。

```bash
.venv/bin/python -m scripts.run_daily_forward --help
```

Live実行には、Python CLIとBigdata toolsをJSONLで中継するhostを一緒に起動します。
以下はtool-enabled環境の `functions.exec` 用テンプレートです。`targetSession` を実行当日の対象立会日に置換し、08:45 JST前に実行します。

```javascript
const targetSession = "YYYY-MM-DD";
const source = await tools.exec_command({
  cmd: "cat scripts/bigdata_tool_host.js", max_output_tokens: 5000
});
if (source.exit_code !== 0) throw new Error("HOST_SOURCE_UNAVAILABLE");
const serve = Function(source.output + "; return serveBigdataTools;")();
const initial = await tools.exec_command({
  cmd: `.venv/bin/python -u -m scripts.run_daily_forward --target-session ${targetSession} --fetcher providers.jp.bigdata.live:fetch_company_overview --fresh-max-attempts 3 --execute`,
  tty: true, yield_time_ms: 1000, max_output_tokens: 2000
});
const result = await serve(tools, initial, {
  deadline: `${targetSession}T08:45:00+09:00`, requestTimeoutMs: 20000
});
text(result);
```

`--execute` が実行の明示指定、`--fresh-max-attempts 3` は初回を含む最大3回の即時retry上限です（既定1回）。
hostは `tty: true` のプロセスを接続し、cutoffまでの残時間内で公開toolsを中継します。通常shellでPython CLIを単独起動するだけでは接続できません。
詳細は [Bigdata live hostの接続手順](docs/BIGDATA_FMP_LIVE_ADAPTER.md) を参照してください。

## Outputs

### Canonical artifacts

`data/` 以下のForecast / Freeze runtime artifactが **canonical source of truth** です。以下は保存先テンプレートです。

| 内容 | 保存先 |
|---|---|
| Official | `data/forecasts/daily_forward_v1/SESSION/OFFICIAL/TARGET/` |
| Shadow | `data/forecasts/daily_forward_v1/SESSION/SHADOW/MODEL/VERSION/TARGET/` |
| run結果・SKIP証跡 | `data/forecasts/daily_forward_v1/runs/RUN_ID/run.json` |

銘柄別folderに `forecast.json`、Freeze receiptの `receipt.json`、各 `.sha256` を保存します。
正式readerがForecastとreceiptの整合性を検証します。

### local_results

`local_results/` は**人間・他メンバーとの共有用出力**で、Git管理外です。日次入口が自動出力します。

```text
local_results/
└── YYYY-MM-DD/                # target session
    └── official_forecast/
        ├── summary.md
        ├── result.json
        ├── manifest.json
        └── checksums.sha256
```

`summary.md` は閲覧用、`result.json` は主要結果、`manifest.json` は正式artifactの参照・hash、`checksums.sha256` は共有ファイルの整合確認用です。
共有出力自体はOfficial成立の証明ではありません。出力失敗はWARNで、成立済みForecastを取り消しません。
詳細は [LOCAL_RESULTS_POLICY](docs/LOCAL_RESULTS_POLICY.md) を参照してください。

## Repository layout

| Directory | 内容 |
|---|---|
| `engine/` | 予測・入力解決・保存 |
| `providers/` | 外部・公式データadapter |
| `models/` | モデル実装 |
| `config/` | model・運用設定 |
| `scripts/` | 実行入口・tool host・sensor |
| `tests/` | offline / regression tests |
| `data/` | canonical runtime data（Git管理外） |
| `local_results/` | 共有結果（Git管理外） |
| `docs/` | 詳細設計・監査資料 |

## Evaluation

主指標は **multiclass Brier Score**（3クラスの二乗誤差の和、3で割らない）です。

| Forecast数 | 成熟度表示 |
|---|---|
| 0–19 | EXPERIMENTAL |
| 20–59 | EARLY |
| 60+ | COMPARABLE |

これは表示上の評価ラベルで、実行停止条件ではありません。

## Git workflow

`main` はaccepted / formal code、development branchは実装・検証用です。
mainへの反映は人間の確認後に行います。**main code ≠ currently selected OFFICIAL_MODEL** であり、mergeとモデル選択は別の判断です。
市場raw data・runtime artifact・共有結果・credentialはcommitしません。

## Legacy / audit components

過去のGeneration、reviewed release、旧monitor binding、旧acquisition gate、PRIMARY/STOP系の一部は、過去artifactの再現・hash/path互換・回帰検証のため保持されています。
通常の日次Forecast経路の実行gateには使いません。互換readerが既存Officialとの重複防止等を担います。
Monitorはpublication/source observation・event logging等のsensor側で、`current_stops_v2.json` は監査用途でありexecution authorityではありません。
詳細は [REPOSITORY_INVENTORY](docs/REPOSITORY_INVENTORY.md) を参照してください。

## Further documentation

- [ARCHITECTURE](docs/ARCHITECTURE.md) — 現役経路と保存場所
- [REPOSITORY_INVENTORY](docs/REPOSITORY_INVENTORY.md) — 現役・legacy・監査用途の分類
- [DAILY_FORECAST_REFACTOR](docs/DAILY_FORECAST_REFACTOR.md) — 日次API・入力解決・Freeze・時刻検証
- [BIGDATA_FMP_LIVE_ADAPTER](docs/BIGDATA_FMP_LIVE_ADAPTER.md) — 公開toolsと内部callback、live host接続
- [LOCAL_RESULTS_POLICY](docs/LOCAL_RESULTS_POLICY.md) — 共有出力とcanonical artifactの関係
