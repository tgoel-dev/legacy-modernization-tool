"""Command-line entry point.

    python -m app.main serve                 # web UI: SFTP folders, upload, Evaluate button, README, reports
    python -m app.main watch                 # headless: poll the SFTP inbox forever
    python -m app.main run-once              # process whatever is in the inbox now
    python -m app.main upload <project_dir>  # zip a legacy project and upload it to the inbox
    python -m app.main evaluate <job_id>     # re-run tests/load test/report for a job (no agent)
    python -m app.main report [<job_id>]     # rebuild one job's report, or the history report
    python -m app.main jobs                  # list jobs
"""

from __future__ import annotations

import argparse
import logging
import sys
import tempfile
from pathlib import Path

from . import __version__
from .config import Settings
from .database import Database
from .orchestrator import Orchestrator
from .reporting import compile_report, render_history
from .sftp_watcher import make_transport, zip_directory


def _orchestrator(settings: Settings) -> Orchestrator:
    # One connection per SFTP operation: long jobs must survive idle-connection drops.
    return Orchestrator(settings, make_transport(settings, per_call=True), Database(settings.database_path))


def _legacy_root(job_dir: Path) -> Path:
    legacy = job_dir / "legacy"
    candidates = [p.parent for p in legacy.rglob("modernize.yaml")]
    if not candidates:
        raise SystemExit(f"No modernize.yaml found under {legacy}")
    return min(candidates, key=lambda p: len(p.parts))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="modernizer", description=f"Legacy Modernization Tool {__version__}")
    parser.add_argument("--transport", choices=["sftp", "local"], help="override TRANSPORT")
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sv = sub.add_parser("serve")
    sv.add_argument("--host", help="override WEB_HOST")
    sv.add_argument("--port", type=int, help="override WEB_PORT")
    sub.add_parser("watch")
    sub.add_parser("run-once")
    up = sub.add_parser("upload")
    up.add_argument("project_dir", type=Path)
    ev = sub.add_parser("evaluate")
    ev.add_argument("job_id")
    ev.add_argument("--upload", action="store_true", help="re-upload the job output to the outbox")
    rp = sub.add_parser("report")
    rp.add_argument("job_id", nargs="?")
    sub.add_parser("jobs")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    for noisy in ("paramiko", "httpx", "httpx2", "anthropic"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    settings = Settings.from_env()
    if args.transport:
        settings.transport = args.transport
    settings.ensure_dirs()

    if args.cmd == "serve":
        from .web import serve  # imports the markdown renderer only when needed

        settings.web_host = args.host or settings.web_host
        settings.web_port = args.port or settings.web_port
        try:
            serve(settings)
        except KeyboardInterrupt:
            pass
        return 0

    if args.cmd == "watch":
        try:
            _orchestrator(settings).watch()
        except KeyboardInterrupt:
            pass
        return 0

    if args.cmd == "run-once":
        jobs = _orchestrator(settings).poll_once()
        print("\n".join(jobs) if jobs else "Inbox has no ready items.")
        return 0

    if args.cmd == "upload":
        src = args.project_dir.resolve()
        if not (src / "modernize.yaml").is_file():
            raise SystemExit(f"{src} has no modernize.yaml manifest")
        transport = make_transport(settings)
        with tempfile.TemporaryDirectory() as tmp:
            remote = transport.upload_to_inbox(zip_directory(src, Path(tmp) / f"{src.name}.zip"))
        transport.close()
        print(f"Uploaded to {remote}")
        return 0

    db = Database(settings.database_path)

    if args.cmd == "evaluate":
        job_dir = settings.workspaces_dir / args.job_id
        orch = Orchestrator(settings, make_transport(settings) if args.upload else None, db)  # type: ignore[arg-type]
        report = orch.evaluate_job(args.job_id, _legacy_root(job_dir), job_dir / "output", run_agent=False)
        db.update_job(args.job_id, status="completed", summary=orch._summary(report))
        if args.upload:
            print("Uploaded to", orch.transport.upload_dir(job_dir / "output", orch._outbox_name(args.job_id, report)))
        print(f"{report['verdict']}: {job_dir / 'output' / 'report.html'}")
        return 0

    if args.cmd == "report":
        if args.job_id:
            out = settings.workspaces_dir / args.job_id / "output"
            job = db.get_job(args.job_id) or {}
            # Keep the job's real outcome; a failed job must not turn into "NO TESTS".
            status = "failed" if job.get("status") == "failed" else "completed"
            compile_report(out, args.job_id, status, job.get("error"))
            print(out / "report.html")
        else:
            print(render_history(db.list_jobs(), settings.reports_dir / "history.md"))
        return 0

    if args.cmd == "jobs":
        for j in db.list_jobs():
            print(f"{j['id']:45} {j['status']:10} {j.get('project') or '':15} "
                  f"{j.get('legacy_version') or '?'} -> {j.get('modern_version') or '?'}")
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
