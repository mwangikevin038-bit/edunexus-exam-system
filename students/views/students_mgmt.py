"""
Student Management Views
========================
Admin student-management hub (registration page):
directory search, manual entry, mass move/promotion, and removed-student
restore flows, plus the per-student profile / edit / analytics fragments.
"""

import datetime
import logging

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.db.models import IntegerField, Q
from django.db.models.functions import Cast, Length, Substr
from django.http import Http404, HttpResponse, JsonResponse
from django.middleware.csrf import get_token
from django.urls import reverse
from django.utils.html import escape
from django.views.decorators.cache import never_cache
from django.shortcuts import redirect, render

logger = logging.getLogger(__name__)

from .constants import GRADE_CHOICES, TERM_CHOICES, get_streams_for_school, normalize_exam_display_name
from ..forms import StudentForm
from .helpers import (
    dedup_marks_latest_by_code,
    enrolled_or_graduated_q,
    exam_covers_class,
    filter_exams_by_classes,
    get_class_teacher_scope,
    get_next_admission_no,
    get_teacher_for_user,
    resolve_class_teacher,
    resolve_class_teachers_for_grade,
    safe_level,
    safe_pdf_filename,
)
from ..models import Exam, Guardian, RemovedStudent, Student
from ..security import get_request_school, get_request_school_section, school_admin_required, user_has_main_school_admin_override

PRIMARY_GRADE_CHOICES = ['Grade 4', 'Grade 5', 'Grade 6']
LOWER_PRIMARY_GRADE_CHOICES = ['Grade 1', 'Grade 2', 'Grade 3']
JSS_GRADE_CHOICES = ['Grade 7', 'Grade 8', 'Grade 9']


def _derive_sub_section(class_name):
    """Derive sub_section from class_name. Grade 1-3 → LOWER, Grade 4-6 → UPPER, Grade 7-9 → None."""
    if class_name in ('Grade 1', 'Grade 2', 'Grade 3'):
        return 'LOWER'
    if class_name in ('Grade 4', 'Grade 5', 'Grade 6'):
        return 'UPPER'
    return None


# ─────────────────────────────────────────────────────────────────────────────
# Directory search helpers (shared by the HTMX endpoints and the form shell)
# ─────────────────────────────────────────────────────────────────────────────
SEARCH_TYPE_LABELS = {
    'adm_no': 'Admission Number',
    'name': 'Name',
    'phone': 'Phone Number',
    'assessment_no': 'Assessment Number',
}

_SEARCH_INPUT_STYLE = 'width:100%;padding:10px;border:1px solid #d1d5db;border-radius:6px;box-sizing:border-box;background-color:#f0fdf4;font-size:14px;'
_SEARCH_LABEL_STYLE = 'color:#ea580c;font-size:14px;font-weight:500;'
_SEARCH_WRAP_STYLE = 'display:flex;flex-direction:column;gap:6px;'


def _search_field_html(search_type, query='', grades=None):
    """Dynamic directory-search fields (shared by admin_search_fields and the form shell)."""
    if grades is None:
        grades = GRADE_CHOICES
    q = escape(query or '')

    if search_type == 'name':
        grade_options = '<option value="">Form / Grade</option>'
        for g in grades:
            grade_options += f'<option value="{g}">{g}</option>'
        return (
            f'<div style="grid-column:span 1;{_SEARCH_WRAP_STYLE}">'
            f'  <label style="{_SEARCH_LABEL_STYLE}">Name<span style="color:#ef4444;">*</span></label>'
            f'  <input type="text" name="name" value="{q}" placeholder="Enter Student Name..." required'
            f"         pattern=\"^[A-Za-z\\s.\\-']+\" title=\"Please enter text letters only for names\""
            f'         style="{_SEARCH_INPUT_STYLE}">'
            f'</div>'
            f'<div style="grid-column:span 1;{_SEARCH_WRAP_STYLE}">'
            f'  <label style="color:#374151;font-size:14px;font-weight:500;">Form / Grade</label>'
            f'  <select name="grade" style="{_SEARCH_INPUT_STYLE}color:#9ca3af;">'
            f'    {grade_options}'
            f'  </select>'
            f'</div>'
        )

    field_map = {
        'adm_no':         {'label': 'Admission Number',  'placeholder': 'Enter Admission Number...',  'name': 'admission_number', 'type': 'text', 'pattern': '^[A-Za-z0-9]+$',         'title': 'Admission number must be alphanumeric (e.g. ADM001)'},
        'phone':          {'label': 'Phone Number',      'placeholder': 'Enter Phone Number...',      'name': 'phone_number',     'type': 'tel', 'pattern': '^[+]?[0-9\\s\\-\\(\\)]+$',    'title': 'Please enter a valid phone number (digits, +, -, spaces, parentheses)'},
        'assessment_no':  {'label': 'Assessment Number', 'placeholder': 'Enter Assessment Number...', 'name': 'assessment_number','type': 'text','pattern': '^[A-Za-z0-9]+$',          'title': 'Assessment number must be alphanumeric (e.g. ASS001)'},
    }
    f = field_map.get(search_type, field_map['adm_no'])
    return (
        f'<div style="grid-column:span 2;{_SEARCH_WRAP_STYLE}">'
        f'  <label style="{_SEARCH_LABEL_STYLE}">{f["label"]}<span style="color:#ef4444;">*</span></label>'
        f'  <input type="{f["type"]}" name="{f["name"]}" value="{q}" placeholder="{f["placeholder"]}" required'
        f'         pattern="{f["pattern"]}" title="{f["title"]}"'
        f'         style="{_SEARCH_INPUT_STYLE}">'
        f'</div>'
    )


def _search_form_shell(search_type='adm_no', query=''):
    """
    Full directory-search form HTML — single source for the initial page render,
    the HTMX reset endpoint, and the post-delete return.
    """
    if search_type not in SEARCH_TYPE_LABELS:
        search_type = 'adm_no'
    label = SEARCH_TYPE_LABELS[search_type]
    submit_url = reverse('admin_student_search_submit')
    fields_url = reverse('admin_search_fields')

    radio_tpl = (
        '<label style="display:flex;align-items:center;gap:8px;cursor:pointer;font-size:14px;color:#374151;font-weight:500;flex:1;padding:10px 0;justify-content:center;">'
        '<input type="radio" name="search_type" value="{v}" data-type="{v}"{checked}>{t}</label>'
    )
    radios = ''.join(
        radio_tpl.format(v=v, t=t, checked=' checked' if v == search_type else '')
        for v, t in SEARCH_TYPE_LABELS.items()
    )
    fields = _search_field_html(search_type, query)

    return (
        '<div style="background:white;padding:24px;border-radius:8px;box-shadow:0 1px 3px rgba(0,0,0,0.1);">'
        f'  <h3 style="margin-top:0;color:#333;font-size:16px;font-family:\'Plus Jakarta Sans\',sans-serif;font-weight:700;">Search By &mdash; <span id="search-type-label">{label}</span></h3>'
        f'  <form id="search-form" hx-get="{submit_url}" hx-target="#search-card-container" hx-swap="innerHTML">'
        '    <input type="hidden" name="tab" value="directory">'
        '    <div style="display:flex;gap:0;margin-bottom:20px;border-bottom:1px solid #e5e7eb;" id="search-type-radios">'
        f'      {radios}'
        '    </div>'
        f'    <div id="dynamic-fields" style="display:grid;grid-template-columns:repeat(2,1fr);gap:16px;margin-bottom:16px;">'
        f'      {fields}'
        '    </div>'
        '    <div style="display:flex;justify-content:flex-end;width:100%;">'
        '      <button type="submit" style="background-color:#2563eb;color:white;padding:10px 24px;border:none;border-radius:6px;font-size:14px;font-weight:500;cursor:pointer;display:flex;align-items:center;gap:6px;font-family:\'Inter\',sans-serif;">'
        '        <svg width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24"><path d="M21 21l-6-6m2-5a7 7 0 11-14 0 7 7 0 0114 0z"></path></svg>'
        '        Search</button>'
        '    </div>'
        '  </form>'
        '</div>'
        '<script>'
        '(function(){'
        '  var L={adm_no:"Admission Number",name:"Name",phone:"Phone Number",assessment_no:"Assessment Number"};'
        f'  var U="{fields_url}";'
        '  var R=document.querySelectorAll("#search-type-radios input[type=radio]");'
        '  var T=document.getElementById("dynamic-fields");'
        '  var S=document.getElementById("search-type-label");'
        '  R.forEach(function(r){r.addEventListener("click",function(){'
        '    var t=this.getAttribute("data-type");'
        '    if(S)S.textContent=L[t]||t;'
        '    fetch(U+"?type="+encodeURIComponent(t)).then(function(r){return r.text();}).then(function(h){if(T)T.innerHTML=h;});'
        '  });});'
        '})();'
        '</script>'
    )


@login_required(login_url='login')
def api_streams_for_grade(request):
    """JSON endpoint: returns streams for a specific grade in the school."""
    from ..models import Stream, Grade
    school = get_request_school(request)
    if not school:
        return JsonResponse({'streams': []})

    grade_name = request.GET.get('grade', '').strip()
    if not grade_name:
        return JsonResponse({'streams': []})

    try:
        grade = Grade.all_objects.get(school=school, name=grade_name)
    except Grade.DoesNotExist:
        return JsonResponse({'streams': []})

    stream_names = list(
        Stream.all_objects.filter(school=school, grade=grade)
        .values_list('name', flat=True)
        .distinct()
        .order_by('name')
    )
    return JsonResponse({'streams': stream_names})


@login_required(login_url='login')
@school_admin_required
def add_student(request):
    """
    Basic student registration form (teacher-facing).
    Auto-assigns the next sequential admission number.
    """
    school = get_request_school(request)
    school_section = get_request_school_section(request) or 'JSS'
    next_admission_no = get_next_admission_no(school_section=school_section)

    if request.method == 'POST':
        data = request.POST.copy()
        data['admission_no'] = next_admission_no
        form = StudentForm(data, school=school, school_section=school_section)

        if form.is_valid():
            student_instance = form.save(commit=False)
            student_instance.school = school
            student_instance.school_section = school_section
            student_instance.sub_section = _derive_sub_section(student_instance.class_name)
            guardian_obj, _ = Guardian.objects.get_or_create(
                school=school,
                phone=form.cleaned_data['guardian_phone'],
                defaults={
                    'name':        form.cleaned_data['guardian_name'],
                    'school_section': school_section,
                }
            )
            student_instance.guardian = guardian_obj
            student_instance.religion = form.cleaned_data.get('religion')
            student_instance.save()
            messages.success(request, f'Student registered successfully! Admission No: {next_admission_no}')
            return redirect('add_student')

        messages.error(request, 'Registration failed. Please fill in all required fields correctly.')

    else:
        form = StudentForm(school=school, school_section=school_section, initial={'admission_no': next_admission_no})

    section = get_request_school_section(request) or 'JSS'
    grades_for_section = LOWER_PRIMARY_GRADE_CHOICES if section == 'LOWER_PRIMARY' else PRIMARY_GRADE_CHOICES if section == 'PRIMARY' else GRADE_CHOICES

    return render(request, 'students/add_student.html', {
        'form':             form,
        'next_admission_no': next_admission_no,
        'grades':           grades_for_section,
    })


def _offrolled_students_list(school, q='', grade='', kind='removed'):
    """Normalized, filtered, date-sorted rows behind the Removed and Graduates tabs.

    ``kind='removed'``   → soft-deleted Removed learners (+ legacy RemovedStudent rows).
    ``kind='graduates'`` → the Graduation Roll only: learners the New-Year
                           promotion completed through Grade 9. Graduates never
                           mix into the Removed tab, and removed learners never
                           leak into the Graduation Roll.

    Shared by each tab's GET state and its CSV export so screen and download
    always agree.
    """
    statuses = ('Graduated',) if kind == 'graduates' else ('Removed',)
    soft_deleted = Student.all_objects.filter(
        school=school, is_active=False, status__in=statuses
    ).select_related('deleted_by', 'guardian').values(
        'id', 'admission_no', 'name', 'class_name', 'stream', 'status',
        'gender', 'religion', 'assessment_no', 'school_section',
        'sub_section', 'term', 'year', 'date_removed',
        'deleted_by__first_name', 'deleted_by__last_name',
        'guardian__name', 'guardian__phone',
    )
    # Legacy RemovedStudent records predate graduation and are always 'Removed'.
    legacy_removed = (
        RemovedStudent.objects.none() if kind == 'graduates'
        else RemovedStudent.objects.filter(school=school)
    ).select_related('removed_by').values(
        'id', 'admission_no', 'name', 'class_name', 'stream',
        'gender', 'religion', 'assessment_no', 'school_section',
        'sub_section', 'term', 'year', 'removed_at',
        'removed_by__first_name', 'removed_by__last_name',
        'guardian_name', 'guardian_phone',
    )

    # Normalize both into a common format for the template
    removed_list = []
    for s in soft_deleted:
        removed_list.append({
            'id': s['id'],
            'admission_no': s['admission_no'],
            'name': s['name'],
            'class_name': s['class_name'],
            'stream': s['stream'],
            'gender': s['gender'] or 'Not Specified',
            'religion': s['religion'] or 'None',
            'assessment_no': s['assessment_no'] or '',
            'school_section': s['school_section'] or 'JSS',
            'sub_section': s['sub_section'],
            'term': s['term'] or 'Term 1',
            'year': s['year'],
            'removed_at': s['date_removed'],
            'removed_by_name': f"{s['deleted_by__first_name'] or ''} {s['deleted_by__last_name'] or ''}".strip() or 'System',
            'guardian_name': s['guardian__name'] or '',
            'guardian_phone': s['guardian__phone'] or '',
            'status': s['status'] or 'Removed',
            'source': 'student',
        })
    for r in legacy_removed:
        removed_list.append({
            'id': r['id'],
            'admission_no': r['admission_no'],
            'name': r['name'],
            'class_name': r['class_name'],
            'stream': r['stream'],
            'gender': r['gender'] or 'Not Specified',
            'religion': r['religion'] or 'None',
            'assessment_no': r['assessment_no'] or '',
            'school_section': r['school_section'] or 'JSS',
            'sub_section': r['sub_section'],
            'term': r['term'] or 'Term 1',
            'year': r['year'],
            'removed_at': r['removed_at'],
            'removed_by_name': f"{r['removed_by__first_name'] or ''} {r['removed_by__last_name'] or ''}".strip() or 'System',
            'guardian_name': r['guardian_name'] or '',
            'guardian_phone': r['guardian_phone'] or '',
            'status': 'Removed',
            'source': 'removed_student',
        })

    # Filter by search query
    if q:
        ql = q.lower()
        removed_list = [r for r in removed_list if ql in r['name'].lower() or ql in r['admission_no'].lower()]

    # Filter by grade/class
    if grade:
        removed_list = [r for r in removed_list if (r['class_name'] or '').lower() == grade.lower()]

    # Sort by removed_at descending
    removed_list.sort(key=lambda x: x['removed_at'] or '', reverse=True)
    return removed_list


@login_required(login_url='login')
@school_admin_required
@never_cache
def admin_add_student(request):
    """
    Admin-facing student management hub with five tabs:
      Directory | Add Student | Move/Promote | Graduates | Removed Students
    """
    school = get_request_school(request)
    if not school:
        messages.error(request, "School context is required.")
        return redirect('welcome_page')

    current_year      = datetime.date.today().year
    VALID_TABS        = ('directory', 'add_student', 'move_student',
                         'graduates', 'removed_students')
    requested_tab     = request.GET.get('tab', 'directory')
    active_tab        = requested_tab if requested_tab in VALID_TABS else 'directory'
    school_section    = get_request_school_section(request) or 'JSS'
    next_admission_no = get_next_admission_no(school_section=school_section)

    # --------------------------------------------------------------------------
    # POST — Action routing
    # --------------------------------------------------------------------------
    if request.method == 'POST':
        mode = request.POST.get('registration_mode')

        # --- Single manual registration ---
        if mode == 'single':
            submitted_adm = request.POST.get('admission_no', '').strip()
            adm_no = submitted_adm if submitted_adm else next_admission_no

            # Check both active AND inactive students to prevent unique constraint violations
            existing = Student.all_objects.filter(school=school, admission_no=adm_no).first()
            if existing:
                if existing.is_active:
                    messages.error(request, f"❌ Admission Number '{adm_no}' is already taken.")
                else:
                    messages.warning(request, f"⚠️ Admission Number '{adm_no}' belongs to a removed student ({existing.name}). Use Re-admit to restore them instead.")
                return redirect('/school-admin/registration/?tab=add_student')

            name       = request.POST.get('name', '').strip()
            class_name = request.POST.get('class_name', '').strip()
            stream     = request.POST.get('stream', '').strip()
            religion   = request.POST.get('religion', 'None').strip() or 'None'
            gender     = request.POST.get('gender', 'Not Specified').strip() or 'Not Specified'
            g_name     = request.POST.get('guardian_name', '').strip()
            g_phone    = request.POST.get('guardian_phone', '').strip()

            # Auto-fill term and year from system
            current_month = datetime.date.today().month
            if 1 <= current_month <= 4:
                term = 'Term 1'
            elif 5 <= current_month <= 8:
                term = 'Term 2'
            else:
                term = 'Term 3'
            year = current_year

            try:
                section = request.POST.get('school_section', '').strip() or 'JSS'
                guardian_obj, _ = Guardian.objects.get_or_create(
                    school=school,
                    phone=g_phone,
                    defaults={'name': g_name or 'Unknown', 'school_section': section or 'JSS'}
                )
                Student.objects.create(
                    school=school,
                    admission_no=adm_no,
                    assessment_no=request.POST.get('assessment_no', '').strip(),
                    name=name,
                    class_name=class_name,
                    stream=stream,
                    term=term,
                    year=int(year),
                    guardian=guardian_obj,
                    religion=religion,
                    gender=gender,
                    school_section=section or 'JSS',
                    sub_section=_derive_sub_section(class_name),
                )
                messages.success(request, f"✓ {name} enrolled into {class_name} {stream}. ADM: {adm_no}")

                # Handle Save and Exit vs Next button
                action = request.POST.get('action', 'save_exit')
                if action == 'next':
                    return redirect('/school-admin/registration/?tab=add_student')
                else:
                    return redirect('/school-admin/registration/?tab=directory')
            except Exception as e:
                import logging
                logger = logging.getLogger(__name__)
                logger.exception("Student admission failed for name=%s", name)
                if 'unique' in str(e).lower() or 'duplicate' in str(e).lower():
                    messages.error(request, f"❌ Admission number '{adm_no}' conflicts with an existing record. If this student was removed, use Re-admit from the Removed Students tab.")
                else:
                    messages.error(request, "An error occurred during admission. Please try again.")
                return redirect('/school-admin/registration/?tab=add_student')

        # --- Restore removed student ---
        elif mode == 'restore_student':
            removed_id = request.POST.get('removed_student_id')
            restore_source = request.POST.get('restore_source', 'student')
            if removed_id:
                try:
                    if restore_source == 'student':
                        # New soft-delete approach: just flip flags.
                        # Graduates may be re-admitted too (they arrive from
                        # the Graduation Roll), so accept either inactive state.
                        student = Student.all_objects.get(
                            pk=removed_id, school=school, is_active=False,
                            status__in=('Removed', 'Graduated'),
                        )
                        was_graduated = student.status == 'Graduated'
                        student.is_active = True
                        student.status = 'Active'
                        student.date_removed = None
                        student.deleted_by = None
                        student.save(update_fields=['is_active', 'status', 'date_removed', 'deleted_by'])
                        if was_graduated:
                            messages.success(request, f"✓ {student.name} has been re-admitted to {student.class_name} {student.stream}.")
                        else:
                            messages.success(request, f"✓ {student.name} has been restored to {student.class_name} {student.stream}.")
                    else:
                        # Legacy RemovedStudent table
                        removed = RemovedStudent.objects.get(pk=removed_id, school=school)
                        # Determine admission_no — if conflict, bump
                        adm_no = removed.admission_no
                        if Student.objects.filter(school=school, admission_no=adm_no).exists():
                            base = adm_no.rstrip('ABCD')
                            for letter in 'ABCD':
                                candidate = base + letter
                                if not Student.objects.filter(school=school, admission_no=candidate).exists():
                                    adm_no = candidate
                                    break
                        # Recreate guardian
                        guardian_obj, _ = Guardian.objects.get_or_create(
                            school=school,
                            phone=removed.guardian_phone,
                            defaults={'name': removed.guardian_name or 'Unknown', 'school_section': removed.school_section or 'JSS'}
                        )
                        Student.objects.create(
                            school=school,
                            admission_no=adm_no,
                            assessment_no=removed.assessment_no or '',
                            name=removed.name,
                            class_name=removed.class_name,
                            stream=removed.stream,
                            term=removed.term,
                            year=removed.year,
                            guardian=guardian_obj,
                            religion=removed.religion or 'None',
                            gender=removed.gender or 'Not Specified',
                            school_section=removed.school_section or 'JSS',
                            sub_section=removed.sub_section,
                        )
                        removed.delete()
                        messages.success(request, f"✓ {removed.name} has been restored to {removed.class_name} {removed.stream}.")
                except (Student.DoesNotExist, RemovedStudent.DoesNotExist):
                    messages.error(request, "Removed student record not found.")
            # Return to whichever tab the re-admit was started from.
            origin = request.POST.get('origin_tab', '')
            if origin not in ('removed_students', 'graduates'):
                origin = 'removed_students'
            return redirect(f'/school-admin/registration/?tab={origin}')

        # --- Mass promotion / graduation / move ---
        elif mode == 'promote':
            source_class = request.POST.get('source_class')
            confirm = request.POST.get('confirm')
            target_class = request.POST.get('target_class', '').strip()
            target_stream = request.POST.get('target_stream', '').strip()
            student_ids = request.POST.get('student_ids', '').strip()

            if student_ids:
                # Move selected students to specific destination
                id_list = [int(i) for i in student_ids.split(',') if i.strip().isdigit()]
                cohort = Student.all_objects.filter(school=school, id__in=id_list, is_active=True)
                affected_count = cohort.count()
                if affected_count > 0:
                    if confirm != 'yes':
                        dest = f"{target_class} {target_stream}" if target_stream else target_class
                        messages.warning(request, f"Move {affected_count} selected students to {dest}? Submit again with confirmation.")
                        return redirect('/school-admin/registration/?tab=move_student')
                    if target_class == 'Graduated':
                        from django.utils import timezone
                        # Keep the learner's final grade/stream — historical
                        # queries and the Removed Students tab need it.
                        cohort.update(is_active=False, status='Graduated', date_removed=timezone.now())
                        messages.success(request, f"🎓 {affected_count} students graduated.")
                    else:
                        update_fields = {'class_name': target_class}
                        if target_stream:
                            update_fields['stream'] = target_stream
                        cohort.update(**update_fields)
                        dest = f"{target_class} {target_stream}" if target_stream else target_class
                        messages.success(request, f"✅ {affected_count} students moved to {dest}.")
                else:
                    messages.warning(request, "⚠️ No valid students selected.")
            elif source_class:
                # Promote/graduate all in source class
                cohort = Student.all_objects.filter(school=school, class_name=source_class, is_active=True)
                affected_count = cohort.count()
                if affected_count > 0:
                    import re as _re
                    grade_match = _re.search(r'(\d+)', source_class)
                    grade_num = int(grade_match.group(1)) if grade_match else 0
                    if grade_num >= 9:
                        # Graduate: remove from active
                        if confirm != 'yes':
                            messages.warning(request, f"Are you sure you want to graduate {affected_count} students from {source_class}? Submit again with confirmation.")
                            return redirect('/school-admin/registration/?tab=move_student')
                        from django.utils import timezone
                        cohort.update(is_active=False, status='Graduated', date_removed=timezone.now())
                        messages.success(request, f"🎓 {affected_count} students graduated from {source_class}.")
                    else:
                        # Promote to next grade
                        next_grade = f"Grade {grade_num + 1}"
                        if confirm != 'yes':
                            messages.warning(request, f"Promote {affected_count} students from {source_class} to {next_grade}? Submit again with confirmation.")
                            return redirect('/school-admin/registration/?tab=move_student')
                        cohort.update(class_name=next_grade)
                        messages.success(request, f"🚀 {affected_count} students promoted from {source_class} to {next_grade}.")
                else:
                    messages.warning(request, f"⚠️ No students found in {source_class}.")
            return redirect('/school-admin/registration/?tab=move_student')

        # --- New-Year promotion wizard (one-click grade rollover) ---
        elif mode == 'promote_year':
            from ..promotion import (
                PromotionError,
                banner_state,
                run_promotion,
            )

            confirm = request.POST.get('confirm', '').strip()
            if confirm != 'yes':
                messages.warning(
                    request,
                    "Review the promotion preview, then submit again with confirmation.",
                )
                return redirect('/school-admin/registration/?tab=move_student')

            state = banner_state(school)
            if state is None:
                messages.info(request, "No promotion is pending — everything is up to date.")
                return redirect('/school-admin/registration/?tab=move_student')

            target_year = state['target_year']
            client_ip = (
                request.META.get('HTTP_X_FORWARDED_FOR', '').split(',')[0].strip()
                or request.META.get('REMOTE_ADDR', '')
                or None
            )
            try:
                result = run_promotion(
                    school, target_year, user=request.user, client_ip=client_ip
                )
            except PromotionError as exc:
                messages.error(request, f"⚠️ {exc}")
                return redirect('/school-admin/registration/?tab=move_student')

            moved = ', '.join(
                f"{k}: {v}" for k, v in sorted(result['counts'].items())
                if k != 'graduated' and v
            ) or 'no learners to move'
            messages.success(
                request,
                f"🎓 Academic Year {target_year} promotion complete — "
                f"{result['promoted']} learners advanced ({moved}); "
                f"{result['graduated']} Grade 9 learners graduated.",
            )
            return redirect('/school-admin/registration/?tab=move_student')

    # --------------------------------------------------------------------------
    # GET — Build query and context
    # --------------------------------------------------------------------------
    section = get_request_school_section(request)
    is_admin = user_has_main_school_admin_override(request.user)
    current_section = 'PRIMARY' if section in ('LOWER_PRIMARY', 'PRIMARY') else 'JSS'
    if is_admin:
        grades_for_section = LOWER_PRIMARY_GRADE_CHOICES + PRIMARY_GRADE_CHOICES if current_section == 'PRIMARY' else JSS_GRADE_CHOICES
    else:
        grades_for_section = LOWER_PRIMARY_GRADE_CHOICES if section == 'LOWER_PRIMARY' else PRIMARY_GRADE_CHOICES if section == 'PRIMARY' else JSS_GRADE_CHOICES

    tab = active_tab
    search_type = request.GET.get('search_type', 'adm_no')

    # Extract query from the mode-specific input field
    query = ''
    if search_type == 'adm_no':
        query = request.GET.get('admission_number', '').strip()
    elif search_type == 'name':
        query = request.GET.get('name', '').strip()
    elif search_type == 'phone':
        query = request.GET.get('phone_number', '').strip()
    elif search_type == 'assessment_no':
        query = request.GET.get('assessment_number', '').strip()
    else:
        query = request.GET.get('q', '').strip()

    context = {
        'active_tab':       tab,
        'next_admission_no': next_admission_no,
        'school_section':   'PRIMARY' if section in ('LOWER_PRIMARY', 'PRIMARY') else 'JSS',
        'grades':           grades_for_section,
        'move_grades':      GRADE_CHOICES,
        'streams':          get_streams_for_school(school, section),
        'all_streams':      get_streams_for_school(school),
        'terms':            TERM_CHOICES,
        'current_year':     current_year,
        'total_students':   Student.objects.filter(school=school, is_active=True).count(),
        'guardian_count':   Guardian.objects.filter(school=school).count(),
        'query':            query,
        'search_type':      search_type,
        'search_label':     SEARCH_TYPE_LABELS.get(search_type, 'Admission Number'),
        'search_form_shell': _search_form_shell(search_type, query),
        'students':         Student.objects.none(),
        'move_students':    Student.objects.none(),
        'move_grade':       '',
        'move_stream':      '',
        'move_class_label': '',
        'removed_students': RemovedStudent.objects.none(),
        'removed_query':    '',
        'graduates':        [],
        'graduates_query':  '',
        'graduates_grade':  '',
        'graduates_total':  0,
        'graduates_year':   0,
        'graduates_latest': None,
    }
    for i, g in enumerate(grades_for_section[:3]):
        context[f'grade_{i+1}_name'] = g
        context[f'grade_{i+1}_count'] = Student.objects.filter(school=school, class_name=g, is_active=True).count()

    # 1. HANDLE DIRECTORY SEARCH STATE
    if tab == 'directory':
        search_qs = Student.all_objects.filter(school=school, is_active=True).select_related('guardian')
        grade_query = request.GET.get('grade', '').strip() if search_type == 'name' else ''

        if query:
            import re
            format_ok = True
            if search_type == 'name':
                if not re.match(r'^[A-Za-z\s.\'-]+$', query):
                    format_ok = False
            elif search_type in ('adm_no', 'assessment_no'):
                if not re.match(r'^[A-Za-z0-9]+$', query):
                    format_ok = False
            elif search_type == 'phone':
                if not re.match(r'^[+]?[0-9\s\-()]+$', query):
                    format_ok = False

            if not format_ok:
                messages.warning(request, f"Invalid format for {dict(adm_no='Admission Number', name='Name', phone='Phone Number', assessment_no='Assessment Number').get(search_type, search_type)}. Please enter a valid value.")
                students = search_qs.none()
            elif search_type == 'adm_no':
                students = search_qs.filter(admission_no__icontains=query).order_by('name')
            elif search_type == 'name':
                students = search_qs.filter(name__icontains=query).order_by('name')
                if grade_query:
                    students = students.filter(class_name__iexact=grade_query)
            elif search_type == 'phone':
                students = search_qs.filter(guardian__phone__icontains=query).order_by('name')
            elif search_type == 'assessment_no':
                students = search_qs.filter(assessment_no__icontains=query).order_by('name')
            else:
                students = search_qs.filter(
                    Q(admission_no__icontains=query) | Q(name__icontains=query)
        ).order_by('admission_no')
        else:
            students = search_qs.none()
        context['students'] = students

    # 2. HANDLE STUDENT PROFILE LOOKUP STATE
    elif tab == 'profile':
        student_id = request.GET.get('id')
        if student_id:
            try:
                student = Student.all_objects.select_related('guardian').get(pk=student_id, school=school)
            except Student.DoesNotExist:
                student = None
            context['student'] = student

    # 3. HANDLE MOVE STUDENTS STATE
    elif tab == 'move_student':
        move_grade = request.GET.get('grade', '').strip()
        move_stream = request.GET.get('stream', '').strip()
        context['move_grade'] = move_grade
        context['move_stream'] = move_stream
        try:
            context['move_grade_num'] = int(move_grade.replace('Grade ', ''))
        except (ValueError, AttributeError):
            context['move_grade_num'] = 0
        if move_grade and move_stream:
            move_students = Student.all_objects.filter(
                school=school, class_name__iexact=move_grade, stream__iexact=move_stream, is_active=True
            )
            move_students = move_students.annotate(
                adm_int=Cast(Substr('admission_no', 1, Length('admission_no') - 1), IntegerField())
            ).order_by('adm_int')
            context['move_students'] = move_students
            context['move_class_label'] = f"{move_grade} {move_stream}"

        # New-Year promotion wizard: read-only preview of the grade cascade.
        from ..promotion import banner_state, build_preview, latest_promotion_year

        state = banner_state(school)
        if state is not None:
            context['promotion'] = build_preview(school, state['target_year'])
        else:
            # Not pending: show the last run's Completed receipt when one
            # exists (build_preview detects the marker), else the schedule
            # for the next target year.
            last_run = latest_promotion_year(school)
            if last_run is not None:
                context['promotion'] = build_preview(school, last_run)
            else:
                from ..promotion import promotion_target

                target_year, _can_run = promotion_target(school)
                context['promotion'] = build_preview(school, target_year)

    # 4. HANDLE REMOVED STUDENTS STATE
    elif tab == 'removed_students':
        removed_query = request.GET.get('q', '').strip()
        removed_grade = request.GET.get('grade', '').strip()
        context['removed_students'] = _offrolled_students_list(school, removed_query, removed_grade)
        context['removed_query'] = removed_query
        context['removed_grade'] = removed_grade

    # 5. HANDLE GRADUATES STATE (the Graduation Roll — premium alumni view)
    elif tab == 'graduates':
        graduates_query = request.GET.get('q', '').strip()
        graduates_grade = request.GET.get('grade', '').strip()
        graduates = _offrolled_students_list(
            school, graduates_query, graduates_grade, kind='graduates',
        )
        dated = [r['removed_at'] for r in graduates if r['removed_at']]
        context['graduates'] = graduates
        context['graduates_query'] = graduates_query
        context['graduates_grade'] = graduates_grade
        context['graduates_total'] = len(graduates)
        context['graduates_year'] = sum(
            1 for at in dated if at.year == current_year
        )
        context['graduates_latest'] = max(dated) if dated else None

    return render(request, 'students/admin_add_student.html', context)


@login_required(login_url='login')
@school_admin_required
@never_cache
def admin_search_fields(request):
    """HTMX partial: returns the search input field matching the selected radio type."""
    search_type = request.GET.get('type', 'adm_no')
    school = get_request_school(request)
    grades = GRADE_CHOICES if school else []
    return HttpResponse(_search_field_html(search_type, grades=grades))


@login_required(login_url='login')
@school_admin_required
@never_cache
def admin_student_search_submit(request):
    """HTMX endpoint: run the directory search and return results HTML fragment."""
    import re

    school = get_request_school(request)
    search_type = request.GET.get('search_type', 'adm_no')

    query = ''
    if search_type == 'adm_no':
        query = request.GET.get('admission_number', '').strip()
    elif search_type == 'name':
        query = request.GET.get('name', '').strip()
    elif search_type == 'phone':
        query = request.GET.get('phone_number', '').strip()
    elif search_type == 'assessment_no':
        query = request.GET.get('assessment_number', '').strip()

    grade_query = request.GET.get('grade', '').strip() if search_type == 'name' else ''

    students = Student.objects.none()
    if query:
        format_ok = True
        if search_type == 'name':
            if not re.match(r"^[A-Za-z\s.'-]+$", query):
                format_ok = False
        elif search_type in ('adm_no', 'assessment_no'):
            if not re.match(r'^[A-Za-z0-9]+$', query):
                format_ok = False
        elif search_type == 'phone':
            if not re.match(r'^[+]?[0-9\s\-()]+$', query):
                format_ok = False

        if format_ok:
            search_qs = Student.all_objects.filter(school=school, is_active=True).select_related('guardian')
            if search_type == 'adm_no':
                students = search_qs.filter(admission_no__icontains=query).order_by('name')
            elif search_type == 'name':
                students = search_qs.filter(name__icontains=query).order_by('name')
                if grade_query:
                    students = students.filter(class_name__iexact=grade_query)
            elif search_type == 'phone':
                students = search_qs.filter(guardian__phone__icontains=query).order_by('name')
            elif search_type == 'assessment_no':
                students = search_qs.filter(assessment_no__icontains=query).order_by('name')

    TYPE_LABELS = {'adm_no': 'Admission Number', 'name': 'Name', 'phone': 'Phone Number', 'assessment_no': 'Assessment Number'}
    label = TYPE_LABELS.get(search_type, 'Admission Number')

    if students.exists():
        rows = ''
        for idx, s in enumerate(students, 1):
            rows += (
                '<tr style="background:#ffffff;">'
                f'  <td style="padding:14px 16px;font-size:14px;font-weight:600;color:#0f172a;border:1px solid #e2e8f0;">{idx}</td>'
                f'  <td style="padding:14px 16px;font-size:14px;font-weight:500;color:#334155;border:1px solid #e2e8f0;">{s.admission_no}</td>'
                f'  <td style="padding:14px 16px;font-size:14px;font-weight:500;color:#334155;border:1px solid #e2e8f0;">{escape(s.name)}</td>'
                f'  <td style="padding:14px 16px;font-size:14px;font-weight:500;color:#334155;border:1px solid #e2e8f0;">{s.class_name} {s.stream}</td>'
                '  <td style="padding:12px 16px;text-align:center;border:1px solid #e2e8f0;">'
                '    <div style="display:flex;gap:12px;justify-content:center;align-items:center;">'
                f'      <a hx-get="/school-admin/registration/profile/{s.id}/" hx-target="#search-card-container" hx-swap="innerHTML"'
                '         style="display:inline-block;background:#0f172a;color:#ffffff;padding:8px 20px;border-radius:6px;font-size:13px;font-weight:600;text-decoration:none;font-family:\'Inter\',sans-serif;transition:all 0.2s;">Profile</a>'
                f'      <a hx-get="/school-admin/registration/analytics/{s.id}/" hx-target="#search-card-container" hx-swap="innerHTML"'
                '         style="display:inline-block;background:#4CAF50;color:#ffffff;padding:8px 20px;border-radius:6px;font-size:13px;font-weight:600;text-decoration:none;font-family:\'Inter\',sans-serif;transition:all 0.2s;">Analytics</a>'
                '    </div>'
                '  </td>'
                '</tr>'
            )
        html = (
            '<div style="background:#ffffff;padding:28px;border-radius:12px;border:1px solid #4CAF50;">'
            '  <h3 style="margin:0 0 20px;color:#475569;font-size:18px;font-family:\'Plus Jakarta Sans\',sans-serif;font-weight:600;">Search Results</h3>'

            '  <div style="overflow-x:auto;width:100%;margin-bottom:20px;">'
            '    <table style="width:100%;border-collapse:collapse;text-align:left;">'
            '      <thead>'
            '        <tr style="background:#f8fafc;">'
            '          <th style="padding:12px 16px;font-size:12px;font-weight:700;color:#0f172a;width:50px;border:1px solid #e2e8f0;text-transform:uppercase;letter-spacing:0.5px;">#</th>'
            '          <th style="padding:12px 16px;font-size:12px;font-weight:700;color:#0f172a;width:120px;border:1px solid #e2e8f0;text-transform:uppercase;letter-spacing:0.5px;">ADM NO</th>'
            '          <th style="padding:12px 16px;font-size:12px;font-weight:700;color:#0f172a;border:1px solid #e2e8f0;text-transform:uppercase;letter-spacing:0.5px;">NAME</th>'
            '          <th style="padding:12px 16px;font-size:12px;font-weight:700;color:#0f172a;width:180px;border:1px solid #e2e8f0;text-transform:uppercase;letter-spacing:0.5px;">CLASS</th>'
            '          <th style="padding:12px 16px;font-size:12px;font-weight:700;color:#0f172a;width:220px;text-align:center;border:1px solid #e2e8f0;text-transform:uppercase;letter-spacing:0.5px;">ACTIONS</th>'
            '        </tr>'
            '      </thead>'
            f'      <tbody>{rows}</tbody>'
            '    </table>'
            '  </div>'

            '  <div style="display:flex;justify-content:flex-start;">'
            '    <button hx-get="/school-admin/registration/search-reset/" hx-target="#search-card-container" hx-swap="innerHTML"'
            '            style="display:inline-flex;align-items:center;gap:6px;background:#f1f5f9;border:1px solid #cbd5e1;color:#334155;padding:10px 22px;border-radius:8px;font-weight:600;font-size:13px;cursor:pointer;font-family:\'Inter\',sans-serif;transition:all 0.2s ease;">'
            '      <svg width="14" height="14" fill="none" stroke="currentColor" stroke-width="2.5" viewBox="0 0 24 24"><path d="M19 12H5"/><polyline points="12 19 5 12 12 5"/></svg>'
            '      Back'
            '    </button>'
            '  </div>'
            '</div>'
        )
    else:
        html = (
            '<div style="background:#ffffff;padding:28px;border-radius:12px;border:1px solid #4CAF50;">'
            '  <h3 style="margin:0 0 20px;color:#475569;font-size:18px;font-family:\'Plus Jakarta Sans\',sans-serif;font-weight:600;">Search Results</h3>'
            '  <div style="text-align:center;padding:48px 24px;color:#94a3b8;">'
            '    <svg width="48" height="48" fill="none" stroke="#cbd5e1" stroke-width="1.5" viewBox="0 0 24 24" style="margin-bottom:16px;"><path d="M21 21l-6-6m2-5a7 7 0 11-14 0 7 7 0 0114 0z"></path></svg>'
            '    <p style="margin:0 0 6px;font-size:15px;font-weight:500;color:#475569;">No records found</p>'
            f'    <p style="margin:0;font-size:13px;color:#94a3b8;">No students match &ldquo;{escape(query)}&rdquo; in {label} search.</p>'
            '  </div>'
            '  <div style="display:flex;justify-content:flex-start;">'
            '    <button hx-get="/school-admin/registration/search-reset/" hx-target="#search-card-container" hx-swap="innerHTML"'
            '            style="display:inline-flex;align-items:center;gap:6px;background:#f1f5f9;border:1px solid #cbd5e1;color:#334155;padding:10px 22px;border-radius:8px;font-weight:600;font-size:13px;cursor:pointer;font-family:\'Inter\',sans-serif;transition:all 0.2s ease;">'
            '      <svg width="14" height="14" fill="none" stroke="currentColor" stroke-width="2.5" viewBox="0 0 24 24"><path d="M19 12H5"/><polyline points="12 19 5 12 12 5"/></svg>'
            '      Back'
            '    </button>'
            '  </div>'
            '</div>'
        )
    return HttpResponse(html)


@login_required(login_url='login')
@school_admin_required
@never_cache
def admin_search_form_reset(request):
    """HTMX endpoint: return the empty search form shell to replace results."""
    return HttpResponse(_search_form_shell())


@login_required(login_url='login')
@school_admin_required
@never_cache
def admin_student_profile_card(request, student_id):
    """HTMX endpoint: return the student profile card HTML fragment."""
    school = get_request_school(request)
    try:
        student = Student.all_objects.select_related('guardian').get(pk=student_id, school=school)
    except Student.DoesNotExist:
        return HttpResponse(
            '<style>'
            '  .profile-back-btn { background:#ffffff; border:1px solid #cbd5e1; color:#334155; padding:10px 20px; border-radius:8px; font-weight:500; font-size:13px; cursor:pointer; font-family:"Inter",sans-serif; transition:all 0.2s ease; display:inline-flex; align-items:center; gap:6px; }'
            '  .profile-back-btn:hover { background:#f8fafc; border-color:#94a3b8; }'
            '</style>'
            '<div style="background:#ffffff;padding:28px;border-radius:12px;border:1px solid #e2e8f0;">'
            '  <h3 style="margin:0 0 24px;color:#1e3a8a;font-size:17px;font-family:\'Plus Jakarta Sans\',sans-serif;font-weight:600;">Student Profile</h3>'
            '  <div style="text-align:center;padding:48px 24px;color:#94a3b8;">'
            '    <p style="margin:0;font-size:15px;font-weight:500;color:#475569;">Student not found</p>'
            '  </div>'
            '  <div style="margin-top:32px;">'
            '    <button class="profile-back-btn" hx-get="/school-admin/registration/search-reset/" hx-target="#search-card-container" hx-swap="innerHTML">'
            '      &larr; Back to Search'
            '    </button>'
            '  </div>'
            '</div>'
        )

    guardian_name = student.guardian.name if student.guardian else '—'
    guardian_phone = student.guardian.phone if student.guardian else '—'
    gender_display = student.gender or 'Not Specified'
    religion_display = student.religion if hasattr(student, 'religion') and student.religion else '—'

    html = (
        '<style>'
        '  .profile-back-btn { background:linear-gradient(135deg,#1e3a8a 0%,#1e40af 100%); border:none; color:#ffffff; padding:12px 28px; border-radius:10px; font-weight:600; font-size:13px; cursor:pointer; font-family:"Inter",sans-serif; transition:all 0.2s ease; display:inline-flex; align-items:center; gap:8px; box-shadow:0 2px 8px rgba(30,58,138,0.25); }'
        '  .profile-back-btn:hover { background:linear-gradient(135deg,#1e40af 0%,#1d4ed8 100%); box-shadow:0 4px 12px rgba(30,58,138,0.35); transform:translateY(-1px); }'
        '  .profile-back-btn:active { transform:translateY(0); box-shadow:0 2px 6px rgba(30,58,138,0.2); }'
        '  .section-edit-btn { background:#ffffff; border:1px solid #e2e8f0; color:#2563eb; width:34px; height:34px; border-radius:8px; cursor:pointer; display:inline-flex; align-items:center; justify-content:center; transition:all 0.2s ease; flex-shrink:0; }'
        '  .section-edit-btn:hover { background:#f0f9ff; border-color:#2563eb; }'
        '  .student-delete-btn { background:linear-gradient(135deg,#dc2626 0%,#ef4444 100%); border:none; color:#ffffff; padding:12px 28px; border-radius:10px; font-weight:600; font-size:13px; cursor:pointer; font-family:"Inter",sans-serif; transition:all 0.2s ease; display:inline-flex; align-items:center; gap:8px; box-shadow:0 2px 8px rgba(220,38,38,0.25); }'
        '  .student-delete-btn:hover { background:linear-gradient(135deg,#b91c1c 0%,#dc2626 100%); box-shadow:0 4px 12px rgba(220,38,38,0.35); transform:translateY(-1px); }'
        '  .student-delete-btn:active { transform:translateY(0); box-shadow:0 2px 6px rgba(220,38,38,0.2); }'
        '</style>'

        '<div class="profile-card-wrap" style="background:#ffffff;padding:28px;border-radius:12px;border:1px solid #e2e8f0;">'

        # ── Premium Header Banner ──
        '  <div class="profile-banner" style="background:linear-gradient(135deg,#eff6ff 0%,#dbeafe 100%);border:1px solid #bfdbfe;border-radius:14px;padding:32px 36px;margin-bottom:28px;display:flex;align-items:center;gap:28px;">'
        '    <div style="position:relative;width:88px;height:88px;flex-shrink:0;">'
        '      <div style="width:88px;height:88px;border-radius:50%;background:rgba(255,255,255,0.6);backdrop-filter:blur(12px);-webkit-backdrop-filter:blur(12px);border:1px solid rgba(255,255,255,0.8);box-shadow:0 8px 24px rgba(0,0,0,0.08);display:flex;align-items:center;justify-content:center;">'
        '        <svg width="44" height="44" fill="none" stroke="#64748b" stroke-width="1.5" viewBox="0 0 24 24"><path d="M20 21v-2a4 4 0 0 0-4-4H8a4 4 0 0 0-4 4v2"/><circle cx="12" cy="7" r="4"/></svg>'
        '      </div>'
        '    </div>'
        '    <div>'
        f'      <h2 style="margin:0 0 8px;color:#1e3a8a;font-size:24px;font-family:\'Plus Jakarta Sans\',sans-serif;font-weight:600;letter-spacing:-0.01em;">{escape(student.name)}</h2>'
        f'      <p style="margin:0 0 4px;color:#475569;font-size:14px;font-weight:400;">Admission Number: {student.admission_no}</p>'
        f'      <p style="margin:0;color:#64748b;font-size:13px;font-weight:400;">{student.class_name} {student.stream}</p>'
        '    </div>'
        '  </div>'

        # ── Personal Information Card ──
        '  <div class="profile-info-card" style="background:#ffffff;border:1px solid #e2e8f0;border-radius:14px;padding:28px 32px;box-shadow:0 10px 25px -5px rgba(0,0,0,0.05),0 8px 10px -6px rgba(0,0,0,0.05);">'
        '    <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:24px;">'
        '      <h3 style="margin:0;color:#2e6b31;font-size:16px;font-family:\'Plus Jakarta Sans\',sans-serif;font-weight:600;">Personal Information</h3>'
        f'      <button class="section-edit-btn" hx-get="/school-admin/registration/profile/{student.id}/edit/" hx-target="#search-card-container" hx-swap="innerHTML" title="Edit personal details">'
        '        <svg width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24"><path d="M11 4H4a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2v-7"/><path d="M18.5 2.5a2.121 2.121 0 0 1 3 3L12 15l-4 1 1-4 9.5-9.5z"/></svg>'
        '      </button>'
        '    </div>'
        '    <div class="profile-info-grid" style="display:grid;grid-template-columns:repeat(3,1fr);gap:16px;">'

        # Name tile
        '      <div style="background:#f8fafc;border-radius:8px;padding:14px 16px;">'
        '        <p style="margin:0 0 4px;font-size:11px;font-weight:600;color:#64748b;letter-spacing:0.05em;text-transform:uppercase;">Name</p>'
        f'        <p style="margin:0;font-size:14px;font-weight:500;color:#0f172a;">{student.name.upper()}</p>'
        '      </div>'

        # Admission Number tile
        '      <div style="background:#f8fafc;border-radius:8px;padding:14px 16px;">'
        '        <p style="margin:0 0 4px;font-size:11px;font-weight:600;color:#64748b;letter-spacing:0.05em;text-transform:uppercase;">Admission Number</p>'
        f'        <p style="margin:0;font-size:14px;font-weight:500;color:#0f172a;">{student.admission_no}</p>'
        '      </div>'

        # Gender tile
        '      <div style="background:#f8fafc;border-radius:8px;padding:14px 16px;">'
        '        <p style="margin:0 0 4px;font-size:11px;font-weight:600;color:#64748b;letter-spacing:0.05em;text-transform:uppercase;">Gender</p>'
        f'        <p style="margin:0;font-size:14px;font-weight:500;color:#0f172a;">{gender_display}</p>'
        '      </div>'

        # Assessment Number tile
        '      <div style="background:#f8fafc;border-radius:8px;padding:14px 16px;">'
        '        <p style="margin:0 0 4px;font-size:11px;font-weight:600;color:#64748b;letter-spacing:0.05em;text-transform:uppercase;">Assessment Number</p>'
        f'        <p style="margin:0;font-size:14px;font-weight:500;color:#0f172a;">{student.assessment_no or "—"}</p>'
        '      </div>'

        # Class tile
        '      <div style="background:#f8fafc;border-radius:8px;padding:14px 16px;">'
        '        <p style="margin:0 0 4px;font-size:11px;font-weight:600;color:#64748b;letter-spacing:0.05em;text-transform:uppercase;">Class</p>'
        f'        <p style="margin:0;font-size:14px;font-weight:500;color:#0f172a;">{student.class_name} {student.stream}</p>'
        '      </div>'

        # Religion tile
        '      <div style="background:#f8fafc;border-radius:8px;padding:14px 16px;">'
        '        <p style="margin:0 0 4px;font-size:11px;font-weight:600;color:#64748b;letter-spacing:0.05em;text-transform:uppercase;">Religion</p>'
        f'        <p style="margin:0;font-size:14px;font-weight:500;color:#0f172a;">{religion_display}</p>'
        '      </div>'

        # Primary Contact tile
        '      <div style="background:#f8fafc;border-radius:8px;padding:14px 16px;">'
        '        <p style="margin:0 0 4px;font-size:11px;font-weight:600;color:#64748b;letter-spacing:0.05em;text-transform:uppercase;">Primary Contact</p>'
        f'        <p style="margin:0;font-size:14px;font-weight:500;color:#0f172a;">{guardian_phone}</p>'
        '      </div>'

        # Guardian Name tile
        '      <div style="background:#f8fafc;border-radius:8px;padding:14px 16px;">'
        '        <p style="margin:0 0 4px;font-size:11px;font-weight:600;color:#64748b;letter-spacing:0.05em;text-transform:uppercase;">Guardian Name</p>'
        f'        <p style="margin:0;font-size:14px;font-weight:500;color:#0f172a;">{guardian_name}</p>'
        '      </div>'

        '    </div>'
        '  </div>'

        # ── Actions Row ──
        '  <div style="margin-top:32px;">'
        '    <button class="profile-back-btn" hx-get="/school-admin/registration/search-reset/" hx-target="#search-card-container" hx-swap="innerHTML">'
        '      &larr; Back to Search'
        '    </button>'
        '  </div>'

        # ── Delete Student (centered, bottom) ──
        '  <div style="margin-top:24px;display:flex;justify-content:center;">'
        f'    <button class="student-delete-btn" hx-post="/school-admin/registration/profile/{student.id}/delete/" hx-target="#search-card-container" hx-swap="innerHTML" hx-confirm="Are you sure you want to delete {escape(student.name)}? This action cannot be undone.">'
        '      <svg width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24"><path d="M3 6h18"/><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6m3 0V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"/><line x1="10" y1="11" x2="10" y2="17"/><line x1="14" y1="11" x2="14" y2="17"/></svg>'
        '      Delete Student'
        '    </button>'
        '  </div>'

        '</div>'
    )
    return HttpResponse(html)


INPUT_STYLE = 'width:100%;padding:10px 12px;border:1px solid #d1d5db;border-radius:8px;box-sizing:border-box;font-size:14px;color:#0f172a;background:#ffffff;font-family:"Inter",sans-serif;transition:border-color 0.2s;'
LABEL_STYLE = 'margin:0 0 6px;font-size:11px;font-weight:600;color:#64748b;letter-spacing:0.05em;text-transform:uppercase;'
TILE_STYLE = 'background:#f8fafc;border-radius:8px;padding:14px 16px;'


@login_required(login_url='login')
@school_admin_required
@never_cache
def admin_student_profile_edit(request, student_id):
    """HTMX endpoint: return an editable form for the student profile."""
    school = get_request_school(request)
    try:
        student = Student.all_objects.select_related('guardian').get(pk=student_id, school=school)
    except Student.DoesNotExist:
        return HttpResponse('<div style="padding:40px;text-align:center;color:#94a3b8;">Student not found.</div>')

    guardian_name = student.guardian.name if student.guardian else ''
    guardian_phone = student.guardian.phone if student.guardian else ''

    from .constants import GRADE_CHOICES
    grades = GRADE_CHOICES if school else []
    grade_options = ''
    for g in grades:
        sel = ' selected' if g == student.class_name else ''
        grade_options += f'<option value="{g}"{sel}>{g}</option>'

    from ..models import Stream as StreamModel
    streams = list(
        StreamModel.all_objects.filter(school=school)
        .values_list('name', flat=True).distinct().order_by('name')
    ) if school else ['Main']
    stream_options = ''
    for s_val in streams:
        sel = ' selected' if s_val == student.stream else ''
        stream_options += f'<option value="{s_val}"{sel}>{s_val}</option>'

    gender_options = ''
    for g_val in ['Male', 'Female', 'Not Specified']:
        sel = ' selected' if g_val == student.gender else ''
        gender_options += f'<option value="{g_val}"{sel}>{g_val}</option>'

    religion_options = ''
    for r_val in ['CRE', 'IRE', 'None']:
        sel = ' selected' if r_val == student.religion else ''
        religion_options += f'<option value="{r_val}"{sel}>{r_val}</option>'

    html = (
        '<style>'
        '  .ios-edit-wrap { background:#ffffff; padding:0; border-radius:16px; }'
        '  .ios-edit-header { background:linear-gradient(135deg,#eff6ff 0%,#dbeafe 100%); border:1px solid #bfdbfe; border-radius:14px; padding:28px 36px; margin-bottom:24px; display:flex; align-items:center; gap:24px; }'
        '  .ios-edit-avatar { width:72px; height:72px; border-radius:50%; background:rgba(255,255,255,0.6); backdrop-filter:blur(12px); -webkit-backdrop-filter:blur(12px); border:1px solid rgba(255,255,255,0.8); box-shadow:0 8px 24px rgba(0,0,0,0.08); display:flex; align-items:center; justify-content:center; flex-shrink:0; }'
        '  .ios-edit-card { background:#ffffff; border:1px solid #e2e8f0; border-radius:14px; padding:28px 32px; box-shadow:0 10px 25px -5px rgba(0,0,0,0.05),0 8px 10px -6px rgba(0,0,0,0.05); margin-bottom:24px; }'
        '  .ios-edit-tile { background:#f8fafc; border-radius:10px; padding:14px 16px; transition:background 0.2s ease; }'
        '  .ios-edit-tile:hover { background:#f1f5f9; }'
        '  .ios-edit-label { margin:0 0 6px; font-size:11px; font-weight:600; color:#64748b; letter-spacing:0.05em; text-transform:uppercase; }'
        '  .ios-edit-input { width:100%; padding:10px 12px; border:1px solid #e2e8f0; border-radius:8px; box-sizing:border-box; font-size:14px; color:#0f172a; background:#ffffff; font-family:"Inter",sans-serif; transition:all 0.2s ease; outline:none; }'
        '  .ios-edit-input:focus { border-color:#2563eb; box-shadow:0 0 0 3px rgba(37,99,235,0.12); }'
        '  .ios-edit-select { width:100%; padding:10px 12px; border:1px solid #e2e8f0; border-radius:8px; box-sizing:border-box; font-size:14px; color:#0f172a; background:#ffffff; font-family:"Inter",sans-serif; transition:all 0.2s ease; outline:none; appearance:none; background-image:url("data:image/svg+xml,%3Csvg xmlns=\'http://www.w3.org/2000/svg\' width=\'12\' height=\'12\' viewBox=\'0 0 24 24\' fill=\'none\' stroke=\'%2394a3b8\' stroke-width=\'2\'%3E%3Cpath d=\'M6 9l6 6 6-6\'/%3E%3C/svg%3E"); background-repeat:no-repeat; background-position:right 12px center; padding-right:32px; }'
        '  .ios-edit-select:focus { border-color:#2563eb; box-shadow:0 0 0 3px rgba(37,99,235,0.12); }'
        '  .ios-save-btn { background:#4CAF50; color:#ffffff; padding:12px 28px; border:none; border-radius:10px; font-weight:600; font-size:14px; cursor:pointer; font-family:"Inter",sans-serif; transition:all 0.2s ease; display:inline-flex; align-items:center; gap:8px; box-shadow:0 2px 8px rgba(76,175,80,0.25); }'
        '  .ios-save-btn:hover { background:#43A047; box-shadow:0 4px 12px rgba(76,175,80,0.35); transform:translateY(-1px); }'
        '  .ios-save-btn:active { transform:translateY(0); }'
        '  .ios-cancel-btn { background:#ffffff; color:#334155; padding:12px 28px; border:1px solid #e2e8f0; border-radius:10px; font-weight:600; font-size:14px; cursor:pointer; font-family:"Inter",sans-serif; transition:all 0.2s ease; display:inline-flex; align-items:center; gap:8px; }'
        '  .ios-cancel-btn:hover { background:#f8fafc; border-color:#94a3b8; }'
        '  .ios-section-title { margin:0 0 24px; color:#2e6b31; font-size:16px; font-family:"Plus Jakarta Sans",sans-serif; font-weight:600; display:flex; align-items:center; gap:8px; }'
        '</style>'

        '<div class="ios-edit-wrap">'

        # ── Header ──
        '  <div class="ios-edit-header">'
        '    <div class="ios-edit-avatar">'
        '      <svg width="36" height="36" fill="none" stroke="#64748b" stroke-width="1.5" viewBox="0 0 24 24"><path d="M11 4H4a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2v-7"/><path d="M18.5 2.5a2.121 2.121 0 0 1 3 3L12 15l-4 1 1-4 9.5-9.5z"/></svg>'
        '    </div>'
        '    <div>'
        f'      <h2 style="margin:0 0 6px;color:#1e3a8a;font-size:20px;font-family:\'Plus Jakarta Sans\',sans-serif;font-weight:600;">Editing: {escape(student.name)}</h2>'
        '      <p style="margin:0;color:#475569;font-size:13px;">Update the student\'s personal information below</p>'
        '    </div>'
        '  </div>'

        # ── Edit Form ──
        f'  <form hx-post="/school-admin/registration/profile/{student.id}/save/" hx-target="#search-card-container" hx-swap="innerHTML">'
        f'    <input type="hidden" name="csrfmiddlewaretoken" value="{get_token(request)}">'

        # ── Personal Information Section ──
        '    <div class="ios-edit-card">'
        '      <h3 class="ios-section-title">'
        '        <svg width="18" height="18" fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24"><path d="M20 21v-2a4 4 0 0 0-4-4H8a4 4 0 0 0-4 4v2"/><circle cx="12" cy="7" r="4"/></svg>'
        '        Personal Information'
        '      </h3>'
        '    <div class="profile-info-grid" style="display:grid;grid-template-columns:repeat(3,1fr);gap:16px;">'

        # Name
        '        <div class="ios-edit-tile">'
        '          <label class="ios-edit-label">Full Name</label>'
        f'          <input type="text" name="name" value="{escape(student.name)}" required class="ios-edit-input" placeholder="Enter full name...">'
        '        </div>'

        # Admission Number
        '        <div class="ios-edit-tile">'
        '          <label class="ios-edit-label">Admission Number</label>'
        f'          <input type="text" name="admission_no" value="{escape(student.admission_no)}" required pattern="^[A-Za-z0-9]+$" title="Alphanumeric only (e.g. ADM001)" class="ios-edit-input" placeholder="e.g. ADM001">'
        '        </div>'

        # Gender
        '        <div class="ios-edit-tile">'
        '          <label class="ios-edit-label">Gender</label>'
        f'          <select name="gender" class="ios-edit-select">{gender_options}</select>'
        '        </div>'

        # Assessment Number
        '        <div class="ios-edit-tile">'
        '          <label class="ios-edit-label">Assessment Number</label>'
        f'          <input type="text" name="assessment_no" value="{escape(student.assessment_no or "")}" class="ios-edit-input" placeholder="Enter assessment number...">'
        '        </div>'

        # Class
        '        <div class="ios-edit-tile">'
        '          <label class="ios-edit-label">Class / Grade</label>'
        f'          <select name="class_name" required class="ios-edit-select">{grade_options}</select>'
        '        </div>'

        # Stream
        '        <div class="ios-edit-tile">'
        '          <label class="ios-edit-label">Stream</label>'
        f'          <select name="stream" required class="ios-edit-select">{stream_options}</select>'
        '        </div>'

        # Religion
        '        <div class="ios-edit-tile">'
        '          <label class="ios-edit-label">Religion</label>'
        f'          <select name="religion" class="ios-edit-select">{religion_options}</select>'
        '        </div>'

        '      </div>'
        '    </div>'

        # ── Guardian Information Section ──
        '    <div class="ios-edit-card">'
        '      <h3 class="ios-section-title">'
        '        <svg width="18" height="18" fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24"><path d="M17 21v-2a4 4 0 0 0-4-4H5a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/><path d="M23 21v-2a4 4 0 0 0-3-3.87"/><path d="M16 3.13a4 4 0 0 1 0 7.75"/></svg>'
        '        Guardian Information'
        '      </h3>'
        '      <div class="ios-edit-grid" style="display:grid;grid-template-columns:repeat(2,1fr);gap:16px;">'

        # Guardian Name
        '        <div class="ios-edit-tile">'
        '          <label class="ios-edit-label">Guardian Name</label>'
        f'          <input type="text" name="guardian_name" value="{escape(guardian_name)}" class="ios-edit-input" placeholder="Enter guardian name...">'
        '        </div>'

        # Primary Contact
        '        <div class="ios-edit-tile">'
        '          <label class="ios-edit-label">Primary Contact</label>'
        f'          <input type="tel" name="guardian_phone" value="{escape(guardian_phone)}" class="ios-edit-input" placeholder="Enter phone number...">'
        '        </div>'

        '      </div>'
        '    </div>'

        # ── Action Buttons ──
        '    <div style="display:flex;gap:12px;align-items:center;">'
        '      <button type="submit" class="ios-save-btn">'
        '        <svg width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24"><path d="M20 6L9 17l-5-5"/></svg>'
        '        Save Changes'
        '      </button>'
        '      <button type="button" class="ios-cancel-btn" hx-get="/school-admin/registration/profile/' + str(student.id) + '/" hx-target="#search-card-container" hx-swap="innerHTML">'
        '        <svg width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg>'
        '        Cancel'
        '      </button>'
        '    </div>'
        '  </form>'

        '</div>'
    )
    return HttpResponse(html)


@login_required(login_url='login')
@school_admin_required
@never_cache
def admin_student_profile_save(request, student_id):
    """HTMX endpoint: save edited student profile and return the profile card."""
    school = get_request_school(request)
    try:
        student = Student.all_objects.select_related('guardian').get(pk=student_id, school=school)
    except Student.DoesNotExist:
        return HttpResponse('<div style="padding:40px;text-align:center;color:#94a3b8;">Student not found.</div>')

    if request.method != 'POST':
        return admin_student_profile_card(request, student_id)

    student.name = request.POST.get('name', student.name).strip()
    student.admission_no = request.POST.get('admission_no', student.admission_no).strip()
    student.gender = request.POST.get('gender', student.gender)
    assessment_raw = request.POST.get('assessment_no', '').strip()
    student.assessment_no = assessment_raw if assessment_raw else None
    student.class_name = request.POST.get('class_name', student.class_name)
    old_stream = student.stream
    student.stream = request.POST.get('stream', student.stream)
    new_stream = student.stream
    student.religion = request.POST.get('religion', student.religion)

    if Student.objects.filter(school=school, admission_no=student.admission_no, is_active=True).exclude(pk=student.pk).exists():
        error_html = (
            '<div style="background:#fef2f2;border:1px solid #fecaca;border-radius:12px;padding:16px 20px;margin-bottom:16px;display:flex;align-items:center;gap:12px;">'
            '  <svg width="20" height="20" fill="none" stroke="#ef4444" stroke-width="2" viewBox="0 0 24 24"><circle cx="12" cy="12" r="10"/><line x1="15" y1="9" x2="9" y2="15"/><line x1="9" y1="9" x2="15" y2="15"/></svg>'
            '  <span style="color:#991b1b;font-size:14px;font-weight:500;">Admission number already exists. Please choose a different one.</span>'
            '</div>'
        )
        # Return edit form with error
        edit_html = admin_student_profile_edit(request, student_id)
        return HttpResponse(error_html + edit_html.content.decode('utf-8'))

    try:
        student.save()
        # Audit: log stream change
        if old_stream != new_stream:
            from students.models import SecurityAuditLog
            SecurityAuditLog.objects.create(
                actor=request.user,
                client_ip=request.META.get('REMOTE_ADDR'),
                action='update',
                target_model='students.student',
                target_id=str(student.pk),
                target_fields=['stream'],
                old_values={'stream': old_stream},
                new_values={'stream': new_stream},
                school_id_snapshot=school.pk if school else None,
            )
    except Exception:
        logger.exception("Profile save failed for student_id=%s", student_id)
        error_html = (
            '<div style="background:#fef2f2;border:1px solid #fecaca;border-radius:12px;padding:16px 20px;margin-bottom:16px;display:flex;align-items:center;gap:12px;">'
            '  <svg width="20" height="20" fill="none" stroke="#ef4444" stroke-width="2" viewBox="0 0 24 24"><circle cx="12" cy="12" r="10"/><line x1="15" y1="9" x2="9" y2="15"/><line x1="9" y1="9" x2="15" y2="15"/></svg>'
            '  <span style="color:#991b1b;font-size:14px;font-weight:500;">Error saving changes. Please try again or contact support if the problem persists.</span>'
            '</div>'
        )
        edit_html = admin_student_profile_edit(request, student_id)
        return HttpResponse(error_html + edit_html.content.decode('utf-8'))

    g_name = request.POST.get('guardian_name', '').strip()
    g_phone = request.POST.get('guardian_phone', '').strip()
    if student.guardian and g_name:
        student.guardian.name = g_name
        if g_phone:
            student.guardian.phone = g_phone
        student.guardian.save()
    elif g_name and g_phone:
        guardian, _ = Guardian.all_objects.get_or_create(
            school=school, phone=g_phone,
            defaults={'name': g_name}
        )
        student.guardian = guardian
        student.save()

    messages.success(request, f"Student '{student.name}' updated successfully.")

    student = Student.all_objects.select_related('guardian').get(pk=student.pk, school=school)

    success_html = (
        '<div style="background:#f0fdf4;border:1px solid #bbf7d0;border-radius:12px;padding:16px 20px;margin-bottom:16px;display:flex;align-items:center;gap:12px;">'
        '  <svg width="20" height="20" fill="none" stroke="#43A047" stroke-width="2" viewBox="0 0 24 24"><path d="M22 11.08V12a10 10 0 1 1-5.93-9.14"/><polyline points="22 4 12 14.01 9 11.01"/></svg>'
        f'  <span style="color:#166534;font-size:14px;font-weight:500;">Student \'{escape(student.name)}\' updated successfully.</span>'
        '</div>'
    )

    profile_html = admin_student_profile_card(request, student_id)
    return HttpResponse(success_html + profile_html.content.decode('utf-8'))


@login_required(login_url='login')
@school_admin_required
@never_cache
def admin_student_delete(request, student_id):
    """HTMX endpoint: soft-delete a student and return the search form shell."""
    from django.utils import timezone
    school = get_request_school(request)
    try:
        student = Student.all_objects.get(pk=student_id, school=school)
        student_name = student.name
        student.is_active = False
        student.status = 'Removed'
        student.date_removed = timezone.now()
        student.deleted_by = request.user
        student.save(update_fields=['is_active', 'status', 'date_removed', 'deleted_by'])
        messages.success(request, f"Student '{student_name}' has been removed successfully.")
    except Student.DoesNotExist:
        messages.error(request, "Student not found.")

    # Return the search form shell (same as admin_search_form_reset)
    return HttpResponse(_search_form_shell())


def _offrolled_csv_response(school, q, grade, kind):
    """CSV body shared by the Removed and Graduates exports.

    Rows come from the same helper that builds each on-screen table, so a
    download always matches what the admin sees.
    """
    import csv
    import io as _io

    rows = _offrolled_students_list(school, q, grade, kind=kind)
    graduates = kind == 'graduates'

    buf = _io.StringIO(newline='')
    writer = csv.writer(buf)
    writer.writerow([
        'Name', 'Admission No', 'Assessment No', 'Class', 'Stream',
        'Status', 'Gender', 'Religion', 'Guardian Name', 'Guardian Phone',
        'Graduated By' if graduates else 'Removed By',
        'Graduated On' if graduates else 'Date Removed',
    ])
    for r in rows:
        removed_at = r['removed_at']
        writer.writerow([
            r['name'], r['admission_no'], r['assessment_no'],
            r['class_name'], r['stream'],
            'Graduated' if r.get('status') == 'Graduated' else 'Removed',
            r['gender'], r['religion'],
            r['guardian_name'], r['guardian_phone'],
            r['removed_by_name'],
            removed_at.strftime('%d/%m/%Y') if removed_at else '',
        ])

    filename = (
        f'graduates_{datetime.date.today().isoformat()}.csv' if graduates
        else f'removed_students_{datetime.date.today().isoformat()}.csv'
    )
    response = HttpResponse(
        '\ufeff' + buf.getvalue(),
        content_type='text/csv; charset=utf-8',
    )
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    return response


@login_required(login_url='login')
@school_admin_required
@never_cache
def admin_removed_export(request):
    """CSV export for the Removed Students tab (honours the q + grade filters)."""
    school = get_request_school(request)
    if not school:
        raise Http404
    return _offrolled_csv_response(
        school,
        request.GET.get('q', '').strip(),
        request.GET.get('grade', '').strip(),
        kind='removed',
    )


@login_required(login_url='login')
@school_admin_required
@never_cache
def admin_graduates_export(request):
    """CSV export for the Graduates tab — the Graduation Roll (q + grade filters)."""
    school = get_request_school(request)
    if not school:
        raise Http404
    return _offrolled_csv_response(
        school,
        request.GET.get('q', '').strip(),
        request.GET.get('grade', '').strip(),
        kind='graduates',
    )


@login_required(login_url='login')
@school_admin_required
@never_cache
def admin_student_analytics(request, student_id):
    """HTMX endpoint: premium student analytics dashboard shell."""
    from django.db.models import Avg
    from ..models import ExamSummary, Mark, Subject

    school = get_request_school(request)
    try:
        student = Student.all_objects.select_related('guardian').get(pk=student_id, school=school)
    except Student.DoesNotExist:
        return HttpResponse(
            '<div style="background:#ffffff;padding:28px;border-radius:12px;border:1px solid #e2e8f0;text-align:center;">'
            '  <p style="color:#94a3b8;font-size:15px;margin:0;">Student not found.</p>'
            '  <div style="margin-top:24px;">'
            '    <button class="an-back-btn" hx-get="/school-admin/registration/search-reset/" hx-target="#search-card-container" hx-swap="innerHTML">&larr; Back to Search</button>'
            '  </div>'
            '</div>'
        )

    initials = ''.join([w[0] for w in student.name.split()[:2]]).upper()

    from django.db.models import Case, When, IntegerField
    exam_order = Case(
        When(exam_name__icontains='Opener', then=1),
        When(exam_name__icontains='Mid', then=2),
        When(exam_name__icontains='End', then=3),
        default=0,
        output_field=IntegerField(),
    )
    latest = (
        ExamSummary.all_objects.filter(student=student, school=school)
        .annotate(exam_sort=exam_order)
        .order_by('-year', '-term', '-exam_sort')
        .first()
    )
    all_exams = list(
        ExamSummary.all_objects.filter(student=student, school=school)
        .annotate(exam_sort=exam_order)
        .order_by('-year', '-term', '-exam_sort')[:10]
    )
    total_students_in_class = (
        Student.all_objects.filter(school=school, class_name=student.class_name, stream=student.stream, is_active=True)
        .count()
    )
    total_students_in_grade = (
        Student.all_objects.filter(school=school, class_name=student.class_name, is_active=True)
        .count()
    )

    if latest:
        mean_marks = round(latest.total_marks / latest.subject_count, 1) if latest.subject_count else 0
        total_points = latest.total_points
        overall_pos = f"{latest.grade_rank}/{total_students_in_grade}" if latest.grade_rank else "—"
        stream_pos = f"{latest.stream_rank}/{total_students_in_class}" if latest.stream_rank else "—"
        mean_grade = latest.overall_plv or "—"
    else:
        mean_marks = 0
        total_points = 0
        overall_pos = "—"
        stream_pos = "—"
        mean_grade = "—"

    prev_exam = all_exams[1] if len(all_exams) > 1 else None
    if latest and prev_exam and prev_exam.subject_count:
        prev_mean = round(prev_exam.total_marks / prev_exam.subject_count, 1)
        marks_trend = round(mean_marks - prev_mean, 1)
    else:
        marks_trend = 0

    trend_icon = '▲' if marks_trend > 0 else ('▼' if marks_trend < 0 else '—')
    trend_color = '#43A047' if marks_trend > 0 else ('#ef4444' if marks_trend < 0 else '#94a3b8')

    term_choices = [('Term 1', 'Term 1'), ('Term 2', 'Term 2'), ('Term 3', 'Term 3')]
    current_term = latest.term if latest else student.term
    term_options = ''
    for t_val, t_label in term_choices:
        sel = ' selected' if t_val == current_term else ''
        term_options += f'<option value="{t_val}"{sel}>{t_label}</option>'

    exam_rows = ''
    for idx, ex in enumerate(all_exams):
        ex_mean = round(ex.total_marks / ex.subject_count, 1) if ex.subject_count else 0
        ex_rows_inner = (
            '<tr style="border-bottom:1px solid #f1f5f9;">'
            f'  <td style="padding:12px 16px;font-size:13px;color:#475569;font-weight:500;">{ex.exam_name}</td>'
            f'  <td style="padding:12px 16px;font-size:13px;color:#475569;">{ex.term}</td>'
            f'  <td style="padding:12px 16px;font-size:13px;color:#475569;">{ex.year}</td>'
            f'  <td style="padding:12px 16px;font-size:13px;color:#0f172a;font-weight:600;">{ex.total_marks}</td>'
            f'  <td style="padding:12px 16px;font-size:13px;color:#0f172a;font-weight:600;">{ex_mean}%</td>'
            f'  <td style="padding:12px 16px;font-size:13px;color:#0f172a;font-weight:600;">{ex.total_points}</td>'
            f'  <td style="padding:12px 16px;font-size:13px;color:#475569;">{ex.grade_rank or "—"}</td>'
            f'  <td style="padding:12px 16px;font-size:13px;color:#475569;">{ex.stream_rank or "—"}</td>'
            f'  <td style="padding:12px 16px;font-size:13px;">'
            f'    <span style="background:{"#dcfce7" if ex.overall_plv and (ex.overall_plv.startswith("EE") or ex.overall_plv.startswith("ME")) else "#ffedd5" if ex.overall_plv and ex.overall_plv.startswith("AE") else "#fee2e2"};'
            f'    color:{"#166534" if ex.overall_plv and (ex.overall_plv.startswith("EE") or ex.overall_plv.startswith("ME")) else "#854d0e" if ex.overall_plv and ex.overall_plv.startswith("AE") else "#991b1b"};'
            f'    padding:4px 10px;border-radius:6px;font-size:12px;font-weight:600;">{ex.overall_plv or "—"}</span>'
            '  </td>'
            '</tr>'
        )
        exam_rows += ex_rows_inner

    if not exam_rows:
        exam_rows = (
            '<tr><td colspan="9" style="padding:40px;text-align:center;color:#94a3b8;font-size:14px;">No exam data available yet.</td></tr>'
        )

    # ── Subject performance + chart data (single pass) ──
    chart_labels = []
    chart_student_data = []
    chart_form_data = []
    chart_target_data = []
    subject_perf_rows = ''
    if latest:
        latest_marks = list(
            Mark.all_objects.filter(
                student=student, school=school,
                year=latest.year, term=latest.term, exam_type=latest.exam_name,
            ).select_related('subject')
        )
        latest_subj_ids = {mk.subject_id for mk in latest_marks if mk.subject_id}
        earlier_marks = Mark.all_objects.filter(
            student=student, school=school,
            year=latest.year, term=latest.term,
        ).exclude(exam_type=latest.exam_name).select_related('subject')
        for mk in earlier_marks:
            if mk.subject_id and mk.subject_id not in latest_subj_ids:
                latest_subj_ids.add(mk.subject_id)
                latest_marks.append(mk)
        latest_marks = dedup_marks_latest_by_code(latest_marks)
        subject_names_map = {
            s.code: s.name for s in Subject.all_objects.filter(school=school)
        }
        class_avgs = {}
        class_stream_avg = Mark.all_objects.filter(
            school=school, student__class_name=student.class_name, student__stream=student.stream,
            year=latest.year, term=latest.term, exam_type=latest.exam_name,
            is_absent=False, score__gt=0,
        ).values('subject__code').annotate(avg=Avg('score'))
        for row in class_stream_avg:
            class_avgs[row['subject__code']] = round(row['avg'], 1)

        grade_avgs = {}
        all_grade_avg = Mark.all_objects.filter(
            school=school, student__class_name=student.class_name,
            year=latest.year, term=latest.term, exam_type=latest.exam_name,
            is_absent=False, score__gt=0,
        ).values('subject__code').annotate(avg=Avg('score'))
        for row in all_grade_avg:
            grade_avgs[row['subject__code']] = round(row['avg'], 1)

        target_marks = {}
        if prev_exam:
            prev_marks = Mark.all_objects.filter(
                student=student, school=school,
                year=prev_exam.year, term=prev_exam.term, exam_type=prev_exam.exam_name,
                is_absent=False, score__gt=0,
            ).values('subject__code').annotate(prev_avg=Avg('score'))
            for row in prev_marks:
                target_marks[row['subject__code']] = round(row['prev_avg'], 1)

        subject_class_ranks = {}
        if latest:
            all_students_marks = Mark.all_objects.filter(
                school=school, student__class_name=student.class_name, student__stream=student.stream,
                year=latest.year, term=latest.term,
                is_absent=False, score__gt=0,
            ).select_related('subject').order_by('-exam_type')
            from collections import defaultdict
            subj_scores = defaultdict(list)
            seen_per_student = {}
            for m in all_students_marks:
                key = (m.student_id, m.subject.code if m.subject else '')
                if key not in seen_per_student:
                    seen_per_student[key] = m
                    code = m.subject.code if m.subject else ''
                    if code:
                        subj_scores[code].append((m.student_id, m.score))
            for s_code, s_list in subj_scores.items():
                s_list.sort(key=lambda x: -x[1])
                rank_map = {}
                for idx, (sid, _) in enumerate(s_list, 1):
                    rank_map[sid] = idx
                total_in_subj = len(s_list)
                subject_class_ranks[s_code] = (rank_map, total_in_subj)

        SUBJ_SHORT = {
            '901': 'Eng', '902': 'Kisw', '903': 'Maths', '904': 'KSL',
            '905': 'IS', '906': 'Agr', '907': 'Soc', '908': 'CRE',
            '909': 'IRE', '910': 'HRE', '911': 'CAS', '912': 'PRE',
        }
        for mk in sorted(latest_marks, key=lambda x: (x.subject.code if x.subject else '')):
            if mk.is_absent or mk.score is None:
                continue
            code = mk.subject.code if mk.subject else ''
            sc = mk.score
            c_avg = class_avgs.get(code, 0)
            tgt = 0

            chart_labels.append(SUBJ_SHORT.get(code, code))
            chart_student_data.append(sc)
            chart_form_data.append(c_avg)

            subj_name = subject_names_map.get(code, code)
            dev_exam = round(sc - c_avg, 1) if c_avg else 0
            dev_target = round(sc - tgt, 1) if tgt else 0
            dev_exam_clr = '#43A047' if dev_exam > 0 else ('#ef4444' if dev_exam < 0 else '#94a3b8')
            dev_tgt_clr = '#43A047' if dev_target > 0 else ('#ef4444' if dev_target < 0 else '#94a3b8')
            dev_exam_svg = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="' + dev_exam_clr + '" stroke-width="2.5"><path d="M7 7l5 5 5-5"/></svg>' if dev_exam > 0 else '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="' + dev_exam_clr + '" stroke-width="2.5"><path d="M7 17l5-5 5 5"/></svg>' if dev_exam < 0 else ''
            dev_tgt_svg = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="' + dev_tgt_clr + '" stroke-width="2.5"><path d="M7 7l5 5 5-5"/></svg>' if dev_target > 0 else '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="' + dev_tgt_clr + '" stroke-width="2.5"><path d="M7 17l5-5 5 5"/></svg>' if dev_target < 0 else ''
            rank_data = subject_class_ranks.get(code, (None, 0))
            stream_rank = f"{rank_data[0].get(student.id, '—')} / {rank_data[1]}" if rank_data[0] else "—"
            subject_perf_rows += (
                '<tr style="border-bottom:1px solid #f1f5f9;">'
                f'  <td style="padding:14px 20px;font-size:13px;color:#0f172a;font-weight:600;">{subj_name}</td>'
                f'  <td style="padding:14px 20px;font-size:13px;color:#0f172a;font-weight:500;">{sc}%</td>'
                f'  <td style="padding:14px 20px;font-size:13px;">'
                f'    <span style="display:inline-flex;align-items:center;gap:3px;color:{dev_exam_clr};font-weight:600;">'
                f'      {dev_exam_svg} {dev_exam:+.0f}'
                '    </span>'
                '  </td>'
                f'  <td style="padding:14px 20px;font-size:13px;">'
                f'    <span style="display:inline-flex;align-items:center;gap:3px;color:{dev_tgt_clr};font-weight:600;">'
                f'      {dev_tgt_svg} {dev_target:+.0f}'
                '    </span>'
                '  </td>'
                f'  <td style="padding:14px 20px;font-size:13px;color:#0f172a;font-weight:500;">{safe_level(mk.performance_level, "—")}</td>'
                f'  <td style="padding:14px 20px;font-size:13px;color:#475569;font-weight:500;">{stream_rank}</td>'
                '</tr>'
            )
    if not chart_labels:
        chart_labels = ['No Data']
        chart_student_data = [0]
        chart_form_data = [0]
        chart_target_data = [0]
    if not subject_perf_rows:
        subject_perf_rows = (
            '<tr><td colspan="6" style="padding:40px;text-align:center;color:#94a3b8;font-size:14px;">No subject marks available for this exam.</td></tr>'
        )

    # ── Build clean JSON for chart data ──
    import json as _json
    has_chart_data = bool(chart_labels) and chart_labels != ['No Data']
    chart_labels_json = _json.dumps(chart_labels)
    chart_student_data_json = _json.dumps(chart_student_data)
    chart_form_data_json = _json.dumps(chart_form_data)
    chart_target_data_json = _json.dumps(chart_target_data)
    chart_student_name = student.name.split()[0].upper() if student.name else 'STUDENT'
    chart_class_label = f"{student.class_name} {student.stream}" if student.class_name else 'Class'

    # ── Performance Over Time chart data (from Mark records, not ExamSummary) ──
    grade_abbr = student.class_name.replace('Grade', 'G').strip() if student.class_name else 'G'
    TERM_SHORT = {'Term 1': 'T1', 'Term 2': 'T2', 'Term 3': 'T3'}
    EXAM_SHORT = {
        'Opener Assessment': 'OPENER',
        'Mid Term Assessment': 'MID-TERM',
        'End of Term Assessment': 'END TERM',
    }

    from django.db.models import Case, When, IntegerField as IntF
    exam_sort_expr = Case(
        When(exam_type__icontains='Opener', then=1),
        When(exam_type__icontains='Mid', then=2),
        When(exam_type__icontains='End', then=3),
        default=0,
        output_field=IntF(),
    )
    mark_exams = (
        Mark.all_objects.filter(student=student, school=school, is_absent=False, score__gt=0)
        .values('exam_type', 'term', 'year')
        .annotate(exam_sort=exam_sort_expr)
        .order_by('-year', '-term', 'exam_sort')
        .distinct()
    )

    timeline_labels = []
    timeline_student_scores = []
    for me in mark_exams:
        ex_marks = list(
            Mark.all_objects.filter(
                student=student, school=school,
                year=me['year'], term=me['term'], exam_type=me['exam_type'],
                is_absent=False, score__gt=0,
            )
        )
        if ex_marks:
            mean_score = round(sum(m.score for m in ex_marks) / len(ex_marks), 1)
        else:
            mean_score = 0
        term_short = TERM_SHORT.get(me['term'], me['term'])
        exam_short = EXAM_SHORT.get(me['exam_type'], me['exam_type'][:8].upper() if me['exam_type'] else 'EXAM')
        timeline_labels.append(f"{grade_abbr} {term_short}, {exam_short}, {me['year']}")
        timeline_student_scores.append(mean_score)

    timeline_labels_json = _json.dumps(timeline_labels)
    timeline_student_json = _json.dumps(timeline_student_scores)
    has_timeline_data = bool(timeline_labels)

    html = (
        '<style>'
        '  .an-back-btn { background:#f1f5f9; border:1px solid #cbd5e1; color:#334155; padding:10px 22px; border-radius:8px; font-weight:600; font-size:13px; cursor:pointer; font-family:"Inter","Plus Jakarta Sans",sans-serif; transition:all 0.2s ease; display:inline-flex; align-items:center; gap:6px; }'
        '  .an-back-btn:hover { background:#e2e8f0; border-color:#94a3b8; }'
        '  .an-pill { display:inline-flex; align-items:center; gap:8px; cursor:pointer; font-size:14px; color:#475569; font-weight:500; padding:12px 16px; border:1px solid #d1d5db; border-radius:8px; background:#ffffff; transition:all 0.2s; font-family:"Inter",sans-serif; }'
        '  .an-pill:hover { border-color:#94a3b8; background:#f9fafb; }'
        '  .an-pill.active { border-color:#4CAF50; background:#f0fdf4; color:#166534; font-weight:600; }'
        '  .an-pill input[type=radio] { display:none; }'
        '  .an-curriculum-link { font-size:14px; color:#475569; font-weight:500; cursor:pointer; border-bottom:2px solid #4CAF50; padding-bottom:2px; display:inline-block; text-decoration:none; }'
        '  .an-curriculum-link:hover { color:#43A047; }'
        '  .an-dropdown-btn-green { background:#4CAF50; border:none; color:#ffffff; padding:10px 20px; border-radius:8px; font-size:13px; font-weight:600; cursor:pointer; font-family:"Inter",sans-serif; transition:all 0.15s; display:inline-flex; align-items:center; gap:8px; box-shadow:0 2px 6px rgba(76,175,80,0.3); }'
        '  .an-dropdown-btn-green:hover { background:#43A047; box-shadow:0 4px 10px rgba(76,175,80,0.4); transform:translateY(-1px); }'
        '  .an-dropdown-select { background:#ffffff; border:1px solid #e2e8f0; color:#334155; padding:10px 32px 10px 14px; border-radius:8px; font-size:13px; font-weight:500; cursor:pointer; font-family:"Inter",sans-serif; transition:all 0.15s; appearance:none; background-image:url("data:image/svg+xml,%3Csvg xmlns=\'http://www.w3.org/2000/svg\' width=\'12\' height=\'12\' viewBox=\'0 0 24 24\' fill=\'none\' stroke=\'%2394a3b8\' stroke-width=\'2\'%3E%3Cpath d=\'M6 9l6 6 6-6\'/%3E%3C/svg%3E"); background-repeat:no-repeat; background-position:right 10px center; }'
        '  .an-dropdown-select:hover { border-color:#94a3b8; }'
        '</style>'
        '<script>'
        f'window.__chartData = {{'
        f'"labels": {chart_labels_json},'
        f'"studentData": {chart_student_data_json},'
        f'"formData": {chart_form_data_json},'
        f'"targetData": {chart_target_data_json},'
        f'"studentName": "{chart_student_name}",'
        f'"classLabel": "{chart_class_label}"'
        f'}};'
        f'window.__timelineData = {{'
        f'"labels": {timeline_labels_json},'
        f'"student": {timeline_student_json}'
        f'}};'
        '</script>'
        '<div style="background:#ffffff;padding:0;border-radius:16px;border:1px solid #e2e8f0;overflow:hidden;">'
        '  <div class="an-profile-header" style="padding:20px 16px;border-bottom:1px solid #e2e8f0;">'
        '    <div style="display:flex;align-items:center;justify-content:space-between;">'
        '      <div style="display:flex;align-items:center;gap:16px;">'
        f'        <div style="width:72px;height:72px;border-radius:50%;background:linear-gradient(135deg,#f97316 0%,#ef4444 100%);display:flex;align-items:center;justify-content:center;box-shadow:0 8px 24px rgba(249,115,22,0.3);flex-shrink:0;">'
        f'          <span style="color:#ffffff;font-size:26px;font-weight:700;font-family:"Plus Jakarta Sans",sans-serif;letter-spacing:0.02em;">{initials}</span>'
        '        </div>'
        '        <div>'
        f'          <h2 style="margin:0;color:#0f172a;font-size:22px;font-family:"Plus Jakarta Sans",sans-serif;font-weight:700;letter-spacing:-0.01em;">{student.name.upper()} — {student.class_name} {student.stream}</h2>'
        f'          <p style="margin:4px 0 0;color:#64748b;font-size:14px;">Admission Number: {student.admission_no}</p>'
        '        </div>'
        '      </div>'
        '    </div>'
        '  </div>'

        # ── Analysis Heading + Download/Term Controls ──
        '  <div style="padding:16px;display:flex;align-items:flex-start;justify-content:space-between;flex-wrap:wrap;gap:12px;">'
        '    <div>'
        '      <h3 style="margin:0;color:#0f172a;font-size:20px;font-family:\'Plus Jakarta Sans\',sans-serif;font-weight:700;">Analysis</h3>'
        '      <p style="margin:4px 0 0;color:#64748b;font-size:14px;">Student\'s exam performance analysis</p>'
        '    </div>'
        '    <div style="display:flex;align-items:center;gap:12px;">'
        '      <button class="an-dropdown-btn-green">'
        '        <svg width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg>'
        '        Download'
        '      </button>'
        f'      <select class="an-dropdown-select">{term_options}</select>'
        '    </div>'
        '  </div>'

        # ── Curriculum Subjects Link ──
        '  <div style="padding:0 16px 12px;">'
        '    <span class="an-curriculum-link">Curriculum Subjects</span>'
        '  </div>'

        # ── Two-Column Split Workspace ──
        '  <div class="an-workspace-wrap" style="padding:12px 16px;">'
        '    <div class="an-workspace-grid" style="display:flex;flex-direction:column;gap:16px;margin-top:16px;">'

        # ═══ LEFT COLUMN ═══
        '      <div style="display:flex;flex-direction:column;gap:16px;">'

        # ── Mean Grade Card ──
        '        <div style="background:#4CAF50;border-radius:12px;padding:14px 18px;display:flex;justify-content:space-between;align-items:center;">'
        '          <div>'
        '            <p style="margin:0;color:rgba(255,255,255,0.8);font-size:12px;font-weight:500;">Mean Grade</p>'
        f'            <p style="margin:0;color:#ffffff;font-size:20px;font-weight:700;font-family:"Plus Jakarta Sans",sans-serif;line-height:1.2;">{mean_grade}</p>'
        '          </div>'
        f'          <p style="margin:0;color:rgba(255,255,255,0.85);font-size:12px;font-weight:500;text-align:right;">{student.class_name} - End term - ({student.year} {current_term})</p>'
        '        </div>'

        # ── Pill Toggle: Compare Analysis ──
        '        <div>'
        '          <p style="margin:0 0 8px;font-size:13px;color:#0f172a;font-weight:600;">Compare analysis using:</p>'
        '          <div style="display:flex;gap:10px;">'
        '            <label class="an-pill active" onclick="this.parentElement.querySelectorAll(\'.an-pill\').forEach(function(p){p.classList.remove(\'active\')});this.classList.add(\'active\');">'
        '              <input type="radio" name="compare_mode" value="previous" checked>'
        '              <svg width="16" height="16" viewBox="0 0 24 24" fill="none"><circle cx="12" cy="12" r="10" stroke="#4CAF50" stroke-width="2"/><circle cx="12" cy="12" r="5" fill="#4CAF50"/></svg>'
        '              Previous exam results'
        '            </label>'
        '            <label class="an-pill" onclick="this.parentElement.querySelectorAll(\'.an-pill\').forEach(function(p){p.classList.remove(\'active\')});this.classList.add(\'active\');">'
        '              <input type="radio" name="compare_mode" value="targets">'
        '              <svg width="16" height="16" viewBox="0 0 24 24" fill="none"><circle cx="12" cy="12" r="10" stroke="#94a3b8" stroke-width="2"/></svg>'
        '              Student targets'
        '            </label>'
        '          </div>'
        '        </div>'

        # ── Metric Cards (2x2 grid) ──
        '        <div style="display:grid;grid-template-columns:1fr 1fr;gap:8px;flex:1;">'

        # Card 1: Mean Marks
        '          <div style="background:#ffffff;border:1px solid #e2e8f0;border-radius:10px;padding:14px 16px;box-shadow:0 1px 3px rgba(0,0,0,0.04);display:flex;flex-direction:column;justify-content:center;min-height:72px;">'
        '            <p style="margin:0 0 4px;font-size:11px;font-weight:600;color:#64748b;letter-spacing:0.05em;text-transform:uppercase;">Mean Marks</p>'
        f'            <p style="margin:0;font-size:22px;font-weight:800;color:#0f172a;font-family:"Plus Jakarta Sans",sans-serif;line-height:1;">{mean_marks}%</p>'
        f'            <span style="font-size:10px;font-weight:600;color:{trend_color};margin-top:4px;">{trend_icon} {abs(marks_trend)}%</span>'
        '          </div>'

        # Card 2: Total Points
        '          <div style="background:#ffffff;border:1px solid #e2e8f0;border-radius:10px;padding:14px 16px;box-shadow:0 1px 3px rgba(0,0,0,0.04);display:flex;flex-direction:column;justify-content:center;min-height:72px;">'
        '            <p style="margin:0 0 4px;font-size:11px;font-weight:600;color:#64748b;letter-spacing:0.05em;text-transform:uppercase;">Total Points</p>'
        f'            <p style="margin:0;font-size:22px;font-weight:800;color:#0f172a;font-family:"Plus Jakarta Sans",sans-serif;line-height:1;">{total_points}<span style="font-size:12px;font-weight:500;color:#94a3b8;"> / {latest.subject_count * 12 if latest else 0}</span></p>'
        '          </div>'

        # Card 3: Overall Position
        '          <div style="background:#ffffff;border:1px solid #e2e8f0;border-radius:10px;padding:14px 16px;box-shadow:0 1px 3px rgba(0,0,0,0.04);display:flex;flex-direction:column;justify-content:center;min-height:72px;">'
        '            <p style="margin:0 0 4px;font-size:11px;font-weight:600;color:#64748b;letter-spacing:0.05em;text-transform:uppercase;">Overall Position</p>'
        f'            <p style="margin:0;font-size:22px;font-weight:800;color:#0f172a;font-family:"Plus Jakarta Sans",sans-serif;line-height:1;">{overall_pos}</p>'
        '          </div>'

        # Card 4: Stream Position
        '          <div style="background:#ffffff;border:1px solid #e2e8f0;border-radius:10px;padding:14px 16px;box-shadow:0 1px 3px rgba(0,0,0,0.04);display:flex;flex-direction:column;justify-content:center;min-height:72px;">'
        '            <p style="margin:0 0 4px;font-size:11px;font-weight:600;color:#64748b;letter-spacing:0.05em;text-transform:uppercase;">Stream Position</p>'
        f'            <p style="margin:0;font-size:22px;font-weight:800;color:#0f172a;font-family:"Plus Jakarta Sans",sans-serif;line-height:1;">{stream_pos}</p>'
        '          </div>'

        '        </div>'
        '      </div>'

        # ═══ CHART (full width below) ═══
        '      <div style="width:100%;height:280px;position:relative;">'
        + (f'          <canvas id="performanceLineChart" '
           f'data-labels=\'{chart_labels_json}\' '
           f'data-student-data=\'{chart_student_data_json}\' '
           f'data-form-data=\'{chart_form_data_json}\' '
           f'data-target-data=\'{chart_target_data_json}\' '
           f'data-student-name="{chart_student_name}" '
           f'data-class-label="{chart_class_label}"></canvas>'
           if has_chart_data else
           '          <div style="display:flex;align-items:center;justify-content:center;height:100%;flex-direction:column;gap:12px;">'
           '            <svg width="48" height="48" fill="none" stroke="#cbd5e1" stroke-width="1.5" viewBox="0 0 24 24"><path d="M3 3v18h18"/><path d="M7 16l4-5 4 3 5-7"/></svg>'
           '            <p style="margin:0;color:#94a3b8;font-size:14px;font-weight:500;font-family:Inter,sans-serif;">No performance data records available for this exam term session.</p>'
           '          </div>'
           )
        + '      </div>'

        '    </div>'
        '  </div>'

        # ── Subject Performance Table (Full Width) ──
        '  <div class="an-subject-section" style="padding:0 16px 20px;">'
        '    <div style="background:#ffffff;border:1px solid #e2e8f0;border-radius:14px;overflow:hidden;">'
        '      <div style="padding:20px 24px 0 24px;">'
        '        <h3 style="margin:0;color:#0f172a;font-size:17px;font-family:\'Plus Jakarta Sans\',sans-serif;font-weight:700;">Subject Performance</h3>'
        '      </div>'
        '      <div style="overflow-x:auto;-webkit-overflow-scrolling:touch;">'
        '      <table style="width:100%;border-collapse:collapse;margin-top:12px;min-width:520px;">'
        '        <thead>'
        '          <tr style="border-bottom:1px solid #e2e8f0;">'
        '            <th style="padding:10px 20px;text-align:left;font-size:12px;font-weight:600;color:#94a3b8;">Name</th>'
        '            <th style="padding:10px 20px;text-align:left;font-size:12px;font-weight:600;color:#94a3b8;">Marks</th>'
        '            <th style="padding:10px 20px;text-align:left;font-size:12px;font-weight:600;color:#94a3b8;">Dev Exam <span style="display:inline-flex;align-items:center;justify-content:center;width:16px;height:16px;border-radius:50%;background:#e2e8f0;color:#64748b;font-size:10px;font-weight:700;cursor:help;">i</span></th>'
        '            <th style="padding:10px 20px;text-align:left;font-size:12px;font-weight:600;color:#94a3b8;">Dev Target <span style="display:inline-flex;align-items:center;justify-content:center;width:16px;height:16px;border-radius:50%;background:#e2e8f0;color:#64748b;font-size:10px;font-weight:700;cursor:help;">i</span></th>'
        '            <th style="padding:10px 20px;text-align:left;font-size:12px;font-weight:600;color:#94a3b8;">Grade</th>'
        '            <th style="padding:10px 20px;text-align:left;font-size:12px;font-weight:600;color:#94a3b8;">Class rank</th>'
        '          </tr>'
        '        </thead>'
        f'        <tbody>{subject_perf_rows}</tbody>'
        '      </table>'
        '      </div>'
        '    </div>'
        '  </div>'

        # ── Performance Over Time Chart (Full Width) ──
        '  <div class="an-timeline-section" style="padding:0 16px 20px;">'
        '    <div style="background:#ffffff;border:1px solid #e2e8f0;border-radius:14px;padding:24px;">'
        '      <h3 style="margin:0 0 16px;color:#0f172a;font-size:17px;font-family:\'Plus Jakarta Sans\',sans-serif;font-weight:700;">Performance Over Time</h3>'
        '      <div style="position:relative;height:280px;">'
        + (f'        <canvas id="performanceTimelineChart" data-tl-labels=\'{timeline_labels_json}\' data-tl-student=\'{timeline_student_json}\'></canvas>'
           if has_timeline_data else
           '          <div style="display:flex;align-items:center;justify-content:center;height:100%;flex-direction:column;gap:12px;">'
           '            <svg width="48" height="48" fill="none" stroke="#cbd5e1" stroke-width="1.5" viewBox="0 0 24 24"><path d="M3 3v18h18"/><path d="M7 16l4-5 4 3 5-7"/></svg>'
           '            <p style="margin:0;color:#94a3b8;font-size:14px;font-weight:500;font-family:Inter,sans-serif;">No performance data records available for this exam term session.</p>'
           '          </div>')
        + '      </div>'
        '    </div>'
        '  </div>'

        # ── Back to Student List Button ──
        '  <div style="padding:0 16px 24px;display:flex;justify-content:flex-start;">'
        '    <button class="an-back-btn" hx-get="/school-admin/registration/search-submit/?tab=directory" hx-target="#search-card-container" hx-swap="innerHTML">'
        '      <svg width="14" height="14" fill="none" stroke="currentColor" stroke-width="2.5" viewBox="0 0 24 24"><path d="M19 12H5"/><polyline points="12 19 5 12 12 5"/></svg>'
        '      Back'
        '    </button>'
        '  </div>'

        '</div>'
    )
    return HttpResponse(html)


def _class_list_cache_key(school_id, grade, stream):
    return f'class_list:{school_id}:{_safe_grade(grade)}:{_safe_grade(stream)}'


_CLASS_LIST_CACHE_TTL = 600  # 10 minutes


def _grades_cache_key(school_id):
    return f'grades:{school_id}'


def _safe_grade(grade):
    """Replace spaces with underscores for memcached-safe cache keys."""
    return str(grade).strip().replace(" ", "_") if grade else ""


def _streams_cache_key(school_id, grade):
    return f'streams:{school_id}:{_safe_grade(grade)}'


def _exams_cache_key(school_id, grade):
    return f'score_sheet:exams:{school_id}:{_safe_grade(grade)}'


def _subjects_cache_key(school_id, grade):
    return f'score_sheet:subjects:{school_id}:{_safe_grade(grade)}'


def _class_list_api_cache_key(school_id, grade, stream, subject_id):
    return f'score_sheet:class_list:{school_id}:{_safe_grade(grade)}:{_safe_grade(stream)}:{subject_id}'


def _analysis_cache_key(school_id, exam_id, class_name, stream_filter):
    return f'score_sheet:analysis:{school_id}:{exam_id}:{_safe_grade(class_name)}:{_safe_grade(stream_filter)}'


def _streams_printout_cache_key(school_id, grade):
    return f'score_sheet:streams:{school_id}:{_safe_grade(grade)}'


def _teacher_cache_key(school_id, grade, subject_id):
    return f'score_sheet:teacher:{school_id}:{_safe_grade(grade)}:{subject_id}'


SCORE_SHEET_CACHE_TTL = 300  # 5 minutes — short enough for mark entry, long enough to stop hammering DB


def _school_grades_cache_key(school_id):
    return f'score_sheet:grades:{school_id}'


def invalidate_score_sheet_caches(school_id, grade=None):
    """Invalidate all score sheet related caches for a school."""
    from django.core.cache import cache as _cache
    keys_to_delete = [_school_grades_cache_key(school_id)]
    if grade:
        keys_to_delete.extend([
            _exams_cache_key(school_id, grade),
            _subjects_cache_key(school_id, grade),
            _grades_cache_key(school_id),
            _streams_printout_cache_key(school_id, grade),
        ])
    else:
        # School-wide call (no grade): an exam create/edit/delete changes
        # EVERY grade's exam dropdown, so pattern-delete them all — a stale
        # cached list must never resurrect a withdrawn/renamed exam.
        # _delete_cache_key_pattern never raises.
        from .helpers import _delete_cache_key_pattern
        _delete_cache_key_pattern(f'score_sheet:exams:{school_id}:*')
    try:
        _cache.delete_many(keys_to_delete)
    except Exception:
        pass
    # Heavy analysis payloads are keyed by exam_id — pattern-delete per school.
    try:
        from .helpers import _delete_cache_key_pattern
        _delete_cache_key_pattern(f'score_sheet:analysis:{school_id}:*')
    except Exception:
        pass


def invalidate_class_list_caches(school_id, grade, stream=None):
    """Invalidate class list + score sheet caches for a specific grade/stream."""
    from django.core.cache import cache as _cache
    keys_to_delete = [
        _class_list_cache_key(school_id, grade, stream or ''),
        _class_list_cache_key(school_id, grade, 'Combined'),
        _grades_cache_key(school_id),
        _streams_cache_key(school_id, grade),
        _exams_cache_key(school_id, grade),
        _subjects_cache_key(school_id, grade),
        _streams_printout_cache_key(school_id, grade),
    ]
    _cache.delete_many(keys_to_delete)


def _delete_pattern_keys(pattern_prefix):
    """Delete all cache keys matching a prefix (native Redis SCAN / LocMem)."""
    try:
        from .helpers import _delete_cache_key_pattern
        _delete_cache_key_pattern(pattern_prefix + '*')
    except Exception:
        pass


def class_lists(request):
    """
    Unified class list view — handles teacher, admin, and printout modes.
    Teacher mode: section-scoped, grid-only mark entry sheet.
    Admin/printout mode: school header, Gender column, full register.
    """
    from ..models import Grade, Stream

    school = get_request_school(request)
    if not school:
        messages.error(request, "School context is required.")
        return redirect('welcome_page')

    is_admin_view = user_has_main_school_admin_override(request.user)
    section = get_request_school_section(request)

    # Determine view_mode: teacher = grid-only, admin = school header + Gender column
    view_mode = request.GET.get('view_mode', '').strip()
    if view_mode not in ('admin', 'teacher'):
        view_mode = 'admin' if is_admin_view else 'teacher'

    # Admin sees all grades; teachers see section-scoped grades
    if is_admin_view:
        gk = _grades_cache_key(school.pk)
        grades = cache.get(gk)
        if grades is None:
            grades = list(Grade.all_objects.filter(school=school).order_by('order').values_list('name', flat=True).distinct())
            cache.set(gk, grades, _CLASS_LIST_CACHE_TTL)
    else:
        if section == 'LOWER_PRIMARY':
            allowed_grades = LOWER_PRIMARY_GRADE_CHOICES
        elif section == 'PRIMARY':
            allowed_grades = PRIMARY_GRADE_CHOICES
        else:
            allowed_grades = JSS_GRADE_CHOICES
        gk = _grades_cache_key(school.pk)
        all_grades = cache.get(gk)
        if all_grades is None:
            all_grades = list(Grade.all_objects.filter(school=school).order_by('order').values_list('name', flat=True).distinct())
            cache.set(gk, all_grades, _CLASS_LIST_CACHE_TTL)
        grades = [g for g in all_grades if g in allowed_grades]

    grade_name = request.GET.get('grade', '').strip()
    stream_name = request.GET.get('stream', '').strip()

    # Section-aware accent color
    section_colors = {
        'JSS':           '#305CDE',
        'PRIMARY':       '#00674F',
        'LOWER_PRIMARY': '#B45309',
    }
    if grade_name in LOWER_PRIMARY_GRADE_CHOICES:
        section_accent = section_colors['LOWER_PRIMARY']
    elif grade_name in PRIMARY_GRADE_CHOICES:
        section_accent = section_colors['PRIMARY']
    elif grade_name in JSS_GRADE_CHOICES:
        section_accent = section_colors['JSS']
    else:
        section_accent = section_colors.get(section, '#305CDE')

    # Access control: admin register requires admin or class teacher of that stream
    can_see_admin = is_admin_view
    if not is_admin_view and grade_name and stream_name:
        from ..models import Teacher
        teacher = Teacher.all_objects.filter(school=school, user=request.user, is_active=True).first()
        if teacher and teacher.assigned_task:
            task = teacher.assigned_task
            if task.startswith('Class Teacher'):
                remainder = task.replace('Class Teacher ', '').strip()
                if remainder == f'{grade_name} {stream_name}':
                    can_see_admin = True

    # Force teacher mode if not authorized for admin register
    if view_mode == 'admin' and not can_see_admin:
        view_mode = 'teacher'

    students = []
    streams = []
    selected_grade = grade_name
    selected_stream = stream_name

    if grade_name:
        sk = _streams_cache_key(school.pk, grade_name)
        streams = cache.get(sk)
        if streams is None:
            streams = list(
                Stream.all_objects.filter(school=school, grade__name=grade_name)
                .values_list('name', flat=True).order_by('name')
            )
            cache.set(sk, streams, _CLASS_LIST_CACHE_TTL)
        else:
            streams = list(streams)
        if len(streams) > 1 and 'Combined' not in streams:
            streams.append('Combined')

    if grade_name and stream_name:
        # Try Redis cache first
        cache_key = _class_list_cache_key(school.pk, grade_name, stream_name)
        cached = cache.get(cache_key)
        if cached is not None:
            students = cached
        else:
            from django.db.models.functions import Substr, Length
            from django.db.models import IntegerField
            from django.db.models.functions import Cast

            if stream_name == 'Combined':
                qs = Student.all_objects.filter(
                    school=school, class_name=grade_name, is_active=True
                )
            else:
                qs = Student.all_objects.filter(
                    school=school, class_name=grade_name, stream=stream_name, is_active=True
                )
            qs = (
                qs.annotate(adm_int=Cast(Substr('admission_no', 1, Length('admission_no') - 1), IntegerField()))
                .order_by('adm_int')
            )
            for s in qs:
                students.append({
                    'id': s.id,
                    'admission_no': s.admission_no or '',
                    'name': s.name or '',
                    'gender': s.gender or '',
                    'stream': s.stream or '',
                    'assessment_no': s.assessment_no or '',
                    'guardian_name': s.guardian.name if s.guardian else '',
                    'guardian_phone': s.guardian.phone if s.guardian else '',
                    'religion': s.religion or '',
                })
            cache.set(cache_key, students, _CLASS_LIST_CACHE_TTL)

    return render(request, 'students/class_lists.html', {
        'grades': grades,
        'streams': streams,
        'students': students,
        'selected_grade': selected_grade,
        'selected_stream': selected_stream,
        'view_mode': view_mode,
        'is_admin_view': is_admin_view,
        'can_see_admin': can_see_admin,
        'total_count': len(students),
        'boys_count': sum(1 for s in students if s['gender'] == 'Male'),
        'girls_count': sum(1 for s in students if s['gender'] == 'Female'),
        'section_accent': section_accent,
    })


@login_required(login_url='login')
def teacher_search_student(request):
    """
    Teacher search student — search by admission number, name, phone, or assessment number.
    Section-scoped: teachers only see students in their section.
    """
    school = get_request_school(request)
    if not school:
        messages.error(request, "School context is required.")
        return redirect('welcome_page')

    section = get_request_school_section(request)
    is_admin_view = user_has_main_school_admin_override(request.user)

    search_type = request.GET.get('search_type', 'adm_no')
    query = request.GET.get('query', '').strip()

    students = Student.objects.none()
    if query:
        import re
        search_qs = Student.all_objects.filter(school=school, is_active=True).select_related('guardian')

        # Section enforcement for teachers
        if not is_admin_view:
            if section in ('LOWER_PRIMARY', 'PRIMARY'):
                search_qs = search_qs.filter(school_section='PRIMARY')
                if section == 'LOWER_PRIMARY':
                    search_qs = search_qs.filter(class_name__in=LOWER_PRIMARY_GRADE_CHOICES)
                else:
                    search_qs = search_qs.filter(class_name__in=PRIMARY_GRADE_CHOICES)
            elif section == 'JSS':
                search_qs = search_qs.filter(school_section='JSS', class_name__in=JSS_GRADE_CHOICES)

        format_ok = True
        if search_type == 'name':
            if not re.match(r'^[A-Za-z\s.\'-]+$', query):
                format_ok = False
        elif search_type in ('adm_no', 'assessment_no'):
            if not re.match(r'^[A-Za-z0-9]+$', query):
                format_ok = False
        elif search_type == 'phone':
            if not re.match(r'^[+]?[0-9\s\-()]+$', query):
                format_ok = False

        if not format_ok:
            messages.warning(request, "Invalid format. Please enter a valid value.")
            students = search_qs.none()
        elif search_type == 'adm_no':
            students = search_qs.filter(admission_no__icontains=query).order_by('name')
        elif search_type == 'name':
            students = search_qs.filter(name__icontains=query).order_by('name')
        elif search_type == 'phone':
            students = search_qs.filter(guardian__phone__icontains=query).order_by('name')
        elif search_type == 'assessment_no':
            students = search_qs.filter(assessment_no__icontains=query).order_by('name')

    section_colors = {
        'JSS':           '#305CDE',
        'PRIMARY':       '#00674F',
        'LOWER_PRIMARY': '#B45309',
    }
    section_accent = section_colors.get(section, '#305CDE')

    return render(request, 'students/teacher_search_student.html', {
        'students': students,
        'query': query,
        'search_type': search_type,
        'section_accent': section_accent,
        'is_admin_view': is_admin_view,
    })


# ── HTMX API: teacher search fields / submit / reset ────────────────────
from django.views.decorators.cache import never_cache

def _teacher_section_query(school, section, is_admin_view):
    """Return a base queryset scoped to teacher's section."""
    qs = Student.all_objects.filter(school=school, is_active=True).select_related('guardian')
    if not is_admin_view:
        if section in ('LOWER_PRIMARY', 'PRIMARY'):
            qs = qs.filter(school_section='PRIMARY')
            if section == 'LOWER_PRIMARY':
                qs = qs.filter(class_name__in=LOWER_PRIMARY_GRADE_CHOICES)
            else:
                qs = qs.filter(class_name__in=PRIMARY_GRADE_CHOICES)
        elif section == 'JSS':
            qs = qs.filter(school_section='JSS', class_name__in=JSS_GRADE_CHOICES)
    return qs


@login_required(login_url='login')
@never_cache
def teacher_search_fields(request):
    """HTMX partial: returns the search input field matching the selected radio type."""
    search_type = request.GET.get('type', 'adm_no')
    section = get_request_school_section(request)
    is_admin_view = user_has_main_school_admin_override(request.user)

    INPUT_STYLE = 'width: 100%; padding: 10px; border: 1px solid #d1d5db; border-radius: 6px; box-sizing: border-box; background-color: #f0fdf4; font-size: 14px;'
    LABEL_STYLE = 'color: #ea580c; font-size: 14px; font-weight: 500;'
    WRAP_STYLE = 'display: flex; flex-direction: column; gap: 6px;'

    if search_type == 'name':
        if is_admin_view:
            grades = list(GRADE_CHOICES)
        elif section == 'LOWER_PRIMARY':
            grades = list(LOWER_PRIMARY_GRADE_CHOICES)
        elif section == 'PRIMARY':
            grades = list(PRIMARY_GRADE_CHOICES)
        elif section == 'JSS':
            grades = list(JSS_GRADE_CHOICES)
        else:
            grades = list(GRADE_CHOICES)
        grade_options = '<option value="">Form / Grade</option>'
        for g in grades:
            grade_options += f'<option value="{g}">{g}</option>'
        html = (
            f'<div style="grid-column: span 1; {WRAP_STYLE}">'
            f'  <label style="{LABEL_STYLE}">Name<span style="color: #ef4444;">*</span></label>'
            f'  <input type="text" name="name" placeholder="Enter Student Name..." required'
            f"         pattern=\"^[A-Za-z\\s.'-]+\" title=\"Please enter text letters only for names\""
            f'         style="{INPUT_STYLE}">'
            f'</div>'
            f'<div style="grid-column: span 1; {WRAP_STYLE}">'
            f'  <label style="color: #374151; font-size: 14px; font-weight: 500;">Form / Grade</label>'
            f'  <select name="grade"'
            f'          style="{INPUT_STYLE} color: #9ca3af;">'
            f'    {grade_options}'
            f'  </select>'
            f'</div>'
        )
    else:
        field_map = {
            'adm_no':         {'label': 'Admission Number',  'placeholder': 'Enter Admission Number...',  'name': 'admission_number', 'type': 'text',  'pattern': '^[A-Za-z0-9]+$',            'title': 'Admission number must be alphanumeric (e.g. ADM001)'},
            'phone':          {'label': 'Phone Number',      'placeholder': 'Enter Phone Number...',      'name': 'phone_number',     'type': 'tel',  'pattern': '^[+]?[0-9\\s\\-()]+$',       'title': 'Please enter a valid phone number (digits, +, -, spaces, parentheses)'},
            'assessment_no':  {'label': 'Assessment Number', 'placeholder': 'Enter Assessment Number...', 'name': 'assessment_number','type': 'text', 'pattern': '^[A-Za-z0-9]+$',             'title': 'Assessment number must be alphanumeric (e.g. ASS001)'},
        }
        f = field_map.get(search_type, field_map['adm_no'])
        html = (
            f'<div style="grid-column: span 2; {WRAP_STYLE}">'
            f'  <label style="{LABEL_STYLE}">{f["label"]}<span style="color: #ef4444;">*</span></label>'
            f'  <input type="{f["type"]}" name="{f["name"]}" placeholder="{f["placeholder"]}" required'
            f'         pattern="{f["pattern"]}" title="{f["title"]}"'
            f'         style="{INPUT_STYLE}">'
            f'</div>'
        )
    return HttpResponse(html)


@login_required(login_url='login')
@never_cache
def teacher_search_submit(request):
    """HTMX endpoint: run the directory search and return results HTML fragment (section-scoped)."""
    import re
    school = get_request_school(request)
    section = get_request_school_section(request)
    is_admin_view = user_has_main_school_admin_override(request.user)

    search_type = request.GET.get('search_type', 'adm_no')

    query = ''
    if search_type == 'adm_no':
        query = request.GET.get('admission_number', '').strip()
    elif search_type == 'name':
        query = request.GET.get('name', '').strip()
    elif search_type == 'phone':
        query = request.GET.get('phone_number', '').strip()
    elif search_type == 'assessment_no':
        query = request.GET.get('assessment_number', '').strip()

    grade_query = request.GET.get('grade', '').strip() if search_type == 'name' else ''

    students = Student.objects.none()
    if query:
        format_ok = True
        if search_type == 'name':
            if not re.match(r"^[A-Za-z\s.'-]+$", query):
                format_ok = False
        elif search_type in ('adm_no', 'assessment_no'):
            if not re.match(r'^[A-Za-z0-9]+$', query):
                format_ok = False
        elif search_type == 'phone':
            if not re.match(r'^[+]?[0-9\s\-()]+$', query):
                format_ok = False

        if format_ok:
            search_qs = _teacher_section_query(school, section, is_admin_view)
            if search_type == 'adm_no':
                students = search_qs.filter(admission_no__icontains=query).order_by('name')
            elif search_type == 'name':
                students = search_qs.filter(name__icontains=query).order_by('name')
                if grade_query:
                    students = students.filter(class_name__iexact=grade_query)
            elif search_type == 'phone':
                students = search_qs.filter(guardian__phone__icontains=query).order_by('name')
            elif search_type == 'assessment_no':
                students = search_qs.filter(assessment_no__icontains=query).order_by('name')

    TYPE_LABELS = {'adm_no': 'Admission Number', 'name': 'Name', 'phone': 'Phone Number', 'assessment_no': 'Assessment Number'}
    label = TYPE_LABELS.get(search_type, 'Admission Number')

    if students.exists():
        rows = ''
        for idx, s in enumerate(students, 1):
            rows += (
                '<tr style="background:#ffffff;">'
                f'  <td style="padding:14px 16px;font-size:14px;font-weight:600;color:#0f172a;border:1px solid #e2e8f0;">{idx}</td>'
                f'  <td style="padding:14px 16px;font-size:14px;font-weight:500;color:#334155;border:1px solid #e2e8f0;">{s.admission_no}</td>'
                f'  <td style="padding:14px 16px;font-size:14px;font-weight:500;color:#334155;border:1px solid #e2e8f0;">{s.name}</td>'
                f'  <td style="padding:14px 16px;font-size:14px;font-weight:500;color:#334155;border:1px solid #e2e8f0;">{s.class_name} {s.stream}</td>'
                '  <td style="padding:12px 16px;text-align:center;border:1px solid #e2e8f0;">'
                '    <div style="display:flex;gap:12px;justify-content:center;align-items:center;">'
                f'      <a hx-get="/class-lists/search/profile/{s.id}/" hx-target="#search-card-container" hx-swap="innerHTML"'
                '         style="display:inline-block;background:#0f172a;color:#ffffff;padding:8px 20px;border-radius:6px;font-size:13px;font-weight:600;text-decoration:none;font-family:\'Inter\',sans-serif;transition:all 0.2s;">Profile</a>'
                f'      <a hx-get="/class-lists/search/analytics/{s.id}/" hx-target="#search-card-container" hx-swap="innerHTML"'
                '         style="display:inline-block;background:#22c55e;color:#ffffff;padding:8px 20px;border-radius:6px;font-size:13px;font-weight:600;text-decoration:none;font-family:\'Inter\',sans-serif;transition:all 0.2s;">Analytics</a>'
                '    </div>'
                '  </td>'
                '</tr>'
            )
        html = (
            '<div style="background:#ffffff;padding:28px;border-radius:12px;border:1px solid #22c55e;">'
            '  <h3 style="margin:0 0 20px;color:#475569;font-size:18px;font-family:\'Plus Jakarta Sans\',sans-serif;font-weight:600;">Search Results</h3>'
            '  <div style="overflow-x:auto;width:100%;margin-bottom:20px;">'
            '    <table style="width:100%;border-collapse:collapse;text-align:left;">'
            '      <thead>'
            '        <tr style="background:#f8fafc;">'
            '          <th style="padding:12px 16px;font-size:12px;font-weight:700;color:#0f172a;width:50px;border:1px solid #e2e8f0;text-transform:uppercase;letter-spacing:0.5px;">#</th>'
            '          <th style="padding:12px 16px;font-size:12px;font-weight:700;color:#0f172a;width:120px;border:1px solid #e2e8f0;text-transform:uppercase;letter-spacing:0.5px;">ADM NO</th>'
            '          <th style="padding:12px 16px;font-size:12px;font-weight:700;color:#0f172a;border:1px solid #e2e8f0;text-transform:uppercase;letter-spacing:0.5px;">NAME</th>'
            '          <th style="padding:12px 16px;font-size:12px;font-weight:700;color:#0f172a;width:180px;border:1px solid #e2e8f0;text-transform:uppercase;letter-spacing:0.5px;">CLASS</th>'
            '          <th style="padding:12px 16px;font-size:12px;font-weight:700;color:#0f172a;width:220px;text-align:center;border:1px solid #e2e8f0;text-transform:uppercase;letter-spacing:0.5px;">ACTIONS</th>'
            '        </tr>'
            '      </thead>'
            f'      <tbody>{rows}</tbody>'
            '    </table>'
            '  </div>'
            '  <div style="display:flex;justify-content:flex-start;">'
            '    <button hx-get="/class-lists/search/reset/" hx-target="#search-card-container" hx-swap="innerHTML"'
            '            style="display:inline-flex;align-items:center;gap:6px;background:#f1f5f9;border:1px solid #cbd5e1;color:#334155;padding:10px 22px;border-radius:8px;font-weight:600;font-size:13px;cursor:pointer;font-family:\'Inter\',sans-serif;transition:all 0.2s ease;">'
            '      <svg width="14" height="14" fill="none" stroke="currentColor" stroke-width="2.5" viewBox="0 0 24 24"><path d="M19 12H5"/><polyline points="12 19 5 12 12 5"/></svg>'
            '      Back'
            '    </button>'
            '  </div>'
            '</div>'
        )
    else:
        html = (
            '<div style="background:#ffffff;padding:28px;border-radius:12px;border:1px solid #22c55e;">'
            '  <h3 style="margin:0 0 20px;color:#475569;font-size:18px;font-family:\'Plus Jakarta Sans\',sans-serif;font-weight:600;">Search Results</h3>'
            '  <div style="text-align:center;padding:48px 24px;color:#94a3b8;">'
            '    <svg width="48" height="48" fill="none" stroke="#cbd5e1" stroke-width="1.5" viewBox="0 0 24 24" style="margin-bottom:16px;"><path d="M21 21l-6-6m2-5a7 7 0 11-14 0 7 7 0 0114 0z"></path></svg>'
            '    <p style="margin:0 0 6px;font-size:15px;font-weight:500;color:#475569;">No records found</p>'
            f'    <p style="margin:0;font-size:13px;color:#94a3b8;">No students match &ldquo;{query}&rdquo; in {label} search.</p>'
            '  </div>'
            '  <div style="display:flex;justify-content:flex-start;">'
            '    <button hx-get="/class-lists/search/reset/" hx-target="#search-card-container" hx-swap="innerHTML"'
            '            style="display:inline-flex;align-items:center;gap:6px;background:#f1f5f9;border:1px solid #cbd5e1;color:#334155;padding:10px 22px;border-radius:8px;font-weight:600;font-size:13px;cursor:pointer;font-family:\'Inter\',sans-serif;transition:all 0.2s ease;">'
            '      <svg width="14" height="14" fill="none" stroke="currentColor" stroke-width="2.5" viewBox="0 0 24 24"><path d="M19 12H5"/><polyline points="12 19 5 12 12 5"/></svg>'
            '      Back'
            '    </button>'
            '  </div>'
            '</div>'
        )
    return HttpResponse(html)


@login_required(login_url='login')
@never_cache
def teacher_search_reset(request):
    """HTMX endpoint: return the empty search form shell to replace results."""
    section = get_request_school_section(request)
    is_admin_view = user_has_main_school_admin_override(request.user)
    if is_admin_view:
        grades = list(GRADE_CHOICES)
    elif section == 'LOWER_PRIMARY':
        grades = list(LOWER_PRIMARY_GRADE_CHOICES)
    elif section == 'PRIMARY':
        grades = list(PRIMARY_GRADE_CHOICES)
    elif section == 'JSS':
        grades = list(JSS_GRADE_CHOICES)
    else:
        grades = list(GRADE_CHOICES)

    grade_options = '<option value="">Form / Grade</option>'
    for g in grades:
        grade_options += f'<option value="{g}">{g}</option>'

    html = (
        '<div style="background:white;padding:24px;border-radius:8px;box-shadow:0 1px 3px rgba(0,0,0,0.1);">'
        '  <h3 style="margin-top:0;color:#333;font-size:16px;font-family:\'Plus Jakarta Sans\',sans-serif;font-weight:700;">Search By &mdash; <span id="search-type-label">Admission Number</span></h3>'
        '  <form id="search-form" hx-get="/class-lists/search/submit/" hx-target="#search-card-container" hx-swap="innerHTML">'
        '    <div style="display:flex;gap:0;margin-bottom:20px;border-bottom:1px solid #e5e7eb;" id="search-type-radios">'
        '      <label style="display:flex;align-items:center;gap:8px;cursor:pointer;font-size:14px;color:#374151;font-weight:500;flex:1;padding:10px 0;justify-content:center;">'
        '        <input type="radio" name="search_type" value="adm_no" data-type="adm_no" checked>Admission Number</label>'
        '      <label style="display:flex;align-items:center;gap:8px;cursor:pointer;font-size:14px;color:#374151;font-weight:500;flex:1;padding:10px 0;justify-content:center;">'
        '        <input type="radio" name="search_type" value="name" data-type="name">Name</label>'
        '      <label style="display:flex;align-items:center;gap:8px;cursor:pointer;font-size:14px;color:#374151;font-weight:500;flex:1;padding:10px 0;justify-content:center;">'
        '        <input type="radio" name="search_type" value="phone" data-type="phone">Phone Number</label>'
        '      <label style="display:flex;align-items:center;gap:8px;cursor:pointer;font-size:14px;color:#374151;font-weight:500;flex:1;padding:10px 0;justify-content:center;">'
        '        <input type="radio" name="search_type" value="assessment_no" data-type="assessment_no">Assessment Number</label>'
        '    </div>'
        '    <div id="dynamic-fields" style="display:grid;grid-template-columns:repeat(2,1fr);gap:16px;margin-bottom:16px;">'
        '      <div style="grid-column:span 2;display:flex;flex-direction:column;gap:6px;">'
        '        <label style="color:#ea580c;font-size:14px;font-weight:500;">Admission Number<span style="color:#ef4444;">*</span></label>'
        '        <input type="text" name="admission_number" placeholder="Enter Admission Number..." required'
        '               pattern="^[A-Za-z0-9]+$" title="Admission number must be alphanumeric (e.g. ADM001)"'
        '               style="width:100%;padding:10px;border:1px solid #d1d5db;border-radius:6px;box-sizing:border-box;background-color:#f0fdf4;font-size:14px;">'
        '      </div>'
        '    </div>'
        '    <div style="display:flex;justify-content:flex-end;width:100%;">'
        '      <button type="submit" style="background-color:#0ea5e9;color:white;padding:10px 24px;border:none;border-radius:6px;font-size:14px;font-weight:500;cursor:pointer;display:flex;align-items:center;gap:6px;font-family:\'Inter\',sans-serif;">'
        '        <svg width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24"><path d="M21 21l-6-6m2-5a7 7 0 11-14 0 7 7 0 0114 0z"></path></svg>'
        '        Search'
        '      </button>'
        '    </div>'
        '  </form>'
        '</div>'
        '<script>'
        '(function(){'
        '  var TYPE_LABELS={adm_no:\'Admission Number\',name:\'Name\',phone:\'Phone Number\',assessment_no:\'Assessment Number\'};'
        '  var radios=document.querySelectorAll("#search-type-radios input[type=radio]");'
        '  var target=document.getElementById("dynamic-fields");'
        '  var label=document.getElementById("search-type-label");'
        '  radios.forEach(function(radio){'
        '    radio.addEventListener("click",function(){'
        '      var t=this.getAttribute("data-type");'
        '      if(label) label.textContent=TYPE_LABELS[t]||t;'
        '      fetch("/class-lists/search/fields/?type="+encodeURIComponent(t))'
        '        .then(function(r){return r.text();})'
        '        .then(function(html){if(target) target.innerHTML=html;});'
        '    });'
        '  });'
        '})();'
        '</script>'
    )
    return HttpResponse(html)


@login_required(login_url='login')
@never_cache
def teacher_student_profile_card(request, student_id):
    """HTMX endpoint: read-only student profile card (teacher version — no edit/delete)."""
    school = get_request_school(request)
    section = get_request_school_section(request)
    is_admin_view = user_has_main_school_admin_override(request.user)

    try:
        student = Student.all_objects.select_related('guardian').get(pk=student_id, school=school)
    except Student.DoesNotExist:
        return HttpResponse(
            '<div style="background:#ffffff;padding:28px;border-radius:12px;border:1px solid #e2e8f0;">'
            '  <h3 style="margin:0 0 24px;color:#1e3a8a;font-size:17px;font-family:\'Plus Jakarta Sans\',sans-serif;font-weight:600;">Student Profile</h3>'
            '  <div style="text-align:center;padding:48px 24px;color:#94a3b8;">'
            '    <p style="margin:0;font-size:15px;font-weight:500;color:#475569;">Student not found</p>'
            '  </div>'
            '  <div style="margin-top:32px;">'
            '    <button class="profile-back-btn" hx-get="/class-lists/search/reset/" hx-target="#search-card-container" hx-swap="innerHTML">'
            '      &larr; Back to Search'
            '    </button>'
            '  </div>'
            '</div>'
        )

    # Section access check — teachers can only view students in their section
    if not is_admin_view:
        student_section = getattr(student, 'school_section', None)
        student_sub = getattr(student, 'sub_section', None)
        allowed = False
        if section == 'JSS' and student_section == 'JSS':
            allowed = True
        elif section == 'PRIMARY' and student_section == 'PRIMARY' and student_sub != 'LOWER':
            allowed = True
        elif section == 'LOWER_PRIMARY' and student_section == 'PRIMARY' and student_sub == 'LOWER':
            allowed = True
        if not allowed:
            return HttpResponse(
                '<div style="background:#ffffff;padding:28px;border-radius:12px;border:1px solid #e2e8f0;">'
                '  <div style="text-align:center;padding:48px 24px;color:#94a3b8;">'
                '    <p style="margin:0;font-size:15px;font-weight:500;color:#475569;">You do not have access to this student.</p>'
                '  </div>'
                '  <div style="margin-top:24px;text-align:center;">'
                '    <button class="profile-back-btn" hx-get="/class-lists/search/reset/" hx-target="#search-card-container" hx-swap="innerHTML">'
                '      &larr; Back to Search'
                '    </button>'
                '  </div>'
                '</div>'
            )

    guardian_name = student.guardian.name if student.guardian else '—'
    guardian_phone = student.guardian.phone if student.guardian else '—'
    gender_display = student.gender or 'Not Specified'
    religion_display = student.religion if hasattr(student, 'religion') and student.religion else '—'

    html = (
        '<style>'
        '  .profile-back-btn { background:linear-gradient(135deg,#1e3a8a 0%,#1e40af 100%); border:none; color:#ffffff; padding:12px 28px; border-radius:10px; font-weight:600; font-size:13px; cursor:pointer; font-family:"Inter",sans-serif; transition:all 0.2s ease; display:inline-flex; align-items:center; gap:8px; box-shadow:0 2px 8px rgba(30,58,138,0.25); }'
        '  .profile-back-btn:hover { background:linear-gradient(135deg,#1e40af 0%,#1d4ed8 100%); box-shadow:0 4px 12px rgba(30,58,138,0.35); transform:translateY(-1px); }'
        '</style>'

        '<div class="profile-card-wrap" style="background:#ffffff;padding:28px;border-radius:12px;border:1px solid #e2e8f0;">'

        # ── Premium Header Banner ──
        '  <div class="profile-banner" style="background:linear-gradient(135deg,#eff6ff 0%,#dbeafe 100%);border:1px solid #bfdbfe;border-radius:14px;padding:32px 36px;margin-bottom:28px;display:flex;align-items:center;gap:28px;">'
        '    <div style="position:relative;width:88px;height:88px;flex-shrink:0;">'
        '      <div style="width:88px;height:88px;border-radius:50%;background:rgba(255,255,255,0.6);backdrop-filter:blur(12px);-webkit-backdrop-filter:blur(12px);border:1px solid rgba(255,255,255,0.8);box-shadow:0 8px 24px rgba(0,0,0,0.08);display:flex;align-items:center;justify-content:center;">'
        '        <svg width="44" height="44" fill="none" stroke="#64748b" stroke-width="1.5" viewBox="0 0 24 24"><path d="M20 21v-2a4 4 0 0 0-4-4H8a4 4 0 0 0-4 4v2"/><circle cx="12" cy="7" r="4"/></svg>'
        '      </div>'
        '    </div>'
        '    <div>'
        f'      <h2 style="margin:0 0 8px;color:#1e3a8a;font-size:24px;font-family:\'Plus Jakarta Sans\',sans-serif;font-weight:600;letter-spacing:-0.01em;">{student.name}</h2>'
        f'      <p style="margin:0 0 4px;color:#475569;font-size:14px;font-weight:400;">Admission Number: {student.admission_no}</p>'
        f'      <p style="margin:0;color:#64748b;font-size:13px;font-weight:400;">{student.class_name} {student.stream}</p>'
        '    </div>'
        '  </div>'

        # ── Personal Information Card ──
        '  <div class="profile-info-card" style="background:#ffffff;border:1px solid #e2e8f0;border-radius:14px;padding:28px 32px;box-shadow:0 10px 25px -5px rgba(0,0,0,0.05),0 8px 10px -6px rgba(0,0,0,0.05);">'
        '    <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:24px;">'
        '      <h3 style="margin:0;color:#059669;font-size:16px;font-family:\'Plus Jakarta Sans\',sans-serif;font-weight:600;">Personal Information</h3>'
        '    </div>'
        '    <div class="profile-info-grid" style="display:grid;grid-template-columns:repeat(3,1fr);gap:16px;">'

        # Name tile
        '      <div style="background:#f8fafc;border-radius:8px;padding:14px 16px;">'
        '        <p style="margin:0 0 4px;font-size:11px;font-weight:600;color:#64748b;letter-spacing:0.05em;text-transform:uppercase;">Name</p>'
        f'        <p style="margin:0;font-size:14px;font-weight:500;color:#0f172a;">{student.name.upper()}</p>'
        '      </div>'

        # Admission Number tile
        '      <div style="background:#f8fafc;border-radius:8px;padding:14px 16px;">'
        '        <p style="margin:0 0 4px;font-size:11px;font-weight:600;color:#64748b;letter-spacing:0.05em;text-transform:uppercase;">Admission Number</p>'
        f'        <p style="margin:0;font-size:14px;font-weight:500;color:#0f172a;">{student.admission_no}</p>'
        '      </div>'

        # Gender tile
        '      <div style="background:#f8fafc;border-radius:8px;padding:14px 16px;">'
        '        <p style="margin:0 0 4px;font-size:11px;font-weight:600;color:#64748b;letter-spacing:0.05em;text-transform:uppercase;">Gender</p>'
        f'        <p style="margin:0;font-size:14px;font-weight:500;color:#0f172a;">{gender_display}</p>'
        '      </div>'

        # Assessment Number tile
        '      <div style="background:#f8fafc;border-radius:8px;padding:14px 16px;">'
        '        <p style="margin:0 0 4px;font-size:11px;font-weight:600;color:#64748b;letter-spacing:0.05em;text-transform:uppercase;">Assessment Number</p>'
        f'        <p style="margin:0;font-size:14px;font-weight:500;color:#0f172a;">{student.assessment_no or "—"}</p>'
        '      </div>'

        # Class tile
        '      <div style="background:#f8fafc;border-radius:8px;padding:14px 16px;">'
        '        <p style="margin:0 0 4px;font-size:11px;font-weight:600;color:#64748b;letter-spacing:0.05em;text-transform:uppercase;">Class</p>'
        f'        <p style="margin:0;font-size:14px;font-weight:500;color:#0f172a;">{student.class_name} {student.stream}</p>'
        '      </div>'

        # Religion tile
        '      <div style="background:#f8fafc;border-radius:8px;padding:14px 16px;">'
        '        <p style="margin:0 0 4px;font-size:11px;font-weight:600;color:#64748b;letter-spacing:0.05em;text-transform:uppercase;">Religion</p>'
        f'        <p style="margin:0;font-size:14px;font-weight:500;color:#0f172a;">{religion_display}</p>'
        '      </div>'

        # Primary Contact tile
        '      <div style="background:#f8fafc;border-radius:8px;padding:14px 16px;">'
        '        <p style="margin:0 0 4px;font-size:11px;font-weight:600;color:#64748b;letter-spacing:0.05em;text-transform:uppercase;">Primary Contact</p>'
        f'        <p style="margin:0;font-size:14px;font-weight:500;color:#0f172a;">{guardian_phone}</p>'
        '      </div>'

        # Guardian Name tile
        '      <div style="background:#f8fafc;border-radius:8px;padding:14px 16px;">'
        '        <p style="margin:0 0 4px;font-size:11px;font-weight:600;color:#64748b;letter-spacing:0.05em;text-transform:uppercase;">Guardian Name</p>'
        f'        <p style="margin:0;font-size:14px;font-weight:500;color:#0f172a;">{guardian_name}</p>'
        '      </div>'

        '    </div>'
        '  </div>'

        # ── Actions Row ──
        '  <div style="margin-top:32px;">'
        '    <button class="profile-back-btn" hx-get="/class-lists/search/reset/" hx-target="#search-card-container" hx-swap="innerHTML">'
        '      &larr; Back to Search'
        '    </button>'
        '  </div>'

        '</div>'
    )
    return HttpResponse(html)


@login_required(login_url='login')
@never_cache
def teacher_student_analytics(request, student_id):
    """HTMX endpoint: student analytics dashboard (teacher version — read-only)."""
    from django.db.models import Avg
    from ..models import ExamSummary, Mark, Subject

    school = get_request_school(request)
    section = get_request_school_section(request)
    is_admin_view = user_has_main_school_admin_override(request.user)

    try:
        student = Student.all_objects.select_related('guardian').get(pk=student_id, school=school)
    except Student.DoesNotExist:
        return HttpResponse(
            '<div style="background:#ffffff;padding:28px;border-radius:12px;border:1px solid #e2e8f0;text-align:center;">'
            '  <p style="color:#94a3b8;font-size:15px;margin:0;">Student not found.</p>'
            '  <div style="margin-top:24px;">'
            '    <button class="an-back-btn" hx-get="/class-lists/search/submit/" hx-target="#search-card-container" hx-swap="innerHTML">&larr; Back to Search</button>'
            '  </div>'
            '</div>'
        )

    # Section access check — teachers can only view students in their section
    if not is_admin_view:
        student_section = getattr(student, 'school_section', None)
        student_sub = getattr(student, 'sub_section', None)
        allowed = False
        if section == 'JSS' and student_section == 'JSS':
            allowed = True
        elif section == 'PRIMARY' and student_section == 'PRIMARY' and student_sub != 'LOWER':
            allowed = True
        elif section == 'LOWER_PRIMARY' and student_section == 'PRIMARY' and student_sub == 'LOWER':
            allowed = True
        if not allowed:
            return HttpResponse(
                '<div style="background:#ffffff;padding:28px;border-radius:12px;border:1px solid #e2e8f0;text-align:center;">'
                '  <p style="color:#94a3b8;font-size:15px;margin:0;">You do not have access to this student.</p>'
                '  <div style="margin-top:24px;">'
                '    <button class="an-back-btn" hx-get="/class-lists/search/submit/" hx-target="#search-card-container" hx-swap="innerHTML">&larr; Back to Search</button>'
                '  </div>'
                '</div>'
            )

    initials = ''.join([w[0] for w in student.name.split()[:2]]).upper()

    from django.db.models import Case, When, IntegerField
    exam_order = Case(
        When(exam_name__icontains='Opener', then=1),
        When(exam_name__icontains='Mid', then=2),
        When(exam_name__icontains='End', then=3),
        default=0,
        output_field=IntegerField(),
    )
    latest = (
        ExamSummary.all_objects.filter(student=student, school=school)
        .annotate(exam_sort=exam_order)
        .order_by('-year', '-term', '-exam_sort')
        .first()
    )
    all_exams = list(
        ExamSummary.all_objects.filter(student=student, school=school)
        .annotate(exam_sort=exam_order)
        .order_by('-year', '-term', '-exam_sort')[:10]
    )
    total_students_in_class = (
        Student.all_objects.filter(school=school, class_name=student.class_name, stream=student.stream, is_active=True)
        .count()
    )
    total_students_in_grade = (
        Student.all_objects.filter(school=school, class_name=student.class_name, is_active=True)
        .count()
    )

    if latest:
        mean_marks = round(latest.total_marks / latest.subject_count, 1) if latest.subject_count else 0
        total_points = latest.total_points
        overall_pos = f"{latest.grade_rank}/{total_students_in_grade}" if latest.grade_rank else "—"
        stream_pos = f"{latest.stream_rank}/{total_students_in_class}" if latest.stream_rank else "—"
        mean_grade = latest.overall_plv or "—"
    else:
        mean_marks = 0
        total_points = 0
        overall_pos = "—"
        stream_pos = "—"
        mean_grade = "—"

    prev_exam = all_exams[1] if len(all_exams) > 1 else None
    if latest and prev_exam and prev_exam.subject_count:
        prev_mean = round(prev_exam.total_marks / prev_exam.subject_count, 1)
        marks_trend = round(mean_marks - prev_mean, 1)
    else:
        marks_trend = 0

    trend_icon = '▲' if marks_trend > 0 else ('▼' if marks_trend < 0 else '—')
    trend_color = '#16a34a' if marks_trend > 0 else ('#ef4444' if marks_trend < 0 else '#94a3b8')

    term_choices = [('Term 1', 'Term 1'), ('Term 2', 'Term 2'), ('Term 3', 'Term 3')]
    current_term = latest.term if latest else student.term
    term_options = ''
    for t_val, t_label in term_choices:
        sel = ' selected' if t_val == current_term else ''
        term_options += f'<option value="{t_val}"{sel}>{t_label}</option>'

    exam_rows = ''
    for idx, ex in enumerate(all_exams):
        ex_mean = round(ex.total_marks / ex.subject_count, 1) if ex.subject_count else 0
        exam_rows += (
            '<tr style="border-bottom:1px solid #f1f5f9;">'
            f'  <td style="padding:12px 16px;font-size:13px;color:#475569;font-weight:500;">{ex.exam_name}</td>'
            f'  <td style="padding:12px 16px;font-size:13px;color:#475569;">{ex.term}</td>'
            f'  <td style="padding:12px 16px;font-size:13px;color:#475569;">{ex.year}</td>'
            f'  <td style="padding:12px 16px;font-size:13px;color:#0f172a;font-weight:600;">{ex.total_marks}</td>'
            f'  <td style="padding:12px 16px;font-size:13px;color:#0f172a;font-weight:600;">{ex_mean}%</td>'
            f'  <td style="padding:12px 16px;font-size:13px;color:#0f172a;font-weight:600;">{ex.total_points}</td>'
            f'  <td style="padding:12px 16px;font-size:13px;color:#475569;">{ex.grade_rank or "—"}</td>'
            f'  <td style="padding:12px 16px;font-size:13px;color:#475569;">{ex.stream_rank or "—"}</td>'
            f'  <td style="padding:12px 16px;font-size:13px;">'
            f'    <span style="background:{"#dcfce7" if ex.overall_plv and (ex.overall_plv.startswith("EE") or ex.overall_plv.startswith("ME")) else "#fef9c3" if ex.overall_plv and ex.overall_plv.startswith("AE") else "#fee2e2"};'
            f'    color:{"#166534" if ex.overall_plv and (ex.overall_plv.startswith("EE") or ex.overall_plv.startswith("ME")) else "#854d0e" if ex.overall_plv and ex.overall_plv.startswith("AE") else "#991b1b"};'
            f'    padding:4px 10px;border-radius:6px;font-size:12px;font-weight:600;">{ex.overall_plv or "—"}</span>'
            '  </td>'
            '</tr>'
        )
    if not exam_rows:
        exam_rows = (
            '<tr><td colspan="9" style="padding:40px;text-align:center;color:#94a3b8;font-size:14px;">No exam data available yet.</td></tr>'
        )

    # ── Subject performance + chart data (single pass) ──
    import json as _json
    chart_labels = []
    chart_student_data = []
    chart_form_data = []
    chart_target_data = []
    subject_perf_rows = ''
    if latest:
        latest_marks = list(
            Mark.all_objects.filter(
                student=student, school=school,
                year=latest.year, term=latest.term, exam_type=latest.exam_name,
            ).select_related('subject')
        )
        latest_subj_ids = {mk.subject_id for mk in latest_marks if mk.subject_id}
        earlier_marks = Mark.all_objects.filter(
            student=student, school=school,
            year=latest.year, term=latest.term,
        ).exclude(exam_type=latest.exam_name).select_related('subject')
        for mk in earlier_marks:
            if mk.subject_id and mk.subject_id not in latest_subj_ids:
                latest_subj_ids.add(mk.subject_id)
                latest_marks.append(mk)
        latest_marks = dedup_marks_latest_by_code(latest_marks)
        subject_names_map = {
            s.code: s.name for s in Subject.all_objects.filter(school=school)
        }
        class_avgs = {}
        class_stream_avg = Mark.all_objects.filter(
            school=school, student__class_name=student.class_name, student__stream=student.stream,
            year=latest.year, term=latest.term, exam_type=latest.exam_name,
            is_absent=False, score__gt=0,
        ).values('subject__code').annotate(avg=Avg('score'))
        for row in class_stream_avg:
            class_avgs[row['subject__code']] = round(row['avg'], 1)

        grade_avgs = {}
        all_grade_avg = Mark.all_objects.filter(
            school=school, student__class_name=student.class_name,
            year=latest.year, term=latest.term, exam_type=latest.exam_name,
            is_absent=False, score__gt=0,
        ).values('subject__code').annotate(avg=Avg('score'))
        for row in all_grade_avg:
            grade_avgs[row['subject__code']] = round(row['avg'], 1)

        target_marks = {}
        if prev_exam:
            prev_marks = Mark.all_objects.filter(
                student=student, school=school,
                year=prev_exam.year, term=prev_exam.term, exam_type=prev_exam.exam_name,
                is_absent=False, score__gt=0,
            ).values('subject__code').annotate(prev_avg=Avg('score'))
            for row in prev_marks:
                target_marks[row['subject__code']] = round(row['prev_avg'], 1)

        subject_class_ranks = {}
        if latest:
            all_students_marks = Mark.all_objects.filter(
                school=school, student__class_name=student.class_name, student__stream=student.stream,
                year=latest.year, term=latest.term,
                is_absent=False, score__gt=0,
            ).select_related('subject').order_by('-exam_type')
            from collections import defaultdict
            subj_scores = defaultdict(list)
            seen_per_student = {}
            for m in all_students_marks:
                key = (m.student_id, m.subject.code if m.subject else '')
                if key not in seen_per_student:
                    seen_per_student[key] = m
                    code = m.subject.code if m.subject else ''
                    if code:
                        subj_scores[code].append((m.student_id, m.score))
            for s_code, s_list in subj_scores.items():
                s_list.sort(key=lambda x: -x[1])
                rank_map = {}
                for idx, (sid, _) in enumerate(s_list, 1):
                    rank_map[sid] = idx
                total_in_subj = len(s_list)
                subject_class_ranks[s_code] = (rank_map, total_in_subj)

        SUBJ_SHORT = {
            '901': 'Eng', '902': 'Kisw', '903': 'Maths', '904': 'KSL',
            '905': 'IS', '906': 'Agr', '907': 'Soc', '908': 'CRE',
            '909': 'IRE', '910': 'HRE', '911': 'CAS', '912': 'PRE',
        }
        for mk in sorted(latest_marks, key=lambda x: (x.subject.code if x.subject else '')):
            if mk.is_absent or mk.score is None:
                continue
            code = mk.subject.code if mk.subject else ''
            sc = mk.score
            c_avg = class_avgs.get(code, 0)
            tgt = 0

            chart_labels.append(SUBJ_SHORT.get(code, code))
            chart_student_data.append(sc)
            chart_form_data.append(c_avg)

            subj_name = subject_names_map.get(code, code)
            dev_exam = round(sc - c_avg, 1) if c_avg else 0
            dev_target = round(sc - tgt, 1) if tgt else 0
            dev_exam_clr = '#16a34a' if dev_exam > 0 else ('#ef4444' if dev_exam < 0 else '#94a3b8')
            dev_tgt_clr = '#16a34a' if dev_target > 0 else ('#ef4444' if dev_target < 0 else '#94a3b8')
            dev_exam_svg = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="' + dev_exam_clr + '" stroke-width="2.5"><path d="M7 7l5 5 5-5"/></svg>' if dev_exam > 0 else '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="' + dev_exam_clr + '" stroke-width="2.5"><path d="M7 17l5-5 5 5"/></svg>' if dev_exam < 0 else ''
            dev_tgt_svg = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="' + dev_tgt_clr + '" stroke-width="2.5"><path d="M7 7l5 5 5-5"/></svg>' if dev_target > 0 else '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="' + dev_tgt_clr + '" stroke-width="2.5"><path d="M7 17l5-5 5 5"/></svg>' if dev_target < 0 else ''
            rank_data = subject_class_ranks.get(code, (None, 0))
            stream_rank = f"{rank_data[0].get(student.id, '—')} / {rank_data[1]}" if rank_data[0] else "—"
            subject_perf_rows += (
                '<tr style="border-bottom:1px solid #f1f5f9;">'
                f'  <td style="padding:14px 20px;font-size:13px;color:#0f172a;font-weight:600;">{subj_name}</td>'
                f'  <td style="padding:14px 20px;font-size:13px;color:#0f172a;font-weight:500;">{sc}%</td>'
                f'  <td style="padding:14px 20px;font-size:13px;">'
                f'    <span style="display:inline-flex;align-items:center;gap:3px;color:{dev_exam_clr};font-weight:600;">'
                f'      {dev_exam_svg} {dev_exam:+.0f}'
                '    </span>'
                '  </td>'
                f'  <td style="padding:14px 20px;font-size:13px;">'
                f'    <span style="display:inline-flex;align-items:center;gap:3px;color:{dev_tgt_clr};font-weight:600;">'
                f'      {dev_tgt_svg} {dev_target:+.0f}'
                '    </span>'
                '  </td>'
                f'  <td style="padding:14px 20px;font-size:13px;color:#0f172a;font-weight:500;">{safe_level(mk.performance_level, "—")}</td>'
                f'  <td style="padding:14px 20px;font-size:13px;color:#475569;font-weight:500;">{stream_rank}</td>'
                '</tr>'
            )
    if not chart_labels:
        chart_labels = ['No Data']
        chart_student_data = [0]
        chart_form_data = [0]
        chart_target_data = [0]
    if not subject_perf_rows:
        subject_perf_rows = (
            '<tr><td colspan="6" style="padding:40px;text-align:center;color:#94a3b8;font-size:14px;">No subject marks available for this exam.</td></tr>'
        )

    has_chart_data = bool(chart_labels) and chart_labels != ['No Data']
    chart_labels_json = _json.dumps(chart_labels)
    chart_student_data_json = _json.dumps(chart_student_data)
    chart_form_data_json = _json.dumps(chart_form_data)
    chart_target_data_json = _json.dumps(chart_target_data)
    chart_student_name = student.name.split()[0].upper() if student.name else 'STUDENT'
    chart_class_label = f"{student.class_name} {student.stream}" if student.class_name else 'Class'

    grade_abbr = student.class_name.replace('Grade', 'G').strip() if student.class_name else 'G'
    TERM_SHORT = {'Term 1': 'T1', 'Term 2': 'T2', 'Term 3': 'T3'}
    EXAM_SHORT = {
        'Opener Assessment': 'OPENER',
        'Mid Term Assessment': 'MID-TERM',
        'End of Term Assessment': 'END TERM',
    }

    from django.db.models import Case as C2, When as W2, IntegerField as IntF
    exam_sort_expr = C2(
        W2(exam_type__icontains='Opener', then=1),
        W2(exam_type__icontains='Mid', then=2),
        W2(exam_type__icontains='End', then=3),
        default=0,
        output_field=IntF(),
    )
    mark_exams = (
        Mark.all_objects.filter(student=student, school=school, is_absent=False, score__gt=0)
        .values('exam_type', 'term', 'year')
        .annotate(exam_sort=exam_sort_expr)
        .order_by('-year', '-term', 'exam_sort')
        .distinct()
    )

    timeline_labels = []
    timeline_student_scores = []
    for me in mark_exams:
        ex_marks = list(
            Mark.all_objects.filter(
                student=student, school=school,
                year=me['year'], term=me['term'], exam_type=me['exam_type'],
                is_absent=False, score__gt=0,
            )
        )
        if ex_marks:
            mean_score = round(sum(m.score for m in ex_marks) / len(ex_marks), 1)
        else:
            mean_score = 0
        term_short = TERM_SHORT.get(me['term'], me['term'])
        exam_short = EXAM_SHORT.get(me['exam_type'], me['exam_type'][:8].upper() if me['exam_type'] else 'EXAM')
        timeline_labels.append(f"{grade_abbr} {term_short}, {exam_short}, {me['year']}")
        timeline_student_scores.append(mean_score)

    timeline_labels_json = _json.dumps(timeline_labels)
    timeline_student_json = _json.dumps(timeline_student_scores)
    has_timeline_data = bool(timeline_labels)

    html = (
        '<style>'
        '  .an-back-btn { background:#f1f5f9; border:1px solid #cbd5e1; color:#334155; padding:10px 22px; border-radius:8px; font-weight:600; font-size:13px; cursor:pointer; font-family:"Inter","Plus Jakarta Sans",sans-serif; transition:all 0.2s ease; display:inline-flex; align-items:center; gap:6px; }'
        '  .an-back-btn:hover { background:#e2e8f0; border-color:#94a3b8; }'
        '  .an-pill { display:inline-flex; align-items:center; gap:8px; cursor:pointer; font-size:14px; color:#475569; font-weight:500; padding:12px 16px; border:1px solid #d1d5db; border-radius:8px; background:#ffffff; transition:all 0.2s; font-family:"Inter",sans-serif; }'
        '  .an-pill:hover { border-color:#94a3b8; background:#f9fafb; }'
        '  .an-pill.active { border-color:#22c55e; background:#f0fdf4; color:#166534; font-weight:600; }'
        '  .an-pill input[type=radio] { display:none; }'
        '  .an-curriculum-link { font-size:14px; color:#475569; font-weight:500; cursor:pointer; border-bottom:2px solid #22c55e; padding-bottom:2px; display:inline-block; text-decoration:none; }'
        '  .an-curriculum-link:hover { color:#16a34a; }'
        '  .an-dropdown-btn-green { background:#22c55e; border:none; color:#ffffff; padding:10px 20px; border-radius:8px; font-size:13px; font-weight:600; cursor:pointer; font-family:"Inter",sans-serif; transition:all 0.15s; display:inline-flex; align-items:center; gap:8px; box-shadow:0 2px 6px rgba(34,197,94,0.3); }'
        '  .an-dropdown-btn-green:hover { background:#16a34a; box-shadow:0 4px 10px rgba(34,197,94,0.4); transform:translateY(-1px); }'
        '  .an-dropdown-select { background:#ffffff; border:1px solid #e2e8f0; color:#334155; padding:10px 32px 10px 14px; border-radius:8px; font-size:13px; font-weight:500; cursor:pointer; font-family:"Inter",sans-serif; transition:all 0.15s; appearance:none; background-image:url("data:image/svg+xml,%3Csvg xmlns=\'http://www.w3.org/2000/svg\' width=\'12\' height=\'12\' viewBox=\'0 0 24 24\' fill=\'none\' stroke=\'%2394a3b8\' stroke-width=\'2\'%3E%3Cpath d=\'M6 9l6 6 6-6\'/%3E%3C/svg%3E"); background-repeat:no-repeat; background-position:right 10px center; }'
        '  .an-dropdown-select:hover { border-color:#94a3b8; }'
        '  @media(max-width:768px){'
        '    .an-profile-header{padding:16px!important}'
        '    .an-profile-header>div{flex-direction:column!important;text-align:center!important;gap:12px!important}'
        '    .an-profile-header>div>div:first-child{flex-direction:column!important;align-items:center!important}'
        '    .an-profile-header>div>div:first-child h2{font-size:16px!important;line-height:1.3!important;word-break:break-word!important}'
        '    .an-profile-header>div>div:first-child p{font-size:12px!important}'
        '    .an-workspace-grid{display:flex!important;flex-direction:column!important;gap:12px!important;margin-top:8px!important}'
        '    .an-workspace-grid>div:first-child>div:first-child{width:100%!important;padding:16px!important;box-sizing:border-box!important;border-radius:12px!important}'
        '    .an-workspace-grid>div:first-child>div:last-child{display:grid!important;grid-template-columns:1fr 1fr!important;gap:8px!important}'
        '    .an-workspace-grid>div:first-child>div:last-child>div{padding:12px!important;border-radius:10px!important}'
        '    .an-workspace-grid>div:first-child>div:last-child>div p:first-child{font-size:9px!important}'
        '    .an-workspace-grid>div:first-child>div:last-child>div p:last-child{font-size:18px!important}'
        '    .an-workspace-grid>div:last-child{position:relative!important;width:100%!important;min-height:240px!important}'
        '    .an-workspace-grid>div:last-child>div{position:relative!important;width:100%!important;height:240px!important}'
        '    .an-workspace-grid>div:last-child>div>canvas{width:100%!important;height:100%!important}'
        '    .an-subject-section{padding:0 16px 16px!important}'
        '    .an-subject-section>div{border-radius:12px!important;overflow:hidden!important}'
        '    .an-subject-section>div>div:first-child{padding:16px!important}'
        '    .an-subject-section>div>table,.an-subject-section>div>div:last-child{display:block!important;overflow-x:auto!important;-webkit-overflow-scrolling:touch!important;width:100%!important}'
        '    .an-subject-section>div>table td,.an-subject-section>div>table th,.an-subject-section>div>div:last-child td,.an-subject-section>div>div:last-child th{padding:10px 12px!important;font-size:12px!important;white-space:nowrap!important}'
        '    .an-timeline-section{padding:0 16px 20px!important}'
        '    .an-timeline-section>div{padding:16px!important;border-radius:12px!important}'
        '    .an-timeline-section>div>div:last-child{height:220px!important;position:relative!important}'
        '    .an-timeline-section>div>div:last-child>canvas{width:100%!important;height:100%!important}'
        '    .an-back-btn{width:calc(100% - 32px)!important;margin:0 16px 24px!important;justify-content:center!important;padding:14px 20px!important;box-sizing:border-box!important}'
        '  }'
        '  @media(max-width:400px){'
        '    .an-profile-header>div>div:first-child h2{font-size:14px!important}'
        '    .an-workspace-grid>div:first-child>div:last-child>div p:last-child{font-size:16px!important}'
        '    .an-subject-section>div>table td,.an-subject-section>div>table th,.an-subject-section>div>div:last-child td,.an-subject-section>div>div:last-child th{padding:8px!important;font-size:11px!important}'
        '  }'
        '</style>'

        '<script>'
        f'window.__chartData = {{'
        f'"labels": {chart_labels_json},'
        f'"studentData": {chart_student_data_json},'
        f'"formData": {chart_form_data_json},'
        f'"targetData": {chart_target_data_json},'
        f'"studentName": "{chart_student_name}",'
        f'"classLabel": "{chart_class_label}"'
        f'}};'
        f'window.__timelineData = {{'
        f'"labels": {timeline_labels_json},'
        f'"student": {timeline_student_json}'
        f'}};'
        '</script>'
        '<div style="background:#ffffff;padding:0;border-radius:16px;border:1px solid #e2e8f0;overflow:hidden;">'
        '  <div class="an-profile-header" style="padding:20px 16px;border-bottom:1px solid #e2e8f0;">'
        '    <div style="display:flex;align-items:center;justify-content:space-between;">'
        '      <div style="display:flex;align-items:center;gap:16px;">'
        f'        <div style="width:72px;height:72px;border-radius:50%;background:linear-gradient(135deg,#f97316 0%,#ef4444 100%);display:flex;align-items:center;justify-content:center;box-shadow:0 8px 24px rgba(249,115,22,0.3);flex-shrink:0;">'
        f'          <span style="color:#ffffff;font-size:26px;font-weight:700;font-family:"Plus Jakarta Sans",sans-serif;letter-spacing:0.02em;">{initials}</span>'
        '        </div>'
        '        <div>'
        f'          <h2 style="margin:0;color:#0f172a;font-size:22px;font-family:"Plus Jakarta Sans",sans-serif;font-weight:700;letter-spacing:-0.01em;">{student.name.upper()} — {student.class_name} {student.stream}</h2>'
        f'          <p style="margin:4px 0 0;color:#64748b;font-size:14px;">Admission Number: {student.admission_no}</p>'
        '        </div>'
        '      </div>'
        '    </div>'
        '  </div>'

        # ── Analysis Heading + Download/Term Controls ──
        '  <div style="padding:16px;display:flex;align-items:flex-start;justify-content:space-between;flex-wrap:wrap;gap:12px;">'
        '    <div>'
        '      <h3 style="margin:0;color:#0f172a;font-size:20px;font-family:\'Plus Jakarta Sans\',sans-serif;font-weight:700;">Analysis</h3>'
        '      <p style="margin:4px 0 0;color:#64748b;font-size:14px;">Student\'s exam performance analysis</p>'
        '    </div>'
        '    <div style="display:flex;align-items:center;gap:12px;">'
        '      <button class="an-dropdown-btn-green">'
        '        <svg width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg>'
        '        Download'
        '      </button>'
        f'      <select class="an-dropdown-select">{term_options}</select>'
        '    </div>'
        '  </div>'

        # ── Curriculum Subjects Link ──
        '  <div style="padding:0 16px 12px;">'
        '    <span class="an-curriculum-link">Curriculum Subjects</span>'
        '  </div>'

        # ── Two-Column Split Workspace ──
        '  <div class="an-workspace-wrap" style="padding:12px 16px;">'
        '    <div class="an-workspace-grid" style="display:flex;flex-direction:column;gap:16px;margin-top:16px;">'

        # ═══ LEFT COLUMN ═══
        '      <div style="display:flex;flex-direction:column;gap:16px;">'

        # ── Mean Grade Card ──
        '        <div style="background:#22c55e;border-radius:12px;padding:14px 18px;display:flex;justify-content:space-between;align-items:center;">'
        '          <div>'
        '            <p style="margin:0;color:rgba(255,255,255,0.8);font-size:12px;font-weight:500;">Mean Grade</p>'
        f'            <p style="margin:0;color:#ffffff;font-size:20px;font-weight:700;font-family:"Plus Jakarta Sans",sans-serif;line-height:1.2;">{mean_grade}</p>'
        '          </div>'
        f'          <p style="margin:0;color:rgba(255,255,255,0.85);font-size:12px;font-weight:500;text-align:right;">{student.class_name} - End term - ({student.year} {current_term})</p>'
        '        </div>'

        # ── Pill Toggle: Compare Analysis ──
        '        <div>'
        '          <p style="margin:0 0 8px;font-size:13px;color:#0f172a;font-weight:600;">Compare analysis using:</p>'
        '          <div style="display:flex;gap:10px;">'
        '            <label class="an-pill active" onclick="this.parentElement.querySelectorAll(\'.an-pill\').forEach(function(p){p.classList.remove(\'active\')});this.classList.add(\'active\');">'
        '              <input type="radio" name="compare_mode" value="previous" checked>'
        '              <svg width="16" height="16" viewBox="0 0 24 24" fill="none"><circle cx="12" cy="12" r="10" stroke="#22c55e" stroke-width="2"/><circle cx="12" cy="12" r="5" fill="#22c55e"/></svg>'
        '              Previous exam results'
        '            </label>'
        '            <label class="an-pill" onclick="this.parentElement.querySelectorAll(\'.an-pill\').forEach(function(p){p.classList.remove(\'active\')});this.classList.add(\'active\');">'
        '              <input type="radio" name="compare_mode" value="targets">'
        '              <svg width="16" height="16" viewBox="0 0 24 24" fill="none"><circle cx="12" cy="12" r="10" stroke="#94a3b8" stroke-width="2"/></svg>'
        '              Student targets'
        '            </label>'
        '          </div>'
        '        </div>'

        # ── Metric Cards (2x2 grid) ──
        '        <div style="display:grid;grid-template-columns:1fr 1fr;gap:8px;flex:1;">'

        # Card 1: Mean Marks
        '          <div style="background:#ffffff;border:1px solid #e2e8f0;border-radius:10px;padding:14px 16px;box-shadow:0 1px 3px rgba(0,0,0,0.04);display:flex;flex-direction:column;justify-content:center;min-height:72px;">'
        '            <p style="margin:0 0 4px;font-size:11px;font-weight:600;color:#64748b;letter-spacing:0.05em;text-transform:uppercase;">Mean Marks</p>'
        f'            <p style="margin:0;font-size:22px;font-weight:800;color:#0f172a;font-family:\'Plus Jakarta Sans\',sans-serif;line-height:1.1;">{mean_marks}%</p>'
        f'            <p style="margin:2px 0 0;font-size:11px;font-weight:600;color:{trend_color};">{trend_icon} {abs(marks_trend)}%</p>'
        '          </div>'

        # Card 2: Total Points
        '          <div style="background:#ffffff;border:1px solid #e2e8f0;border-radius:10px;padding:14px 16px;box-shadow:0 1px 3px rgba(0,0,0,0.04);display:flex;flex-direction:column;justify-content:center;min-height:72px;">'
        '            <p style="margin:0 0 4px;font-size:11px;font-weight:600;color:#64748b;letter-spacing:0.05em;text-transform:uppercase;">Total Points</p>'
        f'            <p style="margin:0;font-size:22px;font-weight:800;color:#0f172a;font-family:\'Plus Jakarta Sans\',sans-serif;line-height:1.1;">{total_points}</p>'
        f'            <p style="margin:2px 0 0;font-size:11px;color:#94a3b8;font-weight:500;">/ {latest.subject_count * 12 if latest else 0}</p>'
        '          </div>'

        # Card 3: Overall Position
        '          <div style="background:#ffffff;border:1px solid #e2e8f0;border-radius:10px;padding:14px 16px;box-shadow:0 1px 3px rgba(0,0,0,0.04);display:flex;flex-direction:column;justify-content:center;min-height:72px;">'
        '            <p style="margin:0 0 4px;font-size:11px;font-weight:600;color:#64748b;letter-spacing:0.05em;text-transform:uppercase;">Overall Position</p>'
        f'            <p style="margin:0;font-size:22px;font-weight:800;color:#0f172a;font-family:\'Plus Jakarta Sans\',sans-serif;line-height:1.1;">{overall_pos}</p>'
        '          </div>'

        # Card 4: Stream Position
        '          <div style="background:#ffffff;border:1px solid #e2e8f0;border-radius:10px;padding:14px 16px;box-shadow:0 1px 3px rgba(0,0,0,0.04);display:flex;flex-direction:column;justify-content:center;min-height:72px;">'
        '            <p style="margin:0 0 4px;font-size:11px;font-weight:600;color:#64748b;letter-spacing:0.05em;text-transform:uppercase;">Stream Position</p>'
        f'            <p style="margin:0;font-size:22px;font-weight:800;color:#0f172a;font-family:\'Plus Jakarta Sans\',sans-serif;line-height:1.1;">{stream_pos}</p>'
        '          </div>'

        '        </div>'
        '      </div>'

        # ═══ CHART (full width below) ═══
        '      <div style="width:100%;height:280px;position:relative;">'
        + (f'          <canvas id="performanceLineChart" '
           f'data-labels=\'{chart_labels_json}\' '
           f'data-student-data=\'{chart_student_data_json}\' '
           f'data-form-data=\'{chart_form_data_json}\' '
           f'data-target-data=\'{chart_target_data_json}\' '
           f'data-student-name="{chart_student_name}" '
           f'data-class-label="{chart_class_label}"></canvas>'
           if has_chart_data else
           '          <div style="display:flex;align-items:center;justify-content:center;height:100%;flex-direction:column;gap:12px;">'
           '            <svg width="48" height="48" fill="none" stroke="#cbd5e1" stroke-width="1.5" viewBox="0 0 24 24"><path d="M3 3v18h18"/><path d="M7 16l4-5 4 3 5-7"/></svg>'
           '            <p style="margin:0;color:#94a3b8;font-size:14px;font-weight:500;font-family:Inter,sans-serif;">No performance data records available for this exam term session.</p>'
           '          </div>'
           )
        + '      </div>'

        '    </div>'
        '  </div>'

        # ── Subject Performance Table ──
        '  <div class="an-subject-section" style="padding:0 16px 20px;">'
        '    <div style="background:#ffffff;border:1px solid #e2e8f0;border-radius:14px;overflow:hidden;">'
        '      <div style="padding:20px 24px 0 24px;">'
        '        <h3 style="margin:0;color:#0f172a;font-size:17px;font-family:\'Plus Jakarta Sans\',sans-serif;font-weight:700;">Subject Performance</h3>'
        '      </div>'
        '      <div style="overflow-x:auto;-webkit-overflow-scrolling:touch;">'
        '      <table style="width:100%;border-collapse:collapse;margin-top:12px;min-width:520px;">'
        '        <thead>'
        '          <tr style="border-bottom:1px solid #e2e8f0;">'
        '            <th style="padding:10px 20px;text-align:left;font-size:12px;font-weight:600;color:#94a3b8;">Name</th>'
        '            <th style="padding:10px 20px;text-align:left;font-size:12px;font-weight:600;color:#94a3b8;">Marks</th>'
        '            <th style="padding:10px 20px;text-align:left;font-size:12px;font-weight:600;color:#94a3b8;">Dev Exam</th>'
        '            <th style="padding:10px 20px;text-align:left;font-size:12px;font-weight:600;color:#94a3b8;">Dev Target</th>'
        '            <th style="padding:10px 20px;text-align:left;font-size:12px;font-weight:600;color:#94a3b8;">Grade</th>'
        '            <th style="padding:10px 20px;text-align:left;font-size:12px;font-weight:600;color:#94a3b8;">Class rank</th>'
        '          </tr>'
        '        </thead>'
        f'        <tbody>{subject_perf_rows}</tbody>'
        '      </table>'
        '      </div>'
        '    </div>'
        '  </div>'

        # ── Performance Over Time Chart ──
        '  <div class="an-timeline-section" style="padding:0 16px 20px;">'
        '    <div style="background:#ffffff;border:1px solid #e2e8f0;border-radius:14px;padding:24px;">'
        '      <h3 style="margin:0 0 16px;color:#0f172a;font-size:17px;font-family:\'Plus Jakarta Sans\',sans-serif;font-weight:700;">Performance Over Time</h3>'
        '      <div style="position:relative;height:280px;">'
        + (f'        <canvas id="performanceTimelineChart" data-tl-labels=\'{timeline_labels_json}\' data-tl-student=\'{timeline_student_json}\'></canvas>'
           if has_timeline_data else
           '          <div style="display:flex;align-items:center;justify-content:center;height:100%;flex-direction:column;gap:12px;">'
           '            <svg width="48" height="48" fill="none" stroke="#cbd5e1" stroke-width="1.5" viewBox="0 0 24 24"><path d="M3 3v18h18"/><path d="M7 16l4-5 4 3 5-7"/></svg>'
           '            <p style="margin:0;color:#94a3b8;font-size:14px;font-weight:500;font-family:Inter,sans-serif;">No performance data records available for this exam term session.</p>'
           '          </div>')
        + '      </div>'
        '    </div>'
        '  </div>'

        # ── Back Button ──
        '  <div style="padding:0 16px 24px;display:flex;justify-content:flex-start;">'
        '    <button class="an-back-btn" hx-get="/class-lists/search/submit/" hx-target="#search-card-container" hx-swap="innerHTML">'
        '      <svg width="14" height="14" fill="none" stroke="currentColor" stroke-width="2.5" viewBox="0 0 24 24"><path d="M19 12H5"/><polyline points="12 19 5 12 12 5"/></svg>'
        '      Back'
        '    </button>'
        '  </div>'

        '</div>'
    )
    return HttpResponse(html)



# ── Teacher Report Forms (class teachers only) ─────────────────────────
@login_required(login_url='login')
@never_cache
def teacher_report_forms(request):
    """Report Forms selection page — class teachers only. Pre-populated with their class."""
    from ..models import Exam

    school = get_request_school(request)
    if not school:
        messages.error(request, "No school context found.")
        return redirect('dashboard_alt')

    teacher = get_teacher_for_user(request.user)
    class_teacher_scope = get_class_teacher_scope(teacher)
    if not class_teacher_scope:
        messages.error(request, "Report cards are available to class teachers only.")
        return redirect('merit_list')

    ct_grade, ct_stream = class_teacher_scope

    grades = [ct_grade]

    grade_name = request.GET.get('grade', '').strip()
    stream_name = request.GET.get('stream', '').strip()
    exam_id = request.GET.get('exam_id', '').strip()

    streams = [ct_stream]

    selected_exam_name = ''
    selected_exam_term = ''
    selected_exam_year = ''
    if exam_id:
        try:
            ex = Exam.all_objects.get(id=exam_id, school=school, is_deleted=False)
            selected_exam_name = ex.name
            selected_exam_term = ex.term
            selected_exam_year = ex.year
        except Exam.DoesNotExist:
            pass

    return render(request, 'students/teacher_report_forms.html', {
        'grades': grades,
        'streams': streams,
        'selected_grade': grade_name,
        'selected_stream': stream_name,
        'selected_exam_id': exam_id,
        'selected_exam_name': selected_exam_name,
        'selected_exam_term': selected_exam_term,
        'selected_exam_year': selected_exam_year,
    })


@login_required(login_url='login')
@never_cache
def teacher_report_forms_display(request):
    """Display report cards for a specific Grade + Stream + Exam — class teachers only.

    Uses the shared ``build_report_card_context`` helper so class-teacher
    report cards are identical to admin ones.
    """
    from django.core.cache import cache
    from .helpers import (
        build_report_card_context_from_snapshot,
        get_report_forms_cache_key,
    )
    from ..models import Exam

    school = get_request_school(request)
    if not school:
        messages.error(request, "No school context found.")
        return redirect('dashboard_alt')

    teacher = get_teacher_for_user(request.user)
    class_teacher_scope = get_class_teacher_scope(teacher)
    if not class_teacher_scope:
        messages.error(request, "Report cards are available to class teachers only.")
        return redirect('merit_list')

    is_admin_view = False
    grade_name = request.GET.get('grade', '').strip()
    stream_name = request.GET.get('stream', '').strip()
    exam_id = request.GET.get('exam_id', '').strip()

    if not grade_name or not stream_name or not exam_id:
        messages.error(request, "Grade, Stream, and Exam are required.")
        return redirect('teacher_report_forms')

    ct_grade, ct_stream = class_teacher_scope
    if grade_name != ct_grade or stream_name != ct_stream:
        messages.error(request, "You can only view report cards for your assigned class.")
        return redirect('teacher_report_forms')

    cache_key = get_report_forms_cache_key(
        school.pk, grade_name, stream_name, exam_id, is_admin=is_admin_view,
    )
    cached_context = cache.get(cache_key)
    if cached_context:
        return render(request, 'students/report_card.html', cached_context)

    try:
        exam = Exam.all_objects.get(id=exam_id, school=school, is_deleted=False)
    except Exam.DoesNotExist:
        messages.error(request, "Exam not found.")
        return redirect('teacher_report_forms')

    try:
        ctx = build_report_card_context_from_snapshot(
            school, grade_name, stream_name, exam_id,
            is_admin=False,
            include_chart_svg=False,
        )
    except Exam.DoesNotExist:
        messages.error(request, "Exam not found.")
        return redirect('teacher_report_forms')

    if not ctx['student_marks_list']:
        messages.warning(request, "No students found for the selected class and stream.")
        return redirect('teacher_report_forms')

    available_grades = [ct_grade]
    available_streams = [ct_stream]
    available_exams = []
    exams_qs = Exam.all_objects.filter(school=school, is_deleted=False)
    if grade_name.startswith(('Grade 1', 'Grade 2', 'Grade 3')):
        exams_qs = exams_qs.filter(school_section='PRIMARY', sub_section='LOWER')
    elif grade_name.startswith(('Grade 4', 'Grade 5', 'Grade 6')):
        exams_qs = exams_qs.filter(school_section='PRIMARY', sub_section='UPPER')
    else:
        exams_qs = exams_qs.filter(school_section='JSS')
    for ex in exams_qs.order_by('-year', '-term', 'name'):
        available_exams.append({
            'id': str(ex.id), 'label': f"{ex.name} ({ex.term} {ex.year})",
            'name': ex.name, 'term': ex.term, 'year': ex.year,
        })

    view_context = {
        **ctx,
        'grade_name': grade_name,
        'stream_name': stream_name,
        'exam_label': f"{exam.name} - {exam.term} {exam.year}",
        'selected_exam_id': str(exam_id) if exam_id else '',
        'view_mode': 'bulk',
        'show_mobile_shell': False,
        'show_header': True,
        'show_control_panel': False,
        'is_async': False,
        'available_grades': available_grades,
        'available_streams': available_streams,
        'available_exams': available_exams,
        'is_admin_view': is_admin_view,
    }
    cache.set(cache_key, view_context, timeout=300)
    return render(request, 'students/report_card.html', view_context)


# ── HTMX API: section toggle for Add Student form ──────────────────────

def get_section_info(request):
    """Return next admission number and grade list for a given section."""
    section = request.GET.get('section', 'JSS').strip()
    if section not in ('PRIMARY', 'JSS'):
        section = 'JSS'
    next_adm = get_next_admission_no(school_section=section)
    if section == 'PRIMARY':
        grades = LOWER_PRIMARY_GRADE_CHOICES + PRIMARY_GRADE_CHOICES
    else:
        grades = JSS_GRADE_CHOICES
    return JsonResponse({'admission_no': next_adm, 'grades': grades})


@login_required(login_url='login')
def get_streams_for_grade(request):
    """Return stream names for a specific grade and section."""
    school = get_request_school(request)
    if not school:
        return JsonResponse({'streams': []})
    grade_name = request.GET.get('grade', '').strip()
    if not grade_name:
        return JsonResponse({'streams': []})
    from students.models import Stream, Grade
    grade_obj = Grade.all_objects.filter(school=school, name=grade_name).first()
    if not grade_obj:
        return JsonResponse({'streams': []})
    streams = list(
        Stream.all_objects.filter(school=school, grade=grade_obj)
        .values_list('name', flat=True).distinct().order_by('name')
    )
    return JsonResponse({'streams': streams})


@login_required(login_url='login')
@school_admin_required
def printouts_hub(request):
    """
    Premium Printouts hub page — card grid of all printable documents.
    """
    return render(request, 'students/printouts_hub.html')


@login_required(login_url='login')
@school_admin_required
def class_list_printout(request):
    """Thin wrapper — delegates to class_lists with view_mode=admin."""
    # Inject view_mode=admin into GET params if not already set
    if 'view_mode' not in request.GET:
        request.GET = request.GET.copy()
        request.GET['view_mode'] = 'admin'
    return class_lists(request)


@login_required(login_url='login')
def api_streams_for_grade_printout(request):
    """AJAX endpoint: returns streams for a given grade. Adds 'Combined' if 2+ streams.

    Teachers are scoped to their section — cannot fetch streams for other sections.
    Cached in Redis for SCORE_SHEET_CACHE_TTL.
    """
    from django.http import JsonResponse
    from ..models import Stream
    from .constants import LOWER_PRIMARY_GRADE_CHOICES, PRIMARY_GRADE_CHOICES

    school = get_request_school(request)
    if not school:
        return JsonResponse({'streams': []})

    grade_name = request.GET.get('grade', '').strip()
    if not grade_name:
        return JsonResponse({'streams': []})

    is_admin = user_has_main_school_admin_override(request.user)
    section = get_request_school_section(request)

    # Section enforcement for teachers
    if not is_admin:
        if section == 'LOWER_PRIMARY' and grade_name not in LOWER_PRIMARY_GRADE_CHOICES:
            return JsonResponse({'streams': []})
        elif section == 'PRIMARY' and grade_name not in PRIMARY_GRADE_CHOICES:
            return JsonResponse({'streams': []})
        elif section == 'JSS' and grade_name in LOWER_PRIMARY_GRADE_CHOICES + PRIMARY_GRADE_CHOICES:
            return JsonResponse({'streams': []})

    cache_key = _streams_printout_cache_key(school.pk, grade_name)
    cached = cache.get(cache_key)
    if cached is not None:
        return JsonResponse({'streams': cached})

    streams = list(
        Stream.all_objects.filter(school=school, grade__name=grade_name)
        .values_list('name', flat=True).order_by('name')
    )
    if len(streams) > 1:
        streams.append('Combined')
    cache.set(cache_key, streams, SCORE_SHEET_CACHE_TTL)
    return JsonResponse({'streams': streams})
@school_admin_required
def score_sheet(request):
    """
    Score Sheet page — Form + Stream + Subject selection for entering marks.
    """
    from ..models import Grade

    school = get_request_school(request)
    if not school:
        messages.error(request, "No school context found.")
        return redirect('school_admin_dashboard')

    grades = Grade.all_objects.filter(school=school).order_by('order').values_list('name', flat=True).distinct()

    import json

    section_colors = {
        'JSS': '#305CDE',
        'PRIMARY': '#00674F',
        'LOWER_PRIMARY': '#B45309',
    }

    ctx = {
        'grades': grades,
        'school_name': school.name,
        'school_logo': school.logo.url if school.logo else '',
        'school_address': school.address or '',
        'school_phone': school.phone_number or '',
        'school_email': school.email or '',
        'school_motto': school.motto or '',
        'section_accent': section_colors['JSS'],
        'section_colors_json': json.dumps(section_colors),
    }
    return render(request, 'students/score_sheet.html', ctx)


@login_required(login_url='login')
@school_admin_required
def analysis_report(request):
    from ..models import Grade
    import json

    school = get_request_school(request)
    if not school:
        messages.error(request, "No school context found.")
        return redirect('school_admin_dashboard')

    grades = Grade.all_objects.filter(school=school).order_by('order').values_list('name', flat=True).distinct()

    section_colors = {
        'JSS': '#305CDE',
        'PRIMARY': '#00674F',
        'LOWER_PRIMARY': '#B45309'
    }

    ctx = {
        'grades': grades,
        'section_colors_json': json.dumps(section_colors),
    }
    return render(request, 'students/analysis_report.html', ctx)


@login_required(login_url='login')
def api_exams_for_class(request):
    """AJAX endpoint: returns exams for a given grade.

    Only returns exams where ALL subjects have published mark submissions.
    Teachers are scoped to their section.
    Result is cached in Redis for SCORE_SHEET_CACHE_TTL.
    """
    from django.http import JsonResponse
    from django.db.models import Q
    from ..models import Exam, MarkSubmission, SubjectAssignment
    from .constants import LOWER_PRIMARY_GRADE_CHOICES, PRIMARY_GRADE_CHOICES

    school = get_request_school(request)
    if not school:
        return JsonResponse({'exams': []})

    grade_name = request.GET.get('grade', '').strip()
    if not grade_name:
        return JsonResponse({'exams': []})

    is_admin = user_has_main_school_admin_override(request.user)
    section = get_request_school_section(request)

    # Check Redis cache first
    cache_key = _exams_cache_key(school.pk, grade_name)
    cached = cache.get(cache_key)
    if cached is not None:
        return JsonResponse({'exams': cached})

    qs = Exam.all_objects.filter(school=school, is_deleted=False)

    if grade_name in LOWER_PRIMARY_GRADE_CHOICES:
        qs = qs.filter(school_section='PRIMARY', sub_section='LOWER')
    elif grade_name in PRIMARY_GRADE_CHOICES:
        qs = qs.filter(school_section='PRIMARY', sub_section='UPPER')
    else:
        qs = qs.filter(school_section='JSS')

    # Exam.classes scoping: never surface an exam in this grade's dropdown
    # unless the admin assigned it to this grade (empty list = whole section).
    # Without this, an exam scoped to Grade 7+8 still showed up for Grade 9
    # in merit list / report forms / analysis dropdowns.
    qs = filter_exams_by_classes(qs, grade_name)

    # Section enforcement for teachers
    if not is_admin:
        if section == 'LOWER_PRIMARY' and grade_name not in LOWER_PRIMARY_GRADE_CHOICES:
            return JsonResponse({'exams': []})
        elif section == 'PRIMARY' and grade_name not in PRIMARY_GRADE_CHOICES:
            return JsonResponse({'exams': []})
        elif section == 'JSS' and grade_name in LOWER_PRIMARY_GRADE_CHOICES + PRIMARY_GRADE_CHOICES:
            return JsonResponse({'exams': []})

    # Count total distinct subjects assigned to this grade across all streams
    sa_filters = Q(school=school, class_name=grade_name, is_active=True)
    if grade_name in LOWER_PRIMARY_GRADE_CHOICES:
        sa_filters &= Q(school_section='PRIMARY', sub_section='LOWER')
    elif grade_name in PRIMARY_GRADE_CHOICES:
        sa_filters &= Q(school_section='PRIMARY', sub_section='UPPER')
    else:
        sa_filters &= Q(school_section='JSS')
    total_subjects = SubjectAssignment.all_objects.filter(sa_filters).values('subject').distinct().count()

    all_exams = list(qs.order_by('-year', '-term', 'name'))

    complete_exams = []
    for exam in all_exams:
        # Only formally published submissions count. Raw marks (entered but
        # not yet published) must never surface the exam in merit/report
        # dropdowns — admin publication is the visibility gate.
        sub_filters = Q(
            school=school,
            class_name=grade_name,
            exam_name=exam.name,
            term=exam.term,
            year=exam.year,
            status='published',
        )
        published_count = MarkSubmission.all_objects.filter(sub_filters).values('subject').distinct().count()
        if published_count >= total_subjects and total_subjects > 0:
            complete_exams.append({
                'id': exam.id,
                'name': exam.name,
                # Display label matches Manage Exams (Opener Exam → Opener Assessment)
                'display_name': normalize_exam_display_name(exam.name),
                'term': exam.term,
                'year': exam.year,
            })

    # Cache the result
    cache.set(cache_key, complete_exams, SCORE_SHEET_CACHE_TTL)

    import logging
    logging.getLogger('students').info(
        'api_exams_for_class: school=%s grade=%s section=%s is_admin=%s total_subjects=%d complete_exams=%d',
        getattr(school, 'pk', None), grade_name, section, is_admin, total_subjects, len(complete_exams),
    )

    return JsonResponse({'exams': complete_exams})


@login_required(login_url='login')
@school_admin_required
def api_subjects_for_grade(request):
    """AJAX endpoint: returns subjects for a given grade, grouped by section.
    Cached in Redis for SCORE_SHEET_CACHE_TTL.
    """
    from django.http import JsonResponse
    from ..models import Subject

    school = get_request_school(request)
    if not school:
        return JsonResponse({'subjects': []})

    grade_name = request.GET.get('grade', '').strip()
    if not grade_name:
        return JsonResponse({'subjects': []})

    cache_key = _subjects_cache_key(school.pk, grade_name)
    cached = cache.get(cache_key)
    if cached is not None:
        return JsonResponse({'subjects': cached})

    subjects = list(
        Subject.all_objects.filter(school=school, grade=grade_name, is_active=True)
        .order_by('school_section', 'name')
        .values('id', 'name', 'code', 'school_section')
    )
    cache.set(cache_key, subjects, SCORE_SHEET_CACHE_TTL)
    return JsonResponse({'subjects': subjects})


@login_required(login_url='login')
@school_admin_required
def api_teacher_for_subject(request):
    """AJAX endpoint: returns the teacher assigned to a given grade+stream+subject.
    Cached in Redis for SCORE_SHEET_CACHE_TTL.
    """
    from django.http import JsonResponse
    from ..models import SubjectAssignment

    school = get_request_school(request)
    if not school:
        return JsonResponse({'teacher': None})

    grade_name = request.GET.get('grade', '').strip()
    stream_name = request.GET.get('stream', '').strip()
    subject_id = request.GET.get('subject_id', '').strip()

    if not grade_name or not subject_id:
        return JsonResponse({'teacher': None})

    cache_key = _teacher_cache_key(school.pk, grade_name, subject_id)
    cached = cache.get(cache_key)
    if cached is not None:
        return JsonResponse({'teacher': cached})

    assignment = SubjectAssignment.all_objects.filter(
        school=school,
        class_name=grade_name,
        subject_id=subject_id,
        is_active=True,
    )
    if stream_name:
        assignment = assignment.filter(stream=stream_name)

    assignment = assignment.select_related('teacher_profile__user').first()

    if assignment and assignment.teacher_profile and assignment.teacher_profile.user:
        teacher_name = assignment.teacher_profile.user.get_full_name() or assignment.teacher_profile.user.username
    else:
        teacher_name = None

    cache.set(cache_key, teacher_name, SCORE_SHEET_CACHE_TTL)
    return JsonResponse({'teacher': teacher_name})


@login_required(login_url='login')
@school_admin_required
def report_forms(request):
    """Report Forms page — Grade + Stream selection, then download report forms."""
    from ..models import Grade, Stream

    school = get_request_school(request)
    if not school:
        messages.error(request, "No school context found.")
        return redirect('school_admin_dashboard')

    grades = Grade.all_objects.filter(school=school).order_by('order').values_list('name', flat=True).distinct()

    grade_name = request.GET.get('grade', '').strip()
    stream_name = request.GET.get('stream', '').strip()
    exam_id = request.GET.get('exam_id', '').strip()

    streams = []
    if grade_name:
        streams = list(
            Stream.all_objects.filter(school=school, grade__name=grade_name)
            .values_list('name', flat=True).order_by('name')
        )

    selected_exam_name = ''
    selected_exam_term = ''
    selected_exam_year = ''
    if exam_id:
        try:
            ex = Exam.all_objects.get(id=exam_id, school=school, is_deleted=False)
            selected_exam_name = ex.name
            selected_exam_term = ex.term
            selected_exam_year = ex.year
        except Exam.DoesNotExist:
            pass

    return render(request, 'students/report_forms.html', {
        'grades': grades,
        'streams': streams,
        'selected_grade': grade_name,
        'selected_stream': stream_name,
        'selected_exam_id': exam_id,
        'selected_exam_name': selected_exam_name,
        'selected_exam_term': selected_exam_term,
        'selected_exam_year': selected_exam_year,
    })


@login_required(login_url='login')
def merit_list(request):
    """Merit List page — Form + Exam selection, then display results broadsheet inline.

    Section restrictions (teachers only):
      - LOWER_PRIMARY teachers  → Grade 1-3 only
      - PRIMARY (upper) teachers → Grade 4-6 only
      - JSS teachers             → Grade 7-9 only
      - BOTH / Admins            → All grades

    HTMX behavior:
      - GET (no params)             → render form only
      - GET with params (non-HTMX)  → render full results_list.html
      - GET with params (HX-Request) → render only the broadsheet partial
    """
    from ..models import Exam, Grade
    from .constants import (
        JSS_GRADE_CHOICES, LOWER_PRIMARY_GRADE_CHOICES, PRIMARY_GRADE_CHOICES,
    )
    from .grading_engine import prefetch_school_grading
    from .reports import build_broadsheet_for_merit_list

    school = get_request_school(request)
    if not school:
        messages.error(request, "No school context found.")
        if user_has_main_school_admin_override(request.user):
            return redirect('school_admin_dashboard')
        return redirect('dashboard_alt')

    is_admin = user_has_main_school_admin_override(request.user)
    section = get_request_school_section(request)

    # Populate the module-level grading cache
    prefetch_school_grading(school)

    # ── Section-scoped grade list for teachers ─────────────────────
    if is_admin:
        grades = Grade.all_objects.filter(school=school).order_by('order').values_list('name', flat=True).distinct()
    else:
        if section == 'LOWER_PRIMARY':
            allowed_grades = LOWER_PRIMARY_GRADE_CHOICES
        elif section == 'PRIMARY':
            allowed_grades = PRIMARY_GRADE_CHOICES
        else:
            allowed_grades = JSS_GRADE_CHOICES
        grades = Grade.all_objects.filter(
            school=school, name__in=allowed_grades
        ).order_by('order').values_list('name', flat=True).distinct()

    grade = request.GET.get('grade', '').strip()
    stream = request.GET.get('stream', '').strip()
    exam_id = request.GET.get('exam_id', '').strip()

    # ── Enforce section access for teachers ────────────────────────
    if not is_admin and grade and grade not in allowed_grades:
        messages.error(request, "You do not have access to that grade section.")
        return redirect('merit_list')

    # Show form if params missing
    if not (grade and exam_id):
        teacher = get_teacher_for_user(request.user)
        class_teacher_scope = get_class_teacher_scope(teacher)
        return render(request, 'students/merit_list.html', {
            'grades': grades,
            'selected_grade': grade,
            'selected_stream': stream,
            'selected_exam_id': exam_id,
            'show_table': False,
            'selected_exam': '',
            'is_teacher_view': not is_admin,
            'is_class_teacher': bool(class_teacher_scope),
        })

    # Look up the Exam object (build_broadsheet_for_merit_list expects an Exam, not an id)
    try:
        exam_object = Exam.all_objects.get(id=exam_id, school=school, is_deleted=False)
    except Exam.DoesNotExist:
        messages.error(request, "Selected exam not found.")
        return redirect('merit_list')

    # ── Validate exam belongs to teacher's allowed section ─────────
    if not is_admin:
        exam_section = exam_object.school_section or 'JSS'
        exam_sub = exam_object.sub_section
        if section == 'LOWER_PRIMARY' and not (exam_section == 'PRIMARY' and exam_sub == 'LOWER'):
            messages.error(request, "You do not have access to results for this exam section.")
            return redirect('merit_list')
        elif section == 'PRIMARY' and not (exam_section == 'PRIMARY' and exam_sub == 'UPPER'):
            messages.error(request, "You do not have access to results for this exam section.")
            return redirect('merit_list')
        elif section == 'JSS' and exam_section != 'JSS':
            messages.error(request, "You do not have access to results for this exam section.")
            return redirect('merit_list')

    # Exam.classes scoping: a merit broadsheet for a class this exam never
    # covered can only ever be empty — reject the impossible pairing.
    if not exam_covers_class(exam_object, grade):
        messages.error(
            request,
            f"{exam_object.name} was not created for {grade}.",
        )
        return redirect('merit_list')

    # Build the broadsheet context via the existing internal builder
    context = build_broadsheet_for_merit_list(request, school, grade, stream, exam_object)
    context['show_table'] = True
    context['grades'] = grades
    context['grade'] = grade
    context['stream'] = stream
    context['selected_grade'] = grade
    context['selected_stream'] = stream
    context['selected_exam_id'] = exam_id
    context['selected_exam'] = exam_object.name
    _print_label = request.GET.get('print_label', '').strip()
    if _print_label:
        context['selected_exam'] = _print_label
    # Context key matches the format used by results_list (year|term|exam_name|class_name|stream)
    context['selected_context_key'] = (
        f"{exam_object.year}|{exam_object.term}|{exam_object.name}|{grade}|{stream}"
    )

    # Section accent — prefer grade (Grade 1-3 = lower primary amber), exam section only as fallback
    section_colors = {
        'JSS':           '#305CDE',
        'PRIMARY':       '#00674F',
        'LOWER_PRIMARY': '#B45309',
    }
    if grade in LOWER_PRIMARY_GRADE_CHOICES:
        context['section_accent'] = section_colors['LOWER_PRIMARY']
        context['section_key'] = 'lower'
    elif grade in PRIMARY_GRADE_CHOICES:
        context['section_accent'] = section_colors['PRIMARY']
        context['section_key'] = 'primary'
    else:
        context['section_accent'] = section_colors['JSS']
        context['section_key'] = 'jss'

    # HTMX ASYNCHRONOUS PIPELINE INTERCEPTOR:
    context['is_teacher_view'] = not is_admin
    if request.headers.get('HX-Request') == 'true':
        return render(request, 'students/partials/broadsheet_snippet.html', context)

    # Standard fallback render execution route for native template delivery
    # (Renders merit_list.html with the form card + summary banner + broadsheet all in one page)
    teacher = get_teacher_for_user(request.user)
    class_teacher_scope = get_class_teacher_scope(teacher)
    context['is_class_teacher'] = bool(class_teacher_scope)
    return render(request, 'students/merit_list.html', context)


@login_required(login_url='login')
@school_admin_required
def analysis_report_pdf(request):
    """Generate PDF of the analysis report using WeasyPrint."""
    import json, base64, mimetypes
    from django.http import HttpResponse
    from django.template.loader import render_to_string
    from weasyprint import HTML
    from .analysis_report_pdf_builder import build_pdf_html

    api_response = api_analysis_data(request)
    data = json.loads(api_response.content)
    if 'error' in data:
        return HttpResponse(data['error'], status=400)

    body_html = build_pdf_html(data)
    school = get_request_school(request)
    watermark = school.name if school else 'Mainametrics Exam System'
    html_string = render_to_string('students/analysis_report_pdf.html', {
        'html_content': body_html,
        'watermark_text': watermark,
    })

    # Embed school logo as base64 for WeasyPrint
    school = get_request_school(request)
    if school and school.logo:
        try:
            logo_type = mimetypes.guess_type(school.logo.url)[0] or 'image/png'
            with school.logo.open('rb') as f:
                logo_b64 = base64.b64encode(f.read()).decode('ascii')
            data_uri = f'data:{logo_type};base64,{logo_b64}'
            html_string = html_string.replace(f'src="{school.logo.url}"', f'src="{data_uri}"')
        except Exception:
            pass

    pdf = HTML(string=html_string).write_pdf(optimize_size='images')
    grade_name = data.get('grade_name', 'Report')
    exam_name = data.get('exam', {}).get('name', '')
    filename = safe_pdf_filename('Analysis_Report', grade_name, exam_name)
    return HttpResponse(pdf, content_type='application/pdf', headers={'Content-Disposition': f'attachment; filename="{filename}"'})


@login_required(login_url='login')
@school_admin_required
def api_analysis_data(request):
    """JSON endpoint: returns all analysis data for a given exam+class for inline report rendering."""
    from collections import Counter, defaultdict
    from ..models import Exam, ExamSummary, Mark, Student

    school = get_request_school(request)
    if not school:
        return JsonResponse({'error': 'No school context'}, status=400)

    from .exams import _safe_id

    exam_id = _safe_id(request.GET.get('exam_id'))
    class_name_filter = request.GET.get('class_name', '').strip()
    stream_filter = request.GET.get('stream', '').strip()

    if not exam_id:
        return JsonResponse({'error': 'exam_id required'}, status=400)

    # "Combined" is the virtual stream the dropdown appends when a grade has
    # two or more streams — it means "every stream together", never a literal
    # stream value. Filtering on it matched no summary rows, so the summary
    # cards kept showing grade-wide means while the tables underneath came
    # back completely empty with "Students who sat 0".
    stream_label = stream_filter
    stream_filter = '' if stream_filter.lower() == 'combined' else stream_filter

    # Check Redis cache — this endpoint runs 200-500+ DB queries, caching is critical
    analysis_cache_key = _analysis_cache_key(school.pk, exam_id, class_name_filter or '', stream_label or '')
    try:
        cached_data = cache.get(analysis_cache_key)
    except Exception:
        cached_data = None
    if cached_data is not None:
        return JsonResponse(cached_data)

    exam = Exam.all_objects.filter(school=school, id=exam_id, is_deleted=False).first()
    if not exam:
        return JsonResponse({'error': 'Exam not found'}, status=404)

    # Exam.classes scoping: analysis for a class this exam never covered
    # can only ever be empty — reject the impossible pairing.
    if class_name_filter and not exam_covers_class(exam, class_name_filter):
        return JsonResponse(
            {'error': f'{exam.name} was not created for {class_name_filter}.'},
            status=400,
        )

    section = exam.school_section
    PRIMARY_ORDERED_LEVELS = ['EE', 'ME', 'AE', 'BE']
    from .constants import ORDERED_LEVELS
    breakdown_levels = PRIMARY_ORDERED_LEVELS if section == 'PRIMARY' else ORDERED_LEVELS
    sub_section = exam.sub_section

    # Auto-detect class_name if not provided — alphabetical (deterministic)
    # and section-scoped first, so a JSS exam never resolves to Grade 1 via
    # the other section's same-named exam in the same term/year.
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
        if auto_grades_list:
            class_name_filter = auto_grades_list[0]

    all_students = Student.all_objects.filter(school=school, is_active=True, status='Active')
    if class_name_filter:
        all_students = all_students.filter(class_name=class_name_filter)
    # A stream pick scopes the roll too: "Students who sat 98 of 106" has to
    # read against the selected stream's 52, never the whole grade's 106.
    if stream_filter:
        all_students = all_students.filter(stream=stream_filter)

    # This analysis is for a FIXED exam, so its cohort is historical: read the
    # snapshot columns and keep 🎓 graduates (is_active flips off at graduation,
    # which used to empty last year's exam the moment promotion ran).
    summaries_all = ExamSummary.all_objects.filter(
        enrolled_or_graduated_q(),
        school=school, exam_name=exam.name, term=exam.term, year=exam.year,
    )
    if class_name_filter:
        summaries_all = summaries_all.filter(class_name=class_name_filter)

    # summaries = stream-filtered subset for stats; summaries_all = full grade for chart
    summaries = summaries_all
    if stream_filter:
        summaries = summaries_all.filter(stream=stream_filter)

    # No recorded results at all → say so plainly instead of rendering an
    # all-zero report with empty tables and "Students who sat 0". HTTP 200 so
    # the page can show the message; the PDF builder reads data['error'].
    if not summaries.exists():
        _scope_label = class_name_filter or 'this class'
        if stream_label and stream_label.strip().lower() != 'combined':
            _scope_label = f'{_scope_label} ({stream_label})'
        return JsonResponse({
            'error': f'No recorded results for {_scope_label} in {exam.name} '
                     f'({exam.term} {exam.year}).',
        })

    # Teachers: detect section/sub_section from actual student data (their view is scoped)
    # Admins: already set from exam object above — no override needed
    from ..security.roles import user_has_main_school_admin_override
    is_admin_view = user_has_main_school_admin_override(request.user)
    if not is_admin_view:
        detected_sec = summaries_all.values_list('school_section', flat=True).distinct()
        detected_sec_list = [s for s in detected_sec if s]
        if detected_sec_list:
            section = detected_sec_list[0]
        detected_sub_vals = summaries_all.values_list('sub_section', flat=True).distinct()
        detected_sub_list = [s for s in detected_sub_vals if s and isinstance(s, str)]
        if detected_sub_list:
            sub_section = detected_sub_list[0]
        else:
            sub_section = None

    breakdown_levels = PRIMARY_ORDERED_LEVELS if section == 'PRIMARY' else ORDERED_LEVELS
    from .grading_engine import prefetch_school_grading, resolve_scale_fast, get_grading_scale
    prefetch_school_grading(school)
    grade_descriptors = resolve_scale_fast(school.pk, section, sub_section, subject_id=None, is_total_calculation=False)
    grading_scale_obj = get_grading_scale(school.pk, section, sub_section, subject_id=None)

    total_students = all_students.count()
    student_ids = summaries.values_list('student_id', flat=True).distinct()

    # Every table, chart and KPI below is scoped to the selected stream (or
    # to all of them when the virtual "Combined" option is picked).
    streams = list(
        summaries.values_list('stream', flat=True).distinct().order_by('stream')
    )
    grade_name = summaries_all.values_list('class_name', flat=True).first() or exam.name

    # Section key used by every aggregate grade below — the same resolution
    # the dashboard overview cards use, so this report can never disagree
    # with them about a headline Performance Level.
    from .constants import LOWER_PRIMARY_GRADE_CHOICES, PRIMARY_GRADE_CHOICES, JSS_GRADE_CHOICES
    if grade_name in LOWER_PRIMARY_GRADE_CHOICES:
        grade_section_key = 'LOWER_PRIMARY'
    elif grade_name in PRIMARY_GRADE_CHOICES:
        grade_section_key = 'PRIMARY'
    elif grade_name in JSS_GRADE_CHOICES:
        grade_section_key = 'JSS'
    else:
        grade_section_key = section

    student_ids_all = summaries_all.values_list('student_id', flat=True).distinct()

    all_marks = Mark.all_objects.filter(
        enrolled_or_graduated_q(),
        student__school=school,
        student_id__in=student_ids_all,
        term=exam.term,
        year=exam.year,
        exam_type=exam.name,
    ).exclude(is_absent=True).select_related('subject', 'student')

    # filtered marks = for stats only (selected stream)
    filtered_marks = Mark.all_objects.filter(
        enrolled_or_graduated_q(),
        student__school=school,
        student_id__in=student_ids,
        term=exam.term,
        year=exam.year,
        exam_type=exam.name,
    ).exclude(is_absent=True).select_related('subject', 'student')

    # Students who actually sat = distinct students with at least one
    # non-absent mark in scope, intersected with the active roll so the KPI
    # can never exceed it. Absent = the rest of the roll, so
    # enrolled = sat + absent exactly as the dashboard cards reconcile it.
    sat_id_set = set(filtered_marks.values_list('student_id', flat=True).distinct())
    roster_ids = set(all_students.values_list('id', flat=True))
    # Distribution entries and this KPI must describe the SAME learners, so
    # everything below bands only sat_id_set — the fully-absent learners are
    # dropped instead of being banded at 0 into BE2.
    sat_id_set = sat_id_set & roster_ids
    students_who_sat = len(sat_id_set)
    students_absent = max(total_students - students_who_sat, 0)

    # Per-student mark totals, folded once. The breakdown loops below used to
    # issue one query per learner, i.e. 100+ extra queries per table.
    student_totals = defaultdict(
        lambda: {'total_score': 0, 'total_points': 0, 'subject_count': 0, 'student_id': None}
    )
    for _mark in all_marks:
        _st = student_totals[_mark.student_id]
        _st['total_score'] += _mark.score
        _st['total_points'] += _mark.points or 0
        _st['subject_count'] += 1
        _st['student_id'] = _mark.student_id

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

    # ── Subject performance ──────────────────────────────────────────────
    from .dashboard import _mean_grade_for

    subject_perf = {}
    for mark in filtered_marks:
        if mark.subject_id and mark.subject:
            subj_name = mark.subject.name
            if subj_name not in subject_perf:
                subject_perf[subj_name] = {'total_points': 0, 'total_score': 0, 'count': 0, 'scores': [], 'code': mark.subject.code or ''}
            subject_perf[subj_name]['total_points'] += mark.points or 0
            subject_perf[subj_name]['total_score'] += mark.score or 0
            subject_perf[subj_name]['count'] += 1

    subject_rows = []
    for subj_name, data in sorted(subject_perf.items()):
        if data['count'] > 0:
            mean_pts = data['total_points'] / data['count']
            mean_mks = data['total_score'] / data['count']
            # Grade of the subject's MEAN MARKS — the same aggregate rule the
            # grade, stream and gender rows use, so SUBJECT STATISTICS and
            # CLASS GRADE SUMMARY can never disagree about a subject.
            plv = _mean_grade_for(mean_mks, grade_section_key, school)
            if plv in ('-', '', None, 'NO CONFIG'):
                plv = '-'
            from .constants import SUBJECT_SHORT_MAP, PRIMARY_SUBJECT_SHORT_MAP
            raw_code = data.get('code', '')
            short_map = SUBJECT_SHORT_MAP if section != 'PRIMARY' else PRIMARY_SUBJECT_SHORT_MAP
            short_name = short_map.get(raw_code, raw_code or subj_name[:6])
            subject_rows.append({
                'name': subj_name,
                'code': short_name,
                'mean_marks': round(mean_mks, 1),
                'points': round(mean_pts, 4),
                'change': None,
                'performance_level': plv,
                'performance_level_label': PLV_LABELS.get(plv, plv),
            })
    # Ranked by the SAME figure the Performance Level column is banded from
    # (mean marks), so a row can never sit above a subject with a stronger
    # level. Mean points only breaks an exact tie, then the name for a stable
    # order. The CLASS SUBJECT MEANS chart sorts identically.
    subject_rows.sort(key=lambda x: (-x['mean_marks'], -round(x['points'], 2), x['name']))

    # ── Previous exam for change calculation ─────────────────────────────
    # Walk BACKWARDS from this exam to the nearest earlier assessment that
    # really has results for this class. The old code simply took the entry
    # before it in sort order, which happily landed on a data-less
    # "END OF TERM ASSESSMENT" and left every change column reading 0.
    TERM_ORDER = {'Term 1': 1, 'Term 2': 2, 'Term 3': 3}
    def _exam_sort_key(name):
        nl = (name or '').lower()
        if 'opener' in nl or 'opening' in nl:
            return 1
        if 'mid' in nl:
            return 2
        if 'end' in nl or 'final' in nl:
            return 3
        return 4

    exam_list = []
    _seen_exam_keys = set()
    for ex in Exam.all_objects.filter(school=school, is_deleted=False):
        # Class/section checks FIRST: a school routinely keeps several rows
        # for one assessment (one per grade band), and marking the key as
        # seen before validating threw away every usable sibling.
        if class_name_filter and not exam_covers_class(ex, class_name_filter):
            continue
        if section and ex.school_section and ex.school_section != section:
            continue
        _key = (ex.name, ex.term, ex.year)
        if _key in _seen_exam_keys:
            continue
        _seen_exam_keys.add(_key)
        exam_list.append((ex.year or 0, TERM_ORDER.get(ex.term, 0), _exam_sort_key(ex.name), ex))
    exam_list.sort(key=lambda x: (x[0], x[1], x[2]))

    def _prior_summaries(cand):
        qs = ExamSummary.all_objects.filter(
            enrolled_or_graduated_q(),
            school=school, exam_name=cand.name, term=cand.term, year=cand.year,
        )
        if section:
            qs = qs.filter(school_section=section)
        if class_name_filter:
            qs = qs.filter(class_name=class_name_filter)
        if sub_section:
            qs = qs.filter(Q(sub_section=sub_section) | Q(sub_section__isnull=True) | Q(sub_section=''))
        return qs

    prev_exam = None
    for i, (_yr, _tn, _eo, ex) in enumerate(exam_list):
        if ex.id != exam.id:
            continue
        for _cand in reversed(exam_list[:i]):
            cand = _cand[3]
            cand_summaries = _prior_summaries(cand)
            cand_ids = list(cand_summaries.values_list('student_id', flat=True).distinct())
            if not cand_ids:
                continue
            cand_marks = Mark.all_objects.filter(
                enrolled_or_graduated_q(),
                student__school=school, student_id__in=cand_ids,
                term=cand.term, year=cand.year, exam_type=cand.name,
            ).exclude(is_absent=True)
            if not cand_marks.exists():
                continue
            prev_exam = cand
            break
        break

    prev_mean_marks = None
    prev_mean_points = None
    prev_subject_perf = {}
    if prev_exam:
        prev_summaries = _prior_summaries(prev_exam)
        if streams:
            prev_summaries = prev_summaries.filter(stream__in=streams)
        prev_student_ids = list(prev_summaries.values_list('student_id', flat=True).distinct())
        prev_all_marks = Mark.all_objects.filter(
            enrolled_or_graduated_q(),
            student__school=school, student_id__in=prev_student_ids,
            term=prev_exam.term, year=prev_exam.year, exam_type=prev_exam.name,
        ).exclude(is_absent=True).select_related('subject', 'student')
        prev_total_pts = 0
        prev_total_mks = 0
        prev_total_count = 0
        for m in prev_all_marks:
            prev_total_pts += m.points or 0
            prev_total_mks += m.score
            prev_total_count += 1
            if m.subject_id and m.subject:
                sn = m.subject.name
                if sn not in prev_subject_perf:
                    prev_subject_perf[sn] = {'total_points': 0, 'count': 0}
                prev_subject_perf[sn]['total_points'] += m.points or 0
                prev_subject_perf[sn]['count'] += 1
        if prev_total_count:
            prev_mean_marks = round(prev_total_mks / prev_total_count, 1)
            prev_mean_points = round(prev_total_pts / prev_total_count, 4)

    prev_exam_label = (
        f'{prev_exam.name} \u2013 {prev_exam.term} {prev_exam.year}' if prev_exam else ''
    )

    for row in subject_rows:
        row['change'] = None
        pd = prev_subject_perf.get(row['name'])
        if pd and pd['count'] > 0:
            row['change'] = round(row['points'] - pd['total_points'] / pd['count'], 2)

    # ── Stream stats (cards + charts) for every stream in scope ──────────
    stream_stats = {}
    for s in streams:
        s_ids = summaries.filter(stream=s).values_list('student_id', flat=True).distinct()
        s_marks = all_marks.filter(student_id__in=s_ids)
        total_pts = sum((m.points or 0) for m in s_marks)
        total_marks_sum = sum(m.score for m in s_marks)
        count = s_marks.count()
        stream_stats[s] = {
            'mean_points': round(total_pts / count, 4) if count else 0,
            'mean_marks': round(total_marks_sum / count, 1) if count else 0,
            # Sitters only — an all-absent learner is not an entry.
            'entries': len([sid for sid in s_ids if sid in sat_id_set]),
            '_total_pts': total_pts,
            '_total_marks': total_marks_sum,
            '_count': count,
        }

    # Overall = from selected stream (summary card data)
    def _weighted_means(stats_dict):
        t_pts = sum(v.get('_total_pts', 0) for v in stats_dict.values())
        t_mks = sum(v.get('_total_marks', 0) for v in stats_dict.values())
        t_cnt = sum(v.get('_count', 0) for v in stats_dict.values())
        if not t_cnt:
            return 0, 0
        return round(t_mks / t_cnt, 1), round(t_pts / t_cnt, 4)

    overall_mean_marks, overall_mean_points = _weighted_means(stream_stats)
    # No comparable earlier exam → the change columns read "—", never a
    # misleading 0.0 that looks like "no movement at all".
    mm_change = (
        round(overall_mean_marks - prev_mean_marks, 1)
        if prev_mean_marks is not None else None
    )
    mp_change = (
        round(overall_mean_points - prev_mean_points, 2)
        if prev_mean_points is not None else None
    )

    # Deviation baseline for the breakdown tables = the same weighted mean
    # (weighted by mark entries so a bigger stream can't be out-voted).
    grade_overall_mean_marks, grade_overall_mean_points = (
        overall_mean_marks, overall_mean_points
    )

    # ── Overall PLV ──────────────────────────────────────────────────────
    # Grade of the MEAN — the exact methodology of the dashboard overview
    # cards, so this headline can never disagree with them.
    overall_plv = '-'
    if overall_mean_marks:
        overall_plv = _mean_grade_for(overall_mean_marks, grade_section_key, school)
        if overall_plv in ('-', '', None, 'NO CONFIG', '\u2014'):
            overall_plv = '-'

    # ── Grade breakdown ──────────────────────────────────────────────────
    grade_breakdown = []
    for s in streams:
        s_summaries = summaries.filter(stream=s)
        row = {'form': f"{grade_name} {s}", 'X': 0, 'Y': 0, 'entries': 0}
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
            if summ.student_id not in sat_id_set:
                # Did not sit (fully absent): kept out of the distribution so
                # the level columns always sum to ENTRIES == students who sat.
                continue
            s_data = student_totals.get(summ.student_id) or {}
            computed_plv = None
            raw_plv = summ.overall_plv
            if raw_plv and raw_plv != '-' and raw_plv in row:
                computed_plv = raw_plv
            elif grading_scale_obj and grading_scale_obj.total_scale and s_data.get('subject_count'):
                # Band the RAW mark total — the exact convention the
                # broadsheet bands with (98/98 agreement); mean x 8 only
                # reproduced it in 65 of 98 cases.
                for ld in grading_scale_obj.total_scale:
                    if ld.get('min_marks', 0) <= s_data['total_score'] <= ld.get('max_marks', 0):
                        computed_plv = ld.get('level', '-')
                        break
            elif grade_descriptors and s_data.get('subject_count'):
                avg_pts = s_data['total_points'] / s_data['subject_count']
                for ld in grade_descriptors:
                    if ld.get('points') == round(avg_pts):
                        computed_plv = ld.get('level', '-')
                        break
            row['entries'] += 1
            if computed_plv in row:
                row[computed_plv] += 1
        row['mean_marks'] = stream_stats.get(s, {}).get('mean_marks', 0)
        row['mm_dev'] = round(row['mean_marks'] - grade_overall_mean_marks, 1)
        row['mean_points'] = stream_stats.get(s, {}).get('mean_points', 0)
        row['mp_dev'] = round(row['mean_points'] - grade_overall_mean_points, 2)
        row['performance_level'] = _mean_grade_for(
            row['mean_marks'], grade_section_key, school
        )
        if row['performance_level'] in ('-', '', None, 'NO CONFIG', '\u2014'):
            best_lvl = '-'
            best_count = 0
            for lvl in breakdown_levels:
                if row.get(lvl, 0) > best_count:
                    best_count = row[lvl]
                    best_lvl = lvl
            row['performance_level'] = best_lvl if best_count > 0 else '-'
        ct_for_stream = resolve_class_teacher(school, grade_name, s)
        if ct_for_stream and ct_for_stream.user:
            row['teacher'] = ct_for_stream.user.get_full_name() or ct_for_stream.user.username
        else:
            row['teacher'] = '-'
        grade_breakdown.append(row)

    if overall_plv == '-':
        all_plvs = [r.get('performance_level', '-') for r in grade_breakdown if r.get('performance_level', '-') != '-']
        if all_plvs:
            overall_plv = Counter(all_plvs).most_common(1)[0][0]

    total_row = {
        'form': grade_name, 'X': 0, 'Y': 0,
        'entries': sum(r['entries'] for r in grade_breakdown),
        'mean_marks': grade_overall_mean_marks, 'mm_dev': 0,
        'mean_points': grade_overall_mean_points, 'mp_dev': 0,
        'performance_level': overall_plv,
    }
    for lvl in breakdown_levels:
        total_row[lvl] = sum(r.get(lvl, 0) for r in grade_breakdown)

    # Class teacher for this grade — via assigned_task field (matches reports.py pattern)
    class_teacher_name = '-'
    ct_names = []
    for t in resolve_class_teachers_for_grade(school, grade_name, stream_filter or None):
        name = t.user.get_full_name() or t.user.username if t.user else '-'
        if name not in ct_names:
            ct_names.append(name)
    if ct_names:
        class_teacher_name = ', '.join(ct_names)
    total_row['teacher'] = class_teacher_name

    # ── Subject breakdowns (per stream) ──────────────────────────────────
    subject_breakdowns = {}
    for subj_name, data in sorted(subject_perf.items()):
        if data['count'] == 0:
            continue
        subj_rows = []
        _sw_mks = 0
        _sw_pts = 0
        _sw_n = 0
        for s in streams:
            s_ids_list = summaries.filter(stream=s).values_list('student_id', flat=True).distinct()
            subj_marks = all_marks.filter(student_id__in=s_ids_list, subject__name=subj_name)
            marked_ids = [
                sid for sid in set(subj_marks.values_list('student_id', flat=True))
                if sid in sat_id_set
            ]
            row = {'form': f"{grade_name} {s}", 'X': 0, 'Y': 0, 'entries': len(marked_ids)}
            for lvl in breakdown_levels:
                row[lvl] = 0
            total_pts = 0
            total_mks = 0
            count = 0
            for m in subj_marks:
                if m.student_id not in sat_id_set:
                    continue
                total_pts += m.points or 0
                total_mks += m.score
                count += 1
                plv_key = None
                if section == 'PRIMARY':
                    plv_key = m.primary_descriptor
                else:
                    if grade_descriptors:
                        # m.score is already a 0-100 percentage — re-dividing
                        # by maximum_marks produced values like 108 (max 50)
                        # that fell outside every band.
                        converted = m.score or 0
                        for ld in grade_descriptors:
                            if ld.get('min_score', 0) <= converted <= ld.get('max_score', 0):
                                plv_key = ld.get('level', '-')
                                break
                if plv_key and plv_key in row:
                    row[plv_key] += 1
                elif 'X' in row:
                    row['X'] += 1
            _sw_mks += total_mks
            _sw_pts += total_pts
            _sw_n += count
            mean_pts = total_pts / count if count else 0
            row['mean_marks'] = round(total_mks / count, 1) if count else 0
            row['mean_points'] = round(mean_pts, 4)
            # Grade of the row's mean marks — the same rule as every other
            # aggregate row, never mean x 8 against the 0-800 total scale.
            row['performance_level'] = _mean_grade_for(
                row['mean_marks'], grade_section_key, school
            )
            if row['performance_level'] in ('-', '', None, 'NO CONFIG', '\u2014'):
                row['performance_level'] = '-'
            subj_rows.append(row)

        # Subject-wide mean straight from the raw mark totals — weighting the
        # already-rounded stream means drifted a tenth away from SUBJECT
        # STATISTICS for the same subject.
        subj_mean_marks = round(_sw_mks / _sw_n, 1) if _sw_n else 0
        subj_mean_points = round(_sw_pts / _sw_n, 4) if _sw_n else 0
        for r in subj_rows:
            r['mm_dev'] = round(r['mean_marks'] - subj_mean_marks, 1)
            r['mp_dev'] = round(r['mean_points'] - subj_mean_points, 2)

        subj_total = {
            'form': grade_name, 'X': 0, 'Y': 0,
            'entries': sum(r['entries'] for r in subj_rows),
            'mean_marks': subj_mean_marks,
            'mm_dev': 0,
            'mean_points': subj_mean_points,
            'mp_dev': 0,
            'performance_level': '-',
        }
        for lvl in breakdown_levels:
            subj_total[lvl] = sum(r.get(lvl, 0) for r in subj_rows)
        subj_total['performance_level'] = _mean_grade_for(
            subj_mean_marks, grade_section_key, school
        )
        if subj_total['performance_level'] in ('-', '', None, 'NO CONFIG', '\u2014'):
            subj_total['performance_level'] = '-'

        # per-subject gender performance analysis
        subj_gender_rows = []
        for gender_label, gender_val in [('Girls', 'Female'), ('Boys', 'Male')]:
            g_student_ids = [
                sid for sid in set(
                    summaries.filter(student__gender=gender_val)
                    .values_list('student_id', flat=True)
                )
                if sid in sat_id_set
            ]
            g_subj_marks = all_marks.filter(student_id__in=g_student_ids, subject__name=subj_name)
            # ENTRIES = learners of this gender who actually have a mark in
            # THIS subject. It used to count every sitter of that gender in
            # the grade (55 girls even for CRE, where only 13 sat it), so the
            # Entries column never equalled the sum of the level columns.
            g_row = {'gender': gender_label, 'X': 0, 'Y': 0, 'entries': 0}
            for lvl in breakdown_levels:
                g_row[lvl] = 0
            g_total_pts = 0
            g_total_mks = 0
            g_count = 0
            for m in g_subj_marks:
                if m.student_id not in sat_id_set:
                    continue
                g_total_pts += m.points or 0
                g_total_mks += m.score
                g_count += 1
                plv_key = None
                if section == 'PRIMARY':
                    plv_key = m.primary_descriptor
                else:
                    if grade_descriptors:
                        # m.score is already a 0-100 percentage — never
                        # re-normalize by maximum_marks here.
                        converted = m.score or 0
                        for ld in grade_descriptors:
                            if ld.get('min_score', 0) <= converted <= ld.get('max_score', 0):
                                plv_key = ld.get('level', '-')
                                break
                if plv_key and plv_key in g_row:
                    g_row[plv_key] += 1
                elif 'X' in g_row:
                    g_row['X'] += 1
            # One mark per learner per subject, so g_count is exactly the
            # number of level cells just filled in.
            g_row['entries'] = g_count
            g_mean_pts = g_total_pts / g_count if g_count else 0
            g_row['mean_marks'] = round(g_total_mks / g_count, 1) if g_count else 0
            g_row['mm_dev'] = round(g_row['mean_marks'] - subj_mean_marks, 1)
            g_row['mean_points'] = round(g_mean_pts, 4)
            g_row['mp_dev'] = round(g_mean_pts - subj_mean_points, 2)
            g_row['performance_level'] = _mean_grade_for(
                g_row['mean_marks'], grade_section_key, school
            )
            if g_row['performance_level'] in ('-', '', None, 'NO CONFIG', '\u2014'):
                g_row['performance_level'] = '-'
            subj_gender_rows.append(g_row)

        subject_breakdowns[subj_name] = {
            'rows': subj_rows,
            'total': subj_total,
            'gender_rows': subj_gender_rows,
        }

    subject_names = sorted(subject_perf.keys())

    # ── Gender breakdown (overall) ───────────────────────────────────────
    gender_streams = {}
    for s in streams:
        s_student_ids = list(
            summaries.filter(stream=s).values_list('student_id', flat=True).distinct()
        )
        s_students = Student.all_objects.filter(id__in=s_student_ids)
        girls = s_students.filter(gender='Female').count()
        boys = s_students.filter(gender='Male').count()
        gender_streams[s] = {'girls': girls, 'boys': boys}
    total_girls = sum(g['girls'] for g in gender_streams.values())
    total_boys = sum(g['boys'] for g in gender_streams.values())

    # ── Student totals ────────────────────────────────────────────────────
    # Already folded once from `all_marks` above (see student_totals).

    # ── Gender performance analysis ──────────────────────────────────────
    gender_perf_rows = []
    for gender_label, gender_val in [('Girls', 'Female'), ('Boys', 'Male')]:
        g_summaries = summaries.filter(student__gender=gender_val)
        g_row = {'gender': gender_label, 'entries': 0, 'X': 0, 'Y': 0}
        for lvl in breakdown_levels:
            g_row[lvl] = 0
        g_total_pts = 0
        g_total_mks = 0
        g_total_subjects = 0
        for summ in g_summaries:
            if summ.student_id not in sat_id_set:
                # Did not sit — kept out of the distribution so ENTRIES
                # always equals the sum of the level columns.
                continue
            g_row['entries'] += 1
            s_data = student_totals.get(summ.student_id) or {}
            computed_plv = None
            raw_plv = summ.overall_plv
            if raw_plv and raw_plv != '-' and raw_plv in g_row:
                computed_plv = raw_plv
            elif grading_scale_obj and grading_scale_obj.total_scale and s_data.get('subject_count'):
                # Band the RAW mark total (the broadsheet convention), never
                # mean x 8 against the aggregated 0-800 scale.
                for ld in grading_scale_obj.total_scale:
                    if ld.get('min_marks', 0) <= s_data['total_score'] <= ld.get('max_marks', 0):
                        computed_plv = ld.get('level', '-')
                        break
            elif grade_descriptors and s_data.get('subject_count'):
                avg_pts = s_data['total_points'] / s_data['subject_count']
                for ld in grade_descriptors:
                    if ld.get('points') == round(avg_pts):
                        computed_plv = ld.get('level', '-')
                        break
            if computed_plv in g_row:
                g_row[computed_plv] += 1
            if s_data.get('subject_count'):
                g_total_pts += s_data['total_points']
                g_total_mks += s_data['total_score']
                g_total_subjects += s_data['subject_count']
        g_row['mean_marks'] = round(g_total_mks / g_total_subjects, 1) if g_total_subjects else 0
        g_row['mean_points'] = round(g_total_pts / g_total_subjects, 4) if g_total_subjects else 0
        g_row['mm_dev'] = round(g_row['mean_marks'] - grade_overall_mean_marks, 1)
        g_row['mp_dev'] = round(g_row['mean_points'] - grade_overall_mean_points, 2)
        g_row['performance_level'] = _mean_grade_for(
            g_row['mean_marks'], grade_section_key, school
        )
        if g_row['performance_level'] in ('-', '', None, 'NO CONFIG', '\u2014'):
            g_row['performance_level'] = '-'
        gender_perf_rows.append(g_row)

    # ── Per-subject gender breakdown ─────────────────────────────────────
    subject_gender = {}
    for subj_name in subject_names:
        sg = {}
        for s in streams:
            s_ids_list = list(
                summaries.filter(stream=s).values_list('student_id', flat=True).distinct()
            )
            subj_marks = all_marks.filter(student_id__in=s_ids_list, subject__name=subj_name)
            marked_ids = list(subj_marks.values_list('student_id', flat=True).distinct())
            subj_students = Student.all_objects.filter(id__in=marked_ids)
            sg[s] = {
                'girls': subj_students.filter(gender='Female').count(),
                'boys': subj_students.filter(gender='Male').count(),
            }
        subject_gender[subj_name] = sg

    # ── Top students ─────────────────────────────────────────────────────
    # Scoped to the report's cohort (class + stream), so a stream pick can
    # never surface another stream's learners.
    student_summaries_map = {}
    for summ in summaries:
        student_summaries_map[summ.student_id] = summ

    ranked_students = []
    for sid, data in student_totals.items():
        summ = student_summaries_map.get(sid)
        if not summ or data['subject_count'] == 0 or sid not in sat_id_set:
            continue
        mean_marks = data['total_score'] / data['subject_count']
        mean_points = data['total_points'] / data['subject_count']
        student_obj = Student.all_objects.filter(id=sid).first()
        if not student_obj:
            continue
        student_name = ''
        if student_obj.user:
            student_name = student_obj.user.get_full_name() or student_obj.user.username
        else:
            student_name = student_obj.name or student_obj.admission_no or f'Student {sid}'
        plv = '-'
        if grading_scale_obj and grading_scale_obj.total_scale:
            # Band the learner's RAW total — exactly what the broadsheet and
            # ExamSummary.overall_plv do (98/98 agreement); mean x 8 only
            # reproduced it in 65 of 98 cases.
            for ld in grading_scale_obj.total_scale:
                if ld.get('min_marks', 0) <= data['total_score'] <= ld.get('max_marks', 0):
                    plv = ld.get('level', '-')
                    break
        if plv == '-':
            plv = _mean_grade_for(mean_marks, grade_section_key, school)
            if plv in ('-', '', None, 'NO CONFIG', '\u2014'):
                plv = '-'
        mm_dev = round(mean_marks - grade_overall_mean_marks, 1)
        mp_dev = round(mean_points - grade_overall_mean_points, 2)
        ranked_students.append({
            'admission_no': student_obj.admission_no or '',
            'name': student_name,
            'stream': (summ.stream or student_obj.stream or ''),
            'gender': student_obj.gender or 'Not Specified',
            'mean_marks': round(mean_marks, 1),
            'mean_points': round(mean_points, 2),
            'total_marks': data['total_score'],
            'mm_dev': mm_dev,
            'mp_dev': mp_dev,
            'performance_level': plv,
            'performance_level_label': PLV_LABELS.get(plv, plv),
        })

    # ── Ranking ─────────────────────────────────────────────────────────
    # Display order: mean marks (the figure the PLV is banded from), then
    # mean points, total marks, admission no — a cascade that never depends
    # on database order, so two runs can never rank a class differently.
    ranked_students.sort(key=lambda x: (-x['mean_marks'], -x['mean_points'],
                                        -x['total_marks'], x['admission_no']))
    total_overall = len(ranked_students)

    def _competition_ranks(rows, rank_field):
        """Standard competition ranking (1, 2, 2, 4).

        Learners equal on mean marks AND mean points share one rank; the next
        learner skips as many places as there were tied learners, so the
        table never invents a difference the results do not contain.
        `rows` must already be in display order; positions are counted
        within `rows` itself (a stream's ranks restart at 1).
        """
        prev_key = object()
        prev_rank = 0
        for i, row in enumerate(rows):
            key = (row['mean_marks'], row['mean_points'])
            if key == prev_key:
                row[rank_field] = prev_rank
            else:
                prev_rank = i + 1
                row[rank_field] = prev_rank
                prev_key = key
        return rows

    def _top_with_ties(rows, n):
        """First `n` learners, extended so a tie is never cut in half: if the
        3rd and 4th learners are level, both are shown (both read rank 3)."""
        if not rows or n <= 0:
            return []
        cut = min(n, len(rows))
        key = (rows[cut - 1]['mean_marks'], rows[cut - 1]['mean_points'])
        end = cut
        while end < len(rows) and (rows[end]['mean_marks'],
                                   rows[end]['mean_points']) == key:
            end += 1
        return rows[:end]

    _competition_ranks(ranked_students, 'overall_rank')

    # Stream totals + stream rank
    stream_student_counts = Counter()
    for st in ranked_students:
        stream_student_counts[st['stream']] += 1
    stream_rows = defaultdict(list)
    for st in ranked_students:
        stream_rows[st['stream']].append(st)
    for st in ranked_students:
        st['strm_total'] = stream_student_counts[st['stream']]
    for _rows in stream_rows.values():
        _competition_ranks(_rows, 'strm_rank')

    top_students = _top_with_ties(ranked_students, 3)

    # Top boys — ranked among boys only
    boys_ranked = [s for s in ranked_students if s['gender'] == 'Male']
    total_boys_in_grade = len(boys_ranked)
    _competition_ranks(boys_ranked, 'overall_boys_rank')
    boys_stream_counts = Counter()
    for st in boys_ranked:
        boys_stream_counts[st['stream']] += 1
    boys_by_stream = defaultdict(list)
    for st in boys_ranked:
        boys_by_stream[st['stream']].append(st)
    for st in boys_ranked:
        st['boys_strm_total'] = boys_stream_counts[st['stream']]
    for _rows in boys_by_stream.values():
        _competition_ranks(_rows, 'boys_strm_rank')
    top_boys = _top_with_ties(boys_ranked, 3)

    # Top girls — ranked among girls only
    girls_ranked = [s for s in ranked_students if s['gender'] == 'Female']
    total_girls_count = len(girls_ranked)
    _competition_ranks(girls_ranked, 'overall_girls_rank')
    girls_stream_counts = Counter()
    for st in girls_ranked:
        girls_stream_counts[st['stream']] += 1
    girls_by_stream = defaultdict(list)
    for st in girls_ranked:
        girls_by_stream[st['stream']].append(st)
    for st in girls_ranked:
        st['girls_strm_total'] = girls_stream_counts[st['stream']]
    for _rows in girls_by_stream.values():
        _competition_ranks(_rows, 'girls_strm_rank')
    top_girls = _top_with_ties(girls_ranked, 3)

    # ── Performance over time ────────────────────────────────────────────
    # Chronological (year → term → exam type), never alphabetical: the old
    # order_by('year', 'term', 'name') put "END OF TERM" before "Opener"
    # inside the same term and plotted the whole series backwards.
    pot_exams = Exam.all_objects.filter(school=school, is_deleted=False)
    seen_pot_keys = set()
    pot_unique_exams = []
    for pe in pot_exams:
        key = (pe.name, pe.term, pe.year)
        if key in seen_pot_keys:
            continue
        pe_summaries = ExamSummary.all_objects.filter(
            school=school, exam_name=pe.name, term=pe.term, year=pe.year,
        )
        if class_name_filter:
            pe_summaries = pe_summaries.filter(class_name=class_name_filter)
        if section:
            pe_summaries = pe_summaries.filter(school_section=section)
        if pe_summaries.exists():
            seen_pot_keys.add(key)
            pot_unique_exams.append(pe)
    pot_unique_exams.sort(
        key=lambda e: (
            e.year or 0, TERM_ORDER.get(e.term, 0), _exam_sort_key(e.name), e.name or ''
        )
    )

    pot_labels = []
    pot_streams_data = {s: [] for s in streams}
    pot_overall_data = []
    for pot_exam in pot_unique_exams:
        pot_summaries = ExamSummary.all_objects.filter(
            school=school, exam_name=pot_exam.name, term=pot_exam.term, year=pot_exam.year,
        )
        if class_name_filter:
            pot_summaries = pot_summaries.filter(class_name=class_name_filter)
        if section:
            pot_summaries = pot_summaries.filter(school_section=section)
        if not pot_summaries.exists():
            continue
        pot_labels.append(f"{grade_name} {pot_exam.term}, {pot_exam.name}, {pot_exam.year}")
        pot_all_marks = Mark.all_objects.filter(
            student__school=school,
            student_id__in=pot_summaries.values_list('student_id', flat=True).distinct(),
            term=pot_exam.term, year=pot_exam.year, exam_type=pot_exam.name,
        ).exclude(is_absent=True)
        _pot_pts = 0
        _pot_cnt = 0
        for s in streams:
            s_ids = pot_summaries.filter(stream=s).values_list('student_id', flat=True).distinct()
            s_marks = pot_all_marks.filter(student_id__in=s_ids)
            total_pts = sum((m.points or 0) for m in s_marks)
            count = s_marks.count()
            # null (not 0) for a stream that sat no papers that term, so the
            # line breaks instead of diving to the axis floor.
            pot_streams_data[s].append(round(total_pts / count, 4) if count else None)
            _pot_pts += total_pts
            _pot_cnt += count
        pot_overall_data.append(round(_pot_pts / _pot_cnt, 4) if _pot_cnt else None)

    # ── Exam groups for dropdown ─────────────────────────────────────────
    all_exams_for_school = Exam.all_objects.filter(school=school, year=exam.year, is_deleted=False).order_by('-year', 'term', 'name')
    exam_groups_dict = {}
    seen_exam_keys = set()
    for ex in all_exams_for_school:
        key = (ex.name, ex.term, ex.year)
        if key in seen_exam_keys:
            continue
        grade_label = ex.school_section or 'JSS'
        first_summary = ExamSummary.all_objects.filter(
            school=school, exam_name=ex.name, term=ex.term, year=ex.year,
        ).select_related('student').first()
        if first_summary and first_summary.student:
            grade_label = first_summary.student.class_name
        term_label = f"{grade_label} - {ex.term} ({ex.year})"
        if term_label not in exam_groups_dict:
            exam_groups_dict[term_label] = []
        exam_groups_dict[term_label].append({'id': ex.id, 'name': ex.name})
        seen_exam_keys.add(key)
    exam_groups = [{'label': k, 'exams': v} for k, v in exam_groups_dict.items()]

    available_grades = list(
        Student.all_objects.filter(school=school, is_active=True, status='Active')
        .values_list('class_name', flat=True).distinct().order_by('class_name')
    )

    # ── Subject teachers ─────────────────────────────────────────────────
    from ..models import SubjectAssignment
    subject_teachers = {}
    for subj_name in subject_names:
        assignments = SubjectAssignment.all_objects.filter(
            school=school, class_name=grade_name, subject__name=subj_name, is_active=True
        ).select_related('teacher_profile__user')
        teacher_names = []
        for a in assignments:
            if a.teacher_profile and a.teacher_profile.user:
                name = a.teacher_profile.user.get_full_name() or a.teacher_profile.user.username
                if name not in teacher_names:
                    teacher_names.append(name)
        subject_teachers[subj_name] = ', '.join(teacher_names) if teacher_names else '-'

    # Per-stream subject teacher lookup
    subject_stream_teachers = {}
    for subj_name in subject_names:
        assignments = SubjectAssignment.all_objects.filter(
            school=school, class_name=grade_name, subject__name=subj_name, is_active=True
        ).select_related('teacher_profile__user')
        stream_map = {}
        for a in assignments:
            if a.teacher_profile and a.teacher_profile.user:
                name = a.teacher_profile.user.get_full_name() or a.teacher_profile.user.username
                if a.stream:
                    stream_map[a.stream] = name
        subject_stream_teachers[subj_name] = stream_map

    # Attach subject teacher name to each per-subject breakdown row (per-stream)
    for subj_name in subject_breakdowns:
        bd = subject_breakdowns[subj_name]
        stream_tch = subject_stream_teachers.get(subj_name, {})
        for r in bd['rows']:
            stream_part = r['form'].replace(grade_name, '').strip()
            r['teacher'] = stream_tch.get(stream_part, subject_teachers.get(subj_name, '-'))
        bd['total']['teacher'] = subject_teachers.get(subj_name, '-')

    # ── Class Grade Summary (per-subject) ────────────────────────────────
    class_grade_summary_rows = []
    for subj_name in subject_names:
        bd = subject_breakdowns.get(subj_name)
        if not bd:
            continue
        s_rows = bd.get('rows', [])
        _tot = bd.get('total', {}) or {}
        row_data = {
            'name': subj_name,
            'entries': _tot.get('entries', sum(r.get('entries', 0) for r in s_rows)),
            'mean_marks': _tot.get('mean_marks', 0),
            'mm_dev': 0,
            'mean_points': _tot.get('mean_points', 0),
            'mp_dev': 0,
            'performance_level': '-',
            'teacher': subject_teachers.get(subj_name, '-'),
        }
        for lvl in breakdown_levels:
            row_data[lvl] = sum(r.get(lvl, 0) for r in s_rows)
        row_data['mm_dev'] = round(row_data['mean_marks'] - overall_mean_marks, 1)
        row_data['mp_dev'] = round(row_data['mean_points'] - overall_mean_points, 2)
        # Same aggregate rule as SUBJECT STATISTICS, so the two subject tables
        # can never print a different Performance Level for one subject.
        row_data['performance_level'] = _mean_grade_for(
            row_data['mean_marks'], grade_section_key, school
        )
        if row_data['performance_level'] in ('-', '', None, 'NO CONFIG', '\u2014'):
            row_data['performance_level'] = '-'
        class_grade_summary_rows.append(row_data)
    # Same ranking rule as SUBJECT STATISTICS — the level column here is
    # banded from mean marks too, so both subject tables always read in the
    # same order with the same performance levels.
    class_grade_summary_rows.sort(
        key=lambda x: (-x['mean_marks'], -round(x['mean_points'], 2), x['name'])
    )

    # ── Presentation rounding ────────────────────────────────────────────
    # Broad-sheet convention: marks and mark deviations to 1 dp, points,
    # point deviations and changes to 2 dp. Rounded once, here, so no two
    # tables can print the same figure differently.
    _rows_1 = (('mean_marks', 1), ('mm_dev', 1))
    _rows_2 = (('mean_points', 2), ('mp_dev', 2), ('points', 2))

    def _round_rows(rows, fields):
        for _r in rows or []:
            for _f, _dp in fields:
                if isinstance(_r.get(_f), (int, float)):
                    _r[_f] = round(_r[_f], _dp)

    _all_fields = _rows_1 + _rows_2
    _round_rows(subject_rows, _all_fields)
    _round_rows(grade_breakdown, _all_fields)
    _round_rows([total_row], _all_fields)
    _round_rows(gender_perf_rows, _all_fields)
    _round_rows(class_grade_summary_rows, _all_fields)
    _round_rows(ranked_students, _all_fields)
    for _bd in subject_breakdowns.values():
        _round_rows(_bd.get('rows'), _all_fields)
        _round_rows([_bd.get('total')], _all_fields)
        _round_rows(_bd.get('gender_rows'), _all_fields)
    for _ss in stream_stats.values():
        if isinstance(_ss.get('mean_marks'), (int, float)):
            _ss['mean_marks'] = round(_ss['mean_marks'], 1)
        if isinstance(_ss.get('mean_points'), (int, float)):
            _ss['mean_points'] = round(_ss['mean_points'], 2)
    overall_mean_marks = round(overall_mean_marks, 1)
    overall_mean_points = round(overall_mean_points, 2)
    grade_overall_mean_marks = round(grade_overall_mean_marks, 1)
    grade_overall_mean_points = round(grade_overall_mean_points, 2)

    data = {
        'school': {
            'name': school.name,
            'logo': school.logo.url if school.logo else '',
            'address': school.address or '',
            'phone': school.phone_number or '',
            'email': school.email or '',
            'motto': school.motto or '',
        },
        'exam': {
            'id': exam.id,
            'name': exam.name,
            'term': exam.term,
            'year': exam.year,
        },
        'grade_name': grade_name,
        # Banner label — keeps the virtual "Combined" pick visible.
        'stream_filter': stream_label or '',
        'streams': streams,
        'streams_all': streams,
        'students_who_sat': students_who_sat,
        'students_absent': students_absent,
        'total_students': total_students,
        'subject_rows': subject_rows,
        'stream_stats': stream_stats,
        'overall_mean_points': overall_mean_points,
        'overall_mean_marks': overall_mean_marks,
        'mm_change': mm_change,
        'mp_change': mp_change,
        'prev_exam_label': prev_exam_label,
        'overall_plv': overall_plv,
        'overall_plv_label': PLV_LABELS.get(overall_plv, overall_plv),
        'grade_breakdown': grade_breakdown,
        'total_row': total_row,
        'ordered_levels': breakdown_levels,
        'subject_breakdowns': subject_breakdowns,
        'subject_names': subject_names,
        'gender_streams': gender_streams,
        'total_girls': total_girls,
        'total_boys': total_boys,
        'gender_perf_rows': gender_perf_rows,
        'top_students': top_students,
        'top_boys': top_boys,
        'top_girls': top_girls,
        'total_overall': total_overall,
        'total_boys_in_grade': total_boys_in_grade,
        'total_girls_count': total_girls_count,
        'subject_gender': subject_gender,
        'subject_teachers': subject_teachers,
        'class_grade_summary_rows': class_grade_summary_rows,
        'breakdown_levels': breakdown_levels,
        'pot_labels': pot_labels,
        'pot_streams_data': pot_streams_data,
        'pot_overall_data': pot_overall_data,
        'plv_labels': PLV_LABELS,
        'exam_groups': exam_groups,
        'available_grades': available_grades,
        'current_exam_id': exam.id,
        'all_ranked_students': ranked_students,
    }
    # Cache for 5 minutes — this endpoint runs 200-500+ DB queries
    cache.set(analysis_cache_key, data, SCORE_SHEET_CACHE_TTL)
    return JsonResponse(data)


# ─────────────────────────────────────────────────────────────────────────────
# REPORT FORMS DISPLAY — shows all report cards for a grade+stream+exam
# ─────────────────────────────────────────────────────────────────────────────

@login_required(login_url='login')
@school_admin_required
def report_forms_display(request):
    """Display all report cards for a specific Grade + Stream + Exam.

    When ``view_mode=print`` is passed (from the bulk Print button's isolated
    window fetch), the stripped ``report_card_print.html`` template is rendered
    directly so the popup tab has zero base-template chrome - clean print output.
    """
    from django.core.cache import cache
    from .helpers import (
        build_report_card_context_from_snapshot,
        get_report_forms_cache_key,
    )
    from ..models import Exam, Grade, Stream

    school = get_request_school(request)
    if not school:
        messages.error(request, "No school context found.")
        return redirect('school_admin_dashboard')

    is_admin_view = True  # @school_admin_required decorator ensures admin-only access

    grade_name = request.GET.get('grade', '').strip()
    stream_name = request.GET.get('stream', '').strip()
    exam_id = request.GET.get('exam_id', '').strip()
    view_mode = request.GET.get('view_mode', '').strip().lower()

    # Optional print-options flags (driven by the dashboard checkboxes).
    # Reserved for future conditional rendering of fees / QR codes / headers
    # inside the report card; passed through to the template context as-is.
    show_fees    = request.GET.get('show_fees',    'false').lower() in ('1', 'true', 'yes')
    show_qr      = request.GET.get('show_qr',      'false').lower() in ('1', 'true', 'yes')
    show_header  = request.GET.get('show_header',  'false').lower() in ('1', 'true', 'yes')

    if not grade_name or not stream_name or not exam_id:
        messages.error(request, "Grade, Stream, and Exam are required.")
        return redirect('report_forms')

    # Smart cache: check for cached context first.
    # Bypass cache for view_mode=print so the live flag is honoured without
    # waiting for the 5-minute TTL to expire.
    target_template = (
        'students/report_card_print.html'
        if view_mode == 'print'
        else 'students/report_card.html'
    )
    cache_key = get_report_forms_cache_key(
        school.pk, grade_name, stream_name, exam_id, is_admin=is_admin_view,
    )
    if view_mode != 'print':
        cached_context = cache.get(cache_key)
        if cached_context:
            return render(request, target_template, cached_context)

    # Resolve the exam up-front so we can give a friendly 404 instead of a ValueError
    try:
        exam = Exam.all_objects.get(id=exam_id, school=school, is_deleted=False)
    except Exam.DoesNotExist:
        messages.error(request, "Exam not found.")
        return redirect('report_forms')

    # ── Unified data build (shared with the bulk PDF path) ────────────────────
    try:
        ctx = build_report_card_context_from_snapshot(
            school, grade_name, stream_name, exam_id,
            is_admin=is_admin_view,
            include_chart_svg=False,
        )
    except Exam.DoesNotExist:
        messages.error(request, "Exam not found.")
        return redirect('report_forms')

    if not ctx['student_marks_list']:
        messages.warning(request, "No students found for the selected class and stream.")
        return redirect('report_forms')

    # ── View-chrome extras (dropdowns, header text, mode flags) ───────────────
    available_grades = list(
        Grade.all_objects.filter(school=school).order_by('order')
        .values_list('name', flat=True).distinct()
    )
    available_streams = list(
        Stream.all_objects.filter(school=school, grade__name=grade_name)
        .values_list('name', flat=True).order_by('name')
    )
    exams_qs = Exam.all_objects.filter(school=school, is_deleted=False)
    if grade_name.startswith(('Grade 1', 'Grade 2', 'Grade 3')):
        exams_qs = exams_qs.filter(school_section='PRIMARY', sub_section='LOWER')
    elif grade_name.startswith(('Grade 4', 'Grade 5', 'Grade 6')):
        exams_qs = exams_qs.filter(school_section='PRIMARY', sub_section='UPPER')
    else:
        exams_qs = exams_qs.filter(school_section='JSS')
    available_exams = [
        {'id': str(ex.id), 'label': f"{ex.name} ({ex.term} {ex.year})",
         'name': ex.name, 'term': ex.term, 'year': ex.year}
        for ex in exams_qs.order_by('-year', '-term', 'name')
    ]

    view_context = {
        **ctx,
        'grade_name':       grade_name,
        'stream_name':      stream_name,
        'exam_label':       f"{exam.name} - {exam.term} {exam.year}",
        'selected_exam_id': str(exam_id),
        'view_mode':        'bulk',
        'show_mobile_shell': False,
        'show_header':      True,
        'show_control_panel': False,
        'is_async':         False,
        'available_grades': available_grades,
        'available_streams': available_streams,
        'available_exams':  available_exams,
        'is_admin_view':    is_admin_view,
        # Print-options flags - reserved for future use, passed through so
        # the dashboard checkboxes round-trip to the popup template cleanly.
        'show_fees':        show_fees,
        'show_qr':          show_qr,
        'show_header_flag': show_header,
    }
    # Cache the context for 5 minutes (smart invalidation via invalidate_report_forms_cache)
    if view_mode != 'print':
        cache.set(cache_key, view_context, timeout=300)
    # TEMPORARY (revert after printing): print_label overrides only the
    # displayed assessment banner; all data lookups use the raw DB exam name.
    _print_label = request.GET.get('print_label', '').strip()
    if _print_label:
        view_context['selected_assessment'] = _print_label
    # For view_mode=print, render the stripped print template directly so the
    # popup tab has zero base-template chrome - clean A4 print output.
    return render(request, target_template, view_context)
