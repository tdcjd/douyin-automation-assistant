"""拟人化操作：随机延迟、带缓动的鼠标移动、逐字输入。

目的不是「骗过」谁，而是让节奏接近真人 —— 又稳又不至于快得离谱。
"""

from __future__ import annotations

import random
import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover
    from playwright.sync_api import Locator, Page

    from .config import DelaysConfig


class Humanizer:
    def __init__(self, delays: "DelaysConfig", logger=None, rng: random.Random | None = None, stop_token=None):
        self.cfg = delays
        self.log = logger
        self.rng = rng or random.Random()
        # 网页端「停止运行」用：每个 sleep / 每步操作前都会 check 一下
        self.stop_token = stop_token

    # ---------- 停止检查 ----------
    def check_stop(self) -> None:
        if self.stop_token is not None:
            self.stop_token.check()

    # ---------- 停顿 ----------
    def sleep(self, low: float, high: float) -> None:
        """可中断的等待：切成 0.2 秒的小段，随时响应「停止运行」。"""
        self.check_stop()
        total = self.rng.uniform(low, high) if high > low else max(low, 0.0)
        if total <= 0:
            return
        end = time.time() + total
        while True:
            remain = end - time.time()
            if remain <= 0:
                break
            time.sleep(min(0.2, remain))
            self.check_stop()

    def pause(self) -> None:
        """每次小动作之后的常规停顿。"""
        self.sleep(self.cfg.action_min, self.cfg.action_max)
        if self.rng.random() < float(self.cfg.long_pause_chance):
            if self.log:
                self.log.debug("来一次长停顿…")
            self.sleep(self.cfg.long_pause_min, self.cfg.long_pause_max)

    def tick(self, low: float = 0.2, high: float = 0.6) -> None:
        self.sleep(low, high)

    # ---------- 鼠标 ----------
    def click(self, page: "Page", locator: "Locator", label: str = "", timeout: int = 15000) -> None:
        self.check_stop()
        # ★ v1.5.0：原来是 locator.wait_for(timeout=15000) —— 一卡就是 15 秒，
        #   点「停止运行」也踢不出来。现在改成 0.25 秒分片轮询，随时可中断。
        from .interrupt import wait_for_interruptible

        if not wait_for_interruptible(
            page, locator, timeout=timeout, stop_token=self.stop_token, label=label or "元素"
        ):
            # 抛 Playwright 自己的 TimeoutError，保持和老版本一致的异常类型
            from playwright.sync_api import TimeoutError as PWTimeout

            raise PWTimeout(f"等不到元素（{timeout} 毫秒）：{label or '未命名'}")
        box = locator.bounding_box()
        if box and box.get("width") and box.get("height"):
            # 点元素内部的随机一点，而不是正中心
            x = box["x"] + box["width"] * self.rng.uniform(0.32, 0.68)
            y = box["y"] + box["height"] * self.rng.uniform(0.32, 0.68)
            page.mouse.move(x, y, steps=self.rng.randint(8, 22))
            self.tick(0.10, 0.30)
            page.mouse.click(x, y)
        else:  # 兜底：元素没有可见盒子（少见）
            locator.click(timeout=timeout)
        if label and self.log:
            self.log.debug("已点击: %s", label)

    def move_away(self, page: "Page") -> None:
        """把鼠标挪开，避免悬浮层挡住后面的元素。"""
        try:
            vp = page.viewport_size or {"width": 1440, "height": 900}
            page.mouse.move(
                self.rng.randint(40, max(60, vp["width"] // 3)),
                self.rng.randint(40, max(60, vp["height"] // 3)),
                steps=self.rng.randint(6, 14),
            )
        except Exception:  # noqa: BLE001 - 挪鼠标失败无所谓
            pass

    # ---------- 键盘 ----------
    def type_text(self, page: "Page", locator: "Locator", text: str) -> None:
        self.check_stop()
        locator.click()
        for ch in text:
            page.keyboard.type(ch)
            time.sleep(self.rng.uniform(float(self.cfg.typing_min), float(self.cfg.typing_max)))
            self.check_stop()
