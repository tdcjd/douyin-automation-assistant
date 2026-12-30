#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""账号中心服务的**自检**（纯标准库，只走 127.0.0.1，不需要外网）。

用法：
    python3 account_server_selftest.py            # 自己在临时目录建库 + 随机端口起服务
    python3 account_server.py --selftest          # 同上（复用已加载的模块）

覆盖：health / login（成功、密码错、账号不存在）/ heartbeat（正常、未知 token）/
      admin 鉴权（非 developer 403、密码错 403、缺参数 403）/
      set_password（pwd_version+1 → 旧 token 立刻 401 password_changed、旧密码 401、新密码 200）/
      admin_users（在线状态、明文密码、设备/主机/IP）/ admin_sessions /
      kick（token 立刻 401 kicked）/ add-update-delete / 限速 / 日志不含明文密码。
"""

import json
import os
import shutil
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import account_server as srv_mod  # noqa: E402

PASS = 0
FAIL = 0
RESULTS = []


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        RESULTS.append(("PASS", name, detail))
        print("  PASS  %s%s" % (name, ("  " + detail) if detail else ""))
    else:
        FAIL += 1
        RESULTS.append(("FAIL", name, detail))
        print("  FAIL  %s%s" % (name, ("  " + detail) if detail else ""))
    return bool(cond)


def http_json(base, path, payload=None, method=None, headers=None, timeout=8):
    """返回 (status, dict, raw_text)。网络错也返回，不抛。"""
    url = base + path
    data = None
    hdrs = {"Content-Type": "application/json; charset=utf-8"}
    hdrs.update(headers or {})
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method or
                                 ("POST" if data is not None else "GET"))
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
            raw = resp.read().decode("utf-8", "replace")
            try:
                body = json.loads(raw)
            except Exception:  # noqa: BLE001
                body = {}
            return resp.status, body, raw
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            body = json.loads(raw)
        except Exception:  # noqa: BLE001
            body = {}
        return exc.code, body, raw
    except Exception as exc:  # noqa: BLE001
        return 0, {}, "NETWORK_ERROR: %s" % exc


def run(store=None, logger=None, verbose=True):
    """跑一遍自检。返回 0（全过）/ 1（有失败）。"""
    global PASS, FAIL
    PASS = 0
    FAIL = 0
    del RESULTS[:]
    tmp = None
    if store is None:
        tmp = tempfile.mkdtemp(prefix="acct_srv_selftest_")
        logger = logger or srv_mod.ServerLog(os.path.join(tmp, "server.log"), echo=False)
        store = srv_mod.AccountStore(tmp, logger=logger)
    assert isinstance(store, srv_mod.AccountStore)
    logger = logger or store.log

    srv = srv_mod.make_server("127.0.0.1", 0, store, logger)
    port = srv.server_address[1]
    base = "http://127.0.0.1:%d" % port
    th = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.2}, daemon=True)
    th.start()
    time.sleep(0.25)
    print("账号中心自检：%s（数据目录 %s）" % (base, store.dir))
    try:
        # ---------- 1. health ----------
        st, body, _raw = http_json(base, "/api/health")
        check("health 200", st == 200, "status=%s" % st)
        check("health ok=true", body.get("ok") is True, repr(body.get("ok")))
        check("health 带版本号", str(body.get("version") or "") != "", repr(body.get("version")))
        check("health 账号数=5", int(body.get("users") or 0) == 5, "users=%s" % body.get("users"))

        # ---------- 2. login ----------
        st, body, _raw = http_json(base, "/api/login", {
            "account": "111", "password": "123456", "device_id": "dev-selftest",
            "host": "selftest-host", "app_version": "1.0.27"})
        check("login 111/123456 → 200", st == 200, "status=%s %s" % (st, body.get("error")))
        token = str(body.get("token") or "")
        check("login 返回 token", len(token) >= 20, "len=%d" % len(token))
        check("login 返回 user.account=111", (body.get("user") or {}).get("account") == "111",
              repr((body.get("user") or {}).get("account")))
        check("login 返回 server_time", str(body.get("server_time") or "") != "",
              repr(body.get("server_time")))
        check("login 记了 last_login", bool(store.get("111").get("last_login")),
              repr(store.get("111").get("last_login")))
        check("login login_count=1", int(store.get("111").get("login_count") or 0) == 1,
              "count=%s" % store.get("111").get("login_count"))

        st, body, _raw = http_json(base, "/api/login", {
            "account": "111", "password": "wrong-pwd", "device_id": "dev-selftest"})
        check("login 密码错 → 401 bad_password", st == 401 and body.get("error") == "bad_password",
              "status=%s error=%s" % (st, body.get("error")))
        st, body, _raw = http_json(base, "/api/login", {
            "account": "nope", "password": "x", "device_id": "dev-selftest"})
        check("login 账号不存在 → 401 bad_account", st == 401 and body.get("error") == "bad_account",
              "status=%s error=%s" % (st, body.get("error")))
        st, body, _raw = http_json(base, "/api/login", {"account": "", "password": ""})
        check("login 空参数 → 401", st == 401, "status=%s" % st)

        # ---------- 3. heartbeat ----------
        st, body, _raw = http_json(base, "/api/heartbeat", {"token": token})
        check("heartbeat 200", st == 200 and body.get("ok") is True,
              "status=%s %s" % (st, body.get("reason")))
        check("heartbeat online=true", body.get("online") is True, repr(body.get("online")))
        st, body, _raw = http_json(base, "/api/heartbeat", {"token": "not-a-real-token"})
        check("heartbeat 未知 token → 401 unknown",
              st == 401 and body.get("reason") == "unknown",
              "status=%s reason=%s" % (st, body.get("reason")))

        # ---------- 4. admin 鉴权 ----------
        st, body, _raw = http_json(base, "/api/admin/users?admin_account=111&admin_password=123456")
        check("admin 非 developer → 403", st == 403, "status=%s" % st)
        st, body, _raw = http_json(base, "/api/admin/users?admin_account=1000000000&admin_password=wrong")
        check("admin 密码错 → 403", st == 403, "status=%s" % st)
        st, body, _raw = http_json(base, "/api/admin/users")
        check("admin 缺凭据 → 403", st == 403, "status=%s" % st)

        dev_pwd = store.plain_password("1000000000")
        st, body, raw = http_json(base, "/api/admin/users?admin_account=1000000000&admin_password="
                                  + urllib.parse.quote(dev_pwd))
        check("admin users 200", st == 200 and body.get("ok") is True, "status=%s" % st)
        users = body.get("users") or []
        check("admin users 5 个账号", len(users) == 5, "len=%d" % len(users))
        u111 = next((u for u in users if u.get("account") == "111"), {})
        check("admin users 明文密码=123456", u111.get("password") == "123456",
              repr(u111.get("password")))
        check("admin users 在线=真", u111.get("online") is True, repr(u111.get("online")))
        check("admin users 有 last_login", bool(u111.get("last_login")), repr(u111.get("last_login")))
        sess111 = u111.get("sessions") or []
        check("admin users 有会话（device/host/ip）",
              bool(sess111) and sess111[0].get("device_id") == "dev-selftest"
              and sess111[0].get("host") == "selftest-host"
              and bool(sess111[0].get("ip")),
              json.dumps(sess111[:1], ensure_ascii=False))

        st, body, _raw = http_json(base, "/api/admin/sessions?admin_account=1000000000&admin_password="
                                  + urllib.parse.quote(dev_pwd))
        check("admin sessions 200 且有记录",
              st == 200 and len(body.get("sessions") or []) >= 1,
              "status=%s n=%s" % (st, len(body.get("sessions") or [])))

        # ---------- 5. set_password → 旧 token 立刻失效 ----------
        st, body, _raw = http_json(base, "/api/admin/set_password", {
            "admin_account": "1000000000", "admin_password": dev_pwd,
            "account": "111", "password": "abc123"})
        check("set_password 200", st == 200 and body.get("ok") is True,
              "status=%s %s" % (st, body.get("error")))
        check("set_password pwd_version=2", int(body.get("pwd_version") or 0) == 2,
              repr(body.get("pwd_version")))
        check("set_password 失效 token 数=1", int(body.get("invalidated") or 0) == 1,
              repr(body.get("invalidated")))
        st, body, _raw = http_json(base, "/api/heartbeat", {"token": token})
        check("旧 token heartbeat → 401 password_changed",
              st == 401 and body.get("reason") == "password_changed",
              "status=%s reason=%s" % (st, body.get("reason")))
        st, body, _raw = http_json(base, "/api/login", {"account": "111", "password": "123456"})
        check("旧密码 login → 401", st == 401, "status=%s" % st)
        st, body, _raw = http_json(base, "/api/login", {"account": "111", "password": "abc123"})
        check("新密码 login → 200", st == 200 and body.get("ok") is True, "status=%s" % st)
        token2 = str(body.get("token") or "")
        check("新密码拿到新 token", token2 != "" and token2 != token, "len=%d" % len(token2))
        st, body, _raw = http_json(base, "/api/admin/users?admin_account=1000000000&admin_password="
                                  + urllib.parse.quote(dev_pwd))
        u111 = next((u for u in (body.get("users") or []) if u.get("account") == "111"), {})
        check("admin users 明文密码已变成 abc123", u111.get("password") == "abc123",
              repr(u111.get("password")))
        # 改回 123456
        st, body, _raw = http_json(base, "/api/admin/set_password", {
            "admin_account": "1000000000", "admin_password": dev_pwd,
            "account": "111", "password": "123456"})
        check("改回 123456 → 200（pwd_version=3）",
              st == 200 and int(body.get("pwd_version") or 0) == 3,
              "status=%s version=%s" % (st, body.get("pwd_version")))
        st, body, _raw = http_json(base, "/api/login", {"account": "111", "password": "123456"})
        check("恢复后 123456 又能登录", st == 200, "status=%s" % st)
        token3 = str(body.get("token") or "")

        # ---------- 6. kick ----------
        st, body, _raw = http_json(base, "/api/admin/kick", {
            "admin_account": "1000000000", "admin_password": dev_pwd, "account": "111"})
        check("kick 200", st == 200 and body.get("ok") is True,
              "status=%s %s" % (st, body.get("error")))
        st, body, _raw = http_json(base, "/api/heartbeat", {"token": token3})
        check("被踢 token heartbeat → 401 kicked",
              st == 401 and body.get("reason") == "kicked",
              "status=%s reason=%s" % (st, body.get("reason")))
        st, body, _raw = http_json(base, "/api/admin/users?admin_account=1000000000&admin_password="
                                  + urllib.parse.quote(dev_pwd))
        u111 = next((u for u in (body.get("users") or []) if u.get("account") == "111"), {})
        check("被踢后 111 显示离线", u111.get("online") is False, repr(u111.get("online")))

        # ---------- 7. add / update / delete ----------
        st, body, _raw = http_json(base, "/api/admin/user", {
            "admin_account": "1000000000", "admin_password": dev_pwd, "action": "add",
            "account": "999", "nickname": "临时工", "level": "member", "password": "pw999"})
        check("admin add 200", st == 200 and body.get("ok") is True,
              "status=%s %s" % (st, body.get("error")))
        check("add 后账号数=6", store.count() == 6, "count=%d" % store.count())
        st, body, _raw = http_json(base, "/api/login", {"account": "999", "password": "pw999"})
        check("新账号能登录", st == 200, "status=%s" % st)
        st, body, _raw = http_json(base, "/api/admin/user", {
            "admin_account": "1000000000", "admin_password": dev_pwd, "action": "update",
            "account": "999", "nickname": "临时工2", "level": "leader"})
        check("admin update 200", st == 200 and body.get("ok") is True,
              "status=%s %s" % (st, body.get("error")))
        check("update 生效（等级 leader）", store.get("999").get("level") == "leader",
              repr(store.get("999").get("level")))
        st, body, _raw = http_json(base, "/api/admin/user", {
            "admin_account": "1000000000", "admin_password": dev_pwd, "action": "delete",
            "account": "999"})
        check("admin delete 200", st == 200 and body.get("ok") is True,
              "status=%s %s" % (st, body.get("error")))
        check("delete 后账号数=5", store.count() == 5, "count=%d" % store.count())
        st, body, _raw = http_json(base, "/api/admin/user", {
            "admin_account": "1000000000", "admin_password": dev_pwd, "action": "delete",
            "account": "1000000000"})
        check("不能删除自己", st >= 400, "status=%s" % st)

        # ---------- 8. logout ----------
        st, body, _raw = http_json(base, "/api/login", {"account": "111", "password": "123456"})
        token4 = str(body.get("token") or "")
        st, body, _raw = http_json(base, "/api/logout", {"token": token4})
        check("logout 200", st == 200 and body.get("ok") is True, "status=%s" % st)
        st, body, _raw = http_json(base, "/api/heartbeat", {"token": token4})
        check("logout 后 heartbeat 401", st == 401, "status=%s" % st)

        # ---------- 9. 404 ----------
        st, body, _raw = http_json(base, "/api/nope")
        check("未知接口 404", st == 404, "status=%s" % st)

        # ---------- 10. 限速 ----------
        limiter = srv_mod.RateLimiter({"t": (3, 60.0)})
        allowed = [limiter.check("t", "1.2.3.4")[0] for _ in range(4)]
        check("限速：3 次放过、第 4 次拦下", allowed == [True, True, True, False], repr(allowed))
        other = limiter.check("t", "5.6.7.8")[0]
        check("限速：不同 IP 互不影响", other is True, repr(other))

        # ---------- 11. 日志不含明文密码 ----------
        try:
            with open(os.path.join(store.dir, "server.log"), "r", encoding="utf-8",
                      errors="replace") as fp:
                log_text = fp.read()
        except Exception:  # noqa: BLE001
            log_text = ""
        check("日志有内容", len(log_text) > 0, "len=%d" % len(log_text))
        check("日志不含明文密码 abc123", "abc123" not in log_text, "")
        leak_lines = [ln.replace(dev_pwd, "***") for ln in log_text.splitlines()
                      if dev_pwd and dev_pwd in ln]
        check("日志不含开发者明文密码", not leak_lines,
              ("命中 %d 行：%s" % (len(leak_lines), leak_lines[:2])) if leak_lines else "")
    finally:
        try:
            srv.shutdown()
        except Exception:  # noqa: BLE001
            pass
        try:
            srv.server_close()
        except Exception:  # noqa: BLE001
            pass
        if tmp:
            shutil.rmtree(tmp, ignore_errors=True)

    print("\n自检结果：PASS %d / FAIL %d（共 %d 项）" % (PASS, FAIL, PASS + FAIL))
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    raise SystemExit(run())
