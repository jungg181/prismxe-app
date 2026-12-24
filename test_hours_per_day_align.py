#!/usr/bin/env python3
"""Hours per Day alignment (2026-12-23): regular and overtime share
the same right edge, day columns are uniform, light cell dividers."""
import os
import re
import sys

fails = []


def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name, extra)
    if not cond:
        fails.append(name)


def read(*parts):
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           *parts)) as f:
        return f.read()


base = read("templates", "payroll", "base.html")
company = read("templates", "payroll", "company.html")

check("day-reg right aligned", ".day-reg{text-align:right}" in base)
check("day-ot right aligned",
      ".day-ot{text-align:right" in base)
check("no left-aligned day-reg", ".day-reg{text-align:left}" not in base)
check("day-split aligns to flex end",
      ".day-split{display:flex;flex-direction:column;"
      "align-items:flex-end" in base)
check("total-sum right aligned", "padding-left:12px;text-align:right}"
      in base)
check("hours-table fixed layout",
      ".hours-table{table-layout:fixed" in base)
check("light vertical dividers",
      ".hours-table th,.hours-table td{border-right:1px solid "
      "var(--border-color);border-bottom:1px solid "
      "var(--border-color)" in base)
check("last column no divider",
      ".hours-table th:last-child,.hours-table td:last-child"
      "{border-right:0}" in base)
check("border var defined both themes",
      base.count("--border-color:") >= 2)
check("company uses hours-table",
      '<table class="hours-table">' in company)

m = re.search(r'<table class="hours-table">\s*<colgroup>(.*?)</colgroup>',
              company, re.S)
check("hours colgroup present", bool(m))
if m:
    widths = re.findall(r'width:(\d+)px', m.group(1))
    # employee, [company], day (looped), total, gross
    check("day col looped uniform 76px",
          "{% for d in result.days %}<col style=\"width:76px\">"
          in m.group(1), widths)
    check("total/gross widths", widths[-2:] == ["124", "116"], widths)

# Uniform row heights (2026-12-23): every day cell renders both lines,
# overtime blank (&nbsp;) when none, so OT and non-OT rows match.
check("day cell always two lines",
      "<span class=\"day-reg\">{{ fmt_hours(reg) if tot else '·' }}</span>"
      "<span class=\"day-ot\">{{ fmt_hours(ot) if ot else "
      "'&nbsp;'|safe }}</span>" in company)
check("no single-line day cell branch",
      "{% else %}{{ fmt_hours(tot) }}{% endif %}{% else %}·{% endif %}"
      not in company)
check("uniform row height reserved",
      ".hours-table tbody tr{height:3.95em}" in base)
check("cells top aligned same baseline",
      "vertical-align:top" in base)

print("FAILURES:", fails if fails else "none")
sys.exit(1 if fails else 0)
