"""账号库：每个登录过的抖音账号一套独立的「浏览器目录 + 处理记录」。

目录结构：
    accounts/
        <账号id>/
            account.json   账号信息（昵称、sec_uid、使用时间、运行次数）
            profile/       这个账号的浏览器用户目录（登录态在这里）
            state.json     这个账号的处理记录（点赞/收藏/评论过哪些作品）

设计要点：
    · 账号 id 用时间戳生成（`acc-demo-0001`），**不依赖昵称** ——
      因为刚创建时还没登录、根本不知道是谁；登录后再把昵称写进 account.json。
    · 老版本只有一份 `.browser-profile` + `data/processed.json`，
      第一次使用账号库时会自动迁移成第一个账号，不丢登录态。
"""

from __future__ import annotations

import json
import shutil
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path

ACCOUNTS_DIRNAME = "accounts"

# ---------- 账号标记（flags）----------
#  search_blocked =「无法使用搜索抖音号」（连续两次搜索都撞 502）。
#  login_expired  =「登录已失效」（★ v1.5.4：跑任务时检测到没登录 → 需要重新扫码）。
#  need_captcha   =「需要验证码」（★ v1.5.5：评论时弹出验证码 → 需要人工处理后再用）。
#  like_blocked   =「点赞收藏受限」（★ v1.0.15：点赞/收藏连续失败 或 页面出现限制类文案
#                   （操作频繁/请稍后再试/点赞失败/无法点赞/账号异常/被限制…）→ 认为这个号
#                   点赞收藏被抖音限制了；带这个标记的账号跑任务时**跳过点赞与收藏**，
#                   **评论照常**；某次点赞/收藏**成功**会自动清除）。
#    四者**互相独立**，绝不混用：一个账号可以只有其中一个。
#  落盘在 accounts/<id>/flags.json，**不动别人的数据、也不动 account.json 的既有字段**。
FLAG_SEARCH_BLOCKED = "search_blocked"
FLAG_LOGIN_EXPIRED = "login_expired"
FLAG_NEED_CAPTCHA = "need_captcha"
FLAG_LIKE_BLOCKED = "like_blocked"
FLAG_LABELS = {
    FLAG_SEARCH_BLOCKED: "搜索不可用（502）",
    FLAG_LOGIN_EXPIRED: "登录已失效",
    FLAG_NEED_CAPTCHA: "需要验证码",
    FLAG_LIKE_BLOCKED: "点赞收藏受限",
}
#: ★ v1.0.15：控制台账号行小字（用户点名要看到的那一行，逐字）
FLAG_LIKE_BLOCKED_BADGE = "⚠ 点赞收藏受限"
#: ★ v1.0.32：「需要验证码」这个标识现在是**可点击**的（用户点名逐字）。
#:   用户原话：「开多个窗口时会弹出多个验证码，控制台也有多个账号显示需要验证码，
#:   但**我看不到具体哪个账号对应哪个窗口**。希望在控制台**那个"需要验证码"的标识可以点击**，
#:   点它**直接打开那个账号的窗口**去填验证码，这样就能分清哪个账号对应哪个窗口。」
#:   控制台把它画成**独立控件**（手型光标 + 下划线 + 高亮），点了就走
#:   `focus.show_window_for_account(账号id)` 把这个账号的窗口叫出来。
FLAG_NEED_CAPTCHA_BADGE = "⚠ 需要验证码（点击打开窗口）"


def flag_label(flag: str) -> str:
    """标记名 → 中文标签（日志/界面里用）。"""
    return FLAG_LABELS.get(str(flag), str(flag))


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


@dataclass
class Account:
    id: str
    nickname: str = ""
    sec_uid: str = ""
    avatar: str = ""  # 头像图片地址（控制台里显示用）
    created_at: str = field(default_factory=_now)
    last_used_at: str = ""
    runs: int = 0
    last_result: str = ""

    # 运行时才填的路径（不写进 json）
    root: Path = field(default=Path("."), repr=False, compare=False)
    # 运行时读出来的标记（真正落盘在 accounts/<id>/flags.json，不写进 account.json）
    flags: dict = field(default_factory=dict, repr=False, compare=False)

    # ---------- 路径 ----------
    @property
    def dir(self) -> Path:
        return self.root / self.id

    @property
    def profile_dir(self) -> Path:
        return self.dir / "profile"

    @property
    def state_file(self) -> Path:
        return self.dir / "state.json"

    @property
    def meta_file(self) -> Path:
        return self.dir / "account.json"

    @property
    def flags_file(self) -> Path:
        return self.dir / "flags.json"

    # ---------- 标记 ----------
    def flag(self, name: str) -> dict | None:
        """取这个账号的某个标记（没有就 None）。"""
        rec = (self.flags or {}).get(str(name))
        return dict(rec) if isinstance(rec, dict) else None

    def is_search_blocked(self) -> bool:
        """是不是被标记成「无法使用搜索抖音号」。"""
        return self.flag(FLAG_SEARCH_BLOCKED) is not None

    def is_login_expired(self) -> bool:
        """★ v1.5.4：是不是被标记成「登录已失效」（需要重新扫码登录）。"""
        return self.flag(FLAG_LOGIN_EXPIRED) is not None

    def is_need_captcha(self) -> bool:
        """★ v1.5.5：是不是被标记成「需要验证码」（评论时弹过验证码，要人工处理后再用）。"""
        return self.flag(FLAG_NEED_CAPTCHA) is not None

    def is_like_blocked(self) -> bool:
        """★ v1.0.15：是不是被标记成「点赞收藏受限」（点赞/收藏连续失败或命中限制文案）。

        带这个标记的账号跑任务时**跳过点赞与收藏**（评论照常）；
        某次点赞/收藏**成功**会自动清除这个标记。
        """
        return self.flag(FLAG_LIKE_BLOCKED) is not None

    # ---------- 展示 ----------
    def display_name(self) -> str:
        if self.nickname:
            return self.nickname
        return f"{self.id}（待识别）"

    def subtitle(self) -> str:
        """账号列表里昵称下面那行小字。

        ★ v1.0.32：返回值**一个字符都没改**（老调用/老单测都按整行断言）；
          控制台要把「⚠ 需要验证码」画成**可点控件**时用 `subtitle_parts()` 拆开取。
        """
        return "　".join(self._subtitle_bits())

    def _subtitle_bits(self, with_captcha: bool = True) -> list:
        """小字的逐段内容（`with_captcha=False` = 去掉「需要验证码」那一段）。"""
        bits = [self.id]
        if self.is_search_blocked():
            bits.append("⚠ 搜索不可用（502）")
        # ★ v1.5.4：登录态失效也在这行小字里标出来（和「搜索不可用」是两回事）
        if self.is_login_expired():
            bits.append("⚠ 登录已失效")
        # ★ v1.5.5：评论时弹过验证码 → 也在这行小字里标出来（三个标记各自独立）
        if with_captcha and self.is_need_captcha():
            bits.append("⚠ 需要验证码")
        # ★ v1.0.15：点赞/收藏受限 → 独立的小字标识（可与上面几个**共存**）
        if self.is_like_blocked():
            bits.append(FLAG_LIKE_BLOCKED_BADGE)
        if self.sec_uid:
            bits.append("uid：" + self.sec_uid[:14] + "…")
        if self.runs:
            bits.append(f"已运行 {self.runs} 次")
        if not self.profile_dir.exists():
            bits.append("无登录态")
        return bits

    def subtitle_parts(self) -> tuple:
        """★ v1.0.32：把账号行小字拆成「普通文字」+「可点击的验证码标识」。

        用户原话：「希望在控制台**那个"需要验证码"的标识可以点击**，点它**直接打开那个账号的
        窗口**去填验证码，这样就能分清哪个账号对应哪个窗口。」
        → 控制台把第二段画成独立控件（`cursor=hand2` + 下划线 + 高亮），
          点了就 `focus.show_window_for_account(self.id)`。
        **其它标记（搜索不可用 / 登录已失效 / 点赞收藏受限）保持原样**，仍在第一段里。

        返回 `(普通文字, 验证码标识)`；没有验证码标记时第二段是空串。
        """
        badge = FLAG_NEED_CAPTCHA_BADGE if self.is_need_captcha() else ""
        return "　".join(self._subtitle_bits(with_captcha=False)), badge

    def to_dict(self) -> dict:
        data = asdict(self)
        data.pop("root", None)
        data["display_name"] = self.display_name()
        data["has_login"] = self.profile_dir.exists()
        data["processed_file"] = self.state_file.exists()
        data["flags"] = dict(self.flags or {})          # 只读展示（真正的落盘在 flags.json）
        data["flags_label"] = [flag_label(k) for k in (self.flags or {})]
        data["search_blocked"] = self.is_search_blocked()
        data["login_expired"] = self.is_login_expired()
        data["need_captcha"] = self.is_need_captcha()
        data["like_blocked"] = self.is_like_blocked()
        return data


class AccountStore:
    def __init__(self, cfg, logger=None) -> None:
        self.cfg = cfg
        self.log = logger
        self.root = cfg.abspath(ACCOUNTS_DIRNAME)

    # ---------- 基础 ----------
    def ensure_root(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)

    def _read_meta(self, path: Path) -> Account | None:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            return None
        acc = Account(
            id=str(data.get("id") or path.parent.name),
            nickname=data.get("nickname", ""),
            sec_uid=data.get("sec_uid", ""),
            avatar=data.get("avatar", ""),
            created_at=data.get("created_at", ""),
            last_used_at=data.get("last_used_at", ""),
            runs=int(data.get("runs") or 0),
            last_result=data.get("last_result", ""),
            root=self.root,
            flags=self._read_flags(path.parent),
        )
        return acc

    # ---------- 标记（flags.json：只写这个账号自己的目录）----------
    def _flags_path(self, acc_dir: Path) -> Path:
        return Path(acc_dir) / "flags.json"

    def _read_flags(self, acc_dir: Path) -> dict:
        """读某个账号目录里的 flags.json（读不到就是空）。"""
        try:
            p = self._flags_path(acc_dir)
            if not p.exists():
                return {}
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return {str(k): v for k, v in data.items() if isinstance(v, dict)}
        except Exception:  # noqa: BLE001
            pass
        return {}

    def _write_flags(self, acc_dir: Path, data: dict) -> None:
        d = Path(acc_dir)
        d.mkdir(parents=True, exist_ok=True)
        self._flags_path(d).write_text(
            json.dumps(data or {}, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    def flags_of(self, account_id: str) -> dict:
        """这个账号现在有哪些标记（account_id 可以是 id 或昵称）。"""
        acc = self.get(account_id)
        if acc is None:
            return {}
        return {str(k): dict(v) for k, v in (acc.flags or {}).items() if isinstance(v, dict)}

    def get_flag(self, account_id: str, flag: str = FLAG_SEARCH_BLOCKED) -> dict | None:
        """取某个账号的某个标记；没有就返回 None。"""
        acc = self.get(account_id)
        if acc is None:
            return None
        return acc.flag(flag)

    def set_flag(self, account_id: str, flag: str, reason: str = "") -> dict | None:
        """给账号打一个标记（存到该账号目录的 flags.json，不碰别人的数据）。

        返回写进去的那条标记（含 since / updated_at / reason / count）；找不到账号返回 None。
        同一个标记重复打：保留最早的 since，刷新 updated_at 并把 count +1。
        """
        acc = self.get(account_id)
        name = str(flag or "").strip()
        if acc is None or not name:
            return None
        data = self._read_flags(acc.dir)
        rec = data.get(name) if isinstance(data.get(name), dict) else {}
        rec["since"] = rec.get("since") or _now()
        rec["updated_at"] = _now()
        rec["reason"] = str(reason or rec.get("reason") or "")
        try:
            rec["count"] = int(rec.get("count") or 0) + 1
        except Exception:  # noqa: BLE001
            rec["count"] = 1
        data[name] = rec
        self._write_flags(acc.dir, data)
        acc.flags = data
        if self.log:
            self.log.warning(
                "已给账号 %s 打上标记「%s」：%s", acc.display_name(), flag_label(name), rec.get("reason") or ""
            )
        return dict(rec)

    def clear_flag(self, account_id: str, flag: str = FLAG_SEARCH_BLOCKED) -> bool:
        """解除账号的标记（flag 传空字符串 = 清掉这个账号的全部标记）。返回是否真的清掉了。"""
        acc = self.get(account_id)
        if acc is None:
            return False
        data = self._read_flags(acc.dir)
        name = str(flag or "").strip()
        if name:
            if name not in data:
                return False
            data.pop(name, None)
            label = flag_label(name)
        else:
            if not data:
                return False
            data = {}
            label = "全部标记"
        self._write_flags(acc.dir, data)
        acc.flags = data
        if self.log:
            self.log.info("已解除账号 %s 的标记「%s」", acc.display_name(), label)
        return True

    def flagged_ids(self, flag: str = FLAG_SEARCH_BLOCKED) -> set:
        """被某个标记命中的账号 id 集合（批量跳过时用）。"""
        out = set()
        for acc in self.list():
            if acc.flag(flag):
                out.add(acc.id)
        return out

    def list(self) -> list[Account]:
        self.ensure_root()
        self.prune_deleted()   # ★ 先清掉"已彻底删除"的账号目录（更新恢复回来的也清）
        out: list[Account] = []
        for d in sorted(self.root.iterdir()):
            if not d.is_dir():
                continue
            if d.name.startswith("_"):
                continue           # _trash / 其它内部目录不算账号
            if self.is_deleted(d.name):
                continue           # 已彻底删除的，永不再出现
            meta = d / "account.json"
            if meta.exists():
                acc = self._read_meta(meta)
                if acc is not None:
                    out.append(acc)
            else:
                # 目录存在但没有 meta：当作一个账号，补一份
                acc = Account(id=d.name, root=self.root, flags=self._read_flags(d))
                self.save(acc)
                out.append(acc)
        # 最近用过的排前面
        out.sort(key=lambda a: (a.last_used_at or a.created_at or ""), reverse=True)
        return out

    def get(self, account_id: str) -> Account | None:
        if not account_id:
            return None
        for acc in self.list():
            if acc.id == account_id or acc.nickname == account_id:
                return acc
        return None

    def default(self) -> Account | None:
        accounts = self.list()
        return accounts[0] if accounts else None

    def create(self, nickname: str = "", sec_uid: str = "") -> Account:
        self.ensure_root()
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        account_id = f"acc-{stamp}"
        n = 1
        while (self.root / account_id).exists():
            n += 1
            account_id = f"acc-{stamp}-{n}"
        acc = Account(id=account_id, nickname=nickname, sec_uid=sec_uid, root=self.root)
        acc.profile_dir.mkdir(parents=True, exist_ok=True)
        self.save(acc)
        return acc

    def save(self, acc: Account) -> None:
        acc.dir.mkdir(parents=True, exist_ok=True)
        data = acc.to_dict()
        data.pop("display_name", None)
        data.pop("has_login", None)
        data.pop("processed_file", None)
        # ★ 标记不写进 account.json：它单独放在 flags.json 里，
        #   这样"重写账号信息"永远不会把标记抹掉，也不会动别人的数据。
        data.pop("flags", None)
        data.pop("flags_label", None)
        data.pop("search_blocked", None)
        data.pop("login_expired", None)   # ★ v1.5.4：标记只存 flags.json，不写进 account.json
        data.pop("need_captcha", None)    # ★ v1.5.5：同上（三个标记都在 flags.json 里）
        data.pop("like_blocked", None)    # ★ v1.0.15：同上（四个标记都在 flags.json 里）
        acc.meta_file.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    def update_identity(self, account_id: str, nickname: str, sec_uid: str, avatar: str = "") -> Account | None:
        acc = self.get(account_id)
        if acc is None:
            return None
        changed = False
        if nickname and acc.nickname != nickname:
            acc.nickname = nickname
            changed = True
        if sec_uid and acc.sec_uid != sec_uid:
            acc.sec_uid = sec_uid
            changed = True
        if avatar and acc.avatar != avatar:
            acc.avatar = avatar
            changed = True
        if changed:
            self.save(acc)
            if self.log:
                self.log.info("账号信息已更新：%s（%s）", acc.display_name(), acc.id)
        return acc

    def rename(self, account_id: str, nickname: str) -> tuple[bool, str]:
        """★ v1.5.3：给账号**改名**（只改显示昵称，登录态 / 处理记录都不动）。

        用途：控制台和智能体的「重命名」——识别的昵称不对、或者用户想自己起个好记的名字。
        """
        name = (nickname or "").strip()
        if not name:
            return False, "新昵称不能为空"
        acc = self.get(account_id)
        if acc is None:
            return False, "找不到这个账号"
        old = acc.display_name()
        acc.nickname = name
        self.save(acc)
        if self.log:
            self.log.info("账号已改名：%s → %s（%s）", old, name, acc.id)
        return True, f"已把「{old}」改名为「{name}」"

    def mark_used(self, acc: Account, result: str) -> None:
        """记一笔运行结果。

        ★ 血泪教训：一定要**重新从磁盘读一遍**再写。
        以前直接用调用方手里的 acc 对象保存，而那个对象是"任务开始那一刻"读的
        （昵称还是空的），于是运行结束时会把任务中间刚写进去的昵称/头像又覆盖回空 ——
        表现就是"日志说识别成功、账号库里却一直是待识别"。
        """
        fresh = self.get(acc.id)
        if fresh is None:
            fresh = acc
        fresh.last_used_at = _now()
        fresh.runs = (fresh.runs or 0) + 1
        fresh.last_result = result
        # 别把参数对象里可能已有的新昵称丢掉
        if not fresh.nickname and acc.nickname:
            fresh.nickname = acc.nickname
        if not fresh.avatar and acc.avatar:
            fresh.avatar = acc.avatar
        if not fresh.sec_uid and acc.sec_uid:
            fresh.sec_uid = acc.sec_uid
        self.save(fresh)
        # 顺便把调用方手里的对象也更新成最新，避免它继续拿着旧数据
        acc.nickname = fresh.nickname
        acc.sec_uid = fresh.sec_uid
        acc.avatar = fresh.avatar
        acc.runs = fresh.runs
        acc.last_used_at = fresh.last_used_at
        acc.last_result = fresh.last_result
        acc.flags = fresh.flags

    # ---------- 「永久删除」标记 ----------
    #  在账号目录里放一份 _deleted.json = 已删除的 id 清单。
    #  它跟着 accounts 目录一起备份/恢复，所以更新把账号目录恢复回来时，
    #  这些 id 会被重新清掉，不会"复活"。
    def _tomb_file(self):
        return self.root / "_deleted.json"

    def deleted_ids(self) -> list[str]:
        try:
            f = self._tomb_file()
            if f.exists():
                data = json.loads(f.read_text(encoding="utf-8"))
                if isinstance(data, list):
                    return [str(x) for x in data]
        except Exception:  # noqa: BLE001
            pass
        return []

    def is_deleted(self, account_id: str) -> bool:
        return str(account_id) in self.deleted_ids()

    def _mark_deleted(self, account_id: str) -> None:
        try:
            self.ensure_root()
            ids = self.deleted_ids()
            if str(account_id) not in ids:
                ids.append(str(account_id))
                self._tomb_file().write_text(json.dumps(ids, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass

    def undelete(self, account_id: str) -> bool:
        """删错了可以撤销标记。"""
        try:
            ids = [i for i in self.deleted_ids() if i != str(account_id)]
            self._tomb_file().write_text(json.dumps(ids, ensure_ascii=False, indent=2), encoding="utf-8")
            return True
        except Exception:  # noqa: BLE001
            return False

    def prune_deleted(self) -> int:
        """把已标记删除的账号目录真正清掉（更新后恢复回来的也会被清）。"""
        n = 0
        for aid in self.deleted_ids():
            d = self.root / str(aid)
            if not d.exists():
                continue
            try:
                shutil.rmtree(d, ignore_errors=True)
                if d.exists():
                    # 文件被占用（浏览器还开着）：至少删掉 meta，让它不再出现在列表里
                    try:
                        (d / "account.json").unlink()
                    except Exception:  # noqa: BLE001
                        pass
                n += 1
            except Exception:  # noqa: BLE001
                pass
        return n

    # ---------- 回收站 ----------
    #  删除 = 移进 accounts\_trash\<id>\（不真删），可以一键恢复；
    #  只有在回收站里再删一次（purge）才彻底消失，并写入永久删除标记。
    def trash_dir(self):
        d = self.root / "_trash"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def trash_list(self) -> list[dict]:
        """回收站里有哪些账号（id / 昵称 / 删除时间）。"""
        out: list[dict] = []
        try:
            for d in sorted(self.trash_dir().iterdir()):
                if not d.is_dir():
                    continue
                name = d.name
                try:
                    meta = json.loads((d / "account.json").read_text(encoding="utf-8"))
                    name = meta.get("nickname") or name
                except Exception:  # noqa: BLE001
                    pass
                ts = ""
                try:
                    ts = time.strftime("%Y-%m-%d %H:%M", time.localtime(d.stat().st_mtime))
                except Exception:  # noqa: BLE001
                    pass
                out.append({"id": d.name, "name": name, "deleted_at": ts})
        except Exception:  # noqa: BLE001
            pass
        return out

    def delete(self, account_id: str) -> tuple[bool, str]:
        """删除账号 → **移进回收站**（可以恢复；要彻底删就再调 purge）。"""
        acc = self.get(account_id)
        if acc is None:
            return False, "找不到这个账号"
        try:
            dst = self.trash_dir() / acc.id
            if dst.exists():
                shutil.rmtree(dst, ignore_errors=True)
            shutil.move(str(acc.dir), str(dst))
            return True, f"已把账号 {acc.display_name()} 移入回收站（可在控制台「回收站」里恢复）"
        except Exception as exc:  # noqa: BLE001
            # 移动失败（文件被浏览器占用）→ 退化为原来的做法
            self._mark_deleted(account_id)
            try:
                shutil.rmtree(acc.dir, ignore_errors=True)
                return True, f"已删除账号 {acc.display_name()}（回收站移动失败，已直接删除）"
            except Exception as exc2:  # noqa: BLE001
                return False, f"删除失败（可能浏览器还开着）：{exc} / {exc2}"

    def restore(self, account_id: str) -> tuple[bool, str]:
        """从回收站恢复一个账号。"""
        try:
            src = self.trash_dir() / str(account_id)
            if not src.exists():
                return False, "回收站里没有这个账号"
            dst = self.root / str(account_id)
            if dst.exists():
                return False, "账号库里已经有同 id 的账号了"
            shutil.move(str(src), str(dst))
            self.undelete(account_id)      # 万一带过永久删除标记，一并去掉
            acc = self.get(account_id)
            name = acc.display_name() if acc else str(account_id)
            return True, f"已从回收站恢复账号 {name}"
        except Exception as exc:  # noqa: BLE001
            return False, f"恢复失败：{exc}"

    def purge(self, account_id: str) -> tuple[bool, str]:
        """把回收站里的某个账号**彻底删除**（不可恢复）。"""
        try:
            d = self.trash_dir() / str(account_id)
            if not d.exists():
                return False, "回收站里没有这个账号"
            shutil.rmtree(d, ignore_errors=True)
            self._mark_deleted(account_id)     # 防止更新时又从备份恢复回来
            if d.exists():
                return False, f"有文件被占用没删干净，请关掉浏览器后再试：{d}"
            return True, f"已彻底删除 {account_id}（不可恢复）"
        except Exception as exc:  # noqa: BLE001
            return False, f"彻底删除失败：{exc}"

    def purge_all(self) -> tuple[bool, str]:
        """清空回收站（全部彻底删除，不可恢复）。"""
        n = 0
        for item in self.trash_list():
            ok, _ = self.purge(item["id"])
            if ok:
                n += 1
        return True, f"已清空回收站（彻底删除 {n} 个账号）"

    # ---------- 老版本迁移 ----------
    def migrate_legacy(self) -> Account | None:
        """把老版本的 `.browser-profile` + `data/processed.json` 迁成第一个账号。"""
        legacy_profile = self.cfg.user_data_dir
        legacy_state = self.cfg.state_file
        if not legacy_profile.exists() and not legacy_state.exists():
            return None
        if self.list():
            return None

        acc = self.create()
        moved: list[str] = []
        try:
            if legacy_profile.exists():
                if acc.profile_dir.exists():
                    shutil.rmtree(acc.profile_dir, ignore_errors=True)
                shutil.move(str(legacy_profile), str(acc.profile_dir))
                moved.append("登录态")
            if legacy_state.exists():
                shutil.move(str(legacy_state), str(acc.state_file))
                moved.append("处理记录")
        except Exception as exc:  # noqa: BLE001
            if self.log:
                self.log.warning("迁移老数据时出错（不影响继续使用）：%s", exc)
        self.save(acc)
        if self.log and moved:
            self.log.info(
                "已把老版本数据（%s）迁移成账号 %s；首次运行后会自动识别出昵称",
                "、".join(moved),
                acc.id,
            )
        return acc

    def ensure_one(self) -> Account:
        """保证至少有一个账号可用：优先迁移老数据，其次新建一个空账号。"""
        acc = self.default()
        if acc is not None:
            return acc
        migrated = self.migrate_legacy()
        if migrated is not None:
            return migrated
        return self.create()

    def summary(self) -> dict:
        accounts = self.list()
        return {
            "count": len(accounts),
            "accounts": [a.to_dict() for a in accounts],
            "root": str(self.root),
            "checked_at": _now(),
            "ts": time.time(),
        }
