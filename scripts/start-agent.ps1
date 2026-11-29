param([ValidateRange(1024,65535)][int]$GatewayPort=8001,
      [ValidateRange(1024,65535)][int]$FrontendPort=3000, [switch]$CheckOnly)
. "$PSScriptRoot/agent-common.ps1"
$recordPath = Join-Path $AgentRuntime 'processes.json'
if (-not $CheckOnly -and (Test-Path -LiteralPath $recordPath)) {
    $previous = Get-Content -LiteralPath $recordPath -Raw | ConvertFrom-Json
    $alive = @($previous.processes | Where-Object { Get-OwnedProcess $_ })
    if ($alive.Count -eq 2 -and $previous.gateway_port -eq $GatewayPort -and $previous.frontend_port -eq $FrontendPort) {
        Write-Output "Already running: http://127.0.0.1:$FrontendPort/workspace"
        exit 0
    }
    if ($alive.Count) { throw 'A recorded runtime is partly running or uses different ports; use stop-agent.ps1 first.' }
}
Assert-FreePort $GatewayPort
Assert-FreePort $FrontendPort
if ($GatewayPort -eq $FrontendPort) { throw 'Gateway and frontend require distinct ports.' }
if ($CheckOnly) { Write-Output 'Ports available'; exit 0 }
$config = Get-Content -LiteralPath (Join-Path $AgentRuntime 'environment.json') -Raw | ConvertFrom-Json
Initialize-AgentEnvironment
& $config.python -c 'from deerflow.config.app_config import AppConfig; AppConfig.from_file()'
Assert-NativeSuccess 'DeerFlow configuration'
$env:DEER_FLOW_INTERNAL_GATEWAY_BASE_URL = "http://127.0.0.1:$GatewayPort"
$env:PATH = (Split-Path -Parent $config.node) + ';' + $env:PATH
$records = @()
function Save-Processes {
    @{ gateway_port=$GatewayPort; frontend_port=$FrontendPort; processes=@($records) } |
        ConvertTo-Json -Depth 5 | Set-Content -LiteralPath $recordPath -Encoding utf8
}
function Record-Process($Started, [string]$Marker) {
    $proc = Get-CimInstance Win32_Process -Filter "ProcessId=$($Started.Id)"
    if (-not $proc) { throw 'A runtime process exited during startup; inspect runtime logs.' }
    $script:records += @{ pid=$proc.ProcessId; created_ticks=$proc.CreationDate.ToUniversalTime().Ticks; marker=$Marker }
    Save-Processes
}
$gateway = Start-Process -FilePath $config.python -ArgumentList @('-m','uvicorn','app.gateway.app:app','--host','127.0.0.1','--port',"$GatewayPort") `
    -WorkingDirectory (Join-Path $config.upstream 'backend') -WindowStyle Hidden -PassThru `
    -RedirectStandardOutput (Join-Path $AgentRuntime 'gateway.out.log') -RedirectStandardError (Join-Path $AgentRuntime 'gateway.err.log')
Record-Process $gateway 'app.gateway.app:app'
try {
    $ready = $false
    for ($attempt=0; $attempt -lt 90; $attempt++) {
        if (-not (Get-OwnedProcess $records[0])) { throw 'Gateway exited; inspect gateway.err.log' }
        try {
            $health = Invoke-WebRequest "http://127.0.0.1:$GatewayPort/health" -TimeoutSec 2
            if ($health.StatusCode -eq 200) { $ready=$true; break }
        } catch { Start-Sleep -Milliseconds 1000 }
    }
    if (-not $ready) { throw 'Gateway readiness timeout; inspect runtime logs.' }
    & $config.python "$PSScriptRoot/configure_agent.py" --gateway "http://127.0.0.1:$GatewayPort"
    Assert-NativeSuccess 'official Agent package import'
    $next = Join-Path $config.upstream 'frontend/node_modules/next/dist/bin/next'
    $frontend = Start-Process -FilePath $config.node -ArgumentList @(('"'+$next+'"'),'dev','--webpack','--hostname','127.0.0.1','--port',"$FrontendPort") `
        -WorkingDirectory (Join-Path $config.upstream 'frontend') -WindowStyle Hidden -PassThru `
        -RedirectStandardOutput (Join-Path $AgentRuntime 'frontend.out.log') -RedirectStandardError (Join-Path $AgentRuntime 'frontend.err.log')
    Record-Process $frontend $next
    Write-Output "HomeScout: http://127.0.0.1:$FrontendPort/workspace/agents/rental/chats/new"
} catch {
    Write-Error $_ -ErrorAction Continue
    & "$PSScriptRoot/stop-agent.ps1"
    exit 1
}
