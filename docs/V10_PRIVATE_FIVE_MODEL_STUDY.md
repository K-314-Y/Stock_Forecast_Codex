# 本人専用 Light 初回窓の5モデル比較

**実データでの稼働前に独立再レビューが必須。** この実装の試験対象は架空アカウントのみ。本人専用の過去比較であり、PIT、利用権の追加、正式採用、学習資格、新規の受入評価を認定しない。既存の初回 learn で閲覧済みのラベルを使う。予測、取得、Free・Light の更新、台帳発行、契約更新は行わない。

## 稼働前に管理者が確認すること

- [既存の管理手順](JQUANTS_LIGHT_OFFLINE.md)に従い、本人承認、利用条件、保存・削除義務、時刻同期、全収集・学習経路の停止、最新の外部台帳を独立照合する。本人の Linux セッション、既存の比較用 Python、ローカルの flock・fsync・xattr・procfs・SQLite 対応ファイルシステムに限定する。JQUANTS_API_KEY は空文字も不可。既存 CLI の system() が両系統の timer/service 4 unit を検査する。状態変更機能はない。
- 契約は JST の confirmed_on 当日から expires_on **前日まで**。当日 06 時前は前々日、以降は前日までのスナップショットを許す。同一実行中の時計逆行、日付変更、期限切れは停止。長い fit 自体は途中で打ち切らず、復帰後に再検査する。日付をまたぎそうな場合は小さい予算で区切る。
- 初回 COMPLETED の既存 JSON receipt が最新であること。単体 seal や NOOP は拒否する。先行 HELD は古い版だけ許す。Free の floor・head、Light の anchor・head・seal、11ソース、設定、暦、全世代、初回予約と完了の版・件数・履歴・窓、現存カタログが一致しなければ停止する。更新後の別窓への切替はない。
- 絶対正規パスのみ。OS の passwd が示す本人ホームを H とする。Light、Free journal、receipt 保管先、下記2領域を H 内の別々の Git 外領域に置く。既存領域を移動・改変して条件を合わせない。シンボリックリンク、別名マウント、H 配下の別マウント、ハードリンク、collector との重複は禁止。専用ディレクトリは本人所有 0700、ファイルは本人所有 0600。Light 専用親にも既存と同じ排他が必要。既存 journal の xattr や台帳は更新しない。
- 管理者が初回に限り H/.v10-five-study に空の study.sqlite3 を事前用意し、H/.v10-five-acceptance/accepted.sha256 に独立照合した受入値を配置する。いずれも CLI で選択・生成できない。受入値は次の配列を既存 loop.encode で正規化し SHA-256 を取った小文字16進64文字、改行なし。id は [絶対パス文字列, st_dev, st_ino]。個人パスを研究結果には保存しない。

```text
[SHA256(receipt原本バイト), id(receipt親), receiptファイル名,
 id(H/.v10-five-study), [study.sqlite3のst_dev, study.sqlite3のst_ino]]
```

受入値と初回窓、対象版、予約・完了の有無は同一 UID で巻き戻せない外部管理記録と実行前後に突合する。受入値の再発行、保存先の変更、複製、初期化、巻き戻し、予約の解除は禁止。ローカル照合だけでは本人権限による全領域の同時巻き戻しを防げない。外部管理を確立できなければ実行不可。

## 再レビュー後の呼出し形式

リポジトリ直下で本人専用の端末を使う。L は既存 Light home、R は外部 receipt の絶対パス。出力や例外を共有ログへ転送しない。

```bash
PYTHONPATH="$PWD:$PWD/tests" OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 MKL_NUM_THREADS=1 \
  "$V10_DEV_PYTHON" -B -m engine.v10_private_five_model_study "$L" "$R" 10
```

末尾は追加試行数の上限 0〜500。0 でも初期化、再開検査、試行済み500件が合格していれば最終予約と評価を行う。読取専用の確認コマンドとして使わない。PARTIAL と COMPLETE は終了0、FAILED は1、BLOCKED は2。BLOCKED の場合は中断理由と永続状態を独立確認する。予約前の日付変更や試行中断で正常な部分状態が残った場合だけ、契約有効中に同じ条件で再開する。SQLite ジャーナル残留、破損、初期化途中、境界不一致の場合は証拠を保全して停止する。

## 分割・再開・結果の扱い

1. 既存 plan と同じ順でロックを取得し、台帳と研究領域、dataset の共有読取ロックも終了まで保持する。snapshot は全バーの整合性を読む。outer の特徴・ラベル配列は予約前には作らない。既存 policy.split の初回窓を使い、予測日前20営業日の特徴、翌営業日のラベル、境界をまたぐラベルの除外を共通化する。
2. ロジスティック回帰、ランダムフォレスト、LightGBM、CatBoost、XGBoost の順に各100試行。seed 42 からモデルと番号別に導出し、1スレッドで Optuna TPE を実行する。window は全期間固定。early で fit、inner 20日で loop.score の log_loss を最小化する。標準化は fit 内だけで、early stopping は使わない。各モデル80件以上の成功かつ11件以上が必要。全3クラスを要求し、確率列をラベル順に整列する。
3. started.json に計画のハッシュを固定する。SQLite には分割境界、識別ハッシュ、版・件数、依存、計画、候補と集計だけを保存する。試行前に失敗扱いで1枠を確定し、成功時に損失を反映する。再開時は順序、番号、チェックサム、候補の再生成結果まで照合する。中断枠の払い戻しはない。
4. 全件合格後に reserved.json を排他的に新規作成して fsync し、DB にも予約を確定する。train で各最良候補を再学習し、共通 outer 20日で log_loss と balanced_accuracy を集計する。予約後の失敗や中断は終端。完了時は保存済み集計だけを返す。日次損失、銘柄、行、特徴、実ラベル、確率、モデル、例外本文は保存しない。
5. study_only=true、forward_eligible=false、live_forward_eligible=false。正式前向き検証へ移行するには既存 learn と研究予約を含む閲覧済み label_end の最大値を独立台帳から確定し、それより**後**に始まる窓だけを許す変更と別レビューが必要。既存本番はこの研究記録を参照しないため、移行が済むまで自動連携・昇格は禁止。

## 合成試験

既存の比較環境で `PYTHONPATH="$PWD:$PWD/tests" "$V10_DEV_PYTHON" -B -m unittest test_v10_private_five_model_study test_v10_five_model_compare` を使用する。キー未設定、各スレッド上限1、ネットワークなしで実行する。テスト内だけで一時ディレクトリ、時計、停止状態を差し替える。実機の unit、実権限、実台帳、実データでの所要時間や障害復旧は未検証。
