# fix-postgres-listen.ps1 - 以管理员身份运行：将 PostgreSQL 监听改为仅 127.0.0.1 并重启服务
# Execute as Administrator: 右键 PowerShell -> 以管理员身份运行，然后
#   powershell -NoProfile -ExecutionPolicy Bypass -File scripts\fix-postgres-listen.ps1
$conf = "C:\Program Files\PostgreSQL\16\data\postgresql.conf"
if (-not (Test-Path $conf)) { throw "postgresql.conf 不存在: $conf" }

$raw = Get-Content $conf -Raw
$updated = $raw -replace '(?m)^listen_addresses\s*=\s*''\*''', "listen_addresses = '127.0.0.1'"
if ($updated -ne $raw) {
    Set-Content -Path $conf -Value $updated -Encoding ASCII
    Write-Output "listen_addresses -> 127.0.0.1 OK"
} else {
    Write-Output "listen_addresses 已是 127.0.0.1 或未找到，跳过"
}
Write-Output "重启 postgresql-x64-16 ..."
Restart-Service -Name "postgresql-x64-16" -Force
Start-Sleep -Seconds 5
$listen = Get-NetTCPConnection -State Listen -LocalPort 5432 -ErrorAction SilentlyContinue | ForEach-Object { $_.LocalAddress }
Write-Output ("当前 5432 监听: " + ($listen -join ", "))
