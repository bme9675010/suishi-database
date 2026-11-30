# 在 Windows 工作排程器註冊「每晚 22:00 錄音轉逐字稿」。重複執行會覆蓋同名工作(用來改時間也行)。
#   .\register-task.ps1              # 預設 22:00
#   .\register-task.ps1 -At 21:30
#   Unregister-ScheduledTask -TaskName '隨時資料庫-錄音轉逐字稿' -Confirm:$false   # 移除
param([string]$At = '22:00')
$ErrorActionPreference = 'Stop'

$taskName = '隨時資料庫-錄音轉逐字稿'
$script = Join-Path $PSScriptRoot 'run-transcribe.ps1'

$action = New-ScheduledTaskAction -Execute 'powershell.exe' `
    -Argument "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$script`""
$trigger = New-ScheduledTaskTrigger -Daily -At $At
$settings = New-ScheduledTaskSettingsSet `
    -StartWhenAvailable `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit (New-TimeSpan -Hours 4) `
    -MultipleInstances IgnoreNew
# 只在使用者登入時執行:G: 槽是 Drive for desktop 掛載在使用者工作階段裡的,沒登入時根本看不到。
# StartWhenAvailable 讓 22:00 時電腦沒開的話,下次開機登入後補跑。
$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited

Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Settings $settings `
    -Principal $principal -Description '隨時資料庫:把雲端硬碟裡新的上課錄音用本機 Whisper 轉成逐字稿(local/transcribe.py)' `
    -Force | Out-Null
Write-Host "已註冊工作排程:$taskName,每天 $At 執行 $script"
