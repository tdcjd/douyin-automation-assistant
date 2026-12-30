"""关注页：定位「关注的第一个人的第一个新发布作品」。

★ 新版抖音网页版（实测）是**全屏播放器信息流**：
    页面上没有任何 `a[href*="/video/"]` 作品卡片链接，
    「当前正在播放的那一条」就是我们要处理的作品，
    它的 id / 作者 / 文案 全部躺在 data-e2e 标记里：
        [data-e2e="feed-active-video"][data-e2e-vid="..."]
        [data-e2e="video-info"][data-e2e-aweme-id="..."]
        [data-e2e="feed-video-nickname"] / [data-e2e="video-desc"]

所以这里不再扫描链接，而是直接读"当前正在播放的作品"。
（个人主页那种列表式页面仍然保留链接扫描作为兜底。）
"""

from __future__ import annotations

import json
import re
import time
import weakref
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

from . import selectors as S
from .errors import EnvironmentInterrupted, SearchUnavailable
from .interrupt import sleep_interruptible


@dataclass
class VideoTarget:
    aweme_id: str
    url: str
    author: str = ""
    author_url: str = ""
    title: str = ""
    source: str = "feed"
    in_place: bool = True  # True = 这个作品已经在当前页面上播放着，不需要再跳转
    extra: dict = field(default_factory=dict)

    def describe(self) -> str:
        return f"[{self.aweme_id}] 作者={self.author or '未知'} 标题={self.title or '（无）'}\n    {self.url}"


# ============================================================
#  基础读取
# ============================================================
def page_path(page) -> str:
    try:
        return S.eval_js(page, "() => location.pathname") or ""
    except Exception:  # noqa: BLE001
        return ""


def is_follow_page(page) -> bool:
    return page_path(page).startswith(S.FOLLOW_PATH_PREFIX)


def current_video(page) -> dict | None:
    """读当前正在播放的作品信息（没有就返回 None）。"""
    try:
        info = S.eval_js(page, S.READ_CURRENT_VIDEO_JS) or {}
    except Exception:  # noqa: BLE001
        return None
    return info if info.get("ready") or info.get("aweme_id") else None


def wait_for_video(page, humanizer, logger, tries: int = 12) -> dict | None:
    """等全屏播放器把作品信息渲染出来（信息流是懒加载的）。"""
    last: dict | None = None
    for i in range(tries):
        info = current_video(page)
        if info and info.get("aweme_id"):
            if i:
                logger.debug("第 %d 次尝试读到作品 %s", i + 1, info["aweme_id"])
            return info
        last = info
        if i in (2, 5, 8):
            logger.debug("作品还没加载出来，滚一下再试…")
            try:
                page.mouse.wheel(0, 500)
            except Exception:  # noqa: BLE001
                pass
        humanizer.sleep(1.2, 2.0)
    return last


def scan_profile_works(page) -> list[dict]:
    """扫描个人主页九宫格里的作品（/note/ 图文 和 /video/ 视频都算）。"""
    try:
        return S.eval_js(page, S.SCAN_PROFILE_WORKS_JS) or []
    except Exception:  # noqa: BLE001
        return []


#: ★ v1.0.2：作者主页扫作品的**有界重试次数**（1 次首扫 + 3 次重试）
#: 用户反馈过"主页偶尔扫到 0 条作品"，这里给它止血：每次重试都写日志、轻轻滚动、
#: 最后一次重试前重新加载页面；重试用尽仍然 0 条 → 与老行为一致（判失败）+ dump 现场。
PROFILE_SCAN_TRIES = 4

#: ★ v1.0.2：扫不到作品时那句日志（单测直接断言这串字）
PROFILE_RETRY_TEXT = "主页暂时没扫到作品，第 %d 次重试…（等一会儿再扫，最多 %d 次）"


def dump_profile_scan_fail(page, cfg, logger, author_url: str = "") -> dict:
    """★ v1.0.2：主页一条作品都扫不到时，**把现场 dump 出来**（HTML 快照 + 选择器命中计数）。

    为什么：用户反馈"主页偶尔扫到 0 条作品"，光看日志定位不了 —— 得知道当时页面上
    到底有没有九宫格容器、各个选择器各命中几个、URL/标题是什么。
    dump 到 cfg.debug_dir（默认 debug/）；任何失败都只记日志，**绝不抛异常**。
    """
    info: dict = {"author_url": author_url, "hits": {}, "diag": {}, "url": "", "title": ""}
    try:
        info["url"] = str(getattr(page, "url", "") or "")
    except Exception:  # noqa: BLE001
        pass
    try:
        diag = S.eval_js(page, S.PROFILE_SCAN_DIAG_JS, logger=logger) or {}
        if isinstance(diag, dict):
            info["diag"] = diag
            hits = diag.get("hits")
            info["hits"] = hits if isinstance(hits, dict) else {}
            info["url"] = info["url"] or str(diag.get("url") or "")
    except Exception as exc:  # noqa: BLE001
        info["hitsError"] = str(exc)
    try:
        info["title"] = str(page.title() or "")
    except Exception:  # noqa: BLE001
        pass
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    try:
        out_dir = Path(getattr(cfg, "debug_dir", "debug"))
        out_dir.mkdir(parents=True, exist_ok=True)
        jpath = out_dir / f"profile-no-works-{stamp}.json"
        jpath.write_text(json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8")
        if logger is not None:
            logger.warning("主页扫不到作品的现场已存档：%s", jpath)
    except Exception as exc:  # noqa: BLE001
        if logger is not None:
            try:
                logger.debug("保存主页现场 JSON 失败（忽略）：%s", exc)
            except Exception:  # noqa: BLE001
                pass
    try:
        html = page.content()
        out_dir = Path(getattr(cfg, "debug_dir", "debug"))
        out_dir.mkdir(parents=True, exist_ok=True)
        hpath = out_dir / f"profile-no-works-{stamp}.html"
        hpath.write_text(html, encoding="utf-8")
        info["html_len"] = len(html)
        if logger is not None:
            logger.warning("主页扫不到作品的 HTML 快照已存档：%s（%d 字节）", hpath.name, len(html))
    except Exception as exc:  # noqa: BLE001
        if logger is not None:
            try:
                logger.debug("保存主页现场 HTML 失败（忽略）：%s", exc)
            except Exception:  # noqa: BLE001
                pass
    return info


# 兼容旧名字
scan_videos = scan_profile_works


def scan_profile_works_all(page, cfg, logger, humanizer, tries: int | None = None) -> list[dict]:
    """★ v1.0.6：扫作者主页九宫格的**原始作品列表**（不去重、不截断、不滤置顶）。

    与 `profile_targets()` 的区别（"只盯今天的新作品"要用的就是这些）：
      · **不按 limit 截断** —— 今天发了几条就要看几条，跟"每个目标处理几条作品"设置无关；
      · **不滤置顶** —— 置顶标记原样带回来，由调用方决定怎么处理；
      · **保留 time_text** —— 卡片上的时间文案（真机 2026-10-16 校准：主页列表里没有，
        通常是空串；有就当作"今天/不是今天"的第一手判据）；
      · 重试策略与 `profile_targets()` 完全一致（有界重试 + 轻轻下滚 + 最后一次重载页面
        + 仍然扫不到就 dump 现场），只是**多写一行日志**说明这是"新作品模式"的扫描。

    返回 [] = 这条主页这次真的扫不到作品（调用方记日志、跳过这个目标，**不影响其它目标**）。
    """
    n = int(tries or PROFILE_SCAN_TRIES)
    works: list[dict] = []
    for attempt in range(1, n + 1):
        works = scan_profile_works(page)
        if works:
            if attempt > 1:
                logger.info("主页重试后扫到 %d 条作品（第 %d 次尝试成功）", len(works), attempt)
            break
        if attempt >= n:
            break
        logger.info(
            "主页暂时没扫到作品，第 %d 次重试…（等一会儿再扫，最多 %d 次）",
            attempt, n,
        )
        try:
            page.mouse.wheel(0, 500 + 250 * attempt)
        except Exception:  # noqa: BLE001
            pass
        humanizer.sleep(2.0, 3.0)
        if attempt == n - 1:
            try:
                logger.info("主页重试：重新加载页面…")
                page.reload(wait_until="domcontentloaded")
            except Exception as exc:  # noqa: BLE001
                logger.debug("主页重试时重新加载失败（忽略，继续扫）：%s", exc)
            humanizer.sleep(2.5, 3.5)
    if not works:
        logger.warning("作者主页上没扫到作品（选择器可能失效，可用 tools\\probe_profile.py 看看）")
        dump_profile_scan_fail(page, cfg, logger, str(getattr(page, "url", "") or ""))
    return works



# ============================================================
#  打开关注页
# ============================================================
def open_following(page, cfg, logger, humanizer) -> bool:
    """打开「关注」页并确认播放器里真的有作品。"""
    logger.info("正在打开「关注」页…")
    try:
        page.goto(S.FOLLOW_URL, wait_until="domcontentloaded")
        humanizer.sleep(2.5, 4.0)
    except Exception as exc:  # noqa: BLE001
        logger.warning("打开 %s 出错：%s", S.FOLLOW_URL, exc)

    info = wait_for_video(page, humanizer, logger, tries=6)
    if info and info.get("aweme_id"):
        logger.info("「关注」页已就绪，当前播放作品：%s", info["aweme_id"])
        return True

    # 兜底：点左侧导航里的「关注」（真实 anchor，不再靠位置猜）
    logger.info("直连没读到作品，改点左侧导航里的「关注」…")
    clicked = False
    from .interrupt import wait_for_interruptible

    for sel in S.NAV_FOLLOW_SELECTORS:
        try:
            loc = page.locator(sel).first
            if not wait_for_interruptible(
                page, loc, timeout=2500, stop_token=getattr(humanizer, "stop_token", None),
                label=f"导航「关注」({sel})",
            ):
                continue
            humanizer.click(page, loc, label=f"导航「关注」({sel})")
            clicked = True
            break
        except Exception:  # noqa: BLE001
            continue
    if not clicked:
        logger.warning("没找到导航里的「关注」入口，请手动点一下左侧的「关注」")

    humanizer.sleep(2.0, 3.5)
    info = wait_for_video(page, humanizer, logger, tries=8)
    if info and info.get("aweme_id"):
        logger.info("「关注」页已就绪，当前播放作品：%s", info["aweme_id"])
        return True

    if not is_follow_page(page):
        logger.error("当前页面不是「关注」页（%s），可能没切过去", page_path(page) or "未知")
    logger.error("「关注」页里没有读到任何正在播放的作品")
    logger.error("提示：1) 确认账号确实关注了人；2) 如果窗口里出现滑块/拼图验证，请先手动过掉再重跑。")
    return False


# ============================================================
#  定位目标作品
# ============================================================
def info_to_target(info: dict, source: str = "feed", in_place: bool = True) -> VideoTarget:
    aweme_id = str(info.get("aweme_id") or "")
    page_url = info.get("url", "") or ""
    # 全屏信息流的地址栏是 /follow，不是作品地址，所以要拼标准作品链接
    url = page_url if "/video/" in page_url else f"https://www.douyin.com/video/{aweme_id}"
    title = re.sub(r"(展开|收起)$", "", (info.get("title") or "").strip()).strip()
    return VideoTarget(
        aweme_id=aweme_id,
        url=url,
        author=info.get("author", ""),
        author_url=info.get("author_url", ""),
        title=title,
        source=source,
        in_place=in_place,
        extra=info,
    )


def current_target(page, cfg) -> VideoTarget | None:
    """把当前播放的作品包成 VideoTarget。"""
    info = current_video(page)
    if not info or not info.get("aweme_id"):
        return None
    return info_to_target(info, source="feed", in_place=True)


def resolve_target(page, cfg, logger, humanizer) -> VideoTarget | None:
    """确定关注流里要处理的作品（第一条）。"""
    info = wait_for_video(page, humanizer, logger, tries=8)
    if info and info.get("aweme_id"):
        target = info_to_target(info, source="feed", in_place=True)
        logger.info("关注流当前播放的作品：%s", target.describe())
        if info.get("has_follow_button"):
            # 实测：这个标记在已关注的作者身上也会出现，所以只当线索、不当结论
            logger.debug("页面上存在 feed-follow-icon 标记（不代表作者未关注）")
        return target

    # 极端兜底：列表式页面
    videos = scan_profile_works(page)
    if videos:
        first = videos[0]
        logger.info("（兜底）按链接扫描找到作品：%s", first["aweme_id"])
        return VideoTarget(
            aweme_id=first["aweme_id"],
            url=first["url"],
            title=first.get("title", ""),
            source="feed",
            in_place=False,
        )
    return None


def profile_targets(
    page,
    cfg,
    logger,
    humanizer,
    limit: int = 5,
    author_url: str | None = None,
    author_name: str = "",
    already_on_profile: bool = False,
) -> list[VideoTarget]:
    """个人主页模式：打开（或已经在）该作者的九宫格，取前 N 条作品。

    注意：九宫格里的作品可能是 /note/（图文）也可能是 /video/（视频），两种都要认。
    """
    if not author_url:
        info = current_video(page)
        author_url = (info or {}).get("author_url") or ""
        author_name = (info or {}).get("author", "")
    if not author_url:
        logger.warning("没拿到作者主页链接，无法用个人主页模式")
        return []

    if not already_on_profile:
        logger.info("打开作者「%s」的主页：%s", author_name or "?", author_url)
        page.goto(author_url, wait_until="domcontentloaded")
        humanizer.sleep(3.0, 4.5)
    else:
        logger.info("已经在作者主页上：%s", author_url)

    works: list[dict] = []
    # ★ v1.0.2（用户反馈的老问题止血）：主页**偶尔**会扫到 0 条作品
    #   （页面还在渲染 / 九宫格懒加载 / 站点偶发空白）—— 以前只是闷头重扫 10 次、不打日志，
    #   用户看到的就是"没扫到作品 → 这个目标失败"。
    #   现在改成**有界重试 + 每次都写日志**：等一会儿 → 轻轻往下滚 → 必要时重载页面；
    #   重试用尽仍然 0 条 → 保留原来的行为（返回空、该目标判失败），但**把现场 dump 出来**。
    for attempt in range(1, PROFILE_SCAN_TRIES + 1):
        works = scan_profile_works(page)
        if works:
            if attempt > 1:
                logger.info("主页重试后扫到 %d 条作品（第 %d 次尝试成功）", len(works), attempt)
            break
        if attempt >= PROFILE_SCAN_TRIES:
            break
        logger.info(
            "主页暂时没扫到作品，第 %d 次重试…（等一会儿再扫，最多 %d 次）",
            attempt, PROFILE_SCAN_TRIES,
        )
        try:
            page.mouse.wheel(0, 500 + 250 * attempt)      # 轻轻往下滚，触发懒加载
        except Exception:  # noqa: BLE001
            pass
        humanizer.sleep(2.0, 3.0)
        if attempt == PROFILE_SCAN_TRIES - 1:
            # 最后一次重试之前：整页重新加载一次（应对"页面半渲染/白屏"）
            try:
                logger.info("主页重试：重新加载页面…")
                page.reload(wait_until="domcontentloaded")
            except Exception as exc:  # noqa: BLE001
                logger.debug("主页重试时重新加载失败（忽略，继续扫）：%s", exc)
            humanizer.sleep(2.5, 3.5)

    if not works:
        logger.warning("作者主页上没扫到作品（选择器可能失效，可用 tools\\probe_profile.py 看看）")
        dump_profile_scan_fail(page, cfg, logger, author_url)     # ★ v1.0.2：把现场 dump 出来
        return []

    # ★ 置顶作品可能有好几条（作者挂了 2~3 条很正常），必须**全部**跳过，
    #   不然第 2 条置顶会被当成"最新作品"去评论 —— 这就是"评错作品"的根源。
    pinned_works = [w for w in works if w.get("pinned")]
    if getattr(cfg.target, "skip_pinned", True) and pinned_works:
        logger.info("扫到的 %d 条作品里，识别出 %d 条置顶，都跳过：", len(works), len(pinned_works))
        for w in pinned_works:
            logger.info(
                "   · [置顶·%s] [%s] %s", w.get("pinReason") or "?", w.get("aweme_id"), (w.get("title") or "")[:30]
            )
        works = [w for w in works if not w.get("pinned")]
        if works:
            logger.info("跳过置顶后，最前面的就是最新作品：[%s] %s", works[0].get("aweme_id"), (works[0].get("title") or "")[:30])
    elif pinned_works:
        logger.info("发现 %d 条置顶作品（当前设置是不跳过，会照常处理）", len(pinned_works))
    else:
        logger.info("没有识别到置顶作品，直接从第 1 条开始")

    picked = works[: max(1, int(limit))]
    logger.info("作者主页共扫到 %d 条作品，本次依次处理前 %d 条：", len(works), len(picked))
    for w in picked:
        tag = "图文" if w.get("kind") == "note" else "视频"
        logger.info(
            "   · [%s] %s%s  标题=%s",
            w["aweme_id"], tag, "（置顶）" if w.get("pinned") else "", (w.get("title") or "")[:30],
        )

    return [
        VideoTarget(
            aweme_id=w["aweme_id"],
            url=w["url"],
            author=author_name,
            author_url=author_url,
            title=w.get("title", ""),
            source="profile",
            in_place=False,
        )
        for w in picked
    ]


# ============================================================
#  按「抖音号 / 主页链接」找目标用户
# ============================================================
def parse_target_query(query: str) -> tuple[str, str]:
    """把用户填的内容解析成 ('url'|'link'|'text', 值)。

    - 主页链接（含 /user/xxx）        → ("url", 规范化后的主页链接)
    - 短链 v.douyin.com/xxx            → ("link", 原样)，需要打开让它自己跳转
    - 作品链接（/video/ 或 /note/）    → ("link", 原样)，打开后从页面读作者主页
    - 只给 sec_uid                     → ("url", 主页链接)
    - 其它（抖音号 / 昵称）            → ("text", 关键词)，走搜索
    """
    q = (query or "").strip()
    if not q:
        return "text", ""
    m = re.search(r"douyin\.com/user/([A-Za-z0-9_\-]+)", q)
    if m:
        return "url", f"https://www.douyin.com/user/{m.group(1)}"
    m2 = re.search(r"/user/([A-Za-z0-9_\-]+)", q)
    if m2:
        return "url", f"https://www.douyin.com/user/{m2.group(1)}"
    if re.fullmatch(r"MS4wLjAB[A-Za-z0-9_\-]+", q):
        return "url", f"https://www.douyin.com/user/{q}"
    # 短链 / 作品链接：直接打开，让它自己跳转
    if re.search(r"(v\.douyin\.com|douyin\.com/(video|note)/|iesdouyin\.com)", q):
        if not q.startswith("http"):
            q = "https://" + q.lstrip("/")
        return "link", q
    if q.startswith("http") and "douyin.com" in q:
        return "link", q
    return "text", q


def _profile_owner_name(page) -> str:
    """从个人主页读号主昵称（h1 / 页面标题）。"""
    try:
        return (S.eval_js(page, S.PROFILE_OWNER_NAME_JS) or "").strip()
    except Exception:  # noqa: BLE001
        return ""


def _profile_owner_avatar(page) -> str:
    """★ v1.5.5：从个人主页读号主头像图片地址（拿不到就返回空串，绝不报错）。

    头像是懒加载的，所以 selectors 里那段 JS 会把 src / currentSrc / data-src /
    srcset 都看一遍（见 S.PROFILE_AVATAR_URL_JS）。
    """
    if page is None:
        return ""
    try:
        return str(S.eval_js(page, S.PROFILE_AVATAR_URL_JS) or "").strip()
    except Exception:  # noqa: BLE001
        return ""


def _remember_target_identity(cfg, logger, query, url, nickname, page=None) -> bool:
    """★ v1.5.5（任务 19）：搜索进主页这一步，把读到的昵称/头像补回**目标账号库**。

    只对"本来就在目标库里"的记录生效（`TargetStore.update_identity` 找不到就返回 False，
    不会凭空新增记录）；而且**只补空字段** —— 已经有昵称/头像的目标绝不覆盖。

    返回 True = 真的写回了至少一个字段（日志里会打「已补齐目标资料：…」）。

    ★ v1.0.1：主流程改用 `_fill_target_identity()`（先停留 N 秒、按多来源读、头像限定在
      作者信息块内）。这个老函数**保留**，给别处/老测试兜底用。
    """
    nick = str(nickname or "").strip()
    avatar = _profile_owner_avatar(page)
    if not nick and not avatar:
        return False
    try:
        from .targets_store import TargetStore, sec_uid_from_url

        store = TargetStore(cfg, logger)
    except Exception as exc:  # noqa: BLE001
        logger.debug("打开目标账号库失败（跳过补齐）：%s", exc)
        return False
    # 依次拿"用户填的查询词 → 主页链接 → 主页链接里的 sec_uid"去目标库里找
    for key in (query, url, sec_uid_from_url(url or "")):
        if not key:
            continue
        try:
            if store.update_identity(str(key), nickname=nick, avatar=avatar):
                logger.info(
                    "已补齐目标资料：昵称=%s（%s）",
                    nick or "（没读到）",
                    "头像已保存" if avatar else "头像未取到",
                )
                return True
        except Exception as exc:  # noqa: BLE001
            logger.debug("补齐目标资料失败（忽略）：%s", exc)
    return False


# ============================================================
#  ★ v1.0.1（任务 23）：进目标主页 → 停留 10 秒 → 补齐昵称 + 头像
# ============================================================
#  用户原话：
#    「对于仅录入的抖音号的作品进行点赞收藏和评论等操作时，要顺便录入它们的昵称和头像
#      到目标账号库，可是现在这个出现错误，昵称没有录入，并且录入的头像是操作账号的头像，
#      请修改，可以在主页停留 10 秒来对目标账号库那些仅录入抖音号的目标账号进行
#      头像和昵称的录入。」
#
#  三件事：
#    ① **先停留**（actions.profile_fill_wait，默认 10 秒）等页面把作者资料渲染完，
#       这段等待走 interrupt.sleep_interruptible + stop_token → 点「停止运行」≤0.25 秒就停；
#    ② **多来源读昵称**：作者信息块里的头部文字 → document.title → meta 描述/og:title，
#       取第一个合格的非空值（不合格的会写明原因，绝不用"抖音-记录美好生活"这种通用标题冒充）；
#    ③ **头像只在作者信息块内取**，并把"操作账号自己的头像"（页面导航栏基准 + 我们自己
#       账号库里所有账号的头像）按文件指纹排除掉。
#  补资料失败只记日志，绝不影响点赞/收藏/评论主流程（只有 RunAborted 原样上抛）。
DEFAULT_PROFILE_FILL_WAIT = 10.0

#: v1.0.33：轮询间隔（秒）—— 每 0.5 秒读一次作者资料，读到就停
PROFILE_IDENTITY_POLL_INTERVAL = 0.5


def _fmt_wait(seconds: float) -> str:
    """10.0 → '10'，5.5 → '5.5'（日志里好看点）。"""
    try:
        f = float(seconds)
    except (TypeError, ValueError):
        return str(seconds)
    return str(int(f)) if abs(f - int(f)) < 1e-9 else f"{f:g}"


def _self_identity_from_library(cfg, logger) -> tuple[list[str], list[str]]:
    """把我们**自己账号库**里的昵称/头像当作"操作账号基准"（只用于排除，绝不写进目标库）。"""
    names: list[str] = []
    avatars: list[str] = []
    if cfg is None:
        return names, avatars
    try:
        from .accounts_store import AccountStore

        for acc in AccountStore(cfg, logger).list():
            nick = str(getattr(acc, "nickname", "") or "").strip()
            av = str(getattr(acc, "avatar", "") or "").strip()
            if nick:
                names.append(nick)
            if av:
                avatars.append(av)
    except Exception as exc:  # noqa: BLE001 - 账号库读不到不影响主流程
        if logger is not None:
            logger.debug("读账号库基准失败（忽略）：%s", exc)
    return names, avatars


def _clean_profile_nick(raw: str) -> str:
    """昵称清洗：去首尾空白 / 去 @ / 去「的抖音」「的主页」「- 抖音」这类后缀。"""
    t = re.sub(r"[\u200b\u200c\u200d\ufeff]", "", str(raw or ""))
    t = re.sub(r"\s+", " ", t).strip()
    t = t.lstrip("@").strip()
    t = re.sub(r"的抖音号$", "", t)
    t = re.sub(r"的抖音$", "", t)
    t = re.sub(r"的主页$", "", t)
    t = re.sub(r"\s*[-|｜]\s*抖音.*$", "", t).strip()
    t = t.lstrip("@").strip()
    if len(t) > 30:
        t = t[:30].strip()
    return t


def _self_keys(names: list[str], avatars: list[str]) -> tuple[set[str], set[str]]:
    from .targets_store import avatar_key

    name_set = {re.sub(r"\s+", "", n).lstrip("@").lower() for n in names if str(n or "").strip()}
    av_set = {avatar_key(u) for u in avatars if avatar_key(u)}
    return name_set, av_set


def read_profile_identity(page, cfg=None, logger=None) -> dict:
    """一次 evaluate 读回作者资料（昵称 + 来源 + 头像 + 没取到的原因）。

    返回 dict；页面/JS 出问题时返回 {}（调用方按"什么都没读到"处理）。
    """
    if page is None:
        return {}
    names, avatars = _self_identity_from_library(cfg, logger)
    try:
        info = S.eval_js(page, S.PROFILE_IDENTITY_JS, {"self_names": names, "self_avatars": avatars}, logger=logger)
    except Exception as exc:  # noqa: BLE001
        if type(exc).__name__ == "RunAborted":
            raise                      # ★ 点「停止运行」要能秒停，不能被这里吞掉
        if logger is not None:
            logger.debug("读作者资料失败（忽略）：%s", exc)
        return {}
    if isinstance(info, str):          # 兼容"只回一个昵称字符串"的老页面/假页面
        return {"name": info.strip(), "name_source": "头部"}
    if not isinstance(info, dict):
        return {}
    return info


def _fill_target_identity(
    cfg, logger, humanizer, query: str, url: str, page, nickname_hint: str = ""
) -> str:
    """★ v1.0.1：在目标主页**停留 N 秒**后，把作者本人的昵称/头像补进目标账号库。

    只补空字段（已有真昵称/真头像绝不覆盖）；只有"占位昵称 = 抖音号"和
    "头像其实是操作账号自己的"这两种由本 bug 造成的情况会被修正。

    返回：最终确定的昵称（一个字都没读到时返回 nickname_hint）。
    """
    stop_token = getattr(humanizer, "stop_token", None) if humanizer is not None else None
    wait = DEFAULT_PROFILE_FILL_WAIT
    try:
        wait = float(getattr(getattr(cfg, "actions", None), "profile_fill_wait", DEFAULT_PROFILE_FILL_WAIT))
    except (TypeError, ValueError):
        wait = DEFAULT_PROFILE_FILL_WAIT
    wait = max(0.0, wait)

    # ---------- ⓪ v1.0.33：必须在目标主页（/user/）上读，否则先导航过去 ----------
    if page is not None:
        try:
            cur = str(getattr(page, "url", "") or "")
        except Exception:  # noqa: BLE001
            cur = ""
        if url and "/user/" not in cur:
            logger.info("当前不在目标主页（%s）→ 先导航到 %s 再读资料", cur[:70] or "?", url[:70])
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=30000)
            except Exception as exc:  # noqa: BLE001
                if type(exc).__name__ == "RunAborted":
                    raise
                logger.debug("导航到目标主页失败（继续尝试读）：%s", exc)

    # ---------- ① v1.0.33：轮询读取（每 0.5 秒一次，读到就停，最多等 wait 秒）----------
    #  教训：固定 sleep(10) 后只读一次 → 页面骨架先出来、作者资料晚到就会读空，
    #  表现就是"时好时坏"。改成轮询 + 提前退出：昵称一出来就尽快往下走。
    started = time.monotonic()
    deadline = started + wait
    polls = 0
    info: dict = {}
    interval = PROFILE_IDENTITY_POLL_INTERVAL
    while True:
        info = read_profile_identity(page, cfg, logger)
        polls += 1
        nick_probe = _clean_profile_nick(info.get("name") or "")
        avatar_probe = str(info.get("avatar") or "").strip()
        if nick_probe and avatar_probe:
            break                                   # 都拿到了 → 立刻停
        if nick_probe and (time.monotonic() - started) >= min(2.0, wait):
            break                                   # 昵称有了、头像再等一会儿还没有 → 不再拖
        if time.monotonic() >= deadline:
            break
        sleep_interruptible(interval, stop_token)   # ★ 可中断：点停止最多 0.25 秒就抛 RunAborted
    read_seconds = time.monotonic() - started
    logger.info("资料读取：轮询 %d 次，耗时 %.1f 秒（昵称=%s，头像=%s）",
                polls, read_seconds,
                "有" if _clean_profile_nick(info.get("name") or "") else "无",
                "有" if str(info.get("avatar") or "").strip() else "无")
    self_names_hint = list(info.get("self_names") or [])
    self_avatars_hint = list(info.get("self_avatars") or [])
    lib_names, lib_avatars = _self_identity_from_library(cfg, logger)
    name_set, av_set = _self_keys(
        [str(x) for x in self_names_hint] + lib_names,
        [str(x) for x in self_avatars_hint] + lib_avatars,
    )

    nick = _clean_profile_nick(info.get("name") or "")
    source = str(info.get("name_source") or "").strip()
    if nick and re.sub(r"\s+", "", nick).lstrip("@").lower() in name_set:
        logger.warning("读到的主页昵称「%s」和操作账号自己的昵称一样 → 丢弃（绝不写进目标库）", nick)
        nick, source = "", ""

    hint = _clean_profile_nick(nickname_hint)
    if not nick and hint:
        nick, source = hint, "搜索卡片"
    if not nick and hint and re.sub(r"\s+", "", hint).lower() in name_set:
        nick, source = "", ""

    avatar = str(info.get("avatar") or "").strip()
    if avatar and not re.match(r"^https?://", avatar, re.I):
        logger.debug("头像不是 http(s) 绝对地址 → 丢弃：%s", avatar[:80])
        avatar = ""
    if avatar:
        from .targets_store import avatar_key, placeholder_avatar_reason

        ph = placeholder_avatar_reason(avatar)
        if ph:
            # ★ v1.0.1：表情图/平台素材图绝不是作者头像（实测过 twemoji 那种）
            logger.info("读到的头像像是%s → 丢弃：%s", ph, avatar[:70])
            avatar = ""
        elif avatar_key(avatar) in av_set:
            logger.info("读到的头像和操作账号自己的头像是同一个（%s）→ 丢弃", avatar[:60])
            avatar = ""

    # ---------- ② 写（只补空字段；占位昵称/错头像按 update_identity 的例外修正）----------
    wrote = False
    if nick or avatar:
        try:
            from .targets_store import TargetStore, sec_uid_from_url

            store = TargetStore(cfg, logger)
            for key in (query, url, sec_uid_from_url(url or "")):
                if not key:
                    continue
                if store.update_identity(str(key), nickname=nick, avatar=avatar, self_avatar_keys=av_set):
                    wrote = True
                    break
        except Exception as exc:  # noqa: BLE001
            if type(exc).__name__ == "RunAborted":
                raise
            logger.debug("补齐目标资料失败（忽略，不影响主流程）：%s", exc)

    # ---------- ③ 日志（v1.0.33：一行说清"目标 / 昵称 / 来源 / 耗时 / 头像/原因"）----------
    target_note = str(query or "").strip() or str(url or "").strip()[:60] or "?"
    if avatar:
        av_note = "OK"
    else:
        av_note = "失败(%s)" % (str(info.get("avatar_reason") or "").strip() or "作者信息块里没取到图片")
    if nick:
        nick_note = "昵称=%s（来源=%s）" % (nick, source or "未知")
    else:
        nick_note = "昵称=没取到(%s)" % (
            str(info.get("name_reason") or "").strip() or "头部/标题/描述都没读到")
    if wrote:
        logger.info("补资料：目标%s %s，耗时 %.1f 秒｜头像=%s",
                    target_note, nick_note, read_seconds, av_note)
    elif not nick and not avatar:
        logger.warning("补资料：目标%s %s，耗时 %.1f 秒｜头像=%s",
                       target_note, nick_note, read_seconds, av_note)
    else:
        logger.info("补资料：目标%s %s，耗时 %.1f 秒｜头像=%s（目标库里没这条 / 没有可补的空字段）",
                    target_note, nick_note, read_seconds, av_note)
    return nick or hint


def _handle_search_captcha(page, logger, humanizer, cfg=None) -> bool:
    """搜索时弹出滑动/图形验证码 → 强制把浏览器窗口弹到最前，提醒人工过验证。

    验证码挡着的时候页面抓不到任何用户卡片；点一下「用户」再点回「综合」，
    验证码通常就会露出来。返回 True 表示"检测到并提醒过了"。

    ★ v1.5.7（任务 21）：等待秒数改用配置 actions.captcha_wait_seconds（默认 120，
      0 = 不等待）；等待期间**页面不关、不做任何点击/滑动**，并且**每 0.5 秒**看一眼
      验证码消失没有（以前是 3~4 秒看一眼、写死 120 秒）。
    """
    # ★ 判定要"严"：以前只匹配「验证码」三个字，结果页面上正常的
    #   “验证码登录 / 接收短信验证码”等字样也会被误判成验证码，
    #   于是你明明过了验证，程序还每隔几秒弹一次提醒。
    #   现在改为：必须有**可见的、有实际尺寸的**验证码容器，
    #   或者出现只会出现在验证挑战里的整句提示。
    js = """() => {
        const visible = (el) => {
            if (!el) return false;
            const r = el.getBoundingClientRect();
            if (r.width < 120 || r.height < 80) return false;      // 要有实际大小
            const st = getComputedStyle(el);
            if (st.display === 'none' || st.visibility === 'hidden' || st.opacity === '0') return false;
            return true;
        };
        const boxes = [
            '#captcha_container', '.captcha_verify_container',
            '[class*="captcha_verify"]', '[class*="captcha-verify"]',
            '[class*="captcha_container"]', '[class*="slide-verify"]',
            '[class*="slider-verify"]', 'iframe[src*="captcha"]'
        ];
        for (const sel of boxes) {
            for (const el of Array.from(document.querySelectorAll(sel))) {
                if (visible(el)) return true;
            }
        }
        const t = ((document.body ? document.body.innerText : '') || '').replace(/\\s+/g, '');
        const phrases = ['拖动滑块', '滑动以完成验证', '请完成安全验证', '拖动下方滑块',
                         '完成拼图', '按住滑块', '拖动滑块完成拼图', '请完成下方验证'];
        return phrases.some((p) => t.indexOf(p) >= 0);
    }"""
    try:
        hit = bool(S.eval_js(page, js, logger=logger))
    except Exception as exc:  # noqa: BLE001
        # ★ v1.0.11：页面/浏览器已经关了 → 这里就不是"验证码"，交给上层存活判定处理
        from . import alive as _alive

        if _alive.is_page_gone(exc):
            logger.warning("搜索时页面/浏览器已关闭 → 跳过验证码等待（%s）", exc)
        hit = False
    if not hit:
        return False
    from .video import force_attention

    # ★ v1.5.7：等多久由 config.yaml 的 actions.captcha_wait_seconds 决定（默认 120，0=不等）
    wait = 120.0
    try:
        if cfg is not None:
            wait = float(getattr(cfg.actions, "captcha_wait_seconds", 120) or 0)
    except Exception:  # noqa: BLE001
        wait = 120.0
    wait = max(0.0, wait)

    if wait <= 0:
        logger.warning("搜索时弹出了滑动/图形验证码 —— 按配置（captcha_wait_seconds=0）不等待，这个目标先跳过")
        return True

    logger.warning("=" * 62)
    logger.warning("检测到验证码：请在浏览器窗口里手动输入（最多等 %.0f 秒，还剩 %.0f 秒）…", wait, wait)
    logger.warning("（页面保持原样不会关；等待期间程序不做任何点击/滑动）")
    logger.warning("=" * 62)
    force_attention(page, logger)
    stop_token = getattr(humanizer, "stop_token", None)
    from .interrupt import sleep_interruptible

    deadline = time.time() + wait
    last_log = 0.0
    from . import alive as _alive

    while True:
        if stop_token is not None:
            stop_token.check()      # 点「停止运行」→ 立刻退出等待
        left = deadline - time.time()
        if left <= 0:
            break
        # ★ v1.0.11：存活判定**优先于**求值 —— 页面/浏览器已经关掉就**立刻结束等待**，
        #   绝不再"每 0.5 秒求值一次"（这正是用户截图里
        #   `eval_js 求值异常：Target page, context or browser has been closed` 每秒刷屏的源）。
        if _alive.page_gone(page):
            logger.warning("验证码等待期间浏览器/页面已被关闭 → 结束等待"
                           "（交给长循环的存活判定去重新打开浏览器）")
            _reminimize_after_captcha(page, logger, "验证码等待结束（页面已关）")
            return True
        try:
            if not bool(S.eval_js(page, js, logger=logger)):
                logger.info("验证码已通过 → 继续搜索")
                _reminimize_after_captcha(page, logger, "验证码已通过")
                return True
        except Exception as exc:  # noqa: BLE001
            if _alive.is_page_gone(exc):
                logger.warning("验证码等待期间页面/浏览器已被关闭（%s）→ 结束等待", exc)
                _reminimize_after_captcha(page, logger, "验证码等待结束（页面已关）")
                return True
        now = time.time()
        if now - last_log >= 10.0:
            last_log = now
            logger.warning("检测到验证码：请在浏览器窗口里手动输入（最多等 %.0f 秒，还剩 %.0f 秒）…", wait, max(0.0, deadline - now))
        force_attention(page, logger)   # 反复置顶，避免被别的窗口盖住
        sleep_interruptible(min(0.5, max(0.0, deadline - time.time())), stop_token)
    logger.warning("等待 %.0f 秒仍未完成验证码 → 这个目标先跳过", wait)
    _reminimize_after_captcha(page, logger, "验证码等待超时")
    return True


def _reminimize_after_captcha(page, logger, why: str = "") -> bool:
    """★ v1.0.12：验证码处理完 → **自动重新最小化**（回到后台，除验证码外不再弹窗）。"""
    try:
        from . import focus as _focus

        sess = _focus.session_of_page(page)
        if sess is None:
            return False
        ok = _focus.enforce_minimized(sess, None, logger, reason=f"{why}：自动重新最小化")
        if ok:
            try:
                logger.info("验证码已处理完（%s）→ **窗口已自动重新最小化**（回到后台继续跑）", why)
            except Exception:  # noqa: BLE001
                pass
        return bool(ok)
    except Exception as exc:  # noqa: BLE001
        try:
            logger.debug("验证码后自动重新最小化失败（忽略）：%s", exc)
        except Exception:  # noqa: BLE001
            pass
        return False


# ============================================================
#  ★ 502（Bad Gateway）识别 + 刷新
# ------------------------------------------------------------
#  抖音网关会偶发 502（实测 search/xxx?type=user 最容易撞到）。
#  用户要求的策略：
#      出现 502 页面 → 刷新，最多 3 次；
#      刷满 3 次还是拿不到目标 → 抛 SearchUnavailable
#      （由 control 层重跑一次；第二次还是 502 → 给账号打「搜索不可用」标记）。
#
#  ★ 检测三路并用（任何一路命中就算 502），避免"页面确实是 502 却认不出来"：
#      ① page.on("response") 监听到的状态码（watch_responses 挂上）
#      ② page.goto(...) 返回的 response.status
#      ③ 页面标题 / 正文特征（502、Bad Gateway、很抱歉、页面无法访问、网络异常…）
# ============================================================
_502_CODES = (502, 503, 504)
_502_MAX_REFRESH = 3        # 用户要求：最多刷新 3 次
_STATUS_TTL = 90.0          # 状态码只在这段时间内算"当前这次导航的"

# 最近一次导航的响应状态（新的响应会覆盖它）
_last_status: dict = {"status": 0, "url": "", "ts": 0.0, "source": ""}
# 已经挂过监听的 page（弱引用：页面对象被回收后自动移除，避免误判新页面）
_watched_pages: weakref.WeakSet = weakref.WeakSet()

# 硬特征：命中就一定判定成 502 错误页
_HARD_502_RE = re.compile(
    r"(?:\b50[234]\b)|(?:bad\s*gateway)|(?:gateway\s*time-?out)|(?:service\s+temporarily\s+unavailable)",
    re.I,
)
# 软特征：错误页上常见的中文说法（只在"页面内容很少"时才判定，免得误伤正常页面）
_SOFT_502_RE = re.compile(
    r"很抱歉|页面无法访问|无法访问此页面|网络异常|服务暂时不可用|请稍后重试|页面走丢了|访问异常|加载失败"
)


def _status_of(response) -> int:
    """从 goto 的返回值 / response 对象里取 HTTP 状态码（取不到返回 0）。"""
    if response is None:
        return 0
    for attr in ("status", "status_code"):
        try:
            val = getattr(response, attr, None)
        except Exception:  # noqa: BLE001
            val = None
        if callable(val):
            try:
                val = val()
            except Exception:  # noqa: BLE001
                val = None
        try:
            if val is not None:
                return int(val)
        except Exception:  # noqa: BLE001
            continue
    return 0


def _url_of(response) -> str:
    try:
        return str(getattr(response, "url", "") or "")
    except Exception:  # noqa: BLE001
        return ""


def _remember_status(status: int, url: str = "", source: str = "") -> None:
    """记下最近一次导航响应状态码（is_502 的第 ① / ② 路都靠它）。"""
    try:
        _last_status.update(
            {"status": int(status or 0), "url": str(url or ""), "ts": time.time(), "source": str(source or "")}
        )
    except Exception:  # noqa: BLE001
        pass


def _on_response(response) -> None:
    """page.on("response") 的回调：记下导航响应状态。"""
    st = _status_of(response)
    if not st:
        return
    if st in _502_CODES:
        _remember_status(st, _url_of(response), "response")
        return
    # ★ 成功的**主文档导航**也要记：不然刷新成功后 _last_status 里还留着 502，
    #   页面明明好了却会一直被当成 502（会误刷、误标记账号）。
    try:
        req = getattr(response, "request", None)
        rtype = str(getattr(req, "resource_type", "") or "")
        is_nav = getattr(req, "is_navigation_request", None)
        if callable(is_nav):
            is_nav = is_nav()
        if rtype == "document" or is_nav:
            _remember_status(st, _url_of(response), "response")
    except Exception:  # noqa: BLE001
        return


def watch_responses(page) -> bool:
    """给页面挂一个响应监听（同一个 page 只挂一次）。"""
    if page is None:
        return False
    try:
        if page in _watched_pages:
            return False
    except TypeError:      # 不可哈希/不可弱引用（假页面/老版本 playwright）：不做去重
        pass
    try:
        page.on("response", _on_response)
    except Exception:  # noqa: BLE001
        return False
    try:
        _watched_pages.add(page)
    except TypeError:
        pass
    return True


def _page_error_probe(page) -> dict:
    """读页面标题 + 正文（用来判 502 特征）。"""
    if page is None:
        return {}
    js = r"""() => {
        const t = (document.body ? (document.body.innerText || '') : '');
        const flat = t.replace(/\s+/g, ' ').trim();
        return {title: (document.title || ''), text: flat.slice(0, 3000), textLen: flat.length};
    }"""
    try:
        info = S.eval_js(page, js) or {}
    except Exception:  # noqa: BLE001
        return {}
    return info if isinstance(info, dict) else {}


def looks_like_502_text(text: str, title: str = "") -> bool:
    """页面标题/正文像不像网关 502 错误页。"""
    t = str(text or "")
    ti = str(title or "")
    if _HARD_502_RE.search(ti) or _HARD_502_RE.search(t):
        return True
    # 中文错误页只在"页面内容很少"时才认（正常页面里出现"网络异常"字样很常见）
    if len(t) <= 1500 and _SOFT_502_RE.search(t):
        return True
    return bool(_SOFT_502_RE.search(ti))


def _same_page(page) -> bool:
    """记录里的那个 502 是不是**当前这个页面**的。

    ★ 状态码是模块级全局的：并行跑多个账号时，A 号撞了 502 不能让 B 号也被当成 502
      （否则 B 会被白白刷新，甚至被误标记「搜索不可用」）。
      比较时忽略查询串，避免 ?type=user 这种差别导致误判。
    """
    if page is None:
        return True
    try:
        now = str(getattr(page, "url", "") or "")
    except Exception:  # noqa: BLE001
        return True
    was = str(_last_status.get("url") or "")
    if not now or not was:
        return True          # 拿不到 URL 就不做这层判断（退回按状态码判定）
    cut = lambda u: u.split("?", 1)[0].split("#", 1)[0].rstrip("/")  # noqa: E731
    return cut(now) == cut(was)


def is_502(page=None, response=None) -> bool:
    """当前页面是不是 502（网关错误）。

    三路并用，任何一路命中就算：
      ① response（goto 返回值 / 监听回调）里的状态码
      ② 最近记录的状态码（_last_status，90 秒内有效、且是**当前页面**的、且页面没渲染出正常内容）
      ③ 页面标题/正文特征
    """
    st = _status_of(response)
    if st:
        _remember_status(st, _url_of(response), "goto")
    info = _page_error_probe(page) if page is not None else {}
    if info and looks_like_502_text(info.get("text") or "", info.get("title") or ""):
        return True
    last = int(_last_status.get("status") or 0)
    if last in _502_CODES and _same_page(page):
        fresh = (time.time() - float(_last_status.get("ts") or 0.0)) <= _STATUS_TTL
        # ★ 页面已经渲染出正常内容（正文够长）→ 这次 502 已经过去了，顺手把旧状态清掉
        if int(info.get("textLen") or 0) >= 1200:
            _remember_status(0, _last_status.get("url") or "", "healthy")
            return False
        if fresh:
            return True
    return False


def _looks_like_gateway_error(page) -> bool:
    """（旧名字，保留兼容）页面是不是网关的 502/504 错误页。"""
    return is_502(page)


def _refresh_search_page_after_502(page, url: str, logger, humanizer) -> bool:
    """刷新一次（reload 优先，失败就重新打开搜索页）。"""
    ok = False
    try:
        page.reload(wait_until="domcontentloaded")
        ok = True
    except Exception as exc:  # noqa: BLE001
        logger.debug("刷新页面失败，改用重新打开搜索页：%s", exc)
    if not ok:
        try:
            page.goto(url, wait_until="domcontentloaded")
            ok = True
        except Exception as exc:  # noqa: BLE001
            logger.debug("重新打开搜索页也失败：%s", exc)
    humanizer.sleep(3.0, 4.5)
    return ok


def _handle_502(page, url: str, logger, humanizer, state: dict) -> bool:
    """检测并处理 502：刷新，最多 _502_MAX_REFRESH 次。

    返回 True  = 现在页面不是 502（可以继续扫描）
    返回 False = 刷满 3 次仍然是 502（调用方应该抛 SearchUnavailable）
    state      = {"refreshes": int, "saw": bool}，跨多次调用累计
    """
    while is_502(page):
        state["saw"] = True
        done = int(state.get("refreshes") or 0)
        if done >= _502_MAX_REFRESH:
            logger.error("已经刷新 %d 次，搜索页仍然是 502（网关错误页面）", done)
            return False
        state["refreshes"] = done + 1
        logger.warning(
            "检测到 502（网关错误），第 %d 次刷新…（最多 %d 次）", state["refreshes"], _502_MAX_REFRESH
        )
        _refresh_search_page_after_502(page, url, logger, humanizer)
    return True


#: ★ v1.0.15（任务 D①）：外部关页重试的**上界**（用户口径：有界重试 2 次）
ENV_INTERRUPT_RETRIES = 2


def page_is_closed(page) -> bool:
    """这个页面是不是已经**被关掉**了（`is_closed()` 取不到时按 False 处理）。"""
    try:
        return bool(page.is_closed())
    except Exception:  # noqa: BLE001
        return False


def external_close_note(session, page) -> str:
    """★ v1.0.15（任务 D①）：读"这次关页是谁干的"证据（`close_by=…`）。

    用户报的证据链：`close_by=user_or_external`（外部关闭，不是本程序关的）。
    取值顺序：会话上的 `_close_by` 标记（`alive.close_by_tag`）→ 页面/上下文兜底。
    **没有标记就是外部关闭**（这正是用户截图里的那种）。
    """
    try:
        from . import alive as _alive
    except Exception:  # noqa: BLE001
        return ""
    for target in (session, page, getattr(session, "context", None),
                   getattr(page, "context", None)):
        if target is None:
            continue
        try:
            tag = str(_alive.close_by_tag(target, default="") or "").strip()
        except Exception:  # noqa: BLE001
            tag = ""
        if not tag:
            continue
        # 去重：`close_by_tag` 返回的原文可能已经带 `close_by=…` 前缀
        while tag.startswith("close_by="):
            tag = tag[len("close_by="):].strip()
        if tag:
            return f"close_by={tag}"
    return "close_by=user_or_external（外部关闭，不是本程序关的）"


def _note_page_closed(page, logger, state: dict, where: str, session=None) -> bool:
    """★ v1.0.15（任务 D①）：把"页面被关闭"记进 state（**不算"没搜到用户"**）。

    返回 True = 页面确实已经关掉（调用方应走"重新开页面 + 重搜"这条路）。
    """
    if not page_is_closed(page):
        return False
    note = external_close_note(session, page)
    state["closed"] = int(state.get("closed") or 0) + 1
    if note and not state.get("close_by"):
        state["close_by"] = note
    try:
        logger.warning("⚠ 搜索过程中页面已关闭（%s）→ 证据：%s → 不算「没搜到用户」，"
                       "会重新开页面再搜", where, note or "没读到 close_by 标记（当外部关闭处理）")
    except Exception:  # noqa: BLE001
        pass
    return True


def _open_search_url(page, url: str, logger, humanizer, state: dict) -> bool:
    """打开一个搜索页；遇到 502 就按策略刷新。返回 False = 刷满次数还是 502。"""
    # ★ v1.0.15（任务 D①）：页面已经关了 → 不再在死页面上求值（上层会重新开页面重搜）
    if _note_page_closed(page, logger, state, "打开搜索页前"):
        return False
    response = None
    try:
        response = page.goto(url, wait_until="domcontentloaded")
    except Exception as exc:  # noqa: BLE001
        if _note_page_closed(page, logger, state, "打开搜索页时"):
            return False
        logger.debug("打开搜索页失败：%s", exc)
    st = _status_of(response)
    if st:
        _remember_status(st, _url_of(response), "goto")
    humanizer.sleep(3.5, 5.0)
    return _handle_502(page, url, logger, humanizer, state)


def _reopen_for_retry(page, logger, humanizer, url_opener, search_url: str):
    """★ v1.0.15（任务 D①）：**重新开页面**（页面被外部关掉之后重搜用）。

    ★ v1.0.31（本轮·A）：**不再新开标签** —— 一律在"当前工作标签"里导航回去
    （用户硬要求：除验证码/点任务栏/Ctrl+Alt+D/扫码登录，窗口绝不出现；
    "绝不显示"优先于"窗口找得到"）。顺序（每一步失败都往下试，绝不抛异常出去）：
      ① `url_opener`（调用方给的"打开器"，★ v1.0.31 起它内部也是**同一标签导航**）；
      ② 页面还在就直接 `goto` 回搜索页；
      ③ 实在不行让 `focus.open_in_current_page()` 在这张 page 上导航（**不新建标签**）。
    返回可用的 page（拿不到返回 None）。
    """
    # ① 用调用方给的"打开器"能力（runner 传进来的；它内部已是同一标签导航）
    if url_opener is not None:
        try:
            newp = url_opener(search_url)
            # ★ v1.0.31：同一个标签时 newp 就是 page 本身，这也是正常结果
            if newp is not None and not page_is_closed(newp):
                logger.info("已重新开页面（同一标签导航）：%s", search_url)
                return newp
        except Exception as exc:  # noqa: BLE001
            logger.debug("重新开页面（同一标签导航）失败：%s", exc)
    # ② 老页面还在 → 直接导航回去
    if not page_is_closed(page):
        try:
            from . import focus as _focus_mod

            _focus_mod.navigate_same_tab(page, search_url, logger, reason="重新打开搜索页")
            humanizer.sleep(2.5, 4.0)
            logger.info("已重新开页面（同一标签页导航回搜索页）：%s", search_url)
            return page
        except Exception as exc:  # noqa: BLE001
            logger.debug("导航回搜索页失败：%s", exc)
    # ③ 兜底：在**当前标签**里导航（★ v1.0.31：绝不 ctx.new_page / 绝不新标签）
    try:
        from . import focus as _focus_mod

        newp = _focus_mod.open_in_current_page(page, search_url, logger,
                                                reason="重新打开搜索页（兜底）")
        if newp is not None and not page_is_closed(newp):
            humanizer.sleep(2.5, 4.0)
            logger.info("已重新开页面（同一标签导航·兜底）：%s", search_url)
            return newp
    except Exception as exc:  # noqa: BLE001
        logger.debug("同一标签导航兜底失败：%s", exc)
    logger.error("重新开页面失败（拿不到可用页面）→ 只能按环境中断处理")
    return None


def _search_candidates_once(page, urls: list, search_url: str, value: str,
                            logger, humanizer, state: dict) -> list:
    """★ v1.0.15（任务 D①）：**一轮完整搜索**（综合 → 用户 → 来回切换 3 轮），返回候选列表。

    这一段是 v1.0.14 就有的老逻辑，本次只是从 `open_target_profile` 里**原样搬出来**，
    再补上"页面被关掉 → 记进 state 并立刻返回空"（上层据此重开重搜，**不算没找到用户**）。
    """
    cands: list[dict] = []
    for attempt, url in enumerate(urls, 1):
        # ★ 502 策略：出现 502 → 刷新（最多 3 次）；刷满还是 502 → 抛 SearchUnavailable，
        #   由 control 层重跑一次 / 给账号打「搜索不可用」标记。
        if not _open_search_url(page, url, logger, humanizer, state):
            if _note_page_closed(page, logger, state, "打开搜索页后"):
                return []
            logger.error("搜索页打不开：连续刷满 %d 次仍然是 502（网关错误）", _502_MAX_REFRESH)
            raise _search_unavailable(value, state)
        # ★ 弹滑动验证码时页面抓不到东西 → 强制弹窗提醒人工处理
        if _handle_search_captcha(page, logger, humanizer):
            humanizer.sleep(2.0, 3.0)
        cands = _scan_search_with_retries(page, logger, humanizer, tab_click=(attempt == 2))
        if cands:
            logger.info("在%s标签页里找到 %d 个候选用户", "综合" if attempt == 1 else "用户", len(cands))
            break
        if _note_page_closed(page, logger, state, "扫搜索结果时"):
            return []
        # 页面是不是黑屏/空白？刷新一次再试
        try:
            blank = S.eval_js(page, S.PAGE_LOOKS_BLANK_JS, logger=logger) or {}
        except Exception:  # noqa: BLE001
            blank = {}
        if blank and int(blank.get("textLen") or 0) < 300:
            logger.warning("搜索页面像是空的/黑屏（文字只有 %s 字），刷新一次再试", blank.get("textLen"))
            try:
                page.reload(wait_until="domcontentloaded")
                humanizer.sleep(4.0, 5.5)
                # 刷新完先看是不是 502，是就按同一套策略继续刷（最多 3 次）
                if not _handle_502(page, url, logger, humanizer, state):
                    if _note_page_closed(page, logger, state, "刷新搜索页后"):
                        return []
                    raise _search_unavailable(value, state)
                cands = _scan_search_with_retries(page, logger, humanizer, tab_click=True)
                if cands:
                    break
            except SearchUnavailable:
                raise
            except Exception as exc:  # noqa: BLE001
                if _note_page_closed(page, logger, state, "刷新搜索页时"):
                    return []
                logger.debug("刷新搜索页失败：%s", exc)

    if not cands:
        # ★ 按用户反馈的实际情况做"综合 ↔ 用户"来回切换重试：
        #   「用户」页签经常黑屏/只出骨架屏，切回「综合」再切「用户」往往就出来了。
        for round_no in range(1, 4):
            if cands:
                break
            if _note_page_closed(page, logger, state, "切换标签重试前"):
                return []
            logger.warning("这一轮没扫到用户（第 %d 次重试）：切到「综合」再切回「用户」…", round_no)
            try:
                _click_tab_by_text(page, "综合", logger)
                humanizer.sleep(2.5, 4.0)
                cands = _scan_search_with_retries(page, logger, humanizer)
                if cands:
                    break
                _click_tab_by_text(page, "用户", logger)
                humanizer.sleep(2.5, 4.0)
                cands = _scan_search_with_retries(page, logger, humanizer)
                if cands:
                    break
                # 还不行就整页重来一次
                page.goto(search_url, wait_until="domcontentloaded")
                humanizer.sleep(3.0, 4.5)
                # 这一轮也可能撞到 502：同样按"刷新最多 3 次"处理
                if not _handle_502(page, search_url, logger, humanizer, state):
                    if _note_page_closed(page, logger, state, "整页重来后"):
                        return []
                    raise _search_unavailable(value, state)
                cands = _scan_search_with_retries(page, logger, humanizer)
            except SearchUnavailable:
                raise
            except Exception as exc:  # noqa: BLE001
                # ★ v1.0.15（任务 D①）：**"切换标签重试出错"里如果是页面被关掉 → 走环境中断**
                #   （用户报的日志顺序正是：点「综合」出错：页面已关闭 → 搜索页已关闭 → 切换标签重试出错）
                if _note_page_closed(page, logger, state, "切换标签重试时"):
                    return []
                logger.debug("切换标签重试出错：%s", exc)
        if cands:
            logger.info("来回切换标签后找到了 %d 个候选用户", len(cands))
    return cands


def _search_unavailable(value: str, state: dict) -> SearchUnavailable:
    """把"刷满 3 次还是 502"包装成可区分的异常。"""
    n = int(state.get("refreshes") or 0)
    return SearchUnavailable(
        f"搜索「{value}」时抖音返回 502（Bad Gateway），刷新 {n} 次后仍然拿不到目标",
        query=value,
        refreshes=n,
    )


def _environment_interrupted(value: str, state: dict) -> EnvironmentInterrupted:
    """★ v1.0.15（任务 D①）：把"页面被外部关闭（重开重搜 2 次仍然没成）"包装成可区分异常。"""
    by = str(state.get("close_by") or "")
    why = (f"搜索「{value}」期间页面被**外部**关闭（close_by={by or 'user_or_external'}，"
           f"共检测到 {int(state.get('closed') or 0)} 次），"
           f"重新开页面重搜 {int(state.get('env_retries') or 0)} 次仍然失败")
    return EnvironmentInterrupted(why, query=value, attempts=int(state.get("env_retries") or 0))


def _scan_search_with_retries(page, logger, humanizer, tab_click: bool = False, rounds: int = 10) -> list[dict]:
    """反复扫搜索结果；必要时点一下「用户」标签页、滚一下、再扫。

    ★ v1.0.11：页面/浏览器已经关掉 → **立刻停止**（不再一轮一轮地求值 + 记 DEBUG，
      这就是用户看到的"刷屏"之一）。
    """
    from . import alive as _alive

    cands: list[dict] = []
    clicked = False
    for i in range(rounds):
        if _alive.page_gone(page):
            logger.warning("搜索页已关闭 → 停止继续扫描（交给长循环的存活判定去重新打开浏览器）")
            break
        try:
            cands = S.eval_js(page, S.SCAN_SEARCH_USERS_JS, logger=logger) or []
        except Exception as exc:  # noqa: BLE001
            if _alive.is_page_gone(exc):
                logger.warning("搜索页/浏览器已关闭 → 停止继续扫描（%s）", exc)
                break
            logger.debug("扫描搜索结果失败：%s", exc)
        if cands:
            return cands
        if tab_click and not clicked and i >= 1:
            clicked = _click_users_tab(page, logger)
            humanizer.sleep(2.0, 3.0)
            continue
        if i in (2, 4, 6, 8):
            try:
                page.mouse.wheel(0, 520)
            except Exception:  # noqa: BLE001
                pass
        humanizer.sleep(1.4, 2.0)
    return cands


def _click_tab_by_text(page, text: str, logger) -> bool:
    """点搜索结果上方任意一个标签页（综合 / 视频 / 用户 / 直播）。

    用来"来回切换"逼出内容：用户页签经常黑屏，切回综合再切回来就出来了。
    """
    js = r"""
    (want) => {
      for (const el of Array.from(document.querySelectorAll('div, span, a, li, button'))) {
        const t = (el.textContent || '').trim();
        if (t !== want) continue;
        const r = el.getBoundingClientRect();
        if (r.width < 8 || r.height < 8) continue;
        if (r.top > 300) continue;          // 只在结果区上方的 tab 里找
        try { el.click(); } catch (e) { return { ok: false }; }
        return { ok: true, x: Math.round(r.x), y: Math.round(r.y) };
      }
      return { ok: false };
    }
    """
    try:
        res = S.eval_js(page, js, text, logger=logger) or {}
    except Exception as exc:  # noqa: BLE001
        logger.debug("点「%s」标签出错：%s", text, exc)
        return False
    if res.get("ok"):
        logger.debug("点了「%s」标签（%s,%s）", text, res.get("x"), res.get("y"))
        return True
    return False


def _click_users_tab(page, logger) -> bool:
    """点一下搜索结果上方的「用户」标签页（有时候 ?type=user 不生效，得手点）。"""
    js = r"""
    () => {
      for (const el of Array.from(document.querySelectorAll('div, span, a, li, button'))) {
        const t = (el.textContent || '').trim();
        if (t !== '用户') continue;
        const r = el.getBoundingClientRect();
        if (r.width < 8 || r.height < 8) continue;
        if (r.top > 300) continue;          // 只在结果区上方的 tab 里找
        try { el.click(); } catch (e) { return { ok: false }; }
        return { ok: true, x: Math.round(r.x), y: Math.round(r.y) };
      }
      return { ok: false };
    }
    """
    try:
        info = S.eval_js(page, js, logger=logger) or {}
    except Exception as exc:  # noqa: BLE001
        logger.debug("点「用户」标签页失败：%s", exc)
        return False
    if info.get("ok"):
        logger.info("已点开搜索结果里的「用户」标签页")
        return True
    return False


def open_target_profile(page, cfg, logger, humanizer, query: str, url_opener=None,
                        state_out: dict | None = None) -> tuple[str, str]:
    """按「抖音号 / 昵称 / 主页链接 / 短链」打开目标用户的主页，返回 (主页链接, 昵称)。

    ★ 搜索（抖音号 / 昵称）时的 502 策略：
        出现 502 → 刷新，最多 3 次；刷满 3 次还拿不到目标 → 抛 SearchUnavailable
        （普通"没搜到用户"仍然返回 ("", "")，两者不会混）。

    ★ v1.5.4（「推荐功能」）：url_opener 传进来时，**搜索到目标用户、点进主页这一步**
      改成用 url_opener(url) 打开（runner 会在**新标签页**里打开它），
      返回值多带一个被打开的页面；不传就还是老行为（当前标签页 goto，流程完全不变）。
    """
    kind, value = parse_target_query(query)
    watch_responses(page)      # ① 监听导航响应状态码（502 检测的第 1 路）
    if kind in ("url", "link"):
        logger.info("按链接直接打开：%s", value)
        # ★ v1.5.4（推荐功能）：直接用「主页链接 / 短链」时，进入主页这一步也走 url_opener
        #   （runner 会把它开在**新标签页**里）；没传就还是老行为：当前标签页 goto。
        target_page = page
        if url_opener is not None:
            try:
                opened = url_opener(value)
                if opened is not None:
                    target_page = opened
            except Exception as exc:  # noqa: BLE001
                logger.debug("在新标签页打开链接失败（改用当前标签页）：%s", exc)
                target_page = page
        if target_page is page:
            target_page.goto(value, wait_until="domcontentloaded")
        humanizer.sleep(3.5, 5.0)
        final = ""
        try:
            final = target_page.url or ""
        except Exception:  # noqa: BLE001
            final = ""
        if "/user/" in final:
            # 短链跳转后就是主页
            url = final.split("?")[0]
            name = _profile_owner_name(target_page)
            # ★ v1.0.1（任务 23）：停留 10 秒等资料渲染 → 补昵称/头像回目标账号库（只补空字段）
            name = _fill_target_identity(cfg, logger, humanizer, query, url, target_page, name) or name
            logger.info("已进入主页：%s（%s）", name or "?", url)
            return url, name
        # 打开的是作品链接：从页面里读作者主页
        info = current_video(target_page) or {}
        author_url = (info.get("author_url") or "").strip()
        if author_url:
            logger.info("这是作品链接，改去作者主页：%s", author_url)
            target_page.goto(author_url, wait_until="domcontentloaded")
            humanizer.sleep(3.0, 4.5)
            name = _profile_owner_name(target_page) or info.get("author", "")
            # ★ v1.0.1：作品链接 → 作者主页这条路也要补资料
            name = _fill_target_identity(
                cfg, logger, humanizer, query, author_url, target_page, name
            ) or name
            return author_url.split("?")[0], name
        if kind == "url":
            return value, _profile_owner_name(target_page)
        logger.error("这个链接打开后既不是主页也不是作品页：%s", final)
        return "", ""

    if not value:
        logger.error("没有填写要搜索的抖音号 / 昵称 / 主页链接")
        return "", ""

    # ★ 先走「综合」标签页（默认页），综合页一般都会带一个用户卡片；
    #   ?type=user 那个"用户"标签页偶尔会黑屏/渲染不出来（实测过）。
    logger.info("正在搜索用户：%s（先试综合，不行再切用户）", value)
    watch_responses(page)                      # ① 挂上响应监听：记录 502 状态码
    state = {"refreshes": 0, "saw": False}     # 502 处理的累计状态（刷新次数 / 是否见过 502）

    search_url = f"https://www.douyin.com/search/{quote(value)}"
    urls = [search_url, f"{search_url}?type=user"]

    # ★★★ v1.0.15（任务 D①）：**外部关页 = 环境中断，不是"没搜到用户"** ★★★
    #   用户报的现象（智能体分析）：`close_by=user_or_external` → 点「综合」出错：页面已关闭
    #   → 搜索页已关闭 → 切换标签重试出错 → 报"没找到任何用户"→ 跳过；
    #   **但该目标其实存在，前一次搜索就找到了**。
    #   口径：先**重新开页面 → 重新搜索**（有界重试 `ENV_INTERRUPT_RETRIES` 次）；
    #        仍然失败 → 抛 `EnvironmentInterrupted`（`环境中断（页面被外部关闭）`），
    #        **绝不**返回 ("", "")（那条路会被当成"没搜到用户"，目标还会被算成已处理）。
    for env_try in range(0, int(ENV_INTERRUPT_RETRIES) + 1):
        if env_try:
            state["env_retries"] = env_try
            logger.warning("=" * 62)
            logger.warning("⚠ 搜索「%s」时页面被外部关闭 → 重新开页面并重新搜索（第 %d/%d 次重试）",
                           value, env_try, int(ENV_INTERRUPT_RETRIES))
            logger.warning("=" * 62)
            page = _reopen_for_retry(page, logger, humanizer, url_opener, search_url)
            if page is None:
                break
            watch_responses(page)
        closed_before = int(state.get("closed") or 0)
        try:
            cands = _search_candidates_once(page, urls, search_url, value, logger, humanizer, state)
        except EnvironmentInterrupted:
            raise
        if cands:
            break
        # ★ **只有"这一轮真的是因为页面被关掉而中断"才重开重搜**：
        #   重开之后如果只是"没扫到用户"（页面正常但没结果），那是普通路径，不该再重开。
        if int(state.get("closed") or 0) > closed_before:
            state["env_gone"] = int(state.get("env_gone") or 0) + 1
            continue
        break

    if not cands and int(state.get("env_gone") or 0) > 0:
        logger.error("=" * 62)
        logger.error("环境中断（页面被外部关闭）：搜索「%s」重开重搜 %d 次仍然失败；"
                     "**这不是「没找到用户」**，该目标**不算已完成**，下一轮/补做时会重试",
                     value, int(state.get("env_retries") or 0))
        logger.error("   证据：%s", state.get("close_by") or "close_by=user_or_external（外部关闭）")
        logger.error("   建议：别在它工作时手动关那个 Chrome 窗口/标签页")
        logger.error("=" * 62)
        if isinstance(state_out, dict):
            # ★ 让 runner 也能区分"环境中断" vs "没搜到用户"（用户口径：不算已完成）
            state_out["interrupted"] = f"环境中断（页面被外部关闭）：close_by={state.get('close_by') or 'user_or_external'}"
            state_out["closed"] = int(state.get("closed") or 0)
            state_out["env_retries"] = int(state.get("env_retries") or 0)
        raise _environment_interrupted(value, state)

    if not cands:
        # 失败时把现场情况写进日志，方便定位
        try:
            diag = S.eval_js(page, """() => ({url: location.href, title: document.title,
 userLinks: document.querySelectorAll('a[href*="/user/"]').length,
 cards: document.querySelectorAll('[class*="search-result-card"]').length,
 text: (document.body ? document.body.innerText : '').replace(/\\s+/g,' ').slice(0, 200)})""",
                             logger=logger) or {}
        except Exception:  # noqa: BLE001
            diag = {}
        if state["saw"]:
            # ★ 这次搜索期间出现过 502：不能当成"这个人不存在"（那会走原来的空字符串路径），
            #   按用户要求判成「搜索不可用」→ 控制层重跑一次 / 第二次失败就标记账号。
            logger.error(
                "搜索「%s」期间出现过 502（已刷新 %d 次），最终仍没读到目标用户 → 判定为「搜索不可用」",
                value,
                state["refreshes"],
            )
            logger.error("现场：%s", diag)
            raise _search_unavailable(value, state)
        logger.error(
            "搜索「%s」没找到任何用户（已尝试：综合 → 用户 → 来回切换 3 轮）。现场：%s", value, diag
        )
        return "", ""

    # 优先选卡片文字里包含搜索词的那个（搜索结果卡片里会显示「抖音号：xxx」）

    # 优先选卡片文字里包含搜索词的那个（搜索结果卡片里会显示「抖音号：xxx」）
    best = None
    for c in cands:
        if value and value in (c.get("cardText") or ""):
            best = c
            logger.info(
                "匹配到：%s（卡片信息：%s）",
                _clean_card_name(c.get("name") or ""),
                (c.get("cardText") or "")[:60],
            )
            break
    if best is None:
        best = cands[0]
        logger.warning(
            "搜索结果里没有完全匹配「%s」的，先取第一个候选：%s（%s）",
            value,
            _clean_card_name(best.get("name") or ""),
            (best.get("cardText") or "")[:60],
        )

    target_page = page
    if url_opener is not None:
        # ★ v1.5.4：真的"点进主页"了 —— 交给 runner 在新标签页里打开（找不到新页会兜底 new_page）
        try:
            opened = url_opener(best["url"])
            if opened is not None:
                target_page = opened
        except Exception as exc:  # noqa: BLE001 - 新标签页失败就退回当前页，流程不断
            logger.debug("在新标签页打开主页失败（改用当前标签页）：%s", exc)
            target_page = page
    if target_page is page:
        target_page.goto(best["url"], wait_until="domcontentloaded")
    humanizer.sleep(3.0, 4.5)
    # 昵称优先用主页上的（搜索卡片里那段文字是"昵称+已关注+抖音号+粉丝数"拼起来的，很脏）
    name = _profile_owner_name(target_page) or _clean_card_name(best.get("name") or "")
    # ★ v1.0.1（任务 23）：搜索抖音号 → 进入用户主页这一步，先停留 10 秒等资料渲染，
    #   再把**作者本人**的昵称/头像补回目标账号库（"仅录了抖音号"的目标就是靠这一步补全的）
    name = _fill_target_identity(cfg, logger, humanizer, value, best["url"], target_page, name) or name
    logger.info("已进入主页：%s（%s）", name or "?", best["url"])
    return best["url"], name


def _clean_card_name(raw: str) -> str:
    """把搜索卡片里那串「昵称+已关注+抖音号: xxx+粉丝数」切成干净的昵称。"""
    t = (raw or "").strip()
    for kw in ("抖音号", "已关注", "粉丝", "获赞", "关注"):
        idx = t.find(kw)
        if idx > 0:
            t = t[:idx]
    return t.strip()[:40]


# ============================================================
#  下一条（max_videos > 1 时用）
# ============================================================
def go_next_video(page, humanizer, logger) -> bool:
    """点右侧的「下一个」箭头，翻到下一条作品。"""
    before = (current_video(page) or {}).get("aweme_id")
    from .interrupt import wait_for_interruptible

    for sel in ('[data-e2e="video-switch-next-arrow"]', '[data-e2e="video-switch-next-arrow"] *'):
        try:
            loc = page.locator(sel).first
            if not wait_for_interruptible(
                page, loc, timeout=2500, stop_token=getattr(humanizer, "stop_token", None),
                label="下一个作品按钮",
            ):
                continue
            humanizer.click(page, loc, label="下一个作品")
            break
        except Exception:  # noqa: BLE001
            continue
    else:
        logger.info("没找到「下一个作品」按钮")
        return False

    for _ in range(8):
        humanizer.sleep(1.2, 2.0)
        now = (current_video(page) or {}).get("aweme_id")
        if now and now != before:
            logger.info("已切换到下一条作品：%s", now)
            return True
    logger.info("切换后作品没变化（可能是最后一条了）")
    return False
