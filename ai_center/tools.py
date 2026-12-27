from __future__ import annotations

import asyncio
import json
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable

import httpx

from config import Settings
from db import Database
from security import is_read_only_shell, is_sensitive_path, public_url, redact_text, run_process, safe_path, shell_command_error


TOOL_DEFINITIONS = [
    {
        "name": "run_shell",
        "description": "Execute a bash command on the server. Safe Mode automatically allows only simple read-only commands.",
        "parameters": {
            "type": "object",
            "properties": {
                "command": {"type": "string"},
                "cwd": {"type": "string", "description": "Absolute working directory inside ALLOWED_WORKDIRS"},
                "timeout": {"type": "integer", "minimum": 1, "maximum": 120, "default": 30},
            },
            "required": ["command"],
        },
    },
    {
        "name": "read_file",
        "description": "Read a UTF-8 text file by absolute path and optional 1-based line range.",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "start_line": {"type": "integer", "minimum": 1, "default": 1},
                "end_line": {"type": "integer", "minimum": 1},
            },
            "required": ["path"],
        },
    },
    {
        "name": "write_file",
        "description": "Atomically create or replace a text file inside ALLOWED_WORKDIRS.",
        "parameters": {
            "type": "object",
            "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
            "required": ["path", "content"],
        },
    },
    {
        "name": "patch_file",
        "description": "Replace exactly one occurrence of old_str in a text file.",
        "parameters": {
            "type": "object",
            "properties": {"path": {"type": "string"}, "old_str": {"type": "string"}, "new_str": {"type": "string"}},
            "required": ["path", "old_str", "new_str"],
        },
    },
    {
        "name": "list_directory",
        "description": "List entries in a directory inside ALLOWED_WORKDIRS.",
        "parameters": {
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
        },
    },
    {
        "name": "systemd_control",
        "description": "Inspect systemd status/logs or restart a service. Restart requires confirmation in Safe Mode.",
        "parameters": {
            "type": "object",
            "properties": {
                "service": {"type": "string"},
                "action": {"type": "string", "enum": ["status", "logs", "restart"]},
            },
            "required": ["service", "action"],
        },
    },
    {
        "name": "gdrive_ops",
        "description": "Inspect the mounted Google Drive, read/list files, or run a non-destructive rclone copy synchronization.",
        "parameters": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["status", "list", "read", "sync"]},
                "path": {"type": "string", "default": "/"},
            },
            "required": ["action"],
        },
    },
    {
        "name": "memory_save",
        "description": "Save a long-term project note in SQLite FTS5 memory.",
        "parameters": {
            "type": "object",
            "properties": {"key": {"type": "string"}, "note": {"type": "string"}},
            "required": ["key", "note"],
        },
    },
    {
        "name": "memory_search",
        "description": "Search long-term project memory with SQLite FTS5.",
        "parameters": {
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
        },
    },
    {
        "name": "fetch_url",
        "description": "Fetch public HTTP(S) documentation. Private and loopback addresses are blocked.",
        "parameters": {
            "type": "object",
            "properties": {"url": {"type": "string"}},
            "required": ["url"],
        },
    },
]

READ_ONLY_TOOLS = {"read_file", "list_directory", "memory_search", "fetch_url"}
ConfirmCallback = Callable[[str, dict[str, Any], str], Awaitable[bool]]


def atomic_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if is_sensitive_path(path.parent):
        raise PermissionError("Access to credentials and secret files is denied")
    mode = path.stat().st_mode if path.exists() else 0o600
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def audit_arguments(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    safe = dict(arguments)
    if name in {"write_file", "patch_file"}:
        if "content" in safe:
            safe["content"] = f"<{len(safe['content'])} characters>"
        if "old_str" in safe:
            safe["old_str"] = f"<{len(safe['old_str'])} characters>"
        if "new_str" in safe:
            safe["new_str"] = f"<{len(safe['new_str'])} characters>"
    if name == "memory_save" and "note" in safe:
        safe["note"] = f"<{len(safe['note'])} characters>"
    return json.loads(redact_text(json.dumps(safe, ensure_ascii=False, default=str)))


class ToolExecutor:
    def __init__(self, settings: Settings, db: Database):
        self.settings = settings
        self.db = db

    async def audit(self, username: str, conversation_id: str | None, mode: str, name: str, arguments: dict[str, Any], status: str, result: Any) -> None:
        event = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "username": username,
            "conversation_id": conversation_id,
            "mode": mode,
            "tool": name,
            "arguments": audit_arguments(name, arguments),
            "status": status,
            "result": redact_text(json.dumps(result, ensure_ascii=False, default=str))[:4000],
        }
        line = json.dumps(event, ensure_ascii=False) + "\n"
        await asyncio.to_thread(self._append_audit, line)

    def _append_audit(self, line: str) -> None:
        with self.settings.audit_path.open("a", encoding="utf-8") as handle:
            handle.write(line)
        os.chmod(self.settings.audit_path, 0o600)

    def needs_confirmation(self, name: str, arguments: dict[str, Any]) -> tuple[bool, str]:
        if name in READ_ONLY_TOOLS:
            return False, ""
        if name == "run_shell":
            cwd = Path(str(arguments.get("cwd") or self.settings.base_dir))
            if is_read_only_shell(str(arguments.get("command", "")), cwd, self.settings.allowed_workdirs):
                return False, ""
        if name == "systemd_control" and arguments.get("action") in {"status", "logs"}:
            return False, ""
        if name == "gdrive_ops" and arguments.get("action") in {"status", "list", "read"}:
            return False, ""
        reasons = {
            "run_shell": "Command is not in the read-only allowlist",
            "write_file": "Creating or replacing a file",
            "patch_file": "Modifying a file",
            "systemd_control": "Restarting a system service",
            "gdrive_ops": "Synchronizing data with Google Drive",
            "memory_save": "Writing a long-term memory note",
        }
        return True, reasons.get(name, "This action can change system state")

    async def execute(
        self,
        name: str,
        arguments: dict[str, Any],
        mode: str,
        username: str,
        conversation_id: str | None,
        confirm: ConfirmCallback,
    ) -> dict[str, Any]:
        if name not in {tool["name"] for tool in TOOL_DEFINITIONS}:
            return {"error": f"Unknown tool: {name}"}
        if mode not in {"safe", "autonomous"}:
            return {"error": "Invalid execution mode"}
        required, reason = self.needs_confirmation(name, arguments)
        if mode == "safe" and required:
            approved = await confirm(name, arguments, reason)
            if not approved:
                await self.audit(username, conversation_id, mode, name, arguments, "denied", {"error": "User denied confirmation"})
                return {"error": "Action denied by user or confirmation timeout"}
        try:
            result = await self._dispatch(name, arguments)
            status = "error" if result.get("error") else "ok"
            await self.audit(username, conversation_id, mode, name, arguments, status, result)
            return result
        except Exception as exc:
            result = {"error": f"{type(exc).__name__}: {redact_text(str(exc))}"[:2000]}
            await self.audit(username, conversation_id, mode, name, arguments, "error", result)
            return result

    async def _dispatch(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        handler = getattr(self, f"tool_{name}")
        return await handler(arguments)

    async def tool_run_shell(self, arguments: dict[str, Any]) -> dict[str, Any]:
        command = str(arguments.get("command", ""))
        error = shell_command_error(command)
        if error:
            return {"error": error}
        cwd = safe_path(arguments.get("cwd") or str(self.settings.base_dir), self.settings.allowed_workdirs, must_exist=True)
        if not cwd.is_dir():
            return {"error": "cwd is not a directory"}
        timeout = min(120, max(1, int(arguments.get("timeout", 30))))
        result = await run_process(command, cwd=cwd, timeout=timeout, shell=True)
        result["command"] = redact_text(command)
        result["cwd"] = str(cwd)
        return result

    async def tool_read_file(self, arguments: dict[str, Any]) -> dict[str, Any]:
        path = safe_path(arguments["path"], self.settings.allowed_workdirs, must_exist=True)
        if not path.is_file():
            return {"error": "Not a regular file"}
        if path.stat().st_size > 2_000_000:
            return {"error": "File exceeds the 2 MB read limit"}
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        start = max(1, int(arguments.get("start_line", 1)))
        end = min(len(lines), int(arguments.get("end_line", len(lines))))
        if not lines:
            return {"path": str(path), "start_line": 1, "end_line": 0, "total_lines": 0, "content": ""}
        if end < start:
            return {"error": "end_line must be greater than or equal to start_line"}
        selected = lines[start - 1:end]
        return {
            "path": str(path),
            "start_line": start,
            "end_line": end,
            "total_lines": len(lines),
            "content": "\n".join(f"{number + start}: {line}" for number, line in enumerate(selected)),
        }

    async def tool_write_file(self, arguments: dict[str, Any]) -> dict[str, Any]:
        content = str(arguments.get("content", ""))
        if len(content.encode("utf-8")) > 2_000_000:
            return {"error": "Content exceeds the 2 MB write limit"}
        path = safe_path(arguments["path"], self.settings.allowed_workdirs)
        await asyncio.to_thread(atomic_write, path, content)
        return {"path": str(path), "bytes_written": len(content.encode("utf-8"))}

    async def tool_patch_file(self, arguments: dict[str, Any]) -> dict[str, Any]:
        path = safe_path(arguments["path"], self.settings.allowed_workdirs, must_exist=True)
        content = path.read_text(encoding="utf-8")
        old = str(arguments.get("old_str", ""))
        new = str(arguments.get("new_str", ""))
        count = content.count(old)
        if count != 1:
            return {"error": f"old_str must occur exactly once; found {count}"}
        updated = content.replace(old, new, 1)
        if len(updated.encode("utf-8")) > 2_000_000:
            return {"error": "Patched file exceeds the 2 MB write limit"}
        await asyncio.to_thread(atomic_write, path, updated)
        return {"path": str(path), "replacements": 1}

    async def tool_list_directory(self, arguments: dict[str, Any]) -> dict[str, Any]:
        path = safe_path(arguments["path"], self.settings.allowed_workdirs, must_exist=True)
        if not path.is_dir():
            return {"error": "Not a directory"}
        entries = []
        for item in sorted(path.iterdir(), key=lambda entry: (not entry.is_dir(), entry.name.lower())):
            if is_sensitive_path(item):
                continue
            try:
                stat = item.stat()
                entries.append({
                    "name": item.name,
                    "path": str(item),
                    "is_dir": item.is_dir(),
                    "size": stat.st_size,
                    "modified": datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat(),
                })
            except OSError as exc:
                entries.append({"name": item.name, "path": str(item), "error": str(exc)})
            if len(entries) >= 500:
                break
        return {"path": str(path), "entries": entries, "truncated": len(entries) >= 500}

    async def tool_systemd_control(self, arguments: dict[str, Any]) -> dict[str, Any]:
        service = str(arguments.get("service", ""))
        action = str(arguments.get("action", ""))
        if not re.fullmatch(r"[A-Za-z0-9_.@-]+", service):
            return {"error": "Invalid systemd service name"}
        if action not in {"status", "logs", "restart"}:
            return {"error": "Invalid systemd action"}
        commands = {
            "status": ["systemctl", "status", service, "--no-pager", "-l"],
            "logs": ["journalctl", "-u", service, "-n", "100", "--no-pager"],
            "restart": ["systemctl", "restart", service],
        }
        result = await run_process(commands[action], timeout=30)
        result["service"] = service
        result["action"] = action
        return result

    def gdrive_path(self, value: str) -> tuple[Path, str]:
        relative = value.strip().lstrip("/")
        if any(part in {".", ".."} for part in Path(relative).parts):
            raise ValueError("Invalid Google Drive relative path")
        local = safe_path(self.settings.gdrive_mount / relative, self.settings.allowed_workdirs)
        try:
            local.relative_to(self.settings.gdrive_mount)
        except ValueError as exc:
            raise PermissionError("Google Drive path escapes GDRIVE_MOUNT") from exc
        remote = self.settings.gdrive_remote.rstrip(":") + ":" + ("/" + relative if relative else "")
        return local, remote

    async def tool_gdrive_ops(self, arguments: dict[str, Any]) -> dict[str, Any]:
        action = str(arguments.get("action", "status"))
        local, remote = self.gdrive_path(str(arguments.get("path", "/")))
        if action == "status":
            mounted = await run_process(["findmnt", "-T", str(self.settings.gdrive_mount), "--output", "TARGET,SOURCE,FSTYPE,OPTIONS", "--noheadings"], timeout=10)
            version = await run_process(["rclone", "version"], timeout=10)
            return {"mounted": mounted["exit_code"] == 0, "mount": str(self.settings.gdrive_mount), "remote": remote, "findmnt": mounted, "rclone": version}
        if action == "list":
            return await self.tool_list_directory({"path": str(local)})
        if action == "read":
            return await self.tool_read_file({"path": str(local)})
        if action == "sync":
            local.mkdir(parents=True, exist_ok=True)
            result = await run_process(["rclone", "copy", remote, str(local), "--fast-list", "--create-empty-src-dirs"], timeout=300)
            result["remote"] = remote
            result["local"] = str(local)
            result["deletion_policy"] = "rclone copy never deletes destination files"
            return result
        return {"error": "Invalid Google Drive action"}

    async def tool_memory_save(self, arguments: dict[str, Any]) -> dict[str, Any]:
        key = str(arguments.get("key", "")).strip()
        note = str(arguments.get("note", "")).strip()
        if not key or not note or len(key) > 200 or len(note) > 50_000:
            return {"error": "key and note are required; key <= 200 and note <= 50000 characters"}
        await self.db.memory_save(key, note)
        return {"saved": True, "key": key}

    async def tool_memory_search(self, arguments: dict[str, Any]) -> dict[str, Any]:
        query = str(arguments.get("query", "")).strip()
        if not query:
            return {"error": "query is required"}
        return {"query": query, "results": await self.db.memory_search(query)}

    async def tool_fetch_url(self, arguments: dict[str, Any]) -> dict[str, Any]:
        url = public_url(str(arguments.get("url", "")))
        async with httpx.AsyncClient(timeout=20, follow_redirects=False) as client:
            for _ in range(4):
                response = await client.get(url, headers={"User-Agent": "AI-Center/1.0", "Accept": "text/plain, text/markdown, text/html, application/json"})
                if response.status_code in {301, 302, 303, 307, 308}:
                    location = response.headers.get("location")
                    if not location:
                        return {"error": "Redirect without Location header"}
                    url = public_url(str(response.url.join(location)))
                    continue
                content_type = response.headers.get("content-type", "")
                if not any(value in content_type for value in ("text/", "application/json", "application/xml")):
                    return {"error": f"Unsupported content type: {content_type}"}
                content = response.text[:50_000]
                return {"url": str(response.url), "status": response.status_code, "content_type": content_type, "content": content, "truncated": len(response.content) > 50_000}
        return {"error": "Too many redirects"}
