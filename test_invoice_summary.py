#!/usr/bin/env python3
"""Tests: invoice bottom Summary (per-company Regular/Overtime/Total
hours + amount, Grand Total) in PDF + invoice page, combined and
single. Run with staging venv python."""
import json, os, shutil, subprocess, sys, tempfile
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

# Mon 2026-11-30 .. Fri 2026-12-04, 10h/day = 50h -> 40 reg + 10 OT
days = ["2026-11-30", "2026-12-01", "2026-12-02", "2026-12-03",
        "2026-12-04"]
entries = []
for i, d in enumerate(days):
    entries.append({"id": f"d{i}", "company": "COA - Drywall",
                    "employee": "Dry Guy", "date": d,
                    "payroll_hours": 10.0})
    entries.append({"id": f"c{i}", "company": "COA - Carpenter",
                    "employee": "Carp Guy", "date": d,
                    "payroll_hours": 10.0})
db = {
  "companies": [co("COA - Carpenter", "coa-carpenter", "COA"),
                co("COA - Drywall", "coa-drywall", "COADRY")],
  "rates": [
    {"id": "r1", "name": "Carp Guy", "company": "COA - Carpenter",
     "staffing": 30, "billing": 40},
    {"id": "r2", "name": "Dry Guy", "company": "COA - Drywall",
     "staffing": 32, "billing": 39}],
  "entries": entries, "expenses": [], "settings": {}, "aliases": [],
  "invoices": [],
}
json.dump(db, open(os.path.join(app_dir, "data_payroll.json"), "w"))
sys.path.insert(0, app_dir)
from flask import Flask
import payroll_bp
app = Flask(__name__, template_folder=os.path.join(app_dir, "templates"))
app.secret_key = "test"
app.register_blueprint(payroll_bp.bp, url_prefix="/payroll")
client = app.test_client()
carp = payroll_bp.find_company("coa-carpenter")
dry = payroll_bp.find_company("coa-drywall")
start, end = date(2026, 11, 30), date(2026, 12, 6)

# Combined: Carpenter 40/10/50 $2,200; Drywall 40/10/50 $2,145;
# Grand 80/20/100 $4,345
inv, included = payroll_bp._invoice_data(carp, start, end, [dry])
summ = payroll_bp._invoice_summary(inv, carp["name"])
check("combined rows", summ["rows"] == [
    {"company": "COA - Carpenter", "regular_hours": 40.0,
     "overtime_hours": 10.0, "total_hours": 50.0, "amount": 2200.0},
    {"company": "COA - Drywall", "regular_hours": 40.0,
     "overtime_hours": 10.0, "total_hours": 50.0, "amount": 2145.0}])
check("grand total", summ["grand"]["regular_hours"] == 80.0
      and summ["grand"]["overtime_hours"] == 20.0
      and summ["grand"]["total_hours"] == 100.0
      and summ["grand"]["total"] == 4345.0 and summ["combined"])

bank = payroll_bp._company_bank(carp)
pdf = payroll_bp._invoice_pdf_bytes(carp, start, end, "COA12042026",
                                    inv, bank, fit_one_page=True)
path = os.path.join(app_dir, "combined.pdf")
open(path, "wb").write(pdf)
txt = subprocess.run(["pdftotext", "-layout", path, "-"],
                     capture_output=True, text=True).stdout
for needle in ("Summary", "Regular Hours", "Overtime Hours",
               "Total Hours", "COA - Carpenter", "COA - Drywall",
               "Grand Total", "80.00", "20.00", "100.00",
               "$2,200.00", "$2,145.00", "$4,345.00"):
    check(f"PDF has {needle!r}", needle in txt)

# Page preview carries the same summary
r = client.get("/payroll/coa-carpenter/invoice?from=2026-11-30"
               "&to=2026-12-06&combine=coa-drywall")
html = r.get_data(as_text=True)
check("page summary", r.status_code == 200 and "Summary" in html
      and "Grand Total" in html and "80.00" in html
      and "$4,345.00" in html)
# Summary reads bigger than body (user request): PDF body+2pt with
# taller rows, preview enlarged with bold Grand Total.
_src = open(os.path.join(HERE, "payroll_bp.py")).read()
check("PDF summary font body+2", "SUM_BODY = BODY + 2" in _src
      and "SUM_ROW = max(ROW, _invoice_row_floor(SUM_BODY))" in _src
      and "summary_h = 3 + SUM_TITLE_H + SUM_ROW" in _src)
check("preview summary enlarged", "invoice-summary" in html
      and "font-size:1.1rem" in html
      and ".invoice-summary tr.total td{font-weight:700}" in html)
_pages = subprocess.run(["pdfinfo", path], capture_output=True,
                        text=True).stdout
check("combined fit still one page", "Pages:           1" in _pages
      or "Pages: 1" in _pages)

# Single company: summary for that company, no Grand Total row
inv1, _ = payroll_bp._invoice_data(dry, start, end)
summ1 = payroll_bp._invoice_summary(inv1, dry["name"])
check("single row", len(summ1["rows"]) == 1
      and summ1["rows"][0]["company"] == "COA - Drywall"
      and summ1["rows"][0]["amount"] == 2145.0
      and not summ1["combined"])
pdf1 = payroll_bp._invoice_pdf_bytes(dry, start, end, "COADRY12042026",
                                     inv1, payroll_bp._company_bank(dry),
                                     fit_one_page=True)
path1 = os.path.join(app_dir, "single.pdf")
open(path1, "wb").write(pdf1)
txt1 = subprocess.run(["pdftotext", "-layout", path1, "-"],
                      capture_output=True, text=True).stdout
check("single PDF summary, no grand",
      "Summary" in txt1 and "COA - Drywall" in txt1
      and "Grand Total" not in txt1)

print(f"\n{sum(PASS)}/{len(PASS)} passed")
sys.exit(0 if all(PASS) else 1)
