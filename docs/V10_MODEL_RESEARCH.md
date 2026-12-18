# V10 synthetic model research runner

Development-only, read-only research runner. No production model, automatic promotion, acquisition, catalog updates, or scheduled service changes. Only trusted synthetic fixtures are supported. Flags and manifest metadata are not proof of provenance.

## Run
Use Python with numpy, scikit-learn and optionally LightGBM. From the repository root:

```sh
python -B -m engine.v10_model_research --manifest /path/to/synthetic_manifest.json --synthetic-only
```

The program writes JSON to stdout only. Redirect output to an owner-private research location if needed. Default grid: logistic C 0.1/1, RF depth 3/6, LightGBM depth 3/6, windows 60/120/240/all days. Default first outer block starts after 320 raw prediction days, before purge; outer blocks are 20 days, inner validation 2 blocks of 20 days. Training target dates and label availability must strictly precede evaluation start and cutoff. Window length counts distinct eligible dates after purge. Missing dependency/windows/classes are recorded; invalid core data or no eligible candidate fail. The outer evaluation is a historical development estimate of the selection rule, not independent future performance.

## Verification
Synthetic fixture: 487 prediction dates, 10 symbols, 4870 rows. Eight outer folds, 1600 evaluated rows, 7 tail dates excluded. 24 candidate settings, 384 inner fits and 8 selected outer fits. Regression suite: 101 tests passed (9 new + 92 existing). Fixture hashes unchanged. Pooled Log Loss 1.0971330281 baseline vs 0.2091834715 selected; accuracy 0.3525 vs 0.9175. These metrics are synthetic only and do not imply stock prediction accuracy. LightGBM feature-name warnings and sklearn missing evaluation class warnings were observed; no warning suppression or test relaxation. Later stages: review final code, Optuna bounded/resumable search, Colab synthetic execution, qualified real research, separate forward shadow evaluation.
