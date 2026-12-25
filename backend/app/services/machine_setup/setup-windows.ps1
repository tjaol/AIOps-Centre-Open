# AI Ops Centre：把这台 Windows 电脑接入平台的「算力」（ADR-201），接法 SSH。
# 由平台「算力」页的一行命令下载运行，要在「以管理员身份运行」的 PowerShell 里粘贴：
#   irm <平台地址>/api/m/<接入码> | iex
# 它会：确认 Tailscale 已登录 -> 打开 Windows 自带的 OpenSSH 服务（开机自启，默认 shell 设成 PowerShell）
# -> 只允许 Tailscale 地址连 22 端口 -> 装上平台的公钥 -> 把机器信息报给平台。可以重复运行。
$ErrorActionPreference = 'Stop'
# No progress bar: it doubles Chinese text already in the window (ADR-243)
$ProgressPreference = 'SilentlyContinue'
$AiopsUrl = '@@AIOPS_URL@@'
$AiopsCode = '@@AIOPS_CODE@@'
$AiopsPubKey = '@@AIOPS_PUBKEY@@'
$AiopsName = '@@AIOPS_NAME@@'

function Say([string]$m, [string]$c = 'Cyan') { Write-Host "[AI Ops] $m" -ForegroundColor $c }
function Fail([string]$m) { Write-Host "[AI Ops] $m" -ForegroundColor Red; throw $m }

function Invoke-AiopsSetup {
  $admin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
    [Security.Principal.WindowsBuiltInRole]::Administrator)
  if (-not $admin) {
    Fail '需要管理员权限：在开始菜单右键「Windows PowerShell」→「以管理员身份运行」，再粘贴一次这条命令。'
  }
  Say "接入这台电脑：$($env:COMPUTERNAME)（Windows，接法 SSH）"

  # ---------- 1. Tailscale ----------
  $ts = (Get-Command tailscale.exe -ErrorAction SilentlyContinue).Source
  if (-not $ts) {
    foreach ($p in @("$env:ProgramFiles\Tailscale\tailscale.exe", "${env:ProgramFiles(x86)}\Tailscale\tailscale.exe")) {
      if ($p -and (Test-Path $p)) { $ts = $p; break }
    }
  }
  if (-not $ts) {
    if (Get-Command winget -ErrorAction SilentlyContinue) {
      Say '这台电脑还没装 Tailscale，现在安装……'
      winget install --id Tailscale.Tailscale -e --accept-source-agreements --accept-package-agreements | Out-Host
      $ts = "$env:ProgramFiles\Tailscale\tailscale.exe"
    }
    if (-not (Test-Path $ts)) { Fail '没装上 Tailscale：从 https://tailscale.com/download/windows 安装并登录（和平台电脑同一个账号），再运行一次。' }
  }
  $tsIp = (& $ts ip -4 2>$null | Select-Object -First 1)
  if (-not $tsIp) {
    Say 'Tailscale 还没登录：现在登录（浏览器会打开，用和平台电脑同一个账号）' 'Yellow'
    & $ts up | Out-Host
    $tsIp = (& $ts ip -4 2>$null | Select-Object -First 1)
  }
  if (-not $tsIp) { Fail 'Tailscale 没有登录：点任务栏的 Tailscale 图标登录，再运行一次。' }
  $tsDns = ''
  try { $tsDns = ((& $ts status --json | Out-String | ConvertFrom-Json).Self.DNSName).TrimEnd('.') } catch { }
  Say "Tailscale 地址：$tsIp $tsDns"

  try { Invoke-WebRequest -UseBasicParsing -TimeoutSec 15 "$AiopsUrl/api/v1/health" | Out-Null }
  catch { Fail "从这台电脑打不开平台 $(\$AiopsUrl)：确认两台都连着 Tailscale。" }

  # ---------- 2. OpenSSH 服务 ----------
  $cap = Get-WindowsCapability -Online -Name 'OpenSSH.Server*' | Select-Object -First 1
  $fresh = $false
  if ($cap.State -ne 'Installed') {
    Say '安装 Windows 自带的 OpenSSH 服务（第一次要几分钟）……'
    Add-WindowsCapability -Online -Name $cap.Name | Out-Null
    $fresh = $true
  }
  Set-Service -Name sshd -StartupType Automatic
  Start-Service sshd
  # 默认 shell 设成 PowerShell（平台和 Agent 打开的终端就是 PowerShell）
  $psExe = "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe"
  New-Item -Path 'HKLM:\SOFTWARE\OpenSSH' -Force | Out-Null
  New-ItemProperty -Path 'HKLM:\SOFTWARE\OpenSSH' -Name DefaultShell -Value $psExe -PropertyType String -Force | Out-Null

  # 防火墙：22 端口只对 Tailscale 地址开放（本机自己连不受影响）
  $rule = Get-NetFirewallRule -Name 'AIOps-SSH-Tailscale' -ErrorAction SilentlyContinue
  if (-not $rule) {
    New-NetFirewallRule -Name 'AIOps-SSH-Tailscale' -DisplayName 'AI Ops Centre SSH (Tailscale only)' -Direction Inbound `
      -Protocol TCP -LocalPort 22 -RemoteAddress '100.64.0.0/10' -Action Allow -Profile Any | Out-Null
  }
  if ($fresh) {
    # 这次才装上的 SSH：Windows 默认的规则对所有地址开放，收紧成只允许 Tailscale
    Get-NetFirewallRule -Name 'OpenSSH-Server-In-TCP' -ErrorAction SilentlyContinue |
      Set-NetFirewallRule -RemoteAddress '100.64.0.0/10' -ErrorAction SilentlyContinue
  }
  Say 'OpenSSH 已开启（开机自启），22 端口只对 Tailscale 开放' 'Green'

  # ---------- 3. 平台的公钥 ----------
  $isAdminUser = (New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())).IsInRole(
    [Security.Principal.SecurityIdentifier]'S-1-5-32-544')
  if ($isAdminUser) {
    # 管理员账号：Windows 的 OpenSSH 只认 ProgramData 里的这个文件，且只能管理员和 SYSTEM 读写
    $ak = "$env:ProgramData\ssh\administrators_authorized_keys"
  } else {
    New-Item -ItemType Directory -Force -Path "$env:USERPROFILE\.ssh" | Out-Null
    $ak = "$env:USERPROFILE\.ssh\authorized_keys"
  }
  $lines = @()
  if (Test-Path $ak) { $lines = @(Get-Content $ak | Where-Object { $_ -and ($_ -notmatch 'aiops-centre') }) }
  $lines += $AiopsPubKey
  [IO.File]::WriteAllLines($ak, [string[]]$lines, (New-Object Text.UTF8Encoding $false))
  if ($isAdminUser) { icacls.exe $ak /inheritance:r /grant '*S-1-5-32-544:F' /grant '*S-1-5-18:F' | Out-Null }
  Say "已装上平台的公钥：$ak" 'Green'

  $hostKeyFile = "$env:ProgramData\ssh\ssh_host_ed25519_key.pub"
  for ($i = 0; $i -lt 10 -and -not (Test-Path $hostKeyFile); $i++) { Start-Sleep -Seconds 1 }
  if (-not (Test-Path $hostKeyFile)) { Fail '读不到这台电脑的 SSH 身份（host key）：OpenSSH 服务可能没启动。' }
  $hostKey = ((Get-Content $hostKeyFile -Raw).Trim() -split '\s+')[0..1] -join ' '

  # ---------- 4. 报到 ----------
  $gpu = ''
  $smi = Get-Command nvidia-smi.exe -ErrorAction SilentlyContinue
  if ($smi) { $gpu = ((& $smi.Source --query-gpu=name,memory.total --format=csv,noheader) -join '; ') }
  if (-not $gpu) { $gpu = ((Get-CimInstance Win32_VideoController | ForEach-Object { $_.Name }) -join '; ') }
  $os = Get-CimInstance Win32_OperatingSystem
  $platformHost = ([Uri]$AiopsUrl).Host
  $samePc = ($platformHost -in @('127.0.0.1', 'localhost')) -or ($platformHost.Split('.')[0] -ieq $env:COMPUTERNAME) -or
            ($tsDns -and $platformHost -ieq $tsDns)
  $report = @{
    code = $AiopsCode; hostname = $env:COMPUTERNAME; username = $env:USERNAME; port = 22
    tailscale_ip = "$tsIp"; tailscale_dns = "$tsDns"; host_key = $hostKey; same_pc_as_platform = [bool]$samePc
    gpu = "$gpu"; cpu = (Get-CimInstance Win32_Processor | Select-Object -First 1).Name
    memory = ('{0} GB' -f [math]::Round($os.TotalVisibleMemorySize / 1MB)); os_version = $os.Caption; shell = 'powershell'
  }
  $body = [Text.Encoding]::UTF8.GetBytes(($report | ConvertTo-Json -Compress))
  try {
    $answer = Invoke-RestMethod -Method Post -Uri "$AiopsUrl/api/v1/machine-setup/enroll" -Body $body `
      -ContentType 'application/json; charset=utf-8' -TimeoutSec 30
  } catch {
    Fail '报到失败：接入码可能已过期（1 小时），在平台「算力」页重新生成一条命令。'
  }
  Say "完成：这台电脑已作为「$($answer.name)」接入平台（SSH）。回到平台「算力」页点「测试连接」，再点「打开终端」。" 'Green'
}

try { Invoke-AiopsSetup } catch { Write-Host "[AI Ops] 没有完成：$($_.Exception.Message)" -ForegroundColor Red }
