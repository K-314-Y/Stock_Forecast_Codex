# Repository Architecture

## 現役の入口

共有結果まで含む日次入口は `scripts.run_daily_forward.run_daily`。
CLIはrepository rootから `python -m scripts.run_daily_forward`（明示的な実行には
`--execute`、target session、認可済みfetcherが必要）。import/helpでは取得しない。
低水準APIは `engine.parallel_runner.run_forward`。

```text
scripts/run_daily_forward.py: run_daily
  → providers/jp/bigdata/forward.py: ticker / ISIN束縛
  → engine/parallel_runner.py: run_forward
  → config/model_registry.json: ACTIVE model / required_inputs / target_scope
  → engine/input_resolver.py: InputResolver
  → engine/forward_trial_inputs.py: daily_routes / bigdata-fmp-fresh
      → providers/jp/bigdata/live.py: 同期callback・JSONL IPC
      → providers/jp/bigdata/adapter.py: 銘柄確認・応答正規化
      → scripts/bigdata_tool_host.js: 公開tool呼出し・timeout
      → engine/fresh_bridge.py: capture / consume・session / PIT validation
      → 認証済みhistory + frozen threshold → price features
  → required_inputsが揃ったtarget / modelだけ既存model logicを実行
  → engine/forward_storage.py: save / checksum / readback / fsync / receipt
  → engine/local_results.py: export_run（run_dailyが呼ぶ）
```

`FROZEN_BASELINE_TABLES` は同じroute定義から読むlocal入力。
Registryはproviderを選ばず、`OFFICIAL` / `SHADOW`のroleとmodel versionを宣言する。
現行Officialは `model_id=equal-linear-pool-v1`、`version=equal-linear-pool-v2`。
ShadowはRegistryにACTIVEでも既存の適格なmodel freezeがなければSKIPする。

## Historyの入口と日次への接続

```text
providers/jp/jpx_manual/historical_direct.py: acquire_one(root, session, transport=...)
  → 公式discovery / acquisition / parser validation → OFFICIAL_VALIDATED bundle
  → providers/jp/jpx_manual/cleanup.py: register_validated_retention（retention）
  → engine/historical_close_bridge.py: register_existing / verify_day
  → engine/forward_history.py: refresh_forward_history_manifest
      → register_forward_snapshot（immutable snapshot + current projection）
  → engine/forward_trial_inputs.py: _daily_history（target単位の認証済みhistory）
```

取得、retention登録、bridge登録、snapshot更新は明示的な別操作。
`acquire_one`だけで後続登録がすべて自動実行されるわけではない。
旧STOP/review/rebindは通常日次Forecastの実行権限にしない。
publication monitorは公開確認のsensorで、Forecast入口ではない。

## 保存場所

| 場所 | 責務 |
|---|---|
| `data/forecasts/daily_forward_v1/SESSION/OFFICIAL/TARGET/` | model/versionに依存しないOfficial一意key、Forecast・Freeze receipt |
| `data/forecasts/daily_forward_v1/SESSION/SHADOW/MODEL/VERSION/TARGET/` | model/version別Shadow |
| `data/forecasts/daily_forward_v1/runs/RUN_ID/` | 今回runの結果・SKIP証跡 |
| `data/`, `state/`, `logs/`, `backups/`, `exports/` | Git管理外の正式データ・runtime・監査証跡 |
| `local_results/SESSION/official_forecast/` | Git管理外の共有結果。正式readerで確認した結果を出力 |

Officialの正式判定は保存層のreaderが行う。共有folderやmonitor stateを判定根拠にしない。
旧PRIMARY storeは `forward_storage.legacy_official_targets` が既存Officialとの重複防止に読む。
Scoringの旧reader・Brier計算も保持するが、日次入口がOutcome取得・Scoringまで自動実行するわけではない。

## 文書の責務

同じ方針をこの構成図へ再掲せず、それぞれの正本を参照する。

| 文書 | 読む目的 |
|---|---|
| [00_START_HERE](../00_START_HERE.md) | 通常Runの開始点 |
| [OPERATING_POLICY](OPERATING_POLICY.md) | model roles・局所SKIP・cutoff・Freeze・評価・Git運用の正本 |
| [DAILY_FORECAST_REFACTOR](DAILY_FORECAST_REFACTOR.md) | 現行API・保存仕様・History接続と旧gateからの移行証跡 |
| [BIGDATA_FMP_LIVE_ADAPTER](BIGDATA_FMP_LIVE_ADAPTER.md) | live callback・tool host・応答正規化の接続契約 |
| [LOCAL_RESULTS_POLICY](LOCAL_RESULTS_POLICY.md) | 共有4ファイル・保存先・正式artifactとの関係の正本 |
| [REPOSITORY_INVENTORY](REPOSITORY_INVENTORY.md) | ファイル別ACTIVE / LEGACY_AUDIT分類、削除判断、次のREADME更新材料 |

その他の旧実行手順は、上記inventoryのCURRENT / HISTORICAL分類を確認して読む。
Generation 1–5、reviewed release、monitor binding、旧取得gateは監査・過去再現のため元pathに残す。
旧 `forward_trial_forecast.run_forward` は退役済みで、private helperとreaderは回帰検証用。

## Directoryの責務

`engine/`は入力解決・model実行・保存・検証、`providers/`は取得・正規化、
`models/`は既存model実装、`config/`は版固定の契約、`scripts/`はCLI・host・sensor、
`tests/`はoffline回帰、`docs/`は仕様と監査記録。
`analysis/`・`research/`・`historical_shocks/`には研究定義と過去検証資料がある。
local-only artifactやcacheのGit境界は [.gitignore](../.gitignore) に従う。
