$ErrorActionPreference = 'Stop'
$AgentRepo = Split-Path -Parent $PSScriptRoot
$AgentRuntime = Join-Path $AgentRepo 'deerflow/runtime'
$AgentPinnedSha = '0efd95568d85afe304e7efb960941e5831fde503'

function Assert-NativeSuccess([string]$Operation) {
    if ($LASTEXITCODE -ne 0) { throw "$Operation failed (exit $LASTEXITCODE)" }
}

function Initialize-AgentEnvironment {
    $env:DEER_FLOW_CONFIG_PATH = Join-Path $AgentRuntime 'config.yaml'
    $env:DEER_FLOW_HOME = Join-Path $AgentRuntime 'home'
    $env:RENT_AGENT_STORAGE_PATH = Join-Path $AgentRuntime 'rental.db'
    $env:RENT_AGENT_DATA_DIR = Join-Path $AgentRuntime 'data'
    $env:DEER_FLOW_DATE_TIMEZONE = 'Asia/Shanghai'
    $env:PYTHONIOENCODING = 'utf-8'
    $env:NO_PROXY = '127.0.0.1,localhost,::1'
    if (-not $env:RENT_AGENT_MODEL) { $env:RENT_AGENT_MODEL = 'deepseek-flash' }
    # This launch profile binds loopback only and uses the official local development identity.
    $env:DEER_FLOW_AUTH_DISABLED = '1'
}

function Get-OwnedProcess($Record) {
    $process = Get-CimInstance Win32_Process -Filter "ProcessId=$($Record.pid)" -ErrorAction SilentlyContinue
    if ($process -and $process.CreationDate.ToUniversalTime().Ticks -eq [long]$Record.created_ticks -and
        $process.CommandLine -and $process.CommandLine.Contains($Record.marker)) { return $process }
    return $null
}

function Assert-FreePort([int]$Port) {
    $listener = [System.Net.Sockets.TcpListener]::new([System.Net.IPAddress]::Loopback, $Port)
    $listener.ExclusiveAddressUse = $true
    try { $listener.Start() }
    catch { throw "PortInUse: 127.0.0.1:$Port; existing processes were not changed." }
    finally { $listener.Stop() }
}
