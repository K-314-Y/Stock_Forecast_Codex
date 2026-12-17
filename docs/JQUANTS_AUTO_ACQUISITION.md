# J-Quants V10 自動取得

専用worktreeのルートから Python 3.12 以上で実行する。設定例をローカルにコピーし、対象銘柄と両端を含む契約期間を設定する。設定・カレンダーは所有者のみ読み書きできる通常ファイル（`0600`）とする。

```sh
python3 -B -m research.small_mvp.jquants_auto_acquisition --config /path/to/config.json --calendar /path/to/calendar.json
```

確認済みの公式取引カレンダーを、宣言範囲の全暦日について日付順で渡す。以下は形式を示す合成例。更新時に公式データと照合し、取得時刻をタイムゾーン付きで記録する。コードは出典ラベル・日時・日付の完全性を検査する。出典との照合は入力作成者が行う。[J-Quants 取引カレンダー仕様](https://jpx-jquants.com/ja/spec/mkt-cal)

```json
{
  "from": "2024-01-04",
  "to": "2024-01-06",
  "source": "https://jpx-jquants.com/ja/spec/mkt-cal",
  "retrieved_at": "2024-02-01T12:00:00+09:00",
  "days": [
    {"Date": "2024-01-04", "HolDiv": "1"},
    {"Date": "2024-01-05", "HolDiv": "1"},
    {"Date": "2024-01-06", "HolDiv": "0"}
  ]
}
```

契約期間をJSTの実行日から84日前までに切り詰め、営業日（`1`・`2`）の欠落を銘柄別に計画する。カレンダーが期間全体を覆わない場合は `CALENDAR_COVERAGE_INSUFFICIENT` で停止する。1区間は両端の日付差が最大730日、1回は既定2区間で最大15区間。リクエストは最大4 rpm。取得済みなら `NO_OP`。実行が途中で停止した場合、保存済み区間は次回に除外される。 `LOCK_BUSY` や `COVERAGE_CHANGED` で停止した場合も次回実行時に再計画する。

実取得に切り替えるには、利用権と直接API経路の明示承認を得て、同じアカウントの既存取得タスクと同時稼働しない運用を確認する。その後、設定例の3つの確認フラグをすべて `true` にし、`--execute` を指定する。認証は既存クライアントの設定を使う。取得結果は既存collector形式で `research/small_mvp/local_results/` に非公開保存する。エラー出力は固定理由と件数のみ。既存MCP運用はそのまま利用できる。

手動collectorの名前では `pending_` に英小文字・数字・アンダースコアが8文字続く形式を一時保存用に予約する。保存済み区間と公式営業日の照合は、入力カレンダーと重なる日付で行う。

user systemdテンプレートは毎日07:30 JSTのdry-run用。テンプレートの専用worktreeパス、Python、入力ファイルパスを環境に合わせる。配備・有効化は運用承認後に別途行う。
