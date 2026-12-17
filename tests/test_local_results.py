"""Sharing projections use synthetic Forecasts, with no provider/network calls."""
import json
from pathlib import Path
import subprocess
import unittest
from unittest.mock import Mock, patch

from engine import local_results as sharing
from engine import forward_storage as storage
from engine import minimal_trial as core
from engine import execution_policy as policy
from engine import parallel_runner as runner
from scripts import run_daily_forward as entry
from tests import test_daily_forecast as fixture
from tests.test_fresh_ephemeral import TARGET, NOW


class LocalResultsTests(unittest.TestCase):
    write = fixture.DailyForecastTests.write
    write_registry = fixture.DailyForecastTests.write_registry
    shadow = fixture.DailyForecastTests.shadow

    def setUp(self):
        fixture.DailyForecastTests.setUp(self)
        # gitignore verification is real, confined to the disposable fixture.
        subprocess.run(['git', 'init', '-q', str(self.root)], check=True)
        (self.root / '.gitignore').write_text('/local_results/\n')
        self.fetcher = Mock(side_effect=lambda *, ticker, isin: self.fetches[ticker]())

    def execute(self, **kwargs):
        self.write_registry()
        return entry.run_daily(TARGET, self.fetcher, store=self.store, **kwargs)

    def raw_run(self, **kwargs):
        self.write_registry()
        return runner.run_forward(scope=policy.SCOPE, target_session=TARGET,
                                  fetch_by_ticker=self.fetches, store=self.store, **kwargs)

    def read(self, run):
        folder = Path(run['local_results']['path'])
        return folder, json.loads((folder / 'result.json').read_bytes()), json.loads((folder / 'manifest.json').read_bytes())

    def assert_checksums(self, folder):
        check = subprocess.run(['sha256sum', '-c', 'checksums.sha256'], cwd=folder,
                               capture_output=True, text=True)
        self.assertEqual(check.returncode, 0, check.stdout + check.stderr)

    def test_daily_entry_creates_four_files_with_verified_prices_and_references(self):
        run = self.execute()
        folder, result, manifest = self.read(run)
        self.assertEqual(folder, self.root / 'local_results' / TARGET / 'official_forecast')
        self.assertEqual({p.name for p in folder.iterdir()}, set(sharing.FILES) | {'checksums.sha256'})
        self.assertTrue(run['local_results']['git_ignored'])
        self.assertEqual(result['schema_version'], sharing.SCHEMA_VERSION)
        self.assertEqual(result['executed_at_jst'], NOW.isoformat())
        self.assertEqual(result['git_commit'], 'a' * 40)
        self.assertEqual(result['counts']['provider_callback_count'], 6)
        self.assertIsNone(result['counts']['provider_request_count'])
        self.assertEqual(result['counts']['retry_count'], 0)
        for row, reference in zip(result['targets'], manifest['artifacts']):
            self.assertEqual(row['probabilities'], {'UP': .35, 'FLAT': .35, 'DOWN': .30})
            self.assertEqual(row['final_class'], 'FLAT')
            self.assertEqual(row['fresh_price'], self.responses[row['target']]['structuredContent']['company_overview']['price'])
            self.assertEqual(row['freeze_status'], 'FROZEN')
            for name in ('canonical_artifact', 'freeze_receipt'):
                ref = reference[name]
                self.assertEqual(core.sha256(self.root / ref['path']), ref['sha256'])
                self.assertFalse(Path(ref['path']).is_absolute())
            self.assertTrue(reference['source_input_references'])
        text = '\n'.join(p.read_text() for p in folder.iterdir())
        for forbidden in ('secret_body', 'DO_NOT_PERSIST_PROVIDER_BODY', str(self.root), '"headers"'):
            self.assertNotIn(forbidden, text)
        self.assert_checksums(folder)

    def test_same_run_reuses_folder_and_preserves_all_canonical_bytes(self):
        run = self.raw_run()
        before = {p: p.read_bytes() for p in self.store.rglob('*') if p.is_file()}
        first = sharing.export_run(run, store=self.store)
        folder = Path(first['path'])
        shared_before = {p: p.read_bytes() for p in folder.iterdir()}
        self.assertEqual(sharing.export_run(run, store=self.store), first)
        self.assertEqual(before, {p: p.read_bytes() for p in self.store.rglob('*') if p.is_file()})
        self.assertEqual(shared_before, {p: p.read_bytes() for p in folder.iterdir()})
        self.assertEqual(len(list(folder.parent.glob('official_forecast*'))), 1)
        result = json.loads((folder / 'result.json').read_bytes())
        self.assertTrue(all(r['fresh_price'] is None for r in result['targets']))

    def test_second_actual_run_is_separate_and_shows_skip_instead_of_old_forecasts(self):
        first = self.execute()
        before = {p: p.read_bytes() for p in Path(first['local_results']['path']).iterdir()}
        second = self.execute()
        folder, result, manifest = self.read(second)
        self.assertEqual(folder.name, 'official_forecast_' + second['run_id'])
        self.assertTrue(all(r['reason'] == 'FORECAST_ALREADY_FROZEN' for r in result['targets']))
        self.assertTrue(all(r['canonical_artifact'] is None for r in manifest['artifacts']))
        self.assertEqual(before, {p: p.read_bytes() for p in before})
        self.assertEqual(result['counts']['provider_request_count'], 0)
        self.assert_checksums(folder)

    def test_partial_run_and_unrequested_targets_remain_explicit(self):
        self.fetches['8306'].side_effect = OSError('Authorization: Bearer PRIVATE_CREDENTIAL')
        run = self.execute(targets=['6857', '8306'])
        folder, result, manifest = self.read(run)
        self.assertEqual(len(result['targets']), 6)
        missing = next(r for r in result['targets'] if r['target'] == '8306')
        self.assertEqual((missing['status'], missing['reason']), ('TARGET_SKIP', 'NOT_RUN_INPUT_MISSING'))
        other = next(r for r in result['targets'] if r['target'] == '7203')
        self.assertEqual(other['status'], 'NOT_RUN')
        self.assertIn('TARGET_NOT_REQUESTED', other['reason'])
        self.assertNotIn('PRIVATE_CREDENTIAL', ''.join(p.read_text() for p in folder.iterdir()))

    def test_cutoff_not_run_exports_without_fetching(self):
        self.now.return_value = NOW.replace(minute=45)
        run = self.execute()
        _, result, manifest = self.read(run)
        self.fetcher.assert_not_called()
        self.assertEqual(result['status'], 'NOT_RUN')
        self.assertTrue(all(r['reason'] == 'ACTUAL_TARGET_DAY_PRE_CUTOFF_REQUIRED' for r in result['targets']))
        self.assertTrue(all(r['freeze_receipt'] is None for r in manifest['artifacts']))

    def test_unfrozen_record_is_not_shared_as_official(self):
        seal = storage.seal
        def fail(path, record):
            if path.name == 'forecast.json' and record['target'] == '8306':
                raise OSError('private disk failure')
            return seal(path, record)
        with patch.object(storage, 'seal', side_effect=fail):
            run = self.execute()
        _, result, manifest = self.read(run)
        row = next(r for r in result['targets'] if r['target'] == '8306')
        self.assertEqual(row['freeze_status'], 'UNFROZEN')
        self.assertIsNone(row['probabilities'])

    def test_tampered_forecast_is_not_projected_as_frozen(self):
        run = self.raw_run(targets=['6857'])
        (Path(run['records'][0]['path']) / 'forecast.json').write_text('{}')
        report = sharing.export_run(run, store=self.store)
        result = json.loads(Path(report['result_json']).read_bytes())
        row = next(r for r in result['targets'] if r['target'] == '6857')
        self.assertEqual((row['freeze_status'], row['reason']), ('INVALID', 'CANONICAL_ARTIFACT_UNAVAILABLE'))
        self.assertIsNone(row['probabilities'])

    def test_wrong_observation_hash_does_not_publish_price(self):
        run = self.raw_run(targets=['6857'])
        report = sharing.export_run(run, store=self.store, observations={('6857', '0' * 64): 999.0})
        result = json.loads(Path(report['result_json']).read_bytes())
        self.assertIsNone(result['targets'][0]['fresh_price'])

    def test_shared_file_corruption_is_detected_without_new_folder(self):
        run = self.raw_run()
        report = sharing.export_run(run, store=self.store)
        Path(report['summary_md']).write_text('corrupted')
        with self.assertRaisesRegex(ValueError, 'EXISTING_RUN_CONFLICT'):
            sharing.export_run(run, store=self.store)
        self.assertEqual(len(list(Path(report['path']).parent.glob('official_forecast*'))), 1)

    def test_export_failure_warns_and_preserves_frozen_forecasts(self):
        with patch.object(sharing, 'export_run', side_effect=OSError('password=PRIVATE_SECRET')):
            run = self.execute()
        self.assertIn('LOCAL_RESULTS_EXPORT_FAILED', run['warnings'])
        self.assertNotIn('PRIVATE_SECRET', str(run))
        self.assertEqual(run['status'], 'RUN')
        for row in run['records']:
            self.assertEqual(storage.read_daily_forecast(row['path'])['freeze_status'], 'FROZEN')

    def test_measured_tool_requests_and_callback_counts_are_distinct(self):
        class Fetch:
            request_count = 7
            def __call__(inner, **kwargs):
                inner.request_count += 2
                return self.fetcher(**kwargs)
        self.write_registry()
        run = entry.run_daily(TARGET, Fetch(), store=self.store)
        _, result, _ = self.read(run)
        self.assertEqual(result['counts']['provider_request_count'], 12)
        self.assertEqual(result['counts']['provider_callback_count'], 6)

    def test_secret_references_are_redacted(self):
        for ref in ('https://provider.example/data?api_key=PRIVATE', '/home/someone/credentials.json', '../outside.json'):
            self.assertIsNone(sharing._reference(ref, self.root))
        self.assertIsNone(sharing._path(self.root / 'credentials' / 'token.json', self.root))

    def test_retry_counts_exclude_local_reads_and_distinguish_fallback(self):
        attempts = [dict(input='PRICE', target='6857', route=route, provider='TEST', attempt=n)
                    for route, n in [('a', 1), ('a', 2), ('b', 1)]]
        attempts += [dict(input='TABLE', target='6857', route='local', provider='LOCAL', attempt=2)]
        counts = sharing._counts(dict(attempts=attempts), None)
        self.assertEqual(counts['retry_count'], 1)
        self.assertEqual(counts['fallback_count'], 1)
        self.assertEqual(counts['provider_route_attempt_count'], 3)
        self.assertNotIn('secret_header', sharing._counts(dict(attempts=[]), {'secret_header': 'PRIVATE'}))

    def test_shadow_success_does_not_become_official_success_in_summary(self):
        self.shadow(list(self.official['required_inputs']))
        self.official['required_inputs'] += ['UNAVAILABLE']
        run = self.execute()
        _, result, _ = self.read(run)
        self.assertEqual(run['status'], 'RUN')
        self.assertEqual(result['status'], 'NOT_RUN')
        self.assertTrue(all(r['probabilities'] is None for r in result['targets']))

    def test_symlink_cannot_redirect_results_outside_repository(self):
        run = self.raw_run()
        (self.root / 'local_results').symlink_to(self.root / 'analysis', target_is_directory=True)
        with self.assertRaisesRegex(ValueError, 'SYMLINK_FORBIDDEN'):
            sharing.export_run(run, store=self.store)


if __name__ == '__main__':
    unittest.main()
