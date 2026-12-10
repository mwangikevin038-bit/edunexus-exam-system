"""
Webhooks — payment callbacks, delivery reports, two-way STOP/START.

All three are anonymous (no session) and csrf-exempt by nature: the caller
is a payment gateway / SMS provider, not a browser. Tenant scoping never
relies on request context here — the school is always resolved from the
payload's idempotency key (payment_reference / provider_message_id) or from
the phone number's last traffic.

Security:
  * Optional shared-secret check via ``X-SMS-Webhook-Secret`` header
    (``MAINAMETRICS_SMS_WEBHOOK_SECRET``) — enforced whenever it is configured.
  * Idempotency: replaying any webhook is a no-op (unique keys + row locks
    inside the engine).
"""
import hmac
import json
import logging

from django.conf import settings
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from ..models import School, SmsLog, SmsTransaction
from ..sms.engine import (
    complete_purchase,
    ensure_wallet,
    fail_purchase,
    handle_delivery,
    handle_inbound,
)
from ..sms.gateway import get_gateway
from ..sms.phone import normalize_phone

logger = logging.getLogger("students.sms.webhooks")


def _secret_ok(request):
    """Constant-time check of the shared webhook secret (when configured)."""
    expected = (getattr(settings, "SMS_WEBHOOK_SECRET", "") or "").strip()
    if not expected:
        return True  # verification disabled (dev / zero-config mode)
    provided = request.META.get("HTTP_X_SMS_WEBHOOK_SECRET", "")
    return hmac.compare_digest(str(provided), expected)


def _payload(request):
    try:
        return json.loads(request.body.decode("utf-8") or "{}")
    except (ValueError, UnicodeDecodeError):
        return None


def _denied():
    return JsonResponse({"status": "error", "error": "Invalid webhook secret."}, status=403)


@csrf_exempt
@require_POST
def webhook_payment(request):
    """POST /api/webhooks/payments/sms — gateway checkout callback.

    Verifies the payload, joins on payment_reference (idempotent) and
    credits the wallet inside the engine's locked ACID transaction.
    """
    if not _secret_ok(request):
        return _denied()
    payload = _payload(request)
    if payload is None:
        return JsonResponse({"status": "error", "error": "Invalid JSON."}, status=400)

    from ..sms.payments import get_payment_adapter

    parsed = get_payment_adapter().parse_callback(payload)
    if not parsed or not parsed.get("reference"):
        logger.warning("payment webhook: unparseable payload keys=%s",
                       list(payload.keys()))
        return JsonResponse({"status": "error", "error": "Unparseable callback."},
                            status=400)

    reference = str(parsed["reference"])
    exists = SmsTransaction.all_objects.filter(
        payment_reference=reference,
    ).exists()
    if not exists:
        # Unknown reference — acknowledge so the gateway stops retrying,
        # but never credit anything.
        logger.warning("payment webhook: unknown reference %s", reference)
        return JsonResponse({"status": "ignored"})

    if parsed.get("success", True):
        tx = complete_purchase(
            reference,
            receipt=str(parsed.get("receipt") or ""),
            amount=parsed.get("amount"),
        )
        return JsonResponse({
            "status": "completed",
            "reference": reference,
            "units": tx.units,
            "balance": tx.balance_after,
        })
    tx = fail_purchase(reference, "payment failed at gateway")
    return JsonResponse({"status": "failed", "reference": reference})


@csrf_exempt
@require_POST
def webhook_delivery(request):
    """POST /api/webhooks/sms/delivery — provider delivery report (DLR).

    FAILED (pre-dispatch rejection) auto-refunds the units; the engine
    deduplicates on provider_message_id so replays are free.
    """
    if not _secret_ok(request):
        return _denied()
    payload = _payload(request)
    if payload is None:
        return JsonResponse({"status": "error", "error": "Invalid JSON."}, status=400)

    result = handle_delivery(payload)
    if not result.get("ok"):
        status = 404 if "unknown" in str(result.get("error", "")) else 400
        return JsonResponse({"status": "error", **result}, status=status)
    return JsonResponse({"status": "ok", **result})


@csrf_exempt
@require_POST
def webhook_incoming(request):
    """POST /api/webhooks/sms/incoming — two-way STOP / START.

    The school is resolved from the phone number's most recent traffic so
    a parent's STOP only suppresses messages from schools that actually
    texted them (with no traffic at all the STOP becomes GLOBAL).
    """
    if not _secret_ok(request):
        return _denied()
    payload = _payload(request)
    if payload is None:
        return JsonResponse({"status": "error", "error": "Invalid JSON."}, status=400)

    phone = normalize_phone(
        payload.get("phone") or payload.get("from") or payload.get("sender")
    )
    text = str(payload.get("text") or payload.get("message") or "")
    if phone is None:
        return JsonResponse({"status": "error", "error": "Unknown phone number."},
                            status=400)

    school = None
    school_id = payload.get("school_id")
    if school_id is not None:
        school = School.objects.filter(pk=school_id).first()
    if school is None:
        last_log = (
            SmsLog.all_objects.filter(phone_number=phone)
            .order_by("-created_at").first()
        )
        if last_log is not None:
            school = last_log.school

    action, receipt = handle_inbound(school, phone, text)
    if action == "none":
        return JsonResponse({"status": "ignored"})

    # Courtesy confirmation (STOP only) — sent once, from the school's own
    # sender ID, and never billed: compliance traffic is free.
    courtesy_sent = False
    if action == "stop" and school is not None and receipt is not None:
        try:
            wallet = ensure_wallet(school)
            confirmation = (
                f"You have been unsubscribed from {school.name} messages. "
                "Reply START to resubscribe."
            )
            result = get_gateway().send(
                phone=phone,
                message=confirmation,
                sender_id=wallet.effective_sender_id,
                reference=f"courtesy:{receipt.pk}",
            )
            SmsLog.all_objects.create(
                school=school,
                phone_number=phone,
                recipient_name=(
                    receipt.parent.name if receipt.parent_id and receipt.parent
                    else ""
                ),
                message_body=confirmation,
                units_used=0,  # compliance messages are never billed
                provider_message_id=result.provider_message_id,
                delivery_status="SENT" if result.ok else "FAILED",
                failure_reason="" if result.ok else (result.error or "")[:255],
            )
            courtesy_sent = result.ok
        except Exception:  # noqa: BLE001 — courtesy must never break the webhook
            logger.exception("courtesy confirmation failed phone=%s", phone)

    return JsonResponse({
        "status": action,
        "phone": phone,
        "school_id": school.pk if school is not None else None,
        "courtesy_sent": courtesy_sent,
    })
