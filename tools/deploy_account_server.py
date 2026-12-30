"""把 `server/`（账号中心服务）部署到 127.0.0.1 并装成 systemd 常驻。

凭据来源：`tools/publish_update.py` 里的 HOST / USER / PASSWORD（**本文件不写死任何密码，
也不打印**；服务器上也不会留下含密码的文件）。

用法：
    .venv\\Scripts\\python.exe tools\\deploy_account_server.py            # 部署 + 重启 + 自检
    .venv\\Scripts\\python.exe tools\\deploy_account_server.py --no-restart  # 只传文件

做的事（全部幂等，重复执行安全）：
    1. 上传 account_server.py / account_server_selftest.py / README-deploy.txt 到
       /root/douyin-account/（暂存目录）；
    2. **只在服务器上还没有 users.json 时**，用本机 data/users.json 里的账号（账号/昵称/等级/
       pwd_enc/创建时间）做一份种子库传到 /srv/douyin-accounts/users.json
       —— 已有数据绝不覆盖（改密码/登录痕迹以服务器为准，不能被本地覆盖）；
    3. 拷到 /srv/douyin-accounts/ → 跑服务器自带自检（55 项）；
    4. 写 /etc/systemd/system/douyin-account.service（Restart=always）→ enable --now；
    5. 用**公网**地址 curl /api/health 验证 200。

⚠ 不碰 8787 / 8788（/srv/douyin-update、/srv/douyin）的任何文件。
"""

from __future__ import annotations

import json
import sys
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import paramiko  # noqa: E402
import publish_update as pu  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
SRV_DIR = ROOT / "server"
STAGE_DIR = "/root/douyin-account"
DATA_DIR = "/srv/douyin-accounts"
PORT = 8790
UNIT_NAME = "douyin-account.service"
UNIT_PATH = "/etc/systemd/system/" + UNIT_NAME

UNIT_TEXT = """[Unit]
Description=Douyin Auto account center (:%(port)d)
After=network.target

[Service]
Type=simple
WorkingDirectory=%(data)s
ExecStart=/usr/bin/python3 %(data)s/account_server.py --port %(port)d --data-dir %(data)s
Restart=always
RestartSec=3
StandardOutput=append:%(data)s/service.out
StandardError=append:%(data)s/service.err

[Install]
WantedBy=multi-user.target
""" % {"port": PORT, "data": DATA_DIR}


def seed_payload() -> dict:
    """用本机 data/users.json 生成服务器种子库（只取账号字段，不带任何本地路径）。"""
    local = ROOT / "data" / "users.json"
    raw = json.loads(local.read_text(encoding="utf-8"))
    users = []
    for one in raw.get("users") or []:
        acc = str(one.get("account") or "").strip()
        if not acc:
            continue
        users.append({
            "account": acc,
            "nickname": str(one.get("nickname") or acc),
            "level": str(one.get("level") or "member"),
            "pwd_enc": str(one.get("pwd_enc") or ""),
            "avatar": "",
            "created_at": str(one.get("created_at") or ""),
            "last_login": str(one.get("last_login") or ""),
            "login_count": int(one.get("login_count") or 0),
            "login_history": [str(x) for x in (one.get("login_history") or [])],
            "sessions": [],
        })
    return {
        "version": 1,
        "key_hint": "server-seeded-from-local",
        "users": users,
        "meta": {"pwd_version_map": {u["account"]: 1 for u in users}},
    }


def sh(ssh, cmd: str, quiet: bool = False) -> str:
    _in, out, err = ssh.exec_command(cmd, timeout=120)
    text = out.read().decode("utf-8", "replace")
    errtext = err.read().decode("utf-8", "replace")
    full = (text + (("\n[stderr]\n" + errtext) if errtext.strip() else "")).strip()
    if not quiet:
        print("$ " + cmd)
        print(full)
        print("-" * 66)
    return full


def main() -> int:
    no_restart = "--no-restart" in sys.argv
    print("=" * 66)
    print("部署账号中心到 %s:%d（数据目录 %s）" % (pu.HOST, PORT, DATA_DIR))
    print("=" * 66)

    ssh = paramiko.SSHClient()
    ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    ssh.connect(pu.HOST, username=pu.USER, password=pu.PASSWORD, timeout=20,
                banner_timeout=30, auth_timeout=30)
    sftp = ssh.open_sftp()

    def ensure_dir(path: str) -> None:
        try:
            sftp.stat(path)
        except IOError:
            sftp.mkdir(path)

    ensure_dir(STAGE_DIR)
    ensure_dir(DATA_DIR)

    print("① 上传 server/ 文件 …")
    for name in ("account_server.py", "account_server_selftest.py", "README-deploy.txt"):
        local = SRV_DIR / name
        sftp.put(str(local), "%s/%s" % (STAGE_DIR, name))
        print("   ✔ %s（%d 字节）" % (name, local.stat().st_size))

    # ② 种子账号库：**服务器上已有的 users.json 绝不覆盖**
    try:
        sftp.stat("%s/users.json" % DATA_DIR)
        have_data = True
    except IOError:
        have_data = False
    if have_data:
        print("② 服务器上已有 users.json → **不覆盖**（以服务器数据为准）")
    else:
        seed = seed_payload()
        text = json.dumps(seed, ensure_ascii=False, indent=2)
        with sftp.open("%s/users.json" % DATA_DIR, "w") as fp:
            fp.write(text)
        print("② 已上传种子账号库：%d 个账号（沿用本地 pwd_enc，密码不变）" % len(seed["users"]))

    # ③ 拷入运行目录 + 自检
    print("③ 安装到运行目录并跑服务器自检 …")
    sh(ssh, "cp -f %s/account_server.py %s/account_server.py" % (STAGE_DIR, DATA_DIR))
    sh(ssh, "cp -f %s/account_server_selftest.py %s/account_server_selftest.py"
            % (STAGE_DIR, DATA_DIR))
    sh(ssh, "cp -f %s/README-deploy.txt %s/README-deploy.txt" % (STAGE_DIR, DATA_DIR))
    sh(ssh, "cd %s && python3 account_server_selftest.py 2>&1 | tail -4" % DATA_DIR)

    # ④ systemd
    print("④ 安装 systemd 常驻服务 …")
    with sftp.open("%s/%s" % (STAGE_DIR, UNIT_NAME), "w") as fp:
        fp.write(UNIT_TEXT)
    sh(ssh, "cp -f %s/%s %s" % (STAGE_DIR, UNIT_NAME, UNIT_PATH))
    sh(ssh, "systemctl daemon-reload")
    sh(ssh, "systemctl enable %s 2>&1 | tail -2" % UNIT_NAME)
    if no_restart:
        print("   （--no-restart：跳过启动）")
    else:
        # 老进程（手动起的）先停掉，再让 systemd 接管
        sh(ssh, "pkill -f 'account_server.py --port %d' || true" % PORT, quiet=True)
        sh(ssh, "sleep 1; systemctl restart %s; sleep 2; systemctl is-active %s" %
           (UNIT_NAME, UNIT_NAME))
        sh(ssh, "systemctl status %s --no-pager -l 2>&1 | head -12" % UNIT_NAME)
        sh(ssh, "ss -lntp | grep %d || echo '8790 没在听！'" % PORT)
    sftp.close()
    ssh.close()

    # ⑤ 公网验证
    url = "http://%s:%d/api/health" % (pu.HOST, PORT)
    print("⑤ 公网验证：%s" % url)
    ok = False
    for i in range(6):
        try:
            with urllib.request.urlopen(url, timeout=8) as resp:  # noqa: S310
                body = json.loads(resp.read().decode("utf-8", "replace"))
            print("   ✔ HTTP %s → %s" % (resp.status, json.dumps(body, ensure_ascii=False)))
            ok = bool(body.get("ok"))
            break
        except Exception as exc:  # noqa: BLE001
            print("   第 %d 次没通（%s）→ 2 秒后重试" % (i + 1, exc))
            time.sleep(2)
    if not ok:
        print("   ✘ 公网仍然访问不了 —— 检查腾讯云安全组是否放行 %d" % PORT)
        return 2

    # Windows 上没有 curl 也能看到同样内容（有 curl 就直接给命令）
    print("\n报告用命令：curl -s -m 8 %s" % url)
    print("部署完成。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
