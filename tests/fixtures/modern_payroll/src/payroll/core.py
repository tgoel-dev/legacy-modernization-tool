"""Pure payroll business rules. Float arithmetic is kept on purpose: the legacy
half-up rounding operates on binary floats and the output must stay byte-identical."""

from __future__ import annotations

from dataclasses import dataclass, field

TAX_BRACKETS: tuple[tuple[float, float, float], ...] = (
    (0, 500, 0.10), (500, 1500, 0.15), (1500, 3000, 0.22), (3000, 999_999_999, 0.30),
)
UNION_DUES: dict[str, float] = {"ENG": 12.5, "OPS": 9.75, "SAL": 0.0, "ADM": 5.0}
OVERTIME_LIMIT = 40
OVERTIME_MULTIPLIER = 1.5
PENSION_RATE = 0.04


@dataclass(frozen=True)
class Employee:
    emp_id: str
    name: str
    dept: str
    rate: float
    hours: float
    pay_type: str


@dataclass(frozen=True)
class Payslip:
    employee: Employee
    gross: float
    tax: float
    deductions: float
    net: float


@dataclass
class Totals:
    count: int = 0
    gross: float = 0.0
    tax: float = 0.0
    deductions: float = 0.0
    net: float = 0.0

    def add(self, slip: Payslip) -> None:
        self.count += 1
        self.gross += slip.gross
        self.tax += slip.tax
        self.deductions += slip.deductions
        self.net += slip.net


@dataclass
class PayrollRun:
    payslips: list[Payslip] = field(default_factory=list)
    by_dept: dict[str, Totals] = field(default_factory=dict)
    grand: Totals = field(default_factory=Totals)
    rejected: int = 0


def round_half_up(value: float) -> float:
    """Legacy cent rounding (half-up on the float value)."""
    return int(value * 100 + 0.5) / 100.0


def calc_tax(gross: float) -> float:
    tax = 0.0
    for low, high, rate in TAX_BRACKETS:
        if gross > low:
            tax += ((gross if gross < high else high) - low) * rate
    return round_half_up(tax)


def calc_gross(emp: Employee) -> float:
    if emp.pay_type == "S":
        return round_half_up(emp.rate)
    if emp.hours > OVERTIME_LIMIT:
        extra = (emp.hours - OVERTIME_LIMIT) * emp.rate * OVERTIME_MULTIPLIER
        return round_half_up(OVERTIME_LIMIT * emp.rate + extra)
    return round_half_up(emp.hours * emp.rate)


def make_payslip(emp: Employee) -> Payslip:
    gross = calc_gross(emp)
    tax = calc_tax(gross)
    deductions = round_half_up(gross * PENSION_RATE)
    if emp.dept in UNION_DUES:
        deductions = round_half_up(deductions + UNION_DUES[emp.dept])
    return Payslip(emp, gross, tax, deductions, round_half_up(gross - tax - deductions))


def run_payroll(employees: list[Employee], rejected: int = 0) -> PayrollRun:
    result = PayrollRun(rejected=rejected)
    for emp in employees:
        slip = make_payslip(emp)
        result.payslips.append(slip)
        result.by_dept.setdefault(emp.dept, Totals()).add(slip)
        result.grand.add(slip)
    return result
