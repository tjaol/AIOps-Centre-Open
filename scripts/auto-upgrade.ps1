# 自动升级（ADR-186）：合并到 main 之后，在这台电脑上自动备份、拉代码、重建、自检；失败就退回原来的代码和数据库。
#   双击“自动升级.cmd”                     安装：每 10 分钟在后台（不开窗口）检查一次
#   .\scripts\auto-upgrade.ps1 -Once        现在检查一次（计划任务就是这样调用的）
#   .\scripts\auto-upgrade.ps1 -Log         看日志
#   .\scripts\auto-upgrade.ps1 -Uninstall   卸载（不再自动检查）
# 要不要升级由面板决定：设置页“自动升级”开关（默认关）、没有 Agent 任务在跑、这个版本没失败过。
# 日志：%LOCALAPPDATA%\AIOps\auto-upgrade.log
param([switch]$Once, [switch]$Install, [switch]$Uninstall, [switch]$Log)
$ErrorActionPreference = 'Continue'
# 不画下载进度条：在中文窗口里它会把第三行起的字写成两遍、换行弄乱（ADR-243）
$ProgressPreference = 'SilentlyContinue'
$Root = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
Set-Location $Root
$Data = Join-Path $env:LOCALAPPDATA 'AIOps'
New-Item -ItemType Directory -Force -Path $Data | Out-Null
$LogFile = Join-Path $Data 'auto-upgrade.log'
$TaskName = 'AIOps-auto-upgrade'

function Say([string]$text) {
  $line = "[{0}] {1}" -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $text
  Add-Content -Path $LogFile -Value $line -Encoding UTF8
  Write-Host $line
}

if ($Log) {
  if (-not (Test-Path $LogFile)) { Write-Host "还没有日志：$LogFile"; exit 0 }
  Get-Content $LogFile -Tail 60 -Wait -Encoding UTF8
  exit 0
}

if ($Uninstall) {
  schtasks /Delete /TN $TaskName /F 2>$null | Out-Null
  Write-Host '已卸载：不再自动检查升级。' -ForegroundColor Green
  exit 0
}

if ($Install) {
  $vbs = Join-Path $Data 'auto-upgrade-hidden.vbs'
  $ps1 = Join-Path $Root 'scripts\auto-upgrade.ps1'
  # 隐藏窗口运行（和本机 CI 一样，ADR-174），所以每 10 分钟不会闪一个窗口
  $cmd = 'powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File ""' + $ps1 + '"" -Once'
  $text = 'CreateObject("WScript.Shell").Run "' + $cmd + '", 0, False'
  [IO.File]::WriteAllText($vbs, $text, (New-Object Text.UnicodeEncoding $false, $true))
  schtasks /Create /TN $TaskName /SC MINUTE /MO 10 /TR "wscript.exe //nologo `"$vbs`"" /F | Out-Null
  if ($LASTEXITCODE -ne 0) { Write-Host '没能创建计划任务，请把这个窗口截图发给 Claude。' -ForegroundColor Red; exit 1 }
  Write-Host '已安装：每 10 分钟在后台检查一次有没有新版本。' -ForegroundColor Green
  Write-Host '真正升级还要在面板“设置”页打开“自动升级”开关（默认关）。'
  Write-Host "看日志：.\scripts\auto-upgrade.ps1 -Log    日志文件：$LogFile"
  Write-Host '卸载：.\scripts\auto-upgrade.ps1 -Uninstall'
  & $PSCommandPath -Once
  exit 0
}

# ---- 一次检查（-Once，也是默认） ----
# 同一时间只跑一个：重建可能超过 10 分钟，下一次计划任务来了就直接退出
$lockPath = Join-Path $Data 'auto-upgrade.lock'
try { $lock = [IO.File]::Open($lockPath, 'OpenOrCreate', 'ReadWrite', 'None') } catch { exit 0 }
if ((Test-Path $LogFile) -and (Get-Item $LogFile).Length -gt 2MB) {
  Move-Item -Force $LogFile "$LogFile.old"
}

$port = 8080
$line = Get-Content .env -ErrorAction SilentlyContinue | Where-Object { $_ -match '^WEB_PORT=' } | Select-Object -Last 1
if ($line) { $port = $line.Split('=', 2)[1].Trim() }
$Base = "http://127.0.0.1:$port"
$cfgPath = Join-Path $Root 'projects\.aiops-upgrader.json'
if (-not (Test-Path $cfgPath)) { Say "没找到 $cfgPath：平台还没启动过新版本，下次再看。"; exit 0 }
$cfg = Get-Content $cfgPath -Raw -Encoding UTF8 | ConvertFrom-Json
$Headers = @{ Authorization = "Bearer $($cfg.token)" }
$Api = $Base + $cfg.api

function Call([string]$path, $body, [int]$tries = 1) {
  for ($i = 1; $i -le $tries; $i++) {
    try {
      $json = $body | ConvertTo-Json -Depth 5 -Compress
      $bytes = [Text.Encoding]::UTF8.GetBytes($json)
      $r = Invoke-WebRequest -UseBasicParsing -Method Post -Uri ($Api + $path) -Headers $Headers -Body $bytes `
        -ContentType 'application/json; charset=utf-8' -TimeoutSec 30
      # Windows PowerShell 5.1 decodes a reply without charset as Latin-1: read the bytes as UTF-8 ourselves
      return ([Text.Encoding]::UTF8.GetString($r.RawContentStream.ToArray()) | ConvertFrom-Json)
    } catch {
      if ($i -eq $tries) { throw }
      Start-Sleep -Seconds 10
    }
  }
}

# 不叫 Git：PowerShell 不分大小写，函数 Git 会挡住 git 命令本身
function RunGit([string[]]$a) { $out = & git.exe @a 2>&1; return @{ code = $LASTEXITCODE; out = ($out -join "`n") } }

$branch = (RunGit @('rev-parse', '--abbrev-ref', 'HEAD')).out.Trim()
$fetch = RunGit @('fetch', '-q', 'origin', 'main')
if ($fetch.code -ne 0) { Say "git fetch 失败（没网或没登录 GitHub）：$($fetch.out)"; exit 0 }
$head = (RunGit @('rev-parse', 'HEAD')).out.Trim()
$target = (RunGit @('rev-parse', 'origin/main')).out.Trim()
$behind = [int](RunGit @('rev-list', '--count', "HEAD..origin/main")).out.Trim()
$dirty = [bool]((RunGit @('status', '--porcelain', '--untracked-files=no')).out.Trim())
# 不在 main 上，或者有 main 上没有的本地提交：都当成“有本地改动”，不自动覆盖
& git.exe merge-base --is-ancestor HEAD origin/main 2>$null
if ($LASTEXITCODE -ne 0 -or $branch -ne 'main') { $dirty = $true }

try {
  $answer = Call '/check' @{ host = $env:COMPUTERNAME; head = $head; target = $target; behind = $behind; dirty = $dirty }
} catch {
  Say "连不上平台 $Base（平台没在运行？）：$($_.Exception.Message)"
  exit 0
}
# 本地改动由这台电脑自己再挡一次：平台说可以也不覆盖
if ($dirty -and $answer.go) { $answer = @{ go = $false; reason = '电脑上的代码有本地改动，没有自动升级' } }
if (-not $answer.go) {
  $last = Join-Path $Data 'auto-upgrade.last'
  $prev = if (Test-Path $last) { Get-Content $last -Raw -Encoding UTF8 } else { '' }
  if ($prev -ne $answer.reason) { Say "不升级：$($answer.reason)"; Set-Content $last $answer.reason -Encoding UTF8 -NoNewline }
  exit 0
}

# ---- 升级 ----
$started = Get-Date
$runLog = New-Object Collections.Generic.List[string]
function Step([string]$text) { Say $text; $runLog.Add($text) }
Step "开始升级：$($head.Substring(0,8)) → $($target.Substring(0,8))（$($answer.reason)）"

function Finish([bool]$ok, [string]$stage, [string]$message, [bool]$rolledBack) {
  $secs = ((Get-Date) - $started).TotalSeconds
  $body = @{ ok = $ok; from_sha = $head; to_sha = $target; stage = $stage; message = $message;
             rolled_back = $rolledBack; duration_s = [math]::Round($secs, 1); log = ($runLog -join "`n") }
  try { Call '/report' $body 18 | Out-Null } catch { Say "结果没能交给平台：$($_.Exception.Message)" }
  Say ($(if ($ok) { "升级完成，用时 {0:N0} 秒" -f $secs } else { "升级失败（$stage）：$message" }))
  Remove-Item (Join-Path $Data 'auto-upgrade.last') -ErrorAction SilentlyContinue
}

function Rebuild([string[]]$extra) {
  $out = & powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $Root 'scripts\rebuild.ps1') @extra 2>&1
  $code = $LASTEXITCODE
  foreach ($l in ($out | Select-Object -Last 40)) { $runLog.Add([string]$l) }
  return $code
}

$merge = RunGit @('merge', '--ff-only', '-q', 'origin/main')
if ($merge.code -ne 0) {
  $runLog.Add($merge.out)
  Finish $false 'pull' "拉取代码失败：$($merge.out)" $false
  exit 1
}
Step '代码已更新，开始备份数据库并重建（rebuild.ps1）...'
$code = Rebuild @()
if ($code -eq 0) {
  try {
    Invoke-WebRequest -UseBasicParsing -TimeoutSec 10 "$Base/api/v1/health" | Out-Null
    Finish $true 'done' '' $false
    exit 0
  } catch { $code = 99; Step "重建后自检失败：$($_.Exception.Message)" }
}

# ---- 退回：原来的代码 + 重建前的数据库备份 ----
Step "重建失败（exit $code），退回到 $($head.Substring(0,8))"
$backup = Get-ChildItem 'backups\auto\db-*-pre-rebuild.dump' -ErrorAction SilentlyContinue |
  Where-Object { $_.LastWriteTime -ge $started.AddMinutes(-1) } | Sort-Object LastWriteTime -Descending | Select-Object -First 1
$reset = RunGit @('reset', '--keep', $head)
$rolled = $false
if ($reset.code -ne 0) {
  Step "代码没能退回：$($reset.out)"
} else {
  $code2 = Rebuild @('-SkipBackup')
  if ($code2 -eq 0 -and $backup) {
    Step "恢复重建前的数据库备份 $($backup.Name)"
    $out = & powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $Root 'scripts\restore-db.ps1') $backup.Name -Yes 2>&1
    foreach ($l in ($out | Select-Object -Last 20)) { $runLog.Add([string]$l) }
    $rolled = ($LASTEXITCODE -eq 0)
  } elseif ($code2 -eq 0) {
    Step '没有找到这次的数据库备份（数据库可能没在运行），只退回了代码'
    $rolled = $true
  } else {
    Step "退回后的重建也失败了（exit $code2）：docker compose logs --tail=80 api"
  }
}
Finish $false 'rebuild' "新版本重建或自检没通过（exit $code）" $rolled
exit 1
