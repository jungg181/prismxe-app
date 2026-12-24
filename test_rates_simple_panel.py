#!/usr/bin/env python3
"""Tests: simple Rates edit panel — Staffing/Billing Day/Billing Night +
Save in one row, everything else under collapsed More options, Enter saves."""
import json, os, re, shutil, sys, tempfile
HERE = os.path.dirname(os.path.abspath(__file__))
PASS = []
def check(name, cond):
    PASS.append(cond); print(("PASS " if cond else "FAIL ") + name)

app_dir = tempfile.mkdtemp()
for f in ("payroll_bp.py", "payroll_calc.py", "payroll_import_app.py",
          "master_auth.py"):
    if os.path.exists(os.path.join(HERE, f)):
        shutil.copy(os.path.join(HERE, f), app_dir)
shutil.copytree(os.path.join(HERE, "templates"),
                os.path.join(app_dir, "templates"))

def co(name, slug, prefix):
    return {"name": name, "slug": slug, "prefix": prefix, "active": True,
            "vendor": "COA", "category": slug, "ship_to": "Queen Creek AZ"}

db = {
  "companies": [co("COA - Drywall", "coa-drywall", "COADRY")],
  "rates": [
    {"id": "r1", "name": "Kelvin Cota Hoo", "company": "COA - Drywall",
     "staffing": 37, "billing": 39, "billing_night": None,
     "shift": "", "position": ""},
    {"id": "r2", "name": "Kelvin Cota Hoo", "company": "COA - Drywall",
     "staffing": 35, "billing": 39, "effective_from": "2026-11-01"}],
  "entries": [
    {"id": "e1", "company": "COA - Drywall", "employee": "No Rate Ned",
     "date": "2026-12-01", "payroll_hours": 8.0}],
  "expenses": [], "settings": {}, "aliases": [], "invoices": [],
  "paid_markers": [], "employee_status": {},
}
json.dump(db, open(os.path.join(app_dir, "data_payroll.json"), "w"))
sys.path.insert(0, app_dir)
from flask import Flask
import payroll_bp
app = Flask(__name__, template_folder=os.path.join(app_dir, "templates"))
app.secret_key = "test"
app.register_blueprint(payroll_bp.bp, url_prefix="/payroll")
client = app.test_client()

for label, url in [("company", "/payroll/coa-drywall/rates"),
                   ("all", "/payroll/rates")]:
    r = client.get(url)
    h = r.get_data(as_text=True)
    check(label + " page 200", r.status_code == 200)
    main = re.search(r'<div class="rate-main">(.*?)</div>\s*<div class="rate-more" hidden>',
                     h, re.S)
    check(label + " main row exists", bool(main))
    if main:
        m = main.group(1)
        check(label + " main has staffing/billing day/night",
              all(x in m for x in ("Staffing Rate", "Billing — Day",
                                   "Billing — Night")))
        check(label + " main has Save", "data-panel-save" in m and ">Save<" in m)
        check(label + " main has More options toggle", "data-more-toggle" in m)
        check(label + " main has no From/Shift/Position/Payroll Company",
              all(x not in m for x in ("Start date", ">Shift<", ">Position<",
                                       "Payroll Company", "Add change", "Remove")))
    more = re.search(r'<div class="rate-more" hidden>(.*?)</div>\s*</div>\s*{%|'
                     r'<div class="rate-more" hidden>(.*?)Add change', h, re.S)
    check(label + " more options collapsed by default",
          'class="rate-more" hidden' in h)
    for field in ("effective_from_r1", "start_date_r1", "shift_r1",
                  "position_r1", "payroll_company_r1", "staffing_r1",
                  "billing_r1", "billing_night_r1"):
        check(label + " field kept " + field, f'name="{field}"' in h)
    check(label + " Add change kept", "Add change" in h)
    check(label + " Remove kept", ">Remove<" in h)
    check(label + " Enter saves JS", "Enter in a rate box" in h
          and "ev.key !== 'Enter'" in h)
    check(label + " uniform 160px main inputs",
          "grid-template-columns:repeat(3,160px)" in h)

# missing-rate panel (company page) is simple too
h = client.get("/payroll/coa-drywall/rates").get_data(as_text=True)
check("missing panel Add rate in main row",
      bool(re.search(r'rate-main">.*?Add rate.*?rate-more" hidden', h, re.S)))

# save still works through the same form fields
r = client.post("/payroll/coa-drywall/rates", data={
    "action": "update_all", "return_employee": "Kelvin Cota Hoo",
    "staffing_r1": "38", "billing_r1": "40", "billing_night_r1": "44",
    "effective_from_r1": "", "start_date_r1": "", "shift_r1": "",
    "position_r1": "", "payroll_company_r1": ""})
check("save post ok", r.status_code in (200, 302))
saved = json.load(open(os.path.join(app_dir, "data_payroll.json")))
row = [x for x in saved["rates"] if x["id"] == "r1"][0]
check("save updated rates", row["staffing"] == 38 and row["billing"] == 40
      and row["billing_night"] == 44)

print(f"\n{sum(PASS)}/{len(PASS)} passed")
sys.exit(0 if all(PASS) else 1)
