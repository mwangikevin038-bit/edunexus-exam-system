"""
Results and report card views for the Mainametrics student management system.

Provides the official published-results workspace, report card selection,
individual student report card rendering, and bulk report card generation.
"""

import datetime
import json

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Avg, Q, Sum
from django.shortcuts import redirect, render
from django.views.decorators.cache import never_cache

from .constants import (
    ASSESSMENT_MAP,
    GRADE_CHOICES,
    JSS_GRADE_CHOICES,
    LOWER_PRIMARY_GRADE_CHOICES,
    LOWER_PRIMARY_SUBJECT_NAMES,
    LOWER_PRIMARY_SUBJECT_SHORT_MAP,
    ORDERED_LEVELS,
    PRIMARY_PERF_LEVELS,
    PRIMARY_SUBJECT_NAMES,
    PRIMARY_SUBJECT_SHORT_MAP,
    SUBJECT_DISPLAY_ORDER,
    SUBJECT_SHORT_MAP,
    TERM_CHOICES,
    get_streams_for_school,
    sort_subjects,
)
from .exams import PRIMARY_GRADE_CHOICES, _get_primary_performance
from .helpers import (
    calculate_broadsheet_plv,
    calculate_primary_plv,
    calculate_report_plv,
    cohort_roster,
    dedup_marks_latest_by_code,
    enrolled_or_graduated_q,
    extract_ct_remark,
    extract_ht_remark,
    fetch_class_teacher_comment,
    fetch_school_ht_comment,
    get_cached_class_averages,
    get_class_teacher_scope,
    get_performance_level,
    get_published_contexts_for_user,
    get_published_subject_codes,
    get_selected_context,
    get_students_ordered,
    get_teacher_for_user,
    resolve_class_teacher,
    resolve_term_dates,
    user_can_access_class_stream,
)
from ..models import (
    ClassTeacherMasterComment,
    Mark,
    SchoolHeadteacherComment,
    Student,
    SubjectAssignment,
)
from ..security import (
    get_request_school,
    get_request_school_section,
    get_school_object_or_403,
    rate_limit,
    user_has_main_school_admin_override,
)


PRIMARY_ORDERED_LEVELS = ['EE', 'ME', 'AE', 'BE']


# ==============================================================================
# PUBLISHED-CONTEXT ORDERING (shared by Find Report + Report Cards pickers)
# ==============================================================================
def _context_sort_key(c):
    """Professional ordering: grade -> stream -> newest exam first."""
    grade_token = str(c.get('class_name') or '').replace('Grade', '').strip()
    grade_no = int(grade_token) if grade_token.isdigit() else 99
    term_token = str(c.get('term') or '').replace('Term', '').strip()
    term_no = int(term_token) if term_token.isdigit() else 0
    exam = str(c.get('exam_name') or '').lower()
    if 'opener' in exam or 'opening' in exam:
        exam_seq = 0
    elif 'mid' in exam:
        exam_seq = 1
    elif 'end' in exam or 'final' in exam:
        exam_seq = 2
    else:
        exam_seq = 5
    return (grade_no, str(c.get('stream') or ''), -int(c.get('year') or 0),
            -term_no, exam_seq, str(c.get('exam_name') or ''))


def _sort_and_label_contexts(contexts):
    """
    Grade 1..9 ascending (Junior School sits after Grade 6), then each
    class's own exams with the most recent term/year first and exams in
    chronological sequence (Opener -> Mid Term -> End of Term).
    Adds group_label ("Grade 1 Main") so templates can {% regroup %}.
    """
    contexts.sort(key=_context_sort_key)
    for item in contexts:
        item['group_label'] = f"{item['class_name']} {item['stream']}"
    return contexts


# ==============================================================================
# SECTION 7 — RESULTS & REPORT VIEWS
# ==============================================================================

@login_required(login_url='login')
@never_cache
def results_list(request):
    """
    Official published-results workspace.
    All authenticated teachers get read-only access to compiled results lists.
    Individual report cards remain class-teacher/admin scoped in their own views.
    Workspace-aware: uses Primary grades/template when in Primary workspace.
    """
    is_admin_view = user_has_main_school_admin_override(request.user)
    teacher = get_teacher_for_user(request.user)
    class_teacher_scope = get_class_teacher_scope(teacher)

    school = get_request_school(request)
    if not school:
        messages.error(request, "School context is required.")
        return redirect('welcome_page')

    # Determine workspace section for grade choices and template
    section = get_request_school_section(request)
    is_lower_primary = section == 'LOWER_PRIMARY'
    is_primary = section == 'PRIMARY' or is_lower_primary

    # ── Sub-section access control ──────────────────────────────────────
    # Determine what sub-sections this user is allowed to see.
    # Admins/both-access: can switch freely.  Section-scoped teachers: locked.
    teacher_sub_section = None
    if is_admin_view:
        can_switch_sub = True
    elif teacher and teacher.school_section == 'PRIMARY' and teacher.sub_section:
        can_switch_sub = False
        teacher_sub_section = teacher.sub_section  # 'LOWER' or 'UPPER'
    elif teacher and teacher.school_section == 'BOTH':
        can_switch_sub = True
    elif is_lower_primary:
        can_switch_sub = False
        teacher_sub_section = 'LOWER'
    else:
        can_switch_sub = True

    active_sub = request.GET.get('sub', '').strip().upper()
    if is_lower_primary:
        active_sub = 'LOWER'
    elif is_primary:
        # Enforce teacher's sub-section lock
        if not can_switch_sub and teacher_sub_section:
            active_sub = teacher_sub_section
        elif active_sub not in ('LOWER', 'UPPER'):
            active_sub = request.session.get('active_sub', 'UPPER')
        if active_sub not in ('LOWER', 'UPPER'):
            active_sub = 'UPPER'
    if is_primary:
        request.session['active_sub'] = active_sub
        request.session.modified = True

    if is_lower_primary:
        grade_choices = LOWER_PRIMARY_GRADE_CHOICES
    elif is_primary:
        grade_choices = PRIMARY_GRADE_CHOICES
    else:
        grade_choices = GRADE_CHOICES

    published_contexts = get_published_contexts_for_user(request.user, sub_section=active_sub if is_primary else None)
    selected_context = get_selected_context(request, published_contexts) if request.GET.get("context") else None

    if not selected_context and published_contexts:
        selected_context = published_contexts[0]

    year = str(selected_context["year"]) if selected_context else None
    term = selected_context["term"] if selected_context else None
    grade = selected_context["class_name"] if selected_context else None
    stream = selected_context["stream"] if selected_context else None
    exam_type = selected_context["exam_name"] if selected_context else None
    selected_context_key = selected_context["context_key"] if selected_context else ""

    # Use the correct subject map for the workspace section
    if is_lower_primary or (is_primary and active_sub == 'LOWER'):
        subject_map = LOWER_PRIMARY_SUBJECT_SHORT_MAP
    elif is_primary:
        subject_map = PRIMARY_SUBJECT_SHORT_MAP
    else:
        subject_map = SUBJECT_SHORT_MAP
    active_levels = PRIMARY_PERF_LEVELS if is_primary else ORDERED_LEVELS

    # Initialise per-subject analysis buckets
    analysis_data = {
        short: {
            'entries': 0, 'total_score': 0, 'mean_score': 0.0,
            'distribution': {lvl: 0 for lvl in active_levels},
            'teacher_name': '—',
        }
        for short in subject_map.values()
    }

    show_table = False
    broadsheet = []
    published_subject_count = 0
    student_count = 0
    published_subjects = []

    if year and term and grade and stream and exam_type:
        show_table = True

        # ── Try to read from snapshot first ─────────────────────────────────
        from .helpers import get_broadsheet_from_snapshot
        snapshot_result = get_broadsheet_from_snapshot(school, grade, stream, year, term, exam_type)

        if snapshot_result:
            # Use snapshot data — much faster
            student_data, subject_data, snapshot_analysis = snapshot_result

            published_subject_codes = list(subject_data.keys())
            published_subject_count = len(published_subject_codes)

            # Short display labels (same map as live path)
            published_subjects = sort_subjects([
                (code, subject_map.get(code, subject_data[code].get('subject_name') or code))
                for code in published_subject_codes
            ])

            # Build analysis data from snapshot (subject_data carries distribution)
            for code, data in subject_data.items():
                short = subject_map.get(code, data.get('subject_name') or code)
                dist = data.get('distribution') or {}
                if not dist:
                    dist = {lvl: 0 for lvl in active_levels}
                analysis_data[short] = {
                    'entries': data.get('student_count', 0),
                    'total_score': data.get('total_score', 0) or (
                        data.get('student_count', 0) * data.get('class_average', 0)
                    ),
                    'mean_score': data.get('class_average', 0),
                    'distribution': dist,
                    'teacher_name': data.get('teacher_name', '—'),
                }

            # Build broadsheet rows from snapshot (same keys as live path / template)
            students = cohort_roster(
                school, grade, [stream], year,
                ids=set(student_data),
            ).order_by('admission_no')
            student_count = len(student_data)

            for student in students:
                s_data = student_data.get(student.id)
                if not s_data:
                    continue

                # report_card_data includes per-subject marks dict
                marks_dict = s_data.get('marks') or {}
                row_scores = []
                for code, short in published_subjects:
                    m = marks_dict.get(code)
                    if m and m.get('score') is not None:
                        row_scores.append({
                            'score': m.get('score'),
                            'level': m.get('level', '-'),
                        })
                    else:
                        row_scores.append({'score': '-', 'level': '-'})

                total = s_data.get('total_marks', 0) or 0
                tps = s_data.get('total_points', 0) or 0
                broadsheet.append({
                    'student': student,
                    'scores': row_scores,
                    'tps': tps,
                    'total': total,
                    'plv': s_data.get('overall_plv', '-'),
                })

            broadsheet.sort(key=lambda x: (-x['total'], -x['tps']))

            for short, data in analysis_data.items():
                if data['entries'] > 0:
                    data['mean_score'] = round(data['total_score'] / data['entries'], 2)

            analysis_rows = [
                {'short': short, **analysis_data[short]}
                for code, short in published_subjects
                if short in analysis_data
            ]

        else:
            # Fallback to live computation
            published_subject_codes = get_published_subject_codes(grade, stream, year, term, exam_type, sub_section=active_sub if is_primary else None, is_admin=is_admin_view)
            published_subject_count = len(published_subject_codes)

            # Get Subject objects for published subjects and keep stable display labels.
            from ..models import Subject
            published_subjects_qs = Subject.all_objects.filter(school=school, code__in=published_subject_codes)
            subject_label_map = {
                s.code: (subject_map.get(s.code) or s.name or s.code)
                for s in published_subjects_qs
            }
            published_subjects = sort_subjects([
                (code, subject_label_map.get(code, subject_map.get(code, code)))
                for code in published_subject_codes
            ])
            for _code, short in published_subjects:
                analysis_data.setdefault(short, {
                    'entries': 0, 'total_score': 0, 'mean_score': 0.0,
                    'distribution': {lvl: 0 for lvl in active_levels},
                    'teacher_name': '—',
                })

            # Map assigned teachers for this grade/stream
            teacher_map = {}
            sa_qs = SubjectAssignment.all_objects.filter(school=school, class_name=grade, stream=stream, is_active=True).select_related('teacher_profile__user', 'subject')
            if section == 'LOWER_PRIMARY':
                sa_qs = sa_qs.filter(school_section='PRIMARY', sub_section='LOWER')
            elif section == 'PRIMARY':
                sa_qs = sa_qs.filter(school_section='PRIMARY', sub_section=active_sub)
            elif section == 'JSS':
                sa_qs = sa_qs.filter(school_section='JSS')
            for a in sa_qs.order_by('id'):
                code = a.subject.code if a.subject else None
                if code:
                    label = subject_label_map.get(code, subject_map.get(code, code))
                    name = a.teacher_profile.get_full_title() if a.teacher_profile else ''
                    if name and name not in teacher_map.setdefault(label, []):
                        teacher_map[label].append(name)
            for short in analysis_data:
                analysis_data[short]['teacher_name'] = ', '.join(teacher_map.get(short, [])) or '—'

            # ── Read from ExamSummary cache (populated by Celery task on Publish) ──
            from ..models import ExamSummary
            # Map workspace section to DB school_section
            if is_lower_primary:
                db_section = 'PRIMARY'
                db_sub = 'LOWER'
            elif is_primary:
                db_section = 'PRIMARY'
                db_sub = active_sub
            else:
                db_section = 'JSS'
                db_sub = None
            summaries_qs = ExamSummary.all_objects.filter(
                school=school,
                class_name=grade,
                student__is_active=True,
                year=year,
                term=term,
                exam_name=exam_type,
                school_section=db_section,
                sub_section=db_sub,
            )
            totals_map = {s.student_id: s for s in summaries_qs.select_related('student')}

            # Fetch all marks for this class in ONE query (no N+1 prefetch)
            all_marks = Mark.all_objects.filter(
                school=school,
                class_name=grade,
                stream=stream,
                student__is_active=True,
                year=year, term=term, exam_type=exam_type,
                subject__in=published_subjects_qs,
            ).select_related('subject').order_by('subject', '-date_recorded', '-id')

            # Group marks by student_id, keeping only the latest mark per
            # subject code so a stray duplicate can't inflate entries/means.
            marks_by_student = {}
            for mark in all_marks:
                marks_by_student.setdefault(mark.student_id, []).append(mark)
            for _sid in marks_by_student:
                marks_by_student[_sid] = dedup_marks_latest_by_code(marks_by_student[_sid])
            deduped_marks = [m for _lst in marks_by_student.values() for m in _lst]

            students = cohort_roster(
                school, grade, [stream], year,
                ids=set(marks_by_student) | set(totals_map),
            ).order_by('admission_no')
            student_count = students.count()

            # ── Pre-compute per-subject analysis from flat mark query (single pass) ──
            for mark in deduped_marks:
                if mark.is_absent or mark.score is None:
                    continue
                code = mark.subject.code
                short = subject_label_map.get(code, subject_map.get(code, code))
                if short not in analysis_data:
                    continue
                analysis_data[short]['entries'] += 1
                analysis_data[short]['total_score'] += mark.score
                if is_primary:
                    lv, _ = _get_primary_performance(mark.score, school=school, section=section, sub_section=active_sub if is_primary else None, subject_id=mark.subject_id)
                else:
                    lv, _ = get_performance_level(
                        mark.score, sub_section=active_sub,
                        subject_id=mark.subject_id, school=school, section=section,
                    )
                if lv in analysis_data[short]['distribution']:
                    analysis_data[short]['distribution'][lv] += 1

            for student in students:
                student_marks = marks_by_student.get(student.id, [])
                marks_dict = {}
                for mark in student_marks:
                    marks_dict.setdefault(mark.subject.code, mark)

                # Read from ExamSummary cache
                t = totals_map.get(student.id)
                total_marks = t.total_marks if t else 0
                total_points = t.total_points if t else 0
                assessed_subjects = t.subject_count if t else 0

                # Pure read-only fallback: compute from marks if ExamSummary is empty/zero
                if not t or (total_marks == 0 and total_points == 0):
                    # student_marks is a list, not a queryset — aggregate manually
                    total_marks = sum(m.score for m in student_marks if m.score is not None)
                    total_points = sum(m.points for m in student_marks if m.points is not None)
                    assessed_subjects = sum(1 for m in student_marks if m.score is not None and not m.is_absent)

                row_scores = []
                for code, short in published_subjects:
                    m = marks_dict.get(code)
                    if m and m.score is not None:
                        if m.is_absent:
                            row_scores.append({'score': 'AB', 'level': 'AB'})
                        else:
                            level, points = _get_primary_performance(m.score, school=school, section=section, sub_section=active_sub if is_primary else None, subject_id=m.subject_id) if is_primary else get_performance_level(
                                m.score, sub_section=active_sub,
                                subject_id=m.subject_id, school=school, section=section,
                            )
                            row_scores.append({'score': m.score, 'level': level})
                    else:
                        row_scores.append({'score': '-', 'level': '-'})

                broadsheet.append({
                    'student': student,
                    'scores':  row_scores,
                    'tps':     total_points,
                    'total':   total_marks,
                    'plv':     calculate_primary_plv(total_marks, assessed_subjects, sub_section=active_sub if is_primary else None, school=school, section=section) if is_primary else calculate_broadsheet_plv(total_marks, total_points, sub_section=active_sub if is_primary else None, school=school, section=section),
                })

            # Sort by DB-computed rank (total_marks DESC, total_points DESC)
            broadsheet.sort(key=lambda x: (-x['total'], -x['tps']))

            for short, data in analysis_data.items():
                if data['entries'] > 0:
                    data['mean_score'] = round(data['total_score'] / data['entries'], 2)

            # Build ordered analysis rows for only published subjects, in display order
            analysis_rows = [
                {'short': short, **analysis_data[short]} for code, short in published_subjects
            ]
    else:
        analysis_rows = []

    # Use Primary template when in Primary workspace
    template = 'students/results_list_primary.html' if is_primary else 'students/results_list.html'

    # Section accent colors for branding header
    section_colors = {
        'JSS':           '#305CDE',
        'PRIMARY':       '#00674F',
        'LOWER_PRIMARY': '#B45309',
    }
    if grade and grade in LOWER_PRIMARY_GRADE_CHOICES:
        section_accent = section_colors['LOWER_PRIMARY']
    elif grade and grade in PRIMARY_GRADE_CHOICES:
        section_accent = section_colors['PRIMARY']
    elif grade and grade in JSS_GRADE_CHOICES:
        section_accent = section_colors['JSS']
    else:
        section_accent = section_colors.get(section, '#305CDE')

    return render(request, template, {
        'broadsheet':      broadsheet,
        'analysis_data':   analysis_data,
        'analysis_rows':   analysis_rows,
        'ordered_levels':  active_levels,
        'show_table':      show_table,
        'selected_year':   year,
        'selected_term':   term,
        'selected_exam':   exam_type,
        'selected_grade':  grade,
        'selected_stream': stream,
        'selected_context_key': selected_context_key,
        'published_contexts': published_contexts,
        'published_subjects': published_subjects,
        'published_subject_count': published_subject_count,
        'student_count': student_count,
        'is_admin_view': is_admin_view,
        'is_primary': is_primary,
        'section_accent': section_accent,
        'access_label': "School-wide official results" if is_admin_view else ("Class teacher view" if class_teacher_scope else "Subject teacher view"),
        'years':           list(range(2024, datetime.date.today().year + 1)),
        'terms':           TERM_CHOICES,
        'grades':          grade_choices,
        'streams':         get_streams_for_school(school, section),
        'section':         section,
        'active_sub':      active_sub,
        'can_switch_sub':  can_switch_sub,
    })


@login_required(login_url='login')
def report_card_select(request):
    """
    Official report-card workspace. Report cards are generated from published
    assessment contexts only, without teacher-side manual year/term filters.
    Workspace-aware: uses Primary grades/template when in Primary workspace.
    """
    teacher = get_teacher_for_user(request.user)
    is_admin_view = user_has_main_school_admin_override(request.user)
    class_teacher_scope = get_class_teacher_scope(teacher)

    # Determine workspace section for grade choices and template
    section = get_request_school_section(request)
    is_lower_primary = section == 'LOWER_PRIMARY'
    is_primary = section == 'PRIMARY' or is_lower_primary

    # ── Sub-section access control ──────────────────────────────────────
    teacher_sub_section = None
    if is_admin_view:
        can_switch_sub = True
    elif teacher and teacher.school_section == 'PRIMARY' and teacher.sub_section:
        can_switch_sub = False
        teacher_sub_section = teacher.sub_section
    elif teacher and teacher.school_section == 'BOTH':
        can_switch_sub = True
    elif is_lower_primary:
        can_switch_sub = False
        teacher_sub_section = 'LOWER'
    else:
        can_switch_sub = True

    active_sub = request.GET.get('sub', '').strip().upper()
    if is_lower_primary:
        active_sub = 'LOWER'
    elif is_primary:
        if not can_switch_sub and teacher_sub_section:
            active_sub = teacher_sub_section
        elif active_sub not in ('LOWER', 'UPPER'):
            active_sub = request.session.get('active_sub', 'UPPER')
        if active_sub not in ('LOWER', 'UPPER'):
            active_sub = 'UPPER'
    if is_primary:
        request.session['active_sub'] = active_sub
        request.session.modified = True

    if is_lower_primary:
        grade_choices = LOWER_PRIMARY_GRADE_CHOICES
    elif is_primary:
        grade_choices = PRIMARY_GRADE_CHOICES
    else:
        grade_choices = GRADE_CHOICES

    if not is_admin_view and not class_teacher_scope:
        messages.error(request, "Report cards are available to administrators and assigned class teachers only.")
        return redirect('results_list')

    published_contexts = get_published_contexts_for_user(request.user, require_class_teacher=True, sub_section=active_sub if is_primary else None)
    if not is_admin_view and not published_contexts:
        messages.error(request, "No published report cards are available for your class yet.")
        return redirect('results_list')

    # Same professional ordering + group labels as the Find Report picker so
    # the cascading class/assessment selects render contiguous class groups.
    _sort_and_label_contexts(published_contexts)

    selected_context = get_selected_context(request, published_contexts) if request.GET.get("context") else None

    if not selected_context and published_contexts:
        selected_context = published_contexts[0]

    grade = selected_context["class_name"] if selected_context else None
    stream = selected_context["stream"] if selected_context else None
    year = str(selected_context["year"]) if selected_context else None
    term = selected_context["term"] if selected_context else None
    exam_name = selected_context["exam_name"] if selected_context else None
    assessment = selected_context["assessment_slug"] if selected_context else "opener"

    students = Student.objects.none()
    if selected_context:
        students = get_students_ordered(grade, stream)
    school = get_request_school(request)

    # Published contexts are MarkSubmission rows — they carry the exam NAME,
    # not its PK. The bulk-PDF endpoint requires a real Exam id, so resolve
    # it here (one Exam row per name/term/year/section).
    selected_exam_id = ""
    if school and exam_name and term and year and grade:
        from ..models import Exam
        from .constants import section_for_class

        try:
            exam_year = int(year)
        except (TypeError, ValueError):
            exam_year = None

        if exam_year is not None:
            exam_section, exam_sub_section = section_for_class(grade)
            exam_qs = Exam.all_objects.filter(
                school=school, name=exam_name, term=term, year=exam_year,
                is_deleted=False,
            )
            if exam_section == 'JSS':
                exam_qs = exam_qs.filter(school_section='JSS')
            elif exam_section == 'PRIMARY':
                exam_qs = exam_qs.filter(
                    school_section='PRIMARY', sub_section=exam_sub_section,
                )
            exam_obj = exam_qs.order_by('id').first()
            if exam_obj:
                selected_exam_id = str(exam_obj.id)

    sa_filter = dict(school=school, class_name=grade, stream=stream)
    if is_lower_primary:
        sa_filter['school_section'] = 'PRIMARY'
        sa_filter['sub_section'] = 'LOWER'
    elif is_primary:
        sa_filter['school_section'] = 'PRIMARY'
        sa_filter['sub_section'] = active_sub
    else:
        sa_filter['school_section'] = 'JSS'
    total_required_subjects = SubjectAssignment.all_objects.filter(is_active=True, **sa_filter).values(
        "subject__code"
    ).distinct().count() if selected_context else 0

    # Use Primary template when in Primary workspace
    template = 'students/report_card_select_primary.html' if is_primary else 'students/report_card_select.html'

    context_data = {
        'students':           students,
        'selected_grade':     grade,
        'selected_stream':    stream,
        'selected_year':      year,
        'selected_term':      term,
        'selected_assessment': assessment,
        'selected_exam':      exam_name,
        'selected_exam_id':   selected_exam_id,
        'selected_context_key': selected_context["context_key"] if selected_context else "",
        'published_contexts': published_contexts,
        'published_subject_count': selected_context["subject_count"] if selected_context else 0,
        'total_required_subjects': total_required_subjects,
        'student_count': len(students) if selected_context else 0,
        'years':              range(2024, datetime.date.today().year + 1),
        'terms':              TERM_CHOICES,
        'grades':             [class_teacher_scope[0]] if class_teacher_scope and not is_admin_view else grade_choices,
        'streams':            [class_teacher_scope[1]] if class_teacher_scope and not is_admin_view else get_streams_for_school(school, section),
        'assessments':        ['opener', 'mid', 'end'],
        'is_admin_view':      is_admin_view,
        'is_primary':         is_primary,
        'access_label':       "School-wide report cards" if is_admin_view else "Class teacher report cards",
        'class_teacher_scope': class_teacher_scope,
        'section':            section,
        'active_sub':         active_sub,
        'can_switch_sub':     can_switch_sub,
        'section_accent':     '#B45309' if (is_primary and active_sub == 'LOWER') else ('#00674F' if is_primary else '#305CDE'),
    }
    if is_primary:
        from ..models import Exam
        school_obj = get_request_school(request)
        context_data['lower_exam_count'] = Exam.all_objects.filter(school=school_obj, school_section='PRIMARY', sub_section='LOWER', status='active', is_deleted=False).count()
        context_data['upper_exam_count'] = Exam.all_objects.filter(school=school_obj, school_section='PRIMARY', sub_section='UPPER', status='active', is_deleted=False).count()

    return render(request, template, context_data)



@login_required(login_url='login')
@never_cache
def individual_report(request, student_id):
    """
    Renders a single student's full report card for a given term and assessment.
    Calculates class position, PLV, and class teacher remark automatically.
    """
    school = get_request_school(request)
    if not school:
        messages.error(request, "School context is required.")
        return redirect('report_card_select')

    from .grading_engine import prefetch_school_grading
    prefetch_school_grading(school)

    student = get_school_object_or_403(Student, request, using="all_objects", id=student_id)
    if not user_can_access_class_stream(request.user, student.class_name, student.stream, require_class_teacher=True):
        messages.error(request, "You are not allowed to open report cards for this class stream.")
        return redirect('report_card_select')

    is_admin_view = user_has_main_school_admin_override(request.user)
    context = _build_individual_report_context(request, school, student, is_admin_view)
    return render(request, 'students/report_card.html', context)


def _build_individual_report_context(request, school, student, is_admin_view):
    """
    Build the full context dict for one student's report card.

    Extracted verbatim from individual_report so the Find Report lookup page
    can render the identical card fragment without duplicating any
    calculation logic. Reads year/term/assessment from request.GET.
    """
    from .grading_engine import resolve_scale_fast

    year       = str(request.GET.get('year', datetime.date.today().year))
    if not year.isdecimal() or len(year) != 4:
        year = str(datetime.date.today().year)
    term       = request.GET.get('term', 'Term 1')
    assessment = request.GET.get('assessment', 'opener')
    # Resolve the assessment to the Exam's REAL name the same way the comment
    # SAVE path does (faculty.resolve_exam_type_name). The old
    # ASSESSMENT_MAP.get only turned slugs into short labels ('opener'→'Opener',
    # 'end'→'End Term') that never equal a real Exam.name ('Opener Assessment',
    # 'End of Term Assessment') — so a hot-linked URL missing the param, or a
    # print_label leaking into the next request, silently matched no marks and
    # no comments. Section-scoped so a PRIMARY exam never resolves to a JSS one.
    from .faculty import resolve_exam_type_name
    db_assessment = resolve_exam_type_name(
        school, int(year) if year else None, term, assessment,
        section=student.school_section,
    )

    # Term-date fallback for closing / opening dates
    _term_closing, _term_opening = resolve_term_dates(school, int(year), term)

    # Determine sub_section from grade for Lower Primary filtering
    student_sub_section = 'LOWER' if student.class_name in LOWER_PRIMARY_GRADE_CHOICES else ('UPPER' if student.school_section == 'PRIMARY' else None)

    published_subject_codes = get_published_subject_codes(
        student.class_name,
        student.stream,
        year,
        term,
        db_assessment,
        sub_section=student_sub_section,
        is_admin=is_admin_view,
    )
    from ..models import Subject
    published_subjects_qs = Subject.all_objects.filter(school=school, code__in=published_subject_codes)

    # Fetch marks for this student (one row per subject code, latest wins)
    marks        = dedup_marks_latest_by_code(list(Mark.all_objects.filter(
        school=school,
        student=student,
        year=year,
        term=term,
        exam_type=db_assessment,
        subject__in=published_subjects_qs,
        school_section=student.school_section,
    )))
    # Sort marks by SUBJECT_DISPLAY_ORDER instead of alphabetical
    marks = sorted(marks, key=lambda m: SUBJECT_DISPLAY_ORDER.get(m.subject.code, 99))

    # ── Read from ExamSummary cache (populated by Celery task on Publish) ──
    from ..models import ExamSummary
    summary = ExamSummary.all_objects.filter(
        school=school,
        student=student,
        year=year,
        term=term,
        exam_name=db_assessment,
        school_section=student.school_section,
        sub_section=student.sub_section,
    ).first()

    # Grade-wide rank: same scope the summary was built with — this student's
    # grade (all streams). Filtering by section alone
    # made the denominator school-wide while `summary.grade_rank` stayed
    # grade-wide, so "position 4/98" was printed for a class of 30.
    # Snapshot columns + graduated-inclusive scope: a past exam must still
    # count the cohort that sat it, even once those learners move a grade.
    _cohort_grade = (summary.class_name if summary and summary.class_name else None) \
        or next((m.class_name for m in marks if m.class_name), '') \
        or student.class_name
    grade_summaries = ExamSummary.all_objects.filter(
        school=school,
        year=year,
        term=term,
        exam_name=db_assessment,
        school_section=student.school_section,
        sub_section=student.sub_section,
        class_name=_cohort_grade,
    ).filter(enrolled_or_graduated_q())

    # READ-ONLY FALLBACK: If ExamSummary not populated, compute from live marks
    class_count = grade_summaries.count()
    if summary:
        total_marks  = summary.total_marks
        total_points = summary.total_points
        position     = summary.grade_rank
        assessed_subjects = summary.subject_count
    else:
        # FIXED: Use safe in-memory list operations instead of QuerySet aggregations
        valid_scores = [m.score for m in marks if m.score is not None]
        valid_points = [m.points for m in marks if m.points is not None]

        total_marks = sum(valid_scores)
        total_points = sum(valid_points)
        assessed_subjects = len(valid_scores) if len(valid_scores) > 0 else 1

        # READ-ONLY RANKING ENGINE: Compare this student's totals against the
        # same population the ExamSummary path uses — their grade, active only.
        grade_scores_qs = (
            Mark.all_objects.filter(
                school=school,
                year=year, term=term,
                exam_type=db_assessment, school_section=student.school_section,
                class_name=_cohort_grade,
            ).filter(enrolled_or_graduated_q())
            .values('student_id')
            .annotate(student_total=Sum('score'))
        )
        current_student_score = total_marks
        better_performing = sum(1 for c in grade_scores_qs if (c['student_total'] or 0) > current_student_score)
        position = better_performing + 1 if current_student_score > 0 else 0
        class_count = len(grade_scores_qs) if grade_scores_qs else 1

    if not class_count:
        class_count = grade_summaries.count()

    # FIXED: Combine position and class count into the exact display string the template uses
    total_students = class_count if class_count > 0 else 1
    position_display = f"{position}/{total_students}" if position > 0 else "-"

    # Attach subject name and teacher to each mark
    is_lower_primary = student.school_section == 'PRIMARY' and student.sub_section == 'LOWER'
    is_primary = student.school_section == 'PRIMARY'
    if is_lower_primary:
        subject_mapping = LOWER_PRIMARY_SUBJECT_NAMES
    elif is_primary:
        subject_mapping = PRIMARY_SUBJECT_NAMES
    else:
        subject_mapping = {s.code: s.name for s in published_subjects_qs}
    teacher_map = {
        a.subject.code: (a.teacher_profile.get_full_title() if a.teacher_profile else '—')
        for a in SubjectAssignment.all_objects.filter(
            school=school,
            class_name=student.class_name, stream=student.stream, is_active=True
        ).select_related('teacher_profile__user', 'subject')
        if a.subject
    }
    # Class teacher for this class/stream — exact assigned_task match,
    # active teachers only (never a loose icontains pick).
    ct_q = resolve_class_teacher(school, student.class_name, student.stream)
    class_teacher_name = ct_q.get_full_title() if ct_q else ""
    class_teacher_signature = ct_q.signature.url if (ct_q and ct_q.signature) else ""
    marks_list = list(marks)
    for mark in marks_list:
        mark.subject_name = subject_mapping.get(mark.subject.code, mark.subject.code)
        mark.teacher_name = teacher_map.get(mark.subject.code, '—')
        if is_primary and not mark.is_absent:
            pct = mark.score or 0
            # school/section/sub_section must be passed or the primary grade
            # falls back to the built-in default scale instead of this
            # school's configured one (admins saw the wrong band / a blank).
            mark.performance_level, mark.points = _get_primary_performance(
                pct, school=school, section=student.school_section,
                sub_section=student.sub_section, subject_id=mark.subject_id,
            )

    # ── Class average per subject (drives the Dev. column + chart) ─────────
    class_subject_avgs = (
        Mark.all_objects.filter(
            school=school,
            class_name=_cohort_grade,
            stream=student.stream,
            year=year, term=term, exam_type=db_assessment,
            subject__in=published_subjects_qs,
        )
        .exclude(is_absent=True)
        .values('subject__code')
        .annotate(avg_score=Avg('score'))
    )
    class_avg_map = {row['subject__code']: round(row['avg_score'], 1) for row in class_subject_avgs}

    for mark in marks_list:
        class_avg = class_avg_map.get(mark.subject.code)
        mark.class_average = class_avg
        if class_avg is not None and mark.score is not None and not mark.is_absent:
            mark.deviation = round(mark.score - class_avg, 1)
        else:
            mark.deviation = None

    # ── Grade descriptors, pulled live from GradingConfig (no hardcoding) ──
    grade_descriptors = resolve_scale_fast(school.pk, student.school_section, student.sub_section)

    # ── Mean points + denominators for the stat boxes ──────────────────────
    max_points_per_subj = max((e['points'] for e in grade_descriptors), default=(4 if is_primary else 8))
    mean_points         = round(total_points / assessed_subjects, 1) if assessed_subjects else 0
    max_total_marks     = assessed_subjects * 100
    max_total_points    = assessed_subjects * max_points_per_subj

    # ── Chart payload: student score vs class average, per subject ─────────
    from .constants import (
        SUBJECT_SHORT_MAP as _JSS_SHORT,
        PRIMARY_SUBJECT_SHORT_MAP as _PRI_SHORT,
        LOWER_PRIMARY_SUBJECT_SHORT_MAP as _LOWER_PRI_SHORT,
    )
    _short = (
        {**_LOWER_PRI_SHORT, **_PRI_SHORT} if is_primary else _JSS_SHORT
    )
    chart_data_json = json.dumps({
        'labels':       [m.subject_name for m in marks_list if not m.is_absent],
        'short_labels': [_short.get(m.subject.code, m.subject_name) for m in marks_list if not m.is_absent],
        'student':      [m.score for m in marks_list if not m.is_absent],
        'class_avg':    [class_avg_map.get(m.subject.code, 0) for m in marks_list if not m.is_absent],
        'student_name': student.name.split()[0] if student.name else 'Student',
        'class_name':   f"{student.class_name} {student.stream}".strip(),
    })

    # PLV — read from ExamSummary cache
    overall_plv = summary.overall_plv if summary else ('-' if assessed_subjects == 0 else calculate_primary_plv(total_marks, assessed_subjects, sub_section=student.sub_section, school=school, section=student.school_section) if is_primary else calculate_report_plv(total_points, total_marks, school=school, section=student.school_section))
    # Always all_objects via bulletproof fetcher — scoped .objects hid JSS
    # comments when the viewer's workspace was PRIMARY.
    master_comment = fetch_class_teacher_comment(
        school, year, term, db_assessment,
        grade=student.class_name, stream=student.stream,
    )
    # Bulletproof HT lookup: exact → section normalize → fuzzy exam_type →
    # any for term/year. all_objects so admin/section overrides never miss.
    school_ht_comment = fetch_school_ht_comment(
        school, year, term, db_assessment, section=student.school_section,
    )

    # Comment logic: the LIVE comment the teacher saved always wins, so an
    # edit (or a delete-then-replace) is reflected immediately and sticks.
    # Frozen Mark values are only a fallback for when the live box is blank,
    # and they are cleared on every comment save — never written here (a GET
    # render must never mutate the DB, and stale frozen text must not haunt
    # a card after the teacher blanks a box).
    class_teacher_remark = ""
    headteacher_comment = ""
    closing_date = None
    opening_date = None

    if master_comment and overall_plv not in ('', '-'):
        live_ct = extract_ct_remark(master_comment, overall_plv)
        if live_ct:
            class_teacher_remark = live_ct
        elif marks_list and marks_list[0].frozen_class_teacher_comment:
            class_teacher_remark = marks_list[0].frozen_class_teacher_comment

    if school_ht_comment and overall_plv not in ('', '-'):
        live_ht = extract_ht_remark(school_ht_comment, overall_plv)
        if live_ht:
            headteacher_comment = live_ht
        elif marks_list and marks_list[0].frozen_headteacher_comment:
            headteacher_comment = marks_list[0].frozen_headteacher_comment

    if master_comment:
        closing_date = master_comment.closing_date
        opening_date = master_comment.opening_date
    if not closing_date and marks_list and marks_list[0].frozen_closing_date:
        closing_date = marks_list[0].frozen_closing_date
    if not opening_date and marks_list and marks_list[0].frozen_opening_date:
        opening_date = marks_list[0].frozen_opening_date
    if not closing_date and _term_closing:
        closing_date = _term_closing
    if not opening_date and _term_opening:
        opening_date = _term_opening

    section_colors = {
        'JSS':           '#305CDE',
        'PRIMARY':       '#00674F',
        'LOWER_PRIMARY': '#B45309',
    }
    if student.school_section == 'PRIMARY' and student.sub_section == 'LOWER':
        section_accent = section_colors['LOWER_PRIMARY']
    elif student.school_section == 'PRIMARY':
        section_accent = section_colors['PRIMARY']
    else:
        section_accent = section_colors['JSS']

    return {
        'student':             student,
        'marks':               marks_list,
        'total_marks':         total_marks,
        'total_points':        total_points,
        'position':            position,
        'position_display':    position_display,
        'class_count':         class_count,
        'overall_plv':         overall_plv,
        'mean_points':         mean_points,
        'mean_points_max':     max_points_per_subj,
        'max_total_marks':     max_total_marks,
        'max_total_points':    max_total_points,
        'grade_descriptors':   grade_descriptors,
        'chart_data_json':     chart_data_json,
        'class_teacher_remark': class_teacher_remark,
        'headteacher_comment': headteacher_comment,
        'closing_date':        closing_date,
        'opening_date':        opening_date,
        'selected_year':       year,
        'selected_term':       term,
        # `selected_assessment` is ALWAYS the real Exam.name (db_assessment) so
        # the Download-PDF / bulk links re-send a value that matches stored
        # marks and comments. A custom print_label is display-only and must
        # never ride back into the next request's `assessment` param (it used
        # to overwrite this field, so a label like "End of Term" leaked into
        # the link and matched no exam → empty PDF).
        'selected_assessment': db_assessment,
        'selected_assessment_raw': db_assessment,
        'print_label':         request.GET.get('print_label', '').strip(),
        'selected_grade':      student.class_name,
        'selected_stream':     student.stream,
        'today':               datetime.date.today(),
        'section_accent':      section_accent,
        'view_mode':           'individual',
        'show_mobile_shell':   True,
        'show_header':         True,
        'show_control_panel':  False,
        'student_marks_list':  [{
            'student': student, 'marks': marks_list,
            'total_marks': total_marks, 'total_points': total_points,
            'overall_plv': overall_plv,
            'mean_points': mean_points,
            'mean_points_max': max_points_per_subj,
            'max_total_marks': max_total_marks,
            'max_total_points': max_total_points,
            'grade_descriptors': grade_descriptors,
            'chart_data_json': chart_data_json,
            'class_teacher_remark': class_teacher_remark,
            'class_teacher_name':   class_teacher_name,
            'class_teacher_signature': class_teacher_signature,
            'headteacher_comment': headteacher_comment,
            'headteacher_signature': school.headteacher_signature.url if getattr(school, 'headteacher_signature', None) else '',
            'closing_date': closing_date,
            'opening_date': opening_date,
            'position': position, 'position_display': position_display, 'class_count': class_count,
        }],
    }


# ==============================================================================
# FIND REPORT — single-student report card lookup (HTMX fragments)
# ==============================================================================

def _latest_published_context_for_class(school, student):
    """Latest published assessment context for the student's own class stream."""
    from ..models import MarkSubmission
    qs = MarkSubmission.all_objects.filter(
        status='published',
        school=school,
        class_name=student.class_name,
        stream=student.stream,
        school_section=student.school_section,
    )
    if student.school_section == 'PRIMARY':
        qs = qs.filter(sub_section=student.sub_section)
    return (
        qs.order_by('-year', '-term')
        .values('year', 'term', 'exam_name', 'class_name', 'stream')
        .first()
    )


@login_required(login_url='login')
@never_cache
def report_card_lookup(request):
    """
    Find Report page: search a single learner and open their report card inline.
    Shares the published-assessment context picker with report_card_select and
    renders cards through _build_individual_report_context (identical numbers).
    """
    teacher = get_teacher_for_user(request.user)
    is_admin_view = user_has_main_school_admin_override(request.user)
    class_teacher_scope = get_class_teacher_scope(teacher)

    section = get_request_school_section(request)
    is_lower_primary = section == 'LOWER_PRIMARY'
    is_primary = section == 'PRIMARY' or is_lower_primary

    # ── Sub-section access control (parity with report_card_select) ──────────
    teacher_sub_section = None
    if is_admin_view:
        can_switch_sub = True
    elif teacher and teacher.school_section == 'PRIMARY' and teacher.sub_section:
        can_switch_sub = False
        teacher_sub_section = teacher.sub_section
    elif teacher and teacher.school_section == 'BOTH':
        can_switch_sub = True
    elif is_lower_primary:
        can_switch_sub = False
        teacher_sub_section = 'LOWER'
    else:
        can_switch_sub = True

    active_sub = request.GET.get('sub', '').strip().upper()
    if is_lower_primary:
        active_sub = 'LOWER'
    elif is_primary:
        if not can_switch_sub and teacher_sub_section:
            active_sub = teacher_sub_section
        elif active_sub not in ('LOWER', 'UPPER'):
            active_sub = request.session.get('active_sub', 'UPPER')
        if active_sub not in ('LOWER', 'UPPER'):
            active_sub = 'UPPER'
    if is_primary:
        request.session['active_sub'] = active_sub
        request.session.modified = True

    if not is_admin_view and not class_teacher_scope:
        messages.error(request, "Report cards are available to administrators and assigned class teachers only.")
        return redirect('results_list')

    # Admins see the whole school in every workspace: all published
    # contexts — Primary Grades 1-6 AND Junior School Grades 7-9.
    if is_admin_view:
        context_sub = 'ALL'
    else:
        context_sub = active_sub if is_primary else None
    published_contexts = get_published_contexts_for_user(
        request.user,
        require_class_teacher=True,
        sub_section=context_sub,
    )
    if not is_admin_view and not published_contexts:
        messages.error(request, "No published report cards are available for your class yet.")
        return redirect('results_list')

    # ── Professional ordering: grade -> stream -> newest exam first ──────────
    _sort_and_label_contexts(published_contexts)

    selected_context = get_selected_context(request, published_contexts) if request.GET.get('context') else None
    if not selected_context and published_contexts:
        selected_context = published_contexts[0]

    grade     = selected_context['class_name'] if selected_context else None
    stream    = selected_context['stream'] if selected_context else None
    year      = str(selected_context['year']) if selected_context else None
    term      = selected_context['term'] if selected_context else None
    exam_name = selected_context['exam_name'] if selected_context else None
    assessment = selected_context['assessment_slug'] if selected_context else 'opener'

    # Admins: the active sub-section follows the selected Primary class so
    # other screens stay in step. Junior School contexts leave it untouched.
    if is_admin_view and is_primary and selected_context and grade not in JSS_GRADE_CHOICES:
        active_sub = 'LOWER' if grade in LOWER_PRIMARY_GRADE_CHOICES else 'UPPER'
        request.session['active_sub'] = active_sub
        request.session.modified = True

    school = get_request_school(request)
    # Subject counts follow the SELECTED CONTEXT's grade, so a Junior School
    # pick reports JSS subjects even while the workspace sits on Primary.
    sa_filter = dict(school=school, class_name=grade, stream=stream)
    if selected_context and grade in JSS_GRADE_CHOICES:
        sa_filter['school_section'] = 'JSS'
    elif selected_context and grade in LOWER_PRIMARY_GRADE_CHOICES:
        sa_filter['school_section'] = 'PRIMARY'
        sa_filter['sub_section'] = 'LOWER'
    elif selected_context and grade in PRIMARY_GRADE_CHOICES:
        sa_filter['school_section'] = 'PRIMARY'
        sa_filter['sub_section'] = 'UPPER'
    elif is_lower_primary:
        sa_filter['school_section'] = 'PRIMARY'
        sa_filter['sub_section'] = 'LOWER'
    elif is_primary:
        sa_filter['school_section'] = 'PRIMARY'
        sa_filter['sub_section'] = active_sub
    elif selected_context:
        sa_filter['school_section'] = 'JSS'
    total_required_subjects = SubjectAssignment.all_objects.filter(is_active=True, **sa_filter).values(
        'subject__code'
    ).distinct().count() if selected_context else 0

    context_data = {
        'published_contexts':   published_contexts,
        'selected_context_key': selected_context['context_key'] if selected_context else '',
        'selected_grade':       grade,
        'selected_stream':      stream,
        'selected_year':        year,
        'selected_term':        term,
        'selected_exam':        exam_name,
        'selected_assessment':  assessment,
        'published_subject_count': selected_context['subject_count'] if selected_context else 0,
        'total_required_subjects': total_required_subjects,
        'is_admin_view':        is_admin_view,
        'is_primary':           is_primary,
        'access_label':         'School-wide report cards' if is_admin_view else 'Class teacher report cards',
        'class_teacher_scope':  class_teacher_scope,
        'section':              section,
        'active_sub':           active_sub,
        'section_accent':       (
            ('#305CDE' if grade in JSS_GRADE_CHOICES
             else '#B45309' if grade in LOWER_PRIMARY_GRADE_CHOICES
             else '#00674F')
            if selected_context else
            ('#B45309' if (is_primary and active_sub == 'LOWER') else ('#00674F' if is_primary else '#305CDE'))
        ),
    }

    return render(request, 'students/report_card_lookup.html', context_data)


@login_required(login_url='login')
@never_cache
def report_card_lookup_search(request):
    """HTMX fragment: learner search results for the Find Report page."""
    import re
    from urllib.parse import urlencode

    school = get_request_school(request)
    section = get_request_school_section(request)
    is_admin_view = user_has_main_school_admin_override(request.user)
    teacher = get_teacher_for_user(request.user)
    class_teacher_scope = get_class_teacher_scope(teacher)

    search_type = request.GET.get('search_type', 'adm_no')
    query = request.GET.get('query', '').strip()

    students = Student.all_objects.none()
    error = ''
    total_matches = 0
    if not query:
        error = 'Enter an admission number, name or assessment number to search.'
    elif not school:
        error = 'School context is required.'
    else:
        if search_type == 'name':
            format_ok = bool(re.match(r"^[A-Za-z\s.'-]+$", query))
        else:
            format_ok = bool(re.match(r'^[A-Za-z0-9]+$', query))

        if not format_ok:
            error = 'That search format is not allowed. Use letters for names, numbers for admission numbers.'
        elif not is_admin_view and not class_teacher_scope:
            error = 'Search is available to administrators and assigned class teachers only.'
        else:
            qs = Student.all_objects.filter(school=school, is_active=True)
            if not is_admin_view:
                if section in ('LOWER_PRIMARY', 'PRIMARY'):
                    qs = qs.filter(school_section='PRIMARY')
                    if section == 'LOWER_PRIMARY':
                        qs = qs.filter(class_name__in=LOWER_PRIMARY_GRADE_CHOICES)
                    else:
                        qs = qs.filter(class_name__in=PRIMARY_GRADE_CHOICES)
                elif section == 'JSS':
                    qs = qs.filter(school_section='JSS', class_name__in=JSS_GRADE_CHOICES)
                qs = qs.filter(class_name=class_teacher_scope[0], stream=class_teacher_scope[1])
            if search_type == 'name':
                qs = qs.filter(name__icontains=query)
            elif search_type == 'assessment_no':
                qs = qs.filter(assessment_no__icontains=query)
            else:
                qs = qs.filter(admission_no__icontains=query)
            students = qs.order_by('name')
            total_matches = students.count()
            students = students[:25]

    link_params = urlencode({
        k: v for k, v in {
            'year': request.GET.get('year'),
            'term': request.GET.get('term'),
            'assessment': request.GET.get('assessment'),
        }.items() if v
    })

    return render(request, 'students/partials/report_card_lookup_results.html', {
        'students':     students,
        'query':        query,
        'search_type':  search_type,
        'search_error': error,
        'card_qs':      ('?' + link_params) if link_params else '',
        'result_count': total_matches,
        'truncated':    total_matches > 25,
    })


@login_required(login_url='login')
@never_cache
def report_card_lookup_card(request, student_id):
    """HTMX fragment: one learner's report card, rendered inline on Find Report."""
    from .grading_engine import prefetch_school_grading

    school = get_request_school(request)
    student = Student.all_objects.filter(school=school, id=student_id).first() if school else None
    if not student:
        return render(request, 'students/partials/report_card_lookup_card.html', {
            'lookup_error': 'Learner not found in your school.',
        })
    if not user_can_access_class_stream(request.user, student.class_name, student.stream, require_class_teacher=True):
        return render(request, 'students/partials/report_card_lookup_card.html', {
            'lookup_error': 'You are not allowed to open report cards for this class stream.',
        })

    is_admin_view = user_has_main_school_admin_override(request.user)
    prefetch_school_grading(school)
    context = _build_individual_report_context(request, school, student, is_admin_view)

    # Context mismatch fallback: retry with the latest published assessment
    # for the student's own class stream (school-wide search can surface a
    # learner from a different class than the selected context).
    if not context.get('marks'):
        fallback = _latest_published_context_for_class(school, student)
        if fallback and (
            str(fallback['year']) != str(context.get('selected_year'))
            or fallback['term'] != context.get('selected_term')
            or fallback['exam_name'] != context.get('selected_assessment')
        ):
            g = request.GET.copy()
            g['year'] = str(fallback['year'])
            g['term'] = fallback['term']
            g['assessment'] = fallback['exam_name']
            request.GET = g
            context = _build_individual_report_context(request, school, student, is_admin_view)
            if context.get('marks'):
                context['context_fallback'] = (
                    f"{fallback['class_name']} {fallback['stream']} \u00b7 {fallback['exam_name']} \u00b7 "
                    f"{fallback['term']} {fallback['year']}"
                )

    if not context.get('marks'):
        return render(request, 'students/partials/report_card_lookup_card.html', {
            'lookup_error': f"No published marks found for {student.name} for the selected assessment.",
        })

    return render(request, 'students/partials/report_card_lookup_card.html', context)


@login_required(login_url='login')
@rate_limit("report_download", max_requests=10, window_seconds=60)
def bulk_report_cards(request):
    """
    Renders report cards for a selected batch of students in a single pass.
    Uses prefetch_related for performance and calculates true class position for each.
    """
    school = get_request_school(request)
    if not school:
        messages.error(request, "School context is required.")
        return redirect('report_card_select')

    from .grading_engine import prefetch_school_grading, resolve_scale_fast
    prefetch_school_grading(school)

    student_ids   = [sid for sid in request.GET.get('ids', '').split(',') if sid]
    year          = request.GET.get('year', datetime.date.today().year)
    term          = request.GET.get('term', 'Term 1')
    assessment    = request.GET.get('assessment', 'opener')

    # Term-date fallback for closing / opening dates
    _term_closing, _term_opening = resolve_term_dates(school, int(year), term)

    selected_students_base = Student.all_objects.filter(id__in=student_ids, school=school)
    sample = selected_students_base.first()
    if not sample:
        messages.error(request, "No valid students selected.")
        return redirect('report_card_select')
    # Resolve assessment to the Exam's REAL name (same as the save path) so a
    # slug/label/missing param can never mismatch the stored marks/comments.
    from .faculty import resolve_exam_type_name
    db_assessment = resolve_exam_type_name(
        school, int(year) if year else None, term, assessment,
        section=sample.school_section,
    )
    if not user_can_access_class_stream(request.user, sample.class_name, sample.stream, require_class_teacher=True):
        messages.error(request, "You are not allowed to print bulk report cards for this class stream.")
        return redirect('report_card_select')
    selected_students_base = selected_students_base.filter(
        class_name=sample.class_name,
        stream=sample.stream,
    )
    if selected_students_base.count() != len(student_ids):
        messages.error(request, "All selected students must belong to the same class stream.")
        return redirect('report_card_select')

    is_primary = sample.school_section == 'PRIMARY'
    is_lower_primary = (sample.school_section == 'PRIMARY' and sample.sub_section == 'LOWER')
    is_admin_view = user_has_main_school_admin_override(request.user)
    from ..models import Subject

    published_subject_codes = set()
    if sample:
        published_subject_codes = get_published_subject_codes(
            sample.class_name,
            sample.stream,
            year,
            term,
            db_assessment,
            sub_section=sample.sub_section if is_primary else None,
            is_admin=is_admin_view,
        )
    published_subjects_qs = Subject.all_objects.filter(school=school, code__in=published_subject_codes)
    if is_lower_primary:
        subject_mapping = LOWER_PRIMARY_SUBJECT_NAMES
    elif is_primary:
        subject_mapping = PRIMARY_SUBJECT_NAMES
    else:
        subject_mapping = {s.code: s.name for s in published_subjects_qs}

    # ── Single flat mark query (no ORM Prefetch, no N+1) ──
    all_marks_bulk = Mark.all_objects.filter(
        school=school,
        year=year,
        term=term,
        exam_type=db_assessment,
        subject__in=published_subjects_qs,
        school_section=sample.school_section,
        class_name=sample.class_name,
        stream=sample.stream,
    ).select_related('subject').order_by('subject', '-date_recorded', '-id')

    marks_by_student_bulk = {}
    for mark in all_marks_bulk:
        marks_by_student_bulk.setdefault(mark.student_id, []).append(mark)

    selected_students = list(selected_students_base)

    if not selected_students:
        return render(request, 'students/report_card.html', {
            'student_marks_list': [],
            'class_count': 0,
            'view_mode': 'bulk',
            'show_mobile_shell': False,
            'show_header': True,
            'show_control_panel': False,
            'is_async': False,
        })

    # ── Read from ExamSummary cache (populated by Celery task on Publish) ──
    from ..models import ExamSummary
    summaries_qs = ExamSummary.all_objects.filter(
        school=school,
        class_name=sample.class_name,
        year=year,
        term=term,
        exam_name=db_assessment,
        school_section=sample.school_section,
        sub_section=sample.sub_section,
    ).filter(enrolled_or_graduated_q())
    # Grade-wide map: student_id → ExamSummary
    all_summaries = {s.student_id: s for s in summaries_qs}
    total_class_count = len(all_summaries)

    # Grade-wide rank: sort ALL summaries by total_marks DESC, total_points DESC
    grade_sorted = sorted(summaries_qs, key=lambda s: (-s.total_marks, -s.total_points))
    grade_rank_map = {s.student_id: rank for rank, s in enumerate(grade_sorted, start=1)}

    # Class average per subject — cached in Redis for 1 hour
    class_avg_map = get_cached_class_averages(
        school, sample.class_name, sample.stream,
        year, term, db_assessment, published_subjects_qs,
    )

    grade_descriptors = resolve_scale_fast(school.pk, sample.school_section, sample.sub_section) if sample else []
    max_points_per_subj = max((e['points'] for e in grade_descriptors), default=(4 if is_primary else 8))

    # Teacher map for this class
    teacher_map = {
        a.subject.code: (a.teacher_profile.get_full_title() if a.teacher_profile else '—')
        for a in SubjectAssignment.all_objects.filter(
            school=school,
            class_name=sample.class_name, stream=sample.stream, is_active=True
        ).select_related('teacher_profile__user', 'subject')
    }

    # Class teacher for this class/stream — exact assigned_task match,
    # active teachers only (bulk is enforced single-class above).
    ct_q = resolve_class_teacher(school, sample.class_name, sample.stream)
    class_teacher_name = ct_q.get_full_title() if ct_q else ""
    class_teacher_signature = ct_q.signature.url if (ct_q and ct_q.signature) else ""

    master_comment = fetch_class_teacher_comment(
        school, year, term, db_assessment,
        grade=sample.class_name, stream=sample.stream,
    )

    school_ht_comment = fetch_school_ht_comment(
        school, year, term, db_assessment, section=sample.school_section,
    )

    student_marks_list = []
    for student in selected_students:
        marks        = sorted(marks_by_student_bulk.get(student.id, []), key=lambda m: SUBJECT_DISPLAY_ORDER.get(m.subject.code, 99))

        # Read from ExamSummary cache
        summary = all_summaries.get(student.id)
        if summary:
            total_marks  = summary.total_marks
            total_points = summary.total_points
            assessed_subjects = summary.subject_count
        else:
            # FIXED: Use safe in-memory list operations instead of QuerySet aggregations
            valid_scores = [m.score for m in marks if m.score is not None]
            valid_points = [m.points for m in marks if m.points is not None]
            total_marks = sum(valid_scores)
            total_points = sum(valid_points)
            assessed_subjects = len(valid_scores) if len(valid_scores) > 0 else 1

        for mark in marks:
            mark.subject_name = subject_mapping.get(mark.subject.code, mark.subject.code)
            mark.teacher_name = teacher_map.get(mark.subject.code, '—')
            if is_primary and not mark.is_absent:
                pct = mark.score or 0
                mark.performance_level, mark.points = _get_primary_performance(pct, school=school, section=student.school_section, sub_section=student.sub_section)
            class_avg = class_avg_map.get(mark.subject.code)
            mark.class_average = class_avg
            if class_avg is not None and mark.score is not None and not mark.is_absent:
                mark.deviation = round(mark.score - class_avg, 1)
            else:
                mark.deviation = None

        mean_points       = round(total_points / assessed_subjects, 1) if assessed_subjects else 0
        max_total_marks   = assessed_subjects * 100
        max_total_points  = assessed_subjects * max_points_per_subj

        from .constants import (
            SUBJECT_SHORT_MAP as _JSS_SHORT2,
            PRIMARY_SUBJECT_SHORT_MAP as _PRI_SHORT2,
            LOWER_PRIMARY_SUBJECT_SHORT_MAP as _LOWER_PRI_SHORT2,
        )
        _short2 = (
            {**_LOWER_PRI_SHORT2, **_PRI_SHORT2} if is_primary else _JSS_SHORT2
        )
        chart_data_json = json.dumps({
            'labels':       [m.subject_name for m in marks if not m.is_absent],
            'short_labels': [_short2.get(m.subject.code, m.subject_name) for m in marks if not m.is_absent],
            'student':      [m.score for m in marks if not m.is_absent],
            'class_avg':    [class_avg_map.get(m.subject.code, 0) for m in marks if not m.is_absent],
            'student_name': student.name.split()[0] if student.name else 'Student',
            'class_name':   f"{student.class_name} {student.stream}".strip(),
        })

        position = grade_rank_map.get(student.id, 0)  # Stream-specific rank from ExamSummary

        overall_plv          = summary.overall_plv if summary else ('-' if assessed_subjects == 0 else calculate_primary_plv(total_marks, assessed_subjects, sub_section=sample.sub_section, school=school, section=sample.school_section) if sample.school_section == 'PRIMARY' else calculate_report_plv(total_points, total_marks, school=school, section=sample.school_section))
        class_teacher_remark = ""
        headteacher_comment = ""
        closing_date = None
        opening_date = None

        if master_comment and overall_plv not in ('', '-'):
            live_ct = extract_ct_remark(master_comment, overall_plv)
            if live_ct:
                class_teacher_remark = live_ct
            elif marks and marks[0].frozen_class_teacher_comment:
                class_teacher_remark = marks[0].frozen_class_teacher_comment

        if school_ht_comment and overall_plv not in ('', '-'):
            live_ht = extract_ht_remark(school_ht_comment, overall_plv)
            if live_ht:
                headteacher_comment = live_ht
            elif marks and marks[0].frozen_headteacher_comment:
                headteacher_comment = marks[0].frozen_headteacher_comment

        if master_comment:
            closing_date = master_comment.closing_date
            opening_date = master_comment.opening_date
        if not closing_date and marks and marks[0].frozen_closing_date:
            closing_date = marks[0].frozen_closing_date
        if not opening_date and marks and marks[0].frozen_opening_date:
            opening_date = marks[0].frozen_opening_date
        if not closing_date and _term_closing:
            closing_date = _term_closing
        if not opening_date and _term_opening:
            opening_date = _term_opening

        student_marks_list.append({
            'student':             student,
            'marks':               marks,
            'total_marks':         total_marks,
            'total_points':        total_points,
            'overall_plv':         overall_plv,
            'mean_points':         mean_points,
            'mean_points_max':     max_points_per_subj,
            'max_total_marks':     max_total_marks,
            'max_total_points':    max_total_points,
            'grade_descriptors':   grade_descriptors,
            'chart_data_json':     chart_data_json,
            'class_teacher_remark': class_teacher_remark,
            'class_teacher_name':   class_teacher_name,
            'class_teacher_signature': class_teacher_signature,
            'headteacher_comment': headteacher_comment,
            'headteacher_signature': school.headteacher_signature.url if getattr(school, 'headteacher_signature', None) else '',
            'closing_date':        closing_date,
            'opening_date':        opening_date,
            'position':            position,
            'class_count':         total_class_count,
        })

    student_marks_list.sort(key=lambda x: (x['position'] == 0, x['position']))

    section_colors = {
        'JSS':           '#305CDE',
        'PRIMARY':       '#00674F',
        'LOWER_PRIMARY': '#B45309',
    }
    if is_lower_primary:
        section_accent = section_colors['LOWER_PRIMARY']
    elif is_primary:
        section_accent = section_colors['PRIMARY']
    else:
        section_accent = section_colors['JSS']

    return render(request, 'students/report_card.html', {
        'student_marks_list': student_marks_list,
        'selected_year':      year,
        'selected_term':      term,
        # Real Exam.name only — a custom print_label is display-only and must
        # never overwrite this (it used to leak into the Download-PDF / bulk
        # links as the `assessment` param, matching no exam → empty PDF).
        'selected_assessment': db_assessment,
        'selected_assessment_raw': db_assessment,
        'print_label':        request.GET.get('print_label', '').strip(),
        'selected_grade':     sample.class_name if sample else '',
        'selected_stream':    sample.stream if sample else '',
        'class_count':        total_class_count,
        'closing_date':       (master_comment.closing_date if master_comment and master_comment.closing_date else None) or _term_closing,
        'opening_date':       (master_comment.opening_date if master_comment and master_comment.opening_date else None) or _term_opening,
        'section_accent':     section_accent,
        'view_mode':          'bulk',
        'show_mobile_shell':  False,
        'show_header':        True,
        'show_control_panel': False,
        'is_async':           False,
    })


@login_required(login_url='login')
def report_card_poll_status(request):
    """
    AJAX endpoint for polling report card generation status.
    Returns JSON with {ready: bool, loaded: int, total: int, html: str}.
    """
    from django.http import JsonResponse

    school = get_request_school(request)
    if not school:
        return JsonResponse({'error': 'School context required'}, status=400)

    # For now, report cards are generated synchronously, so always ready
    # This endpoint can be extended later for async Celery-based generation
    return JsonResponse({
        'ready': True,
        'loaded': 0,
        'total': 0,
        'html': '',
    })


def _build_merit_list_from_snapshots(
    request, school, grade, stream, exam,
    snapshots, actual_streams, is_combined,
    force_live=False,
):
    """Build merit list context from pre-computed snapshots (fast path).

    Matches the live computation path exactly:
    - PLV recomputed from total_marks (not read from ExamSummary)
    - Gender analysis merged across all snapshots for combined streams
    - Grade breakdown computed from snapshot student_data (no DB hit)
    - total_score uses raw accumulated sum
    - active_sub resolved identically to live path
    """
    from .constants import (
        ORDERED_LEVELS, PRIMARY_PERF_LEVELS,
        PRIMARY_SUBJECT_SHORT_MAP, SUBJECT_SHORT_MAP,
        LOWER_PRIMARY_SUBJECT_SHORT_MAP, sort_subjects,
    )
    from .helpers import get_performance_level
    from .exams import _get_primary_performance
    from ..models import Student, ExamResultSnapshot, Stream
    from django.core.cache import cache

    # The grade — not the exam row — defines the section for a class-scoped
    # view: a whole-school exam carries a single school_section/sub_section
    # that cannot classify every grade, while ExamSummary rows are keyed to
    # the grade's section (Grades 1-3 PRIMARY/LOWER, 4-6 PRIMARY/UPPER,
    # 7-9 JSS). Deriving it from the exam made totals/gender lookups miss
    # the summaries and silently fall back to marks (snap ≠ live).
    if grade in LOWER_PRIMARY_GRADE_CHOICES:
        section = 'PRIMARY'
        active_sub = 'LOWER'
    elif grade in PRIMARY_GRADE_CHOICES:
        section = 'PRIMARY'
        active_sub = 'UPPER'
    else:
        section = 'JSS'
        active_sub = None
    is_lower_primary = section == 'LOWER_PRIMARY'
    is_primary = section == 'PRIMARY' or is_lower_primary

    if is_lower_primary or (is_primary and active_sub == 'LOWER'):
        subject_map = LOWER_PRIMARY_SUBJECT_SHORT_MAP
    elif is_primary:
        subject_map = PRIMARY_SUBJECT_SHORT_MAP
    else:
        subject_map = SUBJECT_SHORT_MAP

    active_levels = PRIMARY_PERF_LEVELS if is_primary else ORDERED_LEVELS

    # ── Load ALL snapshots for this grade (not just current stream) ─────
    # Grade breakdown and gender analysis need data from all streams.
    all_streams = sorted(set(
        Stream.all_objects.filter(school=school, grade__name=grade)
        .values_list('name', flat=True)
    )) if not actual_streams else actual_streams
    # For single-stream view, still load all streams for grade breakdown
    all_snapshots = []
    for s_name in all_streams:
        snap = ExamResultSnapshot.get_latest(
            school, exam.term, exam.year, exam.name, grade, s_name,
        )
        if snap:
            all_snapshots.append(snap)

    # Merge published subjects across the snapshots that belong to the
    # current view (all streams when Combined, the selected stream only
    # otherwise) so the Class Grade Summary matches the broadsheet body.
    # Entries/distribution are SUMMED and teacher names joined — taking the
    # first snapshot wholesale hid every other stream's marks and teachers.
    _view_streams = set(actual_streams or all_streams) if is_combined else {stream}
    merged_subjects = {}
    for snap in all_snapshots:
        if snap.stream not in _view_streams:
            continue
        for code, data in (snap.broadsheet_data or {}).items():
            m = merged_subjects.get(code)
            if m is None:
                m = {
                    **data,
                    'distribution': dict(data.get('distribution') or {}),
                    '_teachers': [],
                }
                merged_subjects[code] = m
            else:
                prev_n = m.get('student_count') or 0
                new_n = data.get('student_count') or 0
                m['student_count'] = prev_n + new_n
                m['absent_count'] = (m.get('absent_count') or 0) + (data.get('absent_count') or 0)
                m['total_score'] = (m.get('total_score') or 0) + (data.get('total_score') or 0)
                for lvl, cnt in (data.get('distribution') or {}).items():
                    m['distribution'][lvl] = m['distribution'].get(lvl, 0) + (cnt or 0)
                if new_n:
                    if prev_n:
                        m['highest'] = max(m.get('highest') or 0, data.get('highest') or 0)
                        m['lowest'] = min(m.get('lowest') or 100, data.get('lowest') or 100)
                    else:
                        m['highest'] = data.get('highest') or 0
                        m['lowest'] = data.get('lowest') or 0
            t_name = (data.get('teacher_name') or '').strip()
            if t_name and t_name not in m['_teachers']:
                m['_teachers'].append(t_name)
    # Finalize merged rows: means from raw sums, teachers joined, temp keys out
    for m in merged_subjects.values():
        _teachers = m.pop('_teachers', [])
        _n = m.get('student_count') or 0
        if _n > 0:
            m['mean_score'] = round((m.get('total_score') or 0) / _n, 2)
            m['class_average'] = m['mean_score']
        if _teachers:
            m['teacher_name'] = ', '.join(_teachers)
        elif not m.get('teacher_name'):
            m['teacher_name'] = ''

    published_subjects = sort_subjects([
        (code, subject_map.get(code, data.get('subject_name', code)))
        for code, data in merged_subjects.items()
    ])

    # Merge student data across all snapshots (for grade breakdown)
    # JSON serialization stores keys as strings; convert to int for lookup
    all_student_data = {}
    for snap in all_snapshots:
        for k, v in snap.report_card_data.items():
            all_student_data[int(k)] = v

    # ── Broadsheet rows (filtered to current stream only) ──────────────
    students = Student.all_objects.filter(
        school=school, class_name=grade,
        stream__in=actual_streams if is_combined else [stream],
        is_active=True,
    ).order_by('admission_no')

    broadsheet = []
    for student in students:
        s_data = all_student_data.get(student.id, {})
        if not s_data:
            continue

        total_marks = s_data.get('total_marks', 0)

        # Recompute PLV from total_marks (matches live path exactly)
        total_level, total_pts = get_performance_level(
            total_marks,
            sub_section=active_sub,
            is_total_calculation=True,
            school=school,
            section=section,
        )

        marks = s_data.get('marks', {})
        row_scores = []
        for code, short in published_subjects:
            m = marks.get(code)
            if m:
                row_scores.append({'score': m['score'], 'level': m['level'], 'subject_id': m.get('subject_id')})
            else:
                row_scores.append({'score': '-', 'level': '-', 'subject_id': None})

        broadsheet.append({
            'student': student,
            'scores': row_scores,
            'tps': s_data.get('total_points', 0),
            'total': total_marks,
            'plv': total_level,
        })

    broadsheet.sort(key=lambda x: (-x['total'], -x['tps']))
    for i, row in enumerate(broadsheet, start=1):
        row['position'] = i

    # ── Analysis rows from snapshot subject_data ───────────────────────
    analysis_rows = []
    for code, short in published_subjects:
        data = merged_subjects.get(code, {})
        analysis_rows.append({
            'short': short,
            'entries': data.get('student_count', 0),
            'total_score': data.get('total_score', 0),
            'mean_score': data.get('mean_score', data.get('class_average', 0)),
            'mean_points': data.get('mean_points', 0),
            'performance_text': '—',
            'distribution': data.get('distribution', {lvl: 0 for lvl in active_levels}),
            'teacher_name': data.get('teacher_name', '—'),
        })
        if analysis_rows[-1]['entries'] > 0:
            if is_primary:
                txt, pts = _get_primary_performance(
                    analysis_rows[-1]['mean_score'], school=school, section=section,
                    sub_section=active_sub,
                )
            else:
                txt, pts = get_performance_level(
                    analysis_rows[-1]['mean_score'],
                    sub_section=active_sub,
                    school=school, section=section,
                )
            analysis_rows[-1]['performance_text'] = txt
            analysis_rows[-1]['mean_points'] = round(pts, 4)

    # ── Grade breakdown from snapshot student_data (no DB hit) ─────────
    grade_breakdown_rows = []
    seen_streams = sorted(set(
        s_data.get('stream', '') for s_data in all_student_data.values()
    ))
    ov_entries = 0
    ov_total_marks = 0
    ov_total_subj_count = 0
    ov_dist = {lvl: 0 for lvl in active_levels}

    for s_name in seen_streams:
        entries = 0
        total_marks = 0
        total_subj_count = 0
        dist = {lvl: 0 for lvl in active_levels}
        for s_data in all_student_data.values():
            if s_data.get('stream', '') != s_name:
                continue
            tm = s_data.get('total_marks', 0)
            tp = s_data.get('total_points', 0)
            entries += 1
            total_marks += tm
            total_subj_count += s_data.get('subject_count', 0)
            plv = (s_data.get('overall_plv') or '-').strip().upper()
            if plv not in dist:
                # Missing/'-' PLV — derive it (band zero totals at 0) so
                # ENTRIES always equals the distribution sum.
                if tm == 0 and tp == 0:
                    plv = (get_performance_level(
                        0, sub_section=active_sub, is_total_calculation=True,
                        school=school, section=section,
                    )[0] or '-').strip().upper()
                elif is_primary:
                    plv = (calculate_primary_plv(
                        tm, s_data.get('subject_count') or 0,
                        sub_section=active_sub, school=school, section=section,
                    ) or '-').strip().upper()
                else:
                    plv = (calculate_report_plv(
                        tp, tm, sub_section=active_sub,
                        school=school, section=section,
                    ) or '-').strip().upper()
            if plv in dist:
                dist[plv] += 1

        mean_m = round(total_marks / total_subj_count, 1) if total_subj_count else 0
        mean_p = round(
            sum(s_data.get('mean_points', 0) for s_data in all_student_data.values()
                if s_data.get('stream', '') == s_name)
            / entries, 4
        ) if entries else 0
        if entries:
            if is_primary:
                plv_txt, _ = _get_primary_performance(mean_m, school=school, section=section, sub_section=active_sub)
            else:
                plv_txt, _ = get_performance_level(mean_m, sub_section=active_sub, school=school, section=section)
        else:
            plv_txt = '—'
        grade_breakdown_rows.append({
            'label': f'{grade} {s_name}', 'dist': dist, 'entries': entries,
            'mean_score': mean_m, 'mean_points': mean_p, 'performance_text': plv_txt,
        })
        ov_entries += entries
        ov_total_marks += total_marks
        ov_total_subj_count += total_subj_count
        for lvl in active_levels:
            ov_dist[lvl] += dist[lvl]

    ov_mean = round(ov_total_marks / ov_total_subj_count, 1) if ov_total_subj_count else 0
    ov_pts = round(
        sum(s_data.get('mean_points', 0) for s_data in all_student_data.values())
        / ov_entries, 4
    ) if ov_entries else 0
    if ov_entries:
        if is_primary:
            ov_plv, _ = _get_primary_performance(ov_mean, school=school, section=section, sub_section=active_sub)
        else:
            ov_plv, _ = get_performance_level(ov_mean, sub_section=active_sub, school=school, section=section)
    else:
        ov_plv = '—'
    grade_breakdown_rows.append({
        'label': grade, 'dist': ov_dist, 'entries': ov_entries,
        'mean_score': ov_mean, 'mean_points': ov_pts, 'performance_text': ov_plv, 'is_overall': True,
    })

    # ── Gender rows — merged across ALL snapshots ──────────────────────
    merged_gender = {}
    for snap in all_snapshots:
        for gender_label in ['Girls', 'Boys']:
            gd = snap.analysis_data.get('gender_analysis', {}).get(gender_label, {})
            if gender_label not in merged_gender:
                merged_gender[gender_label] = {
                    'dist': {lvl: 0 for lvl in active_levels},
                    'entries': 0,
                    'total_marks': 0,
                    'total_subj_count': 0,
                    'pts_sum': 0,
                }
            mg = merged_gender[gender_label]
            mg['entries'] += gd.get('entries', 0)
            for lvl in active_levels:
                mg['dist'][lvl] += gd.get('dist', {}).get(lvl, 0)

    gender_rows = []
    for gender_label in ['Girls', 'Boys']:
        mg = merged_gender.get(gender_label, {'dist': {lvl: 0 for lvl in active_levels}, 'entries': 0})
        g_mean = 0
        g_plv = '—'
        # Recompute from student_data for accuracy
        g_entries = 0
        g_total_marks = 0
        g_total_subj_count = 0
        g_dist = {lvl: 0 for lvl in active_levels}
        for s_data in all_student_data.values():
            g_key = 'Female' if gender_label == 'Girls' else 'Male'
            if s_data.get('gender', '') != g_key:
                continue
            # Scope to the streams shown in this view — grade-wide totals
            # leaked into single-stream Gender Summary rows before.
            if is_combined:
                if s_data.get('stream', '') not in (actual_streams or []):
                    continue
            else:
                if s_data.get('stream', '') != stream:
                    continue
            tm = s_data.get('total_marks', 0)
            tp = s_data.get('total_points', 0)
            g_entries += 1
            g_total_marks += tm
            g_total_subj_count += s_data.get('subject_count', 0)
            plv = (s_data.get('overall_plv') or '-').strip().upper()
            if plv not in g_dist:
                # Missing/'-' PLV — derive it (band zero totals at 0) so
                # ENTRIES always equals the distribution sum.
                if tm == 0 and tp == 0:
                    plv = (get_performance_level(
                        0, sub_section=active_sub, is_total_calculation=True,
                        school=school, section=section,
                    )[0] or '-').strip().upper()
                elif is_primary:
                    plv = (calculate_primary_plv(
                        tm, s_data.get('subject_count') or 0,
                        sub_section=active_sub, school=school, section=section,
                    ) or '-').strip().upper()
                else:
                    plv = (calculate_report_plv(
                        tp, tm, sub_section=active_sub,
                        school=school, section=section,
                    ) or '-').strip().upper()
            if plv in g_dist:
                g_dist[plv] += 1
        g_mean = round(g_total_marks / g_total_subj_count, 1) if g_total_subj_count else 0
        g_pts = round(
            sum(s_data.get('mean_points', 0) for s_data in all_student_data.values()
                if s_data.get('gender', '') == ('Female' if gender_label == 'Girls' else 'Male')
                and ((s_data.get('stream', '') in (actual_streams or [])) if is_combined
                     else s_data.get('stream', '') == stream))
            / g_entries, 4
        ) if g_entries else 0
        if g_entries:
            if is_primary:
                g_plv, _ = _get_primary_performance(g_mean, school=school, section=section, sub_section=active_sub)
            else:
                g_plv, _ = get_performance_level(g_mean, sub_section=active_sub, school=school, section=section)
        gender_rows.append({
            'label': gender_label,
            'dist': g_dist,
            'entries': g_entries,
            'mean_score': g_mean,
            'mean_points': g_pts,
            'performance_text': g_plv,
        })

    # Section accent — grade-based for both paths (mirrors the live path)
    section_colors = {'JSS': '#305CDE', 'PRIMARY': '#00674F', 'LOWER_PRIMARY': '#B45309'}
    if grade in LOWER_PRIMARY_GRADE_CHOICES:
        section_accent = section_colors['LOWER_PRIMARY']
        section_key = 'lower'
    elif grade in PRIMARY_GRADE_CHOICES:
        section_accent = section_colors['PRIMARY']
        section_key = 'primary'
    else:
        section_accent = section_colors['JSS']
        section_key = 'jss'

    result = {
        'broadsheet': broadsheet,
        'published_subjects': published_subjects,
        'ordered_levels': active_levels,
        'student_count': len(broadsheet),
        'selected_year': exam.year,
        'selected_term': exam.term,
        'selected_exam': exam.name,
        'is_primary': is_primary,
        'analysis_rows': analysis_rows,
        'grade_breakdown_rows': grade_breakdown_rows,
        'gender_rows': gender_rows,
        'section_accent': section_accent,
        'section_key': section_key,
    }

    # Cache result in Redis for 5 minutes
    if not force_live:
        _safe_g = str(grade).replace(" ", "_") if grade else ""
        _safe_s = str(stream).replace(" ", "_") if stream else ""
        cache_key = f'merit_list:{school.pk}:{_safe_g}:{_safe_s}:{exam.id}'
        cache.set(cache_key, result, 300)

    return result


def build_broadsheet_for_merit_list(request, school, grade, stream, exam, force_live=False):
    """
    Build the broadsheet data for the inline merit list display.
    Returns dict with broadsheet, published_subjects, ordered_levels, etc.
    Result is cached in Redis for 5 minutes. Set force_live=True to skip cache.
    """
    from .constants import (
        ORDERED_LEVELS,
        PRIMARY_PERF_LEVELS,
        PRIMARY_SUBJECT_SHORT_MAP,
        SUBJECT_SHORT_MAP,
        LOWER_PRIMARY_SUBJECT_SHORT_MAP,
        sort_subjects,
    )
    from .exams import _get_primary_performance
    from .helpers import (
        calculate_primary_plv,
        calculate_report_plv,
        get_performance_level,
        get_published_subject_codes,
        user_has_main_school_admin_override,
    )
    from ..models import ExamSummary, Subject, ExamResultSnapshot
    from django.core.cache import cache

    is_admin_view = user_has_main_school_admin_override(request.user)
    # Grade, not exam row, defines section/active_sub for a class-scoped view
    # (whole-school exams carry one section that cannot classify every grade).
    if grade in LOWER_PRIMARY_GRADE_CHOICES:
        section = 'PRIMARY'
        active_sub = 'LOWER'
    elif grade in PRIMARY_GRADE_CHOICES:
        section = 'PRIMARY'
        active_sub = 'UPPER'
    else:
        section = 'JSS'
        active_sub = None
    is_lower_primary = section == 'LOWER_PRIMARY'
    is_primary = section == 'PRIMARY' or is_lower_primary
    is_combined = stream == 'Combined' or not stream

    # ── Publish gate: no published submissions → no merit list ──────────
    # The exam dropdown already hides unpublished exams, but a crafted URL
    # or a stale Redis key must not resurrect them. Require at least one
    # formally published MarkSubmission for this (grade, exam) before any
    # cache/snapshot/live path runs.
    from ..models import MarkSubmission as _MS
    from django.db.models import Q as _Q
    _pub_gate = _Q(
        school=school,
        year=exam.year,
        term=exam.term,
        exam_name=exam.name,
        class_name=grade,
        status='published',
    )
    if stream and stream != 'Combined':
        _pub_gate &= _Q(stream=stream)
    if not _MS.all_objects.filter(_pub_gate).exists():
        return {
            'broadsheet': [],
            'published_subjects': [],
            'ordered_levels': [],
            'analysis_rows': [],
            'student_count': 0,
            'year': exam.year,
            'term': exam.term,
            'selected_assessment': exam.name,
            'selected_assessment_raw': exam.name,
            'selected_grade': grade,
            'selected_stream': stream,
            'exam_not_published': True,
            'section_accent': '#305CDE',
            'grade_descriptors': [],
            'max_points_per_subj': 8,
            'sample_school_section': 'JSS',
            'sample_sub_section': None,
            'boys_count': 0,
            'girls_count': 0,
            'stream_average': 0,
            'gender_analysis': {},
            'class_count': 0,
            'closing_date': None,
            'opening_date': None,
        }

    # Resolve actual streams for Combined / no-stream mode
    actual_streams = []
    if is_combined:
        from ..models import Stream
        actual_streams = list(
            Stream.all_objects.filter(school=school, grade__name=grade)
            .values_list('name', flat=True).order_by('name')
        )

    # ── Try Redis cache first ──────────────────────────────────────────
    if not force_live:
        _safe_g = str(grade).replace(" ", "_") if grade else ""
        _safe_s = str(stream).replace(" ", "_") if stream else ""
        cache_key = f'merit_list:{school.pk}:{_safe_g}:{_safe_s}:{exam.id}'
        try:
            cached = cache.get(cache_key)
        except Exception:
            cached = None
        if cached is not None:
            return cached

    # ── Prefer pre-built snapshots when they cover every stream ───────
    # Snapshots carry report_card_data (gender/stream/totals/PLV) so grade
    # breakdown + gender summary never depend on the Celery ExamSummary task.
    if not force_live:
        from ..models import ExamResultSnapshot, Stream
        _grade_streams = list(
            Stream.all_objects.filter(school=school, grade__name=grade)
            .values_list('name', flat=True).order_by('name')
        )
        _snap_streams = actual_streams or _grade_streams
        _snaps = []
        for _s_name in _snap_streams:
            _s = ExamResultSnapshot.get_latest(
                school, exam.term, exam.year, exam.name, grade, _s_name,
            )
            if not _s:
                _snaps = []
                break
            _snaps.append(_s)
        if _snaps:
            snap_ctx = _build_merit_list_from_snapshots(
                request, school, grade, stream, exam,
                _snaps, _snap_streams, is_combined,
                force_live=True,  # already checked Redis above
            )
            if snap_ctx and snap_ctx.get('student_count', 0) > 0:
                if not force_live:
                    _safe_g = str(grade).replace(" ", "_") if grade else ""
                    _safe_s = str(stream).replace(" ", "_") if stream else ""
                    cache.set(
                        f'merit_list:{school.pk}:{_safe_g}:{_safe_s}:{exam.id}',
                        snap_ctx, 300,
                    )
                return snap_ctx

    # ── Fallback: live computation ─────────────────────────────────────

    # active_sub was resolved grade-based at function start.

    if is_lower_primary or (is_primary and active_sub == 'LOWER'):
        subject_map = LOWER_PRIMARY_SUBJECT_SHORT_MAP
    elif is_primary:
        subject_map = PRIMARY_SUBJECT_SHORT_MAP
    else:
        subject_map = SUBJECT_SHORT_MAP

    active_levels = PRIMARY_PERF_LEVELS if is_primary else ORDERED_LEVELS
    if is_combined:
        # Union published subjects across all streams
        published_subject_codes = set()
        for s_name in actual_streams:
            published_subject_codes |= get_published_subject_codes(
                grade, s_name, exam.year, exam.term, exam.name,
                sub_section=active_sub if is_primary else None,
                is_admin=is_admin_view,
                require_published=True,
            )
    else:
        published_subject_codes = get_published_subject_codes(
            grade, stream, exam.year, exam.term, exam.name,
            sub_section=active_sub if is_primary else None,
            is_admin=is_admin_view,
            require_published=True,
        )
    published_subjects_qs = Subject.all_objects.filter(school=school, code__in=published_subject_codes)
    subject_label_map = {
        s.code: (subject_map.get(s.code) or s.name or s.code)
        for s in published_subjects_qs
    }
    published_subjects = sort_subjects([
        (code, subject_label_map.get(code, subject_map.get(code, code)))
        for code in published_subject_codes
    ])

    # Read ExamSummary cache
    if is_lower_primary:
        db_section = 'PRIMARY'
        db_sub = 'LOWER'
    elif is_primary:
        db_section = 'PRIMARY'
        db_sub = active_sub
    else:
        db_section = 'JSS'
        db_sub = None
    summaries_qs = ExamSummary.all_objects.filter(
        school=school,
        class_name=grade,
        year=exam.year,
        term=exam.term,
        exam_name=exam.name,
        school_section=db_section,
    ).filter(enrolled_or_graduated_q())
    if db_sub:
        summaries_qs = summaries_qs.filter(sub_section=db_sub)
    else:
        summaries_qs = summaries_qs.filter(Q(sub_section__isnull=True) | Q(sub_section=''))
    totals_map = {s.student_id: s for s in summaries_qs.select_related('student')}

    all_marks = Mark.all_objects.filter(
        school=school,
        class_name=grade,
        stream__in=actual_streams if is_combined else [stream],
        year=exam.year, term=exam.term, exam_type=exam.name,
        subject__in=published_subjects_qs,
    ).select_related('subject').order_by('subject', '-date_recorded', '-id')

    marks_by_student = {}
    for mark in all_marks:
        marks_by_student.setdefault(mark.student_id, []).append(mark)
    for _sid in marks_by_student:
        marks_by_student[_sid] = dedup_marks_latest_by_code(marks_by_student[_sid])
    deduped_marks = [m for _lst in marks_by_student.values() for m in _lst]

    students = cohort_roster(
        school, grade,
        actual_streams if is_combined else [stream],
        exam.year,
        ids=set(marks_by_student) | set(totals_map),
    ).order_by('admission_no')

    broadsheet = []
    for student in students:
        student_marks = marks_by_student.get(student.id, [])
        marks_dict = {}
        for mark in student_marks:
            marks_dict.setdefault(mark.subject.code, mark)

        t = totals_map.get(student.id)
        total_marks = t.total_marks if t else 0
        total_points = t.total_points if t else 0

        if not t:
            # No ExamSummary row — aggregate exactly like
            # build_exam_result_snapshot (published, deduped, non-absent
            # marks) so live rows match the snapshot path. A zero summary
            # must stay zero: the snapshot prefers ExamSummary over marks.
            total_marks = sum(m.score for m in student_marks if m.score is not None and not m.is_absent)
            total_points = sum(m.points for m in student_marks if m.points is not None and not m.is_absent)

        row_scores = []
        for code, short in published_subjects:
            m = marks_dict.get(code)
            if m and m.score is not None:
                if m.is_absent:
                    row_scores.append({'score': 'AB', 'level': 'AB', 'subject_id': m.subject_id})
                else:
                    if is_primary:
                        level, _ = _get_primary_performance(
                            m.score,
                            school=school,
                            section=section,
                            sub_section=active_sub if is_primary else None,
                            subject_id=m.subject_id,
                        )
                    else:
                        # Subject-specific scale is honored by passing the live subject_id;
                        # resolve_scale_fast falls back to the general row automatically.
                        # Pass school=school, section=section explicitly — thread-local
                        # ContextVar is 'BOTH' for admin users and never matches a cached key.
                        level, _ = get_performance_level(
                            m.score,
                            sub_section=active_sub,
                            subject_id=m.subject_id,
                            school=school,
                            section=section,
                        )
                    row_scores.append({'score': m.score, 'level': level, 'subject_id': m.subject_id})
            else:
                row_scores.append({'score': '-', 'level': '-', 'subject_id': None})

        # PLV column uses the broadsheet's `total_scale` (aggregated marks → level)
        total_level, total_pts = get_performance_level(
            total_marks,
            sub_section=active_sub,
            is_total_calculation=True,
            school=school,
            section=section,
        )

        broadsheet.append({
            'student': student,
            'scores':  row_scores,
            'tps':     total_points,
            'total':   total_marks,
            'plv':     total_level,
        })

    broadsheet.sort(key=lambda x: (-x['total'], -x['tps']))

    # Assign positions
    for i, row in enumerate(broadsheet, start=1):
        row['position'] = i

    # ── Subject Performance Analysis Data Builder ───────
    analysis_data = {
        short: {
            'entries': 0, 'total_score': 0, 'mean_score': 0.0, 'mean_points': 0.0,
            'performance_text': '—',
            'distribution': {lvl: 0 for lvl in active_levels},
            'teacher_name': '—',
        }
        for _code, short in published_subjects
    }

    # Map assigned teachers for this grade/stream
    from ..models import SubjectAssignment
    teacher_map = {}
    sa_qs = SubjectAssignment.all_objects.filter(school=school, class_name=grade, stream__in=actual_streams if is_combined else [stream], is_active=True).select_related('teacher_profile__user', 'subject')
    if section == 'LOWER_PRIMARY':
        sa_qs = sa_qs.filter(school_section='PRIMARY', sub_section='LOWER')
    elif section == 'PRIMARY':
        sa_qs = sa_qs.filter(school_section='PRIMARY', sub_section=active_sub)
    elif section == 'JSS':
        sa_qs = sa_qs.filter(school_section='JSS')
    for a in sa_qs.order_by('stream', 'id'):
        code = a.subject.code if a.subject else None
        if code:
            label = subject_label_map.get(code, subject_map.get(code, code))
            name = a.teacher_profile.get_full_title() if a.teacher_profile else ''
            if name and name not in teacher_map.setdefault(label, []):
                teacher_map[label].append(name)
    for short in analysis_data:
        analysis_data[short]['teacher_name'] = ', '.join(teacher_map.get(short, [])) or '—'

    # ── FIXED SINGLE-PASS EXAM MARK AGGREGATOR ──
    for mark in deduped_marks:
        # Guarantee we only look at valid, recorded scores for the active exam sheet
        if mark.is_absent or mark.score is None:
            continue

        subj_code = mark.subject.code if mark.subject else None
        if not subj_code:
            continue

        # Convert database code to short template label name
        short = subject_label_map.get(subj_code, subject_map.get(subj_code, subj_code))
        if short not in analysis_data:
            continue

        # Add to tracking metrics row matrix safely
        analysis_data[short]['entries'] += 1
        analysis_data[short]['total_score'] += mark.score

        # Calculate level codes using our explicit section override context rules
        if is_primary:
            lv, pts = _get_primary_performance(
                mark.score, school=school, section=section,
                sub_section=active_sub if is_primary else None, subject_id=mark.subject_id,
            )
        else:
            lv, pts = get_performance_level(
                mark.score, sub_section=active_sub,
                subject_id=mark.subject_id, school=school, section=section,
            )

        if lv in analysis_data[short]['distribution']:
            analysis_data[short]['distribution'][lv] += 1

    # Finalize means, points lookups, and textual level descriptors per row
    for short, data in analysis_data.items():
        if data['entries'] > 0:
            data['mean_score'] = round(data['total_score'] / data['entries'], 2)

            # Resolve the mean text descriptor and points based on the calculated mean score
            if is_primary:
                txt, pts_val = _get_primary_performance(data['mean_score'], school=school, section=section, sub_section=active_sub if is_primary else None)
            else:
                txt, pts_val = get_performance_level(data['mean_score'], sub_section=active_sub, school=school, section=section)

            data['mean_points'] = round(pts_val, 4)
            data['performance_text'] = txt

    analysis_rows = [
        {'short': short, **analysis_data[short]} for _code, short in published_subjects
    ]

    # ── Grade Breakdown: per-stream performance ──────────────────────────
    # Roster-driven: every active student must count in ENTRIES (matching
    # the snapshot path, which iterates report_card_data = the roster) even
    # when the Celery ExamSummary task hasn't created their row yet.
    all_summaries = list(totals_map.values())
    _have_ids = set(totals_map)
    _missing_students = list(Student.all_objects.filter(
        school=school, class_name=grade, is_active=True,
    ).exclude(id__in=_have_ids).order_by('admission_no'))
    if _missing_students:
        from types import SimpleNamespace
        from ..models import Mark as _Mark

        _m_marks = _Mark.all_objects.filter(
            school=school,
            student_id__in=[s.id for s in _missing_students],
            year=exam.year, term=exam.term, exam_type=exam.name,
            subject__in=published_subjects_qs,
        ).select_related('subject').order_by('-date_recorded', '-id')
        _marks_by_sid = {}
        for _m in _m_marks:
            _marks_by_sid.setdefault(_m.student_id, []).append(_m)
        for _sid in _marks_by_sid:
            _marks_by_sid[_sid] = dedup_marks_latest_by_code(_marks_by_sid[_sid])

        # Mirror build_exam_result_snapshot's summary-less branch exactly.
        for _st in _missing_students:
            _ms = _marks_by_sid.get(_st.id, [])
            _tm = sum(m.score for m in _ms if not m.is_absent and m.score is not None)
            _tp = sum(m.points or 0 for m in _ms if not m.is_absent and m.score is not None)
            _sc = sum(1 for m in _ms if not m.is_absent and m.score is not None)
            if _sc and _tm:
                if is_primary:
                    _plv = calculate_primary_plv(
                        _tm, _sc, sub_section=active_sub,
                        school=school, section=section,
                    )
                else:
                    _plv = calculate_report_plv(
                        _tp, _tm, school=school, section=section,
                    )
                _mp = float(_tp) / float(_sc)
            else:
                # No marks / all zero — the distribution derivation bands
                # zero totals at 0 at read time, exactly like the snapshot.
                _plv = '-'
                _mp = 0.0
            all_summaries.append(SimpleNamespace(
                student=_st,
                total_marks=_tm,
                total_points=_tp,
                subject_count=_sc,
                overall_plv=_plv,
                mean_points=_mp,
            ))

    grade_breakdown_rows = []
    ov_entries = 0
    ov_total_marks = 0
    ov_total_subj_count = 0
    ov_dist = {lvl: 0 for lvl in active_levels}

    # Collect unique stream names from the summaries
    seen_streams = set()
    for s in all_summaries:
        seen_streams.add(s.student.stream)
    all_streams = sorted(seen_streams)

    for s_name in all_streams:
        entries = 0
        total_marks = 0
        total_subj_count = 0
        dist = {lvl: 0 for lvl in active_levels}

        for summ in all_summaries:
            if summ.student.stream != s_name:
                continue
            entries += 1
            total_marks += summ.total_marks
            total_subj_count += summ.subject_count or 0
            plv = (summ.overall_plv or '-').strip().upper()
            if plv not in dist:
                # Missing/'-' PLV (e.g. all-absent zero totals) — band at 0 so
                # ENTRIES always equals the distribution sum.
                if (summ.total_marks or 0) == 0 and (summ.total_points or 0) == 0:
                    plv = (get_performance_level(
                        0, sub_section=active_sub, is_total_calculation=True,
                        school=school, section=section,
                    )[0] or '-').strip().upper()
                elif is_primary:
                    plv = (calculate_primary_plv(
                        summ.total_marks, summ.subject_count or 0,
                        sub_section=active_sub, school=school, section=section,
                    ) or '-').strip().upper()
                else:
                    plv = (calculate_report_plv(
                        summ.total_points, summ.total_marks,
                        sub_section=active_sub, school=school, section=section,
                    ) or '-').strip().upper()
            if plv in dist:
                dist[plv] += 1

        # Mean marks = total marks across all students / total subject entries
        mean_m = round(total_marks / total_subj_count, 1) if total_subj_count else 0
        # Mean points from ExamSummary.mean_points (already per-student mean)
        s_summ_list = [summ for summ in all_summaries if summ.student.stream == s_name]
        mean_p = round(sum(float(summ.mean_points or 0) for summ in s_summ_list) / entries, 4) if entries else 0
        if entries:
            if is_primary:
                plv_txt, _ = _get_primary_performance(mean_m, school=school, section=section, sub_section=active_sub)
            else:
                plv_txt, _ = get_performance_level(mean_m, sub_section=active_sub, school=school, section=section)
        else:
            plv_txt = '—'

        grade_breakdown_rows.append({
            'label': f'{grade} {s_name}',
            'dist': dist,
            'entries': entries,
            'mean_score': mean_m,
            'mean_points': mean_p,
            'performance_text': plv_txt,
        })
        ov_entries += entries
        ov_total_marks += total_marks
        ov_total_subj_count += total_subj_count
        for lvl in active_levels:
            ov_dist[lvl] += dist[lvl]

    # Overall row
    ov_mean = round(ov_total_marks / ov_total_subj_count, 1) if ov_total_subj_count else 0
    ov_pts = round(sum(float(summ.mean_points or 0) for summ in all_summaries) / ov_entries, 4) if ov_entries else 0
    if ov_entries:
        if is_primary:
            ov_plv, _ = _get_primary_performance(ov_mean, school=school, section=section, sub_section=active_sub)
        else:
            ov_plv, _ = get_performance_level(ov_mean, sub_section=active_sub, school=school, section=section)
    else:
        ov_plv = '—'

    grade_breakdown_rows.append({
        'label': grade,
        'dist': ov_dist,
        'entries': ov_entries,
        'mean_score': ov_mean,
        'mean_points': ov_pts,
        'performance_text': ov_plv,
        'is_overall': True,
    })

    # ── Gender Summary: boys vs girls in the current stream ────────────
    gender_rows = []
    for gender_label, gender_val in [('Girls', 'Female'), ('Boys', 'Male')]:
        g_entries = 0
        g_total_marks = 0
        g_total_subj_count = 0
        g_dist = {lvl: 0 for lvl in active_levels}

        for summ in all_summaries:
            if is_combined:
                if summ.student.stream not in actual_streams:
                    continue
            else:
                if summ.student.stream != stream:
                    continue
            if summ.student.gender != gender_val:
                continue
            g_entries += 1
            g_total_marks += summ.total_marks
            g_total_subj_count += summ.subject_count or 0
            plv = (summ.overall_plv or '-').strip().upper()
            if plv not in g_dist:
                # Missing/'-' PLV (e.g. all-absent zero totals) — band at 0 so
                # ENTRIES always equals the distribution sum.
                if (summ.total_marks or 0) == 0 and (summ.total_points or 0) == 0:
                    plv = (get_performance_level(
                        0, sub_section=active_sub, is_total_calculation=True,
                        school=school, section=section,
                    )[0] or '-').strip().upper()
                elif is_primary:
                    plv = (calculate_primary_plv(
                        summ.total_marks, summ.subject_count or 0,
                        sub_section=active_sub, school=school, section=section,
                    ) or '-').strip().upper()
                else:
                    plv = (calculate_report_plv(
                        summ.total_points, summ.total_marks,
                        sub_section=active_sub, school=school, section=section,
                    ) or '-').strip().upper()
            if plv in g_dist:
                g_dist[plv] += 1

        g_mean = round(g_total_marks / g_total_subj_count, 1) if g_total_subj_count else 0
        g_summ_list = [summ for summ in all_summaries if (summ.student.stream in actual_streams if is_combined else summ.student.stream == stream)
                       and summ.student.gender == gender_val]
        g_pts = round(sum(float(summ.mean_points or 0) for summ in g_summ_list) / g_entries, 4) if g_entries else 0
        if g_entries:
            if is_primary:
                g_plv, _ = _get_primary_performance(g_mean, school=school, section=section, sub_section=active_sub)
            else:
                g_plv, _ = get_performance_level(g_mean, sub_section=active_sub, school=school, section=section)
        else:
            g_plv = '—'

        gender_rows.append({
            'label': gender_label,
            'dist': g_dist,
            'entries': g_entries,
            'mean_score': g_mean,
            'mean_points': g_pts,
            'performance_text': g_plv,
        })

    # Section accent color based on the grade (mirrors the snapshot path)
    section_colors = {
        'JSS':           '#305CDE',
        'PRIMARY':       '#00674F',
        'LOWER_PRIMARY': '#B45309',
    }
    if grade in LOWER_PRIMARY_GRADE_CHOICES:
        section_accent = section_colors['LOWER_PRIMARY']
        section_key = 'lower'
    elif grade in PRIMARY_GRADE_CHOICES:
        section_accent = section_colors['PRIMARY']
        section_key = 'primary'
    else:
        section_accent = section_colors['JSS']
        section_key = 'jss'

    result = {
        'broadsheet': broadsheet,
        'published_subjects': published_subjects,
        'ordered_levels': active_levels,
        'student_count': len(broadsheet),
        'selected_year': exam.year,
        'selected_term': exam.term,
        'selected_exam': exam.name,
        'is_primary': is_primary,
        'analysis_rows': analysis_rows,
        'grade_breakdown_rows': grade_breakdown_rows,
        'gender_rows': gender_rows,
        'section_accent': section_accent,
        'section_key': section_key,
    }

    # Cache live result too so subsequent loads hit Redis
    if not force_live:
        _safe_g = str(grade).replace(" ", "_") if grade else ""
        _safe_s = str(stream).replace(" ", "_") if stream else ""
        cache.set(f'merit_list:{school.pk}:{_safe_g}:{_safe_s}:{exam.id}', result, 300)

    return result