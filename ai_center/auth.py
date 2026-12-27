from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from dataclasses import dataclass
from typing import Any

from fastapi import HTTPException, Request, WebSocket, status

from config import Settings
from db import Database


COOKIE_NAME = "ai_center_session"


def b64encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def b64decode(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


@dataclass(slots=True)
class Session:
    username: str
    csrf: str
    expires: int


class SessionManager:
    def __init__(self, settings: Settings):
        self.settings = settings

    def signature(self, payload: str) -> str:
        return b64encode(hmac.new(self.settings.session_secret.encode(), payload.encode(), hashlib.sha256).digest())

    def create(self, username: str) -> tuple[str, Session]:
        session = Session(username, secrets.token_urlsafe(32), int(time.time()) + self.settings.session_hours * 3600)
        payload = b64encode(json.dumps({"username": session.username, "csrf": session.csrf, "expires": session.expires}, separators=(",", ":")).encode())
        return f"{payload}.{self.signature(payload)}", session

    def verify(self, token: str | None) -> Session | None:
        if not token or token.count(".") != 1:
            return None
        payload, signature = token.split(".")
        if not hmac.compare_digest(signature, self.signature(payload)):
            return None
        try:
            data = json.loads(b64decode(payload))
            session = Session(data["username"], data["csrf"], int(data["expires"]))
        except (ValueError, KeyError, TypeError, json.JSONDecodeError):
            return None
        if session.expires <= int(time.time()):
            return None
        return session

    def from_request(self, request: Request) -> Session:
        session = self.verify(request.cookies.get(COOKIE_NAME))
        if not session:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required")
        return session

    async def from_websocket(self, websocket: WebSocket) -> Session:
        session = self.verify(websocket.cookies.get(COOKIE_NAME))
        if not session:
            await websocket.close(code=4401, reason="Authentication required")
            raise HTTPException(status_code=401, detail="Authentication required")
        origin = websocket.headers.get("origin", "")
        host = websocket.headers.get("host", "")
        if origin and not origin.endswith("://" + host):
            await websocket.close(code=4403, reason="Invalid origin")
            raise HTTPException(status_code=403, detail="Invalid origin")
        return session


def require_csrf(request: Request, session: Session) -> None:
    token = request.headers.get("X-CSRF-Token", "")
    if not token or not hmac.compare_digest(token, session.csrf):
        raise HTTPException(status_code=403, detail="Invalid CSRF token")


async def login_allowed(db: Database, identity: str) -> None:
    failures = await db.login_failures(identity)
    if failures >= 5:
        raise HTTPException(
            status_code=429,
            detail="Too many failed attempts. Try again in 15 minutes",
            headers={"Retry-After": "900"},
        )


def password_matches(supplied: str, expected: str) -> bool:
    return hmac.compare_digest(supplied.encode(), expected.encode())


def client_identity(request: Request, username: str) -> str:
    return f"{request.client.host if request.client else 'unknown'}:{username}"


def session_cookie_settings(settings: Settings, request: Request) -> dict[str, Any]:
    secure = settings.cookie_secure or request.url.scheme == "https"
    return {
        "httponly": True,
        "secure": secure,
        "samesite": "strict",
        "path": "/",
        "max_age": settings.session_hours * 3600,
    }
