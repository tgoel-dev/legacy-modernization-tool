from __future__ import annotations

from pathlib import Path

from app.agent import ModernizationAgent
from conftest import EXAMPLE_LEGACY


def _tool_results(message: dict) -> dict[str, dict]:
    return {r["tool_use_id"]: r for r in message["content"]}


def test_agent_builds_modern_project(settings, scripted_model, tmp_path: Path):
    out = tmp_path / "modernized"
    result = ModernizationAgent(settings, scripted_model).run(EXAMPLE_LEGACY, out, tmp_path / "log.jsonl")

    assert result.success, result.error
    assert (out / "modernized.yaml").is_file()
    assert "src/payroll/core.py" in result.files_written
    assert result.turns == 5
    assert result.usage["output_tokens"] == 1000
    assert result.tool_calls["write_file"] >= 5
    assert "typed dataclasses" in result.summary


def test_agent_request_shape(settings, scripted_model, tmp_path: Path):
    ModernizationAgent(settings, scripted_model).run(EXAMPLE_LEGACY, tmp_path / "o")
    first = scripted_model.calls[0]
    assert first["model"] == "claude-opus-5-5"
    assert first["thinking"] == {"type": "adaptive"}
    assert "MODERNIZATION STANDARDS" in first["system"]
    assert "Behavioural parity" in first["system"]  # standards file content is in the prompt
    assert all(t["eager_input_streaming"] for t in first["tools"])
    assert {t["name"] for t in first["tools"]} >= {"read_file", "write_file", "run_command"}


def test_agent_rejects_escape_and_bad_input(settings, scripted_model, tmp_path: Path):
    ModernizationAgent(settings, scripted_model).run(EXAMPLE_LEGACY, tmp_path / "o")
    # Results for turn 2 are sent with request 3.
    results = _tool_results(scripted_model.calls[2]["messages"][-1])
    assert results["bad1"]["is_error"] and "escapes" in results["bad1"]["content"]
    assert results["bad2"]["is_error"] and "content" in results["bad2"]["content"]
    # The run_command result (sent with request 5) shows the modern system actually ran.
    run = _tool_results(scripted_model.calls[4]["messages"][-1])["r1"]["content"]
    assert "exit_code: 0" in run and "WEEKLY PAYROLL REPORT" in run


def test_agent_without_commands(settings, scripted_model, tmp_path: Path):
    settings.agent_allow_commands = False
    result = ModernizationAgent(settings, scripted_model).run(EXAMPLE_LEGACY, tmp_path / "o")
    names = {t["name"] for t in scripted_model.calls[0]["tools"]}
    assert "run_command" not in names
    run = _tool_results(scripted_model.calls[4]["messages"][-1])["r1"]
    assert run["is_error"]
    assert result.success  # the script still finishes and writes the manifest


def test_agent_failure_is_reported(settings, tmp_path: Path):
    def broken(**_):
        raise RuntimeError("no credentials")

    result = ModernizationAgent(settings, broken).run(EXAMPLE_LEGACY, tmp_path / "o")
    assert not result.success
    assert "no credentials" in result.error
