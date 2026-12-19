"""Offline boundary tests. Acquisition fixtures never supply training rows."""
from contextlib import closing, redirect_stdout, redirect_stderr
import io
import json
import sqlite3
import hashlib
from unittest.mock import patch

import pytest

from engine import v10_retraining_bridge as bridge, v10_scheduled_retraining as scheduler
from research.small_mvp.tests import test_auto_acquisition_catalog_e2e as upstream
from tests import test_v10_scheduled_tpe as syn


def invoke(args, expected):
    stdout, stderr = io.StringIO(), io.StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        code = bridge.main(list(map(str, args)))
    assert code == expected
    assert not stderr.getvalue()
    assert "private" not in stdout.getvalue() and "secret" not in stdout.getvalue()
    payload = json.loads(stdout.getvalue())
    if expected == 2:
        assert payload["status"] == "ERROR"
    return payload


def catalog_args(root, sessions):
    return ["catalog-check", "--root", root, "--codes", upstream.CODE,
            "--expected-sessions", ",".join(sessions)]


def test_acquisition_read_only(tmp_path):
    root = tmp_path / "private"
    days, catalog, acq = upstream.DAYS, upstream.catalog, upstream.acquisition
    config = dict(codes=[upstream.CODE], contract_start=days[0], usage_rights_confirmed=True,
                  direct_api_approved=True, exclusive_schedule_confirmed=True)

    def check(sessions, status=None):
        before = syn.snapshot(root)
        with (patch.object(catalog, "load") as load, patch.object(catalog, "update") as update,
              patch.object(scheduler, "run_scheduled_retraining") as train):
            result = invoke(catalog_args(root, sessions), 3 if status else 2)
            for action in (load, update, train):
                action.assert_not_called()
        assert syn.snapshot(root) == before
        if status:
            assert result == dict(status="BLOCKED_REAL_DATA_NOT_QUALIFIED", plan_status=status,
                                  changed=status == "PLAN_UPDATE", promoted_to_official=False)
        else:
            assert result["error_code"] == "CATALOG_CHECK_ERROR"

    check(days[:2])
    assert not root.exists()
    with (patch.object(upstream.collector, "BASE", root),
          patch.object(upstream.collector, "_ignored", return_value=True),
          patch.object(acq, "load_env", return_value="synthetic"),
          patch.object(acq, "DailyConnection") as factory):
        for version, n, bars in [(1, 2, days[:2]), (2, 6, days[-1:]), (2, 6, [])]:
            sessions = days[:2] if n == 2 else days[:2] + days[-1:]
            factory.return_value = upstream.fake_client(n, bars)
            config["contract_end"] = days[n-1]
            assert acq.run(config, None, execute=True)["status"] == ("COMPLETE" if bars else "NO_OP")
            check(sessions, "PLAN_UPDATE" if bars else "PLAN_NO_OP")
            updated = catalog.update(root, codes=[upstream.CODE], expected_sessions=sessions)
            assert (updated["version"], updated["row_count"]) == (version, len(sessions))
            check(sessions, "PLAN_NO_OP")

    record = root / catalog.VERSIONS_DIR_NAME / "v000002.json"
    doc = json.loads(record.read_bytes())
    doc["version_sha256"] = "0" * 64
    record.write_text(json.dumps(doc))
    check(sessions)
    record.write_text("{")
    check(sessions)


@pytest.mark.parametrize("key,value", [
    ("status", "UPDATED"), ("changed", 0), ("changed", True), ("version", True),
    ("version", 0), ("row_count", 2), ("code_count", 1.0), ("session_count", False),
    ("snapshot_count", None), ("state_sha256", "x"*64), ("version_sha256", None),
    ("qualification", "APPROVED"), ("rights_verified", True), ("pit_verified", 0),
    ("forward_eligible", True), ("live_forward_eligible", True),
])
def test_invalid_plan(tmp_path, key, value):
    plan = dict(status="PLAN_NO_OP", changed=False, version=1, snapshot_count=1, code_count=1,
                session_count=1, row_count=1, state_sha256="a"*64, version_sha256="b"*64,
                qualification="PENDING_SEPARATE_REVIEW", rights_verified=False, pit_verified=False,
                forward_eligible=False, live_forward_eligible=False, has_non_unit_adj_factor=False)
    if value is None:
        del plan[key]
    else:
        plan[key] = value
    with patch.object(upstream.catalog, "plan", return_value=plan):
        assert invoke(catalog_args(tmp_path, upstream.DAYS[:1]), 2)["error_code"] == "CATALOG_CHECK_ERROR"


def test_cli(tmp_path, capsys):
    with pytest.raises(SystemExit) as exc:
        bridge.main(["synthetic-run", "--help"])
    assert exc.value.code == 0 and "--candidate-tpe" in capsys.readouterr().out
    args = catalog_args(tmp_path, upstream.DAYS)
    with patch.object(upstream.catalog, "plan", side_effect=RuntimeError("secret")):
        assert invoke(args, 2)["error_code"] == "CATALOG_CHECK_ERROR"
    assert invoke(args + ["--candidate-tpe", "secret"], 2)["error_code"] == "INVALID_INPUT"


def command(path, config, root):
    return ["synthetic-run", "--manifest-path", path, "--config-path", config,
            "--output-dir", root, "--runtime-enable-synthetic", "--runtime-synthetic-only"]


def test_guards(tmp_path):
    root = syn._make_study_dir(tmp_path)
    config = syn._write_enabled_config(tmp_path)
    path = syn.fixture(tmp_path, "v1")
    args = command(path, config, root)
    original = json.loads(path.read_bytes())
    with patch.object(scheduler, "run_scheduled_retraining") as run:
        for flag in args[-2:]:
            invoke([a for a in args if a != flag], 2)
        invoke(args + ["--root", "secret"], 2)
        for change in ({"synthetic": 1}, {"real_data": True}, {"data_source_type": "real"},
                       {"csv_path": "../private.csv"}, {"production": True}, {"qualification": "PENDING_SEPARATE_REVIEW"}):
            path.write_text(json.dumps(original | change))
            invoke(args, 2)
        path.write_text(json.dumps({"catalog_format": upstream.catalog.CATALOG_FORMAT}))
        invoke(args + ["--candidate-tpe"], 2)
        path.write_text(json.dumps(original))
        for change in ({"enabled": False}, {"allow_official_promotion": True}, {"synthetic_only": 1}):
            syn._write_enabled_config(tmp_path, change)
            invoke(args, 2)
        run.assert_not_called()
    assert not list(root.iterdir())


def test_default_and_failure(tmp_path):
    root = syn._make_study_dir(tmp_path)
    args = command(syn.fixture(tmp_path, "base"), syn._write_enabled_config(tmp_path), root)
    with patch.object(scheduler, "run_scheduled_retraining", side_effect=RuntimeError("secret")) as run:
        assert invoke(args, 2)["error_code"] == "SYNTHETIC_RUN_ERROR"
        assert run.call_args.kwargs["candidate_tpe"] is False
    assert invoke(args, 0)["status"] == "COMPLETED"
    assert invoke(args, 0)["status"] == "NOOP_ALREADY_SUCCEEDED"


def test_result_contract():
    report = dict(status="DEVELOPMENT_ONLY_SYNTHETIC", synthetic_only=True, promoted_to_official=False,
                  decision="CANDIDATE_ONLY", candidate_eligible=True, schedule_passed=True,
                  gate=dict(status="DEVELOPMENT_ONLY_SYNTHETIC", candidate_eligible=True))
    assert bridge._summary(report, True)["candidate_eligible"] is True
    for change in (dict(promoted_to_official=0), dict(synthetic_only=1), dict(status="FAILED"),
                   dict(decision="NO_IMPROVEMENT"), dict(candidate_eligible=1),
                   dict(schedule_passed=False), dict(gate={}), dict(status="COMPLETED")):
        with pytest.raises((ValueError, KeyError)):
            bridge._summary(report | change, True)


def test_interrupted_tpe_cannot_restart(tmp_path):
    root = syn._make_study_dir(tmp_path)
    path = syn.fixture(tmp_path, "v1")
    args = command(path, syn._write_enabled_config(tmp_path), root) + ["--candidate-tpe"]
    with patch.object(syn.gate, "_run_gate", side_effect=RuntimeError("secret")) as gate:
        assert invoke(args, 2)["error_code"] == "SYNTHETIC_RUN_ERROR"
        assert syn.ledger(root)["pending_tpe"]["status"] == "FAILED"
        before = syn.snapshot(root)
        assert invoke(args, 2)["error_code"] == "SYNTHETIC_RUN_ERROR"
        gate.assert_called_once()
        assert syn.snapshot(root) == before


def test_tpe_versions(tmp_path):
    root = syn._make_study_dir(tmp_path)
    config = syn._write_enabled_config(tmp_path)

    def run(path):
        result = invoke(command(path, config, root) + ["--candidate-tpe"], 0)
        assert result["promoted_to_official"] is False
        print(json.dumps(result, sort_keys=True))
        return result

    for version, days in [("v1", 170), ("v2", 190)]:
        path = syn.fixture(tmp_path, version, days)
        print(version, days)
        result = run(path)
        assert result["status"] == "DEVELOPMENT_ONLY_SYNTHETIC"
        assert result["decision"] == "NO_IMPROVEMENT" and result["candidate_eligible"] is False
        ledger = syn.ledger(root)
        assert ledger["versions"][version]["decision"] == result["decision"]
        assert ledger["active_incumbent"] is None and "pending_tpe" not in ledger
        tpe = root / f"tpe-{version}"
        stored = (tpe / "result.json").read_bytes()
        assert hashlib.sha256(stored).hexdigest() == ledger["versions"][version]["result_sha256"]
        reservation = json.loads((path.parent / ".v10-outer-used.json").read_bytes())
        assert reservation["version"] == version and reservation["status"] == "RESERVED"
        assert set(map(int, json.loads(stored)["gate"]["fold_delta"])) == set(reservation["folds"])
        studies = list(tpe.glob("*/optuna_studies.sqlite3"))
        assert len(studies) == 3 * len(reservation["folds"]) > 0
        for db in studies:
            with closing(sqlite3.connect(db.as_uri() + "?mode=ro&immutable=1", uri=True)) as conn:
                assert conn.execute("SELECT state FROM trials").fetchall() == [("COMPLETE",)] * 3
        if version == "v1":
            before = syn.snapshot(root)
            with patch.object(scheduler, "fit_model_on_train") as fit:
                assert run(path) == dict(result, status="NOOP_ALREADY_SUCCEEDED", previous_status="COMPLETED")
                fit.assert_not_called()
            assert syn.snapshot(root) == before
            old = syn.snapshot(root / "runs" / version) | syn.snapshot(root / "tpe-v1")
    same = syn.fixture(tmp_path, "same", 190)
    with patch.object(scheduler, "fit_model_on_train") as fit:
        assert run(same)["status"] == "SKIPPED_NO_NEW_ROWS"
        assert run(same)["previous_status"] == "SKIPPED_NO_NEW_ROWS"
        fit.assert_not_called()
    assert not (root / "tpe-same").exists()
    assert old == syn.snapshot(root / "runs" / "v1") | syn.snapshot(root / "tpe-v1")
