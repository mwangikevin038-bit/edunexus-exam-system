"""
Wallet + dispatch engine — the ONLY code that mutates balances.

Invariants enforced here (never in views/tasks):

1. Every balance mutation runs inside ``transaction.atomic()`` with the
   wallet row locked (``SELECT … FOR UPDATE``) — concurrent callbacks and
   concurrent sends serialise on the row, so ``balance`` can never go
   negative and ``balance_before → balance_after`` always chains.
2. Ledger rows are append-only; state transitions (PENDING → COMPLETED)
   only ever happen under the same lock.
3. Idempotency keys: ``payment_reference`` for money in, ``DLR-<log id>``
   for refunds, ``provider_message_id`` for delivery reports. Replayed
   webhooks are no-ops.
4. Opted-out parents are logged (SKIPPED_OPT_OUT) with 0 units — never
   billed, never handed to the gateway.
"""
import logging
import uuid
from dataclasses import dataclass, field
from decimal import Decimal

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from ..models import (
    School,
    SmsCampaign,
    SmsLog,
    SmsOptOut,
    SmsTransaction,
    SmsWallet,
    Student,
)
from .audience import (
    active_opted_out,
    build_audience,
    cost_preview,
    normalize_phone,
    record_opt_out,
    render_message,
)
from .encoding import analyze
from .gateway import get_gateway

logger = logging.getLogger("students.sms.engine")


class InsufficientBalance(Exception):
    """Raised when a send costs more than the wallet holds."""

    def __init__(self, required, balance):
        self.required = required
        self.balance = balance
        super().__init__(
            f"Insufficient SMS balance: need {required} units, have {balance}."
        )


class AudienceEmpty(Exception):
    """Raised when a target audience resolves to zero deliverable parents."""


class InvalidPhone(Exception):
    """Raised when a single-SMS destination cannot be normalized."""


@dataclass
class SendOutcome:
    """Result of dispatching a campaign from the API."""
    campaign: object
    cost: dict = field(default_factory=dict)
    balance_after: int = 0


# ── reference generators (unique idempotency keys) ────────────────────────

def _money_ref(prefix):
    return f"{prefix}{uuid.uuid4().hex[:10].upper()}"


def purchase_ref():
    """Purchase references must survive Daraja's 12-char AccountReference
    truncation — keep them short and unique."""
    return "SMS" + uuid.uuid4().hex[:9].upper()


# ── wallet helpers ────────────────────────────────────────────────────────

def ensure_wallet(school):
    """Fetch-or-create the tenant wallet (works with or without request
    context — always uses the non-tenant-scoped manager)."""
    wallet, _ = SmsWallet.all_objects.get_or_create(school=school)
    return wallet


def wallet_balance(school):
    wallet = SmsWallet.all_objects.filter(school=school).first()
    return wallet.balance if wallet is not None else 0


def _locked_wallet(school):
    """MUST be called inside transaction.atomic() — locks the wallet row."""
    wallet = (
        SmsWallet.all_objects.select_for_update()
        .filter(school=school).first()
    )
    if wallet is None:
        # Two first-time writers race on the unique(school) constraint —
        # one wins, the loser falls through to a fresh read.
        try:
            wallet = SmsWallet.all_objects.create(school=school)
        except Exception:  # noqa: BLE001 — IntegrityError on the unique key
            wallet = SmsWallet.all_objects.select_for_update().get(school=school)
    return wallet


def _arm_low_balance_alert(wallet):
    """Crossing below the threshold arms the one-shot alert; a top-up
    (complete_purchase) re-arms it."""
    if wallet.balance <= wallet.low_balance_threshold and not wallet.low_balance_alert_sent:
        wallet.low_balance_alert_sent = True
        return True
    return False


# ── money IN (purchases) ──────────────────────────────────────────────────

def create_pending_purchase(school, *, units, amount, currency="KES",
                            method, initiated_by=None, description="",
                            phone=""):
    """Create the PENDING ledger row the payment webhook will complete.

    ``units``/``amount`` are passed explicitly so both package purchases and
    custom-unit top-ups flow through the same ACID path.
    """
    units = int(units)
    if units <= 0:
        raise ValueError("Purchase must credit at least 1 unit")
    ensure_wallet(school)
    with transaction.atomic():
        wallet = _locked_wallet(school)
        return SmsTransaction.all_objects.create(
            school=school,
            type="CREDIT",
            units=units,
            balance_before=wallet.balance,
            balance_after=wallet.balance,
            amount_paid=amount,
            currency=currency,
            payment_method=method,
            payment_reference=purchase_ref(),
            status="PENDING",
            description=description or f"Top-up — {units} SMS units",
            initiated_by=initiated_by,
            phone_number=phone or "",
        )


def complete_purchase(reference, *, receipt="", amount=None):
    """Credit a wallet for a confirmed payment. Idempotent: replaying the
    same callback returns the already-completed row without double-crediting.

    This is the ACID heart of the payment webhook — the wallet row is
    locked for the whole read-modify-write.
    """
    with transaction.atomic():
        tx = (
            SmsTransaction.all_objects.select_for_update()
            .filter(payment_reference=reference).first()
        )
        if tx is None:
            raise ValueError(f"Unknown payment reference {reference!r}")
        if tx.status == "COMPLETED":
            return tx  # replayed webhook — no double credit
        if tx.type != "CREDIT":
            raise ValueError(f"Reference {reference!r} is not a purchase")

        wallet = _locked_wallet(tx.school)
        before = wallet.balance
        after = before + tx.units
        wallet.balance = after
        wallet.low_balance_alert_sent = False  # top-up re-arms low alert
        wallet.save(update_fields=["balance", "low_balance_alert_sent", "updated_at"])

        tx.balance_before = before
        tx.balance_after = after
        tx.status = "COMPLETED"
        if receipt:
            tx.provider_reference = receipt
        if amount is not None:
            try:
                tx.amount_paid = Decimal(str(amount))
            except Exception:  # noqa: BLE001 — keep original amount
                pass
        tx.save(update_fields=[
            "balance_before", "balance_after", "status",
            "provider_reference", "amount_paid",
        ])
        logger.info(
            "SMS purchase completed: school=%s ref=%s +%d units (%s -> %s)",
            tx.school_id, reference, tx.units, before, after,
        )
        return tx


def fail_purchase(reference, reason=""):
    """Mark a PENDING purchase FAILED (payment cancelled / expired)."""
    with transaction.atomic():
        tx = (
            SmsTransaction.all_objects.select_for_update()
            .filter(payment_reference=reference, status="PENDING").first()
        )
        if tx is None:
            return None
        tx.status = "FAILED"
        if reason:
            tx.description = f"{tx.description} — {reason}"[:255]
        tx.save(update_fields=["status", "description"])
        return tx


# ── money OUT (debits & refunds) ──────────────────────────────────────────

def debit_wallet(school, units, *, description, initiated_by=None,
                 method="SYSTEM", reference=None):
    """Atomically consume ``units``. Raises InsufficientBalance (rolling
    back any campaign rows created in the same transaction)."""
    units = int(units)
    if units <= 0:
        raise ValueError("Debit must be positive")
    with transaction.atomic():
        wallet = _locked_wallet(school)
        if wallet.balance < units:
            raise InsufficientBalance(required=units, balance=wallet.balance)
        before = wallet.balance
        after = before - units
        wallet.balance = after
        _arm_low_balance_alert(wallet)
        wallet.save(update_fields=[
            "balance", "low_balance_alert_sent", "updated_at",
        ])
        return SmsTransaction.all_objects.create(
            school=school,
            type="DEBIT",
            units=units,
            balance_before=before,
            balance_after=after,
            payment_method=method,
            payment_reference=reference or _money_ref("SMSB"),
            status="COMPLETED",
            description=description,
            initiated_by=initiated_by,
        )


def refund_wallet(school, units, *, description, reference):
    """Give units back (gateway rejected before carrier dispatch).

    Idempotent on ``reference`` — a replayed DLR can never refund twice.
    Returns the ledger row (existing one on replay).
    """
    units = int(units)
    if units <= 0:
        return None
    with transaction.atomic():
        existing = SmsTransaction.all_objects.filter(
            payment_reference=reference,
        ).first()
        if existing is not None:
            return existing
        wallet = _locked_wallet(school)
        before = wallet.balance
        after = before + units
        wallet.balance = after
        wallet.save(update_fields=["balance", "updated_at"])
        return SmsTransaction.all_objects.create(
            school=school,
            type="REFUND",
            units=units,
            balance_before=before,
            balance_after=after,
            payment_method="SYSTEM",
            payment_reference=reference,
            status="COMPLETED",
            description=description,
        )


# ── campaign dispatch ─────────────────────────────────────────────────────

def enqueue_dispatch(campaign_id, school_id):
    """Hand the batch to Celery; fall back to inline processing when the
    broker is unreachable (dev/test) so a send is never silently lost."""
    from ..tasks import dispatch_sms_campaign

    try:
        dispatch_sms_campaign.delay(campaign_id, school_id)
    except Exception as exc:  # noqa: BLE001 — broker down
        logger.warning(
            "celery unavailable (%s) — dispatching campaign %s inline",
            exc, campaign_id,
        )
        dispatch_campaign(campaign_id, school_id)


def send_campaign(school, *, title, category, body, criteria,
                  initiated_by=None, scheduled_at=None):
    """Pre-flight → debit → campaign + logs → enqueue. One transaction.

    Opted-out parents become SKIPPED_OPT_OUT logs at 0 units (visible in
    the campaign, never billed). Invalid numbers are only counted.
    """
    wallet = ensure_wallet(school)
    audience = build_audience(school, criteria, body)
    if not audience.billable and not audience.opted_out:
        raise AudienceEmpty("No recipients matched this audience.")

    cost = cost_preview(audience, wallet.balance)
    if cost["total_units"] and not cost["sufficient_balance"]:
        raise InsufficientBalance(cost["total_units"], wallet.balance)

    with transaction.atomic():
        if cost["total_units"]:
            debit_wallet(
                school, cost["total_units"],
                description=f"Campaign debit — {title}",
                initiated_by=initiated_by,
            )
        campaign = SmsCampaign.all_objects.create(
            school=school,
            sent_by=initiated_by,
            title=title,
            category=category,
            message_template=body,
            target_criteria=criteria,
            total_targeted=audience.breakdown["total_selected"],
            skipped_unsubscribed=audience.breakdown["skipped_unsubscribed"],
            skipped_invalid=audience.breakdown["skipped_invalid"],
            total_queued=len(audience.billable),
            total_units_deducted=cost["total_units"],
            status="SCHEDULED" if scheduled_at else "PROCESSING",
            scheduled_at=scheduled_at,
            dispatched_at=timezone.now() if not scheduled_at else None,
        )

        now = timezone.now()
        logs = []
        for recipient, msg in zip(audience.billable, audience.rendered):
            logs.append(SmsLog(
                school=school,
                campaign=campaign,
                parent_id=recipient.guardian_id,
                student_id=recipient.student_id,
                teacher_id=recipient.teacher_id,
                phone_number=recipient.phone,
                recipient_name=(
                    recipient.student_name
                    or recipient.guardian_name
                    or recipient.teacher_name
                ),
                message_body=msg,
                units_used=analyze(msg)["units"],
                delivery_status="QUEUED",
                sent_by=campaign.sent_by,
            ))
        for recipient in audience.opted_out:
            logs.append(SmsLog(
                school=school,
                campaign=campaign,
                parent_id=recipient.guardian_id,
                student_id=recipient.student_id,
                teacher_id=recipient.teacher_id,
                phone_number=recipient.phone,
                recipient_name=(
                    recipient.student_name
                    or recipient.guardian_name
                    or recipient.teacher_name
                ),
                message_body=render_message(body, recipient.variables),
                units_used=0,
                delivery_status="SKIPPED_OPT_OUT",
                sent_by=campaign.sent_by,
            ))
        if logs:
            SmsLog.all_objects.bulk_create(logs, batch_size=500)

        if not scheduled_at:
            transaction.on_commit(
                lambda: enqueue_dispatch(campaign.pk, school.pk)
            )

    balance_after = wallet_balance(school)
    logger.info(
        "SMS campaign created: school=%s id=%s queued=%d skipped_optout=%d "
        "skipped_invalid=%d units=%d balance=%d",
        school.pk, campaign.pk, len(audience.billable),
        audience.breakdown["skipped_unsubscribed"],
        audience.breakdown["skipped_invalid"],
        cost["total_units"], balance_after,
    )
    return SendOutcome(campaign=campaign, cost=cost, balance_after=balance_after)


def dispatch_campaign(campaign_id, school_id):
    """Worker body: ship QUEUED logs in chunks.

    Claim protocol: rows are flipped QUEUED → SENT *under* ``FOR UPDATE
    SKIP LOCKED`` before the network call, so a re-entrant dispatch (the
    self-healing nudge racing a revived worker) can never double-send or
    double-bill. A crashed worker may leave an un-sent row marked SENT —
    bounded loss, never duplicated spend.
    """
    from django.conf import settings

    # School is a plain models.Model (no all_objects — that manager lives on
    # the abstract SchoolScopedModel), so the default manager is correct here.
    school = School.objects.filter(pk=school_id).first()
    if school is None:
        return {"status": "error", "message": "school not found"}

    campaign = (
        SmsCampaign.all_objects.filter(pk=campaign_id, school=school).first()
    )
    if campaign is None:
        return {"status": "error", "message": "campaign not found"}
    if campaign.status in ("CANCELLED", "FAILED"):
        return {"status": campaign.status.lower(), "processed": 0}

    gateway = get_gateway()
    sender = ensure_wallet(school).effective_sender_id
    chunk = max(1, int(getattr(settings, "SMS_CHUNK_SIZE", 100)))
    processed = sent = failed = 0

    while True:
        with transaction.atomic():
            batch = list(
                SmsLog.all_objects.select_for_update(skip_locked=True)
                .filter(campaign=campaign, delivery_status="QUEUED")
                .order_by("id")[:chunk]
            )
            if not batch:
                break
            claimed_at = timezone.now()
            for log in batch:
                log.delivery_status = "SENT"
                log.sent_at = claimed_at
            SmsLog.all_objects.bulk_update(batch, ["delivery_status", "sent_at"])

        for log in batch:
            result = gateway.send(
                phone=log.phone_number,
                message=log.message_body,
                sender_id=sender,
                reference=f"{campaign_id}:{log.pk}",
            )
            if result.ok:
                updates = {"provider_message_id": result.provider_message_id}
                # Console gateway stands in for the carrier: acknowledge
                # instantly so dev/demo campaigns show a real delivery rate.
                if gateway.name == "console":
                    updates["delivery_status"] = "DELIVERED"
                    updates["delivered_at"] = timezone.now()
                SmsLog.all_objects.filter(pk=log.pk).update(**updates)
                sent += 1
            else:
                _fail_log(school, log, result.error, refund=result.billable)
                failed += 1
            processed += 1

    remaining = SmsLog.all_objects.filter(
        campaign=campaign, delivery_status="QUEUED",
    ).exists()
    if not remaining:
        SmsCampaign.all_objects.filter(pk=campaign.pk).update(
            status="COMPLETED", updated_at=timezone.now(),
        )
    return {
        "status": "completed" if not remaining else "processing",
        "processed": processed, "sent": sent, "failed": failed,
    }


def _fail_log(school, log, reason, *, refund):
    """Terminal failure + optional automatic refund (pre-dispatch reject)."""
    SmsLog.all_objects.filter(pk=log.pk, delivery_status="SENT").update(
        delivery_status="FAILED",
        failure_reason=(reason or "provider rejected")[:255],
    )
    if refund and log.units_used and log.refunded_at is None:
        refund_wallet(
            school, log.units_used,
            description=f"Auto-refund — failed SMS to {log.phone_number}",
            reference=f"DLR-{log.pk}",
        )
        SmsLog.all_objects.filter(pk=log.pk).update(refunded_at=timezone.now())


def run_due_schedules(school):
    """Fire scheduled campaigns whose time has come.

    This deployment has no celery-beat, so the scheduler is lazy: the hub
    page and campaign list call this on load. Safe to call often — the
    status flip is atomic and dispatch is idempotent.
    """
    now = timezone.now()
    due = list(
        SmsCampaign.all_objects.filter(
            school=school, status="SCHEDULED", scheduled_at__lte=now,
        ).values_list("pk", flat=True)
    )
    for pk in due:
        with transaction.atomic():
            flipped = SmsCampaign.all_objects.filter(
                pk=pk, status="SCHEDULED",
            ).update(status="PROCESSING", dispatched_at=now)
            if flipped:
                transaction.on_commit(
                    lambda pk=pk: enqueue_dispatch(pk, school.pk)
                )
    return due


def nudge_stuck_campaigns(school, stale_seconds=60):
    """Re-dispatch PROCESSING campaigns that stopped making progress.

    Guards against a broker message that was acknowledged but never run
    (worker restart). Dispatch only claims QUEUED rows, so a re-run is a
    no-op for anything already shipped.
    """
    cutoff = timezone.now() - timezone.timedelta(seconds=stale_seconds)
    stuck = list(
        SmsCampaign.all_objects.filter(
            school=school, status="PROCESSING",
            updated_at__lt=cutoff,
        ).values_list("pk", flat=True)
    )
    nudged = []
    for pk in stuck:
        if SmsLog.all_objects.filter(
            campaign_id=pk, delivery_status="QUEUED",
        ).exists():
            SmsCampaign.all_objects.filter(pk=pk).update(dispatched_at=timezone.now())
            enqueue_dispatch(pk, school.pk)
            nudged.append(pk)
    return nudged


# ── resend / cancel ───────────────────────────────────────────────────────

def resend_log(school, log, *, initiated_by=None):
    """Re-queue one failed/undelivered message for delivery.

    Billing rule: a resend is a fresh gateway hand-off, so it debits units
    again (InsufficientBalance when the wallet cannot cover it). Rows that
    were never billed (opt-out skips, 0 units) cannot be resent.
    """
    units = int(log.units_used or 0)
    if units <= 0:
        # Skipped/billed-at-zero rows (opt-out) must never be resent.
        raise ValueError("This message was not billed and cannot be resent.")

    with transaction.atomic():
        locked = SmsLog.all_objects.select_for_update().get(pk=log.pk)
        if locked.delivery_status not in ("FAILED", "UNDELIVERED"):
            raise ValueError("Only failed messages can be resent.")
        if locked.school_id != school.pk:
            raise ValueError("Cross-tenant resend blocked.")

        if units:
            debit_wallet(
                school, units,
                description=f"Resend — failed SMS to {locked.phone_number}",
                initiated_by=initiated_by,
            )
        # Reset to a clean QUEUED state; keep original failure history in
        # failure_reason until the new attempt overwrites it.
        locked.delivery_status = "QUEUED"
        locked.provider_message_id = None
        locked.failure_reason = ""
        locked.refunded_at = None
        locked.sent_at = None
        locked.delivered_at = None
        locked.save(update_fields=[
            "delivery_status", "provider_message_id", "failure_reason",
            "refunded_at", "sent_at", "delivered_at",
        ])

    if locked.campaign_id:
        enqueue_dispatch(locked.campaign_id, school.pk)
    else:
        _ship_single(school, locked)
    return {"units_charged": units}


def cancel_campaign(school, campaign):
    """Cancel a scheduled/processing campaign and refund unsent units.

    Only QUEUED rows are refunded (they never reached the gateway).
    SENT/DELIVERED/FAILED rows keep their spend; SKIPPED_OPT_OUT rows were
    billed at zero. Idempotent via the CANCEL-<pk> refund reference.
    """
    from django.db.models import Sum

    with transaction.atomic():
        locked = (
            SmsCampaign.all_objects.select_for_update()
            .filter(pk=campaign.pk, school=school).first()
        )
        if locked is None:
            raise ValueError("Campaign not found.")
        if locked.status in ("COMPLETED", "CANCELLED"):
            raise ValueError(f"Campaign already {locked.status.lower()}.")

        unsent = (
            SmsLog.all_objects.filter(
                campaign=locked, delivery_status="QUEUED",
            ).aggregate(total=Sum("units_used"))["total"] or 0
        )
        SmsLog.all_objects.filter(
            campaign=locked, delivery_status="QUEUED",
        ).delete()
        locked.status = "CANCELLED"
        locked.save(update_fields=["status", "updated_at"])

        refunded = 0
        if unsent:
            refund_wallet(
                school, unsent,
                description=f"Cancel refund — {locked.title}",
                reference=f"CANCEL-{locked.pk}",
            )
            refunded = unsent
    logger.info(
        "SMS campaign cancelled: school=%s id=%s refunded=%d",
        school.pk, locked.pk, refunded,
    )
    return {"refunded": refunded}


# ── single transactional SMS (attendance / discipline / sickbay / …) ──────
def send_single(school, phone, message, *, category="GENERAL",
                student=None, parent=None, initiated_by=None, title="Quick SMS"):
    """Reusable one-parent SMS used by every other module.

    Returns dict with status in {'sent','skipped_opt_out'} and the log row.
    """
    normalized = normalize_phone(phone)
    if normalized is None:
        raise InvalidPhone(f"Cannot normalize phone {phone!r}")

    body = render_message(message, _single_variables(school, student, parent))
    units = analyze(body)["units"]
    who = (
        (student.name if student is not None else "")
        or (parent.name if parent is not None else "")
    )

    if normalized in active_opted_out(school, [normalized]):
        log = SmsLog.all_objects.create(
            school=school, parent=parent, student=student,
            phone_number=normalized, recipient_name=who,
            message_body=body,
            units_used=0, delivery_status="SKIPPED_OPT_OUT",
            failure_reason="Parent has unsubscribed (STOP)",
            sent_by=initiated_by,
        )
        return {"status": "skipped_opt_out", "log": log, "units": 0}

    with transaction.atomic():
        if units:
            debit_wallet(
                school, units,
                description=f"Quick SMS — {title}",
                initiated_by=initiated_by, method="SYSTEM",
            )
        log = SmsLog.all_objects.create(
            school=school, parent=parent, student=student,
            phone_number=normalized, recipient_name=who,
            message_body=body,
            units_used=units, delivery_status="QUEUED",
            sent_by=initiated_by,
        )

    _ship_single(school, log)
    return {"status": "sent", "log": log, "units": units}


def _single_variables(school, student, parent):
    from .audience import _variables  # shared render context
    return _variables(school, student, parent, {})


def _ship_single(school, log):
    """Send one queued log immediately (no worker round-trip)."""
    gateway = get_gateway()
    sender = ensure_wallet(school).effective_sender_id
    result = gateway.send(
        phone=log.phone_number, message=log.message_body,
        sender_id=sender, reference=f"single:{log.pk}",
    )
    if result.ok:
        updates = {"provider_message_id": result.provider_message_id}
        if gateway.name == "console":
            updates["delivery_status"] = "DELIVERED"
            updates["delivered_at"] = timezone.now()
        SmsLog.all_objects.filter(pk=log.pk).update(**updates)
    else:
        _fail_log(school, log, result.error, refund=result.billable)


# ── delivery reports (DLR) ────────────────────────────────────────────────

_DLR_MAP = {
    "DELIVERED": "DELIVERED",
    "DELIVERY_CONFIRMED": "DELIVERED",
    "SUCCESS": "DELIVERED",
    "FAILED": "FAILED",
    "REJECTED": "FAILED",
    "BOUNCED": "FAILED",
    "UNDELIVERED": "UNDELIVERED",
    "EXPIRED": "UNDELIVERED",
}


def handle_delivery(payload):
    """Apply a provider DLR to its log (idempotent on provider_message_id).

    FAILED = rejected at the gateway/carrier before a real delivery
    attempt → units are refunded automatically. UNDELIVERED = accepted but
    never arrived (handset off, invalid at carrier) → no refund, matches
    the spec's pre-dispatch refund rule.
    """
    provider_id = str(
        payload.get("provider_message_id") or payload.get("message_id") or ""
    ).strip()
    if not provider_id:
        return {"ok": False, "error": "provider_message_id required"}

    status_raw = str(payload.get("status") or "").strip().upper()
    status = _DLR_MAP.get(status_raw)
    if status is None:
        return {"ok": False, "error": f"unknown status {status_raw!r}"}
    reason = str(payload.get("failure_reason") or payload.get("error") or "")

    with transaction.atomic():
        log = (
            SmsLog.all_objects.select_for_update()
            .filter(provider_message_id=provider_id).first()
        )
        if log is None:
            return {"ok": False, "error": "unknown provider_message_id"}
        if log.delivery_status in ("DELIVERED", "FAILED", "UNDELIVERED"):
            return {"ok": True, "duplicate": True, "status": log.delivery_status}

        now = timezone.now()
        updates = {"delivery_status": status}
        if status == "DELIVERED":
            updates["delivered_at"] = now
        else:
            updates["failure_reason"] = (reason or status)[:255]
        SmsLog.all_objects.filter(pk=log.pk).update(**updates)

        refunded = False
        if status == "FAILED" and log.units_used and log.refunded_at is None:
            refund_wallet(
                log.school, log.units_used,
                description=f"Auto-refund — gateway rejected SMS to {log.phone_number}",
                reference=f"DLR-{log.pk}",
            )
            SmsLog.all_objects.filter(pk=log.pk).update(refunded_at=now)
            refunded = True
        return {"ok": True, "status": status, "refunded": refunded}


# ── inbound (STOP / START) ────────────────────────────────────────────────

STOP_KEYWORDS = {"STOP", "UNSUBSCRIBE", "OPTOUT", "OPT OUT", "CANCEL", "STOPALL"}
START_KEYWORDS = {"START", "SUBSCRIBE", "UNSTOP", "UNSUBSCRIBE_BACK", "YES"}


def _normalize_keywords(text):
    return " ".join(str(text or "").upper().replace(",", " ").split())


def is_stop_request(text):
    normalized = _normalize_keywords(text)
    if not normalized:
        return False
    return normalized in STOP_KEYWORDS or normalized.startswith(
        ("STOP ", "UNSUBSCRIBE", "OPT OUT", "OPTOUT")
    )


def is_start_request(text):
    """Parent changed their mind → reactivate (mirrors STOP handling)."""
    normalized = _normalize_keywords(text)
    if not normalized or is_stop_request(text):
        return False
    return normalized in START_KEYWORDS or normalized.startswith(
        ("START ", "SUBSCRIBE ")
    )


def handle_inbound(school, phone, text):
    """Two-way opt-out / opt-in from an inbound gateway webhook.

    ``school`` may be ``None`` (no prior traffic for this number) — the
    STOP is then recorded as a GLOBAL opt-out that suppresses every tenant.

    Returns ``(action, obj)`` where action is one of
    ``'stop' | 'start' | 'none'``.
    """
    normalized = normalize_phone(phone)
    if normalized is None:
        return "none", None
    if is_stop_request(text):
        opt_out = record_opt_out(
            school, normalized, reason="USER_STOP_KEYWORD",
        )
        logger.info("SMS STOP received: school=%s phone=%s", school and school.pk, normalized)
        return "stop", opt_out
    if is_start_request(text):
        resub = _record_resubscribe(school, normalized)
        logger.info("SMS START received: school=%s phone=%s", school and school.pk, normalized)
        return "start", resub
    return "none", None


def _record_resubscribe(school, phone):
    """Reactivate a previously suppressed number (idempotent)."""
    from django.utils import timezone

    existing = (
        SmsOptOut.all_objects.filter(phone_number=phone, resubscribed_at__isnull=True)
        .filter(Q(school=school) | Q(school__isnull=True))
        .order_by("-opted_out_at")
        .first()
    )
    if existing is None:
        return None
    existing.resubscribed_at = timezone.now()
    existing.save(update_fields=["resubscribed_at"])
    return existing


__all__ = [
    "InsufficientBalance", "AudienceEmpty", "InvalidPhone", "SendOutcome",
    "ensure_wallet", "wallet_balance",
    "create_pending_purchase", "complete_purchase", "fail_purchase",
    "debit_wallet", "refund_wallet",
    "send_campaign", "dispatch_campaign", "enqueue_dispatch",
    "run_due_schedules", "nudge_stuck_campaigns",
    "send_single", "resend_log", "cancel_campaign",
    "handle_delivery", "handle_inbound",
    "is_stop_request", "is_start_request",
]
