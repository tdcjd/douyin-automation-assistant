"""本地网页控制台：勾选动作 → 点运行 → 实时日志 / 随时停止；并管理多个账号。

只用 Python 标准库实现（http.server），**不需要额外装任何依赖**。
默认只监听 127.0.0.1，只有本机能访问。
"""

from __future__ import annotations

import json
import os
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from ..accounts_store import AccountStore
from ..control import RunManager

STATIC_DIR = Path(__file__).resolve().parent
INDEX_FILE = STATIC_DIR / "index.html"

# 改完代码必须重启 web.bat 才会生效（Python 进程会缓存已加载的模块）。
# 这个版本号和 index.html 里的 UI_VERSION 对应，页面会拿它来发现"服务端还是旧代码"。
CODE_VERSION = "2026-10-13.1"


class Handler(BaseHTTPRequestHandler):
    server_version = "DouyinAutoWeb/0.1"
    protocol_version = "HTTP/1.1"

    # 由 create_server 注入
    manager: RunManager = None  # type: ignore[assignment]
    store: AccountStore = None  # type: ignore[assignment]
    targets = None
    questions = None
    agent = None
    logger = None

    # ---------------- 基础工具 ----------------
    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def _json(self, data, code: int = 200) -> None:
        self._send(code, json.dumps(data, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def _body(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b""
            return json.loads(raw.decode("utf-8")) if raw else {}
        except Exception:  # noqa: BLE001
            return {}

    def log_message(self, fmt, *args) -> None:
        if self.logger is not None:
            self.logger.debug("web: " + fmt, *args)

    # ---------------- GET ----------------
    def do_GET(self) -> None:  # noqa: N802
        try:
            self._do_get()
        except Exception as exc:  # noqa: BLE001 - 出错也要给前端一个 JSON，别把连接搞断
            self._safe_error(exc)

    def _do_get(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path

        if path in ("/", "/index.html"):
            try:
                html = INDEX_FILE.read_bytes()
            except Exception as exc:  # noqa: BLE001
                self._send(500, f"index.html 读取失败：{exc}".encode("utf-8"), "text/plain; charset=utf-8")
                return
            self._send(200, html, "text/html; charset=utf-8")
            return

        if path == "/api/state":
            self._json(self._state_payload())
            return

        if path == "/api/dashboard":
            # ★ 数据面板：操作号统计 + 目标号统计（days=1/7/30）
            from .. import stats

            qs = parse_qs(parsed.query)
            try:
                days = int((qs.get("days") or ["1"])[0])
            except Exception:  # noqa: BLE001
                days = 1
            try:
                data = stats.collect(
                    self.manager.cfg,
                    self.store.list(),
                    self.targets.list() if self.targets is not None else [],
                    days=days,
                )
            except Exception as exc:  # noqa: BLE001
                self._json({"ok": False, "message": f"统计失败：{exc}"})
                return
            data["ok"] = True
            data["accounts"] = [{"序号": i, **s} for i, s in enumerate(data.get("accounts") or [], 1)]
            data["targets"] = [{"序号": i, **s} for i, s in enumerate(data.get("targets") or [], 1)]
            self._json(data)
            return

        if path == "/api/logs":
            qs = parse_qs(parsed.query)
            try:
                since = int((qs.get("since") or ["0"])[0])
            except Exception:  # noqa: BLE001
                since = 0
            lines, total = self.manager.log_buffer.since(since)
            self._json({"lines": lines, "next": total, "state": self.manager.snapshot()})
            return

        if path == "/api/chat":
            qs = parse_qs(parsed.query)
            try:
                since = int((qs.get("since") or ["0"])[0])
            except Exception:  # noqa: BLE001
                since = 0
            events, total = self.agent.events_since(since)
            self._json(
                {
                    "events": events,
                    "next": total,
                    "agent": self.agent.snapshot(),
                    "state": self.manager.snapshot(),
                }
            )
            return

        if path == "/api/settings/deepseek":
            from ..agent import key_source

            cfg = self.manager.cfg
            key = self.agent.client.api_key or ""
            self._json(
                {
                    "ok": True,
                    "ready": self.agent.ready,
                    "model": self.agent.client.model,
                    "base_url": self.agent.client.base_url,
                    "key_source": key_source(cfg),
                    "key_tail": ("…" + key[-4:]) if len(key) >= 8 else "",
                }
            )
            return

        self._json({"ok": False, "message": "未知接口"}, 404)

    # ---------------- POST ----------------
    def do_POST(self) -> None:  # noqa: N802
        try:
            self._do_post()
        except Exception as exc:  # noqa: BLE001
            self._safe_error(exc)

    def _safe_error(self, exc: Exception) -> None:
        import traceback

        if self.logger is not None:
            self.logger.error("网页接口出错：%s", exc)
            self.logger.debug(traceback.format_exc())
        try:
            self._json({"ok": False, "message": f"服务端出错：{exc}"}, 500)
        except Exception:  # noqa: BLE001
            pass

    def _do_post(self) -> None:
        path = urlparse(self.path).path
        data = self._body()

        if path == "/api/start":
            actions = [a for a in ("like", "collect", "comment") if data.get(a)]
            if not actions:
                self._json({"ok": False, "message": "至少要勾选一个动作（点赞 / 收藏 / 评论）"})
                return
            # 完播开关写进 config.yaml（跟延迟那些设置一样，跟着项目走）
            if "watch_full" in data or "watch_full_mute" in data:
                changes = {}
                if "watch_full" in data:
                    changes["actions.watch_full"] = bool(data.get("watch_full"))
                if "watch_full_mute" in data:
                    changes["actions.watch_full_mute"] = bool(data.get("watch_full_mute"))
                try:
                    self.manager.cfg.write_values(changes)
                    from ..config import Config as _C

                    self.manager.cfg = _C.load(self.manager.cfg.source_path)
                except Exception as exc:  # noqa: BLE001
                    self.logger.debug("写 watch_full 设置失败：%s", exc)
            account_id = str(data.get("account_id") or "")
            if not account_id:
                acc = self.store.default()
                account_id = acc.id if acc else ""
            ok, msg = self.manager.start(
                account_id=account_id,
                actions=actions,
                max_videos=int(data.get("max_videos") or 5),
                source=str(data.get("source") or "profile"),
                dry_run=bool(data.get("dry_run")),
                target_query=str(data.get("target_query") or ""),
                parallel=bool(data.get("parallel")),
                max_parallel=int(data.get("max_parallel") or 3),
            )
            self._json({"ok": ok, "message": msg, "state": self.manager.snapshot()})
            return

        if path == "/api/stop":
            ok, msg = self.manager.stop()
            self._json({"ok": ok, "message": msg})
            return

        if path == "/api/login":
            # 先看有没有任务在跑 —— 不能先建账号再启动，
            # 否则启动被拒时会留下一个没有用的空账号，看起来就像"点了没反应"
            if self.manager.state.running:
                self._json(
                    {
                        "ok": False,
                        "message": "现在有任务正在运行，请先点「停止运行」，再登录新账号",
                    }
                )
                return
            acc = self.store.create()
            ok, msg = self.manager.start(
                account_id=acc.id,
                actions=["like"],
                max_videos=1,
                source="profile",
                dry_run=False,
                mode="login",
            )
            if not ok:
                # 启动失败就把刚建的空账号删掉，别留垃圾
                try:
                    self.store.delete(acc.id)
                except Exception:  # noqa: BLE001
                    pass
                self._json({"ok": False, "message": f"无法开始登录：{msg}", "state": self.manager.snapshot()})
                return
            hint = "请在弹出的 Chrome 窗口里用抖音 App 扫码（窗口若没出现，看一下任务栏里的 Chrome）"
            self._json(
                {
                    "ok": True,
                    "message": f"已新建账号 {acc.id}；{hint}",
                    "account_id": acc.id,
                    "state": self.manager.snapshot(),
                }
            )
            return

        if path == "/api/browse":
            account_id = str(data.get("account_id") or "")
            if not account_id:
                self._json({"ok": False, "message": "先选一个账号"})
                return
            where = str(data.get("where") or "following").strip()
            query = str(data.get("target_query") or "").strip()
            if query:
                target = {"source": "search", "query": query}
            elif where in ("home", "首页"):
                target = {"source": "home", "query": ""}
            elif where in ("follow", "following", "feed", "关注流"):
                target = {"source": "feed", "query": ""}
            else:
                target = {"source": "profile", "query": ""}
            ok, msg = self.manager.start(
                account_id=account_id,
                actions=[],
                max_videos=1,
                source=target["source"],
                dry_run=True,
                kind="browse",
                stay_seconds=int(data.get("seconds") or 60),
                scroll=bool(data.get("scroll", True)),
                target_query=query,
            )
            self._json({"ok": ok, "message": msg, "state": self.manager.snapshot()})
            return

        if path == "/api/accounts/identify":
            account_id = str(data.get("account_id") or "")
            if not account_id:
                self._json({"ok": False, "message": "先选一个账号"})
                return
            acc = self.store.get(account_id)
            if acc is None:
                self._json({"ok": False, "message": "找不到这个账号"})
                return
            ok, msg = self.manager.start(
                account_id=acc.id, actions=["like"], max_videos=1,
                source="profile", dry_run=True, mode="identify",
            )
            self._json(
                {
                    "ok": ok,
                    "message": msg if not ok else f"正在识别「{acc.display_name()}」的昵称，十几秒后账号库会自动更新",
                    "state": self.manager.snapshot(),
                }
            )
            return

        if path == "/api/dashboard/export":
            # ★ 导出 Excel（两个 sheet），文件落在程序目录的 data\ 下
            from .. import stats

            try:
                days = int(data.get("days") or 1)
            except Exception:  # noqa: BLE001
                days = 1
            try:
                out = stats.export_excel(
                    self.manager.cfg,
                    self.store.list(),
                    self.targets.list() if self.targets is not None else [],
                    days=days,
                )
            except Exception as exc:  # noqa: BLE001
                self._json({"ok": False, "message": f"导出失败：{exc}"})
                return
            self._json({"ok": True, "message": f"已导出到 {out}", "path": str(out)})
            return

        if path == "/api/targets/add":
            query = str(data.get("query") or "").strip()
            # ★ 批量「只记抖音号」（网页端 ＋ 上传 txt 用）
            many = data.get("queries")
            if isinstance(many, list) and many:
                added = 0
                failed: list[str] = []
                for one in many:
                    one = str(one).strip()
                    if not one:
                        continue
                    try:
                        self.targets.add(nickname=one, url="", douyin_id=one)
                        added += 1
                    except Exception as exc:  # noqa: BLE001
                        failed.append(f"{one}({exc})")
                msg = f"已批量记入目标库 {added} 个抖音号（只记号码）"
                if failed:
                    msg += f"；失败 {len(failed)} 个：{'、'.join(failed[:3])}"
                self._json({"ok": True, "message": msg, "targets": self.targets.summary()})
                return
            # ★ 单个「只记抖音号」
            if bool(data.get("quick")) and query:
                t = self.targets.add(nickname=query, url="", douyin_id=query)
                self._json({
                    "ok": True,
                    "message": f"已把「{query}」记进目标库（只记抖音号，没抓头像）",
                    "targets": self.targets.summary(),
                    "target": t.to_dict() if hasattr(t, "to_dict") else None,
                })
                return
            if not query:
                self._json({"ok": False, "message": "填一个抖音号或主页链接"})
                return
            acc = self.store.get(str(data.get("account_id") or "")) or self.store.default()
            if acc is None:
                self._json({"ok": False, "message": "账号库里没有账号，先登录一个"})
                return
            ok, msg = self.manager.start(
                account_id=acc.id, actions=["like"], max_videos=1, source="search",
                dry_run=True, mode="add_target", target_query=query,
            )
            self._json({"ok": ok, "message": msg if not ok else f"正在搜索并保存目标「{query}」，十几秒后目标库里会出现"})
            return

        if path == "/api/targets/delete":
            key = str(data.get("key") or data.get("id") or "")
            ok, msg = self.targets.delete(key)
            self._json({"ok": ok, "message": msg, "targets": self.targets.summary()})
            return

        if path == "/api/targets/rename":
            key = str(data.get("key") or data.get("id") or "")
            nickname = str(data.get("nickname") or "").strip()
            if not nickname:
                self._json({"ok": False, "message": "名字不能为空"})
                return
            ok, msg = self.targets.rename(key, nickname)
            self._json({"ok": ok, "message": msg, "targets": self.targets.summary()})
            return

        if path == "/api/accounts/rename":
            account_id = str(data.get("account_id") or "")
            nickname = str(data.get("nickname") or "").strip()
            acc = self.store.get(account_id)
            if acc is None:
                self._json({"ok": False, "message": "找不到这个账号"})
                return
            if not nickname:
                self._json({"ok": False, "message": "昵称不能为空"})
                return
            self.store.update_identity(acc.id, nickname, acc.sec_uid)
            self._json(
                {
                    "ok": True,
                    "message": f"已把账号 {acc.id} 的名字改成「{nickname}」",
                    "accounts": self.store.summary(),
                }
            )
            return

        if path == "/api/accounts/delete":
            ok, msg = self.store.delete(str(data.get("account_id") or ""))
            self._json({"ok": ok, "message": msg, "accounts": self.store.summary()})
            return

        if path == "/api/logs/clear":
            self.manager.log_buffer.clear()
            self._json({"ok": True, "next": self.manager.log_buffer.total})
            return

        # ---------------- 智能体对话 ----------------
        if path == "/api/chat":
            ok, msg = self.agent.submit(str(data.get("text") or ""))
            self._json({"ok": ok, "message": msg, "agent": self.agent.snapshot()})
            return

        if path == "/api/chat/reset":
            self.agent.reset()
            self._json({"ok": True, "message": "对话已清空"})
            return

        if path == "/api/chat/stop":
            ok, msg = self.manager.stop()
            self._json({"ok": True, "message": msg if ok else "当前没有任务在运行"})
            return

        if path == "/api/settings/deepseek":
            from ..agent import key_source, save_api_key

            api_key = str(data.get("api_key") or "").strip()
            model = str(data.get("model") or "").strip()
            try:
                save_api_key(self.manager.cfg, api_key, model)
            except Exception as exc:  # noqa: BLE001
                self._json({"ok": False, "message": f"保存失败：{exc}"})
                return
            if model:
                self.manager.cfg.deepseek.model = model
            if api_key:
                self.manager.cfg.deepseek.api_key = api_key
            self.agent.reload_client()
            self._json(
                {
                    "ok": True,
                    "message": "已保存（来源：" + (key_source(self.manager.cfg) or "未知") + "）",
                    "ready": self.agent.ready,
                    "model": self.agent.client.model,
                }
            )
            return

        self._json({"ok": False, "message": "未知接口"}, 404)

    # ---------------- 内部 ----------------
    def _state_payload(self) -> dict:
        cfg = self.manager.cfg
        return {
            "ok": True,
            "code_version": CODE_VERSION,
            "server_started": getattr(self, "server_started", ""),
            "state": self.manager.snapshot(),
            "accounts": self.store.summary(),
            "targets": self.targets.summary() if self.targets is not None else {"count": 0, "targets": []},
            "questions": self.questions.list() if self.questions is not None else [],
            "defaults": {
                "actions": cfg.enabled_actions(),
                "max_videos": cfg.actions.max_videos,
                "source": cfg.target.source,
                "target_query": cfg.target.query,
                "skip_pinned": cfg.target.skip_pinned,
                "login_timeout": cfg.login.timeout_seconds,
                "reverify_after": cfg.delays.reverify_after,
                "watch_full": getattr(cfg.actions, "watch_full", False),
                "watch_full_mute": getattr(cfg.actions, "watch_full_mute", True),
            },
        }


def create_server(cfg, logger, port: int = 8765, host: str = "127.0.0.1"):
    """创建一个（端口被占用时自动顺延的）HTTP 服务。"""
    from ..agent import DouyinAgent
    from ..presets_store import PresetStore
    from ..questions_store import QuestionStore
    from ..targets_store import TargetStore

    store = AccountStore(cfg, logger)
    store.ensure_one()  # 迁移老数据 / 至少保证有一个账号
    targets = TargetStore(cfg, logger)
    questions = QuestionStore(cfg, logger)
    presets = PresetStore(cfg, logger)
    manager = RunManager(cfg, logger, store, targets=targets)
    agent = DouyinAgent(
        cfg, logger, store, manager, targets=targets, questions=questions, presets=presets
    )

    bound = type(
        "BoundHandler",
        (Handler,),
        {
            "manager": manager,
            "store": store,
            "targets": targets,
            "questions": questions,
            "presets": presets,
            "agent": agent,
            "logger": logger,
            "server_started": time.strftime("%Y-%m-%d %H:%M:%S"),
        },
    )
    last_error: Exception | None = None
    for candidate in range(port, port + 20):
        try:
            httpd = ThreadingHTTPServer((host, candidate), bound)
            httpd.daemon_threads = True
            return httpd, candidate, manager, store
        except OSError as exc:
            last_error = exc
            continue
    raise RuntimeError(f"{port}~{port + 19} 这些端口都被占用了：{last_error}")


def open_url(url: str, logger=None) -> bool:
    """在默认浏览器里打开网址。

    Windows 上 webbrowser 有时挑不到浏览器（或静默失败），所以优先用 os.startfile，
    再依次退回到常见浏览器 / webbrowser 模块，最后把网址打印出来让用户自己点。
    """
    try:
        if os.name == "nt":
            os.startfile(url)  # noqa: S606 - 就是要在本机默认浏览器里打开本机地址
            return True
    except Exception as exc:  # noqa: BLE001
        if logger is not None:
            logger.debug("os.startfile 打开浏览器失败：%s", exc)

    for name in ("chrome", "msedge", "firefox", "windows-default"):
        try:
            if webbrowser.get(name).open(url, new=2):
                return True
        except Exception:  # noqa: BLE001
            continue
    try:
        if webbrowser.open(url, new=2):
            return True
    except Exception as exc:  # noqa: BLE001
        if logger is not None:
            logger.debug("webbrowser 打开失败：%s", exc)

    if logger is not None:
        logger.warning("没能自动打开浏览器，请手动复制这个地址到浏览器：%s", url)
    return False


def serve(cfg, logger, port: int = 8765, open_browser: bool = True) -> int:
    httpd, real_port, manager, store = create_server(cfg, logger, port)
    url = f"http://127.0.0.1:{real_port}/"

    logger.info("=" * 62)
    logger.info("网页控制台已启动：%s", url)
    logger.info("账号库目录：%s", store.root)
    logger.info("（关闭这个窗口 / 按 Ctrl+C 即可停止网页服务；点网页上的「停止运行」只中断任务）")
    logger.info("=" * 62)

    if open_browser:
        logger.info("正在自动打开浏览器…（没弹出来就手动复制上面的地址）")
        threading.Timer(1.2, lambda: open_url(url, logger)).start()

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        logger.info("收到 Ctrl+C，正在关闭网页服务…")
    finally:
        try:
            manager.stop()
        except Exception:  # noqa: BLE001
            pass
        try:
            httpd.shutdown()
        except Exception:  # noqa: BLE001
            pass
        httpd.server_close()
    return 0
