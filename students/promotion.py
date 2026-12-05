"""New-Year learner promotion — the one-click academic-year rollover engine.

When the calendar year rolls over, learners progress one grade
(Grade 1→2 … Grade 8→9) and Grade 9 completes school — those leavers join
Grade 10 at other schools. The whole operation is:

* **Previewable** — :func:`build_preview` returns the exact per-grade plan,
  including stream merges/splits, without touching a single row.
* **One-shot** — an ``AnnualPromotion`` marker row is created inside the same
  transaction as the writes, so concurrent admin logins can never
  double-promote (a Grade 9 learner can never cascade into a phantom
  "Grade 10").
* **History-safe** — only ``Student`` rows move. ``Mark``/``ExamSummary``
  rows keep their own ``year`` plus the class/stream cohort snapshot, so every
  past result, report card and analytic stays exactly where it was.

Stream topology between grades is handled explicitly:

* same stream names exist in the target grade  → learners keep their stream;
* target grade has fewer streams (e.g. two Grade 6 streams, one Grade 7
  stream) → the surplus cohorts are **merged** into the remaining stream;
* target grade has more streams (one big Grade 6 stream → two Grade 7
  streams) → learners are **split** with the same gender + performance
  snake-draft the Classes → Split Streams screen uses;
* names differ one-to-one → a straight rename move.

Every learner whose stream changes records the old stream in
``previous_stream`` (the same convention combine/split streams use), so
dashboard historical fallbacks and future split/combine operations keep
working.
"""

import datetime
import re

from django.db import transaction
from django.utils import timezone

from .models import (
    AnnualPromotion,
    Grade,
    SecurityAuditLog,
    Student,
    Stream,
    TermDate,
)

GRADE_RE = re.compile(r'(\d+)')
TOP_GRADE = 9
GRADUATED_LABEL = '🎓 Completed Grade 9 — joins Grade 10 elsewhere'


class PromotionError(Exception):
    """Raised when the promotion cannot run (already ran / not configured)."""


# ── Small shared utilities ────────────────────────────────────────────────────

def grade_number(name):
    """'Grade 8' → 8; anything unparseable → 0."""
    match = GRADE_RE.search(name or '')
    return int(match.group(1)) if match else 0


def section_for_grade(grade_num):
    """(school_section, sub_section) for a grade number — mirrors Classes → Add Grade."""
    if grade_num <= 3:
        return 'PRIMARY', 'LOWER'
    if grade_num <= 6:
        return 'PRIMARY', 'UPPER'
    return 'JSS', None


def latest_promotion_year(school):
    """The newest academic year a promotion has already run for (or None)."""
    return (
        AnnualPromotion.all_objects
        .filter(school=school)
        .order_by('-year')
        .values_list('year', flat=True)
        .first()
    )


def promotion_target(school):
    """→ ``(target_year, can_run)`` for this school's next promotion.

    * Never ran: November/December looks ahead to the next calendar year;
      January onwards the current calendar year is the one to catch up on.
    * Already ran: always ``last + 1``.
    * ``can_run`` opens in November (schools promote after Term 3) and stays
      open all through the following year as a catch-up window — it closes
      only once the *next* year's window has not yet arrived (so nobody can
      accidentally promote twice within one school year).
    """
    today = datetime.date.today()
    last = latest_promotion_year(school)
    if last is not None:
        target = last + 1
    else:
        target = today.year + (1 if today.month >= 11 else 0)
    # Open all of the target year (catch-up) plus Nov/Dec of the year before
    # it — NOT "any November": after a December run the next target's window
    # must stay shut until its own November, or the same school year could
    # promote learners twice.
    can_run = today.year >= target or (today.year == target - 1 and today.month >= 11)
    return target, can_run


def banner_state(school):
    """Dashboard banner payload when a promotion is pending, else ``None``."""
    target, can_run = promotion_target(school)
    if not can_run:
        return None
    if AnnualPromotion.all_objects.filter(school=school, year=target).exists():
        return None
    return {'target_year': target}


# ── Stream topology planning ──────────────────────────────────────────────────

def _configured_streams(school, grade_name):
    """→ ``(grade_row_or_None, [stream names])`` configured for a grade."""
    grade = Grade.all_objects.filter(school=school, name=grade_name).first()
    if grade is None:
        return None, []
    names = list(
        Stream.all_objects.filter(school=school, grade=grade)
        .order_by('name')
        .values_list('name', flat=True)
    )
    return grade, names


def _plan_grade_streams(school, source_grade, target_grade, students, target_names):
    """Map every learner of ``source_grade`` onto a stream of ``target_grade``.

    ``students`` are dicts with id/stream/gender/name (already sorted for
    determinism). Returns a dict with:

    * ``groups``  — {student_id: new_stream}
    * ``by_move`` — {(from_stream, to_stream): [student ids]}
    * ``moves``   — aggregated [{'frm', 'to', 'count'}] display rows
    * ``kind``    — 'keep' | 'merge' | 'split' | 'rename' | 'none'

    The TARGET grade's configured streams are the destination of record, so a
    topology change between grades is always honoured:

    * same stream names in both grades       → learners keep their stream;
    * target has FEWER streams (two Grade 6   → pool the whole grade and
      streams, one Grade 7 stream)              balance it into the one stream;
    * target has MORE streams (one big Grade  → pool the whole grade and
      6 stream, two Grade 7 streams)            balance it across all of them;
    * same count, different names             → straight rename (shared names
                                                first, then paired in order).

    Pooling on a count change is deliberate: pinning name-matched learners
    would leave the surplus target stream empty. The balance itself is the
    same gender + performance snake-draft Classes → Split Streams uses.
    """
    from .views.helpers import balanced_stream_split, latest_summary_perf

    source_streams = sorted({s['stream'] for s in students})
    result = {
        'groups': {},
        'by_move': {},
        'moves': [],
        'source_streams': source_streams,
        'target_streams': list(target_names),
        'kind': 'none',
    }
    if not students:
        return result

    if not target_names:
        # No configured targets — keep names as-is (the caller surfaces the
        # blocking warning; planning still has to return something sane).
        for s in students:
            result['groups'][s['id']] = s['stream']
        result['kind'] = 'keep'
        result['moves'] = [
            {'frm': stm, 'to': stm, 'count': sum(1 for s in students if s['stream'] == stm)}
            for stm in source_streams
        ]
        return result

    src_set = set(source_streams)
    tgt_set = set(target_names)
    n_src, n_tgt = len(source_streams), len(target_names)

    if src_set == tgt_set:
        # Identical topology — nobody moves.
        groups = {s['id']: s['stream'] for s in students}
        kind = 'keep'
    elif n_src == n_tgt:
        # Same number of streams under different names — a straight rename.
        # Shared names keep their cohort; the rest pair up in name order.
        assignment = {stm: stm for stm in source_streams if stm in tgt_set}
        spare_src = [stm for stm in source_streams if stm not in assignment]
        spare_tgt = [t for t in target_names if t not in assignment.values()]
        assignment.update(zip(spare_src, spare_tgt))
        groups = {s['id']: assignment[s['stream']] for s in students}
        kind = 'rename'
    else:
        # The topology changed size — pool the whole grade and balance it
        # across EVERY configured target stream, so none is left empty.
        perf = latest_summary_perf(
            school, source_grade, [s['id'] for s in students]
        )
        for s in students:
            s['total_marks'] = perf.get(s['id'], 0)
        split_groups, _stats = balanced_stream_split(students, list(target_names))
        groups = {}
        for dest, ids in split_groups.items():
            for sid in ids:
                groups[sid] = dest
        kind = 'merge' if n_tgt < n_src else 'split'

    result['groups'] = groups

    # Aggregate display moves + confirm the topology label against reality
    # (a tiny cohort can balance back to where it started — call that 'keep').
    counts = {}
    for s in students:
        frm, to = s['stream'], groups.get(s['id'], s['stream'])
        counts[(frm, to)] = counts.get((frm, to), 0) + 1
    result['by_move'] = {
        key: [s['id'] for s in students
              if (s['stream'], groups.get(s['id'], s['stream'])) == key]
        for key in counts
    }
    result['moves'] = [
        {'frm': frm, 'to': to, 'count': n}
        for (frm, to), n in sorted(counts.items())
    ]
    if not any(frm != to for frm, to in counts):
        kind = 'keep'
    result['kind'] = kind
    return result


# ── Preview ───────────────────────────────────────────────────────────────────

def build_preview(school, target_year):
    """Full, read-only description of the promotion for ``target_year``.

    Used by the wizard card (ready/scheduled/done states) and by
    :func:`run_promotion` for its pre-flight validation.
    """
    today = datetime.date.today()
    # Same window rule as promotion_target(): the target year itself, plus
    # Nov/Dec of the year immediately before it.
    can_run = today.year >= target_year or (
        today.year == target_year - 1 and today.month >= 11
    )
    done_marker = (
        AnnualPromotion.all_objects
        .filter(school=school, year=target_year)
        .select_related('promoted_by')
        .first()
    )
    last_marker = (
        AnnualPromotion.all_objects
        .filter(school=school)
        .select_related('promoted_by')
        .first()
    )

    preview = {
        'target_year': target_year,
        'can_run': can_run,
        'status': 'done' if done_marker else ('ready' if can_run else 'scheduled'),
        'done': None,
        'last_run': None,
        'rows': [],
        'totals': {'promoted': 0, 'graduated': 0, 'learners': 0},
        'warnings': [],
        'blocking': [],
    }

    def _run_payload(marker):
        if marker is None:
            return None
        return {
            'year': marker.year,
            'promoted_at': marker.promoted_at,
            'promoted_by': marker.promoted_by.get_full_name()
            or getattr(marker.promoted_by, 'username', '') or 'System',
            'counts': marker.counts or {},
        }

    preview['done'] = _run_payload(done_marker)
    preview['last_run'] = _run_payload(last_marker)

    if preview['status'] == 'done':
        counts = done_marker.counts or {}
        preview['totals'] = {
            'promoted': sum(v for k, v in counts.items() if k != 'graduated'),
            'graduated': counts.get('graduated', 0),
            'learners': sum(counts.values()),
        }
        return preview

    # ── Active learners per grade (single scoped fetch) ──────────────────────
    grade_names = [f'Grade {i}' for i in range(1, TOP_GRADE + 1)]
    by_grade = {name: [] for name in grade_names}
    learners = (
        Student.all_objects
        .filter(school=school, is_active=True, class_name__in=grade_names)
        .values('id', 'class_name', 'stream', 'gender', 'name')
        .order_by('stream', 'name', 'id')
    )
    for row in learners:
        by_grade[row['class_name']].append(row)

    # ── Configured target streams for Grades 2..9 (two queries) ──────────────
    grade_rows = Grade.all_objects.filter(school=school).values('id', 'name')
    grade_ids = {g['name']: g['id'] for g in grade_rows}
    streams_by_grade = {}
    if grade_ids:
        stream_rows = Stream.all_objects.filter(
            school=school, grade_id__in=set(grade_ids.values())
        ).values_list('grade_id', 'name').order_by('name')
        id_to_name = {v: k for k, v in grade_ids.items()}
        for gid, sname in stream_rows:
            streams_by_grade.setdefault(id_to_name[gid], []).append(sname)

    for num in range(1, TOP_GRADE + 1):
        src = f'Grade {num}'
        students = by_grade[src]
        if not students:
            continue
        count = len(students)

        if num == TOP_GRADE:
            preview['rows'].append({
                'source': src,
                'num': num,
                'count': count,
                'action': 'graduate',
                'target_label': GRADUATED_LABEL,
                'kind': 'graduate',
                'moves': [],
                'source_streams': sorted({s['stream'] for s in students}),
                'target_streams': [],
            })
            preview['totals']['graduated'] += count
            preview['totals']['learners'] += count
            continue

        dst = f'Grade {num + 1}'
        dst_exists = dst in grade_ids
        dst_streams = streams_by_grade.get(dst, [])

        if not dst_exists:
            preview['blocking'].append(
                f'{src} has {count} learners but {dst} does not exist — '
                f'create {dst} under Classes first.'
            )
        elif not dst_streams:
            preview['blocking'].append(
                f'{dst} has no streams configured — add at least one stream '
                f'under Classes → {dst} before promoting into it.'
            )

        plan = _plan_grade_streams(school, src, dst, students, dst_streams)
        preview['rows'].append({
            'source': src,
            'num': num,
            'count': count,
            'action': 'promote',
            'target_label': dst,
            'kind': plan['kind'],
            'moves': plan['moves'],
            'source_streams': plan['source_streams'],
            'target_streams': plan['target_streams'],
        })
        preview['totals']['promoted'] += count
        preview['totals']['learners'] += count

    if not preview['totals']['learners']:
        preview['blocking'].append('No active learners found to promote.')

    if not TermDate.objects.filter(school=school, academic_year=target_year).exists():
        preview['warnings'].append(
            f'No Term Dates configured for {target_year} yet — add them so '
            f'report cards can show opening/closing dates.'
        )

    return preview


# ── Execution ─────────────────────────────────────────────────────────────────

def _log_grade_move(school, actor, client_ip, target_id, old_values, new_values):
    SecurityAuditLog.objects.create(
        actor=actor,
        client_ip=client_ip,
        action='update',
        target_model='students.student',
        target_id=target_id,
        target_fields=['class_name', 'stream', 'school_section', 'sub_section'],
        old_values=old_values,
        new_values=new_values,
        school_id_snapshot=school.pk,
    )


def run_promotion(school, target_year, user=None, client_ip=None):
    """Execute the promotion for ``target_year``. Idempotent by construction.

    Returns ``{'counts': {...}, 'promoted': n, 'graduated': n, 'target_year': n}``.
    Raises :class:`PromotionError` when it already ran or is not configured.
    """
    preview = build_preview(school, target_year)
    if preview['status'] == 'done':
        when = preview['done']['promoted_at'].strftime('%d %b %Y')
        raise PromotionError(
            f'Academic Year {target_year} promotion already ran on {when}.'
        )
    if not preview['can_run']:
        raise PromotionError(
            f'Academic Year {target_year} promotion opens in November.'
        )
    if preview['blocking']:
        raise PromotionError(' '.join(preview['blocking']))

    grade_names = [f'Grade {i}' for i in range(1, TOP_GRADE + 1)]

    with transaction.atomic():
        # One-shot marker: created in the same transaction as the writes, so a
        # concurrent second request loses the unique-constraint race and aborts.
        marker, created = AnnualPromotion.all_objects.get_or_create(
            school=school,
            year=target_year,
            defaults={'promoted_by': user},
        )
        if not created:
            raise PromotionError(
                f'Academic Year {target_year} promotion was already triggered '
                f'by another session.'
            )

        counts = {}
        plan_audit = []

        # 1) Graduate Grade 9 FIRST — Grade 8 lands in Grade 9 right after,
        #    and must not be swept into the graduating cohort.
        graduates = list(
            Student.all_objects
            .filter(school=school, class_name='Grade 9', is_active=True)
            .values_list('id', flat=True)
        )
        if graduates:
            Student.all_objects.filter(id__in=graduates).update(
                is_active=False,
                status='Graduated',
                date_removed=timezone.now(),
            )
            _log_grade_move(
                school, user, client_ip,
                target_id='Grade 9 -> Graduated',
                old_values={'learners': len(graduates), 'grade': 'Grade 9'},
                new_values={'learners': len(graduates), 'status': 'Graduated'},
            )
        counts['graduated'] = len(graduates)

        # 2) Cascade downward-safe: highest grade first (8→9, then 7→8, …),
        #    so a learner is moved exactly once no matter the ordering.
        learners = (
            Student.all_objects
            .filter(school=school, is_active=True, class_name__in=grade_names)
            .values('id', 'class_name', 'stream', 'gender', 'name')
            .order_by('stream', 'name', 'id')
        )
        by_grade = {name: [] for name in grade_names}
        for row in learners:
            by_grade[row['class_name']].append(row)

        for num in range(TOP_GRADE - 1, 0, -1):
            src = f'Grade {num}'
            dst = f'Grade {num + 1}'
            students = by_grade[src]
            if not students:
                counts[src] = 0
                continue

            _grade_row, dst_streams = _configured_streams(school, dst)
            plan = _plan_grade_streams(school, src, dst, students, dst_streams)
            section, sub_section = section_for_grade(num + 1)

            old_streams, new_streams = {}, {}
            for s in students:
                old_streams[s['stream']] = old_streams.get(s['stream'], 0) + 1
            for move in plan['moves']:
                new_streams[move['to']] = new_streams.get(move['to'], 0) + move['count']

            for (frm, to), ids in plan['by_move'].items():
                qs = Student.all_objects.filter(school=school, id__in=ids)
                if frm == to:
                    qs.update(
                        class_name=dst,
                        school_section=section,
                        sub_section=sub_section,
                    )
                else:
                    qs.update(
                        class_name=dst,
                        stream=to,
                        previous_stream=frm,
                        school_section=section,
                        sub_section=sub_section,
                    )

            counts[src] = len(students)
            plan_audit.append({
                'from': src,
                'to': dst,
                'learners': len(students),
                'kind': plan['kind'],
                'moves': plan['moves'],
            })
            _log_grade_move(
                school, user, client_ip,
                target_id=f'{src} -> {dst}',
                old_values={'learners': len(students), 'streams': old_streams},
                new_values={'learners': len(students), 'streams': new_streams,
                            'school_section': section,
                            'sub_section': sub_section},
            )

        marker.counts = counts
        marker.stream_plan = plan_audit
        marker.save(update_fields=['counts', 'stream_plan'])

    promoted = sum(v for k, v in counts.items() if k != 'graduated')
    return {
        'counts': counts,
        'promoted': promoted,
        'graduated': counts.get('graduated', 0),
        'target_year': target_year,
    }
