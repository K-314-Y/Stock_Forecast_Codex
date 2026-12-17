"""Offline regression of the acquisition-to-catalog boundary."""
from pathlib import Path
import hashlib
import tempfile
import unittest
from unittest.mock import Mock, patch

from research.small_mvp import (
    jquants_auto_acquisition as acquisition,
    jquants_history_collector as collector,
    jquants_incremental_dataset as catalog,
)
from research.small_mvp.tests.test_jquants_history_collector import ROW

CODE = '12340'
DAYS = ['2024-01-04', '2024-01-05', '2024-01-06', '2024-01-07',
        '2024-01-08', '2024-01-09']
HOLIDAYS = '110001'
RECEIPT = {'retrieved_at': '2024-01-10T00:00:00+00:00',
           'response_body_sha256': 'a' * 64, 'response_body_bytes': 100}


def original_hashes(root):
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in root.glob('jquants_history_*/*.json')}


def fake_client(n, bar_dates):
    client = Mock()
    responses = [({'data': [dict(Date=x, HolDiv=y)
                            for x, y in zip(DAYS[:n], HOLIDAYS[:n])]}, RECEIPT)]
    if bar_dates:
        responses.append(({'data': [dict(ROW, Code=CODE, Date=x)
                                    for x in bar_dates]}, RECEIPT))
    client._page.side_effect = responses
    return client


class AcquisitionCatalogE2E(unittest.TestCase):
    def test_initial_append_repeat_and_original_preservation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / 'private'
            with (patch.object(collector, 'BASE', root),
                  patch.object(collector, '_ignored', return_value=True),
                  patch.object(acquisition, 'load_env', return_value='synthetic'),
                  patch.object(acquisition, 'DailyConnection') as factory):
                config = dict(codes=[CODE], contract_start=DAYS[0],
                              contract_end=DAYS[1], usage_rights_confirmed=True,
                              direct_api_approved=True,
                              exclusive_schedule_confirmed=True)
                factory.return_value = fake_client(2, DAYS[:2])
                result = acquisition.run(config, None, execute=True)
                self.assertEqual((result['status'], result['saved_rows']), ('COMPLETE', 2))
                first = catalog.update(root, codes=[CODE], expected_sessions=DAYS[:2])
                self.assertEqual((first['version'], first['row_count']), (1, 2))
                before = original_hashes(root)

                config['contract_end'] = DAYS[-1]
                factory.return_value = fake_client(6, [DAYS[-1]])
                result = acquisition.run(config, None, execute=True)
                self.assertEqual((result['status'], result['saved_rows']), ('COMPLETE', 1))
                sessions = DAYS[:2] + [DAYS[-1]]
                second = catalog.update(root, codes=[CODE], expected_sessions=sessions)
                self.assertEqual((second['version'], second['row_count']), (2, 3))

                factory.return_value = fake_client(6, [])
                self.assertEqual(acquisition.run(config, None, execute=True)['status'], 'NO_OP')
                self.assertEqual(catalog.update(root, codes=[CODE], expected_sessions=sessions)['status'], 'NO_OP')
                self.assertEqual(len(catalog.load(root, codes=[CODE], expected_sessions=sessions)), 3)
                after = original_hashes(root)
                self.assertEqual({k: after[k] for k in before}, before)
