"""
Profile and dashboard views for the Mainametrics student management system.

Provides teacher-facing and school admin dashboards with metrics,
missing-marks feeds, grade performance, and population statistics.
"""

import datetime

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Case, Count, IntegerField, Max, Q, When, Value
from django.db.models.functions import Cast, Substr
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.views.decorators.cache import never_cache

from .constants import LOWER_PRIMARY_GRADE_CHOICES, PRIMARY_GRADE_CHOICES, JSS_GRADE_CHOICES
from .helpers import (
    bump_report_cache_version,
    discard_media_file,
    exam_covers_class,
    exam_covers_grade,
    form_field_edited,
    get_class_teacher_scope,
    get_performance_level,
    get_published_contexts_for_user,
    get_teacher_for_user,
    latest_published_exam,
    polish_photo_upload,
    polish_signature_preview,
    polish_signature_upload,
    signature_raw_data_url,
    validate_signature_upload,
)
from ..security import get_request_school, get_request_school_section, school_admin_required, user_has_main_school_admin_override
from ..models import (
    Event,
    Exam,
    GradingConfig,
    Mark,
    MarkSubmission,
    School,
    Student,
    SubjectAssignment,
    Teacher,
    TermDate,
)


# ── Grade performance card helpers (shared by teacher & admin dashboards) ────

def _exam_name_rank(name):
    """Logical order within a term: End of Term > Mid Term > Opener."""
    n = (name or '').lower()
    if 'end of term' in n:
        return 3
    if 'mid term' in n:
        return 2
    if 'opener' in n:
        return 1
    return 0


def _term_number(term):
    try:
        return int(str(term).replace('Term', '').strip() or 0)
    except ValueError:
        return 0


def _section_for_grade(grade):
    """(school_section, sub_section) an Exam row must carry to cover a grade.

    Mirrors Exam's own scoping so a card can never resolve to a same-named
    exam row from another section.  ``sub_section`` is None for JSS, which
    matches the column's NULL.
    """
    if grade in ('Grade 1', 'Grade 2', 'Grade 3'):
        return 'PRIMARY', 'LOWER'
    if grade in ('Grade 4', 'Grade 5', 'Grade 6'):
        return 'PRIMARY', 'UPPER'
    return 'JSS', None


def _exam_sort_key(key):
    """Sort key placing the most recent exam first (year, term, name order)."""
    name, term, year = key
    return (-int(year or 0), -_term_number(term), -_exam_name_rank(name), name or '')


def _publish_rank(key, published_ts):
    """Sort key putting the exam the admin published LAST first.

    ``published_ts`` is a float timestamp (``MarkSubmission.published_at``) or
    None for rows published before that column existed.  Unknown times sort
    last and fall back to the academic order, so a legacy exam never loses
    its slot merely because nobody recorded when it went out.
    """
    if published_ts is None:
        return (1, 0.0) + _exam_sort_key(key)
    return (0, -float(published_ts)) + _exam_sort_key(key)


def _exam_rows_by_key(school, keys):
    """{exam_key: [Exam rows sorted by pk]} for a batch of keys — ONE query.

    Both card helpers below used to run one query per (key, grade) pair; the
    card loops call them for every grade with the same handful of keys, so the
    batched fetch turns ~27 queries into 1.  Rows keep pk order so the
    tie-breaks inside ``_exam_id_for`` see the same sequence the per-key
    query produced.
    """
    keys = [k for k in dict.fromkeys(keys) if k]
    if not school or not keys:
        return {}
    q = Q()
    for name, term, year in keys:
        q |= Q(name=name, term=term, year=year)
    rows_by_key = {}
    for exam in Exam.all_objects.filter(
        q, school=school, is_deleted=False,
    ).order_by('pk'):
        rows_by_key.setdefault((exam.name, exam.term, exam.year), []).append(exam)
    return rows_by_key


def _exam_covers_grade(school, key, grade, rows=None):
    """True when an Exam row for this key exists AND covers the grade.

    Published submissions can outlive the Exam row that scoped them, or name a
    class that row never covered.  A performance card must not surface such an
    exam — that is the same class-independence rule the mark-entry sheets and
    the Manage Exams list already enforce.

    ``rows`` accepts a pre-fetched batch from ``_exam_rows_by_key`` so the
    card loops don't re-query per grade; the section/class scope is then
    applied here in Python with identical semantics.
    """
    if not school or not grade or not key:
        return False
    if rows is None:
        name, term, year = key
        rows = Exam.all_objects.filter(
            school=school, name=name, term=term, year=year, is_deleted=False,
        )
    sec, sub = _section_for_grade(grade)
    for exam in rows:
        if exam.school_section != sec or exam.sub_section != sub:
            continue
        if not exam.classes or grade in exam.classes:
            return True
    return False


def _latest_exam_keys_by_grade(submission_qs, grades, school=None):
    """{grade: [most_recently_published_key, prev_key]} from PUBLISHED rows.

    key = (exam_name, term, year). Grades with nothing published get no entry.

    Keys are ordered by ``MarkSubmission.published_at`` — the exam the admin
    published LAST is what the card shows, not whichever name the academic
    calendar ranks newest (End of Term > Mid Term > Opener would otherwise
    keep a stale end-of-term assessment in front of a freshly published
    opener). Ties and rows published before the column existed fall back to
    the academic order.  When ``school`` is supplied, keys with no covering
    Exam row are dropped so an orphaned submission cannot put an out-of-scope
    exam on a card.
    """
    per_grade = {}
    rows = submission_qs.filter(status='published', class_name__in=grades) \
        .values('class_name', 'exam_name', 'term', 'year') \
        .annotate(latest_publish=Max('published_at'))
    for row in rows:
        key = (row['exam_name'], row['term'], row['year'])
        ts = row['latest_publish'].timestamp() if row['latest_publish'] else None
        per_grade.setdefault(row['class_name'], {})[key] = ts
    result = {
        g: [k for k, _ in sorted(
            key_ts.items(), key=lambda kv: _publish_rank(kv[0], kv[1]),
        )][:2]
        for g, key_ts in per_grade.items()
    }
    if school is None:
        return result
    covered = {}
    rows_by_key = _exam_rows_by_key(
        school, {k for keys in result.values() for k in keys},
    )
    for g, keys in result.items():
        kept = []
        for k in keys:
            ok = covered.get((g, k))
            if ok is None:
                ok = _exam_covers_grade(school, k, g, rows=rows_by_key.get(k, []))
                covered[(g, k)] = ok
            if ok:
                kept.append(k)
        result[g] = kept
    return result


def _latest_publish_ts(submission_qs, keys):
    """{key: newest published_at timestamp} across PUBLISHED submissions.

    Fuels the header tie-break and the 'newest published exam' KPI pick with
    the same publish clock the cards themselves are ordered by.
    """
    if not keys:
        return {}
    q = Q()
    for name, term, year in keys:
        q |= Q(exam_name=name, term=term, year=year)
    result = {}
    for row in submission_qs.filter(q, status='published').values(
        'exam_name', 'term', 'year',
    ).annotate(latest_publish=Max('published_at')):
        if row['latest_publish']:
            result[(row['exam_name'], row['term'], row['year'])] = \
                row['latest_publish'].timestamp()
    return result



def _published_tuples_by_exam(submission_qs, grades, exam_keys):
    """{exam_key: {(class, stream, subject_id)}} — exact published tuples."""
    tuples_by_exam = {k: set() for k in exam_keys}
    if not exam_keys:
        return tuples_by_exam
    q = Q()
    for name, term, year in exam_keys:
        q |= Q(exam_name=name, term=term, year=year)
    for sub in submission_qs.filter(q, status='published', class_name__in=grades):
        key = (sub.exam_name, sub.term, sub.year)
        if key in tuples_by_exam:
            tuples_by_exam[key].add((sub.class_name, sub.stream, sub.subject_id))
    return tuples_by_exam


def _published_stats(mark_qs, tuples_by_exam):
    """Exact published-tuple aggregates for every exam in ONE scoped fetch.

    Returns ``(stats, overall, by_stream)``:

    * ``stats``     - {(exam_key, grade): {mean_score, mean_points, student_count}}
    * ``overall``   - {exam_key: mean score over that exam's published marks}
    * ``by_stream`` - {exam_key: {(grade, stream): mean score}}

    Exact (class, stream, subject) membership only; absent marks and inactive
    students are excluded so the means describe the students actually counted.
    Grades whose students were re-streamed between exams (current stream no
    longer matches the published stream) fall back to matching the saved
    previous_stream inside ``stats`` — the retry the per-grade queries used to
    run, now without their SQL.

    Why the tuple match happens in Python: writing it as one OR branch per
    published (class, stream, subject) tuple handed Postgres 10kB+ of SQL and
    cost 100-170ms of *planning* per exam (79 tuples -> 230ms per query)
    before it read a single row. A cheap IN scope plus this exact match keeps
    identical results ~4x faster.
    """
    keys = [k for k, tuples in tuples_by_exam.items() if tuples]
    if not keys:
        return {}, {}, {}

    subjects = {sid for tuples in tuples_by_exam.values() for _, _, sid in tuples}
    exam_q = Q()
    for name, term, year in keys:
        exam_q |= Q(exam_type=name, term=term, year=year)

    rows = mark_qs.filter(
        exam_q,
        subject_id__in=subjects,
        is_absent=False,
        student__is_active=True,
    ).values_list(
        'exam_type', 'term', 'year', 'subject_id',
        'class_name', 'stream',
        'student__class_name', 'student__stream', 'student__previous_stream',
        'score', 'points', 'student_id',
    )

    exact, with_prev = {}, {}
    stream_scores, overall_scores = {}, {}
    for (ename, eterm, eyear, sid, snap_cls, snap_strm,
         cur_cls, cur_strm, pstrm, score, points, spk) in rows:
        key = (ename, eterm, eyear)
        tuples = tuples_by_exam.get(key)
        if not tuples:
            continue
        # The mark's own cohort snapshot survives promotion; fall back to the
        # learner's current class only for pre-backfill rows.
        cls = snap_cls or cur_cls
        strm = snap_strm or cur_strm
        matched = (cls, strm, sid) in tuples
        if matched:
            exact.setdefault((key, cls), []).append((score, points, spk))
            overall_scores.setdefault(key, []).append(score)
            stream_scores.setdefault((key, cls, strm), []).append(score)
        if matched or (cls, pstrm, sid) in tuples:
            with_prev.setdefault((key, cls), []).append((score, points, spk))

    def _stats(entries):
        scores = [s for s, _, _ in entries if s is not None]
        points_ = [p for _, p, _ in entries if p is not None]
        avg_score = sum(scores) / len(scores) if scores else None
        avg_points = sum(points_) / len(points_) if points_ else None
        return {
            'mean_score': round(avg_score or 0, 2),
            'mean_points': round(avg_points or 0, 4),
            'student_count': len({spk for _, _, spk in entries}),
        }

    stats = {k: _stats(v) for k, v in exact.items()}
    for k, entries in with_prev.items():
        if k not in stats:  # re-streamed grade: the previous_stream retry pass
            stats[k] = _stats(entries)

    overall = {key: sum(v) / len(v) for key, v in overall_scores.items()}
    by_stream = {}
    for (key, cls, strm), scores in stream_scores.items():
        by_stream.setdefault(key, {})[(cls, strm)] = sum(scores) / len(scores)
    return stats, overall, by_stream


def _stats_by_exam_and_grade(mark_qs, tuples_by_exam):
    """{(exam_key, grade): {mean_score, mean_points, student_count}}.

    Exact published tuples only; absent marks and inactive students excluded
    so the means describe the students actually counted. Grades whose students
    were re-streamed between exams (current stream no longer matches the
    published stream) fall back to matching saved previous_stream values.
    """
    stats, _overall, _by_stream = _published_stats(mark_qs, tuples_by_exam)
    return stats


def _mean_grade_for(avg_score, section_key, school):
    """Grade letter for a mean score using the school's configured GradingScale,
    falling back to the built-in default scale when no config resolves."""
    level = None
    if school is not None:
        try:
            level, _pts = get_performance_level(avg_score, section=section_key, school=school)
        except (KeyError, TypeError, ValueError):
            level = None
    # '-' / 'NO CONFIG' mean the resolver found no scale — fall through to the
    # built-in default scale instead of showing an unhelpful placeholder.
    if level and level not in ('NO CONFIG', '-'):
        return level
    # Same rule as get_subject_level_fast: band the mean ROUNDED to the
    # nearest whole mark (30.7 -> 31 -> AE1). The old unrounded comparison
    # banded fractional means differently from the configured-scale path
    # above, so one mean could print two levels depending on whether a
    # GradingAssignment resolved.
    _avg = round(avg_score or 0)
    for entry in GradingConfig.get_default_subject_scale(section_key):
        if entry['min_score'] <= _avg < entry['max_score'] + 1:
            return entry['level']
    return '\u2014'


def _exam_label_for(key):
    if not key:
        return ''
    name, term, year = key
    term_num = str(term).replace('Term', '').strip() or str(term)
    return f"{(name or '').upper()} - ({year} TERM {term_num})"


def _exam_id_for(school, key, grade=None, rows=None):
    """Exam row id for a key, resolved for one grade.

    Matching on name+term+year alone is not enough: three Exam rows can share
    one name across PRIMARY/LOWER, PRIMARY/UPPER and JSS inside the same term.
    Without ``grade`` the resolver returned whichever row sorted first, so the
    Grade 7 card linked at the PRIMARY/UPPER exam.  With ``grade`` the section
    and class scope are applied so "View Analysis" opens the row that really
    covers the card's grade.

    ``rows`` accepts a pre-fetched batch from ``_exam_rows_by_key`` (the card
    loops share one key per grade across ~9 grades); the scope filters are
    then applied in Python exactly as the SQL filters were.
    """
    if not key or not school:
        return None
    if rows is None:
        name, term, year = key
        rows = Exam.all_objects.filter(
            school=school, name=name, term=term, year=year, is_deleted=False,
        ).order_by('pk')
    if grade:
        sec, sub = _section_for_grade(grade)
        rows = [
            e for e in rows
            if e.school_section == sec and e.sub_section == sub
        ]

    best_id = None
    best_rank = None
    for exam in rows:
        if grade:
            if exam.classes and grade not in exam.classes:
                continue
            # 0 = the row names this grade explicitly; 1 = section-wide row.
            scope_rank = 0 if exam.classes else 1
        else:
            scope_rank = 0
        # Prefer the open row when a name is duplicated inside the section.
        status_rank = 0 if exam.status == 'active' else 1
        rank = (scope_rank, status_rank)
        if best_rank is None or rank < best_rank:
            best_id, best_rank = exam.pk, rank
    return best_id


def _delta_baseline_label(cur_key, prev_key):
    """Short 'vs …' caption naming the exam a delta is measured against.

    Deltas are per-grade, so one card may compare within a term while the next
    compares against last term.  Naming the baseline stops the arrows from
    looking comparable when they are not.
    """
    if not prev_key:
        return ''
    pname, pterm, pyear = prev_key
    cname, cterm, cyear = cur_key or (None, None, None)
    label = (pname or '').strip().title()
    if pterm == cterm and pyear == cyear:
        return f"vs {label}"
    return f"vs {label} {pyear} {pterm}".strip()


def _header_exam_key(grade_exam_keys, publish_ts=None):
    """Exam the section header should name: the one most grades are sitting on.

    Grades land on different exams whenever one exam was published later than
    another for only some of them.  The old behaviour named the globally newest
    exam, so one early-publishing grade dictated a header that contradicted
    every other card.  Ties break toward the exam the admin published most
    recently (academic order when no publish time is known).
    """
    current = [keys[0] for keys in grade_exam_keys.values() if keys]
    if not current:
        return None
    counts = {}
    for k in current:
        counts[k] = counts.get(k, 0) + 1
    top = max(counts.values())
    publish_ts = publish_ts or {}
    return min(
        (k for k, c in counts.items() if c == top),
        key=lambda k: _publish_rank(k, publish_ts.get(k)),
    )


def _academic_order(qs):
    """Queryset annotated and ordered newest-first: year, term, name rank.

    Name rank mirrors the capture flow: End of Term > Mid Term > Opener.
    """
    return qs.annotate(
        term_num=Cast(Substr("term", 6), output_field=IntegerField()),
        name_order=Case(
            When(name__icontains="end of term", then=Value(3)),
            When(name__icontains="mid term", then=Value(2)),
            When(name__icontains="opener", then=Value(1)),
            default=Value(0),
            output_field=IntegerField(),
        ),
    ).order_by("-year", "-term_num", "-name_order")


def resolve_current_exam(school, exam_qs):
    """The exam every dashboard surface should describe right now.

    Returns ``(exam_or_None, is_open)``:

    1. An exam still open (``status='active'``) always wins — that is what
       teachers are capturing marks against.
    2. Otherwise the exam whose results were PUBLISHED most recently
       (``latest_published_exam``), so a closed term never renders
       "Marks open / 0% captured / Not Started" over sheets that were in
       fact submitted and published.
    3. Otherwise the newest exam on file by academic order.

    ``is_open`` is True only for case 1, so the UI can say "Closed" instead
    of implying capture is still expected.
    """
    open_exam = _academic_order(exam_qs.filter(status="active")).first()
    if open_exam:
        return open_exam, True
    if school:
        published = latest_published_exam(school)
        if published:
            return published, False
    return _academic_order(exam_qs).first(), False



def _enrolled_by_class(school, grades):
    """{grade: active headcount} — the population a card's 'Students' shows."""
    if not school:
        return {}
    return {
        r['class_name']: r['cnt']
        for r in Student.all_objects.filter(
            school=school, is_active=True, class_name__in=grades,
        ).values('class_name').annotate(cnt=Count('id'))
    }


@login_required(login_url='login')
def profile_view(request):
    """
    User profile page with editable fields.
    Handles both Teacher and SchoolAdmin users.
    """
    user = request.user
    # Look the teacher up with the UNSCOPED manager. The default
    # Teacher.objects is tenant- AND section-scoped: teachers whose
    # school_section is 'BOTH' (the model default) or whose login section
    # doesn't exactly match their row's section are invisible to it, which
    # made profile/signature saves silently no-op for those accounts.
    # user is a OneToOne to Teacher, so this lookup is unambiguous and the
    # authenticated user is already the tenant boundary here.
    teacher = Teacher.all_objects.select_related('user').filter(user=user).first()

    if request.method == 'POST':
        is_ajax = request.headers.get('X-Requested-With') == 'XMLHttpRequest'
        sig_file = request.FILES.get('signature')
        want_delete_sig = request.POST.get('delete_signature') == '1'

        # ── Signature-only requests (the capture modal) ────────────────────
        # Touch ONLY teacher.signature. A signature edit must never run the
        # demographic save below — previously EVERY POST here executed
        # user.save() + a full teacher.save(), silently rewriting every
        # profile field (and crashing on None values) during a signature change.
        if is_ajax and (sig_file or want_delete_sig):
            if not teacher:
                return JsonResponse({
                    'ok': False,
                    'message': 'No teacher profile found for this account.',
                    'signature_url': '',
                })
            if sig_file:
                sig_error = validate_signature_upload(sig_file)
                if sig_error:
                    return JsonResponse({
                        'ok': False,
                        'message': sig_error,
                        'signature_url': teacher.signature.url if teacher.signature else '',
                    })
                signature_cleanup = teacher.signature.name if teacher.signature else None
                teacher.signature = polish_signature_upload(sig_file, teacher.pk)
                sig_message = 'Signature saved!'
            else:
                signature_cleanup = teacher.signature.name if teacher.signature else None
                teacher.signature = None
                sig_message = 'Signature removed.'
            try:
                teacher.save(update_fields=['signature'])
            except Exception:
                import logging
                logging.getLogger(__name__).exception(
                    "Signature save failed for teacher_id=%s", teacher.pk)
                teacher.refresh_from_db()
                return JsonResponse({
                    'ok': False,
                    'message': 'Could not save the signature image. Please try again.',
                    'signature_url': teacher.signature.url if teacher.signature else '',
                })
            if signature_cleanup and (
                not teacher.signature or teacher.signature.name != signature_cleanup
            ):
                discard_media_file(signature_cleanup)
            # Compiled PDF fragments embed the signature image, so a
            # save/delete must bump the report-cache version or cards would
            # keep printing the old signature until TTL expiry.
            bump_report_cache_version(teacher.school_id)
            return JsonResponse({
                'ok': True,
                'message': sig_message,
                'signature_url': teacher.signature.url if teacher.signature else '',
            })

        # ── Full profile form: write ONLY fields the user actually edited ──
        # __orig_* markers hold the values the form was rendered with;
        # untouched inputs (and stale pages) can never overwrite newer data.
        changed_user_fields = []
        if form_field_edited(request, 'first_name', user.first_name):
            user.first_name = (request.POST.get('first_name') or '').strip()
            changed_user_fields.append('first_name')
        if form_field_edited(request, 'surname', user.last_name):
            user.last_name = (request.POST.get('surname') or '').strip()
            changed_user_fields.append('last_name')
        if changed_user_fields:
            user.save(update_fields=changed_user_fields)

        changed_teacher_fields = []
        sig_feedback = False
        sig_message = None
        if teacher:
            if form_field_edited(request, 'other_names', teacher.other_names):
                teacher.other_names = (request.POST.get('other_names') or '').strip()
                changed_teacher_fields.append('other_names')
            # phone_number IS the login identity (phonenumber@schoolcode):
            # the auth backend resolves the Teacher row by this exact field.
            # Never accept it from the profile form — only admins change it
            # via Manage Faculty, which also syncs User.username.
            # personal_email: same empty-overwrite footgun — blank keeps old.
            personal_email = (request.POST.get('personal_email') or '').strip()
            if personal_email and form_field_edited(request, 'personal_email', teacher.email):
                teacher.email = personal_email
                changed_teacher_fields.append('email')
            if form_field_edited(request, 'gender', teacher.gender):
                teacher.gender = request.POST.get('gender') or ''
                changed_teacher_fields.append('gender')
            if form_field_edited(request, 'national_id', teacher.national_id):
                teacher.national_id = (request.POST.get('national_id') or '').strip()
                changed_teacher_fields.append('national_id')
            if form_field_edited(request, 'bio', teacher.bio):
                teacher.bio = (request.POST.get('bio') or '').strip()
                changed_teacher_fields.append('bio')

            # Staff photo: same three guarantees the signature path already
            # had — validated input, a normalised web-safe stored file, and
            # the replaced file removed from storage (no orphan pile-up).
            photo_cleanup = None
            photo_file = request.FILES.get('profile_picture')
            if photo_file:
                photo_error = validate_signature_upload(
                    photo_file, label='Profile photo',
                    hint='choose a smaller JPG or PNG photo instead')
                if photo_error:
                    sig_message = photo_error
                    messages.error(request, photo_error)
                    sig_feedback = True
                else:
                    photo_cleanup = (teacher.profile_picture.name
                                     if teacher.profile_picture else None)
                    teacher.profile_picture = polish_photo_upload(
                        photo_file, prefix=f'teacher_{teacher.pk or "x"}_photo')
                    changed_teacher_fields.append('profile_picture')
            elif request.POST.get('delete_profile_picture') == '1':
                photo_cleanup = (teacher.profile_picture.name
                                 if teacher.profile_picture else None)
                teacher.profile_picture = None
                changed_teacher_fields.append('profile_picture')

            # ── Signature on the full-form path (the capture modal uses the
            # AJAX branch above; kept here so no upload path can be lost). ──
            signature_cleanup = None
            sig_message = None
            if sig_file:
                sig_error = validate_signature_upload(sig_file)
                if sig_error:
                    sig_message = sig_error
                    messages.error(request, sig_error)
                    sig_feedback = True
                else:
                    signature_cleanup = teacher.signature.name if teacher.signature else None
                    teacher.signature = polish_signature_upload(sig_file, teacher.pk)
                    changed_teacher_fields.append('signature')
                    sig_message = 'Signature saved!'
            elif want_delete_sig:
                signature_cleanup = teacher.signature.name if teacher.signature else None
                teacher.signature = None
                changed_teacher_fields.append('signature')
                sig_message = 'Signature removed.'

            if changed_teacher_fields:
                teacher.save(update_fields=changed_teacher_fields)
            if signature_cleanup and (
                not teacher.signature or teacher.signature.name != signature_cleanup
            ):
                discard_media_file(signature_cleanup)
            if photo_cleanup and (
                not teacher.profile_picture
                or teacher.profile_picture.name != photo_cleanup
            ):
                discard_media_file(photo_cleanup)
            if sig_file or want_delete_sig:
                # bump_report_cache_version never raises.
                bump_report_cache_version(teacher.school_id)

        profile_changed = bool(changed_user_fields or changed_teacher_fields)
        # Skip the generic success when a signature error/warning was queued —
        # showing both "invalid file" and "Profile updated" is contradictory.
        if not sig_feedback:
            if profile_changed:
                messages.success(request, 'Profile updated successfully.')
            else:
                messages.success(request, 'No changes to save.')

        # AJAX requests get JSON instead of a redirect (the capture modal
        # updates the preview in place with the SERVER-cleaned URL).
        if is_ajax:
            return JsonResponse({
                'ok': not sig_feedback,
                'message': sig_message or ('Profile updated successfully.' if not sig_feedback else 'Could not save.'),
                'signature_url': (teacher.signature.url if teacher and teacher.signature else ''),
            })
        return redirect('home_alt')

    assignments = SubjectAssignment.objects.none()
    submissions = MarkSubmission.objects.none()
    class_scope = None
    assignment_count = 0
    submitted_count = 0
    returned_count = 0
    published_count = 0

    if teacher:
        assignments = SubjectAssignment.objects.filter(teacher_profile=teacher, is_active=True).order_by(
            'class_name', 'stream', 'subject__code'
        )
        section = get_request_school_section(request)
        if section == 'LOWER_PRIMARY':
            assignments = assignments.filter(school_section='PRIMARY', sub_section='LOWER')
        elif section == 'PRIMARY':
            assignments = assignments.filter(school_section='PRIMARY', sub_section='UPPER')
        elif section == 'JSS':
            assignments = assignments.filter(school_section='JSS')
        submissions = MarkSubmission.objects.filter(teacher=teacher)
        if section == 'LOWER_PRIMARY':
            submissions = submissions.filter(school_section='PRIMARY', sub_section='LOWER')
        elif section == 'PRIMARY':
            submissions = submissions.filter(school_section='PRIMARY', sub_section='UPPER')
        elif section == 'JSS':
            submissions = submissions.filter(school_section='JSS')
        class_scope = get_class_teacher_scope(teacher)
        assignment_count = assignments.count()
        submitted_count = submissions.filter(status__in=['submitted', 'approved', 'published']).count()
        returned_count = submissions.filter(status='returned').count()
        published_count = submissions.filter(status='published').count()

    return render(request, 'students/profile.html', {
        'user': user,
        'teacher': teacher,
        'assignments': assignments,
        'assignment_count': assignment_count,
        'submitted_count': submitted_count,
        'returned_count': returned_count,
        'published_count': published_count,
        'class_teacher_scope': class_scope,
    })


@login_required(login_url='login')
def signature_preview(request):
    """AJAX endpoint: run the premium clean on an uploaded signature and
    return the result as a data URL, WITHOUT saving anything. Lets the
    capture modal show the user exactly what will land on the report card
    (transparent, cropped, denoised) before they commit to saving it.

    Response also carries `raw` — a SERVER-decoded PNG of the original —
    so the compare/fallback previews render even when the browser cannot
    decode the uploaded bytes (HEIC phone photos renamed .jpg). Failure
    ladder mirrors the save path: if the premium clean fails but the file
    decodes, returns the raw render with `uncleaned: true` (the save path
    re-encodes to PNG either way); only an undecodable file returns an
    error — with exact text plus a pointer to the Draw option."""
    if request.method != 'POST':
        return JsonResponse({'ok': False, 'error': 'POST required.'}, status=405)
    sig_file = request.FILES.get('signature')
    error = validate_signature_upload(sig_file)
    if error:
        return JsonResponse({'ok': False, 'error': error}, status=400)
    raw_url = ''
    try:
        raw_url = signature_raw_data_url(sig_file)
    except Exception:
        raw_url = ''
    try:
        data_url, width, height = polish_signature_preview(sig_file)
        return JsonResponse({
            'ok': True,
            'image': data_url,
            'raw': raw_url,
            'width': width,
            'height': height,
        })
    except Exception:
        if raw_url:
            # Clean failed but the image decoded — show it, never block.
            return JsonResponse({
                'ok': True,
                'image': raw_url,
                'raw': raw_url,
                'width': 0,
                'height': 0,
                'uncleaned': True,
            })
        return JsonResponse({
            'ok': False,
            'error': "This image couldn't be read. Try a JPG or PNG photo "
                     "of the signature — or draw it instead (always works).",
        }, status=422)


@login_required(login_url='login')
@school_admin_required
def school_settings(request):
    """School admin: edit school profile (name, logo, contact, etc.)."""
    school = get_request_school(request)
    if not school:
        messages.error(request, "No school found.")
        return redirect('school_admin_dashboard')

    if request.method == 'POST':
        school.name = request.POST.get('name', school.name).strip()
        school.short_name = request.POST.get('short_name', school.short_name or '').strip()
        school.phone_number = request.POST.get('phone_number', school.phone_number or '').strip()
        school.email = request.POST.get('email', school.email or '').strip()
        school.address = request.POST.get('address', school.address or '').strip()
        school.gender_type = request.POST.get('gender_type', school.gender_type)
        school.boarding_status = request.POST.get('boarding_status', school.boarding_status)
        school.motto = request.POST.get('motto', school.motto or '').strip()
        school.vision = request.POST.get('vision', school.vision or '').strip()
        school.mission = request.POST.get('mission', school.mission or '').strip()

        # Printed under the principal's signature on every report card.
        school.headteacher_name = (
            request.POST.get('headteacher_name') or '').strip() or None

        # Logo: validated, normalised and the replaced file removed — this
        # path used to store whatever arrived, at whatever size, forever.
        logo_error = None
        logo_cleanup = None
        logo_file = request.FILES.get('logo')
        if logo_file:
            logo_error = validate_signature_upload(
                logo_file, label='School logo',
                hint='choose a smaller JPG or PNG file instead')
            if logo_error:
                messages.error(request, logo_error)
            else:
                logo_cleanup = (school.logo.name if school.logo else None)
                school.logo = polish_photo_upload(logo_file, prefix='school_logo')

        school.save()
        if logo_cleanup and (not school.logo or school.logo.name != logo_cleanup):
            discard_media_file(logo_cleanup)
        if logo_error:
            messages.warning(request, 'School profile updated. The logo was not changed.')
        else:
            messages.success(request, "School profile updated successfully.")
        return redirect('school_settings')

    return render(request, 'students/school_settings.html', {
        'school': school,
        'gender_type_choices': School.GENDER_TYPE_CHOICES,
        'boarding_status_choices': School.BOARDING_STATUS_CHOICES,
    })


@login_required(login_url='login')
@school_admin_required
def term_dates(request):
    """School admin: manage term dates (CRUD)."""
    school = get_request_school(request)
    if not school:
        messages.error(request, "No school found.")
        return redirect('school_admin_dashboard')

    from ..models import TermDate
    from datetime import date

    if request.method == 'POST':
        action = request.POST.get('action')

        if action == 'delete':
            delete_id = request.POST.get('delete_id')
            if delete_id:
                TermDate.objects.filter(id=delete_id, school=school).delete()
                messages.success(request, "Term date deleted successfully.")
            return redirect('term_dates')

        term_id = request.POST.get('term_id')
        academic_year = request.POST.get('academic_year', '').strip()
        term_name = request.POST.get('term', '').strip()
        start_date = request.POST.get('start_date', '').strip()
        end_date = request.POST.get('end_date', '').strip()
        week_starts_on = request.POST.get('week_starts_on') or 'Monday'

        if not all([academic_year, term_name, start_date, end_date]):
            messages.error(request, "All fields are required.")
            return redirect('term_dates')

        try:
            academic_year = int(academic_year)
            start_dt = date.fromisoformat(start_date)
            end_dt = date.fromisoformat(end_date)
        except (ValueError, TypeError):
            messages.error(request, "Invalid date or year format.")
            return redirect('term_dates')

        if end_dt <= start_dt:
            messages.error(request, "End date must be after start date.")
            return redirect('term_dates')

        if term_id:
            td = TermDate.objects.filter(id=term_id, school=school).first()
            if td:
                td.academic_year = academic_year
                td.term = term_name
                td.start_date = start_dt
                td.end_date = end_dt
                td.week_starts_on = week_starts_on
                td.save()
                messages.success(request, "Term date updated successfully.")
        else:
            if TermDate.objects.filter(school=school, academic_year=academic_year, term=term_name).exists():
                messages.error(request, f"{term_name} for {academic_year} already exists.")
                return redirect('term_dates')
            TermDate.objects.create(
                school=school,
                academic_year=academic_year,
                term=term_name,
                start_date=start_dt,
                end_date=end_dt,
                week_starts_on=week_starts_on,
            )
            messages.success(request, "Term date created successfully.")

        return redirect('term_dates')

    term_dates_qs = TermDate.objects.filter(school=school).order_by('-academic_year', 'term')
    current_year = date.today().year
    year_choices = list(range(current_year - 2, current_year + 3))

    return render(request, 'students/term_dates.html', {
        'term_dates': term_dates_qs,
        'year_choices': year_choices,
    })


@login_required(login_url='login')
def dashboard(request):
    """Teacher-facing summary dashboard."""
    school = get_request_school(request)
    teacher = get_teacher_for_user(request.user)
    if user_has_main_school_admin_override(request.user):
        return redirect('school_admin_dashboard')

    assignments_qs = SubjectAssignment.objects.filter(school=school, teacher_profile=teacher, is_active=True).order_by(
        'class_name', 'stream', 'subject__code'
    ) if teacher and school else SubjectAssignment.objects.none()
    # Exam.classes scoping: only exams covering one of the teacher's classes
    # belong on this dashboard (empty classes list = section-wide exam).
    _teacher_classes = set(
        assignments_qs.values_list('class_name', flat=True)
    ) if teacher and school else set()
    # ALL exams the teacher could sit (any status), newest-first — the
    # fallback reference used when nothing is open right now.
    exam_scope_qs = _academic_order(
        Exam.objects.filter(school=school, is_deleted=False)
    ) if school else Exam.objects.none()
    if _teacher_classes:
        _exam_class_q = Q(classes=[])
        for _cn in _teacher_classes:
            _exam_class_q |= Q(classes__contains=[_cn])
        exam_scope_qs = exam_scope_qs.filter(_exam_class_q)
    active_exams = exam_scope_qs.filter(status='active')
    submissions = MarkSubmission.objects.filter(school=school, teacher=teacher).select_related('subject') if teacher and school else MarkSubmission.objects.none()
    section = get_request_school_section(request)
    if section == 'LOWER_PRIMARY':
        submissions = submissions.filter(school_section='PRIMARY', sub_section='LOWER')
    elif section == 'PRIMARY':
        submissions = submissions.filter(school_section='PRIMARY', sub_section='UPPER')
    elif section == 'JSS':
        submissions = submissions.filter(school_section='JSS')
    class_scope = get_class_teacher_scope(teacher)

    # Count only openable (assignment × exam) pairs — an exam scoped to
    # Grade 7+8 must not count the teacher's Grade 9 assignments.
    _classes_per_assignment = list(assignments_qs.values_list('class_name', flat=True))
    _active_exams_list = list(active_exams)
    _scoped_exams_list = list(exam_scope_qs)
    active_sheet_count = sum(
        1
        for _ex in _active_exams_list
        for _cn in _classes_per_assignment
        if exam_covers_class(_ex, _cn)
    )
    # Status KPIs are STATE counts.  The old "Submitted" summed
    # submitted+approved+published and labelled that total "Awaiting admin
    # review" — overstating the queue by every already-published sheet.
    submitted_count = submissions.filter(status='submitted').count()
    approved_count = submissions.filter(status='approved').count()
    returned_count = submissions.filter(status='returned').count()
    published_count = submissions.filter(status='published').count()
    # Latest movement first (publish/review time, else submission time):
    # ordering by submitted_at alone pushed recently-reviewed sheets down.
    recent_submissions = sorted(
        list(submissions.order_by('-submitted_at')[:200]),
        key=lambda s: s.published_at or s.reviewed_at or s.submitted_at,
        reverse=True,
    )[:6]

    # One row per class/stream, newest exam first — the helper returns every
    # exam a class ever sat, so a raw [:4] could show the same class twice
    # while a newer result for another class sat below the cut.
    _pub_ts = {
        (r['class_name'], r['stream'], r['exam_name'], r['term'], r['year']):
            r['ts'].timestamp()
        for r in (
            MarkSubmission.all_objects.filter(
                school=school, status='published', published_at__isnull=False,
            ).values('class_name', 'stream', 'exam_name', 'term', 'year')
            .annotate(ts=Max('published_at'))
            if school else []
        )
    }
    _all_contexts = sorted(
        get_published_contexts_for_user(request.user),
        key=lambda c: (
            -c['year'],
            -_term_number(c['term']),
            -_pub_ts.get((c['class_name'], c['stream'], c['exam_name'],
                          c['term'], c['year']), 0.0),
            c['class_name'],
            c['stream'],
        ),
    )
    _seen_ctx = set()
    published_contexts = []
    for _ctx in _all_contexts:
        _ck = (_ctx['class_name'], _ctx['stream'])
        if _ck not in _seen_ctx:
            _seen_ctx.add(_ck)
            published_contexts.append(_ctx)

    assignments = list(assignments_qs[:6])

    # --- Mark-entry progress, per class reference exam -----------------------
    # With every exam closed, the old "first ACTIVE exam" rule made every row
    # render "— Not covered" even though the class had entered (and admin had
    # published) its marks.  Each class now measures against:
    #   1) an OPEN exam covering it, else
    #   2) the exam published most recently for it, else
    #   3) the newest exam on file covering it.
    _student_count_map = {
        (s['class_name'], s['stream']): s['cnt']
        for s in (
            Student.all_objects.filter(school=school, is_active=True)
            .values('class_name', 'stream')
            .annotate(cnt=Count('id'))
            if school else []
        )
    }

    def _ref_exam_for(class_name):
        for _ex in _active_exams_list:
            if exam_covers_class(_ex, class_name):
                return _ex, True
        if school:
            _pub = latest_published_exam(school, class_name)
            if _pub is not None and exam_covers_class(_pub, class_name):
                return _pub, False
        for _ex in _scoped_exams_list:
            if exam_covers_class(_ex, class_name):
                return _ex, False
        return None, False

    _ref_cache = {}
    _marks_by_ref = {}
    for _assignment in assignments:
        if _assignment.class_name in _ref_cache:
            _ref, _open = _ref_cache[_assignment.class_name]
        else:
            _ref, _open = _ref_exam_for(_assignment.class_name)
            _ref_cache[_assignment.class_name] = (_ref, _open)
        _assignment.ref_exam = _ref
        _assignment.ref_is_open = _open
        # One Mark query per distinct reference exam (usually one).
        if _ref is not None and _ref.pk not in _marks_by_ref:
            _mf = dict(
                school=school,
                student__is_active=True,
                exam_type=_ref.name, term=_ref.term, year=_ref.year,
                subject__in=[a.subject_id for a in assignments],
            )
            if section == 'LOWER_PRIMARY':
                _mf['school_section'] = 'PRIMARY'
                _mf['sub_section'] = 'LOWER'
            elif section == 'PRIMARY':
                _mf['school_section'] = 'PRIMARY'
                _mf['sub_section'] = 'UPPER'
            elif section == 'JSS':
                _mf['school_section'] = 'JSS'
            _entries = (
                Mark.objects.filter(**_mf)
                .values('subject_id', 'class_name', 'stream')
                .annotate(student_count=Count('student_id', distinct=True))
            )
            _mmap = {}
            for _e in _entries:
                _mmap[(_e['subject_id'], _e['class_name'],
                       _e['stream'])] = _e['student_count']
            _marks_by_ref[_ref.pk] = _mmap

        if _ref is None:
            _assignment.marks_entered = 0
            _assignment.total_students = 0
            _assignment.progress_pct = 0
            _assignment.ref_note = 'No exam on file'
            continue
        _mmap = _marks_by_ref[_ref.pk]
        _entered = _mmap.get(
            (_assignment.subject_id, _assignment.class_name, _assignment.stream), 0,
        )
        _total = _student_count_map.get((_assignment.class_name, _assignment.stream), 0)
        _assignment.marks_entered = _entered
        _assignment.total_students = _total
        # Clamp: mark rows can outlive an inactive student's roster entry.
        _assignment.progress_pct = (
            min(round((_entered / _total) * 100), 100) if _total else 0
        )
        _assignment.ref_note = (
            '' if _open else f'Latest published: {_ref.name} {_ref.term} {_ref.year}'
        )

    # Sub-label under "Mark Entry": only warn about open sheets while an
    # exam is genuinely open.
    if active_sheet_count:
        mark_entry_label = (
            f'{active_sheet_count} sheet{"s" if active_sheet_count != 1 else ""} open'
        )
    elif _active_exams_list:
        mark_entry_label = 'All sheets captured'
    else:
        mark_entry_label = 'No open exam'

    # --- Term dates for calendar ---
    # Newest term first so the calendar list leads with the current term.
    term_dates_qs = TermDate.objects.filter(school=school).order_by('-start_date') if school else TermDate.objects.none()
    term_events = []
    for td in term_dates_qs:
        term_events.append({
            'term': td.term,
            'year': td.academic_year,
            'start': td.start_date.isoformat(),
            'end': td.end_date.isoformat(),
        })

    # --- School events for calendar ---
    school_events_qs = Event.objects.filter(school=school).order_by('event_date', 'time') if school else Event.objects.none()
    school_events = []
    for ev in school_events_qs:
        school_events.append({
            'id': ev.id,
            'name': ev.name,
            'date_mode': ev.date_mode,
            'start': ev.event_date.isoformat(),
            'end': ev.end_date.isoformat() if ev.end_date else ev.event_date.isoformat(),
            'time': ev.time.strftime('%H:%M') if ev.time else '',
            'participants': ev.participants,
        })

    # --- Section-scoped grade choices ---
    if section == 'JSS':
        section_grades = JSS_GRADE_CHOICES
    elif section == 'PRIMARY':
        section_grades = PRIMARY_GRADE_CHOICES
    elif section == 'LOWER_PRIMARY':
        section_grades = LOWER_PRIMARY_GRADE_CHOICES
    else:
        section_grades = LOWER_PRIMARY_GRADE_CHOICES + PRIMARY_GRADE_CHOICES + JSS_GRADE_CHOICES

    # --- Grade performance cards (section-scoped) ---
    SECTION_COLORS = {
        'LOWER_PRIMARY': {'accent': '#B45309', 'bg': '#FFFBEB', 'border': '#fde68a', 'text': '#92400e'},
        'PRIMARY':       {'accent': '#00674F', 'bg': '#ECFDF5', 'border': '#a7f3d0', 'text': '#065f46'},
        'JSS':           {'accent': '#305CDE', 'bg': '#EFF6FF', 'border': '#bfdbfe', 'text': '#1e40af'},
    }

    def _section_key_for_grade(g):
        if g in LOWER_PRIMARY_GRADE_CHOICES:
            return 'LOWER_PRIMARY'
        if g in PRIMARY_GRADE_CHOICES:
            return 'PRIMARY'
        return 'JSS'

    submission_qs = MarkSubmission.all_objects.filter(school=school) if school else MarkSubmission.objects.none()
    mark_qs = Mark.all_objects.filter(school=school) if school else Mark.objects.none()

    # Per-grade latest two exams — ordered by when the admin PUBLISHED them,
    # from PUBLISHED submissions only, and only where an Exam row covers the
    # grade.
    grade_exam_keys = _latest_exam_keys_by_grade(submission_qs, section_grades, school)
    needed_keys = sorted(
        {k for keys in grade_exam_keys.values() for k in keys}, key=_exam_sort_key,
    )
    tuples_by_exam = _published_tuples_by_exam(submission_qs, section_grades, needed_keys)
    stats_by_key = _stats_by_exam_and_grade(mark_qs, tuples_by_exam)
    # Header names the exam most cards show, not whichever grade published last.
    current_keys = [keys[0] for keys in grade_exam_keys.values() if keys]
    exam_label = _exam_label_for(_header_exam_key(
        grade_exam_keys, _latest_publish_ts(submission_qs, current_keys),
    ))
    enrolled_by_class = _enrolled_by_class(school, section_grades)

    grade_performance_cards = []
    if exam_label:
        exam_rows = _exam_rows_by_key(
            school, [keys[0] for keys in grade_exam_keys.values() if keys],
        )
        for g in section_grades:
            sk = _section_key_for_grade(g)
            colors = SECTION_COLORS[sk]
            keys = grade_exam_keys.get(g) or []
            cur_key = keys[0] if keys else None
            prev_key = keys[1] if len(keys) > 1 else None
            cur = stats_by_key.get((cur_key, g), {}) if cur_key else {}
            prev = stats_by_key.get((prev_key, g), {}) if prev_key else {}
            mean_score = cur.get('mean_score', 0)
            mean_points = cur.get('mean_points', 0)
            student_count = cur.get('student_count', 0)
            mean_grade = _mean_grade_for(mean_score, sk, school) if student_count else '\u2014'
            score_dev = round(mean_score - prev.get('mean_score', mean_score), 2) if (prev and student_count) else None
            points_dev = round(mean_points - prev.get('mean_points', mean_points), 2) if (prev and student_count) else None
            grade_performance_cards.append({
                'label': g,
                'section_key': sk,
                'accent': colors['accent'],
                'bg': colors['bg'],
                'border': colors['border'],
                'text': colors['text'],
                'mean_score': mean_score,
                'mean_points': mean_points,
                'mean_grade': mean_grade,
                'student_count': student_count,
                'enrolled_count': enrolled_by_class.get(g, 0),
                # Students with no published mark for this exam.  Reconciles
                # the headcount with the mean's denominator (enrolled = sat +
                # absent) — counting "any absent subject" instead would not.
                'absent_count': max(enrolled_by_class.get(g, 0) - student_count, 0) if student_count else 0,
                'score_dev': score_dev,
                'points_dev': points_dev,
                'dev_baseline': _delta_baseline_label(cur_key, prev_key),
                'exam_label': _exam_label_for(cur_key),
                'exam_id': _exam_id_for(
                    school, cur_key, g,
                    rows=exam_rows.get(cur_key, []) if cur_key else None,
                ) if cur_key else None,
            })

    return render(request, 'students/dashboard.html', {
        'teacher': teacher,
        'assignments': assignments,
        'assignment_count': assignments_qs.count(),
        'active_exam_count': active_exams.count(),
        'active_sheet_count': active_sheet_count,
        'submitted_count': submitted_count,
        'approved_count': approved_count,
        'returned_count': returned_count,
        'published_count': published_count,
        'mark_entry_label': mark_entry_label,
        'recent_submissions': recent_submissions,
        'published_contexts': published_contexts[:4],
        'class_teacher_scope': class_scope,
        'current_year': datetime.date.today().year,
        'section': section,
        'term_events':          term_events,
        'school_events':        school_events,
        'grade_performance_cards': grade_performance_cards,
        'exam_label': exam_label,
    })


@login_required(login_url='login')
@school_admin_required
@never_cache
def school_admin_dashboard(request):
    """
    Executive metric panel for the School ICT Admin.
    Shows population stats, missing-marks feed, grade performance, and best stream.
    Admin sees ALL data across all sections — no section filtering.
    """
    current_year = datetime.date.today().year

    school = get_request_school(request)
    if not school:
        messages.error(request, "School context is required.")
        return redirect('welcome_page')

    # Admin sees all grades (no section filtering)
    grade_choices = LOWER_PRIMARY_GRADE_CHOICES + PRIMARY_GRADE_CHOICES + ['Grade 7', 'Grade 8', 'Grade 9']

    # Unfiltered querysets — admin sees everything
    student_qs = Student.all_objects.filter(school=school, is_active=True)
    teacher_qs = Teacher.all_objects.filter(school=school)
    exam_qs = Exam.all_objects.filter(school=school, is_deleted=False)
    assignment_qs = SubjectAssignment.all_objects.filter(school=school, is_active=True)
    submission_qs = MarkSubmission.all_objects.filter(school=school)
    mark_qs = Mark.all_objects.filter(school=school)

    # The exam this dashboard describes: an OPEN exam first, else the exam
    # published most recently, else the newest exam on file.  (Relying on
    # status='active' alone made the whole page claim "Marks open / 0%
    # captured / Not Started" once the term closed and every exam flipped
    # to 'closed' — even for sheets that were submitted and published.)
    current_exam, exam_is_open = resolve_current_exam(school, exam_qs)

    # --- Headline counts ---
    # Students KPI counts the SAME population as the gender split and the
    # class distribution (active learners), so the three can never disagree.
    total_students = student_qs.count()
    total_teachers = teacher_qs.count()
    total_exams    = exam_qs.count()
    distinct_terms = exam_qs.values('term', 'year').distinct().count()
    # Sheets sitting in 'submitted' = waiting on an admin review/publish.
    awaiting_review_count = submission_qs.filter(status='submitted').count()

    # --- Class/stream population breakdown ---
    distribution = (
        student_qs
        .values('class_name', 'stream')
        .annotate(student_count=Count('id'))
    )
    class_stats = {g: {'streams': {}, 'total': 0} for g in grade_choices}
    for item in distribution:
        cls, strm, cnt = item['class_name'], item['stream'], item['student_count']
        if cls in class_stats:
            class_stats[cls]['streams'][strm] = cnt
            class_stats[cls]['total'] += cnt

    # --- Current-exam submissions, batch-fetched in ONE query ---
    submission_map = {}
    if current_exam:
        active_submissions = submission_qs.filter(
            exam_name=current_exam.name,
            term=current_exam.term,
            year=current_exam.year,
        ).select_related('teacher__user', 'subject')
        for sub in active_submissions:
            key = (sub.teacher_id, sub.subject_id, sub.class_name, sub.stream)
            submission_map[key] = sub

    # --- Missing marks tracer ---
    # Only assignments this exam genuinely covers count towards completion:
    # a Grade 7+8 exam must not paint every Primary allocation "Not Started".
    all_assignments = list(
        assignment_qs.select_related('teacher_profile__user', 'subject')
    )
    _cover_cache = {}

    def _exam_covers(grade):
        if grade not in _cover_cache:
            _cover_cache[grade] = bool(current_exam) and exam_covers_grade(
                school, current_exam, grade,
            )
        return _cover_cache[grade]

    scoped_assignments = (
        [a for a in all_assignments if _exam_covers(a.class_name)]
        if current_exam else []
    )

    missing_entries_feed = []
    for assignment in scoped_assignments:
        sub_key = (assignment.teacher_profile_id, assignment.subject_id, assignment.class_name, assignment.stream)
        submission = submission_map.get(sub_key)

        if not submission or submission.status in ["returned"]:
            tp = assignment.teacher_profile
            if not tp:
                continue
            missing_entries_feed.append({
                'teacher_name': tp.get_full_title(),
                'subject_name': assignment.subject.name if assignment.subject else '—',
                'target_class': f"{assignment.class_name} {assignment.stream}",
                'phone':        tp.phone_number,
                'status':       submission.get_status_display() if submission else "Not Started",
            })

    total_assignments    = len(scoped_assignments)
    missing_entries_count = len(missing_entries_feed)
    completed_assignments = max(total_assignments - missing_entries_count, 0)
    completion_rate = round((completed_assignments / total_assignments) * 100) if total_assignments else 0

    # --- Grade performance cards (real data from latest published exam) ---
    # Section-aware accent colors (canonical system colors)
    SECTION_COLORS = {
        'LOWER_PRIMARY': {'accent': '#B45309', 'bg': '#FFFBEB', 'border': '#fde68a', 'text': '#92400e'},
        'PRIMARY':       {'accent': '#00674F', 'bg': '#ECFDF5', 'border': '#a7f3d0', 'text': '#065f46'},
        'JSS':           {'accent': '#305CDE', 'bg': '#EFF6FF', 'border': '#bfdbfe', 'text': '#1e40af'},
    }

    def _section_key_for_grade(g):
        if g in ('Grade 1', 'Grade 2', 'Grade 3'):
            return 'LOWER_PRIMARY'
        if g in ('Grade 4', 'Grade 5', 'Grade 6'):
            return 'PRIMARY'
        return 'JSS'

    # Per-grade latest two exams — ordered by when the admin PUBLISHED them,
    # from PUBLISHED submissions only, and only where an Exam row covers the
    # grade.
    grade_exam_keys = _latest_exam_keys_by_grade(submission_qs, grade_choices, school)
    needed_keys = sorted(
        {k for keys in grade_exam_keys.values() for k in keys}, key=_exam_sort_key,
    )
    tuples_by_exam = _published_tuples_by_exam(submission_qs, grade_choices, needed_keys)
    # One fetch feeds the grade cards AND the overall/best-stream KPIs below.
    stats_by_key, overall_by_key, stream_by_key = _published_stats(
        mark_qs, tuples_by_exam,
    )
    current_keys = [keys[0] for keys in grade_exam_keys.values() if keys]
    publish_ts = _latest_publish_ts(submission_qs, current_keys)
    # Overall KPIs track the exam the admin published last — the same clock
    # that orders the cards, rather than the academic calendar's name rank.
    newest_key = min(
        current_keys,
        key=lambda k: _publish_rank(k, publish_ts.get(k)),
        default=None,
    )
    # Header names the exam most cards show.  Naming the globally newest exam
    # let a single early-publishing grade label the whole section with an exam
    # that 8 of the 9 cards were not showing.
    exam_label = _exam_label_for(_header_exam_key(grade_exam_keys, publish_ts))
    enrolled_by_class = _enrolled_by_class(school, grade_choices)

    # Build performance cards list
    grade_performance_cards = []
    if newest_key:
        exam_rows = _exam_rows_by_key(
            school, [keys[0] for keys in grade_exam_keys.values() if keys],
        )
        for g in grade_choices:
            sk = _section_key_for_grade(g)
            colors = SECTION_COLORS[sk]
            keys = grade_exam_keys.get(g) or []
            cur_key = keys[0] if keys else None
            prev_key = keys[1] if len(keys) > 1 else None
            cur = stats_by_key.get((cur_key, g), {}) if cur_key else {}
            prev = stats_by_key.get((prev_key, g), {}) if prev_key else {}

            mean_score = cur.get('mean_score', 0)
            mean_points = cur.get('mean_points', 0)
            student_count = cur.get('student_count', 0)
            mean_grade = _mean_grade_for(mean_score, sk, school) if student_count else '—'

            # Deviation from the grade's previous exam (hidden without current data)
            score_dev = round(mean_score - prev.get('mean_score', mean_score), 2) if (prev and student_count) else None
            points_dev = round(mean_points - prev.get('mean_points', mean_points), 2) if (prev and student_count) else None

            grade_performance_cards.append({
                'label': g,
                'section_key': sk,
                'accent': colors['accent'],
                'bg': colors['bg'],
                'border': colors['border'],
                'text': colors['text'],
                'mean_score': mean_score,
                'mean_points': mean_points,
                'mean_grade': mean_grade,
                'student_count': student_count,
                'enrolled_count': enrolled_by_class.get(g, 0),
                # Students with no published mark for this exam.  Reconciles
                # the headcount with the mean's denominator (enrolled = sat +
                # absent) — counting "any absent subject" instead would not.
                'absent_count': max(enrolled_by_class.get(g, 0) - student_count, 0) if student_count else 0,
                'score_dev': score_dev,
                'points_dev': points_dev,
                'dev_baseline': _delta_baseline_label(cur_key, prev_key),
                'exam_label': _exam_label_for(cur_key),
                'exam_id': _exam_id_for(
                    school, cur_key, g,
                    rows=exam_rows.get(cur_key, []) if cur_key else None,
                ) if cur_key else None,
            })

    overall_average = 0
    best_stream_data = None

    # Overall KPIs for the newest published exam — same rules as the cards:
    # exact published tuples, absent marks and inactive students excluded.
    # Both numbers come from the same single fetch that fed the cards; the old
    # per-tuple OR filters here cost ~170ms of Postgres planning EACH.
    if newest_key and (tuples_by_exam.get(newest_key) or set()):
        overall_average = round(overall_by_key.get(newest_key) or 0, 1)
        stream_avgs = stream_by_key.get(newest_key) or {}
        if stream_avgs:
            (best_cls, best_strm), best_avg = max(
                stream_avgs.items(), key=lambda kv: kv[1],
            )
            best_stream_data = {
                'student__class_name': best_cls,
                'student__stream': best_strm,
                'avg_score': best_avg,
            }
    best_stream = (
        f"{best_stream_data['student__class_name']} {best_stream_data['student__stream']}"
        if best_stream_data else "No Data"
    )

    # --- Gender breakdown ---
    gender_counts = (
        student_qs
        .values('gender')
        .annotate(count=Count('id'))
    )
    boys_count = 0
    girls_count = 0
    for g in gender_counts:
        if g['gender'] == 'Male':
            boys_count = g['count']
        elif g['gender'] == 'Female':
            girls_count = g['count']

    # --- Real stream count ------------------------------------------------
    # class_stats is keyed by GRADE, so counting its keys answered "grades",
    # not "streams" (9 grades vs 10 streams here) — the KPI and the insights
    # tile both mislabelled it.
    active_streams = sum(len(d['streams']) for d in class_stats.values())

    # --- Recent activity feed (dashboard "what just happened") -------------
    # published_at / reviewed_at are both nullable, so a single SQL ORDER BY
    # would order NULLs inconsistently across backends.  Fetch a bounded
    # window newest-first, then re-sort in Python on whichever timestamp the
    # submission last moved.
    _activity_pool = list(
        submission_qs.select_related('teacher__user', 'subject')
        .order_by('-submitted_at')[:250]
    )
    _activity_pool.sort(
        key=lambda s: s.published_at or s.reviewed_at or s.submitted_at,
        reverse=True,
    )
    recent_activity = []
    for sub in _activity_pool[:6]:
        recent_activity.append({
            'title': f"{sub.subject.name if sub.subject else 'Marks'} · "
                     f"{sub.class_name} {sub.stream}",
            'who': sub.teacher.get_full_title() if sub.teacher else '—',
            'exam': f"{sub.exam_name} · {sub.term} {sub.year}",
            'status': sub.get_status_display(),
            'status_key': sub.status,
            'when': sub.published_at or sub.reviewed_at or sub.submitted_at,
        })

    # --- Term dates for calendar ---
    from ..models import TermDate
    # Newest term first so the calendar list leads with the current term.
    term_dates_qs = TermDate.objects.filter(school=school).order_by('-start_date')
    term_events = []
    for td in term_dates_qs:
        term_events.append({
            'term': td.term,
            'year': td.academic_year,
            'start': td.start_date.isoformat(),
            'end': td.end_date.isoformat(),
        })

    # --- School events for calendar ---
    from ..models import Event
    school_events_qs = Event.objects.filter(school=school).order_by('event_date', 'time')
    school_events = []
    for ev in school_events_qs:
        school_events.append({
            'id': ev.id,
            'name': ev.name,
            'date_mode': ev.date_mode,
            'start': ev.event_date.isoformat(),
            'end': ev.end_date.isoformat() if ev.end_date else ev.event_date.isoformat(),
            'time': ev.time.strftime('%H:%M') if ev.time else '',
            'participants': ev.participants,
        })

    # --- Window / badge copy ----------------------------------------------
    # The window is a property of the EXAM (open vs closed), not of how many
    # sheets happen to be outstanding — the old mapping said "Open" purely
    # because sheets were missing, even with every exam closed.
    if not current_exam:
        exam_window_status = 'No exam'
        marks_window_label = 'No exam yet'
        current_exam_label = ''
        mark_entry_badge = 'No exam'
    else:
        current_exam_label = _exam_label_for(
            (current_exam.name, current_exam.term, current_exam.year),
        )
        if exam_is_open:
            exam_window_status = 'Open'
            marks_window_label = 'Marks open'
        else:
            exam_window_status = 'Closed'
            marks_window_label = 'Marks closed'
        if not total_assignments:
            mark_entry_badge = 'No allocations'
        elif missing_entries_count:
            mark_entry_badge = (
                f'{missing_entries_count} open' if exam_is_open
                else f'{missing_entries_count} missing'
            )
        else:
            mark_entry_badge = 'Complete'
    mark_entry_warning = bool(total_assignments and missing_entries_count)

    # Hero term chip: the current exam's own term, else the latest term on
    # file — never a blind "Term 1 | <year>" guess that contradicted the
    # Term 3 exam named right beside it.
    if current_exam:
        active_term_label = f"{current_exam.term} | {current_exam.year}"
    else:
        latest_term = (
            TermDate.objects.filter(school=school).order_by('-start_date').first()
            if school else None
        )
        active_term_label = (
            f"{latest_term.term} | {latest_term.academic_year}" if latest_term
            else f"Term 1 | {current_year}"
        )

    # New-Year promotion: pending banner payload (None when nothing to do).
    from ..promotion import banner_state as _promotion_banner
    promotion_banner = _promotion_banner(school)

    return render(request, 'students/dashboard_admin.html', {
        'total_students':       total_students,
        'total_teachers':       total_teachers,
        'total_exams':          total_exams,
        'distinct_terms':       distinct_terms,
        'current_year':         current_year,
        'class_stats':          class_stats,
        'missing_entries_feed': missing_entries_feed,
        'missing_entries_count': missing_entries_count,
        'awaiting_review_count': awaiting_review_count,
        'total_assignments':    total_assignments,
        'completed_assignments': completed_assignments,
        'completion_rate':      completion_rate,
        'exam_window_status':   exam_window_status,
        'exam_is_open':         exam_is_open,
        'marks_window_label':   marks_window_label,
        'current_exam_label':   current_exam_label,
        'mark_entry_badge':     mark_entry_badge,
        'mark_entry_warning':   mark_entry_warning,
        'active_term_label':    active_term_label,
        'promotion_banner':     promotion_banner,
        'grade_performance_cards': grade_performance_cards,
        'exam_label':           exam_label,
        'grade_performance_rows': [],  # deprecated, kept for compatibility
        'overall_average':      overall_average,
        'best_stream':          best_stream,
        'admin_override_enabled': user_has_main_school_admin_override(request.user),
        'boys_count':           boys_count,
        'girls_count':          girls_count,
        'active_streams':       active_streams,
        'is_primary':           True,
        'section_label':        'All Sections',
        'term_events':          term_events,
        'school_events':        school_events,
        'recent_activity':      recent_activity,
    })


# ═══════════════════════════════════════════════════════════════════════════════
# Event CRUD
# ═══════════════════════════════════════════════════════════════════════════════

@login_required(login_url='login')
@school_admin_required
def add_event(request):
    if request.method != 'POST':
        return JsonResponse({'ok': False, 'error': 'POST required'}, status=405)

    school = get_request_school(request)
    if not school:
        return JsonResponse({'ok': False, 'error': 'No school'}, status=400)

    name = (request.POST.get('name') or '').strip()
    date_mode = (request.POST.get('date_mode') or 'single').strip()
    event_date_str = (request.POST.get('event_date') or '').strip()
    end_date_str = (request.POST.get('end_date') or '').strip()
    time_str = (request.POST.get('time') or '').strip()
    participants = (request.POST.get('participants') or 'All').strip()

    if not name:
        return JsonResponse({'ok': False, 'error': 'Event name is required'}, status=400)
    if not event_date_str:
        return JsonResponse({'ok': False, 'error': 'Event date is required'}, status=400)

    try:
        from datetime import datetime as _dt
        event_date = _dt.strptime(event_date_str, '%Y-%m-%d').date()
    except ValueError:
        return JsonResponse({'ok': False, 'error': 'Invalid date format (use YYYY-MM-DD)'}, status=400)

    end_date = None
    if date_mode == 'range' and end_date_str:
        try:
            end_date = _dt.strptime(end_date_str, '%Y-%m-%d').date()
        except ValueError:
            return JsonResponse({'ok': False, 'error': 'Invalid end date format'}, status=400)

    event_time = None
    if time_str:
        try:
            event_time = _dt.strptime(time_str, '%H:%M').time()
        except ValueError:
            return JsonResponse({'ok': False, 'error': 'Invalid time format (use HH:MM)'}, status=400)

    from ..models import Event
    ev = Event.objects.create(
        school=school,
        name=name,
        date_mode=date_mode,
        event_date=event_date,
        end_date=end_date,
        time=event_time,
        participants=participants,
        created_by=request.user,
    )

    return JsonResponse({
        'ok': True,
        'event': {
            'id': ev.id,
            'name': ev.name,
            'date_mode': ev.date_mode,
            'start': ev.event_date.isoformat(),
            'end': ev.end_date.isoformat() if ev.end_date else ev.event_date.isoformat(),
            'time': ev.time.strftime('%H:%M') if ev.time else '',
            'participants': ev.participants,
        }
    })


@login_required(login_url='login')
@school_admin_required
def delete_event(request, event_id):
    if request.method != 'POST':
        return JsonResponse({'ok': False, 'error': 'POST required'}, status=405)

    school = get_request_school(request)
    if not school:
        return JsonResponse({'ok': False, 'error': 'No school'}, status=400)

    from ..models import Event
    try:
        ev = Event.objects.get(id=event_id, school=school)
    except Event.DoesNotExist:
        return JsonResponse({'ok': False, 'error': 'Event not found'}, status=404)

    ev.delete()
    return JsonResponse({'ok': True})