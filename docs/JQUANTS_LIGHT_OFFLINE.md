# J-Quants Light 課金前の合成検証

`research/small_mvp/jquants_light_policy.py` の LIGHT_OFFLINE_V1 はメモリ上の計画と検査専用。契約確認が成功しても通信・保存・学習実行の入口はない。既存 Free の84日検査、85日代理遅延、4 rpm 上限、NOTICE、履歴、journal はそのまま使う。

## 再現手順

pytest 導入済み環境でリポジトリ直下から実行する。

```sh
TMPDIR="$PWD" PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python -B -m pytest -c /dev/null --rootdir="$PWD" --noconftest -p no:cacheprovider -qs research/small_mvp/tests/test_jquants_light_policy.py
```

1. `plan` にタイムゾーン付き日時を渡す。JST 06:00 前は前々日、以後は前日まで。開始は当日の5年前の応当日（2月29日がなければ3月1日）の翌日。余裕1日は暫定。両端込み730日以下、最大4 rpm。既存の `jquants_auto_acquisition.missing_chunks` も日差730超で分割する。将来は各区間内で欠損を抽出し、実行ごとの件数制限とページ単位の速度制御を別途設ける。
2. 合成テストでは平日を架空の営業日とし、区間ごとに FakeClient で `jquants_history_collector.fetch_code` を呼ぶ。実運用には検証済み取引カレンダーが必要。全銘柄について保存前に `check_rows` で既存形式、欠落、重複、調整係数1、正の出来高を確認する。失敗時は全体を保留し、補正しない。
3. `split` の pinned は設定と独立した固定記録を想定。全 Free 評価の最大 label_end 以上を固定し、初回はそれより後の直近20件、次回は前回 Light label_end より後の先頭20件を使う。特徴量は予測日前の20営業日、ラベルは翌営業日。内外とも学習ラベルは評価開始日未満。件数不足の None は HELD。過去の受信時刻は不明で、PIT_UNVERIFIED / NO_OFFICIAL_PROMOTION。Free 評価の正式採用への転用は禁止。

## 本番接続の前提（未実装）

契約確認日から期限日未満の JST 日付、本人限定の通常ファイル（0400/0600）、確認・私的利用・直接取得・排他の全項目が真であることを開始時と各通信前に再検証する。`check_contract` は入力メタデータのみ、`check_paths` は絶対パスの文字列のみを検査する。Light 専用の新規 raw/catalog/journal、リンクや別名・差し替え対策、固定ポリシーと履歴の永続化・巻き戻し防止、既存学習処理への接続は未実装。Free timer 停止、実行中サービスなし、アカウント排他、契約と仕様の再確認、検証、本人承認まで切り替えない。

導入前の確認先は [データ仕様](https://jpx-jquants.com/ja/spec/data-spec)、[更新時刻](https://jpx-jquants.com/en/spec/data-update)（日足16時30分頃という前提を再確認）、[レート制限](https://jpx-jquants.com/ja/spec/rate-limits)。今回のオフライン検証では未照会。
