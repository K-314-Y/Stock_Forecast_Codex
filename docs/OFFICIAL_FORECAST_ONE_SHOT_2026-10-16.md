# 2026-10-16 Official Forecast one-shot

Codexのこのチャットに紐づく既存one-shotを **2026-10-16 08:35:00 Asia/Tokyo** に1回起動する。
予約の正本はCodex Scheduledの設定。この文書自体は予約を作成しない。
08:00予約や別のcron / systemd timer / Codex予約は追加しない。

## Schedulerの役割

既存の日次runnerを指定時刻に通常経路で1回起動するだけとする。
Forecastの実行可否・cutoff・Fresh validation・required_inputs・TARGET_SKIP・MODEL_SKIP・
Global Stop・Forecast保存・Freeze・local_results保存の判断は既存runnerに任せる。
scheduler / Codexでは実時計や入力状態からこれらを再判定しない。
08:45 JST cutoffもrunnerが持つ正式logicを使う。

branch・git HEAD・working tree statusは可能な範囲で監査情報として記録するだけとし、
値や取得失敗を起動停止条件にしない。HEAD完全一致・固定commit whitelist・clean条件は設けない。
自動checkout / reset / merge / stashは行わない。

## 通常の日次入口

repositoryを作業directoryとして、次の既存commandを1回実行する。

```bash
.venv/bin/python -u -m scripts.run_daily_forward --target-session 2026-10-16 --fetcher providers.jp.bigdata.live:fetch_company_overview --fresh-max-attempts 3 --execute
```

Bigdata PluginへのJSONL中継は既存の `scripts/bigdata_tool_host.js` を使う。
tool hostのない通常shell単独では接続できないため、tool-enabled hostで次の手順を使う。
hostにForecast cutoffの独自deadlineは渡さない。

```javascript
const source = await tools.exec_command({
  cmd: "cat scripts/bigdata_tool_host.js", max_output_tokens: 8000
});
const serve = Function(source.output + "; return serveBigdataTools;")();
const initial = await tools.exec_command({
  cmd: ".venv/bin/python -u -m scripts.run_daily_forward --target-session 2026-10-16 --fetcher providers.jp.bigdata.live:fetch_company_overview --fresh-max-attempts 3 --execute",
  tty: true, yield_time_ms: 1000, max_output_tokens: 2000
});
text(await serve(tools, initial));
```

hostは既存の承認済みBigdata toolへの中継を担当する。
既存hostのrequest timeoutは通信処理用で、Forecastのcutoffや実行可否を判断するものではない。
provider本文・credentialは表示・保存せず、runnerが返した結果を報告する。
scheduler独自の再起動・retry loopは作らない。

上記commandとhost手順は**予約実行時だけ**使う。今夜の設定確認時には
実market-data API・Fresh取得・Forecast生成・Freezeを実行しない。
