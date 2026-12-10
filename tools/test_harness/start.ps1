param([string]$Config = "", [switch]$DashboardOnly)

$root = (Resolve-Path "$PSScriptRoot/../..").Path
$python = Join-Path $root ".venv-kr/Scripts/python.exe"
if (-not (Test-Path -LiteralPath $python)) { $python = Join-Path $root ".venv/Scripts/python.exe" }
$options = @("-m", "tools.test_harness.runner")
if ($Config) { $options += @("--config", [IO.Path]::GetFullPath($Config)) }
if (-not $DashboardOnly) { $options += "--start" }
Push-Location -LiteralPath $root
try {
    & $python @options
    exit $LASTEXITCODE
} finally {
    Pop-Location
}
