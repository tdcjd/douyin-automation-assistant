r"""★ v1.0.27：**登录流程**（先服务器、再本地缓存兜底）—— 界面只负责画窗口，判断全在这里。

用户口径（原话）：
    ① 现在部署服务端；② 服务器连不上 → **允许用本地缓存登录（标"离线"）**；
    ③ 心跳 10 秒；④ 服务器存可逆加密（面板可显示明文）。

规则（登录窗口、单测、智能体三处共用这一份）：
    1. 先请求服务器（超时 5 秒）：
       成功            → 在线（`mode="online"`，顶部标「在线」）；
       密码错/账号不存在 → **直接失败**，绝不用本地缓存绕过（`error="账号或密码错误"`）；
       网络失败        → 回退本地 `data/users.json` 校验：
                          成功 → 离线（`mode="offline"`，顶部标「离线（未验证）」）；
                          本地也没这个账号 → 「服务器连不上，且本地无该账号缓存」；
    2. 登录成功都把 `user` 写进本地缓存（离线兜底），在线时另存 token 到 `data/session.json`。

`api=None` = **不联网**（单测 / 纯离线演示用）：直接走本地缓存校验，结果标离线。
"""

from __future__ import annotations

from . import accounts_api

MODE_ONLINE = "online"
MODE_OFFLINE = "offline"

LABEL_ONLINE = "在线"
LABEL_OFFLINE = "离线（未验证）"
LABEL_OFFLINE_SHORT = "离线"

ERR_BAD_PASSWORD = "账号或密码错误"
ERR_NO_CACHE = "服务器连不上，且本地无该账号缓存"
ERR_OFFLINE_BAD = "账号或密码错误"
ERR_EMPTY = "请输入账号和密码"


def _result(ok=False, mode="", error="", user=None, token="", server_time="",
            source="", network_error=False, status=0, extra=None):
    out = {
        "ok": bool(ok),
        "mode": str(mode or ""),
        "label": LABEL_ONLINE if mode == MODE_ONLINE else (
            LABEL_OFFLINE if mode == MODE_OFFLINE else ""),
        "error": str(error or ""),
        "user": dict(user or {}),
        "token": str(token or ""),
        "server_time": str(server_time or ""),
        "source": str(source or ""),
        "network_error": bool(network_error),
        "status": int(status or 0),
    }
    out.update(extra or {})
    return out


def local_login(store, account: str, password: str, mode: str = MODE_OFFLINE) -> dict:
    """只用本地 `data/users.json` 校验（离线路径）。"""
    acc = str(account or "").strip()
    try:
        ok, info = store.login(acc, password)
    except Exception as exc:  # noqa: BLE001
        return _result(error="本地登录失败：%s" % exc, mode="", source="local")
    if not ok:
        exists = False
        try:
            exists = store.get(acc) is not None
        except Exception:  # noqa: BLE001
            exists = False
        return _result(error=ERR_OFFLINE_BAD if exists else ERR_NO_CACHE,
                       source="local", extra={"local_missing": not exists})
    return _result(ok=True, mode=mode, user=info, source="local")


def authenticate(store, account: str, password: str, api=None, app_version: str = "",
                 timeout: float | None = None, persist: bool = True,
                 device: str = "", host: str = "") -> dict:
    """登录闸门：**先服务器，失败再本地缓存**。

    参数：
        store   —— `users.UserStore`（本地缓存 / 登录痕迹）
        api     —— `accounts_api` 模块（传 None = 不联网，直接本地校验并标离线）
        persist —— 成功时写 `data/login_state.json`（记住我）与 `data/session.json`
    """
    acc = str(account or "").strip()
    pwd = str(password if password is not None else "")
    if not acc or not pwd:
        return _result(error=ERR_EMPTY, source="")

    # ---------- ① 不联网（单测 / 演示）：直接用本地缓存 ----------
    if api is None:
        res = local_login(store, acc, pwd)
        if res.get("ok") and persist:
            _after_login(store, acc, remember=True)
            accounts_api.save_session("", acc, mode=MODE_OFFLINE)
        return _remember_result(res)

    # ---------- ② 先问服务器 ----------
    try:
        srv = api.server_login(acc, pwd, device_id_value=device or accounts_api.device_id(),
                               host=host or accounts_api.hostname(),
                               app_version=app_version, timeout=timeout)
    except Exception as exc:  # noqa: BLE001
        srv = {"ok": False, "network_error": True, "error": str(exc), "status": 0, "data": {}}

    if srv.get("ok"):
        user = dict(srv.get("user") or {})
        user.setdefault("account", acc)
        token = str(srv.get("token") or "")
        try:
            api.remember_login(user, pwd, store=store)
        except Exception:  # noqa: BLE001
            pass
        # 服务器是权威：用服务器返回的 last_login / login_count 覆盖本地这条记录
        try:
            local = store.get(acc) or {}
            merged = dict(local)
            merged.update({k: v for k, v in user.items() if v not in (None, "")})
            merged.setdefault("account", acc)
            user = merged
        except Exception:  # noqa: BLE001
            pass
        if persist:
            _after_login(store, acc, remember=True)
            accounts_api.save_session(token, acc, mode=MODE_ONLINE,
                                      server_time=str(srv.get("server_time") or ""))
        return _remember_result(_result(ok=True, mode=MODE_ONLINE, user=user, token=token,
                                        server_time=str(srv.get("server_time") or ""),
                                        source="server",
                                        status=int(srv.get("status") or 200),
                                        extra={"pwd_version": (srv.get("data") or {}).get(
                                            "pwd_version")}))

    # ---------- ③ 服务器明确说"密码/账号不对" → 绝不回退本地 ----------
    status = int(srv.get("status") or 0)
    err = str(srv.get("error") or "")
    if status == 401 and err in ("bad_password", "bad_account"):
        return _remember_result(_result(error=ERR_BAD_PASSWORD, source="server", status=status))

    # ---------- ④ 网络失败（或服务器忙）→ 回退本地缓存 ----------
    res = local_login(store, acc, pwd)
    res["network_error"] = True
    res["server_error"] = err or "network"
    res["status"] = status
    if res.get("ok"):
        res["mode"] = MODE_OFFLINE
        res["label"] = LABEL_OFFLINE
        if persist:
            _after_login(store, acc, remember=True)
            accounts_api.save_session("", acc, mode=MODE_OFFLINE)
    res["source"] = "local"
    return _remember_result(res)


def _after_login(store, account: str, remember: bool = True) -> None:
    """登录成功后的收尾（记住我 + 当前身份）。失败一律忽略。"""
    try:
        store.save_login_state(str(account or ""), remember=bool(remember))
    except Exception:  # noqa: BLE001
        pass


# ------------------------------------------------------------
#  最近一次登录结果（app.py 用它决定"顶部标在线还是离线 / 要不要起心跳"）
# ------------------------------------------------------------
_LAST: dict = {}


def _remember_result(res: dict) -> dict:
    try:
        _LAST.clear()
        _LAST.update(dict(res or {}))
    except Exception:  # noqa: BLE001
        pass
    return res


def last_result() -> dict:
    """本进程**最近一次**登录的结果（没登录过 → 空 dict）。"""
    return dict(_LAST)


def clear_last_result() -> None:
    _LAST.clear()
