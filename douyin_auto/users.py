r"""★ v1.0.24：**本机登录账号系统**（不是抖音操作号！）。

两者别混：
    · `accounts_store.py` 里的「操作号」= 我们自己的抖音号（带登录态、用来跑任务）；
    · 本文件里的「账号」= **打开这个软件的人**（登录软件用的账号 / 昵称 / 等级）。

存储：`data/users.json`（纯 JSON，随软件目录走，绝不打包进发布包）
    {"version":1,"key_hint":"local","users":[{...}]}
    每个用户：account（主键，不可改）/ nickname / level / pwd_enc / avatar /
              created_at / last_login / login_count / login_history(最近 20 条)

密码：**可逆**加密（用户要求"管理面板里要显示明文密码"，所以不能用哈希）。
    `base64(xor(明文, keystream))`，keystream = sha256(固定盐 + 账号 + 计数块)。
    → `decrypt_pwd(encrypt_pwd(x)) == x`，中英文/特殊字符都成立；只用标准库。
    固定盐写在 `data/users_key.txt`（首次自动生成；文件被删了也不影响，回退代码内置盐）。

等级：`developer`（开发程序员）/ `boss`（老板）/ `leader`（组长）/ `member`（组员）。
    本轮等级**只存储 + 显示**，不做功能差异 —— 唯一例外是 `developer` 多一个「👥 管理账号」面板。
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import threading
import time
from pathlib import Path

from .config import runtime_root

# ------------------------------------------------------------
#  常量
# ------------------------------------------------------------
USERS_FILE = "data/users.json"
USERS_BAK_FILE = "data/users.json.bak"
#: ★ v1.0.26：一次性迁移（修 111/222 的等级）**动手之前**的备份（`.bak` 是每次保存都会覆盖的，
#: 所以迁移另外留一份 `.bak2`，出问题能人工比对/回滚）。
USERS_BAK2_FILE = "data/users.json.bak2"
#: ★ v1.0.26：迁移记录（一行一条，纯文本追加；只记「真的改动过什么」）
MIGRATE_LOG_FILE = "data/users_migration.log"
LOGIN_STATE_FILE = "data/login_state.json"
AVATAR_DIR = "data/users_avatars"
KEY_FILE = "data/users_key.txt"

DATA_VERSION = 1
KEY_HINT = "local"
DEFAULT_PASSWORD = "123456"
HISTORY_MAX = 20
AVATAR_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp")

#: 固定盐（`data/users_key.txt` 里也写一份，方便用户自己看；删了也照样能解）
DEFAULT_SALT = "douyin-auto-desktop-local-salt-v1"

LEVELS = ("developer", "boss", "leader", "member")
LEVEL_CN = {
    "developer": "开发程序员",
    "boss": "老板",
    "leader": "组长",
    "member": "组员",
}
_LEVEL_ALIASES = {
    "developer": "developer", "dev": "developer", "开发程序员": "developer", "开发": "developer",
    "boss": "boss", "老板": "boss",
    "leader": "leader", "组长": "leader",
    "member": "member", "组员": "member", "成员": "member",
}

#: 写死的 5 个初始账号（首次运行自动创建，默认密码都是 123456）
INITIAL_USERS: tuple[tuple[str, str, str], ...] = (
    ("1000000000", "开发程序员", "developer"),
    ("111", "老板", "boss"),
    ("222", "组长", "leader"),
    ("333", "组员一", "member"),
    ("444", "组员二", "member"),
)

#: ★ v1.0.26：这 5 个账号的「设计值」（一次性迁移按它纠正；账号 → (昵称, 等级)）。
#:   用户截图里的 bug 就是 111 被写成了 `member`/昵称空、222 被写成了 `member`。
INITIAL_SPEC: dict[str, tuple[str, str]] = {acc: (nick, lv) for acc, nick, lv in INITIAL_USERS}

#: ★ v1.0.26：等级**必须**是设计值的账号（老板/组长/开发程序员 —— 等级是权限，不能低配）。
LEVEL_LOCKED_ACCOUNTS: tuple[str, ...] = ("1000000000", "111", "222")


# ------------------------------------------------------------
#  工具
# ------------------------------------------------------------
def now_text() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def level_of(raw) -> str:
    """把等级（英文/中文/别名）统一成 developer/boss/leader/member（不认识 → member）。"""
    txt = str(raw if raw is not None else "").strip()
    return _LEVEL_ALIASES.get(txt, _LEVEL_ALIASES.get(txt.lower(), "member"))


def is_known_level(raw) -> bool:
    """这是不是一个**认识**的等级写法（空串/乱码 → False）。

    ★ v1.0.26：迁移只修「认识的但不对」和「空的」，不碰用户自己写的其它东西。
    """
    txt = str(raw if raw is not None else "").strip()
    if not txt:
        return False
    return txt in _LEVEL_ALIASES or txt.lower() in _LEVEL_ALIASES


def level_cn(raw) -> str:
    """等级的中文名（老板/组长/组员/开发程序员）。"""
    return LEVEL_CN.get(level_of(raw), "组员")


def is_developer(level) -> bool:
    return level_of(level) == "developer"


def permission_error(what: str = "做这个操作") -> str:
    """统一的权限不足文案（智能体/界面共用，措辞固定，测试直接断言这一句）。"""
    return f"权限不足：只有开发程序员可以{what}"


def can_manage_users(level) -> bool:
    """能不能进「👥 管理账号」面板（只有开发程序员）。"""
    return is_developer(level)


# ------------------------------------------------------------
#  密码：可逆加密（纯标准库）
# ------------------------------------------------------------
def _keystream(account: str, length: int, salt: str = "") -> bytes:
    """按账号派生密钥流（同一账号每次结果一样，所以可逆）。"""
    if length <= 0:
        return b""
    seed = f"{salt or DEFAULT_SALT}|{account or ''}|pwd-v1".encode("utf-8")
    key = hashlib.sha256(seed).digest()
    out = bytearray()
    counter = 0
    while len(out) < length:
        out.extend(hashlib.sha256(key + counter.to_bytes(4, "big")).digest())
        counter += 1
    return bytes(out[:length])


def encrypt_pwd(password: str, account: str, salt: str = "") -> str:
    """明文密码 → 可逆密文（base64 文本，直接塞进 users.json）。"""
    raw = str(password if password is not None else "").encode("utf-8")
    ks = _keystream(str(account or ""), len(raw), salt)
    return base64.b64encode(bytes(b ^ k for b, k in zip(raw, ks))).decode("ascii")


def decrypt_pwd(enc: str, account: str, salt: str = "") -> str:
    """密文 → 明文（解不出来返回空串，绝不抛异常）。"""
    txt = str(enc if enc is not None else "").strip()
    if not txt:
        return ""
    try:
        raw = base64.b64decode(txt.encode("ascii"), validate=False)
    except Exception:  # noqa: BLE001
        return ""
    ks = _keystream(str(account or ""), len(raw), salt)
    try:
        return bytes(b ^ k for b, k in zip(raw, ks)).decode("utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        return ""


# ------------------------------------------------------------
#  当前登录身份（进程内全局，界面与智能体共用）
# ------------------------------------------------------------
_CURRENT: dict = {"user": None}


def set_current(user: dict | None) -> None:
    """记住"现在是谁在用这个软件"（登录成功后调用）。"""
    _CURRENT["user"] = dict(user) if isinstance(user, dict) else None


def current() -> dict | None:
    user = _CURRENT.get("user")
    return dict(user) if isinstance(user, dict) else None


def current_account() -> str:
    return str((current() or {}).get("account") or "")


def clear_current() -> None:
    _CURRENT["user"] = None


def whoami() -> dict:
    """当前账号 / 昵称 / 等级（没登录时各字段为空串）。"""
    user = current() or {}
    return {
        "account": str(user.get("account") or ""),
        "nickname": str(user.get("nickname") or ""),
        "level": level_of(user.get("level") or "member") if user else "",
        "level_cn": level_cn(user.get("level") or "member") if user else "",
        "logged_in": bool(user),
    }


def display_name(user: dict | None) -> str:
    """顶部栏/窗口标题用的「昵称（等级）」文案。

    ★ v1.0.24：按用户口径写成 `昵称（等级）` 的中文形态 ——
      账号 111 登录后顶部显示就是「老板（老板等级）」。
    """
    user = user or {}
    nick = str(user.get("nickname") or user.get("account") or "")
    lv = level_cn(user.get("level") or "member")
    return f"{nick}（{lv}等级）"


# ------------------------------------------------------------
#  UserStore：users.json 的读写 + 增删改查
# ------------------------------------------------------------
class UserStore:
    """登录账号的存储（原子写 + 备份 + 登录历史）。"""

    def __init__(self, root: str | Path | None = None, logger=None) -> None:
        self.root = Path(root) if root else runtime_root()
        self.log = logger
        self.path = self.root / USERS_FILE
        self.bak_path = self.root / USERS_BAK_FILE
        self.bak2_path = self.root / USERS_BAK2_FILE
        self.migrate_log_path = self.root / MIGRATE_LOG_FILE
        self.state_path = self.root / LOGIN_STATE_FILE
        self.avatar_dir = self.root / AVATAR_DIR
        self.key_path = self.root / KEY_FILE
        self._lock = threading.RLock()
        # ★ v1.0.26：**强制重读磁盘**的计数/时间戳（管理面板「刷新」和每 2 秒自动刷新都走
        #   `reload_from_disk()`；单测靠这两个值断言"真的重读了磁盘"）。
        self.reload_count = 0
        self.reload_at = ""
        self.reload_error = ""
        self._snapshot: list[dict] | None = None
        # ★ v1.0.26：一次性迁移的结果/记录（没改动 → 空列表）
        self.migrations: list[dict] = []
        self.migrated = False
        self.migrate_error = ""
        # ★ v1.0.25：**users.json 损坏 → 自动用 users.json.bak 恢复**（否则启动就"没有账号"
        #   或者悄悄重建 5 个初始账号，用户自己的账号就没了）。
        self.recovered_from_bak = False
        self.recover_error = ""
        try:
            self.recovered_from_bak = self.recover_from_backup()
        except Exception as exc:  # noqa: BLE001
            self.recover_error = str(exc)
            self._log("warning", "检查 data/users.json 是否损坏失败（忽略）：%s", exc)
        self.ensure_initial()

    # ---------- 底层读写 ----------
    def _log(self, level: str, msg: str, *args) -> None:
        try:
            if self.log is not None:
                getattr(self.log, level, self.log.debug)(msg, *args)
        except Exception:  # noqa: BLE001
            pass

    def salt(self) -> str:
        """固定盐（`data/users_key.txt` 优先，缺失/空 → 代码内置盐）。"""
        try:
            if self.key_path.exists():
                txt = self.key_path.read_text(encoding="utf-8", errors="replace").strip()
                if txt:
                    return txt.splitlines()[0].strip() or DEFAULT_SALT
        except Exception:  # noqa: BLE001
            pass
        return DEFAULT_SALT

    def encrypt(self, password: str, account: str) -> str:
        return encrypt_pwd(password, account, self.salt())

    def decrypt(self, enc: str, account: str) -> str:
        return decrypt_pwd(enc, account, self.salt())

    def _atomic_write(self, path: Path, payload: dict) -> bool:
        """临时文件 + `os.replace`（同一分区上一瞬间换过去，断电也不会写坏）。"""
        tmp = path.with_name(path.name + f".tmp{os.getpid()}")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            text = json.dumps(payload, ensure_ascii=False, indent=2)
            with open(tmp, "w", encoding="utf-8", newline="\n") as fp:
                fp.write(text)
                fp.flush()
                try:
                    os.fsync(fp.fileno())
                except Exception:  # noqa: BLE001
                    pass
            os.replace(tmp, path)
            return True
        except Exception as exc:  # noqa: BLE001
            self._log("warning", "写入 %s 失败：%s", path, exc)
            try:
                if tmp.exists():
                    tmp.unlink()
            except Exception:  # noqa: BLE001
                pass
            return False

    def _backup(self) -> None:
        """保存前把**现有** users.json 备份成 users.json.bak（只留一份，覆盖式）。"""
        try:
            if self.path.exists() and self.path.stat().st_size > 0:
                self.bak_path.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(self.path, self.bak_path)
        except Exception as exc:  # noqa: BLE001
            self._log("debug", "备份 users.json 失败（忽略）：%s", exc)

    def _backup_to(self, target: Path) -> bool:
        """把**当前磁盘上的** users.json 复制到 `target`（★ v1.0.26：迁移前的 `.bak2` 用它）。"""
        try:
            if not self.path.exists() or self.path.stat().st_size <= 0:
                return False
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(self.path, target)
            return True
        except Exception as exc:  # noqa: BLE001
            self._log("warning", "备份 %s 失败：%s", target, exc)
            return False

    def _read_payload(self) -> dict:
        try:
            if not self.path.exists():
                return {}
            data = json.loads(self.path.read_text(encoding="utf-8", errors="replace"))
            return data if isinstance(data, dict) else {}
        except Exception as exc:  # noqa: BLE001
            self._log("warning", "读取 data/users.json 失败：%s", exc)
            return {}

    # ---------- v1.0.25：损坏恢复 ----------
    @staticmethod
    def _payload_ok(path: Path) -> bool:
        """这个文件是不是一份**能用的** users.json（合法 JSON + 至少一个账号）。"""
        try:
            if not Path(path).exists():
                return False
            data = json.loads(Path(path).read_text(encoding="utf-8", errors="replace"))
        except Exception:  # noqa: BLE001
            return False
        return isinstance(data, dict) and bool(data.get("users"))

    def recover_from_backup(self) -> bool:
        """`data/users.json` 损坏（不是合法 JSON / 里面没有账号）→ 用 `.bak` 恢复。

        · 只在**真的损坏时**动手；文件正常时一个字节都不碰；
        · 恢复成功返回 True（记在 `self.recovered_from_bak`），并写一条 WARNING 日志
          （把损坏内容的前 200 字也记进日志，方便排查是断电还是被杀毒软件写坏）；
        · 没有可用的 `.bak` 就只记日志，让 `ensure_initial()` 照老规矩重建。
        """
        if not self.path.exists():
            return False
        if self._payload_ok(self.path):
            return False
        if not self._payload_ok(self.bak_path):
            self._log("warning", "data/users.json 已损坏，且没有可用的 users.json.bak → 后面的初始化会重建")
            return False
        try:
            snippet = self.path.read_text(encoding="utf-8", errors="replace")[:200].replace("\n", " ")
        except Exception:  # noqa: BLE001
            snippet = "（读不出来）"
        try:
            shutil.copyfile(self.bak_path, self.path)
        except Exception as exc:  # noqa: BLE001
            self._log("warning", "用 users.json.bak 恢复失败：%s", exc)
            return False
        self._log("warning",
                  "data/users.json 损坏 → 已自动用 data/users.json.bak 恢复（账号数 %d）；损坏内容前 200 字：%s",
                  len(self._read_payload().get("users") or []), snippet)
        return True

    # ---------- 初始化 ----------
    def _new_user(self, account: str, nickname: str, level: str, password: str) -> dict:
        return {
            "account": str(account),
            "nickname": str(nickname or account),
            "level": level_of(level),
            "pwd_enc": self.encrypt(password, str(account)),
            "avatar": "",
            "created_at": now_text(),
            "last_login": "",
            "login_count": 0,
            "login_history": [],
        }

    def ensure_initial(self) -> None:
        """首次运行建 5 个初始账号；**已有 users.json 就先备份成 users.json.bak**。"""
        with self._lock:
            try:
                self.avatar_dir.mkdir(parents=True, exist_ok=True)
            except Exception:  # noqa: BLE001
                pass
            # 固定盐文件（只写一次，内容就是内置盐 —— 方便用户看到"key 是什么"）
            try:
                if not self.key_path.exists():
                    self.key_path.parent.mkdir(parents=True, exist_ok=True)
                    self.key_path.write_text(
                        DEFAULT_SALT + "\n# 这个文件只用于本地登录密码的可逆加解密（固定盐 + 账号派生密钥）。\n"
                        "# 删掉也没关系：程序里还内置了一份同样的盐。\n",
                        encoding="utf-8",
                    )
            except Exception:  # noqa: BLE001
                pass
            if self.path.exists():
                # ★ v1.0.25：只有**能用的** users.json 才备份 —— 否则损坏文件会把 .bak 覆盖掉
                #   （那就再也恢复不了了）。
                if self._payload_ok(self.path):
                    self._backup()
                data = self._read_payload()
                if data.get("users"):
                    # ★ v1.0.26：已有账号 → 顺手跑一次**一次性迁移**（修 111/222 的等级/昵称）。
                    #   没改动就一个字节都不碰（幂等）；改动就先备份 `.bak2` + WARNING + 迁移记录。
                    try:
                        self.migrate_initial_levels()
                    except Exception as exc:  # noqa: BLE001
                        self.migrate_error = str(exc)
                        self._log("warning", "一次性迁移（初始账号等级/昵称）失败（忽略）：%s", exc)
                    return
                self._log("warning", "data/users.json 里没有账号（或格式不对）→ 重建初始账号")
            payload = {
                "version": DATA_VERSION,
                "key_hint": KEY_HINT,
                "users": [
                    self._new_user(acc, nick, lv, DEFAULT_PASSWORD) for acc, nick, lv in INITIAL_USERS
                ],
            }
            if self._atomic_write(self.path, payload):
                self._log("info", "已创建登录账号文件：%s（5 个初始账号，默认密码 123456）", self.path)

    # ---------- v1.0.26：一次性迁移（修 111/222 的等级/昵称） ----------
    def _append_migrate_log(self, text: str) -> None:
        """追加一行迁移记录到 `data/users_migration.log`（失败只记日志，绝不抛）。"""
        try:
            self.migrate_log_path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.migrate_log_path, "a", encoding="utf-8", newline="\n") as fp:
                fp.write(f"{now_text()} WARNING {text}\n")
        except Exception as exc:  # noqa: BLE001
            self._log("debug", "写迁移记录失败（忽略）：%s", exc)

    def migrate_initial_levels(self) -> list[dict]:
        """把 5 个初始账号纠正回**设计值**（用户截图那个 bug：111 变成组员、昵称空）。

        规则（"不覆盖用户自定义"是硬约束）：
            · 等级：`1000000000` / `111` / `222` 是**权限位**，一定要分别是
              developer / boss / leader（不对就改）；`333` / `444` 只在等级是空/不认识时补 member；
            · 昵称：只有**空**、或者本来就等于设计值时才写回
              （用户把 111 改成「张三」→ **保留张三**，只把等级修成 boss）；
            · 动手前备份 `data/users.json.bak2`，写一条 WARNING 日志 + 追加迁移记录；
            · 没有要改的 → 返回 []、一个字节都不碰（幂等 → 事实上的"一次性"）。

        返回：改动列表 `[{"account","field","old","new"}, ...]`（单测直接断言它）。
        """
        changes: list[dict] = []
        with self._lock:
            data = self._read_payload()
            raw_users = data.get("users")
            if not isinstance(raw_users, list) or not raw_users:
                self.migrations = []
                self.migrated = False
                return []
            for one in raw_users:
                if not isinstance(one, dict):
                    continue
                acc = str(one.get("account") or "").strip()
                spec = INITIAL_SPEC.get(acc)
                if spec is None:
                    continue
                want_nick, want_level = spec
                old_level = str(one.get("level") or "").strip()
                old_nick = str(one.get("nickname") or "").strip()
                new_level = old_level
                new_nick = old_nick
                if acc in LEVEL_LOCKED_ACCOUNTS:
                    # 老板/组长/开发程序员：等级是权限 → 一定对齐设计值
                    if level_of(old_level) != want_level:
                        new_level = want_level
                elif not is_known_level(old_level):
                    # 333/444：只补"空的/不认识的"，用户自己调过的等级不碰
                    new_level = want_level
                if (not old_nick) or old_nick == want_nick:
                    new_nick = want_nick
                if new_level != old_level:
                    changes.append({"account": acc, "field": "level",
                                    "old": old_level or "（空）", "new": new_level})
                    one["level"] = new_level
                if new_nick != old_nick:
                    changes.append({"account": acc, "field": "nickname",
                                    "old": old_nick or "（空）", "new": new_nick})
                    one["nickname"] = new_nick
            if not changes:
                self.migrations = []
                self.migrated = False
                return []
            # ★ 迁移前备份成 users.json.bak2（`.bak` 每次保存都会被覆盖，不敢当迁移备份用）
            if not self._backup_to(self.bak2_path):
                self._log("warning",
                          "一次性迁移：备份 data/users.json.bak2 失败 → **放弃迁移**（users.json 保持原样）")
                return []
            detail = "；".join(f"{c['account']}.{c['field']} {c['old']} → {c['new']}" for c in changes)
            data["last_migration"] = {"at": now_text(), "changes": changes}
            if not self._atomic_write(self.path, data):
                self._log("warning", "一次性迁移：写入 data/users.json 失败（保持原样）：%s", detail)
                return []
            self.migrations = changes
            self.migrated = True
            self._log("warning",
                      "一次性迁移（v1.0.26 初始账号等级/昵称纠正，已备份 data/users.json.bak2）：%s", detail)
            self._append_migrate_log(f"一次性迁移 v1.0.26（备份 data/users.json.bak2）：{detail}")
            return changes

    # ---------- 读 ----------
    @staticmethod
    def _normalize_users(data: dict) -> list[dict]:
        """把 users.json 里的原始列表归一化成界面/工具能直接用的字段（缺字段补默认）。"""
        out: list[dict] = []
        for one in (data or {}).get("users") or []:
            if not isinstance(one, dict):
                continue
            acc = str(one.get("account") or "").strip()
            if not acc:
                continue
            hist = one.get("login_history")
            if not isinstance(hist, list):
                hist = []
            out.append(
                {
                    "account": acc,
                    "nickname": str(one.get("nickname") or acc),
                    "level": level_of(one.get("level")),
                    "pwd_enc": str(one.get("pwd_enc") or ""),
                    "avatar": str(one.get("avatar") or ""),
                    "created_at": str(one.get("created_at") or ""),
                    "last_login": str(one.get("last_login") or ""),
                    "login_count": int(one.get("login_count") or 0),
                    "login_history": [str(x) for x in hist][-HISTORY_MAX:],
                }
            )
        return out

    def all(self) -> list[dict]:
        """全部账号（按 users.json 里的顺序，已归一化字段）。

        ★ v1.0.26：**每次都从磁盘读**（`_read_payload()`），绝不拿内存里的旧列表充数 ——
          这是"另一个实例登录了 111，这边刷新就能看到"的前提。
        """
        return self._normalize_users(self._read_payload())

    def reload_from_disk(self) -> list[dict]:
        """★ v1.0.26：**强制重新从磁盘读** `data/users.json`（管理面板刷新的唯一入口）。

        管理面板的「刷新」按钮 + 每 2 秒的自动刷新都调用它；返回归一化后的账号列表。
        `reload_count` / `reload_at` 每次都会 +1 / 更新（单测用它断言"真的重读了磁盘"）。
        这里**故意不缓存**：文件被另一个进程改写（比如 111 在别处登录了）也能立刻看到。

        唯一例外：读到**坏文件**（比如别的程序正写到一半）时**保留上一次的数据**并记
        `reload_error` —— 否则表格会瞬间清空，看起来像"账号全没了"。
        """
        with self._lock:
            self.reload_count += 1
            self.reload_at = now_text()
            try:
                users = self.all()
            except Exception as exc:  # noqa: BLE001
                self.reload_error = str(exc)
                self._log("warning", "重新读取 data/users.json 失败：%s", exc)
                return list(self._snapshot or [])
            if not users and self._snapshot and self.path.exists() and not self._payload_ok(self.path):
                self.reload_error = "data/users.json 暂时读不出来（可能正被写入）→ 保留上一次数据"
                self._log("warning", "重新读取 data/users.json 得到一个坏文件（忽略本次，保留上一次数据）")
                return list(self._snapshot)
            self.reload_error = ""
            self._snapshot = users
            return users

    def accounts(self) -> list[str]:
        return [u["account"] for u in self.all()]

    def get(self, account: str) -> dict | None:
        acc = str(account or "").strip()
        if not acc:
            return None
        for u in self.all():
            if u["account"] == acc:
                return u
        return None

    def count(self) -> int:
        return len(self.all())

    def plain_password(self, account: str) -> str:
        """**明文**密码（只有「开发程序员」的管理面板/工具会用到）。"""
        user = self.get(account)
        return self.decrypt(user["pwd_enc"], user["account"]) if user else ""

    def history(self, account: str) -> list[str]:
        user = self.get(account)
        return list(user.get("login_history") or []) if user else []

    def avatar_abs(self, user: dict) -> Path | None:
        """头像的绝对路径（配置里存的是相对运行目录的路径）。"""
        rel = str((user or {}).get("avatar") or "").strip()
        if not rel:
            return None
        p = Path(rel)
        return p if p.is_absolute() else (self.root / p)

    def avatar_file(self, account: str) -> Path | None:
        user = self.get(account)
        p = self.avatar_abs(user or {})
        return p if p is not None and p.exists() else None

    # ---------- 写 ----------
    def _save_users(self, users: list[dict]) -> bool:
        self._backup()
        payload = {"version": DATA_VERSION, "key_hint": KEY_HINT, "users": users}
        return self._atomic_write(self.path, payload)

    def _update_user(self, account: str, patch: dict) -> tuple[bool, str]:
        acc = str(account or "").strip()
        with self._lock:
            users = self.all()
            hit = next((u for u in users if u["account"] == acc), None)
            if hit is None:
                return False, f"没有这个账号：{acc or '（空）'}"
            hit.update(patch)
            # 主键（account）**永远不允许被改**：patch 里就算带了也丢掉
            hit["account"] = acc
            if not self._save_users(users):
                return False, "保存 data/users.json 失败（文件被占用？）"
        return True, f"已更新账号 {acc}"

    def set_nickname(self, account: str, nickname: str) -> tuple[bool, str]:
        name = str(nickname or "").strip()
        if not name:
            return False, "昵称不能为空"
        if len(name) > 24:
            return False, "昵称最多 24 个字"
        return self._update_user(account, {"nickname": name})

    def set_password(self, account: str, new_password: str, old_password: str | None = None) -> tuple[bool, str]:
        """改密码。传了 old_password 就先校验（普通账号必须；开发程序员可不传）。"""
        acc = str(account or "").strip()
        user = self.get(acc)
        if user is None:
            return False, f"没有这个账号：{acc}"
        pwd = str(new_password if new_password is not None else "")
        if not pwd:
            return False, "新密码不能为空"
        if old_password is not None:
            if self.decrypt(user["pwd_enc"], acc) != str(old_password):
                return False, "旧密码不对"
        return self._update_user(acc, {"pwd_enc": self.encrypt(pwd, acc)})

    def verify(self, account: str, password: str) -> bool:
        user = self.get(account)
        if user is None:
            return False
        return self.decrypt(user["pwd_enc"], user["account"]) == str(password if password is not None else "")

    def add(self, account: str, password: str = "", nickname: str = "", level: str = "member") -> tuple[bool, str]:
        """新增账号（账号是主键，不能和已有的重复）。"""
        acc = str(account or "").strip()
        if not acc:
            return False, "账号不能为空"
        if len(acc) > 32:
            return False, "账号最多 32 个字符"
        if not acc.isalnum() and not all(not c.isspace() for c in acc):
            return False, "账号不能带空格"
        with self._lock:
            users = self.all()
            if any(u["account"] == acc for u in users):
                return False, f"账号 {acc} 已经存在了"
            users.append(self._new_user(acc, nickname or acc, level, password or DEFAULT_PASSWORD))
            if not self._save_users(users):
                return False, "保存 data/users.json 失败（文件被占用？）"
        return True, f"已新增账号 {acc}（{level_cn(level)}）"

    def update(self, account: str, nickname: str | None = None, level: str | None = None,
               password: str | None = None) -> tuple[bool, str]:
        """改昵称 / 等级 / 密码（**绝不改 account** —— 主键）。"""
        acc = str(account or "").strip()
        if self.get(acc) is None:
            return False, f"没有这个账号：{acc}"
        patch: dict = {}
        if nickname is not None:
            name = str(nickname).strip()
            if not name:
                return False, "昵称不能为空"
            patch["nickname"] = name
        if level is not None:
            patch["level"] = level_of(level)
        if password is not None:
            if not str(password):
                return False, "密码不能为空"
            patch["pwd_enc"] = self.encrypt(str(password), acc)
        if not patch:
            return False, "没有要改的内容"
        patch.pop("account", None)          # 双保险：主键不可改
        return self._update_user(acc, patch)

    def delete(self, account: str, actor: str = "") -> tuple[bool, str]:
        """删除账号。`actor` 是**操作者**账号：删除自己一律拒绝（用户要求）。"""
        acc = str(account or "").strip()
        if actor and str(actor).strip() == acc:
            return False, "不能删除自己（当前登录的账号）"
        with self._lock:
            users = self.all()
            hit = next((u for u in users if u["account"] == acc), None)
            if hit is None:
                return False, f"没有这个账号：{acc or '（空）'}"
            if len(users) <= 1:
                return False, "至少要留一个账号"
            keep = [u for u in users if u["account"] != acc]
            if not self._save_users(keep):
                return False, "保存 data/users.json 失败（文件被占用？）"
        return True, f"已删除账号 {acc}（{hit.get('nickname') or ''}）"

    def set_avatar(self, account: str, src: str | Path) -> tuple[bool, str]:
        """换头像：把用户选的图片**复制**到 data/users_avatars/<账号>.<扩展名>。"""
        acc = str(account or "").strip()
        user = self.get(acc)
        if user is None:
            return False, f"没有这个账号：{acc}"
        try:
            sp = Path(src).expanduser()
        except Exception:  # noqa: BLE001
            return False, "头像路径不对"
        if not sp.exists() or not sp.is_file():
            return False, f"找不到这个图片文件：{sp}"
        ext = sp.suffix.lower()
        if ext not in AVATAR_EXTS:
            return False, "头像只支持 png / jpg / jpeg / webp / gif / bmp"
        try:
            self.avatar_dir.mkdir(parents=True, exist_ok=True)
            dst = self.avatar_dir / f"{acc}{ext}"
            shutil.copyfile(sp, dst)
            # 换了扩展名的话，把老文件删掉（避免同一账号两张头像）
            old = self.avatar_abs(user)
            if old is not None and old.exists() and old.name != dst.name:
                try:
                    old.unlink()
                except Exception:  # noqa: BLE001
                    pass
            rel = f"{AVATAR_DIR}/{dst.name}"
            ok, msg = self._update_user(acc, {"avatar": rel})
            if not ok:
                return False, msg
        except Exception as exc:  # noqa: BLE001
            return False, f"保存头像失败：{exc}"
        return True, f"头像已更新：{rel}"

    def login(self, account: str, password: str) -> tuple[bool, dict]:
        """登录：成功 → 记 last_login / login_count / login_history（最近 20 条）。

        ★ v1.0.26（实时性）：登录痕迹**当场同步落盘** ——
          `_update_user()` → `_save_users()` → `_atomic_write()`（临时文件 + fsync + os.replace）
          全部在返回前做完，**没有任何延迟写/后台写**。所以另一个实例（或同一实例的另一个窗口）
          只要重读 `data/users.json`（管理面板每 2 秒 `reload_from_disk()`）就能立刻看到。
          返回前还会**回读磁盘核对**一次：万一没写进去（文件被占用/被还原），写 WARNING 日志留证据。
        """
        acc = str(account or "").strip()
        user = self.get(acc)
        if user is None:
            return False, {"error": "账号或密码错误"}
        if self.decrypt(user["pwd_enc"], acc) != str(password if password is not None else ""):
            # ★ 密码错误**不记录**任何登录痕迹（用户口径 + 单测断言）
            return False, {"error": "账号或密码错误"}
        stamp = now_text()
        hist = list(user.get("login_history") or [])
        hist.append(stamp)
        ok, _msg = self._update_user(
            acc,
            {
                "last_login": stamp,
                "login_count": int(user.get("login_count") or 0) + 1,
                "login_history": hist[-HISTORY_MAX:],
            },
        )
        if not ok:
            return False, {"error": "登录成功但保存登录记录失败（data/users.json 被占用？）"}
        fresh = self.get(acc) or user
        # ★ v1.0.26：回读磁盘确认"已经落盘"（不是只写在内存里）
        if str(fresh.get("last_login") or "") != stamp:
            self._log("warning",
                      "登录痕迹回读核对不一致：内存 %s / 磁盘 %s（data/users.json 可能被占用）",
                      stamp, fresh.get("last_login"))
        return True, fresh

    def record_login(self, account: str) -> tuple[bool, dict]:
        """只补记登录痕迹（外部已经校验过密码时用）。"""
        user = self.get(account)
        if user is None:
            return False, {"error": f"没有这个账号：{account}"}
        stamp = now_text()
        hist = list(user.get("login_history") or [])
        hist.append(stamp)
        ok, _msg = self._update_user(
            account,
            {
                "last_login": stamp,
                "login_count": int(user.get("login_count") or 0) + 1,
                "login_history": hist[-HISTORY_MAX:],
            },
        )
        return ok, (self.get(account) or user)

    # ---------- 登录状态（记住我） ----------
    def read_login_state(self) -> dict:
        try:
            if self.state_path.exists():
                data = json.loads(self.state_path.read_text(encoding="utf-8", errors="replace"))
                if isinstance(data, dict):
                    return {
                        "last_account": str(data.get("last_account") or ""),
                        "remember": bool(data.get("remember", True)),
                        "updated_at": str(data.get("updated_at") or ""),
                    }
        except Exception as exc:  # noqa: BLE001
            self._log("debug", "读取 data/login_state.json 失败：%s", exc)
        return {"last_account": "", "remember": True, "updated_at": ""}

    def save_login_state(self, account: str, remember: bool = True) -> bool:
        """记住上次登录的账号（`remember=true` 时登录窗口会自动填账号 + 密码）。"""
        payload = {
            "last_account": str(account or ""),
            "remember": bool(remember),
            "updated_at": now_text(),
        }
        return self._atomic_write(self.state_path, payload)

    def auto_login(self) -> tuple[str, str]:
        """登录窗口用的"上次登录"信息 → (账号, 明文密码)。

        ★ 密码**不落在 login_state.json 里**（那里只有 last_account）：
          记住我 = 允许程序到这个账号自己的记录里取密码 → 实现"一键登录"。
        """
        state = self.read_login_state()
        acc = str(state.get("last_account") or "")
        if not acc or not state.get("remember", True):
            return "", ""
        if self.get(acc) is None:
            return acc, ""
        return acc, self.plain_password(acc)


# ------------------------------------------------------------
#  默认实例（界面 / 智能体共用一个）
# ------------------------------------------------------------
_DEFAULT: dict = {"store": None}


def get_store(root: str | Path | None = None, logger=None) -> UserStore:
    """拿默认 UserStore（`root` 传了就换成这个根目录，测试用）。"""
    if root is not None:
        _DEFAULT["store"] = UserStore(root, logger)
        return _DEFAULT["store"]
    store = _DEFAULT.get("store")
    if not isinstance(store, UserStore):
        store = UserStore(None, logger)
        _DEFAULT["store"] = store
    elif logger is not None and store.log is None:
        store.log = logger
    return store


def set_store(store: UserStore | None) -> None:
    """替换默认实例（测试用）。"""
    _DEFAULT["store"] = store


def default_developer(store: UserStore | None = None) -> dict | None:
    """找开发程序员账号（`--selftest` / `--no-login` 跳过登录时当作当前身份）。"""
    st = store or get_store()
    users = st.all()
    for u in users:
        if is_developer(u.get("level")):
            return u
    return users[0] if users else None
