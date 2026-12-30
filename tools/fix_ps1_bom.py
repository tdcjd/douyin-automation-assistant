"""把 .ps1 统一保存成「UTF-8 带 BOM」。

为什么必须这样：Windows PowerShell 5.1 读**没有 BOM** 的 .ps1 时会按系统 ANSI
代码页（中文机器上是 GBK）解码 → 里面的中文注释变乱码，连正则里的引号都会被
"吃掉"，报 “The string is missing the terminator”。所以 .ps1 一律 UTF-8+BOM。

用法：
    .venv\\Scripts\\python.exe tools\\fix_ps1_bom.py            # 修默认的几个脚本
    .venv\\Scripts\\python.exe tools\\fix_ps1_bom.py a.ps1 b.ps1
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT = ["build_exe.ps1", "run.ps1", "setup.ps1", "make-shortcut.ps1", "tools/_t9_make_fake_install.ps1"]
BOM = b"\xef\xbb\xbf"


def fix(path: Path) -> str:
    if not path.exists():
        return f"跳过（不存在）：{path}"
    raw = path.read_bytes()
    changed = False
    if raw.startswith(BOM):
        text = raw[len(BOM):].decode("utf-8")
    else:
        # 先按 UTF-8 解；解不了说明原本就是 GBK，那就按 GBK 解再转 UTF-8
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            text = raw.decode("gbk", "replace")
        changed = True
    body = text.replace("\r\n", "\n").replace("\n", "\r\n").encode("utf-8")
    if not changed and raw == BOM + body:
        return f"已经带 BOM，未改动：{path}"
    path.write_bytes(BOM + body)
    return f"已写入 UTF-8+BOM：{path}（{len(body)} 字节）"


def main() -> int:
    names = sys.argv[1:] or DEFAULT
    for name in names:
        p = Path(name)
        if not p.is_absolute():
            p = ROOT / name
        print(fix(p))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
