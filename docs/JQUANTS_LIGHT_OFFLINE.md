# J-Quants Light 課金前の合成検証

`research/small_mvp/jquants_light_policy.py` の LIGHT_OFFLINE_V1 はメモリ上の計画と検査専用。契約確認が成功しても通信・保存・学習実行の入口はない。既存 Free の84日検査、85日代理遅延、4 rpm 上限、NOTICE、履歴、journal はそのまま使う。

## 再現手順

pytest、Optuna、NumPy、scikit-learn 導入済みの Linux 環境でリポジトリ直下から実行する。

```sh
TMPDIR=/tmp OPENBLAS_NUM_THREADS=1 PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python -B -m pytest -c /dev/null --rootdir="$PWD" --noconftest -p no:cacheprovider -qs research/small_mvp/tests/test_{private_history_loop,jquants*,history_readiness_audit,auto_acquisition_catalog_e2e}.py
```

1. `plan` にタイムゾーン付き日時を渡す。JST 06:00 前は前々日、以後は前日まで。土日なら金曜日まで戻す。開始は当日の5年前の応当日（2月29日がなければ3月1日）から14暦日後。両端込み730日以下、最大4 rpm。既存の `jquants_auto_acquisition.missing_chunks` も日差730超で分割する。将来は各区間内で欠損を抽出し、実行ごとの件数制限とページ単位の速度制御を別途設ける。
2. 合成テストでは平日を架空の営業日とし、区間ごとに FakeClient で `jquants_history_collector.fetch_code` を呼ぶ。実運用には検証済み取引カレンダーが必要。全銘柄について保存前に `check_rows` で既存形式、欠落、重複、正の有限な調整係数、正の出来高を確認する。失敗時は全体を保留し、補正しない。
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

## Stage3 既存 snapshot と catalog の合成往復

基準は 1a2ed5f。監督者確認済みの Gemini Pro Orchestrator 事前レビュー（Conditional Go）に基づく。追加の Agy・事後レビューは実施していない。上記 Stage2 の保存先や評価処理には接続しない。

- `jquants_light_catalog.create_fixture` のコンテキスト内だけで `rehearse` を呼ぶ。例は `tests/test_jquants_light_catalog.py` の `test_catalog`。Linux の /tmp に毎回新規作成し、終了時に削除する。LIGHT_FAKE_CATALOG_V1、合成契約、開始日、銘柄、除外パス、所有者専用領域の device/inode を照合。Free BASE と明示した Free パスは文字列上の一致・親子関係を拒否し、Free の実体は開かない。別名マウントや Free 側のリンク先の実機照合は未実施。
- dataset に raw と既存のバージョンディレクトリを同居させる。別の journal は多重実行防止用で、評価記録は作らない。取得中は dataset も排他し、Linux の /proc/self/fd 経由で保存する。plan/update/load は各 API のロックを使用し、その間 journal のロックを維持する。協調しない同一所有者による差し替えや巻き戻しへの耐性は保証しない。
- 注入時計の JST 06:00 を境に前々日から前日へ切り替える。既存 calendar_days で公式形式の合成 Date/HolDiv の日付連続性、出典、取得時刻を検査し、営業日一覧と完全一致を要求する。長期の境界試験には営業日を少数に絞った架空暦を使う。実取引暦の正しさや上場期間は未検証。
- 厳密に FakeClient のみ受理。ページごとの仮想要求枠は同一クライアント内で15秒間隔、受信時刻は合成実行の開始時刻。実時間の待機・プロセス間のレート管理はない。429 等は再試行せず停止する。catalog 独自の実時計による未来時刻拒否も残るため、過去日時の fixture を使う。
- 既存 fetch_code で全銘柄を取得し、小数は JSON 数値から既存 Decimal 読み込みで検査する。共通の原子保存で rename 前に staging の manifest・ハッシュ・行を検証。両端込み最大730暦日。失敗区間は破棄し、完成済みの連続した先頭部分を再利用する。未取得の先頭が5年前の応当日＋14日より古ければ停止する。既存履歴は削除・短縮しない。全期間完成後だけ plan → update → load を実行し、同一版は NO_OP。保存後の障害では完成 snapshot を残す。
- available_at は null。権利・PIT・forward・学習・実行資格は付与せず、PIT_UNVERIFIED / NO_OFFICIAL_PROMOTION を維持する。本番入口・service・切替機能はない。次段階で Free journal からの評価 floor 独立固定、契約後限定の管理者切替、Free 停止・本人承認・実パス分離・通信認可の確認と本番 loop 接続を扱う。確認不能時は本番を有効化しない。

### Stage3 回帰結果

上記の再現手順（既存 optuna-venv とローカルキャッシュの pytest、出力捕捉あり）で **288件＋155サブテスト合格、16.84秒**。追加32件。2銘柄・複数区間・小数・ページング、連休と06時境界、730日境界、429・500・欠損・係数・出来高・価格の異常、staging 破棄、再開、ハッシュ改変、NO_OP、末尾追加、窓前進、期限・厳密な真偽値・パス・ロック・実接続への遷移防止を含む。既存テストは無変更。

## Stage4 管理者用の接続候補（基準 973a155）

本人による別途の契約・切替承認まで実行禁止。今回の検証は合成データとstubだけ。監督者が確認した追加事前レビューのConditional Goに基づく。追加の外部照会・事後レビューなし。Stage2のアカウントや独自catalogは使わない。

### 実機で切替前に確認すること

1. 本人が発効済みLightの利用範囲、保存・研究・学習の条件、直接取得、期間、データ仕様と利用枠を確認する。私的な過去比較に限定する。Freeの対象timerがdisabledかつinactive、serviceがinactiveであり、手動・別ホストを含め同じAPIアカウントの他処理がないことを管理者が独立に確認し、切替中も排他を維持する。本モジュールは停止・起動・systemd変更を行わない。
2. LinuxのGit外に1アカウントにつき一つの専用親ディレクトリを決める。直下に新しいLight専用home、その中に dataset、空の journal、config.json だけを置く。ディレクトリは本人所有0700、設定は本人所有0600の通常ファイル、絶対正規パス、リンクなし。flock、user xattr、fsync、/proc/self/fd、renameat2が必要。datasetは既存形式のrawとversionsを同居させる。Freeと共有・コピー・別名マウントしない。旧Free journalは別領域の本人所有0700を指定し、対象全世代が揃っていることとheadを管理者記録に照合する。Freeのconfigは読み込まない。
3. 設定のトップレベルは次の6項目だけ。具体的な合成例は tests/test_jquants_light_activation.py の setup にある。承認済み設定を配布する機能はない。

|項目|条件|
|---|---|
|profile|LIGHT_PRIVATE_V1|
|codes|昇順、重複なし、既存形式の銘柄コード（非空、固定件数上限なし）|
|free_journal|旧Free journalの絶対パス|
|approved|本人による切替承認の真偽値|
|contract|confirmed_on（発効確認日を含む）、expires_on（期限日を含まない）はJSTのYYYY-MM-DD。confirmed、private_use、direct、exclusiveはすべて厳密なtrue|
|calendar|事前に独立確認した公式暦。既存fetch_calendar形式のsource、retrieved_at、from、to、days。暦日ごとにDateとHolDivを連続収録し、将来の運用予定期間も含める。取得時刻は未来不可。署名や出典の真偽をオフラインでは証明できない|

Lightで実際に扱える銘柄数は、メモリ、保存容量、毎分4リクエスト（4rpm）の取得速度、処理の完了期限に制約される。100銘柄の取得・再読込・学習試験は数百営業日の合成データを使用し、5年×100銘柄は未実測。

### 起動順序と保管

管理者用CLIは既存の `jquants_light_activation.run` を呼ぶ。Linuxで依存関係を導入済みの信頼できるPythonを使い、リポジトリ直下の本人端末から一操作ずつ実行する。Live未検証。課金前に試せるのは次の `check` だけ。

```bash
python -B -m research.small_mvp.jquants_light_cli check
```

`check` は設定・seal・Free journal・認証情報を読まない。毎回 `/usr/bin/systemctl --user show` をLC_ALL=C、5秒制限で実行する。jquants-scheduled-backfill と v10-private-history の各 .timer / .service のId一致、loaded、inactive、dead、timerはdisabled、serviceはdisabledまたはstaticが必要。READY_FOR_ADMIN_REVIEW（終了0）はこの検査の通過だけを示す。本人承認、契約の発効、時刻同期、全経路の停止確認は管理者が行う。BLOCKED（2）・ERROR（1）など非0なら停止。CLIにunit操作はない。

#### 発効後に管理者が用意する設定と保管先

以下は実行できない架空の `config.json`。本人承認前、契約未設定、暦は形式例の1日だけ。上表に従い、対象期間の全暦日、実際の確認内容と日付、独立に照合した旧journalを設定する。初回取得の先頭営業日は取得可能範囲内、暦の末尾は取得対象最終日以降とする。評価に必要な履歴とFreeの最終label_end以後の余裕を確保する。キーは設定に含めない。

```json
{
  "profile": "LIGHT_PRIVATE_V1",
  "codes": ["12340", "56780"],
  "approved": false,
  "free_journal": "/example/free/journal",
  "contract": {
    "confirmed_on": null, "expires_on": null,
    "confirmed": false, "private_use": false, "direct": false, "exclusive": false
  },
  "calendar": {
    "source": "https://jpx-jquants.com/ja/spec/mkt-cal",
    "retrieved_at": "2021-02-10T06:00:00+09:00",
    "from": "2021-02-09", "to": "2021-02-09",
    "days": [{"Date": "2021-02-09", "HolDiv": "1"}]
  }
}
```

別途、repo・Light・Freeから独立した本人所有0700の専用保管ディレクトリを固定する。入力sealと出力receiptはその直下、所有者本人、0600、通常ファイル、単一リンク。絶対正規パスのみ。シンボリックリンク・別名マウント禁止。保管先の排他flockは処理終了まで保持する。別の管理者台帳で同一UIDによる巻き戻しを防ぎ、実行日時・操作・対象・入力と出力の記録を照合する。CLIはその台帳を探索・更新しない。

#### 初回pilot（契約発効・本人承認・Free停止確認後のみ）

以下の架空パスを置き換える。Bashで履歴・端末ログへの秘密の記録を避け、各段階で終了0と台帳照合を確認してから次へ進む。一括実行禁止。

```bash
umask 077
set +x
L=/example/account/light
V=/example/admin-ledger
cli=(python -B -m research.small_mvp.jquants_light_cli)
"${cli[@]}" plan "$L"
```

本人端末でJST日程、floor、free_head、anchor、sealを照合し、外部台帳に初回記録を保存する。照合したsealだけを小文字16進64桁（末尾改行可）で新規作成する。planのJSON全体は入力できない。

```bash
( set -C; read -r -p 'Verified seal: ' pin && [[ $pin =~ ^[0-9a-f]{64}$ ]] && printf '%s\n' "$pin" > "$V/000.seal" )
```

初回sealを再確認してから初期化する。

```bash
"${cli[@]}" init "$L" "$V/000.seal" "$V/001.json"
```

成功時の新規receiptを外部台帳へ追記し、次回の入力にそのまま指定する。初期化後の再確認例は `"${cli[@]}" plan "$L" "$V/001.json"`。取得前に契約・利用枠・排他を再確認する。acquireだけが通信可能。キーはサブシェルで非表示入力し、未設定なら停止する。

```bash
( read -rs -p 'API key: ' JQUANTS_API_KEY && printf '\n' && export JQUANTS_API_KEY && "${cli[@]}" acquire "$L" "$V/001.json" "$V/002.json" )
```

取得結果と新規receiptを独立照合・記録してから私的比較を実行する。

```bash
"${cli[@]}" learn "$L" "$V/002.json" "$V/003.json"
```

最後のreceiptも外部台帳に追記する。同じsealが続く場合も必ず最新のreceiptを使う。更新時は先に出力先の不存在を確認し、保管先に `.pending` を永続化する。成功時だけ `.receipt` から新規名に上書き禁止で公開し、親をfsyncして処理中の印を外す。異常終了、台帳更新失敗、残留ファイル、衝突時は証拠を全て保全し、別名・別保管先での再試行、削除、再封印を禁止する。Light側の変更とreceiptは単一トランザクションではない。独立監査と復旧判断が必要。契約更新・暦延長・ソース変更は別途移行が必要。

#### 既存処理の境界

- 初回の plan だけ external_seal=None。無通信・書込なし。windowsは取得可能期間の概算で既取得分を含む。JST06時前は前々日、以降は前日まで。5年前の応当日＋14日から両端込み最大730暦日。floor、free_head、設定・ソース・パスと実体・暦・評価規則を含むanchorの照合後、sealを同一UIDで巻き戻せない管理者台帳に保存する。
- init にそのsealを渡し、一度だけhomeの拡張属性にnoticeを固定する。以後planも最新の外部sealが必須。旧journalはO_RDONLYと共有flockで毎回全件検証する。完了済み評価なし、未完了予約、STOP、欠番、未移行の旧式のみの履歴、head不一致は停止。評価floorは完了済み最大label_end。設定・契約更新・暦延長・コード変更・Free更新でも自動再初期化しない。更新時は別途レビューした移行手順が必要。新homeでやり直さない。
- acquire は明示的に接続関数を渡した場合のみ。親・home・journalを非待機排他し、datasetのロック下で残りの先頭を検証。窓外なら短縮せず停止。公式暦の未取得区間を再照合し、日足を全銘柄分検証して区間単位で原子的に追加する。DailyConnectionは開始時15秒待機、4rpm、試行1回。待機後も認可を再確認する。失敗時は完成区間を残す。銘柄ごとの上場期間・IPO・休止・欠損・分割等で5年分の完全取得は保証しない。欠損、不正な調整係数、価格・出来高ゼロは取得を拒否する。取得済みの既存形式catalogから直接learnも可能。acquireによる続きの取得にはStage3のLight命名規則が必要。
- learn は無通信。既存snapshotで履歴prefixと版を検証し、予測日前20営業日の特徴量と翌営業日ラベルを使用。内外の学習label_endは評価開始未満。初回はFreeのfloorより後の直近20予測日、次は前回Lightのlabel_endより後の先頭20日。不足はHELD。同一版はNOOP。prepare後、RESERVEDを永続化してからevaluateしCOMPLETEDを追記する。既存Freeの85日とNOTICEは省略時のまま。四つのqualificationフラグはfalse、available_atはnull。PIT_UNVERIFIED / NO_OFFICIAL_PROMOTION。正式予測、Freeze、Outcomeや学習資格への転用不可。
- 成功ごとに返却されたseal、head、anchor、floor、free_headを外部台帳に追記し、次回はその最新値を渡す。sealはanchorとLight journal headのハッシュで、未評価のraw/catalog自体を外部封印しない。書込後の異常終了、台帳更新失敗、STOPPED、予約残り、履歴不一致では停止し、独立に監査する。ファイル削除、seal取り直し、再評価は禁止。

親のflockは同じ親を使う協調処理に限られる。既存Freeや別ホストを含む全経路排他は未検証。同一UIDが全履歴・xattr・外部記録まで戻す操作や、差し替え・別アカウント領域の偽装は防げない。ソースの固定は主要Pythonファイルのハッシュで、依存環境や実行バイナリの証明は含まない。実機での管理者照合を省略しない。

### Stage4 合成回帰記録

上記再現手順の対象ファイルを使用し、既存optuna-venvとローカルキャッシュのpytestで出力捕捉あり。各実行の終了コードは0。

|対象|合格件数|サブテスト合格|秒|
|---|---:|---:|---:|
|test_jquants_light_activation.py 単独|37|0|6.39|
|既存回帰（新規37件を除外）|288|155|17.09|
|全体|325|155|20.46|

既存loop生成の合成Free journal、複数銘柄の小数日足からcatalog作成と学習、HELD後の追加、NOOP、予約中断、巻き戻し、認可前拒否、stubでの公式暦不一致を含む。実接続、実契約、実Freeデータ、実timer、実機のレート・同時実行は未検証。

### 管理者CLIの合成回帰（基準 cf814cd）

既存optuna-venvとローカルキャッシュのpytestで出力捕捉あり。CLI単独56件合格（exit 0）、上記の全対象381件＋155サブテスト合格（exit 0）。4 unitの異常、実行中の状態変化、契約未確認時のFree参照拒否、合成pilot、receipt公開競合と異常終了後の停止を検証した。checkもsystemctl stubのみ。実機での停止状態や起動可否は判定していない。

独立再試験では待機モックの全体への影響を検出し、モジュール内sleepのみを差し替えるよう修正。評価条件は維持し、同一381件＋155サブテストを2回連続で合格。Carbon実機でcheck=BLOCKED（exit 2）、両Free timerはactive。契約変更、実API通信、稼働設定変更なし。

## Light の20営業日窓内調整（初期化前の変更）

[J-Quants の調整係数仕様](https://jpx-jquants.com/ja/spec/eq-bars-daily/adj) に従い、Light の取得・再読込では分割、併合、ライツ等の正の有限な AdjFactor を保持する。銘柄ごとに検証済み営業日を全件要求する。権利落ち日を含む欠落、重複、桁制約違反、不整合な OHLC、係数や出来高の欠損・非正値は対象区間を拒否する。行の除外や穴埋めは行わず、再開時も完成済み区間を検証する。

early・train・inner・outer の各標本で、予測日前の20営業日の末日を基準にする。各行より後の窓内係数だけを掛け合わせ、その積で raw O/H/L/C を乗算し、raw Vo を除算する。権利落ち日の自身には適用せず、窓初日の係数はどの行にも作用しない。取得区間をまたいでも同じ規則を使う。計算は Fraction で行い、特徴量が完成してから float に変換する。配信済みの調整後価格・出来高、予測日以降の係数や価格は特徴量に使わない。ラベルは従来どおりラベル日当日の raw O/C で決める。

保存値、履歴ハッシュの計算方法、journal 形式、Free の非単位係数拒否を維持する。Light は変更後のソースで新規初期化し、旧 anchor を引き継がない。提供履歴には遡及改訂の可能性があり、当時入手可能だった値の再現は保証できない。PIT 未検証、学習資格なし、正式採用なし。合成データでの比較のみで、実 API と実データでの学習精度は未確認。
