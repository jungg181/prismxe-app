#!/usr/bin/env python3
"""Employee calendar page shows Prepaid when it exists in the
viewed period (user 2026-12-24), nothing when it doesn't."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import payroll_bp
from flask import Flask

fails = []
def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name, extra)
    if not cond: fails.append(name)

app = Flask(__name__, template_folder="templates")
app.secret_key = "t"
app.register_blueprint(payroll_bp.bp)
payroll_bp.DB.clear()
payroll_bp.DB.update({
    "companies": [{"name": "PrismXE", "slug": "prismxe",
                   "prefix": "PRISM", "active": True}],
    "rates": [{"id": "r1", "name": "Carlos Barranco",
               "company": "PrismXE", "staffing": 22, "billing": 39}],
    "entries": [{"id": f"e{i}", "company": "PrismXE",
                 "employee": "Carlos Barranco", "date": d,
                 "payroll_hours": 8, "clock_in": "07:00",
                 "clock_out": "15:00"}
                for i, d in enumerate(["2026-12-07", "2026-12-08",
                                       "2026-12-09", "2026-12-10",
                                       "2026-12-11"])],  # 40h x $22 = $880
    "advances": [
        {"id": "adv-1", "company": "PrismXE",
         "employee": "Carlos Barranco", "date": "2026-12-09",
         "amount": 300, "note": "cash",
         "period_from": "2026-12-07", "period_to": "2026-12-13"},
        {"id": "adv-2", "company": "PrismXE",
         "employee": "Carlos Barranco", "date": "2026-11-20",
         "amount": 999, "note": "old period",
         "period_from": "2026-11-16", "period_to": "2026-11-22"},
        {"id": "adv-3", "company": "PrismXE",
         "employee": "Someone Else", "date": "2026-12-09",
         "amount": 555, "note": "",
         "period_from": "2026-12-07", "period_to": "2026-12-13"}],
    "paid_markers": [], "aliases": [], "settings": {},
    "expenses": [], "variances": [], "commissions": []})
payroll_bp.save_db = lambda: None
c = app.test_client()
base = "/payroll/prismxe/employee?name=Carlos%20Barranco"

html = c.get(base + "&from=2026-12-07&to=2026-12-13").get_data(as_text=True)
check("prepaid section shown", "<h3>Prepaid</h3>" in html)
check("amount + paid date + period + note",
      "$300.00" in html and "2026-12-09" in html
      and "for period Dec 7" in html and "cash" in html)
check("total prepaid", "Total Prepaid" in html)
check("earned less prepaid net",
      "Less Prepaid" in html and "-$300.00" in html
      and "Net <b>$580.00</b>" in html)
check("other-period prepaid excluded", "$999.00" not in html)
check("other employee prepaid excluded", "$555.00" not in html)

html2 = c.get(base + "&from=2026-12-14&to=2026-12-20").get_data(as_text=True)
check("no prepaid in period: no section",
      "<h3>Prepaid</h3>" not in html2 and "Less Prepaid" not in html2)

print("FAILURES", fails if fails else "none")
sys.exit(1 if fails else 0)
