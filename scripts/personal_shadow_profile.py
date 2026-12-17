#!/usr/bin/env python3
"""Read-only, offline profile validator. No runtime/model imports or forecasts."""
import argparse
import json
import os
import re
import stat
import sys

MAX_BYTES = 16 * 1024
FACTORS = ('technical', 'news', 'fundamental')
VERSION = 'personal-shadow-profile-v1'


class InvalidProfile(ValueError):
    """Only fixed, non-sensitive error codes may be used."""


def fail(code):
    raise InvalidProfile(code)


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            fail('DUPLICATE_KEY')
        result[key] = value
    return result


def reject_constant(_value):
    fail('NON_FINITE_NUMBER')


def read_profile(path):
    """Walk directory descriptors: reject symlinks in every path component.

    O_NOFOLLOW plus descriptor stat avoids link substitution at open time.
    Limit both metadata size and actual bytes read; never open a FIFO blocking.
    """
    directory = None
    fd = None
    try:
        if not isinstance(path, str) or not path or '\x00' in path:
            fail('UNSAFE_PATH')
        parts = [p for p in path.split('/') if p and p != '.']
        if not parts or '..' in parts:
            fail('UNSAFE_PATH')
        directory = os.open('/' if path.startswith('/') else '.',
                            os.O_RDONLY | os.O_DIRECTORY)
        for part in parts[:-1]:
            next_dir = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                               dir_fd=directory)
            os.close(directory)
            directory = next_dir
        fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                     dir_fd=directory)
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
            fail('UNSAFE_FILE')
        if before.st_size > MAX_BYTES:
            fail('PROFILE_TOO_LARGE')
        chunks = bytearray()
        while len(chunks) <= MAX_BYTES:
            chunk = os.read(fd, MAX_BYTES + 1 - len(chunks))
            if not chunk:
                break
            chunks.extend(chunk)
        if len(chunks) > MAX_BYTES:
            fail('PROFILE_TOO_LARGE')
        after = os.fstat(fd)
        if (after.st_nlink != 1 or before.st_size != after.st_size or
                before.st_mtime_ns != after.st_mtime_ns or
                before.st_ctime_ns != after.st_ctime_ns):
            fail('FILE_CHANGED')
        return json.loads(chunks.decode('utf-8'), object_pairs_hook=unique_object,
                          parse_constant=reject_constant)
    except (OSError, UnicodeError, ValueError, RecursionError) as exc:
        if isinstance(exc, InvalidProfile):
            raise
        fail('INVALID_INPUT')
    finally:
        if fd is not None:
            os.close(fd)
        if directory is not None:
            os.close(directory)


def exact_object(value, keys):
    if type(value) is not dict or set(value) != set(keys):
        fail('INVALID_OBJECT_KEYS')


def validate(profile):
    exact_object(profile, ('schema_version', 'profile_id', 'prediction_weights',
                           'display_priorities', 'selection', 'missing_policy'))
    if profile['schema_version'] != VERSION:
        fail('INVALID_SCHEMA_VERSION')
    slug = profile['profile_id']
    if type(slug) is not str or re.fullmatch(r'[a-zA-Z0-9]+(?:-[a-zA-Z0-9]+)*', slug) is None:
        fail('INVALID_PROFILE_ID')
    for field in ('prediction_weights', 'display_priorities'):
        weights = profile[field]
        exact_object(weights, FACTORS)
        if any(type(v) is not int or not 0 <= v <= 100 for v in weights.values()):
            fail('INVALID_WEIGHT')
        if sum(weights.values()) != 100:
            fail('INVALID_WEIGHT_SUM')
    selection = profile['selection']
    exact_object(selection, ('universe', 'horizon', 'risk_tolerance'))
    for key, allowed in (('universe', ('CORE6', 'SCANNER500')),
                         ('horizon', ('1D_INTRADAY',)),
                         ('risk_tolerance', ('LOW', 'MEDIUM', 'HIGH'))):
        if type(selection[key]) is not str or selection[key] not in allowed:
            fail('INVALID_SELECTION')
    if profile['missing_policy'] not in ('REPORT_UNAVAILABLE', 'HOLD_PERSONAL_PREDICTION'):
        fail('INVALID_MISSING_POLICY')


def preview(profile):
    validate(profile)
    warnings = [factor.upper() + '_PREDICTION_FACTOR_NOT_READY'
                for factor in FACTORS if profile['prediction_weights'][factor] > 0]
    scope = 'UNSUPPORTED_ACTUAL_SCOPE' if profile['selection']['universe'] == 'SCANNER500' else 'CONFIGURATION_ONLY'
    if scope == 'UNSUPPORTED_ACTUAL_SCOPE':
        warnings.append('SCANNER500_ACTUAL_SCOPE_UNSUPPORTED')
    return {'validation_status': 'VALID', 'configuration_status': 'CONFIGURED_ONLY',
            'forecast_generated': False, 'official_mutated': False,
            'per_user_probabilities': None,
            'prediction_weights': dict(profile['prediction_weights']),
            'display_priorities': dict(profile['display_priorities']),
            'selection': dict(profile['selection']),
            'missing_policy': profile['missing_policy'],
            'unavailable_prediction_factors': {factor: 'NOT_READY' for factor in FACTORS},
            'actual_scope_status': scope, 'auto_reweighted': False, 'warnings': warnings}


class SafeParser(argparse.ArgumentParser):
    def error(self, message):
        fail('INVALID_ARGUMENTS')


def main(argv=None):
    try:
        parser = SafeParser(description=__doc__)
        parser.add_argument('--profile', required=True)
        mode = parser.add_mutually_exclusive_group(required=True)
        mode.add_argument('--validate', action='store_true')
        mode.add_argument('--preview', action='store_true')
        args = parser.parse_args(argv)
        profile = read_profile(args.profile)
        validate(profile)
        result = preview(profile) if args.preview else {'validation_status': 'VALID'}
        code = 0
    except InvalidProfile as exc:
        result = {'validation_status': 'INVALID', 'error_code': str(exc)}
        code = 2
    print(json.dumps(result, ensure_ascii=True, sort_keys=True, allow_nan=False))
    return code


if __name__ == '__main__':
    sys.exit(main())
