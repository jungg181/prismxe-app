#!/usr/bin/env python3
"""Hanseong Day/Night shift toggle: shift_override drives billing
and the invoice; default (no override) is the clock-in rule;
staffing pay never changes."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from payroll_calc import compute_payroll, invoice_lines

fails = []
def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name, extra)
    if not cond:
        fails.append(name)

def ent(day, hrs, clock, override=None, co="Hanseong"):
    e = {"company": co, "employee": "Worker A", "date": day,
         "payroll_hours": hrs, "clock_in": clock}
    if override:
        e["shift_override"] = override
    return e

rate = {"name": "Worker A", "company": "Hanseong", "staffing": 25,
        "billing": 35, "billing_night": 39, "shift": "7AM-7PM",
        "position": "Helper"}

def run(entries, r=rate, co="Hanseong"):
    res = compute_payroll(entries, [r], co, "2026-12-14", "2026-12-20")
    return res["rows"][0], invoice_lines(res["rows"])

# Default unchanged: 19:00 clock-in = Night billing 39
row, inv = run([ent("2026-12-14", 12, "19:00")])
check("default night billing", row["billing_gross"] == 12 * 39)
check("default night invoice", inv["total"] == 12 * 39)

# Toggle Night -> Day: same 19:00 day bills at day rate 35
row, inv = run([ent("2026-12-14", 12, "19:00", "day")])
check("override day billing", row["billing_gross"] == 12 * 35,
      str(row["billing_gross"]))
check("override day invoice", inv["total"] == 12 * 35)
check("override day split", row["reg_day_hours"] == 12
      and row["reg_night_hours"] == 0)
check("staffing unchanged day", row["gross_pay"] == 12 * 25)

# Toggle Day -> Night: 07:00 day bills at night rate 39
row, inv = run([ent("2026-12-14", 12, "07:00", "night")])
check("override night billing", row["billing_gross"] == 12 * 39)
check("override night invoice", inv["total"] == 12 * 39)
check("staffing unchanged night", row["gross_pay"] == 12 * 25)

# OT follows the toggled day: Mon-Thu 12h day, Fri 12h clocked
# 19:00 but toggled Day -> Fri OT bills day rate x1.5, not night.
entries = [ent(f"2026-12-{d}", 12, "07:00") for d in (14, 15, 16, 17)]
entries.append(ent("2026-12-18", 12, "19:00", "day"))
row, inv = run(entries)
# reg 40 day, ot 20 day: 40*35 + 20*35*1.5 = 1400 + 1050
check("OT follows toggled day", row["billing_gross"] == 2450.00,
      str(row["billing_gross"]))
check("OT invoice total", inv["total"] == 2450.00)

# billing_night unset + rotation: override night = base + $4
rate_u = dict(rate, billing_night=None)
row, _ = run([ent("2026-12-14", 12, "07:00", "night")], rate_u)
check("override night +4 rule", row["billing_gross"] == 12 * 39)

# Hanseong night ALWAYS Night Billing (user 2026-12-24): blank
# billing_night + NON-rotation shift still gets base + $4, whether
# the Night Shift button was pressed or night is the default.
rate_nr = dict(rate, billing_night=None, shift="Day")
row, inv = run([ent("2026-12-14", 12, "07:00", "night")], rate_nr)
check("non-rotation night toggle +4", row["billing_gross"] == 12 * 39,
      str(row["billing_gross"]))
check("non-rotation night invoice +4", inv["total"] == 12 * 39)
check("non-rotation night invoice line",
      any("Night" in l["type"] and l["unit"] == 39
          for l in inv["lines"]), str(inv["lines"]))
check("non-rotation night staffing unchanged",
      row["gross_pay"] == 12 * 25)
row, inv = run([ent("2026-12-14", 12, "19:00")], rate_nr)
check("non-rotation default night +4", row["billing_gross"] == 12 * 39)
row, inv = run([ent("2026-12-14", 12, "19:00", "day")], rate_nr)
check("non-rotation day stays base", row["billing_gross"] == 12 * 35)
# Other companies unchanged: COA blank billing_night, no rotation,
# night clock-in keeps day billing (no +$4).
rate_coa = dict(rate_nr, company="COA - Carpenter")
row, _ = run([ent("2026-12-14", 12, "19:00", co="COA - Carpenter")],
             rate_coa, co="COA - Carpenter")
check("COA night no premium", row["billing_gross"] == 12 * 35,
      str(row["billing_gross"]))

# Invalid override ignored -> clock-in rule
row, _ = run([ent("2026-12-14", 12, "19:00", "evening")])
check("invalid override ignored", row["billing_gross"] == 12 * 39)

# Template: toggle button present, Hanseong-only guard, endpoint wired
tpl = open(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        "templates/payroll/company.html")).read()
check("toggle button in template", "shift-toggle" in tpl
      and "Night Shift" in tpl and "Day Shift" in tpl)
check("toggle Hanseong-only", "r.company_slug == 'hanseong'" in tpl)
check("toggle endpoint wired", "toggle_entry_shift" in tpl)

# Endpoint: Hanseong saves override, other company 404
os.chdir(os.path.dirname(os.path.abspath(__file__)))
import payroll_bp
from flask import Flask
app = Flask(__name__)
app.secret_key = "test"
app.register_blueprint(payroll_bp.bp)
entry = {"id": "e1", "company": "Hanseong", "employee": "Worker A",
         "date": "2026-12-14", "payroll_hours": 12, "clock_in": "19:00"}
payroll_bp.DB["entries"] = [entry]
payroll_bp.DB["companies"] = [
    {"name": "Hanseong", "slug": "hanseong"},
    {"name": "COA - Carpenter", "slug": "coa-carpenter"}]
saved = []
payroll_bp.save_db = lambda: saved.append(True)
client = app.test_client()
r = client.post("/payroll/hanseong/entries/e1/shift",
                data={"shift": "day"})
check("endpoint saves day", r.status_code == 200
      and entry.get("shift_override") == "day" and saved)
r = client.post("/payroll/coa-carpenter/entries/e1/shift",
                data={"shift": "night"})
check("endpoint other company 404", r.status_code == 404
      and entry.get("shift_override") == "day")
r = client.post("/payroll/hanseong/entries/e1/shift",
                data={"shift": "evening"})
check("endpoint bad shift 400", r.status_code == 400)

print("FAILURES", fails if fails else "none")
sys.exit(1 if fails else 0)
