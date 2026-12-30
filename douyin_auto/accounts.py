"""账号管理：退出登录 / 清除账号数据 / 查看当前登录的账号。

为什么必须「清干净」再换账号：
    1. `.browser-profile/` 里是登录态（cookie），不清就会一直用旧账号；
    2. `data/processed.json` 记录的是「**这个账号**对某个作品做过什么」。
       换账号后如果沿用旧记录，程序会误判「已经点过赞」而跳过 —— 所以必须一起清。
    3. logs/ 和 debug/ 里可能有你的昵称、头像、作品链接，换账号时一并清掉更干净。
"""

from __future__ import annotations

import os
import shutil
import time
from datetime import datetime
from pathlib import Path

from .login import detect_login_state

ARCHIVE_DIRNAME = ".archive"


# ============================================================
#  底层工具
# ============================================================
def _rmtree(path: Path) -> None:
    """删除目录；Windows 上文件被占用/只读时先改权限再重试。"""

    def _onerror(func, p, _exc_info):
        try:
            os.chmod(p, 0o700)
            func(p)
        except Exception:  # noqa: BLE001 - 交给上层报错
            raise

    last: Exception | None = None
    for i in range(3):
        try:
            shutil.rmtree(path, onerror=_onerror)
            return
        except Exception as exc:  # noqa: BLE001
            last = exc
            time.sleep(0.8 * (i + 1))
    raise RuntimeError(f"删除失败（多半是浏览器还开着占用了文件）：{last}")


def _clear_dir_keep_self(path: Path, logger, skip: Path | None = None) -> tuple[int, int]:
    """清空目录内容，返回 (删除成功数, 跳过数)。skip 是正在写入、删不掉的文件。"""
    if not path.exists():
        return 0, 0
    ok = skipped = 0
    for item in list(path.iterdir()):
        if skip is not None and item.resolve() == skip.resolve():
            skipped += 1
            continue
        try:
            if item.is_dir():
                _rmtree(item)
            else:
                item.unlink()
            ok += 1
        except Exception as exc:  # noqa: BLE001
            skipped += 1
            logger.debug("跳过 %s：%s", item, exc)
    return ok, skipped


def _current_log_file(logger) -> Path | None:
    """当前正在写入的日志文件（它正在被打开，删不掉，跳过它）。"""
    for handler in logger.handlers:
        name = getattr(handler, "baseFilename", None)
        if name:
            return Path(name)
    return None


# ============================================================
#  退出登录 / 清数据
# ============================================================
def logout(cfg, logger, purge: bool = False, keep_logs: bool = False) -> int:
    """清掉当前账号的登录态和相关数据。

    purge=False : 把浏览器用户目录**归档**到 .archive/ 下（可恢复）
    purge=True  : 直接彻底删除，不做归档
    """
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    profile = cfg.user_data_dir
    state_file = cfg.state_file
    failures: list[str] = []

    print("\n================ 账号数据清理 ================")
    print(f"浏览器用户目录：{profile}")

    # ---------- 1. 浏览器用户目录（登录态） ----------
    if not profile.exists():
        print("[1/4] 浏览器用户目录不存在，无需清理")
    else:
        try:
            if purge:
                _rmtree(profile)
                print("[1/4] 登录态已彻底删除（.browser-profile）")
            else:
                archive_root = cfg.abspath(ARCHIVE_DIRNAME)
                archive_root.mkdir(parents=True, exist_ok=True)
                target = archive_root / f"browser-profile-{stamp}"
                shutil.move(str(profile), str(target))
                print(f"[1/4] 登录态已归档 → {target}")
                print("      （确认不再需要旧账号后，直接删掉 .archive 目录即可）")
        except Exception as exc:  # noqa: BLE001
            msg = f"清理登录态失败：{exc}"
            print(f"[1/4] ❌ {msg}")
            print("      → 请先关闭所有由本程序打开的 Chrome 窗口，再重新执行一次")
            failures.append(msg)

    # ---------- 2. 处理记录 ----------
    if state_file.exists():
        try:
            state_file.unlink()
            print(f"[2/4] 处理记录已删除：{state_file.name}")
        except Exception as exc:  # noqa: BLE001
            msg = f"删除处理记录失败：{exc}"
            print(f"[2/4] ❌ {msg}")
            failures.append(msg)
    else:
        print("[2/4] 处理记录不存在，无需清理")

    # ---------- 3. 日志 ----------
    if keep_logs:
        print("[3/4] 按参数要求保留 logs/")
    else:
        try:
            ok, skipped = _clear_dir_keep_self(cfg.log_dir, logger, skip=_current_log_file(logger))
            print(f"[3/4] 日志已清理（删除 {ok} 项，跳过 {skipped} 项正在写入的）")
        except Exception as exc:  # noqa: BLE001
            print(f"[3/4] 日志清理跳过：{exc}")

    # ---------- 4. 调试产物 ----------
    try:
        ok, skipped = _clear_dir_keep_self(cfg.debug_dir, logger)
        print(f"[4/4] 调试产物（截图/网页源码/探针报告）已清理（删除 {ok} 项，跳过 {skipped} 项）")
    except Exception as exc:  # noqa: BLE001
        print(f"[4/4] 调试产物清理跳过：{exc}")

    print("=" * 46)
    if failures:
        print("有项目没清成功，按上面的提示处理后再执行一次。")
        return 2
    print("清理完成 ✅")
    print("下次运行时会弹出登录框，用【新账号】重新扫码登录即可。")
    if not purge:
        print("提示：归档目录 .archive 里仍有旧账号的登录凭证，确定不用了就删掉它。")
    print()
    return 0


# ============================================================
#  查看当前登录的账号
# ============================================================
def whoami(cfg, logger, store=None, account=None) -> int:
    """打开浏览器，读一下当前登录的是哪个账号（顺便把昵称写进账号库）。"""
    from .browser import BrowserSession
    from .humanize import Humanizer
    from .video import VideoPage

    humanizer = Humanizer(cfg.delays, logger)
    with BrowserSession(cfg, logger) as session:
        page = session.page
        logger.info("打开抖音首页，检查当前登录账号…")
        page.goto(cfg.login.url, wait_until="domcontentloaded")
        humanizer.sleep(2.5, 4.0)

        state, why = detect_login_state(page, logger)
        if state != "logged_in":
            print("\n当前**没有**登录任何账号（判定依据：%s）" % why)
            print("直接运行 python main.py 即可扫码登录。\n")
            return 2

        video = VideoPage(page, session.context, cfg, logger, humanizer)
        name = video.my_nickname()
        if name:
            print(f"\n当前登录账号：{name}")
            print(f"登录态目录：{cfg.user_data_dir}\n")
            if store is not None and account is not None:
                try:
                    store.update_identity(account.id, name, video._my_sec_uid or "", video.my_avatar())
                    logger.info("已把昵称「%s」写进账号库（%s）", name, account.id)
                except Exception as exc:  # noqa: BLE001
                    logger.debug("写入账号库失败：%s", exc)
            return 0
        print("\n已登录，但没能读到昵称（可以用网页端点「重命名」手动标注，或用 --probe 看看页面结构）\n")
        return 1
