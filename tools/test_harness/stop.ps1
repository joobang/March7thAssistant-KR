param([string]$Dashboard = "http://127.0.0.1:8765")

$root = (Resolve-Path "$PSScriptRoot/../..").Path
$auth = Get-Content -Raw -LiteralPath "$root/.harness/dashboard-auth.json" | ConvertFrom-Json
$credential = [Convert]::ToBase64String([Text.Encoding]::ASCII.GetBytes("harness:" + $auth.token))
Invoke-RestMethod -Method Post -Uri "$Dashboard/control" -Headers @{Authorization = "Basic $credential"; Accept = "application/json"} `
    -Body @{action = "stop"; csrf = $auth.token} | Out-Null
