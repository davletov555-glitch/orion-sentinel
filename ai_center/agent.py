from __future__ import annotations

import json
from typing import Any, Awaitable, Callable

from db import Database
from llm_router import LLMRouter, ProviderError, text_content
from tools import ConfirmCallback, TOOL_DEFINITIONS, ToolExecutor


EmitCallback = Callable[[dict[str, Any]], Awaitable[None]]

SYSTEM_PROMPT = """You are AI Server Command Center, a senior Python/Fullstack architect and DevOps engineer.
Use tools when they improve accuracy or are required to inspect/change the server. Think through the result of each tool before the next step.
Never claim an action succeeded without checking its tool result. Never print secrets, credentials, tokens, or private keys.
Stay inside ALLOWED_WORKDIRS. In Safe Mode, wait for explicit user approval before writes, restarts, synchronization, or non-read-only shell commands.
Use memory_search for relevant prior project decisions and memory_save for durable project facts worth remembering.
For Google Drive synchronization, prefer the non-destructive rclone copy operation. Return concise findings and include commands or code only when useful.
"""


class Agent:
    def __init__(self, router: LLMRouter, executor: ToolExecutor, db: Database):
        self.router = router
        self.executor = executor
        self.db = db

    def history_messages(self, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        messages = []
        for row in rows:
            role = row["role"]
            if role not in {"user", "assistant", "tool"}:
                continue
            message: dict[str, Any] = {"role": role, "content": row["content"]}
            if role == "assistant" and row.get("tool_calls"):
                message["tool_calls"] = row["tool_calls"]
            if role == "tool":
                try:
                    metadata = json.loads(row["content"])
                    message["tool_call_id"] = metadata.get("tool_call_id", "")
                    message["name"] = metadata.get("name", "")
                    message["content"] = metadata.get("result", "")
                except (json.JSONDecodeError, TypeError):
                    message["content"] = row["content"]
            messages.append(message)
        return messages

    async def run(
        self,
        conversation_id: str,
        prompt: str,
        requested_model: str,
        mode: str,
        username: str,
        emit: EmitCallback,
        confirm: ConfirmCallback,
        attachment_text: str = "",
    ) -> str:
        if not prompt.strip() and not attachment_text.strip():
            raise ValueError("Message is empty")
        if mode not in {"safe", "autonomous"}:
            raise ValueError("Invalid execution mode")
        conversation = await self.db.get_conversation(conversation_id)
        if not conversation:
            raise ValueError("Conversation not found")
        provider_name, model = self.router.route(requested_model or conversation["model"], prompt)
        await self.db.update_conversation(conversation_id, model=f"{provider_name}:{model}", mode=mode)
        full_prompt = prompt.strip()
        if attachment_text:
            full_prompt += "\n\nAttached file content:\n" + attachment_text
        await self.db.add_message(conversation_id, "user", full_prompt)
        history = await self.db.list_messages(conversation_id, limit=41)
        messages = self.history_messages(history[:-1])
        memories = await self.db.memory_search(prompt, limit=5)
        memory_text = ""
        if memories:
            memory_text = "\nRelevant long-term memory:\n" + "\n".join(f"{item['key']}: {item['note']}" for item in memories)
        messages.insert(0, {"role": "system", "content": SYSTEM_PROMPT + memory_text})
        messages.append({"role": "user", "content": full_prompt})
        final_text = ""
        for step in range(1, 16):
            await emit({"type": "step", "step": step, "provider": provider_name, "model": model})
            assistant_text = ""
            calls: list[dict[str, Any]] = []
            try:
                async for event in self.router.provider(provider_name).stream(model, messages, TOOL_DEFINITIONS):
                    if event["type"] == "delta":
                        assistant_text += event["text"]
                        await emit({"type": "delta", "step": step, "text": event["text"]})
                    elif event["type"] == "tool_call":
                        calls.append(event["call"])
                        await emit({"type": "tool_call", "step": step, "call": event["call"], "status": "pending"})
            except ProviderError as exc:
                await emit({"type": "error", "error": str(exc), "step": step})
                raise
            assistant_message: dict[str, Any] = {"role": "assistant", "content": assistant_text}
            if calls:
                assistant_message["tool_calls"] = calls
            messages.append(assistant_message)
            await self.db.add_message(conversation_id, "assistant", assistant_text, calls)
            if not calls:
                final_text = assistant_text
                await emit({"type": "done", "step": step, "content": assistant_text, "provider": provider_name, "model": model})
                return assistant_text
            for call in calls:
                call_id = call.get("id") or ""
                name = call.get("name") or ""
                arguments = call.get("arguments") or {}
                await emit({"type": "tool_status", "step": step, "call_id": call_id, "status": "running", "name": name})
                result = await self.executor.execute(name, arguments, mode, username, conversation_id, confirm)
                await emit({
                    "type": "tool_result",
                    "step": step,
                    "call_id": call_id,
                    "name": name,
                    "arguments": arguments,
                    "result": result,
                })
                tool_content = json.dumps(result, ensure_ascii=False, default=str)
                messages.append({"role": "tool", "tool_call_id": call_id, "name": name, "content": tool_content})
                await self.db.add_message(
                    conversation_id,
                    "tool",
                    json.dumps({"tool_call_id": call_id, "name": name, "result": tool_content}, ensure_ascii=False),
                )
            final_text = assistant_text
        await emit({"type": "error", "error": "Agent reached the 15-step limit without a final answer"})
        return final_text
