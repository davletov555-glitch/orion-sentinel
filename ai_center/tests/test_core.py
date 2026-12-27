from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

PROJECT_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_DIR))

TEST_ROOT = Path(tempfile.mkdtemp(prefix="ai-center-tests-"))
os.environ["AI_CENTER_HOME"] = str(TEST_ROOT / "runtime")
os.environ["AI_CENTER_ENV"] = str(TEST_ROOT / "missing.env")
os.environ["DASHBOARD_USER"] = "admin"
os.environ["DASHBOARD_PASSWORD"] = "test-only-password"
os.environ["SESSION_SECRET"] = "0123456789abcdef" * 4
os.environ["ALLOWED_WORKDIRS"] = str(TEST_ROOT)
os.environ["ALLOWED_HOSTS"] = "testserver,localhost,127.0.0.1"
os.environ["MISTRAL_API_KEY"] = ""
os.environ["GEMINI_API_KEY"] = ""

from auth import SessionManager
from config import Settings
from db import Database
from llm_router import LLMRouter
from security import is_read_only_shell, public_url, safe_path, shell_command_error
from tools import ToolExecutor


class SecurityTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(dir=TEST_ROOT))

    def test_path_traversal_and_secrets_are_denied(self):
        with self.assertRaises(PermissionError):
            safe_path(self.root / ".." / "outside", [self.root])
        secret = self.root / ".env"
        secret.write_text("SECRET=test", encoding="utf-8")
        with self.assertRaises(PermissionError):
            safe_path(secret, [self.root], must_exist=True)

    def test_permanent_blacklist(self):
        for command in ("rm -rf /", "mkfs.ext4 /dev/sda", "dd if=/dev/zero of=/dev/sda", "shutdown now", ":(){ :|:& };:"):
            with self.subTest(command=command):
                self.assertIsNotNone(shell_command_error(command))

    def test_read_only_shell_allowlist(self):
        self.assertTrue(is_read_only_shell("ls -la /opt"))
        self.assertTrue(is_read_only_shell("tail -n 20 app.log"))
        self.assertFalse(is_read_only_shell("find /opt -delete"))
        self.assertFalse(is_read_only_shell("cat /etc/passwd; id"))
        self.assertFalse(is_read_only_shell("python3 -c 'print(1)'"))
        self.assertFalse(is_read_only_shell("cat /etc/passwd", self.root, [self.root]))
        self.assertFalse(is_read_only_shell("cat ../outside", self.root, [self.root]))

    def test_ssrf_private_address_is_denied(self):
        with self.assertRaises(ValueError):
            public_url("http://127.0.0.1:8080/admin")


class DatabaseTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.root = Path(tempfile.mkdtemp(dir=TEST_ROOT))
        self.db = Database(self.root / "test.db")
        await self.db.init()

    async def test_memory_fts_save_update_search(self):
        await self.db.memory_save("server", "FastAPI deployed with Ubuntu systemd")
        await self.db.memory_save("server", "FastAPI deployed with Ubuntu systemd and Nginx")
        results = await self.db.memory_search("Nginx")
        self.assertEqual(len(results), 1)
        self.assertIn("Nginx", results[0]["note"])

    async def test_conversation_messages_and_jobs(self):
        await self.db.create_conversation("conversation", "Test")
        await self.db.add_message("conversation", "user", "hello")
        messages = await self.db.list_messages("conversation")
        self.assertEqual(messages[0]["content"], "hello")
        await self.db.create_job("job", "conversation", "prompt", "auto", "safe")
        await self.db.finish_job("job", "done", "result")
        self.assertEqual((await self.db.list_jobs())[0]["status"], "done")

    async def test_login_throttle_uses_recent_failures(self):
        await self.db.record_login_failure("ip:admin")
        self.assertEqual(await self.db.login_failures("ip:admin"), 1)
        await self.db.clear_login_failures("ip:admin")
        self.assertEqual(await self.db.login_failures("ip:admin"), 0)


class AuthTests(unittest.TestCase):
    def test_signed_session_and_tamper_detection(self):
        settings = Settings()
        manager = SessionManager(settings)
        token, session = manager.create("admin")
        self.assertEqual(manager.verify(token).username, "admin")
        self.assertEqual(manager.verify(token).csrf, session.csrf)
        self.assertIsNone(manager.verify(token[:-1] + ("A" if token[-1] != "A" else "B")))
        self.assertIsNone(manager.verify(None))


class RouterTests(unittest.TestCase):
    def test_auto_router_selects_code_and_fast_models(self):
        settings = Settings()
        router = LLMRouter(settings)
        router.providers["mistral"].api_key = "test-key"
        router.key_status["mistral"] = {"status": "OK"}
        self.assertEqual(router.route("auto", "refactor this Python code"), ("mistral", "codestral-latest"))
        self.assertEqual(router.route("auto", "quick status"), ("mistral", "mistral-small-latest"))
        self.assertEqual(router.route("mistral:auto", "architecture plan"), ("mistral", "mistral-large-latest"))

    def test_missing_provider_is_rejected(self):
        router = LLMRouter(Settings())
        with self.assertRaises(RuntimeError):
            router.route("gemini:gemini-2.5-pro", "hello")


class ToolTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.root = Path(tempfile.mkdtemp(dir=TEST_ROOT))
        self.settings = Settings()
        self.settings.allowed_workdirs = [self.root, self.settings.code_dir]
        self.settings.base_dir = self.root
        self.settings.audit_path = self.root / "audit.log"
        self.db = Database(self.root / "tools.db")
        await self.db.init()
        self.executor = ToolExecutor(self.settings, self.db)

    async def test_safe_mode_denies_write_without_confirmation(self):
        async def deny(name, arguments, reason):
            return False
        result = await self.executor.execute("write_file", {"path": str(self.root / "x.txt"), "content": "x"}, "safe", "admin", None, deny)
        self.assertIn("denied", result["error"])
        self.assertFalse((self.root / "x.txt").exists())

    async def test_autonomous_write_and_read(self):
        async def approve(name, arguments, reason):
            return True
        path = self.root / "x.txt"
        written = await self.executor.execute("write_file", {"path": str(path), "content": "hello"}, "autonomous", "admin", None, approve)
        self.assertEqual(written["bytes_written"], 5)
        read = await self.executor.execute("read_file", {"path": str(path)}, "safe", "admin", None, approve)
        self.assertIn("hello", read["content"])

    async def test_shell_blacklist_applies_in_autonomous_mode(self):
        async def approve(name, arguments, reason):
            return True
        result = await self.executor.execute("run_shell", {"command": "rm -rf /", "cwd": str(self.root)}, "autonomous", "admin", None, approve)
        self.assertIn("blacklist", result["error"])

    async def test_empty_file_read(self):
        path = self.root / "empty.txt"
        path.write_text("", encoding="utf-8")
        result = await self.executor.tool_read_file({"path": str(path)})
        self.assertEqual(result["content"], "")
        self.assertEqual(result["total_lines"], 0)


class ProviderTests(unittest.IsolatedAsyncioTestCase):
    async def test_mistral_and_gemini_message_conversion(self):
        from llm_router import GeminiProvider, MistralProvider

        messages = [
            {"role": "system", "content": "system"},
            {"role": "user", "content": "hello"},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "call-1", "name": "read_file", "arguments": {"path": "/opt/x"}}]},
            {"role": "tool", "tool_call_id": "call-1", "name": "read_file", "content": "{\"content\":\"x\"}"},
        ]
        mistral = MistralProvider("test")
        converted = mistral.convert_messages(messages)
        self.assertEqual(converted[2]["tool_calls"][0]["function"]["name"], "read_file")
        self.assertEqual(converted[3]["tool_call_id"], "call-1")
        gemini = GeminiProvider("test")
        payload = gemini.convert(messages, [])
        self.assertEqual(payload["systemInstruction"]["parts"][0]["text"], "system")
        self.assertEqual(payload["contents"][1]["parts"][0]["functionCall"]["name"], "read_file")
        self.assertEqual(payload["contents"][2]["parts"][0]["functionResponse"]["name"], "read_file")


class AgentTests(unittest.IsolatedAsyncioTestCase):
    async def test_tool_call_loop_reaches_final_answer(self):
        from agent import Agent

        root = Path(tempfile.mkdtemp(dir=TEST_ROOT))
        settings = Settings()
        settings.allowed_workdirs = [root, settings.code_dir]
        settings.base_dir = root
        settings.audit_path = root / "audit.log"
        db = Database(root / "agent.db")
        await db.init()
        await db.create_conversation("c", "Agent test")
        executor = ToolExecutor(settings, db)
        router = LLMRouter(settings)

        class FakeProvider:
            def __init__(self):
                self.calls = 0

            async def stream(self, model, messages, tools):
                self.calls += 1
                if self.calls == 1:
                    yield {"type": "tool_call", "call": {"id": "call-1", "name": "read_file", "arguments": {"path": str(root / "note.txt")}}}
                    yield {"type": "done", "finish_reason": "tool_calls"}
                else:
                    yield {"type": "delta", "text": "final answer"}
                    yield {"type": "done", "finish_reason": "stop"}

        fake = FakeProvider()
        router.providers["mistral"] = fake
        router.route = lambda requested, prompt: ("mistral", "mistral-small-latest")
        (root / "note.txt").write_text("note content", encoding="utf-8")
        agent = Agent(router, executor, db)
        events = []

        async def emit(event):
            events.append(event)

        async def approve(name, arguments, reason):
            return True

        result = await agent.run("c", "read note", "auto", "safe", "admin", emit, approve)
        self.assertEqual(result, "final answer")
        self.assertEqual(fake.calls, 2)
        self.assertTrue(any(event["type"] == "tool_result" for event in events))
        self.assertEqual(events[-1]["type"], "done")


class ApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from fastapi.testclient import TestClient
        import main

        self.main = main
        self.client = TestClient(main.app)
        self.client.__enter__()
        await self.main.db.clear_login_failures("testclient:admin")

    async def asyncTearDown(self):
        self.client.__exit__(None, None, None)
        await self.main.db.clear_login_failures("testclient:admin")

    def login(self):
        response = self.client.post("/api/auth/login", json={"username": "admin", "password": "test-only-password"})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["csrf"]

    async def test_login_csrf_conversation_and_file_api(self):
        self.assertEqual(self.client.get("/api/conversations").status_code, 401)
        csrf = self.login()
        headers = {"X-CSRF-Token": csrf}
        created = self.client.post("/api/conversations", json={"title": "API", "model": "auto", "mode": "safe"}, headers=headers)
        self.assertEqual(created.status_code, 201, created.text)
        conversation_id = created.json()["id"]
        self.assertEqual(self.client.get(f"/api/conversations/{conversation_id}/messages").status_code, 200)
        forbidden = self.client.post("/api/conversations", json={"title": "No CSRF"})
        self.assertEqual(forbidden.status_code, 403)
        root = Path(self.main.settings.allowed_workdirs[0])
        source = root / "api.txt"
        source.write_text("api content", encoding="utf-8")
        content = self.client.get(f"/api/files/content?path={source}")
        self.assertEqual(content.status_code, 200, content.text)
        self.assertEqual(content.json()["content"], "api content")

    async def test_upload_monitor_and_websocket_auth(self):
        csrf = self.login()
        headers = {"X-CSRF-Token": csrf}
        root = Path(self.main.settings.allowed_workdirs[0])
        upload = self.client.post(
            "/api/files/upload",
            data={"directory": str(root)},
            files={"file": ("hello.txt", b"hello upload", "text/plain")},
            headers=headers,
        )
        self.assertEqual(upload.status_code, 201, upload.text)
        self.assertEqual(Path(upload.json()["path"]).read_text(), "hello upload")
        monitor = self.client.get("/api/monitor")
        self.assertEqual(monitor.status_code, 200, monitor.text)
        self.assertIn("cpu_percent", monitor.json())
        self.assertIn("gdrive", monitor.json())
        with self.client.websocket_connect("/ws/chat") as websocket:
            websocket.send_json({"type": "auth", "csrf": "wrong"})
            with self.assertRaises(Exception):
                websocket.receive_json()

    async def test_failed_login_is_limited(self):
        for _ in range(5):
            response = self.client.post("/api/auth/login", json={"username": "admin", "password": "wrong"})
            self.assertEqual(response.status_code, 401)
        response = self.client.post("/api/auth/login", json={"username": "admin", "password": "wrong"})
        self.assertEqual(response.status_code, 429)


if __name__ == "__main__":
    unittest.main()
