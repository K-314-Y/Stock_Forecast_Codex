# V3 ニュース解析コード

V9のモデルに接続する前段のニュース・企業開示研究です。実ニュース本文、開示APIのレスポンス、銘柄別の取得データ、APIキー、学習済みモデルは含みません。

## コードの範囲

- ニュースの利用条件と公開時点の判定: news_source_gate.py、news_source_readiness_bridge.py
- ニュース選別と優先順位: news_priority_cache.py、news_vector_router.py
- ニュース分類とJev連携の研究: news_research_pipeline.py、news_jev_adapter.py
- コスト評価と架空ニュース分類のテスト: news_evaluation_protocol.py、news_budget_router.py、news_budget_benchmark.py
- 訂正・重複・開示受領時点の処理: news_ingest_evidence.py、tdnet_source_policy.py、tdnet_index_adapter.py、tdnet_receipt_journal.py
- 既存のJevニュース用モジュール: [engine/jev_news.py](../../engine/jev_news.py) と [設定](../../config/jev_news_filter_v1.json)

Jevニュース用モジュールには外部CLIとの通信処理があります。**実ニュースをV9の予測に追加したり、実ニュースから収益性の高いモデルを完成させたわけではありません。** 実ニュースのAPI取得・本番組込み・精度検証は別工程です。ニュース内容を外部AIに渡すには契約上の取り扱いの確認が必要です。

## コードの合成テスト

Python 3の標準ライブラリで実行できます。実ニュースや認証情報は使いません。

~~~bash
PYTHONPATH=research/v3_news:tests PYTHONDONTWRITEBYTECODE=1 python3 -B -m unittest discover -s research/v3_news -p 'test_*.py' -q
~~~

元の合成テストのうち、非公開のニュース受信モジュールを呼ぶことがないか監視する1箇所だけは、公開用コピーではそのモジュールを含めないため該当モジュールへのパッチを省きました。ファイルや通信を禁止する他の検査は残しています。元のLinux研究ファイルは変更していません。

別途、[Jevニュースモジュールのテスト](../../tests/test_jev_news.py) も保存しています。合成入力の補助ファイルは tests/parallel_fixture.py です。
