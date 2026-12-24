#!/usr/bin/env python3
"""Tests: no 12h patrol cap; weird hours (>14h) blinking badge."""
import json, os, shutil, sys, tempfile
from datetime import date
HERE = os.path.dirname(os.path.abspath(__file__))
PASS = []
def check(name, cond):
    PASS.append(bool(cond)); print(("PASS " if cond else "FAIL ") + name)

sys.path.insert(0, HERE)
from payroll_import_app import patrol_rows
data = {"workers": [{"email": "luis@x.com", "name": "Luis Diaz"},
                    {"email": "norm@x.com", "name": "Normal Ned"}],
        "punches": [
            {"id": "p1", "email": "luis@x.com", "name": "Luis Diaz",
             "action": "in", "ts": "2026-12-18T19:34:58"},
            {"id": "p2", "email": "luis@x.com", "name": "Luis Diaz",
             "action": "out", "ts": "2026-12-20T18:57:36"},
            {"id": "p3", "email": "norm@x.com", "name": "Normal Ned",
             "action": "in", "ts": "2026-12-18T19:00:00"},
            {"id": "p4", "email": "norm@x.com", "name": "Normal Ned",
             "action": "out", "ts": "2026-12-19T07:00:00"}]}
rows, _ = patrol_rows(data, date(2026, 12, 14), date(2026, 12, 20))
by = {r["employee"]: r for r in rows}
check("47h pair imports full span, not capped 12",
      by["Luis Diaz"]["hours"] == 47.5)
check("normal 12h unchanged", by["Normal Ned"]["hours"] == 12.0)
check("clock_out_date kept",
      by["Luis Diaz"]["clock_out_date"] == "2026-12-20")

app_dir = tempfile.mkdtemp()
for f in ("payroll_bp.py", "payroll_calc.py", "payroll_import_app.py",
          "master_auth.py"):
    if os.path.exists(os.path.join(HERE, f)):
        shutil.copy(os.path.join(HERE, f), app_dir)
shutil.copytree(os.path.join(HERE, "templates"),
                os.path.join(app_dir, "templates"))
db = {
  "companies": [{"name": "Hanseong", "slug": "hanseong",
                 "prefix": "HS", "active": True}],
  "rates": [{"id": "r1", "name": "Luis Diaz", "company": "Hanseong",
             "staffing": 30, "billing": 50},
            {"id": "r2", "name": "Normal Ned", "company": "Hanseong",
             "staffing": 25, "billing": 35}],
  "entries": [
    # old capped row: payroll 12h but span 47.38h -> still flagged
    {"id": "e1", "company": "Hanseong", "employee": "Luis Diaz",
     "date": "2026-12-18", "payroll_hours": 12.0,
     "clock_in": "19:34", "clock_out": "18:57",
     "clock_out_date": "2026-12-20"},
    {"id": "e2", "company": "Hanseong", "employee": "Normal Ned",
     "date": "2026-12-18", "payroll_hours": 12.0,
     "clock_in": "19:00", "clock_out": "7:00",
     "clock_out_date": "2026-12-19"}],
  "expenses": [], "settings": {}, "aliases": [], "invoices": [],
  "paid_markers": [], "advances": []}
json.dump(db, open(os.path.join(app_dir, "data_payroll.json"), "w"))
sys.path.insert(0, app_dir)
for m in list(sys.modules):
    if m.startswith("payroll"):
        del sys.modules[m]
from flask import Flask
import payroll_bp
app = Flask(__name__, template_folder=os.path.join(app_dir, "templates"))
app.secret_key = "test"
app.register_blueprint(payroll_bp.bp, url_prefix="/payroll")
html = app.test_client().get(
    "/payroll/hanseong?from=2026-12-14&to=2026-12-20").get_data(as_text=True)
check("badge renders for weird day", "weird-badge" in html and "⚠ 47.38h" in html)
check("badge in employee row + days + hours-per-day (>=3)",
      html.count("⚠ 47.38h") >= 3)
check("normal 12h has no badge", "⚠ 12h" not in html)
check("blink css + reduced motion",
      "weird-blink" in html and "prefers-reduced-motion" in html)
check("issues aligned to 14h", "Day over 14h" in html)
print("FAILURES", PASS.count(False))
sys.exit(1 if False in PASS else 0)
