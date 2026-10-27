# radar-console.ps1 - 一键启动 + 实时状态控制台
# 用法：双击项目根目录的 start-radar.cmd
$ErrorActionPreference = "Continue"
Set-Location (Split-Path $PSScriptRoot -Parent)

# 统一 UTF-8 输出，避免中文乱码
chcp 65001 | Out-Null
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$OutputEncoding = [System.Text.Encoding]::UTF8

$python = (Resolve-Path .venv\Scripts\python.exe).Path
$statusProbe = Join-Path (Get-Location) "scripts\radar-status.py"
$tunnelScript = Join-Path (Get-Location) "scripts\start-tunnel.ps1"
$urlFile = Join-Path (Get-Location) "logs\tunnel-url.txt"

function Test-Api {
    try {
        $r = Invoke-WebRequest -Uri "http://127.0.0.1:8000/soft/api/v1/health" -UseBasicParsing -TimeoutSec 5
        return $r.StatusCode -eq 200
    } catch { return $false }
}

function Test-PublicUrl([string]$url) {
    # 严格 5 秒联网验证；失败只提示，不影响主流程
    try {
        $req = [System.Net.HttpWebRequest]::Create("$url/soft/api/v1/ready")
        $req.Timeout = 5000
        $req.ReadWriteTimeout = 5000
        $resp = $req.GetResponse()
        $code = [int]$resp.StatusCode
        $resp.Close()
        return $code -eq 200
    } catch { return $false }
}

function Get-RadarStatus {
    # 采集状态 + 服务心跳 + 最近完成时间（本地 SQLite，无需登录）
    & $python $statusProbe 2>$null
}

# ============ 1. 准备消息总线（NATS，如未运行） ============
Write-Host "========================================" -ForegroundColor Cyan
Write-Host "   PC Software Radar 一键启动控制台" -ForegroundColor Cyan
Write-Host "========================================" -ForegroundColor Cyan
Write-Host ""
Write-Host "[1/4] 检查消息总线（NATS）..." -ForegroundColor Yellow
& powershell -NoProfile -ExecutionPolicy Bypass -File "scripts\start-nats.ps1"

# ============ 2. 启动服务（如未运行） ============
if (Test-Api) {
    Write-Host "[2/4] 服务已在运行，跳过启动" -ForegroundColor Green
} else {
    Write-Host "[2/4] 正在启动全部服务..." -ForegroundColor Yellow
    & powershell -NoProfile -ExecutionPolicy Bypass -File "scripts\start-windows.ps1"
    Start-Sleep -Seconds 5
}

# ============ 3. 准备公网隧道（不阻塞等待） ============
$publicUrl = ""
if (Test-Path $urlFile) {
    $publicUrl = (Get-Content $urlFile -Raw).Trim()
}
if ($publicUrl -match "https://[a-z0-9-]+\.trycloudflare\.com") {
    Write-Host "[3/4] 使用已有公网地址（后台校验中）..." -ForegroundColor Green
} else {
    Write-Host "[3/4] 正在后台启动公网隧道（约 30 秒，状态面板会自动显示新地址）..." -ForegroundColor Yellow
    Start-Process powershell -ArgumentList "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", "`"$tunnelScript`"" -WindowStyle Hidden
    $publicUrl = ""
}
Write-Host "[4/4] 完成。每 10 秒自动刷新状态，按 Q 退出" -ForegroundColor Yellow
Write-Host ""

# ============ 3. 实时状态循环 ============
$tunnelGuardRunning = $false
while ($true) {
    if ($Host.UI.RawUI.KeyAvailable) {
        $key = $Host.UI.RawUI.ReadKey("NoEcho,IncludeKeyDown").Character
        if ($key -eq 'q' -or $key -eq 'Q') { break }
    }

    # 隧道守护：cloudflared quick-tunnel 进程消失时自动后台重建
    $tunnelProc = @(
        Get-CimInstance Win32_Process -Filter "Name like '%cloudflared%'" -ErrorAction SilentlyContinue |
            Where-Object { $_.CommandLine -match "tunnel --url" }
    )
    if ($tunnelProc.Count -eq 0 -and -not $tunnelGuardRunning) {
        Write-Host ""
        Write-Host "（检测到隧道进程已消失，正在后台自动重建，约 30 秒后显示新地址）" -ForegroundColor Magenta
        Start-Process powershell -ArgumentList "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", "`"$tunnelScript`"" -WindowStyle Hidden
        $tunnelGuardRunning = $true
    } elseif ($tunnelProc.Count -gt 0) {
        $tunnelGuardRunning = $false
    }

    # 隧道地址可能刚生成（后台启动），每轮刷新读取一次
    if (Test-Path $urlFile) {
        $current = (Get-Content $urlFile -Raw).Trim()
        if ($current -match "https://[a-z0-9-]+\.trycloudflare\.com" -and $current -ne $publicUrl) {
            $old = $publicUrl
            $publicUrl = $current
            if ($old) {
                Write-Host "" 
                Write-Host "（公网地址已更新：$publicUrl/soft/）" -ForegroundColor Magenta
            }
        }
    }

    Clear-Host
    Write-Host "========================================" -ForegroundColor Cyan
    Write-Host "  PC Software Radar 运行状态  $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')" -ForegroundColor Cyan
    Write-Host "========================================" -ForegroundColor Cyan
    Write-Host ""
    Write-Host "本机地址：http://127.0.0.1:8000/soft/" -ForegroundColor White
    if ($publicUrl) {
        Write-Host "公网地址：$publicUrl/soft/" -ForegroundColor Green
        if (Test-PublicUrl $publicUrl) {
            Write-Host "公网访问：可用（ready 200）" -ForegroundColor Green
        } else {
            Write-Host "公网访问：暂时不可达（隧道连接中或网络波动，稍后自动重试）" -ForegroundColor Yellow
        }
    } else {
        Write-Host "公网地址：隧道启动中（约 30 秒后自动显示）" -ForegroundColor Yellow
    }
    Write-Host ""
    Write-Host "── 运行状态 ──" -ForegroundColor Yellow
    Get-RadarStatus
    Write-Host ""
    Write-Host "── 提示 ──" -ForegroundColor DarkGray
    Write-Host "  打开浏览器访问上方公网地址即可查看完整界面" -ForegroundColor DarkGray
    Write-Host "  关闭本窗口不会停止服务；停止请运行 scripts\stop-windows.ps1" -ForegroundColor DarkGray
    Write-Host "  （按 Q 退出本状态窗口）" -ForegroundColor DarkGray
    Start-Sleep -Seconds 10
}
Write-Host "状态窗口已退出，服务仍在后台运行。" -ForegroundColor Cyan