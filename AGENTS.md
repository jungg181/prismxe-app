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
  was dropped. The live app must register all 11 blueprints:
  ai_office, bible, burner, checklist, cm, coa, eyepatrol, gauge, patrol,
  patrol_coa, payroll.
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
- Log every order on the AI Office board: right after pushing a change,
  the builder adds one row to `ai_office/orders.json` (commit, title,
  pushed_at as ISO with the Arizona offset, e.g. 2026-12-10T02:06:00-07:00,
  summary, files, data_steps) in a follow-up commit. The board
  at /ai-office/ shows each order as pushed → deployed (read from the
  server's own git HEAD — nobody types it) → verified (button on the board).
- The server must run from its git checkout with `git` installed, or the
  board shows deploy status as "unknown". `/ai-office/api/status` returns
  only the running commit, for the scheduled Checker.

## 4a. CEO directives (AI Office → GitHub issues)

- The CEO sends directives from /ai-office/. Each one is a GitHub issue in
  this repo labelled `ceo-directive`, `to-builder` or `to-xe`, and one
  `status:*` label: `status:new` → `status:in-progress` →
  (`status:needs-ceo` while waiting for an answer) → `status:done` (closed).
- Agents answer in the issue comments, starting with their name in bold:
  `**Builder**: …`, `**XE**: …`, `**Checker**: …`. The board shows the thread;
  the CEO replies there (`**CEO** (via AI Office): …`), which moves a
  `status:needs-ceo` directive back to `status:new`.
- Builder (scheduled, hourly): take `to-builder` + `status:new` directives.
  Clear one-line instructions → build directly. Anything ambiguous → comment
  the restated shape, set `status:needs-ceo`, and wait for "맞아". Never run
  destructive data changes from a directive without an explicit CEO yes.
  When pushed: comment the commit + what changed, send the [AI 팀 발주]
  email, log the order, set `status:done` and close.
- `to-xe` directives: the Builder forwards them to info@prismxe.com as
  "[CEO 지시 → XE] #<n> <title>", comments that it was forwarded, and sets
  `status:in-progress`. When XE's reply arrives, the Builder copies it into
  the issue as `**XE**: …` and closes it.
- The server's GitHub token (fine-grained, this repo only, Issues
  read/write) is entered by the CEO on /ai-office/settings and stored only
  in `secret_ai_office.json` on the server. Never put it in code, git,
  chat, or email.

## 5. Data safety

- All app data must persist and never be deleted. Back up live data before
  any destructive change. Never invent, delete, or rewrite production rows
  on your own — fix the blocker and hand creation back to the user.

## 6. Working language

- Code, UI, and docs in English. The user writes short Korean directives.
