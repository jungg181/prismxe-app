"""Topbar must not cover/ghost content: opaque sticky bar + scroll offsets."""
import pathlib, re
base = pathlib.Path("templates/payroll/base.html").read_text()
comp = pathlib.Path("templates/payroll/company.html").read_text()
fails = []
def check(name, cond):
    print(("PASS" if cond else "FAIL"), name)
    if not cond: fails.append(name)

m = re.search(r"(?<!\]\s)\.topbar\{([^}]*position:sticky[^}]*)\}", base)
check("topbar rule exists", bool(m))
rule = m.group(1) if m else ""
check("topbar sticky", "position:sticky" in rule and "top:0" in rule)
check("topbar opaque dark bg", "background:#141d2b" in rule)
check("no translucent topbar bg", "rgba(20,29,43,0.85)" not in base
      and "rgba(255,255,255,0.85)" not in base)
check("light topbar opaque", '[data-theme="light"] .topbar{background:#ffffff;}' in base)
check("scroll-padding-top >= topbar height", "html{scroll-padding-top:72px}" in base)
check("days/adv/comm scroll-margin", 'tr[id^="days-"]' in base and "scroll-margin-top:72px" in base)
check("days open scrolls into view", "el.scrollIntoView({block:'nearest'})" in comp)
print("FAILURES", fails if fails else "none")
raise SystemExit(1 if fails else 0)
