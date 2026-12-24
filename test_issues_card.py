#!/usr/bin/env python3
"""Tests: Issues warning card on company page."""
import json, os, shutil, sys, tempfile
from datetime import date, timedelta
HERE = os.path.dirname(os.path.abspath(__file__))
PASS = []
def check(name, cond):
    PASS.append(cond); print(("PASS " if cond else "FAIL ") + name)

app_dir = tempfile.mkdtemp()
for f in ("payroll_bp.py", "payroll_calc.py", "payroll_import_app.py"):
    shutil.copy(os.path.join(HERE, f), app_dir)
shutil.copytree(os.path.join(HERE, "templates"),
                os.path.join(app_dir, "templates"))

def co(name, slug, prefix):
    return {"name": name, "slug": slug, "prefix": prefix, "active": True}

future = (date.today() + timedelta(days=30)).isoformat()
db = {
  "companies": [co("Hanseong", "hanseong", "HS"),
                co("FireWatcher", "firewatcher", "FW")],
  "rates": [
    {"id": "r1", "name": "Mega Mike", "company": "Hanseong",
     "staffing": 25, "billing": 35},
    {"id": "r2", "name": "Prepaid Pam", "company": "Hanseong",
     "staffing": 25, "billing": 35},
    {"id": "r3", "name": "Dupe Dan", "company": "Hanseong",
     "staffing": 25, "billing": 35},
    {"id": "r4", "name": "Clean Cara", "company": "FireWatcher",
     "staffing": 25, "billing": 39}],
  "entries": [
    {"id": "e1", "company": "Hanseong", "employee": "Mega Mike",
     "date": "2026-12-01", "payroll_hours": 182.4},
    {"id": "e2", "company": "Hanseong", "employee": "No Rate Ned",
     "date": "2026-12-01", "payroll_hours": 8.0},
    {"id": "e3", "company": "Hanseong", "employee": "Prepaid Pam",
     "date": "2026-12-01", "payroll_hours": 8.0},
    {"id": "e4", "company": "Hanseong", "employee": "Dupe Dan",
     "date": "2026-12-02", "payroll_hours": 8.0,
     "clock_in": "7:00", "clock_out": "7:00"},
    {"id": "e5", "company": "Hanseong", "employee": "Dupe Dan",
     "date": "2026-12-02", "payroll_hours": 8.0,
     "clock_in": "19:00", "clock_out": "7:00",
     "clock_out_date": "2026-12-03"},
    {"id": "e6", "company": "Hanseong", "employee": "Mega Mike",
     "date": future, "payroll_hours": 8.0},
    {"id": "e7", "company": "FireWatcher", "employee": "Clean Cara",
     "date": "2026-12-01", "payroll_hours": 8.0}],
  "expenses": [], "settings": {}, "aliases": [], "invoices": [],
  "paid_markers": [],
  "advances": [{"id": "a1", "company": "Hanseong",
                "employee": "Prepaid Pam", "date": "2026-12-01",
                "amount": 1000.0, "note": ""}],
}
json.dump(db, open(os.path.join(app_dir, "data_payroll.json"), "w"))
sys.path.insert(0, app_dir)
from flask import Flask
import payroll_bp
app = Flask(__name__, template_folder=os.path.join(app_dir, "templates"))
app.secret_key = "test"
app.register_blueprint(payroll_bp.bp, url_prefix="/payroll")
client = app.test_client()

end = (date.today() + timedelta(days=60)).isoformat()
html = client.get(f"/payroll/hanseong?from=2026-12-01&to={end}").get_data(as_text=True)
check("card shown", "Issues — check needed" in html)
check("no rate flagged", "No rate" in html and "No Rate Ned" in html)
check("mega day flagged", "Day over 14h" in html and "182.4h" in html)
check("excess prepaid flagged",
      "Excess prepaid" in html and "Prepaid Pam" in html
      and "Negative Remaining" not in html)
check("duplicate flagged", "Duplicate entries" in html)
check("clock-out flagged once (overnight exempt)",
      html.count("Clock-out not after clock-in") == 1)
check("future flagged", "Future date" in html and future in html)
check("rate variance card gone", "Rate Variance" not in html)

clean = client.get("/payroll/firewatcher?from=2026-12-01&to=2026-12-15").get_data(as_text=True)
check("no issues = no card", "Issues — check needed" not in clean)

comb = client.get(f"/payroll/firewatcher?from=2026-12-01&to={end}&combine=hanseong").get_data(as_text=True)
check("combine includes other company issues",
      "Issues — check needed" in comb and "Mega Mike" in comb)

print("FAILURES:", PASS.count(False))
sys.exit(1 if False in PASS else 0)
