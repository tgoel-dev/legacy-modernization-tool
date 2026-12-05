"""Docker deployment: the exact docker commands (with a fake docker CLI), plus a real
container run when a Docker daemon is available."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from app.deploy import DockerSystem, docker_name
from app.manifest import load_legacy
from app.runner import execute
from conftest import EXAMPLE_LEGACY


class FakeDocker:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.stdin: list[bytes | None] = []

    def __call__(self, args, input=None, timeout=None):
        self.calls.append(args)
        self.stdin.append(input)
        out = b"PAYROLL\n"
        if args[1:3] == ["image", "inspect"]:
            out = b"sha256:0123456789abcdef0123"
        elif args[1] == "exec" and "memory.peak" in args[-1]:
            out = b"52428800\n"
        return subprocess.CompletedProcess(args, 0, out, b"")


def test_docker_name_is_valid():
    assert docker_name("20261205-101010-123-Legacy Payroll.v2", "modern") == "lmt-20261205-101010-123-legacy-payroll.v2-modern"


def test_docker_lifecycle_commands(settings, tmp_path: Path):
    settings.execution = "docker"
    legacy = load_legacy(EXAMPLE_LEGACY)
    fake = FakeDocker()
    system = DockerSystem(legacy.system, "legacy", "job-1", legacy.tests_dir, settings, tmp_path, runner=fake)
    system.up()

    build = next(c for c in fake.calls if c[1] == "build")
    assert build[2:4] == ["-t", "lmt-job-1-legacy"] and build[-1] == str(EXAMPLE_LEGACY)
    assert (tmp_path / "legacy.Dockerfile").read_text().startswith("FROM python:3.13-slim\nWORKDIR /app\nCOPY . .")
    run = next(c for c in fake.calls if c[1] == "run")
    assert ["--network", "none"] == run[run.index("--network"):run.index("--network") + 2]
    cp = next(c for c in fake.calls if c[1] == "cp")
    assert cp[-1] == "lmt-job-1-legacy:/lmt-inputs"

    test = legacy.test_files()[0]
    ex = system.execute(test, timeout=30)
    assert ex.ok and ex.stdout == b"PAYROLL\n" and ex.peak_memory_mb is None
    assert fake.calls[-1][1:] == ["exec", "-w", "/app", "lmt-job-1-legacy", "sh", "-c",
                                  f"python payroll.py /lmt-inputs/{test.name}"]
    assert system.peak_memory_mb() == 50.0
    assert system.describe()["image_id"] == "sha256:0123456789ab"  # 12 hex digits

    system.down()
    assert fake.calls[-2][1:3] == ["rm", "-f"] and fake.calls[-1][1:3] == ["rmi", "-f"]


def test_docker_stdin_and_own_dockerfile(settings, tmp_path: Path):
    legacy = load_legacy(EXAMPLE_LEGACY)
    spec = legacy.system
    spec.stdin, spec.dockerfile, spec.run = True, "Dockerfile", "./app {input}"
    fake = FakeDocker()
    system = DockerSystem(spec, "modern", "j", legacy.tests_dir, settings, tmp_path, runner=fake)
    test = legacy.test_files()[0]
    system.execute(test, timeout=30)
    assert fake.calls[-1][1:4] == ["exec", "-i", "lmt-j-modern"]  # no -w: the image's WORKDIR applies
    assert fake.stdin[-1] == test.read_bytes()


def _docker_ready() -> bool:
    if not shutil.which("docker"):
        return False
    try:
        return subprocess.run(["docker", "info"], capture_output=True, timeout=20).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


@pytest.mark.skipif(not _docker_ready(), reason="Docker daemon not available")
def test_real_container_matches_local_run(settings, tmp_path: Path):
    settings.execution = "docker"
    legacy = load_legacy(EXAMPLE_LEGACY)
    system = DockerSystem(legacy.system, "legacy", "pytest-real", legacy.tests_dir, settings, tmp_path)
    try:
        system.up()
        assert system.runtime_version().startswith("Python 3.13")
        for test in legacy.test_files():
            in_docker = system.execute(test, timeout=60)
            local = execute(legacy.system, test, timeout=60)
            assert (in_docker.exit_code, in_docker.stdout.replace(b"\r\n", b"\n")) == \
                   (local.exit_code, local.stdout.replace(b"\r\n", b"\n")), test.name
        assert (system.peak_memory_mb() or 0) > 0
    finally:
        system.down()
