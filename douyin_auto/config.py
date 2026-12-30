"""配置读取：把 config.yaml 变成带 IDE 补全的 dataclass。"""

from __future__ import annotations

import os
import shutil
import sys
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any

import yaml


# 内置默认配置（config.yaml 缺失时的最后兜底，保证"写设置"永远能成功）
DEFAULT_CONFIG_TEXT = """
browser:
  # ★ v1.5.3：省内存模式与「使用 GPU 加速」互斥（勾 GPU 会自动关掉省内存模式）
  low_memory: false
  use_gpu: false
  # ★ v1.5.4：登录态自动快照（放 accounts/<id>/state_backup/，只备份不改原文件）
  login_backup_enabled: true
  login_backup_keep: 5
  login_backup_interval_hours: 24
actions:
  like: true
  collect: true
  comment: true
  max_videos: 5
  only_if_not_done: true
  unknown_state_policy: skip
  verify_after_click: true
  verify_wait_seconds: 120
  # ★ v1.5.7：检测到验证码时**不停浏览器、不关页面**，等你手动过验证的秒数（0=不等待，回到旧行为）
  captcha_wait_seconds: 120
  # ★ v1.5.7：等待期间保持页面原样（不做任何点击/滑动，避免干扰你输入）
  captcha_keep_page: true
  # ★ v1.5.10：命中**滑块验证码**的那个账号 → 桌面弹提醒：立刻弹 1 次，
  #   之后每 captcha_popup_interval 秒再弹 1 次，累计 captcha_popup_max 次就停（0=不弹）。
  #   只弹"触发验证码的那个账号/窗口"，别的账号不受影响；验证通过立刻停止。
  captcha_popup_interval: 20.0
  captcha_popup_max: 3
  gap_unit: second
  gap_min: 8
  gap_max: 20
  recommend_scroll_seconds: 30
  # ★ v1.0.5：「只浏览」时每多少秒推进到下一个作品（默认 30 秒，最小 1 秒；0/写坏回落 30）
  browse_scroll_seconds: 30.0
  # ★ v1.5.2：点赞/收藏/评论**各自的前置观看时长**（点进作品后先看多久再做这个动作）。
  #   用户要求：观看 8~20 秒随机再点赞 → 再观看 8~20 秒再收藏 → 再观看 8~20 秒再评论；
  #   单位三行共用（second=秒 / minute=分钟，分钟模式允许 0.3 这种小数）。
  pre_wait_enabled: true
  pre_wait_unit: second
  pre_like_min: 8
  pre_like_max: 20
  pre_collect_min: 8
  pre_collect_max: 20
  pre_comment_min: 8
  pre_comment_max: 20
  # ★ v1.5.3：搜索目标账号之前的「推荐页预热浏览」（默认开）
  prebrowse_enabled: true
  prebrowse_min: 8
  prebrowse_max: 20
  prebrowse_unit: second
  # ★ v1.5.3 / ★ v1.0：每次观看视频时切清晰度 / 默认静音播放
  #   quality_sd=true → **优先 540P 标清，其次 720P 高清**（都没有就保留当前清晰度）；
  #   入口 = 播放器底部「倍速左边」那个清晰度按钮（智能/标清/高清/超清）
  quality_sd: true
  mute_by_default: true
  # ★ v1.5.4 / ★ v1.0 / ★ v1.0.2「推荐功能」：默认**不勾选**（不勾选 = 整套流程与以前完全一样）
  #   ★ v1.0.2（本次）：勾选后每个作品的动作顺序改成
  #       进入作品页 → **关闭自动连播** → 等 `recommend_press_wait` 秒 → **按 P 推荐**
  #       （没命中再点「⋯ → 推荐」）→ 点赞（右侧竖排第 1 个）→ 收藏（第 3 个）→ 评论（第 2 个）
  recommend_click_enabled: false
  recommend_new_tab: true
  recommend_click_wait: 1.5
  # ★ v1.0.2（本次）新增：**按 P 推荐之前先等多少秒**（用户要求 5 秒，可随时「停止运行」中断）
  recommend_press_wait: 5.0
  # ★ v1.0.6（本次）新增：「只盯今天的新作品（循环监测）」模式（默认**不勾选**）
  #   勾选后：操控操作号进目标主页 → 先检测今天是否有新作品 → 有就对这些【今天发布的新作品】
  #   做推荐+点赞+收藏+评论 → 全部处理完 → 回大厅进推荐页按设置时间浏览 → 时间到再次检测…
  #   一直循环，直到控制台填的运行分钟数到点，或（填 0 = 不限时）直到手动停止。
  new_works_mode_enabled: false
  # 运行分钟数（0 / 留空 = 不限时，直到手动点「⏹ 停止运行」）
  new_works_minutes: 0.0
  # ★ v1.0.9（本次）新增：**判定依据 = 作品页左下角作者行的时间（@昵称 · 14小时前）+ 小时阈值**
  #   年龄小时数 <= 这个阈值 **且** 该作品没被处理过 → 对它做 推荐+点赞+收藏+评论；
  #   否则跳过这一条（继续看下一条，最多 new_works_scan_count 条）。
  #   单位=小时，允许小数（如 0.5）；**0 / 负数 → 回退旧的"是否今天"日历判定**（日志说明）。
  new_works_max_age_hours: 2.0
  # 一轮最多"点开看"几条作品（默认 3）——主页是"新的在上"，这条只为容忍**置顶**旧作品
  new_works_scan_count: 3
comments:
  file: data/comments.txt
  format: auto
  avoid_repeat: true
  recent_memory: 50
  min_length: 2
  max_length: 60
  source: ai_category
  ai_generate: false
  ai_max_chars: 15
  ai_fallback_library: true
delays:
  action_min: 0.8
  action_max: 2.6
  watch_min: 5.0
  watch_max: 15.0
  between_actions_min: 8.0
  between_actions_max: 25.0
  reverify_after: 25
logging:
  level: INFO
  dir: logs
deepseek:
  api_key: ""
  base_url: https://api.deepseek.com
  model: deepseek-flash
monitor:
  browse_limit: 5
update:
  enabled: true
  channel_url: "http://127.0.0.1:8787/manifest.json"
  auto_check_on_start: true
  ask_before_apply: true
"""
# ------------------------------------------------------------
#  ★ v1.5.2：分动作「前置观看时长」的字段映射与日志文案
# ------------------------------------------------------------

#: 动作 -> ActionsConfig 里的 (下限字段, 上限字段)
_PRE_WAIT_FIELDS = {
    "like": ("pre_like_min", "pre_like_max"),
    "collect": ("pre_collect_min", "pre_collect_max"),
    "comment": ("pre_comment_min", "pre_comment_max"),
}

#: 动作 -> 中文名（日志里用）
PRE_WAIT_LABELS = {"like": "点赞", "collect": "收藏", "comment": "评论"}


def _one_key(raw, default: str) -> str:
    """★ v1.0.19：把配置里的"一个键"洗成可以交给 `keyboard.press()` 的小写单字符。

    · 空 / 写坏 / 不是单个可打印字符 → 回退 `default`（点赞 z / 收藏 c）；
    · "Z" / " z " / "z" 都认（统一小写）；
    · 允许的字符保持宽松（字母/数字/F1~F12 之外的单个键名就按原样返回），
      但**永远只返回一个键**（绝不返回 "zz" 这种，避免"连环按"）。
    """
    txt = str(raw if raw is not None else "").strip().lower()
    if not txt:
        return default
    if len(txt) == 1:
        return txt
    # F1~F12 这类多字符键名照收（用户可能想改成功能键），其余一律回退默认
    if txt.startswith("f") and txt[1:].isdigit() and 1 <= int(txt[1:]) <= 12:
        return txt
    return default


def pre_wait_text(kind: str, secs: float, unit: str = "second", lo: float = 0.0, hi: float = 0.0) -> str:
    """前置观看时长的日志文案（★ v1.5.2，单测直接断言这个字符串）。

        秒模式  ：观看 13.4 秒后点赞（8~20 秒随机）
        分钟模式：观看 17.8 秒后评论（分钟模式=0.3 分钟）
    """
    label = PRE_WAIT_LABELS.get(str(kind or "").lower(), "动作")
    if str(unit or "").lower() == "minute":
        return f"观看 {float(secs):.1f} 秒后{label}（分钟模式={float(secs) / 60.0:.1f} 分钟）"
    return f"观看 {float(secs):.1f} 秒后{label}（{float(lo):g}~{float(hi):g} 秒随机）"


def prebrowse_text(secs: float, unit: str = "second", every: float = 30.0) -> str:
    """搜索前「推荐页预热浏览」的日志文案（★ v1.5.3，单测直接断言这个字符串）。

        搜索目标前先浏览推荐页 13.2 秒（每 30 秒滑动一条，不点赞不收藏不评论）…
    """
    tail = f"（每 {float(every):.0f} 秒滑动一条，不点赞不收藏不评论）…"
    if str(unit or "").lower() == "minute":
        return f"搜索目标前先浏览推荐页 {float(secs):.1f} 秒（{float(secs) / 60.0:.2f} 分钟）{tail}"
    return f"搜索目标前先浏览推荐页 {float(secs):.1f} 秒{tail}"


def _code_root() -> Path:
    """代码/内置资源所在目录（打包成 exe 后是临时解包目录）。"""
    return Path(__file__).resolve().parent.parent

def runtime_root() -> Path:
    """配置文件、账号库、日志放哪儿。

    - 开发时：项目根目录（本文件的上两级）
    - 打包成 exe 后：exe 所在目录（这样每个人的账号、日志都在自己电脑上，
      而不是塞进只读的临时解包目录里）
    """
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return _code_root()


PROJECT_ROOT = runtime_root()
BUNDLE_ROOT = _code_root()
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config.yaml"


def ensure_runtime_files(logger=None) -> None:
    """第一次运行时，把内置的 config.yaml / 评论素材复制到运行目录。

    对打包好的 exe 很重要：否则用户拿到软件后没有配置文件、没有评论素材。
    """
    try:
        PROJECT_ROOT.mkdir(parents=True, exist_ok=True)
        pairs = [
            (BUNDLE_ROOT / "config.yaml", PROJECT_ROOT / "config.yaml"),
            (BUNDLE_ROOT / "data" / "comments.txt", PROJECT_ROOT / "data" / "comments.txt"),
        ]
        for src, dst in pairs:
            if dst.exists() or not src.exists():
                continue
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dst)
            if logger is not None:
                logger.info("已生成默认文件：%s", dst)
    except Exception as exc:  # noqa: BLE001
        if logger is not None:
            logger.debug("初始化运行目录失败（不影响启动）：%s", exc)


def _build(cls, data: Any):
    """用 dict 构造 dataclass，只取认识的字段，多余字段忽略（并提示）。"""
    if data is None:
        return cls()
    if not isinstance(data, dict):
        raise TypeError(f"配置项 {cls.__name__} 应该是字典，实际是 {type(data).__name__}")
    known = {f.name for f in fields(cls)}
    unknown = set(data) - known
    if unknown:
        print(f"[配置] 忽略 {cls.__name__} 里无法识别的字段: {', '.join(sorted(unknown))}")
    # 各配置段都是扁平的标量字段，逐段显式调用 _build，这里不需要递归
    return cls(**{k: v for k, v in data.items() if k in known})


@dataclass
class BrowserConfig:
    engine: str = "chromium"
    channel: str = "auto"
    headless: bool = False
    slow_mo: int = 0
    window_width: int = 1440
    window_height: int = 900
    user_data_dir: str = ".browser-profile"
    locale: str = "zh-CN"
    timezone: str = "Asia/Shanghai"
    stealth: bool = True
    # Playwright 默认是 False，等于给 Chrome 加 --no-sandbox：
    # 顶部会弹「不受支持的命令行标记」警告条，而且本身就是自动化特征，所以要开着。
    chromium_sandbox: bool = True
    # ★ 省内存模式：不加载图片 + 禁 GPU/扩展/后台联网，并压低 V8 堆上限。
    #   抖音的点赞/收藏/评论全是 DOM 操作，不看图片也能做（页面会看起来是空图）。
    #   并行跑多个账号、或者电脑内存吃紧时打开它，一个窗口能省几百 MB。
    low_memory: bool = False
    # ★ v1.5.3：使用 GPU 加速（显卡渲染，减轻 CPU 渲染负担）。
    #   ⚠️ 诚实说明：它**不会降低内存占用**，只是把渲染交给显卡、界面更流畅；
    #   想省内存请用 low_memory。两者互斥：勾了 GPU 会自动关掉省内存模式。
    #   生效方式：启动 Chrome 时**不加 --disable-gpu**，并追加
    #   --ignore-gpu-blocklist / --enable-gpu-rasterization / --enable-zero-copy / --use-angle=d3d11
    use_gpu: bool = False
    # ★ v1.0.7：**窗口最小化**（用户要求 B：「让这些最小化的窗口除了有验证码的时候弹窗，
    #   其他时候都不弹窗也可以」）。
    #   true（默认）= 登录确认之后用 CDP `Browser.setWindowBounds(windowState="minimized")`
    #       把窗口最小化 → 它平时既不抢焦点、也不会弹到最前面；
    #       **只有遇到验证码**才会自动恢复出来并提醒你（focus.for_captcha）。
    #   false = 窗口保持正常，但代码里**除验证码外一律不 bring_to_front**（依然不抢焦点）。
    #   ⚠ 与 `low_memory` / `use_gpu` 无关，可以同时开。
    keep_minimized: bool = True
    # ★ v1.0.28（本轮·P0）：**废弃** —— 以前它会给启动参数加 `--window-position=20000,20000`
    #   把窗口"藏在屏幕外"。真机后果正是用户报的「**任务栏里的窗口点不开**」：点任务栏还原时
    #   Chrome 还原在同一个离屏坐标，屏幕上看不见。
    #   现在**这个配置项不再生效**（读得到、不报错），窗口一律：正常创建 → **只最小化**
    #   （CDP `windowState=minimized` + Win32 `ShowWindow(SW_MINIMIZE)`）。
    offscreen_start: bool = False
    # ★ v1.0.15（任务 A）：**手动优先** —— 你自己点出来的窗口，程序绝不再按回去。
    #   用户原话：「现在窗口确实不会主动弹出（很好），但**我主动点这个窗口时它要弹出**啊，
    #   现在我点它它都不弹出。我只是要它**不要自动弹出**（除验证码等问题），
    #   但**不能我点它也不弹**。」
    #   口径：只要检测到窗口状态变成 normal/maximized（我们自己的期望状态是 minimized
    #   → 只可能是你手动点出来的）→ 进入 manual_override：
    #     · 这期间 `enforce_minimized` / `enforce_offscreen` **一个 CDP 调用都不做**；
    #     · 并且把窗口**挪回屏幕内可见位置**（居中），让你真的能看到；
    #     · 本项 = 多少秒没有新的手动激活就**自动恢复后台模式**；
    #       ★ v1.0.28：默认 **1800 秒 = 30 分钟**（用户口径："手动打开后 30 分钟内不允许
    #       自动收纳"）；**下限也是 30 分钟** —— 老配置里写的 600 会按 1800 执行，并记一行说明；
    #       填 0 或负数 = 不超时（一直手动优先，直到切换目标/账号）。
    manual_override_seconds: float = 1800.0
    # ★ v1.0.17（紧急修复）：**需要登录时窗口必须看得见**。
    #   用户原话：「我需要**打开浏览器的窗口**啊，**窗口打不开我连登录账号都不可以**」。
    #   一旦检测到"需要登录"（未登录 / 出现登录页 / 二维码 / 短信验证码），程序会立刻把窗口
    #   挪到屏幕内居中 + 正常 + 置前（reason="login"），并进入 login 可见模式：
    #     · 登录完成前**绝不再最小化 / 挪回屏幕外**；
    #     · 登录成功后自动回到后台运行模式（重新最小化 + 挪到屏幕外）；
    #     · 本项 = 等你扫码的**最长秒数**（默认 300 = 5 分钟）；超时后窗口**保持可见**
    #       （不再偷偷藏起来），什么时候关由你决定。
    login_visible_seconds: float = 300.0
    # ★ v1.5.4：登录态持久化加强（用户："能不能加强一下账号库中登录态的持续时间"）。
    #   login_backup_enabled：每天首次运行某账号（或每隔 login_backup_interval_hours 小时）时，
    #       把该账号 profile 里与登录态相关的关键文件**增量备份**到
    #       accounts/<id>/state_backup/<时间戳>/（Cookies、Local Storage、Session Storage、
    #       Preferences、Login Data …）；**只备份，绝不删原文件**。
    #   login_backup_keep：最多保留几份快照（更旧的自动清理，默认 5）。
    login_backup_enabled: bool = True
    login_backup_keep: int = 5
    login_backup_interval_hours: float = 24.0
    # 调试产物文件名前缀（并行跑多账号时由程序自动填账号 id，避免截图/源码互相覆盖）
    artifact_tag: str = ""


@dataclass
class LoginConfig:
    url: str = "https://www.douyin.com/"
    timeout_seconds: int = 300


@dataclass
class TargetConfig:
    source: str = "feed"  # feed | profile | search
    skip_pinned: bool = True  # profile/search 模式下跳过作者置顶的作品
    query: str = ""  # source=search 时：抖音号、昵称关键词、或主页链接


@dataclass
class UpdateConfig:
    """自动更新（客户端只读取；发布权限在主体那边）。"""

    enabled: bool = True
    # 稳定版通道（发给朋友的软件用这个地址）；你自己的测试版改成 ...:8788/manifest.json
    channel_url: str = "http://127.0.0.1:8787/manifest.json"
    auto_check_on_start: bool = False   # 启动时静默检查一次（只提示，不自动装）
    ask_before_apply: bool = True


@dataclass
class ActionsConfig:
    like: bool = True
    collect: bool = True
    comment: bool = True
    share: bool = False
    max_videos: int = 1
    #: ★ v1.0.10：`max_videos` 是不是**用户在 config.yaml 里明确设过**的？
    #:   为什么要它：「只盯新作品」模式的一轮检测条数 = 用户设置的「每个目标 N 条作品」，
    #:   但"没设"与"设成 1"必须区分开（没设要回退 new_works_scan_count）。
    #:   由 `Config.load()` 在 YAML 里**真的存在** actions.max_videos 时置 True；
    #:   控制台/CLI/智能体改过以后也置 True（见 cli.py --max-videos 与 web/agent 的写入路径）。
    max_videos_explicit: bool = field(default=False, compare=False)
    only_if_not_done: bool = True
    unknown_state_policy: str = "skip"  # skip | click
    verify_after_click: bool = True
    # 评论触发抖音「短信验证」时，等你手动完成的秒数（0 = 不等待，直接跳过评论）
    verify_wait_seconds: float = 120.0
    # ==== ★ v1.5.7：检测到验证码 → **不关页面、不停浏览器**，等你手动过验证 ====
    # 用户原话：「对于那个弹出验证码的处理，你不应该立马关闭这个页面，你应该在验证码页面
    #           停留两分钟，之后再关闭页面，要不然我无法输入验证码，请优化修改。」
    # 规则：
    #   · captcha_wait_seconds > 0：命中验证码后**保持页面原样**等你手动完成，
    #     每 0.5 秒看一眼"验证码没了没"；你过了 → 继续原来的任务流程（不写 need_captcha 标记）；
    #     到点还没过 → 才打 need_captcha 标记 + 中止该账号（其它账号照跑）；
    #   · captcha_wait_seconds = 0：回到旧行为（立即中止该账号、立刻打标记），一秒都不等；
    #   · 等待全程不做任何点击/滑动（怕干扰你输入）；点「停止运行」≤1 秒中断并照旧关浏览器。
    captcha_wait_seconds: float = 120.0
    # ★ v1.5.7：等待验证码期间保持页面原样（True=不动页面；False 目前只影响日志文案）
    captcha_keep_page: bool = True
    # ==== ★ v1.5.10（任务 22）：滑块验证码「强制弹窗」提醒 ====
    # 用户原话：「对于**滑块验证码**问题的**强制弹窗**，**只弹触发验证码的浏览器**，
    #           **每 20 秒弹一次**，**弹三次就停止弹窗**，**不用牵连到其他窗口的弹窗**。」
    # 规则：
    #   · 只有命中**滑块类**验证码（滑块验证 / 拖动滑块 / 完成验证 + 页面上的滑块挑战文案）
    #     的那个账号才弹；短信/图形验证码照旧只走控制台提示条（不打扰你）；
    #   · 命中当下**立刻**弹第 1 次 → 之后每 captcha_popup_interval 秒再弹 1 次，
    #     累计 captcha_popup_max 次就**停止弹窗**（0 = 完全不弹）；
    #   · 期间验证码通过了（你手动过验证）→ **立刻停止**后续弹窗，并清掉 need_captcha 标记；
    #   · 弹窗是**非模态置顶小窗**（不抢键盘焦点、不挡浏览器中间的验证码），
    #     同一账号同时只有 1 个窗口；别的账号哪怕同时在跑也收不到提醒；
    #   · 账号上的 need_captcha 标记与"等你 2 分钟手动输入"的老逻辑**完全不变**。
    captcha_popup_interval: float = 20.0
    captcha_popup_max: int = 3
    # 完播：动作做完后，如果这条视频还没播完，就让它播到底再走
    watch_full: bool = False
    watch_full_mute: bool = True  # 完播时静音播放（浏览器不允许带声音自动播放）
    watch_full_max_seconds: float = 300.0  # 最多等多久（防止超长视频卡住）
    # ★ 大厅闲逛：每做完一个目标号（点赞/收藏/评论或其中一个），先回大厅滑一会儿再继续
    video_dwell: bool = True     # 每条作品做完动作后，留在该视频继续看 8~20 秒
    lobby_idle: bool = True
    lobby_idle_min: float = 8.0     # 随机停留下限（秒）★老字段，秒模式仍然生效
    lobby_idle_max: float = 20.0    # 随机停留上限（秒）★老字段
    # ★ 间隔（每条作品之后 / 回大厅闲逛）的单位与时长：
    #   gap_unit = second → 用 gap_min~gap_max 秒（0 表示沿用上面的 lobby_idle_min/max）
    #   gap_unit = minute → 用 gap_min~gap_max **分钟**（例如 2~5 分钟，养号更自然、更省风控）
    #   控制台「间隔单位」那一行就是改这三个字段；智能体用 update_settings 也能改。
    gap_unit: str = "second"        # second（秒）/ minute（分钟）
    gap_min: float = 8.0            # 分钟模式下就是分钟数
    gap_max: float = 20.0
    # ★ v1.5.1：回大厅「推荐」页浏览时，每多少秒向下滑动一次。
    #   用户要求：点击大厅左侧「推荐」→ 只对推荐页的作品滑动浏览，
    #   **30 秒滑动一次**，不点赞不收藏不评论；时间到了继续剩下的目标/工作。
    recommend_scroll_seconds: float = 30.0
    # ★ v1.0.5：「只浏览」时**每多少秒推进到下一个作品**（actions.browse_scroll_seconds，默认 30）。
    #   用户口径：从作者主页列表**最上面**那条开始，**每 30 秒**自动滑到下一个视频，
    #   **全程不做任何操作**（不点赞/不收藏/不评论/不关注），直到设定的浏览时间用完。
    #   写坏了（<=0 / 非数字）→ 回落 30；最小夹到 1 秒（防止把页面刷爆）。
    browse_scroll_seconds: float = 30.0
    # ★ v1.4.6：「🚀 一键全自动」每个目标处理几条作品
    #   控制台「一键全自动」旁边的输入框就是改这一行（默认 3，范围 1~20），
    #   点一次按钮会写回 config.yaml，重启后还记住上次填的。
    auto_all_count: int = 3

    # ==== ★ v1.0.1（任务 23）：进目标主页后停留多久再补齐昵称/头像 ====
    # 用户原话：「可以在主页停留 10 秒来对目标账号库那些仅录入抖音号的目标账号进行
    #           头像和昵称的录入。」
    # 规则：
    #   · 程序进入**目标用户主页**（搜索进主页 / 链接进主页 / 作品链接→作者主页）后，
    #     先停留这么多秒让页面把作者资料渲染完，再读昵称 + 头像并写回目标账号库；
    #   · profile_fill_wait = 0 → 一秒都不等，进去就立刻读（页面没渲染完就可能读不到）；
    #   · 这段等待是**可中断**的（interrupt.sleep_interruptible + stop_token），
    #     点「停止运行」最多 0.25 秒就停，不用等这几秒走完；
    #   · 只对**已经在目标账号库里**的目标生效，只补空字段（已有真昵称/真头像绝不覆盖）；
    #   · 补资料失败只记一行日志，绝不影响点赞/收藏/评论主流程。
    profile_fill_wait: float = 10.0
    # ★ v1.0.35（用户要求）：每个操作号每天最多做几个作品（点赞/收藏/评论算 1 个）；0 = 不限
    daily_work_limit: int = 10

    # ==== ★ v1.5.2：分动作「前置观看时长」（用户要求）====
    # 用户原话：点击视频后**观看 8-20 秒随机**再点赞，点赞后再观看 8-20 秒再收藏，
    #           收藏后再观看 8-20 秒再评论；这个 8-20 秒要能在控制台设置，
    #           **分秒和分钟两类**。
    # 规则（写清楚了，免得踩坑）：
    #   · 只对**启用的动作**插入等待：没勾收藏，就不会有"收藏前观看"这一段；
    #   · 单位 pre_wait_unit 三个动作**共用**：second（秒）/ minute（分钟），
    #     分钟模式允许小数（0.3 = 18 秒）；
    #   · 数值 <=0 会被**夹回默认值**（min→8 / max→20），不是"不等待"；
    #   · 这段等待可随时「停止运行」秒停（走 interrupt.sleep_interruptible）；
    #   · pre_wait_enabled=false 时完全不插这段，回到老的
    #     delays.watch_min/max（进作品先看一会儿）+ delays.between_actions_min/max（动作间隔）。
    pre_like_min: float = 8.0
    pre_like_max: float = 20.0
    pre_collect_min: float = 8.0
    pre_collect_max: float = 20.0
    pre_comment_min: float = 8.0
    pre_comment_max: float = 20.0
    pre_wait_unit: str = "second"    # second（秒）/ minute（分钟）
    pre_wait_enabled: bool = True    # false = 不用这套，沿用老的 delays 间隔

    # ==== ★ v1.5.3：搜索目标前的「推荐页预热浏览」====
    # 用户原话：对某个目标账号做点赞收藏评论时，**在搜索该目标抖音号的前一步**，
    #           先按控制台设置的时间在**抖音推荐页**浏览（每 30 秒滑动一条视频），
    #           时间到了再去搜目标账号。默认勾选；取消勾选就直接搜索。
    # 只对 source=search（作品来源=指定抖音号/主页链接）的任务生效；
    # 养号监测 / 关注流 / 个人主页来源都不受影响。
    prebrowse_enabled: bool = True
    prebrowse_min: float = 8.0
    prebrowse_max: float = 20.0
    prebrowse_unit: str = "second"   # second（秒）/ minute（分钟）

    # ==== ★ v1.5.3 / ★ v1.0：每次观看视频时的清晰度 + 静音 ====
    # quality_sd：打开作品/推荐页视频后尽力把清晰度切到「**标清 540P**」；
    #             菜单里没有 540P 就退而选「**高清 720P**」；两个都没有就保留当前清晰度。
    #             入口 = 播放器底部那一排里「**倍速左边**」那个清晰度按钮（文案可能是
    #             智能/标清/高清/超清），点开竖排浮层（超清 2K / 高清 1080P / 高清 720P /
    #             标清 540P / 智能）后按上面的顺序选。
    #             找不到菜单只记一次日志，**绝不因为切清晰度失败而中断任务**。
    # mute_by_default：打开视频后自动静音（video.muted=true; volume=0）。
    quality_sd: bool = True
    mute_by_default: bool = True

    # ==== ★ v1.5.4 / ★ v1.5.9 / ★ v1.0：「推荐功能」（控制台那个勾选框，**默认不勾选**）====
    # ★ v1.0 用户要求（原话）：「对于现在推荐的功能这样按 P 是不行的，所以还是用之前那样的
    #   两种方式，勾选推荐用第二套那样进入作品的方式，那里可以按 P 来进行推荐并且也有三点的
    #   选项有推荐，不过**先按 P**，按 P 后有推荐就不用进行其他后续的操作。」
    #
    #   · 只有一个开关：recommend_click_enabled（控制台勾选框「推荐（评论后按 P）」）；
    #   · **不勾选** → 一个键都不按、不开新标签页、不点任何菜单（与 v1.5.9 完全一致）；
    #   · **勾选** → 两件事：
    #       ① 进作品的方式 = **第二套**（v1.5.8 那套）：目标主页用**新标签页**打开
    #          （搜索/首页那个标签页保留 → 两个标签页），然后在主页里**点作品卡片**进作品页
    #          （点不到就退回作品链接直接打开，不报错也不卡）；
    #       ② 评论后那段观看时长（actions.video_dwell / gap_*）**结束时**：
    #          **先按 P**（先大写 P，没反应再点播放器空白拿焦点按小写 p），
    #          并用 JS 检测「<操作账号昵称>　推荐」小标签：
    #            检测到 → 成功，**直接结束，不做任何后续操作**；
    #            没检测到 → 才去点 **⋯**（[data-e2e="video-play-more"]）→ 打开面板 →
    #                       白名单式只点文案**等于**「推荐」的项（举报/取消关注/删除/拉黑
    #                       这些危险词**永不点**）；
    #          两路都失败 → 只记一行日志，**绝不中断**点赞/收藏/评论与后续流程；
    #   · 这条作品**没做评论**（比如只勾了点赞/收藏）→ 不做推荐那一步。
    #   ★ v1.0.2（本次，用户要求）勾选后的**每个作品**改成这个顺序：
    #       ① 进入作品页；
    #       ② **关闭自动连播**（播放器底部右下角那一行小字里的第一个，文案「连播」；
    #          真实属性 [data-e2e="video-player-auto-play"] 优先，
    #          "底部右下角小字行第一个"兜底；点后**必须校验状态翻转**；
    #          本来就是关的 → 不点，日志写"连播本来就是关闭的"）；
    #       ③ 等 recommend_press_wait 秒（默认 5.0，可「停止运行」中断）；
    #       ④ ★ v1.0.4：**按一次 P**（`selectors.RECOMMEND_KEYS = ("P",)`；P 是开关，按第二下
    #          会把推荐取消）→ 按下就**立刻结束**，只记一行
    #          「已按 P 完成推荐（后续不再做任何推荐相关操作）」；之后只跑一次"只读"检测做标注；
    #          只有"按 P 完全没反应"才走**一次**兜底（作者上方「点击推荐」→ ⋯ 菜单「推荐」）；
    #       ⑤⑥⑦ 点赞（右侧竖排第 1 个）/ 收藏（第 3 个）/ 评论（第 2 个）
    #          —— 定位见 selectors.pick_right_rail_item()；
    #          ★ v1.0.4：评论**三步** —— 点「点赞与收藏中间」那块区域（= 评论区入口）
    #          → 没打开再按 X → 还不行回退"不勾选那套"（右侧竖排评论图标 + 占位区唤醒）；
    #       ⑧ 之后照旧（观看/停留 → 回推荐页 → 下一个目标）。
    #
    #   · 只有一个开关：recommend_click_enabled（控制台勾选框「推荐（评论后按 P）」）；
    #   · **不勾选** → 不关连播、不改定位、顺序也不变（与 v1.0.1 完全一致）；
    #   · 勾选 → 进作品的方式 = **第二套**：目标主页用**新标签页**打开
    #     （搜索/首页那个标签页保留 → 两个标签页），然后在主页里**点作品卡片**进作品页
    #     （点不到就退回作品链接直接打开，不报错也不卡）；
    #   · 「点赞/收藏/评论前各观看 X 秒」（pre_*）与"评论后停留"（video_dwell）照常生效。
    recommend_click_enabled: bool = False   # 默认不勾选（= 行为与旧版完全一致）
    # —— 下面两个字段 ★ v1.5.9 起**已废弃**（保留是为了老 config.yaml 不报错）：
    #    v1.5.4~v1.5.8 用它们控制"新标签页 / 打开面板后等多久"；
    #    ★ v1.0 起"新标签页进入主页"这条**固定按第二套执行**（不再看 recommend_new_tab），
    #    所以它们仍然不影响任何流程。
    recommend_new_tab: bool = True          # 【已废弃】进目标主页一律用新标签页（勾选推荐功能时）
    recommend_click_wait: float = 1.5       # 【已废弃】等待时长用内部默认值
    # ★ v1.0.2（本次）新增：**按 P 推荐之前先等多少秒**（用户确认 = 5 秒；可中断）
    recommend_press_wait: float = 5.0
    # ---- ★ v1.0.3（本次）：用户给了**明确的快捷键与硬性时限** ----
    #   用户原话：
    #     ·「自动连播的快捷键关闭是 **K**，开启评论区的快捷键是 **X**」
    #     ·「进入作品后**立马三秒内使用快捷键 K 关闭连播**，之后**五秒内使用快捷键 P 点推荐**，
    #        如果没有反应，**可以点图片中的作者上方的推荐**（截图里作者昵称上方有
    #        「👍 点击推荐 >」这个按钮）」
    #     ·「之后如果有评论**点击快捷键 X 打开评论区**，如果失败就**手动点开评论区**」
    #     ·「**一定要在 7 秒内关闭连播**，**如果视频滑动了，那就滑回来关**」
    #   · autoplay_k_within   = 进作品后**多少秒内要按下 K**（默认 3.0，夹 0.2~10）
    #   · autoplay_off_deadline = **关连播的总预算**（默认 7.0，夹 1~30）：到点还没关掉
    #     就只记一行「⚠ 7 秒内没能关闭连播（继续，不影响后续）」并继续流程；
    #   · 「关掉连播后 5 秒内按 P」是**写死的硬线**（selectors.RECOMMEND_P_DEADLINE=5.0，
    #     不可配），实际等待 = min(recommend_press_wait, 5 秒硬线剩余)。
    autoplay_k_within: float = 3.0
    autoplay_off_deadline: float = 7.0
    # ---- ★ v1.0.4（本次）：用户给了**明确的纠错与简化要求**，推荐流程改成"极简" ----
    #   用户原话：「对于推荐的流程**已经可以确定使用快捷键 P 可以的**，之后的对于推荐的
    #   **都可以不用执行了**，现在**多余的执行会把推荐给取消了**，而且还会**对视频进行暂停，
    #   请不要进行暂停**，你现在的**停止连播成功了**。」
    #   → 勾选后的**每个作品**只剩这几步（写死在 runner / video 里，**没有新配置项**）：
    #       ① 进入作品页；
    #       ② **用快捷键 K 关连播**（3 秒内按 K、7 秒硬线；K 没关掉才兜底点内层开关）—— 保持不变；
    #       ③ 等 min(recommend_press_wait, 5 秒硬线剩余) 秒（可中断）；
    #       ④ **按一次 P**（selectors.RECOMMEND_KEYS = ("P",)；**P 是开关，按第二下会把推荐取消**）
    #          → 按下就**立刻结束**，只记一行
    #          「已按 P 完成推荐（后续不再做任何推荐相关操作）」；
    #          **不再**点作者上方「点击推荐」、**不再**开 ⋯ 菜单、**不再**点视频画面/按空格；
    #          之后只跑**一次"只读"检测**（不点击不按键）看有没有「<昵称>　推荐」小标签，
    #          结果只写进账本做标注（verified / source），**不参与计数**；
    #       ⑤ **只有按 P 完全没反应**（键盘调用失败）才允许**一次**兜底：
    #          作者上方「点击推荐」→ ⋯ 菜单「推荐」；
    #       ⑥ 点赞 / 收藏 / 评论：评论**三步** —— 点「点赞与收藏中间」那块区域（= 评论区入口）
    #          → 没打开再按 X → 还不行回退到"不勾选那套"（右侧竖排评论图标 + 占位区唤醒）
    #          → 全失败只记日志跳过（**不影响点赞/收藏**）；
    #       ⑦ ★ **绝不暂停视频**：全程不按空格，也**绝不点视频画面**
    #          （`_focus_for_hotkey()` 改成"先用纯 JS 拿焦点"，实在要点也只点页面空白/非播放器区域）。
    #   · **勾选推荐时的突发状况一律回退"不勾选那套"**（搜索没搜到 / 验证码 / 页面异常 → 记一行
    #     `勾选推荐时遇到异常 → 回退到普通流程处理：…`，任务继续）；
    #   · **数据面板加了「推荐」统计**（推荐成功记一笔账本 action="recommend"）；
    #   · **不勾选** → 不关连播、不改定位、顺序也不变（与 v1.0.1 完全一致）。
    #   ⚠ 这里**没有新增配置项**：v1.0.4 的改动全是"删掉多余动作"，行为写死在代码里。

    # ==== ★ v1.0.6（本次）：「只盯今天的新作品（循环监测）」====
    # 用户原话要点（已逐条确认）：
    #   「勾选后：操控操作号进入目标账号主页 → 先检测今天是否有新作品 → 有就对这些
    #     【今天发布的新作品】做推荐方式的推荐+点赞+收藏+评论 → 全部处理完 → 回大厅进推荐页面
    #     按设置时间浏览 → 时间到再次以推荐方式进目标主页检测：没有新作品就继续在推荐页浏览
    #     （循环等待）；有就对新作品继续做推荐+点赞+收藏+评论 → 这样一直循环，
    #     直到控制台设置的时间到 或 不设时间就直到手动停止。」
    #   · **不看"每个目标处理多少作品"那个设置**（actions.max_videos），只看"今天有没有发新作品"；
    #   · 评论只对**今天新发布的**作品做；
    #   · 去重：今天处理过的 id 记在 data/new_works_state.json，下一轮不重复做；
    #   · "今天"判定 = **时间文案 + 新 id 双重判定**（两边不一致就不做，宁可不做也不猜）；
    #   · 多个目标**轮流盯**（round-robin）；
    #   · 检测间隔 = **推荐页浏览时间**（就用现有那套 actions.gap_* / recommend_scroll_seconds，
    #     **不新增第二个间隔**）；
    #   · 停止：控制台填运行分钟数；**0 / 留空 = 不限时，直到手动停止**（秒停）。
    new_works_mode_enabled: bool = False   # 默认不勾选（= 行为与 v1.0.5 完全一致）
    new_works_minutes: float = 0.0         # 运行分钟数；0 = 不限时（直到手动停止）

    # ==== ★ v1.0.9（本次）：「只盯新作品」判定依据 = 作品页左下角作者行的时间 + 小时阈值 ====
    # 用户原话要点：
    #   「进入作者主页时，**点进最新作品**，然后**检测左下角目标账号昵称右边的时间**
    #     （截图：`@哄不好的咪咪 · 14小时前`）来判断要不要对该作品进行推荐/点赞/收藏/评论。
    #     这个判断的时间**可以在控制台设置，单位是小时，默认 2 小时**。」
    #   · 判据：`年龄小时数 <= new_works_max_age_hours` **且** 该 id 没被处理过
    #     → 对它做 推荐+点赞+收藏+评论；否则**跳过这一条**（继续看下一条，最多 scan_count 条）；
    #   · `new_works_max_age_hours = 0 / 负 / 写坏` → **回退旧的"是否今天"日历判定**（日志说明）；
    #   · `new_works_scan_count` = 一轮最多"点开看"几条（默认 3）——主页是"新的在上"，
    #     这条限制只为容忍**置顶**旧作品（太旧就跳过、不退出）。
    new_works_max_age_hours: float = 2.0   # 单位：小时（允许小数，如 0.5）；默认 2
    new_works_scan_count: int = 3          # 一轮最多点开看几条（默认 3）
    # ==== ★ v1.0.14：合并「养号监测」后的"推荐页浏览"两条设置 ====
    # 用户口径：「回推荐页浏览 = 上下滑动（每 30 秒滑一个）」；
    #   · 时长：作品之间 + 一轮结束都用它（默认 2~5 分钟 —— 原来的 gap_* 是 8~20 **秒**，
    #     用户要的是"按设置时间浏览"，所以这里给一个真正的分钟级默认值）；
    #   · 每多少秒滑一个：默认 30（复用 recommend_scroll_seconds，两处保持同一个数）。
    # 老配置**不用改**：写了 new_works_* 就用它，没写就回退 gap_*（老行为不丢）。
    new_works_browse_unit: str = "minute"      # minute=分钟（默认）/ second=秒
    new_works_browse_min: float = 2.0          # 推荐页浏览时长下限（分钟）
    new_works_browse_max: float = 5.0          # 推荐页浏览时长上限（分钟）
    new_works_browse_scroll_seconds: float = 30.0   # 推荐页每多少秒滑一个（默认 30）

    # ==== ★ v1.0.19（本次）①：点赞/收藏「点 1 次 → 等 5 秒验证 → 失败才按快捷键」====
    # 用户口径（逐字确认过）：
    #   「点一次 → 等 5 秒验证 → 失败才用快捷键；快捷键：点赞 = Z，收藏 = C」。
    # 规则（写死，单测锁死）：
    #   · 先用**原来的方式点 1 次**（鼠标点元素中心坐标，绝不点第二次）；
    #   · 然后花 `toggle_confirm_seconds`（默认 5.0 秒）**多次采样**（每 0.3 秒读一次）
    #     确认状态：点赞完成 = 心变**粉红** / 收藏完成 = 星变**黄**（读按钮内部 svg/path 的 fill）；
    #   · 成功 → 进入下一步；**没成功 → 该作品改用快捷键**：先确认"当前不是已完成状态"
    #     （防止快捷键把已生效的取消）→ 按 `like_hotkey` / `collect_hotkey`（默认 z / c）**各只按 1 次**
    #     → 再验证一次；仍失败 → 记失败并继续（**不点第三次、不连环按**）。
    # 两个键都可以在 config.yaml 里改（写大写也行，内部统一小写）。
    like_hotkey: str = "z"
    collect_hotkey: str = "c"
    toggle_confirm_seconds: float = 5.0

    # ==== ★ v1.0.22（本次）A：推荐方式下**快捷键优先** ====
    # 用户原话：「推荐方式的点赞收藏**第一次就直接用快捷键**（点赞 Z / 收藏 C），
    #            之后再判断是否成功」。
    #   · **只在勾选「推荐功能」时生效**（`actions.recommend_click_enabled: true`）；
    #   · 不勾推荐 → 保持 v1.0.20 的"点击优先、快捷键兜底"逻辑**一个字都不改**；
    #   · 每个作品的流程（推荐方式）：
    #       0) 前置：当前作品 id == 目标作品 / 视频在播放 / 焦点在页面（纯 JS，不点画面）
    #       1) 按快捷键（点赞 z / 收藏 c）**只按 1 次** → 5 秒内多路验证（e2e / 粉红 / 黄 / 计数 +1）
    #       2) 没成功 → **点击 1 次**（重新解析 + 中心坐标）→ 5 秒验证
    #       3) 仍没成功 → **再点击 1 次** → 5 秒验证
    #       4) 仍失败 → 记失败（`…失败（快捷键+点击2次均未生效）`），**绝不点第 3 次、绝不连环按**
    like_hotkey_first: bool = True
    # ==== ★ v1.0.22（本次）B：动作间隔保护（3~5 秒，夹在 3~5）====
    # 用户口径：「点赞 与 收藏 之间至少间隔 toggle_gap_seconds；两个作品之间，进入下一个作品后、
    #            开始动作前也至少间隔（在"关连播/等5秒"之后额外等待）」。
    # 目的：避免抖音把短时间内的连续点赞/收藏**静默丢弃**（v1.0.15 真机见过 11→12 变红后 1 秒回退）。
    #   · 同作品内：点赞做完 → 收藏开始前至少等这么久（不够就补足）；
    #   · 换作品：进新作品、关连播/等 5 秒之后**额外**等这么久再动手；
    #   · 日志：`动作间隔保护：等待 4.0 秒（避免抖音限流）`。
    toggle_gap_seconds: float = 4.0

    # ==== ★ v1.0.19（本次）③④⑤：新作品监测「一次检测 N 个作品」====
    # 用户口径：「一轮从作者主页的**第 1 张（最新）**作品开始，点开读左下角时间判定，
    #            一共检测 N 个；不够新/已做过 → 回作者主页点下一张卡片继续判断；
    #            检测满 N 个或列表到头 → 回推荐页浏览 → 下一轮再从最新开始」。
    #   · 控制台「一次检测 [N] 个」就是改这一行（默认 1，可设 2、3…；夹在 1~10）；
    #   · 判定口径（已按用户"字面意思"实现）：**已做过的也占这 N 个的配额**（只是不做动作）。
    new_works_check_count: int = 1
    #: YAML 里**真的写过** actions.new_works_check_count 吗？
    #:   （没写过 → 回退老那套「每个目标 N 条作品 / new_works_scan_count」，老配置行为不丢）
    new_works_check_count_explicit: bool = field(default=False, compare=False)

    def gap_range(self) -> tuple[str, float, float]:
        """算出真正生效的 (单位, 下限, 上限)。

        - gap_unit=minute：直接用 gap_min / gap_max（分钟），这两个值为 0 时兜底 1~2 分钟；
        - gap_unit=second：gap_min/gap_max 是"秒"；若它们还是默认的 8/20（等于没设过），
          就沿用老字段 lobby_idle_min / lobby_idle_max，保证老配置的用户行为完全不变。
        """
        unit = str(self.gap_unit or "second").strip().lower()
        if unit not in ("second", "minute"):
            unit = "second"
        lo = float(self.gap_min or 0)
        hi = float(self.gap_max or 0)
        if unit == "minute":
            # 手写 config.yaml 时容易只改 gap_unit 忘了改 gap_min/max，
            # 那会变成 8~20 分钟（太久）→ 这种情况下兜底成 1~2 分钟。
            if (lo, hi) == (8.0, 20.0):
                lo, hi = 1.0, 2.0
            if lo <= 0:
                lo = 1.0
            if hi <= 0:
                hi = max(2.0, lo)
        else:
            legacy_lo = float(self.lobby_idle_min or 0)
            legacy_hi = float(self.lobby_idle_max or 0)
            if (lo, hi) in ((0.0, 0.0), (8.0, 20.0)) and legacy_hi > 0:
                lo, hi = legacy_lo, legacy_hi
            if lo <= 0:
                lo = 1.0
            if hi <= 0:
                hi = lo
        if hi < lo:
            lo, hi = hi, lo
        return unit, lo, hi

    def gap_seconds(self) -> tuple[float, float]:
        """把生效间隔换算成秒（runner 直接用这个）。"""
        unit, lo, hi = self.gap_range()
        return (lo * 60.0, hi * 60.0) if unit == "minute" else (lo, hi)

    def recommend_scroll_every(self) -> float:
        """回大厅「推荐」页浏览时，每多少秒向下滑动一次（★ v1.5.1）。

        默认 30 秒；配置写坏了（<=0 / 非数字）也回落到 30，最小 5 秒防止刷屏。
        """
        try:
            v = float(self.recommend_scroll_seconds)
        except (TypeError, ValueError):
            return 30.0
        return v if v >= 5.0 else 30.0

    def recommend_browse_range(self) -> tuple[str, float, float]:
        """★ v1.0.14：合并后"回推荐页浏览"的时长（单位, 下限, 上限）。

        用户口径（逐字）：
          「回推荐页浏览 = 上下滑动（每 30 秒滑一个）；时间窗口默认 2 小时（可配）；
            推荐页浏览时长（= 检测间隔）」。

        取值规则（**老配置一个都不用改**）：
          · 写了 `new_works_browse_*`（非 0）→ 用它（默认 `minute` 2~5 分钟）；
          · 没写 / 写 0 → 回退现有那套 `actions.gap_*`（老行为不丢，日志里说明）。
        """
        unit = str(getattr(self, "new_works_browse_unit", "minute") or "minute").strip().lower()
        if unit not in ("second", "minute"):
            unit = "minute"
        try:
            lo = float(getattr(self, "new_works_browse_min", 0) or 0)
            hi = float(getattr(self, "new_works_browse_max", 0) or 0)
        except (TypeError, ValueError):
            lo = hi = 0.0
        if lo <= 0 and hi <= 0:
            return self.gap_range()
        if lo <= 0:
            lo = hi
        if hi <= 0:
            hi = lo
        if hi < lo:
            lo, hi = hi, lo
        return unit, max(0.05, lo), max(0.05, hi)

    def recommend_browse_seconds(self) -> tuple[float, float]:
        """★ v1.0.14："回推荐页浏览"时长的秒数区间（下限, 上限）。

        真机验证用的临时开关：环境变量 `DSH_NEW_WORKS_BROWSE_SECONDS=<秒>` 会把这一段
        压成固定的这么多秒（**只在设了这个环境变量时生效**，正常跑完全不受影响）。
        """
        raw = os.environ.get("DSH_NEW_WORKS_BROWSE_SECONDS", "").strip()
        if raw:
            try:
                v = float(raw)
                if v > 0:
                    return float(v), float(v)
            except (TypeError, ValueError):
                pass
        unit, lo, hi = self.recommend_browse_range()
        return (lo * 60.0, hi * 60.0) if unit == "minute" else (lo, hi)

    def new_works_scroll_every(self) -> float:
        """★ v1.0.14：合并后"推荐页每多少秒滑一个"（默认 30 秒，最小 5 秒）。

        优先 `actions.new_works_browse_scroll_seconds`；没写就用 `recommend_scroll_seconds`
        （两处必须是**同一个数**，否则日志和真机行为会对不上）。
        """
        raw = getattr(self, "new_works_browse_scroll_seconds", 0) or 0
        try:
            v = float(raw)
        except (TypeError, ValueError):
            v = 0.0
        if v < 5.0:
            return self.recommend_scroll_every()
        return v

    def browse_scroll_every(self) -> float:
        """★ v1.0.5：「只浏览」时每多少秒推进到下一个作品（默认 30 秒，最小 1 秒）。

        配置写坏了（非数字）→ 回落 30；<=0 → 也回落 30（否则会退化成"疯狂翻页"）。
        """
        try:
            v = float(self.browse_scroll_seconds)
        except (TypeError, ValueError):
            return 30.0
        if v != v or v <= 0:          # NaN / <=0
            return 30.0
        return max(1.0, v)            # 最小 1 秒

    # ---------- ★ v1.0.6：「只盯今天的新作品」模式 ----------
    def new_works_on(self) -> bool:
        """「只盯今天的新作品（循环监测）」勾上了没有（默认 False = 和 v1.0.5 完全一样）。"""
        v = getattr(self, "new_works_mode_enabled", False)
        if isinstance(v, bool):
            return v
        return str(v).strip().lower() in ("1", "true", "yes", "on", "是", "开")

    def new_works_minutes_value(self) -> float:
        """运行分钟数：**0 / 留空 / 写坏 = 不限时**（直到手动停止）。

        写坏了（null / 文字 / 负数）→ 一律当 0（不限时），绝不抛异常；
        上限夹到 7 天（10080 分钟），防止手抖写成 999999。
        """
        try:
            v = float(getattr(self, "new_works_minutes", 0) or 0)
        except (TypeError, ValueError):
            return 0.0
        if v != v or v < 0:          # NaN / 负数
            return 0.0
        return min(v, 10080.0)

    # ---------- ★ v1.0.9：「只盯新作品」的小时阈值 / 扫描条数 ----------
    def new_works_max_age_hours_value(self) -> float:
        """★ v1.0.9：小时阈值（默认 2.0，控制台可填、允许小数如 0.5）。

        **0 / 负 / 写坏 → 0**，调用方（new_works）看到 0 就**回退旧的"是否今天"日历判定**
        并在日志里说明。上限夹到 8760 小时（1 年），防止手抖写成天文数字。
        """
        try:
            v = float(getattr(self, "new_works_max_age_hours", 2.0) or 0)
        except (TypeError, ValueError):
            return 0.0
        if v != v or v <= 0:          # NaN / <=0
            return 0.0
        return min(v, 8760.0)

    def new_works_scan_count_value(self) -> int:
        """★ v1.0.9：一轮最多"点开看"几条作品（默认 3；写坏 / <=0 → 3）。"""
        try:
            v = int(float(getattr(self, "new_works_scan_count", 3) or 3))
        except (TypeError, ValueError):
            return 3
        return max(1, min(v, 50))

    # ---------- ★ v1.0.19：点赞/收藏「点一次 → 等 5 秒 → 失败才快捷键」 ----------
    def toggle_confirm_seconds_value(self) -> float:
        """点完之后的**确认时长**（actions.toggle_confirm_seconds，默认 5.0 秒）。

        写坏 / <=0 → 回退 5.0；上限夹到 30 秒（防止手抖写成天文数字把任务拖死）。
        """
        try:
            v = float(getattr(self, "toggle_confirm_seconds", 5.0) or 0)
        except (TypeError, ValueError):
            return 5.0
        if v != v or v <= 0:          # NaN / <=0
            return 5.0
        return min(v, 30.0)

    def like_hotkey_value(self) -> str:
        """点赞失败后用的快捷键（actions.like_hotkey，默认 "z"；写坏 → "z"）。"""
        return _one_key(getattr(self, "like_hotkey", "z"), "z")

    def collect_hotkey_value(self) -> str:
        """收藏失败后用的快捷键（actions.collect_hotkey，默认 "c"；写坏 → "c"）。"""
        return _one_key(getattr(self, "collect_hotkey", "c"), "c")

    # ---------- ★ v1.0.22：推荐方式「快捷键优先」+ 动作间隔保护 ----------
    def like_hotkey_first_value(self) -> bool:
        """推荐方式下**先按快捷键**再判断成不成功（`actions.like_hotkey_first`，默认 True）。

        只认：True/False、"1/0"、"true/false"、"yes/no"、"on/off"、"是/否"、"开/关"；
        写坏（乱七八糟的字符串）→ **按默认 True 处理**（用户口径：推荐方式第一次就用快捷键）。
        """
        raw = getattr(self, "like_hotkey_first", True)
        if isinstance(raw, bool):
            return raw
        txt = str(raw).strip().lower()
        if txt in ("1", "true", "yes", "on", "是", "开", "y", "t"):
            return True
        if txt in ("0", "false", "no", "off", "否", "关", "n", "f"):
            return False
        return True

    def toggle_gap_seconds_value(self) -> float:
        """点赞↔收藏 / 作品之间的**动作间隔保护**（秒，**夹在 3~5**）。

        用户口径：「至少间隔 toggle_gap_seconds（3~5 秒）」。
        写坏 / <=0 → 回退默认 4.0；小于 3 → 3.0；大于 5 → 5.0
        （上限 5 秒是用户给的，写多大都按 5 秒算，避免把一次任务拖得特别久）。
        """
        try:
            v = float(getattr(self, "toggle_gap_seconds", 4.0) or 0)
        except (TypeError, ValueError):
            return 4.0
        if v != v or v <= 0:          # NaN / <=0
            return 4.0
        return min(max(v, 3.0), 5.0)

    # ---------- ★ v1.0.19：新作品监测「一次检测 N 个作品」 ----------
    def new_works_check_count_value(self) -> int:
        """★ v1.0.19：一次检测几个作品（默认 1，夹在 1~10）。

        用户口径：「一次检测 [N] 个」（默认 1，可设 2、3…，建议上限 10）。
        写坏 / <=0 → 1；>10 → 10（防止手抖写个大数把一轮拖得特别久）。
        """
        try:
            v = int(float(getattr(self, "new_works_check_count", 1) or 1))
        except (TypeError, ValueError):
            return 1
        return max(1, min(v, 10))

    # ---------- ★ v1.5.4 / ★ v1.5.9：「推荐功能」 ----------
    def recommend_click_on(self) -> bool:
        """「推荐功能」勾上了没有（默认 False = 行为与旧版完全一致）。

        ★ v1.5.9：这是推荐功能**唯一**的开关。
        """
        v = getattr(self, "recommend_click_enabled", False)
        if isinstance(v, bool):
            return v
        return str(v).strip().lower() in ("1", "true", "yes", "on", "是", "开")

    def recommend_tab(self) -> bool:
        """【★ v1.5.9 已废弃】进目标主页时是否新开标签页。

        推荐功能不再新开标签页了；这个方法保留只为"读老配置不报错"，
        **返回值不影响任何流程**（runner 已经不再调用它）。
        """
        v = getattr(self, "recommend_new_tab", True)
        if isinstance(v, bool):
            return v
        return str(v).strip().lower() in ("1", "true", "yes", "on", "是", "开")

    def recommend_wait_seconds(self) -> float:
        """【★ v1.5.9 已废弃】打开「更多」面板后等多久再找「推荐」（秒，夹在 0~15 之间）。

        推荐功能改成"按快捷键 P"之后就不再点面板了；这个方法保留只为"读老配置不报错"，
        **返回值不影响任何流程**。写坏了也只是回落 1.5，不抛异常。
        """
        try:
            v = float(getattr(self, "recommend_click_wait", 1.5) or 1.5)
        except (TypeError, ValueError):
            v = 1.5
        return min(max(v, 0.0), 15.0)

    def recommend_press_wait_seconds(self) -> float:
        """★ v1.0.2：**按 P 推荐之前先等多少秒**（actions.recommend_press_wait，默认 5.0）。

        用户要求："关闭自动连播之后等 5 秒再按 P"。规则：
          · 单位是**秒**，夹在 0~120 之间（写 0 = 不等，直接按 P；写太大也最多等 2 分钟）；
          · 写坏了（null / 文字 / 负数）→ 回落 **5.0**，绝不抛异常；
          · 这段等待走 interrupt.sleep_interruptible，点「停止运行」秒级中断。
        """
        try:
            v = float(getattr(self, "recommend_press_wait", 5.0))
        except (TypeError, ValueError):
            v = 5.0
        if v != v or v < 0:            # NaN / 负数 → 回落默认
            v = 5.0
        return min(max(v, 0.0), 120.0)

    def autoplay_k_within_seconds(self) -> float:
        """★ v1.0.3：进作品后**多少秒内要按下快捷键 K**（actions.autoplay_k_within，默认 3.0）。

        用户硬要求：「进入作品后**立马三秒内使用快捷键 K 关闭连播**」。
        夹在 0.2~10 秒之间；写坏了（null / 文字 / NaN）→ 回落 3.0，绝不抛异常。
        """
        try:
            v = float(getattr(self, "autoplay_k_within", 3.0))
        except (TypeError, ValueError):
            v = 3.0
        if v != v:
            v = 3.0
        return min(max(v, 0.2), 10.0)

    def autoplay_off_deadline_seconds(self) -> float:
        """★ v1.0.3：**关连播的总预算**（actions.autoplay_off_deadline，默认 7.0 秒）。

        用户硬要求：「**一定要在 7 秒内关闭连播**」。
        夹在 1~30 秒之间；写坏了（null / 文字 / NaN / 负数）→ 回落 7.0，绝不抛异常。
        """
        try:
            v = float(getattr(self, "autoplay_off_deadline", 7.0))
        except (TypeError, ValueError):
            v = 7.0
        if v != v or v <= 0:
            v = 7.0
        return min(max(v, 1.0), 30.0)

    # ---------- ★ v1.5.2：分动作「前置观看时长」 ----------
    def pre_wait_unit_name(self) -> str:
        """归一化单位：second / minute（写坏了 / 非法值一律回退 second）。"""
        t = str(self.pre_wait_unit or "").strip().lower()
        if t in ("minute", "minutes", "min", "m", "分钟", "分"):
            return "minute"
        return "second"

    def pre_wait_range(self, kind: str) -> tuple[float, float]:
        """某个动作的前置观看时长，**原始单位**（分钟模式下就是分钟数）。

        夹取规则（单测 ⑤ 覆盖）：
            · 少于等于 0 → 夹回默认（min→8、max→20）；
            · 写反了（min > max）→ 自动调换；
            · 非数字 → 用默认；
            · 封顶：分钟模式 ≤600、秒模式 ≤7200（防止手滑写 99999）。
        """
        lo_f, hi_f = _PRE_WAIT_FIELDS.get(str(kind or "").lower(), ("pre_comment_min", "pre_comment_max"))
        try:
            lo = float(getattr(self, lo_f, 8.0))
        except (TypeError, ValueError):
            lo = 8.0
        try:
            hi = float(getattr(self, hi_f, 20.0))
        except (TypeError, ValueError):
            hi = 20.0
        if lo <= 0:
            lo = 8.0
        if hi <= 0:
            hi = 20.0
        if hi < lo:
            lo, hi = hi, lo
        cap = 600.0 if self.pre_wait_unit_name() == "minute" else 7200.0
        lo, hi = min(lo, cap), min(hi, cap)
        if hi < lo:
            hi = lo
        return lo, hi

    def pre_wait_seconds(self, kind: str) -> tuple[float, float]:
        """把前置观看时长换算成**秒**（runner / monitor 直接用这个）。"""
        lo, hi = self.pre_wait_range(kind)
        if self.pre_wait_unit_name() == "minute":
            return lo * 60.0, hi * 60.0
        return lo, hi

    def pre_wait_plan(self, kind: str, enabled: bool | None = None) -> dict:
        """一个动作的完整"观看计划"（取值 + 文案都用它，方便单测直接断言）。

        返回 dict：
            kind / label    动作与中文名
            unit            生效单位 second|minute
            min / max       原始单位下的区间
            min_seconds / max_seconds   换算成秒的区间
            enabled         这个动作这次要不要等（未启用的动作**不产生等待**）
        """
        unit = self.pre_wait_unit_name()
        lo, hi = self.pre_wait_range(kind)
        lo_s, hi_s = (lo * 60.0, hi * 60.0) if unit == "minute" else (lo, hi)
        if enabled is None:
            enabled = bool(getattr(self, str(kind or "").lower(), False))
        return {
            "kind": str(kind or "").lower(),
            "label": PRE_WAIT_LABELS.get(str(kind or "").lower(), "动作"),
            "unit": unit,
            "min": lo,
            "max": hi,
            "min_seconds": lo_s,
            "max_seconds": hi_s,
            "enabled": bool(enabled) and bool(getattr(self, "pre_wait_enabled", True)),
        }

    # ---------- ★ v1.5.3：搜索前的「推荐页预热浏览」 ----------
    def prebrowse_unit_name(self) -> str:
        """归一化单位：second / minute（写坏了 / 非法值一律回退 second）。"""
        t = str(self.prebrowse_unit or "").strip().lower()
        if t in ("minute", "minutes", "min", "m", "分钟", "分"):
            return "minute"
        return "second"

    def prebrowse_range(self) -> tuple[float, float]:
        """预热浏览时长的**原始单位**区间（夹取规则和前置观看时长一致）。

        · <=0 → 夹回默认（8 / 20）；
        · 写反了（min > max）→ 自动调换；
        · 非数字 → 用默认；
        · 封顶：分钟模式 ≤600、秒模式 ≤7200（防手滑写 99999）。
        """
        try:
            lo = float(self.prebrowse_min)
        except (TypeError, ValueError):
            lo = 8.0
        try:
            hi = float(self.prebrowse_max)
        except (TypeError, ValueError):
            hi = 20.0
        if lo <= 0:
            lo = 8.0
        if hi <= 0:
            hi = 20.0
        if hi < lo:
            lo, hi = hi, lo
        cap = 600.0 if self.prebrowse_unit_name() == "minute" else 7200.0
        lo, hi = min(lo, cap), min(hi, cap)
        if hi < lo:
            hi = lo
        return lo, hi

    def prebrowse_seconds(self) -> tuple[float, float]:
        """预热浏览时长换算成**秒**（runner 直接用这个）。"""
        lo, hi = self.prebrowse_range()
        if self.prebrowse_unit_name() == "minute":
            return lo * 60.0, hi * 60.0
        return lo, hi

    def prebrowse_plan(self) -> dict:
        """预热浏览的完整计划（取值 + 文案都用它，方便单测直接断言）。"""
        unit = self.prebrowse_unit_name()
        lo, hi = self.prebrowse_range()
        lo_s, hi_s = (lo * 60.0, hi * 60.0) if unit == "minute" else (lo, hi)
        return {
            "enabled": bool(getattr(self, "prebrowse_enabled", True)),
            "unit": unit,
            "min": lo,
            "max": hi,
            "min_seconds": lo_s,
            "max_seconds": hi_s,
            "scroll_every": self.recommend_scroll_every(),
            "actions": list(getattr(self, "_prebrowse_actions", ()) or ()),
        }


@dataclass
class CommentsConfig:
    file: str = "data/comments.txt"
    format: str = "auto"
    avoid_repeat: bool = True
    recent_memory: int = 50
    min_length: int = 2
    max_length: int = 60
    # ★ 智能体按"当前这条作品"的内容生成评论（不填素材库也能评论）
    ai_generate: bool = False
    # ★ 评论来源三选一（控制台的单选按钮就是改这里）：
    #     ai          = 智能体按视频内容现写一条（≤ ai_max_chars 字）
    #     library     = 从评论素材库随机挑一条
    #     ai_category = 智能体先判断作品属于哪个分类，再从素材库该分类里随机挑一条
    #   老配置里没有 source 这一行时：ai_generate=true 按 "ai" 处理，否则按 "library"。
    source: str = "ai_category"
    ai_style: str = "口语化、像真人随手留的一句话，不超过 20 字，不要表情符号堆砌"
    ai_max_chars: int = 15          # 智能体生成的评论不超过几个字
    ai_fallback_library: bool = True   # 生成失败时回退到素材库

    def effective_source(self) -> str:
        """把评论来源归一化成 ai / library / ai_category（兼容老的 ai_generate）。"""
        src = str(self.source or "").strip().lower()
        if src not in ("ai", "library", "ai_category"):
            src = "ai" if self.ai_generate else "library"
        return src


@dataclass
class DelaysConfig:
    action_min: float = 0.8
    action_max: float = 2.6
    long_pause_chance: float = 0.15
    long_pause_min: float = 3.0
    long_pause_max: float = 7.0
    typing_min: float = 0.04
    typing_max: float = 0.16
    watch_min: float = 5.0
    watch_max: float = 15.0
    between_actions_min: float = 8.0
    between_actions_max: float = 25.0
    reverify_after: float = 25.0


@dataclass
class StateConfig:
    file: str = "data/processed.json"


@dataclass
class MonitorSettings:
    """★ v1.4.8「🌱 养号监测」的默认参数（控制台面板 / 智能体都读这里）。

    browse_limit = 每轮最多浏览目标主页上的几条作品（从最新/最上面开始数）：
        5   = 默认，只看最新 5 条（30 分钟一轮查新作品的响应才快得起来）
        0   = 不限（把主页扫到的全部看完，v1.4.7 的旧行为）
        空  = 同 0（不限）
    """

    browse_limit: int = 5


@dataclass
class LoggingConfig:
    level: str = "INFO"
    dir: str = "logs"
    save_debug_artifacts: bool = True


@dataclass
class DeepSeekConfig:
    api_key: str = ""  # 也可以设环境变量 DEEPSEEK_API_KEY，或在网页上填（存 data/deepseek.json）
    base_url: str = "https://api.deepseek.com"
    model: str = "deepseek-chat"
    max_steps: int = 16  # 智能体最多来回几步（防止死循环）
    temperature: float = 0.3


def _replace_in_section(text: str, section: str, field: str, value_str: str) -> tuple[str, bool]:
    """在 yaml 文本里，把 section 段下的 field 那一行换成新值（保留注释和缩进）。"""
    import re

    lines = text.splitlines(keepends=True)
    in_section = False
    section_indent = -1
    for i, raw in enumerate(lines):
        stripped = raw.rstrip("\n")
        if not stripped.strip() or stripped.lstrip().startswith("#"):
            continue
        indent = len(stripped) - len(stripped.lstrip())
        name = stripped.strip().split(":", 1)[0].strip()
        if not in_section:
            if name == section and indent == 0 and ":" in stripped:
                in_section = True
                section_indent = indent
            continue
        # 出了这一段
        if indent <= section_indent:
            return text, False
        if name != field:
            continue
        m = re.match(r"^(\s*" + re.escape(field) + r"\s*:\s*)([^#\n]*)(#.*)?$", stripped)
        if not m:
            return text, False
        comment = m.group(3) or ""
        new_line = f"{m.group(1)}{value_str}" + (f"  {comment}" if comment else "")
        lines[i] = new_line + "\n"
        return "".join(lines), True
    return text, False


@dataclass
class UIConfig:
    """★ v1.0.36：界面外观。new_layout=False 回到旧版布局（出问题可一键切回）。"""

    new_layout: bool = True
    #: ★ v1.0.36：控制台极简模式（高级选项折叠、长说明隐藏）
    minimal_console: bool = True


@dataclass
class Config:
    browser: BrowserConfig = field(default_factory=BrowserConfig)
    login: LoginConfig = field(default_factory=LoginConfig)
    target: TargetConfig = field(default_factory=TargetConfig)
    actions: ActionsConfig = field(default_factory=ActionsConfig)
    update: UpdateConfig = field(default_factory=UpdateConfig)
    comments: CommentsConfig = field(default_factory=CommentsConfig)
    delays: DelaysConfig = field(default_factory=DelaysConfig)
    state: StateConfig = field(default_factory=StateConfig)
    logging: LoggingConfig = field(default_factory=LoggingConfig)
    deepseek: DeepSeekConfig = field(default_factory=DeepSeekConfig)
    monitor: MonitorSettings = field(default_factory=MonitorSettings)
    ui: UIConfig = field(default_factory=UIConfig)

    # 记录配置文件来自哪里，方便报错时提示
    source_path: Path | None = field(default=None, compare=False)

    # ---------- 加载 ----------
    @classmethod
    def load(cls, path: str | Path | None = None) -> "Config":
        ensure_runtime_files()
        cfg_path = Path(path).expanduser() if path else DEFAULT_CONFIG_PATH
        if not cfg_path.is_absolute():
            cfg_path = (Path.cwd() / cfg_path).resolve()

        data: dict[str, Any] = {}
        if cfg_path.exists():
            with cfg_path.open("r", encoding="utf-8") as fp:
                data = yaml.safe_load(fp) or {}
            if not isinstance(data, dict):
                raise ValueError(f"配置文件格式不对（顶层应该是字典）: {cfg_path}")
        else:
            print(f"[配置] 没找到 {cfg_path}，使用内置默认配置")

        cfg = cls(
            browser=_build(BrowserConfig, data.get("browser")),
            login=_build(LoginConfig, data.get("login")),
            target=_build(TargetConfig, data.get("target")),
            actions=_build(ActionsConfig, data.get("actions")),
            # ★ v1.0.32：**以前的 Config.load 从来没读过 `update:` 这一段**（漏了 update=），
            #   于是 config.yaml 里的 `update.channel_url` / `auto_check_on_start` 全部被忽略
            #   （永远用代码里的默认值）。老客户端要"装完新包自动切成新服务器"就必须真的读它，
            #   所以这里补上。缺这一段的老配置照旧走默认值（新服务器）。
            update=_build(UpdateConfig, data.get("update")),
        ui=_build(UIConfig, data.get("ui")),
            comments=_build(CommentsConfig, data.get("comments")),
            delays=_build(DelaysConfig, data.get("delays")),
            state=_build(StateConfig, data.get("state")),
            logging=_build(LoggingConfig, data.get("logging")),
            deepseek=_build(DeepSeekConfig, data.get("deepseek")),
            monitor=_build(MonitorSettings, data.get("monitor")),
        )
        cfg.source_path = cfg_path
        # ★ v1.0.10：YAML 里**明确写了** actions.max_videos 才算"用户设过"
        #   （用于「只盯新作品」模式的一轮检测条数；没设就回退 new_works_scan_count）
        try:
            acts_raw = data.get("actions") if isinstance(data, dict) else None
            if isinstance(acts_raw, dict) and acts_raw.get("max_videos") is not None:
                cfg.actions.max_videos_explicit = True
            # ★ v1.0.19：YAML 里**明确写了** actions.new_works_check_count 才算"用户设过"
            #   （没写 → 回退老那套「每个目标 N 条作品 / new_works_scan_count」，老配置行为不丢）
            if isinstance(acts_raw, dict) and acts_raw.get("new_works_check_count") is not None:
                cfg.actions.new_works_check_count_explicit = True
        except Exception:  # noqa: BLE001
            pass
        # ★ v1.0.32：**读取配置时**做一次性迁移 —— 老客户端 config.yaml 里存的还是旧服务器
        #   `127.0.0.1`，旧服务器一到期就再也收不到更新；这里自动换成新服务器（幂等，
        #   只认旧主机，用户自定义地址一律不动）。详见 `douyin_auto/migrate_server.py`。
        #   日志此时还没配好 → 消息先排队，app 侧 `setup_logging` 之后 flush_pending 补写一行。
        try:
            from . import migrate_server  # noqa: PLC0415

            migrate_server.migrate_all(cfg)
        except Exception:  # noqa: BLE001 - 迁移失败绝不影响启动
            pass
        return cfg

    # ---------- 工具 ----------
    def abspath(self, value: str | Path) -> Path:
        """把配置里的相对路径解析成绝对路径（相对项目根目录）。"""
        p = Path(value).expanduser()
        return p if p.is_absolute() else (PROJECT_ROOT / p)

    # ---------- 改配置（保留注释） ----------
    def config_sections(self) -> dict:
        """段名 -> dataclass，用来校验"能改哪些设置"。"""
        return {
            "browser": BrowserConfig,
            "login": LoginConfig,
            "target": TargetConfig,
            "actions": ActionsConfig,
            "comments": CommentsConfig,
            "delays": DelaysConfig,
            "state": StateConfig,
            "logging": LoggingConfig,
            "deepseek": DeepSeekConfig,
            "monitor": MonitorSettings,
            "update": UpdateConfig,
        }

    def writable_keys(self) -> list[str]:
        out = []
        for name, cls in self.config_sections().items():
            for f in fields(cls):
                if name == "deepseek" and f.name == "api_key":
                    continue  # key 走设置界面，不让智能体乱改
                out.append(f"{name}.{f.name}")
        return sorted(out)

    def write_values(self, changes: dict) -> tuple[list[str], list[str]]:
        """把 {'delays.watch_min': 8} 这类改动写回 config.yaml。

        采用"按行替换"的方式，**保留文件里的注释和排版**。
        返回 (已生效, 失败原因)。改完记得重新 Config.load() 才会生效。
        """
        applied: list[str] = []
        failed: list[str] = []
        path = self.source_path or DEFAULT_CONFIG_PATH
        # ★ 首次运行/文件被删时，config.yaml 可能还不存在（朋友那边就是这么报
        #   "读不到配置文件 …config.yaml" 的）→ 先补一份内置默认配置再写。
        if not path.exists():
            try:
                import shutil as _shutil

                path.parent.mkdir(parents=True, exist_ok=True)
                src = BUNDLE_ROOT / "config.yaml"
                if src.exists():
                    _shutil.copyfile(src, path)
                else:
                    path.write_text(DEFAULT_CONFIG_TEXT, encoding="utf-8")
            except Exception as exc:  # noqa: BLE001
                return [], [f"配置文件不存在，且自动创建失败：{exc}"]
        try:
            text = path.read_text(encoding="utf-8")
        except Exception as exc:  # noqa: BLE001
            return [], [f"读不到配置文件 {path}：{exc}"]

        sections = self.config_sections()
        for key, value in (changes or {}).items():
            section, _, field = str(key).rpartition(".")
            cls = sections.get(section)
            if cls is None or not field:
                failed.append(f"{key}：段名不对（可用段：{'、'.join(sections)}）")
                continue
            fmap = {f.name: f for f in fields(cls)}
            if field not in fmap:
                failed.append(f"{key}：{section} 里没有这个字段")
                continue
            # 按 dataclass 的类型把值转一下
            ftype = fmap[field].type
            try:
                if ftype is bool or ftype == "bool":
                    val = value if isinstance(value, bool) else str(value).strip().lower() in ("1", "true", "yes", "on", "是")
                    val_str = "true" if val else "false"
                elif ftype is int or ftype == "int":
                    val_str = str(int(value))
                elif ftype is float or ftype == "float":
                    val_str = str(float(value))
                else:
                    val_str = f'"{value}"' if not str(value).startswith('"') else str(value)
            except Exception:  # noqa: BLE001
                failed.append(f"{key}：值 {value!r} 转不成 {ftype}")
                continue

            new_text, done = _replace_in_section(text, section, field, val_str)
            if done:
                text = new_text
                applied.append(f"{key} = {val_str}")
            else:
                # ★ 文件里没有这一行（老配置 / 新增字段）→ 自动补在对应段末尾，
                #   而不是报"没找到这一行"。（朋友的 config.yaml 少一行就会卡住）
                lines = text.splitlines()
                start = None
                for i, ln in enumerate(lines):
                    if ln.rstrip() == f"{section}:":
                        start = i
                        break
                if start is None:
                    # 整段都没有 → 追加到文件末尾
                    text = text.rstrip("\n") + f"\n\n{section}:\n  {field}: {val_str}\n"
                    applied.append(f"{key} = {val_str}（已新增 {section} 段）")
                    continue
                end = len(lines)
                for j in range(start + 1, len(lines)):
                    ln = lines[j]
                    if ln.strip() and not ln.startswith((" ", "\t", "#")):
                        end = j
                        break
                while end > start + 1 and not lines[end - 1].strip():
                    end -= 1
                lines.insert(end, f"  {field}: {val_str}")
                text = "\n".join(lines) + ("\n" if text.endswith("\n") else "")
                applied.append(f"{key} = {val_str}（已补写 {section}.{field}）")
        if applied:
            try:
                path.write_text(text, encoding="utf-8")
            except Exception as exc:  # noqa: BLE001
                return [], [f"写配置文件失败：{exc}"]
        return applied, failed

    @property
    def user_data_dir(self) -> Path:
        return self.abspath(self.browser.user_data_dir)

    @property
    def state_file(self) -> Path:
        return self.abspath(self.state.file)

    @property
    def comments_file(self) -> Path:
        return self.abspath(self.comments.file)

    @property
    def log_dir(self) -> Path:
        return self.abspath(self.logging.dir)

    @property
    def debug_dir(self) -> Path:
        return self.abspath("debug")

    def enabled_actions(self) -> list[str]:
        """按固定顺序返回本次要做的动作。"""
        order = ("like", "collect", "comment", "share")
        return [name for name in order if getattr(self.actions, name, False)]

    def describe(self) -> str:
        a = self.actions
        parts = [
            f"浏览器={self.browser.engine}({self.browser.channel})  无头={self.browser.headless}",
            f"目标来源={self.target.source}  处理作品数={a.max_videos}",
            "动作=" + ("、".join(self.enabled_actions()) or "无"),
            f"评论素材={self.comments.file}",
            f"状态读不出时={a.unknown_state_policy}",
        ]
        return "\n".join("  " + p for p in parts)
