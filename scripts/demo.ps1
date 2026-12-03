# Full demo: fictitious source -> anonymized destination, end to end (Windows PowerShell).
$ErrorActionPreference = "Stop"
Set-Location (Join-Path $PSScriptRoot "..")
$compose = @("compose", "-f", "docker-compose.demo.yml")
function Invoke-Anonymizer { docker @compose run --rm -T anonymizer @args; if ($LASTEXITCODE -ne 0) { throw "failed: $args (exit $LASTEXITCODE)" } }

docker build --target runtime -t db-anonymizer:0.1.0 .
docker @compose up -d --wait demo-source demo-destination workspace-db
$uuid = (docker @compose exec -T demo-destination sh -c 'MYSQL_PWD="$(cat /run/secrets/demo_root_password)" mysql -uroot -N -e "SELECT @@server_uuid"').Trim()
$env:DEMO_DEST_SERVER_UUID = $uuid
$token = "crm_preprod@" + $uuid.Substring(0, 8)
Write-Host "destination server_uuid: $uuid  (confirmation token: $token)"

Invoke-Anonymizer build-ban-index --source-dir /data/demo-ban
Invoke-Anonymizer inspect
Invoke-Anonymizer dry-run
Invoke-Anonymizer export
Invoke-Anonymizer mark-destination --confirm $token
Invoke-Anonymizer check --destination
Invoke-Anonymizer sync --confirm $token
Invoke-Anonymizer validate
Invoke-Anonymizer reports
Write-Host "Demo finished. Stop it with: docker compose -f docker-compose.demo.yml down -v"
