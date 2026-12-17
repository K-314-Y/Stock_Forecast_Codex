"""Shared raw-only schema. No market ranks, adjusted prices, or model features."""
import math
import re

LETTERS = 'ACDFGHJKLMNPRSTUWXY'
SPECIFIC_CODE = re.compile(r'[0-9][0-9' + LETTERS + r'][0-9][0-9' + LETTERS + r']')
FIELDS = ('session_date', 'ticker', 'open', 'high', 'low', 'close', 'volume',
          'adjustment_factor', 'source_adjustment_factor', 'factor_source_session',
          'trading_value', 'split', 'dividend', 'available_at',
          'open_time', 'opening_unavailable', 'special_quote', 'limit_up', 'limit_down', 'halted')


def normalize_ticker(value, source):
    value = str(value)
    if source == 'KAGGLE_JPX_COMPETITION' and SPECIFIC_CODE.fullmatch(value):
        return value + '0'
    if source == 'KAGGLE_JPX_COMPETITION' and len(value) == 5 and value[-1] in '123456789' and SPECIFIC_CODE.fullmatch(value[:4]):
        return value  # Kaggle also contains five-character preferred-share codes.
    if source == 'JQUANTS_V2_API' and len(value) == 5 and value[-1] in '0123456789' and SPECIFIC_CODE.fullmatch(value[:4]):
        return value  # Preserve the fifth share-class character, including nonzero classes.
    raise ValueError('UNKNOWN_TICKER_FORMAT_NO_AUTOMATIC_CONVERSION')


def number(value):
    try:
        value = float(value)
        return value if math.isfinite(value) else None
    except (ValueError, TypeError):
        return None


def factor_to_split(value):
    factor = number(value)
    return 1 / factor if factor is not None and factor > 0 else ''


def normalize_bar(raw, source, previous_factor=None, previous_session=None):
    mapping = (dict(ticker='SecuritiesCode', open='Open', high='High', low='Low', close='Close',
                    volume='Volume', adjustment_factor='AdjustmentFactor')
               if source == 'KAGGLE_JPX_COMPETITION' else
               dict(ticker='Code', open='O', high='H', low='L', close='C', volume='Vo', adjustment_factor='AdjFactor'))
    result = {name: raw.get(mapping[name]) for name in mapping}
    native = result['adjustment_factor']
    # Kaggle stores the factor on the last cum-rights row; J-Quants on the
    # ex-rights row. Preserve native values and align only the event metadata.
    # No price-based event guessing and no backward/forward adjusted OHLC.
    effective = previous_factor if source == 'KAGGLE_JPX_COMPETITION' else native
    result.update(session_date=raw['Date'], ticker=normalize_ticker(result['ticker'], source),
                  adjustment_factor=effective, source_adjustment_factor=native,
                  factor_source_session=previous_session if source == 'KAGGLE_JPX_COMPETITION' else raw['Date'],
                  trading_value=raw.get('Va') if source == 'JQUANTS_V2_API' else '',
                  split=factor_to_split(effective), dividend='', available_at='', open_time='',
                  opening_unavailable='UNKNOWN', special_quote='UNKNOWN', limit_up='UNKNOWN', limit_down='UNKNOWN', halted='UNKNOWN')
    return {name: result[name] for name in FIELDS}


def cross_day_diagnostic(previous_close, raw_open, raw_close, adjustment_factor):
    previous_close, raw_open, raw_close, factor = map(number, (previous_close, raw_open, raw_close, adjustment_factor))
    if any(v is None or v <= 0 for v in (previous_close, raw_open, raw_close, factor)):
        return None
    return dict(raw_gap=raw_open / previous_close - 1, raw_close_to_close=raw_close / previous_close - 1,
                factor_normalized_gap=raw_open / (previous_close * factor) - 1,
                factor_normalized_close_to_close=raw_close / (previous_close * factor) - 1,
                intraday_raw_ratio=raw_close / raw_open - 1)
