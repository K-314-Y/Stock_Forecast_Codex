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


def fixtures():
    sources = {'synthetic.py': 'a'*64}
    record = dict(asof='2026-11-20', classes=['FLAT', 'UP', 'DOWN'], alpha=.2,
                  training_weeks=20, training_label_max_end='2026-11-20',
                  status='SELF_PREREGISTERED_RESEARCH_UNCERTIFIED', snapshot_sha256='b'*64,
                  model_sources=sources, model_sha256=s.fwd.digest(s.fwd.encoded(sources)),
                  timestamp_jst='2026-11-20T16:00:00+09:00', target_observed=False,
                  target_dates_unknown=True, official_allowed=False, certification=False,
                  model_promotion=False, private_only=True, source_evidence_self_attested=True,
                  predictions={'toy01': {'ticker_shrunk': [1., 0., 0.],
                      'lightgbm_pilot30_v1': [0., 1., 0.], 'blend_lightgbm': [.8, .2, 0.]}})
    outcome = dict(signal='2026-11-20', start_date='2026-11-24', end_date='2026-11-30',
                   observed_at_jst='2026-11-30T16:15:00+09:00',
                   source=dict(provider='synthetic', rights='private_research_only',
                               corporate_actions='reviewed', evidence_sha256='c'*64),
                   opens=[dict(Code='toy01', start_open=100., end_open=101., corporate_action='none')])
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
        self.o['opens'][0]['end_open'] = 99
        self.assertEqual(self.score()['ticker_brier'], 2.)

    def test_inside_flat(self):
        self.o['opens'][0]['end_open'] = 100.999999
        self.assertEqual(self.score()['ticker_brier'], 0.)
        self.assertEqual(self.score()['losses'], 1)

    def test_holiday(self):
        self.assertEqual(s.trading_dates('2026-11-20'), ('2026-11-24', '2026-11-30'))

    def test_year_transition(self):
        self.assertEqual(s.trading_dates('2026-12-25'), ('2026-12-28', '2027-01-04'))

    def test_2028_rejected(self):
        with self.assertRaises(ValueError):
            s.trading_dates('2027-12-24')

    def test_parity_and_duplicate_rows(self):
        self.o['opens'][0]['Code'] = 'other'
        self.rejects()
        self.o['opens'] *= 2
        self.rejects()

    def test_missing_truth(self):
        self.o['opens'][0]['start_open'] = None
        x = self.score()
        self.assertEqual((x['missing'], x['scoreable'], x['wins']), (1, 0, 0))
        self.assertIsNone(x['delta'])

    def test_action_unverified(self):
        self.o['opens'][0]['corporate_action'] = 'unverified'
        x = self.score()
        self.assertEqual((x['unverified_actions'], x['scoreable']), (1, 0))
        del self.o['opens'][0]['corporate_action']
        self.rejects()

    def test_no_target(self):
        x = s.score(self.r, None, self.now)
        self.assertEqual(x['status'], 'NO_TARGET_OUTCOMES')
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
            self.assertEqual(s.score_files(p, o, self.now)['scoreable'], 1)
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
        self.r['predictions']['toy01'] = {k: [1, 0, 0] for k in s.METHODS}
        self.assertEqual(self.score()['ties'], 1)


if __name__ == '__main__':
    unittest.main()
