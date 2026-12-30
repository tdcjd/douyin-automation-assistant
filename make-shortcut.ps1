# ============================================================
#  在桌面创建「抖音自动化助手」快捷方式（中文提示版）
#  为什么需要它：主程序 exe 不能单独复制到桌面运行 ——
#  它必须和同目录的 _internal 文件夹在一起。
# ============================================================

$ErrorActionPreference = "Continue"
$here = Split-Path -Parent $MyInvocation.MyCommand.Path

function Show-Box([string]$text, [string]$title = "抖音自动化助手", [int]$icon = 64) {
    try {
        $ws = New-Object -ComObject WScript.Shell
        $null = $ws.Popup($text, 20, $title, $icon)
    } catch {
        Write-Host $text
    }
}

function Find-AppExe([string]$startDir) {
    $names = @("抖音自动化助手.exe", "DouyinAuto.exe", "DouyinAutoApp.exe")
    $dirs = @($startDir, (Split-Path -Parent $startDir))
    foreach ($d in $dirs) {
        if (-not $d -or -not (Test-Path $d)) { continue }
        foreach ($n in $names) {
            $p = Join-Path $d $n
            if (Test-Path $p) { return (Resolve-Path $p).Path }
        }
        $hit = Get-ChildItem $d -Filter "*.exe" -File -ErrorAction SilentlyContinue |
               Where-Object { $_.Name -notmatch 'unins|setup|install' } |
               Select-Object -First 1
        if ($hit) { return $hit.FullName }
        # 往下一层找（有些压缩包解压后多一层同名目录）
        $sub = Get-ChildItem $d -Directory -ErrorAction SilentlyContinue |
               Where-Object { $_.Name -notmatch '^_internal$|^logs$|^data$|^accounts$|^debug$' }
        foreach ($s in $sub) {
            foreach ($n in $names) {
                $p = Join-Path $s.FullName $n
                if (Test-Path $p) { return (Resolve-Path $p).Path }
            }
        }
    }
    # 最后再在桌面和下载里找一层
    foreach ($root in @("$env:USERPROFILE\Desktop", "$env:USERPROFILE\Downloads")) {
        if (-not (Test-Path $root)) { continue }
        $hit = Get-ChildItem $root -Recurse -Depth 2 -File -ErrorAction SilentlyContinue |
               Where-Object { $_.Name -in $names } |
               Select-Object -First 1
        if ($hit) { return $hit.FullName }
    }
    return $null
}

$exe = Find-AppExe $here
if (-not $exe) {
    Show-Box @"
没找到主程序 exe。

请这样做：
1. 先把压缩包「抖音自动化助手.zip」完整解压到一个文件夹
   （不要直接在压缩包里双击运行本脚本）；
2. 在这个解压出来的文件夹里，双击「创建桌面快捷方式.bat」；
3. 桌面就会出现「抖音自动化助手」图标，以后双击它打开即可。

注意：不要单独把 exe 复制到桌面（会报 python312.dll 找不到）。
"@
    exit 1
}

$work = Split-Path -Parent $exe
$link = Join-Path ([Environment]::GetFolderPath("Desktop")) "抖音自动化助手.lnk"
try {
    $ws = New-Object -ComObject WScript.Shell
    $sc = $ws.CreateShortcut($link)
    $sc.TargetPath = $exe
    $sc.WorkingDirectory = $work
    $sc.IconLocation = "$exe,0"
    $sc.Description = "抖音自动化助手"
    $sc.Save()
} catch {
    Show-Box "创建快捷方式失败：$($_.Exception.Message)`n`n可以手动操作：右键 exe → 发送到 → 桌面快捷方式。"
    exit 1
}

if (Test-Path $link) {
    Show-Box @"
✅ 桌面快捷方式已创建：抖音自动化助手

指向的程序：$exe

以后双击桌面上的「抖音自动化助手」图标就能打开软件。
（请不要单独把 exe 复制到桌面 —— 它必须和 _internal 文件夹在一起。）
"@
} else {
    Show-Box "快捷方式好像没写成功，请手动操作：右键 exe → 发送到 → 桌面快捷方式。"
}
