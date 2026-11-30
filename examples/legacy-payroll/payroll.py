# PAYROLL.PY  -  weekly payroll run
# usage: python payroll.py <timesheet.csv>
#
# DO NOT TOUCH - used by finance every friday
import sys, string
from rates import *

totals = {}
grand = [0, 0, 0, 0]
emps = []
errs = 0

def r2(x):
    # round half up to cents (finance requirement)
    return int(x * 100 + 0.5) / 100.0

def calc_tax(g):
    t = 0.0
    for b in TAX_BRACKETS:
        if g > b[0]:
            if g < b[1]:
                t = t + (g - b[0]) * b[2]
            else:
                t = t + (b[1] - b[0]) * b[2]
    return r2(t)

def load(fn):
    global errs
    f = open(fn)
    lines = f.readlines()
    f.close()
    n = 0
    for l in lines:
        n = n + 1
        l = l.strip()
        if l == '' or l[0] == '#':
            continue
        if n == 1 and l.startswith('emp_id'):
            continue
        p = l.split(',')
        if len(p) != 6:
            sys.stderr.write('ERROR line %d: expected 6 fields, got %d\n' % (n, len(p)))
            errs = errs + 1
            continue
        try:
            rate = float(p[3])
            hrs = float(p[4])
        except:
            sys.stderr.write('ERROR line %d: bad number\n' % n)
            errs = errs + 1
            continue
        emps.append([p[0].strip(), p[1].strip(), string.capwords(p[2].strip()).upper(), rate, hrs, p[5].strip().upper()])

def process():
    for e in emps:
        if e[5] == 'S':
            gross = r2(e[3])          # salaried: rate is weekly salary
        else:
            if e[4] > OT_LIMIT:
                gross = r2(OT_LIMIT * e[3] + (e[4] - OT_LIMIT) * e[3] * OT_MULT)
            else:
                gross = r2(e[4] * e[3])
        tax = calc_tax(gross)
        ded = r2(gross * PENSION_PCT)
        if UNION_DUES.has_key(e[2]) if hasattr(UNION_DUES, 'has_key') else e[2] in UNION_DUES:
            ded = r2(ded + UNION_DUES[e[2]])
        net = r2(gross - tax - ded)
        e.append(gross); e.append(tax); e.append(ded); e.append(net)
        if not totals.has_key(e[2]) if hasattr(totals, 'has_key') else e[2] not in totals:
            totals[e[2]] = [0, 0.0, 0.0, 0.0, 0.0]
        totals[e[2]][0] = totals[e[2]][0] + 1
        totals[e[2]][1] = totals[e[2]][1] + gross
        totals[e[2]][2] = totals[e[2]][2] + tax
        totals[e[2]][3] = totals[e[2]][3] + ded
        totals[e[2]][4] = totals[e[2]][4] + net
        grand[0] = grand[0] + gross
        grand[1] = grand[1] + tax
        grand[2] = grand[2] + ded
        grand[3] = grand[3] + net

def report():
    print('WEEKLY PAYROLL REPORT')
    print('=' * 72)
    print('%-6s %-20s %-4s %10s %10s %10s %10s' % ('ID', 'NAME', 'DEPT', 'GROSS', 'TAX', 'DEDUCT', 'NET'))
    print('-' * 72)
    for e in sorted(emps, key=lambda x: (x[2], x[0])):
        print('%-6s %-20s %-4s %10.2f %10.2f %10.2f %10.2f' % (e[0], e[1][:20], e[2], e[6], e[7], e[8], e[9]))
    print('-' * 72)
    print('DEPARTMENT TOTALS')
    for d in sorted(totals.keys()):
        t = totals[d]
        print('  %-4s n=%-3d gross=%10.2f tax=%9.2f ded=%8.2f net=%10.2f' % (d, t[0], t[1], t[2], t[3], t[4]))
    print('=' * 72)
    print('GRAND TOTAL  gross=%.2f tax=%.2f ded=%.2f net=%.2f' % (grand[0], grand[1], grand[2], grand[3]))
    if errs > 0:
        print('WARNING: %d line(s) rejected' % errs)

if __name__ == '__main__':
    if len(sys.argv) < 2:
        sys.stderr.write('usage: payroll.py <timesheet.csv>\n')
        sys.exit(1)
    try:
        load(sys.argv[1])
    except IOError:
        sys.stderr.write('ERROR cannot open %s\n' % sys.argv[1])
        sys.exit(1)
    if len(emps) == 0:
        sys.stderr.write('ERROR no valid employee records\n')
        sys.exit(2)
    process()
    report()
