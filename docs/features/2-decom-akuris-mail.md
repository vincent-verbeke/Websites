# #2: Migrate Website Contact Forms to `api.kubotics.ch` & Retire Akuris Stack

- **Status:** Done (Live-validated by Vincent 2026-11-30)
- **Branch:** `feat/2-decom-akuris-mail` (merged to `main`)
- **Owner/Machine:** KuroLIV Laptop (Linux) + Dev PC `.161` (AWS CLI)
- **Updated:** 2026-11-30
- **Runbook:** `Kubotics-Backend/docs/WEBSITE_CONTACT_FORMS_AND_HOSTING.md`

## Design & Technical Spec (Full Reasoning)

### 1. Problem & Context
Legacy `api.akuris.ch/mail/send-email` (ECS service `mail-service-task-service-5byvk2if` on `akuris-cluster` behind `lb-akuris-cluster`) is currently returning `504 Gateway Timeout` in production because CloudFront (`E2450EW9EZH71D`) cannot reach `lb-akuris-cluster` due to a legacy security group IP restriction (`sg-0065431e1f01e340d`). All 7 other microservices on `akuris-cluster` are already scaled to `0`.

Across our portfolio websites, contact forms still target `https://api.akuris.ch/mail/send-email`:
- **Kubotics (`kubotics.ch` / `qbotics.ch`):** Landing-page forms call `POST /api/v1/leads`, **however** the home page Contact Section (`Kubotics/src/app/components/contact-section/contact-section.ts`) still uses `EmailService` (`https://api.akuris.ch/mail/send-email`) and neither creates a CRM lead nor succeeds right now.
- **KuroLIV (`kuroliv.ch`):** Contact form calls `api.akuris.ch/mail/send-email`; legacy `/aitrading` route calls `api.akuris.ch/aitrading/api`.
- **2TheCloud (`2thecloud.ch`):** Contact form calls `api.akuris.ch/mail/send-email`.
- **SailingFlorentine (`sailingflorentine.com`):** Contact form calls `api.akuris.ch/mail/send-email`.
- **Angerik (`angerik.ch`):** New `angerik-angular` app in this repo calls `api.akuris.ch/mail/send-email` and has not yet been deployed to `s3://angerik` (which still serves a 2022 jQuery site).
- **Akuris (`app.akuris.ch` / `api.akuris.ch`):** Ready for full retirement per Vincent's GO (2026-11-29).

### 2. Scope & Interfaces

#### A. Backend (`Kubotics-Backend` on `api.kubotics.ch`)
1. **Endpoints:**
   - `POST /api/v1/public/contact-email` (primary endpoint)
   - `POST /mail/send-email` (backwards-compatible alias)
2. **Defense-in-Depth Security Guardrails:**
   - **Token Authentication (`CONTACT_FORM_TOKEN`):** Require fixed token via `X-Form-Token: <token>` or `Authorization: Bearer <token>` (`secrets.compare_digest`). Reject missing/invalid tokens with `401 Unauthorized`.
   - **Strict Recipient Allowlist (`CONTACT_FORM_ALLOWED_RECIPIENTS`):** Even with a public SPA token embedded in frontend bundles, enforce a strict server-side recipient allowlist (`vincent.verbeke@kuroliv.ch`, `liz.mallet@kuroliv.ch`, `info@kuroliv.ch`, `vincent@kubotics.ch`, `sales@kubotics.ch`, `info@kubotics.ch`, `info@angerik.ch`, `info@angerik.be`, `info@2thecloud.ch`, `info@sailingflorentine.com`) so the endpoint can **never** act as an open email relay to arbitrary third-party addresses (`403 Forbidden` on non-allowlisted recipients).
   - **Rate Limiting & Payload Validation:** Per-IP sliding-window limit (`CONTACT_FORM_RATE_LIMIT_MAX=10` per `CONTACT_FORM_RATE_LIMIT_WINDOW_S=600`), bounded subject (`<= 250` chars) & body (`<= 8000` chars), HTML-escaped plain-text rendering, and optional `honeypot` field check.
   - **Graph Dispatch & Reply-To:** Dispatch via `m365_service` (`POST /v1.0/users/{organizer}/sendMail`) supporting multiple `toRecipients` and setting `replyTo` when `reply_to` (visitor email) is provided or parsed, while `from` stays the organizer mailbox (`vincent.verbeke@kuroliv.ch`) so `mail_agent.sender_hard_filter()` (`own_mail`) prevents any Kubot auto-reply loop.
3. **Lead Notification on `POST /api/v1/leads`:**
   - Fire a best-effort M365 notification email to `vincent.verbeke@kuroliv.ch` (with `replyTo` = lead's email) when a website lead is recorded, without failing lead persistence if Graph is transiently unreachable.
4. **CORS Origins:**
   - Expand `CORS_ORIGINS` to include `https://kuroliv.ch`, `https://www.kuroliv.ch`, `https://2thecloud.ch`, `https://www.2thecloud.ch`, `https://2thecloud.info`, `https://www.2thecloud.info`, `https://sailingflorentine.com`, `https://www.sailingflorentine.com`, `https://sailingflorentine.ch`, `https://www.sailingflorentine.ch`, `https://angerik.ch`, `https://www.angerik.ch`, `https://angerik.be`, `https://www.angerik.be` (plus `X-Form-Token` in `allow_headers=["*"]`).

#### B. Frontends & CI/CD (`Websites/`)
1. **Kubotics (`Kubotics/`):**
   - Switch `ContactSectionComponent` (`src/app/components/contact-section/contact-section.ts`) from broken `EmailService` to `KuboticsApiService.submitLead(...)` so home-page submissions generate a normalized CRM lead, attribution, lead follow-up eligibility, and notification email (with single unified analytics conversion tracking).
   - Update `Kubotics/src/app/core/services/email.service.ts` to `api.kubotics.ch` + `X-Form-Token` so zero `api.akuris.ch` references remain.
2. **KuroLIV (`kuroliv-angular/`):**
   - Update `EmailService` to `https://api.kubotics.ch/api/v1/public/contact-email` with `X-Form-Token` header and `reply_to`.
   - Retire `/aitrading` route (`app.routes.ts`, `app.ts`, remove legacy `ai-trading` component & `ai-trading.service.ts` referencing `api.akuris.ch/aitrading/api`).
3. **2TheCloud (`2thecloud-angular/`), SailingFlorentine (`sailingflorentine-angular/`), Angerik (`angerik-angular/`):**
   - Update each `EmailService` to `https://api.kubotics.ch/api/v1/public/contact-email` with `X-Form-Token` header and `reply_to`.
4. **Automated Multi-Site CI/CD & CloudFront SPA Routing:**
   - Add `.github/workflows/deploy-websites.yml` (at repo root!) to build, sync to S3 (`kurolivsite`, `2thecloud`, `sailingflorentine.com`, `angerik`), and invalidate CloudFront whenever any of those apps change.
   - Archive legacy `s3://angerik/` 2022 static site locally/backup prefix before syncing `angerik-angular`, and configure CloudFront SPA `403`/`404` -> `/index.html` (200) custom error responses on `angerik`, `2thecloud`, and `sailingflorentine.com` so direct deep links (`/contact`, `/about`) work without S3 403s.

#### C. Decommissioning `app.akuris.ch` & `api.akuris.ch`
1. Verify all 5 live websites (`kubotics.ch`, `kuroliv.ch`, `2thecloud.ch`, `sailingflorentine.com`, `angerik.ch`) build cleanly and pass live HTTP checks against `api.kubotics.ch`.
2. Retire `api.akuris.ch` & `app.akuris.ch`:
   - Scale `mail-service-task-service-5byvk2if` to `0` and delete legacy services on `akuris-cluster` + delete `akuris-cluster` and `lb-akuris-cluster` ALB + target groups.
   - Disable CloudFront distributions `E2450EW9EZH71D` (`api.akuris.ch`) and `E1U8DHS9AZ10TA` (`app.akuris.ch`).
3. Update `Kubotics-Backend/docs/CLOUD_EDGE_TOPOLOGY.md` and send Vincent a completion/test summary via WhatsApp (`POST /api/whatsapp/send` / Needle).

## Execution Checklist (Caveman Mode Allowed)
- [x] Create GitHub issue `#2`, branch `feat/2-decom-akuris-mail`, and feature spec
- [x] Implement `POST /api/v1/public/contact-email` (+ `/mail/send-email` alias), token + recipient allowlist + rate limit, lead notification, CORS, and pytest suite in `Kubotics-Backend`
- [x] Update `Kubotics`, `kuroliv-angular` (incl. `/aitrading` retirement), `2thecloud-angular`, `sailingflorentine-angular`, and `angerik-angular` + add root CI workflow `.github/workflows/deploy-websites.yml`
- [x] Verify local `uv run --frozen pytest -q` and `npm run build` across all 5 Angular apps
- [x] Merge PR to `main`, verify ECS backend deploy & S3/CloudFront deployments (incl. CloudFront SPA error routing)
- [x] Decommission `akuris-cluster` ECS services, `lb-akuris-cluster` ALB, and disable `api.akuris.ch` & `app.akuris.ch` CloudFront distributions
- [x] Update `CLOUD_EDGE_TOPOLOGY.md`, log outcome to `ov-ha`, and notify Vincent via WhatsApp/Needle
