r"""独立更新器：一个**单独进程**里的小窗口，负责"下载 → 校验 → 等主程序退出 → 替换 → 问要不要重启"。

为什么必须是独立进程（v1.4.3 重做）：
    · 老版本把进度条画在主程序的 Toplevel 里，主程序 os._exit(0) 时进度窗口必然一起消失
      —— 用户看到的就是"更新到一半窗口没了"。
    · 老版本靠临时生成的 apply-update.cmd + robocopy 去等进程退出、替换文件，
      等待/占用/失败都不可控 —— "更新了但版本没变"。
    现在：主程序点确认 → 分离启动本模块的窗口（独立进程）→ 主程序立刻自杀
          → 本进程等 PID 消失 → 自己解压替换 → 问「立即重启 / 稍后手动打开」。

用法（一般由主程序自动拉起，不用手敲）：
    <程序目录>\抖音自动化助手.exe --apply-update <通道URL> --pid <主程序PID>
    .venv\Scripts\python.exe app.py --apply-update <通道URL> --pid 0 --target <程序目录>

兜底：如果 Tk 起不来（极端环境/没有桌面），自动退回纯控制台流程，并在成功后**自动重启**主程序。
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import threading
import time
from pathlib import Path

from . import updater

# ---------- 界面配色（跟主程序一致） ----------
BG = "#0f1115"
CARD = "#171a21"
CARD2 = "#1e222b"
LINE = "#2a2f3a"
TEXT = "#e8ecf3"
MUTED = "#9aa4b2"
ACCENT = "#fe2c55"
OK = "#2bd67b"
ERR = "#ff5c5c"

# 进度条各阶段占的百分比（下载占大头，其他阶段一闪而过）
STAGE_PCT = {
    "检查更新": 4,
    "下载更新包": 82,
    "校验安装包": 86,
    "等待主程序退出": 90,
    "替换文件": 94,
    "完成": 100,
}


class UpdateLog:
    """更新日志：同时写文件、控制台（打包后没有控制台就只写文件）。"""

    def __init__(self, path: Path | None) -> None:
        self.path = Path(path) if path else None
        if self.path is not None:
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                self.path.write_text("", encoding="utf-8")
            except Exception:  # noqa: BLE001
                self.path = None

    def write(self, msg: str, *args) -> None:
        """写一行日志。★ 只接受已经拼好的字符串（要格式化请用 info/warning/error）。"""
        if args:
            raise TypeError("UpdateLog.write() 只接受一个字符串；带参数的请用 info()/warning()/error()")
        line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
        try:
            if self.path is not None:
                with self.path.open("a", encoding="utf-8") as f:
                    f.write(line + "\n")
        except Exception:  # noqa: BLE001
            pass
        try:
            if sys.stdout is not None:
                print(line, flush=True)
        except Exception:  # noqa: BLE001
            pass

    def info(self, msg: str, *args) -> None:
        self.write(msg % args if args else msg)

    def warning(self, msg: str, *args) -> None:
        self.write(("⚠ " + (msg % args if args else msg)))

    def error(self, msg: str, *args) -> None:
        self.write(("✘ " + (msg % args if args else msg)))


def _center(win, w: int, h: int) -> None:
    win.update_idletasks()
    try:
        sw = win.winfo_screenwidth()
        sh = win.winfo_screenheight()
        win.geometry(f"{w}x{h}+{max(0, (sw - w) // 2)}+{max(0, (sh - h) // 3)}")
    except Exception:  # noqa: BLE001
        win.geometry(f"{w}x{h}")


class UpdateWindow:
    """独立更新器的窗口。所有 after 调用都会被包装，窗口已销毁时自动忽略。"""

    def __init__(self, target: Path, log: UpdateLog, title: str) -> None:
        import tkinter as tk
        import tkinter.ttk as ttk
        from tkinter import font as tkfont

        self.tk = tk
        self.log = log
        self.target = target
        self.title = title
        self.count = 0
        self._last_dl = -1
        self.mode = "running"        # running / done / failed
        self.updated = False
        self.new_version = ""
        self.auto_restart = False

        self.root = tk.Tk()
        self.root.title("正在更新抖音自动化助手")
        self.root.configure(bg=BG)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        try:
            self.root.attributes("-topmost", True)
        except Exception:  # noqa: BLE001
            pass

        self.f_title = tkfont.Font(family="Microsoft YaHei UI", size=13, weight="bold")
        self.f_text = tkfont.Font(family="Microsoft YaHei UI", size=10)
        self.f_small = tkfont.Font(family="Microsoft YaHei UI", size=9)
        self.f_btn = tkfont.Font(family="Microsoft YaHei UI", size=10, weight="bold")
        self.f_pct = tkfont.Font(family="Consolas", size=14, weight="bold")

        outer = tk.Frame(self.root, bg=CARD, highlightthickness=1, highlightbackground=LINE)
        outer.pack(fill="both", expand=True, padx=10, pady=10)

        tk.Label(outer, text="正在更新抖音自动化助手", bg=CARD, fg=TEXT, font=self.f_title).pack(
            anchor="w", padx=18, pady=(14, 2)
        )
        tk.Label(outer, text="更新期间请不要关闭这个窗口", bg=CARD, fg=MUTED, font=self.f_text).pack(
            anchor="w", padx=18, pady=(0, 8)
        )

        bar_row = tk.Frame(outer, bg=CARD)
        bar_row.pack(fill="x", padx=18)
        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except Exception:  # noqa: BLE001
            pass
        style.configure(
            "Upd.Horizontal.TProgressbar",
            troughcolor=CARD2, background=ACCENT, bordercolor=LINE,
            lightcolor=ACCENT, darkcolor=ACCENT, thickness=18,
        )
        self.bar = ttk.Progressbar(
            bar_row, style="Upd.Horizontal.TProgressbar", orient="horizontal",
            mode="determinate", maximum=100, length=400,
        )
        self.bar.pack(side="left", fill="x", expand=True, ipady=2)
        self.pct_label = tk.Label(bar_row, text="0%", bg=CARD, fg=ACCENT, font=self.f_pct, width=5, anchor="e")
        self.pct_label.pack(side="left", padx=(10, 0))

        # ★ 控件名不要叫 self.stage / self.sub：会把同名方法挡住（'Label' object is not callable）
        self.stage_label = tk.Label(outer, text="准备中…", bg=CARD, fg=TEXT, font=self.f_text, anchor="w", justify="left")
        self.stage_label.pack(fill="x", padx=18, pady=(8, 0))
        self.sub_label = tk.Label(outer, text="", bg=CARD, fg=MUTED, font=self.f_small, anchor="w", justify="left")
        self.sub_label.pack(fill="x", padx=18, pady=(2, 0))

        tk.Frame(outer, bg=LINE, height=1).pack(fill="x", padx=18, pady=(10, 0))
        self.footer_label = tk.Label(
            outer, text="更新期间请不要关闭这个窗口", bg=CARD, fg=MUTED,
            font=self.f_small, anchor="w", justify="left", wraplength=520,
        )
        self.footer_label.pack(fill="x", padx=18, pady=(8, 0))

        self.btns = tk.Frame(outer, bg=CARD)
        self.btns.pack(fill="x", padx=18, pady=(8, 14))
        self.btn_restart = ttk.Button(self.btns, text="立即重启", style="Upd.TButton", command=self._on_restart)
        self.btn_later = ttk.Button(self.btns, text="稍后手动打开", style="Upd2.TButton", command=self._on_later)
        try:
            style.configure("Upd.TButton", font=self.f_btn, padding=(18, 7))
            style.configure("Upd2.TButton", font=self.f_btn, padding=(14, 7))
        except Exception:  # noqa: BLE001
            pass

        _center(self.root, 580, 330)
        self.root.lift()
        try:
            self.root.focus_force()
        except Exception:  # noqa: BLE001
            pass

    # ---------- 线程安全的界面更新 ----------
    def call(self, fn, *a) -> None:
        """把一次界面操作排到主线程执行（后台线程只能这样碰界面）。"""
        try:
            self.root.after(0, lambda: fn(*a))
        except Exception:  # noqa: BLE001
            pass

    def flush(self) -> None:
        """把已经排队的界面操作立刻执行完（主线程里同步调用；自检用）。"""
        try:
            self.root.update()
        except Exception:  # noqa: BLE001
            pass

    def stage_label_text(self) -> str:
        """读当前阶段文字（先 flush，避免读到旧的）。"""
        self.flush()
        try:
            return str(self.stage_label.cget("text"))
        except Exception:  # noqa: BLE001
            return ""

    def footer_text(self) -> str:
        self.flush()
        try:
            return str(self.footer_label.cget("text"))
        except Exception:  # noqa: BLE001
            return ""

    def progress_value(self) -> int:
        self.flush()
        try:
            return int(float(self.bar.cget("value")))
        except Exception:  # noqa: BLE001
            return -1

    def stage(self, name: str, extra: str = "") -> None:
        self.call(self._stage, name, extra)

    def _stage(self, name: str, extra: str) -> None:
        try:
            base = self._stage_base(name)
            if base > 0 and self.count < base:
                self.count = base
                self._set_bar(self.count)
            self.stage_label_configure(name, extra)
        except Exception:  # noqa: BLE001
            pass

    def stage_label_configure(self, name: str, extra: str) -> None:
        self.stage_label.configure(text=f"{name}…" + (f"　{extra}" if extra else ""))

    def progress(self, stage_name: str, done: int, total: int) -> None:
        if total and total > 0:
            pct = int(done * 100 / total)
            # ★ 限流：只在百分比变化（或到 100%）时才推给界面，免得刷爆事件队列
            if pct == self._last_dl and pct < 100:
                return
            self._last_dl = pct
        self.call(self._progress, stage_name, done, total)

    def _progress(self, stage_name: str, done: int, total: int) -> None:
        try:
            if total and total > 0:
                frac = max(0.0, min(1.0, done / total))
                pct = STAGE_PCT.get(stage_name, 0) + int(frac * (82 - STAGE_PCT.get(stage_name, 0)))
            else:
                frac = 0.0
                pct = STAGE_PCT.get(stage_name, self.count)
            if pct > self.count:
                self.count = pct
            self._set_bar(self.count)
            if stage_name == "下载更新包":
                self.stage_label.configure(
                    text=f"正在下载更新包… {int(frac * 100)}%（{done / 1048576:.1f} / {total / 1048576:.1f} MB）"
                )
                self.sub_label.configure(text="更新期间请不要关闭这个窗口；下载完成后会自动替换程序")
            else:
                self.stage_label.configure(text=f"{stage_name}…")
                self.sub_label.configure(text="")
        except Exception:  # noqa: BLE001
            pass

    def _set_bar(self, pct: int) -> None:
        self.bar.stop()
        self.bar.configure(mode="determinate", value=max(0, min(100, int(pct))))
        self.pct_label.configure(text=f"{max(0, min(100, int(pct)))}%")

    def footer(self, text: str, kind: str = "info") -> None:
        self.call(self._footer, text, kind)

    def _footer(self, text: str, kind: str) -> None:
        try:
            color = {"ok": OK, "err": ERR, "warn": "#f5a623"}.get(kind, MUTED)
            self.footer_label.configure(text=text, fg=color)
        except Exception:  # noqa: BLE001
            pass

    # ---------- 结束态 ----------
    def finish_ui(self, ok: bool, text: str, restart_hint: bool = True) -> None:
        self.call(self._finish_ui, ok, text, restart_hint)

    def _finish_ui(self, ok: bool, text: str, restart_hint: bool) -> None:
        try:
            self.mode = "done" if ok else "failed"
            self.footer_label.configure(text=text, fg=OK if ok else ERR)
            self.auto_restart = False
            self._set_bar(100)
            self.stage_label.configure(text="✔ 更新完成" if ok else "✘ 更新没有完成")
            self.sub_label.configure(text="" if ok else f"详细信息见：{self.log.path}")
            self.title = "更新完成" if ok else "更新未完成"
            try:
                self.root.title(self.title)
            except Exception:  # noqa: BLE001
                pass
            self.btn_later.pack(side="right", padx=(10, 0))
            if restart_hint:
                self.btn_restart.pack(side="right")
                self.btn_restart.focus_set()
            else:
                self.btn_restart.pack_forget()
        except Exception:  # noqa: BLE001
            pass

    def done_state(self, version: str) -> None:
        self.call(self._done_state, version)

    def _done_state(self, version: str) -> None:
        self.updated = True
        self.new_version = str(version or "")
        self.finish_ui(True, f"✔ 更新完成，已更新到 {version}。点「立即重启」打开新版，或稍后手动打开。")

    def fail_state(self, reason: str, restart_hint: bool = True) -> None:
        self.call(self._fail_state, reason, restart_hint)

    def _fail_state(self, reason: str, restart_hint: bool) -> None:
        self.finish_ui(False, "更新失败：" + str(reason), restart_hint)

    # ---------- 按钮 ----------
    def _on_restart(self) -> None:
        root = self.target
        ok = updater.relaunch(root)
        self.log.write("用户点了「立即重启」：%s" % ("已启动新版" if ok else "启动失败（请手动双击桌面图标）"))
        if not ok:
            try:
                from tkinter import messagebox

                messagebox.showwarning(
                    "没能自动打开",
                    "没找到程序（可能被移动了）。请手动双击「抖音自动化助手」图标打开。",
                )
            except Exception:  # noqa: BLE001
                pass
        self._exit()

    def _on_later(self) -> None:
        self.log.write("用户选择「稍后手动打开」")
        self._exit()

    def _on_close(self) -> None:
        if self.mode == "running":
            self._footer("更新还没结束，请不要关闭这个窗口（关掉可能导致更新不完整）", "warn")
            return
        self._exit()

    def _exit(self) -> None:
        try:
            self.root.destroy()
        except Exception:  # noqa: BLE001
            pass


class Runner:
    """更新流程本体：界面（UpdateWindow）和纯控制台两条路都走这里。"""

    def __init__(
        self,
        channel_url: str,
        main_pid: int,
        target: Path,
        log: UpdateLog,
        wait_timeout: float = 120.0,
        force: bool = False,
    ) -> None:
        self.url = channel_url
        self.pid = int(main_pid or 0)
        self.target = Path(target)
        self.log = log
        self.wait_timeout = float(wait_timeout)
        self.force = bool(force)
        self.ui: UpdateWindow | None = None
        self.result: dict = {}
        self._last_pct = -10
        self.log.info("更新日志：%s", self.log.path or "(写不进文件)")
        self.log.info("更新器启动：通道 %s ｜ 主程序 pid=%s ｜ 程序目录 %s",
                      self.url, self.pid or "无", self.target)
        try:
            _installed = updater.target_version(self.target)
        except Exception:  # noqa: BLE001
            _installed = ""
        self.log.info("该目录里装着的版本：%s", _installed or "(读不出来，将按服务器版本判断)")

    # ---------- 界面桥接（没有界面时就是纯打印） ----------
    def _stage(self, name: str, extra: str = "") -> None:
        self.log.write(f"阶段：{name}" + (f"（{extra}）" if extra else ""))
        self._last_pct = -10
        if self.ui is not None:
            self.ui.stage(name, extra)

    def _progress(self, name: str, done: int, total: int) -> None:
        if total and total > 0:
            pct = int(done * 100 / total)
            # 控制台模式：每 5% 打一行，避免刷屏（图形界面模式不打）
            if self.ui is None and pct >= self._last_pct + 5:
                self._last_pct = pct
                self.log.write(f"  {name} {pct}% ({done / 1048576:.1f}/{total / 1048576:.1f} MB)")
        if self.ui is not None:
            self.ui.progress(name, done, total)

    def _footer(self, text: str, kind: str = "info") -> None:
        if kind != "info":
            self.log.write(("⚠ " if kind == "warn" else "✘ ") + text)
        if self.ui is not None:
            self.ui.footer(text, kind)

    # ---------- 主流程 ----------
    def run(self) -> bool:
        updater.cleanup_leftovers(self.target, self.log)
        try:
            info = updater.check_update(self.url, self.log, target=self.target, force=self.force)
        except Exception as exc:  # noqa: BLE001
            self.log.error("检查更新出错：%s", exc)
            return self._fail(f"检查更新出错：{exc}")
        if not info.get("ok"):
            return self._fail(str(info.get("error") or "检查更新失败"))
        self.log.info(
            "服务器版本 %s（通道版本 %s）｜ 本地版本 %s",
            info.get("display") or info.get("latest"), info.get("latest"), info.get("current"),
        )
        if not info.get("has_update"):
            self.log.info("已经是最新版本 %s，不需要更新。", info.get("current"))
            self.result = {"ok": True, "has_update": False, "version": info.get("current")}
            if self.ui is not None:
                self.ui.call(
                    self.ui.finish_ui, True,
                    f"已经是最新版本（{info.get('current')}），不需要更新。",
                    False,
                )
                self.ui.call(lambda: self.ui.stage_label.configure(text=f"已经是最新版本 {info.get('current')}"))
            return True

        # ---- 下载 + 校验 ----
        tmpdir = Path(tempfile.mkdtemp(prefix="dydl-"))
        try:
            pkg = updater.download_package(
                info["url"], tmpdir, info.get("sha256", ""), self.log, progress=self._progress
            )
        except Exception as exc:  # noqa: BLE001
            shutil.rmtree(tmpdir, ignore_errors=True)
            self.log.error("下载/校验失败：%s", exc)
            return self._fail(f"下载或校验失败：{exc}")
        self.log.info("下载并校验通过：%s（%.1f MB）", pkg.name, pkg.stat().st_size / 1024 / 1024)

        # ---- 等主程序退出 ----
        self._stage("等待主程序退出")
        if self.pid > 0:
            self._footer(f"正在等待主程序（pid={self.pid}）退出…最多等 {int(self.wait_timeout)} 秒")
            ok = updater.wait_for_exit(self.pid, timeout=self.wait_timeout, interval=0.5, on_tick=self._wait_tick)
            if not ok:
                shutil.rmtree(tmpdir, ignore_errors=True)
                self.log.error("等主程序退出超时（pid=%s）", self.pid)
                return self._fail(
                    f"等了 {int(self.wait_timeout)} 秒主程序还没退出。请手动关掉所有「抖音自动化助手」窗口，"
                    f"然后重新点一次「检查更新」。"
                )
            self.log.info("主程序（pid=%s）已退出，开始替换文件", self.pid)
        else:
            self.log.write("没有指定主程序 pid，直接开始替换文件")

        # ---- 替换文件 ----
        self._stage("替换文件")
        self._footer("正在替换程序文件（账号、数据、设置都会保留）…")
        try:
            res = updater.apply_update(pkg, root=self.target, logger=self.log)
        except Exception as exc:  # noqa: BLE001
            import traceback

            self.log.error("替换时异常：%s\n%s", exc, traceback.format_exc())
            res = {"ok": False, "error": f"替换文件时出错：{exc}"}
        shutil.rmtree(tmpdir, ignore_errors=True)

        if not res.get("ok"):
            reason = str(res.get("error") or "替换文件失败")
            self.log.error("更新失败：%s", reason)
            # 主程序已经被我们等退出了 → 失败时也要问用户（让他能重新打开旧版）
            return self._fail(reason, restart_hint=True)

        # ★ v1.0：给用户显示的是 display_version（"1.0"），不是通道版本（1.5.11）
        latest = str(info.get("display") or info.get("latest") or "")
        # ---- 让新版启动后弹「更新完成」提示 ----
        try:
            marker = self.target / "data" / "update_pending.json"
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text(
                json.dumps(
                    {"pending": True, "ts": time.time(), "from": info.get("current"), "to": latest},
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            self.log.info("已写更新标记：%s", marker)
        except Exception as exc:  # noqa: BLE001
            self.log.warning("写更新标记失败（不影响使用）：%s", exc)

        self.log.info("✔ 更新完成：%s → %s（替换 %s 个条目，保留 %s）",
                      info.get("current"), latest, len(res.get("replaced") or []), ", ".join(res.get("kept") or []))
        self._stage("完成")
        self.result = {
            "ok": True,
            "has_update": True,
            "version": latest,
            "replaced": res.get("replaced"),
            "kept": res.get("kept"),
        }
        if self.ui is not None:
            self.ui.done_state(latest)
        return True

    def _wait_tick(self, left: float) -> None:
        if self.ui is not None:
            self.ui.call(lambda: self.ui.stage_label_configure(
                "等待主程序退出", f"（还剩 {int(left)} 秒）"
            ))

    def _fail(self, reason: str, restart_hint: bool = True) -> bool:
        self.result = {"ok": False, "error": reason}
        self._footer(reason, "err")
        if self.ui is not None:
            self.ui.fail_state(reason, restart_hint=restart_hint)
        return False


def _parse_args(argv: list) -> dict:
    def _val(flag: str) -> str:
        if flag in argv:
            i = argv.index(flag)
            if len(argv) > i + 1:
                return argv[i + 1]
        return ""

    return {
        "url": _val("--apply-update"),
        "pid": _val("--pid"),
        "target": _val("--target"),
        "log": _val("--log"),
        "wait": _val("--wait"),
        "force": "--force" in argv,
    }


def main(argv: list | None = None) -> int:
    """独立更新器入口。argv 传 None 时取 sys.argv[1:]。

    支持：--apply-update <通道URL> --pid <主程序pid> [--target <目录>]
          [--log <日志文件>] [--wait <等待秒数>] [--force（不等版本比较，强制重装）]
    """
    argv = list(sys.argv[1:] if argv is None else argv)
    args = _parse_args(argv)
    url = (args["url"] or os.environ.get("DOUYIN_UPDATE_URL") or "").strip()
    force = bool(args["force"]) or os.environ.get("DOUYIN_UPDATER_FORCE") == "1"
    try:
        pid = int(str(args["pid"] or "0").strip() or "0")
    except Exception:  # noqa: BLE001
        pid = 0
    try:
        wait_timeout = max(5.0, float(str(args["wait"]).strip() or "120"))
    except Exception:  # noqa: BLE001
        wait_timeout = 120.0

    target = Path(args["target"]).resolve() if args["target"] else updater._root()      # noqa: SLF001
    log = UpdateLog(Path(args["log"]) if args["log"] else (target / "update-log.txt"))

    log.write("=" * 60)
    log.write("抖音自动化助手 · 独立更新器")
    log.info("通道地址：%s", url or "(空)")
    log.info("程序目录：%s", target)
    log.info("主程序 pid：%s ｜ 最长等待：%.0f 秒", pid or 0, wait_timeout)

    if not url:
        log.error("没有拿到更新地址（--apply-update 为空），无法更新。")
        return 3

    runner = Runner(url, pid, target, log, wait_timeout=wait_timeout, force=force)

    # ---- 先试图形界面；起不来就退回纯控制台（并在成功后自动重启） ----
    ui: UpdateWindow | None = None
    if os.environ.get("DOUYIN_UPDATER_NO_GUI") != "1":
        try:
            ui = UpdateWindow(target, log, "正在更新抖音自动化助手")
            runner.ui = ui
        except Exception as exc:  # noqa: BLE001
            log.warning("图形界面起不来（%s），改用纯控制台更新（完成后会自动重启主程序）", exc)
            ui = None
    else:
        log.write("按环境变量要求：不显示界面，走纯控制台流程")

    if ui is None:
        ok = runner.run()
        if ok and runner.result.get("has_update"):
            ver = runner.result.get("version") or ""
            # ★ 纯控制台兜底模式没有任何按钮可点，所以更新成功后**自动**把主程序拉起来
            if os.environ.get("DOUYIN_UPDATER_NO_RESTART") == "1":
                log.info("更新完成（%s）；按环境变量要求不自动重启，请手动打开。", ver)
            else:
                log.info("更新完成（%s），自动重新打开主程序…", ver)
                if not updater.relaunch(target):
                    log.warning("自动重启失败，请手动双击「抖音自动化助手」")
        elif ok:
            log.info("已经是最新版本，无需更新。")
        else:
            log.error("更新没有完成：%s", runner.result.get("error"))
        time.sleep(0.6)
        return 0 if runner.result.get("ok") else 1

    worker = threading.Thread(target=_run_worker, args=(runner, log), name="updater-work", daemon=True)
    worker.start()
    ui.root.mainloop()
    # ---- 窗口关掉之后：决定要不要自动重启 ----
    if ui.auto_restart:
        log.info("更新完成，自动重新打开主程序…")
        updater.relaunch(target)
    log.info("更新器退出（结果：%s）", "成功" if runner.result.get("ok") else runner.result.get("error"))
    return 0 if runner.result.get("ok") else 1


def _run_worker(runner: Runner, log: UpdateLog) -> None:
    try:
        ok = runner.run()
    except Exception as exc:  # noqa: BLE001
        import traceback

        log.error("更新器未捕获的异常：%s\n%s", exc, traceback.format_exc())
        runner.result = {"ok": False, "error": f"更新器内部错误：{exc}"}
        ok = False
    if not ok and runner.ui is not None:
        runner.ui.fail_state(str(runner.result.get("error") or "更新失败"), restart_hint=True)


def _exit(code: int = 0) -> None:
    """彻底退出（tkinter 的 root 已销毁；用 os._exit 保证不会卡在后台线程上）。"""
    try:
        sys.stdout.flush()
    except Exception:  # noqa: BLE001
        pass
    os._exit(int(code))


if __name__ == "__main__":       # pragma: no cover - 方便直接 python -m douyin_auto.updater_ui
    raise SystemExit(main())
