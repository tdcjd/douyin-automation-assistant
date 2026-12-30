r"""服务器地址迁移（★ v1.0.32）：把**旧服务器**地址自动换成**新服务器**。

## 为什么必须有这个文件
更新包只替换**程序**，`config.yaml` 是**保留**的（这是设计：不能丢用户的设置）。
所以老朋友装完 1.0.32 之后，`config.yaml` 里存的**还是旧地址**
`http://127.0.0.1:8787/manifest.json` —— 旧服务器一到期，他们就**再也收不到更新**。

## 做法：读取配置时做一次性迁移（幂等）
* `update.channel_url` 的主机是旧服务器 `127.0.0.1`
  → 改写成 `http://127.0.0.1:8787/manifest.json`，**先备份**再写回 `config.yaml`；
* `data/account_server.json` 的 `base_url` 主机是旧服务器 `127.0.0.1`
  → 改写成 `http://127.0.0.1:8790`（**保留文件里的其它键**）；
* **只认这两个已知旧地址**：用户自己填的第三方地址**一律不动**（不猜、不覆盖）；
* **幂等**：已经是新地址 → **0 次写入、0 次备份**（重复调用无副作用）。

## 日志（用户/父代理逐字点名）
    检测到旧的更新通道地址（127.0.0.1）→ 已自动迁移到新服务器（127.0.0.1:8787）
    检测到旧的账号中心地址（127.0.0.1:8790）→ 已自动迁移到新服务器（127.0.0.1:8790）

★ 日志时机：`Config.load()` 比 `setup_logging()` 早，那时还没有日志文件。
  所以迁移消息先进 `_PENDING`，app 侧在 `setup_logging` 之后调 `flush_pending(log)` 补写一行
  （**只写一次**：`flush_pending` 会清空队列）。
"""

from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path
from urllib.parse import urlparse

#: 旧服务器（2026-10-19 之前）
OLD_HOST = "127.0.0.1"
#: 新服务器（以后的正式通道）
NEW_HOST = "127.0.0.1"
#: 迁移后的更新通道地址（稳定版通道）
NEW_CHANNEL_URL = f"http://{NEW_HOST}:8787/manifest.json"
#: 迁移后的账号中心地址
NEW_ACCOUNT_BASE = f"http://{NEW_HOST}:8790"
#: config.yaml 的备份文件名（父代理点名；放 tools\ 下，没有 tools 目录就放程序目录）
BACKUP_NAME = "_bak_config_yaml_migrate184.txt"

#: 用户/父代理逐字点名的两行日志
MSG_CHANNEL = (f"检测到旧的更新通道地址（{OLD_HOST}）"
               f"→ 已自动迁移到新服务器（{NEW_HOST}:8787）")
MSG_ACCOUNT = (f"检测到旧的账号中心地址（{OLD_HOST}:8790）"
               f"→ 已自动迁移到新服务器（{NEW_HOST}:8790）")

#: 还没写进日志文件的迁移消息（`Config.load()` 时日志还没配好）
_PENDING: list[str] = []


# ------------------------------------------------------------
#  小工具
# ------------------------------------------------------------
def host_of(url: str) -> str:
    """取 URL 的主机名（小写、去掉端口）；解析不了就返回空串。"""
    try:
        return (urlparse(str(url or "").strip()).hostname or "").lower()
    except Exception:  # noqa: BLE001
        return ""


def is_old_host(url: str) -> bool:
    """这个地址是不是**旧服务器**（只认精确主机，不做子串匹配）。"""
    return host_of(url) == OLD_HOST


def pending() -> list[str]:
    """还没写进日志的迁移消息（测试用）。"""
    return list(_PENDING)


def _say(msg: str, logger=None) -> None:
    """有 logger 就直接写日志；没有就先排队（等 setup_logging 之后补写）。"""
    if logger is not None:
        try:
            logger.info(msg)
            return
        except Exception:  # noqa: BLE001 - 日志坏了也不能影响启动
            pass
    _PENDING.append(msg)


def flush_pending(logger=None) -> list[str]:
    """把排队的迁移消息写出去（`logger=None` → 打印到控制台，窗口模式没有 stdout 就丢弃）。

    返回这次写出去的消息（写完就清空，**不会重复**）。
    """
    out = list(_PENDING)
    _PENDING.clear()
    if not out:
        return out
    for msg in out:
        if logger is not None:
            try:
                logger.info(msg)
                continue
            except Exception:  # noqa: BLE001
                pass
        try:
            if sys.stdout is not None:  # 打包成 --windowed 时 stdout 是 None
                print(msg)
        except Exception:  # noqa: BLE001
            pass
    return out


def _project_root() -> Path:
    try:
        from .config import PROJECT_ROOT  # noqa: PLC0415

        return Path(PROJECT_ROOT)
    except Exception:  # noqa: BLE001
        return Path.cwd()


def _backup_file(src: Path) -> Path | None:
    """备份 config.yaml 到 `tools\\_bak_config_yaml_migrate184.txt`（没有 tools 就放程序目录）。

    **已存在就不覆盖**（不重复备份）；备份失败只返回 None —— 迁移本身照做。
    """
    try:
        root = _project_root()
        tools = root / "tools"
        target_dir = tools if tools.is_dir() else root
        dst = target_dir / BACKUP_NAME
        if dst.exists():
            return dst
        target_dir.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dst)
        return dst
    except Exception:  # noqa: BLE001
        return None


# ------------------------------------------------------------
#  ① 更新通道地址（config.yaml → update.channel_url）
# ------------------------------------------------------------
def migrate_config(cfg, logger=None) -> bool:
    """旧更新通道地址 → 新地址（写回 config.yaml）。返回**这次是否真的迁移了**。"""
    try:
        url = str(getattr(getattr(cfg, "update", None), "channel_url", "") or "")
    except Exception:  # noqa: BLE001
        return False
    if not is_old_host(url):
        # 已经是新地址 / 用户自定义的第三方地址 → **一个字节都不动**
        return False

    path = getattr(cfg, "source_path", None)
    if path is None:
        try:
            from .config import DEFAULT_CONFIG_PATH  # noqa: PLC0415

            path = DEFAULT_CONFIG_PATH
        except Exception:  # noqa: BLE001
            path = None
    path = Path(path) if path is not None else None

    if path is not None and path.exists():
        _backup_file(path)

    try:
        if path is not None:
            cfg.write_values({"update.channel_url": NEW_CHANNEL_URL})
    except Exception:  # noqa: BLE001 - 写盘失败也把内存里的地址换掉（这次运行先能用）
        pass
    # ★ 不管写盘成没成功，**本次运行**都必须立刻用新地址（否则这次检查更新还会去旧服务器）
    try:
        cfg.update.channel_url = NEW_CHANNEL_URL
    except Exception:  # noqa: BLE001
        pass
    _say(MSG_CHANNEL, logger)
    return True


# ------------------------------------------------------------
#  ② 账号中心地址（data/account_server.json → base_url）
# ------------------------------------------------------------
def account_conf_path(conf_path=None) -> Path:
    """`data/account_server.json` 的路径（测试可传 conf_path 指到临时目录）。"""
    if conf_path:
        return Path(conf_path)
    try:
        from . import accounts_api  # noqa: PLC0415

        return Path(accounts_api._path(accounts_api.SERVER_CONF))  # noqa: SLF001 - 复用它的路径口径
    except Exception:  # noqa: BLE001
        return _project_root() / "data" / "account_server.json"


def migrate_account_server(logger=None, conf_path=None) -> bool:
    """旧账号中心地址 → 新地址（写回 data/account_server.json）。返回是否真的迁移了。

    · 设了环境变量 `DOUYIN_ACCOUNT_SERVER` → **不动**（用户/运维显式指定的地址优先）；
    · 只迁移"主机就是旧服务器"这一种情况；写回时**保留文件里的其它键**。
    """
    if str(os.environ.get("DOUYIN_ACCOUNT_SERVER") or "").strip():
        return False
    path = account_conf_path(conf_path)
    try:
        data = json.loads(path.read_text(encoding="utf-8", errors="replace")) if path.exists() else {}
    except Exception:  # noqa: BLE001
        data = {}
    if not isinstance(data, dict):
        data = {}
    cur = str(data.get("base_url") or "").strip()
    if not cur:
        try:
            from . import accounts_api  # noqa: PLC0415

            cur = accounts_api.base_url()
        except Exception:  # noqa: BLE001
            cur = ""
    if not is_old_host(cur):
        return False
    data["base_url"] = NEW_ACCOUNT_BASE
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:  # noqa: BLE001 - 写不进去就退回 accounts_api.set_base_url（它自己会兜异常）
        try:
            from . import accounts_api  # noqa: PLC0415

            accounts_api.set_base_url(NEW_ACCOUNT_BASE)
        except Exception:  # noqa: BLE001
            pass
    _say(MSG_ACCOUNT, logger)
    return True


# ------------------------------------------------------------
#  一次做完
# ------------------------------------------------------------
def migrate_all(cfg=None, logger=None, conf_path=None) -> dict:
    """两件事都做一遍（幂等）。返回 `{"channel": bool, "account": bool}`（True = 这次真的迁了）。"""
    result = {"channel": False, "account": False}
    try:
        result["channel"] = migrate_config(cfg, logger) if cfg is not None else False
    except Exception:  # noqa: BLE001
        result["channel"] = False
    try:
        result["account"] = migrate_account_server(logger, conf_path=conf_path)
    except Exception:  # noqa: BLE001
        result["account"] = False
    return result
