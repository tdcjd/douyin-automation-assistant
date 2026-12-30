"""★ v1.0.33（任务 C）：多任务并行注册器。

用户要求（原话）：
    先让 3 个操作号跑 3 个目标；这 3 个还没跑完/没停止时，
    还能再选另外 3 个操作号去跑另外 3 个目标 —— **不限任务数量**。

设计原则（尽量不动老代码）：
  · 一个任务 = 一个独立的 `RunManager` 实例（各自线程 / 状态 / 停止令牌 / 浏览器窗口）；
  · **同一操作号互斥**：某号正在任务#2 里用 → 新任务再选它会被拒绝（避免两个任务抢同一个 Chrome 目录）；
  · 对外接口尽量与单个 `RunManager` 兼容：`cfg` / `state` / `snapshot()` / `stop()` /
    `start()` / `start_batch()` / `log_buffer` / `captcha_popup` / `store` / `relogin()` 等，
    这样控制台里原有的调用点不用一个个改（`App.manager` 直接换成本类实例即可）。
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any

from .control import CaptchaPopupScheduler, LogBuffer, RunManager, RunState


class _MergedLogBuffer:
    """把多个任务的日志缓冲合并成"一条时间线"（控制台只认 `since(index)`）。

    ★ v1.0.35（用户报"多任务跑一会儿就卡死/无响应"）：
      旧实现 `self._lines` **无限增长**，而且控制台每 0.5 秒调一次 `since(index)`，
      会把这个越来越长的列表**整段切片复制** → 两个分组跑十几分钟后，复制+插入的量
      大到把 Tk 主线程拖死（窗口"无响应"）。
      现在：① 只保留最近 `LIMIT` 行（绝对序号仍然连续）；② 支持 `max_lines` 限流，
      控制台每次最多取 150 行，剩下的下一拍再取（不再一次性插入上万行）。
    """

    LIMIT = 5000

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._lines: list[str] = []
        self._total = 0
        self._cursor: dict[int, int] = {}
        self.buffers: dict[int, LogBuffer] = {}

    @property
    def total(self) -> int:
        with self._lock:
            return self._total

    def attach(self, key: int, buf: LogBuffer) -> None:
        with self._lock:
            self.buffers[key] = buf
            self._cursor.setdefault(key, 0)

    def detach(self, key: int) -> None:
        with self._lock:
            self.buffers.pop(key, None)
            self._cursor.pop(key, None)

    def since(self, index: int, max_lines: int | None = None) -> tuple[list[str], int]:
        with self._lock:
            for key, buf in list(self.buffers.items()):
                try:
                    lines, total = buf.since(self._cursor.get(key, 0))
                except Exception:  # noqa: BLE001
                    continue
                if lines:
                    self._lines.extend(lines)
                    self._total += len(lines)
                self._cursor[key] = int(total)
            if len(self._lines) > self.LIMIT:
                self._lines = self._lines[-self.LIMIT:]
            first = self._total - len(self._lines)
            try:
                idx = max(first, int(index))
            except Exception:  # noqa: BLE001
                idx = first
            end = self._total
            dropped = 0
            if max_lines is not None and (end - idx) > int(max_lines):
                end = idx + int(max_lines)
                dropped = self._total - end
            return self._lines[idx - first:end - first], end if not dropped else end


class _AggState:
    """聚合状态：`running` = 是否有任一任务在跑，其余字段取"第一个在跑的任务"。"""

    def __init__(self, registry: "TaskRegistry") -> None:
        self._r = registry

    @property
    def running(self) -> bool:
        return self._r.is_running()

    def __getattr__(self, name: str):
        st = self._r._primary_state()
        if st is not None and hasattr(st, name):
            return getattr(st, name)
        raise AttributeError(name)

    def to_dict(self) -> dict:
        st = self._r._primary_state()
        d = st.to_dict() if st is not None else RunState().to_dict()
        d["running"] = self.running
        try:
            d["tasks"] = self._r.task_list()
        except Exception:  # noqa: BLE001
            d["tasks"] = []
        return d


class TaskRegistry:
    """多任务并行注册器（对外替代单个 RunManager）。"""

    #: *: 同时运行的任务上限（0 = 不限，用户要求默认不限）
    MAX_TASKS = 0

    def __init__(self, cfg, logger: logging.Logger, store, targets=None,
                 *, manager_factory=None) -> None:
        self.cfg = cfg
        self.logger = logger
        self.store = store
        self.targets = targets
        self._factory = manager_factory or (
            lambda: RunManager(self.cfg, self.logger, self.store, targets=self.targets))
        self._lock = threading.RLock()
        self._seq = 0
        self._tasks: dict[int, dict] = {}          # 任务号 → {mgr, accounts, ...}
        self._history: list[dict] = []              # 已完成（保留最近 10 条）
        self._busy: dict[str, int] = {}             # 操作号 → 任务号
        self.log_buffer = _MergedLogBuffer()
        self.captcha_popup = CaptchaPopupScheduler(
            cfg_provider=lambda: self.cfg, logger=self.logger)

    # ---------- 兼容 RunManager 的公共属性 ----------
    @property
    def state(self) -> _AggState:
        return _AggState(self)

    def snapshot(self) -> dict:
        st = self._primary_state()
        snap = st.to_dict() if st is not None else RunState().to_dict()
        snap["running"] = self.is_running()
        snap["tasks"] = self.task_list()
        for attr in ("login_expired_hint", "captcha_hint", "captcha_waiting"):
            if not snap.get(attr):
                snap[attr] = getattr(self, attr)
        return snap

    @property
    def login_expired_hint(self) -> str:
        for mgr, _accs in self._iter_managers():
            hint = str(getattr(mgr, "login_expired_hint", "") or "")
            if hint:
                return hint
        return ""

    @property
    def captcha_hint(self) -> str:
        for mgr, _accs in self._iter_managers():
            hint = str(getattr(mgr, "captcha_hint", "") or "")
            if hint:
                return hint
        return ""

    @property
    def captcha_waiting(self) -> str:
        for mgr, _accs in self._iter_managers():
            hint = str(getattr(mgr, "captcha_waiting", "") or "")
            if hint:
                return hint
        return ""

    def register_page(self, account_id: str, page) -> None:
        for mgr, accs in self._iter_managers():
            if account_id in accs:
                try:
                    mgr.register_page(account_id, page)
                except Exception:  # noqa: BLE001
                    pass
                return

    def page_of(self, account_id: str):
        for mgr, _accs in self._iter_managers():
            try:
                page = mgr.page_of(account_id)
            except Exception:  # noqa: BLE001
                page = None
            if page is not None:
                return page
        return None

    # ---------- 内部 ----------
    def _iter_managers(self):
        with self._lock:
            items = [(t["mgr"], set(t["accounts"])) for t in self._tasks.values()]
        return items

    def _primary_state(self):
        with self._lock:
            for t in self._tasks.values():
                if bool(getattr(t["mgr"].state, "running", False)):
                    return t["mgr"].state
            if self._tasks:
                return list(self._tasks.values())[-1]["mgr"].state
        return None

    def is_running(self) -> bool:
        with self._lock:
            return any(bool(getattr(t["mgr"].state, "running", False))
                       for t in self._tasks.values())

    def task_list(self) -> list[dict]:
        out: list[dict] = []
        with self._lock:
            items = list(self._tasks.items())
        for tid, t in items:
            st = t["mgr"].state
            out.append({
                "id": tid,
                "accounts": list(t["accounts"]),
                "label": t["label"],
                "running": bool(getattr(st, "running", False)),
                "progress": str(getattr(st, "progress", "") or ""),
                "target": str(getattr(st, "target", "") or ""),
                "started_at": float(getattr(st, "started_at", 0.0) or 0.0),
                "stopping": bool(getattr(st, "stopping", False)),
            })
        return out

    def history(self) -> list[dict]:
        with self._lock:
            return list(self._history)

    def _conflicts(self, accounts: list[str]) -> list[tuple[str, int]]:
        with self._lock:
            return [(a, self._busy[a]) for a in accounts if a in self._busy]

    def _claim(self, accounts: list[str], tid: int) -> None:
        with self._lock:
            for a in accounts:
                self._busy[a] = tid

    def _release(self, accounts: list[str], tid: int) -> None:
        with self._lock:
            for a in accounts:
                if self._busy.get(a) == tid:
                    self._busy.pop(a, None)

    def _watch(self, tid: int, mgr, accounts: list[str]) -> None:
        """等这个任务真正结束（state.running=False 且线程退出）→ 释放操作号。"""
        try:
            while True:
                try:
                    running = bool(getattr(mgr.state, "running", False))
                except Exception:  # noqa: BLE001
                    running = False
                th = getattr(mgr, "_thread", None)
                alive = bool(th is not None and th.is_alive())
                if not running and not alive:
                    break
                time.sleep(0.3)
        finally:
            self._release(accounts, tid)
            with self._lock:
                t = self._tasks.pop(tid, None)
                if t is not None:
                    st = t["mgr"].state
                    self._history.append({
                        "id": tid,
                        "accounts": list(accounts),
                        "label": t["label"],
                        "result": str(getattr(st, "result", "") or ""),
                        "message": str(getattr(st, "message", "") or ""),
                        "finished_at": float(getattr(st, "finished_at", 0.0) or time.time()),
                    })
                    self._history = self._history[-10:]
            try:
                self.logger.info("任务#%d 已结束（操作号 %s 已释放）",
                                 tid, ",".join(accounts) or "-")
            except Exception:  # noqa: BLE001
                pass

    def _spawn(self, accounts: list[str], label: str, call) -> tuple[bool, str]:
        conf = self._conflicts(accounts)
        if conf:
            detail = "、".join("%s（任务#%d）" % (a, tid) for a, tid in conf)
            return False, "操作号 %s 正在别的任务里使用，请等它结束或换号" % detail
        if self.MAX_TASKS and len(self._tasks) >= int(self.MAX_TASKS):
            return False, "同时运行的任务已达上限 %d 个" % self.MAX_TASKS
        with self._lock:
            self._seq += 1
            tid = self._seq
        try:
            mgr = self._factory()
            if self.captcha_popup is not None:
                try:
                    mgr.captcha_popup = self.captcha_popup
                except Exception:  # noqa: BLE001
                    pass
            try:
                mgr.log_buffer = LogBuffer()
                self.log_buffer.attach(tid, mgr.log_buffer)
            except Exception:  # noqa: BLE001
                pass
            ok, msg = call(mgr)
        except Exception as exc:  # noqa: BLE001
            return False, "启动任务失败：%s" % exc
        if not ok:
            with self._lock:
                self.log_buffer.detach(tid)
            return False, msg
        with self._lock:
            self._tasks[tid] = {"mgr": mgr, "accounts": list(accounts), "label": label}
            running_n = len(self._tasks)
        self._claim(accounts, tid)
        threading.Thread(target=self._watch, args=(tid, mgr, list(accounts)),
                         name="douyin-task-watch-%d" % tid, daemon=True).start()
        try:
            self.logger.info("已启动 任务#%d：操作号 %s（当前同时运行 %d 个任务）｜%s",
                             tid, ",".join(accounts) or "-", running_n, msg)
        except Exception:  # noqa: BLE001
            pass
        return True, "任务#%d 已启动｜%s" % (tid, msg)

    # ---------- 对外：启动 ----------
    def start(self, **kwargs) -> tuple[bool, str]:
        aid = str(kwargs.get("account_id") or "")
        return self._spawn([aid] if aid else [], "start", lambda m: m.start(**kwargs))

    def start_batch(self, **kwargs) -> tuple[bool, str]:
        ids = [str(x) for x in (kwargs.get("account_ids") or []) if str(x)]
        return self._spawn(ids, "batch", lambda m: m.start_batch(**kwargs))

    # ---------- 对外：停止 ----------
    def stop(self) -> tuple[bool, str]:
        with self._lock:
            mgrs = [(tid, t["mgr"]) for tid, t in self._tasks.items()]
        if not mgrs:
            return False, "当前没有任务在运行"
        notes = []
        for tid, mgr in mgrs:
            try:
                ok, msg = mgr.stop()
                notes.append("任务#%d：%s" % (tid, msg if ok else ("停止失败：" + msg)))
            except Exception as exc:  # noqa: BLE001
                notes.append("任务#%d：停止异常（%s）" % (tid, exc))
        return True, "已停止 %d 个任务（%s）" % (len(mgrs), "；".join(notes))

    def stop_task(self, task_id: int) -> tuple[bool, str]:
        with self._lock:
            t = self._tasks.get(int(task_id))
        if t is None:
            return False, "任务#%s 不存在或已结束" % task_id
        try:
            ok, msg = t["mgr"].stop()
        except Exception as exc:  # noqa: BLE001
            return False, "停止任务#%s 失败：%s" % (task_id, exc)
        return ok, "任务#%s：%s" % (task_id, msg)

    def stop_account(self, account_id: str) -> tuple[bool, str]:
        aid = str(account_id or "")
        with self._lock:
            tid = self._busy.get(aid)
            t = self._tasks.get(tid) if tid is not None else None
        if t is None:
            return False, "这个账号当前没有在跑的任务"
        try:
            return t["mgr"].stop_account(aid)
        except Exception as exc:  # noqa: BLE001
            return False, "停止账号任务失败：%s" % exc

    # ---------- 对外：其它（逐个转给所有任务） ----------
    def relogin(self, account_id: str) -> tuple[bool, str]:
        conf = self._conflicts([str(account_id)])
        if conf:
            return False, "操作号 %s 正在任务#%d 里使用，先停止它再重新登录" % (account_id, conf[0][1])
        return self._spawn([str(account_id)], "login",
                           lambda m: m.relogin(account_id))

    def clear_need_captcha(self, account_id: str):
        last = False
        for mgr, _accs in self._iter_managers():
            try:
                last = bool(mgr.clear_need_captcha(account_id)) or last
            except Exception:  # noqa: BLE001
                continue
        return last

    def clear_like_blocked(self, account_id: str):
        last = False
        for mgr, _accs in self._iter_managers():
            try:
                last = bool(mgr.clear_like_blocked(account_id)) or last
            except Exception:  # noqa: BLE001
                continue
        return last

    def __getattr__(self, name: str):
        """未显式实现的属性 → 转给"当前在跑的那个任务"（保持老代码兼容）。"""
        if name.startswith("_"):
            raise AttributeError(name)
        st = self._primary_state()
        if st is not None and hasattr(st, name):
            return getattr(st, name)
        for mgr, _accs in self._iter_managers():
            if hasattr(mgr, name):
                return getattr(mgr, name)
        raise AttributeError(name)


__all__ = ["TaskRegistry", "LogBuffer", "Any"]
