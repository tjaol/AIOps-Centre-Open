# Windows PowerShell：从自动备份恢复数据库（只恢复数据库，不动工作区和登录）。
#   .\scripts\restore-db.ps1                 列出 backups\auto 里的备份（最新在前）
#   .\scripts\restore-db.ps1 <文件名> -Yes   用这个备份替换当前数据库
# 完整恢复（数据库 + 工作区）用 Git Bash：./scripts/restore.sh backups/<时间> --yes
param([string]$File, [switch]$Yes)
$ErrorActionPreference = 'Continue'
Set-Location (Join-Path $PSScriptRoot '..')

if (-not $File) {
  Get-ChildItem 'backups\auto\db-*.dump' -ErrorAction SilentlyContinue | Sort-Object Name -Descending |
    Format-Table Name, @{ n = '大小(KB)'; e = { [math]::Round($_.Length / 1KB) } }, LastWriteTime -AutoSize
  Write-Host '恢复：.\scripts\restore-db.ps1 <文件名> -Yes'
  exit 0
}
$name = Split-Path $File -Leaf
if (-not (Test-Path (Join-Path 'backups\auto' $name))) { Write-Host "backups\auto 里没有 $name" -ForegroundColor Red; exit 1 }
if (-not $Yes) { Write-Host "这会用 $name 替换当前数据库。确认请加 -Yes 再运行。"; exit 1 }

$db = 'aiops'
$line = Get-Content .env -ErrorAction SilentlyContinue | Where-Object { $_ -match '^POSTGRES_DB=' } | Select-Object -Last 1
if ($line) { $db = $line.Split('=', 2)[1] }

Write-Host '停止 api / worker / web ...'
docker compose stop api worker web
docker compose up -d db db-backup | Out-Null
Write-Host "恢复数据库：$name"
docker compose exec -T db-backup pg_restore -d $db --clean --if-exists --no-owner "/backups/$name"
$rc = $LASTEXITCODE
docker compose up -d
if ($rc -ne 0) { Write-Host 'pg_restore 报告了错误，请看上面的输出。' -ForegroundColor Yellow; exit 1 }
Write-Host '恢复完成。' -ForegroundColor Green
