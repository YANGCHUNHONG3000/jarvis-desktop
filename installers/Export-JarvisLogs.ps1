param([string]$UserData = '', [string]$Output = '')
$ErrorActionPreference = 'Stop'
$codeRoot = Split-Path $PSScriptRoot -Parent
if (-not $UserData) {
    if ($env:JARVIS_VOICE_HOME) { $UserData = $env:JARVIS_VOICE_HOME }
    elseif (Test-Path -LiteralPath (Join-Path $codeRoot 'data\agent_service\voice-cloud-permission.json')) { $UserData = $codeRoot }
    else { $UserData = Join-Path $env:LOCALAPPDATA 'Jarvis\Voice' }
}
$profileRoot = [IO.Path]::GetFullPath($UserData)
if ($profileRoot.StartsWith('\\')) { throw 'Local profile required.' }
if (-not $Output) {
    $Output = Join-Path ([Environment]::GetFolderPath('Desktop')) ('Jarvis-Diagnostics-' + [DateTime]::UtcNow.ToString('yyyyMMdd-HHmmss') + '-' + [guid]::NewGuid().ToString('N').Substring(0,8) + '.zip')
}
$outputFile = [IO.Path]::GetFullPath($Output)
if ($outputFile.StartsWith('\\')) { throw 'Choose a local destination.' }
if (Test-Path -LiteralPath $outputFile) { throw 'Destination exists; nothing overwritten.' }
$pythonExe = Join-Path $profileRoot 'runtime\venv\Scripts\python.exe'
if (Test-Path -LiteralPath $pythonExe) {
    Push-Location $codeRoot
    try {
        & $pythonExe -m agent_service.voice_diagnostics --user-data $profileRoot --output $outputFile
        if ($LASTEXITCODE -eq 0) { Write-Output ('Share this ZIP with reproduction steps: ' + $outputFile); exit 0 }
        if (Test-Path -LiteralPath $outputFile) { throw 'Export did not complete. File retained; use a new destination.' }
    } finally { Pop-Location }
}
# No Python/install/network/API is needed for this bootstrap-only fallback.
$summary = [ordered]@{schema=1; bootstrap_only=$true; created_utc=[DateTime]::UtcNow.ToString('o'); python_runtime_present=(Test-Path -LiteralPath $pythonExe); private_data_excluded=$true; install_logs=@(); skipped=0}
$packageManifest = Join-Path $codeRoot 'bundle-manifest.json'
if (Test-Path -LiteralPath $packageManifest) {
    $manifestHasher = [Security.Cryptography.SHA256]::Create()
    try { $summary['package_manifest_sha256'] = ([BitConverter]::ToString($manifestHasher.ComputeHash([IO.File]::ReadAllBytes($packageManifest)))).Replace('-','').ToLowerInvariant() }
    finally { $manifestHasher.Dispose() }
}
$bootstrapRoot = Join-Path $profileRoot 'runtime\bootstrap'
$safeBootstrap = Test-Path -LiteralPath $bootstrapRoot
foreach ($directoryToCheck in @($profileRoot,(Join-Path $profileRoot 'runtime'),$bootstrapRoot)) {
    if ((Test-Path -LiteralPath $directoryToCheck) -and ((Get-Item -LiteralPath $directoryToCheck).Attributes -band [IO.FileAttributes]::ReparsePoint)) { $safeBootstrap=$false }
}
if ($safeBootstrap) {
    $logItems = Get-ChildItem -LiteralPath $bootstrapRoot -Filter 'install-*.log' -File | Sort-Object LastWriteTimeUtc -Descending | Select-Object -First 20
    foreach ($logItem in $logItems) {
        if (($logItem.Attributes -band [IO.FileAttributes]::ReparsePoint) -or $logItem.Length -gt 8388608) { $summary.skipped++; continue }
        $body = Get-Content -LiteralPath $logItem.FullName -Raw
        if ($null -eq $body) { $body = '' }
        $summary.install_logs += [ordered]@{modified_utc=$logItem.LastWriteTimeUtc.ToString('o'); bytes=$logItem.Length;
            network_error=($body -match 'timed? out|connection|network|certificate|proxy');
            dependency_error=($body -match 'No matching distribution|ModuleNotFoundError|ResolutionImpossible|failed to build');
            permission_error=($body -match 'access.*denied|PermissionError');
            hash_error=($body -match 'hash mismatch'); disk_full=($body -match 'disk.*full|No space left')}
    }
}
Add-Type -AssemblyName System.IO.Compression
$stream = [IO.File]::Open($outputFile,[IO.FileMode]::CreateNew,[IO.FileAccess]::Write,[IO.FileShare]::None)
try {
    $archive = New-Object IO.Compression.ZipArchive($stream,[IO.Compression.ZipArchiveMode]::Create,$true)
    try {
        $entry = $archive.CreateEntry('summary.json'); $entryStream = $entry.Open()
        $writer = New-Object IO.StreamWriter($entryStream,(New-Object Text.UTF8Encoding($false)))
        try { $writer.Write(($summary | ConvertTo-Json -Depth 5)) } finally { $writer.Dispose() }
        $entry = $archive.CreateEntry('README.txt'); $entryStream = $entry.Open()
        $writer = New-Object IO.StreamWriter($entryStream,(New-Object Text.UTF8Encoding($false)))
        try { $writer.Write('Bootstrap-only diagnostics: Python was unavailable. No keys, raw logs, conversations, recordings or screenshots are included. Add reproduction steps and share this ZIP manually.') } finally { $writer.Dispose() }
    } finally { $archive.Dispose() }
} finally { $stream.Dispose() }
Write-Output ('Bootstrap diagnostics exported. Share this ZIP with reproduction steps: ' + $outputFile)
