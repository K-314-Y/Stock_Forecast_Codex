"""Input identity conversion checks, independent of prices and predictions."""
import copy,gzip,json,tempfile,unittest
from pathlib import Path
from .reconcile_source_identity import reconcile


class IdentityTests(unittest.TestCase):
    def test_native_master_identity_replaces_legacy_label_without_touching_raw(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)/'input';root.mkdir();(root/'raw').mkdir();(root/'bars.csv').write_bytes(b'RAW_PRICES_MUST_REMAIN_UNCHANGED\n')
            m=dict(master_snapshots=[dict(requested_date='2024-07-25')],members=[
                dict(ticker='13010',security_type='ORDINARY_EQUITY'),
                dict(ticker='83010',security_type='ORDINARY_EQUITY'),
                dict(ticker='25935',security_type='ORDINARY_EQUITY'),
                dict(ticker='99990',security_type='NON_ORDINARY_OR_IDENTITY_UNKNOWN')])
            p=root/'manifest.json';p.write_text(json.dumps(m));before=p.read_bytes()
            receipt=dict(endpoint='/equities/master',params=dict(date='2024-07-25'),response=dict(data=[
                dict(Code='13010',ProdCat='011',Mkt='0111'),dict(Code='83010',ProdCat='012',Mkt='0112'),
                dict(Code='25935',ProdCat='011',Mkt='0111'),dict(Code='99990',ProdCat='011',Mkt='0111')]))
            cached=root/'raw'/'native.json.gz'
            with gzip.open(cached,'wt') as stream:json.dump(receipt,stream)
            raw=cached.read_bytes();bars=(root/'bars.csv').read_bytes()
            reconcile(root);result=json.loads(p.read_text())
            got={r['ticker']:r['security_type'] for r in result['members']}
            self.assertEqual(got['13010'],'ORDINARY_EQUITY');self.assertEqual(got['99990'],'ORDINARY_EQUITY')
            self.assertEqual(got['83010'],'NON_ORDINARY_OR_IDENTITY_UNKNOWN')
            self.assertEqual(got['25935'],'NON_ORDINARY_OR_IDENTITY_UNKNOWN')
            self.assertEqual((root/'manifest_before_identity_reconciliation.json').read_bytes(),before)
            self.assertEqual(cached.read_bytes(),raw);self.assertEqual((root/'bars.csv').read_bytes(),bars)
            self.assertFalse(result['source_identity_reconciliation']['universe_conditions_changed'])
            after=p.read_bytes();reconcile(root);self.assertEqual(p.read_bytes(),after)

    def test_master_outside_declared_snapshot_set_cannot_promote_a_security(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)/'input';root.mkdir();(root/'raw').mkdir()
            m=dict(master_snapshots=[dict(requested_date='2024-07-25')],members=[dict(ticker='83010',security_type='ORDINARY_EQUITY')])
            (root/'manifest.json').write_text(json.dumps(m))
            for name,day,product in [('declared','2024-07-25','012'),('outside','2024-07-24','011')]:
                with gzip.open(root/'raw'/(name+'.json.gz'),'wt') as stream:
                    json.dump(dict(endpoint='/equities/master',params=dict(date=day),response=dict(data=[dict(Code='83010',ProdCat=product,Mkt='0112')])),stream)
            reconcile(root)
            result=json.loads((root/'manifest.json').read_text())
            self.assertEqual(result['members'][0]['security_type'],'NON_ORDINARY_OR_IDENTITY_UNKNOWN')
            self.assertEqual(len(result['source_identity_reconciliation']['master_receipts']),1)


if __name__=='__main__':unittest.main()
