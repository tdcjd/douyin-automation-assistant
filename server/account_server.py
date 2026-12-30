#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""抖音自动化助手 · **账号中心服务**（v1.0.27 新增；纯标准库，不依赖任何第三方包）。

为什么要有它（用户口径）：
    「开发程序员改账号密码，要**对所有电脑生效**（以服务器为准）；某个账号正在别处使用时
      被改密码 → 那台电脑**立刻停止任务并弹登录窗**；每台电脑的登录状态/登录时间上传服务器，
      开发程序员可在任意电脑查看。」

它做什么：
    · 存一份**以服务器为准**的账号库（账号/昵称/等级/可逆加密的密码/登录痕迹/会话）；
    · 发/校验登录 token（心跳每 10 秒一次）；
    · 改密码 / 踢人 → 该账号**所有 token 立刻失效**（客户端心跳收到 401 就停任务 + 弹登录窗）；
    · 给开发程序员的面板提供明文密码、在线状态、设备/主机/IP、登录记录。

接口（全部 JSON，UTF-8）：
    POST /api/login                {account, password, device_id, host, app_version}
    POST /api/heartbeat            {token}
    POST /api/logout               {token}
    GET  /api/admin/users          ?admin_account=&admin_password=
    POST /api/admin/set_password   {admin_account, admin_password, account, password}
    POST /api/admin/user           {admin_account, admin_password, action:add|update|delete, ...}
    POST /api/admin/kick           {admin_account, admin_password, account}
    GET  /api/admin/sessions       ?admin_account=&admin_password=
    GET  /api/health               → {ok, version, users}

命令行：
    python3 account_server.py                     # 默认 0.0.0.0:8790，数据在 <脚本目录>/data/
    python3 account_server.py --port 8790 --data-dir /srv/douyin-accounts
    python3 account_server.py --selftest          # 不开端口，只跑内部自检

Python 兼容性：**3.6+**（不用海象运算符 / str.removeprefix / dataclass 等 3.7+ 才有的东西），
因为服务器上可能只有老 python3。
"""

import argparse
import base64
import hashlib
import json
import os
import signal
import sys
import threading
import time
import traceback
from collections import deque
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn
from urllib.parse import parse_qs, urlparse

# ============================================================
#  常量
# ============================================================
SERVER_NAME = "douyin-account-center"
SERVER_VERSION = "1.0.27"
DEFAULT_PORT = 8790
DEFAULT_HOST = "0.0.0.0"

DATA_DIR_DEFAULT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
USERS_FILE = "users.json"
USERS_BAK = "users.json.bak"
KEY_FILE = "users_key.txt"
LOG_FILE = "server.log"

#: 与客户端 `douyin_auto/users.py` **完全一致**的固定盐 + 密钥流派生（可逆加密，能解出明文）。
DEFAULT_SALT = "douyin-auto-desktop-local-salt-v1"
DEFAULT_PASSWORD = "123456"
HISTORY_MAX = 50
SESSIONS_MAX = 50
#: 心跳间隔 10 秒 → 最近 30 秒内有心跳就算「在线」。
ONLINE_WINDOW = 30.0
#: token 有效期（30 天）；过期 → 心跳 401 reason=expired
SESSION_TTL = 30 * 24 * 3600
LEVELS = ("developer", "boss", "leader", "member")
LEVEL_CN = {
    "developer": "开发程序员",
    "boss": "老板",
    "leader": "组长",
    "member": "组员",
}
LEVEL_ALIASES = {
    "developer": "developer", "dev": "developer", "开发程序员": "developer", "开发": "developer",
    "boss": "boss", "老板": "boss",
    "leader": "leader", "组长": "leader",
    "member": "member", "组员": "member", "成员": "member",
}
INITIAL_USERS = (
    ("1000000000", "开发程序员", "developer"),
    ("111", "老板", "boss"),
    ("222", "组长", "leader"),
    ("333", "组员一", "member"),
    ("444", "组员二", "member"),
)
#: 限速：每个 IP 每个桶在窗口内最多几次（简单内存计数，防爆破）
RATE_RULES = {
    "login": (20, 60.0),      # 登录：20 次/分钟
    "admin": (120, 60.0),     # 管理接口：120 次/分钟
    "beat": (180, 60.0),      # 心跳：180 次/分钟（10 秒一次 → 6 次/分钟，绰绰有余）
}


def now_text():
    return time.strftime("%Y-%m-%d %H:%M:%S")


def level_of(raw):
    txt = str(raw if raw is not None else "").strip()
    if txt in LEVEL_ALIASES:
        return LEVEL_ALIASES[txt]
    return LEVEL_ALIASES.get(txt.lower(), "member")


def level_cn(raw):
    return LEVEL_CN.get(level_of(raw), "组员")


# ============================================================
#  密码：可逆加密（和客户端 users.py 同一套算法，能解出明文给面板显示）
# ============================================================
def _keystream(account, length, salt):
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


def encrypt_pwd(password, account, salt=""):
    raw = str(password if password is not None else "").encode("utf-8")
    ks = _keystream(str(account or ""), len(raw), salt)
    return base64.b64encode(bytes(b ^ k for b, k in zip(raw, ks))).decode("ascii")


def decrypt_pwd(enc, account, salt=""):
    txt = str(enc if enc is not None else "").strip()
    if not txt:
        return ""
    try:
        raw = base64.b64decode(txt.encode("ascii"), validate=False)
    except Exception:  # noqa: BLE001
        return ""
    try:
        ks = _keystream(str(account or ""), len(raw), salt)
        return bytes(b ^ k for b, k in zip(raw, ks)).decode("utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        return ""


# ============================================================
#  日志（写入 server.log；**绝不写明文密码**）
# ============================================================
class ServerLog(object):
    def __init__(self, path, echo=True):
        self.path = path
        self.echo = echo
        self._lock = threading.Lock()
        try:
            parent = os.path.dirname(os.path.abspath(path))
            if parent and not os.path.isdir(parent):
                os.makedirs(parent)
        except Exception:  # noqa: BLE001
            pass

    def _rotate_if_needed(self):
        try:
            if os.path.exists(self.path) and os.path.getsize(self.path) > 5 * 1024 * 1024:
                bak = self.path + ".1"
                try:
                    if os.path.exists(bak):
                        os.remove(bak)
                    os.replace(self.path, bak)
                except Exception:  # noqa: BLE001
                    pass
        except Exception:  # noqa: BLE001
            pass

    def write(self, level, msg, *args):
        try:
            if args:
                try:
                    text = msg % args
                except Exception:  # noqa: BLE001
                    text = msg + " " + repr(args)
            else:
                text = str(msg)
        except Exception:  # noqa: BLE001
            text = str(msg)
        line = "%s %-5s %s" % (now_text(), str(level).upper(), text)
        with self._lock:
            self._rotate_if_needed()
            try:
                with open(self.path, "a", encoding="utf-8", errors="replace") as fp:
                    fp.write(line + "\n")
            except Exception:  # noqa: BLE001
                pass
        if self.echo:
            try:
                print(line, flush=True)
            except Exception:  # noqa: BLE001
                pass

    def info(self, msg, *args):
        self.write("INFO", msg, *args)

    def warning(self, msg, *args):
        self.write("WARN", msg, *args)

    def error(self, msg, *args):
        self.write("ERROR", msg, *args)


# ============================================================
#  账号库（users.json 的读写 + 会话 + 版本号）
# ============================================================
class AccountStore(object):
    """服务器端的账号库。所有读改写都在一把 RLock 里完成（多线程 HTTP 也安全）。"""

    def __init__(self, data_dir, logger=None, seed_initial=True):
        self.dir = str(data_dir)
        self.path = os.path.join(self.dir, USERS_FILE)
        self.bak_path = os.path.join(self.dir, USERS_BAK)
        self.key_path = os.path.join(self.dir, KEY_FILE)
        self.log = logger or ServerLog(os.path.join(self.dir, LOG_FILE), echo=False)
        self._lock = threading.RLock()
        self._payload = None
        self.loaded_from_bak = False
        self.load_error = ""
        try:
            if not os.path.isdir(self.dir):
                os.makedirs(self.dir)
        except Exception as exc:  # noqa: BLE001
            self.load_error = str(exc)
        self.reload(seed_initial=seed_initial)

    # ---------- 底层 ----------
    def salt(self):
        try:
            if os.path.exists(self.key_path):
                with open(self.key_path, "r", encoding="utf-8", errors="replace") as fp:
                    first = (fp.readline() or "").strip()
                if first:
                    return first
        except Exception:  # noqa: BLE001
            pass
        return DEFAULT_SALT

    def encrypt(self, password, account):
        return encrypt_pwd(password, account, self.salt())

    def decrypt(self, enc, account):
        return decrypt_pwd(enc, account, self.salt())

    def _atomic_write(self, path, payload):
        tmp = path + ".tmp%d" % os.getpid()
        try:
            data = json.dumps(payload, ensure_ascii=False, indent=2)
            with open(tmp, "w", encoding="utf-8", newline="\n") as fp:
                fp.write(data)
                fp.flush()
                try:
                    os.fsync(fp.fileno())
                except Exception:  # noqa: BLE001
                    pass
            os.replace(tmp, path)
            return True
        except Exception as exc:  # noqa: BLE001
            self.log.error("写入 %s 失败：%s", path, exc)
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except Exception:  # noqa: BLE001
                pass
            return False

    def _write_key_file(self):
        try:
            if os.path.exists(self.key_path):
                return
            with open(self.key_path, "w", encoding="utf-8", newline="\n") as fp:
                fp.write(DEFAULT_SALT + "\n")
                fp.write("# 这个文件只用于账号密码的可逆加解密（固定盐 + 账号派生密钥）。\n")
                fp.write("# 删掉也没关系：程序里还内置了一份同样的盐。\n")
        except Exception as exc:  # noqa: BLE001
            self.log.warning("写 %s 失败（忽略）：%s", self.key_path, exc)

    def _empty_payload(self):
        return {"version": 1, "key_hint": "server", "users": [], "meta": {"pwd_version_map": {}}}

    def _normalize_payload(self, raw):
        payload = self._empty_payload()
        if isinstance(raw, dict):
            payload["version"] = int(raw.get("version") or 1)
            payload["key_hint"] = str(raw.get("key_hint") or "server")
            users = raw.get("users")
            meta = raw.get("meta") if isinstance(raw.get("meta"), dict) else {}
            payload["meta"] = dict(meta)
            out = []
            if isinstance(users, list):
                for one in users:
                    if not isinstance(one, dict):
                        continue
                    acc = str(one.get("account") or "").strip()
                    if not acc:
                        continue
                    hist = one.get("login_history")
                    if not isinstance(hist, list):
                        hist = []
                    sessions = one.get("sessions")
                    if not isinstance(sessions, list):
                        sessions = []
                    clean_sessions = []
                    for s in sessions:
                        if isinstance(s, dict) and str(s.get("token") or ""):
                            clean_sessions.append(s)
                    out.append({
                        "account": acc,
                        "nickname": str(one.get("nickname") or acc),
                        "level": level_of(one.get("level")),
                        "pwd_enc": str(one.get("pwd_enc") or ""),
                        "avatar": str(one.get("avatar") or ""),
                        "created_at": str(one.get("created_at") or now_text()),
                        "last_login": str(one.get("last_login") or ""),
                        "login_count": int(one.get("login_count") or 0),
                        "login_history": [str(x) for x in hist][-HISTORY_MAX:],
                        "sessions": clean_sessions[-SESSIONS_MAX:],
                    })
            payload["users"] = out
        meta = payload.get("meta")
        if not isinstance(meta.get("pwd_version_map"), dict):
            meta["pwd_version_map"] = {}
        for one in payload["users"]:
            v = meta["pwd_version_map"].get(one["account"])
            try:
                meta["pwd_version_map"][one["account"]] = int(v) if v is not None else 1
            except Exception:  # noqa: BLE001
                meta["pwd_version_map"][one["account"]] = 1
        return payload

    def _load_file(self, path):
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as fp:
                return self._normalize_payload(json.loads(fp.read()))
        except Exception as exc:  # noqa: BLE001
            self.load_error = str(exc)
            return None

    def reload(self, seed_initial=True):
        """从磁盘读（坏文件 → 用 .bak；都没有 → 建 5 个初始账号）。"""
        with self._lock:
            self._write_key_file()
            payload = None
            if os.path.exists(self.path):
                payload = self._load_file(self.path)
                if payload is not None and not payload.get("users"):
                    payload = None
                if payload is None and os.path.exists(self.bak_path):
                    payload = self._load_file(self.bak_path)
                    if payload is not None and payload.get("users"):
                        self.loaded_from_bak = True
                        self.log.warning("users.json 损坏 → 已用 users.json.bak 恢复（%d 个账号）",
                                         len(payload.get("users") or []))
                    else:
                        payload = None
            if payload is None:
                payload = self._empty_payload()
                if seed_initial:
                    for acc, nick, lv in INITIAL_USERS:
                        payload["users"].append(self._new_user(acc, nick, lv, DEFAULT_PASSWORD))
                    self.log.info("初始化账号库：%d 个初始账号（未指定密码，用内置默认值）",
                                  len(payload["users"]))
                    self._atomic_write(self.path, payload)
            self._payload = payload
            return payload

    def _backup(self):
        try:
            if os.path.exists(self.path) and os.path.getsize(self.path) > 0:
                import shutil
                shutil.copyfile(self.path, self.bak_path)
        except Exception as exc:  # noqa: BLE001
            self.log.warning("备份 users.json 失败（忽略）：%s", exc)

    def save(self):
        with self._lock:
            self._backup()
            return self._atomic_write(self.path, self._payload)

    # ---------- 读 ----------
    def users(self):
        with self._lock:
            return [dict(u) for u in (self._payload or {}).get("users") or []]

    def get(self, account):
        acc = str(account or "").strip()
        if not acc:
            return None
        with self._lock:
            for u in (self._payload or {}).get("users") or []:
                if u.get("account") == acc:
                    return dict(u)
        return None

    def count(self):
        return len(self.users())

    def plain_password(self, account):
        user = self.get(account)
        if not user:
            return ""
        return self.decrypt(user.get("pwd_enc"), user.get("account"))

    def pwd_version(self, account):
        acc = str(account or "").strip()
        with self._lock:
            vmap = ((self._payload or {}).get("meta") or {}).get("pwd_version_map") or {}
            try:
                return int(vmap.get(acc) or 1)
            except Exception:  # noqa: BLE001
                return 1

    def _new_user(self, account, nickname, level, password):
        return {
            "account": str(account),
            "nickname": str(nickname or account),
            "level": level_of(level),
            "pwd_enc": self.encrypt(password, str(account)),
            "avatar": "",
            "created_at": now_text(),
            "last_login": "",
            "login_count": 0,
            "login_history": [],
            "sessions": [],
        }

    # ---------- 会话 ----------
    def _find_session(self, token):
        """返回 (user, session) 的引用（直接指到 payload 里的对象，改它就是改库）。"""
        tk = str(token or "").strip()
        if not tk:
            return None, None
        with self._lock:
            for user in (self._payload or {}).get("users") or []:
                for sess in user.get("sessions") or []:
                    if str(sess.get("token") or "") == tk:
                        return user, sess
        return None, None

    def _new_token(self, account):
        seed = "%s|%s|%s|%s" % (account, time.time(), os.getpid(), threading.current_thread().name)
        return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:40]

    @staticmethod
    def _alive(sess, pwd_version):
        if not isinstance(sess, dict):
            return False
        if sess.get("kicked"):
            return False
        try:
            if int(sess.get("pwd_version") or 0) != int(pwd_version):
                return False
        except Exception:  # noqa: BLE001
            return False
        if SESSION_TTL > 0 and float(sess.get("last_beat_ts") or 0) > 0:
            if time.time() - float(sess.get("last_beat_ts")) > SESSION_TTL:
                return False
        return True

    def _online(self, user, pwd_version):
        for sess in user.get("sessions") or []:
            if not self._alive(sess, pwd_version):
                continue
            try:
                if time.time() - float(sess.get("last_beat_ts") or 0) <= ONLINE_WINDOW:
                    return True
            except Exception:  # noqa: BLE001
                continue
        return False

    # ---------- 业务：登录 / 心跳 / 登出 ----------
    def verify(self, account, password):
        """返回 (ok, error_code)。error_code ∈ bad_account / bad_password。"""
        user = self.get(account)
        if user is None:
            return False, "bad_account"
        if self.decrypt(user.get("pwd_enc"), user.get("account")) != str(
                password if password is not None else ""):
            return False, "bad_password"
        return True, ""

    def login(self, account, password, device_id="", host="", ip="", app_version=""):
        acc = str(account or "").strip()
        ok, err = self.verify(acc, password)
        if not ok:
            return False, err
        stamp = now_text()
        token = self._new_token(acc)
        with self._lock:
            user = None
            for one in (self._payload or {}).get("users") or []:
                if one.get("account") == acc:
                    user = one
                    break
            if user is None:
                return False, "bad_account"
            pv = self.pwd_version(acc)
            hist = list(user.get("login_history") or [])
            hist.append(stamp)
            user["login_history"] = hist[-HISTORY_MAX:]
            user["last_login"] = stamp
            user["login_count"] = int(user.get("login_count") or 0) + 1
            if str(app_version or ""):
                user["last_app_version"] = str(app_version)
            sessions = [s for s in (user.get("sessions") or [])
                        if isinstance(s, dict) and str(s.get("token") or "")]
            # 顺手清掉过期很久/已被踢的会话（只留最近 SESSIONS_MAX 个）
            sessions.append({
                "token": token,
                "device_id": str(device_id or ""),
                "host": str(host or ""),
                "ip": str(ip or ""),
                "issued_at": stamp,
                "last_beat": stamp,
                "last_beat_ts": time.time(),
                "pwd_version": pv,
                "app_version": str(app_version or ""),
                "kicked": False,
            })
            user["sessions"] = sessions[-SESSIONS_MAX:]
            if not self.save():
                return False, "save_failed"
            snapshot = dict(user)
        self.log.info("登录成功：account=%s ip=%s host=%s device=%s（第 %d 次）",
                      acc, ip or "-", host or "-", device_id or "-", snapshot.get("login_count"))
        return True, {
            "token": token,
            "user": {
                "account": snapshot.get("account"),
                "nickname": snapshot.get("nickname"),
                "level": snapshot.get("level"),
                "avatar": snapshot.get("avatar") or "",
                "login_count": snapshot.get("login_count"),
                "last_login": snapshot.get("last_login"),
            },
            "pwd_version": self.pwd_version(acc),
            "server_time": stamp,
        }

    def heartbeat(self, token):
        """返回 dict：{ok:True, server_time} 或 {ok:False, reason:...}。"""
        user, sess = self._find_session(token)
        if user is None or sess is None:
            return {"ok": False, "reason": "unknown"}
        acc = str(user.get("account") or "")
        pv = self.pwd_version(acc)
        if sess.get("kicked"):
            return {"ok": False, "reason": "kicked"}
        try:
            same = int(sess.get("pwd_version") or 0) == int(pv)
        except Exception:  # noqa: BLE001
            same = False
        if not same:
            return {"ok": False, "reason": "password_changed"}
        if SESSION_TTL > 0:
            try:
                if time.time() - float(sess.get("last_beat_ts") or 0) > SESSION_TTL:
                    return {"ok": False, "reason": "expired"}
            except Exception:  # noqa: BLE001
                pass
        with self._lock:
            sess["last_beat"] = now_text()
            sess["last_beat_ts"] = time.time()
            self.save()
        return {"ok": True, "server_time": now_text(), "online": True,
                "account": acc, "pwd_version": pv}

    def logout(self, token):
        user, sess = self._find_session(token)
        if user is None or sess is None:
            return False, "unknown"
        with self._lock:
            try:
                user["sessions"] = [s for s in (user.get("sessions") or []) if s is not sess]
                self.save()
            except Exception as exc:  # noqa: BLE001
                self.log.warning("登出时写库失败（忽略）：%s", exc)
                return False, "save_failed"
        self.log.info("登出：account=%s", user.get("account"))
        return True, ""

    # ---------- 业务：管理 ----------
    def admin_users(self):
        out = []
        with self._lock:
            for u in (self._payload or {}).get("users") or []:
                acc = str(u.get("account") or "")
                pv = self.pwd_version(acc)
                sessions = []
                for s in u.get("sessions") or []:
                    if not isinstance(s, dict):
                        continue
                    sessions.append({
                        "device_id": str(s.get("device_id") or ""),
                        "host": str(s.get("host") or ""),
                        "ip": str(s.get("ip") or ""),
                        "issued_at": str(s.get("issued_at") or ""),
                        "last_beat": str(s.get("last_beat") or ""),
                        "online": bool(self._alive(s, pv) and
                                       self._recent(s.get("last_beat_ts"))),
                        "kicked": bool(s.get("kicked")),
                        "pwd_version": int(s.get("pwd_version") or 0),
                    })
                # 只在线的排前面（面板好看一点）
                sessions.sort(key=lambda x: (not x["online"], x["last_beat"]), reverse=False)
                out.append({
                    "account": acc,
                    "nickname": str(u.get("nickname") or acc),
                    "level": level_of(u.get("level")),
                    "level_cn": level_cn(u.get("level")),
                    "password": self.decrypt(u.get("pwd_enc"), acc),
                    "last_login": str(u.get("last_login") or ""),
                    "login_count": int(u.get("login_count") or 0),
                    "login_history": [str(x) for x in (u.get("login_history") or [])],
                    "online": self._online(u, pv),
                    "pwd_version": pv,
                    "sessions": sessions,
                })
        return out

    @staticmethod
    def _recent(ts):
        try:
            return (time.time() - float(ts or 0)) <= ONLINE_WINDOW
        except Exception:  # noqa: BLE001
            return False

    def set_password(self, account, password):
        acc = str(account or "").strip()
        pwd = str(password if password is not None else "")
        if not pwd:
            return False, "密码不能为空", 0, 0
        with self._lock:
            user = None
            for one in (self._payload or {}).get("users") or []:
                if one.get("account") == acc:
                    user = one
                    break
            if user is None:
                return False, "没有这个账号：%s" % acc, 0, 0
            user["pwd_enc"] = self.encrypt(pwd, acc)
            vmap = (self._payload.get("meta") or {}).setdefault("pwd_version_map", {})
            old = int(vmap.get(acc) or 1)
            new_version = old + 1
            vmap[acc] = new_version
            invalidated = 0
            for s in user.get("sessions") or []:
                if not isinstance(s, dict):
                    continue
                try:
                    if int(s.get("pwd_version") or 0) != new_version:
                        invalidated += 1
                except Exception:  # noqa: BLE001
                    invalidated += 1
            if not self.save():
                return False, "保存 users.json 失败", old, 0
        self.log.info("改密码：account=%s → pwd_version=%d（%d 个旧 token 立刻失效）",
                      acc, new_version, invalidated)
        return True, "已修改账号 %s 的密码（pwd_version=%d）" % (acc, new_version), new_version, invalidated

    def add_user(self, account, nickname="", level="member", password=""):
        acc = str(account or "").strip()
        if not acc:
            return False, "账号不能为空"
        if len(acc) > 32:
            return False, "账号最多 32 个字符"
        with self._lock:
            if self.get(acc) is not None:
                return False, "账号 %s 已经存在了" % acc
            user = self._new_user(acc, nickname or acc, level, password or DEFAULT_PASSWORD)
            (self._payload.get("users") or []).append(user)
            vmap = (self._payload.get("meta") or {}).setdefault("pwd_version_map", {})
            vmap.setdefault(acc, 1)
            if not self.save():
                return False, "保存 users.json 失败"
        self.log.info("新增账号：account=%s 昵称=%s 等级=%s", acc, nickname or acc, level_cn(level))
        return True, "已新增账号 %s（%s）" % (acc, level_cn(level))

    def update_user(self, account, nickname=None, level=None, password=None):
        acc = str(account or "").strip()
        with self._lock:
            user = None
            for one in (self._payload or {}).get("users") or []:
                if one.get("account") == acc:
                    user = one
                    break
            if user is None:
                return False, "没有这个账号：%s" % acc
            changed = []
            if nickname is not None:
                name = str(nickname).strip()
                if not name:
                    return False, "昵称不能为空"
                user["nickname"] = name
                changed.append("nickname")
            if level is not None:
                user["level"] = level_of(level)
                changed.append("level")
            if password is not None:
                pwd = str(password)
                if not pwd:
                    return False, "密码不能为空"
                user["pwd_enc"] = self.encrypt(pwd, acc)
                vmap = (self._payload.get("meta") or {}).setdefault("pwd_version_map", {})
                vmap[acc] = int(vmap.get(acc) or 1) + 1
                changed.append("password")
                self.log.info("改密码（编辑账号）：account=%s → pwd_version=%d", acc, vmap[acc])
            if not changed:
                return False, "没有要改的内容"
            if not self.save():
                return False, "保存 users.json 失败"
        return True, "已更新账号 %s（%s）" % (acc, "、".join(changed))

    def delete_user(self, account, actor=""):
        acc = str(account or "").strip()
        if actor and str(actor).strip() == acc:
            return False, "不能删除自己（当前登录的账号）"
        with self._lock:
            users = (self._payload or {}).get("users") or []
            hit = None
            for one in users:
                if one.get("account") == acc:
                    hit = one
                    break
            if hit is None:
                return False, "没有这个账号：%s" % acc
            if len(users) <= 1:
                return False, "至少要留一个账号"
            self._payload["users"] = [u for u in users if u.get("account") != acc]
            vmap = (self._payload.get("meta") or {}).get("pwd_version_map") or {}
            vmap.pop(acc, None)
            if not self.save():
                return False, "保存 users.json 失败"
        self.log.info("删除账号：account=%s", acc)
        return True, "已删除账号 %s（%s）" % (acc, hit.get("nickname") or "")

    def kick(self, account):
        acc = str(account or "").strip()
        with self._lock:
            user = None
            for one in (self._payload or {}).get("users") or []:
                if one.get("account") == acc:
                    user = one
                    break
            if user is None:
                return False, "没有这个账号：%s" % acc, 0
            count = 0
            for s in user.get("sessions") or []:
                if isinstance(s, dict) and not s.get("kicked"):
                    s["kicked"] = True
                    count += 1
            if not self.save():
                return False, "保存 users.json 失败", 0
        self.log.info("强制下线：account=%s（%d 个 token 立刻失效）", acc, count)
        return True, "已把账号 %s 踢下线（%d 个登录会话失效）" % (acc, count), count

    def sessions(self):
        out = []
        with self._lock:
            for u in (self._payload or {}).get("users") or []:
                acc = str(u.get("account") or "")
                pv = self.pwd_version(acc)
                for s in u.get("sessions") or []:
                    if not isinstance(s, dict):
                        continue
                    out.append({
                        "account": acc,
                        "nickname": str(u.get("nickname") or acc),
                        "device_id": str(s.get("device_id") or ""),
                        "host": str(s.get("host") or ""),
                        "ip": str(s.get("ip") or ""),
                        "issued_at": str(s.get("issued_at") or ""),
                        "last_beat": str(s.get("last_beat") or ""),
                        "online": bool(self._alive(s, pv) and self._recent(s.get("last_beat_ts"))),
                        "kicked": bool(s.get("kicked")),
                        "pwd_version": int(s.get("pwd_version") or 0),
                    })
        out.sort(key=lambda x: (x.get("last_beat") or ""), reverse=True)
        return out


# ============================================================
#  限速（内存计数，防爆破）
# ============================================================
class RateLimiter(object):
    def __init__(self, rules=None):
        self.rules = dict(rules or RATE_RULES)
        self._hits = {}
        self._lock = threading.Lock()

    def check(self, bucket, key):
        """返回 (allowed, retry_after_seconds)。"""
        rule = self.rules.get(bucket)
        if not rule:
            return True, 0
        limit, window = rule
        now = time.time()
        with self._lock:
            dq = self._hits.get((bucket, key))
            if dq is None:
                dq = deque()
                self._hits[(bucket, key)] = dq
            while dq and now - dq[0] > window:
                dq.popleft()
            if len(dq) >= limit:
                retry = max(1, int(window - (now - dq[0])) + 1)
                return False, retry
            dq.append(now)
            # 顺手清理空桶（防止内存无限长）
            if len(self._hits) > 5000:
                for k in [k for k, v in self._hits.items() if not v]:
                    self._hits.pop(k, None)
            return True, 0


# ============================================================
#  HTTP 服务
# ============================================================
class AccountHandler(BaseHTTPRequestHandler):
    server_version = "%s/%s" % (SERVER_NAME, SERVER_VERSION)
    protocol_version = "HTTP/1.1"

    # ---- 由 _make_server 注入 ----
    store = None      # type: AccountStore
    log = None        # type: ServerLog
    limiter = None    # type: RateLimiter

    # ---------- 输出 ----------
    def _send_json(self, payload, status=200, extra_headers=None):
        try:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        except Exception:  # noqa: BLE001
            body = b'{"ok":false,"error":"encode_failed"}'
            status = 500
        self.send_response(int(status))
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        for k, v in (extra_headers or {}).items():
            self.send_header(str(k), str(v))
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:  # noqa: BLE001
            pass
        return status

    def _client_ip(self):
        try:
            fwd = self.headers.get("X-Forwarded-For") or ""
            if fwd:
                return fwd.split(",")[0].strip()
            return str(self.client_address[0])
        except Exception:  # noqa: BLE001
            return "-"

    def _body_bytes(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except Exception:  # noqa: BLE001
            length = 0
        if length <= 0:
            return b""
        if length > 1024 * 1024:
            return b""
        try:
            return self.rfile.read(length) or b""
        except Exception:  # noqa: BLE001
            return b""

    def _json_body(self):
        raw = self._body_bytes()
        if not raw:
            return {}
        try:
            data = json.loads(raw.decode("utf-8", "replace"))
            return data if isinstance(data, dict) else {}
        except Exception:  # noqa: BLE001
            return {}

    def _query(self):
        try:
            qs = parse_qs(urlparse(self.path).query)
        except Exception:  # noqa: BLE001
            return {}
        out = {}
        for k, v in qs.items():
            out[k] = v[0] if v else ""
        return out

    def log_message(self, fmt, *args):  # noqa: A003
        """屏蔽 BaseHTTPRequestHandler 往 stderr 打的访问日志（我们自己写 server.log）。"""
        return

    # ---------- 鉴权 ----------
    def _admin_auth(self, params):
        """admin 接口鉴权：admin_account 的 level 必须是 developer **且密码正确**。"""
        acc = str(params.get("admin_account") or self.headers.get("X-Admin-Account") or "").strip()
        pwd = str(params.get("admin_password") or self.headers.get("X-Admin-Password") or "")
        if not acc or not pwd:
            return False, "missing_admin_credentials", None
        user = self.store.get(acc)
        if user is None:
            return False, "forbidden", None
        if level_of(user.get("level")) != "developer":
            return False, "forbidden", None
        if self.store.decrypt(user.get("pwd_enc"), acc) != pwd:
            return False, "forbidden", None
        return True, "", user

    def _limited(self, bucket):
        allowed, retry = self.limiter.check(bucket, self._client_ip())
        if not allowed:
            self.log.warning("限速：bucket=%s ip=%s path=%s（%d 秒后可再试）",
                             bucket, self._client_ip(), urlparse(self.path).path, retry)
            self._send_json({"ok": False, "error": "rate_limited", "retry_after": retry}, 429,
                            extra_headers={"Retry-After": str(retry)})
            return True
        return False

    # ---------- 路由 ----------
    def do_GET(self):  # noqa: N802
        path = urlparse(self.path).path.rstrip("/") or "/"
        try:
            if path in ("/", "/index.html"):
                return self._page_status()
            if path == "/api/health":
                if self._limited("beat"):
                    return
                return self._send_json({
                    "ok": True,
                    "version": SERVER_VERSION,
                    "name": SERVER_NAME,
                    "users": self.store.count(),
                    "server_time": now_text(),
                })
            if path == "/api/admin/users":
                if self._limited("admin"):
                    return
                params = self._query()
                ok, err, _admin = self._admin_auth(params)
                if not ok:
                    self.log.warning("管理接口鉴权失败：ip=%s acc=%s", self._client_ip(),
                                     params.get("admin_account") or "-")
                    return self._send_json({"ok": False, "error": err}, 403)
                return self._send_json({"ok": True, "server_time": now_text(),
                                        "users": self.store.admin_users()})
            if path == "/api/admin/sessions":
                if self._limited("admin"):
                    return
                params = self._query()
                ok, err, _admin = self._admin_auth(params)
                if not ok:
                    return self._send_json({"ok": False, "error": err}, 403)
                return self._send_json({"ok": True, "server_time": now_text(),
                                        "sessions": self.store.sessions()})
            return self._send_json({"ok": False, "error": "not_found"}, 404)
        except Exception as exc:  # noqa: BLE001
            self.log.error("GET %s 出错：%s\n%s", path, exc, traceback.format_exc()[:800])
            return self._send_json({"ok": False, "error": "server_error"}, 500)

    def do_POST(self):  # noqa: N802
        path = urlparse(self.path).path.rstrip("/") or "/"
        try:
            if path == "/api/login":
                if self._limited("login"):
                    return
                return self._api_login()
            if path == "/api/heartbeat":
                if self._limited("beat"):
                    return
                return self._api_heartbeat()
            if path == "/api/logout":
                if self._limited("beat"):
                    return
                return self._api_logout()
            if path == "/api/admin/set_password":
                if self._limited("admin"):
                    return
                return self._api_admin_set_password()
            if path == "/api/admin/user":
                if self._limited("admin"):
                    return
                return self._api_admin_user()
            if path == "/api/admin/kick":
                if self._limited("admin"):
                    return
                return self._api_admin_kick()
            return self._send_json({"ok": False, "error": "not_found"}, 404)
        except Exception as exc:  # noqa: BLE001
            self.log.error("POST %s 出错：%s\n%s", path, exc, traceback.format_exc()[:800])
            return self._send_json({"ok": False, "error": "server_error"}, 500)

    # ---------- 具体接口 ----------
    def _api_login(self):
        data = self._json_body()
        account = str(data.get("account") or "").strip()
        password = str(data.get("password") if data.get("password") is not None else "")
        if not account or not password:
            return self._send_json({"ok": False, "error": "bad_account"}, 401)
        ok, payload = self.store.login(
            account, password,
            device_id=str(data.get("device_id") or ""),
            host=str(data.get("host") or ""),
            ip=self._client_ip(),
            app_version=str(data.get("app_version") or ""),
        )
        if not ok:
            self.log.warning("登录失败：account=%s ip=%s 原因=%s", account, self._client_ip(), payload)
            # 失败也稍微延迟一点（防爆破）
            time.sleep(0.25)
            return self._send_json({"ok": False, "error": payload}, 401)
        return self._send_json({"ok": True, "token": payload["token"], "user": payload["user"],
                                "pwd_version": payload.get("pwd_version"),
                                "server_time": payload["server_time"]})

    def _api_heartbeat(self):
        data = self._json_body()
        token = str(data.get("token") or "").strip()
        if not token:
            return self._send_json({"ok": False, "reason": "unknown"}, 401)
        res = self.store.heartbeat(token)
        if not res.get("ok"):
            reason = str(res.get("reason") or "unknown")
            if reason != "unknown":
                self.log.warning("心跳失效：ip=%s reason=%s", self._client_ip(), reason)
            return self._send_json({"ok": False, "reason": reason}, 401)
        return self._send_json({"ok": True, "server_time": res.get("server_time"),
                                "online": True, "account": res.get("account")})

    def _api_logout(self):
        data = self._json_body()
        token = str(data.get("token") or "").strip()
        ok, err = self.store.logout(token)
        if not ok:
            return self._send_json({"ok": False, "error": err}, 401)
        return self._send_json({"ok": True, "server_time": now_text()})

    def _api_admin_set_password(self):
        params = self._json_body()
        params.update(self._query())
        ok, err, admin = self._admin_auth(params)
        if not ok:
            self.log.warning("管理接口鉴权失败：ip=%s acc=%s", self._client_ip(),
                             params.get("admin_account") or "-")
            return self._send_json({"ok": False, "error": err}, 403)
        account = str(params.get("account") or "").strip()
        password = str(params.get("password") if params.get("password") is not None else "")
        if not account or not password:
            return self._send_json({"ok": False, "error": "bad_request"}, 400)
        ok, msg, version, invalidated = self.store.set_password(account, password)
        if not ok:
            return self._send_json({"ok": False, "error": msg}, 400)
        return self._send_json({"ok": True, "message": msg, "account": account,
                                "pwd_version": version, "invalidated": invalidated,
                                "by": admin.get("account"), "server_time": now_text()})

    def _api_admin_user(self):
        params = self._json_body()
        params.update(self._query())
        ok, err, admin = self._admin_auth(params)
        if not ok:
            self.log.warning("管理接口鉴权失败：ip=%s acc=%s", self._client_ip(),
                             params.get("admin_account") or "-")
            return self._send_json({"ok": False, "error": err}, 403)
        action = str(params.get("action") or "").strip().lower()
        account = str(params.get("account") or "").strip()
        nickname = params.get("nickname")
        level = params.get("level")
        password = params.get("password")
        if action == "add":
            ok, msg = self.store.add_user(account, nickname=nickname or "",
                                          level=level or "member", password=password or "")
        elif action == "update":
            ok, msg = self.store.update_user(
                account,
                nickname=(str(nickname) if nickname is not None else None),
                level=(str(level) if level is not None else None),
                password=(str(password) if password is not None else None),
            )
        elif action == "delete":
            ok, msg = self.store.delete_user(account, actor=str(admin.get("account") or ""))
        else:
            return self._send_json({"ok": False, "error": "bad_action"}, 400)
        if not ok:
            return self._send_json({"ok": False, "error": msg}, 400 if "没有这个账号" in msg else 409)
        return self._send_json({"ok": True, "message": msg, "action": action,
                                "account": account, "server_time": now_text()})

    def _api_admin_kick(self):
        params = self._json_body()
        params.update(self._query())
        ok, err, _admin = self._admin_auth(params)
        if not ok:
            self.log.warning("管理接口鉴权失败：ip=%s acc=%s", self._client_ip(),
                             params.get("admin_account") or "-")
            return self._send_json({"ok": False, "error": err}, 403)
        account = str(params.get("account") or "").strip()
        if not account:
            return self._send_json({"ok": False, "error": "bad_request"}, 400)
        ok, msg, count = self.store.kick(account)
        if not ok:
            return self._send_json({"ok": False, "error": msg}, 400)
        return self._send_json({"ok": True, "message": msg, "account": account,
                                "kicked": count, "server_time": now_text()})

    # ---------- 首页（人看的：一眼确认服务活着） ----------
    def _page_status(self):
        try:
            users = self.store.admin_users()
        except Exception:  # noqa: BLE001
            users = []
        online = sum(1 for u in users if u.get("online"))
        rows = []
        for u in users:
            rows.append(
                "<tr><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td></tr>" % (
                    u.get("account") or "", u.get("nickname") or "",
                    u.get("level_cn") or "", "在线" if u.get("online") else "离线",
                    u.get("last_login") or "-", u.get("login_count") or 0))
        html = (
            "<!doctype html><meta charset='utf-8'><title>%s</title>"
            "<style>body{background:#0f1115;color:#e8ecf3;font-family:sans-serif;padding:24px}"
            "table{border-collapse:collapse}td,th{border:1px solid #2a2f3a;padding:6px 12px}"
            "th{background:#171a21}</style>"
            "<h2>抖音自动化助手 · 账号中心</h2>"
            "<p>版本 %s ｜ 账号 %d 个 ｜ 在线 %d 个 ｜ 服务器时间 %s</p>"
            "<p>接口：/api/health /api/login /api/heartbeat /api/logout /api/admin/*</p>"
            "<table><tr><th>账号</th><th>昵称</th><th>等级</th><th>状态</th>"
            "<th>最近登录</th><th>登录次数</th></tr>%s</table>"
            % (SERVER_NAME, SERVER_VERSION, len(users), online, now_text(), "".join(rows))
        )
        body = html.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:  # noqa: BLE001
            pass


class ThreadingHTTPServerCompat(ThreadingMixIn, HTTPServer):
    """Python 3.6 没有 http.server.ThreadingHTTPServer → 自己拼一个。"""
    daemon_threads = True
    allow_reuse_address = True


def make_server(host, port, store, logger, limiter=None):
    handler = type("BoundAccountHandler", (AccountHandler,), {
        "store": store, "log": logger, "limiter": limiter or RateLimiter(),
    })
    srv = ThreadingHTTPServerCompat((host, int(port)), handler)
    return srv


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    parser = argparse.ArgumentParser(description="抖音自动化助手 · 账号中心服务")
    parser.add_argument("--host", default=os.environ.get("ACCOUNT_HOST", DEFAULT_HOST))
    parser.add_argument("--port", type=int, default=int(os.environ.get("ACCOUNT_PORT",
                                                                        DEFAULT_PORT)))
    parser.add_argument("--data-dir", default=os.environ.get("ACCOUNT_DATA_DIR", DATA_DIR_DEFAULT))
    parser.add_argument("--log", default="")
    parser.add_argument("--selftest", action="store_true", help="只跑内部自检，不开端口")
    args = parser.parse_args(argv)

    data_dir = os.path.abspath(args.data_dir)
    if not os.path.isdir(data_dir):
        os.makedirs(data_dir)
    log_path = args.log or os.path.join(data_dir, LOG_FILE)
    logger = ServerLog(log_path)
    store = AccountStore(data_dir, logger=logger)
    logger.info("账号中心启动：%s v%s ｜ 数据目录 %s ｜ 账号 %d 个",
                SERVER_NAME, SERVER_VERSION, data_dir, store.count())

    if args.selftest:
        import account_server_selftest  # noqa: PLC0415
        return account_server_selftest.run(store=store, logger=logger)

    srv = make_server(args.host, args.port, store, logger)
    logger.info("监听 http://%s:%d/ ｜ 健康检查 /api/health", args.host, args.port)

    def _shutdown(signum, _frame):  # noqa: ANN001
        logger.info("收到信号 %s → 正在关闭服务…", signum)
        threading.Thread(target=srv.shutdown, daemon=True).start()

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, _shutdown)
        except Exception:  # noqa: BLE001
            pass
    try:
        srv.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        logger.info("KeyboardInterrupt → 关闭")
    finally:
        try:
            srv.server_close()
        except Exception:  # noqa: BLE001
            pass
        logger.info("账号中心已停止")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
