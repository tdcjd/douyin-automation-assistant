"""登录态持久化加强（★ v1.5.4，用户要求："能不能加强一下账号库中登录态的持续时间"）。

三件事：
    1) **定期快照**：每天首次运行某账号（或每隔 N 小时，可配 browser.login_backup_interval_hours）时，
       把这个账号 profile 里**与登录态相关的关键文件**增量备份到
       `accounts/<id>/state_backup/<时间戳>/`：
           Cookies / Cookies-journal / Local Storage/ / Session Storage/ / Preferences / Login Data
       只备份、**绝不动原文件**；只保留最近 browser.login_backup_keep（默认 5）份，更旧的自动清掉；
       每次都会更新 `state_backup/index.json`。
    2) **自动恢复**：登录态失效且存在有效快照时，把最新快照的关键文件拷回 profile
       （**必须在浏览器没运行时做**，调用方负责先关浏览器），然后重新检测登录；
       恢复成功打 `已用快照恢复登录态（快照时间 …）`。
    3) **不自己弄坏登录态**：
       · 本模块只做"拷出来 / 拷回去"，从不删除 profile 里的任何文件；
       · 启动浏览器前清掉上一次 force-kill 留下的 SingletonLock / SingletonCookie /
         SingletonSocket / lockfile 残留（这是登录态"莫名丢失"的常见原因之一）。

安全约定（★ 很重要）：
    · 只有当 profile 目录形如 `accounts/<账号id>/profile` 时才做快照/恢复 ——
      这样绝不会在项目根目录、用户其它目录里凭空造出 state_backup 目录；
    · 全部路径都通过参数传入，单测只在临时目录里跑，**不碰用户真实 profile**。
"""

from __future__ import annotations

import json
import shutil
import time
from datetime import datetime
from pathlib import Path

#: 快照要备份的关键文件（名字 → 可能的相对路径，按先后顺序取第一个存在的）
#: 勾选依据：Chrome 的登录态 = Cookies + Local Storage（token）+ Session Storage；
#: Preferences / Login Data 是辅助（有些站点把状态记在这里）。
SNAPSHOT_ITEMS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("Cookies", ("Default/Network/Cookies", "Network/Cookies", "Cookies")),
    ("Cookies-journal", ("Default/Network/Cookies-journal", "Network/Cookies-journal", "Cookies-journal")),
    ("Local Storage", ("Default/Local Storage", "Local Storage")),
    ("Session Storage", ("Default/Session Storage", "Session Storage")),
    ("Preferences", ("Default/Preferences", "Preferences")),
    ("Login Data", ("Default/Login Data", "Login Data")),
)

#: 上一次被强制杀掉（force-kill）之后会残留的锁文件 —— 启动浏览器前必须清掉，
#: 否则 Chrome 可能认为"用户目录正被占用"，或者干脆不写回 Cookies（登录态就"丢了"）。
LOCK_NAMES = ("SingletonLock", "SingletonCookie", "SingletonSocket", "lockfile", "lockfile.lock")

#: 索引文件名（放在 state_backup/index.json）
INDEX_NAME = "index.json"
#: 快照目录名
BACKUP_DIRNAME = "state_backup"


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def account_dir_of(profile_dir) -> Path | None:
    """从 profile 目录反推账号目录：只有 `.../accounts/<id>/profile` 这种形状才算。

    返回 None = 这不是账号库里的 profile（例如老版本根目录的 .browser-profile）→
    调用方**跳过**快照，避免在用户其它目录里乱写东西。
    """
    try:
        p = Path(profile_dir)
    except Exception:  # noqa: BLE001
        return None
    if p.name != "profile":
        return None
    parent = p.parent
    if not parent.name or parent.name.startswith("_"):
        return None
    return parent


def backup_dir_of(profile_dir) -> Path | None:
    """快照根目录：`accounts/<id>/state_backup`（不是账号库 → None）。"""
    acc = account_dir_of(profile_dir)
    return (acc / BACKUP_DIRNAME) if acc is not None else None


def index_path_of(backup_dir) -> Path:
    return Path(backup_dir) / INDEX_NAME


def read_index(backup_dir) -> dict:
    """读 index.json（读不到 / 坏了都返回空结构，绝不抛异常）。"""
    try:
        p = index_path_of(backup_dir)
        if not p.exists():
            return {}
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _write_index(backup_dir: Path, data: dict) -> None:
    try:
        backup_dir.mkdir(parents=True, exist_ok=True)
        index_path_of(backup_dir).write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except Exception:  # noqa: BLE001
        pass


def snapshots_of(backup_dir) -> list[dict]:
    """index.json 里的快照清单（按时间新的在前）。"""
    data = read_index(backup_dir)
    items = data.get("snapshots")
    if not isinstance(items, list):
        return []
    out = [dict(x) for x in items if isinstance(x, dict) and x.get("path")]
    out.sort(key=lambda x: str(x.get("ts") or ""), reverse=True)
    return out


def latest_snapshot(profile_dir) -> dict | None:
    """最新的一份有效快照（目录真的存在、里面有文件）→ dict（含 path / ts）；没有就 None。"""
    bdir = backup_dir_of(profile_dir)
    if bdir is None:
        return None
    for rec in snapshots_of(bdir):
        try:
            d = Path(rec["path"])
            if not d.is_absolute():
                d = bdir.parent / rec["path"]
            if not d.is_dir():
                continue
            files = [f for f in (rec.get("files") or []) if (d / str(f)).exists()]
            if not files:
                continue
            rec = dict(rec)
            rec["dir"] = str(d)
            rec["files"] = files
            return rec
        except Exception:  # noqa: BLE001
            continue
    return None


# ============================================================
#  ① 快照
# ============================================================
def _collect_files(profile_dir: Path) -> list[tuple[str, Path]]:
    """找出这次要备份的 (相对路径, 源路径) 列表（存在才收）。"""
    out: list[tuple[str, Path]] = []
    for name, candidates in SNAPSHOT_ITEMS:
        for rel in candidates:
            src = profile_dir / rel
            try:
                if src.exists():
                    out.append((rel, src))
                    break
            except Exception:  # noqa: BLE001
                continue
    return out


def _copy_item(src: Path, dst: Path) -> int:
    """拷文件或整个目录（目录递归）。返回拷贝的条目数。"""
    if src.is_dir():
        n = 0
        dst.mkdir(parents=True, exist_ok=True)
        for child in src.rglob("*"):
            rel = child.relative_to(src)
            target = dst / rel
            if child.is_dir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(child, target)
                n += 1
        return n
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst)
    return 1


def should_snapshot(profile_dir, interval_hours: float = 24.0, now: float | None = None) -> bool:
    """现在该不该给这个账号做快照（距上次快照 >= interval_hours 小时）。

    interval_hours <= 0 表示"每次都做"。没有历史 → 做。
    """
    bdir = backup_dir_of(profile_dir)
    if bdir is None:
        return False
    data = read_index(bdir)
    last = data.get("last_snapshot_at")
    try:
        last_f = float(last)
    except (TypeError, ValueError):
        return True
    if last_f <= 0:
        return True
    hours = float(interval_hours or 0)
    if hours <= 0:
        return True
    cur = float(now if now is not None else time.time())
    return (cur - last_f) >= hours * 3600.0


def snapshot_login_state(
    profile_dir,
    keep: int = 5,
    logger=None,
    interval_hours: float = 24.0,
    force: bool = False,
    now: float | None = None,
) -> dict:
    """把登录态关键文件快照到 `accounts/<id>/state_backup/<时间戳>/`。

    返回 dict：ok / created / path / ts / files / removed / skipped（没做时给原因）。
    **只读 profile、只写 state_backup**；任何异常都吃掉并写一行日志，绝不中断任务。
    """

    def _log(level: str, msg: str, *args) -> None:
        if logger is None:
            return
        try:
            getattr(logger, level)("登录态快照：" + msg, *args)
        except Exception:  # noqa: BLE001
            pass

    try:
        profile = Path(profile_dir)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "created": False, "skipped": f"profile 路径不对：{exc}"}

    bdir = backup_dir_of(profile)
    if bdir is None:
        return {
            "ok": False,
            "created": False,
            "skipped": "这个用户目录不在账号库里（accounts/<id>/profile）→ 不快照",
        }
    if not profile.is_dir():
        return {"ok": False, "created": False, "skipped": f"profile 目录不存在：{profile}"}
    if not force and not should_snapshot(profile, interval_hours, now):
        return {"ok": True, "created": False, "skipped": f"距上次快照不到 {interval_hours:g} 小时"}

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    dest = bdir / stamp
    n = 1
    while dest.exists():
        n += 1
        dest = bdir / f"{stamp}-{n}"

    try:
        bdir.mkdir(parents=True, exist_ok=True)
        items = _collect_files(profile)
        if not items:
            return {"ok": False, "created": False, "skipped": "profile 里没有可备份的登录态文件"}
        dest.mkdir(parents=True, exist_ok=True)
        copied: list[str] = []
        entries = 0
        for rel, src in items:
            try:
                entries += _copy_item(src, dest / rel)
                copied.append(rel)
            except Exception as exc:  # noqa: BLE001
                _log("debug", "拷贝 %s 失败（跳过这一项）：%s", rel, exc)
        if not copied:
            shutil.rmtree(dest, ignore_errors=True)
            return {"ok": False, "created": False, "skipped": "关键文件一个都没拷成功"}

        data = read_index(bdir)
        recs = [x for x in (data.get("snapshots") or []) if isinstance(x, dict)]
        recs.append(
            {
                "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "epoch": float(now if now is not None else time.time()),
                "path": f"{BACKUP_DIRNAME}/{dest.name}",
                "files": copied,
                "entries": entries,
            }
        )
        recs.sort(key=lambda x: str(x.get("ts") or ""), reverse=True)

        # 保留最近 keep 份，更旧的自动清理（只删 state_backup 里的旧快照）
        removed: list[str] = []
        try:
            keep_n = max(1, int(keep or 5))
        except (TypeError, ValueError):
            keep_n = 5
        for old in recs[keep_n:]:
            try:
                d = Path(str(old.get("path") or ""))
                if not d.is_absolute():
                    d = bdir.parent / d
                if d.is_dir() and bdir in d.parents:
                    shutil.rmtree(d, ignore_errors=True)
                    removed.append(d.name)
            except Exception:  # noqa: BLE001
                pass
        recs = recs[:keep_n]

        data = {
            "account_dir": str(bdir.parent),
            "profile": str(profile),
            "keep": keep_n,
            "last_snapshot_at": float(now if now is not None else time.time()),
            "last_snapshot_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "snapshots": recs,
        }
        old = read_index(bdir)
        if isinstance(old.get("last_restore_at"), (int, float)):
            data["last_restore_at"] = old.get("last_restore_at")
            data["last_restore_time"] = old.get("last_restore_time", "")
        _write_index(bdir, data)

        _log(
            "info",
            "已备份登录态 → %s（%d 个文件/目录；保留最近 %d 份%s）",
            dest,
            len(copied),
            keep_n,
            f"，清理旧快照 {len(removed)} 份" if removed else "",
        )
        return {
            "ok": True,
            "created": True,
            "path": str(dest),
            "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "files": copied,
            "entries": entries,
            "removed": removed,
        }
    except Exception as exc:  # noqa: BLE001
        _log("debug", "快照失败（忽略，不影响任务）：%s", exc)
        return {"ok": False, "created": False, "skipped": f"快照出错：{exc}"}


# ============================================================
#  ② 恢复
# ============================================================
def restore_login_state(profile_dir, logger=None, snapshot: dict | None = None) -> dict:
    """把最新（或指定）快照的关键文件**拷回** profile。

    ⚠️ 调用方必须保证**浏览器已经关闭**（Chrome 运行时写回 Cookies 会被它覆盖回去）。
    返回 dict：ok / ts / files / message。只覆盖快照里有的那几项，不动别的文件。
    """

    def _log(level: str, msg: str, *args) -> None:
        if logger is None:
            return
        try:
            getattr(logger, level)(msg, *args)
        except Exception:  # noqa: BLE001
            pass

    try:
        profile = Path(profile_dir)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "message": f"profile 路径不对：{exc}"}

    rec = snapshot or latest_snapshot(profile)
    if not rec:
        return {"ok": False, "message": "没有可用的登录态快照", "ts": "", "files": []}
    src_dir = Path(str(rec.get("dir") or rec.get("path") or ""))
    if not src_dir.is_dir():
        return {"ok": False, "message": f"快照目录不存在：{src_dir}", "ts": "", "files": []}

    restored: list[str] = []
    for rel in rec.get("files") or []:
        rel_s = str(rel)
        src = src_dir / rel_s
        if not src.exists():
            continue
        try:
            _copy_item(src, profile / rel_s)
            restored.append(rel_s)
        except Exception as exc:  # noqa: BLE001
            _log("debug", "恢复 %s 失败（跳过）：%s", rel_s, exc)
    if not restored:
        return {"ok": False, "message": "快照里的文件都没恢复成功", "ts": str(rec.get("ts") or ""), "files": []}

    ts = str(rec.get("ts") or "")
    _log("info", "已用快照恢复登录态（快照时间 %s，共 %d 项）", ts, len(restored))
    bdir = backup_dir_of(profile)
    if bdir is not None:
        data = read_index(bdir)
        data["last_restore_at"] = time.time()
        data["last_restore_time"] = _now()
        data["last_restore_snapshot"] = ts
        _write_index(bdir, data)
    return {
        "ok": True,
        "ts": ts,
        "files": restored,
        "message": f"已用快照恢复登录态（快照时间 {ts}）",
    }


# ============================================================
#  ③ 锁文件清理（force-kill 残留）
# ============================================================
def lock_files_of(profile_dir) -> list[Path]:
    """profile 里现存的锁文件（SingletonLock 等）。"""
    out: list[Path] = []
    try:
        root = Path(profile_dir)
    except Exception:  # noqa: BLE001
        return out
    for name in LOCK_NAMES:
        for cand in (root / name, root / "Default" / name):
            try:
                if cand.exists() or cand.is_symlink():
                    out.append(cand)
            except Exception:  # noqa: BLE001
                continue
    return out


def clean_profile_locks(profile_dir, logger=None) -> list[str]:
    """启动浏览器**之前**清掉 force-kill 留下的锁文件，返回被清掉的文件名。

    只删这几个已知的锁文件，绝不碰 Cookies / Local Storage 等登录态文件。
    """
    removed: list[str] = []
    for p in lock_files_of(profile_dir):
        try:
            if p.is_dir():
                shutil.rmtree(p, ignore_errors=True)
            else:
                p.unlink()
            removed.append(p.name)
        except Exception:  # noqa: BLE001
            continue
    if removed and logger is not None:
        try:
            logger.info(
                "启动前清理了上次强制停止留下的锁文件：%s（这是登录态「莫名丢失」的常见原因之一）",
                "、".join(removed),
            )
        except Exception:  # noqa: BLE001
            pass
    return removed


def state_summary(profile_dir) -> dict:
    """给控制台 / 智能体看的登录态备份概况。"""
    bdir = backup_dir_of(profile_dir)
    if bdir is None:
        return {"enabled": False, "count": 0, "last": "", "dir": ""}
    recs = snapshots_of(bdir)
    data = read_index(bdir)
    return {
        "enabled": True,
        "count": len(recs),
        "last": str(recs[0].get("ts") if recs else ""),
        "last_restore": str(data.get("last_restore_time") or ""),
        "dir": str(bdir),
    }
