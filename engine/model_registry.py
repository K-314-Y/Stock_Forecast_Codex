"""Provider-independent daily model identities. Legacy specifications stay intact."""
import json
import re
from pathlib import Path

from engine import minimal_trial as core

OFFICIAL_MODEL = 'OFFICIAL'
SHADOW_MODEL = 'SHADOW'


def load_registry(path=None):
    value = json.loads(Path(path or core.ROOT / 'config/model_registry.json').read_bytes())
    if value['schema_version'] != 'daily-model-registry-v1' or not isinstance(value['models'], list):
        raise ValueError('MODEL_REGISTRY_SCHEMA')
    identities = {}
    models = []
    for index, row in enumerate(value['models']):
        model = dict(row) if isinstance(row, dict) else {}
        defaults = dict(model_id='INVALID_MODEL_' + str(index), version='INVALID', role=SHADOW_MODEL,
                        status='ACTIVE', target_scope=list(core.CORE), required_inputs=[], implementation='unavailable')
        missing = any(key not in model for key in defaults)
        for key, default in defaults.items():
            model.setdefault(key, default)
        try:
            valid = (not missing
                and all(isinstance(model[k], str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', model[k])
                        for k in ('model_id','version'))
                and model['role'] in (OFFICIAL_MODEL, SHADOW_MODEL)
                and model['status'] in ('ACTIVE','RETIRED')
                and isinstance(model['required_inputs'], list) and bool(model['required_inputs'])
                and all(isinstance(x, str) and x for x in model['required_inputs'])
                and len(set(model['required_inputs'])) == len(model['required_inputs'])
                and isinstance(model['target_scope'], list) and bool(model['target_scope'])
                and set(model['target_scope']) <= set(core.CORE))
        except TypeError:
            valid = False
        if not valid:
            model['_registry_error'] = 'MODEL_METADATA_INVALID'
            model['target_scope'] = list(core.CORE)
            # Invalid rows still reach diagnostics and model-ref lookups. Keep
            # those identities usable without making the model executable.
            for key in ('model_id', 'version'):
                if (not isinstance(model[key], str)
                        or re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', model[key]) is None):
                    model[key] = defaults[key]
            if model['status'] != 'RETIRED':
                model['status'] = 'ACTIVE'
        # Use a string key even for malformed rows: they must not abort peers.
        identity = str(model['model_id']), str(model['version'])
        if identity in identities:
            model['_registry_error'] = identities[identity]['_registry_error'] = 'MODEL_VERSION_DUPLICATE'
        identities[identity] = model
        models.append(model)
    return models


def validate_logic_version(model):
    """An implementation edit requires a new version and new recorded hashes.

    Retain the old registry row as RETIRED when changing these identities.
    Code hashes also travel with every Forecast, independently of git HEAD.
    """
    if model.get('_registry_error'):
        raise ValueError(model['_registry_error'])
    hashes = model['logic_hashes']
    if (not isinstance(hashes, dict) or not hashes
            or any(not isinstance(p, str) or not isinstance(h, str)
                   or re.fullmatch('[0-9a-f]{64}', h) is None for p, h in hashes.items())):
        raise ValueError('MODEL_LOGIC_IDENTITY_REQUIRED')
    for relative, expected in hashes.items():
        path = (core.ROOT / relative).resolve()
        if not path.is_relative_to(core.ROOT.resolve()) or core.sha256(path) != expected:
            raise ValueError('MODEL_LOGIC_CHANGED_BUMP_VERSION')


def evaluation_label(count):
    if type(count) is not int or count < 0:
        raise ValueError('FORECAST_COUNT_INVALID')
    return 'EXPERIMENTAL' if count < 20 else 'EARLY' if count < 60 else 'COMPARABLE'
