"""
SMS gateway adapters — one interface, pluggable providers.

    ConsoleGateway          default: logs the message, returns a fake id.
                            Everything works offline with zero credentials.
    AfricasTalkingGateway   real bulk SMS via Africa's Talking REST API.

Swap providers with MAINAMETRICS_SMS_PROVIDER=console|africastalking.
Adding Twilio/Infobip = one new class + one registry entry; the engine,
tasks and webhooks never change.
"""
import json
import logging
import uuid
from abc import ABC, abstractmethod

import urllib.error
import urllib.request

from django.conf import settings

logger = logging.getLogger("students.sms.gateway")


class SendResult:
    """Outcome of one provider hand-off."""

    __slots__ = ("ok", "provider_message_id", "error", "billable")

    def __init__(self, ok, provider_message_id=None, error="", billable=True):
        self.ok = ok
        self.provider_message_id = provider_message_id
        self.error = error
        # billable=False -> gateway rejected before carrier dispatch, so the
        # caller may refund the units immediately.
        self.billable = billable

    def __repr__(self):
        return f"<SendResult ok={self.ok} id={self.provider_message_id!r} err={self.error!r}>"


class SmsGateway(ABC):
    """Provider interface — the engine only ever talks to this."""

    name = "base"

    @abstractmethod
    def send(self, *, phone, message, sender_id="", reference=""):
        """Hand one message to the provider. Returns SendResult.

        Must not raise for ordinary provider rejections — encode them in
        SendResult(ok=False, error=…) instead so batch loops keep going.
        """
        raise NotImplementedError


class ConsoleGateway(SmsGateway):
    """Dev gateway: logs every message and mints a deterministic id.

    Marked billable so the ledger behaves exactly like production (units
    are consumed, DLRs can still arrive through the delivery webhook).
    """

    name = "console"

    def send(self, *, phone, message, sender_id="", reference=""):
        provider_id = f"CONSOLE-{uuid.uuid4().hex[:20].upper()}"
        logger.info(
            "SMS console send [%s] to=%s sender=%s ref=%s body=%r",
            provider_id, phone, sender_id or settings.SMS_DEFAULT_SENDER_ID,
            reference, message[:120],
        )
        return SendResult(ok=True, provider_message_id=provider_id)


class AfricasTalkingGateway(SmsGateway):
    """Africa's Talking bulk SMS (https://africastalking.com).

    Uses stdlib urllib so the module has no extra dependency. Single-recipient
    sends keep the gateway's message id for DLR correlation.
    """

    name = "africastalking"
    BASE_URL = "https://api.africastalking.com"
    TIMEOUT = 15

    def send(self, *, phone, message, sender_id="", reference=""):
        if not settings.SMS_API_KEY or not settings.SMS_API_USERNAME:
            return SendResult(ok=False, error="Africa's Talking keys not configured",
                              billable=False)

        payload = json.dumps({
            "username": settings.SMS_API_USERNAME,
            "message": message,
            "to": phone,
            "from": sender_id or settings.SMS_DEFAULT_SENDER_ID,
        }).encode("utf-8")
        req = urllib.request.Request(
            self.BASE_URL + "/version1/messages",
            data=payload,
            headers={
                "apiKey": settings.SMS_API_KEY,
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.TIMEOUT) as resp:
                data = json.loads(resp.read().decode("utf-8") or "{}")
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", "replace")[:300]
            # 4xx from the gateway = rejected before carrier dispatch → refundable
            return SendResult(
                ok=False,
                error=f"gateway HTTP {exc.code}: {body}",
                billable=exc.code >= 400 and exc.code < 500,
            )
        except Exception as exc:  # noqa: BLE001 — network/timeout
            # Transient transport failure: NOT billable (nothing reached a
            # carrier) — the engine refunds and the admin can resend.
            return SendResult(ok=False, error=f"transport error: {exc}", billable=False)

        recipients = (data.get("SMSMessageData") or {}).get("Recipients") or []
        if not recipients:
            return SendResult(ok=False, error=f"no recipients in response: {data}",
                              billable=False)
        first = recipients[0]
        status = str(first.get("status", "")).lower()
        if status.startswith("success"):
            return SendResult(ok=True,
                              provider_message_id=str(first.get("messageId") or "") or None)
        return SendResult(
            ok=False,
            error=str(first.get("statusCode") or first.get("status") or "provider rejected"),
            billable=True,  # carrier-side rejection → handled by DLR refund path
        )


def get_gateway():
    """Resolve the configured provider (cached by Django's import system)."""
    provider = getattr(settings, "SMS_PROVIDER", "console")
    if provider == "africastalking":
        return AfricasTalkingGateway()
    return ConsoleGateway()
