"""统一的异常类型。

为什么单独放一个文件、而不是塞进 feed.py：

    feed.py     抛出 SearchUnavailable（搜索页 502，刷新 3 次还是打不开）
    runner.py   原样透传（不能像普通异常那样被"运行出错 → 退出码 1"吞掉）
    control.py  捕获 → 重跑一次 → 还是失败就给账号打「搜索不可用」标记

这三个模块如果都 import feed 来拿异常类型，很容易绕出循环引用；
放这里谁都能 import，而且本文件**不依赖任何模块**。
"""

from __future__ import annotations

#: Playwright 在"页面 / 上下文 / 浏览器已经关掉"时抛的异常文案特征。
#: （用户报的现象就是这个字符串被每秒写进日志：
#:   `eval_js 求值异常：Target page, context or browser has been closed`）
TARGET_CLOSED_MARKERS: tuple[str, ...] = (
    "target page, context or browser has been closed",
    "target closed",
    "browser has been closed",
    "browser closed",
    "context has been closed",
    "page has been closed",
    "session closed",
    "connection closed",
    "target page, context or browser has been closed.",
)


def is_target_closed_error(exc_or_text: object) -> bool:
    """这段异常/文案是不是"页面/上下文/浏览器已经关闭"？

    ★ 用途（v1.0.11）：`eval_js` 靠它把"页面没了"和"页面报错"分开 ——
      前者**不打印 DEBUG**（否则就是用户看到的每秒刷屏），而是抛 `PageGone`
      让上层走"重新打开浏览器"的恢复逻辑。
    """
    text = ""
    if isinstance(exc_or_text, BaseException):
        text = f"{type(exc_or_text).__name__}: {exc_or_text}"
    else:
        text = str(exc_or_text or "")
    low = text.lower()
    if not low:
        return False
    return any(m in low for m in TARGET_CLOSED_MARKERS)


class PageGone(Exception):
    """★ v1.0.11：页面 / 上下文 / 浏览器**已经关闭**（可能是外部关的，也可能是我们自己关的）。

    为什么单独一个异常类型（用户报的问题）：
        老的 `eval_js` 把**任何**异常都吞掉、只记一行 DEBUG 然后返回 None。
        页面一被关掉，长循环里每个求值点都各记一行 DEBUG
        （用户截图：`eval_js 求值异常：Target page, context or browser has been closed` 每秒一条），
        而且循环**继续在死页面上跑**，永远不自愈。

    新语义：
        · `selectors.eval_js()` 发现"页面已关闭"（判定**优先于**求值）
          或求值抛了"已关闭"类异常 → **不打印 DEBUG**，抛本异常；
        · 长循环（new_works / monitor / browse / runner 的作品循环）捕到它 →
          记**一条** WARNING → **有界地重新打开浏览器**（最多 3 次）→ 成功就继续当前模式
          （已处理状态 / 轮次 / 剩余时间全部保留）；失败就干净结束该模式。
    """

    def __init__(self, reason: str = "", where: str = "") -> None:
        self.reason = str(reason or "")
        self.where = str(where or "")
        super().__init__(self.reason or "页面/上下文/浏览器已关闭")

    def __str__(self) -> str:
        base = self.reason or "页面/上下文/浏览器已关闭"
        if self.where and self.where not in base:
            base = f"{base}（{self.where}）"
        return base


class SearchUnavailable(Exception):
    """搜索抖音号时被 502（网关错误）挡住：刷新 3 次仍然打不开搜索页 / 扫不到目标。

    ★ 和「普通没搜到用户」是两回事：
        · 普通没搜到  → open_target_profile 返回 ("", "")，走原来的兜底流程；
        · 502 打不开  → 抛这个异常，由 control 层决定"重跑一次 / 标记账号"。
    """

    def __init__(self, reason: str = "", query: str = "", refreshes: int = 0) -> None:
        self.reason = str(reason or "")
        self.query = str(query or "")
        self.refreshes = int(refreshes or 0)
        super().__init__(self.reason or "搜索不可用（502 Bad Gateway）")

    def __str__(self) -> str:
        base = self.reason or "搜索不可用（502 Bad Gateway）"
        if self.query and self.query not in base:
            base = f"{base}（目标：{self.query}）"
        return base


#: ★ v1.0.15（任务 D①）：用户点名要看到的措辞（日志/报告里逐字核对用）
ENV_INTERRUPT_TEXT = "环境中断（页面被外部关闭）"


class EnvironmentInterrupted(Exception):
    """★ v1.0.15（任务 D①）：**环境中断** —— 搜索/进主页时页面被**外部**关掉了。

    用户报的现象（智能体分析截图里最主要的那条）：
        `close_by=user_or_external`（外部关闭，不是本程序关的）→ 点「综合」出错：页面已关闭
        → 搜索页已关闭 → 切换标签重试出错 → 报"没找到任何用户" → 跳过
        —— 但该目标**其实存在**，前一次搜索就找到了。

    口径（写死）：
        · 外部关闭导致的失败**不能算"没搜到用户"**；
        · 先**重新开页面 → 重新搜索**（有界重试 2 次）；
        · 仍然失败 → 记 **`环境中断（页面被外部关闭）`**（不是"没找到用户"），
          并且**该目标不算"已完成"**（下一轮/补做时可以重试）。
    """

    def __init__(self, reason: str = "", query: str = "", attempts: int = 0) -> None:
        self.reason = str(reason or ENV_INTERRUPT_TEXT)
        self.query = str(query or "")
        self.attempts = int(attempts or 0)
        super().__init__(self.reason)

    def __str__(self) -> str:
        base = f"{ENV_INTERRUPT_TEXT}：{self.reason}" if self.reason else ENV_INTERRUPT_TEXT
        if self.query and self.query not in base:
            base = f"{base}（目标：{self.query}）"
        if self.attempts:
            base = f"{base}｜已重新开页面重试 {self.attempts} 次"
        return base


__all__ = [
    "ENV_INTERRUPT_TEXT",
    "TARGET_CLOSED_MARKERS",
    "EnvironmentInterrupted",
    "PageGone",
    "SearchUnavailable",
    "is_target_closed_error",
]
