"""作品详情页：检测是否已 点赞 / 收藏 / 评论，缺什么补什么。

安全要点：
    · 点赞/收藏都是「开关」，重复点 = 取消，所以点之前必须先判断状态；
    · 状态判断不出来时，默认不动它（config: actions.unknown_state_policy = skip）；
    · 点完之后再检测一次，确认真的生效了。
"""

from __future__ import annotations

import json
import math
import re
import time
from dataclasses import dataclass
from datetime import datetime

from . import selectors as S
from .control import RunAborted

#: ★ v1.0.12：**唯一**允许"把窗口恢复/置前"的调用理由（用户口径：除验证码外一律不许弹）。
#:   `feed._handle_search_captcha` / `control._captcha_popup_notify` 全是验证码路径，
#:   所以白名单只有 "captcha"；别的理由会直接 AssertionError（漏网之鱼跑不出来）。
ATTENTION_WHITELIST = frozenset({"captcha"})
#: 单测用：真正执行过几次"把窗口抬到前台"（用来断言"普通流程 0 次"）
_ATTENTION_CALLS: list = []


def attention_count() -> int:
    """真正执行过几次"把窗口抬到前台 + SW_RESTORE"（单测断言用）。"""
    return len(_ATTENTION_CALLS)


def reset_attention_count() -> None:
    _ATTENTION_CALLS.clear()


def attention_reasons() -> list:
    return list(_ATTENTION_CALLS)


def force_attention(page, logger=None, *, reason: str = "captcha") -> None:
    """强行把浏览器窗口拉到最前面并闪一下任务栏（**只在验证码路径**调用）。

    ★ v1.0.7（用户要求 B）：这里改成了 `focus.for_captcha()` ——
      · 它是**全项目唯一**允许 `page.bring_to_front()` 的入口（白名单 reason="captcha"）；
      · 顺便把"平时最小化"的窗口**恢复**出来（否则最小化的窗口你根本看不到验证码）；
      · 普通流程（切目标 / 打开页面 / 点作品卡片）**一律不再抬窗口**，这就是用户要的
        "除了有验证码的时候弹窗，其他时候都不弹窗"。
    ★ v1.0.12：再加一道白名单断言 —— 把窗口抬起来这件事**只有验证码路径**能做，
      而且验证码处理完会自动重新最小化（`VideoPage._minimize_after_captcha`）。
    """
    assert reason in ATTENTION_WHITELIST, (
        f"force_attention() 只允许验证码路径调用（收到 reason={reason!r}；"
        f"白名单={sorted(ATTENTION_WHITELIST)}）"
    )
    _ATTENTION_CALLS.append(str(reason))
    try:
        from .focus import for_captcha

        for_captcha(page, logger, where="验证码提醒")
    except Exception as exc:  # noqa: BLE001
        if logger is not None:
            logger.debug("把浏览器窗口拉到最前失败（不影响流程）：%s", exc)
    try:
        S.eval_js(page, "() => { try { window.focus(); } catch (e) {} }", logger=logger)
    except Exception:  # noqa: BLE001
        pass
    # ★ v1.0.30（本轮）：这里原来自己用 ctypes 调 `ShowWindow(SW_RESTORE)` +
    #   `SetForegroundWindow`（全项目唯一一处绕过白名单的"让窗口可见"）。
    #   现在统一收口到 `focus.raise_window_for_page()`：**先过 `may_show(reason)`**，
    #   只动本项目那个窗口（按 profile 精确认），没放行就一个显示动作都不做。
    try:
        from . import focus as _focus_mod

        _focus_mod.raise_window_for_page(page, reason=str(reason or "captcha"), logger=logger)
    except Exception as exc:  # noqa: BLE001
        if logger is not None:
            logger.debug("把浏览器窗口拉到最前失败（不影响流程）：%s", exc)
from .feed import VideoTarget

# ------------------------------------------------------------
#  ★ v1.5.3：默认静音 + 自动切「标清」
# ------------------------------------------------------------

#: 「只做一次」的小标记（page 挂不上自定义属性时兜底用）
_ONCE_FALLBACK: dict[int, set] = {}


def _once(page, key: str) -> bool:
    """同一页面上只做一次的事（返回 True = 这是第一次）。

    Playwright 的 Page 一般允许挂自定义属性；万一不允许就退回按 id 记一份。
    """
    mark = f"_dy_once_{key}"
    try:
        if getattr(page, mark, False):
            return False
        setattr(page, mark, True)
        return True
    except Exception:  # noqa: BLE001
        try:
            bucket = _ONCE_FALLBACK.setdefault(id(page), set())
            if key in bucket:
                return False
            bucket.add(key)
            if len(_ONCE_FALLBACK) > 64:      # 防止长跑期间无限增长
                for k in list(_ONCE_FALLBACK)[:32]:
                    _ONCE_FALLBACK.pop(k, None)
            return True
        except Exception:  # noqa: BLE001
            return True


def mute_video(page, logger=None) -> bool:
    """★ v1.5.3：把当前页面上所有 video 静音（muted=true; volume=0）。

    用户要求：目标作品与推荐页视频打开后**自动静音**，并在播放中周期性确保
    （每次滑动 / 每次动作前再调一次，这里很便宜：一次 evaluate）。
    **绝不影响主流程**：任何异常都只写 debug 日志，返回 False。
    """
    try:
        info = S.eval_js(page, S.MUTE_VIDEO_JS, logger=logger) or {}
    except Exception as exc:  # noqa: BLE001
        if logger is not None:
            logger.debug("静音播放失败（忽略，不影响任务）：%s", exc)
        return False
    try:
        muted = int(info.get("muted") or 0)
    except Exception:  # noqa: BLE001
        muted = 0
    if muted > 0 and logger is not None and _once(page, "mute_log"):
        logger.info("已静音播放（volume=0, muted=true）")
    return muted > 0


#: ★ v1.0：清晰度偏好顺序（用户要求：优先「标清 540P」，没有就「高清 720P」）。
QUALITY_PREFERENCE = ("标清", "高清")

#: ★ v1.0：菜单里**没有**目标档位时那句话（单测直接断言这串字）。
QUALITY_KEEP_TEXT = "清晰度菜单里没有 540P/720P（保留当前清晰度）"
#: ★ v1.0：找不到清晰度按钮/菜单时那句话（整次运行只记一次）。
QUALITY_MISSING_TEXT = "没找到清晰度菜单（跳过，不影响任务）"

#: ★ v1.0：整段"切清晰度"最多花多久（用户要求 ≤3 秒、可中断）。
QUALITY_BUDGET_S = 3.0

#: ★ v1.0：本进程里"没找到清晰度菜单"只报一次（同一个账号跑很多条作品时不刷屏）。
_QUALITY_MISSING_REPORTED = False


def _quality_missing_once(page=None) -> bool:
    """★ v1.0：`没找到清晰度菜单（跳过，不影响任务）` 整次运行**只记一次**。

    （v1.5.3 是按 page 记的，换一条作品就是新 page → 会重复刷；这里再加一道进程级开关。）
    """
    global _QUALITY_MISSING_REPORTED
    if _QUALITY_MISSING_REPORTED:
        return False
    _QUALITY_MISSING_REPORTED = True
    return True


def _quality_js(page, payload, logger=None) -> dict:
    """跑 selectors.QUALITY_MENU_JS（出错只写 debug，返回空 dict，绝不上抛）。"""
    try:
        res = S.eval_js(page, S.QUALITY_MENU_JS, payload, logger=logger) or {}
    except Exception as exc:  # noqa: BLE001
        if logger is not None:
            try:
                logger.debug("清晰度 DOM 脚本出错（op=%s）：%s", payload.get("op"), exc)
            except Exception:  # noqa: BLE001
                pass
        return {}
    return res if isinstance(res, dict) else {}


def _quality_sleep(page, secs: float) -> None:
    """等一小会儿（能用 Playwright 的 wait_for_timeout 就用，可被停止令牌打断）。"""
    try:
        page.wait_for_timeout(max(0, int(secs * 1000)))
    except Exception:  # noqa: BLE001
        try:
            time.sleep(max(0.0, secs))
        except Exception:  # noqa: BLE001
            pass


def _is_standalone_video_page(page) -> bool:
    """★ v1.0.2：当前页是不是**独立播放页**（/video/<id> 或 /note/<id>）。

    读不到 URL 时返回 True（保持老行为：按 Esc）—— 只有明确知道是"作品弹层页"
    （比如作者主页上弹出来的作品，URL 还是 /user/…）才不走 Esc 那条路。
    """
    try:
        url = str(getattr(page, "url", "") or "")
    except Exception:  # noqa: BLE001
        return True
    if not url:
        return True
    try:
        from urllib.parse import urlparse

        path = urlparse(url).path or ""
    except Exception:  # noqa: BLE001
        path = url
    return path.startswith("/video/") or path.startswith("/note/")


def _quality_close_menu(page, logger=None) -> None:
    """★ v1.0：菜单里没有想要的档位 → 关掉菜单（先点空白，再让 Python 按 Esc 兜底）。

    ★ v1.0.2：**只有独立播放页（/video/、/note/）才按 Esc**。
      真机实测（2026-10-15，勾选推荐功能 → 作者主页点作品卡片进入）：作品是**弹层**
      打开的（URL 还是 /user/…），这时按 Esc 会把**整个作品弹层一起关掉**，
      后面的关连播 / 按 P / 点赞收藏评论就全都没了目标。
      弹层页只走 JS 的"点空白关菜单"。
    """
    try:
        _quality_js(page, {"op": "close"}, logger)
    except Exception:  # noqa: BLE001
        pass
    if not _is_standalone_video_page(page):
        if logger is not None:
            try:
                logger.debug("当前是**作品弹层页**（不是 /video/ 独立页）→ 不按 Esc，免得把作品弹层一起关掉")
            except Exception:  # noqa: BLE001
                pass
        return
    try:
        page.keyboard.press("Escape")
    except Exception as exc:  # noqa: BLE001
        if logger is not None:
            try:
                logger.debug("按 Esc 关清晰度菜单失败（忽略）：%s", exc)
            except Exception:  # noqa: BLE001
                pass


def set_preferred_quality(
    page,
    logger=None,
    order: tuple[str, ...] = QUALITY_PREFERENCE,
    enabled: bool = True,
) -> bool:
    """★ v1.0（用户要求）：把播放清晰度切成 **优先「标清 540P」→ 其次「高清 720P」**。

    用户原话：「可以点击视频页面那个**智能**按钮，会弹出选项，如果有 540P 的标清选标清，
    如果没有就选 720P 的高清；调节视频清晰度的一般都在**倍速的左边**。」

    流程（全部**尽力而为**）：
      ① `QUALITY_MENU_JS('scan')` 先看"清晰度按钮在哪、菜单开没开"
         （按钮定位 = **倍速左边那个可点元素**，也兼容"按钮文案就是当前档位"）；
      ② 菜单没开 → 点开按钮，等浮层出现（小睡 250~400ms，再复查一次）；
      ③ 按 order 依次尝试（标清 → 高清），命中就点 + 日志 `已选择清晰度：标清 540P`；
      ④ 菜单里没有目标档位 → **关掉菜单** + 日志 `清晰度菜单里没有 540P/720P（保留当前清晰度）`；
      ⑤ 找不到按钮/菜单 → 整次运行**只记一次** `没找到清晰度菜单（跳过，不影响任务）`。

    **绝不中断任务**：除了"停止运行"（这里不涉及）以外的任何异常都被吃掉；
    整段有 QUALITY_BUDGET_S（3 秒）上限，超了立刻收手（不阻塞后面的点赞/收藏/评论）。
    """
    if not enabled:
        return False
    t0 = time.monotonic()

    def _left() -> float:
        return QUALITY_BUDGET_S - (time.monotonic() - t0)

    try:
        info = _quality_js(page, {"op": "scan"}, logger)
        if not info:
            if _quality_missing_once(page) and logger is not None:
                logger.info(QUALITY_MISSING_TEXT)
            return False
        if not info.get("hasOpener") and not info.get("menu"):
            if _quality_missing_once(page) and logger is not None:
                logger.info(QUALITY_MISSING_TEXT)
            if logger is not None:
                try:
                    logger.debug("清晰度按钮没找到（倍速左边没有可点控件，也没有档位文案按钮）")
                except Exception:  # noqa: BLE001
                    pass
            return False

        if logger is not None:
            try:
                logger.debug(
                    "清晰度按钮：文案=「%s」定位=%s｜菜单开着=%s｜菜单项=%s",
                    info.get("openerText") or "?",
                    info.get("how") or "?",
                    bool(info.get("menu")),
                    "/".join([str(w) for w in (info.get("words") or [])][:12]) or "（还没看到）",
                )
            except Exception:  # noqa: BLE001
                pass

        def _try(tier: str) -> tuple[bool, str, bool, list[str]]:
            """点一个档位：返回 (点到没有, 命中的文案, 点完菜单还开着没有, 菜单项文案)。

            菜单没开时 JS 会顺手点开按钮再选；还没选到就等一会儿（浮层渲染）再试一次。
            命中的文案优先用**界面原文**（raw，例如「标清 540P」），日志才跟用户看到的一致。
            """
            nonlocal opened_by_us
            res = _quality_js(page, {"op": "click", "tier": tier}, logger)
            if res.get("hasOpener"):
                # 只要页面上有"清晰度按钮"，JS 这一趟就可能点开过菜单 → 认为菜单是我们开的
                opened_by_us = True

            def _hit(r: dict) -> tuple[bool, str, bool, list[str]]:
                txt = str(r.get("raw") or r.get("text") or tier).strip()
                return True, txt, bool(r.get("menu")), list(r.get("words") or [])

            if res.get("clicked"):
                return _hit(res)
            if res.get("hasOpener") and not res.get("menu"):
                _quality_sleep(page, 0.35)     # 等浮层渲染出来再试一次
                res = _quality_js(page, {"op": "click", "tier": tier}, logger)
                if res.get("clicked"):
                    return _hit(res)
            if res.get("menu") or res.get("menuCandidates"):
                return False, "", bool(res.get("menu")), list(res.get("words") or [])
            return False, "", False, list(res.get("words") or [])

        saw_menu = bool(info.get("menu"))
        # ★ v1.0.2：菜单是不是**我们这次点开的**（不是的话收尾时绝不去"关"它 —— 见下面注释）
        opened_by_us = False
        words: list[str] = list(info.get("words") or [])
        for tier in order:
            if _left() <= 0.2:
                break
            ok, text, still_open, got_words = _try(tier)
            if got_words:
                words = got_words
            saw_menu = saw_menu or still_open
            if ok:
                if logger is not None:
                    logger.info("已选择清晰度：%s", text)
                return True

        if saw_menu:
            # 菜单确实开着，但里面没有目标档位 → 关掉菜单，保留当前清晰度
            # ★ v1.0.2：**只有"菜单是我们这次点开的"才去关**。
            #   真机实测（2026-10-15，勾选推荐功能 + 作者主页点作品卡片进入）：
            #   扫描会把"当前档位文案「智能」"误判成"菜单开着"，然后这里去关菜单
            #   （JS document.body.click() + Python 按 Esc），**把整个作品弹层一起关掉了**，
            #   后面关连播 / 按 P / 点赞收藏评论全部失去目标。
            #   不是我们开的菜单，就不碰它（它只是底部一个小浮层，不影响点右侧图标）。
            if opened_by_us:
                _quality_close_menu(page, logger)
            elif logger is not None:
                try:
                    logger.debug(
                        "清晰度菜单不是本次点开的（只看到当前档位「%s」）→ 不动它，避免把作品弹层一起关掉",
                        "/".join([str(w) for w in words][:6]) or "?",
                    )
                except Exception:  # noqa: BLE001
                    pass
            if logger is not None:
                try:
                    logger.info(QUALITY_KEEP_TEXT)
                    logger.debug("清晰度菜单里的档位：%s", "/".join([str(w) for w in words][:12]) or "（读不到）")
                except Exception:  # noqa: BLE001
                    pass
            return False

        if _quality_missing_once(page) and logger is not None:
            logger.info(QUALITY_MISSING_TEXT)
        return False
    except Exception as exc:  # noqa: BLE001 - 切清晰度失败绝不能影响任务
        if logger is not None:
            try:
                logger.debug("切清晰度出错（忽略，不影响任务）：%s", exc)
            except Exception:  # noqa: BLE001
                pass
        return False


def set_quality_sd(page, logger=None) -> bool:
    """★ v1.5.3 的老接口（保留，老脚本/老单测还在用）→ ★ v1.0 起转调新实现。

    用户要求（v1.0）：**优先「标清 540P」，没有就「高清 720P」**（原来是"只切标清，
    切不到就算了"）。入口仍是"倍速左边那个清晰度按钮"，找不到只记一次日志、绝不中断任务。
    """
    return set_preferred_quality(page, logger)


def ensure_playback_comfort(page, cfg, logger=None) -> None:
    """★ v1.5.3：打开视频后的统一"播放舒适度"处理 = 静音（+ 尽力切标清）。

    两项都由 config.yaml 控制：actions.mute_by_default / actions.quality_sd，
    任何失败都只记日志，绝不中断任务。
    """
    acts = getattr(cfg, "actions", cfg)
    try:
        if bool(getattr(acts, "quality_sd", True)):
            set_quality_sd(page, logger)
    except Exception as exc:  # noqa: BLE001
        if logger is not None:
            logger.debug("切清晰度出错（忽略）：%s", exc)
    try:
        if bool(getattr(acts, "mute_by_default", True)):
            mute_video(page, logger)
    except Exception as exc:  # noqa: BLE001
        if logger is not None:
            logger.debug("静音出错（忽略）：%s", exc)


# 动作结果状态
DONE = "done"                      # 本次操作成功
SKIPPED_DONE = "skipped_done"      # 之前已经做过了，跳过
SKIPPED_UNKNOWN = "skipped_unknown"  # 状态读不出来，按配置跳过
FAILED = "failed"
UNSUPPORTED = "unsupported"

# ============================================================
#  ★ v1.0.13（P0）：点赞/收藏"绝不重复点导致取消"的一组参数
#   用户原话：「对**第二个及后面**的作品，推荐和评论正常，但**点赞和收藏都是成功之后
#   又被操作了一次给取消了**，请优化。」
#   真机根因 = 点击后 DOM 状态翻转有延迟，而老代码只读**一次**就下结论 → 误判"没生效"
#   → 第二次点击 → 把已生效的取消。所以：
#     · 点后**有界轮询** TOGGLE_POLL_INTERVAL_SECONDS 读一次、最多 TOGGLE_FLIP_TIMEOUT_SECONDS；
#     · 只有轮询超时才允许**重试一次**，重试前必须**再读一次状态**；
#     · 同作品同动作两次点击**间隔 ≥ TOGGLE_MIN_CLICK_GAP**；
#     · 切作品后读状态之前先确认"当前作品 id == 目标作品 id"（WORK_READY_WAIT_SECONDS）。
# ============================================================
# ============================================================
#  ★ v1.0.15（任务 B）：点赞/收藏 **只点一次**
#   用户原话（强调三遍）：「点赞还是会失败。**你就不能只点一次吗？点赞和收藏不要点两次！
#   不要点两次！点一次就行**。**不要使用快捷键**对于点赞和收藏，然后**识别那个心有没有变红**，
#   收藏也是，**点一次看看有没有变黄**。现在还是第二次的点赞和收藏失败。为什么**只进行点赞
#   收藏和评论时逻辑可以，到了加个推荐就不行了**？」
#
#   三条硬规矩（单测锁死）：
#     ① **各只允许点击 1 次**（`actions.like_max_clicks` / `actions.collect_max_clicks`，
#        默认 **1**；=1 时**绝不允许出现第二次点击**，"重试第二次"那条路整体不可达）；
#     ② 点完**只校验、不重试**：**心是否变红**（点赞）/ **星是否变黄**（收藏）——
#        读计算样式 `color`/`fill` + `data-e2e-state` **双判据**，0.3/0.8/1.5 秒各读一次，
#        取"是否**曾**变红/变黄"（避免瞬时抖动误判）；
#     ③ 校验不过 → **记一次失败并继续**（不点第二次、不取消）；
#     ④ **全程不用快捷键**（点赞/收藏这条链路上一个键盘操作都没有，只用鼠标点按钮）。
#
#   ★ 为什么会"加了推荐就失败"（父代理给的技术判断，本次按此实现）：
#     按 P（推荐）会让抖音**重渲染右侧操作栏/弹层** —— 按 P **之前**解析好的元素/坐标
#     在重渲染后失效或错位 → 第一次点击"点了个寂寞" → 校验读不到红心 →
#     （旧逻辑）点第二次 → 恰好把第一次**已生效**的点赞**取消**。
#     所以：**每次点击之前，紧贴着点击那一刻重新解析元素**（`_resolve_fresh`），
#     点击用**元素中心坐标**（`bounding_box` 中心，不用任何缓存坐标），
#     并且用"页面操作代号"断言：解析发生在按 P **之后**、解析与点击之间**没有别的页面操作**。
# ============================================================
#: 点赞最多点几次（默认 1 = 只点一次，绝不出现第二次）
DEFAULT_LIKE_MAX_CLICKS = 1
#: 收藏最多点几次（默认 1 = 只点一次，绝不出现第二次）
DEFAULT_COLLECT_MAX_CLICKS = 1
#: 点完校验颜色的采样时刻（秒）—— 取"曾变红/曾变黄"，避免瞬时抖动误判
TOGGLE_COLOR_SAMPLES = (0.3, 0.8, 1.5)

#: 点击前必打的日志（用户点名要能在真机日志里核对）
CLICK_ONE_ONLY_TEXT = "%s：第 %d 次点击（作品 %s）｜点击 1 次（坐标 %d,%d，元素在按 P 之后重新解析）"
#: 校验通过（颜色判据）
COLOR_VERIFIED_TEXT = "%s：心的颜色=%s（判定=已变红）｜作品 %s"          # 点赞
COLOR_VERIFIED_YELLOW_TEXT = "%s：星的颜色=%s（判定=已变黄）｜作品 %s"   # 收藏
#: 校验不过（**不再点第二次**）
COLOR_FAILED_TEXT = ("%s失败：点击 1 次后 %s 没有变色（读到 %s，颜色=%s）→ "
                     "按「只点一次」的规矩**绝不再点第二次**（再点就是把已生效的取消），本条记为失败并继续")
#: 点赞前"视频在播放"的判据（用户要求日志里能核对）
PLAYING_BEFORE_LIKE_TEXT = "点赞前：视频在播放=%s"
PLAYING_RESUME_TEXT = "点赞前视频是暂停的（paused=True）→ 先让它播起来（不点赞）：%s"
#: 元素在按 P 之前解析过（说明复用了按 P 之前的句柄）→ 必须重新解析
STALE_HANDLE_TEXT = ("%s：检测到当前元素句柄是**按 P 之前**解析的（句柄代号 %d < 按 P 代号 %d）"
                     "→ 立刻重新解析一次（绝不复用按 P 之前解析的句柄/坐标）")
#: "页面被重渲染过"的证据（按 P 之后解析，必须看到）
RERESOLVED_AFTER_P_TEXT = "%s：已在按 P 之后**重新解析**元素（解析序号 %d，页面操作代号 %d ≥ %d）"

#: ★ v1.0.15（任务 C）："点赞/收藏被限制"的页面文案（点完/点前扫页面可见弹层）
#:   用户原话：「有的账号点赞超过上限会被抖音封禁；被封禁时希望操作账号库里那个账号
#:   有个小的点赞收藏被封禁的标识。」
LIKE_LIMIT_TEXTS: tuple[str, ...] = (
    "操作频繁", "请稍后再试", "点赞失败", "无法点赞", "账号异常", "被限制",
    "操作过于频繁", "点赞过于频繁", "暂时无法", "稍后再试",
)
#: 命中限制文案时的日志
LIKE_LIMIT_HIT_TEXT = "⚠ 检测到点赞/收藏被限制的页面提示：%s"
#: 扫可见提示层的 JS（只认**小面积、可见**的弹层/提示，绝不整页搜正文）
LIKE_LIMIT_JS = r"""
() => {
  const hits = [];
  const TEXTS = ["操作频繁", "请稍后再试", "点赞失败", "无法点赞", "账号异常",
                 "被限制", "操作过于频繁", "点赞过于频繁", "暂时无法", "稍后再试"];
  const nodes = document.querySelectorAll('div,span,p,section,aside');
  for (const el of nodes) {
    let t = (el.textContent || '').trim();
    if (!t || t.length > 40) continue;
    if (!TEXTS.some(k => t.indexOf(k) !== -1)) continue;
    let r;
    try { r = el.getBoundingClientRect(); } catch (e) { continue; }
    if (!r || r.width < 20 || r.height < 10) continue;
    if (r.width > 560 || r.height > 220) continue;
    let st;
    try { st = getComputedStyle(el); } catch (e) { st = null; }
    if (st && (st.display === 'none' || st.visibility === 'hidden' || st.opacity === '0')) continue;
    if (r.bottom <= 0 || r.right <= 0 || r.top >= innerHeight || r.left >= innerWidth) continue;
    hits.push(t.slice(0, 40));
    if (hits.length >= 4) break;
  }
  return { hit: hits.length > 0, texts: Array.from(new Set(hits)) };
}
"""

#: 同一账号"连续失败"的计数（进程级；跨作品累加，成功一次清零）——打 like_blocked 用
_LIKE_FAIL_STREAK = {"n": 0, "texts": []}
#: 连续失败达到这个数 → 认定"点赞/收藏被封禁/受限"
LIKE_BLOCK_THRESHOLD = 2

# ============================================================
#  ★ v1.0.15（任务 B）：两条 JS —— 元素中心坐标 / 颜色+状态双判据
#   都走 `S.eval_js(page, 源码, 参数)`（源码当参数传，只解析一次；见 v1.0.10 的 P0 根因）
# ============================================================
#: 读一个选择器命中的元素**中心**的视口坐标（取盒子失败时返回 ok=False）
_CENTER_JS = r"""
(sel) => {
  const el = document.querySelector(sel);
  if (!el) return { ok: false, why: 'not-found' };
  let r;
  try { r = el.getBoundingClientRect(); } catch (e) { return { ok: false, why: 'rect:' + e }; }
  if (!r || r.width <= 0 || r.height <= 0) return { ok: false, why: 'no-box' };
  return { ok: true, x: r.left + r.width / 2, y: r.top + r.height / 2,
           w: r.width, h: r.height };
}
"""

#: ★ v1.0.15（任务 B）：读点赞/收藏按钮的**颜色 + 状态双判据**。
#:   · color/fill：计算样式优先，`fill` 属性兜底（心/星是 SVG，两处都要读）；
#:   · e2eState：`data-e2e-state`（视频页隐藏元素的"已赞/未赞"最准）；
#:   · redish / yellowish：颜色判定 —— 抖音红 ≈ rgb(254,44,85)；收藏黄 ≈ rgb(255,193,7) 一类。
#:   ⚠ 变量名刻意与 `selectors.READ_STATE_JS` 保持一致（`rgbRe` / `redish` / `yellowish`）：
#:     老脚本/老单测按"源码里有没有这些记号"来路由假实现，改了名字会让它们认不出来。
READ_TOGGLE_MARKS_JS = r"""
(sel) => {
  const el = document.querySelector(sel);
  if (!el) return { ok: false, state: 'missing', signals: ['元素不存在'] };
  const rgbRe = /rgba?\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)/;
  const hexRe = /^#([0-9a-f]{6})$/i;
  const toRgb = (c) => {
    let m = rgbRe.exec(String(c || ''));
    if (m) return [+m[1], +m[2], +m[3]];
    m = hexRe.exec(String(c || ''));
    if (m) {
      const h = m[1];
      return [parseInt(h.slice(0, 2), 16), parseInt(h.slice(2, 4), 16), parseInt(h.slice(4, 6), 16)];
    }
    return null;
  };
  const nodes = [el];
  el.querySelectorAll('svg, use, path, i, span').forEach((n) => nodes.push(n));
  const colors = [];
  const fills = [];
  for (const n of nodes) {
    if (!n || !n.getAttribute) continue;
    try {
      const st = getComputedStyle(n);
      if (st && st.color) colors.push(st.color);
      if (st && st.fill && st.fill !== 'none') fills.push(st.fill);
    } catch (e) {}
    const f = n.getAttribute('fill');
    if (f && f !== 'none' && f !== 'currentColor') fills.push(f);
  }
  let redish = '', yellowish = '';
  for (const c of colors.concat(fills)) {
    const v = toRgb(c);
    if (!v) continue;
    const r = v[0], g = v[1], b = v[2];
    // 红：R 明显最大、且够饱和（抖音红 254,44,85 / 255,45,85 …）
    if (!redish && r > 170 && g < 120 && b < 140 && (r - g) > 60) redish = String(c);
    // 黄/金：R、G 都高、B 明显低（255,193,7 / 250,190,20 …）
    if (!yellowish && r > 170 && g > 140 && b < 130 && (r - b) > 70 && (g - b) > 50) yellowish = String(c);
  }
  const e2eState = (el.getAttribute('data-e2e-state') || '').trim();
  const e2eName = (el.getAttribute('data-e2e') || '').trim();
  let state = 'unknown';
  const low = (e2eState || '').toLowerCase();
  if (low) {
    if (low.indexOf('-no-') !== -1 || low.indexOf('no-') === 0) state = 'inactive';
    else if (/digg|liked|like|collect|favor/.test(low)) state = 'active';
  }
  const signals = [];
  if (e2eState) signals.push('data-e2e-state=' + e2eState);
  if (e2eName) signals.push('data-e2e=' + e2eName);
  if (redish) signals.push('红=' + redish);
  if (yellowish) signals.push('黄=' + yellowish);
  if (!redish && !yellowish && colors.length) signals.push('color=' + colors[0]);
  return { ok: true, state: state, color: colors[0] || '', fill: fills[0] || '',
           e2eState: e2eState, e2eName: e2eName, red: !!redish, yellow: !!yellowish,
           redColor: redish, yellowColor: yellowish, signals: signals };
}
"""


# ============================================================
#  ★ v1.0.19（本次）②：点赞/收藏「点 1 次 → 等 5 秒验证 → 失败才用快捷键」
# ------------------------------------------------------------
#  用户口径（逐字确认）：
#    「点一次 → 等 5 秒验证 → 失败才用快捷键；快捷键：点赞 = Z，收藏 = C」；
#    「颜色判据必须修可靠：不要读外层文字颜色（真机读到的是白色 rgba(255,255,255,0.9)），
#      要读**按钮内部 svg/path 的 fill / currentColor**」。
#  判据（两个都读，任一命中即算完成）：
#    · 点赞"粉红"：fill 的 R 明显大于 G/B（R>200 且 G<150），或命中 data-e2e-state=video-player-is-digged；
#    · 收藏"黄"  ：R、G 高、B 低（R>200 且 G>150 且 B<120），或命中 video-player-is-collected。
#  流程（每个作品都走这一套，推荐方式/其他方式都适用）：
#    ① 按现有方式定位并**点 1 次**；
#    ② 花 `actions.toggle_confirm_seconds`（默认 5.0 秒）确认状态（每 0.3 秒采样一次）；
#    ③ 成功 → 下一步；
#    ④ 没成功 → **先确认当前不是已完成状态**（防止快捷键把已生效的取消）→
#       按 `actions.like_hotkey`（默认 z）/ `actions.collect_hotkey`（默认 c）**各只按 1 次** → 再验证；
#    ⑤ 仍失败 → 记失败并继续（**不点第三次、不连环按**）。
# ============================================================
#: 点完之后"确认状态"的默认时长（秒）—— 配置 `actions.toggle_confirm_seconds` 可改
DEFAULT_TOGGLE_CONFIRM_SECONDS = 5.0
#: 确认期间的采样间隔（秒）—— 用户点名"每 0.3 秒读一次"
TOGGLE_CONFIRM_INTERVAL = 0.3
#: 默认快捷键（配置 `actions.like_hotkey` / `actions.collect_hotkey` 可改）
DEFAULT_LIKE_HOTKEY = "z"
DEFAULT_COLLECT_HOTKEY = "c"
#: 用户点名要能在日志里核对的形态：
#:   `点赞判据：svg.fill=rgb(254,44,85)（粉红，命中）｜e2e-state=…`
LIKE_JUDGE_LOG = "点赞判据：svg.fill=%s（%s）｜e2e-state=%s"
COLLECT_JUDGE_LOG = "收藏判据：svg.fill=%s（%s）｜e2e-state=%s"
#: 点 1 次后 **没** 在确认时长内完成 → 改用快捷键（各只按 1 次）
HOTKEY_FALLBACK_LOG = ("%s：点了 1 次后 %.1f 秒内没确认成功（%s）→ 该作品改用快捷键「%s」"
                       "（先确认当前不是已完成状态，只按 1 次）")
HOTKEY_PRESS_LOG = "%s：按快捷键「%s」1 次（第 1 次，也是唯一一次）"
HOTKEY_SKIP_DONE_LOG = "%s：确认时发现其实**已经完成**（%s）→ **绝不按快捷键**（按了会把已生效的取消）"
HOTKEY_STILL_FAIL_LOG = ("%s失败：点了 1 次 + 快捷键「%s」1 次仍没确认成功（%s）→ "
                         "记失败并继续（**绝不点第三次、绝不连环按**）")

# ============================================================
#  ★ v1.0.22（本次）：推荐方式「**快捷键优先**」+ 动作间隔保护 + 前置确认
# ------------------------------------------------------------
#  用户原话（唯一焦点）：
#    「推荐方式的**第二个作品**进行点赞收藏还是没成功。接下来：推荐方式的点赞收藏
#      **第一次就直接用快捷键**（点赞 Z / 收藏 C），之后再判断是否成功。」
#  父代理根因（真机待验）：① 抖音风控/限流（连续点赞被静默丢弃）② 视频没真正播放
#    ③ 读到上一个作品的状态残影 ④ 按 P 后重渲染导致缓存坐标点空 ⑤ 焦点不在视频页。
#  本段按用户确认的三条口径实现（A 快捷键优先 / B 间隔 3~5 秒 / C 快捷键前确认在播放）。
# ============================================================
#: 推荐方式下**先按快捷键**（配置 `actions.like_hotkey_first`，默认 True）
DEFAULT_LIKE_HOTKEY_FIRST = True
#: 动作间隔保护的默认值 / 上下限（秒）—— 配置 `actions.toggle_gap_seconds`，**夹在 3~5**
DEFAULT_TOGGLE_GAP_SECONDS = 4.0
TOGGLE_GAP_MIN_SECONDS = 3.0
TOGGLE_GAP_MAX_SECONDS = 5.0
#: 动作间隔保护的日志（用户点名逐字）
GAP_WAIT_LOG = "动作间隔保护：等待 %.1f 秒（避免抖音限流）"
GAP_ENTRY_WAIT_LOG = "动作间隔保护：等待 %.1f 秒（避免抖音限流）｜进入下一个作品后（关连播/等 5 秒之后额外等待）"
GAP_SKIP_LOG = "动作间隔保护：距上次动作 %.1f 秒 ≥ %.1f 秒，无需额外等待"
#: 前置确认（用户点名逐字：`前置：视频在播放=True/False｜焦点=页面｜作品 id=…`）
PREREQ_LOG = "前置：视频在播放=%s｜焦点=%s｜作品 id=%s"
PLAYING_PROGRESS_LOG = "前置：视频在播放=%s｜当前时间 %.1fs / 总长 %.1fs"
#: 快捷键优先成功 / 失败（用户点名逐字）
HOTKEY_FIRST_OK_LOG = "%s：快捷键 %s 成功（判据=%s）"
HOTKEY_FIRST_CLICK_OK_LOG = "%s：点击 %d 次成功（判据=%s）｜快捷键未生效后补点"
HOTKEY_FIRST_RETRY_LOG = "%s：快捷键「%s」1 次没生效（%s）→ **改为点击 1 次**（第 1 次点击）"
HOTKEY_FIRST_RETRY2_LOG = "%s：点击 1 次没生效（%s）→ **再点击 1 次**（第 2 次，也是最后一次）"
HOTKEY_FIRST_FAIL_LOG = "%s失败（快捷键+点击2次均未生效）"
HOTKEY_FIRST_CACHE_LOG = ("%s：前置 0 次动作——读到的已经是完成状态（%s）→ **不按快捷键、不点击**"
                          "（按了/点了就是把已生效的取消）")
#: 已完成后（0 次动作）返回的说明
HOTKEY_FIRST_ALREADY_TEXT = "%s已是完成状态（%s）→ 0 次动作（不按快捷键、不点击，避免取消）"

# ============================================================
#  ★ v1.0.23（本次）：状态判读改成「**可见性优先 + 强弱判据**」
# ------------------------------------------------------------
#  用户截图铁证（v1.0.22 的 bug）：
#    控制台 `读取点赞状态=active（隐藏元素 data-e2e-state=active → active）`
#    → `点赞：已是激活状态（跳过，避免取消）｜点击 0 次`；
#    而页面截图里**心是白色描边（未点赞）**、计数 12 没变。
#  用户确认的三条口径（写死）：
#    ① 以**颜色/计数**为准：e2e-state 说已完成、但颜色不是粉红/黄、计数也没变 → 判**不可信**
#       → 正常动手一次（推荐方式仍快捷键优先）再验证；
#    ② **隐藏元素一律忽略**（宽高为 0 / display:none / visibility:hidden / opacity:0 /
#       不在视口内），只记日志 `已忽略隐藏元素 N 个`；
#    ③ **计数 +1 也算完成**（点赞数/收藏数变化）。
#  判据分级：
#    · 强判据（可信）：粉红 ≈#FE2C55 / 黄 ≈#FFC107 / 计数比基线 +1；
#    · 弱判据（仅参考）：**可见元素**的 `data-e2e-state = is-digged / is-collected`；
#    · 决策：强判据命中 → 已完成（0 次动作）；只有弱判据 → **不可信 → 动手一次**；
#      强弱都没有 → 未完成 → 动手。
# ============================================================
#: 用户点名逐字的三行日志（单测直接断言这几串字）
STATE_JUDGE_VISIBLE_LOG = "状态判读：%s"
STATE_JUDGE_STRONG_LOG = "强判据：粉红=%s｜黄=%s｜计数=%s（%s）"
STATE_JUDGE_DONE_LOG = "判定：已完成（强判据命中：%s）→ 0 次动作"
STATE_JUDGE_UNTRUSTED_LOG = "判定：不可信（仅弱判据 active，颜色与计数均未变）→ 动手一次"
STATE_JUDGE_NOT_DONE_LOG = "判定：未完成（强弱判据都没有）→ 动手一次"
STATE_JUDGE_UNREADABLE_LOG = "判定：状态读不出（可见元素/颜色/计数都没读到）→ 按配置处理"
#: 用户要求"日志必须写明"的那一句（弱判据单独命中时）
STATE_JUDGE_UNTRUSTED_ALSO = "强判据均未命中、仅弱判据=active → 判不可信 → 动手一次"
#: 已完成时返回给上层的话术（必须带"避免取消"，老单测/t280③17 按这句断言）
STATE_JUDGE_DONE_TEXT = "%s已是完成状态（强判据命中，跳过，避免取消）｜点击 0 次｜判据=%s"
#: ★ v1.0.23：**动作之后**再读一次、与基线比对（用户要求"动作后比对 +1"）
POST_ACTION_JUDGE_LOG = "动作后判据：粉红=%s｜黄=%s｜计数=%s（%s）→ 已完成（强判据命中：%s）"

#: ★ v1.0.19：只读**按钮内部 svg/path 的 fill / currentColor**（**故意不读外层文字颜色**）。
#:   真机上外层文字颜色是白色 `rgba(255,255,255,0.9)` → 读它必然误判。
#:   ⚠ 变量名保留 `rgbRe` / `redish` / `yellowish`（老脚本/老单测按这些记号路由假实现）。
READ_TOGGLE_FILL_JS = r"""
(sel) => {
  const el = document.querySelector(sel);
  if (!el) return { ok: false, state: 'missing', signals: ['元素不存在'] };
  const rgbRe = /rgba?\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)/;
  const hexRe = /^#([0-9a-f]{6})$/i;
  const toRgb = (c) => {
    let m = rgbRe.exec(String(c || ''));
    if (m) return [+m[1], +m[2], +m[3]];
    m = hexRe.exec(String(c || ''));
    if (m) {
      const h = m[1];
      return [parseInt(h.slice(0, 2), 16), parseInt(h.slice(2, 4), 16), parseInt(h.slice(4, 6), 16)];
    }
    return null;
  };
  // 只收集**按钮内部**的 svg / use / path（按钮自己就是 svg 时也算）
  const nodes = [];
  try {
    el.querySelectorAll('svg, use, path, g').forEach((n) => nodes.push(n));
  } catch (e) {}
  const tag = String(el.tagName || '').toLowerCase();
  if (tag === 'svg' || tag === 'path' || tag === 'use') nodes.push(el);
  // ★ v1.0.23（**真机实测逼出来的修正**）：`fill="currentColor"` 必须换成**计算后的颜色**。
  //   实测（已点赞的作品）：svg 上写着 `fill="currentColor"`，老代码把这个**字符串本身**
  //   当成颜色 → Python 侧解析不出 RGB → "粉红"判据失效 → 把"已点赞"误判成"不可信"→
  //   又按了一次 Z 把已生效的点赞**取消**（然后再点一次补回来）。
  //   现在：currentColor → 用 getComputedStyle 的 color/fill 解析出来的真实颜色。
  const fills = [];
  const seenFill = {};
  const pushColor = (cand) => {
    const c = String(cand == null ? '' : cand).trim();
    if (!c || c === 'none' || c === 'transparent') return;
    const v = toRgb(c);
    if (!v) return;
    const key = c.toLowerCase();
    if (seenFill[key]) return;
    seenFill[key] = 1;
    fills.push({ raw: c, rgb: v });
  };
  for (const n of nodes) {
    if (!n || !n.getAttribute) continue;
    let st = null;
    try { st = getComputedStyle(n); } catch (e) { st = null; }
    let attr = '';
    try { attr = String(n.getAttribute('fill') || '').trim(); } catch (e) { attr = ''; }
    const compFill = st ? String(st.fill || '').trim() : '';
    const compColor = st ? String(st.color || '').trim() : '';
    if (attr && attr.toLowerCase() === 'currentcolor') {
      // currentColor → 真实颜色（这才是用户肉眼看到的粉红/黄）：
      //   ① 先看这个节点**计算后的 fill**（真机上就是粉红 rgb(251,44,84)）；
      //   ② 再看它自己的 color；③ 最后看**祖先**的 color（图标色常常从外层继承）。
      pushColor(compFill);
      pushColor(compColor);
      let p = el.parentElement;
      for (let k = 0; k < 3 && p; k += 1) {
        let ps = null;
        try { ps = getComputedStyle(p); } catch (e) { ps = null; }
        if (ps) pushColor(String(ps.color || ''));
        p = p.parentElement;
      }
    } else {
      pushColor(attr);
      pushColor(compFill);
      pushColor(compColor);
    }
  }
  // 外层文字颜色**故意不读**（真机白色会误判）
  let redish = '', yellowish = '', svgFill = '';
  for (const it of fills) {
    const r = it.rgb[0], g = it.rgb[1], b = it.rgb[2];
    if (!svgFill) svgFill = it.raw;
    // 粉红：R 明显大于 G/B（抖音红 ≈ rgb(254,44,85)）
    if (!redish && r > 200 && g < 150) {
      redish = it.raw;
      try { window.__dshLastPink = redish; } catch (e) {}
      try { window.__dshLastPinkSel = sel; } catch (e) {}
    }
    // 黄/金：R、G 高、B 低（收藏黄 ≈ rgb(255,193,7)）
    if (!yellowish && r > 200 && g > 150 && b < 120) {
      yellowish = it.raw;
      try { window.__dshLastYellow = yellowish; } catch (e) {}
    }
  }
  const e2eState = String(el.getAttribute('data-e2e-state') || '').trim();
  const e2eName = String(el.getAttribute('data-e2e') || '').trim();
  const low = (e2eState || '').toLowerCase();
  const negated = low.indexOf('-no-') !== -1 || low.indexOf('no-') === 0;
  const digged = !negated && /is-digged|digged|is-liked|liked/.test(low);
  const collected = !negated && /is-collected|collected|is-favor|favorited/.test(low);
  let state = 'unknown';
  if (low) {
    if (negated) state = 'inactive';
    else if (digged || collected || /digg|liked|like|collect|favor/.test(low)) state = 'active';
  }
  // ★ v1.0.20（本次③第 3 路判据）：**计数变化** —— 点赞/收藏的数字 +1 也算完成。
  //   真机结构（dump 校准）：按钮 `[data-e2e="video-player-digg"]` 的**兄弟节点**就是计数，
  //   例如 `<div class="x6d7guxH cipURsys">43.7万</div>`。
  const numOf = (txt) => {
    const s = String(txt == null ? '' : txt).replace(/[\s,，]/g, '');
    const m = /^([0-9]+(?:\.[0-9]+)?)(万|w|W|亿|k|K)?$/.exec(s);
    if (!m) return null;
    const base = parseFloat(m[1]);
    if (!isFinite(base)) return null;
    const unit = String(m[2] || '');
    if (unit === '万' || unit === 'w' || unit === 'W') return Math.round(base * 10000);
    if (unit === '亿') return Math.round(base * 100000000);
    if (unit === 'k' || unit === 'K') return Math.round(base * 1000);
    return Math.round(base);
  };
  let count = null, countText = '';
  const lookCount = (node) => {
    if (!node || countText) return;
    let txt = '';
    try { txt = String(node.textContent == null ? '' : node.textContent); } catch (e) { txt = ''; }
    const v = numOf(txt);
    if (v !== null) { count = v; countText = String(txt).trim().slice(0, 12); }
  };
  try {
    // ★ v1.0.23：**先看按钮自己的文案**（真机右侧竖排图标的下方就是计数，如 "115"/"1.8万"），
    //   再退到兄弟节点 —— 否则会读到"别的兄弟"的数字，跟页面上显示的对不上。
    lookCount(el);
    if (!countText) {
      let p = el.parentElement;
      for (let k = 0; k < 3 && p && !countText; k += 1) {
        for (const ch of Array.from(p.children || [])) {
          if (ch === el) continue;
          if (ch.contains && ch.contains(el)) continue;
          lookCount(ch);
          if (countText) break;
        }
        p = p.parentElement;
      }
    }
    if (!countText) {
      const nx = el.nextElementSibling;
      lookCount(nx);
    }
  } catch (e) {}
  const signals = [];
  if (e2eState) signals.push('data-e2e-state=' + e2eState);
  if (e2eName) signals.push('data-e2e=' + e2eName);
  if (redish) signals.push('粉红=' + redish);
  if (yellowish) signals.push('黄=' + yellowish);
  if (!redish && !yellowish && fills.length) signals.push('svg.fill=' + fills[0].raw);
  if (countText) signals.push('计数=' + countText);
  return { ok: true, state: state, color: svgFill, fill: svgFill, svgFill: svgFill,
           e2eState: e2eState, e2eName: e2eName,
           red: !!redish, pink: !!redish, yellow: !!yellowish,
           redColor: redish, pinkColor: redish, yellowColor: yellowish,
           digged: !!digged, collected: !!collected,
           count: count, countText: countText, signals: signals };
}
"""


def parse_fill_rgb(text) -> tuple | None:
    """★ v1.0.19：把一个颜色字符串（`rgb(254,44,85)` / `#FE2C55` / `rgba(...)`）解析成 (R,G,B)。

    解析不出来（空 / `none` / 颜色名 / 其它格式）→ None。**绝不抛异常**。
    """
    raw = str(text or "").strip()
    if not raw or raw.lower() == "none":
        return None
    m = re.search(r"rgba?\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)", raw, re.I)
    if m:
        try:
            return (int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except Exception:  # noqa: BLE001
            return None
    m = re.fullmatch(r"#([0-9a-fA-F]{6})", raw)
    if m:
        h = m.group(1)
        try:
            return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16))
        except Exception:  # noqa: BLE001
            return None
    return None


def is_pink_rgb(r: int, g: int, b: int) -> bool:
    """★ v1.0.19：点赞"粉红"判据 —— **R>200 且 G<150**（抖音红 ≈ 254,44,85）。

    B 不参与判定：真机上 `rgb(254,44,85)` 与 `rgb(255,80,100)` 都算粉红，
    而外层的白色 `rgba(255,255,255,0.9)`（G=255）一定不命中。
    """
    try:
        return int(r) > 200 and int(g) < 150
    except (TypeError, ValueError):
        return False


def is_yellow_rgb(r: int, g: int, b: int) -> bool:
    """★ v1.0.19：收藏"黄"判据 —— **R>200 且 G>150 且 B<120**（收藏黄 ≈ 255,193,7）。"""
    try:
        return int(r) > 200 and int(g) > 150 and int(b) < 120
    except (TypeError, ValueError):
        return False


def like_fail_streak() -> int:
    """当前账号"连续点赞/收藏失败"的次数（单测 + 打标记用）。"""
    return int(_LIKE_FAIL_STREAK.get("n") or 0)


def like_fail_texts() -> list:
    """最近一次连续失败期间抓到的页面限制文案（日志/标记原因里用）。"""
    return list(_LIKE_FAIL_STREAK.get("texts") or [])


def reset_like_fail_streak() -> None:
    """清零"连续失败"计数（**成功一次 / 换账号**时调）。"""
    _LIKE_FAIL_STREAK["n"] = 0
    _LIKE_FAIL_STREAK["texts"] = []


def note_like_fail(text: str = "") -> int:
    """记一次点赞/收藏失败 → 返回累计的连续失败次数。"""
    _LIKE_FAIL_STREAK["n"] = int(_LIKE_FAIL_STREAK.get("n") or 0) + 1
    t = str(text or "").strip()
    if t:
        texts = list(_LIKE_FAIL_STREAK.get("texts") or [])
        texts.append(t[:80])
        _LIKE_FAIL_STREAK["texts"] = texts[-4:]
    return int(_LIKE_FAIL_STREAK["n"])


def note_like_ok() -> None:
    """成功一次 → 清零（用户口径："某次点赞/收藏成功 → 自动清除该标记"）。"""
    reset_like_fail_streak()


def click_limit(cfg, kind: str) -> int:
    """★ v1.0.15（任务 B）：点赞/收藏**最多允许点几次**。

    `actions.like_max_clicks` / `actions.collect_max_clicks`，**默认 1**（只点一次）。
    读不到 / 写坏 / <1 → 一律按 **1** 处理（**宁可只点一次，也绝不误点第二次**）。
    """
    acts = getattr(cfg, "actions", cfg)
    name = "like_max_clicks" if str(kind) == "like" else "collect_max_clicks"
    try:
        raw = getattr(acts, name, None)
    except Exception:  # noqa: BLE001
        raw = None
    if raw is None:
        return int(DEFAULT_LIKE_MAX_CLICKS if str(kind) == "like" else DEFAULT_COLLECT_MAX_CLICKS)
    try:
        val = int(raw)
    except Exception:  # noqa: BLE001
        return 1
    return max(1, val)


# ============================================================
#  ★ v1.1.0-v1.5.5 的老参数区（保留）
# ============================================================
#: 点击后轮询状态翻转的间隔（秒）
TOGGLE_POLL_INTERVAL_SECONDS = 0.25
#: 点击后轮询状态翻转的上限（秒）—— 超过才算"真没生效"，才允许重试一次
TOGGLE_FLIP_TIMEOUT_SECONDS = 4.0
#: 同作品同动作两次点击之间的**最小**间隔（秒，用户要求 ≥2）
TOGGLE_MIN_CLICK_GAP = 2.0
#: 切作品后等"当前作品 id == 目标作品 id"的上限（秒）
WORK_READY_WAIT_SECONDS = 6.0
#: 作品 id 门控的轮询间隔（秒）
WORK_ID_POLL_SECONDS = 0.25

# ============================================================
#  ★ v1.0.15（任务 D④）：**状态读不出时的有界重读**
#   用户原话：「页面慢/弹层没渲染好时白掉一条」——「**状态读不出（不是"未激活"）时先做一次
#   有界等待重读**（例如 0.5~2 秒内重读 3 次），仍读不出才按失败跳过；日志区分
#   `状态读不出（已重读 N 次）` vs `状态=未激活`」。
# ============================================================
STATE_REREAD_TIMES = 3
STATE_REREAD_SLEEP = 0.5
#: 用户点名的日志（真机核对用）
STATE_REREAD_LOG = "%s：状态读不出（已重读 %d 次）→ 仍然读不到｜判据=%s"
STATE_INACTIVE_LOG = "%s：状态=未激活（inactive，这是**读到了**，不是读不出）｜点击 0 次｜判据=%s"
STATE_REREAD_OK_LOG = "%s：状态读不出 → 第 %d 次重读读到 %s"


# ============================================================
#  ★ v1.5.5（任务 20）：评论时弹出「验证码 / 安全验证」的检测
#  用户原话：「有时操作号对目标账号进行评论时会遇到收验证码的情况，希望当评论弹出验证码时，
#            在操作库的被弹出验证码的账号旁边加一个提醒，提醒这个账号需要验证码。」
#
#  分工（和 popups.py 一样：JS 只收集、Python 做判断，方便单测）：
#     · S.LIST_CAPTCHA_LAYERS_JS 只把**可见的弹层/对话框**收集回来；
#     · captcha_feature(layers) 是**纯 Python** 的判定，容错空格；
#     · detect_captcha(page) 把两者串起来，返回命中的特征（没命中返回 ""）。
#  ★ 绝不整页搜文字：页脚/正文里的"验证码"三个字不算（只扫弹层）。
# ============================================================

#: 验证码弹窗的特征文案（**顺序 = 匹配优先级**，越靠前越具体；最后一个是兜底泛词）
CAPTCHA_TEXTS: tuple[str, ...] = (
    "请输入验证码",
    "获取验证码",
    "短信验证",
    "安全验证",
    "滑块验证",
    "拖动滑块",
    "完成验证",
    "验证码",
)

#: 「手机号 + 验证码输入框」的组合特征
CAPTCHA_COMBO_FEATURE = "手机号+验证码输入框"


def _norm_captcha(text: str) -> str:
    """归一化：抹掉所有空白（容错空格/换行），大小写统一。"""
    return "".join(str(text or "").split()).lower()


def captcha_feature(layers) -> str:
    """从"弹层候选"里判断是不是验证码弹窗 → 返回命中的特征（没命中返回 ""）。

    layers 是 S.LIST_CAPTCHA_LAYERS_JS 的返回值：[{text, code_input, phone_input, get_code_btn, ...}, …]

    判定规则：
        ① 弹层文字里命中 CAPTCHA_TEXTS（按顺序取最具体的那个）→ 命中；
        ② 弹层里同时有「手机号输入框/获取验证码按钮」+「验证码输入框」→ 命中（组合特征）。
    非弹层的文字（页脚、正文、侧边栏）根本不会出现在 layers 里 → 不会误判。
    """
    if not isinstance(layers, (list, tuple)):
        return ""
    for layer in layers:
        if not isinstance(layer, dict):
            continue
        text = _norm_captcha(layer.get("text"))
        if text:
            for word in CAPTCHA_TEXTS:
                if _norm_captcha(word) in text:
                    return word
        if bool(layer.get("code_input")) and (bool(layer.get("phone_input")) or bool(layer.get("get_code_btn"))):
            return CAPTCHA_COMBO_FEATURE
    return ""


def detect_captcha(page, logger=None) -> str:
    """★ v1.5.5（任务 20）：当前页面上有没有弹出验证码 → 返回命中的特征（没有返回 ""）。

    只扫**可见的弹层/对话框区域**（弹窗容器优先），普通页面文字不算 —— 不得误判。
    任何异常都当"没检测到"处理，绝不影响评论流程。
    """
    try:
        layers = S.eval_js(page, S.LIST_CAPTCHA_LAYERS_JS, logger=logger)
    except Exception as exc:  # noqa: BLE001
        if logger is not None:
            try:
                logger.debug("检测验证码弹窗失败（当没有）：%s", exc)
            except Exception:  # noqa: BLE001
                pass
        return ""
    hit = captcha_feature(layers)
    if hit and logger is not None:
        try:
            logger.warning("检测到验证码弹层：命中特征「%s」", hit)
        except Exception:  # noqa: BLE001
            pass
    return hit


# ============================================================
#  ★ v1.5.7（任务 21）：检测到验证码 → **不关页面**，停下来等你手动过验证
#  用户原话：「对于那个弹出验证码的处理，你不应该立马关闭这个页面，你应该在验证码页面
#            停留两分钟，之后再关闭页面，要不然我无法输入验证码，请优化修改。」
#
#  旧行为（v1.5.5/1.5.6）：detect_captcha() 命中 → 控制层立刻 request_stop()
#      → 看门狗 0.3 秒内关浏览器上下文 → **页面被关掉，用户根本来不及输入验证码**。
#  新行为：命中后保持页面原样**最多 captcha_wait_seconds 秒**（默认 120），
#      每 0.5 秒看一眼验证码还在不在：
#        · 没了（用户过了验证）→ 继续原来的任务流程，**不写** need_captcha 标记；
#        · 到点还在        → 才打 need_captcha 标记 + 中止该账号（其它账号照跑）；
#        · 点「停止运行」   → 睡眠是 0.25 秒一片的，≤1 秒内抛 RunAborted 退出等待。
#  等待期间**只读页面**（只 evaluate 一次探测脚本），绝不做点击/滑动，不干扰你输入。
# ============================================================

#: 等待验证码时"每多久看一眼验证码没了没"（用户要求 0.5 秒）
CAPTCHA_POLL_SECONDS = 0.5


def _captcha_remaining_text(left: float) -> str:
    """等待中的日志/状态行文案（单测直接断言这个字符串）。

    "最多等 X 秒"取上限（保持"最多 120 秒"的承诺），"还剩 Y 秒"取下限。
    用户要求原话：`检测到验证码：请在浏览器窗口里手动输入（最多等 120 秒，还剩 XX 秒）…`
    """
    left = max(0.0, float(left))
    return (
        f"检测到验证码：请在浏览器窗口里手动输入"
        f"（最多等 {int(math.ceil(left))} 秒，还剩 {int(left)} 秒）…"
    )


def _captcha_wait_log_text(left: float, where: str = "", feature: str = "") -> str:
    """★ v1.5.7 等待开始的**日志**文案：用户要求的那句话 + "哪一步/命中特征/页面不会关"。"""
    tail = "（该账号任务已暂停，页面保持原样不会关"
    if where:
        tail += f"；位置：{where}"
    if feature:
        tail += f"；命中特征：{feature}"
    return _captcha_remaining_text(left) + tail + "）"


def _captcha_passed_text() -> str:
    return "验证码已通过 → 已自动清除「需要验证码」标记，继续该账号的任务"


def _captcha_wait_status(deadline_left: float) -> str:
    """★ v1.5.7：控制台**状态行**文案（等待期间显示倒计时，等待结束传 "" 恢复）。

    用户要求：等待期间状态行显示 `⏳ 等待验证码（还剩 XX 秒）`。
    """
    left = max(0.0, float(deadline_left))
    return f"⏳ 等待验证码（还剩 {int(math.ceil(left))} 秒）"


def _captcha_timeout_text(seconds: float) -> str:
    return f"等待 {int(seconds)} 秒仍未完成验证码 → 关闭验证码页面、中止该账号任务（保留「需要验证码」标记）"

STATUS_ICON = {
    DONE: "✅",
    SKIPPED_DONE: "⏭️",
    SKIPPED_UNKNOWN: "❔",
    FAILED: "❌",
    UNSUPPORTED: "🚧",
}


def judge_recommended_mark(info: dict) -> dict:
    """★ v1.0.20（本次②）：**「已推荐」判定的唯一口径**（Python 侧，可单测）。

    JS（`selectors.RECOMMENDED_MARK_JS`）只负责把页面上所有"含「已推荐」的小元素"
    连**位置来源**一起捞回来；**判不判成"已推荐作品"由这里决定** ——
    这样假 DOM 单测可以直接构造候选列表断言，不用真开浏览器。

    `info`: `{candidates: [...], nickRect: {...}}`，每个候选：
      `{text, where, pos, x, y, w, h}`（`where` 由 JS 按祖先容器算：desc/comment/nav/author）

    判据（缺一不可）：
      ① 文案（去空格）里含「已推荐」，且 ≤ 16 字；
      ② `where` 必须是 `author`（**正文 `desc` / 评论 / 搜索 / 导航一律不算**）；
      ③ 盒子 ≤ 240x44 且可见尺寸 > 0；
      ④ `pos` 必须是 `above`（昵称上面那一行）/ `row` / `below` / `bottom-left`（无昵称锚点的兜底）。

    返回 `{found, text, source, why}`；`found=False` 时调用方**按未推荐处理**（绝不跳过）。
    """
    out = {"found": False, "text": "", "source": "", "why": ""}
    try:
        cands = list((info or {}).get("candidates") or [])
    except Exception:  # noqa: BLE001
        cands = []
    good: list = []
    for c in cands:
        try:
            if not isinstance(c, dict):
                continue
            text = "".join(str(c.get("text") or "").split())
            text = text.replace("\u00a0", "").replace("\u3000", "")
            if "已推荐" not in text:
                continue
            if len(text) > 16:
                continue
            if str(c.get("where") or "") != "author":
                continue                      # 正文 / 评论 / 搜索 / 导航 → **明确不算**
            w = int(c.get("w") or 0)
            h = int(c.get("h") or 0)
            if w <= 0 or h <= 0 or w > 240 or h > 44:
                continue
            pos = str(c.get("pos") or "")
            if pos not in ("above", "row", "below", "bottom-left"):
                continue                      # 不在作者信息区（没有位置结论）
            good.append({"text": text, "pos": pos, "w": w, "h": h,
                         "e2e": str(c.get("e2e") or ""), "cls": str(c.get("cls") or "")})
        except Exception:  # noqa: BLE001
            continue
    if not good:
        out["why"] = ("有「已推荐」字样但不在作者信息区（正文/评论不算）"
                      if cands else "没找到「已推荐」字样")
        return out
    order = {"above": 0, "row": 1, "below": 2, "bottom-left": 3}
    good.sort(key=lambda c: order.get(c["pos"], 9))
    pick = good[0]
    out["found"] = True
    out["text"] = pick["text"][:40]
    out["source"] = f"author-{pick['pos']}"
    out["why"] = f"命中 {out['source']}：{out['text']}"
    return out


@dataclass
class ActionResult:
    action: str
    status: str
    detail: str = ""

    @property
    def ok(self) -> bool:
        return self.status in (DONE, SKIPPED_DONE)

    def line(self) -> str:
        return f"{STATUS_ICON.get(self.status, '?')} {self.action}: {self.detail}"


class VideoPage:
    def __init__(self, page, context, cfg, logger, humanizer):
        self.page = page
        self.context = context
        self.cfg = cfg
        self.log = logger
        self.humanizer = humanizer
        from .selectors import ActionResolver

        # ★ v1.0.2：勾了「推荐功能」时，点赞/收藏/评论改用"作品页**右侧竖排图标**"定位
        #   （用户要求：新的进入方式下老定位找不到按钮）。**不勾选 → 与 v1.0.1 完全一致**。
        try:
            _acts = getattr(cfg, "actions", cfg)
            _rail = bool(getattr(_acts, "recommend_click_on", lambda: False)())
        except Exception:  # noqa: BLE001
            _rail = False
        self.right_rail = _rail
        # ★ v1.0.3：「评论优先按快捷键 X 打开评论区」（用户明确说 X 是开评论区的快捷键）。
        #   与右侧竖排同一开关：**只有勾了推荐功能才启用**；不勾选 → 与旧版一个字都不改。
        self.comment_hotkey_x = _rail
        self.resolver = ActionResolver(page, logger, right_rail=_rail)
        self.target: VideoTarget | None = None
        self._nickname: str | None = None
        self._my_sec_uid: str | None = None
        self._avatar: str = ""
        self._nickname_tried = False
        self._verify_blocked = False  # 触发过短信验证后，本次运行不再尝试评论
        # ★ v1.5.5（任务 20）：命中验证码弹窗时的回调（控制层用它打 need_captcha 标记 + 提示 + 通知）
        self.on_captcha = None
        # ★ v1.5.10（任务 22）：命中当下先告诉控制层"这次是不是**滑块类**"（决定弹不弹强制提醒）
        self.on_captcha_kind = None
        # ★ v1.5.7（任务 21）：等待验证码期间的状态回调（控制层用它把状态行改成「⏳ 等待验证码（还剩 XX 秒）」）
        self.on_captcha_wait = None
        # ★ v1.5.5（任务 20）：评论真的发出去之后的回调（控制层用它自动清掉 need_captcha 标记）
        self.on_comment_posted = None
        self._captcha_reported: set = set()   # 同一次运行里同一个特征只报一次
        # ★ v1.5.4：「推荐功能」时窗口里**故意**有两个标签页（搜索结果 + 目标主页），
        #   这些页面在"收敛标签页"时不能被关掉。
        #   ★ v1.5.9：推荐功能不再新开标签页了，这个列表只作为通用"别关这些页"的保留位。
        self.keep_pages: list = []
        # ★ v1.5.6 遗留 / ★ v1.5.9 起**已废弃**：勾了「推荐功能」时改用播放页直达。
        #   v1.5.9 起 runner 不再调用 set_entry_url()，值恒为空串 → open() 走普通 goto 分支。
        self.entry_url: str = ""
        # ★ v1.5.8 遗留 / ★ v1.5.9 起**已废弃**：勾了「推荐功能」时改成"点作者主页的作品卡片"。
        #   v1.5.9 起 runner 不再调用 set_card_entry()，值恒为 False → 与不勾选时完全一样。
        self.card_entry: bool = False

    def _stop_token(self):
        """★ v1.5.0：长等待要用的停止令牌（藏在 humanizer 里）。"""
        return getattr(self.humanizer, "stop_token", None)

    #: ★ v1.5.7：和验证码有关的一组回调（换页/新建 VideoPage 时要原样带过去）
    CAPTCHA_CALLBACK_ATTRS = (
        "on_captcha",
        "on_captcha_kind",
        "on_captcha_passed",
        "on_captcha_wait",
        "on_captcha_timeout",
        "on_comment_posted",
    )

    def inherit_captcha_callbacks(self, other) -> None:
        """★ v1.5.7：把另一个 VideoPage 上的验证码回调原样带过来。

        养号监测 / 浏览 / 登录这些路径中途会**新建 VideoPage**（换标签页），
        不带过来的话验证码就不会打标记、也不会自动清除。缺回调时静默跳过。
        """
        if other is None:
            return
        for attr in self.CAPTCHA_CALLBACK_ATTRS:
            try:
                cb = getattr(other, attr, None)
            except Exception:  # noqa: BLE001
                cb = None
            if cb is not None:
                try:
                    setattr(self, attr, cb)
                except Exception:  # noqa: BLE001
                    pass

    # ==========================================================
    #  ★ v1.5.5（任务 20）：评论时弹验证码 → 打独立标记 need_captcha
    # ==========================================================
    def _captcha_is_slider(self, feature: str) -> bool:
        """★ v1.5.10（任务 22）：这次命中的是不是**滑块类**验证码？

        先看特征词（滑块验证 / 拖动滑块 / 完成验证）；不是的话再问一句页面
        （`S.SLIDER_CAPTCHA_JS`：可见的滑块容器 + 只会出现在滑块挑战里的整句提示）。
        只在"已经确认命中验证码"之后才调用 → 不会因为页面别处的文字误判。
        任何异常都当"不是滑块"处理（不影响原来的验证码流程）。
        """
        from .captcha_popup import is_slider_feature

        if is_slider_feature(feature):
            return True
        try:
            return bool(S.eval_js(self.page, S.SLIDER_CAPTCHA_JS, logger=self.log))
        except Exception as exc:  # noqa: BLE001
            try:
                self.log.debug("判断滑块验证码失败（当不是滑块）：%s", exc)
            except Exception:  # noqa: BLE001
                pass
            return False

    def _report_captcha(self, feature: str, where: str = "评论时") -> None:
        """命中验证码弹窗且**已经等待过**（没等到人过验证）：写醒目日志 + 告诉控制层。

        ★ v1.5.7 起这个方法只在"等满 captcha_wait_seconds 还没过验证"或
          "captcha_wait_seconds=0（不等待）"时才被调用 —— 用户手动过了验证的路径
          **不会**走到这里，所以也**不会**写 need_captcha 标记。
        ★ v1.5.10：回调 on_captcha 之前会先回调 on_captcha_kind(是不是滑块)。
        """
        feat = str(feature or "").strip() or "验证码"
        self._verify_blocked = True          # 本次运行后面的评论也不再尝试（避免反复触发风控）
        if feat in self._captcha_reported:
            return
        self._captcha_reported.add(feat)
        try:
            self.log.error("=" * 62)
            self.log.error("%s弹出验证码（命中特征：「%s」）→ 这个操作号需要人工处理后再用", where, feat)
            self.log.error("（本次已跳过它剩下的评论；其它账号不受影响；处理完点控制台的「⚠ 清除验证码提醒」）")
            self.log.error("=" * 62)
        except Exception:  # noqa: BLE001
            pass
        # ★ v1.5.10：先说清"是不是滑块类"（控制层据此只给滑块弹强制提醒）
        kind_cb = getattr(self, "on_captcha_kind", None)
        if kind_cb is not None:
            try:
                kind_cb(self._captcha_is_slider(feat))
            except Exception as exc:  # noqa: BLE001
                try:
                    self.log.debug("滑块判定回调出错（忽略）：%s", exc)
                except Exception:  # noqa: BLE001
                    pass
        cb = getattr(self, "on_captcha", None)
        if cb is not None:
            try:
                cb(feat)
            except Exception as exc:  # noqa: BLE001
                try:
                    self.log.debug("验证码回调出错（忽略）：%s", exc)
                except Exception:  # noqa: BLE001
                    pass

    def handle_captcha(self, feature: str, where: str) -> tuple[bool, str]:
        """★ v1.5.7：命中验证码 → 立刻打标记 + **停在这一页等你手动过验证**。

        返回 (验证码是否已通过, 给用户看的一句话)。

        时序（用户补充的准确行为，优先级最高）：
            1) **一出现就立刻**通过 `_report_captcha`/`on_captcha` 给该账号打上
               「⚠ 需要验证码」标记（控制层还负责控制台提示条 + 智能体通知），
               日志：`检测到验证码：请在浏览器窗口里手动输入（最多等 120 秒，还剩 XX 秒）…`；
            2) 页面**不关**，停在那一页等（等待期间只读一次探测脚本，不做点击/滑动）；
            3) 两分钟内验证码通过 → `on_captcha_passed()` 让控制层**自动清除标记**
               （日志：`验证码已通过 → 已自动清除「需要验证码」标记，继续该账号的任务`）
               → 返回 True，调用方**继续把当前任务/后续作品做完**；
            4) 满 2 分钟仍未通过 → 返回 False，调用方 `_report_captcha(...)` 后
               **关闭这个验证码页面** + 中止该账号（标记保留，其它账号继续）。
        """
        feat = str(feature or "").strip() or "验证码"
        # ★ 第 1 步：**立刻**打标记（不等超时）
        self._report_captcha(feat, where)
        passed, waited = self.wait_for_captcha(feat, where)
        if passed:
            # ★ 第 3 步：自动清除标记 + 继续原来的任务
            cb = getattr(self, "on_captcha_passed", None)
            if cb is not None:
                try:
                    cb(waited)
                except Exception as exc:  # noqa: BLE001
                    try:
                        self.log.debug("清除「需要验证码」标记的回调出错（忽略）：%s", exc)
                    except Exception:  # noqa: BLE001
                        pass
            return True, f"检测到验证码，等了你 {waited:.0f} 秒后已完成验证 → 已清除标记，继续执行"
        if self.captcha_wait_seconds() <= 0:
            # ★ 配置 0 秒 = 不等待：等同旧行为（立刻关页面 + 中止该账号）
            self.close_captcha_page()
            return False, f"检测到验证码（命中特征：{feat}）→ 按配置不等待：已关闭验证码页面并中止该账号任务"
        # ★ 第 4 步：等满 2 分钟还没过验证 → 这时才关掉这个验证码页面（标记保留）
        self.close_captcha_page()
        return False, f"等了 {waited:.0f} 秒你还没完成验证 → 已关闭验证码页面、中止该账号任务并保留标记"

    def _notify_comment_posted(self) -> None:
        """评论真的发出去了 → 告诉控制层"这个号现在能评论，清掉验证码提醒"。"""
        cb = getattr(self, "on_comment_posted", None)
        if cb is None:
            return
        try:
            cb()
        except Exception as exc:  # noqa: BLE001
            try:
                self.log.debug("评论成功回调出错（忽略）：%s", exc)
            except Exception:  # noqa: BLE001
                pass

    def check_captcha(self) -> str:
        """查一下当前页面有没有验证码弹窗（命中返回特征，没有返回 ""）。"""
        return detect_captcha(self.page, self.log)

    # ==========================================================
    #  ★ v1.5.7（任务 21）：不是"关掉页面"，而是"停在验证码页面等你两分钟"
    # ==========================================================
    def captcha_wait_seconds(self) -> float:
        """配置里"等你过验证"的秒数（默认 120；0 = 不等待，回到旧行为）。"""
        try:
            val = float(getattr(self.cfg.actions, "captcha_wait_seconds", 120) or 0)
        except Exception:  # noqa: BLE001
            val = 120.0
        return max(0.0, val)

    def captcha_keep_page(self) -> bool:
        """★ v1.5.7：等待期间是否保持页面原样（默认 True = 不动页面）。"""
        try:
            return bool(getattr(self.cfg.actions, "captcha_keep_page", True))
        except Exception:  # noqa: BLE001
            return True

    def _notify_captcha_wait(self, note: str) -> None:
        """把"正在等验证码"的状态告诉控制层（控制台状态行/智能体看到倒计时）。"""
        cb = getattr(self, "on_captcha_wait", None)
        if cb is None:
            return
        try:
            cb(note)
        except Exception as exc:  # noqa: BLE001
            try:
                self.log.debug("验证码等待状态回调出错（忽略）：%s", exc)
            except Exception:  # noqa: BLE001
                pass

    def _captcha_still_here(self) -> bool:
        """只看一眼验证码还在不在（**不做任何点击/滑动**）。

        页面被关掉 / evaluate 出错 → 当"已经不在了"（别卡死，让流程自己收尾）。
        """
        try:
            layers = S.eval_js(self.page, S.LIST_CAPTCHA_LAYERS_JS, logger=self.log)
        except Exception as exc:  # noqa: BLE001
            try:
                self.log.debug("验证码轮询失败（当已消失处理）：%s", exc)
            except Exception:  # noqa: BLE001
                pass
            return False
        try:
            return bool(captcha_feature(layers))
        except Exception:  # noqa: BLE001
            return False

    def _captcha_session(self):
        """★ v1.0.7：找回"这一页属于哪个浏览器会话"（验证码要恢复窗口 / 标记标签用）。"""
        try:
            from .focus import session_of_page

            return session_of_page(self.page, getattr(self, "context", None))
        except Exception:  # noqa: BLE001
            return None

    def mark_captcha_tab(self) -> None:
        """★ v1.0.7：把这个标签页标成"验证码所在页" —— 任何关标签的动作都要绕开它。"""
        try:
            from . import tabswitch

            tabswitch.mark_captcha_page(self._captcha_session(), self.page, self.log)
        except Exception as exc:  # noqa: BLE001
            try:
                self.log.debug("标记验证码标签失败（忽略）：%s", exc)
            except Exception:  # noqa: BLE001
                pass

    def clear_captcha_tab(self) -> None:
        """★ v1.0.7：验证码过了 / 超时关掉页面之后，清掉"验证码所在页"的标记。"""
        try:
            from . import tabswitch

            tabswitch.clear_captcha_page(self._captcha_session(), self.log)
        except Exception:  # noqa: BLE001
            pass

    def wait_for_captcha(self, feature: str, where: str = "") -> tuple[bool, float]:
        """★ v1.5.7：检测到验证码 → **页面不动、浏览器不关**，等你手动完成验证。

        返回 (验证码是否已通过, 实际等了多久秒)。

        行为（用户原话：要在验证码页面停留两分钟，要不然我无法输入验证码）：
            · wait<=0（captcha_wait_seconds=0）→ 立刻返回 (False, 0.0)，**保持旧行为**
              （调用方马上打 need_captcha 标记 + 关页面 + 中止该账号，一秒都不等）；
            · 等待期间**每 0.5 秒**看一眼验证码没了没，**不做任何点击/滑动的自动化动作**；
            · 用户过了验证 → 打「验证码已通过 → 已自动清除「需要验证码」标记，继续该账号的任务」
              → 返回 (True, ...)，调用方据此**清掉标记**并继续原来的任务；
            · 到点还没过 → 打「等待 N 秒仍未完成验证码 → 关闭该验证码页面、中止该账号任务
              （保留「需要验证码」标记）」→ 返回 (False, N)；
            · 点「停止运行」→ 睡眠是 0.25 秒一片，≤1 秒内抛 RunAborted 退出等待
              （浏览器照样由看门狗关掉，不会留下卡死的窗口）。
        """
        feat = str(feature or "").strip() or "验证码"
        place = f"（{where}）" if where else ""
        total = self.captcha_wait_seconds()

        if total <= 0:
            try:
                self.log.warning(
                    "检测到验证码%s：按配置 captcha_wait_seconds=0 不等待 → 关闭验证码页面、立刻中止该账号任务"
                    "（想让它停下来等你输入，把 config.yaml 的 actions.captcha_wait_seconds 设成 120）",
                    place,
                )
            except Exception:  # noqa: BLE001
                pass
            return False, 0.0

        # ★ 关键：**不关页面、不停浏览器**，只把窗口拉到最前提醒你来输验证码
        try:
            self._verify_blocked = True      # 本次运行不再反复触发评论（和旧版一致）
        except Exception:  # noqa: BLE001
            pass
        # ★ v1.0.7：先登记"验证码就在这一页" → 切换目标/清理标签时**绝不会关掉它**
        self.mark_captcha_tab()
        force_attention(self.page, self.log)
        try:
            self.log.warning("=" * 62)
            self.log.warning(_captcha_wait_log_text(total, where=where, feature=feat))
            self.log.warning(
                "⏸ 这个账号的任务已暂停，浏览器窗口和页面**保持原样不会关**；"
                "已给该账号打上「需要验证码」标记（你过了验证会自动清除它）"
            )
            self.log.warning(
                "等待期间程序不做任何点击/滑动，你放心输入验证码；"
                "✅ 完成后自动继续，⏹ 随时可以点「停止运行」中断等待"
            )
            self.log.warning("=" * 62)
        except Exception:  # noqa: BLE001
            pass
        self._notify_captcha_wait(_captcha_wait_status(total))

        from .interrupt import sleep_interruptible

        stop_token = self._stop_token()
        deadline = time.time() + total
        last_log = 0.0
        while True:
            if stop_token is not None:
                stop_token.check()      # ★ 点「停止运行」→ 立刻抛 RunAborted（≤0.25 秒）
            left = deadline - time.time()
            if left <= 0:
                break
            if not self._captcha_still_here():
                waited = total - max(0.0, left)
                try:
                    self.log.info("=" * 62)
                    self.log.info(_captcha_passed_text())
                    self.log.info(
                        "（你手动过了验证码，等了 %.1f 秒；已自动清除「需要验证码」标记，"
                        "继续这个账号原来的任务流程）",
                        waited,
                    )
                    self.log.info("=" * 62)
                except Exception:  # noqa: BLE001
                    pass
                self._notify_captcha_wait("")
                self.clear_captcha_tab()        # ★ v1.0.7：验证码过了 → 清掉"这页是验证码页"的标记
                self._minimize_after_captcha("验证码已通过")
                return True, waited
            now = time.time()
            if now - last_log >= 10.0:   # 每 10 秒刷一行倒计时，不刷屏
                last_log = now
                try:
                    self.log.warning(_captcha_remaining_text(deadline - now))
                except Exception:  # noqa: BLE001
                    pass
            self._notify_captcha_wait(_captcha_wait_status(deadline - now))
            # 0.25 秒一片 → 点「停止运行」≤1 秒就能中断（用户要求）
            sleep_interruptible(min(CAPTCHA_POLL_SECONDS, max(0.0, deadline - time.time())), stop_token)

        # 到点还没过验证：★ v1.5.7 这时才**关掉这个验证码页面**（标记保留）
        try:
            self.log.error("=" * 62)
            self.log.error(_captcha_timeout_text(total))
            self.log.error(
                "（已经等了你 %.0f 秒；人工过完验证后点「⚠ 清除验证码提醒」，这个号就能继续用）",
                total,
            )
            self.log.error("=" * 62)
        except Exception:  # noqa: BLE001
            pass
        self._notify_captcha_wait("")
        self._minimize_after_captcha("验证码等待超时")
        return False, total

    def _minimize_after_captcha(self, why: str = "") -> bool:
        """★ v1.0.12：验证码处理完（过了 / 超时）→ **自动重新最小化**。

        用户口径：「选这个模式……除了有验证码，否则不再弹窗」——
        验证码是唯一允许弹出来的时刻，处理完必须**马上回到后台最小化**，
        否则窗口会一直留在前台（用户截图里"跳出来之后就不再收回去"就是这个问题）。
        """
        try:
            from . import focus as _focus

            sess = self._captcha_session()
            if sess is None:
                return False
            # ★ v1.0.13：验证码处理完不只是"最小化"，还要**把窗口挪回屏幕外** ——
            #   否则下一次新开标签时它又画在屏幕里（真机采样抓到过 normal+on-screen）。
            # ★ v1.0.15（任务 A）：这几次操作是**我们自己**要"回到后台"，
            #   中间不要把"窗口还是 normal"当成用户手动激活（focus.suppress_detect）。
            try:
                _focus.suppress_detect(True)
            except Exception:  # noqa: BLE001
                pass
            try:
                try:
                    _focus.enforce_offscreen(sess, getattr(self, "cfg", None), self.log,
                                             reason=f"{why}：验证码后回到后台")
                except Exception:  # noqa: BLE001
                    pass
                ok = _focus.enforce_minimized(sess, getattr(self, "cfg", None), self.log,
                                              reason=f"{why}：自动重新最小化")
            finally:
                try:
                    _focus.suppress_detect(False)
                except Exception:  # noqa: BLE001
                    pass
            if ok:
                try:
                    self.log.info("验证码已处理完 → **窗口已自动重新最小化**（回到后台继续跑，"
                                  "除验证码外不再弹窗）")
                except Exception:  # noqa: BLE001
                    pass
            return bool(ok)
        except Exception as exc:  # noqa: BLE001
            try:
                self.log.debug("验证码后自动重新最小化失败（忽略）：%s", exc)
            except Exception:  # noqa: BLE001
                pass
            return False

    def close_captcha_page(self) -> bool:
        """★ v1.5.7：等满超时后**关掉这个验证码页面**（用户要求：之后才关页面）。

        只关"当前这个被验证码挡住的标签页"；窗口里还有别的抖音页时只关这一页，
        关不掉就退一步关整个上下文（浏览器会话随后由停止逻辑收尾）。
        关不掉也**不影响**后续：该账号的任务照旧中止，其它账号继续跑。
        """
        page = self.page
        if page is None:
            return False
        try:
            if page.is_closed():
                return False
        except Exception:  # noqa: BLE001
            pass
        try:
            page.close()
            try:
                self.log.warning("已关闭那个验证码页面（等满 %.0f 秒仍未完成验证）", self.captcha_wait_seconds())
            except Exception:  # noqa: BLE001
                pass
            self.clear_captcha_tab()      # ★ v1.0.7：页面已经关了 → 清掉验证码标签标记
            return True
        except Exception as exc:  # noqa: BLE001
            try:
                self.log.debug("关闭验证码页面失败（不影响中止该账号）：%s", exc)
            except Exception:  # noqa: BLE001
                pass
        try:
            ctx = getattr(self, "context", None)
            if ctx is not None:
                ctx.close()
                return True
        except Exception as exc2:  # noqa: BLE001
            try:
                self.log.debug("关闭浏览器上下文也失败（交给停止逻辑收尾）：%s", exc2)
            except Exception:  # noqa: BLE001
                pass
        return False

    # ==========================================================
    #  打开作品
    # ==========================================================
    # ==========================================================
    #  ★ v1.5.6 遗留 / ★ v1.5.9 起已废弃：播放页直达入口（不再被调用）
    # ==========================================================
    def set_entry_url(self, url: str) -> None:
        """★ v1.5.6 遗留 / ★ v1.5.9 起**不再被 runner 调用**（方法保留给老脚本）。

        v1.5.9 用户要求"不要分两种模式" → 勾不勾「推荐功能」都按 target.url 打开，
        runner 再也不会调这个方法，值恒为空串 → open() 走普通 goto 分支。

        （下面保留的是当初 v1.5.6 的背景说明：在**作者主页点作品卡片** → 只是弹层，
        URL 变成 …?modal_id=<id>，那个页面上**连「听抖音」都没有**；直接开
        `https://www.douyin.com/video/<aweme_id>` 才得到独立播放页。）
        """
        self.entry_url = (url or "").strip()

    def open(self, target: VideoTarget) -> bool:
        """打开/绑定要处理的作品。
        新版关注流是「全屏播放器」：作品已经在当前页面播放着（in_place=True），
        这时不需要也不能再跳转，直接在当前页面上操作即可；
        只有从链接/个人主页来的作品（in_place=False）才需要 goto。
        """
        self._tidy_pages()   # 打开作品前先收敛标签页：一个窗口只留一个页面
        self.target = target
        if getattr(target, "in_place", False):
            self.log.info("作品正在当前页面播放，直接就地操作：%s", target.describe())
        elif bool(getattr(self, "card_entry", False)) and (target.url or "").strip():
            # ★ v1.5.8：作品页是**在作者主页点作品卡片**进去的（用户要求的方向），
            #   卡片点击已经把我们带到作品页了 → 这里不再 goto，只等一下渲染。
            #   （点不到卡片时 runner 会把 card_entry 设回 False，于是走下面的 goto 兜底）
            self.log.info("已在作品页（由作者主页的作品卡片点进来的），不再跳转：%s", target.describe())
            self.humanizer.sleep(1.5, 2.5)
        else:
            entry = (getattr(self, "entry_url", "") or "").strip()
            if entry and entry != (target.url or ""):
                # ★ v1.5.6：推荐功能走"播放页直达"（独立播放页，才有「听抖音」+ 那个 ⋯）
                self.log.info("按「推荐功能」的入口打开作品播放页：%s", entry)
                self.page.goto(entry, wait_until="domcontentloaded")
                self.humanizer.sleep(2.5, 4.0)
                try:
                    landed = self.page.url or ""
                except Exception:  # noqa: BLE001
                    landed = ""
                if landed and landed != entry:
                    self.log.info("播放页跳转后的实际地址：%s（抖音 /video/ 会自动改写成 /note/ 之类的详情页）",
                                  landed[:110])
                self.humanizer.sleep(0.8, 1.6)      # 等它自己跳转/渲染完
            else:
                self.log.info("打开作品页：%s", target.url)
                self.page.goto(target.url, wait_until="domcontentloaded")
                self.humanizer.sleep(2.5, 4.0)
        ok = self.attach()
        # ★ v1.5.3：打开作品之后、开始播放/动作之前 —— 默认静音 + 尽力切「标清」
        self.ensure_comfort()
        return ok

    def ensure_comfort(self) -> None:
        """★ v1.5.3：确保"静音 + 标清"（每次动作前再确保一次，很便宜）。

        配置：actions.mute_by_default（默认 true）/ actions.quality_sd（默认 true）。
        **失败绝不影响任务**（内部已经全部吃掉异常）。
        """
        try:
            acts = getattr(self.cfg, "actions", self.cfg)
            if bool(getattr(acts, "quality_sd", True)):
                set_quality_sd(self.page, self.log)
            if bool(getattr(acts, "mute_by_default", True)):
                mute_video(self.page, self.log)
        except Exception as exc:  # noqa: BLE001
            try:
                self.log.debug("静音/切清晰度出错（忽略）：%s", exc)
            except Exception:  # noqa: BLE001
                pass

    def attach(self, target: VideoTarget | None = None) -> bool:
        """等动作栏就绪（找到点赞按钮就算就绪）。"""
        if target is not None:
            self.target = target
        for _ in range(10):
            res = self.resolver.resolve("like")
            if res is not None:
                self.log.debug("动作栏已就绪：%s", res)
                return True
            self.humanizer.sleep(1.0, 1.6)
        self.log.warning("动作栏好像没加载出来（后面可能报「找不到按钮」）")
        return False

    # ==========================================================
    #  状态检测
    # ==========================================================
    def state_of(self, kind: str) -> str:
        res = self.resolver.resolve(kind)
        return res.state if res else "missing"

    def detect_all(self) -> dict[str, str]:
        out = {}
        for kind in ("like", "collect", "comment"):
            res = self.resolver.resolve(kind)
            out[kind] = res.state if res else "missing"
        return out

    # ==========================================================
    #  点赞 / 收藏（开关型动作）
    # ==========================================================
    def do_like(self) -> ActionResult:
        return self._do_toggle("like", "点赞")

    def do_collect(self) -> ActionResult:
        return self._do_toggle("collect", "收藏", confirm_panel=True)

    # ==========================================================
    #  ★ v1.0.13：点赞 / 收藏"绝不重复点导致取消"的四个前置检查
    # ==========================================================
    def make_time(self):
        """时间源（`time.time` / `time.sleep`）。单测替换它就能把轮询跑成"假时钟"。"""
        return time

    def current_work_id(self) -> str:
        """★ v1.0.13：**现在页面上是哪个作品**（读不到返回空串，绝不抛异常）。"""
        try:
            return str(self.current_aweme_id() or "").strip()
        except RunAborted:
            raise
        except Exception as exc:  # noqa: BLE001
            try:
                self.log.debug("读当前作品 id 失败（忽略）：%s", exc)
            except Exception:  # noqa: BLE001
                pass
            return ""

    def target_work_id(self) -> str:
        """★ v1.0.13：本次要处理的作品 id（`VideoTarget.aweme_id`）。"""
        try:
            return str(getattr(getattr(self, "target", None), "aweme_id", "") or "").strip()
        except Exception:  # noqa: BLE001
            return ""

    def work_ready(self, *, wait: float = 0.0) -> dict:
        """★ v1.0.13：**点状态之前先确认"当前作品 id == 目标作品 id"**。

        为什么必须有它（用户报的"第二个作品点赞/收藏成功之后又被取消"）：
        `resolve()` 读的是**页面上的**按钮状态。切到第 i+1 个作品时，如果页面还停在
        第 i 个作品（弹层没换、或目标主页列表还没点开新卡片），读到的就是**上一个作品的
        active** —— v1.0.12 遇到这种值**既不点也不跳过**（或反过来误判"没生效"再点一次），
        于是把已生效的动作取消。所以这里加一道硬闸门：**不一致就不做判断、只等待/刷新**。

        返回 dict：{ready, current, target, waited, why}
          · 目标 id 读不到（关注流/就地播放这种没有 id 的场景）→ 直接 ready（老行为不变）；
          · 当前 id 读不到 → 记日志但**不阻断**（宁可照旧，也不能因为读不到 id 把任务卡死）；
          · 有 wait > 0 时最多等 wait 秒，每 0.25 秒重读一次。
        """
        want = self.target_work_id()
        out = {"ready": True, "current": "", "target": want, "waited": 0.0, "why": ""}
        if not want:
            out["why"] = "目标作品 id 读不到（就地播放/关注流）→ 不做 id 门控"
            return out
        clock = self.make_time()
        deadline = 0.0
        try:
            deadline = float(clock.time()) + max(0.0, float(wait))
        except Exception:  # noqa: BLE001
            deadline = 0.0
        while True:
            cur = self.current_work_id()
            out["current"] = cur
            if cur and cur == want:
                out["ready"] = True
                out["why"] = f"当前作品 id == 目标作品 id（{want}）"
                return out
            if not cur:
                out["why"] = f"读不到当前作品 id（目标 {want}）→ 不阻断"
                return out
            try:
                now = float(clock.time())
            except Exception:  # noqa: BLE001
                now = deadline
            if now >= deadline:
                out["ready"] = False
                out["why"] = f"当前作品 id={cur} ≠ 目标作品 id={want}（等待超时）"
                return out
            try:
                clock.sleep(WORK_ID_POLL_SECONDS)
                out["waited"] = float(out["waited"]) + WORK_ID_POLL_SECONDS
            except RunAborted:
                raise
            except Exception:  # noqa: BLE001
                out["ready"] = False
                out["why"] = f"当前作品 id={cur} ≠ 目标作品 id={want}（等待时钟不可用）"
                return out
        out["ready"] = False
        out["why"] = f"当前作品 id={out.get('current')} ≠ 目标作品 id={want}"
        return out

    def _reopen_target_work(self) -> bool:
        """★ v1.0.13：id 门控最多等不到时 → **只回目标作品这一页**（绝不去点当前作品的状态）。

        - 有目标链接 → `goto`（弹层/滑走都能回到这一条）；
        - 目标链接是主页/空 → `reload()` 让页面重新渲染，绝不在此基础上判断状态。
        任何失败只记日志、返回 False。
        """
        tgt = getattr(self, "target", None)
        url = str(getattr(tgt, "url", "") or "").strip()
        want = self.target_work_id()
        try:
            if url:
                self.log.warning("当前页面不是目标作品 %s（读到的作品 id 对不上）→ 重新打开目标作品页：%s",
                                 want or "?", url[:110])
                self.page.goto(url, wait_until="domcontentloaded")
            else:
                self.log.warning("当前页面不是目标作品 %s（读到的作品 id 对不上）且没有作品链接 → 刷新页面重试", want or "?")
                self.page.reload(wait_until="domcontentloaded")
            try:
                self.humanizer.sleep(2.0, 3.0)
            except RunAborted:
                raise
            except Exception:  # noqa: BLE001
                pass
            try:
                self.attach()
            except Exception:  # noqa: BLE001
                pass
            return True
        except RunAborted:
            raise
        except Exception as exc:  # noqa: BLE001
            try:
                self.log.debug("重新打开目标作品失败（忽略）：%s", exc)
            except Exception:  # noqa: BLE001
                pass
            return False

    def _touch_page_op(self, why: str = "") -> int:
        """★ v1.0.15（任务 B）：记一次"**页面操作**"（按 P / 重新打开作品 / 点击 …）。

        为什么要它（父代理给的技术判断）：按 P（推荐）会让抖音**重渲染右侧操作栏/弹层** ——
        在按 P **之前**解析好的元素句柄/坐标在重渲染后**失效或错位** →
        第一次点击"点了个寂寞"，接着校验读不到红心 →（旧逻辑）点第二次 → 把已生效的点赞**取消**。
        所以：**每次点击之前，紧贴着点击那一刻重新解析元素**，并且用"页面操作代号"做断言：
        解析时记下代号，点击前再比一次 —— 中间**不能有任何别的页面操作**（否则重新解析）。

        返回本次操作后的代号。
        """
        try:
            self._page_ops = int(getattr(self, "_page_ops", 0) or 0) + 1
            self._page_op_why = str(why or "")
        except Exception:  # noqa: BLE001
            pass
        return int(getattr(self, "_page_ops", 0) or 0)

    def _resolve_fresh(self, kind: str):
        """★ v1.0.13：**每个作品都重新解析元素**（禁止跨作品复用上一次的 ResolvedAction）。

        断言的是"解析一定发生在**当前作品页就绪之后**"：调用点都在 `_do_toggle()` 里、
        且都排在 `work_ready()` 门控**之后**。这里再记一行 debug，真机日志可以核对
        "第 i 个作品的第几次解析"。

        ★ v1.0.15（任务 B）：解析完把"页面操作代号"快照下来（`_resolved_at_op`）——
        点击前会复核这个代号没变（= 解析与点击之间**没有别的页面操作**），
        并且解析序号一定**大于**按 P 时的页面操作代号（= 绝不复用按 P 之前的句柄/坐标）。
        """
        res = self.resolver.resolve(kind)
        try:
            self._resolve_seq = int(getattr(self, "_resolve_seq", 0) or 0) + 1
            self._resolved_at_op = int(getattr(self, "_page_ops", 0) or 0)
            self.log.debug("第 %d 次解析「%s」按钮（每次都新解析，绝不复用上一个作品的结果；"
                           "页面操作代号=%d）｜作品 %s",
                           self._resolve_seq, kind, self._resolved_at_op, self.target_work_id() or "?")
        except Exception:  # noqa: BLE001
            pass
        return res

    def _retry_unknown_state(self, kind: str, name: str) -> str:
        """★ v1.0.15（任务 D④）：状态**读不出来**时先做一次**有界等待重读**。

        用户原话：「页面慢/弹层没渲染好时白掉一条」→ 要求「**状态读不出（不是"未激活"）
        时先做一次有界等待重读**（例如 0.5~2 秒内重读 3 次），仍读不出才按失败跳过；
        日志区分 `状态读不出（已重读 N 次）` vs `状态=未激活`」。

        返回重读后的状态（`active` / `inactive` / `unknown`）。
        **只读，绝不点击**（重读期间也不改页面）。
        """
        last = "unknown"
        raw = ""
        for i in range(1, int(STATE_REREAD_TIMES) + 1):
            try:
                self.humanizer.sleep(float(STATE_REREAD_SLEEP), float(STATE_REREAD_SLEEP))
            except RunAborted:
                raise
            except Exception:  # noqa: BLE001
                try:
                    time.sleep(float(STATE_REREAD_SLEEP))
                except Exception:  # noqa: BLE001
                    pass
            try:
                res = self._resolve_fresh(kind)
            except Exception as exc:  # noqa: BLE001
                self.log.debug("%s：重读状态出错（继续重读）：%s", name, exc)
                continue
            last = str(getattr(res, "state", "unknown") or "unknown")
            raw = res.why() if res is not None else ""
            if last in ("active", "inactive"):
                try:
                    self.log.info(STATE_REREAD_OK_LOG, name, i, last)
                except Exception:  # noqa: BLE001
                    pass
                return last
        try:
            if last == "inactive":
                self.log.info(STATE_INACTIVE_LOG, name, raw or "-")
            else:
                self.log.warning(STATE_REREAD_LOG, name, int(STATE_REREAD_TIMES), raw or "-")
        except Exception:  # noqa: BLE001
            pass
        return last

    def _refreshed_for_click(self, kind: str, name: str, res):
        """★ v1.0.15（任务 B）：**紧贴着点击那一刻**重新解析元素（绝不复用旧句柄/坐标）。

        三条断言（真机日志里能逐条核对）：
          ① 解析序号一定**大于**按 P 那一刻的页面操作代号 → **绝不复用按 P 之前解析的句柄**；
          ② 解析时的"页面操作代号" == 现在这一刻的代号 → 解析与点击之间**没有别的页面操作**；
          ③ 每一步都记 debug（`已在按 P 之后重新解析元素`）。
        返回新的 `ResolvedAction`（解析失败返回 None）。
        """
        p_ops = int(getattr(self, "_recommend_pressed_at", 0) or 0)
        cur_ops = int(getattr(self, "_page_ops", 0) or 0)
        resolved_at = int(getattr(self, "_resolved_at_op", -1) or 0)
        if p_ops and resolved_at < p_ops:
            try:
                self.log.warning(STALE_HANDLE_TEXT, name, resolved_at, p_ops)
            except Exception:  # noqa: BLE001
                pass
        # ① 紧贴点击重新解析（**这一步之后到点击之间不会再做任何页面操作**）
        fresh = self._resolve_fresh(kind)
        ops_now = int(getattr(self, "_page_ops", 0) or 0)
        if ops_now != cur_ops:
            # 解析时页面操作代号又变了 → 再解析一次（说明中间确实有别的操作）
            try:
                self.log.debug("%s：解析与点击之间检测到页面操作（%d→%d）→ 再解析一次",
                               name, cur_ops, ops_now)
            except Exception:  # noqa: BLE001
                pass
            fresh = self._resolve_fresh(kind)
            ops_now = int(getattr(self, "_page_ops", 0) or 0)
        try:
            self.log.info(RERESOLVED_AFTER_P_TEXT, name,
                          int(getattr(self, "_resolve_seq", 0) or 0), ops_now, p_ops or ops_now)
        except Exception:  # noqa: BLE001
            pass
        return fresh

    def _verify_one_shot(self, kind: str, name: str, res, work_id: str, click_count: int,
                         base_count=None) -> ActionResult:
        """★ v1.0.20（本次）③：**最多点两次**，每次点完都等 5 秒验证；快捷键只做兜底。

        用户口径（逐字确认）：
          「第二个作品还是点赞收藏失败，**你可以点两次试一试了**。判断点赞收藏是否完成就看
            图片中那样的完成状态：**心是粉红色、收藏星是黄色**。」

        流程（每个作品、每个动作各走一遍，**绝不出现第 3 次点击**）：
          ① 点第 1 次（在 `_do_toggle` 里已经点完）→ 等 `toggle_confirm_seconds`（默认 5 秒）验证；
          ② 没完成 → **再点第 2 次**（点击前紧贴重新解析、间隔 ≥2 秒、先确认"当前不是已完成"）
             → 再等 5 秒验证；
          ③ 两次都没完成 → **才**用快捷键（Z / C）兜底：按之前、按之后都验证"当前不是已完成"，
             每次按下前后都判一次状态（防取消）；
          ④ 仍失败 → 记失败并继续（**绝不点第 3 次**）。

        完成判据（四路，任一命中即算完成，日志把四路的值都打出来）：
          ① `data-e2e-state` = `…is-digged` / `…is-collected`；
          ② svg 的 computed `color`/`fill` 与 `path/use` 的 `fill`（粉红 / 黄，按阈值）；
          ③ **计数 +1**（点击前读到的计数 `base_count` vs 现在读到的计数）；
          ④ 颜色阈值：粉红 R>200 且 G<150；黄 R>200 且 G>150 且 B<120。
        """
        # ---------- 第 1 次点击后的 5 秒验证 ----------
        confirm = self.confirm_toggle(kind, name, res, base_count=base_count)
        marks = confirm.get("marks") or {}
        self.log_judge(kind, marks, base_count)
        limit_texts = self.detect_like_limit_text()
        if limit_texts:
            note_like_fail(f"{name}：页面提示「{limit_texts[0]}」")
        if confirm.get("ok"):
            return self._toggle_success(kind, name, work_id, click_count, marks, confirm,
                                        note="第 1 次点击")
        # ---------- 第 2 次点击（★ v1.0.20 新增：用户要求"点两次试一试"） ----------
        clicks: list = list(getattr(self, "_click_stamps", []) or [])
        self._click_stamps = clicks
        clicked2 = False
        if int(click_count) < 2:
            recheck = self.read_toggle_marks(kind, res)
            self.log_judge(kind, recheck, base_count)
            if self.color_changed(kind, recheck, base_count):
                # 刚好在这时候完成了 → **绝不点第 2 次**（点了就是把已生效的取消）
                color = str(recheck.get("fill") or recheck.get("color") or "（读到空颜色）")
                try:
                    self.log.info(HOTKEY_SKIP_DONE_LOG, name, color)
                except Exception:  # noqa: BLE001
                    pass
                return self._toggle_success(kind, name, work_id, click_count, recheck, confirm,
                                            note="确认期间虽没读到、复查时已生效（未再点击）")
            try:
                self.log.warning(
                    "%s：第 1 次点击后 %.1f 秒内没确认成功（%s）→ **再点第 2 次**"
                    "（最多两次，绝不第 3 次）",
                    name, float(confirm.get("waited") or 0.0), confirm.get("why") or "")
            except Exception:  # noqa: BLE001
                pass
            res2 = None
            try:
                res2 = self._refreshed_for_click(kind, name, res)
            except Exception as exc:  # noqa: BLE001
                self.log.debug("%s：第 2 次点击前重新解析失败（跳过第 2 次）：%s", name, exc)
                res2 = None
            if res2 is not None and str(getattr(res2, "state", "") or "") == "active":
                # ★ v1.0.23：只认**强判据**（隐藏元素的 active 不算）→ 不成立就照常点第 2 次
                re_marks = self.read_toggle_marks(kind, res2)
                if self.strong_hit(kind, re_marks, base_count):
                    return self._toggle_success(kind, name, work_id, click_count,
                                                re_marks, confirm,
                                                note="第 2 次点击前重新解析=已激活（未再点击）")
                try:
                    self.log.warning("%s：重新解析读到 active，但颜色与计数都没变 → 判不可信 → "
                                     "照常点第 2 次", name)
                except Exception:  # noqa: BLE001
                    pass
            if res2 is not None:
                clock = self.make_time()
                gap = 0.0
                try:
                    gap = self._wait_click_gap(clock, clicks[-1] if clicks else None)
                except RunAborted:
                    raise
                except Exception:  # noqa: BLE001
                    gap = 0.0
                self._click_resolved(res2, name)
                click_count += 1
                clicked2 = True
                try:
                    clicks.append(self._now(clock))
                except Exception:  # noqa: BLE001
                    pass
                if getattr(self, "_click_missed", False):
                    self.log.warning(
                        "%s：第 2 次点击时元素没有可见盒子（页面刚被重渲染）→ **不再点第 3 次**", name)
                else:
                    xy = getattr(self, "_last_click_xy", None) or (0, 0)
                    try:
                        self.log.info("%s：第 %d 次点击（坐标 %d,%d，间隔 %.1f 秒）→ 再等 %.0f 秒验证",
                                      name, click_count, int(xy[0]), int(xy[1]), gap,
                                      float(self.toggle_confirm_seconds()))
                    except Exception:  # noqa: BLE001
                        pass
                confirm2 = self.confirm_toggle(kind, name, res2, base_count=base_count)
                marks2 = confirm2.get("marks") or {}
                self.log_judge(kind, marks2, base_count)
                if confirm2.get("ok"):
                    return self._toggle_success(kind, name, work_id, click_count, marks2, confirm2,
                                                note="第 2 次点击后确认成功")
        # ---------- 两次点击都没完成 → **才**用快捷键兜底（按下前后都验证"不是已完成"） ----------
        key = self.hotkey_of(kind)
        recheck2 = self.read_toggle_marks(kind, res)
        self.log_judge(kind, recheck2, base_count)
        if self.strong_hit(kind, recheck2, base_count):
            return self._toggle_success(kind, name, work_id, click_count, recheck2, confirm,
                                        note="按快捷键之前复查发现已完成（未按键）")
        try:
            self.log.warning(
                "%s：点了 %d 次都没确认成功（%s）→ 该作品改用快捷键「%s」兜底"
                "（先确认当前不是已完成状态，只按 1 次）",
                name, click_count, confirm.get("why") or "", key)
        except Exception:  # noqa: BLE001
            pass
        pressed = self.press_hotkey(kind, name)
        confirm3: dict = {"ok": False, "reads": 0, "marks": {}}
        if pressed:
            # ★ 按下去之后再判一次"当前是不是已完成"（按下前后各判一次，防取消）
            before_after = self.read_toggle_marks(kind, res)
            self.log_judge(kind, before_after, base_count)
            if self.strong_hit(kind, before_after, base_count):
                return self._toggle_success(kind, name, work_id, click_count, before_after,
                                            confirm3, note=f"快捷键「{key}」1 次后确认成功")
            confirm3 = self.confirm_toggle(kind, name, res, base_count=base_count)
            self.log_judge(kind, confirm3.get("marks") or {}, base_count)
            if confirm3.get("ok"):
                return self._toggle_success(kind, name, work_id, click_count,
                                            confirm3.get("marks") or {}, confirm3,
                                            note=f"快捷键「{key}」1 次后确认成功")
        # ---------- 两次点击 + 1 次快捷键都没成功 → 记失败，**绝不第 3 次** ----------
        last = confirm3.get("marks") or recheck2 or marks
        color3 = str(last.get("fill") or last.get("color") or "（读到空颜色）")
        note_like_fail(f"{name}：点 2 次 + 快捷键「{key}」1 次后仍没变色（{color3}）"
                       + (f"＋页面提示「{limit_texts[0]}」" if limit_texts else ""))
        try:
            self.log.error(HOTKEY_STILL_FAIL_LOG, name, key, color3)
            self.log.error("%s失败：点了 %d 次%s + 快捷键「%s」1 次仍没确认成功 → "
                           "记失败并继续（**绝不点第 3 次、绝不连环按**）",
                           name, int(click_count), "（含第 2 次）" if clicked2 else "", key)
        except Exception:  # noqa: BLE001
            pass
        return ActionResult(
            kind, FAILED,
            f"{name}失败：点了 {click_count} 次 + 快捷键「{key}」1 次仍没确认成功（颜色={color3}）→ "
            f"记失败并继续（**最多两次点击，绝不点第 3 次**）",
        )

    def _toggle_success(self, kind: str, name: str, work_id: str, clicks: int,
                        marks: dict, confirm: dict, note: str = "") -> ActionResult:
        """★ v1.0.20：点赞/收藏"确认成功"的统一收尾（日志 + 复查 + `ActionResult`）。

        四路判据的原始值都在 `log_judge` 里打过了；这里只负责成功话术与"复查 3 秒"。
        """
        color = str((marks or {}).get("fill") or (marks or {}).get("color") or "（读到空颜色）")
        count = (marks or {}).get("count")
        count_text = str((marks or {}).get("countText") or "（读不到）")
        try:
            if str(kind) == "like":
                self.log.info(COLOR_VERIFIED_TEXT, name, color, work_id)
            else:
                self.log.info(COLOR_VERIFIED_YELLOW_TEXT, name, color, work_id)
            self.log.info("%s：校验通过（读了 %d 次，颜色=%s｜计数=%s）｜点击 %d 次｜%s",
                          name, int((confirm or {}).get("reads") or 0), color,
                          count_text if count is not None else "（读不到）", int(clicks), note or "-")
        except Exception:  # noqa: BLE001
            pass
        note_like_ok()
        # ★ v1.0.23：**动作之后**再读一次、与动作前的基线比对（用户要求"动作后再读，比对 +1"）
        try:
            judge = self.judge_toggle_state(kind, marks or {},
                                            base_count=(confirm or {}).get("base_count"))
            fill = str((marks or {}).get("fill") or "")
            pink_txt = (f"是（fill={judge.get('pinkFill') or fill or '（读到空颜色）'}）"
                        if judge.get("pink") else f"否（fill={fill or '（读不到）'}）")
            yellow_txt = (f"是（fill={judge.get('yellowFill') or fill or '（读到空颜色）'}）"
                          if judge.get("yellow") else "否")
            cur = judge.get("count")
            base = judge.get("baseCount")
            cur_txt = str(judge.get("countText") or cur) if cur is not None else "（读不到）"
            if base is None:
                tail = "基线（未读）"
            elif cur is None:
                tail = f"基线 {base}，读不到"
            else:
                tail = f"基线 {base}，+1" if judge.get("countUp") else f"基线 {base}，未 +1"
            self.log.info(POST_ACTION_JUDGE_LOG, pink_txt, yellow_txt, cur_txt, tail,
                          "；".join(judge.get("strong") or []) or "-")
        except Exception:  # noqa: BLE001
            pass
        try:
            self._verify_toggle_stable(kind, name, int(clicks))
        except RunAborted:
            raise
        except Exception:  # noqa: BLE001
            pass
        want = "已变粉红" if str(kind) == "like" else "已变黄"
        try:
            self.log.info("%s成功（点击 %d 次，已校验）", name, int(clicks))
        except Exception:  # noqa: BLE001
            pass
        return ActionResult(
            kind, DONE,
            f"{name}成功（点击 {clicks} 次，{want}；颜色={color}；计数={count_text}；"
            f"{note or '已校验'}；作品 {work_id}）",
        )

    # ==========================================================
    #  ★ v1.0.22（口径 A/B/C）：推荐方式「快捷键优先」+ 动作间隔保护 + 前置确认
    # ==========================================================
    def toggle_gap_seconds(self) -> float:
        """动作间隔保护（秒）：`actions.toggle_gap_seconds`，**夹在 3~5**，写坏 → 4.0。

        用户口径：点赞 与 收藏 之间 / 两个作品之间都要"至少间隔 3~5 秒"（避免抖音限流）。
        上限故意压到 5 秒：配置写多大都按 5 秒算，绝不把一次任务拖成几十分钟。
        """
        acts = getattr(self.cfg, "actions", self.cfg)
        fn = getattr(acts, "toggle_gap_seconds_value", None)
        if callable(fn):
            try:
                v = float(fn())
            except Exception:  # noqa: BLE001
                v = DEFAULT_TOGGLE_GAP_SECONDS
            if v != v or v <= 0:
                v = DEFAULT_TOGGLE_GAP_SECONDS
            return min(max(v, TOGGLE_GAP_MIN_SECONDS), TOGGLE_GAP_MAX_SECONDS)
        try:
            v = float(getattr(acts, "toggle_gap_seconds", DEFAULT_TOGGLE_GAP_SECONDS) or 0)
        except (TypeError, ValueError):
            v = DEFAULT_TOGGLE_GAP_SECONDS
        if v != v or v <= 0:
            v = DEFAULT_TOGGLE_GAP_SECONDS
        return min(max(v, TOGGLE_GAP_MIN_SECONDS), TOGGLE_GAP_MAX_SECONDS)

    def like_hotkey_first_enabled(self) -> bool:
        """★ v1.0.22：这次点赞/收藏要不要**先按快捷键**？

        两个条件**同时**成立才为 True：
          ① 勾了「推荐功能」（`actions.recommend_click_enabled: true`，或本页 `right_rail=True`）；
          ② `actions.like_hotkey_first` 不是 false（默认 True）。
        **不勾推荐 → 永远 False**（保持 v1.0.20 的"点击优先、快捷键兜底"，一个字都不改）。
        任何异常 → False（宁可走老路径，也不在没勾推荐时乱按键）。
        """
        acts = getattr(self.cfg, "actions", self.cfg)
        rec = False
        try:
            fn = getattr(acts, "recommend_click_on", None)
            rec = bool(fn()) if callable(fn) else bool(
                getattr(acts, "recommend_click_enabled", False))
        except Exception:  # noqa: BLE001
            rec = False
        if not rec:
            rec = bool(getattr(self, "right_rail", False))
        if not rec:
            return False
        fn2 = getattr(acts, "like_hotkey_first_value", None)
        if callable(fn2):
            try:
                return bool(fn2())
            except Exception:  # noqa: BLE001
                return bool(DEFAULT_LIKE_HOTKEY_FIRST)
        raw = getattr(acts, "like_hotkey_first", DEFAULT_LIKE_HOTKEY_FIRST)
        if isinstance(raw, bool):
            return raw
        txt = str(raw).strip().lower()
        return txt not in ("0", "false", "no", "off", "否", "关", "n", "f")

    def _gap_work_id(self) -> str:
        """当前作品 id（读不到返回空串；**只读，不抛异常**）。"""
        try:
            return str(self.target_work_id() or "") or str(self.current_work_id() or "")
        except Exception:  # noqa: BLE001
            return ""

    def ensure_work_entry_gap(self, why: str = "进入下一个作品后") -> float:
        """★ v1.0.22（口径 B·换作品）：进入下一个作品后、动手之前**额外**等 `toggle_gap_seconds`。

        调用点在 runner 里、**"关连播/等 5 秒"之后**（用户口径逐字：
        「进入下一个作品后、开始动作前也至少间隔 toggle_gap_seconds（在"关连播/等5秒"之后额外等待）」）。
        这里是**无条件的下限**（哪怕上一个作品的动作已经过去很久，也再等一次），
        只为了让"每个作品的第一下动作"离上一个作品足够远。

        返回实际等待秒数（可被"停止运行"打断：抛 RunAborted）。
        """
        gap = self.toggle_gap_seconds()
        try:
            self.log.info(GAP_ENTRY_WAIT_LOG, float(gap))
        except Exception:  # noqa: BLE001
            pass
        self._sleep_confirm(float(gap))
        return float(gap)

    def ensure_action_gap(self, kind: str = "", name: str = "") -> float:
        """★ v1.0.22（口径 B·同作品）：**点赞 与 收藏 之间**至少间隔 `toggle_gap_seconds`。

        规则：
          · 本次运行还没有过任何点赞/收藏 → 不等待（本作品第一个动作）；
          · 上一个动作是**别的作品** → 不在这里等（换作品的间隔由 `ensure_work_entry_gap()` 保证，
            否则会重复等两次）；
          · 同一个作品 → 距上次动作不够 `toggle_gap_seconds` 就补足，
            日志 `动作间隔保护：等待 X 秒（避免抖音限流）`；够就只记 debug。

        返回实际补等的秒数（0.0 = 没等）。
        """
        gap = self.toggle_gap_seconds()
        clock = self.make_time()
        now = self._now(clock)
        prev = getattr(self, "_last_toggle_ts", None)
        if prev is None:
            try:
                self.log.debug("动作间隔保护：本作品第一次动作（没有上一个动作，无需等待）")
            except Exception:  # noqa: BLE001
                pass
            return 0.0
        work = self._gap_work_id()
        prev_work = str(getattr(self, "_last_toggle_work", "") or "")
        if work and prev_work and work != prev_work:
            try:
                self.log.debug("动作间隔保护：已换作品（%s → %s）→ 换作品的间隔由"
                               "「进入下一个作品后的额外等待」保证", prev_work, work)
            except Exception:  # noqa: BLE001
                pass
            return 0.0
        try:
            elapsed = float(now) - float(prev)
        except Exception:  # noqa: BLE001
            elapsed = float(gap)
        left = float(gap) - elapsed
        if left <= 0:
            try:
                self.log.debug(GAP_SKIP_LOG, elapsed, float(gap))
            except Exception:  # noqa: BLE001
                pass
            return 0.0
        try:
            self.log.info(GAP_WAIT_LOG, float(left))
        except Exception:  # noqa: BLE001
            pass
        self._sleep_confirm(float(left))
        return float(left)

    def focus_page_js(self) -> bool:
        """★ v1.0.22（口径 C）：**纯 JS** 把焦点放到页面（**不点视频画面、绝不按空格**）。

        用户口径：「确保【焦点在页面】（纯 JS 聚焦；不点播放器画面）」。
        先纯 JS（`document.body.focus()` + 让 activeElement 失焦），
        JS 也不行才退到 `_focus_for_hotkey()`（它自己是"先 JS、再只点**非播放器**的空白处"）。
        返回 True/False（拿不到焦点也不抛异常）。
        """
        js = (
            "() => { try {"
            " const ae = document.activeElement;"
            " if (ae && ae.blur) { ae.blur(); }"
            " const b = document.body || document.documentElement;"
            " if (b) { if (!b.hasAttribute('tabindex')) b.setAttribute('tabindex','-1'); b.focus(); }"
            " return { ok: true, active: String((document.activeElement && document.activeElement.tagName) || '') };"
            " } catch (e) { return { ok: false, why: String(e) }; } }"
        )
        try:
            info = S.eval_js(self.page, js, logger=self.log) or {}
            if isinstance(info, dict) and info.get("ok"):
                try:
                    self.log.debug("前置：已用纯 JS 把焦点放到页面（不点视频画面；当前焦点=%s）",
                                   info.get("active") or "BODY")
                except Exception:  # noqa: BLE001
                    pass
                return True
        except RunAborted:
            raise
        except Exception as exc:  # noqa: BLE001
            try:
                self.log.debug("前置：JS 拿焦点失败（改用「只点非播放器空白处」的兜底）：%s", exc)
            except Exception:  # noqa: BLE001
                pass
        try:
            return bool(self._focus_for_hotkey())
        except RunAborted:
            raise
        except Exception:  # noqa: BLE001
            return False

    def toggle_prerequisites(self, kind: str = "like", name: str = "") -> dict:
        """★ v1.0.22（口径 A 第 0 步 / C）：每一下动作**之前**的三件前置 + 一次日志。

        ① **当前作品 id == 目标作品**（`work_ready()` 门控在 `_do_toggle` 里已经做过，
           这里只把它读出来记进日志，不再等）；
        ② **视频在播放**（`ensure_playing()`：`video.paused==false`；paused 就 `video.play()`，
           **不点视频画面**；让它播也播不起来 → 只记日志、**不中断**）；
        ③ **焦点在页面**（`focus_page_js()`，纯 JS，不点播放器）。

        日志（用户点名逐字）：`前置：视频在播放=True｜焦点=页面｜作品 id=…`
        返回 `{playing, focus, work_id, why}`，**任何异常都只记日志、绝不抛**。
        """
        out = {"playing": None, "focus": "页面", "work_id": "", "why": ""}
        try:
            play = self.ensure_playing(kind) or {}
            out["playing"] = bool(play.get("playing"))
        except RunAborted:
            raise
        except Exception as exc:  # noqa: BLE001
            out["playing"] = None
            out["why"] = f"确认播放状态出错：{exc}"
            try:
                self.log.debug("前置：确认视频是否在播放时出错（忽略，继续）：%s", exc)
            except Exception:  # noqa: BLE001
                pass
        try:
            out["focus"] = "页面" if self.focus_page_js() else "未确认"
        except RunAborted:
            raise
        except Exception as exc:  # noqa: BLE001
            out["focus"] = "未确认"
            try:
                self.log.debug("前置：拿焦点出错（忽略，继续）：%s", exc)
            except Exception:  # noqa: BLE001
                pass
        try:
            out["work_id"] = self._gap_work_id() or "（读不到）"
        except Exception:  # noqa: BLE001
            out["work_id"] = "（读不到）"
        try:
            self.log.info(PREREQ_LOG, ("True" if out["playing"] else "False"),
                          out["focus"], out["work_id"])
        except Exception:  # noqa: BLE001
            pass
        return out

    def _judge_label(self, kind: str, marks: dict, base_count=None) -> str:  # noqa: ANN001
        """★ v1.0.22：这一下**凭什么**判成完成（四路判据里命中的那几条，日志/报告都用它）。

        返回例：`e2e-state=video-player-is-digged`、
                `粉红 fill=rgb(254,44,85)`、`黄 fill=rgb(255,193,7)`、`计数 +1（43.7万→43.8万）`；
        一条都没命中 → `（四路都没命中）`。
        """
        marks = marks or {}
        hit: list = []
        # ★ v1.0.23：**强判据排前面**（颜色/计数才是可信的），e2e-state 只作弱判据跟在后面
        fill = str(marks.get("fill") or marks.get("color") or "")
        if str(kind) == "like":
            if bool(marks.get("pink") or marks.get("red")):
                hit.append(f"粉红 fill={str(marks.get('pinkFill') or '') or fill or '（读到空颜色）'}")
        else:
            if bool(marks.get("yellow")):
                hit.append(f"黄 fill={str(marks.get('yellowFill') or '') or fill or '（读到空颜色）'}")
        try:
            if base_count is not None and marks.get("count") is not None:
                if int(marks.get("count")) > int(base_count):
                    hit.append(f"计数 +1（{int(base_count)}→{int(marks.get('count'))}）")
        except (TypeError, ValueError):
            pass
        e2e = str(marks.get("e2e") or "")
        low = e2e.lower()
        if e2e and (bool(marks.get("digged")) or bool(marks.get("collected"))
                    or "is-digged" in low or "is-collected" in low):
            hit.append(f"e2e-state={e2e}（弱判据，仅参考）")
        if not hit and str(marks.get("state")) == "active":
            hit.append(f"状态=active（{e2e or '无 e2e-state'}，弱判据，仅参考）")
        return "、".join(hit) or "（四路都没命中）"

    def _toggle_hotkey_first(self, kind: str, name: str, res, work_id: str,
                             confirm_panel: bool = False) -> ActionResult:
        """★ v1.0.22（口径 A）：推荐方式的点赞/收藏 = **快捷键优先**。

        用户口径（逐字）：
          「推荐方式的点赞收藏**第一次就直接用快捷键**（点赞 Z / 收藏 C），之后再判断是否成功。」

        流程（每个作品、每个动作各走一遍；**全程最多 1 次按键 + 2 次点击**）：
          0) 前置：作品 id 门控（`_do_toggle` 已做）→ 视频在播放 → 焦点在页面
             → 日志 `前置：视频在播放=True｜焦点=页面｜作品 id=…`；
             **任何一步开始前**先读一次状态：已经是完成状态 → **0 次动作**直接算成功；
          1) 按快捷键**只按 1 次** → `toggle_confirm_seconds`（默认 5 秒）内多路验证
             （① e2e-state ② 粉红/黄 fill ③ 计数 +1）→ 命中即成功，
             日志 `点赞：快捷键 z 成功（判据=…）`；
          2) 没成功 → **点击 1 次**（紧贴点击重新解析 + 元素中心坐标）→ 5 秒验证；
          3) 仍没成功 → **再点击 1 次** → 5 秒验证；
          4) 仍失败 → `点赞失败（快捷键+点击2次均未生效）`，记失败并继续
             （**绝不点第 3 次、绝不连环按**）。
        """
        key = self.hotkey_of(kind)
        clicks: list = list(getattr(self, "_click_stamps", []) or [])
        self._click_stamps = clicks
        # ---------- 0) 前置：播放 / 焦点 / 作品 id ----------
        self.toggle_prerequisites(kind, name)
        # 计数基线（"计数 +1"判据要用；读不到就是 None，绝不当 0）
        base_count = None
        first_marks: dict = {}
        try:
            first_marks = self.read_toggle_marks(kind, res)
            base_count = first_marks.get("count")
            if base_count is not None:
                self.log.info("%s：点击前计数=%s（点击后 +1 也算完成）",
                              name, first_marks.get("countText") or base_count)
        except Exception as exc:  # noqa: BLE001
            self.log.debug("%s：点击前读计数失败（忽略，按读不到处理）：%s", name, exc)
        self.log_judge(kind, first_marks, base_count)
        # **任何一步开始前**：已经是完成状态 → 0 次动作（绝不按键、绝不点击）
        if self.strong_hit(kind, first_marks, base_count):
            judged = self._judge_label(kind, first_marks, base_count)
            try:
                self.log.info(HOTKEY_FIRST_CACHE_LOG, name, judged)
            except Exception:  # noqa: BLE001
                pass
            return self._toggle_success(kind, name, work_id, 0, first_marks,
                                        {"reads": 1, "marks": first_marks},
                                        note=f"开始前已是完成状态（0 次动作；判据={judged}）")
        # ---------- 1) 快捷键 1 次 → 5 秒内多路验证 ----------
        limit_texts = self.detect_like_limit_text()
        pressed = self.press_hotkey(kind, name)
        if pressed and confirm_panel:
            try:
                self._confirm_collect_panel()
            except Exception as exc:  # noqa: BLE001
                self.log.debug("%s：处理收藏夹面板出错（忽略）：%s", name, exc)
        confirm: dict = {"ok": False, "waited": 0.0, "reads": 0, "marks": {},
                         "why": "快捷键没按下去（页面没有 keyboard / 按键报错）"}
        if pressed:
            confirm = self.confirm_toggle(kind, name, res, base_count=base_count)
            marks = confirm.get("marks") or {}
            self.log_judge(kind, marks, base_count)
            if confirm.get("ok"):
                judged = self._judge_label(kind, marks, base_count)
                try:
                    self.log.info(HOTKEY_FIRST_OK_LOG, name, key, judged)
                except Exception:  # noqa: BLE001
                    pass
                return self._toggle_success(kind, name, work_id, 0, marks, confirm,
                                            note=f"快捷键「{key}」1 次（判据={judged}）")
        # ---------- 2)/3) 点击 1 次 → 验证；再点击 1 次 → 验证（**最多两次**）----------
        click_count = 0
        last_marks: dict = (confirm.get("marks") or {}) if isinstance(confirm, dict) else {}
        for attempt in (1, 2):
            # 每一次点击**之前**都再确认一次"不是已完成"（绝不把已生效的取消）
            try:
                recheck = self.read_toggle_marks(kind, res)
                self.log_judge(kind, recheck, base_count)
                if self.strong_hit(kind, recheck, base_count):
                    judged = self._judge_label(kind, recheck, base_count)
                    return self._toggle_success(kind, name, work_id, click_count, recheck,
                                                confirm, note=f"点击前复查发现已完成（未点击；判据={judged}）")
            except RunAborted:
                raise
            except Exception as exc:  # noqa: BLE001
                self.log.debug("%s：点击前复查状态出错（忽略，照常点击）：%s", name, exc)
            why_text = str((confirm or {}).get("why") or "")
            try:
                if attempt == 1:
                    self.log.warning(HOTKEY_FIRST_RETRY_LOG, name, key, why_text or "没读到完成状态")
                else:
                    self.log.warning(HOTKEY_FIRST_RETRY2_LOG, name, why_text or "没读到完成状态")
            except Exception:  # noqa: BLE001
                pass
            res2 = None
            try:
                res2 = self._refreshed_for_click(kind, name, res)
            except RunAborted:
                raise
            except Exception as exc:  # noqa: BLE001
                self.log.debug("%s：点击前重新解析失败（不再点）：%s", name, exc)
                res2 = None
            if res2 is None:
                break
            # ★ v1.0.23：重新解析时"状态=active"**不再**直接当已完成 —— 那可能是隐藏元素的残留；
            #   这里只认**强判据**（粉红/黄/计数 +1），强判据没命中就照常点这一下。
            if str(getattr(res2, "state", "") or "") == "active":
                re_marks = self.read_toggle_marks(kind, res2)
                if self.strong_hit(kind, re_marks, base_count):
                    return self._toggle_success(kind, name, work_id, click_count,
                                                re_marks, confirm,
                                                note="点击前重新解析=已激活（未点击）")
                try:
                    self.log.warning("%s：重新解析读到 active，但颜色与计数都没变 → "
                                     "判不可信 → 照常动手一次", name)
                except Exception:  # noqa: BLE001
                    pass
            clock = self.make_time()
            gap = 0.0
            try:
                gap = self._wait_click_gap(clock, clicks[-1] if clicks else None)
            except RunAborted:
                raise
            except Exception:  # noqa: BLE001
                gap = 0.0
            self._click_resolved(res2, name)
            click_count += 1
            try:
                clicks.append(self._now(clock))
            except Exception:  # noqa: BLE001
                pass
            if getattr(self, "_click_missed", False):
                try:
                    self.log.warning("%s：点击时元素没有可见盒子（页面刚被重渲染）→ "
                                     "**不再点下一次**（绝不盲点）", name)
                except Exception:  # noqa: BLE001
                    pass
                break
            xy = getattr(self, "_last_click_xy", None) or (0, 0)
            try:
                self.log.info("%s：第 %d 次点击（坐标 %d,%d，间隔 %.1f 秒）→ 再等 %.0f 秒验证",
                              name, click_count, int(xy[0]), int(xy[1]), gap,
                              float(self.toggle_confirm_seconds()))
            except Exception:  # noqa: BLE001
                pass
            if confirm_panel:
                try:
                    self._confirm_collect_panel()
                except Exception as exc:  # noqa: BLE001
                    self.log.debug("%s：处理收藏夹面板出错（忽略）：%s", name, exc)
            confirm = self.confirm_toggle(kind, name, res2, base_count=base_count)
            last_marks = confirm.get("marks") or {}
            self.log_judge(kind, last_marks, base_count)
            if confirm.get("ok"):
                judged = self._judge_label(kind, last_marks, base_count)
                try:
                    self.log.info(HOTKEY_FIRST_CLICK_OK_LOG, name, click_count, judged)
                except Exception:  # noqa: BLE001
                    pass
                return self._toggle_success(kind, name, work_id, click_count, last_marks, confirm,
                                            note=f"快捷键「{key}」没生效 → 点击 {click_count} 次后成功"
                                                 f"（判据={judged}）")
        # ---------- 4) 快捷键 + 两次点击都没成功 → 记失败（**绝不再点第 3 次**）----------
        judged = self._judge_label(kind, last_marks, base_count)
        note_like_fail(f"{name}：快捷键「{key}」1 次 + 点击 {click_count} 次后仍没完成（{judged}）"
                       + (f"＋页面提示「{limit_texts[0]}」" if limit_texts else ""))
        try:
            self.log.error(HOTKEY_FIRST_FAIL_LOG, name)
            self.log.error("%s：快捷键「%s」1 次 + 点击 %d 次都没生效 → 四路判据=%s"
                           "｜计数=%s（点击前 %s）｜**绝不点第 3 次、绝不连环按**",
                           name, key, int(click_count), judged,
                           str((last_marks or {}).get("countText") or "（读不到）"),
                           "（未读）" if base_count is None else str(base_count))
        except Exception:  # noqa: BLE001
            pass
        return ActionResult(
            kind, FAILED,
            f"{name}失败（快捷键+点击{int(click_count)}次均未生效）｜判据={judged}｜"
            f"快捷键「{key}」1 次 + 点击 {int(click_count)} 次，绝不点第 3 次（作品 {work_id}）",
        )

    def _dismiss_popups(self) -> int:
        """动作之前先把抖音的提示层关掉（★ v1.5.2）。

        用户现象：播放器/大厅时不时弹一个「我知道了」浮层，把动作栏挡住，
        点赞收藏评论就会点空 → 这里在**每个动作之前**都清一次。
        找不到弹窗时完全静默（不打日志、不报错），整段最多 2 秒。
        """
        from .control import RunAborted
        from .popups import dismiss_popups as _dismiss

        try:
            return _dismiss(
                self.page,
                self.log,
                stop_token=self._stop_token(),
                humanizer=self.humanizer,
                screenshot_dir=getattr(self.cfg, "debug_dir", None),
                tag=str(getattr(getattr(self.cfg, "browser", None), "artifact_tag", "") or ""),
            )
        except RunAborted:
            raise
        except Exception as exc:  # noqa: BLE001 - 关弹窗失败绝不影响动作本身
            try:
                self.log.debug("关弹窗时出错（忽略）：%s", exc)
            except Exception:  # noqa: BLE001
                pass
            return 0

    def _do_toggle(self, kind: str, name: str, confirm_panel: bool = False) -> ActionResult:
        """★ v1.0.22：点赞/收藏的统一入口（外面加一层"记下本次动作结束时刻"）。

        为什么要这层（口径 B 动作间隔保护 3~5 秒）：
          · 点赞做完 → 收藏开始前，必须知道"上一次动作是什么时候结束的"才能补足间隔；
          · 换作品后的"额外等待"由 runner 在**关连播/等 5 秒之后**调
            `ensure_work_entry_gap()` 完成（见那里），这里只负责同作品内 like↔collect。
        **无论成功/失败/跳过，结束时刻都记下来**（失败也算"动过一次"，同样要保护间隔）。
        """
        try:
            return self._do_toggle_inner(kind, name, confirm_panel=confirm_panel)
        finally:
            self._mark_toggle_done(kind)

    def _mark_toggle_done(self, kind: str = "") -> None:
        """★ v1.0.22：记下"刚才这个作品、这个动作"结束的时刻（供 `ensure_action_gap` 用）。"""
        try:
            clock = self.make_time()
            self._last_toggle_ts = self._now(clock)
            self._last_toggle_work = str(self.target_work_id() or "") or str(
                getattr(self, "_last_toggle_work", "") or "")
            self._last_toggle_kind = str(kind or "")
        except Exception:  # noqa: BLE001
            pass

    def _do_toggle_inner(self, kind: str, name: str, confirm_panel: bool = False) -> ActionResult:
        self._tidy_pages()   # 动作开始前先收敛标签页（保持一窗一页）
        # ★ v1.5.2：点赞/收藏之前先关掉挡路的弹窗（用户："点击一下我知道了就行"）
        self._dismiss_popups()
        # ★ v1.5.7（任务 21）：点赞/收藏前也查一次验证码 —— 命中就**停在这一页等你手动过验证**
        #   （你过了 → 继续点赞/收藏；等满 captcha_wait_seconds 没过 → 关页面 + 中止该账号）
        toggle_captcha = self.check_captcha()
        if toggle_captcha:
            passed, note = self.handle_captcha(toggle_captcha, f"{name}前")
            if not passed:
                return ActionResult(kind, FAILED, f"{name}前发现验证码：{note}")
            self._verify_blocked = False
            self.log.info("%s前的验证码已通过 → 继续执行「%s」", name, name)
        # ★ v1.5.3：动作前再确保一次静音（视频可能刚被换过）
        try:
            acts = getattr(self.cfg, "actions", self.cfg)
            if bool(getattr(acts, "mute_by_default", True)):
                mute_video(self.page, self.log)
        except Exception:  # noqa: BLE001
            pass

        # ---------- ★ v1.0.13（P0）：**先确认"这是目标作品那一页"，再读状态** ----------
        #   用户现象：第 1 个作品一切正常，**第 2 个及以后**点赞/收藏"成功之后又被点了一次取消"。
        #   真机根因：作品之间是"回主页点第 i 张卡片"，切换有一个过渡期；这期间 `resolve()`
        #   读到的是**上一个作品遗留的状态**（旧作品的 active/inactive）→ v1.0.12 据此做出
        #   "没生效、再点一次"的判断 → 把已经生效的动作取消。
        #   所以这一段的规矩（v1.0.13 起写死）：
        #     ① **当前作品 id 必须等于目标作品 id** 才允许读状态/点击；不一致 → 等待，
        #        再不行就回到目标作品页（`_reopen_target_work`），**绝不在新旧混用时读状态**；
        #     ② 每一次读状态都**重新解析元素**（`_resolve_fresh`，禁止跨作品复用）；
        #     ③ 点击后**有界轮询等待翻转**（250ms × 最多 4 秒），翻转即成功；
        #     ④ 只有轮询超时仍未翻转才**允许重试一次**，且重试前**必须再读一次状态**；
        #     ⑤ 同作品同动作的第二次点击必须与第一次**间隔 ≥2 秒**，并逐次记"点击计数"；
        #     ⑥ **绝对禁止**在"已激活"状态下点击（最上面就有这道闸）；
        #     ⑦ 两次都没生效 → **记失败并停手**，**绝不允许第三次点击**。
        ready = self.work_ready(wait=WORK_READY_WAIT_SECONDS)
        if not bool(ready.get("ready", True)):
            self.log.warning("%s前发现页面不是目标作品（%s）→ 先回到目标作品页，"
                             "**不读旧状态、也不点击**（避免把上一个作品的状态误判成本作品）",
                             name, ready.get("why") or "id 不一致")
            if self._reopen_target_work():
                ready2 = self.work_ready(wait=WORK_READY_WAIT_SECONDS)
                if not bool(ready2.get("ready", True)):
                    msg = (f"{name}前页面一直不是目标作品 {ready2.get('target') or '?'}"
                           f"（当前 {ready2.get('current') or '读不到'}）→ 本条跳过，绝不带着旧作品的状态动手")
                    self.log.error(msg)
                    return ActionResult(kind, FAILED, msg)
                self.log.info("已回到目标作品（当前 id=%s）→ 继续%s",
                              ready2.get("current") or "?", name)
            else:
                msg = (f"{name}前页面不是目标作品（当前 {ready.get('current') or '读不到'} ≠ "
                       f"目标 {ready.get('target') or '?'}）且没能重新打开 → 本条跳过，绝不误点")
                self.log.error(msg)
                return ActionResult(kind, FAILED, msg)
        else:
            self.log.debug("%s前作品门控：%s", name, ready.get("why") or "ok")

        # ① 重新解析（★ 每个作品都解析一次，绝不复用上一次的 ResolvedAction）
        res = self._resolve_fresh(kind)
        if res is None:
            return ActionResult(kind, FAILED, f"页面上没找到「{name}」按钮（选择器可能失效，可用 --probe 看页面结构）")
        work_id = ready.get("current") or self.target_work_id() or "?"
        before = res.state
        # 点击计数（同作品同动作）：日志里能一眼看出"到底点了几下"，单测也断言它
        click_count = 0
        clicks: list = list(getattr(self, "_click_stamps", []) or [])
        self._click_stamps = clicks
        # ★ v1.0.15（任务 B）：本次动作**最多允许点几次**（默认 1 = 只点一次，绝不出现第二次）
        max_clicks = click_limit(self.cfg, kind)
        one_shot = max_clicks <= 1

        # ★ v1.0.10（P1，用户要求"日志写原始判据"）：把**凭什么判成这个状态**原样打出来，
        #   例：读取点赞状态=inactive（data-e2e-state=video-player-no-digged → inactive）
        self.log.info("「%s」按钮：当前状态=%s｜定位方式=%s｜判定依据=%s",
                      name, before, res.how, "；".join(res.signals) or "-")
        try:
            self.log.info("读取%s状态=%s（%s）｜作品 <id>=%s", name, before, res.why(), work_id)
        except Exception:  # noqa: BLE001 - 日志失败绝不影响动作
            pass
        # 原始判据落 debug 日志（真机复测时要能一眼看到 e2e-state 原文）
        try:
            self.log.debug("【原始判据·%s】selector=%s｜how=%s｜state=%s｜signals=%s",
                           name, res.selector, res.how, before, list(res.signals or []))
        except Exception:  # noqa: BLE001
            pass

        # ★ v1.0.23（本次，用户截图铁证的那个 bug）：**可见性优先 + 强弱判据**。
        #   为什么换掉老的 `if before == "active": 跳过`：老判据里 `res.state` 被
        #   **隐藏 0x0 元素**的 `data-e2e-state=active` 覆盖过 → 可见图标明明写着
        #   `video-player-no-digged`（心是白色描边、计数没变）却判"已完成"→ 0 次点击。
        #   现在的决策只看：强判据（粉红/黄/计数 +1）> 弱判据（**可见**元素 e2e-state）。
        judge = self.judge_before_action(kind, name, res)
        base_count = judge.get("base_count")
        if str(judge.get("decision")) == "done":
            judged = "；".join(judge.get("strong") or []) or "-"
            try:
                # 用户口径：强判据命中 → 0 次动作（绝不把已生效的取消）
                self.log.info("%s已是激活状态（跳过，避免取消）｜点击 0 次｜判据=%s", name, judged)
                self.log.info(STATE_JUDGE_DONE_TEXT, name, judged)
            except Exception:  # noqa: BLE001
                pass
            return ActionResult(kind, SKIPPED_DONE, STATE_JUDGE_DONE_TEXT % (name, judged))
        if str(judge.get("decision")) == "untrusted":
            # 只有弱判据（e2e-state 说做过）、颜色与计数都没变 → **不可信** → 照常动手一次
            try:
                self.log.warning("%s：%s（颜色不是粉红/黄、计数也没 +1）", name,
                                 STATE_JUDGE_UNTRUSTED_ALSO)
            except Exception:  # noqa: BLE001
                pass
        elif str(judge.get("decision")) == "unreadable":
            # 真的啥都没读到 → 仍走老的有界重读；再读不出按配置（skip/click）
            again = self._retry_unknown_state(kind, name)
            if again == "unknown" and self.cfg.actions.unknown_state_policy != "click":
                return ActionResult(
                    kind,
                    SKIPPED_UNKNOWN,
                    f"{name}状态读不出（已重读 {STATE_REREAD_TIMES} 次）→ 按配置跳过"
                    "（想强行执行就把 config.yaml 里 actions.unknown_state_policy 改成 click）",
                )
            # 重读后 e2e 说已完成 → 仍要**强判据**确认（颜色/计数），否则按"不可信"动手一次
            if again == "active":
                judge2 = self.judge_before_action(kind, name, res, base_count=base_count)
                if str(judge2.get("decision")) != "done":
                    try:
                        self.log.warning("%s：%s（颜色不是粉红/黄、计数也没 +1）", name,
                                         STATE_JUDGE_UNTRUSTED_ALSO)
                    except Exception:  # noqa: BLE001
                        pass

        # ---------- ★ v1.0.22（口径 A）：推荐方式 → **快捷键优先** ----------
        #   用户原话：「推荐方式的点赞收藏**第一次就直接用快捷键**（点赞 Z / 收藏 C），
        #   之后再判断是否成功」。
        #   · 只在勾选推荐功能 + `actions.like_hotkey_first: true` 时走这条路；
        #   · 不勾推荐 → 一个字都不改（还是"点击优先、快捷键兜底"，见下面的老路径）；
        #   · 顺序：前置（id / 在播放 / 焦点）→ 按 1 次快捷键 → 5 秒验证
        #     → 点击 1 次 → 5 秒验证 → 再点击 1 次 → 5 秒验证 → 记失败（**绝不点第 3 次**）。
        if self.like_hotkey_first_enabled():
            self.ensure_action_gap(kind, name)
            return self._toggle_hotkey_first(kind, name, res, work_id,
                                             confirm_panel=confirm_panel)

        # ★ v1.0.22（口径 B）：不勾推荐的老路径也要"点赞 ↔ 收藏"间隔保护（默认 4 秒，夹 3~5）
        self.ensure_action_gap(kind, name)

        # --- 第一次点击（★ v1.0.13：点完**有界轮询**等翻转，翻转即成功）---
        #   ★ v1.0.15（任务 B）：**每次点击之前，紧贴着点击那一刻重新解析元素**
        #     （绝不复用按 P 之前解析的句柄/坐标），点击用元素**中心坐标**。
        clock = self.make_time()
        res = self._refreshed_for_click(kind, name, res)
        if res is None:
            self.log.warning("点「%s」前重新解析失败（元素没了）→ 本条记为失败", name)
            note_like_fail(f"{name}：点击前元素消失")
            return ActionResult(kind, FAILED, f"{name}失败：点击前重新解析不到元素（页面可能刚被重渲染）")
        # ★ v1.0.15（任务 B②）：**点赞前确认视频正在播放**（并被 id 门控确认是目标作品）
        if str(kind) == "like":
            self.ensure_playing("like")
        # ★ v1.0.20（本次③第 3 路判据）：**点击前先读一次计数**（点赞/收藏的数字）——
        #   之后"计数 +1"也能判完成（真机上 svg.fill 读不出时的兜底判据）。
        base_count = None
        try:
            base_marks = self.read_toggle_marks(kind, res)
            base_count = base_marks.get("count")
            if base_count is not None:
                self.log.info("%s：点击前计数=%s（点击后 +1 也算完成）", name, base_marks.get("countText") or base_count)
        except Exception as exc:  # noqa: BLE001
            self.log.debug("%s：点击前读计数失败（忽略，按读不到处理）：%s", name, exc)
        self._click_resolved(res, name)
        click_count += 1
        clicks.append(self._now(clock))
        if getattr(self, "_click_missed", False):
            self.log.warning("点「%s」时元素没有可见盒子（页面刚被重渲染）→ **不重复点**，本条记为失败", name)
            note_like_fail(f"{name}：元素没有可见盒子（点击落空）")
            return ActionResult(kind, FAILED,
                                f"{name}失败：点击时元素没有可见盒子（页面可能刚被重渲染），"
                                f"按「只点一次」的规矩不再点第二次")
        xy = getattr(self, "_last_click_xy", None) or (0, 0)
        #   本次需求要"点击 1 次（坐标 …，元素在按 P 之后重新解析）"）。
        self.log.info(CLICK_ONE_ONLY_TEXT, name, click_count, work_id, int(xy[0]), int(xy[1]))
        if one_shot:
            # 用户点名的形态（真机日志核对用）：点击 1 次 + 元素在按 P 之后重新解析
            self.log.info("%s：只点一次（like_max_clicks=%d）→ 之后**只校验、绝不点第二次**",
                          name, max_clicks)
        else:
            self.log.info("%s：本条允许上限=%d 次点击（当前第 %d 次）", name, max_clicks, click_count)
        if confirm_panel:
            self._confirm_collect_panel()
        # ★ v1.5.7：点完 popped 出验证码 → 停在这一页等你手动过验证（不关页面）
        post_captcha = self.check_captcha()
        if post_captcha:
            passed, note = self.handle_captcha(post_captcha, f"{name}后")
            if not passed:
                return ActionResult(kind, FAILED, f"{name}后弹出验证码：{note}")

        # ---------- ★ v1.0.15（任务 B）：**只校验，不重试** ----------
        if one_shot:
            return self._verify_one_shot(kind, name, res, work_id, click_count,
                                         base_count=base_count)

        # ---------- 老路径（`*_max_clicks` > 1 才可达）：有界轮询 + 最多一次重试 ----------
        flipped, waited, last = self._poll_toggle(kind, timeout=TOGGLE_FLIP_TIMEOUT_SECONDS)
        if flipped:
            self.log.info("%s：校验通过（轮询 %.1f 秒后 active，作品 %s）", name, waited, work_id)
            self.log.info("%s成功（点击 %d 次，已校验）", name, click_count)
            self._verify_toggle_stable(kind, name, click_count)
            note_like_ok()
            return ActionResult(kind, DONE,
                                f"{name}成功（点击 {click_count} 次，已校验；轮询 {waited:.1f} 秒后 active，作品 {work_id}）")
        after = str(last or "unknown")
        if after in ("unknown", "missing"):
            return ActionResult(
                kind, DONE,
                f"已点击{name}（{click_count} 次），但点击后状态读不出来；已记入本地记录，"
                f"之后不会重复操作，建议人工看一眼",
            )

        # after == inactive：轮询超时仍未翻转（**真没生效**）
        if before == "inactive":
            if res.how.startswith("horizontal-bar"):
                # PC 详情页里"状态来源"（隐藏元素）和"点击目标"（横条图标）是两个不同元素，
                # 再点一次有可能把原本已点赞的给取消掉，所以这里不重试。
                return ActionResult(
                    kind,
                    FAILED,
                    f"点了「{name}」但状态没变化（横向动作栏布局，为避免误取消不重试，共点击 {click_count} 次），"
                    f"建议人工确认一下这条作品",
                )
            # ★ v1.0.5 / ★ v1.0.13：重试之前**必须再读一次状态**（重新解析）——
            #   只要已经翻成激活态就立刻停手，绝不出现"点第二次把已生效的取消"。
            res2 = self._resolve_fresh(kind)
            if res2 is not None and res2.state == "active" and self.strong_hit(
                    kind, self.read_toggle_marks(kind, res2)):
                self.log.info("%s第一次点击后其实已经生效（重试前再读状态=已激活且强判据命中）→ **不再点第二次**"
                              "（点击 %d 次，已校验，作品 %s）", name, click_count, work_id)
                self._verify_toggle_stable(kind, name, click_count)
                return ActionResult(kind, DONE,
                                    f"{name}成功（点击 {click_count} 次，已校验；重试前复查=active，作品 {work_id}）")
            # ★ v1.0.13：同作品同动作两次点击**间隔 ≥2 秒**（这是硬约束，不够就等够）
            gap = self._wait_click_gap(clock, clicks[-1] if clicks else None)
            self.log.warning("点了「%s」但轮询 %.1f 秒状态一直没变，**只重试一次**"
                             "（第二次点击前已再读状态，仍为未激活）", name, waited)
            if res2 is not None:
                self._click_resolved(res2, name)
                click_count += 1
                clicks.append(self._now(clock))
                self.log.info("%s：第 %d 次点击（重试，间隔 %.1f 秒）", name, click_count, gap)
                flipped2, waited2, last2 = self._poll_toggle(kind, timeout=TOGGLE_FLIP_TIMEOUT_SECONDS)
                if flipped2:
                    self.log.info("%s：校验通过（轮询 %.1f 秒后 active，作品 %s）", name, waited2, work_id)
                    self.log.info("%s成功（点击 %d 次，已校验）", name, click_count)
                    self._verify_toggle_stable(kind, name, click_count)
                    return ActionResult(kind, DONE, f"{name}成功（点击 {click_count} 次，已校验）")
                if str(last2 or "") in ("unknown", "missing"):
                    return ActionResult(kind, DONE,
                                        f"重试后状态读不出来，按已{name}处理并记入本地记录（共点击 {click_count} 次）")
            # ★ v1.0.5 / ★ v1.0.13：两次都没生效 → **停手**，绝不允许第三次点击
            self.log.error("%s失败：点了 %d 次都没生效，已停手（不再点击，避免把已生效的%s取消）",
                           name, click_count, name)
            return ActionResult(
                kind, FAILED,
                f"{name}失败：点了 {click_count} 次都没生效，已停手（不再点击，避免把已生效的{name}取消），"
                f"请检查页面是否正常",
            )

        # before == unknown 但配置允许点击：点完反而变成未激活 => 可能原本就已经是激活态
        return ActionResult(
            kind,
            FAILED,
            f"点击后状态变成「未激活」——很可能这个作品原本就已经{name}，这一下反而取消了"
            f"（共点击 {click_count} 次，不再重试），请人工确认一下",
        )

    def _now(self, clock) -> float:  # noqa: ANN001
        """当前时间（取不到返回 0.0，绝不抛异常）。"""
        try:
            return float(clock.time())
        except Exception:  # noqa: BLE001
            return 0.0

    def _wait_click_gap(self, clock, last_ts) -> float:  # noqa: ANN001
        """★ v1.0.13：保证"同作品同动作两次点击间隔 ≥ `TOGGLE_MIN_CLICK_GAP` 秒"。

        返回**实际**间隔（秒）。计算不出来（拿不到时间戳）时按"已经够久"处理，
        返回配置值本身（不额外等待）——绝不让一次时间读取失败把动作卡死。
        """
        if last_ts is None:
            return float(TOGGLE_MIN_CLICK_GAP)
        now = self._now(clock)
        if not now or not last_ts:
            return float(TOGGLE_MIN_CLICK_GAP)
        elapsed = now - float(last_ts)
        need = float(TOGGLE_MIN_CLICK_GAP) - elapsed
        if need <= 0:
            return elapsed
        try:
            clock.sleep(need)
        except RunAborted:
            raise
        except Exception:  # noqa: BLE001
            pass
        return elapsed + need

    def _poll_toggle(self, kind: str, *, timeout: float = TOGGLE_FLIP_TIMEOUT_SECONDS,
                     interval: float = TOGGLE_POLL_INTERVAL_SECONDS) -> tuple:
        """★ v1.0.13（P0）：**点击后有界轮询等待状态翻转** —— 翻转即成功。

        用户现象：第 2 个及以后的作品"点赞/收藏成功之后又被操作了一次给取消了"。
        真实原因不是"没生效"，而是**抖音的 DOM 状态翻转有延迟**（真机上 1~2 秒很常见），
        而 v1.0.12 只 `sleep(1.2~2.0)` 读**一次**就下结论 → 误判"没生效" → 第二次点击 → 取消。

        所以这里改成：每 `interval` 秒（默认 0.25）读一次，最多 `timeout` 秒（默认 4.0）
        —— **只要读到 active 就立刻算成功**（绝不因为"再确认一下"去点第二下）。

        返回 `(是否翻转, 实际等待秒数, 最后一次读到的状态)`。任何异常只记日志、绝不抛。
        """
        clock = self.make_time()
        try:
            start = float(clock.time())
        except Exception:  # noqa: BLE001
            start = 0.0
        step = max(0.05, float(interval))
        budget = max(step, float(timeout))
        waited = 0.0
        last = "unknown"
        reads = 0
        try:
            while True:
                try:
                    clock.sleep(step)
                except RunAborted:
                    raise
                except Exception:  # noqa: BLE001
                    pass
                waited += step
                reads += 1
                last = self.state_of(kind)
                if last == "active":
                    self.log.debug("%s：第 %d 次轮询读到 active（累计等待 %.2f 秒）→ 立刻判定成功",
                                   kind, reads, waited)
                    return True, waited, last
                if waited >= budget:
                    break
        except RunAborted:
            raise
        except Exception as exc:  # noqa: BLE001
            try:
                self.log.debug("%s：轮询读状态出错（按未翻转处理）：%s", kind, exc)
            except Exception:  # noqa: BLE001
                pass
        try:
            if not start:
                self.log.debug("%s：轮询结束（读了 %d 次，最后一次=%s）", kind, reads, last)
        except Exception:  # noqa: BLE001
            pass
        return False, waited, last

    def _verify_toggle_stable(self, kind: str, name: str, clicks: int) -> bool:
        """★ v1.0.10（P1，用户点名"点赞之后又取消了"）：**过几秒复查状态仍然有效**。

        点完立刻读一次是"已校验"，但真机上偶尔会出现"过一两秒又被自己/页面翻回去"。
        这里再等 3 秒读一次：仍然是激活态 → 记一行 `复查 3 秒后状态仍然有效`；
        翻回未激活 → **停手并记警告**（绝不再点，避免把已经生效的取消掉／或反复横跳）。
        任何异常都吞掉，返回 False（不影响主流程）。
        """
        try:
            self.humanizer.sleep(2.8, 3.2)
        except RunAborted:
            raise
        except Exception:  # noqa: BLE001
            pass
        try:
            res = self.resolver.resolve(kind)
            now_state = res.state if res is not None else "unknown"
            raw = res.raw_e2e_state() if res is not None else ""
            self.log.info("复查 3 秒后%s状态=%s（%s）｜点击 %d 次，未再点击",
                          name, now_state, raw or (res.how if res else "-"), clicks)
            if now_state == "inactive":
                self.log.warning("⚠ %s复查时又变成未激活（可能被页面翻回去了）→ 已停手，"
                                 "不再点击（避免把已生效的取消）", name)
                return False
            if now_state == "active":
                self.log.info("复查 3 秒后状态仍然有效（%s=active，没有取消）", name)
                return True
            return False
        except RunAborted:
            raise
        except Exception as exc:  # noqa: BLE001
            try:
                self.log.debug("复查%s状态失败（不影响）：%s", name, exc)
            except Exception:  # noqa: BLE001
                pass
            return False

    def _click_resolved(self, res: S.ResolvedAction, name: str) -> None:
        """★ v1.0.15（任务 B）：**点赞/收藏只点一次** —— 点击用**元素中心坐标**。

        用户口径：「点击用**元素中心坐标**（`bounding_box` 中心）而不是缓存坐标」。
        旧的 `humanizer.click()` 点的是元素内部 32%~68% 的**随机点**（拟人化），
        它会**再解析一次 locator**；重渲染之后这一步可能落到别的元素上 →
        正好造成"第一次点了个寂寞"。所以这里：
          ① 取 `bounding_box()` 的**中心**（x + w/2, y + h/2）；
          ② 用 `page.mouse.click(x, y)` 点这个坐标（**不再走 locator.click**）；
          ③ 取不到盒子（元素没了/被重渲染掉）→ 记一行警告，**不点**（绝不盲点）。
        """
        try:
            self._page_ops = int(getattr(self, "_page_ops", 0) or 0) + 1
        except Exception:  # noqa: BLE001
            pass
        box = None
        try:
            loc = self.page.locator(res.selector)
            try:
                loc.wait_for(state="visible", timeout=2500)
            except Exception:  # noqa: BLE001
                pass
            box = loc.bounding_box()
        except Exception as exc:  # noqa: BLE001
            self.log.debug("取「%s」按钮的盒子失败（改用兜底点击）：%s", name, exc)
            box = None
        if not box or not box.get("width") or not box.get("height"):
            try:
                x, y = self._center_of(res)
            except Exception:  # noqa: BLE001
                x = y = None
        else:
            x = float(box["x"]) + float(box["width"]) / 2.0
            y = float(box["y"]) + float(box["height"]) / 2.0
        # ★ v1.0.15：**点击用元素中心坐标**（不再靠 locator 内部随机点 —— 重渲染后那一下
        #   可能落到别的元素上）。拿不到坐标（老脚本/老单测的假页面）才退回
        #   `humanizer.click(locator)` 的老办法 —— 保持老脚本可用，真机上永远走中心坐标。
        mouse = getattr(self.page, "mouse", None)
        if x is not None and mouse is not None:
            self._click_missed = False
            self._last_click_xy = (int(round(x)), int(round(y)))
            try:
                mouse.move(x, y, steps=6)
                mouse.click(x, y)
            except Exception as exc:  # noqa: BLE001
                self.log.debug("点「%s」（坐标 %s,%s）失败：%s", name, int(x), int(y), exc)
        else:
            # 兜底（真机上只有"元素盒子取不到"才会走到这里）：
            #   老办法是 locator.click()；这次还要按照调用方的口径明确记一行失败。
            self._last_click_xy = None
            try:
                self.humanizer.click(self.page, self.page.locator(res.selector), label=f"{name}按钮")
                self._click_missed = False
            except Exception as exc:  # noqa: BLE001
                self.log.debug("点击「%s」失败：%s", name, exc)
                self._click_missed = True
        if self._last_click_xy is not None:
            try:
                self.log.debug("已点「%s」按钮的中心坐标：%d,%d（元素在按 P 之后重新解析）",
                               name, int(self._last_click_xy[0]), int(self._last_click_xy[1]))
            except Exception:  # noqa: BLE001
                pass
        elif self._click_missed:
            self.log.warning("点「%s」时元素没有可见盒子（页面可能刚被重渲染）→ **不重复点**", name)

    def _center_of(self, res: S.ResolvedAction):
        """兜底：用 JS 读元素中心的视口坐标（拿不到返回 (None, None)）。"""
        try:
            info = S.eval_js(self.page, _CENTER_JS, res.selector, logger=self.log) or {}
        except Exception:  # noqa: BLE001
            return None, None
        try:
            if info.get("ok"):
                return float(info.get("x")), float(info.get("y"))
        except Exception:  # noqa: BLE001
            pass
        return None, None

    # ==========================================================
    #  ★ v1.0.15（任务 B）：颜色判据（心是否变红 / 星是否变黄）
    # ==========================================================
    def read_toggle_marks(self, kind: str, res: S.ResolvedAction | None = None) -> dict:
        """读"这个按钮现在是什么颜色 + data-e2e-state"（**双判据**，两个都读）。

        ★ v1.0.19（本次）②：颜色判据**改成读按钮内部 svg/path 的 fill / currentColor**
          （走 `READ_TOGGLE_FILL_JS`）—— 老的是读计算样式里的 `color`，
          真机上外层文字颜色是白色 `rgba(255,255,255,0.9)` → 必然误判。
          老 JS 只在"新 JS 读不出任何东西"时兜底（老脚本/老单测的假 DOM 仍可用）。

        返回 `{state, color, fill, e2e, pink, yellow, digged, collected, signals, reads}`：
          · `fill`   = 按钮内部 svg/path 的 fill（`svg.fill`，日志与判据都用它）；
          · `pink`   = 粉红命中（R>200 且 G<150）；
          · `yellow` = 黄命中（R>200 且 G>150 且 B<120）；
          · `e2e`    = `data-e2e-state` 原文；
          · 任何异常都吞掉（返回 unknown），**绝不抛异常**。
        """
        selector = getattr(res, "selector", "") if res is not None else ""
        info: dict = {}
        if selector:
            try:
                raw_info = S.eval_js(self.page, READ_TOGGLE_FILL_JS, selector, logger=self.log)
                info = raw_info if isinstance(raw_info, dict) else {}
            except Exception as exc:  # noqa: BLE001
                self.log.debug("读「%s」颜色失败（按读不出处理）：%s", kind, exc)
                info = {}
        if not info or not info.get("ok"):
            # 兜底：老 JS（老脚本/老单测可能按它路由假实现）
            try:
                raw_old = S.eval_js(self.page, READ_TOGGLE_MARKS_JS, selector, logger=self.log)
                if isinstance(raw_old, dict) and raw_old.get("ok"):
                    info = raw_old
            except Exception:  # noqa: BLE001
                pass
        color = str(info.get("color") or "")
        fill = str(info.get("fill") or info.get("svgFill") or "")
        e2e = str(info.get("e2eState") or "")
        state = str(info.get("state") or "unknown")
        pink = bool(info.get("pink") or info.get("red"))
        yellow = bool(info.get("yellow"))
        digged = bool(info.get("digged"))
        collected = bool(info.get("collected"))
        # ★ v1.0.20（本次③第 3 路判据）：计数（点赞/收藏的数字）—— 点击前后 +1 也算完成。
        #   读不到（老假 DOM / 真机结构变了）→ None，**绝不当成 0**（否则会误判 +1）。
        count = None
        try:
            raw_count = info.get("count")
            if raw_count is not None and str(raw_count) != "":
                count = int(raw_count)
        except Exception:  # noqa: BLE001
            count = None
        count_text = str(info.get("countText") or "")
        # ★ v1.0.19：Python 侧再按**同一套阈值**算一遍 fill（JS 读回来的原文，
        #   这样"粉红/黄"的边界在单测里可以直接断言；两边任一命中即算）
        rgb = parse_fill_rgb(fill) or parse_fill_rgb(color)
        if rgb is not None:
            if is_pink_rgb(*rgb):
                pink = True
            if is_yellow_rgb(*rgb):
                yellow = True
        if state == "unknown" and e2e:
            state = S.classify_e2e_state(kind, e2e)
        # ★ v1.0.23：**命中时把真正的颜色原文带回去**（不要再打按钮里第一个 rgb(0,0,0) 占位）
        pink_fill = str(info.get("pinkColor") or info.get("redColor") or "")
        yellow_fill = str(info.get("yellowColor") or "")
        return {
            "state": state,
            "color": color,
            "fill": fill,
            "pinkFill": pink_fill,
            "yellowFill": yellow_fill,
            "e2e": e2e,
            "pink": pink,
            "red": pink,
            "yellow": yellow,
            "digged": digged,
            "collected": collected,
            "count": count,
            "countText": count_text,
            "want": ("pink" if str(kind) == "like" else "yellow"),
            "signals": list(info.get("signals") or []),
        }

    def color_changed(self, kind: str, marks: dict, base_count=None) -> bool:
        """颜色/e2e/计数判据是否命中：点赞看心变粉红 / 收藏看星变黄（三路任一命中即算）。

        ★ v1.0.19：粉红 = `R>200 且 G<150`；黄 = `R>200 且 G>150 且 B<120`；
          e2e 命中 `video-player-is-digged` / `video-player-is-collected`（`digged`/`collected`）
          也算完成 —— 两者任一命中即算完成。
        ★ v1.0.20（本次③第 3 路）：`base_count`（点击前读到的计数）给了、且当前计数
          **比它大** → 也算完成（真机上 svg.fill 读不出时的兜底判据）。
        """
        if not marks:
            return False
        active = str(marks.get("state")) == "active"
        # ★ v1.0.20：计数 +1（第 3 路判据，先于"颜色"判，日志里四路都会打出来）
        try:
            if base_count is not None and marks.get("count") is not None:
                if int(marks.get("count")) > int(base_count):
                    return True
        except (TypeError, ValueError):
            pass
        if str(kind) == "like":
            if bool(marks.get("pink") or marks.get("red") or marks.get("digged")):
                return True
            # 老兜底：只读到 active（且明确不是"收藏已生效"）也算完成
            return bool(active and not marks.get("collected"))
        return bool(marks.get("yellow") or marks.get("collected") or active)

    # ==========================================================
    #  ★ v1.0.23（本次）：强/弱判据分级 + 三行判读日志
    # ==========================================================
    def count_up(self, marks: dict, base_count=None) -> bool:
        """★ v1.0.23（口径③）：计数比**动作前基线**大 → 算完成（读不到一律 False，绝不当 0）。"""
        try:
            cur = (marks or {}).get("count")
            if base_count is None or cur is None:
                return False
            return int(cur) > int(base_count)
        except (TypeError, ValueError):
            return False

    def strong_hit(self, kind: str, marks: dict, base_count=None) -> bool:
        """★ v1.0.23（口径①）：**强判据**（可信）任一命中 → 判定"已完成"。

        强判据只有三条（其他一律不算）：
          ① 点赞的心变**粉红** ≈#FE2C55（R>200 且 G<150）；
          ② 收藏的星变**黄** ≈#FFC107（R>200 且 G>150 且 B<120）；
          ③ **计数 +1**（与动作前基线比，`base_count`）。
        `data-e2e-state` **不在**这里（它只是弱判据，见 `weak_done`）。
        """
        marks = marks or {}
        if str(kind) == "like":
            if bool(marks.get("pink") or marks.get("red")):
                return True
        else:
            if bool(marks.get("yellow")):
                return True
        return self.count_up(marks, base_count)

    def weak_active(self, kind: str, raw: str) -> bool:
        """★ v1.0.23：这个 `data-e2e-state` 原文是不是在说"已完成"（**弱判据**）。

        真机上除了 `video-player-is-digged` / `video-player-is-collected`，还能见到
        **字面值就是 `active`** 的残留（用户日志原文：`data-e2e-state=active`）——
        这两种都要认（但都**只是弱判据**，不能单独判"已完成"）。
        """
        s = str(raw or "").strip().lower()
        if not s:
            return False
        if s in ("active", "true", "1", "yes", "on", "checked"):
            return True
        return S.classify_e2e_state(kind, s) == "active"

    def weak_done(self, kind: str, marks: dict) -> bool:
        """★ v1.0.23：**弱判据**（仅参考）—— **可见元素**的 data-e2e-state 说已完成。

        命中 `video-player-is-digged` / `video-player-is-collected`（或 `digged`/`collected`）→ True；
        隐藏元素的属性**进不来**（读的时候就只采可见元素，见 `S.read_visible_action_state`）。
        """
        marks = marks or {}
        if bool(marks.get("digged") or marks.get("collected")):
            return True
        return self.weak_active(kind, str(marks.get("e2e") or ""))

    def judge_toggle_state(self, kind: str, marks: dict, base_count=None,
                           visible: dict | None = None) -> dict:
        """★ v1.0.23：按"强/弱判据"给出**决策**（纯函数，不打日志、不点任何东西）。

        返回 `{decision, strong, weak, pink, yellow, fill, pinkFill, yellowFill,
                count, countText, baseCount, countUp, e2e, visible, why}`；
        `decision` ∈ `done`（已完成 → 0 次动作）/ `untrusted`（只有弱判据 → 动手一次）/
                    `not_done`（强弱都没有 → 动手）/ `unreadable`（啥都没读到 → 按配置）。
        """
        marks = marks or {}
        vis = visible or {}
        if not isinstance(vis, dict):
            vis = {}
        pink = bool(marks.get("pink") or marks.get("red"))
        yellow = bool(marks.get("yellow"))
        fill = str(marks.get("fill") or marks.get("color") or "")
        pink_fill = str(marks.get("pinkFill") or (fill if pink else ""))
        yellow_fill = str(marks.get("yellowFill") or (fill if yellow else ""))
        count = marks.get("count")
        up = self.count_up(marks, base_count)
        strong: list = []
        if str(kind) == "like":
            if pink:
                strong.append(f"粉红 fill={pink_fill or fill or '（读到空颜色）'}")
        else:
            if yellow:
                strong.append(f"黄 fill={yellow_fill or fill or '（读到空颜色）'}")
        if up:
            strong.append(f"计数 +1（{base_count}→{count}）")
        weak: list = []
        e2e_raw = str(vis.get("state_raw") or "").strip()
        if self.weak_done(kind, marks) or self.weak_active(kind, e2e_raw):
            weak.append(f"active（{e2e_raw or marks.get('e2e') or '可见元素 data-e2e-state'}）")
        # ★ 隐藏元素里"说已完成"的残留：**只影响日志措辞**（判"不可信" vs 判"未完成"），
        #   **绝不影响动作** —— 两种情况都是"动手一次"，所以口径②（隐藏元素不参与判定）不变。
        for raw in (vis.get("hidden_states") or []):
            if self.weak_active(kind, str(raw)):
                weak.append(f"active（隐藏元素 {raw}，已忽略）")
        readable = bool(
            bool(vis.get("visible"))
            or e2e_raw or fill or (count is not None)
        )
        if strong:
            decision = "done"
        elif weak:
            decision = "untrusted"
        elif readable:
            decision = "not_done"
        else:
            decision = "unreadable"
        return {
            "decision": decision,
            "strong": strong,
            "weak": weak,
            "pink": pink,
            "yellow": yellow,
            "fill": fill,
            "pinkFill": pink_fill,
            "yellowFill": yellow_fill,
            "count": count,
            "countText": str(marks.get("countText") or ""),
            "baseCount": base_count,
            "countUp": up,
            "e2e": e2e_raw or str(marks.get("e2e") or ""),
            "visible": vis,
            "why": "；".join(strong) if strong else ("；".join(weak) if weak else ""),
        }

    def log_state_judge(self, kind: str, name: str, judge: dict) -> None:
        """★ v1.0.23：把用户点名的**三行判读日志**打出来（顺序、措辞都写死）。

        逐字形态（真机日志核对用）：
          ```
          状态判读：可见元素 state=video-player-no-digged｜文案='12'｜位置=(1382,411) 30x72｜已忽略隐藏元素 1 个
          强判据：粉红=否（fill=rgb(0,0,0)）｜黄=否｜计数=12（基线 12，未 +1）
          判定：不可信（仅弱判据 active，颜色与计数均未变）→ 动手一次
          ```
        命中时打**真正的颜色原文**（`pinkFill` / `yellowFill`），不再打按钮里第一个占位色。
        """
        judge = judge or {}
        vis = judge.get("visible") or {}
        try:
            self.log.info(STATE_JUDGE_VISIBLE_LOG, S.visible_state_line(kind, vis))
        except Exception:  # noqa: BLE001
            pass
        fill = str(judge.get("fill") or "")
        if judge.get("pink"):
            pink_txt = f"是（fill={judge.get('pinkFill') or fill or '（读到空颜色）'}）"
        else:
            pink_txt = f"否（fill={fill or '（读不到）'}）"
        if judge.get("yellow"):
            yellow_txt = f"是（fill={judge.get('yellowFill') or fill or '（读到空颜色）'}）"
        else:
            yellow_txt = "否"
        count = judge.get("count")
        base = judge.get("baseCount")
        count_txt = str(judge.get("countText") or count) if count is not None else "（读不到）"
        if base is None:
            tail = "基线（未读）"
        elif count is None:
            tail = f"基线 {base}，读不到"
        elif judge.get("countUp"):
            tail = f"基线 {base}，+1"
        else:
            tail = f"基线 {base}，未 +1"
        try:
            self.log.info(STATE_JUDGE_STRONG_LOG, pink_txt, yellow_txt, count_txt, tail)
        except Exception:  # noqa: BLE001
            pass
        decision = str(judge.get("decision") or "")
        try:
            if decision == "done":
                self.log.info(STATE_JUDGE_DONE_LOG, "；".join(judge.get("strong") or []) or "-")
            elif decision == "untrusted":
                self.log.info(STATE_JUDGE_UNTRUSTED_LOG)
                self.log.warning(STATE_JUDGE_UNTRUSTED_ALSO)
            elif decision == "unreadable":
                self.log.info(STATE_JUDGE_UNREADABLE_LOG)
            else:
                self.log.info(STATE_JUDGE_NOT_DONE_LOG)
        except Exception:  # noqa: BLE001
            pass

    def judge_before_action(self, kind: str, name: str, res=None,
                            base_count=None) -> dict:
        """★ v1.0.23：**动作之前**判一次（可见性优先 + 强弱判据），并打三行日志。

        读两样东西：
          ① `read_toggle_marks()` —— 颜色（强）/计数（强）/可见元素的 e2e-state（弱）；
          ② `S.read_visible_action_state()` —— 只采**可见**元素，统计被忽略的隐藏元素个数。
        返回 `judge_toggle_state()` 的结果，外加 `base_count`（= **动作前的基线计数**，
        动作后再读一次比对 +1）。**只读，绝不点击/按键**；任何异常都吞掉。
        """
        marks: dict = {}
        try:
            marks = self.read_toggle_marks(kind, res)
        except Exception as exc:  # noqa: BLE001
            self.log.debug("%s：动作前读颜色/计数失败（按读不到处理）：%s", name, exc)
            marks = {}
        vis: dict = {}
        try:
            vis = S.read_visible_action_state(self.page, kind,
                                              str(getattr(res, "selector", "") or ""),
                                              logger=self.log)
        except Exception as exc:  # noqa: BLE001
            self.log.debug("%s：动作前读可见元素失败（按读不到处理）：%s", name, exc)
            vis = {}
        base = marks.get("count") if base_count is None else base_count
        judge = self.judge_toggle_state(kind, marks, base_count=base, visible=vis)
        judge["base_count"] = base
        try:
            self.log_judge(kind, marks, base)
        except Exception:  # noqa: BLE001
            pass
        try:
            self.log_state_judge(kind, name, judge)
        except Exception:  # noqa: BLE001
            pass
        return judge

    # ==========================================================
    #  ★ v1.0.19（本次）②：点 1 次 → 等 5 秒验证 → 失败才用快捷键（各只按 1 次）
    # ==========================================================
    def toggle_confirm_seconds(self) -> float:
        """确认时长（`actions.toggle_confirm_seconds`，默认 5.0 秒；写坏 → 5.0）。"""
        acts = getattr(self.cfg, "actions", self.cfg)
        fn = getattr(acts, "toggle_confirm_seconds_value", None)
        if callable(fn):
            try:
                return max(0.1, float(fn() or DEFAULT_TOGGLE_CONFIRM_SECONDS))
            except Exception:  # noqa: BLE001
                return DEFAULT_TOGGLE_CONFIRM_SECONDS
        try:
            v = float(getattr(acts, "toggle_confirm_seconds", DEFAULT_TOGGLE_CONFIRM_SECONDS) or 0)
        except (TypeError, ValueError):
            v = DEFAULT_TOGGLE_CONFIRM_SECONDS
        return v if v > 0 else DEFAULT_TOGGLE_CONFIRM_SECONDS

    def hotkey_of(self, kind: str) -> str:
        """这个动作失败后该按的快捷键（点赞 z / 收藏 c；`actions.*_hotkey` 可改）。"""
        acts = getattr(self.cfg, "actions", self.cfg)
        is_like = str(kind) == "like"
        fn = getattr(acts, "like_hotkey_value" if is_like else "collect_hotkey_value", None)
        default = DEFAULT_LIKE_HOTKEY if is_like else DEFAULT_COLLECT_HOTKEY
        if callable(fn):
            try:
                got = str(fn() or default).strip().lower()
                return got or default
            except Exception:  # noqa: BLE001
                return default
        try:
            got = str(getattr(acts, "like_hotkey" if is_like else "collect_hotkey",
                              default) or "").strip().lower()
        except Exception:  # noqa: BLE001
            got = ""
        return got or default

    def _sleep_confirm(self, secs: float) -> None:
        """确认期间的 0.3 秒小睡 —— **可中断**（"停止运行"立刻抛 RunAborted）。"""
        try:
            self.humanizer.sleep(float(secs), float(secs))
            return
        except RunAborted:
            raise
        except Exception:  # noqa: BLE001
            pass
        try:
            time.sleep(max(0.0, float(secs)))
        except Exception:  # noqa: BLE001
            pass

    def confirm_toggle(self, kind: str, name: str, res: S.ResolvedAction | None = None,
                       seconds: float | None = None,
                       interval: float = TOGGLE_CONFIRM_INTERVAL,
                       base_count=None) -> dict:
        """★ v1.0.19：点完**在确认时长内多次采样**（每 0.3 秒一次），返回是否确认成功。

        用户口径：「花 5 秒确认状态（`actions.toggle_confirm_seconds`，在其中多次采样，
        例如每 0.3 秒读一次）」。**只读不点**（绝不在这里按快捷键 / 点第二次）。

        ★ v1.0.20：多一个 `base_count` —— 点击**前**读到的计数；给了就多一路判据
          "计数 +1 也算完成"。
        ★ v1.0.23：判据改成 `strong_hit()` —— **只看强判据**（粉红/黄/计数 +1）；
          `data-e2e-state` 只是弱判据，**不再**单独用来判"确认成功"（它就是这次 bug 的来源）。
          返回里带 `base_count`，供"动作后比对"的日志用。

        返回 `{ok, waited, reads, marks, why, base_count}`；`ok=True` = 期间读到过
        "粉红/黄"，或计数相对 `base_count` 增加了。
        """
        total = self.toggle_confirm_seconds() if seconds is None else max(0.0, float(seconds))
        step = max(0.05, float(interval))
        clock = self.make_time()
        try:
            start = float(clock.time())
        except Exception:  # noqa: BLE001
            start = 0.0
        reads = 0
        last: dict = {}
        # ★ v1.0.23（**真机实测逼出来的护栏**）：只靠"计数 +1"判完成时，必须确认
        #   **页面还是同一个作品** —— 真机在"横向动作栏"版式上会自动切到下一个作品，
        #   那一栏的数字随之变成**别的作品**的计数（实测 993 → 2429 这种暴涨），
        #   于是"其实什么都没做"被误判成"计数 +1 = 完成"。所以：
        #   ① 只有"颜色"这一路命中时才无条件算数（颜色不会跨作品串）；
        #   ② **纯计数命中**时，作品 id 必须与动作前一致，否则判不可信、不算完成。
        try:
            base_work = str(self.target_work_id() or "") or ""
        except Exception:  # noqa: BLE001
            base_work = ""
        # 保险丝：即使时钟不可用（一直读回同一个数）也**最多采样这么多次**就收手
        max_reads = max(1, int((max(0.0, total) / step) + 8))
        while True:
            marks = self.read_toggle_marks(kind, res)
            reads += 1
            last = marks
            if self.strong_hit(kind, marks, base_count):
                color_hit = bool(marks.get("pink") or marks.get("yellow"))
                if color_hit or not base_work:
                    return {"ok": True, "waited": max(0.0, self._now(clock) - start),
                            "reads": reads, "marks": marks, "base_count": base_count,
                            "why": "确认到已完成状态（强判据命中）"}
                try:
                    cur_work = str(self.current_work_id() or "")
                except Exception:  # noqa: BLE001
                    cur_work = ""
                if not cur_work or cur_work == base_work:
                    return {"ok": True, "waited": max(0.0, self._now(clock) - start),
                            "reads": reads, "marks": marks, "base_count": base_count,
                            "why": "确认到已完成状态（强判据命中：计数 +1）"}
                try:
                    self.log.warning(
                        "计数看起来 +1，但页面已经切到别的作品（%s → %s）→ **计数不可信**，"
                        "不据此判完成", base_work, cur_work)
                except Exception:  # noqa: BLE001
                    pass
                return {"ok": False, "waited": max(0.0, self._now(clock) - start),
                        "reads": reads, "marks": marks, "base_count": base_count,
                        "why": f"页面已切到别的作品（{base_work}→{cur_work}），计数 +1 不可信"}
            waited = max(0.0, self._now(clock) - start)
            left = total - waited
            if left <= 0 or reads >= max_reads:
                break
            self._sleep_confirm(min(step, left))
        return {"ok": False, "waited": max(0.0, self._now(clock) - start), "reads": reads,
                "marks": last, "base_count": base_count,
                "why": f"{total:.1f} 秒内没读到粉红/黄/计数 +1（强判据均未命中）"}

    def press_hotkey(self, kind: str, name: str = "") -> bool:
        """★ v1.0.19：按一次快捷键（点赞 z / 收藏 c）—— **永远只按一次**。

        只在"点 1 次 + 5 秒确认都没成功"之后调用，且调用方**已经确认当前不是已完成状态**
        （防止把已生效的取消）。任何异常都只记日志、返回 False。
        """
        key = self.hotkey_of(kind)
        kb = None
        try:
            kb = getattr(self.page, "keyboard", None)
        except Exception:  # noqa: BLE001
            kb = None
        if kb is None:
            self.log.debug("%s：页面没有 keyboard（假页面）→ 快捷键按不了，按失败处理", name or kind)
            return False
        try:
            kb.press(key)
        except RunAborted:
            raise
        except Exception as exc:  # noqa: BLE001
            self.log.warning("%s：按快捷键「%s」失败：%s", name or kind, key, exc)
            return False
        self._touch_page_op(f"按快捷键 {key}")
        try:
            self.log.info(HOTKEY_PRESS_LOG, name or kind, key)
        except Exception:  # noqa: BLE001
            pass
        return True

    def log_judge(self, kind: str, marks: dict, base_count=None) -> None:
        """★ v1.0.19：把颜色的**原始数值**打进日志（用户点名要能在真机日志里核对）。

        ★ v1.0.20（本次③）：**四路判据的值都打出来** ——
          · `data-e2e-state` 原文；
          · svg 的 computed color/fill（`svg.fill=`）；
          · 计数（当前 / 点击前，+1 也算完成）；
          · 颜色阈值命中情况（粉红 / 黄）。
        """
        try:
            fill = str((marks or {}).get("fill") or (marks or {}).get("color") or "（空）")
            e2e = str((marks or {}).get("e2e") or "（无）")
            count = (marks or {}).get("count")
            count_text = str((marks or {}).get("countText") or "（读不到）")
            base_txt = "（未读）" if base_count is None else str(base_count)
            if str(kind) == "like":
                hit = bool((marks or {}).get("pink") or (marks or {}).get("digged"))
                word = "粉红，命中" if hit else "没到粉红"
                self.log.info(LIKE_JUDGE_LOG, fill, word, e2e)
            else:
                hit = bool((marks or {}).get("yellow") or (marks or {}).get("collected"))
                word = "黄，命中" if hit else "没到黄"
                self.log.info(COLLECT_JUDGE_LOG, fill, word, e2e)
            # 四路判据逐条打（单测按这段文字断言，真机日志也能直接核对）
            self.log.info(
                "%s四路判据：①e2e-state=%s｜②color/fill=%s（%s）｜③计数=%s（点击前 %s）｜④阈值命中=%s",
                ("点赞" if str(kind) == "like" else "收藏"), e2e, fill, word,
                count_text if count is not None else "（读不到）", base_txt,
                "是" if hit else "否",
            )
        except Exception:  # noqa: BLE001
            pass

    def verify_toggle_color(self, kind: str, name: str, res: S.ResolvedAction | None = None,
                            samples: tuple = TOGGLE_COLOR_SAMPLES) -> dict:
        """★ v1.0.15：点完**立刻**读颜色/状态，并在 0.3/0.8/1.5 秒各读一次。

        用户口径：「点击后**立刻**读颜色/状态（并在 0.3/0.8/1.5 秒各读一次，取"是否曾变红/
        变黄"，避免瞬时抖动误判）」。

        返回 `{ok, color, state, e2e, red, yellow, reads, last}`；`ok=True` = **曾经**变红/变黄。
        绝不重试点击（本函数只读不点）。
        """
        out = {"ok": False, "color": "", "state": "unknown", "e2e": "", "red": False,
               "yellow": False, "reads": 0, "last": None, "want": ("red" if kind == "like" else "yellow")}
        first = self.read_toggle_marks(kind, res)
        out["reads"] = 1
        out["last"] = first
        if self.color_changed(kind, first):
            out.update({"ok": True, "color": first.get("color") or "", "state": first.get("state"),
                        "e2e": first.get("e2e") or "", "red": bool(first.get("red")),
                        "yellow": bool(first.get("yellow"))})
            return out
        seen = [first]
        for sec in samples:
            try:
                self.humanizer.sleep(float(sec), float(sec))
            except RunAborted:
                raise
            except Exception:  # noqa: BLE001
                try:
                    time.sleep(float(sec))
                except Exception:  # noqa: BLE001
                    pass
            marks = self.read_toggle_marks(kind, res)
            out["reads"] += 1
            out["last"] = marks
            seen.append(marks)
            if self.color_changed(kind, marks):
                out.update({"ok": True, "color": marks.get("color") or "",
                            "state": marks.get("state"), "e2e": marks.get("e2e") or "",
                            "red": bool(marks.get("red")), "yellow": bool(marks.get("yellow"))})
                return out
        last = seen[-1]
        out.update({"color": last.get("color") or "", "state": last.get("state"),
                    "e2e": last.get("e2e") or "", "red": bool(last.get("red")),
                    "yellow": bool(last.get("yellow"))})
        return out

    def detect_like_limit_text(self) -> list:
        """★ v1.0.15（任务 C）：页面上有没有"点赞/收藏被限制"的**提示层文案**。

        只认**小面积、可见**的弹层/提示（`LIKE_LIMIT_JS`），**绝不整页搜正文** ——
        普通正文里出现"限制"两个字不算（用户点名："普通正文出现'限制'二字 → 不误判"）。
        返回命中的文案列表（没有则空列表）。
        """
        try:
            raw_info = S.eval_js(self.page, LIKE_LIMIT_JS, logger=self.log)
        except Exception:  # noqa: BLE001
            return []
        info = raw_info if isinstance(raw_info, dict) else {}
        if not isinstance(info, dict) or not info.get("hit"):
            return []
        texts = [str(t) for t in (info.get("texts") or []) if str(t).strip()]
        if texts:
            try:
                self.log.warning(LIKE_LIMIT_HIT_TEXT, "；".join(texts[:3]))
            except Exception:  # noqa: BLE001
                pass
        return texts

    def ensure_playing(self, kind: str = "like") -> dict:
        """★ v1.0.15（任务 B/②）：点赞/收藏前**确认视频正在播放**（用户要求）。

        「点赞前确认**视频正在播放**（`video.paused == false`；若 paused 就点一次播放或按键让它播放，
        再点赞），并确认**当前是目标作品**（作品 id 门控）；日志写 `点赞前：视频在播放=True/False`。」

        返回 `{playing, before, after, played, why}`；**任何失败都只记日志**（不阻断点赞）。
        """
        out = {"playing": False, "before": None, "after": None, "played": False, "why": ""}
        st = self.playback_state()
        if not st or not st.get("hasVideo"):
            out["why"] = "页面上没有 video 元素（图文作品）→ 不做播放确认"
            try:
                self.log.info(PLAYING_BEFORE_LIKE_TEXT, "无视频（图文作品）")
            except Exception:  # noqa: BLE001
                pass
            return out
        paused = bool(st.get("paused"))
        out["before"] = paused
        if not paused:
            out["playing"] = True
            out["why"] = "视频本来就在播放"
        else:
            # paused 就**只让它播起来**（点一次播放 / JS play），**绝不按空格**（用户老约束）
            try:
                self.log.info(PLAYING_RESUME_TEXT, "调用 video.play()（不点视频画面、不按空格）")
            except Exception:  # noqa: BLE001
                pass
            try:
                info = S.eval_js(self.page, S.PLAY_VIDEO_JS, {"mute": True}, logger=self.log) or {}
                out["played"] = bool(info.get("ok"))
            except Exception as exc:  # noqa: BLE001
                out["played"] = False
                out["why"] = f"让它播放失败：{exc}"
            try:
                self.humanizer.sleep(0.4, 0.8)
            except RunAborted:
                raise
            except Exception:  # noqa: BLE001
                pass
            st2 = self.playback_state() or {}
            out["after"] = bool(st2.get("paused"))
            out["playing"] = bool(st2.get("hasVideo")) and not bool(st2.get("paused"))
            if not out["why"]:
                out["why"] = "已让它播起来" if out["playing"] else "让它播放后仍然是暂停的"
        try:
            self.log.info(PLAYING_BEFORE_LIKE_TEXT, "True" if out["playing"] else "False")
        except Exception:  # noqa: BLE001
            pass
        # ★ v1.0.22（口径 C）：再多打一行「当前时间 / 总长」——用户点名要能在真机日志里核对
        #   `前置：视频在播放=True｜当前时间 3.2s / 总长 18.4s`。
        try:
            st3 = self.playback_state() or st or {}
            cur = float(st3.get("currentTime") or 0.0)
            dur = float(st3.get("duration") or 0.0)
            self.log.info(PLAYING_PROGRESS_LOG, "True" if out["playing"] else "False", cur, dur)
        except RunAborted:
            raise
        except Exception as exc:  # noqa: BLE001
            try:
                self.log.debug("前置：读视频进度失败（忽略）：%s", exc)
            except Exception:  # noqa: BLE001
                pass
        return out

    def _center_of_old(self, res: S.ResolvedAction, name: str) -> None:
        try:
            self.humanizer.click(self.page, self.page.locator(res.selector), label=f"{name}按钮")
        except Exception as exc:  # noqa: BLE001
            self.log.debug("点击「%s」失败：%s", name, exc)

    def _confirm_collect_panel(self) -> None:
        """收藏有时会弹出「选择收藏夹」面板，是的话就选第一个（通常是默认收藏夹）。"""
        from .interrupt import page_sleep, wait_for_interruptible

        try:
            page_sleep(self.page, 0.8, self._stop_token())
            panel = None
            for hint in S.COLLECT_PANEL_HINTS:
                try:
                    loc = self.page.get_by_text(hint, exact=False).first
                    if wait_for_interruptible(
                        self.page, loc, timeout=1200, stop_token=self._stop_token(),
                        label=f"收藏夹提示「{hint}」",
                    ):
                        panel = hint
                        break
                except Exception:  # noqa: BLE001
                    panel = None
            if not panel:
                return
            self.log.info("出现了收藏夹面板（%s），选择第一个收藏夹", panel)
            loc, sel = S.first_visible(self.page, S.COLLECT_PANEL_ITEM_SELECTORS, timeout=1500)
            if loc is not None:
                self.humanizer.click(self.page, loc, label=f"收藏夹({sel})")
                self.humanizer.sleep(0.8, 1.4)
        except Exception as exc:  # noqa: BLE001
            self.log.debug("处理收藏夹面板时出错（忽略）：%s", exc)

    # ==========================================================
    #  评论
    # ==========================================================
    def _tidy_pages(self) -> None:
        """★ 保持"一个窗口一个页面"：把站点新开的多余标签页（about:blank、弹窗）关掉。

        每个动作开始前都会调一次 —— 只在"每个作品开始时"收敛是不够的，
        抖音在动作过程中也会另开标签页，于是窗口里就堆出好几个页面。
        """
        try:
            pages = list(self.context.pages)
        except Exception:  # noqa: BLE001
            return
        cur = self.page
        keep = []
        for p in list(getattr(self, "keep_pages", []) or []):
            try:
                if p is not None and not p.is_closed():
                    keep.append(p)
            except Exception:  # noqa: BLE001
                continue
        for p in pages:
            if p is cur or any(p is k for k in keep):
                continue
            try:
                if not p.is_closed():
                    p.close()
                    self.log.debug("已关掉多余标签页（保持一窗一页）")
            except Exception:  # noqa: BLE001
                pass
        # 若当前页面自己变成了空白页，而窗口里另有抖音页，就换回去
        try:
            if (cur.url or "") in ("", "about:blank"):
                for p in pages:
                    try:
                        if p is cur or p.is_closed():
                            continue
                        if "douyin.com" in (p.url or ""):
                            self.page = p
                            self.log.debug("当前标签是空白页，已切回抖音页")
                            break
                    except Exception:  # noqa: BLE001
                        continue
        except Exception:  # noqa: BLE001
            pass

    def do_comment(self, text: str, force: bool = False) -> ActionResult:
        """发评论。force=True 表示"用户明确要求再评论一次"：
        跳过"已经评论过"的判断，也跳过"这次运行已验证过就不评"的限制。
        """
        if not text:
            return ActionResult("comment", FAILED, "没有可用的评论内容")
        self._tidy_pages()
        # ★ v1.5.2：评论之前也先关掉弹窗（评论输入框最容易被浮层挡住）
        self._dismiss_popups()
        # ★ v1.5.5（任务 20）：评论**前**也查一次验证码弹窗
        #   （有时是上一个动作/上一次评论把它弹出来的，这时候不能硬发评论）
        # ★ v1.5.7：命中后**不立刻关页面**，先停下来等你在浏览器里手动过验证（默认 120 秒）
        pre_captcha = self.check_captcha()
        if pre_captcha:
            passed, note = self.handle_captcha(pre_captcha, "评论前")
            if not passed:
                return ActionResult("comment", FAILED, f"评论前发现验证码：{note}")
            # 你过了验证 → 撤销"本次不再评论"的限制，继续把这条评论发出去
            self._verify_blocked = False
            self.log.info("评论前的验证码已通过 → 继续把这条评论发出去：%s", text)
        # ★ v1.5.3：评论前再确保一次静音
        try:
            acts = getattr(self.cfg, "actions", self.cfg)
            if bool(getattr(acts, "mute_by_default", True)):
                mute_video(self.page, self.log)
        except Exception:  # noqa: BLE001
            pass
        if self._verify_blocked and not force:
            return ActionResult(
                "comment",
                FAILED,
                "本次运行已经触发过抖音的短信验证，为避免反复触发风控，后面的评论都跳过了（点赞收藏不受影响）",
            )

        opened = self._ensure_comment_input()
        if opened is None:
            self._dump_comment_panel("input-not-found")
            # ★ v1.0.20（本次④）：三回合都没打开 → 用户点名的逐字失败话术，**不影响后续作品**
            if bool(getattr(self, "_comment_open_failed", False)):
                return ActionResult(
                    "comment", FAILED,
                    f"{S.COMMENT_ROUNDS_FAIL_TEXT}（第 1 回合点评论入口 / 第 2 回合按 X / "
                    f"第 3 回合再点入口或竖排评论图标都没打开）→ 本条评论记失败，继续下一个作品",
                )
            return ActionResult(
                "comment",
                FAILED,
                "没找到评论输入框（注释区已打开但输入框没渲染出来；选择器可能失效）；"
                "已把评论区现场结构存到 debug/ 里，发我即可定位",
            )

        # 先看看自己是不是已经评论过了（用户要求"再评论一次"时不看这条）
        commented, why = self.check_commented()
        if commented is True and not force:
            return ActionResult("comment", SKIPPED_DONE, f"检测到你已经评论过这个作品（{why}）")
        if commented is True and force:
            self.log.info("检测到你之前评论过（%s），但用户要求再评论一次 → 继续发", why)
        if commented is None and self.cfg.actions.unknown_state_policy != "click":
            self.log.warning("%s，仍会继续评论（评论重复的危害小于误取消点赞）", why)

        self.log.info("准备评论：%s", text)
        typed_ok = False
        got_text = ""
        # ★ 关键：最多试 3 次，每次都确认"文字真的进到输入框里了"再往下走。
        #   （搜索进去的作品页布局不同，输入框有时会没拿到焦点，这时点发送键等于白发）
        for attempt in range(1, 4):
            try:
                try:
                    opened.click()
                    self.page.keyboard.press("Control+A")
                    self.page.keyboard.press("Delete")
                    self.humanizer.sleep(0.3, 0.7)
                except Exception:  # noqa: BLE001
                    pass
                self.humanizer.type_text(self.page, opened, text)
            except Exception as exc:  # noqa: BLE001
                if attempt >= 3:
                    return ActionResult("comment", FAILED, f"输入评论内容失败：{exc}")
                self.humanizer.sleep(0.6, 1.0)
                opened = self._ensure_comment_input() or opened
                continue

            self.humanizer.sleep(0.5, 0.9)
            try:
                info = S.eval_js(self.page, S.READ_COMMENT_INPUT_TEXT_JS, logger=self.log) or {}
            except Exception:  # noqa: BLE001
                info = {}
            got_text = str(info.get("text") or "")
            if got_text and (text[:6] in got_text or len(got_text) >= len(text) * 0.6):
                self.log.info("评论已输入到输入框（%d 字，位置 y=%s）", len(got_text), info.get("y"))
                typed_ok = True
                break
            self.log.warning(
                "第 %d 次输入没进到输入框（框里现在有 %d 个字），重新找输入框再试",
                attempt, len(got_text),
            )
            opened = self._ensure_comment_input() or opened
            self.humanizer.sleep(0.8, 1.4)

        if not typed_ok:
            self._dump_comment_panel("typed-but-empty")
            return ActionResult(
                "comment",
                FAILED,
                "评论内容没能输进输入框（换了 3 次都没拿到焦点），这次不发以免发出去空评论；"
                "已把评论区现场结构存到 debug/ 里",
            )

        self.humanizer.sleep(0.6, 1.2)
        send_ok = False
        send_sel = ""
        for send_try in range(1, 3):
            send_loc, send_sel = self._find_send_button(opened)
            if send_loc is None:
                break
            try:
                try:  # 先把发送键滚进可视区，免得点到视口外的旧布局上
                    send_loc.scroll_into_view_if_needed(timeout=1500)
                except Exception:  # noqa: BLE001
                    pass
                try:
                    box = send_loc.bounding_box()
                except Exception:  # noqa: BLE001
                    box = None
                if box and (box.get("y", 0) < 0 or box.get("y", 0) > 2000):
                    self.log.warning("发送键在可视区外（y=%s），先滚动再点", box.get("y"))
                self.log.info("点发送键：%s（位置=%s，第 %d 次）", send_sel, box, send_try)
                self.humanizer.click(self.page, send_loc, label=f"发送({send_sel})")
                send_ok = True
                # ★ 点完立刻看一眼"落点上到底是哪个元素、输入框清空了没有"：
                #   落点是 <span>/<button> 说明点对了；落点还是外层 div 或评论框没反应，
                #   日志里一眼就能看出来（不用再靠截图猜）。
                try:
                    probe = S.eval_js(self.page, S.PROBE_CLICK_POINT_JS, {
                        "x": int((box or {}).get("x", 0) + (box or {}).get("width", 0) / 2),
                        "y": int((box or {}).get("y", 0) + (box or {}).get("height", 0) / 2),
                    }, logger=self.log) or {}
                    self.log.info(
                        "发送键落点自检：落点元素=%s｜输入框已清空=%s｜输入框里还剩=%r",
                        probe.get("at"), probe.get("inputEmpty"), (probe.get("inputText") or "")[:20],
                    )
                except Exception as exc:  # noqa: BLE001
                    self.log.debug("发送键落点自检失败（不影响）：%s", exc)
            except Exception as exc:  # noqa: BLE001
                self.log.warning("点发送键失败：%s", exc)
            if send_ok:
                break
        if not send_ok:
            # ★ 兜底：评论框换行变高时发送键可能被挤到别处找不到 ——
            #   抖音评论框本来就支持**按回车发送**，直接敲回车试试。
            self.log.warning("没找到发送键，改用「按回车发送」兜底…")
            try:
                opened.click()
                self.humanizer.sleep(0.3, 0.6)
                self.page.keyboard.press("Enter")
                send_ok = True
                send_sel = "Enter键"
            except Exception as exc:  # noqa: BLE001
                self.log.warning("按回车也失败：%s", exc)
        if not send_ok:
            self._dump_comment_panel("send-not-found")
            return ActionResult(
                "comment",
                FAILED,
                "没找到「发送」按钮（评论内容已经打进输入框但没发出去）；已把评论区结构存到 debug/ 里，发我即可定位",
            )

        self.humanizer.sleep(1.2, 2.0)

        # 真验证：等评论真的出现在列表里；中途若弹出短信验证会被识别出来
        ok, detail = self._verify_comment_posted(text)
        if not ok and not detail.startswith("VERIFY:") and got_text:
            # 输入框里还有我们的评论 → 再补点一次发送（布局切换时第一次点击可能落空）
            self.log.warning("第一次发送后没在评论区看到，补点一次发送键…")
            try:
                loc2, sel2 = self._find_send_button(opened)
                if loc2 is not None:
                    try:
                        loc2.scroll_into_view_if_needed(timeout=1500)
                    except Exception:  # noqa: BLE001
                        pass
                    self.humanizer.click(self.page, loc2, label=f"发送2({sel2})")
                    ok, detail = self._verify_comment_posted(text, tries=6)
            except Exception as exc:  # noqa: BLE001
                self.log.debug("补点发送失败：%s", exc)
        if ok:
            self._notify_comment_posted()      # ★ v1.5.5：评论成功 → 自动清掉「需要验证码」提醒
            return ActionResult("comment", DONE, detail)
        if detail.startswith("VERIFY:"):
            dialog = detail.split(":", 1)[1]
            # ★ v1.5.5（任务 20）：点发送后弹出验证码 → 先确认一次特征
            # ★ v1.5.7：确认是验证码弹层 → **立刻打标记 + 停在这一页等你手动过验证**
            #   （你过了验证就自动清掉标记并继续；等满 120 秒没过才关页面 + 中止该账号）
            hit = detect_captcha(self.page, self.log)
            if hit:
                passed, note = self.handle_captcha(hit, "评论发送后")
                if passed:
                    ok2, note2 = self._verify_comment_posted(text, tries=3)
                    if ok2:
                        self._notify_comment_posted()
                        return ActionResult("comment", DONE, f"{note}；{note2}")
                    return ActionResult("comment", FAILED, f"{note}；但评论还没在列表里看到：{note2}")
                return ActionResult("comment", FAILED, note)
            # 不是验证码弹层（是「短信验证/身份验证」那种）→ 走原来的等人工验证流程
            self._report_captcha(dialog, "评论发送后")
            ok2, note = self._wait_user_verify(dialog, text, send_sel)
            if ok2:
                self._notify_comment_posted()
            return ActionResult("comment", DONE if ok2 else FAILED, note)
        if self._toast_published():
            return ActionResult("comment", DONE, f"页面提示「已发布」（列表还没刷新出来）：{text}")
        if self._input_is_empty():
            return ActionResult("comment", DONE, f"输入框已清空，但列表里还没刷出来（可能审核中）：{text}")
        self._dump_comment_panel("send-failed")
        return ActionResult(
            "comment",
            FAILED,
            f"点了发送但没确认成功（发送键={send_sel}）；已把评论区结构存到 debug/ 里，发我即可定位",
        )

    # ---------- 风控弹窗 ----------
    def _wait_user_verify(self, dialog: str, text: str, send_sel: str) -> tuple[bool, str]:
        """遇到短信/身份验证弹窗：**停下来等你手动完成**，完成后自动把评论发出去。

        返回 (评论最终有没有发出去, 说明)。
        """
        wait = float(getattr(self.cfg.actions, "verify_wait_seconds", 120) or 0)
        # ★ 强制把浏览器窗口拉到最前 + 闪任务栏，提醒用户来输验证码
        force_attention(self.page, self.log)
        alert = getattr(self, "on_verify_alert", None)
        if alert is not None:
            try:
                alert(f"抖音要求身份验证（{dialog}），已把浏览器窗口拉到最前面，请手动完成验证（最多等 {wait:.0f} 秒）")
            except Exception:  # noqa: BLE001
                pass
        if wait <= 0:
            self._dismiss_verify_dialog()
            self._verify_blocked = True
            return False, f"抖音要求身份验证（{dialog}），按配置（verify_wait_seconds=0）直接跳过评论"

        self.log.warning("=" * 60)
        self.log.warning("抖音要求身份验证：%s", dialog)
        self.log.warning("请在浏览器窗口里完成验证（最多等你 %.0f 秒）", wait)
        self.log.warning("验证完成后程序会自动把这条评论发出去；不想验证就关掉那个弹窗")
        self.log.warning("=" * 60)

        deadline = time.time() + wait
        while time.time() < deadline:
            self.humanizer.sleep(2.0, 3.0)
            if self._quick_verify_dialog() is None:
                self.log.info("验证弹窗已消失，检查评论有没有发出去…")
                break
        else:
            self._dump_comment_panel("verify-timeout")
            self._dismiss_verify_dialog()
            self._verify_blocked = True
            return False, f"等了 {wait:.0f} 秒没等到你完成验证，这次跳过评论（点赞收藏不受影响）"

        # 弹窗消失：评论可能已经发出，也可能还需要再点一次发送
        ok, _ = self._verify_comment_posted(text, tries=3)
        if ok:
            return True, f"你完成验证后，评论已经发出去了：{text}"

        self.log.info("评论还没出现，再点一次发送键…")
        try:
            self.humanizer.click(self.page, self.page.locator(send_sel), label=f"发送({send_sel})")
        except Exception as exc:  # noqa: BLE001
            self.log.debug("再点发送键失败：%s", exc)
        ok, detail = self._verify_comment_posted(text, tries=5)
        if ok:
            return True, detail
        self._verify_blocked = True
        return False, f"验证之后评论仍然没发出去（{detail or '没在评论区看到'}），本次跳过评论"

    def _wait_for_verify_dialog(self, tries: int = 4) -> str | None:
        """等一等看有没有弹出短信/身份验证弹窗（点发送后 1~5 秒内可能出现）。"""
        for _ in range(tries):
            self.humanizer.sleep(0.8, 1.2)
            try:
                info = S.eval_js(self.page, S.FIND_VERIFY_DIALOG_JS, logger=self.log) or {}
            except Exception:  # noqa: BLE001
                continue
            if info.get("found"):
                return info.get("text") or "身份验证"
        return None

    def _dismiss_verify_dialog(self) -> None:
        """把验证弹窗关掉，免得挡住后面的操作。"""
        for sel in S.VERIFY_DIALOG_CANCEL_SELECTORS:
            try:
                loc = self.page.locator(sel).first
                from .interrupt import wait_for_interruptible

                if not wait_for_interruptible(
                    self.page, loc, timeout=800, stop_token=self._stop_token(), label="验证弹窗取消按钮"
                ):
                    continue
                loc.click()
                self.log.info("已点「取消」关掉验证弹窗")
                self.humanizer.sleep(0.5, 1.0)
                return
            except Exception:  # noqa: BLE001
                continue
        try:
            self.page.keyboard.press("Escape")
            self.log.info("已按 Esc 尝试关掉验证弹窗")
        except Exception:  # noqa: BLE001
            pass

    # ---------- 评论验证 ----------
    def _verify_comment_posted(self, text: str, tries: int = 10):
        """反复确认评论列表里真的出现了我们发的这条。

        额外好处：列表里这条评论的作者名，就是我们自己账号的昵称 ——
        这也顺便解决了「拿不到本账号昵称」的问题。

        如果中途冒出短信/身份验证弹窗，会返回 (False, "VERIFY:弹窗文案")，
        由调用方决定怎么处理。
        """
        for i in range(tries):
            self.humanizer.sleep(1.0, 1.6)
            dialog = self._quick_verify_dialog()
            if dialog:
                return False, f"VERIFY:{dialog}"
            items = self._read_comment_authors()
            for item in items:
                if text and text in (item.get("text") or ""):
                    author = (item.get("author") or "").strip()
                    if author and not self._nickname:
                        self._nickname = author
                    return True, f"评论区已确认出现这条评论（作者：{author or '本账号'}）：{text}"
            # ★ 读不到评论区条目时，把"到底读到了什么"打进日志：
            #   以前这里静默返回，日志里只看到"没在评论区看到"，查不出是
            #   "评论真没发出去"还是"评论列表的结构变了、选择器读不到"。
            if i in (0, tries - 2):
                self.log.info(
                    "评论核对第 %d/%d 次：读到评论区条目 %d 条%s（找的是：%s）",
                    i + 1, tries, len(items),
                    ("，第一条前 40 字：" + (items[0].get("text") or "")[:40]) if items else "（读不到条目，可能评论列表结构变了）",
                    text,
                )
        return False, ""

    def _quick_verify_dialog(self) -> str | None:
        """查一下有没有短信/身份验证弹窗（不等待）。"""
        try:
            info = S.eval_js(self.page, S.FIND_VERIFY_DIALOG_JS, logger=self.log) or {}
        except Exception:  # noqa: BLE001
            return None
        if info.get("found"):
            return info.get("text") or "身份验证"
        return None

    def _toast_published(self) -> bool:
        try:
            return bool(self.page.get_by_text("已发布", exact=False).first.is_visible())
        except Exception:  # noqa: BLE001
            return False

    # ---------- 评论面板开关 ----------
    def close_comment_panel(self) -> bool:
        """关掉评论面板。

        为什么需要：评论面板打开时会盖住页面右侧的「下一个作品」箭头，
        不关掉就翻不到下一条。
        """
        if self._quick_input() is None:
            return True

        for attempt in range(3):
            try:
                self.page.keyboard.press("Escape")
            except Exception:  # noqa: BLE001
                pass
            self.humanizer.sleep(0.8, 1.3)
            if self._quick_input() is None:
                self.log.debug("评论面板已关闭（Esc）")
                return True

            # 兜底：点一下播放器左侧空白处（离按钮远一点，避免误触）
            try:
                vp = self.page.viewport_size or {"width": 1440, "height": 900}
                self.page.mouse.click(int(vp["width"] * 0.42), int(vp["height"] * 0.30))
                self.humanizer.sleep(0.8, 1.3)
            except Exception:  # noqa: BLE001
                pass
            if self._quick_input() is None:
                self.log.debug("评论面板已关闭（点击空白处）")
                return True

        self.log.warning("评论面板没能关掉，翻页可能会被挡住（第 %d 次尝试）", 3)
        return False

    # ---------- 评论相关的小工具 ----------
    def _find_send_button(self, input_loc=None):
        """找「发送」按钮。

        实测：新版抖音的发送键是输入框右边一个**圆形向上箭头图标**，没有任何文字。
        所以：① 先按常规选择器找；② 找不到就按位置找 —— 并且把**输入框的真实坐标**传进去
        （以前让 JS 自己重新找输入框，可能命中另一个隐藏编辑器，导致候选全被刷掉、日志里出现"右侧候选: []"）。
        """
        loc, sel = S.first_visible(self.page, S.COMMENT_SEND_SELECTORS, timeout=1500)
        if loc is not None:
            return loc, sel

        rect = None
        if input_loc is not None:
            try:
                rect = input_loc.bounding_box()
            except Exception:  # noqa: BLE001
                rect = None
            if not rect:
                try:
                    rect = self._quick_input_box()
                except Exception:  # noqa: BLE001
                    rect = None

        try:
            info = S.eval_js(self.page, S.FIND_SEND_NEAR_INPUT_JS, {"inputRect": rect}, logger=self.log) or {}
        except Exception as exc:  # noqa: BLE001
            self.log.debug("按位置找发送键失败：%s", exc)
            return None, None

        if info.get("found") and info.get("best"):
            best = (info.get("candidates") or [{}])[0]
            # ★ 把"选中的到底是什么"打全：容器还是真按钮、点下去落在哪个坐标、
            #   里面还有几个像按钮的子元素 —— 以后看日志一眼就能判断选对没有。
            self.log.info(
                "按位置找到发送键：tag=%s class=%s 位置=(%s,%s) 尺寸=%sx%s 含SVG=%s 红底=%s 背景=%s"
                "｜选中判定=%s｜点击落点=(%s,%s)｜子元素=%s（其中像按钮的 %s 个）｜是容器=%s",
                best.get("tag"),
                best.get("cls"),
                best.get("left"),
                best.get("top"),
                best.get("width"),
                best.get("height"),
                best.get("hasSvg"),
                best.get("red"),
                best.get("bg"),
                info.get("bestWhy") or ("容器" if best.get("hasBtnKid") or best.get("wrapSame") else "叶子按钮"),
                best.get("clickCx", best.get("cx")),
                best.get("clickCy", best.get("cy")),
                best.get("kids"),
                best.get("btnKids"),
                bool(best.get("hasBtnKid") or best.get("wrapSame")),
            )
            # 候选是 <svg> 这种图标本体时，实际点的是它外层那个按钮（点图标容易落空）
            if str(best.get("clickTag") or "") != str(best.get("tag") or ""):
                self.log.info(
                    "发送键候选是图标本体 <%s>，实际点击用它外层的 <%s class=%s>（%sx%s，落点 =(%s,%s)）",
                    best.get("tag"), best.get("clickTag"), best.get("clickCls"),
                    best.get("clickW"), best.get("clickH"), best.get("clickCx"), best.get("clickCy"),
                )
            if best.get("hasBtnKid") or best.get("wrapSame"):
                self.log.warning(
                    "⚠ 发送键候选里只有「容器」可用（里面有 %s 个像按钮的子元素）——"
                    "已按兜底策略用它；如果这次评论没发出去，请把 debug/comment-panel-*.json 发我",
                    best.get("btnKids"),
                )
            use_mark = best.get("clickMark") or info["best"]
            return self.page.locator(f'[data-dsh-mark="{use_mark}"]'), f"near-input({best.get('clickTag') or best.get('tag')})"

        self.log.warning("按位置也没找到发送键，右侧候选（最多 5 个）：%s", (info.get("candidates") or [])[:5])
        # ★ 一条日志把"为什么一个候选都没有"讲清楚：输入框/输入行的几何 + 每个筛选项刷掉了多少 + 被刷掉的例子
        self.log.warning(
            "发送键排查：输入框右边=%s（上下 %s~%s）｜输入行=<%s class=%s> %sx%s｜"
            "各项刷掉数量=%s｜被刷掉的例子=%s",
            info.get("inputRight"), info.get("inputTop"), info.get("inputBottom"),
            info.get("rowTag"), info.get("rowCls"),
            info.get("rowWidth"), info.get("rowHeight"),
            info.get("drop"), (info.get("dropped") or [])[:5],
        )
        return None, None

    def _dump_comment_panel(self, tag: str) -> None:
        """把评论区结构（输入框所在容器 + 周围按钮）存成文件，方便下次排查选择器。"""
        try:
            info = S.eval_js(self.page, S.COMMENT_PANEL_PROBE_JS, logger=self.log) or {}
            path = self.cfg.debug_dir / f"comment-panel-{tag}-{datetime.now():%Y%m%d-%H%M%S}.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8")
            self.log.warning("评论区结构已保存：%s", path)
        except Exception as exc:  # noqa: BLE001
            self.log.debug("保存评论区结构失败：%s", exc)

    def _quick_input_box(self):
        """快速取评论输入框的实际坐标（给"按位置找发送键"用，不等待）。"""
        try:
            loc = self._quick_input()
            return loc.bounding_box() if loc is not None else None
        except Exception:  # noqa: BLE001
            return None

    def _quick_input(self):
        """不做等待，瞬间判断评论输入框在不在（避免面板没开时白等一堆超时）。"""
        for sel in S.COMMENT_INPUT_SELECTORS[:3]:
            try:
                loc = self.page.locator(sel).first
                if loc.is_visible():
                    return loc
            except Exception:  # noqa: BLE001
                continue
        return None

    def _click_placeholder(self) -> bool:
        """点一下评论输入区的占位文案，把编辑器唤醒。

        实测：/note/ 图文页在点击之前**根本没有 contenteditable** —— 占位文案是
        一个 span（"留下你的精彩评论吧"），必须先点它，React 才会把编辑器换进来。
        关注流的播放器也是同样的机制。
        """
        # 方式一：按文案找（等久一点，面板滑入动画要 1~2 秒）
        from .interrupt import wait_for_interruptible

        for text in ("留下你的精彩评论吧", "说点什么", "善语结善缘", "发布你的评论"):
            try:
                ph = self.page.get_by_text(text, exact=False).first
                if not wait_for_interruptible(
                    self.page, ph, timeout=2500, stop_token=self._stop_token(), label=f"评论占位「{text}」"
                ):
                    continue
                self.humanizer.click(self.page, ph, label=f"占位文案「{text}」")
                self.humanizer.sleep(1.0, 1.6)
                return True
            except Exception:  # noqa: BLE001
                continue

        # 方式二：用 JS 按结构打标记再点（应对占位文案不在文本节点里的情况）
        try:
            info = S.eval_js(self.page, S.FIND_PLACEHOLDER_JS, logger=self.log) or {}
            if info.get("mark"):
                self.log.info(
                    "按结构找到评论输入区（%s / %s），点它唤醒输入框", info.get("text"), info.get("how")
                )
                self.humanizer.click(
                    self.page, self.page.locator('[data-dsh-mark="ph"]'), label="评论输入区"
                )
                self.humanizer.sleep(1.0, 1.6)
                return True
        except Exception as exc:  # noqa: BLE001
            self.log.debug("按结构点评论输入区失败：%s", exc)

        self.log.debug("没找到评论输入区的占位文案")
        return False

    def comment_panel_open(self) -> bool:
        """★ v1.0.3：评论区开没开（输入框可见 / 出现「全部评论」/ 已有评论条目）。

        失败一律返回 False（调用方据此决定"要不要兜底手动点开"），**绝不抛异常**。
        """
        try:
            info = S.eval_js(self.page, S.COMMENT_PANEL_OPEN_JS, logger=self.log) or {}
        except RunAborted:
            raise
        except Exception as exc:  # noqa: BLE001
            try:
                self.log.debug("探测评论区是否打开失败（忽略）：%s", exc)
            except Exception:  # noqa: BLE001
                pass
            return False
        return bool((info or {}).get("open"))

    def dump_comment_input_struct(self, tag: str = "comment-input") -> str:
        """★ v1.0.3：把**评论输入框的真实结构**存到 debug/（本次要求务必校准的一步）。"""
        try:
            info = S.eval_js(self.page, S.COMMENT_INPUT_STRUCT_JS, logger=self.log) or {}
        except RunAborted:
            raise
        except Exception as exc:  # noqa: BLE001
            info = {"error": str(exc)}
        return self._dump_json(f"{tag}", info if isinstance(info, dict) else {"info": str(info)})

    def open_comment_by_hotkey(self) -> dict:
        """★ v1.0.3（用户要求）：**优先按快捷键 X 打开评论区**，失败就返回 False 让调用方兜底。

        用户原话：「之后如果有评论**点击快捷键 X 打开评论区**，如果失败就**手动点开评论区**」。

        返回 dict：{pressed, opened, key, elapsed, panel}
        **任何失败只记一行日志，绝不抛异常**（只有「停止运行」照原样上抛）。
        """
        out: dict = {"pressed": False, "opened": False, "key": "", "elapsed": 0.0, "panel": False}
        t0 = time.monotonic()
        try:
            if not self.comment_hotkey_x:
                return out
            # ★ v1.0.10（P1）：**按 X 之前先判状态** —— 已经开着就绝不再按（X 是开关，
            #   再按一下就把评论区关掉了，这正是用户看到的"开了又关"）。
            try:
                if self.comment_panel_open() or self._quick_input() is not None:
                    out["opened"] = True
                    out["panel"] = True
                    out["elapsed"] = round(time.monotonic() - t0, 2)
                    self.log.info(S.COMMENT_STATE_OPEN_SKIP_TEXT)
                    return out
            except RunAborted:
                raise
            except Exception as exc:  # noqa: BLE001
                self.log.debug("按 X 之前判评论区状态失败（当未打开）：%s", exc)
            try:
                self._focus_for_hotkey()
            except RunAborted:
                raise
            except Exception as exc:  # noqa: BLE001
                self.log.debug("按 X 之前拿页面焦点失败（忽略）：%s", exc)
            for key in S.COMMENT_KEYS:
                try:
                    # ★ v1.0.4：**绝不按空格**（空格=播放/暂停）；这里再加一道闸
                    if str(key).strip().lower() in {k.strip().lower() for k in S.FORBIDDEN_HOTKEYS}:
                        self.log.debug("跳过禁用的快捷键 %r（会暂停/播放视频）", key)
                        continue
                    self.page.keyboard.press(str(key))
                    out["pressed"] = True
                    out["key"] = str(key)
                except RunAborted:
                    raise
                except Exception as exc:  # noqa: BLE001
                    self.log.debug("按快捷键 %s 失败（忽略）：%s", key, exc)
                    continue
                try:
                    self.humanizer.sleep(0.8, 1.3)
                except RunAborted:
                    raise
                except Exception:  # noqa: BLE001
                    pass
                out["panel"] = self.comment_panel_open()
                if out["panel"] or self._quick_input() is not None:
                    out["opened"] = True
                    break
            out["elapsed"] = round(time.monotonic() - t0, 2)
            if out["opened"]:
                self.log.info(S.COMMENT_X_OPEN_TEXT, out["elapsed"])
            elif out["pressed"]:
                self.log.info(S.COMMENT_X_FAIL_TEXT, out["elapsed"])
            return out
        except RunAborted:
            raise
        except Exception as exc:  # noqa: BLE001
            try:
                self.log.debug("按 X 打开评论区出错（忽略，改用点击）：%s", exc)
            except Exception:  # noqa: BLE001
                pass
            out["elapsed"] = round(time.monotonic() - t0, 2)
            return out

    def comment_entry_mid(self) -> dict:
        """★ v1.0.4（本次，用户原话）：「打开评论区可以**定位作品右边点赞收藏中间的那一块区域**，
        **先定位看看能不能打开评论区**」。

        只**定位**、不点击：跑 `S.COMMENT_ENTRY_MID_JS`，把"点赞与收藏中间那一块区域"
        （= 评论区入口 💬）打上 `data-dsh-mid="1"` 标记，并返回定位方式 / 文案 / e2e / 坐标。
        定位不到（点赞或收藏不在视口内 / 页面不是播放器页）返回 {'found': False}。
        **任何失败只记日志，绝不抛异常**（只有「停止运行」照原样上抛）。
        """
        try:
            info = S.eval_js(self.page, S.COMMENT_ENTRY_MID_JS, logger=self.log) or {}
        except RunAborted:
            raise
        except Exception as exc:  # noqa: BLE001
            try:
                self.log.debug("定位「点赞与收藏中间」的评论区失败（忽略）：%s", exc)
            except Exception:  # noqa: BLE001
                pass
            return {"found": False}
        return info if isinstance(info, dict) else {"found": False}

    def open_comment_by_middle_click(self) -> dict:
        """★ v1.0.4（本次）：**先点"点赞与收藏中间"的那块区域**试着打开评论区。

        用户原话：「打开评论区可以定位作品右边点赞收藏中间的那一块区域，先定位看看能不能打开评论区，
        **如果没打开评论区再使用快捷键 X**」。所以要**少步骤、不多做操作**：
          ① 定位那块区域（`comment_entry_mid()`；真实属性 `feed-comment-icon` 优先，
             几何中点 `elementFromPoint` 兜底）；
          ② 定位不到 → 直接返回（不打多余日志，调用方按顺序改按 X）；
          ③ 定位到 → 用**真鼠标**点它（`humanizer.click`，失败退回 JS click）；
          ④ 等 1 秒左右**探测评论区是否打开**（「全部评论」/ 输入框 / 发送键）；
          ⑤ 每步都打日志：点了哪个元素、坐标、是否打开成功。

        返回 dict：{found, clicked, open, how, x, y, text, elapsed}
        **任何失败只记日志，绝不抛异常**（只有「停止运行」照原样上抛）。
        """
        out: dict = {"found": False, "clicked": False, "open": False, "how": "",
                     "x": -1, "y": -1, "text": "", "elapsed": 0.0}
        t0 = time.monotonic()
        try:
            # ★ v1.0.10（P1）：**点之前先判状态** —— 评论区已经开着就 0 次点击直接返回
            #   （那块区域是**开关**，再点一下就把它关掉 = 用户看到的"开了又关"）。
            try:
                if self.comment_panel_open() or self._quick_input() is not None:
                    out["open"] = True
                    out["how"] = "点之前就已打开"
                    out["elapsed"] = round(time.monotonic() - t0, 2)
                    self.log.info(S.COMMENT_STATE_OPEN_SKIP_TEXT)
                    return out
            except RunAborted:
                raise
            except Exception as exc:  # noqa: BLE001
                self.log.debug("点「点赞与收藏中间」之前判状态失败（当未打开）：%s", exc)
            info = self.comment_entry_mid()
            for k in ("how", "text", "x", "y"):
                if k in info:
                    out[k] = info.get(k)
            out["found"] = bool(info.get("found"))
            if not out["found"]:
                out["elapsed"] = round(time.monotonic() - t0, 2)
                try:
                    self.log.debug(S.COMMENT_MID_MISS_TEXT)
                except Exception:  # noqa: BLE001
                    pass
                return out
            # 点它（真鼠标优先；失败退回 JS click）
            # ★ v1.0.4 真机修正：这里要给**短超时**（默认 15 秒 → 3 秒）。真机上"评论区已经开着"
            #   的时候点这一下是"点开关"（会把面板关掉），`humanizer.click` 就会干等 15 秒，
            #   日志里"用时 18.2 秒"就是这么来的 —— 用户要求"**不要做多余的操作**"，不能这么等。
            try:
                self.humanizer.click(self.page, self.page.locator(S.COMMENT_MID_MARK).first,
                                     label="点赞与收藏中间的评论区", timeout=3000)
                out["clicked"] = True
            except RunAborted:
                raise
            except Exception as exc:  # noqa: BLE001
                self.log.debug("真鼠标点「点赞与收藏中间」失败（改用 JS 点击）：%s", exc)
                out["clicked"] = self._click_marked(S.COMMENT_MID_MARK, "点赞与收藏中间的评论区",
                                                    max_wait_ms=3000)
            try:
                self.humanizer.sleep(0.9, 1.4)
            except RunAborted:
                raise
            except Exception:  # noqa: BLE001
                pass
            out["open"] = bool(self.comment_panel_open() or self._quick_input() is not None)
            out["elapsed"] = round(time.monotonic() - t0, 2)
            if out["open"]:
                self.log.info(S.COMMENT_MID_CLICK_TEXT, out["how"], out["x"], out["y"], out["elapsed"])
            elif out["clicked"]:
                self.log.info(S.COMMENT_MID_FAIL_TEXT, out["how"], out["x"], out["y"], out["elapsed"])
            return out
        except RunAborted:
            raise
        except Exception as exc:  # noqa: BLE001
            out["elapsed"] = round(time.monotonic() - t0, 2)
            try:
                self.log.debug("点「点赞与收藏中间」的评论区出错（忽略，改用快捷键 X）：%s", exc)
            except Exception:  # noqa: BLE001
                pass
            return out

    def _comment_panel_state(self) -> dict:
        """★ v1.0.10（P1，用户点名"评论区打开后又关闭"）：**动作之前先判状态**。

        返回 `{"open": bool, "how": str}`：
          · 先跑 `COMMENT_PANEL_OPEN_JS`（评论列表容器 / 输入框 / 发送键任一存在）；
          · 再用 `_quick_input()` 复核一次（JS 判据退化时的兜底）；
          · 两处都判不出来 → open=False（这时才允许去点/去按 X）。
        任何异常都吞掉（返回 open=False），**绝不抛**。
        """
        opened = False
        how = ""
        try:
            info = S.eval_js(self.page, S.COMMENT_PANEL_OPEN_JS, logger=self.log) or {}
            opened = bool((info or {}).get("open"))
            how = str((info or {}).get("how") or "").strip()
            if not how and (info or {}).get("signals"):
                how = "；".join(str(s) for s in (info.get("signals") or [])[:2])
        except RunAborted:
            raise
        except Exception as exc:  # noqa: BLE001
            self.log.debug("判评论区状态失败（当未打开）：%s", exc)
        if not opened:
            try:
                if self._quick_input() is not None:
                    opened = True
                    how = how or "输入框可见"
            except RunAborted:
                raise
            except Exception:  # noqa: BLE001
                pass
        return {"open": bool(opened), "how": how or "（判据为空）"}

    def _ensure_comment_input_by_middle(self, tries: int = 2):
        """★ v1.0.4：勾选推荐时的评论区打开流程（**只三步**，全部失败就跳过，不影响点赞/收藏）。

        用户原话：「打开评论区可以**定位作品右边点赞收藏中间的那一块区域**，**先定位看看能不能
        打开评论区**，如果**没有打开评论区再使用快捷键 X**，**要理清流程，也不要做多余的操作**。」

        ★ v1.0.10（P1）：用户又报「**评论区打开后又关闭了（可能是命令冲突）**」——
        根因是：**"点赞与收藏中间那块区域"和 X 都是同一个开关**，
        面板已经开着的时候再点一次/按一次就把它关掉了。所以流程改成
        "**每一步动作之前都先判一次状态**"：

            读状态 → 已打开 → 直接拿输入框（**0 次开启动作**）
                   → 未打开 → 点中间区域 → 再读 → 仍未开 → 按 X → 再读
                   → 仍未开 → 回退旧的竖排评论图标 + 占位区方式
        """
        # 1) 状态①：面板已经开着？瞬间判断，不做等待，也**绝不再点/再按**（这就是"开了又关"的根因）
        loc = self._quick_input()
        if loc is not None:
            self.log.info(S.COMMENT_STATE_OPEN_SKIP_TEXT)
            return loc
        st0 = self._comment_panel_state()
        if st0.get("open"):
            self.log.info(S.COMMENT_STATE_OPEN_SKIP_TEXT)
            loc = self._quick_input()
            if loc is not None:
                return loc

        # 2) 状态②：未打开 → 点「点赞与收藏中间」那块区域（= 评论区入口）
        self.log.info(S.COMMENT_STATE_CLOSED_CLICK_TEXT, st0.get("how"))
        mid = self.open_comment_by_middle_click()
        panel_opened = bool(mid.get("open"))
        if panel_opened:
            loc = self._quick_input()
            if loc is not None:
                return loc

        # 2.5) 状态③：点完**再判一次**（可能面板开了但输入框还没渲染）
        st1 = self._comment_panel_state()
        if st1.get("open"):
            self.log.info(S.COMMENT_STATE_OPEN_AFTER_CLICK_TEXT, st1.get("how"))
            panel_opened = True
            loc = self._quick_input()
            if loc is not None:
                return loc
            # 面板开着但输入框还没出来 → 交给下面的"占位区唤醒"（**不再去点中间区域**）
        else:
            # 3) 状态④：仍未打开 → 按快捷键 X（只按一次 x / X；确认没打开才试下一个键）
            self.log.info(S.COMMENT_STATE_CLOSED_PRESS_X_TEXT)
            hk = self.open_comment_by_hotkey()
            if hk.get("opened"):
                panel_opened = True
                try:
                    self.log.info(S.COMMENT_X_OPEN_AFTER_MID_TEXT, float(hk.get("elapsed") or 0.0))
                except Exception:  # noqa: BLE001
                    pass
                loc = self._quick_input()
                if loc is not None:
                    return loc

        # 4) ⑤ 还不行 → 回退到"不勾选推荐那套"的评论处理（点右侧竖排评论图标 + 占位区唤醒）
        #    ★ v1.0.4 真机修正：如果其实**评论区已经开了**（只是输入框还没渲染出来），
        #      日志要说"面板已开、继续拿输入框"，**不能**写成"两条路都没打开"（那是假话）。
        try:
            if panel_opened:
                self.log.info(S.COMMENT_PANEL_OK_INPUT_LATE_TEXT)
            else:
                self.log.info(S.COMMENT_FALLBACK_ALL_TEXT)
        except Exception:  # noqa: BLE001
            pass
        loc = self._open_comment_panel_legacy(tries=tries)
        if loc is not None:
            return loc

        # 5) 全失败 → 记一行"跳过这条评论"，返回 None（不影响点赞/收藏）
        try:
            self.log.warning(S.COMMENT_SKIP_ALL_TEXT)
        except Exception:  # noqa: BLE001
            pass
        return None

    # ------------------------------------------------------------------
    #  ★ v1.0.20（本次④）：评论区**最多 3 回合**打开，每回合都探测
    # ------------------------------------------------------------------
    def _click_comment_icon_only(self) -> dict:
        """第 3 回合用的兜底：**点右侧竖排的评论图标**（只点一次，点完探测）。

        返回 `{found, clicked, open, how}`；任何失败只记日志、绝不抛异常。
        """
        out = {"found": False, "clicked": False, "open": False, "how": "右侧竖排评论图标"}
        try:
            res = self.resolver.resolve("comment")
        except RunAborted:
            raise
        except Exception as exc:  # noqa: BLE001
            self.log.debug("找右侧竖排评论图标失败（忽略）：%s", exc)
            res = None
        if res is None:
            return out
        out["found"] = True
        try:
            self._click_resolved(res, "评论")
            out["clicked"] = True
        except RunAborted:
            raise
        except Exception as exc:  # noqa: BLE001
            self.log.debug("点右侧竖排评论图标失败（忽略）：%s", exc)
            return out
        try:
            self.humanizer.sleep(0.5, 1.0)
        except RunAborted:
            raise
        except Exception:  # noqa: BLE001
            pass
        try:
            out["open"] = bool(self._comment_panel_state().get("open"))
        except RunAborted:
            raise
        except Exception:  # noqa: BLE001
            out["open"] = False
        return out

    def _comment_open_round(self, kind: str) -> dict:
        """执行一回合"打开评论区"的动作（**只做动作，不做判定**，判定在调用方）。"""
        if str(kind) == "hotkey":
            return self.open_comment_by_hotkey()
        if str(kind) == "mid_or_icon":
            got = self.open_comment_by_middle_click()
            if got.get("open"):
                return got
            return self._click_comment_icon_only()
        return self.open_comment_by_middle_click()

    def open_comment_panel_rounds(self) -> dict:
        """★ v1.0.20（本次④，用户原话：「第一个作品**打不开评论区**导致评论失败」）：

        打开评论区 = **最多 3 回合**，每回合都探测；打开就停（**不再做多余动作**）：

        ```
        回合1：点「点赞与收藏中间」的评论入口 → 探测
        回合2：按 X                        → 探测
        回合3：再点评论入口（或右侧竖排评论图标）→ 探测
        仍打不开 → 记失败（`评论区打不开（已试 3 回合）`），不影响后续作品
        ```

        每回合之间等 0.5~1 秒（等面板渲染），日志形态（用户点名）：
          `打开评论区：回合 N（方式=…）→ 状态=已打开/未打开`

        返回 `{open, round, how, tried, waited}`；**绝不抛异常**（只有「停止运行」上抛）。
        """
        out: dict = {"open": False, "round": 0, "how": "", "tried": [], "waited": 0.0}
        rounds = (
            (1, "点「点赞与收藏中间」的评论入口", "mid"),
            (2, "按快捷键 X", "hotkey"),
            (3, "再点评论入口 / 右侧竖排评论图标", "mid_or_icon"),
        )
        t0 = time.monotonic()
        for n, label, kind in rounds:
            # ① 动作之前先判状态：已经开着就**绝不再点/再按**（点/按都是开关，会把面板关掉）
            st0 = self._comment_panel_state()
            if st0.get("open"):
                out.update({"open": True, "round": n, "how": f"{label}（动作前已打开）"})
                out["waited"] = round(time.monotonic() - t0, 2)
                try:
                    self.log.info(S.COMMENT_ROUND_LOG, n, f"{label}（动作前已打开）", "已打开")
                except Exception:  # noqa: BLE001
                    pass
                return out
            # ② 做本回合的动作
            info: dict = {}
            try:
                info = self._comment_open_round(kind) or {}
            except RunAborted:
                raise
            except Exception as exc:  # noqa: BLE001
                try:
                    self.log.debug("打开评论区第 %d 回合（%s）出错（继续下一回合）：%s", n, label, exc)
                except Exception:  # noqa: BLE001
                    pass
                info = {}
            # ③ 等 0.5~1 秒让面板渲染，再探测
            try:
                self.humanizer.sleep(0.5, 1.0)
            except RunAborted:
                raise
            except Exception:  # noqa: BLE001
                pass
            st = self._comment_panel_state()
            opened = bool(st.get("open")) or bool(info.get("open"))
            out["tried"].append(label)
            out["round"] = n
            try:
                self.log.info(S.COMMENT_ROUND_LOG, n, label, "已打开" if opened else "未打开")
            except Exception:  # noqa: BLE001
                pass
            if opened:
                out["open"] = True
                out["how"] = label
                out["waited"] = round(time.monotonic() - t0, 2)
                return out
        out["waited"] = round(time.monotonic() - t0, 2)
        try:
            self.log.warning(S.COMMENT_ROUNDS_FAIL_TEXT)
        except Exception:  # noqa: BLE001
            pass
        return out

    def _ensure_comment_input(self, tries: int = 3):
        """确保评论输入框可见，返回输入框 locator（拿不到就返回 None）。

        ★ v1.0.4（用户原话）：「评论还是失效，打开评论区可以**定位作品右边点赞收藏中间的
        那一块区域**，**先定位看看能不能打开评论区**，如果**没有打开评论区再使用快捷键 X**，
        **要理清流程，也不要做多余的操作**。」

        ★ v1.0.20（本次④）：打开评论区统一走 `open_comment_panel_rounds()` ——
        **最多 3 回合**（点评论入口 → 按 X → 再点入口/竖排图标），每回合都探测，
        打开就停；三回合都打不开 → 日志 `评论区打不开（已试 3 回合）`，返回 None，
        **不影响后续作品**（`do_comment` 据此记失败并继续）。
        """
        # 1) 面板已经开着？瞬间判断，不做等待
        loc = self._quick_input()
        if loc is not None:
            return loc
        self._comment_open_failed = False
        info = self.open_comment_panel_rounds()
        if not info.get("open"):
            self._comment_open_failed = True
            return None
        # 2) 面板开着 → 拿输入框（图文页要"先点占位区唤醒编辑器"）
        for _ in range(3):
            loc = self._quick_input()
            if loc is not None:
                return loc
            try:
                self.humanizer.sleep(0.6, 1.0)
            except RunAborted:
                raise
            except Exception:  # noqa: BLE001
                pass
        try:
            self._click_placeholder()
        except RunAborted:
            raise
        except Exception as exc:  # noqa: BLE001
            self.log.debug("点评论占位区唤醒编辑器失败（忽略）：%s", exc)
        for attempt in range(max(1, int(tries))):
            loc = self._quick_input()
            if loc is not None:
                return loc
            try:
                loc2, _sel = S.first_visible(self.page, S.COMMENT_INPUT_SELECTORS, timeout=1200)
            except Exception:  # noqa: BLE001
                loc2 = None
            if loc2 is not None:
                return loc2
            self.log.debug("评论输入框还没出现（第 %d 次等待）", attempt + 1)
            try:
                self.humanizer.sleep(1.2, 2.0)
            except RunAborted:
                raise
            except Exception:  # noqa: BLE001
                pass
        return None

    def _open_comment_panel_legacy(self, tries: int = 3):
        """**不勾选推荐那套**的评论区打开方式（回退用；与 v1.0.1 逐字一致）。

        点评论图标（右侧竖排第 2 个 / 动作栏评论）→ 面板滑出 → **点占位区** →
        编辑器（contenteditable）出现。拿不到输入框返回 None。
        """
        # 点评论图标（只点一次，点两次会把它关掉）
        res = self.resolver.resolve("comment")
        if res is not None:
            self.log.debug("评论框还没出现，点一下评论图标")
            self._click_resolved(res, "评论")
            self.humanizer.sleep(2.0, 3.0)
            if getattr(self, "comment_hotkey_x", False):
                try:
                    self.log.info(S.COMMENT_X_FALLBACK_TEXT)
                except Exception:  # noqa: BLE001
                    pass

        loc = self._quick_input()
        if loc is not None:
            return loc

        # 点占位区唤醒编辑器，然后再等它出现（图文页必须走这一步）
        for attempt in range(max(1, int(tries))):
            self._click_placeholder()
            loc, _ = S.first_visible(self.page, S.COMMENT_INPUT_SELECTORS, timeout=1200)
            if loc is not None:
                return loc
            self.log.debug("评论输入框还没出现（第 %d 次等待）", attempt + 1)
            self.humanizer.sleep(1.2, 2.0)

        return None

    def _read_comment_authors(self) -> list[dict]:
        try:
            return S.eval_js(self.page, S.COMMENT_AUTHORS_JS, logger=self.log) or []
        except Exception:  # noqa: BLE001
            return []

    def _switch_sort_to_time(self) -> None:
        """把评论排序切到「按时间」，这样自己刚发的评论会排在第一条，好判断。"""
        try:
            loc, sel = S.first_visible(self.page, S.COMMENT_SORT_TIME_SELECTORS, timeout=1000)
            if loc is None:
                return
            self.humanizer.click(self.page, loc, label=f"评论排序({sel})")
            self.humanizer.sleep(1.0, 1.8)
            self.log.debug("已把评论排序切到「按时间」")
        except Exception:  # noqa: BLE001
            pass

    def _nickname_on(self, page) -> tuple[str, str]:
        """在指定页面上综合判断"本人昵称"，返回 (昵称, 来源)。"""
        try:
            info = S.eval_js(page, S.MY_NICKNAME_JS, logger=self.log) or {}
        except Exception as exc:  # noqa: BLE001
            self.log.debug("读取昵称失败：%s", exc)
            return "", ""
        return (info.get("name") or "").strip(), (info.get("how") or "")

    def my_nickname(self) -> str | None:
        """拿自己账号的昵称 / sec_uid（账号库显示名 + 判断是否已评论过，都靠它）。"""
        if self._nickname is not None or self._nickname_tried:
            return self._nickname
        self._nickname_tried = True

        # 1) 当前页面（首页/个人页都可能已经有昵称）
        name, how = self._nickname_on(self.page)
        if name:
            self._nickname = name
            self.log.info("本账号昵称：%s（来自当前页面 / %s）", name, how)
            return name

        # 2) 在**当前标签**里导航去「我的」页面 —— 那里 document.title 和 h1 一定是昵称
        #    ★ v1.0.30：**不再 `self.context.new_page()`**（前台标签会让窗口跳一下）；
        #    ★ v1.0.31（本轮·A）：**连"后台新标签"也不用了** —— Chrome 上那条路走不通
        #    （CDP createTarget 的 target 不出现在 context.pages）→ 退回前台 new_page = 抢前台。
        #    现在改成 **同一个标签导航过去读、读完再导航回原来的页面**（全程只有一个标签）。
        prev_url = ""
        try:
            prev_url = str(self.page.url or "")
        except Exception:  # noqa: BLE001
            prev_url = ""
        from . import focus as _focus_mod

        went = False
        try:
            went = bool(_focus_mod.navigate_same_tab(
                self.page, S.SELF_PROFILE_URL, self.log, reason="读昵称（我的页面）"))
            if not went:
                self.log.debug("导航去「我的」页面失败 → 跳过这一步（不新建标签、不弹窗）")
            else:
                try:
                    from .interrupt import page_sleep

                    page_sleep(self.page, 2.5, self._stop_token())
                except Exception:  # noqa: BLE001
                    pass
                try:
                    uid = S.eval_js(self.page, S.MY_SEC_UID_JS, logger=self.log) or ""
                    if uid:
                        self._my_sec_uid = uid
                        self.log.debug("本账号 sec_uid：%s", uid)
                except Exception:  # noqa: BLE001
                    pass
                name, how = self._nickname_on(self.page)
                if name:
                    self._nickname = name
                    self.log.info("本账号昵称：%s（来自「我的」页面 / %s）", name, how)
                    return name
                loc, _ = S.first_visible(self.page, S.MY_NICKNAME_SELECTORS, timeout=1200)
                if loc is not None:
                    t = (loc.inner_text() or "").strip()
                    if t:
                        self._nickname = t
                        self.log.info("本账号昵称：%s（来自「我的」页面选择器）", t)
                        return t
        finally:
            # ★ v1.0.31：读完**导航回原来的页面**（同一个标签，绝不新开标签）
            if went and prev_url and prev_url not in ("about:blank",) \
                    and prev_url != S.SELF_PROFILE_URL:
                try:
                    _focus_mod.navigate_same_tab(self.page, prev_url, self.log,
                                                 reason="读昵称后回到原页面")
                except Exception as exc:  # noqa: BLE001
                    self.log.debug("读昵称后回原页面失败（忽略）：%s", exc)

        if self._my_sec_uid:
            self.log.info("没读到昵称，但拿到了 sec_uid（%s），改用 uid 判断是否已评论", self._my_sec_uid)
        else:
            self.log.warning("没能拿到本账号昵称（可以在网页端点「重命名」手动标注这个账号）")
        return None

    def my_avatar(self) -> str:
        """读当前登录账号的头像图片地址（存进账号库，控制台里显示头像用）。"""
        if self._avatar:
            return self._avatar
        try:
            url = str(S.eval_js(self.page, S.MY_AVATAR_URL_JS, logger=self.log) or "").strip()
        except Exception as exc:  # noqa: BLE001
            self.log.debug("读头像失败：%s", exc)
            return ""
        if url:
            self._avatar = url
        return url

    # ---------- 播放进度 / 完播 ----------
    def playback_state(self) -> dict | None:
        """读当前视频的播放状态（时长、已播到哪、是否播完）。"""
        try:
            return S.eval_js(self.page, S.READ_PLAYBACK_JS, logger=self.log)
        except Exception as exc:  # noqa: BLE001
            self.log.debug("读播放进度失败：%s", exc)
            return None

    def watch_full(self, max_seconds: float | None = None, mute: bool | None = None) -> tuple[bool, str]:
        """检查视频有没有播过一遍；没播完就让它播到底（完播）。返回 (是否播完, 说明)。"""
        cfg = self.cfg.actions
        limit = float(max_seconds if max_seconds is not None else getattr(cfg, "watch_full_max_seconds", 300))
        do_mute = getattr(cfg, "watch_full_mute", True) if mute is None else bool(mute)

        st = self.playback_state()
        if not st or not st.get("hasVideo"):
            return False, "这条作品的页面上没有 video 元素（可能是图文），没法完播"

        dur = float(st.get("duration") or 0)
        cur = float(st.get("currentTime") or 0)
        seen_max = cur

        if st.get("ended") or (dur > 0 and cur >= dur - 1.5):
            return True, f"这条视频已经播过一遍了（{cur:.0f}/{dur:.0f} 秒），不用补"

        if dur <= 0:
            return False, "拿不到视频总时长（可能还在加载），这次先不完播"

        remaining = max(dur - cur, 0)
        if remaining > limit:
            return False, f"视频还剩 {remaining:.0f} 秒，超过上限 {limit:.0f} 秒，这次不完播"

        self.log.info("这条还没播完（%.0f/%.0f 秒），现在让它播到底…", cur, dur)
        try:
            info = S.eval_js(self.page, S.PLAY_VIDEO_JS, {"mute": do_mute}, logger=self.log) or {}
            if not info.get("ok"):
                return False, f"没法让它继续播放：{info.get('why')}"
        except Exception as exc:  # noqa: BLE001
            return False, f"没法让它继续播放：{exc}"

        deadline = time.time() + remaining + 25
        while time.time() < deadline:
            self.humanizer.sleep(1.5, 2.5)
            st = self.playback_state()
            if not st or not st.get("hasVideo"):
                break
            dur = float(st.get("duration") or dur)
            cur = float(st.get("currentTime") or 0)
            prev_max = seen_max
            seen_max = max(seen_max, cur)
            if st.get("ended") or (dur > 0 and seen_max >= dur - 1.5):
                return True, f"已经播完了（{seen_max:.0f}/{dur:.0f} 秒）"
            # 抖音短了点会自动循环：播到接近结尾又从头开始，同样算"播过一遍"
            if dur > 0 and seen_max >= dur * 0.85 and cur < prev_max - 3:
                return True, f"已经播到结尾并自动重播（{seen_max:.0f}/{dur:.0f} 秒）"
        return (dur > 0 and seen_max >= dur * 0.9), f"等超时了，最后播到 {seen_max:.0f}/{dur:.0f} 秒"

    def check_commented(self) -> tuple[bool | None, str]:
        """返回 (是否已评论, 依据)。None 表示判断不了。"""
        self._ensure_comment_input()
        self._switch_sort_to_time()

        authors = self._read_comment_authors()
        nick = self.my_nickname()
        uid = self._my_sec_uid

        # 优先按 sec_uid 比对（最准，昵称可能重名或带表情符号）
        if uid:
            for item in authors:
                if uid and uid in (item.get("href") or ""):
                    return True, "评论区里出现了你自己账号（uid 匹配）的评论"
        if nick:
            for item in authors:
                if item.get("author") and item["author"].strip() == nick:
                    return True, f"评论区里出现了你自己的昵称「{nick}」"
            if authors:
                return False, f"已读到的 {len(authors)} 条评论里没有你（昵称「{nick}」）"
            return None, "评论区一条都没读出来"
        if uid:
            if authors:
                return False, f"已读到的 {len(authors)} 条评论里没有你的账号（sec_uid 匹配）"
            return None, "评论区一条都没读出来"
        return None, "拿不到自己的昵称/uid"

    def _comment_text_present(self, text: str) -> bool:
        try:
            items = self._read_comment_authors()
            key = text.strip()
            return any(key and key in (it.get("text") or "") for it in items)
        except Exception:  # noqa: BLE001
            return False

    def _input_is_empty(self) -> bool:
        loc, _ = S.first_visible(self.page, S.COMMENT_INPUT_SELECTORS, timeout=1000)
        if loc is None:
            return False
        try:
            return not (loc.inner_text() or "").strip()
        except Exception:  # noqa: BLE001
            return False

    # ==========================================================
    #  分享（暂不实现，你要求先不碰）
    # ==========================================================
    def do_share(self) -> ActionResult:
        return ActionResult("share", UNSUPPORTED, "分享功能按你的要求暂不启用（config.yaml 里 actions.share 保持 false 即可）")

    # ==========================================================
    #  ★ v1.0.2（本次）：「关闭自动连播」+ 右侧竖排图标定位
    #    用户要求（原话）：
    #      · 「进入作品后是"自动连播"（完播自动滑到下一条）→ 必须**先关闭自动连播**，
    #         把画面**固定在目标作品**上。」
    #      · 「关闭自动连播」= 播放器**底部右下角那一行小字**里的【第一个】
    #        （文案「连播」，左边一个红点=当前开启；旁边是 清屏 / 智能 / 倍速）
    #        → 点它变成灰点即关闭。
    #    做法：真实属性 `[data-e2e="video-player-auto-play"]` 优先 →
    #          "底部右下角小字行第一个"兜底；**点后必须校验状态翻转**；
    #          本来就是关的 → 不点、日志写"连播本来就是关闭的"；
    #          任何失败只记一行日志，**绝不中断**点赞/收藏/评论。
    # ==========================================================
    def hover_player(self) -> str:
        """★ v1.0.2：把鼠标移到播放器上（**只移动、不点击**）。

        为什么要它：播放器底部那一行小字（连播 / 清屏 / 智能 / 倍速）**只有鼠标在
        播放器上时才显示** —— 不 hover 的话，`[data-e2e="video-player-auto-play"]`
        要么不在 DOM 里、要么宽高为 0，探测就会报"没找到"（真机第一次验证踩过这个坑）。
        """
        points = [
            ('[data-e2e="video-detail"]', 0.5, 0.70),
            ("#sliderVideo", 0.5, 0.70),
            ("video", 0.5, 0.70),
            ('[data-e2e="feed-active-video"]', 0.5, 0.70),
            ('[data-e2e="video-player"]', 0.5, 0.70),
        ]
        vw, vh = self._viewport()
        for sel, rx, ry in points:
            box = self._fast_box(sel)
            if not box or box.get("width", 0) < 120 or box.get("height", 0) < 120:
                continue
            try:
                x = float(box["x"]) + float(box["width"]) * rx
                y = float(box["y"]) + float(box["height"]) * ry
                # ★ v1.0.3：**只移动视口内**的坐标（弹层版式里 #sliderVideo 会在视口上方）
                if not (4 <= x <= vw - 4 and 4 <= y <= vh - 4):
                    continue
                if y > 0:
                    self.page.mouse.move(x, y, steps=10)
                    return f"{sel}@({round(x)},{round(y)})"
            except Exception as exc:  # noqa: BLE001
                self.log.debug("移动鼠标到播放器失败（%s）：%s", sel, exc)
        return ""

    def _fast_box(self, sel: str, timeout_ms: int = 700) -> dict | None:
        """★ v1.0.3：**快速**取一个元素的坐标（最多等 timeout_ms 毫秒，绝不卡 15/30 秒）。

        为什么要它：Playwright 的 `locator.bounding_box()` 会一直等元素出现（默认 30 秒），
        真机实测 hover / 拿焦点时被它卡掉了 **20 秒**（K 键因此拖到 20.2 秒才按下），
        而用户要求"3 秒内按 K"、"7 秒内关连播" —— 这条路径上**一秒都不能浪费**。
        """
        try:
            loc = self.page.locator(sel).first
            try:
                if loc.count() == 0:
                    return None
            except Exception:  # noqa: BLE001
                pass
            try:
                box = loc.bounding_box(timeout=int(timeout_ms))
            except TypeError:                       # 老版本 Playwright 不接受 timeout
                box = loc.bounding_box()
            except Exception:  # noqa: BLE001
                return None
            return box if isinstance(box, dict) else None
        except Exception:  # noqa: BLE001
            return None

    def probe_autoplay(self) -> dict:
        """★ v1.0.2：跑一次「连播」开关探测（失败返回 {}，绝不抛异常）。"""
        try:
            info = S.eval_js(self.page, S.AUTOPLAY_PROBE_JS, logger=self.log) or {}
        except Exception as exc:  # noqa: BLE001
            try:
                self.log.debug("探测「连播」开关失败（忽略）：%s", exc)
            except Exception:  # noqa: BLE001
                pass
            return {}
        return info if isinstance(info, dict) else {}

    def dump_autoplay(self, tag: str = "autoplay") -> str:
        """★ v1.0.2：把「连播」开关的现场结构（含外层 HTML）存到 debug/，返回文件名。"""
        info = self.probe_autoplay()
        return self._dump_json(f"{tag}", info)

    def dump_right_rail(self, tag: str = "right-rail") -> str:
        """★ v1.0.2：把右侧竖排图标候选（含真实属性/坐标/文案）存到 debug/，返回文件名。"""
        try:
            info = self.resolver.collect_right_rail()
        except Exception as exc:  # noqa: BLE001
            info = {"error": str(exc)}
        return self._dump_json(tag, info)

    def _dump_json(self, tag: str, payload: dict) -> str:
        try:
            path = self.cfg.debug_dir / f"{datetime.now():%Y%m%d-%H%M%S}-{tag}.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            try:
                self.log.info("已 dump %s 现场结构：%s", tag, path.name)
            except Exception:  # noqa: BLE001
                pass
            return str(path)
        except Exception as exc:  # noqa: BLE001
            try:
                self.log.debug("dump %s 失败（忽略）：%s", tag, exc)
            except Exception:  # noqa: BLE001
                pass
            return ""

    # ------------------------------------------------------------------
    #  ★ v1.0.3：快捷键 K 关连播（用户硬要求：3 秒内按下、7 秒内关掉）
    # ------------------------------------------------------------------
    def press_close_autoplay_key(self, key: str, out: dict | None = None) -> bool:
        """★ v1.0.3：按一次快捷键（默认 k）关「自动连播」。返回 True = 键盘调用成功。

        **只按键、不点击**（用户明确说"自动连播的快捷键关闭是 K"）。
        按键前不再乱点页面 —— 只有 `_focus_for_hotkey()` 那种"点播放器空白处"的安全动作
        （绝不点 赞/藏/评/关注），由调用方在必要时代劳。
        """
        try:
            self.page.keyboard.press(str(key))
            if out is not None:
                keys = out.setdefault("keys", [])
                keys.append(str(key))
            return True
        except RunAborted:
            raise
        except Exception as exc:  # noqa: BLE001
            try:
                self.log.debug("按快捷键 %s 失败（忽略，改用点击开关）：%s", key, exc)
            except Exception:  # noqa: BLE001
                pass
            return False

    def _budget_sleep(self, lo: float, hi: float, t0: float, budget: float) -> None:
        """★ v1.0.3：在**剩余预算内**睡一小会儿（保证 7 秒硬线不被 sleep 拖爆）。"""
        try:
            remaining = float(budget) - (time.monotonic() - float(t0))
            if remaining <= 0:
                return
            lo2 = min(float(lo or 0.0), remaining)
            hi2 = min(float(hi if hi is not None else lo or 0.0), remaining)
            if hi2 < lo2:
                lo2 = hi2
            self.humanizer.sleep(lo2, hi2)
        except RunAborted:
            raise
        except Exception:  # noqa: BLE001
            pass

    def disable_autoplay(
        self,
        tries: int = 2,
        deadline: float | None = None,
        k_within: float | None = None,
    ) -> dict:
        """★ v1.0.3（用户给的快捷键与硬性时限，照做）：**关掉自动连播**。

        用户原话：「**自动连播的快捷键关闭是 K**」「进入作品后**立马三秒内使用快捷键 K
        关闭连播**」「**一定要在 7 秒内关闭连播**」。

        流程（写死，每一步都记耗时）：
          ① 探测「连播」当前状态（沿用 v1.0.2 的 AUTOPLAY_PROBE_JS / decide_autoplay）；
             本来就是关的 → 不按不点，日志「连播本来就是关闭的（不点）」；
          ② **立刻按 k**（小写；失败或没效果再试大写 K）→ 立刻探测：
               · 已关闭 → 日志 `按 K 关闭连播（第 1 次，用时 0.6 秒）→ 连播已关闭`；
          ③ 仍开启 → **兜底点击**那个开关（点【内层 button.xg-switch】、且只挑**视口内**的匹配，
             见 pick_autoplay_match）→ 再探测：
               · 已关闭 → 日志 `按 K 关闭连播（第 1 次，用时 0.6 秒）仍开启，改用点击开关
                 （用时 1.2 秒）→ 已关闭`；
          ④ 还开着 → 再按一次 K + 再点一次（**总预算 ≤7 秒**，见 deadline）；
          ⑤ 7 秒到点还没关掉 → `⚠ 7 秒内没能关闭连播（继续，不影响后续）`，**继续流程**。

        返回 dict：{found, changed, on_before, on_after, how, state_how, signals, clicks,
                    keys, closed_by('k'/'click'/''), elapsed, k_elapsed, deadline, deadline_hit}
        **任何失败只记日志，绝不中断点赞/收藏/评论**（只有「停止运行」照原样上抛）。
        """
        t0 = time.monotonic()
        budget = float(S.AUTOPLAY_OFF_DEADLINE if deadline is None else deadline)
        k_budget = float(S.AUTOPLAY_K_WITHIN if k_within is None else k_within)
        out: dict = {
            "found": False, "changed": False, "on_before": None, "on_after": None,
            "how": "", "state_how": "", "signals": [], "clicks": 0,
            "keys": [], "closed_by": "", "elapsed": 0.0, "k_elapsed": 0.0,
            "deadline": budget, "deadline_hit": False,
        }
        try:
            # ★ v1.0.3（用户硬要求「进入作品后**立马三秒内**使用快捷键 K 关闭连播」）：
            #   进作品后**第一件事就是按 K** —— 不 hover、不扫全页、不 sleep 任何一下。
            #   按之前只跑一条**毫秒级**的小脚本（AUTOPLAY_QUICK_JS）读当前状态：
            #     · 明确「关着」→ **不按**（按了反而会把连播打开；真机实测踩过这个坑）；
            #     · 明确「开着」或读不出来 → 立刻按 K。
            quick = {}
            try:
                quick = S.eval_js(self.page, S.AUTOPLAY_QUICK_JS, logger=self.log) or {}
            except RunAborted:
                raise
            except Exception as exc:  # noqa: BLE001
                self.log.debug("快速预读连播状态失败（忽略，直接按 K）：%s", exc)
            quick_state = str((quick or {}).get("state") or "").lower()
            quick_off = any(w in quick_state for w in ("no-auto", "auto-off", "auto-pause",
                                                       "auto-stop", "auto-close"))
            quick_on = ("auto-playing" in quick_state) or (quick or {}).get("btnChecked") is True
            out["quick"] = {"found": bool((quick or {}).get("found")), "state": quick_state,
                            "btnChecked": (quick or {}).get("btnChecked")}
            if quick_off and not quick_on:
                out["found"] = True
                out["on_before"] = False
                out["how"] = "e2e(video-player-auto-play)/快速预读"
                out["state_how"] = "data-e2e-state（快速预读）"
                out["elapsed"] = round(time.monotonic() - t0, 2)
                out["k_elapsed"] = out["elapsed"]
                self.log.info(S.AUTOPLAY_ALREADY_OFF_TEXT)
                return out

            k_ok = False
            if quick_on:
                out["on_before"] = True            # 快速预读明确说"开着"
            for key in S.AUTOPLAY_KEYS:
                k_ok = self.press_close_autoplay_key(key, out)
                if k_ok:
                    break
            out["k_elapsed"] = round(time.monotonic() - t0, 2)
            if out["k_elapsed"] > k_budget:
                try:
                    self.log.warning(
                        "⚠ 超过 %.0f 秒才按下 K（用时 %.1f 秒）—— 页面/播放器加载偏慢",
                        k_budget, out["k_elapsed"],
                    )
                except Exception:  # noqa: BLE001
                    pass

            # 按完**立刻**用极快脚本复核一次（毫秒级，不占预算），确认是否已经关掉
            self._budget_sleep(0.25, 0.45, t0, budget)
            quick2 = {}
            try:
                quick2 = S.eval_js(self.page, S.AUTOPLAY_QUICK_JS, logger=self.log) or {}
            except RunAborted:
                raise
            except Exception:  # noqa: BLE001
                pass
            st2 = str((quick2 or {}).get("state") or "").lower()
            off2 = any(w in st2 for w in ("no-auto", "auto-off", "auto-pause",
                                          "auto-stop", "auto-close"))
            if off2 or (quick2 or {}).get("btnChecked") is False:
                out["found"] = True
                out["changed"] = True
                out["closed_by"] = "k"
                out["on_after"] = False
                out["state_after"] = st2
                out["how"] = out["how"] or "e2e(video-player-auto-play)"
                out["state_how"] = "data-e2e-state（按 K 后复核）"
                el = round(time.monotonic() - t0, 2)
                out["elapsed"] = el
                self.log.info(S.AUTOPLAY_K_CLOSED_TEXT, 1, el)
                return out

            # 快速脚本说还开着 → 走完整的 hover + 逐项探测 / 兜底点击流程
            self._close_autoplay_by_probe(out, t0, budget, k_budget)
            return out
        except RunAborted:
            raise
        except Exception as exc:  # noqa: BLE001 - 「连播」绝不拖垮主流程
            try:
                self.log.debug("关闭自动连播出错（忽略，不影响点赞收藏评论）：%s", exc)
            except Exception:  # noqa: BLE001
                pass
            out["elapsed"] = round(time.monotonic() - t0, 2)
            return out

    def _close_autoplay_by_probe(self, out: dict, t0: float, budget: float, k_budget: float) -> dict:
        """★ v1.0.3：按第一次 K 之后仍开着 → hover + 完整探测 → 兜底点击 → 再按一次 K + 再点一次。

        （用户要求：「按完立刻探测；若仍为开启 → 兜底点击那个开关；再探测一次；仍开启 →
        再按一次 K + 再点一次（**总预算 ≤7 秒**）；7 秒内没关掉就记 ⚠ 并继续流程」。）
        """
        try:
            # hover 播放器 —— 底部那一行小字（连播/清屏/智能/倍速）只有鼠标在播放器上时才显示
            how_hover = ""
            try:
                how_hover = self.hover_player()
                if how_hover:
                    self.log.debug("已把鼠标移到播放器上（%s），再看底部控制栏", how_hover)
                    self._budget_sleep(0.25, 0.4, t0, budget)
            except RunAborted:
                raise
            except Exception as exc:  # noqa: BLE001
                self.log.debug("hover 播放器失败（忽略）：%s", exc)
            first = self.probe_autoplay()
            d0 = S.decide_autoplay(first)
            if not d0.get("found"):
                # 再动一下鼠标（有些页面要 mouseenter 才渲染控制栏），然后重探一次
                try:
                    if self.hover_player():
                        self._budget_sleep(0.3, 0.5, t0, budget)
                except RunAborted:
                    raise
                except Exception:  # noqa: BLE001
                    pass
                first = self.probe_autoplay()
                d0 = S.decide_autoplay(first)
            out["found"] = bool(d0.get("found")) or bool(out.get("found"))
            if out.get("on_before") is None:
                out["on_before"] = d0.get("on")
            out["how"] = str(first.get("how") or d0.get("how") or out.get("how") or "")
            out["state_how"] = str(d0.get("how") or "")
            out["signals"] = list(d0.get("signals") or [])
            out["hover"] = how_hover
            pick = S.pick_autoplay_match(
                first.get("matchesList") or [], inner_h=first.get("innerH")
            )
            if pick:
                out["click_selector"] = pick["selector"]
                out["pick_how"] = pick["how"]
                out["signals"].append(pick["how"])
            else:
                out["click_selector"] = out.get("click_selector") or '[data-dsh-auto="1"]'
            out["exists_in_dom"] = bool(first.get("exists"))

            if not d0.get("found") and not out.get("found"):
                self.log.info(S.AUTOPLAY_NOT_FOUND_TEXT)
                out["elapsed"] = round(time.monotonic() - t0, 2)
                return out
            if d0.get("on") is False:
                # ★ v1.0.3：完整探测说是"关着" → 按 K 可能已经生效，或它本来就是关的
                out["changed"] = True
                out["on_after"] = False
                out["closed_by"] = out.get("closed_by") or "k"
                el = round(time.monotonic() - t0, 2)
                out["elapsed"] = el
                self.log.info(S.AUTOPLAY_K_CLOSED_TEXT, 1, el)
                return out

            fp0 = S.autoplay_fingerprint(first)
            cur = dict(d0)
            sel = str(out.get("click_selector") or '[data-dsh-auto="1"]')
            for attempt in (1, 2):
                if attempt == 2:
                    # 第二轮：**再按一次 K**
                    for key in S.AUTOPLAY_KEYS:
                        if self.press_close_autoplay_key(key, out):
                            break
                    self._budget_sleep(0.25, 0.45, t0, budget)
                    after_k = self.probe_autoplay()
                    dk = S.decide_autoplay(after_k)
                    out["on_after"] = dk.get("on")
                    if dk.get("on") is False:
                        out["changed"] = True
                        out["closed_by"] = "k"
                        el = round(time.monotonic() - t0, 2)
                        out["elapsed"] = el
                        self.log.info(S.AUTOPLAY_K_CLOSED_TEXT, attempt, el)
                        return out
                # 兜底点击那个开关（点内层 button.xg-switch；只挑视口内的匹配）
                if time.monotonic() - t0 >= budget:
                    break
                self._click_marked(sel, "「连播」开关", out)
                self._budget_sleep(0.4, 0.7, t0, budget)
                after = self.probe_autoplay()
                d1 = S.decide_autoplay(after)
                out["on_after"] = d1.get("on")
                out["state_after"] = str(after.get("e2eState") or "")
                out["checked_after"] = str(after.get("checked") or "")
                if d1.get("on") is False or (
                    d1.get("on") is None and d1.get("found")
                    and S.autoplay_fingerprint(after) != fp0 and cur.get("on") is True
                ):
                    out["changed"] = True
                    out["closed_by"] = "click"
                    el = round(time.monotonic() - t0, 2)
                    out["elapsed"] = el
                    self.log.info(S.AUTOPLAY_CLICK_CLOSED_TEXT, attempt, out["k_elapsed"], el)
                    return out
                fp0 = S.autoplay_fingerprint(after)
                if time.monotonic() - t0 >= budget:
                    break

            # ---------- 7 秒硬线到点还没关掉 → 如实记一行警告，继续流程 ----------
            out["deadline_hit"] = True
            out["elapsed"] = round(time.monotonic() - t0, 2)
            self.log.warning(S.AUTOPLAY_DEADLINE_TEXT)
            return out
        except RunAborted:
            raise
        except Exception as exc:  # noqa: BLE001
            try:
                self.log.debug("关闭自动连播（探测+兜底点击）出错（忽略）：%s", exc)
            except Exception:  # noqa: BLE001
                pass
            out["elapsed"] = round(time.monotonic() - t0, 2)
            return out

    # ------------------------------------------------------------------
    #  ★ v1.0.3：作品被自动滑走 → 滑回目标作品，回来再按一次 K
    # ------------------------------------------------------------------
    def current_aweme_id(self) -> str:
        """★ v1.0.3：读"当前正在播放的是哪条作品"的 id（读不到返回空串，绝不抛异常）。

        先看页面上的真实属性（`data-e2e-vid` / `data-e2e-aweme-id`，且只认**视口内**那条滑片），
        再用 URL 里的 `modal_id=` / `/video|/note/<id>` 兜底（同一个纯函数，单测直接用假 URL）。
        """
        info: dict = {}
        try:
            info = S.eval_js(self.page, S.CURRENT_AWEME_JS, logger=self.log) or {}
        except RunAborted:
            raise
        except Exception as exc:  # noqa: BLE001
            try:
                self.log.debug("读当前作品 id 失败（忽略）：%s", exc)
            except Exception:  # noqa: BLE001
                pass
            info = {}
        aid = str((info or {}).get("aweme_id") or "").strip()
        if aid:
            return aid
        url = str((info or {}).get("url") or "")
        if not url:
            try:
                url = str(self.page.url or "")
            except Exception:  # noqa: BLE001
                url = ""
        return S.aweme_id_from_url(url)

    def back_to_target(self, target=None, rounds: int = 2) -> dict:
        """★ v1.0.3（用户要求）：**视频滑走了就滑回来关连播**。

        `作品已自动滑到下一条（当前 <id> ≠ 目标 <id>）→ 滑回目标作品（第 1 次）`

        每一轮（最多 `rounds` 轮，默认 2）：
          ① 按键盘 **ArrowUp / ↑**（最省事、最不容易点错）；
          ② 不行 → 点页面上的「上一个」按钮（真实属性 `video-switch-prev` 优先，
             其次 aria/title/文案含"上一个"）；
          ③ 还不行 → **重新打开目标作品的 URL**（goto target.url）；
          ④ 回到目标作品后 → **再按一次 K 关连播**（press_close_autoplay_key）。

        返回 dict：{needed, moved, back, via, rounds, current, target, k_pressed}
        **任何失败只记日志，绝不中断**（只有「停止运行」照原样上抛）。
        """
        out: dict = {
            "needed": False, "moved": False, "back": True, "via": "", "rounds": 0,
            "current": "", "target": "", "k_pressed": False,
        }
        try:
            tgt = target if target is not None else getattr(self, "target", None)
            want = str(getattr(tgt, "aweme_id", "") or "").strip()
            out["target"] = want
            if not want:
                return out
            cur = self.current_aweme_id()
            out["current"] = cur
            if not S.slide_back_needed(cur, want):
                return out
            out["needed"] = True
            out["moved"] = True
            total = max(1, int(rounds))
            for i in range(1, total + 1):
                out["rounds"] = i
                self.log.info(S.AUTOPLAY_BACK_TEXT, cur or "?", want, i)
                # 一轮里按"成本从低到高"依次试：键盘 ↑ → 「上一个」按钮 → 重新打开作品 URL
                for via in ("ArrowUp", "prev-button", "reopen-url"):
                    if not self._slide_back_once(target=tgt, how=via):
                        continue
                    try:
                        self.humanizer.sleep(1.0, 1.8)
                    except RunAborted:
                        raise
                    except Exception:  # noqa: BLE001
                        pass
                    now = self.current_aweme_id()
                    out["current"] = now
                    if not S.slide_back_needed(now, want):
                        out["back"] = True
                        out["via"] = via
                        self.log.info(S.AUTOPLAY_BACK_OK_TEXT, now or want)
                        out["k_pressed"] = self.press_close_autoplay_key("k", out)
                        return out
                    cur = now or cur
            out["back"] = False
            out["via"] = out.get("via") or "none"
            self.log.warning(S.AUTOPLAY_BACK_FAIL_TEXT, out.get("current") or "?")
            return out
        except RunAborted:
            raise
        except Exception as exc:  # noqa: BLE001
            try:
                self.log.debug("滑回目标作品出错（忽略，不影响后续）：%s", exc)
            except Exception:  # noqa: BLE001
                pass
            out["back"] = False
            return out

    def _slide_back_once(self, target, how: str = "ArrowUp") -> bool:
        """★ v1.0.3：滑回目标作品的**一次尝试**（返回 True = 这个动作确实做下去了）。

        how: 'ArrowUp' = 按键盘 ↑；'prev-button' = 点页面上的「上一个」；'reopen-url' = 重新打开目标作品。
        """
        if how == "ArrowUp":
            try:
                self.page.keyboard.press("ArrowUp")
                return True
            except RunAborted:
                raise
            except Exception as exc:  # noqa: BLE001
                try:
                    self.log.debug("按 ArrowUp 滑回失败（改用「上一个」按钮）：%s", exc)
                except Exception:  # noqa: BLE001
                    pass
                return False
        if how == "prev-button":
            try:
                info = S.eval_js(self.page, S.SLIDE_BACK_JS, logger=self.log) or {}
                if not info.get("found"):
                    return False
                self.log.debug("找到「上一个」按钮：%s", info.get("how"))
                return bool(self._click_marked('[data-dsh-rec="prev"]', "「上一个」按钮"))
            except RunAborted:
                raise
            except Exception as exc:  # noqa: BLE001
                try:
                    self.log.debug("点「上一个」按钮失败（改用重新打开作品链接）：%s", exc)
                except Exception:  # noqa: BLE001
                    pass
                return False
        url = str(getattr(target, "url", "") or "").strip()
        if not url:
            return False
        try:
            self.log.info("重新打开目标作品：%s", url)
            self.page.goto(url, wait_until="domcontentloaded")
            return True
        except RunAborted:
            raise
        except Exception as exc:  # noqa: BLE001
            try:
                self.log.debug("重新打开目标作品失败（忽略）：%s", exc)
            except Exception:  # noqa: BLE001
                pass
            return False

    def _click_marked(self, selector: str, label: str, out: dict | None = None,
                      max_wait_ms: int = 0) -> bool:
        """★ v1.0.2：点一个被 JS 打了标记的元素（真鼠标点击优先，失败退回 JS click）。

        ★ v1.0.4：`max_wait_ms > 0` 时给真鼠标点击一个**短超时**（"点赞与收藏中间"那块区域用它，
        避免"评论区已经开着 → 点一下成了开关"导致干等 15 秒）。
        """
        try:
            kw = {"label": label}
            if max_wait_ms > 0:
                kw["timeout"] = int(max_wait_ms)
            self.humanizer.click(self.page, self.page.locator(selector).first, **kw)
            if out is not None:
                out["clicks"] = int(out.get("clicks") or 0) + 1
            return True
        except RunAborted:
            raise
        except Exception as exc:  # noqa: BLE001
            try:
                self.log.debug("真鼠标点击%s失败（改用 JS 点击）：%s", label, exc)
            except Exception:  # noqa: BLE001
                pass
        try:
            hit = S.eval_js(self.page, S.CLICK_SELECTOR_JS, selector, logger=self.log)
            if hit and out is not None:
                out["clicks"] = int(out.get("clicks") or 0) + 1
            return bool(hit)
        except Exception as exc:  # noqa: BLE001
            try:
                self.log.debug("JS 点击%s也失败：%s", label, exc)
            except Exception:  # noqa: BLE001
                pass
            return False

    # ==========================================================
    #  ★ v1.5.4：「推荐功能」——点「更多」→ 点面板里的「推荐」
    # ==========================================================
    def click_recommend(self, wait: float | None = None) -> dict:
        """在当前视频页点「听抖音」下方的 **…** → 面板里点第一个绿色的「推荐」。

        只对勾了「推荐功能」的任务调用；**任何失败都只记一行日志并跳过**，
        绝不中断点赞/收藏/评论与后续流程（只有「停止运行」会照原样抛出）。

        ★ v1.5.8：用户要求"推荐功能不要那么麻烦，点个快捷键 P 就可以了" ——
        现在的**主路**是 `press_recommend()`（按 P 键）。这个方法保留着当兜底
        （老的真机实测路径），但 runner 里已经不再调用它了。
        """
        return click_recommend(self.page, self.log, self.humanizer, wait=wait, stop_token=self._stop_token())

    # ==========================================================
    #  ★ v1.5.8：「推荐功能」= 按一下快捷键 P
    #  ★ v1.5.9：时机改到"评论后那段观看时长结束时"（由 runner 调用），
    #            函数本身没动；进作品的方式也不再分模式。
    # ==========================================================
    def set_card_entry(self, on: bool) -> None:
        """★ v1.5.8 遗留 / ★ v1.5.9 起**不再被 runner 调用**（方法保留给老脚本）。

        v1.5.9 用户要求"不要分两种模式" → 勾不勾「推荐功能」都用作品链接直接打开，
        "在作者主页点作品卡片"这条路已经摘掉，所以 runner 再也不会把它设成 True。

        True  → open() **不再 goto 作品链接**（卡片点击已经把我们带进作品页了），
                只在还没进去时用 target.url 兜底；
        False → 完全回到老行为（按 target.url / entry_url goto）。
        """
        self.card_entry = bool(on)

    def _viewport(self) -> tuple[float, float]:
        """★ v1.0.3：取视口大小（拿不到就用 1440x900）。"""
        try:
            vp = self.page.viewport_size or {}
            w = float(vp.get("width") or 0)
            h = float(vp.get("height") or 0)
            if w > 100 and h > 100:
                return w, h
        except Exception:  # noqa: BLE001
            pass
        return 1440.0, 900.0

    def _focus_for_hotkey(self) -> bool:
        """★ v1.5.8 建立 / ★ v1.0.3 修 / ★ v1.0.4 重写：让页面拿到键盘焦点（好让 K/P/X 生效）。

        ★ v1.0.4（用户原话）：「**请不要进行暂停**」「全程不许发送空格键（播放/暂停）；
        **不许点视频画面**（点画面会暂停/播放）——需要焦点时只允许点**页面空白/非播放器区域**」。

        以前的实现是"点**播放器空白处**"（`#sliderVideo` / `video` 的中心）——
        真机上那一按就是**点视频画面 → 视频被暂停**（用户报的"还会对视频进行暂停"就是这么来的）。
        所以现在的顺序改成：
          ① 先**纯 JS 拿焦点**：聚焦 `document.body` / 让 `document.activeElement` 失焦 ——
             不产生任何鼠标事件，**不可能**误触播放器（最优先）；
          ② JS 也拿不到 → 才点**页面空白/非播放器区域**（`S.BLANK_SAFE_POINTS`：右上角留白 /
             顶部空白 / 左边栏空白），并且点击前用 `elementFromPoint` 确认**那一点不在播放器容器里**，
             日志里写明"点了哪里"（坐标 + 是否落在播放器内）；
          ③ 所有空白点都不可用 → **不点**，直接返回 False（宁可快捷键没生效，也绝不点视频画面）。

        **绝不按空格**（`S.FORBIDDEN_HOTKEYS`），**绝不点** `S.PLAYER_CONTAINER_SELECTORS` 里的容器。
        返回 True = 确实做了一次"拿焦点"的尝试（不代表一定拿到焦点）。
        """
        # ---------- ① 纯 JS 拿焦点（无鼠标事件，绝不会暂停视频）----------
        js = (
            "() => { try {"
            " const ae = document.activeElement;"
            " if (ae && ae.blur) { ae.blur(); }"
            " const b = document.body || document.documentElement;"
            " if (b) { if (!b.hasAttribute('tabindex')) b.setAttribute('tabindex','-1'); b.focus(); }"
            " return { ok: true, active: String((document.activeElement && document.activeElement.tagName) || '') };"
            " } catch (e) { return { ok: false, why: String(e) }; } }"
        )
        try:
            info = S.eval_js(self.page, js, logger=self.log) or {}
            if info.get("ok"):
                self.log.debug(
                    "已用 JS 把焦点放到页面空白（不点视频画面，绝不暂停；当前焦点=%s）",
                    info.get("active") or "BODY",
                )
                return True
        except RunAborted:
            raise
        except Exception as exc:  # noqa: BLE001
            self.log.debug("JS 拿焦点失败（改用页面空白处点击）：%s", exc)

        # ---------- ② 兜底：只点**页面空白/非播放器区域**，点之前先确认不在播放器里 ----------
        vw, vh = self._viewport()
        for rx, ry in S.BLANK_SAFE_POINTS:
            try:
                x = round(vw * rx)
                y = round(vh * ry)
                if not (2 <= x <= vw - 2 and 2 <= y <= vh - 2):
                    continue
                chk = S.eval_js(self.page, S.BLANK_HIT_JS, {"x": x, "y": y}, logger=self.log) or {}
                if chk.get("inPlayer"):
                    self.log.debug("跳过落在播放器里的空白点（%s,%s ← %s）", x, y, chk.get("hit"))
                    continue
                self.page.mouse.click(x, y)
                self.log.info(
                    "已点页面空白处拿焦点（坐标=%s,%s；不在播放器内 ← %s；**没有点视频画面，不会暂停**）",
                    x, y, chk.get("hit") or "空白",
                )
                return True
            except RunAborted:
                raise
            except Exception as exc:  # noqa: BLE001
                self.log.debug("点页面空白处失败（%s,%s）：%s", rx, ry, exc)
        self.log.debug("没找到可用的页面空白点 → 不点任何地方（宁可快捷键没生效，也绝不点视频画面）")
        return False

    def _verify_recommend_badge(self) -> dict:
        """★ v1.5.8：检测"作者昵称上方出现含本账号昵称 + 「推荐」的小标签"。

        找不到昵称匹配就退化为"作者区附近出现「推荐」小标签"。
        **任何异常都吞掉**，只返回 found=False（调用方只记日志，绝不上抛）。
        """
        try:
            my_name = ""
            try:
                my_name = (self.my_nickname() or "").strip()
            except Exception as exc:  # noqa: BLE001
                self.log.debug("取本账号昵称失败（推荐标识检测退化为只看「推荐」）：%s", exc)
            try:
                info = S.eval_js(self.page, S.RECOMMEND_BADGE_JS, {"nickname": my_name}, logger=self.log) or {}
            except Exception as exc:  # noqa: BLE001
                self.log.debug("检测「推荐」标识的 DOM 脚本出错（忽略）：%s", exc)
                return {"found": False, "by": "", "text": "", "my": my_name}
            if not isinstance(info, dict):
                return {"found": False, "by": "", "text": "", "my": my_name}
            info["my"] = my_name
            return info
        except Exception as exc:  # noqa: BLE001
            try:
                self.log.debug("检测「推荐」标识整体失败（忽略）：%s", exc)
            except Exception:  # noqa: BLE001
                pass
            return {"found": False, "by": "", "text": "", "my": ""}

    # ------------------------------------------------------------------
    #  ★ v1.0.20（本次②）：作品页左下角「已推荐」→ **整个作品跳过**
    # ------------------------------------------------------------------
    def probe_recommended_mark(self) -> dict:
        """★ v1.0.20：探测"这条作品左下角作者信息区是不是已经显示「已推荐」"。

        用户口径（逐字）：
          「遇到推荐过的作品不会跳过，还是继续操作导致**推荐被取消**。」
          「作品**左下角作者的昵称会有"已推荐"的记录**」+「是**昵称的上面那一行**」。

        为什么要先判：P 是**开关** —— 从"推荐过"的作品再按一下 P = **取消推荐**。

        走 `selectors.RECOMMENDED_MARK_JS`（**纯只读**：不点、不按、不开菜单）：
          · 命中「已推荐」小标签（昵称上面那一行最优先）→ `{found: True, text, source}`；
          · 读不到 / 选择器失效 / JS 抛错 → `found=False`（**按未推荐处理**，绝不误判跳过）。

        返回 `{found, text, source, nick, why, candidates, error}`；**绝不抛异常**。
        """
        out = {"found": False, "text": "", "source": "", "nick": "", "why": "",
               "candidates": [], "error": ""}
        try:
            raw = S.eval_js(self.page, S.RECOMMENDED_MARK_JS, logger=self.log) or {}
            info = raw if isinstance(raw, dict) else {}
            for k in ("nick", "candidates", "error"):
                if k in info:
                    out[k] = info.get(k)
            # ★ 判定**统一走 Python 侧**（假 DOM 单测可断言；JS 只负责捞候选 + 位置来源）
            verdict = judge_recommended_mark(info)
            out.update(verdict)
            if not out.get("why"):
                out["why"] = str(info.get("why") or "")
            try:
                self.log.debug(S.RECOMMENDED_PROBE_LOG, out["found"], out["source"] or "（无）",
                               out["text"] or "（无）", out["nick"] or "（无）")
            except Exception:  # noqa: BLE001
                pass
            return out
        except RunAborted:
            raise
        except Exception as exc:  # noqa: BLE001
            out["error"] = str(exc)
            try:
                self.log.debug("「已推荐」探测失败（按未推荐处理，绝不跳过）：%s", exc)
            except Exception:  # noqa: BLE001
                pass
            return out

    def skip_for_recommended(self, work_id: str = "") -> bool:
        """★ v1.0.20：探测到「已推荐」→ **整个作品跳过**（不按 P / 不点赞 / 不收藏 / 不评论）。

        返回 True = 已跳过（调用方必须立刻返回，**一个动作都不做**）；
        探测失败 / 读不到 → False（按未推荐处理，照常做）。
        命中时的日志形态（用户点名逐字）：
          `作品 <id> 左下角显示「已推荐」→ 跳过（避免取消已生效的推荐）`
        """
        info = self.probe_recommended_mark()
        if not bool(info.get("found")):
            return False
        wid = str(work_id or self.current_work_id() or "?")
        try:
            self.log.info(S.RECOMMENDED_SKIP_LOG, wid)
            if info.get("text") or info.get("source"):
                self.log.info("「已推荐」判据：来源=%s｜文案=%s｜昵称=%s",
                              info.get("source") or "（无）", info.get("text") or "（无）",
                              info.get("nick") or "（无）")
        except Exception:  # noqa: BLE001
            pass
        return True

    def press_recommend(self, tries: int = 2, log_success: bool = True) -> dict:
        """★ v1.5.8（用户要求）：**按一下快捷键 P** 完成"推荐"（★ v1.0.4 改成"只按一次"）。

        ★ v1.0.4（用户原话）：
          「对于推荐的流程**已经可以确定使用快捷键 P 可以的**，之后的对于推荐的**都可以不用执行了**，
            现在**多余的执行会把推荐给取消了**，而且还会**对视频进行暂停，请不要进行暂停**，
            你现在的**停止连播成功了**。」
        → 所以这里只做**一件事**：按一次 **P**，然后立刻返回。

        与 v1.0.3 的区别（都是用户点名"多余的执行"）：
          · 按键序列写死成 `S.RECOMMEND_KEYS = ("P",)` —— **只按一次**；
            （P 是**开关**，同一条作品按第二下 = 把推荐**取消**掉，这就是用户报的"把推荐给取消了"）
          · **不再**因为"没检测到推荐标识"去点播放器空白拿焦点再按一次
            （那一下点击正好点在视频画面上 → **视频暂停**，用户报的"对视频进行暂停"）；
          · 什么情况下都不会按空格（`S.FORBIDDEN_HOTKEYS`）。

        兜底判定交给调用方（`runner.after_actions_recommend`）：
        这里返回的 `pressed=False`（键盘调用**完全没成功**）才允许走**一次**兜底。

        log_success=False 时**不打**成功日志（由调用方打"已按 P 完成推荐…"那行，避免重复）。
        返回 dict：{pressed, verified, by, text, my, detail}
        **任何失败只记日志，绝不中断点赞/收藏/评论**（只有「停止运行」照原样上抛）。
        """
        out = {"pressed": False, "verified": False, "by": "", "text": "", "my": "",
               "detail": "", "reason": "", "done": False}
        # ★ v1.0.4：**只按一次**。tries 参数保留（老调用方还在传），但不再决定按键次数。
        keys = list(S.RECOMMEND_KEYS)[:1]
        for key in keys:
            try:
                # ★ v1.0.4：**绝不按空格**（空格=播放/暂停）
                if str(key).strip().lower() in {k.strip().lower() for k in S.FORBIDDEN_HOTKEYS}:
                    out["reason"] = f"拒绝按禁用键 {key!r}（会暂停/播放视频）"
                    continue
                self.page.keyboard.press(key)
                out["pressed"] = True
                out["detail"] = f"已按快捷键 {key}（只按一次）"
                # ★ v1.0.15（任务 B）：按 P = **一次页面操作** → 之后解析的元素句柄/坐标
                #   必须重新来一遍（绝不复用按 P 之前解析的结果，父代理给的技术判断）。
                try:
                    out["page_ops"] = self._touch_page_op(f"按 {key}（推荐）")
                except Exception:  # noqa: BLE001
                    pass
                # ★ v1.0.4：按下去了 → 这一步就算完成（调用方据此"到此为止"）
                out["done"] = True
            except RunAborted:
                raise
            except Exception as exc:  # noqa: BLE001
                out["reason"] = f"按快捷键 {key} 失败：{exc}"
                self.log.debug("按快捷键 %s 失败（忽略，交给兜底）：%s", key, exc)
                continue
            if log_success:
                self.log.info(S.RECOMMEND_PRESSED_TEXT)
            # ★ v1.0.4（父代理确认）：按 P 之后再跑**一次只读的 JS**看看有没有「<昵称> 推荐」标识。
            #   为什么允许：这是**只读**的（不点击、不按键、不开菜单），不属于用户说的
            #   "多余的执行"（那些才会把推荐取消 / 把视频暂停）；结果只用来在账本里标注
            #   `verified=True/False`（**不参与计数**，面板照旧只显示"推荐 N 次"）。
            #   失败也没关系 —— 检测不到就当 False，**绝不影响流程**（更不会再按一次 P）。
            try:
                self.humanizer.sleep(0.6, 1.0)
            except RunAborted:
                raise
            except Exception:  # noqa: BLE001
                pass
            try:
                info = self._verify_recommend_badge()
                out["verified"] = bool(info.get("found"))
                out["by"] = str(info.get("by") or "")
                out["text"] = str(info.get("text") or "")
                out["my"] = str(info.get("my") or "").strip()
                self.log.debug(
                    "按 P 之后只读检测「推荐」标识：verified=%s（by=%s / text=%s）—— 只做标注，不影响流程",
                    out["verified"], out["by"], out["text"],
                )
            except RunAborted:
                raise
            except Exception as exc:  # noqa: BLE001
                self.log.debug("只读检测「推荐」标识出错（忽略，不影响流程）：%s", exc)
            break
        if not out["pressed"] and not out["reason"]:
            out["reason"] = "键盘调用没成功"
        return out

    # ------------------------------------------------------------------
    #  ★ v1.0.3：按 P 没反应 → **点作者昵称上方的「点击推荐」**（用户截图里的那个按钮）
    # ------------------------------------------------------------------
    def probe_recommend_hint(self) -> dict:
        """★ v1.0.3：跑一次「点击推荐」探测（失败返回 {}，绝不抛异常）。"""
        try:
            info = S.eval_js(self.page, S.RECOMMEND_HINT_JS, logger=self.log) or {}
        except RunAborted:
            raise
        except Exception as exc:  # noqa: BLE001
            try:
                self.log.debug("探测作者上方的「点击推荐」失败（忽略）：%s", exc)
            except Exception:  # noqa: BLE001
                pass
            return {}
        return info if isinstance(info, dict) else {}

    def dump_recommend_hint(self, tag: str = "recommend-hint") -> str:
        """★ v1.0.3：把作者上方「点击推荐」的现场结构（含 HTML）存到 debug/，返回文件名。"""
        return self._dump_json(f"{tag}", self.probe_recommend_hint())

    def click_recommend_hint(self) -> dict:
        """★ v1.0.3（用户要求）：**点作者昵称上方的「点击推荐」**。

        用户原话：「如果没有反应，**可以点图片中的作者上方的推荐**（截图里作者昵称上方有
        「👍 点击推荐 >」这个按钮）」。

        定位策略（见 `selectors.RECOMMEND_HINT_JS`）：
          ① 文案含「点击推荐」且**在作者昵称上方**（真实属性 `data-e2e*=recommend` 由 dump 校准）；
          ② 文案含「点击推荐」（不管位置）；
          ③ 作者昵称上方的「推荐」小标签；
        危险词（举报/取消关注/删除/拉黑/屏蔽/投诉/分享/收藏/点赞/关注）**永不点**。

        返回 dict：{clicked, found, how, text, e2e, x, y, w, h}
        **任何失败只记日志，绝不中断点赞/收藏/评论**（只有「停止运行」照原样上抛）。
        """
        out: dict = {"clicked": False, "found": False, "how": "", "text": "", "e2e": "",
                     "x": -1, "y": -1, "w": 0, "h": 0}
        try:
            info = self.probe_recommend_hint()
            for k in ("how", "text", "e2e", "x", "y", "w", "h"):
                if k in info:
                    out[k] = info.get(k)
            out["found"] = bool(info.get("found"))
            if not out["found"]:
                return out
            ok = self._click_marked('[data-dsh-rec="hint"]', "作者上方的「点击推荐」")
            out["clicked"] = bool(ok)
            if ok:
                self.log.info(S.RECOMMEND_HINT_OK_TEXT)
                try:
                    self.humanizer.sleep(0.8, 1.4)
                except RunAborted:
                    raise
                except Exception:  # noqa: BLE001
                    pass
                badge = self._verify_recommend_badge()
                out["verified"] = bool(badge.get("found"))
            return out
        except RunAborted:
            raise
        except Exception as exc:  # noqa: BLE001
            try:
                self.log.debug("点作者上方的「点击推荐」出错（忽略，改用「更多」菜单）：%s", exc)
            except Exception:  # noqa: BLE001
                pass
            return out

    def recommend_via_more_menu(self, wait: float | None = None) -> dict:
        """★ v1.0（用户要求）：**按 P 没成功时**才走的第二路 —— 点 ⋯ 菜单里的「推荐」。

        流程：点 **⋯**（真实属性优先 `[data-e2e="video-play-more"]`）→ 打开面板 →
        白名单式只点文案**完全等于**「推荐」的项（举报/取消关注/删除/拉黑等危险词永不点）。
        成功时日志固定为 `已在「更多」菜单里点击「推荐」`。

        返回 click_recommend() 的 dict（clicked / skipped / panel / danger）。
        **任何失败都只记日志，绝不中断任务。**
        """
        try:
            res = click_recommend(
                self.page, self.log, self.humanizer, wait=wait, stop_token=self._stop_token()
            )
        except RunAborted:
            raise
        except Exception as exc:  # noqa: BLE001
            try:
                self.log.debug("点「更多」菜单里的「推荐」整体失败（忽略）：%s", exc)
            except Exception:  # noqa: BLE001
                pass
            return {"clicked": False, "skipped": f"出错：{exc}", "panel": [], "danger": []}
        if isinstance(res, dict) and res.get("clicked"):
            try:
                self.log.info(RECOMMEND_MORE_OK_TEXT)
            except Exception:  # noqa: BLE001
                pass
        return res if isinstance(res, dict) else {"clicked": False, "skipped": "", "panel": [], "danger": []}


#: 找不到「推荐」时那句固定的日志（单测直接断言这串字）
RECOMMEND_SKIP_TEXT = "没找到「推荐」按钮（跳过，不影响点赞收藏评论）"
MORE_SKIP_TEXT = "没找到「更多」（三个点）按钮（跳过，不影响点赞收藏评论）"
#: ★ v1.0：在「更多」菜单里成功点到「推荐」时那句日志（用户要求逐字给出）
RECOMMEND_MORE_OK_TEXT = "已在「更多」菜单里点击「推荐」"


def _eval_js(page, op: str, logger=None) -> dict:
    """跑 selectors.RECOMMEND_PANEL_JS（失败一律返回空 dict，不抛异常）。"""
    try:
        return S.eval_js(page, S.RECOMMEND_PANEL_JS, op, logger=logger) or {}
    except Exception as exc:  # noqa: BLE001
        if logger is not None:
            try:
                logger.debug("「推荐功能」DOM 脚本出错（op=%s）：%s", op, exc)
            except Exception:  # noqa: BLE001
                pass
        return {}


def _click_mark(page, mark: str, logger, humanizer=None, label: str = "") -> bool:
    """点一个被 JS 打上 data-dsh-rec 标记的元素（真鼠标点击；失败退回 JS click）。"""
    sel = f'[data-dsh-rec="{mark}"]'
    try:
        loc = page.locator(sel).first
        if humanizer is not None:
            humanizer.click(page, loc, label=label or mark, timeout=4000)
        else:
            loc.click(timeout=4000)
        return True
    except Exception as exc:  # noqa: BLE001
        if logger is not None:
            try:
                logger.debug("真鼠标点击 %s 失败（改用 JS 点击）：%s", label or mark, exc)
            except Exception:  # noqa: BLE001
                pass
    try:
        info = S.eval_js(page, S.CLICK_REC_MARK_JS, mark, logger=logger)
        return bool(info)
    except Exception as exc:  # noqa: BLE001
        if logger is not None:
            try:
                logger.debug("JS 点击 %s 也失败：%s", label or mark, exc)
            except Exception:  # noqa: BLE001
                pass
        return False


def _more_candidates_text(info: dict) -> str:
    """把「更多」候选整理成一行日志（排查选择器用）。"""
    out = []
    for c in (info.get("candidates") or [])[:4]:
        out.append(
            f"{c.get('tag')}(e2e={c.get('e2e') or '-'},aria={c.get('aria') or '-'},"
            f"文本='{c.get('text') or ''}',得分={c.get('score')},{c.get('w')}x{c.get('h')}@{c.get('left')},{c.get('top')})"
        )
    return "；".join(out) or "（一个候选都没有）"


def click_recommend(page, logger, humanizer=None, wait: float | None = None, stop_token=None) -> dict:
    """★ v1.5.4（用户要求）：点「听抖音」下方那个 **…（三个点）** → 点面板里第一个绿色的「推荐」。

    用户原话：完成点赞 + 收藏 + 评论之后，点「听抖音」下方那个 **…** 按钮，打开小面板
    （面板里有 推荐 / 上热门 / 取消关注 / 举报 / 快捷键列表，下方还有 收藏 等），
    然后点面板里**第一个绿色的「推荐」（大拇指）**。

    返回值（dict，调用方记日志用）：
        clicked  True = 真的点到了「推荐」
        skipped  跳过原因（找不到「更多」/ 面板没开 / 找不到「推荐」…）
        panel    面板上读到的文案（能证明 推荐·上热门·取消关注·举报 同时存在）
        danger   面板里出现的危险词（举报 / 取消关注 …）—— 这些**永远不会被点**

    **安全约定（照用户要求写死）**：
        · 危险词黑名单：举报 / 取消关注 / 删除 / 拉黑 / 屏蔽 —— 永不点；
        · 只点文案**完全等于**「推荐」的元素（白名单式）；
        · 找不到就**只记一次日志并跳过**，绝不中断任务（除了「停止运行」）。
    """
    out: dict = {"clicked": False, "skipped": "", "panel": [], "danger": []}

    def _sleep(lo: float, hi: float) -> None:
        if humanizer is not None:
            humanizer.sleep(lo, hi)
        else:
            time.sleep(max(0.0, lo))

    def _check() -> None:
        if stop_token is not None:
            stop_token.check()

    try:
        _check()
        info = _eval_js(page, "find_more", logger)
        if not info.get("found"):
            logger.info(MORE_SKIP_TEXT)
            logger.debug("「更多」候选：%s", _more_candidates_text(info))
            out["skipped"] = "没找到「更多」按钮"
            return out
        # ★ v1.5.6：把"用什么定位到的"记下来（真实属性 or 老启发式），方便排查
        logger.debug("「更多」按钮定位方式=%s｜候选：%s",
                     info.get("how") or "启发式", _more_candidates_text(info))

        # ---------- ① 点「更多」打开面板 ----------
        if not _click_mark(page, "more", logger, humanizer, label="「更多」（三个点）"):
            logger.info(MORE_SKIP_TEXT)
            out["skipped"] = "「更多」按钮点不动"
            return out

        # ---------- ② 等面板出现（面板 = 同时含 上热门/取消关注/举报 的那块区域） ----------
        wait_s = 1.5 if wait is None else float(wait)
        _sleep(wait_s, wait_s + 0.4) if wait_s > 0 else None
        opened = False
        panel_words: list[str] = []
        for _ in range(6):
            _check()
            info2 = _eval_js(page, "panel", logger)
            if info2.get("panelOpen"):
                opened = True
                panel_words = [str(w) for w in (info2.get("words") or [])]
                out["danger"] = [str(w) for w in (info2.get("danger") or [])]
                break
            _sleep(0.4, 0.7)
        if not opened:
            logger.warning("「更多」面板没打开（跳过，不影响点赞收藏评论）")
            out["skipped"] = "面板没打开"
            _close_more_panel(page, logger, humanizer, opened=False)
            return out
        logger.info("已打开「更多」面板")
        logger.debug("面板上的文案：%s", "、".join(panel_words[:18]))
        out["panel"] = panel_words

        # ---------- ③ 白名单式找「推荐」并点它 ----------
        rec = _eval_js(page, "recommend", logger)
        picks = rec.get("recommendPicks") or []
        if not rec.get("found"):
            logger.info(RECOMMEND_SKIP_TEXT)
            logger.debug("面板里文案完全等于「推荐」的元素数=%s；面板文案：%s",
                         rec.get("recommendCount"), "、".join(panel_words[:18]))
            out["skipped"] = "面板里没有「推荐」"
            _close_more_panel(page, logger, humanizer, opened=True)
            return out
        logger.debug("「推荐」候选：%s", picks)
        if not _click_mark(page, "rec", logger, humanizer, label="「推荐」（绿色大拇指）"):
            logger.info(RECOMMEND_SKIP_TEXT)
            out["skipped"] = "「推荐」点不动"
            _close_more_panel(page, logger, humanizer, opened=True)
            return out
        out["clicked"] = True
        out["green"] = bool(rec.get("green"))
        logger.info("已点击「推荐」（绿色大拇指）")
        _sleep(0.6, 1.0)

        # ---------- ④ 关掉面板 ----------
        _close_more_panel(page, logger, humanizer, opened=True)
        return out
    except Exception as exc:  # noqa: BLE001 - 「推荐功能」绝不许拖垮主流程
        from .control import RunAborted

        if isinstance(exc, RunAborted):
            raise
        try:
            logger.debug("「推荐功能」出错（忽略，不影响其它动作）：%s", exc)
        except Exception:  # noqa: BLE001
            pass
        out["skipped"] = f"出错：{exc}"
        return out


def _close_more_panel(page, logger, humanizer=None, opened: bool = True) -> None:
    """把「更多」面板关掉（Esc → 点空白处），避免它挡住后面的操作。

    面板已经不在（点了「推荐」通常会自动关）→ 什么都不做、也不打日志。
    """
    try:
        if not opened:
            try:
                page.keyboard.press("Escape")
            except Exception:  # noqa: BLE001
                pass
            return
        info = _eval_js(page, "panel", logger)
        if not info.get("panelOpen"):
            logger.info("已关闭「更多」面板")
            return
        for _ in range(3):
            try:
                page.keyboard.press("Escape")
            except Exception:  # noqa: BLE001
                pass
            if humanizer is not None:
                humanizer.sleep(0.5, 0.9)
            else:
                time.sleep(0.6)
            info = _eval_js(page, "panel", logger)
            if not info.get("panelOpen"):
                logger.info("已关闭「更多」面板")
                return
            try:
                vp = page.viewport_size or {"width": 1440, "height": 900}
                # 点播放器左侧靠上的空白处，离按钮远一点，绝不误触
                page.mouse.click(int(vp["width"] * 0.30), int(vp["height"] * 0.22))
            except Exception:  # noqa: BLE001
                pass
            if humanizer is not None:
                humanizer.sleep(0.5, 0.9)
            else:
                time.sleep(0.6)
            info = _eval_js(page, "panel", logger)
            if not info.get("panelOpen"):
                logger.info("已关闭「更多」面板")
                return
        logger.debug("「更多」面板没能关掉（继续任务，后面动作前还会再关弹窗）")
    except Exception as exc:  # noqa: BLE001
        from .control import RunAborted

        if isinstance(exc, RunAborted):
            raise
        try:
            logger.debug("关「更多」面板出错（忽略）：%s", exc)
        except Exception:  # noqa: BLE001
            pass

