"""Adapt the published Bigdata tools to the existing Fresh callback contract.

``call_tool(name, arguments)`` is synchronous and returns an MCP CallToolResult.
Only the two published tools below are used. No credentials, HTTP endpoint,
provider fallback, stored response or model logic belongs in this adapter.
"""
import hashlib
import inspect
import json
import math
from datetime import datetime

from engine import fresh_bridge as fresh
from engine import minimal_trial as core

FIND_SECURITIES = 'mcp__codex_apps__bigdata_com_find_securities'
COMPANY_TEARSHEET = 'mcp__codex_apps__bigdata_com_bigdata_company_tearsheet'
TOOL_NAMES = frozenset((FIND_SECURITIES, COMPANY_TEARSHEET))


def _payload(response):
    """Accept structured MCP JSON or one JSON text block; never parse prose."""
    if not isinstance(response, dict) or response.get('isError'):
        raise ValueError('BIGDATA_PROVIDER_RESPONSE_ERROR')
    if response.get('structuredContent') is not None:
        payload = response['structuredContent']
    else:
        content = response.get('content')
        if (not isinstance(content, list) or len(content) != 1
                or not isinstance(content[0], dict) or content[0].get('type') != 'text'):
            raise ValueError('BIGDATA_JSON_RESPONSE_REQUIRED')
        try:
            payload = json.loads(content[0]['text'])
        except (KeyError, TypeError, ValueError):
            raise ValueError('BIGDATA_JSON_RESPONSE_REQUIRED') from None
    return payload


def _public_company(response, ticker, isin):
    payload = _payload(response)
    # find_securities currently returns JSON text containing a singleton array.
    if isinstance(payload, list) and len(payload) == 1:
        payload = payload[0]
    if not isinstance(payload, dict) or not isinstance(payload.get('results'), list):
        raise ValueError('BIGDATA_SECURITY_RESULTS_REQUIRED')
    matches = []
    for row in payload['results']:
        if not isinstance(row, dict):
            continue
        isins, listings = row.get('isin_values'), row.get('listing_values')
        if (isinstance(isins, list) and isin in isins and isinstance(listings, list)
                and any(value in listings for value in (f'XTKS:{ticker}', f'XJPX:{ticker}'))):
            matches.append(row)
    if len(matches) != 1:
        raise ValueError('BIGDATA_SECURITY_IDENTITY_NOT_UNIQUE')
    row = matches[0]
    if (row.get('security_type') != 'COMPANY' or row.get('listing_type') != 'PUBLIC'
            or not isinstance(row.get('id'), str) or not row['id'].strip()):
        raise ValueError('BIGDATA_PUBLIC_COMPANY_REQUIRED')
    return row['id']


def normalize_company_overview(response, *, ticker, isin):
    """Copy only provider-supplied values into the existing bridge envelope."""
    if ticker not in core.CORE or fresh.CORE_ISINS[ticker] != isin:
        raise ValueError('BIGDATA_CORE_IDENTITY_REQUIRED')
    payload = _payload(response)
    overview = payload.get('company_overview') if isinstance(payload, dict) else None
    if not isinstance(overview, dict):
        raise ValueError('BIGDATA_COMPANY_OVERVIEW_REQUIRED')
    if overview.get('isin') != isin:
        raise ValueError('BIGDATA_OVERVIEW_IDENTITY_MISMATCH')
    if (overview.get('exchange') != 'JPX' or overview.get('currency') != 'JPY'
            or not isinstance(overview.get('source'), dict)
            or overview['source'].get('provider_id') != 'FMP'):
        raise ValueError('BIGDATA_FMP_JPX_JPY_REQUIRED')
    price = overview.get('price')
    if type(price) not in (int, float) or not math.isfinite(price) or price <= 0:
        raise ValueError('BIGDATA_POSITIVE_PRICE_REQUIRED')
    for field in ('timestamp', 'as_of_utc_timestamp'):
        if field == 'as_of_utc_timestamp' and overview.get(field) is None:
            continue
        try:
            stamp = datetime.fromisoformat(overview[field])
            if stamp.utcoffset() is None:
                raise ValueError
        except (KeyError, TypeError, ValueError):
            raise ValueError('BIGDATA_PROVIDER_TIMESTAMP_REQUIRED') from None
    normalized = {key: overview[key] for key in ('price', 'timestamp', 'isin', 'exchange', 'currency')}
    normalized['source'] = {'provider_id': overview['source']['provider_id']}
    if overview.get('as_of_utc_timestamp') is not None:
        normalized['as_of_utc_timestamp'] = overview['as_of_utc_timestamp']
    # Bind the original MCP response hash without retaining its content. The
    # bridge hashes this complete normalized envelope in its existing audit.
    return {'structuredContent': {'company_overview': normalized},
            'provider_response_sha256': hashlib.sha256(core.canonical_bytes(response)).hexdigest()}


class CompanyOverviewAdapter:
    """A real ``(*, ticker, isin)`` callback, backed by named MCP tool calls."""

    def __init__(self, call_tool):
        if not callable(call_tool) or inspect.iscoroutinefunction(call_tool):
            raise ValueError('BIGDATA_SYNCHRONOUS_TOOL_CALLER_REQUIRED')
        self._call_tool = call_tool
        self.request_count = 0

    def _call(self, name, arguments):
        self.request_count += 1
        response = self._call_tool(name, arguments)
        if inspect.isawaitable(response):
            if inspect.iscoroutine(response):
                response.close()
            raise ValueError('BIGDATA_SYNCHRONOUS_TOOL_CALLER_REQUIRED')
        return response

    def __call__(self, *, ticker, isin):
        if ticker not in core.CORE or fresh.CORE_ISINS[ticker] != isin:
            raise ValueError('BIGDATA_CORE_IDENTITY_REQUIRED')
        entity_id = _public_company(self._call(FIND_SECURITIES, {
            'query': ticker, 'countries': ['JP'], 'listing_type': 'PUBLIC',
            'security_types': ['COMPANY']}), ticker, isin)
        response = self._call(COMPANY_TEARSHEET, {
            'rp_entity_id': entity_id, 'company_type': 'Public',
            'sections': ['company_overview'], 'include_source_attribution': True})
        return normalize_company_overview(response, ticker=ticker, isin=isin)
