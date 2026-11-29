"""Daily invoice watch: fetch invoice emails -> file into the OneDrive store.

F2 of docs/features/invoice-watch-daily.md (coordinator spec 2026-11-29).

Pipeline (one pass = run_once()):

  1. Graph: inbox messages with attachments since now - INVOICE_WATCH_LOOKBACK_H
     (OData $filter on receivedDateTime + hasAttachments, $top=100 paginated).
  2. Per message: list attachments (skip isInline), keep only candidates
     (is_invoice_candidate — the VERBATIM filter rules of the proven local
     tool `invoice_automation/tools/file_retrieved_invoices.py`: .pdf/.rtf
     only, deny-list first, then require an invoice keyword in name/subject).
  3. Dedupe by LOWERCASE BASENAME against a read-only children-WALK of the
     store (empty-q drive search is denied 403 accessDenied on this tenant
     even with Files.ReadWrite.All; re-runs stay idempotent; InBexio/-filed
     copies count as existing too because they live under the same prefix).
  4. File date = the email's receivedDateTime date (YYYY-MM-DD) -> quarter
     folder `<base>/<Year> Q<q>/<MM>` (quarter = (month-1)//3+1), the same
     grammar as the local tool. NOTE: parsing the invoice DATE from the PDF
     text lives in the OTHER repo (~/Coding/invoice_automation); the cloud
     side deliberately files by email date (documented product decision —
     the local tool re-files by PDF date during its own passes).
  5. dry_run (settings.INVOICE_WATCH_DRY_RUN, override per call): report
     ONLY — no download, no upload. Apply mode: download $value bytes
     (fallback: attachment contentBytes) and PUT to the drive.

F4 (payment-needed daily email) lives in services/invoice_payment_summary.py
and is invoked from run_once() AFTER the filing step when
INVOICE_PAYMENT_SUMMARY_ENABLED is set.

Gates: default OFF (INVOICE_WATCH_ENABLED=False => maybe_start_invoice_loop()
returns None => NO background task registers). The /api/v1/invoices/*
endpoints stay reachable to verify wiring before the flag is flipped.
Test seam: run_once(client=...) accepts any httpx.AsyncClient (tests build
one on httpx.MockTransport); the M365 token seam is
`m365_service.get_access_token` (monkeypatched in tests).
"""
from __future__ import annotations

import asyncio
import base64
import logging
import re
from datetime import UTC, date, datetime, timedelta
from urllib.parse import quote
from zoneinfo import ZoneInfo

import httpx

from app.core.config import settings
from app.services import invoice_payment_summary as payment_summary
from app.services.m365_service import m365_service

logger = logging.getLogger(__name__)

GRAPH_BASE = "https://graph.microsoft.com/v1.0"

#: One recursive children-walk yields the full dedupe set: every file anywhere
#: below this path (quarter folders, month folders, InBexio/, ...) counts as
#: "already filed". Empty-q drive search is tenant-denied (403 accessDenied).
_STORE_PREFIX = ("/" + settings.INVOICE_WATCH_ONEDRIVE_FOLDER.strip("/")).lower()

_FILES_PERM_HINT = (
    "OneDrive write/read denied (HTTP 403): the Entra application needs the "
    "'Files.ReadWrite.All' APPLICATION permission with admin consent for the "
    "Invoices Incoming store."
)
_MAIL_PERM_HINT = (
    "Graph mail access denied (HTTP 403): the Entra application needs the "
    "'Mail.ReadWrite' application permission with admin consent."
)

# ---------------------------------------------------------------------------
# Candidate filter — VERBATIM port of the local tool (rules proven against
# the real mailbox; do not tweak here, change BOTH repos together).
# ---------------------------------------------------------------------------
DOC_EXTS = (".pdf", ".rtf")            # images from mail are never auto-filed

INCLUDE_RE = re.compile(
    r"(invoice|rechnung|factura|fattura|receipt|beleg|gutschrift|einzahlungsschein|"
    r"honorar|zahlungserinnerung|kaufbeleg|quittung|bestellnummer|montant|"
    r"(^|[^a-z])f\d{5,}([^0-9]|$))",
    re.IGNORECASE,
)
SUBJECT_INCLUDE_RE = re.compile(
    r"(rechnung|invoice|factura|fattura|honorar|zahlungserinnerung|beleg|gutschrift)",
    re.IGNORECASE,
)
EXCLUDE_RE = re.compile(
    r"(lieferschein|ticket|e-ticket|receipt[-_ ]|kündigung|kundigung|tarif|"
    r"voorwaarden|contract|invitation|voting|training|timetable|stopzetting|"
    r"wa00\d{2}|pro-[a-z0-9]{6}|terms|agb|garantie)",
    re.IGNORECASE,
)
# Applied to the email SUBJECT only: message-level "not an invoice" signals.
# (Filename-level rules like 'receipt[-_]' must NOT hit e.g. the ElevenLabs
# 'Invoice-*.pdf' whose subject says 'Your receipt from ...'.)
SUBJECT_EXCLUDE_RE = re.compile(
    r"(kündigung|kundigung|tarif|voorwaarden|invitation|voting|training|"
    r"timetable|stopzetting|e-ticket|on its way|offer to purchase)",
    re.IGNORECASE,
)

#: Date (YYYY-MM-DD, Europe/Zurich) of the last completed run_once() — the
#: GET /api/v1/invoices/status "last_run" field. Not a secret (date only).
last_run: str | None = None
#: watch_loop gate: the local date whose scheduled run was already ATTEMPTED
#: (set BEFORE the run so a persistent failure cannot retry every 60s all day
#: — the manual POST /run endpoint is the retry path).
_scheduled_date: date | None = None


# ---------------------------------------------------------------------------
# Pure helpers (unit-tested)
# ---------------------------------------------------------------------------
def resolve_upn() -> str:
    """Mailbox to watch: INVOICE_WATCH_UPN wins, else M365_ORGANIZER_EMAIL."""
    return (settings.INVOICE_WATCH_UPN or settings.M365_ORGANIZER_EMAIL).strip().lower()


def is_invoice_candidate(attachment_name: str, subject: str) -> bool:
    """True when this attachment SHOULD be auto-filed into the store.

    Order mirrors the local tool exactly: extension gate (.pdf/.rtf only),
    deny-list on filename OR subject (either kills it), then require an
    invoice keyword in the filename OR the subject.
    """
    name = attachment_name or ""
    subject = subject or ""
    if not name.lower().endswith(DOC_EXTS):
        return False
    if EXCLUDE_RE.search(name) or SUBJECT_EXCLUDE_RE.search(subject):
        return False
    return bool(INCLUDE_RE.search(name) or SUBJECT_INCLUDE_RE.search(subject))


def target_folder_for(date_str: str) -> str:
    """Quarter/month folder for a filing date: "2026-11-02" (or "20261102")
    -> "2026 Q4/11" (quarter = (month-1)//3+1) — the invoice_automation
    store grammar '<Year> Q<q>/<MM>' under INVOICE_WATCH_ONEDRIVE_FOLDER."""
    s = (date_str or "").strip()
    try:
        if "-" in s:
            dt = datetime.strptime(s[:10], "%Y-%m-%d")
        else:
            dt = datetime.strptime(s[:8], "%Y%m%d")
    except ValueError:
        raise ValueError(
            f"target_folder_for: bad date {date_str!r} (want YYYY-MM-DD or YYYYMMDD)"
        ) from None
    quarter = (dt.month - 1) // 3 + 1
    return f"{dt.year} Q{quarter}/{dt.month:02d}"


def _run_at() -> tuple[int, int]:
    """(HH, MM) from INVOICE_WATCH_RUN_AT; malformed -> 07:15 + warning."""
    try:
        hh, mm = settings.INVOICE_WATCH_RUN_AT.split(":")
        return int(hh), int(mm)
    except (ValueError, AttributeError):
        logger.warning("[invoice-watch] bad INVOICE_WATCH_RUN_AT %r — using 07:15",
                       settings.INVOICE_WATCH_RUN_AT)
        return 7, 15


def _watch_tz() -> ZoneInfo:
    try:
        return ZoneInfo(settings.INVOICE_WATCH_TZ)
    except Exception:  # noqa: BLE001 — bad tz must not kill the loop
        logger.warning("[invoice-watch] bad INVOICE_WATCH_TZ %r — using Europe/Zurich",
                       settings.INVOICE_WATCH_TZ)
        return ZoneInfo("Europe/Zurich")


def _client() -> httpx.AsyncClient:
    """Client factory — run_once() uses this unless a client is injected
    (tests build httpx.AsyncClient(transport=httpx.MockTransport(...)))."""
    return httpx.AsyncClient(timeout=30.0)


def _auth() -> dict[str, str]:
    """Bearer app-only token (cert auth, msal-cached) — the monkeypatch seam."""
    return {"Authorization": f"Bearer {m365_service.get_access_token()}"}


# ---------------------------------------------------------------------------
# Graph helpers (async httpx; every 403 carries the required-permission hint)
# ---------------------------------------------------------------------------
async def fetch_messages(
    client: httpx.AsyncClient, upn: str, since: datetime
) -> list[dict]:
    """Inbox messages with attachments since ``since``, $top=100 + nextLink.

    The OData $filter is URL-encoded with urllib.parse.quote (Graph requires
    an encoded filter; colon/space/and would otherwise break the query string).
    """
    if since.tzinfo is None:
        since = since.replace(tzinfo=UTC)
    iso = since.astimezone(UTC).isoformat().replace("+00:00", "Z")
    filt = f"receivedDateTime ge {iso} and hasAttachments eq true"
    select = "id,subject,from,receivedDateTime,internetMessageId"
    url: str | None = (
        f"{GRAPH_BASE}/users/{upn}/mailFolders/inbox/messages"
        f"?$filter={quote(filt, safe='')}"
        f"&$select={quote(select, safe='')}"
        f"&$top=100"
    )
    out: list[dict] = []
    while url:
        resp = await client.get(url, headers=_auth())
        if resp.status_code == 403:
            raise PermissionError(_MAIL_PERM_HINT)
        if resp.status_code != 200:
            raise RuntimeError(
                f"Graph messages query failed (HTTP {resp.status_code}): "
                f"{resp.text[:200]}"
            )
        data = resp.json()
        out.extend(data.get("value") or [])
        url = data.get("@odata.nextLink")          # absolute URL, already encoded
    return out


async def list_attachments(
    client: httpx.AsyncClient, upn: str, msg_id: str
) -> list[dict]:
    """Non-inline attachments of one message (isInline images skipped)."""
    url = (
        f"{GRAPH_BASE}/users/{upn}/messages/{msg_id}/attachments"
        f"?$select=id,name,size,isInline"
    )
    resp = await client.get(url, headers=_auth())
    if resp.status_code == 403:
        raise PermissionError(_MAIL_PERM_HINT)
    if resp.status_code != 200:
        raise RuntimeError(
            f"Graph attachments query failed (HTTP {resp.status_code}): "
            f"{resp.text[:200]}"
        )
    return [a for a in (resp.json().get("value") or []) if not a.get("isInline")]


async def download_attachment(
    client: httpx.AsyncClient, upn: str, msg_id: str, att: dict
) -> bytes | None:
    """Raw bytes via .../attachments/{id}/$value; on 404 fall back to the
    attachment JSON's base64 ``contentBytes`` (reference items lack $value)."""
    att_id = att.get("id")
    resp = await client.get(
        f"{GRAPH_BASE}/users/{upn}/messages/{msg_id}/attachments/{att_id}/$value",
        headers=_auth(),
    )
    if resp.status_code == 200:
        return resp.content
    if resp.status_code == 404:
        item = await client.get(
            f"{GRAPH_BASE}/users/{upn}/messages/{msg_id}/attachments/{att_id}",
            headers=_auth(),
        )
        if item.status_code == 200:
            content_bytes = (item.json() or {}).get("contentBytes")
            if content_bytes:
                return base64.b64decode(content_bytes)
        return None
    raise RuntimeError(f"attachment download failed (HTTP {resp.status_code})")


async def store_index(client: httpx.AsyncClient, upn: str) -> set[str]:
    """Lowercase basenames of every file under the store prefix (children-walk).

    Drive search with an empty q is answered 403 accessDenied on this tenant
    even though the token carries Files.ReadWrite.All (verified 2026-11-29,
    live probe: /drive/root = 200, /root:/<store>:/children = 200, only
    search(q='') = 403), so dedupe walks folders by id instead: store root,
    each quarter, each month, each subfolder (InBexio/), following
    @odata.nextLink pages. ~200 read-only GETs per run, seconds at 07:15.
    A 403 anywhere still propagates as PermissionError with the exact Entra
    permission the operator must grant ('Files.ReadWrite.All', admin consent).
    """
    root = (
        f"{GRAPH_BASE}/users/{upn}/drive/root:/"
        f"{quote(settings.INVOICE_WATCH_ONEDRIVE_FOLDER.strip('/'), safe='/')}:/children"
        "?$select=id,name,folder,file"
    )
    out: set[str] = set()
    seen: set[str] = set()
    stack: list[str] = [root]
    while stack:
        url: str | None = stack.pop()
        while url and url not in seen:
            seen.add(url)
            resp = await client.get(url, headers=_auth())
            if resp.status_code == 403:
                raise PermissionError(_FILES_PERM_HINT)
            if resp.status_code != 200:
                raise RuntimeError(
                    f"Graph drive children-list failed (HTTP {resp.status_code}): "
                    f"{resp.text[:200]}"
                )
            data = resp.json()
            for item in data.get("value") or []:
                if item.get("folder"):
                    if item.get("id"):
                        stack.append(
                            f"{GRAPH_BASE}/users/{upn}/drive/items/"
                            f"{item['id']}/children?$select=id,name,folder,file"
                        )
                elif item.get("file"):
                    name = item.get("name")
                    if name:
                        out.add(name.lower())
            url = data.get("@odata.nextLink")
    return out


async def upload_file(
    client: httpx.AsyncClient, upn: str, target_folder: str, filename: str, data: bytes
) -> None:
    """PUT raw bytes to .../drive/root:/{store}/{folder}/{filename}:/content.

    Each path segment is percent-encoded (umlauts/spaces in the store path,
    e.g. 'KuroLIV GmbH' and 'Rechnung RE123.pdf'). 403 -> PermissionError
    with the Files.ReadWrite.All hint.
    """
    path = f"{settings.INVOICE_WATCH_ONEDRIVE_FOLDER}/{target_folder}/{filename}"
    quoted = "/".join(quote(seg, safe="") for seg in path.split("/") if seg)
    content_type = (
        "application/pdf" if filename.lower().endswith(".pdf")
        else "application/octet-stream"
    )
    resp = await client.put(
        f"{GRAPH_BASE}/users/{upn}/drive/root:/{quoted}:/content",
        content=data,
        headers={**_auth(), "Content-Type": content_type},
    )
    if resp.status_code == 403:
        raise PermissionError(_FILES_PERM_HINT)
    if resp.status_code not in (200, 201):
        raise RuntimeError(
            f"Graph upload failed (HTTP {resp.status_code}): {resp.text[:200]}"
        )


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------
async def run_once(
    client: httpx.AsyncClient | None = None,
    since: datetime | None = None,
    dry_run: bool | None = None,
) -> dict:
    """One invoice-watch pass; returns the report dict.

    dry_run resolution: explicit ``since``/``dry_run`` arg > settings
    (INVOICE_WATCH_DRY_RUN). Dry-run NEVER downloads or uploads — it only
    reports would_file/skipped_* /errors.

    Filing date = the email's receivedDateTime date (YYYY-MM-DD). Parsing the
    invoice date out of the PDF itself lives in the OTHER repo
    (~/Coding/invoice_automation, invoice_parser) — the cloud pass files by
    EMAIL date by design (see module docstring).

    F4: AFTER the filing step, when INVOICE_PAYMENT_SUMMARY_ENABLED is set,
    the Bexio payment summary runs (its own email only goes out when
    payments are actually needed).
    """
    global last_run

    dry = settings.INVOICE_WATCH_DRY_RUN if dry_run is None else bool(dry_run)
    upn = resolve_upn()
    if since is None:
        since = datetime.now(UTC) - timedelta(hours=settings.INVOICE_WATCH_LOOKBACK_H)
    elif since.tzinfo is None:
        since = since.replace(tzinfo=UTC)

    m365_service.get_access_token()   # fail fast: token problems surface first

    own_client = client is None
    if own_client:
        client = _client()
    report: dict = {
        "upn": upn,
        "since": since.astimezone(UTC).isoformat(),
        "would_file": [],
        "filed": [],
        "skipped_existing": [],
        "skipped_filtered": [],
        "errors": [],
        "dry_run": dry,
    }
    try:
        messages = await fetch_messages(client, upn, since)
        index = await store_index(client, upn)      # may raise PermissionError
        for msg in messages:
            subject = str(msg.get("subject") or "")
            received = str(msg.get("receivedDateTime") or "")
            sender = ((msg.get("from") or {}).get("emailAddress") or {}).get("address")
            try:
                target = target_folder_for(received[:10])
            except ValueError:
                target = target_folder_for(datetime.now(UTC).strftime("%Y-%m-%d"))
            try:
                attachments = await list_attachments(client, upn, msg.get("id"))
            except Exception as exc:  # noqa: BLE001 — one bad message != dead run
                report["errors"].append({
                    "name": f"message/{msg.get('id')}",
                    "error": f"{type(exc).__name__}: {exc}"[:300],
                })
                continue
            for att in attachments:
                name = str(att.get("name") or "").split("/")[-1].strip()
                if not is_invoice_candidate(name, subject):
                    report["skipped_filtered"].append(name)
                    continue
                key = name.lower()
                if key in index:
                    report["skipped_existing"].append(name)
                    continue
                entry = {"name": name, "target_folder": target, "sender": sender,
                         "subject": subject, "received": received}
                if dry:
                    report["would_file"].append(entry)
                    continue
                try:
                    data = await download_attachment(client, upn, msg.get("id"), att)
                    if not data:
                        raise RuntimeError("empty attachment download")
                    await upload_file(client, upn, target, name, data)
                except PermissionError:
                    raise          # missing consent = operator action, not a skip
                except Exception as exc:  # noqa: BLE001 — keep filing the rest
                    report["errors"].append({
                        "name": name,
                        "error": f"{type(exc).__name__}: {exc}"[:300],
                    })
                    continue
                index.add(key)     # in-memory: same-pass duplicates skip too
                report["filed"].append(entry)

        # F4 gate (after the filing step) — OFF by default.
        if settings.INVOICE_PAYMENT_SUMMARY_ENABLED:
            try:
                report["payment_summary"] = await payment_summary.run_once()
            except Exception as exc:  # noqa: BLE001 — filing results survive
                report["errors"].append({
                    "name": "payment_summary",
                    "error": f"{type(exc).__name__}: {exc}"[:300],
                })
    finally:
        if own_client:
            await client.aclose()

    last_run = datetime.now(_watch_tz()).date().isoformat()
    return report


async def watch_loop() -> None:
    """Daily runner at INVOICE_WATCH_RUN_AT (INVOICE_WATCH_TZ), <=60s ticks.

    Fires when local time >= RUN_AT and the local DATE's run was not
    attempted yet (boot after RUN_AT = immediate catch-up; safe because the
    lookback window + basename dedupe make catch-up idempotent). Always
    respects settings.INVOICE_WATCH_DRY_RUN (run_once called WITHOUT an
    explicit dry_run). Exceptions are logged, the loop never crashes.
    """
    global _scheduled_date
    tz = _watch_tz()
    run_h, run_m = _run_at()
    await asyncio.sleep(5)          # let the app finish booting (lead_followup style)
    while True:
        try:
            now = datetime.now(tz)
            due = (now.hour, now.minute) >= (run_h, run_m)
            if due and _scheduled_date != now.date():
                _scheduled_date = now.date()   # claim BEFORE running (no retry storm)
                report = await run_once()
                logger.info(
                    "[invoice-watch] daily run done: filed=%d would_file=%d "
                    "skipped_existing=%d skipped_filtered=%d errors=%d dry_run=%s",
                    len(report.get("filed", [])),
                    len(report.get("would_file", [])),
                    len(report.get("skipped_existing", [])),
                    len(report.get("skipped_filtered", [])),
                    len(report.get("errors", [])),
                    report.get("dry_run"),
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("[invoice-watch] daily run crashed")
        await asyncio.sleep(60)


def maybe_start_invoice_loop() -> asyncio.Task | None:
    """main.py lifespan hook: the invoice watch task when the flag is on.

    Gate = INVOICE_WATCH_ENABLED only (default False) => None => NOTHING
    registers and NOTHING is ever fetched or filed (default-off contract,
    same as lead_followup.maybe_start_followup_loop).
    """
    global _scheduled_date
    if not settings.INVOICE_WATCH_ENABLED:
        return None
    _scheduled_date = None
    return asyncio.create_task(watch_loop())
