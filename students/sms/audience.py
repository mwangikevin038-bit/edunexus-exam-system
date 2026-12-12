"""
Audience builder — resolves target recipients, applies STOP/opt-out and
invalid-number filters, and renders preview messages.

Criteria shapes (POST /api/sms/preview and /api/sms/send)::

    {"type": "ALL"}                                   every active parent
    {"type": "CLASS_STREAM", "grades": ["Grade 7"],
 "streams": ["Blue"]}                         one class/stream
    {"type": "FEE_DEFAULTERS", "min_balance": 5000}    arrears > KES 5,000
    {"type": "EXAM_RESULTS", "exam": {...}}            per-parent results blast
    {"type": "INDIVIDUAL", "student_ids": [1, 2]}      hand-picked learners
    {"type": "CUSTOM", "phones": ["0712…"]}            pasted / CSV numbers
    {"type": "TEACHERS"}                               every active teacher
    {"type": "SPECIFIC_TEACHERS", "teacher_ids": [3]}  hand-picked staff

Every query is tenant-explicit (``school=``) — this module runs in web
requests, Celery workers and webhooks alike.
"""
import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation

from django.db.models import Q

from ..models import (
    ExamSummary,
    SmsOptOut,
    Student,
    Teacher,
)
from .encoding import analyze, analyze_many
from .phone import normalize_phone

# {{ variable }} with optional inner whitespace.
_VAR_RE = re.compile(r"\{\{\s*(\w+)\s*\}\}")

#: Variables every template may use (kept in sync with SmsTemplate.help_text).
KNOWN_VARIABLES = [
    "parent_name", "student_name", "adm_no", "class_name", "stream",
    "mean_score", "mean_grade", "rank", "total_marks", "subject_scores",
    "fee_balance", "fee_paybill", "fee_account", "teacher_name", "school_name",
]


def render_message(body, variables):
    """Substitute ``{{key}}`` placeholders. Unknown keys render empty —
    never leave raw braces in a parent's inbox."""
    return _VAR_RE.sub(lambda m: str(variables.get(m.group(1), "")), body or "")


@dataclass
class Recipient:
    """One deliverable recipient (a phone number + its render context)."""
    phone: str                       # normalized E.164
    guardian_id: int | None = None
    guardian_name: str = ""
    student_id: int | None = None
    student_name: str = ""
    teacher_id: int | None = None
    teacher_name: str = ""
    opted_out: bool = False
    variables: dict = field(default_factory=dict)


@dataclass
class AudienceResult:
    """Full pre-flight picture for preview *and* dispatch."""
    billable: list = field(default_factory=list)      # valid, not opted out
    opted_out: list = field(default_factory=list)     # logged as SKIPPED_OPT_OUT
    breakdown: dict = field(default_factory=dict)
    samples: list = field(default_factory=list)       # 3 rendered previews
    rendered: list = field(default_factory=list)      # billable bodies (aligned)

    @property
    def total_units(self):
        return analyze_many(self.rendered)["units"]

    @property
    def encoding(self):
        return analyze_many(self.rendered)["encoding"] if self.rendered else "GSM-7"


# ── base querysets (always tenant-explicit) ────────────────────────────────

def _active_students(school):
    return (
        Student.all_objects.filter(school=school, is_active=True)
        .select_related("guardian", "fee_balance")
    )


def _exam_summaries(school, exam):
    """ExamSummary rows for one exam identity (name/term/year/section)."""
    qs = ExamSummary.all_objects.filter(school=school)
    if exam.get("exam_name"):
        qs = qs.filter(exam_name=exam["exam_name"])
    if exam.get("term"):
        qs = qs.filter(term=exam["term"])
    if exam.get("year"):
        qs = qs.filter(year=int(exam["year"]))
    if exam.get("school_section"):
        qs = qs.filter(school_section=exam["school_section"])
    if exam.get("sub_section") is not None:
        qs = qs.filter(sub_section=exam["sub_section"])
    if exam.get("class_name"):
        qs = qs.filter(class_name=exam["class_name"])
    return qs.select_related("student", "student__guardian")


def _subject_scores_map(school, exam):
    """{student_id: 'Math 45, English 38, …'} for the latest mark per subject.

    Only built when the template actually uses {{subject_scores}} — a
    2,000-parent blast must not pay for marks it never prints.
    """
    from ..models import Mark

    qs = Mark.all_objects.filter(school=school)
    if exam.get("exam_name"):
        qs = qs.filter(exam_type=exam["exam_name"])
    if exam.get("term"):
        qs = qs.filter(term=exam["term"])
    if exam.get("year"):
        qs = qs.filter(year=int(exam["year"]))
    if exam.get("class_name"):
        qs = qs.filter(class_name=exam["class_name"])

    rows = qs.order_by("date_recorded", "id").values_list(
        "student_id", "subject__name", "score",
    )
    latest: dict = {}
    for student_id, subject_name, score in rows:
        if not subject_name:
            continue
        latest[(student_id, subject_name)] = score or 0  # later rows win

    per_student: dict = {}
    for (student_id, subject_name), score in latest.items():
        per_student.setdefault(student_id, []).append(f"{subject_name} {score}")
    return {
        sid: ", ".join(parts[:12])  # cap: an SMS is not a full score sheet
        for sid, parts in per_student.items()
    }


def _money(value):
    try:
        return f"{Decimal(str(value)):,.2f}"
    except (InvalidOperation, TypeError, ValueError):
        return "0.00"


# ── STOP registry ─────────────────────────────────────────────────────────

def active_opted_out(school, phones):
    """Set of E.164 numbers that must NOT be billed (tenant or global STOP)."""
    phones = [p for p in phones if p]
    if not phones:
        return set()
    rows = (
        SmsOptOut.all_objects.filter(
            resubscribed_at__isnull=True, phone_number__in=phones,
        )
        .filter(Q(school=school) | Q(school__isnull=True))
        .values_list("phone_number", flat=True)
    )
    return set(rows)


def record_opt_out(school, phone, reason="USER_STOP_KEYWORD", parent=None):
    """Idempotently suppress a number (re-activates a re-subscribed row)."""
    from django.utils import timezone

    existing = (
        SmsOptOut.all_objects.filter(phone_number=phone)
        .filter(Q(school=school) | Q(school__isnull=True))
        .order_by("-opted_out_at")
        .first()
    )
    if existing is not None:
        existing.resubscribed_at = None
        existing.reason = reason
        existing.opted_out_at = timezone.now()
        if parent is not None:
            existing.parent = parent
        existing.save(update_fields=[
            "resubscribed_at", "reason", "opted_out_at", "parent",
        ])
        return existing
    return SmsOptOut.all_objects.create(
        school=school, phone_number=phone, reason=reason, parent=parent,
    )


# ── builder ───────────────────────────────────────────────────────────────

def _gender_q(gender):
    """Q for the compose wizard's Optional → Gender filter.

    Gender lives on the learner (``Student.gender``: Male / Female /
    Not Specified) — ``Guardian`` has no gender column — so this narrows the
    audience to the parents of boys/girls. Blank means "Optional": no filter.
    """
    if not gender:
        return Q()
    if gender == "N/A":                       # never captured
        return Q(gender__isnull=True) | Q(gender="")
    if gender in ("Male", "Female", "Not Specified"):
        return Q(gender=gender)
    return Q()


def _match_students(school, criteria):
    """Return (rows, extra) where rows = [(student|None, raw_phone)].

    ``extra`` carries per-row extras (e.g. ExamSummary for results blasts).
    """
    kind = (criteria or {}).get("type") or "ALL"
    extra: dict = {}

    if kind == "CUSTOM":
        phones = criteria.get("phones") or []
        return [(None, str(p).strip()) for p in phones if str(p).strip()], extra

    if kind == "EXAM_RESULTS":
        exam = criteria.get("exam") or {}
        summaries = _exam_summaries(school, exam)
        # the final step's "Specific Stream" / "Specific Student" radios
        streams = criteria.get("streams") or []
        if streams:
            summaries = summaries.filter(student__stream__in=streams)
        student_ids = criteria.get("student_ids") or []
        if student_ids:
            summaries = summaries.filter(student_id__in=student_ids)
        # "students with the selected grades" - the performance levels the
        # admin kept ticked (absent learners carry "-" and drop out here)
        levels = criteria.get("levels")
        if levels is not None:
            summaries = summaries.filter(overall_plv__in=levels)
        summaries = list(summaries.filter(_gender_q((criteria or {}).get("gender"))))
        if "{{subject_scores}}" in (criteria.get("_body") or ""):
            extra["subject_scores"] = _subject_scores_map(school, exam)
        rows = [(s.student, s.student.guardian.phone if s.student_id else "")
                for s in summaries if s.student_id]
        extra["summaries"] = {s.student_id: s for s in summaries}
        # active-only guard: graduated/removed learners are still in summaries
        return rows, extra

    if kind in ("TEACHERS", "SPECIFIC_TEACHERS"):
        # Staff audiences: rows carry the teacher's own phone (no guardian),
        # and the teacher rides along in `extra` so build_audience can attach
        # {{teacher_name}} and the structured teacher_id to each recipient.
        teachers = Teacher.all_objects.filter(school=school, is_active=True)
        if kind == "SPECIFIC_TEACHERS":
            teachers = teachers.filter(id__in=criteria.get("teacher_ids") or [])
        teachers = list(teachers.select_related("user"))
        # keyed by the normalized number — build_audience looks up that way
        extra["teacher_by_phone"] = {
            (normalize_phone(t.phone_number) or t.phone_number): t
            for t in teachers
        }
        return [(None, t.phone_number) for t in teachers], extra

    students = _active_students(school).filter(
        _gender_q((criteria or {}).get("gender"))
    )

    if kind == "CLASS_STREAM":
        grades = criteria.get("grades") or []
        streams = criteria.get("streams") or []
        if grades:
            students = students.filter(class_name__in=grades)
        if streams:
            students = students.filter(stream__in=streams)
    elif kind == "INDIVIDUAL":
        students = students.filter(id__in=criteria.get("student_ids") or [])
    elif kind == "FEE_DEFAULTERS":
        try:
            minimum = Decimal(str(criteria.get("min_balance") or 0))
        except (InvalidOperation, ValueError):
            minimum = Decimal("0")
        if minimum > 0:
            students = students.filter(fee_balance__balance__gte=minimum)
        else:
            students = students.filter(fee_balance__balance__gt=0)
    # else ALL -> every active learner

    return [(s, s.guardian.phone if s.guardian_id else "") for s in students], extra


def build_audience(school, criteria, body):
    """Resolve + filter + render. The single source of truth used by both
    the pre-flight preview and the actual dispatch (identical math, so the
    preview can never lie about what will be sent)."""
    # _match_students peeks at the body ({{subject_scores}} gate) so the
    # marks map is only built when the template actually prints it.
    criteria = dict(criteria or {})
    criteria["_body"] = body
    rows, extra = _match_students(school, criteria)
    body = body or ""

    raw_count = len(rows)
    seen: set = set()
    billable: list = []
    opted: list = []
    invalid = 0
    duplicates = 0

    for student, raw_phone in rows:
        phone = normalize_phone(raw_phone)
        if phone is None:
            invalid += 1
            continue
        if phone in seen:
            duplicates += 1
            continue
        seen.add(phone)

        guardian = student.guardian if student is not None else None
        teacher = (extra.get("teacher_by_phone") or {}).get(phone)
        recipient = Recipient(
            phone=phone,
            guardian_id=guardian.pk if guardian is not None else None,
            guardian_name=(guardian.name if guardian is not None else ""),
            student_id=student.pk if student is not None else None,
            student_name=(student.name if student is not None else ""),
            teacher_id=teacher.pk if teacher is not None else None,
            teacher_name=(teacher.get_full_title() if teacher is not None else ""),
            variables=_variables(school, student, guardian, extra),
        )
        if teacher is not None:
            recipient.variables["teacher_name"] = recipient.teacher_name
        billable.append(recipient)

    # STOP check happens AFTER dedupe — one lookup for every candidate.
    suppressed = active_opted_out(school, [r.phone for r in billable])
    if suppressed:
        keep = []
        for r in billable:
            if r.phone in suppressed:
                r.opted_out = True
                opted.append(r)
            else:
                keep.append(r)
        billable = keep

    rendered = [render_message(body, r.variables) for r in billable]
    breakdown = {
        "total_selected": raw_count,
        "valid": len(billable),
        "skipped_unsubscribed": len(opted),
        "skipped_invalid": invalid,
        "duplicates_merged": duplicates,
    }
    samples = [
        {"phone": r.phone,
         "name": r.student_name or r.guardian_name or r.teacher_name or "Parent",
         "body": body_}
        for r, body_ in list(zip(billable, rendered))[:3]
    ]
    return AudienceResult(
        billable=billable, opted_out=opted, breakdown=breakdown,
        samples=samples, rendered=rendered,
    )


def _variables(school, student, guardian, extra):
    """Render context for one recipient (shared by preview + dispatch)."""
    variables = {
        "school_name": school.name,
        "parent_name": guardian.name if guardian is not None else "",
        "student_name": student.name if student is not None else "",
        "adm_no": student.admission_no if student is not None else "",
        "class_name": student.class_name if student is not None else "",
        "stream": student.stream if student is not None else "",
        "fee_balance": "0.00",
        "fee_paybill": school.fee_paybill or "",
        "fee_account": school.fee_account or "",
        "mean_score": "",
        "mean_grade": "",
        "rank": "",
        "total_marks": "",
        "subject_scores": "",
        "teacher_name": "",
    }

    if student is not None:
        # fee arrears (OneToOne may not exist yet)
        fee = getattr(student, "fee_balance", None)
        if fee is not None:
            variables["fee_balance"] = _money(fee.balance)
        if not variables["fee_account"]:
            variables["fee_account"] = student.admission_no

    summary = (extra.get("summaries") or {}).get(student.pk) if student else None
    if summary is not None:
        mean = (
            round(summary.total_marks / summary.subject_count, 1)
            if summary.subject_count else 0
        )
        variables["mean_score"] = f"{mean:g}"
        variables["mean_grade"] = summary.overall_plv or "-"
        variables["rank"] = str(summary.grade_rank or "-")
        variables["total_marks"] = str(summary.total_marks)
        variables["subject_scores"] = (extra.get("subject_scores") or {}).get(
            student.pk, "",
        )
    return variables


def cost_preview(audience, balance):
    """Pre-flight cost audit numbers shared by preview + send confirmation."""
    info = analyze_many(audience.rendered)
    total = info["units"]
    per_sms = analyze(audience.rendered[0])["units"] if audience.rendered else 0
    return {
        "units_per_sms": per_sms,
        "units_per_sms_max": info["max_units"],
        "total_units": total,
        "encoding": info["encoding"],
        "balance": balance,
        "sufficient_balance": balance >= total,
        "remaining_after": balance - total,
    }


# Re-exported so views can show encoding badges without importing encoding.py.
__all__ = [
    "KNOWN_VARIABLES", "Recipient", "AudienceResult",
    "render_message", "build_audience", "cost_preview",
    "record_opt_out", "active_opted_out",
]
