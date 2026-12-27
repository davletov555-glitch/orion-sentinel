from __future__ import annotations

import asyncio
import json
import re
import uuid
from abc import ABC, abstractmethod
from typing import Any, AsyncIterator

import httpx

from config import Settings
from security import redact_text


MODELS = {
    "mistral": ["mistral-large-latest", "codestral-latest", "mistral-small-latest"],
    "gemini": ["gemini-2.5-pro", "gemini-2.5-flash"],
}


class ProviderError(RuntimeError):
    def __init__(self, provider: str, message: str, status_code: int | None = None):
        super().__init__(message)
        self.provider = provider
        self.status_code = status_code


def text_content(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(part.get("text", "") if isinstance(part, dict) else str(part) for part in content)
    return "" if content is None else str(content)


def parse_arguments(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    try:
        parsed = json.loads(value or "{}")
        return parsed if isinstance(parsed, dict) else {"value": parsed}
    except (TypeError, json.JSONDecodeError):
        return {"raw": str(value)}


class LLMProvider(ABC):
    name: str

    def __init__(self, api_key: str, timeout: float = 90):
        self.api_key = api_key
        self.timeout = timeout

    @abstractmethod
    async def stream(self, model: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> AsyncIterator[dict[str, Any]]:
        yield {}

    @abstractmethod
    async def check(self) -> dict[str, Any]:
        raise NotImplementedError

    def configured(self) -> bool:
        return bool(self.api_key)

    def error(self, response: httpx.Response) -> ProviderError:
        try:
            body = response.json()
            detail = body.get("message") or body.get("error") or body
            if isinstance(detail, dict):
                detail = detail.get("message") or detail.get("status") or json.dumps(detail)
        except (ValueError, json.JSONDecodeError):
            detail = response.text[:500]
        detail = redact_text(str(detail))[:800]
        if response.status_code in {401, 403}:
            hint = "Check that the API key is valid and has access to this API"
            if self.name == "gemini":
                hint += "; Google AI Studio keys usually start with AIza"
            detail = f"{hint}: {detail}"
        return ProviderError(self.name, f"HTTP {response.status_code}: {detail}", response.status_code)


class MistralProvider(LLMProvider):
    name = "mistral"
    url = "https://api.mistral.ai/v1/chat/completions"

    def headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}

    def convert_messages(self, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        converted = []
        for message in messages:
            role = message["role"]
            item: dict[str, Any] = {"role": role, "content": text_content(message.get("content"))}
            if role == "assistant" and message.get("tool_calls"):
                item["tool_calls"] = [
                    {
                        "id": call["id"],
                        "type": "function",
                        "function": {"name": call["name"], "arguments": json.dumps(call.get("arguments", {}), ensure_ascii=False)},
                    }
                    for call in message["tool_calls"]
                ]
            if role == "tool":
                item["tool_call_id"] = message["tool_call_id"]
                item["name"] = message.get("name", "")
            converted.append(item)
        return converted

    def convert_tools(self, tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [{"type": "function", "function": tool} for tool in tools]

    async def check(self) -> dict[str, Any]:
        if not self.configured():
            return {"provider": self.name, "status": "NOT_CONFIGURED", "detail": "MISTRAL_API_KEY is empty"}
        payload = {
            "model": "mistral-small-latest",
            "messages": [{"role": "user", "content": "Reply with OK"}],
            "max_tokens": 1,
            "stream": False,
        }
        try:
            async with httpx.AsyncClient(timeout=20) as client:
                response = await client.post(self.url, headers=self.headers(), json=payload)
            if response.status_code >= 400:
                raise self.error(response)
            return {"provider": self.name, "status": "OK", "detail": "API key accepted"}
        except ProviderError as exc:
            return {"provider": self.name, "status": "ERROR", "detail": str(exc), "http_status": exc.status_code}
        except httpx.HTTPError as exc:
            return {"provider": self.name, "status": "ERROR", "detail": f"Network error: {type(exc).__name__}"}

    async def stream(self, model: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> AsyncIterator[dict[str, Any]]:
        payload = {
            "model": model,
            "messages": self.convert_messages(messages),
            "stream": True,
        }
        if tools:
            payload["tools"] = self.convert_tools(tools)
            payload["tool_choice"] = "auto"
        calls: dict[int, dict[str, Any]] = {}
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                async with client.stream("POST", self.url, headers=self.headers(), json=payload) as response:
                    if response.status_code >= 400:
                        await response.aread()
                        raise self.error(response)
                    async for line in response.aiter_lines():
                        if not line.startswith("data:"):
                            continue
                        data = line[5:].strip()
                        if data == "[DONE]":
                            break
                        chunk = json.loads(data)
                        choice = chunk.get("choices", [{}])[0]
                        delta = choice.get("delta") or {}
                        text = text_content(delta.get("content"))
                        if text:
                            yield {"type": "delta", "text": text}
                        for fragment in delta.get("tool_calls") or []:
                            index = int(fragment.get("index", 0))
                            call = calls.setdefault(index, {"id": "", "name": "", "arguments": ""})
                            call["id"] = fragment.get("id") or call["id"]
                            function = fragment.get("function") or {}
                            call["name"] = function.get("name") or call["name"]
                            call["arguments"] += function.get("arguments") or ""
                        if choice.get("finish_reason"):
                            for index in sorted(calls):
                                call = calls[index]
                                yield {
                                    "type": "tool_call",
                                    "call": {
                                        "id": call["id"] or f"call_{uuid.uuid4().hex}",
                                        "name": call["name"],
                                        "arguments": parse_arguments(call["arguments"]),
                                    },
                                }
                            yield {"type": "done", "finish_reason": choice["finish_reason"]}
                            return
        except ProviderError:
            raise
        except (httpx.HTTPError, json.JSONDecodeError) as exc:
            raise ProviderError(self.name, f"Mistral stream failed: {type(exc).__name__}") from exc
        for index in sorted(calls):
            call = calls[index]
            yield {"type": "tool_call", "call": {"id": call["id"] or f"call_{uuid.uuid4().hex}", "name": call["name"], "arguments": parse_arguments(call["arguments"])}}
        yield {"type": "done", "finish_reason": "stop"}


class GeminiProvider(LLMProvider):
    name = "gemini"
    base_url = "https://generativelanguage.googleapis.com/v1beta/models"

    def headers(self) -> dict[str, str]:
        return {"x-goog-api-key": self.api_key, "Content-Type": "application/json"}

    def convert(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> dict[str, Any]:
        system = "\n".join(text_content(m.get("content")) for m in messages if m["role"] == "system")
        contents = []
        for message in messages:
            role = message["role"]
            if role == "system":
                continue
            text = text_content(message.get("content"))
            if role == "assistant":
                parts = [{"text": text}] if text else []
                for call in message.get("tool_calls") or []:
                    function_call = {"name": call["name"], "args": call.get("arguments", {})}
                    if call.get("id"):
                        function_call["id"] = call["id"]
                    parts.append({"functionCall": function_call})
                contents.append({"role": "model", "parts": parts})
            elif role == "tool":
                response: dict[str, Any] = {"name": message.get("name", ""), "response": {"result": text}}
                if message.get("tool_call_id"):
                    response["id"] = message["tool_call_id"]
                contents.append({"role": "user", "parts": [{"functionResponse": response}]})
            else:
                contents.append({"role": "user", "parts": [{"text": text}]})
        payload: dict[str, Any] = {"contents": contents}
        if system:
            payload["systemInstruction"] = {"parts": [{"text": system}]}
        if tools:
            payload["tools"] = [{"functionDeclarations": tools}]
        return payload

    async def check(self) -> dict[str, Any]:
        if not self.configured():
            return {"provider": self.name, "status": "NOT_CONFIGURED", "detail": "GEMINI_API_KEY is empty"}
        payload = {"contents": [{"role": "user", "parts": [{"text": "Reply with OK"}]}], "generationConfig": {"maxOutputTokens": 1}}
        try:
            async with httpx.AsyncClient(timeout=20) as client:
                response = await client.post(f"{self.base_url}/gemini-2.5-flash:generateContent", headers=self.headers(), json=payload)
            if response.status_code >= 400:
                raise self.error(response)
            detail = "API key accepted"
            if not self.api_key.startswith("AIza"):
                detail += "; if authorization fails, use an AI Studio key in AIza... format"
            return {"provider": self.name, "status": "OK", "detail": detail}
        except ProviderError as exc:
            return {"provider": self.name, "status": "ERROR", "detail": str(exc), "http_status": exc.status_code}
        except httpx.HTTPError as exc:
            return {"provider": self.name, "status": "ERROR", "detail": f"Network error: {type(exc).__name__}"}

    async def stream(self, model: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> AsyncIterator[dict[str, Any]]:
        payload = self.convert(messages, tools)
        url = f"{self.base_url}/{model}:streamGenerateContent?alt=sse"
        seen_calls: set[str] = set()
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                async with client.stream("POST", url, headers=self.headers(), json=payload) as response:
                    if response.status_code >= 400:
                        await response.aread()
                        raise self.error(response)
                    async for line in response.aiter_lines():
                        if not line.startswith("data:"):
                            continue
                        chunk = json.loads(line[5:].strip())
                        if chunk.get("promptFeedback", {}).get("blockReason"):
                            raise ProviderError(self.name, f"Request blocked: {chunk['promptFeedback']['blockReason']}")
                        for candidate in chunk.get("candidates") or []:
                            for part in (candidate.get("content") or {}).get("parts") or []:
                                if part.get("text"):
                                    yield {"type": "delta", "text": part["text"]}
                                call = part.get("functionCall")
                                if call:
                                    signature = json.dumps(call, sort_keys=True, ensure_ascii=False)
                                    if signature not in seen_calls:
                                        seen_calls.add(signature)
                                        yield {
                                            "type": "tool_call",
                                            "call": {
                                                "id": call.get("id") or f"call_{uuid.uuid4().hex}",
                                                "name": call.get("name", ""),
                                                "arguments": call.get("args") or {},
                                            },
                                        }
                            if candidate.get("finishReason"):
                                yield {"type": "done", "finish_reason": candidate["finishReason"]}
                                return
        except ProviderError:
            raise
        except (httpx.HTTPError, json.JSONDecodeError) as exc:
            raise ProviderError(self.name, f"Gemini stream failed: {type(exc).__name__}") from exc
        yield {"type": "done", "finish_reason": "stop"}


class LLMRouter:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.providers = {
            "mistral": MistralProvider(settings.mistral_api_key),
            "gemini": GeminiProvider(settings.gemini_api_key),
        }
        self.key_status: dict[str, dict[str, Any]] = {
            name: {"provider": name, "status": "NOT_CHECKED", "detail": "Startup check pending"}
            for name in self.providers
        }

    async def check_all(self) -> dict[str, dict[str, Any]]:
        results = await asyncio.gather(*(provider.check() for provider in self.providers.values()))
        self.key_status = {result["provider"]: result for result in results}
        return self.key_status

    def available(self, provider: str) -> bool:
        return self.providers[provider].configured() and self.key_status.get(provider, {}).get("status") != "ERROR"

    def route(self, requested: str, prompt: str) -> tuple[str, str]:
        requested = requested or "auto"
        if requested != "auto" and not requested.startswith("auto:"):
            provider, separator, model = requested.partition(":")
            if provider not in self.providers:
                raise ProviderError("router", f"Unknown provider: {provider}")
            if not separator or model == "auto":
                model = self.auto_model(provider, prompt)
            if model not in MODELS[provider]:
                raise ProviderError("router", f"Model {model} is not available for {provider}")
            if not self.providers[provider].configured():
                raise ProviderError(provider, f"{provider.upper()}_API_KEY is not configured")
            return provider, model
        lower = prompt.lower()
        code = bool(re.search(r"\b(code|coding|python|javascript|refactor|debug|sql|api|функци|код|ошибк)\b", lower))
        planning = bool(re.search(r"\b(plan|architecture|design|complex|анализ|план|архитектур)\b", lower))
        for provider in ("mistral", "gemini"):
            if not self.available(provider):
                continue
            if code:
                return provider, "codestral-latest" if provider == "mistral" else "gemini-2.5-pro"
            if planning:
                return provider, "mistral-large-latest" if provider == "mistral" else "gemini-2.5-pro"
            return provider, "mistral-small-latest" if provider == "mistral" else "gemini-2.5-flash"
        raise ProviderError("router", "No usable AI provider. Configure and verify an API key")

    def auto_model(self, provider: str, prompt: str) -> str:
        lower = prompt.lower()
        if re.search(r"\b(code|python|refactor|debug|код|ошибк)\b", lower):
            return "codestral-latest" if provider == "mistral" else "gemini-2.5-pro"
        if re.search(r"\b(plan|architecture|complex|план|архитектур)\b", lower):
            return "mistral-large-latest" if provider == "mistral" else "gemini-2.5-pro"
        return "mistral-small-latest" if provider == "mistral" else "gemini-2.5-flash"

    def provider(self, name: str) -> LLMProvider:
        return self.providers[name]
