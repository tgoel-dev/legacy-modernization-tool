# rates.py - tax and deduction tables
# last updated 2009 by JK

TAX_BRACKETS = [[0, 500, 0.10], [500, 1500, 0.15], [1500, 3000, 0.22], [3000, 999999999, 0.30]]
UNION_DUES = {'ENG': 12.5, 'OPS': 9.75, 'SAL': 0.0, 'ADM': 5.0}
OT_LIMIT = 40
OT_MULT = 1.5
PENSION_PCT = 0.04
