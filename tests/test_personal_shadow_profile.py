"""Offline contract and CLI boundary tests, all writable inputs are temporary."""
import copy
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'scripts/personal_shadow_profile.py'
SAMPLES = ROOT / 'examples/personal_shadow_profiles'
spec = importlib.util.spec_from_file_location('personal_shadow_profile', SCRIPT)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class ProfileTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'private-secret-token.json'
        self.profile = json.loads((SAMPLES / 'balanced.json').read_text())

    def cli(self, value=None, raw=None, path=None, mode='--preview', extra=()):
        if path is None:
            self.path.write_bytes(raw if raw is not None else json.dumps(
                self.profile if value is None else value).encode())
            path = self.path
        result = subprocess.run([sys.executable, '-B', str(SCRIPT), '--profile',
                                 str(path), mode, *extra], capture_output=True, text=True,
                                env={**os.environ, 'PYTHONDONTWRITEBYTECODE': '1'}, timeout=5)
        self.assertEqual(result.stderr, '')
        return result.returncode, json.loads(result.stdout), result.stdout

    def invalid(self, value=None, raw=None, **kwargs):
        code, output, text = self.cli(value, raw, **kwargs)
        self.assertEqual(code, 2)
        self.assertEqual(output['validation_status'], 'INVALID')
        self.assertEqual(set(output), {'validation_status', 'error_code'})
        self.assertNotIn('private-secret-token', text)
        self.assertNotIn(self.temp.name, text)

    def test_samples(self):
        for name in ('balanced', 'news_focus', 'chart_focus'):
            for mode in ('--validate', '--preview'):
                with self.subTest(name=name, mode=mode):
                    code, output, _ = self.cli(path=SAMPLES / (name + '.json'), mode=mode)
                    self.assertEqual(code, 0)
                    self.assertEqual(output['validation_status'], 'VALID')

    def test_validate_only(self):
        self.assertEqual(self.cli(mode='--validate')[1], {'validation_status': 'VALID'})

    def test_independent_display(self):
        initial = module.preview(self.profile)
        self.profile['display_priorities'] = dict(technical=0, news=100, fundamental=0)
        changed = module.preview(self.profile)
        self.assertEqual(initial['prediction_weights'], changed['prediction_weights'])
        self.assertNotEqual(initial['display_priorities'], changed['display_priorities'])

    def test_independent_prediction(self):
        initial = module.preview(self.profile)
        self.profile['prediction_weights'] = dict(technical=0, news=0, fundamental=100)
        changed = module.preview(self.profile)
        self.assertEqual(initial['display_priorities'], changed['display_priorities'])
        self.assertEqual(changed['prediction_weights'], self.profile['prediction_weights'])

    def test_prediction_sum(self):
        self.profile['prediction_weights']['news'] = 0
        self.invalid(self.profile)

    def test_display_sum(self):
        self.profile['display_priorities']['news'] = 0
        self.invalid(self.profile)

    def test_bool_weight(self):
        self.profile['prediction_weights'] = dict(technical=True, news=99, fundamental=0)
        self.invalid(self.profile)

    def test_string_weight(self):
        self.profile['display_priorities']['news'] = '40'
        self.invalid(self.profile)

    def test_null_weight(self):
        self.profile['prediction_weights']['news'] = None
        self.invalid(self.profile)

    def test_float_weight(self):
        self.profile['prediction_weights']['news'] = 33.0
        self.invalid(self.profile)

    def test_out_of_range(self):
        for n in (-1, 101):
            self.profile['prediction_weights']['news'] = n
            self.invalid(self.profile)

    def test_non_finite(self):
        for value in (b'NaN', b'Infinity', b'-Infinity'):
            self.invalid(raw=json.dumps(self.profile).encode().replace(b'34', value, 1))

    def test_duplicate_root(self):
        raw = json.dumps(self.profile)
        self.invalid(raw=(raw[:-1] + ',"profile_id":"secret"}').encode())

    def test_duplicate_nested(self):
        self.invalid(raw=json.dumps(self.profile).replace('"technical": 34',
                         '"technical": 34,"technical":34').encode())

    def test_invalid_json(self):
        for raw in (b'{', b'{} {}', b'', b'\xff', b'\xef\xbb\xbf{}'):
            self.invalid(raw=raw)

    def test_invalid_root(self):
        for raw in (b'null', b'[]', b'"secret"', b'true', b'100'):
            self.invalid(raw=raw)

    def test_extra_properties_every_object(self):
        for field in (None, 'prediction_weights', 'display_priorities', 'selection'):
            p = copy.deepcopy(self.profile)
            (p if field is None else p[field])['secret_token'] = 'NEVER_ECHO_CREDENTIAL'
            code, _, text = self.cli(p)
            self.assertEqual(code, 2)
            self.assertNotIn('NEVER_ECHO_CREDENTIAL', text)
            self.assertNotIn('secret_token', text)

    def test_missing_properties_every_object(self):
        for field in (None, 'prediction_weights', 'display_priorities', 'selection'):
            p = copy.deepcopy(self.profile)
            obj = p if field is None else p[field]
            del obj[next(iter(obj))]
            self.invalid(p)

    def test_bad_nested_types(self):
        for field in ('prediction_weights', 'display_priorities', 'selection'):
            for value in (None, [], 'secret', True):
                p = copy.deepcopy(self.profile)
                p[field] = value
                self.invalid(p)

    def test_bad_slug(self):
        for value in ('日本語', 'a_b', '-a', 'a-', 'a--b', '', 'a\n', '../secret', None, True):
            self.profile['profile_id'] = value
            self.invalid(self.profile)

    def test_version(self):
        self.profile['schema_version'] = 'v2'
        self.invalid(self.profile)

    def test_selection_invalid(self):
        for key in self.profile['selection']:
            for value in ('INVALID', None, True, []):
                p = copy.deepcopy(self.profile)
                p['selection'][key] = value
                self.invalid(p)

    def test_all_risks(self):
        for value in ('LOW', 'MEDIUM', 'HIGH'):
            self.profile['selection']['risk_tolerance'] = value
            self.assertEqual(self.cli()[0], 0)

    def test_scanner_scope(self):
        self.profile['selection']['universe'] = 'SCANNER500'
        out = self.cli()[1]
        self.assertEqual(out['actual_scope_status'], 'UNSUPPORTED_ACTUAL_SCOPE')
        self.assertIn('SCANNER500_ACTUAL_SCOPE_UNSUPPORTED', out['warnings'])
        self.assertFalse(out['forecast_generated'])

    def test_missing_policy(self):
        for policy in ('REPORT_UNAVAILABLE', 'HOLD_PERSONAL_PREDICTION'):
            self.profile['missing_policy'] = policy
            out = self.cli()[1]
            self.assertEqual(out['missing_policy'], policy)
            self.assertFalse(out['forecast_generated'])
        self.profile['missing_policy'] = 'AUTO_REWEIGHT'
        self.invalid(self.profile)

    def test_symlink(self):
        target = Path(self.temp.name) / 'target.json'
        target.write_text(json.dumps(self.profile))
        self.path.symlink_to(target)
        self.invalid(path=self.path)

    def test_symlink_parent(self):
        directory = Path(self.temp.name) / 'real'
        directory.mkdir()
        (directory / 'profile.json').write_text(json.dumps(self.profile))
        link = Path(self.temp.name) / 'linked'
        link.symlink_to(directory, target_is_directory=True)
        self.invalid(path=link / 'profile.json')

    def test_hardlink(self):
        target = Path(self.temp.name) / 'target.json'
        target.write_text(json.dumps(self.profile))
        os.link(target, self.path)
        self.invalid(path=self.path)

    def test_oversize(self):
        self.invalid(raw=b' ' * (16384 + 1))

    def test_exact_size(self):
        raw = json.dumps(self.profile).encode()
        self.assertEqual(self.cli(raw=raw + b' ' * (16384-len(raw)))[0], 0)

    def test_missing_file(self):
        self.invalid(path=self.path)

    def test_directory_and_fifo(self):
        self.invalid(path=Path(self.temp.name))
        os.mkfifo(self.path)
        self.invalid(path=self.path)

    def test_no_mutation(self):
        self.path.write_text(json.dumps(self.profile))
        before = self.path.read_bytes()
        metadata = self.path.stat()
        directory_before = sorted(Path(self.temp.name).iterdir())
        for mode in ('--preview', '--validate'):
            self.assertEqual(self.cli(path=self.path, mode=mode)[0], 0)
        self.assertEqual(before, self.path.read_bytes())
        self.assertEqual(metadata.st_mtime_ns, self.path.stat().st_mtime_ns)
        self.assertEqual(directory_before, sorted(Path(self.temp.name).iterdir()))
        original = copy.deepcopy(self.profile)
        module.preview(self.profile)
        self.assertEqual(self.profile, original)

    def test_no_invented_probabilities(self):
        for factor in module.FACTORS:
            self.profile['prediction_weights'] = {k: 100 if k == factor else 0 for k in module.FACTORS}
            out = self.cli()[1]
            self.assertFalse(out['forecast_generated'])
            self.assertFalse(out['official_mutated'])
            self.assertIsNone(out['per_user_probabilities'])
            self.assertEqual(out['configuration_status'], 'CONFIGURED_ONLY')
            self.assertEqual(out['unavailable_prediction_factors'], {k:'NOT_READY' for k in module.FACTORS})

    def test_missing_factors_not_reweighted(self):
        out = self.cli()[1]
        self.assertEqual(out['prediction_weights'], self.profile['prediction_weights'])
        self.assertFalse(out['auto_reweighted'])
        for factor in ('NEWS', 'FUNDAMENTAL'):
            self.assertIn(factor + '_PREDICTION_FACTOR_NOT_READY', out['warnings'])

    def test_secret_safe_arguments(self):
        self.invalid(extra=('--secret=NEVER_ECHO_CREDENTIAL',))
        self.assertNotIn('NEVER_ECHO_CREDENTIAL', self.cli(extra=('--secret=NEVER_ECHO_CREDENTIAL',))[2])
        self.invalid(extra=('--validate',))

    def test_stable_output(self):
        self.assertEqual(self.cli()[2], self.cli()[2])

    def test_schema_structure(self):
        schema = json.loads((ROOT / 'config/personal_shadow_profile.schema.json').read_text())
        def check(obj):
            if isinstance(obj, dict):
                if obj.get('type') == 'object':
                    self.assertIs(obj['additionalProperties'], False)
                    self.assertEqual(set(obj['required']), set(obj['properties']))
                for value in obj.values():
                    check(value)
            elif isinstance(obj, list):
                for value in obj:
                    check(value)
        check(schema)
        self.assertEqual(schema['properties']['schema_version']['const'], module.VERSION)

    def test_changed_file_rejected(self):
        self.path.write_text(json.dumps(self.profile))
        real_read = module.os.read
        def changing_read(fd, size):
            result = real_read(fd, size)
            self.path.write_bytes(b'{}')
            return result
        with mock.patch.object(module.os, 'read', side_effect=changing_read):
            with self.assertRaises(module.InvalidProfile):
                module.read_profile(str(self.path))


if __name__ == '__main__':
    unittest.main()
