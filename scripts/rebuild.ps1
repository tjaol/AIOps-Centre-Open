# Windows PowerShell 版的安全重建：用它代替直接敲 `docker compose up -d --build`。
#   .\scripts\rebuild.ps1                 确认数据卷存在 -> 先备份数据库到 backups\auto -> 构建并启动
#   .\scripts\rebuild.ps1 -SkipBackup     不备份直接构建（不推荐）
# 第一次运行若提示“禁止运行脚本”，用：powershell -ExecutionPolicy Bypass -File .\scripts\rebuild.ps1
# 数据都在 Docker 卷里（见 docker-compose.yml），重建不会碰它们；这里的备份是多一层保险。
param([switch]$SkipBackup, [switch]$Prepare)
$ErrorActionPreference = 'Continue'
# 不画下载进度条：在中文窗口里它会把第三行起的字写成两遍、换行弄乱（ADR-243）
$ProgressPreference = 'SilentlyContinue'
Set-Location (Join-Path $PSScriptRoot '..')

docker info *> $null
if ($LASTEXITCODE -ne 0) { Write-Host '没有检测到 Docker，请先启动 Docker Desktop。' -ForegroundColor Red; exit 1 }

# 1. 数据卷（外部卷：compose 不会创建也不会删除它们，连 down -v 也删不掉）
docker volume inspect aiops-centre_pgdata *> $null
if ($LASTEXITCODE -ne 0) {
  $other = docker volume ls -q | Where-Object { $_ -match '_pgdata$' }
  if ($other -and -not $env:AIOPS_NEW_VOLUMES) {
    Write-Host "没有找到 aiops-centre_pgdata，但有别的数据库卷：$other" -ForegroundColor Red
    Write-Host '为了不在空数据库上启动，已停止。把截图发给 Claude；确认要新建空库：$env:AIOPS_NEW_VOLUMES=1 后再运行'
    exit 1
  }
}
foreach ($v in 'aiops-centre_pgdata', 'aiops-centre_workspaces', 'aiops-centre_codex-home', 'aiops-centre_claude-home') {
  docker volume inspect $v *> $null
  if ($LASTEXITCODE -ne 0) { docker volume create $v | Out-Null; Write-Host "已创建数据卷 $v" }
}
New-Item -ItemType Directory -Force -Path 'backups\auto' | Out-Null
# 新建项目时“浏览”选文件夹（ADR-125）：面板后台能看到 HOST_BROWSE_DIR，默认是你的用户目录。
# 想换成整个 D 盘等，在 .env 里改 HOST_BROWSE_DIR=D:\ 后再运行本脚本。
if (Test-Path .env) {
  $lines = @(Get-Content .env -Encoding UTF8)
  $browse = ($lines | Where-Object { $_ -match '^HOST_BROWSE_DIR=' } | Select-Object -Last 1)
  $browse = if ($browse) { $browse.Split('=', 2)[1] } else { '' }
  if (-not $browse) { $browse = $env:USERPROFILE }
  # “快速开始”（ADR-126）把项目文件夹建在本目录的 projects 下
  New-Item -ItemType Directory -Force -Path 'projects' | Out-Null
  $quick = (Resolve-Path 'projects').Path
  $lines = @($lines | Where-Object { $_ -notmatch '^(HOST_BROWSE_DIR|LOCAL_PROJECTS_HOST_PATH|QUICK_PROJECTS_HOST_PATH)=' })
  $lines += "HOST_BROWSE_DIR=$browse"
  $lines += "LOCAL_PROJECTS_HOST_PATH=$browse"
  $lines += "QUICK_PROJECTS_HOST_PATH=$quick"
  [IO.File]::WriteAllLines((Resolve-Path .env).Path, [string[]]$lines, (New-Object Text.UTF8Encoding $false))
}

if ($Prepare) { exit 0 }

# 2. 重建前备份数据库（数据库在跑时才需要）
$running = docker compose ps --status running --services 2>$null
if (-not $SkipBackup -and ($running -contains 'db')) {
  Write-Host '重建前先备份数据库到 backups\auto ...'
  docker compose up -d db-backup | Out-Null
  docker compose exec -T db-backup sh -c "tr -d '\r' < /opt/aiops/db-autobackup.sh | sh -s once pre-rebuild"
  if ($LASTEXITCODE -ne 0) {
    Write-Host '备份失败，没有继续构建。查看：docker compose logs db db-backup' -ForegroundColor Red
    Write-Host '（确实要跳过备份：.\scripts\rebuild.ps1 -SkipBackup）'
    exit 1
  }
}

# 3. 构建并启动
docker compose up -d --build --remove-orphans
if ($LASTEXITCODE -ne 0) { Write-Host '构建或启动失败：docker compose logs --tail=80 api' -ForegroundColor Red; exit 1 }

$port = 8080
$line = Get-Content .env -ErrorAction SilentlyContinue | Where-Object { $_ -match '^WEB_PORT=' } | Select-Object -Last 1
if ($line) { $port = $line.Split('=', 2)[1] }
Write-Host '等待服务就绪 ...'
for ($i = 0; $i -lt 180; $i++) {
  try { Invoke-WebRequest -UseBasicParsing -TimeoutSec 3 "http://127.0.0.1:$port/api/v1/health" | Out-Null
        Write-Host "已就绪：http://127.0.0.1:$port" -ForegroundColor Green; exit 0 } catch { Start-Sleep 1 }
}
Write-Host '3 分钟内没有就绪：docker compose logs --tail=80 api' -ForegroundColor Red; exit 1
