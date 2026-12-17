"""Offline synthetic tests for Forward Shadow Snapshot Adapter (Phase 1.1).

Covers Phase 1 and Phase 1.1 scenarios using unittest and TemporaryDirectory only.
Never accesses network, Rakuten RSS, Windows, or production artifacts.
"""
import copy
import json
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from research.scanner.data import aware
from research.scanner.forward_shadow import (
    contract,
    engine,
    input_staging,
    metrics,
    snapshot_adapter as adapter,
    specs,
    storage,
)

JST = timezone(timedelta(hours=9))
TARGET_T = '2026-10-19'
TARGET_T1 = '2026-10-20'
TARGET_T2 = '2026-10-21'
FROZEN_AT = aware('2026-10-17T12:00:00+09:00')
MORNING_T = aware('2026-10-19T08:00:00+09:00')
EVENING_T = aware('2026-10-19T18:30:00+09:00')
MORNING_T1 = aware('2026-10-20T08:00:00+09:00')
EVENING_T1 = aware('2026-10-20T18:30:00+09:00')


def exchange_sessions(end_session, count):
    day = date.fromisoformat(end_session)
    out = []
    while len(out) < count:
        if day.weekday() < 5:
            out.append(day.isoformat())
        day -= timedelta(days=1)
    return out[::-1]


def make_csv_bytes(session_day, tickers, day_idx=0, include_optional=True, custom_rows=None):
    header = ('Code,Date,Open,High,Low,Close,Volume,TradingValue,Source'
              if include_optional else 'Code,Date,Open,High,Low,Close,Volume')
    lines = [header]
    rows_map = custom_rows or {}
    for idx, ticker in enumerate(tickers):
        if ticker in rows_map:
            r = rows_map[ticker]
            o, h, low, c, v = r['open'], r['high'], r['low'], r['close'], r['volume']
        else:
            o = 1000 + idx * 10 + (day_idx % 7)
            h = o + 25 + ((day_idx * 3 + idx) % 19)
            low = o - 15
            c = o + 5 + (day_idx % 5)
            v = 1_000_000 + idx * 5000
        if include_optional:
            tv = int(c * v)
            lines.append(f'{ticker},{session_day},{o},{h},{low},{c},{v},{tv},SYNTHETIC_TEST_ONLY')
        else:
            lines.append(f'{ticker},{session_day},{o},{h},{low},{c},{v}')
    return ('\n'.join(lines) + '\n').encode('utf-8')


def make_session_meta(session_day, retrieved_at=None, **overrides):
    meta = {
        'source_session': session_day,
        'available_at': f'{session_day}T15:35:00+09:00',
        'revision_as_of': f'{session_day}T16:00:00+09:00',
        'source_as_of': f'{session_day}T16:05:00+09:00',
    }
    if retrieved_at is not None:
        meta['retrieved_at'] = retrieved_at
    meta.update(overrides)
    return meta


class SnapshotAdapterTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / 'research/scanner'
        self.root.mkdir(parents=True)
        self.inputs = self.root / 'forward_shadow/inputs'

        self.root_patch = patch.object(storage, 'SCANNER_ROOT', self.root)
        self.root_patch.start()
        self.addCleanup(self.root_patch.stop)

        self.clock_patch = patch.object(engine, 'utc_now', return_value=FROZEN_AT)
        self.clock = self.clock_patch.start()
        self.addCleanup(self.clock_patch.stop)

        def synced_staging_timestamps():
            now = engine.utc_now().astimezone(timezone.utc)
            return {
                'created_at_jst': now.astimezone(JST).isoformat(),
                'created_at_utc': now.isoformat().replace('+00:00', 'Z'),
            }

        self.ts_patch = patch.object(input_staging, 'timestamps', side_effect=synced_staging_timestamps)
        self.ts_patch.start()
        self.addCleanup(self.ts_patch.stop)

        with patch.object(engine, '_verify_source', return_value={'run_id': 'synthetic_source_only'}):
            engine.create_freezes()

        # 71 sessions ending at TARGET_T -> 70 historical sessions (sessions[:-1])
        self.sessions_t = exchange_sessions(TARGET_T, 71)
        self.history_t = self.sessions_t[:-1]
        self.candidates = [
            {'ticker': f'{1300 + i}', 'exchange': 'XTKS', 'currency': 'JPY',
             'security_type': 'ORDINARY_EQUITY'}
            for i in range(4)
        ]
        self.tickers = [m['ticker'] for m in self.candidates]

        # Build 70-session Bootstrap bundle at 2026-10-18T20:00:00+09:00
        self.clock.return_value = aware('2026-10-18T20:00:00+09:00')
        session_csvs = {
            s_day: make_csv_bytes(s_day, self.tickers, idx)
            for idx, s_day in enumerate(self.history_t)
        }
        self.bundle_dir = adapter.build_bootstrap_bundle(
            bundle_id='boot_70d_v1',
            session_csvs=session_csvs,
            source='SYNTHETIC_TEST_ONLY',
            data_kind='TEST_FIXTURE',
            inputs=self.inputs,
        )
        self.session_meta = {
            s_day: make_session_meta(s_day, retrieved_at='2026-10-18T20:00:00+09:00')
            for s_day in self.history_t
        }
        self.clock.return_value = MORNING_T

    def _stage_daily_csv(self, source_session, stage_target_session, csv_bytes,
                         source='SYNTHETIC_TEST_ONLY', fixture=True):
        csv_file = self.root / f'temp_{source_session}_{stage_target_session}.csv'
        csv_file.write_bytes(csv_bytes)
        pkg = input_staging.build(
            csv_file, stage_target_session, source_session, source,
            fixture=fixture, inputs=self.inputs,
        )
        dest, receipt = input_staging.stage(pkg, inputs=self.inputs)
        return dest, receipt

    # 1. Bootstrap 70営業日分の検証・統合
    def test_01_bootstrap_70_sessions_validation_and_integration(self):
        validated = adapter.validate_bootstrap_bundle(self.bundle_dir, expected_data_kind='TEST_FIXTURE')
        self.assertEqual(validated['manifest']['schema_version'], adapter.BUNDLE_SCHEMA)
        self.assertEqual(validated['manifest']['acquisition_mode'], 'HISTORICAL_BACKFILL')
        self.assertEqual(len(validated['sessions']), 70)
        self.assertEqual(sorted(validated['records_by_session']), self.history_t)
        for s_day in self.history_t:
            self.assertEqual(validated['sessions'][s_day]['row_count'], 4)
            self.assertEqual(set(validated['records_by_session'][s_day]), set(self.tickers))

    # 2. 正常なRanking JSON生成
    def test_02_valid_ranking_snapshot_generation(self):
        snap = adapter.build_ranking_snapshot(
            target_session=TARGET_T,
            sessions=self.sessions_t,
            candidate_members=self.candidates,
            session_metadata=self.session_meta,
            source_as_of='2026-10-19T07:30:00+09:00',
            membership_as_of='2026-10-19T07:30:00+09:00',
            bootstrap_bundle_dir=self.bundle_dir,
            inputs=self.inputs,
        )
        validated, parsed_bars, h = contract.validate_snapshot(snap, 'RANKING', MORNING_T)
        self.assertEqual(validated['kind'], 'RANKING')
        self.assertEqual(validated['target_session'], TARGET_T)
        self.assertEqual(validated['data_through_session'], self.history_t[-1])
        self.assertEqual(len(parsed_bars), 70 * 4)
        self.assertTrue(len(h) == 64)
        out_file = adapter.snapshot_output_path('RANKING', TARGET_T, inputs=self.inputs)
        self.assertTrue(out_file.is_file())

    # 3. 正常なOutcome JSON生成
    def test_03_valid_outcome_snapshot_generation(self):
        rank_snap = adapter.build_ranking_snapshot(
            target_session=TARGET_T,
            sessions=self.sessions_t,
            candidate_members=self.candidates,
            session_metadata=self.session_meta,
            source_as_of='2026-10-19T07:30:00+09:00',
            membership_as_of='2026-10-19T07:30:00+09:00',
            bootstrap_bundle_dir=self.bundle_dir,
            inputs=self.inputs,
        )
        engine.save_ranking(rank_snap)

        self.clock.return_value = EVENING_T
        csv_t = make_csv_bytes(TARGET_T, self.tickers, day_idx=70)
        self._stage_daily_csv(TARGET_T, TARGET_T1, csv_t)
        meta_t = make_session_meta(TARGET_T, retrieved_at='2026-10-19T18:30:00+09:00')

        out_snap = adapter.build_outcome_snapshot(
            target_session=TARGET_T,
            session_meta=meta_t,
            source_as_of='2026-10-19T16:05:00+09:00',
            inputs=self.inputs,
        )
        validated, parsed_bars, _ = contract.validate_snapshot(out_snap, 'OUTCOME', EVENING_T)
        self.assertEqual(validated['kind'], 'OUTCOME')
        self.assertEqual(validated['target_session'], TARGET_T)
        self.assertEqual(validated['data_through_session'], TARGET_T)
        self.assertEqual(len(parsed_bars), 4)
        self.assertTrue(all(b['session_date'] == TARGET_T for b in validated['bars']))

    # 4. 当日Outcomeと翌日Rankingで同じ日次CSVを再利用
    def test_04_reuse_daily_csv_for_day_t_outcome_and_day_t_plus_1_ranking(self):
        rank_snap_t = adapter.build_ranking_snapshot(
            target_session=TARGET_T,
            sessions=self.sessions_t,
            candidate_members=self.candidates,
            session_metadata=self.session_meta,
            source_as_of='2026-10-19T07:30:00+09:00',
            membership_as_of='2026-10-19T07:30:00+09:00',
            bootstrap_bundle_dir=self.bundle_dir,
            inputs=self.inputs,
        )
        engine.save_ranking(rank_snap_t)

        # Stage TARGET_T daily package once after close on TARGET_T
        self.clock.return_value = EVENING_T
        csv_t = make_csv_bytes(TARGET_T, self.tickers, day_idx=70)
        _, receipt_t = self._stage_daily_csv(TARGET_T, TARGET_T1, csv_t)
        meta_t = make_session_meta(TARGET_T, retrieved_at='2026-10-19T18:30:00+09:00')

        out_snap_t = adapter.build_outcome_snapshot(
            target_session=TARGET_T,
            session_meta=meta_t,
            source_as_of='2026-10-19T16:05:00+09:00',
            inputs=self.inputs,
        )
        engine.save_outcome(out_snap_t)

        # Next morning TARGET_T1: reuse the exact same staged package for TARGET_T in Ranking history
        self.clock.return_value = MORNING_T1
        sessions_t1 = self.sessions_t[1:] + [TARGET_T1]
        meta_for_t1 = dict(self.session_meta, **{TARGET_T: meta_t})
        rank_snap_t1 = adapter.build_ranking_snapshot(
            target_session=TARGET_T1,
            sessions=sessions_t1,
            candidate_members=self.candidates,
            session_metadata=meta_for_t1,
            source_as_of='2026-10-20T07:30:00+09:00',
            membership_as_of='2026-10-20T07:30:00+09:00',
            bootstrap_bundle_dir=self.bundle_dir,
            inputs=self.inputs,
        )
        engine.save_ranking(rank_snap_t1)

        daily_src_out = next(s for s in out_snap_t['sources'] if s['source_id'] == f'daily:{TARGET_T}')
        daily_src_rank_t1 = next(s for s in rank_snap_t1['sources'] if s['source_id'] == f'daily:{TARGET_T}')
        self.assertEqual(daily_src_out['sha256'], receipt_t['csv_sha256'])
        self.assertEqual(daily_src_rank_t1['sha256'], receipt_t['csv_sha256'])
        self.assertEqual(daily_src_out['locator'], daily_src_rank_t1['locator'])

    # 5. Provider一致・不一致
    def test_05_provider_consistency_and_unapproved_provider_rejection(self):
        # Unverified RAKUTEN_MS2_RSS is rejected in Phase 1
        with self.assertRaisesRegex(adapter.AdapterError, 'RAW_PROVIDER_IN_FIXTURE_LANE|UNAPPROVED_PRODUCTION_PROVIDER'):
            adapter.build_ranking_snapshot(
                target_session=TARGET_T,
                sessions=self.sessions_t,
                candidate_members=self.candidates,
                session_metadata=self.session_meta,
                source_as_of='2026-10-19T07:30:00+09:00',
                membership_as_of='2026-10-19T07:30:00+09:00',
                provider=adapter.RAKUTEN_MS2_RSS_UNVERIFIED_PROVIDER,
                bootstrap_bundle_dir=self.bundle_dir,
                inputs=self.inputs,
            )

        # Even if someone tries to spoof True on RAKUTEN_MS2_RSS in RAW lane, Phase 1 blocks it
        spoofed_rakuten = dict(adapter.SYNTHETIC_PROVIDER, provider_id='RAKUTEN_MS2_RSS')
        with self.assertRaisesRegex(adapter.AdapterError, 'UNAPPROVED_PRODUCTION_PROVIDER'):
            adapter.validate_provider_for_phase1(spoofed_rakuten, 'RAW')

        # Outcome provider mismatch against committed Ranking is rejected
        rank_snap = adapter.build_ranking_snapshot(
            target_session=TARGET_T,
            sessions=self.sessions_t,
            candidate_members=self.candidates,
            session_metadata=self.session_meta,
            source_as_of='2026-10-19T07:30:00+09:00',
            membership_as_of='2026-10-19T07:30:00+09:00',
            bootstrap_bundle_dir=self.bundle_dir,
            inputs=self.inputs,
        )
        engine.save_ranking(rank_snap)
        self.clock.return_value = EVENING_T
        self._stage_daily_csv(TARGET_T, TARGET_T1, make_csv_bytes(TARGET_T, self.tickers, 70))
        meta_t = make_session_meta(TARGET_T, retrieved_at='2026-10-19T18:30:00+09:00')

        altered_provider = dict(adapter.SYNTHETIC_PROVIDER, cost='CHANGED_COST')
        with self.assertRaisesRegex(adapter.AdapterError, 'OUTCOME_PROVIDER_CONTRACT_CHANGED'):
            adapter.build_outcome_snapshot(
                target_session=TARGET_T,
                session_meta=meta_t,
                source_as_of='2026-10-19T16:05:00+09:00',
                provider=altered_provider,
                inputs=self.inputs,
            )

    # 6. 必須JSONフィールドの完全一致
    def test_06_exact_json_fields_match_contract(self):
        rank_snap = adapter.build_ranking_snapshot(
            target_session=TARGET_T,
            sessions=self.sessions_t,
            candidate_members=self.candidates,
            session_metadata=self.session_meta,
            source_as_of='2026-10-19T07:30:00+09:00',
            membership_as_of='2026-10-19T07:30:00+09:00',
            bootstrap_bundle_dir=self.bundle_dir,
            inputs=self.inputs,
        )
        self.assertEqual(set(rank_snap), contract.SNAPSHOT_FIELDS | contract.RANK_FIELDS)
        self.assertEqual(set(rank_snap['provider']), contract.PROVIDER_FIELDS)
        for s in rank_snap['sources']:
            self.assertEqual(set(s), contract.SOURCE_FIELDS)
        for m in rank_snap['members']:
            self.assertEqual(set(m), contract.MEMBER_FIELDS)
        for b in rank_snap['bars']:
            self.assertEqual(set(b), contract.BAR_FIELDS)

        engine.save_ranking(rank_snap)
        self.clock.return_value = EVENING_T
        self._stage_daily_csv(TARGET_T, TARGET_T1, make_csv_bytes(TARGET_T, self.tickers, 70))
        out_snap = adapter.build_outcome_snapshot(
            target_session=TARGET_T,
            session_meta=make_session_meta(TARGET_T, retrieved_at='2026-10-19T18:30:00+09:00'),
            source_as_of='2026-10-19T16:05:00+09:00',
            inputs=self.inputs,
        )
        self.assertEqual(set(out_snap), contract.SNAPSHOT_FIELDS)
        self.assertFalse(set(out_snap) & contract.RANK_FIELDS)

    # 7. 70営業日履歴の時系列整合
    def test_07_70_session_chronological_and_calendar_integrity(self):
        # Fewer than 70 historical sessions rejected
        with self.assertRaisesRegex(adapter.AdapterError, 'MINIMUM_70_HISTORICAL_EXCHANGE_SESSIONS_REQUIRED'):
            adapter.build_ranking_snapshot(
                target_session=TARGET_T,
                sessions=self.sessions_t[-70:],  # Only 69 history + 1 target
                candidate_members=self.candidates,
                session_metadata=self.session_meta,
                source_as_of='2026-10-19T07:30:00+09:00',
                membership_as_of='2026-10-19T07:30:00+09:00',
                bootstrap_bundle_dir=self.bundle_dir,
                inputs=self.inputs,
                write_output=False,
            )

        # Missing a session in Bootstrap/Daily without compression must fail closed
        extra_early_sessions = exchange_sessions(TARGET_T, 72)
        with self.assertRaisesRegex(adapter.AdapterError, 'MISSING_EXCHANGE_SESSION_PACKAGE'):
            adapter.build_ranking_snapshot(
                target_session=TARGET_T,
                sessions=extra_early_sessions,
                candidate_members=self.candidates,
                session_metadata=self.session_meta,
                source_as_of='2026-10-19T07:30:00+09:00',
                membership_as_of='2026-10-19T07:30:00+09:00',
                bootstrap_bundle_dir=self.bundle_dir,
                inputs=self.inputs,
                write_output=False,
            )

    # 8. 当日・未来OHLCV混入拒否
    def test_08_current_and_future_ohlcv_leakage_rejected(self):
        # If target_session (TARGET_T) is already staged in daily inputs before Ranking, reject
        self._stage_daily_csv(TARGET_T, TARGET_T1, make_csv_bytes(TARGET_T, self.tickers, 70))
        with self.assertRaisesRegex(adapter.AdapterError, 'CURRENT_OR_FUTURE_OHLCV_LEAKAGE'):
            adapter.build_ranking_snapshot(
                target_session=TARGET_T,
                sessions=self.sessions_t,
                candidate_members=self.candidates,
                session_metadata=self.session_meta,
                source_as_of='2026-10-19T07:30:00+09:00',
                membership_as_of='2026-10-19T07:30:00+09:00',
                bootstrap_bundle_dir=self.bundle_dir,
                inputs=self.inputs,
            )
        self.assertFalse(adapter.snapshot_output_path('RANKING', TARGET_T, inputs=self.inputs).exists())

    # 9. 不明なsplit/flagの安全な表現
    def test_09_unknown_split_and_flags_safe_representation(self):
        snap = adapter.build_ranking_snapshot(
            target_session=TARGET_T,
            sessions=self.sessions_t,
            candidate_members=self.candidates,
            session_metadata=self.session_meta,
            source_as_of='2026-10-19T07:30:00+09:00',
            membership_as_of='2026-10-19T07:30:00+09:00',
            bootstrap_bundle_dir=self.bundle_dir,
            inputs=self.inputs,
        )
        for b in snap['bars']:
            self.assertIsNone(b['split'])
            self.assertIsNone(b['dividend'])
            self.assertIsNone(b['adjustment_factor'])
            self.assertIsNone(b['open_time'])
            for flag in contract.FLAGS:
                self.assertEqual(b[flag], 'UNKNOWN')

        engine.save_ranking(snap)
        self.clock.return_value = EVENING_T
        self._stage_daily_csv(TARGET_T, TARGET_T1, make_csv_bytes(TARGET_T, self.tickers, 70))
        out_snap = adapter.build_outcome_snapshot(
            target_session=TARGET_T,
            session_meta=make_session_meta(TARGET_T, retrieved_at='2026-10-19T18:30:00+09:00'),
            source_as_of='2026-10-19T16:05:00+09:00',
            inputs=self.inputs,
        )
        engine.save_outcome(out_snap)
        outcome = engine.load_outcome(TARGET_T)
        for row in outcome['rows']:
            self.assertIsNone(row['gap'])
            self.assertIsNone(row['close_to_close_return'])
            self.assertIsNotNone(row['intraday_return'])
            self.assertEqual(row['tradability'], 'UNKNOWN')
            self.assertEqual(row['flags']['corporate_action_gap_status'], 'UNKNOWN_SPLIT_METADATA')

    # 10. 値付かずと取得失敗の区別
    def test_10_distinguish_confirmed_unpriced_from_rss_fetch_error(self):
        # (a) Fabricating 0 price in CSV is rejected
        zero_price_csv = make_csv_bytes(
            TARGET_T, self.tickers, 70,
            custom_rows={'1300': {'open': 0, 'high': 0, 'low': 0, 'close': 0, 'volume': 0}},
        )
        with self.assertRaisesRegex(adapter.AdapterError, 'ZERO_OR_NEGATIVE_PRICE_FABRICATION_REJECTED'):
            adapter._parse_csv_records(zero_price_csv, TARGET_T, 'SYNTHETIC_TEST_ONLY', 'TEST_FIXTURE')

        # (b) RSS fetch error disguised as confirmed_unpriced is rejected
        rank_snap = adapter.build_ranking_snapshot(
            target_session=TARGET_T,
            sessions=self.sessions_t,
            candidate_members=self.candidates,
            session_metadata=self.session_meta,
            source_as_of='2026-10-19T07:30:00+09:00',
            membership_as_of='2026-10-19T07:30:00+09:00',
            bootstrap_bundle_dir=self.bundle_dir,
            inputs=self.inputs,
        )
        engine.save_ranking(rank_snap)
        self.clock.return_value = EVENING_T
        # 1300 is not in CSV on TARGET_T
        csv_without_1300 = make_csv_bytes(TARGET_T, self.tickers[1:], 70)
        self._stage_daily_csv(TARGET_T, TARGET_T1, csv_without_1300)

        bad_meta = make_session_meta(
            TARGET_T,
            retrieved_at='2026-10-19T18:30:00+09:00',
            confirmed_unpriced={'1300': {'ticker': '1300', 'query_status': 'RSS_FETCH_ERROR', 'halted': 'TRUE'}},
        )
        with self.assertRaisesRegex(adapter.AdapterError, 'RSS_FETCH_ERROR_CANNOT_BE_TREATED_AS_UNPRICED'):
            adapter.build_outcome_snapshot(
                target_session=TARGET_T,
                session_meta=bad_meta,
                source_as_of='2026-10-19T16:05:00+09:00',
                inputs=self.inputs,
                write_output=False,
            )

        # (c) Explicit fetch_errors in session metadata rejects universe assembly
        err_meta = make_session_meta(
            TARGET_T,
            retrieved_at='2026-10-19T18:30:00+09:00',
            fetch_errors={'1300': 'RSS_TIMEOUT'},
        )
        with self.assertRaisesRegex(adapter.AdapterError, 'CANDIDATE_UNIVERSE_INCOMPLETE_RSS_FETCH_ERROR'):
            adapter.build_outcome_snapshot(
                target_session=TARGET_T,
                session_meta=err_meta,
                source_as_of='2026-10-19T16:05:00+09:00',
                inputs=self.inputs,
                write_output=False,
            )

        # (d) Confirmed unpriced/halted stock produces null OHLC and explicit TRUE flag
        valid_unpriced_meta = make_session_meta(
            TARGET_T,
            retrieved_at='2026-10-19T18:30:00+09:00',
            confirmed_unpriced={
                '1300': {
                    **self._missing_record(self.inputs, '1300', TARGET_T, reason='CONFIRMED_HALTED'),
                    'ticker': '1300',
                    'query_status': 'CONFIRMED_HALTED',
                    'halted': 'TRUE',
                    'opening_unavailable': 'TRUE',
                    'volume': 0.0,
                }
            },
        )
        for field in adapter.UNPRICED_EVIDENCE_FIELDS:
            missing_proof = copy.deepcopy(valid_unpriced_meta)
            missing_proof['confirmed_unpriced']['1300'].pop(field)
            with self.subTest(missing_unpriced_field=field):
                reason = ('RSS_FETCH_ERROR_CANNOT_BE_TREATED_AS_UNPRICED' if field == 'query_status'
                          else 'UNPRICED_EVIDENCE_FIELDS_REQUIRED')
                with self.assertRaisesRegex(adapter.AdapterError, reason):
                    adapter.build_outcome_snapshot(
                        target_session=TARGET_T, session_meta=missing_proof,
                        source_as_of='2026-10-19T16:05:00+09:00',
                        inputs=self.inputs, write_output=False)
        out_snap = adapter.build_outcome_snapshot(
            target_session=TARGET_T,
            session_meta=valid_unpriced_meta,
            source_as_of='2026-10-19T16:05:00+09:00',
            inputs=self.inputs,
        )
        bar_1300 = next(b for b in out_snap['bars'] if b['ticker'] == '1300')
        self.assertIsNone(bar_1300['open'])
        self.assertIsNone(bar_1300['close'])
        self.assertEqual(bar_1300['halted'], 'TRUE')
        engine.save_outcome(out_snap)
        loaded_out = engine.load_outcome(TARGET_T)
        row_1300 = next(r for r in loaded_out['rows'] if r['ticker'] == '1300')
        self.assertTrue(row_1300['missing_outcome'])
        self.assertEqual(row_1300['tradability'], 'FALSE')

    # 11. IPO等による正当な履歴不足
    def test_11_legitimate_pre_ipo_insufficient_history(self):
        ipo_day = self.history_t[-25]  # Only 25 sessions of history
        candidates_with_ipo = self.candidates + [{
            'ticker': '9999',
            'exchange': 'XTKS',
            'currency': 'JPY',
            'security_type': 'ORDINARY_EQUITY',
            'listed_from': ipo_day,
        }]
        self.clock.return_value = aware('2026-10-18T20:00:00+09:00')
        ipo_csvs = {}
        for idx, s_day in enumerate(self.history_t):
            active_tickers = self.tickers + (['9999'] if s_day >= ipo_day else [])
            ipo_csvs[s_day] = make_csv_bytes(s_day, active_tickers, idx)

        ipo_bundle = adapter.build_bootstrap_bundle(
            bundle_id='boot_with_ipo_v1',
            session_csvs=ipo_csvs,
            source='SYNTHETIC_TEST_ONLY',
            data_kind='TEST_FIXTURE',
            inputs=self.inputs,
        )
        self.clock.return_value = MORNING_T
        snap = adapter.build_ranking_snapshot(
            target_session=TARGET_T,
            sessions=self.sessions_t,
            candidate_members=candidates_with_ipo,
            session_metadata=self.session_meta,
            source_as_of='2026-10-19T07:30:00+09:00',
            membership_as_of='2026-10-19T07:30:00+09:00',
            bootstrap_bundle_dir=ipo_bundle,
            inputs=self.inputs,
        )
        engine.save_ranking(snap)
        ranking = engine.load_ranking(TARGET_T)
        ipo_row = next(r for r in ranking['rows'] if r['ticker'] == '9999')
        self.assertFalse(ipo_row['eligible'])
        self.assertEqual(ipo_row['observed_history_n'], 25)
        self.assertIn('LESS_THAN_65_OBSERVED_HISTORY_SESSIONS', ipo_row['universe_reasons'])
        self.assertEqual(ranking['eligible_n'], 4)
        self.assertEqual(ranking['scorable_n'], 4)

    # 12. 取得対象母集団の取りこぼし
    def test_12_candidate_universe_batch_omission_rejected(self):
        # Add an active candidate 1399 that was never queried / omitted from CSVs
        candidates_missing_one = self.candidates + [{
            'ticker': '1399',
            'exchange': 'XTKS',
            'currency': 'JPY',
            'security_type': 'ORDINARY_EQUITY',
        }]
        with self.assertRaisesRegex(adapter.AdapterError, 'CANDIDATE_UNIVERSE_INCOMPLETE_UNQUERIED_OMISSION'):
            adapter.build_ranking_snapshot(
                target_session=TARGET_T,
                sessions=self.sessions_t,
                candidate_members=candidates_missing_one,
                session_metadata=self.session_meta,
                source_as_of='2026-10-19T07:30:00+09:00',
                membership_as_of='2026-10-19T07:30:00+09:00',
                bootstrap_bundle_dir=self.bundle_dir,
                inputs=self.inputs,
            )

    # 13. Bootstrapと日次CSVの重複・数値衝突
    def test_13_bootstrap_and_daily_csv_overlap_and_value_conflict(self):
        overlap_day = self.history_t[-1]
        # (a) Conflicting values for overlap_day between Bootstrap and Daily staging -> rejected
        self.clock.return_value = aware('2026-10-18T21:00:00+09:00')
        conflicting_csv = make_csv_bytes(
            overlap_day, self.tickers, 69,
            custom_rows={'1300': {'open': 2000, 'high': 2100, 'low': 1950, 'close': 2050, 'volume': 500000}},
        )
        self._stage_daily_csv(overlap_day, TARGET_T, conflicting_csv)
        self.clock.return_value = MORNING_T

        with self.assertRaisesRegex(adapter.AdapterError, 'BOOTSTRAP_DAILY_VALUE_CONFLICT'):
            adapter.build_ranking_snapshot(
                target_session=TARGET_T,
                sessions=self.sessions_t,
                candidate_members=self.candidates,
                session_metadata=self.session_meta,
                source_as_of='2026-10-19T07:30:00+09:00',
                membership_as_of='2026-10-19T07:30:00+09:00',
                bootstrap_bundle_dir=self.bundle_dir,
                inputs=self.inputs,
                write_output=False,
            )

        # (b) Identical CSV for overlap_day -> reconciled when allow_identical_overlap=True, rejected when False
        inputs2 = self.root / 'inputs_identical_overlap'
        self.clock.return_value = aware('2026-10-18T20:00:00+09:00')
        boot2 = adapter.build_bootstrap_bundle(
            bundle_id='boot_70d_v2',
            session_csvs={s_day: make_csv_bytes(s_day, self.tickers, idx)
                          for idx, s_day in enumerate(self.history_t)},
            source='SYNTHETIC_TEST_ONLY',
            data_kind='TEST_FIXTURE',
            inputs=inputs2,
        )
        identical_csv = make_csv_bytes(overlap_day, self.tickers, 69)
        pkg = input_staging.build(
            self._write_temp_csv('ident.csv', identical_csv),
            TARGET_T, overlap_day, 'SYNTHETIC_TEST_ONLY', fixture=True, inputs=inputs2,
        )
        input_staging.stage(pkg, inputs=inputs2)
        self.clock.return_value = MORNING_T

        with self.assertRaisesRegex(adapter.AdapterError, 'BOOTSTRAP_DAILY_DUPLICATE_SESSION_REJECTED'):
            adapter.build_ranking_snapshot(
                target_session=TARGET_T,
                sessions=self.sessions_t,
                candidate_members=self.candidates,
                session_metadata=self.session_meta,
                source_as_of='2026-10-19T07:30:00+09:00',
                membership_as_of='2026-10-19T07:30:00+09:00',
                bootstrap_bundle_dir=boot2,
                inputs=inputs2,
                allow_identical_overlap=False,
                write_output=False,
            )

        reconciled_snap = adapter.build_ranking_snapshot(
            target_session=TARGET_T,
            sessions=self.sessions_t,
            candidate_members=self.candidates,
            session_metadata=self.session_meta,
            source_as_of='2026-10-19T07:30:00+09:00',
            membership_as_of='2026-10-19T07:30:00+09:00',
            bootstrap_bundle_dir=boot2,
            inputs=inputs2,
            allow_identical_overlap=True,
            write_output=False,
        )
        self.assertEqual(len(reconciled_snap['bars']), 70 * 4)

    def _write_temp_csv(self, name, data):
        p = self.root / name
        p.write_bytes(data)
        return p

    # 14. SHA-256改ざん検知
    def test_14_sha256_tampering_detected_across_bootstrap_daily_and_metadata(self):
        rank_snap = adapter.build_ranking_snapshot(
            target_session=TARGET_T,
            sessions=self.sessions_t,
            candidate_members=self.candidates,
            session_metadata=self.session_meta,
            source_as_of='2026-10-19T07:30:00+09:00',
            membership_as_of='2026-10-19T07:30:00+09:00',
            bootstrap_bundle_dir=self.bundle_dir,
            inputs=self.inputs,
        )
        engine.save_ranking(rank_snap)
        audit_ok = adapter.audit_session_lineage(TARGET_T, inputs=self.inputs)
        self.assertEqual(audit_ok['status'], 'AUDIT_OK')

        # Tamper with one Bootstrap CSV on disk
        target_csv = self.bundle_dir / 'bars' / f'raw_ohlcv_{self.history_t[0]}.csv'
        original_bytes = target_csv.read_bytes()
        target_csv.chmod(0o644)
        target_csv.write_bytes(original_bytes.replace(b'1000,', b'1001,', 1))
        try:
            with self.assertRaisesRegex(adapter.AdapterError, 'CSV_HASH_MISMATCH'):
                adapter.validate_bootstrap_bundle(self.bundle_dir)
            with self.assertRaisesRegex(adapter.AdapterError, 'AUDIT_RAW_SOURCE_HASH_MISMATCH'):
                adapter.audit_session_lineage(TARGET_T, inputs=self.inputs)
        finally:
            target_csv.write_bytes(original_bytes)
            target_csv.chmod(0o444)

    # 15. RAW/TEST_FIXTUREレーン分離
    def test_15_raw_and_test_fixture_lane_separation(self):
        # Cannot build RAW bootstrap bundle with SYNTHETIC_TEST_ONLY
        with self.assertRaisesRegex(adapter.AdapterError, 'FIXTURE_CANNOT_BE_RAW'):
            adapter.build_bootstrap_bundle(
                bundle_id='bad_raw_bundle',
                session_csvs={self.history_t[0]: make_csv_bytes(self.history_t[0], self.tickers, 0)},
                source='SYNTHETIC_TEST_ONLY',
                data_kind='RAW',
                inputs=self.inputs,
            )

        # Cannot validate a TEST_FIXTURE bundle when expecting RAW
        with self.assertRaisesRegex(adapter.AdapterError, 'LANE_DATA_KIND_MISMATCH'):
            adapter.validate_bootstrap_bundle(self.bundle_dir, expected_data_kind='RAW')

        # Cannot use SYNTHETIC_PROVIDER in RAW lane
        with self.assertRaisesRegex(adapter.AdapterError, 'FIXTURE_PROVIDER_IN_RAW_LANE'):
            adapter.validate_provider_for_phase1(adapter.SYNTHETIC_PROVIDER, 'RAW')

    # 16. 同一session二重保存拒否
    def test_16_duplicate_session_snapshot_and_bundle_write_rejected(self):
        # Duplicate bootstrap bundle_id rejected
        with self.assertRaises(FileExistsError):
            adapter.build_bootstrap_bundle(
                bundle_id='boot_70d_v1',
                session_csvs={self.history_t[0]: make_csv_bytes(self.history_t[0], self.tickers, 0)},
                source='SYNTHETIC_TEST_ONLY',
                data_kind='TEST_FIXTURE',
                inputs=self.inputs,
            )

        # First Ranking snapshot write succeeds; second write to same target_session fails closed
        adapter.build_ranking_snapshot(
            target_session=TARGET_T,
            sessions=self.sessions_t,
            candidate_members=self.candidates,
            session_metadata=self.session_meta,
            source_as_of='2026-10-19T07:30:00+09:00',
            membership_as_of='2026-10-19T07:30:00+09:00',
            bootstrap_bundle_dir=self.bundle_dir,
            inputs=self.inputs,
        )
        snap_path = adapter.snapshot_output_path('RANKING', TARGET_T, inputs=self.inputs)
        before_bytes = snap_path.read_bytes()
        with self.assertRaises(FileExistsError):
            adapter.build_ranking_snapshot(
                target_session=TARGET_T,
                sessions=self.sessions_t,
                candidate_members=self.candidates,
                session_metadata=self.session_meta,
                source_as_of='2026-10-19T07:30:00+09:00',
                membership_as_of='2026-10-19T07:30:00+09:00',
                bootstrap_bundle_dir=self.bundle_dir,
                inputs=self.inputs,
            )
        self.assertEqual(snap_path.read_bytes(), before_bytes)

    # 17. 確定済みRanking/Outcome不変性
    def test_17_committed_ranking_and_outcome_immutability_and_swap_rejection(self):
        rank_snap = adapter.build_ranking_snapshot(
            target_session=TARGET_T,
            sessions=self.sessions_t,
            candidate_members=self.candidates,
            session_metadata=self.session_meta,
            source_as_of='2026-10-19T07:30:00+09:00',
            membership_as_of='2026-10-19T07:30:00+09:00',
            bootstrap_bundle_dir=self.bundle_dir,
            inputs=self.inputs,
        )
        engine.save_ranking(rank_snap)

        # Even with write_output=False, adapter refuses to build Ranking snapshot once Ranking artifact is committed
        with self.assertRaises(FileExistsError):
            adapter.build_ranking_snapshot(
                target_session=TARGET_T,
                sessions=self.sessions_t,
                candidate_members=self.candidates,
                session_metadata=self.session_meta,
                source_as_of='2026-10-19T07:30:00+09:00',
                membership_as_of='2026-10-19T07:30:00+09:00',
                bootstrap_bundle_dir=self.bundle_dir,
                inputs=self.inputs,
                write_output=False,
            )

        self.clock.return_value = EVENING_T
        self._stage_daily_csv(TARGET_T, TARGET_T1, make_csv_bytes(TARGET_T, self.tickers, 70))
        meta_t = make_session_meta(TARGET_T, retrieved_at='2026-10-19T18:30:00+09:00')

        # Tamper/swap the saved Ranking snapshot in inputs/snapshots/ -> Outcome generation rejects swap
        snap_path = adapter.snapshot_output_path('RANKING', TARGET_T, inputs=self.inputs)
        orig_snap_bytes = snap_path.read_bytes()
        swapped = json.loads(orig_snap_bytes)
        swapped['bars'][0]['close'] += 10.0
        snap_path.chmod(0o644)
        snap_path.write_bytes(input_staging.json_bytes(swapped))
        try:
            with self.assertRaisesRegex(adapter.AdapterError, 'SNAPSHOT_SWAPPED_OR_HASH_MISMATCH'):
                adapter.build_outcome_snapshot(
                    target_session=TARGET_T,
                    session_meta=meta_t,
                    source_as_of='2026-10-19T16:05:00+09:00',
                    inputs=self.inputs,
                )
        finally:
            snap_path.write_bytes(orig_snap_bytes)
            snap_path.chmod(0o444)

        out_snap = adapter.build_outcome_snapshot(
            target_session=TARGET_T,
            session_meta=meta_t,
            source_as_of='2026-10-19T16:05:00+09:00',
            inputs=self.inputs,
        )
        engine.save_outcome(out_snap)

        # Once Outcome artifact is committed, adapter refuses to regenerate Outcome snapshot
        with self.assertRaises(FileExistsError):
            adapter.build_outcome_snapshot(
                target_session=TARGET_T,
                session_meta=meta_t,
                source_as_of='2026-10-19T16:05:00+09:00',
                inputs=self.inputs,
                write_output=False,
            )

    # 18. 08:15 JST締切境界
    def test_18_ranking_0815_jst_cutoff_boundary_and_timestamp_separation(self):
        # 08:15:01 JST rejected
        self.clock.return_value = aware('2026-10-19T08:15:01+09:00')
        with self.assertRaisesRegex(adapter.AdapterError, 'RANKING_AFTER_FEATURE_CUTOFF_REJECTED'):
            adapter.build_ranking_snapshot(
                target_session=TARGET_T,
                sessions=self.sessions_t,
                candidate_members=self.candidates,
                session_metadata=self.session_meta,
                source_as_of='2026-10-19T08:15:00+09:00',
                membership_as_of='2026-10-19T08:15:00+09:00',
                bootstrap_bundle_dir=self.bundle_dir,
                inputs=self.inputs,
                write_output=False,
            )

        # Conflating package creation / observation timestamp with provider available_at rejected
        self.clock.return_value = aware('2026-10-19T08:15:00+09:00')
        conflated_meta = copy.deepcopy(self.session_meta)
        conflated_meta[self.history_t[-1]]['available_at_basis'] = 'PACKAGE_CREATED_AT'
        with self.assertRaisesRegex(adapter.AdapterError, 'INVALID_AVAILABLE_AT_BASIS_CONFLATION'):
            adapter.build_ranking_snapshot(
                target_session=TARGET_T,
                sessions=self.sessions_t,
                candidate_members=self.candidates,
                session_metadata=conflated_meta,
                source_as_of='2026-10-19T08:15:00+09:00',
                membership_as_of='2026-10-19T08:15:00+09:00',
                bootstrap_bundle_dir=self.bundle_dir,
                inputs=self.inputs,
                write_output=False,
            )

        # Missing explicit available_at rejected (never backdate-fabricated)
        missing_avail_meta = copy.deepcopy(self.session_meta)
        missing_avail_meta[self.history_t[-1]]['available_at'] = None
        with self.assertRaisesRegex(adapter.AdapterError, 'MISSING_EXPLICIT_AVAILABLE_AT'):
            adapter.build_ranking_snapshot(
                target_session=TARGET_T,
                sessions=self.sessions_t,
                candidate_members=self.candidates,
                session_metadata=missing_avail_meta,
                source_as_of='2026-10-19T08:15:00+09:00',
                membership_as_of='2026-10-19T08:15:00+09:00',
                bootstrap_bundle_dir=self.bundle_dir,
                inputs=self.inputs,
                write_output=False,
            )

        # Exact 08:15:00 JST boundary succeeds
        snap = adapter.build_ranking_snapshot(
            target_session=TARGET_T,
            sessions=self.sessions_t,
            candidate_members=self.candidates,
            session_metadata=self.session_meta,
            source_as_of='2026-10-19T08:15:00+09:00',
            membership_as_of='2026-10-19T08:15:00+09:00',
            bootstrap_bundle_dir=self.bundle_dir,
            inputs=self.inputs,
        )
        self.assertEqual(snap['source_as_of'], '2026-10-19T08:15:00+09:00')

    # 19. 15:30 JST Outcome境界
    def test_19_outcome_1530_jst_boundary(self):
        rank_snap = adapter.build_ranking_snapshot(
            target_session=TARGET_T,
            sessions=self.sessions_t,
            candidate_members=self.candidates,
            session_metadata=self.session_meta,
            source_as_of='2026-10-19T07:30:00+09:00',
            membership_as_of='2026-10-19T07:30:00+09:00',
            bootstrap_bundle_dir=self.bundle_dir,
            inputs=self.inputs,
        )
        engine.save_ranking(rank_snap)

        self.clock.return_value = aware('2026-10-19T15:30:00+09:00')
        self._stage_daily_csv(TARGET_T, TARGET_T1, make_csv_bytes(TARGET_T, self.tickers, 70))
        meta_1530 = {
            'source_session': TARGET_T,
            'available_at': '2026-10-19T15:30:00+09:00',
            'revision_as_of': '2026-10-19T15:30:00+09:00',
            'source_as_of': '2026-10-19T15:30:00+09:00',
            'retrieved_at': '2026-10-19T15:30:00+09:00',
        }

        # Before 15:30:00 JST (15:29:59) is rejected
        self.clock.return_value = aware('2026-10-19T15:29:59+09:00')
        with self.assertRaisesRegex(adapter.AdapterError, 'OUTCOME_BEFORE_SESSION_CLOSE'):
            adapter.build_outcome_snapshot(
                target_session=TARGET_T,
                session_meta=meta_1530,
                source_as_of='2026-10-19T15:30:00+09:00',
                inputs=self.inputs,
                write_output=False,
            )

        # At 15:30:00 JST exact boundary succeeds
        self.clock.return_value = aware('2026-10-19T15:30:00+09:00')
        out_snap = adapter.build_outcome_snapshot(
            target_session=TARGET_T,
            session_meta=meta_1530,
            source_as_of='2026-10-19T15:30:00+09:00',
            inputs=self.inputs,
        )
        engine.save_outcome(out_snap)
        self.assertEqual(engine.load_outcome(TARGET_T)['target_session'], TARGET_T)

    # 20. 既存Engineとの合成データE2E検証（500銘柄超の候補集合をAdapterが削らないことも検証）
    def test_20_e2e_with_engine_and_over_500_candidates_not_pretruncated(self):
        inputs_520 = self.root / 'inputs_520'
        ipo_day = self.history_t[-20]
        # 520 candidate members:
        # - 505 eligible ordinary equities (tickers 2000..2504)
        # - 5 ETFs (tickers 3000..3004)
        # - 5 low-price (< 500 JPY) ordinary equities (tickers 3100..3104)
        # - 5 recent IPOs (< 65 sessions) (tickers 3200..3204)
        candidates_520 = []
        for i in range(505):
            candidates_520.append({
                'ticker': f'{2000 + i}', 'exchange': 'XTKS',
                'currency': 'JPY', 'security_type': 'ORDINARY_EQUITY',
            })
        for i in range(5):
            candidates_520.append({
                'ticker': f'{3000 + i}', 'exchange': 'XTKS',
                'currency': 'JPY', 'security_type': 'ETF',
            })
        for i in range(5):
            candidates_520.append({
                'ticker': f'{3100 + i}', 'exchange': 'XTKS',
                'currency': 'JPY', 'security_type': 'ORDINARY_EQUITY',
            })
        for i in range(5):
            candidates_520.append({
                'ticker': f'{3200 + i}', 'exchange': 'XTKS',
                'currency': 'JPY', 'security_type': 'ORDINARY_EQUITY',
                'listed_from': ipo_day,
            })

        def build_520_csv(s_day, day_idx):
            lines = ['Code,Date,Open,High,Low,Close,Volume']
            for i in range(505):
                t = f'{2000 + i}'
                o = 1000 + (i % 200) * 5
                h = o + 20 + ((day_idx + i) % 15)
                low = o - 10
                c = o + 5
                v = 1_000_000 + (505 - i) * 2000  # Top 500 by turnover are 2000..2499
                lines.append(f'{t},{s_day},{o},{h},{low},{c},{v}')
            for i in range(5):
                t = f'{3000 + i}'
                lines.append(f'{t},{s_day},2000,2050,1980,2010,2000000')
            for i in range(5):
                t = f'{3100 + i}'
                lines.append(f'{t},{s_day},300,310,295,305,5000000')
            if s_day >= ipo_day:
                for i in range(5):
                    t = f'{3200 + i}'
                    lines.append(f'{t},{s_day},1500,1550,1480,1520,2000000')
            return ('\n'.join(lines) + '\n').encode('utf-8')

        self.clock.return_value = aware('2026-10-18T20:00:00+09:00')
        boot_520 = adapter.build_bootstrap_bundle(
            bundle_id='boot_520_v1',
            session_csvs={s_day: build_520_csv(s_day, idx) for idx, s_day in enumerate(self.history_t)},
            source='SYNTHETIC_TEST_ONLY',
            data_kind='TEST_FIXTURE',
            inputs=inputs_520,
        )

        provider_adapter = adapter.StagedSnapshotAdapter(
            sessions_by_target={TARGET_T: self.sessions_t},
            candidate_members=candidates_520,
            session_metadata=copy.deepcopy(self.session_meta),
            source_as_of_by_target={TARGET_T: '2026-10-19T07:30:00+09:00'},
            membership_as_of_by_target={TARGET_T: '2026-10-19T07:30:00+09:00'},
            outcome_source_as_of_by_target={TARGET_T: '2026-10-19T16:05:00+09:00'},
            bootstrap_bundle_dir=boot_520,
            inputs=inputs_520,
        )

        self.clock.return_value = MORNING_T
        rank_snap = provider_adapter.ranking_snapshot(TARGET_T, '08:15:00')
        # Adapter must pass all 520 candidates without pre-filtering to 500
        self.assertEqual(len(rank_snap['members']), 520)

        engine.save_ranking(rank_snap)
        ranking = engine.load_ranking(TARGET_T)
        self.assertEqual(len(ranking['rows']), 520)
        self.assertEqual(ranking['eligible_n'], 500)
        self.assertEqual(ranking['scorable_n'], 500)
        for scanner in specs.SCANNERS:
            self.assertEqual(len(ranking['selections'][scanner]['Top10']), 10)
            self.assertEqual(len(ranking['selections'][scanner]['Top5pct']), 25)

        # Stage TARGET_T outcome CSV and run E2E Outcome + Review
        self.clock.return_value = EVENING_T
        csv_t = build_520_csv(TARGET_T, 70)
        pkg = input_staging.build(
            self._write_temp_csv('day_t_520.csv', csv_t),
            TARGET_T1, TARGET_T, 'SYNTHETIC_TEST_ONLY', fixture=True, inputs=inputs_520,
        )
        input_staging.stage(pkg, inputs=inputs_520)
        provider_adapter.session_metadata[TARGET_T] = make_session_meta(
            TARGET_T, retrieved_at='2026-10-19T18:30:00+09:00')

        out_snap = provider_adapter.outcome_snapshot(TARGET_T)
        engine.save_outcome(out_snap)
        outcome = engine.load_outcome(TARGET_T)
        self.assertEqual(len(outcome['rows']), 500)
        self.assertTrue(outcome['daily_comparison']['paired']['Top10']['complete_pair'])
        self.assertTrue(outcome['daily_comparison']['paired']['Top5pct']['complete_pair'])

        audit_res = adapter.audit_session_lineage(TARGET_T, inputs=inputs_520)
        self.assertEqual(audit_res['status'], 'AUDIT_OK')
        self.assertTrue(audit_res['outcome_verified'])

        review_path = metrics.save_review('e2e_phase1_review')
        review = storage.read_artifact(review_path)
        self.assertEqual(review['forward_ranking_sessions'], 1)
        self.assertEqual(review['complete_paired_sessions'], 1)

    # ---------------- Phase 1.1 BLOCKER regression tests ----------------

    def _rank(self, inputs=None, bundle=None, **overrides):
        kwargs = dict(
            target_session=TARGET_T,
            sessions=self.sessions_t,
            candidate_members=self.candidates,
            session_metadata=self.session_meta,
            source_as_of='2026-10-19T07:30:00+09:00',
            membership_as_of='2026-10-19T07:30:00+09:00',
            bootstrap_bundle_dir=bundle or self.bundle_dir,
            inputs=inputs or self.inputs,
        )
        kwargs.update(overrides)
        return adapter.build_ranking_snapshot(**kwargs)

    def _fresh_bootstrap(self, inputs, bundle_id, at='2026-10-18T20:00:00+09:00'):
        prev = self.clock.return_value
        self.clock.return_value = aware(at)
        bundle = adapter.build_bootstrap_bundle(
            bundle_id=bundle_id,
            session_csvs={s: make_csv_bytes(s, self.tickers, i) for i, s in enumerate(self.history_t)},
            source='SYNTHETIC_TEST_ONLY', data_kind='TEST_FIXTURE', inputs=inputs,
        )
        self.clock.return_value = prev
        return bundle

    def _stage_at(self, inputs, source_session, stage_target, csv_bytes, built_at, staged_at):
        self.clock.return_value = aware(built_at)
        pkg = input_staging.build(
            self._write_temp_csv(f'tmp_{source_session}_{stage_target}_{id(inputs)}.csv', csv_bytes),
            stage_target, source_session, 'SYNTHETIC_TEST_ONLY', fixture=True, inputs=inputs,
        )
        self.clock.return_value = aware(staged_at)
        return input_staging.stage(pkg, inputs=inputs)

    def _evidence(self, inputs, name, payload):
        path = Path(inputs) / 'evidence' / 'fixtures' / name
        path.parent.mkdir(parents=True, exist_ok=True)
        data = json.dumps(payload, sort_keys=True).encode('utf-8')
        path.write_bytes(data)
        return f'evidence/fixtures/{name}', input_staging.digest(data)

    def _missing_record(self, inputs, ticker, s_day, reason='CONFIRMED_NO_TRADE', query_status=None):
        loc, sha = self._evidence(inputs, f'{ticker}_{s_day}_{reason}.json',
                                  {'ticker': ticker, 'session': s_day, 'observation': reason})
        return {
            'reason': reason,
            'query_status': query_status or adapter.MISSING_REASON_STATUS[reason],
            'observed_at': f'{s_day}T15:40:00+09:00',
            'evidence_locator': loc,
            'evidence_sha256': sha,
        }

    # 21. BLOCKER 1: 実際の生成・検証時刻とRanking cutoffの因果関係
    def test_21_blocker1_package_generation_and_validation_time_causality(self):
        overlap = self.history_t[-1]
        identical = make_csv_bytes(overlap, self.tickers, 69)

        # (a) Package created AND validated at 08:16 on T; metadata claims retrieval 07:30 -> 08:00 Ranking rejected.
        self._stage_at(self.inputs, overlap, TARGET_T, identical,
                       '2026-10-19T08:16:00+09:00', '2026-10-19T08:16:00+09:00')
        self.clock.return_value = MORNING_T
        lying_meta = copy.deepcopy(self.session_meta)
        lying_meta[overlap]['retrieved_at'] = '2026-10-19T07:30:00+09:00'
        for meta in (lying_meta, self.session_meta):
            with self.assertRaisesRegex(adapter.AdapterError, 'DAILY_PACKAGE_CREATED_AFTER_RANKING_LIMIT'):
                self._rank(session_metadata=meta)
        self.assertFalse(adapter.snapshot_output_path('RANKING', TARGET_T, inputs=self.inputs).exists())
        self.assertFalse((self.inputs / 'metadata').exists())

        # (b) Created 08:10 but Linux validation completed 08:16 -> Ranking at 08:14 rejected.
        inputs_b = self.root / 'inputs_b1_validated_late'
        boot_b = self._fresh_bootstrap(inputs_b, 'boot_b1')
        self._stage_at(inputs_b, overlap, TARGET_T, identical,
                       '2026-10-19T08:10:00+09:00', '2026-10-19T08:16:00+09:00')
        self.clock.return_value = aware('2026-10-19T08:14:00+09:00')
        with self.assertRaisesRegex(adapter.AdapterError, 'DAILY_PACKAGE_VALIDATED_AFTER_RANKING_LIMIT'):
            self._rank(inputs=inputs_b, bundle=boot_b)

        # (c) Package created 18:30 the previous evening but metadata claims retrieval after creation -> contradiction.
        inputs_c = self.root / 'inputs_b1_meta_conflict'
        boot_c = self._fresh_bootstrap(inputs_c, 'boot_b1c')
        self._stage_at(inputs_c, overlap, TARGET_T, identical,
                       '2026-10-18T18:30:00+09:00', '2026-10-18T18:31:00+09:00')
        self.clock.return_value = MORNING_T
        after_meta = copy.deepcopy(self.session_meta)
        after_meta[overlap]['retrieved_at'] = '2026-10-18T19:00:00+09:00'
        with self.assertRaisesRegex(adapter.AdapterError, 'SESSION_METADATA_RETRIEVED_AT_AFTER_PACKAGE_CREATION'):
            self._rank(inputs=inputs_c, bundle=boot_c, session_metadata=after_meta, write_output=False)
        # honest metadata (retrieved before package creation) is accepted
        honest_meta = copy.deepcopy(self.session_meta)
        honest_meta[overlap]['retrieved_at'] = '2026-10-18T18:00:00+09:00'
        snap = self._rank(inputs=inputs_c, bundle=boot_c, session_metadata=honest_meta, write_output=False)
        self.assertIn(f'daily:{overlap}', {s['source_id'] for s in snap['sources']})

        # (d) Bootstrap bundle actually created at 08:16 on T -> 08:00 Ranking rejected.
        inputs_d = self.root / 'inputs_b1_boot_late'
        boot_d = self._fresh_bootstrap(inputs_d, 'boot_b1d', at='2026-10-19T08:16:00+09:00')
        self.clock.return_value = MORNING_T
        with self.assertRaisesRegex(adapter.AdapterError, 'BOOTSTRAP_CREATED_AFTER_RANKING_LIMIT'):
            self._rank(inputs=inputs_d, bundle=boot_d, write_output=False)

        # (e) session_metadata retrieval claim contradicting the recorded Bootstrap retrieval time.
        conflict_meta = copy.deepcopy(self.session_meta)
        conflict_meta[self.history_t[0]]['retrieved_at'] = '2026-10-18T19:00:00+09:00'
        with self.assertRaisesRegex(adapter.AdapterError, 'SESSION_METADATA_RETRIEVED_AT_CONFLICTS_WITH_BOOTSTRAP'):
            self._rank(session_metadata=conflict_meta, inputs=self.root / 'inputs_b1e', write_output=False,
                       bundle=self._fresh_bootstrap(self.root / 'inputs_b1e', 'boot_b1e'))

        # (f) Bootstrap session retrieved before that session's close (unfinalized bar) rejected.
        inputs_f = self.root / 'inputs_b1_boot_preclose'
        last = self.history_t[-1]
        self.clock.return_value = aware(f'{last}T15:00:00+09:00')
        boot_f = adapter.build_bootstrap_bundle(
            bundle_id='boot_b1f',
            session_csvs={s: make_csv_bytes(s, self.tickers, i) for i, s in enumerate(self.history_t)},
            source='SYNTHETIC_TEST_ONLY', data_kind='TEST_FIXTURE', inputs=inputs_f,
        )
        self.clock.return_value = MORNING_T
        with self.assertRaisesRegex(adapter.AdapterError, 'BOOTSTRAP_RETRIEVED_BEFORE_SESSION_CLOSE'):
            self._rank(inputs=inputs_f, bundle=boot_f, write_output=False)

    # 21b. BLOCKER 1 (Outcome): 大引け前に作成されたPackageは使用しない
    def test_21b_blocker1_outcome_package_created_before_close_rejected(self):
        engine.save_ranking(self._rank())
        self._stage_at(self.inputs, TARGET_T, TARGET_T1, make_csv_bytes(TARGET_T, self.tickers, 70),
                       '2026-10-19T15:00:00+09:00', '2026-10-19T15:01:00+09:00')
        self.clock.return_value = EVENING_T
        meta_t = make_session_meta(TARGET_T, retrieved_at='2026-10-19T18:30:00+09:00')
        with self.assertRaisesRegex(adapter.AdapterError, 'DAILY_PACKAGE_CREATED_BEFORE_SESSION_CLOSE'):
            adapter.build_outcome_snapshot(
                target_session=TARGET_T, session_meta=meta_t,
                source_as_of='2026-10-19T16:05:00+09:00', inputs=self.inputs, write_output=False)

    # 21c. Snapshot保存直前の08:15 cutoff再検査
    def test_21c_cutoff_rechecked_immediately_before_snapshot_write(self):
        late = aware('2026-10-19T08:15:01+09:00')
        calls = {'n': 0}

        def clock():
            calls['n'] += 1
            return MORNING_T if calls['n'] <= 2 else late

        self.clock.side_effect = clock
        with self.assertRaisesRegex(adapter.AdapterError, 'RANKING_SNAPSHOT_WRITE_CROSSED_CUTOFF'):
            self._rank()
        self.clock.side_effect = None
        self.assertFalse(adapter.snapshot_output_path('RANKING', TARGET_T, inputs=self.inputs).exists())

    # 22. BLOCKER 2: 銘柄コードだけの欠損登録では母集団取得漏れを正常化できない
    def test_22_blocker2_code_only_missing_list_cannot_normalize_unfetched_member(self):
        members = self.candidates + [{'ticker': '1399', 'exchange': 'XTKS', 'currency': 'JPY',
                                      'security_type': 'ORDINARY_EQUITY'}]
        # (a) Code-only list across all 70 sessions is rejected.
        code_only = copy.deepcopy(self.session_meta)
        for s_day in self.history_t:
            code_only[s_day]['documented_missing_tickers'] = ['1399']
        with self.assertRaisesRegex(adapter.AdapterError, 'DOCUMENTED_MISSING_EVIDENCE_RECORD_REQUIRED'):
            self._rank(candidate_members=members, session_metadata=code_only, write_output=False)
        # Also a dict with a bare marker is rejected.
        bare = copy.deepcopy(self.session_meta)
        for s_day in self.history_t:
            bare[s_day]['documented_missing_tickers'] = {'1399': True}
        with self.assertRaisesRegex(adapter.AdapterError, 'DOCUMENTED_MISSING_EVIDENCE_RECORD_REQUIRED'):
            self._rank(candidate_members=members, session_metadata=bare, write_output=False)

        first = self.history_t[0]

        def with_record(record):
            meta = copy.deepcopy(self.session_meta)
            for s_day in self.history_t:
                meta[s_day]['documented_missing_tickers'] = {
                    '1399': self._missing_record(self.inputs, '1399', s_day)}
            meta[first]['documented_missing_tickers'] = {'1399': record}
            return meta

        # (b) Fetch failures / not-queried / unknown statuses are never normal missing.
        for status in ('RSS_TIMEOUT', 'FETCH_ERROR', 'NOT_QUERIED', 'SOMETHING_UNKNOWN', None):
            rec = self._missing_record(self.inputs, '1399', first)
            rec['query_status'] = status
            with self.assertRaisesRegex(adapter.AdapterError, 'MISSING_QUERY_STATUS_NOT_CONFIRMED'):
                self._rank(candidate_members=members, session_metadata=with_record(rec), write_output=False)

        # (c) Missing reason/observed_at/evidence fields rejected.
        for drop in ('reason', 'observed_at', 'evidence_locator', 'evidence_sha256'):
            rec = self._missing_record(self.inputs, '1399', first)
            rec.pop(drop)
            with self.assertRaisesRegex(adapter.AdapterError, 'DOCUMENTED_MISSING_FIELDS_MISMATCH'):
                self._rank(candidate_members=members, session_metadata=with_record(rec), write_output=False)

        # (d) Evidence that does not exist or does not match its hash rejected.
        rec = self._missing_record(self.inputs, '1399', first)
        rec['evidence_sha256'] = '0' * 64
        with self.assertRaisesRegex(adapter.AdapterError, 'MISSING_EVIDENCE_HASH_MISMATCH'):
            self._rank(candidate_members=members, session_metadata=with_record(rec), write_output=False)
        rec = self._missing_record(self.inputs, '1399', first)
        rec['evidence_locator'] = 'evidence/fixtures/does_not_exist.json'
        with self.assertRaisesRegex(adapter.AdapterError, 'MISSING_EVIDENCE_FILE_MISSING'):
            self._rank(candidate_members=members, session_metadata=with_record(rec), write_output=False)

        # (e) Reason / lifecycle / status consistency is enforced.
        rec = self._missing_record(self.inputs, '1399', first, reason='PRE_LISTING')
        with self.assertRaisesRegex(adapter.AdapterError, 'MISSING_REASON_CONTRADICTS_LIFECYCLE'):
            self._rank(candidate_members=members, session_metadata=with_record(rec), write_output=False)
        rec = self._missing_record(self.inputs, '1399', first, reason='CONFIRMED_HALTED',
                                   query_status='CONFIRMED_NO_TRADE')
        with self.assertRaisesRegex(adapter.AdapterError, 'MISSING_QUERY_STATUS_REASON_MISMATCH'):
            self._rank(candidate_members=members, session_metadata=with_record(rec), write_output=False)
        rec = self._missing_record(self.inputs, '1399', first)
        rec['observed_at'] = f'{first}T15:00:00+09:00'
        with self.assertRaisesRegex(adapter.AdapterError, 'MISSING_OBSERVED_BEFORE_SESSION_CLOSE'):
            self._rank(candidate_members=members, session_metadata=with_record(rec), write_output=False)
        rec['observed_at'] = f'{first}T16:06:00+09:00'
        with self.assertRaisesRegex(adapter.AdapterError, 'MISSING_OBSERVED_AT_AFTER_SOURCE_AS_OF'):
            self._rank(candidate_members=members, session_metadata=with_record(rec), write_output=False)

        # (f) RSS fetch error recorded anywhere still blocks the whole universe.
        err_meta = with_record(self._missing_record(self.inputs, '1399', first))
        err_meta[first]['fetch_errors'] = {'1300': 'RSS_TIMEOUT'}
        with self.assertRaisesRegex(adapter.AdapterError, 'CANDIDATE_UNIVERSE_INCOMPLETE_RSS_FETCH_ERROR'):
            self._rank(candidate_members=members, session_metadata=err_meta, write_output=False)

        # (g) Fully evidenced confirmed status keeps the existing per-ticker Engine SKIP (not a normal row).
        ok_meta = with_record(self._missing_record(self.inputs, '1399', first))
        snap = self._rank(candidate_members=members, session_metadata=ok_meta)
        self.assertFalse(any(b['ticker'] == '1399' for b in snap['bars']))
        engine.save_ranking(snap)
        ranking = engine.load_ranking(TARGET_T)
        row = next(r for r in ranking['rows'] if r['ticker'] == '1399')
        self.assertFalse(row['eligible'])
        self.assertIn('LESS_THAN_65_OBSERVED_HISTORY_SESSIONS', row['universe_reasons'])
        self.assertEqual(ranking['eligible_tickers'], self.tickers)
        self.assertEqual(adapter.audit_session_lineage(TARGET_T, inputs=self.inputs)['status'], 'AUDIT_OK')
        # Evidence tampering after commit fails the audit.
        ev = self.inputs / ok_meta[first]['documented_missing_tickers']['1399']['evidence_locator']
        ev.write_bytes(ev.read_bytes() + b' ')
        with self.assertRaisesRegex(adapter.AdapterError, 'MISSING_EVIDENCE_HASH_MISMATCH'):
            adapter.audit_session_lineage(TARGET_T, inputs=self.inputs)

    def _metadata_path(self, inputs, name, target=TARGET_T):
        return Path(inputs) / 'metadata' / 'fixtures' / target / name

    # 23. BLOCKER 3: Calendar / Membership / session_metadataの不変保存と監査
    def test_23_blocker3_metadata_immutable_files_audited(self):
        snap = self._rank()
        engine.save_ranking(snap)
        sources = {s['source_id']: s for s in snap['sources']}
        names = {'calendar.json': f'calendar:{TARGET_T}', 'membership.json': f'membership:{TARGET_T}',
                 'ranking_session_metadata.json': f'session-metadata:{TARGET_T}'}
        for fname, sid in names.items():
            path = self._metadata_path(self.inputs, fname)
            self.assertTrue(path.is_file())
            self.assertEqual(sources[sid]['locator'], f'metadata/fixtures/{TARGET_T}/{fname}')
            self.assertEqual(sources[sid]['sha256'], input_staging.digest(path.read_bytes()))
            self.assertEqual(path.stat().st_mode & 0o777, 0o444)
        membership_doc = json.loads(self._metadata_path(self.inputs, 'membership.json').read_bytes())
        self.assertEqual(membership_doc['members'], self.candidates)
        self.assertEqual(adapter.audit_session_lineage(TARGET_T, inputs=self.inputs)['status'], 'AUDIT_OK')

        for fname in names:
            path = self._metadata_path(self.inputs, fname)
            original = path.read_bytes()
            # deletion
            path.unlink()
            try:
                with self.assertRaisesRegex(adapter.AdapterError, 'AUDIT_SOURCE_FILE_MISSING'):
                    adapter.audit_session_lineage(TARGET_T, inputs=self.inputs)
            finally:
                path.write_bytes(original)
            # tampering
            path.write_bytes(original.replace(b'"target_session"', b'"target_session" ', 1))
            try:
                with self.assertRaisesRegex(adapter.AdapterError, 'AUDIT_METADATA_SOURCE_HASH_MISMATCH'):
                    adapter.audit_session_lineage(TARGET_T, inputs=self.inputs)
            finally:
                path.write_bytes(original)
                path.chmod(0o444)
            self.assertEqual(adapter.audit_session_lineage(TARGET_T, inputs=self.inputs)['status'], 'AUDIT_OK')

        # Create-only: differing bytes cannot replace an existing metadata file.
        mpath = self._metadata_path(self.inputs, 'membership.json')
        with self.assertRaises(FileExistsError):
            adapter._write_metadata_create_only(mpath, b'{"x": 1}\n')
        self.assertEqual(input_staging.digest(mpath.read_bytes()), sources[f'membership:{TARGET_T}']['sha256'])

    # 23b. BLOCKER 3: ファイルhashは一致するがSnapshotへの転記内容が異なる場合
    def test_23b_blocker3_metadata_content_vs_snapshot_mismatch_detected(self):
        snap = self._rank()
        mpath = self._metadata_path(self.inputs, 'membership.json')
        doc = json.loads(mpath.read_bytes())
        doc['membership_status'] = 'TAMPERED_STATUS'
        new_bytes = input_staging.json_bytes(doc)
        mpath.chmod(0o644)
        mpath.write_bytes(new_bytes)
        forged = copy.deepcopy(snap)
        for s in forged['sources']:
            if s['source_id'] == f'membership:{TARGET_T}':
                s['sha256'] = input_staging.digest(new_bytes)
        spath = adapter.snapshot_output_path('RANKING', TARGET_T, inputs=self.inputs)
        spath.chmod(0o644)
        spath.write_bytes(input_staging.json_bytes(forged))
        engine.save_ranking(forged)
        with self.assertRaisesRegex(adapter.AdapterError, 'AUDIT_RAW_TO_SNAPSHOT_MISMATCH'):
            adapter.audit_session_lineage(TARGET_T, inputs=self.inputs)

    # 24. BLOCKER 4: Rawを変えずSnapshotのCloseだけ1005→1006に変更しても監査で検出
    def test_24_blocker4_snapshot_close_forgery_detected_by_raw_reproduction(self):
        snap = self._rank()
        forged = copy.deepcopy(snap)
        target_bar = next(b for b in forged['bars']
                          if b['ticker'] == '1300' and b['session_date'] == self.history_t[0])
        self.assertEqual(target_bar['close'], 1005.0)
        target_bar['close'] = 1006.0
        spath = adapter.snapshot_output_path('RANKING', TARGET_T, inputs=self.inputs)
        spath.chmod(0o644)
        spath.write_bytes(input_staging.json_bytes(forged))
        spath.chmod(0o444)
        engine.save_ranking(forged)  # artifact input_hash now consistent with the forged snapshot file
        self.assertEqual(engine.load_ranking(TARGET_T)['input_snapshot'], forged)
        with self.assertRaisesRegex(adapter.AdapterError, 'AUDIT_RAW_TO_SNAPSHOT_MISMATCH'):
            adapter.audit_session_lineage(TARGET_T, inputs=self.inputs)

    # 24b. BLOCKER 4: 確定Snapshotの存在必須、Outcome側の再現性
    def test_24b_blocker4_snapshot_required_and_outcome_reproduction(self):
        engine.save_ranking(self._rank())
        spath = adapter.snapshot_output_path('RANKING', TARGET_T, inputs=self.inputs)
        original = spath.read_bytes()
        spath.unlink()
        with self.assertRaisesRegex(adapter.AdapterError, 'AUDIT_RANKING_SNAPSHOT_MISSING'):
            adapter.audit_session_lineage(TARGET_T, inputs=self.inputs)
        spath.write_bytes(original)
        spath.chmod(0o444)

        self.clock.return_value = EVENING_T
        self._stage_daily_csv(TARGET_T, TARGET_T1, make_csv_bytes(TARGET_T, self.tickers, 70))
        out = adapter.build_outcome_snapshot(
            target_session=TARGET_T,
            session_meta=make_session_meta(TARGET_T, retrieved_at='2026-10-19T18:30:00+09:00'),
            source_as_of='2026-10-19T16:05:00+09:00', inputs=self.inputs)
        self.assertTrue(self._metadata_path(self.inputs, 'outcome_session_metadata.json').is_file())
        forged = copy.deepcopy(out)
        forged['bars'][0]['close'] += 1.0
        opath = adapter.snapshot_output_path('OUTCOME', TARGET_T, inputs=self.inputs)
        opath.chmod(0o644)
        opath.write_bytes(input_staging.json_bytes(forged))
        engine.save_outcome(forged)
        with self.assertRaisesRegex(adapter.AdapterError, 'AUDIT_OUTCOME_RAW_TO_SNAPSHOT_MISMATCH'):
            adapter.audit_session_lineage(TARGET_T, inputs=self.inputs)

    def test_25_validation_receipt_pinned_and_later_arrivals_excluded_from_audit(self):
        overlap = self.history_t[-1]
        package, _ = self._stage_at(
            self.inputs, overlap, TARGET_T, make_csv_bytes(overlap, self.tickers, 69),
            '2026-10-18T21:00:00+09:00', '2026-10-18T21:01:00+09:00')
        self.clock.return_value = MORNING_T
        snap = self._rank()
        receipt_path = package / 'validation.json'
        original = receipt_path.read_bytes()
        source = next(s for s in snap['sources'] if s['source_id'] == f'daily-validation:{overlap}')
        self.assertEqual(source['sha256'], input_staging.digest(original))
        self.assertEqual(source['retrieved_at'], '2026-10-18T21:01:00+09:00')
        engine.save_ranking(snap)
        receipt = json.loads(original)
        receipt['validated_at_jst'] = '2026-10-18T21:02:00+09:00'
        receipt['validated_at_utc'] = '2026-10-18T12:02:00Z'
        receipt_path.chmod(0o644)
        receipt_path.write_bytes(input_staging.json_bytes(receipt))
        with self.assertRaisesRegex(adapter.AdapterError, 'AUDIT_RAW_SOURCE_HASH_MISMATCH'):
            adapter.audit_session_lineage(TARGET_T, inputs=self.inputs)
        receipt_path.write_bytes(original)
        receipt_path.chmod(0o444)

        # Subsequent packages are not input to the already committed morning Ranking.
        self.clock.return_value = EVENING_T
        later, _ = self._stage_daily_csv(TARGET_T, TARGET_T1, make_csv_bytes(TARGET_T, self.tickers, 70))
        later_csv = later / f'raw_ohlcv_{TARGET_T}.csv'
        later_csv.chmod(0o644)
        later_csv.write_bytes(b'corrupt later input\n')
        before = {p: p.read_bytes() for p in self.root.rglob('*') if p.is_file()}
        self.assertEqual(adapter.audit_session_lineage(TARGET_T, inputs=self.inputs)['status'], 'AUDIT_OK')
        after = {p: p.read_bytes() for p in self.root.rglob('*') if p.is_file()}
        self.assertEqual(before, after)

    def test_26_outcome_requires_both_saved_snapshots_and_audits_metadata(self):
        engine.save_ranking(self._rank())
        ranking_path = adapter.snapshot_output_path('RANKING', TARGET_T, inputs=self.inputs)
        original_ranking = ranking_path.read_bytes()
        ranking_path.unlink()
        self.clock.return_value = EVENING_T
        meta = make_session_meta(TARGET_T, retrieved_at=EVENING_T.isoformat())
        with self.assertRaisesRegex(adapter.AdapterError, 'RANKING_SNAPSHOT_MISSING'):
            adapter.build_outcome_snapshot(TARGET_T, meta, f'{TARGET_T}T16:05:00+09:00', inputs=self.inputs)
        ranking_path.write_bytes(original_ranking)
        ranking_path.chmod(0o444)
        self._stage_daily_csv(TARGET_T, TARGET_T1, make_csv_bytes(TARGET_T, self.tickers, 70))
        outcome = adapter.build_outcome_snapshot(
            TARGET_T, meta, f'{TARGET_T}T16:05:00+09:00', inputs=self.inputs)
        self.assertEqual(outcome['provider'], engine.load_ranking(TARGET_T)['input_snapshot']['provider'])
        self.assertNotEqual(outcome['sources'], engine.load_ranking(TARGET_T)['input_snapshot']['sources'])
        engine.save_outcome(outcome)
        opath = adapter.snapshot_output_path('OUTCOME', TARGET_T, inputs=self.inputs)
        original_outcome = opath.read_bytes()
        opath.unlink()
        with self.assertRaisesRegex(adapter.AdapterError, 'AUDIT_OUTCOME_SNAPSHOT_MISSING'):
            adapter.audit_session_lineage(TARGET_T, inputs=self.inputs)
        opath.write_bytes(original_outcome)
        opath.chmod(0o444)
        mpath = self._metadata_path(self.inputs, 'outcome_session_metadata.json')
        original_meta = mpath.read_bytes()
        mpath.chmod(0o644)
        mpath.write_bytes(original_meta + b' ')
        with self.assertRaisesRegex(adapter.AdapterError, 'AUDIT_METADATA_SOURCE_HASH_MISMATCH'):
            adapter.audit_session_lineage(TARGET_T, inputs=self.inputs)
        mpath.write_bytes(original_meta)
        mpath.chmod(0o444)
        self.assertTrue(adapter.audit_session_lineage(TARGET_T, inputs=self.inputs)['outcome_verified'])

    def test_27_inputs_replaced_during_build_cannot_publish_snapshot(self):
        writer = adapter._write_metadata_create_only
        changed = False

        def replace_inputs(path, data):
            nonlocal changed
            result = writer(path, data)
            if not changed:
                changed = True
                csv_path = self.bundle_dir / 'bars' / f'raw_ohlcv_{self.history_t[0]}.csv'
                new_bytes = csv_path.read_bytes().replace(b',1005,', b',1006,', 1)
                csv_path.chmod(0o644)
                csv_path.write_bytes(new_bytes)
                manifest_path = self.bundle_dir / 'bundle_manifest.json'
                manifest = json.loads(manifest_path.read_bytes())
                manifest['sessions'][0]['csv_sha256'] = input_staging.digest(new_bytes)
                manifest_path.chmod(0o644)
                manifest_path.write_bytes(input_staging.json_bytes(manifest))
            return result

        with patch.object(adapter, '_write_metadata_create_only', side_effect=replace_inputs):
            with self.assertRaisesRegex(adapter.AdapterError, 'RAW_TO_SNAPSHOT_REPRODUCTION_MISMATCH'):
                self._rank()
        self.assertTrue(changed)
        self.assertFalse(adapter.snapshot_output_path('RANKING', TARGET_T, inputs=self.inputs).exists())
        self.assertFalse(storage.artifact_path('rankings', TARGET_T).exists())

    def test_28_preview_sources_are_real_and_metadata_cannot_be_replaced(self):
        preview = self._rank(write_output=False)
        self.assertFalse(adapter.snapshot_output_path('RANKING', TARGET_T, inputs=self.inputs).exists())
        for source in preview['sources']:
            path = self.inputs / source['locator']
            self.assertTrue(path.is_file())
            self.assertEqual(input_staging.digest(path.read_bytes()), source['sha256'])
        mpath = self._metadata_path(self.inputs, 'membership.json')
        original = mpath.read_bytes()
        with self.assertRaises(FileExistsError):
            self._rank(write_output=False, membership_status='REPLACED')
        self.assertEqual(mpath.read_bytes(), original)
        self.assertEqual(self._rank(), preview)


if __name__ == '__main__':
    unittest.main()
