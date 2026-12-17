"""Synthetic offline proposals, immutable inputs, private exclusive output."""
import contextlib
import copy
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).absolute().parents[1]
spec = importlib.util.spec_from_file_location('proposals', ROOT / 'scripts/personal_shadow_proposals.py')
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


class ProposalTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.current = self.root / 'secret-current.json'
        self.candidate = self.root / 'secret-candidate.json'
        samples = ROOT / 'examples/personal_shadow_profiles_v2'
        self.current.write_bytes((samples / 'chart_news.json').read_bytes())
        self.candidate.write_bytes((samples / 'multi_factor.json').read_bytes())
        self.outdir = self.root / 'local_results/personal_shadow_proposals'
        self.output = self.outdir / 'proposal.json'
        self.patch = mock.patch.object(m, 'OUTPUT_DIR', self.outdir)
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def build(self, **kwargs):
        return m.build(str(self.current), str(self.candidate), **kwargs)

    def cli(self, *extra):
        stream = io.StringIO()
        with contextlib.redirect_stdout(stream):
            code = m.main(['--current', str(self.current), '--candidate', str(self.candidate), *extra])
        return code, stream.getvalue()

    def mutate(self, fn):
        data = json.loads(self.candidate.read_text())
        fn(data)
        self.candidate.write_text(json.dumps(data))

    def reject(self):
        self.assertEqual(self.cli('--preview'), (2, '{"status": "REJECTED"}\n'))

    def test_weights_differ_and_independent(self):
        p, _ = self.build()
        self.assertIn('/prediction_weights/news', [d['path'] for d in p['changes']])
        for source in p['sources'].values():
            for group in ('prediction_weights', 'display_priorities'):
                self.assertEqual(sum(source['profile'][group].values()), 100)

    def test_hashes_raw_files(self):
        p, _ = self.build()
        self.assertEqual(p['sources']['current']['file_sha256'], hashlib.sha256(self.current.read_bytes()).hexdigest())
        self.assertEqual(p['sources']['candidate']['file_sha256'], hashlib.sha256(self.candidate.read_bytes()).hexdigest())

    def test_actual_aware_timestamp(self):
        before = m.datetime.now(m.timezone.utc)
        p, _ = self.build()
        timestamp = m.datetime.fromisoformat(p['sources']['current']['read_at_utc'])
        self.assertEqual(timestamp.utcoffset().total_seconds(), 0)
        self.assertLessEqual(before, timestamp)
        self.assertLessEqual(timestamp, m.datetime.now(m.timezone.utc))

    def test_draft_only(self):
        p, _ = self.build()
        self.assertEqual(p['status'], 'DRAFT_AWAITING_USER_APPROVAL')
        self.assertEqual(p['performance_benefit'], 'UNVERIFIED')
        self.assertIsNone(p['expected_improvement'])
        for key in ('auto_apply', 'official_mutated', 'forecast_generated'):
            self.assertIs(p[key], False)
        self.assertEqual(p['evidence']['training_pit_rows'], 0)
        self.assertEqual(p['evidence']['official_joined_rows'], 0)

    def test_payload_hash(self):
        p, _ = self.build()
        sha = p.pop('payload_sha256')
        self.assertEqual(sha, m.digest(m.canonical(p)))

    def test_evidence_preference_preserved(self):
        p, _ = self.build(evidence_status='USER_PREFERENCE_ONLY')
        self.assertEqual(p['reason'], 'USER_PREFERENCE_ONLY')
        self.assertEqual(p['evidence']['status'], p['reason'])

    def test_unknown_evidence(self):
        self.assertEqual(self.cli('--preview', '--evidence-status', 'VALIDATED')[0], 2)

    def test_preview_no_write(self):
        self.assertEqual(self.cli('--preview')[0], 0)
        self.assertFalse(self.outdir.exists())

    def test_output_permissions_and_hash(self):
        code, output = self.cli('--propose', '--output', str(self.output))
        self.assertEqual(code, 0)
        self.assertEqual(self.output.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.outdir.stat().st_mode & 0o777, 0o700)
        self.assertEqual(json.loads(output)['proposal_sha256'], m.digest(self.output.read_bytes()))

    def test_rerun_no_overwrite(self):
        self.assertEqual(self.cli('--propose', '--output', str(self.output))[0], 0)
        original = self.output.read_bytes()
        self.assertEqual(self.cli('--propose', '--output', str(self.output))[0], 2)
        self.assertEqual(self.output.read_bytes(), original)

    def test_outside_directory(self):
        self.assertEqual(self.cli('--propose', '--output', str(self.root / 'bad.json'))[0], 2)

    def test_source_destinations(self):
        for path in (self.current, self.candidate):
            self.assertEqual(self.cli('--propose', '--output', str(path))[0], 2)

    def test_output_symlink(self):
        self.outdir.mkdir(parents=True, mode=0o700)
        self.output.symlink_to(self.current)
        self.assertEqual(self.cli('--propose', '--output', str(self.output))[0], 2)

    def test_output_directory_symlink(self):
        self.outdir.parent.mkdir()
        self.outdir.symlink_to(self.root, target_is_directory=True)
        self.assertEqual(self.cli('--propose', '--output', str(self.output))[0], 2)

    def test_output_hardlink(self):
        self.outdir.mkdir(parents=True, mode=0o700)
        os.link(self.current, self.output)
        self.assertEqual(self.cli('--propose', '--output', str(self.output))[0], 2)

    def test_dotdot(self):
        self.assertEqual(self.cli('--propose', '--output', str(self.outdir / '..' / 'bad.json'))[0], 2)

    def test_public_directory_rejected_without_chmod(self):
        self.outdir.mkdir(parents=True, mode=0o755)
        self.assertEqual(self.cli('--propose', '--output', str(self.output))[0], 2)
        self.assertEqual(self.outdir.stat().st_mode & 0o777, 0o755)

    def test_no_source_mutation(self):
        before = [p.read_bytes() for p in (self.current, self.candidate, m.v2.REGISTRY_PATH)]
        self.assertEqual(self.cli('--propose', '--output', str(self.output))[0], 0)
        self.assertEqual(before, [p.read_bytes() for p in (self.current, self.candidate, m.v2.REGISTRY_PATH)])

    def test_missing(self):
        self.candidate.unlink()
        self.reject()

    def test_invalid_json(self):
        self.candidate.write_text('{')
        self.reject()

    def test_nan(self):
        self.candidate.write_text(self.candidate.read_text().replace('20', 'NaN', 1))
        self.reject()

    def test_wrong_factor(self):
        self.mutate(lambda d: d['prediction_weights'].update(unknown=0))
        self.reject()

    def test_invalid_sum(self):
        self.mutate(lambda d: d['prediction_weights'].update(news=1))
        self.reject()

    def test_same_id(self):
        self.mutate(lambda d: d.update(profile_id='example-chart-news'))
        self.reject()

    def test_input_symlink(self):
        self.candidate.unlink()
        self.candidate.symlink_to(self.current)
        self.reject()

    def test_input_hardlink(self):
        os.link(self.candidate, self.root / 'alias')
        self.reject()

    def test_source_changed_before_write(self):
        p, sources = self.build()
        self.candidate.write_bytes(self.candidate.read_bytes() + b' ')
        with self.assertRaises(m.v2.InvalidProfile):
            m.save(p, sources, str(self.output))
        self.assertFalse(self.output.exists())

    def test_source_changed_during_reader(self):
        original = m.v2.read_profile
        def changed(path):
            value = original(path)
            if path == str(self.candidate):
                self.candidate.write_bytes(self.candidate.read_bytes() + b' ')
            return value
        with mock.patch.object(m.v2, 'read_profile', side_effect=changed):
            self.reject()

    def test_source_changed_during_save(self):
        p, sources = self.build()
        original = os.write
        def changed(fd, data):
            result = original(fd, data)
            self.candidate.write_bytes(self.candidate.read_bytes() + b' ')
            return result
        with mock.patch.object(m.os, 'write', side_effect=changed):
            with self.assertRaises(m.v2.InvalidProfile):
                m.save(p, sources, str(self.output))
        self.assertFalse(self.output.exists())

    def test_no_approval_method(self):
        for arg in ('--apply', '--accept', '--approve'):
            self.assertEqual(self.cli('--preview', arg)[0], 2)
        self.assertFalse(hasattr(m, 'apply'))
        self.assertFalse(hasattr(m, 'accept'))

    def test_output_no_secrets(self):
        self.mutate(lambda d: d.update(profile_id='private-secret-identifier'))
        for args in (('--preview',), ('--preview', '--accept')):
            _, text = self.cli(*args)
            for secret in ('private-secret', 'secret-current', 'technical', str(self.root)):
                self.assertNotIn(secret, text)

    def test_no_ready_evidence_or_profile(self):
        p, _ = self.build()
        with self.assertRaises(m.v2.InvalidProfile):
            m.v2.validate(p, m.v2.read_registry())
        self.assertNotIn('ready', p)
        self.assertNotIn('approved', p)

    def test_arguments(self):
        for args in (('--preview', '--output', str(self.output)), ('--propose',), ('--preview', '--propose')):
            self.assertEqual(self.cli(*args)[0], 2)

    def test_sample_schema_and_synthetic_content(self):
        sample = json.loads((ROOT / 'examples/personal_shadow_proposals/sample_hypothesis.json').read_text())
        p, _ = self.build()
        self.assertEqual(set(sample), set(p))
        sha = sample.pop('payload_sha256')
        self.assertEqual(sha, m.digest(m.canonical(sample)))
        for label in ('current', 'candidate'):
            self.assertEqual(sample['sources'][label]['profile'], p['sources'][label]['profile'])
            self.assertEqual(sample['sources'][label]['file_sha256'], p['sources'][label]['file_sha256'])
        self.assertEqual(sample['changes'], p['changes'])
        self.assertEqual(sample['evidence'], p['evidence'])
        self.assertEqual(sample['schema_version'], m.VERSION)


if __name__ == '__main__':
    unittest.main()
