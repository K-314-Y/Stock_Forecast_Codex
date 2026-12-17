"""Opt-in private experiment; no API, production imports or automatic execution."""
import argparse
from datetime import date
import json
import os
from pathlib import Path
import re
import secrets

from private_json_loader import (CUTOFF, SOURCE, FLAGS, MarketBar, PrivateStop,
                                 directory, load_private, stop)
from pipeline_v3 import Row, features_at, fit_ridge, evaluate, split_rows

OUTPUT_ROOT = Path(__file__).absolute().parent / 'private_runs'


def build_private_rows(bars):
    groups = {}
    for bar in bars:
        if (type(bar) is not MarketBar or bar.source != SOURCE
                or bar.session > CUTOFF):
            stop()
        groups.setdefault(bar.symbol, []).append(bar)
    rows = []
    for symbol, history in groups.items():
        if any(a.session >= b.session for a, b in zip(history, history[1:])):
            stop()
        for i in range(60, len(history) - 1):
            current, following = history[i:i + 2]
            if current.session > date(2026, 3, 30):
                continue
            assert current.session <= CUTOFF and following.session <= CUTOFF
            rows.append(Row(symbol, current.session, following.session,
                            features_at(history[:i + 1]), current.close,
                            following.close / current.close - 1,
                            following.close / following.open - 1, following))
    return rows


def experiment(bars):
    rows = build_private_rows(bars)
    train, validation = split_rows(rows)
    if not train or not validation:
        stop()
    assert all(r.asof <= CUTOFF and r.label_day <= CUTOFF and r.next_bar.session <= CUTOFF
               for r in rows)
    models = {target: fit_ridge(train, target) for target in ('r_cc', 'r_oc')}
    scores = {'five_day_reversal': lambda x: -x[0],
              **{f'ridge_{target}': model.predict for target, model in models.items()}}
    metrics = {name: evaluate(validation, score) for name, score in scores.items()}
    baseline = metrics['five_day_reversal']['ending_cash_after_tax']
    for value in metrics.values():
        value['cash_difference_vs_baseline'] = value['ending_cash_after_tax'] - baseline
    return dict(status='PROVISIONAL_PRIVATE_ONLY', source=SOURCE,
                authorization='TRAIN_NOT_AUTHORIZED', **dict.fromkeys(FLAGS, False),
                real_model_qualified=False, real_trading=False,
                json_full_file_parsed=True, physical_holdout_unread=False,
                holdout_enters_math=False, train_count=len(train), validation_count=len(validation),
                caveats=['PERSONAL_PRIVATE_USE_ONLY; NO_EXTERNAL_TRANSFER',
                         'RIGHTS_PIT_CALENDAR_AUTHENTICITY_UNVERIFIED',
                         'NO_MODEL_MARKET_PROVEN; NOT_AUTHENTICATED_FORWARD',
                         'FIXED_UNIVERSE_SELECTION_BIAS; CORPORATE_ACTION_REVIEW_INCOMPLETE',
                         'SYNTHETIC_TICK_1_JPY; FEE_EACH_SIDE_0.1_PERCENT_ASSUMPTIONS',
                         '100_SHARES; DAILY_CASH_150000_INITIAL; NO_BORROWING',
                         'NEXT_OPEN_FUNDING_REJECTION; SINGLE_PRICE_OR_ZERO_VOLUME_NO_FILL',
                         'NO_LIQUIDITY_IMPACT_MODEL; TAX_APPROXIMATION',
                         'NO_RAW_DATA_OR_MODEL_COEFFICIENT_EXPORT'], metrics=metrics)


def _write_report(run_id, report, *, output_root=None):
    """Reserve ID once; publish complete report via atomic, create-only hard link."""
    if type(run_id) is not str or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,63}', run_id):
        stop()
    root = Path(OUTPUT_ROOT if output_root is None else output_root)
    parent = directory(root.parent)
    try:
        try:
            os.mkdir(root.name, 0o700, dir_fd=parent)
        except FileExistsError:
            pass
    finally:
        os.close(parent)
    root_fd = directory(root, private_from=root)
    try:
        os.mkdir(run_id, 0o700, dir_fd=root_fd)  # Existing ID is always refused.
    finally:
        os.close(root_fd)
    fd = directory(root / run_id, private_from=root)
    temporary = '.pending_' + secrets.token_hex(16)
    try:
        content = json.dumps(report, allow_nan=False, sort_keys=True, indent=2).encode()
        out = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                      0o600, dir_fd=fd)
        try:
            os.fchmod(out, 0o600)
            with os.fdopen(out, 'wb', closefd=False) as stream:
                stream.write(content)
                stream.flush()
                os.fsync(out)
        finally:
            os.close(out)
        os.link(temporary, 'report.json', src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
        os.unlink(temporary, dir_fd=fd)
        os.fsync(fd)
    finally:
        os.close(fd)


def write_report(run_id, report, *, output_root=None):
    try:
        _write_report(run_id, report, output_root=output_root)
    except Exception:
        stop()


class SafeParser(argparse.ArgumentParser):
    def error(self, message):
        stop()


def main(argv=None):
    try:
        parser = SafeParser(description='Manual personal private experiment only', add_help=False)
        parser.add_argument('--execute', action='store_true')
        parser.add_argument('--personal-private-research', action='store_true')
        parser.add_argument('--pair', nargs=2, action='append', default=[])
        parser.add_argument('--sha256', nargs=2, action='append', default=[])
        parser.add_argument('--calendar')
        parser.add_argument('--id')
        args = parser.parse_args(argv)
        if not args.execute or not args.personal_private_research or not args.calendar or not args.id:
            stop()
        hashes = dict(args.sha256)
        if len(hashes) != len(args.sha256):
            stop()
        bars = load_private(args.pair, args.calendar, hashes)
        write_report(args.id, experiment(bars))
    except Exception:
        print('PRIVATE_EXPERIMENT_STOP')
        return 1
    print('PRIVATE_EXPERIMENT_COMPLETE')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
