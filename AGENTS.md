# AGENTS.md — shared rules for every AI agent working on prismxe-app

This repo is a live production app (app.prismxe.com). Two AI agents work on it:

- **Builder (jungg181@gmail.com Muse)** — builds new features, pushes to GitHub.
- **Deployer (XE, info@prismxe.com Muse)** — deploys to the Hetzner server via SSH and verifies live.

**Read this file FIRST, before touching any code.** It exists because a stale
`app.py` once nearly wiped the payroll and COA modules from production
(2026-12-08, EyePatrol commit cbe4abb6 was based on an old `app.py`).

## 1. Always work from latest main

- Before editing ANY file, fetch the latest `main` and read the current file
  from the repo. Never edit from a cached, local, or remembered copy.
- State the base commit you worked from (`git rev-parse HEAD`) in every
  handoff. If your base is not the current main HEAD, rebase first.

## 2. app.py is the integration point — never replace it wholesale

- `app.py` registers EVERY blueprint. Never write a new `app.py` from scratch
  or from an old copy. To add a module: take the LIVE `app.py` and add ONLY
  the new import + blueprint registration lines.
- After any `app.py` change, diff it against main and confirm nothing else
  was dropped. The live app must register all 10 blueprints:
  bible, burner, checklist, cm, coa, eyepatrol, gauge, patrol, patrol_coa,
  payroll.
- Must never disappear: `/payroll/` + `/coa/` blueprints, legacy redirects
  (`/patrol` → `/Hanseong/patrol`, `/gauge` → `/Hanseong/gauge`,
  `/cm` → `/staffing`), the `/qr-codes` route, `/staffing/` URLs,
  the Payroll portal entry, and the Android download flag in `build_catalog()`.

## 3. Verify before handing off

- `python -m py_compile` every changed Python file.
- Import-check the app (`import app`) and list the registered blueprints.
- Never claim "deployed" or "live" — only XE deploys and verifies on the server.

## 4. Deployment belongs to XE

- The builder cannot SSH to the server (blocked in its environment). Do NOT
  try the Hetzner web console or password resets — that route is unnecessary.
- Hand off by email: send an "[AI 팀 발주]" order to info@prismxe.com stating
  the base commit, the pushed commit, the files changed, and what was verified.
- XE deploys (git pull --ff-only, restart, live HTTP checks) and reports back.

## 5. Data safety

- All app data must persist and never be deleted. Back up live data before
  any destructive change. Never invent, delete, or rewrite production rows
  on your own — fix the blocker and hand creation back to the user.

## 6. Working language

- Code, UI, and docs in English. The user writes short Korean directives.
