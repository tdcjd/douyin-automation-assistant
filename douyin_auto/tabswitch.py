"""★ v1.0.7：**切换目标账号 = 同一个窗口里换标签**（不再"关窗 → 开窗"）。

用户原话：
> 「现在切换目标账号是根据**关闭先前目标账号的窗口**再**打开另一个窗口**来进行对目标账号的
>   操作，这样不可避免会**再弹窗**。如果改成**在同一个窗口打开一个新的页面**（用这个操作号
>   对新的目标账号操作），把之前完成任务的窗口/标签关掉，是否能解决切换账号时的弹窗问题？」

用户确认的口径（逐条对着实现）：
  ① **同一个操作号的同一次运行里，绝不关浏览器窗口**：窗口 / context 全程复用
     （由 `session_reuse.py` 保证：同一个 profile 只启动一次浏览器）；
  ② 新目标在**新标签页**里打开（沿用现有进入方式：搜索页 / 作者主页 / 点作品卡片）；
  ③ **等新页面加载完并确认可操作（能定位到主页/作品列表）之后**，才关旧目标的标签
     —— 就是本模块的 `begin_switch()`（开新标签、登记旧标签） +
     `commit_switch()`（新页面就绪 → 关旧标签）这一对；
  ④ 建议的标签结构 `[搜索/首页标签] [当前目标主页标签] [+ 临时标签]`，
     **总数 ≤ MAX_TABS(4)**，多余/闲置的自动关掉并记日志（`enforce_tab_limit`）；
  ⑤ **验证码所在的标签绝不能被关**：`mark_captcha_page()` 记下来，
     `close_pages()` / `enforce_tab_limit()` 都会跳过它并记一行日志。

日志（★ v1.0.31 起用户点名要能在日志里核对的三行，本模块是唯一的出口）：
  · `切目标：准备在同一窗口换到「B」（当前 1 个标签）`
  · `切目标：同一标签导航到 B（不新建标签）`  ← ★ v1.0.31 新增（A 的核心）
  · `切目标完成：同一标签已在「B」（旧目标「A」由这次导航直接替换，不关任何标签）`
  · （另有一行由 `session_reuse.release()` 打）`窗口复用：本次运行共 1 个窗口（未发生关窗/开窗）`
"""

from __future__ import annotations

from . import focus

#: 一个窗口里最多留几个标签：`[搜索/首页] [当前目标主页] [+ 临时] [验证码]`
MAX_TABS = 4

SWITCH_BEGIN_LOG = "切换目标：准备在同一窗口换到「%s」（当前 %d 个标签）"
SWITCH_READY_LOG = "新页面已就绪 → 关闭旧目标「%s」的标签（窗口保留）"
SWITCH_NO_WORKS_LOG = "新目标没取到作品 → 也先把旧目标「%s」的标签收掉（窗口保留）"
SWITCH_EVIDENCE_LOG = (
    "窗口复用证据：浏览器启动次数=%s（本次运行共 %s 个窗口，未发生关窗/开窗）；windowId=%s"
)
SWITCH_DETAIL_LOG = (
    "标签结构：当前 %d 个标签（入口/搜索标签 + 当前目标主页标签 + 临时标签，上限 %d）"
)
LIMIT_LOG = "标签数限制：已自动关掉 %d 个闲置标签（现在 %d 个，上限 %d）"
CAPTCHA_KEEP_LOG = "验证码所在标签不关（正在等你手动完成验证）"
CLOSE_FAIL_LOG = "关闭旧目标标签失败（忽略，窗口保留）：%s"
SWITCH_DEGRADE_LOG = (
    "切换目标：没能新开标签（%s）→ 退回同一个标签里继续（窗口照样复用，不关窗不开窗）"
)
#: ★ v1.0.31（本轮·A）：**切目标 = 同一个标签导航**（用户点名的逐字日志）
SWITCH_SAME_TAB_LOG = "切目标：同一标签导航到 %s（不新建标签）"
SWITCH_SAME_TAB_COMMIT_LOG = (
    "切目标完成：同一标签已在「%s」（旧目标「%s」由这次导航直接替换，不关任何标签）"
)
SWITCH_SAME_TAB_DEGRADE_LOG = (
    "切目标：拿不到可导航的标签（%s）→ 留在原页面继续（窗口照样复用，不关窗不开窗）"
)


# ==========================================================
#  会话上的小本子（属性都用 getattr/setattr 兜底：假会话单测也能跑）
# ==========================================================
def _get(session, name, default=None):
    try:
        return getattr(session, name, default)
    except Exception:  # noqa: BLE001
        return default


def _set(session, name, value) -> None:
    try:
        setattr(session, name, value)
    except Exception:  # noqa: BLE001
        pass


def _alive(page) -> bool:
    if page is None:
        return False
    try:
        return not page.is_closed()
    except Exception:  # noqa: BLE001
        return False


def _log(logger, level: str, msg: str, *args) -> None:
    if logger is None:
        return
    try:
        getattr(logger, level)(msg, *args)
    except Exception:  # noqa: BLE001
        pass


def _enforce(session, logger, reason: str) -> bool:
    """★ v1.0.12：**窗口状态复核** —— 可能影响窗口状态的操作之后调一次（失败只记日志）。

    用户点名：**新开标签 / 切目标之后**都要复核一次最小化，并且日志里能看到
    `窗口状态复核=minimized（新开标签后）`。

    `cfg` 拿不到时用**默认配置**（`browser.keep_minimized` 默认就是 True）——
    不能用 None 去跳过复核，否则"切目标又把窗口弹出来"这条老毛病会漏过去。
    """
    try:
        cfg = _get(session, "cfg", None) or _get(session, "_cfg", None)
        if cfg is None:
            from .config import Config as _Config

            cfg = _Config()
        return bool(focus.enforce_minimized(session, cfg, logger, reason=reason))
    except Exception as exc:  # noqa: BLE001
        _log(logger, "debug", "窗口状态复核失败（忽略）：%s", exc)
        return False


def alive_pages(session) -> list:
    """当前窗口里还活着的标签页（顺序 = context.pages 的顺序）。"""
    out = []
    try:
        pages = list(session.context.pages)
    except Exception:  # noqa: BLE001
        return out
    for p in pages:
        if _alive(p):
            out.append(p)
    return out


def count_tabs(session) -> int:
    return len(alive_pages(session))


def tab_limit(session) -> int:
    """★ v1.0.31：单标签模式下上限 = **1**（窗口里只留一个标签）；老模式仍是 `MAX_TABS`。"""
    try:
        if bool(_get(session, "single_tab", False)):
            return 1
    except Exception:  # noqa: BLE001
        pass
    return MAX_TABS


# ==========================================================
#  ⑤ 验证码标签保护
# ==========================================================
def mark_captcha_page(session, page, logger=None) -> None:
    """★ 记下"验证码就在这一页" —— 后面任何关标签的动作都不会碰它。"""
    if session is None or page is None:
        return
    _set(session, "captcha_page", page)
    try:
        focus.register_page(page, session)
    except Exception:  # noqa: BLE001
        pass
    _log(logger, "debug", "已标记验证码所在标签（切换目标时不会被关掉）")


def clear_captcha_page(session, logger=None) -> None:
    """验证码过了 / 超时把那一页关掉了 → 清掉标记。"""
    if session is None:
        return
    if _get(session, "captcha_page", None) is not None:
        _set(session, "captcha_page", None)
        _log(logger, "debug", "验证码标签标记已清除")
    # ★ v1.0.31：验证码结束 → **结束"验证码可见窗口期"**（该按回去就按回去）
    try:
        focus.clear_captcha_hold(logger)
    except Exception:  # noqa: BLE001
        pass


def captcha_page(session):
    page = _get(session, "captcha_page", None)
    return page if _alive(page) else None


# ==========================================================
#  ①②③ 开新标签 / 关旧标签
# ==========================================================
def close_pages(session, pages, logger=None, reason: str = "") -> int:
    """关掉指定的标签页（**永不关**：验证码标签、当前工作页）。

    返回真正关掉几个。任何失败都只记日志。
    """
    n = 0
    cur = _get(session, "page", None)
    cap = captcha_page(session)
    for p in list(pages or []):
        if not _alive(p):
            continue
        # ★ v1.0.18：验证码保护**优先级最高**（并且一定要留下那行日志）——
        #   以前是先判"当前页"再判验证码，导致"验证码页正好是当前页"时那行
        #   `验证码所在标签不关（正在等你手动完成验证）` 不会被记下来（用户核对不到）。
        if cap is not None and p is cap:
            _log(logger, "info", CAPTCHA_KEEP_LOG)
            continue
        if p is cur:
            continue
        try:
            p.close()
            n += 1
        except Exception as exc:  # noqa: BLE001
            _log(logger, "debug", CLOSE_FAIL_LOG, exc)
    if n:
        _log(logger, "info", "已关闭 %d 个标签（%s；窗口保留）", n, reason or "旧目标标签")
    return n


def enforce_tab_limit(session, keep=(), logger=None, max_pages: int = MAX_TABS) -> int:
    """标签总数超过 `max_pages` 时，把**闲置标签**（keep 之外的）自动关掉并记日志。"""
    pages = alive_pages(session)
    if len(pages) <= int(max_pages):
        return 0
    keep_ids = set()
    for p in list(keep or []):
        if p is not None:
            keep_ids.add(id(p))
    for p in (_get(session, "page", None), captcha_page(session)):
        if p is not None:
            keep_ids.add(id(p))
    idle = [p for p in pages if id(p) not in keep_ids]
    n = 0
    while idle and (len(pages) - n) > int(max_pages):
        p = idle.pop(0)
        try:
            p.close()
            n += 1
        except Exception as exc:  # noqa: BLE001
            _log(logger, "debug", CLOSE_FAIL_LOG, exc)
    if n:
        _log(logger, "info", LIMIT_LOG, n, count_tabs(session), int(max_pages))
    return n


def _open_same_tab(session, logger, url: str, label: str):
    """★ v1.0.31：**切目标 = 在"当前工作标签"里导航到新目标**（绝不新建标签）。

    为什么不再"新建标签再关旧的"：上一轮真机实测 Chrome 上后台新标签那条路走不通
    （`Target.createTarget(background=true)` 的 target 不出现在 `context.pages`），
    退回前台 `context.new_page()` → 前台被抢（204 次采样里 127 次）。
    本轮统一改成"同一个标签导航"（旧目标 → 新目标），日志逐字：
    `切目标：同一标签导航到 <新目标>（不新建标签）`。

    返回可用的 page（拿不到返回 None，调用方按"降级"处理）。
    """
    page = _get(session, "page", None)
    if not _alive(page):
        # 当前页没了 → 认领窗口里现成的标签（**绝不新建**）
        try:
            for p in alive_pages(session):
                page = p
                break
        except Exception:  # noqa: BLE001
            page = None
    if page is None:
        # 唯一例外：窗口里一个标签都没有了 → 允许建 1 个（browser 内部处理）
        try:
            page = session.new_page(url) if hasattr(session, "new_page") else None
        except Exception as exc:  # noqa: BLE001
            _log(logger, "debug", "切目标：连「唯一新建」都失败（忽略）：%s", exc)
            page = None
    if page is None:
        _log(logger, "warning", SWITCH_SAME_TAB_DEGRADE_LOG, "窗口里没有可用标签")
        return None
    _log(logger, "info", SWITCH_SAME_TAB_LOG, label or url or "新目标")
    try:
        if url:
            focus.navigate_same_tab(page, url, logger, reason="切目标", session=session)
        else:
            focus.after_navigation(session, reason="切目标", cfg=_get(session, "cfg", None),
                                   logger=logger, page=page)
    except Exception as exc:  # noqa: BLE001
        _log(logger, "debug", "切目标导航出错（继续用这个标签）：%s", exc)
    return page


def begin_switch(session, logger, label, *, switching=None, humanizer=None,
                 create_tab: bool = True, pending=None, target_pages=None,
                 start_url: str = "") -> dict:
    """**开始切换目标**：★ v1.0.31 起 = **同一个标签导航到新目标**（不新建标签）。

    参数：
        label        : 新目标的标识（抖音号 / 主页链接，日志里显示用）
        switching    : 是否真的算"切换"（None = 自动：之前记录过目标就算切换）
        create_tab   : False 时不导航（调用方自己导航，例如新作品模式的 `_opener`）
        pending      : 旧目标的标签（★ v1.0.31 起**不关**：同一个标签已经被导航替换了）
        target_pages : 顺便把这个写进本子（新作品模式用）
        start_url    : 导航到哪个地址（一般给抖音首页；空 = 只做一次复核）

    返回 state（交给 `commit_switch()`）。**任何失败都降级**：留在原页面继续，
    窗口照样复用（不关窗、不开窗、不新建标签）。
    """
    label = str(label or "").strip()
    old = str(_get(session, "last_target_label", "") or "")
    if switching is None:
        switching = bool(old)
    st = {
        "switching": bool(switching),
        "old_label": old or "上一个目标",
        "label": label,
        "pending": [],
        "new_page": None,
        "committed": False,
        "closed": 0,
        # ★ v1.0.31：本次切目标走的是"同一个标签导航"（没有旧标签要关）
        "same_tab": False,
    }
    if target_pages is not None:
        _set(session, "target_pages", list(target_pages))
    if not st["switching"]:
        # 第一个目标：不导航也不新建标签（保持"一个窗口一个入口页"的原样流程）
        _set(session, "last_target_label", label)
        if target_pages is not None:
            _set(session, "target_pages", list(target_pages))
        st["committed"] = True
        return st

    src_pages = pending if pending is not None else _get(session, "target_pages", []) or []
    st["pending"] = [p for p in src_pages if _alive(p)]
    # 用户点名的日志（"当前 N 个标签"= 导航之前窗口里已有的标签数；单标签模式下恒为 1）
    tabs_before = count_tabs(session)
    _log(logger, "info", SWITCH_BEGIN_LOG, label or "新目标", tabs_before)

    if create_tab:
        newp = None
        try:
            newp = _open_same_tab(session, logger, start_url, label)
        except Exception as exc:  # noqa: BLE001
            newp = None
            _log(logger, "warning", SWITCH_DEGRADE_LOG, f"同一标签导航失败：{exc}")
        if newp is None:
            st["switching"] = False
            st["committed"] = True
            _set(session, "last_target_label", label)
            return st
        _set(session, "page", newp)
        st["new_page"] = newp
        st["same_tab"] = True
        # ★ v1.0.31：同一个标签导航 → **没有"旧标签"**，commit 阶段**一个标签都不关**
        st["pending"] = []
        # 导航后已经做了完整复核；这里再补一次"窗口状态复核"（切目标边界，日志可核对）
        _enforce(session, logger, "切目标后（同一标签导航）")

    cur = st.get("new_page") or _get(session, "page", None)
    info = focus.window_info(session, cur, logger)
    launches = int(_get(session, "_launches", 1) or 1)
    _log(logger, "info", SWITCH_EVIDENCE_LOG, launches, launches, info.get("windowId"))
    _log(logger, "info", SWITCH_DETAIL_LOG, count_tabs(session), tab_limit(session))
    return st


def commit_switch(session, state, logger, *, keep=(), ready: bool = True) -> int:
    """**新目标已就绪** → 收尾（★ v1.0.31：同一个标签导航，**不关任何标签**）。

    同一标签模式下旧目标是被"导航"替换掉的，逻辑上不存在"旧标签要关"这件事 ——
    所以这里 **0 次 `close_pages` / 0 次 `close_all`**，只把本目标的标签记进会话本子，
    并限制标签总数（单标签模式下上限 = 1，多出来的闲置标签会被收掉）。
    返回关掉几个标签（同一标签模式下恒为 0）。
    """
    if not state:
        return 0
    if not state.get("switching"):
        # 第一个目标：没有"旧标签"要关 —— 只把**本目标的标签**记到会话上
        state["committed"] = True
        pages = [p for p in list(keep or []) if p is not None]
        if pages:
            _set(session, "target_pages", pages)
        if state.get("label"):
            _set(session, "last_target_label", state["label"])
        _log(logger, "debug", "已记下本目标的标签 %d 个（同一个窗口里导航，不新建不关闭）", len(pages))
        return 0
    if state.get("committed"):
        return 0
    st = state
    newp = st.get("new_page") or _get(session, "page", None)
    old_label = st.get("old_label") or "上一个目标"
    n = 0
    if st.get("same_tab"):
        # ★ v1.0.31：**同一个标签导航** → 不关旧标签（一个都不关）
        _log(logger, "info", SWITCH_SAME_TAB_COMMIT_LOG, st.get("label") or "新目标", old_label)
    else:
        pend = [p for p in (st.get("pending") or []) if _alive(p) and p is not newp]
        n = close_pages(session, pend, logger, reason="旧目标的标签（新页面已就绪）")
        if ready:
            _log(logger, "info", SWITCH_READY_LOG, old_label)
        else:
            _log(logger, "info", SWITCH_NO_WORKS_LOG, old_label)
    st["committed"] = True
    st["closed"] = n
    keep_list = [p for p in list(keep or []) if p is not None]
    for p in (newp, _get(session, "page", None)):
        if p is not None and all(p is not k for k in keep_list):
            keep_list.append(p)
    _set(session, "target_pages", keep_list)
    _set(session, "last_target_label", st.get("label") or "")
    _log(logger, "info", SWITCH_DETAIL_LOG, count_tabs(session), tab_limit(session))
    enforce_tab_limit(session, keep_list, logger, max_pages=tab_limit(session))
    # ★ v1.0.15（任务 A，解除条件 ②）：**切换目标时恢复后台模式** —— 你手动点出来的窗口
    #   会在这里回到"平时最小化、不抢焦点"的状态（并记一条
    #   `手动优先已结束（切换目标/账号）→ 恢复自动最小化 / 后台模式`）。
    try:
        focus.release_manual_override(logger, why="切换目标/账号", session=session)
    except Exception as exc:  # noqa: BLE001
        try:
            logger.debug("解除手动优先失败（忽略）：%s", exc)
        except Exception:  # noqa: BLE001
            pass
    # ★ v1.0.12：切换目标（关旧标签）之后**复核窗口状态**（用户：切目标后不许再弹出来）
    _enforce(session, logger, "切换目标后")
    return n


def target_label(cfg) -> str:
    """日志里显示的"目标"名字：优先用抖音号/主页链接，其次用来源。"""
    try:
        q = str(getattr(getattr(cfg, "target", None), "query", "") or "").strip()
    except Exception:  # noqa: BLE001
        q = ""
    if q:
        return q[:60]
    try:
        src = str(getattr(getattr(cfg, "target", None), "source", "") or "").strip()
    except Exception:  # noqa: BLE001
        src = ""
    return {"search": "搜索目标", "profile": "个人主页", "feed": "关注流"}.get(src, src or "本次目标")


__all__ = [
    "CAPTCHA_KEEP_LOG",
    "MAX_TABS",
    "SWITCH_BEGIN_LOG",
    "SWITCH_READY_LOG",
    "SWITCH_SAME_TAB_COMMIT_LOG",
    "SWITCH_SAME_TAB_LOG",
    "alive_pages",
    "begin_switch",
    "captcha_page",
    "clear_captcha_page",
    "close_pages",
    "commit_switch",
    "count_tabs",
    "enforce_tab_limit",
    "mark_captcha_page",
    "tab_limit",
    "target_label",
]
