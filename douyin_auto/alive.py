r"""★ v1.0.11：长循环的「存活判定 + 有界恢复 + 关闭来源证据」。

用户报的现象（原话）：
> 「控制台求值异常，而且浏览器窗口也关闭了」

日志里每秒一条：
    12:33:38 | DEBUG | [示例账号] eval_js 求值异常：Target page, context or browser has been closed
    12:33:39 | DEBUG | [示例账号] eval_js 求值异常：Target page, context or browser has been closed

根因（三条）：
  ① **判定后置于求值**：长循环（new_works / monitor / browse / runner 的作品循环）里
     每个取数点都直接调 `eval_js`，页面死了也照样调 → 每个调用点各记一行 DEBUG → 刷屏；
  ② **没有恢复**：窗口被关之后循环继续在死页面上跑，永远不自愈；
  ③ **不知道是谁关的**：窗口可能是批处理层（`control._worker_batch` 算完目标数就
     `session_reuse.close_account`）、可能是强制停止、也可能是用户手动关/崩溃 ——
     日志里没有任何证据。

本模块提供三件事（都被单测覆盖，假 page / 假 context / 假时钟即可测）：

  【一】存活判定（**优先于求值**）
      `page_alive()` / `context_alive()` / `browser_alive()` / `session_alive()`
      `dead_reason()`：一口气把 page / context / browser / 会话标记都看一遍，
      返回""表示还活着，否则返回给用户看的一句原因。
      ★ 鸭子类型友好：假对象没有 `is_closed()` / `is_connected()` 一律当"活着"
        （老单测里的假 page 就是这么用的，行为不变）。

  【二】有界恢复 `Recovery`
      · 记**一条 WARNING**（不是 DEBUG，且同类错误在恢复尝试期间**最多每 30 秒一条**）：
        `浏览器/页面已关闭（原因未知）→ 尝试重新打开（第 1 次）`
      · 调 `reopen()` 重新走一遍打开流程（窗口池 + 登录态 + 重新进目标主页）；
      · 单次失败 → 等 30 秒再试一次；连续失败 **3 次** → `exhausted=True`，
        由循环**干净结束**该模式并给出总结：
        `多次无法恢复浏览器 → 已停止「只盯新作品」模式（已处理 N 个新作品，运行 X 分钟）`
      · ★ 恢复成功 → 返回 True，**什么都不重置**（已处理状态 / 轮次 / 剩余时间都保留）。

  【三】"是谁关的窗口"证据
      `close_by_tag()` / `note_close()`：所有关窗路径统一往日志里写
        `close_by=worker_batch(keep_win=False)` / `close_by=force_stop` /
        `close_by=user_or_external` / `close_by=new_works_end` …
      外部关闭（用户手动关 / 崩溃）由浏览器上下文与页面的 `close` 事件兜住，
      记成 `close_by=user_or_external`。
"""

from __future__ import annotations

import time

from .errors import PageGone, is_target_closed_error

#: ★ 用户点名的恢复日志（单测按原文断言）
RECOVER_TRY_LOG = "浏览器/页面已关闭（原因未知）→ 尝试重新打开（第 %d 次）"
RECOVER_OK_LOG = "浏览器/页面已重新打开（第 %d 次尝试成功）→ 继续当前模式（已处理状态/轮次/剩余时间全部保留）"
RECOVER_WAIT_LOG = "重新打开失败（第 %d 次）→ 等 %.0f 秒后再试一次"
RECOVER_GIVEUP_LOG = (
    "多次无法恢复浏览器（连续 %d 次都没成功）→ 已停止%s模式（已处理 %d 个%s，运行 %s 分钟）"
)
CLOSE_BY_LOG = "关闭%s：close_by=%s（%s）"
PROTECT_SKIP_LOG = "长循环保护：%s，**不关窗**（close_by=%s）→ 该模式跑完自己收尾"
#: ★ 该模式没有"重新打开浏览器"的能力时（只浏览这类）→ 干净停下，不再空转刷屏
NO_REOPEN_STOP_LOG = (
    "浏览器/页面已关闭（原因未知）→ 已停止%s模式（不再在死页面上空转；"
    "已处理 %d 个%s，运行 %s 分钟）"
)

#: 恢复默认参数（用户口径：连续失败 3 次 / 单次失败等 30 秒）
MAX_RECOVER_ATTEMPTS = 3
RECOVER_RETRY_WAIT = 30.0
#: 同类错误日志的冷却时间（用户口径：最多每 30 秒记一条）
LOG_COOLDOWN = 30.0


# ============================================================
#  一、存活判定（鸭子类型友好：拿不到属性 = 活着）
# ============================================================
def _call_bool(obj, name: str, default: bool) -> bool:
    """调 obj.name() 取布尔；没有这个方法 / 调用炸了 → 返回 default。"""
    fn = getattr(obj, name, None)
    if not callable(fn):
        return default
    try:
        return bool(fn())
    except Exception:  # noqa: BLE001
        return False


def page_alive(page) -> bool:
    """页面还在（没被关掉）→ True。

    ★ 没有 `is_closed()` 的假对象（老单测的 FakePage）当"活着"：行为与 v1.0.10 一致。
    """
    if page is None:
        return False
    if not callable(getattr(page, "is_closed", None)):
        return True
    return _call_bool(page, "is_closed", True) is False


def page_gone(page) -> bool:
    """页面是不是"明确已经关掉了"（拿不到 is_closed 的假对象 → False，即没关）。"""
    if page is None:
        return True
    if not callable(getattr(page, "is_closed", None)):
        return False
    return not page_alive(page)


def context_alive(context) -> bool:
    """浏览器上下文还在 → True（没有 `is_closed()` 的假对象当"活着"）。"""
    if context is None:
        return False
    if not callable(getattr(context, "is_closed", None)):
        return True
    return _call_bool(context, "is_closed", True) is False


def browser_alive(session) -> bool:
    """会话里的 browser 还连着 → True。

    · `session.context.browser` / `session.browser` 上取 `is_connected()`；
    · 拿不到 browser（假会话）→ 当"活着"（行为与旧版一致，不会误判）。
    """
    if session is None:
        return False
    br = None
    for path in (("context", "browser"), ("browser",)):
        obj = session
        try:
            for name in path:
                obj = getattr(obj, name, None)
                if obj is None:
                    break
        except Exception:  # noqa: BLE001
            obj = None
        if obj is not None:
            br = obj
            break
    if br is None:
        return True
    if not callable(getattr(br, "is_connected", None)):
        return True
    return _call_bool(br, "is_connected", True) is True


def session_alive(session) -> bool:
    """这个窗口会话还能用吗？

    判据（任一为"死"就算死）：
      · `_closed` / `_force_closed`（`BrowserSession.mark_dead()` 会置上）；
      · `is_open()`（有这个方法时）；
      · context 是否还活着；
      · browser 是否还连着（`is_connected()`）。
    """
    if session is None:
        return False
    for flag in ("_closed", "_force_closed"):
        try:
            if bool(getattr(session, flag, False)):
                return False
        except Exception:  # noqa: BLE001
            pass
    if callable(getattr(session, "is_open", None)):
        if not _call_bool(session, "is_open", True):
            return False
    ctx = None
    try:
        ctx = getattr(session, "context", None)
    except Exception:  # noqa: BLE001
        ctx = None
    if ctx is not None and not context_alive(ctx):
        return False
    return browser_alive(session)


def dead_reason(page=None, context=None, session=None) -> str:
    """把 page / context / session 一口气看一遍。

    返回 ""（都活着）或一句给用户看的原因（也用于 `PageGone(...)`）。
    """
    if session is not None:
        try:
            if bool(getattr(session, "_force_closed", False)):
                return "浏览器已被强制关闭（停止运行）"
        except Exception:  # noqa: BLE001
            pass
        try:
            if bool(getattr(session, "_closed", False)):
                return "浏览器窗口已经关闭"
        except Exception:  # noqa: BLE001
            pass
    if context is not None and not context_alive(context):
        return "浏览器上下文已经关闭"
    if session is not None and not session_alive(session):
        if not browser_alive(session):
            return "浏览器已断开连接（窗口被关闭或崩溃）"
        return "浏览器会话已经结束"
    if page is not None and page_gone(page):
        return "页面已经关闭"
    return ""


def gone_error(page=None, context=None, session=None, where: str = "") -> PageGone:
    """按当前状态造一个 `PageGone`（reason 为空时给一句兜底文案）。"""
    return PageGone(dead_reason(page=page, context=context, session=session) or "页面/上下文/浏览器已关闭",
                    where=where)


def is_page_gone(exc: object) -> bool:
    """这个异常是不是"页面/浏览器没了"（`PageGone` 或 Playwright 的关闭类报错）。"""
    if isinstance(exc, PageGone):
        return True
    return is_target_closed_error(exc)


# ============================================================
#  三、"是谁关的窗口"证据
# ============================================================
def close_by_tag(session, default: str = "user_or_external") -> str:
    """读会话上记着的"谁关的"；没有记录 = **外部关闭**（用户手动关 / 崩溃）。"""
    try:
        tag = str(getattr(session, "_close_by", "") or "")
    except Exception:  # noqa: BLE001
        tag = ""
    return tag or str(default or "user_or_external")


def mark_close_by(session, tag: str) -> None:
    """在调用 `close()/close_all()` **之前**打上调用方标记（供日志与事件回调使用）。"""
    if session is None:
        return
    try:
        setattr(session, "_close_by", str(tag or "unknown"))
    except Exception:  # noqa: BLE001
        pass


def note_close(logger, what: str, close_by: str, detail: str = "") -> None:
    """统一记一条 `close_by=…`（三种来源都能一眼看出）。"""
    if logger is None:
        return
    try:
        logger.info(CLOSE_BY_LOG, str(what or "窗口"), str(close_by or "unknown"), str(detail or ""))
    except Exception:  # noqa: BLE001
        pass


# ============================================================
#  二、有界恢复
# ============================================================
class Recovery:
    """长循环的"有界恢复"小状态机（线程本地，一个模式一个）。

    用法（循环里）：

        guard = alive.Recovery(logger, mode_label="「只盯新作品」")
        ...
        why = alive.dead_reason(page=page, session=session)
        if why:
            if not guard.recover(reopen=hk.reopen, why=why, sleep=hk.sleep):
                reason = guard.giveup_text(processed, noun="新作品", minutes=elapsed)
                logger.warning(reason)
                break            # ← **干净结束**，不算"被停止"
            continue             # ← 恢复成功：继续当前模式（什么都不重置）
    """

    def __init__(self, logger=None, *, max_attempts: int = MAX_RECOVER_ATTEMPTS,
                 retry_wait: float = RECOVER_RETRY_WAIT, log_cooldown: float = LOG_COOLDOWN,
                 clock=None, mode_label: str = "长循环", governor=None, liveness=None,
                 noun: str = "作品") -> None:
        self.logger = logger
        self.max_attempts = max(1, int(max_attempts or 1))
        self.retry_wait = max(0.0, float(retry_wait or 0.0))
        self.log_cooldown = max(0.0, float(log_cooldown or 0.0))
        self._clock = clock or time.time
        self.mode_label = str(mode_label or "长循环")
        self.noun = str(noun or "作品")
        self.attempts = 0                 # 已经失败的次数（成功一次就清零）
        self.exhausted = False
        self.notes = 0                    # 真正打出去的 WARNING 条数（单测断言"只一条"）
        self.attempts_made = 0            # reopen() 被调用的次数（单测断言"调 1 次"）
        self._last_note_at = -1e9
        self.last_why = ""
        #: ★ 真机校准用：是不是"正在被停止"的时候发现页面没了（那就别报"无法恢复"）
        self.stopped_during_recover = False
        #: ★ v1.0.12：重开节流/熔断（没给就按用户口径现造一个）
        if governor is None:
            from .liveness import RestartGovernor

            governor = RestartGovernor(
                logger, mode_label=self.mode_label, noun=self.noun,
                clock=self._clock, retry_wait=self.retry_wait,
            )
        self.governor = governor
        #: ★ v1.0.12：存活判定器（看门狗靠它判断"连接还在但探测失败多久"）
        self.liveness = liveness
        #: ★ v1.0.12：正在恢复中（看门狗据此**绝不动手**）
        self.in_progress = False
        #: ★ v1.0.12：这次运行有没有被"节流/熔断"挡下来过（真机报告要贴证据）
        self.throttled = 0
        #: ★ v1.0.12：累计重开超过上限 → 调用方**干净结束**该模式
        self.halted = False
        #: ★ v1.0.12：最近一次"被挡下来"建议等多久
        self.wait_hint = 0.0

    # ---------- 日志（同一条错误最多每 log_cooldown 秒记一条） ----------
    def should_log(self) -> bool:
        try:
            now = float(self._clock())
        except Exception:  # noqa: BLE001
            now = 0.0
        if self.log_cooldown <= 0 or (now - self._last_note_at) >= self.log_cooldown:
            self._last_note_at = now
            return True
        return False

    def _warn(self, msg: str, *args) -> bool:
        if not self.should_log():
            return False
        self.notes += 1
        if self.logger is None:
            return True
        try:
            self.logger.warning(msg, *args)
        except Exception:  # noqa: BLE001
            pass
        return True

    # ---------- 恢复 ----------
    def need_restart(self, _log_it: bool = True) -> bool:
        """★ v1.0.12：现在**允许**重开吗？（用户口径：1 次/60 秒、3 次/10 分钟）

        不允许时会把"节流 / 熔断"写进日志（**用户点名要能在日志里核对**），
        并把建议等待秒数放进 `self.wait_hint`；调用方按它等待后**再**调本函数。
        """
        if self.governor is None:
            return True
        try:
            allow = bool(self.governor.should_restart(_log_it=_log_it))
        except Exception:  # noqa: BLE001
            return True
        if allow:
            return True
        self.throttled += 1
        self.wait_hint = float(getattr(self.governor, "last_hint", 0.0) or 0.0)
        if getattr(self.governor, "over_limit", False) or self.halted:
            # ★ 累计重开超过上限（默认 5 次）→ **干净结束**该模式（调用方据此 break）
            self.halted = True
            self.exhausted = True
            self.wait_hint = 0.0
        return False

    def recover(self, reopen=None, *, why: str = "", sleep=None, where: str = "") -> bool:
        """发现页面/浏览器已死 → **一次**"节流 + 有界"的重开尝试。返回 True = 恢复成功。

        · 一次调用 = 最多**一次** `reopen()`（★ v1.0.12：节流在 `RestartGovernor` 里，
          不再在一次调用里"等 30 秒偷偷再试一下"）；
        · 被节流/熔断挡下来 → 返回 False，`exhausted` 保持 False，
          建议等待秒数放在 `self.wait_hint`（调用方有自己的可中断 sleep）；
        · 失败次数达到 `max_attempts`（默认 3）或累计重开超过上限 → `exhausted=True`
          （调用方**干净结束**该模式）；
        · 成功 → `attempts` 清零、返回 True（循环照旧继续，状态全部保留）。
        """
        if reopen is None:
            self.exhausted = True
            return False
        self.last_why = str(why or self.last_why or "原因未知")
        if not self.need_restart():
            # ★ 被节流/熔断挡下来：**这次不重开**、也不计入 max_attempts。
            #   等待交给调用方（它有自己的可中断 sleep + 停止令牌）。
            if self.wait_hint <= 0:
                self.wait_hint = max(self.retry_wait, 1.0)
            return False
        self.in_progress = True
        try:
            self.attempts += 1
            n = self.attempts
            self._warn(RECOVER_TRY_LOG, n)
            if n == 1 and self.logger is not None:
                # ★ 真机排查用（用户点名的 WARNING 文案不能改，所以原因单独记一条 INFO）
                try:
                    self.logger.info("恢复原因：%s（先判存活、再决定要不要重新打开）", self.last_why)
                except Exception:  # noqa: BLE001
                    pass
            self.attempts_made += 1
            if self._try(reopen, where):
                return self._ok(n)
            # ---- 失败：记账（重开次数 / 节流窗口）----
            if self.governor is not None:
                try:
                    self.governor.note_reopen(_log_it=True)
                    if getattr(self.governor, "over_limit", False):
                        self.halted = True
                        self.exhausted = True
                        return False
                except Exception as exc:  # noqa: BLE001
                    self._warn("重开记账失败（忽略，继续按有界策略处理）：%s", exc)
            if self.halted:
                self.exhausted = True
                return False
            if n >= self.max_attempts:
                self.exhausted = True
                return False
            # 还允许再试：告诉调用方等多久（它等完会再调一次本函数）
            self._warn(RECOVER_WAIT_LOG, n, self.retry_wait)
            self._sleep(sleep, self.retry_wait)
            self.wait_hint = max(float(self.retry_wait or 0.0), 30.0)
            return False
        finally:
            self.in_progress = False

    def _ok(self, n: int) -> bool:
        self.attempts = 0
        self.exhausted = False
        self.halted = False
        self._last_note_at = -1e9          # 下次出事还能立刻记一条
        if self.governor is not None:
            try:
                self.governor.note_success(_log_it=True)
            except Exception:  # noqa: BLE001
                pass
        if self.logger is not None:
            try:
                self.logger.info(RECOVER_OK_LOG, n)
            except Exception:  # noqa: BLE001
                pass
        return True

    def _try(self, reopen, where: str) -> bool:
        try:
            return bool(reopen())
        except Exception as exc:  # noqa: BLE001
            if self.logger is not None and self.should_log():
                try:
                    self.logger.warning("重新打开浏览器时出错（第 %d 次尝试，继续按有界策略处理）：%s",
                                        self.attempts, exc)
                except Exception:  # noqa: BLE001
                    pass
            return False

    def _sleep(self, sleep, secs: float) -> None:
        if secs <= 0:
            return
        if sleep is not None:
            try:
                sleep(secs)
                return
            except Exception as exc:  # noqa: BLE001
                # ★ v1.0.19（本次）⑥：**"停止运行"不能在这里被吞掉** ——
                #   老代码把 `RunAborted` 一起 catch 了 → 用户点了停止还要等满
                #   30~120 秒的恢复退避。现在：是"停止"就**原样抛出去**（秒停），
                #   其它异常照旧吞掉（退避失败不能影响恢复策略本身）。
                try:
                    from .control import RunAborted as _RunAborted

                    is_abort = isinstance(exc, _RunAborted)
                except Exception:  # noqa: BLE001
                    is_abort = False
                if is_abort or isinstance(exc, KeyboardInterrupt):
                    raise
                return
        time.sleep(secs)                   # pragma: no cover - 真机路径

    # ---------- 干净结束 ----------
    def giveup_text(self, processed: int = 0, *, noun: str = "新作品", minutes: float = 0.0) -> str:
        """用户点名的总结日志（`%s` 是模式名，本类只给「」里的部分）。"""
        return RECOVER_GIVEUP_LOG % (
            self.max_attempts, self.mode_label, int(processed or 0), str(noun or "作品"),
            ("%g" % float(minutes or 0.0)),
        )


# ============================================================
#  二·补、卡死看门狗（真机第 3 次实测发现的边界情况）
# ------------------------------------------------------------
#  现象：**杀掉 Chrome 进程**（比"手动关窗口"更狠）之后，工作线程可能**卡在一个
#  Playwright 调用里**（例如 `context.new_page()` / `page.goto()`，它们没有超时），
#  于是"存活判定"根本没机会执行 —— 循环既不刷屏也不自愈，就是不动了。
#
#  修法：长循环期间挂一个独立守护线程，每 `interval` 秒检查一次；
#  发现会话/浏览器已经不可用 → 打**一条** WARNING + 用 `prockill`
#  （有安全阀：只杀这个 profile 的浏览器进程）把浏览器进程结束掉 ——
#  那次卡住的调用会立刻报错返回，长循环就能走到存活判定 + 有界恢复。
# ============================================================
WATCHDOG_KILL_LOG = (
    "长循环看门狗：浏览器/会话已不可用（%s）→ 结束该 profile 的浏览器进程，"
    "让卡住的页面调用立刻报错返回（然后由存活判定决定要不要重新打开）"
)
WATCHDOG_ERR_LOG = "长循环看门狗检查出错（忽略，继续看门）：%s"
#: ★ v1.0.12：连接还在、只是"探测失败"时，看门狗要等这么久才允许动手（用户口径：≥30 秒）
WATCHDOG_PROBE_FAIL_SECONDS = 30.0
#: ★ v1.0.12：用户点名的三条"只记日志不动手"的日志
WATCHDOG_HOLD_RECOVERY_LOG = (
    "长循环看门狗：连接还在、探测已经失败 %.0f 秒，但**当前有恢复正在进行** → 只记日志、不动手"
)
WATCHDOG_HOLD_WAIT_LOG = (
    "长循环看门狗：连接还在、探测只失败 %.0f 秒（<%.0f 秒）→ 只记日志、不动手"
)
#: ★ v1.0.12：没有存活探测时，看门狗也**不再**凭 v1.0.11 那套粗判定杀进程
WATCHDOG_HOLD_NO_PROBE_LOG = (
    "长循环看门狗：会话判定为不可用，但**没有可用的存活探测**（拿不到 profile 或没接探测）→ "
    "只记日志、不动手（绝不反复杀进程+重开）"
)

#: ★ v1.0.12：重开节流/熔断的出口（实现在 `liveness.RestartGovernor`，这里做兼容转发）
OVERRIDE_LOG = "重开节流/熔断由 liveness.RestartGovernor 统一管（1 次/%.0f 秒、%d 次/%.0f 分钟、累计上限 %d 次）"


class LoopWatchdog:
    """长循环的"卡死看门狗"（独立守护线程；`stop()` 之后不再动任何东西）。

    ★ v1.0.12 收紧（用户口径）：杀进程前**必须**满足
      「连接还在，但**连续 ≥30 秒**所有探测都失败，**且当前没有正在进行的 recovery**」；
      否则**只记日志、绝不动手** —— v1.0.11 那种"会话标记说不可用就杀"的做法
      正是"反复打开反复关闭"的帮凶之一。

    构造参数：
        `liveness`       —— `liveness.Liveness`（提供 `fail_seconds` / `dead`）；没有就**不动手**
        `recovery_guard` —— 可调用的"当前正在 recovery 吗？"（`Recovery.in_progress` / 字典）
        `probe_fail_seconds` —— 探测连续失败多久才允许动手（默认 30 秒）
    """

    def __init__(self, logger=None, *, interval: float = 5.0, session_getter=None,
                 liveness=None, recovery_guard=None,
                 probe_fail_seconds: float = WATCHDOG_PROBE_FAIL_SECONDS) -> None:
        self.logger = logger
        self.interval = max(1.0, float(interval or 5.0))
        self.session_getter = session_getter
        self.liveness = liveness
        self.recovery_guard = recovery_guard
        self.probe_fail_seconds = max(0.0, float(probe_fail_seconds or 0.0))
        self._stop = False
        self._th = None
        self.killed = 0                      # 杀过几次（单测断言）
        self.notes = 0                       # 打过几条 WARNING
        self.holds = 0                       # "只记日志、不动手"几次（单测断言）

    def start(self, session_getter=None) -> "LoopWatchdog":
        if session_getter is not None:
            self.session_getter = session_getter
        self._stop = False
        import threading

        self._th = threading.Thread(target=self._run, name="douyin-loop-watchdog", daemon=True)
        self._th.start()
        return self

    def stop(self) -> None:
        self._stop = True

    # ---------- ★ v1.0.12：动手前的三条硬闸门 ----------
    def _recovery_in_progress(self) -> bool:
        """当前有正在进行的 recovery 吗？（拿不到就当"有" —— 宁可不杀）"""
        if self.recovery_guard is None:
            return False
        try:
            g = self.recovery_guard
            fn = getattr(g, "in_progress", None)
            if callable(fn):
                return bool(fn())
            if isinstance(g, dict):
                return bool(g.get("in_progress"))
            if callable(g):
                return bool(g())
            return bool(getattr(g, "in_progress", False))
        except Exception:  # noqa: BLE001
            return True

    def _probe_fail_seconds(self) -> float:
        """探测已经连续失败多少秒（没有探测对象 → -1 = 不知道）。"""
        if self.liveness is None:
            return -1.0
        try:
            return float(self.liveness.fail_seconds)
        except Exception:  # noqa: BLE001
            return -1.0

    def _hold(self, msg: str, *args) -> bool:
        """只记日志、不动手（每次只记一条，避免刷屏）。"""
        self.holds += 1
        if self.notes == 0 and self.logger is not None:
            self.notes += 1
            try:
                self.logger.warning(msg, *args)
            except Exception:  # noqa: BLE001
                pass
        return False

    def check_once(self) -> bool:
        """检查一次（单测直接调它，不用起线程）。返回 True = 动手杀了进程。"""
        sess = None
        try:
            sess = self.session_getter() if callable(self.session_getter) else None
        except Exception:  # noqa: BLE001
            sess = None
        if sess is None or session_alive(sess):
            return False
        # ---------- ★ v1.0.12：三条硬闸门（不满足就只记日志） ----------
        fail = self._probe_fail_seconds()
        if fail < 0:
            return self._hold(WATCHDOG_HOLD_NO_PROBE_LOG)
        if self._recovery_in_progress():
            return self._hold(WATCHDOG_HOLD_RECOVERY_LOG, fail)
        if fail < self.probe_fail_seconds:
            return self._hold(WATCHDOG_HOLD_WAIT_LOG, fail, self.probe_fail_seconds)
        why = dead_reason(session=sess) or "浏览器/会话已不可用"
        profile = ""
        for name in ("stop_profile", "_profile"):
            try:
                v = getattr(sess, name, None)
                profile = str(v() if callable(v) else (v or ""))
            except Exception:  # noqa: BLE001
                profile = ""
            if profile:
                break
        if not profile:
            return self._hold(WATCHDOG_HOLD_NO_PROBE_LOG)
        if self.notes == 0 and self.logger is not None:
            self.notes += 1
            try:
                self.logger.warning(WATCHDOG_KILL_LOG, why)
            except Exception:  # noqa: BLE001
                pass
        killed = 0
        try:
            from .prockill import kill_browsers_for_profile

            killed, _note = kill_browsers_for_profile(profile, self.logger)
        except Exception as exc:  # noqa: BLE001
            killed = 0
            if self.logger is not None:
                try:
                    self.logger.debug(WATCHDOG_ERR_LOG, exc)
                except Exception:  # noqa: BLE001
                    pass
        self.killed += 1 if killed else 0
        return bool(killed)

    def _run(self) -> None:
        import time as _time

        while not self._stop:
            try:
                self.check_once()
            except Exception as exc:  # noqa: BLE001
                if self.logger is not None:
                    try:
                        self.logger.debug(WATCHDOG_ERR_LOG, exc)
                    except Exception:  # noqa: BLE001
                        pass
            for _ in range(int(self.interval * 10)):
                if self._stop:
                    return
                _time.sleep(0.1)


__all__ = [
    "CLOSE_BY_LOG",
    "LOG_COOLDOWN",
    "MAX_RECOVER_ATTEMPTS",
    "NO_REOPEN_STOP_LOG",
    "OVERRIDE_LOG",
    "PROTECT_SKIP_LOG",
    "RECOVER_GIVEUP_LOG",
    "RECOVER_OK_LOG",
    "RECOVER_RETRY_WAIT",
    "RECOVER_TRY_LOG",
    "RECOVER_WAIT_LOG",
    "WATCHDOG_HOLD_NO_PROBE_LOG",
    "WATCHDOG_HOLD_RECOVERY_LOG",
    "WATCHDOG_HOLD_WAIT_LOG",
    "WATCHDOG_KILL_LOG",
    "WATCHDOG_PROBE_FAIL_SECONDS",
    "LoopWatchdog",
    "Recovery",
    "browser_alive",
    "close_by_tag",
    "context_alive",
    "dead_reason",
    "ensure_alive",
    "gone_error",
    "is_page_gone",
    "mark_close_by",
    "note_close",
    "page_alive",
    "page_gone",
    "session_alive",
]


def ensure_alive(page, context=None, session=None, *, logger=None, recovery=None,
                 reopen=None, sleep=None, mode_label="长循环", noun="作品",
                 processed=0, minutes=0.0, where="") -> tuple:
    """★ v1.0.11：长循环里**一行式**的"存活判定 + 有界恢复"。

    返回 `(真正活着, 总结文案)`：
      · `(True, "")`      —— 还活着，或者**已经重新打开成功**（继续当前模式，什么都不重置）；
      · `(False, 总结)`   —— 应该**干净结束**该模式（总结文案已经写进日志）。

    判定**优先于求值**：页面/上下文/浏览器已经死了就直接走恢复，
    绝不再调 `eval_js`（这是用户截图里"每秒一条求值异常"的直接根因）。
    """
    why = dead_reason(page=page, context=context, session=session)
    if not why:
        return True, ""
    guard = recovery
    if guard is None:
        guard = Recovery(logger, mode_label=mode_label, clock=None)
    elif logger is not None:
        try:
            guard.logger = logger
        except Exception:  # noqa: BLE001
            pass
    try:
        guard.last_why = why
    except Exception:  # noqa: BLE001
        pass
    if reopen is not None and guard.recover(reopen, why=why, sleep=sleep, where=where):
        return True, ""
    if reopen is None:
        try:
            guard.exhausted = True
        except Exception:  # noqa: BLE001
            pass
        text = NO_REOPEN_STOP_LOG % (mode_label, int(processed or 0), str(noun or "个"),
                                     "%g" % float(minutes or 0.0))
        if logger is not None:
            try:
                logger.warning(text)
            except Exception:  # noqa: BLE001
                pass
        return False, text
    text = guard.giveup_text(processed, noun=noun, minutes=minutes)
    if logger is not None:
        try:
            logger.warning(text)
        except Exception:  # noqa: BLE001
            pass
    return False, text

