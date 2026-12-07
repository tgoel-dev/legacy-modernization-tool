from __future__ import annotations

import json
from pathlib import Path

from app.database import Database
from app.loadtest import percentile
from app.orchestrator import Orchestrator
from app.runner import compare
from app.sftp_watcher import LocalTransport, zip_directory
from conftest import EXAMPLE_LEGACY


def test_compare_statuses():
    assert compare(b"a\n", b"a\n")[0] == "identical"
    assert compare(b"a\r\n", b"a  \n")[0] == "equivalent"
    status, diff = compare(b"a\nb\n", b"a\nc\n")
    assert status == "different" and "-b" in diff and "+c" in diff


def test_percentile():
    assert percentile([1, 2, 3, 4], 50) == 2.5
    assert percentile([], 95) is None


def test_end_to_end_local(settings, scripted_model):
    settings.ensure_dirs()
    transport = LocalTransport(settings)
    zip_directory(EXAMPLE_LEGACY, settings.local_inbox / "legacy-payroll.zip")
    (settings.local_inbox / "notes.json").write_text("{}")  # not a ready item: ignored

    db = Database(settings.database_path)
    orch = Orchestrator(settings, transport, db, model_call=scripted_model)
    [job_id] = orch.poll_once()

    job = db.list_jobs()[0]
    assert job["status"] == "completed", job["error"]
    assert (job["legacy_version"], job["modern_version"]) == ("1.4.2", "2.0.0")

    # inbox item archived, so a second poll does nothing
    assert (settings.local_inbox / "processed" / "legacy-payroll.zip").is_file()
    assert orch.poll_once() == []

    outbox = settings.local_outbox / "payroll_1.4.2_to_2.0.0_" f"{job_id}"
    assert outbox.is_dir(), list(settings.local_outbox.iterdir())
    for rel in ("modernized/modernized.yaml", "report.html", "report.md", "report.json",
                "results/versions.json", "results/load.json", "agent_log.jsonl",
                "test_results/legacy/01_basic.csv.out", "test_results/modern/01_basic.csv.out",
                "test_results/legacy/04_empty.csv.out.err"):
        assert (outbox / rel).is_file(), rel

    report = json.loads((outbox / "report.json").read_text())
    assert report["verdict"] == "PASS"
    summary = report["tests"]["summary"]
    assert summary["tests"] == 5 and summary["passed"] == 5
    assert summary["legacy"]["total_ms"] > 0 and summary["modern"]["total_ms"] > 0
    assert report["load"]["legacy"]["iterations"] == 40  # manifest overrides settings
    # 04_empty exits 2 by design in both systems: 1 in every 5 invocations
    assert report["load"]["legacy"]["errors"] == report["load"]["modern"]["errors"] == 8
    assert report["versions"]["legacy"]["runtime"].startswith("Python")
    assert len(report["versions"]["standards_sha256"]) == 64
    assert (settings.reports_dir / "history.md").read_text().count(job_id) == 1

    # documentation step ran first, and its README was handed to the modernization agent
    assert (outbox / "documentation" / "README.md").read_text().startswith("# Weekly payroll calculator")
    assert report["documentation"]["success"] and report["documentation"]["turns"] == 3
    assert "Weekly payroll calculator" in scripted_model.calls[0]["messages"][0]["content"]
    assert "documentation/README.md" in (outbox / "report.md").read_text()
    assert report["versions"]["legacy"]["deployment"]["mode"] == "local"


def test_parity_gap_is_detected(settings, scripted_model, tmp_path: Path):
    """If the modern system diverges, the report must say so and keep the diff."""
    settings.ensure_dirs()
    transport = LocalTransport(settings)
    zip_directory(EXAMPLE_LEGACY, settings.local_inbox / "payroll.zip")
    db = Database(settings.database_path)
    orch = Orchestrator(settings, transport, db, model_call=scripted_model)
    [job_id] = orch.poll_once()

    out = settings.workspaces_dir / job_id / "output"
    core = out / "modernized" / "src" / "payroll" / "core.py"
    core.write_text(core.read_text().replace("PENSION_RATE = 0.04", "PENSION_RATE = 0.05"))
    legacy_root = next((settings.workspaces_dir / job_id / "legacy").rglob("modernize.yaml")).parent
    report = orch.evaluate_job(job_id, legacy_root, out, run_agent=False)

    assert report["verdict"] == "PARITY GAPS"
    different = [c for c in report["tests"]["cases"] if c["status"] == "different"]
    assert len(different) == 4 and different[0]["diff"]
    assert "Output differences" in (out / "report.md").read_text()


def test_failed_agent_marks_job_failed(settings):
    settings.ensure_dirs()
    zip_directory(EXAMPLE_LEGACY, settings.local_inbox / "payroll.zip")
    db = Database(settings.database_path)

    def no_api(**_):
        raise RuntimeError("AuthenticationError")

    orch = Orchestrator(settings, LocalTransport(settings), db, model_call=no_api)
    orch.poll_once()
    job = db.list_jobs()[0]
    assert job["status"] == "failed" and "Agent failed" in job["error"]
    assert (settings.local_inbox / "failed" / "payroll.zip").is_file()
    report = json.loads(next(settings.local_outbox.rglob("report.json")).read_text())
    assert report["verdict"] == "FAILED"
