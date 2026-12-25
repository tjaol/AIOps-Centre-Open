# 手机访问（ADR-145）：一键开启 / 关闭“用手机打开指挥面板”。
# 走你自己的 Tailscale 私有网络（tailscale serve，自动 HTTPS），面板端口仍然只在本机，不上公网。
#   双击 手机访问-开启.cmd    或  .\scripts\phone-access.ps1 on
#   双击 手机访问-关闭.cmd    或  .\scripts\phone-access.ps1 off
#   .\scripts\phone-access.ps1 status
# 开启时依次检查：面板在运行 -> Tailscale 已安装（没装可自动装）-> 已登录 -> 口令够强（太弱可一键换）
# -> 打开 HTTPS 转发 -> 把手机地址告诉面板 -> 打开面板的“手机访问”页（那里有二维码）。
param([ValidateSet('on', 'off', 'status')][string]$Action = 'on')
$ErrorActionPreference = 'Continue'
# 不画下载进度条：在中文窗口里它会把第三行起的字写成两遍、换行弄乱（ADR-243）
$ProgressPreference = 'SilentlyContinue'
Set-Location (Join-Path $PSScriptRoot '..')

function Say([string]$m, [string]$c = 'Gray') { Write-Host $m -ForegroundColor $c }
function Ask([string]$q) { $a = Read-Host "$q (Y/n)"; return ($a -eq '' -or $a -match '^[yY]') }
function EnvGet([string]$name) {
  if (-not (Test-Path .env)) { return '' }
  $line = Get-Content .env -Encoding UTF8 | Where-Object { $_ -match "^$name=" } | Select-Object -Last 1
  if (-not $line) { return '' }
  return $line.Split('=', 2)[1].Trim().Trim('"').Trim("'")
}
function EnvSet([string]$name, [string]$value) {
  $lines = @(Get-Content .env -Encoding UTF8 | Where-Object { $_ -notmatch "^$name=" })
  $lines += "$name=$value"
  [IO.File]::WriteAllLines((Resolve-Path .env).Path, [string[]]$lines, (New-Object Text.UTF8Encoding $false))
}

$port = EnvGet 'WEB_PORT'; if (-not $port) { $port = '8080' }
$base = "http://127.0.0.1:$port"

function PanelUp { try { Invoke-WebRequest -UseBasicParsing -TimeoutSec 3 "$base/api/v1/health" | Out-Null; return $true } catch { return $false } }
function Report($url) {
  # 把手机地址告诉面板（关闭时报 null），面板“手机访问”页据此显示二维码。
  $body = [Text.Encoding]::UTF8.GetBytes((@{ url = $url } | ConvertTo-Json -Compress))
  try {
    Invoke-RestMethod -Method Put -Uri "$base/api/v1/phone-access" -TimeoutSec 10 -Body $body `
      -ContentType 'application/json; charset=utf-8' -Headers @{ Authorization = "Bearer $(EnvGet 'ADMIN_TOKEN')" } | Out-Null
    return $true
  } catch { return $false }
}
function FindTailscale {
  $cmd = Get-Command tailscale.exe -ErrorAction SilentlyContinue
  if ($cmd) { return $cmd.Source }
  foreach ($p in @("$env:ProgramFiles\Tailscale\tailscale.exe", "${env:ProgramFiles(x86)}\Tailscale\tailscale.exe")) {
    if ($p -and (Test-Path $p)) { return $p }
  }
  return $null
}
function TsStatus($ts) { try { return (& $ts status --json 2>$null | Out-String | ConvertFrom-Json) } catch { return $null } }
function PhoneUrl($st) { if ($st -and $st.Self -and $st.Self.DNSName) { return 'https://' + $st.Self.DNSName.TrimEnd('.').ToLower() } return $null }

$ts = FindTailscale

if ($Action -eq 'status') {
  if (-not $ts) { Say '没有安装 Tailscale：手机访问未开启。'; exit 0 }
  & $ts serve status
  Say ("手机地址：" + (PhoneUrl (TsStatus $ts)))
  exit 0
}

if ($Action -eq 'off') {
  if ($ts) { & $ts serve reset | Out-Null }
  if (PanelUp) { Report $null | Out-Null }
  Say '已关闭手机访问。手机再也打不开面板，电脑上照常用。要再开：双击 手机访问-开启.cmd' 'Green'
  exit 0
}

# ---------- 开启 ----------
Say '== 开启手机访问 ==' 'Cyan'

# 1. 面板要在运行
if (-not (PanelUp)) {
  Say "面板没有在运行（$base 打不开）。先运行 .\scripts\rebuild.ps1，等它显示“已就绪”，再双击一次本脚本。" 'Red'
  exit 1
}

# 2. Tailscale 已安装
if (-not $ts) {
  Say '第 1 步：这台电脑还没装 Tailscale（免费，用来让手机安全连到这台电脑）。' 'Yellow'
  if ((Get-Command winget -ErrorAction SilentlyContinue) -and (Ask '现在自动安装？')) {
    winget install --id Tailscale.Tailscale -e --accept-source-agreements --accept-package-agreements
    $ts = FindTailscale
  }
  if (-not $ts) {
    Start-Process 'https://tailscale.com/download/windows'
    Say '已打开下载页：下载安装 Tailscale，装好后再双击一次 手机访问-开启.cmd。' 'Yellow'
    exit 1
  }
}

# 3. 已登录 Tailscale
$st = TsStatus $ts
if (-not $st -or $st.BackendState -ne 'Running') {
  Say '第 2 步：登录 Tailscale。浏览器会打开登录页，用 Google / 微软 / Apple 账号都行。' 'Yellow'
  Say '         记住用的是哪个账号：手机上要用同一个账号登录。'
  & $ts up
  $st = TsStatus $ts
  if (-not $st -or $st.BackendState -ne 'Running') { Say '还没有登录成功。登录完成后再双击一次本脚本。' 'Red'; exit 1 }
}
$url = PhoneUrl $st
if (-not $url) { Say '读不到这台电脑在 Tailscale 里的名字。请在 Tailscale 后台打开 MagicDNS：https://login.tailscale.com/admin/dns' 'Red'; exit 1 }

# 4. 口令要够强（远程访问时默认口令 / 太短的口令不安全）
$tok = EnvGet 'ADMIN_TOKEN'
if ($tok -in @('', 'change-me', 'change-me-to-a-long-random-string') -or $tok.Length -lt 16) {
  Say '第 3 步：登录口令太弱，不适合从手机远程登录。' 'Yellow'
  if (Ask '自动换成一个新的长口令？（换完电脑上要用新口令重新登录一次）') {
    $bytes = New-Object byte[] 24
    [Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
    $new = -join ($bytes | ForEach-Object { $_.ToString('x2') })
    EnvSet 'ADMIN_TOKEN' $new
    Say '已写入 .env，正在重启面板让新口令生效（数据不受影响）...'
    docker compose up -d api worker | Out-Null
    Start-Sleep 5
    for ($i = 0; $i -lt 120 -and -not (PanelUp); $i++) { Start-Sleep 1 }
    try { Set-Clipboard -Value $new; Say '新口令已复制到剪贴板，电脑浏览器登录时直接粘贴（Ctrl+V）。' 'Green' } catch { }
    Say "新口令：$new"
  } else {
    Say '没有换口令。建议之后在面板“手机访问”页按提示再换。' 'Yellow'
  }
}

# 5. 打开 HTTPS 转发（只在你的 Tailscale 网络里可见，不上公网；绝不用 funnel）
Say '第 4 步：打开手机访问 ...' 'Yellow'
Say '  如果下面出现一个 https://login.tailscale.com/... 链接：按住 Ctrl 点它，在网页上点 Enable（只需一次），再回到这里。'
& $ts serve --bg $port
if ($LASTEXITCODE -ne 0) { Say '打开失败，把这个窗口截图发给 Claude。' 'Red'; exit 1 }

# 6. 告诉面板手机地址
if (-not (Report $url)) { Say '（面板还不认识手机访问功能：先运行 .\scripts\rebuild.ps1 更新面板。地址照样能用。）' 'Yellow' }

# 7. 电脑睡着手机就连不上
try {
  $vals = @(powercfg /query SCHEME_CURRENT SUB_SLEEP STANDBYIDLE | Select-String '0x[0-9a-fA-F]{8}' -AllMatches |
            ForEach-Object { $_.Matches } | ForEach-Object { $_.Value })
  if ($vals.Count -ge 2 -and [Convert]::ToInt32($vals[$vals.Count - 2], 16) -ne 0) {
    if (Ask '电脑插着电时会自动睡眠，睡着后手机就连不上。改成插电时不睡眠？') {
      powercfg /change standby-timeout-ac 0
      Say '已设置：插电时不睡眠（屏幕照常会关）。' 'Green'
    }
  }
} catch { }

Say ''
Say "已开启！手机地址：$url" 'Green'
Say '接下来在手机上（面板的“手机访问”页有二维码）：'
Say '  1. 装 Tailscale App，用和电脑同一个账号登录，打开连接开关'
Say '  2. 用手机相机扫面板上的二维码（或在浏览器打开上面的地址）'
Say '  3. 分享 -> 添加到主屏幕，以后像 App 一样点开'
Start-Process "$base/phone"
