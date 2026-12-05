# Modernization Standards

This file is the constant instruction set for every modernization job. The agent
reads it as its system prompt on every run, and its SHA-256 hash is recorded in each
report so you can tell which version of the standards produced which output.

Sections 1–3 are the **pipeline contract**: the evaluation stage depends on them, so
keep them. Sections 4 onward are the engineering standards, and you can change them
to suit your organisation.

---

## 1. Behavioural parity (non-negotiable)

- For every input the legacy system accepts, the modernized system must produce
  **byte-identical stdout** (same text, same number formatting, same ordering, same
  line breaks) and the **same exit code**.
- Error behaviour must match: if the legacy system rejects an input with a non-zero
  exit code, the modern one must too.
- Do not fix legacy bugs that change observable output. Record them under
  "Known legacy defects preserved" in `MODERNIZATION_NOTES.md` instead.
- Before finishing, run both systems on every file in the legacy test directory
  (see `modernize.yaml`) and compare the outputs.

## 2. Run manifest (`modernized.yaml`, at the output root)

```yaml
name: <same name as the legacy manifest>
version: <semantic version; start at 2.0.0 unless the legacy major is already >= 2, then bump the major>
run: <command; use {input} for the test file path and {python} for the Python interpreter>
stdin: <true|false - must match how the legacy system reads its input>
runtime_version: <command that prints the runtime version, e.g. "{python} --version">
setup: <optional one-time setup command; omit if not needed>
docker:
  image: <base image that can run the project, e.g. python:3.13-slim>
```

The command runs with the output root as its working directory.

LMT deploys the modernized project in Docker to test it. It builds an image
`FROM <docker.image>`, copies the output root to `/app`, runs `setup` during the
build, and runs the tests in that container with no network access. `{python}`
becomes `python` inside the container. The project must therefore run on that
image alone, after `setup`.

## 3. Required deliverables

- The modernized source code.
- `modernized.yaml` (section 2).
- `MODERNIZATION_NOTES.md` covering: the architecture overview, a mapping from legacy
  modules to new modules, the decisions you made, known legacy defects you preserved,
  and the risks or follow-ups.
- Automated tests (section 6).

---

## 4. Target platform

- **Language:** Python 3.12+, using only the standard library unless a dependency is
  clearly justified. Any dependency goes in `pyproject.toml` with a pinned minimum
  version.
- **Layout:** `src/<package>/` package layout, with a `pyproject.toml` (PEP 621
  metadata, version matching `modernized.yaml`) and a thin entry point. Running it
  as `python -m <package>` with `PYTHONPATH=src`, or through a small `main.py`
  launcher at the root, is fine.
- If the legacy system is not written in Python, still target Python 3.12+ unless
  this file is changed to say otherwise.

## 5. Code standards

- Full type hints on every public function. The code must be clean under
  `mypy --strict`, in spirit at least.
- Use `dataclasses` (or `enum`) for records and constants instead of parallel lists,
  dicts of magic keys, or bare tuples.
- No module-level mutable global state. Pass configuration and state explicitly.
- Separate I/O (parsing, printing, files) from business logic, so the core logic is
  made of pure functions.
- Use `decimal.Decimal` for money and any value where the legacy code relied on
  exact decimal rounding. Reproduce the legacy rounding exactly (for example,
  `ROUND_HALF_UP` versus banker's rounding).
- Use f-strings or `str.format`, `pathlib` for paths, context managers for files and
  resources, and the `logging` module for diagnostics. Diagnostics go to stderr, so
  stdout stays identical to the legacy output.
- Use specific exception types. A bare `except:` is not allowed.
- Functions stay under about 40 lines and modules stay cohesive. Names are
  descriptive and follow PEP 8.
- Every module and public function has a docstring.
- Remove dead code, commented-out code, and Python 2 idioms (`has_key`, `print`
  statements, `string` module helpers, old-style `%` formatting where it doesn't
  affect output).

## 6. Testing

- Write `pytest` tests under `tests/` covering the core business rules: unit tests
  for the pure functions, plus at least one golden-output test per legacy test input
  that asserts the exact expected output.
- The tests must pass with `python -m pytest` from the output root.

## 7. Security and robustness

- No `eval`/`exec`, no shell invocation with user-controlled strings, and no
  hard-coded secrets.
- Validate input at the boundaries. Malformed input must fail with the same exit
  code and message as the legacy system.
