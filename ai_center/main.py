from __future__ import annotations

import asyncio
import fcntl
import hmac
import json
import os
import pty
import re
import shutil
import signal
import struct
import termios
import time
import uuid
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field

from agent import Agent
from auth import COOKIE_NAME, Session, SessionManager, client_identity, login_allowed, password_matches, require_csrf, session_cookie_settings
from config import settings
from db import Database
from llm_router import MODELS, LLMRouter
from security import redact_text, run_process, safe_path, scrubbed_env
from tools import ToolExecutor, atomic_write


db = Database(settings.db_path)
router = LLMRouter(settings)
executor = ToolExecutor(settings, db)
agent = Agent(router, executor, db)
sessions = SessionManager(settings)
templates = Jinja2Templates(directory=str(settings.code_dir / "templates"))
job_tasks: set[asyncio.Task[Any]] = set()
cpu_previous: tuple[int, int] | None = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings.validate()
    await db.init()
    settings.audit_path.touch(exist_ok=True)
    os.chmod(settings.audit_path, 0o600)
    await router.check_all()
    yield
    for task in list(job_tasks):
        task.cancel()


app = FastAPI(title="AI Server Command Center", version="1.0.0", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=str(settings.code_dir / "static")), name="static")


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; script-src 'self' https://cdn.tailwindcss.com https://cdn.jsdelivr.net; "
        "style-src 'self' 'unsafe-inline' https://cdn.tailwindcss.com https://cdn.jsdelivr.net; "
        "font-src 'self' https://cdn.jsdelivr.net data:; img-src 'self' data:; "
        "connect-src 'self' ws: wss:; frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
    )
    if request.url.scheme == "https":
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    return response


class LoginBody(BaseModel):
    username: str = Field(min_length=1, max_length=200)
    password: str = Field(min_length=1, max_length=500)


class ConversationBody(BaseModel):
    title: str | None = Field(default=None, max_length=200)
    model: str = Field(default="auto", max_length=100)
    mode: str = Field(default="safe", pattern="^(safe|autonomous)$")


class ConversationUpdate(BaseModel):
    title: str | None = Field(default=None, max_length=200)
    model: str | None = Field(default=None, max_length=100)
    mode: str | None = Field(default=None, pattern="^(safe|autonomous)$")


class FileContentBody(BaseModel):
    path: str
    content: str = Field(max_length=2_000_000)


class JobBody(BaseModel):
    conversation_id: str | None = None
    prompt: str = Field(min_length=1, max_length=100_000)
    model: str = "auto"
    mode: str = Field(pattern="^(safe|autonomous)$")
    ack_autonomous: bool = False


class SyncBody(BaseModel):
    path: str = "/"
    confirmed: bool = False


def current_session(request: Request) -> Session:
    return sessions.from_request(request)


def authorized(request: Request, csrf: bool = False) -> Session:
    session = current_session(request)
    if csrf:
        require_csrf(request, session)
    return session


@app.get("/", include_in_schema=False)
async def index(request: Request):
    return templates.TemplateResponse(request, "index.html", {"request": request})


@app.get("/api/health", include_in_schema=False)
async def health():
    return {"status": "ok", "service": "ai-center", "loopback_only": settings.host in {"127.0.0.1", "localhost", "::1"}}


@app.post("/api/auth/login")
async def login(body: LoginBody, request: Request):
    identity = client_identity(request, body.username)
    await login_allowed(db, identity)
    valid_user = hmac.compare_digest(body.username.encode(), settings.dashboard_user.encode())
    if not valid_user or not password_matches(body.password, settings.dashboard_password):
        await db.record_login_failure(identity)
        raise HTTPException(status_code=401, detail="Invalid username or password")
    await db.clear_login_failures(identity)
    token, session = sessions.create(body.username)
    response = JSONResponse({"username": session.username, "csrf": session.csrf, "expires": session.expires})
    response.set_cookie(COOKIE_NAME, token, **session_cookie_settings(settings, request))
    return response


@app.post("/api/auth/logout")
async def logout(request: Request):
    authorized(request, csrf=True)
    response = JSONResponse({"ok": True})
    response.delete_cookie(COOKIE_NAME, path="/")
    return response


@app.get("/api/auth/session")
async def session_info(request: Request):
    session = authorized(request)
    return {"username": session.username, "csrf": session.csrf, "expires": session.expires}


@app.get("/api/keys")
async def keys(request: Request):
    authorized(request)
    return router.key_status


@app.post("/api/keys/check")
async def check_keys(request: Request):
    authorized(request, csrf=True)
    return await router.check_all()


@app.get("/api/models")
async def models(request: Request):
    authorized(request)
    return {"models": MODELS, "keys": router.key_status}


@app.get("/api/conversations")
async def list_conversations(request: Request):
    authorized(request)
    return await db.list_conversations()


@app.post("/api/conversations", status_code=201)
async def create_conversation(body: ConversationBody, request: Request):
    authorized(request, csrf=True)
    conversation_id = uuid.uuid4().hex
    title = body.title or "Новый чат"
    await db.create_conversation(conversation_id, title, body.model, body.mode)
    return await db.get_conversation(conversation_id)


@app.get("/api/conversations/{conversation_id}/messages")
async def conversation_messages(conversation_id: str, request: Request):
    authorized(request)
    if not await db.get_conversation(conversation_id):
        raise HTTPException(status_code=404, detail="Conversation not found")
    return await db.list_messages(conversation_id)


@app.patch("/api/conversations/{conversation_id}")
async def update_conversation(conversation_id: str, body: ConversationUpdate, request: Request):
    authorized(request, csrf=True)
    if not await db.get_conversation(conversation_id):
        raise HTTPException(status_code=404, detail="Conversation not found")
    await db.update_conversation(conversation_id, **body.model_dump(exclude_none=True))
    return await db.get_conversation(conversation_id)


@app.delete("/api/conversations/{conversation_id}")
async def delete_conversation(conversation_id: str, request: Request):
    authorized(request, csrf=True)
    await db.delete_conversation(conversation_id)
    return {"ok": True}


@app.post("/api/uploads", status_code=201)
async def upload_context_file(request: Request, file: UploadFile = File(...)):
    authorized(request, csrf=True)
    return await save_upload(file, settings.upload_dir, settings.max_upload_mb)


async def save_upload(file: UploadFile, directory: Path, max_mb: int) -> dict[str, Any]:
    original_name = Path(file.filename or "upload.txt").name
    safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", original_name)[:150] or "upload.txt"
    destination = directory / f"{uuid.uuid4().hex}_{safe_name}"
    maximum = max_mb * 1024 * 1024
    size = 0
    with destination.open("wb") as handle:
        while chunk := await file.read(1024 * 1024):
            size += len(chunk)
            if size > maximum:
                handle.close()
                destination.unlink(missing_ok=True)
                raise HTTPException(status_code=413, detail=f"File exceeds {max_mb} MB")
            handle.write(chunk)
    os.chmod(destination, 0o600)
    return {"name": original_name, "path": str(destination), "size": size, "mime": file.content_type or "application/octet-stream"}


async def websocket_auth(websocket: WebSocket) -> Session:
    session = await sessions.from_websocket(websocket)
    await websocket.accept()
    try:
        message = await asyncio.wait_for(websocket.receive_json(), timeout=15)
    except (asyncio.TimeoutError, WebSocketDisconnect, ValueError):
        await websocket.close(code=4401, reason="Authentication message required")
        raise HTTPException(status_code=401, detail="Authentication message required")
    if message.get("type") != "auth" or not hmac.compare_digest(str(message.get("csrf", "")), session.csrf):
        await websocket.close(code=4403, reason="Invalid CSRF token")
        raise HTTPException(status_code=403, detail="Invalid CSRF token")
    return session


@app.websocket("/ws/chat")
async def chat_websocket(websocket: WebSocket):
    session = await websocket_auth(websocket)
    send_lock = asyncio.Lock()
    pending: dict[str, asyncio.Future[bool]] = {}
    current_task: asyncio.Task[Any] | None = None

    async def emit(event: dict[str, Any]) -> None:
        async with send_lock:
            await websocket.send_json(event)

    async def confirm(name: str, arguments: dict[str, Any], reason: str) -> bool:
        confirmation_id = uuid.uuid4().hex
        future = asyncio.get_running_loop().create_future()
        pending[confirmation_id] = future
        safe_arguments = dict(arguments)
        for key in ("content", "old_str", "new_str", "note"):
            if key in safe_arguments:
                safe_arguments[key] = f"<{len(str(safe_arguments[key]))} characters>"
        await emit({"type": "confirmation", "id": confirmation_id, "tool": name, "arguments": safe_arguments, "reason": reason})
        try:
            return await asyncio.wait_for(future, timeout=180)
        except asyncio.TimeoutError:
            return False
        finally:
            pending.pop(confirmation_id, None)

    async def run_chat(message: dict[str, Any]) -> None:
        conversation_id = str(message.get("conversation_id", ""))
        mode = str(message.get("mode", "safe"))
        if mode == "autonomous" and message.get("ack_autonomous") is not True:
            await emit({"type": "error", "error": "Autonomous Mode requires explicit acknowledgement"})
            return
        attachment_text = ""
        for attachment in message.get("attachments") or []:
            try:
                path = safe_path(attachment["path"], [settings.upload_dir, *settings.allowed_workdirs], must_exist=True)
                if path.stat().st_size <= 2_000_000:
                    content = path.read_text(encoding="utf-8", errors="replace")
                    attachment_text += f"\n--- {Path(attachment.get('name', path.name))} ({path}) ---\n{content}\n"
            except Exception as exc:
                attachment_text += f"\nAttachment error: {redact_text(str(exc))}\n"
        try:
            await agent.run(
                conversation_id,
                str(message.get("text", "")),
                str(message.get("model", "auto")),
                mode,
                session.username,
                emit,
                confirm,
                attachment_text,
            )
        except Exception as exc:
            await emit({"type": "error", "error": redact_text(str(exc))[:2000]})

    try:
        await emit({"type": "ready", "username": session.username})
        while True:
            message = await websocket.receive_json()
            message_type = message.get("type")
            if message_type == "ping":
                await emit({"type": "pong", "time": time.time()})
            elif message_type == "confirmation":
                future = pending.get(str(message.get("id", "")))
                if future and not future.done():
                    future.set_result(message.get("approved") is True)
            elif message_type == "chat":
                if current_task and not current_task.done():
                    await emit({"type": "error", "error": "Wait for the current agent run to finish"})
                    continue
                current_task = asyncio.create_task(run_chat(message))
            else:
                await emit({"type": "error", "error": "Unknown websocket message type"})
    except WebSocketDisconnect:
        pass
    finally:
        if current_task and not current_task.done():
            current_task.cancel()
        for future in pending.values():
            if not future.done():
                future.cancel()


@app.get("/api/files/roots")
async def file_roots(request: Request):
    authorized(request)
    roots = []
    for root in settings.allowed_workdirs:
        if root.exists():
            roots.append({"path": str(root), "name": root.name or str(root), "exists": True})
    return roots


@app.get("/api/files/list")
async def files_list(request: Request, path: str):
    session = authorized(request)
    result = await executor.tool_list_directory({"path": path})
    await executor.audit(session.username, None, "user", "list_directory", {"path": path}, "ok" if not result.get("error") else "error", result)
    return result


@app.get("/api/files/content")
async def files_content(request: Request, path: str):
    authorized(request)
    resolved = safe_path(path, settings.allowed_workdirs, must_exist=True)
    if not resolved.is_file() or resolved.stat().st_size > 2_000_000:
        raise HTTPException(status_code=400, detail="File is not readable or exceeds 2 MB")
    return {"path": str(resolved), "content": resolved.read_text(encoding="utf-8", errors="replace")}


@app.put("/api/files/content")
async def files_write(body: FileContentBody, request: Request):
    session = authorized(request, csrf=True)
    path = safe_path(body.path, settings.allowed_workdirs)
    await asyncio.to_thread(atomic_write, path, body.content)
    result = {"path": str(path), "bytes_written": len(body.content.encode())}
    await executor.audit(session.username, None, "user", "write_file", {"path": body.path}, "ok", result)
    return result


@app.post("/api/files/upload", status_code=201)
async def files_upload(request: Request, directory: str = Form(...), file: UploadFile = File(...)):
    session = authorized(request, csrf=True)
    target = safe_path(directory, settings.allowed_workdirs, must_exist=True)
    if not target.is_dir():
        raise HTTPException(status_code=400, detail="Destination is not a directory")
    result = await save_upload(file, target, settings.max_upload_mb)
    await executor.audit(session.username, None, "user", "upload", {"directory": directory, "name": result["name"]}, "ok", result)
    return result


@app.get("/api/files/download")
async def files_download(request: Request, path: str):
    authorized(request)
    resolved = safe_path(path, settings.allowed_workdirs, must_exist=True)
    if not resolved.is_file():
        raise HTTPException(status_code=400, detail="Not a file")
    return FileResponse(resolved, filename=resolved.name)


def read_cpu() -> tuple[float, tuple[int, int]]:
    global cpu_previous
    fields = Path("/proc/stat").read_text().splitlines()[0].split()[1:]
    values = [int(value) for value in fields]
    idle = values[3] + values[4]
    total = sum(values)
    percent = 0.0
    if cpu_previous:
        previous_idle, previous_total = cpu_previous
        total_delta = total - previous_total
        idle_delta = idle - previous_idle
        if total_delta > 0:
            percent = max(0.0, min(100.0, 100.0 * (1.0 - idle_delta / total_delta)))
    cpu_previous = (idle, total)
    return percent, (idle, total)


@app.get("/api/monitor")
async def monitor(request: Request):
    authorized(request)
    percent, _ = await asyncio.to_thread(read_cpu)
    load = os.getloadavg()
    meminfo = {}
    for line in Path("/proc/meminfo").read_text().splitlines():
        key, value = line.split(":", 1)
        meminfo[key] = int(value.strip().split()[0]) * 1024
    memory_total = meminfo.get("MemTotal", 0)
    memory_available = meminfo.get("MemAvailable", 0)
    disk = shutil.disk_usage(str(settings.base_dir))
    try:
        services_result = await run_process(["systemctl", "list-units", "--type=service", "--all", "--no-pager", "--no-legend"], timeout=15)
    except (OSError, FileNotFoundError) as exc:
        services_result = {"stdout": "", "stderr": str(exc), "exit_code": 127}
    services = []
    for line in str(services_result["stdout"]).splitlines():
        parts = line.split()
        if len(parts) >= 4 and parts[0].endswith(".service"):
            services.append({"name": parts[0], "load": parts[1], "active": parts[2], "sub": parts[3], "description": " ".join(parts[4:])})
    try:
        gdrive = await executor.tool_gdrive_ops({"action": "status", "path": "/"})
    except Exception as exc:
        gdrive = {"mounted": False, "mount": str(settings.gdrive_mount), "error": redact_text(str(exc))[:500]}
    return {
        "timestamp": time.time(),
        "cpu_percent": round(percent, 1),
        "loadavg": [round(value, 2) for value in load],
        "memory": {"total": memory_total, "available": memory_available, "used": memory_total - memory_available},
        "disk": {"total": disk.total, "used": disk.used, "free": disk.free},
        "services": services,
        "gdrive": gdrive,
        "keys": router.key_status,
    }


@app.get("/api/services/{service}/logs")
async def service_logs(service: str, request: Request):
    authorized(request)
    if not re.fullmatch(r"[A-Za-z0-9_.@-]+", service):
        raise HTTPException(status_code=400, detail="Invalid service name")
    return await run_process(["journalctl", "-u", service, "-n", "150", "--no-pager"], timeout=20)


@app.post("/api/gdrive/sync")
async def gdrive_sync(body: SyncBody, request: Request):
    session = authorized(request, csrf=True)
    if not body.confirmed:
        raise HTTPException(status_code=400, detail="Explicit confirmation is required")
    result = await executor.execute(
        "gdrive_ops",
        {"action": "sync", "path": body.path},
        "safe",
        session.username,
        None,
        lambda name, arguments, reason: asyncio.sleep(0, result=True),
    )
    return result


def append_job_log(path: Path, line: str) -> None:
    with path.open("a", encoding="utf-8") as handle:
        handle.write(line)
    os.chmod(path, 0o600)


async def write_job_log(job_id: str, event: dict[str, Any]) -> None:
    path = settings.job_dir / f"{job_id}.log"
    line = json.dumps(event, ensure_ascii=False, default=str) + "\n"
    await asyncio.to_thread(append_job_log, path, line)


@app.get("/api/jobs")
async def jobs(request: Request):
    authorized(request)
    return await db.list_jobs()


@app.post("/api/jobs", status_code=202)
async def create_job(body: JobBody, request: Request):
    session = authorized(request, csrf=True)
    if body.mode == "autonomous" and not body.ack_autonomous:
        raise HTTPException(status_code=400, detail="Autonomous Mode requires explicit acknowledgement")
    conversation_id = body.conversation_id
    if not conversation_id:
        conversation_id = uuid.uuid4().hex
        await db.create_conversation(conversation_id, body.prompt[:80], body.model, body.mode)
    elif not await db.get_conversation(conversation_id):
        raise HTTPException(status_code=404, detail="Conversation not found")
    job_id = uuid.uuid4().hex
    await db.create_job(job_id, conversation_id, body.prompt, body.model, body.mode)

    async def run_job() -> None:
        final = ""
        async def emit(event: dict[str, Any]) -> None:
            await write_job_log(job_id, event)
        async def confirm(name: str, arguments: dict[str, Any], reason: str) -> bool:
            await emit({"type": "confirmation_denied", "tool": name, "reason": reason + "; interactive confirmation is unavailable in background jobs"})
            return False
        try:
            final = await agent.run(conversation_id, body.prompt, body.model, body.mode, session.username, emit, confirm)
            await db.finish_job(job_id, "done", final)
            await emit({"type": "job_done", "job_id": job_id, "status": "done"})
        except Exception as exc:
            await db.finish_job(job_id, "error", final, redact_text(str(exc))[:2000])
            await emit({"type": "job_done", "job_id": job_id, "status": "error", "error": redact_text(str(exc))[:2000]})

    task = asyncio.create_task(run_job())
    job_tasks.add(task)
    task.add_done_callback(job_tasks.discard)
    return {"job_id": job_id, "conversation_id": conversation_id, "status": "running", "log": f"/api/jobs/{job_id}/log"}


@app.get("/api/jobs/{job_id}/log")
async def job_log(job_id: str, request: Request):
    authorized(request)
    if not re.fullmatch(r"[a-f0-9]{32}", job_id):
        raise HTTPException(status_code=400, detail="Invalid job id")
    path = settings.job_dir / f"{job_id}.log"
    if not path.exists():
        return {"job_id": job_id, "events": []}
    events = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError:
            events.append({"type": "log", "text": line})
    return {"job_id": job_id, "events": events}


@app.websocket("/ws/terminal")
async def terminal_websocket(websocket: WebSocket):
    session = await websocket_auth(websocket)
    cwd = settings.base_dir
    environment = scrubbed_env()
    environment.update({"TERM": "xterm-256color", "PS1": r"\[\e[32m\]ai-center\[\e[0m\]:\[\e[34m\]\w\[\e[0m\]$ "})
    pid, descriptor = pty.fork()
    if pid == 0:
        try:
            os.chdir(cwd)
            os.execvpe("/bin/bash", ["bash", "-i"], environment)
        finally:
            os._exit(127)
    os.set_blocking(descriptor, False)
    fcntl.ioctl(descriptor, termios.TIOCSWINSZ, struct.pack("HHHH", 30, 120, 0, 0))
    await executor.audit(session.username, None, "terminal", "pty_start", {"cwd": str(cwd)}, "ok", {"pid": pid})

    async def output() -> None:
        while True:
            try:
                data = await asyncio.to_thread(os.read, descriptor, 65536)
                if not data:
                    break
                await websocket.send_bytes(data)
            except (BlockingIOError, InterruptedError):
                await asyncio.sleep(0.02)
            except OSError:
                break

    output_task = asyncio.create_task(output())
    try:
        while True:
            message = await websocket.receive()
            if message.get("type") == "websocket.disconnect":
                break
            if message.get("bytes") is not None:
                os.write(descriptor, message["bytes"])
                continue
            text = message.get("text")
            if text is None:
                continue
            data = json.loads(text)
            if data.get("type") == "input":
                os.write(descriptor, str(data.get("data", "")).encode())
            elif data.get("type") == "resize":
                rows = max(2, min(200, int(data.get("rows", 30))))
                columns = max(2, min(500, int(data.get("cols", 120))))
                fcntl.ioctl(descriptor, termios.TIOCSWINSZ, struct.pack("HHHH", rows, columns, 0, 0))
    except (WebSocketDisconnect, json.JSONDecodeError, OSError):
        pass
    finally:
        output_task.cancel()
        with suppress(ProcessLookupError, OSError):
            os.killpg(pid, signal.SIGHUP)
        with suppress(OSError):
            os.close(descriptor)
        with suppress(ChildProcessError):
            await asyncio.to_thread(os.waitpid, pid, 0)
        await executor.audit(session.username, None, "terminal", "pty_stop", {}, "ok", {"pid": pid})
