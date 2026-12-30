r"""★ v1.0.12：**可靠的存活判定** + **重开节流/熔断**（修用户报的"反复打开反复关闭"）。

用户报的现象（原话要点）：
> 「选了这个模式，第一次打开浏览器时弹窗，之后自动最小化；**除了有验证码，否则不再弹窗**；
>   然后**在后台跑**今天那套逻辑。…… 跳出来之后**又自动关闭了浏览器，之后又反复打开反复关闭**，
>   这是**大问题**。」

根因（两条，分开修）：

  【一】**存活判定误判**（v1.0.11 的判定太粗）
      · "**标签页被关**" ≠ "浏览器死了"：切目标时会主动关旧目标的标签
        （`tabswitch.commit_switch`），那是**正常现象**，v1.0.11 却把它当"当前工作页已关闭"→
        判死 → 重开整窗 → 用户在屏幕上看到的就是"反复打开反复关闭"；
      · 追踪"当前工作页"不可靠：`session.page` 可能还指着**已关闭的旧标签**，
        拿它判定必然误判；
      · 最小化状态**绝不能**被当成"无响应/已死"：本模块的探测只用**纯 DOM 查询**
        （`document.readyState` / `documentElement` / `body`），
        **绝不**用 `document.visibilityState` / `requestAnimationFrame` 这类
        "最小化窗口里必然不成立"的东西。

      本模块的判死口径（用户逐条确认过）：
        ① `browser.is_connected() == False` → **死**（`reason=浏览器断开`）；
        ② 连接还在，但**该 profile 的所有页面都已关闭** → **死**（`reason=所有标签页都已关闭`）；
        ③ 连接还在、页面也在，但**连续 ≥ N 秒**每次探测都失败 → **无响应**（`reason=页面连续无响应`）；
        ④ 其余一律算**活着**（标签页被关、窗口被最小化、页面正在导航…全部算活着）。

  【二】没有节流/熔断 → 空转（"杀进程 + 重开"连着做 N 轮）
      `RestartGovernor` 把用户的数字写成硬规则：
        · **同一次运行内**：最多 1 次重开 / **60 秒**；最多 **3** 次重开 / **10 分钟**；
        · 超过 10 分钟窗口的上限 → **停止重开**，退避等待 30s → 60s → 120s（上限 5 分钟）+
          **只记 1 条 WARNING**；
        · 累计重开 **超过 5 次** → 告诉调用方**干净结束**该模式：
          `多次无法稳定保持浏览器 → 已停止「只盯新作品」模式（已处理 N 个，运行 X 分钟）`，
          且**不算"被停止"**；
        · `LoopWatchdog` 杀进程前必须满足：连接还在但**连续 ≥30 秒**所有探测失败，
          **且当前没有正在进行的 recovery**；否则**只记日志、绝不动手**。

日志（用户点名要能在日志里核对的形态，本模块是唯一出口）：
  · `存活判定=活着（pages=2，connected=True）`
  · `存活判定=已死（reason=浏览器断开）`
  · `重开节流：距上次仅 12 秒（<60 秒）→ 等待`
  · `重开熔断：10 分钟内已 3 次 → 退避 60 秒`
  · `多次无法稳定保持浏览器 → 停止模式`
"""

from __future__ import annotations

import re
import time

#: ★ 用户点名的存活判定日志
ALIVE_LOG = "存活判定=活着（pages=%d，connected=%s）"
DEAD_LOG = "存活判定=已死（reason=%s）"
UNRESPONSIVE_LOG = "存活判定=无响应（%s）"
#: ★ 当前工作页失效但窗口里还有别的页面 → 换一个继续（**不**判死）
REBIND_LOG = "当前工作页已失效 → 改用窗口里还活着的另一个标签页继续（pages=%d；窗口/浏览器没死，不重开）"

#: ★ 用户点名的节流 / 熔断日志
THROTTLE_LOG = "重开节流：距上次仅 %.0f 秒（<%.0f 秒）→ 等待"
BREAKER_LOG = "重开熔断：10 分钟内已 %d 次 → 退避 %.0f 秒"
HALT_LOG = "多次无法稳定保持浏览器 → 停止模式（累计重开 %d 次 > 上限 %d 次）"
HALT_REASON = (
    "多次无法稳定保持浏览器 → 已停止%s模式（已处理 %d 个%s，运行 %s 分钟）"
)

#: ★ 看门狗（只在"连接还在但连续探测失败"时才动手）
WATCHDOG_IDLE_LOG = (
    "长循环看门狗：探测已经失败 %.0f 秒，但**当前有恢复正在进行** → 只记日志、不动手"
)
WATCHDOG_WAIT_LOG = (
    "长循环看门狗：探测失败 %.0f 秒（<%.0f 秒）→ 只记日志、不动手"
)

#: 探测脚本（**纯 DOM 查询**，最小化窗口照样成立）
PROBE_JS = (
    "() => ({ready: String(document.readyState || ''),"
    " root: document.documentElement ? 1 : 0,"
    " body: document.body ? 1 : 0,"
    " chars: document.characterSet || ''})"
)

#: 连不上 / 页面没了这类"明确"的异常文本（用来措辞，不用于判死）
_DEAD_TEXT_RE = re.compile(
    r"target (page|closed)|has been closed|browser has been closed|browser is closed|"
    r"connection closed|disconnected|target closed|not connected",
    re.I,
)


def _log(logger, level: str, msg: str, *args) -> None:
    """打日志，绝不让日志本身把流程搞崩（logger 可能是 None）。"""
    if logger is None:
        return
    try:
        getattr(logger, level)(msg, *args)
    except Exception:  # noqa: BLE001
        pass


# ============================================================
#  一、存活判定
# ============================================================
def _open_pages(session) -> list:
    """这个会话的窗口里**还开着**的标签页（拿不到 context 就返回空列表）。"""
    try:
        ctx = getattr(session, "context", None)
        pages = list(getattr(ctx, "pages", []) or [])
    except Exception:  # noqa: BLE001
        return []
    out = []
    for p in pages:
        try:
            if not p.is_closed():
                out.append(p)
        except Exception:  # noqa: BLE001
            continue
    return out


def browser_page_count(session) -> int:
    """窗口里还开着几个标签页（日志证据用）。"""
    return len(_open_pages(session))


def probe_page(page, logger=None, timeout_ms: int = 2500) -> dict | None:
    """在页面上跑一次**纯 DOM** 探测。

    返回探测到的 dict（`{"ready":..., "root":1, "body":1}`）或 `None`（探测失败/无响应）。
    探测用的 JS **不看** `document.visibilityState` / `requestAnimationFrame` ——
    最小化的窗口里那两个必然不成立，会误判成"死了"。

    `timeout_ms` 走 `page.evaluate(..., timeout=...)`（Playwright 支持；假 page 不吃这个
    参数时自动退回不高超时的那次调用）—— 真机上"页面彻底卡死"也不会把探测线程挂住。
    """
    if page is None:
        return None
    try:
        from .selectors import eval_js
    except Exception:  # noqa: BLE001
        return None
    try:
        out = eval_js(page, PROBE_JS, logger=None, timeout=int(timeout_ms or 2500))
    except TypeError:
        try:
            out = eval_js(page, PROBE_JS, logger=None)
        except Exception:  # noqa: BLE001
            return None
    except Exception:  # noqa: BLE001 - 探测失败 = 这一次没响应（由调用方按"连续失败"处理）
        return None
    return out if isinstance(out, dict) else None


class Liveness:
    """★ v1.0.12：一个会话的"存活判定器"（可测；线程本地，每个模式一个）。

    单测注入假时钟（`clock=`）+ 假 page（`probe=`）就能把 ①②③④ 四种情况全跑一遍。
    """

    def __init__(self, logger=None, *, interval: float = 10.0, unresponsive_after: float = 10.0,
                 probe_wait: float = 20.0, clock=None, mode_label: str = "长循环",
                 probe=None) -> None:
        self.logger = logger
        self.interval = max(0.0, float(interval or 0.0))
        self.unresponsive_after = max(0.0, float(unresponsive_after or 0.0))
        self.probe_wait = max(0.0, float(probe_wait or 0.0))
        self._clock = clock or time.time
        self.mode_label = str(mode_label or "长循环")
        #: 可以注入假探测函数（单测）：`probe(page) -> dict|None`
        self.probe = probe
        self.session = None
        self.page = None
        self.reason = ""
        self.dead = False
        self.unresponsive = False
        self.probes = 0                 # 真正跑过的探测次数（节流证据）
        self._last = None               # (时间, 结果) —— 节流缓存
        self._fail_at = None            # 连续失败的起点（时间）
        self._fail_calls = 0            # 连续失败的调用次数
        self._logged_alive = False      # "活着"只记一次（避免刷屏）

    # ---------- 小工具 ----------
    def now(self) -> float:
        try:
            return float(self._clock())
        except Exception:  # noqa: BLE001
            return 0.0

    def reset(self) -> None:
        """重开之后调用：清掉失败连续计数（新窗口从零开始算）。"""
        self._fail_at = None
        self._fail_calls = 0
        self._last = None
        self.dead = False
        self.unresponsive = False
        self.reason = ""

    def set_session(self, session) -> None:
        """★ 恢复重开之后**换新会话**（并把探测状态清零）。"""
        if session is not self.session:
            self.reset()
        self.session = session
        self.page = None

    @property
    def fail_seconds(self) -> float:
        """"连续探测失败"已经持续了多少秒（看门狗用它判断 ≥30 秒）。"""
        if self._fail_at is None:
            return 0.0
        return max(0.0, self.now() - float(self._fail_at))

    # ---------- 探测（带节流缓存） ----------
    def _probe(self, page):
        now = self.now()
        if self._last is not None and (now - self._last[0]) < self.interval:
            return self._last[1]
        fn = self.probe
        if fn is None:
            out = probe_page(page, self.logger)
        else:
            try:
                out = fn(page)
            except Exception:  # noqa: BLE001
                out = None
        self.probes += 1
        self._last = (now, out)
        return out

    def _wait_plan(self, page):
        """页面连续不响应超过阈值 → 返回等待时长（None = 还没到阈值）。"""
        if self._fail_at is None or self._fail_calls < 2:
            return None
        spent = self.now() - float(self._fail_at)
        if spent < self.unresponsive_after:
            return None
        self.unresponsive = True
        self.dead = False
        wait = max(0.0, self.probe_wait - spent)
        self.reason = (
            "页面连续无响应（已经 %.0f 秒；连接还在，所以不算浏览器死，先等待重试）" % spent
        )
        return {"unresponsive": True, "wait": wait, "spent": spent}

    def check(self, page=None, _log_it: bool = True) -> dict:
        """判一次存活，返回 `{"alive","dead","unresponsive","reason","pages","connected","wait"}`。"""
        sess = self.session
        page = page if page is not None else self.page
        if page is None and sess is not None:
            try:
                page = getattr(sess, "page", None)
            except Exception:  # noqa: BLE001
                page = None
        self.page = page
        if sess is None:
            self.dead, self.unresponsive = False, False
            self.reason = ""
            return {"alive": True, "dead": False, "unresponsive": False, "reason": "",
                    "pages": 0, "connected": True, "wait": 0.0}
        from .alive import browser_alive, page_alive

        connected = bool(browser_alive(sess))
        pages_now = _open_pages(sess)
        npages = len(pages_now)
        if not connected:
            self.dead, self.unresponsive = True, False
            self.reason = "浏览器断开"
            if _log_it:
                _log(self.logger, "warning", DEAD_LOG, self.reason)
            return {"alive": False, "dead": True, "unresponsive": False, "reason": self.reason,
                    "pages": npages, "connected": False, "wait": 0.0}
        if npages <= 0 and not page_alive(page):
            self.dead, self.unresponsive = True, False
            self.reason = "所有标签页都已关闭"
            if _log_it:
                _log(self.logger, "warning", DEAD_LOG, self.reason)
            return {"alive": False, "dead": True, "unresponsive": False, "reason": self.reason,
                    "pages": 0, "connected": True, "wait": 0.0}
        if not page_alive(page):
            # ★ "标签页被关"绝不等于"浏览器死了"：窗口里还有活着的页面就换一个用
            alt = self._pick_other(pages_now, page)
            if alt is not None:
                self.page = alt
                self._fail_at, self._fail_calls = None, 0
                self._last = None
                if _log_it:
                    _log(self.logger, "info", REBIND_LOG, npages)
                return {"alive": True, "dead": False, "unresponsive": False, "reason": "",
                        "pages": npages, "connected": True, "wait": 0.0, "rebind": alt}
            self.dead, self.unresponsive = True, False
            self.reason = "当前工作页已关闭，且窗口里没有别的可用标签页"
            if _log_it:
                _log(self.logger, "warning", DEAD_LOG, self.reason)
            return {"alive": False, "dead": True, "unresponsive": False, "reason": self.reason,
                    "pages": npages, "connected": True, "wait": 0.0}
        out = self._probe(page)
        if out is None:
            self._fail_calls += 1
            if self._fail_at is None:
                self._fail_at = self.now()
            if not browser_alive(sess):
                self.dead, self.unresponsive = True, False
                self.reason = "浏览器断开（探测时发现连接已经掉了）"
                if _log_it:
                    _log(self.logger, "warning", DEAD_LOG, self.reason)
                return {"alive": False, "dead": True, "unresponsive": False, "reason": self.reason,
                        "pages": npages, "connected": False, "wait": 0.0}
            plan = self._wait_plan(page)
            if plan is None:
                # 连接还在、只是这一次没响应 → 按用户口径**先算活着**（宁可等，也不误判重开）
                self.dead, self.unresponsive, self.reason = False, False, ""
                if _log_it and self._fail_calls == 1:
                    _log(self.logger, "debug",
                         "探测这一次没响应（连接还在；%s 秒内再确认一次，先不当它死）",
                         int(self.unresponsive_after))
                return {"alive": True, "dead": False, "unresponsive": False, "reason": "",
                        "pages": npages, "connected": True, "wait": 0.0}
            if _log_it:
                _log(self.logger, "warning", UNRESPONSIVE_LOG, self.reason)
            return {"alive": False, "dead": False, "unresponsive": True, "reason": self.reason,
                    "pages": npages, "connected": True, "wait": float(plan["wait"])}
        # 探测成功 → 活着（并清掉连续失败计数）
        self._fail_at, self._fail_calls = None, 0
        self.dead, self.unresponsive, self.reason = False, False, ""
        if _log_it and not self._logged_alive:
            self._logged_alive = True
            _log(self.logger, "info", ALIVE_LOG, npages, connected)
        return {"alive": True, "dead": False, "unresponsive": False, "reason": "",
                "pages": npages, "connected": True, "wait": 0.0}

    def _pick_other(self, pages_now, page):
        cur_id = id(page) if page is not None else -1
        for p in pages_now:
            if id(p) != cur_id:
                return p
        return None


# ============================================================
#  二、重开节流 / 熔断
# ============================================================
class RestartGovernor:
    """★ v1.0.12：**重开节流 + 熔断 + 累计上限**（用户数字写死在这里）。

    用户口径（逐条对着实现）：
      · 同一次运行内最多 **1 次重开 / 60 秒**；
      · 最多 **3 次重开 / 10 分钟**，超过就**停止重开**，退避 30s → 60s → 120s（上限 5 分钟），
        **只记 1 条 WARNING**；
      · 累计重开**超过 5 次** → 调用方**干净结束**该模式（**不算"被停止"**）；
      · 绝不"杀进程 + 重开"连着做两轮以上而不等待 —— 这里用 `should_restart()` 卡死。
    """

    def __init__(self, logger=None, *, min_interval: float = 60.0, window: float = 600.0,
                 max_per_window: int = 3, backoff_base: float = 30.0, backoff_max: float = 300.0,
                 halt_after: int = 5, clock=None, mode_label: str = "长循环",
                 noun: str = "作品", retry_wait: float = 30.0) -> None:
        self.logger = logger
        self.min_interval = max(0.0, float(min_interval or 0.0))
        self.window = max(1.0, float(window or 600.0))
        self.max_per_window = max(1, int(max_per_window or 1))
        self.backoff_base = max(0.0, float(backoff_base or 0.0))
        self.backoff_max = max(self.backoff_base, float(backoff_max or 300.0))
        self.halt_after = max(1, int(halt_after or 1))
        self.retry_wait = max(0.0, float(retry_wait or 0.0))
        self._clock = clock or time.time
        self.mode_label = str(mode_label or "长循环")
        self.noun = str(noun or "作品")
        self.reopens = 0                # 累计重开次数
        self.times: list = []           # 每次重开的时间
        self.halted = False             # 超过累计上限 → 调用方干净结束
        self.notes = 0                  # 熔断 WARNING 条数（单测断言"只 1 条"）
        self.throttles = 0              # 被节流挡住几次
        self.last_hint = 0.0            # 最近一次"还要等多久"
        self.last_kind = ""             # "throttle" / "breaker"

    def now(self) -> float:
        try:
            return float(self._clock())
        except Exception:  # noqa: BLE001
            return 0.0

    @property
    def last_at(self) -> float:
        return float(self.times[-1]) if self.times else 0.0

    @property
    def over_limit(self) -> bool:
        """累计重开是否已经**超过**上限（默认 5 次）→ 调用方该干净结束了。"""
        return bool(self.halted) or int(self.reopens) > int(self.halt_after)

    # ---------- 决策 ----------
    def should_restart(self, _log_it: bool = True) -> bool:
        """能不能现在重开？返回 **bool**（False 时看 `last_hint` / `last_kind`）。

        · 距上次 < 60 秒 → 不允许（记 `重开节流：…`，等 `60 - 距上次` 秒）；
        · 10 分钟内已 ≥3 次 → 不允许（记 `重开熔断：…`，退避 30s→60s→120s，上限 300 秒）；
        · 超过累计上限（>5 次）→ **不允许且 halted=True**（调用方干净结束该模式）。
        """
        now = self.now()
        # ★ v1.0.12：累计重开已经**超过上限** → 从此**一次都不再重开**（干净结束该模式）
        if self.over_limit:
            self.halted = True
            self.last_hint, self.last_kind = 0.0, "halt"
            if _log_it:
                _log(self.logger, "warning", HALT_LOG, self.reopens, self.halt_after)
            return False
        if self.times:
            distance = now - self.last_at
            if distance < self.min_interval:
                self.throttles += 1
                wait = max(0.0, self.min_interval - distance)
                self.last_hint, self.last_kind = wait, "throttle"
                if _log_it:
                    _log(self.logger, "info", THROTTLE_LOG, distance, self.min_interval)
                return False
        recent = [t for t in self.times if (now - t) < self.window]
        if len(recent) >= self.max_per_window:
            # 用户口径：10 分钟内**第 4 次**（= 已满 3 次之后再要一次）就退避 **60 秒**，
            # 之后 120s → 240s（上限 5 分钟）
            over = len(recent) - self.max_per_window + 2
            wait = min(self.backoff_max, self.backoff_base * (2 ** max(0, over - 1)))
            self.notes += 1
            self.last_hint, self.last_kind = wait, "breaker"
            if _log_it:
                _log(self.logger, "warning", BREAKER_LOG, len(recent), wait)
            if self.reopens > self.halt_after:
                self.halted = True
                if _log_it:
                    _log(self.logger, "warning", HALT_LOG, self.reopens, self.halt_after)
            return False
        return True

    # ---------- 记账 ----------
    def note_reopen(self, _log_it: bool = True) -> bool:
        """记一次"真的重开了"（在 **reopen 动作之前**调）。返回 False = 已达累计上限。"""
        self.reopens += 1
        self.times.append(self.now())
        if self.reopens > self.halt_after:
            self.halted = True
            if _log_it:
                _log(self.logger, "warning", HALT_LOG, self.reopens, self.halt_after)
            return False
        return True

    def note_success(self, _log_it: bool = True) -> None:
        """一次成功的重开 → 记一条 INFO（成功不改上限；每 10 分钟的窗口计数照旧）。"""
        if _log_it:
            _log(self.logger, "info",
                 "重开成功（本次运行第 %d 次；节流=1 次/%.0f 秒，熔断=%d 次/%.0f 分钟）",
                 self.reopens, self.min_interval, self.max_per_window, self.window / 60.0)

    # ---------- 收尾文案 ----------
    def halt_text(self, processed: int = 0, minutes: float = 0.0) -> str:
        """用户点名的"干净结束"文案（**不算"被停止"**）。"""
        return HALT_REASON % (self.mode_label, int(processed or 0), self.noun,
                              ("%g" % float(minutes or 0.0)))

    @property
    def wait_hint(self) -> float:
        """最近一次被挡住时建议的等待秒数。"""
        return float(self.last_hint or 0.0)

    def snapshot(self) -> dict:
        """给日志/看门狗用的只读快照。"""
        return {"reopens": self.reopens, "halted": self.halted, "over_limit": self.over_limit,
                "notes": self.notes, "throttles": self.throttles, "last_at": self.last_at}


__all__ = [
    "ALIVE_LOG",
    "BREAKER_LOG",
    "DEAD_LOG",
    "HALT_LOG",
    "HALT_REASON",
    "Liveness",
    "PROBE_JS",
    "REBIND_LOG",
    "RestartGovernor",
    "THROTTLE_LOG",
    "UNRESPONSIVE_LOG",
    "WATCHDOG_IDLE_LOG",
    "WATCHDOG_WAIT_LOG",
    "browser_page_count",
    "probe_page",
]
