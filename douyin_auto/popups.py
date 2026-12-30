"""通用「弹窗自动关闭」工具（★ v1.5.2）。

用户原话：点大厅左侧「推荐」时、浏览过程中，抖音会弹一个提示框/浮层，
必须点「我知道了」才能继续 → "点击一下我知道了就行"。

做法（为什么不用 Playwright 的 get_by_text 逐个试）：
    抖音的浮层是**动态插入**的，class 名还带哈希（`_3Gq0Lk`），写死选择器必失效。
    所以这里用一段 JS 一次性把页面上**看起来像弹窗按钮**的元素扫出来，
    把「文案 + 坐标 + 是否在弹窗里」交回 Python，由 Python 用白名单做**决策**：

        1. 文案归一化（去空白、去首尾标点）后**完全等于**白名单里的词 → 命中；
        2. 前缀命中（"我知道了，下次再说"）只允许尾巴是标点/语气词（≤4 字），
           优先级排在完全命中之后 —— 免得把「取消关注」这类按钮当成「取消」；
        3. 「取消 / 关闭」这两种**谨慎词**：必须在弹窗/遮罩里、必须是可点的
           button/a[role=button]、且尺寸像按钮（≥28×28），否则直接放弃；
        4. 「取消关注 / 取消点赞 / 删除 / 举报 / 退出登录」等**永不点击**；
        5. 多个候选同时存在时：完全命中 > 前缀命中 → 白名单顺序 → 在弹窗内 > 不在
           → 面积大的优先（通常是主按钮）。

安全底线：
    · 找不到弹窗 → **完全静默**返回（不打日志、不报错、不动页面）；
    · 整段最多 2 秒（MAX_TOTAL_SECONDS），点完就走，绝不影响后续流程；
    · 全程可中断（每轮 check 一次 stop_token，点「停止运行」立刻抛 RunAborted）。
"""

from __future__ import annotations

import time
from datetime import datetime
from pathlib import Path

from . import selectors as _selectors

#: 按钮文案白名单，**顺序 = 优先级**（越靠前越优先点）
POPUP_TEXTS: tuple[str, ...] = (
    "我知道了",
    "知道了",
    "我知道啦",
    "知道了。",
    "确定",
    "好的",
    "好",
    "关闭",
    "我知道了~",
    "不再提示",
    "以后再说",
    "跳过",
    "取消",
)

#: 「谨慎词」：只有在明确是弹窗里的关闭按钮时才点（见 _match 的规则 3）
RISKY_TEXTS: tuple[str, ...] = ("取消", "关闭")

#: 永不点击的文案（防误伤：这些按钮点下去是"取消关注/取消点赞"之类的破坏性动作）
NEVER_TEXTS: tuple[str, ...] = (
    "取消关注",
    "取消点赞",
    "取消收藏",
    "删除",
    "清空",
    "举报",
    "拉黑",
    "退出登录",
    "退出",
    "卸载",
    "关闭窗口并退出",
)

#: 整段最多花多少秒（用户要求 ≤2 秒）
MAX_TOTAL_SECONDS = 2.0
#: 一轮最多关几个（抖音偶尔叠两层：引导层 + 提示层）
MAX_ROUNDS = 3
#: 点一个按钮最多等多久（毫秒）
CLICK_TIMEOUT_MS = 800
#: 文案长度上限（超过这个长度的元素不可能是弹窗按钮）
MAX_TEXT_LEN = 16

#: 归一化时要去掉的标点（首尾）
_STRIP_CHARS = " \t\r\n。．.~～!！?？、,，;；:：·…—-_\"'“”‘’（）()【】[]<>《》"
#: 前缀匹配时允许出现在尾巴上的"语气词"（"我知道了哦"这种；最多 2 个字）
_TAIL_CHARS = "哦噢喔呀啦吧呢嘛哈嘞~～!！。.… "


def _normalize(text: str) -> str:
    """文案归一化：抹掉所有空白 + 去掉首尾标点（大小写也统一成小写）。"""
    s = "".join(str(text or "").split())
    return s.strip(_STRIP_CHARS).lower()


def _normalized_whitelist() -> list[tuple[str, int]]:
    """归一化后的白名单 + 原始优先级（小的优先）。"""
    out: list[tuple[str, int]] = []
    for i, w in enumerate(POPUP_TEXTS):
        n = _normalize(w)
        if n and all(n != x[0] for x in out):
            out.append((n, i))
    return out


_NORM_WHITELIST = _normalized_whitelist()
_NORM_NEVER = tuple(_normalize(t) for t in NEVER_TEXTS)
_NORM_RISKY = tuple(_normalize(t) for t in RISKY_TEXTS)


def match_text(text: str) -> tuple[float, str] | None:
    """判断一个按钮文案是否命中白名单。

    返回 (rank, 命中的白名单词)；没命中返回 None。rank 越小越优先：
        完全命中 → 白名单下标（0,1,2…）
        前缀命中 → 白名单下标 + 0.5（永远排在完全命中之后）

    容错范围**故意收得很紧**（用户要求的是"大小写/空格容错"）：
        · 空格、换行、首尾标点、大小写 → 都能对上；
        · 尾巴只允许 ≤2 个语气词（"我知道了哦"）；
        · "我知道了，下次再说" / "取消关注" 这种**不认** —— 宁可不点，也不能点错。
    """
    s = _normalize(text)
    if not s or len(s) > MAX_TEXT_LEN:
        return None
    if s in _NORM_NEVER:
        return None
    for word, prio in _NORM_WHITELIST:
        if s == word:
            return (float(prio), word)
    for word, prio in _NORM_WHITELIST:
        if s.startswith(word) and len(s) > len(word):
            tail = s[len(word):]
            if len(tail) <= 2 and all(ch in _TAIL_CHARS for ch in tail):
                return (prio + 0.5, word)
    return None


def _is_risky(word: str) -> bool:
    return _normalize(word) in _NORM_RISKY


def _too_long(text: str) -> bool:
    return len(_normalize(text)) > MAX_TEXT_LEN


def choose_candidate(candidates: list[dict]) -> dict | None:
    """从候选里挑出**唯一**要点的那个（★ 决策规则见模块开头）。

    返回被挑中的候选（多余字段：matched=命中的白名单词, rank=优先级）；
    一个都不符合就返回 None（调用方保持静默）。
    """
    scored: list[tuple[float, int, int, int, dict]] = []
    for c in candidates or []:
        if not isinstance(c, dict):
            continue
        text = str(c.get("text") or "")
        if not text or _too_long(text):
            continue
        hit = match_text(text)
        if hit is None:
            continue
        rank, word = hit
        if _is_risky(word):
            # 谨慎词：只能在"明确是弹窗里的关闭按钮"时点
            if not c.get("in_modal"):
                continue
            if not c.get("clickable", True):
                continue
            try:
                w, h = int(c.get("w") or 0), int(c.get("h") or 0)
            except (TypeError, ValueError):
                continue
            if w * h < 784:      # 28×28：比这还小就不是按钮，是图标/角标
                continue
        item = dict(c)
        item["matched"] = word
        item["rank"] = rank
        scored.append(
            (
                rank,
                0 if c.get("in_modal") else 1,
                -int(c.get("w") or 0) * int(c.get("h") or 0),
                len(scored),
                item,
            )
        )
    if not scored:
        return None
    scored.sort(key=lambda t: (t[0], t[1], t[2], t[3]))
    return scored[0][4]


#: 扫描页面上的"弹窗按钮候选"（只收集信息，不做判断 —— 判断在 Python 里，方便单测）
#:
#: ★ v1.5.2 真机教训：一开始是"整页扫前 700 个元素"，结果**一个都扫不到** ——
#:   抖音的提示层是**动态插到 <body> 末尾**的（还在 700 个之后），而页面本身有上万个节点，
#:   按文档顺序从头扫永远扫不到它。现在改成三级：
#:   ① 先扫弹窗/遮罩容器（[role=dialog] / [class*=modal|popup|mask|overlay|guide|confirm]…）里的按钮；
#:   ② 再扫整页的真按钮 / 链接（button、[role=button]、a）；
#:   ③ 最后**从后往前**兜底扫 div/span/p 的叶子节点（后插进来的浮层优先，且限额做贵检查）。
LIST_POPUP_BUTTONS_JS = r"""
() => {
  const MAX_TEXT = 16;
  const MAX_OUT = 80;
  const MAX_EXPENSIVE = 1200;
  const out = [];
  const seen = new Set();
  let expensive = 0;

  const consider = (el) => {
    if (!el || seen.has(el)) return;
    seen.add(el);
    if (out.length >= MAX_OUT) return;
    if (el.childElementCount > 3) return;
    let raw = '';
    try { raw = (el.textContent || '').replace(/\s+/g, ' ').trim(); } catch (e) { return; }
    if (!raw || raw.length > MAX_TEXT) return;
    if (expensive >= MAX_EXPENSIVE) return;
    expensive++;
    let cs;
    try { cs = getComputedStyle(el); } catch (e) { return; }
    if (!cs || cs.display === 'none' || cs.visibility === 'hidden') return;
    if (cs.opacity !== '' && Number(cs.opacity) === 0) return;
    const r = el.getBoundingClientRect();
    if (r.width < 24 || r.height < 14) return;
    const vh = window.innerHeight || 0;
    if (r.bottom < 0 || r.top > vh + 20) return;      // 必须在可视区域内
    const tag = (el.tagName || '').toLowerCase();
    const role = (el.getAttribute('role') || '').toLowerCase();
    if (role === 'checkbox' || role === 'radio' || tag === 'input') return;
    const cls = (((typeof el.className === 'string') ? el.className : '') + ' ' + (el.id || '')).slice(0, 120);
    const clickable = (tag === 'button' || tag === 'a' || role === 'button'
                       || cs.cursor === 'pointer' || /btn|button|confirm|primary|submit|ok/i.test(cls));
    if (!clickable) return;
    if (el.disabled === true || el.getAttribute('aria-disabled') === 'true') return;
    let inModal = false, node = el;
    for (let i = 0; i < 10 && node && node !== document.body; i++, node = node.parentElement) {
      const nrole = (node.getAttribute && (node.getAttribute('role') || '')) || '';
      const nid = (((typeof node.className === 'string') ? node.className : '') + ' ' + (node.id || ''));
      let ncs = null;
      try { ncs = getComputedStyle(node); } catch (e) { ncs = null; }
      const zfix = ncs && (ncs.position === 'fixed' || ncs.position === 'absolute')
                   && parseInt(ncs.zIndex || '0', 10) >= 30;
      if (nrole === 'dialog' || nrole === 'alertdialog' || (node.tagName || '') === 'DIALOG'
          || /modal|dialog|popup|mask|overlay|layer|guide|confirm|toast/i.test(nid) || zfix) {
        inModal = true;
        break;
      }
    }
    const idx = out.length;
    try { el.setAttribute('data-dsh-popup', String(idx)); } catch (e) { /* 标记失败就用坐标点 */ }
    out.push({
      text: raw, idx: idx, in_modal: inModal, clickable: clickable,
      x: Math.round(r.left + r.width / 2), y: Math.round(r.top + r.height / 2),
      w: Math.round(r.width), h: Math.round(r.height), tag: tag,
    });
  };

  // ① 弹窗 / 遮罩容器优先（抖音的提示层都在这种容器里）
  const CONTAINER_SEL = '[role="dialog"],[role="alertdialog"],dialog,'
    + '[class*="modal"],[class*="dialog"],[class*="popup"],[class*="mask"],'
    + '[class*="overlay"],[class*="guide"],[class*="confirm"],[class*="toast"],[id*="modal"],[id*="popup"]';
  try {
    for (const c of document.querySelectorAll(CONTAINER_SEL)) {
      for (const el of c.querySelectorAll('button,[role="button"],a,span,div,p')) {
        consider(el);
        if (out.length >= MAX_OUT) break;
      }
      if (out.length >= MAX_OUT) break;
    }
  } catch (e) { /* 容器扫描失败不影响后面 */ }

  // ② 整页的真按钮 / 链接（便宜且覆盖广）
  if (out.length < MAX_OUT) {
    for (const el of document.querySelectorAll('button,[role="button"],a')) {
      consider(el);
      if (out.length >= MAX_OUT) break;
    }
  }

  // ③ 从后往前兜底扫叶子文本节点（后插进来的浮层在最末尾）
  if (out.length < MAX_OUT) {
    const leaves = document.querySelectorAll('div,span,p');
    let budget = 1200;
    for (let i = leaves.length - 1; i >= 0 && budget > 0; i--) {
      const el = leaves[i];
      if (el.childElementCount !== 0) continue;
      budget--;
      consider(el);
      if (out.length >= MAX_OUT) break;
    }
  }
  return out;
}
"""

#: 清理扫描时打的临时标记
CLEAR_MARK_JS = r"""
() => {
  try {
    document.querySelectorAll('[data-dsh-popup]').forEach((e) => e.removeAttribute('data-dsh-popup'));
  } catch (e) {}
  return true;
}
"""


def _abort_and_reraise(exc: BaseException) -> None:
    """RunAborted 必须原样抛出去（点「停止运行」要能秒停），其它异常吞掉。"""
    if type(exc).__name__ == "RunAborted":
        raise exc


def _check(stop_token) -> None:
    if stop_token is not None:
        stop_token.check()


def _screenshot(page, logger, screenshot_dir, tag: str = "") -> str:
    """按需截图到 debug/popup-<时间>.png（失败就算了，绝不影响流程）。"""
    if not screenshot_dir:
        return ""
    try:
        d = Path(screenshot_dir)
        d.mkdir(parents=True, exist_ok=True)
        name = f"popup-{datetime.now():%Y%m%d-%H%M%S}"
        if tag:
            name += f"-{tag}"
        path = d / f"{name}.png"
        n = 1
        while path.exists():          # 同一秒关了两个弹窗也不互相覆盖
            path = d / f"{name}-{n}.png"
            n += 1
        page.screenshot(path=str(path))
        return str(path)
    except Exception as exc:  # noqa: BLE001
        _abort_and_reraise(exc)
        if logger is not None:
            try:
                logger.debug("弹窗截图失败（忽略）：%s", exc)
            except Exception:  # noqa: BLE001
                pass
        return ""


def _click(page, cand: dict, budget_ms: int) -> str:
    """点掉候选按钮：优先按扫描时打的标记点，失败就按坐标点。

    返回用掉的方式（写进日志）。点不动就抛出去，由调用方静默收场。
    """
    ms = max(120, min(int(budget_ms), CLICK_TIMEOUT_MS))
    idx = cand.get("idx")
    if isinstance(idx, int):
        try:
            loc = page.locator(f'[data-dsh-popup="{idx}"]').first
            loc.click(timeout=ms)
            return "标记点击"
        except Exception as exc:  # noqa: BLE001
            _abort_and_reraise(exc)
    x, y = int(cand.get("x") or 0), int(cand.get("y") or 0)
    try:
        page.mouse.click(x, y)
        return "坐标点击"
    except Exception as exc:  # noqa: BLE001
        _abort_and_reraise(exc)
        raise


def dismiss_popups(
    page,
    logger,
    stop_token=None,
    humanizer=None,
    screenshot_dir=None,
    tag: str = "",
) -> int:
    """扫描并关掉抖音弹出的提示框/浮层，返回**关掉了几个**。

    参数
        page           : Playwright 页面
        logger         : 日志器（命中时打 `已关闭弹窗：「我知道了」…`）
        stop_token     : 停止令牌（可中断；点「停止运行」立刻抛 RunAborted）
        humanizer      : 可选，Humanizer（用它的小停顿让节奏更像真人）
        screenshot_dir : 给了就截图到 <dir>/popup-<时间>.png
        tag            : 截图文件名后缀（并行多账号时区分用）

    行为
        · 没找到弹窗 → **静默返回 0**（不写日志、不报错）；
        · 命中 → 点掉 + 打日志 + 按需截图，然后**再看一轮**（可能还叠着别的层）；
        · 整段最多 MAX_TOTAL_SECONDS（2 秒），无论如何都返回，不影响后续流程。
    """
    closed = 0
    clicked: set[tuple] = set()
    deadline = time.time() + MAX_TOTAL_SECONDS
    _check(stop_token)
    for _round in range(MAX_ROUNDS):
        left = deadline - time.time()
        if left <= 0.05:
            break
        try:
            cands = _selectors.eval_js(page, LIST_POPUP_BUTTONS_JS, logger=logger)
        except Exception as exc:  # noqa: BLE001 - 页面没加载完/被关掉：静默收场
            _abort_and_reraise(exc)
            return closed
        if not isinstance(cands, list):
            return closed
        # 同一个按钮（文案+坐标）本次只点一次：免得"不再提示"这种勾选框被反复点
        fresh = [
            c for c in cands
            if isinstance(c, dict)
            and (str(c.get("text") or ""), c.get("x"), c.get("y")) not in clicked
        ]
        pick = choose_candidate(fresh)
        if pick is None:
            break
        _check(stop_token)
        clicked.add((str(pick.get("text") or ""), pick.get("x"), pick.get("y")))
        try:
            how = _click(page, pick, int((deadline - time.time()) * 1000))
        except Exception as exc:  # noqa: BLE001 - 点不动就放弃，绝不抛给上层
            _abort_and_reraise(exc)
            try:
                logger.debug("弹窗按钮没点动（忽略）：%s", exc)
            except Exception:  # noqa: BLE001
                pass
            break
        closed += 1
        text = str(pick.get("text") or "").strip()
        where = "弹窗内" if pick.get("in_modal") else "页面浮层"
        if logger is not None:
            try:
                logger.info(
                    "已关闭弹窗：「%s」（位置 %s,%s｜%s｜%s）",
                    text, pick.get("x"), pick.get("y"), where, how,
                )
            except Exception:  # noqa: BLE001
                pass
        _screenshot(page, logger, screenshot_dir, tag)
        if humanizer is not None:
            try:
                humanizer.sleep(0.25, 0.6)
            except Exception as exc:  # noqa: BLE001
                _abort_and_reraise(exc)
        else:
            time.sleep(0.15)
    try:
        _selectors.eval_js(page, CLEAR_MARK_JS, logger=logger)
    except Exception as exc:  # noqa: BLE001
        _abort_and_reraise(exc)
    return closed


__all__ = [
    "POPUP_TEXTS",
    "RISKY_TEXTS",
    "NEVER_TEXTS",
    "MAX_TOTAL_SECONDS",
    "LIST_POPUP_BUTTONS_JS",
    "CLEAR_MARK_JS",
    "match_text",
    "choose_candidate",
    "dismiss_popups",
]
