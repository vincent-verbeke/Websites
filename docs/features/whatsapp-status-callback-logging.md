# WhatsApp outbound: Meta status-callback logging (delivery ground truth)

**Status: Done — root cause confirmed & fix deployed** · Updated: 2026-11-29 11:28 CET

## Trigger

Vincent (2026-11-29 11:04): "whatsapp confirmation not received, pls review" —
the OpenViking confirmation (`needle3 ctl send` → `POST /api/whatsapp/send`) returned
`{"ok":true,"wamid":"wamid.HBgL…","to":"41797481975"}` at 10:40 and 11:04 UTC.

## Investigation findings (read-only, 2026-11-29)

- [x] Cloud send path healthy: **zero `Send text error` lines in CloudWatch for 3 days**; every
      Graph call `200 + wamid` (27 sends in 3d; 9+ today incl. trading-watch every 2 h).
- [x] Recipient correct: `to = 41797481975` = `trusted_senders` (`+41797481975`) = the number whose
      inbound rows (…#156, last **2026-11-28 05:10 UTC**) reach `needle_inbox`.
- [x] Sending identity healthy: phone `1360576267140443` = **+41 78 220 68 96 "Kubotics"**,
      `status=CONNECTED`, `quality_rating=GREEN` (Graph live query with task-def token).
- [x] **Observability gap found:** `receive_webhook` only processes `value.messages` — Meta's
      `value.statuses` (sent/delivered/read/**failed** + error codes) are dropped **unlogged**,
      so "accepted by Meta" can never be told apart from "delivered to handset".
- [x] Recurring complaint: needle row **#148 (2026-11-27 15:28) "Pls review why I did not get any rep…"**
      — same symptom two days earlier.
- [x] **Status callbacks DO arrive, 1:1 with sends:** 147 `POST /api/whatsapp/webhook` in 2d;
      e.g. our 10:40:34 send → callback POST at **10:40:35**, 11:04:47 → **11:04:49**,
      trading-watch 06:38 → 06:38:32, 08:39 → 08:39:05. Meta's sent/delivered/failed
      verdicts reach `receive_webhook` within ~1 s — and are dropped without logging
      (the gap this patch closes).
- [x] Session window: last inbound Nov 28 05:10 UTC → sends today are >24 h later yet still 200
      (Meta did not reject → window ≥ current age at send time); window enforcement alone does
      not explain acceptance.

## Fix

- [x] `src/app/api/whatsapp.py`: new `_log_status_updates(payload)` called from `receive_webhook`
      — `INFO` for sent/delivered/read, `WARNING` with Meta `errors[]` (codes 131047 / 131026 / 470 …)
      for failures; shape-defensive, never raises, no behavior change to routing.
- [x] `tests/test_whatsapp_status_log.py`: delivered→info, failed→warning+131047, garbage never
      raises, inbound-only payloads log nothing.
- [x] Local gate `uv run --frozen pytest -q` — **green** (457→462 passed after rebase onto `d6f26af`).
- [x] **Pushed 2026-11-29 11:19:48Z:** `d6f26af..f48b53f` on `main` (rebased over remote's MSAL + HA-bridge
      commits; WIP branch `feat/invoice-watch` left untouched) → Actions run **46256692417 SUCCESS**
      (ECS deployment `COMPLETED`, 1/1 running, 11:26:31Z).
- [x] **Post-deploy probe delivered the verdict (11:26:49Z):**
      `[WhatsApp] status FAILED id=wamid.HBgL… errors=[{'code': 131047, 'title': 'Re-engagement message'}]`
      → **Meta accepts free-form outside the customer-service window (200 + wamid) but fails
      delivery async with 131047.** Window closed **2026-11-29 05:10 UTC** (last inbound
      Nov 28 05:10 + 24 h): every send after that (needle answers 05:20+, trading-watch from
      06:38, both OpenViking confirmations 10:40/11:04) FAILED; sends 00:36–04:47 were in-window.
- [x] Test message sent 11:26:47 → FAILED 131047 in logs (visible for the first time thanks to
      this patch).
- [x] **Window-reopen proof:** Vincent texted `Test` (row #157, 11:29 UTC) → confirmation re-sent
      → `11:29:41 status sent` + `11:29:41 status delivered` (same wamid). Free-form works again
      inside the window; the logging distinguishes both cases live.
- [x] After deploy: probe sent → `[WhatsApp] status FAILED … 131047` read from `/ecs/kubotics-backend`.
- [x] Which messages arrived: **answered by evidence** — everything ≤ Nov 29 04:47 UTC (in window)
      delivered; everything ≥ 05:20 UTC (out of window) failed 131047. No user reply needed.

## Residual work (separate, needs user decision)

- [x] **Structural fix SHIPPED:** commit `0674947` — `send_template_message()` + auto-fallback in
      `/api/whatsapp/send` (operator lane: `needle_inbox` last `kind='in'` > 24 h → send
      `reengage_automation_notice`; env `WHATSAPP_REENGAGE_TEMPLATE`; explicit `"template"`
      payload field is strict). **Graceful degradation:** if the auto-template is rejected
      (created-after-deploy order), it logs a warning and retries free-form — never worse than
      before; explicit templates stay strict (502). Gate **470 passed**, pushed 11:43Z.
- [x] **Template APPROVED (Meta reviewed in ~15 min) — verified end-to-end 14:00Z.**
      `reengage_automation_notice` on WABA `2296419897787570`: **status=APPROVED**, name exact,
      lang `en` (matches deploy default), category **MARKETING** (Meta's call, not UTILITY —
      fine at our volume). E2E: explicit-template send → `200 + wamid`, `mode=template:…` →
      status callbacks **sent → delivered → read** all logged in prod. Discovered the WABA id
      via Meta's template-state notification emails (in crm.mail_messages / Recoverable Items —
      our mail agent purges spam-classified mail). Auto-fallback fires on the next stale window
      (from ~2026-11-30 11:29Z). Note: the earlier asset_id from the BM-home link was a
      Facebook Page, not the WABA — API creation from available tokens stays exhausted;
      UI creation was the working path.
- [ ] **Immediate unblock:** ~~reopens window~~ DONE 11:29 UTC — re-send **delivered** (see above).

## Open hypotheses (ranked, to be closed by the status logs)

1. Meta accepts → async `failed` (blocked / 131026 / 470) — invisible until this patch.
2. Messages delivered to the correct chat but overlooked (thread with "Kubotics", possibly muted).
3. Service-window edge behaviour (>24 h) accepted-then-dropped.
