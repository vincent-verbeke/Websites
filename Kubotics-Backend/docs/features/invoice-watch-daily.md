# Invoice Watch (F2) + Payment Summary (F4)

**Status: Ready for Review (deployed + live-verified 2026-11-29; flag flip pending Vincent's GO) | Branch: feat/invoice-watch (merged PR #1) | Machine: Ubuntu ARM64 laptop | Updated: 2026-11-29**

## Overview

Two related daily automations for KuroLIV bookkeeping, both default-OFF:

- **F2 — daily invoice watch** (`src/app/services/invoice_watch.py`): once per
  day at `INVOICE_WATCH_RUN_AT` (Europe/Zurich), scan the M365 inbox for
  messages with attachments that LOOK like invoices (verbatim filter rules
  from the proven local tool `invoice_automation/tools/file_retrieved_invoices.py`),
  dedupe against the OneDrive store, and file each new PDF/RTF into
  `Documents/KuroLIV GmbH/Boekhouding/Invoices Incoming/<Year> Q<q>/<MM>/`
  via Microsoft Graph (drive upload). Filing date = the email's
  `receivedDateTime` date; PDF invoice-date parsing stays in the OTHER repo
  (`~/Coding/invoice_automation`).
- **F4 — payment-needed daily email** (`src/app/services/invoice_payment_summary.py`):
  refresh a Bexio token headlessly, page through
  `GET /4.0/purchase/bills`, classify bills by `pending_amount > 0`
  (most are credit-card paid upfront — the email is only sent when something
  actually needs payment), and send an HTML summary from the organizer
  mailbox. **No open bills → no email (hard requirement).**

Wiring:

- `src/app/api/v1/invoices.py` — `GET /api/v1/invoices/status`,
  `POST /api/v1/invoices/run?since=YYYY-MM-DD&dry_run=true|false`
  (Bearer `API_SECRET_KEY`, open only while the secret is unset — the
  `require_mail_token` convention). `/status` never exposes secrets.
- `src/app/main.py` — lifespan hook `maybe_start_invoice_loop()`
  (returns `None` unless `INVOICE_WATCH_ENABLED` → no task registers) +
  router include.
- `src/app/core/config.py` — settings block (comment header references this doc).

## Environment variables

| Name | Default | Meaning |
|---|---|---|
| `INVOICE_WATCH_ENABLED` | `False` | Master switch: daily F2 loop |
| `INVOICE_WATCH_RUN_AT` | `07:15` | Local run time (HH:MM) |
| `INVOICE_WATCH_TZ` | `Europe/Zurich` | Timezone for RUN_AT |
| `INVOICE_WATCH_UPN` | `""` | Mailbox; empty → `M365_ORGANIZER_EMAIL` |
| `INVOICE_WATCH_LOOKBACK_H` | `48` | Message query window (hours back) |
| `INVOICE_WATCH_ONEDRIVE_FOLDER` | `Documents/KuroLIV GmbH/Boekhouding/Invoices Incoming` | Store base folder under drive root |
| `INVOICE_WATCH_DRY_RUN` | `True` | Report-only; never downloads/uploads |
| `INVOICE_PAYMENT_SUMMARY_ENABLED` | `False` | Master switch: F4 email |
| `INVOICE_PAYMENT_SUMMARY_TO` | `""` | Recipient; empty → organizer mailbox |
| `BEXIO_CLIENT_ID` | `""` | Bexio OAuth client id (secret — env only) |
| `BEXIO_CLIENT_SECRET` | `""` | Bexio client secret (secret — env only) |
| `BEXIO_REFRESH_TOKEN` | `""` | Headless refresh token (secret — env only) |
| `BEXIO_TOKEN_URL` | `https://auth.bexio.com/realms/bexio/protocol/openid-connect/token` | Token endpoint |
| `BEXIO_API_BASE` | `https://api.bexio.com` | Bexio API base |

Secrets are read via settings/env only — never committed, never logged,
never returned by any endpoint (`GET /status` returns flags/upn/last_run only).

## Entra application permission requirements

| Permission | Status | Needed for |
|---|---|---|
| `Mail.ReadWrite` (application) | ✅ verified granted | inbox scan, send confirmation/summary mail |
| `Files.ReadWrite.All` (application, **admin consent**) | ❌ REQUIRED, not yet granted | OneDrive store search (dedupe) + PDF upload |

Without `Files.ReadWrite.All`, `run_once()` raises `PermissionError` with a
message naming the exact permission; `POST /run` maps it to HTTP 403.

## Test / rollout order (coordinator: do in this order)

1. Deploy this branch. Keep both flags OFF initially.
2. `POST /api/v1/invoices/run?dry_run=true` (Bearer `API_SECRET_KEY`) →
   inspect `would_file` / `skipped_*` / `errors` in the response. This also
   proves the Graph token + inbox query; the drive search may already 403
   here until step 4 (run dry-run BEFORE granting Files consent is still
   useful for the mail half — if the store index 403s, do step 4 first).
3. Grant **`Files.ReadWrite.All` (application) admin consent** in Entra for
   the Kubotics app.
4. Re-run `POST /run?dry_run=true` → expect a clean report with no errors.
5. Flip `INVOICE_WATCH_DRY_RUN=false` (env/GitHub secrets) and
   `POST /run?dry_run=false` → first REAL filing; verify files land in
   `<store>/2026 Q4/11/`.
6. Set `INVOICE_WATCH_ENABLED=true` (+ `INVOICE_WATCH_DRY_RUN=false`) via
   GitHub secrets/env after deploy → the daily 07:15 loop takes over
   (idempotent: basename dedupe makes re-runs safe).
7. F4: set `BEXIO_CLIENT_ID`/`BEXIO_CLIENT_SECRET`/`BEXIO_REFRESH_TOKEN` +
   `INVOICE_PAYMENT_SUMMARY_ENABLED=true`; confirm the first email only
   arrives when bills actually have `pending_amount > 0`.

## Rollback

All gates default OFF (`INVOICE_WATCH_ENABLED=False`,
`INVOICE_PAYMENT_SUMMARY_ENABLED=False`, `INVOICE_WATCH_DRY_RUN=True`) —
with defaults, no background task registers, no Graph drive call happens
from the loop, and no Bexio call or email is ever made. Emergency stop:
flip the two `*_ENABLED` flags back to `false` (or unset) and redeploy;
`POST /run` remains available for read-only inspection (`dry_run=true`).

## Checklist

- [x] Branch `feat/invoice-watch` created from `origin/main` (no push)
- [x] Settings block in `src/app/core/config.py` (comment header → this doc)
- [x] `src/app/services/invoice_watch.py` — resolve_upn, is_invoice_candidate
      (verbatim rules), target_folder_for, Graph helpers (messages/attachments/
      download+contentBytes fallback/drive search/upload, 403 →
      `Files.ReadWrite.All` hint), run_once (dry-run + apply + dedupe + F4
      gate after filing), watch_loop (<=60s ticks, date gate, never crashes),
      maybe_start_invoice_loop (default-off)
- [x] `src/app/services/invoice_payment_summary.py` — headless Bexio refresh
      (400/401 → `BEXIO_REFRESH_TOKEN invalid/rotated`), paginated bills,
      pending>0 classification, HTML summary (overdue first), no-open-bills →
      NO email
- [x] `src/app/api/v1/invoices.py` — `/status` (no secrets) + `/run`
      (manual first-test trigger) with `require_invoice_token`
- [x] `src/app/main.py` — router include + lifespan hook + shutdown cancel
- [x] `tests/test_invoice_watch.py` — candidate matrix, quarter folders,
      dry-run (no PUT), apply+idempotency, payment send/hold, API auth/secrets
- [x] Full suite green: 477 passed (baseline 458 + 19 new), ruff clean on
      all changed files (re-verified after the walk fix: **489 passed**)
- [x] Live `POST /run?dry_run=true` against the real mailbox (after deploy)
- [x] `Files.ReadWrite.All` admin consent granted (user action in Entra)
- [ ] First real filing verified in the OneDrive store
- [ ] `INVOICE_WATCH_ENABLED=true` + `INVOICE_WATCH_DRY_RUN=false` flipped
      via GitHub secrets/env
- [ ] F4 credentials set + first conditional payment email observed

## Live verification (2026-11-29)

Verified via the manual `invoice-test.yml` workflow (`workflow_dispatch`, runs
with the `Kubotics Prod` environment secrets, never echoes them):

- `GET /invoices/status` -> **200** with correct config: `enabled=false`,
  `dry_run=true`, `payment_summary_enabled=false`, `upn=vincent.verbeke@kuroliv.ch`,
  `run_at=07:15`, `timezone=Europe/Zurich`, `lookback_h=48`, `last_run=null`.
- First `POST /run?dry_run=true` -> **403** with the permission hint. Root cause
  found by a raw Graph probe using the backend's own cert:
  token roles include `Files.ReadWrite.All`, `/drive/root` = 200,
  `/root:/<store>:/children` = 200, but **empty-q drive search
  (`search(q='')`) = 403 accessDenied tenant-side** — the permission message was
  misleading.
- Fix (`store_index`): the one-shot search was replaced by a read-only
  **children-walk** (store root -> quarter -> month -> InBexio/, follows
  `@odata.nextLink`, ~200 GETs, folder-id recursion; 403 anywhere still maps to
  the `Files.ReadWrite.All` hint). Backend tests updated to serve `/children`.
- Re-deployed, then re-dispatched: `POST /run?dry_run=true` -> **200**:
  `{"would_file":[],"filed":[],"skipped_existing":[],"skipped_filtered":[],
  "errors":[],"dry_run":true,"since":"...T-48h"}` — empty because no invoice
  mail arrived since 2026-11-27 (F1 had already filed everything), `errors=[]`
  proves mailbox scan + full store walk + payment-summary gate all succeeded.
- Evidence: backend suite **489 passed**, ruff clean on changed files;
  deploy run for `44e8634` succeeded; test runs on
  `vincent-verbeke/Websites` (workflow "Invoice Watch First Test (F2/F4)").
- Next (needs Vincent): flip `INVOICE_WATCH_ENABLED=true` (stays dry-run first),
  then observe first `would_file` when new invoice mail arrives, then
  `INVOICE_WATCH_DRY_RUN=false` for real filing.
