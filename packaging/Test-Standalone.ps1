param([Parameter(Mandatory=$true)][string]$Exe)
$ErrorActionPreference = 'Stop'
$exePath = (Resolve-Path -LiteralPath $Exe).Path
$exeBytes = [System.IO.File]::ReadAllBytes($exePath)
$pe = [BitConverter]::ToInt32($exeBytes, 0x3c)
if ([BitConverter]::ToUInt32($exeBytes, $pe) -ne 0x4550 -or
    [BitConverter]::ToUInt16($exeBytes, ($pe+4)) -ne 0x8664 -or
    [BitConverter]::ToUInt16($exeBytes, ($pe+24+68)) -ne 2) {
    throw 'Expected a Windows x64 GUI executable.'
}
$report = Join-Path ([IO.Path]::GetTempPath()) ('sentry-smoke-' + [guid]::NewGuid().ToString('N') + '.json')
$oldPath = $env:PATH
$p = $null
try {
    # Hide the build interpreter and Codex from PATH. The app's smoke route
    # opens its real Tk dashboard against a disposable empty profile store.
    $env:PATH = "$env:SystemRoot\System32;$env:SystemRoot"
    $p = Start-Process -FilePath $exePath -ArgumentList @('--windows-smoke-report', ('"{0}"' -f $report)) -PassThru
    if (-not $p.WaitForExit(45000)) {
        & "$env:SystemRoot\System32\taskkill.exe" /T /F /PID $p.Id | Out-Null
        throw 'SENTRY did not exit from the packaged GUI check within 45 seconds.'
    }
    if ($p.ExitCode -ne 0 -or -not (Test-Path -LiteralPath $report)) {
        throw "SENTRY did not finish the packaged GUI check (exit $($p.ExitCode))."
    }
    $info = Get-Content -LiteralPath $report -Raw | ConvertFrom-Json
    $info | ConvertTo-Json -Compress
    foreach ($key in @('frozen', 'using_exe', 'visible', 'app_id_set', 'ico_loaded', 'native_window_icon', 'toolbar_assets')) {
        if ($info.$key -ne $true) { throw "Failed standalone check: $key" }
    }
    if ($info.window -ne 'SENTRY' -or -not $info.tk) { throw 'SENTRY or Tk did not initialize.' }
} finally {
    $env:PATH = $oldPath
    if (Test-Path -LiteralPath $report) { Remove-Item -LiteralPath $report -Force }
}
