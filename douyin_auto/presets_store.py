"""任务预设（配方）：把「哪些操作号 × 哪些目标 × 哪些动作 × 几条 × 顺序」存下来，一键运行。

存在 data/presets.json。智能体用 `presets` 工具增删改查 + 运行；
控制台里有一个「预设 ▾」下拉可以直接跑；常用问题里也能直接写"跑预设 xxx"。

accounts / targets 都是"集合描述"，写法与 run_task 一致：
    all / random:3 / 1,3,5（序号）/ 第2个 / 昵称 / 抖音号 / 链接
"""

from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

PRESETS_FILE = "data/presets.json"

ACTIONS = ("like", "collect", "comment")
ACTION_CN = {"like": "点赞", "collect": "收藏", "comment": "评论"}


@dataclass
class Preset:
    """一条预设。"""

    name: str
    accounts: str = "all"       # 操作号集合：all / random:3 / 1,3,5 / 第2个 / 昵称
    targets: str = "all"        # 目标集合：all / random:2 / 1,3 / 昵称 / 抖音号 / 链接
    actions: list[str] = field(default_factory=lambda: ["like", "collect", "comment"])
    count: int = 1              # 每个目标处理几条作品
    mode: str = "sequential"    # sequential（依次）/ parallel（并行多窗口）
    max_parallel: int = 3
    order: str = "account"      # account=一个号跑完所有目标再换号；target=所有号先跑第一个目标
    browse: bool = False        # True = 只浏览不互动
    stay_seconds: int = 30      # 只浏览时每个目标停留多少秒
    created_at: str = field(default_factory=lambda: time.strftime("%Y-%m-%d %H:%M"))

    def action_cn(self) -> str:
        if self.browse:
            return f"仅浏览 {self.stay_seconds} 秒"
        return "、".join(ACTION_CN.get(a, a) for a in self.actions) or "（没勾动作）"

    def summary(self) -> str:
        return (
            f"{self.name}：操作号={self.accounts} → 目标={self.targets}｜{self.action_cn()}"
            f"｜每个目标 {self.count} 条｜{'并行' if self.mode == 'parallel' else '依次'}"
        )

    def to_dict(self) -> dict:
        d = asdict(self)
        d["actions_cn"] = self.action_cn()
        d["summary"] = self.summary()
        return d


class PresetStore:
    """预设的读写与运行。"""

    def __init__(self, cfg, logger=None) -> None:
        self.cfg = cfg
        self.log = logger
        self.path: Path = cfg.abspath(PRESETS_FILE)

    # ---------- 读写 ----------
    def list(self) -> list[Preset]:
        out: list[Preset] = []
        try:
            if self.path.exists():
                data = json.loads(self.path.read_text(encoding="utf-8"))
                items = data.get("presets") if isinstance(data, dict) else data
                for one in items or []:
                    if not isinstance(one, dict) or not one.get("name"):
                        continue
                    out.append(
                        Preset(
                            name=str(one.get("name")),
                            accounts=str(one.get("accounts") or "all"),
                            targets=str(one.get("targets") or "all"),
                            actions=[a for a in (one.get("actions") or []) if a in ACTIONS],
                            count=int(one.get("count") or 1),
                            mode=str(one.get("mode") or "sequential"),
                            max_parallel=int(one.get("max_parallel") or 3),
                            order=str(one.get("order") or "account"),
                            browse=bool(one.get("browse")),
                            stay_seconds=int(one.get("stay_seconds") or 30),
                            created_at=str(one.get("created_at") or ""),
                        )
                    )
        except Exception as exc:  # noqa: BLE001
            if self.log:
                self.log.debug("读取预设失败：%s", exc)
        return out

    def _write(self, items: list[Preset]) -> bool:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            payload = {"presets": [asdict(p) for p in items]}
            self.path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            return True
        except Exception as exc:  # noqa: BLE001
            if self.log:
                self.log.warning("保存预设失败：%s", exc)
            return False

    def save(self, preset: Preset) -> tuple[bool, str]:
        """新增或覆盖一条预设（同名覆盖）。"""
        if not str(preset.name or "").strip():
            return False, "预设得有个名字"
        items = [p for p in self.list() if p.name != preset.name]
        items.append(preset)
        if not self._write(items):
            return False, "写入 data/presets.json 失败（文件被占用？）"
        return True, f"已保存预设「{preset.name}」：{preset.summary()}"

    def get(self, key: str) -> Preset | None:
        """按名字（完全相同 → 包含）或序号（1 开始）取一条。"""
        k = str(key or "").strip()
        if not k:
            return None
        items = self.list()
        if k.isdigit():
            idx = int(k)
            if 1 <= idx <= len(items):
                return items[idx - 1]
        for p in items:
            if p.name == k:
                return p
        for p in items:
            if k in p.name:
                return p
        return None

    def delete(self, key: str) -> tuple[bool, str]:
        p = self.get(key)
        if p is None:
            return False, f"没有这个预设：{key}"
        ok = self._write([x for x in self.list() if x.name != p.name])
        return (True, f"已删除预设「{p.name}」") if ok else (False, "删除失败")

    # ---------- 运行 ----------
    def run(self, key: str, manager, store, targets_store, logger=None) -> tuple[bool, str]:
        """运行一条预设：把账号集合、目标集合展开，交给 RunManager.start_batch。"""
        from .agent.tools import expand_target_set, pick_accounts, resolve_target

        p = self.get(key)
        if p is None:
            return False, f"没有这个预设：{key}"
        picked = pick_accounts(p.accounts, store, logger)
        if not picked:
            return False, f"预设「{p.name}」里的操作号在账号库里找不到（账号库是不是空的？）"

        # 只浏览：不互动，去目标页面停留 stay_seconds 秒
        if p.browse:
            tgt = expand_target_set(p.targets, targets_store)
            specs = [resolve_target(t, 1, targets_store=targets_store) for t in tgt]
            if not specs:
                specs = [{"source": "feed", "query": ""}]   # 目标库空 → 就去关注流逛逛
            ok, msg = manager.start_batch(
                account_ids=[a.id for a in picked],
                targets=specs,
                actions=[],
                max_videos=1,
                dry_run=False,
                parallel=(p.mode == "parallel"),
                max_parallel=max(1, int(p.max_parallel or 3)),
                kind="browse",
                stay_seconds=max(1, int(p.stay_seconds or 30)),
                order=p.order,
            )
            return ok, msg

        acts = [a for a in p.actions if a in ACTIONS] or ["like"]
        tgt = expand_target_set(p.targets, targets_store)
        if not tgt:
            return False, f"预设「{p.name}」没有可用目标（目标库是不是空的？）"
        ok, msg = manager.start_batch(
            account_ids=[a.id for a in picked],
            targets=[resolve_target(t, p.count, targets_store=targets_store) for t in tgt],
            actions=acts,
            max_videos=max(1, int(p.count or 1)),
            dry_run=False,
            parallel=(p.mode == "parallel"),
            max_parallel=max(1, int(p.max_parallel or 3)),
            order=p.order,
        )
        return ok, msg
