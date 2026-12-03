# Create the secret files used by docker-compose.yml (.\secrets\*.txt), without overwriting.
$ErrorActionPreference = "Stop"
Set-Location (Join-Path $PSScriptRoot "..")
New-Item -ItemType Directory -Force secrets | Out-Null
foreach ($name in @("workspace_root_password", "workspace_db_password")) {
    $path = "secrets\$name.txt"
    if (-not (Test-Path $path) -or (Get-Item $path).Length -eq 0) {
        $bytes = New-Object byte[] 24
        [System.Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
        $value = [Convert]::ToBase64String($bytes) -replace '[/+=]', ''
        [System.IO.File]::WriteAllText((Resolve-Path .).Path + "\$path", $value)
        Write-Host "created $path (random)"
    }
}
foreach ($name in @("source_db_password", "destination_db_password")) {
    $path = "secrets\$name.txt"
    if (-not (Test-Path $path)) {
        [System.IO.File]::WriteAllText((Resolve-Path .).Path + "\$path", "")
        Write-Host "created EMPTY $path : write the password (no trailing newline)"
    }
}
