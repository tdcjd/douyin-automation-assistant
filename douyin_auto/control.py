"""运行控制：停止令牌 + 日志缓冲 + 运行管理器（给网页端用）。

网页端要能做到「点运行 → 跑起来 → 点停止 → 立刻中断 → 日志实时可见」，
所以这里提供三样东西：

    StopToken   停止令牌：所有 sleep / 步骤之间都会 check()，一点停止就抛 RunAborted
    LogBuffer   日志缓冲：把日志行收在内存里，网页端按序号增量拉取
    RunManager  运行管理器：管住"同一时间只能跑一个任务"，并暴露状态给网页
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from .accounts_store import (
    FLAG_LIKE_BLOCKED,
    FLAG_LOGIN_EXPIRED,
    FLAG_NEED_CAPTCHA,
    FLAG_SEARCH_BLOCKED,
    flag_label,
)
from .captcha_popup import CaptchaPopupScheduler
from .errors import EnvironmentInterrupted, SearchUnavailable


class RunAborted(Exception):
    """用户点了「停止运行」。"""


# ★ 内部退出码：连续两次搜索都撞 502 → 账号已被标记「搜索不可用」
#   （不是 runner 的退出码，只在本模块里用它区分"该给用户看什么话"）
CODE_SEARCH_BLOCKED = 4
# ★ v1.0.15（任务 D①）：**环境中断（页面被外部关闭）** → 该目标**不算已完成**，
#   不是"没找到用户"、也不给账号打任何标记（只是环境问题，重跑/补做即可）。
CODE_ENV_INTERRUPTED = 5


class StopToken:
    """停止令牌（v1.5.0：高优先级**强制停止**）。

    老版本只有协作式 check()：线程一旦卡在 Playwright 的阻塞调用里
    （page.wait_for_* / click / goto / 扫码登录等待循环 / 长睡眠），
    check() 就没机会跑 —— 用户看到的就是「点了停止运行，卡在那里停不下来」。

    现在 request_stop() 除了置位，还会**立刻**启动「强制停止看门狗」，一层层升级：

        第 1 层（0.3 秒）：关掉该任务的浏览器上下文。跨线程调用 context.close()
                          会让阻塞中的 Playwright 调用立刻抛错，把线程踢出来。
        第 2 层（1.0 秒）：按 `--user-data-dir` **完全相等** 匹配 → taskkill /PID x /T /F。
                          只杀本项目这个账号的 Chrome，绝不碰用户其它浏览器窗口。
        第 3 层（3.0 秒）：标记「停止（强制）」并释放任务槽位，其余账号不受影响。

    子令牌（child()）用于「只停某一个账号」：父令牌停了子令牌也停，反之不影响父令牌。
    """

    #: 第 1 层：**立刻**关浏览器上下文（跨线程 context.close()）
    FORCE_CLOSE_AFTER = 0.0
    #: 第 2 层：0.35 秒还没退（上下文没关掉），立刻按 profile 精确杀 Chrome
    #  （真机实测：跨线程 close 常常抛 greenlet 错误关不掉，所以不能等太久，
    #    否则"点停止 → 线程退出"会超过 1 秒）
    KILL_AFTER = 0.3
    #: 第 3 层：多少秒后直接标记「停止（强制）」并释放槽位
    MARK_FORCED_AFTER = 3.0

    def __init__(self, parent: "StopToken | None" = None, label: str = "", account_id: str = "") -> None:
        self._event = threading.Event()
        self._parent = parent
        self.label = label                 # 账号昵称（写日志用）
        self.account_id = account_id
        self.logger: logging.Logger | None = None
        self.thread: threading.Thread | None = None   # 工作线程（用于报"几秒内退出"）
        self.on_forced = None              # 第 3 层的回调（RunManager 用来释放槽位）
        self.forced = False                # 是否走到了第 3 层
        self.requested_at = 0.0
        self.request_reason = ""
        self._sessions: list[Any] = []     # 已注册的浏览器会话
        self._children: list["StopToken"] = []   # 子令牌（按账号分）
        self._lock = threading.RLock()
        self._watchdog: "_ForceStopWatchdog | None" = None

    # ---------- 状态 ----------
    @property
    def stopped(self) -> bool:
        if self._event.is_set():
            return True
        return self._parent is not None and self._parent.stopped

    @property
    def stop_requested(self) -> bool:
        """自己（不含父令牌）有没有被点过停止。"""
        return self._event.is_set()

    def check(self) -> None:
        if self.stopped:
            raise RunAborted(self.request_reason or "收到停止指令")

    # ---------- 子令牌 ----------
    def child(self, label: str = "", account_id: str = "") -> "StopToken":
        """派生一个子令牌：只停它 = 只停这一个账号；停父令牌 = 全部停。"""
        child = StopToken(parent=self, label=label, account_id=account_id)
        child.logger = self.logger
        with self._lock:
            self._children.append(child)
        return child

    def children(self) -> list["StopToken"]:
        with self._lock:
            return list(self._children)

    # ---------- 浏览器会话登记 ----------
    def register_session(self, session) -> None:
        """浏览器会话启动时登记进来，停止时好"立刻关掉它"。"""
        with self._lock:
            if session not in self._sessions:
                self._sessions.append(session)

    def unregister_session(self, session) -> None:
        with self._lock:
            try:
                self._sessions.remove(session)
            except ValueError:
                pass

    def open_sessions(self) -> list:
        """还开着的浏览器会话（已经关掉的不算）；含子令牌的会话。"""
        with self._lock:
            items = list(self._sessions)
        alive = []
        for s in items:
            try:
                if s.is_open():
                    alive.append(s)
            except Exception:  # noqa: BLE001
                continue
        for c in self.children():
            for s in c.open_sessions():
                if s not in alive:
                    alive.append(s)
        return alive

    def all_sessions(self) -> list:
        """登记过的全部浏览器会话（不管关没关）——第 2 层杀进程要用它；含子令牌的会话。"""
        with self._lock:
            items = list(self._sessions)
        for c in self.children():
            for s in c.all_sessions():
                if s not in items:
                    items.append(s)
        return items

    def session_labels(self) -> str:
        names = []
        for s in self.open_sessions() or list(self._sessions):
            try:
                names.append(s.stop_label())
            except Exception:  # noqa: BLE001
                names.append("?")
        return "、".join(dict.fromkeys(names)) or (self.label or "本任务")

    def thread_exited(self) -> bool:
        th = self.thread
        if th is None:
            return not self.open_sessions()
        return not th.is_alive()

    # ---------- 停止 ----------
    def request_stop(self, reason: str = "收到「停止运行」") -> None:
        """点「停止运行」调这里：置位 + 立刻启动强制停止看门狗（不阻塞调用方）。

        父令牌停 = 全部停：会一并把每个子令牌（每个账号）的看门狗也拉起来，
        这样并行的多个账号会**同时**被关掉浏览器。
        """
        with self._lock:
            first = not self._event.is_set()
            self._event.set()
            if first:
                self.requested_at = time.time()
                self.request_reason = reason
            children = list(self._children)
            if self._watchdog is not None and self._watchdog.is_alive():
                again = False
            else:
                again = True
            log = self.logger or logging.getLogger("douyin_auto")
            if again:
                try:
                    log.warning(
                        "%s（%s）→ 开始强制停止：先分片中断，0.3 秒未退出就关浏览器上下文",
                        reason, self.label or "本任务",
                    )
                except Exception:  # noqa: BLE001
                    pass
                self._watchdog = _ForceStopWatchdog(self)
                self._watchdog.start()
        # 子令牌各自起自己的看门狗（只负责自己那个账号的浏览器）
        for c in children:
            try:
                c.request_stop(reason)
            except Exception:  # noqa: BLE001
                pass

    def mark_forced(self, note: str = "") -> None:
        """第 3 层：标记「停止（强制）」并释放任务槽位。"""
        with self._lock:
            if self.forced:
                return
            self.forced = True
        cb = self.on_forced
        if cb is not None:
            try:
                cb(note)
            except Exception:  # noqa: BLE001
                pass


class _ForceStopWatchdog(threading.Thread):
    """强制停止看门狗：0.3 秒关上下文 → 1 秒杀 Chrome → 3 秒标记强制停止。"""

    def __init__(self, token: StopToken) -> None:
        super().__init__(name="douyin-force-stop", daemon=True)
        self.token = token
        self.t0 = token.requested_at or time.time()
        self.exit_at = 0.0          # 线程真正退出的时刻（相对 t0）——日志里报它才准
        self._watch_started = False

    # ---------- 工具 ----------
    def _log(self):
        return self.token.logger or logging.getLogger("douyin_auto")

    def _elapsed(self) -> float:
        return time.time() - self.t0

    def _start_exit_watcher(self) -> None:
        """单独盯"线程什么时候退的"，免得看门狗自己忙着杀进程时把时间记晚。"""
        if self._watch_started:
            return
        self._watch_started = True

        def _watch() -> None:
            end = time.time() + self.token.MARK_FORCED_AFTER + 10
            while time.time() < end:
                if self.token.thread_exited():
                    self.exit_at = time.time() - self.t0
                    return
                time.sleep(0.05)

        threading.Thread(target=_watch, name="douyin-exit-watch", daemon=True).start()

    def _exit_seconds(self, fallback: float) -> float:
        return self.exit_at or fallback

    def _close_contexts(self) -> None:
        """第 1 层：从**独立线程**关上下文，避免它自己也卡住拖住看门狗。"""
        sessions = self.token.open_sessions()
        if not sessions:
            return
        deadline = time.time() + 0.3
        for s in sessions:
            left = deadline - time.time()
            if left <= 0:
                return
            label = "?"
            try:
                label = s.stop_label()
            except Exception:  # noqa: BLE001
                pass
            done = threading.Event()

            def _closer(sess=s, ev=done):  # noqa: ANN001
                try:
                    sess.force_close()
                except Exception as exc:  # noqa: BLE001
                    try:
                        self._log().debug("强制关闭上下文出错（继续走第 2 层）：%s", exc)
                    except Exception:  # noqa: BLE001
                        pass
                finally:
                    ev.set()

            threading.Thread(target=_closer, name="douyin-force-close", daemon=True).start()
            if not done.wait(0.15):
                self._log().warning("关闭浏览器上下文响应较慢（%s），继续走下一层", label)

    def _kill_processes(self) -> bool:
        """第 2 层：按 profile 精确杀 Chrome 进程。返回是否真的杀过。"""
        from .prockill import kill_browsers_for_profile, pids_for_profile

        log = self._log()
        did = False
        for s in self.token.all_sessions():
            profile = ""
            try:
                profile = s.stop_profile()
            except Exception:  # noqa: BLE001
                profile = ""
            if not profile:
                log.warning("拿不到该任务的 profile 路径 → 不杀进程（宁可留着也不误杀用户其它浏览器）")
                continue
            pids = pids_for_profile(profile, log)
            if not pids:
                try:
                    s.mark_dead()   # 进程已经没了 → 认为它已经关了
                except Exception:  # noqa: BLE001
                    pass
                continue
            log.warning(
                "上下文关闭超时 → 强制结束 Chrome 进程（PID %s，profile=%s）",
                ", ".join(str(p) for p in pids),
                profile,
            )
            killed, _ = kill_browsers_for_profile(profile, log)
            if killed:
                did = True
                log.warning("已结束 %s 的浏览器进程：%s", self.token.label or "本任务", killed)
                try:
                    s.mark_dead()   # 让工作线程收尾时不要再等 Playwright 关驱动
                except Exception:  # noqa: BLE001
                    pass
        return did

    def _work_done(self) -> bool:
        """任务是不是已经收尾了？（注册了线程就看线程，没注册就看浏览器会话）"""
        th = self.token.thread
        if th is not None:
            return not th.is_alive()
        return not self.token.open_sessions()

    # ---------- 主循环 ----------
    def run(self) -> None:
        log = self._log()
        stage = 0
        nothing_left = False
        self._start_exit_watcher()
        while True:
            elapsed = self._elapsed()

            if self._work_done():
                if stage >= 1:
                    log.info("上下文已关闭，线程在 %.1f 秒内退出", self._exit_seconds(elapsed))
                else:
                    log.info("停止完成：任务在 %.1f 秒内自己退出了（浏览器已正常关闭）", self._exit_seconds(elapsed))
                return

            if stage == 0 and elapsed >= self.token.FORCE_CLOSE_AFTER:
                stage = 1
                if self.token.open_sessions():
                    log.warning("收到「停止运行」→ 立即关闭浏览器上下文（%s）", self.token.session_labels())
                    self._close_contexts()
                else:
                    log.info("任务已经离开浏览器阶段，正在等它自己收尾…")
                continue

            if stage == 1 and elapsed >= self.token.KILL_AFTER:
                stage = 2
                if not self._kill_processes():
                    nothing_left = True
                    log.info("浏览器进程已全部退出，只等线程收尾（%.1f 秒）", elapsed)
                continue

            if stage == 2 and elapsed >= self.token.MARK_FORCED_AFTER:
                stage = 3
                if nothing_left or not self.token.all_sessions():
                    log.warning(
                        "浏览器已全部关闭（%.1f 秒），线程仍在收尾；槽位会在它退出后释放", elapsed
                    )
                    return
                log.error(
                    "强制停止已升级到第 3 层（%.1f 秒仍未退出）→ 标记「停止（强制）」并释放槽位；"
                    "其它账号不受影响",
                    elapsed,
                )
                self.token.mark_forced("停止（强制）")
                return

            time.sleep(0.05)


class LogBuffer(logging.Handler):
    """把日志行收进内存，网页端按序号增量取走。"""

    def __init__(self, limit: int = 5000) -> None:
        super().__init__()
        self._lines: list[str] = []
        self._lock = threading.Lock()
        self._limit = limit
        self.total = 0  # 累计产出多少行（绝对序号）

    def emit(self, record: logging.LogRecord) -> None:
        try:
            line = self.format(record)
        except Exception:  # noqa: BLE001
            line = record.getMessage()
        with self._lock:
            self._lines.append(line)
            self.total += 1
            if len(self._lines) > self._limit:
                self._lines = self._lines[-self._limit :]

    def since(self, index: int) -> tuple[list[str], int]:
        """返回 (从 index 开始的新行, 新的总行数)。"""
        with self._lock:
            first = self.total - len(self._lines)
            if index < first:
                index = first
            return self._lines[index - first :], self.total

    def clear(self) -> None:
        with self._lock:
            self._lines = []


@dataclass
class RunState:
    running: bool = False
    mode: str = ""  # run | dry-run | login
    account_id: str = ""
    account_name: str = ""
    started_at: float = 0.0
    finished_at: float = 0.0
    result: str = ""  # ok | failed | stopped | error
    message: str = ""
    actions: list[str] = field(default_factory=list)
    progress: str = ""
    target: str = ""  # 指定目标模式时填的抖音号/链接
    parallel: bool = False
    max_parallel: int = 3
    # ★ v1.5.0：强制停止状态（界面显示「正在强制停止…」→「已停止（含强制关闭浏览器）」）
    stopping: bool = False
    forced: bool = False
    stop_note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "running": self.running,
            "mode": self.mode,
            "account_id": self.account_id,
            "account_name": self.account_name,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "result": self.result,
            "message": self.message,
            "actions": self.actions,
            "progress": self.progress,
            "target": self.target,
            "parallel": self.parallel,
            "max_parallel": self.max_parallel,
            "stopping": self.stopping,
            "forced": self.forced,
            "stop_note": self.stop_note,
        }


class _TaggedLogger(logging.LoggerAdapter):
    """给日志加个 [账号昵称] 前缀 —— 并行跑多个账号时能分清哪条是谁的。"""

    def process(self, msg, kwargs):
        tag = self.extra.get("tag") if self.extra else ""
        return (f"[{tag}] {msg}" if tag else msg), kwargs


class RunManager:
    """同一时间只允许一个任务在跑；负责起停和状态上报。"""

    # 任务/登录结束时回调，用来往网页对话里推一条通知（由 server 注入）
    notify = None

    def __init__(self, cfg, logger: logging.Logger, store, targets=None) -> None:
        self.cfg = cfg
        self.logger = logger
        self.store = store
        self.targets = targets  # 目标账号库（可能为 None）
        self.log_buffer = LogBuffer()
        self.log_buffer.setFormatter(
            logging.Formatter(fmt="%(asctime)s | %(levelname)-7s | %(message)s", datefmt="%H:%M:%S")
        )
        self.state = RunState()
        self.stop_token = StopToken()
        self._account_tokens: dict[str, StopToken] = {}   # ★ v1.5.0：按账号分令牌，支持"只停某一个"
        self._thread: threading.Thread | None = None
        self._lock = threading.RLock()  # 可重入：start() 内部会调用 start_batch()
        self.notify = None
        # ★ v1.5.4：账号登录态掉线时的提示语（控制台读它显示提示条）
        self.login_expired_hint = ""
        # ★ v1.5.5（任务 20）：评论弹验证码时的提示语（控制台读它显示提示条）
        self.captcha_hint = ""
        # ★ v1.5.7（任务 21）：正在等验证码时的**状态行**文案（`⏳ 等待验证码（还剩 XX 秒）`，空=不在等）
        self.captcha_waiting = ""
        # ★ v1.5.10（任务 22）：滑块验证码「强制弹窗」调度器 ——
        #   只弹**触发验证码的那个账号**：立刻 1 次，之后每 20 秒 1 次，满 3 次停；
        #   验证一过（on_captcha_passed）立刻停。真正的窗口由 app.py 注入的工厂来画
        #   （注入前=纯记账 + 日志，不解 GUI；命令行/无界面跑也不会炸）。
        self.captcha_popup = CaptchaPopupScheduler(cfg_provider=lambda: self.cfg, logger=self.logger)
        #: ★ v1.5.10：账号 id → 它当前的工作页（弹提醒时用它把浏览器窗口拉到前台）
        self.account_pages: dict[str, Any] = {}

    # ---------- ★ v1.5.10（任务 22）：记住"哪个账号用哪个浏览器页" ----------
    def register_page(self, account_id: str, page) -> None:
        """run_project 每建好一个工作页就报一次（弹提醒时要 page.bring_to_front()）。"""
        try:
            if account_id:
                self.account_pages[str(account_id)] = page
        except Exception:  # noqa: BLE001
            pass

    def page_of(self, account_id: str):
        """取某个账号当前的工作页（没有就返回 None）。"""
        try:
            return self.account_pages.get(str(account_id or ""))
        except Exception:  # noqa: BLE001
            return None

    def _captcha_popup_notify(self, account_id, name, feature, slider, run_logger=None) -> None:
        """★ v1.5.10（任务 22）：滑块验证码 → **只对这个账号**弹提醒 + 把它的窗口拉到前台。

        · 绝不阻塞自动化线程：调度器只记账 + 起一个 daemon 计时线程；
        · bring_to_front() 必须**在本线程**（自动化线程）里调 —— Playwright 的页面对象不能
          跨线程用，所以"命中当下"拉一次前台；后面每 20 秒的提醒由 Tk 置顶窗口负责提醒。
        """
        try:
            self.captcha_popup.notify(account_id, name, feature, logger=run_logger, slider=slider)
        except Exception as exc:  # noqa: BLE001
            if run_logger is not None:
                try:
                    run_logger.debug("弹滑块验证提醒失败（忽略）：%s", exc)
                except Exception:  # noqa: BLE001
                    pass
        try:
            from .video import force_attention

            force_attention(self.page_of(account_id), run_logger)
        except Exception:  # noqa: BLE001
            pass

    # ---------- ★ v1.5.0：停止令牌（强制停止）----------
    def _new_token(self, label: str = "", account_id: str = "") -> StopToken:
        """造一个接好日志和"释放槽位"回调的停止令牌。"""
        tok = StopToken(label=label, account_id=account_id)
        tok.logger = self.logger
        tok.on_forced = self._release_slot
        return tok

    # ---------- 起停 ----------
    def start(
        self,
        *,
        account_id: str,
        actions: list[str],
        max_videos: int,
        source: str,
        dry_run: bool,
        mode: str | None = None,
        target_query: str = "",
        parallel: bool = False,
        max_parallel: int = 3,
        kind: str = "task",
        stay_seconds: int = 60,
        scroll: bool = True,
    ) -> tuple[bool, str]:
        with self._lock:
            if self.state.running:
                return False, "已经有一个任务在运行了，先停止它"

            account = None
            created_for_login = False
            if mode == "login" and not account_id:
                # 桌面端/命令行没有先建账号：这里自己建一个（网页端是在外面建好再传进来的）
                account = self.store.create()
                account_id = account.id
                created_for_login = True
            else:
                account = self.store.get(account_id) if account_id else None

            if account is None and mode == "add_target":
                account = self.store.default()  # 加目标账号随便用一个已登录的号去搜索
            if account is None and mode not in ("login",):
                return False, "找不到这个账号，请重新选择"

            if mode not in ("login", "identify", "add_target"):
                # 走批量通道（一个账号时就是普通运行），并支持并行 / 浏览模式
                query = (target_query or "").strip()
                return self.start_batch(
                    account_ids=[account.id] if account else [],
                    target={"source": source or "profile", "query": query},
                    actions=actions,
                    max_videos=max_videos,
                    dry_run=dry_run,
                    parallel=parallel,
                    max_parallel=max_parallel,
                    kind=kind,
                    stay_seconds=stay_seconds,
                    scroll=scroll,
                )

            from .config import Config  # 延迟导入，避免循环依赖

            run_cfg = Config.load(self.cfg.source_path)
            run_cfg.browser.user_data_dir = str(account.profile_dir) if account else self.cfg.browser.user_data_dir
            run_cfg.state.file = str(account.state_file) if account else self.cfg.state.file
            run_cfg.actions.like = "like" in actions
            run_cfg.actions.collect = "collect" in actions
            run_cfg.actions.comment = "comment" in actions
            # ★ v1.0.10：这里的条数来自控制台 / 调用方（智能体、Web 表单）→ 算"用户设置过"，
            #   「只盯新作品」模式的一轮检测条数就用它（见 new_works._user_video_count）。
            run_cfg.actions.max_videos_explicit = True
            run_cfg.actions.max_videos = max(1, int(max_videos))
            run_cfg.target.source = source or run_cfg.target.source
            query = (target_query or "").strip()
            if query:
                run_cfg.target.query = query
            if mode is None and run_cfg.target.source == "search" and not (run_cfg.target.query or "").strip():
                if created_for_login and account is not None:
                    try:
                        self.store.delete(account.id)  # 别留空账号
                    except Exception:  # noqa: BLE001
                        pass
                return False, "选了「指定抖音号/主页链接」模式，但没填目标，请先填写"

            real_mode = mode or ("dry-run" if dry_run else "run")
            self.stop_token = self._new_token(label=account.display_name() if account else "新账号")
            self._account_tokens.clear()
            if account is not None:
                self._account_tokens[account.id] = self.stop_token
            self.state = RunState(
                running=True,
                mode=real_mode,
                account_id=account.id if account else "",
                account_name=account.display_name() if account else "新账号",
                started_at=time.time(),
                actions=actions,
                target=run_cfg.target.query if run_cfg.target.source == "search" else "",
            )
            self._thread = threading.Thread(
                target=self._worker,
                args=(run_cfg, account, real_mode),
                name="douyin-run",
                daemon=True,
            )
            self._thread.start()
            return True, "已开始"

    def start_batch(
        self,
        *,
        account_ids: list[str],
        target: dict | None = None,
        targets: list | None = None,
        actions: list[str],
        max_videos: int = 5,
        dry_run: bool = False,
        parallel: bool = False,
        max_parallel: int = 3,
        kind: str = "task",
        stay_seconds: int = 60,
        scroll: bool = True,
        finish: bool = True,
        force: bool = False,
        order: str = "account",
    ) -> tuple[bool, str]:
        """对一批账号执行同一个任务（智能体批量调度用）。

        kind="task"   点赞/收藏/评论（默认）
        kind="browse" 只浏览：打开目标页面停留 stay_seconds 秒，不做任何互动
        kind="new_works" ★ v1.0.6：只盯今天的新作品（循环监测）——
                       一个操作号 + 一串目标**轮流盯**；每个目标：进主页 → 检测今天的新作品
                       → 对今天发布的做推荐+点赞+收藏+评论 → 回推荐页浏览（=检测间隔）
                       → 再检测…直到运行分钟数到点或手动停止（分钟数看 actions.new_works_minutes，
                       0 = 不限时）。**与 max_videos 无关**。

        parallel=False 依次执行（一个跑完再跑下一个，默认，更稳）
        parallel=True  并行执行（同时开多个浏览器窗口，更快，但更吃资源/更易触发风控）

        target = {"source": "search"|"profile"|"feed", "query": "抖音号/链接"}
        """
        kind = (kind or "task").strip().lower()
        with self._lock:
            if self.state.running:
                return False, "已经有一个任务在运行了，先点「停止运行」"

            accounts = []
            for aid in account_ids:
                acc = self.store.get(aid)
                if acc is not None:
                    accounts.append(acc)
            if not accounts:
                return False, "没有可用的账号（账号库是空的？先在控制台里登录一个）"

            # ★ v1.0.35（用户要求）：今天已达标（做满 daily_work_limit 个作品）的操作号 → 本次跳过
            try:
                from .daily_limit import DailyWorkLimit

                _lim = DailyWorkLimit(self.cfg, self.logger)
                _keep, _skip = [], []
                for _acc in accounts:
                    if _lim.exceeded(_acc.id):
                        _skip.append(_acc)
                    else:
                        _keep.append(_acc)
                for _acc in _skip:
                    self.logger.warning(
                        "⛔ 操作号 %s 今天已达标（%d/%d 个作品）→ 本次跳过；明天 0 点自动恢复",
                        getattr(_acc, "nickname", "") or _acc.id, _lim.used(_acc.id), _lim.limit,
                    )
                accounts = _keep
                if not accounts:
                    return False, "选中的操作号今天都已经达标了（明天 0 点自动恢复，可在 config.yaml 调 daily_work_limit）"
            except Exception as _exc:  # noqa: BLE001
                self.logger.debug("每日限量过滤失败（忽略）：%s", _exc)

            # ★ 支持**一个账号对多个目标**：targets 传一串目标，就组成 (账号 × 目标) 的任务清单。
            #   以前一次只能带一个目标，第二个目标会被"已有任务在运行"挡掉。
            raw_targets = []
            if targets:
                raw_targets = list(targets)
            elif target:
                raw_targets = [target]
            if not raw_targets:
                return False, "没有给目标"

            jobs: list[tuple[object, str, str]] = []  # (账号, source, query)
            order = (order or "account").strip().lower()
            if order not in ("account", "target"):
                order = "account"
            # ★ 两种执行顺序都保留：
            #   order=account → 一个账号先把所有目标跑完，再换下一个账号
            #   order=target  → 所有账号先跑第一个目标，再一起跑下一个目标
            plan: list[tuple[str, str]] = []
            for raw in raw_targets:
                t = raw if isinstance(raw, dict) else {"source": "search", "query": str(raw)}
                src = str(t.get("source") or "search").strip().lower()
                if src not in ("search", "profile", "feed", "home", "work"):
                    src = "search"
                q = str(t.get("query") or "").strip()
                if src == "search" and not q:
                    if kind in ("browse", "new_works"):
                        src = "feed"
                    else:
                        return False, f"目标「{raw}」没给抖音号 / 主页链接"
                plan.append((src, q))
            if kind == "new_works":
                # ★ v1.0.6：新作品模式 = **一个账号把这一串目标轮流盯**
                #   （不是"一个目标一个任务"）→ 把目标拼成一串交给 runner，
                #   round-robin 在 new_works.run_new_works_loop 里做。
                queries = [q for _src, q in plan if q.strip()]
                if not queries:
                    return False, "新作品模式：选中的目标都没给抖音号 / 主页链接"
                plan = [("search", "\n".join(queries))]
            if order == "account":
                for acc in accounts:
                    for src, q in plan:
                        jobs.append((acc, src, q))
            else:
                for src, q in plan:
                    for acc in accounts:
                        jobs.append((acc, src, q))

            acts = [a for a in actions if a in ("like", "collect", "comment")]
            if not acts and kind not in ("browse", "new_works"):
                return False, "至少要勾选一个动作（like / collect / comment）"

            parallel = bool(parallel)
            max_parallel = max(1, min(int(max_parallel or 3), max(1, len(jobs))))
            if parallel:
                who = f"{len(jobs)} 个任务并行"
            else:
                who = accounts[0].display_name()
            self.stop_token = self._new_token(label=who)
            self._account_tokens.clear()
            first_target = raw_targets[0]
            first_q = str((first_target or {}).get("query") or "") if isinstance(first_target, dict) else str(first_target)
            self.state = RunState(
                running=True,
                mode=("browse" if kind == "browse" else
                      ("new-works" if kind == "new_works" else ("dry-run" if dry_run else "run"))),
                account_id=accounts[0].id,
                account_name=who,
                started_at=time.time(),
                actions=acts,
                target=(first_q[:40] + ("…" if len(first_q) > 40 else "")) if first_q else "(关注流)",
                progress=f"0/{len(jobs)}",
            )
            self.state.parallel = parallel
            self.state.max_parallel = max_parallel
            self._thread = threading.Thread(
                target=self._worker_batch,
                args=(
                    jobs, acts, max(1, int(max_videos)), bool(dry_run),
                    parallel, max_parallel, kind, max(1, int(stay_seconds or 60)), bool(scroll), bool(finish), bool(force),
                ),
                name="douyin-batch",
                daemon=True,
            )
            self._thread.start()
            how = f"并行（最多同时 {max_parallel} 个窗口）" if parallel else "依次"
            if kind == "browse":
                return True, f"已开始：{len(jobs)} 个任务{how}去浏览，每个停留 {max(1, int(stay_seconds or 60))} 秒"
            if kind == "new_works":
                try:
                    _mins = float(getattr(self.cfg.actions, "new_works_minutes_value", lambda: 0)())
                except Exception:  # noqa: BLE001
                    _mins = 0.0
                _how_long = f"运行 {_mins:g} 分钟" if _mins > 0 else "不限时（直到点「⏹ 停止运行」）"
                return True, (f"已开始「只盯今天的新作品」：{len(accounts)} 个操作号 {how}，"
                              f"轮流盯 {len(plan)} 个目标，{_how_long}")
            return True, f"已开始：{len(jobs)} 个任务{how}，每个处理 {max(1, int(max_videos))} 条作品"

    def stop(self) -> tuple[bool, str]:
        """点「⏹ 停止运行」：**立刻返回**（界面不卡），强制停止交给看门狗层层升级。

        v1.5.0 起这里不再做任何阻塞等待（老版本 monitor.stop() 里 join(15 秒)
        会把整个界面卡住）。返回后 0.3 秒内会关掉浏览器上下文、
        1 秒内按 profile 精确杀 Chrome 进程、3 秒内标记「停止（强制）」释放槽位。
        """
        if not self.state.running:
            return False, "当前没有任务在运行"
        self.state.stopping = True
        self.state.stop_note = "正在强制停止…"
        self.stop_token.request_stop("收到「停止运行」")
        self.logger.warning(
            "收到「停止运行」→ 已提升为强制停止：0.3 秒内关闭浏览器上下文，1 秒内按 profile 结束对应 Chrome 进程"
        )
        return True, "已请求停止（强制）：正在关浏览器，最多 1~3 秒"

    def stop_account(self, account_id: str) -> tuple[bool, str]:
        """只停某一个账号的任务：其它账号继续跑（并行模式用）。"""
        tok = self._account_tokens.get(account_id)
        if tok is None:
            return False, "这个账号当前没有在跑的任务"
        tok.request_stop(f"收到「停止账号」指令（{tok.label or account_id}）")
        self.logger.warning("已请求停止账号 %s 的任务（其它账号不受影响）", tok.label or account_id)
        return True, f"已请求停止 {tok.label or account_id}，其它账号继续"

    def _release_slot(self, note: str = "") -> None:
        """第 3 层：工作线程被强制停止后仍没退出 → 由看门狗释放槽位。"""
        try:
            self.state.forced = True
            self.state.stopping = False
            self.state.running = False
            self.state.result = "stopped"
            self.state.message = note or "停止（强制）"
            self.state.finished_at = time.time()
            self.state.stop_note = "已停止（含强制关闭浏览器）"
            self.logger.error("任务已标记为「停止（强制）」，释放槽位（后续账号可以继续）")
        except Exception as exc:  # noqa: BLE001
            self.logger.debug("释放槽位失败（忽略）：%s", exc)

    # ---------- 工作线程：批量（串行或并行）----------
    def _worker_batch(
        self, jobs, actions, max_videos, dry_run,
        parallel=False, max_parallel=3, kind="task", stay_seconds=60, scroll=True, finish=True, force=False,
    ) -> None:
        run_logger = logging.getLogger("douyin_auto")
        buffer_handler = self.log_buffer
        run_logger.addHandler(buffer_handler)
        # ★ v1.5.0：把工作线程登记到停止令牌上 —— 看门狗靠它判断"线程退了没有"
        self.stop_token.thread = threading.current_thread()
        self.stop_token.logger = self.logger
        self.stop_token.on_forced = self._release_slot
        # ★ 被标记「无法使用搜索抖音号」的账号：需要搜索（source=search）的任务直接跳过。
        #   不依赖搜索的来源（feed / profile / home / work）照常跑，不受影响。
        jobs, skipped_502 = self._drop_search_blocked(jobs, run_logger)
        # ★ v1.5.4：登录态失效的账号也跳过并说明（有什么快照会先跑一次尝试自动恢复）
        jobs, skipped_login = self._drop_login_expired(jobs, run_logger)
        # ★ v1.5.5（任务 20）：被标记「需要验证码」的账号也跳过并说明（人工处理后再用）
        jobs, skipped_captcha = self._drop_need_captcha(jobs, run_logger)
        # ★ v1.0.15：带「点赞收藏受限」标记的账号**任务照跑**，只跳过"点赞+收藏"两个动作
        #   （用户口径：跳过点赞与收藏、评论照常）—— 这里只记日志说明，不减少任务。
        jobs, _skipped_like_blocked = self._drop_like_blocked(jobs, run_logger)
        total = len(jobs)
        if not jobs:
            self.state.result = "failed"
            self.state.message = (
                "没有可执行的任务：全部被跳过（"
                + ("；".join(skipped_502) if skipped_502 else "")
                + ("；" if skipped_502 and skipped_login else "")
                + ("；".join(skipped_login) if skipped_login else "")
                + ("；" if (skipped_502 or skipped_login) and skipped_captcha else "")
                + ("；".join(skipped_captcha) if skipped_captcha else "")
                + "）"
            )
            run_logger.warning(self.state.message)
        else:
            if skipped_502:
                run_logger.info("本次共跳过 %d 个需要搜索的任务（账号被标记「搜索不可用」）", len(skipped_502))
            if skipped_login:
                run_logger.warning(
                    "本次共跳过 %d 个任务：账号登录态已失效且没有可用快照（点「🔑 重新登录」扫码刷新）",
                    len(skipped_login),
                )
            if skipped_captcha:
                run_logger.warning(
                    "本次共跳过 %d 个任务：账号被标记「%s」（人工处理完点「⚠ 清除验证码提醒」即可恢复）",
                    len(skipped_captcha), flag_label(FLAG_NEED_CAPTCHA),
                )
        done: list[str] = []
        lock = threading.Lock()

        # ★ v1.0.7（用户要求 A）：**同一个账号如果后面还有目标**，这一次跑完就
        #   **不要关窗口**（窗口池会留着它，下一个目标在同一个窗口里换标签继续），
        #   这样就不会再出现"关窗 → 开窗"那一对新窗口弹到最前的情况。
        # ★ v1.0.11（用户报的严重问题）：**长循环模式**（只盯新作品 / 养号监测 / 只浏览）
        #   只有 1 个目标、却要跑很久（不限期）。批处理层以前按"目标数算完了"就
        #   `session_reuse.close_account()` → **把窗口关掉** → 长循环继续在死页面上跑
        #   （就是用户截图里每秒刷 `eval_js 求值异常` 的直接原因）。
        #   现在给它们一个显式信号：`keep_window_until_done=True`（任务自己收尾关窗）。
        long_loop = str(kind or "") in ("new_works", "monitor", "browse")
        keep_win: dict[int, bool] = {}
        seen_acc: set[str] = set()
        for i, job in reversed(list(enumerate(jobs, 1))):
            _acc = job[0]
            keep_win[i] = (_acc.id in seen_acc) or long_loop
            seen_acc.add(_acc.id)
        if long_loop:
            run_logger.info(
                "长循环模式（%s）：运行期间**不会被批处理层关窗**（任务结束前不要关窗；"
                "窗口由该模式自己按 close_by=… 证据收尾）", kind,
            )

        def _call(idx, job, token=None):
            acc, src, q = job
            return self._run_one_account(
                acc, src, q, actions, max_videos, dry_run, idx, total,
                kind=kind, stay_seconds=stay_seconds, scroll=scroll, finish=finish, force=force,
                token=token or self.stop_token, keep_window=bool(keep_win.get(idx, False)),
                keep_window_until_done=long_loop,
            )

        try:
            if not jobs:
                return      # 全被跳过：什么都不跑，finally 里统一收尾
            if parallel:
                # ★ 一个操作号同一时刻只跑一个任务（同一个浏览器资料目录被同时启动多个实例
                #   会互相抢 profile，直接导致"一个窗口里冒出一堆 about:blank 标签页"，
                #   也违背"一个号一次只对一个目标操作"的要求）。
                #   做法：按账号分组，账号之间并行，账号内部的目标**一个一个来**。
                by_account: dict[str, list[tuple[int, tuple]]] = {}
                for i, job in enumerate(jobs, 1):
                    by_account.setdefault(job[0].id, []).append((i, job))
                lanes = list(by_account.values())
                run_logger.info("=" * 62)
                run_logger.info(
                    "并行模式：%d 个操作号同时工作（最多 %d 个窗口）；每个号一次只处理一个目标，按顺序做完再换下一个",
                    len(lanes),
                    max_parallel,
                )
                for lane in lanes:
                    acc0 = lane[0][1][0]
                    run_logger.info(
                        "   · %s：共 %d 个目标，依次处理", acc0.display_name(), len(lane)
                    )
                run_logger.info("=" * 62)

                def _lane(seq):
                    """一个账号的一条流水线：它自己的目标一个一个做完。"""
                    notes = []
                    acc0 = seq[0][1][0]
                    # ★ v1.5.0：每个账号一个子令牌 —— 停它只停这个账号，其它账号继续跑
                    lane_token = self.stop_token.child(label=acc0.display_name(), account_id=acc0.id)
                    self._account_tokens[acc0.id] = lane_token
                    for idx, job in seq:
                        lane_token.check()
                        acc, src, q = job
                        self.state.account_id = acc.id
                        self.state.account_name = acc.display_name()
                        self.state.target = (q[:40] + ("…" if len(q) > 40 else "")) if q else "(关注流)"
                        run_logger.info("▶ %s → 目标：%s", acc.display_name(), q or src)
                        nickname, result, note = _call(idx, job, lane_token)
                        notes.append(note)
                        with lock:
                            done.append(note)
                            self.state.progress = f"{len(done)}/{total}"
                        if lane_token.stopped:
                            break
                    # ★ v1.0.7：这个账号的目标都做完了 → 关掉它的窗口（同一个窗口全程复用，
                    #   这里是本次运行唯一"真正关窗"的地方）
                    try:
                        from . import session_reuse as _sr

                        _sr.close_account(acc0.id, run_logger, reason="这个账号的目标都做完了",
                                          close_by="worker_batch(lane_end)")
                    except Exception as exc:  # noqa: BLE001
                        run_logger.debug("关闭复用窗口失败（忽略）：%s", exc)
                    return notes

                from concurrent.futures import ThreadPoolExecutor, as_completed

                with ThreadPoolExecutor(max_workers=max_parallel, thread_name_prefix="douyin-acc") as pool:
                    futures = {pool.submit(_lane, lane): lane[0][1][0] for lane in lanes}
                    for fut in as_completed(futures):
                        acc = futures[fut]
                        try:
                            fut.result()
                        except RunAborted:
                            pass
                        except Exception as exc:  # noqa: BLE001
                            if self.stop_token.stopped:
                                continue
                            with lock:
                                done.append(f"{acc.display_name()}=出错")
                            run_logger.exception("账号 %s 的流水线出错：%s", acc.display_name(), exc)
            else:
                for idx, job in enumerate(jobs, 1):
                    acc, src, q = job
                    self.stop_token.check()
                    # ★ v1.5.0：串行时也按账号分令牌（支持"只停某一个账号"）
                    job_token = self.stop_token.child(label=acc.display_name(), account_id=acc.id)
                    self._account_tokens[acc.id] = job_token
                    self.state.account_id = acc.id
                    self.state.account_name = acc.display_name()
                    self.state.progress = f"{idx}/{total}"
                    self.state.target = (q[:40] + ("…" if len(q) > 40 else "")) if q else "(关注流)"
                    run_logger.info("=" * 62)
                    run_logger.info(
                        "【%d/%d】账号：%s　目标：%s", idx, total, acc.display_name(), q or src
                    )
                    run_logger.info("=" * 62)
                    try:
                        _nickname, _result, note = _call(idx, job, job_token)
                    except RunAborted:
                        # ★ v1.5.5（任务 20）：某个账号被"只停它自己"（例如评论弹验证码）时，
                        #   串行模式不能把整批都算成"被停止" —— 记一笔，继续跑下一个账号。
                        if self.stop_token.stopped:
                            raise
                        note = f"{acc.display_name()}=已中止（这个账号停下，其它账号继续）"
                        run_logger.warning(note)
                    done.append(note)
                    # ★ v1.0.7：这个账号后面没有目标了 → 关掉它的复用窗口
                    # ★ v1.0.11：长循环模式即使"目标看起来算完了"也**不关窗**
                    #   （由该模式自己收尾；被"长循环保护"挡下时会记 close_by=… 证据）
                    if not keep_win.get(idx, False):
                        try:
                            from . import session_reuse as _sr

                            _sr.close_account(acc.id, run_logger, reason="这个账号的目标都做完了",
                                              close_by="worker_batch(keep_win=False)")
                        except Exception as exc:  # noqa: BLE001
                            run_logger.debug("关闭复用窗口失败（忽略）：%s", exc)
                    if self.stop_token.stopped:
                        break

            if self.stop_token.stopped:
                self.state.result = "stopped"
                self.state.message = "已停止；已完成：" + ("；".join(done) or "无")
            elif any("=" in d and "成功" not in d and "跳过" not in d for d in done):
                self.state.result = "failed"
                self.state.message = "部分账号有失败：" + "；".join(done)
            else:
                self.state.result = "ok"
                self.state.message = "全部账号处理完毕：" + "；".join(done)
            if skipped_502:
                self.state.message += "；已跳过（搜索不可用）：" + "；".join(skipped_502)
        except Exception as exc:  # noqa: BLE001
            if isinstance(exc, RunAborted) or self.stop_token.stopped:
                self.state.result = "stopped"
                self.state.message = "已按你的要求停止"
            else:
                self.state.result = "error"
                self.state.message = str(exc)
                run_logger.exception("批量任务出错：%s", exc)
        finally:
            run_logger.removeHandler(buffer_handler)
            # ★ v1.0.7：批量收尾 → 把窗口池里还留着的窗口一并关掉
            #   （强制停止走的是看门狗的 force_close，这里兜住"正常结束/异常退出"的情况）
            try:
                from . import session_reuse as _sr

                _n = _sr.close_all(run_logger, reason="本次批量任务结束",
                                   close_by="worker_batch(batch_end)")
                if _n:
                    run_logger.debug("批量收尾：已关闭 %d 个复用窗口", _n)
            except Exception as exc:  # noqa: BLE001
                run_logger.debug("批量收尾关闭窗口失败（忽略）：%s", exc)
            # ★ v1.5.7：批量任务收尾 → 等待验证码的状态行恢复
            self.captcha_waiting = ""
            # ★ v1.5.10（任务 22）：批量收尾 → 把还在弹的滑块提醒全停掉（不再打扰）
            try:
                self.captcha_popup.stop_all("任务已结束", run_logger)
            except Exception as exc:  # noqa: BLE001
                run_logger.debug("收尾停止滑块验证提醒失败（忽略）：%s", exc)
            self.state.running = False
            self.state.stopping = False
            self.state.finished_at = time.time()
            if self.state.result == "stopped":
                self.state.stop_note = (
                    "已停止（含强制关闭浏览器）" if self.stop_token.forced else "已停止（浏览器已关闭）"
                )
            self._notify(self.state.message or "")

    # ---------- ★ 502 / 「搜索不可用」标记 ----------
    def _drop_search_blocked(self, jobs, run_logger) -> tuple[list, list]:
        """把「账号被标记搜索不可用」且**需要搜索**的任务挑出来直接跳过。

        ★ 只跳过 source == "search" 的任务；不依赖搜索的来源
          （feed 关注流 / profile 个人主页 / home 首页 / work 作品）照常跑。
        返回 (保留的任务, 被跳过的一句句说明)。
        """
        keep: list = []
        skipped: list[str] = []
        for job in jobs:
            acc, src, q = job
            if str(src or "").strip().lower() != "search":
                keep.append(job)
                continue
            rec = None
            try:
                rec = self.store.get_flag(acc.id, FLAG_SEARCH_BLOCKED)
            except Exception as exc:  # noqa: BLE001
                run_logger.debug("读账号标记失败（当没标记处理）：%s", exc)
            if not rec:
                keep.append(job)
                continue
            since = str(rec.get("since") or "")
            why = str(rec.get("reason") or "")
            run_logger.warning("=" * 62)
            run_logger.warning(
                "⏭ 该账号已标记搜索不可用，跳过：%s（标记「%s」，这个目标需要搜索 → 不执行）",
                acc.display_name(),
                flag_label(FLAG_SEARCH_BLOCKED),
            )
            run_logger.warning("   标记时间：%s　原因：%s", since or "（未知）", why or "（未记录）")
            run_logger.warning("   目标：%s", q or "（未填）")
            run_logger.warning(
                "   该标记只影响「需要搜索」的任务；关注流 / 个人主页 / 首页不受影响。"
                "想恢复：控制台选中它 → 点「🔓 解除搜索限制」，或让智能体执行 account_flag(action=clear)。"
            )
            run_logger.warning("=" * 62)
            skipped.append(f"{acc.display_name()}（{q or '搜索目标'}）")
        return keep, skipped

    def _run_task_with_502_retry(self, job, acc, run_logger, source: str, token=None) -> int:
        """跑一次任务；因 502 中止（SearchUnavailable）时**重跑同一账号的同一目标一次**。

        ★ 用户要求：
            第 1 次遇到 502 → 重跑这次任务（第 2 次）；
            第 2 次还是 502 → 给这个账号打 search_blocked 标记（以后不再用它做需要搜索的任务）。
        """
        attempt_tip = "因 502 中止，正在重跑该账号的这次任务（第 2 次）"
        for attempt in (1, 2):
            try:
                code = int(job())
            except SearchUnavailable as exc:
                if attempt == 1:
                    run_logger.warning("=" * 62)
                    run_logger.warning("%s：%s", attempt_tip, exc)
                    run_logger.warning("=" * 62)
                    if (token or self.stop_token).stopped:
                        return 130
                    continue
                reason = f"同一目标连续两次搜索都撞到 502：{exc}"
                run_logger.error("=" * 62)
                run_logger.error("第二次仍然是 502 → 把账号 %s 标记为「%s」", acc.display_name(), flag_label(FLAG_SEARCH_BLOCKED))
                run_logger.error(
                    "以后需要搜索的任务会自动跳过它（关注流/个人主页不受影响）；"
                    "想恢复：控制台选中它点「🔓 解除搜索限制」，或让智能体执行 account_flag(action=clear)。"
                )
                run_logger.error("=" * 62)
                try:
                    self.store.set_flag(acc.id, FLAG_SEARCH_BLOCKED, reason)
                except Exception as exc2:  # noqa: BLE001
                    run_logger.warning("写标记失败（不影响其它账号）：%s", exc2)
                return CODE_SEARCH_BLOCKED
            except EnvironmentInterrupted as exc:
                # ★ v1.0.15（任务 D①）：**环境中断（页面被外部关闭）**。
                #   用户口径：这不是"没找到用户"（那个目标其实是存在的），
                #   该目标**不算已完成**（下一轮/补做时会重试），
                #   也要与 502 区分开（**不给账号打「搜索不可用」标记**）。
                run_logger.error("=" * 62)
                run_logger.error("环境中断（页面被外部关闭）：%s", exc)
                run_logger.error("   · 目标「%s」**不算已完成**（下一次运行会重试它）；",
                                 str(getattr(exc, "query", "") or "（未填）"))
                run_logger.error("   · 这不是「没找到用户」，也**不会**给账号打任何标记；")
                run_logger.error("   · 常见原因：运行中那个 Chrome 窗口/标签页被手动关掉了。")
                run_logger.error("=" * 62)
                return CODE_ENV_INTERRUPTED
            # 跑完了（没抛 SearchUnavailable）：如果是搜索任务，说明搜索本身通了 → 自动解除旧标记
            if str(source or "").strip().lower() == "search":
                try:
                    if self.store.get_flag(acc.id, FLAG_SEARCH_BLOCKED):
                        self.store.clear_flag(acc.id, FLAG_SEARCH_BLOCKED)
                        run_logger.info("这次搜索正常完成 → 已自动解除账号 %s 的「搜索不可用」标记", acc.display_name())
                except Exception as exc:  # noqa: BLE001
                    run_logger.debug("自动解除标记失败（忽略）：%s", exc)
            return code
        return 2

    # ---------- ★ v1.5.4：登录态（掉线提示 / 快照自动恢复 / 一键重新登录）----------
    def clear_login_expired(self, account_id: str, run_logger=None, quiet: bool = True) -> bool:
        """清掉账号的「登录已失效」标记（登录成功 / 重新扫码成功后调用）。"""
        try:
            if not self.store.get_flag(account_id, FLAG_LOGIN_EXPIRED):
                return False
            ok = self.store.clear_flag(account_id, FLAG_LOGIN_EXPIRED)
        except Exception as exc:  # noqa: BLE001
            if run_logger is not None:
                run_logger.debug("清「登录已失效」标记失败：%s", exc)
            return False
        if ok and run_logger is not None and not quiet:
            try:
                run_logger.info("登录态已刷新 → 已清掉「登录已失效」标记（账号 %s）", account_id)
            except Exception:  # noqa: BLE001
                pass
        return bool(ok)

    def _drop_login_expired(self, jobs, run_logger) -> tuple[list, list]:
        """★ v1.5.4：把「登录态已失效」的账号挑出来跳过并说明。

        规则（和 search_blocked 一样是"跳过而不是报错"）：
            · 没有可用快照            → 跳过（并提示点「🔑 重新登录」扫码）；
            · 有可用快照、还没试过恢复 → **保留**，让任务跑一次去自动恢复登录态；
            · 有快照但上次恢复失败过   → 跳过（避免每次都白开一次浏览器）。
        登录态失效对**所有**来源都成立（不像 search_blocked 只影响搜索类任务）。
        """
        keep: list = []
        skipped: list[str] = []
        for job in jobs:
            acc = job[0]
            rec = None
            try:
                rec = self.store.get_flag(acc.id, FLAG_LOGIN_EXPIRED)
            except Exception as exc:  # noqa: BLE001
                run_logger.debug("读登录态标记失败（当没标记处理）：%s", exc)
            if not rec:
                keep.append(job)
                continue
            reason = str(rec.get("reason") or "")
            tried = "快照自动恢复失败" in reason
            snap = None
            if not tried:
                try:
                    from .login_state import latest_snapshot

                    snap = latest_snapshot(acc.profile_dir)
                except Exception as exc:  # noqa: BLE001
                    run_logger.debug("读登录态快照失败（当没有处理）：%s", exc)
                    snap = None
            if snap and not tried:
                run_logger.warning("=" * 62)
                run_logger.warning(
                    "⚠ 账号「%s」登录态已失效，但发现有效登录态快照（%s）→ 先跑一次尝试自动恢复",
                    acc.display_name(),
                    snap.get("ts") or "?",
                )
                run_logger.warning("=" * 62)
                keep.append(job)
                continue
            run_logger.warning("=" * 62)
            run_logger.warning(
                "⏭ 该账号登录态已失效，跳过：%s（标记时间：%s）", acc.display_name(), rec.get("since") or "（未知）"
            )
            run_logger.warning(
                "   原因：%s", reason or "（未记录）"
            )
            run_logger.warning(
                "   👉 请在控制台点该账号右边的「🔑 重新登录」（或让我执行 login_account）扫码刷新登录态；"
                "扫码成功后标记会自动清除。%s",
                "上次用快照自动恢复也失败了。" if tried else "（没有可用的登录态快照）",
            )
            run_logger.warning("=" * 62)
            skipped.append(f"{acc.display_name()}（登录已失效）")
        return keep, skipped

    # ---------- ★ v1.5.5（任务 20）：评论弹验证码 → need_captcha 标记 ----------
    def clear_need_captcha(self, account_id: str, run_logger=None, quiet: bool = True) -> bool:
        """清掉账号的「需要验证码」标记（用户点「清除验证码提醒」/ 评论成功一次后调用）。

        返回 True = 真的清掉了；False = 本来就没这个标记（或账号不存在）。
        """
        try:
            if not self.store.get_flag(account_id, FLAG_NEED_CAPTCHA):
                return False
            ok = self.store.clear_flag(account_id, FLAG_NEED_CAPTCHA)
        except Exception as exc:  # noqa: BLE001
            if run_logger is not None:
                run_logger.debug("清「需要验证码」标记失败：%s", exc)
            return False
        if ok:
            try:
                self.captcha_hint = ""
            except Exception:  # noqa: BLE001
                pass
            # ★ v1.5.10：标记被清掉了（人工处理完 / 评论成功 / 过了验证）→ 这个账号的滑块提醒也停
            try:
                self.captcha_popup.stop(account_id, "标记已被清除", logger=run_logger)
            except Exception:  # noqa: BLE001
                pass
            if run_logger is not None and not quiet:
                try:
                    run_logger.info("已清掉「需要验证码」标记（账号 %s）→ 它现在可以正常跑任务了", account_id)
                except Exception:  # noqa: BLE001
                    pass
        return bool(ok)

    # ---------- ★ v1.0.15：点赞/收藏受限（like_blocked）标记 ----------
    def clear_like_blocked(self, account_id: str, run_logger=None, quiet: bool = True) -> bool:
        """清掉账号的「点赞收藏受限」标记（用户点「清除点赞限制提醒」/ 某次点赞成功时调用）。

        返回 True = 真的清掉了；False = 本来就没这个标记（或账号不存在）。
        """
        try:
            if not self.store.get_flag(account_id, FLAG_LIKE_BLOCKED):
                return False
            ok = self.store.clear_flag(account_id, FLAG_LIKE_BLOCKED)
        except Exception as exc:  # noqa: BLE001
            if run_logger is not None:
                run_logger.debug("清「点赞收藏受限」标记失败：%s", exc)
            return False
        if ok and run_logger is not None and not quiet:
            try:
                run_logger.info("已清掉「%s」标记（账号 %s）→ 它现在会重新做点赞/收藏",
                                flag_label(FLAG_LIKE_BLOCKED), account_id)
            except Exception:  # noqa: BLE001
                pass
        return bool(ok)

    def mark_like_blocked(self, account_id: str, run_logger=None, reason: str = "") -> bool:
        """给账号打上「点赞收藏受限」标记（点赞/收藏连续失败 或 命中限制文案时调）。

        用户原话：「有的账号点赞超过上限会被抖音封禁；被封禁时希望操作账号库里那个账号
        有个小的点赞收藏被封禁的标识。」
        """
        try:
            if self.store.get_flag(account_id, FLAG_LIKE_BLOCKED):
                return False
            self.store.set_flag(account_id, FLAG_LIKE_BLOCKED,
                                reason or "点赞/收藏连续失败或页面出现限制提示")
        except Exception as exc:  # noqa: BLE001
            if run_logger is not None:
                try:
                    run_logger.debug("打「点赞收藏受限」标记失败：%s", exc)
                except Exception:  # noqa: BLE001
                    pass
            return False
        if run_logger is not None:
            try:
                run_logger.warning("=" * 62)
                run_logger.warning(
                    "⚠ 已给账号标记「%s」：%s", flag_label(FLAG_LIKE_BLOCKED), str(reason or "")
                )
                run_logger.warning(
                    "   以后用它跑任务时**跳过点赞与收藏**（评论照常）；"
                    "某次点赞/收藏成功会自动清除，也可以在控制台点它的「⚠ 清除点赞限制提醒」。"
                )
                run_logger.warning("=" * 62)
            except Exception:  # noqa: BLE001
                pass
        return True

    def _drop_like_blocked(self, jobs, run_logger) -> tuple[list, list]:
        """★ v1.0.15：带「点赞收藏受限」标记的账号**不跳过任务**，只跳过"点赞+收藏"两个动作。

        用户口径：「带此标记的账号跑任务时**跳过点赞与收藏**（日志写明），**评论照常**」。
        所以这里只是把"要跳过点赞收藏"这件事记进日志（**任务照跑**，不返回 skipped）。
        """
        for job in jobs:
            acc = job[0]
            try:
                rec = self.store.get_flag(acc.id, FLAG_LIKE_BLOCKED)
            except Exception as exc:  # noqa: BLE001
                run_logger.debug("读「点赞收藏受限」标记失败（当没标记处理）：%s", exc)
                rec = None
            if not rec:
                continue
            run_logger.warning("=" * 62)
            run_logger.warning(
                "⚠ 账号 %s 带有「%s」标记（标记时间 %s）→ 本次**跳过点赞与收藏**，评论照常",
                acc.display_name(), flag_label(FLAG_LIKE_BLOCKED), rec.get("since") or "（未知）",
            )
            run_logger.warning("   原因：%s", str(rec.get("reason") or "（未记录）"))
            run_logger.warning(
                "   想恢复：控制台点它的「⚠ 清除点赞限制提醒」，或让智能体执行 "
                "account_flag(action=clear, flag=like_blocked)。"
            )
            run_logger.warning("=" * 62)
        return list(jobs), []

    def _drop_need_captcha(self, jobs, run_logger) -> tuple[list, list]:
        """★ v1.5.5（任务 20）：把被标记「需要验证码」的账号挑出来跳过并说明。

        规则（和 login_expired / search_blocked 一样：跳过而不是报错，**不影响其它账号**）：
            · 带上这个标记 = 上次评论时弹了验证码，需要人工处理（重新登录 / 手动过验证）；
            · 下次批量时直接跳过它的任务，并在日志里写明怎么恢复。
        """
        keep: list = []
        skipped: list[str] = []
        for job in jobs:
            acc = job[0]
            rec = None
            try:
                rec = self.store.get_flag(acc.id, FLAG_NEED_CAPTCHA)
            except Exception as exc:  # noqa: BLE001
                run_logger.debug("读「需要验证码」标记失败（当没标记处理）：%s", exc)
            if not rec:
                keep.append(job)
                continue
            run_logger.warning("=" * 62)
            run_logger.warning(
                "⏭ 该账号被标记「%s」，跳过：%s（标记时间：%s）",
                flag_label(FLAG_NEED_CAPTCHA), acc.display_name(), rec.get("since") or "（未知）",
            )
            run_logger.warning("   原因：%s", str(rec.get("reason") or "（未记录）"))
            run_logger.warning(
                "   👉 请在控制台点该账号右边的「⚠ 清除验证码提醒」（或让我执行 account_flag(action=clear, "
                "flag=need_captcha)）；也可以点「🔑 重新登录」重新扫码。"
                "它评论成功一次后，程序也会自动清掉这个提醒。"
            )
            run_logger.warning("=" * 62)
            skipped.append(f"{acc.display_name()}（需要验证码）")
        return keep, skipped

    def _try_restore_login(self, acc, run_logger) -> bool:
        """★ v1.5.4：登录态失效时用**最新快照**自动恢复（必须在浏览器关闭时做）。

        返回 True = 真的把快照文件拷回去了（调用方会重跑一次任务来"重新检测"）；
        False = 没快照 / 恢复失败（维持 login_expired 标记，提示用户点「重新登录」）。
        """
        from .login_state import latest_snapshot, restore_login_state

        try:
            enabled = bool(getattr(self.cfg.browser, "login_backup_enabled", True))
        except Exception:  # noqa: BLE001
            enabled = True
        if not enabled:
            run_logger.warning("登录态快照功能被关掉了（browser.login_backup_enabled=false）→ 没法自动恢复")
            return False
        try:
            snap = latest_snapshot(acc.profile_dir)
        except Exception as exc:  # noqa: BLE001
            run_logger.debug("找登录态快照出错：%s", exc)
            snap = None
        if not snap:
            run_logger.warning(
                "没有可用的登录态快照 → 保持「登录已失效」，请在控制台点该账号的「🔑 重新登录」扫码刷新"
            )
            try:
                self.store.set_flag(
                    acc.id, FLAG_LOGIN_EXPIRED,
                    "跑任务时检测到未登录（登录态已失效，需要重新扫码）；没有可用快照，快照自动恢复失败",
                )
            except Exception as exc:  # noqa: BLE001
                run_logger.debug("更新登录态标记失败：%s", exc)
            return False
        run_logger.warning(
            "登录态失效，但发现有效快照（%s，共 %d 项）→ 先尝试自动恢复…",
            snap.get("ts") or "?",
            len(snap.get("files") or []),
        )
        res = restore_login_state(acc.profile_dir, run_logger, snap)
        if not res.get("ok"):
            run_logger.warning("快照自动恢复失败：%s → 请点「🔑 重新登录」扫码刷新", res.get("message"))
            try:
                self.store.set_flag(
                    acc.id, FLAG_LOGIN_EXPIRED,
                    "跑任务时检测到未登录（登录态已失效，需要重新扫码）；快照自动恢复失败",
                )
            except Exception as exc:  # noqa: BLE001
                run_logger.debug("更新登录态标记失败：%s", exc)
            return False
        run_logger.info(
            "已用快照恢复登录态（快照时间 %s）→ 重新跑一遍来重新检测登录状态（浏览器已关闭，安全）",
            res.get("ts") or "?",
        )
        return True

    def _run_one_account(
        self, acc, source, query, actions, max_videos, dry_run, idx=1, total=1,
        kind="task", stay_seconds=60, scroll=True, finish=True, force=False, token=None,
        keep_window: bool = False, keep_window_until_done: bool = False,
    ) -> tuple[str, str, str]:
        """跑一个账号，返回 (昵称, 结果码, 给用户看的一句话)。

        token       : 这个账号自己的停止令牌（默认用整个批量任务的）；停它只停这个账号。
        keep_window : ★ v1.0.7 —— 这个账号后面还有目标 → 跑完**别关窗口**，
                      下一个目标在同一个窗口里换标签继续（不再关窗→开窗）。
        keep_window_until_done : ★ v1.0.11 —— **长循环模式**（只盯新作品 / 养号监测 / 只浏览）
                      的显式信号：任务结束前绝不许关窗（`job.keep_window_until_done=True`），
                      窗口由该模式自己收尾（日志里带 `close_by=…` 证据）。
        """
        token = token or self.stop_token
        from .config import Config
        from .runner import run as run_project

        # ★ v1.5.5（任务 20）：被标记「需要验证码」的账号，直接跳过（不打开浏览器）。
        #   （正常入口在 start_batch 里已经过滤过一次，这里是防止别的入口漏掉。）
        captcha_rec = None
        try:
            captcha_rec = self.store.get_flag(acc.id, FLAG_NEED_CAPTCHA)
        except Exception as exc:  # noqa: BLE001
            self.logger.debug("读「需要验证码」标记失败（当没标记处理）：%s", exc)
        if captcha_rec:
            self.logger.warning(
                "⏭ 该账号被标记「%s」，跳过：%s（标记时间：%s）→ 请在控制台点它的「⚠ 清除验证码提醒」后再用",
                flag_label(FLAG_NEED_CAPTCHA), acc.display_name(), captcha_rec.get("since") or "（未知）",
            )
            return acc.display_name(), "skipped", f"{acc.display_name()}=已跳过（需要验证码）"

        # ★ 安全阀：被标记「搜索不可用」的账号，遇到需要搜索的目标直接跳过（不打开浏览器）。
        #   （正常入口在 start_batch 里已经过滤过一次，这里是防止别的入口漏掉。）
        if str(source or "").strip().lower() == "search":
            blocked = None
            try:
                blocked = self.store.get_flag(acc.id, FLAG_SEARCH_BLOCKED)
            except Exception as exc:  # noqa: BLE001
                self.logger.debug("读账号标记失败（当没标记处理）：%s", exc)
            if blocked:
                self.logger.warning(
                    "⏭ 该账号已标记搜索不可用，跳过：%s（标记「%s」，%s）",
                    acc.display_name(), flag_label(FLAG_SEARCH_BLOCKED), blocked.get("since") or "",
                )
                return acc.display_name(), "skipped", f"{acc.display_name()}=已跳过（搜索不可用）"

        run_cfg = Config.load(self.cfg.source_path)
        run_cfg.browser.user_data_dir = str(acc.profile_dir)
        run_cfg.browser.artifact_tag = acc.id  # 并行时截图/源码不互相覆盖
        run_cfg.state.file = str(acc.state_file)
        # ★ v1.0.7（用户要求 A）：这个账号后面还有目标 → 跑完**别关窗口**，
        #   下一个目标会在**同一个窗口里新开一个标签**继续（旧标签等新页面就绪后才关）。
        # ★ v1.0.11：长循环模式（只盯新作品 / 养号监测 / 只浏览）同样"别关窗" ——
        #   它只有 1 个目标却要跑很久，批处理层绝不能按"目标数算完了"把窗口关掉。
        try:
            from .session_reuse import keep_open_after_run

            keep_open_after_run(run_cfg, bool(keep_window) or bool(keep_window_until_done))
        except Exception as exc:  # noqa: BLE001
            self.logger.debug("设置「保留窗口」失败（忽略）：%s", exc)
        run_cfg.actions.like = "like" in actions
        run_cfg.actions.collect = "collect" in actions
        run_cfg.actions.comment = "comment" in actions
        # ★ v1.0.15（任务 C）：这个账号带「点赞收藏受限」标记 → 本次**跳过点赞与收藏**
        #   （评论照常）。用户口径："带此标记的账号跑任务时跳过点赞与收藏（日志写明），评论照常"。
        try:
            run_cfg.like_blocked = bool(self.store.get_flag(acc.id, FLAG_LIKE_BLOCKED))
        except Exception as exc:  # noqa: BLE001
            run_cfg.like_blocked = False
            child_pre = logging.getLogger(f"douyin_auto.acc.{acc.id}")
            child_pre.debug("读「点赞收藏受限」标记失败（当没标记处理）：%s", exc)
        # ★ v1.0.10：同上 —— 明确来自控制台/调用方的条数 = 用户设置过
        run_cfg.actions.max_videos_explicit = True
        run_cfg.actions.max_videos = max_videos
        run_cfg.target.source = source
        run_cfg.target.query = query
        if force:
            # ★ 用户明确要求"对这条作品再操作一次" → 忽略"本地已做过"的记录，
            #   并且让评论逻辑也跳过"已经评论过"的判断
            #   （之前 force 只影响本地记录，所以会出现"要求再评论却没有评论"）
            run_cfg.actions.only_if_not_done = False
            run_cfg.actions.force = True

        # 每个账号一个独立子 logger：日志带昵称前缀，且各写各的文件（并行时不会串）
        child = logging.getLogger(f"douyin_auto.acc.{acc.id}")
        child.setLevel(logging.DEBUG)
        child.propagate = True
        tagged = _TaggedLogger(child, {"tag": acc.display_name()})
        # ★ v1.0.15（任务 A，解除条件 ②）：**切换操作号**也恢复后台模式 ——
        #   上一个账号被你手动点出来的窗口，在这里回到"平时最小化"（记一条日志）。
        try:
            from . import focus as _focus

            _focus.release_manual_override(child, why=f"切换操作号（{acc.display_name()}）")
        except Exception as exc:  # noqa: BLE001
            try:
                child.debug("切换操作号时解除手动优先失败（忽略）：%s", exc)
            except Exception:  # noqa: BLE001
                pass
        file_handler: logging.FileHandler | None = None

        def _on_login(nickname, sec_uid, avatar=""):
            try:
                self.store.update_identity(acc.id, nickname or "", sec_uid or "", avatar or "")
                if not self.state.parallel:
                    self.state.account_name = acc.display_name()
                # ★ v1.5.4：登录成功 = 登录态已经刷新 → 清掉「登录已失效」标记
                self.clear_login_expired(acc.id, child, quiet=False)
            except Exception as exc:  # noqa: BLE001
                child.debug("更新账号信息失败：%s", exc)

        # ★ v1.5.4：登录态失效回调（打标记 + 控制台提示 + 智能体通知 + 稍后用快照自动恢复）
        login_expired = {"hit": False}

        def _on_login_expired():
            login_expired["hit"] = True
            try:
                self.store.set_flag(
                    acc.id, FLAG_LOGIN_EXPIRED, "跑任务时检测到未登录（登录态已失效，需要重新扫码）"
                )
            except Exception as exc:  # noqa: BLE001
                child.debug("写「登录已失效」标记失败：%s", exc)
            child.error("=" * 62)
            child.error("账号「%s」登录态已失效，请点「🔑 重新登录」扫码刷新", acc.display_name())
            child.error("（本次已停止这个账号的任务；其它账号不受影响。登录态可能只是过期了，"
                        "下面会先尝试用登录态快照自动恢复。）")
            child.error("=" * 62)
            try:
                self.login_expired_hint = (
                    f"账号「{acc.display_name()}」登录态已失效，请点「🔑 重新登录」扫码刷新"
                )
            except Exception:  # noqa: BLE001
                pass
            self._notify(f"⚠️ 账号「{acc.display_name()}」登录态已失效，请点「🔑 重新登录」扫码刷新")

        # ★ v1.5.5（任务 20）：评论时弹出验证码 → 打**独立**标记 need_captcha + 控制台提示条 + 智能体通知
        # ★ v1.5.7（任务 21）新行为（用户补充的准确时序）：
        #   ① 验证码**一出现就立刻**打「需要验证码」标记（不等超时）；
        #   ② **不关页面**，停在验证码页面等 120 秒（actions.captcha_wait_seconds，可配置）；
        #   ③ 120 秒内验证码通过 → **自动清除标记** + 继续把当前/后续任务做完；
        #   ④ 满 120 秒仍未通过 → 关闭验证码页面 + 中止该账号（标记保留），其它账号继续。
        captcha_hit = {"hit": False}
        captcha_seen = {"feat": ""}
        captcha_kind = {"slider": False}

        def _on_captcha_kind(is_slider: bool) -> None:
            """★ v1.5.10（任务 22）：先告诉我们"这次命中的是不是滑块类"。

            （video._report_captcha 会在 on_captcha **之前**回调它；只有滑块类才弹强制提醒，
              短信/图形验证码照旧只走提示条，避免打扰。）
            """
            captcha_kind["slider"] = bool(is_slider)

        def _on_captcha(feature: str) -> None:
            """① 立刻打标记 + 提示条 + 通知（由 video._report_captcha 在**命中当下**调用）。"""
            captcha_hit["hit"] = True
            captcha_seen["feat"] = str(feature or "")
            note = (
                f"账号「{acc.display_name()}」触发验证码（命中特征：{feature}），"
                "请在浏览器窗口里手动完成验证（最多等 "
                f"{int(getattr(self.cfg.actions, 'captcha_wait_seconds', 120) or 0)} 秒）；"
                "你过了验证标记会自动清除，超时才会中止这个账号"
            )
            try:
                # 先清一次旧标记，让标记时间戳反映"这次"的命中时间
                self.store.clear_flag(acc.id, FLAG_NEED_CAPTCHA)
                self.store.set_flag(
                    acc.id, FLAG_NEED_CAPTCHA,
                    f"检测到验证码（命中特征：{feature}）；已暂停该账号任务、停在验证码页面等人工输入，"
                    "你完成验证后标记会自动清除",
                )
            except Exception as exc:  # noqa: BLE001
                child.debug("写「需要验证码」标记失败：%s", exc)
            child.error("=" * 62)
            child.error(note)
            child.error(
                "（页面已停住不会关：请在弹出的浏览器窗口里手动输入验证码；"
                "等满配置秒数仍未通过才会关闭该页面并中止这个账号，其它账号不受影响）"
            )
            child.error("=" * 62)
            try:
                self.captcha_hint = note
            except Exception:  # noqa: BLE001
                pass
            self._notify("⚠️ " + note)
            # ★ v1.5.10（任务 22）：滑块验证码 → 只给**这个账号**弹强制提醒
            #   （立刻弹第 1 次；之后每 captcha_popup_interval 秒 1 次，满 captcha_popup_max 次停）
            self._captcha_popup_notify(acc.id, acc.display_name(), feature, captcha_kind["slider"], child)

        def _on_captcha_passed(waited: float = 0.0) -> None:
            """③ 你在 120 秒内过了验证 → **自动清除标记**，继续这个账号的任务。"""
            msg = "验证码已通过 → 已自动清除「需要验证码」标记，继续该账号的任务"
            # ★ v1.5.10（任务 22）：过了验证 → **立刻停止**这个账号后续的滑块提醒弹窗
            #   （先停提醒再清标记：日志才会是「已完成验证」而不是「标记已被清除」）
            try:
                self.captcha_popup.passed(acc.id, child, waited)
            except Exception as exc:  # noqa: BLE001
                child.debug("停止滑块验证提醒失败（忽略）：%s", exc)
            try:
                cleared = self.clear_need_captcha(acc.id, child, quiet=False)
            except Exception as exc:  # noqa: BLE001
                cleared = False
                child.debug("自动清「需要验证码」标记失败（忽略）：%s", exc)
            child.info("=" * 62)
            child.info("%s（等了 %.0f 秒%s）", msg, float(waited or 0),
                       "；标记已清除" if cleared else "；本来就没有标记")
            child.info("=" * 62)
            try:
                self.captcha_hint = ""
            except Exception:  # noqa: BLE001
                pass
            self._notify(f"✅ 账号「{acc.display_name()}」{msg}")

        def _on_captcha_wait(note: str) -> None:
            """② 等待期间的状态行：`⏳ 等待验证码（还剩 XX 秒）`；等待结束传空串恢复。"""
            try:
                self.captcha_waiting = str(note or "")
            except Exception:  # noqa: BLE001
                pass

        def _on_captcha_timeout() -> None:
            """④ 等满还没过验证 → **中止这一个账号**（标记保留），其它账号继续。"""
            try:
                self.captcha_waiting = ""
            except Exception:  # noqa: BLE001
                pass
            try:
                self.captcha_hint = (
                    f"账号「{acc.display_name()}」等满验证码等待时间仍未完成验证 → 已中止它的本次任务"
                    "（点「⚠ 清除验证码提醒」或人工处理完即可恢复）"
                )
            except Exception:  # noqa: BLE001
                pass
            self._notify(
                f"⚠️ 账号「{acc.display_name()}」等待验证码超时 → 已中止它的本次任务；"
                "绿色标记「需要验证码」保留，人工过完验证后点「⚠ 清除验证码提醒」即可恢复"
            )
            # ★ 只停"这个账号"自己的令牌：其它账号的流水线照常跑
            try:
                if token is not None and token is not self.stop_token:
                    token.request_stop(f"账号 {acc.display_name()} 等待验证码超时 → 中止它的本次任务")
            except Exception as exc:  # noqa: BLE001
                child.debug("中止该账号任务失败（忽略）：%s", exc)

        def _on_comment_posted() -> None:
            """★ v1.5.5（任务 20 清除方式③）：成功评论一次 → 自动清掉该账号的验证码提醒。"""
            try:
                if self.store.get_flag(acc.id, FLAG_NEED_CAPTCHA) and self.clear_need_captcha(
                    acc.id, child, quiet=False
                ):
                    child.info("这个账号刚刚评论成功 → 已自动清掉「%s」提醒", flag_label(FLAG_NEED_CAPTCHA))
                    self._notify(f"✅ 账号「{acc.display_name()}」评论成功，已自动清除「需要验证码」提醒")
            except Exception as exc:  # noqa: BLE001
                child.debug("自动清「需要验证码」标记失败（忽略）：%s", exc)

        try:
            run_cfg.log_dir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            file_handler = logging.FileHandler(run_cfg.log_dir / f"web-{acc.id}-{stamp}.log", encoding="utf-8")
            file_handler.setLevel(logging.DEBUG)
            file_handler.setFormatter(
                logging.Formatter("%(asctime)s | %(levelname)-7s | %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
            )
            child.addHandler(file_handler)
            if kind == "browse":
                from .browse import browse as browse_project

                code = self._run_task_with_502_retry(
                    lambda: browse_project(
                        run_cfg, tagged, stop_token=token,
                        seconds=stay_seconds, scroll=scroll, finish=finish,
                    ),
                    acc, tagged, source, token,
                )
            else:
                def _job() -> int:
                    # ★ v1.0.6：「只盯今天的新作品」循环监测模式（kind="new_works"）
                    #   · 一个操作号 + **一串目标**（round-robin 轮流盯），循环在 new_works 里；
                    #   · **不看** max_videos：今天发了几条就做几条；
                    #   · 运行分钟数到点 / 手动停止 → 正常收尾。
                    if kind == "new_works":
                        from .new_works import run_new_works_mode

                        tgts = [q.strip() for q in str(query or "").split("\n") if q.strip()]
                        return run_new_works_mode(
                            run_cfg, tagged, tgts,
                            dry_run=dry_run,
                            stop_token=token,
                            on_login=_on_login,
                            on_alert=self._notify,
                            on_login_expired=_on_login_expired,
                            on_captcha=_on_captcha,
                            on_captcha_kind=_on_captcha_kind,
                            on_page=lambda pg, _aid=acc.id: self.register_page(_aid, pg),
                            on_captcha_passed=_on_captcha_passed,
                            on_captcha_wait=_on_captcha_wait,
                            on_captcha_timeout=_on_captcha_timeout,
                            on_comment_posted=_on_comment_posted,
                        )
                    return run_project(
                        run_cfg,
                        tagged,
                        dry_run=dry_run,
                        stop_token=token,
                        on_login=_on_login,
                        on_alert=self._notify,
                        # ★ v1.5.4：登录态失效 → 打标记 / 提示条 / 稍后用快照自动恢复
                        on_login_expired=_on_login_expired,
                        # ★ v1.5.5（任务 20）：评论弹验证码 → 打 need_captcha 标记 / 提示条 / 通知 / 中止本账号
                        # ★ v1.5.7（任务 21）：命中当下就打标记 + 等 120 秒（过了自动清标记、超时才中止）
                        on_captcha=_on_captcha,
                        # ★ v1.5.10（任务 22）：先判"是不是滑块类"→ 只给滑块弹强制提醒
                        on_captcha_kind=_on_captcha_kind,
                        # ★ v1.5.10：记住这个账号的工作页（弹提醒时把它的浏览器窗口拉到前台）
                        on_page=lambda pg, _aid=acc.id: self.register_page(_aid, pg),
                        on_captcha_passed=_on_captcha_passed,
                        on_captcha_wait=_on_captcha_wait,
                        on_captcha_timeout=_on_captcha_timeout,
                        on_comment_posted=_on_comment_posted,
                    )

                code = self._run_task_with_502_retry(_job, acc, tagged, source, token)
                # ★ v1.5.4（任务 2）：登录态失效 + 有有效快照 → **自动恢复一次**再重跑一遍
                #   （run_project 已经返回 = 浏览器已关闭，正是"浏览器没运行时"再拷回去的时机）
                if login_expired["hit"] and code != 130 and not token.stopped:
                    if self._try_restore_login(acc, tagged):
                        login_expired["hit"] = False
                        code = self._run_task_with_502_retry(_job, acc, tagged, source, token)
                        if code == 0 and not login_expired["hit"]:
                            tagged.info("快照恢复后重新检测：登录态已恢复正常 ✔")
        finally:
            if file_handler is not None:
                child.removeHandler(file_handler)
                try:
                    file_handler.close()
                except Exception:  # noqa: BLE001
                    pass

        result = "ok" if code == 0 else ("stopped" if code == 130 else "failed")
        if code == CODE_ENV_INTERRUPTED:
            # ★ v1.0.15（任务 D①）：环境中断**不算"有失败"**（目标本身没问题，是环境被动中断），
            #   该目标不算已完成，下次运行会重试。
            result = "interrupted"
        try:
            self.store.mark_used(acc, result)
        except Exception:  # noqa: BLE001
            pass
        label = {"ok": "成功", "stopped": "被停止", "failed": "有失败",
                 "interrupted": "环境中断（页面被外部关闭）"}.get(result, result)
        if code == CODE_SEARCH_BLOCKED:
            label = "搜索不可用（502，已标记该账号）"
        elif code == CODE_ENV_INTERRUPTED:
            # ★ v1.0.15（任务 D①）：环境中断（页面被外部关闭）≠ 没找到用户
            label = "环境中断（页面被外部关闭，该目标未完成、下次会重试）"
        return acc.display_name(), result, f"{acc.display_name()}={label}"

    def _notify(self, text: str) -> None:
        """任务结束后给智能体推一条消息（网页对话里能直接看到）。"""
        if not text or self.notify is None:
            return
        try:
            self.notify(text)
        except Exception as exc:  # noqa: BLE001
            self.logger.debug("推送通知失败：%s", exc)

    # ---------- 工作线程：单账号（控制台表单 / 登录用）----------
    def _worker(self, run_cfg, account, mode: str) -> None:
        from .runner import run as run_project

        buffer_handler = self.log_buffer
        file_handler: logging.FileHandler | None = None
        run_logger = logging.getLogger("douyin_auto")
        # ★ v1.5.0：工作线程登记到停止令牌（看门狗据此判断"线程退了没有"）
        self.stop_token.thread = threading.current_thread()
        self.stop_token.logger = self.logger
        self.stop_token.on_forced = self._release_slot
        try:
            # 每个任务单独一个日志文件，方便事后查
            log_dir = run_cfg.log_dir
            log_dir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            name = "web-" + (account.id if account else "new")
            file_handler = logging.FileHandler(log_dir / f"{name}-{stamp}.log", encoding="utf-8")
            file_handler.setLevel(logging.DEBUG)
            file_handler.setFormatter(
                logging.Formatter("%(asctime)s | %(levelname)-7s | %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
            )
            run_logger.addHandler(file_handler)
            run_logger.addHandler(buffer_handler)

            if mode == "login":
                code = self._login_only(run_cfg, account)
            elif mode == "identify":
                code = self._identify_only(run_cfg, account)
            elif mode == "add_target":
                code = self._add_target_only(run_cfg, account)
            else:
                # ★ v1.5.5（任务 20）：控制台"▶ 开始运行"（单账号）这条路也要能识别验证码
                # ★ v1.5.7（任务 21）：命中当下就打标记 + 停页面等你输入；过了自动清标记、超时才中止
                captcha_kind = {"slider": False}

                def _on_captcha_kind_one(is_slider: bool) -> None:
                    """★ v1.5.10（任务 22）：先记住"这次是不是滑块类"（决定弹不弹强制提醒）。"""
                    captcha_kind["slider"] = bool(is_slider)

                def _on_captcha_one(feature: str, _acc=account) -> None:
                    who = _acc.display_name() if _acc is not None else (self.state.account_name or "本账号")
                    note = (
                        f"账号「{who}」触发验证码（命中特征：{feature}），"
                        "请在浏览器窗口里手动完成验证（最多等 "
                        f"{int(getattr(self.cfg.actions, 'captcha_wait_seconds', 120) or 0)} 秒）；"
                        "你过了验证标记会自动清除，超时才会中止任务"
                    )
                    try:
                        if _acc is not None:
                            self.store.clear_flag(_acc.id, FLAG_NEED_CAPTCHA)
                            self.store.set_flag(
                                _acc.id, FLAG_NEED_CAPTCHA,
                                f"检测到验证码（命中特征：{feature}）；已暂停任务、停在验证码页面等人工输入，"
                                "完成验证后标记会自动清除",
                            )
                    except Exception as exc:  # noqa: BLE001
                        run_logger.debug("写「需要验证码」标记失败：%s", exc)
                    run_logger.error(note)
                    self.captcha_hint = note
                    self._notify("⚠️ " + note)
                    # ★ v1.5.10（任务 22）：滑块验证码 → 只给这个账号弹强制提醒
                    if _acc is not None:
                        self._captcha_popup_notify(
                            _acc.id, _acc.display_name(), feature, captcha_kind["slider"], run_logger
                        )

                def _on_captcha_passed_one(waited: float = 0.0, _acc=account) -> None:
                    """★ v1.5.7：你过了验证 → 自动清除标记 + 继续任务。"""
                    msg = "验证码已通过 → 已自动清除「需要验证码」标记，继续该账号的任务"
                    # ★ v1.5.10（任务 22）：过了验证 → 立刻停掉这个账号后续的提醒弹窗
                    try:
                        if _acc is not None:
                            self.captcha_popup.passed(_acc.id, run_logger, waited)
                    except Exception as exc:  # noqa: BLE001
                        run_logger.debug("停止滑块验证提醒失败（忽略）：%s", exc)
                    try:
                        if _acc is not None:
                            self.clear_need_captcha(_acc.id, run_logger, quiet=False)
                    except Exception as exc:  # noqa: BLE001
                        run_logger.debug("自动清「需要验证码」标记失败（忽略）：%s", exc)
                    run_logger.info("%s（等了 %.0f 秒）", msg, float(waited or 0))
                    self.captcha_hint = ""
                    self._notify("✅ " + msg)

                def _on_captcha_wait_one(note: str) -> None:
                    """★ v1.5.7：等待期间的状态行。"""
                    self.captcha_waiting = str(note or "")

                def _on_captcha_timeout_one() -> None:
                    """★ v1.5.7：等满没过 → 状态行恢复；该账号任务收尾（标记保留）。"""
                    self.captcha_waiting = ""

                def _on_comment_posted_one(_acc=account) -> None:
                    try:
                        if _acc is not None and self.clear_need_captcha(_acc.id, run_logger, quiet=False):
                            self._notify(f"✅ 账号「{_acc.display_name()}」评论成功，已自动清除「需要验证码」提醒")
                    except Exception as exc:  # noqa: BLE001
                        run_logger.debug("自动清「需要验证码」标记失败（忽略）：%s", exc)

                code = run_project(
                    run_cfg,
                    run_logger,
                    dry_run=(mode == "dry-run"),
                    stop_token=self.stop_token,
                    on_login=self._on_login,
                    on_alert=self._notify,
                    login_wait=(mode == "login"),
                    on_captcha=_on_captcha_one,
                    # ★ v1.5.10（任务 22）：先判"是不是滑块类"→ 只给滑块弹强制提醒
                    on_captcha_kind=_on_captcha_kind_one,
                    # ★ v1.5.10：记住这个账号的工作页（弹提醒时把它的浏览器窗口拉到前台）
                    on_page=lambda pg: self.register_page(account.id if account is not None else "", pg),
                    on_captcha_passed=_on_captcha_passed_one,
                    on_captcha_wait=_on_captcha_wait_one,
                    on_captcha_timeout=_on_captcha_timeout_one,
                    on_comment_posted=_on_comment_posted_one,
                )

            if self.stop_token.stopped:
                self.state.result = "stopped"
                self.state.message = "已按你的要求停止"
            elif code == 0:
                self.state.result = "ok"
                self.state.message = "全部完成"
            else:
                self.state.result = "failed"
                self.state.message = f"有步骤失败（退出码 {code}）"
        except RunAborted:
            # ★ v1.5.0：停止令牌抛出的中断（含强制停止）单独处理，不当成"任务出错"
            self.state.result = "stopped"
            self.state.message = "已按你的要求停止"
            run_logger.warning("任务已停止（浏览器已关闭）")
        except Exception as exc:  # noqa: BLE001
            if self.stop_token.stopped:
                self.state.result = "stopped"
                self.state.message = "已按你的要求停止"
                run_logger.warning("任务已停止")
            elif exc.__class__.__name__ == "AccountAborted":
                # ★ 账号级中止（例如点赞连续失败 2 次 → 点赞已达上限）：只停这个账号
                self.state.result = "failed"
                self.state.message = str(exc)
                run_logger.warning("这个账号已停下（其它账号不受影响）：%s", exc)
            elif isinstance(exc, SearchUnavailable):
                # ★ 登录/识别/添加目标这几个模式也会用到搜索：502 时给一句人话，不刷 traceback
                self.state.result = "failed"
                self.state.message = f"搜索不可用（502）：{exc}"
                run_logger.error("=" * 62)
                run_logger.error("搜索不可用（502）：%s", exc)
                run_logger.error("换个网络或等一会儿再试；也可以不给抖音号、直接给主页链接（那样不走搜索）")
                run_logger.error("=" * 62)
            else:
                self.state.result = "error"
                self.state.message = str(exc)
                run_logger.exception("任务出错：%s", exc)
        finally:
            run_logger.removeHandler(buffer_handler)
            if file_handler is not None:
                run_logger.removeHandler(file_handler)
                try:
                    file_handler.close()
                except Exception:  # noqa: BLE001
                    pass
            # ★ v1.5.7：任务收尾 → 等待验证码的状态行恢复
            self.captcha_waiting = ""
            # ★ v1.5.10（任务 22）：收尾 → 停掉还在弹的滑块提醒（不再打扰）
            try:
                self.captcha_popup.stop_all("任务已结束", run_logger)
            except Exception as exc:  # noqa: BLE001
                run_logger.debug("收尾停止滑块验证提醒失败（忽略）：%s", exc)
            self.state.running = False
            self.state.stopping = False
            self.state.finished_at = time.time()
            if self.state.result == "stopped":
                self.state.stop_note = (
                    "已停止（含强制关闭浏览器）" if self.stop_token.forced else "已停止（浏览器已关闭）"
                )
            if account is not None:
                try:
                    self.store.mark_used(account, self.state.result or "unknown")
                except Exception:  # noqa: BLE001
                    pass
            if mode == "login":
                if self.state.result == "ok":
                    # ★ v1.5.4：重新扫码成功 → 清掉「登录已失效」标记（控制台那行 ⚠ 立刻消失）
                    if account is not None:
                        try:
                            if self.clear_login_expired(account.id, run_logger, quiet=False):
                                self._notify(
                                    f"✅ 账号「{account.display_name()}」登录态已刷新（「登录已失效」标记已清除），"
                                    "现在可以继续用它跑任务了"
                                )
                            else:
                                self._notify(f"✅ 登录成功：{self.state.account_name}")
                        except Exception as exc:  # noqa: BLE001
                            run_logger.debug("清「登录已失效」标记出错：%s", exc)
                    else:
                        self._notify(f"✅ 新账号已经登录成功，并记进账号库了：{self.state.account_name}")
                else:
                    self._notify(f"⚠️ 新账号登录没有完成（{self.state.message}）。可以再说一次「添加新账号」重试。")
            elif mode == "identify":
                if self.state.result == "ok":
                    self._notify(f"✅ 昵称识别好了，账号库已更新：{self.state.account_name}")
                else:
                    self._notify(f"⚠️ 没能识别出昵称（{self.state.message}）")
            elif mode == "add_target":
                if self.state.result == "ok":
                    self._notify("✅ 目标账号已加入目标账号库，控制台里可以选它了")
                else:
                    self._notify(f"⚠️ 添加目标账号没成功（{self.state.message}）")

    def _clear_captcha_after_login(self, page, account, run_logger) -> bool:
        """★ v1.5.7（任务 21）：登录/扫码时遇到过验证码、而且这次登录成功了 → 自动清标记。

        用户补充的行为："两分钟内验证码通过了 → 控制台那个「需要验证码」标记自动消除"。
        扫码登录这条路（登录时弹安全验证）也按同一规则处理：登录成功 = 验证已经过了。
        """
        try:
            from .login import captcha_seen
        except Exception:  # noqa: BLE001
            return False
        try:
            if not captcha_seen(page) or account is None:
                return False
            if self.clear_need_captcha(account.id, run_logger, quiet=False):
                msg = "验证码已通过 → 已自动清除「需要验证码」标记，继续该账号的任务"
                try:
                    run_logger.info("%s（登录/扫码时遇到的安全验证已完成）", msg)
                except Exception:  # noqa: BLE001
                    pass
                self._notify(f"✅ 账号「{account.display_name()}」{msg}")
                return True
        except Exception as exc:  # noqa: BLE001
            try:
                run_logger.debug("登录后清验证码标记失败（忽略）：%s", exc)
            except Exception:  # noqa: BLE001
                pass
        return False

    def _login_only(self, run_cfg, account) -> int:
        """只做登录：打开浏览器等你扫码，登录成功后把昵称记进账号库。"""
        from .browser import BrowserSession
        from .humanize import Humanizer
        from .login import ensure_logged_in
        from .video import VideoPage

        logger = self.logger
        humanizer = Humanizer(run_cfg.delays, logger, stop_token=self.stop_token)
        with BrowserSession(run_cfg, logger, stop_token=self.stop_token) as session:
            page = session.page
            # ★ v1.0.7：不再 page.bring_to_front()（新开的窗口本来就在最前，
            #   而且"除验证码外不抢焦点"是用户明确要求）；只留一行提示。
            logger.info("浏览器窗口已经打开（如果屏幕上没看到，请看一下任务栏里的 Chrome 窗口）")
            # ★ v1.5.0 关键修复：以前这里**没把停止令牌传进去**，
            #   所以「＋ 登录新账号」时点「停止运行」，扫码等待循环根本看不到停止指令，
            #   会一直干等到超时 —— 用户报的"卡在那里停止运行失败"就是这个。
            if not ensure_logged_in(page, run_cfg, logger, humanizer, stop_token=self.stop_token):
                return 2
            self._clear_captcha_after_login(page, account, logger)
            video = VideoPage(page, session.context, run_cfg, logger, humanizer)
            name = video.my_nickname()
            if account is not None:
                self._on_login(name, video._my_sec_uid, video.my_avatar())
            logger.info("登录完成，账号：%s", name or "（没读到昵称）")
        return 0

    def _identify_only(self, run_cfg, account) -> int:
        """只做一件事：读一下这个账号当前登录的昵称，写进账号库（修「待识别」用）。"""
        from .browser import BrowserSession
        from .humanize import Humanizer
        from .login import LOGGED_IN, detect_login_state
        from .video import VideoPage

        logger = self.logger
        humanizer = Humanizer(run_cfg.delays, logger, stop_token=self.stop_token)
        with BrowserSession(run_cfg, logger, stop_token=self.stop_token) as session:
            page = session.page
            logger.info("打开抖音，确认这个账号的登录状态…")
            # ★ v1.0.7：不再 page.bring_to_front()（除验证码外不抢焦点）
            page.goto(run_cfg.login.url, wait_until="domcontentloaded")
            humanizer.sleep(3.0, 4.5)
            state, why = detect_login_state(page, logger)
            if state != LOGGED_IN:
                logger.error("这个账号现在不是登录状态（%s）—— 需要重新扫码登录", why)
                return 2
            video = VideoPage(page, session.context, run_cfg, logger, humanizer)
            name = video.my_nickname()
            if not name:
                logger.error("已登录，但没能读到昵称（可用 tools\\probe_whoami.py 看看页面结构）")
                return 1
            if account is not None:
                self._on_login(name, video._my_sec_uid, video.my_avatar())
            logger.info("识别完成：%s", name)
        return 0

    def _add_target_only(self, run_cfg, account) -> int:
        """把用户给的抖音号/主页链接解析成一条「目标账号」存起来（不关注、不操作）。"""
        from . import feed

        from .browser import BrowserSession
        from .humanize import Humanizer
        from .login import LOGGED_IN, detect_login_state
        from . import selectors as _S
        from .selectors import PROFILE_INFO_JS

        logger = self.logger
        query = (run_cfg.target.query or "").strip()
        if not query:
            logger.error("没给要添加的目标（抖音号 / 主页链接）")
            return 2
        if self.targets is None:
            logger.error("目标账号库没初始化")
            return 2

        humanizer = Humanizer(run_cfg.delays, logger, stop_token=self.stop_token)
        with BrowserSession(run_cfg, logger, stop_token=self.stop_token) as session:
            page = session.page
            # ★ v1.0.7：不再 page.bring_to_front()（除验证码外不抢焦点）
            page.goto(run_cfg.login.url, wait_until="domcontentloaded")
            humanizer.sleep(2.5, 4.0)
            state, why = detect_login_state(page, logger)
            if state != LOGGED_IN:
                logger.error("当前账号不是登录状态（%s），没法去搜索目标", why)
                return 2

            url, name = feed.open_target_profile(page, run_cfg, logger, humanizer, query)
            if not url:
                logger.error("没能找到这个目标账号（换个抖音号或直接给主页链接试试）")
                return 2
            try:
                info = _S.eval_js(page, PROFILE_INFO_JS, logger=logger) or {}
            except Exception as exc:  # noqa: BLE001
                logger.debug("读取目标资料失败：%s", exc)
                info = {}
            avatar = str(info.get("avatar") or "")
            douyin_id = str(info.get("douyin_id") or "")
            if not name:
                name = feed._profile_owner_name(page)
            target = self.targets.add(nickname=name, url=url, avatar=avatar, douyin_id=douyin_id)
            logger.info("=" * 60)
            logger.info("目标账号已入库：%s", target.display_name())
            if target.douyin_id:
                logger.info("抖音号：%s", target.douyin_id)
            logger.info("主页：%s", target.url)
            logger.info("=" * 60)
        return 0

    def _on_login(self, nickname: str | None, sec_uid: str | None, avatar: str = "") -> None:
        """runner 里拿到当前账号身份后回调过来，更新账号库。"""
        if not self.state.account_id:
            return
        try:
            self.store.update_identity(self.state.account_id, nickname or "", sec_uid or "", avatar or "")
            account = self.store.get(self.state.account_id)
            if account is not None:
                self.state.account_name = account.display_name()
        except Exception as exc:  # noqa: BLE001
            self.logger.debug("更新账号信息失败：%s", exc)

    # ---------- 查询 ----------
    def snapshot(self) -> dict[str, Any]:
        state = self.state.to_dict()
        state["log_total"] = self.log_buffer.total
        # ★ v1.5.4：账号登录态掉线时给控制台/智能体看的一句提示
        state["login_expired_hint"] = self.login_expired_hint
        # ★ v1.5.5（任务 20）：评论弹验证码时给控制台/智能体看的一句提示
        state["captcha_hint"] = self.captcha_hint
        # ★ v1.5.7（任务 21）：等待验证码时的状态行（控制台显示「⏳ 等待验证码（还剩 XX 秒）」）
        state["captcha_waiting"] = self.captcha_waiting
        return state

    # ---------- ★ v1.5.4：一键重新登录（对账号库里已有的账号走 mode="login"） ----------
    def relogin(self, account_id: str) -> tuple[bool, str]:
        """打开二维码窗口让用户重新扫码，刷新这个账号的登录态。

        跟「＋ 登录新账号」是同一套流程（mode="login"），区别只是用**已有的账号目录**
        （登录态、处理记录都不动），登录成功后会清掉「登录已失效」标记。
        """
        try:
            acc = self.store.get(account_id) if account_id else None
        except Exception as exc:  # noqa: BLE001
            return False, f"读账号库失败：{exc}"
        if acc is None:
            return False, "找不到这个账号"
        if self.state.running:
            return False, "已经有任务在跑了，先点「停止运行」再重新登录"
        self.login_expired_hint = ""
        return self.start(
            account_id=acc.id, actions=["like"], max_videos=1, source="profile",
            dry_run=False, mode="login",
        )

