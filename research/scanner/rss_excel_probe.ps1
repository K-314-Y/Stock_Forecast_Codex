# Windows PowerShell 5.1. Read-only, local research diagnostic; no production use.
param($WorkbookName = 'Book1', $WorksheetName = 'Sheet1')

$ErrorActionPreference = 'Stop'
$WarningPreference = 'SilentlyContinue'
$VerbosePreference = 'SilentlyContinue'
$DebugPreference = 'SilentlyContinue'
$ProgressPreference = 'SilentlyContinue'
$stage = 'PROBE_FAILED'
$refs = New-Object 'System.Collections.Generic.List[object]'
$process = $null
$result = $null
$exitCode = 2
$invariant = [Globalization.CultureInfo]::InvariantCulture

function Track($value) {
    [void]$refs.Add($value)
    return $value
}
function Require($condition) {
    if (-not $condition) { throw 'REJECTED' }
}
function Empty($value) {
    return ($null -eq $value -or ($value -is [string] -and $value.Length -eq 0))
}
function Numeric($value) {
    Require ($value -is [double] -or $value -is [int] -or $value -is [decimal])
    $number = [double]$value
    Require (-not [double]::IsNaN($number) -and -not [double]::IsInfinity($number))
    return $number.ToString('R', $invariant)
}
function Failure($code) {
    return [ordered]@{
        diagnostic_only = $true; forward_eligible = $false
        raw_basis_verified = $false; volume_basis_verified = $false
        reason = 'UNVERIFIED_ADJUSTMENT_BASIS'; syntax_valid = $false; error = $code
    }
}

try {
    $stage = 'INVALID_TARGET'
    Require ($WorkbookName -is [string] -and $WorksheetName -is [string])
    Require ($WorkbookName.Length -gt 0 -and $WorksheetName.Length -gt 0)
    $stage = 'EXCEL_UNAVAILABLE'
    $excel = [Runtime.InteropServices.Marshal]::GetActiveObject('Excel.Application')
    $stage = 'TARGET_NOT_FOUND'
    $books = $excel.Workbooks
    $book = $books.Item($WorkbookName)
    Require ($book.Name -ceq $WorkbookName)
    $sheets = $book.Worksheets
    $sheet = $sheets.Item($WorksheetName)
    Require ($sheet.Name -ceq $WorksheetName)

    $stage = 'INVALID_FORMULA'
    $a1 = $sheet.Range('A1')
    $formula = $a1.Formula
    # Only this daily five-observation request is permitted. Never set Formula.
    Require ($formula -is [string])
    $match = [regex]::Match($formula, '^=?RssChartPast\(\$A\$2:\$J\$2,"([0-9]{4,5})\.T","D",([0-9]{8}),([1-9][0-9]?)\)$')
    Require $match.Success
    $ticker = $match.Groups[1].Value
    $requestedRows = [int]$match.Groups[3].Value
    Require ($requestedRows -ge 1 -and $requestedRows -le 70)
    $requestedDate = [datetime]::MinValue
    Require ([datetime]::TryParseExact($match.Groups[2].Value, 'yyyyMMdd', $invariant, [Globalization.DateTimeStyles]::None, [ref]$requestedDate))

    $stage = 'INVALID_LAYOUT'
    $used = $sheet.UsedRange
    $usedRows = $used.Rows
    $usedColumns = $used.Columns
    Require ($used.Row -eq 1 -and $used.Column -eq 1)
    Require ($usedRows.Count -eq ($requestedRows + 3) -and $usedColumns.Count -eq 10)
    $range = $sheet.Range(('A1:J' + $usedRows.Count))
    $values = $range.Value2
    # Exact Japanese RSS header profile; unknown profiles fail closed.
    $headers = @('銘柄名称', '市場名称', '足種', '日付', '時刻', '始値', '高値', '安値', '終値', '出来高')
    for ($col = 1; $col -le 10; $col++) {
        Require ($values[2, $col] -is [string] -and $values[2, $col] -ceq $headers[$col - 1])
        if ($col -gt 1) { Require (Empty $values[1, $col]) }
    }
    Require ($values[3, 3] -ceq 'D')
    Require ($values[3, 2] -is [string] -and $values[3, 2].Length -gt 0)
    $company = $values[3, 1]
    $market = $values[3, 2]
    Require ($company -is [string] -and $company.Length -gt 0)
    Require ($market -is [string] -and $market.Length -gt 0)
    $csv = New-Object Text.StringBuilder
    [void]$csv.AppendLine('Code,Date,Open,High,Low,Close,Volume')
    $count = 0
    $ended = $false
    for ($row = 3; $row -le $usedRows.Count; $row++) {
        $terminator = $true
        for ($col = 1; $col -le 10; $col++) { if ($values[$row, $col] -cne '--------') { $terminator = $false; break } }
        if ($terminator) { Require ($row -eq $usedRows.Count); $ended = $true; continue }
        $blank = $true
        for ($col = 1; $col -le 10; $col++) {
            if (-not (Empty $values[$row, $col])) { $blank = $false }
        }
        if ($blank) { $ended = $true; continue }
        Require (-not $ended)
        Require ((Empty $values[$row, 1]) -or $values[$row, 1] -ceq $company)
        Require ((Empty $values[$row, 2]) -or $values[$row, 2] -ceq $market)
        Require ((Empty $values[$row, 3]) -or $values[$row, 3] -ceq 'D')
        Require (Empty $values[$row, 5])
        $day = $values[$row, 4]
        Require ($day -is [string] -and $day -cmatch '^[0-9]{4}/[0-9]{2}/[0-9]{2}$')
        $parsedDay = [datetime]::MinValue
        Require ([datetime]::TryParseExact($day, 'yyyy/MM/dd', $invariant, [Globalization.DateTimeStyles]::None, [ref]$parsedDay))
        $fields = @($ticker, $parsedDay.ToString('yyyy-MM-dd', $invariant))
        for ($col = 6; $col -le 10; $col++) { $fields += (Numeric $values[$row, $col]) }
        [void]$csv.AppendLine(($fields -join ','))
        $count++
    }
    Require ($count -eq $requestedRows)

    $stage = 'PYTHON_UNAVAILABLE'
    $python = Get-Command python.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($null -eq $python) { $python = Get-Command python3 -CommandType Application -ErrorAction Stop | Select-Object -First 1 }
    $diagnostic = Join-Path $PSScriptRoot 'rss_diagnostic.py'
    Require (Test-Path -LiteralPath $diagnostic -PathType Leaf)
    $stage = 'DIAGNOSTIC_FAILED'
    $utf8 = New-Object Text.UTF8Encoding($false, $true)
    $start = New-Object Diagnostics.ProcessStartInfo
    $start.FileName = $python.Source
    $start.Arguments = '-B "' + $diagnostic + '" --stdin'
    $start.UseShellExecute = $false
    $start.CreateNoWindow = $true
    $start.RedirectStandardInput = $true
    $start.RedirectStandardOutput = $true
    $start.RedirectStandardError = $true
    $start.StandardOutputEncoding = $utf8
    $start.StandardErrorEncoding = $utf8
    $start.EnvironmentVariables['PYTHONDONTWRITEBYTECODE'] = '1'
    $process = New-Object Diagnostics.Process
    $process.StartInfo = $start
    Require ($process.Start())
    # UTF-8 anonymous stdin pipe; CSV exists only in process memory.
    $stdoutTask = $process.StandardOutput.ReadToEndAsync()
    $stderrTask = $process.StandardError.ReadToEndAsync()
    $payload = $utf8.GetBytes($csv.ToString())
    $process.StandardInput.BaseStream.Write($payload, 0, $payload.Length)
    $process.StandardInput.Close()
    Require ($process.WaitForExit(30000))
    $output = $stdoutTask.GetAwaiter().GetResult()
    $errors = $stderrTask.GetAwaiter().GetResult()
    Require ($errors.Length -eq 0 -and $output.Length -le 4096)
    $json = ConvertFrom-Json -InputObject $output
    Require ($json.diagnostic_only -ceq $true -and $json.forward_eligible -ceq $false)
    Require ($json.raw_basis_verified -ceq $false -and $json.volume_basis_verified -ceq $false)
    Require ($json.reason -ceq 'UNVERIFIED_ADJUSTMENT_BASIS')
    # Rebuild aggregate output from a fixed vocabulary; never relay arbitrary text.
    if ($process.ExitCode -eq 0) {
        Require ($json.syntax_valid -ceq $true -and $json.row_count -eq $count)
        $warnings = @()
        foreach ($warning in $json.warnings) {
            Require ($warning.classification -ceq 'HEURISTIC')
            Require ($warning.reason -ceq 'LARGE_ADJACENT_OBSERVATION_PRICE_GAP')
            Require ($warning.count -is [int] -and $warning.count -ge 1 -and $warning.count -lt $count)
            $warnings += @{classification = 'HEURISTIC'; reason = 'LARGE_ADJACENT_OBSERVATION_PRICE_GAP'; count = [int]$warning.count}
        }
        Require ($warnings.Count -le 1)
        $result = [ordered]@{
            diagnostic_only = $true; forward_eligible = $false
            raw_basis_verified = $false; volume_basis_verified = $false
            reason = 'UNVERIFIED_ADJUSTMENT_BASIS'; syntax_valid = $true
            row_count = $count; warnings = @($warnings)
        }
        $exitCode = 0
    } else {
        Require ($process.ExitCode -eq 2 -and $json.syntax_valid -ceq $false)
        $allowed = @('INVALID_HEADER', 'TOO_MANY_ROWS', 'INVALID_COLUMN_COUNT', 'INVALID_FIELD',
            'INVALID_CODE', 'INVALID_DATE', 'DUPLICATE_CODE_DATE', 'INVALID_NUMBER',
            'NONFINITE_NUMBER', 'NONPOSITIVE_OHLC', 'INVALID_OHLC_RANGE', 'NEGATIVE_VOLUME',
            'NO_DATA_ROWS', 'INVALID_CSV_OR_FIELD_TOO_LARGE', 'FILE_TOO_LARGE', 'INVALID_UTF8', 'STDIN_READ_ERROR')
        Require ($json.error -is [string] -and $allowed -ccontains $json.error)
        $result = Failure $json.error
    }
} catch {
    $result = Failure $stage
} finally {
    if ($null -ne $process) {
        try { if (-not $process.HasExited) { $process.Kill() } } catch { }
        try { $process.Dispose() } catch { }
    }
    for ($index = $refs.Count - 1; $index -ge 0; $index--) {
        try { [void][Runtime.InteropServices.Marshal]::ReleaseComObject($refs[$index]) } catch { }
    }
}
ConvertTo-Json -InputObject $result -Depth 5 -Compress
exit $exitCode
