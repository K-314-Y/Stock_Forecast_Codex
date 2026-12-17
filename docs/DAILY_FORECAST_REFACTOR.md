# 日次Forecastの局所実行設計

通常入口は `engine.parallel_runner.run_forward`。モデルが必要とする入力だけを解決し、
session / target / model単位で実行・保存・Freezeする。monitorや監査の更新は実行権限にしない。
この変更は開発branch上の実装であり、本番実行やschedulerの変更を伴わない。

## 実装前のread-only調査

開始branch: `dev/parallel-forward-models-v1`。
開始HEAD: `8b072451b95b8063b6d0ca79254bcffc0d547df5`。working treeはclean。
remote: `origin = git@github.com:K-314-Y/Stock_Forecast_Codex.git`。
GitHub `main` は `git ls-remote` により `6ff68c7dde8d94877a79aec0e1cb9bfae8e6cd40` と確認した。
ローカル `main` は `c2d72ff` の古い別履歴で、開始HEADとのmerge baseがない。
比較には `git diff origin/main HEAD` を使う。remoteの更新・push・mainへのcommit/mergeはしていない。

既存Forecast関連branchは `dev/parallel-forward-models-v1`、`dev/fresh-ephemeral-forecast-gate-v1`、
`dev/partial-ticker-v1`、`dev/legacy-stop-review-v1`、`dev/legacy-attempt-renewal-v1`、
`dev/operation-policy-v2`、`dev/efficiency-hardening-v1`。現在の実装を継承する新開発branchを作成した。
作業branchは `dev/daily-forecast-local-skip-v1`。final HEADとcommit後のworking tree状態は最終応答に記載する。

調査した実コードの依存関係は以下の通り。旧gateがすべてForecast関数から直接呼ばれるわけではない。

```text
forward_trial_inputs.prepare_execution_inputs
  ├ execution_policy.require_execution_scope / require_execution_clock
  │   └ next_target_session → validated_calendar + not_run_sessions
  │                                           └ forecast_not_run_ledger.sessions
  ├ primary_readiness.require_contract
  │   └ primary_forward_trial_v1.json: execution_review + frozen_contract_hashes
  ├ _frozen_candidates / load_execution_history
  │   └ forward_history.load_registered_history + historical_close_bridge.verify_day
  └ fresh_bridge.capture_fresh_close / consume_fresh_close → core.features
       ↓ one-use token + prospective ledger
forward_trial_forecast.run_forward（旧入口）
  ├ prospective ledger / input hash一致 / code commit一致
  ├ equal pool（PRIMARYだけ）
  └ bundle一括Freeze → runtime projection一致・復旧要求

parallel_runner.run_forward（旧入口）
  └ _require_live → parallel configのlive disabled gate
       └ common snapshot全Core6 → 全3model一括Freeze

monitor_jpx_publication.check_once
  ├ verify_context: protected_references SHA / acquisition fingerprint / armed binding
  └ finalize_deadline → record_not_run → forecast_not_run_ledger
                                           ↓ 旧Forecast対象sessionの実行を禁止

JPX公式取得（Forecast関数とは別の取得・運用経路）
  └ historical_direct → historical_policy_v2.StopStore.gate
       └ current_stops_v2.json / legacy_stop_review release-generation chain
  └ install_jpx_publication_monitor: context作成 / rebind / release transition
       └ STOP-index SHAとreleaseをmonitor contextへ保護登録

Scoring（今回実行していない）
  └ one_session_dry_run.settle_phase → minimal_trial.score
  └ minimal_trial.score_frozen / parallel_models.offline_metrics
       └ multiclass Brier（3で割らない和）
```

`current_stops_v2.json`を直接読むのは主に `historical_policy_v2.StopStore`、
SHAを保護するのはmonitor installer/legacy verifier、generation/releaseを検証するのは
`legacy_stop_review` と旧取得gate。日次Forecast関数に直接のSTOP-index readerは存在しなかった。
実際の広い停止要因は、monitorによるNOT_RUN書込み、旧review/固定hash、全銘柄validation、
bundle一括Freeze、runtime projection整合、parallel実行無効gateだった。

## 分類・変更範囲・risk

| 分類 | 対象 | 処理 |
|---|---|---|
| 再利用 | core.features、frozen threshold、baseline tables、equal pool、既存ML推論 | 計算式を維持 |
| 再利用 | forward_storageのlock / seal / create-only commit | target/modelごとに使用 |
| 修正 | parallel_runner、forward_trial_inputs、monitorの通常check | 日次の局所実行へ移行 |
| 日次経路から退役 | PRIMARY旧実行入口、review/rebind/release、NOT_RUN ledger gate、一括runtime projection | 履歴reader・回帰用helperを保持 |
| 今回の削除候補 | 旧日次wrapper / 一括実行API | 過去証跡と回帰のためファイル削除はしない |
| 変更しない | parser、raw/validated、既存Forecast/Freeze、Generation 1–5、scheduler | bytesを保持 |

expected writesは `engine/`、`models/linear_pool`、`config/model_registry.json`、
`scripts/monitor_jpx_publication.py`、`tests/`、開始/構成/方針文書のみ。
テストの生成物はTemporaryDirectory、検証ログは `/tmp/stock-forecast-*.log` に保存する。
主なriskは二重Officialとcutoff越え。保存キーの一意性・create-only lock・保存前後のclock確認で検証する。
新しい状態wrapper、STOP wrapper、release/rebind wrapperは追加しない。

## 新しい実行経路

```text
parallel_runner.run_forward（明示呼出し、ローカル研究scope）
  ↓ actual UTC clock + validated market calendar / 08:45 JST
model_registry.json: ACTIVE model / required_inputs / target_scope
  ↓ modelごと・targetごと
InputResolver: ordered routes → 実際に使うinputだけvalidation
  ├ 必要入力が取れないtarget → TARGET_SKIP / NOT_RUN
  ├ shared入力・modelが利用不能 → MODEL_SKIP / NOT_RUN
  └ available → 既存のmodel計算
                     ↓
         target/modelのsave → readback/hash → cutoff再確認 → atomic Freeze
                     ↓
         個別RUN / UNFROZENをrun recordへ保存
                     ↓
         監査保存失敗はWARN（Forecastへ権限なし）

JPX monitor → publication detection / source metadata / sensor event/stateのみ
```

新日次経路はmonitor、current_stops SHA、release/generation、rebind、retry ledger、
latest/log、旧execution review、旧NOT_RUN ledger、runtime projectionをgateにしない。
残るGLOBAL_STOPは不正なtimezone/時刻・処理中の時計巻き戻り。
入力異常や個別の保存失敗をGLOBAL_STOPへ昇格させない。
scope不一致、壊れたRegistry/市場calendarなどの呼出し設定不良は実行前の例外として拒否する。

## API / Registry / route

```python
# 呼出例。実際の取得やForecastは明示依頼された日次運用時だけ行う。
from engine.execution_policy import SCOPE
from engine.parallel_runner import run_forward

result = run_forward(
    scope=SCOPE,
    target_session=target_session,
    fetch_by_ticker=authorized_existing_callbacks,
    model_refs=already_frozen_shadow_models,
)
```

connectorを1つのcallableとして受け取る手動入口は `scripts/run_daily_forward.py`。
`run_daily(target_session, fetch_company_overview, ...)` → provider adapter →
`parallel_runner.run_forward(routes=...)` → Input Resolver → Fresh callback と接続する。
callableの契約は `fetch_company_overview(*, ticker, isin)` → 既存connectorの
`structuredContent.company_overview` response。adapterがCore6のticker/ISINを束縛し、
既存Fresh validationが銘柄・session・PITを検証する。provider responseは保存しない。
transportと認証は承認済みconnector側が供給し、ここではendpointやproviderを追加しない。

2026-10-15追記: 上記`fetch_company_overview`はローカルcallback契約名であり、公開Bigdata tool名ではない。
公開済み`find_securities`と`bigdata_company_tearsheet`を接続する実adapterと
`providers.jp.bigdata.live:fetch_company_overview`を実装した。
[公開schema調査・host接続手順・offline検証](BIGDATA_FMP_LIVE_ADAPTER.md)を参照する。

Fresh取得時計・保存用timestampはUTC、日次resolutionの開始時刻・cutoffもUTCへ正規化する。
Fresh bridgeへJSTの開始時刻を渡す場合も、取得開始日と実行開始日は両方を既存の
`ZoneInfo('Asia/Tokyo')`へ変換してから比較する。naive datetimeは拒否する。
previous sessionは検証済みJPX calendarから選び、provider timestampはそのsessionの
15:30 JST以上、翌日00:00 JST未満を要求する。取得開始は実行開始以降、取得完了は
08:45 JST cutoff未満とし、provider／取得／参照時刻のPIT比較とUTC保存形式は維持する。
`tests/test_fresh_timezone.py`が2026-10-16 08:25 JST = 10-15 23:25 UTC、各境界、
naive／future時刻、Core6のmock input resolutionをForecast計算なしで回帰検証する。

明示実行時のみ、repo rootから次の形式で起動できる。Bigdata Pluginを利用する場合は
上記文書のtool hostを併用する。今回のoffline検証では実行しない。

```bash
PYTHONPATH=. .venv/bin/python -m scripts.run_daily_forward \
  --target-session YYYY-MM-DD --fetcher providers.jp.bigdata.live:fetch_company_overview --execute
```

`--execute`なしではconnectorをimportせず拒否する。import/helpだけでは取得しない。
入口はschedulerを変更せず、実target日・08:45 JST前の既存runner制約を維持する。
provider例外はresolverのroute failureとなり、該当target/modelだけSKIPする。

`model_registry.json` に `model_id / version / required_inputs / target_scope / role / status`
を保存する。概念名はOFFICIAL_MODEL/SHADOW_MODEL、JSONのroleはOFFICIAL/SHADOW。
従来pool v1をRETIREDとして保持し、日次adapterをv2として登録した。poolの算術は不変。
モデル変更時はversionを新設し、旧行をRETIREDとして残す。`logic_hashes`が実装と不一致なら
そのmodelだけSKIPする。Forecastにはversion、git commit、使用コードhashを残す。
shadowの学習済みartifactが無ければそのmodelをSKIPし、勝手に学習や代打昇格をしない。

providerの選択はRegistryに入れない。既存routeは `daily_routes(fetch_by_ticker)` に集約する。
`JP_EQUITY_PRICE_FEATURES` は既存Bigdata/FMPのlive previous-closeを既存の認証済みhistoryと組み合わせる。
`FROZEN_BASELINE_TABLES` は既存local tables。外部providerは追加していない。
履歴は認証済みimmutable snapshot/manifest/bridgeから該当targetだけ読む。
mutable current projectionはsnapshot選択用で、事後SHA一致を要求しない。
元のraw/retention/releaseは監査に残し、当日の認証済み値への実行権限として使わない。

別routeは `routes={concept: [InputRoute(...), ...]}` として同じ入口へ渡す。
`fetch(target, context)` は利用承認済みadapter。`InputValue`には値・session・観測/利用可能時刻・
source hash/referenceを渡す。共有入力は `target_scoped=False` にする。
route失敗/validation失敗は次routeへ進み、失敗も成功routeもForecast/runの証跡に残す。
retryはroute内の即時・有限回（既定1、最大3）。待機やretry ledgerによる全体停止はなく、
cutoff以降の新たな取得/retry/Freezeをしない。providerのI/O timeoutは既存adapter側で扱う。

missing、NaN、session、timezone/timestamp、future availability、price feature数値・状態、
OHLC矛盾、実際に使用したimmutable input source hashを確認する。
未宣言inputやprice featuresの未使用candidateは読まず、baselineは選択したstateの分布だけ検証する。
raw provider本文・previous-close値を保存せず、再検証可能なderived features、selected baselines、
input references、route/retry、model metadataを保存する。

## 保存と真正性

| 種類 | 保存キー |
|---|---|
| Official | `data/forecasts/daily_forward_v1/SESSION/OFFICIAL/TARGET/forecast.json` |
| Shadow | `.../SESSION/SHADOW/MODEL_ID/VERSION/TARGET/forecast.json` |
| run | `.../runs/RUN_ID/run.json` |

Officialのkeyにはmodel/version/attemptを含めない。生成前にも確認し、保存層でもlockとcreate-onlyで
再生成・差替えを拒否する。旧storeのFreeze済みPRIMARYもOfficialの既存値として該当targetだけ拒否する。
旧公開実行入口は退役済み。旧reader/recoveryとprivate回帰helperは残す。
保存・readback・cutoff確認・atomic publicationとdurability確認が完了してRUN/FROZENになる。
readerは既存daily-v1 schema、checksum、確率・時刻・入力参照の意味的整合性を検証する。
確率は0..1で合計約1、5pp整数表示を持つ場合は5..95かつ合計100。
既存writer仕様どおり `executed <= generated <= freeze < 08:45 JST` を要求する。
現行Registry/sourceのhashをarchived recordへ再適用せず、過去versionの読取りを維持する。

dataのpublishと、新規store/sessionを含む全祖先directoryのfsync成功後だけ、同じbundle内へ `receipt.json` / `receipt.sha256`
をcreate-onlyで保存する。readerはrecordとreceiptのhash/identity一致に加え、両file・sidecar・
全祖先directoryのfsync barrierと再読込みを要求する。receipt不在・不整合・barrier失敗なら拒否する。
post-publish fsync失敗ではreceiptを作らないため、隔離renameも失敗してorphanが残っても
Officialにはならない。隔離はbest effortで、他targetは継続する。receipt書込みのackだけを
失った場合は、cutoff再確認と完全なdurability再検証が成功したときに限りFreeze成功とする。
旧daily fileを自動認定する移行APIは追加しない。Freeze後の内容変更APIも追加していない。

`executed_at_utc / executed_at_jst / target_session / cutoff / git_commit` を保存し、
環境変数があればgithub_run_id/attemptも保存する。内部の比較はUTC、日付と市場ルールはAsia/Tokyo。
実際のtarget日かつcutoff前だけForwardを認める。過去/未来日の指定や08:45以降はNOT_RUN。
Shadow Forwardにも同じcutoffを適用し、遅い研究実行を暗黙のForwardにしない。

record_kindはFORWARD_ORIGINAL。original_forecast_id/correction_referenceを予約済みで、
訂正・replayの実行APIは今回追加していない。通常入口へ訂正/replay指定を渡すと拒否する。
将来のCORRECTED_INPUT_RECALCは別保存・別評価にし、元のOfficial keyは使わない。
Scoringの値は既存のmulticlass Brierの和。0–19 EXPERIMENTAL、20–59 EARLY、60+ COMPARABLEは
集計表示ラベルのみであり、実行gateではない。

## Monitorと旧証跡

通常の `check_once` は `verify_sensor_context` を使い、sourceのJPX identityと公開windowだけを確認する。
旧protected_references/armed/acquisition fingerprint/branch/SHAの一致を要求しない。
deadlineはlocal sensor event/stateだけを書き、Forecast NOT_RUN ledgerを更新しない。
monitor内のHTTP challenge/security STOPはそのsensorの通信だけに作用する。
旧 `verify_context`、installer/rebind/release transition、`record_not_run` は履歴互換のため残すが、
日次Forecastには読まれず、normal sensor checkからも使わない。
current_stopsは旧JPX取得制約・STOP履歴の監査資料。Generation 1–5 / validation / reviewは残す。
通常の日次Forecastへ実行権限を戻す参照は追加していない。

## Official Historyの日次取得gate

`historical_direct.acquire_one` / `discover_json_one` はlegacy acquisition bindingを日次gateにしない。
旧 `Stops → verified_releases → acquisition_binding.validate` は過去監査のreaderとして残す。
Generation 1–5、reviewed release、validation、monitor binding、旧current_stopsとその履歴は保持し、
通常取得から読み書きしない。Forecast storageやoperation_policyの旧component hash不一致も取得許可に使わない。
Generation追加、release更新、monitor rebindによる新コードの認可は不要。

通常取得は `target/calendar/policy検証 → local重複確認 → 取得専用request境界 → 明示transport`。
raw/parsed/retention entry/既存validated bundleに加え、OFFICIAL_VALIDATEDとForward登録のmarkerも
再取得を防ぐ。markerだけ残ってsourceが欠ける場合もlocal再検証待ちとし、再downloadしない。
中断した既存attemptは引き続き拒否し、legacy releaseによる自動再開はしない。

`current_stops` は新日次取得ではaudit-only。通常request/retryは
`data/jpx_historical_direct/request_audit/requests.json` に限定する。
`AcquisitionRequests` は既存のdurable lifecycleを再利用し、この取得専用directoryの
request budget、in-flight状態、security stop、明示SOFT resumeだけを扱う。
request直前の予約は不明な中断による二重requestを防ぐため保持し、Forecast/Freeze/legacy stateは変更しない。
既存session別 `request-*.json/.body` と `retry-*.json` に時刻、status、理由、backoffを残し、
completion証跡は取得専用audit内に保存する。Forecastはこのauditを実行権限として読まない。

日次取得は引き続きrequest/network safetyを検証する。公式HTTPS hostと観測済みdiscovery/source、
正確なsession、URL推測禁止、redirect先の通信前確認・回数制限、403即停止・retry 0、
429の有限retryとRetry-After、CAPTCHA/security challenge停止を維持する。
新しく観測したsecurity stopと中断requestの予算は取得側でrun/restartをまたいで保持する。
旧Generation/監査状態の変化は新取得の停止理由にしないが、取得専用証跡の破損や欠損はfail closed。
取得後は既存parser/validationを維持する。OFFICIAL_VALIDATEDとForward registrationは
別の明示的登録段階であり、取得gateから自動実行しない。

正式経路は `historical_direct.acquire_one(root, session, transport=...)` のvalidated bundle
→ `providers.jp.jpx_manual.cleanup.register_validated_retention(root, session, bundle)`
→ `historical_close_bridge.register_existing(session, forecast_target)`。manifestの手編集は不要。
取得結果の`OFFICIAL_VALIDATED`と`validation_reference`は既存parser/validator通過後にのみ発行し、
retention APIは保存済みresult/acquisition/validation、公式source、raw/parsed hash、Core6/schema、
hash検証済みJPX calendarをofflineで再検証する。runtimeのstatus文字列だけでは登録しない。
schema 1.0のentryと既存source情報を維持し、validation参照/hashと実`registered_at`を保存する。
同一recordはentry/登録時刻/manifest bytesを維持して返し、同一sessionの別内容は
`RETENTION_CONFLICT`で拒否する。既存entryは上書きしない。
取得lockと既存retention lockで直列化し、既存atomic writerのtemp + file fsync + replace +
directory fsyncでmanifest全体を公開する。既存schemaにlatest/current pointerはなく、
entriesをsession順に保つ。directory fsync失敗時もmanifestは旧版か完全な新版となり、
再試行は同一entryのdurabilityを確認する。取得・retention・Forward登録は別段階のまま、
Generation/release/monitor binding/current_stopsへ依存せず、runtime markerも自動更新しない。

## 検証と実行実績

基準: 変更前offline suite 804 PASS / 0 FAIL / 0 SKIP、127.216秒、network attempts 0。
最終offline full suite: **843 PASS / 0 FAIL / 0 ERROR / 0 SKIP**、124.937秒、network attempts 0。
最終版に対する失敗testはない。実行ログは `/tmp/stock-forecast-offline-full-final.log`、
集計は `/tmp/stock-forecast-offline-full-summary.json`、artifact照合は
`/tmp/stock-forecast-artifact-verification.json` に保持した。
指定Case 1–8は `tests/test_daily_forecast.py` の同名testで検証する。
追加検証: target異常、shadow複数、Official失敗時の非昇格、Freeze失敗、cutoff中断、clock異常、
監査保存失敗、使用source変更、並行Official、旧Freeze互換、一部history欠損、版管理、
未使用state、raw非保存、改ざん検出、run/commit metadata、replay拒否、OHLC validation。

構文確認はengine/scripts/models/testsの82 PythonファイルをAST parseし、Registry JSONと
ACTIVE 3モデルのlogic hashも検証した。対象のunit/regression suiteは179 PASS / 0 FAIL / 0 SKIP。
新規の日次testは38件、monitorの新sensor境界testは1件。
旧monitorによる永久除外、parallel常時停止、旧model helperのbytes同一性を期待したtestは、
今回の仕様に合わせて更新した。旧protocolの生成testはprivate回帰helperを明示的に使い、
公開された旧入口が退役していることは新しいtestで確認する。

実データでの実行数はHTTP 0、JPX request 0、Forecast生成 0、Freeze 0、Scoring 0。
テスト内の架空データによる生成・Freeze・計算はこの実行数に含めない。
`data/state/logs/backups/exports` の1,388既存ファイルを作業前後でSHA256照合し、変更0・追加0。
既存Forecast、Freeze、JPX raw/validated、Generation/review/validation artifactは不変。
照合manifest自体のSHA256は `ced12c468dc778b66a76722eaf371884c175ba9f436488c6346d71b82d086e92`。
JPX raw/validatedの再取得・二重取得は行っていない。

offline suiteは次の方法で実行する（外部network禁止、実際のprovider呼出しなし）。

```bash
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=.:tests .venv/bin/python - <<'PY'
import sys, unittest
def offline(event, args):
    if event in ('socket.connect', 'socket.getaddrinfo'):
        raise RuntimeError('OFFLINE_NETWORK_FORBIDDEN')
sys.addaudithook(offline)
result = unittest.TextTestRunner().run(unittest.defaultTestLoader.discover('tests'))
sys.exit(not result.wasSuccessful())
PY
```

変更ファイル（22件、削除なし）:

```text
00_START_HERE.md
README.md
config/model_registry.json
docs/ARCHITECTURE.md
docs/DAILY_FORECAST_REFACTOR.md
docs/JPX_PUBLICATION_MONITOR.md
docs/OPERATING_POLICY.md
docs/PRIMARY_FORWARD_TRIAL.md
engine/forward_storage.py
engine/forward_trial_forecast.py
engine/forward_trial_inputs.py
engine/input_resolver.py
engine/model_registry.py
engine/parallel_runner.py
models/linear_pool/__init__.py
scripts/monitor_jpx_publication.py
tests/test_daily_forecast.py
tests/test_efficiency_hardening.py
tests/test_forward_trial_forecast.py
tests/test_jpx_publication_monitor.py
tests/test_monitor_final_window.py
tests/test_parallel_models.py
```

## 残るtechnical debtと次の最小task

旧install/rebind/legacy reviewには履歴互換のreaderが残る。通常ForecastとOfficial History取得は
その実行権限に依存しない。schedulerは変更していない。defaultの外部price routeは既存Bigdataのみで、fallback構造は
利用承認済みadapterを明示登録する方式。shadowの本物の学習・本番Forecast・評価UIは範囲外。
訂正/replayはschema境界だけであり別保存・評価APIは未実装。
次の最小taskは、取得を伴わないread-only確認で当日必要なhistoryと既存routeを確かめ、
実際の日次運用を依頼されたときだけ新入口を使うこと。main merge・scheduler変更は別判断。
