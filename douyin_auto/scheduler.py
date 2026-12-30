"""定时运行 / 开机自启 / 起止时间（交给 Windows「任务计划程序」）。

一条计划 = 一次「到点跑某个预设」，可以带结束时间：

    {
      "name": "早上九点日常",          # 计划名
      "preset": "日常三连",            # 跑哪个预设（PresetStore 里的名字）
      "start": "09:00",               # 每天几点开始
      "stop": "18:00",                # 到点自动停止（空 = 不管）
      "days": [0,1,2,3,4],            # 0=周一 … 6=周日；"daily" 或 [] = 每天
      "enabled": true,
      "autostart_on_boot": false      # 开机自启
    }

存哪：
    data/schedule.json        计划清单
    data/schedule_log.jsonl   每次执行/注册结果（成功、失败、原因、"错过：程序未运行"）

怎么落地：
    · 到点自动运行 → schtasks /Create /TN "DouyinAuto-<计划名>" /SC DAILY /ST HH:MM
                     /TR "\"<exe或python>\" \"<main.py或app.py>\" --run-schedule <计划名>"
    · 开机自启     → schtasks /Create /TN "DouyinAuto-Boot" /SC ONLOGON …
    · 删除         → schtasks /Delete /TN <名字> /F
    · 程序内补跑   → due_now() 里带"错过补跑"策略：程序启动时发现今天该跑的时间已经过了、
                     而且今天还没跑过，就补跑一次并在日志里标出来。

为什么不直接在程序里 sleep 等时间？因为用户不一定一直开着软件 ——
交给任务计划程序，到点它会把程序拉起来（--run-schedule），这才叫"定时自动运行"。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

SCHEDULE_FILE = "data/schedule.json"
SCHEDULE_LOG_FILE = "data/schedule_log.jsonl"
TASK_PREFIX = "DouyinAuto-"
BOOT_TASK = "DouyinAuto-Boot"
BOOT_FLAG_FILE = "data/boot_autostart.json"

DAY_CN = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")


# ============================================================
#  数据
# ============================================================
@dataclass
class Schedule:
    """一条定时计划。"""

    name: str
    preset: str = ""                    # 要跑哪个预设（PresetStore 的名字/序号）
    start: str = "09:00"                # 每天几点开始 HH:MM
    stop: str = ""                      # 到点自动停止 HH:MM，空 = 不自动停
    days: list = field(default_factory=list)   # [0..6]，空 = 每天
    enabled: bool = True
    autostart_on_boot: bool = False
    created_at: str = field(default_factory=lambda: time.strftime("%Y-%m-%d %H:%M"))

    # ---------- 小工具 ----------
    def days_text(self) -> str:
        d = norm_days(self.days)
        if not d or len(d) == 7:
            return "每天"
        return "、".join(DAY_CN[i] for i in d)

    def summary(self) -> str:
        s = f"{self.name}：{self.start} 跑预设「{self.preset or '（没选）'}」"
        if self.stop:
            s += f"，{self.stop} 自动停止"
        s += f"｜{self.days_text()}｜{'启用' if self.enabled else '停用'}"
        if self.autostart_on_boot:
            s += "｜开机自启"
        return s

    def to_dict(self) -> dict:
        d = asdict(self)
        d["days_cn"] = self.days_text()
        d["summary"] = self.summary()
        return d


def norm_days(days) -> list[int]:
    """把 days 归一化成 [0..6]（空 = 每天；"daily" 也当每天）。"""
    if days is None:
        return []
    if isinstance(days, str):
        t = days.strip().lower()
        if t in ("", "daily", "everyday", "all", "每天", "天天"):
            return []
        parts = [p for p in t.replace("，", ",").split(",") if p.strip()]
    else:
        parts = list(days)
    out: list[int] = []
    for p in parts:
        try:
            i = int(p)
        except Exception:  # noqa: BLE001
            continue
        if 0 <= i <= 6 and i not in out:
            out.append(i)
    return sorted(out)


def parse_hm(text: str, default: str = "") -> str:
    """把 "9:00" / "9点" / "0900" 统一成 "09:00"；解析不出来返回 default。"""
    t = str(text or "").strip().replace("：", ":")
    if not t:
        return default
    t = t.replace("点", ":").replace("分", "").replace("时", ":")
    t = t.strip(" :")
    if ":" in t:
        hh, _, mm = t.partition(":")
    elif len(t) == 4 and t.isdigit():
        hh, mm = t[:2], t[2:]
    elif t.isdigit():
        hh, mm = t, "0"
    else:
        return default
    try:
        h, m = int(hh), int(mm or 0)
    except Exception:  # noqa: BLE001
        return default
    if not (0 <= h <= 23 and 0 <= m <= 59):
        return default
    return f"{h:02d}:{m:02d}"


def _hm_minutes(text: str) -> int | None:
    hm = parse_hm(text, "")
    if not hm:
        return None
    h, m = hm.split(":")
    return int(h) * 60 + int(m)


def in_window(sched: Schedule, now: datetime | None = None) -> bool:
    """当前时间是否落在 [start, stop] 里（没写 stop 就是 start 之后一直算在窗口里）。"""
    now = now or datetime.now()
    s = _hm_minutes(sched.start)
    if s is None:
        return False
    cur = now.hour * 60 + now.minute
    e = _hm_minutes(sched.stop)
    if e is None:
        return cur >= s
    if e >= s:
        return s <= cur <= e
    # 跨天（例如 23:00 → 06:00）
    return cur >= s or cur <= e


def weekday_ok(sched: Schedule, now: datetime | None = None) -> bool:
    now = now or datetime.now()
    d = norm_days(sched.days)
    return (not d) or (now.weekday() in d)


def schedule_log_path() -> Path:
    from .config import PROJECT_ROOT

    return PROJECT_ROOT / SCHEDULE_LOG_FILE


def log_event(action: str, sched: str = "", ok: bool = True, reason: str = "", task: str = "", extra: dict | None = None) -> dict:
    """往 data/schedule_log.jsonl 追加一条（成功/失败/原因都写清楚）。"""
    rec = {
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
        "schedule": sched,
        "action": action,
        "ok": bool(ok),
        "reason": reason,
        "task": task,
        "pid": os.getpid(),
    }
    if extra:
        rec.update(extra)
    path = schedule_log_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fp:
            fp.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001
        pass
    return rec


def read_log(limit: int = 20) -> list[dict]:
    """读最近 limit 条执行记录（新的在前）。"""
    path = schedule_log_path()
    out: list[dict] = []
    try:
        if path.exists():
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
            for ln in lines[-max(1, int(limit)):]:
                ln = ln.strip()
                if not ln:
                    continue
                try:
                    out.append(json.loads(ln))
                except Exception:  # noqa: BLE001
                    continue
    except Exception:  # noqa: BLE001
        pass
    return list(reversed(out))


# ============================================================
#  存取
# ============================================================
class ScheduleStore:
    """计划清单的读写（data/schedule.json）。"""

    def __init__(self, cfg, logger=None) -> None:
        self.cfg = cfg
        self.log = logger
        self.path: Path = cfg.abspath(SCHEDULE_FILE)

    # ---------- 读写 ----------
    def list(self) -> list[Schedule]:
        out: list[Schedule] = []
        try:
            if self.path.exists():
                data = json.loads(self.path.read_text(encoding="utf-8"))
                items = data.get("schedules") if isinstance(data, dict) else data
                for one in items or []:
                    if not isinstance(one, dict) or not str(one.get("name") or "").strip():
                        continue
                    out.append(
                        Schedule(
                            name=str(one.get("name")).strip(),
                            preset=str(one.get("preset") or "").strip(),
                            start=parse_hm(one.get("start"), "09:00"),
                            stop=parse_hm(one.get("stop"), ""),
                            days=norm_days(one.get("days")),
                            enabled=bool(one.get("enabled", True)),
                            autostart_on_boot=bool(one.get("autostart_on_boot")),
                            created_at=str(one.get("created_at") or ""),
                        )
                    )
        except Exception as exc:  # noqa: BLE001
            if self.log:
                self.log.debug("读取计划失败：%s", exc)
        return out

    def _write(self, items: list[Schedule]) -> bool:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            payload = {"schedules": [asdict(s) for s in items]}
            self.path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            return True
        except Exception as exc:  # noqa: BLE001
            if self.log:
                self.log.warning("保存计划失败：%s", exc)
            return False

    def save(self, sched: Schedule) -> tuple[bool, str]:
        """新增/覆盖一条计划（同名覆盖）。"""
        sched.name = str(sched.name or "").strip()
        if not sched.name:
            return False, "计划得有个名字"
        sched.start = parse_hm(sched.start, "")
        if not sched.start:
            return False, "开始时间不对，要写成 09:00 这样"
        sched.stop = parse_hm(sched.stop, "")
        sched.days = norm_days(sched.days)
        items = [s for s in self.list() if s.name != sched.name]
        items.append(sched)
        if not self._write(items):
            return False, "写入 data/schedule.json 失败（文件被占用？）"
        return True, f"已保存计划：{sched.summary()}"

    def get(self, key: str) -> Schedule | None:
        k = str(key or "").strip()
        if not k:
            return None
        items = self.list()
        if k.isdigit():
            idx = int(k)
            if 1 <= idx <= len(items):
                return items[idx - 1]
        for s in items:
            if s.name == k:
                return s
        for s in items:
            if k in s.name:
                return s
        return None

    def delete(self, key: str) -> tuple[bool, str]:
        s = self.get(key)
        if s is None:
            return False, f"没有这个计划：{key}"
        ok = self._write([x for x in self.list() if x.name != s.name])
        return (True, f"已删除计划「{s.name}」") if ok else (False, "删除失败")

    def set_enabled(self, key: str, enabled: bool) -> tuple[bool, str]:
        s = self.get(key)
        if s is None:
            return False, f"没有这个计划：{key}"
        s.enabled = bool(enabled)
        ok, msg = self.save(s)
        return (ok, f"{'已启用' if enabled else '已停用'}计划「{s.name}」") if ok else (False, msg)

    # ---------- 状态（跑过没有） ----------
    def _state_path(self) -> Path:
        return self.cfg.abspath("data/schedule_state.json")

    def state(self) -> dict:
        try:
            p = self._state_path()
            if p.exists():
                data = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
        except Exception:  # noqa: BLE001
            pass
        return {}

    def _save_state(self, data: dict) -> None:
        try:
            p = self._state_path()
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception as exc:  # noqa: BLE001
            if self.log:
                self.log.debug("保存计划状态失败：%s", exc)

    def mark_ran(self, name: str) -> None:
        """记下"这个计划今天已经跑过了"（补跑判断要用）。"""
        st = self.state()
        st[str(name)] = {"date": time.strftime("%Y-%m-%d"), "at": time.strftime("%Y-%m-%d %H:%M:%S")}
        self._save_state(st)

    def ran_today(self, name: str) -> bool:
        rec = self.state().get(str(name)) or {}
        return str(rec.get("date") or "") == time.strftime("%Y-%m-%d")

    # ---------- 该不该跑 / 该不该停 ----------
    def due_now(self, now: datetime | None = None) -> list[dict]:
        """当前该启动的计划（含"错过补跑"）。

        返回 [{"schedule": Schedule, "action": "start"|"catchup", "reason": str}]。
        规则：
          · 启用中 + 今天是计划里的星期 + 当前时间 >= start
          · 且这条今天还没跑过 → 启动
          · 当天首次发现"启动时间已经过去"，标 action=catchup（日志里会写"补跑"）
        """
        now = now or datetime.now()
        out: list[dict] = []
        today = now.strftime("%Y-%m-%d")
        for s in self.list():
            if not s.enabled or not weekday_ok(s, now):
                continue
            s_min = _hm_minutes(s.start)
            if s_min is None:
                continue
            cur = now.hour * 60 + now.minute
            if cur < s_min:
                continue
            rec = self.state().get(s.name) or {}
            if str(rec.get("date") or "") == today:
                continue
            missed = cur - s_min
            if missed <= 2:
                out.append({"schedule": s, "action": "start", "reason": f"到点启动（{s.start}）"})
            else:
                out.append(
                    {
                        "schedule": s,
                        "action": "catchup",
                        "reason": f"错过补跑（计划 {s.start}，现在 {now:%H:%M}，今天还没跑过）",
                    }
                )
        return out

    def should_stop(self, name: str, now: datetime | None = None) -> tuple[bool, str]:
        """计划是否到了结束时间（--run-schedule 跑着的时候用来定时停）。"""
        s = self.get(name)
        if s is None:
            return False, f"没有这个计划：{name}"
        if not s.stop:
            return False, f"计划「{s.name}」没设结束时间"
        now = now or datetime.now()
        e = _hm_minutes(s.stop)
        s_min = _hm_minutes(s.start) or 0
        cur = now.hour * 60 + now.minute
        if e is None:
            return False, "结束时间不对"
        if e >= s_min:
            return (cur >= e), (f"到结束时间 {s.stop} 了" if cur >= e else "")
        # 跨天：0 点之后才算结束
        return (cur <= e), (f"到结束时间 {s.stop} 了" if cur <= e else "")


# ============================================================
#  Windows 任务计划（schtasks）
# ============================================================
def _decode(data: bytes) -> str:
    """Windows 中文控制台是 GBK(cp936)，UTF-8 解不开就换本地编码 —— 不然失败原因会变成乱码。"""
    if not data:
        return ""
    for enc in ("utf-8", "mbcs", "gbk", "cp936", "latin-1"):
        try:
            return data.decode(enc)
        except Exception:  # noqa: BLE001
            continue
    return data.decode("utf-8", "replace")


def _run(cmd: list[str], timeout: int = 30) -> tuple[int, str]:
    """执行命令并合并输出（schtasks 的结果要写进日志，所以 stdout+stderr 都收）。"""
    try:
        proc = subprocess.run(  # noqa: S603
            cmd,
            capture_output=True,
            timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        out = (_decode(proc.stdout) + _decode(proc.stderr)).strip()
        return proc.returncode, out
    except FileNotFoundError:
        return 1, "找不到 schtasks 命令（这不是 Windows？）"
    except subprocess.TimeoutExpired:
        return 1, f"命令超时（{timeout} 秒）"
    except Exception as exc:  # noqa: BLE001
        return 1, f"命令执行失败：{exc}"


def _clean(text: str, limit: int = 300) -> str:
    return " ".join(str(text or "").split())[:limit]


def is_access_denied(text: str) -> bool:
    """schtasks 需要管理员权限；非管理员/受限环境会返回「拒绝访问」。"""
    t = str(text or "").lower()
    return ("access is denied" in t) or ("拒绝访问" in str(text or "")) or ("权限" in str(text or "") and "拒绝" in str(text or ""))


def admin_hint(text: str) -> str:
    """把"拒绝访问"翻译成用户能照着做的提示。"""
    if not is_access_denied(text):
        return ""
    return "（注册 Windows 任务计划需要管理员权限：请右键软件图标 →「以管理员身份运行」，再保存一次）"


def app_command(extra_args: list[str]) -> str:
    """拼出"到点要执行的命令行"：打包后用 exe，开发时用 python + 脚本。"""
    if getattr(sys, "frozen", False):
        exe = Path(sys.executable).resolve()
        parts = [f'"{exe}"'] + list(extra_args)
        return " ".join(parts)
    root = Path(__file__).resolve().parent.parent
    py = Path(sys.executable).resolve()
    entry = root / "app.py"
    parts = [f'"{py}"', f'"{entry}"'] + list(extra_args)
    return " ".join(parts)


def task_name(sched_name: str) -> str:
    return f"{TASK_PREFIX}{sched_name}"


def _schtasks(args: list[str], action: str, sched_name: str = "", task: str = "", logger=None, extra: dict | None = None) -> tuple[bool, str]:
    """跑一次 schtasks，并把「成功 / 失败 / 原因」写进 data/schedule_log.jsonl。"""
    code, out = _run(["schtasks"] + args)
    ok = code == 0
    reason = _clean(out) or ("成功" if ok else f"退出码 {code}")
    if not ok:
        reason += admin_hint(out)
    if logger:
        (logger.info if ok else logger.warning)("schtasks %s %s：%s", action, task or sched_name, reason)
    log_event(action, sched_name, ok, reason, task, extra)
    return ok, reason


def register_start(sched: Schedule, logger=None) -> tuple[bool, str]:
    """注册「到点自动运行」的 Windows 任务（每天 HH:MM 拉起程序跑这个计划）。"""
    tn = task_name(sched.name)
    cmd = app_command(["--run-schedule", sched.name])
    return _schtasks(
        ["/Create", "/TN", tn, "/TR", cmd, "/SC", "DAILY", "/ST", sched.start, "/F"],
        "register", sched.name, tn, logger, {"start": sched.start, "cmd": cmd},
    )


def unregister_start(sched_name: str, logger=None) -> tuple[bool, str]:
    tn = task_name(sched_name)
    return _schtasks(["/Delete", "/TN", tn, "/F"], "unregister", sched_name, tn, logger)


def register_boot(logger=None) -> tuple[bool, str]:
    """注册「开机自启」（登录时把程序拉起来）。"""
    cmd = app_command([])
    ok, reason = _schtasks(
        ["/Create", "/TN", BOOT_TASK, "/TR", cmd, "/SC", "ONLOGON", "/F"],
        "register_boot", "", BOOT_TASK, logger, {"cmd": cmd},
    )
    if ok:
        _set_boot_flag(True)
    return ok, reason


def unregister_boot(logger=None) -> tuple[bool, str]:
    ok, reason = _schtasks(["/Delete", "/TN", BOOT_TASK, "/F"], "unregister_boot", "", BOOT_TASK, logger)
    if ok:
        _set_boot_flag(False)
    return ok, reason


def _boot_flag_path() -> Path:
    from .config import PROJECT_ROOT

    return PROJECT_ROOT / BOOT_FLAG_FILE


def _set_boot_flag(on: bool) -> None:
    try:
        p = _boot_flag_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({"autostart": bool(on)}, ensure_ascii=False), encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass


def boot_flag() -> bool:
    try:
        p = _boot_flag_path()
        if p.exists():
            return bool(json.loads(p.read_text(encoding="utf-8")).get("autostart"))
    except Exception:  # noqa: BLE001
        pass
    return False


def query_tasks(pattern: str = f"{TASK_PREFIX}*") -> tuple[bool, str]:
    """查一下任务计划里有没有我们的任务（面板/诊断用）。"""
    code, out = _run(["schtasks", "/Query", "/TN", pattern])
    return code == 0, out


def sync_all(store: ScheduleStore, logger=None) -> list[str]:
    """把 data/schedule.json 同步到 Windows 任务计划（保存计划时调用）。

    · 启用的计划 → 注册/刷新 DouyinAuto-<名字>；停用的 → 删掉任务
    · 有任何一个计划勾了「开机自启」→ 建 DouyinAuto-Boot；一个都没有 → 删掉
    """
    msgs: list[str] = []
    items = store.list()
    want_boot = False
    for s in items:
        if s.enabled:
            ok, why = register_start(s, logger)
            msgs.append(f"{'✔' if ok else '✘'} 到点自动运行「{s.name}」({s.start})：{why}")
        else:
            ok, why = unregister_start(s.name, logger)
            # 没注册过的删不掉是正常的（任务不存在），不当失败
            msgs.append(f"{'✔' if ok else '·'} 计划「{s.name}」已停用：{why}")
        want_boot = want_boot or bool(s.autostart_on_boot)
    if want_boot:
        ok, why = register_boot(logger)
        msgs.append(f"{'✔' if ok else '✘'} 开机自启：{why}")
    elif boot_flag():
        ok, why = unregister_boot(logger)
        msgs.append(f"{'✔' if ok else '·'} 已关闭开机自启：{why}")
    return msgs


# ============================================================
#  自检：注册一个临时任务再删掉（给「⏰ 定时」面板的「🧪 测试注册」按钮用）
# ============================================================
TEST_TASK = f"{TASK_PREFIX}自检-临时任务"


def _test_register_script(logger=None) -> str:
    """生成"测试注册"用的 PowerShell 脚本，返回脚本路径。

    为什么要写成脚本文件：提权运行需要把引号层层转义，写成文件最稳。
    它做三件事：建一个临时任务 → 查一次 → 删掉，然后把过程写进同目录的 result.txt。
    """
    exe = sys.executable
    args = "--version"
    if not getattr(sys, "frozen", False):
        entry = Path(__file__).resolve().parent.parent / "app.py"
        args = f'"{entry}" --selftest'
    script = f"""$ErrorActionPreference = 'Continue'
$out = Join-Path $PSScriptRoot 'result.txt'
$log = New-Object System.Collections.Generic.List[string]
function Add($t) {{ $script:log.Add($t); Write-Host $t }}
$tn = 'DouyinAuto-SelfTest'
$exe = {_ps(exe)}
$a = {_ps(args)}
Add ("测试任务名: " + $tn)
$act = New-ScheduledTaskAction -Execute $exe -Argument $a
$trg = New-ScheduledTaskTrigger -At 23:59 -Daily
Register-ScheduledTask -TaskName $tn -Action $act -Trigger $trg -Force -ErrorAction SilentlyContinue | Out-Null
$r = Get-ScheduledTask -TaskName $tn -ErrorAction SilentlyContinue
if ($null -eq $r) {{
    Add 'REGISTER-FAILED'
}} else {{
    Add ('REGISTER-OK  状态=' + $r.State + '  执行=' + $r.Actions[0].Execute)
    $info = Get-ScheduledTaskInfo -TaskName $tn -ErrorAction SilentlyContinue
    if ($null -ne $info) {{ Add ('下次运行时间=' + $info.NextRunTime) }}
    Unregister-ScheduledTask -TaskName $tn -Confirm:$false -ErrorAction SilentlyContinue
    if ($null -eq (Get-ScheduledTask -TaskName $tn -ErrorAction SilentlyContinue)) {{ Add 'DELETE-OK' }} else {{ Add 'DELETE-FAILED' }}
}}
$log | Out-File -FilePath $out -Encoding utf8
"""
    path = _selfcheck_dir() / "douyin_sched_selftest.ps1"
    try:
        path.write_text(script, encoding="utf-8-sig")
    except Exception as exc:  # noqa: BLE001
        if logger:
            logger.debug("写自检脚本失败：%s", exc)
    return str(path)


def _selfcheck_dir() -> Path:
    """自检脚本/结果放哪：系统的 TEMP 不可写时（受限环境）就放项目里的 .tmp。"""
    from .config import PROJECT_ROOT

    for cand in (Path(os.environ.get("TEMP") or ""), PROJECT_ROOT / ".tmp"):
        try:
            if not str(cand):
                continue
            cand.mkdir(parents=True, exist_ok=True)
            probe = cand / "_w.tmp"
            probe.write_text("1", encoding="utf-8")
            probe.unlink()
            return cand
        except Exception:  # noqa: BLE001
            continue
    return PROJECT_ROOT


def _ps(text: str) -> str:
    """把一段文字变成 PowerShell 单引号字符串（内部的单引号翻倍）。"""
    return "'" + str(text).replace("'", "''") + "'"


def test_register(logger=None) -> tuple[bool, str, str]:
    """自检：注册一个临时任务再删掉，返回 (能不能注册, 给用户看的中文结论, 原始输出)。

    先直接试（软件是管理员权限时直接就成）；被拒绝访问时，用「以管理员身份运行」
    再试一次（会弹一次 UAC，用户点"是"即可）—— 这样用户不用靠猜。
    """
    ok, out = _schtasks(
        ["/Create", "/TN", TEST_TASK, "/TR", f'"{sys.executable}" --version',
         "/SC", "DAILY", "/ST", "23:59", "/F"],
        "test_register", "", TEST_TASK, logger,
    )
    if ok:
        _schtasks(["/Delete", "/TN", TEST_TASK, "/F"], "test_unregister", "", TEST_TASK, logger)
        return True, "✔ 可以直接注册 Windows 任务计划（刚建了一个临时任务又删掉了）", out

    if not is_access_denied(out):
        return False, f"✘ 注册失败：{_clean(out)}", out

    # 被拒绝访问 → 用「以管理员身份运行」再试一次（提权脚本写到同目录的 result.txt）
    script = _test_register_script(logger)
    path = script
    result_file = str(Path(script).parent / "result.txt")
    try:
        if os.path.exists(result_file):
            os.remove(result_file)
    except Exception:  # noqa: BLE001
        pass
    try:
        script = subprocess.run(  # noqa: S603
            ["powershell", "-NoProfile", "-Command",
             "try { $p = Start-Process powershell -Verb RunAs -Wait -PassThru -ArgumentList "
             f"'-NoProfile','-ExecutionPolicy','Bypass','-File','\"{path}\"'; "
             "'ELEVATE-OK pid=' + $p.Id } catch { 'ELEVATE-FAILED ' + $_.Exception.Message }"],
            capture_output=True, timeout=180,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        elev = _clean(_decode(script.stdout) + _decode(script.stderr), 200)
    except subprocess.TimeoutExpired:
        return False, "✘ 提权超时（UAC 窗口没点？）—— 请关掉软件，右键「以管理员身份运行」后再点一次「🧪 测试注册」", _clean(out, 200)
    except Exception as exc:  # noqa: BLE001
        return False, f"✘ 提权失败：{exc}", _clean(out, 200)

    text = ""
    try:
        text = Path(result_file).read_text(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        pass
    log_event("test_register", "", "REGISTER-OK" in text, _clean(text or elev, 300), TEST_TASK)
    if "REGISTER-OK" in text:
        return True, "✔ 注册没问题（提权后成功建了临时任务并已删除）", text
    return False, (
        "✘ 自动提权也没成功，请手动来一次：关掉软件 → 右键图标「以管理员身份运行」"
        f"→ 再点「🧪 测试注册」。\n原始信息：{_clean(text or elev or out, 200)}"
    ), (text or elev)


# ============================================================
#  执行
# ============================================================
def make_manager(cfg, logger, store, targets, run_cfg=None):
    """建一个可以马上 start_batch 的管理器（桌面端/命令行共用）。"""
    from .control import RunManager

    mgr = RunManager(run_cfg or cfg, logger, store, targets=targets)
    return mgr


def run_schedule(name: str, cfg=None, logger=None, wait: bool = True) -> tuple[bool, str]:
    """跑一条计划（`app.py --run-schedule <名字>` 和智能体 run_now 都走这里）。

    · 程序没在运行 → 说明是"错过"，记一条日志
    · 当前时间不在 [start, stop] 里 → 记一条"错过：程序未运行"并返回
    · 在窗口里 → 用 PresetStore.run 跑预设；带 stop 时间的话到点自动停止；
      跑完把"今天已跑过"写进 data/schedule_state.json（防止重复补跑）
    """
    from .accounts_store import AccountStore
    from .config import Config
    from .logger import setup_logging
    from .presets_store import PresetStore
    from .targets_store import TargetStore

    cfg = cfg or Config.load()
    logger = logger or setup_logging(cfg.logging.level, cfg.log_dir)
    store = AccountStore(cfg, logger)
    targets = TargetStore(cfg, logger)
    schedules = ScheduleStore(cfg, logger)
    presets = PresetStore(cfg, logger)

    sched = schedules.get(name)
    if sched is None:
        msg = f"没有这个计划：{name}"
        logger.error(msg)
        log_event("run", str(name), False, msg)
        return False, msg
    if not sched.preset:
        msg = f"计划「{sched.name}」没有指定预设"
        logger.error(msg)
        log_event("run", sched.name, False, msg)
        return False, msg
    if not presets.get(sched.preset):
        msg = f"计划「{sched.name}」里的预设「{sched.preset}」不存在"
        logger.error(msg)
        log_event("run", sched.name, False, msg)
        return False, msg

    now = datetime.now()
    if not weekday_ok(sched, now) or not in_window(sched, now):
        why = "电脑没开机/程序没运行 → 错过" if not in_window(sched, now) else "今天不在计划里的星期"
        msg = f"计划「{sched.name}」当前不在运行时段（{sched.start}~{sched.stop or '不限'}，现在 {now:%H:%M}）：{why}"
        logger.warning("⏰ %s", msg)
        log_event("missed", sched.name, False, why, task_name(sched.name), {"start": sched.start, "stop": sched.stop})
        return False, msg

    catchup = now.hour * 60 + now.minute - (_hm_minutes(sched.start) or 0) > 2
    logger.info("=" * 62)
    logger.info(
        "⏰ 定时启动：计划「%s」→ 预设「%s」%s",
        sched.name,
        sched.preset,
        f"（{sched.start} 那一次错过了，现在补跑）" if catchup else "",
    )
    logger.info("=" * 62)
    log_event("run", sched.name, True, "开始执行" + ("（错过补跑）" if catchup else ""), task_name(sched.name))

    manager = make_manager(cfg, logger, store, targets)
    ok, msg = presets.run(sched.preset, manager, store, targets, logger)
    if not ok:
        logger.error("计划「%s」启动失败：%s", sched.name, msg)
        log_event("run", sched.name, False, f"启动失败：{msg}")
        return False, msg

    schedules.mark_ran(sched.name)   # 记下今天跑过了（避免重复补跑）

    if not wait:
        return True, msg

    # 等在跑的任务结束（同时盯着 stop 时间）
    stop_deadline = None
    if sched.stop:
        e = _hm_minutes(sched.stop)
        s_min = _hm_minutes(sched.start) or 0
        if e is not None:
            base = now.replace(second=0, microsecond=0)
            if e >= s_min:
                stop_deadline = base.replace(hour=e // 60, minute=e % 60)
            else:  # 跨天：结束时间在明天
                stop_deadline = (base + timedelta(days=1)).replace(hour=e // 60, minute=e % 60)
    stopped_by_clock = False
    while True:
        time.sleep(2)
        if not manager.state.running:
            break
        if stop_deadline is not None and datetime.now() >= stop_deadline:
            manager.stop()
            stopped_by_clock = True
            logger.warning("⏰ 到结束时间 %s，已按计划停止运行", sched.stop)
            log_event("auto_stop", sched.name, True, f"到结束时间 {sched.stop} 自动停止")
            break
        # 用户在界面上点了「停止运行」也认（state.running 会变 False）

    result = manager.state.result or ""
    message = manager.state.message or ""
    logger.info(
        "⏰ 计划「%s」结束：%s %s%s",
        sched.name,
        result or "完成",
        message,
        "（到点自动停止）" if stopped_by_clock else "",
    )
    log_event("finish", sched.name, result in ("ok", "", "stopped"), f"{result} {message}".strip())
    if result == "error":
        return False, message or "运行出错"
    return True, message or "完成"


def run_due(wait: bool = False, logger=None, cfg=None) -> list[str]:
    """把当前所有"该启动"的计划都跑一遍（含错过补跑）；返回说明文字。"""
    from .config import Config
    from .logger import setup_logging

    cfg = cfg or Config.load()
    logger = logger or setup_logging(cfg.logging.level, cfg.log_dir)
    schedules = ScheduleStore(cfg, logger)
    msgs: list[str] = []
    for item in schedules.due_now():
        s: Schedule = item["schedule"]
        if item["action"] == "catchup":
            logger.warning("⏰ 错过补跑：%s", item["reason"])
            log_event("catchup", s.name, True, item["reason"], task_name(s.name))
        ok, msg = run_schedule(s.name, cfg=cfg, logger=logger, wait=wait)
        msgs.append(f"{'✔' if ok else '✘'} {s.name}：{msg}")
    return msgs


def run_due_in_background(cfg, logger) -> None:
    """界面启动时用它：后台线程里检查有没有"该跑/要补跑"的计划（不卡界面）。"""
    import threading

    def work():
        try:
            msgs = run_due(wait=False, logger=logger, cfg=cfg)
            for m in msgs:
                logger.info("⏰ 启动检查：%s", m)
        except Exception as exc:  # noqa: BLE001
            logger.warning("启动检查定时计划失败：%s", exc)

    threading.Thread(target=work, name="douyin-schedule-boot", daemon=True).start()


def run_boot_autostart(cfg, logger) -> None:
    """开机自启被触发时：按计划把该跑的跑了（只处理"当前在窗口里"的计划）。"""
    run_due_in_background(cfg, logger)


def cli_main(argv: list[str] | None = None) -> int:
    """命令行入口，给 .bat / 诊断用。

    python -m douyin_auto.scheduler list        看计划
    python -m douyin_auto.scheduler due         只看现在该跑哪些
    python -m douyin_auto.scheduler sync        把计划同步到 Windows 任务计划
    python -m douyin_auto.scheduler run <名字>  立刻跑一条计划
    python -m douyin_auto.scheduler log         看最近执行记录
    """
    argv = list(sys.argv[1:] if argv is None else argv)
    from .config import Config
    from .logger import setup_logging

    cfg = Config.load()
    logger = setup_logging(cfg.logging.level, cfg.log_dir)
    store = ScheduleStore(cfg, logger)
    act = (argv[0] if argv else "list").strip().lower()

    if act in ("list", "ls"):
        items = store.list()
        print(f"data/schedule.json（{len(items)} 条）：")
        for i, s in enumerate(items, 1):
            print(f"  {i}. {s.summary()}")
        return 0
    if act == "due":
        due = store.due_now()
        print(f"现在该启动 {len(due)} 条：")
        for d in due:
            print(f"  · {d['schedule'].name} → {d['reason']}")
        return 0
    if act == "sync":
        for m in sync_all(store, logger):
            print(" ", m)
        return 0
    if act in ("run", "run-now") and len(argv) > 1:
        ok, msg = run_schedule(argv[1], cfg=cfg, logger=logger, wait=True)
        print(("✔ " if ok else "✘ ") + msg)
        return 0 if ok else 1
    if act in ("due-run", "run-due"):
        for m in run_due(wait=False, logger=logger, cfg=cfg):
            print(" ", m)
        return 0
    if act == "log":
        for rec in read_log(20):
            flag = "✔" if rec.get("ok") else "✘"
            print(f"  {flag} [{rec.get('ts')}] {rec.get('action')} {rec.get('schedule') or ''} {rec.get('reason') or ''}")
        return 0
    print(__doc__)
    return 1


if __name__ == "__main__":
    raise SystemExit(cli_main())
