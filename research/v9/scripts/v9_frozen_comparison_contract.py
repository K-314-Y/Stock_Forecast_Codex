"""Frozen synthetic-only P1 contract; no fitting, ingestion or live evaluation.

API: evaluate_contract({four qualification booleans, 'rows': [row, ...]}).
Each row has exactly week (YYYY-MM-DD), slot (0..9), truth (class label),
and probabilities ({model label: [FLAT, UP, DOWN]}). A week uses one date.
Dates are hypothetical cohort anchors, not observations, trading-day evidence
or proof of live availability. Cohorts start at the fixed first Friday after
the rule freeze and continue exactly every seven days, without window selection.
The 26-week/two-calendar-quarter pilot, six-week quarter minimum and positive
hurdles are non-significance engineering heuristics, not tuned on historical
data. This module can never certify real data or prospective performance.
No model fitting or hyperparameter changes are performed.
"""

from datetime import date
import math


CONTRACT_VERSION = 'V9-P1-SYNTHETIC-CONTRACT-V2'
METHODS = ('global', 'ticker_shrunk')
CLASS_ORDER = ('FLAT', 'UP', 'DOWN')
EVALUATION_CUTOFF = '2026-11-17'
FIRST_WEEK_ANCHOR = '2026-11-20'
TIE_EPS = 1e-12
NORMALIZATION_TOLERANCE = 1e-10
MIN_WEEKS = 26
MIN_QUARTERS = 2
MIN_WEEKS_PER_QUALIFYING_QUARTER = 6
MIN_MEAN_DELTA = 0.01
MIN_WEEKLY_WIN_FRACTION = 0.60
QUALIFICATIONS = (
    'pit_verified', 'data_rights_verified', 'corporate_actions_verified',
    'temporal_unused_verified',
)
PERMISSIONS = (
    'trade_permission', 'public_permission', 'training_permission',
    'forecast_permission', 'persist_permission', 'official_permission',
    'release_permission', 'prediction_permission',
)
LIMITATIONS = (
    'SYNTHETIC SIMULATION ONLY: origin cannot be proved by this pure function.',
    'Qualification flags are UNVERIFIED self-assertions; data rights, PIT, corporate '
    'actions and temporal non-use are NOT certified.',
    'P2 must use legitimately unseen, separately verified data.',
    'Positive thresholds are heuristic engineering hurdles, not significance tests.',
    'Missing pilot thresholds proves neither inferiority nor absence of superiority.',
    'This module can never certify real data or prospective performance.',
    'Week dates are hypothetical anchors, not proof of market/trading days or '
    'live availability. The version identifies this contract, not immutable '
    'external certification.',
)
_ERROR = 'Invalid synthetic contract input.'


def _fail():
    raise ValueError(_ERROR) from None


def _keys(value, allowed, exact=True):
    # Exact builtins avoid user-defined mappings, numbers and repr callbacks.
    if type(value) is not dict or any(type(k) is not str for k in value):
        _fail()
    if (set(value) != set(allowed) if exact else not set(value) <= set(allowed)):
        _fail()


def _brier(vector, truth_index):
    if type(vector) is not list or len(vector) != 3:
        _fail()
    for value in vector:
        if type(value) not in (int, float):
            _fail()
        try:
            valid = math.isfinite(value) and 0 <= value <= 1
        except (OverflowError, ValueError):
            _fail()
        if not valid:
            _fail()
    if abs(math.fsum(vector) - 1.0) > NORMALIZATION_TOLERANCE:
        _fail()
    # Three-class SUM squared error, range [0, 2], lower is better.
    return math.fsum((p - int(i == truth_index)) ** 2
                     for i, p in enumerate(vector))


def evaluate_contract(payload):
    """Validate in-memory fixtures and return only whitelisted aggregates.

    Malformed input raises a fixed generic ValueError. Missing/false/non-bool
    qualification flags return a score-free failure, without inspecting rows.
    Even all-true declarations provide no independent qualification evidence.
    """
    _keys(payload, (*QUALIFICATIONS, 'rows'), exact=False)
    result = {
        'contract_version': CONTRACT_VERSION,
        'evaluation_scope': 'SYNTHETIC_CONTRACT_SIMULATION_ONLY',
        'protocol': 'DESCRIPTIVE_HEURISTIC_WEEKLY_PAIRED_SUM_BRIER',
        'winner': None,
        'claim_independent_superiority': False,
        'permissions': dict.fromkeys(PERMISSIONS, False),
        'limitations': LIMITATIONS,
    }
    if any(type(payload.get(k)) is not bool or not payload[k]
           for k in QUALIFICATIONS):
        result.update(status='INVALID_DATA_QUALIFICATION',
                      reason='Required self-declared qualifications are not satisfied.')
        return result
    if 'rows' not in payload or type(payload['rows']) is not list:
        _fail()
    weeks = {}
    quarters = {}
    cutoff = date.fromisoformat(EVALUATION_CUTOFF)
    for row in payload['rows']:
        _keys(row, ('week', 'slot', 'truth', 'probabilities'))
        stamp = row['week']
        if type(stamp) is not str or len(stamp) != 10:
            _fail()
        try:
            day = date.fromisoformat(stamp)
        except ValueError:
            _fail()
        if day.isoformat() != stamp or day <= cutoff:
            _fail()
        slot, truth = row['slot'], row['truth']
        if type(slot) is not int or not 0 <= slot <= 9:
            _fail()
        if type(truth) is not str or truth not in CLASS_ORDER:
            _fail()
        probabilities = row['probabilities']
        _keys(probabilities, METHODS)
        iso = day.isocalendar()
        week = (iso.year, iso.week)
        if week not in weeks:
            weeks[week] = (stamp, {})
        week_stamp, slots = weeks[week]
        if stamp != week_stamp or slot in slots:
            _fail()
        slots[slot] = tuple(_brier(probabilities[m], CLASS_ORDER.index(truth))
                            for m in METHODS)
    if any(set(slots) != set(range(10)) for _, slots in weeks.values()):
        _fail()
    days = sorted(date.fromisoformat(stamp) for stamp, _ in weeks.values())
    if days and (days[0].isoformat() != FIRST_WEEK_ANCHOR
                 or any((current - previous).days != 7
                        for previous, current in zip(days, days[1:]))):
        _fail()
    for day in days:
        quarter = (day.year, (day.month - 1) // 3 + 1)
        quarters[quarter] = quarters.get(quarter, 0) + 1
    result['counts'] = dict(weeks=len(weeks), rows=len(payload['rows']),
                            calendar_quarters=len(quarters))
    qualifying_quarters = sum(n >= MIN_WEEKS_PER_QUALIFYING_QUARTER
                              for n in quarters.values())
    if len(weeks) < MIN_WEEKS or qualifying_quarters < MIN_QUARTERS:
        result.update(status='INSUFFICIENT_COVERAGE',
                      reason='Insufficient complete synthetic weekly coverage.')
        return result
    # Sort both axes so input order cannot alter floating-point accumulation.
    weekly = [tuple(math.fsum(weeks[w][1][s][i] for s in range(10)) / 10
                    for i in range(2)) for w in sorted(weeks)]
    deltas = [g - t for g, t in weekly]  # primary: global - ticker_shrunk
    mean_delta = math.fsum(deltas) / len(weekly)
    wins = sum(d > TIE_EPS for d in deltas)
    losses = sum(d < -TIE_EPS for d in deltas)
    result['weekly_comparison'] = dict(wins=wins, losses=losses,
                                       ties=len(weekly) - wins - losses)
    result['mean_brier'] = {
        m: math.fsum(pair[i] for pair in weekly) / len(weekly)
        for i, m in enumerate(METHODS)
    }
    result['mean_delta_global_minus_ticker_shrunk'] = mean_delta
    met = (mean_delta >= MIN_MEAN_DELTA
           and wins / len(weekly) >= MIN_WEEKLY_WIN_FRACTION)
    result['status'] = ('SIMULATED_RULES_MET_NOT_CERTIFIED' if met
                        else 'SIMULATED_RULES_NOT_MET')
    return result
