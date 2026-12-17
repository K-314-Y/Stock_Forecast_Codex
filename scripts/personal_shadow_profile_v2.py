#!/usr/bin/env python3
"""Registration is configuration only, not a data source or calibrated model.

Offline/read-only: no engine imports, adapters, HTTP, API calls or forecasts.
The descriptor reader follows v1's safety contract without modifying v1.
"""
import argparse
import json
import os
from pathlib import Path
import re
import stat
import sys

VERSION = 'personal-shadow-profile-v2'
REGISTRY_VERSION = 'personal-shadow-factor-registry-v1'
REGISTRY_PATH = Path(__file__).absolute().parents[1] / 'config/personal_shadow_factors_v1.json'
PROFILE_MAX_BYTES = 16 * 1024
REGISTRY_MAX_BYTES = 32 * 1024
MAX_FACTORS = 32
MAX_OUTPUT_BYTES = 64 * 1024
FACTOR_PATTERN = r'[a-z][a-z0-9_]{0,39}'


class InvalidProfile(ValueError):
    """Internal fixed error codes only; never include input values."""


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


def read_json(path, max_bytes):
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
        if before.st_size > max_bytes:
            fail('INPUT_TOO_LARGE')
        chunks = bytearray()
        while len(chunks) <= max_bytes:
            chunk = os.read(fd, max_bytes + 1 - len(chunks))
            if not chunk:
                break
            chunks.extend(chunk)
        if len(chunks) > max_bytes:
            fail('INPUT_TOO_LARGE')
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


def read_profile(path):
    return read_json(path, PROFILE_MAX_BYTES)


def read_registry():
    registry = read_json(str(REGISTRY_PATH), REGISTRY_MAX_BYTES)
    validate_registry(registry)
    return registry


def validate_registry(registry):
    exact_object(registry, ('schema_version', 'factors'))
    if registry['schema_version'] != REGISTRY_VERSION:
        fail('INVALID_REGISTRY_VERSION')
    entries = registry['factors']
    if type(entries) is not list or not 1 <= len(entries) <= MAX_FACTORS:
        fail('INVALID_FACTOR_COUNT')
    identifiers = set()
    for entry in entries:
        # No ready, module, adapter or capability fields are accepted.
        exact_object(entry, ('id', 'name', 'category'))
        factor = entry['id']
        if type(factor) is not str or re.fullmatch(FACTOR_PATTERN, factor) is None:
            fail('INVALID_FACTOR_ID')
        if factor in identifiers:
            fail('DUPLICATE_FACTOR_ID')
        identifiers.add(factor)
        for key, limit in (('name', 80), ('category', 40)):
            label = entry[key]
            if (type(label) is not str or not 1 <= len(label) <= limit
                    or not label.strip() or not label.isprintable()):
                fail('INVALID_FACTOR_LABEL')
    return identifiers


def validate(profile, registry):
    identifiers = validate_registry(registry)
    exact_object(profile, ('schema_version', 'profile_id', 'prediction_weights',
                           'display_priorities', 'selection', 'missing_policy'))
    if profile['schema_version'] != VERSION:
        fail('INVALID_SCHEMA_VERSION')
    slug = profile['profile_id']
    if (type(slug) is not str or not 1 <= len(slug) <= 80
            or re.fullmatch(r'[a-zA-Z0-9]+(?:-[a-zA-Z0-9]+)*', slug) is None):
        fail('INVALID_PROFILE_ID')
    for field in ('prediction_weights', 'display_priorities'):
        weights = profile[field]
        if type(weights) is not dict or not 1 <= len(weights) <= MAX_FACTORS:
            fail('INVALID_WEIGHT_GROUP')
        if any(type(k) is not str or k not in identifiers for k in weights):
            fail('UNKNOWN_FACTOR')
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
    if (type(profile['missing_policy']) is not str or profile['missing_policy'] not in
            ('REPORT_UNAVAILABLE', 'HOLD_PERSONAL_PREDICTION')):
        fail('INVALID_MISSING_POLICY')


def verified_factor_capabilities(registry):
    """Fail closed until a separate trusted, verified capabilities check exists.

    TODO: independently verify source/PIT/rights/version/calibration evidence.
    A user-editable registry/profile must never authorize a model capability.
    """
    identifiers = validate_registry(registry)
    return {factor: 'NOT_READY' for factor in sorted(identifiers)}


def list_factors(registry):
    readiness = verified_factor_capabilities(registry)
    return {'schema_version': REGISTRY_VERSION, 'configuration_status': 'CONFIGURED_ONLY',
            'factors': [dict(entry, readiness=readiness[entry['id']])
                        for entry in registry['factors']],
            'forecast_generated': False, 'official_mutated': False}


def preview(profile, registry):
    validate(profile, registry)
    readiness = verified_factor_capabilities(registry)
    requested = {field: dict(profile[field])
                 for field in ('prediction_weights', 'display_priorities')}
    # Omitted factors are interpreted as zero only in the selection report.
    # The requested dictionaries remain intact; nothing is redistributed.
    selection = {factor: {
        'prediction_requested': profile['prediction_weights'].get(factor, 0) > 0,
        'display_requested': profile['display_priorities'].get(factor, 0) > 0,
        'prediction_readiness': status, 'prediction_selected': False,
    } for factor, status in readiness.items()}
    warnings = [factor.upper() + '_' + field.upper() + '_FACTOR_NOT_READY'
                for field, weights in requested.items()
                for factor, weight in sorted(weights.items()) if weight > 0]
    scope = ('UNSUPPORTED_ACTUAL_SCOPE' if profile['selection']['universe'] == 'SCANNER500'
             else 'CONFIGURATION_ONLY')
    if scope == 'UNSUPPORTED_ACTUAL_SCOPE':
        warnings.append('SCANNER500_ACTUAL_SCOPE_UNSUPPORTED')
    return {'validation_status': 'VALID', 'configuration_status': 'CONFIGURED_ONLY',
            'forecast_generated': False, 'official_mutated': False,
            'per_user_probabilities': None, 'auto_reweighted': False,
            **requested, 'selection': dict(profile['selection']),
            'selection_status': 'CONFIGURATION_ONLY',
            'missing_policy': profile['missing_policy'],
            'personal_prediction_status': 'NOT_READY',
            'missing_policy_status': ('HELD' if profile['missing_policy'] ==
                                      'HOLD_PERSONAL_PREDICTION' else 'UNAVAILABLE'),
            'factor_selection': selection,
            'unavailable_prediction_factors': readiness,
            'actual_scope_status': scope, 'warnings': warnings}


class SafeParser(argparse.ArgumentParser):
    def error(self, message):
        fail('INVALID_ARGUMENTS')


def main(argv=None):
    try:
        # Help also uses JSON; argparse must never echo arbitrary input or paths.
        parser = SafeParser(add_help=False, allow_abbrev=False)
        parser.add_argument('--profile')
        mode = parser.add_mutually_exclusive_group(required=True)
        mode.add_argument('--list-factors', action='store_true')
        mode.add_argument('--validate', action='store_true')
        mode.add_argument('--preview', action='store_true')
        mode.add_argument('--help', action='store_true')
        args = parser.parse_args(argv)
        if (args.list_factors or args.help) and args.profile is not None:
            fail('INVALID_ARGUMENTS')
        if (args.validate or args.preview) and args.profile is None:
            fail('INVALID_ARGUMENTS')
        if args.help:
            result = {'usage': ['--list-factors', '--profile PROFILE --validate',
                                '--profile PROFILE --preview'], 'read_only': True}
        else:
            registry = read_registry()
            if args.list_factors:
                result = list_factors(registry)
            else:
                profile = read_profile(args.profile)
                validate(profile, registry)
                result = (preview(profile, registry) if args.preview
                          else {'validation_status': 'VALID'})
        code = 0
        output = json.dumps(result, ensure_ascii=True, sort_keys=True, allow_nan=False)
        if len(output.encode('ascii')) + 1 > MAX_OUTPUT_BYTES:
            fail('OUTPUT_TOO_LARGE')
    except InvalidProfile as exc:
        output = json.dumps({'validation_status': 'INVALID', 'error_code': str(exc)},
                            sort_keys=True)
        code = 2
    print(output)
    return code


if __name__ == '__main__':
    sys.exit(main())
