"""Invented fixtures in temporary directories; never fetch or modify real stores."""
import copy
from contextlib import redirect_stdout
import hashlib
import io
import json
import math
import os
from pathlib import Path
import socket
import tempfile
import unittest
from unittest.mock import patch

from scripts import audit_forward_health_readonly as audit
from test_daily_storage import example_record


def forecast():
    value = example_record()
    value.pop('raw_probabilities')
    value.pop('percent_probabilities')
    value.pop('predicted_class')
    value.pop('confidence')
    value['probabilities'] = dict(UP=.6, FLAT=.3, DOWN=.1)
    value['baseline_snapshot'] = {k: dict(UP=1/3, FLAT=1/3, DOWN=1/3) for k in audit.BASELINES}
    return value


def outcome(f=None, label='UP'):
    f = f or forecast()
    return dict(schema_version='audit-observed-outcome-v1',
                **{k: f[k] for k in ('forecast_id', 'ticker', 'target_session', 'threshold_version')},
                actual_class=label, observed_at=f['target_session'] + 'T15:30:00+09:00')


def ranking_pair():
    ranking = dict(schema_version='audit-ranking-v1', target_session='2026-10-14',
                   ranking_id='synthetic', universe_id='synthetic-universe',
                   frozen_at='2026-10-14T08:14:59.999999+09:00',
                   rows=[dict(ticker=str(i), score=s) for i, s in enumerate([1, 2, 2, 4])])
    observed = dict(schema_version='audit-ranking-outcome-v1',
                    **{k: ranking[k] for k in ('target_session', 'ranking_id', 'universe_id')},
                    observed_at='2026-10-14T15:30:00+09:00', return_basis='SESSION_OPEN_TO_CLOSE',
                    rows=[dict(ticker=str(i), realized_return=r)
                          for i, r in enumerate([.01, .02, .02, .04])])
    return ranking, observed


class CalculationTests(unittest.TestCase):
    def test_three_classes_brier_sum_not_divided_and_log_loss(self):
        f = forecast()
        for label in audit.CLASSES:
            with self.subTest(label=label):
                result = audit.evaluate_core6([f], [outcome(f, label)])
                expected = sum((f['probabilities'][c] - (c == label)) ** 2 for c in audit.CLASSES)
                self.assertAlmostEqual(result['brier']['value'], expected)
                self.assertAlmostEqual(result['log_loss']['value'], -math.log(f['probabilities'][label]))
                self.assertEqual(result['joined_outcome_count'], 1)

    def test_baseline_paired_differences(self):
        result = audit.evaluate_core6([forecast()], [outcome()])
        for values in result['baseline_comparison'].values():
            self.assertEqual(values['paired_count'], 1)
            self.assertAlmostEqual(values['brier_delta']['value'], .26 - 2/3)
            self.assertAlmostEqual(values['log_loss_delta']['value'], -math.log(.6) - math.log(3))

    def test_absent_outcome_does_not_become_zero_accuracy(self):
        result = audit.evaluate_core6([forecast()], [])
        self.assertEqual(result['joined_outcome_count'], 0)
        self.assertEqual(result['brier']['status'], 'NOT_MEASURABLE')
        self.assertIsNone(result['brier']['value'])
        self.assertEqual(result['baseline_available_count'], 1)

    def test_absent_baseline_does_not_block_model_score(self):
        f = forecast()
        del f['baseline_snapshot']
        result = audit.evaluate_core6([f], [outcome(f)])
        self.assertEqual(result['brier']['status'], 'MEASURABLE')
        self.assertEqual(result['baseline_comparison']['base_rate']['paired_count'], 0)

    def test_baseline_delta_uses_only_identical_paired_subset(self):
        a, b = forecast(), forecast()
        b.update(ticker='7203', target='7203', forecast_id='another_fixture')
        b['probabilities'] = dict(UP=1, FLAT=0, DOWN=0)
        del b['baseline_snapshot']
        result = audit.evaluate_core6([a, b], [outcome(a), outcome(b)])
        self.assertAlmostEqual(result['brier']['value'], .13)
        self.assertAlmostEqual(result['baseline_comparison']['base_rate']['brier_delta']['value'], .26 - 2/3)
        self.assertEqual(result['baseline_comparison']['base_rate']['paired_count'], 1)

    def test_synthetic_scores_agree_with_existing_engine_scorer(self):
        from engine import minimal_trial as core
        f = forecast()
        legacy = dict(status='ENGINE_TEST_ONLY', most_likely_class='UP',
                      **{k: f[k] for k in ('forecast_id', 'ticker', 'target_session')},
                      **{c: f['probabilities'][c] * 100 for c in audit.CLASSES})
        for label in audit.CLASSES:
            o = outcome(f, label)
            scored = core.score(legacy, dict(o, status='ENGINE_TEST_ONLY'),
                                {k: dict(probabilities=p) for k, p in f['baseline_snapshot'].items()})
            result = audit.evaluate_core6([f], [o])
            self.assertAlmostEqual(result['brier']['value'], scored['brier'])
            self.assertAlmostEqual(result['log_loss']['value'], scored['log_loss'])

    def test_invalid_probability_and_label(self):
        for p in (dict(UP=.6, FLAT=.4, DOWN=.1), dict(UP=-.1, FLAT=.3, DOWN=.8),
                  dict(UP=True, FLAT=0, DOWN=0), dict(UP=float('nan'), FLAT=.3, DOWN=.7),
                  dict(UP=float('inf'), FLAT=.3, DOWN=.7), dict(UP=1, FLAT=0),
                  dict(UP=.6, FLAT=.3, DOWN=.1000000001)):
            f = forecast()
            f['probabilities'] = p
            with self.subTest(p=p), self.assertRaises(ValueError):
                audit.evaluate_core6([f], [])
        with self.assertRaises(ValueError):
            audit.evaluate_core6([forecast()], [outcome(label='OTHER')])

    def test_zero_probability_never_clipped_or_dropped(self):
        f = forecast()
        f['probabilities'] = dict(UP=0, FLAT=.5, DOWN=.5)
        result = audit.evaluate_core6([f], [outcome(f)])
        self.assertEqual(result['brier']['value'], 1.5)
        self.assertIsNone(result['log_loss']['value'])
        self.assertEqual(result['log_loss']['reason'], 'ZERO_PROBABILITY_NO_CLIPPING')

    def test_cutoffs_exclusive_and_timezone_aware(self):
        for system, clock, utc_clock in (('core6', '08:45', '23:45'), ('scanner', '08:15', '23:15')):
            day = '2026-10-14'
            self.assertFalse(audit.before_cutoff(day + 'T' + clock + ':00+09:00', day, system))
            self.assertFalse(audit.before_cutoff('2026-10-13T' + utc_clock + ':00+00:00', day, system))
            self.assertFalse(audit.before_cutoff(day + 'T' + clock + ':00.000001+09:00', day, system))
            self.assertTrue(audit.before_cutoff(day + 'T08:00:00+09:00', day, system))
            self.assertFalse(audit.before_cutoff('2026-10-13T08:00:00+09:00', day, system))
            with self.assertRaises(ValueError):
                audit.before_cutoff(day + 'T08:00:00', day, system)

    def test_next_trading_session_uses_explicit_calendar(self):
        f = forecast()
        result = audit.evaluate_core6([f], [outcome()], trading_sessions=['2026-10-13', '2026-10-14'])
        self.assertEqual(result['next_session_verified_count'], 1)
        f['input_references']['JP_EQUITY_PRICE_FEATURES']['session'] = '2026-10-09'
        with self.assertRaises(ValueError):
            audit.evaluate_core6([f], [], trading_sessions=['2026-10-09', '2026-10-13', '2026-10-14'])

    def test_expected_calendar_unknown_and_explicit_denominator(self):
        result = audit.evaluate_core6([forecast()], [])
        self.assertEqual(result['coverage']['uptime'], audit.UNKNOWN)
        self.assertEqual(result['next_session_verified_count'], audit.UNKNOWN)
        self.assertEqual(audit.operational_coverage(['2026-10-14'], ['2026-10-13', '2026-10-14'])['uptime'], .5)
        with self.assertRaises(ValueError):
            audit.operational_coverage([], [])

    def test_wrong_join_never_scored_and_duplicates_rejected(self):
        f, o = forecast(), outcome()
        o['forecast_id'] = 'wrong'
        self.assertEqual(audit.evaluate_core6([f], [o])['joined_outcome_count'], 0)
        for forecasts, outcomes in (([f, f], []), ([f], [outcome(), outcome()])):
            with self.assertRaises(ValueError):
                audit.evaluate_core6(forecasts, outcomes)
        for field, value in (('threshold_version', 'wrong'), ('observed_at', '2026-10-14T09:00:00+09:00')):
            o = outcome()
            o[field] = value
            with self.assertRaises(ValueError):
                audit.evaluate_core6([f], [o])

    def test_empty_data_unknown(self):
        result = audit.evaluate_core6([], [])
        for key in ('target_days', 'forecast_count', 'joined_outcome_count'):
            self.assertEqual(result[key], audit.UNKNOWN)

    def test_rank_ic_reuses_average_ranks_and_includes_boundary_ties(self):
        r, o = ranking_pair()
        result = audit.evaluate_ranking(r, o, upper_fraction=.5)
        self.assertAlmostEqual(result['rank_ic']['value'], 1)
        self.assertEqual(result['upper_quantile_count'], 3)
        self.assertAlmostEqual(result['upper_quantile_return']['value'], .08/3)
        r['rows'].reverse()
        self.assertEqual(audit.evaluate_ranking(r, o, upper_fraction=.5), result)

    def test_rank_constant_scores_and_missing_outcome(self):
        r, o = ranking_pair()
        self.assertIsNone(audit.evaluate_ranking(r)['rank_ic']['value'])
        for row in r['rows']:
            row['score'] = 1
        result = audit.evaluate_ranking(r, o)
        self.assertIsNone(result['rank_ic']['value'])
        self.assertEqual(result['upper_quantile_count'], 4)

    def test_rank_universe_and_session_binding(self):
        r, o = ranking_pair()
        o['rows'].pop()
        self.assertEqual(audit.evaluate_ranking(r, o)['rank_ic']['reason'], 'UNIVERSE_MISMATCH')
        for field, value in (('target_session', '2026-10-15'), ('universe_id', 'wrong'),
                             ('ranking_id', 'wrong'), ('return_basis', 'CLOSE_TO_CLOSE')):
            r, o = ranking_pair()
            o[field] = value
            with self.assertRaises(ValueError):
                audit.evaluate_ranking(r, o)

    def test_rank_invalid_rows_and_cutoff(self):
        r, o = ranking_pair()
        r['rows'].append(r['rows'][0])
        with self.assertRaises(ValueError):
            audit.evaluate_ranking(r, o)
        r, o = ranking_pair()
        r['frozen_at'] = '2026-10-14T08:15:00+09:00'
        with self.assertRaises(ValueError):
            audit.evaluate_ranking(r, o)

    def test_calculations_do_not_mutate_or_echo_inputs(self):
        f, o = forecast(), outcome()
        original = copy.deepcopy((f, o))
        result = audit.evaluate_core6([f], [o])
        self.assertEqual((f, o), original)
        text = json.dumps(result)
        for value in (f['ticker'], f['forecast_id'], 'INVENTED'):
            self.assertNotIn(value, text)


class ReadOnlyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.addCleanup(patch.stopall)
        patch.object(audit, 'FIXED_ROOT', self.root).start()
        self.folder = audit.DAILY + '/2026-10-14/OFFICIAL/6857'

    def write(self, relative, value):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(value if isinstance(value, bytes) else json.dumps(value).encode())
        return path

    def sealed(self, relative, value):
        path = self.write(relative, value)
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        self.write(str(Path(relative).with_suffix('.sha256')), digest.encode())
        return digest

    def seed(self):
        f = forecast()
        digest = self.sealed(self.folder + '/forecast.json', f)
        self.sealed(self.folder + '/receipt.json', audit.storage._daily_receipt(f, digest))
        self.write(audit.MANIFEST, dict(schema_version='1.0', entries=[dict(session_date='2026-10-13')]))
        self.write('local_results/2026-10-14/official_forecast/result.json', dict(
            schema_version='local-forecast-results-v1', purpose='SHARING_ONLY',
            target_session='2026-10-14', targets=[dict(secret='NEVER_PRINT_ME')]))

    def image(self):
        return {str(p.relative_to(self.root)): (p.read_bytes(), p.stat().st_mtime_ns, p.stat().st_mode)
                for p in self.root.rglob('*') if p.is_file() and not p.is_symlink()}

    def test_driver_inventory_no_mutations_no_network_no_leak(self):
        self.seed()
        # Not traversed, read, or treated as an alternative forecast store.
        self.write('local_results/jquants_v2_connection/auth.json', b'SECRET_AUTH')
        self.write('private_runs/receipt.json', b'PRIVATE_RECEIPT')
        before = self.image()
        real_open = os.open

        def readonly_open(path, flags, *args, **kwargs):
            self.assertFalse(flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND))
            self.assertNotIn('auth', str(path))
            self.assertNotIn('private', str(path))
            return real_open(path, flags, *args, **kwargs)

        with patch.object(os, 'open', side_effect=readonly_open), \
                patch.object(socket, 'socket', side_effect=AssertionError('NETWORK')), \
                patch.object(os, 'fsync', side_effect=AssertionError('FSYNC')), \
                patch.object(audit.storage, 'read_daily_forecast', side_effect=AssertionError('DURABILITY_READER')):
            stdout = io.StringIO()
            with redirect_stdout(stdout):
                self.assertEqual(audit.main(), 0)
        result = json.loads(stdout.getvalue())
        self.assertEqual(result['core6']['forecast_count'], 1)
        self.assertEqual(result['core6']['matching_outcome_manifest_entries'], 0)
        self.assertEqual(result['scanner']['forecast_count'], audit.UNKNOWN)
        self.assertEqual(before, self.image())
        for forbidden in ('NEVER_PRINT_ME', 'SECRET_AUTH', 'PRIVATE_RECEIPT', '6857', str(self.root)):
            self.assertNotIn(forbidden, stdout.getvalue())

    def test_suspicious_root_and_outside_path_rejected(self):
        with self.assertRaises(ValueError):
            audit.ReadOnlyStore(self.root / '..')
        with self.assertRaises(ValueError):
            audit.ReadOnlyStore('/tmp')
        store = audit.ReadOnlyStore()
        for path in ('/etc/passwd', '../secret.json', 'private_runs/a.json',
                     'local_results/jquants_v2_connection/auth.json', 'data/raw/a.json'):
            with self.subTest(path=path), self.assertRaises(ValueError):
                store.read(path)

    def test_file_symlink_and_hardlink_rejected(self):
        source = self.write('other.json', b'{}')
        target = self.root / audit.MANIFEST
        target.parent.mkdir(parents=True)
        target.symlink_to(source)
        with self.assertRaises(OSError):
            audit.ReadOnlyStore().json(audit.MANIFEST)
        target.unlink()
        os.link(source, target)
        with self.assertRaises(ValueError):
            audit.ReadOnlyStore().json(audit.MANIFEST)

    def test_directory_symlink_and_symlink_root_rejected(self):
        destination = self.root / 'outside'
        destination.mkdir()
        (self.root / 'local_results').symlink_to(destination, target_is_directory=True)
        with self.assertRaises(OSError):
            audit.ReadOnlyStore().names('local_results')
        with patch.object(audit, 'FIXED_ROOT', self.root / 'local_results'):
            with self.assertRaises(OSError):
                audit.ReadOnlyStore()

    def test_oversized_file_fifo_duplicate_json_and_nonfinite_rejected(self):
        path = self.write(audit.MANIFEST, b' ' * (audit.MAX_BYTES + 1))
        with self.assertRaises(ValueError):
            audit.ReadOnlyStore().json(audit.MANIFEST)
        for body in (b'{"entries":[],"entries":[]}', b'{"value":NaN}'):
            path.write_bytes(body)
            with self.assertRaises(ValueError):
                audit.ReadOnlyStore().json(audit.MANIFEST)
        path.unlink()
        os.mkfifo(path)
        with self.assertRaises(ValueError):
            audit.ReadOnlyStore().json(audit.MANIFEST)

    def test_read_and_directory_limits(self):
        self.write(audit.MANIFEST, b'{}')
        with patch.object(audit, 'MAX_TOTAL_BYTES', 1), self.assertRaises(ValueError):
            audit.ReadOnlyStore().read(audit.MANIFEST)
        self.write('local_results/a', b'')
        self.write('local_results/b', b'')
        with patch.object(audit, 'MAX_ENTRIES', 1), self.assertRaises(ValueError):
            audit.ReadOnlyStore().names('local_results')

    def test_hash_mismatch_rejected_without_overwriting(self):
        self.seed()
        self.write(self.folder + '/forecast.sha256', b'0' * 64)
        before = self.image()
        result = audit.audit_local(audit.ReadOnlyStore())
        self.assertEqual(result['core6']['invalid_artifact_count'], 1)
        self.assertEqual(result['core6']['forecast_count'], audit.UNKNOWN)
        self.assertEqual(before, self.image())

    def test_changed_read_set_rejected(self):
        path = self.write(audit.MANIFEST, b'{}')
        store = audit.ReadOnlyStore()
        store.read(audit.MANIFEST)
        path.write_bytes(b'{"entries":[]}')
        with self.assertRaises(ValueError):
            store.verify_unchanged()

    def test_changed_directory_inventory_rejected(self):
        (self.root / 'local_results').mkdir()
        store = audit.ReadOnlyStore()
        store.names('local_results')
        self.write('local_results/new-file', b'')
        with self.assertRaises(ValueError):
            store.verify_unchanged()

    def test_mtime_not_used_for_cutoff(self):
        self.seed()
        for path in self.root.rglob('*'):
            os.utime(path, (0, 0))
        result = audit.audit_local(audit.ReadOnlyStore())
        self.assertEqual(result['core6']['cutoff_verified_count'], 1)
        f = forecast()
        f['freeze_time'] = '2026-10-14T08:45:00+09:00'
        digest = self.sealed(self.folder + '/forecast.json', f)
        self.sealed(self.folder + '/receipt.json', audit.storage._daily_receipt(f, digest))
        result = audit.audit_local(audit.ReadOnlyStore())
        self.assertEqual(result['core6']['invalid_artifact_count'], 1)

    def test_unknown_real_outcome_schema_is_not_guessed(self):
        self.seed()
        self.write(audit.MANIFEST, dict(schema_version='1.0', entries=[dict(
            session_date='2026-10-14', normalized_output_path='/etc/passwd')]))
        result = audit.audit_local(audit.ReadOnlyStore())
        self.assertEqual(result['core6']['joined_outcome_count'], 0)
        self.assertEqual(result['core6']['outcome_reason'], 'FORECAST_BOUND_OUTCOME_ADAPTER_REQUIRED')

    def test_scanner_preparation_time_is_not_publication_time(self):
        self.write(audit.SCANNER + '/rankings/2026-10-14.json', dict(
            prepared_at='2026-10-14T08:14:00+09:00', private='NO_ECHO'))
        result = audit.audit_local(audit.ReadOnlyStore())
        self.assertEqual(result['scanner']['ranking_file_count'], 1)
        self.assertEqual(result['scanner']['cutoff_verified_count'], audit.UNKNOWN)
        self.assertEqual(result['scanner']['rank_ic']['status'], 'NOT_MEASURABLE')

    def test_error_output_never_echoes_exception(self):
        stdout = io.StringIO()
        with patch.object(audit, 'audit_local', side_effect=ValueError('PRIVATE_RECEIPT_SECRET')), redirect_stdout(stdout):
            self.assertEqual(audit.main(), 1)
        self.assertNotIn('PRIVATE_RECEIPT_SECRET', stdout.getvalue())
        self.assertEqual(json.loads(stdout.getvalue())['status'], 'NOT_MEASURABLE')


if __name__ == '__main__':
    unittest.main()
