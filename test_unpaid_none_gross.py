"""Regression: _unpaid_summary must not crash on None day gross.

2026-12-24: /payroll/prismxe?from=2026-11-01&to=2026-12-15 500,
sum(detail[d]["gross_pay"]) int + None. A 0h day before the
employee's rate took effect has gross_pay None in days_detail
while the row itself is rated.
"""
from datetime import date

import payroll_bp
from payroll_calc import compute_payroll

entries = [
    # 0h tap before rate effective date
    {"company": "PrismXE", "employee": "Rated Later",
     "date": "2026-11-03", "payroll_hours": 0.0},
    {"company": "PrismXE", "employee": "Rated Later",
     "date": "2026-11-10", "payroll_hours": 8.0},
    # fully no-rate worker
    {"company": "PrismXE", "employee": "No Rate",
     "date": "2026-11-10", "payroll_hours": 8.0},
]
rates = [{"name": "Rated Later", "company": "PrismXE",
          "staffing": 25, "billing": 39,
          "effective_from": "2026-11-09"}]
result = compute_payroll(entries, rates, "PrismXE",
                         date(2026, 11, 1), date(2026, 12, 15))
rows = {r["employee"]: r for r in result["rows"]}
assert rows["Rated Later"]["gross_pay"] == 200.0, rows["Rated Later"]
assert rows["Rated Later"]["days_detail"]["2026-11-03"]["gross_pay"] is None
assert rows["No Rate"]["gross_pay"] is None

summary = payroll_bp._unpaid_summary(result, {})
assert summary["gross"]["Rated Later"] == 200.0, summary
assert summary["gross"]["No Rate"] is None, summary
assert summary["gross_total"] == 200.0, summary

# Paid summary with None gross rows mixed in
for r in result["rows"]:
    r["u_gross"] = summary["gross"][r["employee"]]
    r["paid_info"] = {"paid": 0, "worked": 1}
    r["advance_total"] = 0.0
ps = payroll_bp._paid_unpaid_summary(result["rows"])
assert ps["unpaid_gross"] == 200.0, ps

print("test_unpaid_none_gross PASS")
