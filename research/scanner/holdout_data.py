"""Strict raw-only input contract for the isolated Scanner holdout study."""
import bisect
import csv
import json
import math
from datetime import datetime
from pathlib import Path

from .data import JST, assemble, aware, bar, digest_file, outcomes, price_valid, session_date
from .features import raw_scales


def split_sessions(sessions):
    if len(sessions) < 70 or sessions != sorted(set(sessions)):
        raise ValueError('ORDERED_CALENDAR_AND_65_BURN_IN_PLUS_DEV_TEST_REQUIRED')
    if any(session_date(s) != s for s in sessions):
        raise ValueError('EXPLICIT_DATE_SESSIONS_REQUIRED')
    count = math.floor((len(sessions) - 65) * .6)
    return dict(burn_in=sessions[:65], dev=sessions[65:65 + count],
                test=sessions[65 + count:])


def read_manifest(path):
    manifest = json.loads(Path(path).read_text(encoding='utf-8'))
    if manifest.get('price_basis') != 'RAW_OHLC':
        raise ValueError('NATIVE_RAW_OHLC_REQUIRED_NO_ADJUSTED_OR_RECONSTRUCTED_PRICES')
    if manifest.get('volume_basis') != 'RAW_SHARES':
        raise ValueError('RAW_VOLUME_REQUIRED')
    if not manifest.get('raw_basis_evidence'):
        raise ValueError('RAW_PRICE_AND_VOLUME_SOURCE_EVIDENCE_REQUIRED')
    if manifest.get('turnover_basis') not in ('ACTUAL_RAW_JPY', 'RAW_CLOSE_TIMES_RAW_VOLUME_PROXY'):
        raise ValueError('EXPLICIT_TURNOVER_BASIS_REQUIRED')
    # A fixed list cannot certify delisted coverage or historical membership.
    if manifest.get('universe_point_in_time_status') not in ('PARTIAL', 'UNKNOWN', 'FIXED_CURRENT_UNIVERSE'):
        raise ValueError('FIXED_MANIFEST_CANNOT_CERTIFY_FULL_PIT')
    for member in manifest['members']:
        if not all(isinstance(member.get(k), str) and member[k]
                   for k in ('ticker', 'exchange', 'currency', 'security_type')):
            raise ValueError('MEMBER_IDENTITY_REQUIRED')
    if not manifest.get('provider') or not manifest.get('session_calendar_status'):
        raise ValueError('SOURCE_AND_EXPLICIT_CALENDAR_STATUS_REQUIRED')
    aware(manifest['retrieved_at'])
    split_sessions(manifest['sessions'])
    return manifest


def load_raw(path, manifest_path, through=None):
    manifest = read_manifest(manifest_path)
    sessions = [s for s in manifest['sessions'] if through is None or s <= through]
    all_sessions = set(manifest['sessions'])
    members = {m['ticker'] for m in manifest['members']}
    rows = []
    with Path(path).open(encoding='utf-8', newline='') as stream:
        reader = csv.DictReader(stream)
        required = {'ticker', 'session_date', 'open', 'high', 'low', 'close', 'volume'}
        if manifest['turnover_basis'] == 'ACTUAL_RAW_JPY':
            required.add('trading_value')
        if not required <= set(reader.fieldnames or []):
            raise ValueError('RAW_CSV_COLUMNS_MISSING')
        for raw in reader:
            day = raw['session_date']
            if day not in all_sessions or raw['ticker'] not in members:
                raise ValueError('BAR_OUTSIDE_DECLARED_CALENDAR_OR_MEMBERS')
            # Calibration never parses Test price/volume/outcome values.
            if through is not None and day > through:
                continue
            row = bar(raw, day, 'raw_input')
            if row['available_at'] and aware(row['available_at']).date().isoformat() < day:
                raise ValueError('DAILY_BAR_AVAILABLE_BEFORE_ITS_SESSION')
            if row['split'] is not None and row['split'] < 0:
                raise ValueError('NEGATIVE_SPLIT_RATIO')
            rows.append((raw['ticker'], row))
    metadata = dict(price_basis='RAW_OHLC', volume_basis='RAW_SHARES',
                    input_kind='RAW_FIXED_MANIFEST_HOLDOUT',
                    universe_point_in_time_status=manifest['universe_point_in_time_status'],
                    session_calendar_status=manifest['session_calendar_status'],
                    turnover_basis=manifest['turnover_basis'], raw_basis_evidence=manifest['raw_basis_evidence'],
                    raw_basis_verified_by_harness=False, survivorship_bias_removed=False)
    provenance = dict(raw_input=dict(path=str(Path(path).resolve()), sha256=digest_file(path),
        manifest_path=str(Path(manifest_path).resolve()), manifest_sha256=digest_file(manifest_path),
        retrieved_at=manifest['retrieved_at'], provider=manifest['provider']))
    return assemble(rows, manifest['members'], sessions, provenance, metadata)


class Panel:
    """Precompute causal arrays without pooling or compressing missing session slots."""
    def __init__(self, dataset, config):
        self.dataset, self.config = dataset, config
        self.sessions = dataset['sessions']
        self.cutoffs = [datetime.fromisoformat(s + 'T08:15:00').replace(tzinfo=JST) for s in self.sessions]
        self.tickers = {}
        for member in dataset['members']:
            ticker = member['ticker']
            bars = [dataset['bars'].get((ticker, s)) for s in self.sessions]
            returns = [outcomes(b, bars[i-1] if i else None, 'RAW_OHLC', config)
                       for i, b in enumerate(bars)]
            oc = [r['intraday_return'] if b and b['volume'] is not None and b['volume'] > 0 else None
                  for b, r in zip(bars, returns)]
            ranges = [(b['high']-b['low'])/b['open'] if price_valid(b) else None for b in bars]
            volumes = [b['volume'] if b and b['volume'] is not None and b['volume'] >= 0 else None for b in bars]
            turnover, ready = [], [0] * (len(bars) + 1)
            for i, b in enumerate(bars):
                value = b['trading_value'] if b else None
                if dataset['metadata']['turnover_basis'] == 'RAW_CLOSE_TIMES_RAW_VOLUME_PROXY':
                    value = b['close'] * volumes[i] if price_valid(b) and volumes[i] is not None else None
                turnover.append(value if value is not None and value >= 0 and price_valid(b) else None)
                if price_valid(b):
                    stamp = b['available_at'] or self.sessions[i] + 'T18:00:00+09:00'
                    first_ready = max(i + 1, bisect.bisect_left(self.cutoffs, aware(stamp)))
                    ready[first_ready] += 1
            for i in range(1, len(ready)):
                ready[i] += ready[i-1]
            self.tickers[ticker] = dict(member=member, bars=bars, oc=oc, ranges=ranges,
                volumes=volumes, turnover=turnover, visible_history_count=ready,
                outcomes=returns)

    def scales(self, ticker, i):
        p = self.tickers[ticker]
        return raw_scales(p['oc'], p['bars'], i, self.cutoffs[i], self.config)
