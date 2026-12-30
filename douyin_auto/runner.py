"""串起整个流程：登录 -> 关注 -> 找到作品 -> 检测 -> 补齐动作 -> 记录结果。"""

from __future__ import annotations

import logging
import re    # ★ v1.0.5：判断"当前是不是作者主页列表 / 是不是推荐版式"要用正则
import time  # 大厅闲逛的随机停留计时要用

import random
from dataclasses import dataclass, field
from typing import Iterator

from . import comments as comments_mod
from . import feed
from . import focus
from . import popups as popups_mod
from . import session_reuse
from . import stats as _stats
from . import tabswitch
from .config import pre_wait_text, prebrowse_text
from .control import RunAborted
from .errors import EnvironmentInterrupted, SearchUnavailable
from .feed import VideoTarget
from .humanize import Humanizer
from .interrupt import sleep_interruptible, wait_for_interruptible
from .login import ensure_logged_in
from .session_reuse import browser_session
from .state import StateStore
from .video import DONE, FAILED, SKIPPED_DONE, SKIPPED_UNKNOWN, ActionResult, VideoPage
from .video import RECOMMEND_MORE_OK_TEXT, mute_video, set_quality_sd
#: ★ v1.0.15：模块级引用（`run()` 里的局部变量 `video` 不冲突，因为这里用的是模块名 `video_mod`）
from . import video as video_mod
from . import selectors as S


def wait_for_page_ready(page, cfg, logger, humanizer, timeout: int = 12000) -> bool:
    """等「作品列表 / 播放器」就绪（★ v1.5.0：200 毫秒分片 + 每片检查停止令牌）。

    以前这类等待是 Playwright 的阻塞调用，一旦页面卡住，点「停止运行」也踢不出来；
    现在统一走 wait_for_interruptible：最长 0.2 秒就能响应停止（再由强制停止兜底）。
    返回 True = 等到作品了，False = 超时（不报错，交给后面的逻辑再试）。
    """
    stop_token = getattr(humanizer, "stop_token", None)
    ok = wait_for_interruptible(
        page,
        lambda: bool(feed.current_video(page)),
        timeout=timeout,
        stop_token=stop_token,
        label="作品列表/播放器",
    )
    if not ok:
        logger.debug("等作品列表超时（%d 毫秒），继续按原逻辑处理", timeout)
    return ok


@dataclass
class RunReport:
    targets: list[VideoTarget] = field(default_factory=list)
    results: dict[str, list[ActionResult]] = field(default_factory=dict)
    comment_texts: dict[str, str] = field(default_factory=dict)
    skipped: list[str] = field(default_factory=list)

    def add(self, aweme_id: str, result: ActionResult) -> None:
        self.results.setdefault(aweme_id, []).append(result)

    @property
    def failures(self) -> int:
        return sum(1 for rs in self.results.values() for r in rs if r.status == FAILED)

    def render(self) -> str:
        lines = ["", "=" * 64, "                  本 次 运 行 结 果", "=" * 64]
        if not self.results and not self.skipped:
            lines.append("没有执行任何动作。")
        for aweme_id, results in self.results.items():
            target = next((t for t in self.targets if t.aweme_id == aweme_id), None)
            if target:
                lines.append(f"作品   : [{target.aweme_id}] 作者：{target.author or '未知'}")
                if target.title:
                    lines.append(f"标题   : {target.title}")
                lines.append(f"链接   : {target.url}")
            else:
                lines.append(f"作品   : [{aweme_id}]")
            for r in results:
                lines.append("  " + r.line())
            lines.append("-" * 64)
        for s in self.skipped:
            lines.append("⏭️  " + s)
        lines.append("=" * 64)
        return "\n".join(lines)


def _comment_mode(cfg) -> str:
    """评论来源：ai / library / ai_category（兼容老的 ai_generate）。"""
    cm = getattr(cfg, "comments", cfg)
    fn = getattr(cm, "effective_source", None)
    if callable(fn):
        try:
            return fn()
        except Exception:  # noqa: BLE001
            pass
    return comments_mod.effective_source(cm)


# ============================================================
#  ★ v1.0.15（任务 C）：点赞/收藏受限（like_blocked）—— 检测 + 跳过
#   用户原话：「有的账号点赞超过上限会被抖音封禁；被封禁时希望操作账号库里那个账号
#   有个小的点赞收藏被封禁的标识。」
#   口径：
#     · 检测：点赞/收藏**连续失败**（≥2 次"点击后未变红/未变黄"）**或** 页面出现限制类文案
#       （操作频繁 / 请稍后再试 / 点赞失败 / 无法点赞 / 账号异常 / 被限制 …）→ 打标记；
#     · 行为：带标记的账号跑任务时**跳过点赞与收藏**（日志写明），**评论照常**；
#     · 某次点赞/收藏**成功** → **自动清除**该标记。
# ============================================================
#: 跳过点赞/收藏时的日志（用户点名要能看到）
LIKE_BLOCKED_SKIP_LOG = ("账号带「⚠ 点赞收藏受限」标记 → 本次**跳过%s**"
                         "（最近页面出现过「操作频繁/点赞失败」这类提示，或连续 2 次没变色）；**评论照常**")


def like_blocked(cfg) -> bool:
    """★ v1.0.15：这个账号本次是不是"点赞收藏受限"（带标记 → 跳过点赞与收藏）。

    取值顺序：① `cfg.like_blocked`（control 层按账号标记塞进来的，最准）；
             ② `cfg.browser.artifact_tag`（= 账号 id）→ 现读 `accounts/<id>/flags.json`。
    读不到一律当 **False**（宁可照旧跑，也不能因为读不到标记把点赞收藏全停了）。
    """
    try:
        flag = getattr(cfg, "like_blocked", None)
    except Exception:  # noqa: BLE001
        flag = None
    if flag is not None:
        return bool(flag)
    try:
        acct = str(getattr(getattr(cfg, "browser", None), "artifact_tag", "") or "").strip()
        if not acct:
            return False
        from .accounts_store import FLAG_LIKE_BLOCKED, AccountStore

        return bool(AccountStore(cfg).get_flag(acct, FLAG_LIKE_BLOCKED))
    except Exception:  # noqa: BLE001
        return False


#: `runner.like_blocked` 的自引用别名（函数体里判"这次要不要跳过点赞/收藏"用）
_like_blocked_cfg = like_blocked


def _mark_like_blocked(cfg, logger, reason: str = "") -> bool:
    """★ v1.0.15：给当前账号打「点赞收藏受限」标记（连续失败 / 命中限制文案时调）。"""
    try:
        acct = str(getattr(getattr(cfg, "browser", None), "artifact_tag", "") or "").strip()
        if not acct:
            return False
        from .accounts_store import FLAG_LIKE_BLOCKED, AccountStore

        store = AccountStore(cfg, logger)
        if store.get_flag(acct, FLAG_LIKE_BLOCKED):
            return False
        store.set_flag(acct, FLAG_LIKE_BLOCKED, reason or "点赞/收藏连续失败或页面出现限制提示")
    except Exception as exc:  # noqa: BLE001
        try:
            logger.debug("打「点赞收藏受限」标记失败（忽略）：%s", exc)
        except Exception:  # noqa: BLE001
            pass
        return False
    try:
        logger.error("=" * 62)
        logger.error("⚠ 已给账号标记「点赞收藏受限」：%s", reason or "点赞/收藏连续失败")
        logger.error("   以后用它跑任务会**跳过点赞与收藏**（评论照常）；"
                     "某次点赞/收藏成功会自动清除，也可以在控制台点「⚠ 清除点赞限制提醒」。")
        logger.error("=" * 62)
    except Exception:  # noqa: BLE001
        pass
    return True


def _clear_like_blocked(cfg, logger) -> bool:
    """★ v1.0.15：**某次点赞/收藏成功 → 自动清除**「点赞收藏受限」标记。"""
    try:
        acct = str(getattr(getattr(cfg, "browser", None), "artifact_tag", "") or "").strip()
        if not acct:
            return False
        from .accounts_store import FLAG_LIKE_BLOCKED, AccountStore

        store = AccountStore(cfg, logger)
        if not store.get_flag(acct, FLAG_LIKE_BLOCKED):
            return False
        store.clear_flag(acct, FLAG_LIKE_BLOCKED)
    except Exception as exc:  # noqa: BLE001
        try:
            logger.debug("清「点赞收藏受限」标记失败（忽略）：%s", exc)
        except Exception:  # noqa: BLE001
            pass
        return False
    try:
        logger.info("点赞/收藏成功一次 → 已自动清除账号的「⚠ 点赞收藏受限」标记")
    except Exception:  # noqa: BLE001
        pass
    return True


def _note_toggle_result(cfg, logger, res, kind: str = "") -> None:
    """★ v1.0.15：把一次点赞/收藏的结果记进"连续失败"计数，必要时打/清标记。

    · 成功 → 清零 + 自动清除标记；
    · 失败 → 计数 +1；达到 `video.LIKE_BLOCK_THRESHOLD`（默认 2）→ 打标记。
    """
    ok = bool(getattr(res, "ok", False))
    name = "点赞" if str(kind) == "like" else ("收藏" if str(kind) == "collect" else "点赞/收藏")
    if ok:
        video_mod.note_like_ok()
        _clear_like_blocked(cfg, logger)
        return
    status = str(getattr(res, "status", "") or "")
    if status not in (video_mod.FAILED, video_mod.SKIPPED_UNKNOWN):
        return
    n = video_mod.note_like_fail(str(getattr(res, "detail", "") or ""))
    try:
        logger.warning("⚠ %s失败（本账号连续第 %d 次）→ 达 %d 次就标记「点赞收藏受限」",
                       name, n, int(video_mod.LIKE_BLOCK_THRESHOLD))
    except Exception:  # noqa: BLE001
        pass
    if n >= int(video_mod.LIKE_BLOCK_THRESHOLD):
        detail = str(getattr(res, "detail", "") or "")
        _mark_like_blocked(cfg, logger,
                           f"{name}连续 {n} 次失败（点击后没变色）：{detail[:120]}")


def _pick_comment_text(cfg, logger, pool: list[str], store, target) -> tuple[str, str]:
    """按设置挑一条评论，返回 (内容, 实际来源)。

    三种模式（评论来源 → comments.source，共用 comments.pick_text，网页端也一样）：
        ai          智能体按作品内容现场写一条
        library     素材库随机一条
        ai_category 智能体先判断分类 → 从素材库该分类里随机一条
    内容为空时由调用方决定是否回退素材库（见 ai_fallback_library）。
    """
    cm = getattr(cfg, "comments", cfg)
    recent = store.recent_comments() if getattr(cm, "avoid_repeat", True) else []
    return comments_mod.pick_text(
        cfg,
        logger,
        title=target.title or "",
        author=target.author or "",
        recent=recent,
        library_pool=pool,
    )


def _iter_targets(page, cfg, logger, humanizer, video=None, session=None, url_opener=None,
                  entry_state=None) -> Iterator[VideoTarget]:
    """依次产出要处理的作品。

    新版关注流是全屏播放器：第一条就是「关注的第一个人的最新作品」，
    之后点右侧「下一个」箭头依次往下翻 —— 只要还是同一个作者的作品就继续。

    ★ v1.0（用户要求恢复"两种方式"）：
      · **勾了「推荐功能」** → url_opener 不为空：搜到目标用户后，
        用 `url_opener(主页链接)` **在新标签页里打开目标主页**
        （搜索结果页那个标签**保留** → 窗口里就是两个标签页），
        然后**在主页里点作品卡片**进作品页（`_click_work_card`，点不到退回 goto）；
      · **不勾选** → url_opener 为 None：与 v1.5.9 完全一样（当前标签页 goto，单页流程）。

    （v1.5.9 曾经把这条路删掉；v1.0 起恢复成 v1.5.8 的"第二套进入方式"。）
    """
    limit = max(1, int(cfg.actions.max_videos))
    source = (cfg.target.source or "feed").strip().lower()

    # 指定目标模式：按「抖音号 / 主页链接」搜到那个人，再取他主页的前 N 条作品
    if source == "search":
        query = (getattr(cfg.target, "query", "") or "").strip()
        logger.info("指定目标模式：%s", query or "（没填内容）")
        # ★ v1.5.3（用户要求）：**搜索这个目标抖音号的前一步**，先去抖音推荐页预热浏览一段
        #   随机时长（默认 8~20 秒，单位可在控制台选秒/分钟），浏览期间每
        #   recommend_scroll_seconds（默认 30 秒）向下滑动一条，不点赞不收藏不评论。
        #   没勾「搜索目标前先浏览推荐页」就直接跳过、照原样搜索。
        prebrowse_before_search(page, cfg, logger, humanizer, getattr(humanizer, "stop_token", None))

        # ★ v1.0：勾了「推荐功能」→ url_opener 不为空 → 目标主页在**新标签页**里打开
        #   （搜索结果页保留）；不勾选 → url_opener=None → 与 v1.5.9 完全一致的单页流程。
        # ★ v1.0.4（用户要求）：「搜索抖音号在综合里没有搜索到抖音号或弹出验证码」时，
        #   **用不勾选推荐的那一套处理方式** —— 所以这里**只有一份代码**：
        #   搜索 / 「综合↔用户」来回切换重试 / 验证码等待，全都在 feed.open_target_profile
        #   （与是否勾选推荐**完全无关**），不存在"勾选推荐就走另一个分支"。
        try:
            author_url, author_name = feed.open_target_profile(
                page, cfg, logger, humanizer, query, url_opener, state_out=entry_state
            )
        except Exception as exc:  # noqa: BLE001
            # ★ v1.0.15（任务 D①）：**外部关页 = 环境中断**（不是"没搜到用户"）——
            #   原样上抛给 `run()`，由它记 `环境中断（页面被外部关闭）` 并**不算该目标已完成**。
            if isinstance(exc, EnvironmentInterrupted):
                raise
            # 搜索这条路（502 / 验证码 / 页面异常）本来就有自己的重试与失败处理；
            # 勾了推荐时**再记一行降级日志**，然后照原样往下走（和普通流程一样）。
            if url_opener is not None:
                try:
                    logger.warning(RECOMMEND_DEGRADE_TEXT, f"搜索目标出错（按普通流程继续）：{exc}")
                except Exception:  # noqa: BLE001
                    pass
            raise
        if not author_url and entry_state is not None and entry_state.get("interrupted"):
            # ★ v1.0.15（任务 D①）：页面被外部关掉导致这一轮没拿到目标 →
            #   **绝不**退回"关注流里的作品"（那会把别人的作品当成目标做掉），
            #   也不返回任何 target（该目标**不算已完成**，下一轮/补做再试）。
            raise EnvironmentInterrupted(str(entry_state.get("interrupted") or ""), query=query)
        if not author_url and url_opener is not None:
            # ★ v1.0.4：勾选推荐时，搜索没拿到目标 → 与不勾选时**同一条路**（走下面的
            #   "改用关注流里的作品"），只是多记一行降级日志，方便用户在日志里看到原因。
            try:
                logger.warning(
                    RECOMMEND_DEGRADE_TEXT,
                    "搜索没搜到目标抖音号（综合/用户都试过）→ 与不勾选推荐时同一条处理（改用关注流）",
                )
            except Exception:  # noqa: BLE001
                pass
        if author_url:
            # ★ v1.0：勾了推荐功能时，**目标主页在新标签页里**（url_opener 已经把它认领成
            #   工作页 session.page）→ 取作品必须扫**那个新标签页**，不能扫搜索页；
            #   不勾选时 session.page 一直是原来这一页，行为与 v1.5.9 一模一样。
            scan_page = page
            if url_opener is not None and session is not None:
                try:
                    cur = session.page
                    if cur is not None and not cur.is_closed():
                        scan_page = cur
                except Exception as exc:  # noqa: BLE001
                    logger.debug("取新标签页失败（改用当前页扫作品）：%s", exc)
                    scan_page = page
            if scan_page is not page:
                logger.info("目标主页已在新标签页打开，在**那个标签页**里取作品（搜索结果页保留）")
            targets = feed.profile_targets(
                scan_page,
                cfg,
                logger,
                humanizer,
                limit,
                author_url=author_url,
                author_name=author_name,
                already_on_profile=True,
            )
            if targets:
                # ★ v1.0.5（①）：把"作者主页标签页 / 主页链接 / 本次几条"交给主循环 ——
                #   每个作品都要从**这一页**点第 i 张作品卡片进入（不再只有第 1 个作品走推荐版式）。
                if entry_state is not None:
                    entry_state["total"] = len(targets)
                    entry_state["profile_url"] = author_url or ""
                    entry_state["profile_page"] = scan_page
                for t in targets:
                    yield t
                return
        logger.warning("按抖音号/链接没拿到作品，改用关注流里的作品")

    # 个人主页模式：打开作者九宫格，取前 N 条作品（图文/视频都算）
    if source == "profile":
        targets = feed.profile_targets(page, cfg, logger, humanizer, limit)
        if targets:
            if entry_state is not None:
                entry_state["total"] = len(targets)
                entry_state["profile_url"] = str(getattr(targets[0], "author_url", "") or "")
                entry_state["profile_page"] = page
            for t in targets:
                yield t
            return
        logger.info("个人主页模式没拿到作品，改用关注流里的作品")

    target = feed.resolve_target(page, cfg, logger, humanizer)
    if target is None:
        return

    first_author = (target.author or "").strip()
    if limit > 1:
        logger.info("准备依次处理「%s」的前 %d 条作品", first_author or "该作者", limit)
    yield target

    for idx in range(limit - 1):
        # 评论面板会挡住右侧的「下一个」箭头，先关掉
        if video is not None:
            video.close_comment_panel()

        if not feed.go_next_video(page, humanizer, logger):
            logger.info("没有下一条作品了，本次共处理 %d 条", idx + 1)
            break

        nxt = feed.current_target(page, cfg)
        if nxt is None or nxt.aweme_id == target.aweme_id:
            logger.info("下一条作品没有变化，先停在这里（本次共处理 %d 条）", idx + 1)
            break

        if first_author and (nxt.author or "").strip() and (nxt.author or "").strip() != first_author:
            logger.info(
                "下一条作品已经换成别的作者了（%s → %s），本次只处理「%s」的作品，停在这里（已处理 %d 条）",
                first_author,
                nxt.author,
                first_author,
                idx + 1,
            )
            break

        target = nxt
        logger.info("第 %d 条目标作品：%s", idx + 2, target.describe())
        yield target


class AccountAborted(Exception):
    """这个账号要立刻停下（例如点赞已达上限），但不影响其它账号继续跑。"""


def _acct_key(cfg) -> str:
    """本次运行的操作号标识（control 会把账号 id 放进 browser.artifact_tag）。

    以前这里传的是空字符串，导致数据面板把所有账号的次数都记到同一个"人"头上。
    """
    try:
        return str(getattr(cfg.browser, "artifact_tag", "") or "")
    except Exception:  # noqa: BLE001
        return ""


def _my_name(video) -> str:
    """本次操作的**账号昵称**（写进账本的 account 字段 / 数据面板「操作号」那一列）。

    ★ v1.0.4：`recommend_before_actions` 会自己记一笔「推荐」账本，所以它也得知道昵称。
      优先读主循环放上去的 `video.my_name`（只读一次昵称，不额外跑 DOM），
      拿不到才退回 `video.my_nickname()`；再拿不到就写空串（**绝不抛异常、绝不影响流程**）。
    """
    nm = str(getattr(video, "my_name", "") or "").strip()
    if nm:
        return nm
    try:
        fn = getattr(video, "my_nickname", None)
        if callable(fn):
            return str(fn() or "").strip()
    except Exception:  # noqa: BLE001
        pass
    return ""


def _gap_plan(cfg) -> tuple[str, float, float]:
    """取本次间隔设置：(单位, 下限, 上限)。单位是 second 或 minute。"""
    acts = getattr(cfg, "actions", cfg)
    fn = getattr(acts, "gap_range", None)
    if callable(fn):
        try:
            return fn()
        except Exception:  # noqa: BLE001
            pass
    return "second", float(getattr(acts, "lobby_idle_min", 8) or 8), float(getattr(acts, "lobby_idle_max", 20) or 20)


def _fmt_gap(unit: str, val: float) -> str:
    """把时长写成日志里好读的样子：分钟模式写「X.X 分钟」，秒模式写「X 秒」。"""
    if unit == "minute":
        return f"{val:.1f} 分钟"
    return f"{val:.0f} 秒"


def _wait_gap(secs: float, unit: str, logger, humanizer, stop_token=None, wheel=(60, 220), page=None) -> None:
    """按秒数等待一段"间隔"（期间轻轻滚动页面）。

    ★ 分钟级等待也必须能秒停：长等待切成 2~3 秒一轮，
      每轮都 check() 一次停止令牌（humanizer.sleep 内部还会每 0.2 秒 check 一次），
      所以点「停止运行」是立刻中断，不会干等几分钟。
    """
    if secs <= 0:
        return
    end = time.time() + secs
    long_wait = secs > 30
    while True:
        if stop_token is not None:
            stop_token.check()
        left = end - time.time()
        if left <= 0:
            return
        if long_wait and _debug_on(logger):
            logger.debug("间隔还剩 %s…", _fmt_gap(unit, left / 60.0 if unit == "minute" else left))
        if page is not None:
            try:
                page.mouse.wheel(0, random.randint(int(wheel[0]), int(wheel[1])))
            except Exception:  # noqa: BLE001
                pass
        # 分钟级（>30 秒）每 2~3 秒回来一次；短等待按原来的节奏
        humanizer.sleep(2.0, 3.0) if long_wait else humanizer.sleep(1.0, 2.4)


def _debug_on(logger) -> bool:
    """日志级别够低才打"还剩多久"，避免刷屏。"""
    try:
        return logger.isEnabledFor(logging.DEBUG)
    except Exception:  # noqa: BLE001
        return False


def _video_dwell(page, cfg, logger, humanizer, stop_token=None) -> None:
    """发布评论/做完动作后：**留在当前这条视频上继续看一会儿**（随机）再走。

    时长按 config.yaml 的 actions.gap_unit / gap_min / gap_max：
        gap_unit=second → gap_min~gap_max 秒（默认 8~20 秒，沿用老设置）
        gap_unit=minute → gap_min~gap_max 分钟（例如 2~5 分钟）
    只轻轻滚动 + 停留，不点赞不收藏不评论；每次时长都重新随机。
    """
    unit, lo, hi = _gap_plan(cfg)
    secs = random.uniform(lo, hi) * (60.0 if unit == "minute" else 1.0)
    logger.info(
        "留在本条作品上继续浏览（随机等待 %s，只滑动不互动）…",
        _fmt_gap(unit, secs / 60.0 if unit == "minute" else secs),
    )
    # ★ v1.5.3：停留期间再确保一次静音（默认静音播放）
    try:
        if bool(getattr(acts_of(cfg), "mute_by_default", True)):
            mute_video(page, logger)
    except Exception:  # noqa: BLE001
        pass
    _wait_gap(secs, unit, logger, humanizer, stop_token, wheel=(60, 220), page=page)
    logger.info("这条作品浏览结束，继续下一步")


def _sleep_or_wait(secs: float, logger, humanizer, stop_token=None) -> None:
    """睡 secs 秒但**随时可中断**（★ v1.5.1）。

    推荐页浏览的"每 30 秒滑一次"就是靠它实现的：直接复用 v1.5.0 的
    interrupt.sleep_interruptible（0.25 秒一片，每片 check 一次停止令牌），
    所以点「停止运行」最多 0.25 秒就中断，不会干等 30 秒（更不会干等几十分钟）。
    """
    if secs <= 0:
        return
    sleep_interruptible(secs, stop_token=stop_token)


# ============================================================
#  ★ v1.5.2：点赞 / 收藏 / 评论**各自的前置观看时长**
# ============================================================
def _pre_wait_plan(cfg, kind: str, enabled: bool | None = None) -> dict:
    """取某个动作的「观看计划」（★ v1.5.2）。

    cfg 可以是完整 Config，也可以是 ActionsConfig（monitor / 单测里方便）。
    返回 dict：unit / min / max / min_seconds / max_seconds / enabled / label …
    （真正的夹取与换算都在 config.ActionsConfig.pre_wait_plan 里，这里只做兼容取值）
    """
    acts = getattr(cfg, "actions", cfg)
    fn = getattr(acts, "pre_wait_plan", None)
    if callable(fn):
        return fn(kind, enabled)
    # 老配置对象（没有这个方法）→ 按默认 8~20 秒兜底
    unit = str(getattr(acts, "pre_wait_unit", "second") or "second").lower()
    unit = "minute" if unit in ("minute", "min", "m", "分钟", "分") else "second"
    lo, hi = (1.0, 2.0) if unit == "minute" else (8.0, 20.0)
    if enabled is None:
        enabled = bool(getattr(acts, str(kind or "").lower(), False))
    return {
        "kind": str(kind or "").lower(),
        "label": {"like": "点赞", "collect": "收藏", "comment": "评论"}.get(str(kind or "").lower(), "动作"),
        "unit": unit,
        "min": lo,
        "max": hi,
        "min_seconds": lo * 60.0 if unit == "minute" else lo,
        "max_seconds": hi * 60.0 if unit == "minute" else hi,
        "enabled": bool(enabled),
    }


def _pre_wait_watch(
    cfg, kind: str, logger, humanizer, stop_token=None, enabled: bool | None = None
) -> float:
    """做某个动作之前，**先观看随机时长**（8~20 秒可配，★ v1.5.2）。

    用户要求："点击视频后观看 8-20 秒随机再点赞，点赞后再观看 8-20 秒再收藏，
    收藏后再观看 8-20 秒再评论"，而且这 8~20 秒要能在控制台按秒/分钟设置。

    返回真正等待的秒数（动作没启用 / 这套关掉了 → 返回 0.0，调用方走老的 fallback）。
    等待全程走 interrupt.sleep_interruptible（0.25 秒一片 check 一次停止令牌），
    点「停止运行」立刻中断。
    """
    plan = _pre_wait_plan(cfg, kind, enabled)
    if not plan.get("enabled"):
        return 0.0
    lo_s = float(plan.get("min_seconds") or 0.0)
    hi_s = float(plan.get("max_seconds") or 0.0)
    if hi_s <= 0:
        return 0.0
    secs = random.uniform(lo_s, hi_s)
    if logger is not None:
        logger.info(
            "%s",
            pre_wait_text(kind, secs, plan.get("unit", "second"), plan.get("min", lo_s), plan.get("max", hi_s)),
        )
        if _debug_on(logger):
            logger.debug(
                "（%s前置观看：设置 %s~%s %s｜本次 %.2f 秒｜可随时停止）",
                plan.get("label") or kind,
                f"{float(plan.get('min') or 0):g}",
                f"{float(plan.get('max') or 0):g}",
                "分钟" if plan.get("unit") == "minute" else "秒",
                secs,
            )
    sleep_interruptible(secs, stop_token=stop_token)
    return secs


def _pre_action_wait(
    cfg, kind: str, page, logger, humanizer, stop_token=None, enabled: bool | None = None
) -> bool:
    """动作之前的观看等待：True = 已按「前置观看时长」等过；False = 没等。

    返回 False 时由调用方走老逻辑（进作品先看一会儿 / 两个动作之间停一下），
    这样 pre_wait_enabled=false 的老行为完全不受影响。
    """
    try:
        return _pre_wait_watch(cfg, kind, logger, humanizer, stop_token, enabled) > 0
    except RunAborted:
        raise
    except Exception as exc:  # noqa: BLE001 - 观看等待出错也别把主流程搞挂
        logger.debug("「%s」前置观看出错（改用老间隔）：%s", kind, exc)
        return False


def acts_of(cfg):
    """取 cfg.actions（cfg 本身就是 actions 时也能用）——给下面几处小工具函数复用。"""
    return getattr(cfg, "actions", cfg)


def _recommend_scroll_seconds(cfg) -> float:
    """回大厅「推荐」页浏览时，每多少秒向下滑动一次（★ v1.5.1，默认 30）。"""
    acts = getattr(cfg, "actions", cfg)
    fn = getattr(acts, "recommend_scroll_every", None)
    if callable(fn):
        try:
            return float(fn())
        except Exception:  # noqa: BLE001
            pass
    try:
        v = float(getattr(acts, "recommend_scroll_seconds", 30) or 30)
    except (TypeError, ValueError):
        v = 30.0
    return v if v >= 5.0 else 30.0


def dismiss_popups(page, cfg, logger, stop_token=None, humanizer=None) -> int:
    """关掉抖音弹出的提示框/浮层（★ v1.5.2，用户："点击一下我知道了就行"）。

    统一入口：内部就是 popups.dismiss_popups（JS 扫描 + 白名单决策 + 位置日志 +
    debug/popup-<时间>.png 截图），整段最多 2 秒、找不到弹窗完全静默。

    这里再包一层 try：**任何意外都不许影响主流程**（只有「停止运行」照原样抛出去）。
    """
    try:
        return popups_mod.dismiss_popups(
            page,
            logger,
            stop_token=stop_token,
            humanizer=humanizer,
            screenshot_dir=getattr(cfg, "debug_dir", None),
            tag=str(getattr(getattr(cfg, "browser", None), "artifact_tag", "") or ""),
        )
    except RunAborted:
        raise
    except Exception as exc:  # noqa: BLE001 - 关弹窗失败绝不能拖垮主流程
        try:
            logger.debug("关弹窗时出错（忽略）：%s", exc)
        except Exception:  # noqa: BLE001
            pass
        return 0


def open_lobby_recommend(page, cfg, logger, humanizer) -> bool:
    """回大厅并**点到左侧的「推荐」**（★ v1.5.1）。

    用户要求：回大厅浏览 = 点大厅左边的「推荐」，然后对**推荐页**的作品上下滑动。
    现在优先真点一下左侧导航里的「推荐」；点不到（页面结构变了/还没加载完）
    就退回 goto 带 recommend 参数的首页地址，保证流程不断。
    返回 True = 已经处在推荐页。
    """
    try:
        if "douyin.com" not in (page.url or ""):
            page.goto("https://www.douyin.com/?recommend=1", wait_until="domcontentloaded")
            humanizer.sleep(1.5, 2.5)
    except Exception as exc:  # noqa: BLE001
        logger.debug("打开抖音首页失败（继续尝试点「推荐」）：%s", exc)

    # 左侧导航就是两个字「推荐」，link / tab / 纯文本三种都试一遍
    tries = (
        ("link", lambda: page.get_by_role("link", name="推荐", exact=True).first),
        ("tab", lambda: page.get_by_role("tab", name="推荐", exact=True).first),
        ("text", lambda: page.get_by_text("推荐", exact=True).first),
    )
    for how, getter in tries:
        try:
            loc = getter()
            if loc.count() <= 0:
                continue
            loc.click(timeout=3000)
            humanizer.sleep(1.2, 2.2)
            logger.info("已点击大厅左侧「推荐」按钮（用 %s 命中）→ 现在浏览的是**推荐页**：%s",
                        how, (page.url or "")[:80])
            # ★ v1.5.2：点完「推荐」抖音常弹一个提示层，先自动关掉再往下走
            dismiss_popups(page, cfg, logger, getattr(humanizer, "stop_token", None), humanizer)
            return True
        except Exception as exc:  # noqa: BLE001
            logger.debug("点「推荐」的 %s 方式没成功（继续下一种）：%s", how, exc)

    try:
        page.goto("https://www.douyin.com/?recommend=1", wait_until="domcontentloaded")
        humanizer.sleep(1.5, 2.5)
        logger.info("左侧「推荐」没点到，已直接打开推荐页地址：%s", (page.url or "")[:80])
        dismiss_popups(page, cfg, logger, getattr(humanizer, "stop_token", None), humanizer)
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning("打开推荐页失败（本次只在本页停留）：%s", exc)
        return False


def _wait_recommend(page, cfg, logger, humanizer, secs: float, stop_token=None) -> int:
    """在推荐页浏览 secs 秒：**每 recommend_scroll_seconds 秒向下滑动一次**，不做任何互动。

    ★ v1.5.1 用户要求：浏览大厅推荐页时按 30 秒滑动一次（可配置），
      对这些推荐里的作品不点赞/不收藏/不评论；整段等待沿用
      sleep_interruptible / stop_token，点「停止运行」能秒停。

    ★ v1.0.15：返回值 = **实际向下滑动的次数**（调用方要把它写进日志/单测要断言它）。
    """
    every = _recommend_scroll_seconds(cfg)
    end = time.time() + max(0.0, secs)
    logger.info("推荐页浏览：每 %.0f 秒向下滑动一次（只滑动，不点赞不收藏不评论）…", every)
    round_no = 0
    # ★ v1.5.2：进推荐页先关一次弹窗（用户说点「推荐」会弹提示层）
    dismiss_popups(page, cfg, logger, stop_token, humanizer)
    while True:
        if stop_token is not None:
            stop_token.check()
        left = end - time.time()
        if left <= 0:
            break
        # 一个滑动周期最多睡 every 秒（humanizer.sleep 内部每 0.2 秒 check 一次停止令牌）
        _sleep_or_wait(min(every, left), logger, humanizer, stop_token)
        if stop_token is not None:
            stop_token.check()
        if time.time() >= end:
            break
        round_no += 1
        try:
            page.mouse.wheel(0, random.randint(420, 1100))
        except Exception:  # noqa: BLE001
            pass
        try:
            page.keyboard.press("PageDown")
        except Exception:  # noqa: BLE001
            pass
        logger.info("推荐页：第 %d 次向下滑动（按 %.0f 秒滑动一次）", round_no, every)
        # ★ v1.0：推荐页也顺手把清晰度切到「标清 540P → 高清 720P」
        #   （整段 ≤3 秒、找不到菜单只记一次日志，绝不中断浏览）
        try:
            if bool(getattr(acts_of(cfg), "quality_sd", True)):
                set_quality_sd(page, logger)
        except Exception:  # noqa: BLE001
            pass
        # ★ v1.5.3：推荐页每次都确保静音（换了下一条视频，音量可能被浏览器恢复）
        try:
            if bool(getattr(acts_of(cfg), "mute_by_default", True)):
                mute_video(page, logger)
        except Exception:  # noqa: BLE001
            pass
        # ★ v1.5.2：浏览过程中抖音也会插提示层 → 每次都顺手关一下（没有就静默返回）
        dismiss_popups(page, cfg, logger, stop_token, humanizer)
    logger.info("推荐页浏览结束（共向下滑动 %d 次）", round_no)
    return round_no


def between_works_browse(page, cfg, logger, humanizer, stop_token=None, *,
                         work_idx: int = 0, work_total: int = 0,
                         next_hint: str = "进入下一个作品") -> int:
    """★ v1.0.13 / ★ v1.0.14：**每个作品之间回推荐页浏览**（用户点名的两条日志）。

    用户原话（v1.0.13）：「对目标账号**第一个作品**一切正常，但第一个作品做完后**没有返回
    大厅的推荐页面按设置时间浏览视频**，就直接做第二个了；请优化。」

    做法（和 `_lobby_wander` 逐字一致，只是多打了"作品 i/N"这一对日志）：
      ① `open_lobby_recommend()` —— 回大厅并点左侧的「推荐」（点不到就 goto 推荐页地址）；
      ② `_wait_recommend(secs)` —— 按 `actions.recommend_browse_min/max` 的时长浏览，
         每 `recommend_scroll_seconds`（默认 30）秒向下滑一个，**不互动**、可中断；
      ③ 用户点名的两条日志成对出现（真机日志里能直接核对）：
         `【作品 i/N】完成 → 回推荐页浏览 X 分钟（每 30 秒滑一个）…`
         `推荐页浏览结束（滑了 N 次）→ 进入下一个作品`

    返回实际下滑次数。任何异常都由**调用方**处理（这里不吞，方便日志定位）。
    """
    acts = acts_of(cfg)
    # 浏览时长 = 控制台那个「间隔」设置（gap_unit / gap_min / gap_max，分钟或秒）——
    # ★ 与 `_gap_plan` 同一份口径（用户要求"按设置时间浏览"）；lo == hi 时就是那个固定值。
    unit, lo, hi = _gap_plan(cfg)
    secs = random.uniform(lo, hi) * (60.0 if unit == "minute" else 1.0)
    every = _recommend_scroll_seconds(cfg)
    head = f"【作品 {work_idx}/{work_total}】" if work_idx and work_total else ""
    _ = acts  # 保留引用（老脚本会读；时长这里按"间隔"设置算，不看它）
    logger.info("%s完成 → 回推荐页浏览 %.0f 分钟（每 %.0f 秒滑一个）…",
                head, secs / 60.0, every)
    try:
        open_lobby_recommend(page, cfg, logger, humanizer)
    except RunAborted:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.debug("回大厅点「推荐」失败（继续浏览）：%s", exc)
    n = 0
    try:
        n = int(_wait_recommend(page, cfg, logger, humanizer, secs, stop_token) or 0)
    except RunAborted:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.debug("推荐页浏览出错（继续下一个作品）：%s", exc)
    logger.info("推荐页浏览结束（滑了 %d 次）→ %s", n, str(next_hint or "进入下一个作品"))
    return n


def _lobby_wander(page, cfg, logger, humanizer, stop_token=None) -> None:
    """回抖音大厅「推荐」页闲逛一会儿：**只滑动、不点赞不收藏不评论**（★ v1.5.1）。

    用户要求（原来是"在精选页上下滑动"，现在改成）：
      · 先点大厅左边的「推荐」（找不到就 goto https://www.douyin.com/?recommend=1）；
      · 然后**按 recommend_scroll_seconds（默认 30 秒）向下滑动一次**；
      · 对这些推荐里的作品不点赞不收藏不评论；
      · 时间到了继续对剩下的视频或者工作进行。
    时长取 actions.gap_unit / gap_min / gap_max（秒或分钟），每个操作号每做完一个目标号做一次。
    """
    unit, lo, hi = _gap_plan(cfg)
    secs = random.uniform(lo, hi) * (60.0 if unit == "minute" else 1.0)
    logger.info(
        "回大厅浏览**推荐页**（随机等待 %s，每 %.0f 秒滑动一次，不点赞不收藏不评论）…",
        _fmt_gap(unit, secs / 60.0 if unit == "minute" else secs),
        _recommend_scroll_seconds(cfg),
    )
    open_lobby_recommend(page, cfg, logger, humanizer)
    _wait_recommend(page, cfg, logger, humanizer, secs, stop_token)
    logger.info("大厅推荐页浏览结束，继续下一个目标")


def _prebrowse_plan(cfg) -> tuple[bool, str, float, float]:
    """搜索前预热浏览的 (要不要做, 单位, 下限秒, 上限秒)（★ v1.5.3）。"""
    acts = getattr(cfg, "actions", cfg)
    enabled = bool(getattr(acts, "prebrowse_enabled", True))
    unit = "second"
    lo, hi = 8.0, 20.0
    fn = getattr(acts, "prebrowse_seconds", None)
    if callable(fn):
        try:
            lo, hi = fn()
        except Exception:  # noqa: BLE001
            lo, hi = 8.0, 20.0
    fn2 = getattr(acts, "prebrowse_unit_name", None)
    if callable(fn2):
        try:
            unit = str(fn2())
        except Exception:  # noqa: BLE001
            unit = "second"
    try:
        lo, hi = float(lo), float(hi)
    except (TypeError, ValueError):
        lo, hi = 8.0, 20.0
    if hi < lo:
        lo, hi = hi, lo
    return enabled, unit, lo, hi


def prebrowse_before_search(page, cfg, logger, humanizer, stop_token=None) -> float:
    """★ v1.5.3：**搜索目标账号之前**先去抖音推荐页预热浏览 random(lo,hi) 秒。

    用户要求：对某个目标账号做点赞/收藏/评论时，在搜索该目标抖音号的前一步，
    先按控制台设置的时间在抖音推荐页浏览（**每 30 秒滑动一条视频**），时间到了再去搜目标。
    默认勾选；取消勾选 = 跳过预热、直接搜索。

    复用现有能力：open_lobby_recommend()（点大厅左侧「推荐」）+ _wait_recommend()
    （只滑动、不互动、可中断）。返回实际浏览的秒数（0 = 没预热）。
    整段**绝不会**拖垮主流程：除了「停止运行」以外，任何异常都只记一行日志。
    """
    acts = getattr(cfg, "actions", cfg)
    enabled, unit, lo, hi = _prebrowse_plan(cfg)
    if not enabled:
        logger.info("「搜索目标前先浏览推荐页」没勾选 → 跳过预热，直接去搜索目标账号")
        return 0.0
    secs = random.uniform(lo, hi) if hi > lo else lo
    every = _recommend_scroll_seconds(cfg)
    try:
        logger.info(prebrowse_text(secs, unit, every))
    except Exception:  # noqa: BLE001
        logger.info("搜索目标前先浏览推荐页 %.1f 秒（每 %.0f 秒滑动一条，不点赞不收藏不评论）…", secs, every)
    try:
        # 推荐页也要「标清 + 静音」（v1.5.3 第 3、4 项），失败只记日志不中断
        if bool(getattr(acts, "quality_sd", True)):
            set_quality_sd(page, logger)
        if bool(getattr(acts, "mute_by_default", True)):
            mute_video(page, logger)
    except RunAborted:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.debug("预热前切清晰度/静音出错（忽略）：%s", exc)
    open_lobby_recommend(page, cfg, logger, humanizer)
    _wait_recommend(page, cfg, logger, humanizer, secs, stop_token)
    logger.info("推荐页预热结束，现在去搜索目标账号（预热 %.1f 秒）", secs)
    return secs


def _count_tabs(session) -> int:
    """当前窗口里有几个标签页（日志里报"当前共 2 个标签页"用）。"""
    try:
        return len([p for p in session.context.pages if not p.is_closed()])
    except Exception:  # noqa: BLE001
        return 0


#: ★ v1.5.8 遗留 / ★ v1.0 起**又被用到了**：点作品卡片失败时那句日志。
#: （v1.5.9 曾经把这条路摘掉；★ v1.0 应要求**恢复**"勾选推荐功能时的第二套进入方式"，
#:   所以 `_click_work_card()` 重新由主循环调用。）
CARD_CLICK_SKIP_TEXT = "没能点到作品卡片（改用链接直接打开，不影响后续动作）"


def _open_profile_tab(session, page, url: str, logger, humanizer):
    """★ v1.0.31：**在"当前工作标签"里打开目标主页**（不再新开标签、不再 window.open）。

    ★ 为什么改（本轮·A，P0）：上一轮真机实测 **204 次采样里 127 次前台是我们的窗口**。
      父代理定位到根因①：Chrome 上"后台新标签"这条路走不通 ——
      `Target.createTarget(background=true)` 建出的 target 不会出现在 `context.pages`，
      于是退回前台 `context.new_page()` → 前台被抢。而用户口径是
      「**除了验证码 / 点任务栏 / Ctrl+Alt+D / 扫码登录，窗口绝不出现**」，
      **"绝不显示"优先于"窗口找得到"** → 宁可复用同一个标签，也绝不新开标签。
    所以本函数现在做的事：`focus.navigate_same_tab()`（同一个标签 goto）+ 日志
    `单标签导航：在当前标签打开 <url>（不新建标签）`。

    返回这个 page（= 当前工作标签）；任何失败都只记日志、返回 None（**绝不中断任务**）。
    """
    tgt = page if page is not None else getattr(session, "page", None)
    if tgt is None:
        try:
            tgt = session.page
        except Exception:  # noqa: BLE001
            tgt = None
    if tgt is None:
        logger.debug("进目标主页：连当前标签都拿不到（不新建标签）→ 交给调用方降级")
        return None
    try:
        ok = focus.navigate_same_tab(tgt, url, logger, reason="进目标主页", session=session)
    except Exception as exc:  # noqa: BLE001 - 导航失败绝不能中断任务
        logger.debug("单标签导航进目标主页出错（继续用当前页）：%s", exc)
        ok = False
    try:
        humanizer.sleep(2.5, 4.0)
    except RunAborted:
        raise
    except Exception:  # noqa: BLE001
        pass
    try:
        session.page = tgt              # 认领成工作页：后面在主页里点作品卡片
    except Exception:  # noqa: BLE001
        pass
    if ok:
        logger.info("目标主页已在当前标签打开：%s（当前共 %d 个标签页）", url, _count_tabs(session))
    else:
        logger.debug("目标主页没导航成功（当前共 %d 个标签页，继续用这一页）", _count_tabs(session))
    return tgt


def _prepare_recommend_entry(cfg, session, page, logger, humanizer) -> dict:
    """★ v1.0：勾了「推荐功能」时，决定**这次要不要走"第二套进入方式"**。

    用户原话：「还是用之前那样的**两种方式**，勾选推荐用第二套那样进入作品的方式，
    那里可以按 P 来进行推荐并且也有**三点**的选项有推荐，不过先按 P……」

      · **不勾选** → 返回 {'rec_on': False}，这里**一个动作都不做**
        （不开新标签页、不按键、不记日志）—— 与 v1.5.9 的单页流程**完全一致**；
      · **勾选 + 作品来源 = 指定目标（search）** → `card=True`：
        进目标主页时**新开一个标签页**（搜索结果页那个标签**保留** → 两个标签页），
        然后**在主页里点作品卡片**进作品页（点不到退回作品链接直接打开，不报错不卡）。
        —— 新标签页由 `_open_profile_tab()` 在"真的要点进主页"那一刻开（url_opener），
           这样**不会**多开一个用不上的空白标签页；
      · **勾选 + 其它来源（关注流 / 个人主页）** → `card=False`（没有"目标主页"这一步），
        但 `rec_on=True`：评论后照样**先按 P，不行再点 ⋯ 菜单**。

    返回 dict：{rec_on, card, new_page, tab_ok}
    （new_page / tab_ok 是给主循环判断"要不要留着两个标签页 + 收尾清理"用的，
      这里恒为 None / False，真正的标签页在 url_opener 里开出来。）
    """
    st = {"rec_on": False, "card": False, "new_page": None, "tab_ok": False}
    try:
        st["rec_on"] = bool(recommend_on(cfg))
    except Exception:  # noqa: BLE001
        return st
    if not st["rec_on"]:
        return st                      # ★ 不勾选 = 什么都不做
    # ★ 只有"指定目标（搜索抖音号 / 主页链接）"这一路才需要第二套进入方式：
    #   要先用新标签页打开**目标主页**，再在主页里点作品卡片。
    #   关注流 / 个人主页来源没有"目标主页"这一步 → 不开新标签页，只保留"先按 P"那部分。
    try:
        source = str(getattr(cfg.target, "source", "") or "").strip().lower()
    except Exception:  # noqa: BLE001
        source = ""
    if source != "search":
        try:
            logger.debug("作品来源是「%s」（不是指定目标）→ 不开目标主页新标签页，只做按 P 推荐", source or "?")
        except Exception:  # noqa: BLE001
            pass
        return st
    st["card"] = True
    return st


# ============================================================
#  ★ v1.0.5：①「每个作品都用推荐的进入方式进入」
# ============================================================
#: ★ v1.0.5：每次"从作者主页点开作品卡片"都打这一行（用户点名的逐字格式）
CARD_ENTRY_LOG = "【作品 %d/%d】从作者主页点开作品卡片：%s"
#: ★ v1.0.5：进到"推荐版式"之后的确认日志（用户点名的逐字格式）
RECOMMEND_LAYOUT_LOG = "推荐版式已进入：%s（%s）"
#: ★ v1.0.5：作者主页那个标签页被复用的日志（用户点名的逐字格式）
PROFILE_TAB_REUSED_LOG = "作者主页标签页已复用（第 %d 次进入）"
#: ★ v1.0.5：主页标签被关掉/跳走 → 重新打开作者主页 URL 的日志
PROFILE_TAB_REOPEN_LOG = "作者主页标签页已关闭/跳走（当前 %s）→ 重新打开作者主页 URL：%s"


def _recommend_layout_kind(url: str) -> str:
    """★ v1.0.5：当前地址是不是"能按 P 推荐"的那种**推荐版式**？返回命中的标志串。

    推荐版式 = 作品弹层（`?modal_id=<id>`）或独立作品页（`/video/<id>`、`/note/<id>`）；
    都不是（比如停在作者主页列表、推荐页、搜索结果页）→ 返回空串。
    纯函数，单测直接喂假 URL。
    """
    u = str(url or "")
    if "modal_id=" in u:
        return "modal_id"
    if re.search(r"/video/\d{6,}", u):
        return "/video"
    if re.search(r"/note/\d{6,}", u):
        return "/note"
    return ""


def _log_recommend_layout(page, logger) -> str:
    """★ v1.0.5：点开作品卡片之后确认"推荐版式已进入：<url>（modal_id 或 /video|/note）"。

    命中 → 记一行 info（用户点名的格式）；没命中 → 记一行降级日志
    （`勾选推荐时遇到异常 → 回退到普通流程处理：…`），**绝不中断任务**。
    返回命中的标志串（空串 = 不是推荐版式）。
    """
    try:
        u = str(getattr(page, "url", "") or "")
    except Exception:  # noqa: BLE001
        u = ""
    kind = _recommend_layout_kind(u)
    try:
        if kind:
            logger.info(RECOMMEND_LAYOUT_LOG, u[:110], kind)
        else:
            logger.warning(RECOMMEND_DEGRADE_TEXT, f"点开的作品页不是推荐版式（当前地址 {u[:90]}）")
    except Exception:  # noqa: BLE001
        pass
    return kind


def _profile_list_url_ok(current: str, profile_url: str) -> bool:
    """★ v1.0.5：主页标签页现在是不是"停在作者主页的作品列表上"（能不能直接点卡片）。

      · 空地址 / 带 `modal_id=` / 地址里有 `/video|/note/<id>` 的作品页 → False
        （作品还开着弹层呢，得先回列表才点得到下一张卡片）；
      · 给了 profile_url 时，地址里必须还是这个主页（被跳到别处 → False）；
      · 其它情况 → True（就当它还在列表上，点不到卡片会走 goto 兜底，不报错）。
    """
    cur = str(current or "").strip()
    if not cur:
        return False
    if "modal_id=" in cur:
        return False
    if re.search(r"/(video|note)/\d{6,}", cur):
        return False
    base = str(profile_url or "").split("?")[0].rstrip("/")
    if base and base not in cur:
        return False
    return True


def _page_alive(page) -> bool:
    """页面还在（没被关掉）→ True。任何异常都当"没了"。"""
    try:
        return page is not None and not page.is_closed()
    except Exception:  # noqa: BLE001
        return False


def _ensure_profile_tab(session, state, logger, humanizer, nth: int, fallback_page=None):
    """★ v1.0.5（①）：把"作者主页那个标签页"准备好，返回可点卡片的 page（失败 → None）。

    用户口径（已逐条确认）：
      · **同一个目标内保留作者主页标签页**，第 1、2、3… 个作品都从**这一页**点卡片进入；
      · 每个作品做完 → 回大厅/推荐页刷完间隔 → **回到作者主页标签页** → 点下一张卡片；
      · 作者主页标签被关闭/跳走 → **重新打开作者主页 URL（goto）**再继续；
      · **勾选推荐时不得退回"不勾选那套"进入方式**（真出异常才降级并记日志）。

    这个函数只负责"把主页标签页摆到能点卡片的状态"（复用 / 重新打开 / 跳回列表），
    点卡片本身还是 `_click_work_card()`（带 nth = 主页列表从上到下的第几张）。

    state（runner 主循环维护的字典）：
        profile_page : 主页那一页（page 对象）
        profile_url  : 作者主页 URL
        entries      : 已经"进入"过几次（日志里的"第 N 次进入"）
        reopened     : 重新打开过几次
        total        : 本次一共要处理几条作品（日志里的 i/N）
    """
    st = state if state is not None else {}
    url = str(st.get("profile_url") or "")
    prof = st.get("profile_page")

    if not _page_alive(prof):
        # ① 标签没能用了（被关掉 / 从来没开出来）→ 重新打开作者主页 URL
        try:
            logger.info(PROFILE_TAB_REOPEN_LOG, "标签页不存在", url or "(没有主页链接)")
        except Exception:  # noqa: BLE001
            pass
        base = fallback_page if _page_alive(fallback_page) else None
        newp = None
        try:
            # 已经有两个标签页（搜索结果页 + 工作页）时不再多开：直接把工作页 goto 到主页
            if base is not None:
                base.goto(url, wait_until="domcontentloaded")
                try:
                    humanizer.sleep(2.5, 4.0)
                except RunAborted:
                    raise
                except Exception:  # noqa: BLE001
                    pass
                newp = base
            else:
                cur = getattr(session, "page", None) if session is not None else None
                if _page_alive(cur):
                    cur.goto(url, wait_until="domcontentloaded")
                    try:
                        humanizer.sleep(2.5, 4.0)
                    except RunAborted:
                        raise
                    except Exception:  # noqa: BLE001
                        pass
                    newp = cur
        except RunAborted:
            raise
        except Exception as exc:  # noqa: BLE001
            try:
                logger.warning(RECOMMEND_DEGRADE_TEXT, f"重新打开作者主页失败（改用链接直接打开）：{exc}")
            except Exception:  # noqa: BLE001
                pass
            return None
        if not _page_alive(newp):
            try:
                logger.warning(RECOMMEND_DEGRADE_TEXT, "重新打开作者主页没成功（改用链接直接打开）")
            except Exception:  # noqa: BLE001
                pass
            return None
        st["profile_page"] = newp
        st["reopened"] = int(st.get("reopened") or 0) + 1
        prof = newp
    else:
        # ② 标签还在 → 用它（复用，不新开）。
        #    ★ v1.0.7：不再 bring_to_front（平时不抢焦点；窗口是同一个，切标签不需要抬窗口）。
        try:
            cur = str(getattr(prof, "url", "") or "")
        except Exception:  # noqa: BLE001
            cur = ""
        if not _profile_list_url_ok(cur, url):
            # 作品弹层还开着 / 被跳到别处了 → 回主页列表（同一个标签页里 goto，不新开）
            try:
                logger.info(PROFILE_TAB_REOPEN_LOG, cur[:90] or "(空地址)", url or "(没有主页链接)")
            except Exception:  # noqa: BLE001
                pass
            try:
                prof.goto(url, wait_until="domcontentloaded")
                try:
                    humanizer.sleep(1.8, 3.0)
                except RunAborted:
                    raise
                except Exception:  # noqa: BLE001
                    pass
            except RunAborted:
                raise
            except Exception as exc:  # noqa: BLE001
                try:
                    logger.warning(RECOMMEND_DEGRADE_TEXT, f"回到作者主页列表失败（改用链接直接打开）：{exc}")
                except Exception:  # noqa: BLE001
                    pass
                return None
            st["reopened"] = int(st.get("reopened") or 0) + 1

    st["entries"] = int(st.get("entries") or 0) + 1
    try:
        logger.info(PROFILE_TAB_REUSED_LOG, st["entries"])
    except Exception:  # noqa: BLE001
        pass
    # 工作页 = 主页那一页（后面所有动作都在它上面做）
    try:
        if session is not None:
            session.page = prof
    except Exception:  # noqa: BLE001
        pass
    return prof


def _close_entry_tab(session, page, state, logger, reason: str = "") -> None:
    """★ v1.0：勾了推荐功能但**最终不需要**那个主页标签页时，把它关掉并回到单页流程。"""
    st = state or {}
    newp = st.get("new_page")
    try:
        session.allow_new_tab(True)
    except Exception:  # noqa: BLE001
        pass
    try:
        if newp is not None and not newp.is_closed():
            newp.close()
            logger.debug("已关掉用不上的主页标签页（%s）", reason or "本次没有目标作品")
    except Exception as exc:  # noqa: BLE001
        logger.debug("关主页标签页失败（忽略）：%s", exc)
    try:
        if page is not None and not page.is_closed():
            session.page = page
            # ★ v1.0.7：不再 page.bring_to_front()（平时不抢焦点）
    except Exception as exc:  # noqa: BLE001
        logger.debug("切回原标签页失败（忽略）：%s", exc)
    finally:
        try:
            session.allow_new_tab(False)
        except Exception:  # noqa: BLE001
            pass
    st["card"] = False
    st["new_page"] = None


def recommend_on(cfg) -> bool:
    """★ v1.5.8 / v1.5.9：本次任务是否勾了「推荐功能」（actions.recommend_click_enabled）。

    ★ v1.5.9：这是**唯一**的推荐功能开关 —— recommend_new_tab / recommend_click_wait
    已废弃，不再参与任何判断。
    """
    acts = acts_of(cfg)
    try:
        val = getattr(acts, "recommend_click_on", None)
        if callable(val):
            return bool(val())
        if val is not None:
            return bool(val)
        return bool(getattr(acts, "recommend_click_enabled", False))
    except Exception:  # noqa: BLE001
        return False


def should_press_recommend(cfg, comment_done: bool, rec_on: bool | None = None) -> bool:
    """★ v1.5.9：这条作品做完动作后**要不要按那一下 P**。

    规则（用户要求"在评论后设定的时间间隔里按一下快捷键 P"）：
      · 没勾「推荐功能」 → False（一个键都不按，与旧版完全一致）；
      · 勾了但这条**没做评论** → False（P 属于"评论后"的动作，只点赞/收藏的任务不按）；
      · 勾了且这条做了评论 → True。

    单独抽成一个纯函数，是为了能直接用假 cfg 断言这个判断（不碰浏览器）。
    """
    on = recommend_on(cfg) if rec_on is None else bool(rec_on)
    return bool(on) and bool(comment_done)


def press_recommend_after_comment(cfg, video, logger, comment_done: bool, rec_on: bool | None = None) -> dict:
    """★ v1.5.9：**主循环里"评论后那段等待结束时"这一步的完整实现**（单测直接调这个）。

    这就是控制台「推荐（评论后按 P）」勾选后唯一的新行为：
      · 没勾选 / 这条没做评论 → 返回 {'attempted': False}，**一个键都不按、一次 DOM 也不查**；
      · 勾了且做了评论 → 走 after_actions_recommend()（按 P + 尽力检测标识 + 只记日志）。

    任何异常都被 after_actions_recommend() 兜住（只有「停止运行」RunAborted 会照原样上抛），
    所以它**绝不会中断**点赞/收藏/评论和后面的流程。
    """
    out = {"attempted": False, "pressed": False, "verified": False}
    if not should_press_recommend(cfg, comment_done, rec_on):
        return out
    return after_actions_recommend(cfg, video, logger, rec_on=True)


def after_actions_recommend(cfg, video, logger, rec_on: bool | None = None) -> dict:
    """★ v1.0.4（本次，用户原话）：**按 P 成功即止 —— 之后不再做任何推荐相关操作**。

    用户原话：「对于推荐的流程**已经可以确定使用快捷键 P 可以的**，之后的对于推荐的**都可以不用
    执行了**，现在**多余的执行会把推荐给取消了**，而且还会**对视频进行暂停，请不要进行暂停**，
    你现在的**停止连播成功了**。」

    只有勾了「推荐功能」才会走到这里；**没勾选时一个键都不按、也不点菜单**
    （返回 {'attempted': False}）。

    规则（写死，极简）：
      ① `video.press_recommend()` —— **按一次 P**（`selectors.RECOMMEND_KEYS = ("P",)`；
         P 是**开关**，按第二下＝把推荐取消掉）；
      ② **只要 P 按下去了（或已检测到推荐标识）→ 立刻结束**，只打一行日志
         `已按 P 完成推荐（后续不再做任何推荐相关操作）`：
           · **不再**点「点击推荐」、**不再**开 ⋯ 菜单、**不再**做任何额外点击/按键；
           · **不再**为了拿焦点去点播放器/视频画面（那一下会把**视频暂停**）；
      ③ **只有按 P 完全没反应**（键盘调用失败）才允许兜底，而且**最多一次**：
         作者上方「点击推荐」→ 不行再 ⋯ 菜单里的「推荐」；
      ④ 兜底也没成功 → 只记一行日志**跳过**，绝不中断后面的动作。

    返回 {'attempted', 'pressed', 'done', 'verified', 'via', 'reason', 'fallbacks'}
      · via = 'p'（按了 P）/ 'hint' / 'more'（唯一那次兜底）/ ''（彻底失败）
      · done=True 表示"推荐这一段已经结束，后面不许再做任何推荐动作"
    **任何异常都被兜住，只记日志，绝不中断点赞/收藏/评论与后续流程**
    （只有「停止运行」RunAborted 会照原样上抛）。
    """
    out = {"attempted": False, "pressed": False, "done": False, "verified": False,
           "via": "", "reason": "", "fallbacks": 0}
    on = recommend_on(cfg) if rec_on is None else bool(rec_on)
    if not on:
        return out                       # ★ 不勾选 = 一个新行为都不做（不按键、不点菜单）
    out["attempted"] = True

    # ---------- ① 第一步（也是唯一的主路）：**按一次 P** ----------
    # log_success=False：那一行"完成推荐"的日志由**这里**统一打（用户指定逐字文案），避免打两行。
    try:
        rr: dict = {}
        try:
            rr = video.press_recommend(log_success=False)
        except TypeError:
            rr = video.press_recommend()
    except RunAborted:
        raise
    except Exception as exc:  # noqa: BLE001
        rr = {}
        out["reason"] = f"按 P 出错：{exc}"
        out["done"] = True
        out["degraded"] = True               # ★ v1.0.4：出错也算"勾选推荐时遇到异常"，上层会记降级日志
        out["degrade_reason"] = out["reason"]
        try:
            logger.debug("按 P 出错（只有完全没反应才会走一次兜底）：%s", exc)
        except Exception:  # noqa: BLE001
            pass
    if not isinstance(rr, dict):
        rr = {}
    out["pressed"] = bool(rr.get("pressed"))
    out["verified"] = bool(rr.get("verified"))

    if out["pressed"] or out["verified"]:
        # ★★ v1.0.4 用户要求：按 P 成功（或认为已生效）→ **立即结束推荐步骤**，
        #    只记这一行日志；之后**不再**做任何推荐相关操作（多点/多按会把推荐取消）。
        out["via"] = "p"
        out["done"] = True
        try:
            logger.info(S.RECOMMEND_DONE_TEXT)
        except Exception:  # noqa: BLE001
            pass
        return out                       # ★ 到此为止：不点「点击推荐」、不开 ⋯ 菜单、不做任何额外操作

    # ---------- ② 只有按 P **完全没反应** → 才走兜底，而且**最多一次** ----------
    try:
        logger.info(S.RECOMMEND_P_NOT_PRESSED_TEXT)
    except Exception:  # noqa: BLE001
        pass
    # ②-1 兜底一：点作者昵称上方的「点击推荐」（用户截图里的「👍 点击推荐 >」）
    hint = getattr(video, "click_recommend_hint", None)
    if callable(hint):
        try:
            hr = hint()
        except RunAborted:
            raise
        except Exception as exc:  # noqa: BLE001
            hr = {}
            try:
                logger.debug("点作者上方的「点击推荐」出错（继续试「更多」菜单）：%s", exc)
            except Exception:  # noqa: BLE001
                pass
        if isinstance(hr, dict) and hr.get("clicked"):
            out["via"] = "hint"
            out["fallbacks"] = 1
            out["done"] = True
            out["verified"] = bool(hr.get("verified")) or out["verified"]
            try:
                logger.info(S.RECOMMEND_HINT_OK_TEXT)
            except Exception:  # noqa: BLE001
                pass
            return out
        if isinstance(hr, dict) and not hr.get("found"):
            try:
                logger.debug(S.RECOMMEND_HINT_MISS_TEXT)
            except Exception:  # noqa: BLE001
                pass

    # ②-2 兜底二：⋯ 菜单里的「推荐」（**唯一那次兜底的最后一步**）
    more = getattr(video, "recommend_via_more_menu", None)
    if callable(more):
        try:
            mr = more()
        except RunAborted:
            raise
        except Exception as exc:  # noqa: BLE001
            mr = {}
            try:
                logger.debug("点「更多」菜单里的「推荐」出错（忽略）：%s", exc)
            except Exception:  # noqa: BLE001
                pass
        if isinstance(mr, dict) and mr.get("clicked"):
            out["via"] = "more"
            out["fallbacks"] = 1
            out["done"] = True
            out["verified"] = True
            return out

    # ---------- ③ 兜底也只允许一次 → 没成功就只记一行日志跳过 ----------
    out["reason"] = out["reason"] or "按 P 完全没反应，且一次兜底也没成功"
    out["done"] = True
    try:
        logger.info(RECOMMEND_BOTH_FAIL_TEXT)
    except Exception:  # noqa: BLE001
        pass
    return out


#: ★ v1.0：按 P 和「更多」菜单**都没成功**时那句日志（单测直接断言这串字）。
RECOMMEND_BOTH_FAIL_TEXT = "按 P 与「更多」菜单都没成功推荐（跳过，不影响点赞收藏评论）"

#: ★ v1.0.4（用户要求）：「勾选推荐时**遇到异常 → 回退到不勾选那种处理方式**」那行日志。
#: %s = 具体原因（哪一步 / 什么异常）。
RECOMMEND_DEGRADE_TEXT = "勾选推荐时遇到异常 → 回退到普通流程处理：%s"


# ============================================================
#  ★ v1.0.2（本次）：勾选「推荐功能」时的**前置**推荐流程
#    进入作品页 → ①关闭自动连播 → ②等 recommend_press_wait 秒
#              → ③按 P 推荐（没命中再走 ⋯ 菜单）→ 之后才点赞/收藏/评论
# ============================================================
def recommend_press_wait_seconds(cfg) -> float:
    """★ v1.0.2：按 P 推荐之前先等多少秒（actions.recommend_press_wait，默认 5.0）。

    取值优先走 config.ActionsConfig.recommend_press_wait_seconds()（带夹取与兜底）；
    老配置对象没有这个方法时，退回直接读字段并夹在 0~120 之间。**绝不抛异常**。
    """
    acts = acts_of(cfg)
    fn = getattr(acts, "recommend_press_wait_seconds", None)
    if callable(fn):
        try:
            return float(fn())
        except Exception:  # noqa: BLE001
            pass
    try:
        v = float(getattr(acts, "recommend_press_wait", 5.0))
    except (TypeError, ValueError):
        v = 5.0
    if v != v or v < 0:
        v = 5.0
    return min(max(v, 0.0), 120.0)


def _cfg_float(acts, name: str, default: float, lo: float, hi: float) -> float:
    """从一个配置对象里读一个浮点字段并夹取（读不到/写坏了 → default；绝不抛异常）。"""
    fn = getattr(acts, name, None)
    if callable(fn):
        try:
            v = float(fn())
        except Exception:  # noqa: BLE001
            v = default
    else:
        try:
            v = float(getattr(acts, name, default))
        except (TypeError, ValueError):
            v = default
    if v != v or v < lo:            # NaN / 太小 → 回落默认
        v = default
    return min(max(v, lo), hi)


def autoplay_off_deadline_seconds(cfg) -> float:
    """★ v1.0.3：关连播的**总预算**（actions.autoplay_off_deadline，默认 7.0 秒，夹在 1~30）。

    用户硬要求：「**一定要在 7 秒内关闭连播**」。写坏了回落 7.0，绝不抛异常。
    """
    return _cfg_float(acts_of(cfg), "autoplay_off_deadline", S.AUTOPLAY_OFF_DEADLINE, 1.0, 30.0)


def autoplay_k_within_seconds(cfg) -> float:
    """★ v1.0.3：进作品后**多少秒内要按下 K**（actions.autoplay_k_within，默认 3.0，夹在 0.2~10）。

    用户硬要求：「进入作品后**立马三秒内使用快捷键 K 关闭连播**」。
    """
    return _cfg_float(acts_of(cfg), "autoplay_k_within", S.AUTOPLAY_K_WITHIN, 0.2, 10.0)


def recommend_p_deadline_seconds(cfg) -> float:
    """★ v1.0.3：关掉连播之后**多少秒内要按下 P**（用户硬要求：5 秒；这是写死的硬线）。"""
    return float(S.RECOMMEND_P_DEADLINE)


def disable_autoplay_for_recommend(video, logger, deadline: float | None = None,
                                   k_within: float | None = None) -> dict:
    """★ v1.0.2 建立 / ★ v1.0.3 改快捷键：**用快捷键 K 关闭自动连播**（把画面固定在当前作品上）。

    用户原话：「**自动连播的快捷键关闭是 K**」「进入作品后立马**三秒内**使用快捷键 K 关闭连播」
    「**一定要在 7 秒内关闭连播**」。

    做法（都在 video.disable_autoplay 里，这里只负责传时限 + 兜异常）：
      ① 先按 **k**（小写；没效果再试大写 K）→ 立刻探测；
      ② 仍开启 → **兜底点击**内层开关（`button.xg-switch`，且只挑视口内的匹配）→ 再探测；
      ③ 还开着 → 再按一次 K + 再点一次（**总预算 ≤ deadline，默认 7 秒**）；
      ④ 到点还没关掉 → 只记一行 `⚠ 7 秒内没能关闭连播（继续，不影响后续）`，**继续流程**。

    **任何失败只记一行日志，绝不中断点赞/收藏/评论**（只有「停止运行」照原样上抛）。
    返回 video.disable_autoplay() 的 dict；video 没有这个方法时返回 {}（老脚本兼容）。
    ★ v1.0.4：出错时返回值里带 `error` / `degraded`（调用方据此记"回退到普通流程处理"）。
    """
    fn = getattr(video, "disable_autoplay", None)
    if not callable(fn):
        return {}
    try:
        try:
            res = fn(deadline=deadline, k_within=k_within)
        except TypeError:
            try:
                res = fn(tries=2)
            except TypeError:
                res = fn()
    except RunAborted:
        raise
    except Exception as exc:  # noqa: BLE001
        try:
            logger.debug("关闭自动连播出错（忽略，不影响点赞收藏评论）：%s", exc)
        except Exception:  # noqa: BLE001
            pass
        return {"error": f"关闭自动连播出错：{exc}", "degraded": True}
    return res if isinstance(res, dict) else {}


def back_to_target_for_recommend(video, logger, target=None, rounds: int = 2) -> dict:
    """★ v1.0.3（用户要求）：**视频滑走了就滑回来关**。

    用户原话：「**如果视频滑动了，那就滑回来关**，一定要优化成功。」

    调用 video.back_to_target()（ArrowUp → 「上一个」按钮 → 重新打开目标作品 URL，
    回来后**再按一次 K 关连播**）；video 没有这个方法（老脚本）→ 返回 {} 什么都不做。
    **任何失败只记日志，绝不中断**（只有「停止运行」照原样上抛）。
    """
    fn = getattr(video, "back_to_target", None)
    if not callable(fn):
        return {}
    try:
        res = fn(target=target, rounds=rounds)
    except RunAborted:
        raise
    except TypeError:
        res = fn()
    except Exception as exc:  # noqa: BLE001
        try:
            logger.debug("滑回目标作品出错（忽略，不影响后续）：%s", exc)
        except Exception:  # noqa: BLE001
            pass
        return {"error": f"滑回目标作品出错：{exc}", "degraded": True}
    return res if isinstance(res, dict) else {}


def recommend_before_actions(cfg, video, logger, humanizer=None, stop_token=None) -> dict:
    """★ v1.0.4（本次）：勾选「推荐功能」时的**前置**推荐步骤 —— **K 关连播 → 按一次 P → 结束**。

    用户原话：「**停止连播成功了**（保持）」「对于推荐的流程**已经可以确定使用快捷键 P 可以的**，
    之后的对于推荐的**都可以不用执行了**，现在**多余的执行会把推荐给取消了**，而且还会
    **对视频进行暂停，请不要进行暂停**。」

    只有勾了「推荐功能」才会走到这里（没勾 → 返回 {'attempted': False}，
    一个动作都不做、一行日志都不写、连播开关都不碰 —— 与 v1.0.1 完全一致）。

    勾选时的流程（顺序写死，**每一步都记耗时**）：
      ① `disable_autoplay_for_recommend()` —— **进作品后 3 秒内按 K 关连播**
         （7 秒硬线；K 没关掉才兜底点内层开关）← 用户确认"停止连播成功了"，保持不动；
      ② `back_to_target_for_recommend()` —— 作品被自动滑走就滑回来（回来后**再按一次 K**）；
      ③ 等 `min(actions.recommend_press_wait, 5 秒硬线剩余)` 秒（可「停止运行」秒级中断）；
      ④ `after_actions_recommend()` —— **按一次 P → 立刻结束**（只记一行
         `已按 P 完成推荐（后续不再做任何推荐相关操作）`）；
         只有按 P **完全没反应**时才走**一次**兜底（作者上方「点击推荐」→ ⋯ 菜单「推荐」）。

    ★ **突发状况一律降级，不中断**（用户要求「勾选推荐时遇到异常 → 回退到普通流程处理」）：
      · 上面每一步都已经把异常兜住，只记日志；`degraded=True` + `degrade_reason` 说明降级原因，
        调用方据此再记一行 `勾选推荐时遇到异常 → 回退到普通流程处理：…`，然后**照常**点赞/收藏/评论；
      · 搜索目标 / 验证码这两条路**与是否勾选推荐完全无关**（同一份代码：`feed.open_target_profile`
        / `video.handle_captcha`），不存在"勾选推荐走另一套"的分支。

    返回 dict：{attempted, autoplay, autoplay_elapsed, k_elapsed, closed_by, deadline_hit,
                slid_back, back_ok, current_id, waited, p_elapsed, pressed, verified, via,
                done, degraded, degrade_reason}
      · attempted=True  这一条确实做了推荐这一步（调用方据此记一条 recommend 结果 / 记账本）；
      · done=True       推荐步骤已经结束，后面**不许**再做任何推荐相关操作；
      · degraded=True   推荐专属步骤里出过异常 → 已降级成普通流程处理。
    **任何异常都被兜住（只有「停止运行」RunAborted 会照原样上抛），绝不中断主流程。**
    """
    out = {
        "attempted": False, "autoplay": "", "autoplay_elapsed": 0.0, "k_elapsed": 0.0,
        "closed_by": "", "deadline_hit": False, "slid_back": False, "back_ok": True,
        "current_id": "", "waited": 0.0, "p_elapsed": 0.0, "pressed": False,
        "verified": False, "via": "", "done": False, "degraded": False, "degrade_reason": "",
    }
    try:
        if not recommend_on(cfg):
            return out                    # ★ 不勾选 = 一个新行为都不做
    except Exception:  # noqa: BLE001
        return out
    out["attempted"] = True

    def _degrade(why: str) -> None:
        """★ v1.0.4：记下降级原因（不再抛给调用方，异常一律降级）。"""
        out["degraded"] = True
        if not out["degrade_reason"]:
            out["degrade_reason"] = str(why)

    # ---------- ① 用快捷键 K 关连播（3 秒内按 K；7 秒硬线内关掉） ----------
    t_close = time.monotonic()
    try:
        ap = disable_autoplay_for_recommend(
            video, logger,
            deadline=autoplay_off_deadline_seconds(cfg),
            k_within=autoplay_k_within_seconds(cfg),
        )
        out["autoplay"] = (
            "closed" if ap.get("changed") else
            ("already-off" if ap.get("on_before") is False and ap.get("found") else
             ("not-found" if not ap.get("found") else "failed"))
        )
        out["autoplay_elapsed"] = float(ap.get("elapsed") or 0.0)
        out["k_elapsed"] = float(ap.get("k_elapsed") or 0.0)
        out["closed_by"] = str(ap.get("closed_by") or "")
        out["deadline_hit"] = bool(ap.get("deadline_hit"))
        # ★ v1.0.4：包装函数内部把异常吞了 → 用返回值里的 error 标记把它带上来
        if ap.get("error") or ap.get("degraded"):
            _degrade(str(ap.get("error") or "关闭自动连播出错"))
    except RunAborted:
        raise
    except Exception as exc:  # noqa: BLE001
        _degrade(f"关闭自动连播出错：{exc}")
        try:
            logger.debug("关闭自动连播整体出错（忽略）：%s", exc)
        except Exception:  # noqa: BLE001
            pass

    # ---------- ①.5 滑走了就滑回来（回来后**再按一次 K**） ----------
    try:
        bt = back_to_target_for_recommend(video, logger, getattr(video, "target", None), 2)
        out["slid_back"] = bool(bt.get("needed"))
        out["back_ok"] = bool(bt.get("back", True))
        out["current_id"] = str(bt.get("current") or "")
        if bt.get("error") or bt.get("degraded"):
            _degrade(str(bt.get("error") or "滑回目标作品出错"))
    except RunAborted:
        raise
    except Exception as exc:  # noqa: BLE001
        _degrade(f"滑回目标作品出错：{exc}")
        try:
            logger.debug("滑回目标作品整体出错（忽略）：%s", exc)
        except Exception:  # noqa: BLE001
            pass

    # ---------- ② 等 N 秒（默认 5 秒；**P 必须在 5 秒硬线内按下**，可中断） ----------
    #   从"连播关掉/滑回来"那一刻算起，把已经花掉的时间扣掉，剩下的才是能等的。
    try:
        elapsed_since_close = max(0.0, time.monotonic() - t_close)
        budget = max(0.0, recommend_p_deadline_seconds(cfg) - elapsed_since_close)
        secs = round(min(recommend_press_wait_seconds(cfg), budget), 1)
    except Exception as exc:  # noqa: BLE001
        _degrade(f"计算按 P 前的等待时长出错：{exc}")
        secs = 0.0
    try:
        logger.info(
            "按 P 推荐前先等 %.1f 秒（config: actions.recommend_press_wait=%.1f；"
            "距「关连播」已用 %.1f 秒，5 秒硬线内还剩 %.1f 秒；可随时「停止运行」）…",
            secs, recommend_press_wait_seconds(cfg), max(0.0, time.monotonic() - t_close),
            max(0.0, recommend_p_deadline_seconds(cfg) - (time.monotonic() - t_close)),
        )
    except Exception:  # noqa: BLE001
        pass
    try:
        from .interrupt import sleep_interruptible

        sleep_interruptible(secs, stop_token)
        out["waited"] = secs
    except RunAborted:
        raise
    except Exception as exc:  # noqa: BLE001
        _degrade(f"等待推荐时长出错：{exc}")
        try:
            logger.debug("等待推荐时长出错（忽略，继续按 P）：%s", exc)
        except Exception:  # noqa: BLE001
            pass

    # ---------- ③ 按一次 P（成功即止）→ 完全没反应才走一次兜底（复用现有实现） ----------
    try:
        rr = after_actions_recommend(cfg, video, logger, rec_on=True)
    except RunAborted:
        raise
    except Exception as exc:  # noqa: BLE001
        rr = {}
        _degrade(f"「推荐功能」这一段整体出错：{exc}")
        try:
            logger.debug("「推荐功能」这一段整体出错（忽略，不影响点赞收藏评论）：%s", exc)
        except Exception:  # noqa: BLE001
            pass
    out["p_elapsed"] = round(max(0.0, time.monotonic() - t_close), 2)
    if isinstance(rr, dict):
        out["pressed"] = bool(rr.get("pressed"))
        out["verified"] = bool(rr.get("verified"))
        out["via"] = str(rr.get("via") or "")
        out["done"] = bool(rr.get("done")) or out["done"]
        # ★ v1.0.4：兜底次数直接从 via 推（'p' = 主路，没兜底；'hint'/'more' = 走了那唯一一次兜底）
        out["fallbacks"] = 0 if out["via"] in ("", "p") else 1
        # ★ v1.0.4：按 P 那一步自己出错 → 也属于"勾选推荐时遇到异常"，要能被上层看见
        if rr.get("degraded") or rr.get("error"):
            _degrade(str(rr.get("degrade_reason") or rr.get("reason") or rr.get("error")
                         or "按 P 出错"))

    # ★ v1.0.4：勾选推荐时遇到异常 → **当场**记一行"回退到普通流程处理"（调用方也会记，双保险）
    if out["degraded"]:
        try:
            logger.warning(RECOMMEND_DEGRADE_TEXT, out.get("degrade_reason") or "推荐专属步骤出错")
        except Exception:  # noqa: BLE001
            pass

    # ---------- ④ ★ v1.0.4：推荐**成功**就记一笔账本（数据面板的「推荐」列靠它统计） ----------
    #   规则（父代理确认的口径 A）：
    #     · 按 P 按下去 → 记 1 次（source="p"）；
    #     · 只有"按 P 完全没反应"才走的那次兜底成功了 → 也记 1 次（source="hint"/"more"）；
    #     · **同一条作品只记一次**（这里在函数末尾统一记，前面的分支都不记账，天然不会重复）；
    #     · verified 只做标注（那次"只读"的 JS 检测有没有命中标识），**不参与计数**。
    if out.get("via") in ("p", "hint", "more"):
        try:
            _stats.log_action(
                cfg, _acct_key(cfg), _my_name(video),
                "recommend", str(getattr(getattr(video, "target", None), "aweme_id", "") or ""),
                str(getattr(getattr(video, "target", None), "author", "") or ""),
                str(getattr(getattr(cfg, "target", None), "query", "") or ""),
                verified=bool(out.get("verified")), source=str(out.get("via") or ""),
            )
        except Exception as exc:  # noqa: BLE001
            try:
                logger.debug("记「推荐」账本出错（忽略）：%s", exc)
            except Exception:  # noqa: BLE001
                pass
    return out


def _click_work_card(page, target, logger, humanizer, nth: int | None = None) -> bool:
    """★ v1.5.8 / ★ v1.0 / ★ v1.0.5：在作者主页里**点作品卡片**进作品页（勾了推荐功能的进入方式）。

    ★ v1.0.5（用户已确认的口径）：**每个作品都从作者主页点卡片进入** ——
    按主页列表**从上到下**的顺序，第 i 个作品就点**第 i 张卡片**
    （第 1 个 = 最上面那张，可能是置顶；然后是第 2、3…）。

    做法（全部**尽力而为**）：
      ① 给了 nth → 在**主页作品列表**范围内取第 nth 张卡片（`page.locator(...).nth(nth-1)`）；
         顺手读一下它的 href：如果 href 里的作品 id 和预期**不一致**（主页顺序变了 /
         列表被算法重排）→ 记一行日志，改回"按 aweme_id 找卡片"，**绝不点错作品**；
      ② 没给 nth（老调用）或第 ① 步不适用 → 用 target.aweme_id 在同一个范围里找卡片
         （`a[href*="/video/<id>"]` 或 `/note/<id>`，优先 `data-e2e="user-post-list"`，
         避免点到搜索页/推荐流里的同 id 链接）；
      ③ 真鼠标点击（走 humanizer，带随机位移）→ 等一会儿确认页面动了；
      ④ 点不到 / 点击失败 / 页面没变化 → **返回 False**，调用方退回 `goto target.url`，
         **不报错也不卡住**。

    返回 True = 卡片点成功了（作品页应当已经在当前页/弹层里打开）。
    """
    aid = str(getattr(target, "aweme_id", "") or "").strip()
    try:
        idx = int(nth or 0)
    except (TypeError, ValueError):
        idx = 0
    if not aid and idx <= 0:
        logger.debug("作品没有 aweme_id，也没给卡片序号，没法点卡片（改用链接打开）")
        return False

    # 主页作品卡片：/video/<id> 或 /note/<id>（图文）
    hrefs = [f'a[href*="/video/{aid}"]', f'a[href*="/note/{aid}"]'] if aid else []
    # 主页列表里的"作品卡片链接"（正文图 + 视频都算）
    card_links = 'a[href*="/video/"], a[href*="/note/"]'
    scopes = ['[data-e2e="user-post-list"]', '[data-e2e="user-post"]', "main", "body"]

    def _click_loc(loc, label: str) -> bool:
        try:
            if humanizer is not None:
                humanizer.click(page, loc, label=label, timeout=4000)
            else:
                loc.click(timeout=4000)
            return True
        except RunAborted:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.debug("点作品卡片失败（%s）：%s", label, exc)
            return False

    def _try_click_nth(scope: str) -> bool:
        """★ v1.0.5：点"主页列表从上到下第 idx 张卡片"（并核对 href 里的作品 id）。"""
        sel = f"{scope} {card_links}"
        try:
            base = page.locator(sel)
            total = int(base.count())
        except Exception as exc:  # noqa: BLE001
            logger.debug("找第 %d 张作品卡片失败（%s）：%s", idx, scope, exc)
            return False
        if total < idx:
            logger.debug("主页列表里只有 %d 张卡片，点不到第 %d 张（%s）", total, idx, scope)
            return False
        try:
            loc = base.nth(idx - 1)
        except Exception as exc:  # noqa: BLE001
            logger.debug("取第 %d 张卡片失败（%s）：%s", idx, scope, exc)
            return False
        # 核对一下"第 idx 张卡片"到底是不是我们要处理的那条作品
        if aid:
            try:
                href = str(loc.get_attribute("href") or "")
            except Exception:  # noqa: BLE001
                href = ""
            got = ""
            m = re.search(r"/(?:video|note)/(\d{6,})", href)
            if m:
                got = m.group(1)
            if got and got != aid:
                logger.warning(
                    "主页列表第 %d 张卡片的作品 id=%s 与预期=%s 不一致 → 改按作品 id 找卡片（不点错作品）",
                    idx, got, aid,
                )
                return False
        return _click_loc(loc, f"作品卡片(第{idx}张)")

    def _try_click(scope: str, href: str) -> bool:
        try:
            loc = page.locator(f"{scope} {href}").first
            if loc.count() == 0:
                return False
        except Exception as exc:  # noqa: BLE001
            logger.debug("找作品卡片失败（%s %s）：%s", scope, href, exc)
            return False
        return _click_loc(loc, "作品卡片")

    # 候选顺序：**先"第 idx 张卡片"（用户口径），再按 aweme_id 找**（兜底 + 安全网）
    plans: list[tuple[str, str, bool]] = []
    if idx > 0:
        for scope in scopes:
            plans.append((scope, "", True))
    for scope in scopes:
        for href in hrefs:
            plans.append((scope, href, False))

    for scope, href, by_nth in plans:
        try:
            before = page.url or ""
        except Exception:  # noqa: BLE001
            before = ""
        clicked = _try_click_nth(scope) if by_nth else _try_click(scope, href)
        if not clicked:
            continue
        # 点完给页面一点时间（卡片是弹层 modal_id=… 或直接进详情页）
        try:
            if humanizer is not None:
                humanizer.sleep(1.5, 2.5)
        except RunAborted:
            raise
        except Exception:  # noqa: BLE001
            pass
        try:
            after = page.url or ""
        except Exception:  # noqa: BLE001
            after = ""
        # 只要地址变了、或者页面上真的出现了"作品详情"的标志，就算点成功
        moved = bool(after) and after != before
        if moved:
            if by_nth:
                logger.info("已在作者主页点开第 %d 张作品卡片：[%s] %s", idx, aid or "?", after[:110])
            else:
                logger.info("已在作者主页点开作品卡片：[%s] %s", aid, after[:110])
            return True
        try:
            detail = page.locator(
                '[data-e2e="video-detail"], [data-e2e="detail-video-player"], #sliderVideo'
            ).first
            if detail.count() > 0:
                logger.info("已在作者主页点开作品卡片：[%s]（地址没变但已出现作品详情区）", aid)
                return True
        except Exception as exc:  # noqa: BLE001
            logger.debug("确认作品卡片是否点开时出错：%s", exc)
        logger.debug("点了作品卡片但页面看起来没变化（%s %s），再试下一种", scope, href)

    logger.info(CARD_CLICK_SKIP_TEXT)
    return False


def _enforce_min(session, cfg, logger, reason: str) -> bool:
    """★ v1.0.12：**窗口状态复核** —— 每次"可能影响窗口状态的操作"之后调一次。

    用户报的现象：首次最小化之后，**进作者主页 / 新开标签 / 切目标 / 恢复重开**
    又会把窗口弹到前台。这里保证"复核完还是最小化"（每类操作只记一条日志：
    `窗口状态复核=minimized（新开标签后）`）。任何失败都只记日志，绝不影响任务。

    ★ v1.0.15（任务 A）：窗口复核内部已经接了"**手动优先**"——
      你自己点出来的窗口会在这里被识别、并**跳过**自动最小化（还会挪回屏幕内）。
    """
    try:
        return bool(focus.enforce_minimized(session, cfg, logger, reason=reason))
    except Exception as exc:  # noqa: BLE001
        try:
            logger.debug("窗口状态复核失败（忽略）：%s", exc)
        except Exception:  # noqa: BLE001
            pass
        return False


def _open_profile_new_tab(session, page, url: str, logger, humanizer):
    """★ v1.5.4 遗留 / ★ v1.5.9 起**不再被调用**（函数保留，老脚本/老单测还能引用）。

    ★ v1.0.31：**彻底改成"同一标签导航"**（与 `_open_profile_tab` 同一个实现）——
    本函数以前是 `expect_page` + `session.new_page()` 那条"新标签"老路，
    保留它只为兼容老调用点；行为已与 `_open_profile_tab` 一致（绝不新开标签）。
    """
    return _open_profile_tab(session, page, url, logger, humanizer)


def run(cfg, logger, dry_run: bool = False, stop_token=None, on_login=None, on_alert=None, login_wait: bool = False,
        on_login_expired=None, on_captcha=None, on_comment_posted=None,
        on_captcha_passed=None, on_captcha_wait=None, on_captcha_timeout=None,
        on_captcha_kind=None, on_page=None) -> int:
    """执行一次完整流程，返回退出码（0=正常，1=有失败，2=前置条件不满足，130=被停止）。

    stop_token : 网页端「停止运行」用的停止令牌（可中断所有等待）
    on_login   : 登录后拿到账号身份时的回调，用来把昵称写进账号库
    on_login_expired : ★ v1.5.4 检测到本账号登录态失效时的回调
                       （控制层用它打 login_expired 标记 + 弹提示 + 尝试用快照恢复）
    on_captcha : ★ v1.5.5 检测到验证码弹窗的回调（参数=命中的特征）
                 （控制层用它打 need_captcha 标记 + 控制台提示条 + 智能体通知）
                 ★ v1.5.7：验证码**一出现就立刻**回调（不等超时）
    on_captcha_kind : ★ v1.5.10 在 on_captcha **之前**回调一次，参数是 bool（True=滑块类）
                      （控制层据此只给"滑块验证码"弹强制提醒；短信验证码只走提示条）
    on_page    : ★ v1.5.10 每建好一个工作页就回调一次（参数=page）
                 （控制层记住它，弹提醒时用 page.bring_to_front() 把那个浏览器窗口拉到前台）
    on_captcha_passed : ★ v1.5.7 你在 120 秒内手动过了验证 → 控制层**自动清除** need_captcha 标记
    on_captcha_wait   : ★ v1.5.7 等待验证码期间的状态回调（`⏳ 等待验证码（还剩 XX 秒）`，结束传空串）
    on_captcha_timeout: ★ v1.5.7 等满配置秒数仍未过验证 → 控制层中止该账号（标记保留，其它账号继续）
    on_comment_posted : ★ v1.5.5 评论成功发出后的回调（控制层用它自动清掉 need_captcha 标记）
    """
    # ---------- 前置检查：评论素材库 ----------
    try:
        raw = comments_mod.load_comments(cfg.comments_file, cfg.comments.format)
        pool = comments_mod.filter_by_length(raw, cfg.comments.min_length, cfg.comments.max_length)
        if not pool:
            logger.error("评论素材库 %s 里没有符合长度要求的内容（%d 条原始素材）", cfg.comments_file, len(raw))
            return 2
        logger.info("评论素材库：%s（可用 %d 条）", cfg.comments_file.name, len(pool))
    except Exception as exc:  # noqa: BLE001
        logger.error("读取评论素材库失败：%s", exc)
        return 2

    enabled = cfg.enabled_actions()
    if not enabled:
        logger.warning("config.yaml 里所有动作都是关闭的，本次只做检测（相当于 --dry-run）")
        dry_run = True

    store = StateStore(cfg.state_file, logger)
    humanizer = Humanizer(cfg.delays, logger, random.Random(), stop_token=stop_token)
    report = RunReport()

    logger.info("本次要执行的动作：%s", "、".join(enabled) or "无")
    logger.info("配置概览：\n%s", cfg.describe())

    try:
        # ★ v1.0.7（用户要求 A）：切换目标账号**不再关窗 → 开窗** ——
        #   同一个操作号的同一次运行里，窗口/context 全程复用（session_reuse 窗口池）；
        #   下一个目标在**新标签页**里打开（tabswitch.begin_switch），
        #   等新页面确认能干活之后才关旧目标的标签（tabswitch.commit_switch）。
        with browser_session(cfg, logger, stop_token=stop_token) as (_sess, _reused):
            session = _sess
            switch_state = None
            # ★ v1.0.7：**每次都登记一次目标**（第一个目标 switching=False = 不新开标签，
            #   只把"本目标的标签"记下来；复用窗口时 switching=True = 真的换标签）。
            switch_state = tabswitch.begin_switch(
                session, logger, tabswitch.target_label(cfg),
                switching=bool(_reused), humanizer=humanizer, start_url=cfg.login.url,
            )
            page = session.page

            # ---------- 1. 登录 ----------
            # ★ v1.5.7（任务 21）：登录/扫码时遇到安全验证也不会关窗口了 ——
            #   login.ensure_logged_in 会停在验证页面等你手动过验证（等 login.timeout_seconds）；
            #   登录成功 = 验证已经过了 → 下面立刻把该账号的「需要验证码」提醒清掉。
            if not ensure_logged_in(page, cfg, logger, humanizer, stop_token=stop_token, allow_wait=login_wait):
                if login_wait:
                    session.screenshot("login-timeout")
                    return 2
                # 跑任务/浏览时登录态失效 → 立刻停止并提醒"这个号要重新登录"
                if on_login_expired is not None:
                    # ★ v1.5.4：先告诉控制层（打 login_expired 标记 + 控制台提示 + 尝试用快照恢复）
                    try:
                        on_login_expired()
                    except Exception as exc:  # noqa: BLE001
                        try:
                            logger.debug("登录态失效回调出错（忽略）：%s", exc)
                        except Exception:  # noqa: BLE001
                            pass
                if on_alert is not None:
                    try:
                        on_alert(
                            "⚠ 有账号的登录态已过期，需要重新扫码登录"
                            "（控制台点「＋ 登录新账号」）。本次已停止它的任务，其它账号不受影响。"
                        )
                    except Exception:  # noqa: BLE001
                        pass
                try:
                    session.screenshot("login-expired")
                except Exception:  # noqa: BLE001
                    pass
                return 2

            # ★ v1.5.7（任务 21）：登录时遇到过安全验证、而现在登录成功了 → 清掉「需要验证码」提醒
            if on_captcha_passed is not None:
                try:
                    from .login import captcha_seen

                    if captcha_seen(page):
                        on_captcha_passed(0.0)
                except Exception as exc:  # noqa: BLE001
                    logger.debug("登录后清验证码标记失败（忽略）：%s", exc)

            # ★ v1.0.7（用户要求 B）：登录确认之后就把窗口**最小化** ——
            #   平时它不抢焦点、不弹到最前（只有遇到验证码才会恢复出来并提醒你，见 focus.for_captcha）。
            #   `browser.keep_minimized: false` 可关掉这一步（关掉后依然**不会** bring_to_front）。
            try:
                focus.minimize_window(session, cfg, logger, where="任务开始，平时不抢焦点")
            except Exception as exc:  # noqa: BLE001
                logger.debug("最小化窗口失败（忽略，退回正常窗口不抢焦点）：%s", exc)

            # 先把「本次操作的是哪个账号」报出来（避免事后怀疑操作跑到别的号上）
            def _wire(video_obj):
                """★ v1.5.5（任务 20）：把控制层的验证码回调挂到 VideoPage 上。

                （工作页中途可能被换成新标签页 → 每次新建 VideoPage 都要重新挂一遍）
                ★ v1.5.7（任务 21）：再挂上"验证码等待/通过/超时"三个回调 ——
                  命中当下就打标记、等待期间状态行显示倒计时、过了自动清标记。
                """
                try:
                    video_obj.on_captcha = on_captcha
                    video_obj.on_comment_posted = on_comment_posted
                    video_obj.on_captcha_passed = on_captcha_passed
                    video_obj.on_captcha_wait = on_captcha_wait
                    video_obj.on_captcha_timeout = on_captcha_timeout
                    video_obj.on_captcha_kind = on_captcha_kind
                except Exception:  # noqa: BLE001
                    pass
                # ★ v1.5.10（任务 22）：把"当前工作页"报给控制层 ——
                #   弹滑块验证提醒时用它 page.bring_to_front() 把那个浏览器窗口拉到前台。
                if on_page is not None:
                    try:
                        on_page(video_obj.page)
                    except Exception as exc:  # noqa: BLE001
                        try:
                            logger.debug("登记工作页失败（忽略）：%s", exc)
                        except Exception:  # noqa: BLE001
                            pass
                return video_obj

            video = _wire(VideoPage(page, session.context, cfg, logger, humanizer))
            me = video.my_nickname()
            logger.info("=" * 62)
            logger.info("本次操作的抖音账号：%s", me or "（没能确认，建议先跑 python main.py --whoami 核对）")
            logger.info("=" * 62)
            if on_login is not None:
                try:
                    on_login(me, video._my_sec_uid, video.my_avatar())
                except Exception as exc:  # noqa: BLE001
                    logger.debug("回调记录账号信息失败：%s", exc)

            # ---------- 2. 关注页（指定目标模式不需要，直接去搜索/主页）----------
            source = (cfg.target.source or "feed").strip().lower()
            if source != "search":
                if not feed.open_following(page, cfg, logger, humanizer):
                    session.screenshot("following-empty")
                    session.dump_html("following-empty")
                    return 2
            else:
                logger.info("指定目标模式：跳过「关注」页，直接去搜索/打开主页")

            # ★ v1.5.0：等作品列表就绪（可分片中断）—— 卡住时点停止 0.2 秒内就能退出
            if source != "search":
                wait_for_page_ready(page, cfg, logger, humanizer)

            counter = 0

            # ---------- 3. 逐个作品处理 ----------
            like_fail_streak = 0        # 连续点赞失败计数（连续 2 次 → 该账号点赞上限，停下）
            # ★ v1.5.9：「推荐功能」只有**一个**开关（recommend_click_enabled）——
            #   勾了就"评论后按一次 P"。
            # ★ v1.0（用户要求恢复"两种方式"）：勾选时**进作品的方式也换成第二套** ——
            #   ① 目标主页用**新标签页**打开（搜索结果页那个标签**保留** → 两个标签页）；
            #   ② 在主页里**点作品卡片**进作品页（`_click_work_card`，点不到退回 goto 且不报错）。
            #   没勾选 → rec_entry 里一个动作都不做，完全回到普通单页流程（与 v1.5.9 一致）。
            rec_on = recommend_on(cfg)
            rec_entry = _prepare_recommend_entry(cfg, session, page, logger, humanizer)
            # ★ v1.0：记住"搜索/大厅那一页" —— 两个标签页模式下它**不能被关掉**
            #   （用户要求保留搜索结果页那个标签）
            entry_page = page
            _yielded = False
            # ★ v1.0.5（①）：作者主页标签页的状态盒子 ——
            #   profile_page / profile_url / entries / reopened / total
            #   （由 _iter_targets 填 total + profile_url + profile_page，
            #     由 _ensure_profile_tab 维护"复用/重新打开"）
            prof_state: dict = {"profile_page": None, "profile_url": "", "entries": 0,
                                "reopened": 0, "total": 0}
            for target in _iter_targets(
                page, cfg, logger, humanizer, video, session=session,
                url_opener=(lambda u: _open_profile_tab(session, page, u, logger, humanizer))
                if rec_entry.get("rec_on") else None,
                entry_state=prof_state,
            ):
                _yielded = True
                # ★ v1.0.7（用户要求 A③）：**新页面已经就绪**（目标主页/作品列表已经定位到，
                #   确认"能干活"了）→ **现在才**关旧目标的标签（窗口保留，不关窗不开窗）。
                if switch_state is not None:
                    try:
                        _keep = [page, session.page]
                        _pp = prof_state.get("profile_page")
                        if _pp is not None:
                            _keep.append(_pp)
                        tabswitch.commit_switch(session, switch_state, logger, keep=_keep, ready=True)
                    except Exception as exc:  # noqa: BLE001
                        logger.debug("切换目标收尾失败（忽略）：%s", exc)
                if stop_token is not None:
                    stop_token.check()
                # ★ v1.5.9 / ★ v1.0：通用兜底 —— 工作页被换成别的新标签页时，
                #   立刻把 page / video 切过去（两个标签页模式下，这里就会切到"目标主页"那一页）。
                if session.page is not page:
                    page = session.page
                    video = _wire(VideoPage(page, session.context, cfg, logger, humanizer))
                    logger.debug("已切到新的工作页面：%s", (page.url or "")[:80])
                try:
                    # ★ v1.0：两个标签页模式（搜索结果页 + 目标主页）→ 除了当前工作页，
                    #   那个**搜索结果页也不能被关掉**（用户要求保留它）
                    keep = list(session.extra_pages())
                    for _p in ((entry_page, page) if rec_entry.get("rec_on") else (page,)):
                        if _p is not None and all(_p is not _k for _k in keep):
                            keep.append(_p)
                    video.keep_pages = keep
                except Exception:  # noqa: BLE001
                    pass
                # ★ v1.0.35（用户要求）：每个操作号每天最多 N 个作品（默认 10）
                #   达标 → **不再开始下一个作品**，立刻停掉这个账号剩余的工作；次日 0 点自动清零。
                try:
                    from .daily_limit import DailyWorkLimit

                    _acct_id = str(getattr(getattr(cfg, "browser", None), "artifact_tag", "") or "")
                    _ok, _used, _cap = DailyWorkLimit(cfg, logger).take(_acct_id)
                    if not _ok:
                        logger.warning(
                            "⛔ 该操作号今天已完成 %d/%d 个作品（已达标）→ 停止它剩余的工作；明天 0 点自动恢复",
                            _used, _cap,
                        )
                        report.skipped.append("今日已达标（%d/%d）" % (_used, _cap))
                        break
                except Exception as _exc:  # noqa: BLE001
                    logger.debug("每日限量检查失败（忽略）：%s", _exc)
                counter += 1
                logger.info("-" * 64)
                logger.info("处理第 %d 个作品：%s", counter, target.describe())
                report.targets.append(target)

                if cfg.actions.only_if_not_done and store.is_fully_done(target.aweme_id, enabled):
                    msg = f"[{target.aweme_id}] 本地记录显示这些动作都已经做过，跳过（想重做请删掉 data/processed.json）"
                    logger.info(msg)
                    report.skipped.append(msg)
                    continue

                # ★ v1.0 / ★ v1.0.5（①）：勾了「推荐功能」时，**每一个作品**都走
                #   "推荐的进入方式"：回到**作者主页那个标签页** → 点主页列表里
                #   **第 counter 张作品卡片**（第 1 个作品 = 最上面那张，可能是置顶）
                #   → 进"推荐版式"（modal_id / /video|/note）。
                #   主页标签被关掉或跳走 → `goto` 重新打开作者主页 URL 再点（复用同一个标签）。
                #   点不到才降级成 `goto 作品链接`（记一行降级日志，不报错也不卡）。
                #   没勾选 → 完全走原来的单页 goto（与 v1.5.9 逐字一致）。
                if rec_entry.get("card"):
                    prof_page = None
                    try:
                        prof_page = _ensure_profile_tab(
                            session, prof_state, logger, humanizer, counter,
                            fallback_page=entry_page,
                        )
                    except RunAborted:
                        raise
                    except Exception as exc:  # noqa: BLE001
                        prof_page = None
                        try:
                            logger.warning(RECOMMEND_DEGRADE_TEXT,
                                           f"准备作者主页标签页出错（改用链接打开）：{exc}")
                        except Exception:  # noqa: BLE001
                            pass
                    # 工作页 = 作者主页那一页（切过去，后面的动作都在它上面做）
                    if prof_page is not None and prof_page is not page:
                        page = prof_page
                        try:
                            session.page = prof_page
                        except Exception:  # noqa: BLE001
                            pass
                        if getattr(video, "page", None) is not prof_page:
                            video = _wire(VideoPage(page, session.context, cfg, logger, humanizer))
                        logger.debug("已切到作者主页标签页：%s", (page.url or "")[:80])
                    clicked = False
                    if prof_page is not None:
                        try:
                            video.set_card_entry(True)
                        except Exception:  # noqa: BLE001
                            pass
                        try:
                            clicked = _click_work_card(page, target, logger, humanizer, nth=counter)
                        except RunAborted:
                            raise
                        except Exception as exc:  # noqa: BLE001
                            clicked = False
                            # ★ v1.0.4：推荐专属的"点作品卡片"出错 → 降级成普通流程（用链接直接打开）
                            try:
                                logger.warning(RECOMMEND_DEGRADE_TEXT, f"点作品卡片出错（改用链接打开）：{exc}")
                            except Exception:  # noqa: BLE001
                                pass
                    if clicked:
                        # ★ v1.0.5：用户点名的两行日志（每次进入都打，方便核对）
                        try:
                            logger.info(CARD_ENTRY_LOG, counter,
                                        int(prof_state.get("total") or counter), target.aweme_id)
                        except Exception:  # noqa: BLE001
                            pass
                        try:
                            _log_recommend_layout(page, logger)
                        except Exception:  # noqa: BLE001
                            pass
                    if not clicked:
                        try:
                            video.set_card_entry(False)      # 退回 goto 兜底，不报错
                        except Exception:  # noqa: BLE001
                            pass
                        try:
                            logger.info(RECOMMEND_DEGRADE_TEXT % "没点到作品卡片（改用链接直接打开）")
                        except Exception:  # noqa: BLE001
                            pass
                video.open(target)
                # ★ v1.0.12（P0·问题 2）：**进作者主页 / 打开作品之后的窗口状态复核点** ——
                #   用户口径：「选推荐、不选推荐、今天监测三种方式都是这样」，
                #   所以**不勾选推荐**那条路（单页 goto）也在这里复核一次。
                #   ★ v1.0.15（任务 A）：复核内部已接"手动优先" —— 你自己点出来的窗口
                #   会在这里被识别、并跳过自动最小化（还会挪回屏幕内）。
                _enforce_min(session, cfg, logger, "进入作者主页后")
                _enforce_min(session, cfg, logger, "新开标签后")
                # ★ 一个窗口只留一个页面：视频页有时候会另开标签页，
                #   这里立刻收敛成"一窗一页"，避免并行多开时越开越多（about:blank 堆积）
                #   ★ v1.0：勾了推荐功能时**不收敛**（要保留搜索结果页那个标签 → 两个标签页，
                #   这是用户明确要求的），只在没勾时照旧收敛成一页。
                if not rec_entry.get("rec_on"):
                    try:
                        session.keep_single_page()
                        if session.page is not page:
                            page = session.page
                            video = _wire(VideoPage(page, session.context, cfg, logger, humanizer))
                            try:
                                video.keep_pages = list(session.extra_pages())
                            except Exception:  # noqa: BLE001
                                pass
                            logger.debug("已切到新的工作页面（旧标签页已关闭）")
                    except Exception as exc:  # noqa: BLE001
                        logger.debug("整理标签页失败（忽略）：%s", exc)
                else:
                    try:
                        if session.page is not page:
                            page = session.page
                            video = _wire(VideoPage(page, session.context, cfg, logger, humanizer))
                            logger.debug("已切到新的工作页面：%s", (page.url or "")[:80])
                        video.keep_pages = list(session.extra_pages()) + [
                            _p for _p in (entry_page, page) if _p is not None
                        ]
                        logger.debug("推荐功能：保留 %d 个标签页（搜索结果页 + 工作页）", _count_tabs(session))
                    except Exception as exc:  # noqa: BLE001
                        logger.debug("整理标签页失败（忽略）：%s", exc)
                # ---------- ★ v1.0.3「推荐功能」：**进作品后的第一件事就是按 K 关连播** ----------
                #   用户硬要求：「进入作品后**立马三秒内**使用快捷键 K 关闭连播」「一定要在
                #   **7 秒内**关闭连播」。所以这一步必须放在 dismiss_popups / 状态检测**之前** ——
                #   那些步骤会花掉好几秒（真机实测 20 秒），放在前面就必然超时。
                #   · **不勾选** → 这里一个动作都不做（recommend_before_actions 立刻返回）；
                #   · dry-run → 也不按键（dry-run 只检测、不操作）；
                #   · 之后的 P 推荐 + 作者上方「点击推荐」+ ⋯ 菜单也都在这一步里做完。
                pre_rec: dict = {"attempted": False, "autoplay": "", "waited": 0.0, "via": "",
                                 "verified": False, "done": False, "degraded": False,
                                 "degrade_reason": ""}
                if rec_on and not dry_run:
                    try:
                        # ★ v1.0.4：把账号昵称挂到 video 上 —— recommend_before_actions 记「推荐」
                        #   账本时要用它填 account 字段（就一次赋值，不跑任何 DOM）。
                        try:
                            video.my_name = me or ""
                        except Exception:  # noqa: BLE001
                            pass
                        pre_rec = recommend_before_actions(cfg, video, logger, humanizer, stop_token)
                    except RunAborted:
                        raise
                    except Exception as exc:  # noqa: BLE001
                        # ★ v1.0.4：推荐专属步骤出异常 → **一律降级**成普通流程处理，绝不中断
                        pre_rec = {"attempted": False, "autoplay": "", "waited": 0.0, "via": "",
                                   "verified": False, "done": True, "degraded": True,
                                   "degrade_reason": str(exc)}
                        try:
                            logger.warning(RECOMMEND_DEGRADE_TEXT, f"前置推荐步骤整体出错：{exc}")
                        except Exception:  # noqa: BLE001
                            pass
                    else:
                        # ★ v1.0.4：勾选推荐时遇到异常 → 回退到普通流程处理（记一行，继续跑）
                        if pre_rec.get("degraded"):
                            try:
                                logger.warning(
                                    RECOMMEND_DEGRADE_TEXT,
                                    pre_rec.get("degrade_reason") or "推荐专属步骤出错",
                                )
                            except Exception:  # noqa: BLE001
                                pass

                # ★ v1.5.2：打开作品之后、检测/动作之前，先把抖音的提示层关掉
                #   （不然「我知道了」浮层会挡住点赞/收藏/评论按钮，导致动作失败）
                dismiss_popups(page, cfg, logger, stop_token, humanizer)
                # ---------- ★ v1.0.22（口径 B·换作品）：进作品后**额外**等 3~5 秒再动手 ----------
                #   用户口径（逐字）：「两个作品之间：进入下一个作品后、开始动作前也至少间隔
                #   toggle_gap_seconds（在"关连播/等5秒"之后额外等待）」。
                #   位置就在「推荐功能」那一步（关连播 K → 等 5 秒 → 按 P）**之后**：
                #     上一次动作是这个作品之前那一条的点赞/收藏 —— 间隔够不够由这里兜底，
                #     日志 `动作间隔保护：等待 4.0 秒（避免抖音限流）｜进入下一个作品后…`。
                #   只有勾了推荐功能才加这一段（不勾 → 与旧版一个字都不改）。
                if rec_on and not dry_run:
                    try:
                        waited_gap = video.ensure_work_entry_gap("进入下一个作品后")
                        logger.info("进入下一个作品后的动作间隔保护：已等 %.1f 秒（避免抖音限流）",
                                    float(waited_gap or 0.0))
                    except RunAborted:
                        raise
                    except Exception as exc:  # noqa: BLE001
                        logger.debug("动作间隔保护出错（忽略，继续）：%s", exc)
                before = video.detect_all()
                logger.info(
                    "状态检测：点赞=%s 收藏=%s 评论入口=%s",
                    before["like"],
                    before["collect"],
                    before["comment"],
                )

                store.update(target.aweme_id, url=target.url, author=target.author, title=target.title)
                store.save()

                if dry_run:
                    for name in enabled:
                        report.add(
                            target.aweme_id,
                            ActionResult(name, SKIPPED_UNKNOWN, f"dry-run：只检测。当前状态={before.get(name, '-')}"),
                        )
                    continue

                # ---------- ★ v1.0.2「推荐功能」：**先推荐，再做点赞/收藏/评论** ----------
                #   用户要求（原话）：「先推荐，再做点赞/收藏/评论」；每个作品：
                #     ① 关闭自动连播（固定在当前作品）→ ② 等 recommend_press_wait 秒（默认 5）
                #     → ③ 按 P 推荐（没命中再走 ⋯ 菜单）→ 之后才点赞/收藏/评论。
                #   · **不勾选** → recommend_before_actions() 立刻返回 attempted=False，
                #     不关连播、不改定位、不写日志 —— 与 v1.0.1 完全一致；
                #   · 只有「停止运行」会中断；任何失败都只记日志，绝不打断后面的动作。
                # ---------- ★ v1.0.2 / ★ v1.0.3「推荐功能」：结果记进报告 ----------
                #   （动作本身已经在**进作品后第一时间**做完了，见上面的 pre_rec 那一段）
                if rec_on and pre_rec.get("attempted"):
                    try:
                        via = str(pre_rec.get("via") or "")
                        if via == "p":
                            # ★ v1.0.4：按 P 成功即止（用户指定逐字文案）
                            report.add(target.aweme_id, ActionResult("recommend", DONE, S.RECOMMEND_DONE_TEXT))
                        elif via == "hint":
                            # 按 P 完全没反应 → 点了作者昵称上方的「点击推荐」（唯一一次兜底）
                            report.add(target.aweme_id, ActionResult("recommend", DONE, S.RECOMMEND_HINT_OK_TEXT))
                        elif via == "more":
                            report.add(target.aweme_id, ActionResult("recommend", DONE, RECOMMEND_MORE_OK_TEXT))
                        else:
                            report.add(
                                target.aweme_id,
                                ActionResult("recommend", SKIPPED_UNKNOWN, RECOMMEND_BOTH_FAIL_TEXT),
                            )
                        # ★ v1.0.4：**账本已经在 recommend_before_actions 里记过一笔**
                        #   （action="recommend"，带 verified / source；成功才算、同一条作品只记一次），
                        #   这里只负责往报告里加一行结果 —— 避免同一次推荐被记两笔。
                    except RunAborted:
                        raise
                    except Exception as exc:  # noqa: BLE001
                        logger.debug("「推荐功能」记录结果出错（忽略）：%s", exc)

                # ★ v1.5.2：进作品后的第一段等待 = "观看 8~20 秒随机"再做第一个动作
                #   （用户要求：点击视频后观看 8-20 秒随机再点赞）；
                #   没开这套 / 第一个动作没启用 → 回到老的"先停留看一会儿"。
                first_kind = next(
                    (n for n in ("like", "collect", "comment") if getattr(cfg.actions, n, False)), ""
                )
                first_waited = (
                    _pre_action_wait(cfg, first_kind, page, logger, humanizer, stop_token) if first_kind else False
                )
                if not first_waited and float(cfg.delays.watch_max) > 0:
                    logger.info("先停留看一会儿这条作品再动手…")
                    humanizer.sleep(float(cfg.delays.watch_min), float(cfg.delays.watch_max))

                done_actions: list[ActionResult] = []
                first_action = True

                def _pause_between(kind: str, label: str) -> None:
                    """两个动作之间停一下（第一个动作前不停）。

                    ★ v1.5.2：默认改成"再做这个动作前先观看 8~20 秒"（点赞后→收藏前、
                      收藏后→评论前都各看一段，用户要求）；只有这套被关掉
                      （actions.pre_wait_enabled=false）才回到老的 between_actions 间隔。
                    """
                    nonlocal first_action
                    if first_action:
                        first_action = False
                        return
                    if _pre_action_wait(cfg, kind, page, logger, humanizer, stop_token):
                        return
                    lo = float(cfg.delays.between_actions_min)
                    hi = float(cfg.delays.between_actions_max)
                    if hi > 0:
                        logger.debug("停一下再做「%s」…", label)
                        humanizer.sleep(lo, hi)

                # 3.1 点赞
                if cfg.actions.like:
                    if _like_blocked_cfg(cfg):
                        # ★ v1.0.15（任务 C）：带「点赞收藏受限」标记 → **跳过点赞**，评论照常
                        logger.warning(LIKE_BLOCKED_SKIP_LOG, "点赞")
                        video_mod.note_like_ok()      # 跳过时清零"连续失败"计数（免得刚清标记又立刻被打上）
                        report.add(target.aweme_id, ActionResult(
                            "like", SKIPPED_DONE, "账号带「⚠ 点赞收藏受限」标记 → 跳过点赞（评论照常）"))
                    else:
                        _pause_between("like", "点赞")
                        res = video.do_like()
                        store.mark_action(target.aweme_id, "like", res.ok, res.detail)
                        if res.ok:
                            _stats.log_action(cfg, _acct_key(cfg), me or "", "like", target.aweme_id, target.author or "", str(getattr(cfg.target, "query", "") or ""))
                        store.save()
                        report.add(target.aweme_id, res)
                        done_actions.append(res)
                        _note_toggle_result(cfg, logger, res, "like")
                        # ★ 连续两次点赞失败 → 认为该账号点赞已达上限，立刻停止这个账号的工作
                        if res.ok:
                            like_fail_streak = 0
                        elif res.status == FAILED:
                            like_fail_streak += 1
                            logger.warning("点赞失败（连续第 %d 次）：%s", like_fail_streak, res.detail)
                            if like_fail_streak >= 2:
                                tip = (
                                    "该账号的点赞已达上限（连续 2 次点赞都没成功），"
                                    "已停止这个账号的工作；建议 24 小时内不要再用它点赞"
                                )
                                logger.error("=" * 62)
                                logger.error(tip)
                                logger.error("=" * 62)
                                if on_alert is not None:
                                    try:
                                        on_alert(f"[{me or '本账号'}] {tip}")
                                    except Exception:  # noqa: BLE001
                                        pass
                                raise AccountAborted(tip)

                # 3.2 收藏
                if cfg.actions.collect:
                    if _like_blocked_cfg(cfg):
                        logger.warning(LIKE_BLOCKED_SKIP_LOG, "收藏")
                        video_mod.note_like_ok()
                        report.add(target.aweme_id, ActionResult(
                            "collect", SKIPPED_DONE, "账号带「⚠ 点赞收藏受限」标记 → 跳过收藏（评论照常）"))
                    else:
                        _pause_between("collect", "收藏")
                        res = video.do_collect()
                        store.mark_action(target.aweme_id, "collect", res.ok, res.detail)
                        if res.ok:
                            _stats.log_action(cfg, _acct_key(cfg), me or "", "collect", target.aweme_id, target.author or "", str(getattr(cfg.target, "query", "") or ""))
                        store.save()
                        report.add(target.aweme_id, res)
                        done_actions.append(res)
                        _note_toggle_result(cfg, logger, res, "collect")

                # 3.3 评论（三种来源：AI 现写 / 素材库随机 / AI 选分类→同类随机）
                if cfg.actions.comment:
                    _pause_between("comment", "评论")
                    text = ""
                    try:
                        # 按 comments.source 三选一挑评论（AI 现写 / 素材库随机 / AI 选分类→同类随机），
                        # AI 失败时 pick_text 内部已经按 ai_fallback_library 回退素材库。
                        text, how = _pick_comment_text(cfg, logger, pool, store, target)
                        logger.info("评论来源=「%s」→ %s", comments_mod.SOURCE_LABELS.get(how, how), text or "（没挑到，本条跳过）")
                    except RunAborted:
                        raise
                    except Exception as exc:  # noqa: BLE001
                        logger.debug("挑评论出错，改用素材库随机：%s", exc)
                        text = ""
                    if not text:
                        text = comments_mod.pick_comment(
                            pool,
                            recent=store.recent_comments() if cfg.comments.avoid_repeat else [],
                            ctx={"author": target.author or "", "title": target.title or ""},
                        )
                    res = video.do_comment(text, force=bool(getattr(cfg.actions, "force", False)))
                    if res.ok:
                        store.remember_comment(text, cfg.comments.recent_memory)
                        report.comment_texts[target.aweme_id] = text
                    store.mark_action(target.aweme_id, "comment", res.ok, res.detail)
                    if res.ok:
                        _stats.log_action(cfg, _acct_key(cfg), me or "", "comment", target.aweme_id, target.author or "", str(getattr(cfg.target, "query", "") or ""))
                    store.save()
                    report.add(target.aweme_id, res)
                    done_actions.append(res)

                # ---------- 完播：动作做完后，看看这条视频播过一遍没有 ----------
                if getattr(cfg.actions, "watch_full", False):
                    try:
                        ok_full, why_full = video.watch_full()
                        logger.info("完播检查：%s", why_full)
                        report.add(target.aweme_id, ActionResult("watch_full", DONE if ok_full else FAILED, why_full))
                    except RunAborted:
                        raise
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("完播处理出错（不影响其它动作）：%s", exc)

                # ---------- 完播：动作做完后，看看这条视频播过一遍没有 ----------
                wait = float(cfg.delays.reverify_after or 0)
                if wait > 0 and done_actions:
                    logger.info("等 %.0f 秒后复查一遍，确认这些操作没有被抖音撤销…", wait)
                    humanizer.sleep(wait, wait + 5)
                    after = video.detect_all()
                    for res in done_actions:
                        if res.action in ("like", "collect") and res.status == DONE:
                            if after.get(res.action) != "active":
                                msg = (
                                    f"[{target.aweme_id}] {res.action} 复查发现已被撤销"
                                    f"（当前状态={after.get(res.action)}）—— 抖音风控静默丢弃了这次操作。"
                                    f"建议：换用你常用的老账号登录，并把 config.yaml 里 delays 的节奏调得更慢"
                                )
                                logger.warning(msg)
                                report.skipped.append(msg)
                                store.mark_action(target.aweme_id, res.action, False, "复查发现已被抖音撤销")
                                store.save()
                        if res.action == "comment" and res.status == DONE:
                            text = report.comment_texts.get(target.aweme_id, "")
                            if text and not video._comment_text_present(text):
                                msg = f"[{target.aweme_id}] 评论复查发现已不在评论区（可能被删除或仍在审核）：{text}"
                                logger.warning(msg)
                                report.skipped.append(msg)
                                store.mark_action(target.aweme_id, "comment", False, "复查发现评论已不在评论区")
                                store.save()
                    logger.info("复查后的状态：点赞=%s 收藏=%s", after.get("like"), after.get("collect"))

                # 3.4 分享（当前不启用）
                if cfg.actions.share:
                    report.add(target.aweme_id, video.do_share())

                # ---------- 留在本条作品上继续浏览 8~20 秒（评论后也算）----------
                # ★ 必须放在"复查"之后：复查要在作品页上做，
                #   而下面这两个动作会离开作品页（回大厅），放前面会让复查在错误的页面上检查。
                if getattr(cfg.actions, "video_dwell", True) and done_actions:
                    try:
                        _video_dwell(page, cfg, logger, humanizer, stop_token)
                    except RunAborted:
                        raise
                    except Exception as exc:  # noqa: BLE001
                        logger.debug("作品停留出错（忽略）：%s", exc)

                # ---------- ★ v1.5.9 / ★ v1.0「推荐功能」：评论后那段等待**结束时**按一次快捷键 P ----------
                #   用户原话（v1.5.9）：「把推荐功能放到控制台和点赞收藏和评论是一行，同时也不要
                #   分两种模式了，勾选了就跟原本的点赞收藏和评论那里、**在评论后设定的时间间隔里
                #   按一下快捷键 P** 就行，之后就正常工作。」
                #   ★ v1.0 补充（用户原话）：「还是用之前那样的两种方式……**先按 P，按 P 后有推荐
                #   就不用进行其他后续的操作**。」→ 时机不变（还是这里），只是失败后**再点 ⋯ 菜单**。
                #
                #   · 唯一开关 = actions.recommend_click_enabled（控制台的「推荐（评论后按 P）」）；
                #   · **没勾选** → recommend_on() 为 False → 一个键都不按、也不点菜单（与旧版一致）；
                #   · **勾了但这条没做评论** → 也不做（推荐是"评论后"的动作；只点赞收藏的任务不做）；
                #   · 勾了并且做了评论 → 就在上面 `_video_dwell`（=「评论后观看时长」，
                #     没开这个开关时上面不等待，这里照样做一次）结束的这一刻：
                #       ① 先按 **P** → 检测到「<昵称>　推荐」标识就**直接结束，不做后续操作**；
                #       ② 没检测到 → 才去点 **⋯**（[data-e2e="video-play-more"]）→ 面板里
                #          白名单式只点文案等于「推荐」的项（危险词永不点）；
                #       ③ 两路都失败 → 只记一行日志，**绝不中断**点赞/收藏/评论与后续流程。
                comment_done = any(str(getattr(r, "action", "")) == "comment" for r in done_actions)
                try:
                    # ★ v1.0.2：勾选推荐功能时，推荐已经在**进作品后**做完了
                    #   （见上面 recommend_before_actions）→ 这里传 rec_on=False，
                    #   避免同一条作品按两次 P。**不勾选时** rec_on 本来就是 False，
                    #   与 v1.0.1 逐字一致（这个方法立刻返回，一个键都不按）。
                    rr = press_recommend_after_comment(
                        cfg, video, logger, comment_done, rec_on and not pre_rec.get("attempted")
                    )
                except RunAborted:
                    raise
                except Exception as exc:  # noqa: BLE001
                    rr = {}
                    logger.debug("「推荐功能」按 P 这一步出错（忽略，不影响后续流程）：%s", exc)
                if rr.get("attempted"):
                    try:
                        via = str(rr.get("via") or "")
                        if via == "p":
                            report.add(
                                target.aweme_id,
                                ActionResult(
                                    "recommend", DONE,
                                    "已按快捷键 P 完成推荐（已检测到「<账号昵称>　推荐」标识），跳过「更多」菜单",
                                ),
                            )
                        elif via == "more":
                            # ★ v1.0：按 P 没成功后，在「更多」菜单里点到了「推荐」
                            report.add(
                                target.aweme_id,
                                ActionResult("recommend", DONE, RECOMMEND_MORE_OK_TEXT),
                            )
                        else:
                            report.add(
                                target.aweme_id,
                                ActionResult("recommend", SKIPPED_UNKNOWN, RECOMMEND_BOTH_FAIL_TEXT),
                            )
                    except RunAborted:
                        raise
                    except Exception as exc:  # noqa: BLE001
                        logger.debug("「推荐功能」记录结果出错（忽略）：%s", exc)

                # ---------- ★ v1.0.13（P0·问题 1a）每个作品之间回推荐页浏览 ----------
                #   用户原话：「对目标账号**第一个作品**一切正常，但第一个作品做完后**没有返回
                #   大厅的推荐页面按设置时间浏览视频**，就直接做第二个了；请优化。」
                #   真机根因：这一段原来**只由 `actions.lobby_idle`（"回大厅闲逛"）一个开关门控**
                #   —— 勾了「推荐功能」但没勾"大厅闲逛"时，作品之间**一次都不浏览**。
                #   v1.0.13 起：**勾了「推荐功能」时每个作品处理完都执行**
                #   「回大厅 → 点左侧『推荐』→ 按设置时间浏览（每 30 秒滑一个、不互动、可中断）
                #     → 再进下一个作品」；用户点名的两条日志成对出现，日志里能直接核对。
                if rec_on or getattr(cfg.actions, "lobby_idle", False):
                    # ★ v1.0.5（①）：勾了推荐功能时，**回大厅/推荐页这一段在"另外一个标签页"
                    #   上做**（搜索结果页那个标签）——
                    #   这样"作者主页那个标签页"能原样留着，下一个作品才能继续从主页点卡片进入。
                    #   （用户口径：做完第 i 个 → 回大厅/推荐页刷完间隔 → **回到作者主页标签页**
                    #      → 点第 i+1 个作品卡片。放在另一个标签上刷，等于把"回到主页"这一步
                    #      变成"切回主页标签"，主页列表一点都不会被打断。）
                    wander_page = page
                    if rec_entry.get("card"):
                        if entry_page is not None and entry_page is not page and _page_alive(entry_page):
                            wander_page = entry_page
                    try:
                        between_works_browse(
                            wander_page, cfg, logger, humanizer, stop_token,
                            work_idx=counter,
                            work_total=int(prof_state.get("total") or counter) or counter,
                        )
                    except RunAborted:
                        raise
                    except Exception as exc:  # noqa: BLE001
                        logger.debug("作品之间的推荐页浏览出错（忽略）：%s", exc)
                    # ★ v1.0.13：回推荐页浏览之后，**复核窗口还是最小化的**（绝不弹窗）
                    _enforce_min(session, cfg, logger, "作品之间回推荐页浏览后")

                session.screenshot(f"video-{target.aweme_id}")

            # ★ v1.0：勾了推荐功能、主页新标签页也开出来了，但**一条作品都没拿到**
            #   → 把那个用不上的主页标签页关掉，并回到原来的单页流程（不报错、不留垃圾标签页）。
            if rec_entry.get("rec_on") and not _yielded and session.page is not entry_page:
                try:
                    _close_entry_tab(session, entry_page, {"new_page": session.page}, logger,
                                     "本次没拿到目标作品")
                except Exception as exc:  # noqa: BLE001
                    logger.debug("清理主页标签页失败（忽略）：%s", exc)

            # ★ v1.0.7：新目标**一条作品都没取到** → 也要把旧目标的标签收掉（ready=False），
            #   免得标签越堆越多；窗口照样保留给下一个目标（绝不关窗）。
            if switch_state is not None and not switch_state.get("committed"):
                try:
                    tabswitch.commit_switch(session, switch_state, logger,
                                            keep=[page, session.page], ready=False)
                except Exception as exc:  # noqa: BLE001
                    logger.debug("切换目标收尾失败（忽略）：%s", exc)

            if counter == 0:
                logger.error("没能定位到任何作品")
                session.screenshot("no-target")
                session.dump_html("no-target")
                return 2

            session.screenshot("last-state")

            # ★ v1.5.9 / ★ v1.0：任务结束 → 关掉过程中意外冒出来的多余标签页
            #   （收尾兜底；两个标签页模式下的主页/搜索页也在这里一起收掉）。
            #   ★ v1.0.7：**窗口要留给下一个目标时不关**（旧标签由"下一个目标就绪后"再关，
            #   见 tabswitch.commit_switch；这里关掉会把还没用上的标签一起收走）。
            try:
                if session_reuse.will_keep_open(cfg):
                    logger.debug("窗口要留给下一个目标 → 本次不关标签（旧标签等新目标就绪后再关）")
                else:
                    n_closed = session.close_extra_pages()
                    if n_closed:
                        logger.info("任务结束：已关闭多余的标签页（共 %d 个）", n_closed)
            except Exception as exc:  # noqa: BLE001
                logger.debug("关闭额外标签页失败（忽略）：%s", exc)

    except KeyboardInterrupt:
        logger.warning("收到 Ctrl+C，已停止。进度已保存在 %s", cfg.state_file)
        print(report.render())
        return 130
    except RunAborted:
        logger.warning("已按「停止运行」中断。进度已保存在 %s", cfg.state_file)
        print(report.render())
        return 130
    except SearchUnavailable:
        # ★ 搜索遇到 502（刷新 3 次仍然拿不到目标）：**原样抛出去**，
        #   不能被下面那句"运行出错 → 退出码 1"吞掉 ——
        #   control 层要靠它决定"重跑一次 / 给账号打「搜索不可用」标记"。
        raise
    except EnvironmentInterrupted as exc:
        # ★ v1.0.15（任务 D①）：**环境中断（页面被外部关闭）** —— 用户口径：
        #   · 这不是"没找到用户"（那个目标其实是存在的，前一次搜索就找到了）；
        #   · 该目标**不算"已完成"**（下一轮/补做时会重试）；
        #   · 日志必须把两者区分开，所以这里打**专门的**一行再原样抛给 control 层。
        logger.error("=" * 62)
        logger.error("环境中断（页面被外部关闭）：%s", exc)
        logger.error("   这不是「没找到用户」——该目标**不算已完成**，下一次运行/补做会重试它；"
                     "同一批里的其它目标不受影响。")
        logger.error("   常见原因：运行中有人手动关了那个 Chrome 窗口 / 标签页，或窗口被外部程序关掉。")
        logger.error("=" * 62)
        print(report.render())
        raise
    except Exception as exc:  # noqa: BLE001
        logger.exception("运行过程中出错：%s", exc)
        print(report.render())
        return 1

    print(report.render())
    logger.info("统计：%s", store.stats())
    return 1 if report.failures else 0
