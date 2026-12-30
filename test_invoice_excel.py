#!/usr/bin/env python3
"""Tests: editable invoice Excel download with live formulas.
Line TOTAL =ROUND(UNIT PRICE*QTY,2); Summary hours/Billing Gross are
SUMIFS over the lines; Labour/Expenses/Grand/SUB TOTAL/TOTAL sum
those cells; DUE DATE = issue date + Due weeks*7. Values are proven
by recalculating with LibreOffice, including after editing a QTY.
Combined invoices included. Run with staging venv python."""
import csv, io, json, os, shutil, subprocess, sys, tempfile
from datetime import date, datetime, timedelta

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

# Mon 2026-11-30 .. Fri 2026-12-04, 10h/day = 50h -> 40 reg + 10 OT
days = ["2026-11-30", "2026-12-01", "2026-12-02", "2026-12-03",
        "2026-12-04"]
entries = []
for i, d in enumerate(days):
    entries.append({"id": f"h{i}", "company": "Hanseong",
                    "employee": "Helper Guy", "date": d,
                    "payroll_hours": 10.0})
    entries.append({"id": f"c{i}", "company": "COA - Carpenter",
                    "employee": "Carp Guy", "date": d,
                    "payroll_hours": 10.0})
db = {
  "companies": [co("Hanseong", "hanseong", "HS", "Hanseong USA"),
                co("COA - Carpenter", "coa-carpenter", "COA", "COA")],
  "rates": [
    {"id": "r1", "name": "Helper Guy", "company": "Hanseong",
     "staffing": 25, "billing": 35, "billing_night": 39},
    {"id": "r2", "name": "Carp Guy", "company": "COA - Carpenter",
     "staffing": 30, "billing": 40}],
  "entries": entries,
  "expenses": [{"id": "e1", "company": "Hanseong",
                "description": "Materials", "amount": 100.0,
                "from": "2026-11-30", "to": "2026-12-13"}],
  "settings": {}, "aliases": [], "invoices": [],
}
json.dump(db, open(os.path.join(app_dir, "data_payroll.json"), "w"))
sys.path.insert(0, app_dir)
from flask import Flask
import payroll_bp
app = Flask(__name__, template_folder=os.path.join(app_dir, "templates"))
app.secret_key = "test"
app.register_blueprint(payroll_bp.bp, url_prefix="/payroll")
client = app.test_client()
today = datetime.now(payroll_bp.PHOENIX).date()
hs = payroll_bp.find_company("hanseong")
carp = payroll_bp.find_company("coa-carpenter")
start, end = date(2026, 11, 30), date(2026, 12, 13)

from openpyxl import load_workbook

def recalc_values(xlsx_bytes, name):
    """Recalculate with LibreOffice -> {(row, col0): text} via CSV."""
    src = os.path.join(app_dir, name + ".xlsx")
    open(src, "wb").write(xlsx_bytes)
    outdir = os.path.join(app_dir, name + "_out")
    os.makedirs(outdir, exist_ok=True)
    subprocess.run(["soffice", "--headless", "--calc",
                    "--convert-to", "csv", "--outdir", outdir, src],
                   capture_output=True, timeout=120)
    rows = list(csv.reader(open(os.path.join(outdir, name + ".csv"))))
    return rows

def find_row(rows, text, col=0):
    for i, r in enumerate(rows):
        if len(r) > col and r[col].strip() == text:
            return i
    return -1

def num(rows, r, c):
    return float(rows[r][c].replace("$", "").replace(",", ""))

# --- Single-company invoice Excel via the route ---
r = client.get("/payroll/hanseong/invoice/xlsx?from=2026-11-30"
               "&to=2026-12-13&due_weeks=3")
check("xlsx route 200 + mime", r.status_code == 200
      and "spreadsheetml" in r.mimetype
      and ".xlsx" in r.headers.get("Content-Disposition", ""))
data = r.get_data()
wb = load_workbook(io.BytesIO(data))
ws = wb["Invoice"]
check("header fields", ws["A2"].value.startswith("Prism Multiple")
      and ws["E2"].value.startswith("HS")
      and "Hanseong Arizona" in ws["E3"].value
      and ws["E4"].value == "(11/30~12/13)"
      and ws["A9"].value == "COMPANY : Hanseong Arizona LLC"
      and ws["D8"].value == "Queen Creek AZ"
      and ws["A13"].value == "11/30/2026~12/13/2026"
      and ws["C13"].value == "Jungseok Kang")
check("due weeks input + due date formula from issue (today)",
      ws["E5"].value == 3
      and ws["E13"].value
      == f"=DATE({today.year},{today.month},{today.day})+$E$5*7")
check("no editable-copy note + no freeze panes",
      not any(isinstance(c.value, str)
              and "Editable copy" in c.value
              for row in ws.iter_rows() for c in row)
      and ws.freeze_panes is None)
check("items header", [ws.cell(row=14, column=c).value
                       for c in range(1, 7)] ==
      ["NO", "DESCRIPTION", "UNIT PRICE", "UOM", "QTY", "TOTAL"])
# Lines: RH 40x35, OT 10x52.50, expense 1x100 (rows 15,16,17)
check("line inputs + TOTAL formulas",
      ws["A15"].value == "A1" and "(RH)" in ws["B15"].value
      and ws["C15"].value == 35 and ws["E15"].value == 40
      and ws["F15"].value == "=ROUND(C15*E15,2)"
      and "(OT)" in ws["B16"].value and ws["C16"].value == 52.5
      and ws["F16"].value == "=ROUND(C16*E16,2)"
      and ws["B17"].value == "Materials"
      and ws["F17"].value == "=ROUND(C17*E17,2)")
check("helper columns hidden", ws.column_dimensions["G"].hidden
      and ws.column_dimensions["H"].hidden
      and ws["G15"].value == "Hanseong" and ws["H15"].value == "Regular"
      and ws["H16"].value == "Overtime" and ws["H17"].value == "Expense")
formulas = [c.value for row in ws.iter_rows() for c in row
            if isinstance(c.value, str) and c.value.startswith("=")]
check("summary SUMIFS formulas",
      any("SUMIFS" in f and '"Regular"' in f for f in formulas)
      and any("SUMIFS" in f and '"Overtime"' in f for f in formulas)
      and any(f.startswith("=SUMIF(") and "$F$" in f for f in formulas))
check("print setup landscape fit + print area",
      ws.page_setup.orientation == "landscape"
      and ws.page_setup.fitToWidth == 1
      and str(ws.print_area).startswith("'Invoice'!$A$1:$F$"))
check("money/qty formats", ws["C15"].number_format == '"$"#,##0.00'
      and ws["E15"].number_format == "#,##0.00")

rows = recalc_values(data, "single")
lab = find_row(rows, "Labour Total")
exp = find_row(rows, "Expenses Total")
summ = find_row(rows, "Hanseong")
grand = find_row(rows, "Grand Total")
sub = find_row(rows, "SUB TOTAL", col=3)
tot = find_row(rows, "TOTAL", col=3)
check("recalc line totals", num(rows, 14, 5) == 1400
      and num(rows, 15, 5) == 525 and num(rows, 16, 5) == 100)
check("recalc labour/expenses", num(rows, lab, 5) == 1925
      and num(rows, exp, 5) == 100)
check("recalc summary Hanseong 40/10/50 $1,925",
      num(rows, summ, 2) == 40 and num(rows, summ, 3) == 10
      and num(rows, summ, 4) == 50 and num(rows, summ, 5) == 1925)
check("recalc grand incl expenses $2,025",
      num(rows, grand, 2) == 40 and num(rows, grand, 4) == 50
      and num(rows, grand, 5) == 2025)
check("recalc SUB TOTAL/TOTAL $2,025",
      num(rows, sub, 5) == 2025 and num(rows, tot, 5) == 2025)
due3 = today + timedelta(weeks=3)
check("recalc due date today+3 weeks",
      rows[12][4].strip() in (due3.strftime("%m/%d/%Y"),
                              f"{due3.month}/{due3.day}/{due3.year}",
                              due3.isoformat()))

# Editing QTY recalculates: RH 40 -> 50 hours adds 10x$35 = $350
ws["E15"] = 50
buf = io.BytesIO(); wb.save(buf)
rows = recalc_values(buf.getvalue(), "edited")
grand = find_row(rows, "Grand Total")
tot = find_row(rows, "TOTAL", col=3)
check("edit QTY recalculates grand/TOTAL $2,375",
      num(rows, 14, 5) == 1750 and num(rows, grand, 2) == 50
      and num(rows, grand, 5) == 2375 and num(rows, tot, 5) == 2375)

# Download saved the snapshot (like PDF); saved Excel route works
recs = payroll_bp.DB.get("invoices", [])
check("xlsx download saved invoice + due fields",
      len(recs) == 1 and recs[0].get("due_weeks") == 3
      and recs[0].get("issue_date") == today.isoformat()
      and recs[0].get("due_date") == due3.isoformat())
r = client.get(f"/payroll/hanseong/invoices/{recs[0]['id']}/xlsx")
check("saved xlsx route 200", r.status_code == 200
      and "spreadsheetml" in r.mimetype)
ws2 = load_workbook(io.BytesIO(r.get_data()))["Invoice"]
check("saved xlsx keeps due formula/inputs",
      ws2["E5"].value == 3 and ws2["F15"].value == "=ROUND(C15*E15,2)")

# --- Combined invoice: section subtotals + per-company summary ---
r = client.get("/payroll/hanseong/invoice/xlsx?from=2026-11-30"
               "&to=2026-12-13&combine=coa-carpenter&due_weeks=2")
check("combined xlsx 200", r.status_code == 200)
data = r.get_data()
ws = load_workbook(io.BytesIO(data))["Invoice"]
texts = [c.value for row in ws.iter_rows() for c in row
         if isinstance(c.value, str)]
check("combined section rows", "Hanseong" in texts
      and "COA - Carpenter" in texts and texts.count("Subtotal") == 2)
rows = recalc_values(data, "combined")
# Hanseong 40/10/50 $1,925; Carpenter 40/10/50 $2,200; expense $100;
# Grand 80/20/100 $4,225
hs_row = max(i for i, r_ in enumerate(rows)
             if r_ and r_[0].strip() == "Hanseong")
cp_row = max(i for i, r_ in enumerate(rows)
             if r_ and r_[0].strip() == "COA - Carpenter")
grand = find_row(rows, "Grand Total")
tot = find_row(rows, "TOTAL", col=3)
check("combined summary Hanseong", num(rows, hs_row, 2) == 40
      and num(rows, hs_row, 5) == 1925)
check("combined summary Carpenter", num(rows, cp_row, 2) == 40
      and num(rows, cp_row, 3) == 10 and num(rows, cp_row, 5) == 2200)
check("combined grand 80/20/100 $4,225",
      num(rows, grand, 2) == 80 and num(rows, grand, 3) == 20
      and num(rows, grand, 4) == 100 and num(rows, grand, 5) == 4225
      and num(rows, tot, 5) == 4225)

# --- Invoice page button next to Download PDF ---
r = client.get("/payroll/hanseong/invoice?from=2026-11-30&to=2026-12-13")
html = r.get_data(as_text=True)
check("Download Excel button on invoice page",
      "Download Excel" in html and "invoice/xlsx" in html
      and html.index("Download PDF") < html.index("Download Excel"))

# No period -> back to picker, nothing saved
before = len(payroll_bp.DB.get("invoices", []))
r = client.get("/payroll/hanseong/invoice/xlsx")
check("no period redirects, no save", r.status_code == 302
      and len(payroll_bp.DB.get("invoices", [])) == before)

print(f"\n{sum(PASS)}/{len(PASS)} passed")
sys.exit(0 if all(PASS) else 1)
