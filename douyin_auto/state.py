"""本地处理记录：避免对同一个作品重复操作。

重复点赞 = 取消点赞，所以「记下来」比「每次都靠网页状态判断」更重要。
网页状态判断是第二道保险，本地记录是第一道。
"""

from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


class StateStore:
    def __init__(self, path: Path, logger=None):
        self.path = Path(path)
        self.log = logger
        self._data: dict[str, Any] = {"version": SCHEMA_VERSION, "videos": {}, "recent_comments": []}
        self.load()

    # ---------- 读写 ----------
    def load(self) -> None:
        if not self.path.exists():
            return
        try:
            with self.path.open("r", encoding="utf-8") as fp:
                data = json.load(fp)
            if isinstance(data, dict):
                data.setdefault("videos", {})
                data.setdefault("recent_comments", [])
                self._data = data
        except Exception as exc:  # noqa: BLE001 - 记录损坏不该让任务挂掉
            if self.log:
                self.log.warning("处理记录读取失败（将重新开始记录）: %s", exc)
            backup = self.path.with_suffix(".broken.json")
            try:
                self.path.replace(backup)
                if self.log:
                    self.log.warning("已把损坏的记录备份为 %s", backup.name)
            except Exception:  # noqa: BLE001
                pass

    def save(self) -> None:
        self._data["version"] = SCHEMA_VERSION
        self._data["updated_at"] = _now()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # 先写临时文件再替换，避免中途断电写坏
        tmp = self.path.with_suffix(".tmp")
        with tmp.open("w", encoding="utf-8") as fp:
            json.dump(self._data, fp, ensure_ascii=False, indent=2)
        os.replace(tmp, self.path)

    # ---------- 作品记录 ----------
    def video(self, aweme_id: str) -> dict[str, Any]:
        return self._data["videos"].get(str(aweme_id), {})

    def is_action_done(self, aweme_id: str, action: str) -> bool:
        rec = self.video(aweme_id)
        return bool(rec.get(action + "_done"))

    def is_fully_done(self, aweme_id: str, actions: list[str]) -> bool:
        if not actions:
            return False
        return all(self.is_action_done(aweme_id, a) for a in actions)

    def update(self, aweme_id: str, **fields: Any) -> None:
        key = str(aweme_id)
        rec = self._data["videos"].setdefault(key, {})
        rec.setdefault("first_seen", _now())
        rec["last_update"] = _now()
        rec.update(fields)

    def mark_action(self, aweme_id: str, action: str, ok: bool, detail: str = "") -> None:
        self.update(
            aweme_id,
            **{
                f"{action}_done": bool(ok),
                f"{action}_detail": detail,
                f"{action}_at": _now(),
            },
        )

    # ---------- 评论去重 ----------
    def recent_comments(self) -> list[str]:
        return list(self._data.get("recent_comments", []))

    def remember_comment(self, text: str, keep: int = 50) -> None:
        lst = [c for c in self._data.get("recent_comments", []) if c != text]
        lst.insert(0, text)
        self._data["recent_comments"] = lst[: max(int(keep), 1)]

    # ---------- 其它 ----------
    def stats(self) -> dict[str, int]:
        videos = self._data.get("videos", {})
        return {
            "作品数": len(videos),
            "已点赞": sum(1 for v in videos.values() if v.get("like_done")),
            "已收藏": sum(1 for v in videos.values() if v.get("collect_done")),
            "已评论": sum(1 for v in videos.values() if v.get("comment_done")),
        }

    def reset(self) -> None:
        self._data = {"version": SCHEMA_VERSION, "videos": {}, "recent_comments": []}
        self.save()
