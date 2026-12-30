"""命令行入口：正常执行 / 环境自检（--doctor）/ 页面探针（--probe）。"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime

from . import __version__
from . import comments as comments_mod
from . import feed
from .browser import BrowserSession, detect_installed_browser, resolve_channel
from .config import PROJECT_ROOT, Config
from .humanize import Humanizer
from .logger import setup_logging


# ============================================================
#  参数
# ============================================================
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="douyin-auto",
        formatter_class=argparse.RawTextHelpFormatter,
        description=(
            "抖音自动化助手 v" + __version__ + "\n"
            "打开抖音 -> 登录 -> 进入「关注」-> 找到第一个关注的作者的新作品\n"
            "-> 检测是否已点赞/收藏/评论 -> 缺什么补什么（评论从素材库随机挑）"
        ),
    )
    p.add_argument("--config", default=None, help="配置文件路径（默认用项目根目录的 config.yaml）")
    p.add_argument("--web", action="store_true", help="启动本地网页控制台（勾选动作、点运行/停止、多账号记忆）")
    p.add_argument("--port", type=int, default=8765, help="网页控制台端口（默认 8765，被占用会自动顺延）")
    p.add_argument("--no-open", action="store_true", help="启动网页控制台时不自动打开浏览器")
    p.add_argument("--account", default=None, help="指定账号库里的账号（账号 id 或昵称）")
    p.add_argument("--doctor", action="store_true", help="只做环境自检，然后退出")
    p.add_argument("--probe", action="store_true", help="页面探针：只读取页面结构和按钮状态，不做任何点赞/收藏/评论")
    p.add_argument("--whoami", action="store_true", help="查看当前登录的是哪个账号")
    p.add_argument("--logout", action="store_true", help="退出登录并清除当前账号的数据（登录态会归档到 .archive，可恢复）")
    p.add_argument("--purge", action="store_true", help="配合 --logout：不归档，直接彻底删除登录态")
    p.add_argument("--keep-logs", action="store_true", help="配合 --logout：保留 logs/ 里的日志不清理")
    p.add_argument("--dry-run", action="store_true", help="只检测不操作（强烈建议第一次这样跑）")
    p.add_argument("--headed", action="store_true", help="强制有界面运行")
    p.add_argument("--headless", action="store_true", help="强制无界面运行（注意：首次扫码登录必须有界面）")
    p.add_argument("--engine", choices=["chromium", "chrome", "msedge", "firefox", "webkit"], help="覆盖浏览器内核")
    p.add_argument("--source", choices=["feed", "profile", "search"], help="覆盖 target.source")
    p.add_argument(
        "--target",
        default=None,
        metavar="抖音号或主页链接",
        help="指定要操作的目标用户（抖音号 / 昵称 / 主页链接）；等价于 source=search + target.query",
    )
    p.add_argument("--comments-file", default=None, help="覆盖评论素材库路径")
    p.add_argument("--max-videos", type=int, default=None, help="本次处理几个作品")
    p.add_argument("--no-like", action="store_true", help="本次不点赞")
    p.add_argument("--no-collect", action="store_true", help="本次不收藏")
    p.add_argument("--no-comment", action="store_true", help="本次不评论")
    p.add_argument("--no-share", action="store_true", help="本次不分享（默认就是不做）")
    p.add_argument("--log-level", default=None, help="DEBUG / INFO / WARNING / ERROR")
    p.add_argument("--login-timeout", type=int, default=None, help="覆盖「等待你扫码/过验证」的秒数")
    p.add_argument(
        "--verify-wait",
        type=float,
        default=None,
        help="评论触发抖音短信验证时，等你手动完成的秒数（0=不等待，直接跳过评论）",
    )
    p.add_argument("--yes", "-y", action="store_true", help="不询问，直接开始")
    p.add_argument("--version", action="version", version=f"douyin-auto {__version__}")
    return p


def apply_overrides(cfg: Config, args) -> Config:
    if args.engine:
        cfg.browser.engine = args.engine
        cfg.browser.channel = "" if args.engine == "chromium" else args.engine
    if args.headless:
        cfg.browser.headless = True
    if args.headed:
        cfg.browser.headless = False
    if args.source:
        cfg.target.source = args.source
    if args.target:
        cfg.target.source = "search"
        cfg.target.query = args.target.strip()
    if args.comments_file:
        cfg.comments.file = args.comments_file
    if args.max_videos is not None:
        cfg.actions.max_videos = int(args.max_videos)
        # ★ v1.0.10：命令行明确给了条数 → 标记"用户设置过"（新作品模式的检测条数用它）
        cfg.actions.max_videos_explicit = True
    if args.no_like:
        cfg.actions.like = False
    if args.no_collect:
        cfg.actions.collect = False
    if args.no_comment:
        cfg.actions.comment = False
    if args.no_share:
        cfg.actions.share = False
    if args.log_level:
        cfg.logging.level = args.log_level
    if args.login_timeout is not None:
        cfg.login.timeout_seconds = int(args.login_timeout)
    if args.verify_wait is not None:
        cfg.actions.verify_wait_seconds = float(args.verify_wait)
    return cfg


def pick_account(cfg, logger, account_id: str | None = None):
    """把配置指向账号库里的某个账号（没有账号库时自动迁移老数据 / 新建一个）。

    这样命令行和网页端共用同一套「一个账号一套环境」的逻辑：
        accounts/<id>/profile  ← 登录态
        accounts/<id>/state.json ← 处理记录
    """
    from .accounts_store import AccountStore

    store = AccountStore(cfg, logger)
    acc = store.get(account_id) if account_id else store.default()
    if acc is None:
        acc = store.ensure_one()
    cfg.browser.user_data_dir = str(acc.profile_dir)
    cfg.state.file = str(acc.state_file)
    logger.info("使用账号：%s（%s）", acc.display_name(), acc.id)
    return store, acc


# ============================================================
#  环境自检
# ============================================================
def cmd_doctor(cfg: Config, logger) -> int:
    checks: list[tuple[bool, str, str]] = []

    def add(ok: bool, title: str, detail: str = "") -> None:
        checks.append((bool(ok), title, detail))

    print("\n================ 环境自检 ================")

    # 1. Python
    v = sys.version_info
    add(v >= (3, 9), f"Python 版本 {v.major}.{v.minor}.{v.micro}", "" if v >= (3, 9) else "需要 3.9 及以上")

    # 2. 依赖（这里只是"能不能 import"的探测，赋值给 _ 是为了让静态检查保持干净）
    try:
        import playwright
        from playwright.sync_api import sync_playwright

        _ = (playwright, sync_playwright)
        add(True, "依赖 playwright 已安装")
    except Exception as exc:  # noqa: BLE001
        add(False, "依赖 playwright 未安装", f"pip install -r requirements.txt（{exc}）")
    try:
        import yaml

        _ = yaml
        add(True, "依赖 PyYAML 已安装")
    except Exception as exc:  # noqa: BLE001
        add(False, "依赖 PyYAML 未安装", f"pip install -r requirements.txt（{exc}）")
    try:
        import openpyxl

        _ = openpyxl
        add(True, "依赖 openpyxl 已安装（用 xlsx 素材才需要）")
    except Exception:  # noqa: BLE001
        add(True, "依赖 openpyxl 未安装", "只有用 .xlsx 素材才需要：pip install openpyxl")

    # 3. 浏览器
    chrome, edge = detect_installed_browser()
    add(bool(chrome or edge), "本机浏览器", f"Chrome：{chrome or '无'}；Edge：{edge or '无'}")

    channel = resolve_channel(cfg, logger)
    try:
        import copy as _copy

        probe_cfg = _copy.copy(cfg)
        probe_cfg.browser = _copy.copy(cfg.browser)
        probe_cfg.browser.headless = True
        # 用一个一次性的 profile，避免和你正在运行的浏览器窗口抢用户目录
        probe_cfg.browser.user_data_dir = ".tmp/doctor-profile"
        with BrowserSession(probe_cfg, logger):
            pass
        add(True, "Playwright 能启动浏览器", f"channel={channel or '内置 Chromium'}")
    except Exception as exc:  # noqa: BLE001
        add(False, "Playwright 启动浏览器失败", f"{exc}\n      解决：python -m playwright install chromium")

    # 4. 评论素材库
    try:
        raw = comments_mod.load_comments(cfg.comments_file, cfg.comments.format)
        pool = comments_mod.filter_by_length(raw, cfg.comments.min_length, cfg.comments.max_length)
        add(
            bool(pool),
            f"评论素材库可读（{len(pool)} 条可用 / {len(raw)} 条原始）",
            "" if pool else f"请往 {cfg.comments_file} 里写几条评论",
        )
    except Exception as exc:  # noqa: BLE001
        add(False, "评论素材库读取失败", f"{cfg.comments_file}：{exc}")

    # 5. 目录可写
    for name, path in (
        ("日志目录", cfg.log_dir),
        ("数据目录", cfg.state_file.parent),
        ("浏览器用户目录", cfg.user_data_dir),
        ("调试产物目录", cfg.debug_dir),
    ):
        try:
            path.mkdir(parents=True, exist_ok=True)
            probe = path / ".write-test"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink()
            add(True, f"{name}可写", str(path))
        except Exception as exc:  # noqa: BLE001
            add(False, f"{name}不可写", f"{path}：{exc}")

    # 6. 跑得起来吗
    add(bool(cfg.enabled_actions()), "已启用的动作", "、".join(cfg.enabled_actions()) or "全部关闭（只会检测）")

    # 输出
    width = max(len(t) for _, t, _ in checks) + 2
    failed = 0
    for ok, title, detail in checks:
        mark = "✅" if ok else "❌"
        if not ok:
            failed += 1
        line = f" {mark} {title.ljust(width)}"
        if detail:
            line += f"  {detail}"
        print(line)
    print("=" * 42)
    if failed:
        print(f"有 {failed} 项没通过，先按上面的提示处理完再运行。\n")
    else:
        print("一切就绪，可以运行：python main.py\n")
    return 0 if failed == 0 else 2


# ============================================================
#  页面探针
# ============================================================
def cmd_probe(cfg: Config, logger) -> int:
    """只读探针：把页面结构、候选按钮、状态判定都 dump 出来，方便排查选择器失效。

    这个模式不会点赞、不会收藏、不会评论。
    """
    from .login import detect_login_state

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    report: dict = {"time": stamp, "config": cfg.source_path and str(cfg.source_path)}

    humanizer = Humanizer(cfg.delays, logger)
    with BrowserSession(cfg, logger) as session:
        page = session.page
        logger.info("打开首页…")
        page.goto(cfg.login.url, wait_until="domcontentloaded")
        humanizer.sleep(3.0, 4.5)

        state, why = detect_login_state(page, logger)
        report["login_state"] = state
        report["login_reason"] = why
        logger.info("登录状态：%s（%s）", state, why)
        report["home_dir"] = str(session.screenshot("probe-home") or "")
        report["home_html"] = str(session.dump_html("probe-home") or "")

        if state != "logged_in":
            from .login import ensure_logged_in

            logger.info("先给你时间在浏览器窗口里完成登录 / 过验证，然后再继续探针…")
            ensure_logged_in(page, cfg, logger, humanizer)
            state, why = detect_login_state(page, logger)
            report["login_state_after"] = state
            logger.info("登录状态（再次检测）：%s（%s）", state, why)

        current: dict | None = None
        if state == "logged_in":
            logger.info("打开关注页…")
            ok = feed.open_following(page, cfg, logger, humanizer)
            report["following_ok"] = bool(ok)
            report["following_path"] = feed.page_path(page)
            report["following_html"] = str(session.dump_html("probe-following") or "")
            current = feed.current_video(page)
        else:
            logger.warning("当前未登录：跳过「关注」页，改用首页上的内容来验证选择器")
            try:
                page.keyboard.press("Escape")  # 试着关掉登录弹窗
            except Exception:  # noqa: BLE001
                pass
            humanizer.sleep(1.5, 2.5)
            report["following_ok"] = False
            current = feed.current_video(page)

        report["current_video"] = current
        if current:
            logger.info(
                "当前播放的作品：[%s] 作者=%s 标题=%s",
                current.get("aweme_id"),
                current.get("author") or "?",
                (current.get("title") or "")[:40],
            )
            logger.info("页面路径：%s", current.get("path"))
        else:
            logger.warning("没读到「当前正在播放的作品」（新版信息流靠 data-e2e=feed-active-video 读取）")

        # 动作栏检测：作品就在当前页面播放，不需要再跳转
        from .selectors import ActionResolver

        resolver = ActionResolver(page, logger)
        actions_report = {}
        for kind in ("like", "collect", "comment", "share"):
            resolved = resolver.resolve(kind)
            candidates = resolver.describe_candidates(kind)
            actions_report[kind] = {
                "resolved": None
                if resolved is None
                else {
                    "mark": resolved.mark,
                    "how": resolved.how,
                    "state": resolved.state,
                    "label": resolved.label,
                    "signals": resolved.signals,
                },
                "candidates": candidates,
            }
            if resolved is None:
                logger.warning("  · %-8s 没找到按钮（需要更新 selectors.py）", kind)
            else:
                logger.info(
                    "  · %-8s 状态=%-8s 定位=%s 依据=%s 候选数=%d",
                    kind,
                    resolved.state,
                    resolved.how,
                    "；".join(resolved.signals) or "-",
                    len(candidates),
                )
        report["actions"] = actions_report
        report["video_url"] = (current or {}).get("url", "")
        report["video_html"] = str(session.dump_html("probe-video") or "")
        report["video_png"] = str(session.screenshot("probe-video") or "")

        # -------- 评论区结构探针 --------
        # 只打开评论面板、试打几个字读出「发送键」的位置，然后清空输入框，**绝不发送**
        # 注意：不要在这里先点评论图标 —— _ensure_comment_input() 自己会点，
        #       点两次等于把面板又关掉了。
        try:
            from . import selectors as _S
            from .video import VideoPage

            logger.info("打开评论面板（只读探针：会试打几个字再清空，不会发送任何内容）…")
            vp = VideoPage(page, session.context, cfg, logger, humanizer)
            inp = vp._ensure_comment_input()
            if inp is not None:
                humanizer.type_text(page, inp, "666")
                humanizer.sleep(1.0, 1.8)
                send_loc, send_sel = vp._find_send_button()
                report["comment_send"] = {"found": send_loc is not None, "selector": send_sel}
                logger.info("发送键定位结果：%s", send_sel or "❌ 没找到")
                panel = _S.eval_js(page, _S.COMMENT_PANEL_PROBE_JS, logger=logger) or {}
                report["comment_panel"] = panel
                panel_path = cfg.debug_dir / f"comment-panel-probe-{stamp}.json"
                panel_path.write_text(json.dumps(panel, ensure_ascii=False, indent=2), encoding="utf-8")
                logger.info("评论区结构已保存：%s", panel_path)
                try:  # 清空输入框，别留草稿
                    page.keyboard.press("Control+A")
                    page.keyboard.press("Delete")
                    logger.info("已清空评论输入框（未发送）")
                except Exception:  # noqa: BLE001
                    pass
                report["comment_png"] = str(session.screenshot("probe-comment") or "")
            else:
                report["comment_send"] = {"found": False, "reason": "没打开评论输入框"}
                logger.warning("没能打开评论输入框，评论探针跳过")
        except Exception as exc:  # noqa: BLE001
            logger.warning("评论探针失败：%s", exc)

        # -------- 验证「关评论面板 + 翻到下一条作品」（同样不做任何互动）--------
        try:
            from .video import VideoPage as _VP

            vp2 = _VP(page, session.context, cfg, logger, humanizer)
            closed = vp2.close_comment_panel()
            report["close_panel_ok"] = bool(closed)
            logger.info("关闭评论面板：%s", "成功" if closed else "失败")

            before_id = (feed.current_video(page) or {}).get("aweme_id")
            ok_next = feed.go_next_video(page, humanizer, logger)
            now = feed.current_video(page) or {}
            report["next_video"] = {
                "ok": bool(ok_next),
                "before": before_id,
                "after": now.get("aweme_id"),
                "author": now.get("author"),
            }
            logger.info(
                "翻到下一条作品：%s（%s → %s，作者=%s）",
                "成功" if ok_next else "失败",
                before_id,
                now.get("aweme_id"),
                now.get("author"),
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("翻页验证失败：%s", exc)

        # 顺带验证「个人主页模式」是否可用（config: target.source=profile）
        author_url = (current or {}).get("author_url") or ""
        if author_url and state == "logged_in":
            logger.info("顺带验证个人主页模式：%s", author_url)
            try:
                page.goto(author_url, wait_until="domcontentloaded")
                humanizer.sleep(2.5, 4.0)
                profile_videos: list[dict] = []
                for _ in range(5):
                    profile_videos = feed.scan_videos(page)
                    if profile_videos:
                        break
                    humanizer.sleep(1.2, 2.0)
                report["profile_path"] = feed.page_path(page)
                report["profile_videos"] = profile_videos[:8]
                report["profile_html"] = str(session.dump_html("probe-profile") or "")
                report["profile_png"] = str(session.screenshot("probe-profile") or "")
                if profile_videos:
                    logger.info("个人主页扫到 %d 个作品，第一个：%s", len(profile_videos), profile_videos[0])
                else:
                    logger.warning("个人主页没扫到作品链接（--source profile 暂时不可用，用默认 feed 模式即可）")
            except Exception as exc:  # noqa: BLE001
                logger.warning("个人主页验证失败：%s", exc)

    _write_report(cfg, logger, report, stamp)
    return 0


def _write_report(cfg: Config, logger, report: dict, stamp: str) -> None:
    out = cfg.debug_dir / f"probe-{stamp}.json"
    try:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print("\n探针报告已保存：%s" % out)
        print("如果提示「没找到按钮」，把这个文件和 debug/ 下的截图、html 发出来即可定位。")
    except Exception as exc:  # noqa: BLE001
        logger.error("保存探针报告失败：%s", exc)


# ============================================================
#  main
# ============================================================
def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    cfg = apply_overrides(Config.load(args.config), args)
    logger = setup_logging(cfg.logging.level, cfg.log_dir)

    if args.web:
        # 网页控制台：账号库和任务管理都由它自己管
        from .web import serve

        return serve(cfg, logger, port=int(args.port), open_browser=not args.no_open)

    # 其余模式统一走账号库（老版本的 .browser-profile 会自动迁移成第一个账号）
    store, account = pick_account(cfg, logger, args.account)

    if args.doctor:
        return cmd_doctor(cfg, logger)

    if args.probe:
        logger.info("页面探针模式：只读，不会点赞/收藏/评论")
        return cmd_probe(cfg, logger)
    if args.whoami:
        from .accounts import whoami

        return whoami(cfg, logger, store=store, account=account)
    if args.logout:
        from .accounts import logout

        if args.purge and not args.yes and sys.stdin is not None and sys.stdin.isatty():
            print("\n⚠️  --purge 会**彻底删除**登录态（不做备份），不可恢复。")
            try:
                if input("确认请输入 y 再回车：").strip().lower() not in ("y", "yes"):
                    print("已取消。")
                    return 130
            except (EOFError, KeyboardInterrupt):
                print("\n已取消")
                return 130
        logger.info("将对账号「%s」执行退出登录", account.display_name())
        return logout(cfg, logger, purge=bool(args.purge), keep_logs=bool(args.keep_logs))

    logger.info("抖音自动化助手 v%s", __version__)
    logger.info("项目目录：%s", PROJECT_ROOT)
    logger.info("配置概览：\n%s", cfg.describe())
    if args.dry_run:
        logger.info("当前是 dry-run：只检测，不会有任何点赞/收藏/评论动作")

    if not args.yes and not args.dry_run and sys.stdin is not None and sys.stdin.isatty():
        try:
            input("\n即将开始，按回车继续（Ctrl+C 取消）… ")
        except (EOFError, KeyboardInterrupt):
            print("\n已取消")
            return 130

    from .errors import SearchUnavailable
    from .runner import run

    def _on_login(nickname, sec_uid, avatar=""):  # 登录后把昵称/头像写进账号库
        store.update_identity(account.id, nickname or "", sec_uid or "", avatar or "")

    try:
        rc = run(cfg, logger, dry_run=bool(args.dry_run), on_login=_on_login)
    except SearchUnavailable as exc:
        # ★ 搜索抖音号时连续撞 502（刷新 3 次仍然打不开）：命令行这里明确报错，
        #   不打印一堆 traceback（控制台/网页端跑任务时由 RunManager 负责重跑一次 + 标记账号）
        logger.error("=" * 62)
        logger.error("搜索不可用：%s", exc)
        logger.error("这个账号暂时别用来搜索抖音号（换个网络/等一会儿再试，或改用主页链接）")
        logger.error("=" * 62)
        print(f"\n✘ 搜索不可用（502）：{exc}\n")
        return 2
    try:  # 记一笔运行记录，网页端账号列表里能看到"已运行 N 次 / 上次结果"
        result = "ok" if rc == 0 else ("stopped" if rc == 130 else "failed")
        store.mark_used(account, result)
    except Exception as exc:  # noqa: BLE001
        logger.debug("记录运行结果失败：%s", exc)
    return rc
