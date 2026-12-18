# V10 Optuna synthetic research
Development only. No production promotion, real data, acquisition, catalog update, or timer modifications. Synthetic manifest checks are not proof of provenance: use trusted synthetic fixtures only.

Use a dedicated environment with Optuna 4.8.0, scikit-learn 1.8.0, NumPy 2.4.3, LightGBM 4.6.0 (optional), and dependencies. Full tested environment snapshot is stored privately in optuna-environment.freeze.txt.

Create a private empty study directory outside the repository (mode 0700). Use its absolute path:
```sh
python -B -m engine.v10_optuna_search --manifest /path/to/synthetic_manifest.json --synthetic-only --study-dir /path/to/private-study --trials-per-fold 30 --max-new-trials 10
```
Repeat with the same parameters except omit --max-new-trials to finish. All trial states consume budget, stale RUNNING is recorded as FAIL, and no outer evaluation takes place until all fold budgets are exhausted. A completed trial is reused, not rerun. Outer evaluation can be recalculated on a completed study. Change of data, code, dependencies, settings or fold creates a different study identity.

Before creating studies, recovering RUNNING trials or starting work, the engine checks the planned study names, identity payloads and hashes, budgets and queued states across the database. Once any trial exists, every planned fold must be present. An interrupted initialization can resume only with a fully identified prefix of the plan and zero trials across all studies, because creation runs in fold order before sampling begins. Missing identity attributes stop recovery.

Use a fresh dedicated study_dir for a different identity. This guard changes the engine code hash, so earlier databases (including those restored from older checkpoints) cannot resume with this version. Preserve the original databases, checkpoints and results without migration.

Single-writer locking, private directory and hardlink/symlink rejection protect cooperative local use; SQLite is not a security boundary against a malicious owner. Keep results private and do not copy an active database.

Initial search uses trial-number-derived RandomSampler seeds and parameter-derived fit seeds. Search space: logistic C 0.01–10; RF depth 3–8; LightGBM depth 3–8, leaves determined by depth; windows 60/120/240/all eligible sessions. The search is not yet adaptive TPE. All selection occurs on inner chronological folds; outer results are development estimates only.

Verified on Carbon: 109 regression tests passed (8 new + 101 prior). Actual synthetic 4,870-row CLI run: 10 partial trials, 230 new trials on resume, 0 on repeat; all 240 COMPLETE, 8 outer folds/1,600 rows, identical repeated evaluation, no trial budget overrun. Log Loss 0.2073659003 vs fixed grid 0.2091834715 and prior baseline 1.0971330281; synthetic-only comparison, no evidence of real market improvement. LightGBM feature-name and absent evaluation class warnings remain. Next: independent code review, Colab synthetic portability/checkpoint transport, adaptive search comparison. No cloud execution yet.
