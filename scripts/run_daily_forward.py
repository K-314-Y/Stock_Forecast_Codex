"""Explicit daily entry; provider transport is injected by its authorized owner.

Run as a module from the repository root. Importing this module performs no
acquisition or execution. CLI execution requires --execute and a live connector
callable exported as MODULE:CALLABLE; see docs/DAILY_FORECAST_REFACTOR.md.
"""
import argparse
from dataclasses import replace
import importlib
import json

from engine import execution_policy as policy
from engine import parallel_runner
from engine import local_results
from providers.jp.bigdata import forward as adapter


def run_daily(target_session, fetch_company_overview, *, store=None, targets=None,
              model_refs=None, fresh_max_attempts=1):
    """Connect the existing daily runner, resolver and approved live route."""
    if not callable(fetch_company_overview):
        raise ValueError('AUTHORIZED_LIVE_CONNECTOR_REQUIRED')
    if type(fresh_max_attempts) is not int or not 1 <= fresh_max_attempts <= 3:
        raise ValueError('FRESH_MAX_ATTEMPTS_INVALID')
    capture = local_results.FreshCapture(fetch_company_overview)
    routes = {concept: [replace(route, max_attempts=fresh_max_attempts)
                        if route.name == 'bigdata-fmp-fresh' else route
                        for route in configured]
              for concept, configured in adapter.daily_routes(capture).items()}
    result = parallel_runner.run_forward(scope=policy.SCOPE, target_session=target_session,
        routes=routes, store=store,
        targets=targets, model_refs=model_refs)
    try:
        result['local_results'] = local_results.export_run(result, store=store,
            observations=capture.observations, metrics=capture.metrics())
    except Exception:
        # No provider error text/credentials in reporting warnings. A sharing
        # failure must not revoke an already frozen canonical Forecast.
        result['warnings'].append('LOCAL_RESULTS_EXPORT_FAILED')
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--target-session', required=True)
    parser.add_argument('--fetcher', required=True, metavar='MODULE:CALLABLE',
                        help='authorized synchronous live company-overview connector')
    parser.add_argument('--execute', action='store_true', help='explicitly execute the daily runner')
    parser.add_argument('--fresh-max-attempts', type=int, choices=(1, 2, 3), default=1,
                        help='existing Fresh route attempts, bounded by the Official cutoff')
    args = parser.parse_args(argv)
    if not args.execute:
        parser.error('--execute is required; importing/help never fetches inputs')
    module, separator, name = args.fetcher.partition(':')
    if not separator or not module or not name or '.' in name:
        parser.error('--fetcher must be MODULE:CALLABLE')
    fetcher = getattr(importlib.import_module(module), name)
    result = run_daily(args.target_session, fetcher, fresh_max_attempts=args.fresh_max_attempts)
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result['status'] == 'RUN' else 1


if __name__ == '__main__':
    raise SystemExit(main())
