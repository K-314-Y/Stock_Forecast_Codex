# J-Quants Light 課金前の合成検証

`research/small_mvp/jquants_light_policy.py` の LIGHT_OFFLINE_V1 はメモリ上の計画と検査専用。契約確認が成功しても通信・保存・学習実行の入口はない。既存 Free の84日検査、85日代理遅延、4 rpm 上限、NOTICE、履歴、journal はそのまま使う。

## 再現手順

pytest、Optuna、NumPy、scikit-learn 導入済みの Linux 環境でリポジトリ直下から実行する。

```sh
TMPDIR=/tmp OPENBLAS_NUM_THREADS=1 PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python -B -m pytest -c /dev/null --rootdir="$PWD" --noconftest -p no:cacheprovider -qs research/small_mvp/tests/test_{private_history_loop,jquants*,history_readiness_audit,auto_acquisition_catalog_e2e}.py
```

1. `plan` にタイムゾーン付き日時を渡す。JST 06:00 前は前々日、以後は前日まで。土日なら金曜日まで戻す。開始は当日の5年前の応当日（2月29日がなければ3月1日）から14暦日後。両端込み730日以下、最大4 rpm。既存の `jquants_auto_acquisition.missing_chunks` も日差730超で分割する。将来は各区間内で欠損を抽出し、実行ごとの件数制限とページ単位の速度制御を別途設ける。
2. 合成テストでは平日を架空の営業日とし、区間ごとに FakeClient で `jquants_history_collector.fetch_code` を呼ぶ。実運用には検証済み取引カレンダーが必要。全銘柄について保存前に `check_rows` で既存形式、欠落、重複、調整係数1、正の出来高を確認する。失敗時は全体を保留し、補正しない。
3. `split` の pinned は設定と独立した固定記録を想定。全 Free 評価の最大 label_end 以上を固定し、初回はそれより後の直近20件、次回は前回 Light label_end より後の先頭20件を使う。特徴量は予測日前の20営業日、ラベルは翌営業日。内外とも学習ラベルは評価開始日未満。件数不足の None は HELD。過去の受信時刻は不明で、PIT_UNVERIFIED / NO_OFFICIAL_PROMOTION。Free 評価の正式採用への転用は禁止。

## Stage2 合成専用の保存と比較

`jquants_light_rehearsal.create_fixture` は架空の1アカウントにつき /tmp 直下に新しい専用領域を作る。通常の設定や既存の Free 記録は開かない。呼び出し元は返された Account を保持し、終了時に合成領域を片付ける。合成の消費済み label_end 一覧の最大値と設定の floor が一致することを要求し、両ファイルのハッシュ、profile、各ディレクトリのデバイスと inode を固定する。契約は JST の確認日以上、期限日未満。設定変更による更新はできない。

`rehearse` はアカウントのディレクトリを非待機で排他ロックし、所有者とモード（ディレクトリ0700、通常ファイル0600）、リンク数、パス、契約と履歴を検査する。ファイルはディレクトリ記述子を基準にリンクを追わずに開き、作成は排他的。各世代の raw は合成日足の全履歴、catalog は日付と内容ハッシュを持つ合成専用の索引。既存世代と同じ先頭部分を要求する。20件不足なら書き込まず HELD。2回目以降は今回消費する label_end までを保存する。

FakeClient → fetch_code → 整数の日足（12340のみ）→ raw → catalog → 再読込 → 既存 prepare / evaluate をテストで実行。Light は予測日の直前までの20日を使う。Free の既定は従来の85暦日代理遅延。比較は共通のロジスティック回帰・森林、8試行、20日単位、現行モデルと頻度基準の双方に対する improves 判定。job に RESERVED を同期してから outer を評価し、COMPLETED に結果を追記する。どの世代も PIT_UNVERIFIED、NO_OFFICIAL_PROMOTION、execution_eligible と training_eligible は false。Free の NOTICE と journal 形式は変更しない。

ハッシュ連鎖とルートの拡張属性で末尾消失を検出する。予約残り、欠損、余分なファイル、改変、契約失効、保存後の学習不能などは例外で停止し、自動修復や再評価は行わない。Linux の flock と user 拡張属性が必要。

## 本番接続の前提（未実装）

合成の一覧自体の完全性、実際の Free 消費履歴との照合、独立した外部保管による全体巻き戻し防止、プロセス再起動後の信頼できる Account 復元は未実装。同一所有者が領域と拡張属性を一緒に復元する攻撃や、別領域を同じ実アカウントとして使うことは防げない。ロックの範囲は合成アカウント内。実運用の全経路共通排他、実パス分離、取引所の祝日・上場期間、複数銘柄、小数、権利落ちの独立証拠、5年窓からの古い履歴の退避、実 catalog への連携は未検証。先頭が窓外になれば停止する。

Light の実 API 入口はない。Free timer 停止、実行中サービスなし、契約・利用権・仕様と通信ごとの認可、本人承認を確認するまで切り替えない。

導入前の確認先は [データ仕様](https://jpx-jquants.com/ja/spec/data-spec)、[更新時刻](https://jpx-jquants.com/en/spec/data-update)（日足16時30分頃という前提を再確認）、[レート制限](https://jpx-jquants.com/ja/spec/rate-limits)。今回のオフライン検証では未照会。

## Stage2 回帰結果（基準 3e8920f）

- private_history_loop、jquants_light_policy、jquants_auto_acquisition、jquants_incremental_dataset、jquants_history_collector、auto_acquisition_catalog_e2e の6ファイルで187件＋14サブテスト合格。Free テストは無変更。Stage1 の開始日期待値2件は14日バッファに合わせた。
- 上記の再現手順では新規27件を含め256件＋155サブテスト合格。既存の optuna-venv とローカルキャッシュの pytest を使用。合成データのみ。実契約、実データ、実通信、運用切替は検証対象外。先行 Conditional Go を前提に追加の Gemini レビューは実施していない。
