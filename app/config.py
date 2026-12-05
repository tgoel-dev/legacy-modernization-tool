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
    documentation_file: Path = field(
        default_factory=lambda: PROJECT_ROOT / "instructions" / "DOCUMENTATION_STANDARDS.md"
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
    # Run the agent's commands as this OS user (POSIX only). In Docker this is an
    # unprivileged user that cannot reach the Docker socket.
    agent_command_user: str = ""

    # --- evaluation ------------------------------------------------------------
    test_timeout: int = 120
    load_iterations: int = 50
    load_concurrency: int = 4
    # "local": run both systems as host processes. "docker": build an image per system,
    # deploy it as a container and run every test inside it.
    execution: str = "local"
    docker_bin: str = "docker"
    docker_default_image: str = "python:3.13-slim"
    docker_network: str = "none"
    docker_cleanup: bool = True

    # --- web UI ----------------------------------------------------------------
    web_host: str = "127.0.0.1"
    web_port: int = 8080
    web_allowed_hosts: str = "localhost,127.0.0.1"
    max_upload_mb: int = 200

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
            documentation_file=_env_path("DOCUMENTATION_FILE", d.documentation_file),
            workspaces_dir=_env_path("WORKSPACES_DIR", d.workspaces_dir),
            database_path=_env_path("DATABASE_PATH", d.database_path),
            reports_dir=_env_path("REPORTS_DIR", d.reports_dir),
            model=os.environ.get("CLAUDE_MODEL", d.model),
            effort=os.environ.get("CLAUDE_EFFORT", d.effort),
            max_tokens=int(os.environ.get("CLAUDE_MAX_TOKENS", d.max_tokens)),
            max_agent_turns=int(os.environ.get("MAX_AGENT_TURNS", d.max_agent_turns)),
            agent_allow_commands=_env_bool("AGENT_ALLOW_COMMANDS", d.agent_allow_commands),
            agent_command_timeout=int(os.environ.get("AGENT_COMMAND_TIMEOUT", d.agent_command_timeout)),
            agent_command_user=os.environ.get("AGENT_COMMAND_USER", d.agent_command_user),
            test_timeout=int(os.environ.get("TEST_TIMEOUT", d.test_timeout)),
            load_iterations=int(os.environ.get("LOAD_ITERATIONS", d.load_iterations)),
            load_concurrency=int(os.environ.get("LOAD_CONCURRENCY", d.load_concurrency)),
            execution=os.environ.get("EXECUTION", d.execution).lower(),
            docker_bin=os.environ.get("DOCKER_BIN", d.docker_bin),
            docker_default_image=os.environ.get("DOCKER_DEFAULT_IMAGE", d.docker_default_image),
            docker_network=os.environ.get("DOCKER_NETWORK", d.docker_network),
            docker_cleanup=_env_bool("DOCKER_CLEANUP", d.docker_cleanup),
            web_host=os.environ.get("WEB_HOST", d.web_host),
            web_port=int(os.environ.get("WEB_PORT", d.web_port)),
            web_allowed_hosts=os.environ.get("WEB_ALLOWED_HOSTS", d.web_allowed_hosts),
            max_upload_mb=int(os.environ.get("MAX_UPLOAD_MB", d.max_upload_mb)),
        )

    @property
    def staging_dir(self) -> Path:
        """Browser uploads wait here until they are pushed to the SFTP inbox."""
        return self.workspaces_dir / "_staging"

    def ensure_dirs(self) -> None:
        for p in (self.workspaces_dir, self.staging_dir, self.database_path.parent, self.reports_dir):
            p.mkdir(parents=True, exist_ok=True)
        if self.transport == "local":
            self.local_inbox.mkdir(parents=True, exist_ok=True)
            self.local_outbox.mkdir(parents=True, exist_ok=True)
