from __future__ import annotations

import fcntl
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest import mock

try:
    from research.small_mvp import jquants_incremental_dataset as mod
except ImportError:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    import jquants_incremental_dataset as mod


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _past_iso(minutes_ago: int = 10) -> str:
    return (
        datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)
    ).isoformat(timespec="seconds")


def _make_bar(
    code: str,
    session: str,
    *,
    o: Any = 100,
    h: Any = 105,
    l: Any = 95,
    c: Any = 102,
    vo: Any = 1000,
    adj_factor: Any = 1,
    exrt: Any = None,
) -> dict[str, Any]:
    return {
        "Code": code,
        "Date": session,
        "O": o,
        "H": h,
        "L": l,
        "C": c,
        "Vo": vo,
        "AdjFactor": adj_factor,
        "ExRT": exrt,
    }


def _write_private_file(path: Path, data: bytes, mode: int = 0o600) -> None:
    path.write_bytes(data)
    os.chmod(path, mode)


def _create_snapshot(
    root: Path,
    name: str,
    *,
    rows_by_code: dict[str, list[dict[str, Any]]],
    expected_sessions: list[str],
    manifest_overrides: dict[str, Any] | None = None,
    raw_file_overrides: dict[str, bytes] | None = None,
    retrieved_at: str | None = None,
) -> Path:
    snap_dir = root / name
    snap_dir.mkdir(mode=0o700, exist_ok=True)
    os.chmod(snap_dir, 0o700)
    ts = retrieved_at if retrieved_at is not None else _past_iso()
    files_map: dict[str, str] = {}
    sources_map: dict[str, list[dict[str, str]]] = {}
    for code, rows in sorted(rows_by_code.items()):
        fname = f"{code}.json"
        if raw_file_overrides and fname in raw_file_overrides:
            raw = raw_file_overrides[fname]
        else:
            raw = json.dumps(rows, ensure_ascii=True).encode("utf-8")
        _write_private_file(snap_dir / fname, raw)
        digest = _sha256(raw)
        files_map[fname] = digest
        sources_map[code] = [
            {
                "response_body_sha256": digest,
                "retrieved_at": ts,
            }
        ]

    sessions_sorted = sorted(set(expected_sessions))
    manifest: dict[str, Any] = {
        "status": "COMPLETE",
        "rights_verified": False,
        "pit_verified": False,
        "forward_eligible": False,
        "live_forward_eligible": False,
        "source_api": "https://api.jquants.com/v2/equities/bars/daily",
        "source_spec": "https://jpx-jquants.com/ja/spec/eq-bars-daily",
        "retrieved_at": ts,
        "usage": "USER_PERSONAL_PRIVATE_ONLY; NO_ACADEMIC_THIRD_PARTY_COMMERCIAL",
        "code_usage": "OWN_RESEARCH_MATERIAL_ONLY",
        "deletion_obligation": "DELETE_RESEARCH_DATA_ON_CONTRACT_TERMINATION",
        "qualification": "PENDING_SEPARATE_REVIEW",
        "available_at": None,
        "start": sessions_sorted[0],
        "end": sessions_sorted[-1],
        "expected_sessions": sessions_sorted,
        "files": files_map,
        "sources": sources_map,
        "diagnostics": {"file_count": len(files_map)},
    }
    if manifest_overrides:
        manifest.update(manifest_overrides)
    _write_private_file(
        snap_dir / "manifest.json",
        json.dumps(manifest, sort_keys=True).encode("utf-8"),
    )
    return snap_dir


class TestJQuantsIncrementalDataset(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "private_root"
        self.root.mkdir(mode=0o700)
        os.chmod(self.root, 0o700)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _versions_dir(self) -> Path:
        return self.root / mod.VERSIONS_DIR_NAME

    def test_initial_update_and_load_with_qualification_flags_false(self) -> None:
        _create_snapshot(
            self.root,
            "jquants_history_001",
            rows_by_code={
                "12340": [_make_bar("12340", "2026-01-05", o=100, h=110, l=90, c=105, vo=500, exrt=0)],
                "56780": [_make_bar("56780", "2026-01-05", o=200, h=210, l=190, c=205, vo=0, exrt="0")],
            },
            expected_sessions=["2026-01-05"],
        )
        res = mod.update(self.root, codes=["12340", "56780"], expected_sessions=["2026-01-05"])
        self.assertEqual(res["status"], "UPDATED")
        self.assertTrue(res["changed"])
        self.assertEqual(res["version"], 1)
        self.assertEqual(res["row_count"], 2)
        self.assertIs(res["rights_verified"], False)
        self.assertIs(res["pit_verified"], False)
        self.assertIs(res["forward_eligible"], False)
        self.assertIs(res["live_forward_eligible"], False)

        v1 = self._versions_dir() / "v000001.json"
        self.assertTrue(v1.is_file())
        self.assertEqual(os.stat(self._versions_dir()).st_mode & 0o777, 0o700)
        self.assertEqual(os.stat(v1).st_mode & 0o777, 0o600)

        rows = mod.load(self.root, codes=["56780", "12340"], expected_sessions=["2026-01-05"])
        self.assertEqual(len(rows), 2)
        self.assertEqual([r["Code"] for r in rows], ["12340", "56780"])
        self.assertEqual(rows[0]["O"], Decimal("100"))
        self.assertEqual(rows[0]["ExRT"], 0)
        self.assertEqual(type(rows[0]["ExRT"]), int)
        self.assertEqual(rows[1]["ExRT"], "0")
        self.assertEqual(type(rows[1]["ExRT"]), str)
        for row in rows:
            self.assertIs(row["rights_verified"], False)
            self.assertIs(row["pit_verified"], False)
            self.assertIs(row["forward_eligible"], False)
            self.assertIs(row["live_forward_eligible"], False)
            self.assertEqual(len(row["provenance"]), 1)
            self.assertIn("manifest_sha256", row["provenance"][0])
            self.assertIn("file_sha256", row["provenance"][0])

    def test_incremental_append_noop_and_old_version_immutable(self) -> None:
        _create_snapshot(
            self.root,
            "jquants_history_001",
            rows_by_code={"12340": [_make_bar("12340", "2026-01-05")]},
            expected_sessions=["2026-01-05"],
        )
        r1 = mod.update(self.root, codes=["12340"], expected_sessions=["2026-01-05"])
        self.assertEqual(r1["version"], 1)
        v1_path = self._versions_dir() / "v000001.json"
        v1_bytes = v1_path.read_bytes()

        # Re-running with no changes is a strict no-op
        r_noop = mod.update(self.root, codes=["12340"], expected_sessions=["2026-01-05"])
        self.assertEqual(r_noop["status"], "NO_OP")
        self.assertFalse(r_noop["changed"])
        self.assertEqual(r_noop["version"], 1)
        self.assertEqual(sorted(os.listdir(self._versions_dir())), ["v000001.json"])

        # Add incremental snapshot
        _create_snapshot(
            self.root,
            "jquants_history_002",
            rows_by_code={"12340": [_make_bar("12340", "2026-01-06", o=103, h=108, l=101, c=107)]},
            expected_sessions=["2026-01-06"],
        )
        r2 = mod.update(
            self.root,
            codes=["12340"],
            expected_sessions=["2026-01-05", "2026-01-06"],
        )
        self.assertEqual(r2["status"], "UPDATED")
        self.assertEqual(r2["version"], 2)
        self.assertEqual(r2["row_count"], 2)
        self.assertEqual(v1_path.read_bytes(), v1_bytes)
        self.assertEqual(
            sorted(os.listdir(self._versions_dir())),
            ["v000001.json", "v000002.json"],
        )

        rows = mod.load(
            self.root,
            codes=["12340"],
            expected_sessions=["2026-01-05", "2026-01-06"],
        )
        self.assertEqual([r["Date"] for r in rows], ["2026-01-05", "2026-01-06"])

        # Tampering with old version breaks hash chain
        _write_private_file(v1_path, v1_bytes + b" ")
        with self.assertRaises(mod.DatasetValidationError):
            mod.load(self.root, codes=["12340"], expected_sessions=["2026-01-05", "2026-01-06"])

    def test_identical_duplicate_merges_and_keeps_all_provenance(self) -> None:
        _create_snapshot(
            self.root,
            "jquants_history_001",
            rows_by_code={
                "12340": [_make_bar("12340", "2026-01-05", o=100, h=105, l=95, c=102, vo=1000, adj_factor=1, exrt=None)]
            },
            expected_sessions=["2026-01-05"],
        )
        _create_snapshot(
            self.root,
            "jquants_history_002",
            rows_by_code={
                "12340": [_make_bar("12340", "2026-01-05", o=100.00, h=105.0, l=95.000, c=102.0, vo=1000.0, adj_factor=1.0, exrt=None)]
            },
            expected_sessions=["2026-01-05"],
        )
        res = mod.update(self.root, codes=["12340"], expected_sessions=["2026-01-05"])
        self.assertEqual(res["row_count"], 1)
        rows = mod.load(self.root, codes=["12340"], expected_sessions=["2026-01-05"])
        self.assertEqual(len(rows), 1)
        prov = rows[0]["provenance"]
        self.assertEqual([p["snapshot"] for p in prov], ["jquants_history_001", "jquants_history_002"])
        self.assertEqual(len({p["manifest_sha256"] for p in prov}), 2)
        self.assertEqual(len({p["file_sha256"] for p in prov}), 2)

    def test_order_determinism_and_no_timestamp_diff(self) -> None:
        root_a = Path(self._tmp.name) / "root_a"
        root_b = Path(self._tmp.name) / "root_b"
        for r in (root_a, root_b):
            r.mkdir(mode=0o700)
            os.chmod(r, 0o700)

        fixed_ts = "2026-01-10T09:00:00+09:00"
        for r in (root_a, root_b):
            _create_snapshot(
                r,
                "jquants_history_a",
                rows_by_code={
                    "12340": [_make_bar("12340", "2026-01-05")],
                    "56780": [_make_bar("56780", "2026-01-05")],
                },
                expected_sessions=["2026-01-05"],
                retrieved_at=fixed_ts,
            )
            _create_snapshot(
                r,
                "jquants_history_b",
                rows_by_code={
                    "12340": [_make_bar("12340", "2026-01-06")],
                    "56780": [_make_bar("56780", "2026-01-06")],
                },
                expected_sessions=["2026-01-06"],
                retrieved_at=fixed_ts,
            )

        mod.update(root_a, codes=["12340", "56780"], expected_sessions=["2026-01-05", "2026-01-06"])
        mod.update(root_b, codes=["56780", "12340"], expected_sessions=["2026-01-06", "2026-01-05"])

        bytes_a = (root_a / mod.VERSIONS_DIR_NAME / "v000001.json").read_bytes()
        bytes_b = (root_b / mod.VERSIONS_DIR_NAME / "v000001.json").read_bytes()
        self.assertEqual(bytes_a, bytes_b)

    def test_duplicate_conflict_value_and_exrt_types_rejected(self) -> None:
        cases: list[tuple[dict[str, Any], dict[str, Any]]] = [
            (
                _make_bar("12340", "2026-01-05", c=102),
                _make_bar("12340", "2026-01-05", c=103),
            ),
            (
                _make_bar("12340", "2026-01-05", exrt=0),
                _make_bar("12340", "2026-01-05", exrt=False),
            ),
            (
                _make_bar("12340", "2026-01-05", exrt=0),
                _make_bar("12340", "2026-01-05", exrt=0.0),
            ),
            (
                _make_bar("12340", "2026-01-05", exrt=0),
                _make_bar("12340", "2026-01-05", exrt="0"),
            ),
            (
                _make_bar("12340", "2026-01-05", exrt=None),
                _make_bar("12340", "2026-01-05", exrt=""),
            ),
        ]
        for idx, (bar1, bar2) in enumerate(cases):
            case_root = Path(self._tmp.name) / f"conflict_{idx}"
            case_root.mkdir(mode=0o700)
            os.chmod(case_root, 0o700)
            _create_snapshot(
                case_root,
                "jquants_history_001",
                rows_by_code={"12340": [bar1]},
                expected_sessions=["2026-01-05"],
            )
            _create_snapshot(
                case_root,
                "jquants_history_002",
                rows_by_code={"12340": [bar2]},
                expected_sessions=["2026-01-05"],
            )
            with self.assertRaises(mod.DatasetValidationError) as ctx:
                mod.update(case_root, codes=["12340"], expected_sessions=["2026-01-05"])
            self.assertEqual(ctx.exception.code, "duplicate_row_conflict")
            self.assertFalse((case_root / mod.VERSIONS_DIR_NAME).exists())

    def test_existing_input_tampered_or_missing_rejected(self) -> None:
        snap1 = _create_snapshot(
            self.root,
            "jquants_history_001",
            rows_by_code={"12340": [_make_bar("12340", "2026-01-05")]},
            expected_sessions=["2026-01-05"],
        )
        mod.update(self.root, codes=["12340"], expected_sessions=["2026-01-05"])

        # Tamper file + re-sign manifest of old snapshot -> hash differs from catalog
        _create_snapshot(
            self.root,
            "jquants_history_001",
            rows_by_code={"12340": [_make_bar("12340", "2026-01-05", c=104)]},
            expected_sessions=["2026-01-05"],
        )
        with self.assertRaises(mod.DatasetValidationError) as ctx:
            mod.update(self.root, codes=["12340"], expected_sessions=["2026-01-05"])
        self.assertEqual(ctx.exception.code, "previous_snapshot_tampered")
        with self.assertRaises(mod.DatasetValidationError) as ctx:
            mod.load(self.root, codes=["12340"], expected_sessions=["2026-01-05"])
        self.assertEqual(ctx.exception.code, "cataloged_snapshot_tampered")

        # Delete cataloged snapshot
        shutil.rmtree(snap1)
        _create_snapshot(
            self.root,
            "jquants_history_002",
            rows_by_code={"12340": [_make_bar("12340", "2026-01-05")]},
            expected_sessions=["2026-01-05"],
        )
        with self.assertRaises(mod.DatasetValidationError) as ctx:
            mod.update(self.root, codes=["12340"], expected_sessions=["2026-01-05"])
        self.assertEqual(ctx.exception.code, "previous_snapshot_missing")
        with self.assertRaises(mod.DatasetValidationError) as ctx:
            mod.load(self.root, codes=["12340"], expected_sessions=["2026-01-05"])
        self.assertEqual(ctx.exception.code, "cataloged_snapshot_missing")

    def test_missing_session_out_of_scope_shrink_and_pending_ignored(self) -> None:
        # Pending dir with junk should be ignored
        pending_dir = self.root / "jquants_history_002.pending"
        pending_dir.mkdir(mode=0o700)
        _write_private_file(pending_dir / "manifest.json", b"not json")

        _create_snapshot(
            self.root,
            "jquants_history_001",
            rows_by_code={
                "12340": [
                    _make_bar("12340", "2026-01-05"),
                    _make_bar("12340", "2026-01-06"),
                ],
                "99990": [
                    _make_bar("99990", "2026-01-05"),
                    _make_bar("99990", "2026-01-06"),
                ],
            },
            expected_sessions=["2026-01-05", "2026-01-06"],
        )

        # Missing requested session -> rejected, no artifacts
        with self.assertRaises(mod.DatasetValidationError) as ctx:
            mod.update(
                self.root,
                codes=["12340"],
                expected_sessions=["2026-01-05", "2026-01-06", "2026-01-07"],
            )
        self.assertEqual(ctx.exception.code, "incomplete_coverage")
        self.assertFalse(self._versions_dir().exists())

        # Out-of-scope code 99990 and session 2026-01-06 are not mixed in
        res = mod.update(self.root, codes=["12340"], expected_sessions=["2026-01-05"])
        self.assertEqual(res["row_count"], 1)
        rows = mod.load(self.root, codes=["12340"], expected_sessions=["2026-01-05"])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["Code"], "12340")
        self.assertEqual(rows[0]["Date"], "2026-01-05")

        # Expand then attempt shrink -> rejected
        mod.update(
            self.root,
            codes=["12340", "99990"],
            expected_sessions=["2026-01-05", "2026-01-06"],
        )
        with self.assertRaises(mod.DatasetValidationError) as ctx:
            mod.update(self.root, codes=["12340"], expected_sessions=["2026-01-05", "2026-01-06"])
        self.assertEqual(ctx.exception.code, "shrink_codes_not_allowed")
        with self.assertRaises(mod.DatasetValidationError) as ctx:
            mod.update(self.root, codes=["12340", "99990"], expected_sessions=["2026-01-05"])
        self.assertEqual(ctx.exception.code, "shrink_sessions_not_allowed")

    def test_abnormal_completed_dir_and_invalid_ohlcv_and_json_rejected(self) -> None:
        bad_raws: list[bytes] = [
            b'[{"Code":"12340","Date":"2026-01-05","O":0,"H":105,"L":95,"C":102,"Vo":10,"AdjFactor":1,"ExRT":null}]',
            b'[{"Code":"12340","Date":"2026-01-05","O":100,"H":90,"L":95,"C":92,"Vo":10,"AdjFactor":1,"ExRT":null}]',
            b'[{"Code":"12340","Date":"2026-01-05","O":100,"H":105,"L":95,"C":102,"Vo":-1,"AdjFactor":1,"ExRT":null}]',
            b'[{"Code":"12340","Date":"2026-01-05","O":NaN,"H":105,"L":95,"C":102,"Vo":10,"AdjFactor":1,"ExRT":null}]',
            b'[{"Code":"12340","Date":"2026-01-05","O":Infinity,"H":105,"L":95,"C":102,"Vo":10,"AdjFactor":1,"ExRT":null}]',
            b'[{"Code":"12340","Date":"2026-01-05","O":true,"H":105,"L":95,"C":102,"Vo":10,"AdjFactor":1,"ExRT":null}]',
            b'[{"Code":"12340","Date":"2026-01-05","O":100,"H":105,"L":95,"C":102,"Vo":false,"AdjFactor":1,"ExRT":null}]',
            b'[{"Code":"12340","Date":"2026-01-05","O":100,"H":105,"L":95,"C":102,"Vo":10,"AdjFactor":1,"ExRT":null,"AdjC":102}]',
            b'[{"Code":"12340","Date":"2026-01-05","O":100,"O":100,"H":105,"L":95,"C":102,"Vo":10,"AdjFactor":1,"ExRT":null}]',
        ]
        for idx, raw in enumerate(bad_raws):
            case_root = Path(self._tmp.name) / f"bad_ohlcv_{idx}"
            case_root.mkdir(mode=0o700)
            os.chmod(case_root, 0o700)
            _create_snapshot(
                case_root,
                "jquants_history_001",
                rows_by_code={"12340": []},
                expected_sessions=["2026-01-05"],
                raw_file_overrides={"12340.json": raw},
            )
            with self.assertRaises(mod.DatasetValidationError):
                mod.update(case_root, codes=["12340"], expected_sessions=["2026-01-05"])
            self.assertFalse((case_root / mod.VERSIONS_DIR_NAME).exists())

    def test_adj_factor_validation_and_conservative_load_rejection(self) -> None:
        # Non-positive or bool AdjFactor rejected at update
        for bad_factor in (0, -0.5, True):
            case_root = Path(self._tmp.name) / f"bad_factor_{bad_factor}"
            case_root.mkdir(mode=0o700)
            os.chmod(case_root, 0o700)
            _create_snapshot(
                case_root,
                "jquants_history_001",
                rows_by_code={"12340": [_make_bar("12340", "2026-01-05", adj_factor=bad_factor)]},
                expected_sessions=["2026-01-05"],
            )
            with self.assertRaises(mod.DatasetValidationError):
                mod.update(case_root, codes=["12340"], expected_sessions=["2026-01-05"])

        # Positive non-1 AdjFactor: catalogable without promoting qualification, rejected in load()
        _create_snapshot(
            self.root,
            "jquants_history_001",
            rows_by_code={"12340": [_make_bar("12340", "2026-01-05", adj_factor=0.5)]},
            expected_sessions=["2026-01-05"],
        )
        res = mod.update(self.root, codes=["12340"], expected_sessions=["2026-01-05"])
        self.assertTrue(res["has_non_unit_adj_factor"])
        self.assertIs(res["rights_verified"], False)
        self.assertIs(res["forward_eligible"], False)
        with self.assertRaises(mod.DatasetValidationError) as ctx:
            mod.load(self.root, codes=["12340"], expected_sessions=["2026-01-05"])
        self.assertEqual(ctx.exception.code, "non_unit_adj_factor_rejected_in_load")

    def test_invalid_timezone_hash_and_flags_rejected(self) -> None:
        future_ts = (datetime.now(timezone.utc) + timedelta(days=2)).isoformat(timespec="seconds")
        naive_ts = "2026-01-05T15:00:00"
        override_cases: list[dict[str, Any]] = [
            {"retrieved_at": naive_ts},
            {"retrieved_at": future_ts},
            {"rights_verified": True},
            {"pit_verified": True},
            {"forward_eligible": True},
            {"live_forward_eligible": True},
            {"status": "INCOMPLETE"},
            {"source_api": "https://example.invalid/v2"},
            {"available_at": "2026-01-05T00:00:00+00:00"},
            {"qualification": "APPROVED"},
            {"usage": "PUBLIC"},
        ]
        for idx, overrides in enumerate(override_cases):
            case_root = Path(self._tmp.name) / f"bad_manifest_{idx}"
            case_root.mkdir(mode=0o700)
            os.chmod(case_root, 0o700)
            _create_snapshot(
                case_root,
                "jquants_history_001",
                rows_by_code={"12340": [_make_bar("12340", "2026-01-05")]},
                expected_sessions=["2026-01-05"],
                manifest_overrides=overrides,
            )
            with self.assertRaises(mod.DatasetValidationError):
                mod.update(case_root, codes=["12340"], expected_sessions=["2026-01-05"])

        # File SHA-256 mismatch
        snap = _create_snapshot(
            self.root,
            "jquants_history_001",
            rows_by_code={"12340": [_make_bar("12340", "2026-01-05")]},
            expected_sessions=["2026-01-05"],
        )
        _write_private_file(
            snap / "12340.json",
            json.dumps([_make_bar("12340", "2026-01-05", c=103)]).encode("utf-8"),
        )
        with self.assertRaises(mod.DatasetValidationError) as ctx:
            mod.update(self.root, codes=["12340"], expected_sessions=["2026-01-05"])
        self.assertEqual(ctx.exception.code, "file_sha256_mismatch")

    def test_symlinks_and_unsafe_permissions_rejected(self) -> None:
        _create_snapshot(
            self.root,
            "jquants_history_001",
            rows_by_code={"12340": [_make_bar("12340", "2026-01-05")]},
            expected_sessions=["2026-01-05"],
        )

        # Symlink root
        link_root = Path(self._tmp.name) / "symlink_root"
        os.symlink(self.root, link_root)
        with self.assertRaises(mod.DatasetValidationError) as ctx:
            mod.update(link_root, codes=["12340"], expected_sessions=["2026-01-05"])
        self.assertEqual(ctx.exception.code, "root_is_symlink")

        # Unsafe root permissions
        os.chmod(self.root, 0o755)
        with self.assertRaises(mod.DatasetValidationError) as ctx:
            mod.update(self.root, codes=["12340"], expected_sessions=["2026-01-05"])
        self.assertEqual(ctx.exception.code, "unsafe_directory_permissions")
        os.chmod(self.root, 0o700)

        # Unsafe data file permissions
        data_file = self.root / "jquants_history_001" / "12340.json"
        os.chmod(data_file, 0o644)
        with self.assertRaises(mod.DatasetValidationError) as ctx:
            mod.update(self.root, codes=["12340"], expected_sessions=["2026-01-05"])
        self.assertEqual(ctx.exception.code, "unsafe_file_permissions")
        os.chmod(data_file, 0o600)

        # Symlink snapshot entry
        target = Path(self._tmp.name) / "external_snap"
        target.mkdir(mode=0o700)
        os.symlink(target, self.root / "jquants_history_002")
        with self.assertRaises(mod.DatasetValidationError) as ctx:
            mod.update(self.root, codes=["12340"], expected_sessions=["2026-01-05"])
        self.assertEqual(ctx.exception.code, "symlink_rejected")

    def test_concurrent_lock_and_input_race_rejected_without_artifacts(self) -> None:
        snap = _create_snapshot(
            self.root,
            "jquants_history_001",
            rows_by_code={"12340": [_make_bar("12340", "2026-01-05")]},
            expected_sessions=["2026-01-05"],
        )
        # Hold exclusive flock on root to simulate concurrent updater
        fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaises(mod.DatasetLockError) as ctx:
                mod.update(self.root, codes=["12340"], expected_sessions=["2026-01-05"])
            self.assertEqual(ctx.exception.code, "root_lock_unavailable")
            self.assertFalse(self._versions_dir().exists())
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

        # Simulate input modification race right before re-hash verification
        real_verify = mod._verify_snapshots_unchanged

        def _tamper_then_verify(root_fd: int, expected: list[dict[str, Any]]) -> None:
            _write_private_file(
                snap / "12340.json",
                json.dumps([_make_bar("12340", "2026-01-05", c=104)]).encode("utf-8"),
            )
            real_verify(root_fd, expected)

        with mock.patch.object(mod, "_verify_snapshots_unchanged", side_effect=_tamper_then_verify):
            with self.assertRaises(mod.DatasetValidationError) as ctx:
                mod.update(self.root, codes=["12340"], expected_sessions=["2026-01-05"])
            self.assertEqual(ctx.exception.code, "input_modified_during_update")
        self.assertFalse(self._versions_dir().exists())

    def test_load_does_not_auto_ingest_new_snapshot(self) -> None:
        _create_snapshot(
            self.root,
            "jquants_history_001",
            rows_by_code={"12340": [_make_bar("12340", "2026-01-05")]},
            expected_sessions=["2026-01-05"],
        )
        mod.update(self.root, codes=["12340"], expected_sessions=["2026-01-05"])

        # Place a new valid snapshot without calling update()
        _create_snapshot(
            self.root,
            "jquants_history_002",
            rows_by_code={"12340": [_make_bar("12340", "2026-01-06")]},
            expected_sessions=["2026-01-06"],
        )
        rows = mod.load(self.root, codes=["12340"], expected_sessions=["2026-01-05"])
        self.assertEqual(len(rows), 1)
        self.assertEqual(sorted(os.listdir(self._versions_dir())), ["v000001.json"])

        with self.assertRaises(mod.DatasetValidationError) as ctx:
            mod.load(self.root, codes=["12340"], expected_sessions=["2026-01-05", "2026-01-06"])
        self.assertEqual(ctx.exception.code, "requested_scope_not_in_catalog")
        self.assertEqual(sorted(os.listdir(self._versions_dir())), ["v000001.json"])

    def test_cli_modes_sanitized_output_and_git_ignore_policy(self) -> None:
        _create_snapshot(
            self.root,
            "jquants_history_001",
            rows_by_code={"12340": [_make_bar("12340", "2026-01-05")]},
            expected_sessions=["2026-01-05"],
        )

        # Missing --private-personal-study is rejected without leaking path or values
        out_buf, err_buf = io.StringIO(), io.StringIO()
        with redirect_stdout(out_buf), redirect_stderr(err_buf):
            rc = mod.main([
                "--root", str(self.root),
                "--codes", "12340",
                "--sessions", "2026-01-05",
            ])
        self.assertEqual(rc, 1)
        self.assertNotIn(str(self.root), err_buf.getvalue())
        self.assertNotIn("12340", err_buf.getvalue())
        self.assertEqual(json.loads(err_buf.getvalue())["error_code"], "private_personal_study_flag_required")

        # Default is read-only plan (writes nothing)
        out_buf, err_buf = io.StringIO(), io.StringIO()
        with redirect_stdout(out_buf), redirect_stderr(err_buf):
            rc = mod.main([
                "--root", str(self.root),
                "--codes", "12340",
                "--sessions", "2026-01-05",
                "--private-personal-study",
            ])
        self.assertEqual(rc, 0)
        self.assertFalse(self._versions_dir().exists())
        plan_payload = json.loads(out_buf.getvalue())
        self.assertEqual(plan_payload["status"], "PLAN_UPDATE")
        self.assertEqual(plan_payload["row_count"], 1)
        self.assertNotIn(str(self.root), out_buf.getvalue())
        self.assertNotIn("12340", out_buf.getvalue())

        # --execute writes catalog
        out_buf, err_buf = io.StringIO(), io.StringIO()
        with redirect_stdout(out_buf), redirect_stderr(err_buf):
            rc = mod.main([
                "--root", str(self.root),
                "--codes", "12340",
                "--sessions", "2026-01-05",
                "--private-personal-study",
                "--execute",
            ])
        self.assertEqual(rc, 0)
        exec_payload = json.loads(out_buf.getvalue())
        self.assertEqual(exec_payload["status"], "UPDATED")
        self.assertTrue(self._versions_dir().exists())

        # --load reads catalog
        out_buf, err_buf = io.StringIO(), io.StringIO()
        with redirect_stdout(out_buf), redirect_stderr(err_buf):
            rc = mod.main([
                "--root", str(self.root),
                "--codes", "12340",
                "--sessions", "2026-01-05",
                "--private-personal-study",
                "--load",
            ])
        self.assertEqual(rc, 0)
        load_payload = json.loads(out_buf.getvalue())
        self.assertEqual(load_payload["status"], "LOADED")
        self.assertEqual(load_payload["row_count"], 1)

        # Git-ignored enforcement inside a temporary git repo
        if shutil.which("git") is not None:
            repo = Path(self._tmp.name) / "git_repo"
            repo.mkdir(mode=0o700)
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            git_root = repo / "local_results"
            git_root.mkdir(mode=0o700)
            os.chmod(git_root, 0o700)
            _create_snapshot(
                git_root,
                "jquants_history_001",
                rows_by_code={"12340": [_make_bar("12340", "2026-01-05")]},
                expected_sessions=["2026-01-05"],
            )
            out_buf, err_buf = io.StringIO(), io.StringIO()
            with redirect_stdout(out_buf), redirect_stderr(err_buf):
                rc = mod.main([
                    "--root", str(git_root),
                    "--codes", "12340",
                    "--sessions", "2026-01-05",
                    "--private-personal-study",
                ])
            self.assertEqual(rc, 1)
            self.assertEqual(json.loads(err_buf.getvalue())["error_code"], "root_not_git_ignored")

            (repo / ".gitignore").write_text("local_results/\n", encoding="utf-8")
            out_buf, err_buf = io.StringIO(), io.StringIO()
            with redirect_stdout(out_buf), redirect_stderr(err_buf):
                rc = mod.main([
                    "--root", str(git_root),
                    "--codes", "12340",
                    "--sessions", "2026-01-05",
                    "--private-personal-study",
                ])
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(out_buf.getvalue())["status"], "PLAN_UPDATE")


if __name__ == "__main__":
    unittest.main()
