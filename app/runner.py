"""Run the legacy and the modernized system on every test file, save outputs, collect metrics."""

from __future__ import annotations

import difflib
import platform
import shlex
import subprocess
import sys
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Protocol

import psutil

from .manifest import SystemSpec


@dataclass
class Execution:
    exit_code: int | None
    duration_ms: float
    peak_memory_mb: float | None
    stdout: bytes
    stderr: bytes
    timed_out: bool = False

    @property
    def ok(self) -> bool:
        return self.exit_code == 0 and not self.timed_out


def build_command(spec: SystemSpec, input_path: Path) -> str:
    quoted_input = f'"{input_path}"' if sys.platform == "win32" else shlex.quote(str(input_path))
    return (
        spec.run.replace("{input}", quoted_input)
        .replace("{python}", f'"{sys.executable}"')
        .replace("{root}", str(spec.root))
    )


def _peak_rss(proc: psutil.Process) -> int:
    total = 0
    try:
        procs = [proc, *proc.children(recursive=True)]
    except psutil.Error:
        return 0
    for p in procs:
        try:
            total += p.memory_info().rss
        except psutil.Error:
            pass
    return total


def execute(spec: SystemSpec, input_path: Path, timeout: float, sample_memory: bool = True) -> Execution:
    """Run one invocation. Wall-clock time and (sampled) peak RSS of the process tree."""
    command = build_command(spec, input_path)
    stdin_data = input_path.read_bytes() if spec.stdin else None
    start = time.perf_counter()
    proc = subprocess.Popen(
        command,
        shell=True,
        cwd=spec.root,
        stdin=subprocess.PIPE if spec.stdin else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    peak = 0
    stop = threading.Event()

    def sampler() -> None:
        nonlocal peak
        try:
            ps = psutil.Process(proc.pid)
        except psutil.Error:
            return
        while not stop.is_set():
            peak = max(peak, _peak_rss(ps))
            stop.wait(0.005)

    thread = threading.Thread(target=sampler, daemon=True) if sample_memory else None
    if thread:
        thread.start()
    timed_out = False
    try:
        out, err = proc.communicate(input=stdin_data, timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill_tree(proc.pid)
        out, err = proc.communicate()
    duration = (time.perf_counter() - start) * 1000
    stop.set()
    if thread:
        thread.join(timeout=1)
    return Execution(
        exit_code=None if timed_out else proc.returncode,
        duration_ms=round(duration, 2),
        peak_memory_mb=round(peak / 1_048_576, 2) if sample_memory and peak else None,
        stdout=out,
        stderr=err,
        timed_out=timed_out,
    )


def _kill_tree(pid: int) -> None:
    try:
        parent = psutil.Process(pid)
        for child in parent.children(recursive=True):
            child.kill()
        parent.kill()
    except psutil.Error:
        pass


def normalize(data: bytes) -> str:
    text = data.decode("utf-8", errors="replace").replace("\r\n", "\n")
    return "\n".join(line.rstrip() for line in text.strip().split("\n"))


def compare(legacy: bytes, modern: bytes) -> tuple[str, str]:
    """Return (status, unified diff). Status: identical | equivalent | different."""
    if legacy == modern:
        return "identical", ""
    a, b = normalize(legacy), normalize(modern)
    if a == b:
        return "equivalent", ""
    diff = difflib.unified_diff(a.split("\n"), b.split("\n"), "legacy", "modern", lineterm="", n=2)
    return "different", "\n".join(list(diff)[:200])


@dataclass
class TestCaseResult:
    test: str
    legacy: dict[str, Any]
    modern: dict[str, Any]
    status: str
    diff: str = ""


class Runnable(Protocol):
    """Anything that can run one test input: a local process or a deployed container (see deploy.py)."""

    def execute(self, input_path: Path, timeout: float, sample_memory: bool = True) -> Execution: ...


@dataclass
class TestSuiteResult:
    cases: list[TestCaseResult] = field(default_factory=list)
    # Docker runs have no per-process memory sample; the container's peak is used instead.
    container_peak_mb: dict[str, float | None] = field(default_factory=dict)

    def summary(self) -> dict[str, Any]:
        n = len(self.cases)
        passed = sum(c.status in {"identical", "equivalent"} for c in self.cases)

        def stats(system: str) -> dict[str, Any]:
            runs = [getattr(c, system) for c in self.cases]
            times = [r["duration_ms"] for r in runs]
            mems = [r["peak_memory_mb"] for r in runs if r["peak_memory_mb"] is not None]
            return {
                "total_ms": round(sum(times), 2),
                "mean_ms": round(sum(times) / len(times), 2) if times else None,
                "max_ms": max(times) if times else None,
                "peak_memory_mb": max(mems) if mems else self.container_peak_mb.get(system),
                "failures": sum(not r["ok"] for r in runs),
            }

        legacy, modern = stats("legacy"), stats("modern")
        speedup = None
        if legacy["total_ms"] and modern["total_ms"]:
            speedup = round(legacy["total_ms"] / modern["total_ms"], 3)
        return {
            "tests": n,
            "passed": passed,
            "failed": n - passed,
            "parity_pct": round(100 * passed / n, 1) if n else None,
            "legacy": legacy,
            "modern": modern,
            "speedup": speedup,
        }

    def to_dict(self) -> dict[str, Any]:
        return {"summary": self.summary(), "cases": [asdict(c) for c in self.cases]}


def _record(ex: Execution, out_file: Path) -> dict[str, Any]:
    out_file.write_bytes(ex.stdout)
    if ex.stderr:
        out_file.with_suffix(out_file.suffix + ".err").write_bytes(ex.stderr)
    return {
        "exit_code": ex.exit_code,
        "ok": ex.ok,
        "timed_out": ex.timed_out,
        "duration_ms": ex.duration_ms,
        "peak_memory_mb": ex.peak_memory_mb,
        "output_bytes": len(ex.stdout),
        "output_file": out_file.as_posix(),
    }


def run_setup(spec: SystemSpec, timeout: float) -> dict[str, Any] | None:
    if not spec.setup:
        return None
    start = time.perf_counter()
    proc = subprocess.run(spec.setup.replace("{python}", f'"{sys.executable}"'), shell=True,
                          cwd=spec.root, capture_output=True, timeout=timeout)
    return {
        "command": spec.setup,
        "exit_code": proc.returncode,
        "duration_ms": round((time.perf_counter() - start) * 1000, 2),
        "stderr_tail": proc.stderr.decode("utf-8", "replace")[-2000:],
    }


def run_test_suite(legacy: Runnable, modern: Runnable, test_files: list[Path],
                   results_dir: Path, timeout: float) -> TestSuiteResult:
    """Run every test file through both systems; outputs land in results_dir/{legacy,modern}/."""
    legacy_dir, modern_dir = results_dir / "legacy", results_dir / "modern"
    legacy_dir.mkdir(parents=True, exist_ok=True)
    modern_dir.mkdir(parents=True, exist_ok=True)
    suite = TestSuiteResult()
    for test in test_files:
        out_name = test.name + ".out"
        lx = legacy.execute(test, timeout)
        mx = modern.execute(test, timeout)
        status, diff = compare(lx.stdout, mx.stdout)
        # Failing on bad input is fine as long as both systems fail the same way.
        if lx.ok != mx.ok or lx.exit_code != mx.exit_code:
            status = "error"
        suite.cases.append(TestCaseResult(
            test=test.name,
            legacy=_record(lx, legacy_dir / out_name),
            modern=_record(mx, modern_dir / out_name),
            status=status,
            diff=diff,
        ))
    return suite


def runtime_version(spec: SystemSpec) -> str | None:
    """Version string of the runtime a system uses (manifest 'runtime_version' command)."""
    if not spec.runtime_version_cmd:
        return None
    try:
        proc = subprocess.run(spec.runtime_version_cmd.replace("{python}", f'"{sys.executable}"'),
                              shell=True, cwd=spec.root, capture_output=True, timeout=30)
        return (proc.stdout or proc.stderr).decode("utf-8", "replace").strip() or None
    except (subprocess.TimeoutExpired, OSError):
        return None


def host_info() -> dict[str, Any]:
    return {
        "platform": platform.platform(),
        "machine": platform.machine(),
        "cpu_count": psutil.cpu_count(logical=True),
        "memory_gb": round(psutil.virtual_memory().total / 1_073_741_824, 1),
        "python": platform.python_version(),
    }
