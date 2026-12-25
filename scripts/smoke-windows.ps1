# Windows 实机验收（ADR-187）：本机 CI 跑完 scripts/ci.sh 之后，在你电脑的 Windows PowerShell 里跑这个脚本。
# 平台自己的 Windows 脚本（rebuild.ps1、auto-upgrade.ps1、phone-access.ps1、restore-db.ps1 ...）在 Linux 里测不到
# Windows PowerShell 5.1 才有的问题：语法、编码（中文要 UTF-8 带 BOM）。这里逐个用 5.1 的解析器检查，不运行它们
# （它们会重建平台、改计划任务）。退出码 0 = 全部通过。
$ErrorActionPreference = 'Stop'
Set-Location (Join-Path $PSScriptRoot '..')
Write-Host ("PowerShell {0}（{1}）" -f $PSVersionTable.PSVersion, $PSVersionTable.PSEdition)
$bad = 0
$files = @(Get-ChildItem -Path 'scripts' -Filter '*.ps1' -File) | Sort-Object Name
foreach ($f in $files) {
  $errors = $null
  [System.Management.Automation.Language.Parser]::ParseFile($f.FullName, [ref]$null, [ref]$errors) | Out-Null
  $bytes = [IO.File]::ReadAllBytes($f.FullName)
  $bom = $bytes.Length -ge 3 -and $bytes[0] -eq 0xEF -and $bytes[1] -eq 0xBB -and $bytes[2] -eq 0xBF
  $ascii = -not ($bytes | Where-Object { $_ -gt 127 } | Select-Object -First 1)
  if ($errors -and $errors.Count -gt 0) {
    $bad++
    Write-Host "✗ $($f.Name)：解析失败" -ForegroundColor Red
    foreach ($e in $errors) { Write-Host ("    第 {0} 行：{1}" -f $e.Extent.StartLineNumber, $e.Message) }
  } elseif (-not $bom -and -not $ascii) {
    $bad++
    Write-Host "✗ $($f.Name)：有中文但不是 UTF-8 带 BOM，Windows PowerShell 5.1 会读成乱码" -ForegroundColor Red
  } else {
    Write-Host "✓ $($f.Name)"
  }
}
# 根目录的双击入口要指向存在的脚本
foreach ($c in @(Get-ChildItem -Path '.' -Filter '*.cmd' -File)) {
  $text = Get-Content $c.FullName -Raw -Encoding UTF8
  foreach ($m in [regex]::Matches($text, 'scripts\\([\w.-]+\.(ps1|py|sh))')) {
    if (-not (Test-Path (Join-Path 'scripts' $m.Groups[1].Value))) {
      $bad++
      Write-Host "✗ $($c.Name) 用到的 scripts\$($m.Groups[1].Value) 不存在" -ForegroundColor Red
    }
  }
}
if ($bad -gt 0) { Write-Host "$bad 个问题" -ForegroundColor Red; exit 1 }
Write-Host "Windows 脚本检查通过：$($files.Count) 个 .ps1" -ForegroundColor Green
exit 0
