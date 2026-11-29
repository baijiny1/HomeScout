. "$PSScriptRoot/agent-common.ps1"
$recordPath = Join-Path $AgentRuntime 'processes.json'
if (-not (Test-Path -LiteralPath $recordPath)) { Write-Output 'No recorded runtime'; exit 0 }
$record = Get-Content -LiteralPath $recordPath -Raw | ConvertFrom-Json
foreach ($entry in $record.processes) {
    $owned = Get-OwnedProcess $entry
    if (-not $owned) { continue }
    # Only descendants of the verified PID, created after it, belong to this runtime.
    $all = @(Get-CimInstance Win32_Process)
    $descendants = @()
    $parentIds = @($owned.ProcessId)
    while ($parentIds.Count) {
        $children = @($all | Where-Object { $_.ParentProcessId -in $parentIds -and $_.CreationDate -ge $owned.CreationDate })
        if ($children.Count -eq 0) { break }
        $descendants += $children
        $parentIds = @($children.ProcessId)
    }
    foreach ($child in $descendants) { Stop-Process -Id $child.ProcessId -ErrorAction SilentlyContinue }
    if (Get-OwnedProcess $entry) { Stop-Process -Id $entry.pid -ErrorAction SilentlyContinue }
}
Remove-Item -LiteralPath $recordPath
Write-Output 'Stopped recorded rental runtime processes.'
