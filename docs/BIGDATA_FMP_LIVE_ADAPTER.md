# Bigdata/FMP live callback adapter — 2026-10-15

判定: **LIVE_PROVIDER_ADAPTER_READY**（callback接続の技術的準備）。
2026-10-16の実価格・Fresh状態は未検証。今回は実価格取得、Forecast、Freeze、Scoringを実行していない。

## 調査結果

1. repositoryの契約は同期callable `(*, ticker, isin)` →
   `structuredContent.company_overview`。`forward.daily_routes`がCore6のticker/ISINを束縛し、
   `forward_trial_inputs.daily_routes`の既存 `bigdata-fmp-fresh` routeからFresh bridgeへ渡す。
2. この環境のBigdata.com Pluginの公開tool schemaを2026-10-15に確認した。
   `fetch_company_overview(ticker, isin)`という公開toolは存在しなかった。
   実在するtoolは下記。独立したFMP直接取得toolは公開されていない。
3. 既存 `providers/jp/bigdata/forward.py` はcallbackの束縛のみで、実toolの呼出し・応答正規化・
   hostとPython間の接続は未実装だった。
4. provider層にadapterと実callbackを追加し、既存routeへ接続した。

確認した公開interface（任意引数のうち今回必要なものを記載）:

```text
mcp__codex_apps__bigdata_com_find_securities(
  query: string,
  countries?: string[],
  listing_type?: "PUBLIC" | "PRIVATE",
  security_types?: ("COMPANY" | "ETF" | "MUTUAL_FUND" | "FUND" | "BOND")[]
) -> CallToolResult

mcp__codex_apps__bigdata_com_bigdata_company_tearsheet(
  rp_entity_id: string,
  company_type: "Public" | "Private",
  sections?: [..., "company_overview", ...],
  include_source_attribution?: boolean,
  interval?: "quarter" | "annual",
  plugin_slug?: string
) -> CallToolResult
```

`get_securities(market_identifiers: string[])`も公開されている。
今回はtearsheet側が前提とする`find_securities`を使用する。
実際の銘柄検索6件が成功し、Core6すべてのISIN・`XTKS`/`XJPX` listing・
`COMPANY`・`PUBLIC`を確認した。価格・tearsheet取得は0件。
検索の実応答は`content[0].text`内のJSON singleton arrayで、各resultに
`id / security_type / listing_type / isin_values / listing_values`が存在する。

tearsheetの公開返却型は`CallToolResult`で、価格fieldの存在まではschemaで保証されない。
既存の取得済みresponseは値を再利用せず構造だけread-only確認した。
`structuredContent.company_overview`に必要fieldがある形式をsynthetic fixtureで再現している。
現在のtearsheet実responseの確認は明日のLive取得時となる。

## 接続構造

```text
Input Resolver
  → bigdata-fmp-fresh（既存route）
  → forward.py: Core6 ticker/ISIN束縛
  → live.fetch_company_overview（実在するローカル同期callback）
  → adapter.CompanyOverviewAdapter
  → tool host: find_securities → bigdata_company_tearsheet
  → normalized response
  → 既存capture_fresh_close / consume_fresh_close
```

`CompanyOverviewAdapter(call_tool)`へ同期dispatcherを直接注入してもよい。
この環境ではPlugin toolはhostの非同期APIとして公開され、Python SDKとしては公開されていない。
そのため`live.py`のJSONL IPCと`scripts/bigdata_tool_host.js`を同梱した。
hostが実toolのPromiseをawaitし、その結果をPythonのstdinへ返す。
既存CLIで指定できる実callbackは次の通り（外部moduleの新規実装は不要）:

```text
--fetcher providers.jp.bigdata.live:fetch_company_overview
```

これはローカルcallback名であり、Bigdata公開tool名ではない。
tool hostのない通常shell単独では接続できない。下記host手順を併用する。

## 明日のtool host接続手順

以下は**別途Live実行を依頼された場合だけ**tool-enabled hostの`functions.exec`で実行する例。
今回は実行していない。既存CLI/runnerの実日・cutoff・scope検証はそのまま適用される。

```javascript
const source = await tools.exec_command({
  cmd: "cat scripts/bigdata_tool_host.js", max_output_tokens: 5000
});
if (source.exit_code !== 0) throw new Error("HOST_SOURCE_UNAVAILABLE");
const serve = Function(source.output + "; return serveBigdataTools;")();
const initial = await tools.exec_command({
  cmd: ".venv/bin/python -u -m scripts.run_daily_forward --target-session 2026-10-16 --fetcher providers.jp.bigdata.live:fetch_company_overview --execute",
  tty: true, yield_time_ms: 1000, max_output_tokens: 2000
});
const result = await serve(tools, initial);
text(result); // 最終runner結果のみ。provider responseは出力しない。
```

repo rootを作業directoryとする。`tty:true`は対話可能なstdinを維持するために必要。
callbackはrequest送信前にPTYをraw/no-echoへ切り替え、responseのechoと長行切捨てを防ぐ。
hostはallowlist内の2 toolのみをdispatchする。新endpoint、API key、FMP契約の追加は不要。
取得responseはファイル・cacheへ保存せず、host/Pythonの当該処理のmemory内で渡す。
tool例外は内容を含まないerror replyとし、既存resolverで該当targetの入力失敗になる。

## 正規化と拒否条件

以下をproviderの`company_overview`からそのままコピーする。

```text
price: finite positive number（bool/string不可）
timestamp: timezone-aware provider timestamp
isin: 要求tickerに対応する既存CORE_ISINSと一致
exchange: JPX
currency: JPY
source.provider_id: FMP
```

要求したISIN、検索結果、現在時刻、別sectionから欠損値を補わない。
`XTKS`など別exchange表記を`JPX`へ置換することもしない。
`as_of_utc_timestamp`があれば保持し、既存Fresh bridgeの未来時刻検査へ渡す。
任意のas-ofがない場合は生成しない。volume・説明文等は正規化objectへ含めない。
元responseのSHA-256だけをnormalized envelopeに含め、既存bridgeがそのenvelopeをhashする。
既存auditの`source_response_sha256`はnormalized envelope全体のhashとなる。

検索結果は先頭を無条件採用せず、ISINと日本listingが両方一致する一意の行を採用する。
`COMPANY`/`PUBLIC`/entity idが実応答になければtearsheetを呼ばず拒否する。
価格応答の欠損・異なるISIN/provider/exchange/currency・不正数値・naive timestampは拒否する。
session/15:30 JST境界・PIT・cutoff・一回限りのFresh利用は既存validationが検査する。

## Offline検証結果

```bash
.venv/bin/python -m unittest tests.test_bigdata_provider_adapter tests.test_fresh_timezone tests.test_fresh_bridge -v
node --test tests/test_bigdata_tool_host.js
```

- Python **35/35 PASS**、host **4/4 PASS**。
- 6857 / 7203 / 8306 / 1605 / 9433 / 3197: synthetic MCP response → adapter → normalized Fresh →
  既存capture/consumeのPIT/session検証、全6件PASS。
- 2026-10-16 08:25 JST、前立会日2026-10-15のInput Resolver解決は6/6 PASS。
  model関数を呼ばず、TemporaryDirectoryの既存history fixtureも解決中は不変。
- 8306だけ誤ったISINを返す場合、他5銘柄の入力は解決する。
- native PTYと実際の`exec_command`/`write_stdin` host輸送でもmock tool 6+6件を中継し、
  `CORE6_OFFLINE_FRESH_VALIDATION_PASS`、exit 0を確認。長いmock responseのechoなし。
- 実API呼出しは銘柄検索6件のみ。実価格/Fresh取得、Forecast、Freeze、Scoringは0件。
- JPX History、engine/model、provider registry/route、schedulerを変更していない。

READYはこの環境で公開済みtoolに接続できるcallback実装の準備判定。
実価格を取得していないため、明日の応答field・前立会日鮮度・価格利用可能性の成功保証ではない。
それらは実取得時に既存validationで判定し、欠損を推測で埋めない。
