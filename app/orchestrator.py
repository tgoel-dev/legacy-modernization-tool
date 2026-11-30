"""End-to-end pipeline for one inbox item.

  inbox item ──► workspace/<job>/legacy
             ──► agent writes workspace/<job>/output/modernized
             ──► both systems run on every test file  (output/test_results/{legacy,modern})
             ──► load test both systems               (output/results/load.json)
             ──► reporting tool compiles report       (output/report.{json,md,html})
             ──► output uploaded to outbox/<project>_<legacy-ver>_to_<modern-ver>_<job>
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import shutil
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from . import __version__
from .agent import ModelCall, ModernizationAgent
from .config import Settings
from .database import Database
from .loadtest import load_test
from .manifest import ManifestError, load_legacy, load_modern
from .reporting import compile_report, render_history
from .runner import host_info, run_setup, run_test_suite, runtime_version
from .sftp_watcher import InboxItem, Transport

log = logging.getLogger(__name__)

TEXT_SUFFIXES = {".py", ".java", ".cs", ".js", ".ts", ".go", ".rb", ".php", ".c", ".cpp", ".h", ".cob", ".cbl",
                 ".cpy", ".pl", ".sh", ".bat", ".sql", ".vb", ".bas", ".f", ".for", ".f90", ".pas", ".rs", ".kt",
                 ".scala", ".toml", ".yaml", ".yml", ".json", ".xml", ".cfg", ".ini", ".md", ".txt"}


def _slug(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "-", text).strip("-") or "project"


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, default=str), encoding="utf-8")


def inventory(root: Path) -> dict[str, int]:
    files = lines = 0
    for p in root.rglob("*"):
        if p.is_file() and "__pycache__" not in p.parts and p.suffix.lower() in TEXT_SUFFIXES:
            files += 1
            try:
                lines += sum(1 for _ in p.open(encoding="utf-8", errors="replace"))
            except OSError:
                pass
    return {"files": files, "lines": lines}


class Orchestrator:
    def __init__(self, settings: Settings, transport: Transport, db: Database,
                 model_call: ModelCall | None = None) -> None:
        self.settings = settings
        self.transport = transport
        self.db = db
        self.agent = ModernizationAgent(settings, model_call)

    # ------------------------------------------------------------------ polling
    def poll_once(self) -> list[str]:
        job_ids = []
        for item in self.transport.list_ready():
            if self.db.was_processed(item.name):
                log.info("Skipping %s (already processed)", item.name)
                continue
            job_ids.append(self.process(item))
        return job_ids

    def watch(self) -> None:
        log.info("Watching inbox (%s transport) every %ss — Ctrl+C to stop",
                 self.settings.transport, self.settings.poll_interval)
        while True:
            try:
                self.poll_once()
            except Exception:  # keep the watcher alive on transient SFTP errors
                log.exception("Poll failed")
            time.sleep(self.settings.poll_interval)

    # ------------------------------------------------------------------ one job
    def process(self, item: InboxItem) -> str:
        job_id = f"{datetime.now():%Y%m%d-%H%M%S}-{_slug(Path(item.name).stem)[:40]}"
        job_dir = self.settings.workspaces_dir / job_id
        out_dir = job_dir / "output"
        results = out_dir / "results"
        self.db.create_job(job_id, item.name, __version__, self.settings.model)
        log.info("[%s] received %s", job_id, item.name)

        status, error, remote = "failed", None, None
        try:
            legacy_root = self.transport.download(item, job_dir / "legacy")
            self.db.update_job(job_id, status="downloaded")
            self.evaluate_job(job_id, legacy_root, out_dir, run_agent=True)
            status = "completed"
        except Exception as exc:
            log.exception("[%s] job failed", job_id)
            error = f"{type(exc).__name__}: {exc}"
        finally:
            report = compile_report(out_dir, job_id, status, error) if results.exists() else None
            if out_dir.exists():
                remote = self.transport.upload_dir(out_dir, self._outbox_name(job_id, report))
            self.transport.archive(item, ok=status == "completed")
            self.db.update_job(job_id, status=status, error=error, outbox_path=remote,
                               report_path=str(out_dir / "report.html") if report else None,
                               summary=self._summary(report))
            render_history(self.db.list_jobs(), self.settings.reports_dir / "history.md")
            log.info("[%s] %s -> %s", job_id, status.upper(), remote)
        return job_id

    def evaluate_job(self, job_id: str, legacy_root: Path, out_dir: Path, run_agent: bool = True) -> dict[str, Any]:
        """Agent (optional) → tests → load test → report. Re-runnable on an existing job."""
        results = out_dir / "results"
        modern_root = out_dir / "modernized"
        legacy = load_legacy(legacy_root)
        self.db.update_job(job_id, project=legacy.system.name, legacy_version=legacy.system.version)

        standards = self.settings.instructions_file.read_bytes()
        versions: dict[str, Any] = {
            "tool_version": __version__,
            "model": self.settings.model,
            "effort": self.settings.effort,
            "standards_file": self.settings.instructions_file.name,
            "standards_sha256": hashlib.sha256(standards).hexdigest(),
            "legacy": {"name": legacy.system.name, "version": legacy.system.version,
                       "run": legacy.system.run, "runtime": runtime_version(legacy.system)},
            "modern": {},
            "host": host_info(),
        }
        _write_json(results / "versions.json", versions)

        # 1) agent --------------------------------------------------------------
        if run_agent:
            if modern_root.exists():
                shutil.rmtree(modern_root)
            self.db.update_job(job_id, status="modernizing")
            log.info("[%s] agent modernizing %s %s", job_id, legacy.system.name, legacy.system.version)
            agent_result = self.agent.run(legacy_root, modern_root, log_path=out_dir / "agent_log.jsonl")
            _write_json(results / "agent.json", agent_result.to_dict())
            if not agent_result.success:
                raise RuntimeError(f"Agent failed: {agent_result.error}")

        try:
            modern = load_modern(modern_root)
        except ManifestError as exc:
            raise RuntimeError(f"Modernized project is not runnable: {exc}") from exc
        versions["modern"] = {"name": modern.name, "version": modern.version, "run": modern.run,
                              "runtime": runtime_version(modern), "setup": run_setup(modern, 600)}
        _write_json(results / "versions.json", versions)
        self.db.update_job(job_id, modern_version=modern.version)
        _write_json(results / "inventory.json",
                    {"legacy": inventory(legacy_root), "modern": inventory(modern_root)})

        # 2) functional tests through both systems --------------------------------
        tests = legacy.test_files()
        self.db.update_job(job_id, status="testing")
        log.info("[%s] running %d test files through both systems", job_id, len(tests))
        test_results_dir = out_dir / "test_results"
        if test_results_dir.exists():
            shutil.rmtree(test_results_dir)
        suite = run_test_suite(legacy.system, modern, tests, test_results_dir, self.settings.test_timeout)
        _write_json(results / "tests.json", suite.to_dict())

        # 3) load test --------------------------------------------------------------
        iterations = legacy.load_iterations or self.settings.load_iterations
        concurrency = legacy.load_concurrency or self.settings.load_concurrency
        log.info("[%s] load testing (%d runs, concurrency %d)", job_id, iterations, concurrency)
        load = {
            "legacy": load_test(legacy.system, tests, iterations, concurrency, self.settings.test_timeout),
            "modern": load_test(modern, tests, iterations, concurrency, self.settings.test_timeout),
        }
        _write_json(results / "load.json", load)
        self._store_metrics(job_id, suite.summary(), load)

        # 4) report -----------------------------------------------------------------
        return compile_report(out_dir, job_id)

    # ------------------------------------------------------------------ helpers
    def _outbox_name(self, job_id: str, report: dict[str, Any] | None) -> str:
        v = (report or {}).get("versions") or {}
        name = v.get("legacy", {}).get("name")
        if not name:
            return job_id
        return _slug(f"{name}_{v['legacy'].get('version')}_to_{v.get('modern', {}).get('version', 'x')}_{job_id}")

    @staticmethod
    def _summary(report: dict[str, Any] | None) -> dict[str, Any] | None:
        if not report:
            return None
        ts = report.get("tests", {}).get("summary", {})
        return {"tests": ts.get("tests"), "passed": ts.get("passed"), "verdict": report.get("verdict"),
                "test_speed": report.get("comparison", {}).get("test_speed")}

    def _store_metrics(self, job_id: str, summary: dict[str, Any], load: dict[str, Any]) -> None:
        rows: list[tuple[str, str, str, float | None, str]] = []
        for system in ("legacy", "modern"):
            s = summary.get(system, {})
            rows += [(system, "test", "total_ms", s.get("total_ms"), "ms"),
                     (system, "test", "mean_ms", s.get("mean_ms"), "ms"),
                     (system, "test", "peak_memory_mb", s.get("peak_memory_mb"), "MB")]
            lt = load.get(system, {})
            if not lt.get("skipped"):
                rows += [(system, "load", "throughput_per_sec", lt.get("throughput_per_sec"), "runs/s"),
                         (system, "load", "p95_ms", lt["latency_ms"]["p95"], "ms"),
                         (system, "load", "error_rate_pct", lt.get("error_rate_pct"), "%")]
        self.db.add_metrics(job_id, rows)
