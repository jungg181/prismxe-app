#!/usr/bin/env python3
"""Hanseong documents read 'Hanseong Arizona LLC' (stored vendor is
'Hanseong USA'); internal name/slug unchanged. Invoice preview/PDF/
Excel TO COMPANY + timesheet title. Other companies unchanged."""
import io, json, os, shutil, subprocess, sys, tempfile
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

def co(name, slug, prefix, vendor):
    return {"name": name, "slug": slug, "prefix": prefix, "active": True,
            "vendor": vendor, "category": "LG Alpha Hanseong Arizona",
            "ship_to": "Queen Creek AZ"}

days = ["2026-11-30", "2026-12-01"]
entries = [{"id": f"h{i}", "company": "Hanseong",
            "employee": "Helper Guy", "date": d, "payroll_hours": 10.0}
           for i, d in enumerate(days)]
db = {"companies": [co("Hanseong", "hanseong", "HS", "Hanseong USA"),
                    co("COA - Carpenter", "coa-carpenter", "COA", "COA")],
      "rates": [{"id": "r1", "name": "Helper Guy", "company": "Hanseong",
                 "staffing": 25, "billing": 35, "billing_night": 39}],
      "entries": entries, "expenses": [], "settings": {},
      "aliases": [], "invoices": []}
json.dump(db, open(os.path.join(app_dir, "data_payroll.json"), "w"))
sys.path.insert(0, app_dir)
from flask import Flask
import payroll_bp
app = Flask(__name__, template_folder=os.path.join(app_dir, "templates"))
app.secret_key = "test"
app.register_blueprint(payroll_bp.bp, url_prefix="/payroll")
client = app.test_client()

hs = payroll_bp.find_company("hanseong")
carp = payroll_bp.find_company("coa-carpenter")
check("doc vendor Hanseong -> LLC",
      payroll_bp._doc_vendor_name(hs) == "Hanseong Arizona LLC")
check("doc vendor other unchanged",
      payroll_bp._doc_vendor_name(carp) == "COA")
check("internal name/slug unchanged",
      hs["name"] == "Hanseong" and hs["slug"] == "hanseong"
      and hs["vendor"] == "Hanseong USA")

r = client.get("/payroll/hanseong/invoice?from=2026-11-30&to=2026-12-13")
html = r.get_data(as_text=True)
check("preview shows LLC, not USA",
      r.status_code == 200 and "Hanseong Arizona LLC" in html
      and "Hanseong USA" not in html)

r = client.get("/payroll/hanseong/invoice/pdf?from=2026-11-30&to=2026-12-13")
check("invoice PDF 200", r.status_code == 200)
path = os.path.join(app_dir, "doc.pdf")
open(path, "wb").write(r.get_data())
text = subprocess.run(["pdftotext", "-layout", path, "-"],
                      capture_output=True, text=True).stdout
check("invoice PDF COMPANY LLC",
      "Hanseong Arizona LLC" in text and "Hanseong USA" not in text)

r = client.get("/payroll/hanseong/invoice/xlsx?from=2026-11-30&to=2026-12-13")
from openpyxl import load_workbook
ws = load_workbook(io.BytesIO(r.get_data()))["Invoice"]
check("invoice Excel COMPANY LLC",
      ws["A9"].value == "COMPANY : Hanseong Arizona LLC")

r = client.get("/payroll/hanseong/timesheets/pdf?from=2026-11-30&to=2026-12-13")
check("timesheets PDF 200", r.status_code == 200)
path = os.path.join(app_dir, "doc.pdf")
open(path, "wb").write(r.get_data())
text = subprocess.run(["pdftotext", "-layout", path, "-"],
                      capture_output=True, text=True).stdout
check("timesheet title LLC",
      "Hanseong Arizona LLC - Employee Timesheet" in text)

print(f"{sum(PASS)}/{len(PASS)} PASS")
sys.exit(0 if all(PASS) else 1)
