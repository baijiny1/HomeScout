param(
    [string]$DeerFlowRoot = (Join-Path (Split-Path -Parent $PSScriptRoot) '../deer-flow'),
    [string]$Python312,
    [string]$NodePath
)
. "$PSScriptRoot/agent-common.ps1"
$DeerFlowRoot = (Resolve-Path -LiteralPath $DeerFlowRoot).Path
if (-not $Python312) {
    $launcher = Get-Command py.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($launcher) {
        $Python312 = & $launcher.Source -3.12 -c 'import sys; print(sys.executable)'
        Assert-NativeSuccess 'Python 3.12 lookup'
    } else {
        $Python312 = (Get-Command python.exe -CommandType Application | Select-Object -First 1).Source
    }
}
$Python312 = (Resolve-Path -LiteralPath $Python312).Path
& $Python312 -c 'import sys; sys.exit(sys.version_info[:2] != (3, 12))'
Assert-NativeSuccess 'Python 3.12 version check (use -Python312 to specify its executable)'
if (-not $NodePath) {
    $NodePath = (Get-Command node.exe -CommandType Application | Select-Object -First 1).Source
}
$NodePath = (Resolve-Path -LiteralPath $NodePath).Path
$nodeVersion = & $NodePath --version
Assert-NativeSuccess 'Node version check'
if ([int]($nodeVersion.TrimStart('v').Split('.')[0]) -lt 22) { throw 'Official frontend requires Node 22 or newer.' }
$sha = & git -C $DeerFlowRoot rev-parse HEAD
Assert-NativeSuccess 'upstream version check'
if ($sha -ne $AgentPinnedSha) { throw "Expected upstream $AgentPinnedSha, found $sha" }
$changes = & git -C $DeerFlowRoot status --porcelain --untracked-files=no
if ($changes) { throw 'Upstream has local tracked changes; preserve and review them before preparation.' }
$tools = Join-Path $AgentRepo '.venv-agent-tools'
$toolsPython = Join-Path $tools 'Scripts/python.exe'
if (-not (Test-Path -LiteralPath $toolsPython)) {
    & $Python312 -m venv $tools
    Assert-NativeSuccess 'tools venv'
}
$uv = Join-Path $tools 'Scripts/uv.exe'
& $toolsPython -m pip install --disable-pip-version-check 'uv==0.11.1'
Assert-NativeSuccess 'pinned uv install'
& $uv sync --locked --all-packages --project (Join-Path $DeerFlowRoot 'backend') --python $Python312
Assert-NativeSuccess 'locked official environment sync'
$agentPython = Join-Path $DeerFlowRoot 'backend/.venv/Scripts/python.exe'
& $uv pip install --python $agentPython -e "$AgentRepo[agent]"
Assert-NativeSuccess 'local extension install'
& $agentPython -c 'import deerflow, deerflow_extension_api, langchain, langgraph; from rent_agent.deerflow_plugin.plugin import install; print("Native imports OK")'
Assert-NativeSuccess 'native imports'
$pnpm = & $agentPython "$PSScriptRoot/runtime_setup.py" --upstream $DeerFlowRoot --runtime $AgentRuntime --tools $tools
Assert-NativeSuccess 'local runtime setup'
$pnpm = ($pnpm | Select-Object -Last 1).Trim()
$env:PATH = (Split-Path -Parent $NodePath) + ';' + $env:PATH
Push-Location (Join-Path $DeerFlowRoot 'frontend')
try {
    & $NodePath $pnpm install --frozen-lockfile
    Assert-NativeSuccess 'frozen official frontend install'
} finally { Pop-Location }
@{ upstream=$DeerFlowRoot; python=$agentPython; node=$NodePath; pnpm=$pnpm; sha=$sha } |
    ConvertTo-Json | Set-Content -LiteralPath (Join-Path $AgentRuntime 'environment.json') -Encoding utf8
Write-Output 'HomeScout and its DeerFlow runtime are ready.'
