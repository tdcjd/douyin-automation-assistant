"""页面选择器与状态判定 —— 抖音改版时，通常只需要改这个文件。

★ 2026-01 实测（从真实页面源码里挖出来的，新版全屏播放器布局）：

  作品页动作栏：
    <div data-e2e="video-player-digg"    data-e2e-state="video-player-no-digged">  点赞
    <div data-e2e="video-player-collect" data-e2e-state="video-player-no-collect"> 收藏
    <div data-e2e="feed-comment-icon">                                             评论
    <div data-e2e="video-player-share">                                            分享

  当前正在播放的作品（全屏信息流，页面上没有作品卡片链接！）：
    <div data-e2e="feed-active-video" data-e2e-vid="7689726755112549221">
    <div data-e2e="video-info"        data-e2e-aweme-id="7689726755112549221">
    <div data-e2e="feed-video-nickname">@作者名</div>
    <div data-e2e="video-desc">作品文案</div>

  导航栏（左侧）：
    精选 .tab-discover  → /jingxuan
    推荐 .tab-recommend → /?recommend=1
    关注 .tab-follow    → /follow          ← 我们要的
    朋友 .tab-friend    → /friend
    我的 .tab-user      → /user/self

判定思路（三层兜底）：
    1) `data-e2e-state` 属性 —— 最准，看到 "-no-" 就是"还没点过"
    2) 按 data-e2e 关键词模糊匹配（防抖音改名字，比如 digg → digg-v2）
    3) 颜色/class 判断（图标变红=已激活）
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

# ★ v1.0.11：页面/上下文/浏览器"已经关了"的判定 + 专用异常（长循环据此恢复）
from .errors import PageGone as _PageGone
from .errors import is_target_closed_error as _is_closed_error


def _page_gone(page: Any) -> bool:
    """页面**明确已经关闭** → True（拿不到 `is_closed()` 的假对象 → False）。

    ★ 为什么不用 `alive.page_gone`：那个模块 import 了 errors；这里要保持
      `selectors.py` 的依赖尽量少（它被全项目 import），所以只做一个 5 行的本地点检查。
    """
    if page is None:
        return True
    fn = getattr(page, "is_closed", None)
    if not callable(fn):
        return False
    try:
        return bool(fn())
    except Exception:  # noqa: BLE001
        # 连 is_closed() 都抛 → 页面/驱动已经不可用，按"关了"处理（不打印 DEBUG）
        return True


# ============================================================
#  ★ v1.0.10（P0）：**统一求值入口** —— 绝不再把 JS 源码当"字符串表达式"交给
#  `page.evaluate(<str>)`。
#
#  为什么必须这么改（本版离线实测，见 tools/_t239、_t240、_t241）：
#    `page.evaluate(<字符串>)` 走的是 playwright 的 `evaluateExpression`，
#    driver 会把这段字符串当**表达式**交给 injected script 再解析一次
#    （coreBundle 里：`normalizeEvaluationExpression()` + `eval('(' + expression + ')')`）。
#    于是"字符串里的 JS 转义"会被**再吃一层**：
#        `new RegExp('\\d+')` → `new RegExp('\d+')` → 正则变成 `d+`（彻底失效）；
#        `\b` `\n` `\t` `\uXXXX` `\xNN` `\.` `\*` `\(` 这类**合法 JS 转义**一律被吃掉。
#    状态读取（点赞/收藏）、连播判据、评论面板定位、推荐徽标检测全是 JS 正则撑着的，
#    所以这**一个根因**能同时解释用户报的一串毛病。
#
#  修法（从根上不再让源码经过"再解析"）：
#    把 JS 源码**当参数**传给一个固定的小函数：参数走 JSON 序列化（保真），
#    页面端 `eval('(' + src + ')')` 只解析**一次**，源码与 Python 里 r"""...""" 逐字节相同。
#
#  自检断言（`eval_js` 里内联，见 _eval_js_prepare / _eval_js_assert_text）
#    · 注入前后"反斜杠个数 + 源码字节数"必须完全一致；
#    · 参数经 JSON 往返后必须与传入值等价。
# ============================================================

#: 所有页面求值都走它：`src` = JS 源码（字符串），`args` = 传给该函数的参数列表。
EVAL_WRAPPER_JS = r"""
(payload) => {
  const src = payload && payload.src;
  const args = (payload && payload.args) || [];
  if (typeof src !== 'string' || !src.length) {
    return { __eval_error: 'empty-source', __srcBytes: 0, __srcBackslashes: 0 };
  }
  let fn = null;
  try {
    fn = eval('(' + src + ')');
  } catch (e) {
    return { __eval_error: 'syntax: ' + String((e && e.message) || e),
             __srcBytes: src.length,
             __srcBackslashes: (src.match(/\\/g) || []).length };
  }
  if (typeof fn !== 'function') {
    return { __eval_error: 'not-a-function: ' + typeof fn,
             __srcBytes: src.length,
             __srcBackslashes: (src.match(/\\/g) || []).length };
  }
  const r = fn.apply(null, Array.isArray(args) ? args : [args]);
  if (r && typeof r === 'object' && !Array.isArray(r)) {
    // 自检信息塞进返回值（调用方把它剔掉，只用于日志）
    try {
      r.__srcBytes = src.length;
      r.__srcBackslashes = (src.match(/\\/g) || []).length;
    } catch (e) {}
  }
  return r;
}
"""

#: 返回值里这些键是"转义自检"用的，调用方要剔掉（别污染业务字段）
EVAL_META_KEYS: tuple[str, ...] = ("__srcBytes", "__srcBackslashes", "__eval_error")

#: 求值失败的异常文案（调用方可以据此判断"是注入失败"还是"页面报错"）
EVAL_INJECT_FAIL_TEXT = "页面求值注入失败（JS 源码没能解析）：%s"


def _eval_js_safe(value: Any) -> Any:
    """把参数转成"一定能 JSON 序列化"的形式（拿不到就 str()）。

    注意：*绝不*用 str() 去猜 dict 里的结构，只有真的序列化不了才退化成字符串
    （旧代码里 deep_convert 对 dict 就是 str()，这里保持同样的语义，行为不变）。
    """
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, (list, tuple)):
        return [_eval_js_safe(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _eval_js_safe(v) for k, v in value.items()}
    try:
        json.dumps(value, ensure_ascii=False)
        return value
    except Exception:  # noqa: BLE001
        return str(value)


def _eval_js_selfcheck(src: str, args: list) -> list[str]:
    """★ 自检断言：源码注入前后必须**逐字节一致**（反斜杠一个都不能少）。

    返回问题清单（空列表 = 通过）。这里检查的是"序列化这一层"：
      · 源码经 json.dumps → json.loads 往返后必须完全相同（转义不会被吃掉）；
      · 反斜杠个数必须一致（正则 `\\d` `\\s` `\\b` 都在这一层被保护）；
      · 每个参数也必须 JSON 往返等价。
    """
    bad: list[str] = []
    try:
        rt = json.loads(json.dumps(src, ensure_ascii=False))
    except Exception as exc:  # noqa: BLE001
        return [f"源码无法 JSON 序列化：{exc}"]
    if rt != src:
        bad.append("源码 JSON 往返后内容变了（转义被吃掉）")
    if rt.count("\\") != src.count("\\"):
        bad.append(f"反斜杠个数不符：注入前 {src.count(chr(92))} → 注入后 {rt.count(chr(92))}")
    for i, a in enumerate(args or []):
        try:
            if json.loads(json.dumps(a, ensure_ascii=False)) != a:
                bad.append(f"第 {i} 个参数 JSON 往返后不等价")
        except Exception as exc:  # noqa: BLE001
            bad.append(f"第 {i} 个参数无法 JSON 序列化：{exc}")
    return bad


def eval_js_loose(page: Any, src: Any, *args: Any, logger: Any = None) -> Any:
    """★ v1.0.10（P0）：**唯一**的页面求值入口（替代 `page.evaluate(<字符串>)`）。

    用法（源码一律从 `selectors.py` 顶部常量里取，不再内联裸字符串）：
        eval_js(page, READ_STATE_JS, selector)
        eval_js(page, COLLECT_RIGHT_RAIL_JS)
        eval_js(page, QUALITY_MENU_JS, payload)

    行为保证：
      · 源码**当参数**传（JSON 序列化，保真），页面端只解析一次 → 正则/转义不再被吃；
      · 参数用 `_eval_js_safe()` 兜底（不可序列化的对象退化成 str，和旧行为一致）；
      · 注入失败（语法错误等）返回 **None**，并（给了 logger 时）记一行日志；
      · ★ v1.0.11（用户报的"控制台求值异常刷屏"）：**判定优先于求值** ——
        页面已经关了（`page.is_closed()` / 会话标记 / context 关闭）就**不再调求值**、
        **不打印任何 DEBUG**，直接抛 `errors.PageGone`；求值抛"Target page, context or
        browser has been closed"这类异常也一样抛 `PageGone`（也不打 DEBUG）。
        其它异常保持老行为：记一行 DEBUG + 返回 None（**不抛**）。
    """
    text = str(src or "")
    if not text.strip():
        return None
    # ★ v1.0.11：判定**优先于**求值（页面已关就短路；这是"每秒刷屏"的直接根因）
    if _page_gone(page):
        raise _PageGone("页面已经关闭（eval_js 直接短路，不再求值）", where="selectors.eval_js")
    safe_args = [_eval_js_safe(a) for a in args]
    problems = _eval_js_selfcheck(text, safe_args)
    if problems and logger is not None:
        try:
            logger.debug("eval_js 转义自检提示：%s", "；".join(problems))
        except Exception:  # noqa: BLE001
            pass
    try:
        out = page.evaluate(EVAL_WRAPPER_JS, {"src": text, "args": safe_args})
    except Exception as exc:  # noqa: BLE001
        if _is_closed_error(exc):
            # ★ v1.0.11：页面/上下文/浏览器已经关了 —— **绝不**在这里记 DEBUG
            #   （旧版每个调用点各记一行 → 用户看到的"每秒一条刷屏"），
            #   改成抛 PageGone，让长循环去走"重新打开浏览器"的恢复逻辑。
            raise _PageGone(str(exc).splitlines()[0][:200] if str(exc) else
                            "Target page, context or browser has been closed",
                            where="selectors.eval_js") from exc
        if logger is not None:
            try:
                logger.debug("eval_js 求值异常：%s", exc)
            except Exception:  # noqa: BLE001
                pass
        return None
    if isinstance(out, dict):
        err = out.get("__eval_error")
        if err:
            if logger is not None:
                try:
                    logger.warning(EVAL_INJECT_FAIL_TEXT, err)
                except Exception:  # noqa: BLE001
                    pass
            return None
        for k in EVAL_META_KEYS:
            out.pop(k, None)
    return out


def js_backslash_count(src: Any) -> int:
    """源码里的反斜杠个数（单测拿它断言"修复后一个都没少"）。"""
    return str(src or "").count("\\")


#: 对外别名（其它模块直接 `from .selectors import eval_js` 用）
eval_js = eval_js_loose


# ============================================================
#  登录
# ============================================================

AVATAR_SELECTORS: list[str] = [
    '[data-e2e="user-avatar"]',
    'header img[class*="avatar"]',
    'img[class*="avatar"]',
]

# ★ 严格判断「到底登录没登录」。
# 血泪教训：左边导航的「我的」链接也是 a[href*="/user/self"]，
# 光看这个链接会把"没登录"误判成"已登录"，于是去抓昵称只会抓到登录页（昵称为空）。
AVATAR_CHECK_JS = r"""
() => {
  const visible = (el) => {
    if (!el) return false;
    const r = el.getBoundingClientRect();
    if (r.width < 8 || r.height < 8) return false;
    const st = getComputedStyle(el);
    return st.visibility !== 'hidden' && st.display !== 'none' && Number(st.opacity) > 0.05;
  };
  for (const sel of ['[data-e2e="user-avatar"]', '[data-e2e="user-info-avatar"]']) {
    const el = document.querySelector(sel);
    if (visible(el)) return 'data-e2e 头像';
  }
  // 真正的头像 = 含 <img> 的 /user/self 链接，且不在导航/侧边栏里
  for (const a of Array.from(document.querySelectorAll('a[href*="/user/self"]'))) {
    if (!a.querySelector('img')) continue;
    if (a.closest('nav, aside, [class*="sidebar"], [id*="navigation"]')) continue;
    if (!visible(a)) continue;
    return '含头像图片的 /user/self 链接';
  }
  // 顶部 header 里的头像图
  const img = document.querySelector('header img[class*="avatar"], [class*="avatar"] img[src*="avatar"]');
  if (visible(img)) return 'header 头像图片';
  return '';
}
"""

LOGIN_DIALOG_TEXTS: list[str] = [
    "扫码登录",
    "验证码登录",
    "密码登录",
    "登录后查看更多",
    "登录抖音",
    "立即登录",
]

# 风控验证（滑块 / 拼图）：需要人工在浏览器窗口里滑一下
CAPTCHA_TEXTS: list[str] = [
    "请完成下列验证",
    "完成验证后继续",
    "拖动滑块",
    "按住左边按钮拖动",
    "安全验证",
    "请完成安全验证",
    "滑动验证",
    "拼图",
]

LOGIN_BUTTON_SELECTORS: list[str] = [
    'button:has-text("登录")',
    'div[role="button"]:has-text("登录")',
    '[data-e2e="login-button"]',
    'text=登录',
]

# 二维码过期时页面上会出现「点击刷新」之类的东西，看到就点一下
QR_REFRESH_SELECTORS: list[str] = [
    'text=点击刷新',
    'text=刷新二维码',
    'text=已过期',
    'div:has-text("二维码已失效") >> text=刷新',
]

# ============================================================
#  关注页 / 导航
# ============================================================

HOME_URL = "https://www.douyin.com/"
# 导航栏里「关注」真实指向的地址（带 from_nav=1 更接近真人点击）
FOLLOW_URL = "https://www.douyin.com/follow?from_nav=1"
FOLLOW_PATH_PREFIX = "/follow"

# 左侧导航「关注」入口（按真实 anchor 写，不用再猜位置）
NAV_FOLLOW_SELECTORS: list[str] = [
    ".tab-follow a",
    'a[href*="/follow"]',
    ".tab-follow",
]

# ============================================================
#  作品页动作按钮（真实 data-e2e）
# ============================================================

ACTION_CSS: dict[str, list[str]] = {
    "like": ['[data-e2e="video-player-digg"]'],
    "collect": ['[data-e2e="video-player-collect"]'],
    "comment": ['[data-e2e="feed-comment-icon"]', '[data-e2e="video-comment-icon"]'],
    "share": ['[data-e2e="video-player-share"]'],
}

# 名字被改了也能兜住：按 data-e2e 属性值里的关键词模糊找
ACTION_E2E_KEYWORDS: dict[str, list[str]] = {
    "like": ["digg", "like"],
    "collect": ["collect", "favor"],
    "comment": ["comment"],
    "share": ["share"],
}

# 纯文字兜底（新版网页版没有这些文案，留作保险）
ACTION_TEXTS: dict[str, list[str]] = {
    "like": ["点赞", "取消点赞"],
    "collect": ["收藏", "取消收藏"],
    "comment": ["评论"],
    "share": ["分享"],
}

# 「已经点过」的状态值里都有 "-no-"，例如 video-player-no-digged
E2E_STATE_INACTIVE_MARK = "-no-"

# 当前正在播放的作品 / 作者 / 文案
CURRENT_VIDEO_SELECTORS = {
    "id": [
        '[data-e2e="feed-active-video"][data-e2e-vid]',
        '[data-e2e="video-info"][data-e2e-aweme-id]',
    ],
    "nickname": ['[data-e2e="feed-video-nickname"]'],
    "desc": ['[data-e2e="video-desc"]'],
    "avatar": ['[data-e2e="video-avatar"] a[href*="/user/"]', '[data-e2e="video-avatar"]'],
    "follow_button": ['[data-e2e="feed-follow-icon"]'],
}

# 作品详情容器
VIDEO_DETAIL_SELECTORS: list[str] = [
    '[data-e2e="video-info"]',
    '[data-e2e="feed-active-video"]',
    'div[class*="playerContainer"]',
]

# ============================================================
#  评论区
# ============================================================

COMMENT_INPUT_SELECTORS: list[str] = [
    # ★ v1.0.3 真机校准（debug/20261015-160613-v103-comment-struct.json，卡片弹层版式）：
    #   <div class="notranslate public-DraftEditor-content" contenteditable="true"
    #        role="combobox" aria-autocomplete="list"> … 外层 .DraftEditor-root / .richtext-container
    #   这一版**没有** data-e2e="comment-input"，靠 contenteditable 才找得到 → 放到最前面。
    'div[contenteditable="true"].public-DraftEditor-content',
    '.DraftEditor-root div[contenteditable="true"]',
    '.richtext-container div[contenteditable="true"]',
    # 实测：抖音评论框是 Draft.js 编辑器，就是这个 contenteditable
    'div[contenteditable="true"]',
    '[data-e2e="comment-input"]',
    '[data-e2e="comment-input"] [contenteditable="true"]',
    'div[class*="comment"] [contenteditable="true"]',
    'div[class*="richtext"] [contenteditable="true"]',
    'textarea[placeholder*="评论"]',
    'input[placeholder*="评论"]',
    '[contenteditable="true"]',
]

COMMENT_SEND_SELECTORS: list[str] = [
    '[data-e2e="comment-publish"]',
    '[data-e2e="comment-send"]',
    # ★ 实测（2026-01）：评论输入行右侧容器里依次是 [图片][@][表情][发送]，
    #   发送键就是这个容器里最后一个 span（自身 class 是随机串，但容器 class 是语义化的）
    ".commentInput-right-ct span:last-child",
    ".commentInput-right-ct > div > span:last-of-type",
    ".commentInput-right-ct > div > span[class]:last-of-type",
    # 带文字的发送键必须**限定在评论区域内**找：
    # PC 详情页播放器顶上还有个「弹幕」的「发送」按钮，不加限定就会点错！
    ".comment-input-inner-container :text-is('发送')",
    ".comment-mainContent :text-is('发送')",
]

# 实测：新版抖音的「发送」是输入框右边一个**圆形红底向上箭头图标按钮**，没有任何文字。
# 评论区是 Draft.js 编辑器（DraftEditor-root），发送键在编辑器外面的"输入行"尾部。
# 所以策略是：先找到"输入行"容器，再在行内挑最像发送键的那个（红底 / 含 SVG / 最靠右）。
COMMENT_INPUT_SELECTORS_JS_ARRAY = (
    '\'[data-e2e="comment-input"]\', \'div[contenteditable="true"]\', '
    '\'textarea[placeholder*="评论"]\', \'input[placeholder*="评论"]\''
)

FIND_SEND_NEAR_INPUT_JS = r"""
(args) => {
  document.querySelectorAll('[data-dsh-mark]').forEach(el => el.removeAttribute('data-dsh-mark'));
  // ★ 先用调用方传进来的**输入框真实坐标**去命中真正的输入框
  //   （以前让 JS 自己 document.querySelector 找一个 contenteditable，可能命中隐藏编辑器）。
  let input = null;
  let ir = null;
  // ★ v1.4.5 修：args.inputRect 只用来"**定位**输入框"，右边界一律用**输入框自己的矩形**。
  //   踩过的坑（真机日志）：传进来的矩形宽到 1362（把发送键也框进去了），
  //   而发送键在 1346~1382 → 全被"必须在输入框右侧(left >= 输入框右边-10)"刷掉，
  //   日志里就成了「按位置也没找到发送键，右侧候选: []」，只能退回按回车。
  if (args && args.inputRect && args.inputRect.width > 0) {
    const b = args.inputRect;
    const hint = { left: b.x, right: b.x + b.width, top: b.y, bottom: b.y + b.height, width: b.width, height: b.height };
    try {
      // 用"输入框最左边往里一点、垂直居中"的位置去命中真正的输入框
      input = document.elementFromPoint(Math.min(hint.left + 8, window.innerWidth - 2), hint.top + hint.height / 2);
    } catch (e) { input = null; }
    if (input) {
      const ce = input.closest('[contenteditable="true"], textarea, [class*="comment-input"], [class*="commentInput"]');
      if (ce) input = ce;
    }
  }
  if (!input) {
    input = document.querySelector('[data-e2e="comment-input"], div[contenteditable="true"], textarea[placeholder*="评论"]');
  }
  if (!input) return { found: false, reason: '没有评论输入框' };
  const rIn = input.getBoundingClientRect();
  if (rIn.width <= 0 || rIn.height <= 0) {
    // 输入框自己没尺寸（隐藏的那种）→ 退回调用方给的提示矩形
    if (args && args.inputRect && args.inputRect.width > 0) {
      const b = args.inputRect;
      ir = { left: b.x, right: b.x + b.width, top: b.y, bottom: b.y + b.height, width: b.width, height: b.height };
    } else {
      return { found: false, reason: '评论输入框没有尺寸（不可见）' };
    }
  } else {
    ir = { left: rIn.left, right: rIn.right, top: rIn.top, bottom: rIn.bottom, width: rIn.width, height: rIn.height };
  }

  // 往上找"输入行"容器：够宽、高度像一个输入行
  let row = input;
  for (let i = 0; i < 8 && row.parentElement; i++) {
    row = row.parentElement;
    const rr = row.getBoundingClientRect();
    if (rr.width > 240 && rr.height >= 28 && rr.height <= 160) break;
  }

  const rgbRe = /rgba?\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)/;
  const PLACEHOLDER_WORDS = ['留下你的精彩评论吧', '说点什么', '善语结善缘', '发布你的评论'];
  const cands = [];
  // ★ v1.4.5：顺便统计"每个筛选项刷掉了多少个、最近几个被刷掉的是谁"，
  //   以后再出现"右侧候选: []"就能一眼看出是被哪一条挡住的（不用再靠猜）。
  const drop = { noRect: 0, tooBig: 0, hidden: 0, leftOfInput: 0, outOfBand: 0, placeholder: 0, longText: 0, atSign: 0, notButton: 0 };
  const dropped = [];
  const noteDrop = (why, el, r) => {
    drop[why] = (drop[why] || 0) + 1;
    if (dropped.length < 8) {
      dropped.push(why + ':<' + el.tagName.toLowerCase() + ' class=' + String(el.className || '').slice(0, 28) +
                   '> ' + Math.round(r.width) + 'x' + Math.round(r.height) + ' left=' + Math.round(r.left) +
                   ' top=' + Math.round(r.top));
    }
  };
  let n = 0;
  // ★ 两级搜索：先在"输入行"里找；找不到（图文页的发送键在行外面）
  //   就往上扩大范围，最后一层直接搜整页（仍然要求"在输入框右侧 + 纵向重叠"）。
  const scopes = [row];
  let up = row;
  for (let i = 0; i < 3 && up.parentElement; i++) { up = up.parentElement; scopes.push(up); }
  scopes.push(document);
  for (const scope of scopes) {
    for (const el of Array.from(scope.querySelectorAll('button, [role="button"], [data-e2e], svg, div, span, i'))) {
      if (el === input || el.contains(input)) continue;
      if (input.contains(el)) continue;          // ★ 输入框内部的文字节点，一律不算
      const r = el.getBoundingClientRect();
      if (r.width < 14 || r.height < 14) { noteDrop('noRect', el, r); continue; }
      if (r.width > 160 || r.height > 80) { noteDrop('tooBig', el, r); continue; }
      const st = getComputedStyle(el);
      if (st.display === 'none' || st.visibility === 'hidden' || st.opacity === '0') { noteDrop('hidden', el, r); continue; }
      // ★ v1.4.5 修：这里以前是"必须落在输入框右侧"的硬条件，
      //   只要"输入框右边"算错一点（真机上就出现过 1362 vs 发送键 1346），
      //   整排按钮会被全部刷掉 → 日志「右侧候选: []」→ 只能退回按回车。
      //   现在改成：**离得太靠左才丢**，稍微压在输入框右边上的保留但扣分。
      let leftPenalty = 0;
      if (r.left < ir.left - 8) { noteDrop('leftOfInput', el, r); continue; }
      if (r.left < ir.right - 10) leftPenalty = 60;
      // ★ 纵向判断改成"整行的范围"，而不是"必须和输入框重叠"：
      //   评论内容一换行，输入框变高、发送键会被挤到下面；
      //   旧逻辑（要求重叠 35%）会把真正的发送键过滤掉 → 报"没找到发送键"。
      const rowRect = row.getBoundingClientRect();
      const bandTop = Math.min(ir.top, rowRect.top) - 30;
      const bandBottom = Math.max(ir.bottom, rowRect.bottom) + 60;
      const cy = r.top + r.height / 2;
      if (cy < bandTop || cy > bandBottom) { noteDrop('outOfBand', el, r); continue; }

      const txt = (el.textContent || '').trim();
      if (PLACEHOLDER_WORDS.some((k) => txt.indexOf(k) !== -1)) { noteDrop('placeholder', el, r); continue; }
      // ★ 按钮上不可能有一大段文字：真有就是评论内容/说明文字，别当发送键
      if (txt.length > 30) { noteDrop('longText', el, r); continue; }
      // ★ 排除"输入框右边的功能按钮"——尤其是 @（提及/好友）按钮：
      //   它和发送键长得几乎一样（透明底、含图标），以前会被误选中，
      //   于是"评论其实已经发出去了，程序又去点了一下 @"，复查就报失败。
      if (txt === '@' || txt.indexOf('@') >= 0) { noteDrop('atSign', el, r); continue; }
      const aria = String(el.getAttribute('aria-label') || '') + ' ' + String(el.getAttribute('title') || '');
      if (/@|提及|好友|表情|emoji/i.test(aria)) { noteDrop('atSign', el, r); continue; }

      let red = false;
      const bg = st.backgroundColor || '';
      const m = rgbRe.exec(bg);
      if (m) { const R = +m[1], G = +m[2], B = +m[3]; if (R > 170 && G < 120 && B < 130) red = true; }
      const bgVisible = bg !== '' && !/rgba?\(\s*0\s*,\s*0\s*,\s*0\s*,\s*0\s*\)/.test(bg) && bg !== 'transparent';

      const hasSvg = Boolean(el.querySelector('svg')) || el.tagName.toLowerCase() === 'svg';
      const isSpanWithClass = el.tagName.toLowerCase() === 'span' && String(el.className || '').trim() !== '';
      const isLastChild = el.parentElement && el.parentElement.lastElementChild === el;
      const inRightCta = Boolean(el.closest('.commentInput-right-ct, [class*="commentInput-right"], [class*="comment-input-right"]'));
      const cls = String(el.className || '');

      // =================★ v1.4.5 修：不能点"容器"，要点容器里真正的那个按钮 =================
      //  实测踩到的坑（2026-10-14 真机日志）：
      //    第一次选中 span.xxxx 36x36（真正的发送图标）→ 评论发出去了；
      //    补点那次却选中 div.commentInput-right-ct 72x36（**外层容器**，
      //    里面依次是 [图片][@][表情][发送]）→ 点在容器正中间的空白处 → 没发出去。
      //  原因：容器是"最靠右"的父节点，rightmost(+120) 和 inRightCta(+200) 都白送，
      //        分一下就比内部真按钮高 → 必须按**层级关系**纠偏，光靠分数不够。
      //  规则：
      //    ① wrapSameSize：容器和自己的某个子元素**几乎同尺寸**（子元素撑满容器）
      //       → 这是"套壳"，真按钮是里面那个 → 重罚。
      //    ② containsSmallerButton：容器里还有**尺寸落在按钮范围(14~160 x 14~80)内**的子元素
      //       → 说明它是个按钮排/容器，不是单个按钮 → 重罚（这一条就能拦住 72x36 那个）。
      //    ③ isLeafLike：自己就是叶子（没有元素子节点 / 就是 svg / 里面没有像按钮的子元素）
      //       → 明显加分，让 rightmost 只在"同层叶子之间"当排序依据。
      //    ④ inRightCta 从 +200 降到 +40：它只是"在输入行右侧"的弱信号，不该压过层级关系。
      //  排最后兜底：如果一个容器被排除后没有任何候选，仍然会用它（不至于退化成"找不到"）。
      const MIN_W = 14, MIN_H = 14, MAX_W = 160, MAX_H = 80;
      const btnSized = (rr) => rr.width >= MIN_W && rr.width <= MAX_W && rr.height >= MIN_H && rr.height <= MAX_H;
      let buttonKids = 0;
      let wrapSameSize = false;
      let childCount = 0;
      for (const kid of Array.from(el.children)) {
        if (kid === input || kid.contains(input)) continue;
        const kr = kid.getBoundingClientRect();
        if (kr.width <= 0 || kr.height <= 0) continue;
        childCount++;
        if (btnSized(kr)) buttonKids++;
        if (kr.width >= r.width - 4 && kr.height >= r.height - 4) wrapSameSize = true;
      }
      // ★ 关键：只有"里面还有**两个以上**像按钮的子元素"才算容器（按钮排）。
      //   只有一个子按钮的，那是"套壳按钮"（点了效果一样），不能罚，
      //   否则红底发送键会输给里面那个 18x18 的小图标。
      const containsSmallerButton = buttonKids >= 2;
      // wrapLike 也只能在"里面确实还有像按钮的子元素"时才当成套壳，且红底的一律不罚
      const wrapLike = wrapSameSize && buttonKids >= 1 && !red;
      const isLeafLike = !containsSmallerButton && !wrapLike;
      const clsSaysContainer = /container|wrapper|-wrap\b|right-ct|rightct/i.test(cls);

      // ★ 同层最靠右加分（rightmost）：只在"同一层的兄弟之间"比较，
      //   配合下面的 isLeafLike 一起用 —— 这样它只当"同层叶子之间"的排序依据。
      let rightmost = 0;
      try {
        const sibs = Array.from((el.parentElement || el).children);
        const rights = sibs.map((s) => s.getBoundingClientRect().right);
        if (rights.length && Math.round(r.right) >= Math.round(Math.max.apply(null, rights)) - 2) rightmost = 120;
      } catch (e) { rightmost = 0; }

      const looksButton = red || hasSvg || bgVisible || inRightCta || /send|submit|right-ct|btn/i.test(cls) ||
                          el.tagName.toLowerCase() === 'button' || el.getAttribute('role') === 'button';
      if (!looksButton) { noteDrop('notButton', el, r); continue; }   // ★ 既没底色又没图标又没按钮特征 → 不是发送键
      const mark = 's' + (n++);
      el.setAttribute('data-dsh-mark', mark);

      // ★ 真正"该点"的那个元素：如果候选是 <svg>/<path> 这种图标本体，
      //   点它容易落空（SVG 上的 pointer-events 可能是 none，事件其实是外层 span/div 接的）
      //   → 往上找到第一个"像按钮的祖先"（指针手型 / role=button / 自己带 svg）。
      //   没有任何限制：找不到就还是点候选自己。
      let clickEl = el;
      try {
        if (el.tagName.toLowerCase() === 'svg' || el.tagName.toLowerCase() === 'path' ||
            el.tagName.toLowerCase() === 'use' || el.tagName.toLowerCase() === 'i') {
          let p = el.parentElement;
          for (let k = 0; k < 4 && p && p !== row.parentElement; k++) {
            const ps = getComputedStyle(p);
            const pr = p.getBoundingClientRect();
            if (pr.width <= 0 || pr.height <= 0) break;
            if (pr.width > MAX_W + 40 || pr.height > MAX_H + 40) break;   // 太大就不是按钮了
            if (ps.cursor === 'pointer' || p.getAttribute('role') === 'button' ||
                p.tagName.toLowerCase() === 'button' || Boolean(p.querySelector('svg'))) {
              clickEl = p;
              break;
            }
            p = p.parentElement;
          }
        }
      } catch (e) { clickEl = el; }
      const clickMark = mark + 'c';
      if (clickEl !== el) clickEl.setAttribute('data-dsh-mark', clickMark);
      const cr = clickEl === el ? r : clickEl.getBoundingClientRect();

      cands.push({
        mark: mark,
        clickMark: clickMark,
        tag: el.tagName.toLowerCase(),
        clickTag: clickEl.tagName.toLowerCase(),
        clickCls: String(clickEl.className || '').slice(0, 60),
        clickW: Math.round(cr.width),
        clickH: Math.round(cr.height),
        clickLeft: Math.round(cr.left),
        clickTop: Math.round(cr.top),
        clickCx: Math.round(cr.left + cr.width / 2),
        clickCy: Math.round(cr.top + cr.height / 2),
        e2e: el.getAttribute('data-e2e') || '',
        role: el.getAttribute('role') || '',
        cls: String(el.className || '').slice(0, 60),
        bg: bg,
        red: red,
        hasSvg: hasSvg,
        text: txt.slice(0, 12),
        left: Math.round(r.left), right: Math.round(r.right), top: Math.round(r.top),
        width: Math.round(r.width), height: Math.round(r.height),
        // ★ 给 Python 侧日志看的"为什么选它/为什么排后面"
        isLeaf: isLeafLike,
        kids: childCount,
        btnKids: buttonKids,
        hasBtnKid: containsSmallerButton,
        wrapSame: wrapLike,
        clsContainer: clsSaysContainer,
        cx: Math.round(r.left + r.width / 2),
        cy: Math.round(r.top + r.height / 2),
        score: (inRightCta ? 40 : 0) + (red ? 100 : 0) + (isSpanWithClass ? 60 : 0) + (isLastChild ? 40 : 0) +
               (hasSvg ? 20 : 0) + (bgVisible ? 15 : 0) + rightmost - leftPenalty +
               (isLeafLike ? 120 : 0) -
               (containsSmallerButton && !red ? 200 : 0) -
               (wrapLike ? 260 : 0) -
               (clsSaysContainer && !red && (containsSmallerButton || wrapLike) ? 60 : 0),
      });
    }
    if (cands.length && scope !== document) break;   // 近的范围找到了就不用往外扩
  }
  cands.sort((a, b) => (b.score - a.score) || (b.right - a.right));
  // ★ 兜底：万一第一名还是个"容器"（里面有更小的按钮），把第一个"不是容器"的候选提上来。
  //   （某个版本的发送键真的只有容器一个节点时也不会因此找不到。）
  if (cands.length > 1 && (cands[0].hasBtnKid || cands[0].wrapSame)) {
    const leafIdx = cands.findIndex((c) => !c.hasBtnKid && !c.wrapSame);
    if (leafIdx > 0) {
      const pick = cands.splice(leafIdx, 1)[0];
      cands.unshift(pick);
    }
  }
  return {
    found: cands.length > 0,
    reason: cands.length ? '' : '输入框右侧没有找到像按钮的元素（已排除输入框内部）',
    inputRight: Math.round(ir.right),
    inputTop: Math.round(ir.top),
    inputBottom: Math.round(ir.bottom),
    rowTag: row.tagName.toLowerCase(),
    rowCls: String(row.className || '').slice(0, 60),
    rowWidth: Math.round(row.getBoundingClientRect().width),
    rowHeight: Math.round(row.getBoundingClientRect().height),
    drop: drop,          // ★ 每个筛选项刷掉了多少个（排查"右侧候选: []"用）
    dropped: dropped,    // ★ 最近 8 个被刷掉的元素长什么样
    candidates: cands.slice(0, 20),
    best: cands.length ? cands[0].mark : '',
    // ★ 一句话说明选中的是什么：容器 / 叶子按钮（写进 INFO 日志，方便一眼看出）
    bestWhy: cands.length
      ? (cands[0].red ? '红底图标按钮' :
         (cands[0].hasBtnKid || cands[0].wrapSame) ? '⚠ 兜底用了容器（里面还有更小的按钮）' :
         cands[0].isLeaf ? '叶子按钮（内部没有别的按钮）' : '近似按钮')
      : '',
  };
}
"""

# 评论区探针：把「输入行」容器和行内按钮结构 dump 出来（只读，不发送）
COMMENT_PANEL_PROBE_JS = r"""
() => {
  const input = document.querySelector(
    '[data-e2e="comment-input"], div[contenteditable="true"], textarea[placeholder*="评论"], input[placeholder*="评论"]'
  );
  if (!input) {
    // 没找到输入框时，把现场信息一起吐出来，方便定位（尤其是 /note/ 图文页结构不同）
    const e2eList = [];
    for (const el of Array.from(document.querySelectorAll('[data-e2e]'))) {
      const v = el.getAttribute('data-e2e');
      if (v && e2eList.indexOf(v) === -1) e2eList.push(v);
    }
    const editables = Array.from(document.querySelectorAll('div[contenteditable], textarea, input')).map((el) => ({
      tag: el.tagName.toLowerCase(),
      ce: el.getAttribute('contenteditable') || '',
      role: el.getAttribute('role') || '',
      cls: String(el.className || '').slice(0, 60),
      placeholder: el.getAttribute('placeholder') || '',
      visible: Boolean(el.offsetParent),
      w: Math.round(el.getBoundingClientRect().width),
      h: Math.round(el.getBoundingClientRect().height),
    }));
    const commentish = Array.from(document.querySelectorAll('[data-e2e*="comment"], [class*="comment"]'))
      .slice(0, 25)
      .map((el) => ({
        tag: el.tagName.toLowerCase(),
        e2e: el.getAttribute('data-e2e') || '',
        cls: String(el.className || '').slice(0, 60),
        text: (el.textContent || '').replace(/\s+/g, ' ').trim().slice(0, 40),
        visible: Boolean(el.offsetParent),
      }));
    return {
      found: false,
      reason: '没找到评论输入框（面板可能没打开）',
      path: location.pathname,
      e2eList: e2eList.slice(0, 100),
      editables: editables.slice(0, 25),
      commentish: commentish,
    };
  }

  let row = input;
  for (let i = 0; i < 8 && row.parentElement; i++) {
    row = row.parentElement;
    const rr = row.getBoundingClientRect();
    if (rr.width > 240 && rr.height >= 28 && rr.height <= 140) break;
  }

  const ir = input.getBoundingClientRect();
  const cands = [];
  for (const el of Array.from(row.querySelectorAll('button, [role="button"], [data-e2e], svg, div, span, i'))) {
    if (el === input || el.contains(input)) continue;
    const r = el.getBoundingClientRect();
    if (r.width < 10 || r.height < 10) continue;
    const st = getComputedStyle(el);
    cands.push({
      tag: el.tagName.toLowerCase(),
      e2e: el.getAttribute('data-e2e') || '',
      role: el.getAttribute('role') || '',
      cls: String(el.className || '').slice(0, 70),
      bg: st.backgroundColor || '',
      hasSvg: Boolean(el.querySelector('svg')) || el.tagName.toLowerCase() === 'svg',
      text: (el.textContent || '').trim().slice(0, 16),
      left: Math.round(r.left), right: Math.round(r.right), top: Math.round(r.top),
      width: Math.round(r.width), height: Math.round(r.height),
    });
  }
  return {
    found: true,
    inputTag: input.tagName.toLowerCase(),
    inputE2e: input.getAttribute('data-e2e') || '',
    inputRight: Math.round(ir.right),
    rowTag: row.tagName.toLowerCase(),
    rowCls: String(row.className || '').slice(0, 80),
    rowHtml: row.outerHTML.slice(0, 14000),
    candidates: cands.slice(0, 80),
  };
}
"""

COMMENT_ITEM_SELECTORS: list[str] = [
    '[data-e2e="comment-item"]',
    'div[class*="comment-item"]',
]

COMMENT_AUTHOR_SELECTORS: list[str] = [
    '[data-e2e="comment-item"] a[href*="/user/"]',
    'div[class*="comment-item"] a[href*="/user/"]',
]

# 评论排序切到「按时间」，自己刚发的评论会排第一条
COMMENT_SORT_TIME_SELECTORS: list[str] = [
    'text=按时间',
    'div[role="button"]:has-text("按时间")',
]

# 收藏时可能弹出的「选择收藏夹」面板
COLLECT_PANEL_HINTS: list[str] = ["收藏夹", "新建收藏夹", "全部收藏"]
COLLECT_PANEL_ITEM_SELECTORS: list[str] = [
    'text=默认收藏夹',
    'div[class*="collect"] div[class*="item"]',
    'div[class*="collect"] li',
    'div[class*="modal"] div[class*="item"]',
]

# 「我的」个人页 / 昵称
SELF_PROFILE_URL = "https://www.douyin.com/user/self"
MY_NICKNAME_SELECTORS: list[str] = [
    '[data-e2e="user-info-name"]',
    'h1[class*="name"]',
    'div[class*="user-info"] h1',
    'div[class*="nickname"]',
]


# ============================================================
#  注入脚本
# ============================================================

# 读当前正在播放的作品信息（全屏信息流靠这个，不依赖任何链接）
READ_CURRENT_VIDEO_JS = r"""
() => {
  const pick = (el) => el ? (el.textContent || '').replace(/\s+/g, ' ').trim() : '';
  const vidEl = document.querySelector('[data-e2e="feed-active-video"][data-e2e-vid]');
  const infoEl = document.querySelector('[data-e2e="video-info"][data-e2e-aweme-id]');
  const nickEl = document.querySelector('[data-e2e="feed-video-nickname"]');
  const descEl = document.querySelector('[data-e2e="video-desc"]');

  let awemeId = '';
  if (vidEl) awemeId = vidEl.getAttribute('data-e2e-vid') || '';
  if (!awemeId && infoEl) awemeId = infoEl.getAttribute('data-e2e-aweme-id') || '';

  let authorUrl = '';
  // 作者名在新版页面里是 div（不是链接），所以要多找几个地方
  const linkSelectors = [
    '[data-e2e="video-info"] a[href*="/user/"]',
    '[data-e2e="feed-video-nickname"] a[href*="/user/"]',
    '[data-e2e="video-avatar"] a[href*="/user/"]',
    '[data-e2e="feed-active-video"] a[href*="/user/"]',
    'a[href*="/user/"]',
  ];
  for (const sel of linkSelectors) {
    const a = document.querySelector(sel);
    if (a && a.href && a.href.indexOf('/user/self') === -1) { authorUrl = a.href; break; }
  }

  const nick = pick(nickEl).replace(/^@/, '').trim();

  return {
    aweme_id: awemeId,
    author: nick.slice(0, 60),
    author_url: authorUrl,
    title: pick(descEl).slice(0, 120),
    has_follow_button: Boolean(document.querySelector('[data-e2e="feed-follow-icon"]')),
    url: location.href,
    path: location.pathname,
    ready: Boolean(document.querySelector('[data-e2e="video-info"]')),
  };
}
"""

# 作品卡片链接扫描（个人主页九宫格 —— 注意作品可能是 /note/ 图文或 /video/ 视频）
PROFILE_WORK_SCOPE = '[data-e2e="user-post-list"]'

#: ★ v1.0.2：主页"扫不到作品"时的现场诊断（每个选择器各命中几个 + 页面规模）
#: 用户反馈过"主页偶尔扫到 0 条作品" —— 光看日志定位不了，得知道当时页面上有什么。
PROFILE_SCAN_DIAG_JS = r"""
() => {
  const count = (sel) => { try { return document.querySelectorAll(sel).length; } catch (e) { return -1; } };
  const pick = (sel) => { try { const el = document.querySelector(sel); return el ? true : false; } catch (e) { return false; } };
  const scope = document.querySelector('[data-e2e="user-post-list"]');
  const texts = [];
  if (scope) {
    for (const el of Array.from(scope.querySelectorAll('div,span,li,a')).slice(0, 40)) {
      let own = '';
      try { for (const n of Array.from(el.childNodes || [])) if (n.nodeType === 3) own += n.nodeValue || ''; } catch (e) {}
      own = String(own).replace(/\s+/g, ' ').trim();
      if (own && own.length <= 12 && texts.indexOf(own) < 0) texts.push(own);
      if (texts.length > 12) break;
    }
  }
  return {
    url: location.href,
    title: document.title,
    bodyLen: (document.body ? (document.body.innerText || '').length : 0),
    hasScope: !!scope,
    scopeText: scope ? String(scope.textContent || '').replace(/\s+/g, ' ').slice(0, 160) : '',
    scopeInnerText: scope ? (scope.innerText || '').replace(/\s+/g, ' ').slice(0, 160) : '',
    scopeTexts: texts,
    hits: {
      scope: count('[data-e2e="user-post-list"]'),
      note_links_all: count('a[href*="/note/"]'),
      video_links_all: count('a[href*="/video/"]'),
      links_in_scope: scope ? scope.querySelectorAll('a[href*="/note/"], a[href*="/video/"]').length : 0,
      li_in_scope: scope ? scope.querySelectorAll('li').length : 0,
      img_in_scope: scope ? scope.querySelectorAll('img').length : 0,
      user_detail: count('[data-e2e="user-detail"]'),
      user_info: count('[data-e2e="user-info"]'),
      tab_like: count('[data-e2e="user-tab-like"], [data-e2e="user-tab-post"]'),
      login_dialog: count('[data-e2e="login-dialog"], [class*="login"]'),
      captcha_like: count('[class*="captcha" i], [id*="captcha" i]'),
      skeleton: count('[class*="skeleton" i], [class*="loading" i]'),
    },
    hasLoginButton: pick('[data-e2e="login-button"]'),
  };
}
"""

#: ★ v1.0.6：「今天的新作品」判定用的**时间文案正则**（JS 源码，网页端也用同一套）。
#: 真机校准（2026-10-16）结论：作者主页九宫格里**没有**发布时间文案，
#: 所以 SCAN_PROFILE_WORKS_JS 里的 time_text 几乎总是空串；
#: 真正能读到时间文案的地方是**作品详情页**（见 WORK_PUBLISH_TIME_JS，
#: 真机命中 `发布时间：2026-07-11 20:07:16`）。
#: 这里仍然留着"卡片上若有时间文案就先用它"的能力（站点改版后可能又有了）。
TIME_TEXT_RE_SRC = (
    r"(刚刚|刚才|刚刚发布|今天\s*\d{1,2}:\d{1,2}|今天|"
    r"\d{1,3}\s*秒前|\d{1,3}(?:\.\d+)?\s*分钟前|\d{1,3}(?:\.\d+)?\s*小时前|"
    r"昨天|前天|\d{1,4}\s*天前|\d{1,3}\s*周前|\d{1,3}\s*个月前|\d{1,4}\s*年前|"
    r"发布时间[：:]\s*\d{4}-\d{1,2}-\d{1,2}([ T]\d{1,2}:\d{1,2}(:\d{1,2})?)?|"
    r"\d{4}-\d{1,2}-\d{1,2}(\s+\d{1,2}:\d{1,2}(:\d{1,2})?)?|"
    r"\d{1,2}-\d{1,2}|\d{1,2}月\d{1,2}日)"
)

#: ★ v1.0.9：**严格**的时间文案正则 —— 只有"整段就是一个时间"才算（标题里含"今天"绝不算）。
#: 用来在作者行里挑出时间那一段（用户截图：`@哄不好的咪咪 · 14小时前` 里 `·` 后面那段）。
TIME_STRICT_RE_SRC = (
    r"^(?:刚刚|刚才|刚刚发布|刚刚更新|"
    r"今天(?:\s*\d{1,2}:\d{1,2})?|"
    r"昨天(?:\s*\d{1,2}:\d{1,2})?|前天(?:\s*\d{1,2}:\d{1,2})?|"
    r"\d{1,3}\s*秒前|"
    r"\d{1,3}(?:\.\d+)?\s*分钟前|"
    r"\d{1,3}(?:\.\d+)?\s*小时前|"
    r"\d{1,4}\s*天前|\d{1,3}\s*(?:周|星期)前|\d{1,3}\s*个?月前|\d{1,4}\s*年前|"
    r"\d{4}-\d{1,2}-\d{1,2}(?:[ T]\d{1,2}:\d{1,2}(?::\d{1,2})?)?|"
    r"\d{1,2}-\d{1,2}|"
    r"\d{1,2}月\d{1,2}日)$"
)

SCAN_PROFILE_WORKS_JS = r"""
() => {
  const scope = document.querySelector('[data-e2e="user-post-list"]') || document;
  // ★ v1.0.6：卡片上的"时间文案"判据（真机 2026-10-16 校准：作者主页九宫格里**没有**
  //   发布时间，所以这里平时读到的是空串；哪天真读到了就当作"今天/不是今天"的第一手判据）。
  const TIME = new RegExp("@@TIME_TEXT_RE@@");
  const out = [];
  const seen = {};
  const linkSel = 'a[href*="/note/"], a[href*="/video/"], a[href*="/user/"]';
  for (const a of Array.from(scope.querySelectorAll(linkSel))) {
    const m = /\/(note|video)\/(\d{6,})/.exec(a.getAttribute('href') || a.href || '');
    if (!m) continue;
    const kind = m[1];
    const id = m[2];
    if (seen[id]) continue;
    const r = a.getBoundingClientRect();
    if (r.width < 40 || r.height < 40) continue;
    const li = a.closest('li') || a.parentElement;

    // 标题：封面图 alt 形如 "作者：标题"
    let title = '';
    const img = a.querySelector('img');
    if (img) title = (img.getAttribute('alt') || '').trim();
    const sep = title.search(/[：:]/);
    if (sep > 0) title = title.slice(sep + 1).trim();

    // ★ 置顶判定要"多路取证"：抖音的角标不一定挂在 aria-label 上，
    //   有的挂在文字"置顶"、有的挂在 class 里的 top/pin，所以逐个都查一遍。
    let pinned = false;
    let pinReason = '';
    const box = li || a.parentElement || a;
    if (box) {
      const al = box.querySelector('[aria-label*="置顶"]') || (box.getAttribute && (box.getAttribute('aria-label') || '').indexOf('置顶') >= 0 ? box : null);
      if (al) { pinned = true; pinReason = 'aria-label'; }
      if (!pinned) {
        const t = (box.innerText || '').replace(/\s+/g, '');
        if (t.indexOf('置顶') >= 0) { pinned = true; pinReason = '文字'; }
      }
      if (!pinned) {
        const els = [box].concat(Array.from(box.querySelectorAll('*')));
        for (const el of els) {
          const s = (String(el.className || '') + ' ' + String(el.getAttribute && (el.getAttribute('data-e2e') || '') || '')).toLowerCase();
          if (/(^|[^a-z])(top|pin|sticky)([^a-z]|$)/.test(s)) { pinned = true; pinReason = 'class:' + s.slice(0, 24); break; }
        }
      }
    }

    // ★ v1.0.6：顺手读一下这张卡片上的"时间文案"（拿不到就是空串，绝不猜）
    let timeText = '';
    if (box) {
      const texts = [];
      for (const el of Array.from(box.querySelectorAll('*')).slice(0, 60)) {
        let own = '';
        try { for (const n of Array.from(el.childNodes || [])) if (n.nodeType === 3) own += n.nodeValue || ''; } catch (e) {}
        own = String(own).replace(/\s+/g, ' ').trim();
        if (own && own.length <= 24) texts.push(own);
        if (texts.length > 40) break;
      }
      for (const t of texts) {
        if (TIME.test(t)) { timeText = t; break; }
      }
    }

    seen[id] = 1;
    out.push({
      aweme_id: id,
      kind: kind,
      url: 'https://www.douyin.com/' + kind + '/' + id,
      title: title.slice(0, 80),
      pinned: pinned,
      pinReason: pinReason,
      top: r.top,
      left: r.left,
      time_text: timeText,
    });
  }
  out.sort((x, y) => (x.top - y.top) || (x.left - y.left));
  return out;
}
""".replace("@@TIME_TEXT_RE@@", json.dumps(TIME_TEXT_RE_SRC, ensure_ascii=False)[1:-1])

#: ★ v1.0.6：作品详情页（"推荐版式"）里的**发布时间文案**。（"只盯今天的新作品"靠它判定）
#:
#: 真机校准（2026-10-16，acc-demo-0001 / 目标主页 MS4wLjABAAAAME2tC…）命中：
#:     `发布时间：2026-07-11 20:07:16`
#:     选择器路径 div > div.daVla2m7 > div.RZ5JZlz_ > span.mbFdUIBS
#: 注意：**评论区**里的相对时间（"23小时前·河北"）不是发布时间，必须排除掉，
#: 所以下面只扫正文/作者信息区（排除 [data-e2e="comment-list"] 与 class 含 comment 的容器）。
WORK_PUBLISH_TIME_JS = r"""
() => {
  const out = { timeText: '', source: '', date: '', time: '', candidates: [] };
  const ABS = /发布时间[：:]\s*(\d{4})-(\d{1,2})-(\d{1,2})(?:[ T](\d{1,2}):(\d{1,2})(?::(\d{1,2}))?)?/;
  const REL = new RegExp("@@TIME_TEXT_RE@@");
  const bad = (el) => {
    try {
      if (!el || !el.closest) return false;
      if (el.closest('[data-e2e="comment-list"], [data-e2e="comment-item"]')) return true;
      for (let cur = el; cur && cur.getAttribute; cur = cur.parentElement) {
        const s = (String(cur.className || '') + ' ' + String(cur.getAttribute('data-e2e') || '')).toLowerCase();
        if (s.indexOf('comment') >= 0 || s.indexOf('conversation') >= 0) return true;
      }
    } catch (e) {}
    return false;
  };
  const own = (el) => {
    let t = '';
    try { for (const n of Array.from(el.childNodes || [])) if (n.nodeType === 3) t += n.nodeValue || ''; } catch (e) {}
    return String(t).replace(/\s+/g, ' ').trim();
  };
  const els = Array.from(document.querySelectorAll('span,p,div,a,time'));
  // ① 首选：明确的"发布时间：YYYY-MM-DD HH:MM:SS"（真机命中的就是这种）
  for (const el of els) {
    if (bad(el)) continue;
    const t = own(el);
    // 有些实现把整段时间放在一个容器里（自己没文本、子元素有）→ 允许 innerText 兜底
    const t2 = t || String(el.innerText || '').replace(/\s+/g, ' ').trim();
    if (!t2 || t2.length > 40) continue;
    const m = ABS.exec(t2);
    if (m) {
      const pad = (n) => (String(n).length < 2 ? '0' + n : String(n));
      out.timeText = t2;
      out.source = '发布时间';
      out.date = m[1] + '-' + pad(m[2]) + '-' + pad(m[3]);
      out.time = m[4] ? pad(m[4]) + ':' + pad(m[5]) + (m[6] ? ':' + pad(m[6]) : '') : '';
      out.candidates.push({ text: t2, by: '发布时间' });
      return out;
    }
  }
  // ② 其次：time 元素 / data-e2e 里带 time|publish|create 的元素上的**时间文案**
  //    ★ 这里必须"整段就是时间文案"才认（用 REL 全文匹配），绝不拿标题/简介去猜 ——
  //      真机踩过的坑：视频标题「今天元宵节」被当成了"今天发布"（2026-10-16 修复）。
  for (const el of els) {
    if (bad(el)) continue;
    const e2e = String((el.getAttribute && el.getAttribute('data-e2e')) || '').toLowerCase();
    const isTime = el.tagName && el.tagName.toLowerCase() === 'time';
    if (!isTime && e2e.indexOf('time') < 0 && e2e.indexOf('publish') < 0 && e2e.indexOf('create') < 0) continue;
    const t = own(el) || String(el.innerText || '').replace(/\s+/g, ' ').trim();
    if (!t || t.length > 24 || !REL.test(t)) continue;
    const m = t.match(REL);
    if (!m || m[0] !== t) continue;          // 必须整段就是时间文案
    out.timeText = t;
    out.source = isTime ? 'time 元素' : ('data-e2e=' + e2e);
    out.candidates.push({ text: t, by: out.source });
    return out;
  }
  return out;
}
""".replace("@@TIME_TEXT_RE@@", json.dumps(TIME_TEXT_RE_SRC, ensure_ascii=False)[1:-1])


#: ★ v1.0.9：**作品页左下角作者信息行的时间** —— 「只盯新作品」的唯一第一手时间来源。
#:
#: 用户原话（截图证据）：「点进最新作品 → **检测左下角目标账号昵称右边的时间**」，
#: 截图里那一段是 `@哄不好的咪咪 · 14小时前`。
#:
#: **真机 dump 校准（2026-10-16，debug/20261016-1027*-v109-work-detail.html）**：
#: 作品页（推荐版式）左下的作者行结构是
#:     `<div class="account">`
#:       `<div class="account-name" data-e2e="feed-video-nickname">@示例账号</div>`
#:       `<div class="video-create-time"><span class="time">· 7月11日</span></div>`   ← 时间在这里
#:       `<div class="account-card">…图文/视频…</div>`
#:     外层 `<div id="video-info-wrap" data-e2e="video-info" data-e2e-aweme-id="<aweme_id>">`
#: 所以这里按顺序取证（真实属性优先，文案兜底）：
#:   ① `[data-e2e="video-info"]` 里**第一个** `.video-create-time` / `span.time`（真机命中的就是它）
#:      —— 取**整段**（`· 7月11日`），由 Python 侧 `split_author_time_text` 切 `·` 后面那段；
#:   ② `[data-e2e="feed-video-nickname"]` / `.account` / `.account-name` 的**兄弟或父容器**里找时间；
#:   ③ 页面上所有"整段就是时间文案"（严格正则）的元素里挑**最靠左下角**的；
#:   ④ 兜底：页面任意带 `·` 的文本，切 `·` 后面那段（仍要严格正则验一遍，
#:      `3月前·重庆` 这种会取到 `重庆` → 验不过就丢掉，绝不猜）。
#: 返回 `{timeText, source, rawRow, candidates}`；读不出来就是空串（调用方一律"不做"）。
WORK_AUTHOR_TIME_JS = r"""
() => {
  const out = { timeText: '', source: '', rawRow: '', candidates: [] };
  const STRICT = new RegExp(@@TIME_STRICT@@);
  const DOT = /[·・•‧]/;
  const vw = (window.innerWidth || document.documentElement.clientWidth || 1440);
  const vh = (window.innerHeight || document.documentElement.clientHeight || 900);
  const inView = (r) => (r.width > 0 && r.height > 0 && r.bottom > 4 && r.top < vh - 4 && r.right > 4 && r.left < vw - 4);
  const bad = (el) => {
    try {
      if (!el || !el.closest) return true;
      if (el.closest('[data-e2e="comment-list"], [data-e2e="comment-item"]')) return true;
      for (let cur = el; cur && cur.getAttribute; cur = cur.parentElement) {
        const s = (String(cur.className || '') + ' ' + String(cur.getAttribute('data-e2e') || '')).toLowerCase();
        if (s.indexOf('comment') >= 0 || s.indexOf('conversation') >= 0) return true;
      }
    } catch (e) { return true; }
    return false;
  };
  const own = (el) => {
    let t = '';
    try { for (const n of Array.from(el.childNodes || [])) if (n.nodeType === 3) t += n.nodeValue || ''; } catch (e) {}
    return String(t).replace(/\s+/g, ' ').trim();
  };
  const txt = (el) => own(el) || String(el.innerText || '').replace(/\s+/g, ' ').trim();
  // 一行文本 → 时间文案：整段就匹配 → 直接用；否则切 `·`，在 `·` **后面**第一段里挑时间文案
  //   ⚠ 不要在这里用 STRICT.exec()：这个正则在别处可能带 g 标志，lastIndex 会串味（会偶发匹配不上）
  //   真机形态：`@示例账号 · 7月11日 图文` / `@昵称 · 14小时前` → 目标 = `7月11日` / `14小时前`
  const timeIn = (t) => {
    const s = String(t || '').replace(/^[\s·]+|[\s·]+$/g, '').trim();
    return (s && s.length <= 14 && STRICT.test(s)) ? s : '';
  };
  const pick = (raw) => {
    const s = String(raw || '').replace(/\s+/g, ' ').trim();
    if (!s || s.length > 60) return '';
    if (DOT.test(s)) {
      const parts = s.split(DOT).map((x) => x.trim()).filter((x) => x);
      for (const seg of parts.slice(1)) {
        const hit = timeIn(seg);
        if (hit) return hit;
      }
      for (const seg of parts) {
        for (const tok of seg.split(/[\s\u3000]+/)) {
          const hit = timeIn(tok);
          if (hit) return hit;
        }
      }
    }
    for (const tok of s.split(/[\s\u3000]+/)) {
      const hit = timeIn(tok);
      if (hit) return hit;
    }
    const whole = timeIn(s);
    return whole || '';
  };
  const take = (el, raw, src) => {
    const seg = pick(raw);
    if (!seg) return false;
    out.timeText = seg;
    out.source = src;
    out.rawRow = String(raw || '').replace(/\s+/g, ' ').trim().slice(0, 140);
    out.candidates.push({ text: seg, by: src });
    return true;
  };

  // ---------- ① 作品页左下角作者行（真机校准：video-info → .video-create-time → span.time） ----------
  //   真机上作品页是**多张卡片的长列表**（每张都有自己的作者行），所以：
  //   先收集全部作者行，按"在视口里 / 位置"排序，再**逐个**试（否则会拿到隐藏卡片那一行的破文本）
  const rowScore = (r) => {
    let base = 0;
    if (inView(r)) base += 10000 - Math.abs(r.top - vh * 0.8) - Math.abs(r.left - vw * 0.15);
    else base = -Math.abs(r.top);
    return base;
  };
  const rowsWithPos = [];
  try {
    const seen = new Set();
    for (const sel of ['[data-e2e="video-info"]', '#video-info-wrap',
                       '[data-e2e="feed-video-nickname"]', '.account']) {
      for (const el of Array.from(document.querySelectorAll(sel))) {
        if (!el || seen.has(el) || bad(el)) continue;
        seen.add(el);
        rowsWithPos.push({ el: el, r: el.getBoundingClientRect() });
      }
    }
  } catch (e) {}
  rowsWithPos.sort((a, b) => rowScore(b.r) - rowScore(a.r));
  for (const row of rowsWithPos.slice(0, 12)) {
    if (bad(row.el)) continue;
    for (const sel of ['.video-create-time span.time', '.video-create-time', 'span.time',
                       '[class*="create-time" i]', 'time']) {
      const el = row.el.querySelector ? row.el.querySelector(sel) : null;
      if (!el || bad(el)) continue;
      if (take(el, txt(el), '作者行(' + sel + ')')) return out;
    }
    // 整个作者行文本（`@昵称 · 14小时前 图文`）→ 切 `·` 后面那段
    const rawRow = String(row.el.innerText || '').replace(/\s+/g, ' ').trim();
    if (rawRow && rawRow.length <= 90 && take(row.el, rawRow, '作者行整段')) return out;
  }

  // ---------- ② 全页"整段就是时间"的元素里，挑最靠左下的那个 ----------
  let best = null;
  try {
    for (const el of Array.from(document.querySelectorAll('span,p,div,time,a,em,i'))) {
      if (bad(el)) continue;
      const t = txt(el);
      if (!t || t.length > 26) continue;
      const seg = pick(t);
      if (!seg || !STRICT.test(seg)) continue;       // 只认"这段能整段当时间文案"
      const r = el.getBoundingClientRect();
      if (!inView(r)) continue;
      const leftish = (vw * 0.62 - r.left);
      const lowish = (r.top - vh * 0.45);
      // 干净（整段就是时间）优先，其次越靠左下越好
      const clean = (seg === t) ? 400 : 0;
      const score = 1000 + clean + Math.max(0, leftish) + Math.max(0, lowish) - r.top * 0.05;
      if (!best || score > best.score) best = { t: t, r: r, el: el, score: score };
    }
  } catch (e) {}
  if (best) { take(best.el, best.t, '左下角时间元素(' + best.el.tagName.toLowerCase() + ')'); return out; }

  // ---------- ③ 兜底：左下角那块里带 `·` 的文本 ----------
  try {
    for (const el of Array.from(document.querySelectorAll('span,p,div,a'))) {
      if (bad(el)) continue;
      const r = el.getBoundingClientRect();
      if (!inView(r) || r.left > vw * 0.55 || r.top < vh * 0.3) continue;
      const raw = String(el.innerText || '').replace(/\s+/g, ' ').trim();
      if (!raw || raw.length > 60 || !DOT.test(raw)) continue;
      if (take(el, raw, '左下角·后面(兜底)')) return out;
    }
  } catch (e) {}
  return out;
}
""".replace("@@TIME_STRICT@@", json.dumps(TIME_STRICT_RE_SRC, ensure_ascii=False))


# 读动作按钮状态：data-e2e-state 优先，其次颜色/class
READ_STATE_JS = r"""
(sel) => {  const el = document.querySelector(sel);
  if (!el) return { state: 'missing', found: false, signals: ['元素不存在'], tokens: [], colors: [] };

  const signals = [];
  const e2eState = (el.getAttribute('data-e2e-state') || '').trim();
  const e2eName = (el.getAttribute('data-e2e') || '').trim();
  if (e2eState) signals.push('data-e2e-state=' + e2eState);

  // class 名
  const tokens = [];
  const collect = (n) => {
    if (!n) return;
    let c = n.className;
    if (c && typeof c === 'object' && 'baseVal' in c) c = c.baseVal;
    if (typeof c === 'string') tokens.push(...c.split(/\s+/).filter(Boolean));
  };
  collect(el);
  el.querySelectorAll('svg, use, path, i, span, div').forEach(collect);

  // 颜色：抖音红 ≈ rgb(254,44,85) 表示已激活；★ v1.0.15：收藏的星变黄 ≈ rgb(255,193,7)
  const colors = [];
  const fills = [];
  const grab = (n) => {
    if (!n || !n.getAttribute) return;
    const fill = n.getAttribute('fill');
    if (fill && fill !== 'none' && fill !== 'currentColor') { colors.push(fill); fills.push(fill); }
    const st = getComputedStyle(n);
    if (st.fill && st.fill !== 'none') { colors.push(st.fill); fills.push(st.fill); }
    if (st.color) colors.push(st.color);
  };
  grab(el);
  el.querySelectorAll('svg, use, path').forEach(grab);

  const rgbRe = /rgba?\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)/;
  const hexRe = /^#([0-9a-f]{6})$/i;
  const seen = {};
  let redish = '', grayish = '', yellowish = '';
  for (const c of colors) {
    const key = String(c).toLowerCase();
    if (seen[key]) continue;
    seen[key] = 1;
    let r, g, b;
    const m = rgbRe.exec(String(c));
    if (m) { r = +m[1]; g = +m[2]; b = +m[3]; }
    else {
      const h = hexRe.exec(String(c));
      if (h) { r = parseInt(h[1].slice(0, 2), 16); g = parseInt(h[1].slice(2, 4), 16); b = parseInt(h[1].slice(4, 6), 16); }
    }
    if (r === undefined) continue;
    if (r > 170 && g < 120 && b < 130 && r - g > 60) redish = redish || String(c);
    if (Math.abs(r - g) < 26 && Math.abs(g - b) < 26 && r > 130) grayish = grayish || String(c);
    // ★ v1.0.15（任务 B）：收藏的星变**黄/金**（255,193,7 一类）—— R、G 都高、B 明显低
    if (r > 170 && g > 140 && b < 130 && (r - b) > 70 && (g - b) > 50) yellowish = yellowish || String(c);
  }
  if (redish) signals.push('红=' + redish);
  if (yellowish) signals.push('黄=' + yellowish);
  if (grayish) signals.push('灰=' + grayish);

  // 用 class / 颜色推断（data-e2e-state 没给出结论时的兜底）
  let state = 'unknown';
  const activeToken = tokens.find(t => /digged|liked|selected|checked|active/i.test(t) && !/no-|un/i.test(t));
  if (activeToken) { state = 'active'; signals.push('类名=' + activeToken); }
  else if (redish) { state = 'active'; signals.push('判定=红色图标'); }
  else if (grayish) { state = 'inactive'; signals.push('判定=灰白图标'); }

  return {
    state: state,
    found: true,
    e2eState: e2eState,
    e2eName: e2eName,
    signals: signals,
    tokens: tokens.slice(0, 24),
    colors: Array.from(new Set(colors)).slice(0, 10),
    color: colors[0] || '',
    fill: fills[0] || '',
    red: redish || '',
    yellow: yellowish || '',
  };
}
"""

# 兜底扫描：按 data-e2e 属性里的关键词找按钮（抖音改名字时靠它接住）
SCAN_ACTIONS_JS = r"""
(keywords) => {
  document.querySelectorAll('[data-dsh-mark]').forEach(el => el.removeAttribute('data-dsh-mark'));
  const out = [];
  let n = 0;
  for (const el of Array.from(document.querySelectorAll('[data-e2e]'))) {
    const name = (el.getAttribute('data-e2e') || '').toLowerCase();
    if (!keywords.some(k => name.includes(k))) continue;
    const r = el.getBoundingClientRect();
    if (r.width < 8 || r.height < 8) continue;
    const st = getComputedStyle(el);
    if (st.display === 'none' || st.visibility === 'hidden' || st.opacity === '0') continue;
    if (r.bottom <= 0 || r.right <= 0 || r.top >= innerHeight || r.left >= innerWidth) continue;
    const mark = 'k' + (n++);
    el.setAttribute('data-dsh-mark', mark);
    out.push({
      mark: mark, name: name,
      stateText: (el.getAttribute('data-e2e-state') || ''),
      left: r.left, top: r.top, right: r.right, bottom: r.bottom,
    });
  }
  return out;
}
"""

# 找评论输入框的"占位区"并打标记。
# 图文页（/note/）在点击之前**根本没有 contenteditable**，占位文案是一个 span，
# 必须先点它，React 才会把 Draft 编辑器换进来。
FIND_PLACEHOLDER_JS = r"""
() => {
  document.querySelectorAll('[data-dsh-mark]').forEach(el => el.removeAttribute('data-dsh-mark'));
  const TEXTS = ['留下你的精彩评论吧', '说点什么', '善语结善缘', '发布你的评论'];
  for (const el of Array.from(document.querySelectorAll('span, div, p'))) {
    const t = (el.textContent || '').trim();
    if (!t || t.length > 16) continue;
    if (!TEXTS.some(k => t.indexOf(k) !== -1)) continue;
    const r = el.getBoundingClientRect();
    if (r.width < 30 || r.height < 10) continue;
    if (!el.offsetParent) continue;
    el.setAttribute('data-dsh-mark', 'ph');
    return { mark: 'ph', text: t, how: 'placeholder-text' };
  }
  // 兜底：直接标记"输入行容器"（点它同样能唤醒编辑器）
  const box = document.querySelector('.comment-input-inner-container');
  if (box) {
    const r = box.getBoundingClientRect();
    if (r.width > 150 && r.height > 20 && box.offsetParent) {
      box.setAttribute('data-dsh-mark', 'ph');
      return { mark: 'ph', text: '(输入行容器)', how: 'container' };
    }
  }
  return { mark: '' };
}
"""

# ------------------------------------------------------------
#  横向动作栏（PC 视频详情页 /video/<id>）
#  实测：这一版页面的动作按钮是 Lottie 动画 SVG，**没有任何 data-e2e / 文字 / aria-label**
#        只能按位置认；从左到右固定是：点赞、评论、收藏、分享
#        但「是否已点赞/已收藏」仍可从隐藏的 0x0 元素里读到（data-e2e-state）
# ------------------------------------------------------------
HORIZONTAL_BAR_ORDER = ["like", "comment", "collect", "share"]

HIDDEN_STATE_SELECTORS = {
    "like": '[data-e2e="video-player-digg"]',
    "collect": '[data-e2e="video-player-collect"]',
}

FIND_HORIZONTAL_BAR_JS = r"""
() => {
  document.querySelectorAll('[data-dsh-mark]').forEach(el => el.removeAttribute('data-dsh-mark'));

  // 动作栏 = 同时含「举报」和「发布时间」的那一行（document 顺序里第一个就是最内层）
  let bar = null;
  for (const el of Array.from(document.querySelectorAll('div'))) {
    const t = el.textContent || '';
    if (t.indexOf('举报') === -1 || t.indexOf('发布时间') === -1) continue;
    const r = el.getBoundingClientRect();
    if (r.height > 20 && r.height < 140 && r.width > 280) { bar = el; break; }
  }
  if (!bar) return { found: false };

  const icons = [];
  const seen = new Set();
  for (const el of Array.from(bar.querySelectorAll('div[tabindex], [role="button"], button'))) {
    if (!el.querySelector('svg')) continue;
    const r = el.getBoundingClientRect();
    if (r.width < 16 || r.height < 16 || r.width > 90 || r.height > 90) continue;
    const key = Math.round(r.left) + ':' + Math.round(r.width);
    if (seen.has(key)) continue;
    seen.add(key);
    const mark = 'h' + icons.length;
    el.setAttribute('data-dsh-mark', mark);
    icons.push({
      mark: mark,
      x: Math.round(r.left), y: Math.round(r.top),
      w: Math.round(r.width), h: Math.round(r.height),
      count: (el.parentElement ? el.parentElement.textContent : '').replace(/\s+/g, ' ').trim().slice(0, 12),
    });
  }
  icons.sort((a, b) => a.x - b.x);
  return { found: icons.length >= 2, icons: icons };
}
"""

# 读隐藏元素里的状态（PC 详情页点赞/收藏按钮是 0x0 隐藏元素，但状态属性还在）
#: ⚠ ★ v1.0.23：**只留作诊断日志**，绝不再参与"是否已完成"的判定（见 READ_VISIBLE_STATE_JS）
READ_HIDDEN_STATE_JS = r"""
(sel) => {
  const el = document.querySelector(sel);
  if (!el) return null;
  return el.getAttribute('data-e2e-state') || '';
}
"""

# ------------------------------------------------------------
#  ★ v1.0.23（本次，用户口径②）：**可见性优先**的状态采集
# ------------------------------------------------------------
#  用户报的 bug（有截图铁证）：
#    控制台：`读取点赞状态=active（真实属性 data-e2e=video-player-digg；
#              隐藏元素 data-e2e-state=active → active）` → `点赞：已是激活状态（跳过）｜点击 0 次`
#    页面截图：心是**白色描边**（未点赞）、计数 12 没变。
#  → 根因：程序把**隐藏元素（0x0 模板/残留）**的 `data-e2e-state=active` 当成了判据，
#    而**可见的竖排图标**明明写着 `video-player-no-digged`。
#  规矩（写死）：
#    · 只采集**可见元素**：宽高 > 0、display≠none、visibility≠hidden、opacity≠0、
#      **中心点在视口内**；
#    · 同一 data-e2e 名字下**可见的那个**优先（右侧竖排那个图标优先：中心 x > 屏宽 60%）；
#    · 隐藏元素**一律不参与判定**，只统计个数（日志 `已忽略隐藏元素 N 个`）。
READ_VISIBLE_STATE_JS = r"""
(args) => {
  const a = (args && typeof args === 'object') ? args : {};
  const out = { ok: false, visibleCount: 0, hiddenCount: 0, items: [],
                chosen: null, signals: [] };
  const clean = (t) => String(t == null ? '' : t).replace(/\s+/g, ' ').trim();
  const box = (el) => { try { const r = el.getBoundingClientRect();
      return { x: Math.round(r.left), y: Math.round(r.top),
               w: Math.round(r.width), h: Math.round(r.height),
               cx: r.left + r.width / 2, cy: r.top + r.height / 2 }; }
    catch (e) { return { x: -1, y: -1, w: 0, h: 0, cx: -1, cy: -1 }; } };
  // ---- 可见性（用户口径②：宽高为 0 / display:none / visibility:hidden / opacity:0 / 不在视口内 都算隐藏）
  const vis = (el) => {
    try {
      const r = el.getBoundingClientRect();
      if (!r || r.width <= 0 || r.height <= 0) return false;
      const st = (typeof getComputedStyle === 'function') ? getComputedStyle(el) : null;
      if (st) {
        if (st.display === 'none') return false;
        if (st.visibility === 'hidden' || st.visibility === 'collapse') return false;
        if (Number(st.opacity) === 0) return false;
      }
      if (typeof el.checkVisibility === 'function' && !el.checkVisibility()) return false;
      const cx = r.left + r.width / 2, cy = r.top + r.height / 2;
      const W = innerWidth || 0, H = innerHeight || 0;
      if (W > 0 && H > 0) {
        if (cx < 0 || cy < 0 || cx > W || cy > H) return false;   // 中心点不在视口内
      }
      return true;
    } catch (e) { return false; }
  };
  const sels = [];
  const e2e = String(a.e2e || '').trim();
  if (e2e) sels.push('[data-e2e="' + e2e + '"]');
  const alts = Array.isArray(a.alt) ? a.alt : [];
  for (const x of alts) {
    const t = String(x || '').trim();
    if (t) sels.push('[data-e2e="' + t + '"]');
  }
  if (a.sel) sels.push(String(a.sel));
  const cands = [];
  const seen = new Set();
  for (const s of sels) {
    let list = [];
    try { list = Array.from(document.querySelectorAll(s)); } catch (e) { list = []; }
    for (const el of list) {
      if (!el || seen.has(el)) continue;
      seen.add(el);
      cands.push(el);
    }
  }
  out.candidates = cands.length;
  out.hiddenStates = [];
  const W = innerWidth || 0;
  for (const el of cands) {
    const b = box(el);
    const ok = vis(el);
    const item = {
      e2e: String(el.getAttribute('data-e2e') || ''),
      state: String(el.getAttribute('data-e2e-state') || '').trim(),
      text: clean(el.textContent).slice(0, 12),
      cls: String(el.className == null ? '' : el.className).slice(0, 90),
      tag: String(el.tagName || '').toLowerCase(),
      x: b.x, y: b.y, w: b.w, h: b.h,
      inRight: (W > 0) ? (b.cx > W * 0.6) : false,
      visible: ok,
    };
    if (ok) out.items.push(item);
    else {
      out.hiddenCount += 1;
      // 隐藏元素的属性**只留作日志措辞**（`不可信` 那一行），绝不参与"是否已完成"的判定
      if (item.state) out.hiddenStates.push(item.state);
    }
  }
  out.visibleCount = out.items.length;
  out.hidden = out.hiddenCount;
  // 可见元素里优先"右侧竖排那个图标"，其次第一个可见元素
  let chosen = null;
  for (const it of out.items) { if (it.inRight) { chosen = it; break; } }
  if (!chosen && out.items.length) chosen = out.items[0];
  out.chosen = chosen;
  out.ok = true;
  if (!cands.length) out.signals.push('一个候选元素都没找到');
  else if (!chosen) out.signals.push('候选 ' + out.candidates + ' 个全部不可见（已全部忽略）');
  else out.signals.push('可见 ' + out.visibleCount + ' 个 / 隐藏 ' + out.hiddenCount + ' 个（隐藏的一律忽略）');
  return out;
}
"""


def read_visible_action_state(page, kind: str, selector: str = "", logger=None) -> dict:
    """★ v1.0.23：**只采集可见元素**的点赞/收藏状态（隐藏元素一律忽略，只记个数）。

    返回（**任何异常都吞掉**，字段缺失时给安全默认值）：
      `{ok, visible, visible_count, hidden_count, state_raw, text, x, y, w, h, item, why}`；
      `visible=False` = 一个可见元素都没有（这时**不许**用隐藏元素的属性下结论）。
    """
    e2e = str(RIGHT_RAIL_E2E.get(str(kind)) or "")
    alt = list(RIGHT_RAIL_E2E_ALT.get(str(kind)) or ())
    args = {"kind": str(kind), "e2e": e2e, "alt": alt, "sel": str(selector or "")}
    info: dict = {}
    try:
        raw = eval_js(page, READ_VISIBLE_STATE_JS, args, logger=logger)
        info = raw if isinstance(raw, dict) else {}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "visible": False, "visible_count": 0, "hidden_count": 0,
                "state_raw": "", "text": "", "x": None, "y": None, "w": 0, "h": 0,
                "item": {}, "why": f"读取可见状态失败: {exc}"}
    item = info.get("chosen") if isinstance(info.get("chosen"), dict) else {}
    item = item or {}
    out = {
        "ok": bool(info.get("ok")),
        "visible": bool(item),
        "visible_count": int(info.get("visibleCount") or 0),
        "hidden_count": int(info.get("hiddenCount") or 0),
        "hidden_states": [str(s) for s in (info.get("hiddenStates") or []) if str(s).strip()],
        "state_raw": str(item.get("state") or "").strip(),
        "text": str(item.get("text") or ""),
        "x": item.get("x"), "y": item.get("y"),
        "w": int(item.get("w") or 0), "h": int(item.get("h") or 0),
        "item": item,
        "why": "；".join(str(s) for s in (info.get("signals") or [])),
    }
    return out


def visible_state_line(kind: str, vis: dict) -> str:
    """★ v1.0.23：把可见状态压成用户点名的那一行（日志/单测共用同一份格式）。

    逐字形态：
      `可见元素 state=video-player-no-digged｜文案='12'｜位置=(1382,411) 30x72｜已忽略隐藏元素 1 个`
    """
    vis = vis or {}
    raw = str(vis.get("state_raw") or "")
    text = str(vis.get("text") or "")
    x, y = vis.get("x"), vis.get("y")
    if x is None or y is None:
        pos = "（读不到）"
    else:
        pos = f"({int(x)},{int(y)}) {int(vis.get('w') or 0)}x{int(vis.get('h') or 0)}"
    return (f"可见元素 state={raw or '（读不到）'}｜文案='{text}'｜位置={pos}"
            f"｜已忽略隐藏元素 {int(vis.get('hidden_count') or 0)} 个")

# ★ v1.0.10（P0）：把原先**内联在 ActionResolver 里的裸字符串**提成常量（统一走 eval_js）
#: 元素是否真的可见（有尺寸 + 不是 display:none / visibility:hidden）
IS_VISIBLE_JS = r"""
(sel) => { const el = document.querySelector(sel); if (!el) return false;
  const r = el.getBoundingClientRect(); const st = getComputedStyle(el);
  return r.width > 4 && r.height > 4 && st.display !== 'none' && st.visibility !== 'hidden'; }
"""

#: 用 JS 直接点一个选择器命中的元素（拿不到返回 false）
CLICK_SELECTOR_JS = r"""
(sel) => { const el = document.querySelector(sel); if (!el) return false;
  el.click(); return true; }
"""

#: 清掉所有 data-dsh-mark 标记
CLEAR_MARKS_JS = r"""
() => document.querySelectorAll('[data-dsh-mark]').forEach(e => e.removeAttribute('data-dsh-mark'))
"""

#: 用 JS 点一个 data-dsh-rec 标记（「更多」面板里的「推荐」）
CLICK_REC_MARK_JS = r"""
(m) => { const el = document.querySelector('[data-dsh-rec="' + m + '"]');
  if (!el) return false; try { el.click(); return true; }
  catch (e) { try { el.dispatchEvent(new MouseEvent('click', { bubbles: true })); return true; }
  catch (e2) { return false; } } }
"""

# ============================================================
#  ★ v1.0.2（本次）：「推荐功能」勾选后要用的两套新定位
#    用户要求（原话）：
#      · 「关闭自动连播」= 播放器**底部右下角那一行小字**里的【第一个】
#        （截图里是「连播」，左边一个**红点**=当前开启；旁边依次是 清屏 / 智能 / 倍速）
#        → 点它变成灰点即关闭；
#      · 点赞 / 收藏 / 评论在**视频最右侧竖排**：从上到下 =
#        头像 → ❤️点赞（带数字）→ 💬评论（带数字）→ ⭐收藏（带数字）→ ↗分享 → ⋯更多。
#    真机实测（debug/20261015-125259-v156-realvideo.json，"新标签页→主页→点作品卡片"
#    进作品后的页面）右侧竖排的真实属性依次是：
#      data-e2e="video-avatar" (1374,343) → "video-player-digg" (1373,411) 计数 7453
#      → "feed-comment-icon" (1371,484) 计数 115 → "video-player-collect" (1370,562) 计数 3372
#      → "video-player-share" (1370,640) → "video-play-more" (1370,799)
#    —— 与用户描述的顺序**逐项一致**。连播开关的真实属性是
#      data-e2e="video-player-auto-play"（class=xgplayer-icon，内部 span.xgplayer-setting-title
#      文案「连播」，和「清屏 / 智能 / 倍速」同一行）。
#
#  设计（为什么这么写）：
#    · JS **只负责采集**候选（谁在右半边、可见、有 svg、文案很短），**不负责判断**；
#    · 选哪个 = Python 里的纯函数 pick_right_rail_item() / decide_autoplay()，
#      这样"假 DOM"单测可以直接喂候选列表断言"点赞点第 1 个、收藏点第 3 个、
#      评论点第 2 个，且绝不点到头像/分享/⋯"；
#    · 定位顺序：**真实属性优先** → 「右侧竖排第 N 个」（头像之后的第 1/2/3/4 个，
#      并校验文案是"数字计数"）兜底；
#    · 硬排除：任何 e2e / class / aria / title 里含 avatar / share / more / follow 的
#      元素**永不选**（头像、分享、⋯ 是明确禁区）。
# ============================================================

#: 右侧竖排图标（头像之后）的顺序 —— 与用户描述、真机 dump 完全一致
RIGHT_RAIL_ORDER: list[str] = ["like", "comment", "collect", "share"]
#: 每个动作在竖排里的下标（like=第 1 个、comment=第 2 个、collect=第 3 个）
RIGHT_RAIL_INDEX: dict[str, int] = {k: i for i, k in enumerate(RIGHT_RAIL_ORDER)}
#: 真实属性（首选）
RIGHT_RAIL_E2E: dict[str, str] = {
    "like": "video-player-digg",
    "comment": "feed-comment-icon",
    "collect": "video-player-collect",
    "share": "video-player-share",
}
#: 真实属性的备选写法（抖音改过名的情况）
RIGHT_RAIL_E2E_ALT: dict[str, tuple[str, ...]] = {
    "comment": ("video-comment-icon", "comment-icon"),
    "like": ("video-player-like", "digg-icon"),
    "collect": ("video-player-favorite", "collect-icon"),
}
#: 这些词出现在 e2e / class / aria / title 里 → **永不点**（用户明确禁区）
RIGHT_RAIL_NEVER: tuple[str, ...] = ("avatar", "share", "more", "follow", "danmaku")

#: 连播开关的真实属性（首选）
AUTOPLAY_E2E = "video-player-auto-play"
#: 底部右下角那一行小字的文案（「连播」是第一个；这几个是同一行的邻居）
AUTOPLAY_ROW_TEXTS: tuple[str, ...] = ("连播", "清屏", "智能", "倍速")

#: 「连播」开关的日志文案（单测直接断言这几串字）
AUTOPLAY_ALREADY_OFF_TEXT = "连播本来就是关闭的（不点）"
AUTOPLAY_NOT_FOUND_TEXT = "没找到播放器底部右下角的「连播」开关（跳过，不影响点赞收藏评论）"
AUTOPLAY_FAIL_TEXT = "点了「连播」但状态没翻转（跳过，不影响点赞收藏评论）"
#: 成功关闭那一行（%s = 定位方式，%s = 校验结果；用户要求带上这两项）
AUTOPLAY_CLOSED_TEXT = "已关闭自动连播（定位方式=%s；校验=%s）—— 画面已固定在当前作品"

#: 采集右侧竖排候选：**只采集、不判断**（判断在 pick_right_rail_item 里）
COLLECT_RIGHT_RAIL_JS = r"""
() => {
  const clean = (t) => String(t == null ? '' : t).replace(/\s+/g, ' ').trim();
  const box = (el) => { try { const r = el.getBoundingClientRect();
      return { x: Math.round(r.left), y: Math.round(r.top),
               w: Math.round(r.width), h: Math.round(r.height) }; }
    catch (e) { return { x: -1, y: -1, w: 0, h: 0 }; } };
  const vis = (el) => { try {
      const r = el.getBoundingClientRect();
      if (!r || r.width < 16 || r.height < 16) return false;
      const st = getComputedStyle(el);
      if (!st) return false;
      if (st.display === 'none' || st.visibility === 'hidden' || Number(st.opacity) === 0) return false;
      return r.bottom > 0 && r.right > 0 && r.top < innerHeight && r.left < innerWidth;
    } catch (e) { return false; } };

  document.querySelectorAll('[data-dsh-rail]').forEach((el) => el.removeAttribute('data-dsh-rail'));
  const W = innerWidth, H = innerHeight;
  const out = { url: location.href, innerW: W, innerH: H, found: false, items: [] };
  let n = 0;
  for (const el of Array.from(document.querySelectorAll('div,a,span,button,li'))) {
    const r = box(el);
    if (r.w < 18 || r.w > 140 || r.h < 18 || r.h > 140) continue;   // 一个图标格子的大小
    if (r.x < W * 0.6) continue;                                    // 必须在右半边
    if (r.y < H * 0.08) continue;                                   // 顶部导航不算
    if (!vis(el)) continue;
    const svg = el.querySelectorAll('svg').length;
    const img = el.querySelectorAll('img').length;
    if (!svg && !img) continue;                                     // 图标 / 头像才有
    const own = clean(el.textContent);
    if (own.length > 12) continue;                                  // 图标格里只会有数字计数
    const idx = n++;
    try { el.setAttribute('data-dsh-rail', String(idx)); } catch (e) {}
    out.items.push({
      idx: idx, tag: String(el.tagName || '').toLowerCase(),
      cls: String(el.className == null ? '' : el.className).slice(0, 160),
      e2e: el.getAttribute('data-e2e') || '',
      e2eState: el.getAttribute('data-e2e-state') || '',
      aria: el.getAttribute('aria-label') || '',
      title: el.getAttribute('title') || '',
      role: el.getAttribute('role') || '',
      text: own, svg: svg, img: img,
      x: r.x, y: r.y, w: r.w, h: r.h,
    });
    if (out.items.length >= 60) break;
  }
  out.found = out.items.length > 0;
  return out;
}
"""

#: ★ v1.0.3：**极快**的连播状态预读（只读一条选择器的两个属性，毫秒级）——
#: 为什么要它：完整的 AUTOPLAY_PROBE_JS 会把整页可点元素都扫一遍（真机实测要好几秒），
#: 而用户要求"进入作品后**立马三秒内**按 K"，所以**按 K 之前只跑这条小脚本**。
AUTOPLAY_QUICK_JS = r"""
() => {
  const out = { found: false, state: '', btnChecked: null, text: '' };
  try {
    const all = Array.from(document.querySelectorAll('[data-e2e="video-player-auto-play"]'));
    const inView = all.filter((el) => {
      try { const r = el.getBoundingClientRect();
        return r.width > 4 && r.height > 4 && r.top >= -1 && (r.top + r.height) <= innerHeight + 1; }
      catch (e) { return false; }
    });
    const el = inView[0] || all[0];
    if (!el) return out;
    out.found = true;
    out.state = el.getAttribute('data-e2e-state') || '';
    const btn = el.querySelector('button[aria-checked], .xg-switch, [role="switch"]');
    if (btn) out.btnChecked = /xg-switch-checked/.test(String(btn.className == null ? '' : btn.className));
    out.text = String(el.textContent || '').replace(/\s+/g, ' ').trim().slice(0, 8);
  } catch (e) { out.error = String(e); }
  return out;
}
"""

#: 采集「连播」开关 + 读它的状态：**只采集、不判断**（判断在 decide_autoplay 里）
AUTOPLAY_PROBE_JS = r"""
() => {
  const clean = (t) => String(t == null ? '' : t).replace(/\s+/g, ' ').trim();
  const box = (el) => { try { const r = el.getBoundingClientRect();
      return { x: Math.round(r.left), y: Math.round(r.top),
               w: Math.round(r.width), h: Math.round(r.height) }; }
    catch (e) { return { x: -1, y: -1, w: 0, h: 0 }; } };
  const vis = (el) => { try {
      const r = el.getBoundingClientRect();
      if (!r || r.width < 4 || r.height < 4) return false;
      const st = getComputedStyle(el);
      if (!st) return false;
      return st.display !== 'none' && st.visibility !== 'hidden' && Number(st.opacity) !== 0;
    } catch (e) { return false; } };
  const rgb = (c) => { const m = /rgba?\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)/.exec(String(c || ''));
      return m ? [+m[1], +m[2], +m[3]] : null; };
  const isRed = (c) => { const v = rgb(c); return !!v && v[0] > 170 && v[1] < 120 && v[0] - v[1] > 60; };
  const isGrey = (c) => { const v = rgb(c);
      return !!v && Math.abs(v[0] - v[1]) < 26 && Math.abs(v[1] - v[2]) < 26 && v[0] > 90; };

  const W = innerWidth, H = innerHeight;
  const out = { found: false, how: '', text: '', e2e: '', cls: '', html: '', aria: '',
                checked: '', e2eState: '', tokens: [], dots: [], reds: 0, greys: 0,
                x: -1, y: -1, w: 0, h: 0, rowTexts: [],
                exists: false, existsVis: false, existsHtml: '',
                matches: 0, inView: 0, targetCls: '', targetTag: '' };
  document.querySelectorAll('[data-dsh-auto]').forEach((el) => el.removeAttribute('data-dsh-auto'));

  // 真机实测（2026-10-15 15:33 dump）：同一个页面里**有多条滑片**，每条滑片都有自己的
  // 「连播」开关；document.querySelector 拿到的第一条可能在**视口外**（实测 y=-39），
  // 点它等于点了个寂寞 → 这里把所有匹配都收上来，**优先挑视口内的那个**。
  const all = Array.from(document.querySelectorAll('[data-e2e="video-player-auto-play"]'));
  out.matches = all.length;
  const boxIn = (el) => { const r = box(el);
    return r.w > 4 && r.h > 4 && r.y >= -1 && (r.y + r.h) <= H + 1; };
  const inView = all.filter(boxIn);
  out.inView = inView.length;
  if (all.length) {
    out.exists = true;
    out.existsVis = vis(inView[0] || all[0]);
    out.existsHtml = String((inView[0] || all[0]).outerHTML || '').slice(0, 900);
  }

  // ★ 把**每一个**匹配都编号+标记（Python 那边 pick_autoplay_match() 会用视口规则挑一个；
  //   内层开关按钮单独标记成 data-dsh-auto-btn=N —— 真机实测能点响的是它）
  out.matchesList = [];
  all.forEach((m, i) => {
    const r = box(m);
    try { m.setAttribute('data-dsh-auto-idx', String(i)); } catch (e) {}
    const btn = m.querySelector('button[aria-checked], .xg-switch, [role="switch"]');
    if (btn) { try { btn.setAttribute('data-dsh-auto-btn', String(i)); } catch (e) {} }
    const acSelf = m.getAttribute('aria-checked');
    const acBtn = btn ? btn.getAttribute('aria-checked') : null;
    const bc = btn ? String(btn.className == null ? '' : btn.className) : '';
    out.matchesList.push({
      idx: i, x: r.x, y: r.y, w: r.w, h: r.h, vis: vis(m), inView: boxIn(m),
      text: clean(m.textContent).slice(0, 10),
      e2e: m.getAttribute('data-e2e') || '',
      e2eState: m.getAttribute('data-e2e-state') || '',
      checked: (acBtn != null ? String(acBtn) : (acSelf != null ? String(acSelf) : '')),
      btnChecked: /xg-switch-checked/.test(bc),
      cls: String(m.className == null ? '' : m.className).slice(0, 120),
      hasBtn: !!btn,
      btnTag: btn ? String(btn.tagName || '').toLowerCase() : '',
      btnCls: btn ? String(btn.className == null ? '' : btn.className).slice(0, 90) : '',
    });
  });

  // ① 真实属性优先
  let el = null;
  let how = '';
  if (inView.length) { el = inView[0]; how = 'e2e(video-player-auto-play)'; }
  else if (all.length && vis(all[0])) { el = all[0]; how = 'e2e(video-player-auto-play/不在视口内)'; }

  // ② 兜底：播放器底部右下角那一行小字里的**第一个**控件（文案「连播」那一行）
  if (!el) {
    const rowWords = ['连播', '清屏', '智能', '倍速'];
    const hits = [];
    for (const node of Array.from(document.querySelectorAll('div,span,p,button'))) {
      const t = clean(node.textContent);
      if (!t || t.length > 4) continue;
      if (rowWords.indexOf(t) < 0) continue;
      const r = box(node);
      if (r.w < 6 || r.w > 90 || r.h < 6 || r.h > 50) continue;
      if (r.y < H * 0.62 || r.x < W * 0.5) continue;      // 底部 + 右半边
      if (!vis(node)) continue;
      hits.push({ t: t, el: node, r: r });
    }
    hits.sort((a, b) => (a.r.x - b.r.x));                  // 同一行里最左边的那个 = 第一个
    out.rowTexts = hits.map((h) => h.t + '@' + h.r.x);
    if (hits.length) {
      // 「连播」优先；没有「连播」才拿同一行最左边那个当兜底
      const pick = hits.filter((h) => h.t === '连播')[0] || hits[0];
      let target = pick.el;
      const clickable = target.closest('[data-e2e], .xgplayer-icon, [role="button"], button, div[tabindex]');
      if (clickable) target = clickable;
      el = target;
      how = 'bottom-row-first(' + pick.t + ')';
    }
  }

  if (!el) return out;

  // ★ v1.0.2（真机实测）：能点响的**不是**外面那个 div，而是里面那个开关按钮 ——
  //   dump 原文：<div class="xgplayer-icon" data-e2e="video-player-auto-play"
  //               data-e2e-state="video-player-auto-playing">
  //                 <div class="xgplayer-setting-label">
  //                   <button aria-checked="true" class="xg-switch xg-switch-checked">…
  //                   <span class="xgplayer-setting-title">连播</span></div></div>
  //   点外层 div 只会在原地打转（实测点 2 次状态都没翻转）→ 标记**内层按钮**当点击目标。
  let clickTarget = el.querySelector('button[aria-checked], .xg-switch, [role="switch"]');
  if (!clickTarget) clickTarget = el;
  try { clickTarget.setAttribute('data-dsh-auto', '1'); } catch (e) {}
  try { el.setAttribute('data-dsh-auto-box', '1'); } catch (e) {}
  out.targetTag = String(clickTarget.tagName || '').toLowerCase();
  out.targetCls = String(clickTarget.className == null ? '' : clickTarget.className).slice(0, 80);

  const r = box(el);
  out.found = true;
  out.how = how;
  out.e2e = el.getAttribute('data-e2e') || '';
  out.e2eState = el.getAttribute('data-e2e-state') || '';
  const innerChecked = clickTarget !== el ? clickTarget.getAttribute('aria-checked') : null;
  out.aria = el.getAttribute('aria-label') || (innerChecked != null
             ? ('aria-checked=' + innerChecked) : '');
  const ac = el.getAttribute('aria-checked');
  out.checked = (ac != null ? String(ac) : (innerChecked == null ? '' : String(innerChecked)));
  // ★ v1.0.3（真机校准）：**内层 button.xg-switch 的 class 才是真状态** ——
  //   真机 dump（debug/20261015-160441-v103-autoplay-after.json）原文：
  //     开：<div data-e2e-state="video-player-auto-playing">
  //           <button aria-checked="true" class="xg-switch xg-switch-checked">  ← 有 -checked
  //     关：<div data-e2e-state="video-player-no-auto-play">
  //           <button aria-checked="true" class="xg-switch">                     ← 没有 -checked
  //   注意：**aria-checked 永远是 "true"**（实测开关无论开关都是 true）→ 不能当判据！
  out.btnChecked = /xg-switch-checked/.test(String(clickTarget.className == null
                                                   ? '' : clickTarget.className));
  out.text = clean(el.textContent).slice(0, 20);
  out.cls = String(el.className == null ? '' : el.className).slice(0, 160);
  out.html = String(el.outerHTML || '').slice(0, 1200);
  out.x = r.x; out.y = r.y; out.w = r.w; out.h = r.h;

  const tokens = [];
  const push = (node) => {
    if (!node || !node.className) return;
    let c = node.className;
    if (c && typeof c === 'object' && 'baseVal' in c) c = c.baseVal;
    if (typeof c === 'string') tokens.push(...c.split(/\s+/).filter(Boolean));
  };
  push(el);
  el.querySelectorAll('*').forEach(push);
  out.tokens = tokens.slice(0, 40);

  // 小红点 / 灰点：元素自己 + 所有后代的"小圆点"颜色
  const nodes = [el].concat(Array.from(el.querySelectorAll('*')));
  const pseudo = (node, which) => { try { return getComputedStyle(node, which).backgroundColor; }
      catch (e) { return ''; } };
  for (const node of nodes) {
    const rr = box(node);
    const small = rr.w > 0 && rr.w <= 14 && rr.h > 0 && rr.h <= 14;
    const cols = [
      (getComputedStyle(node).backgroundColor || ''),
      (getComputedStyle(node).borderTopColor || ''),
      (getComputedStyle(node).color || ''),
      pseudo(node, '::before'), pseudo(node, '::after'),
    ];
    for (const c of cols) {
      if (isRed(c)) { out.reds += 1; if (small) out.dots.push('red:' + c); }
      else if (isGrey(c)) { out.greys += 1; if (small) out.dots.push('grey:' + c); }
    }
  }
  out.dots = out.dots.slice(0, 8);
  return out;
}
"""


def _rail_tokens(item: dict) -> str:
    """把候选元素的所有可读标记拼成一串（判断"是不是头像/分享/⋯"用）。"""
    return " ".join(
        str(item.get(k) or "").lower() for k in ("e2e", "cls", "aria", "title", "role", "e2eState")
    )


def is_right_rail_forbidden(item: dict) -> bool:
    """★ v1.0.2：这个候选是不是**禁区**（头像 / 分享 / ⋯更多 / 关注 / 弹幕输入行）。"""
    try:
        if int(item.get("img") or 0) > 0:
            return True                      # 有 <img> = 头像/封面，不是动作图标
    except Exception:  # noqa: BLE001
        pass
    toks = _rail_tokens(item)
    return any(word in toks for word in RIGHT_RAIL_NEVER)


def is_count_text(text) -> bool:
    """★ v1.0.2：图标下面的文案是不是"数字计数"（如 9514 / 42 / 1377 / 1.2万 / 481+）。

    用户要求"校验它带数字文本" —— 空文案也放行（有些作品计数为 0 时不显示），
    但只要**有文案又不是数字**，就认为这个格子不是动作图标（返回 False）。
    """
    t = str(text or "").strip()
    if not t:
        return True
    return bool(_COUNT_TEXT_RE.match(t))


def has_count_text(item: dict) -> bool:
    """★ v1.0.2：**按位置兜底**时必须成立 —— 这个格子真的带"数字计数"文案。

    真机教训（2026-10-15 第一次真机验证）：只按"右半边第 1 个带 svg 的元素"去找，
    会点到作者主页顶部的工具条图标（tooltip，位置 (1374,79)、没有任何数字文案）。
    所以位置兜底**必须有数字文案**才算数；没有就返回 None（退回老定位，绝不乱点）。
    """
    return bool(_COUNT_TEXT_RE.match(str(item.get("text") or "").strip()))


def _rail_columns(cands: list[dict]) -> list[list[dict]]:
    """★ v1.0.2：把候选分成"竖排的那一列一列"，只返回**真像竖排图标栏**的列。

    一列必须同时满足：
      · 至少 3 个元素（点赞/评论/收藏 三个动作图标）；
      · y 互不相同且**纵向跨度 ≥ 100px**（真机实测 411→562→640，跨度 229px）；
      · 中心 x 相差 ≤ 35px（同一列）。
    真机教训：不做这一步时，作者主页顶部工具条那几个图标（y=79/79/158…）会被当成"竖排"。
    """
    groups: list[dict] = []
    for it in sorted(cands, key=lambda d: d["x"]):
        cx = it["x"] + it["w"] / 2.0
        for g in groups:
            if abs(cx - g["cx"]) <= 35:
                g["items"].append(it)
                g["cx"] = sum(x["x"] + x["w"] / 2.0 for x in g["items"]) / len(g["items"])
                break
        else:
            groups.append({"cx": cx, "items": [it]})
    cols: list[list[dict]] = []
    for g in groups:
        items = g["items"]
        ys = sorted({it["y"] for it in items})
        if len(items) < 3 or len(ys) < 3:
            continue
        if ys[-1] - ys[0] < 100:
            continue
        cols.append(sorted(items, key=lambda d: (d["y"], d["x"])))
    # 最靠右的那一列排前面（作品页的竖排图标一定贴着右边缘）
    cols.sort(key=lambda c: -(c[0]["x"] + c[0]["w"]))
    return cols


def _rail_box_contains(outer: dict, inner: dict) -> bool:
    try:
        return (
            int(outer["x"]) <= int(inner["x"])
            and int(outer["y"]) <= int(inner["y"])
            and int(outer["x"]) + int(outer["w"]) >= int(inner["x"]) + int(inner["w"])
            and int(outer["y"]) + int(outer["h"]) >= int(inner["y"]) + int(inner["h"])
        )
    except Exception:  # noqa: BLE001
        return False


def normalize_right_rail(items) -> list[dict]:
    """把 COLLECT_RIGHT_RAIL_JS 采集到的候选清洗成"自上而下"的一份列表。

    · 丢掉宽度/高度太小的（防抖/占位元素）；
    · 同一个图标被内外两层 div 同时命中时，只留**外层**（真正可点的那层）；
    · 按 y（上→下）再按 x 排序 —— 这就是"右侧竖排"的顺序。
    """
    clean: list[dict] = []
    for raw in list(items or []):
        if not isinstance(raw, dict):
            continue
        try:
            it = dict(raw)
            it["idx"] = int(it.get("idx"))
            it["x"], it["y"] = int(it.get("x") or 0), int(it.get("y") or 0)
            it["w"], it["h"] = int(it.get("w") or 0), int(it.get("h") or 0)
        except Exception:  # noqa: BLE001
            continue
        if it["w"] < 18 or it["h"] < 18:
            continue
        clean.append(it)

    # 同一次采集里，外层包含内层 → 只留外层（外层才是挂了 data-e2e 的可点元素）
    keep: list[dict] = []
    for it in clean:
        shadowed = any(
            (other is not it) and _rail_box_contains(other, it) and (other["w"] * other["h"]) > (it["w"] * it["h"])
            for other in clean
        )
        if not shadowed:
            keep.append(it)
    keep.sort(key=lambda d: (d["y"], d["x"]))
    return keep


def pick_right_rail_item(items, kind: str, inner_w: float | None = None,
                         inner_h: float | None = None) -> dict | None:
    """★ v1.0.2：从右侧竖排候选里挑出 `kind`（like/comment/collect/share）对应的图标。

    纯函数（不碰浏览器），单测直接用假候选列表断言顺序与禁区。

    定位顺序（用户要求：真实属性优先，再用"右侧竖排第 N 个 + 文案"兜底）：
      ① **真实属性**：`data-e2e="video-player-digg" / "feed-comment-icon" /
         "video-player-collect"`（备选写法见 RIGHT_RAIL_E2E_ALT）；
      ② **锚点法**：这一列里能看到点赞的真实属性（digg）时，以它为锚：
         它下面第 1 个 = 评论、第 2 个 = 收藏（真机实测这一版页面**只有 digg 有真实属性**，
         collect / comment 没有）—— 这样"头像 / +关注"之类排在点赞上面的东西
         **不会把下标带偏**；
      ③ **纯位置法**：整列按 y 排序，点赞 = 第 1 个、评论 = 第 2 个、收藏 = 第 3 个；
         并且要求这一列满足 `_rail_columns()` 的"竖排"条件、选中的格子**带数字文案**、
         有 svg 图标。

    返回 {'item', 'how', 'index', 'signals'}；找不到（或不合法）→ None（调用方退回老定位，绝不猜）。
    """
    kind = str(kind or "").strip().lower()
    if kind not in RIGHT_RAIL_INDEX:
        return None
    cands = normalize_right_rail(items)
    if not cands:
        return None

    wanted = (RIGHT_RAIL_E2E.get(kind) or "").lower()
    alt = [a.lower() for a in (RIGHT_RAIL_E2E_ALT.get(kind) or ())]

    def _y_ok(it: dict) -> bool:
        """位置兜底时：这个格子得落在"播放器右边缘那条竖线"该在的高度范围里。"""
        if not inner_h:
            return True
        return (float(inner_h) * 0.12) <= it["y"] <= (float(inner_h) * 0.97)

    def _x_ok(it: dict) -> bool:
        if not inner_w:
            return True
        return (it["x"] + it["w"]) >= float(inner_w) * 0.82

    def _ok_item(it: dict) -> bool:
        """真实属性那一层：属性对上就行（宽高比不强求，抖音改版也不影响）。"""
        return (
            not is_right_rail_forbidden(it)
            and int(it.get("svg") or 0) >= 1
            and has_count_text(it)
            and _y_ok(it)
            and _x_ok(it)
        )

    def _ok_shape(it: dict) -> bool:
        """★ 位置兜底那一层：还得**长得像竖排图标**。

        真机教训 2（同一次验证的真实 dump）：主页作品卡片右下角的"计数小标签"
        （52x22，横着的）也会被当成"竖排图标"。作品页的竖排图标格子是**竖着的**
        （实测 39x72 / 51x78 / 53x78 → 高 ≥ 宽），加这一条就全挡住了。
        """
        if not _ok_item(it):
            return False
        try:
            return int(it["h"]) * 10 >= int(it["w"]) * 9      # h ≥ 0.9w
        except Exception:  # noqa: BLE001
            return False

    def _result(it: dict, how: str, index: int, signals: list[str]) -> dict:
        return {"item": it, "how": how, "index": index, "signals": signals}

    def _e2e_of(it: dict) -> str:
        return str(it.get("e2e") or "").strip().lower()

    def _is_right_kind_attr(it: dict) -> bool:
        """真属性是不是属于 `kind` 这个动作（含官方备选写法）。"""
        e = _e2e_of(it)
        return bool(e) and (e == wanted or e in alt)

    def _is_collect_attr(it: dict) -> bool:
        """这个候选的属性是不是"收藏"（含备选写法）。"""
        if kind != "collect":
            return False
        return _is_right_kind_attr(it)

    # ★ v1.0.10（P1 用户报"收藏找不到按钮"）：**先扫一遍"属性自称收藏"的元素**。
    #   真机 dump 原文（debug/20261016-103839-v109-work-detail.html）：
    #     <div class="EThJy8ra XKK13vtj Xqh4iy6l"
    #          data-e2e-state="video-player-no-collect"
    #          data-e2e="video-player-collect"><svg…/><div class="urITFwDq…">116.0万</div></div>
    #   它是**普通 div**（没有 tabindex / role=button），高度靠 svg 撑 —— 只要属性对上，
    #   就别再苛求"位置/形状"，否则真机上会被 _ok_item 的形状规则挡掉 → 用户看到"找不到收藏"。
    if kind == "collect":
        for it in cands:
            if not _is_collect_attr(it):
                continue
            if is_right_rail_forbidden(it):
                continue
            return _result(it, f'right-rail(真实属性 data-e2e="{_e2e_of(it)}")',
                           RIGHT_RAIL_INDEX[kind], [
                               f"真实属性 data-e2e={_e2e_of(it)}",
                               f"data-e2e-state={str(it.get('e2eState') or '(空)')}",
                               f"文案={str(it.get('text') or '')!r}",
                               f"位置=({it['x']},{it['y']}) {it['w']}x{it['h']}",
                               "判定=属性即为收藏（不做形状兜底，避免误点到分享/更多）",
                           ])

    # ---------- ① 真实属性 ----------
    for it in cands:
        if not _is_right_kind_attr(it):
            continue
        if not _ok_item(it):
            continue
        return _result(it, f'right-rail(真实属性 data-e2e="{_e2e_of(it)}")', RIGHT_RAIL_INDEX[kind], [
            f"真实属性 data-e2e={_e2e_of(it)}",
            f"文案={str(it.get('text') or '')!r}",
            f"位置=({it['x']},{it['y']}) {it['w']}x{it['h']}",
        ])

    # ---------- ② / ③ 位置：先把它所在的那一"竖排"找出来 ----------
    rail_items = [it for it in cands if not is_right_rail_forbidden(it)]
    cols = [c for c in _rail_columns(rail_items) if _x_ok(c[0]) and _y_ok(c[0])]
    if not cols:
        return None
    col = cols[0]                                  # 最靠右的那一列
    like_e2e = (RIGHT_RAIL_E2E.get("like") or "").lower()
    anchor = next((i for i, it in enumerate(col) if str(it.get("e2e") or "").lower() == like_e2e), None)

    # ---------- ② 锚点法（有 digg 真实属性时最稳） ----------
    if anchor is not None:
        pos = anchor + RIGHT_RAIL_INDEX[kind]
        if 0 <= pos < len(col):
            it = col[pos]
            if _ok_shape(it):
                return _result(
                    it,
                    f'right-rail(锚点=data-e2e"{like_e2e}" 之后的第 {RIGHT_RAIL_INDEX[kind] + 1} 个)',
                    RIGHT_RAIL_INDEX[kind],
                    [
                        f'以真实属性 {like_e2e} 为锚（第 {anchor + 1} 个），往后数 {RIGHT_RAIL_INDEX[kind] + 1} 个',
                        f"文案={str(it.get('text') or '')!r}",
                        f"位置=({it['x']},{it['y']}) {it['w']}x{it['h']}",
                        f"该列图标数={len(col)}",
                    ],
                )

    # ---------- ③ 纯位置法 ----------
    index = RIGHT_RAIL_INDEX[kind]
    if len(col) <= index:
        return None
    it = col[index]
    if not _ok_shape(it):
        return None
    return _result(it, f"right-rail(竖排第 {index + 1} 个图标)", index, [
        f"右侧竖排第 {index + 1} 个图标（头像之后）",
        f"文案={str(it.get('text') or '')!r}",
        f"位置=({it['x']},{it['y']}) {it['w']}x{it['h']}",
        f"同列图标数={len(col)}",
    ])


#: 图标计数文案的形态：9514 / 42 / 1377 / 1.2万 / 481+ / 3.2w
_COUNT_TEXT_RE = re.compile(r"^\d+(?:[.,]\d+)?\s*(?:万|亿|w|W|k|K|\+)?$")


def decide_autoplay(info: dict) -> dict:
    """★ v1.0.2 建立 / ★ v1.0.3 按**真机 dump** 校准判据优先级。

    真机教训（debug/20261015-1604*-v103-autoplay-*.json）：那个开关的 DOM 原文是
        <div class="xgplayer-icon" data-e2e="video-player-auto-play"
             data-e2e-state="video-player-no-auto-play">          ← ★ 这个才是真状态
          <div class="xgplayer-setting-label">
            <button aria-checked="true" class="xg-switch">…          ← 关的时候没有 -checked
            <span class="xgplayer-setting-title">连播</span></div></div>
    实测：**aria-checked 永远是 "true"**（开关开、关都是 true）→ 老版把它当第一判据，
    于是"连播明明关着"也被判成"开着"，按 K 反而**把连播打开了**（v1.0.2 真机日志
    `⚠ 超过 3 秒才按下 K` + `e2e-state: no-auto-play → auto-playing` 就是这样来的）。
    所以判据顺序改成（写死）：
      ① data-e2e-state：`no-auto-play`/`auto-paused` → **关**；`auto-playing` → **开**；
      ② 内层 `button.xg-switch` 的 class 有没有 `xg-switch-checked` → 开 / 关；
      ③ aria-checked（不可靠，只在①②都读不出来时才用）；
      ④ small 红点/灰点、整体红色/灰白（老判据兜底）。

    纯函数（不碰浏览器）。返回 {'found', 'on', 'how', 'signals'}：
      on=True 明确开着（该按 K）；on=False 明确关着（**不按 K**，按了反而会打开）；
      on=None 读不出来（调用方走"按一次 + 看指纹变没变"的保守流程）。
    """
    out = {"found": False, "on": None, "how": "", "signals": []}
    data = dict(info or {})
    if not data.get("found"):
        return out
    out["found"] = True
    sig = out["signals"]
    sig.append(f"定位方式={data.get('how') or '?'}")
    if data.get("text"):
        sig.append(f"文案={data.get('text')!r}")
    if data.get("e2e"):
        sig.append(f'data-e2e={data.get("e2e")!r}')

    # ---------- ① data-e2e-state（真机校准：最可信） ----------
    e2e_state = str(data.get("e2eState") or "").strip().lower()
    if any(w in e2e_state for w in ("no-auto", "auto-off", "auto-pause", "auto-stop", "auto-close")):
        out["on"] = False
        out["how"] = "data-e2e-state 表明未开启连播"
        sig.append(f"data-e2e-state={e2e_state!r} → 关")
        return out
    if "auto-playing" in e2e_state or "auto-play-on" in e2e_state:
        out["on"] = True
        out["how"] = "data-e2e-state 表明正在自动连播"
        sig.append(f"data-e2e-state={e2e_state!r} → 开")
        return out

    # ---------- ② 内层 button.xg-switch 的 class（真机校准：开关开时有 -checked） ----------
    btn_checked = data.get("btnChecked")
    if btn_checked is True:
        out["on"] = True
        out["how"] = "内层开关 class=xg-switch-checked（开）"
        sig.append(f"btnChecked={btn_checked}（{data.get('targetCls') or ''}）→ 开")
        return out
    if btn_checked is False and data.get("targetCls"):
        out["on"] = False
        out["how"] = "内层开关 class 没有 xg-switch-checked（关）"
        sig.append(f"btnChecked={btn_checked}（{data.get('targetCls') or ''}）→ 关")
        return out

    # ---------- ③ aria-checked（**不可靠**，只有①②都读不出来时才用） ----------
    checked = str(data.get("checked") or "").strip().lower()
    if checked in ("true", "false"):
        out["on"] = checked == "true"
        out["how"] = "aria-checked（备用判据）"
        sig.append(f"aria-checked={checked}（仅备用：真机实测开关开/关都是 true）")
        return out

    toks = " ".join(str(t) for t in (data.get("tokens") or [])).lower()
    blob = toks + " " + e2e_state
    off_hit = next((w for w in ("-off", "off", "close", "closed", "disable", "disabled") if w in blob), "")
    on_hit = next((w for w in ("auto-playing", "auto-play-on", "is-auto-play", "playing",
                               "active", "checked", "selected", "enable", "enabled") if w in blob), "")
    if on_hit and not off_hit:
        out["on"] = True
        out["how"] = f"data-e2e-state/class 命中 {on_hit!r}"
        sig.append(f"命中关键词 {on_hit!r} → 开")
        return out
    if off_hit and not on_hit:
        out["on"] = False
        out["how"] = f"class/属性命中 {off_hit!r}"
        sig.append(f"class 命中 {off_hit!r} → 关")
        return out

    reds, greys = int(data.get("reds") or 0), int(data.get("greys") or 0)
    dots = [str(d) for d in (data.get("dots") or [])]
    red_dots = [d for d in dots if d.startswith("red:")]
    grey_dots = [d for d in dots if d.startswith("grey:")]
    if red_dots and not grey_dots:
        out["on"] = True
        out["how"] = "小红点(红=开启)"
        sig.append(f"小红点={red_dots[:2]}")
        return out
    if grey_dots and not red_dots:
        out["on"] = False
        out["how"] = "小灰点(灰=关闭)"
        sig.append(f"小灰点={grey_dots[:2]}")
        return out
    if reds and not greys:
        out["on"] = True
        out["how"] = "整体红色(开)"
        sig.append(f"红色信号={reds}")
        return out
    if greys and not reds:
        out["on"] = False
        out["how"] = "整体灰白(关)"
        sig.append(f"灰色信号={greys}")
        return out
    sig.append(f"判据不足（红={reds} 灰={greys} 点={dots[:3]}）")
    return out


def pick_autoplay_match(matches, inner_h: float | None = None) -> dict | None:
    """★ v1.0.2：从「连播」开关的**所有**匹配里挑一个（纯函数，单测直接用假数据）。

    真机教训（2026-10-15 15:33 dump）：页面里有 **3 条滑片**，每条滑片都有自己的
    `[data-e2e="video-player-auto-play"]`；`document.querySelector` 拿到的第一条在
    **视口外**（实测 y=-39）—— 点它等于点了个寂寞，状态永远不翻转。
    所以规则是：
      ① 只认**在视口内**（y ≥ -1 且 y+h ≤ 视口高+1）且宽高正常的；
      ② 没有视口内的 → 退而求其次取"可见"的第一个（并标记 how 说明它不在视口内）；
      ③ 都没有 → None（调用方按"没找到"记一行日志）。

    返回 {'match', 'selector', 'how', 'in_view'}：
      · selector **优先指向内层开关按钮**（`[data-dsh-auto-btn="N"]`，真机实测能点响的是它），
        没有按钮才退回外层 `[data-dsh-auto-idx="N"]`。
    """
    cands: list[dict] = []
    for raw in list(matches or []):
        if not isinstance(raw, dict):
            continue
        try:
            m = dict(raw)
            m["idx"] = int(m.get("idx"))
            m["x"], m["y"] = int(m.get("x") or 0), int(m.get("y") or 0)
            m["w"], m["h"] = int(m.get("w") or 0), int(m.get("h") or 0)
        except Exception:  # noqa: BLE001
            continue
        if m["w"] < 4 or m["h"] < 4:
            continue
        cands.append(m)
    if not cands:
        return None

    def _in_view(m: dict) -> bool:
        if not inner_h:
            return bool(m.get("inView"))
        return m["y"] >= -1 and (m["y"] + m["h"]) <= (float(inner_h) + 1)

    in_view = [m for m in cands if _in_view(m)]
    visible = [m for m in cands if m.get("vis") or m.get("inView")]
    pick = (in_view or visible or [None])[0]
    if pick is None:
        return None
    in_view_hit = bool(in_view)
    if pick.get("hasBtn"):
        selector = f'[data-dsh-auto-btn="{pick["idx"]}"]'
    else:
        selector = f'[data-dsh-auto-idx="{pick["idx"]}"]'
    return {
        "match": pick,
        "selector": selector,
        "in_view": in_view_hit,
        "how": (
            f'真实属性 video-player-auto-play（第 {pick["idx"] + 1}/{len(cands)} 个'
            + ("，视口内" if in_view_hit else "，**不在视口内**")
            + ("；点内层开关按钮 " + str(pick.get("btnCls") or "button") if pick.get("hasBtn") else "；点外层容器")
            + ")"
        ),
    }


def autoplay_fingerprint(info: dict) -> str:
    """★ v1.0.2：「连播」开关的外观指纹（判据读不出来时，用"点前/点后指纹变没变"兜底）。"""
    data = dict(info or {})
    if not data.get("found"):
        return "missing"
    dots = ",".join(sorted(str(d) for d in (data.get("dots") or []))[:4])
    return "|".join([
        str(data.get("cls") or ""),
        str(data.get("checked") or ""),
        str(data.get("e2eState") or ""),
        str(data.get("targetCls") or ""),
        dots,
        f"reds={data.get('reds')}",
        f"greys={data.get('greys')}",
    ])


# ============================================================
#  ★ v1.0.3（本次）：用户给了**明确的快捷键与硬性时限**，照做
#    用户原话要点：
#      · 「自动连播的快捷键关闭是 **K**，开启评论区的快捷键是 **X**」
#      · 「进入作品后**立马三秒内使用快捷键 K 关闭连播**，之后**五秒内使用快捷键 P 点推荐**，
#         如果没有反应，**可以点图片中的作者上方的推荐**（截图里作者昵称上方有
#         「👍 点击推荐 >」这个按钮）」
#      · 「之后如果有评论**点击快捷键 X 打开评论区**，如果失败就**手动点开评论区**」
#      · 「**一定要在 7 秒内关闭连播**，**如果视频滑动了，那就滑回来关**」
#
#    时限（写死，配置里可调但都夹取，见 config.ActionsConfig）：
#      · 进作品后 **3 秒内**按下 K            → AUTOPLAY_K_WITHIN
#      · **7 秒内**必须把连播关掉（含兜底点击）→ AUTOPLAY_OFF_DEADLINE
#      · 连播关掉后 **5 秒内**按下 P           → RECOMMEND_P_DEADLINE
# ============================================================

#: 进入作品后多少秒内要按下快捷键 K（用户硬要求：3 秒）
AUTOPLAY_K_WITHIN = 3.0
#: 关连播的总预算（用户硬要求：7 秒内必须关掉；超了只记警告、继续流程）
AUTOPLAY_OFF_DEADLINE = 7.0
#: 连播关掉之后多少秒内要按下快捷键 P（用户硬要求：5 秒）
RECOMMEND_P_DEADLINE = 5.0

#: 按 K 成功关掉连播那行日志（第 N 次 / 用时 X 秒；单测直接断言这几串字）
AUTOPLAY_K_CLOSED_TEXT = "按 K 关闭连播（第 %d 次，用时 %.1f 秒）→ 连播已关闭"
#: 按 K 之后仍开着 → 改用点击开关，最终关掉那行日志
AUTOPLAY_CLICK_CLOSED_TEXT = (
    "按 K 关闭连播（第 %d 次，用时 %.1f 秒）仍开启，改用点击开关（用时 %.1f 秒）→ 已关闭"
)
#: 7 秒内没能关掉（用户要求"如实记一行警告，继续流程"）
AUTOPLAY_DEADLINE_TEXT = "⚠ 7 秒内没能关闭连播（继续，不影响后续）"
#: 作品被自动滑走 → 滑回目标作品（第 N 次）
AUTOPLAY_BACK_TEXT = "作品已自动滑到下一条（当前 %s ≠ 目标 %s）→ 滑回目标作品（第 %d 次）"
#: 滑回成功 → 再按一次 K 关连播
AUTOPLAY_BACK_OK_TEXT = "已滑回目标作品（%s）→ 再按一次 K 关连播"
#: 滑不回去（目标作品已经不在了）→ 只记一行，继续流程
AUTOPLAY_BACK_FAIL_TEXT = "滑不回目标作品（当前 %s）→ 继续（不影响后续）"

#: ★ v1.0.3：按 P 没反应后**点作者昵称上方的「点击推荐」**成功那行日志（用户给的截图）
RECOMMEND_HINT_OK_TEXT = "点了作者上方的「点击推荐」"
#: 找不到作者上方的「点击推荐」→ 才去走 ⋯ 菜单
RECOMMEND_HINT_MISS_TEXT = "作者上方没找到「点击推荐」（改用「更多」菜单）"

#: ★ v1.0.3：评论优先按 X 打开评论区
COMMENT_X_OPEN_TEXT = "已按快捷键 X 打开评论区（用时 %.1f 秒）"
COMMENT_X_FAIL_TEXT = "按 X 没能打开评论区（用时 %.1f 秒）→ 改用点击右侧竖排第 2 个图标打开"
COMMENT_X_FALLBACK_TEXT = "已点右侧竖排的评论图标打开评论区"

#: ★ v1.0.4（本次，用户原话：「打开评论区可以**定位作品右边点赞收藏中间的那一块区域**，
#:   **先定位看看能不能打开评论区**，如果**没有打开评论区再使用快捷键 X**」）
#:   评论三步法的日志文案（每一步都要打日志，写明点了哪个元素 / 坐标 / 是否打开成功）
COMMENT_MID_CLICK_TEXT = (
    "已点「点赞与收藏中间」的评论区（定位=%s；坐标=%s,%s；用时 %.1f 秒）→ 评论区已打开"
)
COMMENT_MID_MISS_TEXT = (
    "没定位到「点赞与收藏中间」那一块区域（点赞/收藏元素不在视口内或没找到）→ 直接改用快捷键 X"
)
COMMENT_MID_FAIL_TEXT = (
    "点了「点赞与收藏中间」的评论区（定位=%s；坐标=%s,%s；用时 %.1f 秒）→ **评论区没打开** → 改用快捷键 X"
)
COMMENT_X_OPEN_AFTER_MID_TEXT = "按 X 之后评论区打开了（用时 %.1f 秒）"
COMMENT_X_SKIP_MID_TEXT = "没定位到「点赞与收藏中间」的评论区 → 直接按快捷键 X（用时 %.1f 秒）"
COMMENT_FALLBACK_ALL_TEXT = (
    "「点赞与收藏中间」与快捷键 X 都没打开评论区 → 回退到普通流程的评论处理（点右侧竖排评论图标 + 占位区唤醒）"
)
#: ★ v1.0.4 真机修正：有时候"评论区已经开了"，但**输入框这一刻还没渲染出来**
#: （真机日志：点中间区域那一行写着"→ 评论区已打开"，紧接着却又走了回退 —— 原因是
#:  `_quick_input()` 当场没找到输入框）。这种情况**不是**"两条路都没打开"，日志要说准确。
COMMENT_PANEL_OK_INPUT_LATE_TEXT = (
    "评论区其实已经打开了（「点赞与收藏中间」那一步成功），只是输入框这一刻还没渲染出来 → "
    "按普通流程继续拿输入框（点占位区/再点评论图标）"
)
COMMENT_SKIP_ALL_TEXT = (
    "评论区始终打不开 → 跳过这条评论（不影响点赞/收藏；已把现场结构存到 debug/）"
)

#: ★ v1.0.20（本次④，用户原话：「第一个作品**打不开评论区**导致评论失败」）
#:   打开评论区 = **最多 3 回合**，每回合都探测、打开就停；每回合都打这一行（用户点名形态）：
#:     `打开评论区：回合 1（方式=点「点赞与收藏中间」的评论入口）→ 状态=已打开`
COMMENT_ROUND_LOG = "打开评论区：回合 %d（方式=%s）→ 状态=%s"
#: 三回合都没打开 → 记失败（用户点名逐字），**不影响后续作品**
COMMENT_ROUNDS_FAIL_TEXT = "评论区打不开（已试 3 回合）"

#: ★ v1.0.10（P1，用户原话：「**评论区打开后又关闭了**（可能是命令冲突）」）
#:   根因：**"点赞与收藏中间那块区域"和快捷键 X 是同一个开关** —— 面板已经开着时再点/再按
#:   就会把它关掉。所以流程改成"**每一步动作之前都先判一次状态**"，这几行就是判定日志。
COMMENT_STATE_OPEN_SKIP_TEXT = (
    "评论区状态=已打开（跳过开启动作，0 次点击 0 次按键）→ 直接进输入"
)
COMMENT_STATE_CLOSED_CLICK_TEXT = (
    "评论区状态=未打开（判据：%s）→ 点击「点赞与收藏中间」那块区域开启"
)
COMMENT_STATE_OPEN_AFTER_CLICK_TEXT = (
    "评论区状态=已打开（点完之后再判：%s）→ 直接进输入，不再按 X"
)
COMMENT_STATE_CLOSED_PRESS_X_TEXT = (
    "评论区状态=仍未打开 → 按快捷键 X 开启（只按一次）"
)

#: 键盘快捷键（用户明确指定；先小写，必要时再试大写）
AUTOPLAY_KEYS: tuple[str, ...] = ("k", "K")
COMMENT_KEYS: tuple[str, ...] = ("x", "X")
#: ★ v1.0.4：按 P **只按一次**（用户原话：「对于推荐的流程**已经可以确定使用快捷键 P 可以的**，
#:   之后的对于推荐的**都可以不用执行了**，现在**多余的执行会把推荐给取消了**」）。
#:   旧版这里是 ("P", "p") —— 等于同一条作品按两次 P，而 P 是**开关**：按第二下就把推荐取消了。
#:   所以只保留一次；重复按 P 的行为在 v1.0.4 里被彻底去掉。
RECOMMEND_KEYS: tuple[str, ...] = ("P",)

#: 按 P 成功（或认为已生效）后那一行日志（★ v1.0.4 用户点名要求逐字给出）
RECOMMEND_DONE_TEXT = "已按 P 完成推荐（后续不再做任何推荐相关操作）"
#: 按了 P（按下成功）那一行（紧接着就会打上面那行"完成推荐"）
RECOMMEND_PRESSED_TEXT = "已按快捷键 P（只按一次）"
#: 按了 P 但连"按下"都没成功 → 才允许走一次兜底
RECOMMEND_P_NOT_PRESSED_TEXT = "按 P 完全没反应（键盘调用失败）→ 走一次兜底（最多一次）"

#: ★ v1.0.4：**绝对不许**按的键（用户原话：「**请不要进行暂停**」「全程不许发送空格键」）。
#:   空格在抖音播放器里 = 播放/暂停，按一下就把视频暂停了。
FORBIDDEN_HOTKEYS: tuple[str, ...] = (" ", "Space", "Spacebar", "space")

#: ★ v1.0.4：**绝对不许**点的容器（用户原话：「**不许点视频画面**（点画面会暂停/播放）」）。
#:   `_focus_for_hotkey` 以前命中 `#sliderVideo` / `video` 的中心 → 点一下就把视频暂停了，
#:   所以这些选择器现在只用来**判断播放器范围**，绝不会再作为点击目标。
PLAYER_CONTAINER_SELECTORS: tuple[str, ...] = (
    "#sliderVideo",
    "video",
    '[data-e2e="video-detail"]',
    '[data-e2e="detail-video-player"]',
    '[data-e2e="video-player"]',
    '[data-e2e="feed-active-video"]',
)

#: 需要焦点时**只允许**点"页面空白/非播放器区域"（坐标由 viewport 比例给出；
#: 顺序＝优先右上角页面留白 → 顶部空白 → 左边栏空白）。绝不落在播放器容器里。
BLANK_SAFE_POINTS: tuple[tuple[float, float], ...] = (
    (0.977, 0.035),
    (0.50, 0.012),
    (0.016, 0.30),
)

#: ★ v1.0.4：点"页面空白"**之前**先问一句"这一点上到底是哪个元素、在不在播放器里"。
#: 命中播放器容器（或 video 元素本身）→ Python 侧直接跳过这个点，**绝不点视频画面**。
BLANK_HIT_JS = r"""
(args) => {
  const x = Number(args && args.x), y = Number(args && args.y);
  const out = { x: x, y: y, hit: '', inPlayer: false, tag: '', e2e: '', cls: '' };
  try {
    const el = document.elementFromPoint(x, y);
    if (!el) { out.hit = '（空）'; return out; }
    out.tag = String(el.tagName || '').toLowerCase();
    out.e2e = el.getAttribute('data-e2e') || '';
    out.cls = String(el.className == null ? '' : el.className).slice(0, 80);
    out.hit = out.tag + (out.e2e ? '[data-e2e="' + out.e2e + '"]' : '') + '.' + out.cls;
    if (out.tag === 'video') { out.inPlayer = true; return out; }
    const sels = ['#sliderVideo', '[data-e2e="video-detail"]', '[data-e2e="detail-video-player"]',
                  '[data-e2e="video-player"]', '[data-e2e="feed-active-video"]',
                  '#videoPlayer', '.xgplayer', '[class*="xgplayer"]'];
    for (const s of sels) {
      try { if (el.closest(s)) { out.inPlayer = true; return out; } } catch (e) {}
    }
  } catch (e) { out.error = String(e); }
  return out;
}
"""

#: 读"当前正在播放的是哪条作品"（先真实属性，再退回 URL 里的 modal_id / /video|/note/<id>）
CURRENT_AWEME_JS = r"""
() => {
  const out = { aweme_id: '', how: '', url: location.href, path: location.pathname, title: '' };
  const dig = (v) => String(v == null ? '' : v).replace(/[^0-9]/g, '');
  const isId = (v) => /^\d{6,}$/.test(dig(v));
  try {
    const vid = document.querySelector('[data-e2e="feed-active-video"][data-e2e-vid]');
    if (vid && isId(vid.getAttribute('data-e2e-vid'))) {
      out.aweme_id = dig(vid.getAttribute('data-e2e-vid')); out.how = 'feed-active-video[e2e-vid]';
    }
    if (!out.aweme_id) {
      const info = document.querySelector('[data-e2e="video-info"][data-e2e-aweme-id]');
      if (info && isId(info.getAttribute('data-e2e-aweme-id'))) {
        out.aweme_id = dig(info.getAttribute('data-e2e-aweme-id')); out.how = 'video-info[e2e-aweme-id]';
      }
    }
    if (!out.aweme_id) {
      // 视口内那条滑片自己带的 id（多滑片页面里必须挑视口内的那条）
      for (const el of Array.from(document.querySelectorAll('[data-e2e-vid],[data-aweme-id]'))) {
        const v = el.getAttribute('data-e2e-vid') || el.getAttribute('data-aweme-id');
        if (!isId(v)) continue;
        const r = el.getBoundingClientRect();
        if (r.width < 4 || r.height < 4) continue;
        if (r.top < -1 || r.top > innerHeight) continue;
        out.aweme_id = dig(v); out.how = 'visible[data-e2e-vid]';
        break;
      }
    }
    const desc = document.querySelector('[data-e2e="video-desc"]');
    if (desc) out.title = String(desc.textContent || '').replace(/\s+/g, ' ').trim().slice(0, 80);
  } catch (e) { out.error = String(e); }
  return out;
}
"""


def aweme_id_from_url(url: str) -> str:
    """★ v1.0.3：从 URL 里抠作品 id（`modal_id=` / `/video/<id>` / `/note/<id>`）。

    纯函数（单测直接用假 URL 断言）。抠不到返回空串 —— 调用方据此"不判定滑走"。
    """
    u = str(url or "")
    if not u:
        return ""
    m = re.search(r"[?&]modal_id=(\d{6,})", u)
    if m:
        return m.group(1)
    m = re.search(r"/(?:video|note)/(\d{6,})", u)
    if m:
        return m.group(1)
    m = re.search(r"[?&]aweme_id=(\d{6,})", u)
    if m:
        return m.group(1)
    return ""


def slide_back_needed(current_id: str, target_id: str) -> bool:
    """★ v1.0.3：**要不要滑回目标作品**（纯函数，单测直接断言）。

    用户要求：「如果视频滑动了，那就滑回来关」。规则（保守，绝不误判）：
      · 目标 id 为空 → False（不知道目标是谁，不动）；
      · 当前 id 读不出来（空 / 非数字）→ False（读不到就当没滑走，不乱滑）；
      · 两个 id 都在且**不相等** → True。
    """
    cur = str(current_id or "").strip()
    tgt = str(target_id or "").strip()
    if not cur or not tgt:
        return False
    if not cur.isdigit() or not tgt.isdigit():
        return False
    return cur != tgt


#: 找"上一个作品"按钮（滑回目标作品的兜底；首选真实属性，其次 aria/title/文案）
SLIDE_BACK_JS = r"""
() => {
  const clean = (t) => String(t == null ? '' : t).replace(/\s+/g, ' ').trim();
  const out = { found: false, how: '', text: '', e2e: '', cls: '', aria: '', x: -1, y: -1, w: 0, h: 0,
                candidates: [] };
  document.querySelectorAll('[data-dsh-rec="prev"]').forEach((el) => el.removeAttribute('data-dsh-rec'));
  const rect = (el) => { try { const r = el.getBoundingClientRect();
      return { x: Math.round(r.left), y: Math.round(r.top), w: Math.round(r.width), h: Math.round(r.height) }; }
    catch (e) { return { x: -1, y: -1, w: 0, h: 0 }; } };
  const vis = (el) => { try { const r = el.getBoundingClientRect();
      if (!r || r.width < 6 || r.height < 6) return false;
      const st = getComputedStyle(el);
      return st.display !== 'none' && st.visibility !== 'hidden' && Number(st.opacity) !== 0; }
    catch (e) { return false; } };
  // ① 真实属性优先（抖音改过好几次名，多写几个）
  const e2eWanted = ['video-switch-prev', 'video-prev', 'feed-switch-prev', 'video-player-prev'];
  for (const e of e2eWanted) {
    const el = document.querySelector('[data-e2e="' + e + '"]');
    if (el && vis(el)) {
      try { el.setAttribute('data-dsh-rec', 'prev'); } catch (err) {}
      out.found = true; out.how = 'e2e(' + e + ')'; out.e2e = e;
      out.cls = String(el.className == null ? '' : el.className).slice(0, 80);
      Object.assign(out, rect(el));
      return out;
    }
  }
  // ② 文案 / aria-label / title 里含"上一个"的可点元素
  const words = ['上一个', '上一条', '上一个作品'];
  const cands = [];
  for (const el of Array.from(document.querySelectorAll('button,div,span,a,[role="button"]'))) {
    const aria = el.getAttribute('aria-label') || '';
    const title = el.getAttribute('title') || '';
    let own = '';
    try { for (const n of Array.from(el.childNodes || [])) if (n.nodeType === 3) own += n.nodeValue || ''; } catch (e) {}
    own = clean(own);
    const blob = aria + ' ' + title + ' ' + own;
    if (!words.some((w) => blob.indexOf(w) >= 0)) continue;
    const r = rect(el);
    if (r.w < 8 || r.h < 8) continue;
    if (!vis(el)) continue;
    cands.push({ aria: aria, title: title, own: own, cls: String(el.className == null ? '' : el.className).slice(0, 60), ...r, el: el });
  }
  out.candidates = cands.slice(0, 6).map((c) => ({ aria: c.aria, title: c.title, own: c.own, cls: c.cls,
                                                   x: c.x, y: c.y, w: c.w, h: c.h }));
  if (cands.length) {
    const pick = cands[0];
    try { pick.el.setAttribute('data-dsh-rec', 'prev'); } catch (err) {}
    out.found = true; out.how = 'text/aria(' + (pick.aria || pick.title || pick.own) + ')';
    out.text = clean(pick.aria || pick.title || pick.own);
    out.aria = pick.aria; out.cls = pick.cls;
    out.x = pick.x; out.y = pick.y; out.w = pick.w; out.h = pick.h;
  }
  return out;
}
"""

#: 找作者昵称上方的「点击推荐」（用户截图：作者昵称上方有「👍 点击推荐 >」）
RECOMMEND_HINT_JS = r"""
() => {
  const clean = (t) => String(t == null ? '' : t).replace(/[\s\u00a0\u3000]+/g, '');
  const out = { found: false, how: '', text: '', e2e: '', cls: '', aria: '', x: -1, y: -1, w: 0, h: 0,
                html: '', authorTop: -1, authorNick: '', candidates: [] };
  document.querySelectorAll('[data-dsh-rec="hint"]').forEach((el) => el.removeAttribute('data-dsh-rec'));
  const rect = (el) => { try { const r = el.getBoundingClientRect();
      return { x: Math.round(r.left), y: Math.round(r.top), w: Math.round(r.width), h: Math.round(r.height) }; }
    catch (e) { return { x: -1, y: -1, w: 0, h: 0 }; } };
  const vis = (el) => { try { const r = el.getBoundingClientRect();
      if (!r || r.width < 6 || r.height < 6) return false;
      const st = getComputedStyle(el);
      return st.display !== 'none' && st.visibility !== 'hidden' && Number(st.opacity) !== 0; }
    catch (e) { return false; } };
  const ownText = (el) => { let t = '';
    try { for (const n of Array.from(el.childNodes || [])) if (n.nodeType === 3) t += n.nodeValue || ''; }
    catch (e) {}
    return clean(t); };

  // 作者信息区：右半边最上面那个 /user/ 链接 = 作者昵称那一行
  try {
    let best = null;
    for (const a of Array.from(document.querySelectorAll('a[href*="/user/"]'))) {
      const r = a.getBoundingClientRect();
      if (!r || r.width < 4 || r.height < 4) continue;
      if (r.left < innerWidth * 0.30) continue;
      if (!best || r.top < best.top) best = { top: r.top, left: r.left };
    }
    if (best) out.authorTop = Math.round(best.top);
    const nk = document.querySelector('[data-e2e="feed-video-nickname"], [data-e2e="video-info"] [data-e2e*="nickname"]');
    if (nk) out.authorNick = clean(nk.textContent).slice(0, 30);
  } catch (e) {}

  // 安全禁区：绝不点这些
  const danger = /举报|取消关注|删除|拉黑|屏蔽|投诉|分享|收藏|点赞|关注$/;
  const cands = [];
  const all = Array.from(document.querySelectorAll('div,span,a,button,p,em,i,strong,[role="button"]'));
  for (const el of all) {
    const aria = el.getAttribute('aria-label') || '';
    const title = el.getAttribute('title') || '';
    const own = ownText(el);
    const blob = own + ' ' + clean(aria) + ' ' + clean(title);
    if (!blob) continue;
    const hitClick = blob.indexOf('点击推荐') >= 0;
    const hitRec = blob === '推荐' || blob === '👍推荐' || blob === '推荐>' || blob === '推荐 >';
    if (!hitClick && !hitRec) continue;
    if (danger.test(blob)) continue;
    const r = rect(el);
    if (r.w < 8 || r.h < 6 || r.w > 260 || r.h > 70) continue;
    if (r.x < innerWidth * 0.30) continue;                 // 左半边（导航）不算
    if (!vis(el)) continue;
    const aboveAuthor = out.authorTop >= 0 ? (r.y <= out.authorTop + 60) : true;
    cands.push({ text: own, aria: aria, title: title, e2e: el.getAttribute('data-e2e') || '',
                 cls: String(el.className == null ? '' : el.className).slice(0, 90),
                 hitClick: hitClick, aboveAuthor: aboveAuthor, ...r,
                 html: String(el.outerHTML || '').slice(0, 400), el: el });
  }
  out.candidates = cands.slice(0, 8).map((c) => ({ text: c.text, aria: c.aria, e2e: c.e2e, cls: c.cls,
                                                   hitClick: c.hitClick, aboveAuthor: c.aboveAuthor,
                                                   x: c.x, y: c.y, w: c.w, h: c.h }));
  if (!cands.length) return out;
  // ① 文案含「点击推荐」+ 在作者昵称上方 → ② 文案含「点击推荐」→ ③ 作者上方的「推荐」
  let pick = cands.filter((c) => c.hitClick && c.aboveAuthor)[0]
          || cands.filter((c) => c.hitClick)[0]
          || cands.filter((c) => c.aboveAuthor)[0];
  if (!pick) return out;
  try { pick.el.setAttribute('data-dsh-rec', 'hint'); } catch (e) {}
  out.found = true;
  out.how = 'text(' + (pick.text || pick.aria || pick.title) + ')'
            + (pick.e2e ? '｜e2e=' + pick.e2e : '')
            + (pick.aboveAuthor ? '｜在作者昵称上方' : '｜（不在作者上方，按文案命中）');
  out.text = pick.text; out.e2e = pick.e2e; out.aria = pick.aria; out.cls = pick.cls;
  out.x = pick.x; out.y = pick.y; out.w = pick.w; out.h = pick.h; out.html = pick.html;
  return out;
}
"""

#: 评论区开没开（按 X 之后用它校验；也用于"兜底点开"之后复核）
COMMENT_PANEL_OPEN_JS = r"""
() => {
  const clean = (t) => String(t == null ? '' : t).replace(/\s+/g, ' ').trim();
  const vis = (el) => { try { const r = el.getBoundingClientRect();
      if (!r || r.width < 8 || r.height < 8) return false;
      const st = getComputedStyle(el);
      return st.display !== 'none' && st.visibility !== 'hidden' && Number(st.opacity) !== 0; }
    catch (e) { return false; } };
  const out = { open: false, inputVisible: false, listTitle: false, titleText: '', items: 0,
                inputSel: '', url: location.href, how: '', signals: [] };
  const sels = ['div[contenteditable="true"].public-DraftEditor-content',
                '[data-e2e="comment-input"]', 'div[contenteditable="true"]',
                'textarea[placeholder*="评论"]', 'input[placeholder*="评论"]'];
  for (const s of sels) {
    const el = document.querySelector(s);
    if (el && vis(el)) { out.inputVisible = true; out.inputSel = s; break; }
  }
  for (const el of Array.from(document.querySelectorAll('div,span,h1,h2,h3,p'))) {
    const t = clean(el.textContent);
    if (t !== '全部评论' && t !== '评论 ' && t !== '条评论') continue;
    if (!vis(el)) continue;
    out.listTitle = true; out.titleText = t; break;
  }
  out.items = document.querySelectorAll('[data-e2e="comment-item"]').length;
  out.listBox = Boolean(document.querySelector('[data-e2e="comment-list"]'));
  out.open = out.inputVisible || out.listTitle || out.items > 0 || out.listBox;
  // ★ v1.0.10（P1）：把"凭什么判成已打开"讲清楚（用户要求日志里能看到原始判据）
  if (out.inputVisible) out.signals.push('输入框可见(' + out.inputSel + ')');
  if (out.listTitle) out.signals.push('评论列表标题=' + out.titleText);
  if (out.items > 0) out.signals.push('评论条目=' + out.items + ' 条');
  if (out.listBox) out.signals.push('评论列表容器存在');
  out.how = out.signals.length ? out.signals.join('；') : '没有任何"已打开"的迹象';
  return out;
}
"""

#: ★ v1.0.4（本次，用户原话：「打开评论区可以**定位作品右边点赞收藏中间的那一块区域**，
#:   **先定位看看能不能打开评论区**，如果**没有打开评论区再使用快捷键 X**」）
#:
#: 定位"点赞与收藏中间那一块"= **评论区入口**（抖音右侧竖排顺序是 ❤️点赞 → 💬评论 → ⭐收藏）。
#: 做法（真实属性优先，几何中点兜底），**只标记、不点击**（点击交给 Python 走真鼠标，便于日志/单测）：
#:   ① 找点赞：`[data-e2e="video-player-digg"]`；找收藏：`[data-e2e="video-player-collect"]`
#:      （都要求**在视口内**，否则说明播放器弹层不在这儿 → 不乱点）；
#:   ② 取两者 y 的**中间值**作为那一行的中心；
#:   ③ 先用真实属性 `[data-e2e="feed-comment-icon"]` 看它是不是正好落在这个中间区间里
#:      （✓ 最可信）；不是就用 `elementFromPoint(收藏左边一点, 中间y))` 探测"那一点上到底是哪个可点元素"
#:      （点必须**不是**点赞/收藏本身，也不是头像/分享/⋯）；
#:   ④ 打上 `data-dsh-mid="1"` 标记，返回定位方式 / 文案 / e2e / 坐标（调用方拿去点 + 写日志）。
COMMENT_MID_MARK = '[data-dsh-mid="1"]'

COMMENT_ENTRY_MID_JS = r"""
() => {
  const clean = (t) => String(t == null ? '' : t).replace(/\s+/g, ' ').trim();
  const rect = (el) => { try { const r = el.getBoundingClientRect();
      return { x: r.left, y: r.top, w: r.width, h: r.height, cx: r.left + r.width / 2,
               cy: r.top + r.height / 2, b: r.bottom }; }
    catch (e) { return { x: -1, y: -1, w: 0, h: 0, cx: -1, cy: -1, b: -1 }; } };
  const inView = (b) => (b.w >= 8 && b.h >= 8 && b.b > 0 && b.y < innerHeight);
  const isForbidden = (el) => {
    const toks = [String(el.getAttribute && (el.getAttribute('data-e2e') || '') || ''),
                  String(el.className == null ? '' : el.className),
                  String(el.getAttribute && (el.getAttribute('aria-label') || '') || ''),
                  String(el.getAttribute && (el.getAttribute('title') || '') || '')].join(' ').toLowerCase();
    return /avatar|share|more|follow|danmaku/.test(toks);
  };
  const out = { found: false, how: '', text: '', e2e: '', cls: '', tag: '',
                x: -1, y: -1, w: 0, h: 0, midY: -1,
                like: null, collect: null, comment: null, hit: null, url: location.href };
  try {
    document.querySelectorAll('[data-dsh-mid]').forEach((el) => el.removeAttribute('data-dsh-mid'));
    const pickInView = (sel) => {
      for (const el of Array.from(document.querySelectorAll(sel))) {
        const b = rect(el);
        if (inView(b)) return { el: el, b: b };
      }
      return null;
    };
    const L = pickInView('[data-e2e="video-player-digg"]');
    const C = pickInView('[data-e2e="video-player-collect"]');
    if (!L || !C) return out;                       // 看不到点赞/收藏 → 不点（拒绝乱猜）
    out.like = { x: Math.round(L.b.cx), y: Math.round(L.b.cy), bottom: Math.round(L.b.b) };
    out.collect = { x: Math.round(C.b.cx), y: Math.round(C.b.cy), top: Math.round(C.b.y) };
    // 中间那一行 = 点赞和收藏**两个元素之间**的中点
    const midY = Math.round((L.b.b + C.b.y) / 2);
    const cx = Math.round((L.b.cx + C.b.cx) / 2);
    out.midY = midY;

    // ① 真实属性优先：评论图标是不是就在这一行上（在点赞下面、收藏上面）
    const cm = pickInView('[data-e2e="feed-comment-icon"]');
    if (cm && cm.b.y >= L.b.b - 4 && cm.b.b <= C.b.y + 4) {
      const b = cm.b;
      out.mid = { x: Math.round(b.x), y: Math.round(b.y), w: Math.round(b.w), h: Math.round(b.h) };
      out.how = '真实属性 data-e2e="feed-comment-icon"（点赞与收藏中间）';
      out.text = clean(cm.el.textContent).slice(0, 12);
      out.e2e = cm.el.getAttribute('data-e2e') || '';
      out.cls = String(cm.el.className == null ? '' : cm.el.className).slice(0, 80);
      out.tag = String(cm.el.tagName || '').toLowerCase();
      out.x = Math.round(b.cx); out.y = Math.round(b.cy);
      out.w = Math.round(b.w); out.h = Math.round(b.h);
      try { cm.el.setAttribute('data-dsh-mid', '1'); } catch (e) {}
      out.found = true;
      out.comment = { x: out.x, y: out.y };
      return out;
    }

    // ② 几何兜底：先试"中间那一行、点赞元素正下方/收藏元素正上方"的一点
    const probes = [[cx, midY], [Math.round(cx), Math.round((L.b.b + midY) / 2)],
                    [Math.round(L.b.x - 12), midY], [Math.round(C.b.x - 12), midY]];
    for (const p of probes) {
      let el = null;
      try { el = document.elementFromPoint(p[0], p[1]); } catch (e) { el = null; }
      if (!el) continue;
      let hit = el;
      for (let i = 0; i < 5 && hit && hit.parentElement; i++) {
        const b = rect(hit);
        if (b.w >= 18 && b.h >= 18 && b.w <= 160 && b.h <= 160) break;
        hit = hit.parentElement;
      }
      if (!hit || isForbidden(hit)) continue;
      const hb = rect(hit);
      if (!inView(hb)) continue;
      const toks = [String(hit.getAttribute('data-e2e') || ''), String(hit.className == null ? '' : hit.className)]
        .join(' ').toLowerCase();
      if (/video-player-digg|video-player-collect|user-info-like/.test(toks)) continue;   // 绝不点成点赞/收藏
      out.mid = { x: Math.round(hb.x), y: Math.round(hb.y), w: Math.round(hb.w), h: Math.round(hb.h) };
      out.how = '点赞与收藏的几何中点（elementFromPoint(' + p[0] + ',' + p[1] + ')）';
      out.text = clean(hit.textContent).slice(0, 12);
      out.e2e = hit.getAttribute('data-e2e') || '';
      out.cls = String(hit.className == null ? '' : hit.className).slice(0, 80);
      out.tag = String(hit.tagName || '').toLowerCase();
      out.x = Math.round(hb.cx); out.y = Math.round(hb.cy);
      out.w = Math.round(hb.w); out.h = Math.round(hb.h);
      try { hit.setAttribute('data-dsh-mid', '1'); } catch (e) {}
      out.found = true;
      out.comment = { x: out.x, y: out.y };
      return out;
    }
  } catch (e) { out.error = String(e); }
  return out;
}
"""

#: 评论输入框**真实结构**（本次必须 dump 出来写进选择器；只读，不发送）
COMMENT_INPUT_STRUCT_JS = r"""
() => {
  const clean = (t) => String(t == null ? '' : t).replace(/\s+/g, ' ').trim();
  const rect = (el) => { try { const r = el.getBoundingClientRect();
      return { x: Math.round(r.left), y: Math.round(r.top), w: Math.round(r.width), h: Math.round(r.height) }; }
    catch (e) { return { x: -1, y: -1, w: 0, h: 0 }; } };
  const chain = (el) => { const out = []; let n = el;
    for (let i = 0; i < 5 && n; i++) {
      out.push(String(n.tagName || '').toLowerCase()
               + (n.getAttribute && n.getAttribute('data-e2e') ? '[data-e2e="' + n.getAttribute('data-e2e') + '"]' : '')
               + '.' + String((n.className == null ? '' : n.className)).slice(0, 60));
      n = n.parentElement;
    }
    return out; };
  const out = { found: false, url: location.href, path: location.pathname, inputs: [], e2eList: [] };
  try {
    for (const el of Array.from(document.querySelectorAll('[data-e2e]'))) {
      const v = el.getAttribute('data-e2e');
      if (v && out.e2eList.indexOf(v) === -1) out.e2eList.push(v);
      if (out.e2eList.length > 160) break;
    }
  } catch (e) {}
  const sels = ['[data-e2e="comment-input"]', 'div[contenteditable="true"]',
                'textarea[placeholder*="评论"]', 'input[placeholder*="评论"]', '[contenteditable="true"]'];
  const seen = [];
  for (const s of sels) {
    for (const el of Array.from(document.querySelectorAll(s))) {
      if (seen.indexOf(el) >= 0) continue;
      seen.push(el);
      const r = rect(el);
      out.inputs.push({
        by: s, tag: String(el.tagName || '').toLowerCase(),
        e2e: el.getAttribute('data-e2e') || '',
        cls: String(el.className == null ? '' : el.className).slice(0, 120),
        ce: el.getAttribute('contenteditable') || '',
        role: el.getAttribute('role') || '',
        placeholder: el.getAttribute('placeholder') || '',
        aria: el.getAttribute('aria-label') || '',
        visible: (function () { try { const b = el.getBoundingClientRect();
          return b.width >= 8 && b.height >= 8 && getComputedStyle(el).display !== 'none'; } catch (e2) { return false; } })(),
        text: clean(el.textContent).slice(0, 40), ...r,
        chain: chain(el),
        html: String(el.outerHTML || '').slice(0, 700),
        parentHtml: String((el.parentElement && el.parentElement.outerHTML) || '').slice(0, 1200),
      });
      if (out.inputs.length >= 10) break;
    }
    if (out.inputs.length >= 10) break;
  }
  out.found = out.inputs.length > 0;
  return out;
}
"""


# ------------------------------------------------------------
#  风控 / 身份验证弹窗
#  实测：点「发送」评论后，抖音可能弹出「接收短信验证码 —— 为确保是本人操作…」，
#        这是平台风控拦截，不是选择器失效，必须能识别出来并明确告诉用户。
# ------------------------------------------------------------
VERIFY_DIALOG_TEXTS = [
    "接收短信验证码",
    "为确保是本人操作",
    "请输入验证码",
    "身份验证",
    "使用原设备扫码",
    "请完成安全验证",
]

VERIFY_DIALOG_CANCEL_SELECTORS = [
    'button:has-text("取消")',
    'div[role="button"]:has-text("取消")',
    'span:has-text("取消")',
    'text=取消',
]

FIND_VERIFY_DIALOG_JS = r"""
() => {
  const TEXTS = ['接收短信验证码', '为确保是本人操作', '请输入验证码', '身份验证',
                 '使用原设备扫码', '请完成安全验证'];
  for (const el of Array.from(document.querySelectorAll('div, span, p, h1, h2, h3'))) {
    const t = (el.textContent || '').replace(/\s+/g, ' ').trim();
    if (!t || t.length > 60) continue;
    if (!TEXTS.some((k) => t.indexOf(k) !== -1)) continue;
    const r = el.getBoundingClientRect();
    if (r.width < 80 || r.height < 10) continue;
    if (!el.offsetParent) continue;
    return { found: true, text: t.slice(0, 60) };
  }
  return { found: false };
}
"""

# ★ v1.5.5（任务 20）：评论时弹验证码的检测 —— **只收集**"可见的弹层/对话框"，判断在 Python 里
#   （和 popups.py 的"弹窗容器优先"同一套思路，也方便单测）。
#   ★ 绝对不整页搜文字：页脚/正文里出现"验证码"三个字**不算**（那样必然误判），
#     只把"浮在页面之上的弹层/对话框"交给 Python 去匹配特征。
LIST_CAPTCHA_LAYERS_JS = r"""
() => {
  const CONTAINER_SEL = '[role="dialog"],[role="alertdialog"],dialog,'
    + '[class*="modal"],[class*="dialog"],[class*="popup"],[class*="mask"],[class*="overlay"],'
    + '[class*="layer"],[class*="guide"],[class*="confirm"],[class*="captcha"],[class*="verify"],'
    + '[class*="security"],[id*="modal"],[id*="popup"],[id*="captcha"],[id*="verify"]';
  const vis = (el, minW, minH) => {
    if (!el) return null;
    let cs = null;
    try { cs = getComputedStyle(el); } catch (e) { return null; }
    if (!cs || cs.display === 'none' || cs.visibility === 'hidden') return null;
    if (cs.opacity !== '' && Number(cs.opacity) === 0) return null;
    const r = el.getBoundingClientRect();
    if (r.width < minW || r.height < minH) return null;
    const vw = window.innerWidth || 0, vh = window.innerHeight || 0;
    if (r.bottom < 0 || r.top > vh || r.right < 0 || r.left > vw) return null;   // 必须在可视区
    return { r: r, cs: cs };
  };
  const seen = new Set();
  const layers = [];
  const push = (el) => {
    if (!el || seen.has(el)) return;
    seen.add(el);
    const v = vis(el, 120, 60);            // 弹层不会是 120x60 以下的小东西
    if (!v) return;
    const role = String((el.getAttribute && el.getAttribute('role')) || '').toLowerCase();
    const tag = String(el.tagName || '').toLowerCase();
    const isDialog = (role === 'dialog' || role === 'alertdialog' || tag === 'dialog');
    const pos = String(v.cs.position || '');
    const z = parseInt(v.cs.zIndex || '0', 10) || 0;
    const vw = window.innerWidth || 1, vh = window.innerHeight || 1;
    const area = v.r.width * v.r.height;
    const floating = (pos === 'fixed' || pos === 'absolute');
    // ★ 只有"像弹窗"的才算：role=dialog，或者浮在页面上（fixed/absolute 且 z-index/面积够）
    if (!isDialog && !(floating && (z >= 10 || area >= vw * vh * 0.12))) return;
    let text = '';
    try { text = String(el.textContent || '').replace(/\s+/g, '').slice(0, 600); } catch (e) { text = ''; }
    let codeInput = false, phoneInput = false;
    try {
      for (const inp of Array.from(el.querySelectorAll('input'))) {
        if (!vis(inp, 20, 8)) continue;
        const hint = (((inp.getAttribute && (inp.getAttribute('placeholder') || '')) || '')
          + ((inp.getAttribute && (inp.getAttribute('aria-label') || '')) || '')
          + (inp.name || '') + (inp.id || '') + (inp.type || '')
          + (typeof inp.className === 'string' ? inp.className : '')).toLowerCase();
        if (/验证码|captcha|smscode|checkcode|verifycode|verify_code|authcode/.test(hint)) codeInput = true;
        else if ((String(inp.type || '').toLowerCase() === 'tel')
                 || /手机|phone|mobile|区号/.test(hint)
                 || String(inp.getAttribute && inp.getAttribute('maxlength') || '') === '11') phoneInput = true;
      }
    } catch (e) { /* 输入框扫描失败就当没有 */ }
    let getCodeBtn = false;
    try {
      for (const b of Array.from(el.querySelectorAll('button,span,div,a'))) {
        const t = String(b.textContent || '').replace(/\s+/g, '');
        if (t === '获取验证码' || t === '获取短信验证码' || t === '重新获取' || t === '重新发送') {
          getCodeBtn = true;
          break;
        }
      }
    } catch (e) { /* 按钮扫描失败就当没有 */ }
    layers.push({
      text: text, is_dialog: isDialog, floating: floating, z: z,
      w: Math.round(v.r.width), h: Math.round(v.r.height),
      code_input: codeInput, phone_input: phoneInput, get_code_btn: getCodeBtn,
      cls: String((typeof el.className === 'string' ? el.className : '') || '').slice(0, 80),
    });
  };
  try { for (const el of Array.from(document.querySelectorAll(CONTAINER_SEL))) push(el); } catch (e) { /* ignore */ }
  return layers.slice(0, 12);
}
"""

# ★ v1.5.10（任务 22）：这是**滑块类**验证码吗？ —— 只用来决定"要不要弹强制提醒"。
#   为什么要单独判一次：captcha_feature() 返回的是"最先命中的那个特征词"，
#   而抖音的滑块弹层文案常写成「请完成安全验证」→ 会先命中「安全验证」，
#   光看特征词会把滑块当成短信验证。这里直接看**可见的滑块容器/文案**：
#     · 有可见的滑块容器（slide-verify / captcha_container 等）且它里面有滑块文案，或
#     · 页面上出现只会出现在滑块挑战里的整句提示（拖动滑块 / 完成拼图 / 按住滑块 …）
#   只在"已经确认命中验证码"之后才会调用它 → 误判面很小。
SLIDER_CAPTCHA_JS = r"""
() => {
  const vis = (el) => {
    if (!el) return false;
    let r = null;
    try { r = el.getBoundingClientRect(); } catch (e) { return false; }
    if (!r || r.width < 120 || r.height < 80) return false;
    let cs = null;
    try { cs = getComputedStyle(el); } catch (e) { return false; }
    if (!cs || cs.display === 'none' || cs.visibility === 'hidden') return false;
    if (cs.opacity !== '' && Number(cs.opacity) === 0) return false;
    return true;
  };
  const BOXES = ['#captcha_container', '.captcha_verify_container',
    '[class*="captcha_verify"]', '[class*="captcha-verify"]', '[class*="captcha_container"]',
    '[class*="slide-verify"]', '[class*="slider-verify"]', '[class*="slideVerify"]',
    'iframe[src*="captcha"]'];
  const PHRASES = ['拖动滑块', '滑动以完成验证', '拖动下方滑块', '按住滑块', '拖动滑块完成拼图',
    '完成拼图', '向右滑动填充拼图', '按住左边滑块', '请完成下方验证', '请完成安全验证'];
  const flat = (s) => String(s || '').replace(/\s+/g, '');
  let boxText = '';
  let hasBox = false;
  try {
    for (const sel of BOXES) {
      for (const el of Array.from(document.querySelectorAll(sel))) {
        if (!vis(el)) continue;
        hasBox = true;
        try { boxText += flat(el.textContent).slice(0, 800); } catch (e) { /* ignore */ }
        try { boxText += flat(el.getAttribute('aria-label') || ''); } catch (e) { /* ignore */ }
      }
    }
  } catch (e) { /* ignore */ }
  if (hasBox && PHRASES.some((p) => boxText.indexOf(p) >= 0)) return true;
  let body = '';
  try { body = flat(document.body ? document.body.innerText : ''); } catch (e) { body = ''; }
  return PHRASES.some((p) => body.indexOf(p) >= 0);
}
"""

# ------------------------------------------------------------
#  搜索用户（按抖音号 / 关键词找人）
#  用法：https://www.douyin.com/search/<关键词>?type=user
# ------------------------------------------------------------
SEARCH_URL_TEMPLATE = "https://www.douyin.com/search/{kw}?type=user"

# 搜索结果里的用户卡片（给每个候选打标记，返回昵称 / 抖音号 / 位置）
# 注意：不要求 uid 一定是 MS4wLjAB… 开头（抖音改过格式，之前就是因为太严导致"有链接但扫不到"）
SCAN_SEARCH_USERS_JS = r"""
() => {
  document.querySelectorAll('[data-dsh-mark]').forEach(el => el.removeAttribute('data-dsh-mark'));
  const out = [];
  const seen = {};
  let n = 0;
  for (const a of Array.from(document.querySelectorAll('a[href*="/user/"]'))) {
    const href = a.getAttribute('href') || '';
    const m = /\/user\/([A-Za-z0-9_\-]{6,})/.exec(href);
    if (!m) continue;
    const uid = m[1];
    if (uid === 'self') continue;
    if (seen[uid]) continue;

    // 往上找一个"卡片"容器，它的文字里通常带「抖音号：xxx」
    let card = a;
    for (let i = 0; i < 6 && card.parentElement; i++) {
      card = card.parentElement;
      const t = (card.textContent || '').replace(/\s+/g, ' ').trim();
      if (t.length > 40) break;
    }
    const cardText = (card.textContent || '').replace(/\s+/g, ' ').trim().slice(0, 240);
    const r = a.getBoundingClientRect();
    if (!a.offsetParent) continue;                       // 隐藏的不算
    if (r.width < 4 && r.height < 4) continue;           // 完全没尺寸的不算
    seen[uid] = 1;
    const mark = 'u' + (n++);
    card.setAttribute('data-dsh-mark', mark);
    out.push({
      mark: mark,
      uid: uid,
      url: 'https://www.douyin.com/user/' + uid,
      name: (a.textContent || '').replace(/\s+/g, ' ').trim().slice(0, 40),
      cardText: cardText,
      top: Math.round(r.top), left: Math.round(r.left),
      width: Math.round(r.width), height: Math.round(r.height),
    });
  }
  out.sort((x, y) => (x.top - y.top) || (x.left - y.left));
  return out;
}
"""

# 页面是不是"黑屏"/空白（搜索页偶尔会渲染不出来）
PAGE_LOOKS_BLANK_JS = r"""
() => {
  const t = (document.body ? document.body.innerText : '').replace(/\s+/g, ' ').trim();
  const imgs = document.querySelectorAll('img, canvas, video').length;
  return { textLen: t.length, media: imgs, sample: t.slice(0, 80) };
}
"""

# 读"当前个人主页的号主昵称"（注意：不是我自己，是页面主体那个人）
PROFILE_OWNER_NAME_JS = r"""
() => {
  const clean = (t) => (t || '').replace(/\s+/g, ' ').trim();
  for (const h of Array.from(document.querySelectorAll('h1'))) {
    const t = clean(h.textContent);
    if (t && t.length <= 40) return t;
  }
  const title = clean(document.title);
  const m = /^(.+?)的抖音/.exec(title) || /^(.+?)的主页/.exec(title);
  if (m) return clean(m[1]);
  const md = document.querySelector('meta[name="description"]');
  if (md) return clean((md.getAttribute('content') || '').split('。')[0]);
  return '';
}
"""

# 读"当前个人主页那个人的头像图片地址"（★ v1.5.5：目标资料补齐用）
#   ★ 注意：头像是**懒加载**的 —— src 可能是空串或占位图，
#     所以要把 src / currentSrc / data-src / data-original / data-lazy-src / srcset 都看一遍；
#     一个都取不到就返回 ''（调用方留空，绝不报错）。
PROFILE_AVATAR_URL_JS = r"""
() => {
  const ok = (s) => (typeof s === 'string' && /^https?:\/\//.test(s)) ? s.trim() : '';
  const fromSrcset = (s) => {
    if (!s) return '';
    const parts = String(s).split(',').map((x) => x.trim().split(/\s+/)[0]).filter(Boolean);
    for (let i = parts.length - 1; i >= 0; i--) { const u = ok(parts[i]); if (u) return u; }
    return '';
  };
  const pick = (img) => {
    if (!img) return '';
    let u = ok(img.getAttribute('src')) || ok(img.currentSrc);
    if (!u) {
      u = ok(img.getAttribute('data-src')) || ok(img.getAttribute('data-original'))
          || ok(img.getAttribute('data-lazy-src')) || ok(img.getAttribute('data-echo'));
    }
    if (!u) u = fromSrcset(img.getAttribute('srcset') || img.getAttribute('data-srcset'));
    if (!u || /^data:/.test(u)) return '';
    if (/default|placeholder|blank\.png|loading/i.test(u)) return '';
    return u;
  };
  const SELS = ['[data-e2e="user-detail-avatar"] img', '[data-e2e="user-info-avatar"] img',
                '[data-e2e="user-info"] img', '[class*="user-info"] img',
                '[class*="avatar"] img', '[class*="Avatar"] img', 'header img'];
  for (const sel of SELS) {
    for (const el of Array.from(document.querySelectorAll(sel))) {
      const img = ((el.tagName || '').toLowerCase() === 'img') ? el : el.querySelector('img');
      const u = pick(img);
      if (u) return u;
    }
  }
  // 兜底：整页找"看起来是头像"的图片
  for (const img of Array.from(document.querySelectorAll('img'))) {
    const u = pick(img);
    if (u && /avatar|aweme-avatar/i.test(u)) return u;
  }
  return '';
}
"""

# ============================================================
#  ★ v1.0.1（任务 23）：个人主页「作者资料」一次性读取（昵称 + 头像 + 登录用户基准）
# ============================================================
#  用户报的 bug：
#    「对于仅录入的抖音号的作品进行操作时，要顺便录入它们的昵称和头像，
#      可是现在昵称没有录入，并且录入的头像是操作账号的头像。」
#
#  为什么旧的两段 JS 会错：
#    · 昵称（PROFILE_OWNER_NAME_JS）只找 h1 → 主页渲染晚/结构变了就什么都读不到，
#      而且 document.title 在 SPA 还没 hydrate 时是「抖音-记录美好生活」这种通用标题；
#    · 头像（PROFILE_AVATAR_URL_JS）的选择器里有 'header img'、'[class*="avatar"] img'，
#      这些**优先命中顶部导航栏里"登录用户自己的头像"**（2026-10-15 实测：
#      目标库 tgt-20261013-113449 存下的头像 URL 和账号「示例账号」的头像**是同一个文件**）。
#
#  这段 JS 的做法（一次 evaluate 拿全，Python 侧只做写入决策）：
#    ① 先定位**作者信息容器**：含「粉丝」+（「获赞」或「抖音号」）文本、里面有 img 的
#       **最小**区块（优先 data-e2e="user-detail"/"user-info" 这类容器）；
#    ② 昵称三个来源按优先级取第一个合格的：头部大号文字 → document.title → meta 描述/og:title；
#    ③ 头像只在**作者信息容器内**取第一个合格的 img（src / currentSrc / data-src / srcset 取最大图），
#       并**显式排除** header/nav/aside/侧栏里的图、/user/self 链接里的图、页面右上角的图，
#       以及"操作账号自己的头像"（页面读到的 + Python 从账号库带进来的，按文件指纹比对）；
#    ④ 返回 self_names / self_avatars（登录用户的昵称与头像），Python 侧再做一次兜底比对。
#
#  返回对象（永远不抛异常给调用方，读不到就留空 + 写清 reason）：
#    {name, name_source, name_reason, avatar, avatar_source, avatar_reason,
#     self_names, self_avatars, container, blocked}
#    name_source / avatar_source ∈ {'头部','标题','描述','作者信息块'}
PROFILE_IDENTITY_JS = r"""
(args) => {
  const A = args || {};
  const out = {
    url: location.href,
    name: '', name_source: '', name_reason: '',
    avatar: '', avatar_source: '', avatar_reason: '',
    self_names: [], self_avatars: [], container: '', blocked: [],
  };
  const clean = (t) => String(t == null ? '' : t)
    .replace(/[\u200b\u200c\u200d\ufeff]/g, '')
    .replace(/\s+/g, ' ')
    .trim();
  const norm = (t) => clean(t).replace(/\s+/g, '').replace(/^@+/, '').toLowerCase();
  const okUrl = (s) => (typeof s === 'string' && /^https?:\/\//i.test(s.trim())) ? s.trim() : '';
  // 占位图 / 表情图 / 图标一律不算头像（实测有目标被写成 p-pc-weboff.byteimg.com/twemoji/1f234.png）
  const BAD_IMG = /(default|placeholder|blank\.png|loading|twemoji|emoji|sprite|\/icon|icon_|logo|qrcode)/i;
  // 导航类容器关键字：这些地方的头像都是**登录用户自己**的
  const NAV_KEY = /(douyin-header|douyin-navigation|navbar|nav-bar|top-?bar|(^|[-_])(header|nav|sidebar|side-bar|aside)($|[-_]))/i;

  const navLike = (el) => {
    let n = el;
    for (let i = 0; n && n.nodeType === 1 && i < 10; i++) {
      const tag = String(n.tagName || '').toLowerCase();
      if (tag === 'header' || tag === 'nav' || tag === 'aside') return true;
      const s = String(n.id || '') + ' ' + String(n.className || '');
      if (NAV_KEY.test(s)) return true;
      n = n.parentElement;
    }
    return false;
  };

  const fromSrcset = (s) => {
    if (!s) return '';
    let best = '', bestW = -1;
    for (const part of String(s).split(',')) {
      const bits = part.trim().split(/\s+/);
      const u = okUrl(bits[0]);
      if (!u) continue;
      const m = /^(\d+)w$/.exec(bits[1] || '');
      const w = m ? parseInt(m[1], 10) : 0;
      if (w >= bestW) { bestW = w; best = u; }
    }
    return best;
  };

  const pickImg = (img) => {
    if (!img || String(img.tagName || '').toLowerCase() !== 'img') return '';
    let u = okUrl(img.getAttribute('src')) || okUrl(img.currentSrc);
    if (!u) {
      u = okUrl(img.getAttribute('data-src')) || okUrl(img.getAttribute('data-original'))
          || okUrl(img.getAttribute('data-lazy-src')) || okUrl(img.getAttribute('data-echo'));
    }
    if (!u) u = fromSrcset(img.getAttribute('srcset') || img.getAttribute('data-srcset'));
    if (!u || /^data:/i.test(u)) return '';
    if (BAD_IMG.test(u)) return '';
    return u;
  };

  // 头像"身份指纹"：同一个抖音头像会有多种尺寸/签名 URL，取 aweme-avatar/ 后面的文件名主干比对
  const avKey = (u) => {
    let t = String(u || '').split('?')[0].split('#')[0];
    const i = t.indexOf('aweme-avatar/');
    if (i >= 0) t = t.slice(i + 13);
    else { const p = t.split('/'); t = p[p.length - 1] || t; }
    t = t.split('~')[0].split('.')[0];
    return t.toLowerCase();
  };

  const visible = (el) => {
    try {
      const r = el.getBoundingClientRect();
      if (r.width <= 1 && r.height <= 1) return false;
      const st = getComputedStyle(el);
      if (!st || st.display === 'none' || st.visibility === 'hidden' || st.opacity === '0') return false;
      return true;
    } catch (e) { return false; }
  };

  // ---------- ① 登录用户自己的昵称 / 头像（只用来"排除"，绝不写进目标库）----------
  const selfImgs = [], selfNames = [];
  const addSelfImg = (img) => { const u = pickImg(img); if (u) selfImgs.push(u); };
  const addSelfName = (el) => {
    const t = clean(el && el.textContent);
    if (t && t.length <= 30) selfNames.push(t);
  };
  try {
    for (const img of Array.from(document.querySelectorAll('header img, nav img, aside img'))) addSelfImg(img);
    for (const sel of ['[id*="douyin-header"] img', '[id*="douyin-navigation"] img',
                       '[class*="navbar" i] img', '[class*="sidebar" i] img',
                       '[class*="side-bar" i] img', '[class*="topbar" i] img', '[class*="top-bar" i] img']) {
      for (const img of Array.from(document.querySelectorAll(sel))) addSelfImg(img);
    }
    for (const a of Array.from(document.querySelectorAll('a[href*="/user/self"]'))) {
      for (const img of Array.from(a.querySelectorAll('img'))) addSelfImg(img);
    }
    // 页面右上角（顶栏）的头像也按"登录用户"处理
    const vw = window.innerWidth || 1440;
    for (const img of Array.from(document.querySelectorAll('img'))) {
      const u = pickImg(img);
      if (!u) continue;
      let r = null;
      try { r = img.getBoundingClientRect(); } catch (e) { r = null; }
      if (!r) continue;
      if (r.top >= 0 && r.top <= 140 && r.left >= vw * 0.72 && r.width >= 20) selfImgs.push(u);
    }
    for (const sel of ['header [class*="name" i]', '[id*="douyin-header"] [class*="name" i]',
                       '[class*="navbar" i] [class*="name" i]', '[class*="sidebar" i] [class*="name" i]']) {
      for (const el of Array.from(document.querySelectorAll(sel))) addSelfName(el);
    }
  } catch (e) { /* 排除用的信息读不到就算了 */ }
  for (const n of (A.self_names || [])) { const t = clean(n); if (t) selfNames.push(t); }
  for (const n of (A.self_avatars || [])) { const u = okUrl(n); if (u) selfImgs.push(u); }
  out.self_names = selfNames.slice(0, 20);
  out.self_avatars = selfImgs.slice(0, 20);
  const selfNameSet = {};
  for (const n of out.self_names) { const k = norm(n); if (k) selfNameSet[k] = 1; }
  const selfAvSet = {};
  for (const u of out.self_avatars) { const k = avKey(u); if (k) selfAvSet[k] = 1; }

  // ---------- ② 作者信息容器 ----------
  const INFO_TXT = (t) => (t.indexOf('粉丝') >= 0 && (t.indexOf('获赞') >= 0 || t.indexOf('抖音号') >= 0));
  const findContainer = () => {
    for (const sel of ['[data-e2e="user-detail"]', '[data-e2e="user-info"]',
                       '[class*="user-info"]', '[class*="userInfo"]',
                       '[class*="user-detail"]', '[class*="userDetail"]']) {
      for (const el of Array.from(document.querySelectorAll(sel))) {
        if (navLike(el)) continue;
        const t = clean(el.textContent);
        if (!INFO_TXT(t) || t.length > 800) continue;
        if (!el.querySelector('img')) continue;
        return { el: el, how: sel };
      }
    }
    let best = null, bestLen = Infinity;
    for (const el of Array.from(document.querySelectorAll('div,section,main,article'))) {
      if (navLike(el)) continue;
      const t = clean(el.textContent);
      if (t.length > 600 || !INFO_TXT(t)) continue;
      if (!el.querySelector('img')) continue;
      if (t.length < bestLen) { bestLen = t.length; best = el; }
    }
    return best ? { el: best, how: '文本区块(粉丝/获赞)' } : { el: null, how: '' };
  };

  // ---------- ③ 昵称 ----------
  // ★ v1.0.35：用户实测"昵称有时显示成「认证徽章」这类字样" → 这些是**徽章/标签**，
  //   不是昵称。两层防护：① badName 扩充关键词；② 只要祖先带 badge/tag/verify/icon 类名一律跳过。
  const BADGE_CTX = /(badge|medal|verify|verified|certif|honor|tag[-_]|(^|[-_])tag($|[-_])|icon|label|chip|ribbon)/i;
  const isBadgeCtx = (el) => {
    let n = el;
    for (let i = 0; n && n.nodeType === 1 && i < 6; i++) {
      const s = String(n.id || '') + ' ' + String(n.className || '');
      if (BADGE_CTX.test(s)) return true;
      n = n.parentElement;
    }
    return false;
  };
  const badName = (t) => {
    if (!t) return '空';
    if (t.length > 30) return '太长';
    if (t.length < 2 && !/[\u4e00-\u9fa5]/.test(t)) return '太短';
    if (!/[\u4e00-\u9fa5A-Za-z0-9]/.test(t)) return '没有文字';
    if (/^抖音(短视频)?$/.test(t)) return '是页面通用标题';
    if (/记录美好生活/.test(t)) return '是页面通用标语';
    if (/^抖音(短视频|直播|小助手|-|—|·|\s)/.test(t)) return '像抖音官方标题';
    if (/^(粉丝|获赞|关注|作品|喜欢|收藏|搜索|登录|注册|下载|首页)$/.test(t)) return '是页面栏目名';
    if (/粉丝\s*[\d.]+[万亿]?|获赞\s*[\d.]+[万亿]?|关注\s*[\d.]+[万亿]?/.test(t)) return '是粉丝/获赞数字';
    if (/抖音号|抖音认证|IP属地|编辑资料|私密账号|企业认证|作品\s*\d/.test(t)) return '含页面关键词';
    // ★ v1.0.35：徽章/认证类小标签（用户实测被写成"认证徽章"）
    if (/^(认证徽章|认证|已认证|官方认证|企业认证|个人认证|机构认证|蓝V|黄V|V认证)$/.test(t)) return '是认证徽章';
    if (/^(认证徽章|徽章|勋章|认证)([\s·|｜]|$)/.test(t)) return '是认证徽章';
    if (/^\d+\s*(粉丝|获赞|关注)/.test(t)) return '是粉丝/获赞数字';
    if (/^(已|未)?关注$|^私信$|^分享$|^更多$|^举报$/.test(t)) return '是按钮文字';
    if (/^https?:/i.test(t)) return '是网址';
    if (selfNameSet[norm(t)]) return '和操作账号自己的昵称一样';
    return '';
  };
  const tidyName = (raw) => {
    let t = clean(raw);
    if (!t) return '';
    t = t.replace(/^@+/, '').trim();
    t = t.replace(/的抖音号$/, '').replace(/的抖音$/, '').replace(/的主页$/, '').trim();
    t = t.replace(/\s*[-|｜]\s*抖音.*$/, '').trim();
    t = t.replace(/^@+/, '').trim();
    return t;
  };

  const box = findContainer();
  out.container = box.how || '';
  out.blocked = [];
  if (box.el) {
    const cands = [];
    let order = 0;
    for (const el of Array.from(box.el.querySelectorAll('h1,h2,span,div,p,a'))) {
      let own = '';
      for (const n of Array.from(el.childNodes)) if (n.nodeType === 3) own += n.nodeValue;
      own = clean(own);
      if (!own || own.length > 30) continue;
      if (!visible(el)) continue;
      // ★ v1.0.35：徽章/标签/图标容器里的文字**一律不当昵称**（"认证徽章"就是这么来的）
      if (isBadgeCtx(el)) { if (out.blocked.length < 6) out.blocked.push(own.slice(0, 20) + '→在徽章容器里'); continue; }
      let fs = 0;
      try { fs = parseFloat(getComputedStyle(el).fontSize) || 0; } catch (e) { fs = 0; }
      if (fs < 12) continue;
      const bad = badName(tidyName(own));
      if (bad) { if (out.blocked.length < 6) out.blocked.push(own.slice(0, 20) + '→' + bad); continue; }
      const tag = String(el.tagName || '').toLowerCase();
      cands.push({ text: tidyName(own), fs: fs, order: order++, h1: tag === 'h1' || tag === 'h2' });
    }
    // ★ v1.0.35：排序改为「h1/h2 优先 → 字号大优先 → 出现早优先」，昵称一般是头部大标题
    cands.sort((x, y) => (Number(y.h1) - Number(x.h1)) || (y.fs - x.fs) || (x.order - y.order));
    if (cands.length) {
      out.name = cands[0].text;
      out.name_source = '头部';
    } else {
      out.name_reason = out.blocked.length ? ('头部文字不合格（' + out.blocked.join('；') + '）') : '头部没读到文字';
    }
  } else {
    out.name_reason = '没找到作者信息块';
  }

  const tryName = (raw, source) => {
    if (out.name) return true;
    const t = tidyName(raw);
    if (!t) return false;
    const bad = badName(t);
    if (bad) { out.name_reason = (out.name_reason ? out.name_reason + '；' : '') + source + '不合格（' + bad + '）'; return false; }
    out.name = t;
    out.name_source = source;
    return true;
  };
  if (!out.name) {
    const title = clean(document.title);
    // 「小美的抖音 - 抖音」→ 小美；「小美的主页」→ 小美
    let t = '';
    let m = /^(.+?)的抖音/.exec(title) || /^(.+?)的主页/.exec(title);
    if (m) t = m[1];
    else t = title.replace(/\s*[-|｜]\s*抖音.*$/, '');
    if (!tryName(t, '标题')) out.name_reason = out.name_reason || '页面标题里没读到昵称';
  }
  if (!out.name) {
    const md = document.querySelector('meta[name="description"]');
    const og = document.querySelector('meta[property="og:title"]');
    const desc = clean(md && md.getAttribute('content'));
    let t = '';
    const m1 = /^(.+?)的抖音/.exec(desc);
    const m2 = /昵称[:：]\s*([^，,。;；\s]+)/.exec(desc);
    if (m1) t = m1[1];
    else if (m2) t = m2[1];
    if (!tryName(t, '描述')) {
      tryName(og && og.getAttribute('content'), '描述');
    }
    if (!out.name) out.name_reason = out.name_reason || '页面描述里没读到昵称';
  }
  if (!out.name) out.name_reason = out.name_reason || '头部/标题/描述都没读到昵称';

  // ---------- ④ 头像（只在作者信息容器内取；排除登录用户的头像）----------
  if (!box.el) {
    out.avatar_reason = '没找到作者信息块（页面里只有登录用户头像）';
  } else {
    let sawSelf = false, sawBad = false, sawAny = false, why = '';
    for (const img of Array.from(box.el.querySelectorAll('img'))) {
      sawAny = true;
      const u = pickImg(img);
      if (!u) { sawBad = true; continue; }
      const k = avKey(u);
      if (selfAvSet[k]) { sawSelf = true; continue; }
      if (navLike(img)) { sawSelf = true; continue; }
      let w = 0, nw = 0;
      try { w = img.getBoundingClientRect().width || img.width || 0; } catch (e) { w = 0; }
      try { nw = img.naturalWidth || 0; } catch (e) { nw = 0; }
      const big = Math.max(w, nw);
      if (big > 0 && big < 40) { sawBad = true; continue; }   // 太小的图标/表情图不算头像
      out.avatar = u;
      out.avatar_source = '作者信息块';
      break;
    }
    if (!out.avatar) {
      if (sawSelf) why = '作者信息块里的图都是登录用户头像';
      else if (!sawAny) why = selfImgs.length ? '页面里只有登录用户头像' : '作者信息块里没有图片';
      else if (sawBad) why = '作者信息块里只有占位图/小图标';
      else why = '作者信息块里没取到图片地址';
      out.avatar_reason = why;
    }
  }
  return out;
}
"""

# 读"当前登录账号的头像图片地址"（控制台账号库里显示头像用）
MY_AVATAR_URL_JS = r"""
() => {
  const urls = [];
  const push = (s) => { if (s && /^https?:\/\//.test(s)) urls.push(s); };
  // 个人主页顶部的大头像
  for (const sel of ['[data-e2e="user-info"] img', '[class*="user-info"] img', '[class*="avatar"] img',
                     'header img[class*="avatar"]']) {
    const el = document.querySelector(sel);
    if (el) push(el.getAttribute('src') || el.currentSrc || '');
  }
  // 含头像图片的 /user/self 链接（导航里的）
  for (const a of Array.from(document.querySelectorAll('a[href*="/user/self"]'))) {
    const img = a.querySelector('img');
    if (img) push(img.getAttribute('src') || img.currentSrc || '');
  }
  // 个人资料面板里的头像
  for (const img of Array.from(document.querySelectorAll('img[src*="aweme-avatar"], img[src*="avatar"]'))) {
    push(img.getAttribute('src') || '');
  }
  return urls[0] || '';
}
"""

# ------------------------------------------------------------
#  视频播放进度（完播检测用）
# ------------------------------------------------------------
READ_PLAYBACK_JS = r"""
() => {
  const v = document.querySelector('video');
  if (!v) return null;
  const dur = Number(v.duration);
  return {
    hasVideo: true,
    duration: isFinite(dur) ? dur : 0,
    currentTime: Number(v.currentTime) || 0,
    paused: !!v.paused,
    ended: !!v.ended,
    muted: !!v.muted,
    rate: Number(v.playbackRate) || 1,
    readyState: Number(v.readyState) || 0,
  };
}
"""

# 让视频继续播（必要时静音，否则浏览器会拦下自动播放）
PLAY_VIDEO_JS = r"""
(args) => {
  const v = document.querySelector('video');
  if (!v) return { ok: false, why: '页面上没有 video 元素' };
  try {
    if (args && args.mute) v.muted = true;
    const p = v.play();
    if (p && p.catch) p.catch(() => {});
    return { ok: true, muted: !!v.muted };
  } catch (e) {
    return { ok: false, why: String(e) };
  }
}
"""

# ------------------------------------------------------------
#  ★ v1.5.3：默认静音播放 + 每次观看时切「标清」
# ------------------------------------------------------------

# 把页面上所有 video 设为静音（muted=true; volume=0）。
# 用户要求：目标作品与推荐页视频打开后**自动静音**，播放中每次滑动/每次动作前再确保一次。
MUTE_VIDEO_JS = r"""
() => {
  try {
    const vs = document.querySelectorAll('video');
    let muted = 0;
    for (const v of vs) {
      try {
        v.muted = true;
        v.volume = 0;
        if (v.setAttribute) v.setAttribute('muted', 'muted');
        muted += 1;
      } catch (e) {}
    }
    return { count: vs.length, muted: muted };
  } catch (e) {
    return { count: 0, muted: 0, error: String(e) };
  }
}
"""

# 清晰度菜单扫描 / 点击（★ v1.5.3）。
#   op = 'scan'         → 数一数页面上有几个「清晰度/画质」入口、几个「标清」选项
#   op = 'click_opener' → 点开清晰度菜单
#   op = 'click_sd'     → 点「标清」
# 只认**可见**且文字较短的节点，并且优先点**面积最小**的那个（最内层、最可能是真正可点的
# 按钮/菜单项；HTMLElement.click() 会冒泡，所以点内层 span 也能触发外层 li 的处理函数）。
#
# ★ v1.0：新的清晰度逻辑（优先 540P 标清 → 其次 720P 高清）走下面的 QUALITY_MENU_JS；
#   这段 v1.5.3 的老脚本保留（老单测 tools/_t54_v153_quality_js.py 还在跑它，删不得）。
QUALITY_SD_JS = r"""
(op) => {
  const action = String(op || 'scan');
  const norm = (s) => String(s == null ? '' : s).replace(/\s+/g, '').toUpperCase();
  const MENU_WORDS = ['清晰度', '画质', '分辨率'];
  const SD_WORDS = ['标清', '流畅', '480P', '360P'];
  const visible = (el) => {
    try {
      const r = el.getBoundingClientRect ? el.getBoundingClientRect() : null;
      if (!r || r.width < 2 || r.height < 2) return false;
      const st = (typeof getComputedStyle === 'function') ? getComputedStyle(el) : null;
      if (st) {
        if (st.visibility === 'hidden' || st.display === 'none') return false;
        if (Number(st.opacity) === 0) return false;
      }
      return true;
    } catch (e) { return true; }
  };
  const areaOf = (el) => {
    try {
      const r = el.getBoundingClientRect();
      return Math.max(0, r.width) * Math.max(0, r.height);
    } catch (e) { return 1e9; }
  };
  const doClick = (el) => {
    try { el.click(); return true; }
    catch (e) {
      try {
        el.dispatchEvent(new MouseEvent('click', { bubbles: true }));
        return true;
      } catch (e2) { return false; }
    }
  };
  const textOf = (el) => {
    try { return norm(el.textContent || el.getAttribute('aria-label') || el.title || ''); }
    catch (e) { return ''; }
  };
  let nodes = [];
  try { nodes = Array.from(document.querySelectorAll('div,span,button,li,a,p')); } catch (e) { nodes = []; }
  const sds = [];
  const openers = [];
  for (const el of nodes) {
    const t = textOf(el);
    if (!t || t.length > 12) continue;          // "清晰度" 这种短标签；长句（正文）直接跳过
    if (!visible(el)) continue;
    if (SD_WORDS.indexOf(t) >= 0) sds.push(el);
    else if (MENU_WORDS.some((m) => t.indexOf(m) >= 0)) openers.push(el);
  }
  sds.sort((a, b) => areaOf(a) - areaOf(b));
  openers.sort((a, b) => areaOf(a) - areaOf(b));
  if (action === 'click_sd') {
    if (!sds.length) return { ok: false, why: 'no_sd' };
    return { ok: doClick(sds[0]), why: 'clicked' };
  }
  if (action === 'click_opener') {
    if (!openers.length) return { ok: false, why: 'no_opener' };
    return { ok: doClick(openers[0]), why: 'clicked' };
  }
  return { ok: true, sd: sds.length, opener: openers.length };
}
"""

# 读"评论输入框里现在有什么字"（发送前必须确认真进去了，
# 否则点了发送键也是白发 —— 这就是"搜索进去的作品评论发不出去"的直接原因）
READ_COMMENT_INPUT_TEXT_JS = r"""
() => {
  const pick = (el) => {
    if (!el) return null;
    const r = el.getBoundingClientRect();
    if (r.width < 40 || r.height < 10) return null;   // 要有实际尺寸
    return { tag: el.tagName.toLowerCase(), text: (el.innerText || el.value || '').trim(),
             x: Math.round(r.x), y: Math.round(r.y) };
  };
  // 优先：正在编辑的那个（activeElement 在 contenteditable/textarea 里）
  const ae = document.activeElement;
  if (ae) {
    const box = ae.closest('[contenteditable="true"], textarea, .commentInput-right-ct, [class*="comment-input"]');
    const info = pick(ae.matches('[contenteditable="true"], textarea') ? ae : box);
    if (info) return { ...info, focused: true };
  }
  // 其次：评论区里的 contenteditable / textarea
  for (const sel of ['[class*="comment-input"] [contenteditable="true"]',
                     '.comment-input-inner-container [contenteditable="true"]',
                     '[class*="comment"] [contenteditable="true"]',
                     '[class*="comment"] textarea']) {
    const info = pick(document.querySelector(sel));
    if (info) return { ...info, focused: false };
  }
  return null;
}
"""
# 点完发送键之后立刻自检：这个坐标上到底是谁、评论输入框清空了没有
# ★ 用来一眼看出"点在容器空白处"还是"点在真按钮上"（v1.4.5 排查发送键用）
PROBE_CLICK_POINT_JS = r"""
(args) => {
  const x = Math.round(args && args.x || 0), y = Math.round(args && args.y || 0);
  const describe = (el) => {
    if (!el) return '(空)';
    const cls = String(el.className || '').toString().slice(0, 40);
    return '<' + el.tagName.toLowerCase() + (cls ? ' class=' + cls : '') + '>';
  };
  let at = null;
  try { at = document.elementFromPoint(x, y); } catch (e) { at = null; }
  let inputText = '';
  let inputEmpty = null;
  try {
    const ae = document.activeElement;
    const box = (ae && ae.closest && ae.closest('[contenteditable="true"], textarea, [class*="comment-input"]'))
      || document.querySelector('[class*="comment-input"] [contenteditable="true"], .comment-input-inner-container [contenteditable="true"], textarea[placeholder*="评论"]');
    if (box) { inputText = (box.innerText || box.value || '').trim(); inputEmpty = inputText.length === 0; }
  } catch (e) { /* ignore */ }
  return { x: x, y: y, at: describe(at), atCls: at ? String(at.className || '').slice(0, 60) : '',
           atTag: at ? at.tagName.toLowerCase() : '', inputText: inputText, inputEmpty: inputEmpty };
}
"""

# 读"别人主页"的信息（加目标账号用：头像 + 抖音号）
PROFILE_INFO_JS = r"""
() => {
  const out = { avatar: '', douyin_id: '' };
  const good = (s) => !!s && /^https?:\/\//.test(s);
  const inChrome = (el) => !!el.closest(
    'nav, header, aside, [id*="navigation"], [class*="sidebar"], [class*="nav-"], [class*="Nav"]'
  );
  const push = (arr, img) => {
    const src = img && (img.getAttribute('src') || img.currentSrc || '');
    if (!good(src) || inChrome(img)) return;
    if (arr.indexOf(src) === -1) arr.push(src);
  };
  const cands = [];

  // ① 最可靠：昵称(h1)附近的头像（个人主页头部）
  const h1 = document.querySelector('h1');
  if (h1) {
    let box = h1.parentElement;
    for (let i = 0; i < 5 && box; i++) {
      for (const img of Array.from(box.querySelectorAll('img'))) {
        if (img.getBoundingClientRect().width >= 40) push(cands, img);
      }
      if (cands.length) break;
      box = box.parentElement;
    }
  }
  // ② data-e2e 标记的头像
  if (!cands.length) {
    for (const img of Array.from(document.querySelectorAll('[data-e2e="user-info"] img, [data-e2e="user-avatar"] img'))) {
      push(cands, img);
    }
  }
  // ③ 个人主页里的大头像（尺寸够大，且不在导航里）
  if (!cands.length) {
    for (const img of Array.from(document.querySelectorAll('img[src*="aweme-avatar"], img[src*="avatar"]'))) {
      const r = img.getBoundingClientRect();
      if (r.width >= 60 && r.height >= 60) push(cands, img);
    }
  }
  out.avatar = cands[0] || '';

  for (const el of Array.from(document.querySelectorAll('span, div, p'))) {
    const t = (el.textContent || '').replace(/\s+/g, ' ').trim();
    if (t.length > 40) continue;
    if (!/抖音号[:：]/.test(t)) continue;
    // 只取抖音号本身（后面常常粘着"IP属地：浙江"之类，别一起存进去）
    const m = /抖音号[:：]\s*([A-Za-z0-9_\-\.]{4,})/.exec(t);
    if (m) out.douyin_id = m[1].replace(/(IP属地|属地|IP).*$/i, '');
    break;
  }
  return out;
}
"""

# 统计评论作者（判断自己是否已经评论过）—— 同时给出用户主页链接，便于按 uid 比对
COMMENT_AUTHORS_JS = r"""
() => {
  const out = [];
  const items = document.querySelectorAll('[data-e2e="comment-item"], div[class*="comment-item"], div[class*="CommentItem"]');
  for (const it of Array.from(items).slice(0, 40)) {
    const a = it.querySelector('a[href*="/user/"]');
    const name = ((a && a.textContent) || '').replace(/\s+/g, ' ').trim();
    const text = (it.textContent || '').replace(/\s+/g, ' ').trim().slice(0, 160);
    if (name || text) out.push({ author: name.slice(0, 40), href: a ? a.href : '', text: text });
  }
  return out;
}
"""

# 读自己账号的 sec_uid（评论作者比对用）
MY_SEC_UID_JS = r"""
() => {
  const m = /\/user\/(MS4wLjAB[A-Za-z0-9_\-]+)/.exec(location.pathname + location.href);
  return m ? m[1] : '';
}
"""

# 从页面上的「我的」链接里读自己的昵称
# 注意：左侧导航本身也有一个「我的」链接（文字就是"我的"），必须排除掉；
#      个人资料悬浮面板里的链接带 personal_panel，那才是昵称。
# 综合判断"当前页面上哪个是本人昵称"，按可靠度依次尝试。
# 实测（2026-01）：
#   个人主页(/user/self) 的 document.title 是「<昵称>的抖音 - 抖音」，h1 就是昵称；
#   个人资料面板里的昵称链接 href 带 personal_panel 且**不带 showTab=**
#   （带 showTab= 的是「我的喜欢0 / 我的收藏0 / 观看历史…」这些菜单项，绝不能当昵称）
MY_NICKNAME_JS = r"""
() => {
  const clean = (t) => (t || '').replace(/\s+/g, ' ').trim();
  const BAD_PREFIX = /^(我的(喜欢|收藏|作品|预约|关注|粉丝|钱包|直播|订单|客服|设置|主页)|观看历史|稍后再看|编辑资料|个人中心|个人主页|我$)/;
  const bad = (t) => !t || t.length > 24 || BAD_PREFIX.test(t) || t === '我的';
  const debug = [];

  // 1) 个人资料面板里的昵称链接（personal_panel，且不带 showTab=）
  for (const a of Array.from(document.querySelectorAll('a[href*="/user/self"]'))) {
    const href = a.getAttribute('href') || '';
    if (href.indexOf('personal_panel') === -1) continue;
    if (href.indexOf('showTab=') !== -1) continue;
    const t = clean(a.textContent);
    if (!bad(t)) { debug.push('panel-link:' + t); return { name: t, how: 'personal_panel', debug }; }
  }

  // 2) 个人主页的 h1
  for (const h of Array.from(document.querySelectorAll('h1'))) {
    const t = clean(h.textContent);
    if (!bad(t)) { debug.push('h1:' + t); return { name: t, how: 'h1', debug }; }
  }

  // 3) 页面标题：<昵称>的抖音 - 抖音 / <昵称>的主页 - 抖音
  const title = clean(document.title);
  let m = /^(.+?)的抖音/.exec(title) || /^(.+?)的主页/.exec(title);
  if (m && !bad(clean(m[1]))) { debug.push('title:' + title); return { name: clean(m[1]), how: 'title', debug }; }

  // 4) meta description 的第一段（形如「<昵称>。<昵称>的抖音主页…」）
  const md = document.querySelector('meta[name="description"]');
  if (md) {
    const first = clean((md.getAttribute('content') || '').split('。')[0]);
    if (!bad(first)) { debug.push('meta:' + first); return { name: first, how: 'meta', debug }; }
  }

  // 5) 兜底：非导航/非菜单里的 /user/self 链接文字
  for (const a of Array.from(document.querySelectorAll('a[href*="/user/self"]'))) {
    if (a.closest('nav, [id*="navigation"], aside, [class*="sidebar"], [class*="nav"]')) continue;
    if (a.closest('[class*="dropdown"], [role="menu"], [class*="menu"], [class*="popover"]')) continue;
    if (a.querySelector('img')) continue;
    const t = clean(a.textContent);
    if (!bad(t)) { debug.push('link:' + t); return { name: t, how: 'link', debug }; }
  }

  return { name: '', how: '', debug: debug, title: document.title, path: location.pathname };
}
"""

# （保留旧名字，供老代码/工具调用）
MY_NICKNAME_FROM_LINKS_JS = MY_NICKNAME_JS


# ============================================================
#  Python 侧辅助
# ============================================================
def first_visible(page, css_list: list[str], timeout: int = 1500):
    """按顺序找第一个可见元素，返回 (locator, selector)；都没有则 (None, None)。"""
    for sel in css_list:
        try:
            loc = page.locator(sel).first
            loc.wait_for(state="visible", timeout=timeout)
            return loc, sel
        except Exception:  # noqa: BLE001 - 继续试下一个
            continue
    return None, None


def classify_e2e_state(kind: str, raw: str) -> str:
    """把 data-e2e-state 的值翻译成 active / inactive / unknown。

    实测：未点赞是 `video-player-no-digged`，未收藏是 `video-player-no-collect`
          —— 只要带 "-no-" 就是"还没做过"。
    """
    s = (raw or "").strip().lower()
    if not s:
        return "unknown"
    if E2E_STATE_INACTIVE_MARK in s or s.startswith("no-"):
        return "inactive"
    keys = {
        "like": ("digg", "liked", "like"),
        "collect": ("collect", "favor"),
        "share": ("share",),
        "comment": ("comment",),
    }.get(kind, ())
    if any(k in s for k in keys):
        return "active"
    return "unknown"


@dataclass
class ResolvedAction:
    """定位到的动作按钮。"""

    kind: str
    mark: str
    selector: str
    state: str = "unknown"  # active | inactive | unknown | missing
    label: str = ""
    how: str = ""  # css | e2e-keyword
    signals: list[str] = field(default_factory=list)
    candidates: list[dict[str, Any]] = field(default_factory=list)

    def __str__(self) -> str:
        return f"{self.kind}({self.how} state={self.state})"

    def why(self) -> str:
        """★ v1.0.10：把**原始判据**压成一行（用户要求日志里能看到"到底凭什么判的"）。

        例：`data-e2e-state=video-player-no-digged → inactive`（点赞未激活）
            `隐藏元素状态=video-player-digged → active`
            `判定=灰白图标 → inactive`
        判据为空时退回 `定位方式`，保证日志里永远有东西可看。
        """
        sig = "；".join(str(s) for s in (self.signals or []) if str(s).strip())
        if not sig:
            sig = self.how or "（无判据）"
        return f"{sig} → {self.state}"

    def raw_e2e_state(self) -> str:
        """从原始判据里把 `data-e2e-state=xxx` 的值抠出来（日志/单测断言用）。"""
        for s in (self.signals or ()):
            text = str(s or "")
            if "data-e2e-state=" in text:
                tail = text.split("data-e2e-state=", 1)[1]
                for stop in ("（", " ", "｜", "；"):
                    if stop in tail:
                        tail = tail.split(stop, 1)[0]
                return tail.strip()
        return ""


class ActionResolver:
    """定位「点赞 / 收藏 / 评论 / 分享」按钮并读出当前状态。

    ★ v1.0.2：`right_rail=True`（= 本次任务勾了「推荐功能」）时，**第一优先**用
      "作品页右侧竖排图标"（真实属性 `video-player-digg` / `feed-comment-icon` /
      `video-player-collect` 优先，其次"头像之后的第 1/2/3 个图标 + 数字文案"）。
      **不勾选推荐功能时 right_rail=False，定位顺序与 v1.0.1 逐字一致**（用户要求：
      不勾选时"整套流程一个字都不改"）。
    """

    def __init__(self, page, logger, right_rail: bool = False):
        self.page = page
        self.log = logger
        self.right_rail = bool(right_rail)
        self._log = logger.debug if logger else (lambda *a, **k: None)

    # ---------- 内部 ----------
    def read_state(self, selector: str) -> dict[str, Any]:
        try:
            return eval_js(self.page, READ_STATE_JS, selector, logger=self.log) or {"state": "unknown", "signals": []}
        except Exception as exc:  # noqa: BLE001
            return {"state": "unknown", "signals": [f"读取状态失败: {exc}"]}

    def scan(self, kind: str) -> list[dict[str, Any]]:
        """按 data-e2e 关键词模糊扫描（兜底用）。"""
        keywords = ACTION_E2E_KEYWORDS.get(kind, [])
        try:
            return eval_js(self.page, SCAN_ACTIONS_JS, keywords, logger=self.log) or []
        except Exception as exc:  # noqa: BLE001
            self._log("扫描 %s 候选失败: %s", kind, exc)
            return []

    def _build(self, kind: str, selector: str, how: str, label: str = "") -> ResolvedAction:
        st = self.read_state(selector)
        state = st.get("state", "unknown")
        signals: list[str] = list(st.get("signals") or [])
        e2e_state = str(st.get("e2eState") or "").strip()
        # data-e2e-state 是最可信的，用它的结论覆盖颜色/class 推断
        e2e = classify_e2e_state(kind, e2e_state)
        if e2e != "unknown":
            state = e2e
            signals.insert(0, f"data-e2e-state={e2e_state or '(空)'}")
        elif e2e_state:
            signals.insert(0, f"data-e2e-state={e2e_state}（判不出激活/未激活）")
        # ★ v1.0.23：**可见性优先** —— `document.querySelector` 可能先命中隐藏的 0x0 模板，
        #   所以再单独采一次"可见的那个"的 data-e2e-state（隐藏的一律忽略，只记个数）。
        try:
            vis = read_visible_action_state(self.page, kind, selector, logger=self.log)
        except Exception:  # noqa: BLE001
            vis = {}
        if isinstance(vis, dict) and vis.get("visible"):
            vraw = str(vis.get("state_raw") or "").strip()
            ve2e = classify_e2e_state(kind, vraw)
            if ve2e != "unknown":
                state = ve2e
                signals.insert(0, f"可见元素 data-e2e-state={vraw}")
            signals.append(f"已忽略隐藏元素 {int(vis.get('hidden_count') or 0)} 个")
        # ★ v1.0.15（任务 B）：把**颜色判据**也带上（用户要求日志里能写
        #   `心的颜色=rgb(...)（判定=已变红）`）；颜色是点赞/收藏"到底生效没有"的直接证据。
        try:
            color = str(st.get("color") or "").strip()
            fill = str(st.get("fill") or "").strip()
            if color and not any("色=" in s for s in signals):
                signals.append(f"色={color}")
            if bool(st.get("red")):
                signals.append(f"判定=已变红（{st.get('red')}）")
            if bool(st.get("yellow")):
                signals.append(f"判定=已变黄（{st.get('yellow')}）")
            if not color and fill:
                signals.append(f"填充={fill}")
        except Exception:  # noqa: BLE001
            pass
        return ResolvedAction(
            kind=kind,
            mark=selector,
            selector=selector,
            state=state,
            label=label,
            how=how,
            signals=signals,
        )

    # ---------- 对外 ----------
    def resolve(self, kind: str) -> ResolvedAction | None:
        # 第 0 层（★ v1.0.2，**只在勾了「推荐功能」时启用**）：作品页右侧竖排图标。
        #   不勾选 → 这一层整体跳过，后面的顺序与 v1.0.1 一个字都没变。
        if self.right_rail:
            rail = self._resolve_right_rail(kind)
            if rail is not None:
                return rail

        # 第 1 层：真实 data-e2e 选择器
        for sel in ACTION_CSS.get(kind, []):
            try:
                found = eval_js(self.page, IS_VISIBLE_JS, sel, logger=self.log)
            except Exception:  # noqa: BLE001
                found = False
            if found:
                return self._build(kind, sel, f"css({sel})")

        # 第 2 层：按 data-e2e 名字里的关键词模糊找
        candidates = self.scan(kind)
        if candidates:
            best = max(candidates, key=lambda c: float(c.get("right") or 0))
            res = self._build(kind, f'[data-dsh-mark="{best["mark"]}"]', f"e2e-keyword({best['name']})")
            res.candidates = candidates
            return res

        # 第 3 层：横向动作栏（PC 视频详情页，图标是 Lottie 动画、没有任何标记）
        return self._resolve_horizontal_bar(kind)

    def collect_right_rail(self) -> dict:
        """★ v1.0.2：采集作品页右侧竖排图标候选（返回 {'found', 'items', ...}）。

        失败/页面还没渲染 → 返回空 dict，**绝不抛异常**（调用方退回老定位）。
        """
        try:
            info = eval_js(self.page, COLLECT_RIGHT_RAIL_JS, logger=self.log) or {}
        except Exception as exc:  # noqa: BLE001
            self._log("采集右侧竖排图标失败：%s", exc)
            return {}
        return info if isinstance(info, dict) else {}

    def _resolve_right_rail(self, kind: str) -> ResolvedAction | None:
        """★ v1.0.2：按"作品页右侧竖排图标"定位点赞(第1)/评论(第2)/收藏(第3)。

        用户要求：优先**真实属性**（video-player-digg / feed-comment-icon /
        video-player-collect），再用"右侧竖排第 N 个图标 + 数字文案"兜底；
        **绝不能点到头像 / 分享 / ⋯更多**（pick_right_rail_item 里硬排除）。

        状态怎么读（★ v1.0.23 重写：**可见性优先**）：
          ① 先读**竖排图标自己**的 data-e2e-state / 颜色（read_state，颜色只是参考）；
          ② 再用 `read_visible_action_state()` 采**只可见元素**的
             `data-e2e-state`（同一 data-e2e 名字下**可见的那个**优先，右侧竖排优先）；
          ③ 隐藏元素（0x0 / display:none / visibility:hidden / opacity:0 / 不在视口内）
             **一律不参与判定**，只记日志 `已忽略隐藏元素 N 个`。
        为什么改成这样（用户截图铁证，v1.0.22 的 bug）：
          老代码第 ② 步用**隐藏 0x0 元素**的 `data-e2e-state` **覆盖**了可见图标的状态 ——
          隐藏元素残留写着 `active`，而可见的竖排图标明明写着 `video-player-no-digged`，
          于是判"已完成"→ 0 次点击 → 实际什么都没做（心的白色描边、计数没变）。
          再往上的**强/弱判据分级**在 `video.judge_toggle_state()` 里做（颜色/计数=强，e2e=弱）。
        """
        info = self.collect_right_rail()
        items = info.get("items") if isinstance(info, dict) else None
        pick = pick_right_rail_item(
            items or [], kind,
            inner_w=(info or {}).get("innerW"), inner_h=(info or {}).get("innerH"),
        )
        if not pick:
            if info:
                self._log("右侧竖排里没找到「%s」（候选 %d 个，退回老定位）",
                          kind, len(list(items or [])))
            return None
        item = pick["item"]
        selector = f'[data-dsh-rail="{item.get("idx")}"]'
        st = self.read_state(selector)
        state = st.get("state", "unknown")
        signals = list(pick.get("signals") or [])
        # ★ v1.0.23：**可见性优先** —— 只信可见元素；隐藏元素一律忽略（只记个数）
        vis = read_visible_action_state(self.page, kind, selector, logger=self.log)
        hidden_n = int(vis.get("hidden_count") or 0)
        e2e_raw = str(vis.get("state_raw") or st.get("e2eState") or "").strip()
        e2e = classify_e2e_state(kind, e2e_raw)
        if e2e != "unknown":
            state = e2e
            signals.append(f"可见元素 data-e2e-state={e2e_raw}")
        elif e2e_raw:
            signals.append(f"可见元素 data-e2e-state={e2e_raw}（判不出激活/未激活）")
        if vis.get("visible"):
            signals.append(f"可见元素位置=({vis.get('x')},{vis.get('y')}) "
                           f"{vis.get('w')}x{vis.get('h')}｜文案='{vis.get('text') or ''}'")
        else:
            # 一个可见元素都没有 → **不许**拿隐藏元素的属性下结论（只记诊断）
            hidden = self._hidden_state(kind) if kind in ("like", "collect") else None
            if hidden is not None:
                signals.append(f"隐藏元素 data-e2e-state={hidden}（**已忽略，不参与判定**）")
            else:
                signals.append("一个可见元素都没找到（状态按读不出处理）")
        signals.append(f"已忽略隐藏元素 {hidden_n} 个")
        if st.get("signals"):
            signals.append("颜色判定：" + "；".join(str(s) for s in st["signals"][:2]))
        # ★ v1.0.10（P1）：**点前校验"这真的是收藏不是分享/更多"**（用户报"收藏找不到按钮"）
        if kind == "collect":
            self._assert_collect_target(item, selector, signals, list(items or []))
        self._log("右侧竖排定位「%s」：%s（%s）", kind, pick.get("how"), "；".join(signals))
        return ResolvedAction(
            kind=kind,
            mark=selector,
            selector=selector,
            state=state,
            label=f"右侧竖排#{pick.get('index', 0) + 1}",
            how=str(pick.get("how") or "right-rail"),
            signals=signals,
            candidates=list(items or []),
        )

    def _assert_collect_target(self, item: dict, selector: str, signals: list[str],
                               candidates: list[dict] | None = None) -> None:
        """★ v1.0.10（P1 用户点名）：**点收藏之前必须确认"这一个"就是收藏**。

        用户原话：「收藏竟然找不到收藏的按钮在哪」——为了不误点分享/更多，
        这里按真机 dump（debug/20261016-103839-v109-work-detail.html）校准：
          · 真实属性必须是 `video-player-collect`（备选 video-player-favorite / collect-icon）；
          · 或者：右侧竖排**第 3 个**图标（like→comment→collect→share 顺序，几何上夹在评论与分享之间）。
        校验不过 → 记警告日志（不静默），并把右侧栏结构 dump 出去。
        """
        e2e = str(item.get("e2e") or "").strip().lower()
        wanted = (RIGHT_RAIL_E2E.get("collect") or "").lower()
        alts = {a.lower() for a in (RIGHT_RAIL_E2E_ALT.get("collect") or ())}
        ok_by_attr = bool(e2e) and (e2e == wanted or e2e in alts)
        idx = int(item.get("idx") or 0)
        cy = int(item.get("y") or 0)

        # ---- 几何判据：夹在「评论」与「分享」之间（真机 y：484 < 562 < 640）----
        cmt_y = shr_y = None
        if candidates:
            cmt_names = {str(RIGHT_RAIL_E2E.get("comment") or "").lower(),
                         *(a.lower() for a in (RIGHT_RAIL_E2E_ALT.get("comment") or ()))}
            shr_name = str(RIGHT_RAIL_E2E.get("share") or "").lower()
            for c in candidates:
                e = str(c.get("e2e") or "").strip().lower()
                if e in cmt_names:
                    cmt_y = int(c.get("y") or 0)
                elif e == shr_name:
                    shr_y = int(c.get("y") or 0)
        ok_by_geom = None
        where = ""
        if cmt_y is not None and shr_y is not None and cy:
            ok_by_geom = bool(cmt_y < cy < shr_y)
            where = "在上" if cy <= cmt_y else ("在下" if cy >= shr_y else "居中(评论与分享之间)")
        signals.append(
            f"收藏点前校验：selector={selector}｜data-e2e={e2e or '(空)'}｜"
            f"文本={str(item.get('text') or '')!r}｜位置=({item.get('x')},{cy})"
            f" {item.get('w')}x{item.get('h')}｜"
            f"属性判据={'通过' if ok_by_attr else '未通过'}"
            + (f"｜几何判据={'通过' if ok_by_geom else '未通过'}（评论y={cmt_y}，分享y={shr_y}，收藏{where}）"
               if ok_by_geom is not None else "｜几何判据=（界面上没有评论/分享可参照）")
        )
        if not ok_by_attr and ok_by_geom is not True:
            self._log("⚠ 收藏按钮校验没通过（data-e2e=%r，几何也确认不了）→ 仍按该候选点击，"
                      "右侧栏候选已记进日志，请人工确认一眼", e2e)
        if ok_by_attr:
            self._log("收藏点前校验通过：data-e2e=%s（selector=%s）", e2e, selector)
        else:
            self._log("收藏候选不是真实属性（idx=%s，y=%s）→ 按右侧竖排第 %d 个兜底",
                      idx, cy, RIGHT_RAIL_INDEX.get("collect", 2) + 1)

    def _hidden_state(self, kind: str) -> str | None:
        """从隐藏的 0x0 元素里读点赞/收藏状态（PC 详情页唯一可靠的状态来源）。"""
        sel = HIDDEN_STATE_SELECTORS.get(kind)
        if not sel:
            return None
        try:
            raw = eval_js(self.page, READ_HIDDEN_STATE_JS, sel, logger=self.log)
        except Exception:  # noqa: BLE001
            return None
        if raw is None:
            return None
        state = classify_e2e_state(kind, raw)
        return state if state != "unknown" else None

    def _resolve_horizontal_bar(self, kind: str) -> ResolvedAction | None:
        try:
            info = eval_js(self.page, FIND_HORIZONTAL_BAR_JS, logger=self.log) or {}
        except Exception as exc:  # noqa: BLE001
            self._log("横向动作栏探测失败：%s", exc)
            return None
        if not info.get("found"):
            return None
        icons = info.get("icons") or []
        if kind not in HORIZONTAL_BAR_ORDER:
            return None
        index = HORIZONTAL_BAR_ORDER.index(kind)
        if index >= len(icons):
            return None

        icon = icons[index]
        selector = f'[data-dsh-mark="{icon["mark"]}"]'
        st = self.read_state(selector)
        state = st.get("state", "unknown")
        signals = [f"横向动作栏第 {index + 1} 个图标（计数={icon.get('count')}）"]
        # ★ v1.0.23：**可见性优先** —— 隐藏元素一律不参与判定（只记个数）
        vis = read_visible_action_state(self.page, kind, selector, logger=self.log)
        e2e_raw = str(vis.get("state_raw") or "").strip()
        e2e = classify_e2e_state(kind, e2e_raw)
        if e2e != "unknown":
            state = e2e
            signals.append(f"可见元素 data-e2e-state={e2e_raw}")
        elif vis.get("visible"):
            signals.append("可见元素没有 data-e2e-state（颜色/计数为主判据）")
        else:
            hidden = self._hidden_state(kind)
            if hidden is not None:
                signals.append(f"隐藏元素 data-e2e-state={hidden}（**已忽略，不参与判定**）")
        signals.append(f"已忽略隐藏元素 {int(vis.get('hidden_count') or 0)} 个")
        if st.get("signals"):
            signals.append("颜色判定：" + "；".join(st["signals"][:2]))
        return ResolvedAction(
            kind=kind,
            mark=selector,
            selector=selector,
            state=state,
            label=f"横条图标#{index + 1}",
            how="horizontal-bar",
            signals=signals,
            candidates=icons,
        )

    def describe_candidates(self, kind: str) -> list[dict[str, Any]]:
        """给 --probe 用：列出候选并附上状态判定。"""
        out = []
        for c in self.scan(kind):
            st = self.read_state(f'[data-dsh-mark="{c["mark"]}"]')
            out.append({**c, "detected": st})
        return out

    def clear_marks(self) -> None:
        try:
            eval_js(self.page, CLEAR_MARKS_JS, logger=self.log)
        except Exception:  # noqa: BLE001
            pass


# ============================================================
#  ★ v1.5.4：「推荐功能」——「更多」按钮 + 面板里的「推荐」
#  ★ v1.5.6：真机实测后**改用真实属性定位**（不再靠 svg 猜）
# ============================================================
#  用户原话：点「听抖音」下方那个 **…（三个点）** 按钮 → 打开小面板
#  （面板里有 推荐 / 上热门 / 取消关注 / 举报 / 快捷键列表，下方还有 收藏 等）→
#  点面板里**第一个绿色的「推荐」（大拇指）**。
#
#  ★ v1.5.6 真机实测（debug/ 里有 dump，见 tools/_t80_v156_pages.py、_t81_v156_realvideo.py）：
#    · 作品页（/video/<id> 或 /note/<id>，独立播放页）右侧竖排动作栏的真实属性是：
#        data-e2e="video-avatar" / "video-player-digg" / "feed-comment-icon" /
#        "video-player-collect" / "video-player-share" / **"video-play-more"**（就是那个 ⋯）
#      —— 所以「更多」按钮**首选 data-e2e="video-play-more"**（真实属性，稳定）；
#    · 作者主页点作品卡片只是**弹层**（URL 带 ?modal_id=…），那个页面上
#      **没有「听抖音」**，点 ⋯ 出来的是页面导航/页脚那一大块（v1.5.4 就是因此点错），
#      所以定位顺序必须是：真实属性 → 「听抖音」邻居 → 老启发式（兜底）。
#
#  安全约定（写死了，改代码的人注意）：
#    · **危险词黑名单**：举报 / 取消关注 / 删除 / 拉黑 / 屏蔽 —— 永不点；
#    · 只点**文案完全等于「推荐」**的元素（白名单式），绝不用"包含"匹配；
#    · 找不到就返回 found=false，调用方只记一行日志后跳过，绝不中断任务。
#
#  op:
#    'find_more'   → 找出「更多/…」按钮，给它打上 data-dsh-rec="more"，并返回前 6 个候选的诊断
#    'panel'       → 看看「更多」面板开了没有（面板 = 同时含 上热门/取消关注/举报 的那块区域）
#    'recommend'   → 在面板里找「推荐」，打上 data-dsh-rec="rec"（找到才打），返回诊断
#    'dump'        → 只做诊断：列出页面上所有像"更多"的元素 + 所有短文案（排查选择器用）
RECOMMEND_PANEL_JS = r"""
(op) => {
  const action = String(op || 'find_more');
  const out = { found: false, candidates: [], words: [], danger: [], mark: '' };
  try {
    const norm = (s) => String(s == null ? '' : s).replace(/\s+/g, '');
    const visible = (el) => {
      try {
        const r = el.getBoundingClientRect ? el.getBoundingClientRect() : null;
        if (!r || r.width < 2 || r.height < 2) return false;
        const st = (typeof getComputedStyle === 'function') ? getComputedStyle(el) : null;
        if (st) {
          if (st.visibility === 'hidden' || st.display === 'none') return false;
          if (Number(st.opacity) === 0) return false;
        }
        return true;
      } catch (e) { return true; }
    };
    const rectOf = (el) => {
      try {
        const r = el.getBoundingClientRect();
        return { left: Math.round(r.left), top: Math.round(r.top), w: Math.round(r.width), h: Math.round(r.height) };
      } catch (e) { return { left: -1, top: -1, w: 0, h: 0 }; }
    };
    // 危险词：这些文案的元素**永不点**
    const DANGER = ['举报', '取消关注', '删除', '拉黑', '屏蔽', '投诉', '不感兴趣'];
    // 这些是"别的按钮"，找「更多」时要排除掉
    const OTHERS = ['分享', '收藏', '评论', '点赞', '听抖音', '稍后再看', '下载', '复制链接', '倍速'];
    const hasDanger = (t) => DANGER.some((w) => t.indexOf(w) >= 0);
    const hasOther = (t) => OTHERS.some((w) => t.indexOf(w) >= 0);
    const attrText = (el) => norm(
      (el.getAttribute ? (el.getAttribute('aria-label') || '') : '') + '|' +
      (el.getAttribute ? (el.getAttribute('title') || '') : '') + '|' +
      (el.getAttribute ? (el.getAttribute('data-e2e') || '') : '') + '|' +
      String(el.className || '')
    ).toLowerCase();
    const ownText = (el) => {
      try {
        let t = '';
        for (const n of Array.from(el.childNodes || [])) {
          if (n.nodeType === 3) t += n.nodeValue || '';
        }
        return norm(t);
      } catch (e) { return ''; }
    };
    const allText = (el) => { try { return norm(el.textContent || ''); } catch (e) { return ''; } };
    const isDot = (t) => /^[.·•⋯…]{2,6}$/.test(t);

    // ---------- 0) 「听抖音」的位置（「更多」就在它下方/附近） ----------
    let listen = null;
    try {
      for (const el of Array.from(document.querySelectorAll('div,span,button,a,p'))) {
        const t = allText(el);
        if (t && t.indexOf('听抖音') >= 0 && t.length <= 12 && visible(el)) {
          const r = el.getBoundingClientRect();
          if (r.width > 10) { listen = r; break; }
        }
      }
    } catch (e) { listen = null; }
    out.hasListen = Boolean(listen);

    // ---------- 1) 收集"像更多按钮"的候选 ----------
    const cands = [];
    const seen = new Set();
    let nodes = [];
    try { nodes = Array.from(document.querySelectorAll('div,span,button,a,li,svg,i')); } catch (e) { nodes = []; }
    for (const el of nodes) {
      let r = null;
      try { r = el.getBoundingClientRect(); } catch (e) { continue; }
      if (!r || r.width < 8 || r.height < 8 || r.width > 90 || r.height > 90) continue;
      if (!visible(el)) continue;
      const at = attrText(el);
      const ot = ownText(el);
      const ft = allText(el);
      const svgs = el.querySelectorAll ? el.querySelectorAll('svg').length : 0;
      const circles = el.querySelectorAll ? el.querySelectorAll('circle').length : 0;
      const isSvg = String(el.tagName || '').toLowerCase() === 'svg';
      const clickable = isSvg || el.getAttribute('tabindex') !== null ||
                        el.getAttribute('role') === 'button' || String(el.tagName || '').toLowerCase() === 'button';
      // 至少要有"像更多"的迹象：属性里带 more、文字是点、或者里面有 3 个圆点/小 svg
      const attrMore = /more|ellipsis|dot-more|three-dot|three_dot/.test(at) || at.indexOf('更多') >= 0;
      const dotText = isDot(ot) || isDot(ft) || isDot(norm(el.getAttribute ? (el.getAttribute('aria-label') || '') : ''));
      if (!attrMore && !dotText) continue;
      if (hasDanger(ft) || hasDanger(at)) continue;      // 危险词直接不算
      if (hasOther(ft) && !attrMore) continue;           // 分享/收藏/评论 这些别混进来
      const key = Math.round(r.left) + ':' + Math.round(r.top) + ':' + Math.round(r.width);
      if (seen.has(key)) continue;
      seen.add(key);
      let score = 0;
      const why = [];
      if (attrMore) { score += 50; why.push('属性含更多/more'); }
      if (dotText) { score += 35; why.push('文字是三个点'); }
      if (clickable) { score += 8; why.push('可点元素'); }
      if (circles >= 2) { score += 10; why.push('svg里有' + circles + '个圆点'); }
      if (listen) {
        const dx = r.left - listen.left, dy = r.top - listen.top;
        if (Math.abs(dx) < 140 && dy > -10 && dy < 220) { score += 45; why.push('在「听抖音」附近'); }
      }
      if (r.top > (window.innerHeight || 800) * 0.45) { score += 6; why.push('在页面下半部'); }
      if (ft.length > 4) { score -= 20; why.push('文案太长'); }
      cands.push({
        score: score, why: why.join('；'),
        tag: String(el.tagName || '').toLowerCase(),
        cls: String(el.className || '').slice(0, 60),
        e2e: el.getAttribute ? (el.getAttribute('data-e2e') || '') : '',
        aria: el.getAttribute ? (el.getAttribute('aria-label') || '') : '',
        title: el.getAttribute ? (el.getAttribute('title') || '') : '',
        text: ot.slice(0, 12), fullText: ft.slice(0, 16),
        svg: svgs, circles: circles,
        ...rectOf(el),
      });
      if (cands.length > 400) break;
    }
    cands.sort((a, b) => b.score - a.score);
    out.candidates = cands.slice(0, 6);

    // ---------- 2) 面板（含 上热门 / 取消关注 / 举报 的那块区域） ----------    //   ★ 真机教训（v1.5.4 第一次真机测试）：只按"含这些字"去找祖先，会命中
    //   左侧导航 + 页脚的**整块大容器**（那里也有「推荐」「举报」），于是点到了
    //   左侧导航的「推荐」而不是面板里的「推荐」。所以这里必须把面板卡死：
    //     · 尺寸像浮层（80~460 宽、80~640 高）；
    //     · 至少含 3 个面板词，且至少含 1 个**只有这个面板才有**的词（上热门/取消关注/快捷键）；
    //     · 不能含页脚/导航那些噪声词；
    //     · 位置必须离「更多」按钮不远（±560px）。
    const PANEL_WORDS = ['上热门', '取消关注', '举报', '快捷键', '推荐', '收藏', '不感兴趣', '复制链接'];
    const MUST_WORDS = ['上热门', '取消关注', '快捷键', '不感兴趣'];
    const NOISE = ['广告投放', '用户服务协议', '隐私政策', '营业执照', '网络谣言', '网上有害信息',
                   '抖音精选', '客户端', '下载抖音', '算法推荐专项', '违法和不良信息'];
    let moreEl = null;
    try { moreEl = document.querySelector('[data-dsh-rec="more"]'); } catch (e) { moreEl = null; }
    let moreR = null;
    try { moreR = moreEl ? moreEl.getBoundingClientRect() : null; } catch (e) { moreR = null; }
    let panel = null;
    try {
      const hits = [];
      for (const el of Array.from(document.querySelectorAll('div,span,li,a,p,section,ul'))) {
        const t = allText(el);
        if (!t || t.length > 8) continue;
        if (PANEL_WORDS.indexOf(t) < 0) continue;
        if (!visible(el)) continue;
        hits.push(el);
      }
      let best = null;
      const seenPanel = new Set();
      for (const el of hits) {
        let n = el;
        for (let i = 0; i < 9 && n.parentElement; i++) {
          n = n.parentElement;
          if (seenPanel.has(n)) break;
          seenPanel.add(n);
          const t = allText(n);
          let cnt = 0;
          for (const w of PANEL_WORDS) if (t.indexOf(w) >= 0) cnt++;
          if (cnt < 3) continue;
          if (!MUST_WORDS.some((w) => t.indexOf(w) >= 0)) continue;
          if (NOISE.some((w) => t.indexOf(w) >= 0)) continue;
          const r = n.getBoundingClientRect();
          if (r.width < 80 || r.width > 460 || r.height < 80 || r.height > 640) continue;
          if (moreR) {
            const dx = Math.abs((r.left + r.width / 2) - (moreR.left + moreR.width / 2));
            const dy = Math.abs((r.top + r.height / 2) - (moreR.top + moreR.height / 2));
            if (dx > 560 || dy > 560) continue;
          }
          const cls = String(n.className || '') + ' ' + String(n.getAttribute ? (n.getAttribute('role') || '') : '');
          let score = 0;
          if (/popup|menu|dropdown|panel|tooltip|dialog|list/i.test(cls)) score += 30;
          score -= Math.round((r.width * r.height) / 4000);   // 同样合格时优先"更小的浮层"
          if (!best || score > best.score) best = { el: n, score: score };
          break;      // 这一支往上找到第一块合格的就够了
        }
      }
      panel = best ? best.el : null;
    } catch (e) { panel = null; }
    out.panelOpen = Boolean(panel);
    if (panel) {
      try {
        const words = [];
        for (const el of Array.from(panel.querySelectorAll('div,span,li,a,p,button'))) {
          const t = norm(el.textContent || '');
          if (!t || t.length > 8) continue;
          if (!visible(el)) continue;
          if (words.indexOf(t) < 0) words.push(t);
          if (words.length > 40) break;
        }
        out.words = words;
        const r = panel.getBoundingClientRect();
        out.panelRect = { left: Math.round(r.left), top: Math.round(r.top), w: Math.round(r.width), h: Math.round(r.height) };
        out.danger = words.filter((w) => hasDanger(w));
      } catch (e) {}
      if (action === 'panel') { out.found = true; return out; }
    }
    if (action === 'find_more') {
      try { document.querySelectorAll('[data-dsh-rec]').forEach((e) => e.removeAttribute('data-dsh-rec')); } catch (e) {}
      // ★ v1.5.6（真机实测后改的）：**先按真实属性找** —— 作品页右侧那一竖排动作栏里，
      //   那个「⋯」的 data-e2e 实测就是 "video-play-more"（见 debug/…-v156-pages-*.json）。
      //   位置也对得上：它在 点赞(video-player-digg) / 评论(feed-comment-icon) /
      //   收藏(video-player-collect) / 分享(video-player-share) 的正下方，也就是
      //   用户说的「听抖音下方那个 ⋯」。老代码只靠 svg/文案猜，才会点到别的东西。
      const attrSelectors = [
        '[data-e2e="video-play-more"]',
        '[data-e2e="video-more"]',
        '[data-e2e="note-play-more"]',
        '[data-e2e="video-player-more"]',
      ];
      for (const sel of attrSelectors) {
        let el = null;
        try { el = document.querySelector(sel); } catch (e) { el = null; }
        if (!el || !visible(el)) continue;
        try {
          el.setAttribute('data-dsh-rec', 'more');
          out.found = true;
          out.mark = 'more';
          out.how = 'real-attr:' + sel;
          out.best = { score: 100, why: '真实属性 ' + sel, tag: String(el.tagName || '').toLowerCase(),
                       cls: String(el.className || '').slice(0, 60), e2e: sel, ...rectOf(el) };
          return out;
        } catch (e) {}
      }
      // 没找到真实属性 → 退回"靠「听抖音」邻居 + 文案"的老启发式（兜底，别删）
      const best = cands.filter((c) => c.score > 0)[0];
      if (best) {
        // 重新按几何信息找到那个元素（候选里存的是快照）
        for (const el of nodes) {
          let r = null;
          try { r = el.getBoundingClientRect(); } catch (e) { continue; }
          if (Math.round(r.left) !== best.left || Math.round(r.top) !== best.top) continue;
          if (Math.round(r.width) !== best.w) continue;
          try { el.setAttribute('data-dsh-rec', 'more'); out.found = true; out.mark = 'more'; } catch (e) {}
          break;
        }
        out.best = best;
      }
      return out;
    }
    if (action === 'recommend') {
      if (!panel) return out;                    // 面板没开 → 不点
      try { panel.querySelectorAll('[data-dsh-rec]').forEach((e) => e.removeAttribute('data-dsh-rec')); } catch (e) {}
      const picks = [];
      try {
        for (const el of Array.from(panel.querySelectorAll('div,span,li,a,p,button'))) {
          const t = norm(el.textContent || '');
          // ★ 白名单：文案必须**完全等于**「推荐」；或者 aria-label / title 完全等于「推荐」
          //   （有些菜单项是"图标+aria-label"的写法，没有文字；真机第 2 次测试补上这条）
          const aria = norm(el.getAttribute ? (el.getAttribute('aria-label') || '') : '');
          const ttl = norm(el.getAttribute ? (el.getAttribute('title') || '') : '');
          const isRec = (t === '推荐') || (!t && (aria === '推荐' || ttl === '推荐'))
                        || (aria === '推荐' && t.length <= 4);
          if (!isRec) continue;
          if (hasDanger(t) || hasDanger(aria) || hasDanger(ttl)) continue;
          if (!visible(el)) continue;
          const r = el.getBoundingClientRect();
          if (r.width < 10 || r.height < 8 || r.width > 320 || r.height > 120) continue;
          // 绿色判定：svg 填充色 / 文字色里有没有"绿"
          let green = false, colors = [];
          try {
            for (const p of Array.from(el.querySelectorAll('path,circle,use'))) {
              const f = p.getAttribute('fill') || '';
              if (f) colors.push(f);
            }
            for (const p of Array.from(el.querySelectorAll('svg'))) {
              const f = p.getAttribute('fill') || '';
              if (f) colors.push(f);
              try { const cs = getComputedStyle(p); if (cs && cs.fill) colors.push(cs.fill); } catch (e) {}
            }
            try { const cs2 = getComputedStyle(el); colors.push(cs2.color || ''); } catch (e) {}
          } catch (e) {}
          for (const c of colors) {
            const s = String(c).toLowerCase();
            let m = s.match(/rgba?\((\d+)[,\s]+(\d+)[,\s]+(\d+)/);
            if (m) {
              const rr = +m[1], gg = +m[2], bb = +m[3];
              if (gg > 110 && gg > rr + 30 && gg > bb + 20) { green = true; break; }
            } else if (s.indexOf('#') === 0 && (s.length === 7 || s.length === 4)) {
              const hex = s.length === 4 ? ('#' + s[1] + s[1] + s[2] + s[2] + s[3] + s[3]) : s;
              const rr = parseInt(hex.slice(1, 3), 16), gg = parseInt(hex.slice(3, 5), 16), bb = parseInt(hex.slice(5, 7), 16);
              if (gg > 110 && gg > rr + 30 && gg > bb + 20) { green = true; break; }
            }
          }
          picks.push({ el: el, green: green, colors: colors.slice(0, 4), ...rectOf(el) });
        }
      } catch (e) {}
      picks.sort((a, b) => (b.green ? 1 : 0) - (a.green ? 1 : 0) || a.top - b.top || a.left - b.left);
      out.recommendCount = picks.length;
      out.recommendPicks = picks.slice(0, 5).map((p) => ({
        green: p.green, colors: p.colors, left: p.left, top: p.top, w: p.w, h: p.h,
      }));
      if (picks.length) {
        try { picks[0].el.setAttribute('data-dsh-rec', 'rec'); out.found = true; out.mark = 'rec'; out.green = picks[0].green; } catch (e) {}
      }
      return out;
    }
    if (action === 'dump') {
      const texts = [];
      try {
        for (const el of Array.from(document.querySelectorAll('div,span,button,a,li'))) {
          const t = norm(el.textContent || '');
          if (!t || t.length > 8) continue;
          if (!visible(el)) continue;
          texts.push(t);
          if (texts.length > 120) break;
        }
      } catch (e) {}
      out.words = texts;
      return out;
    }
    return out;
  } catch (e) {
    out.error = String(e);
    return out;
  }
}
"""


# ============================================================
#  ★ v1.5.8：按快捷键 P 推荐之后，检测「<操作账号昵称>　推荐」小标签
# ============================================================
#  用真机截图确认的形态：按 P 成功后，**作者昵称上方**会多出一个小标签，
#  文字是「<当前操作账号的昵称>　推荐」（中间是全角/半角空格都可能）。
#
#  入参：nickname —— 当前操作账号的昵称（可能为空）
#  返回：{ found, by, text, elements, hasAuthor }
#    · found   true = 检测到"推荐"标识（无论是否匹配上昵称）
#    · by      'nickname'（昵称+推荐都匹配上）/ 'text'（只看到「推荐」小标签）
#    · text    命中的那段文案（截断到 80 字，写日志用）
#  策略（尽力而为，找不到就 found=false，调用方只记日志）：
#    ① 先找"同时含昵称 + 推荐"的**小标签**（优先贴近作者信息区）
#    ② 昵称匹配不上（或没昵称）→ 退化成"作者信息区附近出现「推荐」小标签"
RECOMMEND_BADGE_JS = r"""
(args) => {
  const nickname = String((args && args.nickname) || '').trim();
  const out = { found: false, by: '', text: '', elements: 0, hasAuthor: false };
  try {
    const norm = (s) => String(s == null ? '' : s).replace(/[\s\u00a0\u3000]+/g, '');
    const rectOf = (el) => {
      try { return el.getBoundingClientRect(); } catch (e) { return null; }
    };
    const visible = (el) => {
      try {
        const r = rectOf(el);
        if (!r || r.width < 2 || r.height < 2) return false;
        const st = (typeof getComputedStyle === 'function') ? getComputedStyle(el) : null;
        if (st && (st.visibility === 'hidden' || st.display === 'none' || Number(st.opacity) === 0)) return false;
        return true;
      } catch (e) { return true; }
    };
    // "小标签" = 元素自己（不看子孙）的文案正好是 XX推荐，且很窄/很矮
    const ownText = (el) => {
      let t = '';
      try {
        for (const n of Array.from(el.childNodes || [])) {
          if (n && n.nodeType === 3) t += String(n.nodeValue || '');
        }
      } catch (e) {}
      return norm(t);
    };
    // 作者信息区：右上/右下常见的作者昵称容器（data-e2e 或含 /user/ 链接的父块）
    let authorTop = null;
    try {
      const links = Array.from(document.querySelectorAll('a[href*="/user/"]'));
      let best = null;
      for (const a of links) {
        const r = rectOf(a);
        if (!r || r.width < 4 || r.height < 4) continue;
        // 只认页面**右半边**的作者链接（左边导航里也有 /user/ 链接）
        if (r.left < window.innerWidth * 0.35) continue;
        if (!best || r.top < best.top) best = { top: r.top, left: r.left };
      }
      if (best) { authorTop = best.top; out.hasAuthor = true; }
    } catch (e) {}

    const all = Array.from(document.querySelectorAll('div,span,p,a,em,i,strong'));
    const cands = [];
    for (const el of all) {
      const t = ownText(el);
      if (!t || t.length > 24) continue;         // 小标签：文案很短
      if (t.indexOf('推荐') < 0) continue;        // 必须含「推荐」
      if (!visible(el)) continue;
      const r = rectOf(el);
      if (!r) continue;
      if (r.height > 48 || r.width > 260) continue;   // 太大 = 不是小标签
      // 不能是左侧导航那个「推荐」（在页面左半边、字号很大）
      if (r.left < window.innerWidth * 0.30) continue;
      const nk = norm(nickname);
      const byNick = !!nk && t.indexOf(nk) >= 0;
      const nearAuthor = (authorTop === null) ? true : Math.abs(r.top - authorTop) <= 220;
      cands.push({ t: t, byNick: byNick, nearAuthor: nearAuthor, top: r.top, left: r.left });
    }
    out.elements = cands.length;
    // ① 昵称 + 推荐
    let hit = cands.filter((c) => c.byNick).sort((a, b) => a.top - b.top)[0];
    if (hit) { out.found = true; out.by = 'nickname'; out.text = hit.t.slice(0, 80); return out; }
    // ② 退化成"作者区附近的「推荐」小标签"
    hit = cands.filter((c) => c.nearAuthor).sort((a, b) => a.top - b.top)[0];
    if (hit) { out.found = true; out.by = 'text'; out.text = hit.t.slice(0, 80); return out; }
    return out;
  } catch (e) {
    out.error = String(e);
    return out;
  }
}
"""


# ============================================================
#  ★ v1.0.20：作品页左下角作者信息区（昵称**及其上面那一行**）有没有「已推荐」
# ============================================================
#  用户口径（逐字）：
#    「遇到推荐过的作品不会跳过，还是继续操作导致**推荐被取消**。」
#    「如果对于已经推荐过的作品，作品**左下角作者的昵称会有"已推荐"的记录**」
#    「是**昵称的上面那一行**，你自己看一下」
#
#  为什么必须在**按 P 之前**判（用户报的"推荐被取消"就是这么来的）：
#    P 是**开关** —— 已经从"推荐过"的作品再按一下 P = 把已生效的推荐**取消**。
#
#  这个探测**只读**（不点、不按、不开菜单），返回：
#    { found, text, source, nick, why, candidates[], error }
#      · found    true = 作者信息区（昵称行 / 昵称上面那一行 / 昵称下面一点）出现「已推荐」
#      · text     命中的那段文案（截断到 40 字，写日志用）
#      · source   'author-line-above'（昵称上面那一行，用户点名的那一行）
#                 / 'author-row'（和昵称同一行）/ 'author-below'（昵称下面一点）
#                 / 'bottom-left'（左下角兜底：只按位置+短文案判，找不到昵称锚点时用）
#      · nick     昵称原文（核对用）
#      · candidates 前几个候选（text/cls/e2e/坐标），报告与日志用
#
#  **判据（缺一不可）**：
#    ① 文案里出现「已推荐」（去空格后包含；正文/标题里的「已推荐」**不算**）；
#    ② 元素是**小标签**（文案 ≤ 16 字、盒子 ≤ 240x44）；
#    ③ 可见；
#    ④ 位置在作者信息区（昵称锚点 ±80px 的竖向带）—— 或者"左下角兜底"那一档；
#    ⑤ **明确排除**：作品正文（`[data-e2e="video-desc"]`）、评论区
#       （`[data-e2e="comment-list"] / comment-item`）、搜索框、左半边导航。
#  读不到（选择器全失效 / JS 异常）→ found=false（**按未推荐处理**，绝不误判跳过）。
RECOMMENDED_MARK_JS = r"""
() => {
  const out = { found: false, text: '', source: '', nick: '', why: '',
                candidates: [], nickRect: null, error: '' };
  try {
    const norm = (s) => String(s == null ? '' : s).replace(/[\s\u00a0\u3000]+/g, '');
    const rectOf = (el) => {
      try { const r = el.getBoundingClientRect();
        return { x: Math.round(r.left), y: Math.round(r.top),
                 w: Math.round(r.width), h: Math.round(r.height) }; }
      catch (e) { return null; }
    };
    const visible = (el) => {
      try {
        const r = el.getBoundingClientRect();
        if (!r || r.width < 4 || r.height < 4) return false;
        const st = getComputedStyle(el);
        if (!st) return true;
        return st.display !== 'none' && st.visibility !== 'hidden' && Number(st.opacity) !== 0;
      } catch (e) { return false; }
    };
    const ownText = (el) => {
      let t = '';
      try {
        for (const n of Array.from(el.childNodes || [])) {
          if (n && n.nodeType === 3) t += String(n.nodeValue || '');
        }
      } catch (e) {}
      return norm(t);
    };
    const textOf = (el) => {
      const own = ownText(el);
      if (own) return own;
      try { return norm(el.textContent || ''); } catch (e) { return ''; }
    };
    // "这个元素在哪一区"（**Python 侧还会再判一遍**，见 video.judge_recommended_mark）
    const whereOf = (el) => {
      try {
        if (el.closest && el.closest('[data-e2e="video-desc"]')) return 'desc';
        if (el.closest && el.closest(
            '[data-e2e="comment-list"], [data-e2e="comment-item"], [data-e2e="comment-input"]')) {
          return 'comment';
        }
        if (el.closest && el.closest(
            '[data-e2e="searchbar-input"], [data-e2e="douyin-navigation"],' +
            ' [data-e2e="page-footer"], [data-e2e="user-post-list"]')) {
          return 'nav';
        }
      } catch (e) { return 'other'; }
      return 'author';
    };

    // ---------- 昵称锚点（作者信息区）----------
    let nickEl = null;
    try {
      nickEl = document.querySelector('[data-e2e="feed-video-nickname"]')
            || document.querySelector('[data-e2e="video-info"] [data-e2e*="nickname"]')
            || document.querySelector('[data-e2e="video-info"] .account-name');
    } catch (e) { nickEl = null; }
    let nickRect = null;
    if (nickEl) {
      nickRect = rectOf(nickEl);
      try { out.nick = norm(nickEl.textContent).slice(0, 30); } catch (e) {}
    }
    out.nickRect = nickRect;

    const all = Array.from(document.querySelectorAll('div,span,p,em,i,strong,a,button,label'));
    const cands = [];
    for (const el of all) {
      const t = textOf(el);
      if (!t || t.indexOf('已推荐') < 0) continue;
      if (t.length > 16) continue;                 // 小标签，正文长句不算
      const r = rectOf(el);
      if (!r) continue;
      if (r.w > 240 || r.h > 44) continue;         // 太大 = 不是小标签
      if (!visible(el)) continue;
      const where = whereOf(el);                   // desc / comment / nav / author
      let cls = '';
      try { cls = String(el.className == null ? '' : el.className).slice(0, 90); } catch (e) {}
      let e2e = '';
      try { e2e = String(el.getAttribute('data-e2e') || ''); } catch (e) {}
      let aria = '';
      try { aria = String(el.getAttribute('aria-label') || ''); } catch (e) {}
      // 位置判定（只在 where=author 时有意义）：昵称上面那一行 / 同一行 / 下面一点
      let pos = '';
      if (nickRect) {
        const sameBand = (r.y >= nickRect.y - 80) && (r.y <= nickRect.y + nickRect.h + 40);
        const nearX = (r.x >= nickRect.x - 200) && (r.x <= nickRect.x + 900);
        if (sameBand && nearX) {
          if (r.y + r.h <= nickRect.y + 4) pos = 'above';
          else if (r.y >= nickRect.y + nickRect.h + 4) pos = 'below';
          else pos = 'row';
        }
      } else if (r.x <= innerWidth * 0.62 && r.y >= innerHeight * 0.45) {
        pos = 'bottom-left';
      }
      cands.push({ text: t, where: where, pos: pos, cls: cls, e2e: e2e, aria: aria,
                   x: r.x, y: r.y, w: r.w, h: r.h });
      if (where === 'author' && pos === 'above') break;   // 用户点名的那一行 → 最优先
    }
    out.candidates = cands.slice(0, 8);
    // 兜底：JS 自己先给一个结论（**Python 侧 `judge_recommended_mark` 还会按同一套规则再判一遍**，
    //   假 DOM 单测就靠 Python 那一层做得可断言）
    const good = cands.filter((c) => c.where === 'author' && c.pos);
    if (!good.length) {
      out.why = cands.length ? '有「已推荐」字样但不在作者信息区' : '作者信息区没有「已推荐」字样';
      return out;
    }
    const order = { above: 0, row: 1, below: 2, 'bottom-left': 3 };
    good.sort((a, b) => (order[a.pos] ?? 9) - (order[b.pos] ?? 9));
    out.found = true;
    out.text = good[0].text.slice(0, 40);
    out.source = 'author-' + good[0].pos;
    out.why = '命中 ' + out.source + '：' + out.text;
    return out;
  } catch (e) {
    out.error = String(e);
    out.found = false;
    out.why = '探测出错 → 按未推荐处理';
    return out;
  }
}
"""

#: 用户点名要的日志形态（逐字）：`作品 <id> 左下角显示「已推荐」→ 跳过（避免取消已生效的推荐）`
RECOMMENDED_SKIP_LOG = "作品 %s 左下角显示「已推荐」→ 跳过（避免取消已生效的推荐）"
#: 探测读不到 / 没命中时的 debug 日志
RECOMMENDED_PROBE_LOG = "「已推荐」探测：found=%s｜来源=%s｜文案=%s｜昵称=%s"


# ============================================================
#  ★ v1.0：清晰度选择 —— **优先「标清 540P」，没有就「高清 720P」**
# ============================================================
#  用户原话 + 截图：
#    「可以点击视频页面那个**智能**按钮，会弹出选项，如果有 540P 的标清选标清，
#      如果没有就选 720P 的高清；调节视频清晰度的一般都在**倍速的左边**。」
#    截图底部一排：连播 / 清屏 / **智能** / **倍速** / ⋯
#    点「智能」后弹出竖排菜单：超清 2K / 高清 1080P / 高清 720P / 标清 540P / 智能
#
#  定位策略（全部**尽力而为**，找不到就只记日志，绝不中断任务）：
#    ⓐ 先找「倍速」控件（文字/aria/title/tooltip 含"倍速"，优先文案正好等于"倍速"的）；
#    ⓑ **清晰度按钮 = 倍速左边那个可点元素**：
#         倍速的同一容器里，位置在倍速**左侧**且最近的、可点且文案短的兄弟节点；
#       —— 按钮文案通常就是**当前档位**（智能 / 标清 / 高清 / 超清），三种都兼容；
#    ⓒ 找不到倍速 → 退回"文案正好是档位词"的按钮（最内层、最靠下那条控制栏里的）；
#    ⓓ 点开后等竖排浮层出现（含 超清/高清/标清/智能 等档位文案）；
#    ⓔ 选项匹配顺序（只点**文案**能确定的项，危险词永不点）：
#         标清 + 540P → 标清 → 高清 + 720P → 高清（带 720 时优先）→ 不点（保留当前）
#
#  op（第二个参数 = 期望档位，只有 'click' 用得到）：
#    'scan'  → 只看看"有没有清晰度按钮 / 菜单开没开"（返回按钮文案、定位方式、菜单项样本）
#    'open'  → 点开清晰度菜单（点完等菜单出现，返回 menu=true/false）
#    'click' → 在菜单里点目标档位（tier='标清' / '高清'），返回 clicked/want/text
#    'close' → 关掉菜单（点空白或返回给 Python 按 Esc）
#
#  安全约定：只点"文案完全等于目标档位"或"目标档位 + 分辨率"的项；绝不点
#  举报/取消关注/删除/拉黑/屏蔽/投诉 这些词（DANGER 里判断，命中就跳过）。
QUALITY_MENU_JS = r"""
(arg) => {
  const a = (arg && typeof arg === 'object') ? arg : { op: String(arg || 'scan') };
  const action = String(a.op || 'scan');
  const want = String(a.tier || '标清');
  const out = {
    ok: false, op: action, want: want,
    hasOpener: false, openerText: '', how: '', menu: false,
    clicked: false, text: '', raw: '', words: [], samples: [], menuCandidates: 0,
  };
  try {
    const norm = (s) => String(s == null ? '' : s)
      .replace(/[\s\u00a0\u3000]+/g, '')
      .replace(/[（）()\[\]【】]/g, '')
      .toUpperCase();
    const visible = (el) => {
      try {
        const r = el.getBoundingClientRect ? el.getBoundingClientRect() : null;
        if (!r || r.width < 2 || r.height < 2) return false;
        const st = (typeof getComputedStyle === 'function') ? getComputedStyle(el) : null;
        if (st) {
          if (st.visibility === 'hidden' || st.display === 'none') return false;
          if (Number(st.opacity) === 0) return false;
        }
        return true;
      } catch (e) { return true; }
    };
    const rectOf = (el) => {
      try {
        const r = el.getBoundingClientRect();
        return { left: Math.round(r.left), top: Math.round(r.top), w: Math.round(r.width), h: Math.round(r.height) };
      } catch (e) { return { left: -1, top: -1, w: 0, h: 0 }; }
    };
    const areaOf = (el) => {
      try { const r = el.getBoundingClientRect(); return Math.max(0, r.width) * Math.max(0, r.height); }
      catch (e) { return 1e9; }
    };
    const ownText = (el) => {
      let t = '';
      try {
        for (const n of Array.from(el.childNodes || [])) {
          if (n && n.nodeType === 3) t += String(n.nodeValue || '');
        }
      } catch (e) {}
      return t;
    };
    const textOf = (el) => {
      try {
        return norm(ownText(el) || el.textContent || (el.getAttribute ? (el.getAttribute('aria-label') || '') : '') ||
                    (el.getAttribute ? (el.getAttribute('title') || '') : ''));
      } catch (e) { return ''; }
    };
    // 原始文案（没去空格/没大写）—— 写日志用，用户看到的日志要跟界面上一样："标清 540P"
    const rawOf = (el) => {
      try {
        const t = String(ownText(el) || el.textContent || '').replace(/[\u00a0\u3000]+/g, ' ').trim();
        return t.replace(/\s+/g, ' ').slice(0, 20);
      } catch (e) { return ''; }
    };
    const attrText = (el) => {
      try {
        return norm((el.getAttribute ? (el.getAttribute('aria-label') || '') : '') + '|' +
                    (el.getAttribute ? (el.getAttribute('title') || '') : '') + '|' +
                    (el.getAttribute ? (el.getAttribute('data-e2e') || '') : '') + '|' +
                    String(el.className || ''));
      } catch (e) { return ''; }
    };
    const doClick = (el) => {
      try { el.click(); return true; }
      catch (e) {
        try { el.dispatchEvent(new MouseEvent('click', { bubbles: true })); return true; }
        catch (e2) { return false; }
      }
    };
    const tip = (el) => {
      let t = '';
      try { t = el.getAttribute ? (el.getAttribute('data-tooltip') || el.getAttribute('data-tip') || '') : ''; } catch (e) {}
      try { if (!t && el.parentElement && el.parentElement.getAttribute) t = el.parentElement.getAttribute('data-tooltip') || ''; } catch (e) {}
      try {
        if (!t && el.parentElement && typeof el.parentElement.querySelector === 'function') {
          const q = el.parentElement.querySelector('[class*="tooltip" i],[class*="tip" i],[class*="popover" i]');
          if (q && visible(q)) t = q.textContent || '';
        }
      } catch (e) {}
      return t;
    };

    // ---------- 0) 收集"文字很短的可见节点"当候选 ----------
    //   注意：这份 items 在"点开浮层之后"必须重收一次（新弹出来的菜单项当时还不在 DOM 里）
    let items = [];
    const collectShortNodes = () => {
      let nodes = [];
      try { nodes = Array.from(document.querySelectorAll('div,span,button,li,a,p,i,em')); } catch (e) { nodes = []; }
      items = [];
      for (const el of nodes) {
        if (!visible(el)) continue;
        const t = textOf(el);
        if (!t || t.length > 14) continue;
        const at = attrText(el);
        const tp = norm(tip(el));
        items.push({
          el: el, text: t, attr: at, tip: tp,
          area: areaOf(el), r: rectOf(el),
          clickable: (String(el.tagName || '').toLowerCase() === 'button') ||
                     (el.getAttribute && el.getAttribute('role') === 'button') ||
                     (el.getAttribute && el.getAttribute('tabindex') !== null) ||
                     (el.onclick ? true : false),
        });
      }
      return items;
    };
    collectShortNodes();

    // ---------- 1) 「倍速」控件 ----------
    let speed = null, speedScore = -1e9;
    for (const it of items) {
      let s = 0;
      if (it.text === '倍速') s += 60;
      else if (it.text.length <= 6 && it.text.indexOf('倍速') >= 0) s += 30;
      else if ((it.attr + '|' + it.tip).indexOf('倍速') >= 0) s += 12;
      else continue;
      if (it.clickable) s += 8;
      s -= it.text.length;
      s -= Math.min(40, it.area / 900);       // 同样命中时优先"更小的那个"（最内层）
      if (s > speedScore) { speedScore = s; speed = it; }
    }

    // ---------- 2) 清晰度按钮 = 倍速**左边**那个可点元素 ----------
    const TIER = ['超清', '高清', '标清', '智能'];
    const isTierText = (t) => TIER.indexOf(t) >= 0;
    let opener = null, how = '';
    if (speed) {
      const par = speed.el.parentElement;
      if (par && par.children) {
        let best = null, bestGap = 1e9;
        for (const sib of Array.from(par.children)) {
          if (sib === speed.el) continue;
          let r = null;
          try { r = sib.getBoundingClientRect(); } catch (e) { continue; }
          if (!r || r.width < 2 || r.height < 2) continue;
          if (!visible(sib)) continue;
          if (Math.round(r.left) >= Math.round(speed.r.left)) continue;   // 必须在倍速**左边**
          const gap = Math.round(speed.r.left) - Math.round(r.right >= 0 ? r.right : (r.left + r.width));
          const t = textOf(sib);
          if (!t || t.length > 8) continue;
          const at = attrText(sib);
          if (/分享|收藏|评论|点赞|举报|取消关注|删除|拉黑|屏蔽|投诉|清屏|连播|全屏/.test(t)) continue;
          if (gap < bestGap) { best = sib; bestGap = gap; }
        }
        if (best) { opener = best; how = 'left-of-speed(sibling)'; }
        else {
          // 兄弟里没直接的 → 在倍速所在容器里找"倍速左边最近的可点元素"
          let cand = null, gap2 = 1e9;
          for (const it of items) {
            if (it.el === speed.el) continue;
            if (!it.clickable && !isTierText(it.text)) continue;
            if (Math.round(it.r.left) >= Math.round(speed.r.left)) continue;
            if (it.r.top < speed.r.top - 40 || it.r.top > speed.r.top + 40) continue;
            const g = Math.round(speed.r.left) - Math.round(it.r.left + it.r.w);
            if (g < 0 || g > 220) continue;
            if (g < gap2) { cand = it.el; gap2 = g; }
          }
          if (cand) { opener = cand; how = 'nearest-left-of-speed'; }
        }
      }
    }
    if (!opener) {
      // 退回：文案正好是档位词（智能 / 标清 / 高清 / 超清）的按钮，优先最靠下那条控制栏
      let best = null, bestScore = -1e9;
      for (const it of items) {
        if (!isTierText(it.text)) continue;
        let s = 20;
        if (it.clickable) s += 10;
        if (/quality|clarity|definition|bitrate|sharp/i.test(it.attr)) s += 40;
        s -= Math.min(30, it.area / 1200);
        s += Math.min(20, it.r.top / 60);      // 越靠下越像控制栏
        if (s > bestScore) { bestScore = s; best = it; }
      }
      if (best) { opener = best.el; how = 'tier-text'; }
    }
    if (opener) {
      out.hasOpener = true;
      out.openerText = textOf(opener);
      out.how = how;
      out.openerRect = rectOf(opener);
    }

    // ---------- 3) 菜单项 / 已经露出来的档位项 ----------
    const isQualityWord = (t) => {
      if (!t || t.length > 14) return false;
      if (/清晰度|画质|分辨率/.test(t)) return true;
      if (/(超清|高清|标清)/.test(t)) return true;
      if (/^(智能|自动)$/.test(t)) return true;
      if (/(2K|4K|1080P?|720P?|540P?|480P?|360P?)/.test(t)) return true;
      return false;
    };
    // 一段文案里出现几个"档位词"——用来排除**整个浮层容器**（它把 5 个档位拼在一起）
    const tierCount = (t) => {
      let n = 0;
      for (const w of ['超清', '高清', '标清', '智能', '自动']) { if (t.indexOf(w) >= 0) n += 1; }
      const res = t.match(/(2K|4K|1080P?|720P?|540P?|480P?|360P?)/g);
      return n + (res ? res.length : 0);
    };
    let menuItems = [];
    const collectItems = () => {
      // 重新收集一次"菜单里的档位项"（点开浮层之后必须重收，否则拿到的是旧 DOM）
      menuItems = [];
      for (const it of items) {
        if (opener && it.el === opener) continue;
        const at = it.attr + '|' + it.tip;
        if (!isQualityWord(it.text) && !/清晰度|画质|分辨率|clarity|quality|definition/i.test(at)) continue;
        if (tierCount(it.text) > 2) continue;    // 这是"把好几个档位拼在一起"的容器，不是菜单项
        it.selected = (at.indexOf('SELECTED') >= 0) || (at.indexOf('ACTIVE') >= 0) || (at.indexOf('CURRENT') >= 0);
        it.selected = it.selected || /selected|active|current|checked/i.test(it.attr);
        menuItems.push(it);
      }
      const menuWords = [];
      for (const it of menuItems) {
        if (menuWords.indexOf(it.text) < 0 && menuWords.length < 24) menuWords.push(it.text);
      }
      out.words = menuWords;
      out.menuCandidates = menuItems.length;
      out.samples = menuItems.slice(0, 12).map((it) => ({
        text: it.text, left: it.r.left, top: it.r.top, w: it.r.w, h: it.r.h,
        selected: Boolean(it.selected), cls: (it.attr || '').slice(0, 50),
      }));
      // 菜单开着 = 至少有两个不同档位词（横排控制栏里只会有 1 个"当前档位"）
      const tierHits = menuItems.filter((it) => /(超清|高清|标清)/.test(it.text) ||
                                               /^(智能|自动)$/.test(it.text)).length;
      out.menu = tierHits >= 2;
      return menuItems;
    };
    collectItems();

    const pickTier = (tier) => {
      const isBiao = (tier === '标清');
      const wantRe = isBiao ? /标清/ : /高清/;
      const badRe = isBiao ? /(高清|超清|1080|2K|4K)/ : /(标清|超清|1080|2K|4K)/;
      let best = null, bestScore = -1e9;
      for (const it of menuItems) {
        const t = it.text;
        if (!wantRe.test(t)) continue;
        if (badRe.test(t)) continue;
        if (tierCount(t) > 2) continue;              // 容器不算
        let s = 10;
        if (isBiao && /540/.test(t)) s += 60;        // ★ 第一优先：标清 540P
        if (!isBiao && /720/.test(t)) s += 60;       // ★ 第二优先：高清 720P
        if (isBiao && /标清/.test(t)) s += 20;
        if (!isBiao && /高清/.test(t)) s += 20;
        if (it.selected) s -= 25;                    // 已经是当前档位 → 尽量不点
        if (/清晰度|画质|分辨率/.test(t)) s -= 40;    // 那是入口按钮，不是档位项
        s -= Math.min(20, it.area / 1500);
        if (s > bestScore) { bestScore = s; best = it; }
      }
      return best;
    };

    if (action === 'scan') {
      out.ok = true;
      return out;
    }
    if (action === 'close') {
      try { document.body.click(); } catch (e) {}
      out.ok = true;
      out.menu = false;
      return out;
    }
    if (action === 'open') {
      if (out.menu) { out.ok = true; return out; }             // 已经开着
      if (!opener) { return out; }                             // 找不到按钮 → 调用方只记日志
      out.ok = doClick(opener);
      collectItems();                                          // 点开后重收一遍（浮层已经渲染）
      return out;
    }
    if (action === 'click') {
      // ① 菜单没开就先点开按钮，然后**重新收集**菜单项（同一趟就能选到，不用等下一次调用）
      if (!out.menu && opener) {
        doClick(opener);
        collectShortNodes();     // ★ 浮层里的菜单项是**刚渲染出来**的，必须重收
        collectItems();
      }
      let hit = pickTier(want);
      if (!hit && !out.menu && opener) {
        // 浮层还没出来 → 再点一次（有些页面第一次点击只是拿焦点），重收后再选
        doClick(opener);
        collectShortNodes();
        collectItems();
        hit = pickTier(want);
      }
      if (!hit) { out.ok = true; out.clicked = false; return out; }
      out.text = hit.text;
      out.raw = rawOf(hit.el);
      out.clicked = doClick(hit.el);
      out.ok = out.clicked;
      return out;
    }
    out.ok = true;
    return out;
  } catch (e) {
    out.error = String(e);
    return out;
  }
}
"""

