# 安全重建（ADR-206）：平台在跑业务时用它，不打断正在做的事。双击根目录的“安全重建.cmd”。
#   0. 拉取最新代码（ADR-237）：git fetch + 只快进合并 origin/main。拉不下来就说明原因并停下，不用旧代码重建。
#   0b. 错开测试（ADR-256）：这台电脑上正在跑 CI 就先等它跑完（平台照常工作，不排队）。两样挤在一起时停机从约 32 秒变成 130 秒。
#   1. 等空闲：平台进入“等待重建”（不开始新的任务、回答、机器上的工作；正在做的做完），每个页面顶部有横幅。
#      等的是：Agent 任务、正在写的回答 / 头脑风暴发言、终端里的 Agent、有人开着的终端、机器预约时间。
#   2. 备份数据库（backups\auto\db-<时间>-pre-rebuild.dump）。
#   3. 先构建新镜像，旧版本照常服务；建好了才切换（停机通常不到一分钟）。
#   4. 自查：接口、数据库迁移、worker、网页。
#   5. 没通过就自动退回上一版镜像；只有这次跑了数据库迁移时才恢复重建前的数据库（恢复前另存一份当时的数据库）。
# 参数：
#   -WaitMinutes 60   最多等多久空闲（默认 60 分钟；到时间没空下来就不重建，什么都不动）
#   -NoWait           不等空闲直接重建（会打断正在做的事，只在紧急时用）
#   -WaitCiMinutes 40 最多等 CI 多久（默认 40 分钟；到时间还在跑就照常重建，只是慢一些）
#   -NoPull           不拉取，用这台电脑上现有的代码重建（断网时，或者就是要重建本地改动）
# 退出码：0 完成；1 构建失败（没切换，旧版本照常）；2 没等到空闲或被取消（没重建）；
#         3 新版本自查没过，已退回上一版；4 退回也没成功（看日志，发给 Claude）；5 没拉到最新代码（没重建）
# 日志：%LOCALAPPDATA%\AIOps\safe-rebuild.log；结果也会出现在面板“设置 → 安全重建”并推送到手机。
param([int]$WaitMinutes = 60, [int]$WaitCiMinutes = 40, [switch]$NoWait, [switch]$NoPull)
$ErrorActionPreference = 'Continue'
# 不画下载进度条：在中文窗口里它会把第三行起的字写成两遍、换行弄乱（ADR-243）
$ProgressPreference = 'SilentlyContinue'
$Root = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
Set-Location $Root
$DataDir = if ($env:LOCALAPPDATA) { Join-Path $env:LOCALAPPDATA 'AIOps' } else { Join-Path $Root 'backups' }
New-Item -ItemType Directory -Force -Path $DataDir | Out-Null
$LogFile = Join-Path $DataDir 'safe-rebuild.log'
$Started = Get-Date
$RunLog = New-Object Collections.Generic.List[string]

function Say([string]$text, [string]$color = '') {
  $line = "[{0}] {1}" -f (Get-Date -Format 'HH:mm:ss'), $text
  Add-Content -Path $LogFile -Value ("{0} {1}" -f (Get-Date -Format 'yyyy-MM-dd'), $line) -Encoding UTF8
  $RunLog.Add($line)
  if ($color) { Write-Host $line -ForegroundColor $color } else { Write-Host $line }
}

# 同一时间只跑一个（双击两次、和自动升级同时）
$lockPath = Join-Path $DataDir 'safe-rebuild.lock'
try { $lock = [IO.File]::Open($lockPath, 'OpenOrCreate', 'ReadWrite', 'None') }
catch { Write-Host '安全重建已经在另一个窗口里运行了。' -ForegroundColor Yellow; exit 2 }

docker info *> $null
if ($LASTEXITCODE -ne 0) { Say '没有检测到 Docker，请先启动 Docker Desktop。' 'Red'; exit 1 }

# ---- 0. 拉取最新代码（ADR-237）。平台这时照常运行，还什么都没动
# 不叫 Git：PowerShell 不分大小写，函数 Git 会挡住 git 命令本身
function RunGit([string[]]$a) {
  $out = & git.exe @a 2>&1
  return @{ code = $LASTEXITCODE; out = (($out | ForEach-Object { [string]$_ }) -join "`n").Trim() }
}

function PullStop([string]$why, [string]$fix, [string]$detail = '') {
  Say "没拉到最新代码，这次不重建（平台照常运行）：$why" 'Red'
  Say "怎么办：$fix" 'Yellow'
  if ($detail) { Say "git 的原话：$detail" }
  Say '不想拉取、就用这台电脑上现有的代码重建：安全重建.cmd -NoPull'
  exit 5
}

function PullLatest() {
  # 返回 $true = 代码更新了
  if (-not (Get-Command git.exe -ErrorAction SilentlyContinue)) { PullStop '这台电脑上找不到 git。' '装好 Git for Windows 后再双击一次。' }
  $b = RunGit @('rev-parse', '--abbrev-ref', 'HEAD')
  if ($b.code -ne 0) { PullStop '这个文件夹读不出 git 信息。' '把这个窗口截图发给 Claude。' $b.out }
  if ($b.out -ne 'main') { PullStop "现在在分支 $($b.out) 上，不在 main。" '先运行 git switch main，再双击一次。' }
  Say '拉取最新代码 ...'
  # 一分钟几乎没有数据就放弃，不让窗口一直停在这里
  $f = RunGit @('-c', 'http.lowSpeedLimit=1000', '-c', 'http.lowSpeedTime=60', 'fetch', '-q', 'origin', 'main')
  if ($f.code -ne 0) { PullStop '连不上 GitHub（断网，或 GitHub 登录过期）。' '检查网络后再双击一次；还不行就在这个文件夹里运行 git pull，按提示登录。' $f.out }
  $old = (RunGit @('rev-parse', 'HEAD')).out
  $new = (RunGit @('rev-parse', 'origin/main')).out
  $dirty = (RunGit @('-c', 'core.quotepath=false', 'status', '--porcelain', '--untracked-files=no')).out
  if ($dirty) {
    Say '注意：这台电脑上有没提交的本地改动，会一起建进新版本：' 'Yellow'
    foreach ($l in ($dirty -split "`n" | Select-Object -First 10)) { Say "  $($l.Trim())" }
  }
  & git.exe merge-base --is-ancestor HEAD origin/main 2>$null
  if ($LASTEXITCODE -ne 0) {
    PullStop '这台电脑的 main 上有 GitHub 上没有的提交。' '把这个窗口截图发给 Claude，先处理这些提交。' (RunGit @('log', '--oneline', '-5', 'origin/main..HEAD')).out
  }
  if ($old -eq $new) { Say "代码已经是最新（$($new.Substring(0, 7))）。"; return $false }
  # 只快进：不产生合并提交；本地改动和新代码碰到同一个文件时 git 会拒绝，什么都不改
  $m = RunGit @('merge', '--ff-only', '-q', 'origin/main')
  if ($m.code -ne 0) { PullStop '本地文件和新代码冲突，或者有文件正被别的程序占用。' '把这个窗口截图发给 Claude；本地改动没有被覆盖。' $m.out }
  $subjects = @((RunGit @('log', '--format=%s', "$old..$new")).out -split "`n")
  Say ("代码已更新 {0} → {1}，{2} 个新提交：" -f $old.Substring(0, 7), $new.Substring(0, 7), $subjects.Count) 'Green'
  foreach ($l in ($subjects | Select-Object -First 10)) { Say "  - $l" }
  if ($subjects.Count -gt 10) { Say "  - 还有 $($subjects.Count - 10) 个" }
  return $true
}

if (-not $NoPull) {
  if (PullLatest) {
    # 这个脚本自己也可能刚被更新：PowerShell 开始时已经把旧版整个读进内存，所以重新启动一次，后面都用新版的步骤
    $lock.Dispose()
    $again = @('-WaitMinutes', "$WaitMinutes", '-WaitCiMinutes', "$WaitCiMinutes", '-NoPull')
    if ($NoWait) { $again += '-NoWait' }
    & powershell.exe -NoProfile -ExecutionPolicy Bypass -File $PSCommandPath @again
    exit $LASTEXITCODE
  }
}

function EnvValue([string]$name, [string]$default) {
  $line = Get-Content .env -ErrorAction SilentlyContinue | Where-Object { $_ -match "^$name=" } | Select-Object -Last 1
  if ($line) { return $line.Split('=', 2)[1].Trim() } else { return $default }
}
$Port = EnvValue 'WEB_PORT' '8080'
$PgUser = EnvValue 'POSTGRES_USER' 'aiops'
$PgDb = EnvValue 'POSTGRES_DB' 'aiops'
$Base = "http://127.0.0.1:$Port"

function Running() { return @(docker compose ps --status running --services 2>$null) }

# ---- 平台没在运行：没有要保护的业务，直接按原来的方式构建启动
if (-not ((Running) -contains 'api')) {
  Say '平台现在没在运行，直接构建并启动（rebuild.ps1）...'
  & powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $Root 'scripts\rebuild.ps1')
  exit $LASTEXITCODE
}

& powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $Root 'scripts\rebuild.ps1') -Prepare
if ($LASTEXITCODE -ne 0) { Say '准备步骤（数据卷 / .env）没通过，没有重建。' 'Red'; exit 1 }

# ---- 和平台说话：用自动升级程序的令牌（平台启动时写在 projects\.aiops-upgrader.json）
$cfgPath = Join-Path $Root 'projects\.aiops-upgrader.json'
$Token = ''
if (Test-Path $cfgPath) { $Token = (Get-Content $cfgPath -Raw -Encoding UTF8 | ConvertFrom-Json).token }
$Headers = @{ Authorization = "Bearer $Token" }

function Api([string]$path, $body, [int]$tries = 1) {
  # 返回 @{ code = HTTP 状态（0 = 连不上）; data = 回答 }
  for ($i = 1; $i -le $tries; $i++) {
    try {
      $bytes = [Text.Encoding]::UTF8.GetBytes(($body | ConvertTo-Json -Depth 5 -Compress))
      $r = Invoke-WebRequest -UseBasicParsing -Method Post -Uri "$Base/api/v1/upgrader$path" -Headers $Headers `
        -Body $bytes -ContentType 'application/json; charset=utf-8' -TimeoutSec 20
      # Windows PowerShell 5.1 把没写 charset 的回答当 Latin-1：自己按 UTF-8 读
      $text = [Text.Encoding]::UTF8.GetString($r.RawContentStream.ToArray())
      return @{ code = [int]$r.StatusCode; data = ($text | ConvertFrom-Json) }
    } catch {
      $code = 0
      if ($_.Exception.Response) { $code = [int]$_.Exception.Response.StatusCode }
      if ($i -eq $tries -or $code -eq 404 -or $code -eq 401) { return @{ code = $code; data = $null } }
      Start-Sleep -Seconds 5
    }
  }
}

function Healthy([int]$seconds) {
  $until = (Get-Date).AddSeconds($seconds)
  while ((Get-Date) -lt $until) {
    try { Invoke-WebRequest -UseBasicParsing -TimeoutSec 3 "$Base/api/v1/health" | Out-Null; return $true }
    catch { Start-Sleep -Seconds 1 }
  }
  return $false
}

function Psql([string]$sql) {
  $out = docker compose exec -T db psql -U $PgUser -d $PgDb -tAc $sql 2>$null
  if ($LASTEXITCODE -ne 0) { return $null }
  return (($out | Out-String).Trim())
}

$DrainOn = $false
function EndDrain() {
  if ($script:DrainOn) { Api '/drain' @{ on = $false } 6 | Out-Null; $script:DrainOn = $false }
}

function Report([bool]$ok, [string]$stage, [string]$message, [bool]$rolledBack, [bool]$dbRestored) {
  $secs = ((Get-Date) - $Started).TotalSeconds
  $body = @{ ok = $ok; stage = $stage; message = $message; rolled_back = $rolledBack; db_restored = $dbRestored;
             waited_s = [math]::Round($script:WaitedS, 1); downtime_s = [math]::Round($script:DowntimeS, 1);
             duration_s = [math]::Round($secs, 1); log = ($RunLog -join "`n") }
  if ($Token) { Api '/rebuild-report' $body 12 | Out-Null }
}
$WaitedS = 0.0
$DowntimeS = 0.0

# ---- 1. 等空闲
function WaitQuiet([int]$minutes) {
  # 返回 'quiet' / 'timeout' / 'cancelled'
  $deadline = (Get-Date).AddMinutes($minutes)
  $last = ''
  while ($true) {
    if ($script:Mode -eq 'drain') {
      $r = Api '/drain' @{ on = $true; renew = $true; minutes = 15; stage = 'waiting' } 3
      if ($r.code -ne 200) { Say "问不到平台（HTTP $($r.code)），先不重建。" 'Red'; return 'cancelled' }
      if (-not $r.data.active) { Say '等待被取消了（在页面横幅上点了“取消等待”，或者过期了），这次不重建。' 'Yellow'; return 'cancelled' }
      $script:DrainOn = $true
      $items = @($r.data.waiting | ForEach-Object { $_.text })
    } else {
      $n = Psql "select (select count(*) from jobs where status='running') + (select count(*) from conversation_messages where status in ('running','machine'))"
      $items = @()
      if ($null -eq $n) { Say '查不了数据库里有没有活在跑，先不重建。' 'Red'; return 'cancelled' }
      if ([int]$n -gt 0) { $items = @("还有 $n 个任务 / 回答在跑") }
    }
    if ($items.Count -eq 0) { return 'quiet' }
    $now = ($items -join '；')
    if ($now -ne $last) {
      Say ("等这些做完再重建（最多再等 {0:N0} 分钟）：" -f ($deadline - (Get-Date)).TotalMinutes) 'Yellow'
      foreach ($t in $items) { Say "  - $t" }
      $last = $now
    }
    if ((Get-Date) -ge $deadline) {
      Say "等了 $minutes 分钟还没空下来，这次不重建（什么都没动）。空闲时再双击，或者用 -WaitMinutes 等更久。" 'Red'
      return 'timeout'
    }
    Start-Sleep -Seconds 10
  }
}

# ---- 0b. 错开 CI（ADR-256）：在“等待重建”之前等，所以这段时间平台照常开始新的任务
function WaitCi([int]$minutes) {
  $deadline = (Get-Date).AddMinutes($minutes)
  $last = ''
  while ($true) {
    $r = Api '/ci-busy' @{} 2
    if ($r.code -ne 200) { return }   # 旧版本没有这个接口，或者问不到：不等，后面的步骤照旧
    if (-not $r.data.busy) { if ($last) { Say '测试跑完了。' 'Green' }; return }
    $now = (@($r.data.running | ForEach-Object { $_.text }) -join '；')
    if ((Get-Date) -ge $deadline) { Say "等了 $minutes 分钟测试还在跑，不再等，照常重建（停机会长一些）：$now" 'Yellow'; return }
    if ($now -ne $last) {
      Say ("先等测试跑完再重建（最多再等 {0:N0} 分钟，平台照常工作）：{1}" -f ($deadline - (Get-Date)).TotalMinutes, $now) 'Yellow'
      $last = $now
    }
    Start-Sleep -Seconds 20
  }
}
if (-not $NoWait) { WaitCi $WaitCiMinutes }

$Mode = 'drain'
$probe = Api '/drain' @{ on = $true; minutes = 15; stage = 'waiting'; reason = '安全重建：等正在做的做完再重建' } 3
if ($probe.code -eq 200) {
  $DrainOn = $true
} elseif ($probe.code -eq 404 -or $probe.code -eq 401 -or -not $Token) {
  # 现在跑的是还不认识安全重建的旧版本（第一次用会这样）：只能看数据库里有没有活在跑，挡不住新开始的活
  $Mode = 'look'
  Say '现在运行的版本还不支持“等待重建”（第一次用会这样）：只检查有没有任务 / 回答在跑，新的活挡不住。' 'Yellow'
} else {
  Say "连不上平台 $Base（HTTP $($probe.code)），没有重建。" 'Red'
  exit 2
}

Say '安全重建开始：先等正在做的事做完，新的任务和提问会排队，重建完自动开始。'
$t0 = Get-Date
if (-not $NoWait) {
  $quiet = WaitQuiet $WaitMinutes
  if ($quiet -ne 'quiet') { EndDrain; Report $false 'waiting' '没等到空闲，没有重建' $false $false; exit 2 }
} else {
  Say '用了 -NoWait：不等正在做的事，直接重建（会被打断的任务重启后自动重做）。' 'Yellow'
}
$WaitedS = ((Get-Date) - $t0).TotalSeconds
Say ("已经空闲（等了 {0:N0} 秒）。" -f $WaitedS) 'Green'

# ---- 2. 备份数据库
if ($DrainOn) { Api '/drain' @{ on = $true; renew = $true; minutes = 30; stage = 'backup' } 3 | Out-Null }
Say '备份数据库到 backups\auto ...'
New-Item -ItemType Directory -Force -Path 'backups\auto' | Out-Null
docker compose up -d db-backup | Out-Null
$before = Get-Date
docker compose exec -T db-backup sh -c "tr -d '\r' < /opt/aiops/db-autobackup.sh | sh -s once pre-rebuild"
$bcode = $LASTEXITCODE
$Backup = Get-ChildItem 'backups\auto\db-*-pre-rebuild.dump' -ErrorAction SilentlyContinue |
  Where-Object { $_.LastWriteTime -ge $before.AddSeconds(-5) } | Sort-Object LastWriteTime -Descending | Select-Object -First 1
if ($bcode -ne 0 -or -not $Backup) {
  Say '备份失败，没有重建（旧版本照常运行）。查看：docker compose logs db db-backup' 'Red'
  EndDrain; Report $false 'backup' '数据库备份失败，没有重建' $false $false; exit 1
}
Say "备份好了：$($Backup.Name)"

# ---- 记下现在的版本：镜像和数据库迁移版本，退回时用
$OldRev = Psql 'select version_num from alembic_version'
$Images = @{}
$Missing = New-Object Collections.Generic.List[string]
foreach ($svc in 'api', 'web') {
  $keep = if ($svc -eq 'api') { 'aiops-centre-backend:rollback' } else { 'aiops-centre-web:rollback' }
  $cid = @(docker compose ps -q $svc 2>$null) | Select-Object -First 1
  if (-not $cid) { $Missing.Add("$svc（没有在运行的容器）"); continue }
  $id = ([string](docker inspect -f '{{.Image}}' $cid 2>$null)).Trim()
  $name = ([string](docker inspect -f '{{.Config.Image}}' $cid 2>$null)).Trim()
  if (-not $name) { $Missing.Add("$svc（读不到镜像名）"); continue }
  # 先按容器正在用的镜像 ID 另存。Docker Desktop 的 containerd 镜像存储里，这个 ID 有时不能直接拿来打标签
  # （"No such image: sha256:…"，12 月 14 日第一次实跑），这时按镜像名另存：构建前镜像名指的就是在跑的版本。
  $saved = $false
  if ($id) { docker tag $id $keep 2>$null | Out-Null; $saved = ($LASTEXITCODE -eq 0) }
  if (-not $saved) { docker tag $name $keep 2>$null | Out-Null; $saved = ($LASTEXITCODE -eq 0) }
  if ($saved) { docker image inspect $keep *> $null; $saved = ($LASTEXITCODE -eq 0) }
  if ($saved) { $Images[$svc] = @{ name = $name; keep = $keep } } else { $Missing.Add("$svc（$name）") }
}
if ($Missing.Count -gt 0) {
  # 存不下旧版本就没法自动退回：不冒这个险，什么都不动
  Say ("没能另存现在在跑的镜像：{0}。存不下就没法自动退回，这次不重建（什么都没动）。把这个窗口截图发给 Claude。" -f ($Missing -join '、')) 'Red'
  EndDrain; Report $false 'backup' "没能另存旧镜像（$($Missing -join '、')），没有重建" $false $false; exit 1
}
Say "现在的版本：数据库迁移 $OldRev；镜像已另存为 aiops-centre-backend:rollback、aiops-centre-web:rollback"

# ---- 3. 构建新镜像（旧版本照常服务）
if ($DrainOn) { Api '/drain' @{ on = $true; renew = $true; minutes = 90; stage = 'building' } 3 | Out-Null }
Say '构建新镜像（旧版本照常运行，可能要几分钟）...'
$out = docker compose build 2>&1
$code = $LASTEXITCODE
foreach ($l in ($out | Select-Object -Last 15)) { $RunLog.Add([string]$l) }
if ($code -ne 0) {
  $out | Select-Object -Last 30 | ForEach-Object { Write-Host $_ }
  Say '构建失败：没有切换，旧版本照常运行。把上面的输出发给 Claude。' 'Red'
  EndDrain; Report $false 'build' '新镜像构建失败，没有切换' $false $false; exit 1
}
Say '新镜像建好了。'

# 构建期间如果又有了要等的（比如预约开始了），再等一下
if ($Mode -eq 'drain' -and -not $NoWait) {
  $quiet = WaitQuiet 30
  if ($quiet -ne 'quiet') { EndDrain; Report $false 'waiting' '新镜像已建好，但没等到空闲，没有切换' $false $false; exit 2 }
}

# ---- 4. 切换
if ($DrainOn) { Api '/drain' @{ on = $true; renew = $true; minutes = 30; stage = 'switching' } 3 | Out-Null }
Say '切换到新版本 ...'
$SwapAt = (Get-Date).ToUniversalTime()
docker compose up -d --no-build --remove-orphans
$upCode = $LASTEXITCODE
$ok = ($upCode -eq 0) -and (Healthy 180)
$DowntimeS = ((Get-Date).ToUniversalTime() - $SwapAt).TotalSeconds
$Problems = New-Object Collections.Generic.List[string]
if ($upCode -ne 0) { $Problems.Add('docker compose up 失败') }
elseif (-not $ok) { $Problems.Add('3 分钟内接口没有响应') }

# ---- 5. 自查
if ($ok) {
  Say ("新版本起来了（停机约 {0:N0} 秒），自查 ..." -f $DowntimeS)
  if ($DrainOn) { Api '/drain' @{ on = $true; renew = $true; minutes = 15; stage = 'checking' } 3 | Out-Null }
  $since = $SwapAt.AddSeconds(-5).ToString('o')
  $check = $null
  for ($i = 0; $i -lt 12; $i++) {   # worker 在 api 就绪后才启动，给它最多 2 分钟报到
    $r = Api '/selfcheck' @{ since = $since } 3
    $check = $r.data
    if ($r.code -eq 200 -and $check.ok) { break }
    Start-Sleep -Seconds 10
  }
  if ($null -eq $check) { $Problems.Add('新版本的自查接口没有回答') }
  else { foreach ($c in $check.checks) { if (-not $c.ok) { $Problems.Add($c.text) } else { Say "  ✓ $($c.text)" } } }
  try {
    $page = Invoke-WebRequest -UseBasicParsing -TimeoutSec 10 "$Base/"
    if ($page.StatusCode -ne 200) { $Problems.Add("网页返回 $($page.StatusCode)") } else { Say '  ✓ 网页能打开' }
  } catch { $Problems.Add("网页打不开：$($_.Exception.Message)") }
  $up = Running
  foreach ($svc in 'db', 'api', 'worker', 'web') { if (-not ($up -contains $svc)) { $Problems.Add("$svc 没在运行") } }
}

if ($Problems.Count -eq 0) {
  EndDrain
  Say ("安全重建完成：停机约 {0:N0} 秒，自查全部通过。排队的任务和提问现在开始。" -f $DowntimeS) 'Green'
  Report $true 'done' '' $false $false
  exit 0
}

# ---- 6. 没通过：退回上一版
foreach ($p in $Problems) { Say "  ✗ $p" 'Red' }
Say '新版本自查没通过，退回上一版 ...' 'Yellow'
if ($DrainOn) { Api '/drain' @{ on = $true; renew = $true; minutes = 30; stage = 'rollback' } 3 | Out-Null }
foreach ($svc in $Images.Keys) { docker tag $Images[$svc].keep $Images[$svc].name | Out-Null }
$NewRev = Psql 'select version_num from alembic_version'
$dbRestored = $false
$rolled = $false
if ($OldRev -and $NewRev -and $NewRev -ne $OldRev) {
  # 新版本改了数据库结构，旧版本可能读不了：先另存现在的数据库（切换后写进去的东西不会丢），再恢复重建前的备份
  Say "数据库迁移从 $OldRev 变成了 $NewRev：先另存现在的数据库，再恢复重建前的备份 $($Backup.Name)"
  docker compose exec -T db-backup sh -c "tr -d '\r' < /opt/aiops/db-autobackup.sh | sh -s once rollback-saved"
  $out = & powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $Root 'scripts\restore-db.ps1') $Backup.Name -Yes 2>&1
  foreach ($l in ($out | Select-Object -Last 10)) { $RunLog.Add([string]$l) }
  $dbRestored = ($LASTEXITCODE -eq 0)
  if (-not $dbRestored) { Say '恢复数据库报告了错误，见上面的输出。' 'Red' }
} else {
  docker compose up -d --no-build --remove-orphans
}
$rolled = Healthy 180
if ($rolled) { EndDrain }
$msg = '新版本自查没通过：' + ($Problems -join '；')
if ($rolled) {
  Say '已经退回上一版，平台照常运行。新版本的问题见上面，把这个窗口截图发给 Claude。' 'Yellow'
  Report $false 'check' $msg $true $dbRestored
  exit 3
}
Say '退回上一版后平台也没有响应。看 docker compose logs --tail=80 api，把这个窗口截图发给 Claude。' 'Red'
Report $false 'rollback' $msg $false $dbRestored
exit 4
