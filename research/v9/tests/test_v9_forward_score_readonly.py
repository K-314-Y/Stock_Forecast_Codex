"""Synthetic-only forward score tests; all artifacts live in tempfile."""
import copy
from datetime import datetime
import json
import io
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from scripts import v9_forward_score_readonly as s


def fixtures(size=20):
    sources = {'synthetic.py': 'a'*64}
    codes = [f'toy{i:02d}' for i in range(1, size+1)]
    record = dict(asof='2026-11-20', classes=['FLAT', 'UP', 'DOWN'], alpha=.2,
                  training_weeks=20, training_label_max_end='2026-11-20',
                  status='SELF_PREREGISTERED_RESEARCH_UNCERTIFIED', snapshot_sha256='b'*64,
                  model_sources=sources, model_sha256=s.fwd.digest(s.fwd.encoded(sources)),
                  timestamp_jst='2026-11-20T16:00:00+09:00', target_observed=False,
                  target_dates_unknown=True, official_allowed=False, certification=False,
                  model_promotion=False, private_only=True, source_evidence_self_attested=True,
                  predictions={code: {'ticker_shrunk': [1., 0., 0.],
                      'lightgbm_pilot30_v1': [0., 1., 0.], 'blend_lightgbm': [.8, .2, 0.]}
                      for code in codes})
    outcome = dict(signal='2026-11-20', start_date='2026-11-24', end_date='2026-11-30',
                   observed_at_jst='2026-11-30T16:15:00+09:00',
                   source=dict(provider='synthetic', rights='private_research_only',
                               corporate_actions='reviewed', evidence_sha256='c'*64),
                   opens=[dict(Code=code, start_open=100., end_open=101., corporate_action='none')
                          for code in codes])
    return record, outcome


class ForwardScoreTests(unittest.TestCase):
    def setUp(self):
        self.r, self.o = fixtures()
        self.now = datetime.fromisoformat('2026-11-30T17:00:00+09:00')

    def score(self):
        return s.score(self.r, self.o, self.now)

    def rejects(self):
        with self.assertRaises((ValueError, TypeError, KeyError)):
            self.score()

    def test_plus_one_inclusive_and_math(self):
        x = self.score()
        self.assertEqual(x['ticker_brier'], 2.)
        self.assertAlmostEqual(x['blend_brier'], 1.28)
        self.assertEqual(x['wins'], 1)

    def test_minus_one_inclusive(self):
        for row in self.o['opens']:
            row['end_open'] = 99
        self.assertEqual(self.score()['ticker_brier'], 2.)

    def test_inside_flat(self):
        for row in self.o['opens']:
            row['end_open'] = 100.999999
        self.assertEqual(self.score()['ticker_brier'], 0.)
        self.assertEqual(self.score()['losses'], 1)

    def test_holiday(self):
        self.assertEqual(s.trading_dates('2026-11-20'), ('2026-11-24', '2026-11-30'))

    def test_year_transition(self):
        self.assertEqual(s.trading_dates('2026-12-25'), ('2026-12-28', '2027-01-04'))

    def test_2028_rejected(self):
        with self.assertRaises(ValueError):
            s.trading_dates('2027-12-24')

    def test_trading_dates_uses_gate_calendar(self):
        with patch.object(s.gate, 'expected_target_dates', return_value=('start', 'end')) as dates:
            self.assertEqual(s.trading_dates('signal'), ('start', 'end'))
        dates.assert_called_once_with('signal')

    def test_record_signal_before_cache_end_rejected(self):
        self.r.update(asof='2026-01-09', training_label_max_end='2026-01-09',
                      timestamp_jst='2026-01-09T16:00:00+09:00')
        with self.assertRaisesRegex(ValueError, 'SIGNAL_NOT_AFTER_CACHE'):
            s.validate_record(self.r)

    def test_record_signal_on_cache_end_rejected(self):
        signal = s.fwd.CACHED_END
        self.r.update(asof=signal, training_label_max_end=signal,
                      timestamp_jst=f'{signal}T16:00:00+09:00')
        with self.assertRaisesRegex(ValueError, 'SIGNAL_NOT_AFTER_CACHE'):
            s.validate_record(self.r)

    def test_record_undersized_pool_rejected(self):
        for size in (1, 19):
            with self.subTest(size=size):
                self.r, self.o = fixtures(size)
                with self.assertRaisesRegex(ValueError, 'PREDICTIONS'):
                    self.score()

    def test_record_pool_boundary_sizes_accepted(self):
        for size in (20, 30):
            with self.subTest(size=size):
                self.r, self.o = fixtures(size)
                result = self.score()
                self.assertEqual((result['total_forecasts'], result['scoreable']), (size, size))
                self.assertEqual(result['status'], 'SCORED_UNCERTIFIED')

    def test_record_oversized_pool_rejected(self):
        self.r, self.o = fixtures(31)
        with self.assertRaisesRegex(ValueError, 'PREDICTIONS'):
            self.score()

    def test_legacy_float_down_boundary_disagrees_and_scores_down(self):
        self.o['opens'][0].update(start_open=3., end_open=2.97)
        result = self.score()
        self.assertEqual(result['legacy_float_label_disagreement_count'], 1)
        self.assertEqual(result['scoreable'], 20)
        self.assertAlmostEqual(result['blend_brier'], (19 * 1.28 + 1.68) / 20)

    def test_legacy_float_up_boundary_disagrees_and_scores_up(self):
        self.o['opens'][0].update(start_open=2.7, end_open=2.727)
        result = self.score()
        self.assertEqual(result['legacy_float_label_disagreement_count'], 1)
        self.assertEqual(result['scoreable'], 20)
        self.assertAlmostEqual(result['blend_brier'], 1.28)
        self.assertEqual(result['status'], 'SCORED_UNCERTIFIED')

    def test_legacy_float_nonboundary_agrees(self):
        self.o['opens'][0]['end_open'] = 103.
        result = self.score()
        self.assertEqual(result['legacy_float_label_disagreement_count'], 0)
        self.assertEqual(result['scoreable'], 20)

    def test_legacy_float_disagreements_count_only_scoreable_rows(self):
        self.o['opens'][0].update(start_open=3., end_open=2.97)
        self.o['opens'][1].update(start_open=2.7, end_open=2.727)
        self.o['opens'][2].update(start_open=3., end_open=2.97, corporate_action='unverified')
        self.o['opens'][3]['start_open'] = None
        result = self.score()
        self.assertEqual(result['legacy_float_label_disagreement_count'], 2)
        self.assertEqual((result['scoreable'], result['unverified_actions'], result['missing']), (18, 1, 1))

    def test_undefined_legacy_float_return_keeps_decimal_score(self):
        self.o['opens'][0].update(start_open=1e-300, end_open=1e300)
        result = self.score()
        self.assertEqual(result['legacy_float_label_disagreement_count'], 0)
        self.assertEqual(result['scoreable'], 20)

    def test_parity_and_duplicate_rows(self):
        for code in ('other', 'toy02'):
            with self.subTest(code=code):
                self.o['opens'][0]['Code'] = code
                self.rejects()
        self.r, self.o = fixtures()
        self.o['opens'].pop()
        self.rejects()

    def test_missing_truth(self):
        for row in self.o['opens']:
            row['start_open'] = None
        x = self.score()
        self.assertEqual((x['missing'], x['scoreable'], x['wins']), (20, 0, 0))
        self.assertIsNone(x['delta'])

    def test_action_unverified(self):
        for row in self.o['opens']:
            row['corporate_action'] = 'unverified'
        x = self.score()
        self.assertEqual((x['unverified_actions'], x['scoreable']), (20, 0))
        del self.o['opens'][0]['corporate_action']
        self.rejects()

    def test_no_target(self):
        x = s.score(self.r, None, self.now)
        self.assertEqual(x['status'], 'NO_TARGET_OUTCOMES')
        self.assertEqual(x['legacy_float_label_disagreement_count'], 0)
        self.assertIsNone(x['comparison'])

    def test_bad_classes_method_blend(self):
        for change in ('classes', 'method', 'blend'):
            with self.subTest(change=change):
                self.r, self.o = fixtures()
                if change == 'classes':
                    self.r['classes'] = ['FLAT', 'UP', 'UP']
                elif change == 'method':
                    self.r['predictions']['toy01']['extra'] = [1, 0, 0]
                else:
                    self.r['predictions']['toy01']['blend_lightgbm'] = [.7, .3, 0]
                self.rejects()

    def test_invalid_prices(self):
        for value in (-1, 0, True, float('nan'), float('inf'), '100'):
            self.o['opens'][0]['end_open'] = value
            self.rejects()

    def test_bad_vectors(self):
        for vector in ([1, 0], [-1, 1, 1], [float('nan'), 0, 0], [1, 1, 1]):
            self.r['predictions']['toy01']['ticker_shrunk'] = vector
            self.rejects()

    def test_clock(self):
        for ts in ('2026-11-30T16:15:00', '2026-11-30T07:15:00+00:00',
                   '2026-11-30T15:59:00+09:00', '2026-12-01T16:15:00+09:00'):
            self.o['observed_at_jst'] = ts
            self.rejects()
        self.r, self.o = fixtures()
        self.now = datetime.fromisoformat('2026-11-30T15:00:00+09:00')
        self.rejects()

    def test_digest_flags_freeze_clock(self):
        for key, value in [('model_sha256', 'd'*64), ('target_observed', True),
                           ('timestamp_jst', '2026-11-23T09:00:00+09:00')]:
            self.r, self.o = fixtures()
            self.r[key] = value
            self.rejects()

    def test_no_mutation_or_writes(self):
        before = copy.deepcopy((self.r, self.o))
        with patch('builtins.open', side_effect=AssertionError('write/read')), patch.object(
                s.os, 'open', side_effect=AssertionError('write/read')):
            result = self.score()
        self.assertEqual((self.r, self.o), before)
        encoded = json.dumps(result)
        for private in ('toy01', 'start_open', 'predictions', 'snapshot_sha256'):
            self.assertNotIn(private, encoded)

    def test_strict_files_and_filename(self):
        with tempfile.TemporaryDirectory(dir='/tmp') as directory:
            root = Path(directory)
            os.chmod(root, 0o700)
            p = root / ('prereg_2026-11-20_'+'b'*8+'.json')
            o = root / 'outcome.json'
            for path, value in ((p, self.r), (o, self.o)):
                path.write_bytes(s.fwd.encoded(value))
                path.chmod(0o600)
            self.assertEqual(s.score_files(p, o, self.now)['scoreable'], 20)
            wrong = root / 'wrong.json'
            p.rename(wrong)
            with self.assertRaises(ValueError):
                s.score_files(wrong, o, self.now)
            for body in (b'{"x":1,"x":2}', b'{"x":NaN}'):
                o.write_bytes(body)
                with self.assertRaises(ValueError):
                    s.read_private_json(o)
            o.chmod(0o644)
            with self.assertRaises(ValueError):
                s.read_private_json(o)
            link = root / 'link'
            link.symlink_to(wrong)
            with self.assertRaises(OSError):
                s.read_private_json(link)
            root.chmod(0o755)
            with self.assertRaises(ValueError):
                s.read_private_json(wrong)

    def test_unsupported_outcome_keys(self):
        self.o['extra'] = 1
        self.rejects()

    def test_extra_freeze_key(self):
        self.r['unsupported'] = True
        self.rejects()

    def test_cli_safe(self):
        for argv, expected in ((['--status'], 0),
                               (['--score', '--prereg', '/private/secret', '--outcomes', '/missing'], 2)):
            with patch('sys.stdout', new_callable=io.StringIO) as output:
                self.assertEqual(s.main(argv), expected)
            self.assertFalse(json.loads(output.getvalue())['real_trade'])
            self.assertNotIn('/private', output.getvalue())

    def test_bounded_file(self):
        with tempfile.TemporaryDirectory(dir='/tmp') as directory:
            path = Path(directory) / 'large.json'
            path.write_bytes(b' '*(1024*1024+1))
            path.chmod(0o600)
            with self.assertRaises(ValueError):
                s.read_private_json(path)

    def test_tie(self):
        for code in self.r['predictions']:
            self.r['predictions'][code] = {k: [1, 0, 0] for k in s.METHODS}
        self.assertEqual(self.score()['ties'], 1)


if __name__ == '__main__':
    unittest.main()
