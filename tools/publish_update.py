"""发布一个新版本到更新通道（只有你这边能发布）。

用法：
    .venv\\Scripts\\python.exe tools\\publish_update.py beta   "这次改了什么"
    .venv\\Scripts\\python.exe tools\\publish_update.py stable "稳定版说明"

做的事：
    1. 读 douyin_auto/version.py 里的 VERSION 作为版本号
    2. 用 dist\\抖音自动化助手.zip 作为更新包（没有就先去打包）
    3. 算出 sha256、大小，生成 manifest.json
    4. 用 SSH 上传到 /srv/douyin-update/<通道>/
    5. 从公网校验一次，确认客户端能检查到更新

客户端那边（朋友的软件）只会在"检查更新"时读 manifest.json，
没有上传能力 —— 发布权限只在你这边。

⚠ v1.0.24 补充说明（**只加注释，逻辑一行没改**）：
    上传的是 `dist\\抖音自动化助手.zip`（= build_exe.ps1 打出来的干净包），所以用户数据
    天然不会被上传。请**永远不要**为了"图省事"改成直接压项目根目录 —— 下面这些属于用户数据：
      · data\\users.json / data\\users.json.bak / data\\users_key.txt
        / data\\login_state.json / data\\users_avatars\\
        （登录账号：账号/昵称/等级/可逆加密的密码/"记住我"/头像）
      · 以及 data\\*.json / *.jsonl / *.xlsx、accounts\\、logs\\、config.yaml、debug\\ 等。
    一句话：**users.json 这类文件绝不进任何发布包 / 更新包。**
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import time
import urllib.request
from datetime import datetime
from pathlib import Path

import paramiko

# Windows 控制台默认 GBK：脚本里的 ✔/✘ 会直接抛 UnicodeEncodeError
# （v1.4.4 发布时真的撞到过：包已经传上去了，脚本却因为打印 ✔ 崩掉）→ 统一切到 UTF-8
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001
        pass

ROOT = Path(__file__).resolve().parent.parent

#: 服务器密码【绝不写进代码】。按下面顺序找（第一个非空生效）：
#:   1) 环境变量 DSH_SERVER_PASSWORD
#:   2) 项目根目录 .deploy\publish_secret.txt（文件内容只有一行密码；该目录不进开发包/发布包）
#:   3) 项目根目录 deploy\publish_secret.txt（同上，兼容另一种放法）
#: 都没有就报错退出，并提示怎么配。
SECRET_FILES = (ROOT / ".deploy" / "publish_secret.txt", ROOT / "deploy" / "publish_secret.txt")


def _read_secret_file() -> str:
    for p in SECRET_FILES:
        try:
            if p.is_file():
                text = p.read_text(encoding="utf-8", errors="replace").splitlines()
                if text and text[0].strip():
                    return text[0].strip()
        except Exception:  # noqa: BLE001
            continue
    return ""


def resolve_password() -> str:
    pwd = str(os.environ.get("DSH_SERVER_PASSWORD", "") or "").strip()
    if pwd:
        return pwd
    pwd = _read_secret_file()
    if pwd:
        return pwd
    return ""


HOST = os.environ.get("DSH_SERVER_HOST", "") or "127.0.0.1"
USER = os.environ.get("DSH_SERVER_USER", "") or "root"
PASSWORD = resolve_password()   # ← 由环境变量或本地密钥文件提供，代码里不含任何密码
BASE = os.environ.get("DSH_SERVER_BASE", "") or "/srv/douyin-update"
PORTS = {"stable": 8787, "beta": 8788}


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def main() -> int:
    if len(sys.argv) < 2 or sys.argv[1] not in PORTS:
        print(__doc__)
        return 1
    if not PASSWORD:
        print("缺少服务器密码：请设置环境变量 DSH_SERVER_PASSWORD，或把密码单独一行写入")
        for p in SECRET_FILES:
            print("   %s" % p)
        print("（这两个位置都不会被打进发布包/开发主体包）")
        return 2
    channel = sys.argv[1]
    notes = sys.argv[2] if len(sys.argv) > 2 else ""

    sys.path.insert(0, str(ROOT))
    from douyin_auto.version import CHANNEL_VERSION, RELEASE_NO, VERSION  # noqa: PLC0415

    pkg = next(
        (p for p in (ROOT / "dist" / "抖音自动化助手.zip", ROOT / "dist" / "DouyinAuto.zip") if p.exists()),
        None,
    )
    if pkg is None:
        print("找不到更新包：请先运行 打包exe.bat（会生成 dist\\抖音自动化助手.zip）")
        return 1

    digest = sha256_file(pkg)
    size = pkg.stat().st_size
    # 包名必须是纯 ASCII：URL 里带中文会让客户端的 HTTP 库直接报
    # "'ascii' codec can't encode characters"（朋友那边就是被这个卡住的）
    ascii_name = f"douyin-auto-{CHANNEL_VERSION}.zip"
    manifest = {
        # ★ v1.0：通道里的 version 写 **CHANNEL_VERSION（1.5.11）** —— 必须 > 1.5.10，
        #   因为用户手上的 1.5.10 老 exe 里的 updater **只比版本号**，
        #   写 "1.0" 会被它判成"更旧"→ 永远收不到这次更新。
        "version": CHANNEL_VERSION,
        # ★ v1.0：**发布序号**（单调递增）—— 新客户端判断更新的权威依据。
        "release_no": int(RELEASE_NO),
        # ★ v1.0：界面显示用的版本号（新客户端显示它；老客户端忽略未知字段）
        "display_version": VERSION,
        "package": ascii_name,
        "sha256": digest,
        "size": size,
        "channel": channel,
        "port": PORTS[channel],
        "released_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "notes": notes,
    }
    print(f"准备发布：显示版本 {VERSION}｜通道版本 {CHANNEL_VERSION}｜release_no={RELEASE_NO}"
          f" → {channel}（{size / 1024 / 1024:.1f} MB，sha256={digest[:12]}…）")

    ssh = paramiko.SSHClient()
    ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    ssh.connect(HOST, username=USER, password=PASSWORD, timeout=20, banner_timeout=30, auth_timeout=30)
    sftp = ssh.open_sftp()
    remote_dir = f"{BASE}/{channel}"
    print("上传更新包（100+ MB 可能要一会儿）…")
    sftp.put(str(pkg), f"{remote_dir}/{ascii_name}")
    with sftp.open(f"{remote_dir}/manifest.json", "w") as f:
        f.write(json.dumps(manifest, ensure_ascii=False, indent=2))
    sftp.close()
    ssh.close()
    print("  ✔ 上传完成")

    url = f"http://{HOST}:{PORTS[channel]}/manifest.json"
    print(f"校验：{url}")
    for i in range(3):
        try:
            with urllib.request.urlopen(url, timeout=10) as resp:  # noqa: S310
                got = json.loads(resp.read().decode("utf-8", "replace"))
            print("  ✔ 公网可读取：通道版本 =", got.get("version"),
                  "｜显示版本 =", got.get("display_version"),
                  "｜release_no =", got.get("release_no"),
                  "｜sha256 =", str(got.get("sha256"))[:16] + "…")
            if str(got.get("version")) != CHANNEL_VERSION:
                print(f"  ⚠ 通道版本不是 {CHANNEL_VERSION}，稍等几秒再看")
            if int(got.get("release_no") or 0) != int(RELEASE_NO):
                print(f"  ⚠ release_no 不是 {RELEASE_NO} —— 新客户端会判不出更新！")
            if str(got.get("display_version") or "") != VERSION:
                print(f"  ⚠ display_version 不是 {VERSION} —— 新客户端会显示错版本号！")
            if str(got.get("sha256")) != digest:
                print("  ⚠ sha256 与本机包不一致 —— 客户端下载后校验会失败！")
            break
        except Exception as exc:  # noqa: BLE001
            print(f"  第 {i + 1} 次读取失败：{exc}")
            time.sleep(3)
    else:
        print("  ⚠ 公网读不到 —— 请确认腾讯云安全组已放行端口", PORTS[channel])

    print("\n发布完成。客户端在「检查更新」时会看到这个版本。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
