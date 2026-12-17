"""Synthetic cross-source protocol tests; no real Test prices or API access."""
import copy
import csv
import json
import tempfile
import unittest
from datetime import date,timedelta
from pathlib import Path
from unittest.mock import patch

from . import cross_source as cs, holdout as h, holdout_data as hd, oos_acquire as oa
from . import kaggle_ingest as ki
from .raw_schema import FIELDS,normalize_ticker,normalize_bar,factor_to_split,cross_day_diagnostic
from .test_holdout import raw_fixture,write_input


class SchemaTests(unittest.TestCase):
    def test_ticker_numeric_and_letters_are_lossless(self):
        for code in ('1301','130A','9A76','9A7A','2P11'):
            self.assertEqual(normalize_ticker(code,'KAGGLE_JPX_COMPETITION'),code+'0')
            self.assertEqual(normalize_ticker(code+'0','JQUANTS_V2_API'),code+'0')
        self.assertEqual(normalize_ticker('25935','KAGGLE_JPX_COMPETITION'),'25935')
        self.assertEqual(normalize_ticker('25935','JQUANTS_V2_API'),'25935')
        self.assertNotEqual(normalize_ticker('25935','JQUANTS_V2_API'),'25930')

    def test_unknown_code_formats_are_not_guessed(self):
        for code in ('130','13010','1301.0','130a','ABCD','1B7A','1A7O','130A.T',' 1301'):
            with self.assertRaises(ValueError):normalize_ticker(code,'KAGGLE_JPX_COMPETITION')
        for code in ('1301','130A','130A.T','ABCD0'):
            with self.assertRaises(ValueError):normalize_ticker(code,'JQUANTS_V2_API')

    def test_both_source_schemas_and_raw_factor_are_identical(self):
        kaggle=dict(Date='2020-01-06',SecuritiesCode='1301',Open=1000,High=1010,Low=990,Close=1005,Volume=2000,AdjustmentFactor=1,Target=9999)
        jq=dict(Date='2020-01-06',Code='13010',O=1000,H=1010,L=990,C=1005,Vo=2000,AdjFactor=.5,AdjO=1,AdjC=999999,Va=1000000)
        a,b=normalize_bar(kaggle,'KAGGLE_JPX_COMPETITION',.5,'2019-12-30'),normalize_bar(jq,'JQUANTS_V2_API')
        self.assertEqual(tuple(a),FIELDS);self.assertEqual(tuple(b),FIELDS)
        for key in FIELDS:
            if key not in ('trading_value','source_adjustment_factor','factor_source_session'):self.assertEqual(a[key],b[key])
        self.assertEqual(a['open'],1000);self.assertEqual(a['split'],2)
        self.assertEqual(a['source_adjustment_factor'],1)
        self.assertEqual(a['factor_source_session'],'2019-12-30')
        self.assertNotIn('Target',a);self.assertNotIn('AdjO',b)

    def test_kaggle_first_factor_unknown_is_not_imputed(self):
        raw=dict(Date='2020-01-06',SecuritiesCode='1301',AdjustmentFactor=.5)
        r=normalize_bar(raw,'KAGGLE_JPX_COMPETITION')
        self.assertEqual(r['source_adjustment_factor'],.5)
        self.assertIsNone(r['adjustment_factor']);self.assertEqual(r['split'],'')

    def test_factor_split_reverse_and_invalid_edge_cases(self):
        self.assertEqual(factor_to_split('.5'),2)
        self.assertEqual(factor_to_split(2),.5)
        self.assertEqual(factor_to_split(1),1)
        for value in (None,'',0,-1,float('nan'),float('inf')):self.assertEqual(factor_to_split(value),'')

    def test_cross_day_adjustment_never_changes_intraday_raw_ratio(self):
        r=cross_day_diagnostic(1000,500,510,.5)
        self.assertEqual(r['raw_gap'],-.5);self.assertEqual(r['factor_normalized_gap'],0)
        self.assertAlmostEqual(r['intraday_raw_ratio'],.02)
        r=cross_day_diagnostic(100,200,190,2)
        self.assertEqual(r['factor_normalized_gap'],0)
        self.assertAlmostEqual(r['intraday_raw_ratio'],-.05)
        self.assertIsNone(cross_day_diagnostic(100,200,190,0))

    def test_cached_panel_is_exactly_original_and_future_invariant(self):
        ds=raw_fixture(4,100)
        original=hd.Panel(ds,h.config());cached=cs.CachedPanel(ds,h.config())
        for t in original.tickers:
            for i in (0,20,65,66,90,99):
                self.assertEqual(original.scales(t,i),cached.scales(t,i))
                self.assertEqual(original.scales(t,i),cached.scales(t,i))
        before=h.session_rows(cached,90,'B')
        altered=copy.deepcopy(ds)
        for (ticker,day),bar in altered['bars'].items():
            if day>=ds['sessions'][90]:bar.update(open=700,high=800,low=600,close=750,volume=1,split=5)
        after=h.session_rows(cs.CachedPanel(altered,h.config()),90,'B')
        for a,b in zip(before,after):
            for field in ('universe_status','universe_reasons','features','scores','scorable','median_turnover_20d'):
                self.assertEqual(a[field],b[field])

    def test_storage_compaction_keeps_original_input_values(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);write_input(root,raw_fixture(4,100))
            ordinary=hd.load_raw(root/'bars.csv',root/'manifest.json')
            compact=cs.load_panel_input(root)
            self.assertEqual(ordinary,compact)

    def test_proxy_ignores_actual_trading_value_for_both_sources(self):
        ds=raw_fixture(4,100);ds['metadata']['turnover_basis']='RAW_CLOSE_TIMES_RAW_VOLUME_PROXY'
        for b in ds['bars'].values():b['trading_value']=0
        first=hd.Panel(ds,h.config())
        for b in ds['bars'].values():b['trading_value']=10**20
        second=hd.Panel(ds,h.config())
        self.assertEqual(h.universe(first,90),h.universe(second,90))

    def test_extra_precision_enrichment_are_count_based(self):
        rows=[dict(selected_observed_n=8,selected_n=10,selected_missing_n=2,large_move_hits=4,
                   universe_large_moves=20,universe_observed_n=100)]
        r=cs.extended_metrics(rows)[0]
        self.assertEqual(r['large_move_precision'],.5);self.assertEqual(r['enrichment'],2.5)
        self.assertEqual(r['large_move_precision_lower'],.4);self.assertEqual(r['large_move_precision_upper'],.6)

    def test_structural_initial_slot_kept_in_paired_but_not_coverage_gate(self):
        rows=[dict(session_date='2024-10-01',scorable_n=0),dict(session_date='2024-10-02',scorable_n=500)]
        paired=[dict(session_date='2024-10-01'),dict(session_date='2024-10-02')]
        with patch.object(cs.hm,'decision',return_value={}) as decide:
            cs.adoption_decision(rows,paired,'range_abnormal',{},'2024-10-01')
        self.assertEqual(decide.call_args.args[0],[rows[1]])
        self.assertIs(decide.call_args.args[1],paired)


class ProtocolTests(unittest.TestCase):
    def prepare(self,root):
        inp=root/'input';inp.mkdir()
        write_input(inp,raw_fixture(4,100))
        p=inp/'manifest.json';m=json.loads(p.read_text());m['provider']='KAGGLE_JPX_COMPETITION';p.write_text(json.dumps(m))
        (inp/'data_quality.json').write_text('{}')
        return inp

    def test_development_uses_all_post_65_sessions_and_freezes_before_test(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);inp=self.prepare(root)
            with patch.object(h,'HERE',root):
                cs.develop('synthetic',inp)
                target=root/'runs'/'synthetic';lock=cs.verify_freeze(target)
                spec=lock['specification']
                self.assertEqual(len(spec['dev_burn_in']),65)
                self.assertEqual(len(spec['dev_evaluation_sessions']),35)
                self.assertEqual(spec['selected_floor'],.001)
                self.assertFalse(spec['test_performance_read'])
                self.assertFalse((target/'test_started.json').exists())
                with self.assertRaises(FileExistsError):cs.develop('synthetic',inp)
                with patch.object(cs,'source_hashes',return_value={}):
                    with self.assertRaisesRegex(ValueError,'FROZEN_SPEC_OR_CODE_CHANGED'):cs.verify_freeze(target)

    def test_spec_change_refused_before_test_input_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);inp=self.prepare(root)
            with patch.object(h,'HERE',root):
                cs.develop('synthetic',inp)
                target=root/'runs'/'synthetic';p=target/'spec_freeze.json'
                lock=json.loads(p.read_text());lock['specification']['selected_floor']=.5;p.write_text(json.dumps(lock))
                with patch.object(hd,'read_manifest',side_effect=AssertionError('TEST_MUST_NOT_BE_READ')):
                    with self.assertRaises(ValueError):cs.evaluate('synthetic',root/'nonexistent_test')
                self.assertFalse((target/'test_started.json').exists())

    def test_acquisition_whole_market_dates_and_complete_input_reuse(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);target=root/'run';target.mkdir();out=root/'out'
            days=[];day=date(2024,7,25)
            while len(days)<70:
                if day.weekday()<5:days.append(day.isoformat())
                day+=timedelta(days=1)
            events=[]
            class FakeClient:
                def __init__(self,key,rpm,cache):
                    events.append(('client_rpm',rpm));self.requests=0;self.cache_hits=0
                def get(self,path,params):
                    self.requests+=1;events.append((path,dict(params)))
                    if path=='/markets/calendar':return [dict(Date=d,HolDiv='1') for d in days]
                    if path=='/equities/master':return [dict(Code='13010',Mkt='0111',ProdCat='011')]
                    if params['date'] not in days:raise oa.ApiError(400,[days[0],days[-1]])
                    return [dict(Date=params['date'],Code='13010',O=1000,H=1010,L=990,C=1005,Vo=1000000,AdjFactor=1,Va=999999)]
            def verify(_):events.append(('freeze_verified',True));return dict(sha256='synthetic')
            with patch.object(oa,'HERE',root),patch.object(h,'destination',return_value=target),patch.object(oa,'verify_freeze',side_effect=verify),patch.object(oa,'input_directory',side_effect=lambda p:(p.mkdir(exist_ok=True) or p)),patch.object(oa,'Client',FakeClient),patch.object(oa,'load_env',return_value=''):
                oa.acquire('synthetic',out)
                self.assertEqual(events[0],('freeze_verified',True))
                self.assertIn(('client_rpm',5),events)
                requests=[params for path,params in events if path=='/equities/bars/daily']
                self.assertTrue(all(set(p)=={'date'} for p in requests))
                manifest=json.loads((out/'manifest.json').read_text())
                self.assertEqual(manifest['turnover_basis'],'RAW_CLOSE_TIMES_RAW_VOLUME_PROXY')
                self.assertEqual(len(manifest['sessions'][65:]),5)
                self.assertFalse(manifest['individual_bar_ticker_requests'])
                n=len(events);oa.acquire('synthetic',out)
                self.assertEqual(len(events),n+1) # Freeze checked; no new client/request.


class KaggleConversionTests(unittest.TestCase):
    def test_duplicates_preserved_and_forbidden_stock_attributes_unused(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);source=root/'source';source.mkdir();out=root/'output';out.mkdir()
            for i,name in enumerate(ki.FILES):
                p=source/name;p.parent.mkdir(exist_ok=True)
                with p.open('w',newline='') as stream:
                    fields=['Date','SecuritiesCode','Open','High','Low','Close','Volume','AdjustmentFactor','Target']
                    w=csv.DictWriter(stream,fieldnames=fields);w.writeheader()
                    w.writerow(dict(Date='2020-01-06',SecuritiesCode='1301',Open=1000,High=1010,Low=990,Close=1000+i,Volume=1000000,AdjustmentFactor=1,Target=999))
            (source/'data_specifications').mkdir();(source/'data_specifications'/'stock_price_spec.csv').write_text('synthetic source spec')
            (source/'stock_list.csv').write_text('SecuritiesCode,Name,Section/Products,Universe0,NewIndexSeriesSize,MarketCapitalization\n1301,Synthetic,First Section (Domestic),False,SHOULD_NOT_BE_USED,0\n')
            holidays=root/'holiday.csv';holidays.write_text('date,name\n2020/1/1,holiday\n')
            with patch.object(ki,'input_directory',side_effect=lambda p:p):ki.build(source,out,holidays)
            dup=json.loads((out/'duplicates.json').read_text());self.assertEqual(dup['duplicate_keys'],1)
            self.assertEqual(dup['conflicting_keys'],1)
            with (out/'bars.csv').open() as stream:rows=list(csv.DictReader(stream))
            self.assertEqual(len(rows),4);self.assertEqual(len({r['close'] for r in rows}),4)
            manifest=json.loads((out/'manifest.json').read_text())
            self.assertEqual(manifest['members'][0]['security_type'],'ORDINARY_EQUITY')
            self.assertFalse(manifest['stock_list_usage']['prohibited_fields_used'])


if __name__=='__main__':unittest.main()
