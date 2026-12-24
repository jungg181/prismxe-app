#!/usr/bin/env python3
"""Tests: invoice combine with MULTIPLE companies via checkboxes.
Run with staging venv python."""
import json, os, shutil, sys, tempfile
from datetime import date

HERE = os.path.dirname(os.path.abspath(__file__))
PASS = []
def check(name, cond):
    PASS.append(cond)
    print(("PASS " if cond else "FAIL ") + name)

app_dir = tempfile.mkdtemp()
for f in ("payroll_bp.py", "payroll_calc.py", "payroll_import_app.py"):
    shutil.copy(os.path.join(HERE, f), app_dir)
shutil.copytree(os.path.join(HERE, "templates"),
                os.path.join(app_dir, "templates"))

def co(name, slug, prefix):
    return {"name": name, "slug": slug, "prefix": prefix, "active": True,
            "vendor": "COA", "category": slug, "ship_to": "Queen Creek AZ"}

db = {
  "companies": [co("COA - Drywall", "coa-drywall", "COADRY"),
                co("COA - Carpenter", "coa-carpenter", "COA"),
                co("FireWatcher", "firewatcher", "FW"),
                co("PrismXE", "prismxe", "PRISM")],
  "rates": [
    {"id": "r1", "name": "Dry Guy", "company": "COA - Drywall",
     "staffing": 32, "billing": 39},
    {"id": "r2", "name": "Carp Guy", "company": "COA - Carpenter",
     "staffing": 30, "billing": 39},
    {"id": "r3", "name": "Fire Guy", "company": "FireWatcher",
     "staffing": 25, "billing": 39}],
  "entries": [
    {"id": "e1", "company": "COA - Drywall", "employee": "Dry Guy",
     "date": "2026-12-01", "payroll_hours": 10.0},
    {"id": "e2", "company": "COA - Carpenter", "employee": "Carp Guy",
     "date": "2026-12-01", "payroll_hours": 10.0},
    {"id": "e3", "company": "FireWatcher", "employee": "Fire Guy",
     "date": "2026-12-01", "payroll_hours": 10.0}],
  "expenses": [], "settings": {}, "aliases": [], "invoices": [],
}
json.dump(db, open(os.path.join(app_dir, "data_payroll.json"), "w"))
sys.path.insert(0, app_dir)
from flask import Flask
import payroll_bp
app = Flask(__name__, template_folder=os.path.join(app_dir, "templates"))
app.secret_key = "test"
app.register_blueprint(payroll_bp.bp, url_prefix="/payroll")
client = app.test_client()
dry = payroll_bp.find_company("coa-drywall")

# --- parsing: repeated, comma, dedupe, primary, unknown ---
with app.test_request_context(
        "/x?combine=coa-carpenter&combine=firewatcher,coa-carpenter"
        "&combine=coa-drywall&combine=nope&combine="):
    got = [c["slug"] for c in payroll_bp._combine_companies(dry)]
check("parse repeated+comma, dedupe, primary+unknown dropped",
      got == ["coa-carpenter", "firewatcher"])

# --- merged totals: 3 companies x 10h x $39 = $1,170 ---
inv, included = payroll_bp._invoice_data(
    dry, date(2026, 12, 1), date(2026, 12, 15),
    [payroll_bp.find_company("coa-carpenter"),
     payroll_bp.find_company("firewatcher")])
check("2 combines merged total", inv["total"] == 1170.0)
check("included primary first, 3 companies",
      [c["slug"] for c in included] ==
      ["coa-drywall", "coa-carpenter", "firewatcher"])
check("lines tagged with company",
      {ln["company"] for ln in inv["lines"]} ==
      {"COA - Drywall", "COA - Carpenter", "FireWatcher"})

# --- single combine (old ?combine=slug) still works ---
inv1, inc1 = payroll_bp._invoice_data(
    dry, date(2026, 12, 1), date(2026, 12, 15),
    payroll_bp.find_company("firewatcher"))
check("single dict combine still works",
      inv1["total"] == 780.0 and len(inc1) == 2)

# --- page: checkboxes, checked state, subtitle, company column ---
r = client.get("/payroll/coa-drywall/invoice?from=2026-12-01&to=2026-12-15"
               "&combine=coa-carpenter&combine=firewatcher")
html = r.get_data(as_text=True)
check("page 200", r.status_code == 200)
check("checkboxes rendered, no select",
      html.count('type="checkbox" name="combine"') == 3
      and '<select id="combine"' not in html)
check("both checked, prismxe unchecked",
      'value="coa-carpenter" checked' in html
      and 'value="firewatcher" checked' in html
      and 'value="prismxe" checked' not in html)
check("subtitle lists combined names",
      "Combined with COA - Carpenter, FireWatcher" in html)
check("company column + all employees + total",
      "<th>Company</th>" in html and "Carp Guy" in html
      and "Fire Guy" in html and "$1,170.00" in html)
check("PDF form carries both combines",
      html.count('<input type="hidden" name="combine"') == 2)

# --- page: no combine -> single company, no company column ---
r = client.get("/payroll/coa-drywall/invoice?from=2026-12-01&to=2026-12-15")
html = r.get_data(as_text=True)
check("single company unchanged",
      "$390.00" in html and "Combined with" not in html
      and "Summary" in html and "Grand Total" not in html)

print(f"\n{sum(PASS)}/{len(PASS)} passed")
sys.exit(0 if all(PASS) else 1)
