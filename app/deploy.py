"""Deploy a system so the test suite and the load test can run against it.

Two backends share one interface (``up`` / ``execute`` / ``runtime_version`` / ``down``):

* ``LocalSystem``  - runs the system's command as a process on this machine.
* ``DockerSystem`` - builds an image for the project, starts it as a long-lived
  container (no network by default), copies the legacy test inputs into it and runs
  every test with ``docker exec``. Works from inside the LMT container too, because
  ``docker build`` and ``docker cp`` stream files from the client side.

``EXECUTION=docker`` selects the Docker backend.
"""

from __future__ import annotations

import logging
import os
import re
import shlex
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Protocol

from .config import Settings
from .manifest import SystemSpec
from .runner import Execution, execute, run_setup, runtime_version

log = logging.getLogger(__name__)

CONTAINER_INPUTS = "/lmt-inputs"
CONTAINER_WORKDIR = "/app"


class DeploymentError(RuntimeError):
    pass


class System(Protocol):
    def up(self) -> None: ...
    def execute(self, input_path: Path, timeout: float, sample_memory: bool = True) -> Execution: ...
    def runtime_version(self) -> str | None: ...
    def peak_memory_mb(self) -> float | None: ...
    def describe(self) -> dict[str, Any]: ...
    def down(self) -> None: ...


# --------------------------------------------------------------------------- local


class LocalSystem:
    def __init__(self, spec: SystemSpec) -> None:
        self.spec = spec
        self.setup: dict[str, Any] | None = None

    def up(self) -> None:
        self.setup = run_setup(self.spec, 600)

    def execute(self, input_path: Path, timeout: float, sample_memory: bool = True) -> Execution:
        return execute(self.spec, input_path, timeout, sample_memory)

    def runtime_version(self) -> str | None:
        return runtime_version(self.spec)

    def peak_memory_mb(self) -> float | None:
        return None  # measured per run instead

    def describe(self) -> dict[str, Any]:
        return {"mode": "local", "setup": self.setup}

    def down(self) -> None:
        pass


# --------------------------------------------------------------------------- docker

Runner = Callable[..., subprocess.CompletedProcess]


def _default_runner(args: list[str], input: bytes | None = None, timeout: float | None = None,
                    ) -> subprocess.CompletedProcess:
    return subprocess.run(args, input=input, capture_output=True, timeout=timeout)


def docker_name(job_id: str, label: str) -> str:
    """Image and container name: lowercase, Docker-safe, unique per job."""
    slug = re.sub(r"[^a-z0-9_.-]+", "-", job_id.lower()).strip("-.") or "job"
    return f"lmt-{slug[:60]}-{label}"


def docker_version(settings: Settings, runner: Runner = _default_runner) -> str | None:
    try:
        proc = runner([settings.docker_bin, "version", "--format", "{{.Server.Version}}"], timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout.decode("utf-8", "replace").strip() or None


class DockerSystem:
    def __init__(self, spec: SystemSpec, label: str, job_id: str, tests_dir: Path, settings: Settings,
                 log_dir: Path, runner: Runner = _default_runner) -> None:
        self.spec = spec
        self.label = label
        self.tests_dir = tests_dir
        self.settings = settings
        self.log_dir = log_dir
        self.run = runner
        self.name = docker_name(job_id, label)
        self.base_image = None if spec.dockerfile else (spec.docker_image or settings.docker_default_image)
        # A generated Dockerfile puts the project in /app; a project's own Dockerfile
        # decides its WORKDIR, so commands run wherever the image says.
        self.workdir = None if spec.dockerfile else CONTAINER_WORKDIR
        self.info: dict[str, Any] = {"mode": "docker", "image": self.name, "base_image": self.base_image,
                                     "dockerfile": spec.dockerfile or "generated", "network": settings.docker_network}
        self._started = False
        self._built = False

    # ------------------------------------------------------------------ helpers
    def _docker(self, *args: str, input: bytes | None = None, timeout: float | None = 600,
                check: bool = True) -> subprocess.CompletedProcess:
        cmd = [self.settings.docker_bin, *args]
        try:
            proc = self.run(cmd, input=input, timeout=timeout)
        except FileNotFoundError as exc:
            raise DeploymentError(f"Docker CLI not found ({self.settings.docker_bin}); "
                                  "install it or set EXECUTION=local") from exc
        if check and proc.returncode != 0:
            err = (proc.stderr or b"").decode("utf-8", "replace").strip()[-2000:]
            raise DeploymentError(f"`docker {args[0]}` failed for the {self.label} system: {err}")
        return proc

    def generated_dockerfile(self) -> str:
        lines = [f"FROM {self.base_image}", f"WORKDIR {CONTAINER_WORKDIR}", "COPY . ."]
        if self.spec.setup:
            lines.append(f"RUN {self.spec.setup.replace('{python}', 'python')}")
        return "\n".join(lines) + "\n"

    def command(self, input_path: Path) -> str:
        rel = input_path.resolve().relative_to(self.tests_dir.resolve()).as_posix()
        return (self.spec.run.replace("{input}", shlex.quote(f"{CONTAINER_INPUTS}/{rel}"))
                .replace("{python}", "python")
                .replace("{root}", self.workdir or "."))

    def _exec_args(self, command: str, stdin: bool = False) -> list[str]:
        args = ["exec"]
        if stdin:
            args.append("-i")
        if self.workdir:
            args += ["-w", self.workdir]
        return [*args, self.name, "sh", "-c", command]

    # ------------------------------------------------------------------ lifecycle
    def up(self) -> None:
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.down()  # leftovers from an earlier run of the same job
        start = time.perf_counter()
        with tempfile.TemporaryDirectory() as tmp:
            if self.spec.dockerfile:
                dockerfile = self.spec.root / self.spec.dockerfile
                if not dockerfile.is_file():
                    raise DeploymentError(f"{self.label}: Dockerfile not found: {self.spec.dockerfile}")
            else:
                dockerfile = Path(tmp) / "Dockerfile"
                dockerfile.write_text(self.generated_dockerfile(), encoding="utf-8")
            (self.log_dir / f"{self.label}.Dockerfile").write_text(dockerfile.read_text(encoding="utf-8"),
                                                                   encoding="utf-8")
            proc = self._docker("build", "-t", self.name, "-f", str(dockerfile), str(self.spec.root), check=False)
        build_log = (proc.stdout or b"") + (proc.stderr or b"")
        (self.log_dir / f"{self.label}_build.log").write_bytes(build_log)
        if proc.returncode != 0:
            tail = build_log.decode("utf-8", "replace").strip()[-2000:]
            raise DeploymentError(f"Image build failed for the {self.label} system:\n{tail}")
        self._built = True
        self.info["build_seconds"] = round(time.perf_counter() - start, 2)
        inspect = self._docker("image", "inspect", "--format", "{{.Id}}", self.name, check=False)
        self.info["image_id"] = inspect.stdout.decode().strip()[:19] or None

        self._docker("run", "-d", "--name", self.name, "--network", self.settings.docker_network,
                     "--entrypoint", "tail", self.name, "-f", "/dev/null")
        self._started = True
        if self.tests_dir.is_dir():
            # "<dir>/." copies the directory's contents into the (new) target directory
            self._docker("cp", os.path.join(str(self.tests_dir), "."), f"{self.name}:{CONTAINER_INPUTS}")
        log.info("deployed %s system as container %s", self.label, self.name)

    def execute(self, input_path: Path, timeout: float, sample_memory: bool = True) -> Execution:
        stdin_data = input_path.read_bytes() if self.spec.stdin else None
        args = [self.settings.docker_bin, *self._exec_args(self.command(input_path), self.spec.stdin)]
        start = time.perf_counter()
        try:
            proc = self.run(args, input=stdin_data, timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            return Execution(None, round((time.perf_counter() - start) * 1000, 2), None,
                             exc.stdout or b"", exc.stderr or b"", timed_out=True)
        return Execution(proc.returncode, round((time.perf_counter() - start) * 1000, 2), None,
                         proc.stdout, proc.stderr)

    def runtime_version(self) -> str | None:
        if not self.spec.runtime_version_cmd:
            return None
        cmd = self.spec.runtime_version_cmd.replace("{python}", "python")
        proc = self._docker(*self._exec_args(cmd), timeout=60, check=False)
        return (proc.stdout or proc.stderr).decode("utf-8", "replace").strip() or None

    def peak_memory_mb(self) -> float | None:
        """Peak memory of the whole container since it started (cgroup v2)."""
        proc = self._docker("exec", self.name, "cat", "/sys/fs/cgroup/memory.peak", timeout=30, check=False)
        try:
            return round(int(proc.stdout.decode().strip()) / 1_048_576, 2)
        except ValueError:
            return None

    def describe(self) -> dict[str, Any]:
        return dict(self.info)

    def down(self) -> None:
        if self._started or not self._built:
            self._docker("rm", "-f", self.name, timeout=60, check=False)
            self._started = False
        if self._built and self.settings.docker_cleanup:
            self._docker("rmi", "-f", self.name, timeout=120, check=False)
            self._built = False


def make_system(spec: SystemSpec, label: str, job_id: str, tests_dir: Path, settings: Settings,
                log_dir: Path) -> System:
    if settings.execution == "docker":
        return DockerSystem(spec, label, job_id, tests_dir, settings, log_dir)
    if settings.execution == "local":
        return LocalSystem(spec)
    raise ValueError(f"Unknown EXECUTION {settings.execution!r} (expected 'local' or 'docker')")
