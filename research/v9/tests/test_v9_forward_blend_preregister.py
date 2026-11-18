"""Synthetic gate tests; only the integration status test loads private history."""
import contextlib
from copy import deepcopy
from datetime import datetime
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from scripts import v9_forward_blend_preregister as g


NOW = datetime(2026, 11, 20, 17, tzinfo=g.prereg.JST)
SIGNAL = '2026-11-20'


def fixture(signal=SIGNAL):
    # Short toy prefix: validation uses the loader's prefix, never hardcoded prices.
    historical = ['2026-07-24']
    sessions = historical + g.suffix_calendar(signal)
    old = [{'Code': 'toy'+str(i), 'rows': [{'O': 1., 'C': 1.}]} for i in range(30)]
    blocks = [{'Code': b['Code'], 'rows': [{'O': 1., 'C': 1.} for _ in sessions]} for b in old]
    value = dict(sessions=sessions, symbols=blocks, source=dict(
        provider='synthetic test', rights='private_research_only', corporate_actions='reviewed',
        calendar_reference=g.CALENDAR, evidence_sha256='a'*64))
    return value, (old, historical, 'test-hash')


class GateTests(unittest.TestCase):
    def setUp(self):
        self.value, self.cache = fixture()
        self.tmp = tempfile.TemporaryDirectory(dir='/tmp')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.snapshot = self.root/'snapshot.json'
        self.dest = self.root/'private'
        self.write()

    def write(self):
        self.snapshot.write_bytes(g.prereg.encoded(self.value))

    def validate(self):
        return g.validate_snapshot(self.value, self.cache, SIGNAL, NOW)

    def packet(self, blocks, schedule, t):
        self.assertEqual(t, len(self.value['sessions'])-1)
        return dict(training_weeks=20, label_max_end=t-1,
                    predictions={b['Code']: dict(ticker_shrunk=(.2,.3,.5),
                        **{g.asof.TRAINED[1]: (.4,.3,.3)}, blend_lightgbm=(.24,.3,.46)) for b in blocks})

    def model_patches(self):
        stack = contextlib.ExitStack()
        stack.enter_context(patch.object(g.asof, 'training_data', side_effect=lambda b,s,t:
            dict(training_weeks=20, label_max_end=t-1)))
        stack.enter_context(patch.object(g.blend, 'predict', side_effect=self.packet))
        return stack

    def test_calendar_friday_equities_holiday(self):
        days = g.suffix_calendar('2026-11-27')
        self.assertIn(SIGNAL, days)
        self.assertNotIn('2026-11-23', days)
        self.assertNotIn('2026-09-22', days)
        self.assertNotIn('2027-01-01', g.suffix_calendar('2027-01-08'))
        with self.assertRaises(ValueError):
            g.suffix_calendar('2028-01-07')

    def test_target_dates_skip_next_monday_holiday(self):
        self.assertEqual(g.expected_target_dates(SIGNAL), ('2026-11-24', '2026-11-30'))

    def test_snapshot_accepts_verified_late_december_horizon(self):
        signal = '2027-12-17'
        self.assertEqual(g.expected_target_dates(signal), ('2027-12-20', '2027-12-27'))
        value, cache = fixture(signal)
        now = datetime(2027, 12, 17, 17, tzinfo=g.prereg.JST)
        self.assertEqual(g.validate_snapshot(value, cache, signal, now)[1][-1], signal)

    def test_snapshot_rejects_unverified_target_year(self):
        signal = '2027-12-24'
        value, cache = fixture(signal)
        now = datetime(2027, 12, 24, 17, tzinfo=g.prereg.JST)
        with self.assertRaisesRegex(ValueError, 'UNVERIFIED_CALENDAR'):
            g.validate_snapshot(value, cache, signal, now)

    def test_preregistration_blocks_unverified_year_before_forecast(self):
        signal = '2027-12-24'
        self.value, cache = fixture(signal)
        self.write()
        now = datetime(2027, 12, 24, 17, tzinfo=g.prereg.JST)
        with patch.object(g, 'forecast') as forecast, patch.object(g.prereg, 'publish') as publish:
            with self.assertRaisesRegex(ValueError, 'UNVERIFIED_CALENDAR'):
                g.preregister(self.snapshot, signal, cache, now, self.dest, clock=lambda: now)
        forecast.assert_not_called()
        publish.assert_not_called()
        self.assertFalse(self.dest.exists())

    def test_missed_september_session(self):
        self.value['sessions'].remove('2026-09-24')
        with self.assertRaises(ValueError): self.validate()

    def test_weekend_and_holiday_rejected(self):
        for day in ('2026-09-26', '2026-09-22'):
            value = deepcopy(self.value)
            value['sessions'].insert(-1, day)
            with self.assertRaises(ValueError):
                g.validate_snapshot(value, self.cache, SIGNAL, NOW)

    def test_prefix_mismatch(self):
        self.value['symbols'][0]['rows'][0]['C'] = 2.
        with self.assertRaises(ValueError): self.validate()

    def test_null_preserved_partial_nonfinite_bool_rejected(self):
        self.cache[0][0]['rows'][0] = {'O': None, 'C': None}
        self.value['symbols'][0]['rows'][0] = {'O': None, 'C': None}
        blocks, _ = self.validate()
        self.assertIsNone(blocks[0]['rows'][0]['O'])
        for row in ({'O': None, 'C': 1}, {'O': True, 'C': 1}, {'O': float('inf'), 'C': 1}):
            self.value['symbols'][0]['rows'][-1] = row
            with self.assertRaises(ValueError): self.validate()

    def test_exact30_order(self):
        for mutation in ('drop', 'duplicate', 'reverse'):
            value = deepcopy(self.value)
            if mutation == 'drop': value['symbols'].pop()
            elif mutation == 'duplicate': value['symbols'][0] = value['symbols'][1]
            else: value['symbols'].reverse()
            with self.assertRaises(ValueError): g.validate_snapshot(value, self.cache, SIGNAL, NOW)

    def test_source_guards(self):
        for key, val in [('rights', 'unknown'), ('corporate_actions', 'PENDING'),
                         ('provider', ' '), ('calendar_reference', 'other'), ('evidence_sha256', 'A'*64)]:
            value = deepcopy(self.value)
            value['source'][key] = val
            with self.assertRaises(ValueError): g.validate_snapshot(value, self.cache, SIGNAL, NOW)
        self.value['source']['PIT'] = False
        with self.assertRaises(ValueError): self.validate()

    def test_active_min20(self):
        for b in self.value['symbols'][:11]: b['rows'][-1] = {'O': None, 'C': None}
        with self.assertRaises(ValueError): self.validate()

    def test_tuesday_stale_future_zero_artifacts(self):
        tuesday = datetime(2026,11,24,17,tzinfo=g.prereg.JST)
        with self.assertRaises(ValueError):
            g.preregister(self.snapshot, SIGNAL, self.cache, tuesday, self.dest)
        with self.assertRaises(ValueError):
            g.validate_snapshot(self.value, self.cache, SIGNAL, datetime(2026,11,17,tzinfo=g.prereg.JST))
        self.value['source']['corporate_actions'] = 'PENDING'
        self.write()
        with self.assertRaises(ValueError): g.preregister(self.snapshot, SIGNAL, self.cache, NOW, self.dest)
        self.assertFalse(self.dest.exists())

    def test_locked_blend_and_cutoff(self):
        with self.model_patches():
            result = g.forecast(self.value['symbols'], self.value['sessions'])
        self.assertEqual(result['alpha'], .2)
        self.assertEqual(set(result['predictions']), {b['Code'] for b in self.value['symbols']})
        with self.model_patches(), patch.object(g.blend, 'ALPHA', .3):
            with self.assertRaises(ValueError): g.forecast(self.value['symbols'], self.value['sessions'])
        with self.model_patches(), patch.object(g.asof, 'training_data', return_value=dict(
                training_weeks=20, label_max_end=len(self.value['sessions']))):
            with self.assertRaises(ValueError): g.forecast(self.value['symbols'], self.value['sessions'])
        with self.model_patches(), patch.object(g.blend, 'predict', return_value=self.packet(
                self.value['symbols'], [], len(self.value['sessions'])-1)) as predictor:
            predictor.return_value['predictions']['toy0']['blend_lightgbm'] = (.2,.3,.5)
            with self.assertRaises(ValueError): g.forecast(self.value['symbols'], self.value['sessions'])

    def test_actual_training_never_reads_future_target(self):
        # Actual training_data, universe and features: guard every label access.
        sessions = g.suffix_calendar(SIGNAL)
        rows = [{'O': 1.+i/1000, 'C': 1.+i/1000} for i in range(len(sessions))]
        blocks = [{'Code': 'toy'+str(i), 'rows': rows} for i in range(30)]
        schedule = g.asof.v7.old.v1.schedule(sessions)
        t = len(sessions)-1
        original = g.asof.observed_label
        calls = []
        def guarded(bars, start, end):
            self.assertLessEqual(end, t)
            calls.append(end)
            return original(bars, start, end)
        with patch.object(g.asof, 'observed_label', side_effect=guarded):
            train = g.asof.training_data(blocks, schedule, t)
        self.assertTrue(calls)
        self.assertLessEqual(train['label_max_end'], t)
        self.assertNotIn(t, [entry[0] for entry in schedule])

    def test_actual_prediction_has_no_current_truth(self):
        # Synthetic weekday history; no real snapshot or registration.
        from datetime import timedelta
        end = NOW.date()
        days = [end-timedelta(days=i) for i in range(329, -1, -1)]
        sessions = [d.isoformat() for d in days if d.weekday() < 5]
        rows = [{'O': 1., 'C': 1.} for _ in sessions]
        blocks = [{'Code': 'toy'+str(i), 'rows': rows} for i in range(30)]
        t = len(sessions)-1
        observed = g.asof.observed_label
        calls = []
        def guarded(bars, start, target_end):
            self.assertLessEqual(target_end, t)
            calls.append(target_end)
            return observed(bars, start, target_end)
        with patch.object(g.asof, 'observed_label', side_effect=guarded):
            result = g.forecast(blocks, sessions)
        self.assertTrue(calls)
        self.assertGreaterEqual(result['training_weeks'], 20)
        self.assertLessEqual(result['training_label_max_end'], sessions[t])
        for values in result['predictions'].values():
            expected = tuple(.8*x+.2*y for x,y in zip(
                values['ticker_shrunk'], values[g.asof.TRAINED[1]]))
            self.assertEqual(expected, values['blend_lightgbm'])

    def test_publish_private_duplicate_and_symlink(self):
        with self.model_patches():
            result = g.preregister(self.snapshot, SIGNAL, self.cache, NOW, self.dest, clock=lambda: NOW)
            self.assertNotIn('artifact', result)
            before = list(self.dest.iterdir())
            with self.assertRaises(ValueError):
                g.preregister(self.snapshot, SIGNAL, self.cache, NOW, self.dest, clock=lambda: NOW)
        self.assertEqual(list(self.dest.iterdir()), before)
        self.assertEqual(self.dest.stat().st_mode & 0o777, 0o700)
        self.assertEqual(before[0].stat().st_mode & 0o777, 0o600)
        record = json.loads(before[0].read_bytes())
        for key in ('target_observed','model_promotion','official_allowed','certification'):
            self.assertIs(record[key], False)
        link = self.root/'link'
        link.symlink_to(self.snapshot)
        with self.assertRaises(OSError): g.read_snapshot(link)
        dlink = self.root/'dlink'
        dlink.symlink_to(self.dest)
        with self.model_patches(), self.assertRaises(ValueError):
            g.preregister(self.snapshot, SIGNAL, self.cache, NOW, dlink, clock=lambda: NOW)

    def test_mutations_and_clock_recheck(self):
        for mode in ('snapshot', 'sources', 'clock'):
            self.write()
            with self.model_patches(), contextlib.ExitStack() as stack:
                if mode == 'snapshot':
                    original = g.forecast
                    def mutate(*args):
                        result = original(*args)
                        self.snapshot.write_bytes(b'{}')
                        return result
                    stack.enter_context(patch.object(g, 'forecast', side_effect=mutate))
                if mode == 'sources':
                    stack.enter_context(patch.object(g.prereg, 'model_sources', side_effect=[{'x':'a'}, {'x':'b'}]))
                clock = (lambda: datetime(2026,11,23,9,tzinfo=g.prereg.JST)) if mode == 'clock' else lambda: NOW
                with self.assertRaises(ValueError):
                    g.preregister(self.snapshot, SIGNAL, self.cache, NOW, self.dest, clock=clock)
            self.assertFalse(self.dest.exists())

    def test_strict_json_check_readonly_safe_cli(self):
        for body in (b'{"sessions":[],"sessions":[]}', b'{"x":NaN}'):
            with self.assertRaises(ValueError): g.prereg.strict_json(body)
        result = g.check_snapshot(self.snapshot, SIGNAL, self.cache, NOW)
        self.assertFalse(result['artifact_created'])
        self.assertNotIn('predictions', result)
        for args in (['--stat'], ['--weird', str(self.snapshot)], ['--status', '--snapshot', str(self.snapshot)]):
            out = io.StringIO()
            with contextlib.redirect_stdout(out): self.assertEqual(g.main(args), 2)
            self.assertNotIn(str(self.snapshot), out.getvalue())
        self.assertFalse(self.dest.exists())

    def test_integration_original_prefix_status_insufficient(self):
        cache = g.load_cache()
        self.assertEqual(len(cache[0]), 30)
        self.assertEqual(len(cache[1]), 379)
        # Integration reads the actual prefix; no future snapshot/forecast is created.
        value = deepcopy(self.value)
        value['sessions'] = cache[1] + g.suffix_calendar(SIGNAL)
        value['symbols'] = [{'Code': b['Code'], 'rows': [
            {k: row[k] for k in ('O','C')} for row in b['rows']] +
            [{'O': None, 'C': None} for _ in g.suffix_calendar(SIGNAL)]} for b in cache[0]]
        with self.assertRaises(ValueError): g.validate_snapshot(value, cache, SIGNAL, NOW)
        with patch.object(g, 'DEST', self.dest):
            result = g.status(cache, datetime(2026,11,17,12,tzinfo=g.prereg.JST))
        self.assertTrue(result['stale'])
        self.assertEqual(result['verified_source_last'], '2026-07-24')
        self.assertEqual(result['possible_next_friday'], SIGNAL)
        self.assertEqual(result['registered_predictions'], 0)
        self.assertFalse(result['can_preregister_now'])


if __name__ == '__main__':
    unittest.main()
