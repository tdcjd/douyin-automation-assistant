"""数据面板：统计「操作号今天做了多少」和「目标号被做了多少」。

两路数据来源：
  1) 明细账本 data/action_log.jsonl —— 每成功一次动作追加一行（带时间戳），
     按天统计就靠它。**从启用后开始记录**，之前的历史无法按天还原。
  2) 各账号的 state 文件（accounts/<id>/state.json）—— 里面记录了"这个号处理过哪些作品"，
     用来统计"目标号的作品被点赞/收藏/评论了多少条"（去重后按作品算）。
"""

from __future__ import annotations

import json
import time
from datetime import date, datetime, timedelta
from pathlib import Path

ACTIONS = ("like", "collect", "comment", "recommend")
ACTION_CN = {"like": "点赞", "collect": "收藏", "comment": "评论", "recommend": "推荐"}


def _log_path(cfg) -> Path:
    root = Path(getattr(cfg, "root", None) or Path(cfg.source_path).parent)
    return root / "data" / "action_log.jsonl"


def log_action(cfg, account_id: str, account_name: str, action: str, aweme_id: str,
               author: str = "", target: str = "", verified: bool | None = None,
               source: str = "") -> None:
    """记一笔成功的动作（追加写，几乎不耗时）。

    account_id / account_name : 干活的**操作号**（谁做的）
    author                    : 这条作品的作者昵称
    target                    : 这次操作的**目标账号**（cfg.target.query / 监测的目标），
                                ★ v1.5.1 新增：目标号侧的统计靠它聚合，
                                同一目标被多个操作号做过时才能累加到同一行。
    verified / source         : ★ v1.0.4 新增，**只对 action="recommend" 有意义**（其它动作传 None/""
                                时这两个字段根本不写进账本，老记录格式一字不变）：
                                  · verified=True/False = 那次"**只读**"的 JS 检测有没有命中
                                    「<账号昵称>　推荐」标识（不点击、不按键，因此不算"多余操作"）；
                                  · source = "p"（按 P）/ "hint"（作者上方「点击推荐」）
                                    / "more"（⋯ 菜单）—— 兜底成功也算推荐，但**只记一次**。
                                ★ 这两项**只做标注、不参与计数**（数据面板只显示次数）。
    """
    try:
        p = _log_path(cfg)
        p.parent.mkdir(parents=True, exist_ok=True)
        row = {
            "ts": time.time(),
            "day": date.today().isoformat(),
            "account_id": account_id,
            "account": account_name,
            "action": action,
            "aweme_id": str(aweme_id),
            "author": author or "",
            "target": str(target or ""),
        }
        # ★ v1.0.4：推荐的"是否校验到标识 / 走的哪条路"写进账本（老动作不写，保持格式不变）
        if verified is not None:
            row["verified"] = bool(verified)
        if source:
            row["source"] = str(source)
        with p.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001
        pass   # 记账失败绝不影响主流程


def _read_log(cfg, day: str = "", days: int = 1) -> list[dict]:
    """读账本。day 指定某一天；days>1 = 最近 N 天（含今天）。"""
    p = _log_path(cfg)
    if not p.exists():
        return []
    allowed: set[str] = set()
    if day:
        allowed = {day}
    elif days and int(days) > 1:
        today = date.today()
        allowed = {(today - timedelta(days=i)).isoformat() for i in range(int(days))}
    out = []
    try:
        with p.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except Exception:  # noqa: BLE001
                    continue
                if allowed and str(row.get("day") or "") not in allowed:
                    continue
                out.append(row)
    except Exception:  # noqa: BLE001
        pass
    return out


def _account_state_works(cfg, account) -> dict[str, dict]:
    """某个账号 state 文件里记录过的作品 → {aweme_id: {like/collect/comment: bool, author}}。"""
    out: dict[str, dict] = {}
    try:
        f = Path(getattr(account, "state_file", ""))
        if not f or not f.exists():
            return out
        data = json.loads(f.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return out
    works = data.get("works") or data.get("videos") or {}
    if isinstance(works, dict):
        items = works.items()
    elif isinstance(works, list):
        items = [(w.get("aweme_id") or w.get("id"), w) for w in works]
    else:
        items = []
    for wid, rec in items:
        if not wid or not isinstance(rec, dict):
            continue
        out[str(wid)] = {
            "like": bool(rec.get("like")),
            "collect": bool(rec.get("collect")),
            "comment": bool(rec.get("comment")),
            "author": rec.get("author") or "",
        }
    return out


def collect(cfg, accounts: list, targets: list | None = None, day: str = "", days: int = 1) -> dict:
    """汇总数据面板要显示的全部数字。

    days: 统计最近几天（1=今天，7=近 7 天，30=近 30 天）。

    返回 {
      day, range_label, updated_at,
      accounts: [{id, name, likes, collects, comments, recommends, total}],
      targets:  [{name, works, likes, collects, comments, recommends, accounts}],
      totals:   {likes, collects, comments, recommends, works}
    }

    ★ v1.0.4（本次，用户要求）：「**数据面板也要加上推荐的统计**」——
      · 操作号表：新增 `recommends`（这个号今天/近 N 天推荐了几次）；
      · 目标号表：新增 `recommends`（跨**所有操作号**累加，语义与点赞/收藏/评论完全一致）；
      · 推荐**成功**时由 runner 调 `log_action(..., action="recommend", ...)` 记一笔账本。
    """
    day = day or date.today().isoformat()
    days = max(1, int(days or 1))
    rows = _read_log(cfg, "" if days > 1 else day, days=days)
    range_label = "今天" if days <= 1 else f"近 {days} 天"

    # ---------- 1) 操作号今天的次数（来自账本） ----------
    acc_stat: dict[str, dict] = {}
    for a in accounts:
        acc_stat[a.id] = {
            "id": a.id,
            "name": a.display_name() if hasattr(a, "display_name") else getattr(a, "nickname", a.id),
            "likes": 0, "collects": 0, "comments": 0, "recommends": 0, "total": 0,
        }
    for r in rows:
        key = str(r.get("account_id") or r.get("account") or "")   # 老记录没有 id 时按昵称分开，避免全部并成一条
        slot = acc_stat.setdefault(
            key,
            {"id": key, "name": r.get("account") or key, "likes": 0, "collects": 0,
             "comments": 0, "recommends": 0, "total": 0},
        )
        act = r.get("action")
        if act == "like":
            slot["likes"] += 1
        elif act == "collect":
            slot["collects"] += 1
        elif act == "comment":
            slot["comments"] += 1
        elif act == "recommend":                 # ★ v1.0.4：推荐也进操作号那一列
            slot["recommends"] += 1
        slot["total"] = slot["likes"] + slot["collects"] + slot["comments"] + slot["recommends"]

    # ---------- 2) 目标号被操作了多少（★ v1.5.1：跨**所有操作号**累加） ----------
    #   ★ 修复的 bug：以前这里是 per_aweme[aweme_id] = {like/collect/comment: 布尔}，
    #     去重键只有 aweme_id，且三个动作只记 True/False ——
    #     3 个操作号对同一目标（甚至同一条作品）各点赞/收藏/评论一次，
    #     目标号那一行也只显示 1 次（用户报的「只记录了一个操作号」就是这个原因）。
    #   ★ 现在的语义（用户确认过）：
    #     · 按「目标」聚合（不再按作品聚合）；
    #     · 涉及作品数 = 该目标下去重后的 aweme_id 个数；
    #     · 点赞/收藏/评论/推荐 = **所有操作号累加的次数**（同一作品被 3 个号点赞就记 3）；
    #     · 参与操作号数 = 对它有成功动作的不同操作号个数（旧账本缺 account_id 时用 account 兜底）。
    name_by_key: dict[str, str] = {}
    for t in targets or []:
        nick = getattr(t, "display_name", None)
        nick = nick() if callable(nick) else (getattr(t, "nickname", "") or "")
        did = getattr(t, "douyin_id", "") or ""
        for k in (nick, did):
            if k:
                name_by_key[str(k)] = str(nick or did)

    def _tgt_slot(display: str) -> dict:
        return tgt_stat.setdefault(
            display,
            {"name": display, "works": 0, "likes": 0, "collects": 0, "comments": 0,
             "recommends": 0, "accounts": 0, "_works": set(), "_accs": set()},
        )

    def _row_target_display(r: dict) -> str:
        """这一行算在哪个目标头上：优先账本里的 target（v1.5.1 起会写），
        老记录没有就退回作品作者；再用目标库把抖音号/昵称统一成一个显示名。"""
        key = str(r.get("target") or r.get("author") or "")
        author = str(r.get("author") or "")
        return name_by_key.get(key) or name_by_key.get(author) or key or "（未知目标）"

    tgt_stat: dict[str, dict] = {}
    for r in rows:
        act = str(r.get("action") or "")
        if act not in ACTIONS:
            continue
        slot = _tgt_slot(_row_target_display(r))
        slot[{"like": "likes", "collect": "collects", "comment": "comments",
              "recommend": "recommends"}[act]] += 1
        wid = str(r.get("aweme_id") or "")
        if wid:
            slot["_works"].add(wid)
        acc_key = str(r.get("account_id") or r.get("account") or "")
        if acc_key:      # 缺 account_id 的旧记录用昵称兜底，不同账号不会被合并
            slot["_accs"].add(acc_key)

    if not tgt_stat:      # 老客户端：没有账本，就用 state 记录兜底（只数得到"做过没有"）
        for a in accounts:
            acc_key = str(getattr(a, "id", "") or "")
            for wid, rec in _account_state_works(cfg, a).items():
                author = str(rec.get("author") or "")
                display = name_by_key.get(author) or author or "（未知目标）"
                slot = _tgt_slot(display)
                for act, key in (("like", "likes"), ("collect", "collects"), ("comment", "comments")):
                    if rec.get(act):
                        slot[key] += 1
                if wid:
                    slot["_works"].add(str(wid))
                if acc_key:
                    slot["_accs"].add(acc_key)

    # 收尾：把内部用的 set 换成数字
    for slot in tgt_stat.values():
        slot["works"] = len(slot.pop("_works"))
        slot["accounts"] = len(slot.pop("_accs"))
    # 目标库里但今天没被操作过的，也列出来（显示 0，便于对账）
    for t in targets or []:
        nick = getattr(t, "display_name", None)
        nick = nick() if callable(nick) else (getattr(t, "nickname", "") or getattr(t, "douyin_id", ""))
        if nick and nick not in tgt_stat:
            tgt_stat[nick] = {"name": nick, "works": 0, "likes": 0, "collects": 0,
                              "comments": 0, "recommends": 0, "accounts": 0}

    totals = {
        "likes": sum(s["likes"] for s in acc_stat.values()),
        "collects": sum(s["collects"] for s in acc_stat.values()),
        "comments": sum(s["comments"] for s in acc_stat.values()),
        "recommends": sum(s["recommends"] for s in acc_stat.values()),
        "works": sum(s["works"] for s in tgt_stat.values()),
    }
    return {
        "day": day,
        "days": days,
        "range_label": range_label,
        "updated_at": datetime.now().strftime("%H:%M:%S"),
        "accounts": sorted(acc_stat.values(), key=lambda x: (-x["total"], x["name"])),
        "targets": sorted(tgt_stat.values(), key=lambda x: (-x["works"], x["name"])),
        "totals": totals,
        "note": (
            f"统计范围：{range_label}；操作号次数按成功动作累计；"
            "目标号按「目标」汇总：涉及作品数按 aweme_id 去重，"
            "点赞/收藏/评论/推荐是**所有操作号累加的次数**（同一作品被多个号做过就记多次），"
            "并显示「参与操作号数」"
        ),
    }


def text_report(cfg, accounts: list, targets: list | None = None, day: str = "", days: int = 1) -> str:
    """给智能体/日志看的一段文字版面板（★ v1.0.4：带上「推荐」）。"""
    d = collect(cfg, accounts, targets, day=day, days=days)
    lines = [f"数据面板 · {d['range_label']}（{d['day']} 更新于 {d['updated_at']}）", ""]
    lines.append(f"合计：点赞 {d['totals']['likes']} ｜ 收藏 {d['totals']['collects']} ｜ "
                 f"评论 {d['totals']['comments']} ｜ 推荐 {d['totals'].get('recommends', 0)} ｜ "
                 f"涉及作品 {d['totals']['works']} 条")
    lines.append("")
    lines.append(f"【操作号{d['range_label']}做了多少】")
    if d["accounts"]:
        for i, s in enumerate(d["accounts"], 1):
            lines.append(
                f"  {i}. {s['name']}：点赞 {s['likes']} ｜ 收藏 {s['collects']} ｜ "
                f"评论 {s['comments']} ｜ 推荐 {s.get('recommends', 0)}（共 {s['total']} 次）"
            )
    else:
        lines.append("  （账号库是空的）")
    lines.append("")
    lines.append(f"【目标号{d['range_label']}被操作了多少作品】")
    if d["targets"]:
        for i, s in enumerate(d["targets"], 1):
            lines.append(
                f"  {i}. {s['name']}：作品 {s['works']} 条（点赞 {s['likes']} ｜ "
                f"收藏 {s['collects']} ｜ 评论 {s['comments']} ｜ 推荐 {s.get('recommends', 0)}）"
                f"　参与操作号 {s.get('accounts', 0)} 个"
            )
    else:
        lines.append("  （还没有目标记录）")
    return "\n".join(lines)


def export_excel(cfg, accounts: list, targets: list | None = None, days: int = 1) -> Path:
    """把数据面板导出成 Excel（两个 sheet：操作号统计 / 目标号统计）。

    ★ v1.0.4：两个 sheet 都加上「推荐」列（用户要求"数据面板也要加上推荐的统计"）。
    """
    from openpyxl import Workbook
    from openpyxl.styles import Font
    from openpyxl.utils import get_column_letter

    d = collect(cfg, accounts, targets, days=days)
    wb = Workbook()

    ws1 = wb.active
    ws1.title = "操作号统计"
    ws1.append([f"统计范围：{d['range_label']}　导出时间：{d['day']} {d['updated_at']}"])
    ws1.append(["序号", "操作号", "点赞", "收藏", "评论", "推荐", "合计"])
    for cell in ws1[2]:
        cell.font = Font(bold=True)
    for i, s in enumerate(d["accounts"], 1):
        ws1.append([i, s["name"], s["likes"], s["collects"], s["comments"],
                    s.get("recommends", 0), s["total"]])
    ws1.append(["", "合计", d["totals"]["likes"], d["totals"]["collects"], d["totals"]["comments"],
                d["totals"].get("recommends", 0),
                d["totals"]["likes"] + d["totals"]["collects"] + d["totals"]["comments"]
                + d["totals"].get("recommends", 0)])

    ws2 = wb.create_sheet("目标号统计")
    ws2.append([f"统计范围：{d['range_label']}　导出时间：{d['day']} {d['updated_at']}"])
    ws2.append(["序号", "目标号", "涉及作品数", "点赞", "收藏", "评论", "推荐", "参与操作号数"])
    for cell in ws2[2]:
        cell.font = Font(bold=True)
    for i, s in enumerate(d["targets"], 1):
        ws2.append([i, s["name"], s["works"], s["likes"], s["collects"], s["comments"],
                    s.get("recommends", 0), s.get("accounts", 0)])
    ws2.append(["", "合计", d["totals"]["works"], d["totals"]["likes"], d["totals"]["collects"],
                d["totals"]["comments"], d["totals"].get("recommends", 0), ""])

    for ws in (ws1, ws2):
        for idx, width in enumerate([6, 26, 12, 10, 10, 10, 10, 14], 1):
            ws.column_dimensions[get_column_letter(idx)].width = width
        ws.freeze_panes = "A3"

    out_dir = Path(getattr(cfg, "root", None) or Path(cfg.source_path).parent) / "data"
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / f"报表-{time.strftime('%Y%m%d-%H%M')}.xlsx"
    wb.save(out)
    return out
