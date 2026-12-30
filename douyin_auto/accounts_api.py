r"""★ v1.0.27：**账号中心 HTTP 客户端**（和服务器 `server/account_server.py` 对话）。

为什么要它（用户口径）：
    「开发程序员改账号密码，要**对所有电脑生效**（以服务器为准）；某个账号正在别处使用时
      被改密码 → 那台电脑**立刻停止任务并弹登录窗**；每台电脑的登录状态/登录时间上传服务器，
      开发程序员可在任意电脑查看。」

这个模块只负责**说话**（HTTP + JSON），不碰界面、不碰 Tk：
    · `server_login()` / `heartbeat()` / `logout()` —— 登录与心跳；
    · `admin_users()` / `admin_set_password()` / `admin_user()` / `admin_kick()` /
      `admin_sessions()` —— 开发程序员面板/智能体用的管理接口；
    · `health()` —— 服务在不在；
    · `device_id()` —— 本机稳定标识（`data/device_id.txt`，首次生成 uuid4）；
    · `save_session()` / `load_session()` —— `data/session.json`（token + server_time + 在线/离线）；
    · `remember_login()` —— 把服务器返回的账号写进本地 `data/users.json`（**离线兜底**缓存）。

返回约定（全部函数都不抛异常，断网/超时都变成返回值）：
    {
      "ok": bool,              # 业务成功
      "status": int,           # HTTP 状态码（网络失败 = 0）
      "network_error": bool,   # True = 连不上服务器（超时/DNS/拒绝连接）
      "error": str,            # 失败原因（bad_password / bad_account / rate_limited / …）
      "data": dict,            # 服务器返回的原始 JSON
      "server_time": str,
      "raw": str,              # 原始响应文本（排错用）
    }

服务器地址：`DOUYIN_ACCOUNT_SERVER` 环境变量 > `data/account_server.json` 的 base_url >
内置默认 `http://127.0.0.1:8790`。**不需要 pip 装任何东西**（只用 urllib）。
"""

from __future__ import annotations

import json
import os
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

#: 内置默认地址（用户确认的服务器）
DEFAULT_BASE_URL = "http://127.0.0.1:8790"
#: 超时 5 秒（用户口径：登录/心跳都不许拖住界面）
TIMEOUT = 5.0

ENV_BASE = "DOUYIN_ACCOUNT_SERVER"
SERVER_CONF = "data/account_server.json"
DEVICE_ID_FILE = "data/device_id.txt"
SESSION_FILE = "data/session.json"

_LOCK = threading.RLock()
_CACHE: dict = {}
#: 测试用：把 `data/device_id.txt`、`data/session.json` 指到临时目录（正式运行永远是 None）
_DATA_ROOT: dict = {"path": None}


def set_data_root(path) -> None:
    """**只给测试用**：把本地缓存/会话文件换到别的目录（`None` = 恢复默认运行目录）。"""
    _DATA_ROOT["path"] = str(path) if path else None
    _CACHE.clear()


def data_root():
    return _DATA_ROOT["path"]


# ------------------------------------------------------------
#  路径 / 地址 / 设备号
# ------------------------------------------------------------
def _root():
    """运行目录（和 users.py 一致：`runtime_root()`；测试可以临时改）。"""
    try:
        from .config import runtime_root

        return runtime_root()
    except Exception:  # noqa: BLE001
        return None


def _path(rel: str):
    override = _DATA_ROOT.get("path")
    if override:
        from pathlib import Path

        return Path(override) / rel
    root = _root()
    if root is None:
        from pathlib import Path

        return Path(rel)
    return root / rel


def base_url() -> str:
    """服务器地址（环境变量 > data/account_server.json > 内置默认）。"""
    env = str(os.environ.get(ENV_BASE) or "").strip()
    if env:
        return env.rstrip("/")
    try:
        p = _path(SERVER_CONF)
        if p.exists():
            data = json.loads(p.read_text(encoding="utf-8", errors="replace"))
            if isinstance(data, dict):
                url = str(data.get("base_url") or "").strip()
                if url:
                    return url.rstrip("/")
    except Exception:  # noqa: BLE001
        pass
    return DEFAULT_BASE_URL.rstrip("/")


def set_base_url(url: str) -> str:
    """临时改地址（测试/换服务器用；写进 data/account_server.json）。"""
    value = str(url or "").strip().rstrip("/")
    if not value:
        return base_url()
    try:
        p = _path(SERVER_CONF)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({"base_url": value}, ensure_ascii=False, indent=2),
                     encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass
    return value


def device_id(create: bool = True) -> str:
    """本机稳定标识：`data/device_id.txt` 第一行（首次生成 uuid4 并落盘）。

    同一个 data 目录永远返回同一个值（重装软件/换机器才会变）—— 服务器靠它区分设备。
    """
    with _LOCK:
        path = _path(DEVICE_ID_FILE)
        try:
            if path.exists():
                txt = path.read_text(encoding="utf-8", errors="replace").strip().splitlines()
                if txt and txt[0].strip():
                    return txt[0].strip()
        except Exception:  # noqa: BLE001
            pass
        if not create:
            return ""
        value = uuid.uuid4().hex
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(value + "\n", encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass
        return value


def hostname() -> str:
    try:
        return str(socket.gethostname() or "")[:64]
    except Exception:  # noqa: BLE001
        return ""


# ------------------------------------------------------------
#  底层 HTTP
# ------------------------------------------------------------
def _result(ok=False, status=0, network_error=False, error="", data=None, raw=""):
    data = data if isinstance(data, dict) else {}
    return {
        "ok": bool(ok),
        "status": int(status or 0),
        "network_error": bool(network_error),
        "error": str(error or ""),
        "data": data,
        "server_time": str(data.get("server_time") or ""),
        "raw": str(raw or ""),
    }


def _request(path: str, payload: dict | None = None, timeout: float | None = None,
             base: str | None = None) -> dict:
    url = (base or base_url()).rstrip("/") + path
    body = None
    headers = {"Accept": "application/json", "User-Agent": "douyin-auto/1.0.27"}
    if payload is not None:
        try:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        except Exception as exc:  # noqa: BLE001
            return _result(error="encode_failed: %s" % exc)
        headers["Content-Type"] = "application/json; charset=utf-8"
    req = urllib.request.Request(url, data=body, headers=headers,
                                 method="POST" if body is not None else "GET")
    try:
        with urllib.request.urlopen(req, timeout=float(timeout or TIMEOUT)) as resp:  # noqa: S310
            raw = resp.read().decode("utf-8", "replace")
            status = int(getattr(resp, "status", 200) or 200)
    except urllib.error.HTTPError as exc:
        try:
            raw = exc.read().decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            raw = ""
        status = int(getattr(exc, "code", 0) or 0)
    except Exception as exc:  # noqa: BLE001  （URLError / timeout / 拒绝连接 / DNS）
        return _result(network_error=True, error="network: %s" % exc)
    try:
        data = json.loads(raw) if raw.strip() else {}
    except Exception:  # noqa: BLE001
        data = {}
    data = data if isinstance(data, dict) else {}
    if status == 429:
        return _result(status=429, error="rate_limited", data=data, raw=raw)
    err = ""
    if not data.get("ok"):
        err = str(data.get("error") or data.get("reason") or "http_%d" % status)
    return _result(ok=bool(data.get("ok")), status=status, error=err, data=data, raw=raw)


def _get(path: str, params: dict | None = None, timeout: float | None = None,
         base: str | None = None) -> dict:
    query = ""
    if params:
        pairs = []
        for k, v in params.items():
            if v is None:
                continue
            pairs.append("%s=%s" % (urllib.parse.quote(str(k)), urllib.parse.quote(str(v))))
        if pairs:
            query = "?" + "&".join(pairs)
    return _request(path + query, None, timeout=timeout, base=base)


# ------------------------------------------------------------
#  登录 / 心跳 / 登出
# ------------------------------------------------------------
def server_login(account: str, password: str, device_id_value: str = "", host: str = "",
                 app_version: str = "", timeout: float | None = None,
                 base: str | None = None) -> dict:
    """服务器登录。成功 → data 里有 token / user / pwd_version / server_time。"""
    res = _request("/api/login", {
        "account": str(account or ""),
        "password": str(password if password is not None else ""),
        "device_id": str(device_id_value or device_id()),
        "host": str(host or hostname()),
        "app_version": str(app_version or ""),
    }, timeout=timeout, base=base)
    res["token"] = str((res.get("data") or {}).get("token") or "")
    res["user"] = (res.get("data") or {}).get("user") or {}
    return res


def heartbeat(token: str, timeout: float | None = None, base: str | None = None) -> dict:
    """心跳。401 时 `error` = password_changed / kicked / expired / unknown。"""
    return _request("/api/heartbeat", {"token": str(token or "")},
                    timeout=timeout, base=base)


def logout(token: str, timeout: float | None = None, base: str | None = None) -> dict:
    return _request("/api/logout", {"token": str(token or "")}, timeout=timeout, base=base)


def health(timeout: float | None = None, base: str | None = None) -> dict:
    return _get("/api/health", timeout=timeout, base=base)


# ------------------------------------------------------------
#  管理接口（只有开发程序员）
# ------------------------------------------------------------
def _admin_params(admin_account: str, admin_password: str) -> dict:
    return {"admin_account": str(admin_account or ""),
            "admin_password": str(admin_password if admin_password is not None else "")}


def admin_users(admin_account: str, admin_password: str, timeout: float | None = None,
                base: str | None = None) -> dict:
    res = _get("/api/admin/users", _admin_params(admin_account, admin_password),
               timeout=timeout, base=base)
    res["users"] = (res.get("data") or {}).get("users") or []
    return res


def admin_sessions(admin_account: str, admin_password: str, timeout: float | None = None,
                   base: str | None = None) -> dict:
    res = _get("/api/admin/sessions", _admin_params(admin_account, admin_password),
               timeout=timeout, base=base)
    res["sessions"] = (res.get("data") or {}).get("sessions") or []
    return res


def admin_set_password(admin_account: str, admin_password: str, account: str, password: str,
                       timeout: float | None = None, base: str | None = None) -> dict:
    payload = _admin_params(admin_account, admin_password)
    payload.update({"account": str(account or ""), "password": str(password or "")})
    return _request("/api/admin/set_password", payload, timeout=timeout, base=base)


def admin_user(admin_account: str, admin_password: str, action: str, account: str,
               nickname: str | None = None, level: str | None = None,
               password: str | None = None, timeout: float | None = None,
               base: str | None = None) -> dict:
    payload = _admin_params(admin_account, admin_password)
    payload.update({"action": str(action or ""), "account": str(account or "")})
    if nickname is not None:
        payload["nickname"] = str(nickname)
    if level is not None:
        payload["level"] = str(level)
    if password is not None:
        payload["password"] = str(password)
    return _request("/api/admin/user", payload, timeout=timeout, base=base)


def admin_kick(admin_account: str, admin_password: str, account: str,
               timeout: float | None = None, base: str | None = None) -> dict:
    payload = _admin_params(admin_account, admin_password)
    payload["account"] = str(account or "")
    return _request("/api/admin/kick", payload, timeout=timeout, base=base)


# ------------------------------------------------------------
#  本地缓存 / 会话（离线兜底）
# ------------------------------------------------------------
def now_text() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def save_session(token: str, account: str, mode: str = "online", server_time: str = "",
                 extra: dict | None = None) -> bool:
    """把 token + 在线/离线 写进 `data/session.json`（程序重启后还能知道上次是哪种模式）。"""
    payload = {
        "token": str(token or ""),
        "account": str(account or ""),
        "mode": "online" if str(mode) == "online" else "offline",
        "server_time": str(server_time or ""),
        "saved_at": now_text(),
    }
    for k, v in (extra or {}).items():
        if k not in payload:
            payload[k] = v
    try:
        p = _path(SESSION_FILE)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        _CACHE["session"] = dict(payload)
        return True
    except Exception:  # noqa: BLE001
        return False


def load_session() -> dict:
    """读 `data/session.json`（没有就返回空 dict）。"""
    with _LOCK:
        cached = _CACHE.get("session")
        if isinstance(cached, dict):
            return dict(cached)
        try:
            p = _path(SESSION_FILE)
            if p.exists():
                data = json.loads(p.read_text(encoding="utf-8", errors="replace"))
                if isinstance(data, dict):
                    out = {
                        "token": str(data.get("token") or ""),
                        "account": str(data.get("account") or ""),
                        "mode": "online" if str(data.get("mode")) == "online" else "offline",
                        "server_time": str(data.get("server_time") or ""),
                        "saved_at": str(data.get("saved_at") or ""),
                    }
                    _CACHE["session"] = dict(out)
                    return out
        except Exception:  # noqa: BLE001
            pass
        return {}


def clear_session() -> None:
    """清除会话（被踢/改密码/主动退出后调用）。"""
    with _LOCK:
        _CACHE.pop("session", None)
        try:
            p = _path(SESSION_FILE)
            if p.exists():
                p.unlink()
        except Exception:  # noqa: BLE001
            pass


def remember_login(user: dict, password: str = "", store=None) -> bool:
    """把服务器返回的 `user` 写进本地 `data/users.json`（**离线兜底缓存**）。

    · 本地没有这个账号 → 新建（密码用服务器这次登录成功的明文，本地按 users.py 的算法加密）；
    · 本地已有 → 只更新昵称/等级/头像（**不动 login_count/last_login**：那两个以服务器为准）；
    · 绝不覆盖别的账号；写失败只返回 False（不抛）。
    """
    user = user or {}
    acc = str(user.get("account") or "").strip()
    if not acc:
        return False
    try:
        if store is None:
            from .users import get_store

            store = get_store()
        cached = store.get(acc)
        if cached is None:
            ok, _msg = store.add(acc, str(password or ""), str(user.get("nickname") or acc),
                                 str(user.get("level") or "member"))
            return bool(ok)
        patch = {}
        nick = str(user.get("nickname") or "")
        level = str(user.get("level") or "")
        if nick and nick != str(cached.get("nickname") or ""):
            patch["nickname"] = nick
        if level and level != str(cached.get("level") or ""):
            patch["level"] = level
        if password and store.plain_password(acc) != str(password):
            patch["pwd_enc"] = store.encrypt(str(password), acc)
        if not patch:
            return True
        # 有 `_update_user` 就一次写完（昵称/等级/密码一起），没有就退回公开接口
        fn = getattr(store, "_update_user", None)
        if callable(fn):
            ok, _msg = fn(acc, patch)
            return bool(ok)
        ok, _msg = store.update(acc, nickname=patch.get("nickname"),
                                level=patch.get("level"), password=None)
        if not ok:
            return False
        if patch.get("pwd_enc"):
            store.set_password(acc, str(password))
        return True
    except Exception:  # noqa: BLE001
        return False


def sync_cache_from_server(users: list, store=None) -> int:
    """把服务器上的 `admin_users()` 结果同步进本地 users.json（面板"刷新本地缓存"用）。

    · 只同步 昵称/等级/密码/最近登录/登录次数/登录历史，**不动其它账号、不删账号**；
    · 返回真正改动过的账号数。
    """
    try:
        if store is None:
            from .users import get_store

            store = get_store()
    except Exception:  # noqa: BLE001
        return 0
    changed = 0
    for one in users or []:
        acc = str(one.get("account") or "").strip()
        if not acc:
            continue
        try:
            local = store.get(acc)
            if local is None:
                ok, _msg = store.add(acc, str(one.get("password") or ""),
                                     str(one.get("nickname") or acc),
                                     str(one.get("level") or "member"))
                if ok:
                    changed += 1
                continue
            patch = {}
            if str(one.get("nickname") or "") and \
                    str(one.get("nickname")) != str(local.get("nickname") or ""):
                patch["nickname"] = str(one.get("nickname"))
            if str(one.get("level") or "") and \
                    str(one.get("level")) != str(local.get("level") or ""):
                patch["level"] = str(one.get("level"))
            if one.get("password") is not None and \
                    str(one.get("password")) != store.plain_password(acc):
                patch["pwd_enc"] = store.encrypt(str(one.get("password")), acc)
            if str(one.get("last_login") or "") and \
                    str(one.get("last_login")) != str(local.get("last_login") or ""):
                patch["last_login"] = str(one.get("last_login"))
            if one.get("login_count") is not None and \
                    int(one.get("login_count") or 0) != int(local.get("login_count") or 0):
                patch["login_count"] = int(one.get("login_count") or 0)
            hist = one.get("login_history")
            if isinstance(hist, list) and hist and \
                    [str(x) for x in hist] != [str(x) for x in (local.get("login_history") or [])]:
                patch["login_history"] = [str(x) for x in hist]
            if not patch:
                continue
            ok, _msg = store._update_user(acc, patch) if hasattr(store, "_update_user") else (False, "")
            if not ok:
                ok, _msg = store.update(acc, nickname=patch.get("nickname"),
                                        level=patch.get("level"),
                                        password=None)
            if ok:
                changed += 1
        except Exception:  # noqa: BLE001
            continue
    return changed
