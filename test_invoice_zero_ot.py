#!/usr/bin/env python3
"""Invoice zero-OT line: employees with no overtime still show a plain
(OT) 0.00 line at the day OT rate (night-only and multi-segment too),
in preview/PDF/Excel, with Summary totals unchanged."""
import json, os, shutil, subprocess, sys, tempfile
from datetime import date
from io import BytesIO

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from payroll_calc import invoice_lines

fails = []
def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name, extra)
    if not cond:
        fails.append(name)

def row(name, billing, night=None, rd=0, rn=0, od=0, on=0, segments=None):
    r = {"employee": name, "company": "Hanseong", "billing": billing,
         "billing_night": night, "reg_hours": rd + rn,
         "ot_hours": od + on, "reg_day_hours": rd,
         "reg_night_hours": rn, "ot_day_hours": od,
         "ot_night_hours": on, "position": ""}
    if segments:
        r["rate_segments"] = segments
    return r

# Night + day regular, no OT (Luis Diaz shape): RH, RH-N, then OT 0.00
inv = invoice_lines([row("Luis Diaz", 50, 54, rd=12, rn=48)])
types = [(l["type"], l["qty"], l["unit"], l["total"])
         for l in inv["lines"]]
check("night no-OT lines", types == [
    ("Regular", 12, 50.0, 600.0),
    ("Regular (Night)", 48, 54.0, 2592.0),
    ("Overtime", 0.0, 75.0, 0.0)], str(types))
check("night no-OT total", inv["total"] == 3192.0)

# Night-only regular, no OT: RH-N + plain OT 0.00 at day OT rate
inv = invoice_lines([row("Night Owl", 35, 39, rn=40)])
types = [(l["type"], l["qty"], l["unit"]) for l in inv["lines"]]
check("night-only no-OT", types == [
    ("Regular (Night)", 40, 39.0), ("Overtime", 0.0, 52.5)],
    str(types))

# Day regular, no OT: unchanged RH + OT 0.00
inv = invoice_lines([row("Day Guy", 35, rd=40)])
types = [(l["type"], l["qty"], l["unit"]) for l in inv["lines"]]
check("day no-OT", types == [("Regular", 40, 35.0),
                             ("Overtime", 0.0, 52.5)], str(types))

# Real night OT: existing distinction, no extra plain OT line
inv = invoice_lines([row("Ji won Jung", 65, 69, rn=76, on=8)])
types = [(l["type"], l["qty"], l["unit"]) for l in inv["lines"]]
check("night OT kept, no plain OT", types == [
    ("Regular (Night)", 76, 69.0),
    ("Overtime (Night)", 8, 103.5)], str(types))

# Multi-segment: Helper segment has no OT -> its own OT 0.00 line;
# Foreman segment keeps its real OT. Inactive segment adds nothing.
segs = [
    {"billing": 35, "billing_night": 39, "position": "Helper",
     "reg_day_hours": 38, "reg_night_hours": 0, "ot_day_hours": 0,
     "ot_night_hours": 0, "reg_hours": 38, "ot_hours": 0},
    {"billing": 50, "billing_night": 54, "position": "Foreman",
     "reg_day_hours": 40, "reg_night_hours": 0, "ot_day_hours": 8,
     "ot_night_hours": 0, "reg_hours": 40, "ot_hours": 8},
    {"billing": 50, "billing_night": 54, "position": "Supervisor",
     "reg_day_hours": 0, "reg_night_hours": 0, "ot_day_hours": 0,
     "ot_night_hours": 0, "reg_hours": 0, "ot_hours": 0},
]
inv = invoice_lines([row("Rene Guzman", 50, 54, rd=78, od=8,
                         segments=segs)])
types = [(l["type"], l["qty"], l["unit"]) for l in inv["lines"]]
check("multi-segment zero OT per segment", types == [
    ("Regular · Helper", 38, 35.0),
    ("Overtime · Helper", 0.0, 52.5),
    ("Regular · Foreman", 40, 50.0),
    ("Overtime · Foreman", 8, 75.0)], str(types))
check("multi total unchanged",
      inv["total"] == 38 * 35 + 40 * 50 + 8 * 75)

# PDF + Excel + Summary through payroll_bp with the Luis shape
app_dir = tempfile.mkdtemp()
for f in ("payroll_bp.py", "payroll_calc.py", "payroll_import_app.py"):
    shutil.copy(os.path.join(HERE, f), app_dir)
shutil.copytree(os.path.join(HERE, "templates"),
                os.path.join(app_dir, "templates"))
co = {"name": "Hanseong", "slug": "hanseong", "prefix": "HS",
      "active": True, "vendor": "Hanseong USA",
      "category": "LG Alpha Hanseong Arizona",
      "ship_to": "Queen Creek AZ"}
json.dump({"companies": [co], "rates": [], "entries": [],
           "expenses": [], "settings": {}, "aliases": [],
           "invoices": []},
          open(os.path.join(app_dir, "data_payroll.json"), "w"))
sys.path.insert(0, app_dir)
import payroll_bp

inv = invoice_lines([row("Luis Diaz", 50, 54, rd=12, rn=48)])
summ = payroll_bp._invoice_summary(inv, "Hanseong")
check("summary unchanged by zero OT", summ["rows"] == [
    {"company": "Hanseong", "regular_hours": 60.0,
     "overtime_hours": 0.0, "total_hours": 60.0,
     "amount": 3192.0}], str(summ))

start, end = date(2026, 11, 30), date(2026, 12, 13)
bank = payroll_bp._company_bank(co)
pdf = payroll_bp._invoice_pdf_bytes(co, start, end, "HS12302026",
                                    inv, bank)
path = os.path.join(app_dir, "inv.pdf")
open(path, "wb").write(pdf)
txt = subprocess.run(["pdftotext", "-layout", path, "-"],
                     capture_output=True, text=True).stdout
check("pdf shows (OT) 0.00", "(OT)" in txt and "0.00" in txt
      and "$75.00" in txt, txt[txt.find("Luis"):txt.find("Luis") + 300])

from openpyxl import load_workbook
xlsx = payroll_bp._invoice_xlsx_bytes(co, start, end, "HS12302026",
                                      inv, bank)
wb = load_workbook(BytesIO(xlsx))
ws = wb.active
cells = [c.value for r in ws.iter_rows() for c in r]
check("excel shows OT line", any(
    isinstance(v, str) and "Luis Diaz" in v and "(OT)" in v
    for v in cells), str([v for v in cells if v])[:300])
check("excel OT qty 0 present", 0 in cells or 0.0 in cells)

# Preview qty formatted to 2 decimals (0.00, not 0.0)
for fn in ("invoice.html", "invoice_saved.html"):
    html = open(os.path.join(HERE, "templates", "payroll", fn)).read()
    check(f"{fn} qty 2dp", '"%.2f"|format(line.qty)' in html)

print(f"\n{('ALL PASS' if not fails else 'FAILURES: ' + str(fails))}")
sys.exit(1 if fails else 0)
