from __future__ import annotations

import json
import re
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import aiosqlite


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class Database:
    def __init__(self, path: Path):
        self.path = path

    @asynccontextmanager
    async def connect(self):
        connection = await aiosqlite.connect(self.path, timeout=30)
        connection.row_factory = aiosqlite.Row
        try:
            await connection.execute("PRAGMA foreign_keys = ON")
            await connection.execute("PRAGMA journal_mode = WAL")
            await connection.execute("PRAGMA busy_timeout = 30000")
            yield connection
        finally:
            await connection.close()

    async def init(self) -> None:
        async with self.connect() as db:
            await db.executescript(
                """
                CREATE TABLE IF NOT EXISTS conversations (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    model TEXT NOT NULL DEFAULT 'auto',
                    mode TEXT NOT NULL DEFAULT 'safe',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    tool_calls_json TEXT NOT NULL DEFAULT '[]',
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_messages_conversation ON messages(conversation_id, id);
                CREATE TABLE IF NOT EXISTS memory (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    key TEXT NOT NULL UNIQUE,
                    note TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts USING fts5(
                    key, note, content='memory', content_rowid='id'
                );
                CREATE TRIGGER IF NOT EXISTS memory_ai AFTER INSERT ON memory BEGIN
                    INSERT INTO memory_fts(rowid, key, note) VALUES (new.id, new.key, new.note);
                END;
                CREATE TRIGGER IF NOT EXISTS memory_ad AFTER DELETE ON memory BEGIN
                    INSERT INTO memory_fts(memory_fts, rowid, key, note) VALUES ('delete', old.id, old.key, old.note);
                END;
                CREATE TRIGGER IF NOT EXISTS memory_au AFTER UPDATE ON memory BEGIN
                    INSERT INTO memory_fts(memory_fts, rowid, key, note) VALUES ('delete', old.id, old.key, old.note);
                    INSERT INTO memory_fts(rowid, key, note) VALUES (new.id, new.key, new.note);
                END;
                CREATE TABLE IF NOT EXISTS jobs (
                    id TEXT PRIMARY KEY,
                    conversation_id TEXT,
                    prompt TEXT NOT NULL,
                    model TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    status TEXT NOT NULL,
                    result TEXT NOT NULL DEFAULT '',
                    error TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    finished_at TEXT
                );
                CREATE TABLE IF NOT EXISTS login_attempts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    identity TEXT NOT NULL,
                    failed_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_login_identity ON login_attempts(identity, failed_at);
                """
            )
            await db.commit()

    async def create_conversation(self, conversation_id: str, title: str, model: str = "auto", mode: str = "safe") -> None:
        now = utc_now()
        async with self.connect() as db:
            await db.execute(
                "INSERT INTO conversations(id, title, model, mode, created_at, updated_at) VALUES (?,?,?,?,?,?)",
                (conversation_id, title, model, mode, now, now),
            )
            await db.commit()

    async def list_conversations(self) -> list[dict[str, Any]]:
        async with self.connect() as db:
            rows = await db.execute_fetchall("SELECT * FROM conversations ORDER BY updated_at DESC LIMIT 100")
            return [dict(row) for row in rows]

    async def get_conversation(self, conversation_id: str) -> dict[str, Any] | None:
        async with self.connect() as db:
            cursor = await db.execute("SELECT * FROM conversations WHERE id = ?", (conversation_id,))
            row = await cursor.fetchone()
            return dict(row) if row else None

    async def update_conversation(self, conversation_id: str, **fields: Any) -> None:
        allowed = {"title", "model", "mode"}
        updates = {key: value for key, value in fields.items() if key in allowed}
        if not updates:
            return
        updates["updated_at"] = utc_now()
        assignments = ", ".join(f"{key} = ?" for key in updates)
        async with self.connect() as db:
            await db.execute(
                f"UPDATE conversations SET {assignments} WHERE id = ?",
                (*updates.values(), conversation_id),
            )
            await db.commit()

    async def delete_conversation(self, conversation_id: str) -> None:
        async with self.connect() as db:
            await db.execute("DELETE FROM conversations WHERE id = ?", (conversation_id,))
            await db.commit()

    async def add_message(self, conversation_id: str, role: str, content: str, tool_calls: list[dict[str, Any]] | None = None) -> int:
        async with self.connect() as db:
            cursor = await db.execute(
                "INSERT INTO messages(conversation_id, role, content, tool_calls_json, created_at) VALUES (?,?,?,?,?)",
                (conversation_id, role, content, json.dumps(tool_calls or [], ensure_ascii=False), utc_now()),
            )
            await db.execute("UPDATE conversations SET updated_at = ? WHERE id = ?", (utc_now(), conversation_id))
            await db.commit()
            return int(cursor.lastrowid)

    async def list_messages(self, conversation_id: str, limit: int = 200) -> list[dict[str, Any]]:
        async with self.connect() as db:
            rows = await db.execute_fetchall(
                "SELECT * FROM (SELECT * FROM messages WHERE conversation_id = ? ORDER BY id DESC LIMIT ?) ORDER BY id",
                (conversation_id, limit),
            )
            result = []
            for row in rows:
                item = dict(row)
                item["tool_calls"] = json.loads(item.pop("tool_calls_json") or "[]")
                result.append(item)
            return result

    async def memory_save(self, key: str, note: str) -> None:
        async with self.connect() as db:
            await db.execute(
                "INSERT INTO memory(key, note, updated_at) VALUES (?,?,?) ON CONFLICT(key) DO UPDATE SET note=excluded.note, updated_at=excluded.updated_at",
                (key, note, utc_now()),
            )
            await db.commit()

    async def memory_search(self, query: str, limit: int = 10) -> list[dict[str, Any]]:
        terms = re.findall(r"[\w-]+", query, re.UNICODE)[:8]
        if not terms:
            return []
        match = " OR ".join('"' + term.replace('"', '""') + '"*' for term in terms)
        async with self.connect() as db:
            rows = await db.execute_fetchall(
                "SELECT m.key, m.note, m.updated_at FROM memory_fts f JOIN memory m ON m.id = f.rowid WHERE memory_fts MATCH ? ORDER BY rank LIMIT ?",
                (match, limit),
            )
            return [dict(row) for row in rows]

    async def create_job(self, job_id: str, conversation_id: str | None, prompt: str, model: str, mode: str) -> None:
        async with self.connect() as db:
            await db.execute(
                "INSERT INTO jobs(id, conversation_id, prompt, model, mode, status, created_at) VALUES (?,?,?,?,?,?,?)",
                (job_id, conversation_id, prompt, model, mode, "running", utc_now()),
            )
            await db.commit()

    async def finish_job(self, job_id: str, status: str, result: str = "", error: str = "") -> None:
        async with self.connect() as db:
            await db.execute(
                "UPDATE jobs SET status = ?, result = ?, error = ?, finished_at = ? WHERE id = ?",
                (status, result, error, utc_now(), job_id),
            )
            await db.commit()

    async def list_jobs(self) -> list[dict[str, Any]]:
        async with self.connect() as db:
            rows = await db.execute_fetchall("SELECT * FROM jobs ORDER BY created_at DESC LIMIT 50")
            return [dict(row) for row in rows]

    async def record_login_failure(self, identity: str) -> None:
        async with self.connect() as db:
            await db.execute("INSERT INTO login_attempts(identity, failed_at) VALUES (?,?)", (identity, utc_now()))
            await db.execute("DELETE FROM login_attempts WHERE julianday(failed_at) < julianday('now', '-1 day')")
            await db.commit()

    async def login_failures(self, identity: str, minutes: int = 15) -> int:
        async with self.connect() as db:
            cursor = await db.execute(
                "SELECT COUNT(*) AS count FROM login_attempts WHERE identity = ? AND julianday(failed_at) > julianday('now', ?)",
                (identity, f"-{minutes} minutes"),
            )
            row = await cursor.fetchone()
            return int(row["count"]) if row else 0

    async def clear_login_failures(self, identity: str) -> None:
        async with self.connect() as db:
            await db.execute("DELETE FROM login_attempts WHERE identity = ?", (identity,))
            await db.commit()
