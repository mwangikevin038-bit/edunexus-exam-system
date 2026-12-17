"""
Communications Hub — the single premium page behind
``/school-admin/communications/``.

Server-renders the shell + first-paint data (wallet, packages, templates,
audience options); everything else (campaigns, logs, ledger, opt-outs) is
fetched on tab activation from the JSON API so the page stays fast.
"""
import logging

from django.contrib.auth.decorators import login_required
from django.shortcuts import render
from django.views.decorators.cache import never_cache

from ..models import (
    Exam,
    Grade,
    SmsAnnouncement,
    SmsPackage,
    SmsTemplate,
    Stream,
    Teacher,
)
from ..security import get_request_school, school_admin_required
from ..sms.audience import KNOWN_VARIABLES
from ..sms.engine import ensure_wallet, nudge_stuck_campaigns, run_due_schedules
from ..sms.payments import get_payment_adapter
from .sms_api import _exam_options, _template_rows, wallet_payload

logger = logging.getLogger("students.sms.ui")


@login_required(login_url="login")
@school_admin_required
@never_cache
def communications(request):
    school = get_request_school(request)
    if school is None:
        from django.shortcuts import redirect

        return redirect("dashboard_alt")

    # Lazy maintenance: fire due schedules + re-nudge stuck batches. This
    # deployment has no celery-beat, so opening the hub is the scheduler.
    try:
        run_due_schedules(school)
        nudge_stuck_campaigns(school)
    except Exception:  # noqa: BLE001 — maintenance must never break the page
        logger.exception("sms hub maintenance failed school=%s", school.pk)

    wallet = ensure_wallet(school)

    def _comma(n):
        """Thousands-separator formatter that keeps any decimals intact."""
        from decimal import Decimal
        try:
            d = Decimal(str(n))
        except Exception:  # noqa: BLE001
            return str(n)
        if d == d.to_integral_value():
            return f"{int(d):,}"
        s = f"{d:,.2f}".rstrip("0").rstrip(".")
        return s

    packages = [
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
            # display-ready strings for the template (no humanize dependency)
            "units_fmt": _comma(p.units),
            "bonus_fmt": _comma(p.bonus_units),
            "total_fmt": _comma(p.total_units),
            "price_fmt": _comma(p.price),
        }
        for p in SmsPackage.objects.filter(is_active=True)
    ]
    # Custom-unit rate = cheapest price_per_unit among active packages.
    from decimal import Decimal

    per_unit = [
        Decimal(p["price_per_unit"])
        for p in packages if p["price_per_unit"]
    ]
    custom_rate = str(min(per_unit)) if per_unit else "1.00"
    # Exactly ONE bundle wears the "Best value" badge: the lowest rate.
    if per_unit:
        best = min(
            (p for p in packages if p["price_per_unit"]),
            key=lambda p: Decimal(p["price_per_unit"]),
        )
        for p in packages:
            p["is_best"] = p["id"] == best["id"]

    grades = [
        {"name": g.name, "section": g.school_section}
        for g in Grade.all_objects.filter(school=school).order_by("order")
    ]
    streams = sorted(
        Stream.all_objects.filter(school=school)
        .values_list("name", flat=True).distinct()
    )

    # "Send Results" from Manage Exams deep-links here: the composer opens
    # on the Exam Results final step, headed exactly as the target shows it.
    send_results = None
    _sr_exam_id = request.GET.get("send_results")
    if _sr_exam_id:
        try:
            _sr_id = int(str(_sr_exam_id).strip())
        except (TypeError, ValueError):
            _sr_id = 0
        _sr_class = (request.GET.get("class_name") or "").strip()
        _sr_exam = Exam.all_objects.filter(
            school=school, id=_sr_id, is_deleted=False
        ).first()
        if _sr_exam and _sr_class:
            from .constants import normalize_exam_display_name

            send_results = {
                "exam_id": _sr_exam.id,
                "class_name": _sr_class,
                # raw name — what the marks ledger / exam API keys on
                "exam_name": _sr_exam.name,
                # display name — what Manage Exams shows in the row
                "exam_label": normalize_exam_display_name(_sr_exam.name),
                "year": _sr_exam.year,
                "term": _sr_exam.term,
                "heading": (
                    f"Send Results \u2013 {_sr_class} \u2013 "
                    f"{normalize_exam_display_name(_sr_exam.name)} "
                    f"\u2013 ({_sr_exam.year} {_sr_exam.term})"
                ),
            }

    # "View Inbox" — platform notices from the Mainametrics team (never billed).
    announcements = [
        {
            "id": a.pk,
            "sender": a.sender,
            "title": a.title,
            "level": a.level,
            "level_label": a.get_level_display(),
            "summary": a.summary,
            "body": a.body,
            "created_at": a.created_at,
        }
        for a in SmsAnnouncement.objects.filter(is_active=True)[:20]
    ]

    # Staff directory for the composer's teacher audience pills.
    teachers = [
        {
            "id": t.pk,
            "name": t.get_full_title(),
            "subject": getattr(t, "subjects_taught", "") or "",
            "phone": t.phone_number,
        }
        for t in (
            Teacher.all_objects.filter(school=school, is_active=True)
            .select_related("user")
            .order_by("user__first_name", "user__last_name")
        )
    ]

    # The M-Pesa number field defaults to the signed-in user's own line —
    # a teacher's registered number, otherwise the school's official number —
    # so nobody retypes it for every purchase. Still editable: the payer may
    # legitimately use a different number.
    _profile = getattr(request.user, "teacher_profile", None)
    user_phone = (
        (getattr(_profile, "phone_number", "") or "").strip()
        or (getattr(school, "phone_number", "") or "").strip()
    )

    context = {
        "page_title": "Message",
        "user_phone": user_phone,
        "wallet": wallet_payload(school),
        "packages": packages,
        "custom_rate": custom_rate,
        "templates": _template_rows(school),
        "exams": _exam_options(school),
        "grades": grades,
        "streams": streams,
        "announcements": announcements,
        "teachers": teachers,
        "variables": KNOWN_VARIABLES,
        "provider": get_payment_adapter().name,
        "sender_status": wallet.sender_id_status,
        "is_admin": True,
        "send_results": send_results,
    }
    return render(request, "students/communications.html", context)
