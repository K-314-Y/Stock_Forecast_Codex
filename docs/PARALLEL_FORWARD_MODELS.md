# Parallel Forward Models

## Purpose
複数modelを同じForward条件で並列実行し、Official ForecastとShadow研究を分離して比較する。
モデル数は固定しない。新しいmodelは開発branchで自由に追加・改善してよい。

## Roles
### OFFICIAL_MODEL
そのtarget sessionの正式Forward Forecastとして評価する1モデル。
実行不能ならその日のOfficial Forecastは `NOT_RUN`。SHADOWを事後的に代打へ昇格させない。

### SHADOW_MODEL
比較・研究用。複数実行可能。
OFFICIAL_MODELが止まっても、必要inputが揃うSHADOWは独立して実行・保存する。
自動でOFFICIAL_MODELへ昇格しない。

## Model metadata
各modelは最低限次を明示する。

- `model_id`
- `version`
- `role`
- `status`: `ACTIVE` / `RETIRED`
- `required_inputs`
- `target_scope`
- `provider_dependencies` またはlogical input route
- `git_commit`

計算式、weight、threshold、AI構成等は改善してよい。変更した場合はversionを更新し、過去Forecastを新ロジックで上書きしない。

## Required input isolation
model/tickerごとに実際に使う入力だけをvalidation対象にする。
未使用dataやoptional inputの欠損はSTOP条件にしない。

例:
- Model A: price + USDJPY -> 両方有効ならRUN
- Model B: price + news -> news全route失敗ならModel BだけSKIP
- Model C: price only -> 他provider障害に関係なくRUN

Tickerも独立計算可能なら、一部ticker欠損で他tickerを止めない。
Core6全体を入力として利用するmodelだけは、そのmodel自身のrequired scopeに従う。

## Alternate routes
modelは特定providerではなくlogical inputへ依存させる。
複数authorized routeがある場合はprimary route失敗後にalternate routeを利用する。
全routeが利用不能になった場合だけ依存model/tickerをSKIPする。
使用route/sourceはForecast LOGに残す。

## AI models
AI outputの完全なdeterminismは要求しない。
代わりにmodel/provider、prompt/version、input references、実行時刻、raw output、final outputをLOGする。
AI/provider障害時はalternate routeがあれば試し、なければ関連modelだけSKIPする。

## Evaluation
主要指標はmulticlass Brier Score。ticker別・期間別の補助比較も可能。

Sample label:
- 0-19 forecasts: `EXPERIMENTAL`
- 20-59: `EARLY`
- 60+: `COMPARABLE`

このラベルはSTOP/昇格条件ではない。成績を見た後に同日のOfficial Modelを差し替えない。

## Forecast integrity
Official Forecastは `generate -> save -> Freeze` 完了で正式化する。
同じtargetのFreeze済みOfficial Forecastは上書きしない。
SHADOW Forecastもmodel/versionを保持して比較可能にする。

公式入力が訂正された場合は元Forecastを保持し、訂正版による結果を `CORRECTED_INPUT_RECALC` として追加する。
Forward成績には当時の `FORWARD_ORIGINAL` を使用する。

## Current baseline lineage
既存の `equal-linear-pool-v1`、`multinomial-logistic-v1`、`lightgbm-multiclass-v1` 等の実装・証跡は削除しない。
ただし「3モデル固定」「Shadow MLが存在するだけで全体を止める」といった旧Task固有制約は今後の一般model architectureには適用しない。
現行コードの移行が完了するまでは実装上の旧gateが残り得る。

## Git workflow
- 開発/研究branchではCodexがmodelを追加・改善・検証してよい。
- `main` へのMergeはユーザーが判断して行う。
- mainへのMergeとOFFICIAL_MODEL昇格は別。
- 過去modelは削除せずRETIRED等で追跡可能にする。
