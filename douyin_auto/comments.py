"""评论素材库：读取 + 随机挑选 + 分类素材库。

支持四种格式，按后缀自动识别：
    .txt   一行一条（# 或 // 开头是注释）；也支持「分类名单独一行」的分类写法
    .csv   取第一列（自动跳过表头）
    .json  ["评论1", "评论2"] 或 [{"text": "评论1"}]
    .xlsx  取第一个工作表的第一列（openpyxl 读取）

三种评论来源（cfg.comments.source）：
    ai           智能体看着作品标题/作者现场写一条
    library      从素材库随机挑一条
    ai_category  智能体先判断作品属于哪个分类，再从该分类里随机挑一条
"""

from __future__ import annotations

import csv
import json
import random
import string
from pathlib import Path
from typing import Any, Iterable

HEADER_WORDS = {"评论", "评论内容", "内容", "comment", "comments", "text", "content", "素材", "文案"}
COMMENT_KEYS = ("text", "comment", "content", "评论", "内容", "文案", "value")

# ---------- 分类素材库 ----------
DEFAULT_CATEGORY = "通用"          # 没写分类的评论都归这里
CATEGORY_SUFFIX = "类"             # 「食品类」「服装类」这种结尾
CATEGORY_MAX_CHARS = 8             # 分类名最长几个字
CATEGORY_PUNCT = set("，,。.！!？?；;：:、~～…—－-·\"'“”‘’()（）[]【】<>《》/\\|")

SOURCE_LABELS = {
    "ai": "① AI 按视频内容生成",
    "library": "② 素材库随机",
    "ai_category": "③ AI 选分类→素材库同类随机",
}
SOURCE_HINTS = {
    "ai": "由智能体看作品标题/作者现场写一条（默认 15 字以内）",
    "library": "直接从素材库（data/comments.txt）里随机挑一条",
    "ai_category": "智能体先判断作品属于哪个分类，再从该分类里随机挑一条",
}


def effective_source(comments_cfg) -> str:
    """把评论来源配置归一化成 ai / library / ai_category。

    向后兼容：老配置里没有 source，只有 ai_generate=true 时按 "ai" 处理。
    """
    src = str(getattr(comments_cfg, "source", "") or "").strip().lower()
    if src not in SOURCE_LABELS:
        src = "ai" if bool(getattr(comments_cfg, "ai_generate", False)) else "library"
    return src


def _is_category_line(text: str, following: str = "", prev_blank: bool = False, next_blank: bool = False) -> bool:
    """判断一行是不是「分类名」。

    分类名单独占一行（如「通用类 / 食品类 / 服装类」）。可靠特征：
      · 以「类」结尾，或就是「通用」，或以「:／：」结尾 —— 命中即算分类名；
      · 否则要求：没有标点、长度 ≤ 8、单独成段（前后都是空行）、而且后面还有评论。
    这样既能读分类素材，也能兼容"一行一条、没有分类"的纯评论文本
    （那种情况全部归入「通用」）。
    """
    t = (text or "").strip()
    if not t or len(t) > CATEGORY_MAX_CHARS:
        return False
    if any(ch in CATEGORY_PUNCT for ch in t if ch not in ":："):
        return False
    if t.endswith(":") or t.endswith("："):
        return True
    if t in ("通用", DEFAULT_CATEGORY):
        return True
    if t.endswith(CATEGORY_SUFFIX):
        return True
    return bool(prev_blank and next_blank and following and following.strip())


def detect_format(path: Path, fmt: str = "auto") -> str:
    fmt = (fmt or "auto").strip().lower().lstrip(".")
    if fmt and fmt != "auto":
        return fmt
    suffix = path.suffix.lower().lstrip(".")
    if suffix in ("xlsx", "xlsm"):
        return "xlsx"
    if suffix in ("json", "jsonl"):
        return "json"
    if suffix == "csv":
        return "csv"
    return "txt"


def _clean(items: Iterable[Any]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for it in items:
        if it is None:
            continue
        text = str(it).replace("\u3000", " ").strip()
        if not text:
            continue
        if text.startswith("#") or text.startswith("//"):
            continue
        if text.lower() in HEADER_WORDS:
            continue
        if text in seen:  # 去重但保持顺序
            continue
        seen.add(text)
        out.append(text)
    return out


def _read_text(path: Path) -> list[str]:
    raw = ""
    for enc in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            raw = path.read_text(encoding=enc)
            break
        except UnicodeDecodeError:
            continue
    if not raw:
        return []
    return _clean(line.strip() for line in raw.splitlines())


def _read_csv(path: Path) -> list[str]:
    rows: list[str] = []
    for enc in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            with path.open("r", encoding=enc, newline="") as fp:
                for row in csv.reader(fp):
                    cells = [c.strip() for c in row if c and c.strip()]
                    if cells:
                        rows.append(cells[0])
            return _clean(rows)
        except UnicodeDecodeError:
            rows = []
            continue
    return _clean(rows)


def _read_json(path: Path) -> list[str]:
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    items: list[Any] = []
    if isinstance(data, dict):
        for key in ("comments", "data", "list", "items"):
            if isinstance(data.get(key), list):
                data = data[key]
                break
    if isinstance(data, list):
        for entry in data:
            if isinstance(entry, str):
                items.append(entry)
            elif isinstance(entry, dict):
                for key in COMMENT_KEYS:
                    if entry.get(key):
                        items.append(entry[key])
                        break
    return _clean(items)


def _read_xlsx(path: Path) -> list[str]:
    try:
        from openpyxl import load_workbook
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError("读取 xlsx 需要 openpyxl，请执行: python -m pip install openpyxl") from exc

    wb = load_workbook(filename=str(path), read_only=True, data_only=True)
    try:
        ws = wb.worksheets[0]
        rows: list[str] = []
        for row in ws.iter_rows(values_only=True):
            for cell in row:
                if cell is None:
                    continue
                text = str(cell).strip()
                if not text:
                    continue
                rows.append(text)
                break  # 每行只取第一个非空单元格
        return _clean(rows)
    finally:
        wb.close()


def load_comments(path: str | Path, fmt: str = "auto") -> list[str]:
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"评论素材库不存在: {p}")
    kind = detect_format(p, fmt)
    if kind == "csv":
        items = _read_csv(p)
    elif kind == "json":
        items = _read_json(p)
    elif kind == "xlsx":
        items = _read_xlsx(p)
    else:
        items = _read_text(p)
    return items


def _parse_categories(text: str) -> dict[str, list[str]]:
    """把分类素材文本切成 {分类名: [评论, …]}。

    格式（用户那份 评论.txt 就是这样）：
        通用类
        每次都来你家购买,价格很实惠
        …

        食品类
        味道没的说,还会再来
    —— 分类名单独一行、空行分段；没有分类的评论全部归入「通用」。
    纯评论文本（一行一条、没有分类）也能读，结果就是 {"通用": [...]}。
    """
    rows: list[tuple[str, bool, bool]] = []   # (文本, 是否注释/表头, 前面是否空行)
    prev_blank = True                          # 文件开头也算"前面是空行"
    for raw in (text or "").splitlines():
        line = str(raw).replace("\u3000", " ").strip()
        if not line:
            prev_blank = True
            continue
        skip = line.startswith("#") or line.startswith("//") or line.lower() in HEADER_WORDS
        rows.append((line, skip, prev_blank))
        prev_blank = False

    out: dict[str, list[str]] = {}
    seen: dict[str, set[str]] = {}

    def add(cat: str, item: str) -> None:
        item = str(item).strip()
        if not item:
            return
        bucket = out.setdefault(cat, [])
        mark = seen.setdefault(cat, set())
        if item in mark:      # 同一个分类里去重，保持顺序
            return
        mark.add(item)
        bucket.append(item)

    current = DEFAULT_CATEGORY
    for i, (line, skip, was_blank) in enumerate(rows):
        if skip:
            continue
        nxt, next_blank = "", False
        for j in range(i + 1, len(rows)):
            if rows[j][1]:
                continue
            nxt, next_blank = rows[j][0], rows[j][2]
            break
        if _looks_like_heading(line, nxt, was_blank, next_blank, out):
            current = line
            out.setdefault(current, [])
            seen.setdefault(current, set())
            continue
        add(current, line)
    return out


def _looks_like_heading(line: str, nxt: str, prev_blank: bool, next_blank: bool, out: dict) -> bool:
    """在解析过程中判断某一行该不该当成「分类名」。

    除了格式特征，还要求"这一行不是第一条"：素材库开头通常是评论，
    分类名总是出现在已有评论之后（或者带「类」/「:」这种强特征）。
    """
    if not _is_category_line(line, nxt, prev_blank=prev_blank, next_blank=next_blank):
        return False
    if line == DEFAULT_CATEGORY:
        return False                                   # 「通用」只作为默认桶，不当新分类
    strong = line.endswith(CATEGORY_SUFFIX) or line.endswith((":", "："))
    has_comments = any(out.values())
    return bool(strong or has_comments)


def _read_text_categories(path: Path) -> dict[str, list[str]]:
    raw = ""
    for enc in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            raw = path.read_text(encoding=enc)
            break
        except UnicodeDecodeError:
            continue
    return _parse_categories(raw)


def load_categories(path: str | Path, fmt: str = "auto") -> dict[str, list[str]]:
    """读分类素材库 → {分类名: [评论, …]}。

    · txt：按「分类名单独一行」解析，没有分类的归入「通用」；
    · csv/json/xlsx：没有分类结构，整库当成一个「通用」分类。
    读失败（文件不存在、格式坏掉）时返回空字典，调用方自己回退。
    """
    try:
        p = Path(path)
        if not p.exists():
            return {}
        kind = detect_format(p, fmt)
        if kind == "txt":
            cats = _read_text_categories(p)
        else:
            cats = {}
        if not cats or not any(cats.values()):
            items = load_comments(p, fmt)
            cats = {DEFAULT_CATEGORY: list(items)} if items else cats
        return {k: v for k, v in cats.items() if v}
    except Exception:  # noqa: BLE001
        return {}


def filter_by_length(items: list[str], min_len: int = 2, max_len: int = 60) -> list[str]:
    return [t for t in items if int(min_len) <= len(t) <= int(max_len)]


def filter_categories(cats: dict[str, list[str]], min_len: int = 2, max_len: int = 60) -> dict[str, list[str]]:
    """按长度过滤每个分类（分类名本身不过滤）。"""
    return {k: filter_by_length(v, min_len, max_len) for k, v in (cats or {}).items()}


def _render(text: str, ctx: dict[str, Any] | None) -> str:
    """把 {author} / {title} 这类占位符替换掉；替换失败就原样返回。"""
    if not ctx or "{" not in text:
        return text
    try:
        return string.Formatter().vformat(text, (), _SafeDict(ctx))
    except Exception:  # noqa: BLE001 - 素材里带花括号是很正常的事
        return text


class _SafeDict(dict):
    def __missing__(self, key):  # noqa: D105
        return "{" + key + "}"


# ============================================================
#  ★ v1.0.15（任务 D③）：评论**轮换** + 素材不足提醒
#   用户报的现象：「评论素材库只剩 1 条（`data/comments.txt` 可用 1 条），
#   同一句话连发容易被拦」。
#   口径（**绝不改用户的数据文件**）：
#     · **轮换**：同一账号对多条作品**不重复用同一句**（`recent` 里有的先排除），
#       用完一轮（`recent` 装满了）再循环 —— 这一步本来就靠 `pick_comment` 的
#       `recent` 去重实现，本次把它**显式化 + 加日志**（日志里能看到"轮换"）；
#     · **只剩 1 条可用时**在控制台/日志给出明确提醒：
#       `评论素材仅剩 1 条，建议补充以避免被拦`（整个进程只提醒一次，不刷屏）；
#     · 用完一轮（`recent` 里已经包含了池子里的每一条）→ 记一行"开始下一轮循环"。
# ============================================================
#: 用户点名的那一行（真机日志/控制台核对用，逐字）
LOW_COMMENT_POOL_TEXT = "评论素材仅剩 1 条，建议补充以避免被拦（data/comments.txt）"
#: 轮换日志
COMMENT_ROTATE_TEXT = "评论轮换：候选 %d 条（已用过 %d 条）→ 选了第 %d 条"
COMMENT_ROTATE_WRAP_TEXT = "评论轮换：%d 条素材已经用完一轮 → 从头循环（建议再补几条以免重复过热）"
_ONE_LEFT_WARNED = {"n": 0}


def reset_low_pool_warning() -> None:
    """清掉"素材仅剩 1 条"的提醒记忆（单测用）。"""
    _ONE_LEFT_WARNED["n"] = 0


def low_pool_warned() -> bool:
    """这一进程里是否已经提醒过"素材仅剩 1 条"（单测断言用）。"""
    return int(_ONE_LEFT_WARNED.get("n") or 0) > 0


def warn_low_pool(pool: list, logger=None, where: str = "") -> bool:
    """★ v1.0.15：**当日只剩 1 条可用**时在日志里给一次明确提醒。

    返回 True = 这次真的提醒了（只提醒一次，绝不刷屏）。
    """
    try:
        n = len([p for p in (pool or []) if str(p).strip()])
    except Exception:  # noqa: BLE001
        return False
    if n > 1:
        return False
    if n <= 1 and not low_pool_warned():
        _ONE_LEFT_WARNED["n"] = int(_ONE_LEFT_WARNED.get("n") or 0) + 1
        if logger is not None:
            try:
                logger.warning(LOW_COMMENT_POOL_TEXT + ("（%s）" if where else ""),
                               *( [where] if where else [] ))
            except Exception:  # noqa: BLE001
                try:
                    logger.warning(LOW_COMMENT_POOL_TEXT)
                except Exception:  # noqa: BLE001
                    pass
        return True
    return False


def rotation_pick(comments: list[str], recent: list[str] | None = None,
                  rng: random.Random | None = None, logger=None) -> str:
    """★ v1.0.15：**轮换**着挑一条（同一账号对多条作品不重复用同一句，用完一轮再循环）。

    与 `pick_comment` 的区别只有一个：**会记日志**（用户要求日志里能看出"轮换"），
    挑选规则与 `pick_comment` 完全一致（`recent` 里有的先排除，排除干净了就整池循环）。
    """
    items = [str(c) for c in (comments or []) if str(c).strip()]
    if not items:
        return ""
    rec = [str(r) for r in (recent or []) if str(r).strip()]
    used = set(rec)
    fresh = [c for c in items if c not in used]
    pool = fresh or items
    rng = rng or random.Random()
    if logger is not None:
        try:
            if fresh:
                logger.info(COMMENT_ROTATE_TEXT, len(pool), len(items) - len(fresh), 0)
            else:
                logger.info(COMMENT_ROTATE_WRAP_TEXT, len(items))
        except Exception:  # noqa: BLE001
            pass
    return rng.choice(pool)


def pick_comment(
    comments: list[str],
    recent: list[str] | None = None,
    rng: random.Random | None = None,
    ctx: dict[str, Any] | None = None,
) -> str:
    if not comments:
        raise ValueError("评论素材库是空的，请往 data/comments.txt 里写几条")
    rng = rng or random.Random()
    recent = recent or []
    pool = [c for c in comments if c not in set(recent)] or comments
    return _render(rng.choice(pool), ctx)


def ai_generate(cfg, logger=None, title: str = "", author: str = "") -> str:
    """让智能体（DeepSeek）看着作品标题/作者现场写一条评论。

    失败就返回空串，调用方会回退到素材库。
    """
    from .agent.llm import DeepSeekClient, DeepSeekError

    try:
        client = DeepSeekClient(cfg, logger)
        if not client.ready:
            return ""
        style = getattr(cfg.comments, "ai_style", "") or "口语化、像真人随手留的一句话"
        max_chars = int(getattr(cfg.comments, "ai_max_chars", 15) or 15)
        prompt = (
            "你是一个普通抖音用户，正在刷视频。请针对下面这条作品，写**一条**中文评论。\n"
            f"要求：{style}；**不超过 {max_chars} 个字**；只输出评论本身，不要引号、不要解释、不要换行。\n"
            f"作品标题/话题：{title or '（没读到）'}\n"
            f"作者昵称：{author or '（没读到）'}\n"
        )
        res = client.chat([{"role": "user", "content": prompt}], timeout=40)
        text = (res.content or "").strip().strip('"').strip("“”").replace("\n", " ")
        return text[:max_chars] if max_chars > 0 else text[:60]
    except DeepSeekError as exc:
        if logger:
            logger.warning("智能体生成评论失败（会改用素材库）：%s", exc)
        return ""
    except Exception as exc:  # noqa: BLE001
        if logger:
            logger.debug("智能体生成评论异常：%s", exc)
        return ""


def _match_category(answer: str, names: list[str]) -> str:
    """把智能体回的那句话模糊匹配到已知分类名（找不到就返回空串）。"""
    text = (answer or "").strip().strip('"').strip("“”").replace("\n", " ")
    if not text:
        return ""
    for name in names:                       # 1) 完全一致
        if text == name:
            return name
    for name in names:                       # 2) 回复里包含分类名（取最长的那个，避免「类」互相误伤）
        if name and name in text:
            return name
    plain = text.strip("。.，,、:：!！?？ ")
    for name in names:                       # 3) 去掉「类」字后再比一次
        base = name[:-1] if name.endswith(CATEGORY_SUFFIX) else name
        if base and (plain == base or base in plain):
            return name
    return ""


def classify_category(cfg, logger=None, title: str = "", author: str = "", names: list[str] | None = None) -> str:
    """让智能体看作品标题/作者，判断属于哪个分类，只回一个分类名。

    返回**已知分类名**；判断不出来或 AI 不可用时返回空串（调用方自己兜底）。
    """
    names = [str(n) for n in (names or []) if str(n).strip()]
    if not names:
        return DEFAULT_CATEGORY if DEFAULT_CATEGORY in names else ""
    if len(names) == 1:
        return names[0]
    from .agent.llm import DeepSeekClient, DeepSeekError

    try:
        client = DeepSeekClient(cfg, logger)
        if not client.ready:
            return ""
        prompt = (
            "你在给抖音评论素材分类。下面是一条作品的信息，请判断它最接近哪个分类。\n"
            f"可选分类（只能从里面挑一个）：{'、'.join(names)}\n"
            f"作品标题/话题：{title or '（没读到）'}\n"
            f"作者昵称：{author or '（没读到）'}\n"
            "只输出那一个分类名，不要解释、不要标点、不要换行。"
        )
        res = client.chat([{"role": "user", "content": prompt}], timeout=30)
        picked = _match_category(res.content or "", names)
        if logger:
            logger.info("智能体判断的分类：%s（原话：%s）", picked or "（没匹配上）", (res.content or "").strip()[:30])
        return picked
    except DeepSeekError as exc:
        if logger:
            logger.warning("智能体判断分类失败（改用随机分类）：%s", exc)
        return ""
    except Exception as exc:  # noqa: BLE001
        if logger:
            logger.debug("智能体判断分类异常：%s", exc)
        return ""


def pick_by_category(cfg, logger=None, title: str = "", author: str = "", recent: list[str] | None = None,
                     rng: random.Random | None = None, ctx: dict[str, Any] | None = None) -> str:
    """③ AI 选分类 → 从素材库该分类里随机挑一条。

    · 先读分类素材库（data/comments.txt），让智能体判断作品属于哪个分类；
    · 匹配不上、AI 不可用、分类里没素材 → 退回「通用」或全库随机；
    · 长度过滤按 cfg.comments.min_length / max_length；
    · 尽量避开 recent 里最近用过的。
    """
    cm = getattr(cfg, "comments", cfg)
    min_len = int(getattr(cm, "min_length", 2) or 2)
    max_len = int(getattr(cm, "max_length", 60) or 60)
    cats = filter_categories(load_categories(getattr(cfg, "comments_file", ""), getattr(cm, "format", "auto")), min_len, max_len)
    cats = {k: v for k, v in cats.items() if v}
    if not cats:
        return ""
    pool = list(cats.get(DEFAULT_CATEGORY) or [])
    names = [n for n in cats if n != DEFAULT_CATEGORY] + ([DEFAULT_CATEGORY] if DEFAULT_CATEGORY in cats else [])

    picked_cat = ""
    if len(names) > 1:
        picked_cat = classify_category(cfg, logger, title=title, author=author, names=names)
    elif names:
        picked_cat = names[0]
    if not picked_cat:
        # 模糊匹配兜底：AI 没回/没匹配上 → 通用，或全库随机
        picked_cat = DEFAULT_CATEGORY if DEFAULT_CATEGORY in cats else ""
    if picked_cat and cats.get(picked_cat):
        pool = list(cats[picked_cat])
    else:
        pool = [c for items in cats.values() for c in items]      # 全库随机
        picked_cat = ""
        if logger:
            logger.info("没有可用的分类，改为全库随机挑评论")
    if logger:
        logger.info("分类素材库：%s（选中的分类：%s）",
                    "、".join(f"{k}×{len(v)}" for k, v in cats.items()), picked_cat or "全库随机")
    ctx = dict(ctx or {})
    ctx.setdefault("category", picked_cat)
    # ★ v1.0.15（任务 D③）：同一分类只剩 1 条可用 → 明确提醒一次（不刷屏）
    warn_low_pool(pool, logger, where=f"分类「{picked_cat or '全库随机'}」")
    return pick_comment(pool, recent=recent, rng=rng, ctx=ctx)


def pick_text(cfg, logger=None, title: str = "", author: str = "", recent: list[str] | None = None,
              library_pool: list[str] | None = None, rng: random.Random | None = None) -> tuple[str, str]:
    """按 cfg.comments.source 挑一条评论，返回 (评论内容, 实际来源)。

    来源取值： ai / library / ai_category（老配置只有 ai_generate 也能用）。
    runner 和网页端都用它，保证三处行为一致。
    """
    cm = getattr(cfg, "comments", cfg)
    source = effective_source(cm)
    ctx = {"author": author or "", "title": title or ""}
    recent = recent or []
    text = ""
    if source == "ai":
        text = ai_generate(cfg, logger, title=title, author=author)
        if logger and text:
            logger.info("这条评论是智能体按作品内容现写的：%s", text)
    elif source == "ai_category":
        try:
            text = pick_by_category(cfg, logger, title=title, author=author, recent=recent, rng=rng, ctx=ctx)
        except Exception as exc:  # noqa: BLE001
            if logger:
                logger.debug("按分类挑评论失败（回退素材库随机）：%s", exc)
            text = ""
        if logger and text:
            logger.info("这条评论是按「分类素材库」挑的：%s", text)
    if text:
        return text, source
    # AI 两条路都没给出内容：不允许回退素材库时由调用方跳过这一条；
    # library 模式本来就走素材库，不受 ai_fallback_library 影响。
    if source != "library" and not bool(getattr(cm, "ai_fallback_library", True)):
        return "", source
    return _library_pick(cfg, cm, library_pool, recent, rng, ctx, logger)


def _library_pick(cfg, cm, library_pool, recent, rng, ctx, logger=None) -> tuple[str, str]:
    """从素材库随机挑一条（不传 library_pool 就现读现过滤）。

    ★ v1.0.15：改成走 `rotation_pick` —— **轮换**（不重复用同一句，用完一轮再循环），
    并且**只剩 1 条可用时给一次明确提醒**（`评论素材仅剩 1 条，建议补充以避免被拦`）。
    """
    pool = library_pool
    if pool is None:
        raw = load_comments(getattr(cfg, "comments_file", ""), getattr(cm, "format", "auto"))
        pool = filter_by_length(raw, getattr(cm, "min_length", 2), getattr(cm, "max_length", 60))
    if not pool:
        return "", "library"
    warn_low_pool(pool, logger)
    text = rotation_pick(pool, recent=recent, rng=rng, logger=logger)
    if not text:
        text = pick_comment(pool, recent=recent, rng=rng, ctx=ctx)
    return _render(text, ctx), "library"