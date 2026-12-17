"""Offline v2 contracts, adversarial input and immutable-source boundaries."""
import contextlib
import copy
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'scripts/personal_shadow_profile_v2.py'
SAMPLES = ROOT / 'examples/personal_shadow_profiles_v2'
spec = importlib.util.spec_from_file_location('shadow_v2', SCRIPT)
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


class ProfileV2Tests(unittest.TestCase):
    def setUp(self):
        self.registry = m.read_registry()
        self.profile = m.read_profile(str(SAMPLES / 'multi_factor.json'))
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'private-secret.json'

    def invalid_profile(self):
        with self.assertRaises(m.InvalidProfile):
            m.validate(self.profile, self.registry)

    def invalid_registry(self):
        with self.assertRaises(m.InvalidProfile):
            m.validate_registry(self.registry)

    def cli(self, *args):
        out = subprocess.run([sys.executable, '-B', str(SCRIPT), *map(str, args)],
                             capture_output=True, text=True, timeout=5,
                             env={**os.environ, 'PYTHONDONTWRITEBYTECODE': '1'})
        self.assertEqual(out.stderr, '')
        self.assertLessEqual(len(out.stdout.encode()), m.MAX_OUTPUT_BYTES)
        return out.returncode, json.loads(out.stdout), out.stdout

    def raw_rejected(self, raw, limit=m.PROFILE_MAX_BYTES):
        self.path.write_bytes(raw)
        with self.assertRaises(m.InvalidProfile):
            m.read_json(str(self.path), limit)

    def test_samples_both_modes(self):
        for path in sorted(SAMPLES.glob('*.json')):
            for mode in ('--validate', '--preview'):
                code, result, _ = self.cli('--profile', path, mode)
                self.assertEqual(code, 0)
                self.assertEqual(result['validation_status'], 'VALID')

    def test_validate_only(self):
        self.assertEqual(self.cli('--profile', SAMPLES/'chart_news.json', '--validate')[1],
                         {'validation_status': 'VALID'})

    def test_list_factors(self):
        code, result, _ = self.cli('--list-factors')
        self.assertEqual(code, 0)
        self.assertEqual({f['id'] for f in result['factors']},
                         m.validate_registry(self.registry))
        self.assertTrue(all(f['readiness'] == 'NOT_READY' for f in result['factors']))

    def test_new_synthetic_factor_without_code_changes(self):
        self.registry['factors'].append(dict(id='sentiment_social', name='公開反応', category='INFORMATION'))
        self.profile['prediction_weights'] = {'sentiment_social': 100}
        m.validate(self.profile, self.registry)
        out = m.preview(self.profile, self.registry)
        self.assertEqual(out['prediction_weights'], {'sentiment_social': 100})
        self.assertEqual(out['factor_selection']['sentiment_social']['prediction_readiness'], 'NOT_READY')
        self.assertFalse(out['factor_selection']['sentiment_social']['prediction_selected'])
        self.assertFalse(out['forecast_generated'])
        self.assertIsNone(out['per_user_probabilities'])
        self.assertIn('sentiment_social', {f['id'] for f in m.list_factors(self.registry)['factors']})

    def test_unknown_factor(self):
        self.profile['prediction_weights'] = {'tecnical': 100}
        self.invalid_profile()

    def test_unknown_zero_factor(self):
        self.profile['display_priorities']['typo'] = 0
        self.invalid_profile()

    def test_group_keys_differ(self):
        self.profile['prediction_weights'] = {'technical': 100}
        self.profile['display_priorities'] = {'news': 100}
        out = m.preview(self.profile, self.registry)
        self.assertEqual(out['prediction_weights'], {'technical': 100})
        self.assertEqual(out['display_priorities'], {'news': 100})
        self.assertFalse(out['factor_selection']['news']['prediction_requested'])

    def test_independent_groups(self):
        before = m.preview(self.profile, self.registry)
        self.profile['display_priorities'] = {'news': 100}
        after = m.preview(self.profile, self.registry)
        self.assertEqual(before['prediction_weights'], after['prediction_weights'])
        self.profile['prediction_weights'] = {'volume': 100}
        self.assertEqual(after['display_priorities'], m.preview(self.profile, self.registry)['display_priorities'])

    def test_zero_preserved(self):
        self.profile['prediction_weights'] = {'news': 100, 'macro': 0}
        self.assertEqual(m.preview(self.profile, self.registry)['prediction_weights'], self.profile['prediction_weights'])

    def test_empty_groups(self):
        for field in ('prediction_weights', 'display_priorities'):
            self.profile[field] = {}
            self.invalid_profile()

    def test_zero_sum(self):
        self.profile['prediction_weights'] = {'news': 0}
        self.invalid_profile()

    def test_both_sums(self):
        for field in ('prediction_weights', 'display_priorities'):
            for value in (99, 101):
                p = copy.deepcopy(self.profile)
                p[field] = {'news': 50, 'technical': value-50}
                with self.assertRaises(m.InvalidProfile):
                    m.validate(p, self.registry)

    def test_bool_weights(self):
        for value in (True, False):
            self.profile['prediction_weights'] = {'news': value, 'technical': 100-int(value)}
            self.invalid_profile()

    def test_float_weights(self):
        self.profile['prediction_weights'] = {'news': 100.0}
        self.invalid_profile()

    def test_bad_weight_types(self):
        for value in ('100', None, [], {}):
            self.profile['display_priorities'] = {'news': value}
            self.invalid_profile()

    def test_weight_range(self):
        for value in (-1, 101):
            self.profile['prediction_weights'] = {'news': value, 'technical': 100-value}
            self.invalid_profile()

    def test_missing_keys(self):
        for key in self.profile:
            p = copy.deepcopy(self.profile)
            del p[key]
            with self.assertRaises(m.InvalidProfile):
                m.validate(p, self.registry)
        del self.profile['selection']['horizon']
        self.invalid_profile()

    def test_extra_keys(self):
        for field in (None, 'selection'):
            p = copy.deepcopy(self.profile)
            (p if field is None else p[field])['secret'] = 'DO_NOT_ECHO'
            with self.assertRaises(m.InvalidProfile):
                m.validate(p, self.registry)

    def test_invalid_objects(self):
        for field in ('prediction_weights', 'display_priorities', 'selection'):
            for value in ([], None, True, 'secret'):
                p = copy.deepcopy(self.profile)
                p[field] = value
                with self.assertRaises(m.InvalidProfile):
                    m.validate(p, self.registry)

    def test_root_types(self):
        for value in ([], None, True, 100, 'secret'):
            with self.assertRaises(m.InvalidProfile):
                m.validate(value, self.registry)

    def test_profile_id(self):
        for value in ('', 'a'*81, '../secret', 'bad\n', 'a_b', None, False):
            self.profile['profile_id'] = value
            self.invalid_profile()

    def test_versions(self):
        self.profile['schema_version'] = 'personal-shadow-profile-v1'
        self.invalid_profile()
        self.registry['schema_version'] = 'bad'
        self.invalid_registry()

    def test_selection_enums(self):
        for key in self.profile['selection']:
            p = copy.deepcopy(self.profile)
            p['selection'][key] = 'invalid'
            with self.assertRaises(m.InvalidProfile):
                m.validate(p, self.registry)

    def test_risk_and_horizon_report(self):
        for risk in ('LOW', 'MEDIUM', 'HIGH'):
            self.profile['selection']['risk_tolerance'] = risk
            out = m.preview(self.profile, self.registry)
            self.assertEqual(out['selection']['risk_tolerance'], risk)
            self.assertEqual(out['selection']['horizon'], '1D_INTRADAY')
            self.assertEqual(out['selection_status'], 'CONFIGURATION_ONLY')

    def test_scope(self):
        out = m.preview(self.profile, self.registry)
        self.assertEqual(out['actual_scope_status'], 'UNSUPPORTED_ACTUAL_SCOPE')
        self.profile['selection']['universe'] = 'CORE6'
        self.assertEqual(m.preview(self.profile, self.registry)['actual_scope_status'], 'CONFIGURATION_ONLY')

    def test_missing_policies(self):
        for value, status in [('REPORT_UNAVAILABLE', 'UNAVAILABLE'), ('HOLD_PERSONAL_PREDICTION', 'HELD')]:
            self.profile['missing_policy'] = value
            self.assertEqual(m.preview(self.profile, self.registry)['missing_policy_status'], status)
        for value in ('AUTO_REWEIGHT', [], None, False):
            self.profile['missing_policy'] = value
            self.invalid_profile()

    def test_all_factors_100_not_ready(self):
        for factor in m.validate_registry(self.registry):
            self.profile['prediction_weights'] = {factor: 100}
            out = m.preview(self.profile, self.registry)
            for flag in ('forecast_generated', 'official_mutated', 'auto_reweighted'):
                self.assertIs(out[flag], False)
            self.assertIsNone(out['per_user_probabilities'])
            self.assertEqual(out['configuration_status'], 'CONFIGURED_ONLY')
            self.assertTrue(all(s == 'NOT_READY' for s in out['unavailable_prediction_factors'].values()))

    def test_warnings_for_both_groups(self):
        out = m.preview(self.profile, self.registry)
        for field in ('prediction_weights', 'display_priorities'):
            for factor, weight in self.profile[field].items():
                if weight:
                    self.assertIn(factor.upper()+'_'+field.upper()+'_FACTOR_NOT_READY', out['warnings'])

    def test_duplicate_registry_ids(self):
        self.registry['factors'].append(copy.deepcopy(self.registry['factors'][0]))
        self.invalid_registry()

    def test_registry_ready_injection(self):
        for key in ('ready', 'readiness', 'module', 'adapter', 'capabilities'):
            r = copy.deepcopy(self.registry)
            r['factors'][0][key] = True
            with self.assertRaises(m.InvalidProfile):
                m.preview(self.profile, r)

    def test_registry_top_level_extra(self):
        self.registry['ready'] = True
        self.invalid_registry()

    def test_registry_missing(self):
        del self.registry['factors'][0]['name']
        self.invalid_registry()

    def test_registry_factor_ids(self):
        for value in ('A', '_a', 'a-b', 'a'*41, 'a\n', '', None, False):
            self.registry['factors'][0]['id'] = value
            self.invalid_registry()

    def test_registry_factor_id_boundary(self):
        self.registry['factors'][0]['id'] = 'a'+'0_'*19+'z'
        m.validate_registry(self.registry)

    def test_registry_labels(self):
        for value in ('', ' ', '\n', 'a'*81, None, [], '\ud800'):
            self.registry['factors'][0]['name'] = value
            self.invalid_registry()

    def test_registry_count(self):
        self.registry['factors'] = [dict(id='f_'+str(i), name='Factor', category='CUSTOM') for i in range(32)]
        m.validate_registry(self.registry)
        self.registry['factors'].append(dict(id='extra', name='Extra', category='CUSTOM'))
        self.invalid_registry()
        self.registry['factors'] = []
        self.invalid_registry()

    def test_registry_types(self):
        for value in (None, {}, True, 'secret'):
            self.registry['factors'] = value
            self.invalid_registry()

    def test_duplicate_json_keys(self):
        for raw in (b'{"a":1,"a":2}', b'{"factors":[{"id":"x","id":"y"}]}'):
            self.raw_rejected(raw)
            self.raw_rejected(raw, m.REGISTRY_MAX_BYTES)

    def test_nonfinite_json(self):
        for value in (b'NaN', b'Infinity', b'-Infinity'):
            self.raw_rejected(b'{"value":'+value+b'}')

    def test_malformed_json(self):
        for raw in (b'{', b'{}{}', b'', b'\xff', b'\xef\xbb\xbf{}', b'['*2000):
            self.raw_rejected(raw)

    def test_malicious_json_is_inert(self):
        self.path.write_text('{"module":"os.system", "code":"touch /tmp/never-run-shadow"}')
        value = m.read_profile(str(self.path))
        with self.assertRaises(m.InvalidProfile):
            m.validate_registry(value)
        with self.assertRaises(m.InvalidProfile):
            m.validate(value, self.registry)

    def test_path_traversal(self):
        self.path.write_text('{}')
        for path in (str(self.path.parent/'..'/self.path.parent.name/self.path.name), '', '\x00'):
            with self.assertRaises(m.InvalidProfile):
                m.read_profile(path)

    def test_symlink_and_parent(self):
        real = self.path.parent/'real'
        real.mkdir()
        target = real/'input.json'
        target.write_text('{}')
        self.path.symlink_to(target)
        link = self.path.parent/'linked'
        link.symlink_to(real, target_is_directory=True)
        for path in (self.path, link/'input.json'):
            for limit in (m.PROFILE_MAX_BYTES, m.REGISTRY_MAX_BYTES):
                with self.assertRaises(m.InvalidProfile):
                    m.read_json(str(path), limit)

    def test_hardlink(self):
        target = self.path.parent/'target'
        target.write_text('{}')
        os.link(target, self.path)
        for limit in (m.PROFILE_MAX_BYTES, m.REGISTRY_MAX_BYTES):
            with self.assertRaises(m.InvalidProfile):
                m.read_json(str(self.path), limit)

    def test_size_limits(self):
        for limit in (m.PROFILE_MAX_BYTES, m.REGISTRY_MAX_BYTES):
            self.raw_rejected(b' '*(limit+1), limit)
            self.path.write_bytes(b'{}'+b' '*(limit-2))
            self.assertEqual(m.read_json(str(self.path), limit), {})

    def test_missing_directory_fifo(self):
        for path in (self.path, self.path.parent):
            with self.assertRaises(m.InvalidProfile):
                m.read_profile(str(path))
        os.mkfifo(self.path)
        with self.assertRaises(m.InvalidProfile):
            m.read_profile(str(self.path))

    def test_changed_file(self):
        self.path.write_text(json.dumps(self.profile))
        original = m.os.read
        def change(fd, size):
            data = original(fd, size)
            self.path.write_text('{}')
            return data
        with mock.patch.object(m.os, 'read', side_effect=change):
            with self.assertRaises(m.InvalidProfile):
                m.read_profile(str(self.path))

    def test_registry_cli_invalid_is_safe(self):
        self.path.write_text('{"private-secret":NaN}')
        with mock.patch.object(m, 'REGISTRY_PATH', self.path):
            stream = io.StringIO()
            with contextlib.redirect_stdout(stream):
                self.assertEqual(m.main(['--list-factors']), 2)
        self.assertNotIn('private-secret', stream.getvalue())
        json.loads(stream.getvalue())

    def test_cli_arguments(self):
        for args in ((), ('--preview',), ('--registry', 'private-secret', '--list-factors'),
                     ('--list-factors', '--profile', 'private-secret'), ('--help', '--profile', 'private-secret'),
                     ('--list-factors', '--preview'), ('--lis',), ('--secret=private-secret',)):
            code, out, text = self.cli(*args)
            self.assertEqual(code, 2)
            self.assertEqual(set(out), {'validation_status', 'error_code'})
            self.assertNotIn('private-secret', text)

    def test_cli_error_privacy(self):
        self.path.write_text(json.dumps(dict(self.profile, secret='DO_NOT_ECHO')))
        code, _, text = self.cli('--profile', self.path, '--preview')
        self.assertEqual(code, 2)
        for value in ('DO_NOT_ECHO', 'private-secret', self.temp.name):
            self.assertNotIn(value, text)

    def test_profile_id_private(self):
        self.profile['profile_id'] = 'private-secret'
        self.assertNotIn('private-secret', json.dumps(m.preview(self.profile, self.registry)))

    def test_no_writes_or_input_mutation(self):
        original_profile = copy.deepcopy(self.profile)
        original_registry = copy.deepcopy(self.registry)
        self.path.write_text(json.dumps(self.profile))
        paths = [self.path, m.REGISTRY_PATH, *SAMPLES.glob('*.json')]
        def snapshot():
            return {str(p): (hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_mtime_ns) for p in paths}
        before = snapshot()
        files = list(self.path.parent.iterdir())
        for mode in ('--preview', '--validate'):
            self.assertEqual(self.cli('--profile', self.path, mode)[0], 0)
        self.assertEqual(self.cli('--list-factors')[0], 0)
        m.preview(self.profile, self.registry)
        m.list_factors(self.registry)
        self.assertEqual(original_profile, self.profile)
        self.assertEqual(original_registry, self.registry)
        self.assertEqual(before, snapshot())
        self.assertEqual(files, list(self.path.parent.iterdir()))

    def test_help_json(self):
        self.assertTrue(self.cli('--help')[1]['read_only'])

    def test_stable_output(self):
        args = ('--profile', SAMPLES/'multi_factor.json', '--preview')
        self.assertEqual(self.cli(*args)[2], self.cli(*args)[2])

    def test_schema_contract(self):
        schema = json.loads((ROOT/'config/personal_shadow_profile_v2.schema.json').read_text())
        self.assertEqual(schema['properties']['schema_version']['const'], m.VERSION)
        self.assertFalse(schema['additionalProperties'])
        self.assertEqual(set(schema['required']), set(schema['properties']))
        for field in ('prediction_weights', 'display_priorities'):
            group = schema['properties'][field]
            self.assertNotIn('properties', group)
            self.assertEqual(group['additionalProperties']['type'], 'integer')
            self.assertEqual(group['maxProperties'], 32)

    def test_private_directory_gitignored(self):
        out = subprocess.run(['git', 'check-ignore', 'local_results/personal_shadow_profiles/probe.json'],
                             cwd=ROOT, capture_output=True, text=True, timeout=5)
        self.assertEqual(out.returncode, 0)


if __name__ == '__main__':
    unittest.main()
