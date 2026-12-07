"""The LMT agent: a Claude tool-use loop over the legacy project.

It runs two tasks with the same tools and sandbox:
  * DOCUMENT  - explain what the legacy code does in a README.md (DOCUMENTATION_STANDARDS.md),
  * MODERNIZE - rewrite the project to MODERNIZATION_STANDARDS.md, using that README as context.

The agent gets:
  * the constant standards file (instructions/MODERNIZATION_STANDARDS.md) as its system prompt,
  * read-only access to the whole legacy project (list/read/search),
  * write access to the output directory only,
  * optionally, a sandboxed ``run_command`` so it can execute the legacy and modern
    systems to verify behaviour parity while it works.

The loop is hosted locally (Messages API) because the agent must operate directly
on files that arrived over SFTP and on the local runtimes used for evaluation.
"""

from __future__ import annotations

import fnmatch
import json
import logging
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

from .config import Settings
from .manifest import LEGACY_MANIFEST, MODERN_MANIFEST

log = logging.getLogger(__name__)

MAX_READ_CHARS = 200_000
MAX_CMD_OUTPUT = 20_000
SKIP_DIRS = {".git", "__pycache__", "node_modules", ".venv", "venv", ".idea", ".vs"}
FALLBACK_BETA = "server-side-fallback-2026-07-01"

AGENT_PREAMBLE = f"""You are a senior software engineer running an automated legacy-modernization job.

You work through tools only. Two roots exist:
  * "legacy" - the uploaded legacy project (read-only).
  * "output" - an empty directory where you build the modernized project (read/write).

Process:
1. Explore the legacy project thoroughly: read {LEGACY_MANIFEST} first (it says how the
   legacy system is run and where its test inputs are), then every source file you need.
2. Rewrite the system into "output" so that it follows the MODERNIZATION STANDARDS below.
3. Write "{MODERN_MANIFEST}" at the output root describing how to run the modernized system.
4. If run_command is available, run both systems on the legacy test inputs and compare
   outputs; fix any difference before finishing.
5. Finish with a short plain-text summary of what you changed and any known gaps.
   Do not stop early: the job is only done when the output project is complete.

Paths in tool calls are relative to the chosen root and always use forward slashes.
"""

DOCUMENT_PREAMBLE = f"""You are a senior software engineer documenting a legacy system before it is modernized.

You work through tools only. Two roots exist:
  * "legacy" - the uploaded legacy project (read-only).
  * "output" - an empty documentation folder (read/write).

Process:
1. Read {LEGACY_MANIFEST} first (how the system is run and where its test inputs are), then
   every source file. Do not guess: base every statement on code you have read.
2. If run_command is available, run the legacy system on a few of its test inputs so you can
   describe real behaviour and real output.
3. Write README.md at the output root, following the DOCUMENTATION STANDARDS below.
4. Finish with a two-sentence plain-text summary. Do not modify or rewrite the code.

Paths in tool calls are relative to the chosen root and always use forward slashes.
"""


@dataclass(frozen=True)
class AgentTask:
    name: str
    preamble: str
    heading: str            # heading the instruction file is placed under in the system prompt
    required_output: str    # the run fails unless the agent writes this file
    request: str            # first user message (the file listing is appended)


MODERNIZE = AgentTask(
    name="modernize", preamble=AGENT_PREAMBLE, heading="MODERNIZATION STANDARDS",
    required_output=MODERN_MANIFEST,
    request="Modernize the legacy project according to the standards.",
)
DOCUMENT = AgentTask(
    name="document", preamble=DOCUMENT_PREAMBLE, heading="DOCUMENTATION STANDARDS",
    required_output="README.md",
    request="Document what the legacy project does, according to the documentation standards.",
)

# --------------------------------------------------------------------------- tools

TOOLS: list[dict[str, Any]] = [
    {
        "name": "list_files",
        "description": "Recursively list files under a directory of the legacy project or the output project, with sizes.",
        "input_schema": {
            "type": "object",
            "properties": {
                "root": {"type": "string", "enum": ["legacy", "output"]},
                "path": {"type": "string", "description": "Directory relative to root. Use '.' for the root."},
            },
            "required": ["root", "path"],
            "additionalProperties": False,
        },
    },
    {
        "name": "read_file",
        "description": "Read a UTF-8 text file from the legacy project or the output project.",
        "input_schema": {
            "type": "object",
            "properties": {
                "root": {"type": "string", "enum": ["legacy", "output"]},
                "path": {"type": "string"},
            },
            "required": ["root", "path"],
            "additionalProperties": False,
        },
    },
    {
        "name": "search_files",
        "description": "Search text files for a substring (case-insensitive). Returns matching lines as path:line: text.",
        "input_schema": {
            "type": "object",
            "properties": {
                "root": {"type": "string", "enum": ["legacy", "output"]},
                "query": {"type": "string"},
                "glob": {"type": "string", "description": "Optional filename glob, e.g. '*.py'."},
            },
            "required": ["root", "query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "write_file",
        "description": "Create or overwrite a file in the output project. Parent directories are created automatically. Always pass the complete file contents.",
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "content": {"type": "string", "description": "Full file contents."},
            },
            "required": ["path", "content"],
            "additionalProperties": False,
        },
    },
    {
        "name": "delete_file",
        "description": "Delete a file from the output project.",
        "input_schema": {
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
            "additionalProperties": False,
        },
    },
]

RUN_COMMAND_TOOL: dict[str, Any] = {
    "name": "run_command",
    "description": (
        "Run a shell command with the working directory set to the legacy or output root. "
        "Use it to execute the legacy system, the modernized system, or the modern project's tests. "
        "Returns exit code, stdout and stderr (truncated). Placeholders: {python} = Python interpreter, "
        "{legacy} / {output} = absolute root paths."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "cwd": {"type": "string", "enum": ["legacy", "output"]},
            "command": {"type": "string"},
            "stdin_file": {"type": "string", "description": "Optional file (relative to cwd root) to pipe to stdin."},
        },
        "required": ["cwd", "command"],
        "additionalProperties": False,
    },
}


class ToolInputError(ValueError):
    pass


def _validate(tool: dict[str, Any], data: Any) -> dict[str, Any]:
    """Explicit schema check (eager input streaming means the API does not validate for us)."""
    schema = tool["input_schema"]
    if not isinstance(data, dict):
        raise ToolInputError("tool input must be a JSON object")
    for key in schema["required"]:
        if key not in data:
            raise ToolInputError(f"missing required field '{key}'")
    for key, value in data.items():
        prop = schema["properties"].get(key)
        if prop is None:
            raise ToolInputError(f"unexpected field '{key}'")
        if prop["type"] == "string" and not isinstance(value, str):
            raise ToolInputError(f"field '{key}' must be a string")
        if "enum" in prop and value not in prop["enum"]:
            raise ToolInputError(f"field '{key}' must be one of {prop['enum']}")
    return data


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    half = limit // 2
    return f"{text[:half]}\n... [{len(text) - limit} characters truncated] ...\n{text[-half:]}"


def command_identity(user: str) -> dict[str, Any]:
    """subprocess kwargs that run a command as ``user`` with that user's group only.

    ``user=`` alone keeps the parent's group (root), which would still open a
    group-readable Docker socket, so the group and supplementary groups are replaced too.
    """
    if not user:
        return {}
    import pwd  # POSIX only; AGENT_COMMAND_USER is unset on Windows

    entry = pwd.getpwnam(user)
    return {"user": entry.pw_uid, "group": entry.pw_gid, "extra_groups": []}


class Workspace:
    """Implements the tools with path sandboxing."""

    def __init__(self, legacy_root: Path, output_root: Path, settings: Settings) -> None:
        self.roots = {"legacy": legacy_root.resolve(), "output": output_root.resolve()}
        self.settings = settings
        self.files_written: set[str] = set()
        self.commands_run = 0

    def _resolve(self, root: str, rel: str) -> Path:
        base = self.roots[root]
        target = (base / rel.lstrip("/\\")).resolve()
        if not target.is_relative_to(base):
            raise ToolInputError(f"path escapes the {root} root: {rel}")
        return target

    def _walk(self, base: Path) -> list[Path]:
        out = []
        for p in sorted(base.rglob("*")):
            if p.is_file() and not (set(p.relative_to(base).parts) & SKIP_DIRS):
                out.append(p)
        return out

    def list_files(self, root: str, path: str) -> str:
        base = self._resolve(root, path)
        if not base.is_dir():
            return f"Not a directory: {path}"
        files = self._walk(base)
        if not files:
            return "(empty)"
        rootp = self.roots[root]
        return "\n".join(f"{p.relative_to(rootp).as_posix()}  ({p.stat().st_size} bytes)" for p in files[:2000])

    def read_file(self, root: str, path: str) -> str:
        target = self._resolve(root, path)
        if not target.is_file():
            return f"File not found: {path}"
        data = target.read_bytes()
        if b"\x00" in data[:4096]:
            return f"Binary file ({len(data)} bytes); not shown."
        return _truncate(data.decode("utf-8", errors="replace"), MAX_READ_CHARS)

    def search_files(self, root: str, query: str, glob: str | None = None) -> str:
        rootp = self.roots[root]
        q = query.lower()
        hits: list[str] = []
        for p in self._walk(rootp):
            if glob and not fnmatch.fnmatch(p.name, glob):
                continue
            try:
                lines = p.read_text(encoding="utf-8", errors="strict").splitlines()
            except (UnicodeDecodeError, OSError):
                continue
            for i, line in enumerate(lines, 1):
                if q in line.lower():
                    hits.append(f"{p.relative_to(rootp).as_posix()}:{i}: {line.strip()[:300]}")
                    if len(hits) >= 500:
                        return "\n".join(hits) + "\n... (more matches truncated)"
        return "\n".join(hits) or "No matches."

    def write_file(self, path: str, content: str) -> str:
        target = self._resolve("output", path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8", newline="\n")
        self.files_written.add(target.relative_to(self.roots["output"]).as_posix())
        return f"Wrote {path} ({len(content)} chars)."

    def delete_file(self, path: str) -> str:
        target = self._resolve("output", path)
        if not target.is_file():
            return f"File not found: {path}"
        target.unlink()
        self.files_written.discard(target.relative_to(self.roots["output"]).as_posix())
        return f"Deleted {path}."

    def run_command(self, cwd: str, command: str, stdin_file: str | None = None) -> str:
        command = (
            command.replace("{python}", f'"{sys.executable}"')
            .replace("{legacy}", str(self.roots["legacy"]))
            .replace("{output}", str(self.roots["output"]))
        )
        stdin_data = self._resolve(cwd, stdin_file).read_bytes() if stdin_file else None
        self.commands_run += 1
        start = time.perf_counter()
        try:
            proc = subprocess.run(
                command,
                shell=True,
                cwd=self.roots[cwd],
                input=stdin_data,
                capture_output=True,
                timeout=self.settings.agent_command_timeout,
                **command_identity(self.settings.agent_command_user),
            )
        except subprocess.TimeoutExpired:
            return f"Command timed out after {self.settings.agent_command_timeout}s."
        elapsed = time.perf_counter() - start
        out = proc.stdout.decode("utf-8", errors="replace")
        err = proc.stderr.decode("utf-8", errors="replace")
        return (
            f"exit_code: {proc.returncode}  ({elapsed:.2f}s)\n"
            f"--- stdout ---\n{_truncate(out, MAX_CMD_OUTPUT)}\n"
            f"--- stderr ---\n{_truncate(err, MAX_CMD_OUTPUT // 2)}"
        )

    def execute(self, name: str, data: dict[str, Any]) -> str:
        if name == "list_files":
            return self.list_files(data["root"], data["path"])
        if name == "read_file":
            return self.read_file(data["root"], data["path"])
        if name == "search_files":
            return self.search_files(data["root"], data["query"], data.get("glob"))
        if name == "write_file":
            return self.write_file(data["path"], data["content"])
        if name == "delete_file":
            return self.delete_file(data["path"])
        if name == "run_command" and self.settings.agent_allow_commands:
            return self.run_command(data["cwd"], data["command"], data.get("stdin_file"))
        raise ToolInputError(f"unknown tool: {name}")


# --------------------------------------------------------------------------- agent


@dataclass
class AgentResult:
    success: bool
    summary: str
    turns: int
    stop_reason: str | None
    model: str
    served_by: list[str] = field(default_factory=list)
    files_written: list[str] = field(default_factory=list)
    tool_calls: dict[str, int] = field(default_factory=dict)
    commands_run: int = 0
    usage: dict[str, int] = field(default_factory=dict)
    duration_seconds: float = 0.0
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


ModelCall = Callable[..., Any]


def anthropic_stream_call(**params: Any) -> Any:
    """Default model call: stream the request and return the final message."""
    import anthropic

    client = anthropic.Anthropic()
    with client.beta.messages.stream(**params) as stream:
        return stream.get_final_message()


class ModernizationAgent:
    def __init__(self, settings: Settings, model_call: ModelCall | None = None) -> None:
        self.settings = settings
        self.model_call = model_call or anthropic_stream_call

    def _tools(self) -> list[dict[str, Any]]:
        tools = list(TOOLS)
        if self.settings.agent_allow_commands:
            tools.append(RUN_COMMAND_TOOL)
        # Streaming + client tools: stream large inputs (file bodies) as generated.
        return [{**t, "eager_input_streaming": True} for t in tools]

    def _system_prompt(self, task: AgentTask) -> str:
        path = self.settings.documentation_file if task is DOCUMENT else self.settings.instructions_file
        standards = path.read_text(encoding="utf-8")
        return f"{task.preamble}\n\n===== {task.heading} =====\n\n{standards}"

    def _request(self, messages: list[dict[str, Any]], system: str, tools: list[dict[str, Any]]) -> Any:
        """One model request. Re-issues the request if the stream yields unparseable tool JSON."""
        params = dict(
            model=self.settings.model,
            max_tokens=self.settings.max_tokens,
            system=system,
            tools=tools,
            messages=messages,
            thinking={"type": "adaptive"},
            output_config={"effort": self.settings.effort},
            cache_control={"type": "ephemeral"},
            betas=[FALLBACK_BETA],
            fallbacks="default",
        )
        for attempt in range(3):
            try:
                return self.model_call(**params)
            except ValueError as exc:  # SDK raises ValueError for tool JSON it cannot parse
                if attempt == 2:
                    raise
                log.warning("Unparseable tool input from stream (%s); re-issuing request", exc)
        raise RuntimeError("unreachable")

    def document(self, legacy_root: Path, docs_root: Path, log_path: Path | None = None) -> AgentResult:
        """Write docs_root/README.md explaining what the legacy project does."""
        return self.run(legacy_root, docs_root, log_path, task=DOCUMENT)

    def run(self, legacy_root: Path, output_root: Path, log_path: Path | None = None,
            task: AgentTask = MODERNIZE, context: str | None = None) -> AgentResult:
        """Run one agent task. ``context`` (e.g. the README from the documentation step) is
        added to the first message."""
        output_root.mkdir(parents=True, exist_ok=True)
        ws = Workspace(legacy_root, output_root, self.settings)
        tools = self._tools()
        tool_index = {t["name"]: t for t in tools}
        system = self._system_prompt(task)
        listing = ws.list_files("legacy", ".")
        first = f"{task.request}\n\nLegacy project file listing:\n{listing}\n\n"
        if context:
            first += f"{context}\n\n"
        first += f"The output directory is currently empty. Remember to write {task.required_output}."
        messages: list[dict[str, Any]] = [{"role": "user", "content": first}]
        usage = {"input_tokens": 0, "output_tokens": 0, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}
        tool_calls: dict[str, int] = {}
        served_by: list[str] = []
        logf = log_path.open("a", encoding="utf-8") if log_path else None
        start = time.perf_counter()
        turns = 0
        stop_reason: str | None = None
        summary = ""
        error: str | None = None

        def _log(event: dict[str, Any]) -> None:
            if logf:
                logf.write(json.dumps(event, default=str) + "\n")
                logf.flush()

        try:
            while turns < self.settings.max_agent_turns:
                turns += 1
                response = self._request(messages, system, tools)
                stop_reason = response.stop_reason
                model_used = getattr(response, "model", self.settings.model)
                if model_used not in served_by:
                    served_by.append(model_used)
                u = getattr(response, "usage", None)
                for key in usage:
                    usage[key] += int(getattr(u, key, 0) or 0)

                text = "".join(getattr(b, "text", "") for b in response.content if b.type == "text")
                tool_uses = [b for b in response.content if b.type == "tool_use"]
                _log({"turn": turns, "stop_reason": stop_reason, "model": model_used, "text": text,
                      "tools": [{"name": b.name, "input_keys": sorted((b.input or {}).keys())
                                 if isinstance(b.input, dict) else None} for b in tool_uses]})

                if stop_reason == "refusal":
                    details = getattr(response, "stop_details", None)
                    error = f"Model refused the request ({getattr(details, 'category', None)})"
                    break

                # Append the full content unchanged (keeps thinking blocks valid across turns).
                messages.append({"role": "assistant", "content": response.content})

                if stop_reason == "pause_turn":
                    continue
                if not tool_uses:
                    summary = text.strip()
                    break

                results = []
                for block in tool_uses:
                    tool_calls[block.name] = tool_calls.get(block.name, 0) + 1
                    if stop_reason == "max_tokens":
                        results.append({
                            "type": "tool_result", "tool_use_id": block.id, "is_error": True,
                            "content": "Your response hit max_tokens, so this tool call was truncated and NOT executed. "
                                       "Retry it; split very large files into several smaller modules.",
                        })
                        continue
                    try:
                        data = _validate(tool_index[block.name], block.input) if block.name in tool_index else None
                        if data is None:
                            raise ToolInputError(f"unknown tool: {block.name}")
                        content = ws.execute(block.name, data)
                        results.append({"type": "tool_result", "tool_use_id": block.id, "content": content})
                    except ToolInputError as exc:
                        results.append({
                            "type": "tool_result", "tool_use_id": block.id, "is_error": True,
                            "content": json.dumps({"error": str(exc), "received": block.input}, default=str)[:5000],
                        })
                    except OSError as exc:
                        results.append({"type": "tool_result", "tool_use_id": block.id, "is_error": True,
                                        "content": f"OS error: {exc}"})
                messages.append({"role": "user", "content": results})
            else:
                error = f"Agent stopped after reaching MAX_AGENT_TURNS={self.settings.max_agent_turns}"
        except Exception as exc:  # surface API/auth errors as a failed job, not a crash
            log.exception("Agent run failed")
            error = f"{type(exc).__name__}: {exc}"
        finally:
            if logf:
                logf.close()

        if error is None and not (output_root / task.required_output).is_file():
            error = f"Agent finished without writing {task.required_output}"
        return AgentResult(
            success=error is None,
            summary=summary,
            turns=turns,
            stop_reason=stop_reason,
            model=self.settings.model,
            served_by=served_by,
            files_written=sorted(ws.files_written),
            tool_calls=tool_calls,
            commands_run=ws.commands_run,
            usage=usage,
            duration_seconds=round(time.perf_counter() - start, 2),
            error=error,
        )
