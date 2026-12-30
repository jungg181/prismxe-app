#!/usr/bin/env python3
"""Invoice/company top-form layout: Combine with wraps below instead
of clipping at mid widths, Due Date spans the full Period width."""
import os, sys

HERE = os.path.dirname(os.path.abspath(__file__))
fails = []
def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name, extra)
    if not cond:
        fails.append(name)

base = open(os.path.join(HERE, "templates", "payroll",
                         "base.html")).read()
inv = open(os.path.join(HERE, "templates", "payroll",
                        "invoice.html")).read()

# Combine with wraps to its own row before the 1210px of fixed
# columns can clip against the card (252px sidebar included).
check("wrap combine below at 1540",
      '@media (max-width:1540px){.top-form{grid-template-areas:'
      '"period actions" "combine combine"' in base)
check("wrapped combine checks auto-fill uniform",
      "repeat(auto-fill,minmax(180px,1fr))" in base)
check("checks no fixed 145px floor",
      "repeat(2,minmax(145px,1fr))" not in base
      and "repeat(2,minmax(0,1fr))" in base)
check("actions wrap by min width",
      "repeat(auto-fit,minmax(150px,1fr))" in base)
check("mid width period/combine then actions",
      '@media (max-width:980px){.top-form{grid-template-areas:'
      '"period combine" "actions actions"' in base)
check("narrow stacks all three",
      '@media (max-width:900px){.top-form{grid-template-areas:'
      '"period" "actions" "combine"' in base)

# Due Date spans both Period columns, same height as date inputs.
check("due spans period width",
      ".tf-period .tf-due{grid-column:1/-1}" in base)
check("due select height matches dates",
      ".tf-period select{min-height:44px}" in base)
check("invoice due div uses tf-due",
      '<div class="tf-due"><label for="due-weeks">Due Date</label>'
      in inv)

print(f"\n{('ALL PASS' if not fails else 'FAILURES: ' + str(fails))}")
sys.exit(1 if fails else 0)
