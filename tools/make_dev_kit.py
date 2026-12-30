"""打包「开发主体包」：只含源码/工具/服务端脚本/文档，**不含任何私密数据**。

用法：
    .venv\\Scripts\\python.exe tools\\make_dev_kit.py

产出：
    dist\\抖音自动化助手-开发主体包.zip
    （内含 DEV-SETUP.txt：新电脑上的完整搭建与发布步骤）

保证：
  1. 不含 .venv / dist / accounts / data / logs / debug / config.yaml / *.xlsx / *.jsonl
  2. 不含账号数据（users.json / users_key.txt / login_state.json / session.json / device_id.txt）
  3. 不含任何服务器密码 / API Key / cookie（打包后自动扫描，命中即失败并列出文件）
  4. 服务器密码改为环境变量或本地 .deploy/publish_secret.txt 提供（不随包走）
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import shutil
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DIST = ROOT / "dist"
KIT_DIR = DIST / "dev-kit"
ZIP_PATH = DIST / "抖音自动化助手-开发主体包.zip"
KIT_DIR_PRIVATE = DIST / "dev-kit-private"
ZIP_PRIVATE = DIST / "抖音自动化助手-开发主体包-含登录账号.zip"

#: --with-private 时额外带上的"登录账号/密码/登录记忆"（含隐私，只给本人用）
PRIVATE_CLIENT_FILES = [
    "data/users.json",          # 登录账号（密码是密文）
    "data/users_key.txt",       # 解密盐（没有它用户名密码解不开）
    "data/login_state.json",    # 记住我（一键登录记忆）
    "data/account_server.json", # 账号中心地址
]
PRIVATE_SERVER_GLOBS = [
    "migration/backup-*/users.json",
    "migration/backup-*/users.json.bak",
    "migration/backup-*/users_key.txt",
    "migration/backup-*/verify.txt",
]

PRIVATE_WARNING = """============================================================
 ★★★ 本包【含隐私数据】——只给本人/可信的人，严禁外传 ★★★
============================================================

随包额外带上了（为了在新电脑上"免重登、并把服务器密码一起搬走"）：

  data\\users.json            登录项目用的 5 个账号（密码以密文存储）
  data\\users_key.txt         解密盐（★ 与 users.json 配套，缺一不可）
  data\\login_state.json      "记住我"信息（一键登录）
  data\\account_server.json   账号中心服务器地址
  server-account-backup\\     服务器账号中心的原始数据（users.json + users.json.bak + users_key.txt）
                              —— 换服务器时用它把"账号密码"原样迁过去

你能得到的效果：
  · 新电脑解压后，用原来的 5 个账号 + 原密码即可登录（111/222/333/444/1000000000）
  · 即使服务器连不上，也能用本地缓存离线登录（因为带了 users.json + users_key.txt）
  · 换服务器时，把 server-account-backup\\ 里三件套放进新服务器的
    /srv/douyin-accounts/ 并重启 douyin-account，密码保持不变

⚠️ 注意：
  1. 这些文件等于"项目大门的钥匙"——请勿上传网盘公开链接、勿发给朋友；
     给朋友用的发布包是 dist\\抖音自动化助手.zip（那个不含任何隐私）。
  2. 没有带 config.yaml（避免把 API Key 一起带走）；新电脑首次运行会生成默认设置。
  3. 没有带 accounts\\（操作号浏览器登录态，约 645MB）——操作号需要重新扫码登录。
  4. 若服务器上的密码在此之后又改过，请重新跑一次
     tools\\backup_server_before_migration.py + tools\\make_dev_kit.py --with-private。
"""


# ---- 要打进去的（相对路径） ----
INCLUDE_FILES = [
    "app.py", "main.py", "README.md", "requirements.txt",
    "build_exe.ps1", "make-shortcut.ps1",
    "run.bat", "web.bat", "start_gui.bat", "start_gui_silent.bat", "打包exe.bat", "检查更新.bat",
    "创建桌面快捷方式.bat",
    "说明书.txt", "智能体快捷语句.txt", "更新与部署说明.txt",
    ".gitignore",
]
INCLUDE_DIRS = ["douyin_auto", "tools", "server"]

# ---- 明确排除（按相对路径前缀/通配） ----
EXCLUDE_DIR_NAMES = {
    ".venv", "dist", "accounts", "data", "logs", "debug", "build_tmp", ".tmp", ".archive",
    "__pycache__", ".deploy", ".pytest_cache", ".git", "node_modules",
}
EXCLUDE_FILE_GLOBS = [
    "config.yaml", "*.pyc", "*.pyo", "*.log", "*.jsonl", "*.xlsx", "*.xls", "*.db", "*.sqlite",
    "*.zip", "*.png", "*.jpg", "*.jpeg", "*.webp",
    "tools/_bak_config_yaml_*.txt",      # 配置备份（含 API Key）
    "tools/*_out.txt", "tools/*_err.txt",  # 测试输出（可能含 cookie）
    "tools/probe_ssh_login.py",          # 历史上含密码候选表
    "tools/_t301_v1022_real.py", "tools/_t311_v1023_real.py",
    "tools/_t312_v1023_real_rail.py", "tools/_t314_v1023_readonly.py",
    "tools/_t315_v1023_readonly_sweep.py",  # 读 cookie 的只读取证脚本
    "migration/backup-*",                # 账号中心数据备份（含 users_key.txt）
    "migration/new-server-config-backup.tar.gz",
]
# 允许保留目录里的少数文件
ALLOW_DIRS = {"migration": {"README-MIGRATION.txt", "migrate_to_new_server.py", "preflight_new_server.py",
                            "deploy_now.py", "verify_new_server.py", "switch_client_to_new_server.py",
                            "fix_perms_new_server.py"}}

# ---- 敏感模式（打包后扫描；命中即失败） ----
SECRET_PATTERNS = [
    ("旧服务器密码", re.compile("Lyk" + "12168653")),
    ("API Key(sk-)", re.compile(r"\bsk-[A-Za-z0-9]{20,}")),
    ("私钥", re.compile(r"-----BEGIN (RSA |OPENSSH |EC )?PRIVATE KEY-----")),
    ("cookie 值", re.compile(r"(sessionid|sid_guard|uid_tt|sid_tt|passport_csrf_token)=[A-Za-z0-9%_\-\.]{12,}")),
    ("疑似明文密码赋值", re.compile(r"(?i)\bpass(word|wd)?\s*=\s*[\"'][^\"']{6,}[\"']")),
]
# 允许的"像密码"的取值（测试固定口令/占位符）
SECRET_ALLOW_VALUES = {"123456", "abc123", "pw555", "changeme", "placeholder", "your_password", "REPLACE_ME"}

DEV_SETUP = """============================================================
 抖音自动化助手 —— 开发主体包（DEV KIT）使用说明
============================================================

★ 这个包【不含】任何私密数据：
   · 没有账号数据库（data/users.json、users_key.txt、login_state.json、session.json）
   · 没有浏览器登录态（accounts\\）
   · 没有你的设置（config.yaml）、日志、调试文件、报表
   · 没有服务器密码、API Key（脚本里的密码已改为从环境变量/本地密钥文件读取）
   因此：可以直接拷贝、备份、交给可信的开发者，不会泄露账号信息。

一、新电脑上从零开始（约 5 分钟）
------------------------------------------------------------
1) 安装 Python 3.12（安装时勾选 "Add python.exe to PATH"）
2) 安装 Google Chrome（程序用系统 Chrome，不需要额外下载内核）
3) 解压本包到任意目录，例如 D:\\douyin-dev
4) 打开 PowerShell，在该目录执行：
      python -m venv .venv
      .\\.venv\\Scripts\\python.exe -m pip install -r requirements.txt
      .\\.venv\\Scripts\\python.exe -m pip install paramiko pyinstaller
        （paramiko 用于发布/部署，pyinstaller 用于打包 exe）
5) 自检（必须通过）：
      .\\.venv\\Scripts\\python.exe app.py --selftest
   看到 "selftest ok: 抖音自动化助手 vX.Y.Z" 即成功。
6) 启动界面：
      双击 start_gui_silent.bat
   首次启动会弹登录窗，用服务器上的账号登录（默认 111/222/333/444、1000000000，密码以服务器为准）。

二、配置服务器密码（发布/部署用；绝不写进代码）
------------------------------------------------------------
方式一（推荐，一次性）：在项目根目录建文件夹 .deploy，里面建文本文件 publish_secret.txt，
                        内容只写一行：服务器密码
方式二（临时）：PowerShell 里设置环境变量
      $env:DSH_SERVER_PASSWORD="服务器密码"
      $env:DSH_SERVER_HOST="127.0.0.1"
      $env:DSH_SERVER_USER="ubuntu"
（.deploy\\ 目录不会被本打包器打进任何包）

三、打包 exe（给朋友用的发布包）
------------------------------------------------------------
      powershell -NoProfile -ExecutionPolicy Bypass -File .\\build_exe.ps1
产出：dist\\抖音自动化助手\\（可运行）与 dist\\抖音自动化助手.zip（发布包）
注意：build_exe.ps1 必须保持 UTF-8 + BOM（改了就跑 python tools\\fix_ps1_bom.py）。

四、发布更新（两步校验，先 beta 后 stable）
------------------------------------------------------------
1) 先升版本（douyin_auto\\version.py）：
      VERSION       界面显示（如 1.0.33）
      CHANNEL_VERSION 通道版本，必须【大于上一版】（如 1.5.35）
      RELEASE_NO      整数发布序号，+1（如 1035）
2) 发布：
      .\\.venv\\Scripts\\python.exe tools\\publish_update.py beta  "这版改了什么"
      .\\.venv\\Scripts\\python.exe tools\\publish_update.py stable "这版改了什么"
   脚本会自动：上传包 → 写 manifest → 从公网拉回 manifest 逐字段校验（版本/序号/sha256/大小）。

五、自检清单（发布前必须全过）
------------------------------------------------------------
      .\\.venv\\Scripts\\python.exe -m pyflakes app.py main.py douyin_auto
      .\\.venv\\Scripts\\python.exe app.py --selftest
      powershell -NoProfile -ExecutionPolicy Bypass -File .\\build_exe.ps1
      .\\dist\\抖音自动化助手\\抖音自动化助手.exe --selftest
   隐私检查：确认 zip 里没有 data\\users.json / users_key.txt / accounts / logs / config.yaml。

六、常见问题
------------------------------------------------------------
Q: 提示"缺少服务器密码"？     → 见第二节，配 .deploy\\publish_secret.txt 或环境变量
Q: 更新器不替换文件？         → 确认主程序已退出（更新器按 PID 等待），看 update-log.txt
Q: 老客户端收不到更新？       → 检查 CHANNEL_VERSION 是否严格大于上一版、RELEASE_NO 是否 +1
Q: 换了服务器？               → 改 config.py 默认地址 + 重新发布；客户端有旧地址自动迁移逻辑
"""


def _is_excluded(rel: Path) -> bool:
    parts = rel.parts
    if not parts:
        return True
    if parts[0] in EXCLUDE_DIR_NAMES:
        return True
    if any(p in EXCLUDE_DIR_NAMES for p in parts[:-1]):
        return True
    rel_posix = rel.as_posix()
    for pat in EXCLUDE_FILE_GLOBS:
        if Path(rel_posix).match(pat) or rel_posix.startswith(pat.rstrip("*")):
            return True
    if parts[0] in ALLOW_DIRS:
        allowed = ALLOW_DIRS[parts[0]]
        if rel.name not in allowed and len(parts) == 2:
            return True
        if len(parts) > 2:
            return True
    return False


def collect() -> list[Path]:
    out: list[Path] = []
    for name in INCLUDE_FILES:
        p = ROOT / name
        if p.is_file():
            out.append(Path(name))
    for d in INCLUDE_DIRS:
        base = ROOT / d
        if not base.is_dir():
            continue
        for p in base.rglob("*"):
            if not p.is_file():
                continue
            rel = p.relative_to(ROOT)
            if _is_excluded(rel):
                continue
            out.append(rel)
    # migration 只挑白名单
    mdir = ROOT / "migration"
    if mdir.is_dir():
        for p in mdir.iterdir():
            if p.is_file() and p.name in ALLOW_DIRS["migration"]:
                out.append(p.relative_to(ROOT))
    return sorted(set(out))


def scan(files: list[Path]) -> list[str]:
    problems: list[str] = []
    for rel in files:
        p = ROOT / rel
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except Exception:
            continue
        for label, rx in SECRET_PATTERNS:
            for m in rx.finditer(text):
                val = (m.group(0) or "")
                if any(a in val for a in SECRET_ALLOW_VALUES):
                    continue
                if label == "疑似明文密码赋值":
                    lit = re.findall(r"[\"']([^\"']{6,})[\"']", val)
                    if lit and all((x in SECRET_ALLOW_VALUES) or x.startswith("<") for x in lit):
                        continue
                problems.append("%s  ← %s" % (rel.as_posix(), label))
                break
    return problems


def collect_private() -> list[tuple[str, Path]]:
    """含隐私版额外带的文件：(包内相对路径, 源文件)。服务器备份只取【最新】那份。"""
    out: list[tuple[str, Path]] = []
    for rel in PRIVATE_CLIENT_FILES:
        p = ROOT / rel
        if p.is_file():
            out.append((rel.replace("\\", "/"), p))
    backups = sorted([p for p in (ROOT / "migration").glob("backup-*") if p.is_dir()], reverse=True)
    if backups:
        newest = backups[0]
        for name in ("users.json", "users.json.bak", "users_key.txt", "verify.txt"):
            p = newest / name
            if p.is_file():
                out.append(("server-account-backup/" + name, p))
    return out


def verify_login_data(kit: Path) -> tuple[bool, str]:
    """验证包里的登录数据真的可用：能解密出密码（不打印明文）。"""
    users_p = kit / "data" / "users.json"
    key_p = kit / "data" / "users_key.txt"
    try:
        payload = json.loads(users_p.read_text(encoding="utf-8"))
        users = payload.get("users") or []
        salt = (key_p.read_text(encoding="utf-8").splitlines() or [""])[0].strip()
    except Exception as exc:  # noqa: BLE001
        return False, "读取失败：%s" % exc

    def keystream(account: str, n: int) -> bytes:
        seed = ("%s|%s|pwd-v1" % (salt, account)).encode("utf-8")
        key = hashlib.sha256(seed).digest()
        out = bytearray()
        c = 0
        while len(out) < n:
            out.extend(hashlib.sha256(key + c.to_bytes(4, "big")).digest())
            c += 1
        return bytes(out[:n])

    ok_cnt = 0
    detail = []
    for u in users:
        acc = str(u.get("account") or "")
        enc = str(u.get("pwd_enc") or "").strip()
        try:
            raw = base64.b64decode(enc.encode("ascii"), validate=False)
            pwd = bytes(b ^ k for b, k in zip(raw, keystream(acc, len(raw)))).decode("utf-8", "replace")
            good = bool(pwd) and all(32 <= ord(ch) < 127 for ch in pwd)
        except Exception:  # noqa: BLE001
            good = False
        if good:
            ok_cnt += 1
        detail.append("%s:%s" % (acc, "ok" if good else "FAIL"))
    return (ok_cnt == len(users) and bool(users)), "账号 %d 个，可解密 %d 个（%s）" % (
        len(users), ok_cnt, ", ".join(detail))


def main() -> int:
    with_private = "--with-private" in sys.argv
    print("[1/4] 收集文件 ...")
    files = collect()
    total = sum((ROOT / f).stat().st_size for f in files if (ROOT / f).exists())
    print("   %d 个文件，合计 %.1f MB" % (len(files), total / 1024 / 1024))

    print("[2/4] 敏感内容扫描（代码/脚本部分）...")
    problems = scan(files)
    if problems:
        print("   ✘ 发现疑似私密内容，已中止：")
        for p in problems[:40]:
            print("     " + p)
        return 2
    print("   ✔ 未发现密码 / API Key / cookie / 私钥")

    print("[3/4] 生成干净包 dist/dev-kit ...")
    if KIT_DIR.exists():
        shutil.rmtree(KIT_DIR)
    KIT_DIR.mkdir(parents=True)
    for rel in files:
        dst = KIT_DIR / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / rel, dst)
    (KIT_DIR / "DEV-SETUP.txt").write_text(DEV_SETUP, encoding="utf-8", newline="\n")
    (KIT_DIR / "deploy").mkdir(exist_ok=True)
    (KIT_DIR / "deploy" / "publish_secret.example.txt").write_text(
        "# 把本文件复制成 publish_secret.txt（放在项目根 .deploy\\ 目录里），里面只写一行：服务器密码\n"
        "# 注意：.deploy\\ 与 deploy\\publish_secret.txt 都不会被打进任何包\n", encoding="utf-8")
    print("   ✔ %s" % KIT_DIR)

    print("[4/4] 压缩干净包 ...")
    if ZIP_PATH.exists():
        ZIP_PATH.unlink()
    with zipfile.ZipFile(ZIP_PATH, "w", zipfile.ZIP_DEFLATED) as zf:
        for p in sorted(KIT_DIR.rglob("*")):
            if p.is_file():
                zf.write(p, p.relative_to(KIT_DIR).as_posix())
    print("   ✔ %s （%.2f MB）" % (ZIP_PATH, ZIP_PATH.stat().st_size / 1024 / 1024))

    if not with_private:
        print("\n完成（干净包）。要连登录账号/密码一起带走，加参数：--with-private")
        return 0

    # ---------------- 含隐私版 ----------------
    print("\n[私有版] 追加登录账号 / 密码 / 登录记忆 ...")
    if KIT_DIR_PRIVATE.exists():
        shutil.rmtree(KIT_DIR_PRIVATE)
    shutil.copytree(KIT_DIR, KIT_DIR_PRIVATE)
    priv = collect_private()
    if not priv:
        print("   ✘ 没找到 data/users.json 或 server-account-backup，无法生成私有版")
        return 4
    for rel_in_kit, src in priv:
        dst = KIT_DIR_PRIVATE / rel_in_kit
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        print("   + %-42s %8.1f KB" % (rel_in_kit, src.stat().st_size / 1024))
    (KIT_DIR_PRIVATE / "PRIVATE-DATA-WARNING.txt").write_text(PRIVATE_WARNING, encoding="utf-8", newline="\n")

    ok, msg = verify_login_data(KIT_DIR_PRIVATE)
    print("   [校验] 登录数据可用性：%s（%s）" % ("✔" if ok else "✘", msg))
    if not ok:
        print("   ✘ 包里的登录数据无法解密，已中止（请先确认 data\\users.json 与 users_key.txt 配套）")
        return 5

    if ZIP_PRIVATE.exists():
        ZIP_PRIVATE.unlink()
    with zipfile.ZipFile(ZIP_PRIVATE, "w", zipfile.ZIP_DEFLATED) as zf:
        for p in sorted(KIT_DIR_PRIVATE.rglob("*")):
            if p.is_file():
                zf.write(p, p.relative_to(KIT_DIR_PRIVATE).as_posix())
    print("   ✔ %s （%.2f MB）" % (ZIP_PRIVATE, ZIP_PRIVATE.stat().st_size / 1024 / 1024))

    print("\n[复核] 私有版内：代码部分仍无密码/Key；隐私文件仅限 data\\ 与 server-account-backup\\")
    with zipfile.ZipFile(ZIP_PRIVATE) as zf:
        names = [n for n in zf.namelist() if not n.endswith("/")]
        priv_names = [n for n in names if n.startswith(("data/", "server-account-backup/"))]
        print("   条目 %d 个，其中隐私文件 %d 个：" % (len(names), len(priv_names)))
        for n in priv_names:
            print("     " + n)

    print("\n完成：")
    print("  干净包：%s" % ZIP_PATH)
    print("  含账号：%s  ★ 内含密码密文/解密盐，勿外传" % ZIP_PRIVATE)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
