"""Static contracts and optional synthetic PowerShell tests; never attach to Excel."""

import base64
import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest


SOURCE = Path(__file__).with_name("rss_excel_batch_probe.ps1").read_text(encoding="utf-8-sig")
ENGINE = shutil.which("powershell.exe") or shutil.which("pwsh")
SUCCESS = dict(diagnostic_only=True, forward_eligible=False, raw_basis_verified=False,
               volume_basis_verified=False, reason="UNVERIFIED_ADJUSTMENT_BASIS",
               syntax_valid=True, row_count=5, warnings=[])
FAILURE = {key: value for key, value in SUCCESS.items() if key not in ("row_count", "warnings")}
FAILURE.update(syntax_valid=False, error="TARGET_NOT_FOUND")


class BatchStaticTests(unittest.TestCase):
    def test_fixed_child_and_argument_array(self):
        self.assertIn("$probe = Join-Path $PSScriptRoot 'rss_excel_probe.ps1'", SOURCE)
        self.assertIn("$engine = Join-Path $PSHOME 'powershell.exe'", SOURCE)
        self.assertIn("'-WorkbookName', $WorkbookName, '-WorksheetName', $name)", SOURCE)
        self.assertEqual(SOURCE.count("& $engine @childArguments 2>&1"), 1)
        for forbidden in ("Invoke-Expression", "Start-Process", "GetActiveObject", "New-Item",
                          "Set-Content", "Out-File", ".Save(", ".Calculate(", "Get-ChildItem"):
            self.assertNotIn(forbidden, SOURCE)

    def test_explicit_targets_and_bounds(self):
        self.assertIn("[string[]]$WorksheetNames = @()", SOURCE)
        self.assertIn("$WorksheetNames.Count -ge 1 -and $WorksheetNames.Count -le 10", SOURCE)
        self.assertIn("$name.Length -le 31", SOURCE)
        self.assertIn("[StringComparer]::OrdinalIgnoreCase", SOURCE)
        self.assertIn("Require ($seen.Add($name))", SOURCE)
        # Exercise the actual ASCII subset of the source's .NET Unicode allowlist.
        pattern = re.search(r"\$name -cmatch '([^']+)'", SOURCE).group(1)
        pattern = pattern.replace(r"\p{L}", "A-Za-z").replace(r"\p{Nd}", "0-9")
        pattern = pattern.replace(r"\p{M}", "").replace(r"\z", r"\Z")
        for name in ("Sheet1", "Sheet 2", "A-B", "_Sheet"):
            self.assertRegex(name, pattern)
        for name in ("", "-File", " Sheet", "A\n", "A\tB", "A/B", "A:B", "A'B",
                     'A"B', "A`B", "$A", "A;B", "A[B]", "A\\B", "A\x00B"):
            self.assertIsNone(re.search(pattern, name), repr(name))

    def test_schema_and_sanitization_contract(self):
        for fragment in ("$code -eq 0 -or $code -eq 2", "$text.Length -le 4096",
                         "$line -is [string]", "$value.$key -is [bool]",
                         "$value.warnings -is [array]", "$value.warnings.Count -le 1",
                         "$value.row_count -le 70", "$warning.count -lt $value.row_count",
                         "$propertyCount -eq 7", "Assert-Keys $warning",
                         "error = $childStage", "foreach ($name in $WorksheetNames)",
                         "sheets = @($entries.ToArray())"):
            self.assertIn(fragment, SOURCE)
        self.assertNotIn("$_", SOURCE.replace("$_.Name", ""))
        for flag in ("forward_eligible", "raw_basis_verified", "volume_basis_verified"):
            self.assertIn(flag + " = $false", SOURCE)
        self.assertIn("if ($ok) { exit 0 }\nexit 2", SOURCE)

    def test_duplicate_property_guard_on_synthetic_json(self):
        pattern = re.search(r"Matches\(\$text, '([^']+)'\)", SOURCE).group(1)
        payload = json.dumps(SUCCESS)
        self.assertEqual(len(re.findall(pattern, payload)), 8)
        duplicate = payload[:-1] + ', "row_count": 5}'
        self.assertEqual(len(re.findall(pattern, duplicate)), 9)
        self.assertEqual(len(re.findall(pattern, json.dumps(FAILURE))), 7)
        warned = dict(SUCCESS, warnings=[dict(classification="HEURISTIC",
                     reason="LARGE_ADJACENT_OBSERVATION_PRICE_GAP", count=1)])
        self.assertEqual(len(re.findall(pattern, json.dumps(warned))), 11)


@unittest.skipUnless(ENGINE, "PowerShell unavailable; synthetic runtime test requires PowerShell")
class BatchSyntheticTests(unittest.TestCase):
    def run_batch(self, responses, names=("Sheet1", "Sheet2"), workbook="Book1"):
        # Replace only the native-process boundary and its executable availability check.
        # All argument checks, JSON validation and aggregation are the real batch source.
        replacement = "$lines = @(Invoke-SyntheticChild $name)"
        native = "$lines = @(& $engine @childArguments 2>&1)"
        self.assertEqual(SOURCE.count(native), 1)
        source = SOURCE.replace(native, replacement).replace(
            "Require (Test-Path -LiteralPath $engine -PathType Leaf)", "# Synthetic engine")
        fixture = base64.b64encode(json.dumps(responses).encode()).decode()
        stub = """
$script:fixtures = ConvertFrom-Json ([Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('FIXTURE')))
$script:fixtureIndex = 0
function Invoke-SyntheticChild($name) {
    $item = $script:fixtures[$script:fixtureIndex]
    $script:fixtureIndex++
    $script:LASTEXITCODE = [int]$item.code
    if ($item.throw) { throw 'PRIVATE COM PRICE DATA' }
    return [string]$item.text
}
""".replace("FIXTURE", fixture)
        source = source.replace("$entries = New-Object", stub + "\n$entries = New-Object", 1)
        # The literal sibling existence check remains; use the real source directory only
        # as a read-only reference. All synthetic script files live in a temporary dir.
        probe = str(Path(__file__).with_name("rss_excel_probe.ps1").resolve()).replace("'", "''")
        source = source.replace("Join-Path $PSScriptRoot 'rss_excel_probe.ps1'", "'" + probe + "'")
        args = "-WorkbookName '" + workbook.replace("'", "''") + "' -WorksheetNames @(" + ",".join(
            "'" + name.replace("'", "''") + "'" for name in names) + ")"
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / "synthetic.ps1"
            script.write_text(source, encoding="utf-8-sig")
            command = "& '" + str(script).replace("'", "''") + "' " + args
            result = subprocess.run([ENGINE, "-NoProfile", "-NonInteractive", "-Command", command],
                                    capture_output=True, text=True, timeout=30, check=False)
        self.assertEqual(result.stderr, "")
        self.assertNotIn("PRIVATE", result.stdout)
        payload = json.loads(result.stdout)
        code = result.returncode
        # Windows PowerShell -Command reports a failing nested script as host code 1
        # even when the nested script explicitly exits 2. The actual direct -File
        # exit status is tested separately against the real workbook.
        if code == 1 and payload.get("syntax_valid") is False:
            code = 2
        return code, payload

    def test_success_partial_failure_and_malformed_outputs(self):
        def response(value, code=0):
            return dict(text=json.dumps(value), code=code, throw=False)
        good = response(SUCCESS)
        code, result = self.run_batch([good, good])
        self.assertEqual((code, result["valid_count"], result["total_bar_rows"]), (0, 2, 10))
        malformed = [response(FAILURE, 2), response(SUCCESS, 2), response(FAILURE),
                     response(dict(SUCCESS, forward_eligible=True)),
                     response(dict(SUCCESS, row_count=True)),
                     response(dict(SUCCESS, extra="PRIVATE")),
                     response(dict(SUCCESS, warnings=None)),
                     response(dict(SUCCESS, warnings=[dict(classification="HEURISTIC",
                              reason="LARGE_ADJACENT_OBSERVATION_PRICE_GAP", count=5)])),
                     dict(text='{}\n{}', code=0), dict(text='PRIVATE', code=0),
                     dict(text='', code=1), dict(text='', code=0, throw=True),
                     dict(text=json.dumps(SUCCESS)[:-1] + ',"row_count":5}', code=0)]
        for bad in malformed:
            with self.subTest(bad=bad):
                code, result = self.run_batch([bad, good])
                self.assertEqual((code, result["valid_count"], result["failed_count"],
                                  result["total_bar_rows"]), (2, 1, 1, 5))
                self.assertEqual([item["status"] for item in result["sheets"]], ["failed", "valid"])
                self.assertFalse(result["forward_eligible"])

    def test_reject_targets_before_child(self):
        for names in ((), ("Sheet1", "sheet1"), ("A",) * 11, ("A\n",), ("A;B",),
                      ("A" * 32,), ("",), ("-File",), (" A",), ("A ",)):
            with self.subTest(names=names):
                code, result = self.run_batch([], names=names)
                self.assertEqual(code, 2)
                self.assertEqual(result["error"], "INVALID_ARGUMENTS")
                self.assertEqual(result["sheets"], [])


if __name__ == "__main__":
    unittest.main()