"""迁移前备份：把旧服务器上的账号中心数据 + 服务配置 + 更新通道清单 拉到本地。

用法：
    .venv\\Scripts\\python.exe tools\\backup_server_before_migration.py

备份位置：migration\\backup-<时间戳>\\
安全：不打印、不落盘任何明文密码（只校验"能否解密成功"）。
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import sys
import time
from pathlib import Path

import paramiko

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

from publish_update import HOST, PASSWORD, USER  # noqa: E402

DEFAULT_SALT = "douyin-account-center-v1"
DATA_DIR = os.environ.get("DS_DATA_DIR", "") or "/srv/douyin-accounts"
SERVICE_FILE = os.environ.get("DS_SERVICE_FILE", "") or "/etc/systemd/system/douyin-account.service"

INVENTORY_CMDS = [
    ("uname", "uname -a"),
    ("python", "python3 -V 2>&1 || python -V 2>&1"),
    ("ports", "ss -lntp 2>/dev/null | grep -E ':(8787|8788|8790|8090|8091)' || netstat -lntp 2>/dev/null | grep -E ':(8787|8788|8790|8090|8091)'"),
    ("services", "systemctl list-units --type=service --state=running --no-pager 2>/dev/null | grep -Ei 'douyin|account|update' || true"),
    ("units", "systemctl list-unit-files --no-pager 2>/dev/null | grep -Ei 'douyin' || true"),
    ("disk", "df -h / /root 2>/dev/null | head -5"),
    ("datadir", "ls -la %s 2>/dev/null" % DATA_DIR),
    ("manifest_dirs", "find /root /opt /srv /var/www /home -maxdepth 4 -name 'manifest.json' 2>/dev/null | head -20"),
    ("zip_dirs", "find /root /opt /srv /var/www /home -maxdepth 4 -name 'douyin-auto-*.zip' 2>/dev/null | head -20"),
    ("firewall", "which firewall-cmd >/dev/null 2>&1 && firewall-cmd --list-ports 2>/dev/null; which ufw >/dev/null 2>&1 && ufw status 2>/dev/null; true"),
]


def _keystream(account: str, length: int, salt: str) -> bytes:
    if length <= 0:
        return b""
    seed = ("%s|%s|pwd-v1" % (salt or DEFAULT_SALT, account or "")).encode("utf-8")
    key = hashlib.sha256(seed).digest()
    out = bytearray()
    counter = 0
    while len(out) < length:
        out.extend(hashlib.sha256(key + counter.to_bytes(4, "big")).digest())
        counter += 1
    return bytes(out[:length])


def decrypt_pwd(enc: str, account: str, salt: str) -> str:
    txt = str(enc or "").strip()
    if not txt:
        return ""
    try:
        raw = base64.b64decode(txt.encode("ascii"), validate=False)
        ks = _keystream(account, len(raw), salt)
        return bytes(b ^ k for b, k in zip(raw, ks)).decode("utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        return ""


def main() -> int:
    stamp = time.strftime("%Y%m%d-%H%M%S")
    out_dir = ROOT / "migration" / ("backup-" + stamp)
    out_dir.mkdir(parents=True, exist_ok=True)
    print("[1/4] 连接 %s ..." % HOST)
    ssh = paramiko.SSHClient()
    ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    ssh.connect(HOST, username=USER, password=PASSWORD, timeout=20)
    sftp = ssh.open_sftp()

    print("[2/4] 下载账号中心数据 ...")
    got = []
    for name in ("users.json", "users.json.bak", "users_key.txt"):
        remote = "%s/%s" % (DATA_DIR, name)
        local = out_dir / name
        try:
            sftp.get(remote, str(local))
            got.append((name, local.stat().st_size))
            print("    %-18s %d 字节" % (name, local.stat().st_size))
        except Exception as exc:  # noqa: BLE001
            print("    %-18s 失败：%s" % (name, exc))
    try:
        sftp.get(SERVICE_FILE, str(out_dir / "douyin-account.service"))
        print("    %-18s ok" % "systemd unit")
    except Exception as exc:  # noqa: BLE001
        print("    %-18s 失败：%s" % ("systemd unit", exc))

    print("[3/4] 采集服务器环境清单 ...")
    lines = []
    for tag, cmd in INVENTORY_CMDS:
        try:
            _in, out, err = ssh.exec_command(cmd, timeout=25)
            text = out.read().decode("utf-8", "replace").strip()
            if not text:
                text = err.read().decode("utf-8", "replace").strip()
        except Exception as exc:  # noqa: BLE001
            text = "命令失败：%s" % exc
        lines.append("===== %s =====\n%s\n" % (tag, text or "(空)"))
        print("    %s ok" % tag)
    # 更新通道的 manifest
    manifests = []
    try:
        _in, out, _err = ssh.exec_command(INVENTORY_CMDS[7][1], timeout=25)
        manifests = [x.strip() for x in out.read().decode("utf-8", "replace").splitlines() if x.strip()]
    except Exception:  # noqa: BLE001
        pass
    for i, remote in enumerate(manifests[:6]):
        local = out_dir / ("manifest-%d.json" % i)
        try:
            sftp.get(remote, str(local))
            (out_dir / ("manifest-%d.path.txt" % i)).write_text(remote, encoding="utf-8")
            print("    manifest: %s" % remote)
        except Exception as exc:  # noqa: BLE001
            print("    manifest 下载失败 %s：%s" % (remote, exc))
    (out_dir / "inventory.txt").write_text("\n".join(lines), encoding="utf-8")

    print("[4/4] 校验备份可用性 ...")
    users_path = out_dir / "users.json"
    key_path = out_dir / "users_key.txt"
    ok = True
    summary = []
    if users_path.exists():
        payload = json.loads(users_path.read_text(encoding="utf-8"))
        users = payload.get("users") or []
        salt = ""
        if key_path.exists():
            # 服务端只取 users_key.txt 的【第一行】作为盐（后续行是注释）
            salt = (key_path.read_text(encoding="utf-8", errors="replace").splitlines() or [""])[0].strip()
        summary.append("账号数=%d" % len(users))
        for u in users:
            acc = str(u.get("account") or "")
            pwd = decrypt_pwd(u.get("pwd_enc") or "", acc, salt)
            readable = bool(pwd) and all(32 <= ord(ch) < 127 for ch in pwd)
            summary.append(
                "  %-12s 等级=%-10s 昵称=%-10s 密码可解密=%-5s 长度=%d 最近登录=%s"
                % (acc, u.get("level"), u.get("nickname"), readable, len(pwd), u.get("last_login") or "（无）")
            )
            ok = ok and readable
    else:
        ok = False
        summary.append("users.json 未取到！")
    (out_dir / "verify.txt").write_text("\n".join(summary), encoding="utf-8")
    print("\n".join("    " + s for s in summary))

    meta = {
        "host": HOST,
        "user": USER,
        "taken_at": stamp,
        "files": got,
        "manifests": manifests,
        "decrypt_ok": ok,
    }
    (out_dir / "backup-meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")

    sftp.close()
    ssh.close()
    print("\n备份目录：%s" % out_dir)
    print("解密校验：%s" % ("全部通过 ✔" if ok else "有失败 ✘"))
    return 0 if ok else 2


if __name__ == "__main__":
    raise SystemExit(main())
