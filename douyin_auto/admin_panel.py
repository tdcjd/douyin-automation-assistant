r"""★ v1.0.24：**管理账号面板**（只有开发程序员可见）+ **我的账号**（每人改自己）。

管理面板（用户口径）：
    表格列：头像 / 昵称 / 账号 / 密码（**解密显示明文**） / 等级 / 最近登录 / 登录次数；
    按钮：新增账号 / 编辑 / 删除（二次确认，**不能删自己**） / 查看登录历史 / 刷新；
    只有 `developer`（开发程序员）能打开 —— 其它账号**连这个按钮都没有**（app.py 里不创建）。

★ v1.0.26（用户要求：登录时间要**实时**）：
    · 面板打开期间**每 2 秒**自动 `UserStore.reload_from_disk()`（**从磁盘重读** data/users.json，
      不拿内存缓存充数）→ 另一个实例 / 另一个窗口登录了某个账号，这边 2 秒内就能看到；
    · 顶部一行小字「最后刷新：HH:MM:SS（每 2 秒自动刷新）」，每次刷新都更新时间；
    · 表格**只更新变化的行**（头像/昵称/账号/密码/等级/最近登录/登录次数 全一致的行一个字节都不动），
      所以自动刷新不会闪烁、也不会把用户选中的行弄丢；
    · 窗口关闭（点 × / 被销毁 / 程序退出）→ 取消所有 `after` 任务，绝不留残余。

我的账号（每人可改自己）：
    改昵称、换头像（文件对话框选 png/jpg → 复制进 data/users_avatars/<账号>.<扩展名>）、
    改密码（旧密码 + 新密码 + 确认）。

界面风格沿用控制台：深色底 + 扁平按钮（颜色由 app 传进来，主题切换后一致）。
"""

from __future__ import annotations

import time
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from . import accounts_api
from . import users as users_mod
from .login_ui import colors_with

FONT = ("Microsoft YaHei UI", 10)
FONT_S = ("Microsoft YaHei UI", 9)
FONT_B = ("Microsoft YaHei UI", 11, "bold")

#: ★ v1.0.26：管理面板的**自动刷新间隔**（用户要求"每 2 秒"）与顶部那行小字的格式。
AUTO_REFRESH_MS = 2000
UPDATED_TEXT_FMT = "最后刷新：%s（每 2 秒自动刷新）"
#: ★ v1.0.27：在线（数据来自服务器）/ 离线（只读缓存）两种横幅文案
ONLINE_BANNER = "在线：数据来自服务器（每 2 秒刷新；改密码/新增/删除/踢人立即对所有电脑生效）"
OFFLINE_BANNER = ("⚠ 离线：修改不会同步到服务器（本面板**只读**）"
                  "—— 请先恢复网络并重新登录，再改账号")


def _now_hms() -> str:
    """当前时分秒（单独抽出来：单测可以把它替成假时钟，断言文本真的在变）。"""
    return time.strftime("%H:%M:%S")

#: 表格列（顺序 = 面板里的顺序）
#: ★ v1.0.27：**在最后追加**三列（在线 / 最近心跳 / 设备·主机·IP），
#:   前 6 列的顺序一个都没动 —— 老代码/老测试读 values[0..5] 完全不受影响。
PANEL_COLUMNS: tuple[tuple[str, str, int], ...] = (
    ("nickname", "昵称", 120),
    ("account", "账号", 100),
    ("password", "密码", 100),
    ("level", "等级", 84),
    ("last_login", "最近登录", 140),
    ("login_count", "登录次数", 76),
    ("online", "在线", 56),
    ("last_beat", "最近心跳", 138),
    ("device", "设备 / 主机 / IP", 210),
)


def thumb_photo(path: str | Path | None, px: int = 24):
    """把头像缩成 px×px 的 Tk 图片。

    优先 Pillow（png/jpg/webp 都行，缩放质量好）；没有 Pillow 或读失败就退回
    **纯 Tk 的 `PhotoImage + subsample`**（只能 png/gif，够用）；再失败返回 None
    （调用方显示昵称首字）。
    """
    if not path:
        return None
    p = Path(path)
    if not p.exists():
        return None
    try:
        from PIL import Image, ImageTk

        img = Image.open(p).convert("RGBA")
        img = img.resize((px, px))
        return ImageTk.PhotoImage(img)
    except Exception:  # noqa: BLE001
        pass
    try:
        photo = tk.PhotoImage(file=str(p))
        w = max(1, int(photo.width()))
        factor = max(1, int(round(w / float(px))))
        if factor > 1:
            photo = photo.subsample(factor, factor)
        return photo
    except Exception:  # noqa: BLE001
        return None


def first_letter(text: str) -> str:
    ch = str(text or "?").strip()[:1]
    return ch or "?"


# ============================================================
#  新增 / 编辑 账号的小表单
# ============================================================
class UserForm:
    """新增/编辑账号的表单窗口（模态小窗；`ok()` 提交，`cancel()` 关掉）。"""

    def __init__(self, parent, colors: dict, store, mode: str = "add", user: dict | None = None,
                 on_submit=None) -> None:
        self.colors = colors_with(colors)
        self.store = store
        self.mode = "edit" if str(mode) == "edit" else "add"
        self.user = dict(user or {})
        self.on_submit = on_submit
        self.result: dict | None = None
        c = self.colors

        self.win = tk.Toplevel(parent)
        self.win.title("编辑账号" if self.mode == "edit" else "新增账号")
        self.win.configure(bg=c["bg"])
        self.win.geometry("420x330")
        self.win.resizable(False, False)
        try:
            self.win.transient(parent)
            self.win.grab_set()
        except Exception:  # noqa: BLE001
            pass

        tk.Label(self.win, text="编辑账号" if self.mode == "edit" else "新增账号",
                 bg=c["bg"], fg=c["text"], font=FONT_B).pack(anchor="w", padx=18, pady=(14, 6))

        form = tk.Frame(self.win, bg=c["card"])
        form.pack(fill="x", padx=18)

        self.account_var = tk.StringVar(value=str(self.user.get("account") or ""))
        self.nickname_var = tk.StringVar(value=str(self.user.get("nickname") or ""))
        self.password_var = tk.StringVar(value="")
        self.level_var = tk.StringVar(value=users_mod.level_cn(self.user.get("level") or "member"))

        self.entry_account = self._row(form, "账号", self.account_var, first=True)
        if self.mode == "edit":
            # ★ 账号是主键：编辑时**只读**（不能改名）
            try:
                self.entry_account.configure(state="readonly", readonlybackground=c["card2"])
            except Exception:  # noqa: BLE001
                pass
        self.entry_nickname = self._row(form, "昵称", self.nickname_var)
        self.entry_password = self._row(form, "密码", self.password_var, show="*")
        if self.mode == "edit":
            self.password_var.set(str(self.store.plain_password(self.user.get("account")) or ""))

        row_lv = tk.Frame(form, bg=c["card"])
        row_lv.pack(fill="x", padx=12, pady=(4, 10))
        tk.Label(row_lv, text="等级", bg=c["card"], fg=c["muted"], width=5, anchor="w",
                 font=FONT_S).pack(side="left")
        self.opt_level = tk.OptionMenu(row_lv, self.level_var, *users_mod.LEVEL_CN.values())
        self.opt_level.configure(bg=c["card2"], fg=c["text"], relief="flat", highlightthickness=0,
                                 activebackground=c["line"], activeforeground=c["text"],
                                 font=FONT_S, padx=6, width=10)
        self.opt_level["menu"].configure(bg=c["card2"], fg=c["text"], font=FONT_S)
        self.opt_level.pack(side="left", padx=(4, 0))

        self.error_var = tk.StringVar(value="")
        tk.Label(self.win, textvariable=self.error_var, bg=c["bg"], fg=c["err"],
                 font=FONT_S, anchor="w").pack(fill="x", padx=20, pady=(6, 0))

        btns = tk.Frame(self.win, bg=c["bg"])
        btns.pack(fill="x", padx=18, pady=(6, 12))
        tk.Button(btns, text="保存", command=self.ok, bg=c["accent"], fg="#ffffff",
                  relief="flat", font=FONT, padx=16, pady=4, cursor="hand2").pack(side="right")
        tk.Button(btns, text="取消", command=self.cancel, bg=c["card2"], fg=c["text"],
                  relief="flat", font=FONT, padx=16, pady=4, cursor="hand2").pack(side="right", padx=(0, 8))

    def _row(self, parent, label: str, var: tk.StringVar, first: bool = False,
             show: str | None = None) -> tk.Entry:
        c = self.colors
        row = tk.Frame(parent, bg=c["card"])
        row.pack(fill="x", padx=12, pady=(12 if first else 6, 0))
        tk.Label(row, text=label, bg=c["card"], fg=c["muted"], width=5, anchor="w",
                 font=FONT_S).pack(side="left")
        entry = tk.Entry(row, textvariable=var, bg=c["chip"], fg=c["text"],
                         insertbackground=c["text"], relief="flat", font=FONT,
                         show=show or "")
        entry.pack(side="left", fill="x", expand=True, ipady=4, padx=(4, 0))
        return entry

    def collect(self) -> dict:
        return {
            "account": str(self.account_var.get() or "").strip(),
            "nickname": str(self.nickname_var.get() or "").strip(),
            "password": str(self.password_var.get() or ""),
            "level": users_mod.level_of(self.level_var.get()),
        }

    def ok(self) -> bool:
        data = self.collect()
        err = ""
        if not data["account"]:
            err = "账号不能为空"
        elif not data["password"]:
            err = "密码不能为空"
        if err:
            self.error_var.set(err)
            return False
        if self.on_submit is not None:
            ok, msg = self.on_submit(data)
            if not ok:
                self.error_var.set(str(msg or "保存失败"))
                return False
        self.result = data
        self.cancel()
        return True

    def cancel(self) -> None:
        try:
            self.win.grab_release()
        except Exception:  # noqa: BLE001
            pass
        try:
            self.win.destroy()
        except Exception:  # noqa: BLE001
            pass


# ============================================================
#  管理账号面板（仅开发程序员）
# ============================================================
class AdminPanel:
    """👥 管理账号（只有 developer 能打开；其它账号 app 里连按钮都不建）。"""

    def __init__(self, app, parent=None) -> None:
        self.app = app
        self.colors = colors_with(getattr(app, "_ui_colors", lambda: None)())
        self.store = getattr(app, "users", None) or users_mod.get_store()
        self.log = getattr(app, "log", None)
        self.actor = str((getattr(app, "user", None) or {}).get("account")
                         or users_mod.current_account())
        # ★ v1.0.27：在线就用**服务器**的数据（以服务器为准），离线就用本地缓存（只读）
        self.api = getattr(app, "accounts_api", None) or accounts_api
        self.online = bool(getattr(app, "net_online", False))
        self.server_ok = False            # 最近一次拉服务器是否成功
        self.server_error = ""
        self._server_rows_cache: list[dict] = []   # 最近一次成功从服务器拿到的行
        self.kicked_count = 0
        self._photos: list = []          # 防 GC：PhotoImage 必须留着
        self.rows: list[dict] = []
        self.row_ids: dict[str, str] = {}
        # ★ v1.0.26：自动刷新 / 增量更新 用的状态
        self._row_sig: dict[str, tuple] = {}          # 账号 → 上次画进去的（值 + 头像 key）
        self._photo_cache: dict[str, tuple[str, object]] = {}   # 账号 → (头像路径, PhotoImage)
        self.refresh_count = 0                        # 刷新了几次（手动 + 自动）
        self.auto_refresh_count = 0                   # 其中自动刷新了几次
        self.auto_refresh_enabled = True
        self._after_job: str | None = None            # 下一次自动刷新的 after id
        self._after_ids: list[str] = []               # 还没执行的 after id（关闭时全部取消）
        self._closed = False
        c = self.colors
        parent = parent if parent is not None else app.root

        self.win = tk.Toplevel(parent)
        self.win.title(f"👥 管理账号　v{getattr(app, 'version', '')}")
        self.win.configure(bg=c["bg"])
        self.win.geometry("1180x600")
        try:
            self.win.transient(parent)
        except Exception:  # noqa: BLE001
            pass

        cw = getattr(app, "_ui_colors", lambda: None)()
        self.colors = colors_with(cw)
        c = self.colors

        head = tk.Frame(self.win, bg=c["bg"])
        head.pack(fill="x", padx=14, pady=(12, 4))
        tk.Label(head, text="👥 管理账号", bg=c["bg"], fg=c["text"], font=FONT_B).pack(side="left")
        tk.Label(head, text="　只有开发程序员能打开本面板", bg=c["bg"], fg=c["muted"],
                 font=FONT_S).pack(side="left")
        tk.Label(self.win, text="密码一栏为明文（可逆加密存储）—— 仅开发程序员可见，请勿外传。",
                 bg=c["bg"], fg=c["warn"], font=FONT_S, anchor="w").pack(fill="x", padx=16, pady=(0, 4))
        # ★ v1.0.27：**在线 / 离线**横幅（离线时醒目提示"只读"）
        self.mode_var = tk.StringVar(value="")
        self.lbl_mode = tk.Label(self.win, textvariable=self.mode_var, bg=c["bg"], fg=c["ok"],
                                 font=FONT_S, anchor="w", justify="left", wraplength=1120)
        self.lbl_mode.pack(fill="x", padx=16, pady=(0, 4))
        self._render_mode_banner()
        # ★ v1.0.26：顶部一行小字 —— 让用户一眼看到"数据是什么时候从磁盘重读的"
        self.lbl_updated = tk.Label(self.win, text=UPDATED_TEXT_FMT % "--:--:--",
                                    bg=c["bg"], fg=c["muted"], font=FONT_S, anchor="w")
        self.lbl_updated.pack(fill="x", padx=16, pady=(0, 4))

        # ---------- 表格 ----------
        table = tk.Frame(self.win, bg=c["bg"])
        table.pack(fill="both", expand=True, padx=14)
        cols = tuple(k for k, _h, _w in PANEL_COLUMNS)
        self.tree = ttk.Treeview(table, columns=cols, show="tree headings",
                                 style="Dash.Treeview", height=12)
        self.tree.heading("#0", text="头像")
        self.tree.column("#0", width=64, anchor="center", stretch=False)
        for key, head_text, width in PANEL_COLUMNS:
            self.tree.heading(key, text=head_text)
            self.tree.column(key, width=width, anchor=("w" if key in ("nickname", "last_login") else "center"),
                             stretch=(key == "last_login"))
        vsb = tk.Scrollbar(table, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=vsb.set)
        vsb.pack(side="right", fill="y")
        self.tree.pack(side="left", fill="both", expand=True)
        self.tree.bind("<Double-1>", lambda _e: self.open_edit_dialog())

        # ---------- 按钮 ----------
        bar = tk.Frame(self.win, bg=c["bg"])
        bar.pack(fill="x", padx=14, pady=(10, 12))
        self.btn_add = self._btn(bar, "新增账号", self.open_add_dialog)
        self.btn_edit = self._btn(bar, "编辑", self.open_edit_dialog)
        self.btn_delete = self._btn(bar, "删除", self.delete_selected)
        self.btn_history = self._btn(bar, "查看登录历史", self.show_history)
        # ★ v1.0.27：强制下线（选中账号 → 服务器踢掉它的所有 token）
        self.btn_kick = self._btn(bar, "强制下线", self.do_kick)
        self.btn_refresh = self._btn(bar, "刷新", self.refresh)
        self.lbl_msg = tk.Label(bar, text="", bg=c["bg"], fg=c["muted"], font=FONT_S, anchor="e")
        self.lbl_msg.pack(side="right")

        # ★ v1.0.26：关窗（点 × / 被别人 destroy）→ 取消 after、停止自动刷新
        try:
            self.win.protocol("WM_DELETE_WINDOW", self.close)
        except Exception:  # noqa: BLE001
            pass
        try:
            self.win.bind("<Destroy>", self._on_destroy)
        except Exception:  # noqa: BLE001
            pass

        self.refresh()
        self._schedule_refresh()          # 第一次自动刷新：2 秒后

    # ---------- 小工具 ----------
    def _btn(self, parent, text: str, cmd, **kw) -> tk.Button:
        c = self.colors
        opts = dict(bg=c["card2"], fg=c["text"], font=FONT_S, relief="flat",
                    activebackground=c["line"], activeforeground=c["text"],
                    padx=12, pady=5, cursor="hand2")
        opts.update(kw)
        btn = tk.Button(parent, text=text, command=cmd, **opts)
        btn.pack(side="left", padx=(0, 8))
        return btn

    def flash(self, text: str) -> None:
        try:
            self.lbl_msg.configure(text=str(text or ""))
        except Exception:  # noqa: BLE001
            pass

    # ---------- ★ v1.0.27：在线（服务器）/ 离线（缓存只读） ----------
    def _admin_creds(self):
        """管理员凭据 = **当前登录的开发程序员账号 + 它的明文密码**（本地解密）。"""
        acc = str(self.actor or "").strip()
        if not acc:
            return None
        try:
            pwd = self.store.plain_password(acc)
        except Exception:  # noqa: BLE001
            pwd = ""
        if not pwd:
            self.server_error = "本地拿不到开发程序员密码"
            return None
        return acc, pwd

    def _server_rows(self):
        """从服务器拉全部账号（成功返回 list，失败返回 None 并记 `server_error`）。"""
        creds = self._admin_creds()
        if creds is None:
            return None
        try:
            res = self.api.admin_users(creds[0], creds[1])
        except Exception as exc:  # noqa: BLE001
            self.server_error = str(exc)
            return None
        if not res.get("ok"):
            self.server_error = str(res.get("error") or "network")
            return None
        rows = []
        for one in res.get("users") or []:
            if not isinstance(one, dict):
                continue
            ss = one.get("sessions") or []
            latest = ss[0] if ss else {}
            rows.append({
                "account": str(one.get("account") or ""),
                "nickname": str(one.get("nickname") or one.get("account") or ""),
                "level": users_mod.level_of(one.get("level") or "member"),
                "password": str(one.get("password") if one.get("password") is not None else ""),
                "last_login": str(one.get("last_login") or ""),
                "login_count": int(one.get("login_count") or 0),
                "login_history": [str(x) for x in (one.get("login_history") or [])],
                "online": bool(one.get("online")),
                "last_beat": str(latest.get("last_beat") or ""),
                "device": str(latest.get("device_id") or ""),
                "host": str(latest.get("host") or ""),
                "ip": str(latest.get("ip") or ""),
                "pwd_version": int(one.get("pwd_version") or 0),
                "sessions": ss,
                "avatar": "",
                "from_server": True,
            })
        self.server_error = ""
        return rows

    def _cache_rows(self, local_rows):
        """本地缓存行（离线显示用）：**不含在线信息**（未知 → 表格显示「—」）。"""
        out = []
        for one in local_rows or []:
            row = dict(one)
            row["password"] = self.store.plain_password(row.get("account") or "")
            row["online"] = None
            row["last_beat"] = ""
            row["device"] = ""
            row["host"] = ""
            row["ip"] = ""
            row["from_server"] = False
            out.append(row)
        return out

    def _render_mode_banner(self) -> str:
        """顶部横幅：在线（绿）/ 离线（米黄，醒目 + 说明只读）。"""
        c = self.colors
        online = bool(self.online and self.server_ok)
        if online:
            text, fg = ONLINE_BANNER, c.get("ok", "#2bd67b")
        elif self.online:
            text = ("⚠ 服务器拉不到数据（%s）→ 现在显示的是**本地缓存**，"
                    "修改不会同步（只读）" % (self.server_error or "网络错误"))
            fg = c.get("warn", "#f5a623")
        else:
            text, fg = OFFLINE_BANNER, c.get("warn", "#f5a623")
        try:
            self.mode_var.set(text)
            self.lbl_mode.configure(fg=fg)
        except Exception:  # noqa: BLE001
            pass
        self.readonly = not online
        return text

    # ---------- 刷新（v1.0.26：从磁盘重读 + 只更新变化的行；v1.0.27：在线走服务器） ----------
    def _reload_rows(self) -> list[dict]:
        """★ 在线 → 服务器（`admin_users`）；离线/失败 → 本地 `users.json` 缓存。"""
        if self.online:
            rows = self._server_rows()
            if rows is not None:
                self.server_ok = True
                self._server_rows_cache = rows
                return rows
            self.server_ok = False
            if self.log is not None:
                try:
                    self.log.warning("管理面板：拉服务器失败（%s）→ 先用本地缓存", self.server_error)
                except Exception:  # noqa: BLE001
                    pass
        else:
            self.server_ok = False
        fn = getattr(self.store, "reload_from_disk", None)
        if callable(fn):
            local = fn()
        else:                                   # 只可能出现在测试桩里
            local = self.store.all()
        return self._cache_rows(list(local or []))

    def _photo_for(self, user: dict):
        """头像缩略图（按 账号+头像路径 缓存：没换头像就不重建 PhotoImage，避免闪烁）。"""
        acc = str(user.get("account") or "")
        key = str(user.get("avatar") or "")
        cached = self._photo_cache.get(acc)
        if cached is not None and cached[0] == key:
            return cached[1]
        photo = thumb_photo(self.store.avatar_file(acc), 22) if key else None
        self._photo_cache[acc] = (key, photo)
        self._photos = [p for _k, p in self._photo_cache.values() if p is not None]
        return photo

    def _row_values(self, user: dict) -> tuple:
        """一行表格的 9 个值（等级显示中文；后 3 列是 v1.0.27 新增的在线/心跳/设备）。"""
        acc = str(user.get("account") or "")
        pwd = user.get("password")
        if pwd is None:
            pwd = self.store.plain_password(acc)
        online = user.get("online")
        if online is None:
            online_text = "—"
        else:
            online_text = "在线" if bool(online) else "离线"
        device = " / ".join(x for x in (str(user.get("device") or ""),
                                        str(user.get("host") or ""),
                                        str(user.get("ip") or "")) if x) or "—"
        return (
            user.get("nickname") or "",
            acc,
            pwd,
            users_mod.level_cn(user.get("level")),
            user.get("last_login") or "（还没登录过）",
            int(user.get("login_count") or 0),
            online_text,
            str(user.get("last_beat") or "") or "—",
            device,
        )

    def _sync_rows(self, rows: list[dict]) -> int:
        """把表格改成 `rows` 的样子，**只碰变化的行**（顺序/选中都保住）。

        返回真正更新过的行数（0 = 数据完全没变，界面一个字节都没动）。
        """
        want = [str(u.get("account") or "") for u in rows]
        changed = 0
        # ① 已经不在 users.json 里的账号 → 删掉那几行
        for acc in list(self.row_ids):
            if acc not in want:
                try:
                    self.tree.delete(self.row_ids[acc])
                except Exception:  # noqa: BLE001
                    pass
                self.row_ids.pop(acc, None)
                self._row_sig.pop(acc, None)
                self._photo_cache.pop(acc, None)
        # ② 逐行比对：新账号插入、内容变了的才 tree.item(...)
        for idx, user in enumerate(rows):
            acc = str(user.get("account") or "")
            values = self._row_values(user)
            photo = self._photo_for(user)
            sig = (values, str(user.get("avatar") or ""), photo is not None)
            iid = self.row_ids.get(acc)
            if iid is None:
                iid = self.tree.insert(
                    "", idx,
                    image=photo if photo is not None else "",
                    text="" if photo is not None else first_letter(user.get("nickname")),
                    values=values,
                )
                self.row_ids[acc] = iid
                self._row_sig[acc] = sig
                changed += 1
                continue
            if self._row_sig.get(acc) != sig:
                self.tree.item(
                    iid,
                    image=photo if photo is not None else "",
                    text="" if photo is not None else first_letter(user.get("nickname")),
                    values=values,
                )
                self._row_sig[acc] = sig
                changed += 1
            # 顺序变了才 move（索引一致时不动 → 不闪、不丢选中）
            try:
                if int(self.tree.index(iid)) != idx:
                    self.tree.move(iid, "", idx)
                    changed += 1
            except Exception:  # noqa: BLE001
                pass
        return changed

    def _touch_updated_label(self) -> str:
        """更新顶部「最后刷新：HH:MM:SS（每 2 秒自动刷新）」，返回这次写进去的文本。"""
        text = UPDATED_TEXT_FMT % _now_hms()
        try:
            self.lbl_updated.configure(text=text)
        except Exception:  # noqa: BLE001
            pass
        return text

    def refresh(self, reason: str = "manual") -> list[dict]:
        """★ 在线 → 拉服务器；离线 → 重读本地 users.json 缓存；然后只更新变化的行。"""
        if self._closed:
            return list(self.rows)
        self.refresh_count += 1
        rows = self._reload_rows()
        self.rows = rows
        self._sync_rows(rows)
        self._rows_cache = self.rows
        self._touch_updated_label()
        self._render_mode_banner()
        self.flash(f"共 {len(rows)} 个账号" + ("（服务器）" if self.server_ok else "（本地缓存）"))
        return rows

    # ---------- v1.0.26：每 2 秒自动刷新 ----------
    def _schedule_refresh(self):
        """排下一次自动刷新（`after(2000, ...)`）；窗口已关/已停用 → 不再排。"""
        if self._closed or not self.auto_refresh_enabled:
            return None
        try:
            job = self.win.after(AUTO_REFRESH_MS, self._tick_refresh)
        except Exception:  # noqa: BLE001
            return None
        self._after_job = job
        self._after_ids.append(job)
        return job

    def _tick_refresh(self) -> bool:
        """自动刷新的一拍：**重读磁盘** → 更新表格/时间文本 → 排下一拍。"""
        job = self._after_job
        self._after_job = None
        if job is not None:
            # 自己那一拍已经执行完了；`after_cancel` 在这里是幂等的 no-op。
            # 如果是被**手动**调用（测试/其它代码），这一步顺手把还挂着的那一拍取消掉，
            # 保证任何时刻只有 1 个待执行的 after（不会出现两条刷新链）。
            try:
                self.win.after_cancel(job)
            except Exception:  # noqa: BLE001
                pass
            try:
                self._after_ids.remove(job)
            except ValueError:
                pass
        if self._closed:
            return False
        self.auto_refresh_count += 1
        try:
            self.refresh(reason="auto")
        except Exception as exc:  # noqa: BLE001
            if self.log is not None:
                try:
                    self.log.debug("管理面板自动刷新失败（忽略）：%s", exc)
                except Exception:  # noqa: BLE001
                    pass
        self._schedule_refresh()
        return True

    def pending_after_ids(self) -> list[str]:
        """还没执行的 after id（单测用它断言"关窗后没有残留 after"）。"""
        return list(self._after_ids)

    def _cancel_after(self) -> None:
        for job in list(self._after_ids):
            try:
                self.win.after_cancel(job)
            except Exception:  # noqa: BLE001
                pass
        self._after_ids = []
        self._after_job = None

    def _on_destroy(self, event=None) -> None:
        """窗口被销毁（不管是点 × 还是程序退出）→ 取消 after。"""
        try:
            if event is not None and getattr(event, "widget", None) is not self.win:
                return
        except Exception:  # noqa: BLE001
            pass
        self._closed = True
        self._cancel_after()

    def close(self) -> None:
        """关面板：先取消自动刷新（after），再销毁窗口。"""
        self._closed = True
        self._cancel_after()
        try:
            self.win.destroy()
        except Exception:  # noqa: BLE001
            pass

    # 给测试/外部读表格内容用（不走控件）：
    def table_rows(self) -> list[tuple]:
        out = []
        for iid in self.tree.get_children(""):
            out.append(tuple(self.tree.item(iid, "values")) + (self.tree.item(iid, "text"),))
        return out

    def selected_account(self) -> str:
        sel = self.tree.selection() if hasattr(self.tree, "selection") else ()
        if not sel:
            return ""
        values = self.tree.item(sel[0], "values")
        return str(values[1]) if len(values) > 1 else ""

    def select_account(self, account: str) -> bool:
        iid = self.row_ids.get(str(account))
        if not iid:
            return False
        self.tree.selection_set(iid)
        return True

    # ---------- 增删改（★ v1.0.27：在线走服务器；离线**只读**） ----------
    def _offline_refuse(self) -> tuple[bool, str]:
        msg = "当前离线：修改不会同步到服务器（本面板只读）"
        self.flash(msg)
        return False, msg

    def _sync_local_cache(self) -> int:
        """改完服务器 → 把服务器数据写回本地 users.json（离线兜底缓存）。"""
        rows = self._server_rows()
        if rows is None:
            return 0
        try:
            return int(accounts_api.sync_cache_from_server(rows, store=self.store) or 0)
        except Exception:  # noqa: BLE001
            return 0

    def do_add(self, data: dict) -> tuple[bool, str]:
        data = data or {}
        account = str(data.get("account") or "").strip()
        password = str(data.get("password") or "")
        nickname = str(data.get("nickname") or "")
        level = str(data.get("level") or "member")
        if self.readonly:
            return self._offline_refuse()
        creds = self._admin_creds()
        if creds is None:
            return False, "拿不到开发程序员密码，无法调用服务器"
        res = self.api.admin_user(creds[0], creds[1], "add", account,
                                  nickname=nickname, level=level, password=password)
        if not res.get("ok"):
            return False, str(res.get("error") or "服务器拒绝")
        self._sync_local_cache()
        return True, str((res.get("data") or {}).get("message") or ("已新增账号 %s" % account))

    def do_edit(self, account: str, data: dict) -> tuple[bool, str]:
        data = data or {}
        acc = str(account or "").strip()
        if self.readonly:
            return self._offline_refuse()
        creds = self._admin_creds()
        if creds is None:
            return False, "拿不到开发程序员密码，无法调用服务器"
        nickname = str(data.get("nickname")) if data.get("nickname") is not None else None
        level = str(data.get("level")) if data.get("level") is not None else None
        password = str(data.get("password")) if data.get("password") is not None else None
        # 一次性改多字段：服务器接口一次只认一批，所以「密码」走 set_password，其余走 user(update)
        if password is not None:
            res = self.api.admin_set_password(creds[0], creds[1], acc, password)
            if not res.get("ok"):
                return False, str(res.get("error") or "服务器拒绝")
        if nickname is not None or level is not None:
            res = self.api.admin_user(creds[0], creds[1], "update", acc,
                                      nickname=nickname, level=level)
            if not res.get("ok"):
                return False, str(res.get("error") or "服务器拒绝")
        self._sync_local_cache()
        return True, "已更新账号 %s" % acc

    def open_add_dialog(self) -> UserForm:
        def submit(data: dict) -> tuple[bool, str]:
            ok, msg = self.do_add(data)
            if ok:
                self.refresh()
                self.flash(msg)
            return ok, msg

        return UserForm(self.win, self.colors, self.store, mode="add", on_submit=submit)

    def open_edit_dialog(self, account: str = "") -> UserForm | None:
        acc = str(account or self.selected_account() or "")
        row = next((r for r in (self.rows or []) if str(r.get("account") or "") == acc), None)
        user = dict(row) if row is not None else self.store.get(acc)
        if not user:
            self.flash("先在上面选一个账号（点一下那一行）")
            return None
        # 在线时密码用**服务器上的明文**（本地缓存可能是旧的）
        user.setdefault("pwd_plain", user.get("password") or self.store.plain_password(acc))

        def submit(data: dict) -> tuple[bool, str]:
            ok, msg = self.do_edit(acc, data)
            if ok:
                self.refresh()
                self.flash(msg)
            return ok, msg

        form = UserForm(self.win, self.colors, self.store, mode="edit", user=user,
                        on_submit=submit)
        if user.get("pwd_plain"):
            try:
                form.password_var.set(str(user["pwd_plain"]))
            except Exception:  # noqa: BLE001
                pass
        return form

    def delete_selected(self, confirm=None) -> bool:
        """删除选中账号（**二次确认** + **不能删自己**；在线走服务器）。"""
        acc = self.selected_account()
        if not acc:
            self.flash("先选一个账号再点删除")
            return False
        if acc == self.actor:
            self.flash("不能删除自己（当前登录的账号）")
            return False
        if self.readonly:
            ok, msg = self._offline_refuse()
            return False
        if confirm is None:
            try:
                yes = messagebox.askyesno(
                    "确认删除",
                    f"确定要删除账号「{acc}」吗？\n\n账号 {acc} 删掉后就不能再用它登录了"
                    "（**服务器为准，所有电脑立即生效**；本地 users.json 也会同步）。",
                    parent=self.win,
                )
            except Exception:  # noqa: BLE001
                yes = False
        else:
            yes = bool(confirm)
        if not yes:
            return False
        creds = self._admin_creds()
        if creds is None:
            self.flash("拿不到开发程序员密码，无法调用服务器")
            return False
        res = self.api.admin_user(creds[0], creds[1], "delete", acc)
        ok = bool(res.get("ok"))
        msg = str((res.get("data") or {}).get("message") or res.get("error") or "")
        self.flash(msg or ("已删除账号 %s" % acc))
        if ok:
            self._sync_local_cache()
            self.refresh()
        return ok

    def do_kick(self) -> bool:
        """★ v1.0.27：**强制下线**（选中账号 → 服务器让它所有 token 立刻失效）。"""
        acc = self.selected_account()
        if not acc:
            self.flash("先选一个账号再点「强制下线」")
            return False
        if self.readonly:
            return self._offline_refuse()[0]
        creds = self._admin_creds()
        if creds is None:
            self.flash("拿不到开发程序员密码，无法调用服务器")
            return False
        try:
            res = self.api.admin_kick(creds[0], creds[1], acc)
        except Exception as exc:  # noqa: BLE001
            self.flash("强制下线失败：%s" % exc)
            return False
        ok = bool(res.get("ok"))
        msg = str((res.get("data") or {}).get("message") or res.get("error") or "")
        self.kicked_count += 1 if ok else 0
        self.flash(msg or ("已把账号 %s 踢下线" % acc))
        if self.log is not None:
            try:
                self.log.warning("管理面板「强制下线」：账号 %s → %s", acc, msg or res.get("error"))
            except Exception:  # noqa: BLE001
                pass
        if ok:
            self.refresh()
        return ok

    def show_history(self, account: str = "") -> str:
        """弹窗列出该账号的登录记录（★ 在线时带设备/主机/IP/最近心跳）。"""
        acc = str(account or self.selected_account() or "")
        c = self.colors
        row = next((r for r in (self.rows or []) if str(r.get("account") or "") == acc), None)
        user = self.store.get(acc) or {}
        if row is None and not user:
            self.flash("先选一个账号")
            return ""
        hist = list((row or user).get("login_history") or [])
        lines = ["%d. %s" % (i, t) for i, t in enumerate(hist, 1)]
        if self.online and row is not None and self.server_ok:
            sessions = row.get("sessions") or []
            lines.append("")
            lines.append("—— 登录会话（服务器记录）——")
            for s in sessions:
                lines.append("设备 %s ｜ 主机 %s ｜ IP %s ｜ 登录 %s ｜ 最近心跳 %s ｜ %s" % (
                    s.get("device_id") or "-", s.get("host") or "-", s.get("ip") or "-",
                    s.get("issued_at") or "-", s.get("last_beat") or "-",
                    "在线" if s.get("online") else ("已踢下线" if s.get("kicked") else "离线")))
        text = "\n".join(lines) or "（这个账号还没有登录记录）"
        nick = str((row or user).get("nickname") or acc)
        self.flash("「%s」登录记录 %d 条" % (nick, len(hist)))
        try:
            win = tk.Toplevel(self.win)
            win.title("登录历史 · %s" % acc)
            win.configure(bg=c["bg"])
            win.geometry("720x460")
            tk.Label(win, text="%s（%s）最近 %d 次登录" % (nick, acc, len(hist)),
                     bg=c["bg"], fg=c["text"], font=FONT).pack(anchor="w", padx=14, pady=(12, 6))
            box = tk.Text(win, bg=c["chip"], fg=c["text"], relief="flat", font=FONT_S,
                          wrap="none", height=18)
            box.pack(fill="both", expand=True, padx=14, pady=(0, 12))
            box.insert("1.0", text)
            box.configure(state="disabled")
        except Exception as exc:  # noqa: BLE001
            if self.log is not None:
                try:
                    self.log.debug("弹登录历史窗口失败：%s", exc)
                except Exception:  # noqa: BLE001
                    pass
        return text


def open_admin_panel(app, parent=None) -> AdminPanel | None:
    """打开管理面板（**权限校验**：非开发程序员直接拒绝，连窗口都不建）。"""
    actor = getattr(app, "user", None) or users_mod.current()
    if not users_mod.can_manage_users((actor or {}).get("level")):
        return None
    return AdminPanel(app, parent=parent)


# ============================================================
#  👤 我的账号（每人改自己）
# ============================================================
class MyAccountWindow:
    """改昵称 / 换头像 / 改密码（只改**自己**）。"""

    def __init__(self, app) -> None:
        self.app = app
        self.colors = colors_with(getattr(app, "_ui_colors", lambda: None)())
        self.store = getattr(app, "users", None) or users_mod.get_store()
        self.log = getattr(app, "log", None)
        self.account = str((getattr(app, "user", None) or {}).get("account")
                           or users_mod.current_account())
        # ★ v1.0.27：在线 + 开发程序员 → 改密码走服务器（对所有电脑生效）
        self.api = getattr(app, "accounts_api", None) or accounts_api
        self.online = bool(getattr(app, "net_online", False))
        self._photo = None
        c = self.colors

        self.win = tk.Toplevel(app.root)
        self.win.title(f"👤 我的账号 · {self.account}")
        self.win.configure(bg=c["bg"])
        self.win.geometry("480x470")
        try:
            self.win.transient(app.root)
        except Exception:  # noqa: BLE001
            pass

        tk.Label(self.win, text="👤 我的账号", bg=c["bg"], fg=c["text"],
                 font=FONT_B).pack(anchor="w", padx=18, pady=(14, 2))

        top = tk.Frame(self.win, bg=c["card"])
        top.pack(fill="x", padx=18, pady=(6, 0))
        self.lbl_avatar = tk.Label(top, text="?", bg=c["card2"], fg=c["text"], font=FONT_B,
                                   width=4, height=2)
        self.lbl_avatar.pack(side="left", padx=(12, 10), pady=10)
        info = tk.Frame(top, bg=c["card"])
        info.pack(side="left", fill="x", expand=True)
        self.lbl_name = tk.Label(info, text="", bg=c["card"], fg=c["text"], font=FONT, anchor="w")
        self.lbl_name.pack(fill="x", pady=(10, 2))
        self.lbl_level = tk.Label(info, text="", bg=c["card"], fg=c["muted"], font=FONT_S, anchor="w")
        self.lbl_level.pack(fill="x", pady=(0, 10))
        tk.Button(top, text="换头像…", command=self.pick_avatar, bg=c["card2"], fg=c["text"],
                  relief="flat", font=FONT_S, padx=10, pady=4, cursor="hand2").pack(side="right", padx=12)

        # ---------- 昵称 ----------
        box1 = tk.Frame(self.win, bg=c["card"])
        box1.pack(fill="x", padx=18, pady=(10, 0))
        tk.Label(box1, text="昵称", bg=c["card"], fg=c["muted"], font=FONT_S, anchor="w").pack(
            fill="x", padx=12, pady=(10, 2))
        self.nickname_var = tk.StringVar(value="")
        self.entry_nickname = tk.Entry(box1, textvariable=self.nickname_var, bg=c["chip"], fg=c["text"],
                                       insertbackground=c["text"], relief="flat", font=FONT)
        self.entry_nickname.pack(fill="x", padx=12, pady=(0, 8), ipady=4)
        self.btn_save_nick = tk.Button(box1, text="保存昵称", command=self.save_nickname,
                                       bg=c["accent"], fg="#ffffff", relief="flat", font=FONT_S,
                                       padx=12, pady=4, cursor="hand2")
        self.btn_save_nick.pack(anchor="e", padx=12, pady=(0, 10))

        # ---------- 密码 ----------
        box2 = tk.Frame(self.win, bg=c["card"])
        box2.pack(fill="x", padx=18, pady=(10, 0))
        tk.Label(box2, text="改密码", bg=c["card"], fg=c["muted"], font=FONT_S, anchor="w").pack(
            fill="x", padx=12, pady=(10, 2))
        self.old_var = tk.StringVar(value="")
        self.new_var = tk.StringVar(value="")
        self.new2_var = tk.StringVar(value="")
        self.entry_old = self._pwd_row(box2, "旧密码", self.old_var, first=True)
        self.entry_new = self._pwd_row(box2, "新密码", self.new_var)
        self.entry_new2 = self._pwd_row(box2, "确认新密码", self.new2_var)
        self.btn_save_pwd = tk.Button(box2, text="保存密码", command=self.save_password,
                                      bg=c["accent"], fg="#ffffff", relief="flat", font=FONT_S,
                                      padx=12, pady=4, cursor="hand2")
        self.btn_save_pwd.pack(anchor="e", padx=12, pady=(4, 10))

        self.msg_var = tk.StringVar(value="")
        tk.Label(self.win, textvariable=self.msg_var, bg=c["bg"], fg=c["muted"], font=FONT_S,
                 anchor="w").pack(fill="x", padx=20, pady=(8, 12))

        self.refresh()

    def _pwd_row(self, parent, label: str, var: tk.StringVar, first: bool = False) -> tk.Entry:
        c = self.colors
        row = tk.Frame(parent, bg=c["card"])
        row.pack(fill="x", padx=12, pady=(4 if not first else 0, 4))
        tk.Label(row, text=label, bg=c["card"], fg=c["muted"], width=8, anchor="w",
                 font=FONT_S).pack(side="left")
        entry = tk.Entry(row, textvariable=var, show="*", bg=c["chip"], fg=c["text"],
                         insertbackground=c["text"], relief="flat", font=FONT)
        entry.pack(side="left", fill="x", expand=True, ipady=4, padx=(4, 0))
        return entry

    # ---------- 刷新 ----------
    def refresh(self) -> None:
        user = self.store.get(self.account) or {}
        nick = str(user.get("nickname") or self.account)
        self.nickname_var.set(nick)
        self.lbl_name.configure(text=f"{nick}（{self.account}）")
        self.lbl_level.configure(text=f"等级：{users_mod.level_cn(user.get('level'))}")
        photo = thumb_photo(self.store.avatar_file(self.account), 44)
        if photo is not None:
            self._photo = photo
            self.lbl_avatar.configure(image=photo, text="", width=0, height=0)
        else:
            self._photo = None
            self.lbl_avatar.configure(image="", text=first_letter(nick), width=3, height=1)

    def flash(self, text: str) -> None:
        try:
            self.msg_var.set(str(text or ""))
        except Exception:  # noqa: BLE001
            pass

    # ---------- 动作 ----------
    def save_nickname(self, nickname: str = "") -> bool:
        name = str(nickname or self.nickname_var.get() or "").strip()
        ok, msg = self.store.set_nickname(self.account, name)
        self.flash(msg)
        if ok:
            self.refresh()
            self._notify_app()
        return ok

    def save_password(self, old: str = "", new: str = "", new2: str = "") -> bool:
        old_pwd = str(old or self.old_var.get() or "")
        new_pwd = str(new or self.new_var.get() or "")
        again = str(new2 or self.new2_var.get() or "")
        if not old_pwd:
            self.flash("请先填旧密码")
            return False
        if not new_pwd:
            self.flash("请填新密码")
            return False
        if new_pwd != again:
            self.flash("两次输入的新密码不一样")
            return False
        # ★ v1.0.27：在线 + 开发程序员 → 先改服务器（**以服务器为准**），再同步本地缓存
        if self.online:
            try:
                me = self.store.get(self.account) or {}
                if users_mod.can_manage_users(me.get("level")):
                    old_pwd_ok = self.store.verify(self.account, old_pwd)
                    if not old_pwd_ok:
                        self.flash("旧密码不对")
                        return False
                    res = self.api.admin_set_password(self.account, old_pwd,
                                                      self.account, new_pwd)
                    if res.get("ok"):
                        users = self.api.admin_users(self.account, new_pwd)
                        if users.get("ok"):
                            accounts_api.sync_cache_from_server(users.get("users") or [],
                                                                store=self.store)
                        else:
                            self.store.set_password(self.account, new_pwd,
                                                    old_password=old_pwd)
                        self.flash("密码已修改（服务器为准，所有电脑立即生效）：下次登录请用新密码")
                        for v in (self.old_var, self.new_var, self.new2_var):
                            v.set("")
                        return True
                    self.flash("改密码失败：%s" % (res.get("error") or "服务器拒绝"))
                    return False
            except Exception as exc:  # noqa: BLE001
                self.flash("改密码失败：%s" % exc)
                return False
        ok, msg = self.store.set_password(self.account, new_pwd, old_password=old_pwd)
        self.flash(msg + ("（下次登录请用新密码）" if ok else ""))
        if ok:
            for v in (self.old_var, self.new_var, self.new2_var):
                v.set("")
        return ok

    def pick_avatar(self, path: str = "") -> bool:
        src = str(path or "")
        if not src:
            try:
                src = filedialog.askopenfilename(
                    title="选一张头像",
                    filetypes=[("图片", "*.png *.jpg *.jpeg *.webp *.gif *.bmp"), ("所有文件", "*.*")],
                    parent=self.win,
                )
            except Exception:  # noqa: BLE001
                src = ""
        if not src:
            return False
        ok, msg = self.store.set_avatar(self.account, src)
        self.flash(msg)
        if ok:
            self.refresh()
            self._notify_app()
        return ok

    def _notify_app(self) -> None:
        """改完立刻反映到主界面顶部（昵称/头像）。"""
        for name in ("refresh_user_chip", "_refresh_user_chip"):
            fn = getattr(self.app, name, None)
            if callable(fn):
                try:
                    fn()
                except Exception:  # noqa: BLE001
                    pass
                break


def open_my_account(app) -> MyAccountWindow:
    return MyAccountWindow(app)
