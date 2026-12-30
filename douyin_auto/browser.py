"""浏览器会话：启动 Playwright、持久化登录态、出错留证。"""

from __future__ import annotations

import os
import threading
from datetime import datetime
from pathlib import Path

from playwright.sync_api import BrowserContext, Page, sync_playwright
from playwright.sync_api import Error as PWError

CHROME_PATHS = [
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    r"<USER_HOME>\AppData\Local\Google\Chrome\Application\chrome.exe",
]
EDGE_PATHS = [
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
]

# 抹掉最常见的自动化痕迹
STEALTH_JS = """
Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
Object.defineProperty(navigator, 'languages', { get: () => ['zh-CN', 'zh', 'en'] });
Object.defineProperty(navigator, 'plugins', { get: () => [1, 2, 3, 4, 5] });
window.chrome = window.chrome || { runtime: {} };
"""

#: ★ v1.0.31（本轮·真机数据驱动）：**禁止页面自己把浏览器窗口"叫"到前台**。
#: 真机第 1 次验收跑抓到：导航/页面加载之后窗口被**还原成 normal** 6 次
#: （`8.4~13.2s`，单次最长 **750ms**，明显不是我们干的 —— 我们只调 sink / minimize）。
#: 这类"页面自己抢窗口"的常见来源：`window.focus()`、原生 `alert/confirm/prompt/print`、
#: `window.open`（新窗口会激活窗口）、`requestFullscreen`。用户口径是「除验证码/点任务栏/
#: Ctrl+Alt+D/扫码登录，窗口绝不出现」，所以这些一律**在页面里挡掉**。
#: ★ 另外还要挡 `window.close()`：真机第 3 次验收跑里，一次导航后 `page close` 事件突然出现、
#:   Chrome `exit_type=Normal` 干净退出 —— 只剩一个标签的窗口被页面关掉，整条自动化就没了。
#: 副作用（如实写进报告）：站点如果靠 alert 提示、靠 window.open 弹登录窗，会拿不到提示；
#: 抖音的登录是页内二维码，不受影响。
NO_WINDOW_ACTIVATION_JS = r"""
(function () {
  try {
    var noop = function () { return undefined; };
    try { Object.defineProperty(window, 'focus', { configurable: true, value: noop }); } catch (e) {}
    try { Object.defineProperty(window, 'blur', { configurable: true, value: noop }); } catch (e) {}
    try {
      window.alert = function () { return undefined; };
      window.confirm = function () { return false; };
      window.prompt = function () { return null; };
      window.print = function () { return undefined; };
    } catch (e) {}
    // ★ v1.0.31：**绝不允许页面把窗口关掉**（真机第 3 次验收跑就是在这里栽的：
    //   一次导航之后 `page close` 事件突然出现、Chrome `exit_type=Normal` 干净退出 →
    //   只剩一个标签的窗口被关掉，整条自动化跟着没了）。
    try { Object.defineProperty(window, 'close', { configurable: true, value: noop }); } catch (e) {}
    try { window.close = noop; } catch (e) {}
    try { window.open = function () { return null; }; } catch (e) {}
    try {
      if (window.Element && Element.prototype) {
        Element.prototype.requestFullscreen = function () {
          return Promise.reject(new Error('blocked: fullscreen'));
        };
        if (Element.prototype.webkitRequestFullscreen) {
          Element.prototype.webkitRequestFullscreen = noop;
        }
      }
    } catch (e) {}
  } catch (e) {}
})();
"""

#: ★ v1.0.13（P0·问题 2）：窗口**从创建那一刻起**就在屏幕外（不是"先出现再最小化"）。
#: 刻意用**正的大坐标**而不是 `-32000,-32000`：负坐标会被 Windows 当成"最小化启动"，
#: 任务栏上不出现按钮 → 用户连手动调出来过验证码都做不到；
#: 正的大坐标只是"画在可视区之外"，任务栏按钮照常在。
OFFSCREEN_WINDOW_POSITION = "20000,20000"

#: ★ v1.0.13：`Target.createTarget` 建出来的页面**多久之内**必须出现在 `context.pages`
#: 里（超时也返回，只是记一行 debug —— 绝不因为等不到就把新标签丢掉）。
NEW_PAGE_APPEAR_TIMEOUT = 3.0

#: ★ v1.0.24（任务 1）：**开新标签期间"抑制手动激活检测"的秒数**。
#: 为什么必须有这一段（用户报的现象："窗口里打开新标签时**偶尔弹一下再迅速关闭**"）：
#:   后台建标签时 Chrome 自己会把窗口从 minimized 翻成 normal 一瞬；那一刻
#:   `focus.enforce_minimized()` 读到 normal → 被当成"用户手动点了窗口" →
#:   `move_onscreen(front=True)` + `bring_window_front()`（就是"弹一下"）→
#:   下一秒看门狗/复核又把它按回去（就是"迅速关闭"）。
#: 所以整段创建（含创建后的复核）都要用 `focus.suppress_detect(True)` 罩住：
#:   这期间的 normal **不是用户点的**，只允许"按回最小化"，绝不允许"抬到前台"。
NEW_TAB_SUPPRESS_SECONDS = 8.0


def _first_existing(paths: list[str]) -> str | None:
    for p in paths:
        if Path(p).exists():
            return p
    return None


def detect_installed_browser() -> tuple[str | None, str | None]:
    return _first_existing(CHROME_PATHS), _first_existing(EDGE_PATHS)


def resolve_channel(cfg, logger) -> str | None:
    """决定用哪个浏览器内核。

    auto  -> 本机 Chrome > 本机 Edge > Playwright 自带 Chromium
    另外也支持直接写 chrome / msedge / chromium / "" 。
    """
    channel = (cfg.browser.channel or "").strip().lower()
    chrome, edge = detect_installed_browser()

    if channel in ("auto", ""):
        if chrome:
            return "chrome"
        if edge:
            return "msedge"
        return None
    if channel in ("none", "chromium", "bundled", "playwright"):
        return None
    if channel == "chrome" and not chrome:
        logger.warning("配置要求用 Chrome，但本机没找到，改用内置 Chromium")
        return None
    if channel == "msedge" and not edge:
        logger.warning("配置要求用 Edge，但本机没找到，改用内置 Chromium")
        return None
    return channel


def build_start_args(b) -> list:
    """**启动参数**（抽成纯函数，单测直接断言，不碰浏览器）。

    ★ v1.0.28（本轮·P0）：**不再带 `--window-position=20000,20000`**。
      用户原话：「对于屏幕底下那一栏（**任务栏**）的项目，我**还是无法点击打开窗口**，
      你**锁得太死了**，请让我可以打开屏幕栏底下被锁着的窗口。」
      已确认口径①：**平时窗口只"最小化"，绝不"隐藏"**（保证任务栏有真实图标、点一下能还原）。

      历史（为什么以前有这个参数）：v1.0.13 为了让"切换账号/目标不弹窗"，把窗口画到
      `20000,20000`（屏幕外）。真机后果正是用户报的"点任务栏打不开"：**你点任务栏还原窗口时，
      Chrome 把它还原在同一个离屏坐标 → 屏幕上看不见**。
      所以本版把这个"离屏隐藏"整体去掉：窗口就画在正常位置，拿到页面后**立刻只做最小化**
      （`focus.minimize_window` → CDP `windowState=minimized` + Win32 `ShowWindow(SW_MINIMIZE)`）。

      `browser.offscreen_start` 这个配置项**已废弃**：留着只为兼容老配置（读得到、不再生效）。
    """
    args = [
        "--disable-blink-features=AutomationControlled",
        "--no-default-browser-check",
        "--no-first-run",
        "--disable-infobars",
        # ★ v1.0.7：顺手压掉 Chrome 的「恢复页面 / 未正常关闭」气泡
        #   （用户看到的那种"要不要恢复上次的页面"提示；防御性加上，不占时间）
        "--hide-crash-restore-bubble",
        "--disable-session-crashed-bubble",
        "--lang=zh-CN",
    ]
    if not b.headless:
        args.append(f"--window-size={b.window_width},{b.window_height}")
        # ★ v1.0.28：**刻意不加 `--window-position=20000,20000`**（那就是"隐藏窗口"）。
        #   窗口正常画在屏幕内，紧接着由 `hide_window_at_start()` 只做**最小化**。
    return args


class BrowserSession:
    """with BrowserSession(cfg, log) as session: session.page ...

    stop_token : 传进来就登记到这个停止令牌上 —— 用户点「停止运行」时，
                 看门狗会**从别的线程**调用 force_close() 立刻关掉这个上下文，
                 把卡在 Playwright 阻塞调用里的线程踢出来（v1.5.0 强制停止第 1 层）。
    """

    def __init__(self, cfg, logger, stop_token=None):
        self.cfg = cfg
        self.log = logger
        self.stop_token = stop_token
        self._pw = None
        self.context: BrowserContext | None = None
        self.page: Page | None = None
        self._temp_redirected = False
        self._closed = False          # 正常关闭过
        self._force_closed = False    # 被"强制停止"关过
        # ★ v1.5.4（推荐功能）：额外标签页（搜索结果页 + 目标主页两个标签页时用）
        self._allow_new_pages = False
        self._extra_pages: list[Page] = []
        # ★ v1.0.31（本轮·A）：**单标签模式**（自动化全程只用一个标签）。
        #   上一轮真机实测：Chrome 上"后台新标签（CDP createTarget background=true）"这条路
        #   走不通（target 不出现在 `context.pages`）→ 退回前台 new_page → 前台被抢
        #   （204 次采样里 127 次前台是我们的窗口）。本轮换思路：**自动化流程不再开新标签**，
        #   所有导航都在"当前工作标签"里做。`single_tab=False` 只留给手工调试用。
        self.single_tab = True
        #: ★ v1.0.31：单标签模式下"被要求新开标签"发生过几次（单测/日志核对用；
        #: 恒等于 0 才是我们要的状态 —— 0 = 一次都没建过新标签）
        self.new_tab_requests = 0
        #: ★ v1.0.31：真正建过几个标签（唯一允许的例外：窗口里一个都没有时建 1 个）
        self.created_tabs = 0
        #: ★ v1.0.31：导航次数（日志/单测核对用）
        self.navigate_count = 0
        # ★ v1.0.7：**我们自己开出来的标签页**（切换目标时新开的入口页）——
        #   弹窗拦截绝不能把它们当成"站点乱弹的页"关掉。
        self._own_pages: set[int] = set()
        # ★ v1.0.7：切换目标用的本子（tabswitch.py 维护；旧标签要等新页面就绪才关）
        self.target_pages: list = []
        self.last_target_label = ""
        self.captcha_page = None            # 验证码所在的标签页（绝不能被关掉）
        self.window_minimized = False
        # ★ v1.0.7：窗口复用计数 —— 这个窗口启动了几次（恒为 1 = 全程没关窗/开窗）
        self._launches = 0
        self._pool_key = ""
        self._stop_label = (getattr(cfg.browser, "artifact_tag", "") or "").strip()
        try:
            self._profile = str(cfg.user_data_dir)
        except Exception:  # noqa: BLE001
            self._profile = ""

    # ---------- 临时目录兜底 ----------
    def _looks_like_temp_problem(self, exc: Exception) -> bool:
        msg = str(exc)
        return ("mkdtemp" in msg) or ("EPERM" in msg and "emp" in msg)

    def _use_workspace_temp(self) -> None:
        """把 TEMP/TMP 指到项目内的 .tmp，规避受限环境里临时目录不让写的问题。"""
        tmp = self.cfg.abspath(".tmp")
        (tmp / "playwright").mkdir(parents=True, exist_ok=True)
        os.environ["TEMP"] = str(tmp)
        os.environ["TMP"] = str(tmp)
        self._temp_redirected = True
        self.log.warning("临时目录不可用，已改用项目内目录：%s", tmp)

    # ---------- 生命周期 ----------
    def start(self) -> "BrowserSession":
        b = self.cfg.browser
        channel = resolve_channel(self.cfg, self.log)
        profile_dir = self.cfg.user_data_dir
        profile_dir.mkdir(parents=True, exist_ok=True)

        # ★ v1.5.4（任务 2「加强登录态持久化」）：
        #   ① 启动前清掉上一次 force-kill 留下的锁文件（SingletonLock / lockfile …）——
        #      这是登录态"莫名丢失"的常见原因之一，只删锁文件，**绝不碰 Cookies 等登录态文件**；
        #   ② 浏览器**还没启动**（正是做快照的时机）→ 按配置给这个账号做一份登录态快照。
        try:
            from .login_state import clean_profile_locks, snapshot_login_state

            clean_profile_locks(profile_dir, self.log)
            if bool(getattr(b, "login_backup_enabled", True)):
                snap = snapshot_login_state(
                    profile_dir,
                    keep=int(getattr(b, "login_backup_keep", 5) or 5),
                    logger=self.log,
                    interval_hours=float(getattr(b, "login_backup_interval_hours", 24.0) or 24.0),
                )
                if snap.get("created"):
                    self.log.info(
                        "登录态已自动备份到 %s（保留最近 %s 份，登录态丢了可以用它恢复）",
                        snap.get("path"),
                        getattr(b, "login_backup_keep", 5),
                    )
                elif snap.get("skipped") and "不在账号库" not in str(snap.get("skipped")):
                    self.log.debug("本次没做登录态快照：%s", snap.get("skipped"))
        except Exception as exc:  # noqa: BLE001 - 备份失败绝不影响启动
            self.log.debug("登录态快照/锁清理出错（忽略）：%s", exc)

        self.log.info("启动浏览器：engine=%s channel=%s headless=%s", b.engine, channel or "内置chromium", b.headless)
        self.log.info("用户目录（登录态保存在这里）：%s", profile_dir)

        args = build_start_args(b)
        if (not b.headless) and any(str(a).startswith("--window-position=") for a in args):
            self.log.info("窗口从创建起就藏在屏幕外（%s）+ 启动后立刻最小化 → 全程不会弹到屏幕上；"
                          "只有验证码才会（并且需要你手动从任务栏调出来）",
                          OFFSCREEN_WINDOW_POSITION)

        # ★ 省内存模式（config.browser.low_memory / 控制台那个勾选框）：
        #   不加载图片（--blink-settings=imagesEnabled=false，抖音的点赞/收藏/评论都是 DOM 操作，
        #   跟图片没关系，省内存效果最明显）+ 禁 GPU/扩展/后台联网 + 限制 V8 堆大小。
        #   代价：页面看起来是"空图"，但功能不受影响。
        low_memory = bool(getattr(b, "low_memory", False))
        # ★ v1.5.3：使用 GPU 加速（config.browser.use_gpu / 控制台勾选框，在「省内存模式」下方）。
        #   ⚠️ 诚实说明：GPU 加速省的是 **CPU 渲染负担**（界面更流畅），**不会降低内存**；
        #   想省内存请用 low_memory。两者互斥：同时为 true 时以 GPU 优先并自动关掉省内存的 --disable-gpu。
        use_gpu = bool(getattr(b, "use_gpu", False))
        if low_memory and use_gpu:
            self.log.warning(
                "「省内存模式」和「使用 GPU 加速」是互斥的：这次以 **GPU 加速** 为准"
                "（不加 --disable-gpu，省内存模式剩下的参数照旧保留）。"
                "提醒：GPU 加速省的是 CPU 渲染负担，**不会降低内存占用**；要省内存请关掉 GPU。"
            )
        if low_memory:
            low_mem_args = [
                "--disable-extensions",
                "--disable-background-networking",
                "--disable-features=Translate,BackForwardCache",
                "--blink-settings=imagesEnabled=false",
                "--js-flags=--max-old-space-size=512",
            ]
            if not use_gpu:
                low_mem_args.insert(0, "--disable-gpu")
            else:
                low_mem_args.insert(0, "--enable-gpu")   # 省内存模式下也要 GPU：显式打开
            args.extend(low_mem_args)
            self.log.info(
                "省内存模式已开启：不加载图片 + %s扩展/后台联网 + V8 堆上限 512MB"
                "（点赞/收藏/评论不受影响，只是页面看起来是空图）",
                "GPU 加速（不加 --disable-gpu）+ 禁" if use_gpu else "禁 GPU/",
            )
        if use_gpu:
            gpu_args = [
                "--ignore-gpu-blocklist",
                "--enable-gpu-rasterization",
                "--enable-zero-copy",
                "--use-angle=d3d11",
                "--enable-accelerated-video-decode",
            ]
            for a in gpu_args:
                if a not in args:
                    args.append(a)
            self.log.info(
                "GPU 加速已开启：不加 --disable-gpu + %s；"
                "⚠️ 它省的是 **CPU 渲染负担**（界面更流畅），**不会降低内存占用**（要省内存请用「省内存模式」）",
                " ".join(gpu_args),
            )
            self.log.info("本次 Chrome 参数（实际生效）：%s", " ".join(args))

        kwargs = dict(
            user_data_dir=str(profile_dir),
            headless=bool(b.headless),
            slow_mo=int(b.slow_mo or 0),
            locale=b.locale,
            timezone_id=b.timezone,
            viewport={"width": int(b.window_width), "height": int(b.window_height)},
            args=args,
        )
        if b.engine == "chromium":
            # 开着沙箱：避免 Chrome 顶部那条「不受支持的命令行标记 --no-sandbox」警告，
            # 也少一个自动化特征。
            kwargs["chromium_sandbox"] = bool(getattr(b, "chromium_sandbox", True))
        if channel:
            kwargs["channel"] = channel

        self._pw = sync_playwright().start()
        # ★ v1.0.31：**先记下"你原来在用的那个窗口"** —— 稍后把前台交还给它
        #   （真机实测：Chrome 最小化后 `GetForegroundWindow()` 仍然是它；
        #    交还之后才真正做到"前台不是我们的窗口"）。
        try:
            from . import focus as _focus

            _focus.note_foreground()
        except Exception as exc:  # noqa: BLE001
            self.log.debug("记录启动前的前台窗口失败（忽略）：%s", exc)
        try:
            self.context = self._launch_with_fallbacks(kwargs)
        except PWError as exc:
            self._shutdown_playwright()
            raise self._explain_launch_error(exc) from exc
        except RuntimeError:
            self._shutdown_playwright()
            raise

        self.context.set_default_timeout(20000)
        self.context.set_default_navigation_timeout(45000)
        if b.stealth:
            try:
                self.context.add_init_script(STEALTH_JS)
            except Exception as exc:  # noqa: BLE001
                self.log.debug("注入反检测脚本失败（不影响使用）：%s", exc)
        # ★ v1.0.31：**禁止页面自己把窗口叫到前台**（focus / alert / window.open / 全屏）。
        #   只在"平时要后台"的模式下注入（headless 或 keep_minimized=False 时不注入，
        #   避免影响手工调试/不需要后台的场景）。
        if (not b.headless) and getattr(b, "keep_minimized", True):
            try:
                self.context.add_init_script(NO_WINDOW_ACTIVATION_JS)
                self.log.debug("已注入「禁止页面抢窗口焦点」脚本（focus/alert/window.open/fullscreen 全部挡掉）")
            except Exception as exc:  # noqa: BLE001
                self.log.debug("注入「禁止页面抢窗口焦点」脚本失败（不影响使用）：%s", exc)

        self.page = self.context.pages[0] if self.context.pages else self._create_first_page(
            where="启动阶段")
        # ★ v1.0.31：把这个 page 登记到 focus 的"页 → 会话"表（视频页那边只有 page，
        #   验证码/导航后沉底要靠它找回窗口会话），并挂上**每次导航后沉底**的事件钩子。
        self._register_page_with_focus(self.page)
        self._install_nav_guard(self.page)
        # ★ v1.0.13（P0·问题 2）：**启动后立刻**把窗口最小化（不等任何页面加载、不等任何 goto）。
        #   顺序被单测锁死：launch → offscreen/minimize → goto。
        #   （窗口参数已经把它画在屏幕外了，这一步是第二道保险：连"屏幕外的窗口"都不占前台。）
        self.hide_window_at_start()
        # ★ 站点（尤其是抖音的广告/弹窗）会疯狂 window.open，Playwright 会为每个弹窗建一个
        #   页面 → 窗口里就堆出一排 about:blank。这里挂上监听：只要冒出**不是当前工作页**的
        #   新页面，立刻关掉，从源头上杜绝。
        try:
            self._stray_closed = 0

            def _on_new_page(popup):  # noqa: ANN001
                try:
                    if self.page is not None and popup is self.page:
                        return
                    # ★ v1.0.31：**绝不让窗口变成 0 个标签** —— 真机第 3 次验收跑里，
                    #   浏览器在 t≈17 秒"干净退出"（Chrome exit_type=Normal）把整条自动化打断；
                    #   虽然当时的日志证明**不是我们关的**（没有"关掉站点弹出的多余页面"记录），
                    #   这里仍然加一道保险：只剩 1 个标签时**绝不关**（关掉最后一个标签
                    #   = Chrome 关窗 = 浏览器退出，那是灾难性后果）。
                    try:
                        alive_n = len([p for p in list(self.context.pages or [])
                                       if not p.is_closed()])
                        if alive_n <= 1:
                            self.log.warning(
                                "拦到一个新页面但窗口里只剩 %d 个标签 → **不关**（避免把窗口关掉）",
                                alive_n)
                            return
                    except Exception:  # noqa: BLE001
                        pass
                    # ★ v1.0.7：**我们自己开的标签页**（切换目标的新入口页 / 推荐功能的
                    #   目标主页标签）绝不能被这个拦截器关掉 —— 否则"新标签还没用就没了"。
                    try:
                        if id(popup) in self._own_pages:
                            if popup not in self._extra_pages:
                                self._extra_pages.append(popup)
                            self.log.debug("放行我们自己开的标签页（切换目标/作品进入方式）")
                            return
                        for _p in list(self._extra_pages):
                            if popup is _p:
                                return
                    except Exception:  # noqa: BLE001
                        pass
                    # ★ v1.5.4：勾了「推荐功能」时，目标主页是**故意**新开标签页的，
                    #   这一段放行窗口里开出来的页面不关（等工作流自己收编或关闭）。
                    if self._allow_new_pages:
                        if popup not in self._extra_pages:
                            self._extra_pages.append(popup)
                        self.log.debug("放行一个站点新开的标签页（推荐功能：新标签页打开目标主页）")
                        # ★ v1.0.13（P0·问题 2）：站点新开标签之后 Chrome 会把窗口抬回 normal
                        #   → **马上复核一次最小化**（第二个线程里稍等 0.15 秒再查，免得
                        #   "先最小化、紧接着又被 Chrome 激活"）。失败只记日志。
                        self._defer_minimize("站点新开标签后")
                        return
                    popup.close()
                    self._stray_closed += 1
                    if self._stray_closed <= 5 or self._stray_closed % 20 == 0:
                        self.log.debug("已关掉站点弹出的多余页面（累计 %d 个）", self._stray_closed)
                except Exception:  # noqa: BLE001
                    pass
            self.context.on("page", _on_new_page)
        except Exception as exc:  # noqa: BLE001
            self.log.debug("挂载弹窗拦截失败（不影响使用）：%s", exc)
        self._close_blank_pages()   # 顺手关掉多余的 about:blank 空白页
        self._register_close_evidence()   # ★ v1.0.11：外部关闭要留下"是谁关的"证据
        self._register_stop_token()
        return self

    def _register_close_evidence(self) -> None:
        """★ v1.0.11：挂"关闭事件"监听 —— 窗口/页面被关掉时记一条 `close_by=…`。

        判据：
          · 我们自己关的（`session_reuse.release/close_account/close_all` 或
            `force_close()`）→ 会先打上 `_close_by` 标记，日志里就是那个来源；
          · **没有标记** = 外部关闭（用户手动关窗口 / 浏览器崩溃）→ `close_by=user_or_external`。
        """
        from . import alive as _alive

        def _evidence(what: str, detail: str = "") -> None:
            try:
                tag = _alive.close_by_tag(self, default="user_or_external")
                note = ("外部关闭（用户手动关窗口 / 浏览器崩溃），不是本程序关的"
                        if tag == "user_or_external" else "本程序收尾关闭")
                _alive.note_close(self.log, what, tag, f"{note}｜{detail}".strip("｜"))
            except Exception:  # noqa: BLE001
                pass

        try:
            self.context.on("close", lambda *_a: _evidence("浏览器上下文（close 事件）", "窗口关了"))
        except Exception as exc:  # noqa: BLE001
            self.log.debug("挂载上下文关闭监听失败（不影响使用）：%s", exc)
        try:
            if self.page is not None:
                self.page.on("close", lambda *_a: _evidence("当前工作页（close 事件）", "页面关了"))
        except Exception as exc:  # noqa: BLE001
            self.log.debug("挂载页面关闭监听失败（不影响使用）：%s", exc)

    # ---------- ★ v1.5.0：登记到停止令牌（强制停止要用） ----------
    def _register_stop_token(self) -> None:
        tok = self.stop_token
        if tok is None:
            return
        try:
            tok.register_session(self)
            self.log.debug("已把浏览器会话登记到停止令牌（profile=%s）", self._profile)
        except Exception as exc:  # noqa: BLE001
            self.log.debug("登记停止令牌失败（不影响使用）：%s", exc)

    def stop_label(self) -> str:
        """强制停止日志里显示的"账号 X"。"""
        return self._stop_label or (Path(self._profile).name if self._profile else "本任务")

    def stop_profile(self) -> str:
        """本会话用的 profile 目录（第 2 层按它精确杀进程）。"""
        return self._profile

    def is_open(self) -> bool:
        """这个会话还在用吗？（强制停止看门狗靠它判断该不该动手）"""
        if self._closed or self._force_closed:
            return False
        ctx = self.context
        if ctx is None:
            return False
        try:
            return bool(ctx.pages is not None)
        except Exception:  # noqa: BLE001
            return False

    def mark_dead(self) -> None:
        """第 2 层杀掉进程后由看门狗调用：这个会话彻底结束了。"""
        self._force_closed = True
        self._unregister_stop_token()

    def force_close(self) -> bool:
        """★ 强制关闭（可能来自**另一个线程**）。

        跨线程调用 context.close() 会让阻塞中的 Playwright 调用立刻抛
        "Target page, context or browser has been closed"，从而把工作线程踢出来。
        关不掉（抛异常）就保持"还开着"的状态，让看门狗升级到第 2 层（按 profile 杀进程）。
        """
        if self._closed or self._force_closed:
            return True
        ctx = self.context
        if ctx is None:
            self._force_closed = True
            self._unregister_stop_token()
            return True
        try:
            self.log.warning("强制停止：正在关闭浏览器上下文（%s）…", self.stop_label())
        except Exception:  # noqa: BLE001
            pass
        # ★ v1.0.11：所有关窗路径都要能看出"是谁关的"（这里是第 1 层强制关闭）
        try:
            from . import alive as _alive

            _alive.mark_close_by(self, "force_stop")
            _alive.note_close(self.log, "浏览器上下文", "force_stop", "强制停止第 1 层")
        except Exception:  # noqa: BLE001
            pass
        ok = False
        try:
            # ★ v1.5.4：先关掉「推荐功能」新开的那个标签页，再关上下文
            try:
                self.close_extra_pages()
            except Exception:  # noqa: BLE001
                pass
            ctx.close()
            ok = True
        except Exception as exc:  # noqa: BLE001
            try:
                self.log.warning(
                    "关闭浏览器上下文报错（改走第 2 层：按 profile 杀进程）：%s",
                    str(exc).splitlines()[0][:160],
                )
            except Exception:  # noqa: BLE001
                pass
        if ok:
            self._force_closed = True
            self._unregister_stop_token()
        return ok

    def _unregister_stop_token(self) -> None:
        tok = self.stop_token
        if tok is None:
            return
        try:
            tok.unregister_session(self)
        except Exception:  # noqa: BLE001
            pass

    def _launch_with_fallbacks(self, kwargs: dict):
        """启动浏览器，失败时按情况自动回退重试。

        回退顺序：
            1) 按配置正常启动（默认开着沙箱，避免 Chrome 顶部那条 --no-sandbox 警告）
            2) 临时目录不可写 → 把 TEMP 指到项目内目录后重来
            3) 浏览器沙箱起不来（受限环境 / 管理员权限下常见）→ 去掉沙箱重来
        """
        engine = self.cfg.browser.engine

        def launcher():
            return getattr(self._pw, engine)

        error: Exception | None = None
        try:
            return launcher().launch_persistent_context(**kwargs)
        except PWError as exc:
            error = exc
            self.log.debug("第 1 次启动失败：%s", str(exc).splitlines()[0][:160])

        # 回退 1：临时目录
        if error is not None and self._looks_like_temp_problem(error) and not self._temp_redirected:
            self.log.warning("临时目录不可用，改用项目内目录重试…")
            self._shutdown_playwright()
            self._use_workspace_temp()
            self._pw = sync_playwright().start()
            try:
                return launcher().launch_persistent_context(**kwargs)
            except PWError as exc:
                error = exc

        # 回退 2：浏览器沙箱
        if error is not None and kwargs.get("chromium_sandbox"):
            self.log.warning(
                "开着浏览器沙箱时 Chrome 起不来（受限环境或管理员权限下常见），"
                "改用不启用沙箱重试 —— Chrome 顶部可能会多一条「不受支持的命令行标记」提示条，不影响使用"
            )
            kwargs.pop("chromium_sandbox", None)
            try:
                return launcher().launch_persistent_context(**kwargs)
            except PWError as exc:
                error = exc

        raise error if error is not None else RuntimeError("浏览器启动失败")

    def _explain_launch_error(self, exc: Exception) -> Exception:
        """把 Playwright 的原始报错翻译成能照着做的提示。"""
        msg = str(exc)
        low = msg.lower()
        if "user data directory is already in use" in low or "processsingleton" in low:
            return RuntimeError("浏览器用户目录正被占用：请先关掉所有正在运行的自动化浏览器窗口，再重新运行。")
        if "executable doesn't exist" in low or "channel" in low:
            return RuntimeError(
                "浏览器内核不可用。请执行：python -m playwright install chromium\n"
                f"或者把 config.yaml 里的 browser.channel 改成 auto。\n原始错误：{msg}"
            )
        if self._looks_like_temp_problem(exc):
            return RuntimeError(
                "临时目录不可写，浏览器起不来。可以手动设置环境变量后重试：\n"
                r'  $env:TEMP="<项目目录>\.tmp"; $env:TMP=$env:TEMP' + f"\n原始错误：{msg}"
            )
        return exc if isinstance(exc, RuntimeError) else RuntimeError(msg)

    def close(self) -> None:
        self._closed = True
        try:
            if self.context is not None:
                self.context.close()
        except Exception as exc:  # noqa: BLE001
            self.log.debug("关闭浏览器上下文出错：%s", exc)
        finally:
            self.context = None
            self.page = None
            # ★ v1.0.31：会话没了 → 把窗口看门狗/快速守卫一起停掉
            #   （否则 80ms 的守卫会对着一个**已经失效的 hwnd** 一直"最小化"，刷日志）
            try:
                from . import focus as _focus

                try:
                    _focus.stop_watchdog(self)
                except Exception:  # noqa: BLE001
                    pass
                try:
                    still = dict(getattr(_focus, "_WATCH_SESSIONS", {}) or {})
                except Exception:  # noqa: BLE001
                    still = {}
                if not still:
                    _focus.stop_quick_guard(self.log)
            except Exception as exc:  # noqa: BLE001
                self.log.debug("关闭后停看门狗失败（忽略）：%s", exc)
            # ★ v1.0.7：正常收尾时把 profile 的退出状态写成"正常退出"，
            #   下次启动 Chrome 就不会弹「要恢复上次的页面吗」那种气泡。
            try:
                from .focus import mark_clean_exit

                mark_clean_exit(self._profile, self.log)
            except Exception as exc:  # noqa: BLE001
                self.log.debug("写正常退出标记失败（忽略）：%s", exc)
            if self._force_closed:
                # ★ 强制停止路径：浏览器进程已经被结束了，别再让工作线程卡在"关 Playwright 驱动"
                #   上（实测这一步要 0.3~0.4 秒，会让"线程退出"超过 1 秒）。
                threading.Thread(
                    target=self._shutdown_playwright, name="pw-stop", daemon=True
                ).start()
            else:
                self._shutdown_playwright()
            self._unregister_stop_token()

    def _shutdown_playwright(self) -> None:
        try:
            if self._pw is not None:
                self._pw.stop()
        except Exception:  # noqa: BLE001
            pass
        finally:
            self._pw = None

    def __enter__(self) -> "BrowserSession":
        return self.start()

    def __exit__(self, exc_type, exc, tb) -> bool:
        self.close()
        return False

    # ---------- 常用操作 ----------
    def goto(self, url: str, wait: str = "domcontentloaded") -> None:
        """打开页面（★ v1.0.31：**在当前工作标签里导航**，不新建标签）。"""
        self.navigate(url, wait=wait, reason="打开页面")

    # ---------- ★ v1.0.31（本轮·A）：**单标签导航**（自动化全程只用一个标签） ----------
    def _register_page_with_focus(self, page) -> None:
        """把 page 登记到 focus 的"页 → 会话"表（失败只记 debug）。"""
        if page is None:
            return
        try:
            from . import focus as _focus

            _focus.register_page(page, self)
        except Exception as exc:  # noqa: BLE001
            self.log.debug("登记 page→session 失败（忽略）：%s", exc)

    def _create_first_page(self, url: str = "", where: str = "没有任何标签时"):
        """**唯一允许的新建标签例外**：窗口里一个标签都没有时建 1 个。

        任务书原文：「允许保留的**唯一**例外：没有任何标签时建 1 个（启动阶段，此时窗口
        还没被用户看到）」。所以全项目 `context.new_page()` **只剩这一处**（其余路径一律
        复用当前标签导航）。建完立刻复核"沉底 + 不激活最小化"。
        """
        ctx = self.context
        if ctx is None:
            return None
        self.log.warning("窗口里没有任何标签页（%s）→ 建 1 个（这是唯一允许新建的例外）", where)
        page = None
        try:
            page = ctx.new_page()          # ← 全项目唯一一处 new_page（零标签例外）
            self.created_tabs = int(getattr(self, "created_tabs", 0) or 0) + 1
        except Exception as exc:  # noqa: BLE001
            self.log.warning("建第一个标签页失败：%s", exc)
            return None
        self.page = page
        self._register_page_with_focus(page)
        self._install_nav_guard(page)
        if url:
            self.navigate(url, reason=where, log_info=False)
        else:
            self._after_navigation(reason=where)
        return page

    def _ensure_working_page(self):
        """拿到"当前工作标签"：**优先复用**（当前页 / context 里任意活着的页），绝不新建。"""
        page = getattr(self, "page", None)
        if page is not None:
            try:
                if not page.is_closed():
                    return page
            except Exception:  # noqa: BLE001
                pass
        pages = []
        try:
            pages = [p for p in list(self.context.pages or []) if not p.is_closed()]
        except Exception:  # noqa: BLE001
            pages = []
        if pages:
            self.page = pages[0]
            self._register_page_with_focus(self.page)
            self._install_nav_guard(self.page)
            self.log.debug("当前页已不在 → 认领窗口里现成的标签（%d 个里取第 1 个）", len(pages))
            return self.page
        return self._create_first_page(where="当前页已关闭且窗口里没有别的标签")

    def _after_navigation(self, reason: str = "导航", page=None) -> None:
        """★ v1.0.31（B）：导航/切目标/关弹层之后 → **沉底 + 不激活最小化 + 复核**。"""
        try:
            from . import focus as _focus

            _focus.after_navigation(self, reason=reason, cfg=self.cfg, logger=self.log,
                                    page=page if page is not None else self.page)
        except Exception as exc:  # noqa: BLE001
            self.log.debug("导航后沉底/最小化失败（忽略）：%s", exc)

    def _install_nav_guard(self, page) -> None:
        """★ v1.0.31（B）：挂 `framenavigated` 钩子 —— **每次**导航后自动沉底。

        为什么挂在事件上（而不是逐处硬编码）：项目里 `page.goto/reload/点链接` 有几十处，
        逐处加钩子必然漏；`framenavigated` 覆盖**所有**导航（含切目标、关弹层之后的跳转），
        回调里只做**纯 Win32**（绝不发 Playwright/CDP，避免重入）。
        """
        if page is None:
            return
        try:
            if getattr(page, "_dsh_nav_guard", False):
                return
            setattr(page, "_dsh_nav_guard", True)
        except Exception:  # noqa: BLE001
            # 拿不到自定义属性也不影响：直接挂（可能会重复挂，但钩子是幂等的）
            pass

        def _on_framenavigated(frame=None):  # noqa: ANN001
            try:
                main = getattr(page, "main_frame", None)
                if frame is not None and main is not None and frame is not main:
                    return
            except Exception:  # noqa: BLE001
                pass
            try:
                from . import focus as _focus

                _focus.quick_after_navigation(self, reason="framenavigated", logger=self.log)
            except Exception:  # noqa: BLE001
                pass

        try:
            page.on("framenavigated", _on_framenavigated)
            self.log.debug("已挂「每次导航后沉底」钩子（framenavigated）")
        except Exception as exc:  # noqa: BLE001
            self.log.debug("挂导航钩子失败（忽略，navigate() 里还有一道）：%s", exc)

    def navigate(self, url: str, wait: str = "domcontentloaded", *, reason: str = "导航",
                 timeout: float | None = None, log_info: bool = True):
        """★ v1.0.31（本轮核心）：**在"当前工作标签"里导航**（绝不新建标签）。

        流程（顺序写死）：
          ① 拿当前工作标签（没有就认领；**只有窗口里一个都没有**时才建 1 个）；
          ② 导航前：先沉底（`focus.before_navigation`）+ 短时效抑制"手动激活检测"；
          ③ `page.goto(...)` —— 同一个标签、同一个窗口，**不 createTarget / 不 new_page**；
          ④ 导航后：`focus.after_navigation`（沉底 + 不激活最小化 + 复核 + 重试 1 次）。
        日志逐字：`单标签导航：在当前标签打开 <url>（不新建标签）`。
        返回 page（拿不到返回 None）；导航失败按调用方需要抛给上层（与原来 `page.goto` 一致）。
        """
        page = self._ensure_working_page()
        if page is None:
            self.log.warning("单标签导航：拿不到任何可用标签 → 本次导航跳过（%s）", str(url)[:110])
            return None
        self.navigate_count = int(getattr(self, "navigate_count", 0) or 0) + 1
        if log_info:
            self.log.info("单标签导航：在当前标签打开 %s（不新建标签）", url)
        try:
            from . import focus as _focus

            _focus.navigate_same_tab(page, url, self.log, reason=reason, wait_until=wait,
                                     timeout=timeout, session=self, log_info=False)
        except Exception as exc:  # noqa: BLE001 —— 兜底：至少要让调用方看到导航失败
            self.log.debug("单标签导航包装层出错（改为直接 goto）：%s", exc)
            try:
                kwargs = {"wait_until": wait}
                if timeout is not None:
                    kwargs["timeout"] = float(timeout)
                page.goto(url, **kwargs)
            finally:
                self._after_navigation(reason=reason, page=page)
        return page

    # ---------- ★ v1.5.4：多标签页支持（「推荐功能」要两个标签页） ----------
    def allow_new_tab(self, on: bool = True) -> None:
        """放行 / 停止放行"站点新开的标签页"。

        勾了「推荐功能」时，进目标主页是**故意**新开一个标签页（用户在截图里看到两个
        标签页：搜索结果 + 目标主页）。这一段放行窗口内的新页面不会被自动关掉。
        """
        self._allow_new_pages = bool(on)

    def extra_pages(self) -> list:
        """当前还活着的额外标签页（★ 强制停止时会一起关掉）。"""
        out = []
        for p in list(self._extra_pages):
            try:
                if not p.is_closed():
                    out.append(p)
            except Exception:  # noqa: BLE001
                continue
        self._extra_pages = out
        return out

    def tab_count(self) -> int:
        """★ v1.0.31：窗口里现在有几个标签（单标签模式要求**恒为 1**）。"""
        try:
            return len([p for p in list(self.context.pages or []) if not p.is_closed()])
        except Exception:  # noqa: BLE001
            return 0

    def register_extra_page(self, page) -> None:
        """把新开的标签页登记下来（登记到停止令牌这条链上，强制停止一起关）。"""
        try:
            if page is not None and page not in self._extra_pages:
                self._extra_pages.append(page)
                self.log.debug("已登记一个额外标签页（强制停止时会一起关闭）")
        except Exception as exc:  # noqa: BLE001
            self.log.debug("登记额外标签页失败（忽略）：%s", exc)

    def hide_window_at_start(self) -> bool:
        """**窗口一创建就进后台** —— ★ v1.0.28：**只最小化，绝不隐藏**。

        用户原话：「对于屏幕底下那一栏（**任务栏**）的项目，我**还是无法点击打开窗口**，
        你**锁得太死了**，请让我可以打开屏幕栏底下被锁着的窗口。」
        已确认口径①：**平时窗口只"最小化"，绝不"隐藏"**（保证任务栏有真实图标、点一下能还原）。

        本版做的事（顺序写死）：
          ① 登记这个窗口的 profile（`focus.register_profile`）→ 常驻看门狗/快捷键/按钮
             之后能按 `--user-data-dir` **精确认出**这个窗口；
          ② 起**会话看门狗**（`focus.start_watchdog`）和**常驻看门狗**
             （`focus.start_forever_watchdog`，没有任务时也盯着）；
          ③ **只最小化**：CDP `setWindowBounds(windowState="minimized")`
             + Win32 `ShowWindow(hwnd, SW_MINIMIZE)`；
          ④ 启动这一段窗口状态是我们自己弄出来的 → `suppress_detect` 罩住，
             别把"刚创建时的 normal"误判成你点了窗口。

        任何失败都只记日志、返回 False（**绝不抛异常**，也**绝不**反过来把窗口抬到前台）。
        """
        try:
            from . import focus
        except Exception as exc:  # noqa: BLE001
            self.log.debug("导入 focus 失败（跳过启动最小化）：%s", exc)
            return False
        # ★ v1.0.28：先登记 profile（按 `--user-data-dir` 认窗口，比"矩形匹配"可靠）
        try:
            focus.register_profile(self._profile)
        except Exception as exc:  # noqa: BLE001
            self.log.debug("登记 profile 失败（忽略）：%s", exc)
        # ★ v1.0.28（真机教训）：**整个启动过程**都要罩在 `suppress_detect` 里 ——
        #   看门狗线程一起来就会立刻 tick 一次，此刻窗口还是 normal（我们还没来得及最小化）
        #   → 会被当成"你点了窗口"→ 反而**弹出来**（真机日志实测到了这一次误弹）。
        #   所以顺序改成：抑制检测 → 起看门狗 → 只最小化 → 复核 → 解除抑制。
        try:
            focus.suppress_detect(True, seconds=12.0)
        except Exception:  # noqa: BLE001
            pass
        try:
            # ★ v1.0.28：**常驻看门狗**（空闲时也盯着；单测不会走这里）
            try:
                focus.start_forever_watchdog(self.cfg, self.log)
            except Exception as exc:  # noqa: BLE001
                self.log.debug("常驻窗口看门狗启动失败（忽略）：%s", exc)
            # 会话看门狗（老的逐会话轮询）也照旧起 —— 两条路径互不冲突
            try:
                focus.start_watchdog(self, self.cfg, self.log)
            except Exception as exc:  # noqa: BLE001
                self.log.debug("窗口看门狗启动失败（忽略，可用「🖥 显示全部浏览器窗口」按钮）：%s", exc)
            # ★ v1.0.31：**80ms 快速守卫** —— 真机上 Chrome 会在页面加载后自己把窗口
            #   还原 200~750ms；1.5 秒的看门狗漏得掉，这条 80ms 的能立刻按回去
            #   （纯 Win32、零 Playwright 调用，见 `focus.quick_guard_tick`）。
            try:
                focus.start_quick_guard(self.cfg, self.log)
            except Exception as exc:  # noqa: BLE001
                self.log.debug("快速守卫启动失败（忽略）：%s", exc)
            try:
                ok = bool(focus.minimize_window(
                    self, self.cfg, self.log,
                    where="浏览器刚创建（启动即后台，只最小化不隐藏）"))
            except Exception as exc:  # noqa: BLE001
                self.log.debug("启动即最小化失败（忽略）：%s", exc)
                return False
            try:
                focus.enforce_minimized(self, self.cfg, self.log, reason="浏览器刚创建")
            except Exception:  # noqa: BLE001
                pass
        finally:
            try:
                focus.suppress_detect(False)
            except Exception:  # noqa: BLE001
                pass
        # 让"用户手动激活"的判据从"最小化"重新起算（启动时那段 normal 不算你点的）
        try:
            focus.note_self_minimized()
        except Exception:  # noqa: BLE001
            pass
        self.log.info("窗口已进入后台（**只最小化，不隐藏**）：任务栏里是真实图标，"
                      "**点它一下** 1~2 秒内就会弹到屏幕内并保持 30 分钟；"
                      "也可以按 Ctrl+Alt+D 或点控制台顶部「🖥 显示全部浏览器窗口」")
        return ok

    # ---------- ★ v1.0.13：新标签页"后台方式"创建 ----------
    def _browser_cdp(self):
        """拿一个 **browser 级** CDP 会话（`Target.createTarget` 必须用它）。

        缓存一份；浏览器重连后缓存会失效，异常时清掉重拿。任何失败返回 None。
        """
        ctx = self.context
        if ctx is None:
            return None
        browser = getattr(ctx, "browser", None)
        if browser is None or not hasattr(browser, "new_browser_cdp_session"):
            return None
        sess = getattr(self, "_bcdp", None)
        if sess is not None:
            return sess
        try:
            sess = browser.new_browser_cdp_session()
        except Exception as exc:  # noqa: BLE001
            self.log.debug("拿不到 browser 级 CDP 会话（新标签退回普通方式）：%s", exc)
            return None
        try:
            self._bcdp = sess
        except Exception:  # noqa: BLE001
            pass
        return sess

    def _drop_browser_cdp(self) -> None:
        """缓存失效时清掉（下次重新拿）。"""
        try:
            self._bcdp = None
        except Exception:  # noqa: BLE001
            pass

    def _claim_page(self, page, tries: int = 40, step: float = 0.05):
        """把"刚建出来的页面"登记进 `_own_pages` / `_extra_pages`（避免被弹窗拦截器关掉）。

        ★ v1.0.13：顺手登记进 `focus` 的"页 → 会话"表 —— 验证码要把窗口恢复出来时，
        视频页那边只有 page，得靠这张表找回窗口会话。
        """
        try:
            self._own_pages.add(id(page))
        except Exception:  # noqa: BLE001
            pass
        self.register_extra_page(page)
        try:
            from . import focus as _focus

            _focus.register_page(page, self)
        except Exception:  # noqa: BLE001
            pass
        # ★ v1.0.31：新认领的页面也要挂"每次导航后沉底"钩子
        self._install_nav_guard(page)
        return page

    def _wait_new_page(self, before_ids: set, timeout: float = NEW_PAGE_APPEAR_TIMEOUT):
        """等 `Target.createTarget` 建出来的页面出现在 `context.pages` 里（等不到返回 None）。"""
        import time as _time

        end = _time.time() + max(0.0, float(timeout))
        while True:
            for p in list(self.context.pages or []):
                try:
                    if id(p) not in before_ids and not p.is_closed():
                        return p
                except Exception:  # noqa: BLE001
                    continue
            if _time.time() >= end:
                return None
            _time.sleep(0.05)

    def _new_page_background(self, url: str = ""):
        """★ v1.0.13（P0·问题 2）：用 CDP `Target.createTarget` 建标签页（**不 activate**）。

        为什么必须这样（用户原话）：「一个操作号对**下一个目标账号**工作时，虽然弹窗后会自动
        最小化，但**能不弹窗还是不要弹窗**」「就算是**切换操作号**也最好不弹窗」。

        `context.new_page()` 建出来的是**前台标签**，Chrome 会把窗口激活（真机实测：
        `windowState` 从 minimized 变回 normal 一瞬，用户看到"闪一下"）。
        这里改走 browser 级 CDP 的 `Target.createTarget`：

          · **显式 `background: True`** —— 这是 Chrome 的"后台标签"语义：不 activate、
            不改窗口状态（真机核对：`windowState` 全程 minimized）；
          · 若内核不认这个参数（报错）→ 再试一次**不带 background**的原样创建；
          · 两次都失败 / 等不到页面对象 → 返回 None，调用方退回 `context.new_page()`
            + **创建后立刻重新最小化**（那条路真机会有一瞬闪烁，日志里如实写明）。
        """
        cdp = self._browser_cdp()
        if cdp is None:
            return None
        before_ids = set()
        try:
            for p in list(self.context.pages or []):
                before_ids.add(id(p))
        except Exception:  # noqa: BLE001
            pass
        sent = False
        target_id = ""
        for params in ({"url": str(url or "about:blank"), "background": True},
                       {"url": str(url or "about:blank")}):
            if cdp is None:
                break
            try:
                info = cdp.send("Target.createTarget", dict(params)) or {}
                sent = True
                target_id = str((info or {}).get("targetId") or "")
                break
            except Exception as exc:  # noqa: BLE001
                self._drop_browser_cdp()
                cdp = self._browser_cdp()
                self.log.debug("CDP `Target.createTarget(%s)` 失败（换一种方式再试）：%s",
                               "background=True" if params.get("background") else "默认", exc)
        if not sent:
            return None
        page = self._wait_new_page(before_ids)
        if page is None:
            # ★ 诚实说明：CDP 建出来了，但 Playwright 没把它交给我们 → **没法操作它**
            #   （拿不到 page 对象就没法 goto/点击）。这时把它关掉、退回普通新标签，
            #   绝不留下一个"看不见也用不了"的僵尸标签页。
            self.log.debug("CDP 建出了标签页但 Playwright 没在 %s 秒内交给我们（退回普通新标签）",
                           NEW_PAGE_APPEAR_TIMEOUT)
            self._close_target_by_id(target_id)
            return None
        try:
            self.last_new_page_mode = "background-cdp"
        except Exception:  # noqa: BLE001
            pass
        self.log.debug("已用 CDP `Target.createTarget(background=true)` 在**后台**新建标签页"
                       "（不抢焦点、不激活窗口、无闪烁）")
        return self._claim_page(page)

    def _close_target_by_id(self, target_id: str) -> None:
        """关掉一个"CDP 建出来但 Playwright 没交给我们"的标签页（拿不到 page 对象的兜底）。"""
        tid = str(target_id or "").strip()
        if not tid:
            return
        cdp = self._browser_cdp()
        if cdp is None:
            return
        try:
            cdp.send("Target.closeTarget", {"targetId": tid})
            self.log.debug("已关掉一个拿不到的标签页（targetId=%s）", tid)
        except Exception:  # noqa: BLE001
            self._drop_browser_cdp()

    def new_page(self, url: str = "", wait: bool = True):
        """要一个"能用页面"（★ v1.0.31：**单标签模式下直接返回当前工作标签，绝不新建**）。

        ★ v1.0.31（本轮·A，P0）—— 为什么行为改了：上一轮真机 204 次采样里 **127 次前台是
          我们的窗口**、**163 次在屏幕可见区**。父代理定位到根因①：**Chrome 上"后台新标签"
          走不通** —— `Target.createTarget(background=true)` 建出的 target 不会出现在
          `context.pages`（日志 `CDP 建出了标签页但 Playwright 没在 3.0 秒内交给我们`），
          于是退回前台 `context.new_page()`（或复用标签）→ 前台被抢。
          所以本轮**换思路**：自动化流程**不再开新标签**，本方法在自动化场景
          （`single_tab=True`，默认）**直接返回当前工作标签**：
            · `url` 非空 → 在当前标签里 `goto`（= 单标签导航，日志逐字可核对）；
            · `url` 为空 → 原样返回当前标签（**不导航、不新建**）。
          唯一例外：窗口里**一个标签都没有** → 建 1 个（`_create_first_page`，
          那时窗口还没被用户看到）。
        ★ 只有显式 `single_tab=False`（手工调试）才会走下面那套 v1.0.13 的"后台 CDP 建标签"。
        旧说明（保留）：v1.0.7 这是"切换目标账号"的口子；v1.0.13 改成优先 CDP
        `Target.createTarget(background=true)`；v1.0.24 整段创建过程抑制"手动激活检测"。
        """
        if bool(getattr(self, "single_tab", True)):
            self.new_tab_requests = int(getattr(self, "new_tab_requests", 0) or 0) + 1
            page = self._ensure_working_page()
            if page is None:
                return None
            try:
                self.last_new_page_mode = "single-tab"
            except Exception:  # noqa: BLE001
                pass
            if url:
                # 单标签导航（同一个标签；old target → new target 都是它）
                self.navigate(url, wait="domcontentloaded" if wait else "commit",
                              reason="自动化路径要一个页面")
            else:
                self.log.debug("单标签模式：不新建标签（沿用当前工作标签，页面数=%d）",
                               self.tab_count())
                self._after_navigation(reason="沿用当前标签")
            return page
        ctx = self.context
        if ctx is None:
            return None
        # ★ v1.0.24：抑制"手动激活检测"（整个创建过程 + 创建后的复核都在里面）
        suppressed = self._suppress_new_tab_detect(True)
        # ★ v1.0.30（真机修复）：**放行新页**（`_allow_new_pages = True`）——
        #   真机实测：CDP `Target.createTarget(background=true)` 建出来的 target 会被
        #   `_on_new_page` 的**弹窗拦截器**当成"站点乱弹的页"立刻关掉 →
        #   `_wait_new_page` 永远等不到 page 对象（日志
        #   `CDP 建出了标签页但 Playwright 没在 3.0 秒内交给我们`）。
        #   以前是靠退回 `context.new_page()`（前台标签）掩饰过去的；本版禁止前台标签，
        #   所以必须在创建期间放行。建完立刻恢复，并把这些页登记成"我们自己的页"。
        prev_allow = bool(getattr(self, "_allow_new_pages", False))
        try:
            self._allow_new_pages = True
        except Exception:  # noqa: BLE001
            pass
        try:
            # ★ v1.0.13（P0·问题 2）：**建标签之前**先把窗口挪到屏幕外 + 确认最小化。
            #   为什么不能只靠启动参数：`--window-position` 只在这个 profile **第一次启动**时生效，
            #   Chrome 会恢复上次保存的窗口位置（真机采样抓到过 `t=42.4s 窗口=['normal']
            #   前台是我们的窗口=True 屏幕内窗口数=1`）；所以每次"要新开标签"之前都实打实挪一次
            #   （一次 CDP 调用，几十毫秒），新标签就不会出现在屏幕上、那一瞬间也就没有闪烁。
            self._offscreen_before_new_tab()
            page = self._new_page_background(url)
            if page is not None:
                self._own_pages.add(id(page))
                if url:
                    self._goto_new_page(page, url, wait=wait)
                self._verify_minimized_after_new_tab()
                return page

            # ---- 退回路径（★ v1.0.30）：**绝不建前台标签** ----
            # 用户原话：「**一个窗口打开新页面**的时候会跳」——`context.new_page()` 建的就是
            # **前台标签**，Chrome 会把窗口激活（真机就是那一"跳"），所以本版**禁止**它：
            # 后台建标签失败时改成"**复用现成的闲置标签**导航"（窗口里至少留 1 个标签），
            # 没有可复用的就返回 None，由调用方按"没拿到新页面"降级（tabswitch 会退回同一个
            # 标签里继续，窗口照样复用）。
            page = self._reuse_idle_page()
            if page is None:
                try:
                    self.last_new_page_mode = "no-background-target"
                    self.log.info("后台建标签不可用、也没有可复用的闲置标签 → 不新建前台标签"
                                  "（绝不弹窗），本次按「没拿到新页面」降级")
                except Exception:  # noqa: BLE001
                    pass
                return None
            try:
                self.last_new_page_mode = "reuse-idle"
            except Exception:  # noqa: BLE001
                pass
            try:
                self.log.debug("后台建标签不可用 → **复用现有标签**导航（不新建前台标签、不弹窗）")
            except Exception:  # noqa: BLE001
                pass
            self._claim_page(page)
            if url:
                self._goto_new_page(page, url, wait=wait)
            self._verify_minimized_after_new_tab()
            return page
        finally:
            try:
                self._allow_new_pages = prev_allow
            except Exception:  # noqa: BLE001
                pass
            if suppressed:
                self._suppress_new_tab_detect(False)

    def _reuse_idle_page(self):
        """★ v1.0.30：找一个**可以复用**的标签（`about:blank` 优先，其次最老的旧标签），拿不到返回 None。

        为什么要"其次"：真机上 `Target.createTarget(background=true)` 偶尔会**建出 target 但
        Playwright 不把它交给我们**（等 3 秒拿不到 page 对象）。这时**绝不能**退回
        `context.new_page()`（前台标签 = 用户说的"跳一下"），而是**复用现有标签导航**：
        先把空白标签用掉，没有空白标签就用**最老的那个非工作页**（切目标 = 换标签导航，
        窗口里永远至少留 1 个标签）。
        当前工作页 / 验证码页 / 已登记为 extra 的页**一律不碰**。
        """
        cap_ids = self._captcha_guard()
        cur = getattr(self, "page", None)
        try:
            pages = list(self.context.pages or [])
        except Exception:  # noqa: BLE001
            return None
        extra_ids = set()
        try:
            extra_ids = {id(x) for x in (self._extra_pages or [])}
        except Exception:  # noqa: BLE001
            extra_ids = set()
        spare: list = []
        for p in pages:
            try:
                if p is cur or id(p) in cap_ids or p.is_closed() or id(p) in extra_ids:
                    continue
                if (p.url or "") in ("", "about:blank"):
                    return p
                spare.append(p)
            except Exception:  # noqa: BLE001
                continue
        return spare[0] if spare else None

    def _suppress_new_tab_detect(self, on: bool) -> bool:
        """★ v1.0.24：开新标签期间关掉/恢复"用户手动激活"检测（拿不到 focus 就静默跳过）。"""
        try:
            from . import focus
        except Exception:  # noqa: BLE001
            return False
        try:
            if on:
                focus.suppress_detect(True, seconds=NEW_TAB_SUPPRESS_SECONDS)
            else:
                focus.suppress_detect(False)
            return True
        except Exception as exc:  # noqa: BLE001
            try:
                self.log.debug("开新标签时切换检测抑制失败（忽略）：%s", exc)
            except Exception:  # noqa: BLE001
                pass
            return False

    def _verify_minimized_after_new_tab(self) -> bool:
        """★ v1.0.24：**建完标签后复核一次最小化**（只读 + 必要时一次 CDP minimized）。

        绝不 bring_to_front、绝不设 normal —— 复核只允许"按回最小化"这一个方向。
        """
        try:
            from . import focus
        except Exception:  # noqa: BLE001
            return False
        try:
            ok = bool(focus.enforce_minimized(self, self.cfg, self.log, reason="新标签创建后（复核最小化）"))
        except Exception as exc:  # noqa: BLE001
            try:
                self.log.debug("新标签后复核最小化失败（忽略）：%s", exc)
            except Exception:  # noqa: BLE001
                pass
            return False
        return ok

    def _goto_new_page(self, page, url: str, wait: bool = True) -> None:
        try:
            page.goto(url, wait_until="domcontentloaded" if wait else "commit")
        except Exception as exc:  # noqa: BLE001
            self.log.debug("新标签页打开 %s 失败：%s", url, exc)

    def _offscreen_before_new_tab(self) -> None:
        """★ v1.0.13：新开标签之前的"屏幕外保险"（失败只记日志，绝不影响流程）。"""
        try:
            from . import focus
        except Exception:  # noqa: BLE001
            return
        try:
            focus.enforce_offscreen(self, self.cfg, self.log, reason="新开标签前")
        except Exception as exc:  # noqa: BLE001
            try:
                self.log.debug("屏幕外保险出错（忽略）：%s", exc)
            except Exception:  # noqa: BLE001
                pass

    def _defer_minimize(self, reason: str = "新开标签后", delay: float = 0.15) -> None:
        """★ v1.0.13（P0·问题 2）：**另起一个轻量线程**，稍等 `delay` 秒再复核最小化。

        为什么要"稍等"：真机实测新开标签的那一瞬间 Chrome 会先 `normal` 再被我们按回去；
        在"新页事件"回调里**立刻**最小化会被 Chrome 随后的激活覆盖掉，等 0.15 秒再按就稳了。
        这个线程**只调 `focus.enforce_minimized`**（只读窗口状态 + 必要时一个 CDP 调用），
        不碰 page / context 的任何 Playwright 方法 —— 绝不和自动化线程抢同步 API。
        任何失败都只记日志。
        """
        try:
            import threading as _th

            def _worker() -> None:
                try:
                    import time as _t

                    _t.sleep(max(0.0, float(delay)))
                except Exception:  # noqa: BLE001
                    pass
                try:
                    from . import focus as _focus

                    # ★ v1.0.24：这个延迟复核**也要抑制检测** —— 否则它读到 Chrome 刚翻出来的
                    #   normal 会当成"用户点了窗口" → bring_window_front（弹一下）→ 又按回去。
                    _focus.suppress_detect(True, seconds=NEW_TAB_SUPPRESS_SECONDS)
                    try:
                        _focus.enforce_minimized(self, self.cfg, self.log, reason=reason)
                    finally:
                        _focus.suppress_detect(False)
                except Exception:  # noqa: BLE001
                    pass

            _th.Thread(target=_worker, name="dsh-minimize", daemon=True).start()
        except Exception as exc:  # noqa: BLE001
            try:
                self.log.debug("延迟最小化失败（忽略）：%s", exc)
            except Exception:  # noqa: BLE001
                pass

    def _minimize_after_new_page(self) -> None:
        """★ v1.0.13：退回路径专用 —— 新标签建出来之后**立刻**把窗口按回去（并复核）。"""
        try:
            from . import focus
        except Exception:  # noqa: BLE001
            return
        try:
            focus.minimize_window(self, self.cfg, self.log, where="退回路径：新标签创建后立刻最小化")
        except Exception as exc:  # noqa: BLE001
            self.log.debug("新标签后最小化失败（忽略）：%s", exc)
        try:
            focus.enforce_minimized(self, self.cfg, self.log, reason="新标签创建后")
        except Exception:  # noqa: BLE001
            pass

    def _captcha_guard(self) -> set:
        """★ v1.0.7：验证码所在的标签页 id —— 任何"清理标签"的动作都要绕开它。"""
        ids = set()
        try:
            p = getattr(self, "captcha_page", None)
            if p is not None and not p.is_closed():
                ids.add(id(p))
        except Exception:  # noqa: BLE001
            pass
        return ids

    def close_extra_pages(self, keep=()) -> int:
        """关掉额外标签页（keep 里的除外）。返回关掉几个。

        ★ v1.0.7：**验证码所在的标签页永远不会被关掉**。
        """
        keep_ids = set()
        for p in keep or ():
            try:
                keep_ids.add(id(p))
            except Exception:  # noqa: BLE001
                continue
        keep_ids |= self._captcha_guard()
        n = 0
        for p in list(self._extra_pages):
            if id(p) in keep_ids:
                continue
            try:
                if not p.is_closed():
                    p.close()
                    n += 1
            except Exception:  # noqa: BLE001
                pass
        self._extra_pages = [p for p in self._extra_pages if id(p) in keep_ids]
        if n:
            self.log.debug("已关闭 %d 个额外标签页（任务收尾）", n)
        return n

    def keep_pages(self, keep: list) -> None:
        """只保留 keep 里的页面，其余**一律关掉**（★ v1.5.4：推荐功能要留两个标签页）。

        keep 里的第一个页面视为当前工作页（self.page 若不在 keep 里也保留）。
        """
        try:
            ctx = self.context
            if ctx is None:
                return
            pages = list(ctx.pages)
            keep_ids = set()
            for p in list(keep or []) + ([self.page] if self.page is not None else []):
                if p is None:
                    continue
                try:
                    if not p.is_closed():
                        keep_ids.add(id(p))
                except Exception:  # noqa: BLE001
                    continue
            keep_ids |= self._captcha_guard()      # ★ v1.0.7：验证码标签不关
            for p in pages:
                if id(p) in keep_ids:
                    continue
                try:
                    if not p.is_closed():
                        p.close()
                        self.log.debug("已关掉多余标签页（保持需要的标签页）")
                except Exception:  # noqa: BLE001
                    pass
            self._extra_pages = [p for p in self._extra_pages if id(p) in keep_ids]
            u = ""
            try:
                u = self.page.url or ""
            except Exception:  # noqa: BLE001
                u = ""
            if u in ("", "about:blank"):
                # ★ v1.0.31：统一走 `navigate()`（单标签导航 + 导航后沉底）
                try:
                    self.navigate(self.cfg.login.url, reason="保留标签页后打开首页")
                except Exception:  # noqa: BLE001
                    pass
        except Exception as exc:  # noqa: BLE001
            self.log.debug("整理标签页失败（不影响使用）：%s", exc)


    def keep_single_page(self) -> None:
        """保证"一个窗口只有一个页面"：多余的标签页一律关掉，**正在用的页面永不关闭**。

        之前的问题是：启动时挑了一个"看起来像抖音页"的标签当保留页，
        结果把正在用的 self.page 关掉了 → 后续所有操作都报
        "Target page, context or browser has been closed"。
        """
        try:
            ctx = self.context
            if ctx is None:
                return
            pages = list(ctx.pages)
            cur = self.page
            alive = False
            if cur is not None:
                try:
                    alive = not cur.is_closed()
                except Exception:  # noqa: BLE001
                    alive = False
            if not alive:
                picked = None
                for p in pages:  # 优先认领一个抖音页面
                    try:
                        if not p.is_closed() and "douyin.com" in (p.url or ""):
                            picked = p
                            break
                    except Exception:  # noqa: BLE001
                        continue
                if picked is None:
                    for p in pages:
                        try:
                            if not p.is_closed():
                                picked = p
                                break
                        except Exception:  # noqa: BLE001
                            continue
                if picked is None:
                    # ★ v1.0.31：这里就是任务书允许的**唯一例外** —— 窗口里一个标签都没有了
                    #   （启动阶段 / 所有标签都被关掉）→ 建 1 个。走 `_create_first_page()`
                    #   这一条统一的路（全项目只剩规范里那唯一一处 `context.new_page()`）。
                    self.log.warning("所有标签页都被关掉了，重新打开一个页面")
                    picked = self._create_first_page(self.cfg.login.url,
                                                     where="所有标签页都被关掉了")
                self.page = picked
                self.log.debug("原页面已关闭，已认领/新建一个页面继续")
            else:
                # ★ 当前页面还活着，但它只是 about:blank 空白页，
                #   而窗口里另有真正的抖音页 → 把工作页面认领回来（否则会出现
                #   "抖音页在后台、活动标签是个空白页"的怪现象）
                try:
                    cur_url = self.page.url or ""
                except Exception:  # noqa: BLE001
                    cur_url = ""
                if cur_url in ("", "about:blank"):
                    for p in pages:
                        try:
                            if p is self.page or p.is_closed():
                                continue
                            if "douyin.com" in (p.url or ""):
                                self.page = p
                                self.log.debug("当前标签是空白页，已把抖音页认领为工作页面")
                                break
                        except Exception:  # noqa: BLE001
                            continue
            # ★ v1.0.31：认领到的工作页要登记进 focus + 挂"每次导航后沉底"钩子
            self._register_page_with_focus(self.page)
            self._install_nav_guard(self.page)
            # 关掉除当前页面以外的所有标签页
            cap_ids = self._captcha_guard()        # ★ v1.0.7：验证码那一页不关
            for p in pages:
                if p is self.page:
                    continue
                try:
                    if id(p) in cap_ids:
                        self.log.info("验证码所在标签不关（正在等你手动完成验证）")
                        continue
                    if not p.is_closed():
                        p.close()
                        self.log.debug("已关掉多余标签页（保持一窗一页）")
                except Exception:  # noqa: BLE001
                    pass
            u = ""
            try:
                u = self.page.url or ""
            except Exception:  # noqa: BLE001
                u = ""
            if u in ("", "about:blank"):
                # ★ v1.0.31：统一走 `navigate()`（= 单标签导航 + 导航后沉底），不再裸 goto
                try:
                    self.navigate(self.cfg.login.url, reason="整理标签页后打开首页")
                except Exception:  # noqa: BLE001
                    pass
        except Exception as exc:  # noqa: BLE001
            self.log.debug("整理标签页失败（不影响使用）：%s", exc)

    def _close_blank_pages(self) -> None:
        """兼容旧调用：启动时整理一次标签页。"""
        self.keep_single_page()

    def artifact_dir(self) -> Path:
        d = self.cfg.debug_dir
        d.mkdir(parents=True, exist_ok=True)
        return d

    def _artifact_path(self, name: str, suffix: str) -> Path:
        """并行跑多个账号时，文件名里带上账号标识，避免互相覆盖。"""
        tag = (getattr(self.cfg.browser, "artifact_tag", "") or "").strip()
        tag = f"{tag}-" if tag else ""
        return self.artifact_dir() / f"{datetime.now():%Y%m%d-%H%M%S}-{tag}{name}{suffix}"

    def screenshot(self, name: str) -> Path | None:
        if not self.cfg.logging.save_debug_artifacts or self.page is None:
            return None
        path = self._artifact_path(name, ".png")
        try:
            self.page.screenshot(path=str(path), full_page=False)
            self.log.info("已保存截图：%s", path)
            return path
        except Exception as exc:  # noqa: BLE001
            self.log.debug("截图失败：%s", exc)
            return None

    def dump_html(self, name: str) -> Path | None:
        if not self.cfg.logging.save_debug_artifacts or self.page is None:
            return None
        path = self._artifact_path(name, ".html")
        try:
            path.write_text(self.page.content(), encoding="utf-8")
            self.log.info("已保存网页源码：%s", path)
            return path
        except Exception as exc:  # noqa: BLE001
            self.log.debug("保存源码失败：%s", exc)
            return None

    def wait(self, seconds: float) -> None:
        """可中断的等待（v1.5.0：以前是 time.sleep，点停止要等它睡完）。"""
        from .interrupt import sleep_interruptible

        sleep_interruptible(max(0.0, float(seconds)), self.stop_token)
