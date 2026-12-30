"""按 profile 目录**精准**结束本项目自己启动的浏览器进程（v1.5.0 强制停止第 2 层）。

安全第一（用户明确要求「绝不许误杀用户其它 Chrome/Edge 窗口」）：
    ★ 只认命令行里 **`--user-data-dir` 的值与目标 profile 路径完全相等** 的进程；
    ★ 目标 profile 必须是绝对路径、不能是浏览器默认数据目录、路径长度要够（防手滑写成 C:\\）；
    ★ 只处理 chrome.exe / msedge.exe / chromium.exe；
    ★ 拿不准（枚举失败、路径不合法）就**什么都不杀**，只写日志。

第 1 层（关上下文）正常工作时，这里根本不会被调用；它是"保证一定停得下来"的兜底。
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
import time

BROWSER_IMAGES = ("chrome.exe", "msedge.exe", "chromium.exe")

# 浏览器自己的默认数据目录：万一有人把 profile 指到这里，也绝不按它去杀进程
DEFAULT_USER_DATA = (
    r"\appdata\local\google\chrome\user data",
    r"\appdata\local\microsoft\edge\user data",
    r"\appdata\local\chromium\user data",
    r"\appdata\roaming\mozilla\firefox",
)

_UDD_RE = re.compile(r"""--user-data-dir=(?P<q>["']?)(?P<path>[^"']+)(?P=q)""", re.IGNORECASE)
_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def norm_path(path) -> str:
    """把路径规整成可比较的形式：绝对路径 + 小写 + 统一反斜杠 + 去掉尾部斜杠。"""
    try:
        p = os.path.abspath(str(path or "").strip().strip('"').strip("'"))
    except Exception:  # noqa: BLE001
        p = str(path or "").strip()
    p = p.replace("/", "\\")
    p = os.path.normpath(p) if p else ""
    return os.path.normcase(p).rstrip("\\")


def profile_from_cmdline(cmdline: str) -> str:
    """从命令行里抠出 --user-data-dir 的值（没有就返回空串）。"""
    if not cmdline:
        return ""
    m = _UDD_RE.search(cmdline)
    if not m:
        return ""
    return norm_path(m.group("path"))


def is_safe_profile(profile) -> tuple[bool, str]:
    """这个 profile 路径能不能拿来杀进程？（安全阀）"""
    raw = str(profile or "").strip()
    if not raw:
        return False, "profile 路径为空"
    norm = norm_path(raw)
    if not norm or len(norm) < 8:
        return False, f"profile 路径太短，不敢按它杀进程：{raw!r}"
    if not re.match(r"^[a-z]:\\", norm):
        return False, f"profile 不是绝对路径，不敢按它杀进程：{raw!r}"
    if norm.rstrip("\\") in (norm_path("C:\\"),):
        return False, "profile 是盘符根目录，拒绝"
    for bad in DEFAULT_USER_DATA:
        if norm.endswith(norm_path(bad)):
            return False, f"profile 指向浏览器默认数据目录，拒绝：{raw}"
    return True, ""


# --------------------------------------------------------------------------
#  进程枚举
# --------------------------------------------------------------------------
def _run(cmd: list[str], timeout: float = 8.0) -> str:
    try:
        out = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout,
            creationflags=_CREATE_NO_WINDOW, errors="replace",
        )
        return out.stdout or ""
    except Exception:  # noqa: BLE001
        return ""


def _list_by_wmic() -> list[tuple[int, str]]:
    """wmic：本机实测 60~110 毫秒，比 PowerShell CIM 快 20 倍（但新系统可能已移除）。"""
    where = " or ".join(f"name='{img}'" for img in BROWSER_IMAGES)
    out = _run(["wmic", "process", "where", where, "get", "processid,commandline", "/format:csv"])
    rows: list[tuple[int, str]] = []
    for line in out.splitlines():
        line = line.strip()
        if not line or line.lower().startswith("node,"):
            continue
        parts = line.split(",")
        if len(parts) < 3:
            continue
        pid_txt = parts[-1].strip().strip('"')
        if not pid_txt.isdigit():
            continue
        cmd = ",".join(parts[1:-1]).strip().strip('"')
        rows.append((int(pid_txt), cmd))
    return rows


def _list_by_cim() -> list[tuple[int, str]]:
    """PowerShell + Get-CimInstance：慢（约 2 秒）但一定在。"""
    import json

    filt = " or ".join(f"Name='{img}'" for img in BROWSER_IMAGES)
    ps = (
        f"Get-CimInstance Win32_Process -Filter \"{filt}\" | "
        "Select-Object ProcessId,CommandLine | ConvertTo-Json -Compress"
    )
    out = _run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps], timeout=25.0).strip()
    if not out:
        return []
    try:
        data = json.loads(out)
    except Exception:  # noqa: BLE001
        return []
    if isinstance(data, dict):
        data = [data]
    rows: list[tuple[int, str]] = []
    for item in data:
        try:
            rows.append((int(item.get("ProcessId") or 0), str(item.get("CommandLine") or "")))
        except Exception:  # noqa: BLE001
            continue
    return rows


def list_browser_processes() -> tuple[list[tuple[int, str]], str]:
    """列出本机浏览器进程 [(pid, 命令行)]，返回 (列表, 用的哪种办法)。"""
    rows = _list_by_wmic()
    if rows:
        return rows, "wmic"
    rows = _list_by_cim()
    if rows:
        return rows, "cim"
    return [], "none"


def pids_for_profile(profile, logger: logging.Logger | None = None) -> list[int]:
    """找出**命令行 --user-data-dir 与本 profile 完全相等**的浏览器进程 PID。"""
    pids, _root = pids_and_root_for_profile(profile, logger)
    return pids


def pids_and_root_for_profile(profile, logger: logging.Logger | None = None) -> tuple[list[int], int | None]:
    """同上，另外给出"主进程"PID（命令行里没有 --type= 的那个）。

    ★ 只 taskkill 主进程 + /T 就能带走整棵进程树，比逐个 PID 杀快 3 倍
      （实测 0.42 秒 → 0.1 秒），从而保证点停止后 1 秒内线程能退出。
    """
    safe, why = is_safe_profile(profile)
    if not safe:
        if logger is not None:
            logger.warning("强制停止：%s（不杀任何浏览器进程）", why)
        return [], None
    want = norm_path(profile)
    rows, how = list_browser_processes()
    if how == "none":
        if logger is not None:
            logger.warning("强制停止：枚举不到进程列表（wmic/Get-CimInstance 都不可用），跳过第 2 层杀进程")
        return [], None
    hits: list[int] = []
    root: int | None = None
    for pid, cmd in rows:
        if not pid or profile_from_cmdline(cmd) != want:
            continue
        hits.append(pid)
        if root is None and "--type=" not in cmd:
            root = pid
    if logger is not None and not hits:
        logger.info("强制停止：按 profile 匹配到 0 个浏览器进程（枚举方式 %s，共 %d 个浏览器进程）", how, len(rows))
    return hits, root


def kill_pids(pids: list[int], logger: logging.Logger | None = None) -> list[int]:
    """taskkill /PID <pid> /PID <pid> … /T /F：**一次调用**结束整棵进程树。

    ★ 实测：6 个 PID 分 6 次 taskkill 要 0.31~0.42 秒，合成一次只要 ~0.06 秒 ——
      这是"点停止后 1 秒内线程必须退出"的关键。
    """
    uniq = [int(p) for p in dict.fromkeys(int(p) for p in pids if p)]
    if not uniq:
        return []
    cmd = ["taskkill"]
    for pid in uniq:
        cmd += ["/PID", str(pid)]
    cmd += ["/T", "/F"]
    out = _run(cmd, timeout=15.0)
    low = out.lower()
    if ("成功" in out) or ("success" in low) or ("已终止" in out) or ("terminated" in low):
        return uniq
    if logger is not None:
        logger.debug("taskkill 的输出：%s", " ".join(out.split())[:200])
    return []


def _kill_one(pid: int, logger: logging.Logger | None = None) -> bool:
    """兜底：只杀一个 PID。"""
    return bool(kill_pids([pid], logger))


def kill_browsers_for_profile(profile, logger: logging.Logger | None = None) -> tuple[list[int], str]:
    """第 2 层入口：按 profile 精确杀浏览器进程。返回 (被杀 PID 列表, profile 短名)。

    ★ 一次 taskkill 把所有匹配到的 PID 连树一起结束（实测 0.05~0.15 秒）；
      然后**确认清零**：taskkill 返回成功之后，偶尔还有几个子进程（渲染/crashpad）
      要过几秒才真正退出，这里最多再盯 1.5 秒补杀，保证"停止后不留 chrome 进程"。
    """
    pids, _root = pids_and_root_for_profile(profile, logger)
    if not pids:
        return [], str(profile)
    t0 = time.time()
    killed = kill_pids(pids, logger)
    # 确认清零（补杀）
    left = pids_for_profile(profile, None)
    while left and time.time() - t0 < 1.5:
        time.sleep(0.1)
        extra = kill_pids(left, logger)
        killed.extend(p for p in extra if p not in killed)
        left = pids_for_profile(profile, None)
    if logger is not None:
        logger.warning(
            "已强制结束 %d 个进程（用时 %.2f 秒，剩余 %d 个）", len(killed), time.time() - t0, len(left)
        )
    return killed, str(profile)
