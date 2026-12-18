# 合成データのスケジュール学習とTPE判定

既存のスケジュール学習コマンドに `--candidate-tpe` を明示した場合のみ連携する。Python では `run_scheduled_retraining(..., candidate_tpe=True)`。既存の有効化設定と実行時フラグも必要。取得ジョブやタイマーからは呼び出さない。

```bash
python -m engine.v10_scheduled_retraining \
  --config /private/synthetic/enabled.json \
  --manifest /private/synthetic/v1/manifest.json \
  --output-dir /private/synthetic/results \
  --enable-synthetic-retraining --synthetic-only --candidate-tpe
```

- リポジトリ外に本人所有の独立した0700ディレクトリを用意する。入力は版ごとに別のディレクトリに置き、CSVは同じ階層のファイル名で指定する。出力先は履歴を通して固定する。来歴を確認した合成データだけを使う。検証フラグやハッシュだけでは作成者を認証できない。
- 初回は最低170予測日。90日を起点に10日ずつ区切り、直近の完全な2区間が両方ともスケジュール学習の未閲覧評価期間内にある場合だけ実行する。端数の日もスケジュール評価で消費する。単独ゲートの既定は従来通りfold 6と7。
- 同じ評価期間で事前に決めた比較を一度だけ行う。スケジュール学習の採否にかかわらず、確定した版でTPEの履歴利用あり・なしを比較する。両方の条件を満たした場合だけ候補とする。ゲートの差は履歴利用の効果であり、現行モデルに対する改善の証明には使えない。現行モデルの差し替えも公式昇格も行わない。
- 確定した `runs/<版>/report.json` の `SCHEDULE_PASSED_PENDING_TPE` と `SCHEDULE_FAILED_PENDING_TPE` は前段の記録で、後から書き換えない。最終判定は `tpe-<版>/result.json` と台帳で確認する。ゲートの比較条件は `tpe-<版>/.v10-outer-used.json` に保存する。
- 同版のモード変更は拒否する。同版・同一内容・同一モードの完了済みTPE再投入は、結果ファイルと親の非symlink、台帳のSHA-256との一致を確認し、`NOOP_ALREADY_SUCCEEDED` とともに最終判定とゲート詳細を返す。新たな試行は行わない。
- 評価前に入力側の `.v10-outer-used.json` と台帳の閲覧上限を記録する。予約後の異常停止で `pending_tpe` が残れば、その出力先での学習を停止する。DBの再開・自動解除は行わない。マーカー、台帳、途中DBを保全し、原因を調査する。入力を複製して出力先も変更した場合や管理ファイルの手動削除までは防げない。
