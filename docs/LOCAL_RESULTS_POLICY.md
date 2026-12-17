# ローカル共有結果の保存ルール

日次Forecastの共有・閲覧用結果は、repository直下の `local_results/` に集約する。
この環境の保存先は `~/ドキュメント/13_株価予測/local_results/`。
Documents直下など、repository外へ結果を分散させない。

## 保存単位

```text
local_results/
└── YYYY-MM-DD/                 # target session（実行日ではない）
    └── official_forecast/
        ├── summary.md
        ├── result.json
        ├── manifest.json
        └── checksums.sha256
```

同一sessionの最初の出力は必ず `official_forecast/`。同じrunの再出力は既存の同一内容を
再利用する。実際に別runを残す必要がある場合だけ `official_forecast_<run-id>/` を使う。
既存出力を上書きせず、再出力のたびに無意味なrun folderを増やさない。
session単位の `YYYY-MM-DD/` フォルダを、そのまま他の人へ共有できる構成にする。

## ファイルの役割

- `summary.md`: 人がそのまま読める簡潔なまとめ。target session、実行日時JST/UTC、branch、
  git commit、OFFICIAL_MODELとversion、Core6各銘柄のstatus、UP/FLAT/DOWN probability、
  final class、Fresh price、source、Freeze status、TARGET_SKIP/NOT_RUN理由、
  provider request数、retry数、cutoffを記載する。内部ログの全量は貼らない。
- `result.json`: summaryと同じ主要結果を保持する共有用の安定した簡潔なschema。
  確率の単位は0–1。欠損値は `null` と理由で表し、価格・確率・件数を推測で補わない。
  Core6は常に列挙し、対象外の銘柄もNOT_RUN理由を記す。
- `manifest.json`: canonical Forecast artifactのpath/SHA-256、Freeze receiptのpath/SHA-256、
  使用したsource input references、run監査artifactのpath/hash、git commit、created_atを記録する。
  実行時commitと共有ファイル作成時commitは区別する。pathはrepository相対を基本とし、
  repository外の個人用pathや認証付きURLは共有しない。
- `checksums.sha256`: `summary.md`、`result.json`、`manifest.json` の実ファイルbytesに対する
  SHA-256を保存する。共有先では当該folder内で `sha256sum -c checksums.sha256` で確認する。
  checksumファイル自身は対象に含めない。

Fresh priceは今回取得して検証された数値だけを共有する。共有側の価格やresultを、次回のFresh入力、
Forecastの再生成、Freeze認定、Forward評価へ逆流させない。既存artifactに価格が残っておらず、
同じ実行の検証済み観測値もない場合は `null` / unavailableとし、再取得や逆算はしない。
provider request数は実測のprovider/tool呼出し数。ローカル入力読込やcallback回数と混同しない。
内部呼出し数を観測できないconnectorでは不明と明記し、観測できたcallback回数を別項目に残す。
retryはresolverの同一route内の追加試行数を記録し、fallbackは別項目とする。

## 正式artifactとの関係

**`local_results` は共有・閲覧用。正式runtime artifactがcanonical source of truth。**
共有folderの存在、summaryの表記、共有checksumの一致は、正式ForecastやFreeze成功の証明にはならない。

現行日次経路の正式保存先:

```text
data/forecasts/daily_forward_v1/SESSION/OFFICIAL/TICKER/forecast.json
data/forecasts/daily_forward_v1/SESSION/OFFICIAL/TICKER/receipt.json
data/forecasts/daily_forward_v1/runs/RUN_ID/run.json
```

正式readerでForecastとFreeze receiptの整合性を検証してから共有結果へ転記する。
SKIP/NOT_RUNでは存在しないForecast/receiptを作らず、manifestの参照は `null` と理由にする。
UNFROZEN/INVALIDをFROZENとして表示しない。既存FreezeによりSKIPした場合も今回の実行結果と
既存Forecastを混同しない。

Forecast artifact、Freeze receipt、JPX raw、Forward history等は元の正式保存場所から
移動・削除・上書きしない。共有側はsummary/result/manifestを中心とし、必要な場合だけ
安全なコピーを追加する。共有出力失敗はWARNとして報告し、正式Forecastを取り消さない。

## Gitと秘密情報

`/local_results/` は `.gitignore` で除外する。**結果本体をGitへcommitしない。**
Gitで管理するのは本ポリシー、生成コード、架空データのtest等のみ。
開発変更はdevelopment branchへcommit可能。mainへのmerge・pushは行わない。

共有folderへAPI key、access token、cookie、credential、password、secret header、
個人認証情報・個人情報を含めない。provider raw response、任意metadata、例外本文、
HTTP header、環境変数をそのままコピーしない。共有に必要な許可項目だけを抽出する。
参照文字列やpathも確認し、認証情報を含むものはredactする。

## 日次実行後の報告

`scripts.run_daily_forward.run_daily`（CLIも同じ）は、正式artifactの保存処理が終わった後に
共有4ファイルを自動作成する。返却JSONの `local_results` に各path、正式Forecast参照、
`git_ignored` を含める。既存の `--execute`・当日cutoff・provider認可要件は維持する。
低水準の `engine.parallel_runner.run_forward` を直接呼んだ場合は、返却runを
`engine.local_results.export_run(run, store=使用した正式store)` へ渡す。過去runの出力時に
同じ実行のFresh観測値が残っていなければ、価格はunavailableとする。
既存Bigdata adapterではsecurity検索・tearsheet取得の実tool呼出し数を計測する。

canonical Forecast artifact path（銘柄別。未生成なら理由）、`local_results` path、
`summary.md`、`result.json`、`manifest.json`、`checksums.sha256` を報告する。
`git check-ignore` で除外を確認し、**`local_results is git-ignored`** を明記する。
共有出力が失敗した場合はその旨を明記し、成功したように報告しない。
