"""A source-linked Markdown research readout, never an Official Forecast."""


def fmt(value, percent=False):
    if value is None:
        return 'N/A'
    return f'{value:.2%}' if percent else f'{value:.4f}'


def render_report(s):
    d, h, config = s['dataset'], s['hypothesis_zero'], s['config']
    top = h['top_realized_outcomes']['abs_close_to_close']
    text = [
        '# 日本株 Scanner Offline Research Report', '',
        f"判定: **{s['decision']}**。本研究ではMLを実装・本番接続していません。",
        '', '## 1. Dataset coverage', '',
        f"{d['first_session']}〜{d['last_session']}、固定候補{d['members']}銘柄、{d['sessions']} session、"
        f"{d['present_bars']} OHLCV行。欠損slot={d['missing_slots']}。",
        f"評価対象{len(s['eligible_counts_by_session'])}日、日次Eligible中央値={s['median_eligible']:.1f}銘柄。",
        f"品質flags: `{d['issues']}`。Source: run内`summary.json`のprovenance（入力path・SHA256・取得時刻）。",
        '', '## 2. Universe limitations', '',
        f"PIT状態=`{d['metadata']['universe_point_in_time_status']}`、calendar=`{d['metadata']['session_calendar_status']}`。",
        '固定候補集合に対し、前日価格・過去20日中央値売買代金で日次適格性と流動性上位capを決定。',
        '全日本株の過去構成・上場廃止銘柄を復元していません。Survivorship Bias除去済みではありません。',
        f"目標は約{config['universe']['max_members']}銘柄。現状の候補数が少なければ500銘柄Scannerへの外挿は禁止。",
        '価格/売買代金はprovider調整基準の影響を受けます。trading_value未提供時はClose×Volumeのproxyです。',
        '', '## 3. Hypothesis 0', '',
        '| Outcome | n | 平均 | 中央値 | 平均絶対値 | 絶対値中央値 |',
        '|---|---:|---:|---:|---:|---:|']
    for name, value in h['distributions'].items():
        text.append(f"| {name} | {value['n']} | {fmt(value['mean'], True)} | {fmt(value['median'], True)} | {fmt(value['mean_abs'], True)} | {fmt(value['median_abs'], True)} |")
    text += ['', f"`|Gap| > |Intraday|`の割合={fmt(h['gap_exceeds_intraday_fraction'], True)}。"
             f"Gap/Intraday相関={fmt(h['gap_intraday_correlation'])}、絶対値相関={fmt(h['abs_gap_intraday_correlation'])}。",
        f"大Gap（絶対値≥{config['outcome']['large_gap_abs']:.1%}）{h['large_gap_count']}件。"
        f"Intraday反転={fmt(h['large_gap_mean_reversion_fraction'], True)}、同方向={fmt(h['large_gap_momentum_fraction'], True)}。"
        f"Gap符号に揃えた平均Intraday={fmt(h['large_gap_mean_sign_aligned_intraday'], True)}。ゼロIntradayはどちらにも数えません。",
        f"各日のClose-to-Close絶対値上位{config['outcome']['top_outcome_fraction']:.0%}のうち、"
        f"Intraday絶対値≥{config['outcome']['remaining_intraday_abs']:.1%}の割合={fmt(top['remaining_intraday_above_threshold_fraction'], True)}、"
        f"IntradayがGapを上回る割合={fmt(top['intraday_exceeds_gap_fraction'], True)}（比較可能{top['comparable']}件）。",
        'これは実現値による事後的なターゲット診断で、予測成績・取引可能性の証明ではありません。',
        'Gapで大半が消化されるかは上記の比率で判定します。材料・News自体を観測していないため「材料の消化」を因果的には判定できません。',
        f"寄付き関連flags: `{h['flags']}`。日足のDateは寄付き時刻ではありません。時刻・特別気配・ストップ高安を推定で補いません。",
        '', '## 4. abnormal_moveの分母', '',
        '| 方式 | 日次scale変化の中央値（絶対log比） | p95 | floor率 | 直近ジャンプ後scale比の中央値（5日前比） |',
        '|---|---:|---:|---:|---:|']
    for v, diag in s['scale_diagnostics'].items():
        text.append(f"| {v} | {fmt(diag['median_abs_daily_log_scale_change'])} | {fmt(diag['p95_abs_daily_log_scale_change'])} | {fmt(diag['floor_fraction'], True)} | {fmt(diag['recent_jump_scale_ratio_to_5_sessions_ago']['median'])} |")
    text += ['', 'A=過去20日OC標本標準偏差、B=直近5日除外・60日絶対OC中央値、C=同67%点。',
        '方式間でscaleの水準自体が異なるため、異なる方式のabnormal raw値を直接比較して優劣を決めません。',
        'floor率・変化率・ジャンプ後の膨張・各方式内のBaseline差を併用します。ジャンプ後診断は記述統計です。',
        '', '## 5. Baseline / Top3・Top10・Top5% / Scanner Simple', '',
        f"B / Top3の実現abnormal平均が最大のBaseline（事後・記述的）: **{s['strongest_baseline_B_Top3_descriptive']}**。",
        '全方式の結果は`summary.json`、日次結果は`daily_metrics.csv`、全銘柄順位は`stock_dates.jsonl`。',
        '| 方式 | Top-k | Rule | 日数 | 平均k | abnormal平均 | abnormal中央値の日次平均 | Precision | Recall | Enrichment | rank相関 |',
        '|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|']
    for r in s['scanner_aggregate']:
        text.append(f"| {r['variant']} | {r['top_k']} | {r['method']} | {r['days']} | {fmt(r['selected_n'])} | {fmt(r['abnormal_mean'])} | {fmt(r['abnormal_median'])} | {fmt(r['precision'], True)} | {fmt(r['large_move_recall'], True)} | {fmt(r['top_k_enrichment'])} | {fmt(r['universe_rank_correlation'])} |")
    primary = [r for r in s['scanner_aggregate'] if r['variant'] == 'B' and r['top_k'] == 'Top3']
    simple = next((r for r in primary if r['method'] == 'simple'), None)
    strongest = next((r for r in primary if r['method'] == s['strongest_baseline_B_Top3_descriptive']), None)
    if simple and strongest:
        comparison = ('単純合成は最強Baselineを上回っていません。' if simple['abnormal_mean'] <= strongest['abnormal_mean']
                      else '探索的平均は最強Baselineを上回りますが、区間とholdout検証が必要です。')
        text += ['', f"B / Top3でSimple={fmt(simple['abnormal_mean'])}、最強Baseline={fmt(strongest['abnormal_mean'])}。"
                 f"{comparison}Randomとの差だけで合成やMLの追加価値を認めません。"]
    text += ['', 'Top-kはEligible数を超えません。Top5%はceil(n×5%)、最低1件。少数UniverseのTop10は全件選択となり比較力がありません。',
        'Large Moveは同方式abnormal≥configured threshold。Enrichment=Precision/当日UniverseのLarge Move率。',
        '日付に等ウェイト。欠損Outcomeは選定から削除せず、selected_missing_nとPrecision上下限を別保存。',
        '主Precision・Recall・rank相関は観測Outcomeに条件付けられます。未知Outcomeを非該当扱いしていません。',
        '', '### Simpleと各Baselineの日次paired差（B / abnormal平均）', '',
        f"| Top-k | 比較先 | paired日数 | Simple−Baseline平均 | {config['statistics']['block_sessions']}日block bootstrap 95%区間 |",
        '|---|---|---:|---:|---|']
    for r in s['paired_block_bootstrap']:
        if r['variant'] == 'B' and r['method'] == 'simple':
            interval = f"[{fmt(r['ci95'][0])}, {fmt(r['ci95'][1])}]" if r['ci95'] else 'N/A'
            text.append(f"| {r['top_k']} | {r['baseline']} | {r['n']} | {fmt(r['mean'])} | {interval} |")
    text += ['', '区間は設定されたblock長のcircular moving-block bootstrap。日次系列の近似定常性とblock内中心の依存を仮定。',
        '銘柄×日をiidとして検定していません。方式・Top-k・Baselineの多重比較補正なし、事後winnerの区間ではありません。',
        'これは探索的区間で、holdout検証や取引コスト控除後の収益性を示しません。',
        '', '## 6. Direction', '',
        'Officialモデル・frozen threshold/tableを変更・流用していません。研究用固定FLAT幅と過去ラベルだけで',
        'Base Rate / Momentum20 / MA20対MA60をexpanding計算。小標本の条件付き確率はBase Rateへfallback。',
        'Non-FLATについてP(UP)/(P(UP)+P(DOWN))の二値Brier・Log Loss・Accuracyを別集計。',
        '50:50 / 前日Close-to-Close順張り / 逆張りとの比較を`direction_daily.jsonl`と`summary.json`へ保存。',
        '二値0.5のAccuracyは0.5点として計上。ゼロ確率のLog Lossはnull+reason（隠れたclippingなし）。',
        '', '## 7. Leakage checks', '',
        f"機械チェック: `{s['leakage_checks']}`。",
        'Rolling windowの境界と未来OHLCV変更に対する不変性はsynthetic unit testsで検証。',
        '当日target percentileは保存専用でscoreには使用しません。企業行動はraw Gap/CCと利用可能Gap/CCを分離。',
        '', '## 8. Known limitations', '',
        '過去時点のデータvintage、全休場・欠損session、上場廃止、普通株区分、取引可能な寄付き、配当の経済効果は完全保証なし。',
        'split-normalized cacheを再調整しません。RAW/UNKNOWNの既知分割日はGap/CCをnullとしraw値を保持。',
        '当日停止・欠損を理由に事後的にEligibleから除外しません。欠損の評価バイアスは上下限と件数で可視化。',
        '固定Universeと事後調整価格により価格・流動性filterにもバイアスがあり得ます。既存cacheのTerms状態は未解決。',
        '', '## 9. MLを作る価値', '',
        f"結論: **{s['decision']}**。コード完成は予測価値の証明ではありません。",
        '十分なUniverse幅・日数と、事前固定したholdoutでBaselineを上回る証拠が揃うまでML追加を推奨しません。',
        '', '## 10. US / Newsを追加する価値', '',
        '本研究では未使用・未検証のため判定不能です。単純ルールへの増分価値は確認していません。',
        '次に1つ追加するなら、同一調整基準・明示的session表を持つ高流動性日本株約500銘柄のローカルOHLCV研究データです。',
        '', '## Safety / Regression', '',
        '研究CLIは研究runs配下へのcreate-only出力。engine/providers/models/Runner/schedulerへのimport・接続はありません。',
        '実際の回帰tests・作業前後hash照合結果は同梱の`VALIDATION.md`を参照してください。', '']
    return '\n'.join(text)
