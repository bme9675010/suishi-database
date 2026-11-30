# 給 Windows 工作排程器呼叫的入口:用專屬 venv 執行 transcribe.py,參數原樣轉交。
# 手動執行也可以,例如:  .\run-transcribe.ps1 --dry-run
$ErrorActionPreference = 'Stop'
$home_ = if ($env:SUISHI_TRANSCRIBE_HOME) { $env:SUISHI_TRANSCRIBE_HOME } else { Join-Path $env:USERPROFILE '.suishi-transcribe' }
$python = Join-Path $home_ '.venv\Scripts\python.exe'
if (-not (Test-Path $python)) {
    Write-Error "找不到 $python,請先依照 local/README.md 建立 venv。"
    exit 2
}
$env:PYTHONIOENCODING = 'utf-8'
& $python (Join-Path $PSScriptRoot 'transcribe.py') @args
exit $LASTEXITCODE
