"""Unit tests for the Kubot mail agent — Phase 0 (models + config only).

Run:  uv run pytest tests/test_mail_agent.py -q
Docs: docs/KUBOT_MAIL_AGENT_PLAN.md (§6 file plan, §7 checklist)

Phase 0 is deliberately behaviour-free: MAIL_AGENT_ENABLED must default to
False, the tables must register on Base.metadata (create_all contract), and
the config defaults must match the plan's documented values.
"""

from __future__ import annotations

import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import app.models  # noqa: F401  (registers needle/tasks/mail_agent tables)
from app.core.config import settings
from app.db.session import Base
from app.models.mail_agent import MailMessage, MailWatchSender
from app.services import mail_agent as ma  # pure helpers under test


def _tbl(name: str):
    """Resolve a table in Base.metadata regardless of schema prefix (crm.* vs bare)."""
    if name in Base.metadata.tables:
        return Base.metadata.tables[name]
    suffixed = [k for k in Base.metadata.tables if k.endswith(f".{name}")]
    assert len(suffixed) == 1, f"table {name!r} not registered (found: {suffixed})"
    return Base.metadata.tables[suffixed[0]]

# --- config defaults (plan §6) ------------------------------------------------

def test_agent_disabled_by_default():
    """Phase B gate: service must be OFF until explicitly enabled."""
    assert settings.MAIL_AGENT_ENABLED is False


def test_plan_config_defaults():
    assert settings.MAIL_AGENT_MODE == "auto"
    assert settings.MAIL_AGENT_POLL_INTERVAL_S == 60
    assert settings.MAIL_AGENT_REPLY_WINDOW_DAYS == 7
    assert settings.MAIL_AGENT_UNKNOWN_POLICY == "auto"  # Q2: classify + answer real personal
    assert settings.MAIL_AGENT_LANGUAGES == "de-CH,en,fr,it,nl"  # Q13 (Dutch mother tongue)
    assert settings.MAIL_AGENT_OWN_ADDRESSES == ""  # Q1: extras; base from Graph proxyAddresses
    assert settings.MAIL_AGENT_MAX_REPLIES_PER_DAY == 20
    assert settings.MAIL_AGENT_CONVERSATION_COOLDOWN_H == 24
    assert settings.MAIL_AGENT_SPAM_THRESHOLD == 0.80
    assert settings.MAIL_AGENT_ONLY_SENDERS == ""
    assert settings.MAIL_AGENT_TIER_MAP == ""


def test_llm_chain_defaults_match_vincents_order():
    """MiMo Flash -> OpenAI -> Gemini -> Grok/xAI (Vincent 2026-11-08)."""
    assert settings.MAIL_AGENT_LLM_CHAIN == "mimo,openai,gemini,xai"
    assert settings.MAIL_AGENT_LLM_MODEL_MIMO == "mimo-v2.6-flash"
    assert settings.MAIL_AGENT_LLM_BASE_MIMO == "https://api.xiaomimimo.com/v1"


def test_notify_phone_is_vincents_number():
    assert settings.MAIL_AGENT_NOTIFY_PHONE == "+41797481975"


def test_alert_window_matches_q11_answer():
    """WhatsApp alerts only 07:30-22:00 Europe/Zurich; replies stay 24/7."""
    assert settings.MAIL_AGENT_ALERT_WINDOW_START == "07:30"
    assert settings.MAIL_AGENT_ALERT_WINDOW_END == "22:00"
    assert settings.MAIL_AGENT_ALERT_TZ == "Europe/Zurich"


# --- model registration (create_all contract, plan §6) -----------------------

def test_mail_tables_registered_on_metadata():
    assert _tbl("mail_messages") is not None
    assert _tbl("mail_watch_senders") is not None


def test_ledger_internet_message_id_is_unique():
    """Idempotency across restarts AND ECS tasks (plan §3.1)."""
    col = _tbl("mail_messages").c.internet_message_id
    assert col.unique is True
    assert col.nullable is False


def test_ledger_state_defaults_to_received():
    col = _tbl("mail_messages").c.state
    assert col.nullable is False
    assert col.default is not None
    assert col.default.arg == "received"


def test_override_sender_email_unique_and_active_by_default():
    tbl = _tbl("mail_watch_senders")
    assert tbl.c.email.unique is True
    assert tbl.c.active.default.arg is True
    assert tbl.c.tier.default.arg == "contact"


def test_model_classes_exported():
    assert MailMessage.__tablename__ == "mail_messages"
    assert MailWatchSender.__tablename__ == "mail_watch_senders"


# --- step 2: hard filters + scan plan (pure, plan §3.4 / §3.1) ---------------

def _msg(mid: str, ts: str, sender: str = "a@b.ch") -> dict:
    return {"internetMessageId": mid, "receivedDateTime": ts,
            "from": {"emailAddress": {"address": sender}},
            "conversationId": "cid-" + mid, "subject": "s"}


def test_resolve_upn_falls_back_to_organizer():
    assert ma.resolve_upn()  # always non-empty
    assert "@" in ma.resolve_upn()


def test_own_address_set_covers_q1_aliases():
    own = ma.own_address_set(
        "vincent.verbeke@kuroliv.ch",
        ["SMTP:vincent.verbeke@kuroliv.ch",  # Exchange primary = uppercase
         "smtp:sales@kubotics.ch", "sip:not-an-email", "smtp:info@qbotics.ch"],
        "extra@example.com, , not-an-email",
    )
    assert own == {"vincent.verbeke@kuroliv.ch", "sales@kubotics.ch",
                   "info@qbotics.ch", "extra@example.com"}


def test_sender_hard_filter_never_answer_rules():
    own = {"me@corp.ch"}
    assert ma.sender_hard_filter("me@corp.ch", own) == "own_mail"
    assert ma.sender_hard_filter("NoReply@vendor.com", own) == "noreply_sender"
    assert ma.sender_hard_filter("do-not-reply@x.io", own) == "noreply_sender"
    assert ma.sender_hard_filter("mailer-daemon@x.io", own) == "system_sender"
    assert ma.sender_hard_filter("", own) == "no_sender"
    assert ma.sender_hard_filter("liz.mallet@hotmail.com", own) is None


def test_sender_hard_filter_generic_mailboxes_never_answered():
    # Vincent 2026-12-15: "Do not send, do not reply to such generic mailboxes"
    own = {"me@corp.ch"}
    assert ma.sender_hard_filter("admin@tcried.ch", own) == "generic_mailbox:admin"
    assert ma.sender_hard_filter("Mitglieder@Tcried.ch", own) == "generic_mailbox:mitglieder"
    assert ma.sender_hard_filter("info@anywhere.ch", own) == "generic_mailbox:info"
    assert ma.sender_hard_filter("office+x@x.ch", own) == "generic_mailbox:office"
    # person mailboxes and person-ROLE addresses stay eligible
    assert ma.sender_hard_filter("clubmanager@tcried.ch", own) is None
    assert ma.sender_hard_filter("praesident@tcried.ch", own) is None
    assert ma.sender_hard_filter("first.last@corp.ch", own) is None


def test_header_hard_filter_q14_never_autoreplies():
    assert ma.header_hard_filter({"auto-submitted": "auto-generated"}) == "auto_submitted"
    assert ma.header_hard_filter({"auto-submitted": "no"}) is None  # RFC 3834 human
    assert ma.header_hard_filter({"list-unsubscribe": "<https://x>"}) == "mailing_list"
    assert ma.header_hard_filter({"list-id": "Newsletter"}) == "mailing_list"
    assert ma.header_hard_filter({"precedence": "bulk"}) == "precedence_bulk"
    assert ma.header_hard_filter({}) is None
    # QA fix: X-Auto-Response-Suppress is NOT an auto-reply signal (human
    # Exchange mail carries "DR, RN, NRN") — filtering it would eat real mail
    assert ma.header_hard_filter({"x-auto-response-suppress": "DR, RN, NRN"}) is None
    assert ma.header_hard_filter({"x-auto-response-suppress": "OOF, AutoReply"}) is None


def test_plan_scan_first_boot_seeds_without_processing():
    """Never retro-answer history: empty ledger -> seed watermark, claim nothing."""
    msgs = [_msg("<a@x>", "2026-11-08T09:00:00Z"), _msg("<b@x>", "2026-11-08T08:00:00Z")]
    claims, new_base, seed = ma.plan_scan(msgs, base=None, ledger_empty=True, known_ids=set())
    assert claims == [] and seed is True
    assert new_base == "2026-11-08T09:00:00Z"


def test_plan_scan_strict_lt_skip_and_claim_newer():
    base = "2026-11-08T09:00:00Z"
    msgs = [_msg("<new@x>", "2026-11-08T09:00:05Z"),
            _msg("<same@x>", base),          # equal second: offered (dedup elsewhere)
            _msg("<old@x>", "2026-11-08T08:59:59Z")]  # strictly older: skipped
    claims, new_base, seed = ma.plan_scan(msgs, base=base, ledger_empty=False, known_ids=set())
    assert seed is False
    assert [m["internetMessageId"] for m in claims] == ["<new@x>", "<same@x>"]
    assert new_base == "2026-11-08T09:00:05Z"


def test_plan_scan_dedupes_known_ids_and_keeps_watermark_on_empty():
    base = "2026-11-08T09:00:00Z"
    known = {"<known@x>"}
    claims, new_base, seed = ma.plan_scan(
        [_msg("<known@x>", "2026-11-08T09:00:03Z")],
        base=base, ledger_empty=False, known_ids=known)
    assert claims == [] and seed is False and new_base == base  # no advance on dedupe


def test_plan_scan_never_moves_watermark_backwards():
    base = "2026-11-08T09:00:00Z"
    claims, new_base, _ = ma.plan_scan(
        [_msg("<only-old@x>", "2026-11-08T08:00:00Z")],
        base=base, ledger_empty=False, known_ids=set())
    assert claims == [] and new_base == base


# --- step 3: routing helpers + decision matrix (plan §3.2/§4.2) ---------------

def test_parse_tier_map_q9_proposed_set():
    tm = ma.parse_tier_map("Board=board;VIP=vip_customer;Kunde=customer")
    assert tm == {"board": "board", "vip": "vip_customer", "kunde": "customer"}
    assert ma.parse_tier_map("junk;;no-equals;=x") == {}


def test_parse_only_senders_phase_b_gate():
    assert ma.parse_only_senders("Liz.Mallet@KUROLIV.ch, b@c.ch , nope") == {
        "liz.mallet@kuroliv.ch", "b@c.ch"}
    assert ma.parse_only_senders("") == set()


def test_tier_for_categories():
    tm = {"board": "board", "vip": "vip_customer"}
    assert ma.tier_for_categories(["Board"], tm) == "board"
    assert ma.tier_for_categories(["unknown-tag", "VIP"], tm) == "vip_customer"  # first match wins
    assert ma.tier_for_categories([], tm) == "contact"   # Q9: no categories -> contact tier
    assert ma.tier_for_categories(None, tm) == "contact"


def test_find_contact_matches_any_address_case_insensitive():
    contacts = [{"displayName": "Liz Mallet",
                 "emailAddresses": [{"address": "liz.mallet@kuroliv.ch"},
                                    {"address": "liz.mallet@hotmail.com"}],
                 "categories": [], "personalNotes": "partner"}]
    assert ma.find_contact("LIZ.MALLET@HOTMAIL.COM", contacts)["displayName"] == "Liz Mallet"  # case-insens
    assert ma.find_contact("liz.mallet@hotmail.com", contacts)["displayName"] == "Liz Mallet"
    assert ma.find_contact("liz.mallet@kuroliv.ch", contacts)["displayName"] == "Liz Mallet"
    assert ma.find_contact("stranger@x.ch", contacts) is None
    assert ma.find_contact("", contacts) is None


def test_headers_to_dict_lowercases():
    raw = [{"name": "Auto-Submitted", "value": "auto-generated"},
           {"name": "X-Mailer", "value": "v"}, {"value": "no-name"}]
    assert ma.headers_to_dict(raw)["auto-submitted"] == "auto-generated"
    assert ma.headers_to_dict(None) == {}


def _decide(**kw):
    base = {"category": "informational", "criticality": "low", "tier": "contact",
            "spam_probability": 0.1, "personal_email": True, "route": "contact",
            "unknown_policy": "auto", "spam_threshold": 0.8}
    base.update(kw)
    return ma.decide(**base)


def test_decide_critical_is_p1_ack_only_notify():
    a = _decide(category="critical", criticality="critical")
    assert (a["action"], a["priority"], a["kind"], a["notify"]) == (
        "reply", "P1", "ack_only", True)   # Q7 ack-only care rule


def test_decide_complaint_board_p1_customer_p2():
    assert _decide(category="complaint", tier="board")["priority"] == "P1"
    assert _decide(category="complaint", tier="customer")["priority"] == "P2"
    assert _decide(category="complaint")["kind"] == "ack_only"


def test_decide_request_board_p2_notify_customer_p3():
    b = _decide(category="request", tier="vip_customer")
    assert (b["priority"], b["notify"], b["kind"]) == ("P2", True, "holding")
    c = _decide(category="request", tier="contact")
    assert (c["priority"], c["notify"], c["kind"]) == ("P3", False, "holding")
    assert _decide(category="request", criticality="high", tier="contact")["priority"] == "P3"


def test_decide_followup_p3_informational_p4():
    f = _decide(category="followup", route="thread_reply", tier="unknown")
    assert (f["action"], f["priority"], f["kind"]) == ("reply", "P3", "holding")
    i = _decide(category="informational")
    assert (i["action"], i["priority"], i["kind"], i["notify"]) == (
        "reply", "P4", "thank_you", False)


def test_decide_spam_always_p5_even_for_board():
    a = _decide(category="commercial_spam", tier="board")
    assert (a["action"], a["priority"], a["state"]) == ("ignore", "P5", "ignored_spam")
    b = _decide(spam_probability=0.85, tier="board")   # threshold inclusive
    assert b["reason"] == "spam"


def test_decide_q2_unknown_auto_gates_on_personal_email():
    real = _decide(tier="unknown", route="unknown", category="informational",
                   personal_email=True)
    assert real["action"] == "reply"                       # Q2: real personal -> answer
    not_real = _decide(tier="unknown", route="unknown", personal_email=False)
    assert (not_real["action"], not_real["reason"]) == ("ignore", "not_personal")
    ignore_pol = _decide(tier="unknown", unknown_policy="ignore")
    assert ignore_pol["state"] == "ignored_unknown"
    notify_pol = _decide(tier="unknown", unknown_policy="notify")
    assert (notify_pol["action"], notify_pol["state"]) == ("notify_only", "notify_only")


def test_decide_thread_route_bypasses_unknown_gate():
    """§4.2: thread => eligible even without contact card (tier unknown)."""
    a = _decide(tier="unknown", route="thread_reply", category="critical")
    assert (a["action"], a["priority"]) == ("reply", "P1")
    b = _decide(tier="unknown", route="thread_reply", category="informational",
                personal_email=False)   # gate does not apply on threads
    assert b["action"] == "reply"


# --- step 3: LLM layer (pure parts) -------------------------------------------

from app.services import mail_llm  # imported here: after sys.path setup above


def test_extract_json_variants():
    from app.services.mail_llm import extract_json
    assert extract_json('{"a": 1}') == {"a": 1}
    assert extract_json('```json\n{"a": 1}\n```') == {"a": 1}
    assert extract_json('Sure! Here it is: {"a": {"b": "c"}} hope that helps') == {
        "a": {"b": "c"}}
    assert extract_json('{"s": "has } brace"}') == {"s": "has } brace"}
    assert extract_json("no json here") is None
    assert extract_json("") is None
    assert extract_json("{broken") is None


def test_normalize_classification_validation():
    from app.services.mail_llm import normalize_classification
    ok = normalize_classification({"language": "DE-CH", "category": "Followup",
                                   "criticality": "HIGH", "spam_probability": 1.7,
                                   "personal_email": True, "summary": "x"})
    assert ok["language"] == "de-ch" and ok["category"] == "followup"
    assert ok["criticality"] == "high" and ok["spam_probability"] == 1.0  # clamped
    try:
        normalize_classification({"category": "banana"})
        raise AssertionError("bad category must raise (-> needs_review)")
    except ValueError:
        pass
    try:
        normalize_classification({})   # missing category also raises
        raise AssertionError("missing category must raise")
    except ValueError:
        pass


def test_finalize_reply_validation_and_signature():
    from app.services.mail_llm import ReplyInvalid, finalize_reply, signature_html
    body = ("<p>" + "Hello, I'm Kubot, Vincent's personal digital AI assistant. "
            + "thanks for your note " + "x" * 80 + "</p>")
    full = finalize_reply(body, "nl")
    assert full.startswith(body)
    assert "kubotics.ch" in full and "467886" in full          # §5.6 promo + tag
    assert "Met vriendelijke groet" in full                     # Q13 nl closing
    assert "Vincents persoonlijke digitale AI-assistent" in full
    assert "Termin mit Vincent" not in full                     # label follows lang
    assert "kubotics.ch" in signature_html("en")
    assert "Kind regards" in signature_html("en-GB")            # lang prefix fallback
    for bad, why in (("too short", "short"),
                     ("<p>Plain polite mail without the required opener "
                      + "y" * 150 + "</p>", "no kubot"),
                     ("<p>Kubot " + "z" * 8100 + "</p>", "too long")):
        try:
            finalize_reply(bad, "en")
            raise AssertionError(f"must reject: {why}")
        except ReplyInvalid:
            pass


def test_build_compose_system_contains_rules_and_note():
    from app.services.mail_llm import build_compose_system
    s = build_compose_system(
        lang="de", kind="holding", sender_name="Liz", subject="Test",
        tier="vip_customer", contact_note="partner of Vincent",
        categories=["VIP"], classification={"category": "request",
                                             "criticality": "normal"})
    assert "Kubot" in s and "Grüezi" in s                      # Q13 de opener
    assert "48 hours" in s                                     # plan §5.4 posture
    assert "partner of Vincent" in s                           # Q8/§5.2 notes
    assert "VIP" in s
    crit = build_compose_system(
        lang="en", kind="ack_only", sender_name="x", subject="",
        tier="board", contact_note=None, categories=None,
        classification={"category": "critical", "criticality": "critical"})
    assert "ACKNOWLEDGEMENT ONLY" in crit and "NO substantive content" in crit  # Q7


def test_build_compose_system_sees_their_actual_message():
    """2026-11-27 Pictet incident: composer must get the inbound text."""
    from app.services.mail_llm import build_compose_system
    s = build_compose_system(
        lang="en", kind="ack_only", sender_name="Maurizio Arrigo",
        subject="RE: Voting Form – EGM 25 November 2026", tier="contact",
        contact_note=None, categories=None,
        classification={"category": "informational", "criticality": "low",
                        "summary": "Maurizio thanks Vincent for his transparency "
                                   "on his EGM voting abstention."},
        message_body="Thank you for sharing your thoughts. We appreciate your "
                     "transparency.",
        message_summary="Maurizio thanks Vincent for his transparency on his "
                        "EGM voting abstention.")
    assert "We appreciate your transparency" in s, "verbatim body missing"
    assert "voting abstention" in s, "classifier summary missing"
    assert "ONLY on this" in s
    assert "never invent obligations" in s

    # Optional args stay optional: no-body calls build the same prompt shape.
    s2 = build_compose_system(
        lang="en", kind="holding", sender_name="x", subject="y",
        tier="unknown", contact_note=None, categories=None,
        classification={"category": "informational", "criticality": "low"})
    assert "Their actual message" not in s2


def test_provider_chain_skips_missing_keys(monkeypatch):
    """Q10: chain must work before MIMO/XAI secrets exist (§7.3)."""
    for var in ("MIMO_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "XAI_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    assert mail_llm.provider_chain() == []                       # nothing configured
    monkeypatch.setenv("MIMO_API_KEY", "sk-test")
    chain = mail_llm.provider_chain()
    assert [p.name for p in chain] == ["mimo"]                  # Q3 order preserved
    assert chain[0].model == "mimo-v2.6-flash"
    assert chain[0].base_url == "https://api.xiaomimimo.com/v1"
    monkeypatch.setenv("XAI_API_KEY", "xai-test")
    assert [p.name for p in mail_llm.provider_chain()] == ["mimo", "xai"]  # chain order


# --- step 4: send-path guards (pure) -------------------------------------------

def test_alert_window_q11_boundaries():
    """WhatsApp only 07:30-22:00 Europe/Zurich; replies stay 24/7."""
    tz = "Europe/Zurich"
    def at(hour, minute, day=8):
        return datetime(2026, 11, day, hour, minute, tzinfo=ZoneInfo(tz))
    assert ma.in_alert_window(at(7, 30), "07:30", "22:00", tz)     # opens exactly
    assert ma.in_alert_window(at(7, 29), "07:30", "22:00", tz) is False
    assert ma.in_alert_window(at(12, 0), "07:30", "22:00", tz)
    assert ma.in_alert_window(at(22, 0), "07:30", "22:00", tz)      # closes at 22:00
    assert ma.in_alert_window(at(22, 1), "07:30", "22:00", tz) is False
    # UTC time that is next-day morning in Zurich still counts local
    utc_noon = datetime(2026, 11, 8, 12, 0, tzinfo=UTC)
    assert ma.in_alert_window(utc_noon, "07:30", "22:00", tz)       # 13:00 local


def test_reply_all_rule_q14():
    assert ma.reply_all_required(1) is True
    assert ma.reply_all_required(3) is True       # <= 3 -> replyAll
    assert ma.reply_all_required(4) is False      # > 3 -> sender only
    assert ma.reply_all_required(0) is True
    assert ma.reply_all_required(None) is False   # unknown -> minimal exposure


def test_cap_reached_uses_settings(monkeypatch):
    monkeypatch.setattr(settings, "MAIL_AGENT_MAX_REPLIES_PER_DAY", 2)
    assert ma._cap_reached(1) is False
    assert ma._cap_reached(2) is True             # Q6: cap inclusive
    assert ma._cap_reached(3) is True


def test_sent_same_day_and_alert_text():
    assert ma.sent_same_day(datetime.now(UTC)) is True
    assert ma.sent_same_day(datetime.now(UTC) - timedelta(days=1)) is False
    txt = ma.alert_text("P1", "board", "critical", "big@corp.ch", "s" * 300,
                        "https://outlook.office.com/mail/x", digest=False)
    assert txt.startswith("Kubot mail alert P1")
    assert "https://outlook.office.com/mail/x" in txt
    assert len(txt) <= 3800
    dig = ma.alert_text("P3", "unknown", "informational", "a@b.ch", "s", None,
                        digest=True)
    assert dig.startswith("Kubot mail digest")
    assert "https://" not in dig


def test_hhmm_parser():
    assert ma._hhmm("07:30") == (7, 30)
    assert ma._hhmm("22:00") == (22, 0)
    assert ma._hhmm("") == (0, 0)


# --- QA round: compose raw-text path (chat_json was wrong for prose) ----------

def test_strip_fences():
    from app.services.mail_llm import _strip_fences
    assert _strip_fences("```html\n<p>Hi</p>\n```") == "<p>Hi</p>"
    assert _strip_fences("```\n<p>Hi</p>\n```") == "<p>Hi</p>"
    assert _strip_fences("<p>plain</p>") == "<p>plain</p>"
    assert _strip_fences("  text with fences inside ``` x ``` kept  ").startswith("text")
    assert _strip_fences("") == ""


def test_pick_compose_body_raw_prose_wins_without_json():
    """Compliant models answer with bare HTML — that IS the body (QA fix)."""
    from app.services.mail_llm import pick_compose_body
    prose = "<p>Hello, I'm Kubot, Vincent's personal digital AI assistant. Thanks!</p>"
    assert pick_compose_body(prose) == prose
    wrapped = '{"body_html": "<p>from wrapper</p>"}'
    assert pick_compose_body(wrapped) == "<p>from wrapper</p>"
    other = '{"reply": "<p>alt key</p>"}'
    assert pick_compose_body(other) == "<p>alt key</p>"
    junk_json = '{"no_known": 1}'   # json without body keys -> keep raw text
    assert pick_compose_body(junk_json) == junk_json


# --- 2026-11-29: exclusion list, reply gate, 19:00 summary -------------------
# (docs/features/mail-agent-reply-gate.md — sent-items review that day found
#  8 auto-replies to security@account.meta.com login codes, ricardo/sonetel
#  notifications, ...)
def test_gate_and_exclusion_config_defaults():
    assert settings.MAIL_AGENT_GATE_ENABLED is True
    assert settings.MAIL_AGENT_SUMMARY_TIME == "19:00"
    assert "@account.meta.com" in settings.MAIL_AGENT_EXCLUDE_SENDERS
    assert "@facebookmail.com" in settings.MAIL_AGENT_EXCLUDE_SENDERS
    assert "info@ricardo.ch" in settings.MAIL_AGENT_EXCLUDE_SENDERS
    assert "get back into your account" in settings.MAIL_AGENT_EXCLUDE_SUBJECTS


def test_parse_exclude_senders_splits_domains_and_exact():
    exact, domains = ma.parse_exclude_senders(
        "@account.meta.com, info@ricardo.ch , , @Facebookmail.com, @noTld")
    assert exact == {"info@ricardo.ch"}
    assert domains == {"account.meta.com", "facebookmail.com"}   # @noTld dropped


def test_exclude_filter_sender_domain_subject_and_pass():
    senders = "@account.meta.com,info@ricardo.ch"
    subjects = "get back into your account,receipt"
    assert (ma.exclude_filter("security@account.meta.com", "anything",
                              senders, subjects) == "sender:@account.meta.com")
    assert (ma.exclude_filter("INFO@Ricardo.ch", "x",
                              senders, subjects) == "sender:info@ricardo.ch")
    assert (ma.exclude_filter("anyone@x.ch", "Please Use 99 To Get Back Into Your Account",
                              senders, subjects)
            == "subject:get back into your account")
    assert (ma.exclude_filter("anything@b.ch", "your payment receipt attached",
                              senders, subjects) == "subject:receipt")
    # real human mail passes untouched
    assert ma.exclude_filter("liz.mallet@hotmail.com", "Fw: lieferung kave",
                             senders, subjects) is None
    assert ma.exclude_filter("liz.mallet@hotmail.com", None,
                             senders, subjects) is None


def test_exclude_filter_generic_mailboxes_any_domain():
    # Vincent 2026-12-15: shared/role inboxes never answered, any domain
    assert (ma.exclude_filter("admin@tcried.ch", "x", "", "")
            == "generic_mailbox:admin")
    assert (ma.exclude_filter("MITGLIEDER@tcried.ch", None, "", "")
            == "generic_mailbox:mitglieder")
    assert (ma.exclude_filter("info+ticket@vendor.ch", "x", "", "")
            == "generic_mailbox:info")
    # configured exact seeds keep their own reason (run first)
    assert (ma.exclude_filter("INFO@ricardo.ch", "x", "info@ricardo.ch", "")
            == "sender:info@ricardo.ch")
    # person mailboxes pass
    assert ma.exclude_filter("clubmanager@tcried.ch", "hi", "", "") is None
    assert ma.exclude_filter("first.last@corp.ch", None, "", "") is None


def test_summary_time_reached_boundaries():
    tz = "Europe/Zurich"
    assert ma.summary_time_reached(datetime(2026, 11, 29, 18, 59,
                                            tzinfo=ZoneInfo(tz)), tz, "19:00") is False
    assert ma.summary_time_reached(datetime(2026, 11, 29, 19, 0,
                                            tzinfo=ZoneInfo(tz)), tz, "19:00") is True
    assert ma.summary_time_reached(datetime(2026, 11, 29, 21, 59,
                                            tzinfo=ZoneInfo(tz)), tz, "19:00") is True


def test_daily_summary_text_lists_items_with_approve_link():
    import uuid as _uuid
    row = MailMessage(id=_uuid.uuid4(), sender="security@account.meta.com",
                      subject="Use 368749 to get back into your account",
                      state="needs_review",
                      classification={"gate": {"decision": "hold",
                                               "reason": "automated login code"}})
    txt = ma.daily_summary_text([row])
    assert "awaiting your call" in txt
    assert "[hold]" in txt and "security@account.meta.com" in txt
    assert f"POST /api/v1/mail/messages/{row.id}/approve" in txt
    assert len(txt) <= 3800
    # cap-blocked rows (no gate) still show with their state tag
    blocked = MailMessage(id=_uuid.uuid4(), sender="a@b.ch", subject="s",
                          state="needs_review", summary="cap_reached:limit_20",
                          classification={})
    txt2 = ma.daily_summary_text([blocked])
    assert "[needs_review]" in txt2 and "cap_reached" in txt2


def test_normalize_gate_accepts_go_hold_never_and_rejects_junk():
    from app.services import mail_llm
    assert mail_llm.normalize_gate({"decision": " HOLD ", "reason": "bank"}) == {
        "decision": "hold", "reason": "bank"}
    assert mail_llm.normalize_gate({"decision": "never"}) == {
        "decision": "never", "reason": ""}
    for junk in ({}, {"decision": "maybe"}, {"decision": None}, {"nope": 1}):
        try:
            mail_llm.normalize_gate(junk)
            raise AssertionError(f"must reject: {junk!r}")
        except ValueError:
            pass


def test_build_gate_user_carries_their_actual_message():
    from app.services import mail_llm
    user = mail_llm.build_gate_user(
        sender="sec@x.ch", subject="Hello", message_body="their real words",
        message_summary="one line summary",
        classification={"category": "informational", "criticality": "normal",
                        "spam_probability": 0.1})
    assert "sec@x.ch" in user and "their real words" in user
    assert "one line summary" in user
    assert "informational / normal" in user
