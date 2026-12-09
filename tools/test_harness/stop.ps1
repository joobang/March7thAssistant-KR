param([string]$Dashboard = "http://127.0.0.1:8765")

$root = (Resolve-Path "$PSScriptRoot/../..").Path
$auth = Get-Content -Raw -LiteralPath "$root/.harness/dashboard-auth.json" | ConvertFrom-Json
$username = if ($auth.username) { $auth.username } else { "harness" }
$csrf = if ($auth.csrf) { $auth.csrf } else { $auth.token }
$credential = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes("${username}:" + $auth.token))
Invoke-RestMethod -Method Post -Uri "$Dashboard/control" -Headers @{Authorization = "Basic $credential"; Accept = "application/json"} `
    -Body @{action = "stop"; csrf = $csrf} | Out-Null
