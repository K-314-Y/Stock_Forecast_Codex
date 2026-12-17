# Stock v10 Scheduled Retraining (Isolated Synthetic-Only)

## Scope and Phase Separation

This implementation strictly separates the following phases and makes **no guarantee of predictive performance improvement**:

- **Phase A/B (Synthetic — This Module)**: Isolated synthetic-only contract verification, temporal train/development/independent-evaluation splitting with horizon and label-availability purging, train-only scaling, real candidate fitting, comparison against a frozen prior incumbent and a simple train prior/majority baseline, atomic staging/publish, and crash recovery.
- **Phase C (Integration — Out of Scope Here)**: Upstream fetching, storage, incremental CSV appending, and manifest publishing belong to a separate producer component. This module is read-only with respect to upstream manifests and CSVs.
- **Phase D (Real Data — Explicitly Rejected)**: Existing official training gates reject synthetic data. Conversely, this module is strictly isolated for synthetic data (`synthetic: true`) and **explicitly rejects real/production data (fail-closed)**. It never modifies Official, Frozen, Forecast, or Outcome artifacts and never promotes models to official production (`promoted_to_official: false` always).
- **Phase E (Performance Improvement — Not Guaranteed)**: `NO_IMPROVEMENT` is an expected, valid outcome. When a candidate fails pre-registered acceptance criteria, the incumbent remains unchanged and only synthetic evaluation records are saved.

> Note: Do not confuse this pipeline with `engine/parallel_training.py`, which targets a different label definition.

## Fixed Daily Label Definition

- Formula: `next_business_day_close / next_business_day_open`
- Horizon: `1` (business day)
- Fixed 3 classes (`["DOWN", "FLAT", "UP"]`):
  - `>= 1.002` -> `UP`
  - `<= 0.998` -> `DOWN`
  - Otherwise -> `FLAT`

## Provisional Upstream Contract (Fail-Closed)

The runner reads a provisional manifest JSON and its referenced feature CSV and fails closed on any violation:

1. Manifest fields: `version`, `csv_path`, `csv_sha256` (verified against CSV bytes), `as_of_utc` (timezone-aware UTC), `synthetic: true` (strict boolean), `schema_version`, `feature_columns`, `label_column`, `label_definition` (`horizon: 1`, exact thresholds, formula, 3 classes), `symbols`, `date_range`.
2. Required gates: `rights`, `pit`, `corporate_actions`, and `training_eligibility` must all have `status: "verified"` and non-empty `evidence`.
3. Row-level invariants:
   - `feature_available_utc <= prediction_cutoff_utc < label_available_utc <= as_of_utc`
   - `target_date > prediction_date`
   - Unique `(symbol, prediction_date)` keys
   - All features finite floats; labels strictly in `{"DOWN", "FLAT", "UP"}`
   - If `next_business_day_open` and `next_business_day_close` are present, labels are cross-checked against the fixed ratio thresholds.

## Leakage Prevention and Evaluation Discipline

- **Date-level chronological split**: Rows are split strictly by `prediction_date` into `train`, `development`, and `independent_eval`.
- **Horizon purge**: At least `horizon = 1` trading date is purged between `train`/`development` and `development`/`independent_eval`, plus any row whose `target_date` overlaps the next split.
- **Label-availability purge**: Any `train` row with `label_available_utc > min(dev.prediction_cutoff_utc)` and any `development` row with `label_available_utc > min(eval.prediction_cutoff_utc)` is purged.
- **Train-only scaling**: `StandardScaler` is fitted strictly on `train` rows (`scaler_n_samples_seen == train_rows`).
- **Previously-viewed vs unseen evaluation**: The ledger tracks `viewed_max_prediction_date` across runs. Subsequent versions must draw `independent_eval` strictly from dates after `viewed_max_prediction_date`; previously viewed periods are never reused or claimed as independent.
- **Pre-registered acceptance criteria** (identical eval rows and identical `probability_clip_eps` clipping across candidate, incumbent, and baseline):
  - Primary metric: Log Loss improvement `>= min_log_loss_improvement`, plus beating the train class-frequency/majority baseline Log Loss.
  - Secondary guardrails: Balanced Accuracy and Accuracy non-regression tolerances defined in fixed config.
- **Frozen incumbent**: Version 1 compares against a fixed train-only legacy logistic model. Subsequent versions load and verify the previously frozen incumbent artifact (SHA-256, schema/features/label/horizon compatibility, and pre-eval training/viewed date boundaries) without refitting.

## Operational Safety, Atomicity, and Recovery

- **Sentinel-protected output directory**: Refuses to touch any existing non-empty directory that does not contain `.v10_synthetic_retraining_root.json`.
- **Exclusive `flock`**: Prevents concurrent runs on the same output directory.
- **Version immutability & history integrity**:
  - Same `version` + identical fingerprint -> idempotent `NOOP_ALREADY_SUCCEEDED`.
  - Same `version` + different hash -> rejected (`VersionCollisionError`).
  - New `version` with zero added valid rows -> `SKIPPED_NO_NEW_ROWS`.
  - Any past row modification, deletion, or timestamp/date rollback -> rejected (`HistoryTamperingError`).
- **Atomic publish & restart recovery**: Artifacts are written to `.staging/` with `fsync`, sealed with `COMMITTED.json` (SHA-256 of all files), atomically published into `runs/<version>/` via `os.replace`, and then reconciled into `ledger.json`. On startup or `--recover-only`, stale staging files are cleaned and any committed-but-unrecorded run is verified and replayed into `ledger.json`.
- **Retry policy**: Permanent contract/integrity/collision errors are never retried. Only bounded retries are permitted for transient OS I/O errors.
- **Disabled by default**: `config/v10_retraining.template.json` sets `enabled: false`, systemd templates require `/etc/stock-v10/synthetic-retraining.enabled`, and CLI execution requires both `--enable-synthetic-retraining` and `--synthetic-only`.
