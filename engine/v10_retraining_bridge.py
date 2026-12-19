"""Run with python -m engine.v10_retraining_bridge MODE --help.

catalog-check reads plan metadata only. Exit 3 means unqualified for training
even on PLAN_UPDATE. Exit 2 indicates an invalid request or failed operation.
synthetic-run requires an independently trusted V10 synthetic fixture, enabled
config and separate private output directory. Fixture and output directories
must be existing absolute paths with mode 0700. Flags cannot prove provenance.
Reuse the same output directory for version checks. No official promotion.
"""

import argparse
from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import re

_FLAGS = ("rights_verified", "pit_verified", "forward_eligible", "live_forward_eligible")
_COUNTS = ("version", "snapshot_count", "code_count", "session_count", "row_count")
_SKIP = "SKIPPED_NO_NEW_ROWS"
_REPEAT = "NOOP_ALREADY_SUCCEEDED"
_TPE = "DEVELOPMENT_ONLY_SYNTHETIC"


def _require(valid):
    if not valid:
        raise ValueError("Invalid bridge contract")


def _items(values):
    return [item.strip() for value in values for item in value.split(",")]


def _catalog_check(args):
    from research.small_mvp.jquants_incremental_dataset import plan

    codes, sessions = _items(args.codes), _items(args.expected_sessions)
    p = plan(args.root, codes=codes, expected_sessions=sessions)
    _require(type(p) is dict)
    status = p["status"]
    _require(type(status) is str and status in ("PLAN_UPDATE", "PLAN_NO_OP"))
    _require(p["changed"] is (status == "PLAN_UPDATE"))
    _require(all(type(p[k]) is int and p[k] > 0 for k in _COUNTS))
    _require(p["version"] <= 999999)
    _require(p["code_count"] == len(codes) and p["session_count"] == len(sessions))
    _require(p["row_count"] == len(codes) * len(sessions))
    _require(type(p["has_non_unit_adj_factor"]) is bool)
    _require(all(p[k] is False for k in _FLAGS))
    _require(type(p["qualification"]) is str and p["qualification"] == "PENDING_SEPARATE_REVIEW")
    hashes = {"state_sha256"}
    if status == "PLAN_NO_OP":
        hashes.add("version_sha256")
    _require(set(p) == {*_FLAGS, *_COUNTS, *hashes, "qualification", "status",
                        "changed", "has_non_unit_adj_factor"})
    for key in hashes:
        _require(type(p[key]) is str and re.fullmatch("[0-9a-f]{64}", p[key]))
    return dict(status="BLOCKED_REAL_DATA_NOT_QUALIFIED", plan_status=status,
                changed=p["changed"], promoted_to_official=False)


def _summary(result, tpe):
    _require(type(result) is dict and result["synthetic_only"] is True
             and result["promoted_to_official"] is False)
    status, decision = result["status"], result["decision"]
    _require(type(status) is str and type(decision) is str)
    repeat = status == _REPEAT
    stage = result["previous_status"] if repeat else status
    _require(type(stage) is str)
    out = dict(status=status, decision=decision, synthetic_only=True, promoted_to_official=False)
    if repeat:
        out["previous_status"] = stage
    else:
        _require("previous_status" not in result)
    if stage == _SKIP:
        _require(decision == _SKIP)
    elif tpe:
        # Replay uses the scheduler's committed status, with the final TPE decision.
        _require(stage == ("COMPLETED" if repeat else _TPE))
        gate = result["gate"]
        _require(type(gate) is dict and gate["status"] == _TPE)
        _require(type(gate["candidate_eligible"]) is bool and type(result["schedule_passed"]) is bool)
        eligible = result["schedule_passed"] and gate["candidate_eligible"]
        _require(result["candidate_eligible"] is eligible)
        _require(decision == ("CANDIDATE_ONLY" if eligible else "NO_IMPROVEMENT"))
        return dict(out, candidate_eligible=eligible)
    else:
        _require(stage == "COMPLETED")
        accepted = decision == "CANDIDATE_ACCEPTED_SYNTHETIC_ONLY"
        _require(accepted or decision == "NO_IMPROVEMENT")
        if not repeat:
            _require(result["acceptance"]["accepted_synthetic_only"] is accepted)
    _require(not {"gate", "candidate_eligible", "schedule_passed"}.intersection(result))
    return out


def _synthetic_run(args):
    from engine import v10_scheduled_retraining as scheduler, v10_scheduled_tpe as pipeline

    flags = dict(runtime_enable_synthetic=args.runtime_enable_synthetic,
                 runtime_synthetic_only=args.runtime_synthetic_only)
    _require(all(value is True for value in flags.values()) and type(args.candidate_tpe) is bool)
    scheduler.validate_and_load_config(args.config_path, **flags)
    path = args.manifest_path
    pipeline.validate_paths(path, args.output_dir)
    # Reject catalog metadata and external CSV references before loading rows.
    _require(path.is_file())
    manifest = json.loads(path.read_bytes())
    _require(type(manifest) is dict and not set(manifest).intersection(
        {*_FLAGS, "catalog_format", "qualification", "state_sha256", "version_sha256"}))
    _require(manifest["synthetic"] is True and manifest["data_source_type"] == "synthetic")
    _require(manifest["schema_version"] == "v10.synthetic.dataset.v1")
    _require(all(manifest.get(k, False) is False for k in
                 ("real_data", "real", "is_real", "official", "is_official",
                  "production", "is_production", "live")))
    name = manifest["csv_path"]
    _require(Path(name).name == name and name.endswith(".csv") and not (path.parent / name).is_symlink())
    dataset = scheduler.load_and_validate_dataset(
        path, max_retries=0, backoff_seconds=0, retry_counter=[0])
    pipeline.validate_input(path, dataset)
    result = scheduler.run_scheduled_retraining(
        manifest_path=path, config_path=args.config_path, output_dir=args.output_dir,
        candidate_tpe=args.candidate_tpe, **flags)
    _require(result["version"] == dataset.version)
    return _summary(result, args.candidate_tpe)


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError("Invalid arguments")


def _path(value):
    _require(value.strip())
    return Path(value)


def main(argv=None):
    parser = _Parser(description=__doc__, allow_abbrev=False)
    modes = parser.add_subparsers(dest="mode", required=True)
    check = modes.add_parser("catalog-check", allow_abbrev=False,
                             help="Read-only plan. Both valid plans exit 3.")
    check.add_argument("--root", required=True, type=_path)
    for option in ("--codes", "--expected-sessions"):
        check.add_argument(option, required=True, action="append", help="Repeat or comma-separate")
    run = modes.add_parser("synthetic-run", allow_abbrev=False,
                           help="Trusted independent synthetic fixtures only")
    for option in ("--manifest-path", "--config-path", "--output-dir"):
        run.add_argument(option, required=True, type=_path)
    run.add_argument("--runtime-enable-synthetic", action="store_true", required=True)
    run.add_argument("--runtime-synthetic-only", action="store_true", required=True)
    run.add_argument("--candidate-tpe", action="store_true", help="Evaluate synthetic candidates only")

    error = "INVALID_INPUT"
    try:
        args = parser.parse_args(argv)
        # Keep dependency diagnostics out of the public JSON channel.
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            if args.mode == "catalog-check":
                error = "CATALOG_CHECK_ERROR"
                payload, code = _catalog_check(args), 3
            else:
                error = "SYNTHETIC_RUN_ERROR"
                payload, code = _synthetic_run(args), 0
    except Exception:
        payload, code = dict(status="ERROR", error_code=error), 2
    print(json.dumps(payload, sort_keys=True))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
