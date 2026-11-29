"""WhatsApp delivery-status logging (2026-11-29).

Vincent reported an OpenViking confirmation WhatsApp that never arrived while
every Graph send logged 200 + wamid. The webhook silently dropped Meta's
`statuses` array, so delivered vs failed was unknowable. These tests pin the
new helper: shape-defensive, info for sent/delivered/read, warning with Meta
error codes for failures, and it must never raise. No network, no DB.
"""

import logging

import app.api.whatsapp as w


def _payload(statuses):
    return {
        "entry": [
            {"changes": [{"value": {"statuses": statuses}}]}
        ]
    }


def test_delivered_logs_info(caplog):
    with caplog.at_level(logging.INFO, logger="app.api.whatsapp"):
        w._log_status_updates(_payload([
            {"id": "wamid.ABC", "status": "delivered", "timestamp": "1764400000"},
        ]))
    assert "delivered" in caplog.text
    assert "wamid.ABC" in caplog.text
    assert "FAILED" not in caplog.text


def test_failed_logs_warning_with_meta_error(caplog):
    with caplog.at_level(logging.INFO, logger="app.api.whatsapp"):
        w._log_status_updates(_payload([
            {"id": "wamid.XYZ", "status": "failed", "timestamp": "1764400001",
             "errors": [{"code": 131047,
                         "title": "Message failed to send because the "
                                  "customer service window has expired.",
                         "message": "...", "error_data": {}}]},
        ]))
    assert "FAILED" in caplog.text
    assert "131047" in caplog.text
    assert any(r.levelno == logging.WARNING for r in caplog.records)


def test_garbage_payloads_never_raise():
    for bad in (None, [], "x", {}, {"entry": None}, {"entry": [None]},
                {"entry": [{"changes": "no"}]},
                {"entry": [{"changes": [{"value": {"statuses": "no"}}]}]}):
        w._log_status_updates(bad)


def test_inbound_message_payload_logs_nothing(caplog):
    payload = {"entry": [{"changes": [{"value": {
        "contacts": [{"profile": {"name": "Vin"}}],
        "messages": [{"from": "41797481975", "id": "wamid.IN",
                      "type": "text", "text": {"body": "hi"}}],
    }}]}]}
    with caplog.at_level(logging.INFO, logger="app.api.whatsapp"):
        w._log_status_updates(payload)
    assert "status" not in caplog.text
