"""Runtime configuration, read from environment variables (and an optional .env file)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _load_dotenv(path: Path) -> None:
    """Minimal .env loader: KEY=VALUE lines, '#' comments. Existing env vars win."""
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        value = value.strip().strip('"').strip("'")
        os.environ.setdefault(key.strip(), value)


def _env_bool(name: str, default: bool) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _env_path(name: str, default: Path) -> Path:
    value = os.environ.get(name)
    path = Path(value) if value else default
    return path if path.is_absolute() else (PROJECT_ROOT / path)


@dataclass
class Settings:
    # --- transport -------------------------------------------------------------
    # "sftp": talk to the SFTP server (docker-compose service). "local": use the
    # same inbox/outbox folders directly on disk (they are the SFTP volume mounts).
    transport: str = "sftp"
    sftp_host: str = "127.0.0.1"
    sftp_port: int = 2222
    sftp_user: str = "legacy"
    sftp_password: str = ""
    sftp_key_file: str = ""
    sftp_known_hosts: str = ""
    sftp_inbox: str = "upload/inbox"
    sftp_outbox: str = "upload/outbox"
    local_inbox: Path = field(default_factory=lambda: PROJECT_ROOT / "sftp" / "inbox")
    local_outbox: Path = field(default_factory=lambda: PROJECT_ROOT / "sftp" / "outbox")
    poll_interval: float = 10.0

    # --- paths -----------------------------------------------------------------
    instructions_file: Path = field(
        default_factory=lambda: PROJECT_ROOT / "instructions" / "MODERNIZATION_STANDARDS.md"
    )
    workspaces_dir: Path = field(default_factory=lambda: PROJECT_ROOT / "workspaces")
    database_path: Path = field(default_factory=lambda: PROJECT_ROOT / "data" / "modernizer.db")
    reports_dir: Path = field(default_factory=lambda: PROJECT_ROOT / "data" / "reports")

    # --- agent -----------------------------------------------------------------
    model: str = "claude-opus-5-5"
    effort: str = "high"
    max_tokens: int = 64000
    max_agent_turns: int = 200
    agent_allow_commands: bool = True
    agent_command_timeout: int = 300

    # --- evaluation ------------------------------------------------------------
    test_timeout: int = 120
    load_iterations: int = 50
    load_concurrency: int = 4

    @classmethod
    def from_env(cls) -> "Settings":
        _load_dotenv(PROJECT_ROOT / ".env")
        d = cls()
        return cls(
            transport=os.environ.get("TRANSPORT", d.transport).lower(),
            sftp_host=os.environ.get("SFTP_HOST", d.sftp_host),
            sftp_port=int(os.environ.get("SFTP_PORT", d.sftp_port)),
            sftp_user=os.environ.get("SFTP_USER", d.sftp_user),
            sftp_password=os.environ.get("SFTP_PASSWORD", d.sftp_password),
            sftp_key_file=os.environ.get("SFTP_KEY_FILE", d.sftp_key_file),
            sftp_known_hosts=os.environ.get("SFTP_KNOWN_HOSTS", d.sftp_known_hosts),
            sftp_inbox=os.environ.get("SFTP_INBOX", d.sftp_inbox),
            sftp_outbox=os.environ.get("SFTP_OUTBOX", d.sftp_outbox),
            local_inbox=_env_path("LOCAL_INBOX", d.local_inbox),
            local_outbox=_env_path("LOCAL_OUTBOX", d.local_outbox),
            poll_interval=float(os.environ.get("POLL_INTERVAL", d.poll_interval)),
            instructions_file=_env_path("INSTRUCTIONS_FILE", d.instructions_file),
            workspaces_dir=_env_path("WORKSPACES_DIR", d.workspaces_dir),
            database_path=_env_path("DATABASE_PATH", d.database_path),
            reports_dir=_env_path("REPORTS_DIR", d.reports_dir),
            model=os.environ.get("CLAUDE_MODEL", d.model),
            effort=os.environ.get("CLAUDE_EFFORT", d.effort),
            max_tokens=int(os.environ.get("CLAUDE_MAX_TOKENS", d.max_tokens)),
            max_agent_turns=int(os.environ.get("MAX_AGENT_TURNS", d.max_agent_turns)),
            agent_allow_commands=_env_bool("AGENT_ALLOW_COMMANDS", d.agent_allow_commands),
            agent_command_timeout=int(os.environ.get("AGENT_COMMAND_TIMEOUT", d.agent_command_timeout)),
            test_timeout=int(os.environ.get("TEST_TIMEOUT", d.test_timeout)),
            load_iterations=int(os.environ.get("LOAD_ITERATIONS", d.load_iterations)),
            load_concurrency=int(os.environ.get("LOAD_CONCURRENCY", d.load_concurrency)),
        )

    def ensure_dirs(self) -> None:
        for p in (self.workspaces_dir, self.database_path.parent, self.reports_dir):
            p.mkdir(parents=True, exist_ok=True)
        if self.transport == "local":
            self.local_inbox.mkdir(parents=True, exist_ok=True)
            self.local_outbox.mkdir(parents=True, exist_ok=True)
