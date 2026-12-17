"""Generated fake market JSON only. Never use the default private input/output root."""
from contextlib import redirect_stdout, redirect_stderr
from dataclasses import replace
from datetime import date, timedelta
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import unittest
from unittest.mock import patch


def isolated_modules():
    names = ('synthetic_fixtures', 'pipeline_v3', 'private_json_loader', 'private_provisional')
    saved = {n: sys.modules.get(n) for n in names}
    loaded = []
    try:
        for name in names:
            spec = importlib.util.spec_from_file_location(name, Path(__file__).parent / (name + '.py'))
            module = importlib.util.module_from_spec(spec)
            sys.modules[name] = module
            spec.loader.exec_module(module)
            loaded.append(module)
        return loaded
    finally:
        for name, previous in saved.items():
            if previous is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = previous


_, math_pipeline, loader, private = isolated_modules()


class PrivateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.days = []
        day = date(2024, 8, 1)
        while day <= date(2026, 7, 31):
            if day.weekday() < 5:
                self.days.append(day.isoformat())
            day += timedelta(days=1)
        self.calendar = self.root / 'calendar.json'
        self.hashes = {str(self.calendar): self.write(self.calendar, self.days)}
        self.pairs, self.manifests = [], {}
        for group in range(4):
            folder = self.root / ('fake_group_' + str(group))
            folder.mkdir(mode=0o700)
            manifest_path = folder / 'manifest.json'
            self.manifests[manifest_path] = dict(
                status='COMPLETE', **dict.fromkeys(loader.FLAGS, False), available_at=None,
                start=self.days[0], end=self.days[-1], expected_sessions=self.days, files={})
        for index in range(10):
            manifest_path = list(self.manifests)[index % 4]
            code = str(99000 + index)
            path = manifest_path.parent / (code + '.json')
            rows = []
            for i, day in enumerate(self.days):
                if day >= '2026-04-01':
                    rows.append({'Date': day, 'Code': {'POISON': True}, 'C': 'SECRET_POISON',
                                 'AdjFactor': -999, 'ExRT': 'SECRET_POISON'})
                else:
                    c = 500 + index * 5 + (i % 17) * .2
                    rows.append(dict(Code=code, Date=day, O=c - .1, H=c + 1, L=c - 1,
                                     C=c, Vo=1000, AdjFactor=1, ExRT=None))
            self.manifests[manifest_path]['files'][path.name] = self.write(path, rows)
            self.pairs.append((manifest_path, path))
        self.refresh_manifests()

    def write(self, path, value):
        content = json.dumps(value, separators=(',', ':')).encode()
        path.write_bytes(content)
        path.chmod(0o600)
        return hashlib.sha256(content).hexdigest()

    def refresh_manifests(self):
        for path, value in self.manifests.items():
            self.hashes[str(path)] = self.write(path, value)

    def mutate(self, callback):
        manifest, raw = self.pairs[0]
        rows = json.loads(raw.read_bytes())
        callback(rows)
        self.manifests[manifest]['files'][raw.name] = self.write(raw, rows)
        self.refresh_manifests()

    def load(self):
        return loader.load_private(self.pairs, self.calendar, self.hashes, root_dir=self.root)

    def stopped(self):
        with self.assertRaisesRegex(loader.PrivateStop, '^PRIVATE_EXPERIMENT_STOP$'):
            self.load()

    def test_success_provenance_cutoff_and_flags(self):
        bars = self.load()
        self.assertEqual(len({b.symbol for b in bars}), 10)
        self.assertTrue(all(type(b) is loader.MarketBar and b.source == 'private_jquants' for b in bars))
        self.assertEqual(max(b.session for b in bars), date(2026, 3, 31))
        result = private.experiment(bars)
        self.assertEqual(result['authorization'], 'TRAIN_NOT_AUTHORIZED')
        self.assertEqual(result['source'], 'private_jquants')
        for flag in loader.FLAGS + ('real_model_qualified', 'real_trading', 'holdout_enters_math',
                                    'physical_holdout_unread'):
            self.assertIs(result[flag], False)
        self.assertTrue(result['json_full_file_parsed'])
        self.assertEqual(set(result['metrics']), {'five_day_reversal', 'ridge_r_cc', 'ridge_r_oc'})

    def test_official_calendar_envelope_supported_without_certifying_pit(self):
        record = dict(source='JQUANTS_OFFICIAL_CALENDAR_V2', candidate_only=True,
                      pit_verified=False, start='2024-08-01', end='2026-07-31',
                      sessions=self.days)
        self.hashes[str(self.calendar)] = self.write(self.calendar, record)
        self.assertTrue(self.load())
        for field, value in (('source', 'UNKNOWN'), ('candidate_only', False),
                             ('pit_verified', True), ('end', '2026-07-30')):
            updated = {**record, field: value}
            self.hashes[str(self.calendar)] = self.write(self.calendar, updated)
            self.stopped()

    def test_poison_holdout_has_no_future_influence(self):
        before = private.experiment(self.load())
        self.mutate(lambda rows: [r.update(C=['different', 1e99], Code=None)
                                 for r in rows if r['Date'] >= '2026-04-01'])
        self.assertEqual(before, private.experiment(self.load()))

    def test_holdout_dictionary_date_only_access(self):
        class DateOnly(dict):
            def __getitem__(self, key):
                if key != 'Date':
                    raise AssertionError('Non-Date holdout access')
                return super().__getitem__(key)
            def __iter__(self):
                raise AssertionError('Holdout iteration')
            def keys(self):
                raise AssertionError('Holdout keys')
        raw = self.pairs[0][1]
        rows = json.loads(raw.read_bytes())
        rows = [DateOnly(r) if r['Date'] >= '2026-04-01' else r for r in rows]
        bars = loader._slice(rows, raw.stem, [date.fromisoformat(s) for s in self.days])
        self.assertEqual(bars[-1].session, loader.CUTOFF)

    def test_nonstandard_json_nan_infinity_rejected(self):
        path = self.pairs[0][1]
        old = path.read_bytes()
        for injected in (b'NaN', b'Infinity', b'1e999'):
            with self.subTest(token=injected):
                path.write_bytes(old.replace(b'1000', injected, 1))
                self.manifests[self.pairs[0][0]]['files'][path.name] = hashlib.sha256(path.read_bytes()).hexdigest()
                self.refresh_manifests()
                self.stopped()
        path.write_bytes(old)
        self.manifests[self.pairs[0][0]]['files'][path.name] = hashlib.sha256(old).hexdigest()
        self.refresh_manifests()

    def test_full_byte_hash_including_holdout_required(self):
        path = self.pairs[0][1]
        path.write_bytes(path.read_bytes() + b' ')
        self.stopped()

    def test_manifest_and_calendar_digest_mismatch(self):
        for path in (self.calendar, self.pairs[0][0]):
            with self.subTest(kind=path.name):
                old = self.hashes[str(path)]
                self.hashes[str(path)] = '0' * 64
                self.stopped()
                self.hashes[str(path)] = old

    def test_all_four_flags_strict_false(self):
        manifest = self.manifests[self.pairs[0][0]]
        for flag in loader.FLAGS:
            for value in (True, 0, None, 'false'):
                manifest[flag] = value
                self.refresh_manifests()
                self.stopped()
            manifest[flag] = False
        self.refresh_manifests()
        self.assertTrue(self.load())

    def test_manifest_status_available_at_and_files(self):
        manifest = self.manifests[self.pairs[0][0]]
        for field, value in (('status', 'PARTIAL'), ('available_at', 'SECRET_POISON'),
                             ('files', {})):
            old = manifest[field]
            manifest[field] = value
            self.refresh_manifests()
            self.stopped()
            manifest[field] = old
        del manifest['available_at']
        self.refresh_manifests()
        self.stopped()

    def test_paths_traversal_external_and_symlink(self):
        original = self.pairs[0]
        for path in (self.root / '..' / self.root.name / original[1].relative_to(self.root),
                     Path('/outside/SECRET_POISON.json')):
            self.pairs[0] = (original[0], path)
            self.stopped()
        self.pairs[0] = original
        raw = original[1]
        moved = raw.with_suffix('.saved')
        raw.rename(moved)
        raw.symlink_to(moved)
        self.stopped()

    def test_directory_symlink_and_hardlink(self):
        original = self.pairs[0]
        link = self.root / 'alias'
        link.symlink_to(original[0].parent, target_is_directory=True)
        self.pairs[0] = (link / original[0].name, link / original[1].name)
        self.stopped()
        self.pairs[0] = original
        os.link(original[1], self.root / 'extra_link')
        self.stopped()

    def test_private_permissions_and_owner(self):
        raw = self.pairs[0][1]
        raw.chmod(0o644)
        self.stopped()
        raw.chmod(0o600)
        raw.parent.chmod(0o755)
        self.stopped()
        raw.parent.chmod(0o700)
        with patch.object(loader.os, 'getuid', return_value=os.getuid() + 1):
            self.stopped()

    def test_max_file_size(self):
        with patch.object(loader, 'MAX_BYTES', 32):
            self.stopped()

    def test_raw_validation_and_review_stops(self):
        raw = self.pairs[0][1]
        original = json.loads(raw.read_bytes())
        for field, value in (('C', float('nan')), ('O', float('inf')), ('H', 1),
                             ('Vo', 1.5), ('Vo', True), ('AdjFactor', .5),
                             ('ExRT', 0), ('Code', 'wrong'), ('C', -1)):
            self.mutate(lambda rows, f=field, v=value: rows[0].update({f: v}))
            self.stopped()
            self.manifests[self.pairs[0][0]]['files'][raw.name] = self.write(raw, original)
            self.refresh_manifests()

    def test_gap_threshold_is_review_stop(self):
        self.mutate(lambda rows: rows[1].update(O=625., H=626., L=624., C=625.))
        self.stopped()  # Exactly 25% against previous 500 close.

    def test_calendar_missing_duplicate_and_order(self):
        raw = self.pairs[0][1]
        original = json.loads(raw.read_bytes())
        for change in (lambda rows: rows.pop(2), lambda rows: rows.insert(1, rows[0]),
                       lambda rows: rows.reverse()):
            self.mutate(change)
            self.stopped()
            self.manifests[self.pairs[0][0]]['files'][raw.name] = self.write(raw, original)
            self.refresh_manifests()

    def test_calendar_declaration_mismatch(self):
        self.hashes[str(self.calendar)] = self.write(self.calendar, self.days[:5] + self.days[6:])
        self.stopped()

    def test_exact_boundaries_and_no_april_label(self):
        rows = private.build_private_rows(self.load())
        train, val = private.split_rows(rows)
        self.assertEqual((min(r.asof for r in train), max(r.asof for r in train)),
                         (date(2024, 11, 18), date(2025, 10, 30)))
        self.assertEqual(max(r.label_day for r in train), date(2025, 10, 31))
        self.assertEqual((min(r.asof for r in val), max(r.asof for r in val)),
                         (date(2025, 11, 4), date(2026, 3, 30)))
        self.assertEqual(max(r.label_day for r in rows), loader.CUTOFF)
        self.assertEqual(min(r.asof for r in rows), date.fromisoformat(self.days[60]))
        bars = self.load()
        with self.assertRaises(loader.PrivateStop):
            private.build_private_rows(bars + [replace(bars[-1], session=date(2026, 4, 1))])

    def test_validation_cannot_change_train_scaler_or_fit(self):
        bars = self.load()
        train, _ = private.split_rows(private.build_private_rows(bars))
        changed = [replace(b, close=b.close * 1.01) if b.session >= date(2025, 11, 4)
                   else b for b in bars]
        train2, _ = private.split_rows(private.build_private_rows(changed))
        self.assertEqual(private.fit_ridge(train), private.fit_ridge(train2))

    def test_private_daily_volume_below_two_lots_refused(self):
        row = private.split_rows(private.build_private_rows(self.load()))[1][0]
        altered = replace(row, next_bar=replace(row.next_bar, volume=100))
        self.assertEqual(math_pipeline.execute(altered, 150000)[1],
                         'NO_FILL_INSUFFICIENT_DAILY_VOLUME')

        row = private.split_rows(private.build_private_rows(self.load()))[1][0]
        for change, status in ((dict(high=500., low=500.), 'NO_FILL_SINGLE_PRICE'),
                               (dict(volume=0), 'NO_FILL_ZERO_VOLUME'),
                               (dict(open=1800.), 'NO_FILL_FUNDING')):
            altered = replace(row, next_bar=replace(row.next_bar, **change))
            self.assertEqual(math_pipeline.execute(altered, 150000)[1], status)

    def test_private_atomic_output_and_rerun_refused(self):
        root = self.root / 'outputs'
        private.write_report('test_id', {'private': True}, output_root=root)
        report = root / 'test_id/report.json'
        self.assertEqual(json.loads(report.read_bytes()), {'private': True})
        for path in (root, root / 'test_id'):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(report.stat().st_mode), 0o600)
        self.assertEqual(list(report.parent.iterdir()), [report])
        with self.assertRaises(loader.PrivateStop):
            private.write_report('test_id', {'private': False}, output_root=root)
        self.assertEqual(json.loads(report.read_bytes()), {'private': True})

    def test_output_unsafe_paths_and_permissions(self):
        root = self.root / 'outputs'
        root.mkdir(mode=0o755)
        with self.assertRaises(loader.PrivateStop):
            private.write_report('test', {}, output_root=root)
        root.chmod(0o700)
        for run_id in ('../escape', '/absolute', 'bad/child'):
            with self.assertRaises(loader.PrivateStop):
                private.write_report(run_id, {}, output_root=root)
        link = self.root / 'output_alias'
        link.symlink_to(root, target_is_directory=True)
        with self.assertRaises(loader.PrivateStop):
            private.write_report('test', {}, output_root=link)

    def test_cli_requires_both_opt_ins_without_reading(self):
        for args in ([], ['--execute'], ['--personal-private-research'],
                     ['--unknown', 'SECRET_POISON']):
            out, err = io.StringIO(), io.StringIO()
            with patch.object(private, 'load_private', side_effect=AssertionError('NO_READ')) as load:
                with redirect_stdout(out), redirect_stderr(err):
                    self.assertEqual(private.main(args), 1)
                load.assert_not_called()
            self.assertEqual(out.getvalue(), 'PRIVATE_EXPERIMENT_STOP\n')
            self.assertEqual(err.getvalue(), '')

    def test_cli_success_and_failure_output_has_no_secrets(self):
        args = ['--execute', '--personal-private-research', '--calendar', str(self.calendar),
                '--id', 'fake_run']
        for manifest, raw in self.pairs:
            args.extend(['--pair', str(manifest), str(raw)])
        for path, digest in self.hashes.items():
            args.extend(['--sha256', path, digest])
        with patch.object(loader, 'ROOT', self.root), patch.object(private, 'OUTPUT_ROOT', self.root / 'outputs'):
            for expected in ('PRIVATE_EXPERIMENT_COMPLETE\n', 'PRIVATE_EXPERIMENT_STOP\n'):
                out, err = io.StringIO(), io.StringIO()
                with redirect_stdout(out), redirect_stderr(err):
                    result = private.main(args)
                self.assertEqual(out.getvalue(), expected)
                self.assertEqual(err.getvalue(), '')
                self.assertEqual(result, int('STOP' in expected))

    def test_error_does_not_expose_source_details(self):
        self.mutate(lambda rows: rows[0].update(Date='SECRET_POISON'))
        self.stopped()

    def test_no_network_credentials_or_production_imports(self):
        import ast
        allowed = {'argparse', 'dataclasses', 'datetime', 'hashlib', 'json', 'math', 'os',
                   'pathlib', 're', 'stat', 'secrets', 'private_json_loader', 'pipeline_v3'}
        for name in ('private_json_loader.py', 'private_provisional.py'):
            tree = ast.parse((Path(__file__).parent / name).read_text())
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    self.assertTrue(all(n.name in allowed for n in node.names))
                if isinstance(node, ast.ImportFrom):
                    self.assertIn(node.module, allowed)


if __name__ == '__main__':
    unittest.main()
