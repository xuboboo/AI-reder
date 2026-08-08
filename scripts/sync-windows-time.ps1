"""
开发机 Windows 时间同步（需要管理员 PowerShell）

现象：
- Windows Time (w32time) 服务未运行时，系统时钟可能漂移。
- 本项目服务端时间统一使用 UTC；页面按浏览器本地时区显示。

用法：右键“以管理员身份运行” PowerShell，执行：

  Set-ExecutionPolicy -Scope Process Bypass
  .\scripts\sync-windows-time.ps1
"""
$ErrorActionPreference = "Stop"

Write-Host "当前本地时间: $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss zzz')"
Write-Host "当前 UTC:     $([DateTime]::UtcNow.ToString('yyyy-MM-dd HH:mm:ss'))Z"
Write-Host "时区:         $((Get-TimeZone).Id)"

$svc = Get-Service w32time -ErrorAction SilentlyContinue
if (-not $svc) {
  throw "未找到 Windows Time (w32time) 服务"
}

if ($svc.StartType -eq "Disabled") {
  Write-Host "启用 w32time 服务..."
  Set-Service w32time -StartupType Manual
}

if ($svc.Status -ne "Running") {
  Write-Host "启动 w32time..."
  Start-Service w32time
}

Write-Host "配置 NTP 并强制同步..."
w32tm /config /manualpeerlist:"time.windows.com,0x9 time.nist.gov,0x9" /syncfromflags:manual /reliable:YES /update | Out-Host
Restart-Service w32time -Force
Start-Sleep -Seconds 2
w32tm /resync /force | Out-Host
w32tm /query /status | Out-Host

Write-Host ""
Write-Host "同步后本地时间: $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss zzz')"
Write-Host "同步后 UTC:     $([DateTime]::UtcNow.ToString('yyyy-MM-dd HH:mm:ss'))Z"
Write-Host "完成。"