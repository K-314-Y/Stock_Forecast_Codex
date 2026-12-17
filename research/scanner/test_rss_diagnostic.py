"""Tests use only fabricated CSV in temporary directories."""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from research.scanner import rss_diagnostic as diagnostic

HEADER = "Code,Date,Open,High,Low,Close,Volume\n"
ROW = "FAKE1,2024-01-02,100,110,90,105,1000\n"


class DiagnosticTests(unittest.TestCase):
    def run_stdin(self, payload, expected=0):
        if isinstance(payload, str):
            payload = payload.encode("utf-8")
        stream = io.BytesIO(payload)
        out, err = io.StringIO(), io.StringIO()
        with patch.object(sys, "stdin") as stdin, redirect_stdout(out), redirect_stderr(err):
            stdin.buffer = stream
            with patch("builtins.open", side_effect=AssertionError("No disk access")):
                status = diagnostic.main(["--stdin"])
        self.assertEqual(status, expected)
        self.assertEqual(err.getvalue(), "")
        self.assertNotIn("FAKE1", out.getvalue())
        self.assertNotIn("2024-01-02", out.getvalue())
        result = json.loads(out.getvalue())
        for key in ("forward_eligible", "raw_basis_verified", "volume_basis_verified"):
            self.assertIs(result[key], False)
        self.assertEqual(result["reason"], "UNVERIFIED_ADJUSTMENT_BASIS")
        return result, stream.tell()

    def test_stdin_bom_and_cli(self):
        result, _ = self.run_stdin(("\ufeff" + HEADER + ROW).replace("\n", "\r\n"))
        self.assertEqual(result["row_count"], 1)
        completed = subprocess.run(
            [sys.executable, "-B", "-m", "research.scanner.rss_diagnostic", "--stdin"],
            input=(HEADER + ROW).encode("utf-8"), capture_output=True, check=False)
        self.assertEqual(completed.returncode, 0)
        self.assertEqual(completed.stderr, b"")
        self.assertEqual(json.loads(completed.stdout), result)

    def test_stdin_validation_and_bounds(self):
        for payload, error in ((b"\xff", "INVALID_UTF8"), (b"\xef\xbb", "INVALID_UTF8"),
                               ("", "INVALID_HEADER"), (HEADER, "NO_DATA_ROWS"),
                               (HEADER + ROW + ROW, "DUPLICATE_CODE_DATE"),
                               (HEADER + ROW.replace("100,", "nan,"), "INVALID_NUMBER")):
            with self.subTest(error=error):
                self.assertEqual(self.run_stdin(payload, 2)[0]["error"], error)
        with patch.object(diagnostic, "MAX_BYTES", 10):
            result, consumed = self.run_stdin(HEADER + ROW, 2)
            self.assertEqual(result["error"], "FILE_TOO_LARGE")
            self.assertEqual(consumed, 11)
        with patch.object(diagnostic, "MAX_ROWS", 1):
            self.assertEqual(self.run_stdin(HEADER + ROW + ROW, 2)[0]["error"], "TOO_MANY_ROWS")

    def test_stdin_read_error_and_mutual_exclusion(self):
        for args in (["--stdin"], ["--stdin", "--csv", "unused"]):
            out, err = io.StringIO(), io.StringIO()
            with patch.object(sys, "stdin") as stdin, redirect_stdout(out), redirect_stderr(err):
                stdin.buffer.read.side_effect = OSError("PRIVATE INPUT")
                self.assertEqual(diagnostic.main(args), 2)
                if "--csv" in args:
                    stdin.buffer.read.assert_not_called()
            self.assertEqual(err.getvalue(), "")
            self.assertNotIn("PRIVATE", out.getvalue())
            self.assertEqual(json.loads(out.getvalue())["error"],
                             "INVALID_ARGUMENTS" if "--csv" in args else "STDIN_READ_ERROR")

    def run_csv(self, content, expected=0):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "fabricated.csv"
            payload = content.encode("utf-8") if isinstance(content, str) else content
            path.write_bytes(payload)
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                status = diagnostic.main(["--csv", str(path)])
            self.assertEqual(status, expected)
            self.assertEqual(err.getvalue(), "")
            self.assertEqual(path.read_bytes(), payload)
            self.assertEqual(list(Path(directory).iterdir()), [path])
        result = json.loads(out.getvalue())
        self.assertFalse(result["forward_eligible"])
        self.assertFalse(result["raw_basis_verified"])
        self.assertFalse(result["volume_basis_verified"])
        self.assertEqual(result["reason"], "UNVERIFIED_ADJUSTMENT_BASIS")
        self.assertNotIn("FAKE1", out.getvalue())
        self.assertNotIn("2024-01-02", out.getvalue())
        return result

    def test_single_session_remains_unverified(self):
        result = self.run_csv(HEADER + ROW)
        self.assertTrue(result["syntax_valid"])
        self.assertEqual(result["row_count"], 1)
        self.assertEqual(result["warnings"], [])
        self.assertNotIn("rows", result)

    def test_bom_crlf_and_zero_volume(self):
        self.run_csv(("\ufeff" + HEADER + ROW.replace("1000", "0")).replace("\n", "\r\n"))

    def test_header_empty_missing_extra_and_blank_rows(self):
        for content in ("", HEADER, HEADER.lower() + ROW,
                        HEADER.replace("Volume", "Volume,Other") + ROW,
                        HEADER + ROW.rstrip().rsplit(",", 1)[0] + "\n",
                        HEADER + ROW.rstrip() + ",extra\n", HEADER + ROW + "\n"):
            with self.subTest(content=content):
                self.run_csv(content, 2)

    def test_dates_and_duplicates(self):
        for day in ("2024-1-02", "2024-02-30", "0000-01-01", "2024-01-02T00:00:00"):
            with self.subTest(day=day):
                self.run_csv(HEADER + ROW.replace("2024-01-02", day), 2)
        self.assertEqual(self.run_csv(HEADER + ROW + ROW, 2)["error"], "DUPLICATE_CODE_DATE")

    def test_numeric_and_range_errors(self):
        for index, value in ((2, "0"), (2, "-1"), (2, "nan"), (2, "inf"),
                             (2, "1e999"), (2, "1e-999"), (2, "1_00"),
                             (3, "99"), (4, "106"), (6, "-1"), (6, "NaN"),
                             (2, ""), (2, " 100")):
            with self.subTest(index=index, value=value):
                fields = ROW.strip().split(",")
                fields[index] = value
                self.run_csv(HEADER + ",".join(fields) + "\n", 2)

    def test_invalid_encoding_csv_and_field_limit(self):
        for content in (b"\xff", HEADER + '"unterminated',
                        HEADER + ROW.replace("FAKE1", "X" * 129),
                        HEADER + ROW.replace("FAKE1", "FAKE/1")):
            with self.subTest(content=content):
                self.run_csv(content, 2)

    def test_file_and_row_limits(self):
        with patch.object(diagnostic, "MAX_BYTES", 10):
            self.assertEqual(self.run_csv(HEADER + ROW, 2)["error"], "FILE_TOO_LARGE")
        with patch.object(diagnostic, "MAX_ROWS", 1):
            self.assertEqual(self.run_csv(HEADER + ROW + ROW, 2)["error"], "TOO_MANY_ROWS")

    def test_gap_is_only_heuristic_and_sorts_by_date(self):
        later = "FAKE1,2024-01-10,300,330,290,310,2000\n"
        result = self.run_csv(HEADER + later + ROW)
        self.assertEqual(result["warnings"], [{"classification": "HEURISTIC",
                         "reason": "LARGE_ADJACENT_OBSERVATION_PRICE_GAP", "count": 1}])
        separate = later.replace("FAKE1", "FAKE2")
        self.assertEqual(self.run_csv(HEADER + ROW + separate)["warnings"], [])

    def test_missing_file_directory_and_arguments_are_json(self):
        with tempfile.TemporaryDirectory() as directory:
            for args in ([], ["--unknown"], ["--csv", str(Path(directory) / "absent")],
                         ["--csv", directory]):
                out, err = io.StringIO(), io.StringIO()
                with redirect_stdout(out), redirect_stderr(err):
                    self.assertEqual(diagnostic.main(args), 2)
                result = json.loads(out.getvalue())
                self.assertFalse(result["forward_eligible"])
                self.assertEqual(err.getvalue(), "")
                self.assertNotIn(directory, out.getvalue())

    def test_module_cli(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "fabricated.csv"
            path.write_text(HEADER + ROW, encoding="utf-8")
            completed = subprocess.run(
                [sys.executable, "-B", "-m", "research.scanner.rss_diagnostic", "--csv", str(path)],
                capture_output=True, text=True, check=False)
            self.assertEqual(completed.returncode, 0)
            self.assertEqual(completed.stderr, "")
            self.assertFalse(json.loads(completed.stdout)["forward_eligible"])


if __name__ == "__main__":
    unittest.main()
