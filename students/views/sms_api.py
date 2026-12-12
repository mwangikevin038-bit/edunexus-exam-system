"""
SMS & Parent Communications — JSON API.

Every endpoint is tenant-explicit: the school is resolved from the session
(``get_request_school``) and passed as an argument into the service layer,
so no query can ever leak across schools.

Endpoints (all under /api/sms/…):

    GET    wallet                      balance + live analytics + usage chart
    GET    packages                    pricing tiers + custom-unit rate
    POST   purchase                    start an STK push / mock checkout
    GET    purchase/status             poll a checkout until it settles
    GET    transactions                filterable ledger (audit trail)
    GET    transactions/<id>/receipt   printable receipt payload
    POST   preview                     pre-flight audience + cost audit
    POST   send                        ACID debit + campaign + enqueue
    GET    campaigns                   campaigns with live progress
    POST   campaigns/<id>/cancel       cancel + refund unsent units
    GET    logs                        searchable delivery logs
    POST   logs/<id>/resend            re-queue one failed message
    GET/POST templates                 list / create reusable templates
    PUT/DELETE templates/<id>          edit / delete own templates
    GET/POST opt-outs                  view / manually suppress numbers
    DELETE opt-outs/<id>               re-subscribe (resumable audit row)
    PATCH  settings                    low-balance threshold / Sender ID
    POST   fees                        upsert student fee balances
    GET    exams                       exam identities for results blasts
    POST   quick                       single transactional parent SMS
"""
import functools
import json
import logging
import uuid
from decimal import Decimal, InvalidOperation

from django.db.models import Count, Q, Sum
from django.http import JsonResponse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.views.decorators.http import (
    require_GET,
    require_http_methods,
    require_POST,
)

from .constants import ORDERED_LEVELS

from ..models import (
    ExamSummary,
    Grade,
    Guardian,
    Mark,
    SmsCampaign,
    SmsLog,
    SmsOptOut,
    SmsPackage,
    SmsTemplate,
    SmsTransaction,
    Student,
    StudentFeeBalance,
    Stream,
)
from ..security import get_request_school
from ..security.ratelimit import is_rate_limited
from ..sms.audience import KNOWN_VARIABLES, build_audience, cost_preview, record_opt_out
from ..sms.encoding import analyze
from ..sms.engine import (
    AudienceEmpty,
    InsufficientBalance,
    InvalidPhone,
    cancel_campaign,
    complete_purchase,
    create_pending_purchase,
    ensure_wallet,
    fail_purchase,
    nudge_stuck_campaigns,
    resend_log,
    run_due_schedules,
    send_campaign,
    send_single,
    wallet_balance,
)
from ..sms.payments import get_payment_adapter
from ..sms.phone import display_phone, normalize_phone

logger = logging.getLogger("students.sms.api")

# ── decorators & helpers ──────────────────────────────────────────────────


def _sms_api(view_func):
    """Auth + RBAC + tenant guard for every JSON endpoint.

    Returns JSON (never an HTML login redirect) so the fetch layer can
    react, and injects the resolved school as the 2nd positional arg.
    """

    @functools.wraps(view_func)
    def wrapper(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return JsonResponse(
                {"status": "error", "error": "Login required.",
                 "login_url": "/login/"},
                status=401,
            )
        from ..security.roles import user_has_main_school_admin_override

        if not user_has_main_school_admin_override(request.user):
            return JsonResponse(
                {"status": "error", "error": "School admin access required."},
                status=403,
            )
        school = get_request_school(request)
        if not school:
            return JsonResponse(
                {"status": "error", "error": "School context required."},
                status=403,
            )
        return view_func(request, school, *args, **kwargs)

    return wrapper


def _json_body(request):
    try:
        return json.loads(request.body.decode("utf-8") or "{}")
    except (ValueError, UnicodeDecodeError):
        return None


def _rate_limited(request, group, max_requests, window=60):
    if is_rate_limited(request, group, max_requests, window):
        return JsonResponse(
            {"status": "error",
             "error": "Too many requests. Please wait and try again."},
            status=429,
        )
    return None


def _err(message, status=400, **extra):
    payload = {"status": "error", "error": message}
    payload.update(extra)
    return JsonResponse(payload, status=status)


def _page(request, default_size=20, max_size=100):
    try:
        page = max(1, int(request.GET.get("page", 1)))
    except (TypeError, ValueError):
        page = 1
    try:
        size = min(max_size, max(1, int(request.GET.get("page_size", default_size))))
    except (TypeError, ValueError):
        size = default_size
    return page, size


# ── shared row serializers ────────────────────────────────────────────────


def wallet_payload(school):
    """Wallet state + live analytics for the hero card and KPI grid."""
    from django.db.models import Q as _Q

    wallet = ensure_wallet(school)
    now = timezone.now()
    today = timezone.localdate()
    month_start = today.replace(day=1)
    d30 = now - timezone.timedelta(days=30)

    logs = SmsLog.all_objects.filter(school=school)
    sent_today = logs.filter(sent_at__date=today).count()
    sent_month = logs.filter(sent_at__date__gte=month_start).count()

    terminal = logs.filter(
        sent_at__gte=d30,
        delivery_status__in=("DELIVERED", "FAILED", "UNDELIVERED"),
    )
    delivered_30 = terminal.filter(delivery_status="DELIVERED").count()
    terminal_total = terminal.count()
    delivery_rate = (
        round(100 * delivered_30 / terminal_total, 1)
        if terminal_total else None
    )

    opted_out = SmsOptOut.all_objects.filter(
        resubscribed_at__isnull=True,
    ).filter(_Q(school=school) | _Q(school__isnull=True)).count()

    campaigns = SmsCampaign.all_objects.filter(school=school)
    scheduled = campaigns.filter(status="SCHEDULED").count()
    processing = campaigns.filter(status="PROCESSING").count()

    # Usage by the four chart buckets (Academics / Finance / General / Emergency)
    raw = (
        campaigns.filter(created_at__gte=d30)
        .values("category")
        .annotate(units=Sum("total_units_deducted"), blasts=Count("id"))
    )
    buckets = {
        "Academics": ["EXAM_RESULTS", "ATTENDANCE"],
        "Finance": ["FEE_REMINDER"],
        "General": ["EVENTS", "GENERAL"],
        "Emergency": ["EMERGENCY"],
    }
    by_category = {bucket: 0 for bucket in buckets}
    for row in raw:
        for bucket, cats in buckets.items():
            if row["category"] in cats:
                by_category[bucket] += int(row["units"] or 0)
                break

    adapter = get_payment_adapter()
    return {
        "balance": wallet.balance,
        "low_balance_threshold": wallet.low_balance_threshold,
        "is_low": wallet.is_low,
        "low_balance_alert_sent": wallet.low_balance_alert_sent,
        "sender_id": wallet.sender_id,
        "sender_id_status": wallet.sender_id_status,
        "effective_sender_id": wallet.effective_sender_id,
        "updated_at": wallet.updated_at.isoformat() if wallet.updated_at else None,
        "stats": {
            "sent_today": sent_today,
            "sent_month": sent_month,
            "delivered_30d": delivered_30,
            "delivery_rate": delivery_rate,
            "opted_out": opted_out,
            "scheduled": scheduled,
            "processing": processing,
        },
        "usage_by_category": [
            {"category": name, "units": units}
            for name, units in by_category.items()
        ],
        "provider": adapter.name,
    }


def tx_row(tx):
    return {
        "id": tx.pk,
        "type": tx.type,
        "units": tx.units,
        "signed_units": tx.signed_units,
        "balance_before": tx.balance_before,
        "balance_after": tx.balance_after,
        "amount_paid": str(tx.amount_paid) if tx.amount_paid is not None else None,
        "currency": tx.currency,
        "payment_method": tx.payment_method,
        "payment_reference": tx.payment_reference,
        "provider_reference": tx.provider_reference,
        "phone_number": tx.phone_number,
        "status": tx.status,
        "description": tx.description,
        "created_at": tx.created_at.isoformat(),
        "initiated_by": tx.initiated_by.get_full_name() or tx.initiated_by.username
        if tx.initiated_by_id else None,
    }


def campaign_row(campaign):
    return {
        "id": campaign.pk,
        "title": campaign.title,
        "category": campaign.category,
        "status": campaign.status,
        "total_targeted": campaign.total_targeted,
        "skipped_unsubscribed": campaign.skipped_unsubscribed,
        "skipped_invalid": campaign.skipped_invalid,
        "total_queued": campaign.total_queued,
        "total_units_deducted": campaign.total_units_deducted,
        "scheduled_at": campaign.scheduled_at.isoformat()
        if campaign.scheduled_at else None,
        "created_at": campaign.created_at.isoformat(),
        "sent_by": campaign.sent_by.get_full_name() or campaign.sent_by.username
        if campaign.sent_by_id else None,
        "progress": campaign.progress,
    }


def log_row(log):
    return {
        "id": log.pk,
        "campaign_id": log.campaign_id,
        "campaign_title": log.campaign.title if log.campaign_id else None,
        "phone_number": log.phone_number,
        "phone_display": display_phone(log.phone_number),
        "recipient_name": log.recipient_name,
        "student_name": log.student.name if log.student_id else "",
        "admission_no": log.student.admission_no if log.student_id else "",
        "parent_name": log.parent.name if log.parent_id else "",
        "teacher_name": (
            log.teacher.get_full_title() if log.teacher_id else ""
        ),
        "message_body": log.message_body,
        "units_used": log.units_used,
        "provider_message_id": log.provider_message_id or "",
        "delivery_status": log.delivery_status,
        "failure_reason": log.failure_reason,
        "refunded": log.refunded_at is not None,
        "sent_at": log.sent_at.isoformat() if log.sent_at else None,
        "delivered_at": log.delivered_at.isoformat() if log.delivered_at else None,
        "created_at": log.created_at.isoformat(),
        "sent_by": (
            log.sent_by.get_full_name() or log.sent_by.username
            if log.sent_by_id else None
        ),
    }


def template_row(template):
    return {
        "id": template.pk,
        "title": template.title,
        "category": template.category,
        "body": template.body,
        "is_system": template.school_id is None,
        "created_at": template.created_at.isoformat(),
    }


def _template_rows(school):
    templates = (
        SmsTemplate.all_objects.filter(
            Q(school=school) | Q(school__isnull=True)
        ).order_by("category", "title")
    )
    return [template_row(t) for t in templates]


def _exam_options(school, grade=""):
    """Distinct exam identities available for a results blast.

    Without ``grade``: the published ExamSummary snapshots. With ``grade``:
    the cohort's REAL history — every exam it has marks for, unioned with
    any snapshot — so a stale or purged snapshot can never hide the exams
    a grade has actually sat (the wizard must list all of them).
    """
    def _row(name, term, year, section, students):
        return {
            "exam_name": name,
            "term": term,
            "year": year,
            "school_section": section,
            "students": students,
        }

    if not grade:
        rows = (
            ExamSummary.all_objects.filter(school=school)
            .values("exam_name", "term", "year", "school_section")
            .annotate(students=Count("id", distinct=True))
            .order_by("-year", "-term")
        )
        return [
            _row(r["exam_name"], r["term"], r["year"],
                 r["school_section"], r["students"])
            for r in rows
        ]

    merged = {}
    # every exam the grade has marks for — the authoritative history
    for r in (
        Mark.all_objects.filter(school=school, class_name=grade)
        .values("exam_type", "term", "year", "school_section")
        .annotate(students=Count("student_id", distinct=True))
    ):
        if not r["exam_type"]:
            continue
        merged[(r["term"], r["year"], r["exam_type"])] = _row(
            r["exam_type"], r["term"], r["year"],
            r["school_section"], r["students"],
        )

    # published snapshots fill in anything the mark ledger no longer shows
    for r in (
        ExamSummary.all_objects.filter(school=school, class_name=grade)
        .values("exam_name", "term", "year", "school_section")
        .annotate(students=Count("id", distinct=True))
    ):
        merged.setdefault(
            (r["term"], r["year"], r["exam_name"]),
            _row(r["exam_name"], r["term"], r["year"],
                 r["school_section"], r["students"]),
        )

    # newest term first, exactly the snapshot-only ordering
    return sorted(merged.values(),
                  key=lambda e: (e["year"], e["term"]), reverse=True)


def _ensure_exam_summaries(school, criteria):
    """Lazily (re)build the results snapshot when it is missing.

    Marks can exist for an exam whose ExamSummary rows were never built (or
    were purged) — previewing or sending such an exam must rebuild the
    snapshot first, or the audience would resolve to nobody. The task is
    idempotent, so a rebuild only ever happens when there is nothing yet.
    """
    if not criteria or criteria.get("type") != "EXAM_RESULTS":
        return
    exam = criteria.get("exam") or {}
    grade = exam.get("class_name") or ""
    name = exam.get("exam_name") or ""
    term = exam.get("term") or ""
    if not grade or not name or not term:
        return
    try:
        year = int(exam.get("year"))
    except (TypeError, ValueError):
        return
    if ExamSummary.all_objects.filter(
        school=school, class_name=grade, exam_name=name,
        term=term, year=year,
    ).exists():
        return
    section = exam.get("school_section") or (
        Grade.all_objects.filter(school=school, name=grade)
        .values_list("school_section", flat=True).first() or "JSS"
    )
    try:
        from ..tasks import populate_exam_summaries
        populate_exam_summaries(
            school_id=school.pk, grade=grade, year=year, term=term,
            exam_name=name, school_section=section,
        )
    except Exception:  # noqa: BLE001 — a rebuild failure must never 500;
        # the audience below reports honestly if nothing could be resolved
        logger.warning(
            "exam summary rebuild failed school=%s grade=%s exam=%s",
            school.pk, grade, name, exc_info=True,
        )


# ── wallet / billing ──────────────────────────────────────────────────────


@_sms_api
@require_GET
def api_sms_wallet(request, school):
    """Live balance + analytics; also fires lazy schedule maintenance."""
    run_due_schedules(school)
    nudge_stuck_campaigns(school)
    return JsonResponse(wallet_payload(school))


@_sms_api
@require_GET
def api_sms_packages(request, school):
    packages = [p for p in SmsPackage.objects.filter(is_active=True)]
    rates = [p.price_per_unit for p in packages if p.price_per_unit]
    custom_rate = min(rates) if rates else Decimal("1.00")
    rows = [
        {
            "id": p.pk,
            "name": p.name,
            "units": p.units,
            "bonus": p.bonus_units,
            "total": p.total_units,
            "price": str(p.price),
            "currency": p.currency,
            "price_per_unit": str(p.price_per_unit) if p.price_per_unit else None,
            "order": p.order,
        }
        for p in packages
    ]
    return JsonResponse(
        {"packages": rows, "custom_rate": str(custom_rate),
         "provider": get_payment_adapter().name},
    )


@_sms_api
@require_POST
def api_sms_purchase(request, school):
    """Start a checkout: creates the PENDING ledger row, then hands off to
    the payment adapter (mock or M-Pesa Daraja STK push)."""
    limited = _rate_limited(request, "sms_purchase", 10, 60)
    if limited:
        return limited
    data = _json_body(request)
    if data is None:
        return _err("Invalid JSON body.")

    adapter = get_payment_adapter()
    phone = normalize_phone(data.get("phone"))
    if phone is None:
        return _err("Enter a valid Kenyan phone number, e.g. 0712345678.")

    # ── resolve units + amount (package or custom) ──
    package = None
    if data.get("package_id"):
        package = SmsPackage.objects.filter(
            pk=data.get("package_id"), is_active=True,
        ).first()
        if package is None:
            return _err("That package is no longer available.", status=404)
        units, amount = package.total_units, package.price
        description = f"Top-up — {package.name}"
    else:
        try:
            units = int(data.get("custom_units") or 0)
        except (TypeError, ValueError):
            return _err("custom_units must be a whole number.")
        if units < 1 or units > 500_000:
            return _err("Choose between 1 and 500,000 SMS units.")
        rates = [
            p.price_per_unit
            for p in SmsPackage.objects.filter(is_active=True)
            if p.price_per_unit
        ]
        rate = min(rates) if rates else Decimal("1.00")
        try:
            amount = (Decimal(units) * rate).quantize(Decimal("0.01"))
        except (InvalidOperation, ValueError):
            return _err("Could not price that quantity.")
        description = f"Top-up — {units} SMS units (custom)"

    method = "MPESA_STK" if adapter.name == "mpesa" else "SYSTEM"

    tx = create_pending_purchase(
        school, units=units, amount=amount, method=method,
        initiated_by=request.user, description=description, phone=phone,
    )

    try:
        result = adapter.initiate(
            phone=phone, amount=amount,
            reference=tx.payment_reference, description=description,
        )
    except Exception as exc:  # noqa: BLE001 — adapter/network failure
        logger.warning("purchase initiate failed ref=%s: %s",
                       tx.payment_reference, exc)
        fail_purchase(tx.payment_reference, str(exc)[:120])
        return _err(f"Could not start the payment: {exc}", status=502)

    # Persist the provider's correlation id for status polling / webhook join.
    tx.provider_reference = str(result.get("checkout_id") or "")
    tx.save(update_fields=["provider_reference"])

    return JsonResponse({
        "reference": tx.payment_reference,
        "checkout_id": result.get("checkout_id") or "",
        "message": result.get("message") or "Payment started.",
        "units": units,
        "amount": str(amount),
        "currency": tx.currency,
        "provider": adapter.name,
        "requires_push": adapter.requires_push,
        "phone": phone,
    })


@_sms_api
@require_GET
def api_sms_purchase_status(request, school):
    """Poll a checkout. Idempotent — a webhook that settled it first wins."""
    reference = request.GET.get("reference", "").strip()
    if not reference:
        return _err("reference is required.")
    tx = (
        SmsTransaction.all_objects.filter(
            school=school, payment_reference=reference,
        ).first()
    )
    if tx is None:
        return _err("Unknown payment reference.", status=404)

    adapter = get_payment_adapter()
    if tx.status == "PENDING":
        state = adapter.query_status(tx.provider_reference, reference)
        if state == "COMPLETED":
            receipt = (
                f"MOCK{uuid.uuid4().hex[:8].upper()}"
                if adapter.name == "mock" else ""
            )
            tx = complete_purchase(reference, receipt=receipt)
        elif state == "FAILED":
            tx = fail_purchase(reference, "payment failed or cancelled")

    return JsonResponse({
        "reference": reference,
        "status": tx.status,
        "units": tx.units,
        "amount": str(tx.amount_paid) if tx.amount_paid is not None else None,
        "balance": wallet_balance(school),
    })


@_sms_api
@require_GET
def api_sms_transactions(request, school):
    """Filterable immutable ledger: balance_before → balance_after audit."""
    rows = SmsTransaction.all_objects.filter(school=school)
    tx_type = request.GET.get("type", "").strip()
    if tx_type in ("CREDIT", "DEBIT", "REFUND"):
        rows = rows.filter(type=tx_type)
    status = request.GET.get("status", "").strip()
    if status in ("PENDING", "COMPLETED", "FAILED"):
        rows = rows.filter(status=status)
    query = request.GET.get("q", "").strip()
    if query:
        rows = rows.filter(
            Q(payment_reference__icontains=query)
            | Q(provider_reference__icontains=query)
            | Q(description__icontains=query)
        )
    total = rows.count()
    page, size = _page(request, default_size=15)
    start = (page - 1) * size
    return JsonResponse({
        "rows": [tx_row(t) for t in rows[start:start + size]],
        "total": total,
        "page": page,
        "pages": max(1, (total + size - 1) // size),
        "balance": wallet_balance(school),
    })


@_sms_api
@require_GET
def api_sms_receipt(request, school, tx_id):
    """Receipt payload for the printable/PDF receipt view."""
    tx = SmsTransaction.all_objects.filter(school=school, pk=tx_id).first()
    if tx is None:
        return _err("Transaction not found.", status=404)
    return JsonResponse({
        "receipt_no": f"RC-{tx.pk:06d}",
        "school_name": school.name,
        "type": tx.type,
        "units": tx.units,
        "amount_paid": str(tx.amount_paid) if tx.amount_paid is not None else None,
        "currency": tx.currency,
        "payment_method": tx.payment_method,
        "payment_reference": tx.payment_reference,
        "provider_reference": tx.provider_reference,
        "status": tx.status,
        "description": tx.description,
        "balance_before": tx.balance_before,
        "balance_after": tx.balance_after,
        "created_at": tx.created_at.isoformat(),
        "initiated_by": tx.initiated_by.get_full_name() or tx.initiated_by.username
        if tx.initiated_by_id else "System",
    })


# ── compose: preview / send ───────────────────────────────────────────────


@_sms_api
@require_POST
def api_sms_preview(request, school):
    """Pre-flight audit: exact breakdown + rendered samples + cost."""
    limited = _rate_limited(request, "sms_preview", 60, 60)
    if limited:
        return limited
    data = _json_body(request)
    if data is None:
        return _err("Invalid JSON body.")
    body = str(data.get("body") or "")
    if not body.strip():
        return _err("Write a message first.")
    criteria = data.get("criteria") or {"type": "ALL"}
    _ensure_exam_summaries(school, criteria)

    audience = build_audience(school, criteria, body)
    balance = wallet_balance(school)
    cost = cost_preview(audience, balance)
    info = analyze(body)
    return JsonResponse({
        "breakdown": audience.breakdown,
        "cost": cost,
        "samples": audience.samples,
        "encoding": info["encoding"],
        "chars": info["chars"],
        "template_units": info["units"],
        "multipart": info["multipart"],
        "known_variables": KNOWN_VARIABLES,
    })


@_sms_api
@require_POST
def api_sms_send(request, school):
    """ACID dispatch: debit → campaign + logs → background enqueue."""
    limited = _rate_limited(request, "sms_send", 30, 60)
    if limited:
        return limited
    data = _json_body(request)
    if data is None:
        return _err("Invalid JSON body.")
    body = str(data.get("body") or "")
    if not body.strip():
        return _err("Write a message first.")
    criteria = data.get("criteria") or {"type": "ALL"}
    _ensure_exam_summaries(school, criteria)
    title = str(data.get("title") or "Broadcast").strip()[:150] or "Broadcast"
    category = str(data.get("category") or "GENERAL").upper()
    valid_categories = {c for c, _ in SmsTemplate.CATEGORY_CHOICES}
    if category not in valid_categories:
        return _err("Unknown message category.")

    scheduled_at = None
    raw_schedule = str(data.get("scheduled_at") or "").strip()
    if raw_schedule:
        scheduled_at = parse_datetime(raw_schedule)
        if scheduled_at is None:
            return _err("scheduled_at must be an ISO date/time.")
        if timezone.is_naive(scheduled_at):
            scheduled_at = timezone.make_aware(scheduled_at)
        if scheduled_at <= timezone.now():
            return _err("Schedule must be in the future.")

    try:
        outcome = send_campaign(
            school, title=title, category=category, body=body,
            criteria=criteria, initiated_by=request.user,
            scheduled_at=scheduled_at,
        )
    except InsufficientBalance as exc:
        return _err(
            f"Not enough SMS units: this send needs {exc.required} but the "
            f"wallet holds {exc.balance}.",
            status=402, required=exc.required, balance=exc.balance,
        )
    except AudienceEmpty:
        return _err(
            "No recipients matched this audience. Check the filters — "
            "every number must be valid and not unsubscribed.",
        )
    except Exception as exc:  # noqa: BLE001 — never leak a stack trace
        logger.exception("sms send failed school=%s", school.pk)
        return _err(f"Could not start the send: {exc}", status=500)

    return JsonResponse({
        "campaign": campaign_row(outcome.campaign),
        "cost": outcome.cost,
        "balance": outcome.balance_after,
    }, status=201)


# ── campaigns & logs ──────────────────────────────────────────────────────


@_sms_api
@require_GET
def api_sms_campaigns(request, school):
    run_due_schedules(school)
    nudge_stuck_campaigns(school)
    rows = SmsCampaign.all_objects.filter(school=school)
    status = request.GET.get("status", "").strip()
    if status in {c for c, _ in SmsCampaign.STATUS_CHOICES}:
        rows = rows.filter(status=status)
    query = request.GET.get("q", "").strip()
    if query:
        rows = rows.filter(title__icontains=query)
    total = rows.count()
    page, size = _page(request, default_size=10)
    start = (page - 1) * size
    return JsonResponse({
        "rows": [campaign_row(c) for c in rows[start:start + size]],
        "total": total,
        "page": page,
        "pages": max(1, (total + size - 1) // size),
        "balance": wallet_balance(school),
    })


@_sms_api
@require_POST
def api_sms_campaign_cancel(request, school, campaign_id):
    campaign = (
        SmsCampaign.all_objects.filter(school=school, pk=campaign_id).first()
    )
    if campaign is None:
        return _err("Campaign not found.", status=404)
    try:
        result = cancel_campaign(school, campaign)
    except ValueError as exc:
        return _err(str(exc))
    return JsonResponse({
        "status": "cancelled",
        "refunded": result["refunded"],
        "balance": wallet_balance(school),
        "campaign": campaign_row(
            SmsCampaign.all_objects.get(pk=campaign.pk)
        ),
    })


@_sms_api
@require_GET
def api_sms_logs(request, school):
    """Searchable delivery log: phone, student, status, campaign filters."""
    rows = SmsLog.all_objects.filter(school=school).select_related(
        "student", "parent", "campaign",
    )
    status = request.GET.get("status", "").strip()
    if status in {c for c, _ in SmsLog.STATUS_CHOICES}:
        rows = rows.filter(delivery_status=status)
    campaign_id = request.GET.get("campaign", "").strip()
    if campaign_id.isdigit():
        rows = rows.filter(campaign_id=int(campaign_id))
    query = request.GET.get("q", "").strip()
    if query:
        rows = rows.filter(
            Q(phone_number__icontains=query)
            | Q(student__name__icontains=query)
            | Q(parent__name__icontains=query)
        )
    total = rows.count()
    page, size = _page(request, default_size=20)
    start = (page - 1) * size
    return JsonResponse({
        "rows": [log_row(l) for l in rows[start:start + size]],
        "total": total,
        "page": page,
        "pages": max(1, (total + size - 1) // size),
    })


@_sms_api
@require_POST
def api_sms_log_resend(request, school, log_id):
    limited = _rate_limited(request, "sms_resend", 30, 60)
    if limited:
        return limited
    log = SmsLog.all_objects.filter(school=school, pk=log_id).first()
    if log is None:
        return _err("Message not found.", status=404)
    try:
        result = resend_log(school, log, initiated_by=request.user)
    except ValueError as exc:
        return _err(str(exc))
    except InsufficientBalance as exc:
        return _err(
            f"Not enough SMS units to resend ({exc.required} needed, "
            f"{exc.balance} available).",
            status=402, required=exc.required, balance=exc.balance,
        )
    refreshed = SmsLog.all_objects.get(pk=log.pk)
    return JsonResponse({
        "status": "queued",
        "units_charged": result["units_charged"],
        "balance": wallet_balance(school),
        "log": log_row(refreshed),
    })


@_sms_api
@require_POST
def api_sms_campaign_resend_failed(request, school, campaign_id):
    """Re-queue every FAILED row of a campaign in one click.

    Each resend is a fresh gateway hand-off, so units are charged again —
    the whole batch is pre-checked against the wallet so we never debit
    half a campaign and then bounce.
    """
    limited = _rate_limited(request, "sms_resend", 30, 60)
    if limited:
        return limited
    campaign = SmsCampaign.all_objects.filter(
        school=school, pk=campaign_id,
    ).first()
    if campaign is None:
        return _err("Campaign not found.", status=404)

    failed = list(
        SmsLog.all_objects.filter(
            campaign=campaign, delivery_status="FAILED",
        ).order_by("id")[:1000]
    )
    if not failed:
        return _err("This campaign has no failed messages to resend.")

    required = sum(int(log.units_used or 0) for log in failed)
    balance = wallet_balance(school)
    if required > balance:
        return _err(
            f"Not enough SMS units to resend all {len(failed)} messages "
            f"({required} needed, {balance} available).",
            status=402, required=required, balance=balance,
        )

    resent = 0
    skipped = 0
    for log in failed:
        try:
            resend_log(school, log, initiated_by=request.user)
            resent += 1
        except ValueError:
            skipped += 1  # raced / already retried by another operator
        except InsufficientBalance:
            break

    refreshed = SmsLog.all_objects.filter(
        campaign=campaign, delivery_status="FAILED",
    ).count()
    return JsonResponse({
        "status": "queued",
        "resent": resent,
        "skipped": skipped,
        "still_failed": refreshed,
        "balance": wallet_balance(school),
    })


# ── templates ─────────────────────────────────────────────────────────────


@_sms_api
@require_http_methods(["GET", "POST"])
def api_sms_templates(request, school):
    if request.method == "GET":
        return JsonResponse({"rows": _template_rows(school)})
    data = _json_body(request)
    if data is None:
        return _err("Invalid JSON body.")
    title = str(data.get("title") or "").strip()
    body = str(data.get("body") or "").strip()
    category = str(data.get("category") or "GENERAL").upper()
    if not title or not body:
        return _err("Title and message body are required.")
    if category not in {c for c, _ in SmsTemplate.CATEGORY_CHOICES}:
        return _err("Unknown category.")
    template = SmsTemplate.all_objects.create(
        school=school, title=title[:100], category=category, body=body,
    )
    return JsonResponse({"template": template_row(template)}, status=201)


@_sms_api
@require_http_methods(["PUT", "PATCH", "DELETE"])
def api_sms_template_detail(request, school, template_id):
    template = SmsTemplate.all_objects.filter(pk=template_id).first()
    if template is None:
        return _err("Template not found.", status=404)
    if template.school_id != school.pk:
        return _err("Built-in templates cannot be modified.", status=403)
    if request.method == "DELETE":
        template.delete()
        return JsonResponse({"status": "deleted"})
    data = _json_body(request)
    if data is None:
        return _err("Invalid JSON body.")
    if "title" in data:
        title = str(data.get("title") or "").strip()
        if not title:
            return _err("Title cannot be empty.")
        template.title = title[:100]
    if "body" in data:
        body = str(data.get("body") or "").strip()
        if not body:
            return _err("Message body cannot be empty.")
        template.body = body
    if "category" in data:
        category = str(data.get("category") or "").upper()
        if category not in {c for c, _ in SmsTemplate.CATEGORY_CHOICES}:
            return _err("Unknown category.")
        template.category = category
    template.save()
    return JsonResponse({"template": template_row(template)})


# ── opt-outs ──────────────────────────────────────────────────────────────


@_sms_api
@require_http_methods(["GET", "POST"])
def api_sms_optouts(request, school):
    if request.method == "GET":
        q_name = (request.GET.get("q_name") or "").strip().lower()
        q_phone = "".join(
            c for c in (request.GET.get("q_phone") or "") if c.isdigit()
        )
        try:
            page = max(1, int(request.GET.get("page") or 1))
        except (TypeError, ValueError):
            page = 1
        try:
            page_size = min(100, max(1, int(request.GET.get("page_size") or 10)))
        except (TypeError, ValueError):
            page_size = 10

        rows = list(
            SmsOptOut.all_objects.filter(
                Q(school=school) | Q(school__isnull=True),
                resubscribed_at__isnull=True,
            ).select_related("parent").order_by("-opted_out_at")[:500]
        )
        phones = [r.phone_number for r in rows]
        # Guardian.phone is stored the way the school typed it ("0716089857")
        # while SmsOptOut always holds E.164 ("+254716089857"), so match on
        # every shape the number could take and key the lookups by the
        # normalized form — otherwise no opt-out ever resolves to its family.
        variants: set = set()
        for p in phones:
            variants.add(p)
            variants.add(p.replace("+", ""))
            norm = normalize_phone(p)
            if norm:
                variants.add(norm)
                variants.add(norm.replace("+", ""))
                if norm.startswith("+254") and len(norm) == 13:
                    variants.add("0" + norm[4:])

        def _key(raw):
            return normalize_phone(raw) or (raw or "")

        guardian_name: dict = {}
        for g in Guardian.all_objects.filter(
            school=school, phone__in=variants,
        ):
            guardian_name.setdefault(_key(g.phone), g.name)

        # Which learners belong to each opted-out number: the spec's Name
        # column carries the learner, while Phone No. stays the parent's
        # number that actually opted out of the texts.
        children: dict = {}
        learners: dict = {}
        for gphone, name, adm, cls, stream in Student.all_objects.filter(
            school=school, guardian__phone__in=variants,
        ).order_by("name").values_list(
            "guardian__phone", "name", "admission_no", "class_name", "stream",
        ):
            key = _key(gphone)
            children.setdefault(key, []).append(name)
            learners.setdefault(key, {
                "admission_no": adm,
                "class_name": cls,
                "stream": stream,
            })

        payload = []
        for r in rows:
            phone = r.phone_number
            key = _key(phone)
            learner = learners.get(key) or {}
            kids = children.get(key) or []
            parent_name = guardian_name.get(key, "")
            # Name = the learner behind the number, else the parent who texted
            # STOP, else blank (a manually suppressed number with no family)
            display_name = (kids[0] if kids else "") or parent_name
            if kids:
                user_type = "Student"
            elif parent_name or r.parent_id:
                user_type = "Parent"
            else:
                user_type = "Unknown"
            payload.append({
                "id": r.pk,
                "phone_number": phone,
                "phone_display": display_phone(phone),
                "name": display_name,
                "parent_name": parent_name,
                "user_type": user_type,
                "students": kids,
                # the spec's two-line Details cell: admission no over
                # "Class Stream" — blank for numbers with no learner on file
                "admission_no": learner.get("admission_no") or "",
                "class_stream": " ".join(
                    p for p in (learner.get("class_name"),
                                learner.get("stream")) if p
                ),
                "reason": r.reason,
                "reason_label": r.get_reason_display(),
                "scope": "GLOBAL" if r.school_id is None else "SCHOOL",
                "opted_out_at": r.opted_out_at.isoformat(),
                "resubscribed_at": r.resubscribed_at.isoformat()
                if r.resubscribed_at else None,
                "is_active": r.is_active,
            })

        # "Search By User Name" matches the learner, their parent or any
        # child on the number; "Search By Phone Number" matches E.164 digits.
        if q_name:
            payload = [
                r for r in payload
                if q_name in (r["name"] or "").lower()
                or q_name in (r["parent_name"] or "").lower()
                or any(q_name in s.lower() for s in r["students"])
            ]
        if q_phone:
            payload = [
                r for r in payload
                if q_phone in r["phone_number"].replace("+", "")
            ]

        total = len(payload)
        pages = max(1, -(-total // page_size))
        page = min(page, pages)
        start = (page - 1) * page_size
        return JsonResponse({
            "rows": payload[start:start + page_size],
            "page": page,
            "pages": pages,
            "total": total,
        })
    data = _json_body(request)
    if data is None:
        return _err("Invalid JSON body.")
    phone = normalize_phone(data.get("phone"))
    if phone is None:
        return _err("Enter a valid Kenyan phone number, e.g. 0712345678.")
    opt_out = record_opt_out(
        school, phone, reason="ADMIN_MANUAL",
    )
    return JsonResponse({"status": "opted_out", "id": opt_out.pk}, status=201)


@_sms_api
@require_http_methods(["DELETE"])
def api_sms_optout_detail(request, school, opt_out_id):
    """Re-subscribe a parent (written-request flow). The row is kept with
    ``resubscribed_at`` set so the audit trail survives."""
    row = SmsOptOut.all_objects.filter(pk=opt_out_id).first()
    if row is None:
        return _err("Opt-out not found.", status=404)
    if row.school_id is not None and row.school_id != school.pk:
        return _err("Not found.", status=404)
    if row.resubscribed_at is None:
        row.resubscribed_at = timezone.now()
        row.save(update_fields=["resubscribed_at"])
    return JsonResponse({"status": "resubscribed", "id": row.pk})


# ── settings / fees / exams / quick send ─────────────────────────────────


@_sms_api
@require_http_methods(["PATCH", "PUT"])
def api_sms_settings(request, school):
    data = _json_body(request)
    if data is None:
        return _err("Invalid JSON body.")
    wallet = ensure_wallet(school)
    changed = []

    if "low_balance_threshold" in data:
        try:
            threshold = int(data.get("low_balance_threshold"))
        except (TypeError, ValueError):
            return _err("Threshold must be a whole number of units.")
        if threshold < 0 or threshold > 1_000_000:
            return _err("Threshold must be between 0 and 1,000,000.")
        wallet.low_balance_threshold = threshold
        # Re-arm the one-shot alert so a newly lowered threshold can fire.
        wallet.low_balance_alert_sent = False
        changed += ["low_balance_threshold", "low_balance_alert_sent"]

    if "sender_id" in data:
        sender_id = str(data.get("sender_id") or "").strip().upper()
        if len(sender_id) > 11:
            return _err("A Sender ID is at most 11 characters.")
        if sender_id and not sender_id.isalnum():
            return _err("Sender ID may only contain letters and numbers.")
        if not sender_id:
            wallet.sender_id = ""
            wallet.sender_id_status = "DEFAULT"
        else:
            wallet.sender_id = sender_id
            wallet.sender_id_status = "PENDING_APPROVAL"
        changed += ["sender_id", "sender_id_status"]

    if changed:
        wallet.save(update_fields=changed + ["updated_at"])
    return JsonResponse({
        "balance": wallet.balance,
        "low_balance_threshold": wallet.low_balance_threshold,
        "sender_id": wallet.sender_id,
        "sender_id_status": wallet.sender_id_status,
        "effective_sender_id": wallet.effective_sender_id,
        "is_low": wallet.is_low,
    })


@_sms_api
@require_POST
def api_sms_fees(request, school):
    """Upsert fee balances used by the FEE_DEFAULTERS audience and
    {{fee_balance}} rendering. Accepts rows keyed by student_id or adm no."""
    data = _json_body(request)
    if data is None:
        return _err("Invalid JSON body.")
    rows = data.get("rows") if isinstance(data, dict) else None
    if not isinstance(rows, list) or not rows:
        return _err("Provide {rows: [{student_id | admission_no, balance}]}")
    if len(rows) > 2000:
        return _err("Upsert at most 2,000 rows per request.")

    updated = created = skipped = 0
    for row in rows[:2000]:
        if not isinstance(row, dict):
            skipped += 1
            continue
        student = None
        if row.get("student_id") is not None:
            student = Student.all_objects.filter(
                school=school, pk=row.get("student_id"),
            ).first()
        elif row.get("admission_no"):
            student = Student.all_objects.filter(
                school=school, admission_no=str(row.get("admission_no")).strip(),
            ).first()
        if student is None:
            skipped += 1
            continue
        try:
            balance = Decimal(str(row.get("balance") or 0))
        except (InvalidOperation, ValueError):
            skipped += 1
            continue
        _, was_created = StudentFeeBalance.all_objects.update_or_create(
            student=student,
            defaults={"school": school, "balance": balance},
        )
        if was_created:
            created += 1
        else:
            updated += 1
    return JsonResponse(
        {"updated": updated, "created": created, "skipped": skipped},
    )


@_sms_api
@require_GET
def api_sms_exams(request, school):
    grade = (request.GET.get("grade") or "").strip()
    return JsonResponse({
        "rows": _exam_options(school, grade),
        "grade": grade,
        # every performance level one exam can award - the Final Step's
        # "students with the selected grades" block
        "levels": list(ORDERED_LEVELS),
        "grades": [
            {"name": g.name, "section": g.school_section}
            for g in Grade.all_objects.filter(school=school).order_by("order")
        ],
        "streams": sorted(
            Stream.all_objects.filter(school=school)
            .values_list("name", flat=True).distinct()
        ),
    })


@_sms_api
@require_GET
def api_sms_students(request, school):
    """Learners of one grade — the compose wizard's student multi-select.

    School-scoped and active-only: the picker must never offer a learner who
    has left, and never another tenant's roster. Capped so a huge grade can't
    flood the response.
    """
    grade = (request.GET.get("grade") or "").strip()
    if not grade:
        return _err("Pick a grade first.")
    learners = Student.all_objects.filter(
        school=school, is_active=True, class_name=grade,
    )
    rows = list(
        learners.order_by("name").values("id", "name", "admission_no")[:500]
    )
    # the streams that actually exist in this grade — the wizard must offer
    # exactly these, so "Grade 1 → Main" can never show a stray stream
    streams = sorted(
        s for s in learners.values_list("stream", flat=True)
        .distinct() if s
    )
    return JsonResponse({
        "rows": rows,
        "grade": grade,
        "streams": streams,
        "total": len(rows),
        "truncated": len(rows) == 500,
    })


@_sms_api
@require_POST
def api_sms_quick(request, school):
    """Single transactional SMS — the reusable hook for attendance,
    discipline, sickbay and library modules."""
    limited = _rate_limited(request, "sms_quick", 30, 60)
    if limited:
        return limited
    data = _json_body(request)
    if data is None:
        return _err("Invalid JSON body.")
    phone = data.get("phone")
    message = str(data.get("message") or "").strip()
    if not message:
        return _err("Message is required.")
    title = str(data.get("title") or "Quick SMS").strip()[:150]
    student = None
    if data.get("student_id") is not None:
        student = Student.all_objects.filter(
            school=school, pk=data.get("student_id"),
        ).first()
    try:
        result = send_single(
            school, phone, message, title=title,
            student=student, initiated_by=request.user,
        )
    except InvalidPhone as exc:
        return _err(str(exc))
    except InsufficientBalance as exc:
        return _err(
            f"Not enough SMS units ({exc.required} needed, "
            f"{exc.balance} available).",
            status=402, required=exc.required, balance=exc.balance,
        )
    return JsonResponse({
        "status": result["status"],
        "units": result["units"],
        "balance": wallet_balance(school),
        "log": log_row(result["log"]),
    }, status=201)
