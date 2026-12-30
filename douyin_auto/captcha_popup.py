"""★ v1.5.10（任务 22）：滑块验证码「强制弹窗」提醒 —— **只弹触发验证码的那个账号**。

用户原话：
    「对于**滑块验证码**问题的**强制弹窗**，**只弹触发验证码的浏览器**，**每 20 秒弹一次**，
      **弹三次就停止弹窗**，**不用牵连到其他窗口的弹窗**，只对触发滑动验证码的浏览器窗口进行弹窗就行。」

规则（都能配置：actions.captcha_popup_interval / actions.captcha_popup_max）：
    ① 命中滑块验证码（`on_captcha` 回调当下）→ **立刻**弹第 1 次；
    ② 之后每 interval 秒再弹一次，累计最多 max 次；
    ③ 弹满 max 次 → **停止弹窗**（日志：`滑块验证提醒已结束（已弹满 3 次）`），
       账号上的 need_captcha 标记与"等你 2 分钟手动输入"的老逻辑**一动不动**；
    ④ 期间验证码通过了（`on_captcha_passed`）→ **立刻停止**后续弹窗（日志：`…（已完成验证）`）；
    ⑤ **只对该账号弹**：调度器按 account_id 分槽，请求里带的昵称/id 就是触发账号的，
       别的账号（哪怕同时在跑）只要没触发滑块，就**收不到**任何弹窗；
    ⑥ 同一账号同一时间**只有一个**弹窗：重复触发只更新已有窗口的文案，不新开（见 app.py 工厂）。

为什么这么写（设计取舍）：
    · 本模块**不依赖 Tk / 不依赖 Playwright**：真正"画窗口"的动作交给可注入的
      `popup_factory(request)`，单测注入一个假工厂就能断言"弹了几次、弹的是谁"，
      **不需要开真窗口**；
    · 计时也交给可注入的 `timer_factory(delay, fn)`（默认 threading.Timer），
      单测可以用 0.05 秒这种极小间隔跑真实计时；
    · `notify()` 由**自动化工作线程**调用 —— 本模块只做记账 + 起定时器，
      **绝不阻塞**（默认定时器是 daemon 线程）；工厂实现方（app.py）自己负责
      `root.after(0, …)` 回到 Tk 主线程；
    · 所有状态都在锁里改，多个账号并行跑也互不干扰。
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Any, Callable

#: 「滑块类」验证码的独立特征（命中这些才弹强制提醒；短信/图形验证码只走原来的提示条）
SLIDER_FEATURES: tuple[str, ...] = ("滑块验证", "拖动滑块", "完成验证")

#: 配置读不到时的兜底（用户要求：每 20 秒一次、最多 3 次）
DEFAULT_INTERVAL = 20.0
DEFAULT_MAX = 3


def is_slider_feature(feature: Any) -> bool:
    """特征字符串是不是"滑块类"（纯函数，单测直接断言）。"""
    text = str(feature or "")
    return any(word in text for word in SLIDER_FEATURES)


def _safe_log(logger, level: str, msg: str, *args) -> None:
    """写日志，任何异常都咽掉（提醒功能绝不能因为日志把任务搞挂）。"""
    if logger is None:
        return
    try:
        getattr(logger, level)(msg, *args)
    except Exception:  # noqa: BLE001
        pass


def _thread_timer(delay: float, fn) -> threading.Timer:
    """默认计时器：一个 daemon 线程（不阻塞、不阻止程序退出）。"""
    timer = threading.Timer(max(0.0, float(delay)), fn)
    timer.daemon = True
    timer.start()
    return timer


@dataclass
class CaptchaPopupRequest:
    """一次弹窗请求 —— **内容只含触发验证码的那个账号**（不带任何别的账号信息）。

    `popup_factory(request)` 拿到的就是它；app.py 用它画窗口，单测用它做断言。
    """

    account_id: str
    account_name: str
    feature: str = ""
    index: int = 1
    total: int = DEFAULT_MAX
    interval: float = DEFAULT_INTERVAL
    slider: bool = True

    @property
    def log_word(self) -> str:
        """日志里的说法：`需要完成滑块验证` / `需要完成验证码`。"""
        return "滑块验证" if self.slider else "验证码"

    @property
    def body_word(self) -> str:
        return "滑块验证码" if self.slider else "验证码"

    def title(self) -> str:
        """窗口标题（用户要求：指名道姓，例「需要完成滑块验证」）。"""
        return f"需要完成{self.log_word}"

    def body(self) -> str:
        """窗口正文（用户要求的原话结构 + "还会再弹 N 次"）。"""
        left = max(0, int(self.total) - int(self.index))
        if left > 0:
            tail = f"（本提醒还会再弹 {left} 次，每 {self.interval:g} 秒一次）"
        else:
            tail = "（这是最后一次提醒；之后不再弹窗）"
        return (
            f"账号「{self.account_name}」触发了{self.body_word}，"
            f"请到**那个浏览器窗口**完成验证{tail}"
        )


@dataclass
class _Slot:
    """一个账号的提醒循环（槽）。"""

    account_id: str
    name: str
    feature: str = ""
    interval: float = DEFAULT_INTERVAL
    total: int = DEFAULT_MAX
    slider: bool = True
    count: int = 0
    timer: Any = None
    handle: Any = None


class CaptchaPopupScheduler:
    """按账号分槽的"滑块验证码弹窗"调度器（不依赖 Tk，可单测）。"""

    def __init__(
        self,
        cfg=None,
        logger=None,
        popup_factory: Callable[[CaptchaPopupRequest], Any] | None = None,
        timer_factory: Callable[[float, Callable[[], None]], Any] | None = None,
        close_factory: Callable[[str], Any] | None = None,
        cfg_provider: Callable[[], Any] | None = None,
        slider_only: bool = True,
    ) -> None:
        self._lock = threading.RLock()
        self._slots: dict[str, _Slot] = {}
        self.cfg = cfg
        self.cfg_provider = cfg_provider
        self.logger = logger
        self.popup_factory = popup_factory
        self.close_factory = close_factory
        self.timer_factory = timer_factory or _thread_timer
        #: True = 只有"滑块类"验证码才弹（默认；短信/图形验证码只走原来的提示条）
        self.slider_only = bool(slider_only)
        #: 弹过的每一次请求都留档（单测/排查用）
        self.history: list[CaptchaPopupRequest] = []

    # ---------- 接线（app.py 用） ----------
    def set_popup_factory(self, factory) -> None:
        """注入"画窗口"的工厂（app.py 会传一个做 root.after(0, …) 的函数）。"""
        self.popup_factory = factory

    def set_close_hook(self, hook) -> None:
        """注入"关窗口"的钩子（验证通过 / 不再提醒 / 任务结束时调用）。"""
        self.close_factory = hook

    # ---------- 配置 ----------
    def _cfg_now(self):
        if self.cfg_provider is not None:
            try:
                fresh = self.cfg_provider()
                if fresh is not None:
                    return fresh
            except Exception:  # noqa: BLE001
                pass
        return self.cfg

    def settings(self) -> tuple[float, int]:
        """(提醒间隔秒数, 最多弹几次)。读不到配置就用默认 20 秒 / 3 次。

        · interval <= 0 → 用默认 20 秒；下限夹到 0.01 秒（单测要能传 0.05 秒）；
        · max < 0 当 0（= 完全不弹）；上限 20 次（防手滑填个 9999）。
        """
        cfg = self._cfg_now()
        try:
            interval = float(getattr(cfg.actions, "captcha_popup_interval", DEFAULT_INTERVAL))
        except Exception:  # noqa: BLE001
            interval = DEFAULT_INTERVAL
        try:
            total = int(getattr(cfg.actions, "captcha_popup_max", DEFAULT_MAX))
        except Exception:  # noqa: BLE001
            total = DEFAULT_MAX
        if interval <= 0:
            interval = DEFAULT_INTERVAL
        interval = min(max(interval, 0.01), 3600.0)
        total = min(max(total, 0), 20)
        return interval, total

    # ---------- 命中验证码 ----------
    def notify(
        self,
        account_id: str,
        account_name: str = "",
        feature: str = "",
        logger=None,
        slider: bool | None = None,
    ) -> bool:
        """某账号命中了验证码 → **立刻**弹第 1 次，并排好后面的提醒。

        返回 True = 这个账号的提醒循环已开始（或已在跑）；False = 不弹（配置关了 / 不是滑块类）。
        **绝不做**别的账号的事：请求里只有这个 account_id。
        """
        aid = str(account_id or "").strip()
        if not aid:
            return False
        log = logger if logger is not None else self.logger
        interval, total = self.settings()
        is_slider = is_slider_feature(feature) if slider is None else bool(slider)
        if self.slider_only and not is_slider:
            _safe_log(
                log, "debug",
                "命中的不是滑块类验证码（特征：%s）→ 不弹强制提醒，沿用原来的提示条", feature,
            )
            return False
        if total <= 0:
            _safe_log(
                log, "info",
                "滑块验证提醒已关闭（actions.captcha_popup_max=0）→ 只保留提示条与「需要验证码」标记",
            )
            return False
        name = str(account_name or aid)
        with self._lock:
            slot = self._slots.get(aid)
            if slot is None:
                slot = _Slot(
                    account_id=aid, name=name, feature=str(feature or ""),
                    interval=interval, total=total, slider=is_slider,
                )
                self._slots[aid] = slot
                self._fire(slot, log)
                return True
            # ★ 同一个账号又命中一次：**不叠加窗口、也不重置次数**，只更新文案；
            #   万一定时器丢了（比如被外部取消）就补一个，保证节奏还在。
            slot.name = name
            slot.feature = str(feature or "")
            slot.slider = is_slider
            slot.interval = interval
            slot.total = total
            if slot.timer is None and slot.count < slot.total:
                self._schedule(slot)
            return True

    # ---------- 结束条件 ----------
    def passed(self, account_id: str, logger=None, waited: float = 0.0) -> bool:
        """验证码通过了（on_captcha_passed）→ **立刻停止**这个账号后续的弹窗。"""
        return self.stop(account_id, "已完成验证", logger=logger, close_window=True)

    def mute(self, account_id: str, logger=None) -> bool:
        """用户点了弹窗上的「不再提醒」→ 提前结束（后面不再弹）。"""
        return self.stop(account_id, "用户点了我知道了不再提醒", logger=logger, close_window=True)

    def stop(self, account_id: str, reason: str = "已结束", logger=None, close_window: bool = True) -> bool:
        """停掉某个账号的提醒循环（幂等：没在跑就返回 False，不写日志）。"""
        aid = str(account_id or "").strip()
        with self._lock:
            slot = self._slots.get(aid)
            if slot is None:
                return False
            self._finish(slot, reason, close_window=close_window, log=logger)
            return True

    def stop_all(self, reason: str = "任务已结束", logger=None) -> int:
        """任务收尾：把还在跑的提醒全停掉（返回停了几个）。"""
        with self._lock:
            aids = list(self._slots)
        done = 0
        for aid in aids:
            if self.stop(aid, reason, logger=logger):
                done += 1
        return done

    def dismiss(self, account_id: str, logger=None) -> bool:
        """用户点了「我知道了」/ 在控制台点了「⚠ 需要验证码（点击打开窗口）」→ **关掉这个账号当前的窗口**。

        ★ v1.0.32（用户需求 C）：以前这里只把 `handle` 清掉，**窗口还留在屏幕上** ——
          用户点了账号行那个可点标识之后，右下角那个小弹窗照样亮着 = 重复提醒。
          现在**真的让界面把那个窗口关掉**：`close_factory(account_id)` → app 的队列
          → Tk 主线程销毁那个 Toplevel（见 `app._dismiss_captcha_popup_for`）。

        两条边界（写死）：
          · **只关这一个账号的**：`close_factory` 只收到这一个 `account_id`，
            其它账号的槽 / 窗口 / 计时器**一个都不碰**；
          · **提醒节奏不变**：不取消定时器、不减次数（该弹的还会弹，直到验证通过 / 弹满 / 不再提醒）。

        返回 True = 这个账号的提醒窗口确实被要求关闭了（没有这个账号的槽 → False，不写日志）。
        """
        aid = str(account_id or "").strip()
        if not aid:
            return False
        log = logger if logger is not None else self.logger
        with self._lock:
            slot = self._slots.get(aid)
            if slot is None:
                return False
            slot.handle = None
            close = self.close_factory
        if close is not None:
            try:
                close(aid)
            except Exception as exc:  # noqa: BLE001
                _safe_log(log, "debug", "关滑块验证提醒窗口失败（忽略）：%s", exc)
        _safe_log(log, "info",
                  "已关掉账号「%s」的滑块验证提醒窗口（其它账号的窗口没动；提醒节奏照旧）", aid)
        return True

    # ---------- 查询 / 收尾（单测、控制台用） ----------
    def active_ids(self) -> list[str]:
        with self._lock:
            return list(self._slots)

    def count_of(self, account_id: str) -> int:
        with self._lock:
            slot = self._slots.get(str(account_id or "").strip())
            return int(slot.count) if slot is not None else 0

    def fired_count(self, account_id: str = "") -> int:
        """这个账号（或全部）一共弹了几次 —— 单测断言"只弹 3 次"用。"""
        if not account_id:
            return len(self.history)
        aid = str(account_id or "").strip()
        return sum(1 for r in self.history if r.account_id == aid)

    def reset(self) -> None:
        """清空所有槽和历史（单测收尾用；不写日志）。"""
        with self._lock:
            for slot in list(self._slots.values()):
                if slot.timer is not None:
                    try:
                        slot.timer.cancel()
                    except Exception:  # noqa: BLE001
                        pass
                    slot.timer = None
            self._slots.clear()
            self.history.clear()

    # ---------- 内部 ----------
    def _schedule(self, slot: _Slot) -> None:
        aid = slot.account_id
        try:
            slot.timer = self.timer_factory(slot.interval, lambda: self._on_timer(aid))
        except Exception as exc:  # noqa: BLE001
            slot.timer = None
            _safe_log(self.logger, "debug", "排下一次滑块验证提醒失败（忽略）：%s", exc)

    def _on_timer(self, account_id: str) -> None:
        """定时器到点（在计时线程里）→ 再弹一次。"""
        with self._lock:
            slot = self._slots.get(account_id)
            if slot is None:
                return
            slot.timer = None
            if slot.count >= slot.total:
                self._finish(slot, f"已弹满 {slot.total} 次", close_window=False)
                return
            self._fire(slot)

    def _fire(self, slot: _Slot, log=None) -> None:
        """弹一次（写日志 + 调工厂），并按需排下一次 / 收尾。调用方必须已持锁。"""
        slot.count += 1
        req = CaptchaPopupRequest(
            account_id=slot.account_id,
            account_name=slot.name,
            feature=slot.feature,
            index=slot.count,
            total=slot.total,
            interval=slot.interval,
            slider=slot.slider,
        )
        self.history.append(req)
        _safe_log(
            log if log is not None else self.logger, "info",
            "滑块验证提醒（第 %d/%d 次）：账号「%s」需要完成%s（每 %g 秒提醒一次）",
            req.index, req.total, req.account_name, req.log_word, req.interval,
        )
        if self.popup_factory is not None:
            try:
                slot.handle = self.popup_factory(req)
            except Exception as exc:  # noqa: BLE001
                _safe_log(self.logger, "debug", "弹滑块验证提醒窗口失败（忽略）：%s", exc)
        if slot.count < slot.total:
            self._schedule(slot)
        else:
            self._finish(slot, f"已弹满 {slot.total} 次", close_window=False)

    def _finish(self, slot: _Slot, reason: str, close_window: bool = True, log=None) -> None:
        """结束一个槽：取消定时器 + 写「已结束」日志 + （可选）让界面把窗口关掉。"""
        if slot.timer is not None:
            try:
                slot.timer.cancel()
            except Exception:  # noqa: BLE001
                pass
            slot.timer = None
        self._slots.pop(slot.account_id, None)
        _safe_log(
            log if log is not None else self.logger, "info",
            "滑块验证提醒已结束（%s）：账号「%s」", reason, slot.name,
        )
        if close_window and self.close_factory is not None:
            try:
                self.close_factory(slot.account_id)
            except Exception as exc:  # noqa: BLE001
                _safe_log(self.logger, "debug", "关滑块验证提醒窗口失败（忽略）：%s", exc)
