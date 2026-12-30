"""★ v1.0.35（用户要求）：每个操作号「每天最多 N 个作品」的限量与次日清零。

用户原话：
    「一个操作号一天只能进行十次点赞收藏和评论，一个操作号十次以后就停止该账号的下一次工作
      并提醒该账号今天工作已经达标，明天零点这个账号才能刷新继续工作。」

口径（已确认）：
    · **按作品算**：一个作品上同时做点赞/收藏/评论，只算 1 次；做满 10 个作品即达标；
    · **达标立即中断**：第 11 个作品**不开始**（已开始的第 10 个会做完，不会半路掐断动作）；
    · **次日 0 点自动清零**：按本机日期比较，跨天自动归零；
    · **持久化**：写 `data/daily_works.json`，重启软件不清零。

数据格式：
    {"2026-11-09": {"acc-xxx": 3, "acc-yyy": 10}}
（只保留最近 7 天，避免文件无限增长）
"""

from __future__ import annotations

import json
import logging
import threading
from datetime import date
from pathlib import Path

FILE_REL = "data/daily_works.json"
DEFAULT_LIMIT = 10
KEEP_DAYS = 7
_LOCK = threading.RLock()


def _today() -> str:
    return date.today().isoformat()


class DailyWorkLimit:
    """按操作号统计"今天做了几个作品"，并提供"能不能再做"的判断。"""

    def __init__(self, cfg, logger: logging.Logger | None = None) -> None:
        self.cfg = cfg
        self.log = logger
        self.path: Path = cfg.abspath(FILE_REL)
        try:
            self.limit = int(getattr(cfg.actions, "daily_work_limit", DEFAULT_LIMIT))
        except (TypeError, ValueError):
            self.limit = DEFAULT_LIMIT
        if self.limit < 0:
            self.limit = 0            # 0 = 不限

    # ---------- 读写 ----------
    def _read(self) -> dict:
        try:
            if self.path.exists():
                data = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
        except Exception as exc:  # noqa: BLE001
            if self.log:
                self.log.debug("读取每日限量文件失败（当作空）：%s", exc)
        return {}

    def _write(self, data: dict) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self.path)
        except Exception as exc:  # noqa: BLE001
            if self.log:
                self.log.debug("写入每日限量文件失败（忽略）：%s", exc)

    def _prune(self, data: dict) -> dict:
        keys = sorted(k for k in data.keys() if isinstance(k, str))
        for k in keys[:-KEEP_DAYS]:
            data.pop(k, None)
        return data

    # ---------- 查询 ----------
    def used(self, account_id: str) -> int:
        aid = str(account_id or "")
        with _LOCK:
            day = self._read().get(_today()) or {}
            try:
                return int(day.get(aid) or 0)
            except (TypeError, ValueError):
                return 0

    def remaining(self, account_id: str) -> int:
        if self.limit <= 0:
            return 10 ** 9
        return max(0, self.limit - self.used(account_id))

    def exceeded(self, account_id: str) -> bool:
        if self.limit <= 0:
            return False
        return self.used(account_id) >= self.limit

    # ---------- 记账 ----------
    def take(self, account_id: str) -> tuple[bool, int, int]:
        """要开始一个作品：没达标就 +1 并返回 (True, 已用, 上限)；达标返回 (False, 已用, 上限)。"""
        aid = str(account_id or "")
        if not aid:
            return True, 0, self.limit
        if self.limit <= 0:
            return True, 0, 0
        with _LOCK:
            data = self._read()
            day_key = _today()
            day = data.get(day_key) or {}
            try:
                n = int(day.get(aid) or 0)
            except (TypeError, ValueError):
                n = 0
            if n >= self.limit:
                return False, n, self.limit
            n += 1
            day[aid] = n
            data[day_key] = day
            self._prune(data)
            self._write(data)
        return True, n, self.limit

    def status_text(self, account_id: str) -> str:
        if self.limit <= 0:
            return ""
        u = self.used(account_id)
        if u >= self.limit:
            return "⛔ 今日已达标（%d/%d）" % (u, self.limit)
        return "今日 %d/%d" % (u, self.limit)


__all__ = ["DailyWorkLimit", "DEFAULT_LIMIT", "FILE_REL"]
