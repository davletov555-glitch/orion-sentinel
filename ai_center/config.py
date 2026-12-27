from __future__ import annotations

import os
import secrets
from dataclasses import dataclass, field
from pathlib import Path


BASE_DIR = Path(__file__).resolve().parent


def load_env(path: Path) -> None:
    if not path.exists():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        os.environ.setdefault(key, value)


def env_bool(name: str, default: bool = False) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def env_list(name: str, default: str) -> list[str]:
    return [item.strip() for item in os.getenv(name, default).split(",") if item.strip()]


@dataclass(slots=True)
class Settings:
    base_dir: Path = field(default_factory=lambda: Path(os.getenv("AI_CENTER_HOME", str(BASE_DIR))).resolve())
    code_dir: Path = field(default_factory=lambda: BASE_DIR)
    host: str = field(default_factory=lambda: os.getenv("HOST", "127.0.0.1"))
    port: int = field(default_factory=lambda: int(os.getenv("PORT", "8080")))
    dashboard_user: str = field(default_factory=lambda: os.getenv("DASHBOARD_USER", "admin"))
    dashboard_password: str = field(default_factory=lambda: os.getenv("DASHBOARD_PASSWORD", ""))
    session_secret: str = field(default_factory=lambda: os.getenv("SESSION_SECRET", ""))
    mistral_api_key: str = field(default_factory=lambda: os.getenv("MISTRAL_API_KEY", ""))
    gemini_api_key: str = field(default_factory=lambda: os.getenv("GEMINI_API_KEY", ""))
    gdrive_mount: Path = field(default_factory=lambda: Path(os.getenv("GDRIVE_MOUNT", "/mnt/gdrive")))
    gdrive_remote: str = field(default_factory=lambda: os.getenv("GDRIVE_REMOTE", "gdrive:"))
    allowed_workdirs: list[Path] = field(default_factory=lambda: [Path(p).resolve() for p in env_list("ALLOWED_WORKDIRS", "/opt,/mnt/gdrive,/root")])
    allowed_hosts: list[str] = field(default_factory=lambda: env_list("ALLOWED_HOSTS", "localhost,127.0.0.1"))
    cookie_secure: bool = field(default_factory=lambda: env_bool("COOKIE_SECURE", False))
    session_hours: int = field(default_factory=lambda: int(os.getenv("SESSION_HOURS", "12")))
    max_upload_mb: int = field(default_factory=lambda: int(os.getenv("MAX_UPLOAD_MB", "10")))
    data_dir: Path = field(init=False)
    db_path: Path = field(init=False)
    audit_path: Path = field(init=False)
    upload_dir: Path = field(init=False)
    job_dir: Path = field(init=False)

    def __post_init__(self) -> None:
        self.base_dir.mkdir(parents=True, exist_ok=True)
        self.data_dir = self.base_dir / "data"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.data_dir / "ai_center.db"
        self.audit_path = self.base_dir / "audit.log"
        self.upload_dir = self.data_dir / "uploads"
        self.upload_dir.mkdir(parents=True, exist_ok=True)
        self.job_dir = self.data_dir / "jobs"
        self.job_dir.mkdir(parents=True, exist_ok=True)
        self.gdrive_mount = self.gdrive_mount.resolve()
        self.allowed_workdirs = [p.resolve() for p in self.allowed_workdirs]
        if self.gdrive_mount not in self.allowed_workdirs:
            self.allowed_workdirs.append(self.gdrive_mount)
        if self.base_dir not in self.allowed_workdirs:
            self.allowed_workdirs.append(self.base_dir)
        if self.code_dir not in self.allowed_workdirs:
            self.allowed_workdirs.append(self.code_dir)

    def validate(self) -> None:
        if not self.dashboard_password or self.dashboard_password == "CHANGE_ME_STRONG_PASSWORD":
            raise RuntimeError("Set a strong DASHBOARD_PASSWORD in /opt/ai_center/.env")
        if len(self.session_secret) < 32:
            raise RuntimeError("SESSION_SECRET must contain at least 32 random characters")
        if self.host not in {"127.0.0.1", "localhost", "::1"} and not self.cookie_secure:
            raise RuntimeError("Non-loopback binding requires COOKIE_SECURE=true and HTTPS")

    def new_session_secret(self) -> str:
        return secrets.token_hex(32)


load_env(Path(os.getenv("AI_CENTER_ENV", str(BASE_DIR / ".env"))))
settings = Settings()
