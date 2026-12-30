"""登录：检测登录状态，没登录就引导你扫码（登录态会一直保存在 .browser-profile）。"""

from __future__ import annotations

import time

from . import selectors as S
from .interrupt import page_sleep, sleep_interruptible, wait_for_interruptible

LOGGED_IN = "logged_in"
NEED_LOGIN = "need_login"
CAPTCHA = "captcha"
UNKNOWN = "unknown"


def _any_visible(page, css_list: list[str], per_timeout: int = 1200, stop_token=None) -> str | None:
    for sel in css_list:
        try:
            if wait_for_interruptible(page, sel, timeout=per_timeout, stop_token=stop_token, label=sel):
                return sel
        except Exception:  # noqa: BLE001 - 找不到就试下一个
            continue
    return None


def _text_visible(page, text: str, timeout: int = 800, stop_token=None) -> bool:
    try:
        return wait_for_interruptible(
            page, page.get_by_text(text, exact=False).first,
            timeout=timeout, stop_token=stop_token, label=f"文字「{text}」",
        )
    except Exception:  # noqa: BLE001
        return False


def detect_login_state(page, logger=None, stop_token=None) -> tuple[str, str]:
    """返回 (状态, 依据说明)。状态取值：logged_in / need_login / captcha / unknown

    判定顺序很关键：先看有没有**登录框**（这些文字只在未登录时出现），
    再看头像（严格判定，必须是真的头像图片）——否则会把导航里的「我的」链接当成头像。

    v1.5.0：每个等元素的地方都是 0.2~0.3 秒分片轮询，点「停止运行」最多 0.3 秒中断。
    """
    for text in S.LOGIN_DIALOG_TEXTS:
        if _text_visible(page, text, 600, stop_token):
            return NEED_LOGIN, f"页面上出现「{text}」"

    for text in S.CAPTCHA_TEXTS:
        if _text_visible(page, text, 400, stop_token):
            return CAPTCHA, f"页面上出现验证提示「{text}」"

    try:
        title = (page.title() or "").strip()
    except Exception:  # noqa: BLE001
        title = ""
    if any(k in title for k in ("验证", "安全", "拦截")):
        return CAPTCHA, f"页面标题是「{title}」"

    # 严格判断头像：必须是含图片的头像，且不在导航里
    try:
        hit = (S.eval_js(page, S.AVATAR_CHECK_JS, logger=logger) or "").strip()
        if hit:
            return LOGGED_IN, f"找到头像（{hit}）"
    except Exception as exc:  # noqa: BLE001
        if logger is not None:
            logger.debug("头像判定脚本出错：%s", exc)

    for sel in S.AVATAR_SELECTORS:  # 兜底：CSS 选择器
        hit = _any_visible(page, [sel], per_timeout=500, stop_token=stop_token)
        if hit:
            return LOGGED_IN, f"找到头像元素 {hit}"

    return UNKNOWN, "既没看到头像，也没看到登录提示"


def _open_login_dialog(page, logger, stop_token=None) -> bool:
    """把「扫码登录」的二维码弄出来。

    实测（2026-10）：**直接访问 https://www.douyin.com/user/self，未登录时会自动弹出
    带二维码的登录框**，比在首页找「登录」按钮可靠得多（首页有时是落地页，既没头像
    也没登录入口，就会卡住 —— 之前"添加新账号失败"就是这个原因）。

    v1.5.0：这里的 3 秒 / 2 秒等待都改成 0.25 秒分片，点停止最多 0.25 秒就退出。
    """
    # ① 最可靠：直接去「我的」页面，未登录必然弹二维码
    try:
        page.goto(S.SELF_PROFILE_URL, wait_until="domcontentloaded")
        page_sleep(page, 3.0, stop_token)
        state, why = detect_login_state(page, None, stop_token)
        if state == NEED_LOGIN:
            if logger:
                logger.info("登录二维码已经弹出来了（%s）", why)
            return True
        if state == CAPTCHA:
            if logger:
                logger.warning("出现了安全验证（%s）", why)
            return True
        if logger:
            logger.debug("打开「我的」页面后状态是 %s（%s）", state, why)
    except Exception as exc:  # noqa: BLE001
        if stop_token is not None:
            stop_token.check()   # 被强制关闭导致的异常 → 按"停止"抛出
        if logger:
            logger.debug("直接打开登录页失败：%s", exc)

    # ② 退回到老办法：点页面上的「登录」按钮
    for sel in S.LOGIN_BUTTON_SELECTORS:
        try:
            if not wait_for_interruptible(page, sel, timeout=1500, stop_token=stop_token, label=sel):
                continue
            loc = page.locator(sel).first
            loc.click()
            if logger:
                logger.info("已点击登录入口：%s", sel)
            page_sleep(page, 2.0, stop_token)
            return True
        except Exception:  # noqa: BLE001
            if stop_token is not None:
                stop_token.check()
            continue
    return False


def _refresh_qr_if_needed(page, logger, stop_token=None) -> bool:
    """二维码放久了会失效，看到「点击刷新」就点一下。"""
    for sel in S.QR_REFRESH_SELECTORS:
        try:
            if stop_token is not None:
                stop_token.check()
            loc = page.locator(sel).first
            if loc.is_visible(timeout=300):
                loc.click()
                if logger:
                    logger.info("二维码过期了，已自动点了一下刷新")
                page_sleep(page, 1.5, stop_token)
                return True
        except Exception:  # noqa: BLE001
            if stop_token is not None:
                stop_token.check()
            continue
    return False


def _focus_login_visible(page, cfg, logger, where: str = "") -> bool:
    """★ v1.0.17（紧急修复）：**需要登录 → 把窗口挪到屏幕内 + 置前**（进 login 可见模式）。

    用户原话：「我需要**打开浏览器的窗口**啊，**窗口打不开我连登录账号都不可以**」——
    走的是 `focus.for_login()`（`move_onscreen` + `bring_window_front(reason="login")`），
    并且进入 login 可见模式：登录完成前绝不再最小化 / 挪走。失败只记日志。
    """
    try:
        from . import focus
    except Exception as exc:  # noqa: BLE001
        logger.debug("导入 focus 失败（跳过「显示登录窗口」）：%s", exc)
        return False
    try:
        return bool(focus.for_login(page, logger, cfg=cfg))
    except Exception as exc:  # noqa: BLE001
        logger.debug("显示登录窗口失败（忽略）：%s", exc)
        return False


def _focus_login_done(page, cfg, logger, why: str = "登录成功") -> None:
    """★ v1.0.17：登录完成 → **回到后台运行模式**（重新最小化 + 挪回屏幕外）。

    例外：窗口是用户点顶部「🌐 打开登录窗口」自己开的（`keep_open`）→ 保持打开、
    只记一条 `检测到已登录 → 登录窗口保持打开（你可手动关闭）`。
    """
    try:
        from . import focus
        focus.exit_login_visible(session=focus.session_of_page(page), cfg=cfg,
                                 logger=logger, why=why)
    except Exception as exc:  # noqa: BLE001
        logger.debug("登录成功回到后台模式失败（忽略）：%s", exc)


def ensure_logged_in(
    page,
    cfg,
    logger,
    humanizer,
    timeout_seconds: int | None = None,
    stop_token=None,
    allow_wait: bool = True,
) -> bool:
    """确保处于登录状态；需要时留出时间让你扫码 / 过验证。

    stop_token : 传进来就会**每轮检查**，用户点「停止运行」立刻退出等待（不再傻等 300 秒）。
    allow_wait : False = 只在"登录新账号"时等待扫码；
                 跑任务/浏览时如果发现没登录，说明**登录态已过期** → 立刻结束，
                 不再干等（并交给上层提示"哪个号需要重新登录"）。

    ★ v1.5.7（任务 21）：登录/扫码过程中遇到安全验证（滑块/图形验证码）时，
      **不再立刻关窗口**，而是保持页面等你手动过验证（等多久 = login.timeout_seconds），
      过了就自动继续扫码登录。页面上会打标记 `_dsh_captcha_seen`，
      登录成功后由控制层自动清掉该账号的「需要验证码」提醒。
    """
    timeout = int(timeout_seconds if timeout_seconds is not None else cfg.login.timeout_seconds)
    logger.info("打开抖音首页，检查登录状态…")
    # ★ v1.0.7（用户要求 B）：这里**不再** page.bring_to_front() ——
    #   Chrome 自己启动的新窗口本来就在最前；平时我们不主动抢焦点，
    #   只有验证码路径才允许抬窗口（见 focus.bring_to_front 的白名单）。
    try:
        page.goto(cfg.login.url, wait_until="domcontentloaded")
    except Exception as exc:  # noqa: BLE001
        if stop_token is not None:
            stop_token.check()
        logger.warning("打开首页时出错（继续尝试）：%s", exc)
    humanizer.sleep(3.0, 5.0)

    state, why = detect_login_state(page, logger, stop_token)
    if state == LOGGED_IN:
        logger.info("已经是登录状态（%s）", why)
        # ★ v1.0.17：如果是"用户点「🌐 打开登录窗口」"开出来的窗口 → 保持打开；
        #   否则顺手确认一下"回到后台运行模式"（没进过 login 可见模式时它是 no-op）。
        _focus_login_done(page, cfg, logger, why="检测到已登录 → 回到后台运行模式")
        return True

    # ★ v1.0.17（紧急修复）：**需要登录就把窗口弹出来给你看** ——
    #   未登录 / 登录页 / 二维码 / 短信验证码，一律立刻挪到屏幕内 + 置前，
    #   并在登录完成前绝不再最小化 / 挪走。
    _focus_login_visible(page, cfg, logger, where="需要登录（%s）" % why)

    if state == CAPTCHA:
        _mark_captcha_seen(page)
        _print_captcha_help(logger, timeout)
    else:
        logger.warning("检测到未登录（%s）", why)
        if not _open_login_dialog(page, logger, stop_token):
            # 最后一招：明确告诉你在哪个窗口里手动点
            logger.warning(
                "没自动弹出二维码 —— 请在那个 Chrome 窗口里点右上角红色的「登录」，"
                "或直接访问 https://www.douyin.com/user/self 扫码。"
            )
        else:
            # ★ v1.0.17：二维码出来了 → 再确认一次窗口可见（不做"手动点任务栏"那一套了）
            _focus_login_visible(page, cfg, logger, where="二维码已弹出")
        _print_login_help(logger, timeout)

    # ★ 跑任务/浏览时发现没登录 = 登录态已过期：不要干等，立刻结束让上层去提示
    if not allow_wait:
        logger.error(
            "这个账号的登录态已过期（检测到未登录：%s）—— 已停止本账号的任务。"
            "请在控制台点「＋ 登录新账号」重新扫码登录。",
            why,
        )
        return False

    # ---------- 扫码等待循环（v1.5.0：0.25 秒一片，点停止最多 0.25 秒退出） ----------
    deadline = time.time() + timeout
    last_report = 0.0
    last_qr_check = time.time()
    last_state = state
    next_poll = time.time() + 3.0   # 每 3 秒查一次登录状态（中间按 0.25 秒分片睡）
    logger.info("开始扫码等待：点「停止运行」会立刻结束等待并关闭这个浏览器窗口")
    while time.time() < deadline:
        if stop_token is not None:
            stop_token.check()   # 用户点「停止运行」→ 立刻抛 RunAborted 退出等待

        now = time.time()
        if now >= next_poll:
            next_poll = now + 3.0
            state, why = detect_login_state(page, logger, stop_token)
            if state == LOGGED_IN:
                logger.info("登录成功（%s），继续执行任务", why)
                # ★ v1.0.17：登录成功 → **回到后台运行模式**（重新最小化 + 挪回屏幕外）；
                #   若这个窗口是你点「🌐 打开登录窗口」自己开的 → 保持打开（你来关）。
                _focus_login_done(page, cfg, logger, why="检测到已登录 → 回到后台运行模式")
                humanizer.sleep(2.0, 3.5)
                return True

            # 二维码会过期：每 25 秒看一次有没有「点击刷新」
            if state == NEED_LOGIN and time.time() - last_qr_check > 25:
                last_qr_check = time.time()
                _refresh_qr_if_needed(page, logger, stop_token)

            # 状态变化时再提示一次，避免刷屏又不会让你漏掉
            if state != last_state:
                if state == CAPTCHA:
                    _mark_captcha_seen(page)
                    _print_captcha_help(logger, max(int(deadline - time.time()), 0))
                elif state == NEED_LOGIN:
                    _print_login_help(logger, max(int(deadline - time.time()), 0))
                last_state = state

            if now - last_report > 15:
                logger.info("还在等你操作… 剩余 %d 秒（当前状态：%s）", max(int(deadline - now), 0), state)
                last_report = now

        # ★ 关键：这一觉是 0.25 秒一片睡的，随时能被打断
        sleep_interruptible(min(0.25, max(0.0, deadline - time.time())), stop_token)

    logger.error("等待登录超时（%d 秒）。可以调大 config.yaml 里的 login.timeout_seconds 后重试。", timeout)
    # ★ v1.0.17：超时后**保持窗口可见**（不再偷偷藏起来），什么时候关由你决定。
    try:
        from . import focus as _focus

        if _focus.login_visible_active(cfg):
            logger.warning(
                "等待登录超时了 —— 窗口**保持可见**（不会自动藏起来）；"
                "你可以继续在窗口里扫码登录，或直接关掉这个窗口（点顶部「🌐 打开登录窗口」可以再开）"
            )
    except Exception:  # noqa: BLE001
        pass
    return False


def _mark_captcha_seen(page) -> None:
    """★ v1.5.7：在页面上打个"这次登录遇到过验证码"的标记。

    登录成功后由控制层据此**自动清掉**该账号的「需要验证码」提醒
    （你手动过了验证 = 那个提醒不该继续挂着）。
    """
    try:
        page._dsh_captcha_seen = True
    except Exception:  # noqa: BLE001
        pass


def captcha_seen(page) -> bool:
    """★ v1.5.7：这次登录/运行过程中有没有遇到过验证码。"""
    try:
        return bool(getattr(page, "_dsh_captcha_seen", False))
    except Exception:  # noqa: BLE001
        return False


def _print_login_help(logger, timeout: int) -> None:
    logger.info("=" * 62)
    logger.info("请在弹出的浏览器窗口里用【抖音 App】扫码登录")
    logger.info("登录成功后会自动继续，最多等你 %d 秒", timeout)
    logger.info("=" * 62)


def _print_captcha_help(logger, timeout: int) -> None:
    logger.info("=" * 62)
    logger.info("检测到验证码：请在浏览器窗口里手动输入（最多等 %d 秒，还剩 %d 秒）…", timeout, timeout)
    logger.info("抖音弹出了安全验证（滑块 / 拼图）—— 这个必须人工过一下：")
    logger.info("  1. 在弹出的浏览器窗口里，按住滑块拖到缺口处，或按提示完成拼图；")
    logger.info("  2. 验证通过后，如果还要登录，再用抖音 App 扫码；")
    logger.info("  3. 验证一般只需要做一次（会记在 .browser-profile 里）。")
    logger.info("★ 这个窗口**不会**被程序关掉：它会停在这一页等你（等待期间程序不做任何点击/滑动）。")
    logger.info("最多等你 %d 秒", timeout)
    logger.info("=" * 62)
