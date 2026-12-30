r"""客户端自动更新：检查 → 下载 → 由**独立更新器进程**替换程序（保留你自己的数据）。

设计要点（v1.4.3 重做）：
    · 服务器端有两个通道：
        stable（稳定版，发给朋友用，端口 8787）
        beta  （测试版，你自己先试，端口 8788）
      朋友那边的 config.yaml 里 update.channel_url 指向 stable，
      你自己的指向 beta —— 两边互不影响。
    · 更新时**只替换程序文件**（exe / _internal / 代码），
      accounts\（账号+登录态）、data\（目标库/常用问题/评论素材）、
      config.yaml、logs\、debug\ 一律**原样保留**，不用重新录入。
    · ★ 为什么要有"独立更新器进程"（douyin_auto/updater_ui.py）：
        老做法是主程序自己弹进度窗口、再生成一个 apply-update.cmd（robocopy）等进程退出后替换。
        问题是：主程序 os._exit(0) 时进度窗口跟着一起消失（用户看到"更新到一半窗口没了"），
        而 .cmd 脚本等 PID、抢文件占用、静默失败都不可控 → "更新了但版本没变"。
        现在改成：主程序点确认 → 启动**独立**的更新器进程（自己的 Tk 窗口，主程序退出它也不受影响）
        → 主程序立刻自杀 → 更新器等 PID 消失 → 自己解压替换 → 问用户要不要重启。
    · 只有"主体"（你）有发布权限（publish 脚本 + 服务器账号）；
      客户端只有"检查/应用更新"，没有上传能力。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

# 更新时要保留的（用户数据）—— 任何情况下都不覆盖、不删除
KEEP_ALWAYS = ("accounts", "data", "logs", "debug", "config.yaml", "selftest-result.txt")

# 替换文件时的临时备份后缀（替换成功后会删掉；失败会留着并说明）
BACKUP_SUFFIX = ".old-"


def _root() -> Path:
    """程序所在目录（打包后是 exe 目录，开发时是项目目录）。"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def local_version() -> str:
    """本进程所在程序的版本（打包后 = exe 版本，开发时 = 项目代码里的 VERSION）。"""
    try:
        from .version import VERSION

        return str(VERSION)
    except Exception:  # noqa: BLE001
        return "0.0.0"


def local_release_no() -> int:
    """★ v1.0：本进程所在程序的**发布序号**（RELEASE_NO，判断更新的权威依据）。

    为什么需要它：v1.0 的**显示版本**字面量比 1.5.10 小（1.0 < 1.5.10），
    只比版本号的话老客户端永远判不出"有新版本"。所以从 v1.0 起改成
    **先比 RELEASE_NO**（单调递增），服务端没有该字段时才退回比版本号。

    读不到（老代码 / 老 exe 里没有这个常量）→ 返回 0，调用方按"退回版本号比较"处理。
    """
    try:
        from .version import RELEASE_NO

        return int(RELEASE_NO)
    except Exception:  # noqa: BLE001
        return 0


def channel_version() -> str:
    """★ v1.0：**更新通道比较**用的版本号（CHANNEL_VERSION，如 1.5.11）。

    它必须严格大于上一版的通道版本（1.5.10），因为**老客户端只比版本号**：
    老 exe 里的 updater 拿到 manifest 的 version 就直接比大小，
    写 "1.0" 会被判成更旧 → 收不到更新。界面显示用的是另一个（VERSION="1.0"）。
    """
    try:
        from .version import CHANNEL_VERSION

        return str(CHANNEL_VERSION)
    except Exception:  # noqa: BLE001
        try:
            from .version import VERSION

            return str(VERSION)
        except Exception:  # noqa: BLE001
            return "0.0.0"


def _as_int(value) -> int:
    """把 manifest 里的 release_no 稳妥地转成 int（读不出/是脏数据 → 0）。"""
    try:
        return int(str(value).strip())
    except Exception:  # noqa: BLE001
        return 0


def decide_update(latest_ver: str, server_release_no, cur_ver: str, cur_release_no: int,
                  known: bool = True) -> tuple[bool, str]:
    """★ v1.0：**纯函数**版的"要不要更新"判断（单测直接调它，不开网络）。

    规则（顺序写死）：
      ① 服务端 manifest 带 release_no **且** 本地读得到当前 release_no：
         服务端 > 本地 → 有更新；相等或更小 → 没有更新（**不再看版本号**）；
      ② 服务端没有 release_no（老服务端）→ 退回老的**版本号比较**（保证兼容）；
      ③ 本地版本/序号都读不出来（known=False）→ 保守返回"有更新"（照老行为，让用户能重装）。

    返回 (has_update, how)，how 是判据：'release_no' / 'version' / 'unknown'。
    """
    if not known:
        return True, "unknown"
    try:
        cur_no = int(cur_release_no or 0)
    except Exception:  # noqa: BLE001
        cur_no = 0
    srv_no = _as_int(server_release_no)
    if srv_no > 0 and cur_no > 0:
        return bool(srv_no > cur_no), "release_no"
    return bool(_ver_tuple(latest_ver) > _ver_tuple(cur_ver)), "version"


# ============================================================
#  读"某个安装目录里的版本号"（更新器要用它判断新旧）
# ============================================================
def _exe_path_for(root: Path) -> Path | None:
    for name in ("抖音自动化助手.exe", "DouyinAuto.exe"):
        p = Path(root) / name
        if p.exists():
            return p
    return None


VERSION_MARKER = b"DOUYIN_AUTO_VERSION="       # 预留：万一以后在 exe 里留文本标记


def _ver_in_pe(data: bytes) -> str:
    """从 PE 的版本资源里取 FileVersion（形如 1.4.3.0；取不到返回 ""）。"""
    try:
        import struct

        if data[:2] != b"MZ":
            return ""
        pe = struct.unpack_from("<I", data, 0x3C)[0]
        if data[pe:pe + 4] != b"PE\0\0":
            return ""
        nsec = struct.unpack_from("<H", data, pe + 6)[0]
        opt_size = struct.unpack_from("<H", data, pe + 20)[0]
        opt = pe + 24
        magic = struct.unpack_from("<H", data, opt)[0]
        dd = opt + (0x70 if magic == 0x20B else 0x60)      # DataDirectory 起点
        rva, size = struct.unpack_from("<II", data, dd + 2 * 8)   # 第 2 项 = 资源表
        if not rva or not size:
            return ""
        secs = []
        for i in range(nsec):
            off = pe + 24 + opt_size + i * 40
            secs.append(struct.unpack_from("<IIII", data, off + 8))   # VA, rawsize, rawptr, ...
        def rva2off(r: int) -> int:
            for va, rsz, raw, _ in secs:
                if va <= r < va + max(rsz, 1):
                    return raw + (r - va)
            return -1
        base = rva2off(rva)
        if base < 0:
            return ""
        # 资源树：Type → Name → Lang，第 3 层才是数据条目（VS_VERSIONINFO，type=16）
        def entries(off: int):
            nnamed, nid = struct.unpack_from("<HH", data, off + 12)
            out = []
            p = off + 16
            for _ in range(nnamed + nid):
                name, doff = struct.unpack_from("<II", data, p)
                child, = struct.unpack_from("<I", data, p + 8)
                out.append((name, doff, child))
                p += 8
            return out
        for name, _doff, child in entries(base):
            if name != 16:
                continue
            for _n2, _d2, child2 in entries(base + (child & 0x7FFFFFFF)):
                for _n3, d3, _c3 in entries(base + (child2 & 0x7FFFFFFF)):
                    de = base + (d3 & 0x7FFFFFFF)
                    drva, _dsize = struct.unpack_from("<II", data, de)
                    voff = rva2off(drva)
                    if voff < 0:
                        continue
                    key = "FileVersion".encode("utf-16-le")
                    at = data.find(key, voff, voff + 8192)
                    if at < 0:
                        continue
                    q = data.find(b"\0\0", at + len(key) + 2, at + len(key) + 200)
                    val = data[at + len(key) + 2:q if q > 0 else at + 200]
                    try:
                        text = val.decode("utf-16-le", "ignore").strip("\x00").strip()
                    except Exception:  # noqa: BLE001
                        text = ""
                    if text:
                        return text
        return ""
    except Exception:  # noqa: BLE001
        return ""


def _ver_in_bytes(data: bytes) -> str:
    """从 exe 里读版本：先看 PE 版本资源，再找 app.py 预留的文本标记。

    ★ 注意：PyInstaller 把 Python 代码压缩在 PYZ 里，exe 中**看不到** VERSION 之类的
      明文字符串，所以"扫描 exe 里的 x.y.z"这种做法会猜错（实测会猜成别的依赖库版本，
      用它判断新旧会把更新搞坏）。真正可靠的顺序见 target_version()。
    """
    ver = _ver_in_pe(data)
    if ver:
        parts = ver.split(".")
        return ".".join(parts[:3]) if len(parts) >= 3 else ver
    m = re.search(rb"DOUYIN_AUTO_VERSION=(\d+\.\d+(?:\.\d+)?)", data)
    if m:
        return m.group(1).decode("ascii", "ignore")
    return ""


def _ver_in_marker_file(root: Path) -> str:
    """读 _internal\\version.txt（打包时写入的"我是哪个版本"便签）。

    这是**最可靠**的判断依据：它跟着更新包一起被替换（build_exe.ps1 会写它）。
    """
    for rel in ("_internal/version.txt", "version.txt"):
        try:
            p = root / rel
            if p.exists():
                text = p.read_text(encoding="utf-8", errors="replace").strip()
                if text:
                    return text.split()[0]
        except Exception:  # noqa: BLE001
            continue
    return ""


def target_version(root: Path | None = None) -> str:
    """读某个安装目录里**实际装着的版本号**（更新器用它判断新旧，取不到返回 ""）。

    顺序：_internal\\version.txt → exe（PE 版本资源 / 文本标记）。
    全都读不到（例如 1.4.2 及更早的旧包）就返回 ""，调用方会如实说明
    "当前版本未知"并照常更新 —— 宁可多下一份更新包，也不要因为猜错版本而不更新。
    """
    root = Path(root) if root else _root()
    ver = _ver_in_marker_file(root)
    if ver:
        return ver
    exe = _exe_path_for(root)
    if exe is None:
        return ""
    try:
        data = exe.read_bytes()
    except Exception:  # noqa: BLE001
        return ""
    return _ver_in_bytes(data) if data else ""


def _safe_url(url: str) -> str:
    """把 URL 里路径部分的非 ASCII 字符做百分号编码。

    否则 http.client 拼请求行时会直接报：
        'ascii' codec can't encode characters in position ...
    （中文包名、中文目录都会触发，朋友那边就是这么失败的）
    """
    try:
        from urllib.parse import quote, urlsplit, urlunsplit

        p = urlsplit(url)
        return urlunsplit((p.scheme, p.netloc, quote(p.path, safe="/%"), p.query, p.fragment))
    except Exception:  # noqa: BLE001
        return url


def _get_json(url: str, timeout: int = 15) -> dict:
    req = urllib.request.Request(_safe_url(url), headers={"User-Agent": "DouyinAuto-Updater/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
        return json.loads(resp.read().decode("utf-8", "replace"))


def _ver_tuple(v: str) -> tuple:
    parts = []
    for piece in str(v).replace("-", ".").split("."):
        parts.append(int(piece) if piece.isdigit() else 0)
    return tuple(parts)


def check_update(channel_url: str = "", logger=None, target: Path | None = None, force: bool = False) -> dict:
    """检查服务器上有没有新版本。返回 dict（ok / has_update / 版本 / 说明…）。

    target：要检查的安装目录（默认 = 本程序目录）。更新器替别的目录更新时必须传它，
            否则会拿"更新器自己的版本"比较，永远判断不对。
    force ：跳过版本比较，直接返回 has_update=True（命令行排错/强制重装用）。

    ★ v1.0：判断顺序改成 —— **先比 release_no**（服务端 > 本地 → 有更新），
      服务端 manifest 没有 release_no（老服务端）时才退回**版本号比较**。
      原因：v1.0 的版本号字面量比 1.5.10 小（1.0 < 1.5.10），
      只比版本号的话老客户端永远收不到这次更新。
    """
    url = (channel_url or "").strip().rstrip("/")
    if not url:
        return {"ok": False, "error": "没有配置更新地址（config.yaml → update.channel_url）"}
    if not url.endswith(".json"):
        url = url + "/manifest.json"
    try:
        info = _get_json(url)
    except urllib.error.HTTPError as exc:
        return {"ok": False, "error": f"服务器返回 {exc.code}（可能这个通道还没发布过版本）"}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"连不上更新服务器：{exc}"}

    cur = ""
    if target is None and not getattr(sys, "frozen", False):
        cur = local_version()          # 开发模式：本程序的代码版本
    if not cur:
        cur = target_version(target)   # 打包运行 / 指定目录：读那个目录里装着的版本
    known = bool(cur)                  # 读不出"当前版本"时不能瞎比版本，只能如实说明
    latest = str(info.get("version") or "0")
    srv_no = _as_int(info.get("release_no"))
    # ★ v1.0：本地的发布序号 —— 只对"本程序/本安装目录"才有意义；
    #   更新器替别的目录更新时读不到（version.txt 里只有版本号）→ 退回比版本号。
    cur_no = 0
    if target is None or Path(target).resolve() == _root().resolve():
        cur_no = local_release_no()
    has, how = decide_update(latest, srv_no, cur, cur_no, known=known)
    if force:
        has = True
        how = "forced"
    if not cur:
        cur = f"未知（比 {latest} 旧）"
    result = {
        "ok": True,
        "current": cur,
        "current_known": known,
        "latest": latest,
        "has_update": has,
        "forced": bool(force),
        "release_no": srv_no,           # ★ v1.0：服务端发布序号（0 = 老服务端没这个字段）
        "current_release_no": cur_no,   # ★ v1.0：本地发布序号（0 = 读不到）
        "compared_by": how,             # ★ v1.0：本次是拿什么比的（release_no / version / unknown）
        # ★ v1.0：**显示**用的版本号（界面/日志里给用户看的）：
        #   服务端 manifest 里的 display_version（"1.0"）；老服务端没有就用 version。
        #   注意 latest 是**通道版本**（1.5.11），它只负责比大小，不该拿去显示。
        "display": str(info.get("display_version") or info.get("version") or ""),
        "notes": info.get("notes") or "",
        "size_mb": round(float(info.get("size") or 0) / 1024 / 1024, 1),
        "size": int(info.get("size") or 0),
        "released_at": info.get("released_at") or "",
        "package": info.get("package") or "",
        "sha256": info.get("sha256") or "",
        "url": info.get("url") or (url.rsplit("/", 1)[0] + "/" + str(info.get("package") or "")),
    }
    if logger is not None:
        if has:
            logger.info(
                "发现新版本：%s → %s（通道版本 %s，%.1f MB，%s｜按 %s 判定）%s",
                cur, result["display"], latest, result["size_mb"], result["released_at"], how,
                ("｜" + result["notes"]) if result["notes"] else "",
            )
        else:
            logger.info("已经是最新版本：%s（服务器上也是 %s）", cur, result["display"])
    return result


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def download_package(url: str, dest_dir: Path, expect_sha: str = "", logger=None, progress=None) -> Path:
    dest_dir.mkdir(parents=True, exist_ok=True)
    name = url.split("/")[-1].split("?")[0] or "update.zip"
    out = dest_dir / name
    if logger is not None:
        logger.info("正在下载更新包：%s", url)

    def _report(done: int, total: int) -> None:
        if progress is None:
            return
        try:
            progress("下载更新包", done, total)
        except Exception:  # noqa: BLE001
            pass

    req = urllib.request.Request(_safe_url(url), headers={"User-Agent": "DouyinAuto-Updater/1.0"})
    with urllib.request.urlopen(req, timeout=120) as resp, out.open("wb") as f:  # noqa: S310
        total = int(resp.headers.get("Content-Length") or 0)
        done = 0
        _report(0, total)
        while True:
            chunk = resp.read(1024 * 256)
            if not chunk:
                break
            f.write(chunk)
            done += len(chunk)
            _report(done, total)
    if expect_sha:
        if progress is not None:
            try:
                progress("校验安装包", 0, 0)
            except Exception:  # noqa: BLE001
                pass
        got = _sha256(out)
        if got.lower() != expect_sha.lower():
            raise RuntimeError(f"下载的文件校验不通过（可能没下完）：expect={expect_sha[:12]}… got={got[:12]}…")
    if logger is not None:
        logger.info("下载完成：%s（%.1f MB）", out.name, out.stat().st_size / 1024 / 1024)
    return out


# ============================================================
#  替换程序文件（在**独立更新器进程**里调用）
# ============================================================
def _force_rmtree(path: Path) -> bool:
    """尽全力删掉一个目录（清掉只读属性再删）。删不掉返回 False。"""
    if not path.exists():
        return True
    try:
        for p in path.rglob("*"):
            try:
                p.chmod(stat.S_IWRITE | stat.S_IREAD)
            except Exception:  # noqa: BLE001
                pass
    except Exception:  # noqa: BLE001
        pass
    try:
        shutil.rmtree(path)
        return True
    except Exception:  # noqa: BLE001
        return False


def _force_unlink(path: Path) -> bool:
    try:
        if not path.exists():
            return True
        path.chmod(stat.S_IWRITE | stat.S_IREAD)
        path.unlink()
        return True
    except Exception:  # noqa: BLE001
        return False


def _stamp() -> str:
    return time.strftime("%Y%m%d-%H%M%S")


def cleanup_leftovers(root: Path | None = None, logger=None) -> list:
    """删掉上次替换留下的 <名字>.old-xxxx 备份目录（删不掉就留着）。"""
    root = root or _root()
    gone: list[str] = []
    try:
        for item in root.iterdir():
            if BACKUP_SUFFIX not in item.name:
                continue
            ok = _force_rmtree(item) if item.is_dir() else _force_unlink(item)
            if ok:
                gone.append(item.name)
            elif logger is not None:
                logger.warning("旧文件清理失败（仍被占用，下次启动再删）：%s", item.name)
    except Exception as exc:  # noqa: BLE001
        if logger is not None:
            logger.warning("清理旧文件出错：%s", exc)
    if gone and logger is not None:
        logger.info("已清理上次更新留下的旧文件：%s", ", ".join(gone))
    return gone


def _backup_user_data(root: Path, logger=None) -> Path | None:
    """更新前把 data 里的文件 + config.yaml 备份到 data/_backup/<时间>（小文件，很快）。"""
    backup_dir = root / "data" / "_backup" / _stamp()
    try:
        backup_dir.mkdir(parents=True, exist_ok=True)
        if (root / "data").exists():
            for f in (root / "data").iterdir():
                if f.is_file():
                    shutil.copy2(f, backup_dir / f.name)
        if (root / "config.yaml").exists():
            shutil.copy2(root / "config.yaml", backup_dir / "config.yaml")
    except Exception as exc:  # noqa: BLE001
        if logger is not None:
            logger.warning("更新前备份失败（继续更新，但请注意）：%s", exc)
        return None
    if logger is not None:
        logger.info("更新前已备份设置与数据到：%s", backup_dir)
    return backup_dir


def apply_update(zip_path: Path, root: Path | None = None, logger=None, use_staging: bool = True) -> dict:
    """把更新包里的**程序文件**替换掉，用户数据原样保留。

    只替换更新包里出现过的文件/目录；accounts、data、config.yaml、logs、debug 永不覆盖。

    替换方式（比以前的 robocopy 稳）：
        1) 把旧文件/旧目录**改名**成 <名字>.old-<时间>（改名几乎不会失败）
        2) 把新文件拷进去
        3) 三步都成功才删掉 .old 备份；任何一步失败 → 尽量把 .old 改回来并报告原因
    use_staging=True 时干脆把新文件先落在 <root>\\update_staging，拷贝用 os.replace（同一个卷，更稳）。
    """
    root = root or _root()
    zip_path = Path(zip_path)
    if not zip_path.exists():
        return {"ok": False, "error": f"更新包不存在：{zip_path}"}
    try:
        root.mkdir(parents=True, exist_ok=True)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"程序目录不可用：{root}（{exc}）"}

    # ---------- 1) 更新前备份用户数据（都是小文件，很快） ----------
    backup_dir = _backup_user_data(root, logger)
    before = {name: (root / name).exists() for name in KEEP_ALWAYS}
    if logger is not None:
        logger.info("开始替换程序文件：%s → %s", zip_path.name, root)

    stamp = _stamp()
    staging: Path | None = None
    try:
        tmp = Path(tempfile.mkdtemp(prefix="dyupd-"))
        try:
            with zipfile.ZipFile(zip_path) as zf:
                zf.extractall(tmp)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"更新包解压失败（可能没下完/被杀毒软件拦了）：{exc}"}

        # zip 里可能多一层同名目录
        entries = list(tmp.iterdir())
        src_root = tmp
        if len(entries) == 1 and entries[0].is_dir() and not (tmp / "抖音自动化助手.exe").exists():
            src_root = entries[0]
        top = [p for p in src_root.iterdir() if p.name not in KEEP_ALWAYS]
        if not top:
            return {"ok": False, "error": "更新包里没有程序文件（可能下载不完整）"}

        if use_staging:
            try:
                staging = root / "update_staging"
                _force_rmtree(staging)
                staging.mkdir(parents=True, exist_ok=True)
            except Exception as exc:  # noqa: BLE001
                staging = None
                if logger is not None:
                    logger.warning("准备暂存目录失败，改用直接拷贝：%s", exc)

        replaced: list[str] = []
        kept: list[str] = []
        failed: list[str] = []
        leftovers: list[str] = []

        for item in src_root.iterdir():
            name = item.name
            if name in KEEP_ALWAYS:
                kept.append(name)
                continue
            target = root / name
            old = root / f"{name}{BACKUP_SUFFIX}{stamp}"
            try:
                if item.is_dir():
                    src = item
                    if staging is not None:
                        src = staging / name
                        _force_rmtree(src)
                        shutil.copytree(item, src)
                    moved = False
                    if target.exists():
                        moved = _force_rmtree(old)
                        if moved:
                            os.replace(str(target), str(old))
                        else:
                            _force_rmtree(target)
                    try:
                        if staging is not None:
                            os.replace(str(src), str(target))
                        else:
                            shutil.copytree(src, target)
                    except Exception:
                        if moved:
                            try:
                                os.replace(str(old), str(target))
                            except Exception:  # noqa: BLE001
                                leftovers.append(old.name)
                        raise
                    if moved:
                        if not _force_rmtree(old):
                            leftovers.append(old.name)
                else:
                    src = item
                    if staging is not None:
                        src = staging / name
                        _force_unlink(src)
                        shutil.copy2(item, src)
                    moved = False
                    if target.exists():
                        moved = _force_unlink(old)
                        if moved:
                            os.replace(str(target), str(old))
                        else:
                            _force_unlink(target)
                    try:
                        if staging is not None:
                            os.replace(str(src), str(target))
                        else:
                            shutil.copy2(src, target)
                    except Exception:
                        if moved:
                            try:
                                os.replace(str(old), str(target))
                            except Exception:  # noqa: BLE001
                                leftovers.append(old.name)
                        raise
                    if moved:
                        if not _force_unlink(old):
                            leftovers.append(old.name)
                replaced.append(name)
                if logger is not None:
                    logger.info("  ✔ 已替换 %s", name)
            except Exception as exc:  # noqa: BLE001
                failed.append(name)
                if logger is not None:
                    logger.error("  ✘ 替换 %s 失败：%s", name, exc)
        if staging is not None:
            _force_rmtree(staging)
    except Exception as exc:  # noqa: BLE001
        import traceback

        if logger is not None:
            logger.error("替换程序文件时出错：%s\n%s", exc, traceback.format_exc())
        return {"ok": False, "error": f"替换文件失败：{exc}"}

    if failed:
        return {
            "ok": False,
            "error": (
                f"这些文件没能替换：{', '.join(failed)}（多半是还有程序没退出，或被杀毒软件占用）。"
                f"请手动关掉所有「抖音自动化助手」窗口后重试；你的数据没有被改动。"
            ),
            "replaced": replaced,
            "kept": kept,
        }

    # ---------- 更新后校验：用户数据必须还在 ----------
    missing = [name for name, existed in before.items() if existed and not (root / name).exists()]
    if missing:
        return {
            "ok": False,
            "error": (
                f"更新后发现这些数据不见了：{missing}。"
                f"请从备份目录还原：{backup_dir}（把里面的文件拷回 data\\ 和根目录即可）"
            ),
            "replaced": replaced,
            "kept": kept,
        }

    if logger is not None:
        logger.info("替换完成：%s 个条目已更新，保留：%s", len(replaced), ", ".join(kept) or "无")
        if leftovers:
            logger.warning("这些旧文件仍被占用、暂时留在旁边（下次启动会自动清理）：%s", ", ".join(leftovers))
    return {
        "ok": True,
        "replaced": replaced[:30],
        "kept": kept,
        "leftovers": leftovers,
        "backup": str(backup_dir) if backup_dir else "",
        "message": (
            "程序已更新完成；你的账号、登录态、API 配置、目标账号库、常用问题、评论素材、"
            "设置全部原样保留" + (f"（更新前还额外备份了一份到 {backup_dir}）" if backup_dir else "")
        ),
    }


def wait_for_exit(pid: int, timeout: float = 120.0, interval: float = 0.5, on_tick=None) -> bool:
    """等主程序退出（进程 pid 消失）。返回 True=已退出，False=超时。"""
    if not pid or pid <= 0:
        return True
    deadline = time.time() + max(1.0, float(timeout))
    while time.time() < deadline:
        if not process_alive(pid):
            return True
        if on_tick is not None:
            try:
                on_tick(max(0.0, deadline - time.time()))
            except Exception:  # noqa: BLE001
                pass
        time.sleep(max(0.05, float(interval)))
    return not process_alive(pid)


_alive_mode: list = [None]      # 记住哪种探测方式好用，避免每次都试一遍


def _alive_ctypes(pid: int):
    """用 OpenProcess+GetExitCodeProcess 探测（最快，不依赖 tasklist）。"""
    try:
        import ctypes

        k32 = ctypes.windll.kernel32
        STILL_ACTIVE = 259
        PROCESS_QUERY_LIMITED = 0x1000
        h = k32.OpenProcess(PROCESS_QUERY_LIMITED, False, int(pid))
        if not h:
            # OpenProcess 失败通常是"进程不存在"，也可能是没权限
            h2 = k32.OpenProcess(0x0400, False, int(pid))     # PROCESS_QUERY_INFORMATION
            if not h2:
                return False
            h = h2
        try:
            code = ctypes.c_ulong(0)
            if k32.GetExitCodeProcess(h, ctypes.byref(code)):
                return code.value == STILL_ACTIVE
            return None
        finally:
            k32.CloseHandle(h)
    except Exception:  # noqa: BLE001
        return None


def _alive_tasklist(pid: int):
    """按需求用 tasklist /fi "PID eq <pid>" 判断；返回 None 表示探测不了。"""
    try:
        out = subprocess.run(  # noqa: S603
            ["tasklist", "/fi", f"PID eq {int(pid)}", "/nh", "/fo", "csv"],
            capture_output=True, timeout=15,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        text = (out.stdout or b"").decode("utf-8", "replace") + (out.stderr or b"").decode("utf-8", "replace")
        if not text.strip():
            return None
        return str(int(pid)) in text
    except Exception:  # noqa: BLE001
        return None


def _alive_oskill(pid: int):
    try:
        os.kill(int(pid), 0)
        return True
    except OSError as exc:
        return getattr(exc, "errno", None) != 3      # ESRCH = 不存在
    except Exception:  # noqa: BLE001
        return None


def process_alive(pid: int) -> bool:
    """pid 还在不在。探测不了时按"还在"处理（宁可多等，不要抢文件）。"""
    if not pid or pid <= 0:
        return False
    chosen = _alive_mode[0]
    order = [chosen] if chosen else []
    order += [f for f in ("ctypes", "tasklist", "oskill") if f != chosen]
    for how in order:
        if how == "ctypes":
            res = _alive_ctypes(pid)
        elif how == "tasklist":
            res = _alive_tasklist(pid)
        else:
            res = _alive_oskill(pid)
        if res is not None:
            _alive_mode[0] = how
            return bool(res)
    return True


def relaunch(root: Path | None = None) -> bool:
    """重新打开主程序。返回是否成功把新进程拉起来。"""
    root = root or _root()
    exe = None
    if getattr(sys, "frozen", False):
        exe = Path(sys.executable)
    else:
        for name in ("抖音自动化助手.exe", "DouyinAuto.exe"):
            cand = root / name
            if cand.exists():
                exe = cand
                break
    if exe is None or not exe.exists():
        return False
    try:
        subprocess.Popen(  # noqa: S603
            [str(exe)],
            cwd=str(root),
            creationflags=getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
            close_fds=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return True
    except Exception:  # noqa: BLE001
        return False


def restart_app(delay: float = 1.5) -> None:
    """更新完自动重启自己（打包运行时）。"""
    if not getattr(sys, "frozen", False):
        return
    time.sleep(delay)
    relaunch()
    os._exit(0)


# ============================================================
#  启动**独立更新器进程**（主程序 / 智能体 / 检查更新.bat 都用这个）
# ============================================================
def updater_command(channel_url: str, pid: int = 0, target: str = "", log_path: str = "") -> list:
    """拼出"启动独立更新器"的命令行（打包运行和开发模式都能用）。"""
    if getattr(sys, "frozen", False):
        cmd = [str(Path(sys.executable).resolve()), "--apply-update", str(channel_url), "--pid", str(int(pid or 0))]
    else:
        script = Path(__file__).resolve().parent.parent / "app.py"
        cmd = [str(Path(sys.executable).resolve()), str(script), "--apply-update", str(channel_url), "--pid", str(int(pid or 0))]
    if target:
        cmd += ["--target", str(target)]
    if log_path:
        cmd += ["--log", str(log_path)]
    return cmd


def launch_updater(
    channel_url: str,
    logger=None,
    pid: int | None = None,
    target: str = "",
    log_path: str = "",
    cwd: str = "",
) -> dict:
    """分离启动独立更新器进程（它自己弹进度窗口）。

    返回 {"ok":True, "pid":..., "cmd":...}；失败返回 {"ok":False,"error":...}。
    ★ 启动成功后调用方应当**立刻** os._exit(0)（进度窗口在更新器进程里，不会跟着消失）。

    target 一般留空（= 本程序目录）；只有"替别的目录更新"的测试/排错场景才传，
    它会以 --target 传给更新器，同时决定工作目录。
    """
    url = (channel_url or "").strip()
    if not url:
        return {"ok": False, "error": "没有配置更新地址（config.yaml → update.channel_url）"}
    me = int(pid if pid is not None else os.getpid())
    work_root = Path(target).resolve() if target else _root()
    if not log_path:
        log_path = str(work_root / "update-log.txt")
    cmd = updater_command(url, me, target=target, log_path=log_path)
    flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    try:
        proc = subprocess.Popen(  # noqa: S603
            cmd,
            cwd=str(Path(cwd).resolve() if cwd else work_root),
            creationflags=flags,
            close_fds=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"启动更新器失败：{exc}"}
    if logger is not None:
        logger.info("已启动独立更新器进程（pid=%s，主程序 pid=%s）：%s", proc.pid, me, " ".join(cmd))
    return {"ok": True, "pid": proc.pid, "main_pid": me, "cmd": cmd, "log": log_path}


def update_now(channel_url: str = "", logger=None, restart: bool = False, progress=None) -> dict:
    """★ 兼容老调用：**在主程序里**检查+下载+替换。

    注意：这个函数会占住主程序（进度条也是主程序的），只在"命令行/自动化"场景用。
    图形界面点「检查更新」走的是 launch_updater()（独立更新器进程，主程序立刻退出）。
    """
    def _p(stage: str, done: int = 0, total: int = 0) -> None:
        if progress is None:
            return
        try:
            progress(stage, done, total)
        except Exception:  # noqa: BLE001
            pass

    _p("检查更新", 0, 0)
    info = check_update(channel_url, logger)
    if not info.get("ok"):
        return info
    if not info.get("has_update"):
        return {"ok": True, "has_update": False, "message": f"已经是最新版本（{info['current']}）"}
    tmpdir = Path(tempfile.mkdtemp(prefix="dydl-"))
    try:
        pkg = download_package(info["url"], tmpdir, info.get("sha256", ""), logger, progress=progress)
        _p("替换文件", 0, 0)
        res = apply_update(pkg, logger=logger)
        shutil.rmtree(tmpdir, ignore_errors=True)
    except Exception as exc:  # noqa: BLE001
        shutil.rmtree(tmpdir, ignore_errors=True)
        return {"ok": False, "error": f"更新失败：{exc}"}
    if res.get("ok"):
        res["has_update"] = True
        # ★ v1.0：给界面显示的是 display_version（"1.0"），不是通道版本（1.5.11）
        res["version"] = info.get("display") or info.get("latest")
        res["channel_version"] = info.get("latest")
        if restart:
            restart_app()
    return res
