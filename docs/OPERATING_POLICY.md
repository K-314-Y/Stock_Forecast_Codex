# Operating Policy

この文書を日次予測の運用方針の正本とする。安全性は維持するが、正常運用で変化するログ・state・retry情報にForecast停止権限を持たせない。
日次入口は `engine.parallel_runner.run_forward`。Registryと局所validation/SKIPを実装済み。
旧STOP/rebind/release APIは履歴検証・旧取得経路向けに保持し、日次入口から呼ばない。
実コード上の依存関係と検証記録は `docs/DAILY_FORECAST_REFACTOR.md` を参照する。

## 1. 基本原則
- 予測に実際に影響する問題だけ止める。
- 停止範囲は可能な限り `ticker` / `model` に限定する。
- 関係のないmodel/ticker/sessionを巻き込まない。
- 予測に使わないデータの欠損・不整合はForecast gateにしない。
- ログは証拠を残すためのもの。ログ更新そのものをSTOP理由にしない。
- 無駄なstate wrapper、rebind artifact、STOP artifactを増やさない。

## 2. 実行状態
通常は次の4種類だけ使う。

- `RUN` — 必要入力が揃い実行可能。
- `WARN` — 予測値に直接影響しない問題。記録して続行。
- `MODEL_SKIP` / `TARGET_SKIP` — 必要入力・provider等の問題で関係するmodel/tickerだけ実行しない。
- `GLOBAL_STOP` — 全Forecastの信頼性が壊れる場合だけ使用。

GLOBAL_STOPの例:
- システム時刻/cutoff判定が信用できない。
- Forecast保存領域の整合性が壊れている。
- 未来情報が全モデル共通入力へ混入した。
- 全モデル共通の必須計算基盤が破損した。

retry ledger、monitor latest、current_stops、通常logの更新だけではGLOBAL_STOPにしない。

## 3. Forecastの信頼条件
Official Forecastを作る直前に確認するのは次だけ。

1. cutoff前で、未来情報を使っていない。
2. そのmodel/tickerが実際に使用するrequired inputが利用可能で値が有効。
3. target/session対応が正しい。
4. 同じtargetのOfficial Forecastをまだ確定していない。

AI出力の完全再現性は要求しない。使用model、入力、provider/route、実行時刻、raw/final output等はLOGへ残す。

## 4. Models
- `OFFICIAL_MODEL`: target sessionの正式Forward Forecastとして評価する1モデル。
- `SHADOW_MODEL`: 比較・研究用。複数作成・改善してよい。
- OFFICIAL_MODELが動かなければOfficial Forecastは `NOT_RUN`。SHADOWは実行可能なら継続する。
- SHADOWを実行後の成績を見て同日のOfficialへ昇格させない。
- model logicは改善可能。変更時は `model_id` / `version` / `git commit` を残す。
- MainへのMergeとOFFICIAL_MODEL昇格は別の判断。
- 自動昇格は行わない。

評価ラベル:
- `<20 forecasts`: `EXPERIMENTAL`
- `20-59`: `EARLY`
- `>=60`: `COMPARABLE`

主要比較指標はmulticlass Brier Score。必要に応じticker別・期間別も表示する。

## 5. Required inputs / partial execution
各modelは `required_inputs`、`target_scope`、`provider_dependencies` を宣言する。

- 必要inputがあるmodel/tickerだけ実行する。
- 一部ticker欠損なら、独立計算可能な他tickerは継続する。
- Core6全体を入力に使うmodelは、必要条件を満たさなければそのmodelだけSKIPする。
- interpolation/fabricationで欠損を埋めない。
- 使わないhistoryやoptional inputの欠損はForecastを止めない。

## 6. Data routes / providers
modelは特定providerではなく論理inputへ依存させる。
同じ意味のauthorized routeが複数ある場合は順に試す。

例:
`USDJPY -> route A -> route B -> route C`

全routeが利用不能になった場合だけ、そのinputを必要とするmodel/tickerをSKIPする。
関係ないmodelは継続する。
使用route/source/session/hash/retrieved_atはLOGへ残す。
sourceが変わっただけではSTOPしない。

## 7. Retry
transient network/provider failureはdeadline-awareに長めのbackoffでretryしてよい。
retryはroute/model単位で行い、他modelを待たせない。
Official Forecast用retryはcutoffを越えてOfficialを生成しない。
retry履歴は通常debug logより長めに保持する。
CAPTCHA、認証回避、禁止されたsecurity bypassは行わない。

## 8. Timing
内部時刻はUTCを基準に記録し、日本市場の運用判定は `Asia/Tokyo` へ変換する。
GitHub Actionsとlocal Linuxで別の時刻ルールを作らない。
最低限 `executed_at_utc`, `executed_at_jst`, `target_session`, `cutoff`, `git_commit` を記録する。
GitHub Actionsでは必要に応じ `github_run_id`, `github_run_attempt` もLOGへ残す。

Official Forecast cutoffは現行研究ルールの08:45 JST。
cutoff後はそのtargetのOfficial Forecastをbackfillしない。必要な研究replayは別種別で明示的に行う。

## 9. Forecast / Freeze
1 target sessionにつきOfficial Forecastは1系列。

`generate -> save -> Freeze success` まで完了したものだけ正式Forecastとする。
Freeze失敗はそのForecastを `UNFROZEN/INVALID` とし、他model/targetを止めない。
Freeze後のOfficial Forecastを上書き・差替えしない。

## 10. Official revision
公式データの訂正が確認された場合:
- 元データ・元Forecast・元Scoreを残す。
- 訂正理由/source/hash/versionをLOGする。
- 関係する結果だけ再計算する。
- 再計算は `CORRECTED_INPUT_RECALC` として別記録にする。
- Forward成績は当時の `FORWARD_ORIGINAL` を維持する。

## 11. Monitor
publication monitorは原則センサーとする。
役割は公開有無確認、source metadata記録、publication event通知。
retry ledger、current_stops、latest state、監査logの通常更新を理由にForecast全体を停止しない。
通常日次運用でmonitor rebindやrelease generationを要求しない構成へ移行する。

## 12. Logging / retention
ログは実行を止めるためではなく、再確認・評価のために残す。
重要な長期記録:
- Official/Shadow Forecast
- model/version/commit
- input references
- source/hash/route
- correction lineage
- scoring
- retry summary

通常monitor/debug logは一定期間で整理可能。Forecast証跡は長期保存する。

## 13. GitHub / development
- `main` は正式コードbranch。
- 開発は `dev/*`、研究は `research/*`。
- Codex/自動化はmodel追加・改善・テストを自由に行ってよい。
- **mainへのMergeはユーザーが判断する。自動Mergeしない。**
- 過去modelは削除せず `ACTIVE` / `RETIRED` 等で追跡可能にする。

## 14. Design test
新しい安全機構・state・artifactを追加する前に次を問う。

> これが無いとForecast値またはForward評価の公平性が実際に壊れるか？

NOなら原則として新しいSTOP機構を作らず、LOG/WARNで扱う。
