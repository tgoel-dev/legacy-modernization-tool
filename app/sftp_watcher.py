"""Inbox/outbox transport over SFTP (or the same folders on local disk).

An inbox item is ready for processing when it is either
  * a ``.zip`` archive of the legacy project, or
  * a directory containing a ``.ready`` marker file (upload the marker last).

Processed items are moved to ``<inbox>/processed/`` (or ``<inbox>/failed/``) so they
are never picked up twice. Results are uploaded as a directory into the outbox.
"""

from __future__ import annotations

import logging
import posixpath
import shutil
import stat
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from .config import Settings

log = logging.getLogger(__name__)

READY_MARKER = ".ready"
ARCHIVE_DIRS = {"processed", "failed"}


@dataclass(frozen=True)
class InboxItem:
    name: str          # file/dir name inside the inbox
    is_archive: bool   # True for .zip, False for a ready directory


class Transport(Protocol):
    def list_ready(self) -> list[InboxItem]: ...
    def download(self, item: InboxItem, dest: Path) -> Path: ...
    def upload_dir(self, local_dir: Path, remote_name: str) -> str: ...
    def archive(self, item: InboxItem, ok: bool) -> None: ...
    def upload_to_inbox(self, local_path: Path) -> str: ...
    def close(self) -> None: ...


def extract_project(archive: Path, dest: Path) -> Path:
    """Extract a zip safely (no path traversal). If the archive has a single top-level
    folder, return that folder as the project root."""
    dest.mkdir(parents=True, exist_ok=True)
    root = dest.resolve()
    with zipfile.ZipFile(archive) as zf:
        for member in zf.infolist():
            target = (dest / member.filename).resolve()
            if not target.is_relative_to(root):
                raise ValueError(f"Unsafe path in archive: {member.filename}")
        zf.extractall(dest)
    entries = [p for p in dest.iterdir() if p.name != "__MACOSX"]
    if len(entries) == 1 and entries[0].is_dir():
        return entries[0]
    return dest


def zip_directory(src: Path, dest_zip: Path) -> Path:
    dest_zip.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(dest_zip, "w", zipfile.ZIP_DEFLATED) as zf:
        for path in sorted(src.rglob("*")):
            if path.is_file() and "__pycache__" not in path.parts:
                zf.write(path, Path(src.name) / path.relative_to(src))
    return dest_zip


# --------------------------------------------------------------------------- local


class LocalTransport:
    """Uses the inbox/outbox folders directly (they are the SFTP container's volumes)."""

    def __init__(self, settings: Settings) -> None:
        self.inbox = settings.local_inbox
        self.outbox = settings.local_outbox
        self.inbox.mkdir(parents=True, exist_ok=True)
        self.outbox.mkdir(parents=True, exist_ok=True)

    def list_ready(self) -> list[InboxItem]:
        items: list[InboxItem] = []
        for p in sorted(self.inbox.iterdir()):
            if p.name in ARCHIVE_DIRS or p.name.startswith("."):
                continue
            if p.is_file() and p.suffix.lower() == ".zip":
                items.append(InboxItem(p.name, True))
            elif p.is_dir() and (p / READY_MARKER).exists():
                items.append(InboxItem(p.name, False))
        return items

    def download(self, item: InboxItem, dest: Path) -> Path:
        src = self.inbox / item.name
        if item.is_archive:
            return extract_project(src, dest)
        target = dest / item.name
        shutil.copytree(src, target, ignore=shutil.ignore_patterns(READY_MARKER))
        return target

    def upload_dir(self, local_dir: Path, remote_name: str) -> str:
        target = self.outbox / remote_name
        if target.exists():
            shutil.rmtree(target)
        shutil.copytree(local_dir, target, ignore=shutil.ignore_patterns("__pycache__"))
        return str(target)

    def archive(self, item: InboxItem, ok: bool) -> None:
        folder = self.inbox / ("processed" if ok else "failed")
        folder.mkdir(exist_ok=True)
        target = folder / item.name
        if target.exists():
            shutil.rmtree(target) if target.is_dir() else target.unlink()
        shutil.move(str(self.inbox / item.name), str(target))

    def upload_to_inbox(self, local_path: Path) -> str:
        target = self.inbox / local_path.name
        shutil.copy2(local_path, target)
        return str(target)

    def close(self) -> None:
        pass


# --------------------------------------------------------------------------- sftp


class SftpTransport:
    def __init__(self, settings: Settings) -> None:
        import paramiko

        self.settings = settings
        self._ssh = paramiko.SSHClient()
        if settings.sftp_known_hosts:
            self._ssh.load_host_keys(settings.sftp_known_hosts)
            self._ssh.set_missing_host_key_policy(paramiko.RejectPolicy())
        else:
            self._ssh.load_system_host_keys()
            log.warning("SFTP_KNOWN_HOSTS not set; accepting unknown host keys (fine for local docker only)")
            self._ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        self._ssh.connect(
            hostname=settings.sftp_host,
            port=settings.sftp_port,
            username=settings.sftp_user,
            password=settings.sftp_password or None,
            key_filename=settings.sftp_key_file or None,
            look_for_keys=False,
            allow_agent=False,
            timeout=15,
        )
        self.sftp = self._ssh.open_sftp()
        self.inbox = settings.sftp_inbox.rstrip("/")
        self.outbox = settings.sftp_outbox.rstrip("/")

    # helpers -----------------------------------------------------------------
    def _exists(self, path: str) -> bool:
        try:
            self.sftp.stat(path)
            return True
        except FileNotFoundError:
            return False

    def _mkdirs(self, path: str) -> None:
        parts = path.strip("/").split("/")
        current = "/" if path.startswith("/") else ""
        for part in parts:
            current = posixpath.join(current, part) if current else part
            if not self._exists(current):
                self.sftp.mkdir(current)

    def _get_tree(self, remote: str, local: Path) -> None:
        local.mkdir(parents=True, exist_ok=True)
        for entry in self.sftp.listdir_attr(remote):
            rpath = posixpath.join(remote, entry.filename)
            if stat.S_ISDIR(entry.st_mode or 0):
                self._get_tree(rpath, local / entry.filename)
            elif entry.filename != READY_MARKER:
                self.sftp.get(rpath, str(local / entry.filename))

    def _rm_tree(self, remote: str) -> None:
        for entry in self.sftp.listdir_attr(remote):
            rpath = posixpath.join(remote, entry.filename)
            if stat.S_ISDIR(entry.st_mode or 0):
                self._rm_tree(rpath)
            else:
                self.sftp.remove(rpath)
        self.sftp.rmdir(remote)

    # transport API -------------------------------------------------------------
    def list_ready(self) -> list[InboxItem]:
        items: list[InboxItem] = []
        for entry in sorted(self.sftp.listdir_attr(self.inbox), key=lambda e: e.filename):
            name = entry.filename
            if name in ARCHIVE_DIRS or name.startswith("."):
                continue
            is_dir = stat.S_ISDIR(entry.st_mode or 0)
            if not is_dir and name.lower().endswith(".zip"):
                items.append(InboxItem(name, True))
            elif is_dir and self._exists(posixpath.join(self.inbox, name, READY_MARKER)):
                items.append(InboxItem(name, False))
        return items

    def download(self, item: InboxItem, dest: Path) -> Path:
        remote = posixpath.join(self.inbox, item.name)
        dest.mkdir(parents=True, exist_ok=True)
        if item.is_archive:
            local_zip = dest.parent / item.name
            self.sftp.get(remote, str(local_zip))
            return extract_project(local_zip, dest)
        target = dest / item.name
        self._get_tree(remote, target)
        return target

    def upload_dir(self, local_dir: Path, remote_name: str) -> str:
        remote_root = posixpath.join(self.outbox, remote_name)
        if self._exists(remote_root):
            self._rm_tree(remote_root)
        for path in sorted(local_dir.rglob("*")):
            if "__pycache__" in path.parts:
                continue
            rel = path.relative_to(local_dir).as_posix()
            rpath = posixpath.join(remote_root, rel)
            if path.is_dir():
                self._mkdirs(rpath)
            else:
                self._mkdirs(posixpath.dirname(rpath))
                self.sftp.put(str(path), rpath)
        return remote_root

    def archive(self, item: InboxItem, ok: bool) -> None:
        folder = posixpath.join(self.inbox, "processed" if ok else "failed")
        self._mkdirs(folder)
        target = posixpath.join(folder, item.name)
        if self._exists(target):
            st = self.sftp.stat(target)
            self._rm_tree(target) if stat.S_ISDIR(st.st_mode or 0) else self.sftp.remove(target)
        self.sftp.rename(posixpath.join(self.inbox, item.name), target)

    def upload_to_inbox(self, local_path: Path) -> str:
        # Upload under a temp name then rename, so the watcher never sees a partial zip.
        final = posixpath.join(self.inbox, local_path.name)
        tmp = posixpath.join(self.inbox, "." + local_path.name + ".part")
        self.sftp.put(str(local_path), tmp)
        self.sftp.rename(tmp, final)
        return final

    def close(self) -> None:
        self.sftp.close()
        self._ssh.close()


def make_transport(settings: Settings) -> Transport:
    if settings.transport == "local":
        return LocalTransport(settings)
    if settings.transport == "sftp":
        return SftpTransport(settings)
    raise ValueError(f"Unknown TRANSPORT {settings.transport!r} (expected 'sftp' or 'local')")
