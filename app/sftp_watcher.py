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
from typing import Any, Callable, Protocol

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
    def listing(self) -> dict[str, list[dict[str, Any]]]: ...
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


def zip_directory(src: Path, dest_zip: Path, arc_root: str | None = None) -> Path:
    """Zip ``src`` with every member under one top-level folder (``arc_root``, default src.name)."""
    dest_zip.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(dest_zip, "w", zipfile.ZIP_DEFLATED) as zf:
        for path in sorted(src.rglob("*")):
            if path.is_file() and "__pycache__" not in path.parts:
                zf.write(path, Path(arc_root or src.name) / path.relative_to(src))
    return dest_zip


def _entry(name: str, is_dir: bool, size: int | None, ready: bool = False) -> dict[str, Any]:
    return {"name": name, "type": "dir" if is_dir else "file", "size": None if is_dir else size, "ready": ready}


LISTED_FOLDERS = ("inbox", "inbox/processed", "inbox/failed", "outbox")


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

    def listing(self) -> dict[str, list[dict[str, Any]]]:
        """Top level of the inbox, its archive folders and the outbox, for the web UI."""
        ready = {i.name for i in self.list_ready()}
        out: dict[str, list[dict[str, Any]]] = {}
        for key in LISTED_FOLDERS:
            base = self.outbox if key == "outbox" else self.inbox / key.partition("/")[2]
            entries = []
            if base.is_dir():
                for p in sorted(base.iterdir()):
                    if p.name.startswith(".") or (key == "inbox" and p.name in ARCHIVE_DIRS):
                        continue
                    entries.append(_entry(p.name, p.is_dir(), p.stat().st_size, p.name in ready and key == "inbox"))
            out[key] = entries
        return out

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

    def listing(self) -> dict[str, list[dict[str, Any]]]:
        ready = {i.name for i in self.list_ready()}
        out: dict[str, list[dict[str, Any]]] = {}
        for key in LISTED_FOLDERS:
            base = self.outbox if key == "outbox" else posixpath.join(self.inbox, key.partition("/")[2]).rstrip("/")
            entries = []
            if self._exists(base):
                for e in sorted(self.sftp.listdir_attr(base), key=lambda e: e.filename):
                    if e.filename.startswith(".") or (key == "inbox" and e.filename in ARCHIVE_DIRS):
                        continue
                    entries.append(_entry(e.filename, stat.S_ISDIR(e.st_mode or 0), e.st_size,
                                          e.filename in ready and key == "inbox"))
            out[key] = entries
        return out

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


class PerCallTransport:
    """Opens a fresh connection for every operation and closes it afterwards.

    A modernization job can run for many minutes between downloading the project and
    uploading the results, and SFTP sessions drop when idle. Connecting per call means a
    dropped connection never breaks the next step, and makes the transport safe to use
    from the web UI's threads.
    """

    def __init__(self, factory: Callable[[], Transport]) -> None:
        self._factory = factory

    def _call(self, method: str, *args: Any) -> Any:
        transport = self._factory()
        try:
            return getattr(transport, method)(*args)
        finally:
            transport.close()

    def list_ready(self) -> list[InboxItem]:
        return self._call("list_ready")

    def listing(self) -> dict[str, list[dict[str, Any]]]:
        return self._call("listing")

    def download(self, item: InboxItem, dest: Path) -> Path:
        return self._call("download", item, dest)

    def upload_dir(self, local_dir: Path, remote_name: str) -> str:
        return self._call("upload_dir", local_dir, remote_name)

    def archive(self, item: InboxItem, ok: bool) -> None:
        self._call("archive", item, ok)

    def upload_to_inbox(self, local_path: Path) -> str:
        return self._call("upload_to_inbox", local_path)

    def close(self) -> None:
        pass


def make_transport(settings: Settings, per_call: bool = False) -> Transport:
    if per_call:
        return PerCallTransport(lambda: make_transport(settings))
    if settings.transport == "local":
        return LocalTransport(settings)
    if settings.transport == "sftp":
        return SftpTransport(settings)
    raise ValueError(f"Unknown TRANSPORT {settings.transport!r} (expected 'sftp' or 'local')")
