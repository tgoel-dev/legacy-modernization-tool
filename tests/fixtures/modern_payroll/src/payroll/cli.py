"""Timesheet parsing, report rendering and the command-line entry point."""

from __future__ import annotations

import sys
from pathlib import Path

from .core import Employee, PayrollRun, run_payroll

RULE = "=" * 72
LINE = "-" * 72


def parse_timesheet(path: Path) -> tuple[list[Employee], int]:
    """Parse the CSV; invalid lines are reported on stderr and counted."""
    employees: list[Employee] = []
    rejected = 0
    with path.open() as handle:
        lines = handle.readlines()
    for number, raw in enumerate(lines, start=1):
        line = raw.strip()
        if not line or line.startswith("#") or (number == 1 and line.startswith("emp_id")):
            continue
        parts = line.split(",")
        if len(parts) != 6:
            sys.stderr.write(f"ERROR line {number}: expected 6 fields, got {len(parts)}\n")
            rejected += 1
            continue
        try:
            rate, hours = float(parts[3]), float(parts[4])
        except ValueError:
            sys.stderr.write(f"ERROR line {number}: bad number\n")
            rejected += 1
            continue
        employees.append(Employee(parts[0].strip(), parts[1].strip(), parts[2].strip().upper(),
                                  rate, hours, parts[5].strip().upper()))
    return employees, rejected


def render_report(run: PayrollRun) -> str:
    out = ["WEEKLY PAYROLL REPORT", RULE,
           f"{'ID':<6} {'NAME':<20} {'DEPT':<4} {'GROSS':>10} {'TAX':>10} {'DEDUCT':>10} {'NET':>10}", LINE]
    for s in sorted(run.payslips, key=lambda p: (p.employee.dept, p.employee.emp_id)):
        e = s.employee
        out.append(f"{e.emp_id:<6} {e.name[:20]:<20} {e.dept:<4} {s.gross:10.2f} {s.tax:10.2f} "
                   f"{s.deductions:10.2f} {s.net:10.2f}")
    out += [LINE, "DEPARTMENT TOTALS"]
    for dept in sorted(run.by_dept):
        t = run.by_dept[dept]
        out.append(f"  {dept:<4} n={t.count:<3d} gross={t.gross:10.2f} tax={t.tax:9.2f} "
                   f"ded={t.deductions:8.2f} net={t.net:10.2f}")
    g = run.grand
    out += [RULE, f"GRAND TOTAL  gross={g.gross:.2f} tax={g.tax:.2f} ded={g.deductions:.2f} net={g.net:.2f}"]
    if run.rejected:
        out.append(f"WARNING: {run.rejected} line(s) rejected")
    return "\n".join(out) + "\n"


def main(argv: list[str]) -> int:
    if not argv:
        sys.stderr.write("usage: payroll.py <timesheet.csv>\n")
        return 1
    try:
        employees, rejected = parse_timesheet(Path(argv[0]))
    except OSError:
        sys.stderr.write(f"ERROR cannot open {argv[0]}\n")
        return 1
    if not employees:
        sys.stderr.write("ERROR no valid employee records\n")
        return 2
    sys.stdout.write(render_report(run_payroll(employees, rejected)))
    return 0
