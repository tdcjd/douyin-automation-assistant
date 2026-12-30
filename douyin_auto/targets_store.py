"""目标账号库：记录"要操作谁的作品"的那些抖音号。

和 accounts（我们自己的登录账号）完全分开：
    accounts/   ← 我们自己的号（有登录态，用来执行操作）
    targets.json ← 目标账号（别人的号：昵称 / 抖音号 / 头像 / 主页链接），只记信息

控制台里可以像账号库那样选择、添加、删除；选中的目标会作为
run_task 的 target（source=search + 主页链接），效果和"手填抖音号/链接"完全一样。
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

TARGETS_FILE = "data/targets.json"


def _norm_key(t: str) -> str:
    return re.sub(r"\s+", "", str(t or "")).strip().lower()


def is_placeholder_nickname(raw: dict, nick: str) -> bool:
    """★ v1.0.1：这个"昵称"其实是抖音号/uid 的复制品（不是真昵称）。

    控制台按「抖音号」添加目标时，会把抖音号同时写进 nickname 和 douyin_id，
    界面上看起来"有名字"，其实只是号码本身 → 这种不算"已有昵称"，允许用真昵称替换。
    真正的用户手工昵称（例："我自己改的名字"）绝不算占位。
    """
    n = _norm_key(nick)
    if not n:
        return True
    for fld in ("douyin_id", "sec_uid"):
        if n and n == _norm_key(raw.get(fld) or ""):
            return True
    tid = str(raw.get("id") or "")
    # id 形如 tgt-20261013-113449 / tgt-20261013-113449-5，去掉 tgt- 前缀再比
    if n and n in (_norm_key(tid), _norm_key(tid.replace("tgt-", ""))):
        return True
    return False


# ★ v1.0.1：平台素材 / 表情图特征 —— 这些绝不是"作者头像"（实测有目标被写成
#   p-pc-weboff.byteimg.com/tos-cn-i-9r5gewecjs/twemoji/72x72/1f234.png 这种表情图）
PLACEHOLDER_AVATAR_PATTERNS: tuple[tuple[str, str], ...] = (
    ("twemoji", "平台表情图（twemoji）"),
    ("emoji", "平台表情图（emoji）"),
    ("/static/", "平台静态素材（/static/）"),
    ("p-pc-weboff.byteimg.com", "平台静态素材（byteimg）"),
    ("default_avatar", "默认占位头像"),
    ("placeholder", "默认占位头像"),
    ("blank.png", "默认占位头像"),
    ("avatar_default", "默认占位头像"),
    ("sprite", "平台雪碧图"),
    ("noavatar", "默认占位头像"),
    ("qrcode", "二维码图片"),
)


def placeholder_avatar_reason(url: str) -> str:
    """★ v1.0.1：这个头像 URL 是不是"平台素材/表情图"这类明显不是作者头像的东西。

    返回原因字符串（空串 = 看起来正常）。只按 URL 特征判断，**不发网络请求**。
    """
    t = str(url or "").strip().lower()
    if not t:
        return ""
    if t.startswith("data:"):
        return "内嵌 data: 图片"
    for needle, why in PLACEHOLDER_AVATAR_PATTERNS:
        if needle in t:
            return why
    return ""


def is_placeholder_avatar(url: str) -> bool:
    """★ v1.0.1：明显不是作者头像（平台素材/表情图）→ 允许被作者头像覆盖。"""
    return bool(placeholder_avatar_reason(url))


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _now_precise() -> str:
    """★ v1.5.5：置顶时间戳（带微秒）。"""
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")


def _next_pinned_at(items: list[dict]) -> str:
    """★ v1.5.5：算出新的置顶时间戳，**保证严格大于**已有的所有置顶时间。

    为什么要这样：`list()` 里置顶内部按 `pinned_at` **倒序**排 —— 要求"点一下置顶，它立刻排到第 1 个"。
    可 Windows 的时钟精度只有 ~1ms（连着置顶好几个时 `datetime.now()` 会返回同一个值），
    秒/微秒时间戳会打平，打平后就只能按文件原顺序排了（用户会看到"点了置顶却没排到第一个"）。
    所以这里在打平时**逐个 +1 微秒**，让"最近置顶的一定最大"永远成立。
    """
    stamp = _now_precise()
    existing = [
        str(r.get("pinned_at") or "")
        for r in items
        if r.get("pinned") and r.get("pinned_at")
    ]
    top = max(existing) if existing else ""
    while top and stamp <= top:
        stamp = (datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S.%f") + timedelta(microseconds=1)).strftime(
            "%Y-%m-%d %H:%M:%S.%f"
        )
    return stamp


def sec_uid_from_url(url: str) -> str:
    m = re.search(r"/user/([A-Za-z0-9_\-]+)", url or "")
    return m.group(1) if m else ""


def avatar_key(url: str) -> str:
    """★ v1.0.1：头像"身份指纹"—— 同一个抖音头像会有多种尺寸/签名 URL，靠它认人。

    规则（和 selectors.PROFILE_IDENTITY_JS 里的 avKey 必须**完全一致**）：
        · 先砍掉 ?query / #hash（那些是 x-expires / x-signature 之类的临时签名）；
        · 有 `aweme-avatar/` 就取它**后面**的部分（前面是 /aweme/100x100/ 这种尺寸目录）；
          没有就取路径最后一段；
        · 再砍掉 `~c5_300x300.jpeg` 这种尺寸后缀和扩展名，只留文件名主干，转小写。

    为什么要它：用户报的 bug 里，目标库里的头像和账号「示例账号」的头像是**同一个文件**
    （host 不同、签名不同、尺寸目录不同，只有文件名主干一样）→ 只能这样比。
    取不到就返回空串（调用方按"认不出来"处理，绝不误判）。
    """
    t = str(url or "").split("?")[0].split("#")[0].strip()
    if not t:
        return ""
    i = t.find("aweme-avatar/")
    if i >= 0:
        t = t[i + len("aweme-avatar/"):]
    else:
        t = t.rsplit("/", 1)[-1]
    t = t.split("~")[0].split(".")[0]
    return t.strip().lower()


def sort_pinned_first(items: list["TargetUser"]) -> list["TargetUser"]:
    """★ v1.5.5：目标排序 = **置顶优先**。

    · 置顶的排在最前面，置顶内部按 `pinned_at` **倒序**（最近置顶的排最前）——
      这样"点一下置顶，它就立刻变成第 1 个"（用户要的就是这个手感）；
    · 没置顶的保持原来的顺序（Python 的 sorted 是稳定排序，不动的绝不乱序）。

    运行时也吃这个顺序：`TargetStore.list()` 是构造任务清单的唯一来源，
    `_run()` / 「一键全自动」/「全选」都按它取目标 → 置顶的一定先被操作。
    """
    pinned = [t for t in items if getattr(t, "pinned", False)]
    rest = [t for t in items if not getattr(t, "pinned", False)]
    pinned.sort(key=lambda t: str(getattr(t, "pinned_at", "") or ""), reverse=True)
    return pinned + rest


@dataclass
class TargetUser:
    id: str
    nickname: str = ""
    douyin_id: str = ""  # 抖音号（如果知道）
    url: str = ""  # 主页链接
    avatar: str = ""
    sec_uid: str = ""
    added_at: str = field(default_factory=_now)
    last_used_at: str = ""
    runs: int = 0
    # ★ v1.5.5：置顶（目标库排在最前 + 跑任务时优先操作它）
    pinned: bool = False
    pinned_at: str = ""   # 置顶时间（置顶内部按它倒序：最近置顶的排最前，见 TargetStore.list）

    def display_name(self) -> str:
        if self.nickname:
            return self.nickname
        return self.douyin_id or self.sec_uid or self.id

    def subtitle(self) -> str:
        bits = []
        # ★ v1.5.5：置顶的目标在这行小字里标出来（控制台一眼能看出哪些是置顶的）
        if self.pinned:
            bits.append("📌 已置顶")
        if self.douyin_id:
            bits.append("抖音号：" + self.douyin_id)
        if self.sec_uid:
            bits.append("uid：" + self.sec_uid[:14] + "…")
        if self.runs:
            bits.append(f"已用 {self.runs} 次")
        return "　".join(bits) or "（还没用过）"

    def to_dict(self) -> dict:
        d = asdict(self)
        d["display_name"] = self.display_name()
        return d


class TargetStore:
    def __init__(self, cfg, logger=None) -> None:
        self.cfg = cfg
        self.log = logger
        self.path: Path = cfg.abspath(TARGETS_FILE)

    # ---------- 读写 ----------
    def _read(self) -> list[dict]:
        try:
            if self.path.exists():
                data = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(data, list):
                    return data
        except Exception as exc:  # noqa: BLE001
            if self.log:
                self.log.debug("读取目标账号库失败：%s", exc)
        return []

    def _write(self, items: list[dict]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")

    # ---------- 查询 ----------
    def list(self) -> list[TargetUser]:
        out = []
        for raw in self._read():
            out.append(
                TargetUser(
                    id=raw.get("id", ""),
                    nickname=raw.get("nickname", ""),
                    douyin_id=raw.get("douyin_id", ""),
                    url=raw.get("url", ""),
                    avatar=raw.get("avatar", ""),
                    sec_uid=raw.get("sec_uid", ""),
                    added_at=raw.get("added_at", ""),
                    last_used_at=raw.get("last_used_at", ""),
                    runs=int(raw.get("runs") or 0),
                    pinned=bool(raw.get("pinned")),
                    pinned_at=str(raw.get("pinned_at") or ""),
                )
            )
        return sort_pinned_first(out)

    def get(self, key: str) -> TargetUser | None:
        if not key:
            return None
        for t in self.list():
            if key in (t.id, t.nickname, t.url, t.sec_uid, t.douyin_id):
                return t
        return None

    def summary(self) -> dict:
        items = self.list()
        return {
            "count": len(items),
            "targets": [t.to_dict() for t in items],
            "file": str(self.path),
        }

    # ---------- 增删 ----------
    def add(self, nickname: str = "", url: str = "", avatar: str = "", douyin_id: str = "") -> TargetUser:
        items = self._read()
        sec_uid = sec_uid_from_url(url)
        # 同一个 sec_uid / 主页链接 就更新，不重复添加
        for raw in items:
            if sec_uid and raw.get("sec_uid") == sec_uid:
                if nickname:
                    raw["nickname"] = nickname
                if avatar:
                    raw["avatar"] = avatar
                if douyin_id:
                    raw["douyin_id"] = douyin_id
                self._write(items)
                return self.get(raw.get("id", "")) or TargetUser(id=raw.get("id", ""))
        tid = "tgt-" + datetime.now().strftime("%Y%m%d-%H%M%S")
        n = 1
        while any(r.get("id") == tid for r in items):
            n += 1
            tid = f"tgt-{datetime.now():%Y%m%d-%H%M%S}-{n}"
        t = TargetUser(id=tid, nickname=nickname, douyin_id=douyin_id, url=url, avatar=avatar, sec_uid=sec_uid)
        items.append(asdict(t))
        self._write(items)
        if self.log:
            self.log.info("目标账号已添加：%s（%s）", t.display_name(), t.url or t.sec_uid)
        return t

    def delete(self, key: str) -> tuple[bool, str]:
        items = self._read()
        target = self.get(key)
        if target is None:
            return False, "目标账号库里没有这一条"
        items = [r for r in items if r.get("id") != target.id]
        self._write(items)
        return True, f"已从目标账号库删除「{target.display_name()}」"

    def rename(self, key: str, nickname: str) -> tuple[bool, str]:
        """★ v1.0.35：给目标**重命名**（只改显示昵称，不动抖音号/链接/统计）。"""
        name = str(nickname or "").strip()
        if not name:
            return False, "名字不能为空"
        if len(name) > 30:
            return False, "名字太长了（最多 30 个字符）"
        items = self._read()
        target = self.get(key)
        if target is None:
            return False, "目标账号库里没有这一条"
        for raw in items:
            if raw.get("id") == target.id:
                raw["nickname"] = name
        self._write(items)
        return True, f"已改名为「{name}」"

    def mark_used(self, key: str) -> None:
        items = self._read()
        target = self.get(key)
        if target is None:
            return
        for raw in items:
            if raw.get("id") == target.id:
                raw["runs"] = int(raw.get("runs") or 0) + 1
                raw["last_used_at"] = _now()
        self._write(items)

    # ---------- ★ v1.5.5：补齐目标资料（只补空字段）----------
    def update_identity(
        self,
        id_or_douyin_id: str,
        nickname: str | None = None,
        avatar: str | None = None,
        *,
        self_avatar_keys: "set[str] | tuple[str, ...]" = (),
    ) -> bool:
        """把"搜索进主页时读到的昵称/头像"补回目标库。

        规则（★ 只补空字段，绝不覆盖**用户填的真资料**）：
            · 只写**非空**的参数；参数是 None/空串 → 这个字段不动；
            · 目标**已经有昵称/头像** → 那一位不动（免得把用户手工改的名字冲掉）；
            · 只有 id / douyin_id / url / sec_uid / 昵称 命中**已存在**的目标才会写
              （不存在的目标直接返回 False，绝不新建记录、也绝不报错）；
            · 其它字段（runs / added_at / pinned / …）一字不改。

        ★ v1.0.1（任务 23）新增两条**只针对"明显不是真资料"的例外**（用户报的 bug）：
            · **占位昵称**：`nickname` 等于自己的 id / douyin_id / sec_uid 时，
              它根本不是昵称（控制台按抖音号添加目标时就是这么填的）→ 允许用真昵称替换；
            · **登录用户头像**：`avatar` 的指纹（targets_store.avatar_key）落在
              self_avatar_keys 里 → 那就是**操作账号自己的头像**（bug 写错的），
              允许用作者头像替换。
            除这两种情况外，已有值一律不覆盖。

        返回 True = 真的写进了至少一个字段；False = 没找到目标 / 没有可补的空字段 / 参数全空。
        """
        key = str(id_or_douyin_id or "").strip()
        nick = (nickname or "").strip()
        av = (avatar or "").strip()
        if not key or (not nick and not av):
            return False
        target = self.get(key)
        if target is None:
            return False
        try:
            self_keys = {str(k) for k in (self_avatar_keys or ()) if str(k)}
        except TypeError:
            self_keys = set()
        items = self._read()
        changed = False
        fixed: list[str] = []
        for raw in items:
            if str(raw.get("id") or "") != target.id:
                continue
            old_nick = str(raw.get("nickname") or "").strip()
            old_av = str(raw.get("avatar") or "").strip()
            if nick and (not old_nick or is_placeholder_nickname(raw, old_nick)):
                if old_nick:
                    fixed.append(f"昵称（原来是占位「{old_nick}」）")
                raw["nickname"] = nick
                changed = True
            if av and not old_av:
                raw["avatar"] = av
                changed = True
            elif av and old_av:
                why = ""
                ph = placeholder_avatar_reason(old_av)
                if ph:
                    # ★ v1.0.1（父代理补充）：平台素材/表情图（twemoji 之类）绝不是作者头像
                    why = f"原头像疑似{ph}，已用作者头像替换"
                elif self_keys and avatar_key(old_av) in self_keys:
                    why = "原头像是操作账号自己的，已用作者头像替换"
                if why:
                    fixed.append("头像（" + why + "）")
                    raw["avatar"] = av
                    changed = True
            break
        if not changed:
            return False
        self._write(items)
        if self.log:
            self.log.info(
                "目标资料已写回：%s（昵称=%s，%s%s）",
                target.id,
                nick or "（没读到）",
                "头像已保存" if av else "头像未取到",
                ("；已修正 " + "、".join(fixed)) if fixed else "",
            )
        return True

    # ---------- ★ v1.5.5：置顶 / 取消置顶 ----------
    def set_pinned(self, key: str, pinned: bool = True) -> bool:
        """置顶 / 取消置顶一条目标（key 支持 id、抖音号、昵称、主页链接、sec_uid）。

        ★ 「置顶一个已经置顶的目标」= 刷新它的置顶时间 → 它会被挪到**最前面**
          （用户要的是"点一下置顶，它就排到第一个"，不管它原来在置顶区里的第几位）。

        返回 True = 这条目标**现在就是**想要的状态；False = 目标库里没有这一条。
        """
        target = self.get(key)
        if target is None:
            return False
        want = bool(pinned)
        items = self._read()
        for raw in items:
            if str(raw.get("id") or "") != target.id:
                continue
            already = bool(raw.get("pinned"))
            if already == want and not want:
                return True          # 本来就没置顶，取消置顶 = 什么都不用做
            raw["pinned"] = want
            raw["pinned_at"] = _next_pinned_at(items) if want else ""
            self._write(items)
            if self.log:
                self.log.info(
                    "%s目标：%s（%s）",
                    "已置顶" if want else "已取消置顶",
                    raw.get("nickname") or raw.get("douyin_id") or target.id,
                    target.id,
                )
            return True
        return False
