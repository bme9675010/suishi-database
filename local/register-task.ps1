# 在 Windows 工作排程器註冊「每晚 22:00 錄音轉逐字稿」。重複執行會覆蓋同名工作(用來改時間也行)。
#   中午 12:00 是備援:晚上沒開電腦、22:00 沒跑到時補跑。
#   16:00 是給「待研究」影片的:當天中午後丟進來的影片連結,趕在 17:00 Claude 分析前下載轉好。
#   .\register-task.ps1                          # 預設 22:00 + 備援 12:00 + 影片 16:00
#   .\register-task.ps1 -At 21:30 -BackupAt 12:30 -MediaAt 16:30
#   Unregister-ScheduledTask -TaskName '隨時資料庫-錄音轉逐字稿' -Confirm:$false   # 移除
param([string]$At = '22:00', [string]$BackupAt = '12:00', [string]$MediaAt = '16:00')
$ErrorActionPreference = 'Stop'

$taskName = '隨時資料庫-錄音轉逐字稿'
$script = Join-Path $PSScriptRoot 'run-transcribe.ps1'
$launcher = Join-Path $PSScriptRoot 'run-hidden.vbs'

# 透過 wscript + run-hidden.vbs 啟動：直接跑 powershell.exe 即使 -WindowStyle Hidden 也會閃一下黑色視窗。
$action = New-ScheduledTaskAction -Execute 'wscript.exe' -Argument "`"$launcher`""
# 已經有逐字稿的錄音會被跳過,所以晚上已經轉完時,中午那次幾秒鐘就結束,不會重轉。
$triggers = @(
    (New-ScheduledTaskTrigger -Daily -At $At),
    (New-ScheduledTaskTrigger -Daily -At $BackupAt),
    (New-ScheduledTaskTrigger -Daily -At $MediaAt)
)
# StartWhenAvailable:排定時間電腦沒開的話,下次開機登入後補跑(三層保險:22:00 → 開機補跑 → 12:00)。
# 補跑完之後到了 12:00 還是會再觸發一次,但錄音都轉好了,幾秒就結束。
$settings = New-ScheduledTaskSettingsSet `
    -StartWhenAvailable `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit (New-TimeSpan -Hours 4) `
    -MultipleInstances IgnoreNew
# 只在使用者登入時執行:G: 槽是 Drive for desktop 掛載在使用者工作階段裡的,沒登入時根本看不到。
$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited

Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $triggers -Settings $settings `
    -Principal $principal -Description '隨時資料庫:把雲端硬碟裡新的上課錄音、待研究影片用本機 Whisper 轉成逐字稿(local/transcribe.py)' `
    -Force | Out-Null
Write-Host "已註冊工作排程:$taskName,每天 $At(備援 $BackupAt、待研究影片 $MediaAt)執行 $script"
