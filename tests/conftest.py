from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.config import Settings  # noqa: E402

FIXTURE_MODERN = ROOT / "tests" / "fixtures" / "modern_payroll"
EXAMPLE_LEGACY = ROOT / "examples" / "legacy-payroll"


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        transport="local",
        local_inbox=tmp_path / "sftp" / "inbox",
        local_outbox=tmp_path / "sftp" / "outbox",
        workspaces_dir=tmp_path / "workspaces",
        database_path=tmp_path / "data" / "test.db",
        reports_dir=tmp_path / "data" / "reports",
        instructions_file=ROOT / "instructions" / "MODERNIZATION_STANDARDS.md",
        load_iterations=6,
        load_concurrency=2,
        test_timeout=60,
    )


def _block(**kw: Any) -> SimpleNamespace:
    return SimpleNamespace(**kw)


def _response(content: list[SimpleNamespace], stop_reason: str) -> SimpleNamespace:
    return SimpleNamespace(
        content=content,
        stop_reason=stop_reason,
        model="claude-opus-5-5",
        usage=SimpleNamespace(input_tokens=1000, output_tokens=200,
                              cache_read_input_tokens=500, cache_creation_input_tokens=0),
    )


class ScriptedModel:
    """Stands in for the Claude API: replays a fixed tool-use conversation that writes the
    reference modern payroll fixture through the agent's real tools."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        files = sorted(p for p in FIXTURE_MODERN.rglob("*") if p.is_file() and "__pycache__" not in p.parts)
        writes = [
            _block(type="tool_use", id=f"w{i}", name="write_file",
                   input={"path": p.relative_to(FIXTURE_MODERN).as_posix(), "content": p.read_text(encoding="utf-8")})
            for i, p in enumerate(files)
        ]
        self.script = [
            _response([_block(type="text", text="Exploring."),
                       _block(type="tool_use", id="t1", name="read_file", input={"root": "legacy", "path": "modernize.yaml"}),
                       _block(type="tool_use", id="t2", name="read_file", input={"root": "legacy", "path": "payroll.py"})],
                      "tool_use"),
            # an attempted sandbox escape and a malformed call must come back as errors
            _response([_block(type="tool_use", id="bad1", name="read_file", input={"root": "legacy", "path": "../../secret"}),
                       _block(type="tool_use", id="bad2", name="write_file", input={"path": "x.py"})],
                      "tool_use"),
            _response(writes, "tool_use"),
            _response([_block(type="tool_use", id="r1", name="run_command",
                              input={"cwd": "output", "command": '{python} main.py "{legacy}/tests/inputs/01_basic.csv"'})],
                      "tool_use"),
            _response([_block(type="text", text="Modernized payroll into src/payroll with typed dataclasses.")],
                      "end_turn"),
        ]

    def __call__(self, **params: Any) -> SimpleNamespace:
        self.calls.append({**params, "messages": list(params["messages"])})  # snapshot
        return self.script[len(self.calls) - 1]


@pytest.fixture
def scripted_model() -> ScriptedModel:
    return ScriptedModel()
