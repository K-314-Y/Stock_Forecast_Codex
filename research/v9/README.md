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

## V7週次予測とV9市場傾向補正候補のコード

- [V7週次確率予測のソース](scripts/v7_weekly_probability_shadow.py): 完結した過去の週だけを学習に含め、UP・FLAT・DOWNの確率を計算。モデル群にはglobalと銘柄別ticker_shrunkなどがある。
- [V9の市場傾向補正モデル](scripts/v9_market_breadth_challenger.py): ticker_breadth_continuous_v1。10銘柄の20営業日前からの上昇割合が似た過去週に連続的な重みを付け、各週を独立した1件として縮小推定。元のticker_shrunk確率の銘柄別特徴を保ったまま補正する。固定仕様を事後調整しない。
- [V9新モデルのテスト](tests/test_v9_market_breadth_challenger.py): 未来データの混入防止、週単位の集計、既存モデルと評価対象の一致を検証する。

これはソースコードの控えで、株価や実データの再配布ではない。V7元コードはローカルの旧バージョンの読み込みモジュールに依存し、V9新モデルもV7と元のローカル依存ファイルを必要とするため、GitHubの単独checkoutだけでは実データを使うテストは完走しない。学習済み重みや実データは保存していない。新候補の既存履歴における成績は探索的なものであり、未知の将来での優位性を示すものではない。モデルを本番予測や売買に自動採用しない。

## V9 Pilot30: 教師ありモデルの比較研究（ソースのみ）

[Python予測モデル](scripts/v9_supervised_pilot30_shadow.py) と [合成テスト](tests/test_v9_supervised_pilot30_shadow.py) を追加。

- 保存済み30銘柄候補から通期欠損のある2銘柄を除外し、28銘柄の履歴を使用。保存済み100銘柄の短期間データは、週次学習には不足。
- 翌週始値から翌々週始値の変化をFLAT/UP/DOWN（しきい値±1%）で予測。
- 6つの価格特徴量：5/20/60営業日リターン、20日変動率、市場の上昇銘柄割合、相対20日リターン。
- 20完了週以上を学習対象とし、週ごとにロジスティック回帰とLightGBMを学習し、globalとticker_shrunkの基準予測と同じ週・銘柄を比較。
- 保存済み歴史での実験では、両教師ありモデルとも既存のticker_shrunkより高い誤差。成績を見てパラメータを調整したり正式モデルに昇格したりしていません。
- **評価上の制限**：全期間の欠損を見て銘柄を除外する事後選択バイアスがあり、すべての履歴は既観測。時点整合性、企業行動、権利も未認定。将来での優位性、取引可能性、収益性は保証しません。

モデルを実行するには元Linuxの検証済みローカル入力と関連スクリプト、numpy、scikit-learn、LightGBMが必要です。この研究ブランチには株価データ・学習済みモデル・個別予測・APIキーは含めません。単独チェックアウトでは実データを用いた実行はできません。
