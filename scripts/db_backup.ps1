# db_backup.ps1 - PostgreSQL backup to E:\backup\radar
# Usage: powershell -File scripts\db_backup.ps1  (manual run)
# Production: point the Windows scheduled task "RadarDB_DailyBackup" at this
# script. The maintenance worker does NOT invoke it - it only checks the newest
# radar_*.dump archive daily and alerts (backup_stale) when it goes stale.
param(
    [string]$Destination = "E:\backup\radar",
    [int]$KeepCount = 14
)

$ErrorActionPreference = "Stop"
$pgDump = "C:\Program Files\PostgreSQL\16\bin\pg_dump.exe"
New-Item -ItemType Directory -Force -Path $Destination | Out-Null

# Load DB URL from .env (simplified: read DATABASE_URL)
$envFile = Join-Path (Split-Path $PSScriptRoot -Parent) ".env"
$dbUrl = ""
if (Test-Path $envFile) {
    $match = Select-String -Path $envFile -Pattern '^DATABASE_URL=(.+)$'
    if ($match) { $dbUrl = $match.Matches[0].Groups[1].Value }
}
if (-not $dbUrl) { throw "DATABASE_URL not found in .env" }

# Parse postgresql+asyncpg://user:pass@host:port/dbname
$m = [regex]::Match($dbUrl, 'postgresql\+asyncpg://([^:]+):([^@]+)@([^:]+):(\d+)/(\w+)')
if (-not $m.Success) { throw "Unsupported DATABASE_URL format: $dbUrl" }
$user = $m.Groups[1].Value
# URL-decode password (p%40ss -> p@ss); current deployed password has no
# reserved characters, decode is a no-op and keeps future rotation safe.
$pass = [System.Uri]::UnescapeDataString($m.Groups[2].Value)
$dbhost = $m.Groups[3].Value
$port = $m.Groups[4].Value
$dbname = $m.Groups[5].Value

$env:PGPASSWORD = $pass
$stamp = Get-Date -Format "yyyyMMdd_HHmmss"
$out = Join-Path $Destination "radar_$stamp.dump"
& $pgDump -h $dbhost -U $user -d $dbname -Fc -f $out
if ($LASTEXITCODE -ne 0) {
    Remove-Item $out -Force -ErrorAction SilentlyContinue
    throw "pg_dump failed with exit code $LASTEXITCODE"
}
if (-not (Test-Path $out) -or (Get-Item $out).Length -lt 1024) {
    Remove-Item $out -Force -ErrorAction SilentlyContinue
    throw "pg_dump produced empty/invalid backup file"
}

# Prune old backups keep latest KeepCount
$files = Get-ChildItem $Destination -Filter "radar_*.dump" | Sort-Object LastWriteTime
$toDelete = $files | Select-Object -First ([math]::Max(0, $files.Count - $KeepCount))
foreach ($f in $toDelete) { Remove-Item $f.FullName -Force }
$size = [math]::Round((Get-Item $out).Length / 1MB, 2)
Write-Host "Backup OK: $out ($size MB), kept $($files.Count - $toDelete.Count) latest"
