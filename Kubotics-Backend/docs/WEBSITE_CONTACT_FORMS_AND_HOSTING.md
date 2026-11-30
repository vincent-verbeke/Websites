# Portfolio Websites, Contact Forms & Akuris Decommission Runbook

Last verified: **2026-11-30** (live validated by Vincent after #2/#3/#4 rollout).

This document is the authoritative architecture and operations runbook for:
1. All 5 live Angular websites hosted in AWS S3 + CloudFront from this repository (`Websites/`).
2. How website contact forms and CRM lead submissions authenticate and dispatch email via `Kubotics-Backend` (`https://api.kubotics.ch`).
3. How to rotate tokens, add allowed recipient addresses, or deploy website changes via GitHub Actions.
4. What was retired from the legacy `akuris` stack (`api.akuris.ch` & `app.akuris.ch`).

---

## 1. Portfolio Websites & AWS Hosting Map

All 5 active websites live as standalone Angular applications in this repository (`vincent-verbeke/Websites`, AWS account `056742285656`, region `eu-central-1`, CLI profile `h2rl`):

| Brand / Website | Domains | Repo Directory | S3 Bucket | CloudFront Distribution | CI/CD Pipeline (Repo Root) | Form Target Endpoint |
|---|---|---|---|---|---|---|
| **Kubotics** | `www.kubotics.ch`, `kubotics.ch`<br>`www.qbotics.ch`, `qbotics.ch` | `Kubotics/` | `s3://kubotics` | `EXD5K58ZV79PZ` (`kubotics.ch`)<br>`E17L876ZAZHLBB` (`qbotics.ch`) | `.github/workflows/deploy-frontend.yml` | `POST /api/v1/leads` *(CRM lead + M365 notification)* |
| **KuroLIV** | `www.kuroliv.ch`, `kuroliv.ch` | `kuroliv-angular/` | `s3://kurolivsite` | `E3T46B31LGOXI0` | `.github/workflows/deploy-websites.yml` | `POST /api/v1/public/contact-email` → `vincent.verbeke@kuroliv.ch`, `liz.mallet@kuroliv.ch` |
| **2TheCloud** | `www.2thecloud.ch`, `2thecloud.ch`, `2thecloud.info` | `2thecloud-angular/` | `s3://2thecloud` | `E3ELT2B4TTPERO` | `.github/workflows/deploy-websites.yml` | `POST /api/v1/public/contact-email` → `vincent.verbeke@kuroliv.ch` |
| **Sailing Florentine** | `www.sailingflorentine.com`, `sailingflorentine.com` | `sailingflorentine-angular/` | `s3://sailingflorentine.com` | `E3SXKIE4OZ2FLK` | `.github/workflows/deploy-websites.yml` | `POST /api/v1/public/contact-email` → `vincent.verbeke@kuroliv.ch`, `liz.mallet@kuroliv.ch` |
| **Angerik** | `www.angerik.ch`, `angerik.ch` | `angerik-angular/` | `s3://angerik` | `E3HZAE2KZY9BVI` | `.github/workflows/deploy-websites.yml` | `POST /api/v1/public/contact-email` → `info@angerik.ch`, `info@angerik.be` |

### Hosting & Cache Rules
- **SPA Deep-Link Routing:** CloudFront distributions `E3T46B31LGOXI0`, `E3ELT2B4TTPERO`, `E3SXKIE4OZ2FLK`, and `E3HZAE2KZY9BVI` all have custom error responses mapping S3 `403` and `404` to `/index.html` (`HTTP 200`, `ErrorCachingMinTTL=10`) so direct deep links (e.g. `/contact`, `/about`) resolve cleanly in the browser. (`Kubotics/` uses prerendered routes in `s3://kubotics`.)
- **Two-Pass S3 Cache Discipline:** Both `deploy-frontend.yml` and `deploy-websites.yml` upload hashed JS/CSS/media assets with `Cache-Control: public, max-age=31536000, immutable` and `*.html` files with `Cache-Control: no-cache, must-revalidate`, followed by a `/*` CloudFront invalidation.
- **Legacy Static Folders (Not Deployed):** `Websites/2TheCloud/` and `Websites/SailingFlorentine/` are old static Bootstrap snapshots kept for reference only; the live sites are built exclusively from `*-angular/`. Before `angerik-angular` replaced the 2022 static jQuery site on `s3://angerik`, a snapshot was archived on dev PC `.161` under `~/Coding/Websites/.backups/s3-angerik-2022/`.

---

## 2. Contact Form & Lead Email Architecture (`api.kubotics.ch`)

```mermaid
flowchart LR
    subgraph Websites["Browser SPAs (S3 + CloudFront)"]
        KUB["Kubotics<br/>(Home + Landing Forms)"]
        PORT["KuroLIV · 2TheCloud<br/>SailingFlorentine · Angerik"]
    end

    subgraph Backend["Kubotics-Backend (ECS kubotics-cluster)"]
        LEADS["POST /api/v1/leads<br/>(endpoints.py)"]
        CEMAIL["POST /api/v1/public/contact-email<br/>+ POST /mail/send-email<br/>(contact_email.py)"]
        GUARDS["Security Guardrails:<br/>1. X-Form-Token / Bearer<br/>2. Recipient Allowlist<br/>3. IP Rate Limit & Honeypot"]
        M365["m365_service.send_email()<br/>(X.509 Cert MSAL)"]
    end

    RDS[("RDS kubotics<br/>schema: crm")]
    GRAPH["Microsoft Graph<br/>/users/{organizer}/sendMail"]

    KUB --> LEADS
    LEADS --> RDS
    LEADS --> M365
    PORT -->|"X-Form-Token"| CEMAIL
    CEMAIL --> GUARDS --> M365 --> GRAPH
```

### Lane A — Kubotics Lead Capture + Notification (`POST /api/v1/leads`)
- **Code:** `Kubotics/src/app/components/contact-section/contact-section.ts` & `Kubotics/src/app/core/services/kubotics-api.service.ts` → `Kubotics-Backend/src/app/api/v1/endpoints.py` (`submit_lead` + `_notify_new_lead_email`).
- **Behavior:**
  1. Enriches UTM parameters (`utm_*`, `gclid`, `referrer_url`) in the browser and persists normalized `Organization`, `Contact` (`consent_status='lead_form'`), `ContactMailPhone`, and `Opportunity` rows into RDS `kubotics` (`crm` schema).
  2. Enters the automated `lead_followup` sequence (when `LEAD_FOLLOWUP_ENABLED=true`).
  3. Sends a best-effort internal notification email via `m365_service.send_email()` to `LEAD_NOTIFY_EMAIL_TO` (default `vincent.verbeke@kuroliv.ch`) with `replyTo` set to the visitor's email address. Notification errors are logged and **never** fail the HTTP `201` lead capture response.
  4. Fires GA4 (`generate_lead`, `qualify_lead`), Google Ads, and Meta Pixel `Lead` conversion events in the browser.

### Lane B — Portfolio Website Contact Forms (`POST /api/v1/public/contact-email`)
- **Code:** `Kubotics-Backend/src/app/api/v1/contact_email.py` (mounted at `/api/v1/public/contact-email` and legacy alias `/mail/send-email`), tested in `Kubotics-Backend/tests/test_contact_email.py`.
- **Request Contract:**
  ```json
  {
    "to": ["vincent.verbeke@kuroliv.ch", "liz.mallet@kuroliv.ch"],
    "subject": "Contact Form: Inquiry (Jane Doe)",
    "body_text": "Name: Jane Doe\nEmail: jane@example.com\n\nMessage:\nHello...",
    "reply_to": "jane@example.com",
    "website": "kuroliv.ch",
    "honeypot": ""
  }
  ```
- **Defense-in-Depth Security Guardrails:**
  1. **Fixed Token Authentication (`401 Unauthorized`):** Requires `X-Form-Token: <CONTACT_FORM_TOKEN>` (or `Authorization: Bearer <CONTACT_FORM_TOKEN>`), verified via constant-time `secrets.compare_digest`.
  2. **Strict Server-Side Recipient Allowlist (`403 Forbidden` — No Open Relay):** Because frontend SPA tokens are visible in browser network inspection, every address in `to` is checked against `settings.CONTACT_FORM_ALLOWED_RECIPIENTS`. Any attempt to send to an external third-party email address is rejected with `403` before touching Microsoft Graph.
  3. **Rate Limiting & Input Sanitization (`429` / `422`):** Per-IP sliding window (`CONTACT_FORM_RATE_LIMIT_MAX=10` requests per `CONTACT_FORM_RATE_LIMIT_WINDOW_S=600` seconds), subject newline stripping (`<= 250` chars), HTML-escaped `<pre>` body rendering (`<= 8000` chars), and silent drop when `honeypot` is non-empty.
  4. **Kubot Mail-Agent Loop Safety & Outlook Reply-To:** Emails are sent via Microsoft Graph from `M365_ORGANIZER_EMAIL` (`vincent.verbeke@kuroliv.ch`) with `replyTo` set to the visitor's email (explicit `reply_to` or extracted from `Email: ...` in `body_text`). Because `from` is our own mailbox, `mail_agent.sender_hard_filter()` (`own_mail`) ignores these notifications and Kubot will never auto-reply to form notifications, while clicking **Reply** in Outlook replies directly to the visitor.

---

## 3. Configuration & Common Operations

### Backend Environment Variables (`Kubotics-Backend/src/app/core/config.py`)

| Variable | Default | Purpose |
|---|---|---|
| `CONTACT_FORM_TOKEN` | *(set in `config.py` & `.aws/task-definition.json`)* | Shared token required in `X-Form-Token` or `Bearer` header |
| `CONTACT_FORM_ALLOWED_RECIPIENTS` | `vincent.verbeke@kuroliv.ch,liz.mallet@kuroliv.ch,info@kuroliv.ch,vincent@kubotics.ch,sales@kubotics.ch,info@kubotics.ch,info@angerik.ch,info@angerik.be,info@2thecloud.ch,info@sailingflorentine.com,info@sailingflorentine.ch` | Comma-separated allowlist of valid destination addresses |
| `CONTACT_FORM_RATE_LIMIT_MAX` | `10` | Max submissions per IP within the window |
| `CONTACT_FORM_RATE_LIMIT_WINDOW_S` | `600` | Sliding rate-limit window in seconds (10 min) |
| `LEAD_NOTIFY_EMAIL_ENABLED` | `true` | Send internal M365 notification email on `POST /api/v1/leads` |
| `LEAD_NOTIFY_EMAIL_TO` | `vincent.verbeke@kuroliv.ch` | Recipient(s) for `/api/v1/leads` notifications |
| `CORS_ORIGINS` | All 5 website domains (`http`/`https`, apex + `www`) + `localhost:4200` | Allowed browser origins on `api.kubotics.ch` |

### How to Rotate `CONTACT_FORM_TOKEN`
Because `deploy.yml` uses the repo literal-wins pattern (`env_vars.get("CONTACT_FORM_TOKEN") or os.environ.get("CONTACT_FORM_TOKEN")`), update these files together in a single PR so backend and frontends roll out in lockstep:
1. Generate a new token: `python3 -c "import secrets; print(secrets.token_urlsafe(32))"`
2. Update `Kubotics-Backend/.aws/task-definition.json` and `Kubotics-Backend/src/app/core/config.py`.
3. Update `CONTACT_FORM_TOKEN` in the 5 frontend email services:
   - `kuroliv-angular/src/app/services/email.service.ts`
   - `2thecloud-angular/src/app/services/email.service.ts`
   - `sailingflorentine-angular/src/app/services/email.ts`
   - `angerik-angular/src/app/services/email.service.ts`
   - `Kubotics/src/app/core/services/email.service.ts`
4. Run `cd Kubotics-Backend && uv run --frozen pytest -q`, open a PR, and merge to `main` (triggers `deploy.yml`, `deploy-frontend.yml`, and `deploy-websites.yml`).

### How to Add a New Website or Recipient Address
1. Add the recipient email to `CONTACT_FORM_ALLOWED_RECIPIENTS` in `Kubotics-Backend/src/app/core/config.py` (or `.aws/task-definition.json`).
2. If adding a new domain, add its `https://...` and `https://www....` origins to `CORS_ORIGINS` in `Kubotics-Backend/src/app/core/config.py`.
3. Add an entry to the matrix in `/.github/workflows/deploy-websites.yml` (at repo root — nested workflows are ignored by GitHub) and ensure the CloudFront distribution has `403`/`404 -> /index.html` (`200`) custom error responses configured.

### Quick Verification Commands
```bash
# 1. Verify missing token is rejected (expect 401)
curl -s -o /dev/null -w "%{http_code}\n" -X POST https://api.kubotics.ch/api/v1/public/contact-email \
  -H "Content-Type: application/json" \
  -d '{"to":["vincent.verbeke@kuroliv.ch"],"subject":"Test","body_text":"Test"}'

# 2. Verify external non-allowlisted recipient is blocked (expect 403)
curl -s -o /dev/null -w "%{http_code}\n" -X POST https://api.kubotics.ch/api/v1/public/contact-email \
  -H "Content-Type: application/json" \
  -H "X-Form-Token: <CONTACT_FORM_TOKEN>" \
  -d '{"to":["someone@external.org"],"subject":"Relay test","body_text":"Blocked"}'
```

---

## 4. Legacy Akuris Decommission Record (2026-11-29)

Prior to 2026-11-29, website contact forms posted to `https://api.akuris.ch/mail/send-email` (`mail-service-task-service-5byvk2if` on ECS `akuris-cluster` behind ALB `lb-akuris-cluster`), which began failing with `504 Gateway Timeout` due to legacy ALB security group rules (`sg-0065431e1f01e340d`).

On **2026-11-29** (Issue `#2`, PRs `#3` & `#4`, Vincent GO):
- **Retired Frontend Routes:** Removed `/aitrading` (`AiTradingComponent` + `AiTradingService` pointing to `api.akuris.ch/aitrading/api`) from `kuroliv-angular`.
- **Disabled CloudFront Distributions:**
  - `E2450EW9EZH71D` (`api.akuris.ch`) — `Enabled: false`
  - `E1U8DHS9AZ10TA` (`app.akuris.ch`, `app.akuris.eu`, `app.akuris.info`) — `Enabled: false`
- **Deleted Compute & Load Balancing (`eu-central-1`):**
  - Deleted all 8 remaining ECS services on `akuris-cluster` (`mail`, `auth`, `api`, `whatsapp`, `ai`, `messenger`, `docs`, `translation`; `ai-trading-service` was already deleted 2026-11-28).
  - Deleted ECS cluster `akuris-cluster`.
  - Deleted ALB `lb-akuris-cluster` and all 9 detached Akuris target groups.
- **Retained Resources (Do NOT Delete):**
  - **RDS Cluster `app-akuris.cluster-cdksucuwyw2t.eu-central-1.rds.amazonaws.com`:** Actively hosts both the `kubotics` database (`crm` schema used by `Kubotics-Backend`) and the `akuris` database (`ai_trading` historical schema). Only its hostname carries the historical `app-akuris` prefix.
  - S3 buckets `s3://akuris-frontend` and `s3://akuris-docs` were left intact in S3 as cold storage (incurring pennies/month) and can be emptied/deleted later if no longer needed for archival.
