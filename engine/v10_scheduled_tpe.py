"""Private, single-use synthetic candidate stage. Caller holds the scheduler flock."""
from contextlib import contextmanager
import json
import os
from pathlib import Path

from engine import v10_scheduled_retraining as schedule
from engine import v10_tpe_gate as gate


def validate_paths(manifest, root):
    fixture = gate.old._validate_study_dir_path(manifest.parent)
    gate._validate_external_fixture(fixture)
    root = gate.old._validate_study_dir_path(root)
    if manifest.is_symlink() or fixture.is_relative_to(root) or root.is_relative_to(fixture):
        raise ValueError("Use separate private fixture and output directories")


def validate_input(manifest, data):
    gate.old._validate_synthetic_only(manifest, data, True)
    name = data.manifest_raw["csv_path"]
    if (Path(name).name != name or not name.endswith(".csv")
            or data.csv_path != manifest.parent / name):
        raise ValueError("Require a local regular fixture CSV")


def _write(path, obj):
    schedule._atomic_write_bytes(path, schedule._canonical_json_bytes(obj))


@contextmanager
def reserve(root, manifest, data, split, ledger):
    folds = gate.scheduled_folds(data, split.eval_dates)
    snapshots = {"fixture.json": manifest.read_bytes(), data.csv_path.name: data.csv_path.read_bytes()}
    if (schedule._sha256_bytes(snapshots["fixture.json"]) != data.manifest_sha256
            or schedule._sha256_bytes(snapshots[data.csv_path.name]) != data.csv_sha256):
        raise schedule.IntegrityError("Fixture changed before reservation")
    end = split.eval_dates[-1].isoformat()
    pending = dict(version=data.version, dataset_fingerprint=data.dataset_fingerprint,
                   folds=list(folds), viewed_max_prediction_date=end, status="RESERVED")
    marker = manifest.parent / ".v10-outer-used.json"
    fd = os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        json.dump(pending, stream, allow_nan=False)
        stream.flush()
        os.fsync(stream.fileno())
    schedule._fsync_dir(manifest.parent)
    ledger.update(pending_tpe=pending, viewed_max_prediction_date=end)
    _write(root / schedule.LEDGER_FILENAME, ledger)
    try:
        yield snapshots
    except BaseException as exc:
        pending.update(status="FAILED", error=type(exc).__name__)
        ledger["pending_tpe"] = pending
        _write(root / schedule.LEDGER_FILENAME, ledger)
        raise


def finish(root, data, split, ledger, passes_schedule):
    run = root / schedule.RUNS_DIRNAME / data.version
    committed = schedule._verify_committed_run_dir(run)
    saved = json.loads((root / schedule.LEDGER_FILENAME).read_text(encoding="utf-8"))
    if (saved != ledger or saved["versions"][data.version] != committed["ledger_entry"]
            or committed["dataset_fingerprint"] != data.dataset_fingerprint
            or committed["updates_active_incumbent"] is not False
            or committed["status"] != "COMPLETED"
            or committed["file_checksums"]["fixture.json"] != data.manifest_sha256
            or committed["file_checksums"][data.csv_path.name] != data.csv_sha256):
        raise schedule.IntegrityError("Unconfirmed scheduled candidate")
    output = root / ("tpe-" + data.version)
    output.mkdir(mode=0o700)
    result = gate._run_gate(run / "fixture.json", output, split.eval_dates, committed=True)
    eligible = passes_schedule and result["candidate_eligible"] is True
    report = dict(version=data.version, dataset_fingerprint=data.dataset_fingerprint,
                  status=result["status"], synthetic_only=True, promoted_to_official=False,
                  decision="CANDIDATE_ONLY" if eligible else "NO_IMPROVEMENT",
                  candidate_eligible=eligible, active_incumbent=ledger["active_incumbent"],
                  schedule_passed=passes_schedule, gate=result)
    payload = schedule._canonical_json_bytes(report)
    schedule._atomic_write_bytes(output / "result.json", payload)
    ledger["versions"][data.version].update(
        decision=report["decision"], result_sha256=schedule._sha256_bytes(payload)
    )
    del ledger["pending_tpe"]
    _write(root / schedule.LEDGER_FILENAME, ledger)
    return report
