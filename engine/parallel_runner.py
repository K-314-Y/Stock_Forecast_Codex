"""Daily scoped Forward entry, with historical all-Core6 probes kept read-only."""
from pathlib import Path
from datetime import datetime, timezone

from engine import minimal_trial as core
from engine import forward_artifacts as storage
from engine.parallel_data import (CLASSES, PRIMARY, LOGISTIC, LIGHTGBM, MODEL_ROLES,
                                  digest, rules, stamp, validate_snapshot, probability_valid)
from engine.parallel_data import specification_hash, common_from_execution
from engine.parallel_models import load_model_freeze, predict_probabilities
from models.linear_pool import predict as primary_predict


def _require_live():
    config = rules()
    if config['live_generation_enabled'] is not True or config['task_mode'] != 'FORWARD_EXECUTION':
        raise ValueError('TASK10C1_LIVE_FORECAST_DISABLED')


def _now():
    return datetime.now(timezone.utc)


def _daily_predict(model, resolved, model_refs, context):
    """Reuse existing model calculations; never train or promote a substitute."""
    features = resolved['JP_EQUITY_PRICE_FEATURES']['item'].value
    if model['implementation'] == 'equal_linear_pool':
        from models.linear_pool import official_predict, decision
        table = resolved['FROZEN_BASELINE_TABLES']['item'].value
        selected = {name: entry['probabilities'] for name, entry in (
            ('base_rate', table['base_rate']),
            ('momentum', table['momentum'][core.momentum_state(features['momentum_20d'])]),
            ('ma_trend', table['ma_trend'][features['MA_state']]))}
        raw, percent = official_predict(selected)
        predicted, confidence = decision(percent)
        return dict(probabilities={c: percent[c] / 100 for c in CLASSES},
                    raw_probabilities=raw, percent_probabilities=percent,
                    predicted_class=predicted, confidence=confidence,
                    derived_features={k: features[k] for k in core.REQUIRED_FEATURES},
                    baseline_snapshot=selected), {}
    if model['implementation'] != 'frozen_price9':
        raise ValueError('MODEL_IMPLEMENTATION_UNAVAILABLE')
    pack = load_model_freeze(model_refs[model['model_id']])
    meta = pack['metadata']
    if (meta['model_id'] != model['model_id'] or meta['model_version'] != model['version']
            or meta['target_session'] != context.target_session or meta['synthetic']
            or stamp(meta['created_at']) > context.now()
            or stamp(meta['created_at']) >= context.cutoff
            or meta['training_end'] >= context.target_session):
        raise ValueError('FROZEN_MODEL_NOT_ELIGIBLE')
    probabilities = predict_probabilities(model['model_id'], pack['estimator'], [dict(features=features)])[0]
    reference = pack['freeze_ref']
    folder = Path(reference['path'])
    refs = {str(folder / 'metadata.json'): reference['metadata_hash']}
    artifact = core.read_frozen(folder / 'metadata.json')['artifact_name']
    refs[str(folder / artifact)] = reference['artifact_hash']
    return dict(probabilities=probabilities,
                derived_features={k: features[k] for k in core.REQUIRED_FEATURES}), refs


def run_forward(inputs=None, scope=None, target_session=None, model_refs=None, store=None, *,
                routes=None, fetch_by_ticker=None, targets=None, registry_path=None,
                scheduled=False, formal=False, record_kind='FORWARD_ORIGINAL'):
    """Explicit daily execution; no scheduler, acquisition or legacy permission chain.

    `routes` maps logical concepts to ordered InputRoute lists. Alternatively use
    the existing trusted Bigdata callbacks with `fetch_by_ticker`. The only
    stored outputs are immutable pair-level Forecasts and one run record.
    """
    import os
    from uuid import uuid4
    from zoneinfo import ZoneInfo
    from engine import execution_policy as policy
    from engine import forward_storage as durable
    from engine.model_registry import load_registry, validate_logic_version, OFFICIAL_MODEL
    from engine.input_resolver import (InputResolver, ResolutionContext, utc,
                                       GlobalStop, CutoffReached, validate_input)
    if inputs is not None:
        raise ValueError('DAILY_ROUTES_REQUIRED_LEGACY_TOKEN_RETIRED')
    if scope != policy.SCOPE or scheduled or formal:
        raise ValueError('DAILY_LOCAL_SCOPE_REQUIRED')
    if record_kind != 'FORWARD_ORIGINAL':
        raise ValueError('REPLAY_OR_CORRECTION_REQUIRES_SEPARATE_EXPLICIT_API')
    models = [m for m in load_registry(registry_path) if m['status'] == 'ACTIVE']
    targets = list(core.CORE if targets is None else targets)
    if len(targets) != len(set(targets)) or not set(targets) <= set(core.CORE):
        raise ValueError('DAILY_TARGET_SCOPE_INVALID')
    store = Path(store or core.ROOT / 'data/forecasts/daily_forward_v1')
    run = dict(schema_version='daily-forward-run-v1', run_id=uuid4().hex, status='NOT_RUN',
               target_session=target_session, record_kind=record_kind, records=[], warnings=[], attempts=[])
    context = None
    try:
        try:
            started = utc(_now())
        except (TypeError, ValueError) as error:
            raise GlobalStop('SYSTEM_CLOCK_UNRELIABLE') from error
        cutoff = utc(target_session + 'T08:45:00+09:00')
        run.update(executed_at_utc=started.isoformat(),
                   executed_at_jst=started.astimezone(ZoneInfo('Asia/Tokyo')).isoformat(),
                   cutoff=cutoff.isoformat(), git_commit=durable.code_commit(require_clean=False))
        for name in ('github_run_id', 'github_run_attempt'):
            if os.environ.get(name.upper()):
                run[name] = os.environ[name.upper()]
        calendar = policy.validated_calendar()
        from engine.fresh_bridge import expected_previous
        previous = expected_previous(calendar, target_session)
        context = ResolutionContext(target_session, previous, started, cutoff, _now)
        eligible = started.astimezone(ZoneInfo('Asia/Tokyo')).date().isoformat() == target_session and started < cutoff
        if routes is None:
            from engine.forward_trial_inputs import daily_routes
            routes = daily_routes(fetch_by_ticker or {})
        resolver = InputResolver(routes, context)
        run['attempts'] = resolver.attempts
        try:
            legacy_official = durable.legacy_official_targets(target_session) if eligible else set()
            legacy_error = None
        except (ValueError, OSError, KeyError, TypeError):
            legacy_official, legacy_error = set(), 'LEGACY_OFFICIAL_STORE_UNREADABLE'
        for model in models:
            try:
                validate_logic_version(model)
                model_error = None
            except (ValueError, OSError, KeyError):
                model_error = 'MODEL_LOGIC_CHANGED_OR_UNAVAILABLE'
            if model['implementation'] == 'frozen_price9' and model['model_id'] not in (model_refs or {}):
                model_error = 'FROZEN_MODEL_NOT_AVAILABLE'
            for ticker in targets:
                if ticker not in model['target_scope']:
                    continue
                result = dict(target=ticker, model_id=model['model_id'], version=model['version'],
                              role=model['role'], status='MODEL_SKIP', forecast_status='NOT_RUN')
                run['records'].append(result)
                if not eligible:
                    result['reason'] = 'ACTUAL_TARGET_DAY_PRE_CUTOFF_REQUIRED'
                    continue
                if model_error:
                    result['reason'] = model_error
                    continue
                official = model['role'] == OFFICIAL_MODEL
                if official and (legacy_error or ticker in legacy_official):
                    result.update(status='TARGET_SKIP', reason=legacy_error or 'OFFICIAL_ALREADY_FROZEN')
                    continue
                if official and sum(m['role'] == OFFICIAL_MODEL and ticker in m['target_scope'] for m in models) != 1:
                    result['reason'] = 'OFFICIAL_MODEL_AMBIGUOUS'
                    continue
                destination = durable.daily_destination(store, target_session, ticker,
                                                        model['role'], model['model_id'], model['version'])
                if destination.exists():
                    result.update(status='TARGET_SKIP', reason='FORECAST_ALREADY_FROZEN')
                    continue
                resolved = {}
                try:
                    for concept in model['required_inputs']:
                        value = resolver.resolve(concept, ticker)
                        if value is None:
                            configured = routes.get(concept, ())
                            scoped = not configured or configured[0].target_scoped
                            result.update(status='TARGET_SKIP' if scoped else 'MODEL_SKIP',
                                          reason='NOT_RUN_INPUT_MISSING', input=concept)
                            break
                        resolved[concept] = value
                    else:
                        generated = context.before_cutoff()
                        output, model_hashes = _daily_predict(model, resolved, model_refs or {}, context)
                        probability_valid(output['probabilities'])
                        frozen = context.before_cutoff()
                        provenance = {concept: dict(route=value['route'], provider=value['provider'],
                            source_hash=value['item'].source_hash, reference=value['item'].reference,
                            session=value['item'].session, observed_at=value['item'].observed_at,
                            available_at=value['item'].available_at,
                            source_hashes=value['item'].source_hashes, metadata=value['item'].metadata,
                            attempts=value['attempts']) for concept, value in resolved.items()}
                        record = dict(schema_version='daily-forward-forecast-v1',
                            forecast_id='daily_' + run['run_id'] + '_' + ticker + '_' + model['model_id'],
                            target_session=target_session, target=ticker, ticker=ticker,
                            model_id=model['model_id'], model_version=model['version'], role=model['role'],
                            record_kind=record_kind, original_forecast_id=None, correction_reference=None,
                            freeze_status='FROZEN', generated_at=generated.isoformat(), freeze_time=frozen.isoformat(),
                            executed_at_utc=run['executed_at_utc'], executed_at_jst=run['executed_at_jst'],
                            cutoff=cutoff.isoformat(), git_commit=run['git_commit'],
                            required_inputs=model['required_inputs'], input_references=provenance,
                            model_logic_hashes=model['logic_hashes'], model_artifact_hashes=model_hashes,
                            threshold_version='short-oc-p33-v1', baseline_version='minimal-baselines-v1',
                            primary_evaluation_metric='MULTICLASS_BRIER_SUM_NO_DIVISION_BY_3',
                            **output)
                        record.update({k: run[k] for k in ('github_run_id', 'github_run_attempt') if k in run})
                        def confirm():
                            validate_logic_version(model)
                            for concept, value in resolved.items():
                                validate_input(concept, value['item'], context)
                            for path, expected in model_hashes.items():
                                if core.sha256(path) != expected:
                                    raise ValueError('MODEL_ARTIFACT_CHANGED')
                            context.before_cutoff()
                        try:
                            durable.freeze_daily_forecast(destination, record, confirm)
                        except FileExistsError:
                            result.update(status='TARGET_SKIP', reason='FORECAST_ALREADY_FROZEN')
                        except (GlobalStop, CutoffReached):
                            raise
                        except Exception as error:
                            result.update(status='TARGET_SKIP', forecast_status='UNFROZEN',
                                          reason='FREEZE_FAILED', error_type=type(error).__name__)
                        else:
                            result.update(status='RUN', forecast_status='FROZEN',
                                          forecast_id=record['forecast_id'], path=str(destination))
                except GlobalStop:
                    raise
                except CutoffReached:
                    result.update(status='TARGET_SKIP', reason='FORWARD_CUTOFF_EXCEEDED')
                except Exception as error:
                    result.update(reason='MODEL_EXECUTION_UNAVAILABLE', error_type=type(error).__name__)
        run['status'] = 'RUN' if any(r['status'] == 'RUN' for r in run['records']) else 'NOT_RUN'
    except GlobalStop as error:
        run.update(status='GLOBAL_STOP', reason=str(error))
    # Run/audit persistence is useful evidence, never a Forecast authority.
    try:
        destination = store / 'runs' / run['run_id']
        with durable.locked(destination.parent):
            durable.commit(destination, lambda stage: durable.seal(stage / 'run.json', run))
    except (ValueError, OSError, TypeError):
        run['warnings'].append('RUN_AUDIT_SAVE_FAILED')
    return run


def build_probe_bundle(snapshot, model_refs, generated_at, freeze_time):
    """Synthetic-only probe in memory, never a real Forecast ID or Forward entry."""
    validate_snapshot(snapshot)
    config = rules()
    if not snapshot['synthetic'] or snapshot['target_session'] == config['target_session']:
        raise ValueError('SYNTHETIC_NON_TARGET_PROBE_ONLY')
    return _build_bundle(snapshot, model_refs, generated_at, freeze_time)


def _build_bundle(snapshot, model_refs, generated_at, freeze_time):
    validate_snapshot(snapshot)
    config = rules()
    synthetic = snapshot['synthetic']
    if not synthetic:
        _require_live()
    if set(model_refs) != {LOGISTIC, LIGHTGBM}:
        raise ValueError('EXACTLY_TWO_SHADOWS_REQUIRED')
    created, frozen = stamp(generated_at), stamp(freeze_time)
    if not stamp(snapshot['created_at']) <= created <= frozen < stamp(snapshot['cutoff']):
        raise ValueError('BUNDLE_TIME_INVALID')
    loaded = {model_id: load_model_freeze(path) for model_id, path in model_refs.items()}
    rows = [dict(features=snapshot['stocks'][t]['features']) for t in core.CORE]
    outputs = {}
    for model_id, pack in loaded.items():
        meta = pack['metadata']
        if (meta['model_id'] != model_id or meta['target_session'] != snapshot['target_session']
                or meta['synthetic'] != synthetic or stamp(meta['created_at']) > created):
            raise ValueError('FROZEN_MODEL_NOT_ELIGIBLE')
        outputs[model_id] = predict_probabilities(model_id, pack['estimator'], rows)
    records, refs = [], {}
    for model_id, role in MODEL_ROLES.items():
        for index, ticker in enumerate(core.CORE):
            baselines = snapshot['stocks'][ticker]['baselines']
            if model_id == PRIMARY:
                raw, percent = primary_predict(baselines)
                probabilities = {c: percent[c] / 100 for c in CLASSES}
            else:
                raw = outputs[model_id][index]
                probabilities, percent = raw, None
            record = dict(schema_version='parallel-forecast-probe-v1' if synthetic else 'parallel-forecast-v1', model_id=model_id,
                          model_version=model_id, model_role=role, ticker=ticker,
                          target_session=snapshot['target_session'],
                          common_snapshot_hash=snapshot['common_snapshot_hash'],
                          generated_at=generated_at, freeze_time=freeze_time,
                          probabilities=probabilities, raw_probabilities=raw, percent_probabilities=percent,
                          threshold_version=config['threshold_version'], baseline_version=config['baseline_version'],
                          feature_set_version=config['feature_set_versions'][model_id],
                          relative_strength=config['relative_strength'], synthetic=synthetic,
                          exclude_from_trial_metrics=synthetic)
            if not synthetic:
                record['forecast_id'] = 'parallel_' + snapshot['target_session'].replace('-', '') + '_' + ticker + '_' + model_id
            path = model_id + '_' + ticker + '.json'
            records.append(record)
            refs[path] = digest(record)
    manifest = dict(schema_version='parallel-forecast-bundle-v1', target_session=snapshot['target_session'],
                    common_snapshot_hash=snapshot['common_snapshot_hash'], primary_model=PRIMARY,
                    shadow_models=[LOGISTIC, LIGHTGBM], forecast_refs=refs,
                    model_freeze_refs={m: p['freeze_ref'] for m, p in loaded.items()},
                    generated_at=generated_at, freeze_time=freeze_time, synthetic=synthetic,
                    exclude_from_trial_metrics=synthetic, config_hash=specification_hash(),
                    promotion_allowed=False, outcome_status='NOT_ACQUIRED', scoring_status='NOT_RUN')
    bundle = dict(manifest=manifest, snapshot=snapshot, records=records)
    validate_bundle(bundle)
    return bundle


def validate_bundle(bundle):
    from engine.parallel_schema import validate
    validate(bundle, 'bundle')
    config = rules()
    snapshot, manifest, records = (bundle[k] for k in ('snapshot', 'manifest', 'records'))
    validate_snapshot(snapshot)
    if (manifest['schema_version'] != 'parallel-forecast-bundle-v1'
            or manifest['config_hash'] != specification_hash()
            or manifest['primary_model'] != PRIMARY or manifest['shadow_models'] != [LOGISTIC, LIGHTGBM]
            or manifest['synthetic'] != snapshot['synthetic']
            or (manifest['synthetic'] and manifest['target_session'] == config['target_session'])
            or manifest['common_snapshot_hash'] != snapshot['common_snapshot_hash']
            or manifest['target_session'] != snapshot['target_session']
            or manifest['promotion_allowed'] is not False or manifest['outcome_status'] != 'NOT_ACQUIRED'
            or manifest['scoring_status'] != 'NOT_RUN' or manifest['exclude_from_trial_metrics'] != snapshot['synthetic']):
        raise ValueError('BUNDLE_SEMANTICS_INVALID')
    if not stamp(snapshot['created_at']) <= stamp(manifest['generated_at']) <= stamp(manifest['freeze_time']) < stamp(snapshot['cutoff']):
        raise ValueError('BUNDLE_TIME_INVALID')
    expected = {(m, t) for m in MODEL_ROLES for t in core.CORE}
    pairs = [(r['model_id'], r['ticker']) for r in records]
    if len(pairs) != 18 or set(pairs) != expected or len(set(pairs)) != len(pairs):
        raise ValueError('THREE_MODELS_CORE6_REQUIRED')
    refs = {}
    for r in records:
        m, ticker = r['model_id'], r['ticker']
        if (r['model_role'] != MODEL_ROLES[m] or r['model_version'] != m
                or r['target_session'] != manifest['target_session']
                or r['common_snapshot_hash'] != manifest['common_snapshot_hash']
                or r['generated_at'] != manifest['generated_at'] or r['freeze_time'] != manifest['freeze_time']
                or r['relative_strength'] != config['relative_strength']
                or r['feature_set_version'] != config['feature_set_versions'][m]
                or r['threshold_version'] != config['threshold_version']
                or r['baseline_version'] != config['baseline_version']
                or r['synthetic'] != snapshot['synthetic'] or r['exclude_from_trial_metrics'] != snapshot['synthetic']
                or set(r) & {'outcome', 'actual_class', 'score', 'headline', 'body'}):
            raise ValueError('FORECAST_ROLE_OR_FREEZE_MISMATCH')
        if snapshot['synthetic']:
            if 'forecast_id' in r or r['schema_version'] != 'parallel-forecast-probe-v1':
                raise ValueError('PROBE_REAL_ID_PROHIBITED')
        elif (r['schema_version'] != 'parallel-forecast-v1'
              or r.get('forecast_id') != 'parallel_' + manifest['target_session'].replace('-', '') + '_' + ticker + '_' + m):
            raise ValueError('FORECAST_IDENTITY_INVALID')
        probability_valid(r['probabilities'])
        probability_valid(r['raw_probabilities'])
        if m == PRIMARY:
            raw, percent = primary_predict(snapshot['stocks'][ticker]['baselines'])
            if (raw != r['raw_probabilities'] or percent != r['percent_probabilities']
                    or r['probabilities'] != {c: percent[c] / 100 for c in CLASSES}):
                raise ValueError('PRIMARY_FROZEN_POOL_MISMATCH')
        elif r['percent_probabilities'] is not None or r['probabilities'] != r['raw_probabilities']:
            raise ValueError('SHADOW_RAW_PROBABILITIES_REQUIRED')
        refs[m + '_' + ticker + '.json'] = digest(r)
    if manifest['forecast_refs'] != refs or set(manifest['model_freeze_refs']) != {LOGISTIC, LIGHTGBM}:
        raise ValueError('BUNDLE_FORECAST_REFERENCES_INVALID')


def freeze_probe_bundle(bundle, destination):
    """Atomic, create-only probe; never store synthetic entries in repo data/forecasts."""
    if not bundle['snapshot']['synthetic']:
        raise ValueError('SYNTHETIC_PROBE_ONLY')
    return _freeze_bundle(bundle, destination)


def _freeze_bundle(bundle, destination):
    """Create-only directory commit; real path checks the actual cutoff before rename."""
    validate_bundle(bundle)
    if not bundle['snapshot']['synthetic']:
        _require_live()
        from engine.execution_policy import require_execution_scope, SCOPE
        require_execution_scope(SCOPE, bundle['manifest']['target_session'])
    destination = Path(destination).resolve()
    if bundle['snapshot']['synthetic'] and destination.is_relative_to(core.ROOT.resolve()):
        raise ValueError('SYNTHETIC_PROBE_REQUIRES_EXTERNAL_TEMP_DIRECTORY')
    def build(stage):
        storage._seal(stage / 'snapshot.json', bundle['snapshot'])
        for r in bundle['records']:
            storage._seal(stage / (r['model_id'] + '_' + r['ticker'] + '.json'), r)
        storage._seal(stage / 'bundle.json', bundle['manifest'])
    with storage._locked(destination.parent):
        def confirm(stage):
            if not bundle['snapshot']['synthetic']:
                _require_live()
                if datetime.now(timezone.utc) >= stamp(bundle['snapshot']['cutoff']):
                    raise ValueError('ACTUAL_FORECAST_FREEZE_CUTOFF_PASSED')
        storage._commit(destination, build, confirm=confirm)
    return destination


def read_probe_bundle(destination):
    bundle = read_bundle(destination)
    if not bundle['snapshot']['synthetic']:
        raise ValueError('SYNTHETIC_PROBE_ONLY')
    return bundle


def read_bundle(destination):
    destination = Path(destination)
    manifest = core.read_frozen(destination / 'bundle.json')
    valid_names = {m + '_' + t + '.json' for m in MODEL_ROLES for t in core.CORE}
    if set(manifest['forecast_refs']) != valid_names:
        raise ValueError('BUNDLE_REFERENCE_ALLOWLIST')
    snapshot = core.read_frozen(destination / 'snapshot.json')
    records = [core.read_frozen(destination / name) for name in manifest['forecast_refs']]
    records.sort(key=lambda r: (list(MODEL_ROLES).index(r['model_id']), core.CORE.index(r['ticker'])))
    bundle = dict(manifest=manifest, snapshot=snapshot, records=records)
    validate_bundle(bundle)
    for model_id, ref in manifest['model_freeze_refs'].items():
        pack = load_model_freeze(ref['path'])
        if pack['metadata']['model_id'] != model_id or pack['freeze_ref'] != ref:
            raise ValueError('MODEL_FREEZE_REFERENCE_CHANGED')
    return bundle


def comparison_rows(bundle):
    """Prepare same-outcome join keys for six series, without outcomes or scores."""
    validate_bundle(bundle)
    result = [dict(target_session=r['target_session'], ticker=r['ticker'], series=r['model_id'],
                   probabilities=r['probabilities'], common_snapshot_hash=r['common_snapshot_hash'],
                   outcome_join_key=[r['target_session'], r['ticker'], r['threshold_version']],
                   outcome_status='PENDING_DATA', eligible=not bundle['snapshot']['synthetic']) for r in bundle['records']]
    snap = bundle['snapshot']
    for ticker in core.CORE:
        for baseline, probs in snap['stocks'][ticker]['baselines'].items():
            result.append(dict(target_session=snap['target_session'], ticker=ticker, series=baseline,
                               probabilities=probs, common_snapshot_hash=snap['common_snapshot_hash'],
                               outcome_join_key=[snap['target_session'], ticker, snap['threshold_version']],
                               outcome_status='PENDING_DATA', eligible=not snap['synthetic']))
    return result
