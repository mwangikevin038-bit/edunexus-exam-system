"""
Exam & Mark Entry Views
========================
Handles teacher mark entry, admin exam management, stream-level and
individual submission reviews, and assessment lock management.
"""

import datetime
import json
import logging
import re
import time
from itertools import pairwise

logger = logging.getLogger("students.exams")

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Avg, Case, Count, F, When
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from .helpers import invalidate_report_caches, drop_stale_exam_summaries

from .constants import (
    JSS_GRADE_CHOICES,
    LOWER_PRIMARY_GRADE_CHOICES,
    OPPOSITE_RELIGION_SUBJECT,
    PRIMARY_GRADE_CHOICES,
    RELIGION_SUBJECTS,
    RELIGION_TAG,
    TERM_CHOICES,
    normalize_exam_display_name,
)
from .helpers import (
    build_analysis_from_snapshot,
    bump_report_cache_version,
    exam_covers_class,
    exam_covers_grade,
    get_performance_level,
    get_religion_aware_student_count,
    get_stream_submission_summary,
    get_subject_level_fast,
    get_subject_marks,
    get_subject_students,
    latest_published_exam,
    to_primary_descriptor,
    upsert_mark,
)
from ..models import (
    AssessmentLock,
    Exam,
    ExamResultSnapshot,
    ExamSummary,
    Grade,
    GradingAssignment,
    GradingScale,
    Mark,
    MarkSubmission,
    Student,
    Subject,
    SubjectAssignment,
    SubjectPaper,
    Teacher,
)
from ..security import (
    get_request_school,
    get_request_school_section,
    get_school_object_or_403,
    rate_limit,
    school_admin_required,
    tenant_read_only_required,
    user_has_main_school_admin_override,
)
from ..security.roles import user_can_mutate_marks
from ..school_scope import get_current_school, get_current_school_section


def _htmx_redirect(request, url):
    """Return HX-Redirect header for HTMX requests, standard redirect otherwise."""
    if request.headers.get('HX-Request'):
        resp = HttpResponse()
        resp['HX-Redirect'] = url
        return resp
    return redirect(url)


def _safe_id(raw):
    """Coerce a request-provided id to a positive int.

    User-tampered or malformed ids (e.g. 'abc') otherwise raise ValueError
    inside ORM filters and turn into HTTP 500s. Returns None when invalid.
    """
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def _get_grading_scale_json():
    """Return the subject grading scale for the current section as a JSON string."""
    school = get_current_school()
    section = get_current_school_section()
    if school and section:
        from .grading_engine import prefetch_school_grading, resolve_scale_fast
        prefetch_school_grading(school)
        scale_data = resolve_scale_fast(school.pk, section, None, subject_id=None)
        if scale_data:
            return json.dumps(scale_data)
    from ..models import GradingConfig
    if section in ('LOWER_PRIMARY', 'PRIMARY'):
        return json.dumps(GradingConfig.get_default_subject_scale(section))
    return json.dumps(GradingConfig.get_default_subject_scale('JSS'))


def _resolve_opposite_religion_subject(school, assignment):
    """Resolve OPPOSITE_RELIGION_SUBJECT code string to a Subject FK instance."""
    opposite_code = OPPOSITE_RELIGION_SUBJECT.get(assignment.subject.code)
    if not opposite_code:
        return None
    return Subject.all_objects.filter(
        school=school, code=opposite_code,
        school_section=assignment.school_section,
        grade=assignment.class_name,
    ).first()


def _get_first_paper_name(school, assignment, exam):
    """Name of the FIRST configured Subject Paper for this subject.

    Legacy marks (saved before papers were configured) carry paper='' and
    belong to the first paper, so the save path can fold them into it.
    """
    if not assignment.subject:
        return ""
    section = (
        'JSS' if exam.school_section == 'JSS'
        else ('UPPER' if exam.sub_section == 'UPPER' else 'LOWER')
    )
    first = SubjectPaper.all_objects.filter(
        school=school, section=section,
        subject_name=assignment.subject.name,
    ).order_by('paper_name').first()
    return first.paper_name if first else ""


def _resolve_teacher_or_admin(request, school):
    """
    Resolve teacher profile for the request user.
    Admins/superusers are checked FIRST and return (None, True) even when a
    Teacher profile is linked to their account — the admin is unrestricted
    across sections/sub-sections and must not be scoped to that profile's
    assignments. For teachers: returns (teacher_instance, False); caller
    should use assignment.teacher_profile for submission lookups.
    Raises PermissionDenied if user is neither.
    """
    if user_has_main_school_admin_override(request.user):
        return None, True
    try:
        teacher = get_school_object_or_403(Teacher, request, user=request.user)
        return teacher, False
    except (PermissionDenied, Http404):
        raise PermissionDenied("Only teachers and school admins may mutate marks.")


@login_required(login_url='login')
@tenant_read_only_required
@rate_limit("mark_entry", max_requests=30, window_seconds=60, methods=["POST"])
def select_exam(request):
    """
    Teacher mark entry screen. Loads the teacher's subject assignments and
    active exams, then processes score submissions for a selected combination.
    """
    if not user_can_mutate_marks(request.user):
        raise PermissionDenied("Only teachers and school admins may enter marks.")

    try:
        teacher = get_school_object_or_403(Teacher, request, user=request.user)
    except (PermissionDenied, Http404):
        messages.error(request, "No teacher profile is linked to this account.")
        return redirect('home_alt')

    assignment_id = request.GET.get('assignment_id') or request.POST.get('assignment_id')
    exam_id = request.GET.get('exam_id') or request.POST.get('exam_id')

    school = get_request_school(request)

    assignments = (
        SubjectAssignment.objects
        .filter(school=school, teacher_profile=teacher, school_section='JSS', is_active=True)
        .select_related('subject', 'teacher_profile__user', 'teacher_profile')
        .order_by('class_name', 'stream', 'subject__code')
    )

    active_exams = Exam.objects.filter(school=school, status='active', school_section='JSS', is_deleted=False).order_by('-created_at')
    # Only surface exams that cover at least one of the teacher's classes
    _teacher_classes = set(assignments.values_list('class_name', flat=True))
    if _teacher_classes:
        from django.db.models import Q
        _class_q = Q(classes=[])
        for _cn in _teacher_classes:
            _class_q |= Q(classes__contains=[_cn])
        active_exams = active_exams.filter(_class_q)
    active_exams = active_exams[:1]

    selected_assignment = None
    selected_exam = None
    students = None
    submission = None
    is_locked = False
    is_submitted = False
    current_maximum_marks = 100

    if assignment_id and exam_id:
        selected_assignment = get_school_object_or_403(
            SubjectAssignment,
            request,
            id=assignment_id,
            teacher_profile=teacher,
        )

        selected_exam = get_school_object_or_403(
            Exam,
            request,
            id=exam_id,
            status='active',
        )

        # The admin scopes each exam to a set of grades (Exam.classes). A
        # crafted URL must not open a mark sheet for a class the exam never
        # covered — e.g. KNEC ASSESSMENT marked for Grade 7+8 only.
        if not exam_covers_class(selected_exam, selected_assignment.class_name):
            messages.error(
                request,
                f"{selected_exam.name} was not created for "
                f"{selected_assignment.class_name}.",
            )
            return _htmx_redirect(request, reverse('select_exam'))

        is_locked = AssessmentLock.all_objects.filter(
            school=school,
            year=selected_exam.year,
            term=selected_exam.term,
            grade=selected_assignment.class_name,
            exam_type=selected_exam.name,
            is_locked=True,
        ).exists()

        submission = MarkSubmission.objects.filter(
            school=school,
            teacher=teacher,
            subject=selected_assignment.subject,
            class_name=selected_assignment.class_name,
            stream=selected_assignment.stream,
            exam_name=selected_exam.name,
            term=selected_exam.term,
            year=selected_exam.year,
            school_section=selected_assignment.school_section,
        ).first()

        is_submitted = submission is not None and submission.status in [
            "submitted",
            "approved",
            "published",
        ]

        existing_mark_for_max = Mark.all_objects.filter(
            school=school,
            subject=selected_assignment.subject,
            term=selected_exam.term,
            exam_type=selected_exam.name,
            year=selected_exam.year,
            class_name=selected_assignment.class_name,
            stream=selected_assignment.stream,
            school_section=selected_assignment.school_section,
        ).first()

        if existing_mark_for_max:
            current_maximum_marks = existing_mark_for_max.maximum_marks or 100

        # ================================================================
        # CHANGE 1 — Smart student filtering for IRE/CRE/HRE
        # First time: show all students
        # Subsequent times: show only tagged students
        # ================================================================
        students = get_subject_students(
            selected_assignment.class_name,
            selected_assignment.stream,
            selected_assignment.subject,
        )

        # Batch-fetch all existing marks in ONE query instead of N queries
        student_ids = [s.id for s in students]
        existing_marks_qs = Mark.all_objects.filter(
            student_id__in=student_ids,
            subject=selected_assignment.subject,
            term=selected_exam.term,
            exam_type=selected_exam.name,
            year=selected_exam.year,
            school=school,
            school_section=selected_assignment.school_section,
            sub_section=selected_assignment.sub_section,
        )
        marks_by_student = {m.student_id: m for m in existing_marks_qs}

        for student in students:
            existing = marks_by_student.get(student.id)

            if existing:
                if existing.is_absent:
                    student.current_score = "AB"
                    student.current_points = 0
                    student.current_percentage = "AB"
                elif existing.raw_score is not None:
                    student.current_score = existing.raw_score
                    student.current_points = existing.points
                    student.current_percentage = existing.score
                else:
                    student.current_score = existing.score
                    student.current_points = existing.points
                    student.current_percentage = existing.score
            else:
                student.current_score = ""
                student.current_points = ""
                student.current_percentage = ""

        if request.method == 'POST':
            if is_locked:
                messages.error(request, "This assessment sheet is locked by admin.")
                return _htmx_redirect(request,
                    f"{request.path}?assignment_id={selected_assignment.id}&exam_id={selected_exam.id}"
                )

            if is_submitted:
                messages.error(request, "This sheet has already been submitted and cannot be edited. Ask the admin to return it first.")
                return _htmx_redirect(request,
                    f"{request.path}?assignment_id={selected_assignment.id}&exam_id={selected_exam.id}"
                )

            try:
                maximum_marks = int(request.POST.get('maximum_marks', current_maximum_marks))
            except (ValueError, TypeError):
                maximum_marks = current_maximum_marks
            if maximum_marks <= 0:
                maximum_marks = current_maximum_marks or 100

            # ============================================================
            # PHASE 1 — Collect all input data in a single pass (zero DB)
            # ============================================================
            missing_students = []
            is_religion = selected_assignment.subject.code in RELIGION_SUBJECTS
            religion_tag = RELIGION_TAG.get(selected_assignment.subject.code, '') if is_religion else ''
            opposite_religion = _resolve_opposite_religion_subject(school, selected_assignment) if is_religion else None
            religion_student_ids = []
            opposite_religion_student_ids = []

            raw_inputs = []
            for student in students:
                value = request.POST.get(f'score_{student.id}', '').strip()

                if not value:
                    missing_students.append(student.name)
                    raw_inputs.append((student, None))
                    continue

                if value.upper() == "AB":
                    raw_inputs.append((student, "AB"))
                    if is_religion:
                        religion_student_ids.append(student.id)
                    continue

                parse_status, raw_score, parse_error = _parse_mark_score(value, maximum_marks)
                if parse_status != 'score':
                    messages.error(request, f"{student.name}: {parse_error or 'Use a whole number or AB.'}")
                    return _htmx_redirect(request,
                        f"{request.path}?assignment_id={selected_assignment.id}&exam_id={selected_exam.id}"
                    )

                raw_inputs.append((student, raw_score))

            # Validate before touching DB — religion subjects allow blanks
            if missing_students and not is_religion:
                messages.error(request, "Please enter a score or AB for every learner before submitting.")
                return _htmx_redirect(request,
                    f"{request.path}?assignment_id={selected_assignment.id}&exam_id={selected_exam.id}"
                )

            # ============================================================
            # PHASE 2 — Atomic bulk write: transaction.atomic + bulk_update
            # ============================================================
            deleted_count = 0
            saved_count = 0

            # ── Pre-fetch grading scale + HMAC key (single queries) ────
            from .grading_engine import prefetch_school_grading, resolve_scale_fast
            prefetch_school_grading(school)
            subject_id = selected_assignment.subject.id if selected_assignment.subject else None
            grading_scale = resolve_scale_fast(
                school.pk, selected_assignment.school_section, selected_assignment.sub_section,
                subject_id=subject_id,
            )
            from ..security.integrity import compute_mark_checksum

            from django.db import DatabaseError as _DBConcurrencyError
            try:
                with transaction.atomic():
                    existing_marks = {
                        m.student_id: m for m in Mark.all_objects.select_for_update(
                            nowait=True,
                        ).filter(
                            subject=selected_assignment.subject,
                            term=selected_exam.term,
                            exam_type=selected_exam.name,
                            year=selected_exam.year,
                            school=school,
                            school_section=selected_assignment.school_section,
                            sub_section=selected_assignment.sub_section,
                        ).select_related('student', 'subject')
                    }

                    marks_to_create = []
                    marks_to_update = []
                    ids_to_delete = []

                    for student, value in raw_inputs:
                        existing = existing_marks.get(student.id)

                        if value is None:
                            if existing:
                                ids_to_delete.append(existing.id)
                                deleted_count += 1
                            continue

                        if value == "AB":
                            if existing:
                                existing.raw_score = None
                                existing.maximum_marks = maximum_marks
                                existing.score = 0
                                existing.is_absent = True
                                existing.performance_level = 'AB'
                                existing.points = 0
                                existing.integrity_checksum = compute_mark_checksum(existing)
                                marks_to_update.append(existing)
                            else:
                                new_mark = Mark(
                                    school=school,
                                    student=student,
                                    subject=selected_assignment.subject,
                                    term=selected_exam.term,
                                    exam_type=selected_exam.name,
                                    year=selected_exam.year,
                                    school_section=selected_assignment.school_section,
                                    sub_section=selected_assignment.sub_section,
                                    raw_score=None,
                                    maximum_marks=maximum_marks,
                                    score=0,
                                    is_absent=True,
                                    performance_level='AB',
                                    points=0,
                                )
                                new_mark.integrity_checksum = compute_mark_checksum(new_mark)
                                marks_to_create.append(new_mark)
                            saved_count += 1
                            continue

                        if is_religion and opposite_religion:
                            opposite_religion_student_ids.append(student.id)

                        score = round((value / maximum_marks) * 100)

                        # Compute grading from percentage
                        if grading_scale:
                            perf_level, perf_points = get_subject_level_fast(score, grading_scale)
                        else:
                            perf_level, perf_points = '-', 0

                        if existing:
                            existing.raw_score = value
                            existing.maximum_marks = maximum_marks
                            existing.score = score
                            existing.is_absent = False
                            existing.performance_level = perf_level
                            existing.points = perf_points
                            existing.integrity_checksum = compute_mark_checksum(existing)
                            marks_to_update.append(existing)
                        else:
                            new_mark = Mark(
                                school=school,
                                student=student,
                                subject=selected_assignment.subject,
                                term=selected_exam.term,
                                exam_type=selected_exam.name,
                                year=selected_exam.year,
                                school_section=selected_assignment.school_section,
                                sub_section=selected_assignment.sub_section,
                                raw_score=value,
                                maximum_marks=maximum_marks,
                                score=score,
                                is_absent=False,
                                performance_level=perf_level,
                                points=perf_points,
                            )
                            new_mark.integrity_checksum = compute_mark_checksum(new_mark)
                            marks_to_create.append(new_mark)
                        saved_count += 1

                    if ids_to_delete:
                        from ..security.protection import backup_marks_before_delete
                        backup_marks_before_delete(
                            Mark.all_objects.filter(id__in=ids_to_delete),
                            reason="select_exam: marks replaced by teacher submission",
                            request=request,
                        )
                        # Audit: log deletes
                        from students.models import MarkAuditLog
                        _del_marks = list(Mark.all_objects.filter(id__in=ids_to_delete).values(
                            'student_id', 'subject_id', 'score', 'raw_score', 'is_absent', 'term', 'year', 'exam_type',
                        ))
                        _all_audit = [
                            MarkAuditLog(
                                actor=request.user if request.user.is_authenticated else None,
                                school=school, action='delete',
                                student_id=m['student_id'], subject_id=m['subject_id'],
                                term=m['term'], year=m['year'], exam_type=m['exam_type'] or '',
                                old_raw_score=m['raw_score'], old_score=m['score'], old_is_absent=m['is_absent'],
                            ) for m in _del_marks
                        ]
                        Mark.all_objects.filter(id__in=ids_to_delete).delete()
                    else:
                        _all_audit = []
                    if marks_to_create:
                        Mark.all_objects.bulk_create(marks_to_create, batch_size=250)
                        # Audit: log creates
                        from students.models import MarkAuditLog
                        _all_audit += [
                            MarkAuditLog(
                                actor=request.user if request.user.is_authenticated else None,
                                school=school, action='create',
                                student_id=m.student_id, subject_id=m.subject_id,
                                term=m.term, year=m.year, exam_type=m.exam_type or '',
                                new_raw_score=m.raw_score, new_score=m.score, new_is_absent=m.is_absent,
                                new_performance_level=m.performance_level,
                            ) for m in marks_to_create
                        ]
                    if _all_audit:
                        MarkAuditLog.objects.bulk_create(_all_audit, batch_size=250)
                    if marks_to_update:
                        Mark.all_objects.bulk_update(
                            marks_to_update,
                            ['raw_score', 'maximum_marks', 'score', 'is_absent',
                             'performance_level', 'points', 'integrity_checksum'],
                            batch_size=250,
                        )

                    # ============================================================
                    # PHASE 3 — Post-atomic side effects (inside transaction)
                    # ============================================================
                    if religion_student_ids:
                        Student.all_objects.filter(id__in=religion_student_ids).update(religion=religion_tag)

                    if opposite_religion and opposite_religion_student_ids:
                        Mark.all_objects.filter(
                            school=school,
                            student_id__in=opposite_religion_student_ids,
                            subject=opposite_religion,
                            term=selected_exam.term,
                            exam_type=selected_exam.name,
                            year=selected_exam.year,
                            school_section=selected_assignment.school_section,
                            sub_section=selected_assignment.sub_section,
                        ).delete()

                    # Only create MarkSubmission when marks were actually saved
                    if marks_to_create or marks_to_update or ids_to_delete:
                        MarkSubmission.objects.update_or_create(
                            school=school,
                            teacher=teacher,
                            subject=selected_assignment.subject,
                            class_name=selected_assignment.class_name,
                            stream=selected_assignment.stream,
                            exam_name=selected_exam.name,
                            term=selected_exam.term,
                            year=selected_exam.year,
                            school_section=selected_assignment.school_section,
                            sub_section=selected_assignment.sub_section,
                            defaults={
                                "status": "submitted",
                                "admin_note": "",
                                "reviewed_at": None,
                                "published_at": None,
                                "published_by": None,
                            }
                        )

            except _DBConcurrencyError:
                messages.warning(request, "This subject is being edited by another user. Please wait a moment and try again.")
                return _htmx_redirect(request,
                    f"{request.path}?assignment_id={selected_assignment.id}&exam_id={selected_exam.id}"
                )

            messages.success(request, f"{saved_count} learner records submitted successfully." + (f" {deleted_count} mark(s) cleared." if deleted_count else ""))
            invalidate_report_caches(
                school.pk, selected_assignment.class_name, selected_assignment.stream,
                selected_exam.year, selected_exam.term, selected_exam.name,
            )
            return _htmx_redirect(request,
                f"{request.path}?assignment_id={selected_assignment.id}&exam_id={selected_exam.id}"
            )

    exam_rows = []

    # ==================================================================
    # PRE-COMPUTE — Religion existence + student pool (1 query)
    # ==================================================================
    religion_exists = {}
    total_eligible = {}
    if active_exams:
        unique_streams = {(a.class_name, a.stream) for a in assignments}
        student_rels = Student.all_objects.filter(school=school).values_list(
            'class_name', 'stream', 'religion',
        )
        rel_set = set()
        pool = {}
        for cn, st, rel in student_rels:
            rel_set.add((cn, st, rel))
            pool.setdefault((cn, st), []).append(rel)

        for cn, st in unique_streams:
            for code in RELIGION_SUBJECTS:
                religion_exists[(cn, st, code)] = (cn, st, RELIGION_TAG.get(code, '')) in rel_set

        for a in assignments:
            key = (a.class_name, a.stream, a.subject.code)
            rels = pool.get((a.class_name, a.stream), [])
            if a.subject.code in RELIGION_SUBJECTS and religion_exists.get(key):
                tag = RELIGION_TAG.get(a.subject.code, '')
                total_eligible[key] = sum(1 for r in rels if r == tag)
            else:
                total_eligible[key] = len(rels)

    # ==================================================================
    # AGGREGATION — Marks counts in 1 query instead of N×M
    # ==================================================================
    marks_agg = {}
    if active_exams:
        agg_filters = Q(student__school=school)
        exam_q = Q()
        for exam in active_exams:
            exam_q |= Q(term=exam.term, exam_type=exam.name, year=exam.year)
        agg_filters &= exam_q

        agg_rows = (
            Mark.all_objects
            .filter(agg_filters)
            .values(
                'class_name', 'stream', 'subject_id',
                'school_section', 'sub_section',
            )
            .annotate(
                captured=Count('id'),
                absent=Count('id', filter=Q(is_absent=True)),
            )
        )
        for row in agg_rows:
            marks_agg[(
                row['class_name'], row['stream'],
                row['subject_id'], row['school_section'], row['sub_section'],
            )] = (row['captured'], row['absent'])

    # ==================================================================
    # SUBMISSIONS — Batch-fetch (1 query)
    # ==================================================================
    all_submissions_qs = MarkSubmission.objects.filter(
        teacher=teacher,
        school=school,
    )
    if active_exams:
        exam_q = Q()
        for exam in active_exams:
            exam_q |= Q(exam_name=exam.name, term=exam.term, year=exam.year)
        all_submissions_qs = all_submissions_qs.filter(exam_q)
    submission_map = {
        (sub.subject_id, sub.class_name, sub.stream, sub.exam_name, sub.term, sub.year, sub.school_section, sub.sub_section): sub
        for sub in all_submissions_qs
    }

    # ==================================================================
    # BUILD ROWS — Pure Python, zero DB queries
    # ==================================================================
    for exam in active_exams:
        for assignment in assignments:
            # active_exams only requires the exam to cover at least ONE of
            # the teacher's classes; a teacher spanning grades 7/8/9 would
            # otherwise get a Grade 9 row for an exam scoped to 7+8 only.
            if not exam_covers_class(exam, assignment.class_name):
                continue
            akey = (
                assignment.class_name, assignment.stream,
                assignment.subject_id, assignment.school_section,
                assignment.sub_section,
            )
            captured_count, absent_count = marks_agg.get(akey, (0, 0))
            total_students = total_eligible.get(
                (assignment.class_name, assignment.stream, assignment.subject.code), 0
            )
            missing_count = max(total_students - captured_count, 0)

            sub_key = (assignment.subject_id, assignment.class_name, assignment.stream, exam.name, exam.term, exam.year, assignment.school_section, assignment.sub_section)
            row_submission = submission_map.get(sub_key)

            status_label = "Not Started"
            status_key = "not_started"

            if row_submission and row_submission.status == "returned":
                status_label = "Returned"
                status_key = "returned"
            elif row_submission and row_submission.status == "approved":
                status_label = "Approved"
                status_key = "approved"
            elif row_submission and row_submission.status == "published":
                status_label = "Published"
                status_key = "published"
            elif row_submission and row_submission.status == "submitted":
                status_label = "Submitted"
                status_key = "submitted"
            elif captured_count == 0:
                status_label = "Not Started"
                status_key = "not_started"
            elif missing_count == 0:
                status_label = "Ready"
                status_key = "ready"
            else:
                status_label = "In Progress"
                status_key = "in_progress"

            exam_rows.append({
                "exam": exam,
                "assignment": assignment,
                "status": status_label,
                "status_label": status_label,
                "status_key": status_key,
                "submission": row_submission,
            })

    exam_rows.sort(key=lambda r: (r['assignment'].class_name, r['assignment'].stream, r['exam'].name))

    is_htmx = request.headers.get('HX-Request') == 'true'
    template_name = 'students/select_exam_details_partial.html' if is_htmx else 'students/select_exam_details.html'
    
    return render(request, template_name, {
        'teacher': teacher,
        'exam_rows': exam_rows,
        'selected_assignment': selected_assignment,
        'selected_exam': selected_exam,
        'students': students,
        'is_locked': is_locked,
        'is_submitted': is_submitted,
        'submission': submission,
        'current_maximum_marks': current_maximum_marks,
        'grading_mode': 'jss',
        'grading_scale_json': _get_grading_scale_json(),
        'back_url': 'select_exam',
        'back_label': 'Back to assessments',
        'section': 'JSS',
        'is_admin_view': user_has_main_school_admin_override(request.user),
    })

def _get_available_grades(school, section, active_sub):
    """Return grades filtered to the current section/sub-section."""
    from ..models import Grade
    db_section = 'PRIMARY' if section in ('LOWER_PRIMARY', 'UPPER_PRIMARY', 'PRIMARY') else section
    qs = Grade.all_objects.filter(school=school, school_section=db_section)
    if section == 'LOWER_PRIMARY':
        qs = qs.filter(sub_section='LOWER')
    elif section == 'UPPER_PRIMARY':
        qs = qs.filter(sub_section='UPPER')
    elif active_sub:
        qs = qs.filter(sub_section=active_sub)
    return qs.order_by('order')


def auto_close_exam_if_released(exam, school):
    """Close an exam the moment every covered class's results are Released.

    Manual close/reopen was removed — the system closes exams by itself
    once all submissions for all covered classes are published. Returns
    True when this call flipped the exam to closed.
    """
    if exam.status == 'closed':
        return False

    subs = MarkSubmission.all_objects.filter(
        school=school, exam_name=exam.name, term=exam.term, year=exam.year,
        school_section=exam.school_section, sub_section=exam.sub_section,
    )
    if not subs.exists() or subs.exclude(status='published').exists():
        return False  # nothing yet, or something still pending

    # Every class the exam covers must actually have published results —
    # a class that never sat is not "Released".
    covered = list(exam.classes or [])
    if not covered:
        covered = [
            g.name for g in Grade.all_objects.filter(
                school=school, school_section=exam.school_section,
            )
            if not exam.sub_section or g.sub_section == exam.sub_section
        ]
    published_classes = set(
        subs.filter(status='published').values_list('class_name', flat=True)
    )
    if any(c not in published_classes for c in covered):
        return False

    exam.status = 'closed'
    exam.closed_at = timezone.now()
    exam.save(update_fields=['status', 'closed_at', 'integrity_checksum'])
    return True


@login_required(login_url='login')
@school_admin_required
def send_results(request):
    """Send Results — a page inside the Exams section (the target's layout).

    Reached from Manage Exams. It deliberately lives under /school-admin/exams/
    with the Exams sub-nav so the admin is never bounced to Messages.
    """
    school = get_request_school(request)
    if not school:
        messages.error(request, "School context required.")
        return redirect("manage_exams")

    exam_id = _safe_id(request.GET.get("exam_id"))
    class_name = (request.GET.get("class_name") or "").strip()

    exam = (
        Exam.all_objects.filter(school=school, id=exam_id, is_deleted=False).first()
        if exam_id else None
    )
    if not exam:
        messages.error(request, "Assessment not found.")
        return redirect("manage_exams")

    if not class_name or not exam_covers_class(exam, class_name):
        messages.error(
            request,
            f"{exam.name} was not created for {class_name or 'that class'}.",
        )
        return redirect("manage_exams")

    # "Grade 10" → "10": the target's radio reads "All Grade 10 students"
    grade_number = re.search(r"\d+", class_name)
    grade_number = grade_number.group() if grade_number else class_name

    context = {
        "exam": exam,
        # RAW name — the target prints the exam as stored (e.g. "END TERM 3")
        "exam_name": exam.name,
        "class_name": class_name,
        "grade_number": grade_number,
        "heading": (
            f"Send Results \u2013 {class_name} \u2013 {exam.name} "
            f"\u2013 ({exam.year} {exam.term})"
        ),
    }
    return render(request, "students/send_results.html", context)


@login_required(login_url='login')
@school_admin_required
def manage_exams(request):
    """
    Admin workspace for creating exams and monitoring teacher submissions.
    Uses the existing Manage Exams sidebar item. No extra sidebar link needed.
    """
    current_year = datetime.date.today().year
    # Only four tabs exist. Anything else (hand-typed or stale bookmarked
    # ?tab=...) falls back to the list instead of leaking into the
    # per-tab form-recovery logic below.
    active_tab = request.GET.get('tab', 'manage') or 'manage'
    if active_tab not in ('manage', 'create', 'grading', 'deleted'):
        active_tab = 'manage'

    from ..models import Grade

    school = get_request_school(request)
    if not school:
        messages.error(request, "School context is required.")
        return redirect('welcome_page')

    status_choices = getattr(
        Exam,
        "STATUS_CHOICES",
        [
            ("draft", "Draft"),
            ("active", "Active"),
            ("closed", "Closed"),
        ],
    )

    # -----------------------------
    # Create / update / toggle exams
    # -----------------------------
    if request.method == "POST":
        action_type = request.POST.get("action_type")

        if action_type == "create_exam":
            exam_name = re.sub(r"\s+", " ", request.POST.get("exam_name", "")).strip()
            term = request.POST.get("term")
            try:
                year = int(request.POST.get("year") or current_year)
            except (TypeError, ValueError):
                messages.error(request, "Invalid year value.")
                return redirect(reverse('manage_exams') + '?tab=create')
            status = request.POST.get("status", "active")
            selected_classes = request.POST.getlist("selected_classes")

            def _create_prefill():
                return {
                    'name': exam_name,
                    'term': term if term in TERM_CHOICES else '',
                    'year': year if 2000 <= year <= 2100 else current_year,
                    'status': status if status in ('draft', 'active') else 'active',
                    'classes': [str(c) for c in selected_classes],
                }

            def _create_error(err_msg):
                """Reject bad input WITHOUT wiping what the user typed.

                The stash is re-injected into the form on the next GET so a
                rejected submit never loses the entered name/term/classes.
                """
                messages.error(request, err_msg)
                request.session['create_prefill'] = _create_prefill()
                url = reverse('manage_exams') + '?tab=create'
                if 2000 <= year <= 2100:
                    url += f'&year={year}'
                return redirect(url)

            valid_terms = TERM_CHOICES
            if term not in valid_terms:
                return _create_error(f"Invalid term. Must be one of: {', '.join(valid_terms)}.")

            valid_statuses = ['draft', 'active']
            if status not in valid_statuses:
                return _create_error("Invalid status. Must be 'draft' or 'active'.")

            if not exam_name or not term or not year:
                return _create_error("Please provide assessment name, term, and year.")

            # Exam.name is varchar(50): past the limit PostgreSQL raises
            # DataError and the request dies with a 500.
            if len(exam_name) > 50:
                return _create_error(
                    f"Assessment name is too long ({len(exam_name)} characters). Maximum is 50."
                )

            # Exam.year is an int4 — absurd values overflow the column.
            if not (2000 <= year <= 2100):
                return _create_error("Year must be between 2000 and 2100.")

            if not selected_classes:
                return _create_error("Please select at least one class.")

            # Group selected classes by (school_section, sub_section) using Grade model fields
            grade_map = {
                g.name: g for g in Grade.all_objects.filter(school=school, name__in=selected_classes)
            }
            unknown = list(dict.fromkeys(c for c in selected_classes if c not in grade_map))
            if unknown:
                return _create_error(
                    "Unknown class selection: " + ", ".join(unknown)
                    + ". Refresh the page and try again."
                )
            section_groups = {}
            for class_name in selected_classes:
                grade_obj = grade_map[class_name]
                key = (grade_obj.school_section, grade_obj.sub_section)
                section_groups.setdefault(key, []).append(class_name)

            created_count = 0
            skipped_count = 0
            created_sections = []

            # Match ONLY on casefold + collapsed whitespace of the typed name.
            # The display normalizer collapses every "end"/"final"/"mid"/"opener"
            # name onto one canonical label — using it here made "End Term
            # Assessment 2" silently merge into the old "End of Term Assessment"
            # (often already closed) instead of creating a new exam.
            def _soft_name_key(name):
                return re.sub(r"\s+", " ", str(name or '')).strip().casefold()

            target_norm = _soft_name_key(exam_name)

            def _name_matches(existing_name):
                return _soft_name_key(existing_name) == target_norm

            def _section_label(sec, sub):
                if sec == 'JSS':
                    return 'Junior Secondary'
                if sub == 'LOWER':
                    return 'Lower Primary'
                if sub == 'UPPER':
                    return 'Upper Primary'
                return 'Primary'

            def _class_sort(names):
                def _key(n):
                    m = re.search(r'\d+', str(n))
                    return int(m.group()) if m else 99
                return sorted(names or [], key=_key)

            # ── Collision pre-flight ────────────────────────────────────
            # (name, term, year, section, sub-section) is a DB unique
            # constraint, so a name already used in one section can never
            # become a second row there. Classes must stay independent, so
            # instead of silently unioning them onto the existing exam (or
            # letting a closed twin turn the create into an IntegrityError
            # 500), report every clash up front and create nothing.
            # Cross-section reuse stays allowed: each section keeps its own
            # row and its own class list.
            collisions = []
            for (exam_db_section, exam_sub_section), classes in section_groups.items():
                clash = next(
                    (
                        e for e in Exam.all_objects.filter(
                            school=school, term=term, year=year,
                            school_section=exam_db_section,
                            sub_section=exam_sub_section,
                        ) if _name_matches(e.name)
                    ),
                    None,
                )
                if not clash:
                    continue
                wanted = _class_sort(classes)
                have = _class_sort(clash.classes)
                where = _section_label(exam_db_section, exam_sub_section)
                if clash.is_deleted:
                    collisions.append(
                        f"'{exam_name}' already exists in the Deleted Exams tab "
                        f"for {where} ({term} {year}). Restore it from there instead."
                    )
                elif have != wanted:
                    have_txt = ', '.join(have) if have else 'all grades in this section'
                    collisions.append(
                        f"'{exam_name}' already exists in {where} for {term} {year}, scoped "
                        f"to {have_txt} (status: {clash.status}). Pick a different name, or "
                        f"edit that assessment to cover {', '.join(wanted)}."
                    )
            if collisions:
                return _create_error(' '.join(collisions))

            for (exam_db_section, exam_sub_section), classes in section_groups.items():
                section_label = exam_db_section + (f' ({exam_sub_section})' if exam_sub_section else '')
                # Identical scope already exists — nothing to create and
                # nothing to change.
                existing_same = next(
                    (
                        e for e in Exam.all_objects.filter(
                            school=school, term=term, year=year,
                            school_section=exam_db_section,
                            sub_section=exam_sub_section, is_deleted=False,
                        ) if _name_matches(e.name)
                        and _class_sort(e.classes) == _class_sort(classes)
                    ),
                    None,
                )
                if existing_same:
                    skipped_count += 1
                    continue

                Exam.all_objects.create(
                    school=school, name=exam_name, term=term, year=year,
                    school_section=exam_db_section, sub_section=exam_sub_section,
                    status=status, classes=_class_sort(classes),
                )
                created_count += 1
                created_sections.append(section_label)

            if created_count:
                # A new scoped exam changes every grade's exam dropdown —
                # drop the cached per-grade exam lists so the scoped filter
                # takes effect immediately, not at TTL expiry.
                from .students_mgmt import invalidate_score_sheet_caches
                invalidate_score_sheet_caches(school.pk)

                request.session.pop('create_prefill', None)
                msg = f"Assessment created for: {', '.join(created_sections)}."
                if skipped_count:
                    msg += f" {skipped_count} section(s) already existed."
                messages.success(request, msg)
                return redirect(reverse('manage_exams') + f'?tab=manage&year={year}')
            else:
                # Nothing new — hand the typed values back so the user can
                # adjust them instead of retyping from scratch.
                request.session['create_prefill'] = _create_prefill()
                messages.info(request, "All selected assessments already exist.")
                return redirect(reverse('manage_exams') + f'?tab=create&year={year}')

        if action_type == "save_grading_config":
            grading_name = request.POST.get("grading_name", "").strip()
            lows = request.POST.getlist("low[]")
            highs = request.POST.getlist("high[]")
            grades_list = request.POST.getlist("grade[]")
            points_list = request.POST.getlist("points[]")

            def _grading_stash():
                """Keep the submitted grid so a rejected save re-opens the
                form with everything the user typed, instead of an empty one."""
                rows = []
                for i in range(len(grades_list)):
                    rows.append([
                        lows[i] if i < len(lows) else '',
                        highs[i] if i < len(highs) else '',
                        grades_list[i],
                        points_list[i] if i < len(points_list) else '',
                    ])
                request.session['grading_prefill'] = {
                    'name': grading_name,
                    'section': request.POST.get("school_section", "JSS"),
                    'subject': request.POST.get("subject", ""),
                    'rows': rows,
                }

            def _grading_error(err_msg):
                messages.error(request, err_msg)
                _grading_stash()
                return redirect(reverse('manage_exams') + '?tab=grading')

            if not grading_name:
                return _grading_error("Please provide a grading system name.")
            if len(grading_name) > 100:
                return _grading_error("Grading system name must be 100 characters or fewer.")

            def _parse_grid_int(raw, default):
                # int() on a value like '--5' raises; treat unparseable input
                # as the default instead of crashing with a 500.
                try:
                    return int(str(raw).strip())
                except (TypeError, ValueError):
                    return default

            _scale = []
            for i in range(len(grades_list)):
                grade = grades_list[i].strip() if i < len(grades_list) else ''
                pts = _parse_grid_int(points_list[i] if i < len(points_list) else None, 0)
                low_val = _parse_grid_int(lows[i] if i < len(lows) else None, 0)
                high_val = _parse_grid_int(highs[i] if i < len(highs) else None, 100)
                if grade:
                    _scale.append({
                        "level": grade,
                        "min_score": low_val,
                        "max_score": high_val,
                        "points": pts,
                    })

            if not _scale:
                return _grading_error("Please add at least one grading level.")

            # Every level needs a sane range: min <= max, and no score may
            # fall into two levels (empty min/max fields silently become
            # 0/100 on every row and used to save overlapping garbage).
            for row in _scale:
                if row["min_score"] > row["max_score"]:
                    return _grading_error(
                        f"Invalid range for '{row['level']}': "
                        f"minimum ({row['min_score']}) is greater than maximum ({row['max_score']})."
                    )
                if row["min_score"] < 0 or row["max_score"] > 100:
                    return _grading_error(
                        f"Invalid range for '{row['level']}': scores must be between 0 and 100."
                    )
                if row["points"] < 0:
                    return _grading_error(f"Points for '{row['level']}' cannot be negative.")
            ordered_ranges = sorted((r["min_score"], r["max_score"]) for r in _scale)
            for (lo1, hi1), (lo2, hi2) in pairwise(ordered_ranges):
                if lo2 <= hi1:
                    return _grading_error(
                        f"Grading ranges overlap: {lo2}–{min(hi1, hi2)} belongs to "
                        "more than one level. Adjust the min/max values."
                    )

            from ..models import GradingConfig, GradingScale, GradingAssignment
            raw_subject = request.POST.get("subject", "").strip()
            raw_section = request.POST.get("school_section", "JSS")

            # Map form values to DB values
            if raw_section == 'PRIMARY_UPPER':
                school_section = 'PRIMARY'
                sub_section = 'UPPER'
            elif raw_section == 'PRIMARY_LOWER':
                school_section = 'PRIMARY'
                sub_section = 'LOWER'
            else:
                school_section = raw_section
                sub_section = request.POST.get("sub_section") or None

            # Section key used by GradingConfig.get_default_total_scale()
            if raw_section == 'PRIMARY_LOWER':
                total_section = 'LOWER_PRIMARY'
            elif raw_section in ('PRIMARY_UPPER', 'PRIMARY'):
                total_section = 'PRIMARY'
            else:
                total_section = 'JSS'

            subject_obj = None
            if raw_subject:
                subject_pk = _safe_id(raw_subject)
                if subject_pk is None:
                    return _grading_error("Invalid subject selection.")
                subject_obj = Subject.all_objects.filter(school=school, id=subject_pk).first()
                if not subject_obj:
                    return _grading_error("Invalid subject selection.")
                if (
                    subject_obj.school_section != school_section
                    or (sub_section and (subject_obj.sub_section or None) != sub_section)
                ):
                    return _grading_error("The selected subject does not belong to the chosen section.")

            existing_scale = GradingScale.objects.filter(school=school, name=grading_name).first()
            # The slot (section, sub-section, subject) holds exactly one
            # assignment. update_or_create on an occupied slot used to silently
            # REBIND it to a brand-new scale, orphaning the previous one with
            # no warning. Only the scale that already owns the slot may update
            # it; any other name must delete the occupant first.
            slot_assignment = GradingAssignment.objects.filter(
                school=school, school_section=school_section,
                sub_section=sub_section, subject=subject_obj,
            ).select_related('grading_scale').first()
            if slot_assignment and slot_assignment.grading_scale_id != (existing_scale.id if existing_scale else None):
                return _grading_error(
                    f"This section already uses the grading system "
                    f"'{slot_assignment.grading_scale.name}'. Delete that one "
                    "first, or re-save using its exact name to update it in place."
                )
            if existing_scale:
                # Re-using a name is an UPDATE of that scale — but only when
                # the target slot already owns it. Saving the same name for a
                # different section/subject used to silently mutate the scale
                # that other assignments still point at.
                conflicting = GradingAssignment.objects.filter(
                    school=school, grading_scale=existing_scale,
                ).exclude(
                    school_section=school_section,
                    sub_section=sub_section,
                    subject=subject_obj,
                ).exists()
                if conflicting:
                    return _grading_error(
                        f"A grading system named '{grading_name}' is already used "
                        "for a different section or subject. Choose a different name."
                    )
                existing_scale.subject_scale = _scale
                if not existing_scale.total_scale:
                    # This form only submits a subject scale. Without a
                    # total_scale every overall level (and the comment box the
                    # report card picks from it) resolves to NO CONFIG '-'.
                    existing_scale.total_scale = GradingConfig.get_default_total_scale(total_section)
                existing_scale.save()
                messages.success(request, "Grading system updated successfully.")
            else:
                existing_scale = GradingScale.objects.create(
                    school=school,
                    name=grading_name,
                    subject_scale=_scale,
                    total_scale=GradingConfig.get_default_total_scale(total_section),
                )
                messages.success(request, "Grading system created successfully.")

            GradingAssignment.objects.update_or_create(
                school=school,
                school_section=school_section,
                sub_section=sub_section,
                subject=subject_obj,
                defaults={'grading_scale': existing_scale},
            )
            from .grading_engine import refresh_school_grading
            refresh_school_grading(school)
            from .helpers import (
                invalidate_school_grade_caches,
                regrade_exam_summaries_for_school,
                regrade_marks_for_school,
            )
            invalidate_school_grade_caches(school.pk)
            regrade_marks_for_school(school, section=school_section)
            regrade_exam_summaries_for_school(school)
            request.session.pop('grading_prefill', None)
            return redirect(reverse('manage_exams') + '?tab=grading')

        if action_type == "delete_grading_config":
            config_id = _safe_id(request.POST.get("config_id"))
            if not config_id:
                messages.error(request, "Grading system not found.")
                return redirect(reverse('manage_exams') + '?tab=grading')

            from ..models import GradingAssignment, GradingScale
            from .grading_engine import (
                refresh_school_grading,
                track_assignment_keys,
            )
            from .helpers import (
                invalidate_school_grade_caches,
                regrade_exam_summaries_for_school,
                regrade_marks_for_school,
            )
            assignment = GradingAssignment.objects.filter(school=school, id=config_id).first()
            if assignment:
                scale = assignment.grading_scale
                del_section = assignment.school_section
                # Register the key first: once the row is gone nothing can
                # reconstruct it, so it would stay in Redis for 24h.
                track_assignment_keys([assignment])
                assignment.delete()
                if not scale.assignments.exists():
                    scale.delete()
                refresh_school_grading(school)
                invalidate_school_grade_caches(school.pk)
                regrade_marks_for_school(school, section=del_section)
                regrade_exam_summaries_for_school(school)
                messages.success(request, "Grading system deleted.")
            else:
                messages.error(request, "Grading system not found.")
            return redirect(reverse('manage_exams') + '?tab=grading')

        # NOTE: manual close/reopen is gone — exams close themselves the
        # moment every covered class's results are Released
        # (auto_close_exam_if_released).

        if action_type == "delete_exam":
            exam_id = _safe_id(request.POST.get("exam_id"))
            delete_class = request.POST.get("class_name", "").strip()
            exam = Exam.all_objects.filter(school=school, id=exam_id, is_deleted=False).first() if exam_id else None
            if not exam:
                messages.error(request, "Assessment not found.")
                post_year = request.POST.get('year') or request.GET.get('year')
                redir = reverse('manage_exams') + '?tab=manage'
                if post_year:
                    redir += f'&year={post_year}'
                return redirect(redir)

            if exam.status == 'closed':
                messages.error(request, "This assessment's results have been released — it is closed and can no longer be deleted.")
                post_year = request.POST.get('year') or request.GET.get('year')
                redir = reverse('manage_exams') + '?tab=manage'
                if post_year:
                    redir += f'&year={post_year}'
                return redirect(redir)

            from ..security.protection import backup_marks_before_delete

            with transaction.atomic():
                # (class, year, term, assessment) cache keys to evict once the
                # transaction commits — a merged multi-exam delete must key each
                # sibling's own year/term/name, never the primary exam's.
                affected_cache_keys = set()

                if delete_class:
                    # ── PER-CLASS DELETE ──────────────────────────────────
                    # Remove only this class from the exam.  The exam row
                    # stays alive unless this was the last remaining class.
                    base_mark_q = {
                        'school': school, 'exam_type': exam.name,
                        'term': exam.term, 'year': exam.year,
                        'school_section': exam.school_section,
                        'sub_section': exam.sub_section,
                        'class_name': delete_class,
                    }
                    base_sub_q = {
                        'school': school, 'exam_name': exam.name,
                        'term': exam.term, 'year': exam.year,
                        'school_section': exam.school_section,
                        'sub_section': exam.sub_section,
                        'class_name': delete_class,
                    }

                    exam_marks = list(
                        Mark.all_objects.filter(**base_mark_q).select_for_update()
                    )
                    backup_marks_before_delete(
                        exam_marks,
                        reason=f"delete_exam: exam '{exam.name}' class '{delete_class}' deleted",
                        request=request,
                    )

                    from students.models import MarkAuditLog
                    if exam_marks:
                        MarkAuditLog.objects.bulk_create([
                            MarkAuditLog(
                                actor=request.user, school=school, action='delete',
                                student_id=m.student_id, subject_id=m.subject_id,
                                term=m.term, year=m.year, exam_type=m.exam_type or '',
                                old_raw_score=m.raw_score, old_score=m.score,
                                old_is_absent=m.is_absent,
                            ) for m in exam_marks
                        ], batch_size=250)

                    affected_cache_keys.add(
                        (delete_class, exam.year, exam.term, exam.name)
                    )

                    Mark.all_objects.filter(**base_mark_q).delete()
                    MarkSubmission.all_objects.filter(**base_sub_q).delete()
                    ExamSummary.all_objects.filter(
                        school=school, exam_name=exam.name,
                        term=exam.term, year=exam.year,
                        school_section=exam.school_section,
                        sub_section=exam.sub_section,
                        class_name=delete_class,
                    ).delete()
                    ExamResultSnapshot.all_objects.filter(
                        school=school, exam_name=exam.name,
                        term=exam.term, year=exam.year,
                        school_section=exam.school_section,
                        sub_section=exam.sub_section,
                        class_name=delete_class,
                    ).delete()

                    # Update the exam's class list
                    old_classes = list(exam.classes) if exam.classes else []
                    if not old_classes:
                        # Legacy exam with empty classes — derive from Grade model
                        from ..models import Grade as _Grade
                        old_classes = list(
                            _Grade.all_objects.filter(
                                school=school,
                                school_section=exam.school_section,
                            ).values_list('name', flat=True)
                        )
                        if exam.sub_section:
                            old_classes = list(
                                _Grade.all_objects.filter(
                                    school=school,
                                    school_section=exam.school_section,
                                    sub_section=exam.sub_section,
                                ).values_list('name', flat=True)
                            )
                    remaining = [c for c in old_classes if c != delete_class]

                    if remaining:
                        # The assessment survives with fewer classes. Record
                        # the removal so the class shows up (and can be
                        # restored) from the Deleted Exams tab — a removed
                        # class must never silently vanish.
                        exam.classes = remaining
                        exam.removed_classes = list(exam.removed_classes or []) + [{
                            'class': delete_class,
                            'at': timezone.now().isoformat(),
                            'by': request.user.id,
                        }]
                        exam.save(update_fields=['classes', 'removed_classes'])
                        messages.success(
                            request,
                            f"{delete_class} has been removed from {exam.name} "
                            f"(the assessment continues for {', '.join(remaining)}). "
                            f"Find it under Deleted Exams — restore it from there.",
                        )
                    else:
                        # Last class removed — soft-delete the whole exam
                        exam.classes = []
                        exam.removed_classes = []
                        exam.save(update_fields=['classes', 'removed_classes'])
                        exam.is_deleted = True
                        exam.deleted_at = timezone.now()
                        exam.deleted_by = request.user
                        exam.save(update_fields=['is_deleted', 'deleted_at', 'deleted_by'])
                        messages.success(
                            request,
                            f"{delete_class} was the last class. {exam.name} has been deleted. "
                            f"Find it under Deleted Exams.",
                        )
                else:
                    # ── FULL EXAM DELETE (no class specified) ─────────────
                    extra_ids = [
                        pk for pk in (_safe_id(x) for x in request.POST.getlist("extra_exam_ids")) if pk
                    ]
                    all_exam_ids = ([exam_id] if exam_id else []) + extra_ids
                    all_exams_to_delete = list(
                        Exam.all_objects.filter(school=school, id__in=all_exam_ids, is_deleted=False)
                    )

                    for ex in all_exams_to_delete:
                        exam_marks_qs = Mark.all_objects.filter(
                            school=school, exam_type=ex.name,
                            term=ex.term, year=ex.year,
                            school_section=ex.school_section,
                            sub_section=ex.sub_section,
                        )
                        exam_marks = list(exam_marks_qs.select_for_update())
                        backup_marks_before_delete(
                            exam_marks,
                            reason=f"delete_exam: exam '{ex.name}' deleted",
                            request=request,
                        )

                        from students.models import MarkAuditLog
                        _del_marks = [{
                            'student_id': m.student_id, 'subject_id': m.subject_id,
                            'score': m.score, 'raw_score': m.raw_score, 'is_absent': m.is_absent,
                            'term': m.term, 'year': m.year, 'exam_type': m.exam_type,
                        } for m in exam_marks]
                        if _del_marks:
                            _audit_del = [
                                MarkAuditLog(
                                    actor=request.user, school=school, action='delete',
                                    student_id=m['student_id'], subject_id=m['subject_id'],
                                    term=m['term'], year=m['year'], exam_type=m['exam_type'] or '',
                                    old_raw_score=m['raw_score'], old_score=m['score'], old_is_absent=m['is_absent'],
                                ) for m in _del_marks
                            ]
                            MarkAuditLog.objects.bulk_create(_audit_del, batch_size=250)

                        ex.is_deleted = True
                        ex.deleted_at = timezone.now()
                        ex.deleted_by = request.user
                        # Full recovery rebuilds the class list from mark
                        # backups, so any pending class-removal entries are
                        # superseded — clear them to avoid stale rows.
                        ex.removed_classes = []
                        ex.save(update_fields=['is_deleted', 'deleted_at', 'deleted_by', 'removed_classes'])

                        for _cls in MarkSubmission.all_objects.filter(
                            school=school, exam_name=ex.name,
                            term=ex.term, year=ex.year,
                            school_section=ex.school_section,
                            sub_section=ex.sub_section,
                        ).values_list('class_name', flat=True):
                            affected_cache_keys.add(
                                (_cls, ex.year, ex.term, ex.name)
                            )

                        Mark.all_objects.filter(
                            school=school, exam_type=ex.name,
                            term=ex.term, year=ex.year,
                            school_section=ex.school_section,
                            sub_section=ex.sub_section,
                        ).delete()

                        MarkSubmission.all_objects.filter(
                            school=school, exam_name=ex.name,
                            term=ex.term, year=ex.year,
                            school_section=ex.school_section,
                            sub_section=ex.sub_section,
                        ).delete()

                        ExamSummary.all_objects.filter(
                            school=school, exam_name=ex.name,
                            term=ex.term, year=ex.year,
                            school_section=ex.school_section,
                            sub_section=ex.sub_section,
                        ).delete()

                        ExamResultSnapshot.all_objects.filter(
                            school=school, exam_name=ex.name,
                            term=ex.term, year=ex.year,
                            school_section=ex.school_section,
                            sub_section=ex.sub_section,
                        ).delete()

                    count = len(all_exams_to_delete)
                    messages.success(request, f"{'Assessment' if count == 1 else 'Assessments'} {'has' if count == 1 else 'have'} been deleted.")

            # Class-list changes and full deletes both land here: every
            # grade's cached exam dropdown must drop immediately.
            from .students_mgmt import invalidate_score_sheet_caches
            invalidate_score_sheet_caches(school.pk)

            for cls, cache_year, cache_term, cache_name in affected_cache_keys:
                invalidate_report_caches(
                    school.pk, cls, '',
                    cache_year, cache_term, cache_name,
                )

            # Land on Deleted Exams: the just-deleted assessment (or the
            # just-removed class) is visible there immediately, right next
            # to the confirmation toast — no hunting for it afterwards.
            post_year = request.POST.get('year') or request.GET.get('year')
            redirect_url = reverse('manage_exams') + '?tab=deleted'
            if post_year:
                redirect_url += f'&year={post_year}'
            return redirect(redirect_url)

        if action_type == "recover_exam":
            removed_class = (request.POST.get("removed_class") or "").strip()
            if removed_class:
                # ── CLASS-LEVEL RECOVERY ─────────────────────────────
                # The assessment was never deleted — only this class was
                # removed from it.  Put the class back and restore the
                # marks that were backed up when it was removed.
                exam_id = _safe_id(request.POST.get("exam_id"))
                exam = Exam.all_objects.filter(
                    school=school, id=exam_id, is_deleted=False,
                ).first() if exam_id else None
                entry = None
                if exam:
                    entry = next(
                        (e for e in (exam.removed_classes or [])
                         if (e.get('class') or '') == removed_class),
                        None,
                    )
                if not exam or not entry:
                    messages.error(
                        request,
                        "That class removal was not found — it may already be restored.",
                    )
                    redir = reverse('manage_exams') + '?tab=deleted'
                    post_year = request.POST.get('year') or request.GET.get('year')
                    if post_year:
                        redir += f'&year={post_year}'
                    return redirect(redir)

                from ..models import MarkBackup
                restored_count = 0
                for backup in (
                    MarkBackup.objects
                    .filter(
                        school=school,
                        snapshot_reason__icontains=f"delete_exam: exam '{exam.name}'",
                    )
                    .order_by('created_at')
                ):
                    reason = backup.snapshot_reason or ''
                    if f"class '{removed_class}'" not in reason:
                        continue  # only backups made when THIS class was removed
                    restored_count += backup.restore(
                        term=exam.term,
                        year=exam.year,
                        exam_type=exam.name,
                        school_section=exam.school_section,
                        sub_section=exam.sub_section or None,
                    )

                classes = [str(c) for c in (exam.classes or [])]
                if removed_class not in classes:
                    classes.append(removed_class)
                    classes.sort(
                        key=lambda r: (int(m.group()) if (m := re.search(r'\d+', r)) else 99, r),
                    )
                exam.classes = classes
                exam.removed_classes = [
                    e for e in (exam.removed_classes or [])
                    if (e.get('class') or '') != removed_class
                ]
                exam.save(update_fields=['classes', 'removed_classes'])

                messages.success(
                    request,
                    f"{removed_class} has been restored to {exam.name}. "
                    f"{restored_count} mark(s) restored from backup.",
                )
                redir = reverse('manage_exams') + '?tab=deleted'
                post_year = request.POST.get('year') or request.GET.get('year')
                if post_year:
                    redir += f'&year={post_year}'
                return redirect(redir)

            exam_id = _safe_id(request.POST.get("exam_id"))
            exam = Exam.all_objects.filter(school=school, id=exam_id, is_deleted=True).first() if exam_id else None
            if not exam:
                messages.error(request, "Deleted assessment not found.")
                post_year = request.POST.get('year') or request.GET.get('year')
                redir = reverse('manage_exams') + '?tab=deleted'
                if post_year:
                    redir += f'&year={post_year}'
                return redirect(redir)
            exam.is_deleted = False
            exam.deleted_at = None
            exam.deleted_by = None

            # Restore marks from ALL backups for this exam (per-class deletes
            # each created a separate backup; full deletes created one).
            from ..models import MarkBackup
            backups = (
                MarkBackup.objects
                .filter(
                    school=school,
                    snapshot_reason__icontains=f"delete_exam: exam '{exam.name}'",
                )
                .order_by('created_at')
            )
            restored_count = 0
            restored_classes = set()
            for backup in backups:
                # Scope the restore to THIS assessment: the reason string only
                # carries the name, so a same-named exam from another term/year
                # (or the other Primary sub-section) must stay untouched.
                restored_count += backup.restore(
                    term=exam.term,
                    year=exam.year,
                    exam_type=exam.name,
                    school_section=exam.school_section,
                    sub_section=exam.sub_section or None,
                )
                # Parse class name from per-class backup reasons:
                # "delete_exam: exam 'X' class 'Y' deleted"
                reason = backup.snapshot_reason or ''
                if " class '" in reason:
                    try:
                        cls_part = reason.split(" class '", 1)[1]
                        restored_classes.add(cls_part.rsplit("'", 1)[0])
                    except (IndexError, ValueError):
                        pass

            # Rebuild classes if the exam was soft-deleted with empty classes
            if not exam.classes and restored_classes:
                exam.classes = sorted(
                    restored_classes,
                    key=lambda r: (int(m.group()) if (m := re.search(r'\d+', r)) else 99),
                )
            exam.save(update_fields=['is_deleted', 'deleted_at', 'deleted_by', 'classes'])

            if restored_count:
                messages.success(
                    request,
                    f"Exam has been recovered. {restored_count} mark(s) restored from backup.",
                )
            else:
                messages.success(request, "Exam has been recovered. No mark backups found to restore.")

            from .students_mgmt import invalidate_score_sheet_caches
            invalidate_score_sheet_caches(school.pk)

            return redirect(reverse('manage_exams') + f'?tab=deleted&year={exam.year}')

        if action_type == "withdraw_results":
            withdraw_exam_id = _safe_id(request.POST.get("withdraw_exam_id"))
            withdraw_class = request.POST.get("withdraw_class_name", "").strip()
            if not withdraw_exam_id:
                messages.error(request, "Missing or invalid assessment ID.")
                post_year = request.POST.get('year') or request.GET.get('year')
                redirect_url = reverse('manage_exams') + f'?tab=manage&year={post_year}' if post_year else reverse('manage_exams') + '?tab=manage'
                return redirect(redirect_url)

            withdraw_exam = Exam.all_objects.filter(school=school, id=withdraw_exam_id, is_deleted=False).first()
            if not withdraw_exam:
                messages.error(request, "Assessment not found.")
                post_year = request.POST.get('year') or request.GET.get('year')
                return redirect(reverse('manage_exams') + f'?tab=manage&year={post_year}' if post_year else reverse('manage_exams') + '?tab=manage')

            # NOTE: there is deliberately no `status == 'closed'` rejection
            # here. Manual close/reopen was removed, so 'closed' is set only
            # by auto_close_exam_if_released — i.e. exactly the fully
            # Released exams this button is shown on. Blocking them would
            # make Withdraw Results a dead button.

            with transaction.atomic():
                sub_filter = dict(
                    school=school,
                    exam_name=withdraw_exam.name,
                    term=withdraw_exam.term,
                    year=withdraw_exam.year,
                    school_section=withdraw_exam.school_section,
                    sub_section=withdraw_exam.sub_section,
                    status='published',
                )
                if withdraw_class:
                    sub_filter['class_name'] = withdraw_class

                # Collect the (class, stream) pairs being reverted so the
                # exact per-stream caches (leaderboard, merit, snapshot) can
                # be evicted below — a blank stream key never matches them.
                affected_pairs = list(
                    MarkSubmission.all_objects.filter(
                        **{k: v for k, v in sub_filter.items() if k != 'status'}
                    ).values_list('class_name', 'stream').distinct()
                )

                # 'returned' (not 'submitted'): teachers must actually be able
                # to edit after a withdraw — save_mark/batch_save freeze
                # submitted sheets, so 'submitted' would contradict the
                # "editable again" promise and strand the results.
                reverted = MarkSubmission.all_objects.filter(**sub_filter).update(
                    status='returned',
                    published_at=None,
                    published_by=None,
                    withdrawn_at=timezone.now(),
                )

                summary_filter = dict(
                    school=school,
                    exam_name=withdraw_exam.name,
                    term=withdraw_exam.term,
                    year=withdraw_exam.year,
                    school_section=withdraw_exam.school_section,
                    sub_section=withdraw_exam.sub_section,
                )
                if withdraw_class:
                    summary_filter['class_name'] = withdraw_class
                ExamSummary.all_objects.filter(**summary_filter).delete()

                snapshot_filter = dict(
                    school=school,
                    exam_name=withdraw_exam.name,
                    term=withdraw_exam.term,
                    year=withdraw_exam.year,
                    school_section=withdraw_exam.school_section,
                    sub_section=withdraw_exam.sub_section,
                )
                if withdraw_class:
                    snapshot_filter['class_name'] = withdraw_class
                ExamResultSnapshot.all_objects.filter(**snapshot_filter).delete()

            for pair_class, pair_stream in affected_pairs:
                invalidate_report_caches(
                    school.pk, pair_class, pair_stream,
                    withdraw_exam.year, withdraw_exam.term, withdraw_exam.name,
                )
            if not withdraw_class:
                # Withdraw-all: also sweep school-wide merit/report-forms keys
                # for classes that had no published sheet in this exam.
                from .helpers import invalidate_school_grade_caches
                invalidate_school_grade_caches(school.pk)
            # Withdrawal changes which exams look "complete" in dropdowns;
            # a whole-school exam-list invalidation covers the empty-class
            # (withdraw-all) case that the per-grade key above misses.
            from .students_mgmt import invalidate_score_sheet_caches
            invalidate_score_sheet_caches(school.pk)

            # A withdraw breaks the "every covered class Released" condition,
            # so an auto-closed exam must open again — otherwise the row would
            # read Pending Publishing on an exam the system still calls Closed.
            if withdraw_exam.status == 'closed':
                withdraw_exam.status = 'active'
                withdraw_exam.closed_at = None
                withdraw_exam.save(
                    update_fields=['status', 'closed_at', 'integrity_checksum']
                )

            label = withdraw_class if withdraw_class else "all classes"
            messages.success(request, f"Withdrawn {reverted} published submission(s) for {label}. Results are now editable again.")
            post_year = request.POST.get('year') or request.GET.get('year') or withdraw_exam.year
            redirect_url = reverse('manage_exams') + f'?tab=manage&year={post_year}'
            return redirect(redirect_url)

        if action_type == "release_exam":
            # ── Undo a withdraw: put back exactly what the withdraw pulled ──
            # Only sheets carrying withdrawn_at are touched, so a sheet a
            # teacher is legitimately revising is never force-published.
            release_exam_id = _safe_id(request.POST.get("release_exam_id"))
            release_class = request.POST.get("release_class_name", "").strip()

            if not release_exam_id:
                messages.error(request, "Missing or invalid assessment ID.")
                post_year = request.POST.get('year') or request.GET.get('year')
                return redirect(
                    reverse('manage_exams') + f'?tab=manage&year={post_year}'
                    if post_year else reverse('manage_exams') + '?tab=manage'
                )

            release_exam = Exam.all_objects.filter(
                school=school, id=release_exam_id, is_deleted=False
            ).first()
            if not release_exam:
                messages.error(request, "Assessment not found.")
                post_year = request.POST.get('year') or request.GET.get('year')
                return redirect(
                    reverse('manage_exams') + f'?tab=manage&year={post_year}'
                    if post_year else reverse('manage_exams') + '?tab=manage'
                )

            rel_filter = dict(
                school=school,
                exam_name=release_exam.name,
                term=release_exam.term,
                year=release_exam.year,
                school_section=release_exam.school_section,
                sub_section=release_exam.sub_section,
                withdrawn_at__isnull=False,
            )
            if release_class:
                rel_filter['class_name'] = release_class

            with transaction.atomic():
                # Capture the affected (class, stream) pairs BEFORE the marker
                # is cleared below — rel_filter keys on withdrawn_at.
                pairs = list(
                    MarkSubmission.all_objects.filter(**rel_filter).values_list(
                        'class_name', 'stream'
                    ).distinct()
                )

                # the sheets this withdraw actually pulled, back to Published
                released = MarkSubmission.all_objects.filter(**rel_filter).exclude(
                    status='published'
                ).update(
                    status='published',
                    published_at=timezone.now(),
                    published_by=request.user,
                    withdrawn_at=None,
                )
                # anything already re-published through Publish Results just
                # loses its stale marker so the button disappears
                MarkSubmission.all_objects.filter(**rel_filter).update(
                    withdrawn_at=None
                )

                if not released:
                    messages.info(
                        request,
                        "Nothing to release — these results are not withdrawn.",
                    )
                    post_year = request.POST.get('year') or request.GET.get('year') or release_exam.year
                    return redirect(
                        reverse('manage_exams') + f'?tab=manage&year={post_year}'
                    )

                # Withdraw deleted the summary + snapshot rows — rebuild both,
                # summaries first so the snapshot never bakes stale ranks.
                # A class-less release spans several grades, so rebuild each.
                # (invalidate_report_caches is module-level at line 29 — do NOT
                # re-import it here: a function-local import would shadow it for
                # the whole view and crash the withdraw path above.)
                from students.tasks import populate_exam_summaries
                from students.views.helpers import build_exam_result_snapshot
                grades_touched = sorted({p[0] for p in pairs})
                for grade_name in grades_touched:
                    try:
                        populate_exam_summaries.apply(kwargs={
                            'school_id': school.pk,
                            'grade': grade_name,
                            'year': release_exam.year,
                            'term': release_exam.term,
                            'exam_name': release_exam.name,
                            'school_section': release_exam.school_section,
                            'sub_section': release_exam.sub_section,
                        })
                    except Exception as broker_exc:  # noqa: BLE001 — rebuild inline
                        logger.warning(
                            "release_exam summaries broker unavailable (%s); running inline",
                            broker_exc,
                        )
                        populate_exam_summaries(
                            school_id=school.pk,
                            grade=grade_name,
                            year=release_exam.year,
                            term=release_exam.term,
                            exam_name=release_exam.name,
                            school_section=release_exam.school_section,
                            sub_section=release_exam.sub_section,
                        )

                for pair_class, pair_stream in pairs:
                    invalidate_report_caches(
                        school.pk, pair_class, pair_stream,
                        release_exam.year, release_exam.term, release_exam.name,
                    )
                    build_exam_result_snapshot(
                        school=school, exam=release_exam,
                        class_name=pair_class, stream=pair_stream,
                    )

                if not release_class:
                    from .helpers import invalidate_school_grade_caches
                    invalidate_school_grade_caches(school.pk)
                from .students_mgmt import invalidate_score_sheet_caches
                invalidate_score_sheet_caches(school.pk)

            # every covered class Released again → the exam closes itself
            auto_close_exam_if_released(release_exam, school)

            messages.success(request, "Exam released successfully")
            post_year = request.POST.get('year') or request.GET.get('year') or release_exam.year
            return redirect(
                reverse('manage_exams') + f'?tab=manage&year={post_year}'
            )



    # -----------------------------
    # Exam registry
    # -----------------------------
    section = get_request_school_section(request)
    is_admin = user_has_main_school_admin_override(request.user)

    # In PRIMARY workspace, support sub-section toggle via ?sub=LOWER|UPPER
    active_sub = request.GET.get('sub', '').strip().upper()
    if section == 'PRIMARY' and active_sub not in ('LOWER', 'UPPER'):
        active_sub = request.session.get('active_sub', 'LOWER')
    if section == 'PRIMARY' and active_sub not in ('LOWER', 'UPPER'):
        active_sub = 'LOWER'  # default to Lower Primary
    if section == 'PRIMARY':
        request.session['active_sub'] = active_sub
        request.session.modified = True

    # -----------------------------
    # Year filter
    # -----------------------------
    all_exams = Exam.all_objects.filter(school=school, is_deleted=False)

    available_years = list(
        all_exams
        .values_list('year', flat=True)
        .distinct()
        .order_by('-year')
    )

    selected_year = request.GET.get('year')
    if selected_year and selected_year.isdigit():
        selected_year = int(selected_year)
    else:
        # default to the LATEST year on record (available_years is ordered
        # newest-first); the calendar year only when no exams exist yet
        selected_year = available_years[0] if available_years else current_year

    # If selected year has no exams, fall back to latest year with exams
    if selected_year not in available_years and available_years:
        selected_year = available_years[0]

    exams = all_exams.filter(year=selected_year).order_by("-term", "name")

    selected_exam_id = _safe_id(request.GET.get("exam_id"))
    selected_exam = None

    if selected_exam_id:
        selected_exam = Exam.all_objects.filter(school=school, id=selected_exam_id, is_deleted=False).first()

    if not selected_exam:
        selected_exam = Exam.all_objects.filter(school=school, status="active", is_deleted=False)
        selected_exam = selected_exam.order_by("-year", "term", "name").first()

    if not selected_exam:
        selected_exam = exams.first()

    # -----------------------------
    # Exam list grouped by term
    # -----------------------------
    exam_list_by_term = {}
    # Prefer active over closed when two exams share a display name — a
    # newly created exam must never be hidden behind an older closed twin.
    all_year_exams = list(
        Exam.all_objects.filter(school=school, year=selected_year, is_deleted=False)
        .order_by("-term", "name", Case(When(status='closed', then=1), default=0))
    )

    def _normalize_exam_name(name):
        return normalize_exam_display_name(name)

    seen_exam_keys = set()
    unique_year_exams = []
    exam_normalized_names = {}
    for ex in all_year_exams:
        norm_name = _normalize_exam_name(ex.name)
        exam_key = (norm_name, ex.term, ex.year, ex.school_section, ex.sub_section)
        if exam_key not in seen_exam_keys:
            seen_exam_keys.add(exam_key)
            exam_normalized_names[ex.id] = norm_name
            unique_year_exams.append(ex)
    all_year_exams = unique_year_exams

    # Auto-close: the moment every class's results are Released the exam
    # closes itself — manual close/reopen no longer exists.
    for _ex in all_year_exams:
        auto_close_exam_if_released(_ex, school)

    if all_year_exams:
        year_submissions = list(MarkSubmission.all_objects.filter(
            school=school,
            year=selected_year,
        ).select_related('teacher', 'teacher__user', 'subject', 'published_by').order_by('-submitted_at'))

        # ── Guard: exclude orphaned submissions (no actual marks) ─────────
        # Build set of (exam_type, term, class_name, school_section, subject_id)
        # from actual Mark records, then filter submissions to only those with marks.
        mark_keys = set(
            Mark.all_objects.filter(
                school=school, year=selected_year,
            ).values_list(
                'exam_type', 'term', 'class_name', 'school_section', 'subject_id',
            ).distinct()
        )
        year_submissions = [
            s for s in year_submissions
            if (s.exam_name, s.term, s.class_name, s.school_section, s.subject_id) in mark_keys
        ]

        sub_normalized_names = {}
        for sub in year_submissions:
            sub_normalized_names[sub.id] = _normalize_exam_name(sub.exam_name)

        sub_index = {}
        for sub in year_submissions:
            key = (sub_normalized_names[sub.id], sub.term, sub.class_name, sub.school_section)
            candidate_date = sub.submitted_at
            if sub.published_at and sub.published_at > candidate_date:
                candidate_date = sub.published_at
            if sub.reviewed_at and sub.reviewed_at > candidate_date:
                candidate_date = sub.reviewed_at
            if key not in sub_index or candidate_date > sub_index[key][1]:
                sub_index[key] = (sub, candidate_date)

        sub_counts = {}
        for sub in year_submissions:
            key = (sub_normalized_names[sub.id], sub.term, sub.class_name, sub.school_section)
            if key not in sub_counts:
                sub_counts[key] = {
                    'total': 0, 'submitted': 0, 'returned': 0,
                    'approved': 0, 'published': 0,
                }
            sub_counts[key]['total'] += 1
            if sub.status in sub_counts[key]:
                sub_counts[key][sub.status] += 1

        # Marks captured for the year, keyed exactly like sub_counts, so
        # a class whose teachers have STARTED capturing (but nothing has
        # been submitted yet) reads In Progress instead of Not Started.
        # One grouped query — the same Mark matching the publish summary
        # uses (exam_type = raw exam name, term, class, section).
        marks_progress = {}
        for mp in Mark.all_objects.filter(
            school=school, year=selected_year,
        ).values('exam_type', 'term', 'class_name', 'school_section').annotate(
            captured=Count('id')):
            mkey = (
                _normalize_exam_name(mp['exam_type']), mp['term'],
                mp['class_name'], mp['school_section'],
            )
            marks_progress[mkey] = mp['captured']

        # Classes whose results an admin withdrew (and hasn't re-released
        # yet) — these are the only rows that offer "Release exam".
        withdrawn_keys = set()
        for sub in year_submissions:
            if sub.withdrawn_at:
                withdrawn_keys.add(
                    (sub_normalized_names[sub.id], sub.term,
                     sub.class_name, sub.school_section)
                )

        # Bucket the year's submissions once by (normalized name, term,
        # section). The per-exam walk below reads its own slice instead of
        # rescanning every submission for every exam.
        subs_by_key = {}
        for sub in year_submissions:
            bucket_key = (sub_normalized_names[sub.id], sub.term, sub.school_section)
            subs_by_key.setdefault(bucket_key, []).append(sub)

        total_subjects_by_class = {}
        for row in SubjectAssignment.all_objects.filter(school=school, is_active=True).values('class_name', 'school_section').annotate(cnt=Count('id')):
            total_subjects_by_class[(row['class_name'], row['school_section'])] = row['cnt']

        def _compute_class_status(exam_name_norm, term, class_name, school_section):
            """Three display states, matching the publish flow's ladder:
            'Not Started' (nothing captured AT ALL), 'In Progress' (work
            underway — marks captured and/or sheets submitted, but not
            every sheet published), 'Published' (every sheet released).

            Marks count as progress: a class whose teachers have begun
            capturing but never submitted must not read Not Started —
            the old submission-only counts got that wrong.
            """
            key = (exam_name_norm, term, class_name, school_section)
            counts = sub_counts.get(key, None)
            if counts and counts['total'] and counts.get('published', 0) == counts['total']:
                return 'Published'
            if counts and counts['total']:
                return 'In Progress'
            if marks_progress.get(key, 0) > 0:
                return 'In Progress'
            return 'Not Started'

        # Every grade in the school, fetched once. The per-exam lookup below
        # filters this list in Python instead of running a fresh Grade query
        # for each exam (N+1).
        school_grades = list(Grade.all_objects.filter(school=school).order_by('order'))

        # Same exam done by different sections (e.g. Opener Assessment
        # for Grade 1-3 AND Grade 4-6) must render as ONE block — group
        # by term + normalized display name, then sort each group's
        # classes by grade number regardless of section/sub-section.
        exam_groups = {}

        for exam in all_year_exams:
            term_key = exam.term
            if term_key not in exam_list_by_term:
                exam_list_by_term[term_key] = {
                    'term': term_key,
                    'exams': [],
                }

            group_key = (term_key, exam_normalized_names[exam.id])
            if group_key not in exam_groups:
                exam_groups[group_key] = {
                    'term': term_key,
                    'id': exam.id,
                    'name': exam_normalized_names[exam.id],
                    'status': exam.status,
                    'section_label': (
                        'Junior Secondary' if exam.school_section == 'JSS'
                        else 'Lower Primary' if exam.sub_section == 'LOWER'
                        else 'Upper Primary' if exam.sub_section == 'UPPER'
                        else 'Primary'
                    ),
                    'exam_ids': [],
                    'classes': [],
                    '_seen': set(),
                    '_closed': [],
                }
            group = exam_groups[group_key]
            group['exam_ids'].append(exam.id)
            group['_closed'].append(exam.status == 'closed')

            classes_seen = set()
            class_rows = []
            # Name / term / section already match by construction of the key.
            exam_subs = subs_by_key.get(
                (exam_normalized_names[exam.id], exam.term, exam.school_section), ()
            )
            for sub in exam_subs:
                # For PRIMARY exams, also match sub_section (LOWER=Grade 1-3, UPPER=Grade 4-6)
                if exam.school_section == 'PRIMARY' and exam.sub_section:
                    grade_num = re.search(r'\d+', sub.class_name)
                    if not grade_num:
                        continue
                    gn = int(grade_num.group())
                    if exam.sub_section == 'LOWER' and gn > 3:
                        continue
                    if exam.sub_section == 'UPPER' and gn < 4:
                        continue
                # Class scoping: a submission only belongs to this exam when the
                # admin actually scoped the exam to that grade. Without this,
                # same-name submissions from sibling grades (Grade 3 on a
                # Grade 1+2 exam) leaked into the row as if they sat it.
                if not exam_covers_class(exam, sub.class_name):
                    continue
                class_key = sub.class_name
                if class_key in classes_seen:
                    continue
                classes_seen.add(class_key)

                last_sub_entry = sub_index.get((exam_normalized_names[exam.id], exam.term, sub.class_name, exam.school_section))
                updated_by = ''
                updated_on = exam.created_at
                if last_sub_entry:
                    last_sub, updated_on = last_sub_entry
                    if last_sub.published_by:
                        updated_by = last_sub.published_by.get_full_name() or last_sub.published_by.username
                    elif last_sub.teacher and last_sub.teacher.user:
                        updated_by = last_sub.teacher.user.get_full_name() or last_sub.teacher.user.username

                status_display = _compute_class_status(exam_normalized_names[exam.id], exam.term, sub.class_name, exam.school_section)

                _wkey = (exam_normalized_names[exam.id], exam.term, sub.class_name, exam.school_section)
                class_rows.append({
                    'class_name': sub.class_name,
                    'status': status_display,
                    'updated_by': updated_by,
                    'updated_on': updated_on,
                    'exam_id': exam.id,
                    # true only while a withdraw is still outstanding
                    'withdrawn': _wkey in withdrawn_keys,
                    # raw identity — the Send Results panel builds its
                    # EXAM_RESULTS criteria from these (the table shows the
                    # NORMALIZED name, but the marks ledger keys on the raw one)
                    'exam_raw_name': exam.name,
                    'term': exam.term,
                    'year': exam.year,
                    'school_section': exam.school_section,
                    'sub_section': exam.sub_section or '',
                })

            # Supplement with grades from the Grade model that have no
            # submissions yet so every class assigned to this exam section
            # is always visible — even when some classes already have work.
            # Respect exam.classes: only show grades the exam actually covers.
            exam_class_names = set(exam.classes or [])
            for g in school_grades:
                if g.school_section != exam.school_section:
                    continue
                if exam.sub_section and g.sub_section != exam.sub_section:
                    continue
                if exam_class_names and g.name not in exam_class_names:
                    continue
                if g.name not in classes_seen:
                    class_rows.append({
                        'class_name': g.name,
                        # Same ladder as the submitted path: marks
                        # captured with no submission yet = In Progress,
                        # nothing at all = Not Started.
                        'status': _compute_class_status(
                            exam_normalized_names[exam.id], exam.term,
                            g.name, exam.school_section,
                        ),
                        'updated_by': '',
                        'updated_on': exam.created_at,
                        'exam_id': exam.id,
                        'withdrawn': False,
                        'exam_raw_name': exam.name,
                        'term': exam.term,
                        'year': exam.year,
                        'school_section': exam.school_section,
                        'sub_section': exam.sub_section or '',
                    })
                    classes_seen.add(g.name)
            if not class_rows:
                class_rows.append({
                    'class_name': '-',
                    'status': 'Not Started',
                    'updated_by': '',
                    'updated_on': exam.created_at,
                    'exam_id': exam.id,
                    'withdrawn': False,
                    'exam_raw_name': exam.name,
                    'term': exam.term,
                    'year': exam.year,
                    'school_section': exam.school_section,
                    'sub_section': exam.sub_section or '',
                })

            for row in class_rows:
                if row['class_name'] in group['_seen']:
                    continue
                group['_seen'].add(row['class_name'])
                group['classes'].append(row)

        # Publish every group: classes ascending by grade number
        # (Grade 1 → Grade 9, regardless of section), one name cell
        # spanning them all.
        for group in exam_groups.values():
            group['classes'].sort(
                key=lambda r: (int(m.group()) if (m := re.search(r'\d+', r['class_name'])) else 99)
            )
            group['rowspan'] = len(group['classes'])
            group['status'] = (
                'closed' if group['_closed'] and all(group['_closed'])
                else 'active'
            )
            group.pop('_seen', None)
            group.pop('_closed', None)
            term = group.pop('term')
            exam_list_by_term[term]['exams'].append(group)

    # Exams are displayed one row per section — they are never merged by
    # name across PRIMARY/LOWER, PRIMARY/UPPER and JSS. Merging keyed on the
    # normalized display name alone, so a Grade-6-only exam surfaced every
    # grade that any same-named sibling section had ever touched. Each
    # section's exam keeps its own row, classes and status.
    term_order = {'Term 3': 1, 'Term 2': 2, 'Term 1': 3}
    # three term cards, always — a term with no exams yet still gets its card
    for _term in ('Term 1', 'Term 2', 'Term 3'):
        exam_list_by_term.setdefault(_term, {'term': _term, 'exams': []})
    exam_list_by_term = dict(
        sorted(
            exam_list_by_term.items(),
            key=lambda x: term_order.get(x[0], 99)
        )
    )

    context = {
        "exams": exams,
        "selected_exam": selected_exam,
        "current_year": current_year,
        "selected_year": selected_year,
        "available_years": available_years,
        "exam_list_by_term": exam_list_by_term,
        "terms": TERM_CHOICES,
        "status_choices": status_choices,
        "section": section,
        "active_sub": active_sub,
        "active_tab": active_tab,
        "year_range": range(current_year - 2, current_year + 3),
        "available_grades": Grade.all_objects.filter(school=school).order_by('order'),
        "create_prefill": {},
        "grading_prefill": None,
    }

    # One-shot form recovery: a rejected submit stashes what the user typed;
    # re-inject it here so nothing is ever lost.
    if active_tab == 'create':
        context['create_prefill'] = request.session.pop('create_prefill', None) or {}
        pf = context['create_prefill']
        year_list = list(context["year_range"])
        # An explicit ?year= wins over the manage-list fallback: you may be
        # creating the FIRST exam of a year that currently has none.
        raw_year = request.GET.get('year')
        try:
            explicit_year = int(raw_year) if raw_year else None
        except (TypeError, ValueError):
            explicit_year = None
        if pf.get('year') in year_list:
            context['create_default_year'] = pf['year']
        elif explicit_year in year_list:
            context['create_default_year'] = explicit_year
        elif current_year in year_list:
            # Calendar year first: selected_year silently falls back to the
            # newest year that HAS exams, which pinned January's first
            # create to last year before any exam existed in the new one.
            context['create_default_year'] = current_year
        elif selected_year in year_list:
            context['create_default_year'] = selected_year
        else:
            context['create_default_year'] = year_list[0]
    else:
        context['create_default_year'] = (
            current_year if current_year in context["year_range"] else selected_year
        )

    # ── Grading configs for the Grading Systems tab ──
    if active_tab == 'grading':
        import json
        context['grading_prefill'] = request.session.pop('grading_prefill', None)
        from ..models import GradingAssignment, GradingScale
        assignments = GradingAssignment.objects.filter(
            school=school,
        ).select_related('grading_scale', 'subject').order_by('grading_scale__name')
        grading_configs = []
        for assign in assignments:
            scale = assign.grading_scale
            subject_name = assign.subject.name if assign.subject else None
            section_label = assign.school_section
            if assign.school_section == 'PRIMARY' and assign.sub_section:
                section_label = f"Primary ({assign.sub_section.title()})"
            if subject_name:
                display = f"{scale.name} — {subject_name}"
            else:
                display = f"{scale.name} — General ({section_label})"
            scale_data = scale.subject_scale or []
            grading_configs.append({
                'id': assign.id,
                'display_name': display,
                'school_section': assign.school_section,
                'sub_section': assign.sub_section,
                'subject_name': subject_name,
                'subject_scale': scale_data,
                'subject_scale_reversed': list(reversed(scale_data)),
            })
        context['grading_configs'] = grading_configs
        context['grading_configs_json'] = json.dumps(grading_configs)

        # Distinct subjects grouped by code for the dropdown
        all_subjects = Subject.all_objects.filter(
            school=school, is_active=True,
        ).order_by('school_section', 'code', 'name').distinct('code', 'school_section')
        context['available_subjects'] = all_subjects

        # JSON for dynamic filtering by section in JS
        subjects_json = []
        seen_codes = set()
        for subj in Subject.all_objects.filter(school=school, is_active=True).order_by('school_section', 'code', 'name'):
            key = (subj.code, subj.school_section)
            if key in seen_codes:
                continue
            seen_codes.add(key)
            subjects_json.append({
                'id': subj.id,
                'code': subj.code,
                'name': subj.name,
                'section': subj.school_section,
                'sub_section': subj.sub_section or '',
            })
        context['subjects_json'] = json.dumps(subjects_json)
        # Python object for json_script embedding (safe against </script> breakout)
        context['subjects_list'] = subjects_json

    # ── Deleted Exams tab context ──
    if active_tab == 'deleted':
        deleted_year = request.GET.get('year')
        if deleted_year and deleted_year.isdigit():
            deleted_year = int(deleted_year)
        else:
            deleted_year = current_year
        deleted_exams = Exam.all_objects.filter(
            school=school, is_deleted=True, year=deleted_year,
        ).order_by('-term', 'name').select_related('deleted_by')

        deleted_exam_rows = []
        for exam in deleted_exams:
            # The target design has a single "Class" column: show the grade
            # names the exam was offered to, or fall back to the section
            # label for legacy exams saved with an empty class list.
            class_names = [str(c) for c in (exam.classes or [])]
            if class_names:
                class_display = ', '.join(class_names)
            elif exam.school_section == 'JSS':
                class_display = 'JSS'
            elif exam.sub_section == 'LOWER':
                class_display = 'Lower Primary'
            elif exam.sub_section == 'UPPER':
                class_display = 'Upper Primary'
            else:
                class_display = 'Primary'
            deleted_exam_rows.append({
                'id': exam.id,
                'name': exam.name,
                'year': exam.year,
                'term': exam.term,
                'school_section': exam.school_section,
                'sub_section': exam.sub_section or '',
                'classes': ', '.join(exam.classes or []),
                'class_display': class_display,
                'deleted_by': exam.deleted_by.get_full_name() if exam.deleted_by else 'System',
                'deleted_at': exam.deleted_at.strftime('%d/%m/%Y') if exam.deleted_at else '-',
            })

        # Class-level removals: the assessment is still alive but a class was
        # removed from it.  They live in this same tab so a removed class is
        # always visible and restorable — never silently lost.
        from django.contrib.auth import get_user_model
        _User = get_user_model()
        for exam in (
            Exam.all_objects
            .filter(school=school, is_deleted=False, year=deleted_year)
            .exclude(removed_classes=[])
            .order_by('-term', 'name')
        ):
            for entry in reversed(list(exam.removed_classes or [])):
                removed_at = None
                raw_at = entry.get('at')
                if raw_at:
                    try:
                        removed_at = datetime.datetime.fromisoformat(raw_at)
                    except (TypeError, ValueError):
                        removed_at = None
                actor = _User.objects.filter(id=entry.get('by')).first() if entry.get('by') else None
                deleted_exam_rows.append({
                    'id': exam.id,
                    'name': exam.name,
                    'year': exam.year,
                    'term': exam.term,
                    'school_section': exam.school_section,
                    'sub_section': exam.sub_section or '',
                    'classes': entry.get('class', ''),
                    'class_display': entry.get('class', ''),
                    'removed_class': entry.get('class', ''),
                    'deleted_by': (actor.get_full_name() or actor.username) if actor else 'System',
                    'deleted_at': removed_at.strftime('%d/%m/%Y') if removed_at else '-',
                })

        context['deleted_exam_rows'] = deleted_exam_rows
        # Offered years = recent window UNION every year that actually has a
        # deleted exam OR a class removal, so an old one is always reachable.
        deleted_year_values = Exam.all_objects.filter(
            school=school, is_deleted=True,
        ).values_list('year', flat=True)
        removed_year_values = (
            Exam.all_objects
            .filter(school=school, is_deleted=False)
            .exclude(removed_classes=[])
            .values_list('year', flat=True)
        )
        context['deleted_years'] = sorted(
            set(range(current_year - 5, current_year + 1))
            | {int(y) for y in deleted_year_values}
            | {int(y) for y in removed_year_values}
        )
        context['deleted_selected_year'] = deleted_year

    # Add sub-section counts — always for admins, only in PRIMARY workspace for teachers
    if is_admin or section == 'PRIMARY':
        lower_count = Exam.all_objects.filter(school=school, school_section='PRIMARY', sub_section='LOWER', is_deleted=False).count()
        upper_count = Exam.all_objects.filter(school=school, school_section='PRIMARY', sub_section='UPPER', is_deleted=False).count()
        context["lower_exam_count"] = lower_count
        context["upper_exam_count"] = upper_count

    return render(request, "students/manage_exams.html", context)


@login_required(login_url='login')
@school_admin_required
def edit_exam(request):
    """
    Edit exam name page. Shows a form to rename the exam and handles the update.
    """
    if not user_has_main_school_admin_override(request.user):
        messages.error(request, "You are not allowed to edit exams.")
        return redirect('select_exam')

    school = get_request_school(request)
    if not school:
        messages.error(request, "School context is required.")
        return redirect('welcome_page')

    exam_id = _safe_id(request.GET.get('exam_id') or request.POST.get('exam_id'))
    if not exam_id:
        messages.error(request, "No exam specified.")
        return redirect('manage_exams')

    # Admin can access any exam in their school — no section filtering
    exam = Exam.all_objects.filter(school=school, id=exam_id, is_deleted=False).first()
    if not exam:
        messages.error(request, "Exam not found.")
        return redirect('manage_exams')

    # Get classes taking this exam (from submissions)
    classes_taking = (
        MarkSubmission.all_objects
        .filter(
            school=school,
            exam_name=exam.name,
            term=exam.term,
            year=exam.year,
            school_section=exam.school_section,
            sub_section=exam.sub_section,
        )
        .values_list('class_name', flat=True)
        .distinct()
        .order_by('class_name')
    )

    # ── ONE source of truth for the "Add Form(s)" block ────────────────
    # `all_classes` drives the offer list: EVERY grade this school has,
    # in one flat list from Grade 1 upward — deliberately NOT filtered by
    # the exam's section (Lower Primary / Upper Primary / JSS).
    all_classes = [
        g.name
        for g in Grade.all_objects.filter(school=school).order_by('order')
    ]

    # `section_classes` is only about coverage: a legacy exam
    # (exam.classes == []) covers its own section, and the footer must
    # keep saying exactly that rather than claiming every grade sits it.
    section_classes = [
        g.name
        for g in Grade.all_objects.filter(school=school).order_by('order')
        if g.school_section == exam.school_section
        and (not exam.sub_section or g.sub_section == exam.sub_section)
    ]

    # The footer ("already on this assessment") and the checkbox list are
    # both derived from `already_on`, so they can never disagree the way
    # they did when the footer read submissions while the list read
    # exam.classes.
    current_classes = list(exam.classes or [])
    covered = current_classes if current_classes else section_classes
    # a grade that already has submissions has sat the exam: never offer it
    # again, or the footer would list it while the list offered it.
    already_on = sorted(
        set(covered) | (set(classes_taking) & set(all_classes)),
        key=lambda n: (int(re.search(r'\d+', str(n)).group())
                       if re.search(r'\d+', str(n)) else 99),
    )
    available_classes = [n for n in all_classes if n not in already_on]

    classes_list = ', '.join(already_on) if already_on else 'No classes assigned'

    if request.method == 'POST':
        action_type = request.POST.get('action_type', '')

        # ── Add Form(s) that sat for the exam ──────────────────────────
        if action_type == 'add_classes':
            from django.utils.text import slugify

            current = list(exam.classes or [])
            # The offer list is no longer section-filtered, so the guard
            # must accept every grade this school actually has (it still
            # rejects forged names that exist nowhere).
            eligible = set(
                Grade.all_objects.filter(school=school)
                .values_list('name', flat=True)
            )

            # exam.classes == [] means "every grade in the exam's own
            # section". Seed from THAT before the union — seeding from the
            # unfiltered list would stamp a legacy Primary exam with Grade
            # 7-9 and strand auto-close waiting for grades that never sat.
            if not current:
                current = sorted(section_classes, key=lambda n: (
                    int(re.search(r'\d+', str(n)).group())
                    if re.search(r'\d+', str(n)) else 99
                ))

            selected = [
                c for c in dict.fromkeys(request.POST.getlist('selected_classes'))
                if c and c not in current
            ]
            unknown = [c for c in selected if c not in eligible]
            if unknown:
                messages.error(
                    request,
                    "These forms do not exist in this school: "
                    + ", ".join(unknown) + ".",
                )
                return redirect(f'{reverse("edit_exam")}?exam_id={exam_id}')
            if not selected:
                messages.error(request, "Select at least one form to add.")
                return redirect(f'{reverse("edit_exam")}?exam_id={exam_id}')

            new_mins = {}
            for name in selected:
                raw = (request.POST.get(f'min_{slugify(name)}') or '').strip()
                if not raw:
                    messages.error(
                        request,
                        f"Minimum subjects is required for {name}.",
                    )
                    return redirect(f'{reverse("edit_exam")}?exam_id={exam_id}')
                try:
                    value = int(raw)
                    if value < 1:
                        raise ValueError
                except (TypeError, ValueError):
                    messages.error(
                        request,
                        f"Minimum subjects for {name} must be a positive whole number.",
                    )
                    return redirect(f'{reverse("edit_exam")}?exam_id={exam_id}')
                new_mins[name] = value

            def _grade_key(n):
                m = re.search(r'\d+', str(n))
                return int(m.group()) if m else 99

            exam.classes = sorted(set(current) | set(selected), key=_grade_key)
            merged_mins = dict(exam.class_min_subjects or {})
            merged_mins.update(new_mins)
            exam.class_min_subjects = merged_mins
            exam.save(update_fields=['classes', 'class_min_subjects', 'integrity_checksum'])

            # The per-grade exam dropdowns embed the class list — refresh them.
            from .students_mgmt import invalidate_score_sheet_caches
            invalidate_score_sheet_caches(school.pk)

            messages.success(
                request,
                "✓ " + ", ".join(selected) + " added to " + exam.name,
            )
            return redirect(f'{reverse("edit_exam")}?exam_id={exam_id}')

        new_name = request.POST.get('exam_name', '').strip()
        if not new_name:
            messages.error(request, "Exam name cannot be empty.")
            return redirect(f'{reverse("edit_exam")}?exam_id={exam_id}')

        # Block renames that collide with ANY existing exam — including
        # soft-deleted rows (unique_together spans them, so an exact hit there
        # raises IntegrityError) and normalized-name equivalents (the manage
        # list de-dupes by normalized name, so 'KNEC Assessment' vs
        # 'knec assessment' would silently hide one of the two exams).
        target_norm = re.sub(r"\s+", " ", normalize_exam_display_name(new_name)).strip().casefold()
        existing = next(
            (
                e for e in Exam.all_objects.filter(
                    school=school,
                    term=exam.term,
                    year=exam.year,
                    school_section=exam.school_section,
                    sub_section=exam.sub_section,
                ).exclude(id=exam.id)
                if re.sub(r"\s+", " ", normalize_exam_display_name(e.name)).strip().casefold() == target_norm
            ),
            None,
        )

        if existing:
            if existing.is_deleted:
                messages.error(
                    request,
                    "An assessment with this name already exists in the Deleted "
                    "Assessments tab for this term and year. Recover or permanently "
                    "delete it first.",
                )
            else:
                messages.error(request, "An assessment with this name already exists for this term and year.")
            return redirect(f'{reverse("edit_exam")}?exam_id={exam_id}')

        old_name = exam.name
        exam.name = new_name

        with transaction.atomic():
            exam.save(update_fields=['name', 'integrity_checksum'])

            # Update all submissions with the old exam name to use the new name
            MarkSubmission.all_objects.filter(
                school=school,
                exam_name=old_name,
                term=exam.term,
                year=exam.year,
                school_section=exam.school_section,
                sub_section=exam.sub_section,
            ).update(exam_name=new_name)

            # Update all marks with the old exam name
            Mark.all_objects.filter(
                student__school=school,
                exam_type=old_name,
                term=exam.term,
                year=exam.year,
                school_section=exam.school_section,
                sub_section=exam.sub_section,
            ).update(exam_type=new_name)

            # Update all exam summaries with the old exam name
            from ..models import ExamSummary
            ExamSummary.all_objects.filter(
                school=school,
                exam_name=old_name,
                term=exam.term,
                year=exam.year,
                school_section=exam.school_section,
                sub_section=exam.sub_section,
            ).update(exam_name=new_name)

            # Update all exam result snapshots with the old exam name
            ExamResultSnapshot.all_objects.filter(
                school=school,
                exam_name=old_name,
                term=exam.term,
                year=exam.year,
                school_section=exam.school_section,
                sub_section=exam.sub_section,
            ).update(exam_name=new_name)

            # Class-teacher and headteacher remarks are keyed on the exam
            # name — cascade them too, or a rename strands every saved
            # remark (they become unfindable by the report-card readers).
            from ..models import ClassTeacherMasterComment, SchoolHeadteacherComment
            ClassTeacherMasterComment.all_objects.filter(
                school=school, exam_type=old_name,
                term=exam.term, year=exam.year,
            ).update(exam_type=new_name)
            SchoolHeadteacherComment.all_objects.filter(
                school=school, exam_type=old_name,
                term=exam.term, year=exam.year,
            ).update(exam_type=new_name)

        # The exam name is embedded in cached dropdowns and compiled report
        # artefacts — refresh both so the rename is visible immediately.
        # bump_report_cache_version never raises.
        from .students_mgmt import invalidate_score_sheet_caches
        invalidate_score_sheet_caches(school.pk)
        bump_report_cache_version(school.pk)

        messages.success(request, "✓ Exam name updated")
        return redirect(f'{reverse("edit_exam")}?exam_id={exam_id}')

    context = {
        'exam': exam,
        'classes_list': classes_list,
        'current_class_names': list(exam.classes or []),
        # Forms in this exam's section NOT already on it — derived from the
        # same `already_on` set as the footer, so the two always agree.
        'available_classes': available_classes,
    }
    return render(request, 'students/edit_exam.html', context)


#: Official KNEC subjects under KJSEA — the Kenya Junior School
#: Assessment (Grade 7-9) as registered with the KNEC. Kept as one
#: plain list so the Subject Paper Ratios page and the follow-up
#: paper-ratio configuration share the same source of truth.
KJSEA_SUBJECTS = [
    "English",
    "Kiswahili",
    "Kenyan Sign Language (KSL)",
    "Mathematics",
    "Integrated Science",
    "Agriculture",
    "Social Studies",
    "Pre-Technical Studies",
    "Creative Arts and Sports",
    "Christian Religious Education (CRE)",
    "Islamic Religious Education (IRE)",
    "Hindu Religious Education (HRE)",
]


def _section_subject_names(school, section, sub_section=None):
    """Distinct subject names for one school section, in the system's
    own code order — this is exactly how subjects appear today."""
    qs = Subject.all_objects.filter(
        school=school, school_section=section, is_active=True,
    )
    if sub_section:
        qs = qs.filter(sub_section=sub_section)
    names, seen = [], set()
    for subject in qs.order_by('code', 'name'):
        if subject.name not in seen:
            seen.add(subject.name)
            names.append(subject.name)
    return names


@login_required(login_url='login')
def subject_paper_ratios(request):
    """Subject Paper Ratios — subjects grouped by school level.

    JSS shows the official KNEC KJSEA list; Upper and Lower Primary
    show the subjects registered in the system right now. Each subject
    can hold papers (name / out-of / ratio) added from the table.
    """
    if not user_has_main_school_admin_override(request.user):
        messages.error(request, "You are not allowed to view subject paper ratios.")
        return redirect('select_exam')

    school = get_request_school(request)
    if not school:
        messages.error(request, "School context is required.")
        return redirect('welcome_page')

    # ── Add / edit / delete a subject paper ───────────────────────
    if request.method == 'POST':
        action = request.POST.get('action_type', '')

        if action in ('add_paper', 'edit_paper'):
            section = request.POST.get('section', '')
            subject = (request.POST.get('subject_name') or '').strip()
            paper_name = (request.POST.get('paper_name') or '').strip()
            raw_out = (request.POST.get('out_of') or '').strip()
            raw_ratio = (request.POST.get('ratio') or '').strip()

            if section not in ('JSS', 'UPPER', 'LOWER'):
                messages.error(request, "Invalid section.")
                return redirect('subject_paper_ratios')
            if not subject:
                messages.error(request, "Subject is required.")
                return redirect('subject_paper_ratios')
            if not paper_name:
                messages.error(request, "Give the paper a name, e.g. Paper 1.")
                return redirect('subject_paper_ratios')
            try:
                out_of = int(raw_out)
                ratio = int(raw_ratio)
                if out_of < 1 or ratio < 1:
                    raise ValueError
            except (TypeError, ValueError):
                messages.error(
                    request,
                    "Paper Out Of and Ratio must be whole numbers of at least 1.",
                )
                return redirect('subject_paper_ratios')

            if action == 'edit_paper':
                paper = SubjectPaper.all_objects.filter(
                    school=school, id=_safe_id(request.POST.get('paper_id')),
                ).first()
                if not paper:
                    messages.error(request, "Paper not found.")
                    return redirect('subject_paper_ratios')
                clash = SubjectPaper.all_objects.filter(
                    school=school, section=section, subject_name=subject,
                    paper_name=paper_name,
                ).exclude(id=paper.id).exists()
                if clash:
                    messages.error(
                        request, f"'{paper_name}' already exists for {subject}.",
                    )
                    return redirect('subject_paper_ratios')
                paper.section = section
                paper.subject_name = subject
                paper.paper_name = paper_name
                paper.out_of = out_of
                paper.ratio = ratio
                paper.save()
            else:
                if SubjectPaper.all_objects.filter(
                    school=school, section=section, subject_name=subject,
                    paper_name=paper_name,
                ).exists():
                    messages.error(
                        request, f"'{paper_name}' already exists for {subject}.",
                    )
                    return redirect('subject_paper_ratios')
                SubjectPaper.all_objects.create(
                    school=school, section=section, subject_name=subject,
                    paper_name=paper_name, out_of=out_of, ratio=ratio,
                )

            total = sum(
                p.ratio for p in SubjectPaper.all_objects.filter(
                    school=school, section=section, subject_name=subject,
                )
            )
            if total != 100:
                messages.warning(
                    request,
                    f"Ratios for {subject} now total {total}% — they should add up to 100%.",
                )
            else:
                messages.success(request, f"✓ {paper_name} saved for {subject}")
            return redirect('subject_paper_ratios')

        if action == 'delete_paper':
            paper = SubjectPaper.all_objects.filter(
                school=school, id=_safe_id(request.POST.get('paper_id')),
            ).first()
            if paper:
                label = f"{paper.paper_name} ({paper.subject_name})"
                paper.delete()
                messages.success(request, f"✓ {label} deleted.")
            return redirect('subject_paper_ratios')

        return redirect('subject_paper_ratios')

    # ── GET: group saved papers under their subject ───────────────
    papers_map = {}
    for saved in SubjectPaper.all_objects.filter(school=school):
        papers_map.setdefault((saved.section, saved.subject_name), []).append(saved)

    def _rows(subjects, section):
        return [
            {
                'number': i,
                'subject': name,
                'papers': papers_map.get((section, name), []),
            }
            for i, name in enumerate(subjects, 1)
        ]

    upper = _section_subject_names(school, 'PRIMARY', 'UPPER')
    lower = _section_subject_names(school, 'PRIMARY', 'LOWER')

    return render(request, 'students/subject_paper_ratios.html', {
        'jss_rows': _rows(list(KJSEA_SUBJECTS), 'JSS'),
        'upper_rows': _rows(upper, 'UPPER'),
        'lower_rows': _rows(lower, 'LOWER'),
    })


def _fmt_num(value, min_dp=2, max_dp=4):
    """Format a number the way the target's tables do.

    Round to ``max_dp``, strip trailing zeros, then pad back out to
    ``min_dp`` so a value never renders shorter than the column expects::

        4.8495 -> '4.8495'    5.5 -> '5.50'    -1.0 -> '-1.00'
        36.34  -> '36.3'  (min_dp=1, max_dp=1)
        2.6    -> '2.6'   (min_dp=0, max_dp=4)
    """
    try:
        v = float(value)
    except (TypeError, ValueError):
        return str(value or "")
    if max_dp < min_dp:
        max_dp = min_dp
    whole, _, frac = f"{v:.{max_dp}f}".partition(".")
    if not min_dp:
        return (whole + "." + frac).rstrip("0").rstrip(".")
    frac = frac.rstrip("0")
    if len(frac) < min_dp:
        frac = frac.ljust(min_dp, "0")
    return f"{whole}.{frac}"


def _breakdown_teacher(school, grade_name, form):
    """(class teacher name, TSC number) for one grade-breakdown row.

    A stream row's ``form`` is '<grade> <stream>' (e.g. 'Grade 1 Main') and
    resolves that stream's own teacher; the grade total row's form is just
    the grade, so it lists every class teacher assigned to it. Rows with no
    assignment render as '-', never blank.
    """
    from .helpers import resolve_class_teacher, resolve_class_teachers_for_grade

    form = (form or "").strip()
    prefix = f"{grade_name} "
    stream = form[len(prefix):].strip() if form.startswith(prefix) else ""

    if stream:
        single = resolve_class_teacher(school, grade_name, stream)
        teachers = [single] if single else []
    else:
        teachers = [
            t for t in (resolve_class_teachers_for_grade(school, grade_name) or []) if t
        ]

    def name_of(t):
        getter = getattr(t, "get_full_title", None)
        return getter() if callable(getter) else str(t)

    names = [name_of(t) for t in teachers]
    tscs = [
        (getattr(t, "tsc_number", "") or "").strip()
        for t in teachers
        if (getattr(t, "tsc_number", "") or "").strip()
    ]
    return (", ".join(n for n in names if n) or "-"), (", ".join(tscs) or "-")


@login_required(login_url='login')
def analyse_exam(request):
    """
    Exam analysis page showing subject performance, stream comparison,
    grade breakdown, and performance over time.
    """
    school = get_request_school(request)
    if not school:
        messages.error(request, "School context is required.")
        return redirect('welcome_page')

    exam_id = _safe_id(request.GET.get('exam_id'))
    class_name_filter = request.GET.get('class_name', '').strip()
    if not exam_id:
        # Default = the exam whose results were published most recently
        # (grade-scoped when the URL names a grade), never term/name order.
        latest_exam = latest_published_exam(school, class_name_filter or None)
        if latest_exam is None:
            latest_exam = Exam.all_objects.filter(
                school=school, is_deleted=False,
            ).order_by('-year', '-term', 'name').first()
        if latest_exam:
            exam_id = latest_exam.id
        else:
            messages.error(request, "No exams found.")
            return redirect('dashboard_alt')

    exam = Exam.all_objects.filter(school=school, id=exam_id, is_deleted=False).first()
    if not exam:
        messages.error(request, "Exam not found.")
        return redirect('dashboard_alt')

    # A grade the chosen exam never covered can only render empty or foreign
    # scopes — silently swap to the latest exam that really covers it, so a
    # hand-edited/mismatched URL still lands on valid data.
    if class_name_filter and not exam_covers_grade(school, exam, class_name_filter):
        covering = latest_published_exam(school, class_name_filter)
        if covering is None:
            covering = next(
                (
                    e
                    for e in Exam.all_objects.filter(
                        school=school, is_deleted=False,
                    ).order_by('-year', '-term', 'name')
                    if exam_covers_grade(school, e, class_name_filter)
                ),
                None,
            )
        if covering:
            exam = covering

    from ..models import ExamSummary
    from .constants import ORDERED_LEVELS

    section = exam.school_section

    PRIMARY_ORDERED_LEVELS = ['EE', 'ME', 'AE', 'BE']
    breakdown_levels = PRIMARY_ORDERED_LEVELS if section == 'PRIMARY' else ORDERED_LEVELS
    sub_section = exam.sub_section

    # If no class_name passed, try to auto-detect from the exam's summaries.
    # Deterministic (alphabetical) and section-scoped first: name+term+year
    # alone also matches same-named exams in the OTHER section (both sections
    # run e.g. 'End Term Assessment' in the same term), which used to land a
    # JSS exam's page on Grade 1.
    if not class_name_filter:
        base_summaries = ExamSummary.all_objects.filter(
            school=school, exam_name=exam.name, term=exam.term, year=exam.year,
        )
        scoped_summaries = base_summaries.filter(school_section=section)
        if exam.sub_section:
            scoped_summaries = scoped_summaries.filter(sub_section=exam.sub_section)
        auto_grades_list = list(
            scoped_summaries.values_list('class_name', flat=True)
            .distinct()
            .order_by('class_name')
        )
        if not auto_grades_list:
            auto_grades_list = list(
                base_summaries.values_list('class_name', flat=True)
                .distinct()
                .order_by('class_name')
            )
        if len(auto_grades_list) >= 1:
            class_name_filter = auto_grades_list[0]

    all_students = Student.all_objects.filter(
        school=school,
        is_active=True, status='Active',
    )
    if class_name_filter:
        all_students = all_students.filter(class_name=class_name_filter)

    summaries = ExamSummary.all_objects.filter(
        school=school, exam_name=exam.name, term=exam.term, year=exam.year,
    )
    if class_name_filter:
        summaries = summaries.filter(class_name=class_name_filter)

    from django.db.models import Q

    def _scope_to_section(qs, sec, sub):
        """Restrict a section-scoped queryset to this assessment's sub-section.

        The same assessment name runs in every section within the same term,
        and for PRIMARY in both sub-sections too (verified in live data:
        'Opener Exam' Term 3 has JSS + UPPER + LOWER summaries). Only rows
        explicitly marked as the OTHER sub-section are dropped, so legacy
        NULL rows still count — this narrows a scope, it never empties one.
        """
        qs = qs.filter(school_section=sec)
        if sub:
            qs = qs.filter(
                Q(sub_section=sub) | Q(sub_section__isnull=True) | Q(sub_section='')
            )
        return qs

    if class_name_filter:
        # Deterministic: values_list(...).distinct() carries no ordering, so
        # the old [0] pick was arbitrary whenever a class had summaries in
        # more than one section. Prefer the exam's own section, else A-Z.
        detected_section = sorted({
            s for s in summaries.values_list('school_section', flat=True).distinct() if s
        })
        detected_sub = sorted({
            s for s in summaries.values_list('sub_section', flat=True).distinct() if s
        })
        if detected_section:
            section = exam.school_section if exam.school_section in detected_section else detected_section[0]
        if detected_sub:
            sub_section = exam.sub_section if exam.sub_section in detected_sub else detected_sub[0]

    breakdown_levels = PRIMARY_ORDERED_LEVELS if section == 'PRIMARY' else ORDERED_LEVELS

    # From here on every summary/mark read is scoped to this assessment's
    # section + sub-section, so a Grade 1-3 paper can never pick up the
    # same-named Grade 4-6 (or JSS) results.
    summaries = _scope_to_section(summaries, section, sub_section)
    from .grading_engine import prefetch_school_grading, get_grading_scale
    prefetch_school_grading(school)
    grading_scale_obj = get_grading_scale(school.pk, section, sub_section, subject_id=None)

    if grading_scale_obj and grading_scale_obj.total_scale:
        breakdown_levels = [ld.get('level', '-') for ld in grading_scale_obj.total_scale if ld.get('level')]

    total_students = all_students.count()

    snapshot_ctx = build_analysis_from_snapshot(
        school, exam, class_name=class_name_filter or None, section=section,
        breakdown_levels=breakdown_levels, sub_section=sub_section,
    )
    if snapshot_ctx:
        streams = snapshot_ctx['streams']
        student_ids = snapshot_ctx['student_ids']
        sat_ids = snapshot_ctx['sat_ids']
        grade_name = snapshot_ctx['grade_name']
        stream_stats = snapshot_ctx['stream_stats']
    else:
        student_ids = list(summaries.values_list('student_id', flat=True).distinct())
        # Summary rows exist for absent learners too (overall_plv '-'):
        # only a real grade counts as having sat.
        sat_ids = list(
            summaries.exclude(overall_plv__in=('-', '', None))
            .values_list('student_id', flat=True).distinct()
        )
        streams = list(
            summaries.values_list('stream', flat=True).distinct().order_by('stream')
        )
        grade_name = summaries.values_list('class_name', flat=True).first() or exam.name

    if class_name_filter:
        grade_name = class_name_filter

    # "Sat out of total" must stay one coherent population: intersect with
    # the active class roster so the KPI can never exceed the roll (it used
    # to show 209 sat out of 106 when snapshots spanned several grades, and
    # could still exceed it via students who sat but are no longer active).
    # Absent = the rest of the roll, so enrolled = sat + absent exactly as
    # the dashboard overview cards reconcile it.
    roster_ids = set(all_students.values_list('id', flat=True))
    students_who_sat = len([sid for sid in sat_ids if sid in roster_ids])
    students_absent = max(total_students - students_who_sat, 0)

    if snapshot_ctx:
        subject_perf = snapshot_ctx['subject_perf']
    else:
        all_marks = Mark.all_objects.filter(
            student__school=school,
            student_id__in=student_ids,
            term=exam.term,
            year=exam.year,
            exam_type=exam.name,
            school_section=section,
            # Absent rows are 0-point placeholders, not marks: pooling them
            # dragged every mean below the truth (the broadsheet path
            # already excludes them via absent_count).
            is_absent=False,
        ).select_related('subject', 'student')
        if sub_section:
            all_marks = all_marks.filter(
                Q(sub_section=sub_section)
                | Q(sub_section__isnull=True)
                | Q(sub_section='')
            )

        subject_perf = {}
        for mark in all_marks:
            if mark.subject_id and mark.subject:
                subj_name = mark.subject.name
                if subj_name not in subject_perf:
                    subject_perf[subj_name] = {'total_points': 0, 'count': 0, 'total_score': 0, 'plv_counts': {}, 'changes': []}
                subject_perf[subj_name]['total_points'] += mark.points
                subject_perf[subj_name]['total_score'] += mark.score
                subject_perf[subj_name]['count'] += 1
                plv = (mark.performance_level or '').strip()
                if plv and plv != '-':
                    subject_perf[subj_name]['plv_counts'][plv] = subject_perf[subj_name]['plv_counts'].get(plv, 0) + 1

    PLV_LABELS = {
        'EE1': 'Exceeding Expectations', 'EE2': 'Exceeding Expectations',
        'ME1': 'Meeting Expectations', 'ME2': 'Meeting Expectations',
        'AE1': 'Approaching Expectations', 'AE2': 'Approaching Expectations',
        'BE1': 'Below Expectations', 'BE2': 'Below Expectations',
        'EE': 'Exceeding Expectations', 'ME': 'Meeting Expectations',
        'AE': 'Approaching Expectations', 'BE': 'Below Expectations',
        # Legacy sentinel held by older rows — must never render as a grade.
        'NO CONFIG': '-',
    }
    if grading_scale_obj:
        if grading_scale_obj.total_scale:
            for ld in grading_scale_obj.total_scale:
                lvl = ld.get('level', '')
                if lvl and lvl not in PLV_LABELS:
                    PLV_LABELS[lvl] = lvl
        if grading_scale_obj.subject_scale:
            for ld in grading_scale_obj.subject_scale:
                lvl = ld.get('level', '')
                if lvl and lvl not in PLV_LABELS:
                    PLV_LABELS[lvl] = lvl

    subject_rows = []
    for subj_name, data in sorted(subject_perf.items()):
        if data['count'] > 0:
            mean_pts = data['total_points'] / data['count']
            plv = '-'
            if data['plv_counts']:
                plv = max(data['plv_counts'], key=data['plv_counts'].get)
            subject_rows.append({
                'name': subj_name,
                'points': round(mean_pts, 4),
                # Mean points are always presented at exactly 4 dp
                # (2.7590, not 2.759) — school-wide display rule.
                'points_display': _fmt_num(mean_pts, min_dp=4, max_dp=4),
                # Non-absent mean (broadsheet Σscore/Σstudents) + the
                # sitter count and level spread the premium table shows.
                'mean_marks': round(data['total_score'] / data['count'], 2),
                'n': data['count'],
                'dist': dict(data['plv_counts']),
                'change': None,
                'performance_level': plv,
                'performance_level_label': PLV_LABELS.get(plv, plv),
            })

    subject_rows.sort(key=lambda x: x['points'], reverse=True)

    if snapshot_ctx:
        # Per-SUBJECT means straight from the helper: report_card totals
        # sum across subjects, so dividing by students inflated Mean Marks
        # past 100 % ("181.6 %") and made the change vs the previous exam
        # meaningless ("+161.8").
        overall_mean_points = snapshot_ctx['overall_mean_points']
        overall_mean_marks = snapshot_ctx['overall_mean_marks']
    else:
        stream_stats = {}
        total_all_pts = 0
        total_all_marks_sum = 0
        total_all_count = 0
        for s in streams:
            s_ids = list(summaries.filter(stream=s).values_list('student_id', flat=True).distinct())
            s_marks = all_marks.filter(student_id__in=s_ids)
            s_count = s_marks.count()
            total_pts = sum(m.points for m in s_marks)
            total_marks_sum = sum(m.score for m in s_marks)
            mean_pts = total_pts / s_count if s_count else 0
            mean_marks = total_marks_sum / s_count if s_count else 0
            stream_stats[s] = {
                'mean_points': round(mean_pts, 4),
                'mean_marks': round(mean_marks, 2),
                'entries': len(s_ids),
                '_total_pts': total_pts,
                '_total_marks': total_marks_sum,
                '_count': s_count,
            }
            total_all_pts += total_pts
            total_all_marks_sum += total_marks_sum
            total_all_count += s_count

        overall_mean_points = round(total_all_pts / total_all_count, 4) if total_all_count else 0
        overall_mean_marks = round(total_all_marks_sum / total_all_count, 2) if total_all_count else 0

    # Grade of the MEAN — the exact methodology of the dashboard's
    # overview cards, so the headline grade here can never disagree with
    # the cards (it used to: the page showed the MODE, BE1, while the
    # cards showed the grade of the mean, AE2).
    from .dashboard import _exam_label_for, _mean_grade_for

    if grade_name in LOWER_PRIMARY_GRADE_CHOICES:
        grade_section_key = 'LOWER_PRIMARY'
    elif grade_name in PRIMARY_GRADE_CHOICES:
        grade_section_key = 'PRIMARY'
    elif grade_name in JSS_GRADE_CHOICES:
        grade_section_key = 'JSS'
    else:
        grade_section_key = section
    mean_grade = (
        _mean_grade_for(overall_mean_marks, grade_section_key, school)
        if overall_mean_marks else '—'
    )

    TERM_ORDER = {'Term 1': 1, 'Term 2': 2, 'Term 3': 3}
    current_term_num = TERM_ORDER.get(exam.term, 0)

    other_exams = _scope_to_section(
        Exam.all_objects.filter(
            school=school, year=exam.year, is_deleted=False,
        ),
        section, sub_section,
    ).exclude(id=exam.id).order_by('term', 'name')

    # Filter other exams to only those with marks for the current grade
    if class_name_filter:
        from ..models import MarkSubmission, Mark as MarkModel

        other_complete_ids = []
        for ex in other_exams:
            has_data = MarkSubmission.all_objects.filter(
                school=school,
                class_name=class_name_filter,
                exam_name=ex.name,
                term=ex.term,
                year=ex.year,
                status='published',
            ).values('subject').distinct().exists()
            if not has_data:
                has_data = MarkModel.all_objects.filter(
                    student__school=school,
                    class_name=class_name_filter,
                    exam_type=ex.name,
                    term=ex.term,
                    year=ex.year,
                ).values('subject').distinct().exists()
            if has_data:
                other_complete_ids.append(ex.id)
        other_exams = other_exams.filter(id__in=other_complete_ids)

    # Fallback: if no previous exam found in same year, look at previous year
    if not other_exams.exists():
        prev_year_exams = _scope_to_section(
            Exam.all_objects.filter(
                school=school, year=exam.year - 1, is_deleted=False,
            ),
            section, sub_section,
        ).order_by('term', 'name')
        if class_name_filter:
            prev_year_complete_ids = []
            for ex in prev_year_exams:
                has_data = MarkSubmission.all_objects.filter(
                    school=school,
                    class_name=class_name_filter,
                    exam_name=ex.name,
                    term=ex.term,
                    year=ex.year,
                    status='published',
                ).values('subject').distinct().exists()
                if not has_data:
                    has_data = MarkModel.all_objects.filter(
                        student__school=school,
                        class_name=class_name_filter,
                        exam_type=ex.name,
                        term=ex.term,
                        year=ex.year,
                    ).values('subject').distinct().exists()
                if has_data:
                    prev_year_complete_ids.append(ex.id)
            prev_year_exams = prev_year_exams.filter(id__in=prev_year_complete_ids)
        other_exams = prev_year_exams

    # Pick the closest previous exam (most recent before current, or earliest after)
    prev_exam = None
    if other_exams.exists():
        exams_before = []
        exams_after = []
        for ex in other_exams:
            ex_num = TERM_ORDER.get(ex.term, 0)
            if ex_num < current_term_num:
                exams_before.append(ex)
            else:
                exams_after.append(ex)
        if exams_before:
            prev_exam = sorted(exams_before, key=lambda e: (TERM_ORDER.get(e.term, 0), e.name), reverse=True)[0]
        elif exams_after:
            prev_exam = sorted(exams_after, key=lambda e: (TERM_ORDER.get(e.term, 0), e.name))[0]

    # The "Comparison Exam" dropdown: an explicit choice replaces the
    # auto-detected baseline. Everything below (baseline means, per-subject
    # perf, mm_change/mp_change, each row's change) then flows from it, so
    # the dropdown, the two delta cards and the table's Change column can
    # never disagree about which exam they are measured against.
    compare_exam_id = _safe_id(
        request.GET.get('compare_exam_id') or request.POST.get('compare_exam_id')
    )
    if compare_exam_id and compare_exam_id != exam.id:
        chosen_compare = Exam.all_objects.filter(
            school=school, id=compare_exam_id, is_deleted=False,
        ).first()
        if chosen_compare:
            prev_exam = chosen_compare

    prev_mean_marks = 0
    prev_mean_points = 0
    prev_total_count = 0
    if prev_exam:
        prev_marks_filter = {
            'student__school': school,
            'term': prev_exam.term,
            'year': prev_exam.year,
            'exam_type': prev_exam.name,
            'school_section': section,
        }
        if class_name_filter:
            prev_marks_filter['class_name'] = class_name_filter
        # The baseline is historical: read the PREVIOUS exam's own cohort
        # from Mark's snapshot (a live-roster lookup found nothing once
        # last year's learners had been promoted into the next grade).
        prev_all_marks = Mark.all_objects.filter(**prev_marks_filter)
        if sub_section:
            prev_all_marks = prev_all_marks.filter(
                Q(sub_section=sub_section)
                | Q(sub_section__isnull=True)
                | Q(sub_section='')
            )

        # Fair baseline on BOTH sides of every change: only really-scored
        # marks, from learners still active — the same population rule as
        # the current exam's broadsheet means. Absent rows are 0-point
        # placeholders (Opener T2 read 19.86 incl. absent vs 30.03 excl.)
        # and used to turn small deltas into fake "+0.3" improvements.
        # Summing per current stream also silently dropped the whole
        # baseline whenever the grade had been re-streamed since.
        prev_all_marks = prev_all_marks.filter(
            is_absent=False, student__is_active=True,
        )
        prev_agg = prev_all_marks.aggregate(
            n=Count('id'), m=Avg('score'), p=Avg('points'),
        )
        prev_total_count = prev_agg['n'] or 0
        if prev_total_count:
            # 2 dp on both sides of the delta (the dashboard cards carry
            # 2-dp means too) — a 1-dp baseline hid real movement.
            prev_mean_marks = round(prev_agg['m'] or 0, 2)
            prev_mean_points = round(prev_agg['p'] or 0, 4)

    # A previous exam with no comparable marks is not a baseline: showing a
    # green "+181.6" against an implied 0.0 used to be pure noise.
    has_prev_data = bool(prev_exam) and prev_total_count > 0
    mm_change = round(overall_mean_marks - prev_mean_marks, 2) if has_prev_data else 0
    mp_change = round(overall_mean_points - prev_mean_points, 4) if has_prev_data else 0

    # Compute subject-level change against previous exam
    prev_subject_perf = {}
    if prev_exam:
        for mark in prev_all_marks:
            if mark.subject_id and mark.subject:
                subj_name = mark.subject.name
                if subj_name not in prev_subject_perf:
                    prev_subject_perf[subj_name] = {'total_points': 0, 'count': 0}
                prev_subject_perf[subj_name]['total_points'] += mark.points
                prev_subject_perf[subj_name]['count'] += 1

    for row in subject_rows:
        prev_data = prev_subject_perf.get(row['name'])
        if prev_data and prev_data['count'] > 0:
            prev_mean = prev_data['total_points'] / prev_data['count']
            row['change'] = round(row['points'] - prev_mean, 4)
        else:
            row['change'] = None
        # same rule as Points — the target shows '-1.00' but '-0.1864'
        row['change_display'] = (
            _fmt_num(row['change'], min_dp=2, max_dp=4)
            if row['change'] is not None else '—'
        )

    if snapshot_ctx:
        overall_plv = snapshot_ctx['overall_plv']
        grade_breakdown = snapshot_ctx['grade_breakdown']
        total_row = snapshot_ctx['total_row']
        subject_breakdowns = snapshot_ctx['subject_breakdowns']
    else:
        overall_plv = '-'
        grade_breakdown = []
        for s in streams:
            s_ids = summaries.filter(stream=s).values_list('student_id', flat=True).distinct()
            s_summaries = summaries.filter(stream=s)
            row = {'form': f"{grade_name} {s}", 'X': 0, 'Y': 0, 'entries': s_ids.count()}
            for lvl in breakdown_levels:
                row[lvl] = 0
            row.update({
                'mean_marks': stream_stats.get(s, {}).get('mean_marks', 0),
                'mm_dev': 0,
                'mean_points': stream_stats.get(s, {}).get('mean_points', 0),
                'mp_dev': 0,
                'performance_level': '-',
            })
            for summ in s_summaries:
                raw_plv = (summ.overall_plv or '').strip()
                if raw_plv in row:
                    row[raw_plv] += 1

            row['mean_marks'] = stream_stats.get(s, {}).get('mean_marks', 0)
            row['mm_dev'] = round(row['mean_marks'] - overall_mean_marks, 4)
            row['mean_points'] = stream_stats.get(s, {}).get('mean_points', 0)
            row['mp_dev'] = round(row['mean_points'] - overall_mean_points, 4)

            stream_plvs = [(summ.overall_plv or '').strip() for summ in s_summaries if (summ.overall_plv or '').strip()]
            if stream_plvs:
                from collections import Counter
                row['performance_level'] = Counter(stream_plvs).most_common(1)[0][0]

            grade_breakdown.append(row)

        all_summ_plvs = [(summ.overall_plv or '').strip() for summ in summaries if (summ.overall_plv or '').strip()]
        if all_summ_plvs:
            from collections import Counter
            overall_plv = Counter(all_summ_plvs).most_common(1)[0][0]

        total_row = {
            'form': grade_name,
            'X': 0, 'Y': 0,
            'entries': sum(r['entries'] for r in grade_breakdown),
            'mean_marks': overall_mean_marks,
            'mm_dev': 0,
            'mean_points': overall_mean_points,
            'mp_dev': 0,
            'performance_level': overall_plv,
        }
        for lvl in breakdown_levels:
            total_row[lvl] = sum(r.get(lvl, 0) for r in grade_breakdown)

        subject_breakdowns = {}
        for subj_name, data in sorted(subject_perf.items()):
            if data['count'] == 0:
                continue
            subj_rows = []
            all_subj_pts = 0
            all_subj_score = 0
            all_subj_count = 0
            for s in streams:
                s_ids_list = summaries.filter(stream=s).values_list('student_id', flat=True).distinct()
                subj_marks = all_marks.filter(student_id__in=s_ids_list, subject__name=subj_name)
                row = {'form': f"{grade_name} {s}", 'X': 0, 'Y': 0, 'entries': 0}
                for lvl in breakdown_levels:
                    row[lvl] = 0
                total_pts = 0
                total_score = 0
                count = 0
                for m in subj_marks:
                    total_pts += m.points
                    total_score += m.score
                    count += 1
                    plv_key = (m.performance_level or '').strip()
                    if plv_key in row:
                        row[plv_key] += 1
                mean_pts = total_pts / count if count else 0
                row['mean_marks'] = round(total_score / count, 2) if count else 0
                row['mm_dev'] = round(row['mean_marks'] - overall_mean_marks, 4)
                row['mean_points'] = round(mean_pts, 4)
                row['mp_dev'] = round(mean_pts - overall_mean_points, 4)
                row['performance_level'] = '-'
                plv_counts = {}
                for m in subj_marks:
                    plv = (m.performance_level or '').strip()
                    if plv and plv != '-':
                        plv_counts[plv] = plv_counts.get(plv, 0) + 1
                if plv_counts:
                    row['performance_level'] = max(plv_counts, key=plv_counts.get)
                row['entries'] = count
                subj_rows.append(row)
                all_subj_pts += total_pts
                all_subj_score += total_score
                all_subj_count += count
            overall_subj_mean_pts = all_subj_pts / all_subj_count if all_subj_count else 0
            overall_subj_mean_marks = all_subj_score / all_subj_count if all_subj_count else 0
            subj_total = {
                'form': grade_name, 'X': 0, 'Y': 0,
                'entries': all_subj_count,
                'mean_marks': round(overall_subj_mean_marks, 2),
                'mm_dev': 0,
                'mean_points': round(overall_subj_mean_pts, 4),
                'mp_dev': 0,
                'performance_level': '-',
            }
            all_subj_plvs = {}
            for r in subj_rows:
                for lvl in breakdown_levels:
                    if r.get(lvl, 0) > 0:
                        all_subj_plvs[lvl] = all_subj_plvs.get(lvl, 0) + r[lvl]
            if all_subj_plvs:
                subj_total['performance_level'] = max(all_subj_plvs, key=all_subj_plvs.get)
            for lvl in breakdown_levels:
                subj_total[lvl] = sum(r.get(lvl, 0) for r in subj_rows)
            subject_breakdowns[subj_name] = {'rows': subj_rows, 'total': subj_total}

    # Class Teacher / TSC Number on every breakdown row — the target's
    # table carries both, and both data paths (snapshot or live) must
    # supply them so the columns are never blank.
    for _row in grade_breakdown:
        _row['teacher'], _row['tsc'] = _breakdown_teacher(
            school, grade_name, _row.get('form', '')
        )
    if total_row:
        total_row['teacher'], total_row['tsc'] = _breakdown_teacher(
            school, grade_name, total_row.get('form', '')
        )
    # Subject rows carry the SUBJECT teacher — whoever teaches that subject
    # to the grade/stream — not the class teacher. One SubjectAssignment
    # query per subject (same pattern as students_mgmt's breakdown lookup).
    def _join_pairs(_pairs):
        _names = [n for n, _t in _pairs if n]
        _tscs = [t for _n, t in _pairs if t]
        return (", ".join(_names) or "-"), (", ".join(_tscs) or "-")

    _prefix = f"{grade_name} "
    for _subj_name, _subj_bd in subject_breakdowns.items():
        _assignments = SubjectAssignment.all_objects.filter(
            school=school, class_name=grade_name,
            subject__name=_subj_name, is_active=True,
        ).select_related('teacher_profile__user')
        # (name, tsc) per assignment, deduped: all of them for the grade,
        # grouped by stream for row lookup, plus the stream-less fallback.
        _all_pairs, _stream_pairs, _streamless_pairs = [], {}, []
        for _a in _assignments:
            _tp = _a.teacher_profile
            if not (_tp and _tp.user):
                continue
            _pair = (
                _tp.user.get_full_name() or _tp.user.username,
                (_tp.tsc_number or '').strip(),
            )
            if _pair not in _all_pairs:
                _all_pairs.append(_pair)
            if _a.stream:
                _s_pairs = _stream_pairs.setdefault(_a.stream, [])
                if _pair not in _s_pairs:
                    _s_pairs.append(_pair)
            elif _pair not in _streamless_pairs:
                _streamless_pairs.append(_pair)
        for _row in (_subj_bd.get('rows') or []):
            _form = (_row.get('form') or '').strip()
            _stream = _form[len(_prefix):].strip() if _form.startswith(_prefix) else ""
            # Stream match → stream-less assignment → any assignment for
            # the grade (mirrors stream_tch.get(..., subject_teachers...)).
            _row['teacher'], _row['tsc'] = _join_pairs(
                _stream_pairs.get(_stream) or _streamless_pairs or _all_pairs
            )
        _tot = _subj_bd.get('total')
        if _tot:
            # The subject total row lists every teacher of the subject
            # across all streams of the grade.
            _tot['teacher'], _tot['tsc'] = _join_pairs(_all_pairs)

    subject_names = sorted(subject_perf.keys())

    available_grades = list(
        Student.all_objects.filter(school=school, is_active=True, status='Active')
        .values_list('class_name', flat=True).distinct().order_by('class_name')
    )

    all_exams_for_school = _scope_to_section(
        Exam.all_objects.filter(
            school=school, year=exam.year, is_deleted=False,
        ),
        section, sub_section,
    ).order_by('-year', '-term', 'name')

    # Only show exams that have published submissions or actual marks for the current grade
    if class_name_filter:
        from ..models import MarkSubmission, Mark as MarkModel

        complete_exam_ids = []
        for ex in all_exams_for_school:
            has_data = MarkSubmission.all_objects.filter(
                school=school,
                class_name=class_name_filter,
                exam_name=ex.name,
                term=ex.term,
                year=ex.year,
                status='published',
            ).values('subject').distinct().exists()
            if not has_data:
                has_data = MarkModel.all_objects.filter(
                    student__school=school,
                    class_name=class_name_filter,
                    exam_type=ex.name,
                    term=ex.term,
                    year=ex.year,
                ).values('subject').distinct().exists()
            if has_data:
                complete_exam_ids.append(ex.id)
        all_exams_for_school = all_exams_for_school.filter(id__in=complete_exam_ids)

    # Group exams by grade + term for the custom dropdown
    exam_groups_dict = {}
    seen_exam_keys = set()
    for ex in all_exams_for_school:
        key = (ex.name, ex.term, ex.year)
        if key in seen_exam_keys:
            continue
        grade_label = class_name_filter or ex.school_section or 'JSS'
        term_label = f"{grade_label} - {ex.term} ({ex.year})"
        if term_label not in exam_groups_dict:
            exam_groups_dict[term_label] = []
        exam_groups_dict[term_label].append({
            'id': ex.id,
            'name': ex.name,
        })
        seen_exam_keys.add(key)

    # Build ordered list of groups
    exam_groups = []
    for group_label, exams_list in exam_groups_dict.items():
        exam_groups.append({
            'label': group_label,
            'exams': exams_list,
        })

    # Performance over time: every exam THIS year that the selected grade
    # sat. Year-scoped exactly like the exam dropdown above, so the chart
    # can never drift into previous years.
    pot_exams = _scope_to_section(
        Exam.all_objects.filter(
            school=school, is_deleted=False, year=exam.year,
        ),
        section, sub_section,
    ).order_by('year', 'term', 'name')

    # Deduplicate P-O-T by exam name to avoid same-named exams in different sections
    seen_pot_names = set()
    pot_unique_exams = []
    for pe in pot_exams:
        key = (pe.name, pe.term, pe.year)
        if key in seen_pot_names:
            continue
        # Only include exams that have summaries for the current class
        pe_summaries = ExamSummary.all_objects.filter(
            school=school, exam_name=pe.name, term=pe.term, year=pe.year,
        )
        pe_summaries = _scope_to_section(pe_summaries, section, sub_section)
        if class_name_filter:
            pe_summaries = pe_summaries.filter(class_name=class_name_filter)
        if pe_summaries.exists():
            seen_pot_names.add(key)
            pot_unique_exams.append(pe)

    # Within a year+term the exams must be drawn in the order they were
    # sat — an opener always precedes that term's end-of-term. Exam has no
    # date column, so the name gives the stage (opener/mid/end) and
    # created_at breaks ties. Ordering by name alone sorted alphabetically
    # and drew "END OF TERM ASSESSMENT" before the "Opener Exam" that ran
    # ahead of it, so the trend read backwards inside the term.
    def _pot_order(e):
        n = (e.name or '').lower()
        stage = (1 if 'opener' in n else
                 2 if 'mid' in n else
                 3 if 'end' in n else 4)
        return (e.year or 0, TERM_ORDER.get(e.term, 9), stage, e.created_at)

    pot_unique_exams.sort(key=_pot_order)

    # Build time-series data: labels = exam names, per-stream mean points
    pot_labels = []
    pot_streams_data = {s: [] for s in streams}
    for pot_exam in pot_unique_exams:
        pot_summaries = ExamSummary.all_objects.filter(
            school=school, exam_name=pot_exam.name, term=pot_exam.term, year=pot_exam.year,
        )
        pot_summaries = _scope_to_section(pot_summaries, section, sub_section)
        if class_name_filter:
            pot_summaries = pot_summaries.filter(class_name=class_name_filter)

        if not pot_summaries.exists():
            continue

        # Get class name for label
        pot_labels.append(f"{grade_name} {pot_exam.term}, {pot_exam.name}, {pot_exam.year}")

        pot_all_marks = Mark.all_objects.filter(
            student__school=school,
            student_id__in=pot_summaries.values_list('student_id', flat=True).distinct(),
            term=pot_exam.term,
            year=pot_exam.year,
            exam_type=pot_exam.name,
            school_section=section,
        )
        if sub_section:
            pot_all_marks = pot_all_marks.filter(
                Q(sub_section=sub_section)
                | Q(sub_section__isnull=True)
                | Q(sub_section='')
            )

        for s in streams:
            s_ids = pot_summaries.filter(stream=s).values_list('student_id', flat=True).distinct()
            s_marks = pot_all_marks.filter(student_id__in=s_ids)
            total_pts = sum(m.points for m in s_marks)
            count = s_marks.count()
            mean_pts = round(total_pts / count, 4) if count else 0
            pot_streams_data[s].append(mean_pts)

    # ── Gender split + parity ───────────────────────────────────────────
    # Headcount of the sitters: snapshot entries preserve exam-day
    # membership; without a snapshot, fall back to the live roster.
    if snapshot_ctx:
        gender_streams = snapshot_ctx['gender_streams']
        total_girls = snapshot_ctx['total_girls']
        total_boys = snapshot_ctx['total_boys']
    else:
        gender_streams = {}
        total_girls = 0
        total_boys = 0
        for g_row in (
            Student.all_objects.filter(id__in=set(sat_ids) & roster_ids)
            .values('stream', 'gender').annotate(n=Count('id'))
        ):
            gs = gender_streams.setdefault(
                g_row['stream'] or '', {'girls': 0, 'boys': 0},
            )
            if g_row['gender'] == 'Female':
                gs['girls'] += g_row['n']
                total_girls += g_row['n']
            elif g_row['gender'] == 'Male':
                gs['boys'] += g_row['n']
                total_boys += g_row['n']

    # Split-bar percentages for the parity panel (50/50 when a stream has
    # no sitters, so the bar never renders empty).
    for _gs in gender_streams.values():
        _tot = (_gs.get('girls') or 0) + (_gs.get('boys') or 0)
        _gs['girls_pct'] = round(100 * (_gs.get('girls') or 0) / _tot) if _tot else 50
        _gs['boys_pct'] = 100 - _gs['girls_pct'] if _tot else 50

    # Exact per-gender means straight from scored Mark rows (same
    # non-absent + active rule as every other mean on this page). Empty
    # for snapshot-only data — the parity panel then shows headcounts.
    gender_stats = {}
    g_marks = Mark.all_objects.filter(
        student__school=school,
        exam_type=exam.name, term=exam.term, year=exam.year,
        school_section=section,
        is_absent=False, student__is_active=True,
    )
    if class_name_filter:
        g_marks = g_marks.filter(class_name=class_name_filter)
    if sub_section:
        g_marks = g_marks.filter(
            Q(sub_section=sub_section)
            | Q(sub_section__isnull=True) | Q(sub_section='')
        )
    for g_row in g_marks.values('student__gender').annotate(
            students=Count('student_id', distinct=True),
            n=Count('id'),
            mean_marks=Avg('score'),
            mean_points=Avg('points'),
    ):
        if not g_row['n']:
            continue
        gender = (g_row['student__gender'] or '').strip() or 'Not stated'
        gender_stats[gender] = {
            'students': g_row['students'],
            'marks': g_row['n'],
            'mean_marks': round(g_row['mean_marks'] or 0, 1),
            'mean_points': round(g_row['mean_points'] or 0, 4),
        }

    # Parity gap (girls − boys, in mean-mark points) for the panel.
    _gf = gender_stats.get('Female')
    _gm = gender_stats.get('Male')
    gender_gap = (
        round(_gf['mean_marks'] - _gm['mean_marks'], 2)
        if _gf and _gm else None
    )

    import json
    context = {
        'exam': exam,
        'exam_label': _exam_label_for((exam.name, exam.term, exam.year)),
        'grade_name': grade_name,
        'streams': streams,
        'students_who_sat': students_who_sat,
        'students_absent': students_absent,
        'sat_rate': (
            round(100 * students_who_sat / total_students)
            if total_students else 0
        ),
        'total_students': total_students,
        'subject_rows': subject_rows,
        'stream_stats': stream_stats,
        'overall_mean_points': overall_mean_points,
        'overall_mean_marks': overall_mean_marks,
        'mean_grade': mean_grade,
        'mean_grade_label': PLV_LABELS.get(mean_grade, mean_grade),
        'mm_change': mm_change,
        'mp_change': mp_change,
        'has_prev_data': has_prev_data,
        'prev_exam': prev_exam,
        'overall_plv': overall_plv,
        'overall_plv_label': PLV_LABELS.get(overall_plv, overall_plv),
        'gender_stats': gender_stats,
        'gender_gap': gender_gap,
        'gender_streams': gender_streams,
        'total_girls': total_girls,
        'total_boys': total_boys,
        'grade_breakdown': grade_breakdown,
        'total_row': total_row,
        'ordered_levels': breakdown_levels,
        'other_exams': other_exams,
        'available_grades': available_grades,
        'exam_groups': exam_groups,
        'current_exam_id': exam.id,
        # the Comparison Exam dropdown's preselection (None = auto baseline)
        'compare_exam_id': prev_exam.id if prev_exam else None,
        'is_admin': user_has_main_school_admin_override(request.user),
        'pot_labels_json': json.dumps(pot_labels),
        'pot_streams_data_json': json.dumps(pot_streams_data),
        'plv_labels': PLV_LABELS,
        'grade_breakdown_json': json.dumps(grade_breakdown),
        'total_row_json': json.dumps(total_row),
        'plv_labels_json': json.dumps(PLV_LABELS),
        'streams_json': json.dumps(streams),
        'stream_stats_json': json.dumps(stream_stats),
        'subject_breakdowns_json': json.dumps(subject_breakdowns),
        'subject_names': subject_names,
    }
    return render(request, 'students/analyse_exam.html', context)


@login_required(login_url='login')
@school_admin_required
def review_stream_submission(request):
    """
    Admin review screen for a full class stream. Admin decisions are applied to
    every submitted subject sheet in that stream for the selected assessment.
    """
    if not user_has_main_school_admin_override(request.user):
        messages.error(request, "You are not allowed to review submissions.")
        return redirect("select_exam")

    exam_id = request.GET.get("exam_id") or request.POST.get("exam_id")
    school = get_request_school(request)
    if not school:
        messages.error(request, "School context is required.")
        return redirect("welcome_page")

    section = get_request_school_section(request)

    # Determine the exam section (Exams don't have LOWER_PRIMARY, they use PRIMARY)
    exam_section_filter = 'PRIMARY' if section in ('LOWER_PRIMARY', 'PRIMARY') else 'JSS'

    # When exam_id is supplied (publish overview deep-link), load THAT exam.
    # Session workspace defaults to PRIMARY on admin login and must not reject
    # a JSS exam mid-publish — otherwise View bounces to manage_exams.
    exam = None
    if exam_id:
        exam = Exam.all_objects.filter(
            school=school, id=exam_id, is_deleted=False,
        ).first()
        if exam:
            exam_section_filter = 'PRIMARY' if exam.school_section == 'PRIMARY' else 'JSS'
    if not exam:
        exam = Exam.all_objects.filter(school=school, status="active", school_section=exam_section_filter, is_deleted=False).order_by("-year", "term", "name").first()
    if not exam:
        exam = Exam.all_objects.filter(school=school, school_section=exam_section_filter, is_deleted=False).order_by("-year", "term", "name").first()
    if not exam:
        messages.error(request, "Create an assessment first before reviewing stream submissions.")
        return redirect("manage_exams")

    class_name = request.GET.get("class_name") or request.POST.get("class_name")
    stream = request.GET.get("stream") or request.POST.get("stream")

    if class_name and not exam_covers_class(exam, class_name):
        messages.error(
            request,
            f"{exam.name} was not created for {class_name}.",
        )
        return redirect("manage_exams")

    if not class_name or not stream:
        exams = Exam.all_objects.filter(school=school, is_deleted=False).order_by("-year", "term", "name")
        stream_cards = []
        pairs = (
            SubjectAssignment.all_objects.filter(school=school, is_active=True)
            .values("class_name", "stream")
            .distinct()
            .order_by("class_name", "stream")
        )
        section = get_request_school_section(request)

        active_sub = request.GET.get('sub', '').strip().upper()
        if section == 'LOWER_PRIMARY':
            active_sub = 'LOWER'
        elif section == 'PRIMARY' and active_sub not in ('LOWER', 'UPPER'):
            active_sub = request.session.get('active_sub', 'UPPER')
        if section == 'PRIMARY' and active_sub not in ('LOWER', 'UPPER'):
            active_sub = 'UPPER'
        if section == 'PRIMARY':
            request.session['active_sub'] = active_sub
            request.session.modified = True

        if section in ('LOWER_PRIMARY', 'PRIMARY', 'JSS'):
            exam_db_section = 'PRIMARY' if section in ('LOWER_PRIMARY', 'PRIMARY') else 'JSS'
            exams = exams.filter(school_section=exam_db_section)
            pairs = pairs.filter(school_section=exam_db_section)
            if section == 'LOWER_PRIMARY':
                pairs = pairs.filter(sub_section='LOWER')
            elif section == 'PRIMARY':
                pairs = pairs.filter(sub_section=active_sub)
        for pair in pairs:
            _, totals = get_stream_submission_summary(pair["class_name"], pair["stream"], exam)
            stream_cards.append({
                "class_name": pair["class_name"],
                "stream": pair["stream"],
                "totals": totals,
            })

        context = {
            "exam": exam,
            "exams": exams,
            "stream_cards": stream_cards,
            "section": section,
            "active_sub": active_sub,
        }
        if section == 'PRIMARY':
            lower_count = Exam.all_objects.filter(school=school, school_section='PRIMARY', sub_section='LOWER', is_deleted=False).count()
            upper_count = Exam.all_objects.filter(school=school, school_section='PRIMARY', sub_section='UPPER', is_deleted=False).count()
            context["lower_exam_count"] = lower_count
            context["upper_exam_count"] = upper_count
        return render(request, "students/stream_review_list.html", context)

    # ── Detail view: class_name + stream provided ────────────────────
    section = get_request_school_section(request)
    # Only accept streams that belong to THIS exam's section (and sub-section),
    # not the session workspace — admin login defaults workspace to PRIMARY.
    pairs_qs = SubjectAssignment.all_objects.filter(
        school=school, is_active=True, school_section=exam.school_section,
    )
    if exam.sub_section:
        pairs_qs = pairs_qs.filter(sub_section=exam.sub_section)
    elif exam.school_section == 'PRIMARY' and section == 'LOWER_PRIMARY':
        pairs_qs = pairs_qs.filter(sub_section='LOWER')
    valid_pairs = set(pairs_qs.values_list("class_name", "stream").distinct())
    if (class_name, stream) not in valid_pairs:
        messages.error(request, "Select a valid class stream.")
        return redirect("manage_exams")

    rows, totals = get_stream_submission_summary(class_name, stream, exam)

    # ── Split rows: submitted (has MarkSubmission) vs in-progress ─────
    submitted_rows = []
    not_started_rows = []
    for row in rows:
        has_marks = row["captured_count"] > 0
        has_submission = row["submission"] is not None
        sub = row["submission"]
        missing = row["missing_count"]
        marks_complete = has_marks and missing == 0

        # ── Premium status ladder — one vocabulary for the whole section ──
        #   Not Started → In Progress → Awaiting Submission → Pending
        #   Review → Approved → Published, with Needs Revision as the
        #   exception that bounces a sheet back to the teacher.
        # Every stage maps 1:1 onto the real gates: publish_stream only
        # accepts approved/published sheets (can_publish) and approval
        # only accepts submitted + complete sheets (can_approve) — so the
        # label can never promise readiness the buttons won't honour.
        if sub and sub.status == "published":
            row["display_status"] = "Published"
            row["status_color"] = "green"
        elif sub and sub.status == "returned":
            row["display_status"] = "Needs Revision"
            row["status_color"] = "red"
        elif not has_marks and not sub:
            row["display_status"] = "Not Started"
            row["status_color"] = "gray"
        elif missing > 0:
            row["display_status"] = "In Progress"
            row["status_color"] = "orange"
        elif not sub:
            row["display_status"] = "Awaiting Submission"
            row["status_color"] = "orange"
        elif sub.status == "approved":
            row["display_status"] = "Approved"
            row["status_color"] = "indigo"
        else:
            # submitted (or any legacy status) — now waiting on the admin
            row["display_status"] = "Pending Review"
            row["status_color"] = "blue"

        # Publish readiness mirrors can_publish exactly: a sheet is
        # publishable once it is approved (or already published). The old
        # rule counted complete-but-unsubmitted sheets as ready while
        # publish_stream silently skipped them — the status said "ready"
        # and the gate said no, which is why the column felt broken.
        if sub is not None and sub.status == "published":
            row["publish_ready"] = True
            row["publish_blocker"] = ""
        elif sub is not None and sub.status == "approved" and missing == 0:
            row["publish_ready"] = True
            row["publish_blocker"] = ""
        else:
            row["publish_ready"] = False
            if not has_marks and not sub:
                row["publish_blocker"] = "Not started yet"
            elif missing > 0:
                row["publish_blocker"] = f"{missing} learner(s) missing marks"
            elif not sub:
                row["publish_blocker"] = "Awaiting submission"
            elif sub.status == "returned":
                row["publish_blocker"] = "Returned for revision"
            else:
                row["publish_blocker"] = "Awaiting approval"

        # Split: anything with marks — or a sheet the teacher already
        # lodged — belongs in the upper table so the admin can open it.
        # Gating on the submission alone hid every captured-but-unsubmitted
        # subject from the admin in the lower "not started" table.
        row["student_without_marks"] = f"{missing} / {row['total_students']} Don't have marks"
        if has_marks or has_submission:
            submitted_rows.append(row)
        else:
            not_started_rows.append(row)

    # ── Stream-level publish readiness (drives button state) ──────────
    publish_total = len(rows)
    already_published = sum(
        1 for r in rows if r["submission"] and r["submission"].status == "published"
    )
    ready_count = sum(1 for r in rows if r["publish_ready"])
    # quick_publish_stream only accepts status='active' — a closed/draft exam
    # must not show an enabled Publish button (the AJAX call would 404).
    exam_is_active = exam.status == "active"
    all_published = publish_total > 0 and already_published == publish_total
    all_ready = exam_is_active and publish_total > 0 and ready_count == publish_total

    # Helper-pill copy for the Publish button
    not_ready = publish_total - ready_count
    if publish_total == 0:
        ready_label = "No subjects in this stream"
    elif all_published:
        ready_label = f"All {publish_total} subjects published"
    elif not exam_is_active:
        ready_label = "Exam is closed"
    elif all_ready:
        ready_label = f"{publish_total}/{publish_total} ready"
    elif ready_count == 0:
        ready_label = f"0/{publish_total} ready — nothing approved yet"
    else:
        noun = "subject" if not_ready == 1 else "subjects"
        ready_label = f"{ready_count}/{publish_total} ready · {not_ready} {noun} not ready"

    if request.method == "POST":
        import bleach
        # Pending results stay workable until the exam is fully Released —
        # the lifecycle 'closed' flag must not block reviewing submissions.
        action_type = request.POST.get("action_type")
        admin_note = bleach.clean(request.POST.get("admin_note", "").strip())
        submissions = [
            row["submission"] for row in rows
            if row["submission"] and row["submission"].status in ["submitted", "approved", "published"]
        ]

        if not submissions:
            messages.error(request, "No submitted sheets are available for this stream yet.")
            return redirect(f"{request.path}?exam_id={exam.id}&class_name={class_name}&stream={stream}")

        if action_type == "return_subject":
            assignment_id = request.POST.get("assignment_id")
            target_row = next(
                (row for row in rows if str(row["assignment"].id) == str(assignment_id)),
                None,
            )
            target_submission = target_row["submission"] if target_row else None
            if not target_submission:
                messages.error(request, "That subject sheet has not been submitted yet.")
                return redirect(f"{request.path}?exam_id={exam.id}&class_name={class_name}&stream={stream}")

            target_submission.status = "returned"
            target_submission.admin_note = admin_note
            target_submission.reviewed_at = timezone.now()
            target_submission.published_at = None
            target_submission.published_by = None
            target_submission.save()

            # Unlock the assessment so the teacher can edit the returned sheet
            AssessmentLock.all_objects.filter(
                school=school,
                year=exam.year,
                term=exam.term,
                grade=class_name,
                exam_type=exam.name,
            ).update(is_locked=False)

            # Returning (especially a published sheet) changes what report
            # cards/leaderboards must show — evict before the redirect renders.
            invalidate_report_caches(
                school.pk, target_row["assignment"].class_name,
                target_row["assignment"].stream,
                exam.year, exam.term, exam.name,
            )

            messages.success(
                request,
                f"{target_row['subject_name']} has been returned to {target_row['teacher_name']} without affecting the other subjects."
            )

        elif action_type == "return_stream":
            for submission in submissions:
                submission.status = "returned"
                submission.admin_note = admin_note
                submission.reviewed_at = timezone.now()
                submission.published_at = None
                submission.published_by = None
                submission.save()

            # Unlock the assessment so teachers can edit returned sheets
            AssessmentLock.all_objects.filter(
                school=school,
                year=exam.year,
                term=exam.term,
                grade=class_name,
                exam_type=exam.name,
            ).update(is_locked=False)

            invalidate_report_caches(
                school.pk, class_name, stream,
                exam.year, exam.term, exam.name,
            )

            messages.success(request, f"{class_name} {stream} has been returned to teachers for correction.")

        elif action_type == "approve_stream":
            if not totals["can_approve"]:
                messages.error(request, "This stream cannot be approved until every subject is submitted and every learner has a score or AB.")
                return redirect(f"{request.path}?exam_id={exam.id}&class_name={class_name}&stream={stream}")
            for row in rows:
                submission = row["submission"]
                if not submission:
                    continue
                # Never downgrade an already-published sheet back to approved.
                if submission.status == "published":
                    continue
                submission.status = "approved"
                submission.admin_note = admin_note
                submission.reviewed_at = timezone.now()
                submission.save()
            messages.success(request, f"{class_name} {stream} has been approved as a complete stream.")

        elif action_type == "publish_stream":
            if not totals["can_publish"]:
                messages.error(request, "Approve all subject sheets in this stream before publishing.")
                return redirect(f"{request.path}?exam_id={exam.id}&class_name={class_name}&stream={stream}")

            # Get assignment details for populate_exam_summaries
            first_assignment = next(
                (row["assignment"] for row in rows if row.get("assignment")), None
            )

            for row in rows:
                submission = row["submission"]
                if not submission:
                    continue
                # Idempotent: keep the original publish timestamp/author.
                if submission.status == "published":
                    continue
                submission.status = "published"
                submission.admin_note = admin_note
                submission.published_at = timezone.now()
                submission.published_by = request.user
                if not submission.reviewed_at:
                    submission.reviewed_at = timezone.now()
                submission.save()

            # ── Rebuild ExamSummary snapshots for this grade ───────────
            # Sync before snapshot so ExamSummary ranks are fresh (not Celery-stale).
            from students.tasks import populate_exam_summaries
            if first_assignment:
                populate_exam_summaries.apply(kwargs={
                    'school_id': school.pk,
                    'grade': class_name,
                    'year': exam.year,
                    'term': exam.term,
                    'exam_name': exam.name,
                    'school_section': first_assignment.school_section,
                    'sub_section': first_assignment.sub_section,
                })

            # Clear Redis + stale snapshots FIRST, then rebuild snapshot.
            # (invalidate_report_caches comes from the module-level import at
            # the top of this file — a function-level import here would make
            # the name local to review_stream_submission and break the
            # earlier return_subject/return_stream invalidation calls.)
            invalidate_report_caches(
                school.pk, class_name, stream, exam.year, exam.term, exam.name,
            )

            # ── Build report card snapshot for this stream ─────────────
            from students.views.helpers import build_exam_result_snapshot
            build_exam_result_snapshot(
                school=school,
                exam=exam,
                class_name=class_name,
                stream=stream,
            )

            messages.success(request, f"{class_name} {stream} results have been published.")
            auto_close_exam_if_released(exam, school)

        return redirect(f"{request.path}?exam_id={exam.id}&class_name={class_name}&stream={stream}")

    return render(request, "students/stream_subject_detail.html", {
        "exam": exam,
        "class_name": class_name,
        "stream": stream,
        "rows": rows,
        "submitted_rows": submitted_rows,
        "not_started_rows": not_started_rows,
        "totals": totals,
        "publish_total": publish_total,
        "ready_count": ready_count,
        "all_published": all_published,
        "all_ready": all_ready,
        "ready_label": ready_label,
    })


@login_required(login_url='login')
@school_admin_required
def review_submission(request):
    """
    Admin review screen for one assessment sheet.
    Admin can return, approve, or publish a teacher submission.
    """
    if not user_has_main_school_admin_override(request.user):
        messages.error(request, "You are not allowed to review submissions.")
        return redirect("select_exam")

    assignment_id = request.GET.get("assignment_id") or request.POST.get("assignment_id")
    exam_id = request.GET.get("exam_id") or request.POST.get("exam_id")

    from ..security.integrity import compute_mark_checksum

    school = get_request_school(request)
    if not school:
        messages.error(request, "School context required.")
        return redirect("manage_exams")

    from .grading_engine import prefetch_school_grading
    prefetch_school_grading(school)

    assignment = SubjectAssignment.all_objects.filter(
        id=assignment_id,
        school=school,
        is_active=True,
    ).select_related("teacher_profile", "teacher_profile__user", "subject").first()

    if not assignment:
        messages.error(request, "Subject assignment not found.")
        return redirect("manage_exams")

    exam = Exam.all_objects.filter(
        id=exam_id,
        school=school,
        is_deleted=False,
    ).first()

    if not exam:
        messages.error(request, "Exam not found.")
        return redirect("manage_exams")

    # Exam.classes scoping: reviewing/approving/publishing a sheet for a
    # class this exam never covered is never legitimate.
    if not exam_covers_class(exam, assignment.class_name):
        messages.error(
            request,
            f"{exam.name} was not created for {assignment.class_name}.",
        )
        return redirect("manage_exams")

    # all_objects: the workspace-scoped default manager would resolve nothing
    # when the admin's workspace section differs from the sheet's section
    # (e.g. reviewing a JSS sheet from the PRIMARY workspace).
    submission = MarkSubmission.all_objects.filter(
        school=school,
        teacher=assignment.teacher_profile,
        subject=assignment.subject,
        class_name=assignment.class_name,
        stream=assignment.stream,
        exam_name=exam.name,
        term=exam.term,
        year=exam.year,
        school_section=assignment.school_section,
        sub_section=assignment.sub_section,
    ).first()

    if request.method == "POST":
        import bleach
        action_type = request.POST.get("action_type")
        admin_note = bleach.clean(request.POST.get("admin_note", "").strip())
        school = get_request_school(request)

        if action_type == "save_admin_scores":
            if not user_has_main_school_admin_override(request.user):
                if request.headers.get("X-Requested-With") == "XMLHttpRequest":
                    return JsonResponse({"success": False, "error": "Only the Main School Admin can override published result scores."})
                messages.error(request, "Only the Main School Admin can override published result scores.")
                return redirect(
                    f"{request.path}?assignment_id={assignment.id}&exam_id={exam.id}"
                )

            # Same gate as every teacher write path — an admin override must
            # not edit marks inside a locked assessment (unlock first).
            if AssessmentLock.all_objects.filter(
                school=school,
                year=exam.year,
                term=exam.term,
                grade=assignment.class_name,
                exam_type=exam.name,
                is_locked=True,
            ).exists():
                if request.headers.get("X-Requested-With") == "XMLHttpRequest":
                    return JsonResponse({"success": False, "error": "Assessment is locked by admin"})
                messages.error(request, "Assessment is locked by admin")
                return redirect(
                    f"{request.path}?assignment_id={assignment.id}&exam_id={exam.id}"
                )

            try:
                maximum_marks = int(request.POST.get("maximum_marks") or 100)
            except ValueError:
                maximum_marks = 100

            if maximum_marks <= 0:
                if request.headers.get("X-Requested-With") == "XMLHttpRequest":
                    return JsonResponse({"success": False, "error": "Total marks must be greater than zero."})
                messages.error(request, "Total marks must be greater than zero.")
                return redirect(
                    f"{request.path}?assignment_id={assignment.id}&exam_id={exam.id}"
                )

            corrected_count = 0
            students_for_sheet = get_subject_students(
                assignment.class_name,
                assignment.stream,
                assignment.subject,
                school=school,
            )

            # ── Which Subject Paper is being edited (Subject Paper switcher) ──
            _paper = (request.POST.get("subject_paper") or "").strip()
            if not _paper:
                # no papers configured for this subject → legacy single-paper marks
                _paper = ""

            # ── BULK READ: fetch existing marks in ONE query (fixes N+1) ──
            existing_marks = Mark.all_objects.filter(
                school=school,
                student__in=students_for_sheet,
                subject=assignment.subject,
                term=exam.term,
                exam_type=exam.name,
                year=exam.year,
                school_section=assignment.school_section,
                sub_section=assignment.sub_section,
            )
            if _paper:
                # legacy marks (paper='') belong to the first configured paper
                _first_paper_name = _get_first_paper_name(school, assignment, exam)
                if _paper == _first_paper_name:
                    existing_marks = existing_marks.filter(paper__in=[_paper, ''])
                else:
                    existing_marks = existing_marks.filter(paper=_paper)
            else:
                existing_marks = existing_marks.filter(paper='')
            existing_map = {m.student_id: m for m in existing_marks}

            # ── PHASE 1: Validate all inputs + build operation lists ────────
            marks_to_delete_ids = []
            marks_to_create = []
            religion_student_updates = []
            religion_opposite_deletes = []

            for student in students_for_sheet:
                value = request.POST.get(f"score_{student.id}", "").strip()
                if not value:
                    continue

                _adm_lookup = dict(
                    school=school,
                    student=student,
                    subject=assignment.subject,
                    term=exam.term,
                    exam_type=exam.name,
                    year=exam.year,
                    school_section=assignment.school_section,
                    sub_section=assignment.sub_section,
                    paper=_paper,
                )

                if value.upper() == "AB":
                    _adm_ab = Mark(
                        **_adm_lookup,
                        raw_score=None,
                        maximum_marks=maximum_marks,
                        score=0,
                        is_absent=True,
                        performance_level='AB',
                        points=0,
                        primary_raw_score='AB' if assignment.school_section == 'PRIMARY' else '',
                        primary_performance_point='AB' if assignment.school_section == 'PRIMARY' else '',
                        primary_descriptor=to_primary_descriptor('AB', assignment.school_section),
                    )
                    _adm_ab.integrity_checksum = compute_mark_checksum(_adm_ab)
                    marks_to_create.append(_adm_ab)
                    if student.id in existing_map:
                        marks_to_delete_ids.append(existing_map[student.id].id)
                    corrected_count += 1
                    if assignment.subject.code in RELIGION_SUBJECTS:
                        religion_tag = RELIGION_TAG.get(assignment.subject.code, "")
                        religion_student_updates.append((student.id, religion_tag))
                        opposite = _resolve_opposite_religion_subject(school, assignment)
                        if opposite:
                            religion_opposite_deletes.append((student.id, opposite))
                    continue

                parse_status, raw_score, parse_error = _parse_mark_score(value, maximum_marks)
                if parse_status != 'score':
                    _err = f"{student.name}: {parse_error or 'Use a whole number or AB.'}"
                    if request.headers.get("X-Requested-With") == "XMLHttpRequest":
                        return JsonResponse({"success": False, "error": _err})
                    messages.error(request, _err)
                    return redirect(
                        f"{request.path}?assignment_id={assignment.id}&exam_id={exam.id}"
                    )

                pct = round((raw_score / maximum_marks) * 100)
                adm_perf_level, adm_perf_points = get_performance_level(
                    pct,
                    subject_id=assignment.subject_id if assignment else None,
                    section=assignment.school_section if assignment else None,
                    sub_section=assignment.sub_section if assignment else None,
                    school=school,
                )
                _adm_num = Mark(
                    **_adm_lookup,
                    raw_score=raw_score,
                    maximum_marks=maximum_marks,
                    score=pct,
                    is_absent=False,
                    performance_level=adm_perf_level,
                    points=adm_perf_points,
                    primary_raw_score='',
                    primary_performance_point='',
                    primary_descriptor=to_primary_descriptor(adm_perf_level, assignment.school_section),
                )
                _adm_num.integrity_checksum = compute_mark_checksum(_adm_num)
                marks_to_create.append(_adm_num)
                if student.id in existing_map:
                    marks_to_delete_ids.append(existing_map[student.id].id)
                corrected_count += 1
                if assignment.subject.code in RELIGION_SUBJECTS:
                    religion_tag = RELIGION_TAG.get(assignment.subject.code, "")
                    religion_student_updates.append((student.id, religion_tag))
                    opposite = _resolve_opposite_religion_subject(school, assignment)
                    if opposite:
                        religion_opposite_deletes.append((student.id, opposite))

            # ── PHASE 2: Atomic bulk write — all deletes + creates in one transaction ──
            with transaction.atomic():
                from students.models import MarkAuditLog
                if marks_to_delete_ids:
                    from ..security.protection import backup_marks_before_delete
                    backup_marks_before_delete(
                        Mark.all_objects.filter(id__in=marks_to_delete_ids),
                        reason="save_admin_scores: admin overriding published scores",
                        request=request,
                    )
                    _del_marks = list(Mark.all_objects.filter(id__in=marks_to_delete_ids).values(
                        'student_id', 'subject_id', 'score', 'raw_score', 'is_absent', 'term', 'year', 'exam_type',
                    ))
                    _audit_del = [
                        MarkAuditLog(
                            actor=request.user, school=school, action='delete',
                            student_id=m['student_id'], subject_id=m['subject_id'],
                            term=m['term'], year=m['year'], exam_type=m['exam_type'] or '',
                            old_raw_score=m['raw_score'], old_score=m['score'], old_is_absent=m['is_absent'],
                        ) for m in _del_marks
                    ]
                    Mark.all_objects.filter(id__in=marks_to_delete_ids).delete()

                if marks_to_create:
                    Mark.all_objects.bulk_create(marks_to_create, batch_size=250)
                    _audit_creates = [
                        MarkAuditLog(
                            actor=request.user, school=school, action='create',
                            student_id=m.student_id, subject_id=m.subject_id,
                            term=m.term, year=m.year, exam_type=m.exam_type or '',
                            new_raw_score=m.raw_score, new_score=m.score, new_is_absent=m.is_absent,
                            new_performance_level=m.performance_level,
                        ) for m in marks_to_create
                    ]
                    _all_audit = _audit_del + _audit_creates if '_audit_del' in locals() else _audit_creates
                    MarkAuditLog.objects.bulk_create(_all_audit, batch_size=250)

                if religion_student_updates:
                    student_ids = [sid for sid, _ in religion_student_updates]
                    _, religion_tag = religion_student_updates[0]
                    Student.all_objects.filter(id__in=student_ids).update(religion=religion_tag)

                if religion_opposite_deletes:
                    from django.db.models import Q
                    q_objects = Q()
                    for student_id, opposite_subject in religion_opposite_deletes:
                        q_objects |= Q(student_id=student_id, subject=opposite_subject)
                    Mark.all_objects.filter(
                        q_objects,
                        school=school,
                        term=exam.term,
                        exam_type=exam.name,
                        year=exam.year,
                        school_section=assignment.school_section,
                        sub_section=assignment.sub_section,
                    ).delete()

            if submission:
                if admin_note:
                    submission.admin_note = admin_note
                if submission.status != "published":
                    submission.status = "submitted"
                    submission.published_at = None
                submission.reviewed_at = timezone.now()
                submission.save()

            # ── Rebuild ExamSummary snapshots for this grade ───────────
            from students.tasks import populate_exam_summaries
            try:
                populate_exam_summaries.delay(
                    school_id=school.pk,
                    grade=assignment.class_name,
                    year=exam.year,
                    term=exam.term,
                    exam_name=exam.name,
                    school_section=assignment.school_section,
                    sub_section=assignment.sub_section,
                )
            except Exception as broker_exc:
                # Broker briefly unavailable — run inline so summaries stay
                # fresh instead of failing the whole request.
                logger.warning("populate_exam_summaries broker unavailable (%s); running inline", broker_exc)
                populate_exam_summaries(
                    school_id=school.pk,
                    grade=assignment.class_name,
                    year=exam.year,
                    term=exam.term,
                    exam_name=exam.name,
                    school_section=assignment.school_section,
                    sub_section=assignment.sub_section,
                )

            invalidate_report_caches(
                school.pk, assignment.class_name, assignment.stream,
                exam.year, exam.term, exam.name,
            )

            messages.success(request, f"{corrected_count} learner score correction(s) saved.")

            if request.headers.get("X-Requested-With") == "XMLHttpRequest":
                return JsonResponse({"success": True, "corrected_count": corrected_count})

        elif action_type == "return_submission":
            if not submission:
                messages.error(request, "This marksheet has not been submitted yet.")
                return redirect(
                    f"{request.path}?assignment_id={assignment.id}&exam_id={exam.id}"
                )
            with transaction.atomic():
                submission.status = "returned"
                submission.admin_note = admin_note
                submission.reviewed_at = timezone.now()
                submission.published_at = None
                submission.published_by = None
                submission.save()

                # Unlock the assessment so the teacher can edit the returned sheet
                AssessmentLock.all_objects.filter(
                    school=school,
                    year=exam.year,
                    term=exam.term,
                    grade=assignment.class_name,
                    exam_type=exam.name,
                ).update(is_locked=False)

            # A return (esp. of a published sheet) changes report-card state.
            invalidate_report_caches(
                school.pk, assignment.class_name, assignment.stream,
                exam.year, exam.term, exam.name,
            )

            messages.success(request, "Assessment sheet has been returned to the teacher for correction.")

        elif action_type == "approve_submission":
            if not submission:
                messages.error(request, "This marksheet has not been submitted yet.")
                return redirect(
                    f"{request.path}?assignment_id={assignment.id}&exam_id={exam.id}"
                )
            # Never silently downgrade a published sheet back to approved.
            if submission.status == "published":
                messages.error(
                    request,
                    "This sheet is already published. Withdraw the results before changing its approval status.",
                )
                return redirect(
                    f"{request.path}?assignment_id={assignment.id}&exam_id={exam.id}"
                )
            total_students = get_religion_aware_student_count(
                assignment.class_name,
                assignment.stream,
                assignment.subject,
                school=school,
            )

            captured_count = get_subject_marks(
                assignment.class_name,
                assignment.stream,
                assignment.subject,
                exam.term,
                exam.name,
                exam.year,
            ).count()

            missing_count = max(total_students - captured_count, 0)

            if missing_count > 0:
                messages.error(
                    request,
                    f"This sheet cannot be approved because {missing_count} learner(s) still have no score or AB."
                )
                return redirect(
                    f"{request.path}?assignment_id={assignment.id}&exam_id={exam.id}"
                )

            submission.status = "approved"
            submission.admin_note = admin_note
            submission.reviewed_at = timezone.now()
            submission.save()

            messages.success(request, "Assessment sheet has been approved.")

        elif action_type == "publish_submission":
            if not submission:
                messages.error(request, "This marksheet has not been submitted yet.")
                return redirect(
                    f"{request.path}?assignment_id={assignment.id}&exam_id={exam.id}"
                )
            # A returned sheet is mid-correction — publishing it would ship
            # marks the teacher was told to revise. Already-published is a
            # no-op (keeps the original publish timestamp/author).
            if submission.status == "returned":
                messages.error(
                    request,
                    "This sheet was returned to the teacher. It must be resubmitted before publishing.",
                )
                return redirect(
                    f"{request.path}?assignment_id={assignment.id}&exam_id={exam.id}"
                )
            if submission.status == "published":
                messages.success(request, "This sheet is already published.")
                return redirect(
                    f"{request.path}?assignment_id={assignment.id}&exam_id={exam.id}"
                )
            total_students = get_religion_aware_student_count(
                assignment.class_name,
                assignment.stream,
                assignment.subject,
                school=school,
            )

            captured_count = get_subject_marks(
                assignment.class_name,
                assignment.stream,
                assignment.subject,
                exam.term,
                exam.name,
                exam.year,
            ).count()

            missing_count = max(total_students - captured_count, 0)

            if missing_count > 0:
                messages.error(
                    request,
                    f"This sheet cannot be published because {missing_count} learner(s) still have no score or AB."
                )
                return redirect(
                    f"{request.path}?assignment_id={assignment.id}&exam_id={exam.id}"
                )

            submission.status = "published"
            submission.admin_note = admin_note
            submission.published_at = timezone.now()
            submission.published_by = request.user

            if not submission.reviewed_at:
                submission.reviewed_at = timezone.now()

            submission.save()

            # ── Rebuild ExamSummary snapshots for this grade ───────────
            from students.tasks import populate_exam_summaries
            populate_exam_summaries.apply(kwargs={
                'school_id': school.pk,
                'grade': assignment.class_name,
                'year': exam.year,
                'term': exam.term,
                'exam_name': exam.name,
                'school_section': assignment.school_section,
                'sub_section': assignment.sub_section,
            })

            invalidate_report_caches(
                school.pk, assignment.class_name, assignment.stream,
                exam.year, exam.term, exam.name,
            )

            # ── Build report card snapshot for this stream ─────────────
            from students.views.helpers import build_exam_result_snapshot
            build_exam_result_snapshot(
                school=school,
                exam=exam,
                class_name=assignment.class_name,
                stream=assignment.stream,
            )

            messages.success(request, "Assessment sheet has been published.")
        # Keep the Subject Paper selection across the post-save reload
        _paper_q = (request.POST.get("subject_paper") or "").strip()
        _paper_param = f"&paper={_paper_q}" if _paper_q else ""
        return redirect(
            f"{request.path}?assignment_id={assignment.id}&exam_id={exam.id}{_paper_param}"
        )

    students = get_subject_students(
        assignment.class_name,
        assignment.stream,
        assignment.subject,
    )

    # ── Subject Paper switcher: which paper these marks belong to ──
    paper_section = (
        'JSS' if exam.school_section == 'JSS'
        else ('UPPER' if exam.sub_section == 'UPPER' else 'LOWER')
    )
    subject_papers = []
    if assignment.subject:
        subject_papers = list(
            SubjectPaper.all_objects.filter(
                school=school, section=paper_section,
                subject_name=assignment.subject.name,
            ).order_by('paper_name')
        )
    selected_paper = None
    if subject_papers:
        _raw_paper = (request.GET.get('paper') or '').strip()
        _pid = _safe_id(_raw_paper)
        if _pid:
            selected_paper = next((p for p in subject_papers if p.id == _pid), None)
        if selected_paper is None and _raw_paper:
            # ?paper= may carry the paper NAME (post-save redirect)
            selected_paper = next(
                (p for p in subject_papers if p.paper_name.lower() == _raw_paper.lower()),
                None,
            )
        if selected_paper is None:
            selected_paper = subject_papers[0]
    selected_paper_name = selected_paper.paper_name if selected_paper else ''

    marks_qs = get_subject_marks(
        assignment.class_name,
        assignment.stream,
        assignment.subject,
        exam.term,
        exam.name,
        exam.year,
    ).select_related("student")
    if selected_paper_name:
        if selected_paper.id == subject_papers[0].id:
            # legacy marks (saved before papers were configured) belong to paper 1
            marks_qs = marks_qs.filter(paper__in=[selected_paper_name, ''])
        else:
            marks_qs = marks_qs.filter(paper=selected_paper_name)

    marks_by_student = {
        mark.student_id: mark
        for mark in marks_qs
    }

    # ── Batch-fetch latest audit actor per student (fixes "Updated By") ──
    from students.models import MarkAuditLog
    student_ids = [s.id for s in students]
    updated_by_map = {}
    if student_ids:
        _latest_audits = MarkAuditLog.objects.filter(
            school=school,
            student_id__in=student_ids,
            subject=assignment.subject,
            term=exam.term,
            year=exam.year,
            exam_type=exam.name,
            action__in=('create', 'update'),
        ).select_related('actor').order_by('-timestamp')
        for entry in _latest_audits:
            if entry.student_id not in updated_by_map:
                if entry.actor:
                    updated_by_map[entry.student_id] = entry.actor.get_full_name() or entry.actor.username
                else:
                    updated_by_map[entry.student_id] = "System"

    learner_rows = []

    for student in students:
        mark = marks_by_student.get(student.id)

        if mark:
            if mark.is_absent:
                score_display = "AB"
                editable_score = "AB"
                percentage_display = "AB"
                performance_level = "Absent"
                points_display = "0"
                row_status = "Absent"
            else:
                score_display = mark.raw_score if mark.raw_score is not None else mark.score
                editable_score = mark.raw_score if mark.raw_score is not None else mark.score
                percentage_display = f"{mark.score}%"
                performance_level, points_display = get_performance_level(
                    mark.score,
                    subject_id=assignment.subject_id,
                    section=assignment.school_section,
                    sub_section=assignment.sub_section,
                    school=school,
                )
                row_status = "Captured"
            updated_on = mark.updated_at.strftime("%d/%m/%Y") if mark.updated_at else "-"
        else:
            score_display = "-"
            editable_score = ""
            percentage_display = "-"
            performance_level = "Missing"
            points_display = "-"
            row_status = "Missing"
            updated_on = "-"

        learner_rows.append({
            "student_id": student.id,
            "admission_no": student.admission_no,
            "name": student.name,
            "score_display": score_display,
            "editable_score": editable_score,
            "percentage_display": percentage_display,
            "performance_level": performance_level,
            "points_display": points_display,
            "row_status": row_status,
            "updated_by": updated_by_map.get(student.id, assignment.teacher_profile.get_full_title() if (assignment.teacher_profile and mark) else "—") if mark else "-",
            "updated_on": updated_on,
        })

    total_students = len(students)
    captured_count = marks_qs.count()
    absent_count = marks_qs.filter(is_absent=True).count()
    missing_count = max(total_students - captured_count, 0)

    mean_score = marks_qs.filter(is_absent=False).aggregate(
        average_score=Avg("score")
    )["average_score"]

    mean_score = round(mean_score, 1) if mean_score is not None else 0

    if submission:
        submission_status = submission.get_status_display()
    elif captured_count == 0:
        submission_status = "Not Started"
    elif missing_count == 0:
        submission_status = "Ready for Submission"
    else:
        submission_status = "In Progress"

    _first_mark = marks_qs.first()

    context = {
        "assignment": assignment,
        "exam": exam,
        "teacher": assignment.teacher_profile,
        "subject_name": assignment.subject.name,
        "learner_rows": learner_rows,
        "total_students": total_students,
        "captured_count": captured_count,
        "absent_count": absent_count,
        "missing_count": missing_count,
        "mean_score": mean_score,
        "submission": submission,
        "submission_status": submission_status,
        "current_maximum_marks": (
            selected_paper.out_of if selected_paper
            else (_first_mark.maximum_marks if _first_mark else 100)
        ),
        "admin_override_enabled": user_has_main_school_admin_override(request.user),
        "subject_papers": subject_papers,
        "selected_paper": selected_paper,
        "selected_paper_name": selected_paper_name,
    }

    return render(request, "students/review_submission.html", context)

@login_required(login_url='login')
@school_admin_required
def manage_assessment_locks(request):
    """
    Allows the school ICT admin to lock/unlock assessment data-entry screens.
    Supports instant AJAX toggle updates and auto-detects the current Kenyan term.
    """
    current_year  = datetime.date.today().year
    current_month = datetime.date.today().month

    # Derive active term from the Kenyan school calendar
    if 1 <= current_month <= 4:
        calculated_term = 'Term 1'
    elif 5 <= current_month <= 8:
        calculated_term = 'Term 2'
    else:
        calculated_term = 'Term 3'

    current_term = request.GET.get('term', calculated_term).strip().replace('+', ' ')
    try:
        selected_year = int(request.GET.get('year', current_year))
    except (ValueError, TypeError):
        selected_year = current_year

    school = get_request_school(request)
    if not school:
        messages.error(request, "School context is required.")
        return redirect('welcome_page')

    section = get_request_school_section(request)

    # --- AJAX toggle ---
    if request.method == 'POST' and request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        try:
            data         = json.loads(request.body)
            payload_term = data.get('term', current_term).strip().replace('+', ' ')
            payload_year = data.get('year', selected_year)

            # Validate grade belongs to the current section
            # Validate grade belongs to the current section
            allowed_grades = LOWER_PRIMARY_GRADE_CHOICES if section == 'LOWER_PRIMARY' else PRIMARY_GRADE_CHOICES if section == 'PRIMARY' else JSS_GRADE_CHOICES
            if data.get('grade') not in allowed_grades:
                return JsonResponse({'status': 'error', 'message': 'Invalid grade for current section.'}, status=403)

            valid_exam_types = ['Opener Assessment', 'Mid Term Assessment', 'End Term Assessment']
            if data.get('exam_type') not in valid_exam_types:
                return JsonResponse({'status': 'error', 'message': 'Invalid assessment type.'}, status=400)

            with transaction.atomic():
                lock_school_section = 'PRIMARY' if section in ('LOWER_PRIMARY', 'PRIMARY') else 'JSS'
                lock_sub_section = 'LOWER' if section == 'LOWER_PRIMARY' else ('UPPER' if section == 'PRIMARY' else None)
                lock_obj, _ = AssessmentLock.objects.update_or_create(
                    school=school,
                    year=payload_year, term=payload_term,
                    grade=data.get('grade'), exam_type=data.get('exam_type'),
                    defaults={
                        'is_locked': data.get('is_locked'),
                        'school_section': lock_school_section,
                        'sub_section': lock_sub_section,
                    }
                )
            return JsonResponse({'status': 'success', 'is_locked': lock_obj.is_locked})
        except Exception:
            import logging
            logger = logging.getLogger(__name__)
            logger.exception("Assessment lock toggle failed")
            return JsonResponse({'status': 'error', 'message': 'An error occurred. Please try again.'}, status=400)

    # --- Build lock state grid ---
    grade_choices = LOWER_PRIMARY_GRADE_CHOICES if section == 'LOWER_PRIMARY' else PRIMARY_GRADE_CHOICES if section == 'PRIMARY' else JSS_GRADE_CHOICES
    
    lock_map = {
        (lock.grade, lock.exam_type): lock.is_locked
        for lock in AssessmentLock.all_objects.filter(school=school, year=selected_year, term=current_term)
    }
    assessments_list = ['Opener Assessment', 'Mid Term Assessment', 'End Term Assessment']
    portal_data = [
        {
            'grade_name': grade,
            'assessments': [
                {'name': exam, 'is_locked': lock_map.get((grade, exam), False)}
                for exam in assessments_list
            ]
        }
        for grade in grade_choices
    ]

    return render(request, 'students/assessment_locks.html', {
        'current_year': selected_year,
        'current_term': current_term,
        'portal_data':  portal_data,
    })


# ==============================================================================
# PRIMARY SECTION — Mark Entry (mirrors JSS select_exam flow)
# ==============================================================================

PRIMARY_GRADE_CHOICES = ['Grade 4', 'Grade 5', 'Grade 6']
LOWER_PRIMARY_GRADE_CHOICES = ['Grade 1', 'Grade 2', 'Grade 3']


def _get_primary_performance(percentage, school=None, section=None, sub_section=None, subject_id=None):
    """Return (descriptor, points) for a primary percentage score.
    Uses the unified grading engine for instant cached lookups.

    Pass `school` and `section` explicitly from broadsheet/report callers —
    the thread-local ContextVar is set to 'BOTH' for admin users and never
    matches any cached GradingAssignment key.
    """
    import logging
    from ..school_scope import get_current_school, get_current_school_section

    if not school:
        school = get_current_school()
    if not section:
        section = get_current_school_section()

    if section == 'LOWER_PRIMARY':
        section = 'PRIMARY'
        sub_section = sub_section or 'LOWER'

    if school and section:
        from .grading_engine import resolve_scale_fast, prefetch_school_grading
        scale_data = resolve_scale_fast(school.pk, section, sub_section, subject_id=subject_id)
        if not scale_data:
            prefetch_school_grading(school)
            scale_data = resolve_scale_fast(school.pk, section, sub_section, subject_id=subject_id)
        if scale_data:
            return get_subject_level_fast(percentage, scale_data)

    logging.getLogger("students.exams").error(
        "GradingScale.subject_scale missing for school_id=%s section=%s sub_section=%s. "
        "Primary descriptor cannot be resolved. "
        "Configure it at /school-admin/grading-config/.",
        getattr(school, 'id', None), section, sub_section,
    )
    # '-' rather than a 'NO CONFIG' sentinel, which used to be printed as the
    # pupil's descriptor on report cards.
    return '-', 0


@login_required(login_url='login')
@tenant_read_only_required
@rate_limit("mark_entry", max_requests=30, window_seconds=60, methods=["POST"])
def select_exam_primary(request):
    """
    Primary teacher mark entry screen.
    Identical flow to JSS select_exam — teacher enters a score or AB per learner.
    Performance levels use Primary CBC scale (EE/ME/AE/BE) instead of JSS KJSEA.
    """
    if not user_can_mutate_marks(request.user):
        raise PermissionDenied("Only teachers and school admins may enter marks.")

    try:
        teacher = get_school_object_or_403(Teacher, request, user=request.user)
    except (PermissionDenied, Http404):
        messages.error(request, "No teacher profile is linked to this account.")
        return redirect('home_alt')

    assignment_id = request.GET.get('assignment_id') or request.POST.get('assignment_id')
    exam_id = request.GET.get('exam_id') or request.POST.get('exam_id')

    from ..security.integrity import compute_mark_checksum

    school = get_request_school(request)
    section = get_request_school_section(request)

    # Workspace must match SchoolScopedManager + tenant IDOR exactly:
    #   PRIMARY  → sub_section='UPPER' only
    #   LOWER_PRIMARY → sub_section='LOWER' only
    #   JSS → no sub_section
    # If the list uses a looser filter than open, some rows 403 and HTMX
    # silently fails to swap — tap looks dead.
    # Legacy rows may have sub_section=NULL: include them when the class
    # belongs to this sub-section (same policy the open path applies).
    from .constants import LOWER_PRIMARY_CLASSES, UPPER_PRIMARY_CLASSES

    if section == 'LOWER_PRIMARY':
        exam_section = 'PRIMARY'
        exam_sub_section = 'LOWER'
        _sub_ok_classes = LOWER_PRIMARY_CLASSES
    elif section == 'PRIMARY':
        exam_section = 'PRIMARY'
        exam_sub_section = 'UPPER'
        _sub_ok_classes = UPPER_PRIMARY_CLASSES
    else:
        exam_section = 'JSS'
        exam_sub_section = None
        _sub_ok_classes = None

    assignments = (
        SubjectAssignment.all_objects
        .filter(school=school, teacher_profile=teacher, school_section=exam_section, is_active=True)
        .select_related('teacher_profile__user', 'subject')
        .order_by('class_name', 'stream', 'subject__code')
    )
    if exam_sub_section:
        from django.db.models import Q
        assignments = assignments.filter(
            Q(sub_section=exam_sub_section)
            | (Q(sub_section__isnull=True) & Q(class_name__in=_sub_ok_classes))
        )

    active_exams = Exam.all_objects.filter(
        school=school, status='active', school_section=exam_section, is_deleted=False
    ).order_by('-created_at')
    if exam_sub_section:
        active_exams = active_exams.filter(
            Q(sub_section=exam_sub_section) | Q(sub_section__isnull=True)
        )
    _teacher_classes = set(assignments.values_list('class_name', flat=True))
    if _teacher_classes:
        _class_q = Q(classes=[])
        for _cn in _teacher_classes:
            _class_q |= Q(classes__contains=[_cn])
        active_exams = active_exams.filter(_class_q)
    active_exams = active_exams[:1]

    selected_assignment = None
    selected_exam = None
    students = None
    submission = None
    is_locked = False
    is_submitted = False
    current_maximum_marks = 100

    if assignment_id and exam_id:
        # Own assignment: load with all_objects (same universe as the list),
        # then apply the same section policy as the list filter so a row that
        # appears is always openable (list/open parity — no silent 403).
        selected_assignment = SubjectAssignment.all_objects.filter(
            school=school, id=assignment_id, teacher_profile=teacher, is_active=True,
        ).first()
        if selected_assignment is None:
            selected_assignment = get_school_object_or_403(
                SubjectAssignment,
                request,
                id=assignment_id,
                teacher_profile=teacher,
            )
        else:
            # Same sub-section policy as the list filter so a listed row always opens.
            if selected_assignment.school_section != exam_section:
                messages.error(request, "That assessment belongs to a different section.")
                return _htmx_redirect(request, reverse('select_exam_primary'))
            if exam_sub_section:
                sub = selected_assignment.sub_section
                sub_ok = (sub == exam_sub_section) or (
                    sub is None and selected_assignment.class_name in _sub_ok_classes
                )
                if not sub_ok:
                    messages.error(request, "That assessment belongs to a different sub-section.")
                    return _htmx_redirect(request, reverse('select_exam_primary'))

        # Exam open: same universe + policy as active_exams list above so a
        # listed row always opens (list/open parity — no silent 403/404).
        # objects manager forces sub_section='UPPER'/'LOWER' and rejects NULL;
        # the list allows NULL legacy exams via all_objects.
        selected_exam = Exam.all_objects.filter(
            school=school,
            id=exam_id,
            status='active',
            is_deleted=False,
            school_section=exam_section,
        ).first()
        if selected_exam is None:
            selected_exam = get_school_object_or_403(
                Exam,
                request,
                id=exam_id,
                status='active',
            )
        elif exam_sub_section:
            exam_sub = selected_exam.sub_section
            if not (exam_sub == exam_sub_section or exam_sub is None):
                messages.error(request, "That exam belongs to a different sub-section.")
                return _htmx_redirect(request, reverse('select_exam_primary'))

        # Exam.classes scoping must hold on the open path too — a crafted
        # URL cannot open a sheet for a class the exam was never assigned.
        if not exam_covers_class(selected_exam, selected_assignment.class_name):
            messages.error(
                request,
                f"{selected_exam.name} was not created for "
                f"{selected_assignment.class_name}.",
            )
            return _htmx_redirect(request, reverse('select_exam_primary'))

        is_locked = AssessmentLock.all_objects.filter(
            school=school,
            year=selected_exam.year,
            term=selected_exam.term,
            grade=selected_assignment.class_name,
            exam_type=selected_exam.name,
            is_locked=True,
        ).exists()

        submission = MarkSubmission.objects.filter(
            school=school,
            teacher=teacher,
            subject=selected_assignment.subject,
            class_name=selected_assignment.class_name,
            stream=selected_assignment.stream,
            exam_name=selected_exam.name,
            term=selected_exam.term,
            year=selected_exam.year,
            school_section=selected_assignment.school_section,
            sub_section=selected_assignment.sub_section,
        ).first()

        is_submitted = submission is not None and submission.status in [
            "submitted",
            "approved",
            "published",
        ]

        existing_mark_for_max = Mark.all_objects.filter(
            school=school,
            subject=selected_assignment.subject,
            term=selected_exam.term,
            exam_type=selected_exam.name,
            year=selected_exam.year,
            class_name=selected_assignment.class_name,
            stream=selected_assignment.stream,
            school_section=selected_assignment.school_section,
            sub_section=selected_assignment.sub_section,
        ).first()

        if existing_mark_for_max:
            current_maximum_marks = existing_mark_for_max.maximum_marks or 100

        students = get_subject_students(
            selected_assignment.class_name,
            selected_assignment.stream,
            selected_assignment.subject,
        )

        # ── BULK READ: fetch all existing marks in ONE query (fixes N+1) ──
        existing_marks = Mark.all_objects.filter(
            school=school,
            student__in=students,
            subject=selected_assignment.subject,
            term=selected_exam.term,
            exam_type=selected_exam.name,
            year=selected_exam.year,
            school_section=selected_assignment.school_section,
            sub_section=selected_assignment.sub_section,
        )
        existing_map = {m.student_id: m for m in existing_marks}

        for student in students:
            existing = existing_map.get(student.id)

            if existing:
                if existing.is_absent:
                    student.current_score = "AB"
                    student.current_points = 0
                    student.current_percentage = "AB"
                elif existing.primary_raw_score:
                    student.current_score = existing.primary_raw_score
                    student.current_points = existing.primary_performance_point
                    student.current_percentage = existing.primary_descriptor
                elif existing.raw_score is not None:
                    student.current_score = existing.raw_score
                    student.current_points = existing.points
                    student.current_percentage = existing.score
                else:
                    student.current_score = existing.score
                    student.current_points = existing.points
                    student.current_percentage = existing.score
            else:
                student.current_score = ""
                student.current_points = ""
                student.current_percentage = ""

        if request.method == 'POST':
            if is_locked:
                messages.error(request, "This assessment sheet is locked by admin.")
                return _htmx_redirect(request,
                    f"{request.path}?assignment_id={selected_assignment.id}&exam_id={selected_exam.id}"
                )

            if is_submitted:
                messages.error(request, "This sheet has already been submitted and cannot be edited. Ask the admin to return it first.")
                return _htmx_redirect(request,
                    f"{request.path}?assignment_id={selected_assignment.id}&exam_id={selected_exam.id}"
                )

            try:
                maximum_marks = int(request.POST.get('maximum_marks', current_maximum_marks))
            except (ValueError, TypeError):
                maximum_marks = current_maximum_marks

            if maximum_marks <= 0:
                maximum_marks = current_maximum_marks or 100

            missing_students = []
            saved_count = 0
            deleted_count = 0

            # ── PHASE 1: Validate all inputs + build operation lists ────────
            marks_to_create = []
            marks_to_update = []
            marks_to_delete_ids = []
            religion_student_updates = []
            religion_opposite_deletes = []

            for student in students:
                value = request.POST.get(f'score_{student.id}', '').strip()

                if not value:
                    missing_students.append(student.name)
                    continue

                _mark_lookup = dict(
                    school=school,
                    student=student,
                    subject=selected_assignment.subject,
                    term=selected_exam.term,
                    exam_type=selected_exam.name,
                    year=selected_exam.year,
                    school_section=selected_assignment.school_section,
                    sub_section=selected_assignment.sub_section,
                )

                existing = existing_map.get(student.id)

                if value.upper() == "AB":
                    if existing:
                        # Update existing mark in-place (no delete+create)
                        existing.raw_score = None
                        existing.maximum_marks = maximum_marks
                        existing.score = 0
                        existing.is_absent = True
                        existing.performance_level = 'AB'
                        existing.points = 0
                        existing.primary_raw_score = 'AB'
                        existing.primary_performance_point = 'AB'
                        existing.primary_descriptor = 'AB'
                        existing.integrity_checksum = compute_mark_checksum(existing)
                        marks_to_update.append(existing)
                    else:
                        _ab_mark = Mark(
                            **_mark_lookup,
                            raw_score=None,
                            maximum_marks=maximum_marks,
                            score=0,
                            is_absent=True,
                            performance_level='AB',
                            points=0,
                            primary_raw_score='AB',
                            primary_performance_point='AB',
                            primary_descriptor='AB',
                        )
                        _ab_mark.integrity_checksum = compute_mark_checksum(_ab_mark)
                        marks_to_create.append(_ab_mark)
                    saved_count += 1

                    # Collect religion auto-tag work for batch execution
                    if selected_assignment.subject.code in RELIGION_SUBJECTS:
                        religion_tag = RELIGION_TAG.get(selected_assignment.subject.code, '')
                        religion_student_updates.append((student.id, religion_tag))
                        opposite = _resolve_opposite_religion_subject(school, selected_assignment)
                        if opposite:
                            religion_opposite_deletes.append((student.id, opposite))
                    continue

                # ── Numeric score path ──
                parse_status, raw_score, parse_error = _parse_mark_score(value, maximum_marks)
                if parse_status != 'score':
                    messages.error(request, f"{student.name}: {parse_error or 'Use a whole number or AB.'}")
                    return _htmx_redirect(request,
                        f"{request.path}?assignment_id={selected_assignment.id}&exam_id={selected_exam.id}"
                    )

                percentage = round((raw_score / maximum_marks) * 100)
                descriptor, points = _get_primary_performance(
                    percentage, school=school, section=exam_section,
                    sub_section=exam_sub_section or selected_assignment.sub_section or selected_exam.sub_section,
                )

                if existing:
                    # Update existing mark in-place (no delete+create)
                    existing.raw_score = raw_score
                    existing.maximum_marks = maximum_marks
                    existing.score = percentage
                    existing.is_absent = False
                    existing.performance_level = descriptor
                    existing.points = points
                    existing.primary_raw_score = str(raw_score)
                    existing.primary_performance_point = str(points)
                    existing.primary_descriptor = to_primary_descriptor(descriptor, selected_assignment.school_section)
                    existing.integrity_checksum = compute_mark_checksum(existing)
                    marks_to_update.append(existing)
                else:
                    _num_mark = Mark(
                        **_mark_lookup,
                        raw_score=raw_score,
                        maximum_marks=maximum_marks,
                        score=percentage,
                        is_absent=False,
                        performance_level=descriptor,
                        points=points,
                        primary_raw_score=str(raw_score),
                        primary_performance_point=str(points),
                        primary_descriptor=to_primary_descriptor(descriptor, selected_assignment.school_section),
                    )
                    _num_mark.integrity_checksum = compute_mark_checksum(_num_mark)
                    marks_to_create.append(_num_mark)
                saved_count += 1

                # Collect religion auto-tag work for batch execution
                if selected_assignment.subject.code in RELIGION_SUBJECTS:
                    religion_tag = RELIGION_TAG.get(selected_assignment.subject.code, '')
                    religion_student_updates.append((student.id, religion_tag))
                    opposite = _resolve_opposite_religion_subject(school, selected_assignment)
                    if opposite:
                        religion_opposite_deletes.append((student.id, opposite))

            # ── PHASE 2: Check validation errors before any writes ──────────
            if missing_students and selected_assignment.subject.code not in RELIGION_SUBJECTS:
                messages.error(request, "Please enter a score or AB for every learner before submitting.")
                return _htmx_redirect(request,
                    f"{request.path}?assignment_id={selected_assignment.id}&exam_id={selected_exam.id}"
                )

            # ── PHASE 3: Atomic bulk write — update existing + create new in one transaction ──
            _all_audit = []
            from django.db import DatabaseError as _DBConcurrencyError
            try:
              with transaction.atomic():
                # Re-lock existing marks to prevent concurrent saves from racing
                _locked_marks = {
                    m.student_id: m for m in Mark.all_objects.select_for_update(
                        nowait=True,
                    ).filter(
                        school=school,
                        subject=selected_assignment.subject,
                        term=selected_exam.term,
                        exam_type=selected_exam.name,
                        year=selected_exam.year,
                        school_section=selected_assignment.school_section,
                        sub_section=selected_assignment.sub_section,
                    )
                }
                # Bulk update existing marks (no delete+create — much faster)
                if marks_to_update:
                    Mark.all_objects.bulk_update(
                        marks_to_update,
                        ['raw_score', 'maximum_marks', 'score', 'is_absent',
                         'performance_level', 'points',
                         'primary_raw_score', 'primary_performance_point',
                         'primary_descriptor', 'integrity_checksum'],
                        batch_size=250,
                    )
                    # Audit: log updates
                    try:
                        from students.models import MarkAuditLog
                        _all_audit = [
                            MarkAuditLog(
                                actor=request.user if request.user.is_authenticated else None,
                                school=school, action='update',
                                student_id=m.student_id, subject_id=m.subject_id,
                                term=m.term, year=m.year, exam_type=m.exam_type or '',
                                new_raw_score=m.raw_score, new_score=m.score,
                                new_is_absent=m.is_absent, new_performance_level=m.performance_level,
                            ) for m in marks_to_update
                        ]
                    except ImportError:
                        pass

                # Bulk create new marks
                if marks_to_create:
                    Mark.all_objects.bulk_create(marks_to_create, batch_size=250)
                    # Audit: log creates
                    try:
                        from students.models import MarkAuditLog
                        _all_audit += [
                            MarkAuditLog(
                                actor=request.user if request.user.is_authenticated else None,
                                school=school, action='create',
                                student_id=m.student_id, subject_id=m.subject_id,
                                term=m.term, year=m.year, exam_type=m.exam_type or '',
                                new_raw_score=m.raw_score, new_score=m.score, new_is_absent=m.is_absent,
                                new_performance_level=m.performance_level,
                            ) for m in marks_to_create
                        ]
                    except ImportError:
                        pass

                if _all_audit:
                    try:
                        from students.models import MarkAuditLog
                        MarkAuditLog.objects.bulk_create(_all_audit, batch_size=250)
                    except ImportError:
                        pass

                # Batch religion student updates
                if religion_student_updates:
                    student_ids = [sid for sid, _ in religion_student_updates]
                    # Use the tag from the last update (all should be the same for one subject)
                    _, religion_tag = religion_student_updates[0]
                    Student.all_objects.filter(id__in=student_ids).update(religion=religion_tag)

                # Batch delete opposite religion marks
                if religion_opposite_deletes:
                    from django.db.models import Q
                    q_objects = Q()
                    for student_id, opposite_subject in religion_opposite_deletes:
                        q_objects |= Q(student_id=student_id, subject=opposite_subject)
                    Mark.all_objects.filter(
                        q_objects,
                        school=school,
                        term=selected_exam.term,
                        exam_type=selected_exam.name,
                        year=selected_exam.year,
                        school_section=exam_section,
                        sub_section=exam_sub_section,
                    ).delete()

                # Only create MarkSubmission when marks were actually saved
                if marks_to_create or marks_to_update or marks_to_delete_ids:
                    MarkSubmission.objects.update_or_create(
                        school=school,
                        teacher=teacher,
                        subject=selected_assignment.subject,
                        class_name=selected_assignment.class_name,
                        stream=selected_assignment.stream,
                        exam_name=selected_exam.name,
                        term=selected_exam.term,
                        year=selected_exam.year,
                        school_section=selected_assignment.school_section,
                        sub_section=selected_assignment.sub_section,
                        defaults={
                            "status": "submitted",
                            "admin_note": "",
                            "reviewed_at": None,
                            "published_at": None,
                            "published_by": None,
                        }
                    )

            except _DBConcurrencyError:
                messages.warning(request, "This subject is being edited by another user. Please wait a moment and try again.")
                return _htmx_redirect(request,
                    f"{request.path}?assignment_id={selected_assignment.id}&exam_id={selected_exam.id}"
                )

            messages.success(request, f"{saved_count} learner records submitted successfully." + (f" {deleted_count} mark(s) cleared." if deleted_count else ""))
            invalidate_report_caches(
                school.pk, selected_assignment.class_name, selected_assignment.stream,
                selected_exam.year, selected_exam.term, selected_exam.name,
            )
            return _htmx_redirect(request,
                f"{request.path}?assignment_id={selected_assignment.id}&exam_id={selected_exam.id}"
            )

    exam_rows = []

    for exam in active_exams:
        for assignment in assignments:
            # active_exams keeps exams covering ANY teacher class; skip the
            # pairs where this exam was never assigned to this grade.
            if not exam_covers_class(exam, assignment.class_name):
                continue
            total_students = get_religion_aware_student_count(
                assignment.class_name,
                assignment.stream,
                assignment.subject,
            )

            uploaded_marks = get_subject_marks(
                assignment.class_name,
                assignment.stream,
                assignment.subject,
                exam.term,
                exam.name,
                exam.year,
            ).count()

            missing_count = max(total_students - uploaded_marks, 0)

            row_submission = MarkSubmission.objects.filter(
                teacher=teacher,
                subject=assignment.subject,
                class_name=assignment.class_name,
                stream=assignment.stream,
                exam_name=exam.name,
                term=exam.term,
                year=exam.year,
                school_section=assignment.school_section,
            ).first()

            status_label = "Not Started"
            status_key = "not_started"

            if row_submission and row_submission.status == "returned":
                status_label = "Returned"
                status_key = "returned"
            elif row_submission and row_submission.status == "approved":
                status_label = "Approved"
                status_key = "approved"
            elif row_submission and row_submission.status == "published":
                status_label = "Published"
                status_key = "published"
            elif row_submission and row_submission.status == "submitted":
                status_label = "Submitted"
                status_key = "submitted"
            elif uploaded_marks == 0:
                status_label = "Not Started"
                status_key = "not_started"
            elif missing_count == 0:
                status_label = "Ready"
                status_key = "ready"
            else:
                status_label = "In Progress"
                status_key = "in_progress"

            exam_rows.append({
                "exam": exam,
                "assignment": assignment,
                "status": status_label,
                "status_label": status_label,
                "status_key": status_key,
                "submission": row_submission,
            })

    exam_rows.sort(key=lambda r: (r['assignment'].class_name, r['assignment'].stream, r['exam'].name))

    is_htmx = request.headers.get('HX-Request') == 'true'
    template_name = 'students/select_exam_details_partial.html' if is_htmx else 'students/select_exam_details.html'
    
    return render(request, template_name, {
        'teacher': teacher,
        'exam_rows': exam_rows,
        'selected_assignment': selected_assignment,
        'selected_exam': selected_exam,
        'students': students,
        'is_locked': is_locked,
        'is_submitted': is_submitted,
        'submission': submission,
        'current_maximum_marks': current_maximum_marks,
        'grading_mode': 'primary',
        'grading_scale_json': _get_grading_scale_json(),
        'back_url': 'select_exam_primary',
        'back_label': 'Back to assessments',
        'section': section,
        'is_admin_view': user_has_main_school_admin_override(request.user),
    })


@login_required(login_url='login')
@tenant_read_only_required
def clear_mark(request):
    """
    AJAX endpoint to delete a single student's mark before final submission.
    POST: student_id, assignment_id, exam_id
    """
    if request.method != 'POST':
        return JsonResponse({'error': 'POST required'}, status=405)

    if not user_can_mutate_marks(request.user):
        return JsonResponse({'error': 'Permission denied'}, status=403)

    try:
        teacher, is_admin = _resolve_teacher_or_admin(request, get_request_school(request))
    except PermissionDenied:
        return JsonResponse({'error': 'No teacher profile'}, status=403)

    student_id = request.POST.get('student_id')
    assignment_id = request.POST.get('assignment_id')
    exam_id = request.POST.get('exam_id')

    if not all([student_id, assignment_id, exam_id]):
        return JsonResponse({'error': 'Missing parameters'}, status=400)

    school = get_request_school(request)

    try:
        if is_admin:
            assignment = SubjectAssignment.all_objects.get(id=assignment_id, school=school)
        else:
            assignment = SubjectAssignment.all_objects.get(id=assignment_id, school=school, teacher_profile=teacher)
    except SubjectAssignment.DoesNotExist:
        return JsonResponse({'error': 'Assignment not found'}, status=404)

    try:
        exam = Exam.all_objects.get(id=exam_id, school=school, status='active', is_deleted=False)
    except Exam.DoesNotExist:
        return JsonResponse({'error': 'Exam not found'}, status=404)

    # Exam.classes scoping on every WRITE path: a forged POST must never
    # touch marks for a class the admin never assigned to this exam.
    if not exam_covers_class(exam, assignment.class_name):
        return JsonResponse(
            {'error': f'{exam.name} was not created for {assignment.class_name}.'},
            status=400,
        )

    try:
        student = Student.all_objects.get(id=student_id, school=school)
    except Student.DoesNotExist:
        return JsonResponse({'error': 'Student not found'}, status=404)

    # The mark's natural key has no class/stream, so a forged student_id
    # from another class used to attach this subject's mark to the wrong
    # learner and surface on THEIR report card. The entry grid only ever
    # posts students from the assignment's own class list.
    if student.class_name != assignment.class_name or student.stream != assignment.stream:
        return JsonResponse({'error': 'Student is not on this class list.'}, status=400)

    submission_teacher = teacher or assignment.teacher_profile
    submission = MarkSubmission.all_objects.filter(
        school=school,
        teacher=submission_teacher,
        subject=assignment.subject,
        class_name=assignment.class_name,
        stream=assignment.stream,
        exam_name=exam.name,
        term=exam.term,
        year=exam.year,
        school_section=assignment.school_section,
        sub_section=assignment.sub_section,
    ).first()

    # Submitted sheets are frozen — same gate as save_mark/batch_save.
    # Only 'returned' (admin sent it back) may be edited.
    if submission and submission.status in ('submitted', 'approved', 'published'):
        return JsonResponse({'error': 'This sheet has been submitted and cannot be modified. Ask the admin to return it first.'}, status=403)

    if AssessmentLock.all_objects.filter(
        school=school,
        year=exam.year,
        term=exam.term,
        grade=assignment.class_name,
        exam_type=exam.name,
        is_locked=True,
    ).exists():
        return JsonResponse({'error': 'Assessment is locked by admin'}, status=403)

    deleted_count = 0
    with transaction.atomic():
        marks_to_delete = Mark.all_objects.filter(
            school=school,
            student=student,
            subject=assignment.subject,
            term=exam.term,
            exam_type=exam.name,
            year=exam.year,
            school_section=assignment.school_section,
            sub_section=assignment.sub_section,
        )

        deleted_count = marks_to_delete.count()
        if deleted_count > 0:
            from ..security.protection import backup_marks_before_delete
            backup_marks_before_delete(
                marks_to_delete,
                reason="clear_mark: individual mark deletion",
                request=request,
            )
            marks_to_delete.delete()

    if deleted_count:
        invalidate_report_caches(
            school.pk, assignment.class_name, assignment.stream,
            exam.year, exam.term, exam.name,
        )
        drop_stale_exam_summaries(school, [student.pk], exam.year, exam.term, exam.name)

    return JsonResponse({'ok': True, 'deleted': deleted_count})


# Strict mark-capture grammar: whole digits only (1-4 digits) or AB.
# int() alone was too permissive (accepts "+12", "1_0", "007", whitespace)
# and too opaque on failure ("Invalid score"). Decimals, letters, exponents
# and symbols must be rejected with a message a teacher can act on.
_MARK_SCORE_RE = re.compile(r'^\d{1,4}$')


def _parse_mark_score(score_value, maximum_marks):
    """Validate a mark-capture entry.

    Returns (status, value, error):
      'empty'  -> cleared cell
      'absent' -> the AB (absent) marker
      'score'  -> whole integer 0..maximum_marks
      'error'  -> rejected input; error is a teacher-facing message
    """
    raw = str(score_value).strip()
    if not raw:
        return 'empty', None, None
    if raw.upper() == 'AB':
        return 'absent', None, None
    if not _MARK_SCORE_RE.match(raw):
        return 'error', None, (
            f'Enter a whole number (0-{maximum_marks}) or AB for absent. '
            'Decimals, letters and symbols are not allowed.'
        )
    n = int(raw)
    if n > maximum_marks:
        return 'error', None, (
            f'Score {n} exceeds the assessment total of {maximum_marks}.'
        )
    return 'score', n, None


@login_required(login_url='login')
@tenant_read_only_required
def save_mark(request):
    """
    AJAX endpoint to auto-save a single mark without submitting.
    POST: student_id, assignment_id, exam_id, score (number, 'AB', or empty)

    Uses PostgreSQL INSERT ... ON CONFLICT DO UPDATE for atomic upsert.
    Single query, zero dead tuples, zero index bloat, zero race conditions.
    """
    if request.method != 'POST':
        return JsonResponse({'error': 'POST required'}, status=405)

    if not user_can_mutate_marks(request.user):
        return JsonResponse({'error': 'Permission denied'}, status=403)

    # ── RATE LIMIT: 5 saves per second sliding window ──────────────────────
    user_id = request.user.id
    cache_key = f"rate_limit_save_mark_{user_id}"
    request_history = cache.get(cache_key, [])
    now = time.time()
    # Filter out requests older than 1 second
    request_history = [t for t in request_history if now - t < 1.0]
    if len(request_history) >= 5:
        return JsonResponse({'error': 'Too many requests. Slow down.'}, status=429)
    request_history.append(now)
    cache.set(cache_key, request_history, timeout=2)

    try:
        teacher, is_admin = _resolve_teacher_or_admin(request, get_request_school(request))
    except PermissionDenied:
        return JsonResponse({'error': 'No teacher profile'}, status=403)

    student_id = request.POST.get('student_id')
    assignment_id = request.POST.get('assignment_id')
    exam_id = request.POST.get('exam_id')
    score_value = request.POST.get('score', '').strip()

    if not all([student_id, assignment_id, exam_id]):
        return JsonResponse({'error': 'Missing parameters'}, status=400)

    try:
        school = get_request_school(request)
    except Exception:
        return JsonResponse({'error': 'School context required'}, status=400)

    try:
        if is_admin:
            assignment = SubjectAssignment.all_objects.get(id=assignment_id, school=school)
        else:
            assignment = SubjectAssignment.all_objects.get(id=assignment_id, school=school, teacher_profile=teacher)
    except SubjectAssignment.DoesNotExist:
        return JsonResponse({'error': 'Assignment not found'}, status=404)

    try:
        exam = Exam.all_objects.get(id=exam_id, school=school, status='active', is_deleted=False)
    except Exam.DoesNotExist:
        return JsonResponse({'error': 'Exam not found'}, status=404)

    # Exam.classes scoping on every WRITE path: a forged POST must never
    # touch marks for a class the admin never assigned to this exam.
    if not exam_covers_class(exam, assignment.class_name):
        return JsonResponse(
            {'error': f'{exam.name} was not created for {assignment.class_name}.'},
            status=400,
        )

    try:
        student = Student.all_objects.get(id=student_id, school=school)
    except Student.DoesNotExist:
        return JsonResponse({'error': 'Student not found'}, status=404)

    # The mark's natural key has no class/stream, so a forged student_id
    # from another class used to attach this subject's mark to the wrong
    # learner and surface on THEIR report card. The entry grid only ever
    # posts students from the assignment's own class list.
    if student.class_name != assignment.class_name or student.stream != assignment.stream:
        return JsonResponse({'error': 'Student is not on this class list.'}, status=400)

    submission_teacher = teacher or assignment.teacher_profile
    submission = MarkSubmission.all_objects.filter(
        school=school, teacher=submission_teacher, subject=assignment.subject,
        class_name=assignment.class_name, stream=assignment.stream,
        exam_name=exam.name, term=exam.term, year=exam.year,
        school_section=assignment.school_section,
        sub_section=assignment.sub_section,
    ).first()

    if submission and submission.status in ('submitted', 'approved', 'published'):
        return JsonResponse({'error': 'This sheet has been submitted and cannot be modified. Ask the admin to return it first.'}, status=403)

    # Check assessment lock
    if AssessmentLock.all_objects.filter(
        school=school,
        year=exam.year,
        term=exam.term,
        grade=assignment.class_name,
        exam_type=exam.name,
        is_locked=True,
    ).exists():
        return JsonResponse({'error': 'Assessment is locked by admin'}, status=403)

    # The client always posts maximum_marks; the stored value is only a
    # fallback if the payload is unparsable. Cap to 1..500 like
    # update_maximum_marks does.
    try:
        maximum_marks = int(request.POST.get('maximum_marks', '100'))
    except (ValueError, TypeError):
        maximum_marks = 100
    if maximum_marks < 1 or maximum_marks > 500:
        maximum_marks = 100

    # ── CLEAR: empty score → delete mark (atomic with lock) ────────────
    if not score_value:
        from django.db import transaction
        with transaction.atomic():
            mark_qs = Mark.all_objects.select_for_update(nowait=False).filter(
                school=school, student=student, subject=assignment.subject,
                term=exam.term, exam_type=exam.name, year=exam.year,
                school_section=assignment.school_section,
                sub_section=assignment.sub_section,
            )
            deleted = mark_qs.delete()
        if deleted and deleted[0]:
            invalidate_report_caches(
                school.pk, assignment.class_name, assignment.stream,
                exam.year, exam.term, exam.name,
            )
            drop_stale_exam_summaries(school, [student.pk], exam.year, exam.term, exam.name)
        return JsonResponse({'ok': True, 'cleared': True, 'deleted': deleted[0] if deleted else 0})

    try:
        return _save_mark_score(request, school, teacher, assignment, exam, student, score_value, maximum_marks, submission)
    except Exception as exc:
        import logging
        logging.getLogger("students.exams").exception("save_mark failed for student_id=%s assignment_id=%s", student_id, assignment_id)
        return JsonResponse({'error': f'Save failed: {str(exc)}'}, status=500)


def _save_mark_score(request, school, teacher, assignment, exam, student, score_value, maximum_marks, submission):
    """Inner helper for save_mark — separated so the outer function can catch all exceptions."""

    # ── Shared lookup for religion handling ────────────────────────────────
    _mark_filter = dict(
        school_id=school.pk, student_id=student.pk,
        subject_id=assignment.subject.pk if assignment.subject else None,
        term=exam.term, exam_type=exam.name, year=exam.year,
        school_section=assignment.school_section,
        sub_section=assignment.sub_section,
    )

    def _handle_religion():
        """Update student religion tag and delete opposite-religion mark if applicable."""
        if assignment.subject.code in RELIGION_SUBJECTS:
            religion_tag = RELIGION_TAG.get(assignment.subject.code, '')
            Student.all_objects.filter(id=student.id).update(religion=religion_tag)
            opposite = _resolve_opposite_religion_subject(school, assignment)
            if opposite:
                Mark.all_objects.filter(
                    school=school, student=student, subject=opposite,
                    term=exam.term, exam_type=exam.name, year=exam.year,
                    school_section=assignment.school_section,
                    sub_section=assignment.sub_section,
                ).delete()

    # ── ABSENT: score = 'AB' → upsert absent mark ────────────────────────
    if score_value.upper() == 'AB':
        _handle_religion()

        mark_id = upsert_mark(
            school_id=school.pk,
            student_id=student.pk,
            subject_id=assignment.subject.pk if assignment.subject else None,
            school_section=assignment.school_section,
            sub_section=assignment.sub_section,
            score=0,
            raw_score=None,
            maximum_marks=maximum_marks,
            is_absent=True,
            primary_raw_score='AB',
            primary_performance_point='AB',
            primary_descriptor='AB',
            performance_level='AB',
            points=0,
            term=exam.term,
            year=exam.year,
            exam_type=exam.name,
        )
        invalidate_report_caches(
            school.pk, assignment.class_name, assignment.stream,
            exam.year, exam.term, exam.name,
        )
        drop_stale_exam_summaries(school, [student.pk], exam.year, exam.term, exam.name)
        return JsonResponse({'ok': True, 'absent': True, 'mark_id': mark_id})

    # ── NUMERIC SCORE → upsert with computed grading ──────────────────────
    parse_status, raw_score, parse_error = _parse_mark_score(score_value, maximum_marks)
    if parse_status == 'error':
        return JsonResponse({'error': parse_error}, status=400)
    if parse_status != 'score':
        return JsonResponse({'error': 'Invalid score'}, status=400)

    if maximum_marks <= 0:
        return JsonResponse({'error': 'Maximum marks must be greater than zero'}, status=400)

    percentage = round((raw_score / maximum_marks) * 100)

    if assignment.school_section == 'PRIMARY':
        pp_level, pp_points = _get_primary_performance(
            percentage, school=school,
            section=assignment.school_section,
            sub_section=assignment.sub_section,
        )
        perf_level = pp_level
        perf_points = pp_points if pp_points is not None else 0
    else:
        from .helpers import get_performance_level
        perf_level, perf_points = get_performance_level(
            percentage, sub_section=assignment.sub_section,
            subject_id=assignment.subject.pk if assignment.subject else None,
            section=assignment.school_section,
            school=school,
        )
        pp_level = ''
        pp_points = ''

    mark_id = upsert_mark(
        school_id=school.pk,
        student_id=student.pk,
        subject_id=assignment.subject.pk if assignment.subject else None,
        school_section=assignment.school_section,
        sub_section=assignment.sub_section,
        score=percentage,
        raw_score=raw_score,
        maximum_marks=maximum_marks,
        is_absent=False,
        primary_raw_score=str(raw_score) if assignment.school_section == 'PRIMARY' else '',
        primary_performance_point=str(pp_points) if pp_points is not None and assignment.school_section == 'PRIMARY' else '',
        primary_descriptor=to_primary_descriptor(pp_level, assignment.school_section),
        performance_level=perf_level,
        points=perf_points,
        term=exam.term,
        year=exam.year,
        exam_type=exam.name,
    )

    _handle_religion()

    invalidate_report_caches(
        school.pk, assignment.class_name, assignment.stream,
        exam.year, exam.term, exam.name,
    )
    drop_stale_exam_summaries(school, [student.pk], exam.year, exam.term, exam.name)

    return JsonResponse({'ok': True, 'saved': True, 'mark_id': mark_id})


@login_required(login_url='login')
@tenant_read_only_required
@rate_limit("batch_save", max_requests=20, window_seconds=60, methods=["POST"])
def batch_save_marks(request):
    """
    AJAX endpoint to batch-save multiple marks in a single DB transaction.
    POST JSON: {marks: [{student_id, score, maximum_marks}, ...], assignment_id, exam_id}

    This replaces per-student individual saves with a single atomic bulk operation,
    reducing DB round-trips from N to ~3 and eliminating SELECT FOR UPDATE contention.
    """
    if request.method != 'POST':
        return JsonResponse({'error': 'POST required'}, status=405)

    if not user_can_mutate_marks(request.user):
        return JsonResponse({'error': 'Permission denied'}, status=403)

    try:
        data = json.loads(request.body)
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({'error': 'Invalid JSON'}, status=400)

    marks_data = data.get('marks', [])
    assignment_id = data.get('assignment_id')
    exam_id = data.get('exam_id')
    maximum_marks_default = data.get('maximum_marks', 100)
    try:
        maximum_marks_default = int(maximum_marks_default)
    except (ValueError, TypeError):
        maximum_marks_default = 100
    if maximum_marks_default < 1 or maximum_marks_default > 500:
        maximum_marks_default = 100

    if not marks_data or not assignment_id or not exam_id:
        return JsonResponse({'error': 'Missing parameters'}, status=400)

    try:
        teacher, is_admin = _resolve_teacher_or_admin(request, get_request_school(request))
    except PermissionDenied:
        return JsonResponse({'error': 'No teacher profile'}, status=403)

    school = get_request_school(request)

    try:
        if is_admin:
            assignment = SubjectAssignment.all_objects.get(id=assignment_id, school=school)
        else:
            assignment = SubjectAssignment.all_objects.get(id=assignment_id, school=school, teacher_profile=teacher)
    except SubjectAssignment.DoesNotExist:
        return JsonResponse({'error': 'Assignment not found'}, status=404)
    try:
        exam = Exam.all_objects.get(id=exam_id, school=school, status='active', is_deleted=False)
    except Exam.DoesNotExist:
        return JsonResponse({'error': 'Exam not found'}, status=404)

    # Exam.classes scoping on every WRITE path: a forged POST must never
    # touch marks for a class the admin never assigned to this exam.
    if not exam_covers_class(exam, assignment.class_name):
        return JsonResponse(
            {'error': f'{exam.name} was not created for {assignment.class_name}.'},
            status=400,
        )

    submission_teacher = teacher or assignment.teacher_profile
    submission = MarkSubmission.all_objects.filter(
        school=school, teacher=submission_teacher, subject=assignment.subject,
        class_name=assignment.class_name, stream=assignment.stream,
        exam_name=exam.name, term=exam.term, year=exam.year,
        school_section=assignment.school_section,
        sub_section=assignment.sub_section,
    ).first()

    if submission and submission.status in ('submitted', 'approved', 'published'):
        return JsonResponse({'error': 'Sheet is locked'}, status=403)

    # Check assessment lock
    if AssessmentLock.all_objects.filter(
        school=school,
        year=exam.year,
        term=exam.term,
        grade=assignment.class_name,
        exam_type=exam.name,
        is_locked=True,
    ).exists():
        return JsonResponse({'error': 'Assessment is locked by admin'}, status=403)

    # Pre-fetch grading scale once
    from .grading_engine import prefetch_school_grading, resolve_scale_fast
    prefetch_school_grading(school)
    subject_id = assignment.subject.id if assignment.subject else None
    grading_scale = resolve_scale_fast(
        school.pk, assignment.school_section, assignment.sub_section,
        subject_id=subject_id,
    )
    from ..security.integrity import compute_mark_checksum

    saved_count = 0
    with transaction.atomic():
        # Fetch all existing marks for this subject/exam in ONE query
        # SELECT FOR UPDATE prevents concurrent batch saves from racing
        existing_marks = {
            m.student_id: m for m in Mark.all_objects.select_for_update(nowait=False).select_related('student', 'subject').filter(
                subject=assignment.subject,
                term=exam.term,
                exam_type=exam.name,
                year=exam.year,
                school=school,
                school_section=assignment.school_section,
                sub_section=assignment.sub_section,
            )
        }

        # Prefetch student objects for new marks (avoids N+1 in the loop).
        # Restrict to the assignment's own class/stream — a forged id from
        # another class must not receive this subject's mark.
        student_ids = [item.get('student_id') for item in marks_data if item.get('student_id')]
        students_map = {
            s.id: s for s in Student.all_objects.filter(
                id__in=student_ids, school=school,
                class_name=assignment.class_name,
                stream=assignment.stream,
            )
        }

        marks_to_create = []
        marks_to_update = []
        marks_to_delete = []
        skipped_unchanged = 0
        skipped_invalid = []
        rejected = []

        for item in marks_data:
            student_id = item.get('student_id')
            score_value = str(item.get('score', '')).strip()
            maximum_marks = item.get('maximum_marks', maximum_marks_default)

            if not student_id:
                continue

            try:
                maximum_marks = int(maximum_marks)
            except (ValueError, TypeError):
                maximum_marks = 100
            if maximum_marks < 1 or maximum_marks > 500:
                maximum_marks = 100

            # Class/stream gate for BOTH create and update paths. A legacy
            # cross-grade mark row must not make this student updatable from
            # another class's grid.
            student = students_map.get(int(student_id) if str(student_id).isdigit() else student_id)
            if student is None:
                skipped_invalid.append(str(student_id))
                rejected.append({
                    'student_id': str(student_id),
                    'error': 'Student is not on this class list.',
                })
                continue

            existing = existing_marks.get(int(student_id) if str(student_id).isdigit() else student_id)

            # Store version for optimistic locking check during update
            if existing:
                existing._read_version = existing.version

            # Clear mark
            if existing and score_value == '':
                marks_to_delete.append(existing.pk)
                continue

            if score_value.upper() == 'AB':
                if existing:
                    # Skip if nothing changed
                    if (existing.is_absent and existing.raw_score is None
                            and existing.maximum_marks == maximum_marks):
                        skipped_unchanged += 1
                        continue
                    existing._old_raw_score = existing.raw_score
                    existing._old_score = existing.score
                    existing.raw_score = None
                    existing.maximum_marks = maximum_marks
                    existing.score = 0
                    existing.is_absent = True
                    existing.performance_level = 'AB'
                    existing.points = 0
                    existing.primary_raw_score = 'AB'
                    existing.primary_performance_point = 'AB'
                    existing.primary_descriptor = 'AB'
                    existing.version = F('version') + 1
                    existing.integrity_checksum = compute_mark_checksum(existing)
                    marks_to_update.append(existing)
                else:
                    new_mark = Mark(
                        school=school, student=student,
                        subject=assignment.subject,
                        term=exam.term, exam_type=exam.name, year=exam.year,
                        school_section=assignment.school_section,
                        sub_section=assignment.sub_section,
                        raw_score=None, maximum_marks=maximum_marks,
                        score=0, is_absent=True,
                        performance_level='AB', points=0,
                        primary_raw_score='AB',
                        primary_performance_point='AB',
                        primary_descriptor='AB',
                    )
                    new_mark.integrity_checksum = compute_mark_checksum(new_mark)
                    marks_to_create.append(new_mark)
                saved_count += 1
                continue

            # Numeric score — strict whole-number grammar (no decimals,
            # letters, signs or exponents; AB already handled above).
            parse_status, raw_score, parse_error = _parse_mark_score(score_value, maximum_marks)
            if parse_status != 'score':
                skipped_invalid.append(str(student_id))
                rejected.append({
                    'student_id': str(student_id),
                    'error': parse_error or 'Enter a whole number or AB for absent.',
                })
                continue

            score = round((raw_score / maximum_marks) * 100)

            if assignment.school_section == 'PRIMARY':
                pp_level, pp_points = _get_primary_performance(
                    score, school=school,
                    section=assignment.school_section,
                    sub_section=assignment.sub_section,
                    subject_id=subject_id,
                )
                perf_level = pp_level
                perf_points = pp_points if pp_points is not None else 0
                p_raw = str(raw_score)
                p_pt = str(pp_points) if pp_points is not None else ''
                p_desc = to_primary_descriptor(pp_level, assignment.school_section)
            else:
                if grading_scale:
                    perf_level, perf_points = get_subject_level_fast(score, grading_scale)
                else:
                    perf_level, perf_points = '-', 0
                p_raw = p_pt = p_desc = ''

            if existing:
                # Skip if nothing changed (optimistic locking: no DB write needed)
                if (existing.raw_score == raw_score
                        and existing.maximum_marks == maximum_marks
                        and existing.score == score
                        and not existing.is_absent
                        and existing.performance_level == perf_level
                        and existing.points == perf_points):
                    skipped_unchanged += 1
                    continue
                existing._old_raw_score = existing.raw_score
                existing._old_score = existing.score
                existing.raw_score = raw_score
                existing.maximum_marks = maximum_marks
                existing.score = score
                existing.is_absent = False
                existing.performance_level = perf_level
                existing.points = perf_points
                existing.primary_raw_score = p_raw
                existing.primary_performance_point = p_pt
                existing.primary_descriptor = p_desc
                existing.version = F('version') + 1
                existing.integrity_checksum = compute_mark_checksum(existing)
                marks_to_update.append(existing)
            else:
                new_mark = Mark(
                    school=school, student=student,
                    subject=assignment.subject,
                    term=exam.term, exam_type=exam.name, year=exam.year,
                    school_section=assignment.school_section,
                    sub_section=assignment.sub_section,
                    raw_score=raw_score, maximum_marks=maximum_marks,
                    score=score, is_absent=False,
                    performance_level=perf_level, points=perf_points,
                    primary_raw_score=p_raw,
                    primary_performance_point=p_pt,
                    primary_descriptor=p_desc,
                )
                new_mark.integrity_checksum = compute_mark_checksum(new_mark)
                marks_to_create.append(new_mark)
            saved_count += 1

        # Bulk operations with optimistic locking check
        # Version is bumped via F('version') + 1 above, and we verify the
        # version hasn't changed since we read it (prevents silent overwrites)
        if marks_to_delete:
            Mark.all_objects.filter(pk__in=marks_to_delete).delete()
        if marks_to_create:
            Mark.all_objects.bulk_create(marks_to_create, batch_size=250)
        if marks_to_update:
            # Bulk update all marks in one query — version check is redundant
            # because SELECT FOR UPDATE already prevents concurrent overwrites.
            for m in marks_to_update:
                m.version = F('version') + 1
            Mark.all_objects.bulk_update(
                marks_to_update,
                ['raw_score', 'maximum_marks', 'score', 'is_absent',
                 'performance_level', 'points',
                 'primary_raw_score', 'primary_performance_point',
                 'primary_descriptor', 'integrity_checksum', 'version'],
                batch_size=250,
            )

        # Audit trail: log all mark changes
        _client_ip = request.META.get('HTTP_X_FORWARDED_FOR', '').split(',')[0].strip() or request.META.get('REMOTE_ADDR', '')
        MarkAuditLog = None
        try:
            from students.models import MarkAuditLog as _MarkAuditLog
            MarkAuditLog = _MarkAuditLog
        except ImportError:
            pass

        if MarkAuditLog:
            audit_entries = []
            for m in marks_to_create:
                audit_entries.append(MarkAuditLog(
                    actor=request.user, school=school, action='create',
                    student=m.student, subject=m.subject,
                    term=exam.term, year=exam.year, exam_type=exam.name,
                    new_raw_score=m.raw_score, new_score=m.score,
                    new_is_absent=m.is_absent, new_performance_level=m.performance_level,
                    client_ip=_client_ip,
                ))
            for m in marks_to_update:
                old_raw = m._old_raw_score if hasattr(m, '_old_raw_score') else None
                old_score = m._old_score if hasattr(m, '_old_score') else None
                audit_entries.append(MarkAuditLog(
                    actor=request.user, school=school, action='update',
                    student=m.student, subject=m.subject,
                    term=exam.term, year=exam.year, exam_type=exam.name,
                    old_raw_score=old_raw, old_score=old_score,
                    new_raw_score=m.raw_score, new_score=m.score,
                    new_is_absent=m.is_absent, new_performance_level=m.performance_level,
                    client_ip=_client_ip,
                ))
            if audit_entries:
                MarkAuditLog.objects.bulk_create(audit_entries, batch_size=250)

        # Religion parity with the single-save path: tag the students whose
        # marks we just wrote and drop the opposite-religion subject's mark
        # so a student can never carry both CRE and IRE for the same exam.
        if assignment.subject and assignment.subject.code in RELIGION_SUBJECTS:
            _rel_sids = [m.student_id for m in marks_to_create]
            _rel_sids += [m.student_id for m in marks_to_update]
            if _rel_sids:
                religion_tag = RELIGION_TAG.get(assignment.subject.code, '')
                Student.all_objects.filter(id__in=_rel_sids).update(religion=religion_tag)
                opposite = _resolve_opposite_religion_subject(school, assignment)
                if opposite:
                    Mark.all_objects.filter(
                        school=school, student_id__in=_rel_sids, subject=opposite,
                        term=exam.term, exam_type=exam.name, year=exam.year,
                        school_section=assignment.school_section,
                        sub_section=assignment.sub_section,
                    ).delete()

        if saved_count > 0:
            invalidate_report_caches(
                school.pk, assignment.class_name, assignment.stream,
                exam.year, exam.term, exam.name,
            )
            _touched = {m.student_id for m in marks_to_create}
            _touched |= {m.student_id for m in marks_to_update}
            drop_stale_exam_summaries(
                school, list(_touched), exam.year, exam.term, exam.name,
            )

    return JsonResponse({
        'ok': True,
        'saved': saved_count,
        'skipped': skipped_unchanged,
        'skipped_invalid': skipped_invalid,
        'rejected': rejected,
    })


@login_required(login_url='login')
@tenant_read_only_required
def update_maximum_marks(request):
    """
    AJAX endpoint: recalculate ALL existing marks for a subject/exam when
    the teacher changes the maximum_marks field.
    POST: assignment_id, exam_id, new_maximum_marks
    """
    if request.method != 'POST':
        return JsonResponse({'error': 'POST required'}, status=405)

    if not user_can_mutate_marks(request.user):
        return JsonResponse({'error': 'Permission denied'}, status=403)

    try:
        teacher, is_admin = _resolve_teacher_or_admin(request, get_request_school(request))
    except PermissionDenied:
        return JsonResponse({'error': 'No teacher profile'}, status=403)

    assignment_id = request.POST.get('assignment_id')
    exam_id = request.POST.get('exam_id')
    new_maximum = request.POST.get('new_maximum_marks')

    if not all([assignment_id, exam_id, new_maximum]):
        return JsonResponse({'error': 'Missing parameters'}, status=400)

    try:
        new_maximum = int(new_maximum)
    except (ValueError, TypeError):
        return JsonResponse({'error': 'Invalid maximum marks'}, status=400)

    if new_maximum < 1 or new_maximum > 500:
        return JsonResponse({'error': 'Maximum marks must be between 1 and 500'}, status=400)

    school = get_request_school(request)

    try:
        if is_admin:
            assignment = SubjectAssignment.all_objects.get(id=assignment_id, school=school)
        else:
            assignment = SubjectAssignment.all_objects.get(id=assignment_id, school=school, teacher_profile=teacher)
    except SubjectAssignment.DoesNotExist:
        return JsonResponse({'error': 'Assignment not found'}, status=404)

    try:
        exam = Exam.all_objects.get(id=exam_id, school=school, status='active', is_deleted=False)
    except Exam.DoesNotExist:
        return JsonResponse({'error': 'Exam not found'}, status=404)

    # Exam.classes scoping on every WRITE path: a forged POST must never
    # touch marks for a class the admin never assigned to this exam.
    if not exam_covers_class(exam, assignment.class_name):
        return JsonResponse(
            {'error': f'{exam.name} was not created for {assignment.class_name}.'},
            status=400,
        )

    submission_teacher = teacher or assignment.teacher_profile
    submission = MarkSubmission.all_objects.filter(
        school=school, teacher=submission_teacher, subject=assignment.subject,
        class_name=assignment.class_name, stream=assignment.stream,
        exam_name=exam.name, term=exam.term, year=exam.year,
        school_section=assignment.school_section,
        sub_section=assignment.sub_section,
    ).first()

    if submission and submission.status in ('submitted', 'approved', 'published'):
        return JsonResponse({'error': 'Sheet is submitted — cannot change total marks now.'}, status=403)

    if AssessmentLock.all_objects.filter(
        school=school,
        year=exam.year,
        term=exam.term,
        grade=assignment.class_name,
        exam_type=exam.name,
        is_locked=True,
    ).exists():
        return JsonResponse({'error': 'Assessment is locked by admin'}, status=403)

    _mark_filter = dict(
        school=school,
        subject=assignment.subject,
        term=exam.term,
        exam_type=exam.name,
        year=exam.year,
        school_section=assignment.school_section,
    )
    if assignment.sub_section:
        _mark_filter['sub_section'] = assignment.sub_section

    marks = list(Mark.all_objects.filter(**_mark_filter).select_related('student', 'subject'))
    if not marks:
        return JsonResponse({'ok': True, 'updated': 0, 'new_maximum': new_maximum})

    # ── Pre-fetch: Subject in_bulk (zero N+1)
    subject_ids = {m.subject_id for m in marks if m.subject_id}
    subjects_map = Subject.all_objects.in_bulk(subject_ids)

    # ── Pre-fetch: GradingScale (single query) ──────────────────────────
    from .grading_engine import prefetch_school_grading, resolve_scale_fast
    prefetch_school_grading(school)

    from ..security.integrity import compute_mark_checksum

    # ── Compute all updates in Python, then single bulk_update ────────────
    marks_to_update = []
    with transaction.atomic():
        for mark in marks:
            if mark.is_absent:
                mark.maximum_marks = new_maximum
                mark.integrity_checksum = compute_mark_checksum(mark)
                marks_to_update.append(mark)
                continue

            raw = mark.raw_score if mark.raw_score is not None else mark.score
            if raw is not None:
                new_pct = round((raw / new_maximum) * 100)
                mark.maximum_marks = new_maximum
                mark.score = new_pct
                mark.raw_score = raw
                # Recompute grading — subject-specific scale
                mark_subject_id = mark.subject_id or (subjects_map.get(mark.subject_id).pk if mark.subject_id else None)
                mark_scale = resolve_scale_fast(
                    school.pk, assignment.school_section, assignment.sub_section,
                    subject_id=mark_subject_id,
                )
                if mark_scale:
                    mark.performance_level, mark.points = get_subject_level_fast(new_pct, mark_scale)
                else:
                    mark.performance_level = mark.performance_level or '-'
                    mark.points = mark.points or 0
                mark.integrity_checksum = compute_mark_checksum(mark)
                marks_to_update.append(mark)

        if marks_to_update:
            Mark.all_objects.bulk_update(
                marks_to_update,
                ['maximum_marks', 'score', 'raw_score', 'performance_level', 'points', 'integrity_checksum'],
                batch_size=250,
            )
            invalidate_report_caches(
                school.pk, assignment.class_name, assignment.stream,
                exam.year, exam.term, exam.name,
            )
            drop_stale_exam_summaries(
                school, [m.student_id for m in marks_to_update],
                exam.year, exam.term, exam.name,
            )

    return JsonResponse({'ok': True, 'updated': len(marks_to_update), 'new_maximum': new_maximum})


@login_required(login_url='login')
@tenant_read_only_required
def return_mark_sheet(request):
    """
    AJAX endpoint: teacher returns their own submitted sheet to editable state.
    POST: assignment_id, exam_id
    """
    if request.method != 'POST':
        return JsonResponse({'error': 'POST required'}, status=405)

    if not user_can_mutate_marks(request.user):
        return JsonResponse({'error': 'Permission denied'}, status=403)

    try:
        teacher, is_admin = _resolve_teacher_or_admin(request, get_request_school(request))
    except PermissionDenied:
        return JsonResponse({'error': 'No teacher profile'}, status=403)

    assignment_id = request.POST.get('assignment_id')
    exam_id = request.POST.get('exam_id')

    if not all([assignment_id, exam_id]):
        return JsonResponse({'error': 'Missing parameters'}, status=400)

    school = get_request_school(request)

    try:
        if is_admin:
            assignment = SubjectAssignment.all_objects.get(id=assignment_id, school=school)
        else:
            assignment = SubjectAssignment.all_objects.get(id=assignment_id, school=school, teacher_profile=teacher)
    except SubjectAssignment.DoesNotExist:
        return JsonResponse({'error': 'Assignment not found'}, status=404)

    try:
        exam = Exam.all_objects.get(id=exam_id, school=school, status='active', is_deleted=False)
    except Exam.DoesNotExist:
        return JsonResponse({'error': 'Exam not found'}, status=404)

    # Exam.classes scoping on every WRITE path: a forged POST must never
    # touch marks for a class the admin never assigned to this exam.
    if not exam_covers_class(exam, assignment.class_name):
        return JsonResponse(
            {'error': f'{exam.name} was not created for {assignment.class_name}.'},
            status=400,
        )

    submission_teacher = teacher or assignment.teacher_profile
    submission = MarkSubmission.all_objects.filter(
        school=school, teacher=submission_teacher, subject=assignment.subject,
        class_name=assignment.class_name, stream=assignment.stream,
        exam_name=exam.name, term=exam.term, year=exam.year,
        school_section=assignment.school_section,
        sub_section=assignment.sub_section,
    ).first()

    if not submission:
        return JsonResponse({'error': 'No submission found'}, status=404)

    if submission.status in ('approved', 'published'):
        return JsonResponse({'error': 'Already reviewed by admin — cannot return'}, status=403)

    submission.status = 'returned'
    submission.admin_note = 'Returned by teacher for editing'
    submission.reviewed_at = None
    submission.published_at = None
    submission.save()

    return JsonResponse({'ok': True})


@login_required(login_url='login')
def publish_results_overview(request):
    """
    Publish Results overview: shows all streams for a class with their
    submission status. Admin clicks 'View' to go to stream-level review.
    """
    if not user_has_main_school_admin_override(request.user):
        messages.error(request, "You are not allowed to publish results.")
        return redirect("manage_exams")

    school = get_request_school(request)
    if not school:
        messages.error(request, "School context is required.")
        return redirect("welcome_page")

    exam_id = _safe_id(request.GET.get("exam_id"))
    class_name = request.GET.get("class_name", "").strip()

    if not exam_id:
        messages.error(request, "Exam is required.")
        return redirect("manage_exams")

    exam = Exam.all_objects.filter(school=school, id=exam_id, is_deleted=False).first()
    if not exam:
        messages.error(request, "Exam not found.")
        return redirect("manage_exams")

    # NOTE: an exam whose classes still read "Pending Publishing" is still
    # in progress — only a fully Released exam is officially finished — so
    # the old lifecycle 'closed' flag must never block this page.

    # Auto-close: this exam closes itself once every class is Released.
    auto_close_exam_if_released(exam, school)

    # ── AJAX saves from this page (ranking / deviation / grading) ──
    if request.method == 'POST':
        action = request.POST.get('action_type', '')

        if action == 'save_publish_settings':
            ranking = request.POST.get('ranking_method')
            if ranking in dict(Exam.RANKING_CHOICES):
                exam.ranking_method = ranking
            dev_raw = (request.POST.get('deviation_exam_id') or '').strip()
            if dev_raw:
                dev = Exam.all_objects.filter(
                    school=school, id=_safe_id(dev_raw), is_deleted=False,
                ).exclude(id=exam.id).first()
                exam.deviation_exam = dev
            else:
                exam.deviation_exam = None
            exam.save(
                update_fields=['ranking_method', 'deviation_exam', 'integrity_checksum'],
            )
            return JsonResponse({'ok': True})

        if action == 'save_grading_assignment':
            subject_id = _safe_id(request.POST.get('subject_id'))
            scale_id = _safe_id(request.POST.get('scale_id'))
            subject = Subject.all_objects.filter(school=school, id=subject_id).first()
            if not subject:
                return JsonResponse(
                    {'ok': False, 'error': 'Subject not found.'}, status=400,
                )
            if scale_id:
                scale = GradingScale.objects.filter(school=school, id=scale_id).first()
                if not scale:
                    return JsonResponse(
                        {'ok': False, 'error': 'Grading system not found.'}, status=400,
                    )
                GradingAssignment.objects.update_or_create(
                    school=school,
                    school_section=exam.school_section,
                    sub_section=exam.sub_section,
                    subject=subject,
                    defaults={'grading_scale': scale},
                )
            else:
                GradingAssignment.objects.filter(
                    school=school,
                    school_section=exam.school_section,
                    sub_section=exam.sub_section,
                    subject=subject,
                ).delete()

            # The grading engine memoises assignments — invalidate so the
            # new pick is enforced immediately, not after the cache expires.
            from .grading_engine import clear_grading_cache
            clear_grading_cache()
            return JsonResponse({'ok': True})

        return redirect(request.get_full_path())

    if not class_name or class_name == '-':
        first_class = (
            SubjectAssignment.all_objects.filter(school=school, is_active=True)
            .values_list("class_name", flat=True)
            .distinct()
            .first()
        )
        if first_class:
            class_name = first_class
        else:
            messages.error(request, "No classes found.")
            return redirect("manage_exams")

    if not exam_covers_class(exam, class_name):
        messages.error(
            request,
            f"{exam.name} was not created for {class_name}.",
        )
        return redirect("manage_exams")

    all_exams = Exam.all_objects.filter(
        school=school, is_deleted=False,
        school_section=exam.school_section,
    )
    if exam.sub_section:
        all_exams = all_exams.filter(sub_section=exam.sub_section)
    all_exams = all_exams.order_by("-year", "term", "name")

    pairs = (
        SubjectAssignment.all_objects.filter(
            school=school, class_name=class_name, is_active=True
        )
        .values("stream")
        .distinct()
        .order_by("stream")
    )

    stream_data = []
    for pair in pairs:
        stream = pair["stream"]
        rows, totals = get_stream_submission_summary(class_name, stream, exam)
        total_subjects = totals.get("subjects", 0)
        published = totals.get("published", 0)
        submitted = totals.get("submitted", 0)
        approved = totals.get("approved", 0)
        returned = totals.get("returned", 0)

        # Class-level status = the highest rung any subject has reached,
        # in the same premium vocabulary as the subject ladder:
        # No Subjects → Not Started → In Progress → Pending Review →
        # Partially Published → Approved → Published (+ Needs Revision
        # whenever a sheet has been bounced back to a teacher).
        if total_subjects == 0:
            status_key = "no_assignments"
            status_label = "No Subjects"
            status_icon = "none"
            status_color = "gray"
        elif published == total_subjects:
            status_key = "all_published"
            status_label = "Published"
            status_icon = "check"
            status_color = "green"
        elif published + approved == total_subjects:
            status_key = "all_approved_or_published"
            status_label = "Approved"
            status_icon = "check"
            status_color = "green"
        elif returned > 0:
            # A bounced sheet outranks every partial state — the admin
            # must know something needs fixing.
            status_key = "needs_revision"
            status_label = "Needs Revision"
            status_icon = "x"
            status_color = "red"
        elif published > 0 or approved > 0:
            status_key = "partial"
            status_label = "Partially Published"
            status_icon = "pending"
            status_color = "orange"
        elif submitted > 0 and submitted + approved == total_subjects:
            status_key = "all_submitted"
            status_label = "Pending Review"
            status_icon = "pending"
            status_color = "blue"
        elif submitted > 0:
            status_key = "partial_submitted"
            status_label = "In Progress"
            status_icon = "pending"
            status_color = "orange"
        elif totals.get("captured", 0) > 0:
            # Teachers have captured marks but nothing has been submitted
            # yet — that is real progress. The old fall-through called
            # this "Not Started" even with dozens of marks on file.
            status_key = "marks_captured"
            status_label = "In Progress"
            status_icon = "pending"
            status_color = "orange"
        else:
            status_key = "not_started"
            status_label = "Not Started"
            status_icon = "none"
            status_color = "gray"

        stream_data.append({
            "stream": stream,
            "display_name": f"{class_name} {stream}",
            "status_key": status_key,
            "status_label": status_label,
            "status_icon": status_icon,
            "status_color": status_color,
            "total_subjects": total_subjects,
            "published": published,
            "submitted": submitted,
            "approved": approved,
            "returned": returned,
        })

    # Per-class value when this class has one, else the exam-wide default.
    min_subjects = exam.min_subjects_for(class_name)

    # Subject Grading System: this class's subjects + their assigned scales.
    assigned_scales = {
        a.subject_id: a.grading_scale_id
        for a in GradingAssignment.objects.filter(
            school=school, school_section=exam.school_section,
            sub_section=exam.sub_section, subject__isnull=False,
        )
    }
    subject_rows, _seen_subjects = [], set()
    for sa in (
        SubjectAssignment.all_objects
        .filter(school=school, class_name=class_name, is_active=True)
        .select_related('subject')
        .order_by('subject__name')
    ):
        if sa.subject and sa.subject_id not in _seen_subjects:
            _seen_subjects.add(sa.subject_id)
            subject_rows.append({
                'id': sa.subject_id,
                'name': sa.subject.name,
                'scale_id': assigned_scales.get(sa.subject_id),
            })

    context = {
        "exam": exam,
        "all_exams": all_exams,
        "class_name": class_name,
        "stream_data": stream_data,
        "min_subjects": min_subjects,
        "ranking_options": Exam.RANKING_CHOICES,
        "ranking_method": exam.ranking_method,
        "deviation_exam_id": exam.deviation_exam_id,
        "deviation_options": all_exams.exclude(id=exam.id),
        "subject_rows": subject_rows,
        "scales": GradingScale.objects.filter(school=school).order_by('name'),
        "stream_names": [s["stream"] for s in stream_data],
        "download_context_key": (
            f"{exam.year}|{exam.term}|{exam.name}|{class_name}|{stream_data[0]['stream']}"
            if stream_data else ""
        ),
    }
    return render(request, "students/publish_results_overview.html", context)


@require_POST
@login_required
def save_exam_min_subjects(request):
    """AJAX endpoint: save min_subjects for an exam.

    Posts a ``class_name`` to store a per-class value (the Publish Results
    page is per-class); without one it updates the exam-wide default.
    """
    if not user_has_main_school_admin_override(request.user):
        return JsonResponse({"success": False, "error": "Permission denied."}, status=403)

    school = get_request_school(request)
    if not school:
        return JsonResponse({"success": False, "error": "School context required."}, status=400)

    exam_id = _safe_id(request.POST.get("exam_id"))
    min_subjects = request.POST.get("min_subjects")

    if not exam_id:
        return JsonResponse({"success": False, "error": "Exam ID required."}, status=400)

    try:
        min_subjects = int(min_subjects)
        if min_subjects < 1:
            raise ValueError
    except (TypeError, ValueError):
        return JsonResponse({"success": False, "error": "Minimum subjects must be a positive integer."}, status=400)

    exam = Exam.all_objects.filter(school=school, id=exam_id, is_deleted=False).first()
    if not exam:
        return JsonResponse({"success": False, "error": "Exam not found."}, status=404)

    class_name = (request.POST.get("class_name") or "").strip()
    if class_name:
        merged = dict(exam.class_min_subjects or {})
        merged[class_name] = min_subjects
        exam.class_min_subjects = merged
        exam.save(update_fields=["class_min_subjects", "integrity_checksum"])
        effective = exam.min_subjects_for(class_name)
    else:
        exam.min_subjects = min_subjects
        exam.save(update_fields=["min_subjects", "integrity_checksum"])
        effective = exam.min_subjects

    return JsonResponse({"success": True, "min_subjects": effective})


@login_required(login_url='login')
def upload_results(request):
    """
    Admin mark entry screen for a specific subject.
    Now renders the same teacher templates (select_exam_details_partial.html /
    select_exam_details.html) for UI uniformity.  The POST handler still lives
    here so admin save / submit logic is independent of the teacher flow.
    """
    if not user_has_main_school_admin_override(request.user):
        messages.error(request, "You are not allowed to upload results.")
        return redirect("manage_exams")

    from ..security.integrity import compute_mark_checksum

    school = get_request_school(request)
    if not school:
        messages.error(request, "School context required.")
        return redirect("manage_exams")

    assignment_id = request.GET.get("assignment_id") or request.POST.get("assignment_id")
    exam_id = _safe_id(request.GET.get("exam_id") or request.POST.get("exam_id"))

    assignment = SubjectAssignment.all_objects.filter(
        id=assignment_id,
        school=school,
        is_active=True,
    ).select_related("teacher_profile", "teacher_profile__user", "subject").first()

    if not assignment:
        messages.error(request, "Subject assignment not found.")
        return redirect("manage_exams")

    exam = Exam.all_objects.filter(
        id=exam_id,
        school=school,
        is_deleted=False,
    ).first()

    if not exam:
        messages.error(request, "Exam not found.")
        return redirect("manage_exams")

    # Never enter marks into an exam that was never assigned to this grade.
    if not exam_covers_class(exam, assignment.class_name):
        messages.error(
            request,
            f"{exam.name} was not created for {assignment.class_name}.",
        )
        return redirect("manage_exams")

    is_locked = AssessmentLock.all_objects.filter(
        school=school,
        year=exam.year,
        term=exam.term,
        grade=assignment.class_name,
        exam_type=exam.name,
        is_locked=True,
    ).exists()

    # all_objects + sub_section: the workspace-scoped manager would miss this
    # sheet when the admin's workspace differs from the assignment's section,
    # and without sub_section the lookup can resolve the wrong LOWER/UPPER
    # sheet and silently treat an editable sheet as submitted (or vice versa).
    submission = MarkSubmission.all_objects.filter(
        school=school,
        teacher=assignment.teacher_profile,
        subject=assignment.subject,
        class_name=assignment.class_name,
        stream=assignment.stream,
        exam_name=exam.name,
        term=exam.term,
        year=exam.year,
        school_section=assignment.school_section,
        sub_section=assignment.sub_section,
    ).first()

    is_submitted = submission is not None and submission.status in [
        "submitted", "approved", "published",
    ]

    students = get_subject_students(
        assignment.class_name,
        assignment.stream,
        assignment.subject,
        school=school,
    )

    marks_qs = get_subject_marks(
        assignment.class_name,
        assignment.stream,
        assignment.subject,
        exam.term,
        exam.name,
        exam.year,
    ).select_related("student")

    marks_by_student = {mark.student_id: mark for mark in marks_qs}

    # ── Attach current_score to each student (same as teacher view) ──
    for student in students:
        existing = marks_by_student.get(student.id)
        if existing:
            if existing.is_absent:
                student.current_score = "AB"
                student.current_points = 0
                student.current_percentage = "AB"
            elif existing.raw_score is not None:
                student.current_score = existing.raw_score
                student.current_points = existing.points
                student.current_percentage = existing.score
            else:
                student.current_score = existing.score
                student.current_points = existing.points
                student.current_percentage = existing.score
        else:
            student.current_score = ""
            student.current_points = ""
            student.current_percentage = ""

    # ── Determine current maximum marks ──
    existing_mark_for_max = Mark.all_objects.filter(
        school=school,
        subject=assignment.subject,
        term=exam.term,
        exam_type=exam.name,
        year=exam.year,
        class_name=assignment.class_name,
        stream=assignment.stream,
        school_section=assignment.school_section,
    ).first()
    current_maximum_marks = existing_mark_for_max.maximum_marks if existing_mark_for_max and existing_mark_for_max.maximum_marks else 100

    # ── POST handling (save + submit in one pass, matching teacher view) ──
    if request.method == "POST":
        if exam.status == 'closed':
            messages.error(request, "This assessment's results have been released — marks can no longer be entered.")
            return _htmx_redirect(request,
                f"{request.path}?assignment_id={assignment.id}&exam_id={exam.id}"
            )

        if is_locked:
            messages.error(request, "This assessment sheet is locked by admin.")
            return _htmx_redirect(request,
                f"{request.path}?assignment_id={assignment.id}&exam_id={exam.id}"
            )

        if is_submitted:
            messages.error(request, "This sheet has been submitted and cannot be modified. Ask the admin to return it first.")
            return _htmx_redirect(request,
                f"{request.path}?assignment_id={assignment.id}&exam_id={exam.id}"
            )

        if not students:
            messages.error(request, "No learners found for this class/stream — nothing to submit.")
            return _htmx_redirect(request,
                f"{request.path}?assignment_id={assignment.id}&exam_id={exam.id}"
            )

        try:
            maximum_marks = int(request.POST.get("maximum_marks") or current_maximum_marks)
        except (ValueError, TypeError):
            maximum_marks = current_maximum_marks

        if maximum_marks <= 0:
            maximum_marks = current_maximum_marks or 100

        existing_marks = Mark.all_objects.filter(
            school=school,
            student__in=students,
            subject=assignment.subject,
            term=exam.term,
            exam_type=exam.name,
            year=exam.year,
            school_section=assignment.school_section,
            sub_section=assignment.sub_section,
        ).select_related('student', 'subject')
        existing_map = {m.student_id: m for m in existing_marks}

        marks_to_delete_ids = []
        marks_to_create = []
        corrected_count = 0

        # Religion subject detection (mirrors teacher view logic)
        is_religion = assignment.subject.code in RELIGION_SUBJECTS if assignment.subject else False
        religion_tag = RELIGION_TAG.get(assignment.subject.code, '') if is_religion else ''
        opposite_religion = _resolve_opposite_religion_subject(school, assignment) if is_religion else None
        religion_student_ids = []
        opposite_religion_student_ids = []

        from .helpers import get_subject_level_fast
        from .grading_engine import resolve_scale_fast, prefetch_school_grading
        prefetch_school_grading(school)
        scale_data = resolve_scale_fast(school.pk, assignment.school_section, assignment.sub_section, subject_id=assignment.subject_id if assignment.subject else None)

        for student in students:
            raw_value = request.POST.get(f"score_{student.id}", "")
            value = raw_value.strip().upper() if raw_value else ""
            if not value:
                continue

            _adm_lookup = dict(
                school=school,
                student=student,
                subject=assignment.subject,
                term=exam.term,
                exam_type=exam.name,
                year=exam.year,
                school_section=assignment.school_section,
                sub_section=assignment.sub_section,
            )

            if value == "AB":
                if is_religion:
                    religion_student_ids.append(student.id)
                _up_ab = Mark(
                    **_adm_lookup,
                    raw_score=None,
                    maximum_marks=maximum_marks,
                    score=0,
                    is_absent=True,
                    performance_level='AB',
                    points=0,
                    primary_raw_score='AB' if assignment.school_section == 'PRIMARY' else '',
                    primary_performance_point='AB' if assignment.school_section == 'PRIMARY' else '',
                    primary_descriptor=to_primary_descriptor('AB', assignment.school_section),
                )
                _up_ab.integrity_checksum = compute_mark_checksum(_up_ab)
                marks_to_create.append(_up_ab)
                if student.id in existing_map:
                    marks_to_delete_ids.append(existing_map[student.id].id)
                corrected_count += 1
                continue

            parse_status, raw_score, parse_error = _parse_mark_score(value, maximum_marks)
            if parse_status != 'score':
                messages.error(
                    request,
                    f"{student.name}: {parse_error or 'Use a whole number or AB.'}",
                )
                return _htmx_redirect(request,
                    f"{request.path}?assignment_id={assignment.id}&exam_id={exam.id}"
                )

            if is_religion:
                religion_student_ids.append(student.id)
                if opposite_religion:
                    opposite_religion_student_ids.append(student.id)

            percentage = round((raw_score / maximum_marks) * 100)
            if scale_data:
                perf_level, perf_points = get_subject_level_fast(percentage, scale_data)
            else:
                perf_level, perf_points = '-', 0

            _up_num = Mark(
                **_adm_lookup,
                raw_score=raw_score,
                maximum_marks=maximum_marks,
                score=percentage,
                is_absent=False,
                performance_level=perf_level,
                points=perf_points if perf_points else 0,
                primary_raw_score=str(raw_score) if assignment.school_section == 'PRIMARY' else '',
                primary_performance_point=str(perf_points) if perf_points is not None and assignment.school_section == 'PRIMARY' else '',
                primary_descriptor=to_primary_descriptor(perf_level, assignment.school_section),
            )
            _up_num.integrity_checksum = compute_mark_checksum(_up_num)
            marks_to_create.append(_up_num)
            if student.id in existing_map:
                marks_to_delete_ids.append(existing_map[student.id].id)
            corrected_count += 1

        if len(marks_to_create) < len(students):
            missing_count = len(students) - len(marks_to_create)
            messages.error(request, f"{missing_count} learner(s) still need a score or AB. Please fill in all learners before submitting.")
            return _htmx_redirect(request,
                f"{request.path}?assignment_id={assignment.id}&exam_id={exam.id}"
            )

        from django.db import DatabaseError as _DBConcurrencyError
        from django.db import IntegrityError as _IntegrityError
        try:
          with transaction.atomic():
            from students.models import MarkAuditLog
            _all_audit = []

            # Re-lock existing marks to prevent concurrent admin/teacher saves from racing
            # (scoped to this class/stream — a whole-section lock would false-trigger
            # "being edited by another user" across unrelated classes).
            _locked_marks = {
                m.student_id: m for m in Mark.all_objects.select_for_update(
                    nowait=True,
                ).filter(
                    school=school,
                    subject=assignment.subject,
                    term=exam.term,
                    exam_type=exam.name,
                    year=exam.year,
                    school_section=assignment.school_section,
                    sub_section=assignment.sub_section,
                    class_name=assignment.class_name,
                    stream=assignment.stream,
                )
            }

            if marks_to_delete_ids:
                from ..security.protection import backup_marks_before_delete
                backup_marks_before_delete(
                    Mark.all_objects.filter(id__in=marks_to_delete_ids),
                    reason="upload_results: marks replaced by admin batch upload",
                    request=request,
                )
                _del_marks = list(Mark.all_objects.filter(id__in=marks_to_delete_ids).values(
                    'student_id', 'subject_id', 'score', 'raw_score', 'is_absent', 'term', 'year', 'exam_type',
                ))
                _all_audit += [
                    MarkAuditLog(
                        actor=request.user if request.user.is_authenticated else None,
                        school=school, action='delete',
                        student_id=m['student_id'], subject_id=m['subject_id'],
                        term=m['term'], year=m['year'], exam_type=m['exam_type'] or '',
                        old_raw_score=m['raw_score'], old_score=m['score'], old_is_absent=m['is_absent'],
                    ) for m in _del_marks
                ]
                Mark.all_objects.filter(id__in=marks_to_delete_ids).delete()

            if marks_to_create:
                Mark.all_objects.bulk_create(marks_to_create, batch_size=250)
                _all_audit += [
                    MarkAuditLog(
                        actor=request.user if request.user.is_authenticated else None,
                        school=school, action='create',
                        student_id=m.student_id, subject_id=m.subject_id,
                        term=m.term, year=m.year, exam_type=m.exam_type or '',
                        new_raw_score=m.raw_score, new_score=m.score, new_is_absent=m.is_absent,
                        new_performance_level=m.performance_level,
                    ) for m in marks_to_create
                ]

            if _all_audit:
                MarkAuditLog.objects.bulk_create(_all_audit, batch_size=250)

            # ── Religion subject side-effects ──────────────────────
            if religion_student_ids:
                Student.all_objects.filter(id__in=religion_student_ids).update(religion=religion_tag)
            if opposite_religion and opposite_religion_student_ids:
                Mark.all_objects.filter(
                    school=school,
                    student_id__in=opposite_religion_student_ids,
                    subject=opposite_religion,
                    term=exam.term,
                    exam_type=exam.name,
                    year=exam.year,
                    school_section=assignment.school_section,
                    sub_section=assignment.sub_section,
                ).delete()

            # ── Create/update MarkSubmission only when marks were captured ──
            if marks_to_create:
                submission_teacher = assignment.teacher_profile
                MarkSubmission.objects.update_or_create(
                    school=school,
                    teacher=submission_teacher,
                    subject=assignment.subject,
                    class_name=assignment.class_name,
                    stream=assignment.stream,
                    exam_name=exam.name,
                    term=exam.term,
                    year=exam.year,
                    school_section=assignment.school_section,
                    sub_section=assignment.sub_section,
                    defaults={
                        "status": "submitted",
                        "admin_note": "",
                        "reviewed_at": None,
                        "published_at": None,
                        "published_by": None,
                    }
                )

        except _IntegrityError:
            # IntegrityError subclasses DatabaseError — catch it FIRST so a
            # unique-constraint clash isn't reported as the misleading
            # "being edited by another user" concurrency message.
            messages.error(request, "This sheet could not be saved because it duplicates an existing entry. Reload the page and try again.")
            return _htmx_redirect(request,
                f"{request.path}?assignment_id={assignment.id}&exam_id={exam.id}"
            )
        except _DBConcurrencyError:
            messages.warning(request, "This subject is being edited by another user. Please wait a moment and try again.")
            return _htmx_redirect(request,
                f"{request.path}?assignment_id={assignment.id}&exam_id={exam.id}"
            )

        from students.tasks import populate_exam_summaries
        try:
            populate_exam_summaries.delay(
                school_id=school.pk,
                grade=assignment.class_name,
                year=exam.year,
                term=exam.term,
                exam_name=exam.name,
                school_section=assignment.school_section,
                sub_section=assignment.sub_section,
            )
        except Exception as broker_exc:
            logger.warning("populate_exam_summaries broker unavailable (%s); running inline", broker_exc)
            populate_exam_summaries(
                school_id=school.pk,
                grade=assignment.class_name,
                year=exam.year,
                term=exam.term,
                exam_name=exam.name,
                school_section=assignment.school_section,
                sub_section=assignment.sub_section,
            )

        invalidate_report_caches(
            school.pk, assignment.class_name, assignment.stream,
            exam.year, exam.term, exam.name,
        )

        messages.success(request, f"{corrected_count} learner score(s) submitted successfully.")

        return _htmx_redirect(request,
            f"{request.path}?assignment_id={assignment.id}&exam_id={exam.id}"
        )

    # ── Grading scale JSON ──────────────────────────────────────────────
    from .grading_engine import resolve_scale_fast, prefetch_school_grading
    prefetch_school_grading(school)
    scale_data = resolve_scale_fast(school.pk, assignment.school_section, assignment.sub_section, subject_id=assignment.subject_id if assignment.subject else None)
    if scale_data:
        grading_scale_json = json.dumps(scale_data)
    else:
        from ..models import GradingConfig
        if assignment.school_section in ('LOWER_PRIMARY', 'PRIMARY'):
            grading_scale_json = json.dumps(GradingConfig.get_default_subject_scale(assignment.school_section))
        else:
            grading_scale_json = json.dumps(GradingConfig.get_default_subject_scale('JSS'))

    # ── Build context matching teacher template expectations ────────────
    is_htmx = request.headers.get('HX-Request') == 'true'
    template_name = 'students/select_exam_details_partial.html' if is_htmx else 'students/select_exam_details.html'

    context = {
        "teacher": None,
        "is_admin_view": True,
        "selected_assignment": assignment,
        "selected_exam": exam,
        "students": students,
        "is_locked": is_locked,
        "is_submitted": is_submitted,
        "submission": submission,
        "current_maximum_marks": current_maximum_marks,
        "grading_mode": (assignment.school_section or 'JSS').lower(),
        "grading_scale_json": grading_scale_json,
        "back_url": "review_stream_submission",
        "back_url_args": f"?exam_id={exam.id}&class_name={assignment.class_name}&stream={assignment.stream}",
        "back_label": "Back to review",
        "exam_rows": [],
        "section": exam.school_section or 'JSS',
    }

    return render(request, template_name, context)


@login_required(login_url='login')
@school_admin_required
@require_POST
@login_required
def send_exam_reminders(request):
    """AJAX: SMS every teacher who still owes marks for this class + exam.

    One message per teacher (deduped across streams/subjects). Only sheets
    that are missing or were returned for revision get a reminder —
    submitted/approved/published sheets are already done.
    """
    if not user_has_main_school_admin_override(request.user):
        return JsonResponse({'error': 'Permission denied'}, status=403)

    school = get_request_school(request)
    if not school:
        return JsonResponse({'error': 'School context required'}, status=400)

    exam_id = _safe_id(request.POST.get('exam_id'))
    class_name = (request.POST.get('class_name') or '').strip()
    exam = Exam.all_objects.filter(school=school, id=exam_id, is_deleted=False).first()
    if not exam or not class_name:
        return JsonResponse({'error': 'Exam and class are required.'}, status=400)

    from ..sms.engine import InvalidPhone, InsufficientBalance, send_single

    streams = (
        SubjectAssignment.all_objects
        .filter(school=school, class_name=class_name, is_active=True)
        .values_list('stream', flat=True)
        .distinct()
        .order_by('stream')
    )

    pending = {}
    for stream in streams:
        rows, _totals = get_stream_submission_summary(class_name, stream, exam)
        for row in rows:
            submission = row.get('submission')
            # remind only for missing sheets and returned-for-revision sheets
            if submission and submission.status != 'returned':
                continue
            assignment = row.get('assignment')
            teacher = assignment.teacher_profile if assignment else None
            if not teacher or not getattr(teacher, 'phone_number', None):
                continue
            pending[teacher.id] = (teacher, row, submission)

    sent = failed = 0
    if not pending:
        return JsonResponse({
            'sent': 0,
            'failed': 0,
            'pending_teachers': 0,
            'message': (
                'All marks are in for this class — no reminders needed. '
                'Review and publish the results.'
            ),
        })

    for teacher, row, submission in pending.values():
        state = 'were returned for revision' if submission else 'are not yet submitted'
        message = (
            f"Reminder: {exam.name} — {class_name} "
            f"{row.get('subject_name') or ''} marks {state}. "
            f"Please action them on MAINAMETRICS."
        )
        try:
            send_single(
                school, teacher.phone_number, message,
                title='Exam Reminder', initiated_by=request.user,
            )
            sent += 1
        except InsufficientBalance:
            return JsonResponse(
                {'error': 'Not enough SMS units to send reminders.'}, status=402,
            )
        except (InvalidPhone, Exception):
            failed += 1

    return JsonResponse({
        'sent': sent,
        'failed': failed,
        'pending_teachers': len(pending),
        'message': (
            f'Reminder sent to {sent} teacher(s).'
            if sent
            else 'Reminders could not be sent — check the teachers\' phone numbers.'
        ),
    })


def quick_publish_stream(request):
    """
    AJAX endpoint: publish ALL subjects in a stream in one click.
    Validates all marks are present, then publishes atomically.
    POST: exam_id, class_name, stream
    Returns JSON: {ok, published, errors}
    """
    if request.method != 'POST':
        return JsonResponse({'error': 'POST required'}, status=405)

    if not user_has_main_school_admin_override(request.user):
        return JsonResponse({'error': 'Permission denied'}, status=403)

    school = get_request_school(request)
    if not school:
        return JsonResponse({'error': 'School context required'}, status=400)

    exam_id = _safe_id(request.POST.get('exam_id'))
    class_name = request.POST.get('class_name')
    stream = request.POST.get('stream')

    if not all([exam_id, class_name, stream]):
        return JsonResponse({'error': 'Missing parameters'}, status=400)

    try:
        # Pending results stay workable until the exam is fully Released —
        # the lifecycle 'closed' flag must not block publishing.
        exam = Exam.all_objects.get(id=exam_id, school=school, is_deleted=False)
    except Exam.DoesNotExist:
        return JsonResponse({'error': 'Exam not found'}, status=404)

    # Never publish sheets for a class this exam was never assigned to.
    if not exam_covers_class(exam, class_name):
        return JsonResponse(
            {'error': f'{exam.name} was not created for {class_name}.'},
            status=400,
        )

    # Validate with the SAME summary the readiness UI uses so the button's
    # ready_count / blockers can never disagree with what publish accepts
    # (section, sub-section, religion-aware counts, assigned-teacher sheets).
    rows, _totals = get_stream_submission_summary(class_name, stream, exam)
    if not rows:
        return JsonResponse({'error': 'No subject assignments found for this stream'}, status=404)

    errors = []
    submissions_to_publish = []
    for row in rows:
        submission = row.get('submission')
        subject_name = row.get('subject_name') or '—'
        teacher_name = row.get('teacher_name') or '—'

        if not submission:
            # The teacher never lodged this sheet, but the marks exist — the
            # admin can see and edit them, so they can publish directly.
            # Create the sheet on the fly instead of refusing.
            assignment = row.get('assignment')
            captured = row.get('captured_count', 0)
            if not assignment or not captured:
                errors.append({
                    'subject': subject_name,
                    'teacher': teacher_name,
                    'issue': 'No marks captured yet',
                })
                continue
            submission, _ = MarkSubmission.objects.update_or_create(
                school=school,
                teacher=assignment.teacher_profile,
                subject=assignment.subject,
                class_name=assignment.class_name,
                stream=assignment.stream,
                exam_name=exam.name,
                term=exam.term,
                year=exam.year,
                school_section=assignment.school_section,
                sub_section=assignment.sub_section,
                defaults={
                    "status": "submitted",
                    "admin_note": "",
                    "reviewed_at": None,
                    "published_at": None,
                    "published_by": None,
                },
            )

        if submission.status == 'published':
            continue

        # A returned sheet is mid-correction — publishing it would ship marks
        # the teacher was explicitly told to revise.
        if submission.status == 'returned':
            errors.append({
                'subject': subject_name,
                'teacher': teacher_name,
                'issue': 'Returned to teacher — waiting for resubmission',
            })
            continue

        missing = row.get('missing_count', 0)
        if missing > 0:
            errors.append({
                'subject': subject_name,
                'teacher': teacher_name,
                'issue': f'{missing} learner(s) missing marks',
            })
            continue

        submissions_to_publish.append(submission)

    if errors:
        return JsonResponse({'ok': False, 'errors': errors, 'total_subjects': len(rows)})

    # All good — publish atomically
    from django.db import transaction
    with transaction.atomic():
        for sub in submissions_to_publish:
            sub.status = 'published'
            sub.published_at = timezone.now()
            sub.published_by = request.user
            if not sub.reviewed_at:
                sub.reviewed_at = timezone.now()
            sub.save()

    # Side effects (same as existing publish_stream)
    # Sync ExamSummary FIRST so the snapshot is not baked with stale Celery ranks,
    # then clear Redis/old snapshots, then rebuild the snapshot.
    from students.tasks import populate_exam_summaries
    first_row = rows[0] if rows else None
    first_assignment = first_row.get('assignment') if first_row else None
    if first_assignment:
        populate_exam_summaries.apply(kwargs={
            'school_id': school.pk,
            'grade': class_name,
            'year': exam.year,
            'term': exam.term,
            'exam_name': exam.name,
            'school_section': first_assignment.school_section,
            'sub_section': first_assignment.sub_section,
        })

    from students.views.helpers import build_exam_result_snapshot, invalidate_report_caches
    invalidate_report_caches(
        school.pk, class_name, stream, exam.year, exam.term, exam.name,
    )
    build_exam_result_snapshot(
        school=school, exam=exam, class_name=class_name, stream=stream,
    )

    return JsonResponse({'ok': True, 'published': len(submissions_to_publish)})
