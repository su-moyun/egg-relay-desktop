# Windows 混合部署后台守护启动脚本（读取根目录 .env）
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

$root = Split-Path -Parent (Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path))
$envFile = Join-Path $root '.env'
if (Test-Path -LiteralPath $envFile) {
    Get-Content -LiteralPath $envFile -Encoding UTF8 | ForEach-Object {
        $line = $_.Trim()
        if (-not $line -or $line.StartsWith('#')) { return }
        if ($line -match '^([A-Za-z_][A-Za-z0-9_]*)=(.*)$') {
            $k = $matches[1].Trim()
            $v = $matches[2].Trim()
            if (($v.StartsWith('"') -and $v.EndsWith('"')) -or ($v.StartsWith("'") -and $v.EndsWith("'"))) {
                if ($v.Length -ge 2) { $v = $v.Substring(1, $v.Length - 2) }
            }
            if (-not [Environment]::GetEnvironmentVariable($k, 'Process')) {
                [Environment]::SetEnvironmentVariable($k, $v, 'Process')
            }
        }
    }
}

function Resolve-PythonWindowless {
    $candidates = @(
        (Join-Path $root '.venv\Scripts\pythonw.exe'),
        (Join-Path $root 'venv\Scripts\pythonw.exe'),
        (Join-Path $root 'aistudio-api\.venv\Scripts\pythonw.exe')
    )
    foreach ($c in $candidates) {
        if (Test-Path -LiteralPath $c) { return $c }
    }
    $cmd = Get-Command pythonw.exe -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    $cmdPy = Get-Command python.exe -ErrorAction SilentlyContinue
    if ($cmdPy) { return $cmdPy.Source }
    throw '未找到 pythonw.exe 或 python.exe，请先安装 Python 并执行 pip install -r requirements.txt。'
}

$tsCmd = Get-Command tailscale.exe -ErrorAction SilentlyContinue
$tsExe = if ($tsCmd) { $tsCmd.Source } elseif (Test-Path 'C:\Program Files\Tailscale\tailscale.exe') { 'C:\Program Files\Tailscale\tailscale.exe' } else { $null }
if ($tsExe) {
    & $tsExe up --unattended | Out-Null
    Write-Host '[1/3] Tailscale 已就绪' -ForegroundColor Green
} else {
    Write-Host '[1/3] 未检测到 Tailscale，跳过内网组网（纯本地或全 Docker 模式无需 Tailscale）' -ForegroundColor Yellow
}

$si = New-CimInstance -ClassName Win32_ProcessStartup -Property @{ ShowWindow = [uint16]0 } -ClientOnly
$pyw = Resolve-PythonWindowless

$tsHost = [Environment]::GetEnvironmentVariable('TS_FORWARD_HOST', 'Process')
if ($tsHost -eq '100.x.y.z') {
    Write-Host '[2/3] 跳过 Tailscale 转发：.env 中 TS_FORWARD_HOST 仍为占位符 100.x.y.z（建议改为 auto）' -ForegroundColor Yellow
} elseif ($tsExe -or ($tsHost -and $tsHost -ne 'auto')) {
    $fwd = Get-CimInstance Win32_Process -Filter "Name='python.exe' OR Name='pythonw.exe'" | Where-Object { $_.CommandLine -like '*ts_forward.py*' }
    if (-not $fwd) {
        Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{
            CommandLine = "`"$pyw`" `"$root\keeper\ts_forward.py`""
            CurrentDirectory = $root
            ProcessStartupInformation = $si
        } | Out-Null
    }
    Write-Host '[2/3] Tailscale 端口转发已就绪' -ForegroundColor Green
} else {
    Write-Host '[2/3] 未配置 Tailscale，跳过端口转发' -ForegroundColor Yellow
}

$ibEnabledRaw = [Environment]::GetEnvironmentVariable('INSTABOX_SCHEDULER_ENABLED', 'Process')
$ibEnabled = @('1', 'true', 'yes', 'on') -contains (($ibEnabledRaw + '').Trim().ToLowerInvariant())
$ibKey = [Environment]::GetEnvironmentVariable('INSTABOX_API_KEY', 'Process')
$ibMid = [Environment]::GetEnvironmentVariable('INSTABOX_MACHINE_ID', 'Process')

if (-not $ibEnabled) {
    $oldIb = Get-CimInstance Win32_Process -Filter "Name='python.exe' OR Name='pythonw.exe'" | Where-Object {
        $_.CommandLine -like '*instabox_keepalive.py*' -or $_.CommandLine -like '*instabox_scheduler.py*'
    }
    if ($oldIb) {
        $oldIb | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
    }
    Write-Host '[3/3] InstaBox 自动重启保活默认关闭（INSTABOX_SCHEDULER_ENABLED=0），跳过启动' -ForegroundColor Yellow
} elseif ([string]::IsNullOrWhiteSpace($ibKey) -or [string]::IsNullOrWhiteSpace($ibMid) -or $ibKey -like 'ibk_your_*' -or $ibMid -like 'm_your_*') {
    Write-Host '[3/3] 已启用自动重启保活但未配置 InstaBox 凭据，跳过 InstaBox 守护进程启动' -ForegroundColor Yellow
} else {
    $ibModeRaw = [Environment]::GetEnvironmentVariable('INSTABOX_KEEPALIVE_MODE', 'Process')
    $ibMode = if ([string]::IsNullOrWhiteSpace($ibModeRaw)) { 'times' } else { $ibModeRaw.Trim().ToLowerInvariant() }
    if ($ibMode -eq 'keepalive') {
        $oldSched = Get-CimInstance Win32_Process -Filter "Name='python.exe' OR Name='pythonw.exe'" | Where-Object { $_.CommandLine -like '*instabox_scheduler.py*' }
        if ($oldSched) {
            $oldSched | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
        }
        $keepalive = Get-CimInstance Win32_Process -Filter "Name='python.exe' OR Name='pythonw.exe'" | Where-Object { $_.CommandLine -like '*instabox_keepalive.py*' }
        if (-not $keepalive) {
            Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{
                CommandLine = "`"$pyw`" `"$root\keeper\instabox_keepalive.py`""
                CurrentDirectory = $root
                ProcessStartupInformation = $si
            } | Out-Null
        }
        Write-Host '[3/3] InstaBox 持续保活守护已就绪（防 30 分钟休眠）' -ForegroundColor Green
    } else {
        $oldKeepalive = Get-CimInstance Win32_Process -Filter "Name='python.exe' OR Name='pythonw.exe'" | Where-Object { $_.CommandLine -like '*instabox_keepalive.py*' }
        if ($oldKeepalive) {
            $oldKeepalive | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
        }
        $sched = Get-CimInstance Win32_Process -Filter "Name='python.exe' OR Name='pythonw.exe'" | Where-Object { $_.CommandLine -like '*instabox_scheduler.py*' }
        if (-not $sched) {
            Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{
                CommandLine = "`"$pyw`" `"$root\keeper\instabox_scheduler.py`""
                CurrentDirectory = $root
                ProcessStartupInformation = $si
            } | Out-Null
        }
        Write-Host '[3/3] InstaBox 固定时间重启守护已就绪' -ForegroundColor Green
    }
}
