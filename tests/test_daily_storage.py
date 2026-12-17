"""Daily semantic/receipt/durability regressions; invented records in temp only."""
import copy
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from engine import forward_storage as storage
from engine import minimal_trial as core


def example_record(role='OFFICIAL'):
    features = dict(ret_1d=.01, ret_5d=.02, momentum_20d=.03, momentum_60d=.04,
                    realized_vol_20d=.01, MA20=101., MA60=100., MA_state='BULL', threshold=.01)
    ref = dict(route='fixture', provider='TEST', source_hash='b'*64, reference='INVENTED',
               session='2026-10-13', observed_at='2026-10-13T06:30:00+00:00',
               available_at='2026-10-13T23:24:00+00:00', source_hashes={}, metadata={}, attempts=[])
    probability = dict(UP=.35, FLAT=.35, DOWN=.30)
    return dict(schema_version='daily-forward-forecast-v1', forecast_id='daily_fixture_6857_pool',
                target_session='2026-10-14', target='6857', ticker='6857', model_id='fixture-pool',
                model_version='v1', role=role, record_kind='FORWARD_ORIGINAL',
                original_forecast_id=None, correction_reference=None, freeze_status='FROZEN',
                generated_at='2026-10-13T23:25:01+00:00', freeze_time='2026-10-13T23:25:02+00:00',
                executed_at_utc='2026-10-13T23:25:00+00:00', executed_at_jst='2026-10-14T08:25:00+09:00',
                cutoff='2026-10-13T23:45:00+00:00', git_commit='a'*40,
                required_inputs=['JP_EQUITY_PRICE_FEATURES','FROZEN_BASELINE_TABLES'],
                input_references={k:copy.deepcopy(ref) for k in ('JP_EQUITY_PRICE_FEATURES','FROZEN_BASELINE_TABLES')},
                model_logic_hashes={'fixture.py':'c'*64}, model_artifact_hashes={},
                threshold_version='short-oc-p33-v1', baseline_version='minimal-baselines-v1',
                primary_evaluation_metric='MULTICLASS_BRIER_SUM_NO_DIVISION_BY_3',
                probabilities=probability, raw_probabilities=dict(UP=.34,FLAT=.33,DOWN=.33),
                percent_probabilities=dict(UP=35,FLAT=35,DOWN=30), predicted_class='FLAT', confidence='LOW',
                derived_features=features, baseline_snapshot={k:probability for k in ('base_rate','momentum','ma_trend')})


class DailyStorageTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.record = example_record()
        self.destination = self.key(self.record)

    def key(self, record):
        return storage.daily_destination(self.root, record['target_session'], record['target'],
                                         record['role'], record['model_id'], record['model_version'])

    def freeze(self, record=None, confirm=lambda:None):
        record = self.record if record is None else record
        return storage.freeze_daily_forecast(self.key(record), record, confirm)

    def write_json(self, path, value):
        body = json.dumps(value, sort_keys=True).encode()
        path.write_bytes(body)
        path.with_suffix('.sha256').write_text(hashlib.sha256(body).hexdigest()+'\n')

    def reseal_invalid_record(self, record, destination=None):
        destination = self.destination if destination is None else destination
        self.write_json(destination/'forecast.json', record)
        # Keep ALL checksums and receipt bindings consistent so only the new
        # semantic checks can reject these previously accepted fixtures.
        self.write_json(destination/'receipt.json',
                        storage._daily_receipt(record, core.sha256(destination/'forecast.json')))

    def assert_not_official(self):
        with self.assertRaises((ValueError,OSError,KeyError)):
            storage.read_daily_forecast(self.destination)

    def test_case_a_write_before_publish_fails_closed(self):
        with patch.object(storage,'seal',side_effect=OSError('write failed')):
            with self.assertRaises(OSError): self.freeze()
        self.assertFalse(self.destination.exists())
        self.assert_not_official()

    def test_case_b_publish_rename_failure_fails_closed(self):
        with patch.object(storage.os,'rename',side_effect=OSError('publish failed')):
            with self.assertRaises(OSError): self.freeze()
        self.assertFalse(self.destination.exists())
        self.assert_not_official()

    def fail_after_data_publish(self, path):
        if Path(path)==self.destination.parent and self.destination.exists():
            raise OSError('post-publish fsync failure')
        return self.real_sync(path)

    def test_case_c_post_publish_fsync_no_receipt(self):
        self.real_sync=storage.sync_dir
        with patch.object(storage,'sync_dir',side_effect=self.fail_after_data_publish):
            with self.assertRaisesRegex(OSError,'post-publish'): self.freeze()
        self.assert_not_official()
        self.assertFalse((self.destination/'receipt.json').exists())

    def test_case_d_post_publish_and_quarantine_failure_orphan_is_rejected(self):
        self.real_sync=storage.sync_dir; real_rename=storage.os.rename
        def rename(source,target):
            if Path(source)==self.destination: raise OSError('quarantine unavailable')
            return real_rename(source,target)
        with patch.object(storage,'sync_dir',side_effect=self.fail_after_data_publish), \
             patch.object(storage.os,'rename',side_effect=rename):
            with self.assertRaisesRegex(OSError,'post-publish'): self.freeze()
        self.assertTrue((self.destination/'forecast.json').exists())
        self.assertFalse((self.destination/'receipt.json').exists())
        self.assert_not_official()
        with self.assertRaisesRegex(FileExistsError,'ALREADY_FROZEN'): self.freeze()

    def test_case_e_valid_record_and_durable_receipt_readable(self):
        self.freeze()
        self.assertEqual(storage.read_daily_forecast(self.destination),self.record)
        receipt=core.read_frozen(self.destination/'receipt.json')
        self.assertEqual(receipt['artifact_hashes'],{'forecast.json':core.sha256(self.destination/'forecast.json')})
        self.assertEqual(receipt['durability'],'DATA_SYNCED_BEFORE_RECEIPT')

    def test_new_store_ancestor_fsync_and_quarantine_failure_leave_no_receipt(self):
        real_sync, real_rename = storage.sync_dir, storage.os.rename
        def sync(path):
            if Path(path) == self.root.parent:
                raise OSError('new store ancestor fsync failed')
            return real_sync(path)
        def rename(source, target):
            if Path(source) == self.destination:
                raise OSError('quarantine unavailable')
            return real_rename(source, target)
        with patch.object(storage, 'sync_dir', side_effect=sync), \
                patch.object(storage.os, 'rename', side_effect=rename):
            with self.assertRaisesRegex(OSError, 'ancestor fsync'):
                self.freeze()
        self.assertTrue((self.destination/'forecast.json').exists())
        self.assertFalse((self.destination/'receipt.json').exists())
        self.assert_not_official()

    def test_bare_frozen_looking_file_without_receipt_never_official(self):
        self.destination.mkdir(parents=True)
        self.write_json(self.destination/'forecast.json',self.record)
        self.assert_not_official()

    def test_receipt_write_failure_and_cleanup_failure_never_official(self):
        real_seal=storage.seal; real_rename=storage.os.rename
        def seal(path,value):
            if path.name=='receipt.json': raise OSError('receipt failed')
            return real_seal(path,value)
        def rename(source,target):
            if Path(source)==self.destination: raise OSError('cleanup failed')
            return real_rename(source,target)
        with patch.object(storage,'seal',side_effect=seal),patch.object(storage.os,'rename',side_effect=rename):
            with self.assertRaisesRegex(OSError,'receipt failed'): self.freeze()
        self.assertTrue(self.destination.exists())
        self.assert_not_official()

    def test_lost_receipt_ack_success_only_after_durability_reverified(self):
        real_seal=storage.seal
        def seal(path,value):
            real_seal(path,value)
            if path.name=='receipt.json': raise OSError('ack lost')
        with patch.object(storage,'seal',side_effect=seal): self.freeze()
        self.assertEqual(storage.read_daily_forecast(self.destination),self.record)

    def test_final_clock_rollback_is_terminal_even_if_clock_recovers(self):
        from engine.input_resolver import GlobalStop
        checks = iter([None, None, GlobalStop('SYSTEM_CLOCK_ROLLBACK')])

        def confirm():
            error = next(checks, None)
            if error is not None:
                raise error

        with self.assertRaisesRegex(GlobalStop, 'SYSTEM_CLOCK_ROLLBACK'):
            self.freeze(confirm=confirm)
        self.assert_not_official()

    def test_lost_ack_recovery_checks_cutoff_after_readback(self):
        from engine.input_resolver import CutoffReached
        real_seal, real_read = storage.seal, storage.read_daily_forecast
        expired = False
        def seal(path, value):
            real_seal(path, value)
            if path.name == 'receipt.json':
                raise OSError('ack lost')
        def read(destination):
            nonlocal expired
            record = real_read(destination)
            expired = True
            return record
        def confirm():
            if expired:
                raise CutoffReached('FORWARD_CUTOFF_EXCEEDED')
        with patch.object(storage, 'seal', side_effect=seal), \
                patch.object(storage, 'read_daily_forecast', side_effect=read):
            with self.assertRaises(CutoffReached):
                self.freeze(confirm=confirm)
        self.assert_not_official()

    def test_clock_rollback_during_ack_recovery_is_not_hidden_by_io_error(self):
        from engine.input_resolver import GlobalStop
        real_seal = storage.seal
        rolled_back = False
        def seal(path, value):
            nonlocal rolled_back
            real_seal(path, value)
            if path.name == 'receipt.json':
                rolled_back = True
                raise OSError('ack lost')
        def confirm():
            if rolled_back:
                raise GlobalStop('SYSTEM_CLOCK_ROLLBACK')
        with patch.object(storage, 'seal', side_effect=seal):
            with self.assertRaisesRegex(GlobalStop, 'SYSTEM_CLOCK_ROLLBACK'):
                self.freeze(confirm=confirm)
        self.assert_not_official()

    def test_reader_rejects_failing_durability_barrier(self):
        self.freeze()
        with patch.object(storage,'sync_dir',side_effect=OSError('storage unhealthy')):
            with self.assertRaises(OSError): storage.read_daily_forecast(self.destination)

    def test_receipt_binding_and_checksum_tamper_rejected(self):
        self.freeze()
        receipt=core.read_frozen(self.destination/'receipt.json')
        receipt['artifact_hashes']['forecast.json']='0'*64
        self.write_json(self.destination/'receipt.json',receipt)
        with self.assertRaisesRegex(ValueError,'RECEIPT'): storage.read_daily_forecast(self.destination)
        (self.destination/'forecast.sha256').write_text('0'*64+'\n')
        with self.assertRaisesRegex(ValueError,'TAMPER'): storage.read_daily_forecast(self.destination)

    def test_probability_semantic_regressions_with_consistent_hashes(self):
        self.freeze()
        for probabilities in (dict(UP=2,FLAT=0,DOWN=0),dict(UP=-.1,FLAT=.8,DOWN=.3),
                              dict(UP=float('nan'),FLAT=.5,DOWN=.5),dict(UP=.5,FLAT=.5),
                              dict(UP=.2,FLAT=.2,DOWN=.2)):
            with self.subTest(probabilities=probabilities):
                record=copy.deepcopy(self.record); record['probabilities']=probabilities
                self.reseal_invalid_record(record)
                with self.assertRaises(ValueError): storage.read_daily_forecast(self.destination)

    def test_shadow_probability_validation(self):
        shadow=example_record('SHADOW');self.freeze(shadow)
        shadow['probabilities']={'UP':2,'FLAT':0,'DOWN':0}
        self.reseal_invalid_record(shadow, self.key(shadow))
        with self.assertRaises(ValueError): storage.read_daily_forecast(self.key(shadow))

    def test_impossible_price_returns_rejected_even_with_valid_checksums(self):
        self.freeze()
        for name in ('ret_1d', 'ret_5d', 'momentum_20d', 'momentum_60d'):
            for value in (-1., -2.):
                with self.subTest(name=name, value=value):
                    record = copy.deepcopy(self.record)
                    record['derived_features'][name] = value
                    self.reseal_invalid_record(record)
                    with self.assertRaisesRegex(ValueError, 'FEATURES_INVALID'):
                        storage.read_daily_forecast(self.destination)

    def test_percent_units_step_sum_and_decision(self):
        for mutation in ({'percent_probabilities':dict(UP=350,FLAT=350,DOWN=300)},
                         {'percent_probabilities':dict(UP=34,FLAT=36,DOWN=30)},
                         {'percent_probabilities':dict(UP=35,FLAT=35,DOWN=35)},
                         {'predicted_class':'UP'}, {'confidence':'HIGH'}):
            with self.subTest(mutation=mutation),self.assertRaises(ValueError):
                storage.validate_daily_forecast(dict(self.record,**mutation))

    def test_time_semantic_regressions(self):
        cases=[dict(freeze_time='2026-10-13T23:46:00+00:00'),
               dict(executed_at_utc='2026-10-13T23:46:00+00:00',executed_at_jst='2026-10-14T08:46:00+09:00'),
               dict(generated_at='2026-10-13T23:45:00+00:00'),dict(cutoff='2026-10-13T23:46:00+00:00'),
               dict(generated_at='2026-10-13T23:24:00+00:00'),dict(freeze_time='2026-10-13T23:25:00+00:00'),
               dict(executed_at_jst='2026-10-14T08:26:00+09:00'),dict(target_session='2026-10-15'),
               dict(generated_at='2026-10-13T23:25:01'),dict(record_kind='CORRECTED_INPUT_RECALC')]
        self.freeze()
        for mutation in cases:
            with self.subTest(mutation=mutation):
                self.reseal_invalid_record(dict(self.record,**mutation))
                with self.assertRaises(ValueError): storage.read_daily_forecast(self.destination)

    def test_ambiguous_json_with_valid_hash_and_receipt_is_rejected(self):
        self.freeze()
        body = core.canonical_bytes(self.record)
        body = b'{"target":"7203",' + body[1:]
        (self.destination/'forecast.json').write_bytes(body)
        (self.destination/'forecast.sha256').write_text(hashlib.sha256(body).hexdigest()+'\n')
        self.write_json(self.destination/'receipt.json', storage._daily_receipt(self.record, hashlib.sha256(body).hexdigest()))
        with self.assertRaisesRegex(ValueError, 'JSON_DUPLICATE_KEY'):
            storage.read_daily_forecast(self.destination)

    def test_input_future_and_schema_missing_metadata(self):
        bad=copy.deepcopy(self.record)
        bad['input_references']['JP_EQUITY_PRICE_FEATURES']['available_at']='2026-10-13T23:44:00+00:00'
        with self.assertRaisesRegex(ValueError,'FUTURE'): storage.validate_daily_forecast(bad)
        for field in ('model_version','git_commit','input_references','probabilities','freeze_time'):
            bad=copy.deepcopy(self.record);del bad[field]
            with self.subTest(field=field),self.assertRaisesRegex(ValueError,'SCHEMA'):
                storage.validate_daily_forecast(bad)

    def test_record_cannot_be_moved_to_another_target_key(self):
        self.freeze()
        wrong=self.destination.with_name('7203')
        self.destination.rename(wrong)
        with self.assertRaisesRegex(ValueError,'STORAGE_KEY'): storage.read_daily_forecast(wrong)

    def test_official_immutable_across_versions(self):
        self.freeze();before={p.name:p.read_bytes() for p in self.destination.iterdir()}
        newer=copy.deepcopy(self.record);newer['model_version']='v2'
        self.assertEqual(self.key(newer),self.destination)
        with self.assertRaises(FileExistsError): self.freeze(newer)
        self.assertEqual(before,{p.name:p.read_bytes() for p in self.destination.iterdir()})

    def test_concurrent_attempts_only_one_official(self):
        def attempt(_):
            try:self.freeze();return 'FROZEN'
            except FileExistsError:return 'EXISTS'
        with ThreadPoolExecutor(max_workers=2) as pool: statuses=list(pool.map(attempt,range(2)))
        self.assertCountEqual(statuses,['FROZEN','EXISTS'])
        self.assertEqual(storage.read_daily_forecast(self.destination),self.record)


if __name__=='__main__':unittest.main()
