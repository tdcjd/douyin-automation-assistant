# ============================================================
#  抖音自动化助手 · 一键打包（生成发给朋友的干净安装包）
#
#  用法：双击 打包exe.bat，或在本目录执行：
#        powershell -NoProfile -ExecutionPolicy Bypass -File .\build_exe.ps1
#
#  打包时会自动：
#    · 清空 config.yaml 里的 API Key
#    · 把更新通道固定为「稳定版」并默认开启启动检查新版本（朋友的包）
#    · 排除 accounts / data / logs / debug（朋友拿到的是全新软件）
#    · 把旧发布目录里的账号数据备份到 %USERPROFILE%\DouyinAuto
#    · 附带所有说明书与辅助脚本，最后打成 dist\抖音自动化助手.zip
#
#  ⚠ v1.0.24 补充说明（**只加注释，逻辑一行没改**）：
#    `data/` 里的这些文件属于**用户数据**，永远不进发布包 / 更新包（本脚本靠
#    `/XD accounts data logs debug` 和上面的 "data\comments.txt 白名单" 已经排除了它们）：
#      · data\users.json            ← 登录账号（账号/昵称/等级/**可逆加密的密码**）
#      · data\users.json.bak        ← 它的备份
#      · data\users_key.txt         ← 本机加解密用的固定盐
#      · data\login_state.json      ← "记住我"（上次登录的账号）
#      · data\users_avatars\        ← 各账号的头像图片
#    其它 data\*.json / *.jsonl / *.xlsx（目标库、评论素材、计划、统计、日志）同理都是用户数据。
#    打包只显式放行 `data\comments.txt`（默认评论素材模板），别把上面的东西加进 --add-data。
# ============================================================

$ErrorActionPreference = "Stop"
$root = $PSScriptRoot
if (-not $root) { $root = (Get-Location).Path }
Set-Location $root

$py = Join-Path $root ".venv\Scripts\python.exe"
if (-not (Test-Path $py)) { $py = "python" }
$out = Join-Path $root "dist\抖音自动化助手"
$utf8 = New-Object System.Text.UTF8Encoding($false)

# ---------- 1) 生成干净的默认配置 ----------
$stage = Join-Path $root "build_tmp\bundle"
New-Item -ItemType Directory -Force -Path (Join-Path $stage "data") | Out-Null

$cfgText = Get-Content (Join-Path $root "config.yaml") -Raw -Encoding UTF8
$clean = [regex]::Replace($cfgText, '(?m)^(\s*api_key:\s*).*$', '${1}""')
# 朋友的包固定走「稳定版通道」+ 默认开启启动检查新版本
# ★ v1.0.32：服务器已迁移 —— 朋友包里的默认更新地址改成**新服务器 127.0.0.1:8787**
#   （旧服务器 127.0.0.1 只是留一段时间给还没更新到的老客户端）
$stableUrl = "http://127.0.0.1:8787/manifest.json"
$lines2 = foreach ($ln in ($clean -split "`r?`n")) {
    if ($ln -match '^\s*channel_url:') { '  channel_url: "' + $stableUrl + '"' }
    elseif ($ln -match '^\s*auto_check_on_start:') { '  auto_check_on_start: true' }
    else { $ln }
}
$clean = $lines2 -join "`r`n"
[System.IO.File]::WriteAllText((Join-Path $stage "config.yaml"), $clean, $utf8)
Copy-Item (Join-Path $root "data\comments.txt") (Join-Path $stage "data\comments.txt") -Force -ErrorAction SilentlyContinue

$leak = [regex]::Match($clean, 'api_key:\s*"([^"]{8,})"')
if ($leak.Success) {
    Write-Host "[警告] 默认配置里疑似还有 API Key，请检查 config.yaml" -ForegroundColor Yellow
} else {
    Write-Host "[1/4] 已生成不含 API Key 的默认配置（固定稳定版更新通道）" -ForegroundColor Green
}

# ---------- 2) PyInstaller 打包 ----------
Write-Host "[2/4] 正在打包（第一次要几分钟，请耐心等）..." -ForegroundColor Green
$spec = Join-Path $root "build_tmp\DouyinAuto.spec"
$args = @(
    "-m", "PyInstaller",
    "--noconfirm", "--clean", "--windowed",
    "--name", "DouyinAuto",
    "--distpath", (Join-Path $root "dist"),
    "--workpath", (Join-Path $root "build_tmp\work"),
    "--specpath", (Join-Path $root "build_tmp"),
    "--add-data", "$stage\config.yaml;.",
    "--add-data", "$stage\data\comments.txt;data",
    "--collect-all", "playwright",
    (Join-Path $root "app.py")
)
& $py @args
if ($LASTEXITCODE -ne 0) { throw "PyInstaller 打包失败" }

# ---------- 3) 整理发布目录 ----------
$built = Join-Path $root "dist\DouyinAuto"
if (-not (Test-Path $built)) { throw "没找到打包结果：$built" }

# 老发布目录里的账号数据先备份（避免更新时把账号删掉）
if (Test-Path $out) {
    $dataHome = Join-Path $env:USERPROFILE "DouyinAuto"
    New-Item -ItemType Directory -Force -Path $dataHome | Out-Null
    foreach ($d in @("accounts", "data", "logs")) {
        $srcData = Join-Path $out $d
        if (Test-Path $srcData) {
            robocopy $srcData (Join-Path $dataHome $d) /E /NFL /NDL /NJH /NJS /NP | Out-Null
            Write-Host "      已把 $d 备份到 $dataHome"
        }
    }
    # config.yaml 也要备份（里面有你的 API Key 和设置）
    $cfgOld = Join-Path $out "config.yaml"
    if (Test-Path $cfgOld) {
        Copy-Item $cfgOld (Join-Path $dataHome "config.yaml") -Force
        Write-Host "      已把 config.yaml 备份到 $dataHome"
    }
    # ★ 只清掉"程序"部分，账号/数据/设置原样留在发布目录里
    #   （以前是整目录删除再恢复 → 会把已删除的账号又加回来）
    Remove-Item (Join-Path $out "_internal") -Recurse -Force -ErrorAction SilentlyContinue
    Remove-Item (Join-Path $out "抖音自动化助手.exe") -Force -ErrorAction SilentlyContinue
    Remove-Item (Join-Path $out "DouyinAuto.exe") -Force -ErrorAction SilentlyContinue
}
# 把新打包的程序文件合并进发布目录（不动 accounts / data / config.yaml / logs）
# ★ /R:2 /W:1：文件被占用时最多重试 2 次（默认是重试 100 万次 × 等 30 秒，会像卡死一样）
robocopy $built $out /E /XD accounts data logs debug update_staging /XF config.yaml selftest-result.txt apply-update.cmd /R:2 /W:1 /NFL /NDL /NJH /NJS /NP | Out-Null
Remove-Item $built -Recurse -Force -ErrorAction SilentlyContinue

$exeOld = Join-Path $out "DouyinAuto.exe"
$exeNew = Join-Path $out "抖音自动化助手.exe"
# ★ 改名这一步经常被"杀毒软件扫描 / 上一份文件还被占用"卡住（会报
#   "Cannot create a file when that file already exists"）。
#   重试几次就能过；不要因为这一步整包失败。
function Move-WithRetry {
    param([string]$Src, [string]$Dst, [int]$Try = 8)
    for ($i = 0; $i -lt $Try; $i++) {
        try {
            if (Test-Path $Dst) { Remove-Item $Dst -Force -ErrorAction SilentlyContinue }
            Move-Item $Src $Dst -Force -ErrorAction Stop
            return $true
        } catch {
            Write-Host "      改名被占用，重试第 $($i + 1) 次：$($_.Exception.Message)" -ForegroundColor Yellow
            Start-Sleep -Milliseconds 800
        }
    }
    return $false
}
if (Test-Path $exeOld) {
    if (-not (Move-WithRetry $exeOld $exeNew)) {
        Write-Host "[警告] 没能把 DouyinAuto.exe 改名为 抖音自动化助手.exe（可能被杀毒软件占用）。" -ForegroundColor Red
        Write-Host "        请关掉正在运行的软件、稍等几秒后重新打包一次。" -ForegroundColor Red
        throw "发布目录里的 exe 改名失败，为避免发出半成品，已停止本次打包"
    }
}

# ★ 只清"运行时垃圾/临时文件"；账号、数据、设置**绝对不能删**
#   （发给朋友的 zip 是从"干净副本"单独打包的，所以这里不需要清空发布目录）
foreach ($junk in @("selftest-result.txt", "update_staging", "apply-update.cmd")) {
    Remove-Item (Join-Path $out $junk) -Recurse -Force -ErrorAction SilentlyContinue
}

# ★ 如果你以前的数据在备份目录里、而发布目录缺了，这里补回来（只补缺，不覆盖新的）
$dataHome = Join-Path $env:USERPROFILE "DouyinAuto"
if (Test-Path $dataHome) {
    foreach ($d in @("accounts", "data", "logs")) {
        $srcData = Join-Path $dataHome $d
        if (Test-Path $srcData) { robocopy $srcData (Join-Path $out $d) /E /XC /XN /XO /NFL /NDL /NJH /NJS /NP | Out-Null }
    }
    $cfgBak = Join-Path $dataHome "config.yaml"
    if ((Test-Path $cfgBak) -and -not (Test-Path (Join-Path $out "config.yaml"))) {
        Copy-Item $cfgBak (Join-Path $out "config.yaml") -Force
    }
}

# ★ 发布目录里的账号/数据/设置**原样保留**（上面只替换了程序文件，不再"删了再恢复"）。
#   这样你在软件里删掉的账号不会被加回来。zip 依然是从"干净副本"打包，不含这些隐私数据。
Write-Host "      账号/数据/设置原样保留在发布目录（已删除的账号不会再被加回来）" -ForegroundColor Cyan

# 更新包/内置配置放在 _internal 里（首次运行会复制到程序目录）
$internal = Join-Path $out "_internal"
New-Item -ItemType Directory -Force -Path $internal | Out-Null
Copy-Item (Join-Path $stage "config.yaml") (Join-Path $internal "config.yaml") -Force
New-Item -ItemType Directory -Force -Path (Join-Path $internal "data") | Out-Null
Copy-Item (Join-Path $stage "data\comments.txt") (Join-Path $internal "data\comments.txt") -Force -ErrorAction SilentlyContinue

# ★ 版本便签：更新器靠它判断"这个目录里装的是哪个版本"（会随更新包一起被替换）
#   ★ v1.0：这里写的是 **CHANNEL_VERSION（通道版本，1.5.11）**，不是界面上显示的 VERSION（1.0）。
#   为什么：老客户端（1.5.10）的更新器**只比版本号**，如果便签写 1.0，
#   即使拿到新 manifest 也会判成"1.0 < 1.5.10 → 已是最新"，永远收不到更新。
#   界面/说明书上显示的版本号仍然是 1.0（来自 version.py 的 VERSION）。
$ver = (& $py -c "import sys; sys.path.insert(0, r'$root'); from douyin_auto.version import CHANNEL_VERSION; print(CHANNEL_VERSION)").Trim()
$shown = (& $py -c "import sys; sys.path.insert(0, r'$root'); from douyin_auto.version import VERSION; print(VERSION)").Trim()
[System.IO.File]::WriteAllText((Join-Path $internal "version.txt"), $ver + "`r`n", $utf8)
Write-Host "      已写入版本便签 _internal\version.txt = $ver（通道版本；界面显示 v$shown）" -ForegroundColor Cyan

# ---------- 说明书 / 辅助脚本 ----------
$readme = @"
抖音自动化助手 —— 使用说明
========================================

一、怎么用
  1. 把整个「抖音自动化助手」文件夹解压到任意位置（别只复制 exe，_internal 要一起）
  2. 双击「创建桌面快捷方式.bat」生成桌面图标，以后用图标启动
  3. 打开软件 → 右上角「设置」填自己的 DeepSeek API Key（不用智能体可以不填）
  4. 控制台「＋ 登录新账号」扫码登录抖音号 → 录入目标账号 → 点「▶ 运行」

二、更新
  · 右上角「检查更新」，或双击「检查更新.bat」
  · 更新只替换程序，账号、API Key、目标库、常用问题、设置全部保留

三、要准备什么
  1. Google Chrome（程序用它操作抖音）
  2. 想用「对话」功能需要一个 DeepSeek API Key：https://platform.deepseek.com

四、注意事项
  · accounts 文件夹保存登录态，不要发给别人
  · 点赞/收藏/评论都是真实操作，请控制频率
  · 出问题看 logs 文件夹里的日志，排错现场在 debug 文件夹

五、版本
  抖音自动化助手 v$shown
  （更新通道版本 $ver —— 老客户端只比版本号，通道里必须用比上一版大的号，
    这样 1.5.10 及更早的客户端也能收到这次更新）
"@
[System.IO.File]::WriteAllText((Join-Path $out "使用说明.txt"), $readme, $utf8)

$extraDocs = @("说明书.txt", "智能体快捷语句.txt", "更新与部署说明.txt", "创建桌面快捷方式.bat", "make-shortcut.ps1", "检查更新.bat")
foreach ($doc in $extraDocs) {
    $srcDoc = Join-Path $root $doc
    if (Test-Path $srcDoc) { Copy-Item $srcDoc (Join-Path $out $doc) -Force; Write-Host "      已附带 $doc" }
}
Write-Host "[3/4] 已整理好发布目录：dist\抖音自动化助手" -ForegroundColor Green

# ---------- 4) 打 zip ----------
Write-Host "[4/4] 正在压缩（100+ MB，稍等）..." -ForegroundColor Green
$zip = Join-Path $root "dist\抖音自动化助手.zip"
Remove-Item $zip -Force -ErrorAction SilentlyContinue
# ★ 从"干净副本"打包：发布目录里有你自己的账号/数据（方便你直接运行），
#   但 zip 里必须排除它们，朋友拿到的是全新软件。
$zipStage = Join-Path $root "build_tmp\zipstage"
Remove-Item $zipStage -Recurse -Force -ErrorAction SilentlyContinue
robocopy $out $zipStage /E /XD accounts data logs debug update_staging /XF selftest-result.txt config.yaml apply-update.cmd /R:2 /W:1 /NFL /NDL /NJH /NJS /NP | Out-Null

# ★ v1.5.1：zip 是从"干净副本"打的，上面把 data 目录整个排除了 ——
#   但**评论素材必须内置**（用户要求）：
#     · zip 根目录放一份 data\comments.txt → 朋友解压后立刻就有素材，不用等播种；
#     · _internal\data\comments.txt 也要在（首次运行播种的源；它在 data 排除名单里，得单独补回来）。
#   两处都用 $stage\data\comments.txt —— 它就是上面从项目 data\comments.txt 复制来的那一份，
#   保证 zip 里的素材和源文件**逐字节一致**（不是另写的副本）。
$srcC = Join-Path $stage "data\comments.txt"
if (-not (Test-Path $srcC)) { throw "找不到评论素材 $srcC（先确认项目根目录的 data\comments.txt 在）" }
foreach ($rel in @("data\comments.txt", "_internal\data\comments.txt")) {
    $dstC = Join-Path $zipStage $rel
    New-Item -ItemType Directory -Force -Path (Split-Path $dstC -Parent) | Out-Null
    Copy-Item $srcC $dstC -Force
    Write-Host "      已内置评论素材：zip\$rel" -ForegroundColor Cyan
}
# 顺手把 _internal 里那份也对齐（发布目录的播种源）
New-Item -ItemType Directory -Force -Path (Join-Path $out "_internal\data") | Out-Null
Copy-Item $srcC (Join-Path $out "_internal\data\comments.txt") -Force

Compress-Archive -Path (Join-Path $zipStage "*") -DestinationPath $zip -Force
Remove-Item $zipStage -Recurse -Force -ErrorAction SilentlyContinue
$size = [math]::Round((Get-Item $zip).Length / 1MB, 1)
Write-Host "[完成] 发布包：dist\抖音自动化助手.zip（$size MB）" -ForegroundColor Green

# ---------- 最后再扫一遍有没有 Key 泄漏 ----------
$hits = Get-ChildItem $out -Recurse -File -ErrorAction SilentlyContinue |
        Where-Object { $_.Extension -in @(".json", ".yaml", ".yml", ".txt") } |
        Select-String -Pattern "sk-[0-9a-zA-Z]{20,}" -List -ErrorAction SilentlyContinue
if ($hits) {
    Write-Host "[警告] 发布目录里疑似还有 API Key：" -ForegroundColor Yellow
    $hits | ForEach-Object { Write-Host ("   " + $_.Path) }
} else {
    Write-Host "[检查] 发布目录里没有发现 API Key，可以放心发出去" -ForegroundColor Green
}
Write-Host "提示：发布后执行 tools\publish_update.py beta|stable ""说明"" 推送给客户端。" -ForegroundColor Cyan
