"""浏览 / 养号：让账号打开某个页面**停留 N 秒**，期间只"看"，不做任何互动。

用途举例：
    「让示例账号去这个抖音号的主页停留 60 秒」
    「所有账号在关注流里各刷 3 分钟」

和点赞/收藏/评论完全分开 —— 这里只"看"，不点任何按钮。

★ v1.0.5（用户已确认的口径，本次改动）：
    「只浏览」= **从作者主页列表**最上面**开始**（第 1 条，可能是置顶），
    **不互动**，**每 `actions.browse_scroll_seconds`（默认 30）秒**滑到下一个作品，
    **直到设定的浏览时间用完**（浏览时长沿用现有的"只浏览/停留时间"设置 ——
    也就是控制台/预设/智能体里的 `stay_seconds`，runner 侧叫 `browse(..., seconds=...)`）。

    实现要点（写死，别再改回去）：
      · 只有"**推进到下一个作品**"这一类操作被允许（按键 ArrowDown、点「下一个作品」控件、
        回作者主页点下一张作品卡片）—— 走 `_guard_advance()` 白名单，
        点赞/收藏/评论/关注/分享这些词**一律拦下**（日志 `只浏览：拦下一个非「推进」类操作…`）；
      · 每次推进都记日志：`只浏览：第 N 个作品（已看 X 秒 / 剩余 Y 秒）…`、
        `只浏览：30 秒到，滑到下一个作品 <aweme_id>`；
      · 播放器里推进不动 / 推进到的不是该目标的作品 → **回作者主页点下一张卡片兜底**；
      · 到时间 → `只浏览结束（共看 N 个作品，用时 X 分钟）`。
"""

from __future__ import annotations

import time

from . import feed
from . import selectors as S
from .control import RunAborted

#: ★ v1.0.5：「只浏览」默认每多少秒推进到下一个作品（配置 actions.browse_scroll_seconds）
DEFAULT_SCROLL_SECONDS = 30.0

#: ★ v1.0.5：允许的"推进"按键（只有这些键能被按下去）
ALLOWED_ADVANCE_KEYS = ("ArrowDown", "PageDown", "MediaTrackNext")

#: ★ v1.0.5：允许的"推进"操作标签（点击/日志里出现这些字样 = 推进类，白名单放行）
ALLOWED_ADVANCE_LABELS = ("下一个作品", "作品卡片(第", "只浏览推进")

#: ★ v1.0.5：**绝不允许**出现的互动操作（标签/选择器里出现任何一个 → 拦下 + 记日志）
FORBIDDEN_INTERACTION_WORDS = (
    "digg", "like", "collect", "favor", "comment", "follow", "share", "favorite",
    "点赞", "收藏", "评论", "关注", "分享", "赞赏",
)

#: ★ v1.0.5：本次浏览里"做过的推进操作"流水（单测直接断言它只含推进类操作）
OPS: list[str] = []


def reset_ops() -> None:
    """清空操作流水（单测每个用例开始前调一次）。"""
    OPS.clear()


def _guard_advance(op: str, logger=None) -> bool:
    """★ v1.0.5：只浏览的**操作白名单**。

      · 是"推进"类的（ArrowDown / 下一个作品 / 作品卡片(第 N 张)…）→ 放行；
      · 不是互动类的其它操作（滚动、等待、读页面）→ 放行（它们不改状态）；
      · **任何**点赞/收藏/评论/关注/分享相关的操作 → **拦下**（返回 False）+ 记一行日志。

    所有"点 + 按"的动作都必须先过这一关，单测靠它断言"只浏览全程 0 次互动"。
    """
    text = str(op or "")
    low = text.lower()
    OPS.append(text)
    if any(good in text for good in ALLOWED_ADVANCE_LABELS) or text in ALLOWED_ADVANCE_KEYS:
        return True
    if any(bad in low for bad in FORBIDDEN_INTERACTION_WORDS):
        if logger is not None:
            try:
                logger.error("只浏览：拦下一个非「推进」类操作（%s）—— 只浏览绝不做任何互动", text)
            except Exception:  # noqa: BLE001
                pass
        return False
    return True


def _scroll_seconds(cfg) -> float:
    """★ v1.0.5：`actions.browse_scroll_seconds`（默认 30 秒，可写小数，可中断）。

    取值规则：配置对象有 `browse_scroll_every()` 就用它（config.ActionsConfig 里已经夹过范围，
    最小 1 秒）；否则读 `browse_scroll_seconds` 兜底；写坏了（非数字 / <=0）→ 30 秒。
    （单测会喂 0.05 这种极小值 —— 假的 actions 对象提供 `browse_scroll_every()` 就直接生效。）
    """
    acts = getattr(cfg, "actions", cfg)
    fn = getattr(acts, "browse_scroll_every", None)
    if callable(fn):
        try:
            v = float(fn())
            if v == v and v > 0:
                return v
        except Exception:  # noqa: BLE001
            pass
    try:
        v = float(getattr(acts, "browse_scroll_seconds", DEFAULT_SCROLL_SECONDS) or DEFAULT_SCROLL_SECONDS)
    except (TypeError, ValueError):
        v = DEFAULT_SCROLL_SECONDS
    if v != v or v <= 0:
        return DEFAULT_SCROLL_SECONDS
    return max(0.05, v)


def _current_id(page) -> str:
    """当前播放的作品 id（读不到就空串）。"""
    try:
        info = feed.current_video(page) or {}
    except Exception:  # noqa: BLE001
        info = {}
    return str(info.get("aweme_id") or "")


def _profile_url(page) -> str:
    """当前页地址（去掉作品弹层参数；推进失败时回这里点下一张卡片）。"""
    try:
        u = str(getattr(page, "url", "") or "")
    except Exception:  # noqa: BLE001
        u = ""
    for sep in ("?modal_id=", "&modal_id="):
        if sep in u:
            u = u.split(sep)[0]
    return u


def _sleep(secs: float, humanizer, stop_token=None) -> None:
    """可中断的等待（切 0.25 秒一片，点「停止运行」立刻退出）。"""
    if secs <= 0:
        return
    from .interrupt import sleep_interruptible

    sleep_interruptible(secs, stop_token=stop_token)


def _click_profile_card(page, humanizer, logger, nth: int) -> bool:
    """★ v1.0.5：在作者主页列表里点**从上到下第 nth 张**作品卡片（纯"推进"操作）。

    只点"作品卡片"这一种东西（白名单放行）；点不开返回 False，调用方就地继续看。
    """
    idx = int(nth or 0)
    if idx <= 0:
        return False
    if not _guard_advance(f"作品卡片(第{idx}张)", logger):
        return False
    card_links = 'a[href*="/video/"], a[href*="/note/"]'
    for scope in ('[data-e2e="user-post-list"]', '[data-e2e="user-post"]', "main", "body"):
        try:
            base = page.locator(f"{scope} {card_links}")
            if int(base.count()) < idx:
                continue
            loc = base.nth(idx - 1)
        except Exception:  # noqa: BLE001
            continue
        try:
            if humanizer is not None:
                humanizer.click(page, loc, label=f"作品卡片(第{idx}张)")
            else:
                loc.click(timeout=4000)
        except RunAborted:
            raise
        except Exception as exc:  # noqa: BLE001
            try:
                logger.debug("只浏览：点第 %d 张作品卡片失败：%s", idx, exc)
            except Exception:  # noqa: BLE001
                pass
            continue
        try:
            humanizer.sleep(1.5, 2.5)
        except RunAborted:
            raise
        except Exception:  # noqa: BLE001
            pass
        return True
    return False


def _advance_in_player(page, humanizer, logger) -> str:
    """★ v1.0.5：在播放器里推进到"下一个作品"（**只有推进类操作**）。

    ① 先按 **ArrowDown**（抖音作品页/推荐流的"下一个"）；
    ② 没动就点「下一个作品」控件（`[data-e2e="video-switch-next-arrow"]`）。
    返回推进后的作品 id（空串 = 没推进成功）。
    """
    before = _current_id(page)
    if _guard_advance("ArrowDown", logger):
        try:
            page.keyboard.press("ArrowDown")
        except RunAborted:
            raise
        except Exception:  # noqa: BLE001
            pass
        try:
            humanizer.sleep(1.0, 1.8)
        except RunAborted:
            raise
        except Exception:  # noqa: BLE001
            pass
        now = _current_id(page)
        if now and now != before:
            return now
    if _guard_advance("下一个作品", logger):
        try:
            loc = page.locator('[data-e2e="video-switch-next-arrow"]').first
            if int(loc.count()) > 0:
                if humanizer is not None:
                    humanizer.click(page, loc, label="下一个作品")
                else:
                    loc.click(timeout=3000)
                try:
                    humanizer.sleep(1.2, 2.0)
                except RunAborted:
                    raise
                except Exception:  # noqa: BLE001
                    pass
                now = _current_id(page)
                if now and now != before:
                    return now
        except RunAborted:
            raise
        except Exception as exc:  # noqa: BLE001
            try:
                logger.debug("只浏览：点「下一个作品」控件失败：%s", exc)
            except Exception:  # noqa: BLE001
                pass
    return ""


def _advance_one(page, humanizer, logger, ids: list[str], idx: int, profile_url: str,
                 every: float) -> str:
    """★ v1.0.5：推进到"下一个作品"（播放器优先，失败就回作者主页点下一张卡片兜底）。

    返回新作品 id（空串 = 这次没推进成功，调用方就地继续看剩下的时间，**不做任何互动**）。
    """
    nxt = _advance_in_player(page, humanizer, logger)
    if nxt and (not ids or nxt in ids):
        logger.info("只浏览：%.0f 秒到，滑到下一个作品 %s", every, nxt)
        return nxt
    if nxt and ids and nxt not in ids:
        logger.info(
            "只浏览：播放器里推进到了 %s，但它**不是这个目标的作品**（本次目标共 %d 条）→ 回作者主页点下一张卡片",
            nxt, len(ids),
        )
    # 兜底：回作者主页 → 点第 idx+1 张卡片
    if profile_url:
        try:
            logger.info("只浏览：回作者主页点第 %d 张作品卡片（推进兜底）：%s", idx + 1, profile_url[:90])
            page.goto(profile_url, wait_until="domcontentloaded")
            try:
                humanizer.sleep(1.5, 2.5)
            except RunAborted:
                raise
            except Exception:  # noqa: BLE001
                pass
        except RunAborted:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.debug("只浏览：回作者主页失败：%s", exc)
            return ""
        if _click_profile_card(page, humanizer, logger, idx + 1):
            want = ids[idx] if idx < len(ids) else ""
            logger.info("只浏览：%.0f 秒到，滑到下一个作品 %s（回作者主页点第 %d 张卡片）",
                        every, want or "?", idx + 1)
            return want or "?"
    return ""


def _wait_only(deadline: float, humanizer, stop_token, logger, tag: str = "") -> None:
    """★ v1.0.5：什么都不做地等到 deadline（只浏览的"不互动"段落）。

    每 2.5~5 秒回来看一次：① 是否被停止（秒停）② 剩余时间；**不点、不按、不滚**。
    （这里本来就不碰页面，所以没有"求值刷屏"的风险；存活判定在 `_browse_works_only` 里。）
    """
    while True:
        if stop_token is not None:
            stop_token.check()
        left = deadline - time.time()
        if left <= 0:
            return
        if tag:
            try:
                logger.info("只浏览：%s（剩余 %.0f 秒，全程不互动）…", tag, left)
            except Exception:  # noqa: BLE001
                pass
            tag = ""
        _sleep(min(5.0, left), humanizer, stop_token)


def _browse_works_only(page, cfg, logger, humanizer, stop_token, deadline: float,
                       every: float, on_work: bool) -> int:
    """★ v1.0.5：「只浏览」本体 —— 从最上面开始，每 every 秒推进一个，全程不互动。

    返回"一共看了几个作品"。
    """
    ids: list[str] = []
    idx = 0                           # 当前看的是第几条（1 开始）
    seen = 0

    if on_work:
        # 已经在一条作品上（例如目标是"作品链接"）→ 就地开始，按同样节奏推进
        cur = _current_id(page)
        ids = [cur] if cur else []
        idx = 1
        seen = 1
        logger.info("只浏览：当前已经在这条作品上（%s），每 %.0f 秒推进到下一个作品，全程不互动",
                    cur or "?", every)
    else:
        try:
            works = feed.scan_profile_works(page) or []
        except Exception as exc:  # noqa: BLE001
            works = []
            logger.debug("只浏览：扫主页作品失败：%s", exc)
        ids = [str(w.get("aweme_id") or "") for w in works if w.get("aweme_id")]
        if not ids:
            logger.info("只浏览：这个页面上没扫到作品列表 → 就地按浏览时间待着（**全程不互动**）")
            _wait_only(deadline, humanizer, stop_token, logger, tag="在本页停留")
            return 0
        logger.info(
            "只浏览：从作者主页列表**最上面**那条开始（共扫到 %d 条），每 %.0f 秒推进到下一个作品，全程不互动",
            len(ids), every,
        )
        if not _click_profile_card(page, humanizer, logger, 1):
            logger.warning("只浏览：第 1 张作品卡片没点开（留在主页按浏览时间待着，**全程不互动**）")
            _wait_only(deadline, humanizer, stop_token, logger, tag="在作者主页停留")
            return 0
        idx = 1
        seen = 1

    profile_url = _profile_url(page)
    # ★ v1.0.11：长循环的存活判定（判定优先于求值；页面被关掉就干净停下，不再空转刷屏）
    from . import alive as _alive

    guard = _alive.Recovery(logger, mode_label="「只浏览」")
    t_start = deadline - max(0.0, every)
    while True:
        if stop_token is not None:
            stop_token.check()
        left = deadline - time.time()
        if left <= 0:
            break
        _ok, _why = _alive.ensure_alive(
            page, getattr(page, "context", None), None, logger=logger, recovery=guard,
            mode_label="「只浏览」", noun="个作品", processed=seen,
            minutes=max(0.0, (time.time() - t_start) / 60.0), where="_browse_works_only",
        )
        if not _ok:
            break
        cur_id = ids[idx - 1] if 0 < idx <= len(ids) else (_current_id(page) or "?")
        logger.info("只浏览：第 %d 个作品（%s）（已看 %.0f 秒 / 剩余 %.0f 秒）…",
                    idx, cur_id, min(every, max(0.0, left)), max(0.0, left))
        _sleep(min(every, left), humanizer, stop_token)
        if stop_token is not None:
            stop_token.check()
        if time.time() >= deadline:
            break
        nxt = _advance_one(page, humanizer, logger, ids, idx, profile_url, every)
        if not nxt:
            logger.info("只浏览：这一次没推进成功（就地看完剩下的时间，**不做任何互动**）")
            continue
        idx += 1
        seen += 1
    return seen


def _open_where(page, cfg, logger, humanizer):
    """按 cfg.target 打开要停留的页面。

    支持：
      search + 作品链接   → 直接停在这条作品上（等于完整观看）
      search + 抖音号/主页/短链 → 停在对方主页
      work                → 关注流里的**第一个作品**，点进去停在作品上
      profile             → 关注流第一个作者的**主页**
      feed                → 关注流（跟着刷，停在正在播的那条上）
      home                → 首页推荐流
    返回 (给日志用的一句话, 是不是停在作品页上)
    """
    source = (cfg.target.source or "feed").strip().lower()
    query = (cfg.target.query or "").strip()

    if source == "search" and query:
        kind, value = feed.parse_target_query(query)
        if kind == "link" and ("/video/" in value or "/note/" in value):
            # 给的是作品链接 → 就停在这条作品上看，别跳到作者主页去
            logger.info("直接打开这条作品：%s", value)
            page.goto(value, wait_until="domcontentloaded")
            humanizer.sleep(3.0, 4.5)
            return f"这条作品：{value}", True
        url, name = feed.open_target_profile(page, cfg, logger, humanizer, query)
        return (f"目标主页：{name or query}（{url}）", False) if url else ("", False)

    if source == "work":
        # 关注流 → 第一个作品 → 点进作品页慢慢看
        if not feed.open_following(page, cfg, logger, humanizer):
            return "", False
        info = feed.current_video(page) or {}
        aweme_id = str(info.get("aweme_id") or "")
        url = str(info.get("url") or "")
        if not url and aweme_id:
            url = f"https://www.douyin.com/video/{aweme_id}"
        if not url:
            logger.warning("在关注流里没读到第一个作品，就停在关注流上吧")
            return "关注流（跟着刷）", False
        logger.info("关注的第一个作品：%s，点进去看", aweme_id or url)
        page.goto(url, wait_until="domcontentloaded")
        humanizer.sleep(3.0, 4.5)
        return f"关注的第一个作品（{aweme_id or url}）", True

    if source == "profile":
        if not feed.open_following(page, cfg, logger, humanizer):
            return "", False
        info = feed.current_video(page) or {}
        author_url = info.get("author_url") or ""
        if author_url:
            page.goto(author_url, wait_until="domcontentloaded")
            humanizer.sleep(3.0, 4.5)
            return f"关注流第一个作者的主页：{info.get('author', '')}（{author_url}）", False
        return f"关注流：{info.get('author', '')}", False

    if source == "feed":
        if not feed.open_following(page, cfg, logger, humanizer):
            return "", False
        return "关注流（跟着刷）", False

    page.goto(S.HOME_URL, wait_until="domcontentloaded")
    humanizer.sleep(3.0, 4.5)
    return "首页推荐流", False


def browse(
    cfg,
    logger,
    humanizer=None,
    stop_token=None,
    seconds: int = 60,
    scroll: bool = True,
    finish: bool = True,
) -> int:
    """打开目标页面，**只浏览** seconds 秒（★ v1.0.5：从最上面开始，每 N 秒推进一个，不互动）。

    seconds = 浏览时长（沿用现有的"只浏览 / 停留时间"设置：控制台「只浏览」/预设 stay_seconds /
    智能体 browse 工具的 stay_seconds / `--stay`）。
    scroll / finish 保留只为兼容老调用方：
      · scroll  ：v1.0.5 起不再"随便乱滚页面"（只浏览 = 只推进作品，不互动）；
      · finish  ：v1.0.5 起**不再"先把这条看完"**，一律按 `browse_scroll_seconds` 推进。
    """
    from .humanize import Humanizer as _H

    from . import focus
    from . import tabswitch
    from .session_reuse import browser_session

    if humanizer is None:
        humanizer = _H(cfg.delays, logger, stop_token=stop_token)

    seconds = max(1, int(seconds or 60))
    every = _scroll_seconds(cfg)
    reset_ops()
    logger.info("=" * 60)
    logger.info(
        "浏览模式（只浏览）：从作者主页列表最上面开始，每 %.0f 秒推进到下一个作品，"
        "全程不互动；本次浏览 %d 秒", every, seconds,
    )
    if scroll or finish:
        logger.info("（v1.0.5 起：只浏览不再乱滚页面、也不再把单条视频「看完」——只按秒推进作品）")
    logger.info("=" * 60)

    # ★ v1.0.7：窗口复用的同一个入口 —— 同一个操作号后面还有目标时，
    #   这里会**复用已经开着的窗口**（不关窗→开窗），并在新标签里打开新目标的页面。
    with browser_session(cfg, logger, stop_token=stop_token) as (_sess, _reused):
        session = _sess
        switch_state = None
        if _reused:
            switch_state = tabswitch.begin_switch(
                session, logger, tabswitch.target_label(cfg), switching=True, humanizer=humanizer,
                start_url=cfg.login.url,
            )
        page = session.page
        # ★ v1.0.7（用户要求 B）：只浏览时窗口也**最小化**（平时不抢焦点）
        try:
            focus.minimize_window(session, cfg, logger, where="只浏览，平时不抢焦点")
        except Exception as exc:  # noqa: BLE001
            logger.debug("最小化窗口失败（忽略）：%s", exc)

        what, on_work = _open_where(page, cfg, logger, humanizer)
        if not what:
            # ★ v1.0.7：新目标的页面没打开 → 也把旧目标的标签收掉（窗口保留，绝不关窗）
            if switch_state is not None:
                try:
                    tabswitch.commit_switch(session, switch_state, logger, keep=[page], ready=False)
                except Exception as exc:  # noqa: BLE001
                    logger.debug("切换目标收尾失败（忽略）：%s", exc)
            logger.error("没能打开要停留的页面（目标对不对？）")
            return 2
        logger.info("已经到地方了：%s", what)
        # ★ v1.0.7：新页面已就绪（能干活）→ **现在才**关旧目标的标签
        if switch_state is not None:
            try:
                tabswitch.commit_switch(session, switch_state, logger, keep=[page], ready=True)
            except Exception as exc:  # noqa: BLE001
                logger.debug("切换目标收尾失败（忽略）：%s", exc)

        t0 = time.time()
        deadline = t0 + seconds
        seen = 0
        # ★ v1.0.11：卡死看门狗（P键/页面调用卡在已死连接上时把浏览器进程结束掉）
        from . import alive as _alive_mod

        watchdog = _alive_mod.LoopWatchdog(
            logger, interval=5.0, session_getter=lambda _s=session: _s
        )
        watchdog.start()
        try:
            seen = _browse_works_only(
                page, cfg, logger, humanizer, stop_token, deadline, every, on_work
            )
        except RunAborted:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning("只浏览过程中出错（不影响结束）：%s", exc)
        finally:
            watchdog.stop()
        logger.info("只浏览结束（共看 %d 个作品，用时 %.1f 分钟）", seen, (time.time() - t0) / 60.0)
    return 0


__all__ = ["browse", "RunAborted"]
