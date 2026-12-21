# V10 合成データ専用5モデル比較

非公式・採用禁止。正式予測、学習資格、Light・Free取得、モデル保存には接続しない。
依存は独立した `requirements-v10-five-model-research.txt` を参照。
CompareConfigの synthetic_only は既定False。Trueの明示が必須で、整数1も拒否する。
信頼できる合成fixtureのJSONと同階層のCSVだけを指定する。
study用にリポジトリ外の本人所有の空ディレクトリ（0700、絶対パス）を用意する。

```python
from pathlib import Path
from engine.v10_five_model_compare import CompareConfig, run_compare

cfg = CompareConfig(Path("/tmp/example-private-study"), synthetic_only=True)
report = run_compare("/tmp/example-synthetic/fixture_manifest.json", cfg)
```

営業日は合成データの異なる予測日を使う。末尾20日を固定し、対象日とラベル判明時刻が
評価開始日と最早予測締切よりそれぞれ前の行だけを残す。内側も同様にpurgeし、
直近2区間各20日の全検証行のlog lossを最小化する。共通候補窓は60・120・240日・全期間のうち
全分割で3クラスを確保できるもの。各モデル独立のTPEを試行番号で再シードする。

各100試行（上限100）。一時停止には予算を変えず `max_new_trials` で今回の総追加数を指定する。
内側の候補学習・予測・評価で回復可能なエラーが出た試行はFAILとして記録し、次の試行へ進む。
提案・DB・パス・identityの異常や割り込みは再送出する。残存RUNNINGは再開時にFAILにする。
いずれのFAILも予算に含める。強制中断後は通常の一時停止と異なり、以後の提案が変わり得る。
全予算消化まではPARTIAL。各モデルで予算の80%以上（端数切上げ、100試行なら80件）の成功を要求する。
予算11以上ではさらに成功11件以上を要求する。PRUNEDは禁止、FAILはstartupに含めないため、
11件目の成功は必ず10件成功後にTPEで提案される。10試行以下は合成スモーク試験専用。
1モデルでも不足すればFAILEDとし、holdoutを評価しない。

全モデルが条件を満たせば最良設定と全訓練行のクラス頻度基準を同じ末尾期間で評価し、
log loss、balanced accuracy等を返す。試行別の失敗はmodelsのcountsとtrialsで確認する。
基準の評価前に先頭モデルのstudyへ計画と試行履歴に結び付けた予約を永続化する。
正常完了時は保存済み指標を再利用し、候補の最終評価失敗時はFAILEDとerrorを保存して返す。
DB・システム異常や割り込みは再送出する。予約だけ残った場合も再開時はFAILEDとなり、
同じstudyでholdoutを再評価しない。予約の欠落、完了と失敗の併存、チェックサム不一致は異常停止する。
入力・設定・コード・依存バージョン変更時は別ディレクトリが必要。
最終指標を見て再調整しない。

```sh
PYTHONPATH=tests "$V10_DEV_PYTHON" -B -m unittest -v test_v10_five_model_compare
```

実5モデル統合テストがUNVERIFIEDなら実ライブラリ検証は未完了。代替予測による制御テストとは区別する。
