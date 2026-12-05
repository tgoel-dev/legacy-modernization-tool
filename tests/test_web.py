"""The web UI over real HTTP: upload a folder, see it in the SFTP inbox, press Evaluate,
read the README, open the report. The Claude API is replaced by the scripted model."""

from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import quote

import pytest

from app.sftp_watcher import LocalTransport, zip_directory
from app.web import LMTApp, make_server
from conftest import EXAMPLE_LEGACY


@pytest.fixture
def server(settings, scripted_model):
    settings.ensure_dirs()
    app = LMTApp(settings, model_call=scripted_model, transport_factory=lambda: LocalTransport(settings))
    httpd = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield app, f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()
    httpd.server_close()
    for t in app.threads:
        t.join(timeout=60)


def call(url: str, data: bytes | None = None, headers: dict[str, str] | None = None,
         post: bool = False) -> tuple[int, dict[str, str], bytes]:
    hdrs = {"X-LMT": "1", **(headers or {})}
    req = urllib.request.Request(url, data=data if data is not None else (b"" if post else None),
                                 headers=hdrs, method="POST" if post or data is not None else "GET")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), exc.read()


def upload_folder(base: str, folder: Path, batch: str) -> dict:
    for f in sorted(folder.rglob("*")):
        if f.is_file() and "__pycache__" not in f.parts:
            rel = f"{folder.name}/{f.relative_to(folder).as_posix()}"
            status, _, _ = call(f"{base}/api/upload?batch={batch}&path={quote(rel)}", f.read_bytes())
            assert status == 200, rel
    status, _, body = call(f"{base}/api/upload/commit?batch={batch}", post=True)
    assert status == 200, body
    return json.loads(body)


def test_ui_page_and_guards(server):
    _, base = server
    status, headers, body = call(f"{base}/")
    assert status == 200 and b"Upload to SFTP inbox" in body
    # POSTs without the custom header (what a cross-site form would send) are refused
    req = urllib.request.Request(f"{base}/api/jobs?item=x.zip", data=b"", method="POST")
    with pytest.raises(urllib.error.HTTPError) as exc:
        urllib.request.urlopen(req, timeout=10)
    assert exc.value.code == 403
    # DNS-rebinding style Host header is refused
    assert call(f"{base}/api/state", headers={"Host": "evil.example"})[0] == 403
    # upload paths cannot escape the staging folder
    assert call(f"{base}/api/upload?batch=b1&path=../../x.py", b"x")[0] == 400
    assert call(f"{base}/api/jobs?item=missing.zip", post=True)[0] == 404


def test_zip_upload_without_manifest_warns(server, tmp_path):
    app, base = server
    bad = tmp_path / "notes"
    bad.mkdir()
    (bad / "readme.txt").write_text("no manifest here")
    archive = zip_directory(bad, tmp_path / "notes.zip")
    call(f"{base}/api/upload?batch=z1&path=notes.zip", archive.read_bytes())
    status, _, body = call(f"{base}/api/upload/commit?batch=z1", post=True)
    result = json.loads(body)
    assert status == 200 and result["item"] == "notes.zip" and "modernize.yaml" in result["warning"]
    assert (app.settings.local_inbox / "notes.zip").is_file()
    assert not (app.settings.staging_dir / "z1").exists()  # staging is cleaned up


def test_upload_evaluate_readme_report(server):
    app, base = server
    result = upload_folder(base, EXAMPLE_LEGACY, "batch-1")
    assert result["item"] == "legacy-payroll.zip" and "warning" not in result

    state = json.loads(call(f"{base}/api/state")[2])
    inbox = {e["name"]: e for e in state["sftp"]["inbox"]}
    assert inbox["legacy-payroll.zip"]["ready"] is True
    assert set(state["sftp"]) == {"inbox", "inbox/processed", "inbox/failed", "outbox"}

    status, _, body = call(f"{base}/api/jobs?item=legacy-payroll.zip", post=True)
    assert status == 202
    job_id = json.loads(body)["job_id"]
    # only one job at a time
    assert call(f"{base}/api/jobs?item=legacy-payroll.zip", post=True)[0] in (404, 409)

    deadline = time.time() + 120
    while True:
        job = json.loads(call(f"{base}/api/jobs/{job_id}")[2])
        if job["status"] in ("completed", "failed") or time.time() > deadline:
            break
        time.sleep(0.3)
    assert job["status"] == "completed", job["error"]
    assert job["readme_ready"] and job["report_ready"] and job["verdict"] == "PASS"

    status, headers, body = call(f"{base}/jobs/{job_id}/readme")
    assert status == 200 and b"<h1>Weekly payroll calculator</h1>" in body and b"<table>" in body
    assert "default-src 'none'" in headers["Content-Security-Policy"]
    assert b"<script>" not in body and b"&lt;script&gt;" in body  # raw HTML shown as text

    status, headers, body = call(f"{base}/jobs/{job_id}/files/report.html")
    assert status == 200 and headers["Content-Type"].startswith("text/html") and b"PASS" in body
    assert call(f"{base}/jobs/{job_id}/files/test_results/modern/01_basic.csv.out")[0] == 200
    assert call(f"{base}/jobs/{job_id}/files/..%2F..%2F..%2Fdata%2Ftest.db")[0] in (400, 404)

    state = json.loads(call(f"{base}/api/state")[2])
    assert [e["name"] for e in state["sftp"]["inbox/processed"]] == ["legacy-payroll.zip"]
    assert len(state["sftp"]["outbox"]) == 1 and state["running"] is None
