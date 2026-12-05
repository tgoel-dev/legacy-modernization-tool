"""Reporting tool: compile everything a job produced into one report.

Inputs (all inside a job's output directory):
    results/versions.json   - legacy/modern/tool/model/runtime versions + host info
    results/documentation.json - documentation agent run (README.md in documentation/)
    results/agent.json      - modernization agent run (turns, tokens, files written, summary)
    results/tests.json      - per-test outputs comparison + timing/memory
    results/load.json       - load-test results for both systems
    results/inventory.json  - file/line counts of the legacy vs modernized project
    test_results/{legacy,modern}/*.out - raw outputs of every test run

Outputs: report.json (machine-readable), report.md, report.html.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from jinja2 import Environment

RESULT_FILES = ("versions", "documentation", "agent", "tests", "load", "inventory")


def _load(results_dir: Path, name: str) -> dict[str, Any]:
    path = results_dir / f"{name}.json"
    if not path.is_file():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def _fmt(value: Any, suffix: str = "") -> str:
    if value is None:
        return "n/a"
    if isinstance(value, float):
        return f"{value:,.2f}{suffix}"
    if isinstance(value, int):
        return f"{value:,}{suffix}"
    return f"{value}{suffix}"


def _ratio(legacy: float | None, modern: float | None) -> str:
    if not legacy or not modern:
        return "n/a"
    r = legacy / modern
    return f"{r:.2f}x faster" if r >= 1 else f"{1 / r:.2f}x slower"


def compile_report(job_output_dir: Path, job_id: str, status: str = "completed",
                   error: str | None = None) -> dict[str, Any]:
    results_dir = job_output_dir / "results"
    data = {name: _load(results_dir, name) for name in RESULT_FILES}
    tests_summary = data["tests"].get("summary", {})
    load = data["load"]

    verdict = "FAILED"
    if status == "completed" and tests_summary.get("tests"):
        verdict = "PASS" if tests_summary.get("failed") == 0 else "PARITY GAPS"
    elif status == "completed":
        verdict = "NO TESTS"

    report = {
        "job_id": job_id,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "status": status,
        "verdict": verdict,
        "error": error,
        **data,
        "comparison": {
            "test_speed": _ratio(tests_summary.get("legacy", {}).get("total_ms"),
                                 tests_summary.get("modern", {}).get("total_ms")),
            "load_throughput": _ratio(
                1 / load["legacy"]["throughput_per_sec"] if load.get("legacy", {}).get("throughput_per_sec") else None,
                1 / load["modern"]["throughput_per_sec"] if load.get("modern", {}).get("throughput_per_sec") else None,
            ),
        },
        "artifacts": sorted(p.relative_to(job_output_dir).as_posix()
                            for p in (job_output_dir / "test_results").rglob("*") if p.is_file())
        if (job_output_dir / "test_results").is_dir() else [],
    }
    (job_output_dir / "report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    (job_output_dir / "report.md").write_text(render_markdown(report), encoding="utf-8")
    (job_output_dir / "report.html").write_text(render_html(report), encoding="utf-8")
    return report


# --------------------------------------------------------------------------- markdown


def render_markdown(r: dict[str, Any]) -> str:
    v, t, ld, ag, inv = r["versions"], r["tests"], r["load"], r["agent"], r["inventory"]
    ts = t.get("summary", {})
    lines = [
        f"# Modernization report — {v.get('legacy', {}).get('name', r['job_id'])}",
        "",
        f"**Job:** `{r['job_id']}`  ",
        f"**Generated:** {r['generated_at']}  ",
        f"**Verdict:** **{r['verdict']}**" + (f" — {r['error']}" if r.get("error") else ""),
        "",
        "## Versions",
        "",
        "| Component | Version | Runtime |",
        "|---|---|---|",
        f"| Legacy system | {v.get('legacy', {}).get('version', 'n/a')} | {v.get('legacy', {}).get('runtime') or 'n/a'} |",
        f"| Modernized system | {v.get('modern', {}).get('version', 'n/a')} | {v.get('modern', {}).get('runtime') or 'n/a'} |",
        f"| Modernization tool | {v.get('tool_version', 'n/a')} | Python {v.get('host', {}).get('python', 'n/a')} |",
        f"| Agent model | {v.get('model', 'n/a')} | standards sha256 `{str(v.get('standards_sha256', ''))[:12]}` |",
        "",
        f"Host: {v.get('host', {}).get('platform', 'n/a')}, {v.get('host', {}).get('cpu_count', '?')} CPUs, "
        f"{v.get('host', {}).get('memory_gb', '?')} GB RAM. Execution: {_execution(v)}",
        "",
    ]
    deployments = [(k, v.get(k, {}).get("deployment") or {}) for k in ("legacy", "modern")]
    if any(d.get("mode") == "docker" for _, d in deployments):
        lines += ["## Deployment", "", "| System | Image | Base image | Build (s) | Network |", "|---|---|---|---:|---|"]
        for k, d in deployments:
            lines.append(f"| {k} | {d.get('image', 'n/a')} | {d.get('base_image') or d.get('dockerfile', 'n/a')} "
                         f"| {_fmt(d.get('build_seconds'))} | {d.get('network', 'n/a')} |")
        lines += ["", "Times include `docker exec` overhead, which is the same for both systems. "
                  "Peak memory is the container's peak over the whole suite.", ""]
    doc = r.get("documentation") or {}
    if doc:
        du = doc.get("usage", {})
        lines += [
            "## Legacy documentation",
            "",
            "The documentation agent described the legacy system in "
            "[documentation/README.md](documentation/README.md) before modernization.",
            "",
            f"- Result: {'success' if doc.get('success') else 'failed'}" + (f" ({doc['error']})" if doc.get("error") else ""),
            f"- Turns: {doc.get('turns')}, duration {_fmt(doc.get('duration_seconds'), ' s')}, commands run: {doc.get('commands_run')}",
            f"- Tokens: input {_fmt(du.get('input_tokens'))}, output {_fmt(du.get('output_tokens'))}, "
            f"cache read {_fmt(du.get('cache_read_input_tokens'))}",
            "",
        ]
    if ts:
        lines += [
            "## Functional parity",
            "",
            f"{ts['passed']}/{ts['tests']} test inputs produced matching output ({_fmt(ts['parity_pct'], '%')}).",
            "",
            "| Test | Status | Legacy ms | Modern ms | Legacy MB | Modern MB |",
            "|---|---|---:|---:|---:|---:|",
        ]
        for c in t.get("cases", []):
            lines.append(
                f"| {c['test']} | {c['status']} | {_fmt(c['legacy']['duration_ms'])} | {_fmt(c['modern']['duration_ms'])} "
                f"| {_fmt(c['legacy']['peak_memory_mb'])} | {_fmt(c['modern']['peak_memory_mb'])} |"
            )
        lines += [
            "",
            "## Execution time",
            "",
            "| Metric | Legacy | Modern |",
            "|---|---:|---:|",
            f"| Total (ms) | {_fmt(ts['legacy']['total_ms'])} | {_fmt(ts['modern']['total_ms'])} |",
            f"| Mean per test (ms) | {_fmt(ts['legacy']['mean_ms'])} | {_fmt(ts['modern']['mean_ms'])} |",
            f"| Slowest test (ms) | {_fmt(ts['legacy']['max_ms'])} | {_fmt(ts['modern']['max_ms'])} |",
            f"| Peak memory (MB) | {_fmt(ts['legacy']['peak_memory_mb'])} | {_fmt(ts['modern']['peak_memory_mb'])} |",
            f"| Non-zero exits | {ts['legacy']['failures']} | {ts['modern']['failures']} |",
            "",
            f"Modern vs legacy: **{r['comparison']['test_speed']}** on the functional suite.",
            "",
        ]
    if ld.get("legacy") and not ld["legacy"].get("skipped"):
        lg, md = ld["legacy"], ld.get("modern", {})
        lines += [
            "## Load test",
            "",
            f"{lg['iterations']} invocations per system, concurrency {lg['concurrency']}.",
            "",
            "| Metric | Legacy | Modern |",
            "|---|---:|---:|",
            f"| Throughput (runs/s) | {_fmt(lg.get('throughput_per_sec'))} | {_fmt(md.get('throughput_per_sec'))} |",
            f"| Wall time (s) | {_fmt(lg.get('wall_seconds'))} | {_fmt(md.get('wall_seconds'))} |",
        ]
        for k in ("p50", "p95", "p99", "max"):
            lines.append(f"| Latency {k} (ms) | {_fmt(lg['latency_ms'][k])} | {_fmt(md.get('latency_ms', {}).get(k))} |")
        lines += [
            f"| Non-zero exit rate | {_fmt(lg.get('error_rate_pct'), '%')} | {_fmt(md.get('error_rate_pct'), '%')} |",
            "",
            f"Modern vs legacy throughput: **{r['comparison']['load_throughput']}**.",
            "",
        ]
    if ag:
        u = ag.get("usage", {})
        lines += [
            "## Modernization agent run",
            "",
            f"- Result: {'success' if ag.get('success') else 'failed'}" + (f" ({ag['error']})" if ag.get("error") else ""),
            f"- Turns: {ag.get('turns')}, duration {_fmt(ag.get('duration_seconds'), ' s')}, commands run: {ag.get('commands_run')}",
            f"- Tokens: input {_fmt(u.get('input_tokens'))}, output {_fmt(u.get('output_tokens'))}, "
            f"cache read {_fmt(u.get('cache_read_input_tokens'))}, cache write {_fmt(u.get('cache_creation_input_tokens'))}",
            f"- Served by: {', '.join(ag.get('served_by') or []) or 'n/a'}",
            f"- Files written: {len(ag.get('files_written', []))}",
            "",
        ]
        if ag.get("summary"):
            lines += ["### Agent summary", "", ag["summary"], ""]
    if inv:
        lines += [
            "## Code inventory",
            "",
            "| | Files | Lines |",
            "|---|---:|---:|",
            f"| Legacy | {inv['legacy']['files']} | {inv['legacy']['lines']} |",
            f"| Modernized | {inv['modern']['files']} | {inv['modern']['lines']} |",
            "",
        ]
    diffs = [c for c in t.get("cases", []) if c.get("diff")]
    if diffs:
        lines += ["## Output differences", ""]
        for c in diffs:
            lines += [f"### {c['test']}", "", "```diff", c["diff"], "```", ""]
    return "\n".join(lines)


# --------------------------------------------------------------------------- html

HTML_TEMPLATE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Modernization report — {{ v.legacy.name or r.job_id }}</title>
<style>
:root{--bg:#f7f7f5;--card:#fff;--ink:#1d1d1b;--muted:#6b6b66;--line:#e3e2dc;--ok:#1f7a4d;--warn:#a86b00;--bad:#b3261e}
@media (prefers-color-scheme:dark){:root{--bg:#161615;--card:#1f1f1d;--ink:#ecebe6;--muted:#a3a29b;--line:#34332f;--ok:#5cc28f;--warn:#e0a640;--bad:#f0857d}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif}
main{max-width:1080px;margin:0 auto;padding:32px 20px 64px}
h1{font-size:26px;margin:0 0 4px}h2{font-size:18px;margin:36px 0 12px}.muted{color:var(--muted)}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:12px;margin-top:20px}
.tile{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px 16px}
.tile .k{font-size:12px;color:var(--muted);text-transform:uppercase;letter-spacing:.04em}.tile .v{font-size:22px;font-weight:600;margin-top:2px}
.scroll{overflow-x:auto;background:var(--card);border:1px solid var(--line);border-radius:10px}
table{border-collapse:collapse;width:100%;font-variant-numeric:tabular-nums}th,td{padding:8px 12px;border-bottom:1px solid var(--line);text-align:left;white-space:nowrap}
th{font-size:12px;color:var(--muted);font-weight:600;text-transform:uppercase;letter-spacing:.03em}td.n,th.n{text-align:right}tr:last-child td{border-bottom:0}
.badge{display:inline-block;padding:1px 8px;border-radius:99px;font-size:12px;font-weight:600;border:1px solid currentColor}
.identical,.equivalent,.PASS{color:var(--ok)}.different,.PARITY.GAPS,.NO.TESTS{color:var(--warn)}.error,.FAILED{color:var(--bad)}
pre{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px;overflow-x:auto;font-size:13px}
.summary{white-space:pre-wrap;background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px 16px}
</style></head><body><main>
<h1>Modernization report — {{ v.legacy.name or r.job_id }}</h1>
<div class="muted">Job {{ r.job_id }} · generated {{ r.generated_at }}</div>
<div class="tiles">
  <div class="tile"><div class="k">Verdict</div><div class="v {{ r.verdict }}">{{ r.verdict }}</div></div>
  <div class="tile"><div class="k">Parity</div><div class="v">{% if ts %}{{ ts.passed }}/{{ ts.tests }}{% else %}n/a{% endif %}</div></div>
  <div class="tile"><div class="k">Suite speed</div><div class="v">{{ r.comparison.test_speed }}</div></div>
  <div class="tile"><div class="k">Load throughput</div><div class="v">{{ r.comparison.load_throughput }}</div></div>
  <div class="tile"><div class="k">Versions</div><div class="v">{{ v.legacy.version or '?' }} → {{ v.modern.version or '?' }}</div></div>
</div>
{% if r.error %}<p class="error"><strong>Error:</strong> {{ r.error }}</p>{% endif %}

<h2>Versions</h2>
<div class="scroll"><table>
<tr><th>Component</th><th>Version</th><th>Runtime / detail</th></tr>
<tr><td>Legacy system</td><td>{{ v.legacy.version }}</td><td>{{ v.legacy.runtime or 'n/a' }}</td></tr>
<tr><td>Modernized system</td><td>{{ v.modern.version }}</td><td>{{ v.modern.runtime or 'n/a' }}</td></tr>
<tr><td>Modernization tool</td><td>{{ v.tool_version }}</td><td>Python {{ v.host.python }}</td></tr>
<tr><td>Agent model</td><td>{{ v.model }}</td><td>standards sha256 {{ (v.standards_sha256 or '')[:12] }}</td></tr>
<tr><td>Host</td><td colspan="2">{{ v.host.platform }} · {{ v.host.cpu_count }} CPUs · {{ v.host.memory_gb }} GB · {{ execution }}</td></tr>
</table></div>

{% if docker %}
<h2>Deployment</h2>
<div class="scroll"><table>
<tr><th>System</th><th>Image</th><th>Base image</th><th class="n">Build s</th><th>Network</th></tr>
{% for k in ['legacy', 'modern'] %}{% set d = v[k].deployment or {} %}<tr><td>{{ k }}</td><td>{{ d.image }}</td>
<td>{{ d.base_image or d.dockerfile }}</td><td class="n">{{ fmt(d.build_seconds) }}</td><td>{{ d.network }}</td></tr>{% endfor %}
</table></div>
<p class="muted">Times include docker exec overhead, which is the same for both systems. Peak memory is the container's peak over the whole suite.</p>
{% endif %}

{% if doc %}
<h2>Legacy documentation</h2>
<div class="scroll"><table>
<tr><td>README</td><td><a href="documentation/README.md">documentation/README.md</a></td></tr>
<tr><td>Result</td><td>{{ 'success' if doc.success else 'failed' }}{% if doc.error %} — {{ doc.error }}{% endif %}</td></tr>
<tr><td>Turns / duration</td><td>{{ doc.turns }} turns · {{ fmt(doc.duration_seconds) }} s · {{ doc.commands_run }} commands</td></tr>
<tr><td>Tokens</td><td>in {{ fmt(doc.usage.input_tokens) }} · out {{ fmt(doc.usage.output_tokens) }} · cache read {{ fmt(doc.usage.cache_read_input_tokens) }}</td></tr>
</table></div>
{% endif %}

{% if t.cases %}
<h2>Functional tests</h2>
<div class="scroll"><table>
<tr><th>Test</th><th>Status</th><th class="n">Legacy ms</th><th class="n">Modern ms</th><th class="n">Legacy MB</th><th class="n">Modern MB</th><th>Outputs</th></tr>
{% for c in t.cases %}<tr><td>{{ c.test }}</td><td><span class="badge {{ c.status }}">{{ c.status }}</span></td>
<td class="n">{{ fmt(c.legacy.duration_ms) }}</td><td class="n">{{ fmt(c.modern.duration_ms) }}</td>
<td class="n">{{ fmt(c.legacy.peak_memory_mb) }}</td><td class="n">{{ fmt(c.modern.peak_memory_mb) }}</td>
<td><a href="test_results/legacy/{{ c.test }}.out">legacy</a> · <a href="test_results/modern/{{ c.test }}.out">modern</a></td></tr>{% endfor %}
</table></div>
<h2>Execution time</h2>
<div class="scroll"><table>
<tr><th>Metric</th><th class="n">Legacy</th><th class="n">Modern</th></tr>
<tr><td>Total ms</td><td class="n">{{ fmt(ts.legacy.total_ms) }}</td><td class="n">{{ fmt(ts.modern.total_ms) }}</td></tr>
<tr><td>Mean ms / test</td><td class="n">{{ fmt(ts.legacy.mean_ms) }}</td><td class="n">{{ fmt(ts.modern.mean_ms) }}</td></tr>
<tr><td>Slowest test ms</td><td class="n">{{ fmt(ts.legacy.max_ms) }}</td><td class="n">{{ fmt(ts.modern.max_ms) }}</td></tr>
<tr><td>Peak memory MB</td><td class="n">{{ fmt(ts.legacy.peak_memory_mb) }}</td><td class="n">{{ fmt(ts.modern.peak_memory_mb) }}</td></tr>
<tr><td>Non-zero exits</td><td class="n">{{ ts.legacy.failures }}</td><td class="n">{{ ts.modern.failures }}</td></tr>
</table></div>
{% endif %}

{% if ld.legacy and not ld.legacy.skipped %}
<h2>Load test</h2>
<p class="muted">{{ ld.legacy.iterations }} invocations per system at concurrency {{ ld.legacy.concurrency }}.</p>
<div class="scroll"><table>
<tr><th>Metric</th><th class="n">Legacy</th><th class="n">Modern</th></tr>
<tr><td>Throughput (runs/s)</td><td class="n">{{ fmt(ld.legacy.throughput_per_sec) }}</td><td class="n">{{ fmt(ld.modern.throughput_per_sec) }}</td></tr>
<tr><td>Wall time (s)</td><td class="n">{{ fmt(ld.legacy.wall_seconds) }}</td><td class="n">{{ fmt(ld.modern.wall_seconds) }}</td></tr>
{% for k in ['p50','p95','p99','max'] %}<tr><td>Latency {{ k }} (ms)</td><td class="n">{{ fmt(ld.legacy.latency_ms[k]) }}</td><td class="n">{{ fmt(ld.modern.latency_ms[k]) }}</td></tr>{% endfor %}
<tr><td>Non-zero exit rate %</td><td class="n">{{ fmt(ld.legacy.error_rate_pct) }}</td><td class="n">{{ fmt(ld.modern.error_rate_pct) }}</td></tr>
</table></div>
{% endif %}

{% if ag %}
<h2>Modernization agent run</h2>
<div class="scroll"><table>
<tr><td>Result</td><td>{{ 'success' if ag.success else 'failed' }}{% if ag.error %} — {{ ag.error }}{% endif %}</td></tr>
<tr><td>Turns / duration</td><td>{{ ag.turns }} turns · {{ fmt(ag.duration_seconds) }} s · {{ ag.commands_run }} commands</td></tr>
<tr><td>Tokens</td><td>in {{ fmt(ag.usage.input_tokens) }} · out {{ fmt(ag.usage.output_tokens) }} · cache read {{ fmt(ag.usage.cache_read_input_tokens) }}</td></tr>
<tr><td>Served by</td><td>{{ (ag.served_by or []) | join(', ') }}</td></tr>
<tr><td>Files written</td><td>{{ (ag.files_written or []) | length }}</td></tr>
</table></div>
{% if ag.summary %}<h2>Agent summary</h2><div class="summary">{{ ag.summary }}</div>{% endif %}
{% endif %}

{% if inv %}
<h2>Code inventory</h2>
<div class="scroll"><table><tr><th></th><th class="n">Files</th><th class="n">Lines</th></tr>
<tr><td>Legacy</td><td class="n">{{ inv.legacy.files }}</td><td class="n">{{ inv.legacy.lines }}</td></tr>
<tr><td>Modernized</td><td class="n">{{ inv.modern.files }}</td><td class="n">{{ inv.modern.lines }}</td></tr></table></div>
{% endif %}

{% for c in t.cases if c.diff %}{% if loop.first %}<h2>Output differences</h2>{% endif %}
<h3>{{ c.test }}</h3><pre>{{ c.diff }}</pre>{% endfor %}
</main></body></html>
"""

_env = Environment(autoescape=True)
_env.globals["fmt"] = _fmt
_template = _env.from_string(HTML_TEMPLATE)


def _execution(v: dict[str, Any]) -> str:
    host = v.get("host") or {}
    if host.get("execution") == "docker":
        return f"Docker {host.get('docker') or ''}".strip()
    return host.get("execution") or "local"


def render_html(r: dict[str, Any]) -> str:
    v = {"legacy": {}, "modern": {}, "host": {}, **r["versions"]}
    docker = any((v.get(k) or {}).get("deployment", {}).get("mode") == "docker" for k in ("legacy", "modern"))
    return _template.render(r=r, v=v, t=r["tests"], ts=r["tests"].get("summary"), ld=r["load"],
                            ag=r["agent"], doc=r.get("documentation") or {}, inv=r["inventory"],
                            execution=_execution(v), docker=docker)


# --------------------------------------------------------------------------- history


def render_history(jobs: list[dict[str, Any]], dest: Path) -> Path:
    """Cross-job trend report (one row per job) from the database."""
    lines = [
        "# Modernization history",
        "",
        "| Job | Project | Legacy → Modern | Status | Parity | Suite speed | Tool | Model | Finished |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for j in jobs:
        s = (json.loads(j["summary_json"]) if j.get("summary_json") else None) or {}  # "null" for failed jobs
        parity = f"{s['passed']}/{s['tests']}" if s.get("tests") else "n/a"
        lines.append(
            f"| {j['id']} | {j.get('project') or '?'} | {j.get('legacy_version') or '?'} → {j.get('modern_version') or '?'} "
            f"| {j['status']} | {parity} | {s.get('test_speed', 'n/a')} | {j.get('tool_version')} | {j.get('model')} "
            f"| {j.get('finished_at') or ''} |"
        )
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return dest
