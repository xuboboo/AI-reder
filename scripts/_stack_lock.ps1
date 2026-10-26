# Shared by full-stack startup and watchdog. A live startup owns the mutex;
# watchdog skips that tick instead of restarting half-started components.
function Enter-RadarStackLock {
    $root = [IO.Path]::GetFullPath((Split-Path $PSScriptRoot -Parent)).ToLowerInvariant()
    $hash = [Security.Cryptography.SHA256]::Create()
    try { $suffix = [BitConverter]::ToString($hash.ComputeHash([Text.Encoding]::UTF8.GetBytes($root))).Replace('-', '') }
    finally { $hash.Dispose() }
    $mutex = New-Object Threading.Mutex($false, "Local\RadarStack_$suffix")
    try { $acquired = $mutex.WaitOne(0) }
    catch [Threading.AbandonedMutexException] { $acquired = $true }
    if (-not $acquired) { $mutex.Dispose(); return $null }
    return $mutex
}
