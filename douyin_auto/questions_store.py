"""常用问题库：对话界面下方那些"一键填入"的问题按钮。

存在 data/questions.json，智能体可以增删改（list/add/update/delete_question 工具），
界面每几秒同步一次，改完立刻能看到。
"""

from __future__ import annotations

import json
from pathlib import Path

QUESTIONS_FILE = "data/questions.json"

DEFAULTS_VERSION = 2      # 改默认常用问题时把它 +1，老客户端会自动换成新默认（自定义过的不动）

# 历史上出现过的"旧默认"列表：客户端如果还是这些（=没改过），就自动升级成新默认
_OLD_DEFAULT_SETS: list[list[str]] = [
    [
        "列出账号库里有哪些账号",
        "随机控制 3 个账号，给某个抖音号的最新作品点赞收藏评论",
        "让所有账号给关注流里第一个作者的前 3 条作品点赞和收藏",
        "我要添加新账号",
        "把这个抖音号加进目标账号库",
        "让 2 个账号同时给目标账号的最新作品点赞",
        "让一个账号去目标主页停留 60 秒",
        "开启完播，做完把视频看完",
        "现在跑到哪了？",
        "停一下",
    ],
]

DEFAULT_QUESTIONS: list[str] = [
    "我要添加新账号",
    "依次控制所有的操作号对所有目标账号的最新作品前三个进行点赞收藏和评论",
    "并行打开多个独立窗口操控所有操作号依次对所有目标账号的最新作品前三个进行点赞收藏和评论",
    "依次控制所有操作号对所有目标账号的最新作品的前三个进行30秒的仅浏览",
    "并行打开多个独立窗口控制所有操作号对所有目标账号的最新作品的前三个进行30秒的仅浏览",
    "随机操控库里的一个操作号对随机一个目标账号的最新作品前三个进行点赞收藏和评论",
    "依次操控库里的五个操作号对20个目标账号的最新一个作品进行点赞收藏和评论",
    "并行打开多个独立窗口操控库里的五个操作号对20个目标账号的最新一个作品进行点赞收藏和评论",
]


class QuestionStore:
    def __init__(self, cfg, logger=None) -> None:
        self.cfg = cfg
        self.log = logger
        self.path: Path = cfg.abspath(QUESTIONS_FILE)

    # ---------- 读写 ----------
    def list(self) -> list[str]:
        try:
            if self.path.exists():
                data = json.loads(self.path.read_text(encoding="utf-8"))
                items = data.get("questions") if isinstance(data, dict) else data
                if isinstance(items, list):
                    out = [str(x).strip() for x in items if str(x).strip()]
                    # ★ 老版本装的客户端：如果它的常用问题还是"旧默认"（或没记版本号），
                    #   就自动换成新的默认列表；用户自己改过的（有版本号且内容不同）保持不动。
                    saved_ver = int(data.get("defaults_version") or 0) if isinstance(data, dict) else 0
                    if saved_ver < DEFAULTS_VERSION and (not out or out in _OLD_DEFAULT_SETS):
                        self.save(list(DEFAULT_QUESTIONS))
                        return list(DEFAULT_QUESTIONS)
                    return out
        except Exception as exc:  # noqa: BLE001
            if self.log:
                self.log.debug("读取常用问题失败：%s", exc)
        return list(DEFAULT_QUESTIONS)

    def save(self, items: list[str]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        clean: list[str] = []
        for x in items:
            t = str(x).strip()
            if t and t not in clean:
                clean.append(t)
        self.path.write_text(
            json.dumps({"defaults_version": DEFAULTS_VERSION, "questions": clean}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    # ---------- 定位 ----------
    def _find(self, which: str) -> tuple[int, str] | None:
        """按序号（1 开始）或文字（完全相同 / 包含）找到一条。"""
        items = self.list()
        key = (which or "").strip()
        if not key:
            return None
        if key.isdigit():
            idx = int(key) - 1
            if 0 <= idx < len(items):
                return idx, items[idx]
            return None
        for i, t in enumerate(items):
            if t == key:
                return i, t
        for i, t in enumerate(items):
            if key in t:
                return i, t
        return None

    # ---------- 增删改 ----------
    def add(self, text: str, index: int | None = None) -> tuple[bool, str]:
        t = (text or "").strip()
        if not t:
            return False, "内容不能为空"
        items = self.list()
        if t in items:
            return False, "这条常用问题已经有了"
        if index is not None and 1 <= index <= len(items) + 1:
            items.insert(index - 1, t)
        else:
            items.append(t)
        self.save(items)
        return True, f"已添加常用问题：「{t}」（现在共 {len(items)} 条）"

    def delete(self, which: str) -> tuple[bool, str]:
        hit = self._find(which)
        if hit is None:
            return False, f"没找到「{which}」这条常用问题"
        idx, text = hit
        items = self.list()
        items.pop(idx)
        self.save(items)
        return True, f"已删除常用问题：「{text}」（还剩 {len(items)} 条）"

    def update(self, which: str, text: str) -> tuple[bool, str]:
        hit = self._find(which)
        if hit is None:
            return False, f"没找到「{which}」这条常用问题"
        idx, old = hit
        new = (text or "").strip()
        if not new:
            return False, "新内容不能为空"
        items = self.list()
        items[idx] = new
        self.save(items)
        return True, f"已把「{old}」改成「{new}」"

    def reset(self) -> tuple[bool, str]:
        self.save(list(DEFAULT_QUESTIONS))
        return True, f"已恢复成默认的 {len(DEFAULT_QUESTIONS)} 条常用问题"
