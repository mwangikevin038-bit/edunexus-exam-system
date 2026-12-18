"""
Helper functions for the students views module.

Provides utilities for authentication, access control, student ordering,
subject-aware queries, and performance-level calculations used by the
various view layers.
"""

import bisect
import re
import secrets
import string

import numpy as np
from django.core.cache import cache
from django.db.models import Avg, Count, ExpressionWrapper, FloatField, IntegerField, Max, Q, Sum, Value, F, Window
from django.db.models.functions import Cast, DenseRank, NullIf

from .constants import (
    RELIGION_SUBJECTS,
    RELIGION_TAG,
)
from ..models import ClassTeacherMasterComment, Exam, ExamSummary, Mark, MarkSubmission, SchoolHeadteacherComment, Student, SubjectAssignment, Teacher, TermDate
from ..school_scope import get_current_school, get_current_school_section
from ..security import user_has_main_school_admin_override
from ..security.integrity import compute_mark_checksum

# Keys (school_id, section, sub_section) for which the "total_scale missing"
# error has already been logged once this process — prevents per-row log spam.
_MISSING_SCALE_WARNED = set()


def safe_pdf_filename(*parts):
    """Build a professional, header-safe PDF filename (Type-First, case-preserving).

    Joins non-empty parts with underscores, replaces spaces with underscores,
    strips characters that are unsafe in Content-Disposition headers, and
    appends ``.pdf`` when missing.

    Example: ``safe_pdf_filename('Merit_List', 'Grade 7', 'Blue', 2026)``
    → ``Merit_List_Grade_7_Blue_2026.pdf``
    """
    raw = '_'.join(str(p).strip() for p in parts if p is not None and str(p).strip())
    raw = raw.replace(' ', '_')
    raw = re.sub(r'[^A-Za-z0-9_\-.]+', '_', raw)
    raw = re.sub(r'_+', '_', raw).strip('._')
    if not raw:
        raw = 'document'
    if not raw.lower().endswith('.pdf'):
        raw += '.pdf'
    return raw


# ── Term-date fallback for report cards ──────────────────────────────────────

def resolve_term_dates(school, year, term):
    """
    Query TermDate for the given school/year/term and return (end_date, start_date)
    suitable for use as closing_date / opening_date fallback on report cards.
    Returns (None, None) if no TermDate record exists. Never raises.
    """
    if not school:
        return None, None
    try:
        year_int = int(year)
    except (TypeError, ValueError):
        return None, None
    try:
        td = TermDate.objects.filter(
            school=school, academic_year=year_int, term=term
        ).first()
        if td:
            return td.end_date, td.start_date
    except Exception:
        return None, None
    return None, None


def fetch_school_ht_comment(school, year, term, exam_type, section=None):
    """
    Bulletproof SchoolHeadteacherComment lookup for report cards.

    Order of attempts (never raises):
      1. Exact (year, term, exam_type, section) via all_objects
      2. Section normalize: LOWER_PRIMARY → PRIMARY; unknown → PRIMARY if
         the school only has PRIMARY rows for this context
      3. Fuzzy exam_type: case-insensitive exact, then startswith / contains
      4. Most recent row for (school, year, term) in the section
      5. Most recent row for (school, year) in the section
    """
    from ..models import SchoolHeadteacherComment as _SHC

    if not school:
        return None

    yr = str(year or '').strip()
    tm = (term or '').strip()
    et = (exam_type or '').strip()
    sec = (section or '').strip().upper()
    if sec == 'LOWER_PRIMARY':
        sec = 'PRIMARY'
    if sec not in ('PRIMARY', 'JSS'):
        sec = 'PRIMARY'

    base = _SHC.all_objects.filter(school=school)
    if yr:
        base = base.filter(year=yr)

    def _first(qs):
        try:
            return qs.order_by('-last_modified', '-id').first()
        except Exception:
            return None

    # 1. Exact match
    if tm and et:
        hit = _first(base.filter(term=tm, exam_type=et, school_section=sec))
        if hit:
            return hit

    # 2. Same context, alternate section (PRIMARY student saved as JSS typo)
    if tm and et:
        alt = 'JSS' if sec == 'PRIMARY' else 'PRIMARY'
        hit = _first(base.filter(term=tm, exam_type=et, school_section=alt))
        if hit:
            return hit

    # 3. Fuzzy exam_type within the term+section — prefer most recently
    # saved row so an older same-named exam never shadows the admin's
    # latest Comments-page save.
    if tm and et:
        term_sec = base.filter(term=tm, school_section=sec)
        hit = _first(term_sec.filter(exam_type__iexact=et))
        if hit:
            return hit
        hit = _first(term_sec.filter(exam_type__icontains=et))
        if hit:
            return hit
        prefix = et[:12] if len(et) >= 12 else et
        hit = _first(term_sec.filter(exam_type__istartswith=prefix))
        if hit:
            return hit
        token = et.split()[0] if et.split() else et
        if token:
            hit = _first(term_sec.filter(exam_type__icontains=token))
            if hit:
                return hit

    # 4. Any row for this term+section (exam_type drifted) — newest first
    if tm:
        hit = _first(base.filter(term=tm, school_section=sec))
        if hit:
            return hit

    # 5. Any row for this year+section
    hit = _first(base.filter(school_section=sec))
    if hit:
        return hit

    # 6. Absolute last resort — any HT comment for this school/year
    hit = _first(base)
    return hit


def extract_ht_remark(comment_obj, plv):
    """Return the PLV-matched headteacher remark from a SchoolHeadteacherComment row."""
    if not comment_obj or not plv or plv in ('', '-'):
        return ''
    field = f'ht_comment_{str(plv).lower()}'
    return (getattr(comment_obj, field, '') or '').strip()


def fetch_class_teacher_comment(school, year, term, exam_type, grade=None, stream=None):
    """Bulletproof ClassTeacherMasterComment lookup for report cards.

    Always uses all_objects (scoped .objects filters by workspace section and
    silently hid JSS comments when an admin's workspace was PRIMARY).

    Order of attempts (never raises):
      1. Exact (grade, stream, year, term, exam_type)
      2. Fuzzy exam_type (iexact / icontains / istartswith / token)
      3. Most recent for (grade, stream, year, term)
      4. Most recent for (grade, stream)
    """
    from ..models import ClassTeacherMasterComment as _CTMC

    if not school:
        return None

    yr = str(year or '').strip()
    tm = (term or '').strip()
    et = (exam_type or '').strip()
    gr = (grade or '').strip()
    st = (stream or '').strip()

    base = _CTMC.all_objects.filter(school=school)
    if gr:
        base = base.filter(grade=gr)
    if st:
        base = base.filter(stream=st)
    if yr:
        base = base.filter(year=yr)

    def _first(qs):
        try:
            return qs.order_by('-last_modified', '-id').first()
        except Exception:
            return None

    # 1. Exact exam_type
    if tm and et:
        hit = _first(base.filter(term=tm, exam_type=et))
        if hit:
            return hit

    # 2. Fuzzy exam_type within term
    if tm and et:
        hit = _first(base.filter(term=tm, exam_type__iexact=et))
        if hit:
            return hit
        hit = _first(base.filter(term=tm, exam_type__icontains=et))
        if hit:
            return hit
        token = et.split()[0] if et.split() else et
        if token:
            hit = _first(base.filter(term=tm, exam_type__icontains=token))
            if hit:
                return hit

    # 3. Any for this grade/stream + year + term
    if tm and yr:
        hit = _first(base.filter(term=tm))
        if hit:
            return hit

    # 4. Any for this grade/stream (exam_type/year drifted)
    hit = _first(base)
    return hit


def extract_ct_remark(comment_obj, plv):
    """Return the PLV-matched class-teacher remark. Never raises."""
    if not comment_obj or not plv or str(plv).strip() in ('', '-'):
        return ''
    field = f'comment_{str(plv).strip().lower()}'
    return (getattr(comment_obj, field, '') or '').strip()


# ── Cache TTL and key helpers ────────────────────────────────────────────────
_CACHE_TTL = 3600  # 1 hour

def _leaderboard_cache_key(school_id, class_name, stream, year, term, assessment):
    _g = str(class_name).replace(" ", "_") if class_name else ""
    _s = str(stream).replace(" ", "_") if stream else ""
    _t = str(term).replace(" ", "_") if term else ""
    _a = str(assessment).replace(" ", "_") if assessment else ""
    return f"lb_{school_id}_{_g}_{_s}_{year}_{_t}_{_a}"

def _class_avg_cache_key(school_id, class_name, stream, year, term, assessment):
    _g = str(class_name).replace(" ", "_") if class_name else ""
    _s = str(stream).replace(" ", "_") if stream else ""
    _t = str(term).replace(" ", "_") if term else ""
    _a = str(assessment).replace(" ", "_") if assessment else ""
    return f"avg_{school_id}_{_g}_{_s}_{year}_{_t}_{_a}"

def _delete_cache_key_pattern(logical_pattern):
    """
    Delete cache keys whose logical key matches logical_pattern.

    logical_pattern uses '*' as a wildcard (e.g. 'merit_list:1:Grade_3:*').
    Works with native django RedisCache (SCAN) and best-effort LocMem.
    Returns number of keys deleted; never raises.
    """
    if not logical_pattern:
        return 0

    try:
        if '*' not in logical_pattern:
            cache.delete(logical_pattern)
            return 1

        prefix = logical_pattern.split('*', 1)[0]
        full_prefix = cache.make_key(prefix)
        match_pattern = full_prefix + '*'

        client = None
        backend_client = getattr(cache, '_cache', None)
        if backend_client is not None:
            if hasattr(backend_client, 'get_client'):
                try:
                    client = backend_client.get_client(None, write=True)
                except TypeError:
                    client = backend_client.get_client(None)
            elif hasattr(backend_client, 'scan'):
                client = backend_client

        if client is not None and hasattr(client, 'scan'):
            cursor = 0
            deleted = 0
            while True:
                cursor, keys = client.scan(cursor=cursor, match=match_pattern, count=200)
                if keys:
                    deleted += int(client.delete(*keys) or 0)
                if cursor == 0:
                    break
            return deleted

        if isinstance(backend_client, dict):
            kp = getattr(cache, 'key_prefix', '') or ''
            ver = getattr(cache, 'version', 1)
            head = f'{kp}:{ver}:'
            logical_keys = []
            for fk in list(backend_client.keys()):
                if fk.startswith(full_prefix):
                    if fk.startswith(head):
                        logical_keys.append(fk[len(head):])
                    else:
                        logical_keys.append(fk)
            for lk in logical_keys:
                cache.delete(lk)
            return len(logical_keys)

        if hasattr(cache, 'delete_pattern'):
            return int(cache.delete_pattern(logical_pattern) or 0)
    except Exception:
        pass
    return 0


def _safe_cache_get(key, default=None):
    """cache.get that returns default if the cache backend is down."""
    try:
        return cache.get(key, default)
    except Exception:
        return default


# ── Report-card cache version token ─────────────────────────────────────────
# A monotonically increasing integer per school. Every report-card cache key
# (compiled PDF fragments, chart SVGs) embeds it, so bumping the version
# invalidates ALL of that school's cached report artefacts in O(1) — no SCAN,
# no per-key delete loop. invalidate_report_caches() bumps it on every mark
# write, which is already wired into every mark-edit/publish path.

_REPORT_CACHE_VER_PREFIX = 'rcver:'


def report_cache_version(school_id):
    """Current invalidation token for a school's report-card caches."""
    try:
        ver = cache.get(f'{_REPORT_CACHE_VER_PREFIX}{school_id}')
    except Exception:
        ver = None
    if ver is None:
        return 0
    try:
        return int(ver)
    except (TypeError, ValueError):
        return 0


def bump_report_cache_version(school_id):
    """Invalidate every cached report-card artefact for a school (O(1))."""
    key = f'{_REPORT_CACHE_VER_PREFIX}{school_id}'
    try:
        # add() returns False when the key already exists, so this is a
        # race-free "create at 1, else increment" without a pipeline.
        if not cache.add(key, 1, timeout=None):
            cache.incr(key)
    except Exception:
        # Backend down, or incr() on a key that vanished between add and
        # incr — fall back to a plain read-modify-write.
        try:
            cache.set(key, report_cache_version(school_id) + 1, timeout=None)
        except Exception:
            pass


def invalidate_report_caches(school_id, class_name, stream, year, term, assessment):
    """Call this whenever marks are uploaded/changed for a class/stream/exam."""
    # Bump the school's report-cache version FIRST. This O(1) token is
    # embedded in every compiled-PDF fragment and chart-SVG cache key, so a
    # stale artefact can never be served after this point. Doing it before
    # the (slower) SCAN deletes below means the invalidation is visible to
    # readers even if the pattern delete later fails.
    bump_report_cache_version(school_id)

    try:
        cache.delete(_leaderboard_cache_key(school_id, class_name, stream, year, term, assessment))
        cache.delete(_class_avg_cache_key(school_id, class_name, stream, year, term, assessment))
    except Exception:
        pass

    # Also invalidate score sheet caches (exams list, analysis data)
    from .students_mgmt import invalidate_score_sheet_caches
    invalidate_score_sheet_caches(school_id, class_name)

    # Invalidate merit list Redis keys for this grade (native Redis SCAN)
    _safe_cn = str(class_name).replace(' ', '_') if class_name else ''
    _delete_cache_key_pattern(f'merit_list:{school_id}:{_safe_cn}:*')

    # Report-forms memo for this school (pattern delete)
    _delete_cache_key_pattern(f'report_forms:{school_id}:*')

    # Also invalidate the exam result snapshot
    from ..models import ExamResultSnapshot, School
    try:
        school = School.objects.get(pk=school_id)
        ExamResultSnapshot.all_objects.filter(
            school=school,
            term=term,
            year=year,
            exam_name=assessment,
            class_name=class_name,
            stream=stream,
        ).delete()
    except School.DoesNotExist:
        pass


def drop_stale_exam_summaries(school, student_ids, year, term, exam_name):
    """Drop ExamSummary rows for learners whose marks just changed.

    The class-wide rebuild only runs when results are published, so between an
    edit and the next publish the snapshot still carries the pre-edit totals,
    subject count and PLV — and the report card reads it unconditionally.
    Deleting just those rows makes the readers fall back to the live-mark path
    they already implement, which is always correct, without paying for a full
    class rebuild on every keystroke.
    """
    from ..models import ExamSummary

    ids = [s if isinstance(s, int) else s.pk for s in (student_ids or [])]
    if not ids:
        return
    try:
        ExamSummary.all_objects.filter(
            school=school,
            student_id__in=ids,
            year=year,
            term=term,
            exam_name=exam_name,
        ).delete()
    except Exception:
        import logging
        logging.getLogger("students.helpers").warning(
            "drop_stale_exam_summaries failed for school_id=%s exam=%s",
            getattr(school, 'pk', school), exam_name, exc_info=True,
        )


def invalidate_school_grade_caches(school_id):
    """Evict every cached artifact that prints a grade for a whole school.

    Scale edits happen without class/stream/exam context, so the targeted
    invalidators in `invalidate_report_caches()` can't be used — these are the
    school-wide patterns that actually carry graded output.
    """
    if not school_id:
        return
    _delete_cache_key_pattern(f'merit_list:{school_id}:*')
    invalidate_report_forms_cache(school_id)


def regrade_marks_for_school(school, section=None):
    """Recompute stored Mark performance levels after a GradingScale edit.

    `Mark.performance_level` / `Mark.points` are written once at capture time
    and never revisited, so editing a scale left every already-captured grade
    — and the report-card grade cell that prints it — frozen on the old
    brackets. Only rows whose level actually changes are written, and the
    integrity checksum is recomputed alongside them so a later `Mark.save()`
    still verifies.

    `section` is an Exam/workspace section ('JSS', 'PRIMARY', 'LOWER_PRIMARY');
    it is narrowed to the Mark's own `school_section` values.
    """
    import logging

    if not school:
        return 0

    qs = Mark.all_objects.filter(school=school).exclude(is_absent=True)
    if section:
        qs = qs.filter(school_section='JSS' if section == 'JSS' else 'PRIMARY')

    log = logging.getLogger("students.helpers")
    pending, changed, unresolved = [], 0, 0

    def _flush():
        nonlocal pending, changed
        if not pending:
            return
        changed += Mark.all_objects.bulk_update(
            pending, ["performance_level", "points", "integrity_checksum"],
            batch_size=500,
        )
        pending = []

    for mark in qs.select_related("subject").iterator(chunk_size=500):
        level, points = get_performance_level(
            mark.score,
            sub_section=mark.sub_section,
            subject_id=mark.subject_id,
            section=mark.school_section,
            school=school,
        )
        if level == '-' and (mark.performance_level or '-') != '-':
            # A missing scale must never wipe grades that are already correct.
            # Leave the row alone and shout about it instead.
            unresolved += 1
            continue
        if (mark.performance_level, mark.points) == (level, points):
            continue
        mark.performance_level = level
        mark.points = points
        mark.integrity_checksum = compute_mark_checksum(mark)
        pending.append(mark)
        if len(pending) >= 500:
            _flush()
    _flush()

    if unresolved:
        log.warning(
            "regrade skipped %d mark(s) for school_id=%s: no scale resolved.",
            unresolved, school.pk,
        )
    return changed


def regrade_exam_summaries_for_school(school):
    """Recompute stored ExamSummary.overall_plv after a total-scale edit.

    `overall_plv` decides which comment box the report card prints
    (`comment_{overall_plv}`), so a stale level shows the wrong teacher
    remark. Totals and ranks are untouched — only the level derived from them
    is refreshed, so no snapshot row has to be deleted.
    """
    import logging

    if not school:
        return 0

    from ..models import ExamSummary

    log = logging.getLogger("students.helpers")
    pending, changed, unresolved = [], 0, 0

    for summary in ExamSummary.all_objects.filter(school=school).iterator(chunk_size=500):
        if summary.school_section == 'PRIMARY':
            plv = calculate_primary_plv(
                summary.total_marks,
                summary.subject_count,
                sub_section=summary.sub_section,
                school=school,
                section='PRIMARY',
            )
        else:
            plv = calculate_report_plv(
                summary.total_points,
                summary.total_marks,
                school=school,
                section='JSS',
            )

        current = (summary.overall_plv or '-').strip() or '-'
        if not plv or plv == current:
            continue
        if plv == '-' and current != '-':
            unresolved += 1
            continue
        summary.overall_plv = plv
        pending.append(summary)
        if len(pending) >= 500:
            changed += ExamSummary.all_objects.bulk_update(
                pending, ["overall_plv"], batch_size=500,
            )
            pending = []

    if pending:
        changed += ExamSummary.all_objects.bulk_update(
            pending, ["overall_plv"], batch_size=500,
        )

    if unresolved:
        log.warning(
            "regrade skipped %d ExamSummary row(s) for school_id=%s: no total_scale.",
            unresolved, school.pk,
        )
    return changed


def get_cached_class_averages(school, class_name, stream, year, term, assessment, published_subjects_qs):
    """
    Return {subject_code: avg_score} for a class/stream, cached in Redis.
    Tries the snapshot first (zero DB); falls back to Mark aggregation.
    """
    key = _class_avg_cache_key(school.pk, class_name, stream, year, term, assessment)
    cached = _safe_cache_get(key)
    if cached is not None:
        return cached

    # ── Try snapshot first ──────────────────────────────────────────────
    from ..models import ExamResultSnapshot, Exam
    exam_obj = Exam.all_objects.filter(
        school=school, name=assessment, term=term, year=year,
    ).first()
    if exam_obj:
        snap = ExamResultSnapshot.get_latest(school, term, year, assessment, class_name, stream)
        if snap and snap.broadsheet_data:
            avg_map = {
                code: data.get('class_average', data.get('mean_score', 0))
                for code, data in snap.broadsheet_data.items()
                if data.get('student_count', 0) > 0
            }
            if avg_map:
                cache.set(key, avg_map, _CACHE_TTL)
                return avg_map

    # ── Fallback: live Mark aggregation ─────────────────────────────────
    # Snapshot columns keep a past year's class averages matching the cohort
    # that sat the exam, even after those learners have been promoted.
    class_subject_avgs = (
        Mark.all_objects.filter(
            school=school,
            class_name=class_name,
            stream=stream,
            year=year, term=term, exam_type=assessment,
            subject__in=published_subjects_qs,
        )
        .exclude(is_absent=True)
        .values('subject__code')
        .annotate(avg_score=Avg('score'))
    )
    avg_map = {row['subject__code']: round(row['avg_score'], 1) for row in class_subject_avgs}
    cache.set(key, avg_map, _CACHE_TTL)
    return avg_map



def generate_default_password():
    """Generate a random 8-digit numeric password for new teachers."""
    return ''.join(secrets.choice(string.digits) for _ in range(8))


def get_published_subject_codes(class_name, stream, year, term, exam_name, sub_section=None, is_admin=False, require_published=False):
    """
    Return subject codes that should appear on report cards.

    A subject appears if EITHER:
      1. Its MarkSubmission has been formally published, OR
      2. Marks exist for that subject (teacher saved them, even if not submitted)

    This ensures marks are NEVER invisible — if a teacher entered them, they show.
    The publish workflow still controls official publication status, but does NOT
    gate mark visibility.

    When require_published=True (merit lists, results broadsheets), only
    formally published submissions count — entered-but-unpublished marks are
    excluded so unpublished exams never leak into official rankings.
    """
    school = get_current_school()
    section = get_current_school_section()

    # ── 1. Published submission subject codes ──────────────────────────
    pub_filters = dict(
        class_name=class_name,
        stream=stream,
        year=year,
        term=term,
        exam_name=exam_name,
        status="published",
    )
    if school:
        pub_filters['school'] = school
    if not is_admin:
        if sub_section == 'LOWER':
            pub_filters['school_section'] = 'PRIMARY'
            pub_filters['sub_section'] = 'LOWER'
        elif sub_section == 'UPPER':
            pub_filters['school_section'] = 'PRIMARY'
            pub_filters['sub_section'] = 'UPPER'
        elif section == 'LOWER_PRIMARY':
            pub_filters['school_section'] = 'PRIMARY'
            pub_filters['sub_section'] = 'LOWER'
        elif section == 'PRIMARY':
            pub_filters['school_section'] = 'PRIMARY'
            pub_filters['sub_section'] = 'UPPER'
        elif section == 'JSS':
            pub_filters['school_section'] = 'JSS'
    published_codes = set(
        MarkSubmission.all_objects.filter(**pub_filters).values_list("subject__code", flat=True)
    )

    if require_published:
        return published_codes

    # ── 2. Subjects that have marks entered (even if not published) ────
    # Snapshot columns: the learner's cohort AT THE TIME the mark was
    # recorded, so a past year's report still resolves after promotion.
    mark_filters = dict(
        class_name=class_name,
        stream=stream,
        year=year,
        term=term,
        exam_type=exam_name,
    )
    if school:
        mark_filters['school'] = school
    if not is_admin:
        if sub_section == 'LOWER':
            mark_filters['school_section'] = 'PRIMARY'
            mark_filters['sub_section'] = 'LOWER'
        elif sub_section == 'UPPER':
            mark_filters['school_section'] = 'PRIMARY'
            mark_filters['sub_section'] = 'UPPER'
        elif section == 'LOWER_PRIMARY':
            mark_filters['school_section'] = 'PRIMARY'
            mark_filters['sub_section'] = 'LOWER'
        elif section == 'PRIMARY':
            mark_filters['school_section'] = 'PRIMARY'
            mark_filters['sub_section'] = 'UPPER'
        elif section == 'JSS':
            mark_filters['school_section'] = 'JSS'
    marks_codes = set(
        Mark.all_objects.filter(**mark_filters).values_list("subject__code", flat=True).distinct()
    )

    return published_codes | marks_codes


def get_published_contexts_for_user(user, require_class_teacher=False, sub_section=None):
    """
    Return all published assessment contexts visible to any logged-in user.
    Results lists are read-only and visible to every authenticated teacher.
    Report cards call this with require_class_teacher=True for private scoping.
    """
    school = get_current_school()
    section = get_current_school_section()
    qs = MarkSubmission.all_objects.filter(status="published")
    if school:
        qs = qs.filter(school=school)

    if sub_section == 'LOWER':
        qs = qs.filter(school_section='PRIMARY', sub_section='LOWER')
    elif sub_section == 'UPPER':
        qs = qs.filter(school_section='PRIMARY', sub_section='UPPER')
    elif sub_section == 'ALL':
        # Whole school: every published context (Primary Grades 1-6 AND
        # Junior School Grades 7-9) — used by admin-facing pickers.
        pass
    elif section == 'LOWER_PRIMARY':
        qs = qs.filter(school_section='PRIMARY', sub_section='LOWER')
    elif section == 'PRIMARY':
        qs = qs.filter(school_section='PRIMARY', sub_section='UPPER')
    elif section == 'JSS':
        qs = qs.filter(school_section='JSS')
    teacher = get_teacher_for_user(user)
    class_scope = get_class_teacher_scope(teacher)

    if require_class_teacher and not user_has_main_school_admin_override(user):
        if not class_scope:
            return []
        qs = qs.filter(class_name=class_scope[0], stream=class_scope[1])

    contexts = list(
        qs.values("year", "term", "exam_name", "class_name", "stream")
        .annotate(subject_count=Count("subject", distinct=True))
        # Newest term first: 'Term 3' > 'Term 2' > 'Term 1' lexicographically,
        # so the latest results lead every list instead of the oldest term.
        .order_by("-year", "-term", "class_name", "stream", "exam_name")
    )
    for item in contexts:
        item["context_key"] = (
            f"{item['year']}|{item['term']}|{item['exam_name']}|"
            f"{item['class_name']}|{item['stream']}"
        )
        item["assessment_slug"] = item["exam_name"]
    return contexts


def get_stream_submission_summary(class_name, stream, exam):
    """
    Build a per-stream assessment summary used by admin review/publish screens.
    Optimized: batch-fetches marks and submissions to minimize DB queries.
    """
    school = get_current_school()
    assignment_filters = dict(class_name=class_name, stream=stream)
    if school:
        assignment_filters['school'] = school
    # Scope to the exam's section (and sub-section for Primary) so the
    # readiness UI matches what quick_publish_stream will actually publish.
    assignment_filters['school_section'] = exam.school_section
    if exam.sub_section:
        assignment_filters['sub_section'] = exam.sub_section

    assignments = list(
        SubjectAssignment.all_objects.filter(is_active=True, **assignment_filters)
        .select_related("teacher_profile", "teacher_profile__user", "subject")
        .order_by("subject__code")
    )

    # Batch-fetch ALL marks for this class/stream/exam in ONE query
    # (snapshot columns: the cohort that actually sat this exam)
    all_marks = Mark.all_objects.filter(
        class_name=class_name,
        stream=stream,
        term=exam.term,
        exam_type=exam.name,
        year=exam.year,
        school_section=exam.school_section,
    )
    if exam.sub_section:
        all_marks = all_marks.filter(sub_section=exam.sub_section)
    if school:
        all_marks = all_marks.filter(school=school)
    marks_by_subject = {}
    for m in all_marks.select_related('student').values('subject_id', 'is_absent'):
        sid = m['subject_id']
        if sid not in marks_by_subject:
            marks_by_subject[sid] = {'count': 0, 'absent': 0}
        marks_by_subject[sid]['count'] += 1
        if m['is_absent']:
            marks_by_subject[sid]['absent'] += 1

    # Batch-fetch ALL submissions for this class/stream/exam in ONE query.
    # Key by (subject_id, teacher_id): unique_together allows one row per
    # teacher, and we must resolve the assigned teacher's sheet — not an
    # arbitrary other teacher's submission for the same subject.
    submission_filters = dict(
        class_name=class_name, stream=stream,
        exam_name=exam.name, term=exam.term, year=exam.year,
        school_section=exam.school_section,
    )
    if exam.sub_section:
        submission_filters['sub_section'] = exam.sub_section
    if school:
        submission_filters['school'] = school
    all_submissions = {}
    for s in MarkSubmission.all_objects.filter(**submission_filters).select_related('teacher'):
        all_submissions[(s.subject_id, s.teacher_id)] = s

    # Batch-fetch student counts per subject (for religion-aware counting)
    all_students = Student.all_objects.filter(
        class_name=class_name, stream=stream, is_active=True,
        school_section=exam.school_section,
    )
    if exam.sub_section:
        all_students = all_students.filter(sub_section=exam.sub_section)
    if school:
        all_students = all_students.filter(school=school)
    total_student_count = all_students.count()
    religion_students = {}
    for rel in all_students.values('religion').annotate(cnt=Count('id')):
        religion_students[rel['religion']] = rel['cnt']

    rows = []
    totals = {
        "subjects": len(assignments),
        "submitted": 0,
        "approved": 0,
        "published": 0,
        "returned": 0,
        "missing_subjects": 0,
        "missing_scores": 0,
        "captured": 0,
        "expected": 0,
        "absent": 0,
    }

    for assignment in assignments:
        subject = assignment.subject
        sid = subject.id
        subject_code = subject.code if subject else ''

        # Get expected count (religion-aware)
        if subject_code in RELIGION_SUBJECTS:
            religion_tag = RELIGION_TAG.get(subject_code, '')
            expected_count = religion_students.get(religion_tag, 0)
        else:
            expected_count = total_student_count

        # Get captured count from batch-fetched data
        marks_data = marks_by_subject.get(sid, {'count': 0, 'absent': 0})
        captured_count = marks_data['count']
        absent_count = marks_data['absent']
        missing_count = max(expected_count - captured_count, 0)

        # Prefer the assigned teacher's submission; fall back to any
        # submission for the subject (legacy sheets from a previous teacher).
        submission = all_submissions.get((sid, assignment.teacher_profile_id))
        if submission is None:
            submission = next(
                (s for (sub_id, _tid), s in all_submissions.items() if sub_id == sid),
                None,
            )

        if submission:
            totals[submission.status] = totals.get(submission.status, 0) + 1
            status_key = submission.status
            # Premium vocabulary — same ladder as the publish screens.
            status_label = {
                "returned": "Needs Revision",
                "submitted": "Pending Review",
                "approved": "Approved",
                "published": "Published",
            }.get(submission.status, submission.get_status_display())
        elif captured_count == 0:
            totals["missing_subjects"] += 1
            status_key = "not_started"
            status_label = "Not Started"
        elif missing_count == 0:
            status_key = "ready"
            status_label = "Awaiting Submission"
        else:
            status_key = "in_progress"
            status_label = "In Progress"

        totals["captured"] += captured_count
        totals["expected"] += expected_count
        totals["absent"] += absent_count
        totals["missing_scores"] += missing_count

        rows.append({
            "assignment": assignment,
            "subject_name": subject.name if subject else '',
            "teacher_name": assignment.teacher_profile.get_full_title() if assignment.teacher_profile else "—",
            "captured_count": captured_count,
            "total_students": expected_count,
            "absent_count": absent_count,
            "missing_count": missing_count,
            "submission": submission,
            "status_key": status_key,
            "status_label": status_label,
        })

    totals["completion_rate"] = round((totals["captured"] / totals["expected"]) * 100) if totals["expected"] else 0
    totals["all_submitted"] = totals["subjects"] > 0 and all(row["submission"] for row in rows)
    totals["all_scores_complete"] = totals["missing_scores"] == 0
    totals["can_approve"] = totals["all_submitted"] and totals["all_scores_complete"]
    # A partially published stream (some sheets already published) must stay
    # publishable for the remaining sheets — count published toward the gate.
    totals["can_publish"] = totals["subjects"] > 0 and (
        totals["approved"] + totals.get("published", 0)
    ) == totals["subjects"]
    totals["stream_status"] = (
        "Published" if totals["published"] == totals["subjects"] and totals["subjects"]
        else "Approved" if totals["approved"] == totals["subjects"] and totals["subjects"]
        else "Pending Review" if totals["submitted"] == totals["subjects"] and totals["subjects"]
        else "Needs Revision" if totals["returned"]
        else "In Progress" if totals["captured"]
        else "Not Started"
    )
    return rows, totals


def get_selected_context(request, contexts):
    """Return the context dict matching the request's 'context' query parameter."""
    selected_key = request.GET.get("context")
    if selected_key:
        for item in contexts:
            if item["context_key"] == selected_key:
                return item
    return contexts[0] if contexts else None


def get_learner_contexts_for_user(user):
    """
    Return class streams a user may open in Learner Lists.
    """
    teacher = get_teacher_for_user(user)
    is_admin_view = user_has_main_school_admin_override(user)
    class_teacher_scope = get_class_teacher_scope(teacher)
    section = get_current_school_section()

    # Build base student queryset.
    # Admin view uses all_objects to see students across all sub-sections
    # (e.g. Grades 1-3 in LOWER alongside Grades 4-6 in UPPER).
    # Non-admin (teacher) views stay scoped via Student.objects (SchoolScopedManager).
    school = get_current_school()
    if is_admin_view:
        student_qs = Student.all_objects.filter(is_active=True)
        if school:
            student_qs = student_qs.filter(school=school)
        if section == 'JSS':
            student_qs = student_qs.filter(school_section='JSS')
        elif section == 'PRIMARY':
            student_qs = student_qs.filter(school_section='PRIMARY')
        elif section == 'LOWER_PRIMARY':
            student_qs = student_qs.filter(school_section='PRIMARY', sub_section='LOWER')
    else:
        student_qs = Student.objects.filter(is_active=True)

    if is_admin_view:
        qs = student_qs.values("class_name", "stream").annotate(learner_count=Count("id"))
    elif class_teacher_scope:
        # Section-scoped SubjectAssignment
        assignment_qs = SubjectAssignment.objects.filter(is_active=True)
        if section == 'LOWER_PRIMARY':
            assignment_qs = assignment_qs.filter(school_section='PRIMARY', sub_section='LOWER')
        elif section == 'PRIMARY':
            assignment_qs = assignment_qs.filter(school_section='PRIMARY', sub_section='UPPER')
        elif section == 'JSS':
            assignment_qs = assignment_qs.filter(school_section='JSS')
        assignment_pairs = list(
            assignment_qs.filter(teacher_profile=teacher)
            .values("class_name", "stream")
            .distinct()
        )
        filters = Q(class_name=class_teacher_scope[0], stream=class_teacher_scope[1])
        for item in assignment_pairs:
            filters |= Q(class_name=item["class_name"], stream=item["stream"])
        qs = student_qs.filter(filters).values("class_name", "stream").annotate(learner_count=Count("id"))
    else:
        assignment_qs = SubjectAssignment.objects.filter(is_active=True)
        if section == 'LOWER_PRIMARY':
            assignment_qs = assignment_qs.filter(school_section='PRIMARY', sub_section='LOWER')
        elif section == 'PRIMARY':
            assignment_qs = assignment_qs.filter(school_section='PRIMARY', sub_section='UPPER')
        elif section == 'JSS':
            assignment_qs = assignment_qs.filter(school_section='JSS')
        assignments = assignment_qs.filter(teacher_profile=teacher)
        allowed_pairs = assignments.values("class_name", "stream").distinct()
        filters = Q(pk__isnull=True)
        for item in allowed_pairs:
            filters |= Q(class_name=item["class_name"], stream=item["stream"])
        qs = student_qs.filter(filters).values("class_name", "stream").annotate(learner_count=Count("id"))

    contexts = list(qs.order_by("class_name", "stream"))
    for item in contexts:
        item["context_key"] = f"{item['class_name']}|{item['stream']}"
    return contexts


def clear_teacher_cache(user_pk=None):
    """Invalidate the teacher cache. Call after updating a teacher profile."""
    if user_pk is not None:
        cache.delete(f"teacher_user:{user_pk}")
    else:
        # Can't clear all Redis keys easily, but the TTL handles cleanup
        pass


def get_teacher_for_user(user):
    """Return the Teacher instance linked to the given user, or None.
    Cached in Redis for 1 hour to avoid DB hits across all workers."""
    if not user.is_authenticated:
        return None
    pk = user.pk
    cache_key = f"teacher_user:{pk}"
    cached = cache.get(cache_key)
    if cached is not None:
        return cached if cached != 'NONE' else None
    teacher = Teacher.objects.filter(user=user).first()
    cache.set(cache_key, teacher if teacher else 'NONE', 3600)
    return teacher


def get_class_teacher_scope(teacher):
    """
    Use the existing assigned_task field, e.g. "Class Teacher Grade 7 Yellow",
    to determine a class teacher's permitted class stream.
    Cached for 1 hour to avoid 2 DB queries per request.
    """
    if not teacher or not teacher.assigned_task:
        return None

    task = teacher.assigned_task
    if not task.startswith("Class Teacher"):
        return None

    from ..models import Grade, Stream
    school = get_current_school()
    if not school:
        return None

    cache_key = f"ct_scope:{school.pk}:{teacher.pk}"
    cached = cache.get(cache_key)
    if cached is not None:
        return cached if cached != 'NONE' else None

    all_grades = list(Grade.all_objects.filter(school=school).values_list("name", flat=True))
    all_streams = list(Stream.all_objects.filter(school=school).values_list("name", flat=True))

    # Use exact matching — "Class Teacher" + space + grade + space + stream
    prefix = "Class Teacher "
    remainder = task[len(prefix):] if task.startswith(prefix) else task
    result = None
    for grade in all_grades:
        for stream in all_streams:
            if remainder == f"{grade} {stream}":
                result = (grade, stream)
                break
        if result:
            break

    cache.set(cache_key, result if result else 'NONE', 3600)
    return result


def resolve_class_teacher(school, grade, stream):
    """Reverse lookup for get_class_teacher_scope: return the ACTIVE teacher
    whose assigned_task ('Class Teacher <grade> <stream>') exactly names the
    given class stream, or None.

    Exact matching matters: loose icontains lookups pick the wrong teacher on
    prefix collisions ('Grade 1' vs 'Grade 10'), can match non-class-teachers
    and can select inactive staff — printing the wrong name and signature on
    report cards.
    """
    if not school or not grade or not stream:
        return None
    target = ' '.join(f"{grade} {stream}".split())
    candidates = Teacher.all_objects.filter(
        school=school,
        is_active=True,
        assigned_task__startswith='Class Teacher',
    ).select_related('user').order_by('pk')
    for teacher in candidates:
        remainder = (teacher.assigned_task or '')[len('Class Teacher'):].strip()
        if ' '.join(remainder.split()) == target:
            return teacher
    return None


def exam_covers_class(exam, class_name):
    """True when the exam is assigned to this grade.

    ``Exam.classes == []`` (or None) means "all grades in the section" —
    legacy exams predate class targeting. Every teacher-facing surface
    (mark-entry sheets, exam dropdowns, dashboards, save endpoints) must
    gate on this so an exam the admin scoped to Grade 7+8 never leaks to
    a Grade 9 teacher or student view.
    """
    if not class_name:
        return False
    classes = exam.classes or []
    return not classes or class_name in classes


def exam_covers_grade(school, exam, class_name):
    """Section-aware sibling of ``exam_covers_class``.

    ``exam_covers_class`` treats an empty ``classes`` list as "all grades",
    which is only true within the exam's own section. For bare HTML pages
    (which cannot 400 a bad URL) we need the strict answer: does this exam
    genuinely belong to this grade? Legacy exams with no class targeting are
    resolved through the Grade table's section instead.
    """
    if not class_name:
        return True
    classes = exam.classes or []
    if classes:
        return class_name in classes
    from ..models import Grade
    grade = Grade.all_objects.filter(school=school, name=class_name).first()
    if grade is None:
        return True
    return grade.school_section == exam.school_section


def latest_published_exam(school, class_name=None):
    """The exam whose results were published most recently for this school.

    Single source of truth for "show the latest published exam" defaults:
    orders by ``MarkSubmission.published_at`` — the timestamp set only when
    an admin actually publishes — never by term/name heuristics, so the
    answer can never drift to an older, draft, or never-published exam.

    When ``class_name`` is given only that grade's submissions vote, and the
    returned exam is one that really covers the grade (a school may hold two
    same-named exams in different sections for the same term/year).

    Returns None when nothing has been published yet.
    """
    subs = MarkSubmission.all_objects.filter(
        school=school, status='published', published_at__isnull=False,
    )
    if class_name:
        subs = subs.filter(class_name=class_name)
    key = (
        subs.values('exam_name', 'term', 'year')
        .annotate(latest_publish=Max('published_at'))
        .order_by('-latest_publish', '-year', 'exam_name')
        .first()
    )
    if not key:
        return None
    from ..models import Exam, ExamSummary, Grade
    exams = list(
        Exam.all_objects.filter(
            school=school, is_deleted=False,
            name=key['exam_name'], term=key['term'], year=key['year'],
        ).order_by('school_section', 'sub_section', 'id')
    )
    if not exams:
        return None
    if not class_name:
        return exams[0]
    grade = Grade.all_objects.filter(school=school, name=class_name).first()
    pool = [e for e in exams if grade is None or e.school_section == grade.school_section]
    pool = pool or exams
    for ex in pool:
        if class_name in (ex.classes or []):
            return ex
    for ex in pool:
        if exam_covers_grade(school, ex, class_name):
            return ex
    for ex in pool:
        if ExamSummary.all_objects.filter(
            school=school, exam_name=ex.name, term=ex.term, year=ex.year,
            school_section=ex.school_section,
        ).filter(Q(class_name=class_name) | Q(student__class_name=class_name)).exists():
            return ex
    return pool[0]


def resolve_class_teachers_for_grade(school, grade, stream=None, candidates=None):
    """Active class teachers whose assigned_task exactly names this grade
    (and stream, when given). Exact boundary matching avoids 'Grade 1'
    matching 'Class Teacher Grade 10 ...', non-class-teachers, and inactive
    staff. Returns a list ordered by the model's default ordering.

    ``candidates`` accepts a pre-fetched teacher list (same queryset this
    function would build) so callers resolving many grades/streams in one
    request share a single query instead of one per row.
    """
    if not school or not grade:
        return []
    grade_target = ' '.join(grade.split())
    stream_target = ' '.join(stream.split()) if stream else None
    out = []
    if candidates is None:
        candidates = Teacher.all_objects.filter(
            school=school,
            is_active=True,
            assigned_task__startswith='Class Teacher',
        ).select_related('user')
    for teacher in candidates:
        remainder = ' '.join((teacher.assigned_task or '')[len('Class Teacher'):].split())
        if stream_target:
            if remainder == f"{grade_target} {stream_target}":
                out.append(teacher)
        elif remainder == grade_target or remainder.startswith(grade_target + ' '):
            out.append(teacher)
    return out


# ── Cohort balancing shared by Classes → Split Streams and the promotion wizard

_TERM_NUM = {'Term 1': 1, 'Term 2': 2, 'Term 3': 3}


def enrolled_or_graduated_q():
    """Marks/summaries of learners still enrolled plus 🎓 graduates.

    Report queries for a past exam must keep counting the cohort that sat it:
    graduation flips ``is_active`` off, which would otherwise empty last
    year's Grade 9 broadsheet the moment the New-Year promotion ran.
    """
    return Q(student__is_active=True) | Q(student__status='Graduated')


def cohort_roster(school, grade, streams, year, ids=None):
    """Active learners of ``grade``/``streams`` for exams of ``year``.

    The live Student rows only describe this cohort while no promotion has
    moved them on: once the New-Year rollover runs for year ``Y``, every exam
    older than ``Y`` belongs to a cohort that has since progressed a grade (or
    graduated). Those rosters are rebuilt from ``ids`` — the learners who
    actually sat the exam, gathered from its marks/summaries.

    ``streams`` is a list of stream names (``None`` = every stream).
    """
    # Local import: students.promotion lazily imports this module's split
    # helpers, so the reverse edge must stay inside the function body.
    from ..promotion import latest_promotion_year

    promo_year = latest_promotion_year(school)
    if promo_year is None or (year is not None and int(year) >= promo_year):
        qs = Student.all_objects.filter(
            school=school, class_name=grade, is_active=True,
        )
        if streams is not None:
            qs = qs.filter(stream__in=list(streams))
        return qs
    if not ids:
        return Student.all_objects.none()
    return Student.all_objects.filter(school=school, id__in=set(ids))


def latest_summary_perf(school, grade_name, student_ids=None):
    """``{student_id: total_marks}`` from each learner's NEWEST ExamSummary.

    Uses whichever (year, term) actually exists instead of assuming
    "Term 3 of the current year" — that assumption silently scored every
    learner 0 between the January rollover and the first Term 3 exam.

    ``grade_name`` is only applied when ``student_ids`` is omitted: callers
    that pass ids already scope the cohort, and a grade filter would hide the
    summaries a learner earned before being promoted into this grade.
    """
    qs = ExamSummary.all_objects.filter(school=school)
    if student_ids is not None:
        qs = qs.filter(student_id__in=student_ids)
    elif grade_name:
        qs = qs.filter(Q(class_name=grade_name) | Q(student__class_name=grade_name))
    best = {}
    for sid, term, year, total in qs.values_list(
        'student_id', 'term', 'year', 'total_marks'
    ):
        rank = (year, _TERM_NUM.get(term, 0))
        if sid not in best or rank > best[sid][0]:
            best[sid] = (rank, total)
    return {sid: val[1] for sid, val in best.items()}


def balanced_stream_split(items, stream_names):
    """Snake-draft distribution of learners across streams (gender + performance).

    Shared by Classes → Split Streams and the New-Year promotion wizard so both
    produce identical, balanced cohorts. ``items`` are dicts with
    id/gender/name/total_marks. Returns ``(groups, stats)`` where ``groups``
    maps stream name → [student ids] and ``stats`` maps stream name →
    ``{'boys': n, 'girls': n, 'perf': total}``.

    The snake pattern (1→2→3→3→2→1) keeps each gender's top performers spread
    evenly instead of piling them into the first stream.
    """
    names = list(stream_names)
    n = len(names)
    groups = {name: [] for name in names}
    stats = {name: {'boys': 0, 'girls': 0, 'perf': 0} for name in names}
    if n == 0:
        return groups, stats

    def _sorted(gender):
        return sorted(
            (s for s in items if (s.get('gender') or 'Not Specified') == gender),
            key=lambda x: (-x.get('total_marks', 0), x.get('name', ''), x.get('id', 0)),
        )

    boys = _sorted('Male')
    girls = _sorted('Female')
    other = [
        s for s in items
        if (s.get('gender') or 'Not Specified') not in ('Male', 'Female')
    ]
    other.sort(key=lambda x: (-x.get('total_marks', 0), x.get('name', ''), x.get('id', 0)))

    def snake_distribute(items_list, gender_key):
        reverse = False
        idx = 0
        while idx < len(items_list):
            for pos in range(n):
                if idx >= len(items_list):
                    break
                stream_idx = pos if not reverse else n - 1 - pos
                sname = names[stream_idx]
                groups[sname].append(items_list[idx]['id'])
                stats[sname]['perf'] += items_list[idx].get('total_marks', 0)
                stats[sname]['boys' if gender_key == 'Male' else 'girls'] += 1
                idx += 1
            reverse = not reverse

    snake_distribute(boys, 'Male')
    snake_distribute(girls, 'Female')
    for i, s in enumerate(other):
        sname = names[i % n]
        groups[sname].append(s['id'])
        stats[sname]['perf'] += s.get('total_marks', 0)
    return groups, stats


def form_field_edited(request, key, current):
    """True only when the user ACTUALLY changed this field in the form.

    Edit forms embed ``__orig_<key>`` hidden markers holding the value the
    form was rendered with. Posted == marker means the user never touched
    the input — so it must NOT be written back (a stale page can never
    revert newer data edited elsewhere, and a signature-only save can never
    rewrite untouched demographics). Falls back to comparing against the
    current DB value when the marker is missing (old cached template)."""
    if key not in request.POST:
        return False
    posted = request.POST.get(key) or ''
    orig = request.POST.get('__orig_' + key)
    if orig is None:
        return posted.strip() != (current or '').strip()
    return posted.strip() != (orig or '').strip()


# ── Signature image decoding: HEIC/HEIF (what Android cameras actually
# write, often renamed .jpg) is supported via pillow-heif. Registered once,
# lazily; every decode path calls _ensure_heif() first. ────────────────────
_HEIF_OK = None


def _ensure_heif():
    """Register pillow-heif's HEIC/HEIF decoders with Pillow (once)."""
    global _HEIF_OK
    if _HEIF_OK is None:
        try:
            from pillow_heif import register_heif_opener
            register_heif_opener()
            _HEIF_OK = True
        except Exception:
            _HEIF_OK = False
    return _HEIF_OK


SIGNATURE_ALLOWED_EXTENSIONS = {'.png', '.jpg', '.jpeg', '.webp', '.gif', '.heic', '.heif'}
# Mobile OS/browsers report odd JPEG aliases (image/pjpeg from Android,
# image/x-citrix-jpeg from Windows/iPhone) for perfectly valid .jpg files.
SIGNATURE_ALLOWED_CONTENT_TYPES = {
    'image/png', 'image/jpeg', 'image/jpg', 'image/webp', 'image/gif',
    'image/pjpeg', 'image/x-citrix-jpeg', 'image/x-jpeg', 'image/jpe',
    'image/heic', 'image/heif', 'image/heic-sequence', 'image/heif-sequence',
    'image/avif',
}
SIGNATURE_MAX_BYTES = 5 * 1024 * 1024

# ── Signature geometry: ONE definition shared by every render path ────────
# The card's signature zone is 174x54 px (29:9). Every stored signature is
# composited onto a canvas of that SAME aspect, so a single CSS width
# produces one correct size on screen, in the print popup, in the
# individual PDF and in the bulk WeasyPrint PDF — no path can drift, and a
# portrait signature can never blow the box up while a wide one shrinks to
# a sliver. Keep these four numbers and the .rc-signature-img CSS rules in
# report-card.css / print-shared.css / print-weasyprint.css /
# report_card.html / report_card_print.html / report_card_print_css.html
# in step (tests/test_signature.py asserts they match).
SIGNATURE_BOX_W = 174
SIGNATURE_BOX_H = 54
SIGNATURE_CANVAS_W = 870          # 29:9 exactly — 5x the display box
SIGNATURE_CANVAS_H = 270          # so print stays sharp after upscaling
SIGNATURE_INK_FILL = 0.94         # ink occupies up to 94% of the canvas


def validate_signature_upload(file, label='Signature',
                              hint='draw your signature instead (always works)'):
    """Server-side guard for signature/photo uploads. Model validators do NOT
    run on a plain save(), so every upload endpoint must call this. Web-safe
    formats only — browsers and WeasyPrint cannot render HEIC. Returns an
    error message, or None when the file is acceptable.

    Three gates, in order: extension/content-type, magic-byte sniff, and a
    real Pillow decode (HEIC-aware). The decode probe is what guarantees a
    damaged or fake file can NEVER reach storage — a file that passed the
    first two gates but cannot be opened would otherwise be stored raw and
    show up broken on every report card forever.

    ``label``/``hint`` let the same three gates word their messages for
    school logos and staff photos; defaults keep the signature wording."""
    if not file:
        return f'No {label.lower()} file received.'
    if file.size > SIGNATURE_MAX_BYTES:
        return f'{label} image is too large ({file.size // (1024 * 1024)}MB). Maximum allowed is 5MB.'
    name = (getattr(file, 'name', '') or '').lower()
    ext = '.' + name.rsplit('.', 1)[-1] if '.' in name else ''
    if ext not in SIGNATURE_ALLOWED_EXTENSIONS:
        return f'{label} must be a JPG, PNG, WEBP, GIF or HEIC image.'
    ctype = (getattr(file, 'content_type', '') or '').lower()
    if ctype and ctype not in SIGNATURE_ALLOWED_CONTENT_TYPES and not ctype.startswith('image/'):
        return f'{label} must be a JPG, PNG, WEBP, GIF or HEIC image.'
    # Sniff magic bytes: mobile galleries often hand back HEIC (or other
    # formats) named .jpg with a matching content type. Extension checks
    # pass, but the image can never be decoded or printed on a report card,
    # so reject it HERE with a clear message instead of saving a broken file.
    try:
        pos = file.tell()
        header = file.read(16)
        file.seek(pos)
    except Exception:
        return None  # non-seekable stream: trust extension/content-type checks
    if header and not _is_web_safe_image(header):
        return ('This file is not really a JPG, PNG, WEBP or GIF image '
                '(it may be HEIC or another unsupported format). '
                f'Please choose a JPG or PNG photo of the {label.lower()}.')
    # Final authority: Pillow must actually decode it (HEIC included).
    # NOTE: never Image.close() here — for PNG it closes OUR upload stream,
    # breaking the raw/clean decodes that reuse this same file afterwards.
    # We load fully, then detach the fp so nothing can close it.
    damaged = ('This image file is damaged or not a real image. '
               f'Take a new photo, choose a JPG/PNG — or {hint}.')
    try:
        from PIL import Image as _ProbeImage
        _ensure_heif()
        try:
            file.seek(0)
        except Exception:
            pass
        probe = _ProbeImage.open(file)
        probe.load()
        probe.fp = None  # detach: dropping the image must not close `file`
    except Exception:
        try:
            file.seek(0)
        except Exception:
            pass
        return damaged
    try:
        file.seek(0)
        return None
    except Exception:
        return damaged  # stream unusable downstream — reject rather than break


def _is_web_safe_image(header: bytes) -> bool:
    """True when the file header matches a format browsers/printers render —
    or one Pillow converts FOR us. HEIC/HEIF is the format Android cameras
    actually write (frequently renamed .jpg); it is accepted only when the
    pillow-heif decoder is available, because the clean pipeline converts it
    to a PNG for report cards."""
    if header[:8] == b'\x89PNG\r\n\x1a\n':
        return True
    if header[:3] == b'\xff\xd8\xff':  # JPEG / JPEG-EXT
        return True
    if header[:6] in (b'GIF87a', b'GIF89a'):
        return True
    if header[:4] == b'RIFF' and header[8:12] == b'WEBP':
        return True
    if len(header) >= 12 and header[4:8] == b'ftyp':
        brand = header[8:12]
        if brand in (b'avif', b'avis'):
            return True  # Pillow >= 11.3 decodes AVIF natively (we run 12.x)
        if brand in (b'heic', b'heix', b'hevc', b'hevx', b'mif1', b'msf1',
                     b'heif', b'heis', b'heim', b'heix'):
            return _ensure_heif()
    return False


def signature_raw_data_url(file, max_w=760):
    """Server-decoded preview of the ORIGINAL upload as a PNG data URL.

    The browser never has to decode the file bytes itself — Pillow (with
    HEIF support) does it here — so the 'original photo' compare view and
    fallback previews render even when the phone's file is HEIC or another
    format the browser cannot display. Fast: single downscale + PNG."""
    import base64
    from io import BytesIO
    from PIL import Image, ImageOps

    _ensure_heif()
    try:
        file.seek(0)
    except Exception:
        pass
    img = Image.open(file)
    img = ImageOps.exif_transpose(img)
    if img.mode in ('RGBA', 'LA', 'PA') or (img.mode == 'P' and 'transparency' in img.info):
        img = img.convert('RGBA')
        bg = Image.new('RGBA', img.size, (255, 255, 255, 255))
        bg.alpha_composite(img)
        img = bg.convert('RGB')
    elif img.mode != 'RGB':
        img = img.convert('RGB')
    if img.width > max_w:
        s = max_w / img.width
        img = img.resize(
            (max_w, max(1, round(img.height * s))),
            getattr(Image, 'Resampling', Image).LANCZOS,
        )
    buf = BytesIO()
    img.save(buf, format='PNG', optimize=True)
    b64 = base64.b64encode(buf.getvalue()).decode('ascii')
    return f'data:image/png;base64,{b64}'


def discard_media_file(name):
    """Best-effort removal of a replaced or cleared upload from storage, so
    signature swaps never accumulate orphaned files."""
    if not name:
        return
    try:
        from django.core.files.storage import default_storage
        if default_storage.exists(name):
            default_storage.delete(name)
    except Exception:
        pass


def _signature_connected_components(mask):
    """Label 8-connected ink regions in a boolean mask.

    Returns a list of ``(area, (miny, minx, maxy, maxx))`` tuples. Scanline
    run-length + union-find: runs are extracted per row with numpy (vectorised)
    and merged with a union-find over runs only — never per-pixel Python work,
    so a noisy multi-megapixel phone photo stays in the milliseconds range."""
    h, w = mask.shape
    if not mask.any():
        return []
    parent = {}

    def _find(a):
        root = a
        while parent[root] != root:
            root = parent[root]
        while parent[a] != root:
            parent[a], a = root, parent[a]
        return root

    def _union(a, b):
        ra, rb = _find(a), _find(b)
        if ra != rb:
            parent[rb] = ra

    stats = {}  # root -> [area, miny, minx, maxy, maxx]
    prev_runs = []  # [(x0, x1, label)] for the previous row
    next_label = 0
    mask_u8 = mask.astype(np.uint8)
    for y in range(h):
        row = mask_u8[y]
        if not row.any():
            prev_runs = []
            continue
        padded = np.zeros(w + 2, dtype=np.int8)
        padded[1:-1] = row
        edges = np.diff(padded)
        starts = np.flatnonzero(edges == 1)
        ends = np.flatnonzero(edges == -1) - 1
        runs = []
        pi = 0
        n_prev = len(prev_runs)
        for x0, x1 in zip(starts.tolist(), ends.tolist()):
            next_label += 1
            parent[next_label] = next_label
            # Merge with overlapping runs from the previous row (8-connected:
            # overlap by 1px counts, matching the old BFS neighbourhood).
            while pi < n_prev and prev_runs[pi][1] < x0 - 1:
                pi += 1
            pj = pi
            while pj < n_prev and prev_runs[pj][0] <= x1 + 1:
                _union(next_label, prev_runs[pj][2])
                pj += 1
            runs.append((x0, x1, next_label))
            area = x1 - x0 + 1
            st = stats.get(next_label)
            if st is None:
                stats[next_label] = [area, y, x0, y, x1]
            else:
                st[0] += area
                if y < st[1]:
                    st[1] = y
                if x0 < st[2]:
                    st[2] = x0
                if y > st[3]:
                    st[3] = y
                if x1 > st[4]:
                    st[4] = x1
        prev_runs = runs
    merged = {}
    for lab, st in stats.items():
        r = _find(lab)
        m = merged.get(r)
        if m is None:
            merged[r] = st
        else:
            m[0] += st[0]
            if st[1] < m[1]:
                m[1] = st[1]
            if st[2] < m[2]:
                m[2] = st[2]
            if st[3] > m[3]:
                m[3] = st[3]
            if st[4] > m[4]:
                m[4] = st[4]
    return [(st[0], (st[1], st[2], st[3], st[4])) for st in merged.values()]


def _filter_signature_ink(mask, border_margin=3):
    """Keep signature strokes; drop specks, stray text, and paper-edge rings.

    A phone photo of a sheet on a desk often leaves a hollow "frame" of ink
    around the paper edge. That ring is not a signature, and if it were kept
    it would become the 'core' that every threshold is measured against,
    breaking the rest of the filter. A ring is identified as a low-fill
    component whose bounding box encloses other solid ink. Stray printed text
    (dates, page numbers) sits near the signature but is far shorter than its
    strokes, so anything that is not itself a dominant stroke must show
    signature-like height to survive."""
    comps = _signature_connected_components(mask)
    if not comps:
        return mask
    h, w = mask.shape

    fills = []
    for area, (miny, minx, maxy, maxx) in comps:
        bh = maxy - miny + 1
        bw = maxx - minx + 1
        fills.append(area / float(bh * bw))

    def _encloses(a, b):
        return (a[0] <= b[0] and a[1] <= b[1]
                and a[2] >= b[2] and a[3] >= b[3] and tuple(a) != tuple(b))

    ring = set()
    for i, (area, bi) in enumerate(comps):
        if fills[i] >= 0.06:
            continue
        touches = (bi[0] <= border_margin or bi[1] <= border_margin
                   or bi[2] >= h - 1 - border_margin or bi[3] >= w - 1 - border_margin)
        for j, (area2, bj) in enumerate(comps):
            if i == j or fills[j] < 0.05 or area2 < 30:
                continue
            if _encloses(bi, bj):
                ring.add(i)
                break
        else:
            # Hollow AND flush with the photo edge -> background rim.
            if touches and fills[i] < 0.03:
                ring.add(i)

    interior = [c for idx, c in enumerate(comps) if idx not in ring]
    if not interior:
        interior = comps
    interior.sort(key=lambda c: -c[0])
    core_area, (cminy, cminx, cmaxy, cmaxx) = interior[0]
    core_h = cmaxy - cminy + 1
    core_w = cmaxx - cminx + 1
    # Signature "zone": core bbox generously expanded. Stray text usually sits
    # outside this; a detached flourish of the same signature stays inside.
    mx = int(core_w * 0.30) + 4
    my = int(core_h * 0.55) + 4
    zone = (cminy - my, cminx - mx, cmaxy + my, cmaxx + mx)
    keep = np.zeros_like(mask, dtype=bool)
    for area, (miny, minx, maxy, maxx) in interior:
        if area < max(24, 0.03 * core_area):
            continue  # speck
        comp_h = maxy - miny + 1
        big_enough = area >= 0.12 * core_area
        cy, cx = (miny + maxy) // 2, (minx + maxx) // 2
        in_zone = (zone[0] <= cy <= zone[2]) and (zone[1] <= cx <= zone[3])
        tall_enough = comp_h >= 0.34 * core_h
        if big_enough or (in_zone and tall_enough):
            keep[miny:maxy + 1, minx:maxx + 1] |= mask[miny:maxy + 1, minx:maxx + 1]
    return keep


# ── Dashed-stroke repair ──────────────────────────────────────────────────
# A phone camera (or a screen photo) sometimes captures a signature as a
# series of disconnected DASHES: the ink is all there, but the stroke was
# broken into pieces, and the card then prints a signature that looks torn
# apart. The repair is structural, not morphological: every fragment's own
# axis (its principal direction) is measured, and two fragments are joined
# ONLY when they sit end-to-end along that axis with a short gap between
# them — which is exactly what a dash pattern looks like, and exactly what a
# letter counter, a pair of parallel strokes or a crossing is not. Bridges
# are drawn at the stroke's own width, so nothing can ever blob, and a mask
# that is already continuous comes back untouched, so a good signature can
# never be damaged by this pass.


def _bridge_dashed_strokes(ink, max_gap=None, max_angle=36.0,
                           tangent_radius=None):
    """Join a signature that was captured as separate dash fragments.

    ``ink`` is a boolean mask; the result keeps every original ink pixel and
    adds only the thin bridges needed to make the strokes continuous again.
    ``max_gap`` is the longest gap (px) that may be bridged and defaults to
    ~6% of the signature's own span, so a small signature is never welded
    together while a large one still gets its dashes joined.

    Two fragments are joined only when their facing ENDS are close and point
    at each other: the ends are located as the nearest pixel pair, and each
    end's direction is the tangent of its own stroke measured in a small
    window around that end. A dash pattern satisfies both tests by
    construction, while parallel strokes (tangents point across the gap,
    not along it), crossings and letter counters do not — so nothing blobs.

    Returns the input unchanged when the mask is already continuous."""
    if ink is None or not ink.any():
        return ink
    try:
        from scipy import ndimage
        from scipy.spatial import cKDTree
        from PIL import Image, ImageDraw
    except ImportError:
        return ink  # no labeller available: keep the upload as captured

    structure = np.ones((3, 3), dtype=bool)
    ys_all, xs_all = np.nonzero(ink)
    span = max(int(xs_all.max() - xs_all.min() + 1),
               int(ys_all.max() - ys_all.min() + 1))
    total = int(ink.sum())
    if max_gap is None:
        max_gap = float(min(56, max(8, round(span * 0.12))))
    min_area = max(10, int(total * 0.004))
    # Window for a local tangent: big enough to average the stroke's own
    # direction, small enough that a crossing 10px away cannot pollute it.
    radius = tangent_radius if tangent_radius else max(8, int(round(span * 0.02)))

    def _axis(yy, xx):
        """Principal direction of a pixel set: (dy, dx), (length, width)."""
        dy = yy - yy.mean()
        dx = xx - xx.mean()
        cyy = float((dy * dy).mean())
        cxx = float((dx * dx).mean())
        cyx = float((dy * dx).mean())
        half = (cyy + cxx) / 2.0
        root = np.sqrt(max(0.0, half * half - (cyy * cxx - cyx * cyx)))
        l1 = half + root
        l2 = max(half - root, 1e-9)
        if abs(cyx) > 1e-9:
            vy, vx = l1 - cxx, cyx
        else:
            vy, vx = (1.0, 0.0) if cyy >= cxx else (0.0, 1.0)
        norm = float(np.hypot(vy, vx)) or 1.0
        return (vy / norm, vx / norm), (4.0 * np.sqrt(l1), 4.0 * np.sqrt(l2))

    out = ink
    for _ in range(10):
        labels, _n = ndimage.label(out, structure=structure)
        comps = []
        for i, sl in enumerate(ndimage.find_objects(labels), start=1):
            if sl is None:
                continue
            sub = labels[sl] == i
            if int(sub.sum()) < min_area:
                continue
            yy, xx = np.nonzero(sub)
            yy = yy + sl[0].start
            xx = xx + sl[1].start
            axis, dims = _axis(yy, xx)
            comps.append({
                'y': yy, 'x': xx,
                'cy': float(yy.mean()), 'cx': float(xx.mean()),
                'y0': sl[0].start, 'x0': sl[1].start,
                'y1': sl[0].stop, 'x1': sl[1].stop,
                'axis': axis, 'dims': dims,
            })
        if len(comps) < 2:
            break

        cy = np.array([c['cy'] for c in comps])
        cx = np.array([c['cx'] for c in comps])
        y0 = np.array([c['y0'] for c in comps], dtype=float)
        x0 = np.array([c['x0'] for c in comps], dtype=float)
        y1 = np.array([c['y1'] for c in comps], dtype=float)
        x1 = np.array([c['x1'] for c in comps], dtype=float)
        # Cheap prefilter: distance between the fragments' bounding boxes.
        gdy = np.maximum(np.maximum(y0[None, :] - y1[:, None],
                                    y0[:, None] - y1[:, None]), 0.0)
        gdx = np.maximum(np.maximum(x0[None, :] - x1[:, None],
                                    x0[:, None] - x1[:, None]), 0.0)
        pairs = np.argwhere(np.triu(np.ones((len(comps), len(comps)), bool), 1)
                            & (np.hypot(gdy, gdx) <= max_gap))
        if pairs.size == 0:
            break

        bridges = []
        cos_limit = np.cos(np.radians(max_angle))
        for i, j in pairs:
            A, B = comps[i], comps[j]
            # The TRUE nearest pair of pixels between the two fragments.
            # Measuring against the other fragment's centroid instead would
            # pick a point in the middle of a long curved stroke and then
            # report a gap — and a tangent — that describe a crossing rather
            # than the facing ends.
            pts_a = np.column_stack([A['y'], A['x']])
            pts_b = np.column_stack([B['y'], B['x']])
            dists, kb = cKDTree(pts_b).query(pts_a, k=1)
            k = int(np.argmin(dists))
            ay, ax = int(pts_a[k, 0]), int(pts_a[k, 1])
            by, bx = int(pts_b[int(kb[k]), 0]), int(pts_b[int(kb[k]), 1])
            vy, vx = float(by - ay), float(bx - ax)
            gap = float(np.hypot(vy, vx))
            if gap > max_gap or gap < 1.0:
                continue
            uy, ux = vy / gap, vx / gap

            def _tangent(comp, py, px):
                dy = comp['y'] - py
                dx = comp['x'] - px
                win = (dy * dy + dx * dx) <= radius * radius
                if int(win.sum()) < 6:
                    return None, None
                axis, dims = _axis(dy[win], dx[win])
                return axis, dims

            ta, da = _tangent(A, ay, ax)
            tb, db = _tangent(B, by, bx)
            if ta is None or tb is None:
                continue
            # A hairline crack (a single missing pixel column) is closed on
            # sight: it is an antialiasing artefact of the capture, and no
            # letterform leaves a deliberate 3px hole BETWEEN two fragments.
            hairline = gap <= 3.0
            # Otherwise both strokes must run along the gap: tangents are
            # undirected, so only the alignment of the line matters. Strokes
            # that run ACROSS the gap are parallel strokes, crossings or the
            # two sides of a counter — never a dash break.
            if not (hairline or abs(ta[0] * uy + ta[1] * ux) >= cos_limit):
                continue
            if not (hairline or abs(tb[0] * uy + tb[1] * ux) >= cos_limit):
                continue
            width = min(da[1], db[1])
            bridges.append((gap, ay, ax, by, bx, width))

        if not bridges:
            break
        bridges.sort(key=lambda b: b[0])
        drawn = Image.new("1", (out.shape[1], out.shape[0]), 0)
        pen = ImageDraw.Draw(drawn)
        for gap, ay, ax, by, bx, width in bridges[:80]:
            pen.line([(ax, ay), (bx, by)], fill=1,
                     width=max(3, min(int(round(width)), 14)))
        out = out | np.asarray(drawn, dtype=bool)
    return out if out.any() else ink


def _premium_signature_image(file, target_w=SIGNATURE_CANVAS_W,
                             target_h=SIGNATURE_CANVAS_H, max_upscale=8.0):
    """Full premium clean: returns the signature on a fixed transparent canvas.

    Pipeline: EXIF-correct rotation, flatten transparency onto white, cap the
    working size so component analysis stays fast, flood-fill the desk/backdrop
    to white from each frame corner (area guards protect signature ink), Otsu
    paper-vs-ink level stretch, second flood pass, connected-component ink
    filtering to drop specks/stray text/paper rings, an anti-aliased alpha
    ramp so the ink sits on the card like real pen (no white sticker box),
    a tight crop on the surviving ink, then the ink is fitted into a FIXED
    canvas (SIGNATURE_CANVAS_W x SIGNATURE_CANVAS_H) and centred.

    The fixed canvas is what makes the card's size trustworthy: every stored
    signature has identical dimensions and the card's CSS box is the only
    thing that decides display size. Before this, the tight crop was stored
    as-is, so a portrait signature and a wide one shared one CSS height and
    rendered at wildly different visual weights (60px wide vs 378px wide).

    An unsharp pass keeps tiny signatures crisp at the card's display size.
    Raises on failure so callers can fall back to the original file."""
    from PIL import Image, ImageOps, ImageDraw, ImageChops, ImageFilter

    _ensure_heif()
    file.seek(0)
    img = Image.open(file)
    img = ImageOps.exif_transpose(img)
    if img.mode in ("RGBA", "LA", "PA") or (img.mode == "P" and "transparency" in img.info):
        img = img.convert("RGBA")
        bg = Image.new("RGBA", img.size, (255, 255, 255, 255))
        bg.alpha_composite(img)
        img = bg.convert("RGB")
    elif img.mode != "RGB":
        img = img.convert("RGB")

    cap = 900
    if max(img.size) > cap:
        s = cap / max(img.size)
        img = img.resize(
            (max(1, round(img.width * s)), max(1, round(img.height * s))),
            getattr(Image, "Resampling", Image).BILINEAR,
        )

    def _whiten_border(image, thresh, min_frac, dark_min_frac):
        """Flood the background colour outward from the 4 corners to pure
        white. The area guard protects signature ink: a dark flood is
        accepted only when it covers a large share of the frame (a desk),
        a light flood only past a small share (paper/shadow).

        Floods run on a tiny thumbnail (PIL floodfill is pure Python and
        would take minutes at full resolution on a phone photo); the
        accepted region is mapped back and applied vectorised. Flood
        semantics are preserved — each corner sees the image as updated
        by the previous corners."""
        tw = 240
        th = max(1, round(image.height * tw / image.width))
        resample = getattr(Image, "Resampling", Image)
        for xy_full in ((0, 0), (image.width - 1, 0),
                        (0, image.height - 1), (image.width - 1, image.height - 1)):
            thumb = image.resize((tw, th), resample.NEAREST)
            area = tw * th or 1
            xy = (0 if xy_full[0] == 0 else tw - 1,
                  0 if xy_full[1] == 0 else th - 1)
            seed = thumb.getpixel(xy)
            lum = (seed[0] * 299 + seed[1] * 587 + seed[2] * 114) // 1000
            trial = thumb.copy()
            ImageDraw.floodfill(trial, xy, (255, 255, 255), thresh=thresh)
            diff = ImageChops.difference(thumb, trial).convert("L")
            diff = diff.point(lambda p: 255 if p else 0)
            frac = diff.histogram()[255] / area if diff.getbbox() else 0.0
            if frac < (dark_min_frac if lum < 150 else min_frac):
                continue
            changed = np.asarray(diff, dtype=np.uint8) > 0
            mask = np.asarray(
                Image.fromarray(changed.astype(np.uint8) * 255).resize(
                    image.size, resample.NEAREST),
                dtype=np.uint8) > 0
            arr = np.asarray(image, dtype=np.uint8).copy()
            arr[mask] = 255
            image = Image.fromarray(arr, "RGB")
        return image

    img = _whiten_border(img, 80, 0.03, 0.25)

    # Otsu: split paper vs ink bimodally, then map each mode's mean so paper
    # becomes pure white and ink deepens - far more reliable than fixed
    # percentiles when the signature is small on the page.
    lum = img.convert("L")
    hist = lum.histogram()
    hist[255] = 0  # exclude exact white (already-flooded background)
    total = sum(hist)
    weighted = sum(i * n for i, n in enumerate(hist)) if total >= 200 else 0
    sum_b, w_b, best_t, best_var = 0, 0, 0, -1.0
    if total >= 200:
        for t in range(256):
            w_b += hist[t]
            if w_b == 0:
                continue
            w_f = total - w_b
            if w_f == 0:
                break
            sum_b += t * hist[t]
            m_b = sum_b / w_b
            m_f = (weighted - sum_b) / w_f
            var = w_f * w_b * (m_b - m_f) ** 2
            if var > best_var:
                best_var, best_t = var, t
    below = sum(hist[:best_t]) or 0
    above = total - below
    black = (sum(i * hist[i] for i in range(best_t)) / below) if below else 0.0
    white = (sum(i * hist[i] for i in range(best_t, 256)) / above) if above else 255.0
    if total >= 200 and white - black >= 30:
        scale = 255.0 / (white - black)

        def _map(v):
            mapped = max(0, min(255, int((v - black) * scale)))
            return 255 if mapped >= 220 else mapped

        lut = [_map(v) for v in range(256)]
        img = Image.merge("RGB", [band.point(lut) for band in img.split()])

    img = _whiten_border(img, 45, 0.01, 0.03)

    lum_arr = np.asarray(img.convert("L"), dtype=np.uint8)
    base_ink = lum_arr < 205
    ink = base_ink
    # Rejoin dashes BEFORE the component filter. While the strokes are still
    # fragments, the filter measures every dash on its own and throws away
    # the small ones — which only makes a broken signature more broken.
    ink = _bridge_dashed_strokes(ink)
    ink = _filter_signature_ink(ink)
    if not ink.any():
        ink = base_ink

    # Anti-aliased alpha from luminance (dark ink -> opaque, white -> clear),
    # hard-zeroed wherever component filtering rejected the pixel.
    lum_f = lum_arr.astype(np.float32)
    alpha = np.clip((245.0 - lum_f) * (255.0 / 165.0), 0, 255)
    alpha[~ink] = 0.0
    # The dash-repair's bridges sit on WHITE PAPER in the photograph, so this
    # ramp would hand them an alpha of ~0 and silently erase every bridge —
    # the signature would come straight back out dashed, and the whole repair
    # would be a no-op. Paint the added pixels at the pen's own core opacity
    # (measured from the ink that was really photographed) so a bridge is
    # indistinguishable from the stroke it rejoins.
    added = ink & ~base_ink
    if added.any():
        real = alpha[base_ink & (alpha >= 26)]
        core = float(np.percentile(real, 90)) if real.size else 245.0
        alpha[added] = max(core, 26.0)
    alpha[alpha < 26] = 0.0  # suppress faint haze that survives the ramp

    out = Image.fromarray(
        np.dstack([np.asarray(img, dtype=np.uint8), alpha.astype(np.uint8)]),
        "RGBA",
    )

    # Tight crop on the surviving ink.
    bbox = out.getchannel("A").point(lambda p: 255 if p > 8 else 0).getbbox()
    if bbox:
        pad = 6
        out = out.crop((
            max(0, bbox[0] - pad), max(0, bbox[1] - pad),
            min(out.width, bbox[2] + pad), min(out.height, bbox[3] + pad),
        ))

    resample = getattr(Image, "Resampling", Image).LANCZOS
    # Fit the ink inside the fixed canvas (a small margin keeps it from
    # touching the card's rule line), then composite it centred.
    fill_w = max(1, int(target_w * SIGNATURE_INK_FILL))
    fill_h = max(1, int(target_h * SIGNATURE_INK_FILL))
    scale = min(fill_w / out.width, fill_h / out.height, max_upscale)
    if abs(scale - 1.0) > 0.02:
        out = out.resize(
            (max(1, round(out.width * scale)), max(1, round(out.height * scale))),
            resample,
        )
        if scale > 1.0:
            out = out.filter(ImageFilter.UnsharpMask(radius=2, percent=110, threshold=3))
    # Never let rounding leave the ink outside the canvas.
    if out.width > target_w or out.height > target_h:
        s2 = min(target_w / out.width, target_h / out.height)
        out = out.resize(
            (max(1, round(out.width * s2)), max(1, round(out.height * s2))),
            resample,
        )
    canvas = Image.new("RGBA", (target_w, target_h), (0, 0, 0, 0))
    canvas.alpha_composite(
        out, ((target_w - out.width) // 2, (target_h - out.height) // 2)
    )
    return canvas


def polish_signature_upload(file, teacher_pk=None):
    """Clean an accepted signature for professional presentation on report
    cards. Runs the premium pipeline (see ``_premium_signature_image``) and
    returns an optimized transparent PNG ContentFile.

    Failure ladder — an upload can never be lost AND a non-renderable file
    can never be stored:
      1. premium clean            → transparent, cropped, denoised PNG
      2. clean failed but Pillow can decode it → straight re-encode as PNG
         (HEIC/odd JPEGs become web-safe PNGs report cards can print)
      3. Pillow can't decode at all (should be impossible: validation
         sniffed the magic bytes) → original file returned untouched."""
    try:
        import time as _time
        import uuid as _uuid
        from io import BytesIO
        from PIL import Image
        from django.core.files.base import ContentFile

        img = _premium_signature_image(file)
        buf = BytesIO()
        img.save(buf, format="PNG", optimize=True)
        # uuid suffix: two uploads in the same second must never collide,
        # or Django storage renames the second file and the old-file cleanup
        # comparison gets confused, leaving orphans on disk.
        name = f"signature_{teacher_pk or 'x'}_{int(_time.time())}_{_uuid.uuid4().hex[:8]}.png"
        return ContentFile(buf.getvalue(), name=name)
    except Exception:
        pass
    # Ladder step 2: re-encode whatever Pillow CAN open as web-safe PNG.
    try:
        import time as _time
        import uuid as _uuid
        from io import BytesIO
        from PIL import Image, ImageOps
        from django.core.files.base import ContentFile

        _ensure_heif()
        file.seek(0)
        raw = Image.open(file)
        raw = ImageOps.exif_transpose(raw)
        if raw.mode in ('RGBA', 'LA', 'PA') or (raw.mode == 'P' and 'transparency' in raw.info):
            raw = raw.convert('RGBA')
            bg = Image.new('RGBA', raw.size, (255, 255, 255, 255))
            bg.alpha_composite(raw)
            raw = bg.convert('RGB')
        elif raw.mode != 'RGB':
            raw = raw.convert('RGB')
        buf = BytesIO()
        raw.save(buf, format='PNG', optimize=True)
        name = f"signature_{teacher_pk or 'x'}_{int(_time.time())}_{_uuid.uuid4().hex[:8]}.png"
        return ContentFile(buf.getvalue(), name=name)
    except Exception:
        pass
    # Ladder step 3: nothing decodable — return the original untouched.
    try:
        file.seek(0)
    except Exception:
        pass
    return file


def save_school_signature(school, upload):
    """Validate, clean, store and persist a headteacher signature.

    Always used for School.headteacher_signature writes. Guarantees:
      * rejects oversized / wrong-format uploads with a clear message
      * old file is removed from storage (no orphan pile-up)
      * premium clean pipeline produces a tight transparent PNG
      * School object cache is dropped so the next request sees the new file
      * returns (error_message, signature_url) — never raises

    Callers must not re-assign school.headteacher_signature themselves.
    """
    from ..school_scope import invalidate_school_cache

    if not school:
        return 'School context is required.', ''
    if not upload:
        return 'No signature file received.', ''

    err = validate_signature_upload(upload)
    if err:
        return err, ''

    old_name = (school.headteacher_signature.name if school.headteacher_signature else '') or ''

    try:
        polished = polish_signature_upload(upload, school.pk)
        school.headteacher_signature = polished
        school.save(update_fields=['headteacher_signature'])
    except Exception:
        # Restore any half-assigned state so a failed save never blanks
        # a previously working signature.
        try:
            school.refresh_from_db()
        except Exception:
            pass
        return 'Could not save the signature image. Please try again.', ''

    # Drop the old file only after a successful save so a crash mid-save
    # never loses the only copy of the previous signature.
    if old_name:
        discard_media_file(old_name)

    # Belt-and-braces: the post_save signal already clears this, but the
    # middleware cache may still hold the pre-save instance within this
    # same process if the signal ran before we set the field on a
    # different identity. Clear again and refresh in memory.
    invalidate_school_cache(school.pk)
    try:
        school.refresh_from_db()
    except Exception:
        pass

    url = ''
    try:
        if school.headteacher_signature:
            url = school.headteacher_signature.url
    except Exception:
        url = ''
    return None, url


def clear_school_signature(school):
    """Remove the headteacher signature completely — field and file.

    ``save_school_signature`` can only ever replace, so a school that no
    longer wants a printed signature had no way to switch one off. Returns
    None on success or an error message; never raises."""
    from ..school_scope import invalidate_school_cache

    if not school:
        return 'School context is required.'
    if not school.headteacher_signature:
        return None
    old_name = (school.headteacher_signature.name or '') if school.headteacher_signature else ''
    school.headteacher_signature = None
    try:
        school.save(update_fields=['headteacher_signature'])
    except Exception:
        try:
            school.refresh_from_db()
        except Exception:
            pass
        return 'Could not remove the signature. Please try again.'
    if old_name:
        discard_media_file(old_name)
    invalidate_school_cache(school.pk)
    try:
        school.refresh_from_db()
    except Exception:
        pass
    return None


# ── School logo / staff photo ─────────────────────────────────────────────
# These never go through the signature ink pipeline (a logo must keep its
# colours), but they DO need the same three guarantees: validated input,
# a bounded, web-safe stored file, and no orphan left behind on replace.
PHOTO_MAX_SIDE = 1600
PHOTO_ALLOWED_EXTENSIONS = {'.png', '.jpg', '.jpeg', '.webp'}


def polish_photo_upload(file, prefix='image', max_side=PHOTO_MAX_SIDE):
    """Normalise a school logo or staff photo for storage.

    EXIF-correct, downscale to ``max_side`` on the longest side, drop a
    decorative/monochrome alpha channel only when it carries no real
    transparency, and re-encode as PNG (real transparency) or JPEG
    (everything else) so the browser and WeasyPrint both render it.

    Returns a ContentFile with a collision-proof name, or the original
    file untouched if Pillow cannot decode it — the caller's validation
    has usually already rejected that case."""
    import time as _time
    import uuid as _uuid
    from io import BytesIO
    from PIL import Image, ImageOps
    from django.core.files.base import ContentFile

    _ensure_heif()
    try:
        file.seek(0)
    except Exception:
        pass
    try:
        img = Image.open(file)
        img.load()
        img = ImageOps.exif_transpose(img)
        has_alpha = (img.mode in ('RGBA', 'LA', 'PA')
                     or (img.mode == 'P' and 'transparency' in img.info))
        if has_alpha:
            img = img.convert('RGBA')
            # Only keep the alpha channel when pixels are genuinely
            # transparent; a flattened photo padded with opaque white
            # would otherwise be stored as a much larger PNG.
            keep_alpha = img.getchannel('A').getextrema()[0] < 250
        else:
            img = img.convert('RGB')
            keep_alpha = False
        if max(img.size) > max_side:
            s = max_side / max(img.size)
            img = img.resize(
                (max(1, round(img.width * s)), max(1, round(img.height * s))),
                getattr(Image, 'Resampling', Image).LANCZOS,
            )
        buf = BytesIO()
        if keep_alpha:
            img.save(buf, format='PNG', optimize=True)
            ext = '.png'
        else:
            img.convert('RGB').save(buf, format='JPEG', quality=88, optimize=True)
            ext = '.jpg'
        name = f'{prefix}_{int(_time.time())}_{_uuid.uuid4().hex[:8]}{ext}'
        return ContentFile(buf.getvalue(), name=name)
    except Exception:
        return file


def polish_signature_preview(file):
    """Run the premium clean and return ``(data_url, width, height)`` for a
    live preview, without touching storage. Uses the exact same pipeline as
    ``polish_signature_upload`` so what the user previews is what is saved.
    Raises on failure; callers fall back to showing the raw upload."""
    import base64
    from io import BytesIO
    from PIL import Image

    img = _premium_signature_image(file)
    buf = BytesIO()
    img.save(buf, format="PNG", optimize=True)
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    return f"data:image/png;base64,{b64}", img.width, img.height


def user_can_access_class_stream(user, grade, stream, require_class_teacher=False):
    """Check whether a user is permitted to access a particular class stream."""
    if user_has_main_school_admin_override(user):
        return True

    teacher = get_teacher_for_user(user)
    class_scope = get_class_teacher_scope(teacher)
    if class_scope and class_scope == (grade, stream):
        return True

    if require_class_teacher:
        return False

    return SubjectAssignment.objects.filter(
        school=get_current_school(),
        teacher_profile=teacher,
        class_name=grade,
        stream=stream,
        is_active=True,
    ).exists()


def user_can_view_learner_profile(user, student):
    """Determine if a user may view a learner's profile."""
    from ..security.roles import Role, get_user_role

    role = get_user_role(user)
    if role == Role.STUDENT and hasattr(user, "student_profile"):
        return user.student_profile.pk == student.pk
    if role == Role.PARENT and hasattr(user, "guardian_profile"):
        return student.guardian_id == user.guardian_profile.pk
    return user_can_access_class_stream(user, student.class_name, student.stream, require_class_teacher=False)


def user_can_edit_learner_profile(user, student):
    """Determine if a user may edit a learner's profile."""
    from ..security.roles import Role, get_user_role

    if get_user_role(user) in {Role.STUDENT, Role.PARENT}:
        return False
    return user_has_main_school_admin_override(user) or user_can_access_class_stream(
        user,
        student.class_name,
        student.stream,
        require_class_teacher=True,
    )



# ═══════════════════════════════════════════════════════════════════════
# Fast Grading Lookup — bisect + module-level parsed cache
# ═══════════════════════════════════════════════════════════════════════

# Parsed lookup tables: scale_id → sorted tuple list
# Built once per GradingScale instance, never re-parsed.
_subject_lookup_cache = {}   # scale_id → [(min, max, level, pts), ...]
_total_lookup_cache = {}     # scale_id → [(min, max, level, pts), ...]


def _build_subject_lookup(scale):
    """Parse subject_scale into a sorted tuple list (once per scale).

    Accepts either a GradingScale model instance (with .pk, .subject_scale)
    or a raw list of scale entries.

    Returns two parallel lists for O(log n) bisect lookup:
      - mins:  [min_score, min_score, ...]  (sorted ascending)
      - entries: [(min, max, level, pts), ...]
    """
    if scale is None:
        return (), ()

    # Handle raw list input (from resolve_scale_fast)
    if isinstance(scale, list):
        if not scale:
            return (), ()
        raw = scale
        cache_key = ('L', tuple(e.get('min_score', 0) for e in raw), tuple(e.get('max_score', 0) for e in raw),
                     tuple(e.get('level', '') for e in raw), tuple(e.get('points', 0) for e in raw))
    else:
        if not scale.pk:
            return (), ()
        cache_key = scale.pk
        raw = scale.subject_scale or []

    if cache_key not in _subject_lookup_cache:
        entries = tuple(
            sorted((e['min_score'], e['max_score'], e['level'], e['points']) for e in raw)
        )
        mins = tuple(e[0] for e in entries)
        _subject_lookup_cache[cache_key] = (mins, entries)
    return _subject_lookup_cache[cache_key]


def _build_total_lookup(scale):
    """Parse total_scale into a sorted tuple list (once per scale).

    Accepts either a GradingScale model instance (with .pk, .total_scale)
    or a raw list of scale entries.

    Returns two parallel lists for O(log n) bisect lookup:
      - mins:  [min_marks, min_marks, ...]  (sorted ascending)
      - entries: [(min, max, level, pts), ...]
    """
    if scale is None:
        return (), ()

    if isinstance(scale, list):
        if not scale:
            return (), ()
        raw = scale
        cache_key = ('L', tuple(e.get('min_marks', 0) for e in raw), tuple(e.get('max_marks', 0) for e in raw),
                     tuple(e.get('level', '') for e in raw), tuple(e.get('points', 0) for e in raw))
    else:
        if not scale.pk:
            return (), ()
        cache_key = scale.pk
        raw = scale.total_scale or []

    if cache_key not in _total_lookup_cache:
        entries = tuple(
            sorted((e['min_marks'], e['max_marks'], e['level'], e['points']) for e in raw)
        )
        mins = tuple(e[0] for e in entries)
        _total_lookup_cache[cache_key] = (mins, entries)
    return _total_lookup_cache[cache_key]


def get_subject_level_fast(score, config):
    """O(log n) subject score lookup using bisect on pre-parsed tuples.

    Args:
        score: int — converted percentage (0-100)
        config: GradingConfig instance (already resolved, no DB query)

    Returns:
        (level, points) tuple

    Usage:
        config = _resolve_grading_config(school, section, sub_section)
        for mark in marks:
            level, pts = get_subject_level_fast(mark.score, config)
    """
    score = max(0, min(100, round(score or 0)))
    mins, entries = _build_subject_lookup(config)
    if not entries:
        return '-', 0
    # bisect_right on min_score boundaries → O(log n)
    idx = bisect.bisect_right(mins, score) - 1
    if 0 <= idx < len(entries):
        min_s, max_s, level, pts = entries[idx]
        if min_s <= score <= max_s:
            return level, pts
    return '-', 0


def get_total_level_fast(total_marks, config):
    """O(log n) total marks lookup using bisect on pre-parsed tuples.

    Args:
        total_marks: int — aggregated total marks
        config: GradingConfig instance (already resolved, no DB query)

    Returns:
        (level, points) tuple
    """
    total_marks = max(0, round(total_marks or 0))
    mins, entries = _build_total_lookup(config)
    if not entries:
        return '-', 0
    # bisect_right on min_marks boundaries → O(log n)
    idx = bisect.bisect_right(mins, total_marks) - 1
    if 0 <= idx < len(entries):
        min_m, max_m, level, pts = entries[idx]
        if min_m <= total_marks <= max_m:
            return level, pts
    return '-', 0


_DESCRIPTOR_MAP = {
    'Exceeding Expectations': 'EE',
    'Meeting Expectations': 'ME',
    'Approaching Expectations': 'AE',
    'Below Expectations': 'BE',
    'Outstanding': 'EE',
    'Excellent': 'EE',
    'Good': 'ME',
    'Average': 'AE',
    'Fair': 'AE',
    'Poor': 'BE',
    'Very Poor': 'BE',
}


def to_primary_descriptor(perf_level, school_section=None):
    """Map any performance level string to a safe 2-char primary_descriptor.

    - JSS subjects: always returns '' (primary_descriptor is a Primary-only field).
    - Primary subjects: maps full names to 2-char codes (EE/ME/AE/BE/AB).
    - Handles 2-char codes (EE, ME, AE, BE, AB) — passes through.
    - Handles JSS 3-char codes (EE1, BE2, etc.) — maps if possible, else ''.
    - Never returns a string longer than 2 chars.
    """
    level = (perf_level or '').strip()

    if not level:
        return ''

    if school_section and school_section != 'PRIMARY':
        return ''

    if level.upper() == 'AB':
        return 'AB'

    if level in _DESCRIPTOR_MAP:
        return _DESCRIPTOR_MAP[level]

    upper = level.upper()
    if upper in ('EE', 'ME', 'AE', 'BE', 'AB'):
        return upper

    if len(level) == 3:
        base = level[:2].upper()
        if base in ('EE', 'ME', 'AE', 'BE'):
            return base

    return ''


# Internal diagnostic the grading resolvers used to hand back when no
# GradingScale resolves. It is NOT a grade: it must never be persisted onto a
# Mark or printed on a report card. The resolvers now return '-' instead and
# log loudly; this constant only exists so display code can keep hiding any
# legacy rows that still hold the old sentinel.
NO_CONFIG_LEVEL = 'NO CONFIG'


def safe_level(value, fallback='-'):
    """Map the internal 'NO CONFIG' sentinel (and blanks) to a printable level."""
    if value is None:
        return fallback
    text = str(value).strip()
    if not text or text.upper() == NO_CONFIG_LEVEL:
        return fallback
    return text


def get_performance_level(score, sub_section=None, subject_id=None, is_total_calculation=False, section=None, school=None):
    """
    Return (performance_level, points) using our optimized bisect lookups.
    Premium, dynamic subject and total calculation scale routing.

    Args:
        score: int — either a converted subject percentage (0-100) or an
                    aggregated total marks value (e.g. 0-800 for JSS).
        sub_section: str|None — 'LOWER' | 'UPPER' | None
        subject_id: int|None — pass the active Subject.pk so subject-specific
                     overrides win before the general fallback row kicks in.
        is_total_calculation: bool — when True, hits the broadsheet
                     `total_scale` JSON instead of `subject_scale`.
        section: str|None — explicit section override ('JSS', 'PRIMARY', 'LOWER_PRIMARY').
                    IMPORTANT: pass this from broadsheet/report callers because the
                    thread-local ContextVar is set to 'BOTH' for admin users,
                    which never matches any cached GradingAssignment key.
        school: School|None — explicit school override; otherwise reads thread-local.

    Returns:
        (level: str, points: int)
    """
    import logging
    from ..school_scope import get_current_school, get_current_school_section
    from .grading_engine import resolve_scale_fast, _GRADED_CACHE_KEYS

    # Round once, but do NOT clamp to 0-100 here — `is_total_calculation=True`
    # callers pass aggregated totals (e.g. 650 / 800) that must survive intact.
    # The clamp moves down into the subject branch where 0-100 actually applies.
    score_val = round(score or 0)

    if school is None:
        school = get_current_school()
    if section is None:
        section = get_current_school_section()

    if school and section:
        # Pass the real subject_id down to avoid skipping subject-specific overrides
        scale_data = resolve_scale_fast(
            school.pk,
            section,
            sub_section,
            subject_id=subject_id,
            is_total_calculation=is_total_calculation,
        )

        if not scale_data and school:
            _school_prefix = f"grading_scale:{school.pk}:"
            cache_has_school = any(k.startswith(_school_prefix) for k in _GRADED_CACHE_KEYS)
            if not cache_has_school:
                from .grading_engine import prefetch_school_grading
                prefetch_school_grading(school)
                scale_data = resolve_scale_fast(
                    school.pk,
                    section,
                    sub_section,
                    subject_id=subject_id,
                    is_total_calculation=is_total_calculation,
                )

        if scale_data:
            if is_total_calculation:
                return get_total_level_fast(score_val, scale_data)
            else:
                return get_subject_level_fast(max(0, min(100, score_val)), scale_data)

    logging.getLogger("students.helpers").error(
        "GradingScale missing for school_id=%s section=%s sub_section=%s subject=%s total=%s.",
        getattr(school, 'id', None), section, sub_section, subject_id, is_total_calculation,
    )
    # '-' is the printable placeholder used everywhere else for "no level".
    # Returning 'NO CONFIG' here used to leak into report-card grade cells
    # and into stored Mark rows.
    return '-', 0


def calculate_report_plv(total_points, total_marks, sub_section=None, school=None, section=None):
    """
    2-tier JSS Performance Level used for report card comment matching.
    Uses the school's GradingConfig.total_scale from the DB.
    NO hardcoded fallback — if scale is missing, logs error and returns '-'.

    Optional `school` and `section` parameters bypass the thread-local lookup,
    making this safe to call from Celery tasks or management commands.
    """
    import logging
    from ..school_scope import get_current_school, get_current_school_section

    mks = total_marks  or 0

    if not school:
        school = get_current_school()
    if not section:
        section = get_current_school_section()

    if school and section:
        from .grading_engine import resolve_scale_fast
        scale_data = resolve_scale_fast(
            school.pk, section, sub_section,
            subject_id=None, is_total_calculation=True,
        )
        if scale_data:
            return get_total_level_fast(mks, scale_data)[0] if mks else '-'

    warn_key = (getattr(school, 'id', None), section, sub_section)
    if warn_key not in _MISSING_SCALE_WARNED:
        _MISSING_SCALE_WARNED.add(warn_key)
        logging.getLogger("students.helpers").error(
            "GradingScale.total_scale missing for school_id=%s section=%s sub_section=%s. "
            "Configure it at /school-admin/grading-config/.",
            *warn_key,
        )
    return '-'


def calculate_broadsheet_plv(total_marks, total_points, sub_section=None, school=None, section=None):
    """
    Overall broadsheet level based on the learner's total performance points
    and raw total mark, keeping it consistent with report card PLV thresholds.
    """
    if not total_points and not total_marks:
        return '-'
    return calculate_report_plv(total_points, total_marks, sub_section, school=school, section=section)


def calculate_primary_plv(total_marks, assessed_subjects, sub_section=None, school=None, section=None):
    """
    Primary broadsheet PLV based on the school's GradingScale.total_scale.

    PLV is computed from the **total marks** against the configured total_scale
    ranges (e.g. 0-400 for 4-subject Lower Primary).
    """
    import logging
    from ..school_scope import get_current_school, get_current_school_section

    if not assessed_subjects or not total_marks:
        return '-'

    if not school:
        school = get_current_school()
    if not section:
        section = get_current_school_section()

    if school and section:
        from .grading_engine import resolve_scale_fast
        scale_data = resolve_scale_fast(
            school.pk, section, sub_section,
            subject_id=None, is_total_calculation=True,
        )
        if scale_data:
            level, _ = get_total_level_fast(total_marks, scale_data)
            if level and level != '-':
                return level

    logging.getLogger("students.helpers").error(
        "GradingConfig missing or unusable for school_id=%s section=%s sub_section=%s. "
        "Primary PLV cannot be resolved. "
        "Configure it at /school-admin/grading-config/.",
        getattr(school, 'id', None), section, sub_section,
    )
    return '-'


def get_next_admission_no(school_section=None):
    """
    Compute the next sequential admission number as a zero-padded string
    with P/J suffix based on school_section.
    """
    from django.db.models.functions import Substr, Length
    suffix = 'P' if school_section == 'PRIMARY' else 'J'
    qs = Student.all_objects.all().filter(admission_no__regex=r'^[0-9]+[PJ]$')
    if school_section == 'PRIMARY':
        qs = qs.filter(school_section='PRIMARY')
    elif school_section == 'JSS':
        qs = qs.filter(school_section='JSS')
    last = (
        qs.annotate(adm_int=Cast(Substr('admission_no', 1, Length('admission_no') - 1), IntegerField()))
        .order_by('adm_int')
        .last()
    )
    if last and last.admission_no:
        try:
            return f"{int(last.admission_no[:-1]) + 1:03}{suffix}"
        except ValueError:
            pass
    return f'001{suffix}'


def filter_exams_by_classes(exam_qs, class_name):
    """
    Narrow an Exam queryset to those whose `classes` JSONField covers
    the given class_name.  Exams with an empty `classes` list are
    considered section-wide and always included (backward compatibility
    with exams created before the field existed).
    """
    from django.db.models import Q
    if not class_name:
        return exam_qs
    return exam_qs.filter(
        Q(classes=[]) | Q(classes__contains=[class_name])
    )


def get_students_ordered(grade, stream, school=None):
    """
    Return students filtered by grade and stream, ordered by admission number.
    Handles P/J suffixed admission numbers. Non-numeric parts sorted to the end.
    Falls back to unfiltered ordering when the P/J regex matches nothing —
    a class whose learners all have non-standard admissions (transfers,
    imported rows) must still appear on mark entry rather than silently
    rendering an empty grid.
    """
    from django.db.models.functions import Substr, Length
    students = Student.all_objects.filter(
        class_name=grade, stream=stream, is_active=True
    )
    if school is None:
        school = get_current_school()
    if school:
        students = students.filter(school=school)
    matched = list(students.filter(
        admission_no__regex=r'^[0-9]+[PJ]$'
    ).annotate(
        adm_int=Cast(Substr('admission_no', 1, Length('admission_no') - 1), IntegerField())
    ).order_by('adm_int'))
    if matched:
        return matched
    # Fallback: no P/J-style admissions in this class — return everyone
    # ordered by admission_no so the grid is never silently empty.
    return list(students.order_by('admission_no'))


def get_subject_students(grade, stream, subject, school=None):
    """
    Return the learner list expected for a subject.
    CRE/IRE become religion-aware after learners have been tagged once.
    Accepts either Subject instance or subject code string.
    """
    subject_code = subject.code if hasattr(subject, 'code') else subject
    students = get_students_ordered(grade, stream, school=school)
    if subject_code in RELIGION_SUBJECTS:
        religion_tag = RELIGION_TAG.get(subject_code, '')
        tagged_students = [s for s in students if s.religion == religion_tag]
        if tagged_students:
            return tagged_students
    return students


def get_subject_marks(class_name, stream, subject, term, exam_type, year):
    """
    Return marks for a subject using the same learner pool used for score entry.
    This prevents impossible counts such as 52/35 on CRE/IRE sheets.
    Accepts either Subject instance or subject code string.
    """
    subject_code = subject.code if hasattr(subject, 'code') else subject
    school = get_current_school()
    marks = Mark.all_objects.filter(
        class_name=class_name,
        stream=stream,
        subject=subject,
        term=term,
        exam_type=exam_type,
        year=year,
    )
    subject_section = getattr(subject, 'school_section', None)
    if subject_section:
        marks = marks.filter(school_section=subject_section)
    if school:
        marks = marks.filter(school=school)
    if subject_code in RELIGION_SUBJECTS:
        religion_tag = RELIGION_TAG.get(subject_code, '')
        religion_filter = dict(class_name=class_name, stream=stream, religion=religion_tag)
        if school:
            religion_filter['school'] = school
        if subject_section:
            religion_filter['school_section'] = subject_section
        if Student.all_objects.filter(**religion_filter).exists():
            marks = marks.filter(student__religion=religion_tag)
    return marks


def get_religion_aware_student_count(class_name, stream, subject, school=None):
    """Return the count of students eligible for the given subject."""
    subject_code = subject.code if hasattr(subject, 'code') else subject
    subject_section = getattr(subject, 'school_section', None)
    # Always tenant-scope the count: approve/publish gates must never sum
    # learners from another school. Subject carries its own school FK, so
    # this holds even when the ContextVar fallback is unavailable (tasks).
    school = school or getattr(subject, 'school', None) or get_current_school()
    students = Student.all_objects.filter(class_name=class_name, stream=stream, is_active=True)
    if not school:
        return 0
    students = students.filter(school=school)
    if subject_section:
        students = students.filter(school_section=subject_section)
    if subject_code in RELIGION_SUBJECTS:
        religion_tag = RELIGION_TAG.get(subject_code, '')
        religion_filter = dict(class_name=class_name, stream=stream, religion=religion_tag, is_active=True, school=school)
        if subject_section:
            religion_filter['school_section'] = subject_section
        if Student.all_objects.filter(**religion_filter).exists():
            students = students.filter(religion=religion_tag)
    return students.count()


def get_exam_ranking_method(school, assessment, year=None, term=None):
    """Resolve the Publish Results ranking method for an exam name.

    Matches on the normalized display name so raw names ('END TERM 3')
    and display names ('End Term Assessment') both resolve to the same
    exam. Falls back to 'mean_marks' when nothing matches.
    """
    from .constants import normalize_exam_display_name

    wanted = normalize_exam_display_name(assessment or '')
    if not wanted:
        return 'mean_marks'
    qs = Exam.all_objects.filter(school=school)
    if year:
        qs = qs.filter(year=year)
    if term:
        qs = qs.filter(term=term)
    for exam in qs:
        if normalize_exam_display_name(exam.name) == wanted:
            return exam.ranking_method or 'mean_marks'
    return 'mean_marks'


def get_class_leaderboard(school, class_name, stream, year, term, assessment, published_subjects_qs):
    """
    Return a ranked leaderboard for a class/stream using normalized Mean Score.

    Students taking fewer subjects are no longer penalized — ranking is by
    average score per subject, with total score as tie-breaker. The exam's
    Ranking Criteria switches the primary key to mean points when set.

    Result is cached in Redis for 1 hour. Call invalidate_report_caches()
    when marks change to force a refresh.

    Returns:
        dict with keys:
            'sorted_ids':   list[int] — student IDs in rank order (best first)
            'class_count':  int       — total students ranked
            'scores_map':   dict      — {student_id: {'total': int, 'mean': float, 'count': int}}
    """
    ranking_method = get_exam_ranking_method(school, assessment, year, term)
    key = (
        _leaderboard_cache_key(school.pk, class_name, stream, year, term, assessment)
        + ':' + ranking_method
    )
    cached = cache.get(key)
    if cached is not None:
        return cached

    class_scores = (
        Mark.all_objects.filter(
            school=school,
            class_name=class_name,
            stream=stream,
            year=year,
            term=term,
            exam_type=assessment,
            subject__in=published_subjects_qs,
        )
        .values('student_id')
        .annotate(
            total_score=Sum('score'),
            subject_count=Count('subject_id', distinct=True),
            mean_score=Avg('score'),
            total_points=Sum('points'),
            mean_points=Avg('points'),
        )
    )
    if ranking_method == 'mean_points':
        class_scores = class_scores.order_by('-mean_points', '-total_points')
    else:
        class_scores = class_scores.order_by('-mean_score', '-total_score')

    sorted_ids = [item['student_id'] for item in class_scores]
    result = {
        'sorted_ids': sorted_ids,
        'class_count': len(sorted_ids),
        'scores_map': {
            item['student_id']: {
                'total': item['total_score'],
                'mean': round(item['mean_score'], 2) if item['mean_score'] else 0,
                'count': item['subject_count'],
            }
            for item in class_scores
        },
    }
    cache.set(key, result, _CACHE_TTL)
    return result


def get_student_totals_with_rank(school, class_name, stream, year, term, assessment, published_subjects_qs):
    """
    Database-side aggregation: returns a queryset of dicts, one per student,
    with total_marks, total_points, subject_count, and dense_rank — all
    computed entirely in PostgreSQL.

    Ranking order follows the exam's Ranking Criteria: mean marks (default)
    or mean points, with the matching raw total as tie-breaker.

    Returns:
        QuerySet[dict]: [
            {'student_id': int, 'total_marks': int, 'total_points': int,
             'subject_count': int, 'rank': int},
            ...
        ]
    """
    from django.db.models import IntegerField
    from django.db.models.functions import Coalesce

    ranking_method = get_exam_ranking_method(school, assessment, year, term)

    # Mean-based window orders. NULLIF guards the divide-by-zero for
    # zero-subject students; Cast forces float division (Postgres int/int
    # would floor and collapse distinct means into ties).
    mean_marks_expr = ExpressionWrapper(
        Cast(F('total_marks'), FloatField()) / NullIf(F('subject_count'), Value(0)),
        output_field=FloatField(),
    )
    mean_points_expr = ExpressionWrapper(
        Cast(F('total_points'), FloatField()) / NullIf(F('subject_count'), Value(0)),
        output_field=FloatField(),
    )
    if ranking_method == 'mean_points':
        window_order = [mean_points_expr.desc(), F('total_points').desc()]
    else:
        window_order = [mean_marks_expr.desc(), F('total_marks').desc()]

    base_filter = dict(
        school=school,
        class_name=class_name,
        year=year,
        term=term,
        exam_type=assessment,
        subject__in=published_subjects_qs,
    )
    if stream is not None:
        base_filter['stream'] = stream

    return (
        Mark.all_objects
        .filter(**base_filter)
        .exclude(is_absent=True)
        .values('student_id')
        .annotate(
            total_marks=Coalesce(Sum('score'), Value(0), output_field=IntegerField()),
            total_points=Coalesce(Sum('points'), Value(0), output_field=IntegerField()),
            subject_count=Count('subject_id', distinct=True),
            rank=Window(
                expression=DenseRank(),
                order_by=window_order,
            ),
        )
        .order_by('rank', '-total_points')
    )


# ── Exam result snapshot builder ─────────────────────────────────────────────

def dedup_marks_latest_by_code(marks):
    """Keep one mark per subject code — the latest by (date_recorded, id).

    A student can end up with two Mark rows sharing one subject code (e.g. a
    stray row written under another grade's Subject object with the same code).
    Downstream entries/means/totals must count each subject once; the most
    recently recorded mark wins. Comparison is date-based so the result does
    not depend on queryset ordering.
    """
    latest = {}
    for m in marks:
        code = m.subject.code if getattr(m, 'subject', None) else None
        if code is None:
            continue
        cur = latest.get(code)
        if cur is None:
            latest[code] = m
            continue
        m_key = (m.date_recorded, m.pk or 0)
        c_key = (cur.date_recorded, cur.pk or 0)
        if m_key > c_key:
            latest[code] = m
    return list(latest.values())


def build_exam_result_snapshot(school, exam, class_name, stream):
    """
    Build and save a snapshot of exam results for one stream.

    This snapshot stores:
    - Per-student totals, ranks, positions, PLVs (from ExamSummary)
    - Per-student per-subject marks with levels (for merit list broadsheet)
    - Per-subject class averages, teacher names
    - Analysis data (gender counts, stream average)

    The snapshot is used by broadsheet views and the merit list. Report card
    views still use build_report_card_context which reads from ExamSummary directly.
    """
    from ..models import ExamResultSnapshot, ExamSummary, Mark, Subject, SubjectAssignment
    from .exams import _get_primary_performance
    from .grading_engine import prefetch_school_grading

    # Ensure grading cache is populated before resolving levels
    prefetch_school_grading(school)

    # 1. Get students
    students = list(
        Student.all_objects.filter(
            school=school,
            class_name=class_name,
            stream=stream,
            is_active=True,
        ).order_by('admission_no')
    )

    if not students:
        return None

    sample = students[0]

    # 2. Get published subject codes
    published_subject_codes = get_published_subject_codes(
        class_name, stream, exam.year, exam.term, exam.name,
        sub_section=sample.sub_section if sample.school_section == 'PRIMARY' else None,
        is_admin=True,
    )

    # 3. Get Subject objects
    published_subjects_qs = Subject.all_objects.filter(school=school, code__in=published_subject_codes)

    # 4. Get all marks for this stream in one query (snapshot cohort)
    all_marks = Mark.all_objects.filter(
        school=school,
        class_name=class_name,
        stream=stream,
        term=exam.term,
        exam_type=exam.name,
        year=exam.year,
        subject__in=published_subjects_qs,
    ).select_related('subject').order_by('-date_recorded', '-id')

    # Group marks by student, then keep only the latest mark per subject code
    # so a stray duplicate can never inflate entries/means/totals.
    marks_by_student = {}
    for mark in all_marks:
        marks_by_student.setdefault(mark.student_id, []).append(mark)
    for _sid in marks_by_student:
        marks_by_student[_sid] = dedup_marks_latest_by_code(marks_by_student[_sid])
    # Deduped flat list — feeds class_averages / subject_data / marks_by_gender
    deduped_marks = [m for _lst in marks_by_student.values() for m in _lst]

    # 5. Get ExamSummary for all students (pre-computed rankings)
    summaries = {
        s.student_id: s
        for s in ExamSummary.all_objects.filter(
            school=school,
            term=exam.term,
            year=exam.year,
            exam_name=exam.name,
            class_name=class_name,
            stream=stream,
        )
    }

    # Resolve section and sub_section early (needed by teacher query + grading)
    section = sample.school_section or 'JSS'
    is_lower_primary = section == 'LOWER_PRIMARY'
    is_primary = section == 'PRIMARY'

    if is_lower_primary:
        sub_section = 'LOWER'
    elif is_primary:
        # Derive from the student roster, not the exam: a Primary exam row can
        # carry a JSS/blank sub_section (e.g. whole-school opener picked from
        # the JSS exam) while the grade's assignments live under sample's.
        sub_section = sample.sub_section or exam.sub_section or 'UPPER'
        if sub_section not in ('LOWER', 'UPPER'):
            sub_section = 'UPPER'
    else:
        sub_section = None

    # 6. Get subject assignments for teacher names (with section/sub_section filter)
    sa_qs = SubjectAssignment.all_objects.filter(
        school=school,
        class_name=class_name,
        stream=stream,
        is_active=True,
    ).select_related('teacher_profile', 'teacher_profile__user', 'subject')
    if section == 'LOWER_PRIMARY':
        sa_qs = sa_qs.filter(school_section='PRIMARY', sub_section='LOWER')
    elif is_primary:
        sa_qs = sa_qs.filter(school_section='PRIMARY', sub_section=sub_section)
    elif section == 'JSS':
        sa_qs = sa_qs.filter(school_section='JSS')
    assignments = {}
    for a in sa_qs.order_by('id'):
        if a.subject:
            assignments.setdefault(a.subject.code, []).append(a)

    # 7. Compute class averages per subject
    class_averages = {}
    for sub_code in published_subject_codes:
        sub_marks = [m for m in deduped_marks if m.subject.code == sub_code]
        valid_scores = [m.score for m in sub_marks if not m.is_absent and m.score is not None]
        if valid_scores:
            class_averages[sub_code] = round(sum(valid_scores) / len(valid_scores), 1)
        else:
            class_averages[sub_code] = 0

    # 8. Build per-student data (including per-subject marks for broadsheet)

    student_data = {}
    for student in students:
        summary = summaries.get(student.id)
        student_marks = marks_by_student.get(student.id, [])

        # Compute totals from marks if no summary
        total_marks = 0
        total_points = 0
        subject_count = 0
        for mark in student_marks:
            if not mark.is_absent and mark.score is not None:
                total_marks += mark.score
                total_points += mark.points or 0
                subject_count += 1

        # Build per-subject marks with levels for broadsheet display
        marks_dict = {}
        for mark in student_marks:
            if mark.subject and mark.subject.code not in marks_dict:
                if mark.is_absent:
                    marks_dict[mark.subject.code] = {'score': 'AB', 'level': 'AB', 'subject_id': mark.subject_id}
                elif mark.score is not None:
                    if is_primary:
                        lv, _ = _get_primary_performance(
                            mark.score, school=school, section=section,
                            sub_section=sub_section, subject_id=mark.subject_id,
                        )
                    else:
                        lv, _ = get_performance_level(
                            mark.score, sub_section=sub_section,
                            subject_id=mark.subject_id, school=school, section=section,
                        )
                    marks_dict[mark.subject.code] = {'score': mark.score, 'level': lv, 'subject_id': mark.subject_id}
                else:
                    marks_dict[mark.subject.code] = {'score': '-', 'level': '-', 'subject_id': mark.subject_id}

        # Prefer ExamSummary; fall back to marks so snapshot grade/gender
        # breakdowns are never all-zero when the Celery summary task lagged.
        if summary:
            overall_plv = summary.overall_plv or '-'
            mean_points = float(summary.mean_points) if summary else 0
        elif subject_count and total_marks:
            if is_primary:
                overall_plv = calculate_primary_plv(
                    total_marks, subject_count,
                    sub_section=sub_section, school=school, section=section,
                )
            else:
                overall_plv = calculate_report_plv(
                    total_points, total_marks,
                    school=school, section=section,
                )
            mean_points = float(total_points) / float(subject_count)
        else:
            overall_plv = '-'
            mean_points = 0

        student_data[student.id] = {
            'student_id': student.id,
            'name': student.name,
            'admission_no': student.admission_no,
            'gender': student.gender,
            'stream': student.stream or '',
            'total_marks': summary.total_marks if summary else total_marks,
            'total_points': summary.total_points if summary else total_points,
            'subject_count': summary.subject_count if summary else subject_count,
            'mean_points': mean_points,
            'overall_plv': overall_plv,
            'stream_rank': summary.stream_rank if summary else 0,
            'grade_rank': summary.grade_rank if summary else 0,
            'marks': marks_dict,
        }

    # 9. Build subject summary data (with distributions for summary tables)
    from .constants import ORDERED_LEVELS, PRIMARY_PERF_LEVELS
    active_levels = PRIMARY_PERF_LEVELS if is_primary else ORDERED_LEVELS

    subject_data = {}
    for sub_code in published_subject_codes:
        teacher_names = []
        for _a in assignments.get(sub_code) or []:
            _t = _a.teacher_profile.get_full_title() if _a.teacher_profile else ''
            if _t and _t not in teacher_names:
                teacher_names.append(_t)
        sub_marks = [m for m in deduped_marks if m.subject.code == sub_code]
        valid_scores = [m.score for m in sub_marks if not m.is_absent and m.score is not None]

        # Build distribution for this subject
        distribution = {lvl: 0 for lvl in active_levels}
        for mark in sub_marks:
            if mark.is_absent or mark.score is None:
                continue
            if is_primary:
                lv, _ = _get_primary_performance(
                    mark.score, school=school, section=section,
                    sub_section=sub_section, subject_id=mark.subject_id,
                )
            else:
                lv, _ = get_performance_level(
                    mark.score, sub_section=sub_section,
                    subject_id=mark.subject_id, school=school, section=section,
                )
            if lv in distribution:
                distribution[lv] += 1

        mean_score = round(sum(valid_scores) / len(valid_scores), 2) if valid_scores else 0
        mean_points = round(sum(
            get_performance_level(mark.score, sub_section=sub_section, subject_id=mark.subject_id, school=school, section=section)[1]
            for mark in sub_marks if not mark.is_absent and mark.score is not None
        ) / len(valid_scores), 4) if valid_scores else 0

        subject_data[sub_code] = {
            'subject_name': sub_marks[0].subject.name if sub_marks else '',
            'subject_code': sub_code,
            'teacher_name': ', '.join(teacher_names),
            'class_average': class_averages.get(sub_code, 0),
            'total_score': sum(valid_scores),
            'highest': max(valid_scores) if valid_scores else 0,
            'lowest': min(valid_scores) if valid_scores else 0,
            'student_count': len(valid_scores),
            'absent_count': sum(1 for m in sub_marks if m.is_absent),
            'distribution': distribution,
            'mean_score': mean_score,
            'mean_points': mean_points,
        }

    # 10. Build analysis data
    # Gender distributions for Gender Summary table
    marks_by_gender = {'Male': [], 'Female': []}
    for mark in deduped_marks:
        if mark.student_id:
            for sid, sdata in student_data.items():
                if sid == mark.student_id:
                    g = sdata.get('gender', '')
                    if g in marks_by_gender:
                        marks_by_gender[g].append(mark)
                    break

    gender_analysis = {}
    for gender_label, gender_key in [('Girls', 'Female'), ('Boys', 'Male')]:
        g_marks = marks_by_gender.get(gender_key, [])
        g_entries = len([m for m in g_marks if not m.is_absent and m.score is not None])
        g_total = sum(m.score for m in g_marks if not m.is_absent and m.score is not None)
        g_dist = {lvl: 0 for lvl in active_levels}
        g_pts_total = 0
        for m in g_marks:
            if m.is_absent or m.score is None:
                continue
            if is_primary:
                lv, pts = _get_primary_performance(m.score, school=school, section=section, sub_section=sub_section, subject_id=m.subject_id)
            else:
                lv, pts = get_performance_level(m.score, sub_section=sub_section, subject_id=m.subject_id, school=school, section=section)
            if lv in g_dist:
                g_dist[lv] += 1
            g_pts_total += pts
        g_mean = round(g_total / g_entries, 1) if g_entries else 0
        g_pts = round(g_pts_total / g_entries, 4) if g_entries else 0
        # Determine overall PLV from mean points
        g_plv = '—'
        if g_entries > 0:
            if is_primary:
                g_plv, _ = _get_primary_performance(g_mean, school=school, section=section, sub_section=sub_section)
            else:
                g_plv, _ = get_performance_level(g_mean, sub_section=sub_section, school=school, section=section)
        gender_analysis[gender_label] = {
            'dist': g_dist,
            'entries': g_entries,
            'mean_score': g_mean,
            'mean_points': g_pts,
            'performance_text': g_plv,
        }

    analysis = {
        'total_students': len(students),
        'boys_count': sum(1 for s in students if s.gender == 'Male'),
        'girls_count': sum(1 for s in students if s.gender == 'Female'),
        'stream_average': round(sum(class_averages.values()) / len(class_averages), 1) if class_averages else 0,
        'gender_analysis': gender_analysis,
    }

    # 11. Save snapshot (replace any existing row — unique on
    # school/term/year/exam/class/stream; a plain save() INSERTs and blows up
    # with IntegrityError if invalidate_report_caches didn't run first).
    from django.db import transaction
    with transaction.atomic():
        ExamResultSnapshot.all_objects.filter(
            school=school,
            term=exam.term,
            year=exam.year,
            exam_name=exam.name,
            class_name=class_name,
            stream=stream,
        ).delete()
        snapshot = ExamResultSnapshot(
            school=school,
            term=exam.term,
            year=exam.year,
            exam_name=exam.name,
            class_name=class_name,
            stream=stream,
            school_section=sample.school_section,
            sub_section=sample.sub_section,
            report_card_data=student_data,
            broadsheet_data=subject_data,
            analysis_data=analysis,
            student_count=len(students),
            published_by=None,
        )
        snapshot.save()

    return snapshot


def invalidate_exam_snapshots(school, exam, class_name=None, stream=None):
    """
    Delete snapshots when marks change or results are unpublished.
    If class_name/stream are provided, only delete that specific snapshot.
    Otherwise, delete all snapshots for the exam.
    """
    from ..models import ExamResultSnapshot

    qs = ExamResultSnapshot.all_objects.filter(
        school=school,
        term=exam.term,
        year=exam.year,
        exam_name=exam.name,
    )
    if class_name:
        qs = qs.filter(class_name=class_name)
    if stream:
        qs = qs.filter(stream=stream)

    count = qs.count()
    qs.delete()
    return count


def get_exam_snapshot(school, exam, class_name, stream):
    """
    Get the latest snapshot for a given combination.
    Returns None if no snapshot exists.
    """
    from ..models import ExamResultSnapshot

    return ExamResultSnapshot.get_latest(
        school=school,
        term=exam.term,
        year=exam.year,
        exam_name=exam.name,
        class_name=class_name,
        stream=stream,
    )


def build_analysis_from_snapshot(school, exam, class_name=None, section=None,
                                 breakdown_levels=None, sub_section=None):
    """
    Build analysis page data from snapshots for ALL streams in the exam.

    Scoped by ``class_name`` when given, else by ``section``: snapshots are
    keyed only by (term, year, exam_name) and an exam routinely covers
    several grades (e.g. KNEC ASSESSMENT for Grade 7 + Grade 8). Merging
    every matching snapshot used to pool both grades — showing 209 sitters
    out of 106, and labelling Grade 8's "Main" stream as "Grade 7 Main".

    ``sub_section`` narrows the section-scoped case the same way: the same
    assessment name runs as LOWER and UPPER in one term, so section alone
    could still pool both halves of the Primary institution. Legacy NULL
    rows are kept (only rows explicitly marked as the other half drop out).

    ``breakdown_levels`` is the page's PLV column list (fine-grained
    EE1..BE2 for JSS, EE..BE for Primary) — must match the table header.

    Returns a dict with keys: streams, students_who_sat, students_absent,
    sat_ids, student_ids, grade_name, subject_perf, stream_stats,
    grade_breakdown, overall_plv, subject_breakdowns, overall_mean_marks,
    overall_mean_points, gender_streams, total_girls, total_boys.
    Returns None if no snapshots exist.

    Every mean is computed over marks that were really scored: the
    broadsheet's ``student_count``/``total_score`` exclude absent subjects
    (they live in ``absent_count``), which is exactly the denominator the
    dashboard's overview cards and the raw ``Mark`` rows use. A learner
    absent for the WHOLE exam still gets a snapshot row (``overall_plv``
    ``'-'``, every subject ``'AB'``) but is reported through
    ``students_absent`` — never inside a mean, a grade distribution or the
    gender split.
    """
    from ..models import ExamResultSnapshot
    from collections import Counter

    # Find all snapshots for this exam (grade-scoped)
    snapshots_qs = ExamResultSnapshot.all_objects.filter(
        school=school, term=exam.term, year=exam.year, exam_name=exam.name,
    )
    if class_name:
        snapshots_qs = snapshots_qs.filter(class_name=class_name)
    elif section:
        snapshots_qs = snapshots_qs.filter(school_section=section)
        if sub_section:
            snapshots_qs = snapshots_qs.filter(
                Q(sub_section=sub_section)
                | Q(sub_section__isnull=True)
                | Q(sub_section='')
            )
    snapshots = list(snapshots_qs.order_by('class_name', 'stream'))

    if not snapshots:
        return None

    # Merge all student data across streams
    all_student_data = {}
    for snap in snapshots:
        for k, v in snap.report_card_data.items():
            all_student_data[int(k)] = v

    if not all_student_data:
        return None

    # Get distinct streams and class names
    streams = sorted(set(s.get('stream', '') for s in all_student_data.values() if s.get('stream')))
    class_names = sorted(set(snap.class_name for snap in snapshots))
    grade_name = class_names[0] if class_names else ''

    # Snapshot rows vs learners who actually sat: a fully-absent learner
    # still gets a row (overall_plv '-', every subject 'AB') but did NOT
    # sit — counting them as sitters padded every mean with zero slots.
    student_ids = list(all_student_data.keys())

    def _sat(entry):
        return (entry.get('overall_plv') or '-').strip().upper() not in (
            '-', '', '—',
        )

    sat_ids = [sid for sid, d in all_student_data.items() if _sat(d)]
    students_who_sat = len(sat_ids)
    students_absent = len(student_ids) - students_who_sat

    # ── Subject performance from broadsheet_data ────────────────────────
    # Merge across ALL snapshots: sum entries/scores/distribution, join
    # teachers. Taking the first snapshot wholesale showed only one
    # class/stream's numbers as the exam-wide total.
    merged_subjects = {}
    for snap in snapshots:
        for code, data in (snap.broadsheet_data or {}).items():
            m = merged_subjects.get(code)
            if m is None:
                m = {
                    **data,
                    'distribution': dict(data.get('distribution') or {}),
                    '_teachers': [],
                    '_pts_total': (data.get('mean_points') or 0) * (data.get('student_count') or 0),
                }
                merged_subjects[code] = m
            else:
                prev_n = m.get('student_count') or 0
                new_n = data.get('student_count') or 0
                m['student_count'] = prev_n + new_n
                m['absent_count'] = (m.get('absent_count') or 0) + (data.get('absent_count') or 0)
                m['total_score'] = (m.get('total_score') or 0) + (data.get('total_score') or 0)
                m['_pts_total'] += (data.get('mean_points') or 0) * new_n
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
    for m in merged_subjects.values():
        _teachers = m.pop('_teachers', [])
        _pts_total = m.pop('_pts_total', 0)
        _n = m.get('student_count') or 0
        if _n > 0:
            m['mean_score'] = round((m.get('total_score') or 0) / _n, 2)
            m['class_average'] = m['mean_score']
            m['mean_points'] = round(_pts_total / _n, 4)
        if _teachers:
            m['teacher_name'] = ', '.join(_teachers)
        elif not m.get('teacher_name'):
            m['teacher_name'] = ''

    # Resolve subject codes to names
    from ..models import Subject
    subject_code_to_name = {}
    for subj in Subject.all_objects.filter(school=school):
        subject_code_to_name[str(subj.code)] = subj.name

    subject_perf = {}
    for code, data in merged_subjects.items():
        subj_name = subject_code_to_name.get(str(code), str(code))
        # Different codes can share one subject name (e.g. 902/KIS) —
        # accumulate instead of overwriting.
        sp = subject_perf.setdefault(
            subj_name,
            {'total_points': 0, 'count': 0, 'total_score': 0, 'plv_counts': {}, 'changes': []},
        )
        sp['total_points'] += data.get('mean_points', 0) * data.get('student_count', 0)
        sp['count'] += data.get('student_count', 0)
        sp['total_score'] += data.get('total_score', 0)
        for lvl, cnt in (data.get('distribution') or {}).items():
            sp['plv_counts'][lvl] = sp['plv_counts'].get(lvl, 0) + (cnt or 0)

    # ── Stream means from each stream's OWN broadsheet rows ─────────────
    # One snapshot per (grade, stream), so Σscore/Σstudents over that
    # snapshot's subjects is the stream's non-absent mean — the same
    # methodology as the page-wide KPI (report-card totals, which still
    # carry absent zeros, are only a legacy fallback and then over
    # learners who sat). ``entries`` counts SAT learners, so a stream's
    # headcount reconciles with the Sat/Absent KPI.
    snaps_by_stream = {}
    for snap in snapshots:
        snaps_by_stream.setdefault(snap.stream or '', []).append(snap)

    stream_stats = {}
    for s_name in streams:
        stream_students = {
            sid: d for sid, d in all_student_data.items()
            if d.get('stream') == s_name
        }
        if not stream_students:
            continue
        bs_n = bs_score = bs_pts = 0
        for snap in snaps_by_stream.get(s_name, []):
            for data in (snap.broadsheet_data or {}).values():
                n = data.get('student_count') or 0
                bs_n += n
                bs_score += data.get('total_score') or 0
                bs_pts += (data.get('mean_points') or 0) * n
        if bs_n:
            mean_marks = round(bs_score / bs_n, 2)
            mean_pts = round(bs_pts / bs_n, 4)
        else:
            sat_s = [d for d in stream_students.values() if _sat(d)]
            fb_n = sum(d.get('subject_count', 0) for d in sat_s)
            mean_marks = (
                round(sum(d.get('total_marks', 0) for d in sat_s) / fb_n, 2)
                if fb_n else 0
            )
            mean_pts = (
                round(sum(d.get('total_points', 0) for d in sat_s) / fb_n, 4)
                if fb_n else 0
            )
        sat_n = sum(1 for d in stream_students.values() if _sat(d))
        stream_stats[s_name] = {
            'mean_points': mean_pts,
            'mean_marks': mean_marks,
            'entries': sat_n,
            '_sat': sat_n,
            '_entries': len(stream_students),
        }

    # ── Page-wide means (computed up front so every row below can carry
    #    deviations): broadsheet Σscore/Σstudents — the exact non-absent
    #    truth the Overview cards and raw Mark rows report (23.79 % for
    #    Grade 7's KNEC paper, not the 20.2 % the report-card slots gave
    #    once 145 absent zeros were pooled into the denominator). The
    #    report-card route is only a legacy fallback, and then over
    #    learners who sat — their 'AB' slots are not marks.
    bp_n = sum(d.get('student_count') or 0 for d in merged_subjects.values())
    if bp_n:
        bp_score = sum(d.get('total_score') or 0 for d in merged_subjects.values())
        bp_pts = sum(
            (d.get('mean_points') or 0) * (d.get('student_count') or 0)
            for d in merged_subjects.values()
        )
        # 2 dp: the dashboard cards show 23.79 — a 1-dp rounding here
        # used to make the two surfaces disagree on the headline number.
        overall_mean_marks = round(bp_score / bp_n, 2)
        overall_mean_points = round(bp_pts / bp_n, 4)
    else:
        sat_entries = [d for d in all_student_data.values() if _sat(d)]
        fb_n = sum(d.get('subject_count', 0) for d in sat_entries)
        overall_mean_marks = (
            round(sum(d.get('total_marks', 0) for d in sat_entries) / fb_n, 2)
            if fb_n else 0
        )
        overall_mean_points = (
            round(sum(d.get('total_points', 0) for d in sat_entries) / fb_n, 4)
            if fb_n else 0
        )

    # Most-common grade among learners who sat. '-' means absent and is
    # never a grade, so it must not win the mode (8 absent learners used
    # to make '-' the 'Mean Grade' of the page).
    all_plvs = [
        plv for plv in (
            (d.get('overall_plv') or '-').strip().upper()
            for d in all_student_data.values()
        ) if plv not in ('-', '', '—')
    ]
    plv_counter = Counter(all_plvs)
    overall_plv = plv_counter.most_common(1)[0][0] if plv_counter else '—'

    def _row_plv(counts):
        nonzero = {k: v for k, v in counts.items() if k not in ('-', '—') and v}
        return max(nonzero, key=nonzero.get) if nonzero else '-'

    # ── Grade breakdown (per-stream PLV distribution) ───────────────────
    # The column list comes from the page's grading config (fine-grained
    # EE1..BE2 for JSS): hardcoding the coarse legacy list left every fine
    # column at 0 because the table JS only renders keys that exist.
    if not breakdown_levels:
        breakdown_levels = ['EE', 'ME', 'AE', 'BE']
    grade_breakdown = []
    total_row = {'form': grade_name, 'entries': 0, 'X': 0, 'Y': 0}
    total_row.update({lvl: 0 for lvl in breakdown_levels})

    for s_name in streams:
        stream_students = {sid: d for sid, d in all_student_data.items() if d.get('stream') == s_name}
        if not stream_students:
            continue
        # Entries and the grade distribution describe learners who SAT:
        # fully-absent rows ('-') carry no grade and used to be counted
        # as real candidates in both.
        sat_students = [d for d in stream_students.values() if _sat(d)]
        entries = len(sat_students)
        dist = Counter()
        for d in sat_students:
            plv = (d.get('overall_plv') or '-').strip().upper()
            if plv not in ('-', '', '—'):
                dist[plv] += 1
        st = stream_stats.get(s_name) or {}
        mean_m = st.get('mean_marks', 0)
        mean_p = st.get('mean_points', 0)

        row = {
            'form': f'{grade_name} {s_name}',
            'entries': entries,
            'X': 0, 'Y': 0,
            'mean_marks': mean_m,
            'mm_dev': round(mean_m - overall_mean_marks, 4),
            'mean_points': mean_p,
            'mp_dev': round(mean_p - overall_mean_points, 4),
            'performance_level': _row_plv(dist),
        }
        for lvl in breakdown_levels:
            row[lvl] = dist.get(lvl, 0)
        grade_breakdown.append(row)

        total_row['entries'] += entries
        for lvl in breakdown_levels:
            total_row[lvl] += row[lvl]

    total_row.update({
        'mean_marks': overall_mean_marks, 'mm_dev': 0,
        'mean_points': overall_mean_points, 'mp_dev': 0,
        'performance_level': overall_plv,
    })

    # ── Subject breakdowns (per-subject, per-stream) ────────────────────
    # Built from each snapshot's broadsheet distribution — the empty-rows
    # stub used to leave the subject dropdown's table completely blank.
    subject_breakdowns = {}
    for snap in snapshots:
        per_name = {}
        for code, data in (snap.broadsheet_data or {}).items():
            subj_name = subject_code_to_name.get(str(code), str(code))
            # Different codes can share one subject name (902/KIS …) —
            # accumulate per snapshot before splitting by stream.
            agg = per_name.get(subj_name)
            if agg is None:
                agg = per_name[subj_name] = {'entries': 0, 'total_score': 0,
                                             'pts_total': 0, 'dist': {}}
            n = data.get('student_count') or 0
            agg['entries'] += n
            agg['total_score'] += data.get('total_score') or 0
            agg['pts_total'] += (data.get('mean_points') or 0) * n
            for lvl, cnt in (data.get('distribution') or {}).items():
                agg['dist'][lvl] = agg['dist'].get(lvl, 0) + (cnt or 0)
        for subj_name, agg in per_name.items():
            n = agg['entries']
            mean_m = round(agg['total_score'] / n, 2) if n else 0
            mean_p = round(agg['pts_total'] / n, 4) if n else 0
            bd = subject_breakdowns.get(subj_name)
            if bd is None:
                bd = subject_breakdowns[subj_name] = {
                    'rows': [], 'total': {}, '_score': 0, '_pts': 0,
                }
            # Exact grade-wide totals (rows carry 1-dp rounded means, so
            # re-deriving the total from them drifted by up to 0.1).
            bd['_score'] += agg['total_score']
            bd['_pts'] += agg['pts_total']
            row = {
                'form': f'{grade_name} {snap.stream}',
                'entries': n,
                'X': 0, 'Y': 0,
                'mean_marks': mean_m,
                'mm_dev': round(mean_m - overall_mean_marks, 4),
                'mean_points': mean_p,
                'mp_dev': round(mean_p - overall_mean_points, 4),
                'performance_level': _row_plv(agg['dist']),
            }
            for lvl in breakdown_levels:
                row[lvl] = agg['dist'].get(lvl, 0)
            bd['rows'].append(row)

    for subj_name, bd in subject_breakdowns.items():
        rows = bd['rows']
        n = sum(r['entries'] for r in rows)
        tot = {'form': grade_name, 'entries': n, 'X': 0, 'Y': 0}
        # Exact totals straight from the broadsheet sums, not from the
        # rows' rounded means.
        tot['mean_marks'] = round(bd['_score'] / n, 2) if n else 0
        tot['mean_points'] = round(bd['_pts'] / n, 4) if n else 0
        bd.pop('_score', None)
        bd.pop('_pts', None)
        tot['mm_dev'] = round(tot['mean_marks'] - overall_mean_marks, 4)
        tot['mp_dev'] = round(tot['mean_points'] - overall_mean_points, 4)
        lvl_totals = {lvl: 0 for lvl in breakdown_levels}
        for r in rows:
            for lvl in breakdown_levels:
                lvl_totals[lvl] += r.get(lvl) or 0
        tot.update(lvl_totals)
        tot['performance_level'] = _row_plv(lvl_totals)
        bd['total'] = tot

    # ── Gender split among learners who SAT ─────────────────────────────
    # Absent rows carry no grade and no marks, so they are not candidates
    # for a parity reading either.
    gender_streams = {}
    total_girls = 0
    total_boys = 0
    for s_name in streams:
        stream_students = {sid: d for sid, d in all_student_data.items() if d.get('stream') == s_name}
        girls = sum(
            1 for d in stream_students.values()
            if _sat(d) and d.get('gender') == 'Female'
        )
        boys = sum(
            1 for d in stream_students.values()
            if _sat(d) and d.get('gender') == 'Male'
        )
        gender_streams[s_name] = {'girls': girls, 'boys': boys}
        total_girls += girls
        total_boys += boys

    return {
        'streams': streams,
        'students_who_sat': students_who_sat,
        'students_absent': students_absent,
        'sat_ids': sat_ids,
        'student_ids': student_ids,
        'grade_name': grade_name,
        'subject_perf': subject_perf,
        'stream_stats': stream_stats,
        'grade_breakdown': grade_breakdown,
        'total_row': total_row,
        'overall_plv': overall_plv,
        'overall_mean_marks': overall_mean_marks,
        'overall_mean_points': overall_mean_points,
        'subject_breakdowns': subject_breakdowns,
        'gender_streams': gender_streams,
        'total_girls': total_girls,
        'total_boys': total_boys,
    }


# ── Snapshot-based report-card context builder ───────────────────────────────

def build_report_card_context_from_snapshot(
    school,
    grade,
    stream,
    exam_id,
    *,
    student_ids=None,
    include_chart_svg=True,
    is_admin=False,
):
    """
    Build report card context.

    Report cards require Mark objects with decorated attributes that can't be
    stored in a snapshot. This function always delegates to the live
    build_report_card_context which reads from ExamSummary (already cached
    by Celery on publish).

    The snapshot is used only by broadsheet/results views where the data
    format is simpler.
    """
    return build_report_card_context(
        school, grade, stream, exam_id,
        student_ids=student_ids,
        include_chart_svg=include_chart_svg,
        is_admin=is_admin,
    )


# ── Snapshot-based broadsheet data builder ───────────────────────────────────

def get_broadsheet_from_snapshot(school, grade, stream, year, term, exam_name):
    """
    Get broadsheet data from a pre-computed snapshot.

    Returns (student_data, subject_data, analysis_data) or None if no snapshot.
    """
    from ..models import ExamResultSnapshot

    snapshot = ExamResultSnapshot.get_latest(
        school=school,
        term=term,
        year=year,
        exam_name=exam_name,
        class_name=grade,
        stream=stream,
    )

    if not snapshot:
        return None

    return (
        snapshot.report_card_data or {},
        snapshot.broadsheet_data or {},
        snapshot.analysis_data or {},
    )


# ── Unified report-card context builder ──────────────────────────────────────

def build_report_card_context(
    school,
    grade,
    stream,
    exam_id,
    *,
    student_ids=None,
    include_chart_svg=True,
    is_admin=False,
):
    # `exam_id` may be an int PK, a numeric string, or a DB exam name like
    # "Opener Assessment" — the latter is what the bulk-PDF view receives.
    # Resolve to the canonical Exam row before doing anything else.
    from ..models import Exam as _Exam
    try:
        exam_pk = int(exam_id)
        exam = _Exam.all_objects.get(id=exam_pk, school=school, is_deleted=False)
    except (TypeError, ValueError, _Exam.DoesNotExist):
        exam = (
            _Exam.all_objects
            .filter(school=school, name=str(exam_id), is_deleted=False)
            .order_by('-year', 'term')
            .first()
        )
        if not exam:
            raise _Exam.DoesNotExist(
                f"No Exam matches id/name={exam_id!r} for school={school.pk}"
            )
    """
    Single source of truth for everything the report_card.html template needs.

    Used by:
      - report_forms_display       (students_mgmt.py) — web preview for the whole class
      - download_bulk_report_pdf   (pdf_exports.py)   — server-side PDF for a batch

    Returns a dict with the bulk "report context" structure:
        {
            'student_marks_list': [<per-student dict the template iterates>],
            'selected_year':      str,
            'selected_term':      str,
            'selected_assessment': str,           # display label ("End Term")
            'selected_assessment_raw': str,       # DB exam.name
            'selected_grade':      str,
            'selected_stream':     str,
            'class_count':         int,           # denominator for "X / Y" position
            'closing_date':        date|None,
            'opening_date':        date|None,
            'section_accent':      str (hex),
            'grade_descriptors':   list,          # for the descriptors table
            'max_points_per_subj': int,
            'sample_school_section': str,
            'sample_sub_section':     str|None,
        }

    The helper resolves the Exam once, prefetches the grading scale, fetches
    every student's marks + ExamSummary in flat queries (no N+1), and computes
    position / totals / PLV / chart data with a single uniform path so the
    on-screen preview and the printed PDF can never disagree.

    Falls back gracefully (no ValueError) when ExamSummary rows are missing —
    the original per-student mark list is aggregated in Python instead, which
    keeps historical reports renderable even if the Celery snapshot is stale.
    """
    import base64
    import json as _json

    from ..models import (
        ClassTeacherMasterComment,
        ExamSummary,
        Mark,
        SchoolHeadteacherComment,
        Student,
        Subject,
        SubjectAssignment,
    )
    from django.db.models import Sum
    from .constants import (
        LOWER_PRIMARY_SUBJECT_NAMES,
        LOWER_PRIMARY_SUBJECT_SHORT_MAP,
        PRIMARY_SUBJECT_NAMES,
        SUBJECT_DISPLAY_ORDER,
        SUBJECT_SHORT_MAP,
        PRIMARY_SUBJECT_SHORT_MAP,
    )
    from .exams import _get_primary_performance

    # ── 1. Exam already resolved above (int pk / string name accepted) ─────────
    year          = exam.year
    term          = exam.term
    db_assessment = exam.name

    # Term-date fallback for closing / opening dates on report cards
    _term_closing, _term_opening = resolve_term_dates(school, year, term)

    # ── 2. Determine section from a sample student ────────────────────────────
    students_qs = Student.all_objects.filter(
        school=school, class_name=grade, stream=stream, is_active=True,
    ).order_by('name')
    if student_ids:
        students_qs = students_qs.filter(id__in=student_ids)
    selected_students = list(students_qs)
    if not selected_students:
        return {
            'student_marks_list': [],
            'selected_year': year, 'selected_term': term,
            'selected_assessment': db_assessment, 'selected_assessment_raw': db_assessment,
            'selected_grade': grade, 'selected_stream': stream,
            'class_count': 0, 'closing_date': None, 'opening_date': None,
            'section_accent': '#305CDE', 'grade_descriptors': [],
            'max_points_per_subj': 8, 'sample_school_section': 'JSS',
            'sample_sub_section': None,
        }

    sample = selected_students[0]
    is_primary       = sample.school_section == 'PRIMARY'
    is_lower_primary = is_primary and sample.sub_section == 'LOWER'

    # ── 3. Prefetch grading & resolve descriptors once ─────────────────────────
    from .grading_engine import prefetch_school_grading, resolve_scale_fast
    prefetch_school_grading(school)
    grade_descriptors   = resolve_scale_fast(school.pk, sample.school_section, sample.sub_section)
    max_points_per_subj = max((e['points'] for e in grade_descriptors), default=(4 if is_primary else 8))

    # ── 4. Published subjects (single query) ──────────────────────────────────
    published_subject_codes = get_published_subject_codes(
        grade, stream, year, term, db_assessment,
        sub_section=sample.sub_section if is_primary else None,
        is_admin=is_admin,
    )
    published_subjects_qs = Subject.all_objects.filter(school=school, code__in=published_subject_codes)

    if is_lower_primary:
        subject_mapping = LOWER_PRIMARY_SUBJECT_NAMES
    elif is_primary:
        subject_mapping = PRIMARY_SUBJECT_NAMES
    else:
        subject_mapping = {s.code: s.name for s in published_subjects_qs}

    # ── 5. All marks for the class in a single index-optimized query ─────────
    all_marks_qs = Mark.all_objects.filter(
        school=school, year=year, term=term, exam_type=db_assessment,
        subject__in=published_subjects_qs, school_section=sample.school_section,
        class_name=grade, stream=stream,
    ).select_related('subject').order_by('subject', '-date_recorded', '-id')

    marks_by_student = {}
    for mark in all_marks_qs:
        marks_by_student.setdefault(mark.student_id, []).append(mark)
    # One cell per subject code — a stray/duplicate row must not print twice
    for _sid in marks_by_student:
        marks_by_student[_sid] = dedup_marks_latest_by_code(marks_by_student[_sid])

    # ── 6. Grade-wide ExamSummary for rank + counts ──────────────────────────
    summaries_qs = ExamSummary.all_objects.filter(
        school=school,
        class_name=grade, year=year, term=term, exam_name=db_assessment,
        school_section=sample.school_section, sub_section=sample.sub_section,
    ).filter(enrolled_or_graduated_q()).select_related('student')
    grade_sorted    = sorted(summaries_qs, key=lambda s: (-s.total_marks, -s.total_points))
    grade_rank_map  = {s.student_id: rank for rank, s in enumerate(grade_sorted, start=1)}
    total_class_count = len(grade_sorted)
    summaries_by_id = {s.student_id: s for s in summaries_qs}

    # ── 7. Bulk totals fallback (one query, all selected students) ────────────
    totals_map = {
        row['student_id']: row for row in
        Mark.all_objects.filter(
            school=school, year=year, term=term, exam_type=db_assessment,
            subject__in=published_subjects_qs, school_section=sample.school_section,
            student__in=selected_students,
        ).values('student_id').annotate(total_score=Sum('score'), total_pts=Sum('points'))
    }

    # ── 8. Class averages (Redis cached) ──────────────────────────────────────
    class_avg_map = get_cached_class_averages(
        school, grade, stream, year, term, db_assessment, published_subjects_qs,
    )

    # ── 9. Subject teacher map ────────────────────────────────────────────────
    teacher_map = {
        a.subject.code: (a.teacher_profile.get_full_title() if a.teacher_profile else '—')
        for a in SubjectAssignment.all_objects.filter(
            school=school, class_name=grade, stream=stream, is_active=True,
        ).select_related('teacher_profile__user', 'subject')
        if a.subject
    }

    # ── 10. Class teacher (exact assigned_task match, active teachers only) ──
    ct_q = resolve_class_teacher(school, grade, stream)
    class_teacher_name = ct_q.get_full_title() if ct_q else ""
    class_teacher_signature = ct_q.signature.url if (ct_q and ct_q.signature) else ""

    # ── 11. Master comments (class teacher + headteacher) ─────────────────────
    master_comment = fetch_class_teacher_comment(
        school, year, term, db_assessment, grade=grade, stream=stream,
    )
    school_ht_comment = fetch_school_ht_comment(
        school, year, term, db_assessment, section=sample.school_section,
    )

    # ── 12. Build per-student context dicts ───────────────────────────────────
    # Lower-primary subjects (ELA/KLA/MA/ILA) need their own short codes —
    # merge so Grade 1-3 charts never fall back to full overlapping names.
    _short_map = (
        {**LOWER_PRIMARY_SUBJECT_SHORT_MAP, **PRIMARY_SUBJECT_SHORT_MAP}
        if is_primary else SUBJECT_SHORT_MAP
    )

    student_marks_list = []
    for student in selected_students:
        marks = sorted(
            marks_by_student.get(student.id, []),
            key=lambda m: SUBJECT_DISPLAY_ORDER.get(m.subject.code, 99),
        )

        # Totals — try ExamSummary first, fall back to live aggregation
        summary = summaries_by_id.get(student.id)
        if summary:
            total_marks, total_points, assessed_subjects = (
                summary.total_marks, summary.total_points, summary.subject_count,
            )
        else:
            totals_row    = totals_map.get(student.id, {})
            total_marks   = totals_row.get('total_score') or 0
            total_points  = totals_row.get('total_pts') or 0
            valid_scores  = [m.score for m in marks if m.score is not None and not m.is_absent]
            assessed_subjects = len(valid_scores) if valid_scores else 0

        # Per-mark decoration (subject_name, teacher, class_avg, deviation)
        for mark in marks:
            mark.subject_name = subject_mapping.get(mark.subject.code, mark.subject.code)
            mark.teacher_name = teacher_map.get(mark.subject.code, '—')
            if is_primary and not mark.is_absent:
                pct = mark.score or 0
                mark.performance_level, mark.points = _get_primary_performance(
                    pct, school=school, section=student.school_section,
                    sub_section=student.sub_section,
                )
            class_avg = class_avg_map.get(mark.subject.code)
            mark.class_average = class_avg
            if class_avg is not None and mark.score is not None and not mark.is_absent:
                mark.deviation = round(mark.score - class_avg, 1)
            else:
                mark.deviation = None

        # Aggregates for the stat row
        if summary and summary.mean_points is not None:
            mean_points = float(summary.mean_points)
        else:
            mean_points = round(total_points / assessed_subjects, 1) if assessed_subjects else 0
        max_total_marks  = assessed_subjects * 100
        max_total_points = assessed_subjects * max_points_per_subj

        # Chart payload — identical for web and PDF (short_labels included)
        chart_labels       = [m.subject_name for m in marks if not m.is_absent]
        chart_short_labels = [_short_map.get(m.subject.code, m.subject_code if hasattr(m, 'subject_code') else m.subject.code) for m in marks if not m.is_absent]
        chart_student      = [m.score for m in marks if not m.is_absent]
        chart_class_avg    = [class_avg_map.get(m.subject.code, 0) for m in marks if not m.is_absent]

        chart_data_json = _json.dumps({
            'labels':       chart_labels,
            'short_labels': chart_short_labels,
            'student':      chart_student,
            'class_avg':    chart_class_avg,
            'student_name': student.name.split()[0] if student.name else 'Student',
            'class_name':   f"{student.class_name} {student.stream}".strip(),
        })
        chart_data_json_b64 = base64.b64encode(chart_data_json.encode('utf-8')).decode('ascii')

        # Server-side vector chart (used by the PDF path).
        # matplotlib with a long-lived Figure/Axes pair - see pdf_exports.py
        # for the rationale. Cached per (student, exam) in Redis.
        #
        # The key embeds the school's report-cache version token (Tier 3).
        # The old v6 key had NO invalidation: a 24h TTL meant that after a
        # mark edit the printed chart still showed the previous score for up
        # to a full day. Bumping the version in invalidate_report_caches()
        # makes every chart for that school regenerate on the next render.
        chart_svg = ''
        if include_chart_svg and chart_labels:
            from school.cache_keys import sanitize_cache_part
            _rc_ver = report_cache_version(school.pk)
            chart_cache_key = (
                f"student_chart_v7_{_rc_ver}_{student.id}_{year}_"
                f"{sanitize_cache_part(term)}_{sanitize_cache_part(db_assessment)}"
            )
            from django.core.cache import cache as _cache
            chart_svg = _cache.get(chart_cache_key)
            if not chart_svg:
                try:
                    from .pdf_exports import generate_premium_vector_chart_svg
                    chart_svg = generate_premium_vector_chart_svg(
                        chart_short_labels, chart_student, chart_class_avg,
                        student_name=student.name.split()[0] if student.name else 'Student',
                        class_name=f"{student.class_name} {student.stream}".strip(),
                    )
                    if chart_svg:
                        _cache.set(chart_cache_key, chart_svg, timeout=86400)
                except Exception:
                    chart_svg = ''

        # Position — prefer grade-wide sort; 0 means "no rank yet"
        position = grade_rank_map.get(student.id, 0)

        # Overall PLV (single source of truth — read from cache, else compute)
        if summary and summary.overall_plv:
            overall_plv = summary.overall_plv
        else:
            overall_plv = (
                '-' if assessed_subjects == 0
                else calculate_primary_plv(
                    total_marks, assessed_subjects,
                    sub_section=student.sub_section, school=school,
                    section=student.school_section,
                ) if is_primary
                else calculate_report_plv(
                    total_points, total_marks, school=school,
                    section=student.school_section,
                )
            )

        # Class-teacher + headteacher comment selection (live -> frozen fallback)
        class_teacher_remark = ''
        headteacher_comment  = ''
        closing_date         = None
        opening_date         = None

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
            'student':              student,
            'marks':                list(marks),
            'total_marks':          total_marks,
            'total_points':         total_points,
            'overall_plv':          overall_plv,
            'mean_points':          mean_points,
            'mean_points_max':      max_points_per_subj,
            'max_total_marks':      max_total_marks,
            'max_total_points':     max_total_points,
            'grade_descriptors':    grade_descriptors,
            'chart_data_json':      chart_data_json,
            'chart_data_json_b64':  chart_data_json_b64,
            'chart_svg':            chart_svg or '',
            'class_teacher_remark': class_teacher_remark,
            'class_teacher_name':   class_teacher_name,
            'class_teacher_signature': class_teacher_signature,
            'headteacher_comment':  headteacher_comment,
            'headteacher_signature': school.headteacher_signature.url if getattr(school, 'headteacher_signature', None) else '',
            'closing_date':         closing_date,
            'opening_date':         opening_date,
            'position':             position,
            'class_count':          total_class_count,
        })

    student_marks_list.sort(key=lambda x: (x['position'] == 0, x['position']))

    # ── 13. Section accent colour ──────────────────────────────────────────────
    _section_colors = {'JSS': '#305CDE', 'PRIMARY': '#00674F', 'LOWER_PRIMARY': '#B45309'}
    if is_lower_primary:
        section_accent = _section_colors['LOWER_PRIMARY']
    elif is_primary:
        section_accent = _section_colors['PRIMARY']
    else:
        section_accent = _section_colors['JSS']

    # Display label for the assessment ("End Term", "Mid Term", "Opener")
    _lower = db_assessment.lower()
    if 'end' in _lower:
        display_assessment = 'End Term'
    elif 'mid' in _lower:
        display_assessment = 'Mid Term'
    elif 'open' in _lower:
        display_assessment = 'Opener'
    else:
        display_assessment = db_assessment

    return {
        'student_marks_list':      student_marks_list,
        'selected_year':           year,
        'selected_term':           term,
        'selected_assessment':     display_assessment,
        'selected_assessment_raw': db_assessment,
        'selected_grade':          grade,
        'selected_stream':         stream,
        'class_count':             total_class_count,
        'closing_date':            master_comment.closing_date if master_comment else None,
        'opening_date':            master_comment.opening_date if master_comment else None,
        'section_accent':          section_accent,
        'grade_descriptors':       grade_descriptors,
        'max_points_per_subj':     max_points_per_subj,
        'sample_school_section':   sample.school_section,
        'sample_sub_section':      sample.sub_section,
    }


# ── Atomic mark upsert (PostgreSQL SELECT FOR UPDATE + single write) ──────────

def upsert_mark(
    school_id, student_id, subject_id, school_section, sub_section,
    score, raw_score, maximum_marks, is_absent,
    primary_raw_score, primary_performance_point, primary_descriptor,
    performance_level, points,
    term, year, exam_type,
):
    """
    Atomic single-row upsert, race-free under high concurrency.

    Flow:
      0. Transaction-scoped Postgres advisory lock keyed on the natural
         (school, student, subject, term, year, exam_type, section,
         sub_section) tuple. SELECT FOR UPDATE cannot lock a row that
         does not exist yet, so two first-time saves of the same cell
         used to both INSERT; on JSS (sub_section NULL) the unique
         constraint treats NULLs as distinct and BOTH rows survived.
      1. SELECT ... FOR UPDATE — lock the existing row (if any).
      2. Exists → UPDATE in place (version bumped, updated_at stamped).
      3. Missing → INSERT; a unique-constraint IntegrityError is caught
         and retried as an UPDATE so a lost race never surfaces as a 500.

    Returns the mark ID.
    """
    import hashlib
    import logging

    from django.db import IntegrityError, connection, transaction
    from django.db.models import F
    from django.utils import timezone

    log = logging.getLogger("students.helpers")

    class _MarkProxy:
        """Lightweight stand-in for a Mark instance so compute_mark_checksum works."""
        __slots__ = (
            'school_id', 'student_id', 'subject', 'score', 'raw_score',
            'maximum_marks', 'is_absent', 'term', 'year', 'exam_type',
            'performance_level', 'points',
        )

        def __init__(self, **kw):
            for k, v in kw.items():
                setattr(self, k, v)

    def _compute_checksum(**kw):
        proxy = _MarkProxy(**kw)
        return compute_mark_checksum(proxy)

    # Filter kwargs shared by SELECT, INSERT, UPDATE
    _filter = dict(
        school_id=school_id,
        student_id=student_id,
        term=term,
        exam_type=exam_type,
        year=year,
        school_section=school_section,
    )
    if subject_id is not None:
        _filter['subject_id'] = subject_id
    else:
        _filter['subject_id__isnull'] = True
    if sub_section is not None:
        _filter['sub_section'] = sub_section
    else:
        _filter['sub_section__isnull'] = True

    checksum = _compute_checksum(
        school_id=school_id, student_id=student_id, subject=subject_id,
        score=score, raw_score=raw_score, maximum_marks=maximum_marks,
        is_absent=is_absent, term=term, year=year, exam_type=exam_type,
        performance_level=performance_level, points=points,
    )

    def _do_update(existing_pk):
        Mark.all_objects.filter(pk=existing_pk).update(
            score=score,
            raw_score=raw_score,
            maximum_marks=maximum_marks,
            is_absent=is_absent,
            primary_raw_score=primary_raw_score,
            primary_performance_point=primary_performance_point,
            primary_descriptor=primary_descriptor,
            performance_level=performance_level,
            points=points,
            integrity_checksum=checksum,
            version=F('version') + 1,
            updated_at=timezone.now(),
        )
        return existing_pk

    with transaction.atomic():
        # ── Advisory lock: serialise first-time INSERTs of the same cell ──
        _lock_material = "|".join(
            "" if v is None else str(v)
            for v in (school_id, student_id, subject_id, term, year,
                      exam_type, school_section, sub_section)
        )
        _lock_id = int.from_bytes(
            hashlib.sha256(_lock_material.encode("utf-8")).digest()[:8],
            "big", signed=True,
        )
        try:
            if connection.vendor == "postgresql":
                with connection.cursor() as cursor:
                    cursor.execute("SELECT pg_advisory_xact_lock(%s)", [_lock_id])
        except Exception:
            # Never fail a save over the lock; IntegrityError retry below
            # still covers the constraint-backed sections.
            log.warning("upsert_mark: advisory lock unavailable", exc_info=True)

        existing = (
            Mark.all_objects
            .select_for_update(nowait=False)
            .filter(**_filter)
            .order_by("id")
            .first()
        )

        if existing:
            return _do_update(existing.pk)

        try:
            # Nested atomic = savepoint, so a IntegrityError does not
            # abort the outer transaction before the retry can run.
            with transaction.atomic():
                mark = Mark.all_objects.create(
                    school_id=school_id,
                    student_id=student_id,
                    subject_id=subject_id,
                    school_section=school_section,
                    sub_section=sub_section,
                    score=score,
                    raw_score=raw_score,
                    maximum_marks=maximum_marks,
                    is_absent=is_absent,
                    primary_raw_score=primary_raw_score,
                    primary_performance_point=primary_performance_point,
                    primary_descriptor=primary_descriptor,
                    performance_level=performance_level,
                    points=points,
                    term=term,
                    year=year,
                    exam_type=exam_type,
                    integrity_checksum=checksum,
                )
            return mark.pk
        except IntegrityError:
            # A concurrent writer won the INSERT race (or pre-existing
            # duplicates tripped the constraint). Re-read under lock and
            # update the surviving row instead of surfacing a 500.
            existing = (
                Mark.all_objects
                .select_for_update(nowait=False)
                .filter(**_filter)
                .order_by("id")
                .first()
            )
            if existing:
                return _do_update(existing.pk)
            raise


# ── Report Forms Cache Helpers ──────────────────────────────────────────────

def get_report_forms_cache_key(school_id, grade, stream, exam_id, is_admin=False):
    """Generate a cache key for report forms display.

    ``is_admin`` segments the entry by role. The admin and class-teacher
    renderers build visibly different contexts (all_objects vs objects
    comment managers, school-wide vs class-scoped published subjects) from
    the same grade/stream/exam, so without the segment a teacher and an
    admin would read each other's cached payload.
    """
    from school.cache_keys import sanitize_cache_part
    return (
        f"report_forms:{school_id}:"
        f"{sanitize_cache_part(grade)}:{sanitize_cache_part(stream)}:{exam_id}:"
        f"{'adm' if is_admin else 'tch'}"
    )


def invalidate_report_forms_cache(school_id, grade=None, stream=None, exam_id=None):
    """
    Evict cached report forms data when marks are modified.
    If grade/stream/exam_id are provided, evict only that specific key.
    Otherwise, evict all report_forms cache entries for the school.
    """
    if grade and stream and exam_id:
        # Both role variants must go — callers never know who warmed the key.
        for is_admin in (True, False):
            key = get_report_forms_cache_key(
                school_id, grade, stream, exam_id, is_admin=is_admin,
            )
            try:
                cache.delete(key)
            except Exception:
                pass
    else:
        # Evict all report_forms cache entries for this school
        _delete_cache_key_pattern(f"report_forms:{school_id}:*")