"""LMT web UI: see the SFTP folders, upload a project, start a job, read the README and report.

    python -m app.main serve        # http://127.0.0.1:8080

Endpoints (all JSON unless noted):
    GET  /                              the single-page UI (app/static/index.html)
    GET  /api/state                     SFTP folders, recent jobs, the running job
    POST /api/upload?batch=&path=       stage one file (raw request body)
    POST /api/upload/commit?batch=&name=  zip the staged files if needed and upload to the SFTP inbox
    POST /api/jobs?item=<inbox item>    start document → modernize → deploy → test → report
    GET  /api/jobs/<id>                 job status, plus whether the README and report exist
    GET  /jobs/<id>/readme              README.md rendered as HTML
    GET  /jobs/<id>/files/<path>        any file from the job's output folder

POST requests must carry an ``X-LMT: 1`` header. Browsers will not send a custom header
cross-site without a CORS preflight, which this server never approves, so other websites
cannot start jobs. Requests whose Host header is not in WEB_ALLOWED_HOSTS are rejected,
which blocks DNS-rebinding. There is no login: bind the port to localhost only.
"""

from __future__ import annotations

import json
import logging
import mimetypes
import re
import shutil
import tempfile
import threading
import zipfile
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, unquote, urlsplit

import markdown

from . import __version__
from .agent import ModelCall
from .config import Settings
from .database import Database
from .manifest import LEGACY_MANIFEST
from .orchestrator import README_REL, Orchestrator
from .sftp_watcher import Transport, make_transport, zip_directory

log = logging.getLogger(__name__)

STATIC = Path(__file__).resolve().parent / "static"
BATCH_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
# Files from a job are model- or legacy-written: never let them run scripts.
SAFE_CSP = "default-src 'none'; style-src 'unsafe-inline'; img-src data:; base-uri 'none'; form-action 'none'"
README_PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>README</title>
<style>
:root{{--ink:#1d1d1b;--muted:#6b6b66;--line:#e3e2dc;--code:#f3f2ee}}
@media (prefers-color-scheme:dark){{:root{{--ink:#ecebe6;--muted:#a3a29b;--line:#34332f;--code:#262624}}}}
body{{margin:0;padding:8px 28px 40px;color:var(--ink);font:15px/1.6 system-ui,-apple-system,"Segoe UI",sans-serif;max-width:900px}}
h1{{font-size:24px}}h2{{font-size:19px;margin-top:28px;border-bottom:1px solid var(--line);padding-bottom:4px}}h3{{font-size:16px}}
code{{background:var(--code);padding:1px 5px;border-radius:4px;font-size:13px}}
pre{{background:var(--code);padding:12px;border-radius:8px;overflow-x:auto}}pre code{{padding:0;background:none}}
table{{border-collapse:collapse;margin:12px 0}}th,td{{border:1px solid var(--line);padding:6px 10px;text-align:left;vertical-align:top}}
th{{background:var(--code)}}a{{color:inherit}}blockquote{{color:var(--muted);border-left:3px solid var(--line);margin:0;padding-left:12px}}
</style></head><body>{body}</body></html>"""


class ApiError(Exception):
    def __init__(self, status: HTTPStatus, message: str) -> None:
        super().__init__(message)
        self.status = status


def _safe_rel(rel: str) -> Path:
    """A relative upload path with no traversal, drive letters or empty parts."""
    parts = [p for p in rel.replace("\\", "/").split("/") if p not in ("", ".")]
    if not parts or any(p == ".." or ":" in p for p in parts):
        raise ApiError(HTTPStatus.BAD_REQUEST, f"invalid path: {rel!r}")
    return Path(*parts)


def _zip_has_manifest(path: Path) -> bool:
    try:
        with zipfile.ZipFile(path) as zf:
            return any(Path(n).name == LEGACY_MANIFEST and len(Path(n).parts) <= 2 for n in zf.namelist())
    except zipfile.BadZipFile:
        raise ApiError(HTTPStatus.BAD_REQUEST, f"{path.name} is not a valid zip file") from None


class LMTApp:
    """Everything the HTTP handler needs, kept separate from HTTP so it is easy to test."""

    def __init__(self, settings: Settings, db: Database | None = None, model_call: ModelCall | None = None,
                 transport_factory: Callable[[], Transport] | None = None) -> None:
        self.settings = settings
        self.db = db or Database(settings.database_path)
        self.model_call = model_call
        self.transport: Transport = (transport_factory or (lambda: make_transport(settings, per_call=True)))()
        self._lock = threading.Lock()
        self.running: str | None = None
        self.threads: list[threading.Thread] = []

    # ------------------------------------------------------------------ state
    def state(self) -> dict[str, Any]:
        try:
            sftp, sftp_error = self.transport.listing(), None
        except Exception as exc:  # show the error in the UI instead of failing the page
            log.warning("SFTP listing failed: %s", exc)
            sftp, sftp_error = {}, f"{type(exc).__name__}: {exc}"
        return {
            "version": __version__,
            "transport": self.settings.transport,
            "execution": self.settings.execution,
            "model": self.settings.model,
            "sftp": sftp,
            "sftp_error": sftp_error,
            "running": self.running,
            "jobs": [self._job_view(j) for j in self.db.list_jobs(25)],
        }

    def _out_dir(self, job_id: str) -> Path:
        if not BATCH_RE.match(job_id.replace(".", "_")):
            raise ApiError(HTTPStatus.NOT_FOUND, "unknown job")
        return self.settings.workspaces_dir / job_id / "output"

    def _job_view(self, job: dict[str, Any]) -> dict[str, Any]:
        out = self.settings.workspaces_dir / job["id"] / "output"
        summary = json.loads(job["summary_json"]) if job.get("summary_json") else None
        return {
            "id": job["id"], "item": job["inbox_item"], "project": job.get("project"),
            "legacy_version": job.get("legacy_version"), "modern_version": job.get("modern_version"),
            "status": job["status"], "error": job.get("error"), "outbox": job.get("outbox_path"),
            "created_at": job["created_at"], "finished_at": job.get("finished_at"),
            "verdict": (summary or {}).get("verdict"),
            "readme_ready": (out / README_REL).is_file(),
            "report_ready": (out / "report.html").is_file(),
        }

    def job(self, job_id: str) -> dict[str, Any]:
        self._out_dir(job_id)
        job = self.db.get_job(job_id)
        if job is None:
            raise ApiError(HTTPStatus.NOT_FOUND, "unknown job")
        return self._job_view(job)

    # ------------------------------------------------------------------ uploads
    def stage(self, batch: str, rel: str, data: bytes) -> dict[str, Any]:
        if not BATCH_RE.match(batch):
            raise ApiError(HTTPStatus.BAD_REQUEST, "invalid batch id")
        target = self.settings.staging_dir / batch / _safe_rel(rel)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        return {"staged": _safe_rel(rel).as_posix(), "bytes": len(data)}

    def commit(self, batch: str, name: str | None = None) -> dict[str, Any]:
        """Push a staged batch to the SFTP inbox. A single .zip goes as-is; anything else is
        zipped into one project archive first."""
        if not BATCH_RE.match(batch):
            raise ApiError(HTTPStatus.BAD_REQUEST, "invalid batch id")
        root = self.settings.staging_dir / batch
        files = [p for p in root.rglob("*") if p.is_file()] if root.is_dir() else []
        if not files:
            raise ApiError(HTTPStatus.BAD_REQUEST, "nothing staged for this batch")
        try:
            with tempfile.TemporaryDirectory() as tmp:
                if len(files) == 1 and files[0].suffix.lower() == ".zip":
                    archive = files[0]
                    has_manifest = _zip_has_manifest(archive)
                else:
                    # A folder upload arrives as <folder>/...; loose files get the given name.
                    entries = list(root.iterdir())
                    src = entries[0] if len(entries) == 1 and entries[0].is_dir() else root
                    default = src.name if src is not root else "project"
                    project = re.sub(r"[^A-Za-z0-9._-]+", "-", name or default).strip("-.") or "project"
                    archive = zip_directory(src, Path(tmp) / f"{project}.zip", arc_root=project)
                    has_manifest = (src / LEGACY_MANIFEST).is_file()
                remote = self.transport.upload_to_inbox(archive)
        finally:
            shutil.rmtree(root, ignore_errors=True)
        result: dict[str, Any] = {"uploaded": remote, "item": Path(archive).name}
        if not has_manifest:
            result["warning"] = (f"No {LEGACY_MANIFEST} at the project root: the job will fail until "
                                 "the project describes how to run it and where its tests are.")
        return result

    # ------------------------------------------------------------------ jobs
    def start_job(self, item_name: str, wait: bool = False) -> str:
        with self._lock:
            if self.running:
                raise ApiError(HTTPStatus.CONFLICT, f"job {self.running} is still running")
            item = next((i for i in self.transport.list_ready() if i.name == item_name), None)
            if item is None:
                raise ApiError(HTTPStatus.NOT_FOUND, f"{item_name!r} is not a ready item in the inbox")
            orch = Orchestrator(self.settings, self.transport, self.db, model_call=self.model_call)
            job_id = orch.register(item)
            self.running = job_id

        def work() -> None:
            try:
                orch.process(item, job_id)
            except Exception:
                log.exception("job %s crashed", job_id)
            finally:
                self.running = None

        thread = threading.Thread(target=work, name=f"job-{job_id}", daemon=True)
        self.threads.append(thread)
        thread.start()
        if wait:
            thread.join()
        return job_id

    # ------------------------------------------------------------------ files
    def job_file(self, job_id: str, rel: str) -> Path:
        base = self._out_dir(job_id).resolve()
        target = (base / _safe_rel(rel)).resolve()
        if not target.is_relative_to(base) or not target.is_file():
            raise ApiError(HTTPStatus.NOT_FOUND, "file not found")
        return target

    def readme_html(self, job_id: str) -> str:
        path = self.job_file(job_id, README_REL)
        md = markdown.Markdown(extensions=["tables", "fenced_code", "sane_lists"])
        # Show raw HTML in the README as text instead of passing it through.
        md.preprocessors.deregister("html_block")
        md.inlinePatterns.deregister("html")
        return README_PAGE.format(body=md.convert(path.read_text(encoding="utf-8")))


# --------------------------------------------------------------------------- HTTP


def make_handler(app: LMTApp) -> type[BaseHTTPRequestHandler]:
    allowed_hosts = {h.strip().lower() for h in app.settings.web_allowed_hosts.split(",") if h.strip()}
    max_bytes = app.settings.max_upload_mb * 1_048_576

    class Handler(BaseHTTPRequestHandler):
        server_version = f"LMT/{__version__}"

        def log_message(self, fmt: str, *args: Any) -> None:
            log.debug("%s - %s", self.address_string(), fmt % args)

        # ---------------------------------------------------------- responses
        def _send(self, status: int, body: bytes, ctype: str, csp: str | None = None) -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            if csp:
                self.send_header("Content-Security-Policy", csp)
            self.end_headers()
            self.wfile.write(body)

        def _json(self, data: Any, status: int = 200) -> None:
            self._send(status, json.dumps(data, default=str).encode(), "application/json")

        def _guard(self, post: bool) -> None:
            host = (self.headers.get("Host") or "").rsplit(":", 1)[0].strip("[]").lower()
            if allowed_hosts and host not in allowed_hosts:
                raise ApiError(HTTPStatus.FORBIDDEN, "host not allowed")
            if post and self.headers.get("X-LMT") != "1":
                raise ApiError(HTTPStatus.FORBIDDEN, "missing X-LMT header")

        def _dispatch(self, post: bool) -> None:
            try:
                self._guard(post)
                url = urlsplit(self.path)
                query = {k: v[-1] for k, v in parse_qs(url.query).items()}
                (self._post if post else self._get)(unquote(url.path), query)
            except ApiError as exc:
                self._json({"error": str(exc)}, exc.status)
            except Exception as exc:
                log.exception("request failed: %s", self.path)
                self._json({"error": f"{type(exc).__name__}: {exc}"}, 500)

        def do_GET(self) -> None:  # noqa: N802
            self._dispatch(post=False)

        def do_POST(self) -> None:  # noqa: N802
            self._dispatch(post=True)

        # ---------------------------------------------------------- routes
        def _get(self, path: str, query: dict[str, str]) -> None:
            if path in ("/", "/index.html"):
                self._send(200, (STATIC / "index.html").read_bytes(), "text/html; charset=utf-8")
            elif path == "/api/state":
                self._json(app.state())
            elif m := re.fullmatch(r"/api/jobs/([^/]+)", path):
                self._json(app.job(m.group(1)))
            elif m := re.fullmatch(r"/jobs/([^/]+)/readme", path):
                self._send(200, app.readme_html(m.group(1)).encode(), "text/html; charset=utf-8", SAFE_CSP)
            elif m := re.fullmatch(r"/jobs/([^/]+)/files/(.+)", path):
                target = app.job_file(m.group(1), m.group(2))
                ctype = mimetypes.guess_type(target.name)[0] or "text/plain"
                if not ctype.startswith(("text/html", "application/json", "image/")):
                    ctype = "text/plain"  # .md, .out, .py, logs: show as text
                if ctype.startswith("text/"):
                    ctype += "; charset=utf-8"
                self._send(200, target.read_bytes(), ctype, SAFE_CSP)
            else:
                raise ApiError(HTTPStatus.NOT_FOUND, "not found")

        def _post(self, path: str, query: dict[str, str]) -> None:
            if path == "/api/upload":
                length = int(self.headers.get("Content-Length") or 0)
                if length > max_bytes:
                    raise ApiError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                                   f"file is larger than MAX_UPLOAD_MB={app.settings.max_upload_mb}")
                self._json(app.stage(query.get("batch", ""), query.get("path", ""), self.rfile.read(length)))
            elif path == "/api/upload/commit":
                self._json(app.commit(query.get("batch", ""), query.get("name")))
            elif path == "/api/jobs":
                self._json({"job_id": app.start_job(query.get("item", ""))}, 202)
            else:
                raise ApiError(HTTPStatus.NOT_FOUND, "not found")

    return Handler


def make_server(app: LMTApp, host: str | None = None, port: int | None = None) -> ThreadingHTTPServer:
    host = host if host is not None else app.settings.web_host
    port = port if port is not None else app.settings.web_port
    server = ThreadingHTTPServer((host, port), make_handler(app))
    server.daemon_threads = True
    return server


def serve(settings: Settings) -> None:
    app = LMTApp(settings)
    server = make_server(app)
    host, port = server.server_address[:2]
    log.info("LMT %s UI on http://%s:%s (transport=%s, execution=%s)",
             __version__, "localhost" if host in ("0.0.0.0", "127.0.0.1") else host, port,
             settings.transport, settings.execution)
    try:
        server.serve_forever()
    finally:
        server.server_close()

