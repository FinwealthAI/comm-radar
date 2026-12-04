"""Client LLM chạy trên máy riêng: Ollama (/api/chat, `format` = JSON Schema) hoặc server tương thích OpenAI
(/v1/chat/completions, `response_format` json_schema — llama.cpp server, vLLM, LM Studio). Không có nhà cung cấp cloud."""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from typing import Any

import httpx

from .config import ConfigError, Settings, is_private_endpoint


class LLMError(RuntimeError):
    """LLM chạy nhưng trả kết quả dùng không được (sai JSON, sai định dạng) — tính vào số lần thử của tin."""


class LLMUnavailable(LLMError):
    """Không gọi được LLM (tắt máy, đang khởi động, timeout, HTTP 5xx) — KHÔNG tính vào số lần thử; engine lùi lại."""


@dataclass
class LLMResult:
    data: dict[str, Any]
    raw: str
    prompt_tokens: int
    completion_tokens: int
    duration_ms: int


class LocalLLM:
    def __init__(self, settings: Settings, client: httpx.AsyncClient | None = None) -> None:
        if not is_private_endpoint(settings.llm_base_url):  # chặn lần nữa ngay tại chỗ gửi
            raise ConfigError("LLM_BASE_URL phải là máy riêng/LAN/Tailscale")
        self.settings = settings
        self.model = settings.llm_model
        headers = {"Authorization": f"Bearer {settings.llm_api_key}"} if settings.llm_api_key else {}
        self._client = client or httpx.AsyncClient(
            base_url=settings.llm_base_url, timeout=settings.llm_timeout_s, headers=headers, trust_env=False,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def ping(self) -> bool:
        path = "/api/tags" if self.settings.llm_api == "ollama" else "/v1/models"
        try:
            resp = await self._client.get(path, timeout=5)
            return resp.status_code == 200
        except httpx.HTTPError:
            return False

    async def chat_json(self, system: str, user: str, schema: dict[str, Any]) -> LLMResult:
        if not self.model:
            raise LLMError("Chưa đặt LLM_MODEL")
        messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
        try:
            return await self._call(messages, schema)
        except _BadJSON as exc:
            # thử lại MỘT lần, nhắc chỉ trả JSON
            messages += [
                {"role": "assistant", "content": exc.raw[:2000]},
                {"role": "user", "content": "Câu trả lời trên không phải JSON hợp lệ. Chỉ trả về JSON đúng lược đồ."},
            ]
            try:
                return await self._call(messages, schema)
            except _BadJSON as exc2:
                raise LLMError(f"LLM trả JSON không hợp lệ: {exc2.raw[:200]!r}") from exc2

    async def _call(self, messages: list[dict[str, str]], schema: dict[str, Any]) -> LLMResult:
        started = time.monotonic()
        try:
            if self.settings.llm_api == "ollama":
                resp = await self._client.post("/api/chat", json={
                    "model": self.model,
                    "messages": messages,
                    "stream": False,
                    "format": schema,
                    "options": {"temperature": 0, "num_ctx": self.settings.llm_num_ctx},
                    "keep_alive": "30m",
                })
            else:
                resp = await self._client.post("/v1/chat/completions", json={
                    "model": self.model,
                    "messages": messages,
                    "temperature": 0,
                    "reasoning_effort": "none",
                    "response_format": {"type": "json_schema", "json_schema": {"name": "extraction", "schema": schema}},
                })
        except httpx.HTTPError as exc:
            raise LLMUnavailable(f"Không gọi được LLM tại {self.settings.llm_base_url}: {exc!r}") from exc
        if resp.status_code >= 500 or resp.status_code in (408, 429):
            raise LLMUnavailable(f"LLM trả HTTP {resp.status_code}: {resp.text[:300]}")
        if resp.status_code != 200:
            raise LLMError(f"LLM trả HTTP {resp.status_code}: {resp.text[:300]}")
        try:
            body = resp.json()
            if self.settings.llm_api == "ollama":
                raw = body["message"]["content"]
                prompt_tokens, completion_tokens = body.get("prompt_eval_count"), body.get("eval_count")
            else:
                raw = body["choices"][0]["message"]["content"]
                usage = body.get("usage") or {}
                prompt_tokens, completion_tokens = usage.get("prompt_tokens"), usage.get("completion_tokens")
            if not isinstance(raw, str):
                raise TypeError(type(raw).__name__)
        except (ValueError, TypeError, KeyError, IndexError, AttributeError) as exc:
            # proxy trả trang lỗi HTML với 200, phản hồi đứt giữa chừng, {"choices": [null]}…
            raise LLMError(f"Phản hồi LLM sai định dạng: {resp.text[:200]!r}") from exc
        data = _parse_json(raw)
        if data is None or any(key not in data for key in schema.get("required", [])):
            raise _BadJSON(raw)  # thiếu khoá bắt buộc (server không ép lược đồ) → cho thử lại một lần
        return LLMResult(data=data, raw=raw, prompt_tokens=_as_int(prompt_tokens),
                         completion_tokens=_as_int(completion_tokens),
                         duration_ms=int((time.monotonic() - started) * 1000))


def _as_int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


class _BadJSON(Exception):
    def __init__(self, raw: str) -> None:
        super().__init__("bad json")
        self.raw = raw


_THINK = re.compile(r"^\s*(?:<think>)?.*?</think>\s*", re.S)
_FENCE = re.compile(r"^```[a-zA-Z]*\s*\n?(.*?)\n?```\s*$", re.S)


def _strip_fences(raw: str) -> str:
    raw = raw.strip()
    # model suy nghĩ (Qwen3, DeepSeek-R1) trả "<think>…</think>" TRƯỚC JSON — bỏ ở đầu chuỗi, rồi mới bóc ```json
    if not raw.startswith(("{", "```")) and "</think>" in raw:
        raw = _THINK.sub("", raw, count=1)
    match = _FENCE.match(raw.strip())
    return (match[1] if match else raw).strip()


def _parse_json(raw: str) -> dict[str, Any] | None:
    text = _strip_fences(raw)
    for candidate in (text, text[text.find("{"): text.rfind("}") + 1] if "{" in text else ""):
        if not candidate:
            continue
        try:
            data = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict):
            return data
    return None
