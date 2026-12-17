# Windows PowerShell 5.1. Local, read-only diagnostics of explicitly named sheets.
param(
    [string]$WorkbookName = 'Book1',
    [string[]]$WorksheetNames = @()
)

# Missing names are checked below instead of Mandatory (which can prompt).
$ErrorActionPreference = 'Stop'
$WarningPreference = 'SilentlyContinue'
$VerbosePreference = 'SilentlyContinue'
$DebugPreference = 'SilentlyContinue'
$ProgressPreference = 'SilentlyContinue'
$entries = New-Object 'System.Collections.Generic.List[object]'
$validCount = 0
$failedCount = 0
$totalRows = 0
$batchError = $null
$stage = 'INVALID_ARGUMENTS'

function Require($condition) {
    if (-not $condition) { throw 'REJECTED' }
}

function Assert-Keys($value, [string[]]$expected) {
    Require ($value -is [System.Management.Automation.PSCustomObject])
    $actual = @($value.PSObject.Properties | ForEach-Object { $_.Name })
    Require ($actual.Count -eq $expected.Count)
    foreach ($key in $actual) { Require ($expected -ccontains $key) }
}

function Read-ChildResult([string]$text, [int]$code) {
    Require ($code -eq 0 -or $code -eq 2)
    Require ($text.Length -gt 0 -and $text.Length -le 4096)
    Require ($text.TrimStart().StartsWith('{') -and $text.TrimEnd().EndsWith('}'))
    $value = ConvertFrom-Json -InputObject $text -ErrorAction Stop
    $common = @('diagnostic_only', 'forward_eligible', 'raw_basis_verified',
        'volume_basis_verified', 'reason', 'syntax_valid')
    if ($code -eq 0) {
        Assert-Keys $value ($common + @('row_count', 'warnings'))
    } else {
        Assert-Keys $value ($common + @('error'))
    }
    foreach ($key in @('diagnostic_only', 'forward_eligible', 'raw_basis_verified',
            'volume_basis_verified', 'syntax_valid')) {
        Require ($value.$key -is [bool])
    }
    Require ($value.diagnostic_only -and -not $value.forward_eligible)
    Require (-not $value.raw_basis_verified -and -not $value.volume_basis_verified)
    Require ($value.reason -is [string] -and $value.reason -ceq 'UNVERIFIED_ADJUSTMENT_BASIS')
    # Count lexical property tokens too: ConvertFrom-Json may collapse duplicate keys.
    $propertyCount = [regex]::Matches($text, '"(?:[^"\\]|\\.)*"\s*:').Count
    if ($code -eq 0) {
        Require ($value.syntax_valid)
        Require (($value.row_count -is [int] -or $value.row_count -is [long]) -and
            $value.row_count -ge 1 -and $value.row_count -le 70)
        Require ($value.warnings -is [array] -and $value.warnings.Count -le 1)
        Require ($propertyCount -eq (8 + 3 * $value.warnings.Count))
        $warnings = @()
        foreach ($warning in $value.warnings) {
            Assert-Keys $warning @('classification', 'reason', 'count')
            Require ($warning.classification -is [string] -and $warning.classification -ceq 'HEURISTIC')
            Require ($warning.reason -is [string] -and
                $warning.reason -ceq 'LARGE_ADJACENT_OBSERVATION_PRICE_GAP')
            Require (($warning.count -is [int] -or $warning.count -is [long]) -and
                $warning.count -ge 1 -and $warning.count -lt $value.row_count)
            $warnings += [ordered]@{
                classification = 'HEURISTIC'
                reason = 'LARGE_ADJACENT_OBSERVATION_PRICE_GAP'
                count = [int]$warning.count
            }
        }
        return [ordered]@{status = 'valid'; row_count = [int]$value.row_count; warnings = @($warnings)}
    }
    Require (-not $value.syntax_valid -and $propertyCount -eq 7)
    $allowed = @('INVALID_TARGET', 'EXCEL_UNAVAILABLE', 'TARGET_NOT_FOUND', 'INVALID_FORMULA',
        'INVALID_LAYOUT', 'PYTHON_UNAVAILABLE', 'DIAGNOSTIC_FAILED', 'PROBE_FAILED',
        'INVALID_HEADER', 'TOO_MANY_ROWS', 'INVALID_COLUMN_COUNT', 'INVALID_FIELD',
        'INVALID_CODE', 'INVALID_DATE', 'DUPLICATE_CODE_DATE', 'INVALID_NUMBER',
        'NONFINITE_NUMBER', 'NONPOSITIVE_OHLC', 'INVALID_OHLC_RANGE', 'NEGATIVE_VOLUME',
        'NO_DATA_ROWS', 'INVALID_CSV_OR_FIELD_TOO_LARGE', 'FILE_TOO_LARGE', 'INVALID_UTF8', 'STDIN_READ_ERROR')
    Require ($value.error -is [string] -and $allowed -ccontains $value.error)
    return [ordered]@{status = 'failed'; row_count = 0; error = [string]$value.error; warnings = @()}
}

try {
    # Conservative allowlists also exclude quotes, switches, paths, wildcards and controls.
    Require ($WorkbookName.Length -ge 1 -and $WorkbookName.Length -le 128)
    Require ($WorkbookName -cmatch '\A[\p{L}\p{Nd}_][\p{L}\p{M}\p{Nd}_. -]*\z')
    Require ($WorkbookName -ceq $WorkbookName.Trim())
    Require ($WorksheetNames.Count -ge 1 -and $WorksheetNames.Count -le 10)
    $seen = New-Object 'System.Collections.Generic.HashSet[string]' ([StringComparer]::OrdinalIgnoreCase)
    foreach ($name in $WorksheetNames) {
        Require ($null -ne $name -and $name.Length -ge 1 -and $name.Length -le 31)
        Require ($name -cmatch '\A[\p{L}\p{Nd}_][\p{L}\p{M}\p{Nd}_ -]*\z')
        Require ($name -ceq $name.Trim())
        Require ($seen.Add($name))
    }
    $stage = 'BATCH_FAILED'
    $probe = Join-Path $PSScriptRoot 'rss_excel_probe.ps1'
    $engine = Join-Path $PSHOME 'powershell.exe'
    foreach ($name in $WorksheetNames) {
        $childStage = 'PROBE_UNAVAILABLE'
        try {
            Require (Test-Path -LiteralPath $probe -PathType Leaf)
            Require (Test-Path -LiteralPath $engine -PathType Leaf)
            $childStage = 'CHILD_EXECUTION_FAILED'
            # Native executable + argument array, never a command string or expression.
            # Child exit cannot terminate this batch; no active-book fallback exists.
            $childArguments = @('-NoLogo', '-NoProfile', '-NonInteractive', '-File', $probe,
                '-WorkbookName', $WorkbookName, '-WorksheetName', $name)
            $LASTEXITCODE = -1
            $lines = @(& $engine @childArguments 2>&1)
            $nativeSucceeded = $?
            $code = $LASTEXITCODE
            # Windows PowerShell 5.1 may leave LASTEXITCODE unchanged in this invocation scope.
            # In that case, infer 0 vs nonzero ONLY from the native command's success flag;
            # the fixed child JSON must still pass the strict positive/negative schema checks.
            if ($code -eq -1) {
                if ($nativeSucceeded) { $code = 0 } else { $code = 2 }
            }
            $childStage = 'INVALID_CHILD_OUTPUT'
            Require ($lines.Count -ge 1 -and $lines.Count -le 128)
            foreach ($line in $lines) { Require ($line -is [string]) }
            $entry = Read-ChildResult ($lines -join "`n") $code
        } catch {
            $entry = [ordered]@{status = 'failed'; row_count = 0; error = $childStage; warnings = @()}
        }
        # Only reconstructed diagnostics enter the output; never forward raw child text.
        $entry['sheet_name'] = $name
        [void]$entries.Add($entry)
        if ($entry.status -ceq 'valid') {
            $validCount++
            $totalRows += $entry.row_count
        } else { $failedCount++ }
    }
} catch {
    $batchError = $stage
}

$ok = ($null -eq $batchError -and $failedCount -eq 0 -and $validCount -gt 0)
$result = [ordered]@{
    diagnostic_only = $true; forward_eligible = $false
    raw_basis_verified = $false; volume_basis_verified = $false
    reason = 'UNVERIFIED_ADJUSTMENT_BASIS'; syntax_valid = [bool]$ok
    valid_count = $validCount; failed_count = $failedCount
    total_bar_rows = $totalRows; sheets = @($entries.ToArray())
}
if ($null -ne $batchError) { $result['error'] = $batchError }
ConvertTo-Json -InputObject $result -Depth 6 -Compress
if ($ok) { exit 0 }
exit 2