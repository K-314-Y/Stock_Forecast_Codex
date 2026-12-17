"""Regenerate derived identity metadata from the already-declared native master union.

Corrects the legacy smoke's conversion labels; no market-value repair, new
Universe condition, price/liquidity filter, or prediction specification change.
"""
import gzip,json,shutil,sys
from pathlib import Path
from research.scanner.jquants_ingest import is_ordinary_equity,atomic_json,file_digest


def reconcile(root):
    path=root/'manifest.json';m=json.loads(path.read_text())
    if 'source_identity_reconciliation' in m:
        print('IDENTITY_ALREADY_RECONCILED');return
    dates={r['requested_date'] for r in m['master_snapshots']}
    ordinary=set();native_types={};receipts=[]
    for p in (root/'raw').glob('*.json.gz'):
        with gzip.open(p,'rt') as stream:r=json.load(stream)
        if r['endpoint']!='/equities/master' or r['params'].get('date') not in dates:continue
        receipts.append(dict(path=p.name,sha256=file_digest(p)))
        for row in r['response']['data']:
            code=str(row['Code']);native_types.setdefault(code,set()).add(row.get('ProdCat'))
            if is_ordinary_equity(row):ordinary.add(code)
    if not receipts:raise ValueError('NO_DECLARED_DATED_MASTER_RECEIPTS')
    fixes=[]
    for member in m['members']:
        expected='ORDINARY_EQUITY' if member['ticker'] in ordinary else 'NON_ORDINARY_OR_IDENTITY_UNKNOWN'
        if member['security_type']!=expected:
            fixes.append(dict(ticker=member['ticker'],old=member['security_type'],new=expected,
                              native_product_types=sorted(str(t) for t in native_types.get(member['ticker'],set()))))
            member['security_type']=expected
    shutil.copyfile(path,root/'manifest_before_identity_reconciliation.json')
    receipt=dict(policy='REUSE_FROZEN_IS_ORDINARY_EQUITY_OVER_DECLARED_DATED_MASTER_SNAPSHOTS',
                 changes=fixes,master_receipts=receipts,raw_ohlcv_or_native_factor_changed=False,
                 raw_source_responses_changed=False,predictive_spec_changed=False,universe_conditions_changed=False,
                 reason='Legacy smoke used market names without ProdCat; replace its derived classification with declared native master identity rule')
    m['source_identity_reconciliation']=receipt
    atomic_json(path,m)
    atomic_json(root.parent/'source_identity_reconciliation.json',receipt)
    print(json.dumps(dict(status='DERIVED_IDENTITY_REGENERATED',changes=fixes,predictive_spec_changed=False)))


if __name__=='__main__':reconcile(Path(sys.argv[1]))
