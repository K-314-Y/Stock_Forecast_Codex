"""Bind the existing authorized Bigdata/FMP connector to daily input routes.

The controller supplies a synchronous callback (*, ticker, isin), returning the
Fresh envelope structuredContent.company_overview. This is a local interface,
not the name/signature of a published Bigdata tool. adapter.CompanyOverviewAdapter
binds the actual find_securities / bigdata_company_tearsheet tool interfaces;
live.fetch_company_overview supplies the concrete host IPC callback.
The existing Fresh bridge validates identity, session and PIT in memory only.
"""
from functools import partial

from engine import fresh_bridge as fresh
from engine import forward_trial_inputs as inputs
from engine import minimal_trial as core


def daily_routes(fetch_company_overview):
    if not callable(fetch_company_overview):
        raise ValueError('AUTHORIZED_LIVE_CONNECTOR_REQUIRED')
    callbacks = {ticker: partial(fetch_company_overview, ticker=ticker,
                                 isin=fresh.CORE_ISINS[ticker]) for ticker in core.CORE}
    return inputs.daily_routes(callbacks)
