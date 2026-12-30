"""DeepSeek API 客户端（函数调用 / function calling）。

刻意只用标准库 urllib，不引入 requests —— 保持"零新增依赖"，
`setup.ps1` 和 `run.bat` 都不用改。

API Key 的查找顺序：
    1) 环境变量 DEEPSEEK_API_KEY
    2) config.yaml 里的 deepseek.api_key
    3) data/deepseek.json（网页上「设置」填的会存这里）
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path


class DeepSeekError(Exception):
    """调用 DeepSeek 失败（网络、鉴权、额度等都走这里，消息面向用户）。"""


@dataclass
class ChatResult:
    content: str = ""
    tool_calls: list[dict] = field(default_factory=list)
    finish_reason: str = ""
    raw: dict = field(default_factory=dict)


def key_file(cfg) -> Path:
    return cfg.abspath("data/deepseek.json")


def resolve_api_key(cfg) -> str:
    key = (os.environ.get("DEEPSEEK_API_KEY") or "").strip()
    if key:
        return key
    key = (getattr(cfg.deepseek, "api_key", "") or "").strip()
    if key:
        return key
    f = key_file(cfg)
    if f.exists():
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
            return (data.get("api_key") or "").strip()
        except Exception:  # noqa: BLE001
            return ""
    return ""


def save_api_key(cfg, api_key: str, model: str = "") -> None:
    f = key_file(cfg)
    f.parent.mkdir(parents=True, exist_ok=True)
    data: dict = {}
    if f.exists():
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            data = {}
    if api_key:
        data["api_key"] = api_key.strip()
    if model:
        data["model"] = model.strip()
    f.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def key_source(cfg) -> str:
    """告诉用户 key 是从哪儿来的（便于排查）。"""
    if (os.environ.get("DEEPSEEK_API_KEY") or "").strip():
        return "环境变量 DEEPSEEK_API_KEY"
    if (getattr(cfg.deepseek, "api_key", "") or "").strip():
        return "config.yaml 的 deepseek.api_key"
    if key_file(cfg).exists():
        return "data/deepseek.json（网页设置里填的）"
    return ""


class DeepSeekClient:
    def __init__(self, cfg, logger=None):
        self.cfg = cfg
        self.log = logger
        self.base_url = (getattr(cfg.deepseek, "base_url", "") or "https://api.deepseek.com").rstrip("/")
        self.model = (getattr(cfg.deepseek, "model", "") or "deepseek-chat").strip()
        self.max_steps = int(getattr(cfg.deepseek, "max_steps", 8) or 8)
        self.temperature = float(getattr(cfg.deepseek, "temperature", 0.3) or 0.3)
        self.api_key = resolve_api_key(cfg)

    @property
    def ready(self) -> bool:
        return bool(self.api_key)

    def _post(self, path: str, payload: dict, timeout: int = 120) -> dict:
        if not self.api_key:
            raise DeepSeekError(
                "还没有配置 DeepSeek API Key。请在网页右上角点「设置」填一个，"
                "或设置环境变量 DEEPSEEK_API_KEY。"
            )
        url = f"{self.base_url}{path}"
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=body,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.api_key}",
                "Accept": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", errors="replace")[:400]
            except Exception:  # noqa: BLE001
                pass
            hint = ""
            if exc.code == 401:
                hint = "（API Key 不对或已失效）"
            elif exc.code == 402:
                hint = "（账户余额不足）"
            elif exc.code == 429:
                hint = "（请求太频繁，稍后再试）"
            raise DeepSeekError(f"DeepSeek 返回 {exc.code}{hint}：{detail}") from exc
        except urllib.error.URLError as exc:
            raise DeepSeekError(f"连不上 DeepSeek（{exc.reason}）：请检查网络，或看 base_url 是否正确") from exc
        except Exception as exc:  # noqa: BLE001
            raise DeepSeekError(f"调用 DeepSeek 出错：{exc}") from exc

    def chat(self, messages: list[dict], tools: list[dict] | None = None, timeout: int = 180) -> ChatResult:
        payload: dict = {
            "model": self.model,
            "messages": messages,
            "temperature": self.temperature,
            "stream": False,
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"

        data = self._post("/chat/completions", payload, timeout=timeout)
        choices = data.get("choices") or []
        if not choices:
            raise DeepSeekError(f"DeepSeek 没有返回结果：{json.dumps(data, ensure_ascii=False)[:300]}")
        msg = choices[0].get("message") or {}
        return ChatResult(
            content=(msg.get("content") or "").strip(),
            tool_calls=msg.get("tool_calls") or [],
            finish_reason=choices[0].get("finish_reason") or "",
            raw=data,
        )
