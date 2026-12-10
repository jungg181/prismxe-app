#!/usr/bin/env python3
"""One-time cleanup (open work 8a, 2026-12-10): bare-hour clock times in
data_payroll.json ("7", "19", "18", "3") become H:MM ("7:00", "19:00").

Format only — hours are not touched (the hours math already reads bare
hours). Every other value ("7:02", "6:30 AM", blank) is left as is.

Run on the server by XE, with the app STOPPED (so nothing writes the file
mid-run):

    python3 normalize_payroll_clock_times.py            # dry run: list changes
    python3 normalize_payroll_clock_times.py --apply    # backup, then write

--apply first copies data_payroll.json to
data_payroll.json.bak-8a-<timestamp> next to it, then writes the file.
Optional: --file PATH to point at a different data file.
"""
import argparse
import json
import os
import re
import shutil
import sys
from collections import Counter
from datetime import datetime

BARE_HOUR = re.compile(r"^(\d{1,2})\s*([AaPp][Mm])?$")


def norm_clock(value):
    """Same rule as payroll_bp._norm_clock."""
    s = (value or "").strip()
    m = BARE_HOUR.match(s)
    if not m or int(m.group(1)) > 23:
        return value
    ap = (m.group(2) or "").upper()
    return "%d:00%s" % (int(m.group(1)), (" " + ap) if ap else "")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--apply", action="store_true",
                    help="back up, then write the changes (default: dry run)")
    ap.add_argument("--file", default=os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "data_payroll.json"))
    args = ap.parse_args()

    if not os.path.exists(args.file):
        sys.exit(f"Not found: {args.file}")
    with open(args.file) as f:
        db = json.load(f)
    entries = db.get("entries") or []

    changes = []
    for e in entries:
        for field in ("clock_in", "clock_out"):
            old = e.get(field)
            if not isinstance(old, str):
                continue
            new = norm_clock(old)
            if new != old:
                changes.append((e, field, old, new))

    summary = Counter((e.get("company") or "?", field, old)
                      for e, field, old, _ in changes)
    print(f"{args.file}: {len(entries)} entries, "
          f"{len(changes)} bare-hour clock values")
    for (company, field, old), n in sorted(summary.items()):
        print(f"  {company:<24} {field:<9} {old!r:>6} -> {norm_clock(old)!r}  x{n}")

    if not changes:
        print("Nothing to do.")
        return
    if not args.apply:
        print("\nDry run — nothing written. Re-run with --apply (app stopped).")
        return

    backup = args.file + ".bak-8a-" + datetime.now().strftime("%Y%m%d-%H%M%S")
    shutil.copy2(args.file, backup)
    print(f"\nBackup: {backup}")
    for e, field, _old, new in changes:
        e[field] = new
    tmp = args.file + ".tmp-8a"
    with open(tmp, "w") as f:
        json.dump(db, f, indent=2, ensure_ascii=False)
    # Verify the temp file before replacing the real one.
    with open(tmp) as f:
        check = json.load(f)
    assert len(check.get("entries") or []) == len(entries), "entry count changed"
    os.replace(tmp, args.file)
    print(f"Wrote {len(changes)} changes to {args.file}. Start the app again.")


if __name__ == "__main__":
    main()
