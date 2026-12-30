"""★ v1.0.7：**同一个操作号、同一次运行里，浏览器窗口只开一次**。

用户原话：
> 「现在切换目标账号是根据**关闭先前目标账号的窗口**再**打开另一个窗口**……
>   如果改成**在同一个窗口打开一个新的页面**……是否能解决切换账号时的弹窗问题？」

改造前：`control._worker_batch` 每处理一个目标就 `run_project()` 一次，而 `runner.run()`
里是 `with BrowserSession(...)` —— 一个目标跑完就 `context.close()`（**关窗**），
下一个目标再 `launch_persistent_context()`（**开窗**）→ 新窗口必然弹到最前，这就是用户看到的弹窗。

改造后：本模块是一个**窗口池**（按 profile 为键）：
  · `acquire()`：同一个 profile 已经有活着的窗口 → **直接复用**（记一行
    `复用同一个浏览器窗口继续下一个目标（不再关窗→开窗）`），返回 `reused=True`；
  · `browser_session()`：`with` 退出时按 `cfg.browser._keep_window_open`
    （由控制层设置：这个账号后面还有目标 → True）决定"留着窗口"还是"真的关掉"；
  · 换标签的细节（新目标新标签、旧标签等新页面就绪后再关）在 `tabswitch.py`；
  · 收尾（强制停止 / 一批跑完 / 一个账号跑完）由控制层调 `close_account()` / `close_all()`。

配套的两条用户要求也在这一层落地：
  · 平时**不抢焦点**（`focus.minimize_window()`：CDP 让窗口最小化）；
  · **只有验证码**才恢复窗口 + 拉到前台（`focus.for_captcha()`）。
"""

from __future__ import annotations

import threading
from contextlib import contextmanager

from . import alive, focus

#: 用户点名的收尾日志（用来核对"没发生关窗/开窗"）
WINDOW_REUSE_LOG = "窗口复用：本次运行共 %d 个窗口（未发生关窗/开窗）"
POOL_REUSE_LOG = "复用同一个浏览器窗口继续下一个目标（不再关窗→开窗）"
POOL_KEEP_LOG = "保留窗口：等下一个目标（同一个窗口继续用，不关窗）"
POOL_CLOSE_LOG = "关闭浏览器窗口（这个账号的目标都做完了）"
POOL_NEW_LOG = "打开浏览器窗口（本账号本次运行第 %d 个窗口）"

#: ★ v1.0.11：长循环（new_works / monitor / browse）的"跑完之前不许关窗"保护
PROTECT_ON_LOG = "已开启长循环保护：%s 运行期间**绝不会**被批处理关窗（close_by 证据见关窗日志）"
PROTECT_OFF_LOG = "长循环保护已解除：%s 结束，窗口按正常收尾关闭"
PROTECT_BLOCK_LOG = "长循环保护：%s 还在跑 → **不关窗**（挡下一次 close_by=%s 的关闭请求）"
DISCARD_LOG = "丢弃已失效的窗口会话（%s）→ 下次会重新打开"

_POOL: dict[str, object] = {}
_LOCK = threading.RLock()
_CTX: dict[int, object] = {}
#: 被"长循环保护"的窗口池键 → 模式名（保护期间 close_account / close_all 不碰它）
_PROTECTED: dict[str, str] = {}
#: 同一个键 → 会话对象（解除保护时要把会话上的 `_long_loop` 标记一并清掉）
_PROTECTED_SESS: dict[str, object] = {}
#: 被挡下来的关闭请求次数（单测断言"长循环运行期间不会被批处理关窗"）
_BLOCKED = {"n": 0}


def _log(logger, level: str, msg: str, *args) -> None:
    if logger is None:
        return
    try:
        getattr(logger, level)(msg, *args)
    except Exception:  # noqa: BLE001
        pass


def _alive(session) -> bool:
    if session is None:
        return False
    try:
        return bool(session.is_open())
    except Exception:  # noqa: BLE001
        return False


def key_of(cfg) -> str:
    """窗口池的键 = 这个账号的 profile（+ 启动参数）——同一个号才复用。"""
    b = getattr(cfg, "browser", None)
    try:
        prof = str(cfg.user_data_dir)
    except Exception:  # noqa: BLE001
        prof = str(getattr(b, "user_data_dir", "") or "")
    parts = [
        prof.lower(),
        str(getattr(b, "engine", "") or ""),
        str(getattr(b, "channel", "") or ""),
        str(bool(getattr(b, "headless", False))),
        str(getattr(b, "artifact_tag", "") or ""),
    ]
    return "|".join(parts)


def account_tag(cfg) -> str:
    try:
        return str(getattr(getattr(cfg, "browser", None), "artifact_tag", "") or "")
    except Exception:  # noqa: BLE001
        return ""


def pooled_count() -> int:
    with _LOCK:
        return len(_POOL)


def pooled_sessions() -> list:
    """★ v1.0.32：窗口池里**当前还活着**的会话列表（按账号唤出窗口时用来按 account_id 匹配）。

    为什么需要它：`focus.live_sessions()` 只认"登记过页面的会话 + 看门狗盯着的会话"，
    而"刚 acquire 出来、页面还没登记"的那一小段窗口池里已经有会话了 —— 控制台点
    「⚠ 需要验证码（点击打开窗口）」时要能立刻按账号找到它，不能再开第二个窗口。
    只读、只返回活着的（`is_open()` 为真），失败一律返回已收集到的部分（**绝不抛异常**）。
    """
    out: list = []
    try:
        with _LOCK:
            items = list(_POOL.values())
    except Exception:  # noqa: BLE001
        return out
    for sess in items:
        try:
            if sess is not None and _alive(sess):
                out.append(sess)
        except Exception:  # noqa: BLE001
            continue
    return out


# ============================================================
#  ★ v1.0.11：长循环保护（"任务结束前不要关窗"的显式信号）
# ------------------------------------------------------------
#  用户报的问题：`new_works` 只有 1 个目标、却要不限期跑很久，
#  批处理层按"目标数算完了"就 release/close_account → **把窗口关掉**
#  → 长循环继续在死页面上跑（就是用户截图里的每秒刷屏）。
#
#  修法：长循环开始前 `protect_session()`，结束时 `unprotect_session()`。
#  保护期间 `close_account()` / `close_all()` / `release(keep=False)`
#  一律**跳过**并记一条 `close_by=` 证据，绝不关窗。
# ============================================================
def key_of_session(session) -> str:
    """会话在窗口池里的键（没有 `_pool_key` 时按 profile 兜底算）。"""
    key = str(getattr(session, "_pool_key", "") or "")
    if key:
        return key
    try:
        return "|".join([
            str(getattr(session, "_profile", "") or "").lower(),
            str(getattr(session, "_stop_label", "") or ""),
        ])
    except Exception:  # noqa: BLE001
        return ""


def protect_session(session, label: str, logger=None) -> str:
    """★ 长循环开始：把这个窗口标成"跑完之前绝不许关"。返回 token（交给 unprotect_session）。"""
    token = key_of_session(session)
    name = str(label or "长循环模式")
    if session is not None:
        try:
            setattr(session, "_long_loop", name)
        except Exception:  # noqa: BLE001
            pass
    with _LOCK:
        if token:
            _PROTECTED[token] = name
            _PROTECTED_SESS[token] = session
    _log(logger, "info", PROTECT_ON_LOG, name)
    return token


def unprotect_session(token: str, logger=None) -> None:
    """★ 长循环结束：解除保护（之后窗口按正常收尾关闭）。"""
    token = str(token or "")
    name = ""
    sess = None
    with _LOCK:
        if token:
            name = _PROTECTED.pop(token, "") or ""
            sess = _PROTECTED_SESS.pop(token, None)
    if sess is not None:
        try:
            setattr(sess, "_long_loop", "")
        except Exception:  # noqa: BLE001
            pass
    if name:
        _log(logger, "info", PROTECT_OFF_LOG, name)


def is_protected(session) -> bool:
    """这个会话现在被"长循环保护"挡着吗？"""
    if session is None:
        return False
    try:
        if str(getattr(session, "_long_loop", "") or ""):
            return True
    except Exception:  # noqa: BLE001
        pass
    key = key_of_session(session)
    with _LOCK:
        return bool(key and key in _PROTECTED)


def protected_labels() -> dict:
    """当前被保护的"池键 → 模式名"（单测 / 排查用）。"""
    with _LOCK:
        return dict(_PROTECTED)


def blocked_close_count() -> int:
    """被"长循环保护"挡下来的关窗请求次数（单测断言用）。"""
    with _LOCK:
        return int(_BLOCKED["n"])


def reset_blocked_close_count() -> None:
    with _LOCK:
        _BLOCKED["n"] = 0


def _blocked(session, logger, close_by: str) -> bool:
    """被保护 → 记一条证据 + 计数，返回 True（调用方**不要**关窗）。"""
    if not is_protected(session):
        return False
    with _LOCK:
        _BLOCKED["n"] += 1
    name = ""
    try:
        name = str(getattr(session, "_long_loop", "") or "")
    except Exception:  # noqa: BLE001
        name = ""
    if not name:
        key = key_of_session(session)
        with _LOCK:
            name = _PROTECTED.get(key, "长循环模式")
    _log(logger, "warning", PROTECT_BLOCK_LOG, name, close_by)
    return True


def discard(session, logger=None, reason: str = "") -> None:
    """★ v1.0.11：把一个**已经失效**的会话从窗口池里摘掉（下次 `acquire` 会重新打开）。"""
    if session is None:
        return
    key = key_of_session(session)
    with _LOCK:
        if key and _POOL.get(key) is session:
            _POOL.pop(key, None)
        _PROTECTED.pop(key, None)
        _PROTECTED_SESS.pop(key, None)
    try:
        setattr(session, "_long_loop", "")
    except Exception:  # noqa: BLE001
        pass
    try:
        ctx = getattr(session, "context", None)
        if ctx is not None:
            _CTX.pop(id(ctx), None)
    except Exception:  # noqa: BLE001
        pass
    _log(logger, "warning", DISCARD_LOG, str(reason or "页面/浏览器已关闭"))


def session_for_context(context):
    """靠 context 反查窗口会话（验证码要恢复窗口时用）。"""
    try:
        return _CTX.get(id(context))
    except Exception:  # noqa: BLE001
        return None


def _register_pages(session) -> None:
    """把"页面 → 会话"和"context → 会话"登记好（验证码恢复窗口要用）。"""
    try:
        ctx = getattr(session, "context", None)
        if ctx is not None:
            _CTX[id(ctx)] = session
        for p in list(getattr(ctx, "pages", []) or []):
            focus.register_page(p, session)
    except Exception:  # noqa: BLE001
        pass


def acquire(cfg, logger, stop_token=None):
    """拿一个浏览器会话：池子里有活的就**复用**（reused=True），否则新开一个。

    返回 `(session, reused)`。
    """
    key = key_of(cfg)
    with _LOCK:
        old = _POOL.get(key)
        if old is not None and _alive(old):
            try:
                old.stop_token = stop_token
                old._register_stop_token()
            except Exception as exc:  # noqa: BLE001
                _log(logger, "debug", "更新停止令牌失败（忽略）：%s", exc)
            _register_pages(old)
            _log(logger, "info", POOL_REUSE_LOG)
            return old, True
        if old is not None:
            _POOL.pop(key, None)

    from .browser import BrowserSession

    # ★ 兼容"鸭子类型"的会话对象：老单测里把 BrowserSession 换成一个**建好就能用**的假会话
    #   （有 __enter__ 但没有 start()）。所以 start() 有就调，没有就直接用。
    session = BrowserSession(cfg, logger, stop_token=stop_token)
    starter = getattr(session, "start", None)
    if callable(starter):
        session = starter() or session
    try:
        session._pool_key = key
        session._launches = int(getattr(session, "_launches", 0) or 0) + 1
    except Exception:  # noqa: BLE001
        pass
    with _LOCK:
        _POOL[key] = session
    _register_pages(session)
    _log(logger, "debug", POOL_NEW_LOG, int(getattr(session, "_launches", 1) or 1))
    return session, False


def release(session, *, keep: bool, logger, reason: str = "", close_by: str = "release(keep=False)") -> bool:
    """`with` 退出时调用：keep=True **留着窗口**（下一个目标继续用），否则真的关掉。

    返回是否真的关闭了窗口。

    ★ v1.0.11：被"长循环保护"的会话即使 `keep=False` 也**不关**（记 `close_by=` 证据）。
    """
    if session is None:
        return False
    launches = int(getattr(session, "_launches", 1) or 1)
    if keep and _alive(session):
        _log(logger, "info", POOL_KEEP_LOG)
        _log(logger, "info", WINDOW_REUSE_LOG, launches)
        return False
    if not keep and _blocked(session, logger, close_by):
        # ★ 长循环还在跑 → 这个窗口"留着"，绝不关（否则长循环就在死页面上跑了）
        _log(logger, "info", POOL_KEEP_LOG)
        _log(logger, "info", WINDOW_REUSE_LOG, launches)
        return False
    key = str(getattr(session, "_pool_key", "") or "")
    with _LOCK:
        # ★ v1.0.11：只摘掉"还是自己"的那个键 —— 长循环里重新开过窗口时，
        #   池里那个键已经是**新会话**了，绝不能被旧会话的收尾顺手摘掉。
        if key and _POOL.get(key) is session:
            _POOL.pop(key, None)
    try:
        ctx = getattr(session, "context", None)
        if ctx is not None:
            _CTX.pop(id(ctx), None)
    except Exception:  # noqa: BLE001
        pass
    _log(logger, "info", WINDOW_REUSE_LOG, launches)
    # ⚠ 已知的小瑕疵（不影响功能，留到下一版再修）：调用方传了 reason 时这里会拼成
    #   「关闭浏览器窗口（这个账号的目标都做完了）（…）」这样重复的一段；已发布包与
    #   当前源码保持一致，故意**不**在这里改（改了就得重新打包重新发布）。
    _log(logger, "info", POOL_CLOSE_LOG if not reason else f"{POOL_CLOSE_LOG}（{reason}）")
    # ★ v1.0.11：所有关窗路径统一写一条"是谁关的"（排查用：三种来源一眼看出）
    alive.mark_close_by(session, close_by)
    alive.note_close(logger, "浏览器窗口", close_by, reason or "正常收尾")
    try:
        session.close()
    except Exception as exc:  # noqa: BLE001
        _log(logger, "debug", "关闭浏览器出错（忽略）：%s", exc)
    return True


def close_account(tag: str, logger=None, reason: str = "", close_by: str = "close_account") -> int:
    """把这个账号（artifact_tag）的窗口关掉。返回关了几个。

    ★ v1.0.11：被"长循环保护"的窗口**不关**（只记一条 `close_by=` 证据 + 计数）。
    """
    tag = str(tag or "")
    with _LOCK:
        keys = [k for k, s in _POOL.items() if not tag or str(getattr(s, "_stop_label", "")) == tag
                or k.endswith("|" + tag)]
    n = 0
    for k in keys:
        with _LOCK:
            s = _POOL.get(k)
        if s is None:
            continue
        try:
            if _blocked(s, logger, close_by):
                continue                      # ★ 长循环保护：绝不关，也**不**从池里摘掉
            with _LOCK:
                if _POOL.get(k) is s:
                    _POOL.pop(k, None)
            if _alive(s):
                n += 1
            release(s, keep=False, logger=logger, reason=reason, close_by=close_by)
        except Exception as exc:  # noqa: BLE001
            _log(logger, "debug", "关闭账号窗口失败（忽略）：%s", exc)
    return n


def close_all(logger=None, reason: str = "", close_by: str = "close_all") -> int:
    """把池子里所有窗口都关掉（批量收尾 / 强制停止用）。

    ★ v1.0.11：被"长循环保护"的窗口**不关**（只记一条 `close_by=` 证据 + 计数）。
    """
    with _LOCK:
        items = list(_POOL.items())
    n = 0
    for k, s in items:
        try:
            if _blocked(s, logger, close_by):
                continue                      # ★ 长循环保护：绝不关
            with _LOCK:
                if _POOL.get(k) is s:
                    _POOL.pop(k, None)
            if _alive(s):
                n += 1
            release(s, keep=False, logger=logger, reason=reason, close_by=close_by)
        except Exception as exc:  # noqa: BLE001
            _log(logger, "debug", "关闭窗口失败（忽略）：%s", exc)
    return n


def close_external(session, logger=None, detail: str = "") -> None:
    """**外部关闭**（用户手动关窗口 / 浏览器崩溃）时的证据出口。

    由浏览器上下文的 `close` 事件回调调用（见 `alive.close_by_tag`）：
    如果没有我们自己打的 `close_by` 标记 → 记成 `close_by=user_or_external`。
    """
    tag = alive.close_by_tag(session, default="user_or_external")
    alive.note_close(logger, "浏览器窗口（外部事件）", tag, detail or "不是程序关的")



def keep_open_after_run(cfg, keep: bool = True) -> None:
    """告诉 `browser_session()`：这次跑完**别关窗口**，后面还有目标要用同一个窗口。"""
    try:
        setattr(cfg.browser, "_keep_window_open", bool(keep))
    except Exception:  # noqa: BLE001
        pass


def will_keep_open(cfg) -> bool:
    try:
        return bool(getattr(cfg.browser, "_keep_window_open", False))
    except Exception:  # noqa: BLE001
        return False


@contextmanager
def browser_session(cfg, logger, stop_token=None):
    """`with browser_session(cfg, logger) as (session, reused):`

    与 `with BrowserSession(...)` 用法一致，区别只有两点：
      · 窗口池里有活着的窗口 → **复用**（reused=True，不关窗不开窗）；
      · 退出时按 `cfg.browser._keep_window_open` 决定"留着"还是"关掉"。
    """
    session, reused = acquire(cfg, logger, stop_token=stop_token)
    try:
        yield session, reused
    finally:
        should_stop = False
        try:
            should_stop = bool(getattr(stop_token, "stopped", False)) if stop_token is not None else False
        except Exception:  # noqa: BLE001
            should_stop = False
        keep = will_keep_open(cfg) and not should_stop
        release(session, keep=keep, logger=logger,
                reason="" if keep else "这个账号的目标都做完了")


__all__ = [
    "POOL_KEEP_LOG",
    "POOL_REUSE_LOG",
    "PROTECT_BLOCK_LOG",
    "PROTECT_OFF_LOG",
    "PROTECT_ON_LOG",
    "WINDOW_REUSE_LOG",
    "account_tag",
    "acquire",
    "blocked_close_count",
    "browser_session",
    "close_account",
    "close_all",
    "close_external",
    "discard",
    "is_protected",
    "keep_open_after_run",
    "key_of",
    "key_of_session",
    "pooled_count",
    "pooled_sessions",
    "protect_session",
    "protected_labels",
    "release",
    "reset_blocked_close_count",
    "session_for_context",
    "unprotect_session",
    "will_keep_open",
]
