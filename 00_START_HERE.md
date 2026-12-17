# 00_START_HERE — 通常Runの最小入口

通常Runはこのファイルから開始する。最初からMASTER_PROMPT・analysis・全config・過去ログを読まない。
運用方針の正本は `docs/OPERATING_POLICY.md`。

日次コード入口は `engine.parallel_runner.run_forward`。`config/model_registry.json` の
ACTIVEモデルとその `required_inputs` だけを対象にする。API・保存形式・移行境界は
`docs/DAILY_FORECAST_REFACTOR.md` を参照する。旧 `forward_trial_forecast.run_forward` は退役済み。

## 通常Runの考え方
1. target sessionとcutoffを確認する。
2. 実行する各modelの `required_inputs` を確認する。
3. 必要inputだけ取得・validateする。
4. primary routeが使えなければauthorized alternate routeを試す。
5. 入力が揃ったmodel/tickerだけ実行する。
6. `OFFICIAL_MODEL` はOfficial Forecastとして保存・Freezeする。
7. `SHADOW_MODEL` は比較用に保存する。
8. Outcome確定後に同じ評価規則でScoringする。

日次の共有結果は `scripts.run_daily_forward.run_daily` が正式artifact保存後に
`local_results/SESSION/official_forecast/` へ出力する。
保存ルールと共有ファイルの意味は [LOCAL_RESULTS_POLICY.md](docs/LOCAL_RESULTS_POLICY.md)。
低水準の `engine.parallel_runner.run_forward` を直接使う場合は、返却runを
`engine.local_results.export_run(run, store=使用した正式store)` へ渡す。
共有folderは入力やFreeze判定に使わない。

## STOP / SKIP
予測に関係しないログ・retry・monitor stateの変化では止めない。

- 入力不足 → 関係する `MODEL_SKIP` / `TARGET_SKIP`
- Provider障害 → alternate routeを試し、全route失敗なら関係modelだけSKIP
- Optional/未使用データ欠損 → LOG/WARNのみ
- GLOBAL STOP → 時刻、未来情報混入、Forecast保存破損など全Forecastの信頼性が壊れる場合のみ

日次入口は `current_stops_v2.json`、retry ledger、monitor latest、release generation、
monitor rebind、旧NOT_RUN ledgerを実行gateとして読まない。旧readerは過去証跡の検証用に残す。

## Model roles
- `OFFICIAL_MODEL`: その日の正式評価対象。実行不能ならOfficial ForecastはNOT_RUN。
- `SHADOW_MODEL`: 比較・研究用。複数実行可能。Officialが止まっても独立して継続する。
- SHADOWを結果を見て同日のOfficialへ昇格させない。
- Model logicは改善可能。ただしmodel/version/commitを残す。

## GitHub
`main` が正式コードbranch。
Codexは `dev/*` / `research/*` で自由にmodel追加・改善・検証してよい。
**mainへのMergeはユーザーが行う。** 自動Mergeしない。

## Timing
内部記録はUTC、日本市場のcutoff判定はAsia/Tokyo。
Official Forecastの現行cutoffは08:45 JST。cutoff後に過去Official Forecastをbackfillしない。

## Data revision
公式訂正が確認された場合は元データ・元Forecastを残し、訂正版による再計算を `CORRECTED_INPUT_RECALC` として別保存する。
Forward成績は当時の `FORWARD_ORIGINAL` を維持する。

## 省トークン / 省作業
- Forecastに使わないhistoryやlogを通常Runで一括読込しない。
- 既存valid artifactは再取得しない。
- 無駄なSTOP/rebind/release wrapperを追加しない。
- 新しい安全機構は「無いとForecastまたはForward評価が実際に壊れるか」で必要性を判断する。
