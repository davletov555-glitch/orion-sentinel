from __future__ import annotations

import asyncio
import ipaddress
import os
import re
import shlex
import socket
from pathlib import Path
from urllib.parse import urlparse


SENSITIVE_NAMES = {
    ".env", ".ssh", ".aws", ".netrc", ".npmrc", ".pypirc", ".docker",
    ".kube", ".gnupg", "credentials", "credentials.json", "id_rsa", "id_ed25519",
}
SENSITIVE_SUFFIXES = {".pem", ".key", ".p12", ".pfx", ".keystore", ".jks"}
BLACKLIST_PATTERNS = [
    r"\brm\s+(?:-[a-z]*r[a-z]*f[a-z]*|-[a-z]*f[a-z]*r[a-z]*)\s+(?:--no-preserve-root\s+)?/(?:\s|$)",
    r"\bmkfs(?:\.|\s|$)",
    r"\bdd\s+[^\n]*\bif=",
    r"\b(?:shutdown|reboot|poweroff|halt)\b",
    r":\(\)\s*\{",
    r"\bchmod\s+(?:-[a-z]*r[a-z]*\s+)?777\s+/",
    r"\b(?:curl|wget)\b[^\n|]*\|\s*(?:ba|z|k)?sh\b",
    r">\s*/dev/sd[a-z]",
]
SAFE_SHELL_COMMANDS = {
    "ls", "cat", "tail", "head", "ps", "df", "du", "pwd", "whoami", "uptime",
    "free", "uname", "find", "grep", "stat", "file", "which", "last",
}
NON_READONLY_FLAGS = {"-delete", "-exec", "-execdir", "-ok", "-okdir", "--remove", "--delete"}
SHELL_OPERATORS = re.compile(r"[;&|<>`\n\r]|\$\(|\$\{")
SENSITIVE_COMMAND = re.compile(
    r"(?:^|[/\s])(?:\.env|\.ssh|\.aws|\.netrc|\.npmrc|\.pypirc|id_rsa|id_ed25519|credentials(?:\.json)?)(?:$|[/\s])"
    r"|/proc/(?:\d+|self)/environ|/sys/|/dev/|/etc/(?:shadow|gshadow|sudoers)(?:$|[/\s])|\bprintenv\b|\benv\b",
    re.IGNORECASE,
)
SECRET_TEXT = re.compile(r"(?i)(api[_-]?key|token|password|secret|authorization)(\s*[:=]\s*)([^\s]+)")


def redact_text(value: str) -> str:
    value = SECRET_TEXT.sub(lambda m: f"{m.group(1)}{m.group(2)}<redacted>", value)
    value = re.sub(r"\bAIza[A-Za-z0-9_-]{20,}\b", "<redacted>", value)
    value = re.sub(r"\bmstrl_[A-Za-z0-9_-]{12,}\b", "<redacted>", value)
    return value


def is_sensitive_path(path: Path) -> bool:
    lowered = [part.lower() for part in path.parts]
    if any(part in SENSITIVE_NAMES for part in lowered):
        return True
    if any(part.endswith(tuple(SENSITIVE_SUFFIXES)) for part in lowered):
        return True
    return any(part in {".bash_history", ".zsh_history", ".python_history"} for part in lowered)


def safe_path(path: str | Path, allowed_roots: list[Path], must_exist: bool = False) -> Path:
    candidate = Path(path).expanduser()
    if not candidate.is_absolute():
        raise PermissionError("Absolute paths are required")
    resolved = candidate.resolve(strict=must_exist)
    if is_sensitive_path(resolved):
        raise PermissionError("Access to credentials and secret files is denied")
    for root in allowed_roots:
        try:
            resolved.relative_to(root)
            return resolved
        except ValueError:
            continue
    raise PermissionError(f"Path is outside ALLOWED_WORKDIRS: {resolved}")


def shell_command_error(command: str) -> str | None:
    normalized = command.strip()
    if not normalized:
        return "Empty command"
    for pattern in BLACKLIST_PATTERNS:
        if re.search(pattern, normalized, re.IGNORECASE):
            return "Command matches the permanent security blacklist"
    if SENSITIVE_COMMAND.search(normalized):
        return "Command attempts to access credentials, secret files, or restricted devices"
    return None


def is_read_only_shell(command: str, cwd: Path | None = None, allowed_roots: list[Path] | None = None) -> bool:
    if shell_command_error(command) or SHELL_OPERATORS.search(command):
        return False
    try:
        parts = shlex.split(command)
    except ValueError:
        return False
    if not parts or parts[0] not in SAFE_SHELL_COMMANDS:
        return False
    if any(part in NON_READONLY_FLAGS for part in parts[1:]):
        return False
    if any(re.search(r"(?:^|/)(?:\.env|\.ssh|id_rsa|credentials)(?:$|/)", part) for part in parts[1:]):
        return False
    if allowed_roots is not None:
        base = (cwd or Path.cwd()).resolve()
        for part in parts[1:]:
            if part.startswith("-") or not part or "\x00" in part:
                continue
            candidate = Path(part)
            if candidate.is_absolute() or ".." in candidate.parts:
                try:
                    resolved = candidate.resolve() if candidate.is_absolute() else (base / candidate).resolve()
                    if not any(resolved == root or root in resolved.parents for root in allowed_roots):
                        return False
                except (OSError, RuntimeError):
                    return False
    return True


def scrubbed_env() -> dict[str, str]:
    blocked = ("KEY", "TOKEN", "SECRET", "PASSWORD", "CREDENTIAL", "AUTH")
    return {key: value for key, value in os.environ.items() if not any(word in key.upper() for word in blocked)}


async def run_process(
    command: str | list[str],
    cwd: Path | None = None,
    timeout: float = 30,
    shell: bool = False,
    env: dict[str, str] | None = None,
) -> dict[str, object]:
    kwargs = {
        "cwd": str(cwd) if cwd else None,
        "env": env or scrubbed_env(),
        "stdout": asyncio.subprocess.PIPE,
        "stderr": asyncio.subprocess.PIPE,
        "start_new_session": True,
    }
    if shell:
        process = await asyncio.create_subprocess_exec("/bin/bash", "-c", command, **kwargs)
    else:
        process = await asyncio.create_subprocess_exec(*command, **kwargs)
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        try:
            os.killpg(process.pid, 15)
        except ProcessLookupError:
            pass
        stdout, stderr = await process.communicate()
        return {
            "stdout": stdout.decode("utf-8", "replace")[-20000:],
            "stderr": (stderr.decode("utf-8", "replace") + "\nCommand timed out")[-20000:],
            "exit_code": 124,
            "timed_out": True,
        }
    return {
        "stdout": stdout.decode("utf-8", "replace")[-20000:],
        "stderr": stderr.decode("utf-8", "replace")[-20000:],
        "exit_code": process.returncode,
        "timed_out": False,
    }


def public_url(url: str) -> str:
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("Only public HTTP(S) URLs are supported")
    if parsed.username or parsed.password:
        raise ValueError("Credentials in URLs are not allowed")
    addresses = socket.getaddrinfo(parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)
    for address in addresses:
        ip = ipaddress.ip_address(address[4][0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved or ip.is_unspecified:
            raise ValueError("Private, loopback, and link-local addresses are blocked")
    return url
