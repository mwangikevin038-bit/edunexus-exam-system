"""Build HTML content for the Analysis Report PDF (WeasyPrint).

Mirrors the on-screen report: X/Y columns are gone, marks/deviations print
to 1 dp, points/deviations/changes to 2 dp, a missing previous exam renders
as an em dash, and every Performance Level is the level CODE (AE2) with the
full wording underneath where there is room for it.
"""

DASH = '\u2014'


def _esc(s):
    return str(s).replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;') if s else ''


def _num(val, dp=2):
    """1-or-2 dp formatting; None / blank / non-numeric → em dash."""
    if val is None or val == '':
        return DASH
    try:
        return f'{float(val):.{dp}f}'
    except (TypeError, ValueError):
        return str(val)


def _signed(val, dp=2):
    if val is None or val == '':
        return DASH
    try:
        v = float(val)
    except (TypeError, ValueError):
        return str(val)
    sign = '+' if v > 0 else ''
    return f'{sign}{v:.{dp}f}'


def _plv_code(plv):
    """The level code itself (AE2) — the same thing the screen shows."""
    if not plv:
        return DASH
    code = str(plv).strip()
    if code.upper() in ('NO CONFIG', 'N/A', 'NONE') or code in ('-', DASH):
        return DASH
    return code


def _plv_label(plv, labels):
    if not plv or str(plv).strip().upper() == 'NO CONFIG':
        return DASH
    return labels.get(plv, plv)


def build_table_row(row, levels, extra_cols=None, highlight=False):
    cls = ' class="best-row"' if highlight else ''
    h = f'<tr{cls}><td>{_esc(row.get("form", ""))}</td>'
    for lvl in levels:
        h += f'<td>{row.get(lvl, 0)}</td>'
    h += f'<td>{row.get("entries", 0)}</td>'
    h += f'<td>{_num(row.get("mean_marks"), 1)}</td>'
    h += f'<td>{_signed(row.get("mm_dev"), 1)}</td>'
    h += f'<td>{_num(row.get("mean_points"), 2)}</td>'
    h += f'<td>{_signed(row.get("mp_dev"), 2)}</td>'
    h += f'<td>{_plv_code(row.get("performance_level", "-"))}</td>'
    if extra_cols and 'teacher' in extra_cols:
        h += f'<td style="text-align:left">{_esc(row.get("teacher", "-"))}</td>'
    h += '</tr>'
    return h


def build_total_row(row, levels, extra_cols=None):
    h = f'<tr class="total-row"><td>{_esc(row.get("form", "Total"))}</td>'
    for lvl in levels:
        h += f'<td>{row.get(lvl, 0)}</td>'
    h += f'<td>{row.get("entries", 0)}</td>'
    h += f'<td>{_num(row.get("mean_marks"), 1)}</td>'
    h += f'<td>{_signed(row.get("mm_dev"), 1)}</td>'
    h += f'<td>{_num(row.get("mean_points"), 2)}</td>'
    h += f'<td>{_signed(row.get("mp_dev"), 2)}</td>'
    h += f'<td>{_plv_code(row.get("performance_level", "-"))}</td>'
    if extra_cols and 'teacher' in extra_cols:
        h += f'<td style="text-align:left">{_esc(row.get("teacher", "-"))}</td>'
    h += '</tr>'
    return h


def build_breakdown_table(rows, total_row, levels, show_teacher=False):
    h = '<table>'
    h += '<thead><tr><th style="text-align:left">Form</th>'
    for lvl in levels:
        h += f'<th>{lvl}</th>'
    h += '<th>Entries</th>'
    h += '<th>Mean Marks</th><th>MM Dev</th>'
    h += '<th>Mean Points</th><th>MP Dev</th>'
    h += '<th>Perf. Level</th>'
    if show_teacher:
        h += '<th>Teacher</th>'
    h += '</tr></thead><tbody>'

    best_idx = -1
    best_mp = -999
    for i, r in enumerate(rows or []):
        if (r.get('mean_points') or 0) > best_mp:
            best_mp = r.get('mean_points') or 0
            best_idx = i

    extra = {'teacher'} if show_teacher else set()
    for i, r in enumerate(rows or []):
        h += build_table_row(r, levels, extra, highlight=(i == best_idx))
    if total_row:
        h += build_total_row(total_row, levels, extra)
    h += '</tbody></table>'
    return h


def build_gender_table(rows, levels):
    h = '<table><thead><tr><th style="text-align:left">Gender</th>'
    for lvl in levels:
        h += f'<th>{lvl}</th>'
    h += '<th>Entries</th>'
    h += '<th>Mean Marks</th><th>MM Dev</th>'
    h += '<th>Mean Points</th><th>MP Dev</th>'
    h += '<th>Perf. Level</th></tr></thead><tbody>'
    for row in rows or []:
        h += f'<tr><td>{_esc(row.get("gender", ""))}</td>'
        for lvl in levels:
            h += f'<td>{row.get(lvl, 0)}</td>'
        h += f'<td>{row.get("entries", 0)}</td>'
        h += f'<td>{_num(row.get("mean_marks"), 1)}</td>'
        h += f'<td>{_signed(row.get("mm_dev"), 1)}</td>'
        h += f'<td>{_num(row.get("mean_points"), 2)}</td>'
        h += f'<td>{_signed(row.get("mp_dev"), 2)}</td>'
        h += f'<td>{_plv_code(row.get("performance_level", "-"))}</td></tr>'
    h += '</tbody></table>'
    return h


def build_top_students_table(students, total, rank_key='overall_rank', strm_rank_key='strm_rank', strm_total_key='strm_total', show_gender=True):
    h = '<table><thead><tr>'
    h += '<th>Adm No</th><th>Name</th><th>Stream</th><th>Strm Rank</th><th>Overall Rank</th>'
    h += '<th>Mean Marks</th><th>MM Dev</th><th>Total Marks</th>'
    h += '<th>Mean Points</th><th>MP Dev</th><th>Perf. Level</th>'
    if show_gender:
        h += '<th>Gender</th>'
    h += '</tr></thead><tbody>'
    for st in students or []:
        h += '<tr>'
        h += f'<td>{_esc(st.get("admission_no", ""))}</td>'
        h += f'<td style="text-align:left">{_esc(st.get("name", ""))}</td>'
        h += f'<td>{_esc(st.get("stream", ""))}</td>'
        h += f'<td>{st.get(strm_rank_key, "")}/{st.get(strm_total_key, "")}</td>'
        h += f'<td>{st.get(rank_key, "")}/{total}</td>'
        h += f'<td>{_num(st.get("mean_marks"), 1)}</td>'
        h += f'<td>{_signed(st.get("mm_dev"), 1)}</td>'
        h += f'<td>{st.get("total_marks", 0)}</td>'
        h += f'<td>{_num(st.get("mean_points"), 2)}</td>'
        h += f'<td>{_signed(st.get("mp_dev"), 2)}</td>'
        h += f'<td>{_plv_code(st.get("performance_level", "-"))}</td>'
        if show_gender:
            h += f'<td>{_esc(st.get("gender", ""))}</td>'
        h += '</tr>'
    h += '</tbody></table>'
    return h


def build_pot_table(pot_labels, streams, pot_streams_data, pot_overall_data=None):
    if not pot_labels:
        return ''
    h = '<table><thead><tr><th style="text-align:left">Exam</th>'
    if pot_overall_data is not None:
        h += '<th>Overall</th>'
    for s in streams:
        h += f'<th>{_esc(s)}</th>'
    h += '</tr></thead><tbody>'
    for i, label in enumerate(pot_labels):
        h += f'<tr><td style="text-align:left">{_esc(label)}</td>'
        if pot_overall_data is not None:
            ov = pot_overall_data[i] if i < len(pot_overall_data) else None
            h += f'<td>{_num(ov, 2)}</td>'
        for s in streams:
            arr = (pot_streams_data or {}).get(s, [])
            val = arr[i] if i < len(arr) else None
            h += f'<td>{_num(val, 2)}</td>'
        h += '</tr>'
    h += '</tbody></table>'
    return h


def build_subject_table(rows, total_row, levels, show_teacher=True):
    h = '<table><thead><tr><th style="text-align:left">Form</th>'
    for lvl in levels:
        h += f'<th>{lvl}</th>'
    h += '<th>Entries</th>'
    h += '<th>Mean Marks</th><th>MM Dev</th>'
    h += '<th>Mean Points</th><th>MP Dev</th>'
    h += '<th>Perf. Level</th>'
    if show_teacher:
        h += '<th>Subject Teacher</th>'
    h += '</tr></thead><tbody>'
    for r in rows or []:
        h += f'<tr><td>{_esc(r.get("form", ""))}</td>'
        for lvl in levels:
            h += f'<td>{r.get(lvl, 0)}</td>'
        h += f'<td>{r.get("entries", 0)}</td>'
        h += f'<td>{_num(r.get("mean_marks"), 1)}</td>'
        h += f'<td>{_signed(r.get("mm_dev"), 1)}</td>'
        h += f'<td>{_num(r.get("mean_points"), 2)}</td>'
        h += f'<td>{_signed(r.get("mp_dev"), 2)}</td>'
        h += f'<td>{_plv_code(r.get("performance_level", "-"))}</td>'
        if show_teacher:
            h += f'<td style="text-align:left">{_esc(r.get("teacher", "-"))}</td>'
        h += '</tr>'
    if total_row:
        h += f'<tr class="total-row"><td>{_esc(total_row.get("form", "Total"))}</td>'
        for lvl in levels:
            h += f'<td>{total_row.get(lvl, 0)}</td>'
        h += f'<td>{total_row.get("entries", 0)}</td>'
        h += f'<td>{_num(total_row.get("mean_marks"), 1)}</td>'
        h += f'<td>{_signed(total_row.get("mm_dev"), 1)}</td>'
        h += f'<td>{_num(total_row.get("mean_points"), 2)}</td>'
        h += f'<td>{_signed(total_row.get("mp_dev"), 2)}</td>'
        h += f'<td>{_plv_code(total_row.get("performance_level", "-"))}</td>'
        if show_teacher:
            h += f'<td style="text-align:left">{_esc(total_row.get("teacher", "-"))}</td>'
        h += '</tr>'
    h += '</tbody></table>'
    return h


def build_pdf_html(data):
    """Build the full HTML body content for the PDF report."""
    levels = data.get('ordered_levels', [])
    school = data.get('school', {})
    exam = data.get('exam', {})
    grade_name = data.get('grade_name', '')
    stream_filter = data.get('stream_filter', '')
    streams = data.get('streams', []) or data.get('streams_all', [])
    subjects = data.get('subject_names', [])
    subject_breakdowns = data.get('subject_breakdowns', {})
    labels = data.get('plv_labels', {})

    parts = []

    # Accent bar
    parts.append('<div class="hdr-accent"></div>')

    # School header
    parts.append('<div class="school-hdr">')
    if school.get('logo'):
        parts.append(f'<img src="{school["logo"]}" alt="Logo" class="school-logo">')
    parts.append('<div class="school-info">')
    parts.append(f'<div class="school-name">{_esc(school.get("name", ""))}</div>')
    if school.get('motto'):
        parts.append(f'<div class="school-motto">{_esc(school["motto"])}</div>')
    if school.get('address'):
        parts.append(f'<div class="school-addr">Address: {_esc(school["address"])}</div>')
    if school.get('phone') or school.get('email'):
        contact = ''
        if school.get('phone'):
            contact += f'Tel {_esc(school["phone"])}'
        if school.get('phone') and school.get('email'):
            contact += ' &nbsp;|&nbsp; '
        if school.get('email'):
            contact += f'Email {_esc(school["email"])}'
        parts.append(f'<div class="school-contact">{contact}</div>')
    parts.append('</div></div>')

    # Exam banner
    banner_stream = f' {_esc(stream_filter)}' if stream_filter else ''
    parts.append(f'<div class="exam-banner">{_esc(grade_name)}{banner_stream} &ndash; {_esc(exam.get("name", ""))} &ndash; ({_esc(exam.get("year", ""))} {_esc(exam.get("term", ""))}) &ndash; REPORT</div>')

    # Summary row
    mp = _num(data.get('overall_mean_points'), 2)
    mm = _num(data.get('overall_mean_marks'), 1)
    mp_ch = data.get('mp_change')
    mm_ch = data.get('mm_change')
    mp_cls = 'neutral' if mp_ch is None else ('up' if mp_ch > 0 else ('down' if mp_ch < 0 else 'neutral'))
    mm_cls = 'neutral' if mm_ch is None else ('up' if mm_ch > 0 else ('down' if mm_ch < 0 else 'neutral'))
    prev_label = data.get('prev_exam_label') or ''
    vs_line = f'vs {_esc(prev_label)}' if prev_label else 'No comparable previous exam'

    parts.append('<div class="summary-row"><div class="summary-left"><div class="summary-means">')
    parts.append(f'<div class="mean-box"><div class="lbl">Mean Points</div><div class="val">{mp}</div><div class="chg {mp_cls}">{_signed(mp_ch, 2)}</div></div>')
    parts.append(f'<div class="mean-box"><div class="lbl">Mean Marks</div><div class="val">{mm}%</div><div class="chg {mm_cls}">{_signed(mm_ch, 1)}</div></div>')
    parts.append('</div>')
    parts.append(f'<div class="mean-box"><div class="lbl">Performance Level</div><div class="val" style="font-size:18px">{_plv_code(data.get("overall_plv"))}</div><div class="sub-full">{_esc(_plv_label(data.get("overall_plv"), labels))}</div></div>')
    parts.append(f'<div class="mean-box"><div class="lbl">Compared with</div><div class="val" style="font-size:11px">{vs_line}</div></div>')
    parts.append('</div>')
    sat = data.get('students_who_sat', 0)
    roll = data.get('total_students', 0)
    absent = data.get('students_absent', max(roll - sat, 0))
    parts.append(
        f'<div class="summary-right"><div class="lbl">Students who sat</div>'
        f'<div class="val">{sat}<span class="of"> of {roll}</span></div>'
        f'<div class="sub">on the roll &middot; {absent} absent</div></div>'
    )
    parts.append('</div>')

    # Subject Statistics
    parts.append('<div class="section-title">Subject Statistics</div>')
    parts.append('<table><thead><tr><th style="text-align:left">Name</th><th>Mean Marks</th><th>Points</th><th>Change</th><th>Performance Level</th></tr></thead><tbody>')
    subject_rows = data.get('subject_rows', [])
    if not subject_rows:
        parts.append(f'<tr><td colspan="5" style="text-align:center;color:#94a3b8">No subjects recorded for this exam</td></tr>')
    for sr in subject_rows:
        parts.append(
            f'<tr><td>{_esc(sr.get("name", ""))}</td>'
            f'<td>{_num(sr.get("mean_marks"), 1)}</td>'
            f'<td>{_num(sr.get("points"), 2)}</td>'
            f'<td>{_signed(sr.get("change"), 2)}</td>'
            f'<td>{_plv_code(sr.get("performance_level"))}</td></tr>'
        )
    parts.append('</tbody></table>')

    # Grade Summary – Overall
    parts.append('<div class="section-title">Grade Summary &ndash; Overall</div>')
    parts.append(build_breakdown_table(
        data.get('grade_breakdown', []),
        data.get('total_row'),
        levels,
        show_teacher=True,
    ))

    # Gender Performance Analysis
    parts.append('<div class="section-title">Gender Performance Analysis</div>')
    parts.append(build_gender_table(data.get('gender_perf_rows', []), levels))

    # Top Students – Overall
    parts.append('<div class="section-title">Top Students &ndash; Overall</div>')
    parts.append(build_top_students_table(
        data.get('top_students', []),
        data.get('total_overall', 0),
        rank_key='overall_rank',
        strm_rank_key='strm_rank',
        strm_total_key='strm_total',
        show_gender=True
    ))

    # Top Boys
    if data.get('top_boys'):
        parts.append('<div class="section-title">Top Students &ndash; Boys</div>')
        parts.append(build_top_students_table(
            data.get('top_boys', []),
            data.get('total_boys_in_grade', 0),
            rank_key='overall_boys_rank',
            strm_rank_key='boys_strm_rank',
            strm_total_key='boys_strm_total',
            show_gender=False
        ))

    # Top Girls
    if data.get('top_girls'):
        parts.append('<div class="section-title">Top Students &ndash; Girls</div>')
        parts.append(build_top_students_table(
            data.get('top_girls', []),
            data.get('total_girls_count', 0),
            rank_key='overall_girls_rank',
            strm_rank_key='girls_strm_rank',
            strm_total_key='girls_strm_total',
            show_gender=False
        ))

    # Performance Over Time
    pot_labels = data.get('pot_labels', [])
    if pot_labels:
        parts.append('<div class="section-title">Performance Over Time</div>')
        parts.append(build_pot_table(
            pot_labels, streams, data.get('pot_streams_data', {}),
            data.get('pot_overall_data'),
        ))

    # Per-subject breakdowns
    for subj_name in subjects:
        bd = subject_breakdowns.get(subj_name)
        if not bd:
            continue
        parts.append('<div class="page-break"></div>')
        parts.append(f'<div class="subject-banner">{_esc(subj_name)}</div>')
        parts.append(f'<div class="section-title">Grade Summary &ndash; {_esc(subj_name)}</div>')
        parts.append(build_subject_table(
            bd.get('rows', []),
            bd.get('total'),
            levels,
            show_teacher=True
        ))

        gender_rows = bd.get('gender_rows', [])
        if gender_rows:
            parts.append(f'<div class="section-title">Gender Performance &ndash; {_esc(subj_name)}</div>')
            parts.append(build_gender_table(gender_rows, levels))

    return '\n'.join(parts)
