param([switch]$Setup, [switch]$Check, [switch]$InstallOnly, [switch]$UseEnvironmentProxy, [string]$UserData = (Join-Path $env:LOCALAPPDATA 'Jarvis\Voice'))
$ErrorActionPreference = 'Stop'
$codeRoot = Split-Path $PSScriptRoot -Parent
$profileRoot = [IO.Path]::GetFullPath($UserData)
if ($profileRoot.StartsWith('\\')) { throw 'Local user profile required.' }
if ($profileRoot.TrimEnd('\') -eq $codeRoot.TrimEnd('\')) { throw 'Separate user profile required; legacy installation preserved.' }
$env:JARVIS_VOICE_HOME = $profileRoot
$env:UV_PYTHON_INSTALL_DIR = Join-Path $profileRoot 'runtime\python'
$env:UV_CACHE_DIR = Join-Path $profileRoot 'runtime\uv-cache'
$env:UV_PYTHON_NO_REGISTRY = '1'
$env:UV_PYTHON_BIN_DIR = Join-Path $profileRoot 'runtime\bin'
$env:UV_HTTP_TIMEOUT = '1800'  # Public CPU wheels are large; no effect on paid API timeouts.
if (-not $UseEnvironmentProxy) {
    # This child process only. Does not change Windows or the parent's proxy settings.
    foreach ($proxyName in @('HTTP_PROXY','HTTPS_PROXY','ALL_PROXY','http_proxy','https_proxy','all_proxy')) {
        [Environment]::SetEnvironmentVariable($proxyName, $null, 'Process')
    }
    $env:NO_PROXY = '*'
    $env:no_proxy = '*'
}
$pythonExe = Join-Path $profileRoot 'runtime\venv\Scripts\python.exe'
$bootstrapRoot = Join-Path $profileRoot 'runtime\bootstrap'
if (-not $Check) { New-Item -ItemType Directory -Force -Path $bootstrapRoot | Out-Null }
$logPath = Join-Path $bootstrapRoot ('install-' + [guid]::NewGuid().ToString('N') + '.log')
function Invoke-SetupCommand([string]$Executable, [string[]]$Arguments) {
    # Windows PowerShell wraps ordinary native progress on stderr as ErrorRecord.
    $ErrorActionPreference = 'Continue'
    & $Executable @Arguments 2>&1 | Out-File -LiteralPath $logPath -Append -Encoding utf8
    if ($LASTEXITCODE -ne 0) { throw ('Dependency setup failed (exit ' + $LASTEXITCODE + '); see retained log.') }
}
try {
    if (-not (Test-Path -LiteralPath $pythonExe)) {
        if ($Check) { Write-Output 'Runtime not installed; read-only check stopped.'; exit 2 }
        $manifest = Get-Content -LiteralPath (Join-Path $PSScriptRoot 'voice-bootstrap.json') -Raw | ConvertFrom-Json
        $uvExe = Join-Path $bootstrapRoot 'uv.exe'
        if (-not (Test-Path -LiteralPath $uvExe)) {
            $archive = Join-Path $bootstrapRoot ('uv-wheel-' + $manifest.uv_version + '.zip')
            if (-not (Test-Path -LiteralPath $archive)) {
                $partial = $archive + '.' + [guid]::NewGuid().ToString('N') + '.partial'
                Add-Type -AssemblyName System.Net.Http
                $handler = New-Object System.Net.Http.HttpClientHandler
                $handler.UseProxy = $false
                $client = New-Object System.Net.Http.HttpClient($handler)
                $client.Timeout = [TimeSpan]::FromSeconds(60)
                try { [IO.File]::WriteAllBytes($partial, $client.GetByteArrayAsync($manifest.wheel_url).GetAwaiter().GetResult()) }
                finally { $client.Dispose(); $handler.Dispose() }
                if ((Get-FileHash -LiteralPath $partial -Algorithm SHA256).Hash.ToLowerInvariant() -ne $manifest.wheel_sha256) { throw 'UV wheel hash mismatch; file preserved.' }
                Move-Item -LiteralPath $partial -Destination $archive
            }
            if ((Get-FileHash -LiteralPath $archive -Algorithm SHA256).Hash.ToLowerInvariant() -ne $manifest.wheel_sha256) { throw 'UV wheel hash mismatch; file preserved.' }
            Expand-Archive -LiteralPath $archive -DestinationPath (Join-Path $bootstrapRoot 'uv-wheel') -Force
            Copy-Item -LiteralPath (Join-Path $bootstrapRoot ('uv-wheel\uv-' + $manifest.uv_version + '.data\scripts\uv.exe')) -Destination $uvExe
        }
        Invoke-SetupCommand $uvExe @('python','install',$manifest.python,'--no-progress')
        Invoke-SetupCommand $uvExe @('venv','--managed-python','--seed','--python',$manifest.python,(Join-Path $profileRoot 'runtime\venv'))
    }
    if (-not $Check) {
        $uvExe = Join-Path $bootstrapRoot 'uv.exe'
        # Install only when the requirements fingerprint changes; an interrupted install is resumed.
        $requirements = Join-Path $codeRoot 'requirements-voice-realtime.txt'
        $transport = Join-Path $codeRoot 'requirements-voice-cloud.txt'
        $expected = (Get-FileHash -LiteralPath $requirements).Hash + (Get-FileHash -LiteralPath $transport).Hash + (Get-FileHash -LiteralPath $PSCommandPath).Hash
        $marker = Join-Path $bootstrapRoot 'requirements.sha256'
        if (-not (Test-Path -LiteralPath $marker) -or (Get-Content -LiteralPath $marker -Raw) -ne $expected) {
            Write-Output 'Preparing isolated CPU voice environment. First download may take several minutes.'
            Invoke-SetupCommand $uvExe @('pip','install','--python',$pythonExe,'-r',$requirements)
            Set-Content -LiteralPath $marker -Value $expected -NoNewline
        }
    }
    if (-not $Check) {
        Invoke-SetupCommand $pythonExe @((Join-Path $codeRoot 'tools\setup_voice_initiative.py'))
        Invoke-SetupCommand $pythonExe @((Join-Path $codeRoot 'tools\setup_voice_wake.py'))
    }
    if ($InstallOnly) { Write-Output 'Isolated voice runtime ready; no microphone or API used.'; exit 0 }
    $entryArguments = @()
    if ($Setup) { $entryArguments += '--setup' }
    if ($Check) { $entryArguments += '--check' }
    & $pythonExe (Join-Path $codeRoot 'launch_jarvis_voice_cloud.py') --user-data $profileRoot @entryArguments
    exit $LASTEXITCODE
} catch {
    Write-Output ('Jarvis setup did not complete: ' + $_.Exception.Message)
    Write-Output ('Log retained at: ' + $logPath)
    if (-not $Check -and -not $InstallOnly) { Read-Host 'Press Enter to close' | Out-Null }
    exit 1
}
