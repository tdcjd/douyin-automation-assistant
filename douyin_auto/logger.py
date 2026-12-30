"""日志：同时输出到控制台和 logs/ 下的文件。"""

from __future__ import annotations

import logging
import sys
from datetime import datetime
from pathlib import Path

_LOGGER_NAME = "douyin_auto"
_configured = False


def _force_utf8_console() -> None:
    """Windows 控制台默认 GBK，中文和表情会炸，这里强制成 UTF-8。"""
    for stream_name in ("stdout", "stderr"):
        stream = getattr(sys, stream_name, None)
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except Exception:  # noqa: BLE001 - 控制台不支持就算了
                pass


def setup_logging(level: str = "INFO", log_dir: str | Path | None = None) -> logging.Logger:
    global _configured

    logger = logging.getLogger(_LOGGER_NAME)
    if _configured:
        return logger

    _force_utf8_console()
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    fmt = logging.Formatter(
        fmt="%(asctime)s | %(levelname)-7s | %(message)s",
        datefmt="%H:%M:%S",
    )

    console = logging.StreamHandler(stream=sys.stdout)
    console.setLevel(getattr(logging, str(level).upper(), logging.INFO))
    console.setFormatter(fmt)
    logger.addHandler(console)

    if log_dir is not None:
        try:
            d = Path(log_dir)
            d.mkdir(parents=True, exist_ok=True)
            logfile = d / f"run-{datetime.now():%Y%m%d-%H%M%S}.log"
            fh = logging.FileHandler(logfile, encoding="utf-8")
            fh.setLevel(logging.DEBUG)
            fh.setFormatter(fmt)
            logger.addHandler(fh)
            logger.debug("日志文件: %s", logfile)
        except Exception as exc:  # noqa: BLE001 - 写不了日志文件不该中断任务
            logger.warning("无法创建日志文件: %s", exc)

    _configured = True
    return logger


def get_logger() -> logging.Logger:
    return logging.getLogger(_LOGGER_NAME)
