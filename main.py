"""抖音自动化助手 · 入口。

在 VSCode 里直接按 F5（或点右上角 ▶）就能跑这个文件；
也可以在终端里执行：
    python main.py                 # 正常执行
    python main.py --dry-run       # 只检测不操作（第一次建议这样跑）
    python main.py --doctor        # 环境自检
    python main.py --probe         # 页面探针（只读，排查选择器失效）
"""

from __future__ import annotations

import sys
from pathlib import Path

# 让脚本无论从哪个目录启动都能 import 到 douyin_auto
sys.path.insert(0, str(Path(__file__).resolve().parent))

from douyin_auto.cli import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
