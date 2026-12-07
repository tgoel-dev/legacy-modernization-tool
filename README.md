# Legacy Modernization Tool (LMT)

LMT runs in Docker and has a web UI at http://localhost:8080. The flow is:

1. **Upload.** Pick a `.zip` or a folder in the UI and press **Upload to SFTP inbox**.
   The UI shows the SFTP folders live (inbox, processed, failed, outbox).
2. **Evaluate.** Press **Evaluate** next to a ready item in the inbox. A Claude agent
   reads the legacy code and documents what it does in `README.md`, following
   [instructions/DOCUMENTATION_STANDARDS.md](instructions/DOCUMENTATION_STANDARDS.md).
   The UI displays the README as soon as it is written.
3. **Modernize.** The agent then rewrites the project to
   [instructions/MODERNIZATION_STANDARDS.md](instructions/MODERNIZATION_STANDARDS.md),
   with the README as context, into `output/modernized`.
4. **Deploy and test.** LMT builds a Docker image for the legacy project and one for
   the modernized project, and deploys each as a container with no network access.
   It then runs every test input through both, compares the outputs, times them and
   load-tests both containers.
5. **Report.** The reporting tool compiles everything into `report.html/md/json`. The
   whole output folder is uploaded to the SFTP outbox, and the UI links the report.

```
 UI upload ─► SFTP inbox ─► [Evaluate] ─► document ─► README shown ─► modernize ─► docker build+run ─► tests ─► load test ─► report ─► SFTP outbox
                                          (agent)      in the UI       (agent)      legacy + modern     both      both
```

| Requirement | Where |
|---|---|
| 1. SFTP inbox/outbox | `docker-compose.yml` (atmoz/sftp), [app/sftp_watcher.py](app/sftp_watcher.py) |
| 2. Constant instruction file | [instructions/MODERNIZATION_STANDARDS.md](instructions/MODERNIZATION_STANDARDS.md) |
| 3. Agentic AI connection | [app/agent.py](app/agent.py): one Claude tool-use loop, two tasks (document, then modernize). Read access to the legacy project, write access to the output only, and a `run_command` that runs as an unprivileged user |
| 4. Deploy both systems, run tests, save outputs, timing, load test, versions | [app/deploy.py](app/deploy.py) (Docker or local), [app/runner.py](app/runner.py), [app/loadtest.py](app/loadtest.py), `results/versions.json` |
| Web UI | [app/web.py](app/web.py), [app/static/index.html](app/static/index.html) |
| 5. Reporting tool | [app/reporting.py](app/reporting.py): per-job `report.{html,md,json}` and the cross-job `data/reports/history.md` |
| Orchestration and CLI | [app/orchestrator.py](app/orchestrator.py), [app/main.py](app/main.py), job history in SQLite ([app/database.py](app/database.py)) |

## Setup

```powershell
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt
copy .env.example .env        # then set ANTHROPIC_API_KEY and SFTP_PASSWORD
```

### Option A: everything in Docker (recommended)

```powershell
docker compose up -d --build   # SFTP on 127.0.0.1:2222, LMT UI on http://localhost:8080
```

The LMT container reaches the host's Docker through `/var/run/docker.sock`, so it can
build and run the test containers. They appear next to LMT as `lmt-<job>-legacy` and
`lmt-<job>-modern`, and are removed when the job ends. Both ports listen on localhost
only, because the UI has no login.

### Option B: SFTP in Docker, LMT on the host

```powershell
docker compose up -d sftp
.venv\Scripts\python -m app.main serve            # UI; set EXECUTION=docker to test in containers
.venv\Scripts\python -m app.main watch            # or: headless, processes the inbox automatically
```

### Option C: no Docker (local folders, local processes)

```powershell
.venv\Scripts\python -m app.main --transport local serve
```

`sftp/inbox` and `sftp/outbox` are the SFTP server's volumes, so local mode reads
and writes the same folders the server exposes.

## Uploading a legacy project

The project needs a `modernize.yaml` at its root. See
[examples/legacy-payroll](examples/legacy-payroll) for a complete example.

```yaml
name: payroll
version: 1.4.2
run: python payroll.py {input}     # {input} = absolute path of one test file
stdin: false                       # true = pipe the test file to stdin instead
runtime_version: python --version  # recorded in the report
tests:
  dir: tests/inputs                # every file here is run through both systems
  pattern: "*.csv"
load_test:                         # optional; defaults come from .env
  iterations: 40
  concurrency: 4
docker:                            # how to deploy it (EXECUTION=docker)
  image: python:3.13-slim          # base image: LMT generates FROM image / COPY . /app / RUN setup
  # dockerfile: Dockerfile         # or build the project's own Dockerfile instead
```

For an old runtime, name an old image, for example `image: python:2.7-slim`. Inside
the container, `{input}` becomes `/lmt-inputs/<file>` and `{python}` becomes `python`.

There are three ways to upload:

- The web UI: **Choose .zip** or **Choose folder**, then **Upload to SFTP inbox**. A
  folder is zipped first, and the UI warns you if `modernize.yaml` is missing.
- `python -m app.main upload examples/legacy-payroll` zips the project and uploads
  it. It uploads under a temporary name and then renames, so the watcher never
  sees a half-written file.
- Use any SFTP client (`sftp -P 2222 legacy@127.0.0.1`) and put a `.zip` in
  `upload/inbox`. Alternatively, upload a folder and add an empty `.ready` file
  last.

Once processed, the item moves to `inbox/processed/` or `inbox/failed/`.

## What lands in the outbox

```
outbox/payroll_1.4.2_to_2.0.0_<job-id>/
├── documentation/README.md     what the legacy code does (documentation step, shown in the UI)
├── modernized/                 the new project (+ modernized.yaml, MODERNIZATION_NOTES.md, tests/)
├── deploy/                     Dockerfile + build log for each system (EXECUTION=docker)
├── test_results/legacy/*.out   legacy output for every test input (+ .err for stderr)
├── test_results/modern/*.out   modern output for every test input
├── results/
│   ├── versions.json           legacy/modern/tool versions, runtimes, model, standards hash, host
│   ├── documentation.json      documentation agent: turns, tokens
│   ├── agent.json              modernization agent: turns, tokens, files written, summary
│   ├── tests.json              per-test comparison, duration, peak memory
│   ├── load.json               throughput + latency p50/p95/p99 for both systems
│   └── inventory.json          files / lines before and after
├── documentation_log.jsonl     one line per documentation-agent turn
├── agent_log.jsonl             one line per modernization-agent turn
└── report.html / report.md / report.json   compiled by the reporting tool
```

The test comparison status is one of:

- `identical`: byte-for-byte the same.
- `equivalent`: the same after normalizing line endings and trailing whitespace.
- `different`: the outputs differ, and the report includes a diff.
- `error`: the exit codes differ.

## Metrics and load testing

- **Execution time:** wall-clock time per test input for each system, plus the
  total, mean and slowest run. The report states the relative speed-up or
  slow-down.
- **Memory:** peak RSS of each process tree, sampled every 5 ms. With
  `EXECUTION=docker` this is instead the container's peak (cgroup `memory.peak`)
  over the whole suite, and times include roughly the same `docker exec` overhead
  for both systems.
- **Load testing:** yes, this is possible. Each system is a command-line program,
  so the load test runs N invocations with up to C running at once, cycling
  through the test inputs. It records throughput (runs/s), latency percentiles,
  and the non-zero exit rate under that concurrency. Long-running services (HTTP
  APIs and similar) would need a request-based load tool such as Locust or k6
  instead; that isn't built in.

## Other commands

```powershell
python -m app.main serve              # web UI (WEB_HOST / WEB_PORT)
python -m app.main watch              # headless: process inbox items automatically
python -m app.main run-once           # process whatever is in the inbox now
python -m app.main jobs               # job history
python -m app.main evaluate <job-id>  # re-run tests + load test + report, no agent (e.g. after hand-fixing output)
python -m app.main report <job-id>    # rebuild one report from its results/ files
python -m app.main report             # rebuild data/reports/history.md across all jobs
```

## The agent

- **Model:** `claude-opus-5-5` with adaptive thinking and `effort=high`, both
  configurable in `.env`. It streams responses and uses prompt caching.
- **Fallback:** server-side refusal fallback is enabled (`fallbacks: "default"`).
  If the model declines a request, the API reruns it on a fallback model, and the
  report's "Served by" line shows which model answered.
- **Tools:** `list_files`, `read_file`, `search_files` (legacy or output);
  `write_file` and `delete_file` (output only); `run_command` (legacy or output
  working directory). Every path is confined to its root.
- **Two tasks, same tools.** The documentation task writes `README.md` to the
  documentation standards. The modernization task gets that README in its first
  message and writes the new project to the modernization standards.
- **Commands.** `run_command` lets the agent execute both systems so it can check
  parity while it works. In Docker, commands run as the unprivileged `lmtsandbox`
  user (`AGENT_COMMAND_USER`), which cannot open the Docker socket. On a plain host
  run they execute as you. Set `AGENT_ALLOW_COMMANDS=false` to turn them off; the
  final parity check still runs in the evaluation stage.
- **Authentication:** `ANTHROPIC_API_KEY` in `.env`, or an `ant auth login`
  profile.

## Tests

```powershell
.venv\Scripts\python -m pytest -q
```

The tests replace the Claude API with a scripted model that writes a reference
modernization ([tests/fixtures/modern_payroll](tests/fixtures/modern_payroll))
through the agent's real tools. They need no API key and still exercise the whole
pipeline: UI upload, Evaluate, documentation, agent tools and sandboxing, both
systems, load test, report, outbox and archive. `tests/test_deploy.py` checks the
Docker commands with a fake CLI. It also deploys the example project in a real
container when a Docker daemon is running, and skips that test otherwise.
