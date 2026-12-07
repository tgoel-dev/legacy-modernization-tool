"""Project manifests: how to run a system and where its test inputs live.

Legacy upload  -> ``modernize.yaml`` at the project root (written by whoever uploads).
Modern output  -> ``modernized.yaml`` at the output root (written by the agent).

Example ``modernize.yaml``::

    name: payroll
    version: 1.4.2
    run: python payroll.py {input}   # {input} = absolute path of a test file
    stdin: false                     # true = feed the test file on stdin instead
    tests:
      dir: tests/inputs
      pattern: "*.csv"
    load_test:
      iterations: 50
      concurrency: 4
    docker:                          # used when EXECUTION=docker
      image: python:3.13-slim        # base image for the generated Dockerfile
      # dockerfile: Dockerfile       # or: build the project's own Dockerfile instead

``modernized.yaml`` uses the same ``name``/``version``/``run``/``stdin``/``docker`` keys
plus an optional ``setup`` command run once before testing (inside the image build
when EXECUTION=docker).

Command placeholders: ``{input}``, ``{python}`` (the tool's interpreter), ``{root}``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

LEGACY_MANIFEST = "modernize.yaml"
MODERN_MANIFEST = "modernized.yaml"


class ManifestError(ValueError):
    pass


@dataclass
class SystemSpec:
    name: str
    version: str
    run: str
    root: Path
    stdin: bool = False
    setup: str | None = None
    runtime_version_cmd: str | None = None
    docker_image: str | None = None   # base image for a generated Dockerfile
    dockerfile: str | None = None     # project-relative Dockerfile to build instead


@dataclass
class LegacyManifest:
    system: SystemSpec
    tests_dir: Path
    tests_pattern: str = "*"
    load_iterations: int | None = None
    load_concurrency: int | None = None
    raw: dict[str, Any] = field(default_factory=dict)

    def test_files(self) -> list[Path]:
        if not self.tests_dir.is_dir():
            return []
        return sorted(p for p in self.tests_dir.glob(self.tests_pattern) if p.is_file())


def _read_yaml(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise ManifestError(f"Missing manifest: {path.name} (expected at {path})")
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        raise ManifestError(f"{path.name} must be a YAML mapping")
    return data


def _system(data: dict[str, Any], root: Path, source: str) -> SystemSpec:
    run = data.get("run")
    if not run or not isinstance(run, str):
        raise ManifestError(f"{source}: 'run' command is required")
    docker = data.get("docker") or {}
    if not isinstance(docker, dict):
        raise ManifestError(f"{source}: 'docker' must be a mapping")
    return SystemSpec(
        name=str(data.get("name") or root.name),
        version=str(data.get("version") or "0.0.0"),
        run=run,
        root=root,
        stdin=bool(data.get("stdin", False)),
        setup=data.get("setup") or None,
        runtime_version_cmd=data.get("runtime_version") or None,
        docker_image=docker.get("image") or None,
        dockerfile=docker.get("dockerfile") or None,
    )


def load_legacy(root: Path) -> LegacyManifest:
    data = _read_yaml(root / LEGACY_MANIFEST)
    tests = data.get("tests") or {}
    load = data.get("load_test") or {}
    return LegacyManifest(
        system=_system(data, root, LEGACY_MANIFEST),
        tests_dir=root / str(tests.get("dir", "tests")),
        tests_pattern=str(tests.get("pattern", "*")),
        load_iterations=load.get("iterations"),
        load_concurrency=load.get("concurrency"),
        raw=data,
    )


def load_modern(root: Path) -> SystemSpec:
    return _system(_read_yaml(root / MODERN_MANIFEST), root, MODERN_MANIFEST)
