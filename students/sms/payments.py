"""
Payment adapters for SMS bundle purchases — one interface, pluggable
gateways so Paystack/Flutterwave can sit alongside M-Pesa Daraja.

    MockPaymentAdapter       default offline provider: mints a reference and
                            reports success immediately — the full ledger
                            path (PENDING -> COMPLETED + credit) still runs.
    MpesaStkAdapter         Safaricom Daraja STK Push (Express checkout).

Select with MAINAMETRICS_PAYMENT_PROVIDER=auto|mpesa|mock  ('auto' picks mpesa
only when consumer credentials exist, otherwise mock).
"""
import base64
import datetime
import json
import logging
import urllib.error
import urllib.parse
import urllib.request
import uuid
from abc import ABC, abstractmethod

from django.conf import settings

logger = logging.getLogger("students.sms.payments")


class PaymentAdapter(ABC):
    """Provider interface used by the purchase API + payment webhook."""

    name = "base"
    #: True when the buyer must approve on their phone (real STK push).
    requires_push = False

    @abstractmethod
    def initiate(self, *, phone, amount, reference, description=""):
        """Start a checkout. Returns dict:
        reference     our idempotency key (echoed back by the webhook)
        checkout_id   provider's correlation id (STK CheckoutRequestID)
        message       operator-facing status text
        """
        raise NotImplementedError

    def query_status(self, checkout_id, reference):
        """Optional server-side reconciliation for delayed callbacks.

        Returns 'PENDING' | 'COMPLETED' | 'FAILED' (or None when the
        provider has no query API).
        """
        return None

    def parse_callback(self, payload):
        """Normalize a provider callback to
        {reference, receipt, amount, success, raw} or None when unparseable.
        """
        return None


def _http_json(url, *, data=None, headers=None, timeout=20, method=None):
    body = None
    if data is not None:
        body = json.dumps(data).encode("utf-8")
    req = urllib.request.Request(
        url, data=body, headers=headers or {}, method=method or ("POST" if body else "GET"),
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", "replace")
    return json.loads(raw) if raw else {}


class MockPaymentAdapter(PaymentAdapter):
    """Offline provider — instant approval, no network calls."""

    name = "mock"
    requires_push = False

    def initiate(self, *, phone, amount, reference, description=""):
        return {
            "reference": reference,
            "checkout_id": f"MOCK-{uuid.uuid4().hex[:16].upper()}",
            "message": "Test payment approved instantly (mock gateway).",
        }

    def query_status(self, checkout_id, reference):
        """Mock gateway approves instantly — the status poll sees COMPLETED
        (the frontend's first poll is delayed ~1.5s so the animated
        'waiting for PIN' state is still visible in dev/demo)."""
        return "COMPLETED"

    def parse_callback(self, payload):
        ref = str(payload.get("reference") or payload.get("AccountReference") or "")
        if not ref:
            return None
        return {
            "reference": ref,
            "receipt": str(payload.get("receipt") or f"MOCK{uuid.uuid4().hex[:8].upper()}"),
            "amount": payload.get("amount"),
            "success": bool(payload.get("success", True)),
            "raw": payload,
        }


class MpesaStkAdapter(PaymentAdapter):
    """Safaricom Daraja STK Push (CustomerPayBillOnline)."""

    name = "mpesa"
    requires_push = True

    @property
    def base_url(self):
        if str(getattr(settings, "MPESA_ENV", "sandbox")).lower() == "production":
            return "https://api.safaricom.co.ke"
        return "https://sandbox.safaricom.co.ke"

    # ── auth ────────────────────────────────────────────────────────────
    def _token(self):
        cred = base64.b64encode(
            f"{settings.MPESA_CONSUMER_KEY}:{settings.MPESA_CONSUMER_SECRET}".encode()
        ).decode()
        data = _http_json(
            self.base_url + "/oauth/v1/generate?grant_type=client_credentials",
            headers={"Authorization": f"Basic {cred}", "Accept": "application/json"},
        )
        return data.get("access_token") or ""

    @staticmethod
    def _timestamp():
        # Nairobi is UTC+3 — Daraja validates the timestamp against EAT.
        return (datetime.datetime.now(datetime.timezone.utc)
                + datetime.timedelta(hours=3)).strftime("%Y%m%d%H%M%S")

    def _password(self, timestamp):
        raw = f"{settings.MPESA_SHORTCODE}{settings.MPESA_PASSKEY}{timestamp}"
        return base64.b64encode(raw.encode()).decode()

    def _callback_url(self):
        return (settings.MPESA_CALLBACK_URL
                or f"{settings.SITE_URL}/api/webhooks/payments/sms")

    # ── initiation ──────────────────────────────────────────────────────
    def initiate(self, *, phone, amount, reference, description=""):
        if not (settings.MPESA_CONSUMER_KEY and settings.MPESA_SHORTCODE
                and settings.MPESA_PASSKEY):
            raise RuntimeError("M-Pesa credentials not configured")

        phone = str(phone)
        if phone.startswith("+"):
            phone = phone[1:]
        timestamp = self._timestamp()
        amount_int = max(1, int(round(float(amount))))

        payload = {
            "BusinessShortCode": settings.MPESA_SHORTCODE,
            "Password": self._password(timestamp),
            "Timestamp": timestamp,
            "TransactionType": "CustomerPayBillOnline",
            "Amount": amount_int,
            "PartyA": phone,
            "PartyB": settings.MPESA_SHORTCODE,
            "PhoneNumber": phone,
            "CallBackURL": self._callback_url(),
            # Daraja truncates AccountReference to 12 chars — keep the
            # idempotency key short enough to survive the round trip.
            "AccountReference": reference[:12],
            "TransactionDesc": (description or "SMS units")[:30],
        }
        token = self._token()
        data = _http_json(
            self.base_url + "/mpesa/stkpush/v1/processrequest",
            data=payload,
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            },
        )
        if str(data.get("ResponseCode")) != "0":
            raise RuntimeError(data.get("ResponseDescription")
                               or data.get("errorMessage") or "STK push rejected")
        return {
            "reference": reference,
            "checkout_id": data.get("CheckoutRequestID") or "",
            "message": data.get("CustomerMessage") or "STK push sent.",
        }

    # ── reconciliation ──────────────────────────────────────────────────
    def query_status(self, checkout_id, reference):
        try:
            timestamp = self._timestamp()
            token = self._token()
            data = _http_json(
                self.base_url + "/mpesa/stkpushquery/v1/query",
                data={
                    "BusinessShortCode": settings.MPESA_SHORTCODE,
                    "Password": self._password(timestamp),
                    "Timestamp": timestamp,
                    "CheckoutRequestID": checkout_id,
                },
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "application/json",
                },
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("stk query failed ref=%s: %s", reference, exc)
            return None
        code = str(data.get("ResultCode", ""))
        if code == "0":
            return "COMPLETED"
        if code in ("1032", "1037", "1001", "1019"):  # cancelled / timeout / …
            return "FAILED"
        if code:
            return "FAILED"
        return "PENDING"

    def parse_callback(self, payload):
        cb = (payload.get("Body") or {}).get("stkCallback") or payload
        if "CheckoutRequestID" not in cb and "AccountReference" not in cb:
            return None
        result_code = cb.get("ResultCode", cb.get("ResultCode"))
        items = ((cb.get("CallbackMetadata") or {}).get("Item")) or []
        values = {i.get("Name"): i.get("Value") for i in items if isinstance(i, dict)}
        reference = str(values.get("AccountReference")
                        or cb.get("AccountReference") or "")
        return {
            "reference": reference,
            "receipt": str(values.get("MpesaReceiptNumber") or ""),
            "amount": values.get("Amount"),
            "success": str(result_code) == "0",
            "checkout_id": cb.get("CheckoutRequestID") or "",
            "raw": payload,
        }


def get_payment_adapter():
    """Resolve the configured payment provider."""
    choice = str(getattr(settings, "PAYMENT_PROVIDER", "auto")).lower()
    if choice == "mock":
        return MockPaymentAdapter()
    if choice == "mpesa":
        return MpesaStkAdapter()
    # auto: real Daraja only when credentials exist, else mock
    if (settings.MPESA_CONSUMER_KEY and settings.MPESA_CONSUMER_SECRET
            and settings.MPESA_SHORTCODE and settings.MPESA_PASSKEY):
        return MpesaStkAdapter()
    return MockPaymentAdapter()
