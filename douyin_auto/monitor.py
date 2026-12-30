"""★ v1.4.6「养号 + 新作品监测」：一个操作号盯住一个目标账号，循环养号。

用户原话：
    让一个操作号对一个目标账号的作品进行浏览，每浏览指定时间就退回大厅浏览指定时间，
    然后每半个小时检测一次那个目标账号是否有新作品发布；如果没有就继续重复上述的浏览操作；
    如果有，就对该目标账号的最新一个作品进行点赞收藏和评论，之后继续退回大厅浏览，
    然后一直重复这个过程。控制台可以设置这个功能是定时停止还是手动停止。

实现要点（复用现有能力，不另起炉灶）：
    · 找目标主页 / 扫作品   → feed.open_target_profile / feed.scan_profile_works
    · 点赞收藏评论          → video.VideoPage.do_like / do_collect / do_comment
    · 回大厅闲逛            → runner._lobby_wander
    · 评论三种来源          → runner._pick_comment_text（默认跟 comments.source 一致）
    · 502 / 登录失效 / 异常 → SearchUnavailable + 账号标记；单次异常只记日志、继续循环

每分钟都是"分钟级可配置"：browse_min/max、lobby_min/max、check_interval（默认 30 分钟）。
所有等待都切成 0.5~1.5 秒一轮 check() 停止令牌 → 点「⏹ 停止运行」是秒级中断。

★ v1.4.8「每轮最多浏览 N 条」：
    以前 _browse_works() 会把主页扫到的**全部**作品各停留 N 分钟（真机 43 条 → 5 分钟设置下一轮约 4 小时），
    "每 30 分钟查新作品"就名存实亡。现在每轮**最多浏览 browse_limit 条**（默认 5，取最新/最上面那几条），
    0 或空 = 不限（保持旧行为，一条不漏地看）。
    · 来源优先级：面板/智能体显式传入 > config.yaml 的 monitor.browse_limit（默认 5）。
    · 日志会写「本轮浏览 5/43 条（browse_limit=5）」，方便核对到底看了几条。
"""

from __future__ import annotations

import json
import logging
import random
import threading
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path

from . import comments as comments_mod
from . import feed
from . import runner as runner_mod
from . import stats as _stats
from .accounts_store import FLAG_NEED_CAPTCHA, FLAG_SEARCH_BLOCKED, flag_label
from .config import Config
from .control import RunAborted, StopToken
from .errors import SearchUnavailable
from .humanize import Humanizer
from .login import ensure_logged_in
from .state import StateStore
from .video import VideoPage

STATE_RELPATH = "data/monitor_state.json"   # 每个（操作号,目标）的上次检查时间 / 最新作品 id


# ============================================================
#  配置 / 状态
# ============================================================
@dataclass
class MonitorConfig:
    """一个监测任务的设置（分钟级）。"""

    account_id: str = ""                 # 操作号（干活的那个号）
    account_name: str = ""
    target_query: str = ""               # 目标账号：抖音号 / 主页链接 / 昵称
    target_label: str = ""
    browse_min_minutes: float = 3.0      # 浏览目标作品：下限（分钟）
    browse_max_minutes: float = 3.0      # 上限（分钟）
    lobby_min_minutes: float = 2.0       # 回大厅浏览：下限（分钟）
    lobby_max_minutes: float = 2.0       # 上限（分钟）
    check_interval_minutes: float = 30.0  # 每多少分钟检测一次新作品
    browse_limit: int = 5                # ★ v1.4.8 每轮最多浏览几条作品（0=不限；-1=跟随 config.yaml monitor.browse_limit）
    stop_mode: str = "manual"            # manual=手动停止 / timed=定时停止
    duration_minutes: float = 0.0        # 定时停止时的总时长（分钟）
    actions: list = field(default_factory=lambda: ["like", "collect", "comment"])

    def normalized(self) -> "MonitorConfig":
        """把值收进合理范围（界面上填错了也不会跑飞）。"""
        b_lo = _positive(self.browse_min_minutes, 3.0)
        b_hi = _positive(self.browse_max_minutes, b_lo)
        l_lo = _positive(self.lobby_min_minutes, 2.0)
        l_hi = _positive(self.lobby_max_minutes, l_lo)
        if b_hi < b_lo:
            b_lo, b_hi = b_hi, b_lo
        if l_hi < l_lo:
            l_lo, l_hi = l_hi, l_lo
        mode = str(self.stop_mode or "manual").strip().lower()
        if mode not in ("manual", "timed"):
            mode = "manual"
        acts = [a for a in (self.actions or []) if a in ("like", "collect", "comment")] or ["like", "collect", "comment"]
        return MonitorConfig(
            account_id=str(self.account_id or "").strip(),
            account_name=str(self.account_name or "").strip(),
            target_query=str(self.target_query or "").strip(),
            target_label=str(self.target_label or self.target_query or "").strip(),
            browse_min_minutes=b_lo,
            browse_max_minutes=b_hi,
            lobby_min_minutes=l_lo,
            lobby_max_minutes=l_hi,
            check_interval_minutes=max(1.0, _positive(self.check_interval_minutes, 30.0)),
            browse_limit=_limit_value(self.browse_limit, 5),
            stop_mode=mode,
            duration_minutes=max(0.0, float(self.duration_minutes or 0.0)),
            actions=acts,
        )

    def key(self) -> str:
        return f"{self.account_id}|{self.target_query}"


def _positive(value, default: float) -> float:
    try:
        v = float(value)
    except Exception:  # noqa: BLE001
        return float(default)
    return v if v > 0 else float(default)


def _limit_value(value, default: int = 5) -> int:
    """★ v1.4.8「每轮最多浏览 N 条」的取值规则。

    · 空 / 转不成数字 → 用 default（默认 5）
    · 0 → 0（**不限**，保持旧行为：主页扫到几条看几条）
    · 负数 → -1（= 跟随 config.yaml 的 monitor.browse_limit）
    """
    if value is None or (isinstance(value, str) and not value.strip()):
        return int(default)
    try:
        v = int(float(str(value).strip()))
    except Exception:  # noqa: BLE001
        return int(default)
    return -1 if v < 0 else v


def config_browse_limit(cfg) -> int:
    """读 config.yaml 里 monitor.browse_limit（默认 5；0 或留空 = 不限）。"""
    sec = getattr(cfg, "monitor", None)
    raw = getattr(sec, "browse_limit", 5) if sec is not None else 5
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return 0          # 空 = 不限（旧行为）
    v = _limit_value(raw, 5)
    return 5 if v < 0 else v


def resolve_browse_limit(cfg, value) -> int:
    """最终生效的 browse_limit：显式值（>=0）优先，-1/空 → 跟随 config.yaml。"""
    v = _limit_value(value, -1)
    return config_browse_limit(cfg) if v < 0 else v


def describe_browse_limit(limit: int) -> str:
    """给日志/界面用的一句话。"""
    return "不限（看全部）" if int(limit or 0) <= 0 else f"{int(limit)} 条"


@dataclass
class MonitorStatus:
    """运行中的实时状态（界面状态行 + 智能体 monitor(status) 都用它）。"""

    running: bool = False
    account_id: str = ""
    account_name: str = ""
    target: str = ""
    round: int = 0
    phase: str = ""                       # 正在干什么（中文，直接显示）
    last_check_ts: float = 0.0            # 上次检测"有没有新作品"的时间
    last_check_ago_min: float = -1.0
    latest_id: str = ""
    new_works: int = 0                    # 这次监测一共发现过几条新作品
    acted: list = field(default_factory=list)   # 最近几条"做了什么"
    started_at: float = 0.0
    stop_mode: str = "manual"
    duration_minutes: float = 0.0
    error: str = ""
    last_line: str = ""
    # ★ v1.5.7（任务 21）：正在等验证码时的状态行文案（`⏳ 等待验证码（还剩 XX 秒）`，空=不在等）
    captcha_waiting: str = ""

    def to_dict(self) -> dict:
        d = asdict(self)
        d["running_seconds"] = int(max(0.0, time.time() - self.started_at)) if self.started_at else 0
        return d


# ============================================================
#  状态持久化：data/monitor_state.json
# ============================================================
def state_path(cfg) -> Path:
    """记录文件路径（跟着配置目录走，测试时可以指到临时目录）。"""
    try:
        return cfg.abspath(STATE_RELPATH)
    except Exception:  # noqa: BLE001
        return Path(STATE_RELPATH)


def load_state(cfg) -> dict:
    p = state_path(cfg)
    try:
        if not p.exists():
            return {}
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def save_state(cfg, data: dict) -> None:
    p = state_path(cfg)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass


def get_entry(cfg, account_id: str, target_query: str) -> dict:
    """取某个（操作号,目标）组合的记录（没有就返回空 dict）。"""
    return dict(load_state(cfg).get(f"{account_id}|{target_query}") or {})


def update_entry(cfg, account_id: str, target_query: str, **fields) -> dict:
    """更新记录（重启软件后能接着监测：上次检查时间 + 最新作品 id 都在这里）。"""
    data = load_state(cfg)
    key = f"{account_id}|{target_query}"
    rec = dict(data.get(key) or {})
    rec.update(fields)
    rec["checked_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    data[key] = rec
    save_state(cfg, data)
    return rec


def remove_entry(cfg, account_id: str, target_query: str) -> None:
    data = load_state(cfg)
    if data.pop(f"{account_id}|{target_query}", None) is not None:
        save_state(cfg, data)


def all_entries(cfg) -> list[dict]:
    """给"状态面板"用：列出所有记录过的（操作号,目标）组合。"""
    out: list[dict] = []
    for key, rec in sorted(load_state(cfg).items()):
        aid, _, tq = key.partition("|")
        item = dict(rec or {})
        item["account_id"] = aid
        item["target_query"] = tq
        out.append(item)
    return out


# ============================================================
#  循环本体
# ============================================================
def _sleep_stoppable(secs: float, stop_token, logger=None, step: float = 0.8) -> None:
    """可中断的等待：切成 0.5~1.5 秒一轮 check()，点停止是秒级响应。"""
    end = time.time() + max(0.0, float(secs))
    while True:
        if stop_token is not None:
            stop_token.check()
        left = end - time.time()
        if left <= 0:
            return
        time.sleep(min(step + random.uniform(0.0, 0.7), left))


def _dismiss(page, cfg, logger, stop_token=None, humanizer=None) -> int:
    """养号监测里关掉抖音提示层（★ v1.5.2）—— 复用 runner.dismiss_popups 的统一入口。

    没有弹窗时完全静默；只有真关掉了才会打 `已关闭弹窗：「…」`。
    任何异常都被 runner.dismiss_popups 兜住（「停止运行」照原样抛 RunAborted）。
    """
    try:
        return runner_mod.dismiss_popups(page, cfg, logger, stop_token, humanizer)
    except RunAborted:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.debug("关弹窗时出错（忽略）：%s", exc)
        return 0


def _browse_works(page, cfg, logger, humanizer, stop_token, secs: float, works: list[dict],
                  limit: int = 0) -> None:
    """浏览目标账号的作品：每条停留 secs 分钟，逐条翻（只看，不互动）。

    ★ v1.4.8：每轮**最多浏览 limit 条**（从最新/最上面那几条开始，符合"看最新作品"的直觉）。
    limit <= 0 = 不限（把扫到的全部看完，旧行为）。

    用 video_dwell 那条路（_wait_gap：切段等待 + 轻轻滚动），保证长等待能秒停。
    """
    if secs <= 0:
        return
    all_works = list(works or [])
    total = len(all_works)
    n = int(limit or 0)
    todo = all_works[:n] if n > 0 else all_works
    shown = f"browse_limit={n}" if n > 0 else "browse_limit=0=不限"
    logger.info(
        "开始浏览目标账号的作品：本轮浏览 %d/%d 条（%s），每条停留 %.1f 分钟（只滑动，不点赞不收藏不评论）",
        len(todo), total, shown, secs / 60.0,
    )
    for i, w in enumerate(todo, 1):
        stop_token.check()
        aid = str(w.get("aweme_id") or "")
        url = str(w.get("url") or f"https://www.douyin.com/video/{aid}")
        logger.info("第 %d/%d 条作品：%s", i, len(todo), aid or url)
        try:
            page.goto(url, wait_until="domcontentloaded")
            humanizer.sleep(1.6, 2.8)
        except RunAborted:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.debug("打开作品 %s 失败（继续下一条）：%s", aid, exc)
            continue
        # ★ v1.5.2：打开作品后先关掉提示层，再开始"观看"停留
        _dismiss(page, cfg, logger, stop_token, humanizer)
        runner_mod._wait_gap(secs, "minute", logger, humanizer, stop_token, wheel=(60, 240), page=page)
        # ★ v1.5.2：浏览过程中也顺手清一次（没有弹窗时静默）
        _dismiss(page, cfg, logger, stop_token, humanizer)
    logger.info(
        "这一轮的作品浏览结束（共 %d 条，主页共扫到 %d 条，%s）",
        len(todo), total, shown,
    )


def _do_new_work_actions(
    page, context, cfg, logger, humanizer, store, video_box: dict, pool: list, target, actions,
    who: str = "", tgt: str = "",
) -> list[str]:
    """对新作品做「点赞 + 收藏 + 评论」（沿用现有的三个动作实现）。

    who : 干活的**操作号**昵称（写进账本 account 字段，数据面板的「操作号」那一列要用）
    tgt : 这次监测的**目标账号**（写进账本 target 字段，目标号侧跨操作号累加要用）
          ★ v1.5.1 修复：以前这里把目标作者当成 account 写进账本，
            导致数据面板「操作号」那一列显示的是目标昵称、目标号那一列又只算一次。
    """
    notes: list[str] = []
    video = video_box.get("video")
    if video is None or video.page is not page:
        old = video
        video = VideoPage(page, context, cfg, logger, humanizer)
        # ★ v1.5.7（任务 21）：换了页也要把控制层的验证码回调带过来 ——
        #   否则养号监测里弹验证码就没人打标记/等人工输入/自动清标记了
        try:
            video.inherit_captcha_callbacks(old)
        except Exception:  # noqa: BLE001
            pass
        video_box["video"] = video

    def _log(action: str) -> None:
        _stats.log_action(
            cfg,
            cfg.browser.artifact_tag or "",
            who or "",
            action,
            target.aweme_id,
            target.author or "",
            tgt,
        )

    # ★ v1.5.2：先关掉抖音提示层，再做动作（免得浮层挡住动作栏）
    _dismiss(page, cfg, logger, getattr(humanizer, "stop_token", None), humanizer)
    stop_token = getattr(humanizer, "stop_token", None)

    def _pre_wait(kind: str, label: str) -> None:
        """★ v1.5.2：做这个动作之前先观看 8~20 秒（配置里按秒/分钟可调）。

        没开这套（pre_wait_enabled=false）→ 回到老的
        「先停留看一会儿」（第一个动作前）/「两动作之间停一下」（后面的动作前）。
        """
        nonlocal first_wait
        was_first = first_wait
        first_wait = False
        if runner_mod._pre_action_wait(cfg, kind, page, logger, humanizer, stop_token, enabled=True):
            return
        if was_first:
            logger.info("先停留看一会儿这条新作品再动手…")
            humanizer.sleep(
                float(cfg.delays.watch_min),
                max(float(cfg.delays.watch_min), float(cfg.delays.watch_max)),
            )
        else:
            humanizer.sleep(float(cfg.delays.between_actions_min), float(cfg.delays.between_actions_max))

    first_wait = True
    if "like" in actions:
        _pre_wait("like", "点赞")
        res = video.do_like()
        store.mark_action(target.aweme_id, "like", res.ok, res.detail)
        store.save()
        if res.ok:
            _log("like")
        notes.append("点赞" + ("成功" if res.ok else f"失败（{res.detail}）"))
        logger.info("点赞：%s", res.line())

    if "collect" in actions:
        _pre_wait("collect", "收藏")
        res = video.do_collect()
        store.mark_action(target.aweme_id, "collect", res.ok, res.detail)
        store.save()
        if res.ok:
            _log("collect")
        notes.append("收藏" + ("成功" if res.ok else f"失败（{res.detail}）"))
        logger.info("收藏：%s", res.line())

    if "comment" in actions:
        _pre_wait("comment", "评论")
        text = ""
        try:
            text, how = runner_mod._pick_comment_text(cfg, logger, pool, store, target)
            logger.info(
                "评论来源=「%s」→ %s",
                comments_mod.SOURCE_LABELS.get(how, how),
                text or "（没挑到，本条跳过）",
            )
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
        store.mark_action(target.aweme_id, "comment", res.ok, res.detail)
        store.save()
        if res.ok:
            _log("comment")
        notes.append("评论" + ("成功" if res.ok else f"失败（{res.detail}）"))
        logger.info("评论：%s", res.line())
    return notes


def run_monitor(
    cfg,
    logger: logging.Logger,
    mon_cfg: MonitorConfig,
    stop_token=None,
    status: MonitorStatus | None = None,
    on_alert=None,
) -> int:
    """一个操作号对一个目标账号的「养号 + 新作品监测」循环（阻塞，放独立线程里跑）。

    返回退出码：0=定时/正常结束，2=前置条件不满足（登录失效等），130=被停止。
    """
    mc = mon_cfg.normalized()
    # ★ v1.4.8：browse_limit 没显式给（-1）就跟 config.yaml 的 monitor.browse_limit 走
    mc.browse_limit = resolve_browse_limit(cfg, mc.browse_limit)
    st = status if status is not None else MonitorStatus()
    st.account_id = mc.account_id
    st.account_name = mc.account_name
    st.target = mc.target_label or mc.target_query
    st.stop_mode = mc.stop_mode
    st.duration_minutes = mc.duration_minutes
    st.started_at = st.started_at or time.time()
    st.running = True

    def _say(text: str) -> None:
        st.last_line = text
        logger.info(text)

    def _alert(text: str) -> None:
        if on_alert is None:
            return
        try:
            on_alert(text)
        except Exception:  # noqa: BLE001
            pass

    # ---------- 评论素材库（和 runner.run 同样的前置检查）----------
    try:
        raw = comments_mod.load_comments(cfg.comments_file, cfg.comments.format)
        pool = comments_mod.filter_by_length(raw, cfg.comments.min_length, cfg.comments.max_length)
    except Exception as exc:  # noqa: BLE001
        st.error = f"读取评论素材库失败：{exc}"
        logger.error("读取评论素材库失败：%s", exc)
        st.running = False
        return 2
    if not pool:
        st.error = "评论素材库是空的（data/comments.txt）"
        logger.error("评论素材库 %s 里没有符合长度要求的内容", cfg.comments_file)
        st.running = False
        return 2
    logger.info(
        "养号监测启动：操作号=%s　目标=%s　浏览 %.1f~%.1f 分钟　每轮最多浏览 %s　大厅 %.1f~%.1f 分钟　每 %.0f 分钟查一次新作品　停止方式=%s",
        mc.account_name or mc.account_id, mc.target_label or mc.target_query,
        mc.browse_min_minutes, mc.browse_max_minutes,
        describe_browse_limit(mc.browse_limit),
        mc.lobby_min_minutes, mc.lobby_max_minutes,
        mc.check_interval_minutes,
        ("手动停止" if mc.stop_mode == "manual" else f"定时停止（{mc.duration_minutes:g} 分钟）"),
    )

    humanizer = Humanizer(cfg.delays, logger, random.Random(), stop_token=stop_token)
    store = StateStore(cfg.state_file, logger)
    # ---------- ★ v1.0.11：长循环的存活判定 + 有界恢复（窗口被关掉也能自己站起来）----------
    from . import alive as alive_mod
    from .interrupt import sleep_interruptible

    guard = alive_mod.Recovery(logger, mode_label="「养号监测」")
    session_box: dict = {"session": None}
    # ★ v1.0.12：可靠的存活判定（只在"浏览器断开 / 所有标签页都关了"时才算死；
    #   "标签页被关"和"窗口被最小化"都**不算**死）+ 纯 DOM 探测
    from .liveness import Liveness as _Liveness

    live = _Liveness(logger, mode_label="「养号监测」", interval=10.0,
                     unresponsive_after=10.0, probe_wait=20.0)
    guard.liveness = live
    # ★ v1.0.11：卡死看门狗（杀掉进程后 Playwright 的无超时调用会把线程卡住）
    #   ★ v1.0.12：只有在"连接还在但探测连续失败 ≥30 秒且没有正在恢复"时才允许动手
    watchdog = alive_mod.LoopWatchdog(
        logger, interval=5.0, session_getter=lambda: session_box.get("session"),
        liveness=live, recovery_guard=guard,
    )

    def _sync_session() -> None:
        """★ v1.0.12：把"当前工作页"引用更新到可靠的这一页（绝不拿已关闭的旧页判定）。"""
        sess = session_box.get("session")
        if sess is None:
            return
        cur = session_box.get("page")
        try:
            if cur is not None and cur.is_closed():
                cur = None
        except Exception:  # noqa: BLE001
            cur = None
        if cur is None:
            try:
                cand = getattr(sess, "page", None)
                if cand is not None and not cand.is_closed():
                    cur = cand
            except Exception:  # noqa: BLE001
                cur = None
        if cur is not None:
            session_box["page"] = cur
            live.set_session(sess)
            live.page = cur

    def _reopen_monitor() -> bool:
        """重新走一遍打开流程：窗口池重新开窗 → 登录态检查 → 回到抖音首页。"""
        if stop_token is not None and getattr(stop_token, "stopped", False):
            return False               # 已经在停了 → 不做恢复（别白折腾）
        old = session_box.get("session")
        try:
            from . import session_reuse as _sr

            _sr.discard(old, logger, reason="页面/浏览器已关闭 → 重新打开")
        except Exception as exc:  # noqa: BLE001
            logger.debug("摘掉失效会话失败（忽略）：%s", exc)
        try:
            if old is not None:
                alive_mod.mark_close_by(old, "recover_reopen")
                old.close()
        except Exception:  # noqa: BLE001
            pass
        try:
            from . import session_reuse as _sr2

            new_sess, _re = _sr2.acquire(cfg, logger, stop_token=stop_token)
        except Exception as exc:  # noqa: BLE001
            logger.warning("重新打开浏览器失败：%s", exc)
            return False
        try:
            np = new_sess.page
        except Exception:  # noqa: BLE001
            np = None
        if np is None:
            return False
        if not ensure_logged_in(np, cfg, logger, humanizer, stop_token=stop_token, allow_wait=False):
            logger.warning("重新打开浏览器后登录态已失效 → 这次恢复算失败")
            try:
                new_sess.close()
            except Exception:  # noqa: BLE001
                pass
            return False
        try:
            np.goto(cfg.login.url, wait_until="domcontentloaded")
        except Exception as exc:  # noqa: BLE001
            logger.debug("恢复后导航失败（忽略）：%s", exc)
        # ★ v1.0.12：恢复重开之后**最小化 + 复核**（窗口状态复核=minimized（恢复重开浏览器后））
        try:
            from . import focus as _focus

            _focus.minimize_window(new_sess, cfg, logger, where="恢复后，平时不抢焦点")
            _focus.reset_enforce_log()
            _focus.enforce_minimized(new_sess, cfg, logger, reason="恢复重开浏览器后")
        except Exception as exc:  # noqa: BLE001
            logger.debug("恢复后最小化窗口失败（忽略）：%s", exc)
        session_box["session"] = new_sess
        session_box["page"] = np
        session_box["video"] = None
        try:
            live.set_session(new_sess)      # ★ 存活判定器切到新会话（连续失败计数清零）
        except Exception:  # noqa: BLE001
            pass
        logger.info("浏览器已重新打开 → 继续「养号监测」（轮次/已检查状态全部保留）")
        return True
    # ---------- ★ v1.5.7（任务 21）：验证码 → 打标记 / 停页面等人工输入 / 过了自动清 ----------
    def _cap_acc():
        """这次监测的操作号（打/清「需要验证码」标记用）。"""
        try:
            return store.get(mc.account_id)
        except Exception:  # noqa: BLE001
            return None

    def _on_captcha(feature: str) -> None:
        """① 验证码一出现就**立刻**打标记（不等超时）。"""
        acc = _cap_acc()
        note = (
            f"账号「{mc.account_name or mc.account_id}」触发验证码（命中特征：{feature}），"
            "请在浏览器窗口里手动完成验证（最多等 "
            f"{int(getattr(cfg.actions, 'captcha_wait_seconds', 120) or 0)} 秒）；"
            "你过了验证标记会自动清除，超时才会中止"
        )
        try:
            if acc is not None:
                store.clear_flag(acc.id, FLAG_NEED_CAPTCHA)
                store.set_flag(
                    acc.id, FLAG_NEED_CAPTCHA,
                    f"检测到验证码（命中特征：{feature}）；已停在验证码页面等人工输入，完成验证后自动清除",
                )
        except Exception as exc:  # noqa: BLE001
            logger.debug("写「需要验证码」标记失败：%s", exc)
        logger.error(note)
        _alert("⚠️ " + note)

    def _on_captcha_passed(waited: float = 0.0) -> None:
        """③ 你过了验证 → 自动清标记，继续监测。"""
        acc = _cap_acc()
        try:
            if acc is not None:
                store.clear_flag(acc.id, FLAG_NEED_CAPTCHA)
        except Exception as exc:  # noqa: BLE001
            logger.debug("自动清「需要验证码」标记失败（忽略）：%s", exc)
        logger.info("验证码已通过 → 已自动清除「需要验证码」标记，继续该账号的任务（等了 %.0f 秒）", float(waited or 0))

    def _on_captcha_wait(note: str) -> None:
        """② 等待期间的状态行：`⏳ 等待验证码（还剩 XX 秒）`。"""
        st.captcha_waiting = str(note or "")

    def _on_captcha_timeout() -> None:
        """④ 等满没过 → 状态行恢复（标记保留）。"""
        st.captcha_waiting = ""

    entry = get_entry(cfg, mc.account_id, mc.target_query)
    known_id = str(entry.get("latest_id") or "")
    st.latest_id = known_id
    last_check = float(entry.get("last_check_ts") or 0.0)
    st.last_check_ts = last_check
    profile_url = str(entry.get("profile_url") or "")
    author_name = str(entry.get("author") or "")
    if known_id:
        logger.info("上次记录的最新作品 id=%s（重启后接着监测）", known_id)

    deadline = (time.time() + mc.duration_minutes * 60.0) if (mc.stop_mode == "timed" and mc.duration_minutes > 0) else 0.0
    # ★ v1.5.7：这里先建好「当前工作页」的盒子（登录成功后会放 VideoPage 进去，
    #   并挂上验证码回调；_do_new_work_actions 换页时会从它继承回调）
    video_box: dict = {}
    code = 0

    try:
        # ★ v1.0.7：养号监测也走**窗口池**（同一次运行里窗口全程复用，切目标只换标签，不关窗不开窗）
        from .session_reuse import browser_session as _browser_session

        with _browser_session(cfg, logger, stop_token=stop_token) as (_sess, _reused):
            session = _sess
            session_box["session"] = session
            page = session.page
            session_box["page"] = page
            if not ensure_logged_in(page, cfg, logger, humanizer, stop_token=stop_token, allow_wait=False):
                tip = f"⚠ 操作号「{mc.account_name or mc.account_id}」的登录态已失效，监测已停止（请在控制台点「＋ 登录新账号」重新扫码）"
                logger.error(tip)
                _alert(tip)
                st.error = "登录态失效，需要重新扫码登录"
                st.running = False
                return 2
            # ★ v1.0.7（用户要求 B）：登录确认后把窗口**最小化**（平时不抢焦点；
            #   只有遇到验证码才会恢复出来提醒你）
            try:
                from .focus import minimize_window

                minimize_window(session, cfg, logger, where="养号监测，平时不抢焦点")
            except Exception as exc:  # noqa: BLE001
                logger.debug("最小化窗口失败（忽略）：%s", exc)
            video0 = VideoPage(page, session.context, cfg, logger, humanizer)
            # ★ v1.5.7（任务 21）：养号监测也吃这套验证码回调（打标记/等待/自动清除）
            try:
                video0.on_captcha = _on_captcha
                video0.on_captcha_passed = _on_captcha_passed
                video0.on_captcha_wait = _on_captcha_wait
                video0.on_captcha_timeout = _on_captcha_timeout
            except Exception:  # noqa: BLE001
                pass
            video_box["video"] = video0
            me = video0.my_nickname() or mc.account_name
            st.account_name = me or mc.account_name
            logger.info("=" * 62)
            logger.info("养号监测使用账号：%s", me or "（没能确认）")
            logger.info("=" * 62)
            watchdog.start()          # ★ v1.0.11：长循环期间挂上卡死看门狗

            # ---------- 主循环 ----------
            while True:
                stop_token_check = stop_token.check if stop_token is not None else (lambda: None)
                stop_token_check()
                if deadline and time.time() >= deadline:
                    _say(f"⏱ 定时时间到（{mc.duration_minutes:g} 分钟），监测正常结束")
                    break

                st.round += 1
                round_no = st.round
                logger.info("=" * 62)
                logger.info("第 %d 轮：目标「%s」", round_no, mc.target_label or mc.target_query)
                logger.info("=" * 62)
                # ★ v1.0.12：**存活判定优先于求值**，而且判定用的是"浏览器断开 / 所有标签页都关了"
                #   这种可靠口径（"标签页被关"/"窗口最小化"都**不算**死）
                _sync_session()
                _alive_ok = True
                if session is not None:
                    _st = live.check(session_box.get("page"))
                    _alive_ok = bool(_st.get("alive"))
                    if not _alive_ok:
                        logger.warning("存活判定=已死（reason=%s）→ 交给有界恢复处理",
                                       str(_st.get("reason") or "原因未知"))
                    if _st.get("rebind") is not None:
                        session_box["page"] = _st["rebind"]
                        page = _st["rebind"]
                        try:
                            session.page = page
                        except Exception:  # noqa: BLE001
                            pass
                if _alive_ok:
                    _ok, _bye = True, ""
                else:
                    _ok, _bye = alive_mod.ensure_alive(
                        page, getattr(session, "context", None), session, logger=logger,
                        recovery=guard, reopen=_reopen_monitor,
                        sleep=lambda s: sleep_interruptible(s, stop_token=stop_token),
                        mode_label="「养号监测」", noun="轮", processed=st.round,
                        minutes=(time.time() - st.started_at) / 60.0 if st.started_at else 0.0,
                        where="monitor 主循环",
                    )
                if not _ok:
                    st.error = _bye
                    st.phase = "浏览器无法恢复，已干净结束"
                    code = 0            # ★ **不算"被停止"**（130 只留给用户点停止/Ctrl+C）
                    break
                if session_box.get("session") is not session:
                    session = session_box["session"]
                    page = session_box.get("page") or session.page
                    live.set_session(session)
                    logger.info("已切到重新打开的窗口继续监测（第 %d 轮）", round_no)
                # ★ v1.5.2：每轮开始先关掉抖音弹的提示层（「我知道了」那种），
                #   免得挡着后面的主页/作品操作。没有弹窗时完全静默。
                _dismiss(page, cfg, logger, stop_token, humanizer)

                # ---- ① 按间隔检测"有没有新作品" ----
                now = time.time()
                due = (now - last_check) >= mc.check_interval_minutes * 60.0 if last_check else True
                new_work = None
                try:
                    st.phase = "打开目标主页"
                    profile_url, author_name = feed.open_target_profile(
                        page, cfg, logger, humanizer, mc.target_query
                    )
                    if not profile_url:
                        st.phase = "目标主页没打开"
                        logger.warning("没能打开目标「%s」的主页（先回大厅浏览，等下一轮再试）", mc.target_query)
                    else:
                        st.phase = "浏览目标作品"
                        works = feed.scan_profile_works(page)
                        if not works:
                            logger.warning("目标主页上没扫到作品（页面结构可能变了；先回大厅浏览，等下一轮再试）")
                        latest = works[0] if works else {}
                        latest_id = str(latest.get("aweme_id") or "")
                        if latest_id:
                            st.latest_id = latest_id
                        if due:
                            last_check = now
                            st.last_check_ts = now
                            update_entry(
                                cfg, mc.account_id, mc.target_query,
                                latest_id=latest_id or known_id, last_check_ts=now,
                                profile_url=profile_url, author=author_name,
                            )
                            logger.info(
                                "新作品检测：当前最新 [%s]%s（上次记录 %s）",
                                latest_id or "?",
                                f" 标题={(latest.get('title') or '')[:30]}",
                                known_id or "（还没有记录）",
                            )
                            if not latest_id:
                                logger.warning("没读到最新作品 id，这次不算数，等下一轮再查")
                            elif not known_id:
                                # ★ 第一次监测：先记下当前最新作品，不操作（避免"一开就点赞收藏评论"）
                                known_id = latest_id
                                _say(f"✔ 第 {round_no} 轮：已记下当前最新作品 [{latest_id}]，之后有新的就点赞收藏评论")
                            elif latest_id == known_id:
                                _say(f"第 {round_no} 轮检查：没有新作品（最新还是 [{latest_id}]），继续养号")
                            else:
                                known_id = latest_id
                                st.new_works += 1
                                new_work = {"aweme_id": latest_id, "url": latest.get("url") or "", "title": latest.get("title") or ""}
                                _say(f"🔔 第 {round_no} 轮：发现新作品 [{latest_id}]，准备点赞收藏评论")
                        else:
                            logger.warning("没拿到目标主页的作品列表，本轮不做新作品判定")
                except RunAborted:
                    raise
                except SearchUnavailable as exc:
                    # ★ 502：本账号搜索不可用 → 打标记并停这个号（沿用现有机制）
                    st.phase = "搜索不可用（502）"
                    logger.error("=" * 62)
                    logger.error("目标「%s」搜索/主页连续撞到 502（网关错误）：%s", mc.target_query, exc)
                    try:
                        cfg_store = getattr(cfg, "_monitor_store", None)
                        if cfg_store is not None:
                            cfg_store.set_flag(
                                mc.account_id, FLAG_SEARCH_BLOCKED,
                                f"养号监测：连续 502，搜索不可用（{datetime.now():%Y-%m-%d %H:%M}）",
                            )
                    except Exception as exc2:  # noqa: BLE001
                        logger.debug("写「%s」标记失败：%s", flag_label(FLAG_SEARCH_BLOCKED), exc2)
                    logger.error(
                        "该操作号已被标记「%s」，监测停止；想恢复：控制台选中它 → 点「🔓 解除搜索限制」",
                        flag_label(FLAG_SEARCH_BLOCKED),
                    )
                    logger.error("=" * 62)
                    st.error = "搜索不可用（502），已停止监测并标记该操作号"
                    _alert(st.error)
                    code = 2
                    break
                except Exception as exc:  # noqa: BLE001
                    # ★ 页面结构变了 / 别的小毛病：只记日志，继续循环（不能因为一次异常就退出监测）
                    st.phase = "出错了，继续循环"
                    logger.warning("这一轮检测出错（记下来，继续循环）：%s", exc)
                    logger.debug("细节：", exc_info=True)

                stop_token_check()

                # ---- ② 有新作品 → 只对最新那一条做 点赞 + 收藏 + 评论 ----
                if new_work is not None:
                    try:
                        st.phase = "给新作品点赞收藏评论"
                        target = feed.VideoTarget(
                            aweme_id=new_work["aweme_id"],
                            url=new_work["url"] or f"https://www.douyin.com/video/{new_work['aweme_id']}",
                            author=author_name,
                            author_url=profile_url,
                            title=new_work.get("title") or "",
                            source="profile",
                            in_place=False,
                        )
                        logger.info("打开新作品：%s", target.describe())
                        page.goto(target.url, wait_until="domcontentloaded")
                        humanizer.sleep(2.5, 4.0)
                        try:
                            session.keep_single_page()
                            if session.page is not page:
                                page = session.page
                                video_box.pop("video", None)
                        except Exception as exc:  # noqa: BLE001
                            logger.debug("整理标签页失败（忽略）：%s", exc)
                        notes = _do_new_work_actions(
                            page, session.context, cfg, logger, humanizer, store, video_box, pool, target, mc.actions,
                            who=me or mc.account_name, tgt=mc.target_label or mc.target_query,
                        )
                        update_entry(
                            cfg, mc.account_id, mc.target_query,
                            latest_id=known_id, last_check_ts=last_check,
                            profile_url=profile_url, author=author_name,
                            last_action=f"[{known_id}] " + "、".join(notes),
                        )
                        st.acted.append(
                            f"{datetime.now():%H:%M} [{known_id}] " + "、".join(notes)
                        )
                        _say(f"✔ 第 {round_no} 轮：新作品 [{known_id}] 动作完成（{'、'.join(notes)}）")
                    except RunAborted:
                        raise
                    except Exception as exc:  # noqa: BLE001
                        st.phase = "新作品动作出错"
                        logger.warning("对新作品做动作时出错（继续循环）：%s", exc)
                        logger.debug("细节：", exc_info=True)

                stop_token_check()

                # ---- ③ 浏览目标账号的作品（每条停留 browse 分钟）----
                browse_secs = random.uniform(mc.browse_min_minutes, mc.browse_max_minutes) * 60.0
                try:
                    st.phase = "浏览目标作品"
                    latest_works = feed.scan_profile_works(page) if profile_url else []
                    if profile_url:
                        try:
                            page.goto(profile_url, wait_until="domcontentloaded")
                            humanizer.sleep(2.5, 4.0)
                            latest_works = feed.scan_profile_works(page) or latest_works
                        except RunAborted:
                            raise
                        except Exception as exc:  # noqa: BLE001
                            logger.debug("回目标主页失败（用上一次的列表）：%s", exc)
                    if latest_works:
                        _browse_works(page, cfg, logger, humanizer, stop_token, browse_secs,
                                      latest_works, mc.browse_limit)
                    else:
                        logger.info("没扫到作品，改为在本页停留 %.1f 分钟…", browse_secs / 60.0)
                        runner_mod._wait_gap(browse_secs, "minute", logger, humanizer, stop_token, wheel=(60, 240), page=page)
                except RunAborted:
                    raise
                except Exception as exc:  # noqa: BLE001
                    st.phase = "作品浏览出错"
                    logger.warning("浏览目标作品时出错（继续循环）：%s", exc)
                    logger.debug("细节：", exc_info=True)

                stop_token_check()

                # ---- ④ 退回大厅浏览 lobby 分钟 ----
                lobby_secs = random.uniform(mc.lobby_min_minutes, mc.lobby_max_minutes) * 60.0
                try:
                    st.phase = "回大厅浏览（推荐页）"
                    _lobby_for(page, logger, humanizer, stop_token, lobby_secs, mc, cfg)
                except RunAborted:
                    raise
                except Exception as exc:  # noqa: BLE001
                    st.phase = "大厅浏览出错"
                    logger.warning("大厅浏览出错（继续循环）：%s", exc)
                    logger.debug("细节：", exc_info=True)

                st.phase = "等待下一轮"

    except RunAborted:
        logger.warning("养号监测已按「停止」中断（进度已保存）")
        st.phase = "已停止"
        st.running = False
        return 130
    except SearchUnavailable as exc:
        logger.error("养号监测因搜索不可用（502）退出：%s", exc)
        st.error = f"搜索不可用（502）：{exc}"
        st.running = False
        return 2
    except Exception as exc:  # noqa: BLE001
        logger.exception("养号监测出错退出：%s", exc)
        st.error = str(exc)
        st.running = False
        return 1
    finally:
        try:
            watchdog.stop()           # ★ v1.0.11：模式结束 → 看门狗停下
        except Exception:  # noqa: BLE001
            pass

    st.phase = "已结束"
    st.running = False
    return code


def _lobby_for(page, logger, humanizer, stop_token, secs: float, mc: MonitorConfig, cfg=None) -> None:
    """★ v1.5.1 / ★ v1.0.5：养号监测里的「回大厅浏览」= **在推荐页刷视频**。

    ★ v1.0.5（用户已确认的口径）：把养号监测里原本"回大厅浏览"的那一段，
    改成**与主流程一致**：
        · 进**推荐页**（大厅左侧「推荐」）→ 每 `actions.recommend_scroll_seconds`
          （默认 30 秒）**向下滑一个视频** → **只刷不互动**（不点赞/不收藏/不评论）→
          时间到了继续下一步；
        · **复用主流程那一套函数**：`runner.open_lobby_recommend()` + `runner._wait_recommend()`
          （**不另写第二套**，所以日志里"推荐页：第 N 次向下滑动"也跟主流程一模一样）；
        · 整段可秒停（_wait_recommend 内部走 sleep_interruptible + stop_token）。
    """
    every = runner_mod._recommend_scroll_seconds(cfg) if cfg is not None else 30.0
    logger.info(
        "养号监测：在推荐页刷视频 %.1f 分钟（每 %.0f 秒滑一个，不互动）…",
        secs / 60.0, every,
    )
    logger.info("（退回大厅浏览**推荐页** %.1f 分钟：每 %.0f 秒滑动一次，不点赞不收藏不评论）",
                secs / 60.0, every)
    runner_mod.open_lobby_recommend(page, cfg, logger, humanizer)
    runner_mod._wait_recommend(page, cfg, logger, humanizer, secs, stop_token)
    logger.info("推荐页浏览结束，准备下一轮（目标：%s）", mc.target_label or mc.target_query)


# ============================================================
#  管理器：起 / 停 / 状态（界面和智能体共用）
# ============================================================
class MonitorManager:
    """同一时间只跑一个监测任务；负责起停、状态上报、每号独立日志文件。"""

    # 监测结束/需要提醒时回调（界面注入：弹提示；网页端可注入对话通知）
    notify = None

    def __init__(self, cfg, logger: logging.Logger, store, targets=None) -> None:
        self.cfg = cfg
        self.logger = logger
        self.store = store
        self.targets = targets
        self._lock = threading.RLock()
        self._thread: threading.Thread | None = None
        self.stop_token = StopToken()
        self.status = MonitorStatus()
        self.config: MonitorConfig | None = None

    # ---------- 起 ----------
    def start(self, mon_cfg: MonitorConfig, *, base_cfg=None, config_path: str = "") -> tuple[bool, str]:
        mc = mon_cfg.normalized()
        with self._lock:
            if self.status.running:
                return False, f"已经有一个养号监测在运行（{self.status.account_name} → {self.status.target}），先点「⏹ 停止」"
            if not mc.account_id:
                return False, "先选一个操作号（要在账号库里已登录的号）"
            if not mc.target_query:
                return False, "先填/选一个目标账号（抖音号、主页链接或昵称都行）"
            acc = None
            try:
                acc = self.store.get(mc.account_id)
            except Exception:  # noqa: BLE001
                acc = None
            if acc is None:
                return False, "找不到这个操作号（账号库可能被改过），重新选一个"
            mc.account_name = mc.account_name or acc.display_name()

            # 每个监测任务一个独立配置：浏览器资料目录 = 这个操作号的目录
            try:
                run_cfg = Config.load(config_path or self.cfg.source_path)
            except Exception:  # noqa: BLE001
                run_cfg = self.cfg
            run_cfg.browser.user_data_dir = str(acc.profile_dir)
            run_cfg.browser.artifact_tag = acc.id
            run_cfg.state.file = str(acc.state_file)
            # ★ v1.4.8：browse_limit 没显式给（-1/空）就跟 config.yaml 的 monitor.browse_limit
            mc.browse_limit = resolve_browse_limit(run_cfg, mc.browse_limit)
            # ★ 把账号库挂到配置上，循环里 502 时好打「搜索不可用」标记
            try:
                run_cfg._monitor_store = self.store
            except Exception:  # noqa: BLE001
                pass

            self.stop_token = StopToken(label=mc.account_name or mc.account_id)
            self.stop_token.logger = self.logger
            self.stop_token.account_id = mc.account_id
            self.stop_token.on_forced = self._release_slot
            st = MonitorStatus(
                running=True,
                account_id=mc.account_id,
                account_name=mc.account_name,
                target=mc.target_label or mc.target_query,
                started_at=time.time(),
                stop_mode=mc.stop_mode,
                duration_minutes=mc.duration_minutes,
                phase="启动中",
            )
            entry = get_entry(self.cfg, mc.account_id, mc.target_query)
            st.latest_id = str(entry.get("latest_id") or "")
            st.last_check_ts = float(entry.get("last_check_ts") or 0.0)
            self.status = st
            self.config = mc
            self._thread = threading.Thread(
                target=self._worker, args=(run_cfg, mc), name="douyin-monitor", daemon=True
            )
            self._thread.start()
        how = (
            "手动停止（一直跑到你点停止）"
            if mc.stop_mode == "manual"
            else f"定时停止（{mc.duration_minutes:g} 分钟后自动停）"
        )
        return True, (
            f"已开始养号监测：{mc.account_name} 盯「{mc.target_label or mc.target_query}」"
            f"（浏览 {mc.browse_min_minutes:g}~{mc.browse_max_minutes:g} 分钟，每轮最多 {describe_browse_limit(mc.browse_limit)} → "
            f"大厅 {mc.lobby_min_minutes:g}~{mc.lobby_max_minutes:g} 分钟，"
            f"每 {mc.check_interval_minutes:g} 分钟查一次新作品，{how}）"
        )

    def _release_slot(self, note: str = "") -> None:
        """★ v1.5.0：强制停止第 3 层 —— 监测线程卡住时由看门狗释放槽位。"""
        try:
            self.status.running = False
            self.status.phase = note or "停止（强制）"
            self.logger.error("养号监测已标记为「停止（强制）」，槽位已释放")
        except Exception as exc:  # noqa: BLE001
            self.logger.debug("释放监测槽位失败（忽略）：%s", exc)

    def _worker(self, run_cfg, mc: MonitorConfig) -> None:
        child = logging.getLogger(f"douyin_auto.monitor.{mc.account_id}")
        child.setLevel(logging.DEBUG)
        child.propagate = True
        file_handler: logging.FileHandler | None = None
        st = self.status
        # ★ v1.5.0：把监测线程登记到停止令牌，看门狗据此判断"线程退了没有"
        self.stop_token.thread = threading.current_thread()
        self.stop_token.logger = self.logger
        self.stop_token.on_forced = self._release_slot
        try:
            run_cfg.log_dir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            file_handler = logging.FileHandler(
                run_cfg.log_dir / f"monitor-{mc.account_id}-{stamp}.log", encoding="utf-8"
            )
            file_handler.setLevel(logging.DEBUG)
            file_handler.setFormatter(
                logging.Formatter("%(asctime)s | %(levelname)-7s | %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
            )
            child.addHandler(file_handler)
            code = run_monitor(
                run_cfg, child, mc,
                stop_token=self.stop_token,
                status=st,
                on_alert=self._notify,
            )
            if code == 0:
                st.phase = "已结束"
            elif code == 130:
                st.phase = "已停止"
            else:
                st.phase = st.error or "已结束（有错误）"
        except RunAborted:
            st.phase = "已停止"
        except Exception as exc:  # noqa: BLE001
            st.error = str(exc)
            st.phase = "出错停止"
            self.logger.exception("养号监测线程出错：%s", exc)
        finally:
            if file_handler is not None:
                child.removeHandler(file_handler)
                try:
                    file_handler.close()
                except Exception:  # noqa: BLE001
                    pass
            st.running = False
            try:
                self.store.mark_used(self.store.get(mc.account_id), "ok" if not st.error else "failed")
            except Exception:  # noqa: BLE001
                pass
            self._notify(f"养号监测结束：{st.account_name} → {st.target}（{st.phase}）")

    # ---------- 停 ----------
    def stop(self) -> tuple[bool, str]:
        """点「停止」：**立刻返回**，绝不 join（v1.5.0：老版本 join(15 秒) 会把界面卡住）。

        真正的收尾交给 control.StopToken 的强制停止看门狗：
        0.3 秒关浏览器上下文 → 1 秒按 profile 精确杀 Chrome → 3 秒标记强制停止。
        """
        with self._lock:
            if not self.status.running:
                return False, "当前没有养号监测在运行"
            self.status.phase = "正在强制停止…"
            self.stop_token.request_stop("收到「停止养号监测」")
        self.logger.warning("收到「停止养号监测」→ 已提升为强制停止（会立刻关闭该账号的浏览器）")
        return True, "已请求停止（强制）：正在关浏览器，最多 1~3 秒"

    # ---------- 状态 ----------
    def snapshot(self) -> dict:
        st = self.status
        if st.last_check_ts:
            st.last_check_ago_min = round(max(0.0, (time.time() - st.last_check_ts) / 60.0), 1)
        snap = st.to_dict()
        snap["config"] = asdict(self.config) if self.config is not None else None
        return snap

    def status_line(self) -> str:
        """界面状态行：运行中：第 N 轮，上次检查 x 分钟前，最新作品 id=…"""
        st = self.status
        if not st.started_at and not st.running:
            return "（没有在监测）"
        ago = "还没查过" if not st.last_check_ts else f"{(time.time() - st.last_check_ts) / 60.0:.0f} 分钟前"
        state = "运行中" if st.running else "已停止"
        return (
            f"{state}：第 {st.round} 轮　|　上次检查 {ago}　|　最新作品 id={st.latest_id or '（还没有）'}"
            f"　|　{st.phase}"
        )

    def _notify(self, text: str) -> None:
        if not text:
            return
        try:
            fn = getattr(self, "notify", None)
            if callable(fn):
                fn(text)
        except Exception as exc:  # noqa: BLE001
            self.logger.debug("推送通知失败：%s", exc)
