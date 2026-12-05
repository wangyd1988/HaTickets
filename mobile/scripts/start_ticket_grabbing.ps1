<#
.SYNOPSIS
    HaTickets Windows PowerShell 启动脚本（适配安卓真机 + MIUI/HyperOS）

.EXAMPLE
    # 1) 检查已连接手机与环境（纯只读）
    .\mobile\scripts\start_ticket_grabbing.ps1 -CheckDevice

    # 2) 安全探测（停在“立即购票”之前，绝不下单）
    .\mobile\scripts\start_ticket_grabbing.ps1 -Probe

    # 3) 正式抢票（打印摘要并倒数 3 秒后运行）
    .\mobile\scripts\start_ticket_grabbing.ps1 -Commit -Yes

    # 4) 强制使用常驻 ADB input 通道（小米/红米推荐）
    .\mobile\scripts\start_ticket_grabbing.ps1 -Commit -Yes -ForceAdbInput
#>
[CmdletBinding()]
param(
    [switch]$Probe,
    [switch]$Commit,
    [switch]$Yes,
    [switch]$CheckDevice,
    [switch]$Benchmark,
    [switch]$ForceAdbInput,
    [string]$Config = "",
    [string]$Serial = "",
    [string]$ResultJson = ""
)

$ErrorActionPreference = "Continue"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$MobileDir = Split-Path -Parent $ScriptDir
$RepoRoot = Split-Path -Parent $MobileDir

# ── 1. 自动补齐 adb 与 Poetry 到当前会话 PATH ──
$AdbCandidates = @(
    (Join-Path $env:USERPROFILE "android-tools\platform-tools"),
    (Join-Path $env:LOCALAPPDATA "Android\Sdk\platform-tools"),
    (Join-Path $env:USERPROFILE "Android\Sdk\platform-tools"),
    "C:\platform-tools",
    "D:\platform-tools"
)
if ($env:ANDROID_HOME) {
    $AdbCandidates = @((Join-Path $env:ANDROID_HOME "platform-tools")) + $AdbCandidates
}
foreach ($dir in $AdbCandidates) {
    if ($dir -and (Test-Path (Join-Path $dir "adb.exe"))) {
        if ($env:PATH -notlike "*$dir*") {
            $env:PATH = "$dir;$env:PATH"
        }
        break
    }
}

$PoetryCandidates = @(
    (Join-Path $env:LOCALAPPDATA "Programs\Python\Python310\Scripts"),
    (Join-Path $env:LOCALAPPDATA "Programs\Python\Python311\Scripts"),
    (Join-Path $env:LOCALAPPDATA "Programs\Python\Python312\Scripts"),
    (Join-Path $env:APPDATA "Python\Scripts")
)
foreach ($dir in $PoetryCandidates) {
    if ($dir -and (Test-Path (Join-Path $dir "poetry.exe"))) {
        if ($env:PATH -notlike "*$dir*") {
            $env:PATH = "$dir;$env:PATH"
        }
        break
    }
}

$AdbCmd = Get-Command adb -ErrorAction SilentlyContinue
if (-not $AdbCmd) {
    Write-Host "[ERROR] 未找到 adb.exe，请安装 Android platform-tools 并加入 PATH。" -ForegroundColor Red
    exit 12
}
$PoetryCmd = Get-Command poetry -ErrorAction SilentlyContinue
if (-not $PoetryCmd) {
    Write-Host "[ERROR] 未找到 poetry，请先安装 Poetry（Python 3.10~3.13）。" -ForegroundColor Red
    exit 2
}

# ── 2. 检测在线安卓设备（先确保 adb server 就绪，避免 Windows 首次拉起 protocol fault）──
$prevEap = $ErrorActionPreference
$ErrorActionPreference = "Continue"
& $AdbCmd.Source start-server 2>$null | Out-Null
$AdbRaw = & $AdbCmd.Source devices 2>&1
if ($LASTEXITCODE -ne 0) {
    & $AdbCmd.Source kill-server 2>$null | Out-Null
    Start-Sleep -Milliseconds 300
    & $AdbCmd.Source start-server 2>$null | Out-Null
    $AdbRaw = & $AdbCmd.Source devices 2>&1
}
$ErrorActionPreference = $prevEap
$AdbLines = $AdbRaw | Select-String "`tdevice$"
$OnlineSerials = @()
foreach ($line in $AdbLines) {
    $parts = ($line.ToString().Trim()) -split "\s+"
    if ($parts.Length -ge 2 -and $parts[1] -eq "device") {
        $OnlineSerials += $parts[0]
    }
}

if ($OnlineSerials.Count -eq 0) {
    Write-Host "[ERROR] 未检测到已授权的在线安卓手机。请检查 USB 调试与手机授权弹窗。" -ForegroundColor Red
    exit 12
}

$EffectiveSerial = $Serial.Trim()
if (-not $EffectiveSerial) {
    if ($OnlineSerials.Count -eq 1) {
        $EffectiveSerial = $OnlineSerials[0]
    }
} elseif ($OnlineSerials -notcontains $EffectiveSerial) {
    Write-Host "[ERROR] 指定设备 $EffectiveSerial 不在线！当前在线设备: $($OnlineSerials -join ', ')" -ForegroundColor Red
    exit 12
}

function Show-DeviceSummary {
    param([string]$DevSerial)
    $brand = (& $AdbCmd.Source -s $DevSerial shell getprop ro.product.brand 2>$null).Trim()
    $model = (& $AdbCmd.Source -s $DevSerial shell getprop ro.product.model 2>$null).Trim()
    $android = (& $AdbCmd.Source -s $DevSerial shell getprop ro.build.version.release 2>$null).Trim()
    $hyperos = (& $AdbCmd.Source -s $DevSerial shell getprop ro.mi.os.version.name 2>$null).Trim()
    $miui = (& $AdbCmd.Source -s $DevSerial shell getprop ro.miui.ui.version.name 2>$null).Trim()
    $adbInput = (& $AdbCmd.Source -s $DevSerial shell getprop persist.security.adbinput 2>$null).Trim()
    $wmSize = ((& $AdbCmd.Source -s $DevSerial shell wm size 2>$null) -join " | ").Trim()
    $damaiVerLine = (& $AdbCmd.Source -s $DevSerial shell dumpsys package cn.damai 2>$null | Select-String "versionName=" | Select-Object -First 1)
    $damaiVer = if ($damaiVerLine) { $damaiVerLine.ToString().Trim() } else { "未安装" }

    Write-Host "========================================" -ForegroundColor Cyan
    Write-Host "设备序列号 : $DevSerial"
    Write-Host "机型与系统 : $brand $model (Android $android / HyperOS=$hyperos MIUI=$miui)"
    Write-Host "屏幕分辨率 : $wmSize"
    Write-Host "大麦版本   : $damaiVer"
    if ($miui -or $hyperos) {
        if ($adbInput -eq "1") {
            Write-Host "安全输入   : 已开启 USB调试(安全设置)" -ForegroundColor Green
        } else {
            Write-Host "安全输入   : 未开启！请在开发者选项打开「USB调试(安全设置)」" -ForegroundColor Yellow
        }
    }
    Write-Host "========================================" -ForegroundColor Cyan
}

if ($EffectiveSerial) {
    Show-DeviceSummary -DevSerial $EffectiveSerial
}

if ($CheckDevice) {
    Push-Location $RepoRoot
    try {
        Write-Host "正在检测 NTP 时钟偏差与 Python/uiautomator2 环境..." -ForegroundColor Cyan
        & $PoetryCmd.Source run python -c "import uiautomator2 as u2; from mobile.phone_synergy import measure_clock_offset_ms; d = u2.connect('$EffectiveSerial'); print('u2连接成功:', d.info.get('productName'), '屏幕:', d.window_size()); off = measure_clock_offset_ms(); print(f'NTP时钟偏差: {off:+.0f}ms')"
        exit $LASTEXITCODE
    } finally {
        Pop-Location
    }
}

# ── 3. 模式安全闸门（与 start_ticket_grabbing.sh 同源）──
if ($Benchmark) {
    Push-Location $MobileDir
    try {
        if ($Config) { $env:HATICKETS_CONFIG_PATH = (Resolve-Path $Config).Path }
        if ($EffectiveSerial) { $env:HATICKETS_SERIAL = $EffectiveSerial }
        $env:HATICKETS_MIUI_ADB_INPUT = if ($ForceAdbInput) { "1" } else { "auto" }
        & $PoetryCmd.Source run python hot_path_benchmark.py --runs 3
        exit $LASTEXITCODE
    } finally {
        Pop-Location
    }
}

if ($Probe -and $Commit) {
    Write-Host "[ERROR] -Probe 与 -Commit 互斥：安全探测请用 -Probe，正式下单请用 -Commit" -ForegroundColor Red
    exit 1
}

if (-not $Probe -and -not $Commit) {
    Write-Host "[ERROR] 请显式指定 -Probe（安全探测）、-Commit（正式抢票）或 -CheckDevice（设备检查）。" -ForegroundColor Red
    Write-Host "示例："
    Write-Host "  .\mobile\scripts\start_ticket_grabbing.ps1 -CheckDevice"
    Write-Host "  .\mobile\scripts\start_ticket_grabbing.ps1 -Probe"
    Write-Host "  .\mobile\scripts\start_ticket_grabbing.ps1 -Commit -Yes"
    exit 1
}

$ConfigPath = if ($Config) {
    (Resolve-Path $Config).Path
} else {
    Join-Path $MobileDir "config.jsonc"
}

if (-not (Test-Path $ConfigPath)) {
    Write-Host "[ERROR] 配置文件不存在: $ConfigPath" -ForegroundColor Red
    Write-Host "请先复制 mobile\config.example.jsonc 到 mobile\config.jsonc 并填写真实观演人与演出信息。"
    exit 1
}

if ($Commit) {
    if (-not $Yes) {
        $confirm = Read-Host "⚠️ 即将进入【正式抢票模式】（会真实提交订单），请输入 GO 确认"
        if ($confirm -ne "GO") {
            Write-Host "已取消执行。" -ForegroundColor Yellow
            exit 1
        }
    }
    Write-Host "⚠️ 正式抢票模式将在 3 秒后启动，按 Ctrl+C 可随时取消..." -ForegroundColor Yellow
    for ($i = 3; $i -ge 1; $i--) {
        Write-Host "   倒计时 $i..."
        Start-Sleep -Seconds 1
    }
}

# ── 4. 写回运行模式并启动 damai_app ──
Push-Location $MobileDir
try {
    $env:HATICKETS_CONFIG_PATH = $ConfigPath
    if ($EffectiveSerial) {
        $env:HATICKETS_SERIAL = $EffectiveSerial
    }
    $env:HATICKETS_DEVICE_LOCK = "1"
    $env:HATICKETS_MIUI_ADB_INPUT = if ($ForceAdbInput) { "1" } else { "auto" }

    $targetProbe = if ($Probe) { "True" } else { "False" }
    $targetCommit = if ($Commit) { "True" } else { "False" }
    & $PoetryCmd.Source run python -c "from mobile.config import update_runtime_mode; update_runtime_mode($targetProbe, $targetCommit, r'$ConfigPath')"
    if ($LASTEXITCODE -ne 0) {
        exit $LASTEXITCODE
    }

    $pyArgs = @("-m", "damai_app")
    if ($EffectiveSerial) {
        $pyArgs += @("--serial", $EffectiveSerial)
    }
    if ($ResultJson) {
        $pyArgs += @("--result-json", $ResultJson)
    }

    & $PoetryCmd.Source run python @pyArgs
    exit $LASTEXITCODE
} finally {
    Pop-Location
}
