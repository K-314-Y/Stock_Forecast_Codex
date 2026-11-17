# V9: 予測モデルと比較ロジックのソースコード

この研究ブランチはコードと設定の保存用です。株価、銘柄別の実測履歴、予測結果、学習済み重み、APIキー、受領記録、データ取得ログは含めません。

## 予測モデルの実装

このブランチに追加したモデルは、現在のローカル研究開発で使用している実装のソースコードです。V9が新しい学習済みモデルを完成させたという意味ではありません。

| モデル | 実装 | 仕組み |
| --- | --- | --- |
| 3つの基準確率の等重み平均 | [linear_pool](../../models/linear_pool/__init__.py) | 基準確率の平均と3クラス確率の決定的な丸め |
| 多項ロジスティック回帰 | [logistic](../../models/logistic/__init__.py) | 標準化とL2正則化 |
| LightGBM多クラス分類 | [lightgbm](../../models/lightgbm/__init__.py) | 固定した候補範囲から学習条件を選択 |

モデル識別子と役割は [model_registry.json](../../config/model_registry.json)、学習条件は [parallel_forward_trial_v1.json](../../config/parallel_forward_trial_v1.json)、共通の特徴量検査は [parallel_data.py](../../engine/parallel_data.py) を参照してください。開発コードの一部のため、データ取得・学習・本番予測の全パイプラインを単体では再現できません。

## V9で追加した比較ロジック

- [P0: v9_baseline_robustness_shadow.py](scripts/v9_baseline_robustness_shadow.py): 既に見た過去の週次Brierスコアについて、年別・モデル別・対比較の頑健性を確認。新しい学習や未知の将来検証ではありません。
- [P1: v9_frozen_comparison_contract.py](scripts/v9_frozen_comparison_contract.py): global と ticker_shrunk の2方式を、3クラスBrierスコアで照合する合成データ専用の比較契約。実データの取得・取り込み・予測生成・採点許可はありません。
- [P0テスト](tests/test_v9_baseline_robustness_shadow.py) と [P1テスト](tests/test_v9_frozen_comparison_contract.py): 実株価を使わない合成データ専用テスト。P0のV7ローカル接続確認1件は、非公開データ経路への依存を避けるため公開版ではスキップします。

## 実行・開発

Python 3を用意し、ブランチのルートで実行してください。

~~~bash
PYTHONDONTWRITEBYTECODE=1 python3 -B -m unittest discover -s research/v9/tests -p 'test_v9_*.py' -q
~~~

モデルの学習・実行には追加の numpy、scikit-learn、lightgbm、許諾されたローカル入力や未公開の開発中モジュールが必要です。この公開ソースだけでは実運用予測は起動しません。P0のCLIはローカルV7集計を供給するコードが必要ですが、build_report は匿名集計入力に対して使えます。P1の evaluate_contract は合成入力専用です。

## 精度と公開の扱い

コードの公開は精度、収益性、データの利用権、過去時点の情報のみでの学習を保証しません。V9 P0/P1は個人研究用の試算で、未観測の将来データによる予測精度の証明ではありません。株価の再配信、投資助言、自動売買を目的としません。

## ニュース解析の実装

[V3ニュース解析のソースコード・合成テスト](../v3_news/README.md) も保存しています。これはV9の予測モデルに未接続であり、ニュースによる予測精度向上の実績を示すものではありません。
