param(
    [Parameter(Mandatory = $true)]
    [string]$CredentialPath,

    [Parameter(Mandatory = $true)]
    [string]$Project,

    [switch]$Apply
)

$ErrorActionPreference = "Stop"

if (-not (Test-Path -LiteralPath $CredentialPath)) {
    throw "Service account key file not found: $CredentialPath"
}

$python = Join-Path $PSScriptRoot "..\functions\venv\Scripts\python.exe"
if (-not (Test-Path -LiteralPath $python)) {
    throw "Functions virtual environment not found: $python"
}

$env:GOOGLE_APPLICATION_CREDENTIALS = (Resolve-Path -LiteralPath $CredentialPath).Path
$arguments = @((Join-Path $PSScriptRoot "migrate-reservation-schedule-v2.py"), "--project", $Project)
if ($Apply) {
    $arguments += "--apply"
}

& $python @arguments
if ($LASTEXITCODE -ne 0) {
    throw "Reservation schedule v2 migration failed with exit code $LASTEXITCODE"
}
