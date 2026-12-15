# Mail agent reply gate + exclusion list + 19:00 daily summary

**Status: Ready for Review (implemented + tested 2026-11-29; exclusion seeds await Vincent's revalidation) | Machine: dev PC .161 | Updated: 2026-11-29**

## Overview

Vincent (2026-11-29): *"review the sent items and exclude all these items from
the automatic reply … make a list of exclusions afterwards so i can
revalidate … implement a critical check from the llm before formulating the
reply"* and *"if in doubt, make a daily summary at 7pm, we can still
authorize specific actions in the evening, nevertheless when sure and
possible, we should answer automatically."*

Three mechanisms, in order of attack:

1. **Deterministic exclusion list** — senders/subjects that must NEVER be
   answered, checked BEFORE any LLM call (and again at send time as a
   defensive recheck). 2026-12-15 (Vincent: *"Do not send, do not reply to
   such generic mailboxes"*): generic/role local-parts (`admin`, `info`,
   `mitglieder`, `office`, `support`, … — `GENERIC_MAILBOX_LOCALPARTS` in
   `mail_agent.py`) are never answered at ANY domain, at claim time
   (`sender_hard_filter` → `hard_filter:generic_mailbox:*`) and again in
   `exclude_filter` (pre-LLM + send-time recheck). Person mailboxes and
   person-role addresses (`clubmanager@`, `praesident@`) stay eligible.
2. **LLM reply gate (critical check)** — runs after classify, BEFORE compose,
   only for messages the matrix wants to answer: `go` → compose + send as
   before; `hold` → draft kept, NOT sent, joins the evening summary;
   `never` → ignored with audit reason. Fail-closed: a dead LLM chain defers
   (5 attempts) and parks in `needs_review`, it never sends.
3. **19:00 daily WhatsApp summary** — at `MAIL_AGENT_SUMMARY_TIME`
   (Europe/Zurich, inside the Q11 alert window), ONE message listing every
   waiting item (`needs_review` / `send_failed`) with reason + approve link,
   latched once per day. Evening authorization:
   `POST /api/v1/mail/messages/{id}/approve` (sends the existing draft on the
   next cycle, safety rails still apply) or `POST .../dismiss`.

"When sure and possible" is unchanged: gate `go` on a clear human message
still auto-replies immediately (cap, cooldown, replyAll rules untouched).

## Sent-items review (evidence, ledger `crm.mail_messages` = send audit)

Auto-replies sent 2026-11-08 → 2026-11-29, offenders only:

| Sent (UTC) | Sender | Subject | Verdict |
|---|---|---|---|
| 11-29 12:32 x2 | security@account.meta.com | Use 368749 to get back into your account | **BAD** — Meta login code; both replies bounced (NDN 12:32) |
| 11-21 08:40 | security@account.meta.com | Use 705950 … | **BAD** |
| 11-20 19:59 / 17:13 / 17:11 | security@account.meta.com | Use 100203 / 389195 / 436015 … | **BAD** x3 |
| 11-11 06:12 x2 | security@account.meta.com | Use 572714 / 185429 … | **BAD** x2 (one classified `critical`!) |
| 11-22 14:31 / 11-20 10:20 | info@ricardo.ch | marketplace bid/question alerts | machine-generated platform mail |
| 11-18 / 11-17 / 11-16 / 11-14 / 11-11 | support@sonetel.com | Payment attempts failed / Calls Paused | SaaS billing alerts (daily re-answers) |
| 11-26 16:12 | info@ecopower.be | Injectiecontract 2027 … | automated contract notification |
| 11-27 11:12 | marrigo@paa.pictet | RE: Voting Form – EGM | human — wrong COMPOSE (already fixed 11-27, see MAIL_AGENT_REPLY_TRUTH.md); gate would now hold it |
| 11-26 / 11-24 / 11-23 / … | liz.mallet@…, chris.hein@…, praesident@tcried.ch, tests | human mail | correct — keep auto-replying |

Today's other candidates were already stopped by existing hard filters
(`no-reply@mail.instagram.com`, `noreply@bexio.com`, `newsletter@svb.de`,
`security@facebookmail.com` via List-Unsubscribe, NDNs via Auto-Submitted).

## EXCLUSION LIST — Vincent to revalidate

Config: `MAIL_AGENT_EXCLUDE_SENDERS` (exact address or `@domain`) and
`MAIL_AGENT_EXCLUDE_SUBJECTS` (case-insensitive substrings), defaults in
`src/app/core/config.py`, overridable via env (see `.env.example`).

| # | Entry | Kind | Auto-replies caused | Note for revalidation |
|---|---|---|---|---|
| 1 | `@account.meta.com` | sender domain | **8** (all above BAD) | KEEP — login codes, passkeys, account alerts |
| 2 | `@facebookmail.com` | sender domain | 0 (header/classifier caught them) | belt+braces — KEEP unless Meta support threads expected |
| 3 | `info@ricardo.ch` | sender | 2 (+3 needs_review, 1 send_failed) | KEEP unless you answer bids there yourself |
| 4 | `support@sonetel.com` | sender | 5 | ⚠️ **decide**: blocks genuine human support replies too; alternative = rely on gate alone |
| 5 | `info@ecopower.be` | sender | 1 | KEEP or let gate decide (utility notification) |
| 6 | `notifications@link.com` | sender | 0 (classifier caught it) | KEEP — Xiaomi MiMo receipts |
| 7 | `vincent.verbeke@vantage.ch` | sender | 0 (2 send_failed + 4 ricardo items in the 19:00 summary) | Vincent 2026-11-29 evening: "Dismiss all and never reply to these senders" — never answer this test mailbox |
| 8 | `get back into your account` | subject | covers Meta codes even from other domains | KEEP |
| 9 | `undeliverable` | subject | NDN bounce replies | KEEP (also header-filtered) |
| 10 | `receipt` | subject | receipts/statements | KEEP unless you want receipts acknowledged |

Revalidation = edit the two settings (env or config defaults); nothing else.
Excluded rows land in `ignored_spam` with `summary=exclude:sender:…` /
`exclude:subject:…`, visible via `GET /api/v1/mail/messages?state=ignored_spam`.

## Reply gate contract

* `mail_llm.gate_reply()` → strict JSON `{"decision": go|hold|never,
  "reason": …}`; `normalize_gate` raises on junk → same defer path as
  classify (`gate:LLMUnavailable` also joins the 15-min outage self-heal).
* Outcomes in `_process_row`: `never` → `ignored_spam`
  (`summary=llm_gate_never:…`); `hold` → compose the draft, then
  `needs_review` (`summary=gate_hold:…`); `go` → `classified` → sent.
* `MAIL_AGENT_GATE_ENABLED=true` (default) can switch the gate off.
* Prompt rule: *"When in doubt choose hold, never go"* — the evening summary
  is the doubt path, immediate auto-send is the sure path.
* Plan doc updated: `docs/KUBOT_MAIL_AGENT_PLAN.md` §3.3 (now max 3 calls).

## Evening authorization

```
GET  /api/v1/mail/messages?state=needs_review   # ids + reasons + drafts
POST /api/v1/mail/messages/{id}/approve         # draft -> classified -> sent next cycle
POST /api/v1/mail/messages/{id}/dismiss         # -> ignored_unknown (audit kept)
```

Approve requires an existing draft (held items always have one; compose
failures don't → 409 → answer in Outlook). After approval the send path
re-checks exclusions, Phase-B, daily cap and 24h cooldown.

## Checklist

- [x] Sent-items review of every auto-reply since 2026-11-08 (evidence table above)
- [x] Exclusion lists (`exclude_filter`: exact sender / @domain / subject substring)
- [x] Generic mailboxes never answered (`GENERIC_MAILBOX_LOCALPARTS`, claim + pre-LLM + send-time; Vincent 2026-12-15)
- [x] Applied before detail fetch + defensive recheck at send time
- [x] LLM critical gate before compose (go/hold/never, fail-closed, audit in `classification.gate`)
- [x] Gate holds keep the draft + `needs_review`
- [x] 19:00 Europe/Zurich daily WhatsApp summary, once/day latched, in Q11 window
- [x] approve / dismiss endpoints + status fields (`gate_enabled`, `exclude_*`, `summary_time`)
- [x] `.env.example` documented
- [x] Tests: 510 passed (`uv run --frozen pytest -q`), incl. gate never/hold/outage/park, exclusion pre-network, summary latch, approve/dismiss
- [ ] Vincent revalidates the exclusion seeds (table above) — esp. #4 Sonetel;
      2026-11-29 21:40 evening pass done for the 19:00 summary senders:
      `info@ricardo.ch` confirmed KEEP, `vincent.verbeke@vantage.ch` added,
      all 6 waiting items dismissed via API (→ `ignored_unknown`)
- [ ] Deploy (push to main) + watch first cycles / confirm summary arrives 19:00
