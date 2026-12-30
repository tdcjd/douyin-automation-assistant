r"""★ v1.0.27：**账号心跳监视器**（在线时每 10 秒问一次服务器"我这个 token 还有效吗"）。

用户口径：
    · 某个账号正在别处使用时被改密码 → 那台电脑**立刻停止任务并弹登录窗**；
    · 服务器连不上 → 连续 3 次（30 秒）失败 → 顶部改成「离线」，**不踢下线**。

这个类只做"判断 + 回调"，**不碰 Tk、不碰任务管理器** —— 所以它能被单测直接驱动：
    mon = HeartbeatMonitor(token="t", api=fake, on_lost=..., on_offline=..., on_online=...)
    mon.tick()          # 手动打一拍（测试用）
    mon.start()         # 后台线程每 interval 秒打一拍

回调（都从**后台线程**里调，界面那边自己排队切回主线程）：
    on_lost(reason, result)      ← 401：password_changed / kicked / expired / unknown
    on_offline(streak, result)   ← 连续 max_failures 次网络失败（第 1 次转离线时调一次）
    on_online(result)            ← 从离线恢复
"""

from __future__ import annotations

import threading
import time

#: 401 的原因 → 给用户看的中文（登录窗里的提示用）
REASON_CN = {
    "password_changed": "密码已被修改",
    "kicked": "已被踢下线",
    "expired": "登录已过期",
    "unknown": "登录状态已失效",
}


def reason_text(reason: str) -> str:
    key = str(reason or "unknown")
    return REASON_CN.get(key, "登录状态已失效")


class HeartbeatMonitor:
    """在线心跳（默认 10 秒一拍；第一拍立刻打，保证登录后马上验证 token）。"""

    def __init__(self, token: str, api=None, interval: float = 10.0, max_failures: int = 3,
                 on_lost=None, on_offline=None, on_online=None, logger=None,
                 immediate: bool = True, name: str = "dsh-account-heartbeat") -> None:
        self.token = str(token or "")
        if api is None:
            from . import accounts_api as api  # noqa: PLC0415
        self.api = api
        self.interval = float(interval)
        self.max_failures = max(1, int(max_failures))
        self.on_lost = on_lost
        self.on_offline = on_offline
        self.on_online = on_online
        self.log = logger
        self.immediate = bool(immediate)
        self.name = name
        self.state = "online"          # online / offline / lost / stopped
        self.lost_reason = ""
        self.ticks = 0
        self.ok_count = 0
        self.net_fail_streak = 0
        self.max_streak = 0
        self.offline_count = 0
        self.lost_count = 0
        self.last_result: dict = {}
        self.last_tick_at = ""
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._lock = threading.RLock()

    # ---------- 状态 ----------
    @property
    def alive(self) -> bool:
        """还在正常跑（没被 401 打死、没停）。"""
        return self.state in ("online", "offline") and self._thread is not None

    def is_running(self) -> bool:
        th = self._thread
        return bool(th is not None and th.is_alive())

    def status(self) -> dict:
        return {
            "state": self.state,
            "token_ok": bool(self.token),
            "interval": self.interval,
            "ticks": self.ticks,
            "ok_count": self.ok_count,
            "net_fail_streak": self.net_fail_streak,
            "max_streak": self.max_streak,
            "offline_count": self.offline_count,
            "lost_count": self.lost_count,
            "lost_reason": self.lost_reason,
            "last_tick_at": self.last_tick_at,
        }

    def _log(self, level: str, msg: str, *args) -> None:
        try:
            if self.log is not None:
                getattr(self.log, level, self.log.debug)(msg, *args)
        except Exception:  # noqa: BLE001
            pass

    def _fire(self, cb, *args) -> None:
        if cb is None:
            return
        try:
            cb(*args)
        except Exception as exc:  # noqa: BLE001
            self._log("warning", "心跳回调出错（忽略）：%s", exc)

    # ---------- 一拍 ----------
    def tick(self) -> dict:
        """问一次服务器。返回统一的结果 dict（ok/network_error/error/status/data）。"""
        with self._lock:
            if self.state in ("lost",):
                return {"ok": False, "skipped": True, "error": "already_lost"}
            token = self.token
        if not token:
            return {"ok": False, "skipped": True, "error": "no_token"}
        self.ticks += 1
        self.last_tick_at = time.strftime("%Y-%m-%d %H:%M:%S")
        try:
            res = self.api.heartbeat(token)
        except Exception as exc:  # noqa: BLE001
            res = {"ok": False, "network_error": True, "status": 0, "error": str(exc)}
        if not isinstance(res, dict):
            res = {"ok": False, "network_error": True, "status": 0, "error": "bad_result"}
        self.last_result = dict(res)

        if res.get("ok"):
            self.ok_count += 1
            self.net_fail_streak = 0
            if self.state == "offline":
                self.state = "online"
                self._log("info", "心跳恢复：服务器又能连上了 → 顶部改回「在线」")
                self._fire(self.on_online, res)
            return res

        # 401（业务性失效）→ 立刻上报（改密码/被踢/过期/未知）
        status = int(res.get("status") or 0)
        if status == 401 or (not res.get("network_error") and status >= 400):
            reason = str(res.get("error") or res.get("reason") or "unknown")
            self.state = "lost"
            self.lost_reason = reason
            self.lost_count += 1
            self._log("warning", "心跳 401：%s（%s）→ 停止任务 + 弹登录窗",
                      reason_text(reason), reason)
            self._fire(self.on_lost, reason, res)
            self.stop()
            return res

        # 网络失败（超时/连不上/服务器 5xx/429）
        self.net_fail_streak += 1
        self.max_streak = max(self.max_streak, self.net_fail_streak)
        self._log("debug", "心跳失败第 %d 次（%s）", self.net_fail_streak,
                  res.get("error") or res.get("status"))
        if self.net_fail_streak >= self.max_failures and self.state == "online":
            self.state = "offline"
            self.offline_count += 1
            self._log("warning",
                      "心跳连续 %d 次失败（约 %.0f 秒）→ 顶部改成「离线」，**不踢下线**",
                      self.net_fail_streak, self.net_fail_streak * self.interval)
            self._fire(self.on_offline, self.net_fail_streak, res)
        return res

    # ---------- 线程 ----------
    def start(self) -> "HeartbeatMonitor":
        if not self.token or self.state in ("lost", "stopped"):
            return self
        if self.is_running():
            return self
        self._stop_event.clear()
        self.state = "online"
        self._thread = threading.Thread(target=self._loop, name=self.name, daemon=True)
        self._thread.start()
        return self

    def _loop(self) -> None:
        """固定节拍（每 interval 秒一拍，**不漂移**）：登录后第 0 秒先打一次，
        之后严格按 10.0s / 20.0s / … 打，所以"服务器改密码 → 客户端收到 401"最坏也 < 10 秒。
        """
        try:
            if self.immediate:
                self.tick()
            next_at = time.monotonic() + self.interval
            while True:
                # 分片睡眠（0.2s 一片）：stop() 能立刻生效，也方便测试缩短 interval
                while not self._stop_event.is_set():
                    remaining = next_at - time.monotonic()
                    if remaining <= 0:
                        break
                    self._stop_event.wait(min(remaining, 0.2))
                if self._stop_event.is_set() or self.state in ("lost", "stopped"):
                    break
                self.tick()
                next_at += self.interval
                if next_at < time.monotonic():        # 落后太多（机器卡了）→ 重新对齐
                    next_at = time.monotonic() + self.interval
        except Exception as exc:  # noqa: BLE001
            self._log("warning", "心跳线程异常退出：%s", exc)
        finally:
            if self.state not in ("lost",):
                self.state = "stopped" if self.state != "offline" else "offline"

    def stop(self, wait: float = 0.0) -> bool:
        """停掉心跳线程（幂等）。`wait>0` 时最多等这么多秒。"""
        self._stop_event.set()
        th = self._thread
        if th is not None and wait > 0 and th.is_alive() and \
                threading.current_thread() is not th:
            th.join(timeout=float(wait))
        if self.state not in ("lost",):
            self.state = "stopped"
        return True

    # 兼容不同叫法（测试/外部代码）
    shutdown = stop
