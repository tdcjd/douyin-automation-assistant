"""可中断等待：把「阻塞式等待」切成 200~300 毫秒的小片，每片检查一次停止令牌。

为什么需要它（v1.5.0）：
    Playwright 的 wait_for_* / click / goto 都是**阻塞调用**，一旦进去，
    stop_token.check() 就没机会执行 —— 表现出来就是用户说的
    「点了停止运行却卡在那里停不下来」。

    v1.5.0 起分两道防线：
      1) 所有**长等待**都走这里（分片轮询，每片 0.2~0.3 秒 check 一次停止）；
      2) 真正卡在阻塞调用里的线程，由 control.StopToken 的「强制停止看门狗」兜底
         （关浏览器上下文 → 按 profile 精确杀 Chrome 进程）。
"""

from __future__ import annotations

import time

# 分片长度：0.25 秒（用户要求 0.2~0.3 秒之间）
SLICE = 0.25


def sleep_interruptible(seconds: float, stop_token=None, step: float = SLICE) -> None:
    """分片睡眠：每片 0.2~0.3 秒，随时响应「停止运行」。"""
    if stop_token is not None:
        stop_token.check()
    left = float(seconds or 0.0)
    if left <= 0:
        return
    step = max(0.05, float(step))
    end = time.time() + left
    while True:
        remain = end - time.time()
        if remain <= 0:
            return
        time.sleep(min(step, remain))
        if stop_token is not None:
            stop_token.check()


def wait_for_interruptible(
    page,
    target,
    timeout: int = 15000,
    stop_token=None,
    step: float = SLICE,
    label: str = "",
    state: str = "visible",
) -> bool:
    """可中断地等一个元素 / 等一个条件，返回是否等到。

    target 可以是：
        字符串      CSS 选择器（内部 page.locator(sel).first）
        Locator    直接 .wait_for()
        可调用对象  每次轮询调用一次，返回真值就算等到（可抛异常，按"还没好"处理）

    内部永远是「≤250 毫秒一片」的轮询：每一片结束都 check 一次停止令牌，
    所以点「停止运行」最多 0.25 秒就会抛 RunAborted 退出等待。
    """
    ok, _ = wait_for_interruptible_why(
        page, target, timeout=timeout, stop_token=stop_token, step=step, label=label, state=state
    )
    return ok


def wait_for_interruptible_why(
    page,
    target,
    timeout: int = 15000,
    stop_token=None,
    step: float = SLICE,
    label: str = "",
    state: str = "visible",
) -> tuple[bool, str]:
    """同上，但多返回一句"为什么"（超时 / 函数返回假值），方便写进日志。"""
    deadline = time.time() + max(0, int(timeout)) / 1000.0
    step = max(0.05, float(step))
    last_error = ""
    while True:
        if stop_token is not None:
            stop_token.check()
        remain = deadline - time.time()
        if remain <= 0:
            return False, f"等待超时（{timeout} 毫秒，{label or '未命名条件'}）"
        slice_ms = max(30, min(int(step * 1000), int(remain * 1000)))
        try:
            if callable(target):
                if target():
                    return True, "条件已满足"
            else:
                loc = target if hasattr(target, "wait_for") else page.locator(target).first
                loc.wait_for(state=state, timeout=slice_ms)
                return True, "元素已出现"
        except Exception as exc:  # noqa: BLE001 - 没等到就下一片
            last_error = str(exc).splitlines()[0][:120] if str(exc) else ""
        if stop_token is not None:
            stop_token.check()
        # 分片睡眠（受停止令牌控制）
        sleep_interruptible(min(step, max(0.0, deadline - time.time())), stop_token, step=step)
    # 不可达
    return False, last_error or "等待失败"


def page_sleep(page, seconds: float, stop_token=None, step: float = SLICE) -> None:
    """page.wait_for_timeout 的可中断替代品。

    用 page.wait_for_timeout 睡 3 秒时，点停止是**看不见**的（阻塞在 Playwright 里）；
    换成"每 0.25 秒返回一次 Python"就能随时中断。
    """
    if page is None:
        sleep_interruptible(seconds, stop_token, step=step)
        return
    total = max(0.0, float(seconds or 0.0))
    if total <= 0:
        return
    end = time.time() + total
    while True:
        if stop_token is not None:
            stop_token.check()
        remain = end - time.time()
        if remain <= 0:
            return
        chunk = min(step, remain)
        try:
            page.wait_for_timeout(int(chunk * 1000))
        except Exception:
            # 页面/上下文被强制关闭 → 直接按"停止"处理（由外层收尾）
            if stop_token is not None:
                stop_token.check()
            raise
