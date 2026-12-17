"""
Celery tasks for the premium CSV Student Onboarding Engine.

Processes uploaded CSV files in background micro-batches of 100 records.
Supports upsert via composite unique key: (school_id, admission_no).
"""

import logging
import os

from asgiref.sync import async_to_sync
from celery import shared_task
from channels.layers import get_channel_layer
from django.core.cache import caches
from django.db import transaction
from django.db.models import Q

logger = logging.getLogger("students.csv_tasks")

csv_cache = caches["csv_upload"]

CHUNK_SIZE = 100


def _send_progress(upload_id, data):
    """Push progress to db-backed cache (cross-process safe) and WebSocket."""
    csv_cache.set(f"csv_progress_{upload_id}", data, timeout=600)
    channel_layer = get_channel_layer()
    if channel_layer is not None:
        try:
            async_to_sync(channel_layer.group_send)(
                f"upload_{upload_id}",
                {"type": "upload_progress", "data": data},
            )
        except Exception:
            pass


# ── SMS dispatch worker ────────────────────────────────────────────────────

@shared_task(bind=True, max_retries=3, default_retry_delay=15)
def dispatch_sms_campaign(self, campaign_id, school_id):
    """Ship one SMS campaign in chunks (queued -> sent -> delivered).

    The engine's claim protocol (FOR UPDATE SKIP LOCKED) makes this task
    re-entrant: a retry or a racing self-heal nudge can never double-send
    or double-bill a recipient.
    """
    from .sms.engine import dispatch_campaign

    try:
        return dispatch_campaign(campaign_id, school_id)
    except Exception as exc:
        logger.exception(
            "dispatch_sms_campaign crashed campaign=%s school=%s",
            campaign_id, school_id,
        )
        # Broker-visible failure → engine.enqueue_dispatch already fell back
        # to an inline run when .delay() itself failed; here the task DID
        # start, so retry with backoff before marking the campaign FAILED.
        try:
            raise self.retry(exc=exc)
        except self.MaxRetriesExceededError:
            from .models import SmsCampaign

            SmsCampaign.all_objects.filter(pk=campaign_id).update(
                status="FAILED",
            )
            return {"status": "failed", "error": str(exc)}


def _send_complete(upload_id, data):
    """Push completion to db-backed cache (cross-process safe) and WebSocket."""
    csv_cache.set(f"csv_result_{upload_id}", data, timeout=600)
    csv_cache.delete(f"csv_progress_{upload_id}")
    channel_layer = get_channel_layer()
    if channel_layer is not None:
        try:
            async_to_sync(channel_layer.group_send)(
                f"upload_{upload_id}",
                {"type": "upload_complete", "data": data},
            )
        except Exception:
            pass


@shared_task(bind=True, max_retries=2, default_retry_delay=10)
def process_csv_upload(self, upload_id, school_id, rows_json, section='JSS'):
    """
    Main background task. Receives the full mapped CSV payload as a JSON list.
    Processes in chunks of CHUNK_SIZE to keep memory low.
    """
    total = len(rows_json)

    try:
        pass
    except Exception as e:
        _send_complete(upload_id, {
            "status": "error", "processed": 0, "total": total,
            "created": 0, "updated": 0, "skipped": total,
            "errors": [f"Import error: {e}"],
            "message": f"Failed to start: {e}",
        })
        return {"status": "error", "errors": [str(e)]}

    try:
        _run_csv_upload(upload_id, school_id, rows_json, section, total)
    except Exception as e:
        logger.exception("process_csv_upload CRASHED")
        _send_complete(upload_id, {
            "status": "error",
            "processed": 0, "total": total,
            "created": 0, "updated": 0, "skipped": total,
            "errors": [f"Unexpected worker error: {e}"],
            "message": f"Worker crashed: {e}",
        })
        return {"status": "error", "errors": [str(e)]}


def _run_csv_upload(upload_id, school_id, rows_json, section, total):
    from students.models import Grade, School, Stream, Student

    processed = 0
    created = 0
    updated = 0
    skipped = 0
    errors = []

    _send_progress(upload_id, {
        "status": "processing",
        "processed": 0,
        "total": total,
        "created": 0,
        "updated": 0,
        "skipped": 0,
        "errors": [],
        "message": f"Worker started — processing {total} records...",
    })

    try:
        school = School.objects.get(pk=school_id)
    except School.DoesNotExist:
        errors.append(f"School with id={school_id} does not exist.")
        _send_complete(upload_id, {
            "status": "error",
            "processed": 0, "total": total,
            "created": 0, "updated": 0, "skipped": total, "errors": errors,
            "message": "School not found. Upload aborted.",
        })
        return {"status": "error", "errors": errors}

    # ✅ FIX 4: Pre-fetch valid classes and streams ONCE before the loop
    #           Previously this ran 2 DB queries per row — fatal for large files
    #           Always union with ALL_VALID_CLASSES so classes not yet in the
    #           Grade table (e.g. Grade 3 when only JSS grades exist) are still accepted.
    from students.views.constants import ALL_VALID_CLASSES
    valid_classes = set(
        Grade.all_objects.filter(school=school).values_list("name", flat=True)
    ) | ALL_VALID_CLASSES

    valid_streams = set(
        Stream.all_objects.filter(school=school).values_list("name", flat=True)
    )
    if not valid_streams:
        valid_streams = set(Stream.all_objects.values_list("name", flat=True))

    valid_terms = set(dict(Student.TERM_CHOICES).keys())
    valid_genders = set(dict(Student.GENDER_CHOICES).keys())
    valid_religions = set(dict(Student.RELIGION_CHOICES).keys())

    # ── SECTION GUARD: strict pre-flight ──────────────────────────────────
    # Reject the WHOLE upload if any row has a class_name that does not
    # belong to the active workspace section. This prevents accidentally
    # importing a JSS student into the Primary section, or vice versa.
    from students.views.constants import (
        LOWER_PRIMARY_CLASSES, UPPER_PRIMARY_CLASSES,
        classes_for_section, validate_rows_for_section,
    )
    # PRIMARY workspace accepts BOTH LOWER (Grades 1-3) and UPPER (Grades 4-6)
    # because they're the same institution, just two sub-sections.
    if section == 'PRIMARY':
        allowed_classes = LOWER_PRIMARY_CLASSES | UPPER_PRIMARY_CLASSES
    else:
        allowed_classes = classes_for_section(section)
    if allowed_classes is None or not allowed_classes:
        # Unknown section token — refuse to proceed.
        msg = f"Unknown workspace section {section!r}. Upload aborted."
        errors.append(msg)
        _send_complete(upload_id, {
            "status": "error", "processed": 0, "total": total,
            "created": 0, "updated": 0, "skipped": total, "errors": errors,
            "message": msg,
        })
        return {"status": "error", "errors": errors}
    ok, section_errors, offending = validate_rows_for_section(rows_json, section)
    if not ok:
        msg = (
            f"Upload REJECTED: {len(offending)} class(es) outside the {section} "
            f"workspace ({sorted(offending)}). All rows must belong to {section}. "
            f"Switch workspaces or fix the CSV."
        )
        errors.append(msg)
        # Surface the first 20 offending rows so the user can fix their CSV.
        errors.extend(section_errors[:20])
        _send_complete(upload_id, {
            "status": "error", "processed": 0, "total": total,
            "created": 0, "updated": 0, "skipped": total, "errors": errors,
            "message": msg,
        })
        return {"status": "error", "errors": errors}

    for chunk_start in range(0, total, CHUNK_SIZE):
        chunk = rows_json[chunk_start: chunk_start + CHUNK_SIZE]
        chunk_created, chunk_updated, chunk_skipped, chunk_errors = _process_chunk(
            school, chunk, chunk_start, section,
            valid_classes, valid_streams, valid_terms, valid_genders, valid_religions,
        )
        created += chunk_created
        updated += chunk_updated
        skipped += chunk_skipped
        errors.extend(chunk_errors)
        processed += len(chunk)

        _send_progress(upload_id, {
            "status": "processing",
            "processed": processed,
            "total": total,
            "created": created,
            "updated": updated,
            "skipped": skipped,
            "errors": errors[-10:],
            "message": f"Processed {processed}/{total}...",
        })

    status = "completed" if not errors else "completed_with_errors"
    summary = {
        "status": status,
        "processed": processed,
        "total": total,
        "created": created,
        "updated": updated,
        "skipped": skipped,
        "errors": errors,
        "message": f"Done: {created} created, {updated} updated, {skipped} skipped out of {total} records.",
    }

    _send_complete(upload_id, summary)
    return summary


def _process_chunk(school, chunk, offset, section,
                   valid_classes, valid_streams, valid_terms,
                   valid_genders, valid_religions):
    """
    Process a single chunk of up to CHUNK_SIZE rows.
    Validation sets are passed in (pre-fetched once) instead of queried per row.
    """
    from students.models import Guardian, Student

    created = 0
    updated = 0
    skipped = 0
    errors = []

    for i, row in enumerate(chunk):
        row_num = offset + i + 2
        s_name = (row.get("student_name") or "").strip()
        p_phone = (row.get("parent_phone") or "").strip()
        p_name  = (row.get("parent_name") or "").strip()
        cls     = (row.get("class_name") or "").strip()
        strm    = (row.get("stream") or "").strip()
        adm     = (row.get("admission_no") or "").strip()

        if p_phone and len(p_phone) == 9 and p_phone[0] in ('7', '1'):
            p_phone = '0' + p_phone

        if not s_name or not p_phone or not p_name or not cls or not strm:
            skipped += 1
            errors.append(f"Row {row_num}: Missing required fields (skipped)")
            continue

        lowercase_valid_classes = {str(c).lower().strip() for c in valid_classes}
        if cls.lower().strip() not in lowercase_valid_classes:
            skipped += 1
            errors.append(f"Row {row_num}: Invalid class '{cls}' (skipped)")
            continue

       
        if strm not in valid_streams:
            skipped += 1
            errors.append(f"Row {row_num}: Invalid stream '{strm}' (skipped)")
            continue

        term       = (row.get("term") or "Term 1").strip() or "Term 1"
        gender     = (row.get("gender") or "Not Specified").strip() or "Not Specified"
        religion   = (row.get("religion") or "None").strip() or "None"
        assessment_no = (row.get("assessment_no") or "").strip()

        if term not in valid_terms:
            term = "Term 1"
        if gender not in valid_genders:
            gender = "Not Specified"
        if religion not in valid_religions:
            religion = "None"

        try:
            with transaction.atomic():
                guardian_obj, _ = Guardian.all_objects.get_or_create(
                    school=school,
                    phone=p_phone,
                    defaults={"name": p_name, "school_section": section},
                )

                if adm:
                    existing = Student.all_objects.filter(
                        school=school, admission_no=adm
                    ).first()
                    if existing:
                        existing.name          = s_name
                        existing.class_name    = cls
                        existing.stream        = strm
                        existing.term          = term
                        existing.guardian      = guardian_obj
                        existing.assessment_no = assessment_no
                        existing.religion      = religion
                        existing.gender        = gender
                        # Auto-set sub_section based on class_name
                        try:
                            grade_num = int(cls.replace('Grade ', ''))
                            existing.sub_section = 'LOWER' if grade_num <= 3 else 'UPPER'
                        except (ValueError, AttributeError):
                            pass
                        existing.save()
                        updated += 1
                    else:
                        # Auto-set sub_section based on class_name
                        sub_section_val = None
                        try:
                            grade_num = int(cls.replace('Grade ', ''))
                            sub_section_val = 'LOWER' if grade_num <= 3 else 'UPPER'
                        except (ValueError, AttributeError):
                            pass
                        Student.all_objects.create(
                            school=school,
                            admission_no=adm,
                            assessment_no=assessment_no,
                            name=s_name,
                            class_name=cls,
                            stream=strm,
                            term=term,
                            guardian=guardian_obj,
                            religion=religion,
                            gender=gender,
                            school_section=section,
                            sub_section=sub_section_val or '',
                        )
                        created += 1
                else:
                    # Auto-set sub_section based on class_name
                    sub_section_val = None
                    try:
                        grade_num = int(cls.replace('Grade ', ''))
                        sub_section_val = 'LOWER' if grade_num <= 3 else 'UPPER'
                    except (ValueError, AttributeError):
                        pass
                    next_no = _next_admission_number(school, school_section=section)
                    suffix = 'P' if section == 'PRIMARY' else 'J'
                    Student.all_objects.create(
                        school=school,
                        admission_no=f"{next_no:03}{suffix}",
                        assessment_no=assessment_no,
                        name=s_name,
                        class_name=cls,
                        stream=strm,
                        term=term,
                        guardian=guardian_obj,
                        religion=religion,
                        gender=gender,
                        school_section=section,
                        sub_section=sub_section_val or '',
                    )
                    created += 1

        except Exception as e:
            skipped += 1
            errors.append(f"Row {row_num}: DB error — {e}")

    return created, updated, skipped, errors


# ╔═══════════════════════════════════════════════════════════════════════════╗
# ║  ADMISSION NUMBER — SINGLE SOURCE OF TRUTH                              ║
# ║  DO NOT duplicate this function. All callers must import from here.      ║
# ║  Run tests/test_admission_numbers.py to verify after any change.         ║
# ╚═══════════════════════════════════════════════════════════════════════════╝
def _next_admission_number(school, school_section=None):
    """Get the next available admission number for a school.

    ADMISSION NUMBER RULES (DO NOT CHANGE):
    ─────────────────────────────────────────
    • PRIMARY section: both LOWER and UPPER sub-sections share ONE number series.
      Example: if highest is 344, next is 345 regardless of sub-section.
    • JSS section: has its OWN independent number series.
      Example: if highest JSS is 450, next JSS is 451.
    • Numbers are 3-digit zero-padded (e.g. "001", "345", "450").
    • The school_section parameter must be the DB value ('PRIMARY' or 'JSS'),
      NOT the workspace token ('LOWER_PRIMARY'). Callers must normalize first.
    """
    from students.models import Student

    # SAFETY: Normalize workspace token to DB value (defensive)
    if school_section == 'LOWER_PRIMARY':
        school_section = 'PRIMARY'

    # Base query: admission numbers ending with P or J suffix
    qs = Student.all_objects.filter(school=school, admission_no__regex=r'^[0-9]+[PJ]$')

    if school_section == 'PRIMARY':
        # PRIMARY = both sub-sections share one series
        qs = qs.filter(school_section='PRIMARY', sub_section__in=['LOWER', 'UPPER', None, ''])
    elif school_section == 'JSS':
        # JSS = independent series, no sub_section
        qs = qs.filter(school_section='JSS', sub_section__isnull=True)
    else:
        # Unknown section — return 1 as safe fallback
        return 1

    last = qs.order_by("-admission_no").values_list("admission_no", flat=True).first()
    if last:
        num_part = last[:-1]  # strip P or J suffix
        if num_part.isdigit():
            return int(num_part) + 1
    return qs.count() + 1


# ═══════════════════════════════════════════════════════════════════════
# ExamSummary — pre-calculated snapshots for fast report card rendering
# ═══════════════════════════════════════════════════════════════════════

@shared_task(bind=True, max_retries=3, default_retry_delay=15)
def populate_exam_summaries(
    self,
    school_id,
    grade,
    year,
    term,
    exam_name,
    school_section,
    sub_section=None,
):
    """
    Bulk-create/update ExamSummary rows for every student in a grade.

    Triggered by the admin when clicking "Publish" on a subject sheet.
    Computes totals, rankings, PLV, and frozen comments for ALL students
    in the grade — not just those with marks — so ranking is always complete.

    The task is idempotent: re-running it replaces all existing summaries
    for the (school, grade, year, term, exam) key set.

    Args:
        school_id:  int — School.pk
        grade:      str — e.g. "Grade 7"
        year:       int — e.g. 2026
        term:       str — e.g. "Term 2"
        exam_name:  str — e.g. "Opener Assessment"
        school_section: str — 'PRIMARY' or 'JSS'
        sub_section: str or None — 'LOWER' or 'UPPER' (PRIMARY only)
    """
    from collections import defaultdict
    from decimal import Decimal

    from django.db import transaction

    from .models import ExamSummary, Mark, School, Student

    logger = logging.getLogger("students.exam_summaries")

    try:
        school = School.objects.get(pk=school_id)
    except School.DoesNotExist:
        logger.error("populate_exam_summaries: school_id=%s not found", school_id)
        return {"status": "error", "message": "School not found"}

    try:
        # ── 1. Aggregate marks per student (deduped by subject code) ──────
        # Display paths keep only the latest mark per subject code (a stray
        # row under a duplicate Subject or a double-submit must not count
        # twice), so summaries must aggregate the same way or totals would
        # be inflated relative to the printed cells.
        # class_name/stream are Mark's own cohort snapshots: the grade and
        # stream the learner SAT this exam in. A live student join would
        # re-point last year's marks at whichever grade the learner occupies
        # after the New-Year promotion.
        raw_marks = (
            Mark.all_objects.filter(
                school=school,
                class_name=grade,
                year=year,
                term=term,
                exam_type=exam_name,
                school_section=school_section,
                sub_section=sub_section,
            )
            .values('student_id', 'subject__code', 'score', 'points',
                    'date_recorded', 'id', 'stream')
        )

        mark_ids = set()
        mark_streams = {}
        latest = {}
        for row in raw_marks:
            mark_ids.add(row['student_id'])
            if row['stream']:
                mark_streams.setdefault(row['student_id'], row['stream'])
            code = row['subject__code']
            if code is None:
                continue
            key = (row['student_id'], code)
            rank_key = (
                (1, row['date_recorded'], row['id'])
                if row['date_recorded'] is not None
                else (0, None, row['id'])
            )
            cur = latest.get(key)
            if cur is None or rank_key > cur[0]:
                latest[key] = (rank_key, row['score'] or 0, row['points'] or 0)

        student_marks = {}
        for (sid, _code), (_rk, score, points) in latest.items():
            agg = student_marks.setdefault(
                sid, {'total_marks': 0, 'total_points': 0, 'subject_count': 0}
            )
            agg['total_marks'] += score
            agg['total_points'] += points
            agg['subject_count'] += 1

        # ── 2. Fetch the cohort this exam belongs to ────────────────────────
        # A current exam reads the live active roster (learners not yet
        # marked still appear with 0); withdrawn/removed learners must not
        # sit in the ranking or inflate the "position X of Y" denominator.
        # Once the New-Year promotion has moved this cohort on, the live rows
        # describe the NEXT grade — and 🎓 graduates are no longer is_active —
        # so the roster is rebuilt from mark_ids: the learners who actually
        # sat (the mark query above already scoped their section).
        from .promotion import latest_promotion_year

        promo_year = latest_promotion_year(school)
        historical = promo_year is not None and (year is None or int(year) < promo_year)

        if historical:
            # Cohort = everyone who sat (mark snapshot) ∪ everyone this exam
            # already has summaries for (fully-absent learners have no marks
            # but must keep their place in the ranking denominator — and a
            # re-publish must never shrink the cohort it replaces).
            prior_ids = set(
                ExamSummary.all_objects.filter(
                    school=school, class_name=grade, year=year, term=term,
                    exam_name=exam_name, school_section=school_section,
                    sub_section=sub_section,
                ).values_list('student_id', flat=True)
            )
            cohort_ids = mark_ids | prior_ids
            roster = Student.all_objects.filter(
                school=school, id__in=cohort_ids,
            ).filter(Q(is_active=True) | Q(status='Graduated'))
        else:
            student_filter = {
                'school': school,
                'class_name': grade,
                'is_active': True,
            }
            if school_section == 'PRIMARY':
                if sub_section:
                    student_filter['sub_section'] = sub_section
                else:
                    student_filter['school_section'] = 'PRIMARY'
            elif school_section == 'JSS':
                student_filter['school_section'] = 'JSS'
            else:
                student_filter['school_section'] = school_section
            roster = Student.all_objects.filter(**student_filter)

        all_students = list(roster)
        student_ids = [s.id for s in all_students]

        # ── 3. Compute stream_rank and grade_rank in Python ────────────────
        # The admin's ranking method (Publish Results → Ranking Criteria)
        # decides the order: mean marks → average mark per subject first,
        # mean points → average points per subject first; the raw total of
        # the same metric breaks ties, then student id for stability.
        from .models import Exam

        ranking_method = 'mean_marks'
        exam_row = Exam.all_objects.filter(
            school=school, name=exam_name, year=year, term=term,
            school_section=school_section, sub_section=sub_section,
        ).first()
        if exam_row:
            ranking_method = exam_row.ranking_method or 'mean_marks'

        def _rank_key(sid):
            m = student_marks.get(sid, {})
            count = m.get('subject_count', 0) or 0
            total_m = m.get('total_marks', 0)
            total_p = m.get('total_points', 0)
            mean_m = (total_m / count) if count else 0
            mean_p = (total_p / count) if count else 0
            if ranking_method == 'mean_points':
                return (-mean_p, -total_p, sid)
            return (-mean_m, -total_m, sid)

        grade_sorted = sorted(student_ids, key=_rank_key)
        grade_ranks = {}
        for rank, sid in enumerate(grade_sorted, start=1):
            grade_ranks[sid] = rank

        stream_groups = defaultdict(list)
        for s in all_students:
            # the stream the learner SAT in — their live stream can change
            # after a merge/split New-Year promotion
            stream_groups[mark_streams.get(s.id) or s.stream].append(s.id)

        stream_ranks = {}
        for stream_name, sids in stream_groups.items():
            sids_sorted = sorted(sids, key=_rank_key)
            for rank, sid in enumerate(sids_sorted, start=1):
                stream_ranks[sid] = rank

        # ── 4. Resolve PLV and frozen comments per student ─────────────────
        latest_marks = (
            Mark.all_objects.filter(
                school=school,
                student_id__in=student_ids,
                year=year,
                term=term,
                exam_type=exam_name,
                school_section=school_section,
                sub_section=sub_section,
            )
            .order_by('student_id', '-date_recorded', '-id')
        )
        latest_mark_map = {}
        for m in latest_marks:
            if m.student_id not in latest_mark_map:
                latest_mark_map[m.student_id] = m

        # ── 5. Build ExamSummary objects ───────────────────────────────────
        summaries = []
        for student in all_students:
            sid = student.id
            m = student_marks.get(sid, {})
            total_marks = m.get('total_marks', 0)
            total_points = m.get('total_points', 0)
            subject_count = m.get('subject_count', 0)

            if school_section == 'PRIMARY':
                from .views.helpers import calculate_primary_plv
                overall_plv = calculate_primary_plv(
                    total_marks, subject_count,
                    sub_section=sub_section, school=school, section=school_section,
                )
            else:
                from .views.helpers import calculate_report_plv
                overall_plv = calculate_report_plv(total_points, total_marks, school=school, section=school_section)

            mean_points = (
                Decimal(str(total_points)) / Decimal(str(subject_count))
                if subject_count else Decimal('0')
            )

            latest = latest_mark_map.get(sid)
            frozen_ct = latest.frozen_class_teacher_comment if latest else ""
            frozen_ht = latest.frozen_headteacher_comment if latest else ""
            frozen_close = latest.frozen_closing_date if latest else None
            frozen_open = latest.frozen_opening_date if latest else None

            summaries.append(ExamSummary(
                school=school,
                student_id=sid,
                term=term,
                year=year,
                exam_name=exam_name,
                school_section=school_section,
                sub_section=sub_section,
                # cohort snapshot: the grade/stream the learner SAT in —
                # explicit, so __init__ never grabs their post-promotion class
                class_name=grade,
                stream=mark_streams.get(sid) or student.stream,
                total_marks=total_marks,
                total_points=total_points,
                mean_points=mean_points,
                subject_count=subject_count,
                overall_plv=overall_plv,
                stream_rank=stream_ranks.get(sid, 0),
                grade_rank=grade_ranks.get(sid, 0),
                frozen_class_teacher_comment=frozen_ct,
                frozen_headteacher_comment=frozen_ht,
                frozen_closing_date=frozen_close,
                frozen_opening_date=frozen_open,
            ))

        # ── 6. Atomic bulk upsert ──────────────────────────────────────────
        with transaction.atomic():
            # Snapshot delete: only this grade's summaries for this exam.
            # Joining the live student would miss the previous cohort's rows
            # (their learners now sit in the next grade) and could wipe the
            # NEXT grade's summaries when names collide after promotion.
            ExamSummary.all_objects.filter(
                school=school,
                class_name=grade,
                year=year,
                term=term,
                exam_name=exam_name,
                school_section=school_section,
                sub_section=sub_section,
            ).delete()

            if summaries:
                ExamSummary.all_objects.bulk_create(summaries, batch_size=200)

        count = len(summaries)
        logger.info(
            "populate_exam_summaries: school=%s grade=%s %s T%s [%s] — %s summaries created",
            school_id, grade, year, term, exam_name, count,
        )
        return {
            "status": "completed",
            "school_id": school_id,
            "grade": grade,
            "year": year,
            "term": term,
            "exam_name": exam_name,
            "summaries_created": count,
        }

    except Exception as exc:
        logger.error(
            "populate_exam_summaries FAILED: school=%s grade=%s %s T%s [%s] — %s",
            school_id, grade, year, term, exam_name, exc,
        )
        raise self.retry(exc=exc)


# ═══════════════════════════════════════════════════════════════════════
#  BULK REPORT CARD PDF — Background Generation with Progress Tracking
# ═══════════════════════════════════════════════════════════════════════

pdf_cache = caches["pdf_generation"]

PDF_CHUNK_SIZE = 100
PDF_MAX_RETRIES = 2
PDF_RETRY_BACKOFF = 3  # seconds
PDF_MAX_SIZE_BYTES = 50 * 1024 * 1024  # 50 MB
# Per-student compiled-PDF fragment cache (Tier 2 of the report-card speed-up).
# 15 min is long enough to absorb a teacher re-printing the same class and
# short enough that a mark edit followed by a version bump never serves stale
# bytes. 845 KiB x 102 students = ~84 MiB per class; combined with a
# maxmemory + allkeys-lru Redis this stays well inside a 512 MiB budget.
PDF_FRAGMENT_TTL = 900  # seconds
PDF_FRAGMENT_PREFIX = "rcpdf"


def _pdf_worker_initializer():
    """ProcessPoolExecutor initializer — MUST be module-level to be picklable.

    Windows uses the 'spawn' start method: every child re-imports the world
    from scratch and never runs django.setup(). Unpickling the submitted
    partial(_compile_single_student_pdf, ...) triggers `import students.views`,
    which imports students.models, which raises AppRegistryNotReady. Every
    future then dies with BrokenProcessPool and _compile_chunk_with_retry
    silently falls back to a GIL-bound ThreadPoolExecutor (~1x speedup, i.e.
    the "parallel" bulk PDF was serial all along). Calling django.setup()
    here makes the child a fully-initialised Django process before any task
    is unpickled, which lets WeasyPrint actually run across all cores.
    """
    import django

    django.setup()


def _pdf_fragment_cache_key(ver, school_id, exam_id, grade_name, stream_name, student_id):
    """Versioned cache key for one student's compiled 1-page report-card PDF.

    The version token (from report_cache_version) is bumped by
    invalidate_report_caches() on every mark write, so a stale fragment can
    never be served after a data change.
    """
    from school.cache_keys import sanitize_cache_part

    return (
        f"{PDF_FRAGMENT_PREFIX}:v{ver}:{school_id}:{exam_id}:"
        f"{sanitize_cache_part(grade_name)}:{sanitize_cache_part(stream_name)}:"
        f"{student_id}"
    )


def _compile_with_fragment_cache(
    sctx, *, ver, school_id, exam_id, grade_name, stream_name, compile_fn,
):
    """Compile one student's PDF, served from the Redis fragment cache when possible.

    Runs inside a ProcessPoolExecutor worker (so cache reads/writes happen in
    parallel across cores). Cache I/O is deliberately done here rather than in
    the parent so the 102 GETs of an 845 KiB payload overlap with the other
    workers' WeasyPrint renders instead of serialising ahead of them.
    """
    from django.core.cache import caches as _caches

    backend = _caches["pdf_generation"]

    student = None
    try:
        student = sctx["student_marks_list"][0]["student"]
    except (KeyError, IndexError, TypeError):
        pass
    sid = getattr(student, "id", None) if student is not None else None

    key = None
    if sid is not None:
        key = _pdf_fragment_cache_key(ver, school_id, exam_id, grade_name, stream_name, sid)

    if key:
        try:
            hit = backend.get(key)
            if hit:
                return hit
        except Exception:
            pass  # cache down — fall through to a real compile

    pdf = compile_fn(sctx)

    if key and pdf:
        try:
            backend.set(key, pdf, timeout=PDF_FRAGMENT_TTL)
        except Exception:
            pass  # cache down — the compile still succeeded
    return pdf


def _pdf_send_progress(job_id, data):
    """Push PDF generation progress to cache and WebSocket."""
    pdf_cache.set(f"pdf_progress_{job_id}", data, timeout=1800)
    channel_layer = get_channel_layer()
    if channel_layer is not None:
        try:
            async_to_sync(channel_layer.group_send)(
                f"pdf_job_{job_id}",
                {"type": "pdf.progress", "data": data},
            )
        except Exception:
            pass


def _pdf_send_complete(job_id, data):
    """Push PDF completion to cache, WebSocket, and clean up progress key."""
    pdf_cache.set(f"pdf_result_{job_id}", data, timeout=3600)
    pdf_cache.delete(f"pdf_progress_{job_id}")
    channel_layer = get_channel_layer()
    if channel_layer is not None:
        try:
            async_to_sync(channel_layer.group_send)(
                f"pdf_job_{job_id}",
                {"type": "pdf.complete", "data": data},
            )
        except Exception:
            pass


def _stu_attr(student, field, default=""):
    """Read a field off a Student model instance (dicts tolerated)."""
    if student is None:
        return default
    if isinstance(student, dict):
        return student.get(field, default)
    return getattr(student, field, None) or default


@shared_task(bind=True, max_retries=1, default_retry_delay=30)
def generate_bulk_report_pdf(
    self,
    job_id,
    school_id,
    grade_name,
    stream_name,
    exam_id,
    year,
    term,
    assessment,
    student_ids,
    user_id,
    print_label='',
):
    """
    Background Celery task: generate bulk report card PDF in chunks of 50.
    
    Progress is tracked in Django cache (pdf_generation backend) and can be
    polled via the /api/pdf-progress/<job_id>/ endpoint.
    
    On completion, the stitched PDF bytes are stored in cache under
    pdf_result_<job_id> for 1 hour.
    """
    import base64
    import io
    import mimetypes
    from functools import partial

    from pypdf import PdfWriter

    from .models import Exam, School
    from .school_scope import (
        reset_current_school, reset_current_school_section,
        set_current_school, set_current_school_section,
    )
    from .views.constants import section_for_class
    from .views.helpers import build_report_card_context
    from .views.pdf_exports import _compile_single_student_pdf

    logger = logging.getLogger("students.pdf_tasks")

    total = len(student_ids)
    compiled = 0
    failed = 0
    failed_students = []
    pdf_chunks = []  # list of (chunk_index, pdf_bytes)

    _pdf_send_progress(job_id, {
        "status": "processing",
        "compiled": 0,
        "total": total,
        "failed": 0,
        "message": f"Starting PDF generation for {total} students...",
    })

    # ── Resolve school and exam ────────────────────────────────────────
    try:
        school = School.objects.get(pk=school_id)
    except School.DoesNotExist:
        _pdf_send_complete(job_id, {
            "status": "error",
            "message": "School not found.",
            "compiled": 0,
            "total": total,
            "failed": total,
        })
        return {"status": "error", "message": "School not found"}

    try:
        _exam = Exam.all_objects.get(id=exam_id, school=school, is_deleted=False)
    except (Exam.DoesNotExist, ValueError):
        _pdf_send_complete(job_id, {
            "status": "error",
            "message": "Exam not found.",
            "compiled": 0,
            "total": total,
            "failed": total,
        })
        return {"status": "error", "message": "Exam not found"}

    # ── Build full context (same as synchronous view) ──────────────────
    # Celery workers have no request middleware, so the multi-tenant
    # ContextVars are unset. Without them the SchoolScopedManagers return
    # nothing for tenant-only rows — ClassTeacherMasterComment and
    # HeadTeacherMasterComment in particular — and every printed card came
    # out with blank Class Teacher / Principal remarks and blank
    # closing/opening dates (verified by simulation: 8 rows bound -> 0
    # unbound). Bind the tenant for the context build only.
    section, _sub = section_for_class(grade_name)
    _school_token = set_current_school(school)
    _section_token = set_current_school_section(section or "BOTH")
    try:
        try:
            ctx = build_report_card_context(
                school, grade_name, stream_name, str(exam_id),
                student_ids=student_ids,
                include_chart_svg=True,
                is_admin=False,
            )
        except Exception as e:
            logger.exception("generate_bulk_report_pdf: context build failed")
            _pdf_send_complete(job_id, {
                "status": "error",
                "message": f"Failed to build report context: {e}",
                "compiled": 0,
                "total": total,
                "failed": total,
            })
            return {"status": "error", "message": str(e)}

        section_accent = ctx['section_accent']
        student_marks_list = ctx['student_marks_list']

        # Pre-compute logo base64 ONCE
        logo_base64_data = ""
        try:
            school_logo = getattr(school, "logo", None)
            if school_logo:
                logo_url = school_logo.url
                logo_type = mimetypes.guess_type(logo_url)[0] or "image/png"
                with school_logo.open("rb") as logo_file:
                    logo_data = base64.b64encode(logo_file.read()).decode("ascii")
                logo_base64_data = f'data:{logo_type};base64,{logo_data}'
        except Exception:
            logger.warning("Failed to pre-compute school logo base64", exc_info=True)

        # ── Build per-student contexts ─────────────────────────────────
        student_contexts = []
        for student_data in student_marks_list:
            student_contexts.append({
                'student_marks_list':   [student_data],
                'selected_year':        ctx['selected_year'],
                'selected_term':        ctx['selected_term'],
                'selected_assessment':  print_label or ctx['selected_assessment_raw'],
                'class_count':          ctx['class_count'],
                'closing_date':         ctx['closing_date'],
                'opening_date':         ctx['opening_date'],
                'section_accent':       section_accent,
                # Celery has no request, so report_card_content.html's
                # `request.school` resolves to nothing and the header printed a
                # blank school name/address. `school` is its documented fallback.
                'school':               school,
                'view_mode':            'pdf',
                'show_mobile_shell':    False,
                'show_header':          False,
                'show_control_panel':   False,
            })
    finally:
        # Everything the templates need is now materialised on the context
        # dicts, so the tenant scope can be released before the (slow)
        # per-student WeasyPrint loop.
        reset_current_school_section(_section_token)
        reset_current_school(_school_token)

    # No request in Celery — the logo is base64 so it always renders.
    # Relative media URLs (teacher signatures) need an origin: when
    # MAINAMETRICS_INTERNAL_URL is set (e.g. http://web:8080 inside Docker) the
    # <base> tag points at the internal web service so WeasyPrint can fetch
    # them; empty string keeps the old base64-only behaviour.
    base_url = os.environ.get("MAINAMETRICS_INTERNAL_URL", "")

    # Read the school's report-cache version ONCE per job (Tier 2). It is
    # stable for the duration of the job; re-reading it per student would
    # only add 102 Redis round-trips. If a mark is edited mid-job the next
    # job picks up the new version, so a torn read is impossible in practice.
    from .views.helpers import report_cache_version as _rc_ver_fn
    _rc_ver = _rc_ver_fn(school_id)

    # ── Process in chunks of 50 with retry ─────────────────────────────
    from django.db import connection
    connection.close()

    for chunk_start in range(0, total, PDF_CHUNK_SIZE):
        # Check if job was cancelled
        if pdf_cache.get(f"pdf_cancel_{job_id}"):
            pdf_cache.delete(f"pdf_cancel_{job_id}")
            _pdf_send_complete(job_id, {
                "status": "cancelled",
                "message": "Job cancelled by user.",
                "compiled": compiled,
                "total": total,
                "failed": failed,
            })
            return

        chunk = student_contexts[chunk_start: chunk_start + PDF_CHUNK_SIZE]
        chunk_index = chunk_start // PDF_CHUNK_SIZE

        # Tier 2: route every compile through the fragment cache so a
        # repeat generation of the same class skips WeasyPrint entirely
        # and returns the cached 1-page PDF in ~1ms instead of ~3-6s.
        compile_fn = partial(
            _compile_with_fragment_cache,
            ver=_rc_ver,
            school_id=school_id,
            exam_id=exam_id,
            grade_name=grade_name,
            stream_name=stream_name,
            compile_fn=partial(
                _compile_single_student_pdf,
                logo_base64=logo_base64_data,
                section_accent=section_accent,
                base_url=base_url,
            ),
        )

        # Try compiling with retry for failures
        chunk_results = _compile_chunk_with_retry(
            compile_fn, chunk, chunk_start, PDF_MAX_RETRIES, PDF_RETRY_BACKOFF
        )

        chunk_pdfs = []
        for i, result in enumerate(chunk_results):
            student_idx = chunk_start + i
            student_name = ""
            stu = None
            if student_idx < len(student_marks_list):
                # 'student' is a Student model instance (not a dict).
                stu = student_marks_list[student_idx].get('student')
                student_name = _stu_attr(stu, 'name') or f'Student {student_idx + 1}'
            if result is not None:
                chunk_pdfs.append((result, student_name))
                compiled += 1
            else:
                failed += 1
                if stu is not None:
                    failed_students.append({
                        'name': _stu_attr(stu, 'name') or f'Student #{student_idx + 1}',
                        'admission_no': _stu_attr(stu, 'admission_no'),
                    })

        if chunk_pdfs:
            pdf_chunks.append((chunk_index, chunk_pdfs))

        _pdf_send_progress(job_id, {
            "status": "processing",
            "compiled": compiled,
            "total": total,
            "failed": failed,
            "message": f"Compiled {compiled}/{total} students... ({failed} failed)",
        })

    # ── Stitch all chunks into final PDF ───────────────────────────────
    if not pdf_chunks:
        _pdf_send_complete(job_id, {
            "status": "error",
            "message": "All students failed to compile. No PDF generated.",
            "compiled": 0,
            "total": total,
            "failed": total,
            "failed_students": failed_students,
        })
        return {"status": "error", "message": "No PDFs compiled"}

    merger = PdfWriter()
    page_offset = 0
    for chunk_index, chunk_pdfs in sorted(pdf_chunks, key=lambda x: x[0]):
        for pdf_bytes, student_name in chunk_pdfs:
            try:
                merger.append(io.BytesIO(pdf_bytes))
                num_pages = len(merger.pages) - page_offset
                merger.add_outline_item(student_name, page_offset)
                page_offset += num_pages
            except Exception:
                logger.warning("Failed to append PDF chunk to merger", exc_info=True)

    output_buffer = io.BytesIO()
    merger.write(output_buffer)
    merger.close()
    pdf_bytes_final = output_buffer.getvalue()
    output_buffer.close()

    if len(pdf_bytes_final) > PDF_MAX_SIZE_BYTES:
        _pdf_send_complete(job_id, {
            "status": "error",
            "message": f"Generated PDF exceeds 50 MB limit ({len(pdf_bytes_final) // (1024*1024)} MB). Try selecting fewer students.",
            "compiled": compiled,
            "total": total,
            "failed": total,
            "failed_students": failed_students,
        })
        return {"status": "error", "message": "PDF too large"}

    # Store in cache for download (1 hour TTL)
    pdf_cache.set(f"pdf_data_{job_id}", pdf_bytes_final, timeout=3600)

    _pdf_audit_logger = logging.getLogger("students.pdf_audit")
    _pdf_audit_logger.info(
        "pdf_job user=%s school=%s type=bulk_report_async grade=%s stream=%s year=%s term=%s compiled=%d failed=%d total=%d",
        user_id, school_id, grade_name, stream_name, year, term, compiled, failed, total,
    )

    status = "completed" if not failed else "completed_with_errors"
    from .views.helpers import safe_pdf_filename
    _pdf_send_complete(job_id, {
        "status": status,
        "compiled": compiled,
        "total": total,
        "failed": failed,
        "failed_students": failed_students[:20],
        "message": f"Done: {compiled} compiled, {failed} failed out of {total} students.",
        "filename": safe_pdf_filename('Report_Cards_Bulk', grade_name, stream_name, year, term),
        "size": len(pdf_bytes_final),
    })

    logger.info(
        "generate_bulk_report_pdf: school=%s grade=%s %s %s [%s] — %d/%d compiled, %d failed",
        school_id, grade_name, year, term, assessment, compiled, total, failed,
    )

    return {
        "status": status,
        "compiled": compiled,
        "total": total,
        "failed": failed,
    }


def _compile_chunk_with_retry(compile_fn, chunk, chunk_start, max_retries, backoff):
    """
    Compile a chunk of student contexts with retry logic and parallelism.
    Uses ProcessPoolExecutor for true parallel WeasyPrint renders (CPU-bound).
    Falls back to ThreadPoolExecutor if process spawning fails.
    Returns a list of pdf_bytes or None for each student.
    """
    import time
    from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor, as_completed

    results = [None] * len(chunk)
    pending = list(range(len(chunk)))
    cpu_count = os.cpu_count() or 4
    max_workers = min(cpu_count, 8)

    ExecutorClass = ProcessPoolExecutor

    for attempt in range(max_retries + 1):
        if not pending:
            break

        if attempt > 0:
            time.sleep(backoff * attempt)

        futures = {}
        try:
            # Tier 1: pass the Django-bootstrap initializer so each
            # Windows-spawned child can unpickle the submitted callable.
            # Without it every future dies with AppRegistryNotReady and we
            # silently degrade to a GIL-bound thread pool (no real speedup).
            _init = _pdf_worker_initializer if ExecutorClass is ProcessPoolExecutor else None
            with ExecutorClass(max_workers=max_workers, initializer=_init) as executor:
                for i in list(pending):
                    futures[executor.submit(compile_fn, chunk[i])] = i

                for future in as_completed(futures):
                    i = futures[future]
                    try:
                        pdf = future.result()
                        if pdf is not None:
                            results[i] = pdf
                            pending.remove(i)
                    except Exception:
                        logger.warning(
                            "Chunk compile failed: chunk_start=%d idx=%d attempt=%d",
                            chunk_start, i, attempt,
                            exc_info=True,
                        )
        except Exception:
            # ProcessPoolExecutor failed (e.g. pickling error on Windows spawn,
            # or system doesn't support it). Fall back to thread-based parallelism.
            if ExecutorClass is ProcessPoolExecutor:
                ExecutorClass = ThreadPoolExecutor
                max_workers = min(4, cpu_count)
            else:
                raise
            futures = {}
            with ExecutorClass(max_workers=max_workers) as executor:
                for i in list(pending):
                    futures[executor.submit(compile_fn, chunk[i])] = i

                for future in as_completed(futures):
                    i = futures[future]
                    try:
                        pdf = future.result()
                        if pdf is not None:
                            results[i] = pdf
                            pending.remove(i)
                    except Exception:
                        logger.warning(
                            "Chunk compile failed: chunk_start=%d idx=%d attempt=%d",
                            chunk_start, i, attempt,
                            exc_info=True,
                        )

    return results