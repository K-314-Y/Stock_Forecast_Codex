"""Invented IDs/dates only. Every journal and mutation lives in TemporaryDirectory."""
from concurrent.futures import ProcessPoolExecutor
import hashlib
import multiprocessing
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from event_journal import Journal, ZERO, canonical, digest

DAY = '2001-02-03'
EARLY = DAY + 'T11:00:00Z'
LOCK = DAY + 'T12:00:00Z'
LATE = DAY + 'T12:00:01Z'
SOURCES = ['SRC_FAKE']


def event(**changes):
    p = dict(synthetic=True, synthetic_backfill=True,
             edition_id='EDITION_FAKE', event_id='EVENT_FAKE', issuer_id='ISSUER_FAKE',
             source_id='SRC_FAKE', kind='EARNINGS', mapping_version_id='MAP_FAKE',
             published_at=DAY + 'T10:00:00Z', first_seen_at=DAY + 'T10:01:00Z',
             available_at=DAY + 'T10:02:00Z', state='ACTIVE',
             license_policy_id='LICENSE_FAKE', payload_sha256=hashlib.sha256(b'fake').hexdigest())
    p.update(changes)
    return p


def heartbeat(**changes):
    p = dict(synthetic=True, synthetic_backfill=True, source_id='SRC_FAKE',
             window_start=DAY + 'T06:30:00Z', window_end=LOCK,
             checked_at=LOCK, status='OK', event_count=0)
    p.update(changes)
    return p


def mapping(**changes):
    p = dict(synthetic=True, synthetic_backfill=True, mapping_version_id='MAP_FAKE',
             issuer_id='ISSUER_FAKE', symbol='SYN_FAKE_A', observed_at=EARLY)
    p.update(changes)
    return p


def concurrent_append(args):
    root, i = args
    return Journal(root).append('EVENT_META', event(edition_id=f'EDITION_FAKE_{i}'), EARLY)['seq']


class JournalTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / 'journal'
        self.j = Journal(self.root)

    def add_event(self, **changes):
        return self.j.append('EVENT_META', event(**changes), EARLY)

    def cover(self, **changes):
        if 'event_count' not in changes:
            window_start = changes.get('window_start', heartbeat()['window_start'])
            window_end = changes.get('window_end', heartbeat()['window_end'])
            source = changes.get('source_id', 'SRC_FAKE')
            # Synthetic heartbeat counts observed edition records in its own window.
            current = self.j.verify()
            import json
            changes['event_count'] = sum(
                1 for index in range(1, current['head_seq'] + 1)
                for entry in [json.loads((self.root / f'record_{index:06d}.json').read_text())]
                if entry['record_type'] == 'EVENT_META'
                and entry['payload']['source_id'] == source
                and window_start <= entry['recorded_at'] < window_end)
        return self.j.append('SOURCE_HEARTBEAT', heartbeat(**changes), LOCK)

    def freeze(self):
        return self.j.freeze(DAY, SOURCES, LOCK)

    def bad(self, kind, payload, now=EARLY):
        with self.assertRaises((ValueError, TypeError)):
            self.j.append(kind, payload, now)
        self.assertEqual(self.j.verify()['head_seq'], 0)

    def rewrite(self, name, value):
        (self.root / name).write_bytes(canonical(value))

    def test_empty_genesis_and_read_only_verify(self):
        before = {p.name: (p.stat().st_mtime_ns, p.read_bytes()) for p in self.root.iterdir()}
        self.assertEqual(self.j.verify(), dict(head_seq=0, head_hash=ZERO))
        self.assertEqual(before, {p.name: (p.stat().st_mtime_ns, p.read_bytes()) for p in self.root.iterdir()})

    def test_append_chain_and_canonical_bytes(self):
        first = self.add_event()
        second = self.j.append('ISSUER_MAPPING_VERSION', mapping(), EARLY)
        self.assertEqual(first['seq'], 1)
        self.assertEqual(second['prev_hash'], first['record_hash'])
        self.assertEqual((self.root / 'record_000002.json').read_bytes(), canonical(second))
        self.assertEqual(self.j.verify(), dict(head_seq=2, head_hash=second['record_hash']))

    def test_duplicate_edition_and_mapping(self):
        self.add_event()
        with self.assertRaisesRegex(ValueError, 'duplicate'):
            self.add_event()
        self.j.append('ISSUER_MAPPING_VERSION', mapping(), EARLY)
        with self.assertRaisesRegex(ValueError, 'duplicate'):
            self.j.append('ISSUER_MAPPING_VERSION', mapping(), EARLY)

    def test_unknown_type(self):
        self.bad('ARTICLE', event())

    def test_arbitrary_article_secret_nested_fields(self):
        for field in ('article_text', 'secret', 'metadata'):
            with self.subTest(field=field):
                self.bad('EVENT_META', event(**{field: {'fake': 'synthetic text'}}))
        self.bad('EVENT_META', event(kind={'nested': 'fake'}))

    def test_missing_digest(self):
        p = event()
        del p['payload_sha256']
        self.bad('EVENT_META', p)
        self.bad('EVENT_META', event(payload_sha256='x'))

    def test_real_ids_and_symbols_rejected(self):
        self.bad('EVENT_META', event(source_id='SRC_OTHER'))
        self.bad('EVENT_META', event(issuer_id='ISSUER_OTHER'))
        self.bad('ISSUER_MAPPING_VERSION', mapping(symbol='1234'))

    def test_synthetic_provenance_and_explicit_backfill(self):
        self.bad('EVENT_META', event(synthetic=False))
        self.bad('EVENT_META', event(synthetic_backfill=False))
        self.bad('EVENT_META', event(synthetic_backfill=1))

    def test_timestamp_syntax(self):
        for t in ('2001-02-03T10:00:00', '2001-02-03T10:00:00+00:00',
                  '2001-02-03T19:00:00+09:00', '2001-02-30T10:00:00Z'):
            with self.subTest(t=t):
                self.bad('EVENT_META', event(published_at=t))

    def test_timestamp_order_and_future(self):
        self.bad('EVENT_META', event(published_at=EARLY))
        self.bad('EVENT_META', event(available_at=LATE))

    def test_numbers_and_enums_strict(self):
        for count in (-1, float('nan'), float('inf'), 1.0, True):
            self.bad('SOURCE_HEARTBEAT', heartbeat(event_count=count), LOCK)
        self.bad('SOURCE_HEARTBEAT', heartbeat(status='UNKNOWN'), LOCK)
        self.bad('EVENT_META', event(state='SOMETHING'))

    def test_clock_backdating_across_instances(self):
        self.cover()
        with self.assertRaisesRegex(ValueError, 'backdating'):
            Journal(self.root).append('EVENT_META', event(), EARLY)

    def test_record_hash_tamper(self):
        e = self.add_event()
        e['payload']['state'] = 'RETRACTED'
        self.rewrite('record_000001.json', e)
        with self.assertRaisesRegex(ValueError, 'hash'):
            self.j.verify()
        with self.assertRaises(ValueError):
            self.cover()

    def test_overwrite_and_truncate(self):
        self.add_event()
        for raw in (b'{}', b'{', b''):
            (self.root / 'record_000001.json').write_bytes(raw)
            with self.assertRaises(ValueError):
                self.j.verify()

    def test_missing_middle_and_snapshot_head_truncation(self):
        self.add_event()
        self.cover()
        self.freeze()
        (self.root / 'record_000002.json').unlink()
        with self.assertRaises(ValueError):
            self.j.verify_snapshot(DAY)
        with self.assertRaises(ValueError):
            self.j.verify()

    def test_duplicate_json_field_rejected(self):
        self.add_event()
        p = self.root / 'record_000001.json'
        p.write_bytes(p.read_bytes()[:-1] + b',"seq":1}')
        with self.assertRaises(ValueError):
            self.j.verify()

    def test_dirty_temp_not_recovered(self):
        (self.root / '.tmp_interrupted').write_bytes(b'fake')
        with self.assertRaisesRegex(ValueError, 'dirty'):
            self.j.verify()
        with self.assertRaises(ValueError):
            self.add_event()
        self.assertTrue((self.root / '.tmp_interrupted').exists())

    def test_atomic_crash_leaves_visible_dirty_temp(self):
        with patch('event_journal.os.link', side_effect=OSError('synthetic crash')):
            with self.assertRaises(OSError):
                self.add_event()
        with self.assertRaisesRegex(ValueError, 'dirty'):
            self.j.verify()

    def test_root_and_file_permissions(self):
        self.root.chmod(0o755)
        with self.assertRaises(ValueError):
            self.j.verify()
        self.root.chmod(0o700)
        self.add_event()
        (self.root / 'record_000001.json').chmod(0o644)
        with self.assertRaises(ValueError):
            self.j.verify()

    def test_lock_permissions_and_hardlink(self):
        lock = self.root / '.lock'
        lock.chmod(0o644)
        with self.assertRaises(ValueError):
            Journal(self.root)
        lock.chmod(0o600)
        os.link(lock, Path(self.temp.name) / 'fake_link')
        with self.assertRaises(ValueError):
            self.j.verify()

    def test_record_hardlink(self):
        self.add_event()
        os.link(self.root / 'record_000001.json', Path(self.temp.name) / 'fake_link')
        with self.assertRaises(ValueError):
            self.j.verify()

    def test_symlink_root_ancestor_lock_record(self):
        alias = Path(self.temp.name) / 'alias'
        alias.symlink_to(self.root, target_is_directory=True)
        with self.assertRaises(OSError):
            Journal(alias)
        with self.assertRaises(OSError):
            Journal(alias / 'child')
        self.add_event()
        target = Path(self.temp.name) / 'fake_record'
        (self.root / 'record_000001.json').rename(target)
        (self.root / 'record_000001.json').symlink_to(target)
        with self.assertRaises(OSError):
            self.j.verify()
        (self.root / '.lock').unlink()
        (self.root / '.lock').symlink_to(target)
        with self.assertRaises(OSError):
            self.j.verify()

    def test_concurrent_writers_no_forks(self):
        with ProcessPoolExecutor(max_workers=4, mp_context=multiprocessing.get_context('fork')) as pool:
            seqs = list(pool.map(concurrent_append, [(str(self.root), i) for i in range(12)]))
        self.assertEqual(sorted(seqs), list(range(1, 13)))
        self.assertEqual(self.j.verify()['head_seq'], 12)

    def test_full_ok_heartbeat_count_mismatch_halts(self):
        self.add_event()
        self.cover(event_count=0)
        snap = self.freeze()
        self.assertEqual(snap['source_status']['SRC_FAKE'], 'COUNT_MISMATCH')
        self.assertEqual(snap['coverage_state'], 'HALTED_MISSING_COVERAGE')

    def test_heartbeat_claims_events_not_in_journal_halts(self):
        self.cover(event_count=7)
        self.assertEqual(self.freeze()['source_status']['SRC_FAKE'], 'COUNT_MISMATCH')

    def test_two_full_heartbeats_with_conflicting_counts_halt(self):
        self.add_event()
        self.cover()
        self.cover(event_count=0)
        self.assertEqual(self.freeze()['source_status']['SRC_FAKE'], 'COUNT_MISMATCH')

    def test_snapshot_marks_untrusted_injected_clock(self):
        s = self.freeze()
        self.assertEqual(s['clock_source'], 'SYNTHETIC_INJECTED_UNTRUSTED')
        self.assertEqual(self.j.verify_snapshot(DAY), s)

    def test_corrupt_temp_after_fsync_not_published_as_success(self):
        original = self.j._atomic
        def sabotaged(fd, name, value):
            original_link = __import__('os').link
            def damage(src, dst, *args, **kwargs):
                # Simulate a local storage fault immediately before publication.
                os.stat(src, dir_fd=fd)
                f = os.open(src, os.O_WRONLY | os.O_TRUNC | os.O_NOFOLLOW, dir_fd=fd)
                try:
                    os.write(f, b'{}')
                    os.fsync(f)
                finally:
                    os.close(f)
                return original_link(src, dst, *args, **kwargs)
            with patch('event_journal.os.link', side_effect=damage):
                return original(fd, name, value)
        with patch.object(self.j, '_atomic', side_effect=sabotaged):
            with self.assertRaises(ValueError):
                self.add_event()
        with self.assertRaises(ValueError):
            self.j.verify()

    def test_missing_heartbeat_empty_is_not_absence(self):
        s = self.freeze()
        self.assertEqual(s['coverage_state'], 'HALTED_MISSING_COVERAGE')
        self.assertEqual(s['source_status'], {'SRC_FAKE': 'UNKNOWN'})
        self.assertEqual(s['eligible_event_count'], 0)

    def test_full_coverage_ready_zero_events_and_rights(self):
        self.cover()
        s = self.freeze()
        self.assertEqual(s['coverage_state'], 'READY')
        self.assertEqual(s['eligible_event_count'], 0)
        for k in ('article_rights', 'training_rights', 'pit_certified'):
            self.assertIs(s[k], False)
        self.assertEqual(s['authorization'], 'TRAIN_NOT_AUTHORIZED')

    def test_tiny_coverage_halts(self):
        self.cover(window_start=DAY + 'T11:59:59Z')
        self.assertEqual(self.freeze()['coverage_state'], 'HALTED_MISSING_COVERAGE')

    def test_wrong_source_and_hidden_omission_halt(self):
        self.cover(source_id='SRC_FAKE_B')
        s = self.freeze()
        self.assertEqual(s['coverage_state'], 'HALTED_MISSING_COVERAGE')
        self.assertEqual(s['unknown_sources'], ['SRC_FAKE_B'])

    def test_omitted_source_halts_even_with_required_coverage(self):
        self.add_event(source_id='SRC_FAKE_B')
        self.cover()
        self.assertEqual(self.freeze()['coverage_state'], 'HALTED_MISSING_COVERAGE')

    def test_partial_failed_overlap_invalidates(self):
        for state in ('FAILED', 'PARTIAL'):
            with self.subTest(state=state), tempfile.TemporaryDirectory() as root:
                j = Journal(root)
                j.append('SOURCE_HEARTBEAT', heartbeat(), LOCK)
                j.append('SOURCE_HEARTBEAT', heartbeat(status=state, window_start=DAY + 'T11:59:59Z'), LOCK)
                self.assertEqual(j.freeze(DAY, SOURCES, LOCK)['source_status']['SRC_FAKE'], state)

    def test_stitched_windows_conservatively_unknown(self):
        self.cover(window_end=DAY + 'T09:00:00Z')
        self.cover(window_start=DAY + 'T09:00:00Z')
        self.assertEqual(self.freeze()['source_status']['SRC_FAKE'], 'UNKNOWN')

    def test_late_heartbeat_cannot_repair_absence(self):
        self.j.append('SOURCE_HEARTBEAT', heartbeat(checked_at=LATE), LATE)
        s = self.j.freeze(DAY, SOURCES, LATE)
        self.assertEqual(s['coverage_state'], 'HALTED_MISSING_COVERAGE')

    def test_late_repair_cannot_override_failure(self):
        self.cover(status='FAILED')
        self.j.append('SOURCE_HEARTBEAT', heartbeat(checked_at=LATE), LATE)
        self.assertEqual(self.j.freeze(DAY, SOURCES, LATE)['source_status']['SRC_FAKE'], 'FAILED')

    def test_eligible_event_and_exact_cutoff_excluded(self):
        self.add_event()
        self.j.append('EVENT_META', event(edition_id='EDITION_FAKE_B', available_at=LOCK), LOCK)
        self.cover()
        self.assertEqual(self.freeze()['eligible_event_count'], 1)

    def test_recorded_at_cutoff_excluded(self):
        self.j.append('EVENT_META', event(), LOCK)
        self.cover()
        self.assertEqual(self.freeze()['eligible_event_count'], 0)

    def test_postlock_correction_does_not_change_snapshot(self):
        self.add_event()
        self.cover()
        s = self.freeze()
        self.j.append('EVENT_META', event(edition_id='EDITION_FAKE_B', kind='CORRECTION',
                                         state='CORRECTED', available_at=LATE), LATE)
        self.assertEqual(self.j.verify_snapshot(DAY), s)
        self.assertEqual(self.j.verify()['head_seq'], 3)
        self.assertEqual(s['head_seq'], 2)

    def test_replay_and_snapshot_hash_tamper(self):
        self.add_event()
        self.cover()
        s = self.freeze()
        self.assertEqual(Journal(self.root).verify_snapshot(DAY), s)
        s['eligible_event_count'] = 99
        self.rewrite('snapshot_20010203.json', s)
        with self.assertRaises(ValueError):
            self.j.verify_snapshot(DAY)

    def test_rehashed_snapshot_still_recomputed(self):
        self.cover()
        s = self.freeze()
        s['coverage_state'] = 'HALTED_MISSING_COVERAGE'
        s['snapshot_hash'] = digest({k: v for k, v in s.items() if k != 'snapshot_hash'})
        self.rewrite('snapshot_20010203.json', s)
        with self.assertRaises(ValueError):
            self.j.verify_snapshot(DAY)

    def test_repeat_and_backward_snapshot_rejected(self):
        self.freeze()
        with self.assertRaises(ValueError):
            self.freeze()
        with self.assertRaises(ValueError):
            self.j.freeze('2001-02-02', SOURCES, '2001-02-02T12:00:00Z')

    def test_capture_grace_and_source_list_validation(self):
        for t in (EARLY, DAY + 'T12:01:01Z'):
            with self.assertRaises(ValueError):
                self.j.freeze(DAY, SOURCES, t)
        for sources in ([], ['SRC_FAKE', 'SRC_FAKE'], ['SRC_FAKE_B', 'SRC_FAKE'], ['REAL_SOURCE']):
            with self.assertRaises(ValueError):
                self.j.freeze(DAY, sources, LOCK)
        self.assertEqual(self.j.freeze(DAY, SOURCES, DAY + 'T12:01:00Z')['head_seq'], 0)

    def test_snapshot_clock_backdating_rejected(self):
        self.j.freeze(DAY, SOURCES, LATE)
        with self.assertRaisesRegex(ValueError, 'backdating'):
            self.cover()

    def test_snapshot_missing_and_file_mode(self):
        with self.assertRaises(ValueError):
            self.j.verify_snapshot(DAY)
        self.freeze()
        (self.root / 'snapshot_20010203.json').chmod(0o644)
        with self.assertRaises(ValueError):
            self.j.verify_snapshot(DAY)

    def test_owner_violation(self):
        with patch('event_journal.os.getuid', return_value=os.getuid() + 1):
            with self.assertRaisesRegex(ValueError, 'owner'):
                self.j.verify()

    def test_snapshot_symlink_rejected(self):
        self.freeze()
        original = self.root / 'snapshot_20010203.json'
        target = Path(self.temp.name) / 'fake_snapshot'
        original.rename(target)
        original.symlink_to(target)
        with self.assertRaises(OSError):
            self.j.verify_snapshot(DAY)

    def test_nonoverlapping_failure_does_not_poison(self):
        self.cover(status='FAILED', window_start=DAY + 'T05:00:00Z',
                   window_end=DAY + 'T06:30:00Z')
        self.cover()
        self.assertEqual(self.freeze()['coverage_state'], 'READY')

    def test_late_recorded_heartbeat_cannot_repair(self):
        self.j.append('SOURCE_HEARTBEAT', heartbeat(), LATE)
        self.assertEqual(self.j.freeze(DAY, SOURCES, LATE)['coverage_state'],
                         'HALTED_MISSING_COVERAGE')

    def test_snapshot_suffix_clock_inconsistency(self):
        self.j.freeze(DAY, SOURCES, LATE)
        e = self.j.append('EVENT_META', event(), LATE)
        e['recorded_at'] = LOCK
        e['record_hash'] = digest({k: v for k, v in e.items() if k != 'record_hash'})
        self.rewrite('record_000001.json', e)
        with self.assertRaisesRegex(ValueError, 'backdating'):
            self.j.verify()

    def test_no_writes_outside_passed_root(self):
        # Parent is a temp sandbox; spy on every mutating filesystem primitive.
        real_open, real_mkdir = os.open, os.mkdir
        opened = []
        def checked_open(path, flags, *args, **kwargs):
            if flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT):
                self.assertIsNotNone(kwargs.get('dir_fd'))
                self.assertEqual(Path(os.readlink('/proc/self/fd/' + str(kwargs['dir_fd']))), self.root)
                opened.append(str(path))
            return real_open(path, flags, *args, **kwargs)
        def checked_mkdir(path, *args, **kwargs):
            self.assertEqual(Path(os.readlink('/proc/self/fd/' + str(kwargs['dir_fd']))) / path, self.root)
            return real_mkdir(path, *args, **kwargs)
        with patch('event_journal.os.open', side_effect=checked_open), patch('event_journal.os.mkdir', side_effect=checked_mkdir):
            j = Journal(self.root)
            j.append('EVENT_META', event(), EARLY)
            j.freeze(DAY, SOURCES, LOCK)
            j.verify_snapshot(DAY)
        self.assertTrue(opened)
        self.assertEqual(sorted(p.name for p in Path(self.temp.name).iterdir()), ['journal'])


if __name__ == '__main__':
    unittest.main()
