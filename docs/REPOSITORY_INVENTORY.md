# Repository整理・棚卸し（2026-10-15）

開始branch: `dev/daily-forecast-local-skip-v1`。開始HEAD: `0ae0375255361e580748be824870f3d952730f34`。開始時clean。
Git追跡181ファイルを全件分類し、local-only runtime等1,582ファイルはSHA-256・size・modeで保護した。
以下は削除前に確定した判断。ファイル名の新旧ではなく、import・実呼出し・CLI・config loader・tests・docs・runtime manifestを確認した。

## 判断と今回の変更

- `DELETE`: **0ファイル**。全削除条件を満たすmodule / wrapper / script / config / doc / testは確認できなかった。
- `KEEP`: ACTIVE 65、TEST_ONLY 51。`LEGACY_AUDIT`: 65。`UNUSED` / `UNKNOWN`: 0（追跡ファイル）。
- 移動: 0。固定hash / pathを持つ旧構成・runtimeを移さない。
- 未使用import 6個を除去: `forward_trial_forecast.fresh`、`fresh_bridge.Counter`、`late_research.json/math`、`prospective_pit.json`、`check_historical_admission.datetime`。
- `test_monitor_rebind`のfixtureをmodule経由でimportし、別moduleから重複discoverされていた5テストの再実行を解消。元の全assertionを保持。
- [ARCHITECTURE](ARCHITECTURE.md)を現役経路と文書の案内へ整理。model方針・評価・Git運用の重複説明は[OPERATING_POLICY](OPERATING_POLICY.md)へ集約した。READMEは日次入口の1箇所だけ事実補正。
- model / Registry / threshold / baseline / provider選択 / Forecast計算・保存仕様は変更しない。

## 分類の読み方

`ACTIVE`は現役経路または現役の互換reader・任意Shadow検証で使うファイル。全functionが日次本線で実行される意味ではない。
`LEGACY_AUDIT`は旧契約・研究・移行・過去検証の生成元。通常日次Forecastの入口・実行gateとして使わない。必要な過去再現・offline監査は個別に実行する。
`TEST_ONLY`は共用fixtureを含む回帰test。`GENERATED_RUNTIME`はGit管理外の正式artifact・出力・cache。
`UNUSED`は全削除条件を確認したもの、`UNKNOWN`は用途未確定で削除禁止。今回どちらも追跡ファイルに該当なし。

## 実コードで確認した境界

| 対象 | 確認した実コード・保持理由 |
|---|---|
| 日次入口 | `scripts/run_daily_forward.py:run_daily` → `parallel_runner.run_forward`。FreshCapture・retry上限・共有出力を持つ |
| Bigdata wrapper | `providers/jp/bigdata/forward.py:daily_routes`はCore6のticker/ISINを束縛。`live.py`はJSONL/TTY、`adapter.py`はidentity/正規化、hostはallowlist/timeoutを担当 |
| Registry / Official | `parallel_runner.run_forward`がACTIVE・required_inputsを読み、`_daily_predict`が既存modelを実行。Registryのlogic_hashes対象は全bytes保持 |
| Forecast / Freeze | `forward_storage.daily_destination/freeze_daily_forecast/read_daily_forecast`。一意key・readback・fsync・receipt・checksumを保護 |
| 旧PRIMARY config | `forward_storage.legacy_official_targets`が旧forecast_storeを読み、二重Officialを防止。config名が旧式でもACTIVE |
| History | `historical_direct.acquire_one` → validated bundle → `cleanup.register_validated_retention` → `historical_close_bridge.register_existing/verify_day` → `forward_history.refresh_forward_history_manifest/register_forward_snapshot` |
| 日次history読込み | `forward_trial_inputs._daily_history`がtarget単位の署名済みhistoryを読み、旧mutable監査gateを本線へ戻さない |
| local_results | `run_daily` → `local_results.export_run`。正本readerの検証後に共有出力。`LOCAL_RESULTS_POLICY.md`とignoreを保持 |
| forecast_not_run_ledger | 旧除外APIはlegacyだが、`execution_policy.load_policy`が`strict_json`を現役で使うためmoduleはACTIVE |
| Shadow provenance | `parallel_models.load_model_freeze/validate_model_metadata` → `parallel_training.read_dataset`・`historical_admission`。任意Shadow読取り依存 |
| acquisition binding | `acquisition_binding`はhelperのmodule context/importsもhash化。v1/v2 config、reviewed release、Generation 1–5、monitor contextは監査証跡 |
| 意図的なre-export | `forward_artifacts`の`_locked/_seal/_commit/_sync_dir`は外部呼出し用alias。dead importとして削除しない |
| 未実行の旧monitor関数 | `completed_history_in_time/_completed_history_receipt`は旧completion receipt検証の監査実装。`history_check`非実行は回帰testで保護 |
| scheduler | `.github/workflows/`は空placeholder。既存local systemd unitのExecStartは`monitor_jpx_publication.py`を参照。unit・timerは読取確認のみで変更なし |

静的に未使用と見えるimportは13個残る。4個は上記の意図的なre-export。
残る9個はRegistry / acquisition bindingのhash対象を保護するため今回変更しない:
`forward_trial_inputs.datetime`、`parallel_runner.common_from_execution`、
`parallel_models.json/MODEL_ROLES`、`one_session_dry_run.json/os/Draft202012Validator/FormatChecker`、
`acquisition.datetime`。壊れたimportとは区別し、将来versionを更新する作業で判断する。

## 追跡ファイル全件（整理開始時点）

根拠欄は確認したimport / path参照の例。`runtime参照`はlocal artifact内のpath言及件数であり、実行依存とは区別する。
旧snapshotの単なるpath言及だけで現役には分類しない。過去生成元・契約内容・回帰用途も併せて判定した。

| path | 分類 | 判断 | 根拠・参照例 |
|---|---|---|---|
| `.github/workflows/.gitkeep` | LEGACY_AUDIT | LEGACY_AUDIT | 初期設計・研究定義・公開baseline固定一覧 / 過去snapshot。参照: `docs/PUBLIC_BASELINE_FILES.txt`。runtime参照 11 |
| `.gitignore` | ACTIVE | KEEP | 日次案内 / ignore境界 / offline依存版固定。参照: `tests/test_efficiency_hardening.py`, `tests/test_legacy_release_renewal.py`。runtime参照 18 |
| `00_START_HERE.md` | ACTIVE | KEEP | 日次案内 / ignore境界 / offline依存版固定。参照: `README.md`, `config/jpx_daily_acquisition_config.json`。runtime参照 30 |
| `INITIALIZE_WORK.md` | LEGACY_AUDIT | LEGACY_AUDIT | 初期設計・研究定義・公開baseline固定一覧 / 過去snapshot。参照: `docs/PUBLIC_BASELINE_FILES.txt`。runtime参照 11 |
| `MASTER_PROMPT.md` | LEGACY_AUDIT | LEGACY_AUDIT | 初期設計・研究定義・公開baseline固定一覧 / 過去snapshot。参照: `INITIALIZE_WORK.md`, `analysis/minimal_forward_trial_design_2026-09-15.md`。runtime参照 66 |
| `README.md` | ACTIVE | KEEP | 日次案内 / ignore境界 / offline依存版固定。参照: `tests/test_efficiency_hardening.py`, `tests/test_monitor_rebind.py`。runtime参照 41 |
| `analysis/.keep` | LEGACY_AUDIT | LEGACY_AUDIT | 初期設計・研究定義・公開baseline固定一覧 / 過去snapshot。参照: `.gitignore`, `docs/PUBLIC_BASELINE_FILES.txt`。runtime参照 11 |
| `analysis/japan_free_provider_comparison_template_v1_2_2026-09-13.json` | LEGACY_AUDIT | LEGACY_AUDIT | 初期設計・研究定義・公開baseline固定一覧 / 過去snapshot。参照: `.gitignore`, `docs/PUBLIC_BASELINE_AUDIT.md`。runtime参照 12 |
| `analysis/minimal_forward_trial_design_2026-09-15.md` | LEGACY_AUDIT | LEGACY_AUDIT | 初期設計・研究定義・公開baseline固定一覧 / 過去snapshot。参照: `.gitignore`, `docs/PUBLIC_BASELINE_AUDIT.md`。runtime参照 14 |
| `analysis/model_selection_research_v1.md` | LEGACY_AUDIT | LEGACY_AUDIT | 初期設計・研究定義・公開baseline固定一覧 / 過去snapshot。参照: `.gitignore`。runtime参照 4 |
| `config/.keep` | LEGACY_AUDIT | LEGACY_AUDIT | 旧診断・固定版・監査snapshot / PUBLIC_BASELINE_FILES。参照: `docs/PUBLIC_BASELINE_FILES.txt`。runtime参照 11 |
| `config/analysis_config.md` | LEGACY_AUDIT | LEGACY_AUDIT | 旧診断・固定版・監査snapshot / PUBLIC_BASELINE_FILES。参照: `INITIALIZE_WORK.md`, `analysis/minimal_forward_trial_design_2026-09-15.md`。runtime参照 22 |
| `config/baseline_spec.json` | ACTIVE | KEEP | コードloader / schema・保存互換・研究provenance。参照: `engine/forward_trial_inputs.py`, `engine/one_session_dry_run.py`。runtime参照 34 |
| `config/causal_map.json` | LEGACY_AUDIT | LEGACY_AUDIT | 旧診断・固定版・監査snapshot / PUBLIC_BASELINE_FILES。参照: `docs/PUBLIC_BASELINE_AUDIT.md`, `docs/PUBLIC_BASELINE_FILES.txt`。runtime参照 15 |
| `config/core_universe.json` | LEGACY_AUDIT | LEGACY_AUDIT | 旧診断・固定版・監査snapshot / PUBLIC_BASELINE_FILES。参照: `INITIALIZE_WORK.md`, `docs/PUBLIC_BASELINE_FILES.txt`。runtime参照 15 |
| `config/failure_record_schema.json` | LEGACY_AUDIT | LEGACY_AUDIT | 旧診断・固定版・監査snapshot / PUBLIC_BASELINE_FILES。参照: `analysis/minimal_forward_trial_design_2026-09-15.md`, `docs/PUBLIC_BASELINE_FILES.txt`。runtime参照 14 |
| `config/failure_review_policy.md` | LEGACY_AUDIT | LEGACY_AUDIT | 旧診断・固定版・監査snapshot / PUBLIC_BASELINE_FILES。参照: `MASTER_PROMPT.md`, `analysis/minimal_forward_trial_design_2026-09-15.md`。runtime参照 17 |
| `config/forward_trial_execution_policy.json` | ACTIVE | KEEP | コードloader / schema・保存互換・研究provenance。参照: `engine/execution_policy.py`, `engine/forward_history.py`。runtime参照 22 |
| `config/fresh_feature_bridge.json` | LEGACY_AUDIT | LEGACY_AUDIT | 旧診断・固定版・監査snapshot / PUBLIC_BASELINE_FILES。参照: `engine/forward_trial_inputs.py`, `engine/fresh_bridge.py`。runtime参照 53 |
| `config/historical_data_quality_policy.json` | ACTIVE | KEEP | コードloader / schema・保存互換・研究provenance。参照: `engine/forward_trial_inputs.py`, `engine/fresh_bridge.py`。runtime参照 50 |
| `config/historical_pit_admission_v1.json` | ACTIVE | KEEP | コードloader / schema・保存互換・研究provenance。参照: `engine/historical_admission.py`, `scripts/check_historical_admission.py`。runtime参照 8 |
| `config/historical_pit_source_evidence_v1.json` | LEGACY_AUDIT | LEGACY_AUDIT | 旧local inventoryのsource調査根拠。参照: `engine/parallel_training_local.py`。runtime参照 8 |
| `config/jev_news_filter_v1.json` | LEGACY_AUDIT | LEGACY_AUDIT | 日次未使用のnews研究filter契約。参照: `engine/jev_news.py`。runtime参照 5 |
| `config/jpx_acquisition_binding_v1.json` | LEGACY_AUDIT | LEGACY_AUDIT | 旧診断・固定版・監査snapshot / PUBLIC_BASELINE_FILES。runtime参照 1 |
| `config/jpx_acquisition_binding_v2.json` | LEGACY_AUDIT | LEGACY_AUDIT | 旧診断・固定版・監査snapshot / PUBLIC_BASELINE_FILES。参照: `providers/jp/jpx_manual/acquisition_binding.py`, `docs/LEGACY_STOP_REVIEW.md`。runtime参照 9 |
| `config/jpx_computer_use_policy.json` | LEGACY_AUDIT | LEGACY_AUDIT | 旧診断・固定版・監査snapshot / PUBLIC_BASELINE_FILES。参照: `config/operation_policy_v2.md`, `config/price_source_contract.md`。runtime参照 19 |
| `config/jpx_daily_acquisition_config.json` | ACTIVE | KEEP | コードloader / schema・保存互換・研究provenance。参照: `providers/jp/jpx_manual/acquisition_binding.py`, `providers/jp/jpx_manual/cleanup.py`。runtime参照 73 |
| `config/market_rules.json` | LEGACY_AUDIT | LEGACY_AUDIT | 旧診断・固定版・監査snapshot / PUBLIC_BASELINE_FILES。参照: `docs/PUBLIC_BASELINE_FILES.txt`。runtime参照 12 |
| `config/minimal_forecast_schema.json` | ACTIVE | KEEP | コードloader / schema・保存互換・研究provenance。参照: `providers/jp/jpx_manual/cleanup.py`, `tests/test_jpx_retention.py`。runtime参照 14 |
| `config/minimal_forward_trial_config.json` | LEGACY_AUDIT | LEGACY_AUDIT | 旧診断・固定版・監査snapshot / PUBLIC_BASELINE_FILES。参照: `engine/execution_policy.py`, `engine/forward_trial_inputs.py`。runtime参照 39 |
| `config/minimal_live_feature_spec.json` | LEGACY_AUDIT | LEGACY_AUDIT | 旧診断・固定版・監査snapshot / PUBLIC_BASELINE_FILES。参照: `tests/test_minimal_trial_engine.py`, `config/minimal_forward_trial_config.json`。runtime参照 28 |
| `config/minimal_trial_engine.json` | LEGACY_AUDIT | LEGACY_AUDIT | 旧診断・固定版・監査snapshot / PUBLIC_BASELINE_FILES。参照: `config/version_history.md`, `docs/PUBLIC_BASELINE_FILES.txt`。runtime参照 40 |
| `config/model_registry.json` | ACTIVE | KEEP | コードloader / schema・保存互換・研究provenance。参照: `engine/model_registry.py`, `tests/test_daily_forecast.py` |
| `config/normalized_market_schema.json` | ACTIVE | KEEP | コードloader / schema・保存互換・研究provenance。参照: `engine/forward_artifacts.py`, `providers/jp/jpx_manual/acquisition_binding.py`。runtime参照 34 |
| `config/official_gap_policy.json` | ACTIVE | KEEP | コードloader / schema・保存互換・研究provenance。参照: `engine/historical_close_bridge.py`, `engine/parallel_training_local.py`。runtime参照 78 |
| `config/operation_policy_v2.md` | LEGACY_AUDIT | LEGACY_AUDIT | 旧診断・固定版・監査snapshot / PUBLIC_BASELINE_FILES。参照: `providers/jp/jpx_manual/acquisition_binding.py`, `providers/jp/jpx_manual/legacy_stop_review.py`。runtime参照 37 |
| `config/parallel_forecast_freeze_schema.json` | ACTIVE | KEEP | コードloader / schema・保存互換・研究provenance。参照: `engine/parallel_schema.py`, `tests/test_parallel_data.py`。runtime参照 5 |
| `config/parallel_forward_trial_v1.json` | ACTIVE | KEEP | コードloader / schema・保存互換・研究provenance。参照: `engine/parallel_data.py`, `engine/parallel_training_local.py`。runtime参照 10 |
| `config/parallel_training_dataset_v1.json` | ACTIVE | KEEP | コードloader / schema・保存互換・研究provenance。参照: `engine/parallel_training.py`。runtime参照 9 |
| `config/price_source_contract.md` | ACTIVE | KEEP | コードloader / schema・保存互換・研究provenance。参照: `engine/parallel_training_local.py`, `analysis/minimal_forward_trial_design_2026-09-15.md`。runtime参照 24 |
| `config/primary_forward_trial_v1.json` | ACTIVE | KEEP | コードloader / schema・保存互換・研究provenance。参照: `engine/forward_storage.py`, `engine/forward_trial_inputs.py`。runtime参照 13 |
| `config/provider_registry.json` | LEGACY_AUDIT | LEGACY_AUDIT | 旧診断・固定版・監査snapshot / PUBLIC_BASELINE_FILES。参照: `MASTER_PROMPT.md`, `config/analysis_config.md`。runtime参照 22 |
| `config/raw_data_retention_policy.json` | ACTIVE | KEEP | コードloader / schema・保存互換・研究provenance。参照: `providers/jp/jpx_manual/cleanup.py`, `tests/test_jpx_retention.py`。runtime参照 19 |
| `config/rotation_construction_plan.md` | LEGACY_AUDIT | LEGACY_AUDIT | 旧診断・固定版・監査snapshot / PUBLIC_BASELINE_FILES。参照: `config/rotation_universe.json`, `config/version_history.md`。runtime参照 18 |
| `config/rotation_universe.json` | LEGACY_AUDIT | LEGACY_AUDIT | 旧診断・固定版・監査snapshot / PUBLIC_BASELINE_FILES。参照: `INITIALIZE_WORK.md`, `docs/PUBLIC_BASELINE_FILES.txt`。runtime参照 15 |
| `config/storage_contract.md` | ACTIVE | KEEP | コードloader / schema・保存互換・研究provenance。参照: `engine/parallel_training_local.py`, `docs/PUBLIC_BASELINE_FILES.txt`。runtime参照 17 |
| `config/threshold_spec.json` | ACTIVE | KEEP | コードloader / schema・保存互換・研究provenance。参照: `engine/forward_trial_inputs.py`, `engine/minimal_trial.py`。runtime参照 37 |
| `config/token_budget.md` | LEGACY_AUDIT | LEGACY_AUDIT | 旧診断・固定版・監査snapshot / PUBLIC_BASELINE_FILES。参照: `MASTER_PROMPT.md`, `analysis/minimal_forward_trial_design_2026-09-15.md`。runtime参照 17 |
| `config/trial_score_schema.json` | ACTIVE | KEEP | コードloader / schema・保存互換・研究provenance。参照: `providers/jp/jpx_manual/cleanup.py`, `tests/test_jpx_retention.py`。runtime参照 14 |
| `config/version_history.md` | LEGACY_AUDIT | LEGACY_AUDIT | 旧診断・固定版・監査snapshot / PUBLIC_BASELINE_FILES。参照: `INITIALIZE_WORK.md`, `docs/PUBLIC_BASELINE_FILES.txt`。runtime参照 21 |
| `docs/ARCHITECTURE.md` | ACTIVE | KEEP | 現役仕様（移行記録を併記する文書を含む）。参照: `README.md`, `docs/DAILY_FORECAST_REFACTOR.md`。runtime参照 14 |
| `docs/BASELINE_STATUS.md` | LEGACY_AUDIT | LEGACY_AUDIT | 過去validation / migration / 公開境界の固定記録。参照: `docs/PUBLIC_BASELINE_AUDIT.md`, `docs/PUBLIC_BASELINE_FILES.txt`。runtime参照 11 |
| `docs/BIGDATA_FMP_LIVE_ADAPTER.md` | ACTIVE | KEEP | 現役仕様（移行記録を併記する文書を含む）。参照: `docs/ARCHITECTURE.md`, `docs/DAILY_FORECAST_REFACTOR.md` |
| `docs/DAILY_FORECAST_REFACTOR.md` | ACTIVE | KEEP | 現役仕様（移行記録を併記する文書を含む）。参照: `scripts/run_daily_forward.py`, `00_START_HERE.md` |
| `docs/EFFICIENCY_HARDENING.md` | LEGACY_AUDIT | LEGACY_AUDIT | 過去validation / migration / 公開境界の固定記録。参照: `docs/LEGACY_STOP_REVIEW.md`。runtime参照 1 |
| `docs/FORWARD_INFRASTRUCTURE_10C_7B2.md` | LEGACY_AUDIT | LEGACY_AUDIT | 過去validation / migration / 公開境界の固定記録。runtime参照 1 |
| `docs/FORWARD_REPAIR_10C_7A.md` | LEGACY_AUDIT | LEGACY_AUDIT | 過去validation / migration / 公開境界の固定記録。参照: `docs/JPX_PUBLICATION_MONITOR.md`。runtime参照 1 |
| `docs/FRESH_EPHEMERAL_FORWARD_TRIAL.md` | LEGACY_AUDIT | LEGACY_AUDIT | 過去validation / migration / 公開境界の固定記録。runtime参照 6 |
| `docs/HISTORICAL_PIT_ADMISSION.md` | ACTIVE | KEEP | 現役仕様（移行記録を併記する文書を含む）。参照: `docs/PIT_PARALLEL_TRAINING.md`。runtime参照 3 |
| `docs/JPX_PUBLICATION_MONITOR.md` | ACTIVE | KEEP | 現役仕様（移行記録を併記する文書を含む）。参照: `docs/DAILY_FORECAST_REFACTOR.md`。runtime参照 1 |
| `docs/LEGACY_STOP_REVIEW.md` | LEGACY_AUDIT | LEGACY_AUDIT | 過去validation / migration / 公開境界の固定記録。runtime参照 7 |
| `docs/LOCAL_RESULTS_POLICY.md` | ACTIVE | KEEP | 現役仕様（移行記録を併記する文書を含む）。参照: `00_START_HERE.md`, `docs/ARCHITECTURE.md` |
| `docs/OFFICIAL_FORECAST_ONE_SHOT_2026-10-16.md` | ACTIVE | KEEP | 現役仕様（移行記録を併記する文書を含む） |
| `docs/OPERATING_POLICY.md` | ACTIVE | KEEP | 現役仕様（移行記録を併記する文書を含む）。参照: `00_START_HERE.md`, `MASTER_PROMPT.md`。runtime参照 17 |
| `docs/PARALLEL_FORWARD_MODELS.md` | ACTIVE | KEEP | 現役仕様（移行記録を併記する文書を含む）。参照: `docs/PRIMARY_FORWARD_TRIAL.md`。runtime参照 3 |
| `docs/PARTIAL_TICKER.md` | LEGACY_AUDIT | LEGACY_AUDIT | 過去validation / migration / 公開境界の固定記録。runtime参照 6 |
| `docs/PIT_PARALLEL_TRAINING.md` | ACTIVE | KEEP | 現役仕様（移行記録を併記する文書を含む）。runtime参照 3 |
| `docs/PRIMARY_FORWARD_TRIAL.md` | LEGACY_AUDIT | LEGACY_AUDIT | 過去validation / migration / 公開境界の固定記録。参照: `docs/DAILY_FORECAST_REFACTOR.md`, `docs/FRESH_EPHEMERAL_FORWARD_TRIAL.md`。runtime参照 4 |
| `docs/PUBLIC_BASELINE_AUDIT.md` | LEGACY_AUDIT | LEGACY_AUDIT | 過去validation / migration / 公開境界の固定記録。参照: `docs/BASELINE_STATUS.md`, `docs/PUBLIC_BASELINE_FILES.txt`。runtime参照 14 |
| `docs/PUBLIC_BASELINE_FILES.txt` | LEGACY_AUDIT | LEGACY_AUDIT | 過去validation / migration / 公開境界の固定記録。参照: `docs/PUBLIC_BASELINE_AUDIT.md`。runtime参照 14 |
| `engine/cache_audit.py` | LEGACY_AUDIT | LEGACY_AUDIT | 旧API・過去検証の生成元 / tests・監査参照。参照: `docs/PUBLIC_BASELINE_FILES.txt`。runtime参照 13 |
| `engine/execution_policy.py` | ACTIVE | KEEP | 日次/Historyのimport・保存reader依存。参照: `engine/forward_history.py`, `engine/forward_trial_forecast.py`。runtime参照 6 |
| `engine/forward_artifacts.py` | ACTIVE | KEEP | 日次/Historyのimport・保存reader依存。参照: `engine/forward_history.py`, `engine/forward_storage.py`。runtime参照 4 |
| `engine/forward_history.py` | ACTIVE | KEEP | 日次/Historyのimport・保存reader依存。参照: `engine/forward_trial_inputs.py`, `tests/test_daily_forecast.py`。runtime参照 1 |
| `engine/forward_storage.py` | ACTIVE | KEEP | 日次/Historyのimport・保存reader依存。参照: `engine/forward_artifacts.py`, `engine/forward_history.py`。runtime参照 7 |
| `engine/forward_trial_forecast.py` | LEGACY_AUDIT | LEGACY_AUDIT | 旧API・過去検証の生成元 / tests・監査参照。参照: `engine/refresh_runtime_snapshot.py`, `tests/test_daily_forecast.py`。runtime参照 4 |
| `engine/forward_trial_inputs.py` | ACTIVE | KEEP | 日次/Historyのimport・保存reader依存。参照: `engine/forward_history.py`, `engine/forward_trial_forecast.py`。runtime参照 6 |
| `engine/fresh_bridge.py` | ACTIVE | KEEP | 日次/Historyのimport・保存reader依存。参照: `engine/execution_policy.py`, `engine/forward_trial_inputs.py`。runtime参照 19 |
| `engine/historical_admission.py` | ACTIVE | KEEP | 日次/Historyのimport・保存reader依存。参照: `engine/parallel_training.py`, `engine/parallel_training_local.py`。runtime参照 8 |
| `engine/historical_close_bridge.py` | ACTIVE | KEEP | 日次/Historyのimport・保存reader依存。参照: `engine/forward_history.py`, `engine/forward_trial_inputs.py`。runtime参照 15 |
| `engine/historical_quality.py` | ACTIVE | KEEP | 日次/Historyのimport・保存reader依存。参照: `engine/fresh_bridge.py`, `engine/manual_gap_bootstrap.py`。runtime参照 18 |
| `engine/input_resolver.py` | ACTIVE | KEEP | 日次/Historyのimport・保存reader依存。参照: `engine/forward_storage.py`, `engine/forward_trial_inputs.py` |
| `engine/jev_news.py` | LEGACY_AUDIT | LEGACY_AUDIT | 旧API・過去検証の生成元 / tests・監査参照。参照: `tests/test_jev_news.py`。runtime参照 4 |
| `engine/late_research.py` | LEGACY_AUDIT | LEGACY_AUDIT | 旧API・過去検証の生成元 / tests・監査参照。参照: `tests/test_late_research.py`, `config/minimal_forward_trial_config.json`。runtime参照 42 |
| `engine/local_results.py` | ACTIVE | KEEP | 日次/Historyのimport・保存reader依存。参照: `scripts/run_daily_forward.py`, `tests/test_local_results.py` |
| `engine/manual_gap_bootstrap.py` | LEGACY_AUDIT | LEGACY_AUDIT | 旧API・過去検証の生成元 / tests・監査参照。参照: `docs/PUBLIC_BASELINE_FILES.txt`。runtime参照 12 |
| `engine/minimal_trial.py` | ACTIVE | KEEP | 日次/Historyのimport・保存reader依存。参照: `engine/cache_audit.py`, `engine/execution_policy.py`。runtime参照 31 |
| `engine/model_registry.py` | ACTIVE | KEEP | 日次/Historyのimport・保存reader依存。参照: `engine/parallel_runner.py`, `tests/test_daily_forecast.py` |
| `engine/official_gap.py` | ACTIVE | KEEP | 日次/Historyのimport・保存reader依存。参照: `engine/historical_close_bridge.py`, `engine/manual_gap_bootstrap.py`。runtime参照 19 |
| `engine/one_session_dry_run.py` | LEGACY_AUDIT | LEGACY_AUDIT | 旧API・過去検証の生成元 / tests・監査参照。参照: `providers/jp/jpx_manual/acquisition_binding.py`, `tests/test_efficiency_hardening.py`。runtime参照 12 |
| `engine/parallel_data.py` | ACTIVE | KEEP | 日次/Historyのimport・保存reader依存。参照: `engine/forward_storage.py`, `engine/forward_trial_forecast.py`。runtime参照 4 |
| `engine/parallel_models.py` | ACTIVE | KEEP | 日次/Historyのimport・保存reader依存。参照: `engine/parallel_runner.py`, `tests/test_parallel_models.py`。runtime参照 4 |
| `engine/parallel_runner.py` | ACTIVE | KEEP | 日次/Historyのimport・保存reader依存。参照: `scripts/run_daily_forward.py`, `tests/test_daily_forecast.py`。runtime参照 4 |
| `engine/parallel_schema.py` | ACTIVE | KEEP | 日次/Historyのimport・保存reader依存。参照: `engine/parallel_models.py`, `engine/parallel_runner.py`。runtime参照 4 |
| `engine/parallel_training.py` | ACTIVE | KEEP | 日次/Historyのimport・保存reader依存。参照: `engine/parallel_models.py`, `engine/parallel_training_local.py`。runtime参照 10 |
| `engine/parallel_training_local.py` | LEGACY_AUDIT | LEGACY_AUDIT | 旧API・過去検証の生成元 / tests・監査参照。参照: `tests/test_parallel_training.py`。runtime参照 10 |
| `engine/partial_ticker.py` | LEGACY_AUDIT | LEGACY_AUDIT | 旧API・過去検証の生成元 / tests・監査参照。参照: `engine/forward_trial_inputs.py`, `tests/test_partial_ticker.py`。runtime参照 7 |
| `engine/primary_readiness.py` | LEGACY_AUDIT | LEGACY_AUDIT | 旧API・過去検証の生成元 / tests・監査参照。参照: `engine/forward_trial_forecast.py`, `engine/forward_trial_inputs.py`。runtime参照 4 |
| `engine/prospective_pit.py` | LEGACY_AUDIT | LEGACY_AUDIT | 旧API・過去検証の生成元 / tests・監査参照。参照: `engine/forward_trial_forecast.py`, `engine/forward_trial_inputs.py`。runtime参照 4 |
| `engine/refresh_runtime_snapshot.py` | LEGACY_AUDIT | LEGACY_AUDIT | 旧API・過去検証の生成元 / tests・監査参照。参照: `config/jpx_daily_acquisition_config.json`, `config/version_history.md`。runtime参照 31 |
| `engine/run_quality_audit.py` | LEGACY_AUDIT | LEGACY_AUDIT | 旧API・過去検証の生成元 / tests・監査参照。参照: `docs/PUBLIC_BASELINE_FILES.txt`。runtime参照 13 |
| `historical_shocks/.keep` | LEGACY_AUDIT | LEGACY_AUDIT | 初期設計・研究定義・公開baseline固定一覧 / 過去snapshot。参照: `docs/PUBLIC_BASELINE_FILES.txt`。runtime参照 11 |
| `historical_shocks/shock_library.json` | LEGACY_AUDIT | LEGACY_AUDIT | 初期設計・研究定義・公開baseline固定一覧 / 過去snapshot。参照: `INITIALIZE_WORK.md`, `config/storage_contract.md`。runtime参照 18 |
| `models/lightgbm/__init__.py` | ACTIVE | KEEP | Registry logic_hashes / _daily_predict / shadow freeze読取り。参照: `engine/parallel_models.py`, `tests/test_parallel_models.py`。runtime参照 5 |
| `models/linear_pool/__init__.py` | ACTIVE | KEEP | Registry logic_hashes / _daily_predict / shadow freeze読取り。参照: `engine/forward_storage.py`, `engine/forward_trial_forecast.py`。runtime参照 7 |
| `models/logistic/__init__.py` | ACTIVE | KEEP | Registry logic_hashes / _daily_predict / shadow freeze読取り。参照: `engine/parallel_models.py`, `config/model_registry.json`。runtime参照 5 |
| `providers/jp/bigdata/adapter.py` | ACTIVE | KEEP | 日次provider / acquisition・parser・retention依存。参照: `providers/jp/bigdata/live.py`, `tests/test_bigdata_provider_adapter.py` |
| `providers/jp/bigdata/forward.py` | ACTIVE | KEEP | 日次provider / acquisition・parser・retention依存。参照: `scripts/run_daily_forward.py`, `tests/test_daily_live_callback.py` |
| `providers/jp/bigdata/live.py` | ACTIVE | KEEP | 日次provider / acquisition・parser・retention依存。参照: `tests/test_bigdata_provider_adapter.py`, `docs/ARCHITECTURE.md` |
| `providers/jp/jpx_manual/ONE_SHOT_PLAN.md` | LEGACY_AUDIT | LEGACY_AUDIT | binding hash / 旧取得・provider監査・回帰。参照: `docs/PUBLIC_BASELINE_FILES.txt`。runtime参照 13 |
| `providers/jp/jpx_manual/README.md` | LEGACY_AUDIT | LEGACY_AUDIT | binding hash / 旧取得・provider監査・回帰。参照: `config/minimal_forward_trial_config.json`, `config/price_source_contract.md`。runtime参照 33 |
| `providers/jp/jpx_manual/acquisition.py` | LEGACY_AUDIT | LEGACY_AUDIT | binding hash / 旧取得・provider監査・回帰。参照: `providers/jp/jpx_manual/acquisition_binding.py`, `tests/test_jpx_publication.py`。runtime参照 24 |
| `providers/jp/jpx_manual/acquisition_binding.py` | LEGACY_AUDIT | LEGACY_AUDIT | binding hash / 旧取得・provider監査・回帰。参照: `scripts/install_jpx_publication_monitor.py`, `scripts/monitor_jpx_publication.py`。runtime参照 9 |
| `providers/jp/jpx_manual/cleanup.py` | ACTIVE | KEEP | 日次provider / acquisition・parser・retention依存。参照: `tests/test_jpx_historical_direct.py`, `tests/test_jpx_retention.py`。runtime参照 16 |
| `providers/jp/jpx_manual/historical_direct.py` | ACTIVE | KEEP | 日次provider / acquisition・parser・retention依存。参照: `engine/forward_history.py`, `providers/jp/jpx_manual/acquisition_binding.py`。runtime参照 47 |
| `providers/jp/jpx_manual/historical_policy_v2.py` | ACTIVE | KEEP | 日次provider / acquisition・parser・retention依存。参照: `providers/jp/jpx_manual/acquisition_binding.py`, `providers/jp/jpx_manual/historical_direct.py`。runtime参照 29 |
| `providers/jp/jpx_manual/legacy_stop_review.py` | LEGACY_AUDIT | LEGACY_AUDIT | binding hash / 旧取得・provider監査・回帰。参照: `providers/jp/jpx_manual/acquisition_binding.py`, `scripts/install_jpx_publication_monitor.py`。runtime参照 30 |
| `providers/jp/jpx_manual/parser.py` | ACTIVE | KEEP | 日次provider / acquisition・parser・retention依存。参照: `providers/jp/jpx_manual/acquisition_binding.py`, `providers/jp/jpx_manual/historical_direct.py`。runtime参照 39 |
| `providers/jp/yfinance/README.md` | LEGACY_AUDIT | LEGACY_AUDIT | binding hash / 旧取得・provider監査・回帰。参照: `docs/PUBLIC_BASELINE_FILES.txt`。runtime参照 12 |
| `providers/jp/yfinance/adapter.py` | LEGACY_AUDIT | LEGACY_AUDIT | binding hash / 旧取得・provider監査・回帰。参照: `engine/parallel_training_local.py`, `docs/PUBLIC_BASELINE_FILES.txt`。runtime参照 18 |
| `requirements-parallel-models.txt` | ACTIVE | KEEP | 日次案内 / ignore境界 / offline依存版固定。runtime参照 4 |
| `research/spillover/.gitkeep` | LEGACY_AUDIT | LEGACY_AUDIT | 初期設計・研究定義・公開baseline固定一覧 / 過去snapshot。参照: `docs/PUBLIC_BASELINE_FILES.txt`。runtime参照 11 |
| `scripts/bigdata_tool_host.js` | ACTIVE | KEEP | 日次CLI / live host / sensor / strict JSON依存。参照: `tests/test_bigdata_tool_host.js`, `docs/ARCHITECTURE.md` |
| `scripts/check_historical_admission.py` | LEGACY_AUDIT | LEGACY_AUDIT | 独立再計算 / 旧install・rebindの監査手順。runtime参照 4 |
| `scripts/check_parallel_training_dataset.py` | LEGACY_AUDIT | LEGACY_AUDIT | 独立再計算 / 旧install・rebindの監査手順。参照: `scripts/check_historical_admission.py`。runtime参照 3 |
| `scripts/check_prospective_pit.py` | LEGACY_AUDIT | LEGACY_AUDIT | 独立再計算 / 旧install・rebindの監査手順。参照: `tests/test_prospective_pit.py`。runtime参照 4 |
| `scripts/forecast_not_run_ledger.py` | ACTIVE | KEEP | 日次CLI / live host / sensor / strict JSON依存。参照: `engine/execution_policy.py`, `engine/forward_storage.py`。runtime参照 4 |
| `scripts/install_jpx_publication_monitor.py` | LEGACY_AUDIT | LEGACY_AUDIT | 独立再計算 / 旧install・rebindの監査手順。参照: `scripts/monitor_jpx_publication.py`, `tests/test_efficiency_hardening.py`。runtime参照 7 |
| `scripts/monitor_jpx_publication.py` | ACTIVE | KEEP | 日次CLI / live host / sensor / strict JSON依存。参照: `scripts/install_jpx_publication_monitor.py`, `tests/test_efficiency_hardening.py`。runtime参照 6 |
| `scripts/run_daily_forward.py` | ACTIVE | KEEP | 日次CLI / live host / sensor / strict JSON依存。参照: `tests/test_daily_live_callback.py`, `tests/test_local_results.py` |
| `tests/fixtures/.gitkeep` | TEST_ONLY | KEEP | unittest / Node suite・共用fixture（旧契約の回帰も保持）。参照: `docs/PUBLIC_BASELINE_FILES.txt`。runtime参照 11 |
| `tests/fresh_receipt_fixture.py` | TEST_ONLY | KEEP | unittest / Node suite・共用fixture（旧契約の回帰も保持）。参照: `tests/test_fresh_bridge_evidence.py`, `tests/test_historical_close_bridge.py`。runtime参照 5 |
| `tests/parallel_fixture.py` | TEST_ONLY | KEEP | unittest / Node suite・共用fixture（旧契約の回帰も保持）。runtime参照 3 |
| `tests/test_bigdata_provider_adapter.py` | TEST_ONLY | KEEP | unittest / Node suite・共用fixture（旧契約の回帰も保持） |
| `tests/test_bigdata_tool_host.js` | TEST_ONLY | KEEP | unittest / Node suite・共用fixture（旧契約の回帰も保持）。参照: `docs/BIGDATA_FMP_LIVE_ADAPTER.md` |
| `tests/test_daily_forecast.py` | TEST_ONLY | KEEP | unittest / Node suite・共用fixture（旧契約の回帰も保持）。参照: `tests/test_daily_live_callback.py`, `tests/test_local_results.py` |
| `tests/test_daily_live_callback.py` | TEST_ONLY | KEEP | unittest / Node suite・共用fixture（旧契約の回帰も保持） |
| `tests/test_daily_storage.py` | TEST_ONLY | KEEP | unittest / Node suite・共用fixture（旧契約の回帰も保持） |
| `tests/test_efficiency_hardening.py` | TEST_ONLY | KEEP | unittest / Node suite・共用fixture（旧契約の回帰も保持）。参照: `docs/DAILY_FORECAST_REFACTOR.md`。runtime参照 1 |
| `tests/test_execution_policy.py` | TEST_ONLY | KEEP | unittest / Node suite・共用fixture（旧契約の回帰も保持）。runtime参照 5 |
| `tests/test_forward_history_refresh.py` | TEST_ONLY | KEEP | unittest / Node suite・共用fixture（旧契約の回帰も保持）。runtime参照 1 |
| `tests/test_forward_trial_forecast.py` | TEST_ONLY | KEEP | unittest / Node suite・共用fixture（旧契約の回帰も保持）。参照: `docs/DAILY_FORECAST_REFACTOR.md`。runtime参照 3 |
| `tests/test_fresh_bridge.py` | TEST_ONLY | KEEP | unittest / Node suite・共用fixture（旧契約の回帰も保持）。参照: `docs/PUBLIC_BASELINE_FILES.txt`。runtime参照 14 |
| `tests/test_fresh_bridge_evidence.py` | TEST_ONLY | KEEP | unittest / Node suite・共用fixture（旧契約の回帰も保持）。参照: `docs/PUBLIC_BASELINE_FILES.txt`。runtime参照 13 |
| `tests/test_fresh_ephemeral.py` | TEST_ONLY | KEEP | unittest / Node suite・共用fixture（旧契約の回帰も保持）。参照: `tests/test_daily_forecast.py`, `tests/test_daily_live_callback.py`。runtime参照 5 |
| `tests/test_fresh_timezone.py` | TEST_ONLY | KEEP | unittest / Node suite・共用fixture（旧契約の回帰も保持）。参照: `tests/test_bigdata_provider_adapter.py`, `docs/DAILY_FORECAST_REFACTOR.md` |
| `tests/test_historical_admission.py` | TEST_ONLY | KEEP | unittest / Node suite・共用fixture（旧契約の回帰も保持）。runtime参照 4 |
| `tests/test_historical_close_bridge.py` | TEST_ONLY | KEEP | unittest / Node suite・共用fixture（旧契約の回帰も保持）。参照: `docs/PUBLIC_BASELINE_FILES.txt`。runtime参照 13 |
| `tests/test_jev_news.py` | TEST_ONLY | KEEP | unittest / Node suite・共用fixture（旧契約の回帰も保持）。runtime参照 3 |
| `tests/test_jpx_acceptance_regression.py` | TEST_ONLY | KEEP | unittest / Node suite・共用fixture（旧契約の回帰も保持）。runtime参照 6 |
| `tests/test_jpx_challenge_ledger_regression.py` | TEST_ONLY | KEEP | unittest / Node suite・共用fixture（旧契約の回帰も保持）。runtime参照 6 |
| `tests/test_jpx_crash_safety.py` | TEST_ONLY | KEEP | unittest / Node suite・共用fixture（旧契約の回帰も保持）。runtime参照 6 |
| `tests/test_jpx_daily_acquisition.py` | TEST_ONLY | KEEP | unittest / Node suite・共用fixture（旧契約の回帰も保持） |
| `tests/test_jpx_general_admission.py` | TEST_ONLY | KEEP | unittest / Node suite・共用fixture（旧契約の回帰も保持）。runtime参照 1 |
| `tests/test_jpx_historical_direct.py` | TEST_ONLY | KEEP | unittest / Node suite・共用fixture（旧契約の回帰も保持）。参照: `tests/test_jpx_retention_registration.py`, `tests/test_legacy_interrupted_attempt.py`。runtime参照 14 |
| `tests/test_jpx_json_discovery.py` | TEST_ONLY | KEEP | unittest / Node suite・共用fixture（旧契約の回帰も保持）。参照: `docs/PUBLIC_BASELINE_FILES.txt`。runtime参照 11 |
| `tests/test_jpx_jst_observation_day.py` | TEST_ONLY | KEEP | unittest / Node suite・共用fixture（旧契約の回帰も保持）。runtime参照 6 |
| `tests/test_jpx_pdf_security_performance.py` | TEST_ONLY | KEEP | unittest / Node suite・共用fixture（旧契約の回帰も保持）。runtime参照 17 |
| `tests/test_jpx_policy_v2.py` | TEST_ONLY | KEEP | unittest / Node suite・共用fixture（旧契約の回帰も保持）。参照: `tests/test_jpx_daily_acquisition.py`, `tests/test_jpx_general_admission.py`。runtime参照 6 |
| `tests/test_jpx_policy_v2_regression.py` | TEST_ONLY | KEEP | unittest / Node suite・共用fixture（旧契約の回帰も保持）。runtime参照 6 |
| `tests/test_jpx_publication.py` | TEST_ONLY | KEEP | unittest / Node suite・共用fixture（旧契約の回帰も保持）。参照: `docs/PUBLIC_BASELINE_FILES.txt`。runtime参照 12 |
| `tests/test_jpx_publication_monitor.py` | TEST_ONLY | KEEP | unittest / Node suite・共用fixture（旧契約の回帰も保持）。参照: `tests/test_efficiency_hardening.py`, `tests/test_monitor_final_window.py`。runtime参照 1 |
| `tests/test_jpx_retention.py` | TEST_ONLY | KEEP | unittest / Node suite・共用fixture（旧契約の回帰も保持）。参照: `docs/PUBLIC_BASELINE_FILES.txt`。runtime参照 13 |
| `tests/test_jpx_retention_registration.py` | TEST_ONLY | KEEP | unittest / Node suite・共用fixture（旧契約の回帰も保持） |
| `tests/test_late_research.py` | TEST_ONLY | KEEP | unittest / Node suite・共用fixture（旧契約の回帰も保持）。参照: `config/version_history.md`, `docs/PUBLIC_BASELINE_FILES.txt`。runtime参照 15 |
| `tests/test_legacy_interrupted_attempt.py` | TEST_ONLY | KEEP | unittest / Node suite・共用fixture（旧契約の回帰も保持）。runtime参照 17 |
| `tests/test_legacy_release_renewal.py` | TEST_ONLY | KEEP | unittest / Node suite・共用fixture（旧契約の回帰も保持）。参照: `tests/test_efficiency_hardening.py`, `tests/test_monitor_release_transition.py`。runtime参照 17 |
| `tests/test_legacy_stop_review.py` | TEST_ONLY | KEEP | unittest / Node suite・共用fixture（旧契約の回帰も保持）。参照: `tests/test_efficiency_hardening.py`, `tests/test_legacy_interrupted_attempt.py`。runtime参照 20 |
| `tests/test_local_results.py` | TEST_ONLY | KEEP | unittest / Node suite・共用fixture（旧契約の回帰も保持） |
| `tests/test_minimal_trial_engine.py` | TEST_ONLY | KEEP | unittest / Node suite・共用fixture（旧契約の回帰も保持）。参照: `tests/test_fresh_bridge.py`, `tests/test_fresh_ephemeral.py`。runtime参照 19 |
| `tests/test_monitor_final_window.py` | TEST_ONLY | KEEP | unittest / Node suite・共用fixture（旧契約の回帰も保持）。参照: `tests/test_monitor_rebind.py`, `docs/DAILY_FORECAST_REFACTOR.md`。runtime参照 1 |
| `tests/test_monitor_rebind.py` | TEST_ONLY | KEEP | unittest / Node suite・共用fixture（旧契約の回帰も保持）。runtime参照 1 |
| `tests/test_monitor_release_transition.py` | TEST_ONLY | KEEP | unittest / Node suite・共用fixture（旧契約の回帰も保持）。runtime参照 5 |
| `tests/test_official_gap.py` | TEST_ONLY | KEEP | unittest / Node suite・共用fixture（旧契約の回帰も保持）。参照: `config/version_history.md`, `docs/PUBLIC_BASELINE_FILES.txt`。runtime参照 17 |
| `tests/test_one_session_dry_run.py` | TEST_ONLY | KEEP | unittest / Node suite・共用fixture（旧契約の回帰も保持）。参照: `docs/PUBLIC_BASELINE_AUDIT.md`, `docs/PUBLIC_BASELINE_FILES.txt`。runtime参照 16 |
| `tests/test_parallel_data.py` | TEST_ONLY | KEEP | unittest / Node suite・共用fixture（旧契約の回帰も保持）。runtime参照 3 |
| `tests/test_parallel_models.py` | TEST_ONLY | KEEP | unittest / Node suite・共用fixture（旧契約の回帰も保持）。参照: `docs/DAILY_FORECAST_REFACTOR.md`。runtime参照 3 |
| `tests/test_parallel_training.py` | TEST_ONLY | KEEP | unittest / Node suite・共用fixture（旧契約の回帰も保持）。runtime参照 3 |
| `tests/test_partial_ticker.py` | TEST_ONLY | KEEP | unittest / Node suite・共用fixture（旧契約の回帰も保持）。runtime参照 6 |
| `tests/test_prospective_pit.py` | TEST_ONLY | KEEP | unittest / Node suite・共用fixture（旧契約の回帰も保持）。runtime参照 3 |
| `tests/training_fixture.py` | TEST_ONLY | KEEP | unittest / Node suite・共用fixture（旧契約の回帰も保持）。runtime参照 3 |

本棚卸し文書は整理時に追加したCURRENT / ACTIVEの案内。開始時181ファイルの数には含めない。

## Local-only directory / file分類

同一責務のruntime subtreeはまとめて分類する。照合manifestはrepository外の検証記録に保存し、Raw値をこの文書へコピーしない。

| 対象 | 分類 | 判断・根拠 |
|---|---|---|
| `data/`全体 | GENERATED_RUNTIME | KEEP。正式History、retention、Forward history、Forecast、Freeze、Score、Generation/review/validation等の監査artifact。追加・変更・削除禁止 |
| `state/`, `logs/`, `backups/`, `exports/`, `.forecast_not_run_initialized.json` | GENERATED_RUNTIME | KEEP。旧NOT_RUN、monitor binding、runtime projection等の証跡も含め照合 |
| `local_results/` | GENERATED_RUNTIME | KEEP。Git管理外の共有出力。開始時空でもdirectoryを保持 |
| `config/runtime_status.json`, `config/trial_thresholds_candidate.json`, `config/trial_baselines_candidate.json`, `config/trial_baseline_state_tables_candidate.json` | GENERATED_RUNTIME | KEEP。現役入力・版固定候補を含む。Git追加禁止 |
| `config/data_sources.md`, `MIGRATION_README.md` | LEGACY_AUDIT | KEEP。local移行・source調査資料 |
| `tests/test_historical_quality.py`, `providers/jp/jpx_manual/test_parser.py` | TEST_ONLY | KEEP。取得値を含むためignoredの既存回帰。前者はfull suite対象 |
| `analysis/`の非追跡report / cache / notebook / 応答・検証結果 | GENERATED_RUNTIME | KEEP。過去validation・学習監査の元artifact。tracked研究設計とは区別 |
| `analysis/`の非追跡Python helper | LEGACY_AUDIT / TEST_ONLY | KEEP。取得・品質検証・notebook・確率検証の生成元、旧design/schema/provider tests |
| `.venv/`, `__pycache__/`, その他tool cache | GENERATED_RUNTIME | KEEP。環境・再生成可能cacheであり現役入口と混同しない。既にignored |
| `.git/` | 対象外 | Git管理metadata。履歴・branch・indexは通常commit以外変更しない |

## Docsの分類と統合先

同じ文書に現行仕様と日付付き証跡がある場合、現行仕様部分があればCURRENTとする。HISTORICAL内の旧手順を通常入口として使わない。

| 分類 | path |
|---|---|
| CURRENT | `00_START_HERE.md` |
| CURRENT | `README.md` |
| CURRENT | `docs/ARCHITECTURE.md` |
| CURRENT | `docs/BIGDATA_FMP_LIVE_ADAPTER.md` |
| CURRENT | `docs/DAILY_FORECAST_REFACTOR.md` |
| CURRENT | `docs/LOCAL_RESULTS_POLICY.md` |
| CURRENT | `docs/OFFICIAL_FORECAST_ONE_SHOT_2026-10-16.md` |
| CURRENT | `docs/OPERATING_POLICY.md` |
| CURRENT | `docs/PARALLEL_FORWARD_MODELS.md` |
| CURRENT | `docs/HISTORICAL_PIT_ADMISSION.md` |
| CURRENT | `docs/PIT_PARALLEL_TRAINING.md` |
| CURRENT | `docs/JPX_PUBLICATION_MONITOR.md` |
| CURRENT | `config/price_source_contract.md` |
| CURRENT | `config/storage_contract.md` |
| HISTORICAL | `INITIALIZE_WORK.md` |
| HISTORICAL | `MASTER_PROMPT.md` |
| HISTORICAL | `MIGRATION_README.md` |
| HISTORICAL | `docs/BASELINE_STATUS.md` |
| HISTORICAL | `docs/EFFICIENCY_HARDENING.md` |
| HISTORICAL | `docs/FORWARD_INFRASTRUCTURE_10C_7B2.md` |
| HISTORICAL | `docs/FORWARD_REPAIR_10C_7A.md` |
| HISTORICAL | `docs/FRESH_EPHEMERAL_FORWARD_TRIAL.md` |
| HISTORICAL | `docs/LEGACY_STOP_REVIEW.md` |
| HISTORICAL | `docs/PARTIAL_TICKER.md` |
| HISTORICAL | `docs/PRIMARY_FORWARD_TRIAL.md` |
| HISTORICAL | `docs/PUBLIC_BASELINE_AUDIT.md` |
| HISTORICAL | `providers/jp/jpx_manual/ONE_SHOT_PLAN.md` |
| HISTORICAL | `providers/jp/jpx_manual/README.md` |
| HISTORICAL | `providers/jp/yfinance/README.md` |
| HISTORICAL | `config/analysis_config.md` |
| HISTORICAL | `config/token_budget.md` |
| HISTORICAL | `config/data_sources.md` |
| HISTORICAL | `config/rotation_construction_plan.md` |
| HISTORICAL | `config/failure_review_policy.md` |
| HISTORICAL | `config/version_history.md` |
| HISTORICAL | `config/operation_policy_v2.md` |
| HISTORICAL | `docs/PUBLIC_BASELINE_FILES.txt` |
| DUPLICATE | `該当なし（ファイル単位）` |
| OBSOLETE | `該当なし（ファイル単位）` |

`analysis/minimal_forward_trial_design_2026-09-15.md`、`analysis/model_selection_research_v1.md`はHISTORICALな研究設計として保持。
文書単位のDUPLICATE削除は0。ARCHITECTURE内のmodel roles・失敗方針・評価ラベル・Git運用・design原則はOPERATING_POLICY参照へ統合した。
`DAILY_FORECAST_REFACTOR`はAPI/移行、`BIGDATA_FMP_LIVE_ADAPTER`はprovider/host、`LOCAL_RESULTS_POLICY`は共有契約で責務が異なるため保持。
`JPX_PUBLICATION_MONITOR`は冒頭sensor境界がCURRENT、後半は旧monitor手順のHISTORICAL記録。
`providers/jp/jpx_manual/README.md`や`config/operation_policy_v2.md`はreviewed releaseのhash参照があるため本文・pathを保持。

## READMEを次phaseで更新する材料

1. 通常入口を`run_daily`、低水準runnerをAPIとして示す。tool hostが必要なlive接続はprovider文書へ案内する。
2. 日次ForecastとJPX Historyの2経路を分け、取得後の登録が別操作であることを示す。
3. RegistryのACTIVE 3行とRETIRED 1行、Official v2、Shadow artifact不在時のSKIPを示す。
4. 正式Forecast/FreezeとGit管理外のlocal_results共有4ファイルの関係を示す。
5. 現役仕様・監査記録・研究補助を区別し、旧PRIMARY/review/rebindを通常Runの前提にしない。
6. offline suiteにはlocal-only fixture/configが必要なこと、JS host suiteも別に実行することを明記する。
7. cutoff、UTC/JST、PIT、一意性、Freeze durability等の詳細は正本文書へリンクする。
8. 訂正/replayは予約schemaであり独立した実行APIは未実装、Scoringは日次自動処理ではないことを明記する。

## 検証

| 確認 | 最終結果 |
|---|---|
| targeted（日次 / Fresh / adapter / History / retention / Freeze / local_results） | Python 275 PASS |
| relevant regression（今回変更箇所・旧契約 / PIT / model / efficiency） | Python 202 PASS |
| offline full suite（`unittest.discover('tests')`、ignoredのhistorical quality回帰を含む） | Python 955 PASS、283.703秒 |
| Bigdata tool host full suite（`node --test tests/test_bigdata_tool_host.js`） | Node 12 PASS |
| 上記最終suiteのfail / error / skip / unexpected success / expected failure | すべて0 |
| 重複discovery | 960実行 / 955固有 → 955実行 / 955固有。検証対象の削除0 |
| syntax | repository内Python 305ファイルをcompile（bytecode出力なし）、JS 2ファイルを`node --check` |
| config / model | JSON 35ファイルparse、ACTIVE 3モデルのlogic hash一致、acquisition component hashはinfrastructureを含め開始HEADと一致 |
| 参照 | 内部module importの参照先欠損0、追跡Markdownの壊れた相対リンク0、削除path参照0 |
| runtime保護 | 1,582ファイル（うち`data/` 1,269）をSHA-256・size・mode照合。追加0 / 変更0 / 削除0、directoryの追加・削除0 |
| local_results | directoryを保持、追跡ファイル0、`git check-ignore`で除外を確認 |
| network | request 0、Python network audit event 0、INET syscall試行0 |
| 差分 | 既存8ファイル修正・棚卸し文書1ファイル追加、ファイル削除0・移動0。`git diff --check` PASS |

Python suiteはrepository外のrunnerで実行し、audit hookに加えてseccompでINET socketを禁止した。
禁止はPython / Node / Jev等の子プロセスへ継承し、`strace -f -e trace=network`の記録も確認した。
合成入力の生成・Freeze等はTemporaryDirectory内で行い、production Forecast / Freeze / Scoringは実行していない。
正式artifactの内容や市場値をこの文書へ転記していない。

runtime照合manifestの前後SHA-256:
`a6ece8f3ec12f46e57b886ae78f5671ba2c3fcb71eea3750840c8b99c5102de8`。
検証ログ・参照index・削除前判断・前後manifestはrepository外の `/tmp/forecast-cleanup-07es25a6/` に保存した。
