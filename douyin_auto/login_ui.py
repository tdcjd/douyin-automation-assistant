r"""★ v1.0.24：**登录窗口**（启动先登录，登录成功才建主界面）。

用户口径：
    · 启动就弹登录窗（账号 / 密码 / 记住我 / 登录按钮 / 错误提示行）；
    · **上次登录的账号自动填充**，勾着「记住我」时**密码也自动填**，实现"一键登录"；
    · 回车即登录；密码错了只提示「账号或密码错误」，**不退出窗口**，可以一直重试；
    · `--selftest` / `--no-login` 时**整段跳过**（自检不阻塞、不弹窗）。

密码从哪来（"记住我"为什么能自动填）：
    `data/login_state.json` 里**只存** `last_account` + `remember`，
    密码是登录时到这个账号自己的记录里解开（`users.UserStore.auto_login()`）——
    所以登录状态文件里**没有明文密码**，改了密码也不会自动填旧密码。
"""

from __future__ import annotations

import time
import tkinter as tk

from . import accounts_api, login_flow, users as users_mod

APP_NAME = "抖音自动化助手"

#: 默认配色（深色主题，和控制台一致；app.py 会把它自己当前主题的颜色传进来）
DEFAULT_COLORS: dict[str, str] = {
    "bg": "#0f1115", "card": "#171a21", "card2": "#1e222b", "line": "#2a2f3a",
    "text": "#e8ecf3", "muted": "#9aa4b2", "accent": "#fe2c55",
    "ok": "#2bd67b", "warn": "#f5a623", "err": "#ff5c5c", "chip": "#141821",
}


def colors_with(overrides: dict | None) -> dict[str, str]:
    out = dict(DEFAULT_COLORS)
    for k, v in (overrides or {}).items():
        if k in out and isinstance(v, str) and v:
            out[k] = v
    return out


class LoginWindow:
    """登录窗口（真 Toplevel；也支持 `alpha=0` 的无感自动化验证）。"""

    def __init__(self, root: tk.Misc | None = None, store=None, logger=None,
                 colors: dict | None = None, alpha: float = 1.0, modal: bool = False,
                 on_success=None, on_shown=None, api="auto", hint: str = "") -> None:
        self.colors = colors_with(colors)
        self.log = logger
        self.store = store if store is not None else users_mod.get_store()
        self.on_success = on_success
        # ★ v1.0.25：登录窗口**真正出现在屏幕上**的那一刻回调（app.py 用它记「登录窗口显示」耗时）。
        self.on_shown = on_shown
        # ★ v1.0.27：**先服务器、再本地缓存**（`api=None` = 不联网，只走本地缓存，单测用）
        self.api = accounts_api if str(api) == "auto" else api
        self.mode = ""                 # "online" / "offline"（登录成功后填）
        self.label = ""                # 顶部要显示的「在线」/「离线（未验证）」
        self.token = ""
        self.server_time = ""
        self.last_result: dict = {}
        self.shown = False
        self.user: dict | None = None
        self.success = False
        self.attempts = 0
        self.own_root = root is None
        self.root = root if root is not None else tk.Tk()
        if self.own_root:
            self.root.withdraw()

        c = self.colors
        self.win = tk.Toplevel(self.root)
        self.win.title(f"🔐 登录 {APP_NAME}")
        self.win.configure(bg=c["bg"])
        # ★ v1.0.26：底部那行初始账号/默认密码提示**整行删掉**了，
        #   窗口高度不再写死 360 —— 建完控件后按内容自适应（见文件末尾 update_idletasks 那段）。
        self.win.geometry("460x300")
        self.win.resizable(False, False)
        # ★ v1.0.25（启动卡死根因）：**主人窗口是 withdraw 的时候绝不能 transient** ——
        #   Windows 上"隐藏主人 + transient 子窗"= 子窗永远不映射，
        #   旧代码紧接着 `wait_visibility()` 就**永久阻塞**（用户看到的"双击没反应"）。
        try:
            if bool(self.root.winfo_viewable()):
                self.win.transient(self.root)
        except Exception:  # noqa: BLE001
            pass
        try:
            if float(alpha) < 1.0:
                self.win.attributes("-alpha", max(0.0, float(alpha)))
        except Exception:  # noqa: BLE001
            pass
        if modal:
            try:
                self.win.grab_set()
            except Exception:  # noqa: BLE001
                pass

        # ---------- 标题 ----------
        head = tk.Frame(self.win, bg=c["bg"])
        head.pack(fill="x", padx=22, pady=(20, 6))
        tk.Label(head, text=f"🔐 登录 {APP_NAME}", bg=c["bg"], fg=c["text"],
                 font=("Microsoft YaHei UI", 14, "bold")).pack(side="left")

        # ---------- 表单 ----------
        form = tk.Frame(self.win, bg=c["card"])
        form.pack(fill="x", padx=22, pady=(6, 0))

        row_acc = tk.Frame(form, bg=c["card"])
        row_acc.pack(fill="x", padx=14, pady=(14, 6))
        tk.Label(row_acc, text="账号", bg=c["card"], fg=c["muted"], width=5, anchor="w",
                 font=("Microsoft YaHei UI", 10)).pack(side="left")
        self.account_var = tk.StringVar(value="")
        self.entry_account = tk.Entry(
            row_acc, textvariable=self.account_var, bg=c["chip"], fg=c["text"],
            insertbackground=c["text"], relief="flat", font=("Microsoft YaHei UI", 11),
        )
        self.entry_account.pack(side="left", fill="x", expand=True, ipady=5, padx=(4, 0))

        row_pwd = tk.Frame(form, bg=c["card"])
        row_pwd.pack(fill="x", padx=14, pady=(0, 6))
        tk.Label(row_pwd, text="密码", bg=c["card"], fg=c["muted"], width=5, anchor="w",
                 font=("Microsoft YaHei UI", 10)).pack(side="left")
        self.pwd_var = tk.StringVar(value="")
        self.entry_pwd = tk.Entry(
            row_pwd, textvariable=self.pwd_var, show="*", bg=c["chip"], fg=c["text"],
            insertbackground=c["text"], relief="flat", font=("Microsoft YaHei UI", 11),
        )
        self.entry_pwd.pack(side="left", fill="x", expand=True, ipady=5, padx=(4, 0))

        row_opt = tk.Frame(form, bg=c["card"])
        row_opt.pack(fill="x", padx=14, pady=(0, 4))
        self.remember_var = tk.BooleanVar(value=True)      # ★ 默认勾选
        self.chk_remember = tk.Checkbutton(
            row_opt, text="记住我（下次自动填账号和密码）", variable=self.remember_var,
            bg=c["card"], fg=c["muted"], selectcolor=c["chip"], activebackground=c["card"],
            activeforeground=c["text"], relief="flat", font=("Microsoft YaHei UI", 9),
            highlightthickness=0, bd=0, anchor="w",
        )
        self.chk_remember.pack(side="left")

        # ---------- 错误提示行 ----------
        self.error_var = tk.StringVar(value="")
        self.lbl_error = tk.Label(
            self.win, textvariable=self.error_var, bg=c["bg"], fg=c["err"],
            font=("Microsoft YaHei UI", 10), anchor="w",
        )
        self.lbl_error.pack(fill="x", padx=24, pady=(8, 0))

        # ---------- 按钮 ----------
        btns = tk.Frame(self.win, bg=c["bg"])
        btns.pack(fill="x", padx=22, pady=(6, 0))
        self.btn_login = tk.Button(
            btns, text="登 录", command=self.submit_and_close, bg=c["accent"], fg="#ffffff",
            activebackground=c["accent"], activeforeground="#ffffff", relief="flat",
            font=("Microsoft YaHei UI", 11, "bold"), padx=18, pady=6, cursor="hand2",
        )
        self.btn_login.pack(side="right")
        self.btn_cancel = tk.Button(
            btns, text="退出", command=self.close, bg=c["card2"], fg=c["text"],
            activebackground=c["line"], activeforeground=c["text"], relief="flat",
            font=("Microsoft YaHei UI", 10), padx=14, pady=6, cursor="hand2",
        )
        self.btn_cancel.pack(side="right", padx=(0, 8))

        # ★ v1.0.26（用户要求）：这里原来有一行初始账号/默认密码提示
        #   （1000000000 开发程序员 · 111 老板 · 222 组长 · 333/444 组员，密码 123456）
        #   —— 现在**整行删除**：登录窗口里不再出现任何初始账号/默认密码提示。
        # ★ v1.0.27：被踢/改密码后重新弹出的登录窗，会在这里显示一句原因（hint）
        if hint:
            self.set_error(str(hint))

        # 回车即登录
        for w in (self.entry_account, self.entry_pwd, self.win):
            try:
                w.bind("<Return>", lambda _e=None: self.submit_and_close())
            except Exception:  # noqa: BLE001
                pass
        self.win.protocol("WM_DELETE_WINDOW", self.close)

        # ★ v1.0.26：按内容**自适应**窗口高度（删掉底部提示后不留空档、也不截断按钮）
        try:
            self.win.update_idletasks()
            need_h = int(self.win.winfo_reqheight())
            self.win.geometry(f"460x{max(240, need_h)}")
        except Exception as exc:  # noqa: BLE001
            if self.log is not None:
                try:
                    self.log.debug("登录窗口自适应高度失败（忽略）：%s", exc)
                except Exception:  # noqa: BLE001
                    pass

        self._prefill()
        try:
            (self.entry_pwd if self.account_var.get() else self.entry_account).focus_set()
        except Exception:  # noqa: BLE001
            pass

    # ---------- 自动填充 ----------
    def _prefill(self) -> None:
        """上次登录的账号自动填；勾着「记住我」时密码也一起填（一键登录）。"""
        try:
            acc, pwd = self.store.auto_login()
        except Exception as exc:  # noqa: BLE001
            acc, pwd = "", ""
            if self.log is not None:
                try:
                    self.log.debug("读取上次登录账号失败：%s", exc)
                except Exception:  # noqa: BLE001
                    pass
        if acc:
            self.account_var.set(acc)
            if pwd:
                self.pwd_var.set(pwd)
            self.remember_var.set(True)
        try:
            state = self.store.read_login_state()
            self.remember_var.set(bool(state.get("remember", True)))
        except Exception:  # noqa: BLE001
            pass

    # ---------- 登录 ----------
    def set_error(self, text: str) -> None:
        try:
            self.error_var.set(str(text or ""))
        except Exception:  # noqa: BLE001
            pass

    def submit(self) -> bool:
        """点「登录」/回车：成功返回 True（窗口不关，由调用方决定）；失败只提示。

        ★ v1.0.27：判断全在 `login_flow.authenticate()` 里 —— **先服务器，失败再本地缓存**：
            · 服务器成功 → 在线；服务器说密码错 → 直接失败（绝不用本地缓存绕过）；
            · 连不上服务器 → 本地 users.json 校验，成功就标「离线（未验证）」。
        """
        self.attempts += 1
        acc = str(self.account_var.get() or "").strip()
        pwd = str(self.pwd_var.get() or "")
        if not acc or not pwd:
            self.set_error("请输入账号和密码")
            return False
        try:
            from .version import VERSION as _VERSION  # noqa: PLC0415

            app_version = str(_VERSION)
        except Exception:  # noqa: BLE001
            app_version = ""
        try:
            res = login_flow.authenticate(self.store, acc, pwd, api=self.api,
                                          app_version=app_version)
        except Exception as exc:  # noqa: BLE001
            self.set_error(f"登录失败：{exc}")
            return False
        self.last_result = dict(res or {})
        if not res.get("ok"):
            # ★ 密码错误：**不退出窗口**、不记登录痕迹，允许一直重试
            self.set_error(str(res.get("error") or "账号或密码错误"))
            try:
                self.entry_pwd.selection_range(0, "end")
                self.entry_pwd.focus_set()
            except Exception:  # noqa: BLE001
                pass
            return False
        self.user = dict(res.get("user") or {})
        self.mode = str(res.get("mode") or "")
        self.label = str(res.get("label") or "")
        self.token = str(res.get("token") or "")
        self.server_time = str(res.get("server_time") or "")
        self.success = True
        self.set_error("")
        # 「记住我」/ login_state.json 已由 login_flow 写过了（失败也不影响登录）
        try:
            self.store.save_login_state(acc, remember=bool(self.remember_var.get()))
        except Exception as exc:  # noqa: BLE001
            if self.log is not None:
                try:
                    self.log.debug("保存 login_state.json 失败（忽略）：%s", exc)
                except Exception:  # noqa: BLE001
                    pass
        users_mod.set_current(self.user)
        if self.log is not None:
            try:
                if self.mode == "online":
                    self.log.info("登录成功（服务器验证）：账号 %s｜设备 %s", acc,
                                  accounts_api.device_id())
                else:
                    self.log.warning("登录成功（**离线模式**，服务器没验证）：账号 %s｜原因：%s",
                                     acc, res.get("server_error") or "未联网")
            except Exception:  # noqa: BLE001
                pass
        if self.on_success is not None:
            try:
                self.on_success(self.user)
            except Exception:  # noqa: BLE001
                pass
        return True

    def submit_and_close(self) -> bool:
        if not self.submit():
            return False
        self.close()
        return True

    # ---------- 收尾 ----------
    def close(self) -> None:
        try:
            self.win.grab_release()
        except Exception:  # noqa: BLE001
            pass
        try:
            self.win.destroy()
        except Exception:  # noqa: BLE001
            pass

    def show(self, timeout: float = 3.0) -> bool:
        """把登录窗口**真的映射到屏幕上**并等它可见（有界等待，绝不无限阻塞）。

        ★ v1.0.25：旧代码用 `self.win.wait_visibility()`，在"主人窗口被 withdraw"
        的情况下（app.py 启动正是这样）Windows 上**永远不返回** → 登录窗口不出现、
        主循环起不来 = 用户说的"双击没反应、命令行也启动不了"。
        现在改成：deiconify + lift + 有界 update 轮询，最多等 `timeout` 秒。
        """
        try:
            self.win.deiconify()
        except Exception:  # noqa: BLE001
            pass
        try:
            self.win.lift()
        except Exception:  # noqa: BLE001
            pass
        try:
            self.win.update_idletasks()
        except Exception:  # noqa: BLE001
            pass
        deadline = time.monotonic() + max(0.0, float(timeout))
        while True:
            try:
                if bool(self.win.winfo_viewable()):
                    break
            except Exception:  # noqa: BLE001
                break
            if time.monotonic() >= deadline:
                if self.log is not None:
                    try:
                        self.log.warning("登录窗口在 %.1f 秒内没有变成可见（继续等用户操作）", timeout)
                    except Exception:  # noqa: BLE001
                        pass
                break
            try:
                self.win.update()
            except Exception:  # noqa: BLE001
                break
            time.sleep(0.02)
        if not self.shown:
            self.shown = True
            if self.on_shown is not None:
                try:
                    self.on_shown()
                except Exception:  # noqa: BLE001
                    pass
        return bool(self.shown)

    def run(self) -> dict | None:
        """真窗口跑起来（阻塞到登录成功或被关掉）。返回登录成功的用户。"""
        self.show()
        try:
            self.root.wait_window(self.win)     # 只等"窗口被销毁"，不会卡在可见性上
        except Exception:  # noqa: BLE001
            pass
        if self.own_root:
            try:
                self.root.destroy()
            except Exception:  # noqa: BLE001
                pass
        if self.success:
            return self.user
        users_mod.clear_current()
        return None


def run_login(store=None, logger=None, colors: dict | None = None,
              alpha: float = 1.0, api="auto", hint: str = "") -> dict | None:
    """启动闸门：弹登录窗口，成功返回用户、关掉窗口返回 None。"""
    win = LoginWindow(None, store=store, logger=logger, colors=colors, alpha=alpha, modal=False,
                      api=api, hint=hint)
    try:
        return win.run()
    except Exception as exc:  # noqa: BLE001
        if logger is not None:
            try:
                logger.warning("登录窗口出错：%s", exc)
            except Exception:  # noqa: BLE001
                pass
        try:
            win.close()
        except Exception:  # noqa: BLE001
            pass
        return None


def run_login_on(root: tk.Misc, store=None, logger=None, colors: dict | None = None,
                 alpha: float = 1.0, modal: bool = False, on_shown=None,
                 api="auto", hint: str = "") -> dict | None:
    """在**已有主窗口**（通常是先 withdraw 起来的主 root）上弹登录窗。

    app.py 走的就是这条：主 root 先隐藏 → 登录成功才 deiconify + 建主界面。
    `on_shown`：登录窗口真正显示到屏幕上时回调一次（★ v1.0.25 用来记启动耗时）。
    `hint`：★ v1.0.27 被踢/改密码后重新登录时，在错误行显示原因。
    """
    win = LoginWindow(root, store=store, logger=logger, colors=colors, alpha=alpha,
                      modal=modal, on_shown=on_shown, api=api, hint=hint)
    try:
        return win.run()
    except Exception as exc:  # noqa: BLE001
        if logger is not None:
            try:
                logger.warning("登录窗口出错：%s", exc)
            except Exception:  # noqa: BLE001
                pass
        try:
            win.close()
        except Exception:  # noqa: BLE001
            pass
        return None


def title_with_user(user: dict | None, version: str = "") -> str:
    """主窗口标题：`抖音自动化助手 v1.0.24　|　老板（老板等级）`。"""
    base = f"{APP_NAME} v{version}" if version else APP_NAME
    if not user:
        return base
    return f"{base}　|　{users_mod.display_name(user)}"
