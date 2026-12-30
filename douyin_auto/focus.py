"""★ v1.0.7：窗口**焦点**与**最小化**（"平时不抢焦点、只有验证码才弹"就靠它）。

用户原话：「**或者**不改逻辑，让这些最小化的窗口**除了有验证码的时候弹窗，
其他时候都不弹窗**也可以。」→ 本次两件事都做（见 runner/session_reuse 的"窗口复用"），
本模块负责第 2 件：**焦点**。

三条硬规则（都是用户逐条确认过的）：

  ① **除验证码外，任何地方都不许再 `page.bring_to_front()`** ——
     全项目的调用点全部收敛到本模块的 `bring_to_front()`，
     并且用 `BRING_TO_FRONT_WHITELIST = {"captcha"}` + `assert` 卡住：
     传别的 reason 会直接 `AssertionError`（漏网之鱼跑不出来）；
  ② **窗口平时最小化**（`browser.keep_minimized: true`，默认开）——
     用 CDP `Browser.setWindowBounds(windowState="minimized")` 让窗口最小化，
     这样它连"弹到最前"的资格都没有。取不到 CDP / 设失败都**只记日志、绝不抛异常**
     （失败就退回"正常窗口但不 bring_to_front"，这是允许的降级）；
  ③ **只有验证码**才把窗口恢复出来并拉到前台（`for_captcha()`）——
     验证码必须让你看见、能手动过，这是唯一允许打扰你的时刻。

另外顺手压掉 Chrome 的"恢复页面/未正常关闭"气泡：
  · 启动参数见 `browser.SessionArgs` 里的 `--hide-crash-restore-bubble` 等；
  · 正常收尾时用 `mark_clean_exit()` 把 profile 的 `Preferences` 里
    `exit_type` / `exited_cleanly` 写成"正常退出"（下次启动就不会问"要恢复页面吗"）。
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes  # noqa: F401  —— `_proc_cmdline` 里要用 ctypes.wintypes.HANDLE
import json
import threading
import time
from pathlib import Path

from . import selectors as _selectors

#: 唯一允许 `page.bring_to_front()` 的理由（用户口径：除验证码外一律不抢焦点）
BRING_TO_FRONT_WHITELIST = frozenset({"captcha"})

#: ★ v1.0.12：唯一允许"把窗口恢复/置前（CDP normal/maximized 或 Win32 SW_RESTORE）"的理由。
#:   用户口径：「**除了有验证码，否则不再弹窗**」—— 扫码登录也不许自动弹出来。
RESTORE_WHITELIST = frozenset({"captcha", "login"})

#: ★ v1.0.17（紧急修复）：允许"把窗口**置前**（`bring_window_front`）"的理由白名单。
#:   用户原话：「我需要**打开浏览器的窗口**啊，**窗口打不开我连登录账号都不可以**」。
#:   → 登录路径（reason="login"）与验证码（"captcha"）、手动显示（"manual"）并列，
#:     其余 reason 一律 `AssertionError`（硬闸门，防漏网之鱼）。
FOREGROUND_WHITELIST = frozenset({"manual", "login", "captcha"})

# ==========================================================
#  ★ v1.0.30（本轮·唯一硬规则）：**可见性白名单 + 单一闸门**
# ==========================================================
# 用户原话：「**一个窗口打开新页面**的时候会跳，**切换目标账号**的时候会跳，虽然它跳出来后会
#   及时关闭，但是还是会影响平常的工作。你可以这样：**除非遇到需要验证码、点击最小化窗口、
#   以及我按你新增的快捷键的时候窗口才能跳出来，其他的就不要跳出来了**；**或者**它跳出来时
#   **不会占据屏幕上的主窗口，而是在所有窗口的最背后**，不会影响工作，然后就自己关闭。」
# 用户已确认：**A+B 都做**；**登录（扫码）也允许弹**；**"绝不显示"优先于"窗口总是找得到"**。
#
# 所以本模块新增**唯一闸门** `may_show(reason)`：
#   · 只有 4 个理由放行：`captcha`（验证码）/ `login`（扫码登录）/ `manual`（点任务栏、
#     点「显示浏览器窗口」）/ `hotkey`（Ctrl+Alt+D）；
#   · **其他任何 reason → 记一条 DEBUG 并返回 False**，调用方必须改成
#     "沉底 + 不激活最小化"（见 `ensure_bottom_minimized`），**绝不允许**把窗口弄到屏幕上；
#   · 全项目所有"让窗口可见/置前/还原"的路径（`ShowWindow(SW_RESTORE/SW_SHOW)`、
#     `SetForegroundWindow`、`page.bring_to_front()`、`Browser.setWindowBounds(normal)`、
#     `bring_window_front` / `move_onscreen` / `restore_window` / `set_window_state("normal")`）
#     **都必须先过这个函数**（单测 `tools/_t370_v1030_nowindow.py` 用假 Win32 断言
#     "没放行时 ShowWindow / SetForegroundWindow / setWindowBounds(normal) 各 0 次"）。
VISIBLE_REASONS = frozenset({"captcha", "login", "manual", "hotkey"})

#: 用户点名要能在日志里逐字核对的形态
VISIBLE_REJECT_LOG = "白名单拒绝显示（reason=%s）→ 保持最小化"
SINK_OK_LOG = "窗口已沉底且不激活最小化（reason=%s，hwnd=%s）"
STILL_FOREGROUND_LOG = "窗口仍在前台（重试 1 次）"
SINK_VERIFY_FAIL_LOG = ("窗口沉底/不激活最小化复核失败（reason=%s，hwnd=%s，state=%s，"
                        "foreground=%s）→ 只记日志，不影响任务")
SINK_NO_HWND_LOG = ("窗口沉底跳过（reason=%s）：认领不到窗口句柄（hwnd=None）→ 不猜、"
                    "不对别的窗口乱动")

#: `ShowWindow` 里"会让窗口出现在屏幕上"的命令（其余如 SW_MINIMIZE/SW_SHOWMINNOACTIVE 不算）
SW_SHOWNORMAL = 1
SW_SHOWMINIMIZED = 2
SW_SHOWMAXIMIZED = 3
SW_SHOWNOACTIVATE = 4
SW_SHOW = 5
SW_MINIMIZE = 6
SW_SHOWMINNOACTIVE = 7
SW_RESTORE = 9
SW_SHOWDEFAULT = 10
VISIBLE_SHOW_CMDS = frozenset({SW_SHOWNORMAL, SW_SHOWMAXIMIZED, SW_SHOWNOACTIVATE,
                               SW_SHOW, SW_RESTORE, SW_SHOWDEFAULT})

#: 假 Win32 单测用的**调用记账**（只看"放行了没有"，不影响任何流程）
_VIS = {
    "allowed": [],          # 放行过的 reason
    "rejected": [],         # 被拒的 reason（按调用顺序）
    "show_window": 0,       # ShowWindow 真正被调用几次（**只在放行后**）
    "set_foreground": 0,    # SetForegroundWindow 真正被调用几次（**只在放行后**）
    "set_bounds_normal": 0,  # CDP setWindowBounds(normal/maximized) 调用几次（只在放行后）
    "sink": 0,              # sink_to_bottom 调用几次
    "minimize_no_activate": 0,   # minimize_no_activate 调用几次
    "order": [],            # "sink" / "minimize_no_activate" 的调用顺序（单测断言顺序）
    "ensure_ok": 0,
    "ensure_fail": 0,
    "ensure_retry": 0,
    "ensure_skips": 0,      # ★ v1.0.31：因为 login/手动优先而不收纳的次数
    "nav_quick": 0,         # ★ v1.0.31：导航后"纯 Win32 沉底"被调几次（framenavigated 钩子）
    "handoff": 0,           # ★ v1.0.31：把前台交还给别的窗口几次
    "quick_guard": 0,       # ★ v1.0.31：快速守卫把被还原的窗口按回去几次
    "ensure_reasons": [],   # `ensure_bottom_minimized` 被哪些 reason 调过（单测断言"钩子挂上了"）
}


def may_show(reason, logger=None) -> bool:
    """**唯一闸门**：这个 reason 允许不允许让窗口"出现在屏幕上 / 抢焦点"？

    · `captcha` / `login` / `manual` / `hotkey` → True（用户点名的 4 个理由）；
    · 其余（`tab` / `switch` / `browse` / `recovery` / 空串 …）→ 记 DEBUG 并返回 False。
    """
    r = str(reason or "")
    if r in VISIBLE_REASONS:
        try:
            _VIS["allowed"].append(r)
        except Exception:  # noqa: BLE001
            pass
        return True
    try:
        _VIS["rejected"].append(r)
    except Exception:  # noqa: BLE001
        pass
    _log(logger if logger is not None else _FOREVER.get("logger"),
         "debug", VISIBLE_REJECT_LOG, r or "(空)")
    return False


def visible_audit() -> dict:
    """白名单闸门的记账快照（日志 / 报告 / 单测用；永远是拷贝）。"""
    return {
        "allowed": list(_VIS.get("allowed") or []),
        "rejected": list(_VIS.get("rejected") or []),
        "show_window": int(_VIS.get("show_window") or 0),
        "set_foreground": int(_VIS.get("set_foreground") or 0),
        "set_bounds_normal": int(_VIS.get("set_bounds_normal") or 0),
        "sink": int(_VIS.get("sink") or 0),
        "minimize_no_activate": int(_VIS.get("minimize_no_activate") or 0),
        "order": list(_VIS.get("order") or []),
        "ensure_ok": int(_VIS.get("ensure_ok") or 0),
        "ensure_fail": int(_VIS.get("ensure_fail") or 0),
        "ensure_retry": int(_VIS.get("ensure_retry") or 0),
        "ensure_skips": int(_VIS.get("ensure_skips") or 0),
        "nav_quick": int(_VIS.get("nav_quick") or 0),
        "handoff": int(_VIS.get("handoff") or 0),
        "quick_guard": int(_VIS.get("quick_guard") or 0),
        "ensure_reasons": list(_VIS.get("ensure_reasons") or []),
    }


def reset_visible_audit() -> None:
    """清掉闸门记账（**单测**用）。"""
    for k, v in list(_VIS.items()):
        _VIS[k] = [] if isinstance(v, list) else 0


#: 已经因为"取不到 CDP"警告过几次（避免刷屏；同一个进程只提醒一次足矣）
_CDP_WARNED = False
_MIN_LOG_EVERY = 1

#: ★ v1.0.12：`enforce_minimized()` 的"复核"日志（每类操作第一次才记，避免刷屏）
#:   用户点名要能在日志里核对的形态：`窗口状态复核=minimized（新开标签后）`
ENFORCE_OK_LOG = "窗口状态复核=%s（%s）"
ENFORCE_SKIP_LOG = "窗口状态复核=minimized（%s）→ 已经是最小化，跳过 CDP 调用"
ENFORCE_FAIL_LOG = "窗口状态复核失败（%s）→ 这次没能确认最小化（不抛异常，不影响任务）"

#: ★ v1.0.12：同一个 reason 只记一次"复核"（避免长循环里刷屏）
_ENFORCED_SEEN: set = set()
#: 假会话单测用：`enforce_minimized` 真正动手（CDP 调用）几次
_enforce_calls = {"n": 0}

# ==========================================================
#  ★ v1.0.15（任务 A）：**手动优先** —— 你点出来的窗口，绝不再按回去
# ==========================================================
# 用户原话（本次）：
#   「现在窗口确实不会主动弹出（很好），但**我主动点这个窗口时它要弹出**啊，现在
#    **我点它它都不弹出**。我只是要它**不要自动弹出**（除验证码等问题），
#    但**不能我点它也不弹**。」
#
# 真机的两个原因（都在这里修）：
#   ① `enforce_minimized()` 每次操作后把它按回最小化 —— 你手动恢复之后又被按回去；
#   ② 窗口被挪到 `20000,20000` **离屏** —— 就算恢复成 normal，它在屏幕外你也看不见。
#
# 规矩（写死，单测锁死）：
#   · **检测**：窗口状态变成 `normal`/`maximized`（= 不是最小化）时 → 认定"用户手动激活"
#     → 进入 `manual_override`；
#   · **override 期间**：`enforce_minimized()` / `enforce_offscreen()` / `move_offscreen()`
#     **一个 CDP 调用都不做**（直接跳过），并且把窗口**挪回屏幕内可见位置**；
#   · **解除**：`browser.manual_override_seconds`（★ v1.0.28 起默认 **1800 秒 = 30 分钟**）
#     内没有新的手动激活 → 自动恢复后台模式；或者调用 `release_manual_override()`（切目标/切账号时调）；
#   · **验证码照旧**：`for_captcha()` 不受影响（它本来就走 `restore_window` 白名单）。
#
# ★ v1.0.28（本轮）用户口径（已确认，写死）：
#   ① **平时窗口只"最小化"，绝不"隐藏"**（保证任务栏有真实图标、点一下能还原）；
#   ② **手动打开后 30 分钟内不允许自动收纳**（不被按回去）；
#   ③ 新增全局快捷键 `Ctrl+Alt+D`：任何位置按一下，把所有窗口弹到屏幕内可见。
DEFAULT_MANUAL_OVERRIDE_SECONDS = 1800.0
#: ★ v1.0.28：手动优先的**下限** = 30 分钟。配置写小了（例如老的 600）也按 30 分钟执行 ——
#:   用户口径是"手动打开后 30 分钟内不允许自动收纳"，这是硬要求，不能被老配置破坏。
MANUAL_OVERRIDE_MIN_SECONDS = 1800.0
#: 用户点名要的 30 分钟日志形态（逐字）：`手动优先：30 分钟内不自动收纳（剩余 XX 分钟）`
MANUAL_GRACE_LOG = "手动优先：%d 分钟内不自动收纳（剩余 %d 分钟）"
#: 配置被抬到 30 分钟时的说明（只记一次，不刷屏）
MANUAL_GRACE_CLAMP_LOG = ("配置 browser.manual_override_seconds=%.0f 秒 小于 30 分钟 → "
                          "按 30 分钟执行（v1.0.28 口径：手动打开后 30 分钟内不自动收纳）")
_GRACE_CLAMP_LOGGED = {"done": False}

#: 用户在日志里点名要看到的那一行（真机核对用，逐字）
MANUAL_OVERRIDE_DETECTED_TEXT = (
    "检测到用户手动激活窗口 → 暂停自动最小化 %d 分钟（这期间绝不把它按回去；"
    "窗口已挪回屏幕内可见位置）"
)
MANUAL_OVERRIDE_SKIP_TEXT = "manual_override 生效中 → 跳过自动最小化（%s）"
MANUAL_OVERRIDE_END_TEXT = "手动优先已结束（%s）→ 恢复自动最小化 / 后台模式"
MANUAL_OVERRIDE_ONSCREEN_LOG = "已把窗口挪回屏幕内可见位置（%d,%d,%d,%d）→ 你现在能看到它了"
MANUAL_OVERRIDE_CENTER_FAIL = "把窗口挪回屏幕内失败（%s）→ 你手动把它拖出来即可（这期间不会再被按回去）"

# ==========================================================
#  ★ v1.0.16（任务 A）：**窗口看门狗** —— 你一点它，1~2 秒内就出现在屏幕上
# ==========================================================
# 用户原话：「**弹窗锁得太死了，我点击窗口能够给我弹出的**」
#
# 上一版（v1.0.15）为什么还是"点不出来"（父代理定位的根因，本次按此修）：
#   ① 窗口被挪到 `20000,20000` **离屏** —— 你点任务栏把它从最小化恢复时，
#      Chrome 把它恢复在**同一个离屏坐标** → 屏幕上什么都看不到；
#   ② v1.0.15 的"手动激活"检测**要求窗口在屏幕内**才算你点过 →
#      恢复后仍在屏幕外 → **永远检测不到** → 于是"锁死"。
#
# 本次三条：
#   ① **改判据**：只要状态变成 `normal`/`maximized` 且**不是我们代码发起的**
#      （`suppress_detect` / `self_normal` 区分）→ 就算"用户手动激活"，
#      **不再要求"在屏幕内"**（离屏的 normal 也算）；
#   ② **看门狗轮询**：后台线程每 1~2 秒轻量读一次窗口状态（CDP
#      `Browser.getWindowBounds`，失败退回 Win32）→ 检测到就**挪到屏幕内居中 +
#      置前 + normal** → 进入 `manual_override`；CDP 抛错绝不崩（只记数）；
#   ③ **override 期间**：`enforce_minimized` / `enforce_offscreen` / `move_offscreen`
#      **一律跳过（零 CDP）**，直到 **10 分钟无输入**（Win32 `GetLastInputInfo`；
#      拿不到就固定 10 分钟）或**下次切目标/切账号**。
MANUAL_DETECT_EVIDENCE_TEXT = "检测到用户手动激活窗口（%s，判定=用户操作）"
MANUAL_BRING_FRONT_TEXT = "已把窗口置前（bring_to_front，reason=%s）"
#: ★ 保底按钮：控制台顶部「🖥 显示浏览器窗口」
SHOW_WINDOW_LOG = "用户点了「显示浏览器窗口」→ 已把窗口挪到屏幕内并置前（%d,%d,%d,%d）"
#: ★ v1.0.19：多窗口"一次全部显示"的总日志（用户点名要的形态）
SHOW_ALL_WINDOW_LOG = "「显示浏览器窗口」→ 共 %d 个运行中窗口，已全部挪到屏幕内并排开摆放"
#: ★ v1.0.19：每个窗口的矩形（多窗口时逐条记，方便你对账）
SHOW_ONE_WINDOW_LOG = "第 %d/%d 个窗口 → 已挪到屏幕内并置前（%d,%d,%d,%d）"
NO_WINDOW_TEXT = "当前没有运行中的浏览器窗口"
#: 手动优先超时/切目标 → 恢复后台模式（★ v1.0.28：只重新最小化，**不再**挪到屏幕外）
RESTORE_BACKGROUND_TEXT = "已恢复后台模式（%s）→ 窗口重新最小化（只最小化，不藏到屏幕外）"
WATCHDOG_START_TEXT = ("窗口看门狗已启动：每 %.1f 秒轮询一次窗口状态"
                       "（你点一下窗口，1~2 秒内它就会被挪到屏幕内并置前）")
#: 看门狗轮询间隔（秒）—— 1~2 秒一次，轻量读一次窗口状态
WATCHDOG_INTERVAL_DEFAULT = 1.5
WATCHDOG_INTERVAL_MIN = 1.0
WATCHDOG_INTERVAL_MAX = 2.0
#: ★ Win32 兜底总开关（**单测把它设成 False**，免得测试真去动桌面上的 Chrome 窗口）
WIN32_FALLBACK = True

# ==========================================================
#  ★ v1.0.28（本轮·P0）：**只最小化，绝不隐藏**
# ==========================================================
# 用户原话：「对于屏幕底下那一栏（**任务栏**）的项目，我**还是无法点击打开窗口**，
#   你**锁得太死了**，请让我可以打开屏幕栏底下被锁着的窗口。」
# 已确认口径①：**平时窗口只"最小化"，绝不"隐藏"**（保证任务栏有真实图标、点一下能还原）。
#
# 所以本版硬约束（单测锁定，见 tools/_t360_v1028_show_windows.py）：
#   · 全项目**一个 `ShowWindow(SW_HIDE)` 都没有**（`SW_HIDE` 出现次数必须是 0）；
#   · **不再**把窗口挪到 `20000,20000` 当"隐藏"：`move_offscreen()`/`enforce_offscreen()`
#     已改成"只最小化"，启动参数也不再带 `--window-position=20000,20000`；
#   · 后台 = `ShowWindow(hwnd, SW_MINIMIZE=6)` / CDP `setWindowBounds(windowState="minimized")`。
NO_HIDE_MODE = True

#: "手动优先"状态（进程级；一个进程里同时只会有一个前台窗口）
_MANUAL = {
    "active": False,
    "since": 0.0,          # 进入 override 的时间
    "last_user": 0.0,      # 最近一次"用户手动激活"的时间（超时从这里算）
    "reason": "",
    "restore_calls": 0,    # 挪回屏幕内"动手"的次数（单测断言用）
    "skips": 0,            # 因 override 而跳过自动最小化的次数（单测断言用）
    "last_centered": None,  # 最近一次挪回屏幕内的 (left, top, w, h)
    # ★ v1.0.19：「显示全部浏览器窗口」时每个窗口的矩形（多窗口排开摆放的对账记录）
    "last_centered_list": [],
    # "was_normal": 上一次 override 是不是"因为超时结束的、而且窗口还读成 normal" ——
    #   是的话**不再**自动重新进入（必须等用户再做一次"最小化 → 正常"的动作）
    "was_normal": False,
    # ★ "这一次的 normal 是我们自己设的"（验证码恢复 / 手动优先挪回屏幕内）→
    #   下一次窗口复核不当成"用户手动激活"，而是把痕迹清掉
    "self_normal": False,
    # ★ 上一次**看到**的窗口状态（用来区分"刚刚从最小化变正常"= 新的一次手动激活）
    "last_seen_state": "",
    # ★ 最近一次读到的状态是不是 normal/maximized（决定"用户空闲"要不要续期超时计时）
    "last_normal": False,
    # ★ v1.0.16：进入 override 时用过的会话 / 配置 / 日志（超时后要"恢复后台模式"用）
    "session": None,
    "cfg": None,
    # ★ v1.0.16：这一次 override 是不是"看门狗检测到用户点击"进来的（超时要据此恢复后台）
    "from_watchdog": False,
    # ★ v1.0.16：上一次检测到的"用户操作证据"（日志/报告里核对用）
    "evidence": "",
    # ★ v1.0.21：上一次"重试把窗口挪到屏幕内"的时间（同一窗口失败后每 3 秒最多重试一次，
    #   避免看门狗每 1.5 秒都刷一遍失败日志）
    "last_move_try": 0.0,
    # ★ v1.0.28：手动优先**已经到期、但还没把窗口收回后台**（常驻看门狗下一轮就会收）
    "restore_pending": False,
}

#: ★ v1.0.16：读窗口状态失败过多少次（单测断言"CDP 抛错不崩"）
_WATCH = {
    "thread": None,
    "stop": None,           # threading.Event
    "session": None,
    "cfg": None,
    "logger": None,
    "polls": 0,             # 轮询次数
    "detects": 0,           # 检测到"用户手动激活"的次数
    "errors": 0,            # 探测抛错次数（**绝不崩**）
    "last_state": "",
    "last_error": "",
    "source": "",           # 最近一次探测来源：cdp / win32 / 无
    "started_at": 0.0,
    "background_restored": 0,
    # ★ v1.0.33（任务 A）：认领兜底链要用的两条线索
    "profile": "",          # 本会话的 `--user-data-dir`
    "last_rect": {},        # 最后一次已知的窗口矩形（CDP 读不到时按它认，±40px）
}

#: ★ 内部开关：`release_manual_override` 自己那次复核**跳过"用户手动激活"检测**
#:   （否则"解除 → 读到 normal → 又进入 override"会死循环）
_SUPPRESS_DETECT = False
#: ★ v1.0.20（本次①）：抑制的**到期时刻**（秒，与 `_manual_now()` 同一个时间源）。
#:   上一版只有 on/off 两个状态：只要某个调用点忘了恢复（或 finally 没跑到），
#:   看门狗就会**长期**把"用户真正的手动点击"当成"我们自己的操作"而忽略 ——
#:   这正是用户报的「点了任务栏它不出来」。现在改成**短时效抑制**：
#:   每次 `suppress_detect(True)` 只抑制 `SUPPRESS_DETECT_SECONDS`（默认 3 秒），
#:   到点**自动失效**，绝不可能长期生效。
_SUPPRESS_UNTIL = 0.0
#: 一次抑制最长生效多久（秒）—— 用户口径："每次操作后只抑制 3 秒"
SUPPRESS_DETECT_SECONDS = 3.0


def _manual_now() -> float:
    """"手动优先"的时间源（单测替换它就能把 10 分钟跑成瞬时）。"""
    try:
        return float(time.time())
    except Exception:  # noqa: BLE001
        return 0.0


def manual_override_seconds(cfg, logger=None) -> float:
    """配置项 `browser.manual_override_seconds`（★ v1.0.28 起默认 **1800 秒 = 30 分钟**）。

    写坏 / 缺失 → 用默认值；小于等于 0 视为"不超时"（一直手动优先，直到切目标）。

    ★ v1.0.28：**下限 30 分钟**（`MANUAL_OVERRIDE_MIN_SECONDS`）—— 配置里还是老的 600 秒
      也按 1800 秒执行（用户口径："手动打开后 30 分钟内不允许自动收纳"，硬要求）。
      写大了（例如 3600）就按配置走；写 0/负数 = 不超时。
    """
    try:
        raw = getattr(getattr(cfg, "browser", None), "manual_override_seconds", None)
    except Exception:  # noqa: BLE001
        raw = None
    if raw is None:
        return float(DEFAULT_MANUAL_OVERRIDE_SECONDS)
    try:
        val = float(raw)
    except Exception:  # noqa: BLE001
        return float(DEFAULT_MANUAL_OVERRIDE_SECONDS)
    if val <= 0:
        return val                       # 0 / 负数 = 不超时（调用方按这个口径处理）
    if val < MANUAL_OVERRIDE_MIN_SECONDS:
        if not _GRACE_CLAMP_LOGGED["done"]:
            _GRACE_CLAMP_LOGGED["done"] = True
            _log(logger or _MANUAL.get("logger"), "info", MANUAL_GRACE_CLAMP_LOG, val)
        return float(MANUAL_OVERRIDE_MIN_SECONDS)
    return val


def manual_override_active(cfg=None) -> bool:
    """现在是不是"手动优先"状态（超时到了会自动结束并记一条日志）。"""
    if not bool(_MANUAL.get("active")):
        return False
    # ★ "N 分钟**无操作**"：用户还在**用这台电脑**（鼠标键盘全局空闲 < 1 秒）
    #   **且窗口本来就是正常/最大化**时，才把计时往后推 —— 这样"你正在看它"的时候
    #   它不会被按回去；而"没人动电脑"（真机闲置）时 10 分钟一到就恢复后台模式。
    #   ⚠ 加 `last_normal` 这个条件是为了**单测确定性**：假时钟推进时，
    #     测试进程自己敲键盘会让全局空闲时间一直是 0，否则永远测不到超时。
    try:
        idle = _user_idle_seconds()
        if idle is not None and float(idle) < 1.0 and bool(_MANUAL.get("last_normal")):
            # 用**和超时判断同一个时间源**续期（不能混用真实时钟与注入的假时钟）
            now = _manual_now()
            if now > float(_MANUAL.get("last_user") or 0.0):
                _MANUAL["last_user"] = now
    except Exception:  # noqa: BLE001
        pass
    secs = manual_override_seconds(cfg)
    if secs <= 0:
        return True                      # 配置成 0/负数 = 不超时
    try:
        elapsed = _manual_now() - float(_MANUAL.get("last_user") or 0.0)
    except Exception:  # noqa: BLE001
        return True
    if elapsed >= secs:
        # 超时 → 自动恢复后台模式（记一条，绝不静默）
        _MANUAL["active"] = False
        # ★ v1.0.28：**留一个"该收回去了"的标记** —— 到期这件事可能被任意一次
        #   `manual_override_active()` 调用"消费"掉（例如 `enforce_minimized` 里读了一次），
        #   而真正"把窗口重新最小化"的动作在常驻看门狗里（`_maybe_expire_override`）。
        #   没有这个标记的话，窗口会一直亮在屏幕上（真机上就是"到期了也没回后台"）。
        _MANUAL["restore_pending"] = True
        # ★ 关键：**不要**因为"窗口读到的还是 normal"就立刻重新进入 override ——
        #   超时之后**必须由用户再做一次"从最小化→正常"的动作**才重新进入，
        #   否则会变成"每次复核都重新激活"的死循环（用户点一次就永远手动优先了）。
        _MANUAL["was_normal"] = True
        try:
            minutes = max(1, int(round(secs / 60.0)))
        except Exception:  # noqa: BLE001
            minutes = 10
        _log(_MANUAL.get("logger"), "info", MANUAL_OVERRIDE_END_TEXT,
             f"{minutes} 分钟没有新的手动激活")
        return False
    return True


def manual_override_left(cfg=None) -> float:
    """还剩多少秒自动恢复后台模式（没在 override 时返回 0）。"""
    if not bool(_MANUAL.get("active")):
        return 0.0
    secs = manual_override_seconds(cfg)
    if secs <= 0:
        return -1.0
    try:
        return max(0.0, secs - (_manual_now() - float(_MANUAL.get("last_user") or 0.0)))
    except Exception:  # noqa: BLE001
        return 0.0


def manual_restore_count() -> int:
    """"挪回屏幕内"真正动手的次数（单测断言：进入 override 时**必须**调用一次）。"""
    return int(_MANUAL.get("restore_calls") or 0)


def manual_skip_count() -> int:
    """因为 override 而跳过"自动最小化"的次数（单测断言：override 期间 **0 次 CDP**）。"""
    return int(_MANUAL.get("skips") or 0)


def manual_override_info() -> dict:
    """给日志/报告/单测看的当前状态快照（永远是拷贝，改不动内部）。"""
    return {
        "active": bool(_MANUAL.get("active")),
        "since": float(_MANUAL.get("since") or 0.0),
        "last_user": float(_MANUAL.get("last_user") or 0.0),
        "reason": str(_MANUAL.get("reason") or ""),
        "restore_calls": int(_MANUAL.get("restore_calls") or 0),
        "skips": int(_MANUAL.get("skips") or 0),
        "last_centered": _MANUAL.get("last_centered"),
        "last_centered_list": list(_MANUAL.get("last_centered_list") or []),
        "evidence": str(_MANUAL.get("evidence") or ""),
        "from_watchdog": bool(_MANUAL.get("from_watchdog")),
    }


def reset_manual_override() -> None:
    """清掉"手动优先"状态（**单测**和"切目标/切账号"'恢复后台模式'时用）。"""
    _MANUAL.update({"active": False, "since": 0.0, "last_user": 0.0, "reason": "",
                    "restore_calls": 0, "skips": 0, "last_centered": None,
                    "last_centered_list": [],
                    "was_normal": False, "self_normal": False, "last_seen_state": "",
                    "last_normal": False, "session": None, "cfg": None,
                    "from_watchdog": False, "evidence": "", "last_move_try": 0.0,
                    "restore_pending": False})


def note_self_minimized() -> None:
    """★ v1.0.28：记下"是我们自己把它最小化的"（启动/回后台之后调用）。

    作用：把"用户手动激活"的判据从 **minimized** 重新起算 —— 启动那一刻的 normal
    不会被当成你点了窗口（真机日志里抓到过这一次误弹）。
    """
    _MANUAL["last_seen_state"] = "minimized"
    _MANUAL["self_normal"] = False
    _MANUAL["was_normal"] = False
    try:
        _FOREVER["quiet"] = {}
        _FOREVER["states"] = {}
    except Exception:  # noqa: BLE001
        pass


def release_manual_override(logger=None, why: str = "切换目标/账号", session=None,
                            cfg=None) -> bool:
    """**主动解除**手动优先 → 恢复后台模式（切目标 / 切账号时调用）。

    返回 True = 这次真的从"手动优先"退回了后台模式（会记一条日志）。

    ★ 解除了就要**真的回到后台模式**：把"手动激活过"的痕迹擦掉，并**立刻复核一次**
      （窗口还是 normal 就按回最小化）—— 不能留一个"读到 normal 就又自动重新进入
      override"的循环（那就是"点一次就永久手动优先"）。
    """
    if not bool(_MANUAL.get("active")):
        _log(logger, "debug", "解除手动优先：当时并没有处于「手动优先」（%s）", str(why or ""))
        return False
    _MANUAL["active"] = False
    # ★ 这一次复核**故意跳过"用户手动激活"检测**（否则读到 normal 又立刻重新进入 override，
    #   变成"点一次就永久手动优先"）；复核完把痕迹留成"刚刚是 normal"，
    #   下次再变 normal 只可能来自用户**新的一次**点击 → 那时才重新进入。
    suppress_detect(True)
    try:
        _log(logger or _MANUAL.get("logger"), "info", MANUAL_OVERRIDE_END_TEXT, str(why or "已解除"))
        if session is not None:
            try:
                enforce_minimized(session, cfg, logger, reason=f"{why}（解除手动优先后复核）")
            except Exception as exc:  # noqa: BLE001
                _log(logger, "debug", "解除手动优先后复核窗口状态失败（忽略）：%s", exc)
    finally:
        suppress_detect(False)
    _MANUAL["was_normal"] = True
    # ★ v1.0.16：解除之后"这一轮手动优先"就彻底结束了（切目标/切账号 = 恢复后台模式）
    _MANUAL["from_watchdog"] = False
    _MANUAL["session"] = None
    _MANUAL["evidence"] = ""
    return True


def suppress_detect(on: bool = True, seconds: float | None = None) -> None:
    """★ v1.0.15：临时**关掉"用户手动激活"检测**。

    用途：我们自己要"回到后台"的那一段（验证码处理完自动重新最小化、切目标/切账号
    解除手动优先）—— 这期间窗口还是 normal，但那**不是**用户点的，不能被误判成手动激活
    （否则"验证码处理完 → 又赖在前台"，正是用户报过的毛病）。
    调用方必须用 `finally` 恢复成 False。

    ★ v1.0.20（本次①）：**改成短时效抑制** —— `suppress_detect(True)` 最多只生效
    `SUPPRESS_DETECT_SECONDS`（默认 3 秒；也可以传 `seconds=`），到点自动失效。
    为什么必须这样：v1.0.19 把"新开标签 / 进主页 / 切目标 / 恢复重开"全设成 suppress=True，
    一旦某个调用点没恢复，看门狗就会**长期**忽略用户真正的手动点击 →
    用户感受就是"**点了任务栏它不出来**"。短时效后这种"忘了恢复"最多影响 3 秒。
    """
    global _SUPPRESS_DETECT, _SUPPRESS_UNTIL
    if not on:
        _SUPPRESS_DETECT = False
        _SUPPRESS_UNTIL = 0.0
        return
    secs = SUPPRESS_DETECT_SECONDS if seconds is None else max(0.0, float(seconds))
    _SUPPRESS_DETECT = True
    try:
        _SUPPRESS_UNTIL = _manual_now() + float(secs)
    except Exception:  # noqa: BLE001
        _SUPPRESS_DETECT = False
        _SUPPRESS_UNTIL = 0.0


def suppress_active() -> bool:
    """现在是不是处于"关掉检测"的窗口期（单测用）。

    ★ v1.0.20：**时间到就自动失效**（返回 False 并把开关清掉）→ 抑制不可能长期生效。
    """
    global _SUPPRESS_DETECT, _SUPPRESS_UNTIL
    if not bool(_SUPPRESS_DETECT):
        return False
    try:
        now = _manual_now()
    except Exception:  # noqa: BLE001
        now = 0.0
    try:
        if float(now) >= float(_SUPPRESS_UNTIL):
            _SUPPRESS_DETECT = False
            _SUPPRESS_UNTIL = 0.0
            return False
    except Exception:  # noqa: BLE001
        _SUPPRESS_DETECT = False
        _SUPPRESS_UNTIL = 0.0
        return False
    return True


def reset_release_state() -> None:
    """清掉"刚刚主动解除"的痕迹（单测用）。"""
    _MANUAL["was_normal"] = False


def _user_idle_seconds():
    """系统范围的"用户多久没动鼠标/键盘了"（秒）；取不到返回 None。

    ★ 用途：`manual_override` 的"**N 分钟无操作**"解除条件 —— 用户还在用电脑时
      **不算无操作**（这样"你正在看它"的时候它不会被按回去）。只读、很便宜。
    """
    try:
        import ctypes

        class _LASTINPUTINFO(ctypes.Structure):
            _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]

        info = _LASTINPUTINFO()
        info.cbSize = ctypes.sizeof(_LASTINPUTINFO)
        if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info)):
            return None
        tick = int(ctypes.windll.kernel32.GetTickCount())
        return max(0.0, (tick - int(info.dwTime)) / 1000.0)
    except Exception:  # noqa: BLE001
        return None


def _screen_size() -> tuple:
    """屏幕尺寸（取不到就给 1920x1080 兜底）。"""
    try:
        import ctypes

        user32 = ctypes.windll.user32
        w = int(user32.GetSystemMetrics(0) or 0)
        h = int(user32.GetSystemMetrics(1) or 0)
        if w > 200 and h > 200:
            return w, h
    except Exception:  # noqa: BLE001
        pass
    return 1920, 1080


#: 挪回屏幕内时窗口留出来的边距（避免贴边/被任务栏压住）
ONSCREEN_MARGIN = 60
#: 窗口挪回屏幕内时用的默认大小（屏幕不够大时自动缩小）
ONSCREEN_SIZE = (1280, 860)


def onscreen_position() -> tuple:
    """把窗口挪回屏幕内时用的 (left, top, width, height)：**屏幕上居中**、四周留边距。"""
    sw, sh = _screen_size()
    w = max(640, min(int(ONSCREEN_SIZE[0]), sw - 2 * ONSCREEN_MARGIN))
    h = max(480, min(int(ONSCREEN_SIZE[1]), sh - 2 * ONSCREEN_MARGIN))
    left = max(0, (sw - w) // 2)
    top = max(0, (sh - h) // 3)          # 稍微偏上，别被任务栏挡住
    return left, top, w, h


# ==========================================================
#  ★ v1.0.21（本次·唯一任务）：**最大化窗口不能直接设坐标**
# ==========================================================
# 上一轮真机失败的现场（日志逐字）：
#   `窗口被读成 maximized → 6 秒内没挪到屏幕内 → 日志「CDP 与 Win32 都没能移动窗口」`
#
# 父代理定位的根因（本版按这个实现）：
#   ① Chromium 在 `maximized` 状态下**忽略** `Browser.setWindowBounds` 的
#      `left/top/width/height`（只能改 state）→ 发坐标等于白发；
#   ② Win32 `SetWindowPos/MoveWindow` 对**最大化**窗口同样无效，必须先
#      `ShowWindow(hwnd, SW_RESTORE)` 变回 `normal` 才能移动；
#   ③ 而 `SW_RESTORE` 会把窗口恢复成**上次的大小**（可能就是全屏/离屏）——
#      所以顺序必须是：**先取消最大化 → 等状态生效 → 再挪 → 再读回校验**。
MOVE_RETRY_ROUNDS = 3                  # 整个"挪窗口"动作最多重试 3 轮
MOVE_RETRY_INTERVAL_SECONDS = 0.3      # 每轮之间间隔 300ms
UNMAXIMIZE_WAIT_SECONDS = 0.25         # 取消最大化后等 200~300ms（状态切换是异步的）
#: 这些状态都必须"先取消"才能设坐标（都不是 normal）
RESTORE_FIRST_STATES = ("maximized", "minimized", "fullscreen")

#: 用户点名要在日志里逐字核对的几行
STATE_UNMAXIMIZE_TEXT = "窗口状态=%s → 先取消最大化"
UNMAXIMIZED_OK_TEXT = "已取消最大化(state=normal)"
MOVE_ONSCREEN_OK_TEXT = "已把窗口挪到屏幕内可见位置（%d,%d,%d,%d）"
WIN32_MOVE_LOG = "Win32 兜底挪窗：hwnd=%s → (%d,%d,%d,%d) ok=%s"
NO_HWND_TEXT = "认领不到窗口句柄（hwnd=None）→ 这次只走 CDP（不猜、不对别的窗口乱动）"
MOVE_FAIL_TEXT = ("移动窗口失败（已重试 3 轮，手段=CDP+Win32）：计划=(%d,%d,%d,%d) 屏幕=%dx%d｜"
                  "cdp=%s｜win32=%s｜最后一次读回 state=%s rect=(%d,%d,%d,%d)")

#: `move_window()` 的记账（单测断言顺序/等待/失败不抛异常用；只记账，不影响流程）
_MOVE = {
    "attempts": 0,
    "ok": 0,
    "fail": 0,
    "rounds": 0,
    "waits": [],          # 每一次"等待"的秒数（单测断言取消最大化后等了 200~300ms）
    "order": [],          # "unmaximize" / "move" / "win32" 的调用顺序（单测断言）
    "last_rect": None,
    "last_state": "",
    "last_cdp": "",
    "last_win32": "",
}


def move_stats() -> dict:
    """`move_window()` 的记账快照（日志 / 报告 / 单测用；永远是拷贝）。"""
    return {
        "attempts": int(_MOVE.get("attempts") or 0),
        "ok": int(_MOVE.get("ok") or 0),
        "fail": int(_MOVE.get("fail") or 0),
        "rounds": int(_MOVE.get("rounds") or 0),
        "waits": list(_MOVE.get("waits") or []),
        "order": list(_MOVE.get("order") or []),
        "last_rect": _MOVE.get("last_rect"),
        "last_state": str(_MOVE.get("last_state") or ""),
        "last_cdp": str(_MOVE.get("last_cdp") or ""),
        "last_win32": str(_MOVE.get("last_win32") or ""),
    }


def reset_move_stats() -> None:
    """清掉 `move_window()` 的记账（**单测**用）。"""
    _MOVE.update({"attempts": 0, "ok": 0, "fail": 0, "rounds": 0, "waits": [], "order": [],
                  "last_rect": None, "last_state": "", "last_cdp": "", "last_win32": ""})


def move_fail_count() -> int:
    """`move_window()` 3 轮全失败过几次（单测断言"记日志不抛异常"用）。"""
    return int(_MOVE.get("fail") or 0)


def _pump(seconds: float) -> None:
    """等一小会儿（窗口状态切换是异步的）——把等待时长记账，单测能断言。

    任何异常都吞掉（**绝不因为等待把流程搞崩**）。
    """
    try:
        secs = max(0.0, float(seconds))
    except Exception:  # noqa: BLE001
        secs = 0.0
    try:
        _MOVE["waits"].append(round(secs, 3))
    except Exception:  # noqa: BLE001
        pass
    if secs <= 0:
        return
    try:
        time.sleep(secs)
    except Exception:  # noqa: BLE001
        pass


def _rect_of(info: dict | None, fallback=(0, 0, 0, 0)) -> tuple:
    """从一份窗口读数里取出 `(left, top, width, height)`；取不到就用 `fallback`。"""
    b = (info or {}).get("bounds") or {}
    try:
        return (int(b.get("left")), int(b.get("top")),
                int(b.get("width")), int(b.get("height")))
    except Exception:  # noqa: BLE001
        try:
            return tuple(int(v) for v in tuple(fallback)[:4])
        except Exception:  # noqa: BLE001
            return (0, 0, 0, 0)


def _rect_onscreen(rect, screen: tuple | None = None) -> bool:
    """这个矩形**在屏幕内看得见**吗（左上角在屏幕内、且没有被整个推到屏幕外）。

    ★ v1.0.21：判据故意宽松（只要求"看得见"）：离屏的 `left=20000` 一定 False，
      屏幕内居中的 `320,73,1280,860`（1920x1080）一定 True。
    """
    try:
        x, y, w, h = (int(v) for v in tuple(rect)[:4])
    except Exception:  # noqa: BLE001
        return False
    sw, sh = screen if screen is not None else _screen_size()
    try:
        sw, sh = max(200, int(sw)), max(200, int(sh))
    except Exception:  # noqa: BLE001
        sw, sh = 1920, 1080
    if w <= 0 or h <= 0:
        return False
    if x < 0 or y < 0:
        return False
    if x >= sw - 32 or y >= sh - 32:          # 左上角就在屏幕外 → 看不见
        return False
    if x + w <= 32 or y + h <= 32:            # 整块都在屏幕左边/上边之外
        return False
    return True


def _window_visible_ok(info: dict | None) -> bool:
    """读回的窗口读数是否已经满足"**在屏幕内可见 + 不是最小化**"（成功判据）。

    ★ 用户口径：「点了任务栏，窗口必须出现在屏幕内可见」。所以：
      · `minimized` → 不算成功；
      · 矩形不在屏幕内（例如 20000,20000）→ 不算成功；
      · `normal` / `maximized`（真全屏也算看得见）→ 只要矩形在屏幕内就算成功。
    """
    state = str((info or {}).get("state") or "")
    if state == "minimized":
        return False
    if not _rect_onscreen(_rect_of(info, (0, 0, 0, 0))):
        return False
    return state in ("", "normal", "maximized", "fullscreen")


def _read_window(session, page, logger=None, cdp=None, box: dict | None = None) -> dict:
    """读一次窗口状态 + 矩形（**CDP 优先**，CDP 不可用/读不到 → Win32 只读兜底）。

    返回 `{"windowId", "state", "bounds", "source"}`；任何失败都返回空 state（绝不抛异常）。
    """
    out = {"windowId": None, "state": "", "bounds": {}, "source": ""}
    if cdp is not None:
        try:
            got = cdp.send("Browser.getWindowForTarget") or {}
            b = got.get("bounds") or {}
            wid = got.get("windowId")
            out.update({"windowId": wid, "state": str(b.get("windowState") or ""),
                        "bounds": b or {}, "source": "cdp"})
            if isinstance(box, dict) and wid is not None:
                box["window_id"] = wid
            if out["state"] or b:
                return out
        except Exception as exc:  # noqa: BLE001
            _MOVE["last_cdp"] = f"getWindowForTarget 失败：{exc}"
    # ---------- Win32 只读兜底（与线程无关，看门狗线程里也能用）----------
    hwnd = _hwnd_for(session, page, logger, box)
    if hwnd is None:
        return out
    st = _win32_state(hwnd)
    rect = _win32_rect(hwnd)
    if st and rect is not None:
        out.update({"state": st, "source": "win32",
                    "bounds": {"left": rect[0], "top": rect[1], "width": rect[2],
                               "height": rect[3], "windowState": st}})
    return out


def _win32_show(hwnd, cmd: int, logger=None, reason: str = "") -> bool:
    """`ShowWindow(hwnd, cmd)` —— **全项目唯一**允许 ShowWindow 的地方（v1.0.30 起）。

    ★ 硬规则：`cmd` 属于"会让窗口出现在屏幕上"的那几个（`VISIBLE_SHOW_CMDS`：
      SW_RESTORE / SW_SHOW / SW_SHOWNORMAL / SW_SHOWMAXIMIZED / SW_SHOWDEFAULT …）时，
      **必须先过 `may_show(reason)`**：
        · 放行（captcha / login / manual / hotkey）→ 照常调用；
        · 没放行 → 记 `白名单拒绝显示（reason=…）→ 保持最小化`，
          改成 **沉底 + 不激活最小化**（`sink_to_bottom` + `minimize_no_activate`），
          **一次 ShowWindow 都不调**（单测断言）。
      最小化类命令（SW_MINIMIZE / SW_SHOWMINNOACTIVE）本来就不会让窗口出现在屏幕上，
      不需要闸门。失败只记日志、返回 False（绝不抛异常）。
    """
    if hwnd is None:
        return False
    u = _win32_user32()
    if u is None:
        return False
    cmd = int(cmd)
    if cmd in VISIBLE_SHOW_CMDS and not may_show(reason, logger):
        # ★ 用户口径「绝不显示优先」→ 沉到最底层 + 不激活最小化（**不调 ShowWindow**）
        sink_to_bottom(hwnd, logger)
        minimize_no_activate(hwnd, logger)
        return False
    try:
        before = _win32_state(hwnd)
        u.ShowWindow(int(hwnd), cmd)
        if cmd in VISIBLE_SHOW_CMDS:
            try:
                _VIS["show_window"] = int(_VIS.get("show_window") or 0) + 1
            except Exception:  # noqa: BLE001
                pass
        _log(logger, "debug", "Win32 ShowWindow(hwnd=%s, cmd=%d, reason=%s) 之前 state=%s",
             hwnd, cmd, str(reason or "-"), before)
        return True
    except Exception as exc:  # noqa: BLE001
        _log(logger, "debug", "Win32 ShowWindow(hwnd=%s, cmd=%d) 失败（忽略）：%s", hwnd, cmd, exc)
        return False


def _restore_normal(session, page, logger=None, cdp=None, wid=None, box: dict | None = None,
                    where: str = "", reason: str = "manual") -> bool:
    """★ v1.0.21：**先把窗口取消最大化/恢复成 normal**（CDP 优先，Win32 `SW_RESTORE` 兜底）。

    为什么必须先做：`maximized` / `minimized` / `fullscreen` 状态下，
    CDP 的 left/top/width/height 会被 Chromium 忽略、Win32 的 SetWindowPos 也不生效。

    ★ v1.0.30：**"设成 normal"本身就是一次"让窗口可见"的动作** → 两条路都必须先过
      `may_show(reason)`（没放行就**一个 CDP/Win32 调用都不做**，直接返回 False）。
    """
    if not may_show(reason, logger):
        return False
    if cdp is not None and wid is not None:
        try:
            cdp.send("Browser.setWindowBounds",
                     {"windowId": int(wid), "bounds": {"windowState": "normal"}})
            try:
                _VIS["set_bounds_normal"] = int(_VIS.get("set_bounds_normal") or 0) + 1
            except Exception:  # noqa: BLE001
                pass
            _MOVE["last_cdp"] = "setWindowState(normal) ok"
            return True
        except Exception as exc:  # noqa: BLE001
            _MOVE["last_cdp"] = f"setWindowState(normal) 失败：{exc}"
            _log(logger, "debug", "CDP 取消最大化失败（改走 Win32 SW_RESTORE）：%s", exc)
    if not _win32_allowed(session):
        return False
    return _win32_show(_hwnd_for(session, page, logger, box), SW_RESTORE, logger, reason=reason)


def move_window(session, page=None, logger=None, where: str = "",
                rect: tuple | None = None, rec: dict | None = None,
                reason: str = "manual") -> tuple:
    """★ v1.0.21（本次）：**先取消最大化 → 再挪 → 再读回校验**，最多重试 3 轮。

    返回 `(ok, rect)`：`ok=True` 表示读回已经"在屏幕内可见且不是最小化"，
    `rect` 是**最后一次读回**的 `(left, top, width, height)`。

    每一轮（最多 3 轮、轮间隔 300ms）：
      ① 读当前状态（CDP `Browser.getWindowForTarget`；CDP 不可用 → Win32 只读）；
      ② 状态是 `maximized/minimized/fullscreen` →
         `窗口状态=<state> → 先取消最大化` → CDP `setWindowState("normal")`，
         失败则 Win32 `ShowWindow(hwnd, SW_RESTORE)` → **等 200~300ms** → 重新读一次确认；
      ③ CDP `setWindowBounds({left,top,width,height})` → 读回校验；
      ④ 读回不在屏幕内 → **Win32 兜底**：`ShowWindow(SW_RESTORE)` +
         `SetWindowPos(hwnd, HWND_TOP, x, y, w, h, SWP_SHOWWINDOW)` → 再读回校验；
      ⑤ 3 轮都失败 → 记 `移动窗口失败（已重试 3 轮，手段=CDP+Win32）` + CDP/Win32 返回值 +
         最后一次读回的 rect，**返回 False（绝不抛异常）**。

    ★ hwnd 认领不到就**只走 CDP**（记一条日志），绝不对猜测出来的窗口乱动。

    ★ v1.0.30（本轮）：**整条路径最前面先过 `may_show(reason)`** —— 没放行就
      **一个 CDP / Win32 动作都不做**（`ShowWindow(SW_RESTORE)` /
      `setWindowBounds(normal)` 各 0 次），改成沉底 + 不激活最小化。
    """
    left, top, w, h = (tuple(int(v) for v in tuple(rect)[:4]) if rect is not None
                       else onscreen_position())
    if not may_show(reason, logger):
        try:
            ensure_bottom_minimized(session, reason=reason or where or "挪窗口（被拒）",
                                    logger=logger, page=page, cfg=None)
        except Exception:  # noqa: BLE001
            pass
        return False, (int(left), int(top), int(w), int(h))
    box = rec if isinstance(rec, dict) else _watch_box(session)
    screen = _screen_size()
    _MOVE["attempts"] = int(_MOVE.get("attempts") or 0) + 1
    last: dict = {}
    last_rect = (int(left), int(top), int(w), int(h))
    cdp_note = ""
    win32_note = "未调用"
    cdp = _new_cdp(session, page, logger)
    if cdp is None:
        cdp_note = "无 CDP 会话（看门狗线程里 Playwright 同步 CDP 用不了 / 取不到 CDP）"
    try:
        for rnd in range(1, int(MOVE_RETRY_ROUNDS) + 1):
            _MOVE["rounds"] = rnd
            info = _read_window(session, page, logger, cdp, box)
            wid = info.get("windowId") or (box or {}).get("window_id")
            state = str(info.get("state") or "")
            # ---------- ① 先取消最大化（最大化/最小化/全屏都设不了坐标） ----------
            if state in RESTORE_FIRST_STATES:
                _log(logger, "info", STATE_UNMAXIMIZE_TEXT, state)
                _MOVE["order"].append("unmaximize")
                _restore_normal(session, page, logger, cdp, wid, box, where, reason=reason)
                _pump(UNMAXIMIZE_WAIT_SECONDS)      # 状态切换是异步的 → 等 200~300ms
                again = _read_window(session, page, logger, cdp, box)
                state2 = str(again.get("state") or "")
                if state2 == "normal":
                    _log(logger, "info", UNMAXIMIZED_OK_TEXT)
                else:
                    _log(logger, "debug",
                         "取消最大化后 state=%s（这一轮继续挪，下一轮再取消一次）",
                         state2 or "取不到")
                last = again
            elif wid is not None and isinstance(box, dict):
                box["window_id"] = wid
            # ---------- ② 设坐标（必须在"已取消最大化"之后） ----------
            _MOVE["order"].append("move")
            if cdp is not None and wid is not None:
                try:
                    cdp.send("Browser.setWindowBounds", {
                        "windowId": int(wid),
                        "bounds": {"left": int(left), "top": int(top),
                                   "width": int(w), "height": int(h),
                                   "windowState": "normal"},
                    })
                    try:
                        _VIS["set_bounds_normal"] = int(_VIS.get("set_bounds_normal") or 0) + 1
                    except Exception:  # noqa: BLE001
                        pass
                    cdp_note = "setWindowBounds 已发送"
                except Exception as exc:  # noqa: BLE001
                    cdp_note = f"setWindowBounds 失败：{exc}"
                    _log(logger, "debug", "CDP 设窗口坐标失败（改走 Win32 兜底）：%s", exc)
            elif cdp is not None:
                cdp_note = "CDP 读不到 windowId（没法设坐标）"
            # ---------- ③ 读回校验 ----------
            last = _read_window(session, page, logger, cdp, box)
            last_rect = _rect_of(last, (left, top, w, h))
            if _window_visible_ok(last):
                return _move_succeed(last, last_rect, cdp_note, win32_note)
            # ---------- ④ Win32 兜底（ShowWindow(SW_RESTORE) + SetWindowPos） ----------
            hwnd = None
            if _win32_allowed(session):
                hwnd = _hwnd_for(session, page, logger, box)
            if hwnd is None:
                if _win32_allowed(session):
                    if rnd == 1:
                        _log(logger, "debug", NO_HWND_TEXT)
                    win32_note = "hwnd=None（认领不到，只走 CDP）"
                else:
                    win32_note = "未允许（单测/没有真机会话）"
            else:
                _MOVE["order"].append("win32")
                okw = _win32_move(hwnd, left, top, w, h, logger, reason=reason)
                win32_note = f"ShowWindow(SW_RESTORE)+SetWindowPos ok={okw}（hwnd={hwnd}）"
                last = _read_window(session, page, logger, cdp, box)
                last_rect = _rect_of(last, (left, top, w, h))
                if _window_visible_ok(last):
                    return _move_succeed(last, last_rect, cdp_note, win32_note)
            if rnd < int(MOVE_RETRY_ROUNDS):
                _pump(MOVE_RETRY_INTERVAL_SECONDS)
        # ---------- ⑤ 3 轮都失败：把 CDP/Win32 返回值 + 最后读回的 rect 全打进日志 ----------
        _MOVE["fail"] = int(_MOVE.get("fail") or 0) + 1
        _MOVE["last_rect"] = last_rect
        _MOVE["last_state"] = str(last.get("state") or "")
        _MOVE["last_cdp"] = cdp_note
        _MOVE["last_win32"] = win32_note
        _log(logger, "warning", MOVE_FAIL_TEXT, left, top, w, h, screen[0], screen[1],
             cdp_note or "未调用", win32_note, _MOVE["last_state"] or "取不到", *last_rect)
        _log(logger, "debug", MANUAL_OVERRIDE_CENTER_FAIL,
             f"{where}：CDP 与 Win32 都没能移动窗口".strip("："))
        return False, last_rect
    except Exception as exc:  # noqa: BLE001 —— 挪窗口失败绝不许把任务搞崩
        _MOVE["fail"] = int(_MOVE.get("fail") or 0) + 1
        _log(logger, "warning", "移动窗口时出异常（已忽略，手段=CDP+Win32）：%s", exc)
        return False, last_rect
    finally:
        _safe_detach(cdp)


def _move_succeed(info: dict, rect: tuple, cdp_note: str, win32_note: str) -> tuple:
    """记下"这次挪成功了"（记账 + 返回 `(True, rect)`）。"""
    rect = tuple(int(v) for v in tuple(rect)[:4])
    _MOVE["ok"] = int(_MOVE.get("ok") or 0) + 1
    _MOVE["last_rect"] = rect
    _MOVE["last_state"] = str((info or {}).get("state") or "")
    _MOVE["last_cdp"] = cdp_note
    _MOVE["last_win32"] = win32_note
    return True, rect


def _is_hidden(info: dict | None) -> bool:
    """这个窗口读数是不是"没在用户眼前"（最小化 / 离屏 / 读不到）。"""
    state = str((info or {}).get("state") or "")
    if state in ("minimized", ""):
        return True
    try:
        left = int(((info or {}).get("bounds") or {}).get("left"))
    except Exception:  # noqa: BLE001
        return True
    return left >= OFFSCREEN_LEFT_MIN


def _win32_allowed(session=None) -> bool:
    """★ Win32 兜底只在**真机会话**上用（单测/假会话一律不碰桌面上的真窗口）。

    判据：`WIN32_FALLBACK` 开着，且这个会话就是**看门狗登记过的那个**
    （`start_watchdog` 在生产路径 `browser.hide_window_at_start` 里调 —— 单测不会走那里）。

    ★ v1.0.21：**多窗口**时只要这个会话登记进看门狗（`_WATCH_SESSIONS`）就允许 ——
      上一版只认"最后一个登记的那个会话"，于是第 1、2 个窗口的 Win32 兜底被白白关掉
      （真机上就表现为"有些窗口只能靠 CDP，挪不动"）。
    """
    if not WIN32_FALLBACK:
        return False
    try:
        if _WATCH.get("hwnd") is not None:
            return True
        if session is not None and id(session) in _WATCH_SESSIONS:
            return True
        cur = _WATCH.get("session")
        return cur is not None and (session is None or cur is session)
    except Exception:  # noqa: BLE001
        return False


def _watch_box(session) -> dict:
    """这个会话自己的看门狗记录（没有记录就退回全局 `_WATCH`；**绝不新建**记录）。"""
    try:
        rec = _WATCH_SESSIONS.get(id(session))
        if isinstance(rec, dict):
            return rec
    except Exception:  # noqa: BLE001
        pass
    try:
        return _WATCH
    except Exception:  # noqa: BLE001
        return {}


def _hwnd_for(session, page, logger=None, rec: dict | None = None) -> object:
    """拿到这个会话的窗口句柄（看门狗线程里 CDP 用不了 → 只能靠 Win32）。

    ★ v1.0.21：按**每个窗口自己的记录**取 `hwnd`（多窗口并行时不会拿到别人的句柄）；
      认领不到就返回 None（调用方只走 CDP，**不对猜测出来的窗口乱动**）。
    """
    box = rec if isinstance(rec, dict) else _watch_box(session)
    hwnd = box.get("hwnd")
    if hwnd is not None:
        return hwnd
    info = {}
    try:
        info = window_info(session, page, logger)
    except Exception:  # noqa: BLE001
        info = {}
    hwnd = _win32_find_hwnd(info, logger,
                            title=str((box or {}).get("title") or "") or None, rec=box,
                            pid=(box or {}).get("pid"),
                            profile=(box or {}).get("profile") or "",
                            last_rect=(box or {}).get("last_rect") or None)
    if hwnd is not None and isinstance(box, dict):
        box["hwnd"] = hwnd
    return hwnd


def _page_title(session, page) -> str:
    """顺手记一下页面标题（认领 HWND 的第 ② 个判据）；拿不到就空串。"""
    try:
        if page is None:
            return ""
        t = page.title()
        return str(t or "")[:80]
    except Exception:  # noqa: BLE001
        return ""


def move_onscreen(session, page, logger=None, where: str = "", front: bool = True,
                  reason: str = "manual", rect: tuple | None = None,
                  rec: dict | None = None) -> bool:
    """★ v1.0.15：把窗口**挪到屏幕内可见位置**（居中），让用户真的看得见。

    ★ v1.0.21（本次）：真正的动作全部交给 `move_window()` ——
      **先取消最大化（maximized/minimized/fullscreen）→ 等 200~300ms → 再挪 →
      再读回校验 → 不对就 Win32 兜底 → 最多 3 轮**。
      上一版（v1.0.16~v1.0.20）是"直接发坐标 + 最多兜底一次"，遇到**最大化**窗口时
      Chromium 会忽略 left/top、Win32 的 SetWindowPos 对最大化窗口也无效 →
      真机日志就停在「CDP 与 Win32 都没能移动窗口」。

    历史坑（仍然有效）：
      ① **最小化/最大化状态下 Chromium 会忽略 `setWindowBounds` 的 left/top**
         （真机：CDP 报成功，窗口却还在 20000,20000）→ 必须先取消最大化/恢复；
      ② **看门狗线程里 Playwright 的同步 CDP 用不了**
         （真机报 `greenlet.error: Cannot switch to a different thread`）→
         所以 CDP 失败/读回不对时一律走 **Win32** 兜底（`ShowWindow(SW_RESTORE)` +
         `SetWindowPos`），最后再读回确认。

    ★ 顺带置前（`front=True`，reason="manual"）：把它抬到最前，否则窗口虽在屏幕内
      也可能被别的窗口盖住。失败只记日志、返回 False（绝不抛异常）。

    ★ v1.0.19：多一个 `rect=(left, top, width, height)` —— 多窗口"排开摆放"时
      每个窗口用自己的格子（见 `tile_rects`），不传就还是"屏幕内居中"。

    ★ v1.0.30（本轮）：**整条路径先过 `may_show(reason)`** —— 只有
      captcha / login / manual / hotkey 四条路允许把窗口挪到屏幕上；
      其它 reason（tab / switch / browse / recovery …）→ 一个 CDP / Win32 动作都不做，
      改成 **沉底 + 不激活最小化**（`ensure_bottom_minimized`），返回 False。
    """
    left, top, w, h = (tuple(int(v) for v in tuple(rect)[:4]) if rect is not None
                       else onscreen_position())
    if not may_show(reason, logger):
        # ★ 白名单拒绝 → 绝不把窗口弄到屏幕上（沉底 + 不激活最小化）
        try:
            ensure_bottom_minimized(session, reason=reason or where or "挪到屏幕内（被拒）",
                                    logger=logger, page=page)
        except Exception:  # noqa: BLE001
            pass
        return False
    box = rec if isinstance(rec, dict) else _watch_box(session)
    ok, got = move_window(session, page, logger, where=where,
                          rect=(left, top, w, h), rec=box, reason=reason)
    if not ok:
        return False
    try:
        rect2 = tuple(int(v) for v in tuple(got or (left, top, w, h))[:4])
    except Exception:  # noqa: BLE001
        rect2 = (int(left), int(top), int(w), int(h))
    _MANUAL["restore_calls"] = int(_MANUAL.get("restore_calls") or 0) + 1
    _MANUAL["last_centered"] = rect2
    _MANUAL["self_normal"] = True
    hwnd = None
    try:
        if _win32_allowed(session):
            hwnd = _hwnd_for(session, page, logger, box)
    except Exception:  # noqa: BLE001
        hwnd = None
    try:
        if hwnd is None:
            hwnd = (box or {}).get("hwnd")
        if hwnd is not None:
            _MANUAL["last_hwnd"] = int(hwnd)
    except Exception:  # noqa: BLE001
        pass
    # ★ 用户点名要的那一行（逐字）
    _log(logger, "info", MOVE_ONSCREEN_OK_TEXT, rect2[0], rect2[1], rect2[2], rect2[3])
    # ★ 老那一行保留（v1.0.16~v1.0.20 的日志核对脚本还在按它匹配，不删）
    _log(logger, "info", MANUAL_OVERRIDE_ONSCREEN_LOG, rect2[0], rect2[1], rect2[2], rect2[3])
    if front:
        # ★ v1.0.16：置前默认 reason 写死 "manual"（手动优先 / 显示按钮这条路）。
        # ★ v1.0.17：登录路径传 reason="login"（见 FOREGROUND_WHITELIST）。
        # ★ v1.0.21：句柄用**这个窗口自己认领到的那个**（认领不到才让下层自己找）
        bring_window_front(session, page, logger, where=str(reason or "manual"), hwnd=hwnd)
    return True


def _win32_user32():
    """拿 user32（拿不到返回 None）——**只读/只动窗口，绝不抛异常**。

    ★ `WIN32_FALLBACK` 是**单测开关**：关掉之后所有 Win32 兜底路径直接 no-op
      （单测里绝不能真去动用户桌面上的 Chrome 窗口）。
    """
    if not WIN32_FALLBACK:
        return None
    try:
        import ctypes

        return ctypes.windll.user32
    except Exception:  # noqa: BLE001
        return None


def _win32_class_of(hwnd) -> str:
    u = _win32_user32()
    if u is None:
        return ""
    try:
        import ctypes

        buf = ctypes.create_unicode_buffer(256)
        u.GetClassNameW(int(hwnd), buf, 256)
        return str(buf.value or "")
    except Exception:  # noqa: BLE001
        return ""


def _win32_rect(hwnd):
    """返回 (left, top, width, height)；失败返回 None。"""
    u = _win32_user32()
    if u is None:
        return None
    try:
        import ctypes

        class _RECT(ctypes.Structure):
            _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                        ("right", ctypes.c_long), ("bottom", ctypes.c_long)]

        r = _RECT()
        if not u.GetWindowRect(int(hwnd), ctypes.byref(r)):
            return None
        return (int(r.left), int(r.top),
                max(0, int(r.right) - int(r.left)), max(0, int(r.bottom) - int(r.top)))
    except Exception:  # noqa: BLE001
        return None


def _win32_state(hwnd) -> str:
    """Win32 读窗口状态：minimized / maximized / normal（读不到/句柄已失效返回 ""）。

    ★ v1.0.31：句柄失效时必须返回 ""（以前会返回 "normal" —— 因为 IsIconic/IsZoomed
      对无效句柄都返回 0，于是 80ms 快速守卫会把一个**已经关掉的窗口**当成"被还原"，
      每 80ms 徒劳地最小化一次，真机日志里刷出几十条 `SetWindowPlacement 不可用`）。
    """
    u = _win32_user32()
    if u is None:
        return ""
    try:
        # 句柄还在不在（假 user32 / 老内核没有 IsWindow 时跳过这一步，保持老行为）
        is_win = getattr(u, "IsWindow", None)
        if is_win is not None:
            try:
                if not bool(is_win(int(hwnd))):
                    return ""
            except Exception:  # noqa: BLE001
                pass
        if u.IsIconic(int(hwnd)):
            return "minimized"
        if u.IsZoomed(int(hwnd)):
            return "maximized"
        return "normal"
    except Exception:  # noqa: BLE001
        return ""


def _win32_text(hwnd) -> str:
    u = _win32_user32()
    if u is None:
        return ""
    try:
        import ctypes

        buf = ctypes.create_unicode_buffer(512)
        u.GetWindowTextW(int(hwnd), buf, 512)
        return str(buf.value or "")
    except Exception:  # noqa: BLE001
        return ""


#: 认领 HWND 时"矩形算对得上"的容差（像素）
HWND_RECT_TOL = 8
#: 认领 HWND 时"尺寸算接近"的容差（像素）
HWND_SIZE_TOL = 80
#: 认领 HWND 时"CDP 矩形 ↔ Win32 矩形"距离的上限（left/top/宽/高差值之和）；
#: 超过就认为"这不是我们那个窗口"，**宁可不认领**（绝不对着错的窗口乱挪）
HWND_MAX_DIST = 1600
#: 认领 HWND 时"必须**明显**比第二名更接近"的余量（差值之和）。
#: ★ v1.0.21 第 2 次真机教训：本机还开着**另一个**同项目的实例，它的窗口也停在
#:   `20000,20000`（大小几乎一样）→ "第一个对得上就用它"会认错窗口（把别人的窗口挪了）。
#:   现在不够明显就**不认领**（只走 CDP），绝不乱动错的窗口。
HWND_MIN_MARGIN = 8
#: ★ v1.0.33（任务 A）：CDP 矩形读不到时，用"这个会话最后一次已知矩形"认领的容差（像素）。
HWND_LAST_RECT_TOL = 40
#: ★ v1.0.33（任务 A）：同一会话"认领失败"日志的最小间隔（秒）——
#:   60 秒内最多 1 条 WARNING，其余降为 DEBUG（用户朋友的日志里这行刷屏了）。
CLAIM_FAIL_LOG_INTERVAL = 60.0

#: ★ v1.0.33：每条窗口记录上次记"认领失败"的时刻（key = id(rec)）。
_CLAIM_FAIL_AT: dict = {}


def reset_claim_fail_log() -> None:
    """清空"认领失败"的降噪时间戳（单测/切会话用）。"""
    try:
        _CLAIM_FAIL_AT.clear()
    except Exception:  # noqa: BLE001
        pass


def _claim_fail_log(rec, logger, msg: str, *args) -> None:
    """★ v1.0.33：**认领失败降噪** —— 同一会话 60 秒最多 1 条 WARNING，其余 DEBUG。

    为什么：CDP `Browser.getWindowBounds` 返回 None 时，看门狗每 1.5 秒就会尝试认领一次，
    用户朋友的日志里 `认领窗口句柄失败：3 个候选窗口都对不上` 几秒一条、刷屏。
    注意：**只降日志级别，不改变"宁可不动"的行为**（失败时仍然不碰任何窗口）。
    """
    now = _manual_now()
    key = id(rec) if isinstance(rec, dict) else 0
    last_raw = None
    try:
        last_raw = _CLAIM_FAIL_AT.get(key)
        last = float(last_raw or 0.0)
    except Exception:  # noqa: BLE001
        last = 0.0
    if last_raw is None or (now - last) >= float(CLAIM_FAIL_LOG_INTERVAL):
        _CLAIM_FAIL_AT[key] = now
        _log(logger, "warning", msg, *args)
    else:
        _log(logger, "debug", msg, *args)


def _session_profile(session) -> str:
    """这个会话用的 `--user-data-dir`（profile 路径）；拿不到返回空串。

    ★ v1.0.33（任务 A ①）：认领兜底链的第 1 层 —— 按 profile 精确匹配本项目 Chrome 窗口。
    """
    if session is None:
        return ""
    for attr in ("_profile", "profile"):
        try:
            val = getattr(session, attr, "")
            if val:
                return str(val)
        except Exception:  # noqa: BLE001
            continue
    try:
        fn = getattr(session, "stop_profile", None)
        if callable(fn):
            return str(fn() or "")
    except Exception:  # noqa: BLE001
        pass
    return ""


def _enrich_profiles(found: list, logger=None) -> None:
    """给候选窗口补上 `--user-data-dir`（读进程命令行，带缓存；读不到就留空）。

    ★ v1.0.33：只在"需要按 profile 认领"时才补，不超过一次进程命令行读（`_proc_cmdline` 有缓存）。
    """
    for it in found or []:
        if it.get("profile"):
            continue
        pid = it.get("pid")
        if not pid:
            continue
        try:
            it["profile"] = profile_of_cmdline(_proc_cmdline(pid))
        except Exception as exc:  # noqa: BLE001
            _log(logger, "debug", "读窗口进程命令行失败（忽略）：%s", exc)
            it["profile"] = ""


def _win32_pid_of(hwnd):
    """这个窗口属于哪个进程（`GetWindowThreadProcessId`）；取不到返回 None。"""
    if hwnd is None:
        return None
    u = _win32_user32()
    if u is None:
        return None
    try:
        import ctypes

        pid = ctypes.c_ulong(0)
        u.GetWindowThreadProcessId(int(hwnd), ctypes.byref(pid))
        val = int(pid.value or 0)
        return val or None
    except Exception:  # noqa: BLE001
        return None


def _cdp_browser_pid(session, page, logger=None):
    """用 CDP 问出**这个浏览器进程的 PID**（`SystemInfo.getProcessInfo`）；拿不到返回 None。

    为什么要它：认领 HWND 时"同一个进程"是最硬的证据 —— 本机可能同时开着好几个
    Chrome（你自己的浏览器、另一个同项目实例），它们的窗口尺寸/坐标可能一模一样。
    拿不到就返回 None（不影响任何流程，退回到标题/矩形匹配）。
    """
    cdp = _new_cdp(session, page, logger)
    if cdp is None:
        return None
    try:
        data = cdp.send("SystemInfo.getProcessInfo") or {}
        for it in (data.get("processInfo") or []):
            try:
                if str(it.get("type") or "") == "browser":
                    pid = int(it.get("id") or 0)
                    return pid or None
            except Exception:  # noqa: BLE001
                continue
        return None
    except Exception as exc:  # noqa: BLE001
        _log(logger, "debug", "拿不到浏览器进程 PID（忽略，按标题/矩形认领）：%s", exc)
        return None
    finally:
        _safe_detach(cdp)


def _hwnd_dist(rect, want, want_size=None) -> int:
    """矩形"有多接近"（left/top/宽/高 差值之和，越小越像同一个窗口）。"""
    try:
        d = abs(int(rect[0]) - int(want[0])) + abs(int(rect[1]) - int(want[1]))
        if want_size is not None:
            d += abs(int(rect[2]) - int(want_size[0])) + abs(int(rect[3]) - int(want_size[1]))
        return int(d)
    except Exception:  # noqa: BLE001
        return 1 << 30


def _win32_find_hwnd(info: dict | None = None, logger=None, title: str | None = None,
                     rec: dict | None = None, pid=None, profile: str | None = None,
                     last_rect: dict | None = None):
    """按 **profile / 进程号 / CDP 矩形 / 最后已知矩形 / 页面标题** 反查 Chrome 顶层窗口的 HWND。

    为什么要它：看门狗在**后台线程**里跑，而 Playwright 的同步 API 是"跟着创建它的线程"
    的（真机实测：跨线程直接报 `greenlet.error: Cannot switch to a different thread`）。
    所以探测/移动都准备了 Win32 这条**与线程无关**的兜底路径。

    ★ v1.0.16 真机教训：**"最大的那个可见 Chrome 窗口"经常不是我们那个**（本机还有别的
      Chromium 程序/浏览器窗口），挪错窗口会让用户觉得"还是没弹出来"。

    ★ v1.0.21 认领规则（更稳，**宁可不认领也不乱动**）：
        ① 窗口标题里带**这个窗口的页面标题**（≥3 字）；
        ② 同一个浏览器进程（`pid`）；
        ③ `left/top` 对得上（±8px）且尺寸对得上（±80px）→ 取**最接近**的（必须明显更近）；
        ④ 标题含 Chrome + 尺寸接近（±80px）→ 同上；
        ⑤ Chrome 候选里矩形距离 ≤ `HWND_MAX_DIST` → 同上；
        ⑥ 候选只有 1 个 Chrome 窗口 → 就是它；
        ⑦ 都不满足 → **返回 None**（调用方只走 CDP；**绝不**再"取最大的那个"乱猜）。

    ★ v1.0.33（任务 A）：用户朋友的日志里 CDP `Browser.getWindowBounds` 返回 None、
      页面标题是空的 → 上一版 3 个候选全部匹配失败。现在多两层**兜底**（见
      `_hwnd_choose`）：① 按 profile 精确匹配（`--user-data-dir`）；
      ③ CDP 矩形为 None 时用**最后一次已知矩形（±40px）**或"屏幕内唯一/最大可见 Chrome 窗口"；
      标题匹配降为最后一层。全都不确定仍然返回 None（宁可不认领）。
    只读，绝不抛异常。
    """
    u = _win32_user32()
    if u is None:
        return None
    # ★ `info` 既可能是 `window_info()` 的整包（带 "bounds"），也可能直接是 bounds 本身
    b: dict = {}
    if isinstance(info, dict):
        inner = info.get("bounds")
        b = inner if isinstance(inner, dict) and inner else (
            info if ("left" in info or "top" in info) else {})
    want = None
    want_size = None
    try:
        if b:
            want = (int(b.get("left")), int(b.get("top")))
            want_size = (int(b.get("width")), int(b.get("height")))
    except Exception:  # noqa: BLE001
        want, want_size = None, None
    if want_size is not None and (want_size[0] < 200 or want_size[1] < 200):
        want_size = None                     # 尺寸不可信 → 只按位置/标题认
    box = rec if isinstance(rec, dict) else {}
    hint = str(title if title is not None
               else (box.get("title") or _WATCH.get("title") or "")).strip()
    if profile is None:
        profile = str(box.get("profile") or "")
    if last_rect is None:
        last_rect = box.get("last_rect") if isinstance(box.get("last_rect"), dict) else None
    found: list = []

    def _cb(hwnd, _lparam):
        try:
            if not u.IsWindowVisible(int(hwnd)):
                return True
            cls = _win32_class_of(hwnd)
            if "Chrome_WidgetWin" not in cls or cls.endswith("_0"):
                return True
            rect = _win32_rect(hwnd)
            if rect is None or rect[2] <= 0 or rect[3] <= 0:
                return True
            st = _win32_state(hwnd)
            # 最小化窗口的 GetWindowRect 是 (-32000,-32000)：位置不可信，但尺寸还能用
            if st != "minimized" and (rect[2] < 200 or rect[3] < 200):
                return True
            text = _win32_text(hwnd)
            found.append({"hwnd": hwnd, "rect": rect, "state": st, "text": text,
                          "pid": _win32_pid_of(hwnd),
                          "chrome": "chrome" in str(text or "").lower()})
        except Exception:  # noqa: BLE001
            pass
        return True

    try:
        import ctypes

        CB = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
        u.EnumWindows(CB(_cb), 0)
    except Exception as exc:  # noqa: BLE001
        _log(logger, "debug", "Win32 枚举窗口失败（忽略）：%s", exc)
        return None
    if not found:
        _claim_fail_log(box, logger, "认领窗口句柄失败：桌面上没有可见的 Chrome 顶层窗口")
        return None
    # ★ v1.0.33：要按 profile 认领 → 先把候选窗口的 `--user-data-dir` 读出来（带缓存）
    if profile:
        try:
            _enrich_profiles(found, logger)
        except Exception as exc:  # noqa: BLE001
            _log(logger, "debug", "补窗口 profile 失败（忽略）：%s", exc)
    hwnd = _hwnd_choose(found, want, want_size, hint,
                        box.get("pid") if pid is None else pid,
                        profile=profile, last_rect=last_rect)
    if hwnd is None:
        _claim_fail_log(
            box, logger,
            "认领窗口句柄失败：%d 个候选窗口都对不上（宁可不认领，也不动错的窗口；"
            "CDP 矩形=%s 页面标题=%r profile=%r）",
            len(found), want, hint, str(profile or "")[-60:],
        )
    else:
        try:
            _CLAIM_FAIL_AT.pop(id(box), None)      # 认领成功 → 下次失败可以立刻记一条
        except Exception:  # noqa: BLE001
            pass
        _log(logger, "debug", "已认领窗口句柄 hwnd=%s（矩形=%s，标题=%r，profile=%r）",
             hwnd, want, hint, str(profile or "")[-60:])
    return hwnd


def _hwnd_pick_clear(cands: list, want, want_size) -> object:
    """候选里取"**明显**最接近 CDP 矩形"的那个；不够明显（并列）→ None（宁可不认领）。

    ★ v1.0.21 真机教训（第 2 次真机跑出来的）：本机还开着**另一个**同项目的浏览器实例，
      它的窗口也停在 `20000,20000`（大小几乎一样）→ 上一版"第一个对得上就用它"会认错窗口，
      结果把**别人的窗口**最大化/挪来挪去，我们自己的窗口一动不动。
      现在多一条"必须明显更接近（余量 ≥ `HWND_MIN_MARGIN`）"，否则**不认领**。
    """
    if not cands:
        return None
    try:
        ordered = sorted(cands, key=lambda it: _hwnd_dist(it["rect"], want, want_size))
    except Exception:  # noqa: BLE001
        return None
    if len(ordered) == 1:
        return ordered[0]["hwnd"]
    d0 = _hwnd_dist(ordered[0]["rect"], want, want_size)
    d1 = _hwnd_dist(ordered[1]["rect"], want, want_size)
    if int(d1) - int(d0) >= int(HWND_MIN_MARGIN):
        return ordered[0]["hwnd"]
    return None


def _hwnd_choose(found: list, want, want_size, hint: str = "", pid=None,
                 profile: str = "", last_rect: dict | None = None) -> object:
    """从 Win32 枚举到的候选里**选出我们那个窗口**（认不准返回 None；纯函数，单测直接调）。

    ★ v1.0.33（任务 A）兜底认领链（按可靠性排序，命中即用；全都不确定 → None）：
      ① **按 profile 路径**：候选窗口的 `--user-data-dir` 与本会话 profile 精确匹配
         （读进程命令行；`project_windows()` 用的就是这套能力）→ **必须唯一**，
         匹配到 2 个且分不出明显更近的 → **不认领**（返回 None）；
      ② **按浏览器 PID**：`GetWindowThreadProcessId(hwnd) == pid`（CDP 进程信息 / 启动时记录）；
      ③ **按尺寸容差**：CDP 矩形为 None 时，用该会话**最后一次已知矩形（±40px）**，
         或"屏幕内**唯一/最大**可见 Chrome 窗口"（多个面积并列 → 放弃）；
      ④ **标题**匹配（页面标题 ≥3 字）作为最后一层（老规则保留）。
    之后才是老规则的"矩形完全对上 / 标题含 Chrome + 尺寸接近 / 只有 1 个 Chrome 窗口"。
    """
    if not found:
        return None
    low = str(hint or "").strip().lower()
    # ---------- ① 按 profile 精确匹配（最硬：`--user-data-dir` 就是我们的资料目录） ----------
    if profile:
        want_p = _norm_path(profile)
        hits = [it for it in found
                if it.get("profile") and _norm_path(it.get("profile")) == want_p]
        if len(hits) == 1:
            return hits[0]["hwnd"]
        if hits:
            # ★ 同一个 profile 出现 2 个窗口 → 只在"明显更近"时才认，否则**放弃**
            return _hwnd_pick_clear(hits, want, want_size)
    # ---------- ② 同一个浏览器进程（最硬的证据之二） ----------
    if pid is not None:
        try:
            same = [it for it in found
                    if it.get("pid") is not None and int(it["pid"]) == int(pid)]
        except Exception:  # noqa: BLE001
            same = []
        if len(same) == 1:
            return same[0]["hwnd"]
        if same:
            got = _hwnd_pick_clear(same, want, want_size)
            if got is not None:
                return got
    cands = [it for it in found if it.get("chrome")]
    # ---------- ③ 按尺寸容差（CDP 矩形为 None 时才用；必须唯一） ----------
    if want is None:
        lr = last_rect if isinstance(last_rect, dict) else {}
        lw = lh = None
        try:
            if lr:
                last_rect_tuple = (int(lr.get("left")), int(lr.get("top")),
                                   int(lr.get("width")), int(lr.get("height")))
                lw, lh = last_rect_tuple[2], last_rect_tuple[3]
            else:
                last_rect_tuple = None
        except Exception:  # noqa: BLE001
            last_rect_tuple = None
        if last_rect_tuple is not None and lw and lh:
            tol = int(HWND_LAST_RECT_TOL)
            near = []
            for it in found:
                if it.get("state") == "minimized":
                    continue
                r = it.get("rect") or (0, 0, 0, 0)
                try:
                    if (abs(int(r[0]) - int(last_rect_tuple[0])) <= tol
                            and abs(int(r[1]) - int(last_rect_tuple[1])) <= tol
                            and abs(int(r[2]) - int(last_rect_tuple[2])) <= tol
                            and abs(int(r[3]) - int(last_rect_tuple[3])) <= tol):
                        near.append(it)
                except Exception:  # noqa: BLE001
                    continue
            if len(near) == 1:
                return near[0]["hwnd"]
            if len(near) > 1:
                return None                 # 多个都像 → 无法唯一确定，宁可不认领
        # 没有"最后已知矩形" → 屏幕上**唯一/最大**可见 Chrome 窗口（多个并列 → 放弃）
        try:
            screen = _screen_size()
        except Exception:  # noqa: BLE001
            screen = (0, 0)
        vis = []
        for it in cands:
            if it.get("state") == "minimized":
                continue
            r = it.get("rect") or (0, 0, 0, 0)
            try:
                if int(r[2]) < 200 or int(r[3]) < 200:
                    continue
                if screen and screen[0] and screen[1]:
                    if not _rect_onscreen(r, screen):
                        continue
            except Exception:  # noqa: BLE001
                continue
            vis.append(it)
        if len(vis) == 1:
            return vis[0]["hwnd"]
        if len(vis) > 1:
            try:
                ordered = sorted(vis, key=lambda it: int(it["rect"][2]) * int(it["rect"][3]),
                                 reverse=True)
                a0 = int(ordered[0]["rect"][2]) * int(ordered[0]["rect"][3])
                a1 = int(ordered[1]["rect"][2]) * int(ordered[1]["rect"][3])
                if a0 > a1:
                    return ordered[0]["hwnd"]      # 唯一最大 → 认它
            except Exception:  # noqa: BLE001
                pass
            return None
    # ---------- ④ 标题对上（兜底最后一层：页面标题是那个窗口独有的） ----------
    if len(low) >= 3:
        hits = [it for it in found if low in str(it.get("text") or "").lower()]
        if len(hits) == 1:
            return hits[0]["hwnd"]
        if hits:
            got = _hwnd_pick_clear(hits, want, want_size)
            if got is not None:
                return got
    # ---------- ⑤ 矩形完全对上（老规则） ----------
    if want is not None:
        near = []
        for it in found:
            if it.get("state") == "minimized":
                continue                      # 最小化窗口的位置不可信（-32000）
            r = it.get("rect") or (0, 0, 0, 0)
            try:
                ok = (abs(int(r[0]) - int(want[0])) <= HWND_RECT_TOL
                      and abs(int(r[1]) - int(want[1])) <= HWND_RECT_TOL
                      and (want_size is None
                           or (abs(int(r[2]) - int(want_size[0])) <= HWND_SIZE_TOL
                               and abs(int(r[3]) - int(want_size[1])) <= HWND_SIZE_TOL)))
            except Exception:  # noqa: BLE001
                ok = False
            if ok:
                near.append(it)
        got = _hwnd_pick_clear(near, want, want_size)
        if got is not None:
            return got
    # ---------- ⑥ 标题含 Chrome + 尺寸接近 ----------
    if want_size is not None and cands:
        try:
            close = [it for it in cands
                     if abs(int(it["rect"][2]) - int(want_size[0])) <= HWND_SIZE_TOL
                     and abs(int(it["rect"][3]) - int(want_size[1])) <= HWND_SIZE_TOL]
        except Exception:  # noqa: BLE001
            close = []
        if want is not None:
            close = [it for it in close
                     if _hwnd_dist(it["rect"], want, want_size) <= HWND_MAX_DIST]
            got = _hwnd_pick_clear(close, want, want_size)
            if got is not None:
                return got
        elif len(close) == 1:
            return close[0]["hwnd"]
    # ---------- ⑦ Chrome 候选里矩形最接近且距离够小 ----------
    if want is not None and cands:
        try:
            near = [it for it in cands
                    if _hwnd_dist(it["rect"], want, want_size) <= HWND_MAX_DIST]
        except Exception:  # noqa: BLE001
            near = []
        got = _hwnd_pick_clear(near, want, want_size)
        if got is not None:
            return got
    # ---------- ⑧ 只有一个 Chrome 窗口 → 就是它（但"离得太远"时仍然不认领） ----------
    if len(cands) == 1:
        if want is None:
            return cands[0]["hwnd"]           # 连 CDP 矩形都没有 → 桌面上就这一个浏览器，认它
        if _hwnd_dist(cands[0]["rect"], want, want_size) <= HWND_MAX_DIST:
            return cands[0]["hwnd"]
    # ---------- ⑨ 认不准 → 不认领 ----------
    return None


def _win32_move(hwnd, left: int, top: int, w: int, h: int, logger=None,
                reason: str = "manual") -> bool:
    """Win32 兜底：**先 `ShowWindow(SW_RESTORE)` 取消最大化** → 再挪到 (left,top,w,h)。

    ★ v1.0.21：上一版只 `SetWindowPos`，对**最大化**窗口无效（父代理定位的根因 ②）。
      现在固定先 `SW_RESTORE`（最大化 → normal），再
      `SetWindowPos(hwnd, HWND_TOP, x, y, w, h, SWP_SHOWWINDOW)`；
      注意 `SW_RESTORE` 会把窗口恢复成**上次的大小**，所以必须**紧接着**设坐标。
    失败返回 False（只记日志，绝不抛异常）。

    ★ v1.0.30：`SW_RESTORE` 会让窗口出现在屏幕上 → **必须先过 `may_show(reason)`**；
      没放行就**这一整个函数什么都不做**（返回 False，调用方会沉底 + 不激活最小化）。
    """
    if hwnd is None:
        return False
    u = _win32_user32()
    if u is None:
        return False
    if not may_show(reason, logger):
        return False
    try:
        before = _win32_state(hwnd)
        try:
            _win32_show(int(hwnd), SW_RESTORE, logger, reason=reason)  # 最大化/最小化 → normal
        except Exception as exc:  # noqa: BLE001
            _log(logger, "debug", "Win32 ShowWindow(SW_RESTORE) 失败（继续试 SetWindowPos）：%s", exc)
        ok = bool(u.SetWindowPos(int(hwnd), 0, int(left), int(top), int(w), int(h),
                                 SWP_SHOWWINDOW))
        err = 0
        if not ok:
            try:
                import ctypes

                err = int(ctypes.windll.kernel32.GetLastError())
            except Exception:  # noqa: BLE001
                err = 0
            # 某些情况下上面那次会返回 0（z 序/激活被拒）→ 再来一次，这次不动 z 序
            ok = bool(u.SetWindowPos(int(hwnd), 0, int(left), int(top), int(w), int(h),
                                     SWP_NOZORDER | SWP_NOACTIVATE | SWP_SHOWWINDOW))
        _log(logger, "info", WIN32_MOVE_LOG, hwnd, left, top, w, h, ok)
        if not ok:
            _log(logger, "debug", "Win32 SetWindowPos 返回 0（GetLastError=%s，之前 state=%s）",
                 err, before)
        return ok
    except Exception as exc:  # noqa: BLE001
        _log(logger, "debug", "Win32 挪窗失败（忽略）：%s", exc)
        return False


def _win32_minimize(hwnd, logger=None) -> bool:
    """Windows 老路子：把窗口最小化（`ShowWindow(hwnd, SW_MINIMIZE)`）。

    ★ v1.0.30：**后台一律走 `minimize_no_activate()`**（`SW_SHOWMINNOACTIVE`，不抢焦点）；
      本函数只作为它失败后的兜底，以及"按项目窗口批量最小化"的实现。
    """
    if hwnd is None:
        return False
    u = _win32_user32()
    if u is None:
        return False
    try:
        return bool(u.ShowWindow(int(hwnd), SW_MINIMIZE))
    except Exception as exc:  # noqa: BLE001
        _log(logger, "debug", "Win32 最小化失败（忽略）：%s", exc)
        return False


# ==========================================================
#  ★ v1.0.30（本轮·B）：**兜底 = 沉到最底层 + 不抢焦点**
# ==========================================================
# 用户口径：「**或者**它跳出来时**不会占据屏幕上的主窗口，而是在所有窗口的最背后**，
#   不会影响工作，然后就自己关闭。」+「**绝不显示**优先于**窗口总是找得到**」。
#
# 三个 Win32 动作（都只动**我们自己那个** hwnd，失败**只记日志、绝不抛异常**）：
#   ① `sink_to_bottom(hwnd)`      —— SetWindowPos(HWND_BOTTOM, SWP_NOMOVE|NOSIZE|NOACTIVATE)
#   ② `minimize_no_activate(hwnd)` —— SetWindowPlacement(showCmd=SW_SHOWMINNOACTIVE)
#                                     （失败退回 ShowWindow(SW_MINIMIZE) + 记 WARNING）
#   ③ `ensure_bottom_minimized(session, reason)` —— 读状态 → 沉底 → 不激活最小化 → 复核
#      （state=minimized 且 `GetForegroundWindow() != hwnd`；不满足就重试 1 次）
HWND_BOTTOM = 1
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
SWP_SHOWWINDOW = 0x0040


class _WINDOWPLACEMENT(ctypes.Structure):
    """`SetWindowPlacement` 要的结构（只用 `showCmd`，其余字段带给系统就行）。"""

    _fields_ = [
        ("length", ctypes.c_uint),
        ("flags", ctypes.c_uint),
        ("showCmd", ctypes.c_uint),
        ("ptMinPosition", ctypes.wintypes.POINT),
        ("ptMaxPosition", ctypes.wintypes.POINT),
        ("rcNormalPosition", ctypes.wintypes.RECT),
    ]


def _win32_foreground_hwnd():
    """当前前台窗口的 hwnd（读不到返回 None；只读，绝不抛异常）。"""
    u = _win32_user32()
    if u is None:
        return None
    try:
        got = u.GetForegroundWindow()
        return int(got) if got else None
    except Exception:  # noqa: BLE001
        return None


def sink_to_bottom(hwnd, logger=None) -> bool:
    """**把一个窗口沉到所有窗口的最底层**（不动位置、不动大小、不激活它）。

    `SetWindowPos(hwnd, HWND_BOTTOM, 0,0,0,0, SWP_NOMOVE|SWP_NOSIZE|SWP_NOACTIVATE)`。
    失败只记日志、返回 False（**绝不抛异常**）。
    """
    if hwnd is None:
        return False
    u = _win32_user32()
    if u is None:
        return False
    try:
        ok = bool(u.SetWindowPos(int(hwnd), HWND_BOTTOM, 0, 0, 0, 0,
                                 SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE))
        try:
            _VIS["sink"] = int(_VIS.get("sink") or 0) + 1
            _VIS["order"].append("sink")
        except Exception:  # noqa: BLE001
            pass
        if not ok:
            _log(logger, "debug", "Win32 SetWindowPos(HWND_BOTTOM) 返回 0（hwnd=%s，忽略）", hwnd)
        return ok
    except Exception as exc:  # noqa: BLE001
        _log(logger, "debug", "Win32 沉底失败（忽略）：%s", exc)
        return False


def minimize_no_activate(hwnd, logger=None) -> bool:
    """**最小化但不抢占焦点**：`SetWindowPlacement(showCmd = SW_SHOWMINNOACTIVE)`。

    为什么不用 `ShowWindow(SW_MINIMIZE)`：那个会**激活**窗口（真机上就是"弹一下"）。
    失败退回 `ShowWindow(SW_MINIMIZE)` 并记一条 WARNING（用户在日志里能看到降级）。
    任何失败都不抛异常。
    """
    if hwnd is None:
        return False
    u = _win32_user32()
    if u is None:
        return False
    ok = False
    try:
        # ★ v1.0.30 真机教训（必须）：**先读出当前的 WINDOWPLACEMENT，只改 showCmd** ——
        #   直接用一个"零初始化"的结构体会把 `rcNormalPosition` 写成 (0,0,0,0)，
        #   Windows 之后 `SW_RESTORE` 就把它还原成屏幕左上角一个 516x151 的**小窗**
        #   （真机采样抓到：`rect=[0,0,516,151]` 而且它跑到了前台）。
        wp = _WINDOWPLACEMENT()
        got = False
        try:
            wp.length = ctypes.sizeof(_WINDOWPLACEMENT)
            got = bool(u.GetWindowPlacement(int(hwnd), ctypes.byref(wp)))
        except Exception:  # noqa: BLE001
            got = False
        if not got:
            wp = _WINDOWPLACEMENT()
            wp.length = ctypes.sizeof(_WINDOWPLACEMENT)
        wp.showCmd = SW_SHOWMINNOACTIVE
        ok = bool(u.SetWindowPlacement(int(hwnd), ctypes.byref(wp)))
        try:
            _VIS["minimize_no_activate"] = int(_VIS.get("minimize_no_activate") or 0) + 1
            _VIS["order"].append("minimize_no_activate")
        except Exception:  # noqa: BLE001
            pass
        if ok:
            _MANUAL["last_seen_state"] = "minimized"
            _MANUAL["self_normal"] = False
            return True
        _log(logger, "debug", "SetWindowPlacement(SW_SHOWMINNOACTIVE) 返回 0（hwnd=%s）", hwnd)
    except Exception as exc:  # noqa: BLE001
        _log(logger, "debug", "SetWindowPlacement 失败（改 ShowWindow(SW_MINIMIZE)）：%s", exc)
    # ---------- 兜底：老路子（会激活，所以**记 WARNING**，用户在日志里能看到降级） ----------
    try:
        fell = bool(u.ShowWindow(int(hwnd), SW_MINIMIZE))
        _log(logger, "warning",
             "不激活最小化失败（SetWindowPlacement 不可用，hwnd=%s）→ 退回 ShowWindow(SW_MINIMIZE)"
             "（这一下可能会闪一下焦点）", hwnd)
        if fell:
            _MANUAL["last_seen_state"] = "minimized"
            _MANUAL["self_normal"] = False
        return fell
    except Exception as exc:  # noqa: BLE001
        _log(logger, "debug", "Win32 兜底最小化失败（忽略）：%s", exc)
        return False


def ensure_bottom_minimized(session, reason: str = "", cfg=None, logger=None,
                            page=None) -> dict:
    """**兜底闸门**：保证这个窗口"在最底层 + 最小化 + 不在前台"。

    每个**可能引起激活的操作之后**都调它（新开标签 / 关标签 / 切目标 / 进主页 / 作品 /
    推荐页浏览 / recovery 重开 / 写完配置日志后）—— 保守做法是挂在
    `enforce_minimized()` 里面（`after_activation()`），调用点不用逐处硬编码。

    流程：读状态 → 需要时 **先 `sink_to_bottom` 再 `minimize_no_activate`** → 复核
    （`state == "minimized"` **且** `GetForegroundWindow() != hwnd`）→ 不满足就**重试 1 次**
    （日志 `窗口仍在前台（重试 1 次）`）→ 仍不满足**只记日志、绝不抛异常**。

    返回 `{"ok", "hwnd", "state", "foreground", "retried", "reason"}`（永远不抛）。
    """
    label = str(reason or "操作后")
    out = {"ok": False, "hwnd": None, "state": "", "foreground": None,
           "retried": False, "reason": label}
    try:
        _VIS["ensure_reasons"].append(label)
    except Exception:  # noqa: BLE001
        pass
    try:
        if page is None:
            try:
                page = getattr(session, "page", None)
            except Exception:  # noqa: BLE001
                page = None
        # ★ v1.0.31：**窗口本来就该可见的两个窗口期，绝不主动收纳** ——
        #   ① login 扫码模式：按回去你就看不见二维码；
        #   ② 手动优先（你刚点出来，30 分钟）：按回去等于"点了也没用"。
        #   这两条与 `enforce_minimized()` 里的跳过逐一对应（不额外造新行为）。
        hold = _visible_hold_reason(cfg)
        if hold:
            _VIS["ensure_skips"] = int(_VIS.get("ensure_skips") or 0) + 1
            _log(logger, "debug", NAV_SKIP_SHOW_LOG, label, hold)
            out["skipped"] = hold
            return out
        if not _win32_allowed(session):
            return out
        box = _watch_box(session)
        hwnd = _hwnd_for(session, page, logger, box)
        if hwnd is None:
            _log(logger, "debug", SINK_NO_HWND_LOG, label)
            return out
        out["hwnd"] = int(hwnd)
        state = _win32_state(hwnd)
        # ---------- ① 先沉底（不影响位置/大小/激活） ----------
        sink_to_bottom(hwnd, logger)
        # ---------- ② 需要时再"不激活最小化" ----------
        if state != "minimized":
            minimize_no_activate(hwnd, logger)
        # ---------- ③ 复核 ----------
        state2 = _win32_state(hwnd)
        fg = _win32_foreground_hwnd()
        # ★ v1.0.31：已经 minimized 了、但**前台还是它** → 把前台交还给别的窗口
        #   （真机实测：SW_SHOWMINNOACTIVE 不会激活别人 → GetForegroundWindow 一直是我们）
        if state2 == "minimized" and fg is not None and int(fg) == int(hwnd):
            handoff_foreground(hwnd, logger)
            fg = _win32_foreground_hwnd()
        out["state"] = state2
        out["foreground"] = fg
        if state2 == "minimized" and (fg is None or int(fg) != int(hwnd)):
            out["ok"] = True
            _VIS["ensure_ok"] = int(_VIS.get("ensure_ok") or 0) + 1
            _log(logger, "debug", SINK_OK_LOG, label, hwnd)
            return out
        # ---------- ④ 重试 1 次 ----------
        out["retried"] = True
        _VIS["ensure_retry"] = int(_VIS.get("ensure_retry") or 0) + 1
        _log(logger, "info", STILL_FOREGROUND_LOG)
        sink_to_bottom(hwnd, logger)
        minimize_no_activate(hwnd, logger)
        handoff_foreground(hwnd, logger)
        state3 = _win32_state(hwnd)
        fg3 = _win32_foreground_hwnd()
        out["state"], out["foreground"] = state3, fg3
        if state3 == "minimized" and (fg3 is None or int(fg3) != int(hwnd)):
            out["ok"] = True
            _VIS["ensure_ok"] = int(_VIS.get("ensure_ok") or 0) + 1
            _log(logger, "debug", SINK_OK_LOG, label, hwnd)
            return out
        # ---------- ⑤ 还不行：只记警告，**绝不抛异常** ----------
        _VIS["ensure_fail"] = int(_VIS.get("ensure_fail") or 0) + 1
        _log(logger, "warning", SINK_VERIFY_FAIL_LOG, label, hwnd,
             state3 or "取不到", fg3)
        return out
    except Exception as exc:  # noqa: BLE001 —— 兜底动作**绝不允许**把任务搞崩
        _log(logger, "debug", "沉底/不激活最小化出异常（忽略）：%s", exc)
        return out


def after_activation(session, reason: str = "", cfg=None, logger=None, page=None) -> dict:
    """**统一钩子**：任何"可能让窗口冒出来"的操作之后都调它（= 沉底 + 不激活最小化）。

    做法是保守的：**不逐处硬编码**，而是挂在 `enforce_minimized()` 的最后一步，
    这样"新开标签 / 关标签 / 切目标 / 进主页 / 作品 / 推荐页浏览 / recovery 重开"
    这些已经在调复核的地方，全都自动带上了沉底。
    """
    return ensure_bottom_minimized(session, reason=reason or "操作后", cfg=cfg,
                                   logger=logger, page=page)


# ==========================================================
#  ★ v1.0.31（本轮·C）：**把前台"交还"给别的窗口** + **80ms 快速守卫**
# ==========================================================
# 真机数据（第 1 次验收跑，必须解决的两件事）：
#   ① 窗口被**还原成 normal** 的时段：`8.4~13.2s` 共 6 次，单次最长 **750ms** ——
#      原因不是我们（我们只调 sink / minimize），是 **Chrome 自己在页面加载/导航后
#      把窗口还原了**（日志 `窗口 6816568 从 minimized 变 normal（我们自己/登录期间）`）。
#      这段时间里我们的"导航后沉底"只发生在 goto 返回那一刻 → 之后没人再管它。
#   ② **最小化的窗口仍然可以是"前台窗口"**（Windows 行为：`SW_SHOWMINNOACTIVE`
#      不激活别人 → `GetForegroundWindow()` 一直返回我们的 hwnd）。
#      实测：204 次里 127 次"前台是我们的窗口"里有 37 次窗口其实是 **minimized** ——
#      用户看不见它，但判据（`GetForegroundWindow()==hwnd`）依然成立。
#
# 对策（都不"显示窗口"，只做"更彻底地不显示"）：
#   ① `handoff_foreground(hwnd)`：最小化之后如果前台仍是我们的窗口 →
#      `SetForegroundWindow(你原来在用的那个窗口)`（启动前记下来的），
#      记不到就把前台交给桌面（`GetShellWindow()`）。实测这两条 Win32 都会返回 1。
#   ② `start_quick_guard()`：**80ms** 一轮的轻量守卫（纯 Win32、零 Playwright 调用）——
#      发现我们那个窗口被还原/在前台就立刻沉底 + 不激活最小化 + 交还前台。
#      为什么不并进 1.5 秒的看门狗：真机上 1.5 秒的轮询会漏掉 200~750ms 的"闪一下"。
FG_QUICK_GUARD_INTERVAL = 0.08
FG_HANDOFF_LOG = "前台已交还（我们那个窗口在前台 → 交给 hwnd=%s；我们那个 hwnd=%s）"
FG_HANDOFF_FAIL_LOG = "交还前台失败（忽略）：目标 hwnd=%s，我们 hwnd=%s"
FG_QUICK_LOG = "快速守卫：窗口被还原 → 立刻沉底 + 不激活最小化（hwnd=%s，第 %d 次）"
FG_NOT_USER_LOG = ("窗口被还原/在前台，但**没看到你点任务栏**（最近键鼠=%s，光标在任务栏上=%s）"
                   "→ 判为 Chrome 自身行为，不叫出来（hwnd=%s）")
#: "你点了任务栏"的宽限秒数（快速守卫 80ms 一轮，看门狗 1.5 秒一轮 → 用它传这个事实）
TASKBAR_CLICK_GRACE = 4.0
#: "最近有键鼠输入"才可能是你点的（秒）
USER_CLICK_RECENT_SECONDS = 2.0
#: 前台"交还"的记忆：`hwnd` = 最近一次**不是我们**的前台窗口（启动前记一次你正在用的程序）
_FG_MEMORY: dict = {"hwnd": 0, "at": 0.0, "ours": set(),
                    "taskbar_click_at": 0.0, "taskbar_hwnd": 0, "handoff_try": 0.0}


def note_foreground(hwnd=None) -> int:
    """记下"你原来在用的那个窗口"（启动浏览器**之前**调）——交还前台时用它。"""
    try:
        h = int(hwnd or 0) or int(_win32_foreground() or 0)
    except Exception:  # noqa: BLE001
        h = 0
    if h:
        _FG_MEMORY["hwnd"] = h
        try:
            _FG_MEMORY["at"] = _manual_now()
        except Exception:  # noqa: BLE001
            _FG_MEMORY["at"] = 0.0
    return h


def _win32_is_window(hwnd) -> bool:
    """这个 hwnd 还在不在（纯 Win32；拿不到 user32 就当不在）。"""
    if not hwnd:
        return False
    u = _win32_user32()
    if u is None:
        return False
    try:
        return bool(u.IsWindow(int(hwnd)))
    except Exception:  # noqa: BLE001
        return False


# ==========================================================
#  ★ v1.0.31（本轮·C）：**区分"你点了任务栏" vs "Chrome 自己还原窗口"**
# ==========================================================
# 为什么必须区分：真机上 Chrome 在页面加载后会把窗口还原 200~750ms（不是我们干的）。
# 如果看门狗只看"窗口变 normal + 最近有键鼠输入"，那么**你在别的程序里打字时**
# 这一下就会被当成"你点了任务栏" → 挪到屏幕内 + 置前 + 30 分钟不收纳 =
# 用户说的"它弹出来影响我工作"。所以再加一条**只读**判据：
#   **鼠标光标必须在任务栏上**（`SPI_GETWORKAREA` 得到"去掉任务栏的工作区"，
#    光标在工作区之外 = 在任务栏上，上下左右任何一边都支持）。
# 你点任务栏 → 光标一定在任务栏上（真·手动）；Chrome 自己还原 → 光标在你正在用的地方。
def cursor_position():
    """当前的鼠标坐标 `(x, y)`；取不到返回 None（只读、绝不抛异常）。"""
    u = _win32_user32()
    if u is None:
        return None
    try:
        import ctypes

        class _POINT(ctypes.Structure):
            _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

        pt = _POINT()
        if not u.GetCursorPos(ctypes.byref(pt)):
            return None
        return (int(pt.x), int(pt.y))
    except Exception:  # noqa: BLE001
        return None


def cursor_over_taskbar():
    """鼠标是不是在**任务栏**上？True / False / None（判断不了）。

    判据（只读）：
      ① `SystemParametersInfoW(SPI_GETWORKAREA)` 的工作区（= 去掉任务栏后的桌面）；
         光标在工作区**之外** → 在任务栏上（任务栏在上下左右任何一边都成立）；
      ② 工作区刚好等于全屏（任务栏自动隐藏）→ 退回"四条边 64px 内"的启发式。
    """
    pos = cursor_position()
    if pos is None:
        return None
    x, y = pos
    u = _win32_user32()
    rect = None
    if u is not None:
        try:
            import ctypes

            class _RECT(ctypes.Structure):
                _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                            ("right", ctypes.c_long), ("bottom", ctypes.c_long)]

            r = _RECT()
            if u.SystemParametersInfoW(0x0030, 0, ctypes.byref(r), 0):   # SPI_GETWORKAREA
                rect = (int(r.left), int(r.top), int(r.right), int(r.bottom))
        except Exception:  # noqa: BLE001
            rect = None
    if rect and rect[2] > rect[0] and rect[3] > rect[1]:
        inside = (rect[0] <= x < rect[2]) and (rect[1] <= y < rect[3])
        if not inside:
            return True
        sw, sh = _screen_size()
        if abs((rect[2] - rect[0]) - sw) > 8 or abs((rect[3] - rect[1]) - sh) > 8:
            # 工作区比全屏小 → 任务栏是"固定显示"的 → 光标在工作区内就一定不在任务栏上
            return False
    try:
        sw, sh = _screen_size()
        edge = 64
        return bool(y >= sh - edge or y <= edge or x <= edge or x >= sw - edge)
    except Exception:  # noqa: BLE001
        return None


def _user_click_evidence(hwnd=0) -> bool:
    """这次"窗口变 normal"能不能算**你点的任务栏**？（v1.0.31 统一判据）

      ① 快速守卫在 80ms 轮询里已经记下"这是一次任务栏点击"（`taskbar_click_at`）→ 算；
      ② 否则必须 **最近 2 秒有键鼠输入** 且 **光标在任务栏上**（或判断不了）。
    返回 False = 判为"Chrome 自己还原"，**绝不叫出窗口**。
    """
    try:
        now = _manual_now()
        at = float(_FG_MEMORY.get("taskbar_click_at") or 0.0)
        h = int(_FG_MEMORY.get("taskbar_hwnd") or 0)
        if at > 0 and (now - at) <= TASKBAR_CLICK_GRACE and (not hwnd or h == int(hwnd)):
            return True
    except Exception:  # noqa: BLE001
        pass
    try:
        recent = _recent_user_input(USER_CLICK_RECENT_SECONDS)
    except Exception:  # noqa: BLE001
        recent = None
    try:
        over = cursor_over_taskbar()
    except Exception:  # noqa: BLE001
        over = None
    return bool(recent is True and over is not False)


def handoff_foreground(hwnd, logger=None) -> bool:
    """★ v1.0.31：把前台从**我们那个窗口**交还给别的窗口（**绝不激活我们的窗口**）。

    只在 `GetForegroundWindow() == hwnd`（我们那个窗口在前台）时才动手，目标按优先级：
      ① `_FG_MEMORY["hwnd"]`（启动前你正在用的那个程序）；
      ② **任务栏**（`FindWindow("Shell_TrayWnd")`）—— 实测从后台进程 `SetForegroundWindow`
         **会返回 1**（唯一稳定可用的"别的窗口"）；
      ③ 桌面（`GetShellWindow()`）。
    交完之后复核 `GetForegroundWindow() != hwnd` 才算成功。
    为什么要做：真机实测"窗口已经 minimized 了，`GetForegroundWindow()` 还是它"——
      用户看不见，但判据会一直把它当"前台"。交还之后判据自然成立。
    任何失败只记日志、**绝不抛异常**。
    """
    u = _win32_user32()
    if u is None or hwnd is None:
        return False
    try:
        # ★ v1.0.31：节流 —— 80ms 一轮，失败时别每轮都去敲 SetForegroundWindow（0.5 秒最多一次）
        try:
            now = _manual_now()
            if now - float(_FG_MEMORY.get("handoff_try") or 0.0) < 0.5:
                return False
            _FG_MEMORY["handoff_try"] = now
        except Exception:  # noqa: BLE001
            pass
        fg = _win32_foreground_hwnd()
        if fg is None or int(fg) != int(hwnd):
            return True                       # 前台已经不是我们 → 不用动
        candidates: list = []
        try:
            mem = int(_FG_MEMORY.get("hwnd") or 0)
            if mem and mem != int(hwnd) and _win32_is_window(mem):
                candidates.append(mem)
        except Exception:  # noqa: BLE001
            pass
        try:
            tray = int(u.FindWindowW("Shell_TrayWnd", None) or 0)
            if tray and tray != int(hwnd):
                candidates.append(tray)
        except Exception:  # noqa: BLE001
            pass
        try:
            shell = int(getattr(u, "GetShellWindow", lambda: 0)() or 0)
            if shell and shell != int(hwnd):
                candidates.append(shell)
        except Exception:  # noqa: BLE001
            pass
        for target in candidates:
            try:
                u.SetForegroundWindow(int(target))
            except Exception as exc:  # noqa: BLE001
                _log(logger, "debug", FG_HANDOFF_FAIL_LOG + "（%s）", target, hwnd, exc)
                continue
            now_fg = _win32_foreground_hwnd()
            if now_fg is None or int(now_fg) != int(hwnd):
                _VIS["handoff"] = int(_VIS.get("handoff") or 0) + 1
                _log(logger, "debug", FG_HANDOFF_LOG, target, hwnd)
                return True
        _log(logger, "debug", FG_HANDOFF_FAIL_LOG, candidates[:1], hwnd)
        return False
    except Exception as exc:  # noqa: BLE001
        _log(logger, "debug", "交还前台出错（忽略）：%s", exc)
        return False


def _guard_sessions() -> list:
    """快速守卫要盯的会话（= 看门狗登记过的那些）。"""
    out = []
    try:
        for rec in _watch_registry():
            sess = rec.get("session")
            if sess is not None:
                out.append((sess, rec))
    except Exception:  # noqa: BLE001
        return []
    return out


def quick_guard_tick(cfg=None, logger=None, sessions=None) -> int:
    """快速守卫的**一次**轮询（单测直接调它）。返回"这次被按回去几个窗口"。

    每一步都是纯 Win32（零 Playwright 调用 → 与线程无关，不会碰 CDP）：
      ① login 扫码 / 验证码可见窗口期 / 手动优先期间 → 什么都不做（窗口本来就该可见）；
      ② 记下"最近一次不是我们的前台窗口"（供交还前台用）；
      ③ 我们那个窗口**在前台** → 交还前台（`handoff_foreground`）；
      ④ 我们那个窗口**不是 minimized**：
         · 判据 `_user_click_evidence()` 说是"你点了任务栏" → **不按回去**，反而
           立刻 `_pull_window_onscreen()` 叫到屏幕内 + 置前（80ms 响应，比 1.5 秒的看门狗快）；
         · 否则（Chrome 自己还原的）→ 沉底 + 不激活最小化（+ 交还前台）。
    """
    lg = logger or _FOREVER.get("logger")
    cfg2 = cfg if cfg is not None else _FOREVER.get("cfg")
    pairs = list(sessions) if sessions is not None else _guard_sessions()
    done = 0
    if not pairs:
        return 0
    try:
        if _visible_hold_reason(cfg2):
            return 0
    except Exception:  # noqa: BLE001
        pass
    fg = None
    try:
        fg = _win32_foreground_hwnd()
    except Exception:  # noqa: BLE001
        fg = None
    for item in pairs:
        try:
            sess, rec = item
        except Exception:  # noqa: BLE001
            continue
        hwnd = None
        try:
            hwnd = (rec or {}).get("hwnd")
        except Exception:  # noqa: BLE001
            hwnd = None
        if hwnd is None:
            continue
        hwnd = int(hwnd)
        try:
            if fg and int(fg) != hwnd and _win32_is_window(fg):
                _FG_MEMORY["hwnd"] = int(fg)      # 记住"不是我们的"那个前台窗口
                _FG_MEMORY["at"] = _manual_now()
        except Exception:  # noqa: BLE001
            pass
        try:
            state = _win32_state(hwnd)
            if state and state != "minimized":
                # ★ v1.0.31：**先判断"是不是你点的任务栏"** ——
                #   你刚点任务栏（最近 2 秒有键鼠输入 + 光标在任务栏上）→ 不动它，
                #   并把这个事实记下来（80ms 的守卫比 1.5 秒的看门狗更早看到），
                #   由看门狗在 TASKBAR_CLICK_GRACE 内把它挪到屏幕内并进 30 分钟手动优先。
                #   否则（Chrome 自己还原的）→ **立刻按回去**（这是本轮最关键的一条）。
                if _user_click_evidence(hwnd):
                    _FG_MEMORY["taskbar_click_at"] = _manual_now()
                    _FG_MEMORY["taskbar_hwnd"] = int(hwnd)
                    _log(lg, "debug", "快速守卫：看到你点了任务栏（hwnd=%s）→ 不按回去，立刻叫出来",
                         hwnd)
                    # ★ v1.0.31：**80ms 内**就把它挪到屏幕内 + 置前（不用等 1.5 秒的看门狗）——
                    #   你点任务栏的体验从"1~2 秒"变成"0.1~0.2 秒"；纯 Win32（不碰 Playwright）。
                    try:
                        win = {"hwnd": hwnd, "state": state,
                               "rect": _win32_rect(hwnd) or (0, 0, 0, 0),
                               "pid": (rec or {}).get("pid"),
                               "title": str((rec or {}).get("title") or "")}
                        _pull_window_onscreen(win, cfg2, lg, source="任务栏点击",
                                              log_click=True)
                    except Exception as exc:  # noqa: BLE001
                        _log(lg, "debug", "快速守卫叫出窗口失败（忽略）：%s", exc)
                    continue
                sink_to_bottom(hwnd, lg)
                minimize_no_activate(hwnd, lg)
                try:
                    _FOREVER["quiet"][hwnd] = _manual_now() + SELF_QUIET_SECONDS
                except Exception:  # noqa: BLE001
                    pass
                _VIS["quick_guard"] = int(_VIS.get("quick_guard") or 0) + 1
                _log(lg, "info", FG_QUICK_LOG, hwnd, int(_VIS.get("quick_guard") or 0))
                done += 1
            handoff_foreground(hwnd, lg)
        except Exception as exc:  # noqa: BLE001
            _log(lg, "debug", "快速守卫处理 hwnd=%s 出错（忽略）：%s", hwnd, exc)
    try:
        _FG_QUICK_GUARD["ticks"] = int(_FG_QUICK_GUARD.get("ticks") or 0) + 1
        _FG_QUICK_GUARD["fixed"] = int(_FG_QUICK_GUARD.get("fixed") or 0) + done
    except Exception:  # noqa: BLE001
        pass
    return done


_FG_QUICK_GUARD: dict = {"thread": None, "stop": None, "ticks": 0, "fixed": 0, "errors": 0}


def _quick_guard_loop() -> None:
    ev = _FG_QUICK_GUARD.get("stop")
    while True:
        try:
            if ev is not None and ev.is_set():
                return
        except Exception:  # noqa: BLE001
            return
        try:
            quick_guard_tick()
        except Exception as exc:  # noqa: BLE001
            _FG_QUICK_GUARD["errors"] = int(_FG_QUICK_GUARD.get("errors") or 0) + 1
            try:
                _log(_FOREVER.get("logger"), "debug", "快速守卫出错（忽略）：%s", exc)
            except Exception:  # noqa: BLE001
                pass
        try:
            if ev is not None:
                ev.wait(FG_QUICK_GUARD_INTERVAL)
            else:
                time.sleep(FG_QUICK_GUARD_INTERVAL)
        except Exception:  # noqa: BLE001
            return


def start_quick_guard(cfg=None, logger=None, force: bool = False) -> bool:
    """★ v1.0.31：起**80ms 快速守卫**（幂等；没有窗口时几乎零开销）。"""
    th = _FG_QUICK_GUARD.get("thread")
    try:
        if not force and th is not None and th.is_alive():
            return True
    except Exception:  # noqa: BLE001
        pass
    try:
        if cfg is not None:
            _FOREVER["cfg"] = cfg
        if logger is not None:
            _FOREVER["logger"] = logger
    except Exception:  # noqa: BLE001
        pass
    try:
        ev = threading.Event()
        _FG_QUICK_GUARD["stop"] = ev
        th = threading.Thread(target=_quick_guard_loop, name="dsh-fg-guard", daemon=True)
        _FG_QUICK_GUARD["thread"] = th
        th.start()
        _log(logger, "debug", "快速守卫已启动：每 %.0f ms 检查一次（只做 Win32，绝不发 Playwright 调用）",
             FG_QUICK_GUARD_INTERVAL * 1000)
        return True
    except Exception as exc:  # noqa: BLE001
        _log(logger, "debug", "快速守卫启动失败（忽略）：%s", exc)
        return False


def stop_quick_guard(logger=None) -> bool:
    """停掉快速守卫（程序退出/单测用；幂等、绝不抛异常）。"""
    try:
        ev = _FG_QUICK_GUARD.get("stop")
        if ev is not None:
            ev.set()
    except Exception:  # noqa: BLE001
        pass
    _FG_QUICK_GUARD["thread"] = None
    _FG_QUICK_GUARD["stop"] = None
    _log(logger, "debug", "快速守卫已停止")
    return True


def quick_guard_info() -> dict:
    """快速守卫状态快照（日志/报告/单测用）。"""
    th = _FG_QUICK_GUARD.get("thread")
    try:
        alive = bool(th is not None and th.is_alive())
    except Exception:  # noqa: BLE001
        alive = False
    return {"alive": alive,
            "interval": FG_QUICK_GUARD_INTERVAL,
            "ticks": int(_FG_QUICK_GUARD.get("ticks") or 0),
            "fixed": int(_FG_QUICK_GUARD.get("fixed") or 0),
            "errors": int(_FG_QUICK_GUARD.get("errors") or 0),
            "foreground_memory": int(_FG_MEMORY.get("hwnd") or 0)}


def reset_quick_guard() -> None:
    """清掉快速守卫统计（单测用；不停线程）。"""
    _FG_QUICK_GUARD.update({"ticks": 0, "fixed": 0, "errors": 0})


# ==========================================================
#  ★ v1.0.31（本轮·A+B）：**单标签导航** + 每次导航后沉底
# ==========================================================
# 上一轮真机没过的现场（必须解决）：
#   204 次采样里 **127 次前台是我们的窗口**、**163 次在屏幕可见区**。
# 父代理定位到的根因①：**后台新标签这条路在 Chrome 上走不通** ——
#   `Target.createTarget(background=true)` 建出来的 target **不会出现在 `context.pages`**
#   （日志 `CDP 建出了标签页但 Playwright 没在 3.0 秒内交给我们` / `window_last_mode=no-background-target`），
#   于是退回前台 `context.new_page()`（或复用标签）→ 前台被抢。
# 根因②：`minimize_no_activate` 用零初始化 `WINDOWPLACEMENT` → 还原后变 516x151 小窗（上一轮已修）。
#
# 本轮换思路（**彻底消除**）：自动化流程**不再开新标签** ——
#   · 所有自动化路径（`browser.new_page()` / `tabswitch.begin_switch` / `feed._reopen_page` /
#     `video` 里的新页 / `runner._open_profile_tab`）统一改成**在当前工作标签里导航**；
#   · 唯一例外：窗口里**一个标签都没有**时建 1 个（启动阶段 / 全被关掉）；
#   · **每次**导航（`goto` / 切目标 / 关弹层之后）都 **先沉底、再导航、导航后再沉底+不激活最小化**。
#
# 用户点名的两条逐字日志（本模块是唯一出口）：
#   · `单标签导航：在当前标签打开 <url>（不新建标签）`
#   · `切目标：同一标签导航到 <新目标>（不新建标签）`
NAV_SUPPRESS_SECONDS = 3.0
NAV_LOG = "单标签导航：在当前标签打开 %s（不新建标签）"
NAV_QUICK_LOG = "导航后已沉底 + 不激活最小化（%s，hwnd=%s）"
NAV_SKIP_SHOW_LOG = "导航后不收纳（%s：窗口现在应该可见，%s）"


def _nav_cached_hwnd(session, page=None, logger=None):
    """拿**这个会话已认领的** hwnd（优先看门狗记录里的；没有再走一次 `_hwnd_for`）。

    为什么要"优先缓存"：`framenavigated` 事件回调里**不能**再发 Playwright/CDP 调用
    （重入会报 greenlet 错），所以事件钩子那条路只用缓存里的 hwnd（纯 Win32，安全）。
    """
    hwnd = None
    try:
        box = _watch_box(session)
        if isinstance(box, dict):
            hwnd = box.get("hwnd")
    except Exception:  # noqa: BLE001
        hwnd = None
    if hwnd is None:
        try:
            if _win32_allowed(session):
                hwnd = _hwnd_for(session, page, logger)
        except Exception:  # noqa: BLE001
            hwnd = None
    return hwnd


def _visible_hold_reason(cfg=None):
    """现在是不是"窗口本来就该可见"的窗口期（login 扫码 / 验证码 / 手动优先）→ 返回理由。

    ★ 为什么必须有这道闸：这几个期间**绝不主动收纳**（扫码看不见就登不了；
      验证码看不见你就没法输入；你点出来的窗口 30 分钟内不许被按回去）——
      导航后的自动沉底/最小化、80ms 快速守卫都必须让路。
    返回 "" = 没有 hold（可以正常收纳）。
    """
    try:
        if login_visible_active(cfg):
            return "login 可见模式（扫码中）"
    except Exception:  # noqa: BLE001
        pass
    try:
        if captcha_hold_active():
            return "验证码可见窗口期（等你手动过验证）"
    except Exception:  # noqa: BLE001
        pass
    try:
        if manual_override_active(cfg):
            return "手动优先（你刚把窗口点出来）"
    except Exception:  # noqa: BLE001
        pass
    return ""


#: ★ v1.0.31：**验证码可见窗口期** —— 一旦为验证码把窗口恢复出来，接下来这么久
#: **绝不自动收纳**（80ms 快速守卫 / 导航后沉底 / 复核都要让路），否则你根本没法输入验证码。
#: 解除：验证码过了/超时（`tabswitch.clear_captcha_page` → `focus.clear_captcha_hold`）或到期。
CAPTCHA_VISIBLE_SECONDS = 300.0
_CAPTCHA_HOLD: dict = {"until": 0.0, "since": 0.0}


def note_captcha_visible(seconds: float | None = None, logger=None) -> float:
    """★ v1.0.31：进入"验证码可见窗口期"（默认 300 秒）。返回截止时刻。"""
    secs = CAPTCHA_VISIBLE_SECONDS if seconds is None else max(0.0, float(seconds))
    now = _manual_now()
    _CAPTCHA_HOLD["since"] = now
    _CAPTCHA_HOLD["until"] = now + secs
    _log(logger, "info", "验证码可见窗口期：接下来 %d 秒**不自动收纳**（请你手动完成验证）",
         int(secs))
    return _CAPTCHA_HOLD["until"]


def clear_captcha_hold(logger=None) -> bool:
    """★ v1.0.31：结束"验证码可见窗口期"（验证码过了 / 超时之后调）。"""
    was = float(_CAPTCHA_HOLD.get("until") or 0.0) > _manual_now()
    _CAPTCHA_HOLD["until"] = 0.0
    _CAPTCHA_HOLD["since"] = 0.0
    if was:
        _log(logger, "info", "验证码可见窗口期结束 → 恢复后台模式（该按回去就按回去）")
    return was


def captcha_hold_active() -> bool:
    """现在是不是在"验证码可见窗口期"里。"""
    try:
        return float(_CAPTCHA_HOLD.get("until") or 0.0) > _manual_now()
    except Exception:  # noqa: BLE001
        return False


def before_navigation(session, reason: str = "导航", page=None, logger=None) -> bool:
    """★ v1.0.31：**导航前**先把这个窗口沉到最底层 + 短时效抑制"手动激活检测"。

    为什么"导航前也要做"（比上一轮更保守）：真机上 Chrome 偶发在导航开始的那一瞬
    把窗口翻成 normal；先沉底能保证即使它翻起来也**压在所有窗口最背后**，
    而 `suppress_detect` 保证这一瞬不被看门狗误判成"你点了任务栏"（否则会被置前）。
    返回 True = 真的沉了底。失败只记日志、**绝不抛异常**。
    """
    try:
        suppress_detect(True, seconds=NAV_SUPPRESS_SECONDS)
    except Exception:  # noqa: BLE001
        pass
    try:
        if _visible_hold_reason(getattr(session, "cfg", None)):
            return False
        if not _win32_allowed(session):
            return False
        hwnd = _nav_cached_hwnd(session, page, logger)
        if hwnd is None:
            return False
        return bool(sink_to_bottom(hwnd, logger))
    except Exception as exc:  # noqa: BLE001
        _log(logger, "debug", "导航前沉底失败（忽略：%s）：%s", str(reason or "导航"), exc)
        return False


def quick_after_navigation(session, reason: str = "导航后", logger=None) -> bool:
    """★ v1.0.31：**导航后立刻**沉底 + 不激活最小化（**纯 Win32**，不发任何 Playwright 调用）。

    谁在调它：`browser._install_nav_guard()` 挂的 `framenavigated` 事件 ——
    这样**所有**导航（`page.goto` / `reload` / 点链接 / 切目标）都会自动带上这一步，
    **不用逐处硬编码**（任务书 B 的要求）。

    为什么必须纯 Win32：事件回调是在 Playwright 自己的同步派发里跑的，
    这时再发 CDP 会重入（`greenlet.error`）。所以这里只用**已认领的 hwnd** + Win32。
    """
    label = str(reason or "导航后")
    try:
        if _visible_hold_reason(getattr(session, "cfg", None)):
            _log(logger, "debug", NAV_SKIP_SHOW_LOG, label, "login/手动优先期间")
            return False
        if not _win32_allowed(session):
            return False
        box = _watch_box(session)
        hwnd = box.get("hwnd") if isinstance(box, dict) else None
        if hwnd is None:
            return False
        state = _win32_state(hwnd)
        sink_to_bottom(hwnd, logger)
        if state != "minimized":
            minimize_no_activate(hwnd, logger)
        # ★ v1.0.31：最小化之后如果前台还是我们 → 交还给别的窗口（判据 ① 才能恒成立）
        handoff_foreground(hwnd, logger)
        _VIS["nav_quick"] = int(_VIS.get("nav_quick") or 0) + 1
        _log(logger, "debug", NAV_QUICK_LOG, label, hwnd)
        return True
    except Exception as exc:  # noqa: BLE001
        _log(logger, "debug", "导航后沉底失败（忽略）：%s", exc)
        return False


def after_navigation(session, reason: str = "导航后", cfg=None, logger=None,
                     page=None) -> dict:
    """★ v1.0.31：**每次导航/切目标/关弹层之后**调它（= `ensure_bottom_minimized`）。

    与 `quick_after_navigation` 的分工：
      · `quick_*` 挂在 `framenavigated` 事件上（纯 Win32、立刻生效、覆盖所有导航）；
      · `after_navigation` 由 `browser.navigate()` 在 `goto` 返回后调用 ——
        走完整的 `ensure_bottom_minimized`（读状态 → 沉底 → 不激活最小化 → 复核 → 重试 1 次）。
    永远不抛异常（返回 dict，ok=False 也只记日志）。
    """
    label = f"导航后（{str(reason or '导航')}）"
    try:
        if _visible_hold_reason(cfg):
            _log(logger, "debug", NAV_SKIP_SHOW_LOG, label, "login/手动优先期间")
            return {"ok": False, "reason": label, "skipped": True}
    except Exception:  # noqa: BLE001
        pass
    return ensure_bottom_minimized(session, reason=label, cfg=cfg, logger=logger, page=page)


def navigate_same_tab(page, url: str, logger=None, *, reason: str = "导航",
                      wait_until: str = "domcontentloaded", timeout: float | None = None,
                      session=None, log_info: bool = True) -> bool:
    """★ v1.0.31（A 的核心）：**在"当前工作标签"里导航** —— 绝不新建标签。

    这是全项目自动化导航的**唯一出口**（`browser.navigate()` 内部就是调它）：
      ① 导航前：`before_navigation()`（沉底 + 抑制检测）；
      ② `page.goto(url, wait_until=..., timeout=...)`（**同一个标签**，不 createTarget、
         不 `context.new_page()`）；
      ③ 导航后：`after_navigation()`（沉底 + 不激活最小化 + 复核 + 重试 1 次）。
    日志逐字：`单标签导航：在当前标签打开 <url>（不新建标签）`。
    任何失败只记日志、返回 False（**绝不抛异常**）。
    """
    if page is None:
        return False
    target = str(url or "")
    sess = session
    if sess is None:
        try:
            sess = session_of_page(page, getattr(page, "context", None))
        except Exception:  # noqa: BLE001
            sess = None
    try:
        before_navigation(sess, reason=reason, page=page, logger=logger)
    except Exception:  # noqa: BLE001
        pass
    ok = False
    try:
        kwargs = {"wait_until": wait_until}
        if timeout is not None:
            kwargs["timeout"] = float(timeout)
        page.goto(target, **kwargs)
        ok = True
    except Exception as exc:  # noqa: BLE001
        _log(logger, "debug", "单标签导航失败（%s）：%s", target[:110], exc)
    finally:
        try:
            after_navigation(sess, reason=reason, cfg=getattr(sess, "cfg", None),
                             logger=logger, page=page)
        except Exception:  # noqa: BLE001
            pass
    if ok and log_info:
        _log(logger, "info", NAV_LOG, target)
    return ok


def bring_window_front(session=None, page=None, logger=None, where: str = "",
                       hwnd=None) -> bool:
    """★ v1.0.16：**把窗口抬到最前**（唯一允许的例外，reason="manual"）。

    用户口径：「我点击窗口能够给我弹出的」—— 光挪到屏幕内不够，还得在最前面。

    实现（两条都试，任一成功即算成功）：
      · CDP `Page.bringToFront`（走 `ctx.new_cdp_session(page)`，**不是**
        `page.bring_to_front()` —— 那个的白名单仍然只有验证码）；
      · Win32 `SetForegroundWindow`（线程无关，看门狗线程里也能用）。

    ★ v1.0.17：`reason`（= 关键字参数 `where`）必须在 `FOREGROUND_WHITELIST`
      （manual / login / captcha）里，否则直接 `AssertionError` ——
      登录路径（用户原话：「窗口打不开我连登录账号都不可以」）与验证码并列。

    失败只记日志、返回 False，绝不抛异常。

    ★ v1.0.30：断言换成**统一闸门 `may_show(reason)`**（白名单 = captcha / login /
      manual / hotkey）。没放行时**既不 CDP bringToFront、也不 SetForegroundWindow**
      （各 0 次），改成"沉底 + 不激活最小化"并返回 False。
    """
    reason = str(where or "manual")
    if not may_show(reason, logger):
        try:
            if hwnd is not None:
                sink_to_bottom(hwnd, logger)
                minimize_no_activate(hwnd, logger)
            elif session is not None:
                ensure_bottom_minimized(session, reason=reason, logger=logger, page=page)
        except Exception:  # noqa: BLE001
            pass
        return False
    ok = False
    if session is not None and (page is not None or getattr(session, "page", None) is not None):
        page = page if page is not None else getattr(session, "page", None)
        cdp = _new_cdp(session, page, logger)
        if cdp is not None:
            try:
                cdp.send("Page.bringToFront", {})
                ok = True
            except Exception as exc:  # noqa: BLE001
                _log(logger, "debug", "CDP Page.bringToFront 失败（忽略）：%s", exc)
            finally:
                _safe_detach(cdp)
    if hwnd is None:
        hwnd = _win32_find_hwnd(window_info(session, page, logger) if session is not None else {},
                                logger,
                                title=(str((_watch_box(session) or {}).get("title") or "") or None),
                                rec=_watch_box(session) if session is not None else None)
    u = _win32_user32()
    if hwnd is not None and u is not None:
        try:
            u.SetForegroundWindow(int(hwnd))
            try:
                _VIS["set_foreground"] = int(_VIS.get("set_foreground") or 0) + 1
            except Exception:  # noqa: BLE001
                pass
            ok = True
        except Exception as exc:  # noqa: BLE001
            _log(logger, "debug", "Win32 SetForegroundWindow 失败（忽略）：%s", exc)
    if ok:
        _log(logger, "info", MANUAL_BRING_FRONT_TEXT, reason)
    return ok


def raise_window_for_page(page, reason: str = "captcha", logger=None) -> bool:
    """把**这个页面所在的那个窗口**恢复 + 置前 + 闪任务栏（验证码提醒用）。

    ★ v1.0.30：`video.force_attention()` 以前自己用 ctypes 调 `ShowWindow(SW_RESTORE)` +
      `SetForegroundWindow`（全项目唯一一处漏网的"让窗口可见"），现在收口到这里：
      **先过 `may_show(reason)`**，再只动**本项目的那个窗口**（按 profile 精确认，
      不再按标题去闪别人家的 Chrome 窗口）。
    """
    if not may_show(reason, logger):
        return False
    hwnd = None
    try:
        session = session_of_page(page)
        if session is not None:
            p = getattr(session, "page", None)
            if _win32_allowed(session):
                hwnd = _hwnd_for(session, p, logger)
            else:
                hwnd = (_watch_box(session) or {}).get("hwnd")
    except Exception:  # noqa: BLE001
        hwnd = None
    if hwnd is None:
        try:
            wins = project_windows(logger)
            if wins:
                hwnd = wins[0].get("hwnd")
        except Exception:  # noqa: BLE001
            hwnd = None
    if hwnd is None:
        _log(logger, "debug", "验证码：认领不到本项目窗口句柄 → 只靠 CDP 提醒（不猜窗口）")
        return False
    ok = False
    try:
        if _win32_show(hwnd, SW_RESTORE, logger, reason=reason):
            ok = True
    except Exception as exc:  # noqa: BLE001
        _log(logger, "debug", "恢复窗口失败（忽略）：%s", exc)
    u = _win32_user32()
    if u is not None:
        try:
            u.SetForegroundWindow(int(hwnd))
            try:
                _VIS["set_foreground"] = int(_VIS.get("set_foreground") or 0) + 1
            except Exception:  # noqa: BLE001
                pass
            ok = True
        except Exception:  # noqa: BLE001
            pass
        try:
            u.FlashWindow(int(hwnd), True)      # 闪任务栏（不抢焦点，Windows 自己控制）
        except Exception:  # noqa: BLE001
            pass
    if ok:
        # ★ v1.0.31：验证码要把窗口留给你输入 → 进入"验证码可见窗口期"（默认 300 秒）
        if str(reason or "captcha") == "captcha":
            try:
                note_captcha_visible(logger=logger)
            except Exception:  # noqa: BLE001
                pass
        _log(logger, "warning",
             "已把浏览器窗口拉到最前面（并闪烁任务栏）—— 请在这个窗口里完成验证")
    return ok


def open_in_current_page(page, url: str = "", logger=None, *, reason: str = "导航"):
    """★ v1.0.31：**在当前标签里打开**（= 单标签导航，绝不新开标签）。

    这是 v1.0.30 `open_background_page()` 的替代品（保留旧名字做兼容，见下面）。
    上一轮真机实测：`Target.createTarget(background=true)` 建出来的 target
    **不会出现在 `context.pages`** 里（日志 `CDP 建出了标签页但 Playwright 没在 3.0 秒内交给我们`），
    于是只能退回前台 `context.new_page()` → **前台被抢（真机 204 次采样里 127 次）**。
    所以本轮换思路：**不建标签了**，直接在当前工作标签里 `goto`。

    返回这个 page（拿不到返回 None）。导航失败只记日志、**绝不抛异常**。
    """
    if page is None:
        return None
    ok = navigate_same_tab(page, url or "", logger, reason=reason)
    if not ok:
        _log(logger, "debug", "单标签导航没成功（继续用当前页）：%s", str(url or "")[:110])
    return page


def open_background_page(page, url: str = "", logger=None):
    """★ v1.0.30 的旧名字 / ★ v1.0.31：**改成"同一标签导航"**（行为已变，名字保留）。

    为什么保留名字：`feed._reopen_page` 等老调用点、老单测脚本还在按这个名字找。
    为什么改行为：Chrome 上"后台新标签"这条路走不通（见 `open_in_current_page` 的说明），
    而用户的硬要求是「除验证码/点任务栏/Ctrl+Alt+D/扫码登录，窗口绝不出现」——
    **"绝不显示"优先于"窗口找得到"** → 宁可复用同一个标签，也不建新标签。
    """
    return open_in_current_page(page, url, logger, reason="自动化路径要一个页面")


def _enter_manual_override(session, cfg, logger, reason: str, evidence: str = "",
                           from_watchdog: bool = False, move: bool = True) -> bool:
    """进入"手动优先"：记日志 + 把窗口挪回屏幕内并置前（**一次 CDP 调用**）。

    ★ v1.0.32：新增 `move=False` —— 调用方**自己已经把窗口挪好并置前了**
      （控制台的「⚠ 需要验证码（点击打开窗口）」= `show_window_for_account()` 那条路，
      `move_onscreen` / `bring_window_front` 都用 `reason="captcha"` 走完了），
      这时只需要"记状态 + 记日志"，**不能**再挪一次（否则会把 reason 变成 manual、
      还会多一次 CDP 调用）。默认 True = 老行为一个字节都没改。
    """
    now = _manual_now()
    _MANUAL["active"] = True
    _MANUAL["since"] = now
    _MANUAL["last_user"] = now
    _MANUAL["reason"] = str(reason or "用户手动激活窗口")
    _MANUAL["logger"] = logger
    _MANUAL["session"] = session
    _MANUAL["cfg"] = cfg
    _MANUAL["from_watchdog"] = bool(from_watchdog)
    _MANUAL["evidence"] = str(evidence or "")
    secs = manual_override_seconds(cfg, logger)
    try:
        minutes = max(1, int(round(secs / 60.0)))
    except Exception:  # noqa: BLE001
        minutes = 30
    if evidence:
        _log(logger, "warning", MANUAL_DETECT_EVIDENCE_TEXT, evidence)
    if secs <= 0:
        _log(logger, "warning",
             "检测到用户手动激活窗口 → 暂停自动最小化（不超时，直到切换目标/账号才恢复后台模式；"
             "窗口已挪回屏幕内可见位置）")
    else:
        _log(logger, "warning", MANUAL_OVERRIDE_DETECTED_TEXT, minutes)
        # ★ v1.0.28：用户点名要的 30 分钟形态（逐字）
        _log(logger, "info", MANUAL_GRACE_LOG, minutes, minutes)
    page = None
    try:
        page = getattr(session, "page", None)
    except Exception:  # noqa: BLE001
        page = None
    if move:
        try:
            # ★ v1.0.21：进去之后走 `move_window()` 的"先取消最大化 → 再挪 → 再校验"（最多 3 轮）；
            #   `move_onscreen()` 内部会按这个窗口自己的看门狗记录取 hwnd（多窗口也不会拿错）。
            move_onscreen(session, page, logger, where="检测到用户手动激活窗口", front=True)
        except Exception as exc:  # noqa: BLE001
            _log(logger, "debug", "把窗口挪回屏幕内失败（忽略）：%s", exc)
    return True


def _activation_evidence(info: dict | None) -> str:
    """给日志用的一句话证据：`离屏 normal` / `normal` / `maximized`（用户点名要这个形态）。"""
    state = str((info or {}).get("state") or "") or "normal"
    try:
        left = int(((info or {}).get("bounds") or {}).get("left"))
    except Exception:  # noqa: BLE001
        left = None
    if left is not None and left >= OFFSCREEN_LEFT_MIN:
        return f"离屏 {state}"
    return state


def detect_user_activation(session, cfg=None, logger=None, info: dict | None = None,
                           where: str = "", from_watchdog: bool = False) -> bool:
    """★ v1.0.15/v1.0.16：**检测"用户手动激活"** → 进入 manual_override。

    判定口径（★ v1.0.16 改的就是第 2 条那半句）：
      · 我们自己的期望状态是 **minimized**（`keep_minimized=true`，离屏也是 minimized）；
      · 读到的窗口状态是 `normal` / `maximized`（**不是** minimized）
        → 只可能是**你自己点出来的**（我们代码只在验证码/手动优先两处设过 normal，
          且那两处都会打 `suppress_detect` / `self_normal` 标记）→ 认定"用户手动激活"
          → 进入 override + 挪回屏幕内 + 置前；
        ★ **不再要求"窗口在屏幕内"**：离屏（left=20000）的 normal 也算 ——
          上一版就是因为多了这道"必须在屏幕内"的闸，才出现"点了它也不弹"。
      · 已经在 override 里 → 视作"用户还在用"→ **刷新超时计时**（十分钟无操作才算完）。

    返回 True = 现在处于"手动优先"（本次调用**新进入**或**续期**都会返回 True）。
    """
    state = str((info or {}).get("state") or "") if info else ""
    _MANUAL["last_normal"] = state in ("normal", "maximized")
    if state in ("normal", "maximized"):
        # ★ 我们自己的那段"回到后台"窗口期（验证码处理完 / 切目标解除）→ 不算用户点的
        if suppress_active():
            return bool(_MANUAL.get("active"))
        # ★ v1.0.31（本轮·C）：**只有"你真的点了任务栏"才算手动激活** ——
        #   真机上 Chrome 自己会把窗口翻成 normal；如果这里不设闸，"你在别的程序里打字时"
        #   它也会被当成你点了窗口 → 挪到屏幕内 + 30 分钟不收纳（用户最烦的那件事）。
        if not _user_click_evidence(0):
            _log(logger, "debug", FG_NOT_USER_LOG,
                 _recent_user_input(USER_CLICK_RECENT_SECONDS),
                 cursor_over_taskbar(), (info or {}).get("windowId") or "?")
            return bool(_MANUAL.get("active"))
        # 已经在手动优先：只续期（十分钟无操作才恢复后台）
        if bool(_MANUAL.get("active")):
            # ★ v1.0.20（本次①）：**另一个窗口**也被你点成 normal 了 →
            #   把**这个窗口**也挪到屏幕内（多操作号并行时"每个窗口都要能点出来"）。
            #   之前这里只续期、不挪窗口 → 第 2、3 个窗口点了只亮任务栏、还在屏幕外。
            moved_now = False
            try:
                cur_sess = _MANUAL.get("session")
                if cur_sess is not None and cur_sess is not session and _is_hidden(info):
                    page = getattr(session, "page", None)
                    move_onscreen(session, page, logger,
                                  where="检测到用户手动激活窗口（另一个窗口）", front=True)
                    moved_now = True
                    _MANUAL["session"] = session
                    _log(logger, "info", "另一个窗口也被你点出来了 → 已把它挪到屏幕内并置前")
            except Exception as exc:  # noqa: BLE001
                _log(logger, "debug", "把另一个窗口挪到屏幕内失败（忽略）：%s", exc)
            # ★ v1.0.21（本次）：**这个窗口还没挪到屏幕内**（例如上一次是最大化状态、
            #   取消最大化没成功）→ 再走一次"取消最大化 → 挪 → 校验"。
            #   每 3 秒最多一次（看门狗 1.5 秒一轮，别每轮都刷一遍失败日志）；
            #   上一步刚挪过就不再重复挪（一次轮询只动一次手）。
            try:
                if (not moved_now) and _MANUAL.get("session") is session \
                        and not _window_visible_ok(info):
                    now = _manual_now()
                    if now - float(_MANUAL.get("last_move_try") or 0.0) >= 3.0:
                        _MANUAL["last_move_try"] = now
                        page = getattr(session, "page", None)
                        move_onscreen(session, page, logger,
                                      where="检测到用户手动激活窗口（重试挪到屏幕内）",
                                      front=True)
            except Exception as exc:  # noqa: BLE001
                _log(logger, "debug", "重试挪窗口失败（忽略）：%s", exc)
            if not manual_override_active(cfg):
                # ★ v1.0.16：**已经超时**（十分钟没输入）→ 立刻恢复后台模式，
                #   绝不能用"窗口还读成 normal"来无限续期（那样就永远回不到后台了）。
                _MANUAL["self_normal"] = False
                _restore_background_mode(session, cfg, logger,
                                         why="手动优先超时（10 分钟无操作）")
                return False
            _MANUAL["self_normal"] = False
            _MANUAL["last_user"] = _manual_now()
            _MANUAL["was_normal"] = True
            _MANUAL["last_seen_state"] = state
            return True
        # ★ 这一次的 normal 是**我们自己设的**（验证码恢复窗口 / 手动优先挪回屏幕内 /
        #   Chromium 在我们设 bounds 时顺手把最小化的窗口恢复成 normal）→
        #   不算"用户手动激活"，并且**不覆盖** last_seen_state ——
        #   这样下一次轮询（1~2 秒后）还按"刚从最小化变正常"处理，你点的这一次不会被吞掉。
        if bool(_MANUAL.get("self_normal")):
            _MANUAL["self_normal"] = False
            _MANUAL["was_normal"] = True
            _log(logger, "debug",
                 "窗口状态=%s 是**我们自己**刚设的（self_normal）→ 不算用户手动激活", state)
            return False
        # 只有"**刚刚是 minimized / 没记录，现在变成 normal**"才算**新的一次**手动激活
        #   （否则"点一次 → 之后每次复核都当成新点击"= 永久手动优先）。
        last = str(_MANUAL.get("last_seen_state") or "")
        _MANUAL["last_seen_state"] = state
        if not (last == "" or last == "minimized" or last == "fullscreen"):
            _log(logger, "debug",
                 "窗口状态=%s（上一次也是 %s，不是「刚从最小化变正常」）→ 不进入手动优先",
                 state, last)
            return False
        _enter_manual_override(session, cfg, logger,
                               reason=f"窗口状态={state}（从 {last or '未记录'} 变过来）",
                               evidence=_activation_evidence(info),
                               from_watchdog=from_watchdog)
        # ★ v1.0.28：这条路（会话看门狗）也要打用户点名要的那一行日志，并计数
        try:
            hwnd = _MANUAL.get("last_hwnd")
            rect = _MANUAL.get("last_centered") or (0, 0, 0, 0)
            _log(logger, "info", TASKBAR_CLICK_LOG, hwnd, state or "normal",
                 *[int(v) for v in tuple(rect)[:4]])
            if from_watchdog:
                _FOREVER["detects"] = int(_FOREVER.get("detects") or 0) + 1
        except Exception as exc:  # noqa: BLE001
            _log(logger, "debug", "记任务栏点击日志失败（忽略）：%s", exc)
        return True
    # 状态不是 normal（= 擦掉了"手动激活过"的痕迹）→ 下次再变 normal 就是**新的**手动激活
    _MANUAL["was_normal"] = False
    _MANUAL["last_seen_state"] = state
    if bool(_MANUAL.get("active")):
        return manual_override_active(cfg)
    return False


def _log(logger, level: str, msg: str, *args) -> None:
    """打日志，但**绝不让日志本身把流程搞崩**（logger 可能传 None）。"""
    if logger is None:
        return
    try:
        getattr(logger, level)(msg, *args)
    except Exception:  # noqa: BLE001
        pass


# ==========================================================
#  ① 抢焦点：唯一入口 + 白名单
# ==========================================================
def bring_to_front(page, *, reason: str, logger=None, where: str = "") -> bool:
    """**全项目唯一**允许调用 `page.bring_to_front()` 的地方。

    reason 必须在 `BRING_TO_FRONT_WHITELIST`（目前只有 "captcha"）里，
    否则直接 `AssertionError` —— 这是防止"以后又有人随手把窗口弹到最前"的硬闸门。

    返回是否真的调用成功（失败只记日志，绝不抛异常）。

    ★ v1.0.30：白名单从 `{"captcha"}` 换成**统一闸门 `may_show()`**
      （captcha / login / manual / hotkey 四个理由）；没放行 → **不调 bring_to_front**
      并返回 False（同时记 `白名单拒绝显示（reason=…）→ 保持最小化`）。
    """
    if not may_show(reason, logger):
        return False
    if page is None:
        return False
    try:
        page.bring_to_front()
    except Exception as exc:  # noqa: BLE001
        _log(logger, "debug", "把浏览器窗口拉到前台失败（忽略）：%s", exc)
        return False
    _log(logger, "info", "验证码：已把浏览器窗口拉到前台提醒你手动完成验证%s",
         f"（{where}）" if where else "")
    return True


def focus_js_only(page, logger=None) -> bool:
    """不抢窗口焦点，只让**页面内**的 window 拿到焦点（纯 JS，安全）。"""
    if page is None:
        return False
    try:
        _selectors.eval_js(page, "() => { try { window.focus(); } catch (e) {} }", logger=logger)
        return True
    except Exception as exc:  # noqa: BLE001
        _log(logger, "debug", "页面内 window.focus() 失败（忽略）：%s", exc)
        return False


# ==========================================================
#  ② 窗口最小化 / 恢复（CDP）
# ==========================================================
def _safe_detach(cdp) -> None:
    try:
        if cdp is not None:
            cdp.detach()
    except Exception:  # noqa: BLE001
        pass


def _new_cdp(session, page, logger=None):
    """给这个页面开一个 CDP 会话（Browser 域要它才能操作"窗口"本身）。"""
    global _CDP_WARNED
    if session is None or page is None:
        return None
    ctx = getattr(session, "context", None)
    if ctx is None:
        return None
    try:
        return ctx.new_cdp_session(page)
    except Exception as exc:  # noqa: BLE001
        if not _CDP_WARNED:
            _CDP_WARNED = True
            _log(logger, "debug", "拿不到 CDP 会话（窗口最小化这类操作会跳过）：%s", exc)
        return None


def window_info(session, page, logger=None) -> dict:
    """取当前窗口信息：{"windowId": int, "state": "normal|minimized|maximized|fullscreen"}。

    取不到就返回 `{}`（**绝不抛异常**）—— 调用方据此走降级分支。
    """
    cdp = _new_cdp(session, page, logger)
    if cdp is None:
        return {}
    try:
        info = cdp.send("Browser.getWindowForTarget") or {}
        bounds = info.get("bounds") or {}
        return {
            "windowId": info.get("windowId"),
            "state": str(bounds.get("windowState") or ""),
            "bounds": bounds,
        }
    except Exception as exc:  # noqa: BLE001
        _log(logger, "debug", "读窗口信息失败（忽略）：%s", exc)
        return {}
    finally:
        _safe_detach(cdp)


def set_window_state(session, page, state: str, logger=None, where: str = "",
                     reason: str = "") -> bool:
    """把窗口设成 normal / minimized / maximized（CDP `Browser.setWindowBounds`）。

    ★ v1.0.16：CDP 拿不到 / 发不出去（真机实测：**看门狗线程里 Playwright 同步 CDP
      会报 `greenlet.error: Cannot switch to a different thread`**）→ 退回 **Win32**
      （`ShowWindow(SW_MINIMIZE / SW_RESTORE)`），保证"按回最小化 / 恢复出来"真的做到。

    ★ v1.0.30：`state` 是 `normal` / `maximized`（= **让窗口出现在屏幕上**）时
      **必须先过 `may_show(reason)`**：
        · 放行（captcha / login / manual / hotkey）→ 照旧 CDP + Win32 兜底；
        · 没放行 → **一个 CDP 调用都不发**（`setWindowBounds(normal)` 0 次）、
          Win32 也不 `SW_RESTORE`，改成 **沉底 + 不激活最小化**，返回 False。
      `minimized` 永远允许（那是把窗口收回去的方向）。

    返回是否成功。任何失败都只记日志、返回 False（不抛异常）。
    """
    if str(state) in ("normal", "maximized") and not may_show(reason, logger):
        try:
            ensure_bottom_minimized(session, reason=reason or where or f"设置{state}（被拒）",
                                    logger=logger, page=page)
        except Exception:  # noqa: BLE001
            pass
        return False
    # ★ v1.0.31（真机数据驱动）：**"收回去"这个方向以 Win32 为准**。
    #   真机第 2 次验收跑抓到 2 次"窗口被还原一瞬"（200ms 采样各命中 1 次），
    #   都发生在 `tabswitch` 切目标后的 `enforce_minimized` 里：
    #   窗口**明明已经 minimized**（Win32 `IsIconic`=True），但 CDP `getWindowTarget` 还报
    #   `normal`（CDP 的 windowState 会滞后）→ 我们发出 `setWindowBounds(minimized)`，
    #   Chromium 内部做了"**恢复再最小化**" → 屏幕上闪一下。
    #   所以先看 Win32：已经是最小化就**一个 CDP 调用都不发**（这才是"绝不显示"）。
    if str(state) == "minimized" and _win32_allowed(session):
        try:
            hwnd_now = _hwnd_for(session, page, logger)
            if hwnd_now is not None and _win32_state(hwnd_now) == "minimized":
                sink_to_bottom(hwnd_now, logger)
                _MANUAL["last_seen_state"] = "minimized"
                _MANUAL["self_normal"] = False
                _log(logger, "debug",
                     "窗口已经是 minimized（Win32 IsIconic）→ 不再发 CDP setWindowBounds"
                     "（避免 Chromium「恢复再最小化」闪一下；%s）", where or "-")
                return True
        except Exception as exc:  # noqa: BLE001
            _log(logger, "debug", "Win32 预检窗口状态失败（继续走 CDP）：%s", exc)
    info = window_info(session, page, logger)
    wid = info.get("windowId")
    if info.get("state") == state:
        return True
    if wid is None:
        return _win32_state_fallback(session, page, state, logger, where, reason=reason)
    cdp = _new_cdp(session, page, logger)
    if cdp is None:
        return _win32_state_fallback(session, page, state, logger, where, reason=reason)
    try:
        cdp.send("Browser.setWindowBounds",
                 {"windowId": int(wid), "bounds": {"windowState": str(state)}})
        if str(state) in ("normal", "maximized"):
            try:
                _VIS["set_bounds_normal"] = int(_VIS.get("set_bounds_normal") or 0) + 1
            except Exception:  # noqa: BLE001
                pass
        if str(state) == "minimized":
            # ★ v1.0.15：一旦按回最小化，就把"上一次看到的状态"清掉 ——
            #   这样**你下一次再把它点出来**（= 又变成 normal）就是一次**新的**手动激活。
            _MANUAL["last_seen_state"] = "minimized"
            # ★ v1.0.16：已经回到最小化了，"我们自己设的 normal"这个痕迹可以清了
            _MANUAL["self_normal"] = False
        _log(logger, "info", "窗口状态已设为 %s%s（CDP Browser.setWindowBounds）",
             state, f"（{where}）" if where else "")
        return True
    except Exception as exc:  # noqa: BLE001
        _log(logger, "debug", "设置窗口状态 %s 失败（忽略）：%s", state, exc)
        return _win32_state_fallback(session, page, state, logger, where, reason=reason)
    finally:
        _safe_detach(cdp)


def _win32_state_fallback(session, page, state: str, logger=None, where: str = "",
                          reason: str = "") -> bool:
    """★ v1.0.16：CDP 不行时用 Win32 设窗口状态（minimized / normal）。

    ★ v1.0.30：`normal` / `maximized` 走 `_win32_show()`（**它内部过 `may_show`**）；
      `minimized` 走 `minimize_no_activate()`（不抢焦点的最小化）。
    """
    if not _win32_allowed(session):
        return False
    hwnd = _hwnd_for(session, page, logger)
    if hwnd is None:
        return False
    if _win32_user32() is None:
        return False
    try:
        if str(state) == "minimized":
            minimize_no_activate(hwnd, logger)
            _MANUAL["last_seen_state"] = "minimized"
            _MANUAL["self_normal"] = False
        elif str(state) == "normal":
            if not _win32_show(hwnd, SW_RESTORE, logger, reason=reason):
                return False
        elif str(state) == "maximized":
            if not _win32_show(hwnd, SW_SHOWMAXIMIZED, logger, reason=reason):
                return False
        else:
            return False
        _log(logger, "info", "窗口状态已设为 %s%s（Win32 ShowWindow 兜底）",
             state, f"（{where}）" if where else "")
        return True
    except Exception as exc:  # noqa: BLE001
        _log(logger, "debug", "Win32 设置窗口状态 %s 失败（忽略）：%s", state, exc)
        return False


def keep_minimized(cfg) -> bool:
    """配置项 `browser.keep_minimized`（默认 True：窗口平时最小化、不抢焦点）。"""
    try:
        return bool(getattr(getattr(cfg, "browser", None), "keep_minimized", True))
    except Exception:  # noqa: BLE001
        return True


def offscreen_start(cfg) -> bool:
    """★ v1.0.13：配置项 `browser.offscreen_start`（默认 True：窗口从创建起就藏在屏幕外）。"""
    try:
        return bool(getattr(getattr(cfg, "browser", None), "offscreen_start", True))
    except Exception:  # noqa: BLE001
        return True


def offscreen_position() -> str:
    """屏幕外坐标（和 `browser.OFFSCREEN_WINDOW_POSITION` 同一个值，这里不反向依赖）。"""
    return "20000,20000"


#: ★ v1.0.13：`left >= OFFSCREEN_LEFT_MIN` 就认为"窗口已经在屏幕外了"（不用再挪）
OFFSCREEN_LEFT_MIN = 10000

#: ★ v1.0.13：把窗口挪到屏幕外时，一共动几次手（单测断言"能少动就少动"用）
_moved = {"n": 0}
#: 已经"挪到屏幕外"并且记过日志的 (left, top) —— 避免每次新开标签都刷一行日志
_moved_seen: set = set()


def moved_count() -> int:
    """`enforce_offscreen()` 真正调用 CDP 移动窗口的次数（单测用）。"""
    return int(_moved["n"])


def reset_moved() -> None:
    """清掉"挪过/记过日志"的记忆（单测用）。"""
    _moved["n"] = 0
    _moved_seen.clear()


def move_offscreen(session, page, logger=None, where: str = "") -> bool:
    """★ v1.0.28（本轮·P0）：**只最小化，绝不把窗口挪到屏幕外"隐藏"**。

    历史（为什么以前有这个函数）：
      v1.0.13 为了让"新开标签/切换账号不弹窗"，把窗口挪到 `20000,20000`（屏幕外）。
      真机后果（用户报的正是这个）：**你点任务栏还原窗口时，Chrome 把它还原在同一个
      离屏坐标 → 屏幕上什么都看不到**，用户感受就是"**任务栏里的窗口点不开、锁死了**"。

    本轮口径（用户已确认）：「**平时窗口只"最小化"，绝不"隐藏"**（保证任务栏有真实图标、
    点一下能还原）」→ 所以：
      · 本函数**不再发任何 `setWindowBounds(left/top)` 的 CDP 命令**，也不再 Win32 挪到离屏；
      · 它现在等价于"确认窗口在后台（最小化）"，内部直接调 `enforce_minimized()`；
      · 函数名保留（大量调用点/老脚本还在用它），但语义已从"挪走"变成"只最小化"；
      · 离屏坐标常量（`OFFSCREEN_LEFT_MIN` / `offscreen_position()`）**只作为兜底保留**，
        正常路径不再使用。

    手动优先 / login 可见期间依然是**一个 CDP 调用都不做**（立刻返回 True）。
    """
    # ★ v1.0.15（任务 A）：**手动优先期间绝不自动收纳**（用户要看得到它）
    if manual_override_active(None):
        _MANUAL["skips"] = int(_MANUAL.get("skips") or 0) + 1
        _log(logger, "info", MANUAL_OVERRIDE_SKIP_TEXT, f"{where or '挪到屏幕外'}")
        return True
    # ★ v1.0.17（紧急修复）：**login 可见模式**期间绝不自动收纳
    if login_visible_active(None):
        _LOGIN["skips"] = int(_LOGIN.get("skips") or 0) + 1
        _log(logger, "info", LOGIN_VISIBLE_SKIP_TEXT, f"{where or '挪到屏幕外'}")
        return True
    label = str(where or "只最小化")
    if NO_HIDE_MODE:
        _log(logger, "debug",
             "v1.0.28：不再把窗口挪到屏幕外当「隐藏」→ 只最小化（%s）", label)
    try:
        return bool(enforce_minimized(session, None, logger, reason=label))
    except Exception as exc:  # noqa: BLE001
        _log(logger, "debug", "只最小化失败（忽略）：%s", exc)
        return False


def enforce_offscreen(session, cfg=None, logger=None, reason: str = "") -> bool:
    """★ v1.0.28（本轮）：**"新开标签之前"的保险 —— 现在只是"确认最小化"**。

    历史：v1.0.13 起它会把窗口挪到 `20000,20000` 再最小化。真机上"挪到屏幕外"就是
    用户说的"**隐藏**"：任务栏点一下虽然还原了，但还原在屏幕外 → 什么都看不到。
    本轮按用户口径（只最小化、绝不隐藏）改成：

      ① `browser.offscreen_start` **不再参与判断**（这个配置项已废弃，见
         `browser.build_start_args` 的说明）；
      ② **手动优先 30 分钟内 / login 可见模式** → **零 CDP**，直接返回 True；
      ③ 其余情况 → 只做 `enforce_minimized()`（一个 CDP 调用，已最小化就 0 个）。

    返回是否"确认处于后台"。任何失败都只记日志、绝不抛异常。
    """
    label = str(reason or "新开标签前")
    # ★ v1.0.15（任务 A）：**手动优先** —— 用户点出来的窗口，绝不自动收纳（零 CDP）
    if manual_override_active(cfg):
        _MANUAL["skips"] = int(_MANUAL.get("skips") or 0) + 1
        _log(logger, "info", MANUAL_OVERRIDE_SKIP_TEXT, f"{label}（屏幕外保险）")
        return True
    # ★ v1.0.17（紧急修复）：**login 可见模式**期间也绝不收纳
    if login_visible_active(cfg):
        _LOGIN["skips"] = int(_LOGIN.get("skips") or 0) + 1
        _log(logger, "info", LOGIN_VISIBLE_SKIP_TEXT, f"{label}（屏幕外保险）")
        return True
    try:
        return bool(enforce_minimized(session, cfg, logger, reason=f"{label}（屏幕外保险）"))
    except Exception as exc:  # noqa: BLE001
        _log(logger, "debug", "屏幕外保险失败（忽略）：%s", exc)
        return False


def minimize_window(session, cfg=None, logger=None, where: str = "") -> bool:
    """按配置把窗口最小化（default True）。关掉配置时**一个 CDP 调用都不做**。"""
    if cfg is not None and not keep_minimized(cfg):
        _log(logger, "debug", "browser.keep_minimized=false → 不最小化窗口（但依然不 bring_to_front）")
        return False
    page = None
    try:
        page = getattr(session, "page", None)
    except Exception:  # noqa: BLE001
        page = None
    ok = set_window_state(session, page, "minimized", logger, where=where or "平时不抢焦点")
    # ★ v1.0.28（本轮）：**再补一次 Win32 "不激活最小化"** ——
    #   用户口径①「平时窗口只"最小化"，绝不"隐藏"」：最小化之后任务栏有**真实图标**，
    #   你点一下就能还原（`SW_HIDE` 会把任务栏图标一起弄没，本项目**一个都没有**）。
    #   ★ v1.0.30：改用 `minimize_no_activate()`（SetWindowPlacement / SW_SHOWMINNOACTIVE）
    #   —— 老 `ShowWindow(SW_MINIMIZE)` 会**抢一下焦点**，正是用户说的"还是会跳"。
    try:
        if _win32_allowed(session):
            hwnd = _hwnd_for(session, page, logger)
            if hwnd is not None:
                sink_to_bottom(hwnd, logger)
                minimize_no_activate(hwnd, logger)
                # ★ v1.0.31：最小化之后把前台交还给别的窗口（判据 ① 才能恒成立）
                handoff_foreground(hwnd, logger)
                _FOREVER["quiet"][int(hwnd)] = _manual_now() + SELF_QUIET_SECONDS
    except Exception as exc:  # noqa: BLE001
        _log(logger, "debug", "Win32 补一次最小化失败（忽略）：%s", exc)
    if ok:
        try:
            setattr(session, "window_minimized", True)
        except Exception:  # noqa: BLE001
            pass
        # 复核一次（用户要求"如果取不到 windowState=minimized 就说明你的验证方式"）：
        # 复核结果直接写进日志，报告里可以直接贴
        info = window_info(session, page, logger)
        _log(logger, "info",
             "窗口已最小化：平时它不会抢焦点、也不会弹到最前（只有遇到验证码才会弹出来提醒你）；"
             "复核 windowState=%s（windowId=%s）", info.get("state") or "取不到", info.get("windowId"))
        # ★ v1.0.28（本轮）：把新口径也写进日志（"只最小化、不隐藏"）
        _log(logger, "info",
             "后台方式=只最小化（不隐藏）：任务栏图标是真实可点的，你点一下 1~2 秒内就会弹到屏幕内")
    else:
        _log(logger, "debug",
             "窗口最小化没成功 → 退回「正常窗口但不抢焦点」（不 bring_to_front）；不影响任务")
    return ok


def restore_window(session, logger=None, where: str = "", reason: str = "captcha") -> bool:
    """把最小化的窗口恢复成正常（**只有验证码 / 扫码登录**允许，见 `RESTORE_WHITELIST`）。

    ★ v1.0.12：加了白名单断言 —— 任何"顺手把窗口抬回来"的调用都会直接 AssertionError
    （用户口径：选了这个模式就全程后台最小化，除了验证码不再弹窗）。
    ★ v1.0.30：断言换成**统一闸门 `may_show(reason)`** —— 没放行就**不恢复**，
      改成"沉底 + 不激活最小化"并返回 False（不再 AssertionError 把任务打断，
      但**绝不显示**这条硬规则仍然成立）。
    """
    if not may_show(reason, logger):
        try:
            ensure_bottom_minimized(session, reason=reason, logger=logger)
        except Exception:  # noqa: BLE001
            pass
        return False
    page = None
    try:
        page = getattr(session, "page", None)
    except Exception:  # noqa: BLE001
        page = None
    ok = set_window_state(session, page, "normal", logger,
                          where=where or "验证码：把窗口恢复出来", reason=reason)
    if ok:
        try:
            setattr(session, "window_minimized", False)
        except Exception:  # noqa: BLE001
            pass
        # ★ v1.0.15（任务 A）：这一次 normal 是**我们自己设的**（验证码要你看见）——
        #   下一次窗口复核不要把它当成"用户手动激活"。
        _MANUAL["self_normal"] = True
        # ★ v1.0.31：进入"验证码可见窗口期" —— 接下来 300 秒**绝不自动收纳**
        #   （80ms 快速守卫 / 导航后沉底 / 复核都要让路），否则你根本没法输入验证码。
        if str(reason or "") == "captcha":
            try:
                note_captcha_visible(logger=logger)
            except Exception:  # noqa: BLE001
                pass
        _log(logger, "info",
             "窗口已临时恢复（%s）→ 处理完会**自动重新最小化**（除验证码外不再弹窗）",
             str(reason or "captcha"))
    return ok


# ==========================================================
#  ③ ★ v1.0.12：最小化必须"粘住" —— 每次可能影响窗口状态的操作之后复核一次
# ==========================================================
def reset_enforce_log() -> None:
    """清掉"每个 reason 只记一次"的记忆（长循环每一轮想再看一次时用；单测也用）。"""
    _ENFORCED_SEEN.clear()
    _enforce_calls["n"] = 0


def enforce_count() -> int:
    """`enforce_minimized()` **真正调用 CDP** 的次数（单测断言"已最小化则跳过"）。"""
    return int(_enforce_calls["n"])


def enforce_minimized(session, cfg=None, logger=None, reason: str = "") -> bool:
    """★ v1.0.12：**窗口状态复核** —— 保证窗口还是最小化的。

    为什么需要它（用户报的现象）：首次启动确实最小化了，但**进作者主页 / 新开标签 /
    切目标 / 恢复重开**之后窗口又回到前台（Chrome 在新建标签/新窗口时会把它抬起来）。
    所以每一个"可能影响窗口状态的操作"之后都调一次本函数：

      · `keep_minimized=False` → **一个 CDP 调用都不做**，直接返回 False（用户显式关掉）；
      · 已经是最小化（读一次 `Browser.getWindowForTarget` 确认）→ **跳过** setWindowBounds
        （避免反复 CDP 调用），只记一行"已经是最小化"的复核日志；
      · 复核日志**每类操作只记一次**（避免长循环里刷屏），形态：
        `窗口状态复核=minimized（新开标签后）`。

    任何失败都只记日志、返回 False（**绝不抛异常**）。
    """
    label = str(reason or "窗口状态复核")
    if cfg is not None and not keep_minimized(cfg):
        _log(logger, "debug", "browser.keep_minimized=false → 不做窗口状态复核（%s）", label)
        return False
    # ★ v1.0.17（紧急修复）：**login 可见模式**期间一个 CDP 调用都不做（连读都不读）——
    #   需要登录时窗口必须留在屏幕上给你扫码，登录完成前绝不再按回去。
    if login_visible_active(cfg):
        _LOGIN["skips"] = int(_LOGIN.get("skips") or 0) + 1
        _log(logger, "info", LOGIN_VISIBLE_SKIP_TEXT, label)
        return True
    # ★ v1.0.16（任务 A）：**手动优先期间一个 CDP 调用都不做**（连读都不读）——
    #   用户要看得到它，这期间绝不允许任何"按回去/挪走"的动作，也不浪费一次 CDP。
    if manual_override_active(cfg):
        _MANUAL["skips"] = int(_MANUAL.get("skips") or 0) + 1
        _log(logger, "info", MANUAL_OVERRIDE_SKIP_TEXT, label)
        return True
    # ★ v1.0.31：**验证码可见窗口期**同样一个 CDP/Win32 动作都不做 ——
    #   你正在输入验证码，任何"按回去"都会让你前功尽弃（与 login 可见模式同一口径）。
    if captcha_hold_active():
        _log(logger, "info", "验证码可见窗口期 → 跳过自动最小化（%s）", label)
        return True
    page = None
    try:
        page = getattr(session, "page", None)
    except Exception:  # noqa: BLE001
        page = None
    info = window_info(session, page, logger)
    # ★ v1.0.15（任务 A）：**先看是不是"用户手动把窗口点出来了"** ——
    #   用户原话：「我主动点这个窗口时它要弹出啊，现在我点它它都不弹出」。
    #   我们自己的期望状态是 minimized；读到 normal/maximized = 你手动点出来的 →
    #   进入 manual_override（挪回屏幕内 + 这期间一个 CDP 调用都不做）。
    #   ★ v1.0.16：**不再要求"窗口在屏幕内"**（离屏的 normal 也算你点的）。
    state = str(info.get("state") or "")
    if state in ("normal", "maximized"):
        detect_user_activation(session, cfg, logger, info, where=label)
    # 已经处于"手动优先"：**一个 CDP 调用都不做**（这是"绝不按回去"的硬保证）
    if manual_override_active(cfg):
        _MANUAL["skips"] = int(_MANUAL.get("skips") or 0) + 1
        _log(logger, "info", MANUAL_OVERRIDE_SKIP_TEXT, label)
        return True
    first = label not in _ENFORCED_SEEN
    if state == "minimized":
        _ENFORCED_SEEN.add(label)
        if first:
            _log(logger, "info", ENFORCE_SKIP_LOG, label)
        # ★ v1.0.30（本轮·B）：**统一兜底钩子** —— 已经最小化也要保证"在最底层 + 不在前台"。
        #   （这一步只在真机会话上生效；失败只记日志，绝不影响任务。）
        after_activation(session, reason=f"{label}（已最小化·兜底）", cfg=cfg, logger=logger,
                         page=page)
        return True
    _enforce_calls["n"] += 1
    ok = set_window_state(session, page, "minimized", logger, where=f"{label}（窗口状态复核）")
    if ok:
        _ENFORCED_SEEN.add(label)
        try:
            setattr(session, "window_minimized", True)
        except Exception:  # noqa: BLE001
            pass
        info2 = window_info(session, page, logger)
        _log(logger, "info", ENFORCE_OK_LOG, str(info2.get("state") or "取不到"), label)
        # ★ v1.0.30：按回去之后再兜一次底（沉底 + 不激活最小化 + 复核不在前台）
        after_activation(session, reason=f"{label}（按回最小化后·兜底）", cfg=cfg,
                         logger=logger, page=page)
        return True
    _log(logger, "debug", ENFORCE_FAIL_LOG, label)
    return False


# ==========================================================
#  ★ v1.0.16（任务 A）：**窗口看门狗** —— 后台每 1~2 秒轮询，一点就弹出来
# ==========================================================
# 为什么要有它（用户报的现象 + 父代理定位的根因）：
#   v1.0.15 只在"操作边界"（新开标签/进主页/切目标…）才检查窗口状态，而用户点任务栏
#   恢复窗口的那一刻**往往不在操作边界上**；再加上"必须在屏幕内才算用户点的"这道闸，
#   离屏恢复出来的窗口永远检测不到 → 用户感受就是"**点它也不弹**"。
#   现在改成**后台看门狗**：每 1~2 秒轻量读一次窗口状态，你一点，1~2 秒内就被
#   「挪到屏幕内居中 → 置前 → 保持 normal」+ 进入 manual_override。
def watchdog_interval(cfg=None) -> float:
    """看门狗轮询间隔（秒）—— 默认 1.5（写死 1~2 秒之间，配置越界会被夹回来）。"""
    try:
        raw = getattr(getattr(cfg, "browser", None), "watchdog_interval", None)
    except Exception:  # noqa: BLE001
        raw = None
    if raw is None:
        return float(WATCHDOG_INTERVAL_DEFAULT)
    try:
        val = float(raw)
    except Exception:  # noqa: BLE001
        return float(WATCHDOG_INTERVAL_DEFAULT)
    return max(float(WATCHDOG_INTERVAL_MIN), min(float(WATCHDOG_INTERVAL_MAX), val))


def _watch_probe(session, logger=None, rec=None) -> dict:
    """看门狗的**轻量**探测：优先 CDP `Browser.getWindowBounds`，失败退回 Win32。

    ★ v1.0.20：多一个 `rec`（**该窗口自己的**缓存记录）—— 多窗口并行时
      `windowId` / `hwnd` 必须**每个窗口各记一份**，否则第 2、3 个窗口会用错句柄。
      不传就退回老的全局 `_WATCH`（老脚本/老单测不受影响）。

    返回 `{"state", "bounds", "windowId", "source"}`；任何失败都只记数（`_WATCH["errors"]`），
    **绝不抛异常**。
    """
    box = rec if isinstance(rec, dict) else _WATCH
    out = {"state": "", "bounds": {}, "windowId": None, "source": ""}
    page = None
    try:
        page = getattr(session, "page", None)
    except Exception:  # noqa: BLE001
        page = None
    # ★ v1.0.20（本次①）：**看门狗线程里不去碰 CDP**（真机实测跨线程必报
    #   `greenlet.error: Cannot switch to a different thread`，纯噪音 + 拖慢轮询）→
    #   直接走 Win32 那条与线程无关的只读路径（`IsIconic` / `GetWindowRect`）。
    cdp = None
    try:
        if threading.current_thread() is threading.main_thread():
            cdp = _new_cdp(session, page, logger)
    except Exception:  # noqa: BLE001
        cdp = None
    if cdp is not None:
        try:
            wid = box.get("window_id")
            if wid is None:
                info = cdp.send("Browser.getWindowForTarget") or {}
                wid = info.get("windowId")
                box["window_id"] = wid
                bounds = info.get("bounds") or {}
            else:
                got = cdp.send("Browser.getWindowBounds", {"windowId": int(wid)}) or {}
                bounds = got.get("bounds") or got
            out.update({"state": str((bounds or {}).get("windowState") or ""),
                        "bounds": bounds or {}, "windowId": wid, "source": "cdp"})
        except Exception as exc:  # noqa: BLE001
            _WATCH["errors"] = int(_WATCH.get("errors") or 0) + 1
            _WATCH["last_error"] = str(exc)
        finally:
            _safe_detach(cdp)
    if not out["state"]:
        # ★ Win32 兜底：与线程无关（看门狗线程里也能用），只读、很便宜
        hwnd = box.get("hwnd")
        # ★ v1.0.33（任务 A）：句柄失效（窗口关了/重开）→ 清掉，下面按兜底链**重新认领**
        if hwnd is not None:
            try:
                if _win32_state(hwnd) == "":
                    box["hwnd"] = None
                    hwnd = None
            except Exception:  # noqa: BLE001
                pass
        if hwnd is None:
            # ★ v1.0.33：每一轮（1.5 秒）都继续尝试认领 —— CDP 矩形为 None 时靠
            #   profile / PID / 最后已知矩形 / 唯一可见窗口 兜底；认领成功立刻恢复窗口管理。
            hwnd = _win32_find_hwnd(box.get("bounds") or {}, logger,
                                    title=str(box.get("title") or "") or None, rec=box,
                                    pid=box.get("pid"), profile=box.get("profile") or "",
                                    last_rect=box.get("last_rect") or None)
            box["hwnd"] = hwnd
        st = _win32_state(hwnd) if hwnd is not None else ""
        if st:
            rect = _win32_rect(hwnd) or (0, 0, 0, 0)
            out.update({"state": st,
                        "bounds": {"left": rect[0], "top": rect[1],
                                   "width": rect[2], "height": rect[3],
                                   "windowState": st},
                        "source": "win32"})
            try:
                box["last_rect"] = dict(out["bounds"])
            except Exception:  # noqa: BLE001
                pass
    return out


def _restore_background_mode(session, cfg, logger, why: str = "") -> bool:
    """★ v1.0.28：手动优先结束（到期/切目标）→ **真的回到后台模式**。

    ★ 本轮改动：后台 = **只最小化**（`ShowWindow(SW_MINIMIZE)` / CDP minimized），
      **不再**"挪回屏幕外" —— 那等于把窗口藏起来，用户点任务栏也看不见（本轮 P0 根因）。
      `session=None` 也支持：这时按 Win32 枚举到的"本项目窗口"逐个最小化。
    """
    if bool(_MANUAL.get("active")):
        return False                       # 还在手动优先里 → 什么都不做
    prev_suppress = suppress_active()
    suppress_detect(True)
    try:
        ok = False
        if session is not None:
            try:
                ok = bool(enforce_minimized(session, cfg, logger,
                                            reason=f"恢复后台模式（{why}）"))
            except Exception as exc:  # noqa: BLE001
                _log(logger, "debug", "恢复后台模式：重新最小化失败（忽略）：%s", exc)
        # ★ 没有会话（空闲时点出来的窗口）→ 按桌面枚举逐个最小化（Win32 SW_MINIMIZE）
        try:
            ok = bool(minimize_project_windows(cfg, logger,
                                               why=f"恢复后台模式（{why}）")) or ok
        except Exception as exc:  # noqa: BLE001
            _log(logger, "debug", "恢复后台模式：最小化桌面窗口失败（忽略）：%s", exc)
        _MANUAL["from_watchdog"] = False
        _MANUAL["was_normal"] = False
        _WATCH["background_restored"] = int(_WATCH.get("background_restored") or 0) + 1
        _log(logger, "info", RESTORE_BACKGROUND_TEXT, str(why or "手动优先结束"))
        return bool(ok)
    finally:
        if prev_suppress:
            suppress_detect(True)
        else:
            suppress_detect(False)


#: ★ v1.0.20（本次①）：**每个窗口一条记录** —— 多操作号并行时每个窗口都要能被点出来。
#:   上一版 `_WATCH` 只存**一个**会话：新窗口一创建就把上一个顶掉，
#:   于是只有"最后一个窗口"能被点出来（用户报的"全部打开还是只能打开一个"）。
_WATCH_SESSIONS: dict = {}


def watched_windows() -> int:
    """看门狗现在盯了几个窗口（日志 / 报告 / 单测核对用）。"""
    try:
        return len(_WATCH_SESSIONS)
    except Exception:  # noqa: BLE001
        return 0


def _watch_registry() -> list:
    """当前登记的所有窗口记录（拷贝一份列表，遍历时不怕被改）。"""
    try:
        return list(_WATCH_SESSIONS.values())
    except Exception:  # noqa: BLE001
        return []


def _watch_rec(session, cfg=None, logger=None) -> dict:
    """取/建**这个窗口**的看门狗记录（`windowId` / `hwnd` / 标题都各记一份）。"""
    key = id(session)
    rec = _WATCH_SESSIONS.get(key)
    if rec is None:
        rec = {"session": session, "cfg": cfg, "logger": logger, "hwnd": None,
               "window_id": None, "title": "", "pid": None, "bounds": {},
               "last_state": "", "source": "", "polls": 0, "detects": 0, "errors": 0,
               "started_at": _manual_now(),
               # ★ v1.0.33（任务 A）：profile 精确匹配 / 最后已知矩形
               "profile": _session_profile(session), "last_rect": {}}
        _WATCH_SESSIONS[key] = rec
    else:
        if cfg is not None:
            rec["cfg"] = cfg
        if logger is not None:
            rec["logger"] = logger
    return rec


def _tick_one(session, cfg, logger, probe, rec=None) -> bool:
    """**一个窗口**的一次轮询（`watchdog_tick` 的内部实现；多窗口时逐个调）。"""
    rec = rec if isinstance(rec, dict) else _WATCH
    _WATCH["polls"] = int(_WATCH.get("polls") or 0) + 1
    rec["polls"] = int(rec.get("polls") or 0) + 1
    # ★ v1.0.17（紧急修复）：**login 可见模式**期间看门狗什么都不做 ——
    #   窗口本来就该留在屏幕上给你扫码（既不收纳、也不当成"用户手动激活"）。
    try:
        if login_visible_active(cfg):
            return False
    except Exception:  # noqa: BLE001
        pass
    try:
        if probe is not None:
            info = probe(session, logger) or {}
        else:
            try:
                info = _watch_probe(session, logger, rec) or {}
            except TypeError:
                # 老脚本/老单测把 `_watch_probe` 换成了两参数版本 → 退回去调
                info = _watch_probe(session, logger) or {}
    except Exception as exc:  # noqa: BLE001  —— CDP 抛错绝不崩
        _WATCH["errors"] = int(_WATCH.get("errors") or 0) + 1
        _WATCH["last_error"] = str(exc)
        rec["errors"] = int(rec.get("errors") or 0) + 1
        return False
    state = str(info.get("state") or "")
    _WATCH["last_state"] = state
    _WATCH["source"] = str(info.get("source") or "")
    _WATCH["bounds"] = info.get("bounds") or {}
    rec["last_state"] = state
    rec["source"] = str(info.get("source") or "")
    rec["bounds"] = info.get("bounds") or {}
    try:
        if rec["bounds"]:
            rec["last_rect"] = dict(rec["bounds"])   # ★ v1.0.33：记住最后已知矩形
    except Exception:  # noqa: BLE001
        pass
    try:
        # ★ v1.0.20：**短时效抑制**（默认只 3 秒，到点自动失效）→
        #   用户真手点的那一刻几乎不可能被"我们自己的操作"吞掉。
        if suppress_active():
            return False
        if state in ("normal", "maximized"):
            # ★ v1.0.28：**统一交给常驻看门狗判定"任务栏点击"** ——
            #   看门狗线程里 Playwright 的同步 CDP 用不了（真机报
            #   `greenlet.error: Cannot switch to a different thread`，纯噪音），
            #   而常驻看门狗走的是 Win32（与线程无关）+ profile 精确认窗口，
            #   还能打出用户点名要的那一行 `任务栏点击检测：hwnd=…`。
            #   这里只在"常驻看门狗没在跑"时退回到老的就地检测。
            try:
                delegated = forever_watchdog_running()
            except Exception:  # noqa: BLE001
                delegated = False
            if delegated:
                return bool(_MANUAL.get("active"))
            got = detect_user_activation(session, cfg, logger, info,
                                         where="看门狗轮询", from_watchdog=True)
            if got:
                _WATCH["detects"] = int(_WATCH.get("detects") or 0) + 1
                rec["detects"] = int(rec.get("detects") or 0) + 1
            return bool(got)
        if bool(_MANUAL.get("active")) and _MANUAL.get("session") is session:
            return bool(manual_override_active(cfg))
        # 手动优先已经结束（超时）→ 恢复后台模式（重新最小化 + 挪回屏幕外）
        if bool(_MANUAL.get("from_watchdog")) and _MANUAL.get("session") is session:
            return _restore_background_mode(session, cfg, logger, why="手动优先超时（10 分钟无操作）")
        return False
    except Exception as exc:  # noqa: BLE001  —— 任何意外都不许把线程搞死
        _WATCH["errors"] = int(_WATCH.get("errors") or 0) + 1
        _WATCH["last_error"] = str(exc)
        rec["errors"] = int(rec.get("errors") or 0) + 1
        return False


def watchdog_tick(session=None, cfg=None, logger=None, probe=None) -> bool:
    """看门狗的**一次**轮询（单测直接调它，不用等线程）。

    ★ v1.0.20（本次①）：**不传 session = 把所有登记过的窗口都轮询一遍**
    （多操作号并行时"每个窗口都要能被点出来"）；传了 session 就只轮询那一个
    （老单测/老脚本的行为逐字不变）。

    返回 True = 这一次检测到"用户手动激活"（已挪到屏幕内 + 置前 + 进入 override）。
    """
    if session is not None:
        cfg = cfg if cfg is not None else _WATCH.get("cfg")
        logger = logger if logger is not None else _WATCH.get("logger")
        rec = _watch_rec(session, cfg, logger)
        return bool(_tick_one(session, cfg or rec.get("cfg"), logger, probe, rec))
    # ---------- 多窗口：逐个轮询 ----------
    recs = _watch_registry()
    if not recs:
        legacy = _WATCH.get("session")
        if legacy is None:
            return False
        return bool(_tick_one(legacy, cfg if cfg is not None else _WATCH.get("cfg"),
                              logger if logger is not None else _WATCH.get("logger"),
                              probe, _WATCH))
    got_any = False
    for rec in recs:
        sess = rec.get("session")
        if sess is None:
            continue
        try:
            if bool(_tick_one(sess, cfg if cfg is not None else rec.get("cfg"),
                              logger if logger is not None else rec.get("logger"),
                              probe, rec)):
                got_any = True
        except Exception as exc:  # noqa: BLE001  —— 单个窗口出错绝不影响其它窗口
            _WATCH["errors"] = int(_WATCH.get("errors") or 0) + 1
            _WATCH["last_error"] = str(exc)
    return bool(got_any)


def _watchdog_loop() -> None:
    """看门狗线程主体：每 1~2 秒 tick 一次；任何异常都吞掉（绝不崩）。"""
    ev = _WATCH.get("stop")
    while True:
        try:
            if ev is not None and ev.is_set():
                return
        except Exception:  # noqa: BLE001
            return
        try:
            watchdog_tick()
        except Exception as exc:  # noqa: BLE001
            _WATCH["errors"] = int(_WATCH.get("errors") or 0) + 1
            _WATCH["last_error"] = str(exc)
        try:
            wait = watchdog_interval(_WATCH.get("cfg"))
        except Exception:  # noqa: BLE001
            wait = float(WATCHDOG_INTERVAL_DEFAULT)
        try:
            if ev is not None:
                ev.wait(wait)
            else:
                time.sleep(wait)
        except Exception:  # noqa: BLE001
            return


def start_watchdog(session, cfg=None, logger=None) -> bool:
    """★ v1.0.16：给这个浏览器会话起一个**后台看门狗**（幂等：同一个会话只起一个）。

    生产路径只在 `browser.BrowserSession.hide_window_at_start()` 里调一次
    （每个窗口一创建就起）；单测不会走到那里 → 不会有多余线程干扰。

    ★ v1.0.20（本次①）：**多窗口并行** —— 每个会话都登记成**自己的一条记录**
    （各自的 `hwnd` / `windowId` / 标题 / 统计），**共用一个后台线程**逐个轮询。
    上一版是"新窗口把旧窗口顶掉"（只保留最后一个 session），所以多操作号并行时
    只有最后一个窗口能被点出来 —— 用户报的"**全部打开还是只能打开一个**"就是这个。
    """
    if session is None:
        return False
    # ★ v1.0.28：顺手把这个窗口的 profile 登记进"本项目 profile 表" ——
    #   常驻看门狗/快捷键/按钮之后就能**按 `--user-data-dir` 精确认出**这个窗口
    #   （不再靠"矩形最近的那个"去猜）。
    try:
        register_profile(getattr(session, "_profile", "")
                         or getattr(session, "stop_profile", lambda: "")())
    except Exception:  # noqa: BLE001
        pass
    # ★ v1.0.28：只要本项目有 Chrome 窗口就**常驻**一个看门狗（空闲时也有效）
    try:
        start_forever_watchdog(cfg, logger)
    except Exception as exc:  # noqa: BLE001
        _log(logger, "debug", "常驻看门狗启动失败（忽略）：%s", exc)
    rec = _watch_rec(session, cfg, logger)
    th = _WATCH.get("thread")
    try:
        alive = th is not None and th.is_alive()
    except Exception:  # noqa: BLE001
        alive = False
    _WATCH.update({"session": session, "cfg": cfg if cfg is not None else _WATCH.get("cfg"),
                   "logger": logger if logger is not None else _WATCH.get("logger")})
    if alive:
        # 线程已经在跑 → 只是多登记了一个窗口（绝不重启线程、绝不顶掉别的窗口）
        rec["cfg"] = cfg
        rec["logger"] = logger
        if not rec.get("hwnd"):
            _claim_hwnd(session, rec, logger)
        _log(logger, "info", "窗口看门狗已在运行 → 新窗口登记进看门狗（当前共 %d 个窗口）",
             watched_windows())
        return True
    _WATCH.update({"stop": threading.Event(), "started_at": _manual_now(),
                   "window_id": None, "hwnd": None, "last_state": "", "source": "",
                   "last_error": ""})
    # ★ v1.0.16：**在自动化线程里**先把窗口句柄认下来（此刻窗口还在 20000,20000，
    #   CDP 报的 bounds 能和 HWND 的矩形对上）—— 看门狗线程里 CDP 用不了，
    #   之后所有"挪窗口/最小化"都靠这个句柄走 Win32。
    _claim_hwnd(session, rec, logger)
    thread = threading.Thread(target=_watchdog_loop, name="dsh-window-watchdog", daemon=True)
    _WATCH["thread"] = thread
    try:
        thread.start()
    except Exception as exc:  # noqa: BLE001
        _WATCH["thread"] = None
        _log(logger, "debug", "窗口看门狗线程启动失败（忽略，可用「显示浏览器窗口」按钮）：%s", exc)
        return False
    _log(logger, "info", WATCHDOG_START_TEXT, watchdog_interval(cfg))
    return True


def _claim_hwnd(session, rec, logger=None) -> None:
    """在**自动化线程里**认领这个窗口的 HWND（失败只记 debug，绝不抛）。

    ★ v1.0.21：此刻窗口还在 `20000,20000`（`--window-position`），CDP 报的 bounds
      与 Win32 枚举到的矩形能对上 → 认领最可信；认领不到就**留 None**
      （之后只走 CDP，并对"认领不到"记一条日志，方便下一轮定位）。
    """
    try:
        if not WIN32_FALLBACK or not isinstance(rec, dict):
            return
        page0 = None
        try:
            page0 = getattr(session, "page", None)
        except Exception:  # noqa: BLE001
            page0 = None
        rec["title"] = _page_title(session, page0)
        # ★ v1.0.33（任务 A ①）：记下本会话的 profile —— 认领兜底链的第 1 层
        rec["profile"] = _session_profile(session)
        # ★ v1.0.21：先问出这个浏览器的进程号 —— 认领 HWND 时"同一个进程"是最硬的证据
        #   （本机可能还开着别的 Chrome / 另一个同项目实例，窗口坐标和尺寸可能一模一样）。
        try:
            rec["pid"] = _cdp_browser_pid(session, page0, logger)
        except Exception:  # noqa: BLE001
            rec["pid"] = None
        info0 = window_info(session, page0, logger)
        try:
            if isinstance(info0, dict) and info0.get("bounds"):
                rec["last_rect"] = dict(info0.get("bounds") or {})
        except Exception:  # noqa: BLE001
            pass
        # ★ v1.0.28：**先按"本项目的 Chrome 窗口"精确认领** ——
        #   真实桌面窗口里找"同一个浏览器 PID"的那个（命令行里的 `--user-data-dir`
        #   已经证明它属于本项目）。这比"矩形最近的那个"可靠得多：本机同时开着别的
        #   Chrome / 别的同项目副本时不会认错，也不会因为"矩形对不上"就认领失败。
        # ★ v1.0.33：profile 精确匹配优先于 PID（同一个 profile 才是我们这个窗口）。
        try:
            wins = project_windows(logger)
            if rec.get("profile"):
                want_p = _norm_path(rec.get("profile"))
                same_p = [w for w in wins
                          if w.get("profile") and _norm_path(w.get("profile")) == want_p]
                if len(same_p) == 1:
                    rec["hwnd"] = same_p[0].get("hwnd")
            if not rec.get("hwnd"):
                for win in wins:
                    try:
                        same = (rec.get("pid") and win.get("pid")
                                and int(win["pid"]) == int(rec["pid"]))
                    except Exception:  # noqa: BLE001
                        same = False
                    if same:
                        rec["hwnd"] = win.get("hwnd")
                        break
        except Exception as exc:  # noqa: BLE001
            _log(logger, "debug", "按 profile 认领窗口失败（退回矩形匹配）：%s", exc)
        if not rec.get("hwnd"):
            rec["hwnd"] = _win32_find_hwnd(info0, logger, title=rec.get("title"), rec=rec,
                                           pid=rec.get("pid"),
                                           profile=rec.get("profile") or "",
                                           last_rect=rec.get("last_rect") or None)
        if rec is _WATCH:
            _WATCH["title"] = rec["title"]
            _WATCH["hwnd"] = rec["hwnd"]
        if rec.get("hwnd") is None:
            _claim_fail_log(
                rec, logger,
                "没能认领浏览器窗口句柄（hwnd=None）→ 这个窗口之后只走 CDP；"
                "CDP 也用不了时会挪不动（标题=%r，pid=%s，CDP 矩形=%s）；"
                "看门狗每 %.1f 秒会继续尝试重新认领",
                rec.get("title"), rec.get("pid"), (info0 or {}).get("bounds"),
                float(WATCHDOG_INTERVAL_DEFAULT),
            )
        else:
            _log(logger, "debug", "已认领浏览器窗口句柄 hwnd=%s（标题=%r，pid=%s）",
                 rec.get("hwnd"), rec.get("title"), rec.get("pid"))
    except Exception as exc:  # noqa: BLE001
        _log(logger, "debug", "认领窗口句柄失败（忽略，稍后再认）：%s", exc)


def stop_watchdog(session=None) -> None:
    """停掉看门狗（收尾/切会话时用；幂等）。

    ★ v1.0.20：传 `session` 只停**那一个窗口**（其它窗口照常被看门狗盯着）；
    不传 = 全部停掉（收尾/单测）。
    """
    if session is not None:
        try:
            _WATCH_SESSIONS.pop(id(session), None)
        except Exception:  # noqa: BLE001
            pass
        if _WATCH_SESSIONS:
            return                      # 还有别的窗口要盯 → 线程留着
    try:
        ev = _WATCH.get("stop")
        if ev is not None:
            ev.set()
    except Exception:  # noqa: BLE001
        pass
    _WATCH["thread"] = None
    _WATCH["session"] = None
    try:
        _WATCH_SESSIONS.clear()
    except Exception:  # noqa: BLE001
        pass


def watchdog_running() -> bool:
    """看门狗线程是不是活着（单测/报告用）。"""
    try:
        th = _WATCH.get("thread")
        return bool(th is not None and th.is_alive())
    except Exception:  # noqa: BLE001
        return False


def watchdog_info() -> dict:
    """看门狗状态快照（日志/报告/单测用）。"""
    return {
        "running": watchdog_running(),
        "windows": watched_windows(),
        "polls": int(_WATCH.get("polls") or 0),
        "detects": int(_WATCH.get("detects") or 0),
        "errors": int(_WATCH.get("errors") or 0),
        "last_state": str(_WATCH.get("last_state") or ""),
        "last_error": str(_WATCH.get("last_error") or ""),
        "source": str(_WATCH.get("source") or ""),
        "background_restored": int(_WATCH.get("background_restored") or 0),
    }


def reset_watchdog() -> None:
    """清掉看门狗统计（**单测**用；不碰线程）。"""
    _WATCH.update({"polls": 0, "detects": 0, "errors": 0, "last_state": "", "source": "",
                   "last_error": "", "background_restored": 0, "window_id": None, "hwnd": None})
    try:
        _WATCH_SESSIONS.clear()
    except Exception:  # noqa: BLE001
        pass


def live_sessions() -> list:
    """★ v1.0.16：当前**还活着**的浏览器会话列表（「显示浏览器窗口」按钮要用）。

    来源是 `register_page()` 那张"页 → 会话"表（每个窗口一建页就登记）；
    看门狗正在盯的那个会话排最前（它就是"最近在跑的那个窗口"）。

    ★ v1.0.17（紧急修复）：**「🌐 打开登录窗口」开出来的登录窗口也登记进来**
      （`register_login_session`）—— 这样"没在跑任务也能显示窗口"成立：
      点「🖥 显示浏览器窗口」也能作用于那个登录窗口。
    """
    out: list = []
    seen: set = set()
    # ★ v1.0.17：先放"登录窗口"（用户刚点出来的那个，最该被「显示浏览器窗口」认到）
    try:
        values = list(_LOGIN_SESSIONS) + list(_SESSIONS_BY_PAGE.values())
    except Exception:  # noqa: BLE001
        values = []
    for sess in values:
        if sess is None or id(sess) in seen:
            continue
        try:
            page = getattr(sess, "page", None)
            if page is not None and page.is_closed():
                continue
        except Exception:  # noqa: BLE001
            pass
        seen.add(id(sess))
        out.append(sess)
    cur = _WATCH.get("session")
    if cur is not None:
        idx = next((i for i, s in enumerate(out) if s is cur), None)
        if idx is None:
            out.insert(0, cur)
        elif idx > 0:
            out.insert(0, out.pop(idx))
    # ★ v1.0.20（本次①）：看门狗盯着的**每个窗口**都要算"运行中"
    #   （多操作号并行时「显示浏览器窗口」要一次把它们都挪出来）
    for rec in _watch_registry():
        sess = rec.get("session")
        if sess is None or any(s is sess for s in out):
            continue
        try:
            page = getattr(sess, "page", None)
            if page is not None and page.is_closed():
                continue
        except Exception:  # noqa: BLE001
            pass
        out.append(sess)
    return out


def tile_rects(count: int, screen: tuple | None = None, taskbar: int = 40) -> list:
    """★ v1.0.19（本次）①：把屏幕切成 `count` 个**互不重叠**的格子（网格排开）。

    用户口径：「多个窗口**排开摆放互不重叠**（网格/层叠，基于屏幕分辨率计算；
    例如 1920x1080 下 2 个窗口各 960x1040，3~4 个按 2x2 网格）」。

    规则（纯函数，单测直接断言）：
      · n <= 1 → 一个格子 = 老的"屏幕内居中"（`onscreen_position()`，保持老行为不变）；
      · 列数 cols = ceil(sqrt(n))、行数 rows = ceil(n / cols)；
        n=2 → 1 行 2 列（各半屏宽）；n=3/4 → 2x2；n=5/6 → 2 行 3 列；
      · 每格宽 = 屏宽 // cols、高 = (屏高 - 任务栏) // rows，左上角 = (col*格宽, row*格高)；
      · 屏幕尺寸取不到 → `_screen_size()` 的 1920x1080 兜底；格子最小 320x240。
    返回 `[(left, top, width, height), …]`，顺序 = 从左到右、从上到下。
    """
    n = max(0, int(count or 0))
    if n <= 0:
        return []
    if n == 1:
        return [tuple(int(v) for v in onscreen_position())]
    sw, sh = screen if screen is not None else _screen_size()
    try:
        sw = max(640, int(sw))
        sh = max(480, int(sh))
    except Exception:  # noqa: BLE001
        sw, sh = 1920, 1080
    import math as _math

    cols = max(1, int(_math.ceil(_math.sqrt(n))))
    rows = max(1, int(_math.ceil(float(n) / float(cols))))
    cell_w = max(320, sw // cols)
    cell_h = max(240, (sh - max(0, int(taskbar))) // rows)
    out: list = []
    for idx in range(n):
        r = idx // cols
        c = idx % cols
        left = min(max(0, c * cell_w), max(0, sw - cell_w))
        top = min(max(0, r * cell_h), max(0, sh - cell_h))
        out.append((int(left), int(top), int(cell_w), int(cell_h)))
    return out


def show_all_running_windows(logger=None, cfg=None, sessions: list | None = None) -> tuple:
    """控制台按钮「🖥 显示全部浏览器窗口」的实现。

    ★ v1.0.28（本轮·E）：**优先枚举真实桌面窗口**（按 profile / `--user-data-dir` 匹配），
      **即使没在跑任务也能列出并叫出**；桌面上一个本项目窗口都没有时，才退回老的
      `live_sessions()`（会话表）那条路 —— 两条路最终都走同一套"挪到屏幕内 + 置前 +
      manual_override（30 分钟）"。

    用户口径（v1.0.19 起没变）：多个窗口**排开摆放互不重叠**；全部置前；
    全部进入 `manual_override`；**仍然只在用户点按钮/按快捷键时才做**。

      · 没有窗口 → `(False, NO_WINDOW_TEXT)`，只记一条 warning；
      · 1 个窗口 → 与老行为一致（屏幕内居中），日志同时保留老那一行（兼容老日志核对）；
      · N 个窗口 → 按 `tile_rects()` 网格排开；
      · 任何单个窗口失败都**只记日志**，绝不影响其它窗口，也绝不抛异常。
    """
    if logger is None:
        logger = _WATCH.get("logger") or _FOREVER.get("logger")
    if cfg is None:
        cfg = _WATCH.get("cfg") or _FOREVER.get("cfg")
    # ★ v1.0.28：**真实桌面窗口优先**（没在跑任务也能叫出来）
    if sessions is None:
        try:
            ok, msg, n = show_all_project_windows(cfg=cfg, logger=logger,
                                                  source="显示浏览器窗口")
            if ok and n:
                if n == 1:
                    try:
                        got = _MANUAL.get("last_centered")
                        if got:
                            _log(logger, "info", SHOW_WINDOW_LOG,
                                 *[int(v) for v in tuple(got)[:4]])
                    except Exception:  # noqa: BLE001
                        pass
                return True, msg
        except Exception as exc:  # noqa: BLE001
            _log(logger, "debug", "按桌面窗口叫出失败（退回会话表）：%s", exc)
    live = [s for s in (sessions if sessions is not None else live_sessions()) if s is not None]
    if not live:
        _log(logger, "warning", NO_WINDOW_TEXT)
        return False, NO_WINDOW_TEXT
    rects = tile_rects(len(live))
    done = 0
    centered: list = []
    for i, sess in enumerate(live, 1):
        page = None
        try:
            page = getattr(sess, "page", None)
        except Exception:  # noqa: BLE001
            page = None
        rect = rects[i - 1] if i - 1 < len(rects) else None
        try:
            _enter_manual_override(sess, cfg, logger,
                                   reason="用户点了「显示浏览器窗口」",
                                   evidence="显示按钮", from_watchdog=False)
        except Exception as exc:  # noqa: BLE001
            _log(logger, "debug", "「显示浏览器窗口」进入手动优先失败（忽略）：%s", exc)
        moved = False
        try:
            moved = bool(move_onscreen(sess, page, logger,
                                      where=f"显示全部浏览器窗口（第 {i}/{len(live)} 个）",
                                      front=True, reason="manual", rect=rect))
        except Exception as exc:  # noqa: BLE001
            _log(logger, "debug", "挪到屏幕内失败（窗口 %d，忽略）：%s", i, exc)
        # 显式 normal（用户点名要这三步都做）+ 置前（reason 只能是 manual）
        try:
            set_window_state(sess, page, "normal", logger, where=f"显示全部浏览器窗口（第 {i} 个）")
        except Exception as exc:  # noqa: BLE001
            _log(logger, "debug", "设为 normal 失败（窗口 %d，忽略）：%s", i, exc)
        try:
            bring_window_front(sess, page, logger, where="manual")
        except Exception as exc:  # noqa: BLE001
            _log(logger, "debug", "置前失败（窗口 %d，忽略）：%s", i, exc)
        use = rect
        try:
            got = _MANUAL.get("last_centered")
            if got:
                use = tuple(int(v) for v in got)
        except Exception:  # noqa: BLE001
            use = rect
        if use:
            centered.append(tuple(int(v) for v in use))
        if moved or use:
            done += 1
        try:
            _log(logger, "info", SHOW_ONE_WINDOW_LOG, i, len(live), *[int(v) for v in (use or rect or (0, 0, 0, 0))])
        except Exception:  # noqa: BLE001
            pass
        if len(live) == 1:
            # 单窗口：保留老那一行（v1.0.16 起就有，用户以前按它核对日志）
            try:
                _log(logger, "info", SHOW_WINDOW_LOG, *[int(v) for v in (use or rect or (0, 0, 0, 0))])
            except Exception:  # noqa: BLE001
                pass
    # 总日志：用户点名要的形态
    try:
        _log(logger, "info", SHOW_ALL_WINDOW_LOG, len(live))
    except Exception:  # noqa: BLE001
        pass
    try:
        _MANUAL["last_centered_list"] = list(centered)
        if centered:
            _MANUAL["last_centered"] = centered[0]
    except Exception:  # noqa: BLE001
        pass
    msg = (SHOW_ALL_WINDOW_LOG % len(live)) if len(live) > 1 else "已把窗口挪到屏幕内并置前"
    return True, msg


def show_running_window(logger=None, session=None, cfg=None) -> tuple:
    """★ v1.0.16：控制台按钮「🖥 显示浏览器窗口」的实现（**保底手段**）。

    ★ v1.0.19（本次）①：**改成一次处理全部运行中的窗口** ——
      不传 `session` 就是"本项目所有运行中的浏览器会话"（多操作号并行时每个号一个窗口），
      网格排开 + 全部置前 + 全部进 `manual_override`；没有窗口 → `NO_WINDOW_TEXT`。
      传了 `session`（老调用 / 单测）就只处理那一个，走老的单窗口行为。

    返回 `(ok, 说明文案)`；任何失败都只记日志，**绝不抛异常**。
    """
    if session is None:
        return show_all_running_windows(logger=logger, cfg=cfg)
    return show_all_running_windows(logger=logger, cfg=cfg, sessions=[session])


# ==========================================================
#  ★ v1.0.17（紧急修复）：**登录必须看得见** —— login 可见模式
# ==========================================================
# 用户原话（本次·紧急）：
#   「我需要**打开浏览器的窗口**啊，**窗口打不开我连登录账号都不可以**，你快点改啊！」
#
# 根因（上一版把登录路径也一起藏了）：
#   ① 任务运行时若未登录，登录页/二维码在**离屏/最小化**的窗口里打开 → 你根本看不到；
#   ② 顶部「🖥 显示浏览器窗口」只在**有运行中会话**时有用，没跑任务时点它没窗口可显示。
#
# 本次三条（写死，单测锁死）：
#   ① **需要登录**（未登录 / 出现登录页 / 二维码 / 短信验证码）→ 立刻
#      `move_onscreen` + `bring_window_front(reason="login")`（"login" 已进
#      `FOREGROUND_WHITELIST`，与 "captcha" 并列），进入**login 可见模式**；
#   ② login 可见模式期间：`enforce_minimized` / `move_offscreen` / `enforce_offscreen` /
#      看门狗 **一律跳过（零 CDP）** → 登录完成前绝不再最小化 / 挪走；
#      登录成功 → `exit_login_visible()` → `_restore_background_mode` 回后台；
#      等待登录**最长 `browser.login_visible_seconds`（默认 300 秒 = 5 分钟）**，
#      超时后**保持窗口可见**（不再偷偷藏起来），由你决定；
#   ③ 顶部「🌐 打开登录窗口」按钮（不需要任务在跑）：有运行中的窗口 → 挪出来置前；
#      没有 → 用**该账号自己的 profile** 启动一个**可见**窗口打开 douyin.com；
#      该窗口登记进 `live_sessions()`（「🖥 显示浏览器窗口」也认它）。
DEFAULT_LOGIN_VISIBLE_SECONDS = 300.0
#: 「🌐 打开登录窗口」默认打开的地址
LOGIN_URL = "https://www.douyin.com/"
#: 没有任何选中/可用账号时的提示文案（用户点名要这一句）
NO_ACCOUNT_TEXT = "请先在操作账号库选择一个账号"

#: 用户点名要能在日志里核对的形态（逐字）
LOGIN_VISIBLE_ONSCREEN_LOG = "需要登录 → 已把窗口挪到屏幕内并置前（%d,%d,%d,%d，reason=login）"
LOGIN_VISIBLE_WAIT_LOG = "等待扫码登录中…（窗口保持可见，最长 %d 分钟）"
LOGIN_VISIBLE_TIMEOUT_LOG = ("等待登录超时（%d 秒）→ 窗口**保持可见**、不再自动藏起来"
                             "（什么时候关由你决定）")
LOGIN_BACK_TEXT = "检测到已登录 → 回到后台运行模式"
LOGIN_KEEP_OPEN_TEXT = "检测到已登录 → 登录窗口保持打开（你可手动关闭）"
LOGIN_VISIBLE_SKIP_TEXT = "login_visible 生效中 → 跳过自动收纳（%s）"
LOGIN_WINDOW_START_LOG = "用户点了「打开登录窗口」→ 账号「%s」：启动可见窗口（profile=%s）"
LOGIN_WINDOW_REUSE_LOG = ("用户点了「打开登录窗口」→ 账号「%s」：复用正在运行的那个窗口，"
                          "已挪到屏幕内并置前")
LOGIN_WINDOW_OPEN_LOG = "登录窗口已打开，请在窗口里扫码登录"
LOGIN_ALREADY_LOGGED_LOG = "该账号已是登录状态（仍然按你的要求打开了窗口）"

#: login 可见模式状态（进程级；一次只有一个登录窗口）
_LOGIN: dict = {
    "active": False,
    "since": 0.0,           # 进入 login 可见模式的时间（超时从这里算）
    "timed_out": False,     # 是否已经超时（超时后仍然**保持可见**）
    "session": None,
    "cfg": None,
    "logger": None,
    "keep_open": False,     # 这个窗口是"用户点按钮自己开的" → 登录后也保持打开
    "where": "",
    "onscreen_calls": 0,    # 真正把窗口挪到屏幕内的次数（单测断言用）
    "skips": 0,             # 因 login 可见模式跳过自动收纳的次数（单测断言用）
}

#: ★ v1.0.17：**登录窗口**（用户点「🌐 打开登录窗口」开出来的）单独登记一份 ——
#:   `live_sessions()` 会带上它们，所以"没在跑任务也能显示窗口"成立。
_LOGIN_SESSIONS: list = []


def login_visible_seconds(cfg) -> float:
    """配置项 `browser.login_visible_seconds`（默认 300 秒 = 5 分钟）。"""
    try:
        raw = getattr(getattr(cfg, "browser", None), "login_visible_seconds", None)
    except Exception:  # noqa: BLE001
        raw = None
    if raw is None:
        return float(DEFAULT_LOGIN_VISIBLE_SECONDS)
    try:
        val = float(raw)
    except Exception:  # noqa: BLE001
        return float(DEFAULT_LOGIN_VISIBLE_SECONDS)
    return val if val > 0 else float(DEFAULT_LOGIN_VISIBLE_SECONDS)


def login_visible_active(cfg=None) -> bool:
    """现在是不是 **login 可见模式**（需要登录 → 窗口必须留在屏幕上）。

    超时（默认 5 分钟）到了会记一条日志，但**仍然返回 True**：
    用户口径是"超时后保持窗口可见、不要偷偷藏起来"，由他来关。
    """
    if not bool(_LOGIN.get("active")):
        return False
    if bool(_LOGIN.get("timed_out")):
        return True
    secs = login_visible_seconds(cfg if cfg is not None else _LOGIN.get("cfg"))
    try:
        elapsed = _manual_now() - float(_LOGIN.get("since") or 0.0)
    except Exception:  # noqa: BLE001
        return True
    if elapsed >= secs:
        _LOGIN["timed_out"] = True
        try:
            _log(_LOGIN.get("logger"), "warning", LOGIN_VISIBLE_TIMEOUT_LOG, int(secs))
        except Exception:  # noqa: BLE001
            pass
    return True


def login_visible_info() -> dict:
    """login 可见模式的状态快照（日志 / 报告 / 单测用；永远是拷贝）。"""
    return {
        "active": bool(_LOGIN.get("active")),
        "timed_out": bool(_LOGIN.get("timed_out")),
        "since": float(_LOGIN.get("since") or 0.0),
        "keep_open": bool(_LOGIN.get("keep_open")),
        "session": _LOGIN.get("session"),
        "onscreen_calls": int(_LOGIN.get("onscreen_calls") or 0),
        "skips": int(_LOGIN.get("skips") or 0),
        "login_sessions": len(_LOGIN_SESSIONS),
    }


def reset_login_visible() -> None:
    """清掉 login 可见模式的状态（**单测**用；不动 _LOGIN_SESSIONS）。"""
    _LOGIN.update({"active": False, "since": 0.0, "timed_out": False, "session": None,
                   "cfg": None, "logger": None, "keep_open": False, "where": "",
                   "onscreen_calls": 0, "skips": 0})


def register_login_session(session) -> bool:
    """★ v1.0.17：把"登录窗口"登记进 `live_sessions()`（幂等）。"""
    try:
        if session is None:
            return False
        if not any(s is session for s in _LOGIN_SESSIONS):
            _LOGIN_SESSIONS.append(session)
        page = getattr(session, "page", None)
        if page is not None:
            register_page(page, session)
        return True
    except Exception:  # noqa: BLE001
        return False


def clear_login_sessions() -> None:
    """清掉登记过的登录窗口（收尾 / 单测用）。"""
    _LOGIN_SESSIONS.clear()


def enter_login_visible(session=None, logger=None, cfg=None, where: str = "",
                        keep_open: bool = False) -> bool:
    """进入 **login 可见模式**：把窗口挪到屏幕内 + normal + 置前（reason="login"），
    并且在登录完成前**绝不再最小化 / 挪走**。

    返回 True = 窗口现在就"应该"在屏幕内（CDP 成功或已按计划矩形挪过）。
    任何失败都只记日志、返回 False（**绝不抛异常**）。
    """
    _LOGIN.update({
        "active": True,
        "since": _manual_now(),
        "timed_out": False,
        "session": session if session is not None else _LOGIN.get("session"),
        "cfg": cfg if cfg is not None else _LOGIN.get("cfg"),
        "logger": logger if logger is not None else _LOGIN.get("logger"),
        "keep_open": bool(keep_open),
        "where": str(where or ""),
    })
    if session is not None:
        register_login_session(session)
    page = None
    try:
        page = getattr(session, "page", None)
    except Exception:  # noqa: BLE001
        page = None
    ok = False
    if session is not None:
        try:
            ok = bool(move_onscreen(session, page, logger,
                                    where=str(where or "需要登录"), front=True,
                                    reason="login"))
        except Exception as exc:  # noqa: BLE001
            _log(logger, "debug", "登录时把窗口挪到屏幕内失败（忽略）：%s", exc)
    rect = _MANUAL.get("last_centered") or onscreen_position()
    try:
        x, y, w, h = (int(v) for v in rect)
    except Exception:  # noqa: BLE001
        x, y, w, h = 0, 0, 0, 0
    _LOGIN["onscreen_calls"] = int(_LOGIN.get("onscreen_calls") or 0) + 1
    _log(logger, "info", LOGIN_VISIBLE_ONSCREEN_LOG, x, y, w, h)
    try:
        minutes = max(1, int(round(login_visible_seconds(
            cfg if cfg is not None else _LOGIN.get("cfg")) / 60.0)))
    except Exception:  # noqa: BLE001
        minutes = 5
    _log(logger, "info", LOGIN_VISIBLE_WAIT_LOG, minutes)
    return bool(ok or session is not None)


def exit_login_visible(session=None, cfg=None, logger=None, why: str = "登录成功") -> bool:
    """退出 login 可见模式：**登录成功 → 回到后台运行模式**（重新最小化 + 挪回屏幕外）。

    例外：`keep_open=True`（用户点「🌐 打开登录窗口」自己开的那个窗口）→ 只记一条
    `检测到已登录 → 登录窗口保持打开（你可手动关闭）`，**不**把它收回去。
    """
    keep_open = bool(_LOGIN.get("keep_open"))
    sess = session if session is not None else _LOGIN.get("session")
    cfg2 = cfg if cfg is not None else _LOGIN.get("cfg")
    logger2 = logger if logger is not None else _LOGIN.get("logger")
    _LOGIN.update({"active": False, "timed_out": False, "keep_open": False})
    if keep_open:
        _log(logger2, "info", LOGIN_KEEP_OPEN_TEXT)
        return False
    # ★ 登录成功 → 真的回到后台模式：先把"手动优先"的闸松开（否则 _restore_background_mode 直接返回）
    _MANUAL["active"] = False
    _MANUAL["from_watchdog"] = False
    if sess is None:
        _log(logger2, "info", LOGIN_BACK_TEXT)
        return False
    try:
        ok = bool(_restore_background_mode(sess, cfg2, logger2, why=LOGIN_BACK_TEXT))
    except Exception as exc:  # noqa: BLE001
        _log(logger2, "debug", "回到后台模式失败（忽略）：%s", exc)
        ok = False
    # ★ v1.0.17 真机实测补漏：给最小化的窗口设 bounds 时 Chromium 会顺手把它恢复成 normal，
    #   看门狗下一秒读到 normal 就会当成"用户点了窗口"→ 又把窗口挪回屏幕内（我们刚收回去的
    #   窗口又弹出来了）。所以这里明确标记"这一次的 normal 是我们自己弄的"，
    #   并且把"上一次看到的状态"写成 normal —— 下次真变 normal（你新点的那次）仍会被识别。
    _MANUAL["self_normal"] = True
    _MANUAL["was_normal"] = True
    _MANUAL["last_seen_state"] = "normal"
    return ok


def _account_label(account) -> str:
    """账号显示名（拿不到就退回 id；都没有 → 「未命名账号」）。"""
    for attr in ("display_name",):
        try:
            fn = getattr(account, attr, None)
            name = str(fn() if callable(fn) else "").strip()
            if name:
                return name
        except Exception:  # noqa: BLE001
            continue
    try:
        return str(getattr(account, "id", "") or "").strip() or "未命名账号"
    except Exception:  # noqa: BLE001
        return "未命名账号"


def _account_profile(account) -> str:
    """账号自己的 profile 目录（拿不到返回空串）。"""
    try:
        return str(account.profile_dir)
    except Exception:  # noqa: BLE001
        return ""


def _account_maybe_logged_in(account) -> bool:
    """这个账号**看起来**已经是登录状态吗（只看便宜的证据，失败一律 False）。

    判据：profile 目录存在 且 没有「登录已失效」标记。
    """
    if not _account_profile(account):
        return False
    try:
        fn = getattr(account, "is_login_expired", None)
        if callable(fn) and bool(fn()):
            return False
    except Exception:  # noqa: BLE001
        pass
    try:
        return bool(Path(_account_profile(account)).exists())
    except Exception:  # noqa: BLE001
        return False


def _launch_login_window(account=None, cfg=None, logger=None, url: str = ""):
    """★ v1.0.17：用**这个账号自己的 profile** 启动一个**可见**的浏览器窗口。

    · `browser.offscreen_start = False` —— 不留屏幕外（用户主动要求看得见）；
    · `browser.keep_minimized = False` —— 不最小化；
    · 打开 `https://www.douyin.com/`，让你**直接扫码/登录**。

    任何失败都抛给调用方（`open_login_window` 会兜住并返回"失败"文案）。
    """
    from .browser import BrowserSession
    from .config import Config

    # ⚠ 一定要**重新读一份配置**：绝不能在调用方（控制台）那份 cfg 上改成
    #   "不离屏 / 不最小化"，否则会把后面的任务也带跑偏。
    run_cfg = None
    if cfg is not None:
        try:
            run_cfg = Config.load(getattr(cfg, "source_path", None))
        except Exception:  # noqa: BLE001
            run_cfg = None
    if run_cfg is None:
        run_cfg = Config.load()
    profile = _account_profile(account)
    if profile:
        run_cfg.browser.user_data_dir = profile
    run_cfg.browser.offscreen_start = False
    run_cfg.browser.keep_minimized = False
    sess = BrowserSession(run_cfg, logger)
    sess.start()
    page = getattr(sess, "page", None)
    target = str(url or LOGIN_URL)
    if page is not None and target:
        try:
            page.goto(target, wait_until="domcontentloaded")
        except Exception as exc:  # noqa: BLE001
            _log(logger, "debug", "登录窗口打开 %s 出错（忽略）：%s", target, exc)
    return sess


def open_login_window(account=None, cfg=None, logger=None, launcher=None,
                      url: str = "") -> tuple:
    """★ v1.0.17：控制台顶部「🌐 打开登录窗口」按钮的实现（**不受"不自动弹窗"限制**）。

    行为（用户口径，逐条）：
      ① 账号已有**运行中的窗口** → 挪到屏幕内 + normal + 置前 + 进 login 可见模式；
      ② 没有运行中的窗口 → 用**该账号自己的 profile 启动一个可见窗口**并打开
         `https://www.douyin.com/`，窗口保持可见（直到你手动关闭或登录成功）；
      ③ **没有任何选中/可用账号** → 返回 `(False, "请先在操作账号库选择一个账号")`；
      ④ 账号已经是登录状态 → 也照常打开窗口，日志说明
         `该账号已是登录状态（仍然按你的要求打开了窗口）`。

    返回 `(ok, 说明文案)`；任何失败都只记日志、**绝不抛异常**（不会把界面搞崩）。
    """
    if account is None:
        _log(logger, "warning", NO_ACCOUNT_TEXT)
        return False, NO_ACCOUNT_TEXT
    name = _account_label(account)
    if launcher is None:
        launcher = _launch_login_window
    # ① 已有运行中的窗口 → 复用（绝不新开一个）
    sess = None
    try:
        live = live_sessions()
        sess = live[0] if live else None
    except Exception:  # noqa: BLE001
        sess = None
    already = _account_maybe_logged_in(account)
    if sess is not None:
        _log(logger, "info", LOGIN_WINDOW_REUSE_LOG, name)
        try:
            ok = bool(enter_login_visible(sess, logger, cfg,
                                          where="用户点了「打开登录窗口」", keep_open=False))
        except Exception as exc:  # noqa: BLE001
            _log(logger, "debug", "把运行中的窗口挪到屏幕内失败（忽略）：%s", exc)
            ok = False
        if already:
            _log(logger, "info", LOGIN_ALREADY_LOGGED_LOG)
        _log(logger, "info", LOGIN_WINDOW_OPEN_LOG)
        if not ok:
            return False, "没能把运行中的窗口挪到屏幕内（可以再点「🖥 显示浏览器窗口」试试）"
        return True, f"已把「{name}」的窗口挪到屏幕内并置前，请在窗口里扫码登录"
    # ② 没有运行中的窗口 → 为该账号启动一个**可见**窗口（它自己的 profile）
    profile = _account_profile(account)
    _log(logger, "info", LOGIN_WINDOW_START_LOG, name, profile)
    try:
        enter_login_visible(None, logger, cfg, where="打开登录窗口", keep_open=True)
    except Exception:  # noqa: BLE001
        pass
    try:
        sess = launcher(account=account, cfg=cfg, logger=logger, url=str(url or LOGIN_URL))
    except Exception as exc:  # noqa: BLE001
        _log(logger, "error", "启动登录窗口失败：%s", exc)
        reset_login_visible()
        return False, f"启动登录窗口失败：{exc}"
    if sess is None:
        _log(logger, "error", "启动登录窗口失败：没有拿到浏览器会话")
        reset_login_visible()
        return False, "启动登录窗口失败：没能打开浏览器窗口"
    register_login_session(sess)
    try:
        ok = bool(enter_login_visible(sess, logger, cfg, where="打开登录窗口", keep_open=True))
    except Exception as exc:  # noqa: BLE001
        _log(logger, "debug", "登录窗口挪到屏幕内失败（忽略）：%s", exc)
        ok = True
    if already:
        _log(logger, "info", LOGIN_ALREADY_LOGGED_LOG)
    _log(logger, "info", LOGIN_WINDOW_OPEN_LOG)
    return bool(ok), f"已打开「{name}」的登录窗口，请在窗口里扫码登录"


# ==========================================================
#  ★ v1.0.32（本轮·唯一需求）：**按账号唤出窗口**（控制台那个可点标识的唯一入口）
# ==========================================================
# 用户原话：
#   「开多个窗口时会弹出多个验证码，控制台也有多个账号显示需要验证码，但**我看不到具体
#    哪个账号对应哪个窗口**。希望在控制台**那个"需要验证码"的标识可以点击**，点它**直接
#    打开那个账号的窗口**去填验证码，这样就能分清哪个账号对应哪个窗口。」
#
# 已确认的 4 条口径（写死；单测 `tools/_t390_v1032_captcha_open.py` 逐条锁死）：
#   ① 这个账号**没有运行中的窗口** → 自动为它启动一个**可见**窗口（用它自己的 profile）
#      并打开验证码页（已知验证码页 URL 就用它，否则 `https://www.douyin.com/`）；
#   ② 标识做成可点样式（控制台 `⚠ 需要验证码（点击打开窗口）`，手型光标）；
#   ③ 点开后窗口**挪到屏幕中间 + 置前 + 进入 30 分钟"不自动收纳"**；
#   ④ 点标识后**自动关掉右下角那个验证码小弹窗**（避免重复提醒）。
#
# 本模块只负责"找窗口 / 叫出来 / 开出来"；Tk 控件与小弹窗的关闭在 `app.py`
# （`_on_captcha_badge_click` / `_dismiss_captcha_popup_for`），调度器在 `captcha_popup.py`。
SHOW_FOR_ACCOUNT_FOUND_LOG = "按账号唤出窗口：account=%s → 找到 hwnd=%s（来源=%s）"
SHOW_FOR_ACCOUNT_START_LOG = "该账号没有运行中的窗口 → 已为它启动可见窗口（profile=%s）"
SHOW_FOR_ACCOUNT_OK_LOG = ("已按账号唤出窗口：account=%s（来源=%s）→ 已挪到屏幕中间 + 置前 + "
                           "验证码可见窗口期（%d 分钟内不自动收纳）")
SHOW_FOR_ACCOUNT_FAIL_LOG = "按账号唤出窗口失败：account=%s（%s）→ 只记日志，不影响任何任务"
#: 这次"让窗口显示"的理由（过 `may_show()` 白名单时用的就是 captcha）
SHOW_FOR_ACCOUNT_REASON = "控制台点了「需要验证码（点击打开窗口）」"
#: 账号 profile 的目录名（与 `accounts_store.ACCOUNTS_DIRNAME` 保持一致）
ACCOUNTS_DIRNAME = "accounts"


def account_profile_path(account_id, cfg=None) -> str:
    """★ v1.0.32：账号自己的 profile 目录 `accounts/<账号id>/profile`（拿不到返回空串）。

    `cfg` 有 `abspath()` 就用它（打包/临时目录/单测都跟着 cfg 走），否则用项目根目录。
    """
    aid = str(account_id or "").strip().strip('"').strip("'")
    if not aid or "/" in aid or "\\" in aid:
        return ""
    base = None
    if cfg is not None:
        try:
            base = Path(cfg.abspath(ACCOUNTS_DIRNAME))
        except Exception:  # noqa: BLE001
            base = None
    if base is None:
        base = project_root_dir() / ACCOUNTS_DIRNAME
    try:
        return str(Path(base) / aid / "profile")
    except Exception:  # noqa: BLE001
        return ""


def account_of_profile(profile) -> str:
    """★ v1.0.32：从 profile 路径里抠出账号 id（`…\\accounts\\<id>\\profile` → `<id>`）。

    对不上这个形状就返回空串（**绝不猜**：宁可认不出来，也不对着别的窗口乱动）。
    """
    try:
        text = str(profile or "").replace("\\", "/")
        parts = [p for p in text.split("/") if p]
    except Exception:  # noqa: BLE001
        return ""
    if len(parts) >= 3 and parts[-1].lower() == "profile" and parts[-3].lower() == ACCOUNTS_DIRNAME:
        return parts[-2]
    return ""


def _session_account_id(session) -> str:
    """★ v1.0.32：这个浏览器会话属于哪个账号 id（拿不到返回空串）。

    判据顺序（都是"现成的、便宜的"证据）：`_stop_label`（= `browser.artifact_tag` = 账号 id）
    → `session.cfg.browser.artifact_tag` → `session._profile` 路径里的 `accounts/<id>/profile`。
    """
    if session is None:
        return ""
    try:
        tag = str(getattr(session, "_stop_label", "") or "").strip()
        if tag:
            return tag
    except Exception:  # noqa: BLE001
        pass
    try:
        cfg = getattr(session, "cfg", None)
        tag = str(getattr(getattr(cfg, "browser", None), "artifact_tag", "") or "").strip()
        if tag:
            return tag
    except Exception:  # noqa: BLE001
        pass
    try:
        return account_of_profile(getattr(session, "_profile", "") or "")
    except Exception:  # noqa: BLE001
        return ""


def _session_for_account(account_id):
    """★ v1.0.32：按 account_id 找这个账号**还活着**的浏览器会话（窗口池 + 页面登记表都看）。"""
    aid = str(account_id or "").strip()
    if not aid:
        return None
    cands: list = []
    try:
        cands.extend(live_sessions())
    except Exception:  # noqa: BLE001
        pass
    try:
        from .session_reuse import pooled_sessions

        cands.extend(pooled_sessions())
    except Exception as exc:  # noqa: BLE001
        _log(None, "debug", "按账号找会话：窗口池不可用（忽略）：%s", exc)
    seen: set = set()
    for sess in cands:
        if sess is None or id(sess) in seen:
            continue
        seen.add(id(sess))
        try:
            if _session_account_id(sess) == aid:
                return sess
        except Exception:  # noqa: BLE001
            continue
    return None


def _window_for_profile(profile, logger=None):
    """★ v1.0.32：按 `--user-data-dir` **精确匹配**一个真实桌面窗口（对不上返回 None）。"""
    want = _norm_path(profile)
    if not want:
        return None
    try:
        wins = project_windows(logger)
    except Exception as exc:  # noqa: BLE001
        _log(logger, "debug", "按 profile 枚举桌面窗口失败（忽略）：%s", exc)
        return None
    for win in wins or []:
        try:
            if _norm_path((win or {}).get("profile")) == want:
                return win
        except Exception:  # noqa: BLE001
            continue
    return None


def _captcha_url_of(session) -> str:
    """★ v1.0.32：这个会话**已知的验证码页 URL**（有就用它，没有返回空串）。"""
    try:
        page = getattr(session, "captcha_page", None)
        if page is not None:
            return str(getattr(page, "url", "") or "")
    except Exception:  # noqa: BLE001
        pass
    return ""


def _override_minutes(cfg, logger=None) -> int:
    """手动优先还有多少分钟（`browser.manual_override_seconds`，下限 30 分钟）。"""
    secs = manual_override_seconds(cfg, logger)
    try:
        return max(1, int(round(secs / 60.0))) if secs > 0 else 0
    except Exception:  # noqa: BLE001
        return 30


class _ProfileAccount:
    """★ v1.0.32：只带 `id` + `profile_dir` 的极简账号壳（给 `_launch_login_window` 用）。

    为什么需要它：按账号唤出窗口时手上只有 `account_id` 和 profile 路径（可能没有账号对象），
    而 `_launch_login_window()` 只认 `account.profile_dir` —— 用它对接，
    **复用**已有的"用指定 profile 启动可见窗口"那套（不另写一套启动逻辑）。
    """

    def __init__(self, account_id, profile) -> None:
        self.id = str(account_id or "")
        self._profile = str(profile or "")

    @property
    def profile_dir(self):
        return Path(self._profile)

    def display_name(self) -> str:
        return self.id or "未命名账号"


def _reveal_found_window(account_id, session, page, win, hwnd, cfg, logger) -> bool:
    """★ v1.0.32：**已经找到**窗口 → 过白名单 → 居中 + 置前 + 30 分钟手动优先 + 验证码可见期。

    · 有会话（能发 CDP）→ `move_onscreen(reason="captcha")` → `bring_window_front(reason="captcha")`
      → `_enter_manual_override(move=False)`（状态/日志，不再重复挪）；
    · 只有桌面窗口（没有会话）→ 纯 Win32 的 `_enter_manual_override_desktop(visible_reason="captcha")`。
    返回 True = 至少"居中"或"置前"有一个真的成功了。
    """
    if not may_show("captcha", logger):
        return False
    if session is not None:
        moved = False
        try:
            moved = bool(move_onscreen(session, page, logger,
                                       where=f"按账号唤出窗口（account={account_id}）",
                                       front=False, reason="captcha"))
        except Exception as exc:  # noqa: BLE001
            _log(logger, "debug", "按账号唤出窗口：挪到屏幕中间失败（忽略）：%s", exc)
        front = False
        try:
            front = bool(bring_window_front(session, page, logger, where="captcha", hwnd=hwnd))
        except Exception as exc:  # noqa: BLE001
            _log(logger, "debug", "按账号唤出窗口：置前失败（忽略）：%s", exc)
        try:
            note_captcha_visible(logger=logger)
        except Exception as exc:  # noqa: BLE001
            _log(logger, "debug", "按账号唤出窗口：进入验证码可见窗口期失败（忽略）：%s", exc)
        try:
            _enter_manual_override(session, cfg, logger, reason=SHOW_FOR_ACCOUNT_REASON,
                                   evidence=f"按账号唤出窗口（account={account_id}）", move=False)
        except Exception as exc:  # noqa: BLE001
            _log(logger, "debug", "按账号唤出窗口：进入手动优先失败（忽略）：%s", exc)
        return bool(moved or front)
    ok = False
    try:
        ok = bool(_enter_manual_override_desktop(
            win, cfg, logger, reason=SHOW_FOR_ACCOUNT_REASON,
            evidence=f"按账号唤出窗口（account={account_id}，桌面窗口）",
            rect=onscreen_position(), visible_reason="captcha"))
    except Exception as exc:  # noqa: BLE001
        _log(logger, "debug", "按账号唤出窗口（桌面窗口）失败（忽略）：%s", exc)
        ok = False
    try:
        note_captcha_visible(logger=logger)
    except Exception as exc:  # noqa: BLE001
        _log(logger, "debug", "按账号唤出窗口：进入验证码可见窗口期失败（忽略）：%s", exc)
    return bool(ok)


def show_window_for_account(account_id, cfg=None, logger=None, url: str = "",
                            captcha_url: str = "", launcher=None) -> bool:
    """★ v1.0.32：**按账号唤出它的浏览器窗口**（控制台「⚠ 需要验证码（点击打开窗口）」的唯一入口）。

    用户原话：「……希望控制台那个"需要验证码"的标识可以点击，点它**直接打开那个账号的窗口**
    去填验证码，这样就能分清哪个账号对应哪个窗口。」

    步骤（用户已确认的 4 条口径，逐条落地）：
      ① **先按"会话登记"找**：`live_sessions()` + `session_reuse.pooled_sessions()`，
         `_stop_label` / `browser.artifact_tag` / profile 路径 能对上这个 account_id 就算；
      ② **再按 profile 路径**匹配真实桌面窗口（`project_windows()` 的 `--user-data-dir`
         归属识别；profile = `accounts/<账号id>/profile`）；
      ③ **找到** → `may_show("captcha")` 放行 → `move_onscreen(居中)` +
         `bring_window_front(reason="captcha")` + 进入 **30 分钟** `manual_override`
         + 验证码可见窗口期（这期间**绝不自动收纳**）；
      ④ **没找到** → 用**它自己的 profile** 启动一个**可见**窗口（目录不存在就先建出来），
         打开验证码页（`captcha_url` / 已知的验证码标签页 URL / `https://www.douyin.com/`），
         窗口保持可见（同样进 manual_override + 验证码可见窗口期）；
      ⑤ 日志两条（用户点名要能逐字核对）：
         `按账号唤出窗口：account=<id> → 找到 hwnd=…（来源=session/profile）`、
         `该账号没有运行中的窗口 → 已为它启动可见窗口（profile=…）`；
      ⑥ 全程失败**只记 WARNING 并返回 False**，绝不抛异常。

    参数：
      · `account_id`：账号 id（控制台那一行就是它）；空 → 直接 False；
      · `cfg` / `logger`：不传就用常驻看门狗记着的那一份；
      · `url` / `captcha_url`：验证码页地址（`captcha_url` 优先；都没给就用 douyin 首页）；
      · `launcher`：**单测注入点**（默认 `_launch_login_window`，用它自己的 profile 开可见窗口）。

    返回 True = 这个账号的窗口现在应该在屏幕上（叫出来了或刚开出来）。
    """
    aid = str(account_id or "").strip()
    if not aid:
        _log(logger, "warning", SHOW_FOR_ACCOUNT_FAIL_LOG, "(空)", "没有 account_id")
        return False
    if logger is None:
        logger = _WATCH.get("logger") or _FOREVER.get("logger")
    if cfg is None:
        cfg = _WATCH.get("cfg") or _FOREVER.get("cfg")
    profile = account_profile_path(aid, cfg)
    # ① 会话登记（窗口池 + 页面登记表）
    try:
        sess = _session_for_account(aid)
    except Exception as exc:  # noqa: BLE001
        _log(logger, "debug", "按账号找会话失败（当没有窗口处理）：%s", exc)
        sess = None
    page = None
    hwnd = None
    win = None
    source = ""
    if sess is not None:
        try:
            page = getattr(sess, "page", None)
        except Exception:  # noqa: BLE001
            page = None
        try:
            hwnd = _hwnd_for(sess, page, logger)
        except Exception as exc:  # noqa: BLE001
            _log(logger, "debug", "按账号唤出窗口：认领 hwnd 失败（忽略）：%s", exc)
            hwnd = None
        source = "session"
    # ② profile → 真实桌面窗口
    if sess is None:
        try:
            win = _window_for_profile(profile, logger)
        except Exception as exc:  # noqa: BLE001
            _log(logger, "debug", "按账号匹配桌面窗口失败（当没有窗口处理）：%s", exc)
            win = None
        if win is not None:
            hwnd = win.get("hwnd")
            source = "profile"
    minutes = _override_minutes(cfg, logger)
    # ③ 找到了 → 居中 + 置前 + 30 分钟手动优先
    if sess is not None or win is not None:
        _log(logger, "info", SHOW_FOR_ACCOUNT_FOUND_LOG, aid,
             hwnd if hwnd is not None else "None", source)
        if _reveal_found_window(aid, sess, page, win, hwnd, cfg, logger):
            _log(logger, "info", SHOW_FOR_ACCOUNT_OK_LOG, aid, source, minutes)
            return True
        _log(logger, "warning", SHOW_FOR_ACCOUNT_FAIL_LOG, aid,
             "窗口找到了但没能挪到屏幕上（可以点任务栏把它拉出来）")
        return False
    # ④ 没有窗口 → 为该账号启动一个可见窗口（用它自己的 profile）
    target = str(captcha_url or url or "").strip()
    if not target:
        target = _captcha_url_of(sess)
    if not target:
        target = LOGIN_URL
    try:
        Path(profile).mkdir(parents=True, exist_ok=True)
    except Exception as exc:  # noqa: BLE001
        _log(logger, "debug", "创建账号 profile 目录失败（继续，浏览器会自己建）：%s", exc)
    if launcher is None:
        launcher = _launch_login_window
    try:
        sess = launcher(account=_ProfileAccount(aid, profile), cfg=cfg, logger=logger, url=target)
    except Exception as exc:  # noqa: BLE001
        _log(logger, "warning", SHOW_FOR_ACCOUNT_FAIL_LOG, aid, f"启动可见窗口失败：{exc}")
        return False
    if sess is None:
        _log(logger, "warning", SHOW_FOR_ACCOUNT_FAIL_LOG, aid, "启动可见窗口失败：没有拿到浏览器会话")
        return False
    _log(logger, "info", SHOW_FOR_ACCOUNT_START_LOG, profile)
    try:
        register_login_session(sess)
    except Exception as exc:  # noqa: BLE001
        _log(logger, "debug", "登记按账号打开的窗口失败（忽略）：%s", exc)
    page = getattr(sess, "page", None)
    if _reveal_found_window(aid, sess, page, None, None, cfg, logger):
        _log(logger, "info", SHOW_FOR_ACCOUNT_OK_LOG, aid, "新启动的可见窗口", minutes)
        return True
    # 窗口已经开出来了（`offscreen_start=False` / `keep_minimized=False`）→ 用户能直接看到它，
    # 只是"挪到屏幕中间 / 置前"这一步没成 → 记 WARNING 但**不当作失败**（窗口确实开了）。
    _log(logger, "warning", SHOW_FOR_ACCOUNT_FAIL_LOG, aid,
         "窗口已启动但没能挪到屏幕中间（可以在任务栏点它）")
    return True


def for_captcha(page_or_session, logger=None, where: str = "") -> bool:
    """**验证码专用**：把窗口恢复出来 + 拉到前台（本模块唯一允许抢焦点的路径）。

    传进来 page 或 session 都行（视频页那边只有 page，控制层那边有 session）。
    """
    session = page_or_session
    page = page_or_session
    if hasattr(page_or_session, "page") and hasattr(page_or_session, "context"):
        session = page_or_session
        page = getattr(page_or_session, "page", None)
    else:
        session = _session_of_page(page_or_session)
    if session is not None:
        restore_window(session, logger, where=where, reason="captcha")
    return bring_to_front(page, reason="captcha", logger=logger, where=where)


def for_login(page, logger=None, *, allow_restore: bool = True, cfg=None) -> bool:
    """★ v1.0.17（紧急修复）：**扫码登录路径 → 窗口必须看得见**。

    用户原话：「我需要**打开浏览器的窗口**啊，**窗口打不开我连登录账号都不可以**」。

    上一版（v1.0.12 起）把登录路径也一起藏了：`for_login(allow_restore=False)` 只写一行
    "请手动点任务栏"的日志 → 二维码在离屏/最小化的窗口里，你根本没法登录。现在改成：

      · 立刻 `move_onscreen()`（挪到屏幕内居中 + normal）+ `bring_window_front(reason="login")`
        （`"login"` 已进 `FOREGROUND_WHITELIST`，与 "captcha" 并列）；
      · 进入 **login 可见模式** → 登录完成前绝不再最小化 / 挪走；
      · 登录成功后由调用方 `exit_login_visible()` 回后台模式。

    `allow_restore=False` 仍然接受（老调用不会报错），但**不再**允许把登录窗口藏起来
    （只记一条 warning）。
    """
    session = session_of_page(page)
    if session is None:
        return False
    if not allow_restore:
        _log(logger, "warning",
             "登录路径要求窗口可见（v1.0.17 起不再允许把登录窗口藏起来）→ 仍然把窗口挪到屏幕内")
    try:
        return bool(enter_login_visible(session, logger, cfg, where="需要你扫码登录"))
    except Exception as exc:  # noqa: BLE001
        _log(logger, "debug", "登录时显示窗口失败（忽略）：%s", exc)
        return False


#: page → session 的登记表（video.py 只有 page，需要靠它找回窗口会话）
_SESSIONS_BY_PAGE: dict[int, object] = {}


def register_page(page, session) -> None:
    """把"这个页面属于哪个浏览器会话"记下来（验证码恢复窗口时要用）。"""
    try:
        if page is not None and session is not None:
            _SESSIONS_BY_PAGE[id(page)] = session
    except Exception:  # noqa: BLE001
        pass


def _session_of_page(page):
    try:
        return _SESSIONS_BY_PAGE.get(id(page))
    except Exception:  # noqa: BLE001
        return None


def session_of_page(page, context=None):
    """先查登记表；查不到就用 context 反查（并行时每个账号一个 context）。"""
    s = _session_of_page(page)
    if s is not None:
        return s
    if context is None:
        return None
    try:
        from .session_reuse import session_for_context
        return session_for_context(context)
    except Exception:  # noqa: BLE001
        return None


# ==========================================================
#  ④ 顺手压掉 Chrome 的"恢复页面 / 未正常关闭"气泡
# ==========================================================
#: 启动参数里已经带上这几个（见 browser.BrowserSession.start 的 args）：
#:   --hide-crash-restore-bubble / --disable-session-crashed-bubble
#:   --no-default-browser-check   / --no-first-run
#: 这里再把 profile 里的退出状态写成"正常退出"，双保险。
CLEAN_EXIT_FLAGS = ("exit_type", "exited_cleanly")


def mark_clean_exit(profile_dir, logger=None) -> bool:
    """把 profile 的 `Preferences` 写成"正常退出"（下次启动不弹"恢复页面"气泡）。

    只改 `exit_type` / `exited_cleanly` 这两个键，别的原样保留；
    读不到 / 写不进去都只记日志（**绝不影响**收尾）。
    """
    try:
        base = Path(str(profile_dir))
    except Exception:  # noqa: BLE001
        return False
    if not base:
        return False
    done = False
    for rel in ("Default/Preferences", "Preferences"):
        path = base / rel
        try:
            if not path.exists():
                continue
            raw = path.read_text(encoding="utf-8", errors="replace")
            data = json.loads(raw) if raw.strip() else {}
            if not isinstance(data, dict):
                continue
            profile = data.setdefault("profile", {})
            if not isinstance(profile, dict):
                continue
            profile["exit_type"] = "Normal"
            profile["exited_cleanly"] = True
            tmp = path.with_suffix(".tmp-focus")
            tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            tmp.replace(path)
            done = True
        except Exception as exc:  # noqa: BLE001
            _log(logger, "debug", "写正常退出标记失败（%s，忽略）：%s", rel, exc)
    if done:
        _log(logger, "debug", "已把 profile 的退出状态写成正常退出（下次启动不会弹「恢复页面」气泡）")
    return done


# ==========================================================
#  ★ v1.0.28（本轮·核心）：**真实桌面窗口层**
# ==========================================================
# 用户原话：「对于屏幕底下那一栏（**任务栏**）的项目，我**还是无法点击打开窗口**，
#   你**锁得太死了**，请让我可以打开屏幕栏底下被锁着的窗口。」
#
# 上一版为什么还是点不开（本轮按此重做）：
#   ① 识别窗口靠"CDP 矩形 ↔ Win32 矩形最近的那个"猜 —— 本机同时开着别的 Chrome /
#      别的同项目副本（真机上有 `Desktop\3` 这种），**猜不准就不认领**（hwnd=None）→
#      看门狗线程里 CDP 又用不了（跨线程 greenlet 报错）→ 压根**读不到窗口状态** →
#      于是"点了任务栏它也不动"；
#   ② 看门狗**只在有会话（跑任务）时**才起；空闲时你点窗口没人管；
#   ③ 窗口被挪到 `20000,20000`（离屏）当"隐藏"，还原也在离屏 → 屏幕上看不见。
#
# 本轮改成（不再靠猜）：
#   · 用 **`--user-data-dir` 命令行**精确认出"本项目的 Chrome 窗口"（读 PEB，不依赖 psutil）；
#   · 一个**常驻**后台线程每 1.5 秒枚举一次桌面窗口（没有窗口就空转，开销极低）；
#   · 发现某窗口从 `minimized` 变成 `normal/maximized`（= 你点了任务栏）→
#     **1~2 秒内**挪到屏幕内 + 置前 + 进入 manual_override（30 分钟不自动收纳）；
#   · 后台 = **只最小化**（`ShowWindow(SW_MINIMIZE)` / CDP minimized），**绝不隐藏**。
#: 用户点名要的那一行日志（逐字）：任务栏点击检测
TASKBAR_CLICK_LOG = "任务栏点击检测：hwnd=%s state=%s → 已把窗口挪到屏幕内（%d,%d,%d,%d）"
#: 常驻看门狗启动/停止
FOREVER_WATCHDOG_START_TEXT = ("窗口看门狗已启动（常驻）：每 %.1f 秒枚举一次本项目的 Chrome 窗口"
                               "（没有窗口时只空转；你点任务栏 1~2 秒内窗口就会出现在屏幕内）")
FOREVER_WATCHDOG_STOP_TEXT = "窗口看门狗已停止"
#: 判"这是用户点的"用的空闲阈值（秒）：任务栏点击前必然刚有键鼠输入
USER_CLICK_IDLE_SECONDS = 10.0
#: 我们自己刚动过的窗口在这段时间内**不做"用户点击"判定**（避免自己触发自己）
SELF_QUIET_SECONDS = 4.0
#: 窗口命令行缓存的存活时间（秒）—— PID 复用兜底
CMDLINE_CACHE_SECONDS = 120.0
#: 本项目的 profile（显式登记；来自 BrowserSession._profile）
_PROFILE_HINTS: set = set()
#: pid → (命令行, 读到的时刻)
_CMDLINE_CACHE: dict = {}
#: 常驻看门狗状态（单测直接读）
_FOREVER: dict = {
    "thread": None,
    "stop": None,
    "cfg": None,
    "logger": None,
    "polls": 0,
    "idle_polls": 0,          # 没有窗口、空转的次数
    "detects": 0,             # 检测到"用户点了任务栏"的次数
    "pulled": 0,              # 被挪到屏幕内的窗口数
    "errors": 0,
    "last_error": "",
    "started_at": 0.0,
    "states": {},             # hwnd → 上一次读到的状态
    "quiet": {},              # hwnd → 我们刚动过它的截止时刻
    "last_windows": 0,        # 最近一次枚举到的本项目窗口数
}


def project_root_dir() -> Path:
    """本项目所在目录（`douyin_auto/` 的上一级）。"""
    try:
        return Path(__file__).resolve().parent.parent
    except Exception:  # noqa: BLE001
        return Path(".")


def register_profile(profile_dir) -> None:
    """登记一个"本项目的 profile 目录"（会话创建时调；幂等、失败只忽略）。"""
    try:
        text = str(profile_dir or "").strip()
    except Exception:  # noqa: BLE001
        return
    if not text:
        return
    try:
        _PROFILE_HINTS.add(_norm_path(text))
    except Exception:  # noqa: BLE001
        pass


def registered_profiles() -> set:
    """已经登记的本项目 profile（拷贝；日志/单测用）。"""
    try:
        return set(_PROFILE_HINTS)
    except Exception:  # noqa: BLE001
        return set()


def _norm_path(path) -> str:
    """路径归一化（小写、去掉尾部反斜杠、/ 统一成 \\），用于 profile 归属判断。"""
    try:
        text = str(path or "").strip().strip('"').strip("'")
    except Exception:  # noqa: BLE001
        return ""
    if not text:
        return ""
    text = text.replace("/", "\\")
    while len(text) > 3 and text.endswith("\\"):
        text = text[:-1]
    return text.lower()


def is_project_profile(path) -> bool:
    """这个 `--user-data-dir` 是不是**本项目的**（登记过，或者在本项目目录下）。"""
    low = _norm_path(path)
    if not low:
        return False
    try:
        if low in _PROFILE_HINTS:
            return True
    except Exception:  # noqa: BLE001
        pass
    root = _norm_path(project_root_dir())
    if not root:
        return False
    return low == root or low.startswith(root + "\\")


#: `--user-data-dir=...` / `--user-data-dir="..."`
_PROFILE_RE = None


def profile_of_cmdline(cmd: str) -> str:
    """从命令行里抠出 `--user-data-dir` 的值（没有就空串）。"""
    global _PROFILE_RE
    text = str(cmd or "")
    if not text:
        return ""
    try:
        if _PROFILE_RE is None:
            import re as _re

            _PROFILE_RE = _re.compile(r"--user-data-dir=(?:\"([^\"]+)\"|'([^']+)'|([^\s\"]+))",
                                      _re.IGNORECASE)
        m = _PROFILE_RE.search(text)
        if not m:
            return ""
        return str(m.group(1) or m.group(2) or m.group(3) or "").strip()
    except Exception:  # noqa: BLE001
        return ""


class _ProcBasicInfo(ctypes.Structure):
    """`NtQueryInformationProcess(ProcessBasicInformation)` 的返回结构（x64，48 字节）。"""

    _fields_ = [("ExitStatus", ctypes.c_void_p),
                ("PebBaseAddress", ctypes.c_void_p),
                ("AffinityMask", ctypes.c_void_p),
                ("BasePriority", ctypes.c_void_p),
                ("UniqueProcessId", ctypes.c_void_p),
                ("InheritedFromUniqueProcessId", ctypes.c_void_p)]


class _UnicodeString(ctypes.Structure):
    _fields_ = [("Length", ctypes.c_ushort), ("MaximumLength", ctypes.c_ushort),
                ("Buffer", ctypes.c_void_p)]


class _Msg(ctypes.Structure):
    """Win32 `MSG`（消息循环用）。"""

    _fields_ = [("hwnd", ctypes.c_void_p), ("message", ctypes.c_uint),
                ("wParam", ctypes.c_void_p), ("lParam", ctypes.c_void_p),
                ("time", ctypes.c_uint), ("pt_x", ctypes.c_long), ("pt_y", ctypes.c_long)]


class _LastInputInfo(ctypes.Structure):
    _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]


def _proc_cmdline(pid) -> str:
    """读某个进程的**命令行**（`--user-data-dir` 就在里面）；读不到返回空串。

    为什么不用 psutil：本项目**不装额外依赖**（`requirements.txt` 只有 playwright/PyYAML/
    openpyxl/Pillow）。这里用 `ctypes` 读 PEB 的 `RTL_USER_PROCESS_PARAMETERS.CommandLine`，
    在 Windows 10/11 x64 上可用；任何一步失败都只返回空串（调用方退回到"按 PID / 标题"认）。
    读到的结果按 `CMDLINE_CACHE_SECONDS` 缓存（看门狗每 1.5 秒一轮，不能每次都读内存）。
    """
    try:
        key = int(pid or 0)
    except Exception:  # noqa: BLE001
        return ""
    if key <= 0:
        return ""
    now = _manual_now()
    hit = _CMDLINE_CACHE.get(key)
    if hit and (now - float(hit[1] or 0.0)) < CMDLINE_CACHE_SECONDS:
        return hit[0]
    text = ""
    try:
        import ctypes as _c

        k32 = _c.windll.kernel32
        ntdll = _c.windll.ntdll
        # PROCESS_QUERY_INFORMATION | PROCESS_VM_READ
        handle = k32.OpenProcess(0x0400 | 0x0010, False, key)
        if handle:
            try:
                pbi = _ProcBasicInfo()
                ret = _c.c_ulong(0)
                st = ntdll.NtQueryInformationProcess(_c.wintypes.HANDLE(handle), 0,
                                                     _c.byref(pbi), _c.sizeof(pbi),
                                                     _c.byref(ret))
                if st == 0:
                    params = _c.c_void_p()
                    got = _c.c_size_t(0)
                    if k32.ReadProcessMemory(
                            _c.wintypes.HANDLE(handle),
                            _c.c_void_p(int(pbi.PebBaseAddress) + 0x20),
                            _c.byref(params), _c.sizeof(params), _c.byref(got)):
                        us = _UnicodeString()
                        if k32.ReadProcessMemory(
                                _c.wintypes.HANDLE(handle),
                                _c.c_void_p(int(params.value or 0) + 0x70),
                                _c.byref(us), _c.sizeof(us), _c.byref(got)):
                            length = int(us.Length or 0)
                            if 0 < length <= 32768:
                                buf = _c.create_unicode_buffer(length // 2 + 2)
                                if k32.ReadProcessMemory(
                                        _c.wintypes.HANDLE(handle),
                                        _c.c_void_p(int(us.Buffer or 0)), buf, length,
                                        _c.byref(got)):
                                    text = str(buf.value or "")
            finally:
                try:
                    k32.CloseHandle(_c.wintypes.HANDLE(handle))
                except Exception:  # noqa: BLE001
                    pass
    except Exception:  # noqa: BLE001
        text = ""
    try:
        _CMDLINE_CACHE[key] = (text, now)
    except Exception:  # noqa: BLE001
        pass
    return text


def _win32_foreground():
    """当前前台窗口的 hwnd（取不到返回 0）。"""
    u = _win32_user32()
    if u is None:
        return 0
    try:
        return int(u.GetForegroundWindow() or 0)
    except Exception:  # noqa: BLE001
        return 0


def _recent_user_input(seconds: float = USER_CLICK_IDLE_SECONDS):
    """最近 `seconds` 秒内**有键鼠输入**吗（取不到返回 None）。"""
    idle = _user_idle_seconds()
    if idle is None:
        return None
    try:
        return bool(float(idle) <= float(seconds))
    except Exception:  # noqa: BLE001
        return None


def desktop_windows(logger=None) -> list:
    """枚举桌面上**所有可见的 Chrome 顶层窗口**（纯 Win32，与线程无关）。

    返回 `[{"hwnd", "pid", "state", "rect", "title", "cmdline", "profile"}]`；
    任何失败都只记日志、返回已枚举到的部分（**绝不抛异常**）。
    """
    u = _win32_user32()
    out: list = []
    if u is None:
        return out
    found: list = []

    def _cb(hwnd, _lparam):
        try:
            if not u.IsWindowVisible(int(hwnd)):
                return True
            cls = _win32_class_of(hwnd)
            if "Chrome_WidgetWin" not in cls or cls.endswith("_0"):
                return True
            rect = _win32_rect(hwnd)
            if rect is None:
                return True
            st = _win32_state(hwnd)
            if st != "minimized" and (rect[2] < 120 or rect[3] < 120):
                return True                    # 太小的多半是辅助窗口
            found.append({"hwnd": int(hwnd), "pid": _win32_pid_of(hwnd), "state": st,
                          "rect": rect, "title": _win32_text(hwnd)})
        except Exception:  # noqa: BLE001
            pass
        return True

    try:
        CB = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
        u.EnumWindows(CB(_cb), 0)
    except Exception as exc:  # noqa: BLE001
        _log(logger, "debug", "枚举桌面 Chrome 窗口失败（忽略）：%s", exc)
        return out
    for it in found:
        cmd = _proc_cmdline(it.get("pid"))
        it["cmdline"] = cmd
        it["profile"] = profile_of_cmdline(cmd)
        out.append(it)
    return out


def _session_pids() -> set:
    """登记过的会话/登录窗口的浏览器 PID（认领窗口的第 2 条判据）。"""
    pids: set = set()
    try:
        for rec in _watch_registry():
            pid = rec.get("pid")
            if pid:
                pids.add(int(pid))
    except Exception:  # noqa: BLE001
        pass
    try:
        for sess in list(_LOGIN_SESSIONS):
            pid = getattr(sess, "_pid", None)
            if pid:
                pids.add(int(pid))
    except Exception:  # noqa: BLE001
        pass
    return pids


def project_windows(logger=None) -> list:
    """**本项目**的 Chrome 窗口（按 profile / `--user-data-dir` 匹配；不含别的程序）。

    ★ 这是本轮的关键改动：识别窗口**不再靠"矩形最近的那个"去猜**（真机上本机还开着
      别的 Chrome 与别的同项目副本，猜不准就认领不到 → 表现就是"点任务栏没反应"），
      而是按 `--user-data-dir` 精确归属；命令行读不到时退回到"登记过的会话 PID"。
    """
    pids = _session_pids()
    out: list = []
    for win in desktop_windows(logger):
        prof = str(win.get("profile") or "")
        if prof and is_project_profile(prof):
            out.append(win)
            continue
        try:
            if win.get("pid") and int(win["pid"]) in pids:
                out.append(win)
        except Exception:  # noqa: BLE001
            continue
    return out


def minimize_project_windows(cfg=None, logger=None, why: str = "") -> int:
    """把**本项目所有 Chrome 窗口**最小化（`ShowWindow(SW_MINIMIZE)`）；返回动过的窗口数。

    ★ 后台 = 只最小化。**绝不** `SW_HIDE`、**绝不**挪到屏幕外（本轮 P0）。
    """
    u = _win32_user32()
    if u is None:
        return 0
    done = 0
    for win in project_windows(logger):
        hwnd = win.get("hwnd")
        if hwnd is None:
            continue
        try:
            if _win32_state(hwnd) == "minimized":
                continue
            if _win32_minimize(hwnd, logger):
                done += 1
                _FOREVER["quiet"][int(hwnd)] = _manual_now() + SELF_QUIET_SECONDS
        except Exception as exc:  # noqa: BLE001
            _log(logger, "debug", "最小化窗口 %s 失败（忽略）：%s", hwnd, exc)
    if done:
        _log(logger, "info", "已把 %d 个浏览器窗口最小化（%s；只最小化，不隐藏）",
             done, str(why or "后台"))
    return done


def _enter_manual_override_desktop(win: dict, cfg=None, logger=None, reason: str = "",
                                   evidence: str = "", rect=None,
                                   visible_reason: str = "manual") -> bool:
    """**桌面窗口版**的"进入手动优先"：不依赖 Playwright 会话（Win32 挪 + 置前）。

    ★ v1.0.30：`visible_reason` 是要过 `may_show()` 的理由 ——
      「点任务栏」= `manual`、`Ctrl+Alt+D` = `hotkey`（都可放行）；
      其它来源如果传了别的东西，`_win32_move` / `bring_window_front` 会**一律拒绝显示**。

    返回 True = 窗口已经挪到屏幕内并置前（并已进入 manual_override）。
    """
    hwnd = (win or {}).get("hwnd")
    if hwnd is None:
        return False
    left, top, w, h = (tuple(int(v) for v in tuple(rect)[:4]) if rect is not None
                       else onscreen_position())
    now = _manual_now()
    secs = manual_override_seconds(cfg, logger)
    try:
        minutes = max(1, int(round(secs / 60.0))) if secs > 0 else 0
    except Exception:  # noqa: BLE001
        minutes = 30
    _MANUAL.update({
        "active": True, "since": now, "last_user": now,
        "reason": str(reason or "任务栏点击"), "logger": logger, "cfg": cfg,
        "from_watchdog": True, "evidence": str(evidence or ""),
        "self_normal": True, "last_seen_state": str((win or {}).get("state") or "normal"),
        "last_normal": True, "was_normal": True, "last_hwnd": int(hwnd),
    })
    if evidence:
        _log(logger, "warning", MANUAL_DETECT_EVIDENCE_TEXT, evidence)
    _log(logger, "warning", MANUAL_OVERRIDE_DETECTED_TEXT, minutes or 30)
    _log(logger, "info", MANUAL_GRACE_LOG, minutes or 30, minutes or 30)
    ok = _win32_move(hwnd, left, top, w, h, logger, reason=visible_reason)
    got = _win32_rect(hwnd) or (left, top, w, h)
    try:
        _MANUAL["restore_calls"] = int(_MANUAL.get("restore_calls") or 0) + 1
        _MANUAL["last_centered"] = tuple(int(v) for v in got)
    except Exception:  # noqa: BLE001
        pass
    try:
        bring_window_front(None, None, logger, where=visible_reason, hwnd=hwnd)
    except Exception as exc:  # noqa: BLE001
        _log(logger, "debug", "置前失败（忽略）：%s", exc)
    try:
        _FOREVER["quiet"][int(hwnd)] = _manual_now() + SELF_QUIET_SECONDS
    except Exception:  # noqa: BLE001
        pass
    return bool(ok)


def _pull_window_onscreen(win: dict, cfg=None, logger=None, source: str = "按钮",
                          rect=None, log_click: bool = False,
                          visible_reason: str = "manual") -> bool:
    """把一个（桌面枚举出来的）窗口**挪到屏幕内 + 置前 + 进 manual_override**。

    ★ v1.0.30：`visible_reason` 必须过 `may_show()`（点任务栏/按钮 = manual，快捷键 = hotkey）。
    """
    hwnd = (win or {}).get("hwnd")
    if hwnd is None:
        return False
    state = str((win or {}).get("state") or "")
    planned = tuple(int(v) for v in (tuple(rect)[:4] if rect is not None
                                     else onscreen_position()))
    ok = _enter_manual_override_desktop(win, cfg, logger,
                                        reason=f"{source}：把窗口挪到屏幕内",
                                        evidence=f"{source}（state={state or '未知'}）",
                                        rect=planned, visible_reason=visible_reason)
    got = _win32_rect(hwnd) or planned
    if log_click:
        _log(logger, "info", TASKBAR_CLICK_LOG, hwnd, state or "normal", *[int(v) for v in got])
    else:
        _log(logger, "info", "「%s」→ hwnd=%s 已挪到屏幕内并置前（%d,%d,%d,%d）",
             source, hwnd, *[int(v) for v in got])
    if ok:
        _FOREVER["pulled"] = int(_FOREVER.get("pulled") or 0) + 1
    return bool(ok)


def show_all_project_windows(cfg=None, logger=None, source: str = "显示浏览器窗口",
                             visible_reason: str = "manual") -> tuple:
    """★ v1.0.28：把**本项目所有真实桌面窗口**叫到屏幕内（网格排开 + 置前 + override 30 分钟）。

    ★ 与老实现的关键区别：**不再依赖 `live_sessions()`**（那只在"任务在跑"时才有），
      而是枚举真实桌面窗口（按 profile 匹配）→ **没在跑任务也能列出并叫出**。

    返回 `(ok, 文案, 叫出的窗口数)`；任何失败都只记日志、**绝不抛异常**。
    """
    if logger is None:
        logger = _FOREVER.get("logger")
    if cfg is None:
        cfg = _FOREVER.get("cfg")
    wins = project_windows(logger)
    _FOREVER["last_windows"] = len(wins)
    if not wins:
        _log(logger, "warning", NO_WINDOW_TEXT)
        return False, NO_WINDOW_TEXT, 0
    rects = tile_rects(len(wins))
    centered: list = []
    done = 0
    for i, win in enumerate(wins, 1):
        rect = rects[i - 1] if i - 1 < len(rects) else None
        try:
            if _pull_window_onscreen(win, cfg, logger, source=source, rect=rect,
                                     visible_reason=visible_reason):
                done += 1
        except Exception as exc:  # noqa: BLE001
            _log(logger, "debug", "叫出窗口 %s 失败（忽略）：%s", win.get("hwnd"), exc)
        got = _win32_rect(win.get("hwnd")) or rect
        if got:
            centered.append(tuple(int(v) for v in got))
        try:
            _log(logger, "info", SHOW_ONE_WINDOW_LOG, i, len(wins),
                 *[int(v) for v in (got or rect or (0, 0, 0, 0))])
        except Exception:  # noqa: BLE001
            pass
    try:
        _MANUAL["last_centered_list"] = list(centered)
        if centered:
            _MANUAL["last_centered"] = centered[0]
    except Exception:  # noqa: BLE001
        pass
    _log(logger, "info", SHOW_ALL_WINDOW_LOG, len(wins))
    msg = SHOW_ALL_WINDOW_LOG % len(wins)
    return True, msg, done


def forever_watchdog_tick(cfg=None, logger=None, windows: list | None = None) -> int:
    """★ v1.0.28：常驻看门狗的**一次**轮询（单测直接调它，不用等线程）。

    · `windows` 不传 → 自己枚举（`project_windows()`）；传了就只判这些（单测用假枚举）。
    · 返回"这次被叫到屏幕内的窗口数"。
    · **没有窗口时只是空转**（`idle_polls` +1），开销极低。

    判据（只在"`minimized` → `normal/maximized`"这一种跃迁上动手）：
      ① 我们自己的抑制窗口期内（`suppress_active()`）→ 不动；
      ② login 可见模式 → 不动（窗口该留在屏幕上）；
      ③ 刚被我们动过的窗口（`SELF_QUIET_SECONDS`）→ 不动；
      ④ ★ v1.0.31（本轮收紧）：**必须同时满足**"最近 `USER_CLICK_IDLE_SECONDS` 内有真实
         键鼠输入"**且**"它就是前台窗口" → 否则判为 **Chrome 自己的行为**
         （真机：导航 / 建标签 / 恢复页面时 Chrome 会把窗口翻成 normal 一瞬），
         **不弹窗**，只记 debug。上一轮只要求"在前台**或**有输入"，而 Chrome 自己翻窗口时
         它恰好就在前台 → 被误判成你点了任务栏（真机 204 次采样里 127 次前台被抢）。
    """
    if cfg is None:
        cfg = _FOREVER.get("cfg")
    if logger is None:
        logger = _FOREVER.get("logger")
    _FOREVER["polls"] = int(_FOREVER.get("polls") or 0) + 1
    try:
        wins = list(windows) if windows is not None else project_windows(logger)
    except Exception as exc:  # noqa: BLE001
        _FOREVER["errors"] = int(_FOREVER.get("errors") or 0) + 1
        _FOREVER["last_error"] = str(exc)
        return 0
    _FOREVER["last_windows"] = len(wins)
    states: dict = _FOREVER["states"]
    if not wins:
        _FOREVER["idle_polls"] = int(_FOREVER.get("idle_polls") or 0) + 1
        states.clear()
        # 没有窗口也要处理"手动优先到期"（把状态收回去，别让它一直挂着）
        _maybe_expire_override(cfg, logger)
        return 0
    pulled = 0
    fg = _win32_foreground()
    recent = _recent_user_input()
    for win in wins:
        try:
            hwnd = win.get("hwnd")
            if hwnd is None:
                continue
            state = str(win.get("state") or "")
            prev = states.get(hwnd)
            states[hwnd] = state
            if prev is None or prev == state:
                continue
            if not (prev == "minimized" and state in ("normal", "maximized")):
                continue
            if suppress_active() or login_visible_active(cfg):
                _log(logger, "debug",
                     "窗口 %s 从 minimized 变 %s（我们自己/登录期间）→ 不叫出来", hwnd, state)
                continue
            try:
                if float(_FOREVER["quiet"].get(int(hwnd), 0.0)) > _manual_now():
                    continue
            except Exception:  # noqa: BLE001
                pass
            # ★ v1.0.31（本轮·真机教训）：判据收紧成 **"真的有键鼠输入" + "它就在前台"
            #   + "光标在任务栏上"** 三条都满足才算"你点了任务栏"。
            #   上一轮漏的地方：Chrome 自己在导航/建标签时会把窗口翻成 normal，这时
            #   `GetForegroundWindow()` 恰好就是它 → 旧判据 `fg==hwnd or recent` 立刻成立 →
            #   被当成"你点了任务栏" → 挪到屏幕内 + 置前（= 真机那 127 次"前台被抢"）。
            #   现在：① 必须最近 2 秒有真实键鼠输入（Chrome 自己翻窗口不会有输入）；
            #        ② 它必须在前台；③ **光标必须在任务栏上**（你点任务栏才会满足；
            #          你在别的程序里打字时 Chrome 自己翻窗口 → 光标不在任务栏 → 不弹）。
            #   快速守卫（80ms）看到"你点任务栏"时会把事实记进 `_FG_MEMORY`，
            #   这里凭那个标记也算（`_user_click_evidence` 内部处理）。
            if not _user_click_evidence(hwnd):
                _log(logger, "debug", FG_NOT_USER_LOG, recent,
                     cursor_over_taskbar(), hwnd)
                continue
            if int(fg) != int(hwnd):
                _log(logger, "debug",
                     "窗口 %s 从 minimized 变 %s，虽然有键鼠输入但它不在前台 → "
                     "判为别的程序/Chrome 自身行为（不弹窗，保持最小化）", hwnd, state)
                continue
            # ★ v1.0.28：**已经为这个窗口进过 manual_override**（例如会话看门狗先一步处理了）→
            #   只续期，不重复挪、不重复记日志（避免一次点击打两遍"任务栏点击检测"）
            try:
                if (bool(_MANUAL.get("active")) and _MANUAL.get("last_hwnd") == int(hwnd)
                        and _rect_onscreen(tuple(win.get("rect") or (0, 0, 0, 0)))):
                    _MANUAL["last_user"] = _manual_now()
                    _MANUAL["last_normal"] = True
                    continue
            except Exception:  # noqa: BLE001
                pass
            if _pull_window_onscreen(win, cfg, logger, source="任务栏点击", log_click=True):
                pulled += 1
                _FOREVER["detects"] = int(_FOREVER.get("detects") or 0) + 1
        except Exception as exc:  # noqa: BLE001  —— 单个窗口出错绝不影响别的窗口
            _FOREVER["errors"] = int(_FOREVER.get("errors") or 0) + 1
            _FOREVER["last_error"] = str(exc)
    _maybe_expire_override(cfg, logger)
    return pulled


def _maybe_expire_override(cfg=None, logger=None) -> bool:
    """手动优先到期 → 恢复后台模式（重新最小化）。返回是否真的恢复了。"""
    # ★ v1.0.28：先看"到期标记"（到期可能已经被别的调用消费掉了，见 manual_override_active）
    if bool(_MANUAL.get("restore_pending")):
        _MANUAL["restore_pending"] = False
        try:
            return bool(_restore_background_mode(None, cfg, logger,
                                                 why="手动优先到期（30 分钟）"))
        except Exception as exc:  # noqa: BLE001
            _log(logger, "debug", "恢复后台模式失败（忽略）：%s", exc)
            return False
    if not bool(_MANUAL.get("active")):
        return False
    try:
        if manual_override_active(cfg):
            return False                      # 还没到期
    except Exception:  # noqa: BLE001
        return False
    try:
        return bool(_restore_background_mode(None, cfg, logger, why="手动优先到期（30 分钟）"))
    except Exception as exc:  # noqa: BLE001
        _log(logger, "debug", "恢复后台模式失败（忽略）：%s", exc)
        return False


def _forever_watchdog_loop() -> None:
    """常驻看门狗线程主体：每 1.5 秒 tick 一次；任何异常都吞掉（绝不崩）。"""
    ev = _FOREVER.get("stop")
    while True:
        try:
            if ev is not None and ev.is_set():
                return
        except Exception:  # noqa: BLE001
            return
        try:
            forever_watchdog_tick()
        except Exception as exc:  # noqa: BLE001
            _FOREVER["errors"] = int(_FOREVER.get("errors") or 0) + 1
            _FOREVER["last_error"] = str(exc)
        try:
            wait = watchdog_interval(_FOREVER.get("cfg"))
        except Exception:  # noqa: BLE001
            wait = float(WATCHDOG_INTERVAL_DEFAULT)
        try:
            if ev is not None:
                ev.wait(wait)
            else:
                time.sleep(wait)
        except Exception:  # noqa: BLE001
            return


def start_forever_watchdog(cfg=None, logger=None, force: bool = False) -> bool:
    """★ v1.0.28：起**常驻**窗口看门狗（幂等；没有浏览器窗口时它只空转）。

    与老的 `start_watchdog(session)` 的区别：老的**只盯着登记过的会话**（跑任务才有）；
    这个**只盯着真实桌面窗口**（按 profile 匹配）→ **空闲时也有效**。
    """
    th = _FOREVER.get("thread")
    try:
        alive = th is not None and th.is_alive()
    except Exception:  # noqa: BLE001
        alive = False
    if alive and not force:
        _FOREVER["cfg"] = cfg if cfg is not None else _FOREVER.get("cfg")
        _FOREVER["logger"] = logger if logger is not None else _FOREVER.get("logger")
        return True
    _FOREVER.update({"stop": threading.Event(), "started_at": _manual_now(),
                     "cfg": cfg if cfg is not None else _FOREVER.get("cfg"),
                     "logger": logger if logger is not None else _FOREVER.get("logger")})
    thread = threading.Thread(target=_forever_watchdog_loop, name="dsh-window-forever",
                              daemon=True)
    _FOREVER["thread"] = thread
    try:
        thread.start()
    except Exception as exc:  # noqa: BLE001
        _FOREVER["thread"] = None
        _log(logger, "debug", "常驻窗口看门狗启动失败（忽略，可用「🖥 显示全部浏览器窗口」）：%s", exc)
        return False
    _log(logger, "info", FOREVER_WATCHDOG_START_TEXT, watchdog_interval(cfg))
    return True


def stop_forever_watchdog(logger=None) -> None:
    """停掉常驻看门狗（收尾/单测用；幂等）。"""
    try:
        ev = _FOREVER.get("stop")
        if ev is not None:
            ev.set()
    except Exception:  # noqa: BLE001
        pass
    th = _FOREVER.get("thread")
    try:
        if th is not None and th.is_alive():
            th.join(timeout=1.0)
    except Exception:  # noqa: BLE001
        pass
    _FOREVER["thread"] = None
    _FOREVER["stop"] = None
    _log(logger, "debug", FOREVER_WATCHDOG_STOP_TEXT)


def forever_watchdog_running() -> bool:
    """常驻看门狗线程是不是活着（单测/报告用）。"""
    try:
        th = _FOREVER.get("thread")
        return bool(th is not None and th.is_alive())
    except Exception:  # noqa: BLE001
        return False


def forever_watchdog_info() -> dict:
    """常驻看门狗状态快照（日志/报告/单测用；永远是拷贝）。"""
    return {
        "running": forever_watchdog_running(),
        "polls": int(_FOREVER.get("polls") or 0),
        "idle_polls": int(_FOREVER.get("idle_polls") or 0),
        "detects": int(_FOREVER.get("detects") or 0),
        "pulled": int(_FOREVER.get("pulled") or 0),
        "errors": int(_FOREVER.get("errors") or 0),
        "last_error": str(_FOREVER.get("last_error") or ""),
        "windows": int(_FOREVER.get("last_windows") or 0),
        "profiles": sorted(registered_profiles()),
    }


def reset_forever_watchdog() -> None:
    """清掉常驻看门狗的统计与状态（**单测**用；不碰线程）。"""
    _FOREVER.update({"polls": 0, "idle_polls": 0, "detects": 0, "pulled": 0, "errors": 0,
                     "last_error": "", "states": {}, "quiet": {}, "last_windows": 0})
    try:
        _CMDLINE_CACHE.clear()
    except Exception:  # noqa: BLE001
        pass


# ==========================================================
#  ★ v1.0.28（本轮·口径③）：全局快捷键 `Ctrl+Alt+D`
# ==========================================================
# 用户原话（口径③）：新增全局快捷键 `Ctrl+Alt+D`：任何位置按一下，把所有窗口弹到屏幕内可见。
#
# 实现要点（Windows 硬约束，不能省）：
#   · `RegisterHotKey` 绑定的热键属于**调用它的那个线程**的消息队列 →
#     必须在**独立线程**里注册 + 跑 `GetMessageW` 消息循环，收到 `WM_HOTKEY` 就回调；
#   · `UnregisterHotKey` 也必须由同一个线程调用 → 退出时 `PostThreadMessageW(WM_QUIT)`
#     让线程自己收尾（并 `UnregisterHotKey`），主线程再兜底调一次（幂等）；
#   · 注册失败（被别的程序占用）→ **只记 WARNING**，不影响其它任何功能。
HOTKEY_NAME = "Ctrl+Alt+D"
HOTKEY_ID = 0x1D28          # 任意唯一 id（本项目独占）
MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_NOREPEAT = 0x4000
VK_D = 0x44
WM_HOTKEY = 0x0312
WM_QUIT = 0x0012
HOTKEY_REGISTERED_LOG = ("已注册全局快捷键 %s（任何位置按一下 → 把本项目的全部浏览器窗口"
                         "叫到屏幕内并排开摆放）")
HOTKEY_UNAVAILABLE_LOG = ("⚠ 全局快捷键 %s 注册失败（很可能被别的程序占用了）→ "
                          "不影响其它功能；你可以点控制台顶部「🖥 显示全部浏览器窗口」")
HOTKEY_UNREGISTER_LOG = "已注销全局快捷键 %s（不再占用）"
#: 用户点名要的日志形态（逐字）：`全局快捷键 Ctrl+Alt+D：已叫出 N 个窗口`
HOTKEY_SHOW_ALL_LOG = "全局快捷键 %s：已叫出 %d 个窗口"

_HOTKEY: dict = {
    "thread": None,
    "thread_id": 0,
    "registered": False,
    "ok": False,
    "fired": 0,
    "error": "",
    "cfg": None,
    "logger": None,
    "ready": None,          # threading.Event（注册结果回传）
    "last_fired_at": 0.0,
}


def _hotkey_register_raw(logger=None) -> bool:
    """在**当前线程**调 `RegisterHotKey(None, HOTKEY_ID, Ctrl+Alt, D)`；返回是否成功。"""
    u = _win32_user32()
    if u is None:
        _HOTKEY["error"] = "Win32 不可用"
        return False
    try:
        ok = bool(u.RegisterHotKey(None, int(HOTKEY_ID),
                                   int(MOD_CONTROL | MOD_ALT | MOD_NOREPEAT), int(VK_D)))
    except Exception as exc:  # noqa: BLE001
        _HOTKEY["error"] = str(exc)
        _log(logger, "debug", "RegisterHotKey 调用失败：%s", exc)
        return False
    if not ok:
        try:
            import ctypes as _c

            _HOTKEY["error"] = f"RegisterHotKey 返回 0（GetLastError={_c.get_last_error()}）"
        except Exception:  # noqa: BLE001
            _HOTKEY["error"] = "RegisterHotKey 返回 0"
        return False
    _HOTKEY["error"] = ""
    return True


def _hotkey_unregister_raw(logger=None) -> bool:
    """在**当前线程**注销热键（幂等；失败只记 debug）。"""
    u = _win32_user32()
    if u is None:
        return False
    try:
        ok = bool(u.UnregisterHotKey(None, int(HOTKEY_ID)))
        if ok:
            _log(logger, "debug", "已在本线程注销热键 %s", HOTKEY_NAME)
        return ok
    except Exception as exc:  # noqa: BLE001
        _log(logger, "debug", "UnregisterHotKey 失败（忽略）：%s", exc)
        return False


def hotkey_trigger(cfg=None, logger=None) -> int:
    """★ 快捷键**按下时的回调**（单测直接调它即可，不用真按键）。

    把本项目所有窗口叫到屏幕内（网格排开）+ 置前 + 进 manual_override（30 分钟），
    并记用户点名要的那一行：`全局快捷键 Ctrl+Alt+D：已叫出 N 个窗口`。
    """
    if cfg is None:
        cfg = _HOTKEY.get("cfg") or _FOREVER.get("cfg")
    if logger is None:
        logger = _HOTKEY.get("logger") or _FOREVER.get("logger")
    _HOTKEY["fired"] = int(_HOTKEY.get("fired") or 0) + 1
    _HOTKEY["last_fired_at"] = _manual_now()
    n = 0
    try:
        ok, _msg, n = show_all_project_windows(cfg=cfg, logger=logger, source=HOTKEY_NAME,
                                               visible_reason="hotkey")
        if not ok:
            n = 0
    except Exception as exc:  # noqa: BLE001
        _log(logger, "debug", "快捷键叫出窗口失败（忽略）：%s", exc)
        n = 0
    _log(logger, "info", HOTKEY_SHOW_ALL_LOG, HOTKEY_NAME, int(n))
    return int(n)


def _hotkey_loop(cfg=None, logger=None) -> None:
    """快捷键线程：注册 → `GetMessageW` 消息循环 → 收到 WM_HOTKEY 就回调。"""
    u = _win32_user32()
    try:
        if u is not None:
            _HOTKEY["thread_id"] = int(u.GetCurrentThreadId() or 0)
    except Exception:  # noqa: BLE001
        _HOTKEY["thread_id"] = 0
    ok = _hotkey_register_raw(logger)
    _HOTKEY["registered"] = bool(ok)
    _HOTKEY["ok"] = bool(ok)
    ev = _HOTKEY.get("ready")
    try:
        if ev is not None:
            ev.set()
    except Exception:  # noqa: BLE001
        pass
    if not ok:
        return                              # 注册失败 → 线程直接退出（只记 WARNING）
    try:
        msg = _Msg()
        while True:
            try:
                got = int(u.GetMessageW(ctypes.byref(msg), None, 0, 0))
            except Exception:  # noqa: BLE001
                break
            if got <= 0:                    # 0 = WM_QUIT，-1 = 出错
                break
            try:
                if int(msg.message) == int(WM_HOTKEY):
                    hotkey_trigger(cfg, logger)
            except Exception as exc:  # noqa: BLE001
                _log(logger, "debug", "处理 WM_HOTKEY 失败（忽略）：%s", exc)
    finally:
        _hotkey_unregister_raw(logger)
        _HOTKEY["registered"] = False


def register_show_all_hotkey(cfg=None, logger=None) -> bool:
    """★ 注册全局快捷键 `Ctrl+Alt+D`（幂等）。返回是否**当前生效**。

    注册失败（被占用 / 非 Windows）→ 只记一条 WARNING，**不影响流程**（返回 False）。
    """
    if cfg is not None:
        _HOTKEY["cfg"] = cfg
    if logger is not None:
        _HOTKEY["logger"] = logger
    if bool(_HOTKEY.get("registered")) and _hotkey_thread_alive():
        return True
    ev = threading.Event()
    _HOTKEY["ready"] = ev
    _HOTKEY["registered"] = False
    _HOTKEY["ok"] = False
    thread = threading.Thread(target=_hotkey_loop, name="dsh-hotkey", daemon=True,
                              args=(_HOTKEY.get("cfg"), _HOTKEY.get("logger")))
    _HOTKEY["thread"] = thread
    try:
        thread.start()
    except Exception as exc:  # noqa: BLE001
        _HOTKEY["error"] = str(exc)
        _log(_HOTKEY.get("logger"), "warning", HOTKEY_UNAVAILABLE_LOG, HOTKEY_NAME)
        return False
    try:
        ev.wait(timeout=2.0)
    except Exception:  # noqa: BLE001
        pass
    ok = bool(_HOTKEY.get("registered")) and _hotkey_thread_alive()
    if ok:
        _log(_HOTKEY.get("logger"), "info", HOTKEY_REGISTERED_LOG, HOTKEY_NAME)
    else:
        _log(_HOTKEY.get("logger"), "warning", HOTKEY_UNAVAILABLE_LOG, HOTKEY_NAME)
    return bool(ok)


def _hotkey_thread_alive() -> bool:
    try:
        th = _HOTKEY.get("thread")
        return bool(th is not None and th.is_alive())
    except Exception:  # noqa: BLE001
        return False


def unregister_show_all_hotkey(logger=None) -> bool:
    """★ 注销快捷键（**程序退出时**调；幂等）。返回是否真的注销了。"""
    lg = logger or _HOTKEY.get("logger")
    done = False
    tid = int(_HOTKEY.get("thread_id") or 0)
    th = _HOTKEY.get("thread")
    try:
        if th is not None and th.is_alive():
            u = _win32_user32()
            if tid and u is not None:
                try:
                    u.PostThreadMessageW(tid, int(WM_QUIT), 0, 0)
                except Exception as exc:  # noqa: BLE001
                    _log(lg, "debug", "PostThreadMessageW 失败（忽略）：%s", exc)
            th.join(timeout=1.5)
    except Exception:  # noqa: BLE001
        pass
    # 线程自己会在 finally 里注销；这里再兜一次（幂等，能兜住"注册后立刻异常"的情况）
    try:
        if _HOTKEY.get("registered"):
            done = _hotkey_unregister_raw(lg) or done
    except Exception:  # noqa: BLE001
        pass
    if not done:
        done = _hotkey_unregister_raw(lg)
    _HOTKEY["registered"] = False
    _HOTKEY["ok"] = False
    _HOTKEY["thread"] = None
    _HOTKEY["thread_id"] = 0
    _log(lg, "info", HOTKEY_UNREGISTER_LOG, HOTKEY_NAME)
    return bool(done)


def hotkey_info() -> dict:
    """快捷键状态快照（日志/报告/单测用；永远是拷贝）。"""
    return {
        "name": HOTKEY_NAME,
        "registered": bool(_HOTKEY.get("registered")),
        "thread_alive": _hotkey_thread_alive(),
        "fired": int(_HOTKEY.get("fired") or 0),
        "error": str(_HOTKEY.get("error") or ""),
    }


def reset_hotkey() -> None:
    """清掉快捷键统计（**单测**用；不碰线程/不注销真实热键）。"""
    _HOTKEY.update({"fired": 0, "error": "", "last_fired_at": 0.0})


def shutdown_window_helpers(logger=None) -> None:
    """★ 程序退出时的窗口收尾：注销快捷键 + 停三个看门狗/守卫（幂等、**绝不抛异常**）。"""
    lg = logger or _HOTKEY.get("logger") or _FOREVER.get("logger") or _WATCH.get("logger")
    try:
        unregister_show_all_hotkey(lg)
    except Exception as exc:  # noqa: BLE001
        _log(lg, "debug", "注销快捷键失败（忽略）：%s", exc)
    try:
        stop_quick_guard(lg)
    except Exception as exc:  # noqa: BLE001
        _log(lg, "debug", "停止快速守卫失败（忽略）：%s", exc)
    try:
        stop_forever_watchdog(lg)
    except Exception as exc:  # noqa: BLE001
        _log(lg, "debug", "停止常驻看门狗失败（忽略）：%s", exc)
    try:
        stop_watchdog()
    except Exception as exc:  # noqa: BLE001
        _log(lg, "debug", "停止会话看门狗失败（忽略）：%s", exc)


__all__ = [
    "BRING_TO_FRONT_WHITELIST",
    "DEFAULT_LOGIN_VISIBLE_SECONDS",
    "DEFAULT_MANUAL_OVERRIDE_SECONDS",
    "desktop_windows",
    "ENFORCE_OK_LOG",
    "forever_watchdog_info",
    "forever_watchdog_running",
    "forever_watchdog_tick",
    "FOREGROUND_WHITELIST",
    "HOTKEY_NAME",
    "HOTKEY_SHOW_ALL_LOG",
    "hotkey_info",
    "hotkey_trigger",
    "is_project_profile",
    "LOGIN_BACK_TEXT",
    "LOGIN_URL",
    "MANUAL_BRING_FRONT_TEXT",
    "MANUAL_DETECT_EVIDENCE_TEXT",
    "MANUAL_GRACE_LOG",
    "MANUAL_OVERRIDE_DETECTED_TEXT",
    "MANUAL_OVERRIDE_END_TEXT",
    "MANUAL_OVERRIDE_MIN_SECONDS",
    "MANUAL_OVERRIDE_SKIP_TEXT",
    "minimize_project_windows",
    "NO_ACCOUNT_TEXT",
    "NO_HIDE_MODE",
    "NO_WINDOW_TEXT",
    "project_windows",
    "register_profile",
    "register_show_all_hotkey",
    "note_self_minimized",
    "reset_forever_watchdog",
    "reset_hotkey",
    "RESTORE_WHITELIST",
    "SHOW_ALL_WINDOW_LOG",
    "SHOW_FOR_ACCOUNT_FAIL_LOG",
    "SHOW_FOR_ACCOUNT_FOUND_LOG",
    "SHOW_FOR_ACCOUNT_OK_LOG",
    "SHOW_FOR_ACCOUNT_REASON",
    "SHOW_FOR_ACCOUNT_START_LOG",
    "SHOW_ONE_WINDOW_LOG",
    "SHOW_WINDOW_LOG",
    "account_of_profile",
    "account_profile_path",
    "show_window_for_account",
    "show_all_project_windows",
    "show_all_running_windows",
    "show_running_window",
    "shutdown_window_helpers",
    "start_forever_watchdog",
    "stop_forever_watchdog",
    "TASKBAR_CLICK_LOG",
    "tile_rects",
    "unregister_show_all_hotkey",
    "WATCHDOG_INTERVAL_DEFAULT",
    "WATCHDOG_START_TEXT",
    "bring_to_front",
    "bring_window_front",
    "clear_login_sessions",
    "detect_user_activation",
    "enforce_count",
    "enforce_minimized",
    "enforce_offscreen",
    "enter_login_visible",
    "exit_login_visible",
    "FG_QUICK_GUARD_INTERVAL",
    "focus_js_only",
    "for_captcha",
    "for_login",
    "handoff_foreground",
    "keep_minimized",
    "live_sessions",
    "login_visible_active",
    "login_visible_info",
    "login_visible_seconds",
    "manual_override_active",
    "manual_override_info",
    "manual_override_seconds",
    "manual_restore_count",
    "manual_skip_count",
    "note_foreground",
    "quick_guard_info",
    "quick_guard_tick",
    "reset_quick_guard",
    "start_quick_guard",
    "stop_quick_guard",
    "mark_clean_exit",
    "minimize_window",
    "move_fail_count",
    "move_onscreen",
    "move_stats",
    "move_window",
    "move_offscreen",
    "onscreen_position",
    "open_login_window",
    "register_login_session",
    "register_page",
    "release_manual_override",
    "reset_enforce_log",
    "reset_login_visible",
    "reset_manual_override",
    "reset_move_stats",
    "reset_watchdog",
    "restore_window",
    "session_of_page",
    "set_window_state",
    "show_running_window",
    "start_watchdog",
    "stop_watchdog",
    "suppress_active",
    "suppress_detect",
    "watchdog_info",
    "watchdog_interval",
    "watchdog_running",
    "watchdog_tick",
    "window_info",
]
