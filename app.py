"""抖音自动化助手 · 桌面版（不需要浏览器，双击 exe / 运行 app.py 就能用）

界面分两个标签页：
    「对话」  像豆包/DeepSeek 那样说人话，由 DeepSeek 智能体调度任务
    「控制台」原来的表单：选账号、勾动作、填目标、点运行

所有重活都在后台线程里跑（复用 douyin_auto 的 RunManager / DouyinAgent），
界面只负责用 after() 轮询事件和日志，所以不会卡。
"""

from __future__ import annotations

import json
import os
import queue  # ★ v1.5.10：滑块验证提醒的"待弹队列"（工厂在工作线程里被调用，不能直接碰 Tk）
import sys
import threading
import time  # ★ v1.5.3：运行时长（本次任务已运行 / 上次任务用时）要用

# ★ v1.0.25：启动耗时诊断的起点 —— `import app` 这一段自己的耗时（最后写进 logs/startup-*.log）
_IMPORT_STARTED = time.perf_counter()

# 打包成 --windowed（无控制台）后，sys.stdout/stderr 是 None，
# 任何 print 或库往标准输出写都会直接崩，所以先兜住。
if sys.stdout is None or sys.stderr is None:
    _devnull = open(os.devnull, "w", encoding="utf-8")
    if sys.stdout is None:
        sys.stdout = _devnull
    if sys.stderr is None:
        sys.stderr = _devnull

import tkinter as tk  # noqa: E402
from pathlib import Path  # noqa: E402
from tkinter import messagebox  # noqa: E402

BASE = Path(__file__).resolve().parent
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

from douyin_auto.accounts_store import (  # noqa: E402
    FLAG_NEED_CAPTCHA_BADGE,
    FLAG_SEARCH_BLOCKED,
    AccountStore,
    flag_label,
)
from douyin_auto.agent import DouyinAgent, key_source, save_api_key  # noqa: E402
from douyin_auto.config import Config, runtime_root  # noqa: E402
from douyin_auto.control import RunManager  # noqa: E402  （历史符号：测试/外部脚本会读 app.RunManager）
from douyin_auto.multi_task import TaskRegistry  # noqa: E402

#: 兼容：外部脚本/测试会访问 app.RunManager（实现已改为 TaskRegistry）
__all__ = ["RunManager", "TaskRegistry"]
from douyin_auto.logger import setup_logging  # noqa: E402
from douyin_auto.monitor import MonitorConfig, MonitorManager  # noqa: E402
from douyin_auto.questions_store import QuestionStore  # noqa: E402
from douyin_auto.targets_store import TargetStore  # noqa: E402
from douyin_auto.presets_store import Preset, PresetStore  # noqa: E402
from douyin_auto.scheduler import (  # noqa: E402
    DAY_CN,
    Schedule,
    ScheduleStore,
    boot_flag,
    log_event,
    norm_days,
    parse_hm,
    query_tasks,
    read_log as read_schedule_log,
    run_due_in_background,
    run_schedule,
    sync_all as sync_schedules,
)
from douyin_auto.version import VERSION as APP_VERSION  # noqa: E402
# ★ v1.0.24：本机登录账号系统（data/users.json）+ 登录窗口 + 管理面板。
#   只做"接线"：存储/加密在 users.py，登录界面在 login_ui.py，面板在 admin_panel.py。
from douyin_auto import users as user_accounts  # noqa: E402
from douyin_auto import login_ui  # noqa: E402
from douyin_auto import admin_panel  # noqa: E402
# ★ v1.0.27：账号中心（服务器为准）+ 心跳 + 登录流程
from douyin_auto import accounts_api  # noqa: E402
from douyin_auto import login_flow  # noqa: E402
from douyin_auto import session_monitor  # noqa: E402

# ★ v1.0.25：`import app`（含上面这一整串 douyin_auto 的 import）到底花了多久
_IMPORT_COST = time.perf_counter() - _IMPORT_STARTED


class LoginCancelled(Exception):
    """用户在登录窗口点了「退出」/关掉窗口：**不建主界面**，直接结束进程。"""


class StartupFailed(Exception):
    """★ v1.0.25：启动阶段的**致命**错误（Tk 建不出来 / 登录账号库读不出来等）。

    特地把提示文案写成用户能看懂的中文，`main()` 里会**弹消息框 + 打印 + 写日志**，
    绝不像以前那样静默退出（用户看到的就是"双击没反应"）。
    """


# ============================================================
#  ★ v1.0.25：启动分阶段计时（logs/startup-<时间>.log + 控制台）
# ============================================================
class StartupTimeline:
    """启动耗时的"秒表"：每个阶段 mark 一下，最后写成一行总结。

    用户口径：**登录窗口必须是第一个出现的东西** —— 所以这里记的每一段都是证据：
        `import app` → `UserStore 加载` → `Tk 创建` → `登录窗口显示`
        → `登录成功` → `主界面就绪` → `总计`
    日志同时进：① 控制台（logger）② `logs/startup-<YYYYmmdd-HHMMSS>.log`
    """

    def __init__(self, t0: float | None = None, logger=None, log_dir=None,
                 import_cost: float | None = None) -> None:
        self.t0 = time.perf_counter() if t0 is None else float(t0)
        self.import_cost = _IMPORT_COST if import_cost is None else float(import_cost)
        self.log = logger
        self.log_dir = Path(log_dir) if log_dir else None
        self.path: Path | None = None
        #: [(阶段名, 距 t0 的秒数, 本阶段秒数)]
        self.records: list[tuple[str, float, float]] = []
        #: 打出去的每一行原文（单测用它核对"逐条被打出"）
        self.lines: list[str] = []
        self._last = 0.0

    # ---------- 日志落盘 ----------
    def _target_dir(self) -> Path:
        return self.log_dir if self.log_dir is not None else (runtime_root() / "logs")

    def bind(self, logger=None, log_dir=None) -> None:
        """接上日志对象 / 日志目录（`setup_logging` 之后调用）。"""
        if logger is not None:
            self.log = logger
        if log_dir is not None:
            self.log_dir = Path(log_dir)

    def _append_file(self, line: str) -> None:
        """每条都**立刻**落盘（就算后面卡住/被杀，前面的耗时也留得住）。"""
        try:
            if self.path is None:
                d = self._target_dir()
                d.mkdir(parents=True, exist_ok=True)
                self.path = d / f"startup-{time.strftime('%Y%m%d-%H%M%S')}.log"
                header = (
                    f"=== 启动耗时诊断 v{APP_VERSION}"
                    f" {time.strftime('%Y-%m-%d %H:%M:%S')} ===\n"
                )
                self.path.write_text(header + line + "\n", encoding="utf-8")
                return
            with open(self.path, "a", encoding="utf-8") as fp:
                fp.write(line + "\n")
        except Exception:  # noqa: BLE001 - 写诊断日志失败绝不能影响启动
            pass

    # ---------- 打点 ----------
    def mark(self, name: str, since: float | None = None, note: str = "") -> float:
        """记一个阶段（`since` 不传就按"现在"算，距 t0 的秒数）。"""
        now = time.perf_counter()
        at = (now - self.t0) if since is None else float(since)
        delta = max(0.0, at - self._last)
        self._last = at
        self.records.append((str(name), at, delta))
        line = f"[启动] {name}: {at:.2f}s（本阶段 {delta:.2f}s）"
        if note:
            line += "　" + note
        self.lines.append(line)
        if self.log is not None:
            try:
                self.log.info(line)
            except Exception:  # noqa: BLE001
                pass
        else:
            try:
                print(line, flush=True)
            except Exception:  # noqa: BLE001
                pass
        self._append_file(line)
        return at

    def mark_import(self) -> float:
        """第一行：`import app: X.XXs`。"""
        return self.mark("import app", since=self.import_cost)

    # ---------- 总结 ----------
    def elapsed(self) -> float:
        return time.perf_counter() - self.t0

    def summary(self) -> str:
        total = self.records[-1][1] if self.records else self.elapsed()
        parts = " · ".join(f"{name} {at:.2f}s" for name, at, _ in self.records)
        return f"总计: {total:.2f}s｜{parts}" if parts else f"总计: {total:.2f}s"

    def flush(self, title: str = "启动总结") -> str:
        """主界面就绪后打一行总结（控制台 + 日志 + startup 文件）。"""
        text = self.summary()
        line = f"[启动] {title}: {text}"
        if self.log is not None:
            try:
                self.log.info(line)
            except Exception:  # noqa: BLE001
                pass
        try:
            print(line, flush=True)     # 用户口径：控制台也要能直接看到这一行
        except Exception:  # noqa: BLE001
            pass
        self._append_file(line)
        return text


# ============================================================
#  ★ v1.0.25：新的启动顺序（**登录窗口先出现**，重活全部推到登录之后）
#      ① 只加载登录必需的：Config + 日志 + UserStore（data/users.json）
#      ② 立刻 tk.Tk() → withdraw → 弹登录窗口      ← 用户在这一步就能看到东西
#      ③ 登录成功 → 才建 App（账号库/目标库/智能体/主界面全是重活）
#      ④ 登录取消 → 直接退出，不建主界面
# ============================================================
def load_login_essentials(timeline=None, cfg=None, log=None, users=None):
    """① 登录**必需**的东西，仅此三样（绝不碰账号库/目标库/智能体）。

    返回 `(cfg, log, users)`。已经有的（比如测试/自检传进来的）就不重建。
    """
    if cfg is None:
        cfg = Config.load()
    if log is None:
        log = setup_logging(cfg.logging.level, cfg.log_dir)
    # ★ v1.0.32：把「旧服务器 → 新服务器」的迁移结果补写进日志（**只写一次**）。
    #   迁移本身在 `Config.load()` 里做完了；那时日志文件还没建好，所以消息先排队。
    try:
        from douyin_auto import migrate_server  # noqa: PLC0415

        migrate_server.migrate_all(cfg, log)
        migrate_server.flush_pending(log)
    except Exception:  # noqa: BLE001 - 迁移/日志失败绝不影响启动
        pass
    if timeline is not None:
        timeline.bind(log, cfg.log_dir)
    if users is None:
        users = user_accounts.get_store(logger=log)
        if timeline is not None:
            timeline.mark("UserStore 加载")
    return cfg, log, users


def startup_theme_colors(cfg=None) -> dict:
    """登录窗口的配色：跟着用户上次选的主题（只读一个小 json，开销可忽略）。"""
    try:
        path = cfg.abspath("data/theme.json") if cfg is not None else (runtime_root() / "data/theme.json")
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        name = str(data.get("theme") or "")
        if name in THEMES:
            base = THEMES[name]
            return {k: base[k] for k in login_ui.DEFAULT_COLORS if k in base}
    except Exception:  # noqa: BLE001 - 主题文件坏了就用深色默认值
        pass
    return dict(login_ui.DEFAULT_COLORS)


def check_pillow(logger=None) -> bool:
    """Pillow 装没装（只影响头像/字母头像）。**缺了要明说**，不能静默。"""
    try:
        import importlib

        importlib.import_module("PIL.Image")
        importlib.import_module("PIL.ImageTk")
        return True
    except Exception as exc:  # noqa: BLE001
        msg = (f"[启动] 警告：没装 Pillow（{exc}）→ 头像会退化成文字；"
               f"要恢复头像请运行 setup.ps1 或 pip install pillow")
        if logger is not None:
            try:
                logger.warning(msg)
            except Exception:  # noqa: BLE001
                pass
        else:
            try:
                print(msg, flush=True)
            except Exception:  # noqa: BLE001
                pass
        return False


def create_hidden_root(timeline=None) -> "tk.Tk":
    """② 立刻建 Tk 主窗口：先 withdraw（别让空白大窗闪一下），标题登录成功后才设。

    Tk 建不出来（无显示 / Tcl 坏了）→ 抛 `StartupFailed`（中文原因，带原始异常）。
    """
    try:
        root = tk.Tk()
    except Exception as exc:  # noqa: BLE001
        raise StartupFailed(f"创建 Tk 窗口失败：{exc}") from exc
    try:
        root.withdraw()
        root.title("")          # ★ 主界面标题「抖音自动化助手 v…」**登录成功后才设**
    except Exception as exc:  # noqa: BLE001
        try:
            root.destroy()
        except Exception:  # noqa: BLE001
            pass
        raise StartupFailed(f"初始化 Tk 窗口失败：{exc}") from exc
    if timeline is not None:
        timeline.mark("Tk 创建")
    return root


def run_login_gate(root, users, log, timeline=None, cfg=None, api="auto", hint: str = "") -> dict | None:
    """②' 弹登录窗口 —— **这是用户看到的第一个窗口**。返回登录用户，取消返回 None。

    ★ v1.0.27：登录默认**先问服务器**（`api="auto"` = `accounts_api`）；连不上服务器才回退本地缓存
    （登录窗口会标「离线（未验证）」）。`api=None` 只在单测里用（完全不触网）。
    """
    colors = startup_theme_colors(cfg)

    def _on_shown() -> None:
        if timeline is not None:
            timeline.mark("登录窗口显示")

    user = login_ui.run_login_on(root, store=users, logger=log, colors=colors, on_shown=_on_shown,
                                 api=api, hint=hint)
    if user is None:
        return None
    if timeline is not None:
        session = accounts_api.load_session()
        mode = "在线" if str(session.get("mode")) == "online" else "离线（未验证）"
        timeline.mark("登录成功", note=f"账号 {user.get('account') or '?'}｜{mode}")
    return user


def boot_gui(skip_login: bool = False) -> int:
    """正常双击启动走这里：**登录窗口先出现**，登录成功后才建主界面。"""
    timeline = StartupTimeline()
    timeline.mark_import()
    root = None
    try:
        cfg, log, users = load_login_essentials(timeline)
        check_pillow(log)
        root = create_hidden_root(timeline)
        early = getattr(users, "recovered_from_bak", False)
        if early:
            timeline.mark("users.json 已从 .bak 恢复")
        if skip_login:
            user = user_accounts.default_developer(users)
            user_accounts.set_current(user)
            timeline.mark("登录窗口显示", note="已跳过（--no-login）")
        else:
            user = run_login_gate(root, users, log, timeline, cfg=cfg)
            if user is None:
                log.info("[启动] 登录被取消 → 不建主界面，直接退出")
                timeline.mark("登录取消")
                timeline.flush("启动结束（用户取消登录）")
                try:
                    root.destroy()
                except Exception:  # noqa: BLE001
                    pass
                return 0
        app = App(root=root, user=user, skip_login=skip_login,
                  startup={"timeline": timeline, "cfg": cfg, "log": log, "users": users})
        timeline.mark("主界面就绪")
        text = timeline.flush()
        log.info("[启动] 主界面就绪（总耗时 %.2f 秒）｜%s", timeline.records[-1][1], text)
        app.run()
        return 0
    except LoginCancelled:
        try:
            if root is not None:
                root.destroy()
        except Exception:  # noqa: BLE001
            pass
        return 0
    except StartupFailed as exc:
        _report_startup_error(str(exc), timeline)
        return 1
    except Exception as exc:  # noqa: BLE001
        import traceback

        traceback.print_exc()
        _report_startup_error(f"{exc}\n\n{traceback.format_exc()}", timeline)
        return 1


def _report_startup_error(text: str, timeline=None) -> None:
    """启动失败时**一定要让用户看见**：控制台 + 日志 + 消息框（失败也不静默）。"""
    msg = "[启动] 失败：" + str(text).strip().splitlines()[0]
    try:
        print(msg, flush=True)
        print(text, flush=True)
    except Exception:  # noqa: BLE001
        pass
    if timeline is not None:
        try:
            timeline.mark("启动失败")
            timeline.flush("启动失败")
        except Exception:  # noqa: BLE001
            pass
    try:
        _write_selftest_result("启动失败：" + str(text))
    except Exception:  # noqa: BLE001
        pass
    try:
        box = tk.Tk()
        box.withdraw()
        messagebox.showerror(
            "启动失败",
            f"{str(text).strip().splitlines()[0]}\n\n详细信息见 logs/ 里的日志或 selftest-result.txt。",
        )
        box.destroy()
    except Exception:  # noqa: BLE001 - 消息框也弹不出来就只剩控制台了
        pass


# ---------- 配色（和网页版一致） ----------
BG = "#0f1115"
CARD = "#171a21"
CARD2 = "#1e222b"
LINE = "#2a2f3a"
TEXT = "#e8ecf3"
MUTED = "#9aa4b2"
ACCENT = "#fe2c55"
OK = "#2bd67b"
WARN = "#f5a623"
ERR = "#ff5c5c"
CHIP = "#141821"

# ---------- ★ v1.5.5（任务 21）----------
# 序号 Label 的固定宽度（单位=字符）：4 个字符足够放下「123.」→ 三位数编号完整可见，
# 选中标记 ✔ 放在**独立的 mark 控件**里（宽度 2），永远不会挤掉编号。
TARGET_NO_WIDTH = 4
# 置顶目标的昵称/按钮配色（金黄色，和未置顶的一眼区分）
PIN_COLOR = "#f5c451"
PIN_BG = "#3a3320"

# ---------- 主题（随时切换；正文对比度都按"深色用浅灰、浅色用深灰"选的） ----------
THEMES: dict[str, dict[str, str]] = {
    "深色（默认）": {
        "bg": "#0f1115", "card": "#171a21", "card2": "#1e222b", "line": "#2a2f3a",
        "text": "#e6edf3", "muted": "#9aa4b2", "accent": "#fe2c55", "ok": "#2bd67b",
        "warn": "#f5a623", "err": "#ff5c5c", "chip": "#151a23", "log": "#0a0c10",
    },
    "天蓝色": {
        "bg": "#0a1522", "card": "#102132", "card2": "#16304a", "line": "#22415f",
        "text": "#e6f2ff", "muted": "#8ab4d9", "accent": "#2f9bff", "ok": "#3ddc97",
        "warn": "#f0b429", "err": "#ff6b6b", "chip": "#122a42", "log": "#08131f",
    },
    "浅色": {
        "bg": "#f4f6fa", "card": "#ffffff", "card2": "#eaeff6", "line": "#d3dbe6",
        "text": "#1b1f24", "muted": "#5b6675", "accent": "#fe2c55", "ok": "#17a673",
        "warn": "#b26a00", "err": "#d64545", "chip": "#eef2f8", "log": "#f8fafc",
    },
    "墨绿": {
        "bg": "#0c1512", "card": "#13211c", "card2": "#1a2f27", "line": "#274238",
        "text": "#e6f5ee", "muted": "#8fb3a5", "accent": "#2bd67b", "ok": "#2bd67b",
        "warn": "#e8b339", "err": "#ef6f6f", "chip": "#172a23", "log": "#08120e",
    },
    "紫罗兰": {
        "bg": "#120e20", "card": "#1a1530", "card2": "#241c44", "line": "#382b63",
        "text": "#ece7ff", "muted": "#a99ed6", "accent": "#a678ff", "ok": "#4fd6a8",
        "warn": "#f0b429", "err": "#ff7a92", "chip": "#1e1836", "log": "#0d0a18",
    },
    "暖阳橙（浅）": {
        "bg": "#fdf5ea", "card": "#ffffff", "card2": "#f7e6cf", "line": "#e6d2b5",
        "text": "#1b1f24", "muted": "#7a6a53", "accent": "#e0662a", "ok": "#1f8a63",
        "warn": "#b26a00", "err": "#c94b3b", "chip": "#fbeee0", "log": "#fffaf3",
    },
    "青碧": {
        "bg": "#06181c", "card": "#0c2529", "card2": "#123437", "line": "#1f4d51",
        "text": "#e3f7f8", "muted": "#8fbdc2", "accent": "#17c6c0", "ok": "#3ddc97",
        "warn": "#f0b429", "err": "#ff6b6b", "chip": "#0e2c30", "log": "#041215",
    },
    "樱花粉（浅）": {
        "bg": "#fdf3f7", "card": "#ffffff", "card2": "#fadfe9", "line": "#eec7d7",
        "text": "#1b1f24", "muted": "#7c6270", "accent": "#d81b60", "ok": "#1f8a63",
        "warn": "#b26a00", "err": "#c94b3b", "chip": "#fbe9f0", "log": "#fffafc",
    },
}
DEFAULT_THEME = "深色（默认）"

BG = "#0f1115"
CARD = "#171a21"
CARD2 = "#1e222b"
LINE = "#2a2f3a"
TEXT = "#e8ecf3"
MUTED = "#9aa4b2"
ACCENT = "#fe2c55"
OK = "#2bd67b"
WARN = "#f5a623"
ERR = "#ff5c5c"
CHIP = "#151a23"
LOGBG = "#0a0c10"
# ★ v1.5.5（任务 21）：置顶目标的配色（和上面一样在启动/切主题时会被重置成默认值）
PIN_COLOR = "#f5c451"
PIN_BG = "#3a3320"


def apply_theme_colors(name: str) -> str:

    """把主题颜色写进全局变量（界面重建时会用到）。"""
    global BG, CARD, CARD2, LINE, TEXT, MUTED, ACCENT, OK, WARN, ERR, CHIP, LOGBG
    t = THEMES.get(name) or THEMES[DEFAULT_THEME]
    BG, CARD, CARD2, LINE = t["bg"], t["card"], t["card2"], t["line"]
    TEXT, MUTED, ACCENT = t["text"], t["muted"], t["accent"]
    OK, WARN, ERR = t["ok"], t["warn"], t["err"]
    CHIP, LOGBG = t["chip"], t["log"]
    return name if name in THEMES else DEFAULT_THEME


def _is_light(hex_color: str) -> bool:
    """这个颜色是不是浅色（用来决定合计行怎么高亮）。"""
    h = str(hex_color or "").lstrip("#")
    if len(h) != 6:
        return False
    try:
        r, g, b = int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
    except ValueError:
        return False
    return (0.299 * r + 0.587 * g + 0.114 * b) > 150


def _blend(c1: str, c2: str, ratio: float) -> str:
    """把 c1 往 c2 混 alpha(ratio)，用来生成合计行/选中行的柔和底色。"""
    a, b = str(c1 or "").lstrip("#"), str(c2 or "").lstrip("#")
    if len(a) != 6 or len(b) != 6:
        return c1
    try:
        out = [
            round(int(a[i:i + 2], 16) * (1 - ratio) + int(b[i:i + 2], 16) * ratio)
            for i in (0, 2, 4)
        ]
    except ValueError:
        return c1
    return "#" + "".join(f"{max(0, min(255, v)):02x}" for v in out)


def apply_tree_style() -> str:
    """把当前主题套到数据面板的两张表上（ttk.Treeview），返回合计行底色。

    统一样式名 "Dash.Treeview"，只影响数据面板，不动其它 ttk 控件。
    主题切换后（_rebuild_ui 里）会再调一次，所以配色始终跟着主题走。
    """
    global TOTAL_ROW_BG
    import tkinter.ttk as ttk

    total_bg = _blend(CARD, ACCENT, 0.12 if _is_light(CARD) else 0.24)
    sel_bg = _blend(CARD, ACCENT, 0.30 if _is_light(CARD) else 0.45)
    head_bg = CARD2
    try:
        style = ttk.Style()
        # clam 主题是跨平台内置的，Treeview 的 background/fieldbackground/表头底色
        # 都能真正生效（Windows 默认的 vista 主题会忽略其中一部分）。
        if "clam" in style.theme_names():
            style.theme_use("clam")
        style.configure(
            "Dash.Treeview",
            background=CARD, fieldbackground=CARD, foreground=TEXT,
            bordercolor=LINE, lightcolor=CARD, darkcolor=CARD,
            rowheight=26, font=FONT_S, borderwidth=0, relief="flat",
        )
        style.map(
            "Dash.Treeview",
            background=[("selected", sel_bg)],
            foreground=[("selected", TEXT)],
        )
        style.configure(
            "Dash.Treeview.Heading",
            background=head_bg, foreground=TEXT, relief="flat",
            font=FONT_S, padding=(6, 4),
        )
        style.map(
            "Dash.Treeview.Heading",
            background=[("active", _blend(head_bg, ACCENT, 0.22))],
            foreground=[("active", TEXT)],
        )
    except Exception:  # noqa: BLE001
        pass
    TOTAL_ROW_BG = total_bg
    return total_bg


def scrollbar(parent, command=None, **kw) -> tk.Scrollbar:
    """统一风格的滚动条（tk.Scrollbar 默认是亮色槽，深色主题下很突兀）。

    ★ v1.5.6：新增 `always_visible=True` —— 顶部栏用它把滑块画成**一直看得见**的样子：
      · 槽（troughcolor）比底色深一点、滑块（bg）用卡片色，和主题一起变；
      · 内容放得下时 xview() 返回 (0.0, 1.0) → 滑块自动占满整条，一眼看出"没有更多内容"。
    这个参数只是把"滑块/槽的颜色"调得更显眼，不改变任何滚动逻辑。
    """
    always = bool(kw.pop("always_visible", False))
    opts = dict(
        command=command,
        bg=CARD, troughcolor=BG, relief="flat", borderwidth=0, highlightthickness=0,
        activebackground=LINE, width=12,
    )
    if always:
        opts.update(bg=(LINE or CARD2), troughcolor=(CHIP or BG))
    opts.update(kw)
    return tk.Scrollbar(parent, **opts)


def _add_tooltip(widget, text_getter) -> None:
    """★ v1.4.9：给按钮挂一句"鼠标停上去才显示"的完整说明。

    界面上那行提示被缩短了（窄窗口放不下），完整说明放这儿 + 原来的确认框里。
    text_getter 是个函数 —— 数字会变（「每个目标 N 条」），每次显示时现取。
    """
    state: dict = {"win": None}

    def _hide(_e=None):
        win = state.get("win")
        state["win"] = None
        if win is not None:
            try:
                win.destroy()
            except Exception:  # noqa: BLE001
                pass

    def _show(_e=None):
        if state.get("win") is not None:
            return
        try:
            text = str(text_getter() or "").strip()
        except Exception:  # noqa: BLE001
            text = ""
        if not text:
            return
        try:
            win = tk.Toplevel(widget)
            win.wm_overrideredirect(True)
            win.configure(bg=LINE)
            tk.Label(win, text=text, bg=CHIP, fg=TEXT, font=FONT_S, justify="left",
                     wraplength=420, padx=8, pady=6).pack(padx=1, pady=1)
            win.update_idletasks()
            x = widget.winfo_rootx() + 12
            y = widget.winfo_rooty() + widget.winfo_height() + 6
            win.wm_geometry(f"+{x}+{y}")
            try:
                win.attributes("-topmost", True)
            except Exception:  # noqa: BLE001
                pass
            state["win"] = win
        except Exception:  # noqa: BLE001
            state["win"] = None

    try:
        widget.bind("<Enter>", _show, add="+")
        widget.bind("<Leave>", _hide, add="+")
        widget.bind("<ButtonPress>", _hide, add="+")
    except Exception:  # noqa: BLE001
        pass


# 合计行的底色（apply_tree_style 算好放在这里，refresh_dashboard 打 tag 用）
TOTAL_ROW_BG = "#241a1f"


# 常用问题按钮等用到的字体
FONT = ("Microsoft YaHei UI", 10)
FONT_S = ("Microsoft YaHei UI", 9)
FONT_B = ("Microsoft YaHei UI", 10, "bold")
FONT_NAME = ("Microsoft YaHei UI", 11, "bold")
FONT_T = ("Microsoft YaHei UI", 16, "bold")

# ★ 作品来源：下拉显示中文，内部值保持英文（执行逻辑完全不变）
SOURCE_LABELS = {
    "profile": "关注流第一个作者的主页前 N 条",
    "target": "目标账号（从上面的目标库选）",
    "search": "指定抖音号 / 主页链接",
    "feed": "关注流里当前播放的那条起",
}
SOURCE_VALUES = {v: k for k, v in SOURCE_LABELS.items()}

# ★ 评论来源三选一（对应 config.yaml 的 comments.source）
COMMENT_SOURCE_OPTIONS = (
    ("① AI 按视频生成", "ai"),
    ("② 素材库随机", "library"),
    ("③ AI 选分类→素材库同类随机", "ai_category"),
)
COMMENT_SOURCE_LABELS = {value: text for text, value in COMMENT_SOURCE_OPTIONS}
COMMENT_SOURCE_VALUES = {value for _text, value in COMMENT_SOURCE_OPTIONS}

# ============================================================
#  ★ 「🚀 一键全自动」的内置参数（v1.4.5）
#    点这个按钮 = 账号库**全部账号** × 目标库**全部目标**，每号一个独立窗口并行，
#    每个目标做「点赞 + 收藏 + 评论」，做完回大厅浏览 15~20 分钟，全程省内存模式。
#    评论用「AI 按视频标题判断分类 → 从素材库该分类里随机选一条」（comments.source=ai_category）。
# ============================================================
AUTO_ALL_NAME = "一键全自动（全号×全目标）"     # 顺手存下来的预设名（下拉里直接能跑）
AUTO_ALL_GAP_MIN = 15.0                        # 每个任务完成后回大厅浏览的下限（分钟）
AUTO_ALL_GAP_MAX = 20.0                        # 上限（分钟）
AUTO_ALL_ACTIONS = ("like", "collect", "comment")
AUTO_ALL_PARALLEL_DEFAULT = 3                  # 确认框 / 预设里的默认窗口数（界面「最多」输入框优先）
AUTO_ALL_ACTIONS_CN = "点赞 + 收藏 + 评论（AI 按标题选分类 → 同类素材随机）"
# ★ v1.4.6：每个目标处理几条作品（按钮旁那个输入框；写进 config.yaml 的 actions.auto_all_count）
AUTO_ALL_COUNT_DEFAULT = 3
AUTO_ALL_COUNT_MIN = 1
AUTO_ALL_COUNT_MAX = 20


def expand_target_selection(source: str, target: str, selected_targets: list | None = None) -> tuple[list[dict], list[str]]:
    """把控制台「作品来源 + 目标账号多选」展开成 start_batch 需要的目标清单。

    ★ v1.5.1（P0 修复）：这是「选了多个目标却只跑一个」的修复点。

    修复前 _run() 先调用 _resolve_target_query()，那个函数把 source="target"
    归一化成 ("search", 第一个目标的链接)，于是 _run() 里 `if source == "target"`
    永远不成立 → 无论选了多少个目标，最终只生成 1 条任务。

    现在 source == "target" 时，把**选中的每一个目标**都展开成一条
    {"source": "search", "query": 抖音号/主页链接/昵称}，一个都不丢。

    返回 (目标清单, 被跳过的目标 id 列表)：跳过 = 抖音号/链接/昵称三个都空的坏数据。
    """
    src = str(source or "").strip().lower()
    if src != "target":
        return [{"source": src or "feed", "query": str(target or "").strip()}], []
    out: list[dict] = []
    skipped: list[str] = []
    for t in (selected_targets or []):
        # ★ 抖音号 → 主页链接 → 昵称，三选一，**一个都不许静默丢掉**
        q = (
            (getattr(t, "douyin_id", "") or "").strip()
            or (getattr(t, "url", "") or "").strip()
            or (getattr(t, "nickname", "") or "").strip()
        )
        if q:
            out.append({"source": "search", "query": q})
        else:
            skipped.append(str(getattr(t, "id", "?")))
    return out, skipped


def _comment_source_value(cfg) -> str:
    """从配置里取评论来源，兼容老的 ai_generate 开关。"""
    cm = getattr(cfg, "comments", None)
    src = str(getattr(cm, "source", "") or "").strip().lower()
    if src not in COMMENT_SOURCE_VALUES:
        src = "ai" if bool(getattr(cm, "ai_generate", False)) else "library"
    return src


def _fmt_num(value) -> str:
    """观看时长输入框的显示格式：8.0→"8"、0.3→"0.3"（★ v1.5.2）。"""
    try:
        return f"{float(value):g}"
    except (TypeError, ValueError):
        return "8"


def _parse_new_works_minutes(raw) -> float:
    """★ v1.0.6：「运行 [X] 分钟」输入框 → 分钟数。

    **0 / 留空 / 写坏 / 负数 = 不限时**（直到手动点「⏹ 停止运行」）；上限夹到 10080（7 天）。
    """
    try:
        s = str(raw or "").strip()
        if not s:
            return 0.0
        v = float(s)
    except (TypeError, ValueError):
        return 0.0
    if v != v or v < 0:      # NaN / 负数
        return 0.0
    return min(v, 10080.0)


def _fmt_new_works_minutes(value) -> str:
    """分钟数显示：0→"0"、30.0→"30"、0.5→"0.5"。"""
    try:
        v = float(value or 0)
    except (TypeError, ValueError):
        return "0"
    if v != v or v < 0:
        return "0"
    return str(int(v)) if abs(v - int(v)) < 1e-9 else f"{v:g}"


def _parse_new_browse_minutes(raw) -> float:
    """★ v1.0.14：「推荐页浏览 [X] 分钟」→ 分钟数（作品之间 / 一轮结束 都按它浏览）。

    留空 / 写坏 / NaN / 负数 → **2.0**（默认 2 分钟）；上限夹到 240（4 小时）。
    """
    try:
        s = str(raw or "").strip()
        if not s:
            return 2.0
        v = float(s)
    except (TypeError, ValueError):
        return 2.0
    if v != v or v <= 0:          # NaN / 0 / 负数
        return 2.0
    return min(v, 240.0)


def _fmt_new_browse_minutes(cfg) -> str:
    """★ v1.0.14：把配置里的「推荐页浏览」时长显示成分钟（默认 2）。"""
    try:
        lo, hi = cfg.actions.recommend_browse_seconds()
        v = float(lo) / 60.0
    except Exception:  # noqa: BLE001
        v = 2.0
    if v != v or v <= 0:
        v = 2.0
    return str(int(round(v))) if abs(v - round(v)) < 1e-9 else f"{v:g}"


def _parse_new_works_hours(raw) -> float:
    """★ v1.0.9：「最近 [N] 小时」输入框 → 小时阈值（默认 2，允许小数如 0.5）。

    · 留空 / 写坏 / NaN → **2.0**（默认值）；
    · **0 / 负数 → 原样保留**（= 用户明确要"回退旧的今天判定"，new_works 里会走回退分支）；
    · 上限夹到 8760（1 年）。
    """
    try:
        s = str(raw or "").strip()
        if not s:
            return 2.0
        v = float(s)
    except (TypeError, ValueError):
        return 2.0
    if v != v:                    # NaN
        return 2.0
    if v <= 0:
        return 0.0
    return min(v, 8760.0)


def _fmt_new_works_hours(value) -> str:
    """小时数显示：2.0→"2"、0.5→"0.5"、0→"0"。"""
    try:
        v = float(value if value is not None else 2.0)
    except (TypeError, ValueError):
        return "2"
    if v != v:
        return "2"
    if v <= 0:
        return "0"
    return str(int(v)) if abs(v - int(v)) < 1e-9 else f"{v:g}"


def fmt_hms(seconds: float) -> str:
    """秒 → HH:MM:SS（★ v1.5.3：运行时长显示用，单测直接断言这个字符串）。"""
    try:
        s = int(max(0.0, float(seconds or 0)))
    except (TypeError, ValueError):
        s = 0
    return f"{s // 3600:02d}:{(s % 3600) // 60:02d}:{s % 60:02d}"


def format_run_time(snap: dict | None, now: float | None = None) -> tuple[str, str]:
    """★ v1.5.3：算出运行按钮下方那行状态文字，返回 (文案, 状态标记)。

        · 正在跑  → 「本次任务已运行 00:03:21」（每秒刷新，标记 = "running"）
        · 跑完了  → 「上次任务用时 00:12:45」（冻结，停止/完成后不再变，标记 = "idle"）
        · 没跑过  → 「上次任务用时 --:--:--（还没跑过任务）」（标记 = "never"）
    """
    s = snap or {}
    try:
        started = float(s.get("started_at") or 0)
    except (TypeError, ValueError):
        started = 0.0
    try:
        finished = float(s.get("finished_at") or 0)
    except (TypeError, ValueError):
        finished = 0.0
    if started <= 0:
        return "上次任务用时 --:--:--（还没跑过任务）", "never"
    if bool(s.get("running")):
        return f"本次任务已运行 {fmt_hms((time.time() if now is None else float(now)) - started)}", "running"
    end = finished if finished >= started else started
    return f"上次任务用时 {fmt_hms(end - started)}", "idle"


def _auto_all_count_value(cfg) -> int:
    """「一键全自动」每个目标处理几条作品：读 config.yaml 的 actions.auto_all_count。

    字段不存在（老配置文件）或者值不合法 → 用默认 3。
    （点按钮时 write_values 会自动把这一行补写进 config.yaml，重启后还记得。）
    """
    try:
        n = int(getattr(getattr(cfg, "actions", None), "auto_all_count", AUTO_ALL_COUNT_DEFAULT))
    except Exception:  # noqa: BLE001
        n = AUTO_ALL_COUNT_DEFAULT
    return max(AUTO_ALL_COUNT_MIN, min(AUTO_ALL_COUNT_MAX, n))


def _wheel_scroll(canvas, event) -> str | None:
    """★ v1.4.6：把一个滚轮事件滚到指定 canvas 上；滚到顶/底就吃掉事件（不穿透）。

    返回 "break" 表示"这个事件我处理了，别再冒泡"（Tk 认这个返回值）。
    列表里内容一屏装得下（没得滚）时也返回 "break"：这样鼠标停在账号库上滚，
    不会"顺手"把整个控制台也滚了。
    """
    try:
        y0, y1 = canvas.yview()
        if (y0, y1) == (0.0, 1.0):
            return "break"          # 全都在视野里，没得滚 → 直接吃掉
    except Exception:  # noqa: BLE001
        pass
    try:
        delta = int(getattr(event, "delta", 0) or 0)
        canvas.yview_scroll(int(-1 * (delta / 120)), "units")
    except Exception:  # noqa: BLE001
        pass
    return "break"


def _wheel_target(event):
    """★ v1.4.6：滚轮事件发生时，鼠标下面是哪个控件（拿不到就返回 None）。

    Tk 的 event.widget 是**绑定/聚焦**的那个控件，不一定等于鼠标下的控件；
    真正判断"鼠标停在哪"要靠 winfo_containing(x_root, y_root)。
    先在鼠标当前位置问一次，拿不到再用事件自带的坐标兜底（event_generate 的场景）。
    """
    try:
        w = event.widget
        root = w.winfo_toplevel()
    except Exception:  # noqa: BLE001
        return None
    for xy in ((event.x_root, event.y_root), ("@%d,%d" % (event.x, event.y))):
        try:
            hit = root.winfo_containing(*xy)
        except Exception:  # noqa: BLE001
            hit = None
        if hit is not None:
            return hit
    return None


# ★ v1.4.9：控制台里几行"控件太多、窄窗口会被硬截断"的行，统一套横向滚动兜底。
HSCROLL_HIDE_AT = 4          # 内容比可视区最多宽这么多像素时，不显示横向滚动条（避免闪来闪去）
HSCROLL_BAR_H = 11           # 控制台那些行：横向滚动条自身高度（放得下就不显示）
# ★ v1.5.6（用户要求）：**顶部栏**那条横向滚动条改成"永远显示、够粗能点到"。
#   用户原话：「顶部那些比如检查更新、回收站和停止运行等，也加一个滑动的条，
#             要不然有时候也会被挡住。」——所以顶部栏不再"放得下就隐藏"。
HEADER_BAR_H = 14            # 顶部栏横向滚动条高度（≥12，鼠标够得着）
# ★ v1.5.8（用户第二次反馈「有滑动条但还是滑不动」）：滚动区**永远**比可视区宽这么多。
#   根因：内容放得下时 scrollregion == 可视宽 → xview()=(0.0,1.0) → 滑块占满整条槽，
#   鼠标拖它**没有任何行程**（真 Tk 事件序列实测：拖 14 步 xview 纹丝不动）。
#   留出的余量必须"手能感觉到"：1px 在数学上能滚，但拖一下屏幕几乎不动，
#   用户照样认为"滑不动"。所以按可视宽的 12% + 至少 48px 预留 ——
#   1040 宽时滑块长度 ≈ 87%，拖到底 ≈ 124px 的可视位移，一眼看得出动了。
MIN_SCROLL_SLACK = 48
SCROLL_SLACK_RATIO = 0.12
#: 顶部栏换行时，第二排放哪几个按钮（其余 6 个主按钮留在第一排）
HEADER_WRAP_SECONDARY = ("theme", "monitor")


def _wheel_hscroll(canvas, event) -> str | None:
    """★ v1.4.9：把滚轮事件翻译成**横向**滚动（宽的不够就滚右边去）。

    只有在"确实有东西可横滚"的时候才返回 "break"：
    内容一屏放得下就把事件放行，让外层控制台照常上下滚（不然鼠标停在
    这些行上就上下滚不动了，很难用）。
    """
    try:
        x0, x1 = canvas.xview()
    except Exception:  # noqa: BLE001
        return None
    if (x0, x1) == (0.0, 1.0):
        return None              # 没得横滚 → 不吃事件
    try:
        delta = int(getattr(event, "delta", 0) or 0)
        if delta == 0:
            return None
        canvas.xview_scroll(int(-1 * (delta / 120)), "units")
    except Exception:  # noqa: BLE001
        return None
    return "break"


def _hscroll_canvas_of(widget):
    """★ v1.4.9：从鼠标下的控件沿父链往上爬，找出它所在的"横向滚动行"的 canvas。

    找到的是"那一行的 canvas"（只认 _dy_hcanvas 标记），不是外层控制台的
    竖向 canvas —— 外层那个没这个标记，所以不会误判。
    """
    w = widget
    for _ in range(30):          # 最多爬 30 层，防止死循环
        if w is None:
            return None
        try:
            c = getattr(w, "_dy_hcanvas", None)
        except Exception:  # noqa: BLE001
            c = None
        if c is not None:
            return c
        try:
            w = w.master
        except Exception:  # noqa: BLE001
            return None
    return None


# ==========================================================
#  ★ v1.0.32：账号行「⚠ 需要验证码」**可点击**（点了直接打开那个账号的窗口）
# ==========================================================
# 用户原话：「开多个窗口时会弹出多个验证码，控制台也有多个账号显示需要验证码，但**我看不到
#   具体哪个账号对应哪个窗口**。希望在控制台**那个"需要验证码"的标识可以点击**，点它**直接
#   打开那个账号的窗口**去填验证码，这样就能分清哪个账号对应哪个窗口。」
# 已确认的 4 条口径：① 点的时候这个账号**没有运行中的窗口** → 自动为它启动一个**可见**窗口；
# ② 标识文案逐字 `⚠ 需要验证码（点击打开窗口）` + **手型光标**（另外加下划线，一眼看出能点）；
# ③ 点开后窗口**挪到屏幕中间 + 置前 + 30 分钟内不自动收纳**；
# ④ 点标识后**自动关掉右下角那个验证码小弹窗**（避免重复提醒）。
# 实现分工：本文件只做"控件 + 点击 + 关小弹窗"；找窗口/开窗口在 `focus.show_window_for_account`。
CAPTCHA_BADGE_CLICK_TEXT = FLAG_NEED_CAPTCHA_BADGE
CAPTCHA_BADGE_CURSOR = "hand2"


def captcha_badge_text() -> str:
    """账号行里那个可点标识的文案（用户点名逐字；单测直接断言，不需要建 Tk）。"""
    return CAPTCHA_BADGE_CLICK_TEXT


def account_subtitle_segments(item) -> list:
    """★ v1.0.32：账号行小字拆成 `[(文字, 是否可点), …]`（**纯函数**，单测直接断言）。

    · 有 `subtitle_parts()`（真 `Account`）→ 第一段=普通文字（**其它标记照旧**），
      第二段=可点的验证码标识；
    · 没有 `subtitle_parts()`（目标行 / 老对象 / 假对象）→ 整行一段、不可点
      （**老行为一个字都没改**）；
    · 任何异常都退回"整行一段、不可点"（绝不因为小字把列表画崩）。
    """
    try:
        parts = getattr(item, "subtitle_parts", None)
        if callable(parts):
            rest, badge = parts()
            out = [(str(rest), False)] if str(rest or "") else []
            if str(badge or "").strip():
                out.append((str(badge), True))
            return out
    except Exception:  # noqa: BLE001
        pass
    try:
        return [(str(item.subtitle()), False)]
    except Exception:  # noqa: BLE001
        return []


MONO = ("Consolas", 9)
AVATAR_PX = 46  # 账号列表里头像的边长（和两行文字的高度大致相当）
AVATAR_PX_COMPACT = 30  # ★ v1.0.37：新版界面的紧凑头像
SEL_BG = "#22314a"     # 列表选中行底色（apply_theme_colors 会按主题改写）


class App:
    def __init__(self, root: "tk.Tk | None" = None, user: dict | None = None,
                 skip_login: bool = False, startup: dict | None = None) -> None:
        """★ v1.0.25：**登录在前，重活在后**（用户口径：登录窗口必须是第一个出现的东西）。

        三种调用方式：
            · `App(root=已建隐藏窗口, user=已登录用户, startup={...})`
              ← `boot_gui()`（正常双击）走这条：外面已经弹过登录窗了；
            · `App(skip_login=True)` / `App(user=...)`
              ← `--selftest` / `--no-login` / 自动化测试：自己建 root，**不弹登录窗**；
            · `App()`（兼容旧调用）
              ← 自己按"①登录必需 → ②Tk → ②'登录窗口 → ③重活"的顺序走一遍。
        `startup` 里可带 timeline / cfg / log / users（避免重复加载）。
        """
        startup = dict(startup or {})
        self.timeline: StartupTimeline = startup.get("timeline") or StartupTimeline()
        self.cfg = startup.get("cfg")
        self.log = startup.get("log")
        self.users = startup.get("users")
        self.version = APP_VERSION
        # ★ v1.0.24：**登录账号系统**（不是操作号！操作号是下面那个 AccountStore）
        self.admin_win = None
        self.my_account_win = None
        #   只有**显式传进来**的 user 才算"已经登录"；否则一律走登录闸门（哪怕进程里
        #   还留着上一次的 current —— 那样"用户点退出"才不会莫名其妙又进主界面）。
        self.user = dict(user) if isinstance(user, dict) else None

        # ---------- ★ v1.0.27：账号中心会话（在线 / 离线）+ 心跳 ----------
        #   只有**这次进程里真的登录过**（login_flow 记了结果）才认为在线；
        #   `--selftest` / `--no-login` / 单测传 user 进来 → 一律当离线、**绝不触网**。
        self.login_result: dict = {} if skip_login else login_flow.last_result()
        self.net_mode = "online" if str(self.login_result.get("mode")) == "online" else "offline"
        self.login_token = str(self.login_result.get("token") or "")
        self.net_online = bool(self.net_mode == "online" and self.login_token)
        self.hb = None                     # HeartbeatMonitor（只在线时才有）
        self._hb_queue: "queue.Queue" = queue.Queue()
        self._hb_job = None
        self._relogin_busy = False

        # ---------- ① 登录必需的东西（Config / 日志 / UserStore）----------
        #   传进来的就不重建（boot_gui 已经加载过 → 这里几乎 0 开销）。
        cfg, log, users = load_login_essentials(self.timeline, self.cfg, self.log, self.users)
        self.cfg, self.log, self.users = cfg, log, users

        # ---------- ② Tk 主窗口（先隐藏）+ ②' 登录窗口 ----------
        if root is None:
            root = create_hidden_root(self.timeline)
        self.root = root
        if self.user is None:
            if skip_login:
                # 自检/排错：不弹窗，用「开发程序员」当当前身份
                self.user = user_accounts.default_developer(self.users)
                user_accounts.set_current(self.user)
                self.timeline.mark("登录窗口显示", note="已跳过（--selftest / --no-login）")
            else:
                try:
                    self.root.withdraw()          # 登录期间主窗口不露出来
                except Exception:  # noqa: BLE001
                    pass
                self.user = run_login_gate(self.root, self.users, self.log, self.timeline, cfg=self.cfg)
                if self.user is None:             # 用户点了「退出」/关掉登录窗口 → **不建主界面**
                    try:
                        self.root.destroy()
                    except Exception:  # noqa: BLE001
                        pass
                    raise LoginCancelled("用户取消登录")
        else:
            user_accounts.set_current(self.user)

        # ---------- ③ 登录成功之后，才做这些重活 ----------
        #   （v1.0.25 之前它们全在登录**之前**：账号库扫描、目标库全量加载、智能体、
        #     预设/计划、RunManager/MonitorManager … 用户在这段时间里什么都看不到）
        self.store = AccountStore(self.cfg, self.log)
        self.store.ensure_one()
        self.targets = TargetStore(self.cfg, self.log)
        # ★ v1.0.38：控制台分组（一个分组 = 一个操作号 + 组内目标）
        try:
            from douyin_auto.groups_store import GroupStore

            self.groups = GroupStore(self.cfg, self.log)
        except Exception as exc:  # noqa: BLE001
            self.groups = None
            try:
                self.log.warning("分组存储不可用：%s", exc)
            except Exception:  # noqa: BLE001
                pass
        self.questions = QuestionStore(self.cfg, self.log)
        self.presets = PresetStore(self.cfg, self.log)
        self.schedules = ScheduleStore(self.cfg, self.log)
        # ★ v1.0.33：多任务并行（同一操作号互斥、不限任务数量）
        #   对外接口与单个 RunManager 兼容，所以下面所有 `self.manager.xxx` 调用都不用改。
        self.manager = TaskRegistry(self.cfg, self.log, self.store, targets=self.targets)

        # ★ v1.0.36：新版界面开关（config.yaml → ui.new_layout；False 回旧版）
        try:
            self._new_ui = bool(getattr(getattr(self.cfg, "ui", None), "new_layout", True))
        except Exception:  # noqa: BLE001
            self._new_ui = True
        # ★ v1.4.6「🌱 养号监测」：一个操作号盯住一个目标号，循环养号 + 定时查新作品。
        #   界面和智能体共用这一个实例（智能体的 monitor 工具用的就是它）。
        self.monitor = MonitorManager(self.cfg, self.log, self.store, targets=self.targets)
        self.monitor.notify = self._monitor_notify
        self.agent = DouyinAgent(
            self.cfg, self.log, self.store, self.manager, targets=self.targets, questions=self.questions,
            presets=self.presets, monitor=self.monitor,
        )
        self.timeline.mark("账号库/目标库/智能体就绪")

        self._avatar_cache: dict = {}
        self._sel_acc_ids: set = set()      # ★ 多选：选中的操作号 id 集合
        self._sel_tgt_ids: set = set()      # ★ 多选：选中的目标号 id 集合
        self._row_widgets: dict = {}   # {(kind, id): 行内控件} 用于只改颜色、不重建列表
        # ★ v1.0.32：{(kind, id): 可点的「⚠ 需要验证码（点击打开窗口）」Label} —— 只为跟着换底色
        self._row_badges: dict = {}
        self._captcha_font = None      # ★ v1.0.32：可点标识用的字体（小字 + 下划线），懒建一次
        # ★ v1.5.10（任务 22）：滑块验证码提醒窗口 —— {账号id: {win, head, body, cnt}}
        #   （一个账号同一时间只有 1 个窗口：再来提醒就**更新**它，不新开）
        self._captcha_wins: dict = {}
        # ★ v1.5.10：待弹队列 —— 工厂可能在**自动化线程/计时线程**里被调用，
        #   而 Tk 的 after() 从别的线程调会**阻塞到主线程空下来**（实测能卡 1 秒），
        #   所以工厂只往队列里塞，由 Tk 主线程的 _drain_captcha_popups 取出来画窗口。
        self._captcha_popup_queue: queue.Queue = queue.Queue()
        self._captcha_job = None
        self.mon_win = None            # ★ v1.4.6「🌱 养号监测」面板（关了就是 None）
        self._sel_acc_id: str = ""
        self._sel_tgt_id: str = ""
        self.accounts: list = []
        self.target_list: list = []
        self._questions: list[str] = []
        self._tab = "chat"
        self._theme_file = self.cfg.abspath("data/theme.json")
        self.theme = self._load_theme()
        apply_theme_colors(self.theme)

        self.chat_index = 0
        self.log_index = 0
        self.busy = False
        self.ui_queue: list = []

        # ---------- 主窗口：现在才设标题 / 尺寸，并显示出来 ----------
        self.root.title(f"抖音自动化助手 v{APP_VERSION}")
        self.root.configure(bg=BG)
        self.root.geometry("1040x760")
        self.root.minsize(900, 640)
        try:
            self.root.iconbitmap(default="")
        except Exception:  # noqa: BLE001
            pass
        try:
            self.root.title(login_ui.title_with_user(self.user, APP_VERSION))
        except Exception:  # noqa: BLE001
            pass
        try:
            self.root.deiconify()       # 登录成功后主界面才露出来
        except Exception:  # noqa: BLE001
            pass

        # ★ v1.5.10（任务 22）：把"滑块验证码提醒窗口"接到 RunManager 的弹窗调度器上
        #   （工厂只入队、不碰 Tk → 绝不阻塞自动化线程；画窗口全在 Tk 主线程里做）
        try:
            self.manager.captcha_popup.set_popup_factory(self._captcha_popup_factory)
            self.manager.captcha_popup.set_close_hook(self._captcha_popup_close_hook)
            self._captcha_job = self.root.after(120, self._drain_captcha_popups)
        except Exception:  # noqa: BLE001
            pass

        global SEL_BG
        SEL_BG = _compute_sel_bg()
        self._build_header()
        self._build_statusbar()
        self._build_tabs()
        self._build_dashboard()
        self._build_chat()
        self._build_console()
        self._build_log_view()
        self._build_group_page()
        self._build_library_page()
        self._show_tab(os.environ.get("DSH_START_TAB") or "chat")
        self.timeline.mark("界面构建完成")

        self._refresh_accounts()
        self._refresh_targets()
        self._refresh_questions()
        self._sync_key_hint()
        self._welcome()
        # ★ v1.0.24：把启动时的这几个 after 任务**记下 id**，退出时统一取消
        #   （否则 root.destroy() 之后 Tcl 会刷 invalid command name "…_pump"）
        self._after_jobs: list = []

        def _later(ms: int, fn) -> None:  # noqa: ANN001
            try:
                self._after_jobs.append(self.root.after(ms, fn))
            except Exception:  # noqa: BLE001
                pass

        _later(400, self._pump)
        # ★ v1.0.28（本轮·B/D）：窗口助手 —— **常驻**看门狗（只要本项目有 Chrome 窗口就守着，
        #   空闲时也有效）+ 全局快捷键 `Ctrl+Alt+D`。两者都**只记日志、绝不影响主流程**。
        try:
            from douyin_auto import focus as _focus_w

            _focus_w.start_forever_watchdog(self.cfg, self.log)
            _focus_w.register_show_all_hotkey(self.cfg, self.log)
        except Exception as exc:  # noqa: BLE001
            try:
                self.log.debug("窗口助手（常驻看门狗/快捷键）启动失败（忽略）：%s", exc)
            except Exception:  # noqa: BLE001
                pass
        _later(2500, self._silent_update_check)   # 启动后静默检查一次新版本（登录之后才查）
        _later(1200, self._show_update_done)      # 如果是刚更新完，弹「更新完成」
        _later(1600, self._refresh_presets)       # 读一次任务预设
        _later(2600, self._check_schedule_on_start)   # 启动时看有没有"该跑/错过要补跑"的计划
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        # ★ v1.0.27：**在线才起心跳**（每 10 秒问一次服务器 token 还有效没）；
        #   离线（含 --selftest / --no-login）一个网络包都不发。
        self._start_heartbeat()
        self._pump_heartbeat_queue()

    # ============================================================
    #  定时（计划）：启动检查 + ⏰ 面板
    # ============================================================
    def _check_schedule_on_start(self) -> None:
        """启动后检查一次：到点该跑、以及今天错过没跑的 → 补跑并在日志里标出来。"""
        try:
            due = self.schedules.due_now()
        except Exception as exc:  # noqa: BLE001
            self.log.debug("检查定时计划失败：%s", exc)
            return
        if not due:
            return
        names = "、".join(f"{d['schedule'].name}（{d['reason']}）" for d in due)
        self._flash(f"⏰ 有 {len(due)} 条计划现在该跑：{names}", "")
        self._chat_add(f"⏰ 定时检查：{names}\n（正在后台按计划启动，详情见运行日志）\n", "tool")
        run_due_in_background(self.cfg, self.log)

    def _open_schedule(self) -> None:
        """⏰ 定时面板：增删改计划 + 开机自启/到点自动运行 + 最近执行记录。"""
        import tkinter.ttk as ttk

        win = tk.Toplevel(self.root)
        win.title(f"⏰ 定时运行 / 开机自启　v{APP_VERSION}")
        win.configure(bg=BG)
        win.geometry("980x680")
        win.transient(self.root)

        tk.Label(
            win,
            text="计划 = 到点自动跑一个「任务预设」；可设结束时间（到点自动停止）与星期。"
                 "写进 data/schedule.json，并同步到 Windows 任务计划（关掉软件也会被拉起来跑）。",
            bg=BG, fg=MUTED, font=FONT_S, justify="left", wraplength=940,
        ).pack(fill="x", padx=14, pady=(12, 6))

        # ---- 表格 ----
        table = tk.Frame(win, bg=BG)
        table.pack(fill="both", expand=True, padx=14)
        cols = ("name", "preset", "start", "stop", "days", "on", "boot")
        heads = ("名称", "预设", "开始", "结束", "星期", "启用", "开机自启")
        tree = ttk.Treeview(table, columns=cols, show="headings", style="Dash.Treeview", height=8)
        for c, h in zip(cols, heads):
            w = 190 if c == "name" else (170 if c == "preset" else 80)
            tree.heading(c, text=h)
            tree.column(c, width=w, anchor=("w" if c in ("name", "preset") else "center"), stretch=(c in ("name", "preset")))
        bar = scrollbar(table, command=tree.yview)
        tree.configure(yscrollcommand=bar.set)
        bar.pack(side="right", fill="y")
        tree.pack(side="left", fill="both", expand=True)

        # ---- 编辑区 ----
        form = tk.Frame(win, bg=CARD, highlightbackground=LINE, highlightthickness=1)
        form.pack(fill="x", padx=14, pady=(10, 0))

        row1 = tk.Frame(form, bg=CARD)
        row1.pack(fill="x", padx=12, pady=(10, 4))
        tk.Label(row1, text="计划名", bg=CARD, fg=MUTED, font=FONT_S).pack(side="left")
        v_name = tk.StringVar()
        tk.Entry(row1, textvariable=v_name, bg=CARD2, fg=TEXT, relief="flat", insertbackground=TEXT,
                 font=FONT, width=18).pack(side="left", padx=(6, 14), ipady=3)
        tk.Label(row1, text="跑哪个预设", bg=CARD, fg=MUTED, font=FONT_S).pack(side="left")
        v_preset = tk.StringVar(value="")
        preset_names = [p.name for p in self.presets.list()] or ["（还没有预设）"]
        preset_menu = tk.OptionMenu(row1, v_preset, *preset_names)
        preset_menu.configure(bg=CARD2, fg=TEXT, relief="flat", highlightthickness=0, font=FONT_S,
                              activebackground=LINE, activeforeground=TEXT, width=22)
        preset_menu["menu"].configure(bg=CARD2, fg=TEXT, font=FONT_S)
        preset_menu.pack(side="left", padx=6)
        tk.Button(row1, text="⟳", command=lambda: self._reload_preset_menu(preset_menu, v_preset), bg=CARD2,
                  fg=TEXT, font=FONT_S, relief="flat", padx=8, pady=2, cursor="hand2").pack(side="left")

        row2 = tk.Frame(form, bg=CARD)
        row2.pack(fill="x", padx=12, pady=(4, 4))
        tk.Label(row2, text="开始", bg=CARD, fg=MUTED, font=FONT_S).pack(side="left")
        v_start = tk.StringVar(value="09:00")
        tk.Entry(row2, textvariable=v_start, bg=CARD2, fg=TEXT, relief="flat", insertbackground=TEXT,
                 font=FONT, width=7).pack(side="left", padx=(6, 14), ipady=3)
        tk.Label(row2, text="结束（留空=不自动停）", bg=CARD, fg=MUTED, font=FONT_S).pack(side="left")
        v_stop = tk.StringVar(value="")
        tk.Entry(row2, textvariable=v_stop, bg=CARD2, fg=TEXT, relief="flat", insertbackground=TEXT,
                 font=FONT, width=7).pack(side="left", padx=(6, 14), ipady=3)
        tk.Label(row2, text="星期", bg=CARD, fg=MUTED, font=FONT_S).pack(side="left")
        v_days = tk.StringVar(value="每天")
        days_menu = tk.OptionMenu(row2, v_days, "每天", *DAY_CN)
        days_menu.configure(bg=CARD2, fg=TEXT, relief="flat", highlightthickness=0, font=FONT_S,
                            activebackground=LINE, activeforeground=TEXT, width=6)
        days_menu["menu"].configure(bg=CARD2, fg=TEXT, font=FONT_S)
        days_menu.pack(side="left", padx=6)
        tk.Label(row2, text="（只选一天就是每周那天）", bg=CARD, fg=MUTED, font=FONT_S).pack(side="left")

        row3 = tk.Frame(form, bg=CARD)
        row3.pack(fill="x", padx=12, pady=(4, 10))
        v_on = tk.BooleanVar(value=True)
        v_boot = tk.BooleanVar(value=bool(boot_flag()))
        tk.Checkbutton(row3, text="到点自动运行（注册 Windows 任务计划）", variable=v_on, bg=CARD, fg=TEXT,
                       font=FONT_S, selectcolor=CARD2, activebackground=CARD, activeforeground=TEXT,
                       relief="flat", highlightthickness=0).pack(side="left", padx=(0, 16))
        tk.Checkbutton(row3, text="开机自启（登录后自动打开软件）", variable=v_boot, bg=CARD, fg=TEXT,
                       font=FONT_S, selectcolor=CARD2, activebackground=CARD, activeforeground=TEXT,
                       relief="flat", highlightthickness=0).pack(side="left")

        btns = tk.Frame(form, bg=CARD)
        btns.pack(fill="x", padx=12, pady=(0, 12))
        tk.Button(btns, text="💾 保存计划（同步任务计划）", command=lambda: do_save(), bg=ACCENT, fg="#ffffff",
                  font=FONT_B, relief="flat", activebackground=ACCENT, activeforeground="#ffffff",
                  padx=14, pady=6, cursor="hand2").pack(side="left")
        tk.Button(btns, text="＋ 新建（清空表单）", command=lambda: load_form(None), bg=CARD2, fg=TEXT,
                  font=FONT_S, relief="flat", padx=12, pady=6, cursor="hand2").pack(side="left", padx=8)
        tk.Button(btns, text="🗑 删除选中", command=lambda: do_delete(), bg=CARD2, fg=TEXT, font=FONT_S,
                  relief="flat", padx=12, pady=6, cursor="hand2").pack(side="left")
        tk.Button(btns, text="▶ 立刻跑一次", command=lambda: do_run_now(), bg=CARD2, fg=TEXT, font=FONT_S,
                  relief="flat", padx=12, pady=6, cursor="hand2").pack(side="left", padx=8)
        tk.Button(btns, text="🧪 测试注册", command=lambda: do_test_register(), bg=CARD2, fg=TEXT, font=FONT_S,
                  relief="flat", padx=12, pady=6, cursor="hand2").pack(side="left")
        tk.Button(btns, text="⟳ 刷新记录", command=lambda: fill_log(), bg=CARD2, fg=TEXT, font=FONT_S,
                  relief="flat", padx=12, pady=6, cursor="hand2").pack(side="left", padx=8)

        # ---- 最近执行记录（含失败原因）----
        tk.Label(win, text="最近 20 条执行记录（含失败原因，例如「电脑没开机→错过」）", bg=BG, fg=MUTED,
                 font=FONT_S, anchor="w").pack(fill="x", padx=14, pady=(8, 2))
        logbox = tk.Text(win, height=9, bg=LOGBG, fg=TEXT, font=MONO, wrap="word", relief="flat",
                         padx=8, pady=6, state="disabled")
        lbar = scrollbar(win, command=logbox.yview)
        logbox.configure(yscrollcommand=lbar.set)
        lbar.pack(side="right", fill="y", padx=(0, 14), pady=(0, 12))
        logbox.pack(fill="both", expand=False, padx=(14, 0), pady=(0, 12))

        # ---------- 内部函数 ----------
        def days_value() -> list:
            """界面上选的星期 → days 列表（"每天" = []）。"""
            t = str(v_days.get() or "每天")
            return [] if t == "每天" else [DAY_CN.index(t)]

        def refresh() -> None:
            tree.delete(*tree.get_children())
            for i, s in enumerate(self.schedules.list(), 1):
                tree.insert(
                    "", "end", iid=s.name,
                    values=(f"{i}. {s.name}", s.preset or "（没选）", s.start, s.stop or "—",
                            s.days_text(), "✔ 启用" if s.enabled else "✖ 停用",
                            "✔" if s.autostart_on_boot else ""),
                )
            try:
                q_ok, q_out = query_tasks()
                self._schedule_query = (q_ok, q_out)
            except Exception:  # noqa: BLE001
                pass

        def load_form(s) -> None:
            if s is None:
                v_name.set("")
                v_preset.set(preset_names[0] if preset_names else "")
                v_start.set("09:00")
                v_stop.set("")
                v_days.set("每天")
                v_on.set(True)
                v_boot.set(bool(boot_flag()))
                return
            v_name.set(s.name)
            v_preset.set(s.preset or (preset_names[0] if preset_names else ""))
            v_start.set(s.start)
            v_stop.set(s.stop or "")
            d = norm_days(s.days)
            v_days.set(DAY_CN[d[0]] if len(d) == 1 else "每天")
            v_on.set(bool(s.enabled))
            v_boot.set(bool(s.autostart_on_boot))

        def do_save() -> None:
            name = str(v_name.get() or "").strip()
            if not name:
                messagebox.showwarning("定时", "先给计划起个名字", parent=win)
                return
            preset = str(v_preset.get() or "").strip()
            if not preset or preset.startswith("（"):
                messagebox.showwarning("定时", "先选一个任务预设（控制台里可以「把当前配置存成预设」）", parent=win)
                return
            start = parse_hm(v_start.get(), "")
            if not start:
                messagebox.showwarning("定时", "开始时间要写成 09:00 这样", parent=win)
                return
            stop_raw = str(v_stop.get() or "").strip()
            stop = parse_hm(stop_raw, "") if stop_raw else ""
            if stop_raw and not stop:
                messagebox.showwarning("定时", "结束时间要写成 18:00 这样（或者留空）", parent=win)
                return
            sched = Schedule(
                name=name, preset=preset, start=start, stop=stop, days=days_value(),
                enabled=bool(v_on.get()), autostart_on_boot=bool(v_boot.get()),
            )
            old = self.schedules.get(name)
            if old is not None:
                sched.created_at = old.created_at or sched.created_at
            ok, msg = self.schedules.save(sched)
            if not ok:
                messagebox.showerror("定时", msg, parent=win)
                return
            msgs = sync_schedules(self.schedules, self.log)
            self._flash("✔ " + msg, "ok")
            for m in msgs:
                self.log.info("⏰ %s", m)
                log_event("sync", name, m.startswith("✔"), m)
            refresh()
            fill_log()
            messagebox.showinfo("定时", msg + "\n\n任务计划同步结果：\n" + "\n".join(msgs[:6]), parent=win)

        def do_delete() -> None:
            sel = tree.selection()
            if not sel:
                messagebox.showinfo("定时", "先在表格里点一行", parent=win)
                return
            name = sel[0]
            if not messagebox.askyesno("定时", f"删除计划「{name}」？\n（会同时注销 Windows 任务计划）", parent=win):
                return
            self.schedules.delete(name)
            from douyin_auto.scheduler import unregister_start

            unregister_start(name, self.log)
            msgs = sync_schedules(self.schedules, self.log)
            self._flash(f"✔ 已删除计划「{name}」", "ok")
            for m in msgs:
                log_event("sync", name, m.startswith("✔"), m)
            refresh()
            fill_log()

        def do_test_register() -> None:
            """🧪 测试注册：建一个临时任务再删掉，成功/失败都明确告诉用户。"""
            from douyin_auto.scheduler import test_register

            ok, msg, detail = test_register(self.log)
            self._flash(msg, "ok" if ok else "err")
            log_event("test_register", "", ok, msg)
            fill_log()
            if ok:
                messagebox.showinfo("⏰ 测试注册", msg + "\n\n说明：这说明这台电脑可以注册定时任务，"
                                                       "保存计划后到点会自动启动（关着软件也会跑）。\n"
                                                       "（临时任务已自动删除）", parent=win)
            else:
                messagebox.showwarning("⏰ 测试注册", msg + "\n\n下面这段是原始信息（可能含 UAC 结果）：\n"
                                                        + str(detail)[:600], parent=win)

        def do_run_now() -> None:
            sel = tree.selection()
            if not sel:
                messagebox.showinfo("定时", "先在表格里点一行", parent=win)
                return
            name = sel[0]
            if self.manager.state.running:
                messagebox.showinfo("定时", "现在有任务在跑，等它结束再试", parent=win)
                return
            ok, msg = run_schedule(name, cfg=self.cfg, logger=self.log, wait=False)
            self._flash(("✔ " if ok else "✘ ") + msg, "ok" if ok else "err")
            fill_log()

        def fill_log() -> None:
            recs = read_schedule_log(20)
            lines = []
            for r in recs:
                flag = "✔" if r.get("ok") else "✘"
                lines.append(
                    f"{flag} [{r.get('ts')}] {r.get('action')}　{r.get('schedule') or ''}　{r.get('reason') or ''}"
                )
            if not lines:
                lines = ["（还没有记录。保存计划、跑一次，就会有记录写进 data/schedule_log.jsonl）"]
            logbox.configure(state="normal")
            logbox.delete("1.0", "end")
            logbox.insert("1.0", "\n".join(lines))
            logbox.configure(state="disabled")

        def on_pick(_e=None) -> None:
            sel = tree.selection()
            if sel:
                s = self.schedules.get(sel[0])
                if s is not None:
                    load_form(s)

        tree.bind("<<TreeviewSelect>>", on_pick)
        refresh()
        fill_log()
        if self.schedules.list():
            load_form(self.schedules.list()[0])
        else:
            load_form(None)

    def _reload_preset_menu(self, menu, var) -> None:
        """刷新定时面板里的「预设」下拉（刚存了新预设不用关窗口）。"""
        try:
            names = [p.name for p in self.presets.list()] or ["（还没有预设）"]
            m = menu["menu"]
            m.delete(0, "end")
            for n in names:
                m.add_command(label=n, command=lambda v=n: var.set(v))
            if str(var.get()) not in names:
                var.set(names[0])
        except Exception as exc:  # noqa: BLE001
            self.log.debug("刷新预设下拉失败：%s", exc)

    # ============================================================
    #  定时（计划）结束
    # ============================================================

    # ============================================================
    #  顶部
    # ============================================================
    # ============================================================
    #  ★ v1.0.24：登录账号（顶部头像/昵称 + 我的账号 + 管理账号）
    # ============================================================
    def _ui_colors(self) -> dict:
        """把当前主题的颜色给 login_ui / admin_panel 用（它们不认识 app 的全局变量）。"""
        return {
            "bg": BG, "card": CARD, "card2": CARD2, "line": LINE, "text": TEXT,
            "muted": MUTED, "accent": ACCENT, "ok": OK, "warn": WARN, "err": ERR, "chip": CHIP,
        }

    def refresh_user_chip(self) -> None:
        """刷新顶部「头像 + 昵称（等级）」—— 改完昵称/头像后立刻反映到这里。"""
        user = self.user or {}
        # ★ v1.0.24：**重新从 users.json 读一遍**（改昵称/换头像后不用重启就生效）
        try:
            fresh = self.users.get(str(user.get("account") or ""))
            if fresh:
                self.user = fresh
                user_accounts.set_current(fresh)
                user = fresh
        except Exception:  # noqa: BLE001
            pass
        try:
            self.root.title(login_ui.title_with_user(user, APP_VERSION))
        except Exception:  # noqa: BLE001
            pass
        label = getattr(self, "acc_label", None)
        if label is None:
            return
        try:
            label.configure(text=user_accounts.display_name(user))
        except Exception:  # noqa: BLE001
            pass
        icon = getattr(self, "acc_avatar", None)
        if icon is None:
            return
        photo = None
        try:
            photo = admin_panel.thumb_photo(self.users.avatar_file(str(user.get("account") or "")), 20)
        except Exception:  # noqa: BLE001
            photo = None
        try:
            if photo is not None:
                self._acc_photo = photo      # 防 GC
                icon.configure(image=photo, text="", width=0, height=0)
            else:
                self._acc_photo = None
                icon.configure(image="", text=admin_panel.first_letter(user.get("nickname")),
                               width=2, height=1)
        except Exception:  # noqa: BLE001
            pass

    def _open_my_account(self):
        """👤 我的账号：改昵称 / 换头像 / 改密码（只改自己）。"""
        try:
            win = admin_panel.open_my_account(self)
        except Exception as exc:  # noqa: BLE001
            self.log.debug("打开「我的账号」失败：%s", exc)
            self._flash(f"打开「👤 我的账号」失败：{exc}", "err")
            return None
        self.my_account_win = win
        return win

    def _open_admin_panel(self):
        """👥 管理账号（**只有开发程序员**；其它账号连按钮都没建，这里再兜一层）。"""
        if not user_accounts.can_manage_users((self.user or {}).get("level")):
            self._flash(user_accounts.permission_error("打开「👥 管理账号」面板"), "err")
            return None
        try:
            panel = admin_panel.open_admin_panel(self)
        except Exception as exc:  # noqa: BLE001
            self.log.debug("打开「管理账号」失败：%s", exc)
            self._flash(f"打开「👥 管理账号」失败：{exc}", "err")
            return None
        self.admin_win = panel
        return panel

    # ============================================================
    #  ★ v1.0.27：账号中心（在线/离线 + 心跳 + 被踢/改密码立刻回登录窗）
    # ============================================================
    def _apply_net_mode(self) -> str:
        """把当前在线状态画到顶部小标签，返回写进去的文字。

        三种：
            · `online`       → 「在线」（绿，服务器验证过）
            · `offline`      → 「离线（未验证）」（登录时就连不上服务器，走本地缓存）
            · `offline_net`  → 「离线」（本来在线，心跳连续失败 → 不掉线、只标记）
        """
        self.net_online = bool(self.net_mode == "online" and self.login_token)
        if self.net_online:
            text, color = login_flow.LABEL_ONLINE, OK
        elif self.net_mode == "offline":
            text, color = login_flow.LABEL_OFFLINE, WARN
        else:
            text, color = login_flow.LABEL_OFFLINE_SHORT, WARN
        label = getattr(self, "net_label", None)
        if label is not None:
            try:
                label.configure(text=text, fg=color)
            except Exception:  # noqa: BLE001
                pass
        return text

    def _start_heartbeat(self):
        """★ 在线才起心跳（每 10 秒）；离线 / --selftest / --no-login **一个包都不发**。"""
        if self.net_mode != "online" or not self.login_token:
            if self.log is not None:
                try:
                    self.log.info("心跳未启动：当前是「%s」模式（离线不联网）",
                                  self._apply_net_mode())
                except Exception:  # noqa: BLE001
                    pass
            return None
        if self.hb is not None and self.hb.is_running():
            return self.hb
        try:
            self.hb = session_monitor.HeartbeatMonitor(
                token=self.login_token,
                interval=10.0,
                max_failures=3,
                on_lost=self._on_hb_lost,
                on_offline=self._on_hb_offline,
                on_online=self._on_hb_online,
                logger=self.log,
                name="dsh-account-heartbeat",
            )
            self.hb.start()
            self.log.info("心跳已启动：每 10 秒一次（账号 %s｜设备 %s）",
                          (self.user or {}).get("account") or "?",
                          accounts_api.device_id())
        except Exception as exc:  # noqa: BLE001
            self.hb = None
            self.log.warning("启动心跳失败（忽略）：%s", exc)
        return self.hb

    def _stop_heartbeat(self) -> None:
        try:
            if self.hb is not None:
                self.hb.stop(wait=0.0)
                self.hb = None
        except Exception:  # noqa: BLE001
            pass

    # ---- 心跳回调（在**后台线程**里被调用，只入队，不碰 Tk）----
    def _on_hb_lost(self, reason: str, result=None) -> None:
        self._hb_queue.put(("lost", reason, result))

    def _on_hb_offline(self, streak: int, result=None) -> None:
        self._hb_queue.put(("offline", streak, result))

    def _on_hb_online(self, result=None) -> None:
        self._hb_queue.put(("online", 0, result))

    def _pump_heartbeat_queue(self) -> None:
        """Tk 主线程每 0.5 秒取一次心跳事件 → 在主线程里改界面（绝不跨线程动控件）。"""
        self._hb_job = None
        while True:
            try:
                kind, payload, result = self._hb_queue.get_nowait()
            except queue.Empty:
                break
            except Exception:  # noqa: BLE001
                break
            try:
                if kind == "lost":
                    self._handle_hb_lost(str(payload), result)
                elif kind == "offline":
                    self._handle_hb_offline(int(payload), result)
                elif kind == "online":
                    self._handle_hb_online(result)
            except Exception as exc:  # noqa: BLE001
                try:
                    self.log.warning("处理心跳事件失败（忽略）：%s", exc)
                except Exception:  # noqa: BLE001
                    pass
        try:
            self._hb_job = self.root.after(500, self._pump_heartbeat_queue)
        except Exception:  # noqa: BLE001
            self._hb_job = None

    def _handle_hb_offline(self, streak: int, result=None) -> None:
        if self.net_mode != "online" and self.net_mode == "offline_net":
            return
        self.net_mode = "offline_net"
        text = self._apply_net_mode()
        msg = ("⚠ 服务器连不上（心跳连续 %d 次失败，约 %d 秒）→ 顶部已标「%s」，"
               "**任务继续跑**，网络恢复会自动变回「在线」" % (int(streak), int(streak) * 10, text))
        try:
            self.log.warning(msg)
        except Exception:  # noqa: BLE001
            pass
        try:
            self._flash(msg, "err")
        except Exception:  # noqa: BLE001
            pass

    def _handle_hb_online(self, result=None) -> None:
        if self.net_mode == "online":
            return
        self.net_mode = "online"
        text = self._apply_net_mode()
        try:
            self.log.info("心跳恢复：服务器又能连上了 → 顶部改回「%s」", text)
            self._flash("✔ 服务器连接已恢复（顶部「%s」）" % text, "ok")
        except Exception:  # noqa: BLE001
            pass

    def _handle_hb_lost(self, reason: str, result=None) -> None:
        """心跳 401（改密码 / 被踢 / 过期）→ **立刻**停任务 + 关主界面 + 弹登录窗。"""
        text = session_monitor.reason_text(reason)
        try:
            self.log.warning("心跳 401（reason=%s）：%s → 立刻停止任务、关闭主界面、重新登录",
                             reason, text)
        except Exception:  # noqa: BLE001
            pass
        self._force_relogin("%s，请重新登录" % text)

    def _force_relogin(self, hint: str = ""):
        """被踢/改密码后的强制重新登录（**先停任务，再关主界面，最后弹登录窗**）。

        返回重新登录后的 user；用户取消 → None（并且销毁主窗口 = 退出程序）。
        """
        if self._relogin_busy:
            return None
        self._relogin_busy = True
        # ① 停心跳（别让它在登录窗期间再打）
        self._stop_heartbeat()
        # ② 等同点「⏹ 停止运行」：停所有任务（含养号监测）
        try:
            self._stop()
        except Exception as exc:  # noqa: BLE001
            try:
                self.log.warning("强制停止任务出错（忽略）：%s", exc)
            except Exception:  # noqa: BLE001
                pass
        # ③ 清掉本地会话 + 关掉所有子窗口
        accounts_api.clear_session()
        for name in ("admin_win", "my_account_win", "mon_win"):
            win = getattr(self, name, None)
            if win is None:
                continue
            try:
                win.close()
            except Exception:  # noqa: BLE001
                pass
            try:
                setattr(self, name, None)
            except Exception:  # noqa: BLE001
                pass
        # ④ 关闭主界面（隐藏 + 撤掉当前身份；重新登录后整块重建）
        try:
            self.root.withdraw()
        except Exception:  # noqa: BLE001
            pass
        user_accounts.clear_current()
        login_flow.clear_last_result()
        try:
            self.log.warning("主界面已关闭 → 重新弹登录窗（提示：%s）", hint)
        except Exception:  # noqa: BLE001
            pass
        # ⑤ 弹登录窗（错误行显示原因）
        try:
            user = run_login_gate(self.root, self.users, self.log, self.timeline,
                                  cfg=self.cfg, hint=hint)
        except Exception as exc:  # noqa: BLE001
            try:
                self.log.error("重新登录窗口出错：%s", exc)
            except Exception:  # noqa: BLE001
                pass
            user = None
        if user is None:
            try:
                self.log.warning("重新登录被取消 → 退出程序")
            except Exception:  # noqa: BLE001
                pass
            try:
                self.root.destroy()
            except Exception:  # noqa: BLE001
                pass
            self._relogin_busy = False
            return None
        # ⑥ 重新登录成功 → 刷新身份 + 重建界面 + 重新起心跳
        self.user = dict(user)
        user_accounts.set_current(self.user)
        self.login_result = login_flow.last_result()
        self.net_mode = "online" if str(self.login_result.get("mode")) == "online" else "offline"
        self.login_token = str(self.login_result.get("token") or "")
        try:
            self._rebuild_ui()
        except Exception as exc:  # noqa: BLE001
            try:
                self.log.warning("重新登录后重建界面失败：%s", exc)
            except Exception:  # noqa: BLE001
                pass
        self._apply_net_mode()
        try:
            self.root.title(login_ui.title_with_user(self.user, APP_VERSION))
            self.root.deiconify()
            self.root.lift()
        except Exception:  # noqa: BLE001
            pass
        self._relogin_busy = False
        self._start_heartbeat()
        try:
            self.log.info("重新登录成功：%s（%s）", user_accounts.display_name(self.user),
                          self._apply_net_mode())
            self._flash("✔ 已重新登录：" + user_accounts.display_name(self.user), "ok")
        except Exception:  # noqa: BLE001
            pass
        return user

    def _build_header(self) -> None:
        bar = tk.Frame(self.root, bg=BG)
        bar.pack(fill="x", padx=16, pady=(12, 6))

        tk.Label(bar, text="抖音自动化助手", bg=BG, fg=TEXT, font=FONT_T).pack(side="left")

        self.tab_chat_btn = self._tab_button(bar, "对话", lambda: self._show_tab("chat"))
        self.tab_console_btn = self._tab_button(bar, "控制台", lambda: self._show_tab("console"))
        # ★ v1.0.38：控制台 → 分组 → 账号库 → 数据面板
        self.tab_group_btn = self._tab_button(bar, "分组", lambda: self._show_tab("group"))
        self.tab_group_btn.pack(side="left", padx=(2, 0))
        self.tab_lib_btn = self._tab_button(bar, "账号库", lambda: self._show_tab("lib"))
        self.tab_lib_btn.pack(side="left", padx=(2, 0))
        self.tab_dash_btn = self._tab_button(bar, "数据面板", lambda: self._show_tab("dash"))
        # ★ v1.0.37：独立「日志」页签
        self.tab_log_btn = self._tab_button(bar, "日志", lambda: self._show_tab("log"))
        try:
            self.tab_log_btn.pack(side="left", padx=(2, 0))
        except Exception:  # noqa: BLE001
            pass

        # ★ v1.4.9：右边这一串按钮（回收站/定时/检查更新/设置/主题/状态）窗口一窄
        #   就会被挤出屏幕、彻底点不到。这里整体套一个**可横向滚动**的容器兜底。
        #   ★ v1.5.6（用户要求）：顶部栏这条横向滚动条改成**永远显示**——
        #     用户反馈"没看到可拖的滑块，有时候还是被挡住"。所以：
        #       · 不再"放得下就 pack_forget"，滑块一直看得见（放得下时占满整条 = 没有更多内容）；
        #       · 高度 14px（≥12），颜色跟着主题（scrollbar(always_visible=True)）；
        #       · 拖滑块 / 滚轮 / 点槽都能用，最右边的「设置」一定滚得到。
        #   pack 顺序说明：side="right" 是"后 pack 的排更左"，所以这里**倒着**摆，
        #   屏幕上从左到右就是 …[🗑 回收站][⏰ 定时][检查更新][设置]。
        #   ★ v1.5.1：原来夹在「⏰ 定时」和「检查更新」之间的「🌱 养号监测」按用户要求去掉了
        #     （控制台里还有两个入口，面板功能一点没少）。
        #   ★ 另外把这一排的间距/内边距收紧了 ~30px：这样最小窗口（900）下整排也放得下，
        #     滚动条只在更极端的情况下才需要拖。
        # 状态灯（● 空闲 / ● 运行中…）：放在 bar 上、hview **之外**，
        #   ★ v1.5.8：以前它在可横滚的条子里，窗口一窄就被滚出可视区，
        #   "运行中/空闲" 直接看不见。挪出来 + 不参与换行 = 永远看得见，也不占按钮的宽度。
        #   ★ v1.0.8（用户要求）：状态灯和「运行时长」上下叠成一个小盒子 ——
        #     运行时长从控制台底部搬到状态灯**正下方**（side="top" 保证一上一下）。
        #     纯布局搬家：文案与刷新完全沿用 format_run_time() / _pump_run_time()。
        self.status_box = tk.Frame(bar, bg=BG)
        self.status = tk.Label(self.status_box, text="● 空闲", bg=CARD2, fg=MUTED, font=FONT_S, padx=8, pady=4)
        self.status.pack(side="top", anchor="e")
        self.run_time_label = tk.Label(
            self.status_box, text="上次任务用时 --:--:--（还没跑过任务）", bg=BG, fg=MUTED, font=FONT_S,
            anchor="e", justify="right",
        )
        self.run_time_label.pack(side="top", anchor="e", pady=(2, 0))

        hview = tk.Frame(bar, bg=BG)
        hview.pack(side="left", fill="x", expand=True)
        self._hview = hview
        #   ★ v1.5.8 修复"界面无响应"：**绝不在 <Configure> 回调里改自身几何**。
        #   上一版把 hcanvas 的高度/itemconfigure(width)/scrollregion 写进了
        #   <Configure> 处理函数，而那些 configure 又会再次触发 <Configure>
        #   → Tk 事件自触发死循环 → 进程 100% CPU、界面永久无响应。
        #   现在退回 v1.5.7 的**简单单行**形态：按钮照旧 pack、不自动换行、
        #   滚动条常显，滚动范围只在窗口尺寸真的变了以后用 after_idle 设一次。
        hcanvas = tk.Canvas(hview, bg=BG, highlightthickness=0, bd=0, height=30)
        self._hcanvas = hcanvas
        # 固定 14px 的槽 + 常显滑块；颜色跟主题（always_visible 走 LINE/CHIP 色）
        hbar = scrollbar(
            hview, command=hcanvas.xview, orient="horizontal",
            width=HEADER_BAR_H, always_visible=True,
        )
        hcanvas.configure(xscrollcommand=hbar.set)
        # ★ v1.5.6：**先** pack 滚动条（占住底部 14px），再 pack canvas 填满上面 ——
        #   这样内容变高时不会把滚动条顶出可视区（老代码"按需 pack"就是这里最容易看不见）。
        hbar.pack(side="bottom", fill="x")
        self._hbar = hbar
        hcanvas.pack(side="top", fill="x")
        hstrip = tk.Frame(hcanvas, bg=BG)
        _hwin = hcanvas.create_window((0, 0), window=hstrip, anchor="nw")

        # ★ v1.5.8：状态灯（连着它下面的运行时长）最后 pack（side="right"）→ 它在最右；
        #   hview 吃掉剩下的宽度。★ v1.0.8：改 pack status_box（status 现在装在盒子里）。
        self.status_box.pack(side="right", padx=(10, 0))

        self._header_buttons: dict = {}

        # ★ v1.5.8 死循环修复的核心：**这里不在 <Configure> 里改几何**。
        #   老代码在 <Configure> 回调里 configure(height=…)/itemconfigure(width=…)
        #   /configure(scrollregion=…) → 每次都再次触发 <Configure> → 死循环。
        #   现在改成：记录最新宽度 + 防抖，真正的几何只由 after_idle 里的
        #   _hfit_apply() 做一次，而且**加值比较**（值没变就直接 return），
        #   保证"改几何"这个动作不会再连锁触发自己。
        _hfit_state = {"avail": 0, "pending": False, "applied": None}

        def _hfit_measure(_e=None):
            """只**测量**，绝不改几何 —— 安全，可以被 <Configure> 反复调用。"""
            try:
                w = int(hstrip.winfo_reqwidth())
                if w > 1:
                    _hfit_state["avail"] = w
            except Exception:  # noqa: BLE001
                return
            if not _hfit_state["pending"]:
                _hfit_state["pending"] = True
                try:
                    hcanvas.after_idle(_hfit_apply)   # 攒到空闲时再动几何
                except Exception:  # noqa: BLE001
                    _hfit_state["pending"] = False

        def _hfit_apply():
            """把 scrollregion 对齐到"内容宽 × 可视宽"，同一组值只应用一次。"""
            _hfit_state["pending"] = False
            try:
                strip_w = max(1, int(_hfit_state["avail"]) or 1)
                vis_w = max(1, int(hcanvas.winfo_width()))
                region_w = max(strip_w, vis_w)
                key = (region_w, max(1, int(hstrip.winfo_reqheight())))
                if key == _hfit_state["applied"]:
                    return                        # ★ 值没变 → 一个 configure 都不发
                _hfit_state["applied"] = key
                hcanvas.coords(_hwin, 0, 0)
                if not getattr(hcanvas, "_dy_w_set", False):
                    hcanvas.itemconfigure(_hwin, width=strip_w)
                    hcanvas._dy_w_set = True
                hcanvas.configure(scrollregion=(0, 0, region_w, key[1]))
            except Exception:  # noqa: BLE001
                pass

        # ★ v1.5.8：只绑"内容变了"（strip 的 Configure）；**不绑 hcanvas 自身的
        #   <Configure>** —— 因为 _hfit_apply 会改 scrollregion，绑在 canvas 上
        #   就等于"自己触发自己"。窗口缩放时 Tk 会自动更新 canvas 的滚动范围。
        hstrip.bind("<Configure>", _hfit_measure)
        hview.bind("<Configure>", _hfit_measure)

        def _hwheel(event):
            """★ v1.5.8：鼠标在顶部栏内 → **一律横滚顶部栏并吃掉事件**。

            v1.4.9 的 `_wheel_hscroll` 只在"确实还有得横滚"时才 return "break"，
            没得滚就把事件放行给外层控制台。用户的实际感受是"在顶部栏滚，界面上下跳"
            —— 所以这里改成：只要鼠标在顶部栏里，就归顶部栏管，绝不落到控制台。
            """
            try:
                delta = int(getattr(event, "delta", 0) or 0)
                if delta:
                    hcanvas.xview_scroll(int(-1 * (delta / 120)) or (-1 if delta > 0 else 1), "units")
            except Exception:  # noqa: BLE001
                return None
            return "break"

        hcanvas.bind("<MouseWheel>", _hwheel)
        hstrip.bind("<MouseWheel>", _hwheel)
        # 鼠标停在**滚动条本体/槽**上滚也要能横滚（老代码只绑了 canvas 与 hstrip）。
        hbar.bind("<MouseWheel>", _hwheel)
        hbar.bind("<Enter>", lambda _e: hview.bind("<MouseWheel>", _hwheel))
        hbar.bind("<Leave>", lambda _e: hview.unbind("<MouseWheel>"))
        try:
            hstrip._dy_hcanvas = hcanvas      # 供滚轮路由认"我在顶部栏里"
            hcanvas._dy_hbar = hbar
        except Exception:  # noqa: BLE001
            pass
        self._header_view, self._header_canvas, self._header_strip = hview, hcanvas, hstrip

        # ---- 按钮都放在 strip_anchor 里（倒序 pack，后 pack 的排更左）----
        #   ★ v1.5.8 修复：退回 v1.5.7 的**简单单行**形态 —— 按钮照旧 pack，
        #   不做自动换行、不搬容器、不在 <Configure> 里重排。
        #   （换行那套 grid 重排既造成了 Configure 死循环，也把"放不下就被挡"
        #     的旧问题换成了"界面卡死"的新问题；用户明确要求宁可有按钮被挡。）
        strip_anchor = tk.Frame(hstrip, bg=BG)
        self._hstrip = strip_anchor
        strip_anchor.pack(side="left", fill="x", expand=True)

        def _hbtn(text, cmd, **kw):
            """顶部栏按钮：单排、side="right" 倒序 pack（后 pack 的排更左）。"""
            opts = dict(bg=CARD2, fg=TEXT, font=FONT_S, relief="flat", activebackground=LINE,
                        activeforeground=TEXT, padx=9, pady=4, cursor="hand2")
            opts.update(kw)
            btn = tk.Button(strip_anchor, text=text, command=cmd, **opts)
            btn.pack(side="right", padx=(6, 0))
            return btn

        # ---- ★ v1.0.24：当前登录账号（头像 + 昵称（等级））+ 我的账号 +（仅开发程序员）管理账号 ----
        #   这一排是 side="right" **倒着** pack 的 → 先建的排更右，所以账号信息在最右边。
        self.acc_chip = tk.Frame(strip_anchor, bg=CARD2)
        self.acc_chip.pack(side="right", padx=(6, 0))
        self.acc_avatar = tk.Label(self.acc_chip, text="", bg=CARD2, fg=TEXT, font=FONT_S, width=2)
        self.acc_avatar.pack(side="left", padx=(7, 3), pady=3)
        self.acc_label = tk.Label(self.acc_chip, text="", bg=CARD2, fg=TEXT, font=FONT_S)
        self.acc_label.pack(side="left", padx=(0, 4))
        # ★ v1.0.27：在线状态小标签（「在线」绿 / 「离线（未验证）」米黄 / 「离线」米黄）
        self.net_label = tk.Label(self.acc_chip, text="", bg=CARD2, fg=MUTED, font=FONT_S)
        self.net_label.pack(side="left", padx=(0, 8))
        self._acc_photo = None
        # 👤 我的账号（**每个人**都有：改昵称 / 换头像 / 改密码）
        self.btn_my_account = _hbtn("👤 我的账号", self._open_my_account)
        self._header_buttons["my_account"] = self.btn_my_account
        # 👥 管理账号（**只有开发程序员**）：其它账号**连按钮都不建**（用户要求"完全没有这个按钮"）
        self.btn_admin = None
        if user_accounts.can_manage_users((self.user or {}).get("level")):
            self.btn_admin = _hbtn("👥 管理账号", self._open_admin_panel)
            self._header_buttons["admin"] = self.btn_admin
        self.refresh_user_chip()
        # ★ v1.0.27：把「在线 / 离线（未验证）」画到顶部（登录模式来自 login_flow）
        self._apply_net_mode()

        # 主题切换（简单几套配色，随时换）—— 最靠左
        self.v_theme = tk.StringVar(value=self.theme)
        theme_menu = tk.OptionMenu(strip_anchor, self.v_theme, *THEMES.keys(), command=self._switch_theme)
        theme_menu.configure(bg=CARD2, fg=TEXT, relief="flat", highlightthickness=0, font=FONT_S,
                             activebackground=LINE, activeforeground=TEXT, padx=4, width=7)
        theme_menu["menu"].configure(bg=CARD2, fg=TEXT, font=FONT_S)
        theme_menu.pack(side="right", padx=(6, 0))
        self._header_buttons["theme"] = theme_menu

        # ⚙ 设置 —— 最靠右
        self._header_buttons["settings"] = _hbtn("设置", self._open_settings)

        # 检查更新（只替换程序，账号/数据/设置都会保留）
        self.btn_update = _hbtn("检查更新", self._check_update_clicked)
        self._header_buttons["update"] = self.btn_update

        # ★ v1.0.14（用户要求）：**「养号监测」独立入口已移除** —— 它并入「新作品监测（推荐四连）」，
        #   控制台 / 顶部栏只留**一个**入口（就是控制台里那个勾选框 + 开始按钮）。
        #   "养号监测"这个说法**保留为别名**：智能体/文档里说「养号监测」= 跑同一个引擎。
        #   （为了让老的自动化脚本不炸，这里保留同名方法名，点它只弹一句说明。）

        # ⏰ 定时：到点自动跑预设 / 开机自启 / 起止时间（顶部栏，一眼能找到）
        self._header_buttons["schedule"] = _hbtn("⏰ 定时", self._open_schedule)

        # 回收站（放顶部栏，永远看得见；控制台账号库里也有一个入口）
        self._header_buttons["trash"] = _hbtn("🗑 回收站", self._open_trash)

        # ★ v1.0.33（任务 C）：顶部栏加「🧵 任务」—— 看同时跑的几个任务，并单独停止某一个。
        #   side="right" 倒序 pack，所以建在这里 → 屏幕上出现在「🗑 回收站」左边。
        self._header_buttons["tasks"] = _hbtn("🧵 任务", self._open_tasks_window)

        # ★ v1.5.3（用户要求）：顶部栏加「⏹ 停止运行」，位置在**回收站左边**。
        #   注意：这一排是 side="right" **倒着** pack 的（后 pack 的排更左），
        #   所以这里必须放在「🗑 回收站」**之后**建，屏幕上才会出现在它左边。
        #   点击走的就是 v1.5.0 的强制停止逻辑（self._stop），没有新写一套。
        self.btn_stop_top = _hbtn("⏹ 停止运行", self._stop_top)
        self.btn_stop_top.configure(state="disabled", disabledforeground=MUTED)
        self._header_buttons["stop"] = self.btn_stop_top

        # ★ v1.0.8（用户要求）：顶部栏再加一个「▶ 运行」，位置在「⏹ 停止运行」**左边**。
        #   同样是 side="right" 倒着 pack → 必须建在「⏹ 停止运行」**之后**，
        #   屏幕上才会排在它左边（顺序变成 …[▶ 运行][⏹ 停止运行][🗑 回收站][⏰ 定时]…）。
        #   点击走的就是控制台原来那个 _run()（一行新业务逻辑都没有）。
        #   ★ 文案保持「▶ 运行 / ⏹ 停止运行」全称，不缩成「⏹ 停止」：顶部栏本来就有
        #     常显横向滚动条（v1.5.6），多一个按钮只是多滚一点；缩短文案反而会让
        #     "停止运行"没那么一眼看懂，得不偿失。
        self.btn_run_top = _hbtn(
            "▶ 运行", self._run_top, bg=ACCENT, fg="#ffffff",
            activebackground=ACCENT, activeforeground="#ffffff", disabledforeground=MUTED,
        )
        self._header_buttons["run"] = self.btn_run_top

        # ★ v1.0.16（任务 A·保底手段）：控制台顶部「🖥 显示浏览器窗口」——
        #   用户原话：「弹窗锁得太死了，我点击窗口能够给我弹出的」。
        #   平时窗口在后台（离屏/最小化），你随时可以点这个按钮把该账号窗口
        #   **挪到屏幕内居中 + 正常 + 置前**，并暂停自动收纳 10 分钟。
        #   同样按 side="right" 倒序 pack → 屏幕上它在「▶ 运行」**左边**（最靠左、最好找）。
        self.btn_show_window = _hbtn("🖥 显示全部浏览器窗口", self._show_browser_window)
        self._header_buttons["show_window"] = self.btn_show_window

        # ★ v1.0.28（本轮·D）：控制台顶部加一小段说明文字 ——
        #   用户口径③：「新增全局快捷键 Ctrl+Alt+D：任何位置按一下，把所有窗口弹到屏幕内可见」。
        #   这一行是**常显**的提示（写在按钮旁边，横滚一下就能看到），
        #   免得用户不知道有这个快捷键（点「🖥 显示全部浏览器窗口」按钮也是同一个动作）。
        self.hotkey_hint = tk.Label(
            strip_anchor, text="快捷键 Ctrl+Alt+D 可叫出全部浏览器窗口",
            bg=BG, fg=MUTED, font=FONT_S, anchor="w",
        )
        self.hotkey_hint.pack(side="right", padx=(10, 4))
        self._header_buttons["hotkey_hint"] = self.hotkey_hint

        # ★ v1.0.17（紧急修复）：控制台顶部「🌐 打开登录窗口」——
        #   用户原话：「我需要**打开浏览器的窗口**啊，**窗口打不开我连登录账号都不可以**」。
        #   **不需要任务在跑**：有运行中的窗口 → 挪到屏幕内 + 正常 + 置前；
        #   没有 → 用该账号**自己的 profile** 启动一个**可见**窗口打开 douyin.com，
        #   让你直接扫码登录（窗口保持可见，直到你手动关闭或登录成功）。
        #   同样 side="right" 倒序 pack → 屏幕上它在「🖥 显示浏览器窗口」**左边**。
        self.btn_login_window = _hbtn("🌐 打开登录窗口", self._open_login_window)
        self._header_buttons["login_window"] = self.btn_login_window

        # ★ v1.0.36：新版界面 → 顶栏收纳（运行/停止/设置/更多）
        self._apply_new_header()

        # ★ v1.5.8 死循环修复：这里以前是「自动换行」那一整套
        #   （strip_wrap / strip_wrap3 容器 + _place/_split_rows/_header_layout
        #   在 <Configure> 里 pack_forget + grid 重排）。它每被调用一次就改一次
        #   子控件几何 → 又触发 <Configure> → 无限循环 → 界面无响应。
        #   整段删除，退回 v1.5.7 的简单单行布局；按钮太靠右被挡时用
        #   顶部栏那条**常显的横向滚动条**拖出来。

        # ★ v1.5.8：**递归**把滚轮绑到顶部栏的每一个子控件上（按钮/标签/菜单/
        #   菜单项/状态条/滚动条本身），这样鼠标停在哪都不会漏。
        #   注意顺序：这一句必须在所有子控件建完之后，否则后建的控件绑不上。
        self._bind_hwheel_recursive(hstrip, hcanvas)
        for _extra in (hcanvas, hbar, hview, self.status):
            try:
                _extra.bind("<MouseWheel>", _hwheel, add="+")
            except Exception:  # noqa: BLE001
                pass

        self.msg = tk.Label(self.root, text="", bg=CARD, fg=TEXT, font=FONT_S, anchor="w", padx=12, pady=6)
        self.msg.pack(fill="x", padx=16)
        self.msg.pack_forget()

    def _tab_button(self, parent, text, cmd):
        btn = tk.Button(
            parent, text=text, command=cmd, bg=BG, fg=MUTED, font=FONT,
            relief="flat", activebackground=CARD2, activeforeground=TEXT, padx=14, pady=4, cursor="hand2",
        )
        btn.pack(side="left", padx=(12, 0))
        return btn

    def _show_tab(self, which: str) -> None:
        self._tab = which
        self.chat_frame.pack_forget()
        self.console_frame.pack_forget()
        self.dash_frame.pack_forget()
        for _f in (getattr(self, "group_frame", None), getattr(self, "lib_frame", None)):
            try:
                _f.pack_forget()
            except Exception:  # noqa: BLE001
                pass
        try:
            self.log_frame.pack_forget()
        except Exception:  # noqa: BLE001
            pass
        for name, btn in (
            ("chat", self.tab_chat_btn),
            ("console", self.tab_console_btn),
            ("group", getattr(self, "tab_group_btn", None)),
            ("lib", getattr(self, "tab_lib_btn", None)),
            ("dash", self.tab_dash_btn),
            ("log", getattr(self, "tab_log_btn", None)),
        ):
            if btn is None:
                continue
            btn.configure(fg=TEXT if name == which else MUTED, bg=CARD2 if name == which else BG)
        if which == "chat":
            self.chat_frame.pack(fill="both", expand=True, padx=16, pady=(4, 12))
        elif which == "dash":
            self.dash_frame.pack(fill="both", expand=True, padx=16, pady=(4, 12))
            self.refresh_dashboard()
        elif which == "group":
            self.group_frame.pack(fill="both", expand=True, padx=16, pady=(4, 12))
            try:
                self._render_group_page()
            except Exception:  # noqa: BLE001
                pass
        elif which == "lib":
            self.lib_frame.pack(fill="both", expand=True, padx=16, pady=(4, 12))
            try:
                self._render_library_page()
            except Exception:  # noqa: BLE001
                pass
        elif which == "log":
            self.log_frame.pack(fill="both", expand=True, padx=16, pady=(4, 12))
        else:
            self.console_frame.pack(fill="both", expand=True, padx=16, pady=(4, 12))

    # ==================== ★ v1.0.36 新版界面（深色专业风） ====================
    def _hdr_btn(self, text, cmd, primary: bool = False):
        """新版顶栏按钮（统一高度/内边距；主按钮用强调色）。"""
        opts = dict(bg=(ACCENT if primary else CARD2), fg=("#ffffff" if primary else TEXT),
                    font=FONT_S, relief="flat", activebackground=(ACCENT if primary else LINE),
                    activeforeground=TEXT, padx=12, pady=5, cursor="hand2")
        return tk.Button(self._hstrip, text=text, command=cmd, **opts)

    def _apply_new_header(self) -> None:
        """把一排十几个按钮收成：运行 / 停止 / 设置 / ⋯更多（+ 账号 chip）。"""
        if not getattr(self, "_new_ui", True):
            return
        try:
            for key in ("theme", "update", "schedule", "trash", "tasks", "show_window",
                        "login_window", "my_account", "admin", "settings", "hotkey_hint"):
                w = self._header_buttons.get(key)
                if w is not None:
                    try:
                        w.pack_forget()
                    except Exception:  # noqa: BLE001
                        pass
            try:
                self._hbar.pack_forget()          # 不再需要横向滚动条
            except Exception:  # noqa: BLE001
                pass
            # ★ v1.0.36 修复（用户报顶部按钮根本看不到）：不要把 canvas 高度设成 0！
            #   那一排按钮就画在这个 canvas 里（hstrip → strip_anchor），高度 0 = 整排不可见。
            #   这里只把高度固定成一行按钮的高度，并让 canvas 窗口按新内容宽重新贴合。
            # ★ v1.0.36 修复（用户报"顶部按钮根本看不到"）：
            #   按钮画在 canvas 里；canvas 窗口宽度被旧逻辑设成"改版前的宽"(418)，新内容要 592
            #   → 左侧「▶ 运行 / ⏹ 停止 / ⚙ 设置」被裁掉。改成跟着内容自动贴合。
            def _fit_header(_e=None):
                try:
                    items = list(self._hcanvas.find_all())
                    if not items:
                        return
                    w = max(1, int(self._hstrip.winfo_reqwidth()))
                    h = max(32, int(self._hstrip.winfo_reqheight()) + 2)
                    if str(self._hcanvas.itemcget(items[0], "width")) != str(w):
                        self._hcanvas.itemconfigure(items[0], width=w)
                        self._hcanvas.configure(scrollregion=(0, 0, w, h))
                    if int(self._hcanvas.cget("height")) != h:
                        self._hcanvas.configure(height=h)
                    # ★ 宽度也要跟着内容走：canvas 默认宽 378，不设的话右边账号 chip 会被裁
                    try:
                        if int(self._hcanvas.cget("width")) < w:
                            self._hcanvas.configure(width=w)
                    except Exception:  # noqa: BLE001
                        pass
                except Exception:  # noqa: BLE001
                    pass

            self._hcanvas.configure(height=40)
            self._hcanvas._dy_w_set = True      # 阻止旧的 _hfit_apply 再改宽
            try:
                self._hstrip.bind("<Configure>", _fit_header, add="+")
            except Exception:  # noqa: BLE001
                pass
            for _delay in (0, 80, 250):
                try:
                    self._hcanvas.after(_delay, _fit_header)
                except Exception:  # noqa: BLE001
                    pass
            self.btn_more = self._hdr_btn("⋯ 更多", self._more_menu_popup)
            self.btn_settings2 = self._hdr_btn("⚙ 设置", self._open_settings)
            try:
                self.btn_run_top.configure(padx=14, pady=5)
            except Exception:  # noqa: BLE001
                pass
            for w in list(self._hstrip.winfo_children()):
                try:
                    w.pack_forget()
                except Exception:  # noqa: BLE001
                    pass
            # side="right" → 先 pack 的在最右；屏幕上从左到右：
            # [▶ 运行][⏹ 停止运行][⚙ 设置][⋯ 更多][👤 账号+在线]
            self.acc_chip.pack(side="right", padx=(10, 0))
            self.btn_more.pack(side="right", padx=(6, 0))
            self.btn_settings2.pack(side="right", padx=(6, 0))
            self.btn_stop_top.pack(side="right", padx=(6, 0))
            self.btn_run_top.pack(side="right", padx=(6, 0))
            try:
                self.tab_log_btn.pack_forget()      # 日志页签放在左侧页签行（下面单独排）
            except Exception:  # noqa: BLE001
                pass
            try:
                self._header_buttons["more"] = self.btn_more
            except Exception:  # noqa: BLE001
                pass
        except Exception as exc:  # noqa: BLE001
            try:
                self.log.debug("新版顶栏应用失败（保持旧布局）：%s", exc)
            except Exception:  # noqa: BLE001
                pass

    def _more_menu_popup(self) -> None:
        """「⋯ 更多」菜单：原来散在顶栏的功能都在这里。"""
        menu = tk.Menu(self.root, tearoff=0, bg=CARD2, fg=TEXT, font=FONT_S,
                       activebackground=LINE, activeforeground=TEXT)
        if getattr(self, "btn_my_account", None) is not None:
            menu.add_command(label="👤 我的账号", command=self._open_my_account)
        if getattr(self, "btn_admin", None) is not None:
            menu.add_command(label="👥 管理账号", command=self._open_admin_panel)
        menu.add_separator()
        menu.add_command(label="🗒 日志页", command=lambda: self._show_tab("log"))
        menu.add_command(label="📚 账号库", command=self._open_account_library)
        menu.add_command(label="🧵 任务（多任务）", command=self._open_tasks_window)
        menu.add_command(label="🗑 回收站", command=self._open_trash)
        menu.add_command(label="⏰ 定时", command=self._open_schedule)
        menu.add_separator()
        menu.add_command(label="🖥 显示全部浏览器窗口", command=self._show_browser_window)
        menu.add_command(label="🌐 打开登录窗口", command=self._open_login_window)
        menu.add_separator()
        menu.add_command(label="🔄 检查更新", command=self._check_update_clicked)
        theme_menu = tk.Menu(menu, tearoff=0, bg=CARD2, fg=TEXT, font=FONT_S,
                             activebackground=LINE, activeforeground=TEXT)
        for name in THEMES.keys():
            theme_menu.add_command(label=name, command=lambda n=name: self._switch_theme(n))
        menu.add_cascade(label="🎨 主题", menu=theme_menu)
        menu.add_command(label=("🧪 切回旧版界面" if getattr(self, "_new_ui", True) else "🧪 启用新版界面"),
                         command=self._toggle_new_ui)
        try:
            x = self.btn_more.winfo_rootx()
            y = self.btn_more.winfo_rooty() + self.btn_more.winfo_height()
            menu.tk_popup(x, y)
        finally:
            try:
                menu.grab_release()
            except Exception:  # noqa: BLE001
                pass

    def _toggle_new_ui(self) -> None:
        """新旧界面切换（写进 config.yaml，重启生效）。"""
        want = not bool(getattr(self, "_new_ui", True))
        try:
            self.cfg.write_values({"ui.new_layout": want})
        except Exception as exc:  # noqa: BLE001
            self._flash("✘ 写入设置失败：%s" % exc, "err")
            return
        self._flash("✔ 已切换为「%s界面」，重启软件后生效" % ("新版" if want else "旧版"), "ok")

    def _build_statusbar(self) -> None:
        """底部状态栏：服务器 / 登录账号 / 今日作品 / 日志行数（一行看完）。"""
        if not getattr(self, "_new_ui", True):
            return
        try:
            self._build_statusbar_inner()
        except Exception as exc:  # noqa: BLE001
            # 界面测试用假 Tk / 极端主题下建不出来时：状态栏是锦上添花，绝不让它拖垮启动
            try:
                self.log.debug("状态栏未建立（忽略）：%s", exc)
            except Exception:  # noqa: BLE001
                pass

    def _build_statusbar_inner(self) -> None:
        bar = tk.Frame(self.root, bg=CARD)
        bar.pack(side="bottom", fill="x")
        tk.Frame(bar, bg=LINE, height=1).pack(side="top", fill="x")
        row = tk.Frame(bar, bg=CARD)
        row.pack(fill="x", padx=14, pady=4)
        self.sb_server = tk.Label(row, text="服务器：--", bg=CARD, fg=MUTED, font=FONT_S)
        self.sb_server.pack(side="left")
        tk.Label(row, text="｜", bg=CARD, fg=LINE, font=FONT_S).pack(side="left", padx=6)
        self.sb_user = tk.Label(row, text="账号：--", bg=CARD, fg=MUTED, font=FONT_S)
        self.sb_user.pack(side="left")
        tk.Label(row, text="｜", bg=CARD, fg=LINE, font=FONT_S).pack(side="left", padx=6)
        self.sb_today = tk.Label(row, text="今日作品：--", bg=CARD, fg=MUTED, font=FONT_S)
        self.sb_today.pack(side="left")
        tk.Label(row, text="｜", bg=CARD, fg=LINE, font=FONT_S).pack(side="left", padx=6)
        self.sb_logs = tk.Label(row, text="日志：0 行", bg=CARD, fg=MUTED, font=FONT_S)
        self.sb_logs.pack(side="left")
        self.sb_hint = tk.Label(row, text="Ctrl+Alt+D 叫出全部浏览器窗口", bg=CARD, fg=MUTED, font=FONT_S)
        self.sb_hint.pack(side="right")
        self._sb_last = 0.0

    def _update_statusbar(self) -> None:
        if not getattr(self, "_new_ui", True) or not hasattr(self, "sb_server"):
            return
        now = time.monotonic()
        if now - float(getattr(self, "_sb_last", 0.0) or 0.0) < 2.0:
            return
        self._sb_last = now
        try:
            from douyin_auto import accounts_api

            base = accounts_api.base_url()
            net = ""
            try:
                net = str(self.net_label.cget("text") or "")
            except Exception:  # noqa: BLE001
                net = ""
            host = base.replace("http://", "").replace("https://", "").rstrip("/")
            self.sb_server.configure(text="服务器：%s %s" % (net or "●", host))
        except Exception:  # noqa: BLE001
            pass
        try:
            info = self.user or {}
            self.sb_user.configure(text="账号：%s（%s）" % (
                info.get("nickname") or info.get("account") or "--",
                info.get("nickname") and info.get("account") or ""))
        except Exception:  # noqa: BLE001
            pass
        try:
            from douyin_auto.daily_limit import DailyWorkLimit

            lim = DailyWorkLimit(self.cfg, self.log)
            total = sum(lim.used(a.id) for a in (self.accounts or []))
            cap = lim.limit
            self.sb_today.configure(text="今日作品：%d%s" % (total, ("（每号上限 %d）" % cap) if cap > 0 else "（不限）"))
        except Exception:  # noqa: BLE001
            pass
        try:
            lines = int(str(self.logbox.index("end-1c")).split(".")[0])
            self.sb_logs.configure(text="日志：%d 行" % max(0, lines - 1))
        except Exception:  # noqa: BLE001
            pass

    def _acc_row_menu(self, item, event=None) -> None:
        """账号行的 ⋯ 菜单（原来行内那排小按钮都收进来）。"""
        menu = tk.Menu(self.root, tearoff=0, bg=CARD2, fg=TEXT, font=FONT_S,
                       activebackground=LINE, activeforeground=TEXT)
        menu.add_command(label="🔑 重新登录", command=lambda a=item: self._relogin_account(a))
        menu.add_command(label="🖥 打开这个账号的窗口",
                         command=lambda a=item: self._show_window_for_account(a.id, a.display_name()))
        menu.add_separator()
        menu.add_command(label="⚠ 清除验证码提醒", command=lambda a=item: self._clear_captcha_flag(a))
        menu.add_command(label="⚠ 清除点赞限制提醒", command=lambda a=item: self._clear_like_blocked_flag(a))
        try:
            if event is not None:
                menu.tk_popup(int(event.x_root), int(event.y_root))
            else:
                menu.tk_popup(int(self.root.winfo_pointerx()), int(self.root.winfo_pointery()))
        finally:
            try:
                menu.grab_release()
            except Exception:  # noqa: BLE001
                pass

    def _compact_row_actions(self, row, kind: str, item) -> None:
        """新版界面：把行内右侧的多个小按钮收进一个 ⋯ 菜单。"""
        if not getattr(self, "_new_ui", True):
            return
        try:
            for w in list(row.winfo_children()):
                if isinstance(w, tk.Button):
                    txt = str(w.cget("text") or "")
                    if txt[:2] in ("📌", "✏", "⚠", "🔑"):
                        w.pack_forget()
            btn = tk.Button(
                row, text="⋯", command=lambda: None,
                bg=CARD, fg=MUTED, font=FONT_B, relief="flat", padx=8, pady=2, cursor="hand2",
                activebackground=LINE, activeforeground=TEXT,
            )
            if kind == "tgt":
                btn.configure(command=lambda t=item: self._target_row_menu(t, None))
            else:
                btn.configure(command=lambda a=item: self._acc_row_menu(a, None))
            btn.pack(side="right", padx=(6, 2))
        except Exception as exc:  # noqa: BLE001
            try:
                self.log.debug("收拢行内按钮失败：%s", exc)
            except Exception:  # noqa: BLE001
                pass

    def _build_tabs(self) -> None:
        self.chat_frame = tk.Frame(self.root, bg=BG)
        self.log_frame = tk.Frame(self.root, bg=BG)
        self.group_frame = tk.Frame(self.root, bg=BG)
        self.lib_frame = tk.Frame(self.root, bg=BG)
        self.console_frame = tk.Frame(self.root, bg=BG)
        self.dash_frame = tk.Frame(self.root, bg=BG)

    # ============================================================
    #  数据面板
    # ============================================================
    def _build_dashboard(self) -> None:
        top = tk.Frame(self.dash_frame, bg=BG)
        top.pack(fill="x", pady=(6, 8))
        tk.Label(top, text="数据面板", bg=BG, fg=TEXT, font=FONT_T).pack(side="left")
        self.dash_hint = tk.Label(top, text="", bg=BG, fg=MUTED, font=FONT_S, justify="left")
        self.dash_hint.pack(side="left", padx=(12, 0))

        # 右侧：导出 / 刷新 / 筛选 / 时间范围
        tk.Button(
            top, text="⬇ 导出 Excel", command=self._export_dashboard, bg=CARD2, fg=TEXT, font=FONT_S,
            relief="flat", activebackground=LINE, activeforeground=TEXT, padx=12, pady=5, cursor="hand2",
        ).pack(side="right")
        tk.Button(
            top, text="⟳ 刷新数据", command=self.refresh_dashboard, bg=ACCENT, fg="#ffffff", font=FONT_B,
            relief="flat", activebackground=ACCENT, activeforeground="#ffffff", padx=14, pady=5, cursor="hand2",
        ).pack(side="right", padx=(0, 8))

        self.dash_filter = tk.StringVar(value="")
        ent = tk.Entry(top, textvariable=self.dash_filter, bg=CARD2, fg=TEXT, relief="flat", width=14,
                       insertbackground=TEXT, font=FONT_S)
        ent.pack(side="right", padx=(6, 10), ipady=4)
        ent.bind("<KeyRelease>", lambda _e: self.refresh_dashboard())
        tk.Label(top, text="筛选", bg=BG, fg=MUTED, font=FONT_S).pack(side="right")

        self.v_dash_days = tk.StringVar(value="今天")
        days_menu = tk.OptionMenu(
            top, self.v_dash_days, "今天", "近 7 天", "近 30 天", command=lambda *_: self.refresh_dashboard()
        )
        days_menu.configure(bg=CARD2, fg=TEXT, relief="flat", highlightthickness=0, font=FONT_S,
                            activebackground=LINE, activeforeground=TEXT, width=8)
        days_menu["menu"].configure(bg=CARD2, fg=TEXT, font=FONT_S)
        days_menu.pack(side="right", padx=(6, 10))

        # 图例：说清"哪一行是合计、哪一行是单项"
        legend = tk.Frame(self.dash_frame, bg=BG)
        legend.pack(fill="x", pady=(0, 6))
        tk.Label(legend, text=" 合计 ", bg=ACCENT, fg="#ffffff", font=FONT_B, padx=6, pady=1).pack(side="left")
        tk.Label(legend, text="＝ 两张表第一行，固定不动、高亮加粗（不参与排序/筛选）", bg=BG, fg=MUTED,
                 font=FONT_S).pack(side="left", padx=(6, 16))
        tk.Label(legend, text=" 明细 ", bg=CARD, fg=TEXT, font=FONT_S, padx=6, pady=1).pack(side="left")
        tk.Label(legend, text="＝ 下面是各操作号 / 各目标号（点列头排序）", bg=BG, fg=MUTED,
                 font=FONT_S).pack(side="left", padx=(6, 0))

        # 两张表：操作号统计 / 目标号统计（第一行固定是「合计」）
        wrap = tk.Frame(self.dash_frame, bg=BG)
        wrap.pack(fill="both", expand=True)

        tk.Label(wrap, text="① 操作号统计（第一行「合计」固定不动，点列头可排序明细）",
                 bg=BG, fg=MUTED, font=FONT_S, anchor="w").pack(fill="x")
        self.dash_acc = self._make_tree(
            wrap,
            ("no", "name", "like", "collect", "comment", "recommend", "total"),
            ("序号", "操作号", "点赞", "收藏", "评论", "推荐", "合计"),
            {"no": "no", "name": "name", "like": "likes", "collect": "collects",
             "comment": "comments", "recommend": "recommends", "total": "total"},
        )

        tk.Label(wrap, text="② 目标号统计（按作品去重；第一行「合计」固定不动）",
                 bg=BG, fg=MUTED, font=FONT_S, anchor="w").pack(fill="x", pady=(10, 0))
        self.dash_tgt = self._make_tree(
            wrap,
            ("no", "name", "works", "like", "collect", "comment", "recommend"),
            ("序号", "目标号", "作品数", "点赞", "收藏", "评论", "推荐"),
            {"no": "no", "name": "name", "works": "works", "like": "likes",
             "collect": "collects", "comment": "comments", "recommend": "recommends"},
        )
        self._dash_data: dict = {}

    def _make_tree(self, parent, cols: tuple, heads: tuple, sortmap: dict):
        """建一张可排序的表格（ttk.Treeview），配色跟随当前主题。"""
        import tkinter.ttk as ttk

        apply_tree_style()   # 主题色（含表头/行高/选中色）在重建时重新套一遍

        box = tk.Frame(parent, bg=BG)
        box.pack(fill="both", expand=True)
        tree = ttk.Treeview(box, columns=cols, show="headings", style="Dash.Treeview", height=7)
        for c, h in zip(cols, heads):
            width = 260 if c == "name" else (56 if c == "no" else 76)
            tree.heading(c, text=h, command=lambda cc=c: self._sort_tree(tree, cc, sortmap))
            tree.column(c, width=width, anchor=("w" if c == "name" else "center"), stretch=(c == "name"))
        # 「合计」那一行用 tag 高亮（深色主题=浅红底，浅色主题=浅色底），加粗
        try:
            tree.tag_configure("total", background=TOTAL_ROW_BG, foreground=ACCENT, font=FONT_B)
        except Exception:  # noqa: BLE001
            pass
        bar = scrollbar(box, command=tree.yview)
        tree.configure(yscrollcommand=bar.set)
        bar.pack(side="right", fill="y")
        tree.pack(side="left", fill="both", expand=True)
        return tree

    def _sort_tree(self, tree, col: str, sortmap: dict) -> None:
        """点列头排序（再点一次反向）。「合计」行永远钉在第一行。"""
        key = sortmap.get(col, col)
        prev = getattr(tree, "_dash_sort", None)
        desc = bool(prev and prev[0] == key and not prev[1])
        rows = [(tree.set(iid, col), iid) for iid in tree.get_children("") if iid != "TOTAL"]

        def sort_key(item):
            v = item[0]
            try:
                return (0, float(v))
            except Exception:  # noqa: BLE001
                return (1, str(v))

        rows.sort(key=sort_key, reverse=desc)
        start = 0
        if tree.exists("TOTAL"):       # 合计行不参与排序，也不动位置
            tree.move("TOTAL", "", 0)
            start = 1
        for idx, (_v, iid) in enumerate(rows, start):
            tree.move(iid, "", idx)
        tree._dash_sort = (key, desc)

    def _dash_days(self) -> int:
        label = (self.v_dash_days.get() or "").strip()
        if "7" in label:
            return 7
        if "30" in label:
            return 30
        return 1

    def refresh_dashboard(self) -> None:
        """重新统计并刷新面板（时间范围/筛选/刷新按钮/切到本页都会调）。

        每张表的第一行固定是「合计」（tag=total，高亮加粗），下面是各账号/各目标的明细。
        """
        try:
            from douyin_auto import stats

            data = stats.collect(self.cfg, self.accounts, self.targets.list(), days=self._dash_days())
        except Exception as exc:  # noqa: BLE001
            data = {
                "range_label": "统计失败", "updated_at": str(exc), "accounts": [], "targets": [],
                "totals": {"likes": 0, "collects": 0, "comments": 0, "recommends": 0, "works": 0},
            }
        self._dash_data = data
        kw = (self.dash_filter.get() or "").strip().lower()
        apply_tree_style()   # 主题换了 / 首次显示时都保证配色是最新的

        def fill(tree, rows, cols, total_values):
            """第一行插「合计」，然后才是明细；筛选只过滤明细行，不影响合计。"""
            tree.delete(*tree.get_children(""))
            try:
                tree.insert("", 0, iid="TOTAL", values=total_values, tags=("total",))
            except Exception:  # noqa: BLE001 - iid 已存在等极端情况：退化成普通行
                tree.insert("", 0, values=total_values, tags=("total",))
            shown = 0
            for i, s in enumerate(rows, 1):
                if kw and kw not in str(s.get("name", "")).lower():
                    continue
                tree.insert("", "end", values=(i, s.get("name", ""), *(s.get(c, 0) for c in cols)))
                shown += 1
            tree._dash_sort = ("no", False)
            return shown

        t = data.get("totals") or {}
        # ★ v1.0.4（用户要求）：数据面板加上「推荐」列（操作号表 + 目标号表 + 合计行 + 文字提示）
        n_acc = fill(
            self.dash_acc, data.get("accounts") or [],
            ("likes", "collects", "comments", "recommends", "total"),
            ("", "合计", t.get("likes", 0), t.get("collects", 0), t.get("comments", 0),
             t.get("recommends", 0),
             int(t.get("likes", 0)) + int(t.get("collects", 0)) + int(t.get("comments", 0))
             + int(t.get("recommends", 0))),
        )
        n_tgt = fill(
            self.dash_tgt, data.get("targets") or [],
            ("works", "likes", "collects", "comments", "recommends"),
            ("", "合计", t.get("works", 0), t.get("likes", 0), t.get("collects", 0),
             t.get("comments", 0), t.get("recommends", 0)),
        )
        try:
            self.dash_hint.configure(
                text=(
                    f"{data.get('range_label', '')} ｜ 更新于 {data.get('updated_at', '')} ｜ "
                    f"合计 点赞 {t.get('likes', 0)} ｜ 收藏 {t.get('collects', 0)} ｜ "
                    f"评论 {t.get('comments', 0)} ｜ 推荐 {t.get('recommends', 0)} ｜ "
                    f"涉及作品 {t.get('works', 0)} 条\n"
                    f"每张表第一行是「合计」（高亮），下面是明细："
                    f"操作号 {n_acc} 行 ｜ 目标号 {n_tgt} 行"
                    + ("（已按筛选过滤明细行）" if kw else "（数据来自每次成功动作的账本）")
                )
            )
        except Exception:  # noqa: BLE001
            pass

    def _export_dashboard(self) -> None:
        """导出 Excel（两个 sheet）。"""
        from tkinter import messagebox

        try:
            from douyin_auto import stats

            path = stats.export_excel(self.cfg, self.accounts, self.targets.list(), days=self._dash_days())
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("导出 Excel", f"导出失败：{exc}")
            return
        self._flash(f"✔ 已导出：{path}", "ok")
        try:
            os.startfile(str(path))   # 直接打开给用户看
        except Exception:  # noqa: BLE001
            messagebox.showinfo("导出 Excel", f"已导出到：\n{path}")

    # ============================================================
    #  对话页
    # ============================================================
    def _build_chat(self) -> None:
        box = tk.Frame(self.chat_frame, bg=BG)
        box.pack(fill="both", expand=True)

        self.chat = tk.Text(
            box, bg=BG, fg=TEXT, font=FONT, wrap="word", relief="flat", padx=8, pady=6,
            insertbackground=TEXT, state="disabled", cursor="arrow",
        )
        scroll = scrollbar(box, command=self.chat.yview)
        self.chat.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.chat.pack(side="left", fill="both", expand=True)
        self.chat.tag_configure("user", foreground="#cfe3ff", lmargin1=40, lmargin2=40, spacing1=8, spacing3=4)
        self.chat.tag_configure("ai", foreground=TEXT, lmargin1=0, lmargin2=12, spacing1=8, spacing3=4)
        self.chat.tag_configure("tool", foreground=MUTED, lmargin1=24, lmargin2=24, spacing1=2, spacing3=2)
        self.chat.tag_configure("ok", foreground="#b9f5d0", lmargin1=24, lmargin2=24, spacing1=2, spacing3=2)
        self.chat.tag_configure("bad", foreground="#ffc9c9", lmargin1=24, lmargin2=24, spacing1=2, spacing3=2)
        self.chat.tag_configure("time", foreground="#6b7684", font=FONT_S)
        self._apply_text_theme()   # ★ 按当前主题修正正文/日志配色（浅色主题下必须变深）

        foot = tk.Frame(self.chat_frame, bg=BG)
        foot.pack(fill="x", pady=(10, 0))

        # ★ 输入框左边的「＋」：上传图片 / txt，自动把里面的抖音号记进目标库（默认只记号码）
        leftb = tk.Frame(foot, bg=BG)
        leftb.pack(side="left", padx=(0, 8))
        tk.Button(
            leftb, text="＋", command=self._attach_file, bg=CARD2, fg=TEXT, font=("Microsoft YaHei UI", 14, "bold"),
            relief="flat", activebackground=LINE, activeforeground=TEXT, width=3, pady=6, cursor="hand2",
        ).pack()
        tk.Label(leftb, text="上传\n号码", bg=BG, fg=MUTED, font=FONT_S, justify="center").pack(pady=(2, 0))

        self.chat_input = tk.Text(foot, height=3, bg=CARD2, fg=TEXT, font=FONT, relief="flat",
                                  insertbackground=TEXT, padx=10, pady=8)
        self.chat_input.pack(side="left", fill="both", expand=True)
        self.chat_input.bind("<Return>", self._on_enter)
        self.chat_input.bind("<Shift-Return>", lambda e: None)

        # 右侧按钮列：常用问题（在发送按钮上方）→ 发送 → 停止运行
        btns = tk.Frame(foot, bg=BG)
        btns.pack(side="left", padx=(10, 0))
        self.btn_questions = tk.Button(
            btns, text="常用问题 ▴", command=self._popup_questions, bg=CARD2, fg=MUTED, font=FONT_S,
            relief="flat", activebackground=LINE, activeforeground=TEXT, padx=14, pady=5, cursor="hand2",
        )
        self.btn_questions.pack(pady=(0, 6))
        self.btn_send = tk.Button(btns, text="发送", command=self._send, bg=ACCENT, fg="#fff",
                                  font=FONT_B, relief="flat", activebackground="#ff5c8a",
                                  activeforeground="#fff", padx=24, pady=9, cursor="hand2")
        self.btn_send.pack()
        self.btn_stop_chat = tk.Button(btns, text="■ 停止运行", command=self._stop, bg=CARD2, fg=TEXT,
                                       font=FONT_S, relief="flat", activebackground=LINE,
                                       activeforeground=TEXT, padx=10, pady=4, cursor="hand2")
        self.btn_stop_chat.pack(pady=(6, 0))
        self.btn_stop_chat.configure(state="disabled")

        tk.Label(self.chat_frame, text="Enter 发送 · Shift+Enter 换行 · 点「常用问题」挑一句填进输入框（内容可以让智能体增删改）",
                 bg=BG, fg=MUTED, font=FONT_S).pack(anchor="w", pady=(6, 0))

    def _popup_questions(self) -> None:
        """在「常用问题」按钮上方弹出问题列表，点一条就填进输入框。"""
        items = getattr(self, "_questions", []) or []
        if not items:
            self._flash("还没有常用问题。跟智能体说「把这句话加到常用问题」就能加。", "err")
            return
        menu = tk.Menu(self.root, tearoff=0, bg=CARD2, fg=TEXT, font=FONT_S,
                       activebackground=ACCENT, activeforeground="#fff", bd=1)
        for i, text in enumerate(items, 1):
            label = text if len(text) <= 46 else text[:45] + "…"
            menu.add_command(label=f"{i}. {label}", command=lambda t=text: self._use_question(t))
        menu.add_separator()
        menu.add_command(label="关闭", command=lambda: None)
        btn = self.btn_questions
        try:
            menu.tk_popup(btn.winfo_rootx(), btn.winfo_rooty())  # 从按钮位置往下弹
        finally:
            menu.grab_release()

    def _refresh_questions(self) -> None:
        try:
            items = self.questions.list() if self.questions is not None else []
        except Exception:  # noqa: BLE001
            items = []
        self._questions = items
        try:  # 按钮上顺便显示条数，一眼能看到有没有更新
            self.btn_questions.configure(text=f"常用问题 ▴ {len(items)}")
        except Exception:  # noqa: BLE001
            pass

    def _use_question(self, text: str) -> None:
        self.chat_input.delete("1.0", "end")
        self.chat_input.insert("1.0", text)
        self.chat_input.focus()
        self._flash(f"已填入输入框，改完按 Enter 发送：{text[:40]}", "")

    def _welcome(self) -> None:
        key_ok = self.agent.ready
        tip = (
            "你好，我是抖音自动化助手。可以直接跟我说：\n"
            "  · 我要添加新账号（会弹出 Chrome 让你扫码）\n"
            "  · 随机控制 3 个账号，给抖音号 某个抖音号 的最新作品点赞收藏评论\n"
            "  · 让 2 个账号同时给这个抖音号的最新作品点赞\n"
            "  · 列出账号库里有哪些账号 / 删除某个账号 / 现在跑到哪了"
        )
        if not key_ok:
            tip += "\n\n⚠️ 还没配置 DeepSeek API Key：点右上角「设置」填一个才能对话。"
        self._chat_add(tip, "ai")

    # ============================================================
    #  控制台页
    # ============================================================
    def _scroll_list(self, parent, height: int = 8) -> tuple:
        """给"账号库/目标库"做一个**独立可上下滚动的列表区**（带可见滚动条）。

        以前列表直接塞在外层大容器里，行一多就被挤到看不见、又滚不到
        （表现就是"号从库里消失了"）。现在每个列表自带滚动条，永远不会丢行。
        返回 (外层容器, 放行的内层 Frame)。
        """
        outer = tk.Frame(parent, bg=CARD)
        canvas = tk.Canvas(outer, bg=CARD, highlightthickness=0, height=max(140, height * 46))
        bar = scrollbar(outer, command=canvas.yview)
        canvas.configure(yscrollcommand=bar.set)
        bar.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)
        inner = tk.Frame(canvas, bg=CARD)
        win = canvas.create_window((0, 0), window=inner, anchor="nw")

        def _sync(_e=None):
            try:
                canvas.configure(scrollregion=canvas.bbox("all"))
                canvas.itemconfigure(win, width=canvas.winfo_width())
            except Exception:  # noqa: BLE001
                pass

        inner.bind("<Configure>", _sync)
        canvas.bind("<Configure>", _sync)

        def _wheel(event):
            _wheel_scroll(canvas, event)
            return "break"

        for w in (canvas, inner):
            w.bind("<MouseWheel>", _wheel)
        # ★ v1.4.6 修「滚轮不好用」：只绑画布和内层 Frame 是不够的 ——
        #   鼠标其实是停在这一行的**子控件**（Label / 头像 / 昵称 / 小字）上，
        #   事件不经过它们，于是落到了控制台那个 bind_all("<MouseWheel>")，滚的是整个控制台。
        #   这里先把当前已有的子孙控件递归绑一遍；新画出来的行由 _bind_wheel_recursive() 再补一遍。
        self._bind_wheel_recursive(inner, canvas)
        try:
            canvas._dy_sync = _sync      # 供渲染后手动刷新滚动范围
            outer._dy_canvas = canvas    # 供"悬停路由"用：从鼠标下的控件往上找就能找到这个 canvas
        except Exception:  # noqa: BLE001
            pass
        return outer, inner

    def _bind_wheel_recursive(self, widget, canvas) -> None:
        """★ v1.4.6：把滚轮事件递归绑到 inner 的**所有子孙控件**上。

        必须在渲染完成之后调用（新加的行、头像 Label 等都是新控件，不绑就滚不动）。
        处理函数自己返回 "break"，事件就不会再冒到控制台那个 bind_all 的滚动上。
        """
        try:
            for child in widget.winfo_children():
                child.bind("<MouseWheel>", lambda e, c=canvas: _wheel_scroll(c, e), add="+")
                self._bind_wheel_recursive(child, canvas)
        except Exception:  # noqa: BLE001
            pass

    def _list_canvas_of(self, widget):
        """★ v1.4.6：鼠标下的控件属于账号库/目标库列表吗？属于就返回那个列表的 canvas。

        做法：从鼠标下的控件沿父链往上爬，看有没有哪一层带着 _dy_canvas 标记
        （_scroll_list 建列表时打上的）。找不到 → 返回 None（= 不在列表里，控制台照常滚）。
        """
        w = widget
        for _ in range(30):        # 父链最多爬 30 层，防止死循环
            if w is None:
                return None
            c = None
            try:
                c = getattr(w, "_dy_canvas", None)
            except Exception:  # noqa: BLE001
                c = None
            if c is not None:
                return c
            try:
                w = w.master
            except Exception:  # noqa: BLE001
                return None
        return None

    def _refresh_list_scroll(self) -> None:
        """渲染完账号/目标行之后，刷新两个列表的滚动范围。"""
        for name in ("acc_canvas", "tgt_canvas"):
            c = getattr(self, name, None)
            if c is None:
                continue
            try:
                fn = getattr(c, "_dy_sync", None)
                if callable(fn):
                    fn()
            except Exception:  # noqa: BLE001
                continue

    def _hscroll_row(self, parent, pady=(0, 0), bg=None) -> tuple:
        """★ v1.4.9：把"一行控件"放进**可横向滚动**的容器里（兜底，防窄窗口硬截断）。

        为什么要它：控制台这几行（任务预设 / 一键全自动 / 间隔 …）控件多，
        窗口拖到最小宽度（900）时右边会被硬切掉 —— 按钮直接点不到。
        现在的做法：
          · 优先靠"拆两行 + 缩短文字"让它在 900 宽也整行放得下；
          · 万一还是放不下（更窄 / 字号更大 / 以后又加按钮），这一行整体可横向滚动，
            滚轮停在行内就能横向滚（Shift+滚轮同效），滚动条也会自己出现。
        返回 (外层容器, 放控件的内层 Frame)：把子控件 pack 进内层 Frame 即可。
        内层 Frame 上带 _dy_hcanvas 标记，控制台滚轮路由靠它认"鼠标在哪一行"。
        """
        bg = bg or CARD
        outer = tk.Frame(parent, bg=bg)
        outer.pack(fill="x", pady=pady)
        canvas = tk.Canvas(outer, bg=bg, highlightthickness=0, bd=0, height=1)
        inner = tk.Frame(canvas, bg=bg)
        win = canvas.create_window((0, 0), window=inner, anchor="nw")
        # ← 忘了这句 canvas 永远 1px 宽；**不能**加 expand=True：canvas 的高度就得等于这一行
        #   内容的高度，expand 会把它撑满整个可视区，把下面几行全顶出屏幕
        canvas.pack(side="top", fill="x")

        bar = scrollbar(outer, command=canvas.xview, orient="horizontal", width=HSCROLL_BAR_H)
        canvas.configure(xscrollcommand=bar.set)

        def _fit_content(_e=None):
            try:
                canvas.configure(scrollregion=canvas.bbox("all"))
            except Exception:  # noqa: BLE001
                pass

        def _fit_view(_e=None):
            """可视区变了：内容窄就跟着窄，内容宽就照原宽（横向滚出去看）。

            ★ 只认"内容的自然宽度"（winfo_reqwidth）。winfo_width 是**上一次**布局的
              结果（会被撑到可视宽），拿它判断会让滚动条在窗口变窄的瞬间闪一下。
            """
            try:
                need_w = inner.winfo_reqwidth()
                need_h = max(inner.winfo_reqheight(), 1)
                avail = canvas.winfo_width()
                canvas.configure(height=need_h)
                canvas.itemconfigure(win, width=avail if need_w <= avail else need_w)
                canvas.configure(scrollregion=canvas.bbox("all"))
                if need_w - avail > HSCROLL_HIDE_AT:
                    if not bar.winfo_ismapped():
                        bar.pack(side="bottom", fill="x")
                elif bar.winfo_ismapped():
                    bar.pack_forget()
            except Exception:  # noqa: BLE001
                pass

        inner.bind("<Configure>", _fit_content)
        canvas.bind("<Configure>", _fit_view)

        def _wheel(event):
            return _wheel_hscroll(canvas, event)

        canvas.bind("<MouseWheel>", _wheel)
        inner.bind("<MouseWheel>", _wheel)
        # 鼠标其实停在行里的**子控件**上（按钮/标签），不绑就滚不动 → 先递归绑一遍；
        # 之后新建的控件由 _bind_hwheel_recursive() 再补。
        self._bind_hwheel_recursive(inner, canvas)
        try:
            inner._dy_hcanvas = canvas     # 供控制台滚轮路由认"我在这一行里"
            canvas._dy_hbar = bar
            outer._dy_hcanvas = canvas
        except Exception:  # noqa: BLE001
            pass
        return outer, inner

    def _bind_hwheel_recursive(self, widget, canvas) -> None:
        """★ v1.4.9：把滚轮事件递归绑到"横向滚动行"里已有的子孙控件上。

        处理函数只在真的还有得横滚时才返回 "break"，所以内容放得下时
        一点不影响外层控制台的上下滚动。

        ★ v1.5.8：跳过 tk.Menu —— Menu 只有在弹出来（postcommand 之后）时
        Tk 才允许 bind，直接 bind 会抛 TclError；而且菜单弹层是独立窗口，
        鼠标压根不在顶部栏里，不该被这里接管。
        """
        try:
            for child in widget.winfo_children():
                if child.winfo_class() == "Menu":
                    continue          # ★ v1.5.8：Menu 绑定要在弹出后才合法，跳过
                child.bind("<MouseWheel>", lambda e, c=canvas: _wheel_hscroll(c, e), add="+")
                self._bind_hwheel_recursive(child, canvas)
        except Exception:  # noqa: BLE001
            pass

    def _build_console(self) -> None:
        # ★ 控制台整块放进可滚动区域（内容长了能上下滑，鼠标滚轮也行）
        outer = tk.Frame(self.console_frame, bg=BG)
        outer.pack(fill="both", expand=True)
        self.console_canvas = tk.Canvas(outer, bg=BG, highlightthickness=0)
        vbar = scrollbar(outer, command=self.console_canvas.yview)
        self.console_canvas.configure(yscrollcommand=vbar.set)
        vbar.pack(side="right", fill="y")
        self.console_canvas.pack(side="left", fill="both", expand=True)
        wrap = tk.Frame(self.console_canvas, bg=BG)
        self._console_body = wrap
        win = self.console_canvas.create_window((0, 0), window=wrap, anchor="nw")

        def _sync_scroll(_e=None):
            try:
                self.console_canvas.configure(scrollregion=self.console_canvas.bbox("all"))
                self.console_canvas.itemconfigure(win, width=self.console_canvas.winfo_width())
            except Exception:  # noqa: BLE001
                pass

        wrap.bind("<Configure>", _sync_scroll)
        self.console_canvas.bind("<Configure>", _sync_scroll)

        def _wheel(event):
            if getattr(self, "_tab", "console") != "console":
                return
            # ★ v1.4.6 修「滚轮不好用」：先看鼠标停在哪个控件上，
            #   如果落在账号库/目标库列表里 → 滚那个列表，并且**不要**滚控制台；
            #   列表滚到顶/底就直接吃掉事件（不"穿透"给控制台，避免滚过头整个界面跳）。
            target = _wheel_target(event)
            # ★ v1.4.9：鼠标停在哪条"可横向滚动的行"里 → 先横着滚（没得滚就照常往下走）
            hcanvas = _hscroll_canvas_of(target) if target is not None else None
            if hcanvas is not None:
                got = _wheel_hscroll(hcanvas, event)
                if got is not None:
                    return got
            inner_canvas = self._list_canvas_of(target) if target is not None else None
            if inner_canvas is not None:
                _wheel_scroll(inner_canvas, event)
                return "break"
            _wheel_scroll(self.console_canvas, event)

        self.console_canvas.bind_all("<MouseWheel>", _wheel)

        # ---- 账号（每行：序号 + 头像 + 昵称 + id，像关注列表那样）----
        acard = self._card(wrap, "① 账号库（点一行选中；头像是从抖音抓的）")
        self._acc_card = acard

        # ---- 任务预设（配方）：选一个直接跑 ----
        # ★ v1.4.9：以前这一行要素太多（预设 + 运行 + 一键全自动 + N 条 + 说明 + ⟳ + 删除 + 保存），
        #   窗口一窄右边就被硬截断、按钮点不到。现在**拆成两行 + 缩短文字**：
        #   第 1 行 = 选预设 / 运行 / 管理预设；第 2 行 = 一键全自动 + 每个目标 N 条。
        #   两行各套一个可横向滚动的容器兜底（窄到 900 以下也不会"有个按钮完全点不到"）。
        self._key_widgets: dict = {}
        prow_outer, prow = self._hscroll_row(acard, pady=(0, 4))
        self.row_preset = prow_outer
        tk.Label(prow, text="任务预设", bg=CARD, fg=MUTED, font=FONT_S).pack(side="left")
        self.v_preset = tk.StringVar(value="（点右边 ⟳ 读取）")
        self.preset_menu = tk.OptionMenu(prow, self.v_preset, "（点右边 ⟳ 读取）")
        self.preset_menu.configure(bg=CARD2, fg=TEXT, relief="flat", highlightthickness=0, font=FONT_S,
                                   activebackground=LINE, activeforeground=TEXT, width=32)
        self.preset_menu["menu"].configure(bg=CARD2, fg=TEXT, font=FONT_S)
        self.preset_menu.pack(side="left", padx=6)
        self.btn_run_preset = tk.Button(prow, text="▶ 运行预设", command=self._run_preset, bg=ACCENT, fg="#ffffff",
                                        font=FONT_S, relief="flat", activebackground=ACCENT, activeforeground="#ffffff",
                                        padx=12, pady=5, cursor="hand2")
        self.btn_run_preset.pack(side="left", padx=(6, 0))
        self.btn_del_preset = tk.Button(prow, text="🗑 删除预设", command=self._delete_preset, bg=CARD2, fg=TEXT,
                                        font=FONT_S, relief="flat", activebackground=LINE, activeforeground=TEXT,
                                        padx=10, pady=5, cursor="hand2")
        self.btn_del_preset.pack(side="left", padx=(6, 0))
        self.btn_save_preset = tk.Button(prow, text="💾 把当前配置存成预设", command=self._save_preset_from_form,
                                         bg=CARD2, fg=TEXT, font=FONT_S, relief="flat", activebackground=LINE,
                                         activeforeground=TEXT, padx=10, pady=5, cursor="hand2")
        self.btn_save_preset.pack(side="left", padx=(6, 0))
        self.btn_refresh_preset = tk.Button(prow, text="⟳", command=self._refresh_presets, bg=CARD2, fg=TEXT,
                                            font=FONT_S, relief="flat", padx=10, pady=5, cursor="hand2")
        self.btn_refresh_preset.pack(side="left", padx=(6, 0))
        self._key_widgets.update({
            "preset_menu": self.preset_menu,
            "btn_run_preset": self.btn_run_preset,
            "btn_del_preset": self.btn_del_preset,
            "btn_save_preset": self.btn_save_preset,
            "btn_refresh_preset": self.btn_refresh_preset,
        })

        # ★ v1.4.5「🚀 一键全自动」：全部账号 × 全部目标，并行多窗口，做完回大厅浏览 15~20 分钟。
        # ★ v1.4.6：旁边多一个「每个目标 N 条作品」输入框（默认 3，范围 1~20），
        #   点按钮时按这个数字跑，并写进 config.yaml 的 actions.auto_all_count（重启后记住）。
        # ★ v1.4.9：单独一行；行末再放一个「🌱 养号监测」入口（控制台里另一个入口，顶部栏也有一个）
        arow_outer, arow = self._hscroll_row(acard, pady=(0, 6))
        self.row_auto_all = arow_outer
        self.btn_auto_all = tk.Button(
            arow, text="🚀 一键全自动", command=self._run_all_auto, bg=ACCENT, fg="#ffffff",
            font=("Microsoft YaHei UI", 10, "bold"), relief="flat", activebackground="#ff5c8a",
            activeforeground="#ffffff", padx=14, pady=5, cursor="hand2",
        )
        self.btn_auto_all.pack(side="left", padx=(0, 6))
        tk.Label(arow, text="每个目标", bg=CARD, fg=MUTED, font=FONT_S).pack(side="left", padx=(2, 2))
        self.v_auto_count = tk.StringVar(value=str(_auto_all_count_value(self.cfg)))
        self.sp_auto_count = tk.Spinbox(
            arow, from_=AUTO_ALL_COUNT_MIN, to=AUTO_ALL_COUNT_MAX, width=3,
            textvariable=self.v_auto_count, bg=CARD2, fg=TEXT, relief="flat",
            buttonbackground=CARD2, font=FONT_S, justify="center", command=self._save_auto_count,
        )
        self.sp_auto_count.pack(side="left")
        self.sp_auto_count.bind("<FocusOut>", lambda _e: self._save_auto_count())
        self.sp_auto_count.bind("<Return>", lambda _e: self._save_auto_count())
        tk.Label(arow, text="条作品", bg=CARD, fg=MUTED, font=FONT_S).pack(side="left", padx=(2, 0))
        self.auto_count_hint = tk.Label(arow, text="", bg=CARD, fg=MUTED, font=FONT_S)
        self.auto_count_hint.pack(side="left", padx=(10, 0))
        self._update_auto_count_hint()
        # ★ v1.4.9：完整说明改到 tooltip 上（确认框里本来也写得很清楚）
        _add_tooltip(
            self.btn_auto_all,
            lambda: (
                f"一键全自动：账号库里所有账号 × 目标库里所有目标，并行多窗口开跑，\n"
                f"每个目标处理最新 {self._auto_all_count()} 条作品；\n"
                "做完会回大厅浏览一会儿（间隔按「间隔单位」那行设置）。\n"
                "点按钮后会先弹确认框，里面写着这次到底要跑什么。"
            ),
        )
        # ★ v1.0.14：控制台第二个「🌱 养号监测」入口**已按用户要求移除**（只留一个入口）。
        #   它还留在菜单里的地方（右键/更多菜单）也一起撤掉，见下面 menu 那段。
        self.btn_monitor_console = None      # 老代码可能引用它 → 给个 None，不炸
        self._key_widgets.update({
            "btn_auto_all": self.btn_auto_all,
            "sp_auto_count": self.sp_auto_count,
            "auto_count_hint": self.auto_count_hint,
        })

        # ★ 一键全选（只作用于账号库；目标库有它自己的一组，互不影响）
        selrow_a = tk.Frame(acard, bg=CARD)
        selrow_a.pack(fill="x", pady=(0, 4))
        self.row_select_all = selrow_a
        tk.Label(selrow_a, text="多选", bg=CARD, fg=MUTED, font=FONT_S).pack(side="left")
        tk.Button(selrow_a, text="☑ 全选", command=self._select_all_accounts, bg=CARD2, fg=TEXT, font=FONT_S,
                  relief="flat", activebackground=LINE, activeforeground=TEXT, padx=10, pady=4,
                  cursor="hand2").pack(side="left", padx=(6, 0))
        tk.Button(selrow_a, text="☐ 取消全选", command=self._unselect_all_accounts, bg=CARD2, fg=TEXT, font=FONT_S,
                  relief="flat", activebackground=LINE, activeforeground=TEXT, padx=10, pady=4,
                  cursor="hand2").pack(side="left", padx=(6, 0))
        tk.Label(selrow_a, text="（只影响账号库；点一行也能单独选/取消）", bg=CARD, fg=MUTED,
                 font=FONT_S).pack(side="left", padx=(10, 0))

        left = tk.Frame(acard, bg=CARD)
        left.pack(fill="x")
        self.acc_rows: dict[str, tk.Frame] = {}
        acc_outer, self.acc_box = self._scroll_list(left, height=9)
        acc_outer.pack(side="left", fill="both", expand=True)
        self.acc_canvas = acc_outer.winfo_children()[0] if acc_outer.winfo_children() else None
        accbtns = tk.Frame(left, bg=CARD)
        accbtns.pack(side="left", padx=(10, 0), fill="y")
        self.accbtns_frame = accbtns
        for text, cmd in (
            ("＋ 登录新账号", self._login_new),
            ("识别昵称", self._identify),
            ("重命名", self._rename),
            ("删除该账号", self._delete_account),
            ("🔓 解除搜索限制", self._clear_search_flag),
            # ★ v1.0.14：这里原来还有一条「🌱 养号监测」—— 按用户要求**移除**（独立入口不再留），
            #   它已并入「新作品监测（推荐四连）」（勾选框那边一个入口）。保留别名：方法还在。
        ):
            tk.Button(accbtns, text=text, command=cmd, bg=CARD2, fg=TEXT, font=FONT_S, relief="flat",
                      activebackground=LINE, activeforeground=TEXT, padx=12, pady=6, cursor="hand2",
                      anchor="w", width=14).pack(pady=2, fill="x")

        # ---- 动作 ----
        acard2 = self._card(wrap, "② 要做的动作 / 作品来源")
        row = tk.Frame(acard2, bg=CARD)
        row.pack(fill="x")
        self.row_actions = row
        self._key_widgets["row_actions"] = row
        self.v_like = tk.BooleanVar(value=True)
        self.v_collect = tk.BooleanVar(value=True)
        self.v_comment = tk.BooleanVar(value=True)
        self.v_dry = tk.BooleanVar(value=False)
        self.v_parallel = tk.BooleanVar(value=False)
        self.v_watch_full = tk.BooleanVar(value=bool(getattr(self.cfg.actions, "watch_full", False)))
        self.v_watch_mute = tk.BooleanVar(value=bool(getattr(self.cfg.actions, "watch_full_mute", True)))
        for text, var in (("点赞", self.v_like), ("收藏", self.v_collect), ("评论", self.v_comment)):
            tk.Checkbutton(row, text=text, variable=var, bg=CARD, fg=TEXT, font=FONT, selectcolor=CARD2,
                           activebackground=CARD, activeforeground=TEXT, relief="flat",
                           highlightthickness=0).pack(side="left", padx=(0, 14))

        # ★ v1.5.9（用户要求）：推荐功能的勾选框**就在这一行**（紧跟「点赞 / 收藏 / 评论」），
        #   文案缩到最短；v1.5.8 那一大段说明整段删掉，只剩鼠标悬停的 tooltip。
        #   ★ 这里只 pack 控件，**绝不碰几何/绝不在 <Configure> 里做事**（v1.5.8 的 Tk 死循环教训）。
        self.row_recommend = row
        self.v_recommend = tk.BooleanVar(
            value=bool(getattr(self.cfg.actions, "recommend_click_on", lambda: False)())
        )
        self.chk_recommend = tk.Checkbutton(
            row, text="推荐（评论后按 P）", variable=self.v_recommend, command=self._toggle_recommend,
            bg=CARD, fg=TEXT, font=FONT, selectcolor=CARD2, activebackground=CARD,
            activeforeground=TEXT, relief="flat", highlightthickness=0, cursor="hand2",
        )
        self.chk_recommend.pack(side="left", padx=(0, 14))
        _add_tooltip(
            self.chk_recommend,
            lambda: (
                "★ v1.0.3：勾选后，每个作品按**快捷键与硬性时限**走：\n"
                "① 进作品后 **3 秒内按 K 关「自动连播」**（7 秒内必须关掉；"
                "按 K 没反应就兜底点那个开关，再不行再按一次 K + 再点一次）\n"
                "② 视频**滑走了就滑回来**（↑ / 「上一个」/ 重开作品链接），回来再按一次 K\n"
                "③ 关掉连播后 **5 秒内按 P 推荐**；没反应就**点作者昵称上方的「点击推荐」**，"
                "再不行才点 ⋯ 菜单里的「推荐」\n"
                "④ 点赞 / 收藏 / 评论 —— 按**视频最右侧竖排图标**定位"
                "（点赞=第 1 个、评论=第 2 个、收藏=第 3 个）\n"
                "⑤ 评论**优先按 X 打开评论区**，失败才兜底手动点开。\n"
                "不勾选：不按任何快捷键、不关连播、不改定位、顺序也不变（与旧版完全一样）。"
            ),
        )

        # ---- ★ v1.0.9：「只盯新作品（最近 N 小时）」（v1.0.6 的循环监测，判定依据改了）----
        #   用户要求：勾选框文案改成「只盯新作品（最近 N 小时）」，旁边加一个**小时输入框**
        #   （默认 2，允许小数如 0.5）；「运行 [0] 分钟（0=手动停）」保持不变。
        self.v_new_works = tk.BooleanVar(
            value=bool(getattr(self.cfg.actions, "new_works_on", lambda: False)())
        )
        self.chk_new_works = tk.Checkbutton(
            row, text="新作品监测（推荐四连）", variable=self.v_new_works,
            command=self._toggle_new_works, bg=CARD, fg=TEXT, font=FONT, selectcolor=CARD2,
            activebackground=CARD, activeforeground=TEXT, relief="flat", highlightthickness=0, cursor="hand2",
        )
        self.chk_new_works.pack(side="left", padx=(0, 10))
        _add_tooltip(
            self.chk_new_works,
            lambda: (
                "★ v1.0.14：**「养号监测」已并入这里**（别名：养号监测 = 新作品监测；控制台只留这一个入口）。\n"
                "勾上后按「**作品页左下角作者昵称右边的时间**」（如 `@昵称 · 14小时前`）"
                "判断这条作品**发出来多久了**：\n"
                "① 操控操作号**用推荐方式**进目标账号主页 → 从列表**最上面**开始点开作品；\n"
                "② 读左下角作者行的时间 → 换算成「年龄小时数」：\n"
                "   · **够新（<= 右边那个小时数）而且没做过** → **四连：推荐（按 P 一次）→ 点赞 → 收藏 → 评论**；\n"
                "   · 太旧 → **跳过这一条**（继续看下一条）；时间看不懂 → **不做**（原文进日志）；\n"
                "③ **每个作品的四连做完 → 回推荐页浏览**（弹出的那个分钟数，每 30 秒滑一个、不互动、可中断）；\n"
                "④ 目标有多个作品时：**用播放器右侧的上/下箭头每 30 秒切到下一个作品**（切完校验作品 id 变了）；\n"
                "⑤ **一轮巡查结束 → 先回推荐页**（`?recommend=1`，会校验**不是「精选」**）→ 再浏览 → 再检测；\n"
                "⑥ 多个目标**轮流盯**；多个操作号**并行**时每个号一个独立窗口；\n"
                "⑦ 做过的作品**不会重复做**（记在 data/new_works_state.json，跨天自动清空；"
                "旧的 data/monitor_state.json 会被读进来、**一个字节都不动**）。\n"
                "右边小时数填 **0** = 回退旧的「今天」判定（老行为）。"
            ),
        )
        tk.Label(row, text="最近", bg=CARD, fg=MUTED, font=FONT_S).pack(side="left")
        self.v_new_hours = tk.StringVar(
            value=_fmt_new_works_hours(getattr(self.cfg.actions, "new_works_max_age_hours", 2.0))
        )
        self.ent_new_hours = tk.Entry(
            row, textvariable=self.v_new_hours, width=5, bg=CARD2, fg=TEXT, relief="flat",
            insertbackground=TEXT, font=FONT, justify="center",
        )
        self.ent_new_hours.pack(side="left", padx=4)
        self.ent_new_hours.bind("<FocusOut>", lambda _e: self._save_new_works_hours())
        self.ent_new_hours.bind("<Return>", lambda _e: self._save_new_works_hours())
        tk.Label(row, text="小时", bg=CARD, fg=MUTED, font=FONT_S).pack(side="left", padx=(0, 12))
        tk.Label(row, text="运行", bg=CARD, fg=MUTED, font=FONT_S).pack(side="left")
        self.v_new_minutes = tk.StringVar(
            value=_fmt_new_works_minutes(getattr(self.cfg.actions, "new_works_minutes", 0))
        )
        self.ent_new_minutes = tk.Entry(
            row, textvariable=self.v_new_minutes, width=5, bg=CARD2, fg=TEXT, relief="flat",
            insertbackground=TEXT, font=FONT, justify="center",
        )
        self.ent_new_minutes.pack(side="left", padx=4)
        self.ent_new_minutes.bind("<FocusOut>", lambda _e: self._save_new_works_minutes())
        self.ent_new_minutes.bind("<Return>", lambda _e: self._save_new_works_minutes())
        tk.Label(row, text="分钟（0=手动停）", bg=CARD, fg=MUTED, font=FONT_S).pack(side="left")
        # ★ v1.0.14（用户要求）：合并后新增「推荐页浏览（分钟）」= 作品之间 / 一轮结束
        #   回推荐页浏览多久（每 30 秒滑一个）。默认 2 分钟；写进 actions.new_works_browse_*。
        tk.Label(row, text="推荐页浏览", bg=CARD, fg=MUTED, font=FONT_S).pack(side="left", padx=(12, 0))
        self.v_new_browse = tk.StringVar(value=_fmt_new_browse_minutes(self.cfg))
        self.ent_new_browse = tk.Entry(
            row, textvariable=self.v_new_browse, width=5, bg=CARD2, fg=TEXT, relief="flat",
            insertbackground=TEXT, font=FONT, justify="center",
        )
        self.ent_new_browse.pack(side="left", padx=4)
        self.ent_new_browse.bind("<FocusOut>", lambda _e: self._save_new_browse_minutes())
        self.ent_new_browse.bind("<Return>", lambda _e: self._save_new_browse_minutes())
        tk.Label(row, text="分钟", bg=CARD, fg=MUTED, font=FONT_S).pack(side="left")
        # ★ v1.0.19（用户点名 ③）：一次检测 [N] 个作品（默认 1，可设 2、3…；夹在 1~10）。
        #   口径：一轮从作者主页**第 1 张（最新）**作品开始，点开读左下角时间判定；
        #         不符合就回作者主页点下一张；检测满 N 个或列表到头 → 回推荐页浏览 → 下一轮。
        tk.Label(row, text="一次检测", bg=CARD, fg=MUTED, font=FONT_S).pack(side="left", padx=(12, 0))
        self.v_new_check = tk.StringVar(
            value=str(int(getattr(self.cfg.actions, "new_works_check_count_value", lambda: 1)()))
        )
        self.ent_new_check = tk.Entry(
            row, textvariable=self.v_new_check, width=4, bg=CARD2, fg=TEXT, relief="flat",
            insertbackground=TEXT, font=FONT, justify="center",
        )
        self.ent_new_check.pack(side="left", padx=4)
        self.ent_new_check.bind("<FocusOut>", lambda _e: self._save_new_works_check_count())
        self.ent_new_check.bind("<Return>", lambda _e: self._save_new_works_check_count())
        tk.Label(row, text="个作品", bg=CARD, fg=MUTED, font=FONT_S).pack(side="left")
        _add_tooltip(
            self.ent_new_check,
            "★ v1.0.19：一轮最多检测几个作品（默认 1，可设 2、3…，上限 10）。\n"
            "流程：进作者主页 → 从**第 1 张（最新）**作品开始点开读左下角时间 →\n"
            "  · 够新 且 没做过 → 做四连（推荐→点赞→收藏→评论）；\n"
            "  · 太旧 / 已做过 → 回作者主页点下一张卡片继续判断；\n"
            "检测满 N 个（**已做过的也算一个**）或列表到头 → 回推荐页浏览 → 下一轮再从最新开始。",
        )
        self._key_widgets["chk_new_works"] = self.chk_new_works
        self._key_widgets["ent_new_hours"] = self.ent_new_hours
        self._key_widgets["ent_new_minutes"] = self.ent_new_minutes
        self._key_widgets["ent_new_browse"] = self.ent_new_browse
        self._key_widgets["ent_new_check"] = self.ent_new_check

        # ★ 评论内容来源：三选一（AI 现写 / 素材库随机 / AI 选分类→同类随机）
        row_c = tk.Frame(acard2, bg=CARD)
        row_c.pack(fill="x", pady=(6, 0))
        self.row_comment_src = row_c
        self._key_widgets["row_comment_src"] = row_c
        tk.Label(row_c, text="评论来源", bg=CARD, fg=TEXT, font=FONT_S).pack(side="left", padx=(0, 10))
        self.v_comment_src = tk.StringVar(value=_comment_source_value(self.cfg))
        for text, value in COMMENT_SOURCE_OPTIONS:
            tk.Radiobutton(
                row_c, text=text, value=value, variable=self.v_comment_src, command=self._pick_comment_source,
                bg=CARD, fg=TEXT, font=FONT_S, selectcolor=CARD2, activebackground=CARD, activeforeground=TEXT,
                relief="flat", highlightthickness=0, cursor="hand2",
            ).pack(side="left", padx=(0, 12))
        self.comment_src_hint = tk.Label(
            acard2, text="", bg=CARD, fg=MUTED, font=FONT_S, anchor="w", justify="left", wraplength=720
        )
        self.comment_src_hint.pack(fill="x", pady=(2, 0))
        self._sync_comment_src_hint()

        row2 = tk.Frame(acard2, bg=CARD)
        row2.pack(fill="x", pady=(8, 0))
        tk.Label(row2, text="每个账号处理", bg=CARD, fg=MUTED, font=FONT_S).pack(side="left")
        self.v_count = tk.StringVar(value="5")
        tk.Spinbox(row2, from_=1, to=50, width=4, textvariable=self.v_count, bg=CARD2, fg=TEXT,
                   relief="flat", buttonbackground=CARD2, font=FONT).pack(side="left", padx=6)
        tk.Label(row2, text="条作品　作品来源", bg=CARD, fg=MUTED, font=FONT_S).pack(side="left")

        # ★ 下拉显示中文，内部值仍然是英文（执行逻辑完全不变）
        self.v_source = tk.StringVar(value="profile")
        self.v_source_disp = tk.StringVar(value=SOURCE_LABELS["profile"])
        src = tk.OptionMenu(row2, self.v_source_disp, *SOURCE_LABELS.values(), command=self._pick_source)
        src.configure(bg=CARD2, fg=TEXT, relief="flat", highlightthickness=0, font=FONT_S,
                      activebackground=LINE, activeforeground=TEXT, width=22)
        src["menu"].configure(bg=CARD2, fg=TEXT, font=FONT_S)
        src.pack(side="left", padx=6)
        self.opt_source = src
        self.row_source = row2
        self._key_widgets["opt_source"] = src
        self._key_widgets["row_source"] = row2

        # ---- 目标账号库（要操作谁的作品）----
        row_t = tk.Frame(acard2, bg=CARD)
        row_t.pack(fill="x", pady=(8, 0))
        tk.Label(row_t, text="目标账号（选了「作品来源=target」就用它）", bg=CARD, fg=MUTED, font=FONT_S).pack(anchor="w")
        # ★ 一键全选（只作用于目标库，不会清掉账号库的选择）
        selrow_t_outer, selrow_t = self._hscroll_row(acard2, pady=(2, 2))
        self.row_select_targets = selrow_t_outer
        tk.Label(selrow_t, text="多选", bg=CARD, fg=MUTED, font=FONT_S).pack(side="left")
        tk.Button(selrow_t, text="☑ 全选", command=self._select_all_targets, bg=CARD2, fg=TEXT, font=FONT_S,
                  relief="flat", activebackground=LINE, activeforeground=TEXT, padx=10, pady=4,
                  cursor="hand2").pack(side="left", padx=(6, 0))
        tk.Button(selrow_t, text="☐ 取消全选", command=self._unselect_all_targets, bg=CARD2, fg=TEXT, font=FONT_S,
                  relief="flat", activebackground=LINE, activeforeground=TEXT, padx=10, pady=4,
                  cursor="hand2").pack(side="left", padx=(6, 0))
        tk.Label(selrow_t, text="（只影响目标库；全选后会自动把「作品来源」切到目标账号）", bg=CARD, fg=MUTED,
                 font=FONT_S).pack(side="left", padx=(10, 0))

        trow = tk.Frame(acard2, bg=CARD)
        trow.pack(fill="x", pady=(2, 0))
        self.tgt_rows: dict[str, tk.Frame] = {}
        tgt_outer, self.tgt_box = self._scroll_list(trow, height=7)
        tgt_outer.pack(side="left", fill="both", expand=True)
        self.tgt_canvas = tgt_outer.winfo_children()[0] if tgt_outer.winfo_children() else None
        tbtns = tk.Frame(trow, bg=CARD)
        tbtns.pack(side="left", padx=(10, 0), fill="y")
        self.tgtbtns_frame = tbtns
        for _t, _cmd in (
            ("＋ 添加目标（含头像昵称）", lambda: self._add_target(False)),
            ("＋ 只记抖音号", lambda: self._add_target(True)),
            ("删除该目标", self._delete_target),
        ):
            tk.Button(tbtns, text=_t, command=_cmd, bg=CARD2, fg=TEXT, font=FONT_S,
                      relief="flat", activebackground=LINE, activeforeground=TEXT, padx=12, pady=6,
                      cursor="hand2", anchor="w", width=14).pack(pady=2, fill="x")

        row3 = tk.Frame(acard2, bg=CARD)
        row3.pack(fill="x", pady=(8, 0))
        tk.Label(row3, text="目标抖音号 / 主页链接", bg=CARD, fg=MUTED, font=FONT_S).pack(side="left")
        self.v_target = tk.StringVar(value="")
        self.ent_target = tk.Entry(row3, textvariable=self.v_target, bg=CARD2, fg=TEXT, relief="flat",
                                   insertbackground=TEXT, font=FONT)
        self.ent_target.pack(side="left", fill="x", expand=True, padx=6)

        row4 = tk.Frame(acard2, bg=CARD)
        row4.pack(fill="x", pady=(8, 0))
        self.row_flags = row4
        self._key_widgets["row_flags"] = row4
        tk.Checkbutton(row4, text="试运行（只检测不操作）", variable=self.v_dry, bg=CARD, fg=TEXT,
                       font=FONT_S, selectcolor=CARD2, activebackground=CARD, activeforeground=TEXT,
                       relief="flat", highlightthickness=0).pack(side="left", padx=(0, 16))
        tk.Checkbutton(row4, text="完播（动作做完后把视频播到底）", variable=self.v_watch_full, bg=CARD,
                       fg=TEXT, font=FONT_S, selectcolor=CARD2, activebackground=CARD,
                       activeforeground=TEXT, relief="flat", highlightthickness=0).pack(side="left")
        tk.Checkbutton(row4, text="完播静音", variable=self.v_watch_mute, bg=CARD,
                       fg=TEXT, font=FONT_S, selectcolor=CARD2, activebackground=CARD,
                       activeforeground=TEXT, relief="flat", highlightthickness=0).pack(side="left", padx=(10, 0))
        tk.Checkbutton(row4, text="并行执行（多开浏览器窗口同时跑）", variable=self.v_parallel, bg=CARD,
                       fg=TEXT, font=FONT_S, selectcolor=CARD2, activebackground=CARD,
                       activeforeground=TEXT, relief="flat", highlightthickness=0).pack(side="left", padx=(10, 0))
        tk.Label(row4, text="最多", bg=CARD, fg=MUTED, font=FONT_S).pack(side="left", padx=(10, 4))
        self.v_par = tk.StringVar(value="3")
        tk.Spinbox(row4, from_=1, to=9, width=3, textvariable=self.v_par, bg=CARD2, fg=TEXT,
                   relief="flat", buttonbackground=CARD2, font=FONT_S).pack(side="left")

        self.hint = tk.Label(acard2, text="", bg=CARD, fg=MUTED, font=FONT_S, anchor="w", justify="left")
        self.hint.pack(fill="x", pady=(8, 0))
        self._sync_hint()

        # ---- ★ 已选统计（底部实时更新）----
        self.sel_hint = tk.Label(wrap, text="", bg=BG, fg=TEXT, font=FONT_S, anchor="w", justify="left",
                                 wraplength=980)
        self.sel_hint.pack(fill="x", pady=(8, 0))

        # ---- 只浏览（★ v1.0.8：这一排原来的「▶ 运行 / ■ 停止运行」两个按钮和
        #   下面的运行时长行，已按用户要求删除/搬到顶部栏；这里只剩"只浏览 + 停留 N 秒"，
        #   排版、间距、控件一点没动）----
        runrow = tk.Frame(wrap, bg=BG)
        runrow.pack(fill="x", pady=(12, 0))
        self.btn_browse = tk.Button(runrow, text="🕒 只浏览", command=self._browse, bg=CARD2, fg=TEXT,
                                    font=FONT, relief="flat", activebackground=LINE, activeforeground=TEXT,
                                    padx=18, pady=11, cursor="hand2")
        self.btn_browse.pack(side="left")
        tk.Label(runrow, text="停留", bg=BG, fg=MUTED, font=FONT_S).pack(side="left", padx=(10, 4))
        self.v_stay = tk.StringVar(value="60")
        tk.Spinbox(runrow, from_=5, to=3600, increment=10, width=6, textvariable=self.v_stay,
                   bg=CARD2, fg=TEXT, relief="flat", buttonbackground=CARD2, font=FONT).pack(side="left")
        tk.Label(runrow, text="秒（不点赞不评论）", bg=BG, fg=MUTED, font=FONT_S).pack(side="left", padx=(4, 0))

        # ---- ★ 间隔：秒 / 分钟（每条作品之间、回大厅闲逛都按它随机等待）----
        self._build_gap_ui(wrap)

        # ---- ★ v1.5.2 观看时长：点赞/收藏/评论**各自**的前置观看时长（秒/分钟）----
        self._build_pre_wait_ui(wrap)

        # ---- ★ v1.5.3 搜索前「推荐页预热浏览」----
        self._build_prebrowse_ui(wrap)

        # ---- ★ v1.5.9：「推荐功能」勾选框已经移到上面「② 要做的动作」那**一行**里了 ----
        #   （和「点赞 / 收藏 / 评论」同一排：推荐（评论后按 P））

        # ---- ★ v1.5.7 验证码等待：检测到验证码时**不关页面**，停下来等你手动输入 ----
        self._build_captcha_ui(wrap)

        # ---- ★ 省内存模式（并行时内存紧张就勾上）----
        lm = tk.Frame(wrap, bg=BG)
        lm.pack(fill="x", pady=(6, 0))
        self.v_low_memory = tk.BooleanVar(value=bool(getattr(self.cfg.browser, "low_memory", False)))
        self.chk_low_memory = tk.Checkbutton(
            lm, text="省内存模式（不加载图片/禁GPU，适合并行时内存紧张）", variable=self.v_low_memory,
            command=self._toggle_low_memory, bg=BG, fg=TEXT, font=FONT_S, selectcolor=CARD2,
            activebackground=BG, activeforeground=TEXT, relief="flat", highlightthickness=0,
        )
        self.chk_low_memory.pack(side="left")
        tk.Label(
            lm, text="　提示：空图只是不显示图片，点赞/收藏/评论不受影响（都是 DOM 操作）", bg=BG, fg=MUTED,
            font=FONT_S,
        ).pack(side="left")

        # ---- ★ v1.5.3：使用 GPU 加速（放在「省内存模式」**正下方**，两者互斥）----
        gm = tk.Frame(wrap, bg=BG)
        gm.pack(fill="x", pady=(4, 0))
        self.v_use_gpu = tk.BooleanVar(value=bool(getattr(self.cfg.browser, "use_gpu", False)))
        self.chk_use_gpu = tk.Checkbutton(
            gm,
            text="使用 GPU 加速（显卡渲染更流畅；与省内存模式互斥，勾上会自动关掉省内存模式）",
            variable=self.v_use_gpu, command=self._toggle_use_gpu, bg=BG, fg=TEXT, font=FONT_S,
            selectcolor=CARD2, activebackground=BG, activeforeground=TEXT, relief="flat", highlightthickness=0,
        )
        self.chk_use_gpu.pack(side="left")
        tk.Label(
            gm,
            text="　⚠ 诚实提示：GPU 加速省的是 **CPU 渲染负担**，不会降低内存占用（想省内存请用「省内存模式」）",
            bg=BG, fg=WARN, font=FONT_S,
        ).pack(side="left")
        self.gpu_hint = tk.Label(wrap, text="", bg=BG, fg=MUTED, font=FONT_S, anchor="w", justify="left",
                                 wraplength=980)
        self.gpu_hint.pack(fill="x", pady=(2, 0))
        self._sync_gpu_hint()

        # ★ v1.0.8：控制台那一排的「▶ 运行 / ■ 停止运行」按钮已删除，
        #   runrow 里只剩「🕒 只浏览 / 停留 N 秒」；运行入口只有顶部栏那一个。
        self._key_widgets.update({
            "btn_browse": self.btn_browse,
            "row_run": runrow,
        })

        # ---- 日志 ----
        lcard = self._card(wrap, "③ 运行日志")
        self.logbox = tk.Text(lcard, height=12, bg="#0a0c10", fg="#c9d3e0", font=MONO, wrap="word",
                              relief="flat", padx=8, pady=6, state="disabled")
        lscroll = scrollbar(lcard, command=self.logbox.yview, troughcolor=CARD)
        self.logbox.configure(yscrollcommand=lscroll.set)
        lscroll.pack(side="right", fill="y")
        self.logbox.pack(side="left", fill="both", expand=True)

        self._update_sel_hint()      # 初始化底部「已选：操作号 N 个 ｜ 目标号 M 个」
        # ★ v1.4.9：几行"横向可滚"的行，子控件是在 _hscroll_row() 之后才 pack 进去的，
        #   这里统一补一遍滚轮绑定（内容放得下时它们不吃事件，不影响上下滚）。
        for _row in (prow, arow, selrow_t,
                     getattr(self, "row_gap_unit", None), getattr(self, "row_gap_custom", None),
                     getattr(self, "row_pre_unit", None), *getattr(self, "_pre_rows", [])):
            try:
                c = getattr(_row, "_dy_hcanvas", None)
                if c is not None:
                    self._bind_hwheel_recursive(_row, c)
            except Exception:  # noqa: BLE001
                continue

    # ============================================================
    #  ★ 间隔（秒 / 分钟）与省内存模式
    # ============================================================
        # ★ v1.0.36：极简模式（把高级选项折叠起来、把长说明藏掉）
        self._apply_minimal_console()

    # ---- ★ v1.0.36：控制台「极简模式」----
    #: 这些关键词所在的整块会被收进「⚙ 高级选项」（默认折叠）
    MINIMAL_ADV_KEYWORDS = (
        "任务预设", "一键全自动", "只浏览", "新作品", "推荐页浏览", "一次检测",
        "预设", "全自动", "配方",
        "评论内容来源", "间隔", "观看时长", "预热", "验证码等待", "省内存", "GPU",
    )
    #: 这些块**绝不折叠**（核心操作）
    MINIMAL_KEEP_KEYWORDS = ("账号库", "目标账号库", "要做的动作", "已选")

    def _apply_minimal_console(self) -> None:
        """把控制台里不常用但有的选项折叠起来，长说明隐藏 —— 只留核心操作。"""
        if not getattr(self, "_new_ui", True):
            return
        try:
            minimal = bool(getattr(getattr(self.cfg, "ui", None), "minimal_console", True))
        except Exception:  # noqa: BLE001
            minimal = True
        if not minimal:
            return
        body = getattr(self, "_console_body", None)
        if body is None:
            return
        try:
            frames = [w for w in body.winfo_children() if isinstance(w, tk.Frame)]
        except Exception:  # noqa: BLE001
            return
        adv: list = []
        for f in frames:
            try:
                texts = self._collect_texts(f)
            except Exception:  # noqa: BLE001
                continue
            blob = " ".join(texts)
            if any(k in blob for k in self.MINIMAL_KEEP_KEYWORDS):
                continue
            if any(k in blob for k in self.MINIMAL_ADV_KEYWORDS):
                adv.append(f)
        self._minimal_adv_frames = adv
        self._minimal_hidden = True
        for f in adv:
            try:
                f.pack_forget()
            except Exception:  # noqa: BLE001
                pass
        # 顶部加一条「高级选项」开关（默认收起）
        try:
            bar = tk.Frame(body, bg=BG)
            btn = tk.Button(
                bar, text="⚙ 选项设置（%d 项高级）" % len(adv), command=self._open_options_dialog,
                bg=CARD2, fg=TEXT, font=FONT_S, relief="flat", activebackground=LINE,
                activeforeground=TEXT, padx=10, pady=3, cursor="hand2",
            )
            btn.pack(side="left", padx=(10, 0))
            self.btn_minimal = btn
            first = None
            try:
                kids = [w for w in body.winfo_children() if w is not bar]
                first = kids[0] if kids else None
            except Exception:  # noqa: BLE001
                first = None
            if first is not None:
                bar.pack(side="top", fill="x", pady=(0, 8), before=first)
            else:
                bar.pack(side="top", fill="x", pady=(0, 8))
            self._minimal_bar = bar
        except Exception:  # noqa: BLE001
            pass
        # 隐藏一大段说明（长文本 Label），但不动日志框/列表
        self._hide_long_hints()

    def _collect_texts(self, frame, depth: int = 3) -> list:
        """收集一个控件下所有 Label/Button 的文字（最多 3 层）。"""
        out: list = []
        if depth < 0:
            return out
        try:
            kids = frame.winfo_children()
        except Exception:  # noqa: BLE001
            return out
        for w in kids:
            try:
                if isinstance(w, (tk.Label, tk.Button, tk.Checkbutton)):
                    txt = str(w.cget("text") or "")
                    if txt:
                        out.append(txt)
            except Exception:  # noqa: BLE001
                pass
            if isinstance(w, (tk.Frame, tk.LabelFrame)):
                out.extend(self._collect_texts(w, depth - 1))
        return out

    def _hide_long_hints(self) -> None:
        """把控制台里那种一整段解释的小字隐藏（>45 字且是 Label）。"""
        body = getattr(self, "_console_body", None)
        if body is None:
            return
        hidden = getattr(self, "_minimal_hints", None)
        if hidden is None:
            hidden = []
            self._minimal_hints = hidden

        def walk(w, depth: int = 0) -> None:
            if depth > 4:
                return
            try:
                kids = w.winfo_children()
            except Exception:  # noqa: BLE001
                return
            for k in kids:
                if isinstance(k, tk.Label):
                    try:
                        txt = str(k.cget("text") or "")
                    except Exception:  # noqa: BLE001
                        txt = ""
                    if len(txt) > 45 and "\\n" not in txt:
                        try:
                            k.pack_forget()
                            hidden.append(k)
                        except Exception:  # noqa: BLE001
                            pass
                        continue
                if isinstance(k, (tk.Frame, tk.LabelFrame)):
                    walk(k, depth + 1)

        walk(body)

    def _open_options_dialog(self) -> None:
        """★ v1.0.36（用户要求）：选项设置弹窗 —— 不是只能勾选，而是**能直接改数值**。

        这里的输入框/勾选框都绑定页面上的**同一批 StringVar/BooleanVar**：
        改完点「✔ 应用」，页面立刻用新值（不用重启）。
        """
        win = tk.Toplevel(self.root)
        win.title("选项设置")
        win.configure(bg=CARD)
        win.geometry("560x620")
        win.transient(self.root)

        tk.Label(win, text="选项设置", bg=CARD, fg=TEXT, font=FONT_T).pack(pady=(14, 2))
        tk.Label(win, text="改完点「✔ 应用」立即生效（页面上的控件同步变化）",
                 bg=CARD, fg=MUTED, font=FONT_S).pack(pady=(0, 10))

        outer = tk.Frame(win, bg=CARD)
        outer.pack(fill="both", expand=True, padx=14)
        canvas = tk.Canvas(outer, bg=CARD, highlightthickness=0)
        bar = tk.Scrollbar(outer, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=bar.set)
        bar.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)
        form = tk.Frame(canvas, bg=CARD)
        canvas.create_window((0, 0), window=form, anchor="nw")
        form.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>", lambda e: canvas.itemconfigure(
            canvas.find_all()[0], width=canvas.winfo_width()) if canvas.find_all() else None)

        def section(title: str) -> None:
            tk.Label(form, text=title, bg=CARD, fg=(ACCENT if False else TEXT), font=FONT_B,
                     anchor="w").pack(fill="x", pady=(10, 2))
            tk.Frame(form, bg=LINE, height=1).pack(fill="x", pady=(0, 6))

        def row_num(label: str, var, unit_hint: str = "", width: int = 8) -> None:
            row = tk.Frame(form, bg=CARD)
            row.pack(fill="x", pady=(2 if getattr(self, "_new_ui", True) else 3))
            tk.Label(row, text=label, bg=CARD, fg=TEXT, font=FONT_S, width=22, anchor="w").pack(side="left")
            tk.Entry(row, textvariable=var, width=width, bg=CARD2, fg=TEXT, insertbackground=TEXT,
                     relief="flat", font=FONT_S).pack(side="left", padx=(4, 6))
            if unit_hint:
                tk.Label(row, text=unit_hint, bg=CARD, fg=MUTED, font=FONT_S).pack(side="left")

        def row_bool(label: str, var, hint: str = "") -> None:
            row = tk.Frame(form, bg=CARD)
            row.pack(fill="x", pady=1)
            tk.Checkbutton(row, text=label, variable=var, bg=CARD, fg=TEXT, font=FONT_S,
                           selectcolor=CARD2, activebackground=CARD, activeforeground=TEXT,
                           anchor="w").pack(side="left")
            if hint:
                tk.Label(row, text=hint, bg=CARD, fg=MUTED, font=FONT_S).pack(side="left", padx=(8, 0))

        section("数量 / 节奏")
        row_num("每个操作号做几个作品", self.v_count, "个（1~50）")
        row_num("并行窗口数", self.v_par, "个（1~10）")
        row_num("只浏览停留", self.v_stay, "秒")
        section("间隔（每条作品之间随机等待）")
        row_num("最短", self.v_gap_lo)
        row_num("最长", self.v_gap_hi)
        row_num("单位（秒/分）", self.v_gap_unit)
        section("观看时长（点赞/收藏/评论前）")
        row_num("单位（秒/分）", self.v_pre_unit)
        section("推荐页预热浏览")
        row_num("最短", self.v_prebrowse_lo)
        row_num("最长", self.v_prebrowse_hi)
        row_num("单位（秒/分）", self.v_prebrowse_unit)
        section("验证码")
        row_num("等待你手动验证", self.v_captcha_wait, "秒（0=不等）")
        row_num("提醒间隔", self.v_captcha_popup_interval, "秒")
        row_num("最多提醒", self.v_captcha_popup_max, "次")
        section("新作品监测")
        row_bool("只盯新作品（推荐四连）", self.v_new_works)
        row_num("只看最近", self.v_new_hours, "小时")
        row_num("运行分钟数", self.v_new_minutes, "分（0=不限时）")
        row_num("作品间浏览", self.v_new_browse, "分")
        row_num("一次检测几个作品", self.v_new_check, "个（1~10）")
        section("开关")
        row_bool("点赞", self.v_like)
        row_bool("收藏", self.v_collect)
        row_bool("评论", self.v_comment)
        row_bool("推荐方式（进主页点作品卡片）", self.v_recommend)
        row_bool("完播（看完再点赞）", self.v_watch_full)
        row_bool("完播静音", self.v_watch_mute)
        row_bool("并行（多账号同时跑）", self.v_parallel)
        row_bool("试运行（只检测不操作）", self.v_dry)
        row_bool("省内存模式", self.v_low_memory)
        row_bool("GPU 加速", self.v_use_gpu)

        section("页面显示（勾上=显示在控制台，不勾=收起）")
        show_vars: list = []
        for f in list(getattr(self, "_minimal_adv_frames", []) or []):
            try:
                texts = [x for x in self._collect_texts(f) if x.strip()]
                title = (texts[0] if texts else "未命名选项").strip()[:24]
            except Exception:  # noqa: BLE001
                title = "未命名选项"
            v = tk.BooleanVar(value=not bool(getattr(self, "_minimal_hidden", True)))
            show_vars.append((f, v))
            tk.Checkbutton(form, text=title, variable=v, bg=CARD, fg=MUTED, font=FONT_S,
                           selectcolor=CARD2, activebackground=CARD, activeforeground=TEXT,
                           anchor="w").pack(fill="x", pady=1)

        def _apply() -> None:
            hidden_any = False
            for f, v in show_vars:
                try:
                    if v.get():
                        f.pack(fill="x", pady=6)
                    else:
                        f.pack_forget()
                        hidden_any = True
                except Exception:  # noqa: BLE001
                    pass
            self._minimal_hidden = hidden_any
            self._flash("✔ 选项已应用（数值改完直接生效）", "ok")
            win.destroy()

        bottom = tk.Frame(win, bg=CARD)
        bottom.pack(fill="x", padx=14, pady=12)
        tk.Button(bottom, text="✔ 应用", command=_apply, bg=ACCENT, fg="#ffffff", font=FONT_B,
                  relief="flat", padx=16, pady=6, cursor="hand2").pack(side="right")
        tk.Button(bottom, text="取消", command=win.destroy, bg=CARD2, fg=TEXT, font=FONT_S,
                  relief="flat", padx=12, pady=6, cursor="hand2").pack(side="right", padx=8)

    def _toggle_minimal_console(self) -> None:
        """展开 / 收起「高级选项」。"""
        body = getattr(self, "_console_body", None)
        frames = getattr(self, "_minimal_adv_frames", [])
        if body is None or not frames:
            return
        show = bool(getattr(self, "_minimal_hidden", True))
        for f in frames:
            try:
                if show:
                    f.pack(fill="x", pady=6)
                else:
                    f.pack_forget()
            except Exception:  # noqa: BLE001
                pass
        self._minimal_hidden = not show
        try:
            self.btn_minimal.configure(
                text=("⚙ 收起高级选项" if show else "⚙ 高级选项（%d 项）" % len(frames)))
        except Exception:  # noqa: BLE001
            pass

    # ==================== ★ v1.0.37：右栏「通知卡」 ====================
    def _build_notice_panel(self) -> None:
        """控制台右侧一列通知：验证码 / 今日已达标 / 登录失效 / 离线（都可点击处理）。"""
        try:
            panel = tk.Frame(self.console_frame, bg=CARD, width=236)
            panel.pack(side="right", fill="y", padx=(8, 0))
            panel.pack_propagate(False)
            tk.Label(panel, text="通知", bg=CARD, fg=TEXT, font=FONT_B,
                     anchor="w").pack(fill="x", padx=10, pady=(8, 2))
            tk.Frame(panel, bg=LINE, height=1).pack(fill="x", padx=10)
            self.notice_box = tk.Frame(panel, bg=CARD)
            self.notice_box.pack(fill="both", expand=True, padx=8, pady=6)
            self._notice_last = 0.0
            self._notice_sig = "__init__"
        except Exception as exc:  # noqa: BLE001
            try:
                self.log.debug("右栏通知区未建立（忽略）：%s", exc)
            except Exception:  # noqa: BLE001
                pass

    def _notice_card(self, color: str, title: str, detail: str, action: str, cmd) -> None:
        card = tk.Frame(self.notice_box, bg=CARD2)
        card.pack(fill="x", pady=3)
        tk.Frame(card, bg=color, width=3).pack(side="left", fill="y")
        body = tk.Frame(card, bg=CARD2)
        body.pack(side="left", fill="both", expand=True, padx=8, pady=6)
        tk.Label(body, text=title, bg=CARD2, fg=color, font=FONT_B, anchor="w").pack(fill="x")
        if detail:
            tk.Label(body, text=detail, bg=CARD2, fg=MUTED, font=FONT_S,
                     anchor="w", justify="left", wraplength=180).pack(fill="x", pady=(1, 0))
        if action and cmd is not None:
            tk.Button(body, text=action, command=cmd, bg=CARD, fg=TEXT, font=FONT_S,
                      relief="flat", activebackground=LINE, activeforeground=TEXT,
                      padx=8, pady=2, cursor="hand2").pack(anchor="w", pady=(5, 0))

    def _refresh_notices(self) -> None:
        """每 2 秒刷一次（内容没变就不重画，避免闪烁/占 CPU）。"""
        box = getattr(self, "notice_box", None)
        if box is None:
            return
        now = time.monotonic()
        if now - float(getattr(self, "_notice_last", 0.0) or 0.0) < 2.0:
            return
        self._notice_last = now
        items: list = []
        try:
            from douyin_auto.daily_limit import DailyWorkLimit

            lim = DailyWorkLimit(self.cfg, self.log)
        except Exception:  # noqa: BLE001
            lim = None
        for a in (self.accounts or []):
            name = a.display_name()
            try:
                if a.is_need_captcha():
                    items.append((WARN, "⚠ 需要验证码", name, "打开窗口",
                                  lambda x=a: self._show_window_for_account(x.id, x.display_name())))
                if a.is_login_expired():
                    items.append(("#7a2b32", "🔑 登录已失效", name, "重新登录",
                                  lambda x=a: self._relogin_account(x)))
                if lim is not None and lim.exceeded(a.id):
                    items.append((MUTED, "⛔ 今日已达标", "%s（%d/%d）" % (name, lim.used(a.id), lim.limit),
                                  "查看", lambda: self._open_tasks_window()))
            except Exception:  # noqa: BLE001
                continue
        try:
            busy = bool(self.manager.is_running())
            if not busy:
                for t in (self.manager.task_list() if hasattr(self.manager, "task_list") else []):
                    items.append((OK, "任务#%s 运行中" % t.get("id"), str(t.get("progress") or ""),
                                  "看任务", lambda: self._open_tasks_window()))
                    break
        except Exception:  # noqa: BLE001
            pass
        try:
            net = str(self.net_label.cget("text") or "")
            if net:
                col = OK if "在线" in net and "离线" not in net else MUTED
                items.append((col, net, "账号中心连接状态", "我的账号", lambda: self._open_my_account()))
        except Exception:  # noqa: BLE001
            pass
        sig = "|".join("%s/%s" % (a, b) for a, b, _c, _d in [(i[0], i[1], i[2], i[3]) for i in items])
        if (sig or "__empty__") == getattr(self, "_notice_sig", ""):
            return
        self._notice_sig = sig or "__empty__"
        try:
            for w in box.winfo_children():
                w.destroy()
        except Exception:  # noqa: BLE001
            return
        if not items:
            tk.Label(box, text="✓ 一切正常", bg=CARD, fg=MUTED, font=FONT_S).pack(anchor="w", pady=8)
            return
        # 最多显示 6 条，多的折叠成一行
        for color, title, detail, action, cmd in items[:6]:
            self._notice_card(color, title, detail, action, cmd)
        if len(items) > 6:
            tk.Label(box, text="还有 %d 条通知…" % (len(items) - 6), bg=CARD, fg=MUTED,
                     font=FONT_S).pack(anchor="w", pady=(4, 0))

    # ==================== ★ v1.0.37：独立「日志」页 ====================
    def _build_log_view(self) -> None:
        """日志页：和底部日志同一份内容，单独一页大屏看（不打断控制台）。"""
        try:
            head = tk.Frame(self.log_frame, bg=BG)
            head.pack(fill="x", pady=(6, 6))
            tk.Label(head, text="运行日志", bg=BG, fg=TEXT, font=FONT_T).pack(side="left")
            self.log_view_hint = tk.Label(head, text="", bg=BG, fg=MUTED, font=FONT_S)
            self.log_view_hint.pack(side="left", padx=(12, 0))
            tk.Button(head, text="⬇ 打开 logs 目录", command=self._open_logs_dir,
                      bg=CARD2, fg=TEXT, font=FONT_S, relief="flat", activebackground=LINE,
                      activeforeground=TEXT, padx=12, pady=5, cursor="hand2").pack(side="right")
            tk.Button(head, text="🧹 清空本页", command=self._clear_log_view,
                      bg=CARD2, fg=TEXT, font=FONT_S, relief="flat", activebackground=LINE,
                      activeforeground=TEXT, padx=12, pady=5, cursor="hand2").pack(side="right", padx=8)
            wrap = tk.Frame(self.log_frame, bg=CARD)
            wrap.pack(fill="both", expand=True)
            view = tk.Text(wrap, bg=LOGBG, fg=TEXT, insertbackground=TEXT, relief="flat",
                           font=("Consolas", 9), wrap="none", state="disabled")
            bar = tk.Scrollbar(wrap, command=view.yview)
            view.configure(yscrollcommand=bar.set)
            bar.pack(side="right", fill="y")
            view.pack(side="left", fill="both", expand=True)
            self.log_view = view
            self._log_view_lines = 0
        except Exception as exc:  # noqa: BLE001
            try:
                self.log.debug("日志页未建立（忽略）：%s", exc)
            except Exception:  # noqa: BLE001
                pass

    def _append_log_view(self, lines: list) -> None:
        view = getattr(self, "log_view", None)
        if view is None or not lines:
            return
        try:
            view.configure(state="normal")
            view.insert("end", "\n".join(lines) + "\n")
            self._log_view_lines = int(getattr(self, "_log_view_lines", 0)) + len(lines)
            if self._log_view_lines > 6000:
                view.delete("1.0", "1500.0")
                self._log_view_lines -= 1500
            view.see("end")
            view.configure(state="disabled")
        except Exception:  # noqa: BLE001
            pass

    def _clear_log_view(self) -> None:
        view = getattr(self, "log_view", None)
        if view is None:
            return
        try:
            view.configure(state="normal")
            view.delete("1.0", "end")
            view.configure(state="disabled")
            self._log_view_lines = 0
        except Exception:  # noqa: BLE001
            pass

    def _open_logs_dir(self) -> None:
        try:
            path = self.cfg.abspath("logs")
            path.mkdir(parents=True, exist_ok=True)
            os.startfile(str(path))  # noqa: S606
        except Exception as exc:  # noqa: BLE001
            self._flash("✘ 打开 logs 目录失败：%s" % exc, "err")

    # ==================== ★ v1.0.38：分组卡片（控制台） ====================
    def _build_groups_section(self) -> None:
        """控制台顶部：分组卡片区（新界面）。旧版界面不显示。"""
        if not getattr(self, "_new_ui", True):
            return
        try:
            from douyin_auto.groups_store import GroupStore

            if not hasattr(self, "groups") or self.groups is None:
                self.groups = GroupStore(self.cfg, self.log)
        except Exception as exc:  # noqa: BLE001
            try:
                self.log.warning("分组功能不可用：%s", exc)
            except Exception:  # noqa: BLE001
                pass
            return
        try:
            wrap = getattr(self, "_console_body", None)
            if wrap is None:
                return
            head = tk.Frame(wrap, bg=BG)
            tk.Label(head, text="分组", bg=BG, fg=TEXT, font=FONT_T).pack(side="left")
            tk.Label(head, text="一个分组 = 一个操作号 + 它要做的目标（运行 = 开一个窗口）",
                     bg=BG, fg=MUTED, font=FONT_S).pack(side="left", padx=(12, 0))
            tk.Button(head, text="📚 账号库", command=self._open_account_library,
                      bg=CARD2, fg=TEXT, font=FONT_S, relief="flat", activebackground=LINE,
                      activeforeground=TEXT, padx=12, pady=4, cursor="hand2").pack(side="right")
            self.groups_box = tk.Frame(wrap, bg=BG)
            first = None
            try:
                kids = [w for w in wrap.winfo_children() if w is not head and w is not self.groups_box]
                first = kids[0] if kids else None
            except Exception:  # noqa: BLE001
                first = None
            if first is not None:
                head.pack(side="top", fill="x", pady=(2, 6), before=first)
                self.groups_box.pack(fill="x", pady=(0, 8), before=first)
            else:
                head.pack(fill="x", pady=(2, 6))
                self.groups_box.pack(fill="x", pady=(0, 8))
            self._render_groups()
        except Exception as exc:  # noqa: BLE001
            try:
                self.log.debug("分组区未建立：%s", exc)
            except Exception:  # noqa: BLE001
                pass

    def _group_targets_text(self, g) -> str:
        names = []
        try:
            for tid in (g.target_ids or []):
                t = self.targets.get(tid) if self.targets is not None else None
                names.append(t.display_name() if t is not None else tid)
        except Exception:  # noqa: BLE001
            pass
        if not names:
            return "未选目标"
        head = "、".join(names[:3])
        return head + ("" if len(names) <= 3 else " 等 %d 个" % len(names))

    def _group_account_text(self, g) -> str:
        try:
            acc = next((a for a in (self.accounts or []) if a.id == g.account_id), None)
            if acc is not None:
                return acc.display_name()
        except Exception:  # noqa: BLE001
            pass
        return g.account_id or "未选操作号"

    def _render_groups(self) -> None:
        box = getattr(self, "groups_box", None)
        if box is None:
            return
        try:
            for w in box.winfo_children():
                w.destroy()
        except Exception:  # noqa: BLE001
            return
        groups = []
        try:
            groups = self.groups.list() if getattr(self, "groups", None) is not None else []
        except Exception:  # noqa: BLE001
            groups = []
        self._group_cards = groups
        for i, g in enumerate(groups):
            self._group_card(box, g, i)
        self._new_group_card(box)

    def _group_card(self, parent, g, index: int) -> None:
        card = tk.Frame(parent, bg=CARD, highlightbackground=LINE, highlightthickness=1)
        card.pack(fill="x", pady=4)
        top = tk.Frame(card, bg=CARD)
        top.pack(fill="x", padx=12, pady=(9, 0))
        dot = OK if self._group_ready(g) else WARN
        tk.Label(top, text="●", bg=CARD, fg=dot, font=FONT_S).pack(side="left")
        tk.Label(top, text=str(g.name or ("分组 %d" % (index + 1))), bg=CARD, fg=TEXT,
                 font=FONT_B).pack(side="left", padx=(6, 8))
        tk.Label(top, text=self._group_account_text(g), bg=CARD2, fg=TEXT, font=FONT_S,
                 padx=8, pady=2).pack(side="left")
        tk.Label(top, text=self._group_targets_text(g), bg=CARD, fg=MUTED, font=FONT_S).pack(
            side="left", padx=(10, 0))
        tk.Button(top, text="▶ 运行", command=lambda x=g: self._run_group(x),
                  bg=ACCENT, fg="#ffffff", font=FONT_B, relief="flat", padx=14, pady=3,
                  cursor="hand2", activebackground=ACCENT, activeforeground="#ffffff").pack(side="right")
        tk.Button(top, text="✎ 修改", command=lambda x=g: self._open_group_editor(x.id),
                  bg=CARD2, fg=TEXT, font=FONT_S, relief="flat", padx=12, pady=3,
                  cursor="hand2", activebackground=LINE, activeforeground=TEXT).pack(side="right", padx=6)
        acts = self._group_actions_text(g)
        if acts:
            tk.Label(card, text=acts, bg=CARD, fg=MUTED, font=FONT_S, anchor="w").pack(
                fill="x", padx=12, pady=(3, 8))
        else:
            tk.Frame(card, bg=CARD, height=4).pack(fill="x")

    def _new_group_card(self, parent) -> None:
        """新建分组：虚线卡片（用 Canvas 画虚线边框）。"""
        try:
            holder = tk.Frame(parent, bg=BG)
            holder.pack(fill="x", pady=4)
            cv = tk.Canvas(holder, bg=BG, height=54, highlightthickness=0)
            cv.pack(fill="x")
            cv.bind("<Configure>", lambda e, c=cv: c.create_rectangle(
                2, 2, c.winfo_width() - 2, c.winfo_height() - 2, outline=MUTED, dash=(4, 4)))
            btn = tk.Button(holder, text="＋ 新建分组", command=self._open_group_editor,
                            bg=BG, fg=MUTED, font=FONT_B, relief="flat",
                            activebackground=BG, activeforeground=TEXT, cursor="hand2")
            btn.place(relx=0.5, rely=0.5, anchor="center")
        except Exception:  # noqa: BLE001
            try:
                tk.Button(parent, text="＋ 新建分组", command=self._open_group_editor,
                          bg=CARD, fg=TEXT, font=FONT_S, relief="flat").pack(fill="x", pady=4)
            except Exception:  # noqa: BLE001
                pass

    def _group_ready(self, g) -> bool:
        return bool(getattr(g, "account_id", "")) and bool(getattr(g, "target_ids", []))

    def _group_actions_text(self, g) -> str:
        try:
            names = {"like": "点赞", "collect": "收藏", "comment": "评论"}
            acts = [names.get(a, a) for a in (g.actions or [])]
            st = dict(getattr(g, "settings", {}) or {})
            extra = []
            if st.get("recommend"):
                extra.append("推荐方式")
            if st.get("watch_full"):
                extra.append("完播")
            return ("动作：%s ｜ 每个号 %d 个作品%s" % (
                "、".join(acts) or "无", int(g.max_videos or 5),
                (" ｜ " + "、".join(extra)) if extra else ""))
        except Exception:  # noqa: BLE001
            return ""

    # ---------- 分组编辑弹窗 ----------
    def _open_group_editor(self, group_id=None) -> None:
        from douyin_auto.groups_store import Group, GroupStore

        if not hasattr(self, "groups") or self.groups is None:
            self.groups = GroupStore(self.cfg, self.log)
        is_new = not group_id
        g = None
        if is_new:
            base = None
            try:
                groups = self.groups.list()
                base = groups[-1] if groups else None
            except Exception:  # noqa: BLE001
                base = None
            # ★ v1.0.39：默认遵从"控制台当前设置"；若已有分组，仍继承上一组的动作/条数
            defaults = self._console_group_defaults()
            g = Group(id="", name="", account_id="", target_ids=[],
                      actions=list(defaults["actions"]),
                      max_videos=int(defaults["max_videos"]),
                      settings=dict(defaults["settings"]))
            if base is not None and base.account_id:
                g.actions = list(base.actions)
                g.max_videos = int(base.max_videos)
                g.settings = dict(base.settings)
                g.settings.pop("account_id", None)
        else:
            g = self.groups.get(group_id)
            if g is None:
                self._flash("✘ 分组不存在", "err")
                return

        win = tk.Toplevel(self.root)
        win.title("修改分组" if not is_new else "新建分组")
        win.configure(bg=CARD)
        win.geometry("620x640")
        win.transient(self.root)
        tk.Label(win, text=("修改分组" if not is_new else "新建分组"), bg=CARD, fg=TEXT,
                 font=FONT_T).pack(pady=(14, 6))

        form = tk.Frame(win, bg=CARD)
        form.pack(fill="both", expand=True, padx=18)

        row = tk.Frame(form, bg=CARD)
        row.pack(fill="x", pady=4)
        tk.Label(row, text="分组名", bg=CARD, fg=TEXT, font=FONT_S, width=10, anchor="w").pack(side="left")
        v_name = tk.StringVar(value=str(g.name or ""))
        tk.Entry(row, textvariable=v_name, bg=CARD2, fg=TEXT, insertbackground=TEXT,
                 relief="flat", font=FONT_S).pack(side="left", fill="x", expand=True)

        row2 = tk.Frame(form, bg=CARD)
        row2.pack(fill="x", pady=4)
        tk.Label(row2, text="操作号", bg=CARD, fg=TEXT, font=FONT_S, width=10, anchor="w").pack(side="left")
        # ★ v1.0.39：已被其它分组占用的操作号不可再选
        used_ids = self._existing_group_accounts("" if is_new else g.id)
        accs = [a for a in (getattr(self, "accounts", []) or []) if a.id not in used_ids]
        if not accs:
            self._flash("✘ 没有可用的操作号（都已被其它分组占用；先在账号库添加新操作号）", "err")
        labels = [("%s（%s）" % (a.display_name(), a.id)) for a in accs]
        v_acc = tk.StringVar(value="")
        if g.account_id:
            for i, a in enumerate(accs):
                if a.id == g.account_id:
                    v_acc.set(labels[i])
                    break
        combo = tk.OptionMenu(row2, v_acc, *(labels or ["（账号库是空的）"]))
        combo.configure(bg=CARD2, fg=TEXT, relief="flat", highlightthickness=0, font=FONT_S,
                        activebackground=LINE, activeforeground=TEXT, padx=6)
        combo["menu"].configure(bg=CARD2, fg=TEXT, font=FONT_S)
        combo.pack(side="left", fill="x", expand=True)
        tk.Button(row2, text="📚 账号库", command=self._open_account_library, bg=CARD2, fg=TEXT,
                  font=FONT_S, relief="flat", padx=8, pady=2, cursor="hand2").pack(side="left", padx=(8, 0))

        tk.Label(form, text="目标账号（可多选；勾上就参与这个分组）", bg=CARD, fg=TEXT,
                 font=FONT_B, anchor="w").pack(fill="x", pady=(10, 2))
        tgt_wrap = tk.Frame(form, bg=CARD2)
        tgt_wrap.pack(fill="both", expand=True)
        tvars: list = []
        targets = []
        try:
            targets = self.targets.list() if self.targets is not None else []
        except Exception:  # noqa: BLE001
            targets = []
        if not targets:
            tk.Label(tgt_wrap, text="（目标库是空的，先去 📚 账号库 → 目标账号库 添加）", bg=CARD2,
                     fg=MUTED, font=FONT_S).pack(anchor="w", padx=8, pady=6)
        for t in targets[:200]:
            v = tk.BooleanVar(value=t.id in (g.target_ids or []))
            tvars.append((t.id, v))
            tk.Checkbutton(tgt_wrap, text="%s（%s）" % (t.display_name(), t.douyin_id or t.id),
                           variable=v, bg=CARD2, fg=TEXT, font=FONT_S, selectcolor=CARD,
                           activebackground=CARD2, activeforeground=TEXT, anchor="w").pack(
                fill="x", padx=6)

        tk.Label(form, text="工作设置", bg=CARD, fg=TEXT, font=FONT_B, anchor="w").pack(fill="x", pady=(10, 2))
        acts_row = tk.Frame(form, bg=CARD)
        acts_row.pack(fill="x")
        v_like = tk.BooleanVar(value="like" in (g.actions or []))
        v_collect = tk.BooleanVar(value="collect" in (g.actions or []))
        v_comment = tk.BooleanVar(value="comment" in (g.actions or []))
        v_recommend = tk.BooleanVar(value=bool((g.settings or {}).get("recommend", False)))
        v_full = tk.BooleanVar(value=bool((g.settings or {}).get("watch_full", False)))
        v_follow = tk.BooleanVar(value=bool((g.settings or {}).get("follow_console", True)))
        for text, var in (("点赞", v_like), ("收藏", v_collect), ("评论", v_comment),
                          ("推荐方式", v_recommend), ("完播", v_full), ("跟随控制台设置", v_follow)):
            tk.Checkbutton(acts_row, text=text, variable=var, bg=CARD, fg=TEXT, font=FONT_S,
                           selectcolor=CARD2, activebackground=CARD, activeforeground=TEXT).pack(side="left", padx=(0, 10))
        num_row = tk.Frame(form, bg=CARD)
        num_row.pack(fill="x", pady=(8, 0))
        tk.Label(num_row, text="每个号做几个作品", bg=CARD, fg=TEXT, font=FONT_S).pack(side="left")
        v_max = tk.StringVar(value=str(int(g.max_videos or 5)))
        tk.Entry(num_row, textvariable=v_max, width=6, bg=CARD2, fg=TEXT, insertbackground=TEXT,
                 relief="flat", font=FONT_S).pack(side="left", padx=8)

        def _save() -> None:
            name = v_name.get().strip()
            acc_label = v_acc.get().strip()
            acc_id = ""
            for i, a in enumerate(accs):
                if labels[i] == acc_label:
                    acc_id = a.id
                    break
            target_ids = [tid for tid, v in tvars if v.get()]
            actions = [n for n, v in (("like", v_like), ("collect", v_collect), ("comment", v_comment)) if v.get()]
            if not acc_id:
                self._flash("✘ 先选一个操作号（没有就去账号库添加）", "err")
                return
            if not target_ids:
                self._flash("✘ 至少勾一个目标账号", "err")
                return
            if not actions and not v_recommend.get():
                self._flash("✘ 至少勾一个动作（点赞/收藏/评论/推荐方式）", "err")
                return
            try:
                max_v = max(1, int(v_max.get() or 5))
            except (TypeError, ValueError):
                max_v = 5
            settings = dict(getattr(g, "settings", {}) or {})
            settings.update({"recommend": bool(v_recommend.get()), "watch_full": bool(v_full.get()),
                             "follow_console": bool(v_follow.get())})
            g.name = name or ("%s 分组" % self._group_account_text(g) if g.account_id else "")
            g.account_id = acc_id
            g.target_ids = target_ids
            g.actions = actions
            g.max_videos = max_v
            g.settings = settings
            if not g.name:
                g.name = "%s 分组" % next((a.display_name() for a in accs if a.id == acc_id), acc_id)
            if is_new:
                ok, msg = self.groups.add(g)
            else:
                ok, msg = self.groups.update(g)
            self._flash(("✔ " if ok else "✘ ") + str(msg), "ok" if ok else "err")
            if ok:
                win.destroy()
                self._render_groups()
                try:
                    self._refresh_notices()
                except Exception:  # noqa: BLE001
                    pass

        bar = tk.Frame(win, bg=CARD)
        bar.pack(fill="x", padx=18, pady=12)
        tk.Button(bar, text="✔ 保存", command=_save, bg=ACCENT, fg="#ffffff", font=FONT_B,
                  relief="flat", padx=18, pady=6, cursor="hand2").pack(side="right")
        tk.Button(bar, text="取消", command=win.destroy, bg=CARD2, fg=TEXT, font=FONT_S,
                  relief="flat", padx=12, pady=6, cursor="hand2").pack(side="right", padx=8)

    # ---------- 运行分组 ----------
    def _run_group(self, g) -> None:
        """运行一个分组：一个操作号 + 它组内的目标（= 一个窗口）。"""
        if not self._group_ready(g):
            self._flash("✘ 分组还不完整（缺操作号或目标），点「✎ 修改」补上", "err")
            return
        targets = []
        try:
            for tid in g.target_ids:
                t = self.targets.get(tid) if self.targets is not None else None
                if t is not None:
                    targets.append({"source": "search", "query": t.douyin_id or t.url or t.id})
        except Exception:  # noqa: BLE001
            targets = []
        if not targets:
            self._flash("✘ 组内目标都找不到（可能被删了），点「✎ 修改」重选", "err")
            return
        actions = list(g.actions or [])
        max_videos = int(g.max_videos or 5)
        # ★ v1.0.39：分组默认"跟随控制台设置"
        try:
            if bool((g.settings or {}).get("follow_console", True)):
                defaults = self._console_group_defaults()
                actions = list(defaults["actions"]) or actions
                max_videos = int(defaults["max_videos"]) or max_videos
        except Exception:  # noqa: BLE001
            pass
        try:
            ok, msg = self.manager.start_batch(
                account_ids=[g.account_id], targets=targets, actions=actions,
                max_videos=max_videos, dry_run=False, parallel=False,
                kind="task", stay_seconds=60, scroll=True, finish=True,
                force=False, order="target",
            )
        except Exception as exc:  # noqa: BLE001
            ok, msg = False, str(exc)
        self._flash(("✔ " if ok else "✘ ") + "分组「%s」：%s" % (g.name, msg), "ok" if ok else "err")

    def _run_all_groups(self) -> bool:
        """顶部「▶ 运行」：运行控制台里的所有分组（每个分组一个窗口）。"""
        groups = []
        try:
            groups = self.groups.list() if getattr(self, "groups", None) is not None else []
        except Exception:  # noqa: BLE001
            groups = []
        ready = [g for g in groups if self._group_ready(g)]
        if not ready:
            return False
        started = 0
        failed = []
        for g in ready:
            targets = []
            try:
                for tid in g.target_ids:
                    t = self.targets.get(tid) if self.targets is not None else None
                    if t is not None:
                        targets.append({"source": "search", "query": t.douyin_id or t.url or t.id})
            except Exception:  # noqa: BLE001
                targets = []
            if not targets:
                failed.append(g.name)
                continue
            try:
                ok, msg = self.manager.start_batch(
                    account_ids=[g.account_id], targets=targets, actions=list(g.actions or []),
                    max_videos=int(g.max_videos or 5), dry_run=False, parallel=False,
                    kind="task", stay_seconds=60, scroll=True, finish=True,
                    force=False, order="target",
                )
            except Exception as exc:  # noqa: BLE001
                ok, msg = False, str(exc)
            if ok:
                started += 1
            else:
                failed.append("%s（%s）" % (g.name, msg))
        note = "已启动 %d 个分组" % started
        if failed:
            note += "；未启动 %d 个：%s" % (len(failed), "、".join(failed[:3]))
        self._flash(("✔ " if started else "✘ ") + note, "ok" if started else "err")
        return started > 0

    # ---------- 账号库（操作账号库 / 目标账号库） ----------
    def _open_account_library(self) -> None:
        win = tk.Toplevel(self.root)
        win.title("账号库")
        win.configure(bg=CARD)
        win.geometry("720x560")
        win.transient(self.root)
        tk.Label(win, text="账号库", bg=CARD, fg=TEXT, font=FONT_T).pack(pady=(14, 8))
        tabs = tk.Frame(win, bg=CARD)
        tabs.pack(fill="x", padx=16)
        body = tk.Frame(win, bg=CARD)
        body.pack(fill="both", expand=True, padx=16, pady=10)
        state = {"tab": "acc"}

        def _render() -> None:
            for w in body.winfo_children():
                w.destroy()
            if state["tab"] == "acc":
                tk.Button(body, text="＋ 添加操作账号（扫码登录）", command=self._login_new,
                          bg=ACCENT, fg="#ffffff", font=FONT_B, relief="flat", padx=14, pady=5,
                          cursor="hand2").pack(anchor="w", pady=(0, 8))
                accs = list(getattr(self, "accounts", []) or [])
                if not accs:
                    tk.Label(body, text="（还没有操作账号）", bg=CARD, fg=MUTED, font=FONT_S).pack(anchor="w")
                for a in accs:
                    row = tk.Frame(body, bg=CARD2)
                    row.pack(fill="x", pady=2)
                    tk.Label(row, text=a.display_name(), bg=CARD2, fg=TEXT, font=FONT_B,
                             anchor="w").pack(side="left", padx=8, pady=6)
                    tk.Label(row, text=a.id, bg=CARD2, fg=MUTED, font=FONT_S).pack(side="left")
                    tk.Button(row, text="🔑 重新登录", command=lambda x=a: self._relogin_account(x),
                              bg=CARD, fg=TEXT, font=FONT_S, relief="flat", padx=8, pady=2,
                              cursor="hand2").pack(side="right", padx=6)
            else:
                tk.Button(body, text="＋ 添加目标账号", command=self._add_target,
                          bg=ACCENT, fg="#ffffff", font=FONT_B, relief="flat", padx=14, pady=5,
                          cursor="hand2").pack(anchor="w", pady=(0, 8))
                tgts = []
                try:
                    tgts = self.targets.list() if self.targets is not None else []
                except Exception:  # noqa: BLE001
                    tgts = []
                if not tgts:
                    tk.Label(body, text="（还没有目标账号）", bg=CARD, fg=MUTED, font=FONT_S).pack(anchor="w")
                for t in tgts:
                    row = tk.Frame(body, bg=CARD2)
                    row.pack(fill="x", pady=2)
                    tk.Label(row, text=t.display_name(), bg=CARD2, fg=TEXT, font=FONT_B,
                             anchor="w").pack(side="left", padx=8, pady=6)
                    tk.Label(row, text=t.douyin_id or t.id, bg=CARD2, fg=MUTED, font=FONT_S).pack(side="left")
                    tk.Button(row, text="✏ 重命名", command=lambda x=t: self._rename_target(x),
                              bg=CARD, fg=TEXT, font=FONT_S, relief="flat", padx=8, pady=2,
                              cursor="hand2").pack(side="right", padx=6)

        def _switch(which: str) -> None:
            state["tab"] = which
            b_acc.configure(bg=(CARD2 if which == "acc" else CARD), fg=(TEXT if which == "acc" else MUTED))
            b_tgt.configure(bg=(CARD2 if which == "tgt" else CARD), fg=(TEXT if which == "tgt" else MUTED))
            _render()

        b_acc = tk.Button(tabs, text="操作账号库", command=lambda: _switch("acc"), bg=CARD2, fg=TEXT,
                          font=FONT_B, relief="flat", padx=16, pady=6, cursor="hand2")
        b_acc.pack(side="left")
        b_tgt = tk.Button(tabs, text="目标账号库", command=lambda: _switch("tgt"), bg=CARD, fg=MUTED,
                          font=FONT_B, relief="flat", padx=16, pady=6, cursor="hand2")
        b_tgt.pack(side="left", padx=6)
        _render()

    # ==================== ★ v1.0.38：分组页（千川卡片风） ====================
    def _build_group_page(self) -> None:
        try:
            self.build_group_page_inner()
        except Exception as exc:  # noqa: BLE001
            try:
                self.log.debug("%s 未建立（忽略）：%s", "_build_group_page", exc)
            except Exception:  # noqa: BLE001
                pass

    def build_group_page_inner(self) -> None:
        """分组页：卡片网格 + 新建卡（每个分组=一个操作号+组内目标）。"""
        if not hasattr(self, "group_frame"):
            self.group_frame = tk.Frame(self.root, bg=BG)
        head = tk.Frame(self.group_frame, bg=BG)
        head.pack(fill="x", pady=(6, 8))
        tk.Label(head, text="分组", bg=BG, fg=TEXT, font=FONT_T).pack(side="left")
        self.group_count_label = tk.Label(head, text="", bg=BG, fg=MUTED, font=FONT_S)
        self.group_count_label.pack(side="left", padx=(12, 0))
        tk.Button(head, text="＋ 新建分组", command=self._create_empty_group,
                  bg=ACCENT, fg="#ffffff", font=FONT_B, relief="flat", padx=14, pady=5,
                  cursor="hand2").pack(side="right")
        tk.Button(head, text="▶ 运行全部分组", command=self._run_all_groups,
                  bg=CARD2, fg=TEXT, font=FONT_S, relief="flat", padx=12, pady=5,
                  cursor="hand2").pack(side="right", padx=8)
        self.group_grid = tk.Frame(self.group_frame, bg=BG)
        self.group_grid.pack(fill="both", expand=True)
        self._render_group_page()

    def _render_group_page(self) -> None:
        grid = getattr(self, "group_grid", None)
        if grid is None:
            return
        for w in grid.winfo_children():
            w.destroy()
        groups = []
        try:
            groups = self.groups.list() if getattr(self, "groups", None) is not None else []
        except Exception:  # noqa: BLE001
            groups = []
        try:
            self.group_count_label.configure(text="共 %d 个分组（一个分组 = 一个窗口）" % len(groups))
        except Exception:  # noqa: BLE001
            pass
        cols = 3
        for i, g in enumerate(groups):
            card = self._group_card_widget(grid, g, i)
            card.grid(row=i // cols, column=i % cols, padx=6, pady=6, sticky="nsew")
        idx = len(groups)
        new_card = self._new_group_card_widget(grid)
        new_card.grid(row=idx // cols, column=idx % cols, padx=6, pady=6, sticky="nsew")
        for c in range(cols):
            grid.grid_columnconfigure(c, weight=1, uniform="grp")
        # 旧的对话框式渲染函数也指向这里，保持兼容
        self._render_groups = self._render_group_page  # type: ignore[assignment]

    def _group_card_widget(self, parent, g, index: int):
        """千川投放风卡片：标题 + 操作号 + 目标 + 动作 + 底部两个按钮。"""
        card = tk.Frame(parent, bg=CARD, highlightbackground=LINE, highlightthickness=1)
        card.grid_propagate(True)
        top = tk.Frame(card, bg=CARD)
        top.pack(fill="x", padx=12, pady=(10, 2))
        tk.Label(top, text="●", bg=CARD, fg=(OK if self._group_ready(g) else WARN),
                 font=FONT_S).pack(side="left")
        tk.Label(top, text=str(g.name or ("分组 %d" % (index + 1))), bg=CARD, fg=TEXT,
                 font=FONT_B, anchor="w").pack(side="left", padx=(6, 0))
        tk.Label(top, text=("可运行" if self._group_ready(g) else "待配置"), bg=CARD,
                 fg=(OK if self._group_ready(g) else WARN), font=FONT_S).pack(side="right")

        def _kv(k: str, v: str) -> None:
            row = tk.Frame(card, bg=CARD)
            row.pack(fill="x", padx=12, pady=1)
            tk.Label(row, text=k, bg=CARD, fg=MUTED, font=FONT_S, width=6, anchor="w").pack(side="left")
            tk.Label(row, text=v, bg=CARD, fg=TEXT, font=FONT_S, anchor="w",
                     wraplength=240, justify="left").pack(side="left", fill="x", expand=True)

        _kv("操作号", self._group_account_text(g))
        _kv("目标", self._group_targets_text(g))
        _kv("设置", self._group_actions_text(g).replace("动作：", "").replace(" ｜ ", "\n").strip())
        tk.Frame(card, bg=CARD, height=4).pack(fill="x")
        bar = tk.Frame(card, bg=CARD)
        bar.pack(fill="x", padx=10, pady=(4, 10))
        tk.Button(bar, text="▶ 运行", command=lambda x=g: self._run_group(x),
                  bg=ACCENT, fg="#ffffff", font=FONT_B, relief="flat", padx=12, pady=4,
                  cursor="hand2", activebackground=ACCENT, activeforeground="#ffffff").pack(side="left")
        tk.Button(bar, text="✎ 修改", command=lambda x=g: self._open_group_editor(x.id),
                  bg=CARD2, fg=TEXT, font=FONT_S, relief="flat", padx=10, pady=4,
                  cursor="hand2", activebackground=LINE, activeforeground=TEXT).pack(side="left", padx=6)
        tk.Button(bar, text="🗑", command=lambda x=g: self._delete_group(x),
                  bg=CARD2, fg=MUTED, font=FONT_S, relief="flat", padx=8, pady=4,
                  cursor="hand2").pack(side="right")
        return card

    def _new_group_card_widget(self, parent):
        """虚线"新建分组"卡片（千川投放那种）。"""
        card = tk.Frame(parent, bg=BG, highlightbackground=MUTED, highlightthickness=1)
        inner = tk.Frame(card, bg=BG)
        inner.pack(fill="both", expand=True, padx=10, pady=14)
        tk.Label(inner, text="＋", bg=BG, fg=MUTED, font=("Microsoft YaHei UI", 22, "bold")).pack(pady=(6, 2))
        tk.Label(inner, text="新建分组", bg=BG, fg=TEXT, font=FONT_B).pack()
        tk.Label(inner, text="一个分组 = 一个操作号 + 要做的目标", bg=BG, fg=MUTED,
                 font=FONT_S).pack(pady=(2, 6))
        btn = tk.Button(inner, text="创建", command=self._create_empty_group,
                        bg=CARD2, fg=TEXT, font=FONT_S, relief="flat", padx=12, pady=3,
                        cursor="hand2", activebackground=LINE, activeforeground=TEXT)
        btn.pack()
        # 只让"卡片背景/文案"点击=新建空卡片；按钮用 command（避免一次点击弹两个窗）
        for w in (card, inner):
            try:
                w.bind("<Button-1>", lambda _e: self._create_empty_group())
            except Exception:  # noqa: BLE001
                pass
        return card

    def _delete_group(self, g) -> None:
        from tkinter import messagebox

        if not messagebox.askyesno("删除分组", "确定删除分组「%s」吗？（不会影响操作号/目标账号库）"
                                   % (g.name or g.id)):
            return
        try:
            ok, msg = self.groups.delete(g.id)
        except Exception as exc:  # noqa: BLE001
            ok, msg = False, str(exc)
        self._flash(("✔ " if ok else "✘ ") + str(msg), "ok" if ok else "err")
        if ok:
            self._render_group_page()

    # ==================== ★ v1.0.38：账号库页 ====================
    def _build_library_page(self) -> None:
        try:
            self._build_library_page_inner()
        except Exception as exc:  # noqa: BLE001
            try:
                self.log.debug("账号库页未建立（忽略）：%s", exc)
            except Exception:  # noqa: BLE001
                pass

    def _build_library_page_inner(self) -> None:
        """账号库页：顶部两个按钮切换「操作账号 / 目标账号」，每页行样式与控制台一致。"""
        if not hasattr(self, "lib_frame"):
            self.lib_frame = tk.Frame(self.root, bg=BG)
        head = tk.Frame(self.lib_frame, bg=BG)
        head.pack(fill="x", pady=(6, 6))
        tk.Label(head, text="账号库", bg=BG, fg=TEXT, font=FONT_T).pack(side="left")
        tk.Label(head, text="账号管理和控制台里完全一样（头像、⋯菜单都在）",
                 bg=BG, fg=MUTED, font=FONT_S).pack(side="left", padx=(12, 0))
        tabs = tk.Frame(self.lib_frame, bg=BG)
        tabs.pack(fill="x", pady=(0, 8))
        self.lib_tab = getattr(self, "lib_tab", "acc")
        self.lib_tab_btns = {}

        def _pick(which: str) -> None:
            self.lib_tab = which
            for k, b in self.lib_tab_btns.items():
                try:
                    b.configure(bg=(CARD2 if k == which else CARD),
                                fg=(TEXT if k == which else MUTED))
                except Exception:  # noqa: BLE001
                    pass
            self._render_library_page()

        for which, label in (("acc", "操作账号"), ("tgt", "目标账号")):
            b = tk.Button(tabs, text=label, command=lambda w=which: _pick(w),
                          bg=CARD2, fg=TEXT, font=FONT_B, relief="flat", padx=18, pady=5,
                          cursor="hand2", activebackground=LINE, activeforeground=TEXT)
            b.pack(side="left", padx=(0, 6))
            self.lib_tab_btns[which] = b
        # 添加按钮（跟随当前页）
        self.lib_add_btn = tk.Button(tabs, text="＋ 添加", command=self._lib_add_current,
                                     bg=ACCENT, fg="#ffffff", font=FONT_B, relief="flat",
                                     padx=14, pady=5, cursor="hand2")
        self.lib_add_btn.pack(side="right")
        wrap = tk.Frame(self.lib_frame, bg=CARD)
        wrap.pack(fill="both", expand=True)
        self.lib_rows_box = tk.Frame(wrap, bg=CARD)
        self.lib_rows_box.pack(fill="both", expand=True, padx=8, pady=8)
        self._render_library_page()

    def _lib_add_current(self) -> None:
        if getattr(self, "lib_tab", "acc") == "acc":
            self._login_new()
        else:
            self._add_target()

    def _render_library_page(self) -> None:
        box = getattr(self, "lib_rows_box", None)
        if box is None:
            return
        for w in box.winfo_children():
            w.destroy()
        which = getattr(self, "lib_tab", "acc")
        try:
            if getattr(self, "lib_add_btn", None) is not None:
                self.lib_add_btn.configure(
                    text=("＋ 添加操作账号" if which == "acc" else "＋ 添加目标账号"))
        except Exception:  # noqa: BLE001
            pass
        items = []
        if which == "acc":
            items = list(getattr(self, "accounts", []) or [])
        else:
            try:
                items = self.targets.list() if self.targets is not None else []
            except Exception:  # noqa: BLE001
                items = []
        if not items:
            hint = ("（还没有操作账号，点右上「＋ 添加操作账号」扫码登录）" if which == "acc"
                    else "（还没有目标账号，点右上「＋ 添加目标账号」）")
            tk.Label(box, text=hint, bg=CARD, fg=MUTED, font=FONT_S).pack(anchor="w", padx=8, pady=10)
            return
        # 复用控制台的行（头像 + 昵称 + 小字 + ⋯ 菜单）
        for i, it in enumerate(items, 1):
            try:
                self._acc_row(box, it, which, i)
            except Exception:  # noqa: BLE001
                row = tk.Frame(box, bg=CARD2)
                row.pack(fill="x", pady=2)
                tk.Label(row, text=str(getattr(it, "display_name", lambda: it)()),
                         bg=CARD2, fg=TEXT, font=FONT_B).pack(side="left", padx=8, pady=6)

    def _existing_group_accounts(self, exclude_group_id: str = "") -> set:
        """已经被其它分组占用的操作号（不能再分配给新分组）。"""
        used: set = set()
        try:
            for g in (self.groups.list() if getattr(self, "groups", None) is not None else []):
                if exclude_group_id and g.id == exclude_group_id:
                    continue
                if g.account_id:
                    used.add(g.account_id)
        except Exception:  # noqa: BLE001
            pass
        return used

    def _console_group_defaults(self) -> dict:
        """分组默认设置 = 控制台当前设置（用户要求：默认遵从控制台）。"""
        out = {"actions": ["like", "collect", "comment"], "max_videos": 5,
               "settings": {"recommend": False, "watch_full": False, "follow_console": True}}
        try:
            acts = []
            if getattr(self, "v_like", None) is not None and self.v_like.get():
                acts.append("like")
            if getattr(self, "v_collect", None) is not None and self.v_collect.get():
                acts.append("collect")
            if getattr(self, "v_comment", None) is not None and self.v_comment.get():
                acts.append("comment")
            if acts:
                out["actions"] = acts
            if getattr(self, "v_count", None) is not None:
                out["max_videos"] = max(1, int(str(self.v_count.get() or "5").strip() or 5))
            out["settings"]["recommend"] = bool(getattr(self, "v_recommend", None)
                                                and self.v_recommend.get())
            out["settings"]["watch_full"] = bool(getattr(self, "v_watch_full", None)
                                                 and self.v_watch_full.get())
        except Exception:  # noqa: BLE001
            pass
        return out

    def _create_empty_group(self) -> None:
        """新建分组 = 先建一张空卡片；点卡片上的「✎ 修改」才填信息。"""
        from douyin_auto.groups_store import Group

        if getattr(self, "groups", None) is None:
            self._flash("✘ 分组存储不可用", "err")
            return
        try:
            groups = self.groups.list()
        except Exception:  # noqa: BLE001
            groups = []
        defaults = self._console_group_defaults()
        g = Group(id="", name="新分组 %d" % (len(groups) + 1), account_id="", target_ids=[],
                  actions=list(defaults["actions"]), max_videos=int(defaults["max_videos"]),
                  settings=dict(defaults["settings"]))
        ok, msg = self.groups.add(g)
        self._flash(("✔ " if ok else "✘ ") + str(msg) + "，点卡片上的「✎ 修改」填信息",
                    "ok" if ok else "err")
        if ok:
            self._render_group_page()


    def _build_gap_ui(self, parent) -> None:
        """间隔单位那一行：秒/分钟 + 三档快捷（1~2 / 2~5 / 5~10 分钟）+ 自定义两个输入框。

        改完立刻写进 config.yaml 的 actions.gap_unit / gap_min / gap_max
        （秒模式下同时写 lobby_idle_min/max，老版本也认）。
        """
        box = tk.Frame(parent, bg=BG)
        box.pack(fill="x", pady=(8, 0))
        # ★ v1.4.9：这两行控件也多（秒/分钟 + 三档快捷 / 自定义 + 应用 + 定时），
        #   窄窗口会被硬截断 → 各行套一个可横向滚动的容器兜底。
        row1_outer, row1 = self._hscroll_row(box, pady=(0, 0), bg=BG)
        self.row_gap_unit = row1_outer
        tk.Label(row1, text="间隔单位", bg=BG, fg=MUTED, font=FONT_S).pack(side="left")

        unit = "minute" if str(getattr(self.cfg.actions, "gap_unit", "second")).lower() == "minute" else "second"
        self.v_gap_unit = tk.StringVar(value=unit)
        for text, value in (("秒", "second"), ("分钟", "minute")):
            tk.Radiobutton(
                row1, text=text, value=value, variable=self.v_gap_unit, command=self._pick_gap_unit,
                bg=BG, fg=TEXT, font=FONT_S, selectcolor=CARD2, activebackground=BG, activeforeground=TEXT,
                relief="flat", highlightthickness=0, cursor="hand2",
            ).pack(side="left", padx=(6, 6))

        tk.Label(row1, text="快捷", bg=BG, fg=MUTED, font=FONT_S).pack(side="left", padx=(10, 0))
        _quick_btns = []
        for text, lo, hi in (("1~2 分钟", 1, 2), ("2~5 分钟", 2, 5), ("5~10 分钟", 5, 10)):
            _qb = tk.Button(
                row1, text=text, command=lambda a=lo, b=hi: self._quick_gap(a, b), bg=CARD2, fg=TEXT,
                font=FONT_S, relief="flat", activebackground=LINE, activeforeground=TEXT,
                padx=10, pady=3, cursor="hand2",
            )
            _qb.pack(side="left", padx=(4, 0))
            _quick_btns.append(_qb)
        self._key_widgets.update({"row_gap_unit": row1_outer, "quick_gap_btns": _quick_btns})

        row2_outer, row2 = self._hscroll_row(box, pady=(6, 0), bg=BG)
        self.row_gap_custom = row2_outer
        tk.Label(row2, text="自定义", bg=BG, fg=MUTED, font=FONT_S).pack(side="left")
        _, lo, hi = self.cfg.actions.gap_range()
        self.v_gap_lo = tk.StringVar(value=f"{lo:g}")
        self.v_gap_hi = tk.StringVar(value=f"{hi:g}")
        tk.Entry(row2, textvariable=self.v_gap_lo, bg=CARD2, fg=TEXT, relief="flat", insertbackground=TEXT,
                 font=FONT, width=6).pack(side="left", padx=(6, 2), ipady=3)
        tk.Label(row2, text="~", bg=BG, fg=MUTED, font=FONT_S).pack(side="left")
        tk.Entry(row2, textvariable=self.v_gap_hi, bg=CARD2, fg=TEXT, relief="flat", insertbackground=TEXT,
                 font=FONT, width=6).pack(side="left", padx=(2, 6), ipady=3)
        tk.Button(row2, text="✔ 应用", command=self._apply_gap_entries, bg=ACCENT, fg="#ffffff", font=FONT_S,
                  relief="flat", activebackground=ACCENT, activeforeground="#ffffff", padx=12, pady=3,
                  cursor="hand2").pack(side="left")
        tk.Button(row2, text="⏰ 定时", command=self._open_schedule, bg=CARD2, fg=TEXT, font=FONT_S,
                  relief="flat", padx=12, pady=3, cursor="hand2").pack(side="left", padx=(8, 0))
        self._key_widgets["row_gap_custom"] = row2_outer
        self.gap_hint = tk.Label(box, text="", bg=BG, fg=MUTED, font=FONT_S, anchor="w", justify="left",
                                 wraplength=820)
        self.gap_hint.pack(fill="x", pady=(4, 0))
        self._sync_gap_hint()

    def _sync_gap_hint(self) -> None:
        """把当前生效的间隔用人话显示出来。"""
        try:
            unit, lo, hi = self.cfg.actions.gap_range()
            where = "每条作品做完后 / 回大厅闲逛"
            human = f"{lo:g}~{hi:g} 分钟（约 {lo * 60:.0f}~{hi * 60:.0f} 秒）" if unit == "minute" else f"{lo:g}~{hi:g} 秒"
            self.gap_hint.configure(text=f"当前：{where}随机等 {human}；点「停止运行」随时立刻中断（长等待也是秒级响应）")
        except Exception:  # noqa: BLE001
            pass

    def _write_gap(self, unit: str, lo: float, hi: float) -> None:
        """把间隔写进 config.yaml（秒模式同时写老字段，老版本也认）。"""
        try:
            changes = {
                "actions.gap_unit": unit,
                "actions.gap_min": float(lo),
                "actions.gap_max": float(hi),
            }
            if unit == "second":
                changes["actions.lobby_idle_min"] = float(lo)
                changes["actions.lobby_idle_max"] = float(hi)
            applied, failed = self.cfg.write_values(changes)
            self.cfg = Config.load(self.cfg.source_path)
            self.manager.cfg = self.cfg
            self.v_gap_lo.set(f"{float(lo):g}")
            self.v_gap_hi.set(f"{float(hi):g}")
            self.v_gap_unit.set(unit)
            self._sync_gap_hint()
            if failed:
                self._flash("✘ 间隔没写进去：" + "；".join(failed), "err")
            else:
                human = (
                    f"{lo:g}~{hi:g} 分钟" if unit == "minute" else f"{lo:g}~{hi:g} 秒"
                )
                self._flash(f"✔ 间隔已保存：{'每条作品后/回大厅' }随机等 {human}", "ok")
                for line in applied:
                    self.log.debug("间隔设置：%s", line)
        except Exception as exc:  # noqa: BLE001
            self._flash("✘ 保存间隔失败：" + str(exc), "err")

    def _pick_gap_unit(self) -> None:
        """切秒/分钟：单位变了，把时长按经验值重置一下（秒→8~20 秒，分钟→2~5 分钟）。"""
        unit = str(self.v_gap_unit.get() or "second")
        if unit == "minute":
            lo, hi = 2.0, 5.0
        else:
            lo, hi = 8.0, 20.0
        self._write_gap(unit, lo, hi)

    # ============================================================
    #  ★ v1.5.2：分动作「前置观看时长」（点赞 / 收藏 / 评论各自一段）
    # ============================================================
    def _build_pre_wait_ui(self, parent) -> None:
        """「观看时长」小面板：三行输入（点赞前 / 收藏前 / 评论前）+ 共用秒/分钟。

        用户要求：点击视频后观看 8-20 秒随机再点赞，点赞后再观看 8-20 秒再收藏，
        收藏后再观看 8-20 秒再评论；这个时长要能在控制台设置，**分秒和分钟两类**。
        改完立刻写进 config.yaml 的 actions.pre_like_min/max、pre_collect_min/max、
        pre_comment_min/max 和 actions.pre_wait_unit（三行共用）。
        """
        box = tk.Frame(parent, bg=BG)
        box.pack(fill="x", pady=(8, 0))

        row1_outer, row1 = self._hscroll_row(box, pady=(0, 0), bg=BG)
        self.row_pre_unit = row1_outer
        tk.Label(row1, text="观看时长", bg=BG, fg=TEXT, font=FONT_S).pack(side="left")
        tk.Label(row1, text="（点进作品后先看多久再做动作）", bg=BG, fg=MUTED, font=FONT_S).pack(
            side="left", padx=(4, 10)
        )
        unit = self.cfg.actions.pre_wait_unit_name()
        self.v_pre_unit = tk.StringVar(value=unit)
        for text, value in (("秒", "second"), ("分钟", "minute")):
            tk.Radiobutton(
                row1, text=text, value=value, variable=self.v_pre_unit, command=self._pick_pre_unit,
                bg=BG, fg=TEXT, font=FONT_S, selectcolor=CARD2, activebackground=BG, activeforeground=TEXT,
                relief="flat", highlightthickness=0, cursor="hand2",
            ).pack(side="left", padx=(0, 6))
        tk.Label(row1, text="（三行共用这个单位，分钟模式可以写 0.3）", bg=BG, fg=MUTED,
                 font=FONT_S).pack(side="left", padx=(4, 0))

        self.v_pre_entries: dict[str, tuple[tk.StringVar, tk.StringVar]] = {}
        rows = (
            ("like", "点赞前观看", "pre_like_min", "pre_like_max"),
            ("collect", "收藏前观看", "pre_collect_min", "pre_collect_max"),
            ("comment", "评论前观看", "pre_comment_min", "pre_comment_max"),
        )
        self._pre_rows: list = []
        for kind, label, fmin, fmax in rows:
            outer, row = self._hscroll_row(box, pady=(6, 0), bg=BG)
            self._pre_rows.append(outer)
            tk.Label(row, text=label, bg=BG, fg=MUTED, font=FONT_S, width=10, anchor="w").pack(side="left")
            lo = _fmt_num(getattr(self.cfg.actions, fmin, 8.0))
            hi = _fmt_num(getattr(self.cfg.actions, fmax, 20.0))
            v_lo = tk.StringVar(value=lo)
            v_hi = tk.StringVar(value=hi)
            self.v_pre_entries[kind] = (v_lo, v_hi)
            tk.Entry(row, textvariable=v_lo, bg=CARD2, fg=TEXT, relief="flat", insertbackground=TEXT,
                     font=FONT, width=6).pack(side="left", padx=(0, 2), ipady=3)
            tk.Label(row, text="~", bg=BG, fg=MUTED, font=FONT_S).pack(side="left")
            tk.Entry(row, textvariable=v_hi, bg=CARD2, fg=TEXT, relief="flat", insertbackground=TEXT,
                     font=FONT, width=6).pack(side="left", padx=(2, 8), ipady=3)
            if kind == "comment":
                tk.Button(row, text="✔ 应用", command=self._apply_pre_wait, bg=ACCENT, fg="#ffffff",
                          font=FONT_S, relief="flat", activebackground=ACCENT, activeforeground="#ffffff",
                          padx=12, pady=3, cursor="hand2").pack(side="left")
                tk.Label(row, text="（只对勾选的动作生效：没勾收藏就不等收藏那一段）", bg=BG, fg=MUTED,
                         font=FONT_S).pack(side="left", padx=(8, 0))

        self._key_widgets["row_pre_unit"] = row1_outer
        for i, outer in enumerate(self._pre_rows):
            self._key_widgets[f"row_pre_wait_{i}"] = outer
        self.pre_wait_hint = tk.Label(box, text="", bg=BG, fg=MUTED, font=FONT_S, anchor="w",
                                      justify="left", wraplength=820)
        self.pre_wait_hint.pack(fill="x", pady=(4, 0))
        self._sync_pre_wait_hint()

    def _sync_pre_wait_hint(self) -> None:
        """把当前生效的"前置观看时长"用人话显示出来。"""
        try:
            unit = self.cfg.actions.pre_wait_unit_name()
            word = "分钟" if unit == "minute" else "秒"
            parts = []
            for kind, label in (("like", "点赞前"), ("collect", "收藏前"), ("comment", "评论前")):
                lo, hi = self.cfg.actions.pre_wait_range(kind)
                on = bool(getattr(self.cfg.actions, kind, False))
                parts.append(f"{label} {lo:g}~{hi:g} {word}" + ("" if on else "（未勾选，不生效）"))
            self.pre_wait_hint.configure(
                text="当前：" + "｜".join(parts) + "；点「停止运行」随时立刻中断（这段也是秒级响应）"
            )
        except Exception:  # noqa: BLE001
            pass

    def _write_pre_wait(self, unit: str, ranges: dict) -> None:
        """把三行观看时长写进 config.yaml（单位三行共用）。"""
        try:
            changes = {
                "actions.pre_wait_unit": "minute" if unit == "minute" else "second",
                "actions.pre_wait_enabled": True,
            }
            fields = {
                "like": ("actions.pre_like_min", "actions.pre_like_max"),
                "collect": ("actions.pre_collect_min", "actions.pre_collect_max"),
                "comment": ("actions.pre_comment_min", "actions.pre_comment_max"),
            }
            for kind, (lo, hi) in (ranges or {}).items():
                fmin, fmax = fields[kind]
                changes[fmin] = float(lo)
                changes[fmax] = float(hi)
            applied, failed = self.cfg.write_values(changes)
            self.cfg = Config.load(self.cfg.source_path)
            self.manager.cfg = self.cfg
            unit2 = self.cfg.actions.pre_wait_unit_name()
            self.v_pre_unit.set(unit2)
            for kind, (v_lo, v_hi) in self.v_pre_entries.items():
                lo, hi = self.cfg.actions.pre_wait_range(kind)
                v_lo.set(_fmt_num(lo))
                v_hi.set(_fmt_num(hi))
            self._sync_pre_wait_hint()
            if failed:
                self._flash("✘ 观看时长没写进去：" + "；".join(failed), "err")
            else:
                word = "分钟" if unit2 == "minute" else "秒"
                human = "、".join(
                    f"{ {'like': '点赞', 'collect': '收藏', 'comment': '评论'}[k] }前 {float(a):g}~{float(b):g} {word}"
                    for k, (a, b) in (ranges or {}).items()
                )
                self._flash(f"✔ 观看时长已保存：{human}（做动作之前先看这么久）", "ok")
                for line in applied:
                    self.log.debug("观看时长设置：%s", line)
        except Exception as exc:  # noqa: BLE001
            self._flash("✘ 保存观看时长失败：" + str(exc), "err")

    def _pick_pre_unit(self) -> None:
        """切秒/分钟：按经验值把三行重置一下（秒→8~20 秒，分钟→0.3~1 分钟）。"""
        unit = str(self.v_pre_unit.get() or "second")
        if unit == "minute":
            lo, hi = 0.3, 1.0
        else:
            lo, hi = 8.0, 20.0
        self._write_pre_wait(unit, {k: (lo, hi) for k in ("like", "collect", "comment")})

    def _apply_pre_wait(self) -> None:
        """三行输入框 → config.yaml（>0；分钟模式允许 0.3 这种小数）。"""
        unit = "minute" if str(self.v_pre_unit.get() or "second") == "minute" else "second"
        ranges: dict[str, tuple[float, float]] = {}
        names = {"like": "点赞", "collect": "收藏", "comment": "评论"}
        for kind, (v_lo, v_hi) in self.v_pre_entries.items():
            try:
                lo = float(str(v_lo.get()).strip())
                hi = float(str(v_hi.get()).strip())
            except Exception:  # noqa: BLE001
                self._flash(f"✘ 「{names[kind]}前观看」要填数字（例如 8 和 20，分钟模式可填 0.3）", "err")
                return
            if lo <= 0 or hi <= 0:
                self._flash(f"✘ 「{names[kind]}前观看」要大于 0（填 0 会被当成默认 8~20）", "err")
                return
            if hi < lo:
                lo, hi = hi, lo
            cap = 600.0 if unit == "minute" else 7200.0
            if lo > cap or hi > cap:
                self._flash(
                    f"✘ 「{names[kind]}前观看」太大了（{'分钟最多 600' if unit == 'minute' else '秒最多 7200'}）", "err"
                )
                return
            ranges[kind] = (lo, hi)
        self._write_pre_wait(unit, ranges)

    def _quick_gap(self, lo: float, hi: float) -> None:
        """三档快捷：都是分钟级（1~2 / 2~5 / 5~10 分钟）。"""
        self._write_gap("minute", float(lo), float(hi))
    # ============================================================
    #  ★ v1.5.3：搜索目标前的「推荐页预热浏览」
    # ============================================================
    def _build_prebrowse_ui(self, parent) -> None:
        """「搜索目标前先浏览推荐页」勾选框 + 一行区间输入（秒/分钟）。

        用户要求：对某个目标账号做点赞收藏评论时，**在搜索该目标抖音号的前一步**，
        先按这里设置的时间在抖音推荐页浏览（每 recommend_scroll_seconds，默认 30 秒，
        向下滑动一条视频），时间到了再去搜目标账号。**默认勾选**；取消勾选就直接搜索。

        只管 source=search（作品来源=「指定抖音号/主页链接」）的任务；
        养号监测 / 关注流 / 个人主页来源都不受影响。
        """
        box = tk.Frame(parent, bg=BG)
        box.pack(fill="x", pady=(8, 0))

        outer, row = self._hscroll_row(box, pady=(0, 0), bg=BG)
        self.row_prebrowse = outer
        self.v_prebrowse = tk.BooleanVar(value=bool(getattr(self.cfg.actions, "prebrowse_enabled", True)))
        self.chk_prebrowse = tk.Checkbutton(
            row, text="搜索目标前先浏览推荐页", variable=self.v_prebrowse, command=self._toggle_prebrowse,
            bg=BG, fg=TEXT, font=FONT_S, selectcolor=CARD2, activebackground=BG, activeforeground=TEXT,
            relief="flat", highlightthickness=0, cursor="hand2",
        )
        self.chk_prebrowse.pack(side="left")
        tk.Label(row, text="（搜索该目标抖音号的前一步，先去推荐页浏览）", bg=BG, fg=MUTED, font=FONT_S).pack(
            side="left", padx=(4, 10)
        )

        lo, hi = self.cfg.actions.prebrowse_range() if hasattr(self.cfg.actions, "prebrowse_range") else (8.0, 20.0)
        self.v_prebrowse_lo = tk.StringVar(value=_fmt_num(lo))
        self.v_prebrowse_hi = tk.StringVar(value=_fmt_num(hi))
        tk.Entry(row, textvariable=self.v_prebrowse_lo, bg=CARD2, fg=TEXT, relief="flat", insertbackground=TEXT,
                 font=FONT, width=6).pack(side="left", padx=(0, 2), ipady=3)
        tk.Label(row, text="~", bg=BG, fg=MUTED, font=FONT_S).pack(side="left")
        tk.Entry(row, textvariable=self.v_prebrowse_hi, bg=CARD2, fg=TEXT, relief="flat", insertbackground=TEXT,
                 font=FONT, width=6).pack(side="left", padx=(2, 8), ipady=3)

        unit = self.cfg.actions.prebrowse_unit_name() if hasattr(self.cfg.actions, "prebrowse_unit_name") else "second"
        self.v_prebrowse_unit = tk.StringVar(value=unit)
        for text, value in (("秒", "second"), ("分钟", "minute")):
            tk.Radiobutton(
                row, text=text, value=value, variable=self.v_prebrowse_unit, command=self._pick_prebrowse_unit,
                bg=BG, fg=TEXT, font=FONT_S, selectcolor=CARD2, activebackground=BG, activeforeground=TEXT,
                relief="flat", highlightthickness=0, cursor="hand2",
            ).pack(side="left", padx=(0, 6))
        tk.Button(row, text="✔ 应用", command=self._apply_prebrowse, bg=ACCENT, fg="#ffffff",
                  font=FONT_S, relief="flat", activebackground=ACCENT, activeforeground="#ffffff",
                  padx=12, pady=3, cursor="hand2").pack(side="left")
        tk.Label(row, text="（浏览期间每 30 秒滑动一条，不点赞不收藏不评论）", bg=BG, fg=MUTED,
                 font=FONT_S).pack(side="left", padx=(8, 0))
        self._key_widgets["row_prebrowse"] = outer

        self.prebrowse_hint = tk.Label(box, text="", bg=BG, fg=MUTED, font=FONT_S, anchor="w",
                                       justify="left", wraplength=980)
        self.prebrowse_hint.pack(fill="x", pady=(4, 0))
        self._sync_prebrowse_hint()

    # ============================================================
    #  ★ v1.5.9：「推荐功能」勾选框 —— 已移到「② 要做的动作」那一行
    # ============================================================
    #  用户要求（原话）：「把推荐功能放到控制台和点赞收藏和评论是一行，同时也不要分两种模式了，
    #  勾选了就跟原本的点赞收藏评论那里、在评论后设定的时间间隔里按一下快捷键 P 就行」。
    #
    #  · 勾选框本体在 _build_actions 区域的 row_actions 里（chk_recommend / v_recommend /
    #    row_recommend 三个名字都保持不变，方便老的检查脚本取用）；
    #  · 原来那个「推荐功能：新标签页打开目标主页 + 点作品卡片 + 操作后点推荐」的长说明行
    #    **整段删掉**，只在勾选框上挂一个 tooltip（见 _add_tooltip）；
    #  · 运行时逻辑只剩一条：勾了 → 评论做完、那段「评论后观看时长」结束时按一次 P（见 runner）。
    #    **不再有"两种模式"**，进作品的方式和不勾选时一模一样（普通单页流程）。

    # ============================================================
    #  ★ v1.0.9（本次）：「只盯新作品（最近 N 小时）」
    # ------------------------------------------------------------
    #  用户要求：勾选框文案改成「只盯新作品（最近 N 小时）」+ 旁边一个**小时输入框**
    #  （默认 2、允许小数如 0.5）；「运行 [0] 分钟（0=手动停）」保持不变。
    #    · 勾选 → actions.new_works_mode_enabled
    #    · 小时 → actions.new_works_max_age_hours（**0/负 = 回退旧的"今天"判定**）
    #    · 分钟 → actions.new_works_minutes（**0 = 不限时，直到手动停止**）
    # ============================================================
    def _toggle_new_works(self) -> None:
        """勾/取消「只盯新作品（最近 N 小时）」→ actions.new_works_mode_enabled。"""
        want = bool(self.v_new_works.get())
        try:
            applied, failed = self.cfg.write_values({"actions.new_works_mode_enabled": want})
            self.cfg = Config.load(self.cfg.source_path)
            self.manager.cfg = self.cfg
            self.v_new_works.set(bool(getattr(self.cfg.actions, "new_works_on", lambda: False)()))
            if failed:
                self._flash("✘ 没写进去：" + "；".join(failed), "err")
            elif want:
                self._save_new_works_hours(quiet=True)
                self._save_new_works_minutes(quiet=True)
                _hrs = _parse_new_works_hours(self.v_new_hours.get())
                self._flash(
                    "✔ 已开启「只盯新作品」：只看**最近 %s 小时**发的作品（推荐+点赞+收藏+评论），"
                    "太旧就跳过（最多看 3 条）；做过的不会重复做"
                    % (_fmt_new_works_hours(_hrs) if _hrs > 0 else "0（= 旧的今天判定）")
                    + ("；运行 %s 分钟后自动停" % self.v_new_minutes.get().strip()
                       if _parse_new_works_minutes(self.v_new_minutes.get()) > 0 else "；不限时，点「⏹ 停止运行」才停"),
                    "ok",
                )
            else:
                self._flash("✔ 已关闭「只盯新作品」：回到原来的流程（和 v1.0.5 一样）", "ok")
            self.log.info("只盯新作品：%s（%s）", "已开启" if want else "已关闭", applied)
        except Exception as exc:  # noqa: BLE001
            self._flash("✘ 保存失败：" + str(exc), "err")

    def _save_new_works_hours(self, quiet: bool = False) -> float:
        """★ v1.0.9：把「最近 [N] 小时」写进 config.yaml（actions.new_works_max_age_hours）。

        0 / 负数 = **回退旧的"今天"判定**（不是"不限时"）；留空/写坏 = 默认 2。
        """
        hrs = _parse_new_works_hours(self.v_new_hours.get())
        try:
            applied, failed = self.cfg.write_values({"actions.new_works_max_age_hours": hrs})
            self.cfg = Config.load(self.cfg.source_path)
            self.manager.cfg = self.cfg
            got = float(getattr(self.cfg.actions, "new_works_max_age_hours_value", lambda: 2.0)())
            self.v_new_hours.set(_fmt_new_works_hours(got))
            if failed and not quiet:
                self._flash("✘ 小时数没写进去：" + "；".join(failed), "err")
            elif not quiet:
                self._flash(
                    ("✔ 已设为「只看最近 %s 小时内发的作品」" % _fmt_new_works_hours(got)) if got > 0
                    else "✔ 小时数 = 0 → **回退旧的「今天」判定**（想看小时判定就填一个正数，默认 2）",
                    "ok",
                )
            self.log.info("新作品模式小时阈值 = %s（%s）", got, applied)
            return got
        except Exception as exc:  # noqa: BLE001
            if not quiet:
                self._flash("✘ 保存失败：" + str(exc), "err")
            return hrs

    def _save_new_works_minutes(self, quiet: bool = False) -> float:
        """把「运行 [X] 分钟」写进 config.yaml（actions.new_works_minutes；0/空 = 不限时）。"""
        mins = _parse_new_works_minutes(self.v_new_minutes.get())
        try:
            applied, failed = self.cfg.write_values({"actions.new_works_minutes": mins})
            self.cfg = Config.load(self.cfg.source_path)
            self.manager.cfg = self.cfg
            got = float(getattr(self.cfg.actions, "new_works_minutes_value", lambda: 0.0)())
            self.v_new_minutes.set(_fmt_new_works_minutes(got))
            if failed and not quiet:
                self._flash("✘ 分钟数没写进去：" + "；".join(failed), "err")
            elif not quiet:
                self._flash(
                    ("✔ 已设为运行 %.4g 分钟后自动停" % got) if got > 0
                    else "✔ 已设为**不限时**（一直循环，直到点「⏹ 停止运行」）",
                    "ok",
                )
            self.log.info("新作品模式运行分钟数 = %s（%s）", got, applied)
            return got
        except Exception as exc:  # noqa: BLE001
            if not quiet:
                self._flash("✘ 保存失败：" + str(exc), "err")
            return mins

    def _save_new_browse_minutes(self, quiet: bool = False) -> float:
        """★ v1.0.14：把「推荐页浏览 [X] 分钟」写进 config.yaml。

        写 `actions.new_works_browse_unit/minute`（下限=上限=用户填的数）——
        作品之间回推荐页浏览、以及一轮结束回推荐页浏览，都用这个时长（每 30 秒滑一个）。
        """
        mins = _parse_new_browse_minutes(self.v_new_browse.get() if hasattr(self, "v_new_browse") else "")
        try:
            applied, failed = self.cfg.write_values({
                "actions.new_works_browse_unit": "minute",
                "actions.new_works_browse_min": mins,
                "actions.new_works_browse_max": mins,
            })
            self.cfg = Config.load(self.cfg.source_path)
            self.manager.cfg = self.cfg
            got = _fmt_new_browse_minutes(self.cfg)
            try:
                self.v_new_browse.set(got)
            except Exception:  # noqa: BLE001
                pass
            if failed and not quiet:
                self._flash("✘ 推荐页浏览时长没写进去：" + "；".join(failed), "err")
            elif not quiet:
                self._flash(
                    f"✔ 已设为：作品之间 / 一轮结束都回推荐页浏览 {got} 分钟（每 30 秒滑一个，可中断）",
                    "ok",
                )
            self.log.info("推荐页浏览时长 = %s 分钟（%s）", got, applied)
            return float(got)
        except Exception as exc:  # noqa: BLE001
            if not quiet:
                self._flash("✘ 保存失败：" + str(exc), "err")
            return mins

    def _save_new_works_check_count(self, quiet: bool = False) -> int:
        """★ v1.0.19：把「一次检测 [N] 个作品」写进 config.yaml。

        写 `actions.new_works_check_count`（默认 1，夹在 1~10）；
        写坏 / 留空 / <=0 → 1；>10 → 10（日志里如实写回实际生效的数）。
        """
        raw = ""
        try:
            raw = str(self.v_new_check.get() if hasattr(self, "v_new_check") else "").strip()
        except Exception:  # noqa: BLE001
            raw = ""
        try:
            n = int(float(raw or 1))
        except (TypeError, ValueError):
            n = 1
        n = max(1, min(int(n), 10))
        try:
            applied, failed = self.cfg.write_values({"actions.new_works_check_count": n})
            self.cfg = Config.load(self.cfg.source_path)
            self.manager.cfg = self.cfg
            got = int(getattr(self.cfg.actions, "new_works_check_count_value", lambda: 1)())
            try:
                self.v_new_check.set(str(got))
            except Exception:  # noqa: BLE001
                pass
            if failed and not quiet:
                self._flash("✘ 检测条数没写进去：" + "；".join(failed), "err")
            elif not quiet:
                self._flash(
                    f"✔ 已设为：一轮检测 {got} 个作品（从**最新那条**开始；"
                    "已做过的也算一个，但不会重复做）",
                    "ok",
                )
            self.log.info("新作品模式一次检测条数 = %s（%s）", got, applied)
            return got
        except Exception as exc:  # noqa: BLE001
            if not quiet:
                self._flash("✘ 保存失败：" + str(exc), "err")
            return n

    def _toggle_recommend(self) -> None:
        """勾/取消「推荐功能」→ actions.recommend_click_enabled（默认 false）。

        唯一开关就是这个字段；recommend_new_tab / recommend_click_wait 已废弃、
        不再影响流程（读写它们也不会报错）。
        """
        want = bool(self.v_recommend.get())
        try:
            applied, failed = self.cfg.write_values({"actions.recommend_click_enabled": want})
            self.cfg = Config.load(self.cfg.source_path)
            self.manager.cfg = self.cfg
            self.v_recommend.set(bool(getattr(self.cfg.actions, "recommend_click_on", lambda: False)()))
            if failed:
                self._flash("✘ 没写进去：" + "；".join(failed), "err")
            elif want:
                self._flash(
                    "✔ 推荐功能已开启：评论做完、等那段观看时长结束时**按一次快捷键 P**，"
                    "之后就照常继续（和不勾选时进入作品的方式完全一样）",
                    "ok",
                )
            else:
                self._flash("✔ 推荐功能已关闭：一个键都不按，流程和以前完全一样", "ok")
            self.log.info("推荐功能：%s（%s）", "已开启" if want else "已关闭", applied)
        except Exception as exc:  # noqa: BLE001
            self._flash("✘ 保存失败：" + str(exc), "err")

    # ============================================================
    #  ★ v1.5.7（任务 21）：「验证码等待」输入框
    # ------------------------------------------------------------
    #  用户原话：「对于那个弹出验证码的处理，你不应该立马关闭这个页面，你应该在验证码页面
    #            停留两分钟，之后再关闭页面，要不然我无法输入验证码，请优化修改。」
    #  这一行就是"停留多少秒"：默认 120 秒；填 0 = 不等待（立刻关页面 + 中止该账号，等同旧行为）。
    # ============================================================
    def _build_captcha_ui(self, parent) -> None:
        """「验证码等待 [120] 秒（0=不等待）」输入框 + 一行说明。"""
        box = tk.Frame(parent, bg=BG)
        box.pack(fill="x", pady=(8, 0))

        outer, row = self._hscroll_row(box, pady=(0, 0), bg=BG)
        self.row_captcha = outer
        tk.Label(row, text="验证码等待", bg=BG, fg=TEXT, font=FONT_S).pack(side="left")

        self.v_captcha_wait = tk.StringVar(
            value=_fmt_num(getattr(self.cfg.actions, "captcha_wait_seconds", 120))
        )
        tk.Entry(row, textvariable=self.v_captcha_wait, bg=CARD2, fg=TEXT, relief="flat",
                 insertbackground=TEXT, font=FONT, width=6).pack(side="left", padx=(6, 2), ipady=3)
        tk.Label(row, text="秒（0=不等待）", bg=BG, fg=MUTED, font=FONT_S).pack(side="left", padx=(2, 8))
        tk.Button(row, text="✔ 应用", command=self._apply_captcha_wait, bg=ACCENT, fg="#ffffff",
                  font=FONT_S, relief="flat", activebackground=ACCENT, activeforeground="#ffffff",
                  padx=12, pady=3, cursor="hand2").pack(side="left")
        tk.Label(row, text="（弹出验证码时**不关页面**，停在这一页等你手动输入）", bg=BG, fg=MUTED,
                 font=FONT_S).pack(side="left", padx=(8, 0))
        self._key_widgets["row_captcha"] = outer

        # ★ v1.5.10（任务 22）：滑块验证码「强制弹窗」提醒的间隔/次数
        #   用户要求：只弹触发验证码的那个账号，每 20 秒一次、最多 3 次（0=不弹）
        outer2, row2 = self._hscroll_row(box, pady=(6, 0), bg=BG)
        self.row_captcha_popup = outer2
        tk.Label(row2, text="滑块验证提醒", bg=BG, fg=TEXT, font=FONT_S).pack(side="left")
        tk.Label(row2, text="每", bg=BG, fg=MUTED, font=FONT_S).pack(side="left", padx=(6, 2))
        self.v_captcha_popup_interval = tk.StringVar(
            value=_fmt_num(getattr(self.cfg.actions, "captcha_popup_interval", 20))
        )
        tk.Entry(row2, textvariable=self.v_captcha_popup_interval, bg=CARD2, fg=TEXT, relief="flat",
                 insertbackground=TEXT, font=FONT, width=5).pack(side="left", padx=(0, 2), ipady=3)
        tk.Label(row2, text="秒弹一次，最多", bg=BG, fg=MUTED, font=FONT_S).pack(side="left", padx=(2, 2))
        self.v_captcha_popup_max = tk.StringVar(
            value=str(int(getattr(self.cfg.actions, "captcha_popup_max", 3) or 0))
        )
        tk.Entry(row2, textvariable=self.v_captcha_popup_max, bg=CARD2, fg=TEXT, relief="flat",
                 insertbackground=TEXT, font=FONT, width=3).pack(side="left", padx=(0, 2), ipady=3)
        tk.Label(row2, text="次（0=不弹）", bg=BG, fg=MUTED, font=FONT_S).pack(side="left", padx=(2, 8))
        tk.Button(row2, text="✔ 应用", command=self._apply_captcha_popup, bg=ACCENT, fg="#ffffff",
                  font=FONT_S, relief="flat", activebackground=ACCENT, activeforeground="#ffffff",
                  padx=12, pady=3, cursor="hand2").pack(side="left")
        tk.Label(row2, text="（只弹**触发滑块验证**的那个账号的浏览器窗口；验证一过就停）", bg=BG, fg=MUTED,
                 font=FONT_S).pack(side="left", padx=(8, 0))
        self._key_widgets["row_captcha_popup"] = outer2

        self.captcha_hint_label = tk.Label(box, text="", bg=BG, fg=MUTED, font=FONT_S, anchor="w",
                                          justify="left", wraplength=980)
        self.captcha_hint_label.pack(fill="x", pady=(4, 0))
        self._sync_captcha_hint()

    def _sync_captcha_hint(self) -> None:
        """把"验证码等待"当前设置用人话显示出来。"""
        try:
            secs = float(getattr(self.cfg.actions, "captcha_wait_seconds", 120) or 0)
            if secs <= 0:
                state = "已关闭（0 秒）：检测到验证码会立刻关页面并中止该账号（等同旧行为）"
            else:
                state = (
                    f"已开启：检测到验证码**不关页面**，停在这一页等你手动输入，"
                    f"最多等 {secs:g} 秒（每 0.5 秒看一次验证码消失没有）"
                )
            self.captcha_hint_label.configure(
                text=(
                    f"验证码等待：{state}　｜　"
                    "你过完验证会自动清除该账号的「⚠ 需要验证码」标记并继续任务；"
                    "满秒数还没过 → 关闭这个验证码页面 + 中止该账号（其它账号继续）；"
                    "等待期间程序不做任何点击/滑动；点「⏹ 停止运行」随时 ≤1 秒中断"
                    f"　｜　★ 滑块验证提醒：{self._captcha_popup_state_text()}"
                )
            )
        except Exception:  # noqa: BLE001
            pass

    def _captcha_popup_state_text(self) -> str:
        """★ v1.5.10：「滑块验证提醒」当前设置用人话说一句（给提示条用）。"""
        try:
            every = float(getattr(self.cfg.actions, "captcha_popup_interval", 20) or 0)
            times = int(getattr(self.cfg.actions, "captcha_popup_max", 3) or 0)
        except Exception:  # noqa: BLE001
            return "（读不到设置）"
        if times <= 0:
            return "已关闭（最多 0 次）：命中滑块验证码时只弹控制台提示条，不弹提醒窗口"
        return (
            f"只对**触发滑块验证码**的那个账号弹提醒窗口：立刻弹 1 次 → 之后每 {every:g} 秒 1 次，"
            f"最多 {times} 次就停；期间你过完验证会**立刻停止**；其它账号不受影响"
        )

    def _apply_captcha_popup(self) -> None:
        """输入框 → config.yaml 的 actions.captcha_popup_interval / captcha_popup_max（0=不弹）。"""
        try:
            every = float(str(self.v_captcha_popup_interval.get()).strip())
            times = int(float(str(self.v_captcha_popup_max.get()).strip()))
        except Exception:  # noqa: BLE001
            self._flash("✘ 滑块验证提醒：间隔要填数字（秒）、次数要填整数（0=不弹）", "err")
            return
        if every < 1:
            every = 1.0
        if every > 600:
            every = 600.0
        if times < 0:
            times = 0
        if times > 20:
            times = 20
        try:
            applied, failed = self.cfg.write_values({
                "actions.captcha_popup_interval": every,
                "actions.captcha_popup_max": times,
            })
            self.cfg = Config.load(self.cfg.source_path)
            self.manager.cfg = self.cfg
            self.v_captcha_popup_interval.set(_fmt_num(getattr(self.cfg.actions, "captcha_popup_interval", 20)))
            self.v_captcha_popup_max.set(str(int(getattr(self.cfg.actions, "captcha_popup_max", 3) or 0)))
            self._sync_captcha_hint()
            if failed:
                self._flash("✘ 没写进去：" + "；".join(failed), "err")
            elif times <= 0:
                self._flash("✔ 滑块验证提醒已关闭（0 次）：命中滑块验证码时只弹控制台提示条", "ok")
            else:
                self._flash(
                    f"✔ 命中滑块验证码时：只对那个账号弹提醒，每 {every:g} 秒一次、最多 {times} 次"
                    "（你过完验证会立刻停止）",
                    "ok",
                )
                for line in applied:
                    self.log.info("滑块验证提醒：%s", line)
        except Exception as exc:  # noqa: BLE001
            self._flash("✘ 保存失败：" + str(exc), "err")

    def _apply_captcha_wait(self) -> None:
        """输入框 → config.yaml 的 actions.captcha_wait_seconds（0 = 不等待）。"""
        raw = str(self.v_captcha_wait.get()).strip()
        try:
            secs = float(raw)
        except Exception:  # noqa: BLE001
            self._flash("✘ 验证码等待要填数字（秒），例如 120；填 0 = 不等待", "err")
            return
        if secs < 0:
            self._flash("✘ 验证码等待不能是负数（0 = 不等待）", "err")
            return
        if secs > 1800:
            secs = 1800
        try:
            applied, failed = self.cfg.write_values({"actions.captcha_wait_seconds": secs})
            self.cfg = Config.load(self.cfg.source_path)
            self.manager.cfg = self.cfg
            self.v_captcha_wait.set(_fmt_num(getattr(self.cfg.actions, "captcha_wait_seconds", 120)))
            self._sync_captcha_hint()
            if failed:
                self._flash("✘ 没写进去：" + "；".join(failed), "err")
            elif secs <= 0:
                self._flash("✔ 验证码等待已设为 0：检测到验证码会立刻关页面并中止该账号（下次任务生效）", "ok")
            else:
                self._flash(
                    f"✔ 检测到验证码时会停在这一页等你输入，最多等 {secs:g} 秒"
                    "（你过了自动清标记并继续任务）",
                    "ok",
                )
                for line in applied:
                    self.log.info("验证码等待：%s", line)
        except Exception as exc:  # noqa: BLE001
            self._flash("✘ 保存失败：" + str(exc), "err")

    # ============================================================
    #  ★ v1.5.10（任务 22）：滑块验证码「强制弹窗」提醒
    #  用户原话：「对于**滑块验证码**问题的**强制弹窗**，**只弹触发验证码的浏览器**，
    #             **每 20 秒弹一次**，**弹三次就停止弹窗**，**不用牵连到其他窗口的弹窗**，
    #             只对触发滑动验证码的浏览器窗口进行弹窗就行。」
    #  这里只负责"画窗口"（节奏/次数/停止条件全在 douyin_auto/captcha_popup.py）：
    #    · 非模态 Toplevel + 置顶；**绝不 grab_set / 不强抢键盘焦点**
    #      （你可能正在浏览器里拖滑块，抢焦点会打断你）；
    #    · 窗口放在**屏幕右下角**，不挡浏览器中间的验证码；
    #    · **一个账号同时只有一个窗口**：同一账号再来提醒时**更新已有窗口**的文案/计数，
    #      不新开（选这个方案 = 不会越弹越多）；
    #    · 工厂可能在**工作线程/计时线程**里被调用 → 一律 root.after(0, …) 回主线程；
    #    · 「我知道了」只关这次窗口（20 秒后照旧再弹，直到满次数或验证通过）；
    #      「不再提醒」= 提前结束这个账号的后续弹窗（need_captcha 标记照旧保留）。
    # ============================================================
    def _captcha_popup_factory(self, req):
        """CaptchaPopupScheduler 的弹窗工厂（可能在自动化线程/计时线程里被调用）。

        ★ 只做一件事：把请求塞进线程安全队列，**立刻返回**（1 毫秒级），
          绝不在这里碰 Tk —— 从别的线程调 root.after() 会阻塞到主线程空闲为止
          （实测能卡住自动化线程 1 秒），那就违反"不得阻塞自动化线程"了。
        """
        try:
            self._captcha_popup_queue.put(("show", req))
        except Exception:  # noqa: BLE001
            return None
        return str(getattr(req, "account_id", "") or "")

    def _captcha_popup_close_hook(self, account_id) -> None:
        """调度器结束提醒时（验证已通过 / 不再提醒 / 任务结束）→ 让主线程关掉它的窗口。"""
        try:
            self._captcha_popup_queue.put(("close", str(account_id or "")))
        except Exception:  # noqa: BLE001
            pass

    def _drain_captcha_popups(self) -> None:
        """Tk 主线程：把队列里的提醒请求画出来（每 120 毫秒一次，很轻）。"""
        try:
            while True:
                try:
                    kind, payload = self._captcha_popup_queue.get_nowait()
                except queue.Empty:
                    break
                if kind == "show":
                    self._show_captcha_popup(payload)
                else:
                    self._destroy_captcha_win(payload)
        except Exception as exc:  # noqa: BLE001
            try:
                self.log.debug("处理滑块验证提醒队列出错（忽略）：%s", exc)
            except Exception:  # noqa: BLE001
                pass
        try:
            self._captcha_job = self.root.after(120, self._drain_captcha_popups)
        except Exception:  # noqa: BLE001
            self._captcha_job = None

    def _show_captcha_popup(self, req) -> None:
        """在 Tk 主线程里弹/更新提醒窗口（非模态、置顶、不阻塞、不抢焦点）。"""
        try:
            aid = str(getattr(req, "account_id", "") or "")
            if not aid:
                return
            title = req.title()
            body = req.body()
            counter = f"提醒 {req.index}/{req.total} 次（每 {req.interval:g} 秒一次）"
            info = self._captcha_wins.get(aid) or {}
            win = info.get("win")
            if win is not None:
                try:
                    if not bool(win.winfo_exists()):
                        win = None
                except Exception:  # noqa: BLE001
                    win = None
            if win is None:
                win = tk.Toplevel(self.root)
                win.title(title)
                win.configure(bg=CARD)
                win.resizable(False, False)
                try:
                    win.attributes("-topmost", True)
                except Exception:  # noqa: BLE001
                    pass
                head = tk.Label(win, text=title, bg=CARD, fg=WARN, font=FONT_B, anchor="w", justify="left")
                head.pack(fill="x", padx=14, pady=(12, 4))
                body_lbl = tk.Label(win, text=body, bg=CARD, fg=TEXT, font=FONT_S, anchor="w",
                                    justify="left", wraplength=430)
                body_lbl.pack(fill="x", padx=14)
                cnt = tk.Label(win, text=counter, bg=CARD, fg=MUTED, font=FONT_S, anchor="w",
                               justify="left", wraplength=430)
                cnt.pack(fill="x", padx=14, pady=(6, 0))
                row = tk.Frame(win, bg=CARD)
                row.pack(fill="x", padx=14, pady=(10, 12))
                tk.Button(row, text="我知道了", command=lambda a=aid: self._captcha_popup_dismiss(a),
                          bg=ACCENT, fg="#ffffff", font=FONT_S, relief="flat", padx=14, pady=4,
                          cursor="hand2").pack(side="left")
                tk.Button(row, text="不再提醒", command=lambda a=aid: self._captcha_popup_mute(a),
                          bg=CARD2, fg=TEXT, font=FONT_S, relief="flat", padx=14, pady=4,
                          cursor="hand2").pack(side="left", padx=(8, 0))
                tk.Label(row, text="（只提醒触发验证的那个账号）", bg=CARD, fg=MUTED,
                         font=FONT_S).pack(side="left", padx=(10, 0))
                win.protocol("WM_DELETE_WINDOW", lambda a=aid: self._captcha_popup_dismiss(a))
                self._captcha_wins[aid] = {"win": win, "head": head, "body": body_lbl, "cnt": cnt}
            else:
                win.title(title)
                for key, text in (("head", title), ("body", body), ("cnt", counter)):
                    widget = info.get(key)
                    if widget is not None:
                        try:
                            widget.configure(text=text)
                        except Exception:  # noqa: BLE001
                            pass
            # 每次提醒都：挪到屏幕右下角（不挡验证码）+ 拉到最前（不抢键盘焦点）
            try:
                win.update_idletasks()
                sw, sh = win.winfo_screenwidth(), win.winfo_screenheight()
                ww = max(win.winfo_reqwidth(), 400)
                hh = max(win.winfo_reqheight(), 130)
                win.geometry(f"{ww}x{hh}+{max(0, sw - ww - 24)}+{max(0, sh - hh - 72)}")
            except Exception:  # noqa: BLE001
                pass
            try:
                win.deiconify()
                win.attributes("-topmost", True)
                win.lift()
            except Exception:  # noqa: BLE001
                pass
            try:
                self.log.info(
                    "滑块验证提醒窗口（第 %s/%s 次）：账号「%s」→ 请到那个浏览器窗口完成验证",
                    req.index, req.total, req.account_name,
                )
            except Exception:  # noqa: BLE001
                pass
        except Exception as exc:  # noqa: BLE001
            try:
                self.log.debug("弹滑块验证提醒窗口失败（忽略）：%s", exc)
            except Exception:  # noqa: BLE001
                pass

    def _destroy_captcha_win(self, account_id) -> None:
        """关掉某个账号的提醒窗口（没有就算了）。**不碰** need_captcha 标记。"""
        info = self._captcha_wins.pop(str(account_id or ""), None)
        win = (info or {}).get("win")
        if win is not None:
            try:
                win.destroy()
            except Exception:  # noqa: BLE001
                pass

    def _captcha_popup_dismiss(self, account_id) -> None:
        """「我知道了」：只关掉这次窗口 —— 下一次提醒（默认 20 秒后）照旧会弹。"""
        self._destroy_captcha_win(account_id)
        try:
            self.manager.captcha_popup.dismiss(account_id)
        except Exception:  # noqa: BLE001
            pass

    def _captcha_popup_mute(self, account_id) -> None:
        """「不再提醒」：提前结束这个账号的后续弹窗（「需要验证码」标记照旧保留）。"""
        self._destroy_captcha_win(account_id)
        try:
            self.manager.captcha_popup.mute(account_id, self.log)
        except Exception:  # noqa: BLE001
            pass
        self._flash("✔ 这个账号的滑块验证提醒已停止（「⚠ 需要验证码」标记还在，你过完验证会自动清除）", "ok")

    def _sync_prebrowse_hint(self) -> None:
        """把当前生效的"预热浏览"用人话显示出来。"""
        try:
            on = bool(getattr(self.cfg.actions, "prebrowse_enabled", True))
            unit = self.cfg.actions.prebrowse_unit_name()
            word = "分钟" if unit == "minute" else "秒"
            lo, hi = self.cfg.actions.prebrowse_range()
            every = self.cfg.actions.recommend_scroll_every()
            state = f"已开启：{lo:g}~{hi:g} {word}（每 {every:.0f} 秒滑动一条）" if on else "已关闭：跳过预热、直接搜索目标"
            self.prebrowse_hint.configure(
                text=f"搜索前预热浏览：{state}　｜　只对「作品来源=指定抖音号/主页链接」的任务生效；"
                     "养号监测/关注流/主页来源不受影响；点「停止运行」随时秒停"
            )
        except Exception:  # noqa: BLE001
            pass

    def _toggle_prebrowse(self) -> None:
        """勾/取消「搜索目标前先浏览推荐页」→ actions.prebrowse_enabled。"""
        want = bool(self.v_prebrowse.get())
        try:
            applied, failed = self.cfg.write_values({"actions.prebrowse_enabled": want})
            self.cfg = Config.load(self.cfg.source_path)
            self.manager.cfg = self.cfg
            self.v_prebrowse.set(bool(getattr(self.cfg.actions, "prebrowse_enabled", True)))
            self._sync_prebrowse_hint()
            if failed:
                self._flash("✘ 没写进去：" + "；".join(failed), "err")
            else:
                self._flash(
                    "✔ 搜索目标前会先浏览推荐页（时间到再去搜目标账号）"
                    if want else "✔ 已关闭：搜索目标前不再预热，直接去搜索",
                    "ok",
                )
                for line in applied:
                    self.log.info("搜索前预热浏览：%s", line)
        except Exception as exc:  # noqa: BLE001
            self._flash("✘ 保存失败：" + str(exc), "err")

    def _pick_prebrowse_unit(self) -> None:
        """切秒/分钟：按经验值把区间重置一下（秒→8~20 秒，分钟→0.3~1 分钟）。"""
        unit = "minute" if str(self.v_prebrowse_unit.get() or "second") == "minute" else "second"
        lo, hi = (0.3, 1.0) if unit == "minute" else (8.0, 20.0)
        self.v_prebrowse_lo.set(_fmt_num(lo))
        self.v_prebrowse_hi.set(_fmt_num(hi))
        self._apply_prebrowse()

    def _apply_prebrowse(self) -> None:
        """区间输入框 + 单位 → config.yaml 的 actions.prebrowse_min/max/unit。"""
        unit = "minute" if str(self.v_prebrowse_unit.get() or "second") == "minute" else "second"
        try:
            lo = float(str(self.v_prebrowse_lo.get()).strip())
            hi = float(str(self.v_prebrowse_hi.get()).strip())
        except Exception:  # noqa: BLE001
            self._flash("✘ 预热浏览时长要填数字（例如 8 和 20，分钟模式可填 0.3）", "err")
            return
        if lo <= 0 or hi <= 0:
            self._flash("✘ 预热浏览时长要大于 0（填 0 会被当成默认 8~20）", "err")
            return
        if hi < lo:
            lo, hi = hi, lo
        cap = 600.0 if unit == "minute" else 7200.0
        if lo > cap or hi > cap:
            self._flash(f"✘ 预热浏览太久了（{'分钟最多 600' if unit == 'minute' else '秒最多 7200'}）", "err")
            return
        try:
            applied, failed = self.cfg.write_values({
                "actions.prebrowse_min": float(lo),
                "actions.prebrowse_max": float(hi),
                "actions.prebrowse_unit": unit,
            })
            self.cfg = Config.load(self.cfg.source_path)
            self.manager.cfg = self.cfg
            lo2, hi2 = self.cfg.actions.prebrowse_range()
            self.v_prebrowse_lo.set(_fmt_num(lo2))
            self.v_prebrowse_hi.set(_fmt_num(hi2))
            self.v_prebrowse_unit.set(self.cfg.actions.prebrowse_unit_name())
            self._sync_prebrowse_hint()
            if failed:
                self._flash("✘ 预热浏览设置没写进去：" + "；".join(failed), "err")
            else:
                word = "分钟" if unit == "minute" else "秒"
                self._flash(f"✔ 搜索前预热浏览已保存：{lo:g}~{hi:g} {word}（每 30 秒滑动一条，不互动）", "ok")
                for line in applied:
                    self.log.debug("搜索前预热浏览设置：%s", line)
        except Exception as exc:  # noqa: BLE001
            self._flash("✘ 保存预热浏览设置失败：" + str(exc), "err")

    def _apply_gap_entries(self) -> None:
        """自定义输入框 → config.yaml。"""
        unit = str(self.v_gap_unit.get() or "second")
        try:
            lo = float(str(self.v_gap_lo.get()).strip())
            hi = float(str(self.v_gap_hi.get()).strip())
        except Exception:  # noqa: BLE001
            self._flash("✘ 间隔要填数字（例如 2 和 5）", "err")
            return
        if lo <= 0 or hi <= 0:
            self._flash("✘ 间隔要大于 0", "err")
            return
        if hi < lo:
            lo, hi = hi, lo
        if unit == "minute" and (lo > 600 or hi > 600):
            self._flash("✘ 分钟数太大了（最多 600 分钟）", "err")
            return
        if unit == "second" and hi > 7200:
            self._flash("✘ 秒数太大了（最多 7200 秒）", "err")
            return
        self._write_gap(unit, lo, hi)

    def _toggle_low_memory(self) -> None:
        """省内存模式勾选框 → config.browser.low_memory（下次启动浏览器生效）。

        ★ v1.5.3：和「使用 GPU 加速」**互斥** —— 勾上省内存模式会自动关掉 GPU 加速。
        """
        want = bool(self.v_low_memory.get())
        try:
            changes = {"browser.low_memory": want}
            if want and bool(getattr(self.cfg.browser, "use_gpu", False)):
                # 互斥：省内存优先（用户这次点的是省内存）
                changes["browser.use_gpu"] = False
            applied, failed = self.cfg.write_values(changes)
            self.cfg = Config.load(self.cfg.source_path)
            self.manager.cfg = self.cfg
            self.v_low_memory.set(bool(getattr(self.cfg.browser, "low_memory", False)))
            try:
                self.v_use_gpu.set(bool(getattr(self.cfg.browser, "use_gpu", False)))
            except Exception:  # noqa: BLE001
                pass
            self._sync_gpu_hint()
            if failed:
                self._flash("✘ 没写进去：" + "；".join(failed), "err")
            else:
                extra = "；已自动关掉「使用 GPU 加速」（两者互斥）" if "browser.use_gpu" in changes else ""
                self._flash(
                    ("✔ 省内存模式已开启：下次启动浏览器时生效（不加载图片/禁GPU/禁扩展，点赞收藏评论不受影响）" + extra)
                    if want
                    else "✔ 已关闭省内存模式（恢复加载图片）",
                    "ok",
                )
                for line in applied:
                    self.log.info("省内存模式：%s", line)
        except Exception as exc:  # noqa: BLE001
            self._flash("✘ 保存失败：" + str(exc), "err")

    def _sync_gpu_hint(self) -> None:
        """把「省内存 / GPU 加速」的当前状态 + 互斥关系写清楚（含诚实提示）。"""
        try:
            lm = bool(getattr(self.cfg.browser, "low_memory", False))
            gpu = bool(getattr(self.cfg.browser, "use_gpu", False))
            self.gpu_hint.configure(
                text=(
                    f"当前：省内存模式={'开' if lm else '关'}　GPU 加速={'开' if gpu else '关'}"
                    "　｜　两者互斥（勾一个会自动关掉另一个）；改完**下次启动浏览器**生效。"
                    "　⚠ GPU 加速省的是 CPU 渲染负担，**不会降低内存**；想省内存请用「省内存模式」。"
                )
            )
        except Exception:  # noqa: BLE001
            pass

    def _toggle_use_gpu(self) -> None:
        """「使用 GPU 加速」勾选框 → config.browser.use_gpu（★ v1.5.3）。

        勾上时给 Chrome 去掉 --disable-gpu，并加 --ignore-gpu-blocklist /
        --enable-gpu-rasterization / --enable-zero-copy / --use-angle=d3d11。
        和省内存模式互斥：勾 GPU 会自动关掉省内存模式（并提示）。
        """
        want = bool(self.v_use_gpu.get())
        try:
            changes = {"browser.use_gpu": want}
            if want and bool(getattr(self.cfg.browser, "low_memory", False)):
                changes["browser.low_memory"] = False     # 互斥：GPU 优先
            applied, failed = self.cfg.write_values(changes)
            self.cfg = Config.load(self.cfg.source_path)
            self.manager.cfg = self.cfg
            self.v_use_gpu.set(bool(getattr(self.cfg.browser, "use_gpu", False)))
            try:
                self.v_low_memory.set(bool(getattr(self.cfg.browser, "low_memory", False)))
            except Exception:  # noqa: BLE001
                pass
            self._sync_gpu_hint()
            if failed:
                self._flash("✘ 没写进去：" + "；".join(failed), "err")
            else:
                extra = "；已自动关掉「省内存模式」（两者互斥）" if "browser.low_memory" in changes else ""
                self._flash(
                    ("✔ 已开启 GPU 加速：下次启动浏览器时去掉 --disable-gpu、改用显卡渲染"
                     "（更流畅）" + extra + "。⚠ 它省的是 CPU 渲染负担，**不会降低内存**") if want
                    else "✔ 已关闭 GPU 加速（回到默认：不额外加 GPU 参数）",
                    "ok",
                )
                for line in applied:
                    self.log.info("GPU 加速：%s", line)
        except Exception as exc:  # noqa: BLE001
            self._flash("✘ 保存失败：" + str(exc), "err")

    def _card(self, parent, title: str) -> tk.Frame:
        card = tk.Frame(parent, bg=CARD, highlightbackground=LINE, highlightthickness=1)
        card.pack(fill="x", pady=(0, 10))
        tk.Label(card, text=title, bg=CARD, fg=MUTED, font=FONT_S).pack(anchor="w", padx=12, pady=(10, 4))
        inner = tk.Frame(card, bg=CARD)
        inner.pack(fill="x", padx=12, pady=(0, 12))
        return inner

    def _pick_comment_source(self) -> None:
        """单选「评论来源」→ 立刻把 comments.source 写进 config.yaml。"""
        want = str(self.v_comment_src.get() or "").strip()
        if want not in COMMENT_SOURCE_VALUES:
            want = "library"
        try:
            changes = {"comments.source": want}
            # 兼容老配置：同时把 ai_generate 对齐（老版本/网页端只看这个字段）
            if "ai_generate" in self.cfg.writable_keys():
                changes["comments.ai_generate"] = want != "library"
            applied, failed = self.cfg.write_values(changes)
            self.cfg = type(self.cfg).load(self.cfg.source_path)
            self.v_comment_src.set(_comment_source_value(self.cfg))
            self._sync_comment_src_hint()
            if failed:
                self._flash("✘ 设置没写进去：" + "；".join(failed), "err")
            else:
                self._flash(f"✔ 评论来源：{COMMENT_SOURCE_LABELS.get(want, want)}", "ok")
        except Exception as exc:  # noqa: BLE001
            self._flash("✘ 保存失败：" + str(exc), "err")

    def _sync_comment_src_hint(self) -> None:
        """单选下面的那行说明：告诉用户当前模式到底怎么挑评论。"""
        try:
            from douyin_auto.comments import load_categories

            src = _comment_source_value(self.cfg)
            cats = load_categories(self.cfg.comments_file, getattr(self.cfg.comments, "format", "auto"))
            if cats:
                detail = "分类：" + "、".join(f"{k}({len(v)}条)" for k, v in cats.items())
            else:
                detail = f"素材库：{getattr(self.cfg.comments, 'file', 'data/comments.txt')}（暂时读不到分类，会全库随机）"
            tips = {
                "ai": f"由智能体按作品内容现场写一条（≤ {getattr(self.cfg.comments, 'ai_max_chars', 15)} 字）；没网/没 key 时自动回退素材库",
                "library": "直接从素材库随机挑一条，不调用智能体（最省额度、最快）",
                "ai_category": "智能体先看标题/作者判断分类，再从该分类里随机挑一条；判断不出来就用「通用」或全库随机",
            }
            self.comment_src_hint.configure(text=f"{tips.get(src, '')}　｜　{detail}")
        except Exception as exc:  # noqa: BLE001
            try:
                self.comment_src_hint.configure(text=f"（读取评论素材库失败：{exc}）")
            except Exception:  # noqa: BLE001
                pass

    def _pick_source(self, label: str) -> None:
        """下拉选中的是中文标签，这里换成内部英文值。"""
        self.v_source.set(SOURCE_VALUES.get(label, "profile"))
        self._sync_hint()

    def _sync_hint(self) -> None:
        hints = {
            "profile": "先从「关注」页认出第一个作者，再进他主页取前 N 条作品。",
            "target": "用下面「目标账号」里选中的那个作为目标，进他主页取前 N 条作品。",
            "search": "按你填的抖音号/主页链接找到那个人，再进他主页取前 N 条作品。",
            "feed": "直接用关注流里正在播放的那条作品往下翻（作者一变就停）。",
        }
        self.hint.configure(text=hints.get(self.v_source.get(), ""))

    # ============================================================
    #  轮询（所有 UI 更新都在主线程）
    # ============================================================
    def _dump_stall(self, drift: float) -> None:
        """★ v1.0.35：界面卡了多久 + 当时所有线程在干什么（写 logs/ui-stall.log）。"""
        import traceback

        last = float(getattr(self, "_stall_dumped_at", 0.0) or 0.0)
        now = time.monotonic()
        if last and (now - last) < 60.0:
            return
        self._stall_dumped_at = now
        try:
            path = Path(self.cfg.abspath("logs")) / "ui-stall.log"
            path.parent.mkdir(parents=True, exist_ok=True)
        except Exception:  # noqa: BLE001
            return
        frames = sys._current_frames()
        chunks = ["=" * 70,
                  "%s  界面卡顿 %.1f 秒（正常 0.5 秒一拍）" % (
                      time.strftime("%Y-%m-%d %H:%M:%S"), drift),
                  "=" * 70]
        for tid, frame in list(frames.items()):
            name = ""
            for th in threading.enumerate():
                if th.ident == tid:
                    name = th.name
                    break
            chunks.append("--- 线程 %s (ident=%s) ---" % (name or "?", tid))
            chunks.append("".join(traceback.format_stack(frame))[-4000:])
        try:
            with path.open("a", encoding="utf-8", errors="replace") as f:
                f.write("\n".join(chunks) + "\n")
        except Exception:  # noqa: BLE001
            return

    def _pump(self) -> None:
        # ★ v1.0.35：界面卡顿侦测 —— 两拍之间隔了多久（正常 0.5 秒）。
        #   超过 2.5 秒说明 Tk 主线程被某个操作卡住了：把**所有线程的调用栈**
        #   追加到 logs/ui-stall.log（每分钟最多 1 条），下次再卡就能直接定位凶手。
        now = time.monotonic()
        last = float(getattr(self, "_last_pump_at", 0.0) or 0.0)
        self._last_pump_at = now
        if last > 0:
            drift = now - last
            if drift > 2.5:
                try:
                    self._dump_stall(drift)
                except Exception:  # noqa: BLE001
                    pass
        try:
            self._pump_chat()
            self._pump_logs()
            self._pump_state()
            self._pump_accounts()
            self._pump_questions()
            self._pump_presets()
            self._pump_monitor()      # ★ v1.4.6：养号监测面板开着时刷状态行
            self._pump_pre_wait()     # ★ v1.5.2：观看时长提示行（智能体改了也能看到）
        except Exception as exc:  # noqa: BLE001
            self.log.debug("界面刷新出错：%s", exc)
        try:
            # ★ v1.5.8：记住任务 id，关窗口时取消 —— 不然 destroy 之后这个
            #   after 还会被 Tcl 执行一次，控制台会吐
            #   `invalid command name "…_pump"`（无害但难看，冒烟测试也会看到）。
            self._pump_job = self.root.after(500, self._pump)
        except Exception:  # noqa: BLE001
            pass

    def _pump_pre_wait(self) -> None:
        """每 ~5 秒刷一下「观看时长」提示行（只在文字变了时才 configure）。"""
        self._pre_tick = getattr(self, "_pre_tick", 0) + 1
        if self._pre_tick % 10:
            return
        fn = getattr(self, "_sync_pre_wait_hint", None)
        if callable(fn):
            fn()

    def _pump_presets(self) -> None:
        """智能体增删预设后，这里每 ~3 秒同步下拉（只在内容变了时才重建）。"""
        self._p_tick = getattr(self, "_p_tick", 0) + 1
        if self._p_tick % 6:
            return
        try:
            sig = tuple(p.name for p in self.presets.list())
            if sig == getattr(self, "_preset_sig", None):
                return
            self._preset_sig = sig
            cur = ""
            try:
                cur = (self.v_preset.get() or "").strip()
            except Exception:  # noqa: BLE001
                cur = ""
            self._refresh_presets(quiet=True, keep=cur)
        except Exception as exc:  # noqa: BLE001
            self.log.debug("同步预设列表失败：%s", exc)

    def _pump_questions(self) -> None:
        """智能体改了常用问题后，这里每 3 秒同步一次。"""
        self._q_tick = getattr(self, "_q_tick", 0) + 1
        if self._q_tick % 6:
            return
        self._refresh_questions()

    def _pump_accounts(self) -> None:
        try:
            self._refresh_list_scroll()
        except Exception:  # noqa: BLE001
            pass
        try:
            self._refresh_list_scroll()
        except Exception:  # noqa: BLE001
            pass
        """账号库/目标库被智能体改了（加号/删号/识别昵称/加目标）时，控制台要跟着刷新。"""
        self._acc_tick = getattr(self, "_acc_tick", 0) + 1
        if self._acc_tick % 3:  # 大约每 1.5 秒看一次，保证昵称一写进去就能看到
            return
        try:
            # ★ 标记（flags）也进快照：账号被标记/解除「搜索不可用」时，列表要跟着重画
            fresh = [
                (a.id, a.display_name(), a.runs, a.avatar, tuple(sorted((a.flags or {}).keys())))
                for a in self.store.list()
            ]
        except Exception:  # noqa: BLE001
            fresh = None
        if fresh is not None and fresh != getattr(self, "_acc_snapshot", None):
            self._acc_snapshot = fresh
            self._refresh_accounts()
        try:
            fresh_t = [] if self.targets is None else [
                (t.id, t.display_name(), t.runs, t.avatar) for t in self.targets.list()
            ]
        except Exception:  # noqa: BLE001
            fresh_t = None
        if fresh_t is not None and fresh_t != getattr(self, "_tgt_snapshot", None):
            self._tgt_snapshot = fresh_t
            self._refresh_targets()

        # ★ v1.5.4：跑任务时检测到登录态失效 → 控制台弹一次醒目提示条
        #   （「账号「X」登录态已失效，请点「重新登录」扫码刷新」）
        try:
            hint = str(getattr(self.manager, "login_expired_hint", "") or "")
            if hint and hint != getattr(self, "_login_hint_shown", ""):
                self._login_hint_shown = hint
                self._flash("⚠️ " + hint, "err")
        except Exception:  # noqa: BLE001
            pass

        # ★ v1.5.5（任务 20）：跑任务时评论弹出验证码 → 控制台弹一次醒目提示条
        #   （「账号「X」评论时触发验证码，需要人工处理后再用（点「🔑 重新登录」或「清除验证码提醒」）」）
        try:
            chint = str(getattr(self.manager, "captcha_hint", "") or "")
            if chint and chint != getattr(self, "_captcha_hint_shown", ""):
                self._captcha_hint_shown = chint
                self._flash("⚠️ " + chint, "err")
        except Exception:  # noqa: BLE001
            pass

    def _pump_chat(self) -> None:
        events, total = self.agent.events_since(self.chat_index)
        for ev in events:
            kind = ev.get("type")
            text = ev.get("text") or ""
            ts = ev.get("ts") or ""
            if kind == "user":
                self._chat_add(f"我  {ts}\n{text}\n", "user")
            elif kind == "assistant":
                self._chat_add(f"AI  {ts}\n{text}\n", "ai")
            elif kind == "tool":
                self._chat_add(text, "tool")
            elif kind == "notice":
                self._chat_add(text, "bad" if text.startswith("⚠") else "ok")
            elif kind == "error":
                self._chat_add(text, "bad")
            else:
                self._chat_add(f"{text}", "tool")
        self.chat_index = total
        self.btn_send.configure(state="disabled" if self.agent.busy else "normal",
                                text="思考中…" if self.agent.busy else "发送")

    def _pump_logs(self) -> None:
        # ★ v1.0.35（用户报"多任务跑一会儿就卡死"）：**每次最多插 150 行**。
        #   以前是"有多少插多少"：两个分组同时刷日志时，一拍能攒下几千行，
        #   Text.insert 一次插入上万字会把 Tk 主线程长时间占住（窗口变"无响应"），
        #   插完又攒更多 → 雪崩。现在限流：剩下的下一拍（0.5 秒）继续取。
        try:
            lines, total = self.manager.log_buffer.since(self.log_index, max_lines=150)
        except TypeError:                     # 兼容老签名（单测里的假 buffer）
            lines, total = self.manager.log_buffer.since(self.log_index)
        pending = 0
        try:
            pending = max(0, int(getattr(self.manager.log_buffer, "total", 0)) - int(total))
        except Exception:  # noqa: BLE001
            pending = 0
        self.log_index = total
        if lines:
            self.logbox.configure(state="normal")
            self.logbox.insert("end", "\n".join(lines) + "\n")
            if float(self.logbox.index("end-1c").split(".")[0]) > 3000:
                self.logbox.delete("1.0", "1000.0")
            self.logbox.see("end")
            self.logbox.configure(state="disabled")
            self._append_log_view(lines)
        if pending > 2000:
            # 积压太多时提示一句（说明界面被拖慢过，不是日志丢了）
            try:
                self._flash("⚠ 日志积压 %d 行，正在分帧追赶（不影响任务）" % pending, "")
            except Exception:  # noqa: BLE001
                pass

    def _pump_state(self) -> None:
        try:
            self._update_statusbar()
        except Exception:  # noqa: BLE001
            pass
        s = self.manager.snapshot()
        running = bool(s.get("running"))
        # ★ v1.5.7（任务 21）：等待验证码期间，状态行显示倒计时（等待结束自动恢复正常）
        waiting = str(s.get("captcha_waiting") or "")
        if running and waiting:
            self.status.configure(text=f"● {waiting}", fg="#0b0e12", bg=WARN)
        elif running and s.get("stopping"):
            # ★ v1.5.0：停止过程中明确告诉用户"正在强制停止"
            self.status.configure(text="● 正在强制停止…（正在关闭该项目操控的浏览器，最多 1~3 秒）", fg="#0b0e12", bg=WARN)
        elif running:
            mode = {"dry-run": "（试运行）", "login": "（登录中）", "identify": "（识别昵称中）", "browse": "（浏览中）"}.get(s.get("mode"), "")
            tgt = f" → {s.get('target')}" if s.get("target") else ""
            prog = f" [{s.get('progress')}]" if s.get("progress") else ""
            self.status.configure(text=f"● 运行中：{s.get('account_name', '')}{tgt}{prog}{mode}", fg="#0b0e12", bg="#25f4ee")
        elif s.get("result"):
            label = {"ok": "已完成", "failed": "有失败项", "stopped": "已停止", "error": "出错了"}.get(s["result"], "空闲")
            color = {"ok": OK, "failed": WARN, "stopped": WARN, "error": ERR}.get(s["result"], MUTED)
            tail = str(s.get("stop_note") or "")
            self.status.configure(
                text=f"● {label}：{s.get('message', '')}" + (f"　|　{tail}" if tail else ""), fg="#0b0e12", bg=color
            )
        else:
            self.status.configure(text="● 空闲", fg=MUTED, bg=CARD2)

        # ★ v1.0.34（用户 2026-10-27 报的真 bug）：「▶ 运行」曾经在"有任务在跑"时被**置灰**，
        #   于是多任务虽然支持了、按钮却点不了 —— 朋友实测"跑完第一个后再选别的号，按钮点不动"。
        #   现在改成【永远可点】：要再开一个任务就再点一次（同一操作号互斥由 TaskRegistry 拦截，
        #   冲突时会在提示条里说清是哪个任务占着）。只有"养号监测在跑"时才灰（它也要占窗口）。
        try:
            if getattr(self, "btn_run_top", None) is not None:
                mon_busy = bool(getattr(getattr(self, "monitor", None), "status", None)
                                and getattr(self.monitor.status, "running", False))
                self.btn_run_top.configure(state="disabled" if mon_busy else "normal")
        except Exception:  # noqa: BLE001
            pass
        try:
            if getattr(self, "btn_stop_chat", None) is not None:
                self.btn_stop_chat.configure(state="normal" if running else "disabled")
        except Exception:  # noqa: BLE001
            pass
        # ★ v1.5.3：顶部栏的「⏹ 停止运行」跟着一起亮/灰（运行时高亮可点，空闲时禁用）
        try:
            if getattr(self, "btn_stop_top", None) is not None:
                mon_running = bool(getattr(self.monitor.status, "running", False))
                busy = running or mon_running
                self.btn_stop_top.configure(
                    state="normal" if busy else "disabled",
                    bg=WARN if busy else CARD2,
                    fg="#0b0e12" if busy else MUTED,
                )
        except Exception:  # noqa: BLE001
            pass
        # ★ v1.0.8：顶部状态灯**下方**那行「本次任务已运行 / 上次任务用时」
        #   （原来挂在控制台运行按钮下面，位置变了、机制没变）
        self._pump_run_time(s)

    def _pump_run_time(self, snap: dict | None = None) -> None:
        """★ v1.5.3：刷新「本次任务已运行 00:03:21」/「上次任务用时 00:12:45」。

        ★ v1.0.8：这个标签已从控制台运行按钮下方搬到**顶部状态灯正下方**（self.run_time_label
        现在住在 self.status_box 里），文案规则、刷新节奏（_pump 每 500 毫秒一次）完全没变。

        数据来自 RunManager.snapshot()（RunState.started_at / finished_at），
        由 _pump 每 500 毫秒调一次；停止/结束后**冻结**显示上次任务的用时。
        """
        try:
            label = getattr(self, "run_time_label", None)
            if label is None:
                return
            s = snap if isinstance(snap, dict) else self.manager.snapshot()
            text, kind = format_run_time(s, now=time.time())
            # 运行时用亮色提示、空闲用灰色（kind 不是颜色，必须映射一下）
            color = {"running": "#25f4ee"}.get(kind, MUTED)
            label.configure(text=text, fg=color)
        except Exception as exc:  # noqa: BLE001
            try:
                self.log.debug("刷新运行时长失败：%s", exc)
            except Exception:  # noqa: BLE001
                pass

    # ============================================================
    #  对话操作
    # ============================================================
    def _apply_text_theme(self) -> None:
        """按当前主题修正「对话正文 / 运行日志」的配色。

        这些颜色原来按深色主题写死（浅灰），切到浅色主题后 白底+浅灰字几乎看不见。
        现在统一跟随主题：正文用主题 TEXT，次要信息用 MUTED，状态色在浅色主题下换成深色版。
        """
        try:
            light = bool(_is_light(BG))
        except Exception:  # noqa: BLE001
            light = False
        try:
            self.chat.configure(bg=CARD, fg=TEXT, insertbackground=TEXT)
            self.chat.tag_configure(
                "user",
                foreground="#1b4f8f" if light else "#cfe3ff",
                background="#eef4ff" if light else CARD2,
                lmargin1=40, lmargin2=40, spacing1=8, spacing3=4,
            )
            self.chat.tag_configure("ai", foreground=TEXT, lmargin1=0, lmargin2=12, spacing1=8, spacing3=4)
            self.chat.tag_configure("tool", foreground=MUTED, lmargin1=24, lmargin2=24, spacing1=2, spacing3=2)
            self.chat.tag_configure(
                "ok", foreground="#0a6b2f" if light else "#b9f5d0",
                lmargin1=24, lmargin2=24, spacing1=2, spacing3=2,
            )
            self.chat.tag_configure(
                "bad", foreground="#a11212" if light else "#ffc9c9",
                lmargin1=24, lmargin2=24, spacing1=2, spacing3=2,
            )
            self.chat.tag_configure("time", foreground=MUTED, font=FONT_S)
        except Exception as exc:  # noqa: BLE001
            try:
                self.log.debug("对话配色失败：%s", exc)
            except Exception:  # noqa: BLE001
                pass
        # 控制台运行日志：浅色主题下不要再用深黑底
        try:
            self.logbox.configure(bg=LOGBG, fg=TEXT, insertbackground=TEXT)
        except Exception:  # noqa: BLE001
            pass

    def _chat_add(self, text: str, tag: str = "ai") -> None:
        self.chat.configure(state="normal")
        self.chat.insert("end", text + "\n", tag)
        self.chat.see("end")
        self.chat.configure(state="disabled")

    def _on_enter(self, event):
        if event.state & 0x0001:  # Shift 按住 → 换行
            return None
        self._send()
        return "break"

    def _send(self) -> None:
        text = self.chat_input.get("1.0", "end").strip()
        if not text:
            return
        ok, msg = self.agent.submit(text)
        if not ok:
            self._flash("✘ " + msg, "err")
            return
        self.chat_input.delete("1.0", "end")

    def _stop(self) -> None:
        """★ v1.5.0：高优先级强制停止 —— 这里**绝不做任何阻塞等待**，界面不会卡。

        流程：发停止信号（立刻返回）→ 状态行显示「正在强制停止…」→
        用 after() 轮询任务状态 → 停了就提示「已停止（含强制关闭浏览器）」。
        真正的收尾由 control.StopToken 的看门狗一层层升级：
        0.3 秒关浏览器上下文 → 1 秒按 profile 精确杀 Chrome → 3 秒标记强制停止。
        """
        ok, msg = self.manager.stop()
        # ★ v1.4.6：养号监测也一起吃这个按钮，不用另找地方停（v1.5.0：monitor.stop() 也不再 join）
        mon_ok = False
        try:
            if getattr(self.monitor.status, "running", False):
                mon_ok, mon_msg = self.monitor.stop()
                if mon_ok:
                    msg = (msg + "；" if ok else "") + "养号监测：" + mon_msg
        except Exception as exc:  # noqa: BLE001
            self.log.debug("停止养号监测失败：%s", exc)
        if ok or mon_ok:
            try:
                self.status.configure(text="● 正在强制停止…（正在关浏览器，最多 1~3 秒）", fg="#0b0e12", bg=WARN)
            except Exception:  # noqa: BLE001
                pass
            self._watch_stop_finish(0)
        self._flash(("✔ " if (ok or mon_ok) else "✘ ") + msg, "ok" if (ok or mon_ok) else "err")

    def _run_top(self) -> None:
        """顶部栏「▶ 运行」按钮（★ v1.0.8 / v1.0.33）。

        ★ v1.0.33（多任务）：**不再因为"已有任务在跑"而拒绝** —— 每点一次就新建一个
        独立任务（任务#1、#2…），各自窗口/日志/停止；同一操作号互斥由 TaskRegistry 把关
        （冲突时会明确告诉你是被哪个任务占用）。
        唯一保留的拦截：养号监测在跑（它也要占用浏览器窗口，避免互相干扰）。
        """
        try:
            mon_running = bool(getattr(self.monitor.status, "running", False))
        except Exception:  # noqa: BLE001
            mon_running = False
        if mon_running:
            self._flash("⚠ 养号监测正在跑；先停掉它再开任务（任务之间可以并行）", "err")
            return
        self._show_tab("console")
        # ★ v1.0.38：新界面且已经建了分组 → 顶部「运行」= 运行所有分组
        if getattr(self, "_new_ui", True) and getattr(self, "groups", None) is not None:
            try:
                if self.groups.list():
                    if self._run_all_groups():
                        return
                    self._flash("分组还没配置完整（缺操作号/目标），点卡片上的「✎ 修改」补上", "err")
                    return
            except Exception as exc:  # noqa: BLE001
                self.log.debug("运行所有分组失败（回退到普通运行）：%s", exc)
        self._run()

    def _show_browser_window(self) -> None:
        """控制台顶部「🖥 显示全部浏览器窗口」（★ v1.0.28：**枚举真实桌面窗口**）。

        用户原话：「对于屏幕底下那一栏（**任务栏**）的项目，我**还是无法点击打开窗口**，
        你**锁得太死了**，请让我可以打开屏幕栏底下被锁着的窗口。」

        本版（口径①/②/③）：

          · ★ **优先枚举真实桌面窗口**（按 profile / 命令行 `--user-data-dir` 匹配），
            **即使没在跑任务也能列出并叫出**（不再只依赖 `live_sessions()`）；
          · 一次把本项目**所有**窗口打开：网格排开互不重叠 + 置前 + 显式 normal；
          · 全部进入 `manual_override`（**30 分钟内不再被自动收纳**）；
          · 日志 `「显示浏览器窗口」→ 共 N 个运行中窗口，已全部挪到屏幕内并排开摆放`；
          · 没有窗口 → 提示「当前没有运行中的浏览器窗口」（不报错）；
          · 和 **全局快捷键 `Ctrl+Alt+D`** 是同一个动作（`focus.show_all_project_windows`）。
        """
        try:
            from douyin_auto import focus as _focus
        except Exception as exc:  # noqa: BLE001
            self._flash(f"✘ 显示浏览器窗口失败：{exc}", "err")
            return
        logger = None
        try:
            logger = getattr(getattr(self, "_run_logger", None), "logger", None)
        except Exception:  # noqa: BLE001
            logger = None
        try:
            ok, msg = _focus.show_all_running_windows(logger=logger, cfg=self.cfg)
        except Exception as exc:  # noqa: BLE001
            self._flash(f"✘ 显示浏览器窗口失败（不影响任务）：{exc}", "err")
            return
        info = {}
        try:
            info = _focus.manual_override_info()
        except Exception:  # noqa: BLE001
            info = {}
        rects = info.get("last_centered_list") or []
        centered = info.get("last_centered")
        if ok:
            where = ""
            if rects:
                try:
                    where = "".join("（%d,%d,%d,%d）" % tuple(int(v) for v in r) for r in rects[:6])
                except Exception:  # noqa: BLE001
                    where = ""
            elif centered:
                try:
                    where = "（%d,%d,%d,%d）" % tuple(int(v) for v in centered)
                except Exception:  # noqa: BLE001
                    where = ""
            self._flash(f"🖥 {msg}{where}"
                        "　—— 30 分钟内不会自动收纳回后台（也可以随时按 Ctrl+Alt+D）", "ok")
        else:
            self._flash(f"⚠ {msg or _focus.NO_WINDOW_TEXT}", "err")

    def _open_login_window(self) -> None:
        """★ v1.0.17（紧急修复）：控制台顶部「🌐 打开登录窗口」（**不需要任务在跑**）。

        用户原话：「我需要**打开浏览器的窗口**啊，**窗口打不开我连登录账号都不可以**」。

          · 所选账号**已有运行中的窗口** → 挪到屏幕内 + 正常 + 置前 + 进 login 可见模式；
          · **没有运行中的窗口** → 为该账号启动一个**可见**的浏览器窗口（用它自己的
            profile 目录，打开 `https://www.douyin.com/`），让你直接扫码/登录；
          · 没有选中/可用账号 → 提示「请先在操作账号库选择一个账号」；
          · 该按钮**不受"不自动弹窗"限制**（这是你主动要求的，走 `focus.open_login_window`）。

        ⚠ 启动真浏览器要几秒 → 放到后台线程里做，界面不卡（结果用 `_flash` 报出来）。
        """
        try:
            from douyin_auto import focus as _focus
        except Exception as exc:  # noqa: BLE001
            self._flash(f"✘ 打开登录窗口失败：{exc}", "err")
            return
        acc = self._selected_account()
        if acc is None:
            self._flash(f"⚠ {_focus.NO_ACCOUNT_TEXT}", "err")
            return
        logger = None
        try:
            logger = getattr(getattr(self, "_run_logger", None), "logger", None)
        except Exception:  # noqa: BLE001
            logger = None
        cfg = getattr(self, "cfg", None)
        self._flash("⏳ 正在打开登录窗口…（几秒后浏览器窗口会出现）", "ok")

        def _work() -> None:
            try:
                ok, msg = _focus.open_login_window(account=acc, cfg=cfg, logger=logger)
            except Exception as exc:  # noqa: BLE001
                ok, msg = False, f"打开登录窗口失败（不影响任务）：{exc}"

            def _done() -> None:
                try:
                    if ok:
                        self._flash(f"🌐 {msg}", "ok")
                    else:
                        self._flash(f"⚠ {msg}", "err")
                except Exception:  # noqa: BLE001
                    pass

            try:
                self.root.after(0, _done)
            except Exception:  # noqa: BLE001
                pass

        try:
            threading.Thread(target=_work, name="dsh-open-login-window", daemon=True).start()
        except Exception as exc:  # noqa: BLE001
            self._flash(f"✘ 打开登录窗口失败：{exc}", "err")

    # ============================================================
    #  ★ v1.0.32：控制台「⚠ 需要验证码（点击打开窗口）」→ 按账号唤出那个窗口
    # ============================================================
    def _on_captcha_badge_click(self, acc, sync: bool = False) -> bool:
        """★ v1.0.32：点账号行那个「⚠ 需要验证码（点击打开窗口）」标识 —— **唯一入口**。

        用户原话：「……点它**直接打开那个账号的窗口**去填验证码，这样就能分清哪个账号对应
        哪个窗口。」已确认的 4 条口径：
          ① 先把这个账号**右下角那个小弹窗**关掉（其它账号的小窗一个都不动）；
          ② 该账号有运行中的窗口 → 挪到屏幕中间 + 置前 + 30 分钟不自动收纳；
          ③ 没有运行中的窗口 → 自动为它启动一个**可见**窗口（用它自己的 profile）；
          ④ 控制台用现有的 `_flash` 提示「已按账号「X」唤出窗口」。

        `sync=True` = 同步执行（单测 / 脚本用；界面走后台线程，不卡）。
        """
        aid = str(getattr(acc, "id", "") or "")
        if not aid:
            self._flash("⚠ 这个账号没有 id，没法唤出窗口", "err")
            return False
        try:
            name = str(acc.display_name() or aid)
        except Exception:  # noqa: BLE001
            name = aid
        # ① 先关掉这个账号的小弹窗（避免重复提醒；别的账号一个都不碰）
        self._dismiss_captcha_popup_for(aid)
        # ② 再按账号唤出窗口（找得到就挪出来，找不到就为它开一个可见窗口）
        return self._show_window_for_account(aid, name=name, sync=sync)

    def _show_window_for_account(self, account_id, name: str = "", sync: bool = False) -> bool:
        """★ v1.0.32：调 `focus.show_window_for_account()` 把这个账号的窗口叫出来。

        启动浏览器要几秒 → 界面走**后台线程**（不卡）；找不到 / 开不出来都**只记日志 + 提示**，
        绝不影响正在跑的任务，也绝不把界面搞崩。
        """
        aid = str(account_id or "")
        if not aid:
            return False
        label = str(name or aid)
        try:
            from douyin_auto import focus as _focus
        except Exception as exc:  # noqa: BLE001
            self._flash(f"✘ 唤出窗口失败：{exc}", "err")
            return False
        logger = None
        try:
            logger = getattr(getattr(self, "_run_logger", None), "logger", None)
        except Exception:  # noqa: BLE001
            logger = None
        cfg = getattr(self, "cfg", None)
        self._flash(f"⏳ 正在按账号「{label}」唤出窗口…（没有窗口会自动打开一个）", "ok")

        def _call() -> bool:
            try:
                return bool(_focus.show_window_for_account(aid, cfg=cfg, logger=logger))
            except Exception as exc:  # noqa: BLE001
                try:
                    self.log.warning("按账号「%s」唤出窗口出错（忽略）：%s", label, exc)
                except Exception:  # noqa: BLE001
                    pass
                return False

        def _done(ok: bool) -> None:
            try:
                if ok:
                    self.log.info("已按账号「%s」唤出窗口（%s）：窗口已在屏幕中间并置前，"
                                  "30 分钟内不会自动收纳", label, aid)
                    self._flash(f"✔ 已按账号「{label}」唤出窗口　—— 该账号窗口已打开，"
                                "请在其中填写验证码（30 分钟内不会自动收纳）", "ok")
                else:
                    self._flash(f"⚠ 没能唤出「{label}」的窗口（详情见日志；"
                                "也可以点「🖥 显示浏览器窗口」）", "err")
            except Exception:  # noqa: BLE001
                pass

        if sync:
            ok = _call()
            _done(ok)
            return ok

        def _work() -> None:
            got = _call()
            try:
                self.root.after(0, lambda: _done(got))
            except Exception:  # noqa: BLE001
                pass

        try:
            threading.Thread(target=_work, name="dsh-show-window-account", daemon=True).start()
        except Exception as exc:  # noqa: BLE001
            self._flash(f"✘ 唤出窗口失败：{exc}", "err")
            return False
        return True

    def _dismiss_captcha_popup_for(self, account_id) -> bool:
        """★ v1.0.32：**只关这个账号**右下角那个滑块验证提醒窗口（其它账号的小窗一个都不动）。

        两条都做（幂等）：
          · Tk 主线程直接销毁 `self._captcha_wins[账号]` 那个 Toplevel；
          · 告诉调度器 `captcha_popup.dismiss(账号)`（它按 account_id 也只关这一个；
            提醒节奏照旧 —— 该弹的还会弹，直到验证通过 / 弹满 / 不再提醒）。
        返回 True = 真的关掉了一个窗口（没有这个账号的窗口 → False，不提示）。
        """
        aid = str(account_id or "")
        if not aid:
            return False
        done = False
        try:
            if aid in getattr(self, "_captcha_wins", {}):
                self._destroy_captcha_win(aid)
                done = True
        except Exception as exc:  # noqa: BLE001
            try:
                self.log.debug("关账号 %s 的滑块验证提醒窗口失败（忽略）：%s", aid, exc)
            except Exception:  # noqa: BLE001
                pass
        try:
            if bool(self.manager.captcha_popup.dismiss(aid, self.log)):
                done = True
        except Exception as exc:  # noqa: BLE001
            try:
                self.log.debug("调度器 dismiss(%s) 失败（忽略）：%s", aid, exc)
            except Exception:  # noqa: BLE001
                pass
        if done:
            try:
                self.log.info("点「需要验证码」→ 已关掉账号 %s 的滑块验证提醒窗口（其它账号的没动）",
                              aid)
            except Exception:  # noqa: BLE001
                pass
        return done

    def _stop_top(self) -> None:
        """顶部栏「⏹ 停止运行」按钮（★ v1.5.3）：直接复用 v1.5.0 的强制停止逻辑。

        空闲时按钮是灰的（disabled），正常点不到；这里再兜一层：
        万一被程序化 invoke 了，也只提示「当前没有任务在跑」，不会做任何危险动作。
        """
        running = False
        try:
            running = bool(self.manager.snapshot().get("running")) or bool(
                getattr(self.monitor.status, "running", False)
            )
        except Exception:  # noqa: BLE001
            running = False
        if not running:
            self._flash("当前没有任务在跑", "")
            return
        self._show_tab("console")
        self._stop()          # ← 原有的强制停止（立即关浏览器/杀本项目 profile 的 Chrome）

    def _watch_stop_finish(self, tick: int) -> None:
        """停止后轮询状态（不阻塞主线程）：停了就报「已停止（含强制关闭浏览器）」。"""
        try:
            s = self.manager.snapshot()
            if not s.get("running"):
                note = str(s.get("stop_note") or "")
                if s.get("result") == "stopped":
                    self._flash("✔ 已停止（含强制关闭浏览器）：该任务的浏览器窗口已关掉，其它账号不受影响", "ok")
                elif note:
                    self._flash("✔ " + note, "ok")
                self._pump_state()
                return
            if tick == 0:
                self._flash("⏳ 正在强制停止…（正在关闭该项目操控的浏览器）", "ok")
            if tick < 20:  # 最多盯 10 秒
                self.root.after(500, lambda: self._watch_stop_finish(tick + 1))
            else:
                self._flash("⚠ 停止指令已发出（浏览器可能还在收尾），可以再点一次「停止运行」", "err")
        except Exception as exc:  # noqa: BLE001
            self.log.debug("等待停止结果出错：%s", exc)

    # ============================================================
    #  控制台操作
    # ============================================================
    def _avatar_photo(self, url: str):
        """下载头像并转成 Tk 能显示的图片（失败就返回 None）。"""
        if not url:
            return None
        if url in self._avatar_cache:
            return self._avatar_cache[url]
        self._avatar_cache[url] = None  # 先占位，避免并发重复下载
        try:
            import io
            import urllib.request

            from PIL import Image, ImageDraw, ImageTk

            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=6) as resp:
                raw = resp.read()
            px = self._avatar_px()
            img = Image.open(io.BytesIO(raw)).convert("RGBA").resize((px, px))
            mask = Image.new("L", (px, px), 0)
            ImageDraw.Draw(mask).ellipse((0, 0, px - 1, px - 1), fill=255)
            img.putalpha(mask)
            photo = ImageTk.PhotoImage(img)
        except Exception as exc:  # noqa: BLE001
            self.log.debug("加载头像失败：%s", exc)
            photo = None
        self._avatar_cache[url] = photo
        return photo

    def _letter_photo(self, text: str):
        """没抓到头像时，用昵称首字母画一个圆形头像（和真头像一样大，比例才好看）。"""
        px = self._avatar_px()
        ch = (text or "?").strip()[:1] or "?"
        key = "letter:" + ch
        if key in self._avatar_cache:
            return self._avatar_cache[key]
        photo = None
        try:
            from PIL import Image, ImageDraw, ImageFont, ImageTk

            colors = ["#fe2c55", "#7b61ff", "#25a2f4", "#2bd67b", "#f5a623", "#e94f8a", "#00b8a9"]
            bg = colors[sum(ord(c) for c in ch) % len(colors)]
            img = Image.new("RGBA", (px, px), (0, 0, 0, 0))
            d = ImageDraw.Draw(img)
            d.ellipse((0, 0, px - 1, px - 1), fill=bg)
            font = None
            for name in ("msyhbd.ttc", "msyh.ttc", "simhei.ttf", "arialbd.ttf", "arial.ttf"):
                try:
                    font = ImageFont.truetype(name, int(px * 0.52))
                    break
                except Exception:  # noqa: BLE001
                    continue
            if font is None:
                font = ImageFont.load_default()
            box = d.textbbox((0, 0), ch, font=font)
            d.text(
                ((px - (box[2] - box[0])) / 2 - box[0], (px - (box[3] - box[1])) / 2 - box[1]),
                ch, font=font, fill="white",
            )
            photo = ImageTk.PhotoImage(img)
        except Exception as exc:  # noqa: BLE001
            self.log.debug("画字母头像失败：%s", exc)
        self._avatar_cache[key] = photo
        return photo

    def _avatar_px(self) -> int:
        """★ v1.0.37：新版界面用紧凑头像（30px），旧版保持 46px。"""
        return AVATAR_PX_COMPACT if getattr(self, "_new_ui", True) else AVATAR_PX

    def _load_avatar_async(self, label: tk.Label, url: str, initial: str) -> None:
        """头像在后台线程下载；先用字母头像顶上，下好了再替换（不卡界面）。"""
        placeholder = self._letter_photo(initial)
        if placeholder is not None:
            label.configure(image=placeholder, text="", width=0, height=0)
            label.image = placeholder
        else:
            label.configure(image="", text=initial or "?", width=2, height=1)
        if not url:
            return

        def work():
            photo = self._avatar_photo(url)
            if photo is None:
                return

            def apply():
                try:
                    label.configure(image=photo, text="", width=0, height=0, bg=CARD)
                    label.image = photo  # 防止被回收
                except Exception:  # noqa: BLE001
                    pass

            try:
                self.root.after(0, apply)
            except Exception:  # noqa: BLE001
                pass

        threading.Thread(target=work, daemon=True).start()

    def _captcha_badge_font(self):
        """★ v1.0.32：可点标识的字体 = 原来的小字 + **下划线**（不改变字号，只是"看得出能点"）。

        建一次就缓存（Tk 字体对象很贵，账号列表每次刷新都会重画很多行）。
        """
        font = getattr(self, "_captcha_font", None)
        if font is not None:
            return font
        try:
            import tkinter.font as tkfont

            base = tkfont.Font(font=FONT_S)
            font = tkfont.Font(family=base.cget("family"), size=base.cget("size"),
                               weight="bold", underline=1)
        except Exception as exc:  # noqa: BLE001
            try:
                self.log.debug("建「需要验证码」下划线字体失败（退回普通小字）：%s", exc)
            except Exception:  # noqa: BLE001
                pass
            font = FONT_S
        try:
            self._captcha_font = font
        except Exception:  # noqa: BLE001
            pass
        return font

    def _acc_row(self, parent, item, kind: str, index: int = 0) -> tk.Frame:
        """画一行：选中标记 + 序号 + 圆形头像 + 昵称 + 小字信息（账号/目标账号共用）。

        ★ v1.5.5（任务 21）序号显示修复：
            以前选中时是把「✔」**追加进序号 Label 的同一个文本**（`no.configure(text=f"{index}✔")`），
            而那个 Label 是固定宽度（width=3 字符）→ 3 位数的编号（"123"+"✔"=4 个字符）
            就被裁掉/只剩个位数，用户看到的正是「只能看到个位数字」。
            现在：序号 Label 固定宽度 `TARGET_NO_WIDTH`（足够 3 位数），
            选中标记 ✔ 改成**独立的 mark 小控件**放在序号**左边** —— 绝不挤压编号。
        """
        row = tk.Frame(parent, bg=CARD, cursor="hand2")
        row.pack(fill="x", pady=3)
        pinned = bool(getattr(item, "pinned", False)) and kind == "tgt"
        # ★ 选中标记（独立控件，永远不会挤到编号）
        mark = tk.Label(row, text=("✔" if self._row_selected(kind, item) else ""),
                        bg=(SEL_BG if self._row_selected(kind, item) else CARD),
                        fg=OK, font=FONT_S, width=2, anchor="w")
        mark.pack(side="left", padx=(2, 0))
        # ★ 序号（智能体里可以直接说"第 N 个"，和这里显示的一致）—— 固定宽度，3 位数完整可见
        no = tk.Label(row, text=(f"{index}." if index else ""), bg=CARD, fg=MUTED, font=FONT_S,
                      width=TARGET_NO_WIDTH, anchor="e")
        no.pack(side="left", padx=(0, 4))
        av = tk.Label(row, bg=CARD, bd=0, width=0, height=0)
        av.pack(side="left", padx=((2, 7) if getattr(self, "_new_ui", True) else (2, 10)), pady=(0 if getattr(self, "_new_ui", True) else 2))
        text = tk.Frame(row, bg=CARD)
        text.pack(side="left", fill="x", expand=True)
        name = tk.Label(text, text=item.display_name(), bg=CARD,
                        fg=(PIN_COLOR if pinned else TEXT),
                        font=(FONT_B if getattr(self, "_new_ui", True) else FONT_NAME), anchor="w")
        name.pack(anchor="w", pady=(3, 0))
        # ★ v1.0.32：小字里的「⚠ 需要验证码」改成**可点控件**（点了就打开这个账号的窗口）。
        #   其它标记（搜索不可用 / 登录已失效 / 点赞收藏受限）仍在普通那一段里，**保持原样**。
        sub = tk.Frame(text, bg=CARD)
        sub.pack(anchor="w", fill="x", pady=(0, 3))
        badge = None
        sub_static: list = []          # 普通小字那一段（点了还是"选中这一行"，和以前一样）
        for seg_text, clickable in account_subtitle_segments(item):
            if not seg_text:
                continue
            if clickable:
                badge = tk.Label(sub, text=seg_text, bg=CARD, fg=WARN,
                                 font=self._captcha_badge_font(), anchor="w",
                                 cursor=CAPTCHA_BADGE_CURSOR)
                badge.pack(side="left")
                try:
                    # Label 用 <Button-1> 绑定（Button 才会用 command=）
                    badge.bind("<Button-1>",
                               lambda _e=None, a=item: self._on_captcha_badge_click(a))
                except Exception as exc:  # noqa: BLE001
                    self.log.debug("绑定「需要验证码」点击事件失败：%s", exc)
            else:
                lbl = tk.Label(sub, text=seg_text, bg=CARD, fg=MUTED, font=FONT_S, anchor="w")
                lbl.pack(side="left")
                sub_static.append(lbl)
        if badge is not None:
            try:
                self._row_badges[(kind, item.id)] = badge
            except Exception:  # noqa: BLE001
                pass
        selected = self._row_selected(kind, item)
        if selected:
            for w in (row, mark, no, text, name, sub, *sub_static):
                w.configure(bg=SEL_BG)
        initial = (item.nickname or "?").strip()[:1] or "?"
        self._load_avatar_async(av, item.avatar, initial)

        # ★ v1.5.5（任务 21）：目标行右侧的「📌 置顶 / 📌 取消置顶」
        #   （置顶的目标会排到列表最前面，跑任务时也优先操作它）
        if kind == "tgt":
            try:
                tk.Button(
                    row,
                    text=("📌 取消置顶" if pinned else "📌 置顶"),
                    command=lambda t=item: self._toggle_pin_target(t),
                    bg=(PIN_BG if pinned else CARD2),
                    fg=(PIN_COLOR if pinned else TEXT),
                    font=FONT_S, relief="flat", activebackground=LINE, activeforeground=TEXT,
                    padx=10, pady=3, cursor="hand2",
                ).pack(side="right", padx=(6, 6))
            except Exception as exc:  # noqa: BLE001
                self.log.debug("画「置顶」按钮失败：%s", exc)
            # ★ v1.0.35（用户要求）：目标行右侧「✏ 重命名」——昵称读错/想自己起名时直接改
            try:
                tk.Button(
                    row,
                    text="✏ 重命名",
                    command=lambda t=item: self._rename_target(t),
                    bg=CARD2, fg=TEXT,
                    font=FONT_S, relief="flat", activebackground=LINE, activeforeground=TEXT,
                    padx=10, pady=3, cursor="hand2",
                ).pack(side="right", padx=(6, 0))
            except Exception as exc:  # noqa: BLE001
                self.log.debug("画「重命名」按钮失败：%s", exc)
            # ★ v1.0.35：右键菜单（重命名 / 复制抖音号 / 复制主页链接）+ 双击行 = 重命名
            for _w in (row, mark, no, av, text, name, sub, *sub_static):
                try:
                    _w.bind("<Button-3>", lambda e, t=item: self._target_row_menu(t, e))
                    _w.bind("<Double-Button-1>", lambda e, t=item: self._rename_target(t))
                except Exception:  # noqa: BLE001
                    pass

        # ★ v1.0.35（用户要求）：账号行显示「今日 X/10」，达标时红字提示
        if kind == "acc":
            try:
                from douyin_auto.daily_limit import DailyWorkLimit

                _st = DailyWorkLimit(self.cfg, self.log).status_text(getattr(item, "id", ""))
                if _st:
                    _warn = _st.startswith("⛔")
                    tk.Label(
                        row, text=_st, bg=CARD, fg=(WARN if _warn else MUTED), font=FONT_S,
                    ).pack(side="right", padx=(6, 2))
            except Exception as exc:  # noqa: BLE001
                self.log.debug("画「今日限量」文字失败：%s", exc)

        # ★ v1.5.4：账号行右侧的「🔑 重新登录」（登录态失效时高亮；点它开二维码窗口刷新登录态）
        if kind == "acc":
            # ★ v1.0.15（任务 C）：点赞/收藏受限 → 行右侧给一个「⚠ 清除点赞限制提醒」
            #   （和「⚠ 清除验证码提醒」并列，可共存）
            try:
                if bool(item.is_like_blocked()):
                    tk.Button(
                        row,
                        text="⚠ 清除点赞限制提醒",
                        command=lambda a=item: self._clear_like_blocked_flag(a),
                        bg="#7a5a1e", fg="#ffe9b8",
                        font=FONT_S, relief="flat", activebackground=LINE, activeforeground=TEXT,
                        padx=10, pady=3, cursor="hand2",
                    ).pack(side="right", padx=(6, 6))
            except Exception as exc:  # noqa: BLE001
                self.log.debug("画「清除点赞限制提醒」按钮失败：%s", exc)
            # ★ v1.5.5（任务 20）：评论时弹过验证码的账号 → 行右侧给一个「⚠ 清除验证码提醒」
            try:
                if bool(item.is_need_captcha()):
                    tk.Button(
                        row,
                        text="⚠ 清除验证码提醒",
                        command=lambda a=item: self._clear_captcha_flag(a),
                        bg="#7a2b32", fg="#ffd9d9",
                        font=FONT_S, relief="flat", activebackground=LINE, activeforeground=TEXT,
                        padx=10, pady=3, cursor="hand2",
                    ).pack(side="right", padx=(6, 6))
            except Exception as exc:  # noqa: BLE001
                self.log.debug("画「清除验证码提醒」按钮失败：%s", exc)
            expired = False
            try:
                expired = bool(item.is_login_expired())
            except Exception:  # noqa: BLE001
                expired = False
            try:
                tk.Button(
                    row,
                    text="🔑 重新登录",
                    command=lambda a=item: self._relogin_account(a),
                    bg=("#7a2b32" if expired else CARD2),
                    fg=("#ffd9d9" if expired else TEXT),
                    font=FONT_S, relief="flat", activebackground=LINE, activeforeground=TEXT,
                    padx=10, pady=3, cursor="hand2",
                ).pack(side="right", padx=(6, 6))
            except Exception as exc:  # noqa: BLE001
                self.log.debug("画「重新登录」按钮失败：%s", exc)

        def pick(_e=None):
            """点一行 = 选中/取消选中（**支持多选**）。

            按住 Ctrl 点＝加选；直接点＝切换这一行；点空白处可用「清空选择」按钮。
            """
            if kind == "acc":
                s = self._sel_acc_ids
                if item.id in s:
                    s.discard(item.id)
                else:
                    s.add(item.id)
                self._sel_acc_id = item.id if s else ""      # 兼容旧逻辑：最后点的那行
                self._render_accounts()
            else:
                s = self._sel_tgt_ids
                if item.id in s:
                    s.discard(item.id)
                else:
                    s.add(item.id)
                self._sel_tgt_id = item.id if s else ""
                self.v_source.set("target")  # 选了目标就顺手切到"目标账号"来源
                try:
                    self.v_source_disp.set(SOURCE_LABELS["target"])
                except Exception:  # noqa: BLE001
                    pass
                self._sync_hint()
            # ★ 只重画"所有已选/未选行"的颜色，**不重建列表**
            #   （重建会把滚动条弹回最顶端，而且旧的单选兜底会把目标重置成第一个）
            self._repaint_rows()
            self._update_sel_hint()

        # ★ v1.0.32：`sub` 现在是个 Frame（里面是普通小字 + 可点的验证码标识）——
        #   普通小字那几段照样"点一下就选中这一行"，**可点标识不绑 pick**（它有自己的点击）。
        for w in (row, mark, no, av, text, name, sub, *sub_static):
            w.bind("<Button-1>", pick)
        # 登记这一行的控件，供"只改颜色"用
        try:
            self._row_widgets[(kind, item.id)] = (row, mark, no, text, name, sub)
        except Exception:  # noqa: BLE001
            pass
        self._compact_row_actions(row, kind, item)
        return row

    def _row_selected(self, kind: str, item) -> bool:
        """这一行现在是不是选中的（账号库 / 目标库各管各的）。"""
        try:
            if kind == "acc":
                return item.id in getattr(self, "_sel_acc_ids", set())
            return item.id in getattr(self, "_sel_tgt_ids", set())
        except Exception:  # noqa: BLE001
            return False

    def _repaint_rows(self) -> None:
        """按当前选择状态刷新每行颜色与 ✔ 标记（不重建控件，避免滚动条跳回顶部）。

        ★ v1.5.5（任务 21）：✔ 现在画在**独立的 mark 控件**里（序号 Label 的文本一个字都不动），
        所以不管编号是 1、12 还是 123，选中/取消选中都不会被裁掉。
        """
        try:
            acc_ids = getattr(self, "_sel_acc_ids", set())
            tgt_ids = getattr(self, "_sel_tgt_ids", set())
        except Exception:  # noqa: BLE001
            return
        for (kind, item_id), widgets in list(getattr(self, "_row_widgets", {}).items()):
            try:
                if len(widgets) == 6:
                    row, mark, no, text, name, sub = widgets
                else:      # 兼容老的 5 元组（保底，不会用到）
                    row, no, text, name, sub = widgets
                    mark = None
                if not row.winfo_exists():
                    self._row_widgets.pop((kind, item_id), None)
                    continue
                on = (kind == "acc" and item_id in acc_ids) or (kind == "tgt" and item_id in tgt_ids)
                bg = "#22314a" if on else CARD
                for w in (row, mark, no, text, name, sub):
                    if w is not None:
                        w.configure(bg=bg)
                # ★ v1.0.32：`sub` 是 Frame（普通小字 + 可点标识都在里面）→ 子控件也要换底色
                try:
                    for child in sub.winfo_children():
                        child.configure(bg=bg)
                except Exception:  # noqa: BLE001
                    pass
                if mark is not None:
                    mark.configure(text=("✔" if on else ""))
                # ★ v1.0.32：可点的「⚠ 需要验证码（点击打开窗口）」跟着换底色（否则选中时它还是旧底色）
                badge = getattr(self, "_row_badges", {}).get((kind, item_id))
                if badge is not None:
                    try:
                        if badge.winfo_exists():
                            badge.configure(bg=bg)
                        else:
                            self._row_badges.pop((kind, item_id), None)
                    except Exception:  # noqa: BLE001
                        self._row_badges.pop((kind, item_id), None)
            except Exception:  # noqa: BLE001
                continue

    def _update_sel_hint(self) -> None:
        """显示"已选 N 个操作号 × M 个目标号"（底部那行，实时更新）。"""
        try:
            a = len(getattr(self, "_sel_acc_ids", set()))
            t = len(getattr(self, "_sel_tgt_ids", set()))
            total_a = len(getattr(self, "accounts", []) or [])
            total_t = len(getattr(self, "target_list", []) or [])
            self.sel_hint.configure(
                text=(f"已选：操作号 {a} 个 ｜ 目标号 {t} 个"
                      f"（库里共 {total_a} 个账号 / {total_t} 个目标；点一行可多选，再点取消）")
            )
        except Exception:  # noqa: BLE001
            pass

    # ---------- ★ 一键全选 / 取消全选（两个列表各管各的，互不清空）----------
    def _select_all_accounts(self) -> None:
        """把账号库里**当前列表**上的所有账号都选上。"""
        ids = [a.id for a in (getattr(self, "accounts", []) or [])]
        if not ids:
            self._flash("账号库是空的，先「＋ 登录新账号」", "err")
            return
        self._sel_acc_ids.update(ids)
        self._sel_acc_id = ids[0]      # 兼容旧的单选字段
        self._repaint_rows()
        self._update_sel_hint()
        self._refresh_list_scroll()
        self._flash(f"✔ 已全选账号库的 {len(ids)} 个账号（目标库的选择不动）", "ok")

    def _unselect_all_accounts(self) -> None:
        """清空账号库的选择（目标库的选择保持原样）。"""
        n = len(getattr(self, "_sel_acc_ids", set()))
        self._sel_acc_ids.clear()
        self._sel_acc_id = ""
        self._repaint_rows()
        self._update_sel_hint()
        self._flash(f"✔ 已取消全选：账号库清空（原来选了 {n} 个；目标库的选择没动）", "ok" if n else "")

    def _select_all_targets(self) -> None:
        """把目标库里**当前列表**上的所有目标都选上。"""
        ids = [t.id for t in (getattr(self, "target_list", []) or [])]
        if not ids:
            self._flash("目标库是空的，先「＋ 添加目标（含头像昵称）」", "err")
            return
        self._sel_tgt_ids.update(ids)
        self._sel_tgt_id = ids[0]      # 兼容旧的单选字段
        # 和"点一行目标"的表现一致：顺手把作品来源切到目标账号
        try:
            self.v_source.set("target")
            self.v_source_disp.set(SOURCE_LABELS["target"])
            self._sync_hint()
        except Exception:  # noqa: BLE001
            pass
        self._repaint_rows()
        self._update_sel_hint()
        self._refresh_list_scroll()
        self._flash(f"✔ 已全选目标库的 {len(ids)} 个目标（作品来源已切到「目标账号」；账号库的选择不动）", "ok")

    def _unselect_all_targets(self) -> None:
        """清空目标库的选择（账号库的选择保持原样）。"""
        n = len(getattr(self, "_sel_tgt_ids", set()))
        self._sel_tgt_ids.clear()
        self._sel_tgt_id = ""
        self._repaint_rows()
        self._update_sel_hint()
        self._flash(f"✔ 已取消全选：目标库清空（原来选了 {n} 个；账号库的选择没动）", "ok" if n else "")

    # ---------- ★ 解除「搜索不可用（502）」标记 ----------
    def _clear_search_flag(self) -> None:
        """把选中账号的「搜索不可用（502）」标记清掉（以后又能用它们做搜索类任务）。"""
        from douyin_auto.accounts_store import FLAG_SEARCH_BLOCKED, flag_label

        picked = self._selected_accounts()
        if not picked:
            one = self._selected_account()
            picked = [one] if one is not None else []
        if not picked:
            self._flash("先在账号库里选一个（或几个）账号", "err")
            return
        done: list[str] = []
        none: list[str] = []
        for acc in picked:
            try:
                if self.store.get_flag(acc.id, FLAG_SEARCH_BLOCKED) is None:
                    none.append(acc.display_name())
                    continue
                if self.store.clear_flag(acc.id, FLAG_SEARCH_BLOCKED):
                    done.append(acc.display_name())
            except Exception as exc:  # noqa: BLE001
                self._flash(f"✘ 解除失败：{exc}", "err")
        self._refresh_accounts()      # 重新画一遍，subtitle 里的 ⚠ 立刻消失
        self._update_sel_hint()
        if done:
            self.log.info("已手动解除「%s」标记：%s", flag_label(FLAG_SEARCH_BLOCKED), "、".join(done))
            self._flash(f"✔ 已解除「搜索不可用」标记：{'、'.join(done)}（现在可以正常搜索了）", "ok")
        elif none:
            self._flash(f"这些账号本来就没有「搜索不可用」标记：{'、'.join(none)}", "")
        else:
            self._flash("没有解除任何标记", "")

    # ---------- ★ v1.5.5（任务 21）：置顶 / 取消置顶 ----------
    def _rename_target(self, item=None) -> None:
        """★ v1.0.35（用户要求）：给目标账号**重命名**（只改显示用的昵称，不动抖音号/链接）。"""
        from tkinter import simpledialog

        t = item if item is not None else self._selected_target()
        if t is None:
            self._flash("先在目标库里点一个目标再重命名", "err")
            return
        if self.targets is None:
            self._flash("目标账号库没初始化", "err")
            return
        cur = str(getattr(t, "nickname", "") or "").strip() or t.display_name()
        try:
            new = simpledialog.askstring(
                "重命名目标账号",
                "给它起个名字（只改显示名，抖音号/链接不变）：",
                initialvalue=cur, parent=self.root,
            )
        except Exception as exc:  # noqa: BLE001
            self._flash(f"✘ 打开重命名窗口失败：{exc}", "err")
            return
        if new is None:
            return
        new = str(new).strip()
        if not new:
            self._flash("✘ 名字不能为空", "err")
            return
        try:
            ok, msg = self.targets.rename(t.id, new)
        except Exception as exc:  # noqa: BLE001
            self._flash(f"✘ 重命名失败：{exc}", "err")
            return
        self._refresh_targets()
        self._flash(("✔ " if ok else "✘ ") + str(msg), "ok" if ok else "err")
        if ok:
            self.log.info("目标已重命名：%s → %s（%s）", cur, new, t.id)

    def _target_row_menu(self, item, event=None) -> None:
        """★ v1.0.35：目标行右键菜单（重命名 / 复制抖音号 / 复制主页链接 / 置顶切换）。"""
        menu = tk.Menu(self.root, tearoff=0, bg=CARD2, fg=TEXT, font=FONT_S,
                       activebackground=LINE, activeforeground=TEXT)
        menu.add_command(label="✏ 重命名…", command=lambda t=item: self._rename_target(t))
        did = str(getattr(item, "douyin_id", "") or "").strip()
        url = str(getattr(item, "url", "") or "").strip()

        def _copy(text: str, what: str) -> None:
            try:
                self.root.clipboard_clear()
                self.root.clipboard_append(text)
                self._flash(f"已复制{what}：{text[:40]}", "ok")
            except Exception as exc:  # noqa: BLE001
                self._flash(f"✘ 复制失败：{exc}", "err")

        if did:
            menu.add_command(label="📋 复制抖音号", command=lambda: _copy(did, "抖音号"))
        if url:
            menu.add_command(label="🔗 复制主页链接", command=lambda: _copy(url, "主页链接"))
        menu.add_separator()
        menu.add_command(label=("📌 取消置顶" if bool(getattr(item, "pinned", False)) else "📌 置顶"),
                         command=lambda t=item: self._toggle_pin_target(t))
        try:
            if event is not None:
                menu.tk_popup(int(event.x_root), int(event.y_root))
            else:
                menu.tk_popup(int(self.root.winfo_pointerx()), int(self.root.winfo_pointery()))
        finally:
            try:
                menu.grab_release()
            except Exception:  # noqa: BLE001
                pass

    def _toggle_pin_target(self, item=None) -> None:
        """把一行目标**置顶 / 取消置顶**（置顶的排到最前面，跑任务时也优先它）。"""
        t = item if item is not None else self._selected_target()
        if t is None:
            self._flash("先在目标库里点一个目标再置顶", "err")
            return
        if self.targets is None:
            self._flash("目标账号库没初始化", "err")
            return
        want = not bool(getattr(t, "pinned", False))
        try:
            ok = self.targets.set_pinned(t.id, want)
        except Exception as exc:  # noqa: BLE001
            self._flash(f"✘ 置顶失败：{exc}", "err")
            return
        if not ok:
            self._flash("✘ 目标库里找不到这一条（可能刚被删掉）", "err")
            self._refresh_targets()
            return
        self._refresh_targets()
        name = t.display_name()
        if want:
            self._flash(f"📌 已置顶「{name}」：它现在排在最前面，跑任务时**优先**操作它", "ok")
            self.log.info("目标已置顶：%s（%s）", name, t.id)
        else:
            self._flash(f"已取消置顶「{name}」", "ok")
            self.log.info("已取消置顶：%s（%s）", name, t.id)

    # ---------- ★ v1.5.5（任务 20）：清除「需要验证码」提醒 ----------
    def _clear_captcha_flag(self, acc=None, confirm=None) -> None:
        """清掉账号的「需要验证码」提醒（只清这一个标记，其它标记/数据一动不动）。"""
        from douyin_auto.accounts_store import FLAG_NEED_CAPTCHA, flag_label

        picked = [acc] if acc is not None else (self._selected_accounts() or [])
        if not picked:
            one = self._selected_account()
            picked = [one] if one is not None else []
        if not picked:
            self._flash("先在账号库里选一个账号", "err")
            return
        done: list[str] = []
        none: list[str] = []
        for a in picked:
            try:
                if self.store.get_flag(a.id, FLAG_NEED_CAPTCHA) is None:
                    none.append(a.display_name())
                    continue
                cleared = False
                try:
                    cleared = bool(self.manager.clear_need_captcha(a.id))
                except Exception:  # noqa: BLE001
                    cleared = False
                if not cleared:
                    cleared = bool(self.store.clear_flag(a.id, FLAG_NEED_CAPTCHA))
                if cleared:
                    done.append(a.display_name())
                    # ★ v1.5.10：人工点「清除验证码提醒」= 处理完了 → 这个账号的滑块提醒也停掉
                    try:
                        self.manager.captcha_popup.stop(a.id, "标记已被清除", self.log)
                    except Exception:  # noqa: BLE001
                        pass
            except Exception as exc:  # noqa: BLE001
                self._flash(f"✘ 清除失败：{exc}", "err")
        self._refresh_accounts()
        self._update_sel_hint()
        if done:
            self.log.info("已清除「%s」提醒：%s", flag_label(FLAG_NEED_CAPTCHA), "、".join(done))
            self._flash(f"✔ 已清除验证码提醒：{'、'.join(done)}（现在可以正常用它跑任务）", "ok")
        elif none:
            self._flash(f"这些账号本来就没有「需要验证码」提醒：{'、'.join(none)}", "")
        else:
            self._flash("没有清除任何提醒", "")

    # ---------- ★ v1.0.15：清除「点赞收藏受限」提醒 ----------
    def _clear_like_blocked_flag(self, acc=None, confirm=None) -> None:
        """清掉账号的「⚠ 点赞收藏受限」提醒（只清这一个标记，其它标记/数据一动不动）。

        用户原话：「有的账号点赞超过上限会被抖音封禁；被封禁时希望操作账号库里那个账号
        有个小的点赞收藏被封禁的标识。」—— 这个按钮就是那个标识旁边的"清除"入口。
        """
        from douyin_auto.accounts_store import FLAG_LIKE_BLOCKED, flag_label

        picked = [acc] if acc is not None else (self._selected_accounts() or [])
        if not picked:
            one = self._selected_account()
            picked = [one] if one is not None else []
        if not picked:
            self._flash("先在账号库里选一个账号", "err")
            return
        done: list[str] = []
        none: list[str] = []
        for a in picked:
            try:
                if self.store.get_flag(a.id, FLAG_LIKE_BLOCKED) is None:
                    none.append(a.display_name())
                    continue
                cleared = False
                try:
                    cleared = bool(self.manager.clear_like_blocked(a.id))
                except Exception:  # noqa: BLE001
                    cleared = False
                if not cleared:
                    cleared = bool(self.store.clear_flag(a.id, FLAG_LIKE_BLOCKED))
                if cleared:
                    done.append(a.display_name())
                    # 顺手把"连续失败"计数清零（免得刚清掉又立刻被重新打上）
                    try:
                        from douyin_auto import video as _video

                        _video.reset_like_fail_streak()
                    except Exception:  # noqa: BLE001
                        pass
            except Exception as exc:  # noqa: BLE001
                self._flash(f"✘ 清除失败：{exc}", "err")
        self._refresh_accounts()
        self._update_sel_hint()
        if done:
            self.log.info("已清除「%s」提醒：%s", flag_label(FLAG_LIKE_BLOCKED), "、".join(done))
            self._flash(f"✔ 已清除点赞限制提醒：{'、'.join(done)}（下次跑任务会重新做点赞与收藏）", "ok")
        elif none:
            self._flash(f"这些账号本来就没有「点赞收藏受限」提醒：{'、'.join(none)}", "")
        else:
            self._flash("没有清除任何提醒", "")

    def _selected_accounts(self) -> list:
        ids = getattr(self, "_sel_acc_ids", set())
        return [a for a in self.accounts if a.id in ids]

    def _selected_targets(self) -> list:
        ids = getattr(self, "_sel_tgt_ids", set())
        return [t for t in getattr(self, "target_list", []) if t.id in ids]

    def _clear_selection(self) -> None:
        self._sel_acc_ids.clear()
        self._sel_tgt_ids.clear()
        self._sel_acc_id = ""
        self._sel_tgt_id = ""
        self._render_accounts()
        self._render_targets()
        self._update_sel_hint()

    def _refresh_accounts(self) -> None:
        self.accounts = self.store.list()
        self._acc_snapshot = [
            (a.id, a.display_name(), a.runs, a.avatar, tuple(sorted((a.flags or {}).keys()))) for a in self.accounts
        ]
        if self.accounts and not any(a.id == getattr(self, "_sel_acc_id", "") for a in self.accounts):
            self._sel_acc_id = self.accounts[0].id
        self._render_accounts()
        self._update_sel_hint()      # 底部「已选 / 库里共 N 个」跟着刷新

    def _render_accounts(self) -> None:
        for child in self.acc_box.winfo_children():
            child.destroy()
        if not self.accounts:
            tk.Label(self.acc_box, text="（还没有账号，点右边「＋ 登录新账号」）", bg=CARD, fg=MUTED,
                     font=FONT_S).pack(anchor="w")
        else:
            for i, a in enumerate(self.accounts, 1):
                self._acc_row(self.acc_box, a, "acc", i)
        # ★ v1.4.6：渲染完成后统一把滚轮绑到这一批新的子孙控件上（新行不绑就滚不动）
        if getattr(self, "acc_canvas", None) is not None:
            self._bind_wheel_recursive(self.acc_box, self.acc_canvas)

    def _refresh_targets(self) -> None:
        self.target_list = self.targets.list() if self.targets is not None else []
        self._tgt_snapshot = [(t.id, t.display_name(), t.runs, t.avatar) for t in self.target_list]
        if self.target_list and not any(t.id == getattr(self, "_sel_tgt_id", "") for t in self.target_list):
            self._sel_tgt_id = self.target_list[0].id
        self._render_targets()
        self._update_sel_hint()      # 底部「已选 / 库里共 N 个」跟着刷新

    def _render_targets(self) -> None:
        for child in self.tgt_box.winfo_children():
            child.destroy()
        if not self.target_list:
            tk.Label(self.tgt_box, text="（还没有目标账号，点右边「＋ 添加目标账号」填个抖音号/主页链接）",
                     bg=CARD, fg=MUTED, font=FONT_S).pack(anchor="w")
        else:
            for i, t in enumerate(self.target_list, 1):
                self._acc_row(self.tgt_box, t, "tgt", i)
        # ★ v1.4.6：同上，渲染完成后补绑滚轮
        if getattr(self, "tgt_canvas", None) is not None:
            self._bind_wheel_recursive(self.tgt_box, self.tgt_canvas)

    def _selected_account(self):
        """向后兼容：优先返回多选中的第一个（没有多选就退回旧的单选）。"""
        many = self._selected_accounts()
        if many:
            return many[0]
        return self._selected_account_one()

    def _selected_account_one(self):
        key = getattr(self, "_sel_acc_id", "")
        for a in self.accounts:
            if a.id == key:
                return a
        return self.accounts[0] if self.accounts else None

    def _selected_target(self):
        """向后兼容：优先返回多选中的第一个。"""
        many = self._selected_targets()
        if many:
            return many[0]
        return self._selected_target_one()

    def _selected_target_one(self):
        key = getattr(self, "_sel_tgt_id", "")
        for t in getattr(self, "target_list", []):
            if t.id == key:
                return t
        return self.target_list[0] if getattr(self, "target_list", []) else None

    def _refresh_presets(self, quiet: bool = False, keep: str = "") -> None:
        """刷新「任务预设」下拉（菜单按序号重建）。

        quiet=True 时用于后台自动同步：不弹提示，并尽量保留你当前选中的那一项。
        """
        try:
            items = self.presets.list()
        except Exception as exc:  # noqa: BLE001
            if not quiet:
                self._flash(f"读取预设失败：{exc}", "err")
            return
        menu = self.preset_menu["menu"]
        menu.delete(0, "end")
        if not items:
            self.v_preset.set("（还没有预设）")
            menu.add_command(label="（还没有预设）", command=lambda: self.v_preset.set("（还没有预设）"))
            if not quiet:
                self._flash("还没有预设：调好动作/条数/目标后点「💾 把当前配置存成预设」", "")
            return
        keys: list[str] = []
        for i, p in enumerate(items, 1):
            label = f"{i}. {p.name}"
            keys.append(p.name)
            menu.add_command(label=label, command=lambda v=label: self.v_preset.set(v))
        # 保留原来选中的（如果还在），否则选第 1 个
        want = ""
        if keep and "." in keep[:4]:
            want = keep.split(".", 1)[1].strip()
        if want and want in keys:
            self.v_preset.set(f"{keys.index(want) + 1}. {want}")
        else:
            self.v_preset.set(f"1. {items[0].name}")
        if not quiet:
            self._flash(f"已读取 {len(items)} 个预设（选一个点「▶ 运行预设」）", "ok")

    def _delete_preset(self) -> None:
        """删除下拉里选中的预设（二次确认）。"""
        from tkinter import messagebox

        label = (self.v_preset.get() or "").strip()
        if not label or label.startswith("（"):
            self._flash("先在下拉里选一个要删的预设", "err")
            return
        key = label.split(".", 1)[1].strip() if "." in label[:4] else label
        if not messagebox.askyesno("删除预设", f"删除预设「{key}」？\n（只删这条配置，不影响账号和数据）"):
            return
        ok, msg = self.presets.delete(key)
        self._preset_sig = None      # 让自动同步立刻生效
        self._refresh_presets(quiet=True)
        self._flash(("✔ " if ok else "✘ ") + msg, "ok" if ok else "err")

    def _run_preset(self) -> None:
        """运行下拉里选中的预设。"""
        label = (self.v_preset.get() or "").strip()
        if not label or label.startswith("（"):
            self._flash("先在左边选一个预设（没有的话先存一个）", "err")
            return
        key = label.split(".", 1)[1].strip() if "." in label[:4] else label
        # ★ v1.4.5：内置的「一键全自动」预设走**同一条**确认框 + 全自动通道
        #   （不能直接跑：这条预设必须每次都先弹确认框，避免误点）
        if key == AUTO_ALL_NAME or key.startswith("一键全自动"):
            self._run_all_auto()
            return
        ok, msg = self.presets.run(key, self.manager, self.store, self.targets, self.log)
        self._flash(("✔ " if ok else "✘ ") + msg, "ok" if ok else "err")

    def _save_preset_from_form(self) -> None:
        """把控制台当前的勾选（动作/条数/顺序/目标）存成一条预设。"""
        from tkinter import simpledialog

        name = simpledialog.askstring("存成预设", "给这条预设起个名字（以后可以直接运行它）：")
        if not name:
            return
        acts: list[str] = []
        if self.v_like.get():
            acts.append("like")
        if self.v_collect.get():
            acts.append("collect")
        if self.v_comment.get():
            acts.append("comment")
        # 目标集合：作品来源=目标账号 → 用**所有选中目标**的序号；=指定抖音号 → 用输入框里的号；否则 all
        tgt = "all"
        try:
            source = self.v_source.get()
            if source == "target":
                picked = self._selected_targets()
                if not picked:
                    one = self._selected_target()
                    picked = [one] if one else []
                idxs = [str(i) for i, x in enumerate(self.target_list, 1) if x in picked]
                tgt = ",".join(idxs) if idxs else "all"
            elif source == "search":
                tgt = (self.v_target.get() or "").strip() or "all"
        except Exception:  # noqa: BLE001
            tgt = "all"
        try:
            count = int(str(self.v_count.get()).strip() or "1")
        except Exception:  # noqa: BLE001
            count = 1
        try:
            par_n = int(str(self.v_par.get()).strip() or "3")
        except Exception:  # noqa: BLE001
            par_n = 3
        p = Preset(
            name=name.strip(),
            accounts="all",
            targets=tgt,
            actions=acts,
            count=max(1, count),
            mode=("parallel" if self.v_parallel.get() else "sequential"),
            max_parallel=max(1, par_n),
        )
        ok, msg = self.presets.save(p)
        self._refresh_presets()
        self._flash(("✔ " if ok else "✘ ") + msg, "ok" if ok else "err")

    def _add_target(self, quick: bool = False) -> None:
        from tkinter import simpledialog

        tip = ("填抖音号就行（直接记下来，不抓头像昵称；可以一次填多个，用逗号分隔）：" if quick
               else "填对方的抖音号 / 主页链接 / 短链 / 作品链接（会去搜一下，把昵称和头像也记下来）：")
        q = simpledialog.askstring("只记抖音号" if quick else "添加目标账号（含头像昵称）", tip)
        if not q:
            return
        if quick:
            import re as _re

            parts = [x.strip() for x in _re.split(r"[,，、;；\n]+", q) if x.strip()]
            done = []
            for one in parts:
                t = self.targets.add(nickname=one, url="", douyin_id=one)
                done.append(t.display_name())
            self._refresh_targets()
            self._flash("✔ 已记下 " + str(len(done)) + " 个目标（只记抖音号）：" + "、".join(done), "ok")
            return
        ok, msg = self.api_add_target(q)
        self._flash(("✔ " if ok else "✘ ") + msg, "ok" if ok else "err")

    def api_add_target(self, query: str):
        acc = self._selected_account()
        if acc is None:
            return False, "先登录一个账号（要用它去搜索目标）"
        return self.manager.start(
            account_id=acc.id, actions=["like"], max_videos=1, source="search",
            dry_run=True, mode="add_target", target_query=query,
        )

    def _delete_target(self, confirm=None) -> None:
        """删除目标库记录（★ v1.5.3：支持**多选批量删除**）。

        用户要求：多选（self._sel_tgt_ids）之后点删除，要弹确认框列出数量与前几个昵称，
        确认后**逐个删除、刷新列表、计数归零**，最后提示「已删除 N 个目标」。

        - 只删目标库记录（targets_store.delete / data/targets.json），
          **不动账号库**、不动其它数据；
        - 只选了一个时，还是老样子：一句话确认删一个；
        - confirm 可注入（单测里塞一个假的确认函数，不用真弹窗）。
        """
        picked = self._selected_targets()
        if not picked:
            one = self._selected_target()
            picked = [one] if one is not None else []
        if not picked:
            self._flash("先在目标库里选一个（或几个）目标再点删除", "err")
            return
        ask = confirm if callable(confirm) else messagebox.askyesno

        if len(picked) == 1:
            t = picked[0]
            if not ask("删除目标账号", f"从目标库删掉「{t.display_name()}」？（只删记录）"):
                return
        else:
            names = "、".join(t.display_name() for t in picked[:3])
            more = "…" if len(picked) > 3 else ""
            if not ask(
                "批量删除目标账号",
                f"确定删除选中的 {len(picked)} 个目标账号？{names}{more}\n（只删目标库记录，不动账号库和其它数据）",
            ):
                return

        done: list[str] = []
        failed: list[str] = []
        for t in picked:
            try:
                ok, msg = self.targets.delete(t.id)
            except Exception as exc:  # noqa: BLE001
                ok, msg = False, str(exc)
            if ok:
                done.append(t.display_name())
            else:
                failed.append(f"{t.display_name()}（{msg}）")

        # 删完把选择清空 → 「已选 N 个」计数归零（多选/单选两种状态都清）
        self._sel_tgt_ids.clear()
        self._sel_tgt_id = ""
        self._refresh_targets()
        self._repaint_rows()
        self._update_sel_hint()
        try:
            self._refresh_list_scroll()
        except Exception:  # noqa: BLE001
            pass

        if done:
            self.log.info("已删除 %d 个目标账号：%s", len(done), "、".join(done))
            self._flash(f"✔ 已删除 {len(done)} 个目标（只删目标库记录，账号库没动）"
                        + (f"；{len(failed)} 个没删掉：{'、'.join(failed)}" if failed else ""), "ok")
        else:
            self._flash("✘ 一个都没删掉：" + "；".join(failed), "err")

    def _clear_avatar(self) -> None:
        """兼容旧调用（现在头像是每行一个，不需要单独的大头像框了）。"""
        return

    def _login_new(self) -> None:
        if self.manager.state.running:
            self._flash("✘ 有任务在跑，先停止再登录新账号", "err")
            return
        if not messagebox.askyesno("登录新账号", "会打开 Chrome 让你扫码登录，确定吗？"):
            return
        self._show_tab("console")
        ok, msg = self.manager.start(
            account_id="", actions=["like"], max_videos=1, source="profile", dry_run=False, mode="login"
        )
        if not ok:
            self._flash("✘ " + msg, "err")
            return
        self._flash("✔ 已经打开 Chrome，请用抖音 App 扫码（登录成功后这里会提示）", "ok")
        self.root.after(1500, self._refresh_accounts)

    # ---------- ★ v1.5.4：一键重新登录（刷新这个账号的登录态） ----------
    def _relogin_account(self, acc=None) -> None:
        """对**已有的**账号走一次 mode="login"：打开二维码窗口，扫码成功后自动清掉「登录已失效」。"""
        if acc is None:
            acc = self._selected_account()
        if acc is None:
            self._flash("✘ 先在左边选一个账号", "err")
            return
        if self.manager.state.running:
            self._flash("✘ 有任务在跑，先点「停止运行」再重新登录", "err")
            return
        try:
            expired = bool(acc.is_login_expired())
        except Exception:  # noqa: BLE001
            expired = False
        tip = (
            f"账号「{acc.display_name()}」的登录态已失效，现在打开二维码窗口重新扫码？"
            if expired else
            f"给账号「{acc.display_name()}」重新扫码登录（刷新登录态）？"
        )
        if not messagebox.askyesno("🔑 重新登录", tip + "\n\n会打开这个账号自己的 Chrome 窗口，用抖音 App 扫码即可。"):
            return
        self._show_tab("console")
        try:
            ok, msg = self.manager.relogin(acc.id)
        except Exception as exc:  # noqa: BLE001
            self._flash(f"✘ 重新登录失败：{exc}", "err")
            return
        if not ok:
            self._flash("✘ " + msg, "err")
            return
        self._flash(
            f"✔ 已打开「{acc.display_name()}」的二维码窗口：请用抖音 App 扫码，"
            "扫码成功后「⚠ 登录已失效」会自动消失",
            "ok",
        )
        self.root.after(1500, self._refresh_accounts)

    def _identify(self) -> None:
        acc = self._selected_account()
        if acc is None:
            return
        ok, msg = self.manager.start(
            account_id=acc.id, actions=["like"], max_videos=1, source="profile",
            dry_run=True, mode="identify",
        )
        self._flash(("✔ " if ok else "✘ ") + (msg if not ok else f"正在识别「{acc.display_name()}」的昵称，十几秒后自动更新"), "ok" if ok else "err")

    def _browse(self) -> None:
        acc = self._selected_account()
        if acc is None:
            self._flash("✘ 先在左边选一个账号", "err")
            return
        source = self.v_source.get()
        target = self.v_target.get().strip()
        ok, msg = self.manager.start(
            account_id=acc.id,
            actions=[],
            max_videos=1,
            source=source if source != "search" or target else "profile",
            dry_run=True,
            target_query=target,
            kind="browse",
            stay_seconds=int(self.v_stay.get() or 60),
            scroll=True,
        )
        self._flash(("✔ " if ok else "✘ ") + msg, "ok" if ok else "err")

    def _rename(self) -> None:
        acc = self._selected_account()
        if acc is None:
            return
        from tkinter import simpledialog

        name = simpledialog.askstring("重命名", "给这个账号起个便于识别的名字：", initialvalue=acc.display_name())
        if not name:
            return
        self.store.update_identity(acc.id, name, acc.sec_uid or "")
        self._refresh_accounts()
        self._flash(f"✔ 已改名为「{name}」", "ok")

    def _delete_account(self) -> None:
        acc = self._selected_account()
        if acc is None:
            return
        if not messagebox.askyesno("删除账号", f"删除「{acc.display_name()}」的全部数据（登录态 + 处理记录）？\n不可恢复。"):
            return
        ok, msg = self.store.delete(acc.id)
        self._refresh_accounts()
        self._flash(("✔ " if ok else "✘ ") + msg, "ok" if ok else "err")

    def _resolve_target_query(self) -> tuple[str, str]:
        """按当前"作品来源"算出 (source, target_query)。

        ★ v1.5.1（P0 修复）：选「目标账号（从上面的目标库选）」时必须**原样返回 "target"**。

        旧代码在这里就把 target 归一化成了 ("search", 第一个目标的链接/昵称)，
        而 _run() 里判断目标集合写的是 `if source == "target":` —— 这个分支永远不成立，
        于是走了 else 的 `tgt_list = [{"source": "search", "query": target}]`，
        **不管用户在目标库里选了多少个，都只会跑第一个**。
        这正是用户报的「选了很多目标账号，软件只对一个目标执行」的根因。

        现在 target 的真实展开交给 _run() → expand_target_selection()，
        这里只负责返回来源；"target" 的 query 由多选列表决定，所以返回空串。
        """
        source = self.v_source.get()
        if source == "target":
            return "target", ""
        return source, self.v_target.get().strip()

    def _run(self) -> None:
        acc = self._selected_account()
        source, target = self._resolve_target_query()
        if acc is None:
            self._flash("✘ 先在左边选一个账号", "err")
            return
        if source == "search" and not target:
            self._flash("✘ 作品来源选了「指定抖音号/主页链接」，请填上目标", "err")
            return
        if self.v_parallel.get() and len(self.accounts) < 2:
            self._flash("⚠️ 并行模式需要先有多个账号；现在只有一个，会照常单个跑", "")
        actions = [n for n, v in (("like", self.v_like), ("collect", self.v_collect), ("comment", self.v_comment)) if v.get()]
        if not actions:
            self._flash("✘ 至少勾一个动作（点赞/收藏/评论）", "err")
            return
        self.cfg.actions.like = self.v_like.get()
        self.cfg.actions.collect = self.v_collect.get()
        self.cfg.actions.comment = self.v_comment.get()
        # 完播开关写进 config.yaml（跟着项目走，重启也记住）
        try:
            self.cfg.write_values(
                {
                    "actions.watch_full": bool(self.v_watch_full.get()),
                    "actions.watch_full_mute": bool(self.v_watch_mute.get()),
                }
            )
            self.cfg = Config.load(self.cfg.source_path)
            self.manager.cfg = self.cfg
        except Exception as exc:  # noqa: BLE001
            self.log.debug("写完播设置失败：%s", exc)
        # ★ 多选 + 并行：选中的多个操作号 × 多个目标号（并行时**每个号一个独立窗口**）
        picked = self._selected_accounts() or ([acc] if acc is not None else [])
        if not picked:
            self._flash("✘ 先在左边选中至少一个操作号（点行可多选）", "err")
            return
        tgt_list: list[dict] = []
        new_works = bool(self.v_new_works.get())
        if new_works:
            # ★ v1.0.9：「只盯新作品（最近 N 小时）」= 一个操作号轮流盯**多个目标**（round-robin）
            #   → 目标来自「目标账号库」的多选；没选就退回上面填的抖音号/主页链接。
            sel_t = self._selected_targets()
            if not sel_t:
                one_t = self._selected_target()
                sel_t = [one_t] if one_t else []
            if sel_t:
                tgt_list, skipped = expand_target_selection("target", "", sel_t)
                if skipped:
                    self._flash(f"⚠ 有 {len(skipped)} 个目标既没有抖音号也没有链接和昵称，已跳过：{skipped[:3]}", "")
            elif source == "search" and target:
                tgt_list = [{"source": "search", "query": target}]
            if not tgt_list:
                self._flash(
                    "✘ 「只盯新作品」要先选目标：在左边「目标账号库」里点行可多选（会轮流盯），"
                    "或在下面填一个目标抖音号 / 主页链接",
                    "err",
                )
                return
            self._save_new_works_hours(quiet=True)
            self._save_new_works_minutes(quiet=True)
            self._save_new_browse_minutes(quiet=True)     # ★ v1.0.14：推荐页浏览时长
            try:
                self._save_new_works_check_count(quiet=True)   # ★ v1.0.19：一次检测 N 个
            except Exception as exc:  # noqa: BLE001
                self.log.debug("保存检测条数失败（忽略）：%s", exc)
            self.log.info(
                "新作品监测（推荐四连）：目标 %d 个（轮流盯）→ %s｜小时阈值=%s｜"
                "检测条数=每个目标 %s 条作品｜**一次检测 %s 个**（从最新开始）｜"
                "推荐页浏览=%s 分钟（每 30 秒滑一个）｜四连=推荐→点赞→收藏→评论"
                "（「养号监测」= 它的别名）",
                len(tgt_list), "、".join(str(x.get("query") or "") for x in tgt_list),
                _fmt_new_works_hours(getattr(self.cfg.actions, "new_works_max_age_hours", 2.0)),
                getattr(self.cfg.actions, "new_works_scan_count_value", lambda: 3)(),
                getattr(self.cfg.actions, "new_works_check_count_value", lambda: 1)(),
                _fmt_new_browse_minutes(self.cfg),
            )
        elif source == "target":
            # ★ v1.5.1（P0 修复）：把**选中的每个目标**都展开，不再只取第一个
            sel_t = self._selected_targets()
            if not sel_t:
                one_t = self._selected_target()
                sel_t = [one_t] if one_t else []
            tgt_list, skipped = expand_target_selection("target", "", sel_t)
            if not tgt_list:
                self._flash("✘ 没选中可用的目标账号（在左边「目标账号库」里点行可多选）", "err")
                return
            if skipped:
                self._flash(f"⚠ 有 {len(skipped)} 个目标既没有抖音号也没有链接和昵称，已跳过：{skipped[:3]}", "")
            # 日志里把这次到底要跑哪几个目标写清楚（事后对账用）
            self.log.info(
                "本次目标来源=目标账号库（多选）：共 %d 个目标 → %s",
                len(tgt_list), "、".join(str(x.get("query") or "") for x in tgt_list),
            )
        else:
            tgt_list, _skipped = expand_target_selection(source, target, [])
            self.log.info("本次目标来源=%s：共 %d 个目标 → %s", source, len(tgt_list), target or "（关注流）")

        parallel = bool(self.v_parallel.get())
        max_par = max(1, int(self.v_par.get() or 3))
        ok, msg = self.manager.start_batch(
            account_ids=[a.id for a in picked],
            targets=tgt_list,
            actions=actions,
            max_videos=int(self.v_count.get() or 5),
            dry_run=self.v_dry.get(),
            parallel=parallel,
            max_parallel=max_par,
            order="account",      # 一个号把目标依次做完，再换下一个号
            kind="new_works" if new_works else "task",   # ★ v1.0.6：只盯今天的新作品
        )
        if ok and parallel:
            msg += f"（并行：每个号一个独立窗口，最多同时 {max_par} 个）"
        self._flash(("✔ " if ok else "✘ ") + msg, "ok" if ok else "err")

    # ============================================================
    #  ★ v1.4.5「🚀 一键全自动」：账号库全部账号 × 目标库全部目标
    #     每个目标做「点赞+收藏+评论」（评论=AI 按标题选分类→同类素材随机），
    #     每个任务（一个号做完一个目标）后回大厅浏览 15~20 分钟，全程省内存模式。
    #     点按钮 → 先弹确认框（写清楚要干什么）→ 写配置 → 并行 start_batch。
    #  ★ v1.4.6：每个目标处理几条作品由旁边的输入框决定（actions.auto_all_count，默认 3）。
    # ============================================================
    def _monitor_options_file(self) -> Path:
        """养号监测面板上次填的参数（记在 data/monitor_options.json，重启后还记得）。"""
        try:
            return self.cfg.abspath("data/monitor_options.json")
        except Exception:  # noqa: BLE001
            return Path("data/monitor_options.json")

    def _monitor_saved_options(self) -> dict:
        """面板参数：先读上次存的文件，没有就退回「监测记录」里最后一次盯过的对象。

        （这样即使目标库是空的，打开面板也已经填好上次的目标，直接点开始就行）
        """
        data: dict = {}
        try:
            p = self._monitor_options_file()
            if p.exists():
                raw = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    data = raw
        except Exception:  # noqa: BLE001
            pass
        if not data.get("target_query"):
            try:
                from douyin_auto.monitor import all_entries

                items = all_entries(self.cfg)
                if items:
                    last = items[-1]
                    data.setdefault("account_id", str(last.get("account_id") or ""))
                    data["target_query"] = str(last.get("target_query") or "")
            except Exception:  # noqa: BLE001
                pass
        return data

    def _save_monitor_options(self) -> None:
        """把面板上的参数存下来（下次打开面板还是上次填的）。"""
        try:
            data = {
                "account_id": self.mv_mon_account.get() if hasattr(self, "mv_mon_account") else "",
                "target_query": self.mv_mon_target.get() if hasattr(self, "mv_mon_target") else "",
                "browse_min": self.mv_mon_browse_min.get(),
                "browse_max": self.mv_mon_browse_max.get(),
                "lobby_min": self.mv_mon_lobby_min.get(),
                "lobby_max": self.mv_mon_lobby_max.get(),
                "browse_limit": self.mv_mon_browse_limit.get(),
                "check_interval": self.mv_mon_check.get(),
                "stop_mode": self.mv_mon_stop_mode.get(),
                "duration": self.mv_mon_duration.get(),
            }
            p = self._monitor_options_file()
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception as exc:  # noqa: BLE001
            self.log.debug("保存养号监测面板参数失败：%s", exc)

    # ---------- ★ v1.0.14：「养号监测」入口已合并 ----------
    def _open_monitor_panel(self) -> None:
        """★ v1.0.14（用户要求）：**「养号监测」独立入口已移除**。

        它并入「新作品监测（推荐四连）」= 同一个引擎，所以这里不再开面板，
        只弹一句说明 + 把用户指到那一个入口上。「养号监测」四个字**保留为别名**
        （智能体 / 文档里说「养号监测」= 跑同一个引擎，`douyin_auto.monitor` 的
        配置项与旧状态文件也照旧读，一个都不删）。

        为什么还留着这个方法名：老的自动化脚本 / 快捷语句可能还在调它，
        留着它只弹说明，不会让老脚本炸掉。
        """
        from tkinter import messagebox

        text = (
            "「养号监测」已经**并入「新作品监测（推荐四连）」**了（v1.0.14 起它们是同一个引擎）。\n\n"
            "请用控制台里那个勾选框：**新作品监测（推荐四连）**\n"
            "  · 作品够新 → 四连：推荐（按 P 一次）→ 点赞 → 收藏 → 评论；\n"
            "  · 每个作品的四连做完 → **回推荐页浏览**（每 30 秒滑一个）；\n"
            "  · 目标作品之间 → **用播放器右侧的上/下箭头每 30 秒切下一个作品**；\n"
            "  · 一轮结束 → **先回推荐页**（?recommend=1，会校验不是「精选」）→ 再浏览 → 再检测；\n"
            "  · 多个目标轮流盯；多个操作号并行时**每个号一个独立窗口**。\n\n"
            "「养号监测」这个说法保留为**别名**（智能体里说「养号监测」也是跑这个引擎）。"
        )
        try:
            messagebox.showinfo("新作品监测（推荐四连）", text, parent=self.root)
        except Exception:  # noqa: BLE001
            try:
                self._flash("「养号监测」已并入「新作品监测（推荐四连）」（同一个引擎，用那个勾选框）", "ok")
            except Exception:  # noqa: BLE001
                pass
        try:
            self.log.info("「养号监测」入口已合并 → 用「新作品监测（推荐四连）」那一个入口（别名保留）")
        except Exception:  # noqa: BLE001
            pass

    def _legacy_monitor_panel(self) -> None:
        """（老版本的面板实现，v1.0.14 起**不再从界面进入**；留在这里只为兼容老脚本的调用栈）。"""
        from tkinter import ttk

        if getattr(self, "mon_win", None) is not None:
            try:
                if self.mon_win.winfo_exists():
                    self.mon_win.lift()
                    self.mon_win.focus_force()
                    self._update_monitor_status()
                    return
            except Exception:  # noqa: BLE001
                pass

        win = tk.Toplevel(self.root)
        self.mon_win = win
        win.title("🌱 养号监测（新作品自动三连）")
        win.configure(bg=BG)
        win.geometry("740x600")
        win.minsize(680, 520)
        win.transient(self.root)
        # ★ 先把"上次盯过的对象"取出来：目标库空的时候，面板也要能直接开始（预填上次的目标）
        _saved = self._monitor_saved_options()
        # ★ v1.4.8「每轮最多浏览 N 条」的默认值 = config.yaml 的 monitor.browse_limit（默认 5；0/空=不限）
        try:
            _mon_cfg_limit = int(getattr(getattr(self.cfg, "monitor", None), "browse_limit", 5) or 0)
        except Exception:  # noqa: BLE001
            _mon_cfg_limit = 5
        if _mon_cfg_limit < 0:
            _mon_cfg_limit = 5

        head = tk.Frame(win, bg=BG)
        head.pack(fill="x", padx=14, pady=(12, 4))
        tk.Label(head, text="🌱 养号监测（新作品自动三连）", bg=BG, fg=TEXT,
                 font=("Microsoft YaHei UI", 12, "bold")).pack(side="left")

        # ★ v1.4.9：第一行加一句最短用法提示（新用户一进来就知道要干嘛）
        tk.Label(win, text="用法：选一个「操作号」+ 一个「目标」→ 点下面的开始；"
                           "盯到新作品就自动点赞 + 收藏 + 评论（顶部栏「🌱 养号监测」也是这个面板）",
                 bg=BG, fg=MUTED, font=FONT_S, anchor="w", justify="left", wraplength=700,
                 ).pack(fill="x", padx=14, pady=(0, 2))
        tk.Label(
            win,
            text="　浏览目标作品 → 退回大厅浏览 → 定时查有没有新作品；有就对最新那条点赞收藏评论",
            bg=BG, fg=MUTED, font=FONT_S,
        ).pack(fill="x", padx=14, pady=(0, 4))

        body = tk.Frame(win, bg=CARD)
        body.pack(fill="both", expand=True, padx=14, pady=(4, 10))

        def _row(no: int) -> tk.Frame:
            f = tk.Frame(body, bg=CARD)
            f.pack(fill="x", padx=12, pady=(10 if no == 1 else 6, 0))
            return f

        # ---- ① 操作号 ----
        r1 = _row(1)
        tk.Label(r1, text="操作号（干活的号）", bg=CARD, fg=MUTED, font=FONT_S, width=18, anchor="w").pack(side="left")
        accs = list(getattr(self, "accounts", []) or self.store.list())
        acc_labels = [f"{i}. {a.display_name()}" for i, a in enumerate(accs, 1)]
        self.mv_mon_account = tk.StringVar(value=acc_labels[0] if acc_labels else "（账号库是空的）")
        cb_a = ttk.Combobox(r1, textvariable=self.mv_mon_account, values=acc_labels, state="readonly", width=42)
        cb_a.pack(side="left", padx=6)
        acc_by_label = {f"{i}. {a.display_name()}": a for i, a in enumerate(accs, 1)}
        sel_acc = self._selected_account()
        if sel_acc is not None:
            for lab, a in acc_by_label.items():
                if a.id == sel_acc.id:
                    self.mv_mon_account.set(lab)
                    break

        # ---- ② 目标账号 ----
        r2 = _row(2)
        tk.Label(r2, text="目标账号（盯谁）", bg=CARD, fg=MUTED, font=FONT_S, width=18, anchor="w").pack(side="left")
        tgts = list(getattr(self, "targets", None).list() if self.targets is not None else [])
        tgt_vals = []
        for i, t in enumerate(tgts, 1):
            tgt_vals.append(f"{i}. {t.nickname or t.douyin_id or t.display_name()}")
        tgt_by_label = {f"{i}. {t.nickname or t.douyin_id or t.display_name()}": t for i, t in enumerate(tgts, 1)}
        _saved_tq = str(_saved.get("target_query") or "").strip()
        _pre_target = ""
        if _saved_tq:
            hit = next((lab for lab, t in tgt_by_label.items()
                        if _saved_tq in (t.url or "", t.douyin_id or "", t.display_name())), "")
            _pre_target = hit or _saved_tq
        self.mv_mon_target = tk.StringVar(value=_pre_target or (tgt_vals[0] if tgt_vals else ""))
        cb_t = ttk.Combobox(r2, textvariable=self.mv_mon_target, values=tgt_vals, width=42)
        cb_t.pack(side="left", padx=6)
        sel_tgt = self._selected_target()
        if sel_tgt is not None:
            for lab, t in tgt_by_label.items():
                if t.id == sel_tgt.id:
                    self.mv_mon_target.set(lab)
                    break
        tk.Label(r2, text="也可以直接手打抖音号/链接", bg=CARD, fg=MUTED, font=FONT_S).pack(side="left", padx=(4, 0))

        # ---- ③ 分钟数 ----
        r3 = _row(3)
        tk.Label(r3, text="浏览作品（分钟）", bg=CARD, fg=MUTED, font=FONT_S, width=18, anchor="w").pack(side="left")
        self.mv_mon_browse_min = tk.StringVar(value="3")
        self.mv_mon_browse_max = tk.StringVar(value="3")
        tk.Spinbox(r3, from_=0.5, to=120, increment=0.5, width=5, textvariable=self.mv_mon_browse_min,
                   bg=CARD2, fg=TEXT, relief="flat", buttonbackground=CARD2, font=FONT_S).pack(side="left", padx=(0, 4))
        tk.Label(r3, text="~", bg=CARD, fg=MUTED, font=FONT_S).pack(side="left")
        tk.Spinbox(r3, from_=0.5, to=120, increment=0.5, width=5, textvariable=self.mv_mon_browse_max,
                   bg=CARD2, fg=TEXT, relief="flat", buttonbackground=CARD2, font=FONT_S).pack(side="left", padx=(4, 0))
        tk.Label(r3, text="每条作品停留这么久（随机区间，可填一样）", bg=CARD, fg=MUTED,
                 font=FONT_S).pack(side="left", padx=(10, 0))

        r4 = _row(4)
        tk.Label(r4, text="大厅浏览（分钟）", bg=CARD, fg=MUTED, font=FONT_S, width=18, anchor="w").pack(side="left")
        self.mv_mon_lobby_min = tk.StringVar(value="2")
        self.mv_mon_lobby_max = tk.StringVar(value="2")
        tk.Spinbox(r4, from_=0.5, to=120, increment=0.5, width=5, textvariable=self.mv_mon_lobby_min,
                   bg=CARD2, fg=TEXT, relief="flat", buttonbackground=CARD2, font=FONT_S).pack(side="left", padx=(0, 4))
        tk.Label(r4, text="~", bg=CARD, fg=MUTED, font=FONT_S).pack(side="left")
        tk.Spinbox(r4, from_=0.5, to=120, increment=0.5, width=5, textvariable=self.mv_mon_lobby_max,
                   bg=CARD2, fg=TEXT, relief="flat", buttonbackground=CARD2, font=FONT_S).pack(side="left", padx=(4, 0))
        tk.Label(r4, text="浏览完作品回大厅滑这么久（随机区间）", bg=CARD, fg=MUTED,
                 font=FONT_S).pack(side="left", padx=(10, 0))

        r5 = _row(5)
        tk.Label(r5, text="每轮最多浏览 N 条", bg=CARD, fg=MUTED, font=FONT_S, width=18, anchor="w").pack(side="left")
        self.mv_mon_browse_limit = tk.StringVar(value=str(_mon_cfg_limit))
        tk.Spinbox(r5, from_=0, to=999, increment=1, width=5, textvariable=self.mv_mon_browse_limit,
                   bg=CARD2, fg=TEXT, relief="flat", buttonbackground=CARD2, font=FONT_S).pack(side="left", padx=(0, 6))
        tk.Label(r5, text="条（0 = 不限）。只看最新/最上面这几条，30 分钟一轮才查得勤", bg=CARD, fg=MUTED,
                 font=FONT_S).pack(side="left", padx=(4, 0))

        r6 = _row(6)
        tk.Label(r6, text="检测间隔（分钟）", bg=CARD, fg=MUTED, font=FONT_S, width=18, anchor="w").pack(side="left")
        self.mv_mon_check = tk.StringVar(value="30")
        tk.Spinbox(r6, from_=1, to=720, increment=5, width=5, textvariable=self.mv_mon_check,
                   bg=CARD2, fg=TEXT, relief="flat", buttonbackground=CARD2, font=FONT_S).pack(side="left", padx=(0, 6))
        tk.Label(r6, text="每隔这么久查一次「目标有没有发新作品」（默认 30 分钟）", bg=CARD, fg=MUTED,
                 font=FONT_S).pack(side="left", padx=(4, 0))

        r7 = _row(7)
        tk.Label(r7, text="停止方式", bg=CARD, fg=MUTED, font=FONT_S, width=18, anchor="w").pack(side="left")
        self.mv_mon_stop_mode = tk.StringVar(value="manual")
        tk.Radiobutton(r7, text="手动停止（一直跑到我点停止）", value="manual", variable=self.mv_mon_stop_mode,
                       command=self._mon_stop_mode_changed, bg=CARD, fg=TEXT, font=FONT_S, selectcolor=CARD2,
                       activebackground=CARD, activeforeground=TEXT, relief="flat",
                       highlightthickness=0).pack(side="left")
        tk.Radiobutton(r7, text="定时停止，跑", value="timed", variable=self.mv_mon_stop_mode,
                       command=self._mon_stop_mode_changed, bg=CARD, fg=TEXT, font=FONT_S, selectcolor=CARD2,
                       activebackground=CARD, activeforeground=TEXT, relief="flat",
                       highlightthickness=0).pack(side="left", padx=(10, 2))
        self.mv_mon_duration = tk.StringVar(value="60")
        self.sp_mon_duration = tk.Spinbox(r7, from_=1, to=2880, increment=10, width=6,
                                          textvariable=self.mv_mon_duration, bg=CARD2, fg=TEXT, relief="flat",
                                          buttonbackground=CARD2, font=FONT_S)
        self.sp_mon_duration.pack(side="left")
        tk.Label(r7, text="分钟", bg=CARD, fg=MUTED, font=FONT_S).pack(side="left", padx=(4, 0))

        # ---- ⑧ 按钮 ----
        r8 = tk.Frame(body, bg=CARD)
        r8.pack(fill="x", padx=12, pady=(14, 4))
        self.btn_mon_start = tk.Button(
            r8, text="▶ 开始监测", command=self._start_monitor, bg=ACCENT, fg="#ffffff",
            font=("Microsoft YaHei UI", 10, "bold"), relief="flat", activebackground="#ff5c8a",
            activeforeground="#ffffff", padx=16, pady=7, cursor="hand2",
        )
        self.btn_mon_start.pack(side="left")
        self.btn_mon_stop = tk.Button(
            r8, text="⏹ 停止", command=self._stop_monitor, bg=CARD2, fg=TEXT, font=FONT_S,
            relief="flat", activebackground=LINE, activeforeground=TEXT, padx=16, pady=7, cursor="hand2",
        )
        self.btn_mon_stop.pack(side="left", padx=(8, 0))
        tk.Label(r8, text="（想彻底停就点它；长等待也是秒级中断）", bg=CARD, fg=MUTED,
                 font=FONT_S).pack(side="left", padx=(10, 0))

        # ---- ⑨ 状态行 ----
        self.mon_status_var = tk.StringVar(value="（没有在监测）")
        tk.Label(body, textvariable=self.mon_status_var, bg=CARD, fg=OK, font=FONT_S, anchor="w",
                 justify="left", wraplength=650).pack(fill="x", padx=12, pady=(6, 0))
        self.mon_last_var = tk.StringVar(value="")
        tk.Label(body, textvariable=self.mon_last_var, bg=CARD, fg=MUTED, font=FONT_S, anchor="w",
                 justify="left", wraplength=650).pack(fill="x", padx=12, pady=(2, 0))

        # ---- ⑨ 记录（重启后接着监测的凭据）----
        r9 = tk.Frame(body, bg=CARD)
        r9.pack(fill="x", padx=12, pady=(10, 2))
        tk.Label(r9, text="监测记录（重启后按这些接着监测）", bg=CARD, fg=MUTED,
                 font=FONT_S).pack(side="left")
        tk.Button(r9, text="⟳ 刷新记录", command=self._refresh_monitor_history, bg=CARD2, fg=TEXT,
                  font=FONT_S, relief="flat", padx=10, pady=4, cursor="hand2").pack(side="left", padx=(8, 0))
        tk.Button(r9, text="▶ 继续上次的监测", command=self._resume_monitor, bg=CARD2, fg=TEXT,
                  font=FONT_S, relief="flat", padx=10, pady=4, cursor="hand2").pack(side="left", padx=(6, 0))
        self.mon_hist_var = tk.StringVar(value="")
        tk.Label(body, textvariable=self.mon_hist_var, bg=CARD, fg=MUTED, font=FONT_S, anchor="w",
                 justify="left", wraplength=650).pack(fill="x", padx=12, pady=(2, 10))

        # ---- 回填上次填过的参数 ----
        saved = _saved
        try:
            if saved.get("account_id"):
                for lab, a in acc_by_label.items():
                    if a.id == saved["account_id"]:
                        self.mv_mon_account.set(lab)
            if saved.get("target_query"):
                tq = str(saved["target_query"])
                hit = next((lab for lab, t in tgt_by_label.items()
                            if tq in (t.url or "", t.douyin_id or "", t.display_name())), "")
                self.mv_mon_target.set(hit or tq)
            for key, var, default in (
                ("browse_min", self.mv_mon_browse_min, "3"), ("browse_max", self.mv_mon_browse_max, "3"),
                ("lobby_min", self.mv_mon_lobby_min, "2"), ("lobby_max", self.mv_mon_lobby_max, "2"),
                ("browse_limit", self.mv_mon_browse_limit, str(_mon_cfg_limit)),
                ("check_interval", self.mv_mon_check, "30"), ("duration", self.mv_mon_duration, "60"),
            ):
                if saved.get(key) not in (None, ""):
                    var.set(str(saved[key]))
                else:
                    var.set(default)
            if saved.get("stop_mode") in ("manual", "timed"):
                self.mv_mon_stop_mode.set(saved["stop_mode"])
        except Exception as exc:  # noqa: BLE001
            self.log.debug("回填养号监测参数失败：%s", exc)

        try:
            win.protocol("WM_DELETE_WINDOW", self._close_monitor_panel)
        except Exception:  # noqa: BLE001
            pass
        self._mon_stop_mode_changed()
        self._refresh_monitor_history()
        self._update_monitor_status()

    def _close_monitor_panel(self) -> None:
        """关面板（监测不会跟着停：它跑在后台线程里）。"""
        try:
            self._save_monitor_options()
        except Exception:  # noqa: BLE001
            pass
        try:
            if getattr(self, "mon_win", None) is not None:
                self.mon_win.destroy()
        except Exception:  # noqa: BLE001
            pass
        self.mon_win = None

    def _mon_stop_mode_changed(self) -> None:
        """「定时停止」才让填分钟数的输入框可用。"""
        try:
            timed = (self.mv_mon_stop_mode.get() == "timed")
            self.sp_mon_duration.configure(state=("normal" if timed else "disabled"))
        except Exception:  # noqa: BLE001
            pass

    def _monitor_inputs(self):
        """把面板上的输入读出来，返回 (MonitorConfig, 报错文案)。

        操作号下拉里是「1. 昵称」这种格式，要换算回账号/目标的真实对象。
        """
        accs = list(getattr(self, "accounts", []) or self.store.list())
        label = (self.mv_mon_account.get() or "").strip()
        acc = None
        if "." in label[:4]:
            try:
                idx = int(label.split(".", 1)[0].strip())
                if 1 <= idx <= len(accs):
                    acc = accs[idx - 1]
            except Exception:  # noqa: BLE001
                acc = None
        if acc is None:
            acc = next((a for a in accs if a.display_name() == label or a.id == label), None)
        if acc is None:
            return None, "先在「操作号」里选一个账号（账号库不能是空的）"

        tlabel = (self.mv_mon_target.get() or "").strip()
        if not tlabel:
            return None, "目标账号是空的：在下拉里选一个，或者直接手打抖音号 / 主页链接"
        tq = tlabel
        try:
            if "." in tlabel[:4]:
                idx = int(tlabel.split(".", 1)[0].strip())
                tgts = list(self.targets.list()) if self.targets is not None else []
                if 1 <= idx <= len(tgts):
                    t = tgts[idx - 1]
                    tq = (t.url or t.douyin_id or t.nickname or "").strip() or tlabel
        except Exception:  # noqa: BLE001
            tq = tlabel

        def _num(var, default: float) -> float:
            try:
                v = float(str(var.get()).strip())
                return v if v > 0 else float(default)
            except Exception:  # noqa: BLE001
                return float(default)

        b_lo = _num(self.mv_mon_browse_min, 3.0)
        b_hi = _num(self.mv_mon_browse_max, b_lo)
        l_lo = _num(self.mv_mon_lobby_min, 2.0)
        l_hi = _num(self.mv_mon_lobby_max, l_lo)
        # ★ v1.4.8「每轮最多浏览 N 条」：0 = 不限；填错/留空就按 config.yaml 的默认值
        try:
            _cfg_default_limit = int(getattr(getattr(self.cfg, "monitor", None), "browse_limit", 5) or 0)
        except Exception:  # noqa: BLE001
            _cfg_default_limit = 5
        if _cfg_default_limit < 0:
            _cfg_default_limit = 5
        try:
            _raw_limit = str(getattr(self, "mv_mon_browse_limit", None).get() or "").strip()
        except Exception:  # noqa: BLE001
            _raw_limit = ""
        try:
            b_limit = int(float(_raw_limit)) if _raw_limit else _cfg_default_limit
        except Exception:  # noqa: BLE001
            b_limit = _cfg_default_limit
        if b_limit < 0:
            return None, "「每轮最多浏览 N 条」不能是负数（填 0 = 不限，留空也可以）"
        mode = (self.mv_mon_stop_mode.get() or "manual").strip().lower()
        dur = _num(self.mv_mon_duration, 60.0) if mode == "timed" else 0.0
        if mode == "timed" and float(dur) <= 0:
            return None, "定时停止要填大于 0 的分钟数"
        acts = [a for a, v in (("like", self.v_like), ("collect", self.v_collect), ("comment", self.v_comment)) if v.get()]
        if not acts:
            acts = ["like", "collect", "comment"]
        mc = MonitorConfig(
            account_id=acc.id,
            account_name=acc.display_name(),
            target_query=tq,
            target_label=tq,
            browse_min_minutes=b_lo,
            browse_max_minutes=b_hi,
            lobby_min_minutes=l_lo,
            lobby_max_minutes=l_hi,
            check_interval_minutes=_num(self.mv_mon_check, 30.0),
            browse_limit=b_limit,
            stop_mode=mode,
            duration_minutes=dur,
            actions=acts,
        ).normalized()
        return mc, ""

    def _start_monitor(self) -> None:
        """面板上的「▶ 开始监测」。"""
        mc, why = self._monitor_inputs()
        if mc is None:
            messagebox.showwarning("🌱 养号监测", why, parent=getattr(self, "mon_win", None) or self.root)
            return
        if getattr(self.manager.state, "running", False):
            messagebox.showwarning(
                "🌱 养号监测",
                "现在有任务在跑（看控制台上的进度）。等它跑完或者点「⏹ 停止运行」之后再开养号监测。",
                parent=getattr(self, "mon_win", None) or self.root,
            )
            return
        acts_cn = "、".join({"like": "点赞", "collect": "收藏", "comment": "评论"}.get(a, a) for a in mc.actions)
        stop_cn = "手动停止（一直跑到我点停止）" if mc.stop_mode == "manual" else f"定时停止（{mc.duration_minutes:g} 分钟后自动停）"
        limit_cn = "不限（主页扫到几条看几条）" if int(mc.browse_limit or 0) <= 0 else f"只看最新 {int(mc.browse_limit)} 条"
        text = (
            "养号监测（会打开一个 Chrome 窗口，用这个操作号工作）\n"
            f"· 操作号：{mc.account_name}\n"
            f"· 目标账号：{mc.target_query}\n"
            f"· 浏览它的作品：每条停留 {mc.browse_min_minutes:g}~{mc.browse_max_minutes:g} 分钟\n"
            f"· 每轮最多浏览：{limit_cn}\n"
            f"· 退回大厅浏览：{mc.lobby_min_minutes:g}~{mc.lobby_max_minutes:g} 分钟\n"
            f"· 检测新作品：每 {mc.check_interval_minutes:g} 分钟一次\n"
            f"· 发现新作品时只对最新那一条做：{acts_cn}\n"
            f"· 停止方式：{stop_cn}\n"
            "\n确认开始吗？"
        )
        if not messagebox.askyesno("🌱 养号监测", text, parent=getattr(self, "mon_win", None) or self.root):
            return
        # ★ v1.4.8：把「每轮最多浏览 N 条」写进 config.yaml（重启软件后还是这个数）
        try:
            applied, failed = self.cfg.write_values({"monitor.browse_limit": int(mc.browse_limit)})
            if applied:
                self.log.info("已写回配置：%s", "；".join(applied))
            if failed:
                self.log.warning("browse_limit 写配置失败：%s", "；".join(failed))
            if getattr(self.cfg, "monitor", None) is not None:
                self.cfg.monitor.browse_limit = int(mc.browse_limit)
        except Exception as exc:  # noqa: BLE001
            self.log.warning("写回 monitor.browse_limit 失败（不影响这次监测）：%s", exc)
        ok, msg = self.monitor.start(mc, base_cfg=self.cfg, config_path=self.cfg.source_path)
        if not ok:
            messagebox.showerror("🌱 养号监测", msg, parent=getattr(self, "mon_win", None) or self.root)
            return
        self._save_monitor_options()
        self._flash("✔ " + msg, "ok")
        self.log.info("🌱 养号监测已开始：%s → %s", mc.account_name, mc.target_query)
        self._update_monitor_status()

    def _stop_monitor(self) -> None:
        """面板上的「⏹ 停止」。"""
        ok, msg = self.monitor.stop()
        self._flash(("✔ " if ok else "✘ ") + msg, "ok" if ok else "")
        self.log.info("🌱 养号监测停止请求：%s", msg)
        self._update_monitor_status()

    def _monitor_notify(self, text: str) -> None:
        """监测线程的提醒：记日志 + 弹到界面上（并给对话推一条）。"""
        self.log.warning("🌱 %s", text)
        try:
            self._flash("🌱 " + text, "err")
        except Exception:  # noqa: BLE001
            pass
        try:
            self.agent.push_notice("🌱 " + text)
        except Exception:  # noqa: BLE001
            pass

    def _refresh_monitor_history(self) -> None:
        """刷新面板上的「监测记录」列表。"""
        try:
            from douyin_auto.monitor import all_entries

            items = all_entries(self.cfg)
        except Exception:  # noqa: BLE001
            items = []
        if not items:
            self.mon_hist_var.set("（还没有记录：跑过一次监测后这里会记下「上次检查时间 + 最新作品 id」）")
            return
        self._mon_hist_items = items
        lines = []
        for i, it in enumerate(items[:6], 1):
            lines.append(
                f"{i}. 操作号 {it.get('account_id', '?')} → {it.get('target_query', '?')}："
                f"最新作品 id={it.get('latest_id') or '（无）'}，上次检查 {it.get('checked_at') or '（未知）'}"
            )
        if len(items) > 6:
            lines.append(f"……还有 {len(items) - 6} 条")
        self.mon_hist_var.set("\n".join(lines))

    def _resume_monitor(self) -> None:
        """「▶ 继续上次的监测」：把记录里的（操作号,目标）填回面板并直接开始。"""
        items = getattr(self, "_mon_hist_items", None)
        if not items:
            self._flash("还没有监测记录：先开始一次监测，这里才有东西可以「继续」", "")
            return
        it = items[0]
        accs = list(getattr(self, "accounts", []) or self.store.list())
        acc = next((a for a in accs if a.id == it.get("account_id")), None)
        if acc is None:
            self._flash("记录里的操作号已经不在账号库了（可能被删了），请重新选一个", "err")
            return
        for i, a in enumerate(accs, 1):
            if a.id == acc.id:
                self.mv_mon_account.set(f"{i}. {a.display_name()}")
                break
        self.mv_mon_target.set(str(it.get("target_query") or ""))
        self._flash(f"已填回上次的监测对象（{acc.display_name()} → {it.get('target_query')}），点「▶ 开始监测」即可继续", "ok")

    def _update_monitor_status(self) -> None:
        """刷新面板上的状态行：运行中：第 N 轮，上次检查 x 分钟前，最新作品 id=…"""
        try:
            if getattr(self, "mon_win", None) is None or not self.mon_win.winfo_exists():
                return
        except Exception:  # noqa: BLE001
            return
        try:
            snap = self.monitor.snapshot()
        except Exception as exc:  # noqa: BLE001
            self.mon_status_var.set(f"（读状态失败：{exc}）")
            return
        if not snap.get("running"):
            if snap.get("started_at"):
                self.mon_status_var.set(
                    f"已停止／已结束：{snap.get('account_name')} → {snap.get('target')}"
                    f"（{snap.get('phase')}；共发现 {snap.get('new_works')} 条新作品）"
                )
            else:
                self.mon_status_var.set("（没有在监测）")
        else:
            self.mon_status_var.set(
                f"运行中：第 {snap.get('round')} 轮，上次检查 "
                + ("还没查过" if not snap.get("last_check_ts") else f"{(snap.get('last_check_ago_min') or 0):g} 分钟前")
                + f"，最新作品 id={snap.get('latest_id') or '（还没有）'}　|　{snap.get('phase')}"
                + f"　|　{snap.get('account_name')} → {snap.get('target')}"
            )
        acted = snap.get("acted") or []
        if acted:
            self.mon_last_var.set("最近的动作：" + "；".join(acted[-2:]))
        elif snap.get("error"):
            self.mon_last_var.set("提示：" + str(snap.get("error")))
        elif snap.get("last_line"):
            self.mon_last_var.set(str(snap.get("last_line")))
        else:
            self.mon_last_var.set("")

    def _pump_monitor(self, force: bool = False) -> None:
        """面板开着的时候每秒刷一次状态行（关了就不刷）。"""
        self._mon_tick = getattr(self, "_mon_tick", 0) + 1
        if not force and self._mon_tick % 2:
            return
        self._update_monitor_status()

    def _auto_all_count(self) -> int:
        """读「一键全自动」旁边的「每个目标 N 条作品」输入框（1~20，读不到用配置/默认 3）。"""
        raw = ""
        try:
            raw = str(self.v_auto_count.get()).strip()
        except Exception:  # noqa: BLE001
            raw = ""
        try:
            n = int(raw) if raw else _auto_all_count_value(self.cfg)
        except Exception:  # noqa: BLE001
            n = _auto_all_count_value(self.cfg)
        return max(AUTO_ALL_COUNT_MIN, min(AUTO_ALL_COUNT_MAX, n))

    def _save_auto_count(self) -> None:
        """把输入框里的数字收进合理范围并写回 config.yaml（重启后还记得）。"""
        n = self._auto_all_count()
        try:
            if str(self.v_auto_count.get()).strip() != str(n):
                self.v_auto_count.set(str(n))
        except Exception:  # noqa: BLE001
            pass
        self._update_auto_count_hint()
        if n == _auto_all_count_value(self.cfg):
            return
        try:
            _applied, failed = self.cfg.write_values({"actions.auto_all_count": n})
            if failed:
                self.log.debug("写 actions.auto_all_count 失败：%s", failed)
                return
            self.cfg = Config.load(self.cfg.source_path)
            self.manager.cfg = self.cfg
            self.log.info("「一键全自动」每个目标处理 %d 条作品（已记住，下次启动还是这个数）", n)
        except Exception as exc:  # noqa: BLE001
            self.log.debug("记住一键全自动条数失败：%s", exc)

    def _update_auto_count_hint(self) -> None:
        """输入框旁边那句小提示（让人一眼知道这个数字是干什么的、已经记住了）。"""
        try:
            n = self._auto_all_count()
            self.auto_count_hint.configure(text=f"目标处理最新 {n} 条")
        except Exception:  # noqa: BLE001
            pass

    def _auto_all_operation(self) -> tuple[dict | None, str]:
        """把「一键全自动」要执行的内容凑出来（只用界面已有的值，不弹窗、不改配置）。

        返回 (operation, "")：operation 里有账号 id 列表、目标查询列表、动作、
        条数、并行上限、窗口数、间隔、评论来源、被跳过的目标等。
        返回 (None, 报错文案)：账号库空 / 目标库空 / 目标全都没有可用查询时。
        """
        accounts = list(self.accounts or self.store.list())
        if not accounts:
            return None, "账号库里一个账号都没有：先点「＋ 登录新账号」扫码登录，再来一键全自动"

        # 窗口数：用界面上「最多」输入框的值（确认框里也会显示出来）
        try:
            max_par = max(1, int(str(self.v_par.get()).strip() or AUTO_ALL_PARALLEL_DEFAULT))
        except Exception:  # noqa: BLE001
            max_par = AUTO_ALL_PARALLEL_DEFAULT

        tgts = list(self.targets.list()) if self.targets is not None else []
        if not tgts:
            return None, "目标账号库是空的：先在「目标账号库」里点「＋ 添加目标账号」填个抖音号 / 主页链接"

        tgt_list: list[dict] = []
        skipped: list[str] = []
        for t in tgts:
            # ★ 抖音号 → 主页链接 → 昵称，三选一，和 _run() 的兜底写法保持一致
            q = (
                (getattr(t, "douyin_id", "") or "").strip()
                or (getattr(t, "url", "") or "").strip()
                or (getattr(t, "nickname", "") or "").strip()
            )
            if q:
                tgt_list.append({"source": "search", "query": q})
            else:
                skipped.append(str(getattr(t, "id", "?")))
        if not tgt_list:
            return None, (
                f"目标库里的 {len(tgts)} 个目标既没有抖音号、也没有链接和昵称，取不到可用查询，无法开始"
            )

        blocked: list[str] = []
        for a in accounts:
            try:
                if self.store.get_flag(a.id, FLAG_SEARCH_BLOCKED) is not None:
                    blocked.append(a.display_name())
            except Exception:  # noqa: BLE001
                pass
        if blocked:
            self.log.info(
                "一键全自动：%d 个账号被标记「%s」（执行时程序会自动跳过）：%s",
                len(blocked), flag_label(FLAG_SEARCH_BLOCKED), "、".join(blocked[:5]),
            )
        return {
            "n_accounts": len(accounts),
            "account_ids": [a.id for a in accounts],
            "n_targets": len(tgt_list),
            "targets": tgt_list,
            "n_all_targets": len(tgts),
            "skipped": skipped,
            "blocked": blocked,
            "max_parallel": max_par,
            "windows": min(max_par, max(1, len(accounts) * len(tgt_list))),
            "count": self._auto_all_count(),
            "actions": list(AUTO_ALL_ACTIONS),
            "actions_cn": AUTO_ALL_ACTIONS_CN,
            "gap_min": AUTO_ALL_GAP_MIN,
            "gap_max": AUTO_ALL_GAP_MAX,
            "comment_source": "ai_category",
        }, ""

    def _auto_all_config(self) -> dict:
        """「一键全自动」要写进 config.yaml 的设置（间隔 15~20 分钟 / 省内存 / AI 选分类评论）。"""
        return {
            "actions.like": True,
            "actions.collect": True,
            "actions.comment": True,
            "actions.auto_all_count": self._auto_all_count(),   # ★ v1.4.6：每个目标几条作品（重启后记住）
            "actions.gap_unit": "minute",
            "actions.gap_min": float(AUTO_ALL_GAP_MIN),
            "actions.gap_max": float(AUTO_ALL_GAP_MAX),
            "actions.lobby_idle": True,       # 做完一个目标回大厅闲逛
            "actions.video_dwell": True,      # 每条作品做完也停留一会儿
            "browser.low_memory": True,       # 省内存模式（不加载图片/禁GPU）
            "comments.source": "ai_category",  # AI 按标题选分类 → 同类素材随机
            "comments.ai_generate": False,     # 老开关对齐，保持兼容
        }

    def _auto_all_confirm_text(self, op: dict) -> str:
        """确认框的文案（要一眼看清：开几个窗口、做多少任务、等多久）。"""
        text = (
            "一键全自动（会同时开多个窗口）\n"
            f"· 操作号：全部 {op['n_accounts']} 个（每号一个独立窗口，最多同时 {op['max_parallel']} 个）\n"
            f"· 目标：全部 {op['n_targets']} 个（每个目标处理最新 {op['count']} 条作品）\n"
            f"· 动作：{op['actions_cn']}\n"
            f"· 每个任务完成后回大厅浏览 {AUTO_ALL_GAP_MIN:g}~{AUTO_ALL_GAP_MAX:g} 分钟\n"
            "· 开启省内存模式（不加载图片，不影响点赞/收藏/评论）\n"
        )
        extra: list[str] = []
        if op.get("skipped"):
            extra.append(
                f"· 注意：有 {len(op['skipped'])} 个目标既没有抖音号也没有链接和昵称，会跳过：{op['skipped'][:3]}"
            )
        if op.get("blocked"):
            n_blocked = len(op["blocked"])
            if n_blocked >= op["n_accounts"]:
                extra.append(
                    f"· ⚠ 全部 {n_blocked} 个账号都被标记「{flag_label(FLAG_SEARCH_BLOCKED)}」，"
                    "按抖音号搜索可能搜不到（可在账号库点「🔓 解除搜索限制」后再试）"
                )
            else:
                extra.append(
                    f"· 提示：有 {n_blocked} 个账号被标记「{flag_label(FLAG_SEARCH_BLOCKED)}」，"
                    "程序会自动跳过它们的搜索（其它账号照常）"
                )
        if extra:
            text += "\n".join(extra) + "\n"
        text += f"\n共 {op['n_accounts'] * op['n_targets']} 个任务（每号依次做完 {op['n_targets']} 个目标）。\n确认开始吗？"
        return text

    def _run_all_auto(self) -> None:
        """「🚀 一键全自动」按钮：先弹确认框 → 写配置 → 并行开跑。"""
        op, why = self._auto_all_operation()
        if op is None:
            self._flash("✘ " + why, "err")
            return
        if not messagebox.askyesno("🚀 一键全自动", self._auto_all_confirm_text(op)):
            self._flash("已取消一键全自动（没有开始任何任务）", "")
            return

        # ① 先把设置写进 config.yaml（下次启动也记住），再重新读回来
        failed: list[str] = []
        try:
            _applied, failed = self.cfg.write_values(self._auto_all_config())
            self.cfg = Config.load(self.cfg.source_path)
            self.manager.cfg = self.cfg
        except Exception as exc:  # noqa: BLE001
            failed = [str(exc)]
        if failed:
            self._flash("✘ 一键全自动没有开始：写配置失败 —— " + "；".join(failed), "err")
            return
        # 界面上的开关也跟着对齐（不然显示的还以为是老的设置）
        try:
            self.v_like.set(True)
            self.v_collect.set(True)
            self.v_comment.set(True)
            self.v_low_memory.set(True)
            self.v_comment_src.set("ai_category")
            self.v_gap_unit.set("minute")
            self.v_gap_lo.set(f"{AUTO_ALL_GAP_MIN:g}")
            self.v_gap_hi.set(f"{AUTO_ALL_GAP_MAX:g}")
            self.v_parallel.set(True)
            self.v_auto_count.set(str(op["count"]))     # ★ v1.4.6：条数输入框跟着显示实际用的数字
            self.v_count.set(str(op["count"]))
            self._update_auto_count_hint()
            self._sync_gap_hint()
            self._sync_pre_wait_hint()      # ★ v1.5.2：观看时长面板也跟着刷新
        except Exception:  # noqa: BLE001
            pass

        # ② 顺手存一条内置预设，以后也能从下拉里直接跑（点了同样会先弹确认框）
        self._ensure_auto_all_preset(quiet=True)

        # ③ 并行开跑（每个号一个独立窗口）
        ok, msg = self.manager.start_batch(
            account_ids=list(op["account_ids"]),
            targets=list(op["targets"]),
            actions=list(op["actions"]),
            max_videos=int(op["count"]),
            dry_run=bool(self.v_dry.get()),
            parallel=True,
            max_parallel=int(op["max_parallel"]),
            order="account",
        )
        if not ok:
            self._flash("✘ " + msg, "err")
            return
        self._flash(
            f"✔ 已开始：{op['n_accounts']} 个账号 × {op['n_targets']} 个目标，并行最多 {op['max_parallel']} 个窗口"
            f"（评论：AI 按标题选分类；每个任务后回大厅浏览 {AUTO_ALL_GAP_MIN:g}~{AUTO_ALL_GAP_MAX:g} 分钟；省内存模式已开）",
            "ok",
        )
        self.log.info(
            "🚀 一键全自动已开始：%d 个账号 × %d 个目标（并行最多 %d 个窗口，每个目标 %d 条作品，间隔 %g~%g 分钟，省内存模式）",
            op["n_accounts"], op["n_targets"], op["max_parallel"], op["count"],
            AUTO_ALL_GAP_MIN, AUTO_ALL_GAP_MAX,
        )

    def _ensure_auto_all_preset(self, quiet: bool = True) -> tuple[bool, str]:
        """把「一键全自动」存成一条内置预设（已存在就保留用户改过的那条）。"""
        try:
            one = self.presets.get(AUTO_ALL_NAME)
            if one is not None:
                return True, f"预设「{one.name}」已存在"
            try:
                par = max(1, int(str(self.v_par.get()).strip() or AUTO_ALL_PARALLEL_DEFAULT))
            except Exception:  # noqa: BLE001
                par = AUTO_ALL_PARALLEL_DEFAULT
            p = Preset(
                name=AUTO_ALL_NAME,
                accounts="all",             # 账号库全部账号
                targets="all",              # 目标库全部目标
                actions=list(AUTO_ALL_ACTIONS),
                count=max(1, int(self.v_count.get() or 5)),
                mode="parallel",            # 每号一个独立窗口
                max_parallel=par,
                order="account",
            )
            ok, msg = self.presets.save(p)
            if ok:
                self._refresh_presets(quiet=True)
            elif not quiet:
                self._flash("✘ " + msg, "err")
            return ok, msg
        except Exception as exc:  # noqa: BLE001
            return False, f"存预设失败：{exc}"

    # ============================================================
    #  设置
    # ============================================================
    def _check_update_clicked(self) -> None:
        """点「检查更新」：后台检查 → 有新版就问要不要装（装完数据都在）。

        如果**正在跑任务**，先问用户：是"停止任务马上更新"，还是"等任务跑完再更新"。
        """
        if getattr(self.manager.state, "running", False):
            stop_now = messagebox.askyesno(
                "有任务正在运行",
                "现在有任务正在运行。\n\n"
                "点「是」＝ 停止当前任务，立刻更新\n"
                "点「否」＝ 先不更新，等任务跑完再点「检查更新」",
            )
            if not stop_now:
                self._flash("已取消更新：等任务跑完后再点「检查更新」即可", "ok")
                return
            try:
                self.manager.stop()
                self._flash("已请求停止任务，正在收尾，随后开始检查更新…", "ok")
            except Exception as exc:  # noqa: BLE001
                self._flash(f"停止任务失败：{exc}", "err")
            self.root.after(2500, self._do_check_update)   # 给任务留点收尾时间
            return
        self._do_check_update()

    def _do_check_update(self) -> None:
        import threading

        self.btn_update.configure(text="检查中…", state="disabled")

        def work():
            from douyin_auto import updater

            try:
                info = updater.check_update(getattr(self.cfg.update, "channel_url", ""))
            except Exception as exc:  # noqa: BLE001
                info = {"ok": False, "error": str(exc)}

            def done():
                self.btn_update.configure(text="检查更新", state="normal")
                if not info.get("ok"):
                    messagebox.showwarning("检查更新", f"检查失败：\n{info.get('error')}")
                    return
                if not info.get("has_update"):
                    messagebox.showinfo(
                        "检查更新",
                        f"已经是最新版本：{info.get('current')}\n（服务器上也是 {info.get('latest')}）",
                    )
                    return
                ok = messagebox.askyesno(
                    "发现新版本",
                    f"当前版本：{info.get('current')}\n最新版本：{info.get('latest')}"
                    f"（{info.get('size_mb')} MB，{info.get('released_at')}）\n\n"
                    f"{info.get('notes') or ''}\n\n"
                    "现在更新吗？\n（更新只替换程序，你的账号、目标库、常用问题、"
                    "评论素材和设置都会保留）",
                )
                if not ok:
                    return
                self._start_updater(info)

            self.root.after(0, done)

        threading.Thread(target=work, name="update-check", daemon=True).start()

    def _start_updater(self, info: dict) -> None:
        """★ 启动**独立**更新器进程，然后主程序立刻退出。

        为什么这么做（v1.4.3 重做）：
          · 老版本的进度条是主程序里的 Toplevel —— 主程序一 os._exit(0) 它就跟着消失，
            用户看到的是"更新到一半窗口没了"；进度窗口**必须**由独立进程来显示。
          · 老版本靠临时 .cmd + robocopy 等进程退出后替换文件，等不到/被占用就静默失败
            —— "更新了但版本没变"。现在由更新器进程自己等 PID、自己解压替换。
        所以这里：只启动更新器 + 提示一句 + 立刻自杀，不创建任何进度窗口。
        """
        from douyin_auto import updater

        res = updater.launch_updater(getattr(self.cfg.update, "channel_url", ""), self.log)
        if not res.get("ok"):
            messagebox.showerror("更新失败", f"{res.get('error')}\n\n请稍后重试，或手动下载新版压缩包覆盖程序文件。")
            self.btn_update.configure(text="检查更新", state="normal")
            return
        try:
            messagebox.showinfo(
                "更新器已启动",
                f"更新器已启动（会自己下载 {info.get('latest')} 并替换程序），"
                "主程序即将关闭。\n\n"
                "接下来你会看到一个独立的橙色进度窗口，请不要关它；\n"
                "更新完成后它会问你「立即重启 / 稍后手动打开」。\n\n"
                "你的账号、目标库、常用问题、评论素材和设置都会保留。",
            )
        except Exception:  # noqa: BLE001
            pass
        try:
            self.log.info("主程序即将退出，把更新交给独立更新器进程（pid=%s）", res.get("pid"))
        except Exception:  # noqa: BLE001
            pass
        # ★ 立刻退出：不要 destroy 之后再等（那样可能卡在关闭流程里，更新器一直等我们）
        try:
            sys.stdout.flush()
        except Exception:  # noqa: BLE001
            pass
        os._exit(0)

    def _show_update_done(self) -> None:
        """如果上次是"更新完自动重启"，这里弹一个「更新完成」提示（点确定后继续用）。"""
        try:
            from douyin_auto.config import runtime_root

            marker = Path(runtime_root()) / "data" / "update_pending.json"
            if not marker.exists():
                return
            marker.unlink()      # 只提示一次
            try:
                from douyin_auto.version import VERSION as _v
            except Exception:  # noqa: BLE001
                _v = ""
            messagebox.showinfo(
                "更新完成",
                f"软件已更新完成，当前版本：{_v}\n\n"
                "你的账号、登录态、API 配置、目标账号库、常用问题、评论素材和设置都原样保留。\n"
                "点「确定」继续使用。",
            )
        except Exception:  # noqa: BLE001
            pass

    def _silent_update_check(self) -> None:
        """启动时静默检查一次：有新版就往对话里放一条提示（不打扰、不自动装）。"""
        if not getattr(self.cfg.update, "auto_check_on_start", False):
            return

        def work():
            try:
                from douyin_auto import updater

                info = updater.check_update(getattr(self.cfg.update, "channel_url", ""))
            except Exception:  # noqa: BLE001
                return
            if info.get("ok") and info.get("has_update"):
                try:
                    self.agent.push_notice(
                        f"发现新版本 {info.get('latest')}（当前 {info.get('current')}）："
                        f"{info.get('notes') or ''}。点右上角「检查更新」就能升级，"
                        "升级只替换程序，账号和数据都会保留。"
                    )
                except Exception:  # noqa: BLE001
                    pass

        import threading

        threading.Thread(target=work, name="update-silent", daemon=True).start()

    def _attach_file(self) -> None:
        """「＋」：上传图片或 .txt，自动识别里面的抖音号 → 目标库**只记抖音号**。

        只有用户明确要求"记头像和昵称"，才会去逐个打开主页录入完整信息
        （那个交给智能体：说一句「把这些号的头像昵称也录上」即可）。
        """
        import re
        from tkinter import filedialog, messagebox

        files = filedialog.askopenfilenames(
            title="选择包含抖音号的图片或 txt（可多选）",
            filetypes=[("文本/图片", "*.txt *.csv *.json *.png *.jpg *.jpeg *.bmp *.webp"), ("所有文件", "*.*")],
        )
        if not files:
            return
        ids: list[str] = []
        skipped_images: list[str] = []
        for path in files:
            p = Path(path)
            if p.suffix.lower() in (".png", ".jpg", ".jpeg", ".bmp", ".webp"):
                skipped_images.append(p.name)
                continue
            try:
                text = p.read_text(encoding="utf-8", errors="replace")
            except Exception:
                try:
                    text = p.read_text(encoding="gbk", errors="replace")
                except Exception as exc:  # noqa: BLE001
                    self._flash(f"✘ 读不了 {p.name}：{exc}", "err")
                    continue
            # 先把网址整段去掉，避免把 www.douyin.com / MS4wLj... 这类碎片当成号码
            text = re.sub(r"https?://\S+", " ", text)
            text = re.sub(r"\bwww\.\S+", " ", text)
            # 抖音号：字母数字下划线，长度 5~30
            for m in re.finditer(r"(?<![A-Za-z0-9_])([A-Za-z0-9_]{5,30})(?![A-Za-z0-9_])", text):
                tok = m.group(1).strip("_")
                if tok.lower() in ("https", "http", "www", "com", "cn", "douyin", "user", "video", "note", "html"):
                    continue
                if tok.startswith("MS4w"):      # sec_uid 不是抖音号，跳过
                    continue
                if tok.isdigit() and len(tok) < 8:
                    continue
                if tok not in ids:
                    ids.append(tok)

        if not ids:
            tip = "没从文件里识别到抖音号。"
            if skipped_images:
                tip += f"\n（图片 {', '.join(skipped_images)} 需要 OCR 识别，暂未启用——请把号码存成 txt 再上传，或直接发我号码）"
            messagebox.showinfo("上传号码", tip)
            return

        added = 0
        for one in ids:
            try:
                self.targets.add(nickname=one, url="", douyin_id=one)
                added += 1
            except Exception:  # noqa: BLE001
                pass
        self._refresh_targets()
        msg = f"✔ 已从文件里识别并记入目标库 {added} 个抖音号（只记号码）：{'、'.join(ids[:8])}"
        if len(ids) > 8:
            msg += f" 等 {len(ids)} 个"
        if skipped_images:
            msg += f"｜图片 {', '.join(skipped_images)} 未识别（需要 OCR，请改用 txt）"
        self._flash(msg, "ok")
        try:
            self._append_chat(
                "system",
                f"已上传文件并记入目标库（只记抖音号）{added} 个：{'、'.join(ids)}"
                "　—— 需要连头像和昵称一起录的话，跟我说一句「把这些号的头像昵称也录上」。",
            )
        except Exception:  # noqa: BLE001
            pass

    def _open_tasks_window(self) -> None:
        """★ v1.0.33（任务 C）：「🧵 任务」—— 同时跑的几个任务，各自状态 + 单独停止。"""
        from tkinter import messagebox, ttk

        win = tk.Toplevel(self.root)
        win.title("任务（可以同时跑多个）")
        win.configure(bg=CARD)
        win.geometry("720x420")
        win.transient(self.root)

        tk.Label(win, text="运行中的任务（同一操作号不会同时被两个任务使用）",
                 bg=CARD, fg=TEXT, font=FONT_B).pack(pady=(12, 6))
        wrap = tk.Frame(win, bg=CARD)
        wrap.pack(fill="both", expand=True, padx=12)
        cols = ("id", "accounts", "progress", "state")
        tree = ttk.Treeview(wrap, columns=cols, show="headings", style="Dash.Treeview", height=9)
        for c, t, w in (("id", "任务", 70), ("accounts", "操作号", 240),
                        ("progress", "进度/目标", 230), ("state", "状态", 120)):
            tree.heading(c, text=t)
            tree.column(c, width=w, anchor="w")
        tree.pack(fill="both", expand=True)

        hist = tk.Label(win, text="", bg=CARD, fg=MUTED, font=FONT_S, anchor="w", justify="left")
        hist.pack(fill="x", padx=12, pady=(6, 0))

        def _refresh() -> None:
            if not win.winfo_exists():
                return
            try:
                rows = self.manager.task_list()
            except Exception:  # noqa: BLE001
                rows = []
            sel = tree.selection()
            keep = set(sel)
            tree.delete(*tree.get_children())
            for r in rows:
                state = "运行中" if r.get("running") else "已结束"
                if r.get("stopping"):
                    state = "正在停止…"
                tree.insert("", "end", iid=str(r["id"]), values=(
                    "任务#%s" % r["id"],
                    ",".join(r.get("accounts") or []) or "-",
                    ("%s %s" % (r.get("progress") or "", r.get("target") or "")).strip() or "-",
                    state,
                ))
            for iid in keep:
                if tree.exists(iid):
                    tree.selection_add(iid)
            try:
                hs = self.manager.history()[-3:]
            except Exception:  # noqa: BLE001
                hs = []
            if hs:
                hist.configure(text="最近结束：" + "；".join(
                    "任务#%s %s（%s）" % (h.get("id"), h.get("result") or "?", h.get("message") or "")
                    for h in hs))
            win.after(700, _refresh)

        def _stop_selected() -> None:
            sel = tree.selection()
            if not sel:
                messagebox.showinfo("停止任务", "先在上面选中一个任务", parent=win)
                return
            for iid in sel:
                try:
                    ok, msg = self.manager.stop_task(int(iid))
                except Exception as exc:  # noqa: BLE001
                    ok, msg = False, str(exc)
                self._flash(("✔ " if ok else "✘ ") + str(msg), "ok" if ok else "err")

        def _stop_all() -> None:
            try:
                ok, msg = self.manager.stop()
            except Exception as exc:  # noqa: BLE001
                ok, msg = False, str(exc)
            self._flash(("✔ " if ok else "✘ ") + str(msg), "ok" if ok else "err")

        bar = tk.Frame(win, bg=CARD)
        bar.pack(fill="x", padx=12, pady=10)
        tk.Button(bar, text="⏹ 停止选中任务", command=_stop_selected,
                  font=FONT_B, bg=WARN, fg="#ffffff", relief="flat", padx=12, pady=6).pack(side="left")
        tk.Button(bar, text="⏹ 停止全部", command=_stop_all,
                  font=FONT_B, bg="#b23b3b", fg="#ffffff", relief="flat", padx=12, pady=6).pack(side="left", padx=8)
        tk.Button(bar, text="关闭", command=win.destroy,
                  font=FONT_B, relief="flat", padx=12, pady=6).pack(side="right")
        _refresh()

    def _open_trash(self) -> None:
        """回收站（独立板块）：列出被删除的账号，可以恢复或彻底删除。"""
        from tkinter import messagebox

        win = tk.Toplevel(self.root)
        win.title("回收站")
        win.configure(bg=CARD)
        win.geometry("560x460")
        win.transient(self.root)
        tk.Label(win, text="回收站（删除的账号先放这里，可恢复）", bg=CARD, fg=TEXT, font=FONT_B).pack(pady=(14, 6))

        box = tk.Frame(win, bg=CARD)
        box.pack(fill="both", expand=True, padx=16)
        lst = tk.Listbox(box, bg=CARD2, fg=TEXT, font=FONT_S, relief="flat", selectbackground=LINE,
                         highlightthickness=0, activestyle="none")
        bar = scrollbar(box, command=lst.yview, troughcolor=CARD)
        lst.configure(yscrollcommand=bar.set)
        bar.pack(side="right", fill="y")
        lst.pack(side="left", fill="both", expand=True)

        items: list[dict] = []

        def reload() -> None:
            nonlocal items
            items = self.targets and self.manager.store.trash_list() or []
            lst.delete(0, "end")
            for i, x in enumerate(items, 1):
                lst.insert("end", f"{i}. {x['name']}　（删除于 {x['deleted_at']}）")
            if not items:
                lst.insert("end", "（回收站是空的）")

        def chosen() -> dict | None:
            sel = lst.curselection()
            if not sel:
                messagebox.showinfo("回收站", "先在列表里选一个账号", parent=win)
                return None
            idx = int(sel[0])
            if idx >= len(items):
                return None
            return items[idx]

        def do_restore() -> None:
            it = chosen()
            if not it:
                return
            ok, msg = self.manager.store.restore(it["id"])
            self._refresh_accounts()
            reload()
            messagebox.showinfo("回收站", msg, parent=win)

        def do_purge() -> None:
            it = chosen()
            if not it:
                return
            if not messagebox.askyesno("彻底删除", f"彻底删除「{it['name']}」？\n删除后不可恢复（需要重新扫码登录）。", parent=win):
                return
            ok, msg = self.manager.store.purge(it["id"])
            reload()
            messagebox.showinfo("回收站", msg, parent=win)

        def do_purge_all() -> None:
            if not items:
                return
            if not messagebox.askyesno("清空回收站", "清空回收站？里面所有账号都会被彻底删除，不可恢复。", parent=win):
                return
            ok, msg = self.manager.store.purge_all()
            reload()
            messagebox.showinfo("回收站", msg, parent=win)

        btns = tk.Frame(win, bg=CARD)
        btns.pack(fill="x", pady=12, padx=16)
        for text, cmd, color in (
            ("⟳ 刷新", reload, CARD2),
            ("↩ 恢复选中", do_restore, ACCENT),
            ("彻底删除选中", do_purge, CARD2),
            ("清空回收站", do_purge_all, CARD2),
        ):
            tk.Button(btns, text=text, command=cmd, bg=color, fg="#ffffff" if color == ACCENT else TEXT,
                      font=FONT_S, relief="flat", padx=12, pady=6, cursor="hand2").pack(side="left", padx=(0, 8))
        reload()

    def _open_settings(self) -> None:
        win = tk.Toplevel(self.root)
        win.title("设置")
        win.configure(bg=BG)
        win.geometry("560x260")
        win.transient(self.root)

        tk.Label(win, text="DeepSeek API Key", bg=BG, fg=TEXT, font=FONT_B).pack(anchor="w", padx=18, pady=(16, 4))
        key_var = tk.StringVar()
        tk.Entry(win, textvariable=key_var, show="•", bg=CARD2, fg=TEXT, relief="flat",
                 insertbackground=TEXT, font=FONT).pack(fill="x", padx=18, ipady=6)

        tk.Label(win, text="模型", bg=BG, fg=TEXT, font=FONT_S).pack(anchor="w", padx=18, pady=(12, 4))
        model_var = tk.StringVar(value=self.agent.client.model)
        tk.Entry(win, textvariable=model_var, bg=CARD2, fg=TEXT, relief="flat",
                 insertbackground=TEXT, font=FONT).pack(fill="x", padx=18, ipady=6)

        hint = tk.Label(
            win,
            text=("当前：" + (key_source(self.cfg) or "未配置")) + f"　模型 {self.agent.client.model}\n"
                 "填好保存后会存在 data/deepseek.json（不会被提交），也可以设环境变量 DEEPSEEK_API_KEY。",
            bg=BG, fg=MUTED, font=FONT_S, justify="left",
        )
        hint.pack(anchor="w", padx=18, pady=(10, 0))

        def save():
            key = key_var.get().strip()
            model = model_var.get().strip()
            try:
                save_api_key(self.cfg, key, model)
            except Exception as exc:  # noqa: BLE001
                messagebox.showerror("保存失败", str(exc), parent=win)
                return
            if key:
                self.cfg.deepseek.api_key = key
            if model:
                self.cfg.deepseek.model = model
            self.agent.reload_client()
            self._sync_key_hint()
            self._flash("✔ 已保存：" + (key_source(self.cfg) or "未知来源"), "ok")
            win.destroy()

        row = tk.Frame(win, bg=BG)
        row.pack(fill="x", padx=18, pady=14)
        tk.Button(row, text="保存", command=save, bg=ACCENT, fg="#fff", font=FONT_B, relief="flat",
                  activebackground="#ff5c8a", activeforeground="#fff", padx=22, pady=6,
                  cursor="hand2").pack(side="right")
        tk.Button(row, text="取消", command=win.destroy, bg=CARD2, fg=TEXT, font=FONT, relief="flat",
                  activebackground=LINE, activeforeground=TEXT, padx=16, pady=6,
                  cursor="hand2").pack(side="right", padx=(0, 10))

    def _sync_key_hint(self) -> None:
        if self.agent.ready:
            self._flash(f"✔ 智能体已就绪（{self.agent.client.model}，Key 来自：{key_source(self.cfg) or '未知'}）", "ok")
        else:
            self._flash("⚠️ 还没配置 DeepSeek API Key：点右上角「设置」填一个就能用对话功能", "err")

    def _flash(self, text: str, kind: str = "") -> None:
        colors = {"ok": ("#102a1c", "#b9f5d0"), "err": ("#2c1517", "#ffc9c9"), "": (CARD, TEXT)}
        bg, fg = colors.get(kind, (CARD, TEXT))
        self.msg.configure(text=text, bg=bg, fg=fg)
        self.msg.pack(fill="x", padx=16, pady=(6, 0), before=None)
        try:
            self.msg.pack_configure(after=self.root.pack_slaves()[0])
        except Exception:  # noqa: BLE001
            pass

    def _on_close(self) -> None:
        # ★ v1.0.28（本轮）：先收窗口助手 —— **注销全局快捷键 Ctrl+Alt+D**（把系统热键还回去，
        #   否则程序关了还占着这个组合键）+ 停两个窗口看门狗。幂等、绝不抛异常。
        try:
            from douyin_auto import focus as _focus_w

            _focus_w.shutdown_window_helpers(self.log)
        except Exception:  # noqa: BLE001
            pass
        # ★ v1.0.27：先停心跳（否则关窗后它还会每 10 秒打一次服务器）
        try:
            self._stop_heartbeat()
        except Exception:  # noqa: BLE001
            pass
        try:
            job = getattr(self, "_hb_job", None)
            if job:
                self.root.after_cancel(job)
                self._hb_job = None
        except Exception:  # noqa: BLE001
            pass
        # ★ v1.5.8：先取消界面刷新的 after 任务，再 destroy（避免 Tcl 报
        #   invalid command name "…_pump"）。
        try:
            job = getattr(self, "_pump_job", None)
            if job:
                self.root.after_cancel(job)
                self._pump_job = None
        except Exception:  # noqa: BLE001
            pass
        # ★ v1.0.24：启动时那批 after 任务（静默查更新 / 预设 / 定时检查…）也一起取消
        for _jid in list(getattr(self, "_after_jobs", []) or []):
            try:
                self.root.after_cancel(_jid)
            except Exception:  # noqa: BLE001
                pass
        try:
            self._after_jobs = []
        except Exception:  # noqa: BLE001
            pass
        # ★ v1.0.26：管理面板的**自动刷新**（每 2 秒的 after 任务）先取消，再 destroy 主窗口，
        #   否则 Tcl 会刷 invalid command name "…_tick_refresh"。
        try:
            panel = getattr(self, "admin_win", None)
            if panel is not None:
                panel.close()
                self.admin_win = None
        except Exception:  # noqa: BLE001
            pass
        # ★ v1.5.10：顺手把滑块提醒的队列轮询也取消掉（同样避免 Tcl 报 invalid command name）
        try:
            job = getattr(self, "_captcha_job", None)
            if job:
                self.root.after_cancel(job)
                self._captcha_job = None
        except Exception:  # noqa: BLE001
            pass
        if self.manager.state.running:
            if not messagebox.askyesno("还在运行", "有任务正在运行，确定要退出吗？（会先安全停止）"):
                return
            try:
                self.manager.stop()
            except Exception:  # noqa: BLE001
                pass
        self.root.destroy()

    # ============================================================================
    def _load_theme(self) -> str:
        try:
            if self._theme_file.exists():
                data = json.loads(self._theme_file.read_text(encoding="utf-8"))
                name = str(data.get("theme") or "")
                if name in THEMES:
                    return name
        except Exception:  # noqa: BLE001
            pass
        return DEFAULT_THEME

    def _save_theme(self, name: str) -> None:
        try:
            self._theme_file.parent.mkdir(parents=True, exist_ok=True)
            self._theme_file.write_text(json.dumps({"theme": name}, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception as exc:  # noqa: BLE001
            self.log.debug("保存主题失败：%s", exc)

    def _switch_theme(self, name: str) -> None:
        """换主题：保存选择 + 重建界面（对话记录会重新贴回去）。"""
        self.theme = apply_theme_colors(name)
        global SEL_BG
        SEL_BG = _compute_sel_bg()
        self._save_theme(self.theme)
        try:
            self.agent.reset_events_marker = True  # 占位，无副作用
        except Exception:  # noqa: BLE001
            pass
        try:
            self._apply_text_theme()   # 切换主题后刷新对话/日志配色
            self._rebuild_ui()
            self._flash(f"✔ 已切换到「{self.theme}」主题", "ok")
        except Exception as exc:  # noqa: BLE001
            self.log.exception("重建界面失败：%s", exc)
            self._flash(f"⚠️ 主题已保存，重启软件后生效（{exc}）", "err")

    def _rebuild_ui(self) -> None:
        """把整个界面按当前主题重建一遍，并把对话记录重新贴回来。"""
        for child in list(self.root.winfo_children()):
            child.destroy()
        self.root.configure(bg=BG)
        apply_tree_style()      # ★ 先按新主题把 ttk 表格样式刷一遍（数据面板会用到）
        self._build_header()
        self._build_tabs()
        self._build_dashboard()
        apply_tree_style()      # ★ 建完表再刷一次，确保表头/选中色也是新主题
        self._build_chat()
        self._build_console()
        self._show_tab(self._tab)
        self._refresh_accounts()
        self._refresh_targets()
        self._refresh_questions()
        # 把已有对话重新渲染出来
        try:
            events, total = self.agent.events_since(0)
            self.chat_index = total
            for ev in events:
                kind, text, ts = ev.get("type"), ev.get("text") or "", ev.get("ts") or ""
                if kind == "user":
                    self._chat_add(f"我  {ts}\n{text}\n", "user")
                elif kind == "assistant":
                    self._chat_add(f"AI  {ts}\n{text}\n", "ai")
                elif kind == "notice":
                    self._chat_add(text, "bad" if text.startswith("⚠") else "ok")
                elif kind == "error":
                    self._chat_add(text, "bad")
                else:
                    self._chat_add(text, "tool")
        except Exception as exc:  # noqa: BLE001
            self.log.debug("重放对话失败：%s", exc)

    def run(self) -> None:
        self.root.mainloop()


def _write_selftest_result(text: str) -> None:
    """打包成无控制台的窗口程序后看不到 print，所以把自检结果写文件。"""
    try:
        path = runtime_root() / "selftest-result.txt"
        path.write_text(text, encoding="utf-8")
        print(text)
    except Exception:  # noqa: BLE001
        pass


def _console_pause() -> None:
    """命令行模式下等用户按回车（打包成窗口程序后没有控制台，input 会直接失败）。"""
    try:
        if sys.stdin is not None and sys.stdin.isatty():
            input("按回车关闭…")
    except Exception:  # noqa: BLE001
        pass


def _run_updater_cli(argv: list) -> int:
    """`--apply-update <通道URL> --pid <主程序pid> [--target <目录>]`：跑**独立更新器**。

    这是主程序 / 检查更新.bat / 智能体 把更新"交接"过来的入口：
    进度窗口完全由 douyin_auto.updater_ui 负责（独立进程），本函数只做参数转发。
    """
    from douyin_auto import updater_ui

    return int(updater_ui.main(list(argv)) or 0)


def _cli_check_update(argv: list) -> int:
    """命令行检查更新（给「检查更新.bat」用）：有新版就问一句，然后启动独立更新器。"""
    from douyin_auto import updater

    cfg = Config.load()
    # ★ v1.0.32：命令行检查更新时把迁移结果打印出来（窗口模式没有 stdout，`flush_pending` 自己会跳过）
    try:
        from douyin_auto import migrate_server  # noqa: PLC0415

        migrate_server.flush_pending()
    except Exception:  # noqa: BLE001
        pass
    url = cfg.update.channel_url
    info = updater.check_update(url)
    print("=" * 58)
    print("当前版本：", info.get("current") or updater.local_version())
    if not info.get("ok"):
        print("检查失败：", info.get("error"))
        print("=" * 58)
        _console_pause()
        return 1
    print("服务器版本：", info.get("latest"), f"（{info.get('size_mb')} MB，{info.get('released_at')}）")
    if info.get("notes"):
        print("更新说明：", info["notes"])
    if not info.get("has_update"):
        print("已经是最新版本，无需更新。")
        print("=" * 58)
        _console_pause()
        return 0
    print("发现新版本！更新只替换程序，账号/目标库/常用问题/设置都会保留。")
    if "--update" not in argv:
        ans = input("现在更新吗？(y/N) ").strip().lower()
        if ans not in ("y", "yes", "是"):
            print("已取消。")
            _console_pause()
            return 0
    res = updater.launch_updater(url)
    if not res.get("ok"):
        print("启动更新器失败：", res.get("error"))
        print("=" * 58)
        _console_pause()
        return 1
    print("已启动独立更新器（它有自己的进度窗口，会一直显示到更新完成）。")
    print("本程序现在退出 —— 这是正常的，进度窗口是另一个进程，不会跟着关闭。")
    print("更新完成后更新器会问你「立即重启 / 稍后手动打开」。")
    print(f"更新日志：{res.get('log')}")
    print("=" * 58)
    sys.stdout.flush()
    os._exit(0)


def main() -> int:
    # ---- 命令行：独立更新器（主程序点「检查更新」后由 updater.launch_updater 拉起）----
    if "--apply-update" in sys.argv:
        return _run_updater_cli(sys.argv[1:])

    # ---- 命令行：只打印版本号（排错/自动化验证用）----
    if "--print-version" in sys.argv:
        print(APP_VERSION)
        return 0

    # ---- 命令行：检查更新 / 一键更新（给 检查更新.bat 用）----
    if "--check-update" in sys.argv or "--update" in sys.argv:
        return _cli_check_update(sys.argv)

    # ---- 命令行：定时计划（Windows 任务计划到点会这样把程序拉起来）----
    #      app.py --run-schedule "早上九点日常"     按计划跑（不弹界面，跑完退出）
    #      app.py --run-schedule-list               命令行列出所有计划（给 .bat 看）
    if "--run-schedule-list" in sys.argv:
        from douyin_auto.scheduler import ScheduleStore as _SS, read_log as _rlog

        _cfg = Config.load()
        _st = _SS(_cfg)
        _items = _st.list()
        print("=" * 58)
        print(f"定时计划（{len(_items)} 条）　data/schedule.json")
        for _i, _s in enumerate(_items, 1):
            print(f"  {_i}. {_s.summary()}")
        print("-" * 58)
        print("最近执行记录：")
        for _r in _rlog(10):
            print(f"  {'OK ' if _r.get('ok') else 'ERR'} [{_r.get('ts')}] {_r.get('action')} "
                  f"{_r.get('schedule') or ''} {_r.get('reason') or ''}")
        print("=" * 58)
        return 0

    # ---- 命令行：自检「能不能注册 Windows 任务计划」（建临时任务再删掉）----
    if "--schedule-test" in sys.argv:
        from douyin_auto.scheduler import test_register

        _cfg = Config.load()
        _log = setup_logging(_cfg.logging.level, _cfg.log_dir)
        _ok, _msg, _detail = test_register(_log)
        print("=" * 58)
        print(_msg)
        if _detail:
            print("-" * 58)
            print(_detail[:1200])
        print("=" * 58)
        return 0 if _ok else 1

    if "--run-schedule" in sys.argv:
        idx = sys.argv.index("--run-schedule")
        name = sys.argv[idx + 1] if len(sys.argv) > idx + 1 else ""
        if not name:
            print("用法：app.py --run-schedule \"计划名\"")
            return 1
        from douyin_auto import scheduler as _sched

        _cfg = Config.load()
        _log = setup_logging(_cfg.logging.level, _cfg.log_dir)
        _ok, _msg = _sched.run_schedule(name, cfg=_cfg, logger=_log, wait=True)
        print(("✔ " if _ok else "✘ ") + _msg)
        _log.info("⏰ --run-schedule %s 结束：%s", name, _msg)
        return 0 if _ok else 1

    if "--selftest" in sys.argv:
        # 供打包/自动化检查用：建好界面、跑两轮刷新就退出
        # ★ v1.0.24：**跳过登录**（`skip_login=True`）—— 自检绝不能弹登录窗/不能阻塞。
        lines = []
        try:
            app = App(skip_login=True)
            app.root.update_idletasks()
            app.root.update()
            app._pump_chat()
            app.root.update()
            lines.append(f"selftest ok: {app.root.title()} | 账号数: {len(app.accounts)}")
            lines.append(f"运行目录: {runtime_root()}")
            lines.append(f"智能体就绪: {app.agent.ready} | 模型: {app.agent.client.model}")
            app.root.destroy()
            code = 0
        except Exception as exc:  # noqa: BLE001
            import traceback

            lines.append("selftest FAILED: " + str(exc))
            lines.append(traceback.format_exc())
            code = 1
        _write_selftest_result("\n".join(lines))
        return code

    if "--selftest-browser" in sys.argv:
        # 验证打包后的程序还能正常启动 Chrome（Playwright 在 exe 里最容易出问题的地方）
        from douyin_auto.browser import BrowserSession

        lines = []
        try:
            app = App(skip_login=True)     # ★ v1.0.24：自检不弹登录窗
            app.root.withdraw()
            try:
                with BrowserSession(app.cfg, app.log) as session:
                    page = session.page
                    page.goto(app.cfg.login.url, wait_until="domcontentloaded")
                    page.wait_for_timeout(2500)
                    lines.append("browser selftest ok | title: " + (page.title() or "")[:40])
                code = 0
            finally:
                try:
                    app.root.destroy()
                except Exception:  # noqa: BLE001
                    pass
        except Exception as exc:  # noqa: BLE001
            import traceback

            lines.append("browser selftest FAILED: " + str(exc))
            lines.append(traceback.format_exc())
            code = 1
        _write_selftest_result("\n".join(lines))
        return code

    # ★ v1.0.25：正常启动 = **登录窗口先出现**（boot_gui 里 ①登录必需 → ②Tk →
    #   ②'登录窗口 → ③登录成功后才建主界面/账号库/目标库/智能体）。
    #   `--no-login` 跳过登录（排错/自动化用），直接以开发程序员身份进主界面。
    return boot_gui(skip_login=("--no-login" in sys.argv))




# ============================================================================
# ★ v1.0.36（用户要求）：所有弹出的小窗口默认**居中**（像"检查更新"提示那样）
#   做法：给 tkinter.Toplevel 打补丁 —— 窗口**第一次映射出来时**算一次位置：
#     · 无边框窗口（overrideredirect）/标题含"验证码/提醒" → 不动（它们自己定位在角落）
#     · 其它一律居中（屏幕水平居中、垂直约 1/3），除非作者显式设过 _dy_keep_geom
# ============================================================================
_CENTER_PATCHED = {"done": False}


def _center_win(win) -> bool:
    try:
        if not win.winfo_exists():
            return False
        if bool(getattr(win, "_dy_keep_geom", False)):
            return False
        try:
            if win.wm_overrideredirect():
                return False
        except Exception:  # noqa: BLE001
            pass
        title = ""
        try:
            title = str(win.title() or "")
        except Exception:  # noqa: BLE001
            title = ""
        if ("验证码" in title) or ("提醒" in title):
            return False
        win.update_idletasks()
        w = int(win.winfo_width()) or int(win.winfo_reqwidth())
        h = int(win.winfo_height()) or int(win.winfo_reqheight())
        if w < 160 or h < 80:
            return False
        sw, sh = int(win.winfo_screenwidth()), int(win.winfo_screenheight())
        w = min(w, max(200, sw - 60))
        h = min(h, max(200, sh - 80))
        x = max(0, (sw - w) // 2)
        y = max(0, (sh - h) // 3)
        win.geometry("%dx%d+%d+%d" % (w, h, x, y))
        return True
    except Exception:  # noqa: BLE001
        return False


def _compute_sel_bg() -> str:
    """按当前主题给"列表选中底色"挑一个合适颜色（深色→深蓝，浅色→淡蓝）。"""
    try:
        bg = str(BG)
        h = bg.lstrip("#")
        r, g, b = int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
        light = (r + g + b) / 3 > 140
        return "#dbe7ff" if light else "#22314a"
    except Exception:  # noqa: BLE001
        return "#22314a"


def _install_centered_toplevels() -> None:
    if _CENTER_PATCHED.get("done"):
        return
    try:
        import tkinter as _tk
    except Exception:  # noqa: BLE001
        return
    orig = _tk.Toplevel.__init__

    def _patched(self, master=None, cnf=None, **kw):
        orig(self, master, cnf or {}, **kw)
        state = {"done": False, "n": 0}

        def _try_center():
            if state["done"]:
                return
            state["n"] += 1
            if _center_win(self):
                state["done"] = True
                return
            if state["n"] < 25:
                try:
                    self.after(60, _try_center)
                except Exception:  # noqa: BLE001
                    pass

        def _on_map(_e=None):
            if state["done"]:
                return
            try:
                self.after_idle(_try_center)
            except Exception:  # noqa: BLE001
                pass

        try:
            self.bind("<Map>", _on_map, add="+")
            self.after(80, _try_center)
            self.after(320, _try_center)
        except Exception:  # noqa: BLE001
            pass

    try:
        _tk.Toplevel.__init__ = _patched
        _CENTER_PATCHED["done"] = True
    except Exception:  # noqa: BLE001
        pass


try:
    _install_centered_toplevels()
except Exception:  # noqa: BLE001
    pass


if __name__ == "__main__":
    raise SystemExit(main())
