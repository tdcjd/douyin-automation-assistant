"""★ v1.0.38（用户要求）：控制台"分组"存储。

一个分组 = 一个操作号 + 组内目标账号 + 工作设置 + 名字。
- 一个分组运行起来 = 一个浏览器窗口（一个操作号）
- 分组内容持久化到 data/groups.json（重启不丢）
- 新建分组默认继承"上一个分组"的设置（操作号/目标要重新选）

数据格式：
{
  "version": 1,
  "groups": [
    {"id": "grp-20261109-160000-ab12", "name": "示例账号 分组",
     "account_id": "acc-demo-0001",
     "target_ids": ["tgt-1", "tgt-2"],
     "actions": ["like", "collect", "comment"],
     "max_videos": 5,
     "settings": {"recommend": true, "watch_full": false, "watch_full_mute": true,
                  "sequential": true, "comment_src": "ai"},
     "created_at": "...", "updated_at": "..."}
  ]
}
"""

from __future__ import annotations

import json
import logging
import random
import string
import threading
from dataclasses import dataclass, field
from pathlib import Path

FILE_REL = "data/groups.json"
_LOCK = threading.RLock()


def _now() -> str:
    from datetime import datetime

    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _new_id() -> str:
    from datetime import datetime

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    tail = "".join(random.choices(string.ascii_lowercase + string.digits, k=4))
    return "grp-%s-%s" % (stamp, tail)


@dataclass
class Group:
    id: str
    name: str = ""
    account_id: str = ""
    target_ids: list[str] = field(default_factory=list)
    actions: list[str] = field(default_factory=lambda: ["like", "collect", "comment"])
    max_videos: int = 5
    settings: dict = field(default_factory=dict)
    created_at: str = ""
    updated_at: str = ""

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "name": self.name,
            "account_id": self.account_id,
            "target_ids": list(self.target_ids),
            "actions": list(self.actions),
            "max_videos": int(self.max_videos),
            "settings": dict(self.settings),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, raw: dict) -> "Group":
        def _ints(v, default):
            try:
                return max(1, int(v))
            except (TypeError, ValueError):
                return default

        return cls(
            id=str(raw.get("id") or _new_id()),
            name=str(raw.get("name") or ""),
            account_id=str(raw.get("account_id") or ""),
            target_ids=[str(x) for x in (raw.get("target_ids") or []) if str(x)],
            actions=[str(x) for x in (raw.get("actions") or ["like", "collect", "comment"]) if str(x)],
            max_videos=_ints(raw.get("max_videos"), 5),
            settings=dict(raw.get("settings") or {}),
            created_at=str(raw.get("created_at") or _now()),
            updated_at=str(raw.get("updated_at") or _now()),
        )


class GroupStore:
    """分组的读写（原子写；坏文件不炸，返回空表并备份）。"""

    def __init__(self, cfg, logger: logging.Logger | None = None) -> None:
        self.cfg = cfg
        self.log = logger
        self.path: Path = cfg.abspath(FILE_REL)

    # ---------- 读写 ----------
    def _read(self) -> list[Group]:
        try:
            if not self.path.exists():
                return []
            data = json.loads(self.path.read_text(encoding="utf-8"))
            raw = data.get("groups") if isinstance(data, dict) else data
            if not isinstance(raw, list):
                return []
            return [Group.from_dict(x) for x in raw if isinstance(x, dict)]
        except Exception as exc:  # noqa: BLE001
            if self.log:
                self.log.warning("读取分组文件失败（当作没有分组）：%s", exc)
            try:
                if self.path.exists():
                    self.path.replace(self.path.with_suffix(".json.bad"))
            except Exception:  # noqa: BLE001
                pass
            return []

    def _write(self, groups: list[Group]) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            payload = {"version": 1, "groups": [g.to_dict() for g in groups]}
            tmp = self.path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self.path)
        except Exception as exc:  # noqa: BLE001
            if self.log:
                self.log.warning("保存分组失败：%s", exc)

    # ---------- 对外 ----------
    def list(self) -> list[Group]:
        with _LOCK:
            return self._read()

    def get(self, group_id: str) -> Group | None:
        gid = str(group_id or "")
        with _LOCK:
            for g in self._read():
                if g.id == gid:
                    return g
        return None

    def add(self, group: Group) -> tuple[bool, str]:
        with _LOCK:
            groups = self._read()
            if not group.id:
                group.id = _new_id()
            group.created_at = group.created_at or _now()
            group.updated_at = _now()
            groups.append(group)
            self._write(groups)
        return True, "已创建分组「%s」" % (group.name or group.id)

    def update(self, group: Group) -> tuple[bool, str]:
        with _LOCK:
            groups = self._read()
            for i, g in enumerate(groups):
                if g.id == group.id:
                    group.updated_at = _now()
                    groups[i] = group
                    self._write(groups)
                    return True, "已保存分组「%s」" % (group.name or group.id)
        return False, "分组不存在（可能刚被删掉）"

    def delete(self, group_id: str) -> tuple[bool, str]:
        gid = str(group_id or "")
        with _LOCK:
            groups = self._read()
            keep = [g for g in groups if g.id != gid]
            if len(keep) == len(groups):
                return False, "分组不存在"
            self._write(keep)
        return True, "已删除分组"

    def duplicate_settings(self, group_id: str) -> dict:
        """新建分组时继承"上一个分组"的设置（不含操作号/目标）。"""
        g = self.get(group_id)
        if g is None:
            return {}
        return {
            "actions": list(g.actions),
            "max_videos": int(g.max_videos),
            "settings": dict(g.settings),
        }


__all__ = ["Group", "GroupStore", "FILE_REL"]
