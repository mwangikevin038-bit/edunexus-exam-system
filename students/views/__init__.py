"""
students/views/__init__.py
==========================
Re-exports all view functions so that `from students import views` and
`from students.views import login_view` continue to work after the
monolith split.

Module layout:
  constants.py    – Subject/grade/stream/performance lookup tables
  helpers.py      – Shared helper functions (access control, scoring, queries)
  auth.py         – Login, logout, password change, welcome page
  dashboard.py    – Teacher & admin dashboards, profile view
  students_mgmt.py – Student registration, CSV upload, class lists, promotions
  exams.py        – Mark entry, exam management, submission review, locks
  reports.py      – Results list, report cards (single & bulk)
  faculty.py      – Faculty matrix, subject comments, learner profile
  pdf_exports.py  – WeasyPrint-based PDF downloads (broadsheet, class list)
  classes_manage.py – Grade/stream management
  csv_upload.py   – Premium CSV onboarding wizard & progress API
  sms_ui.py       – Communications Hub page (wallet/compose/campaigns)
  sms_api.py      – SMS JSON API (wallet, purchase, preview, send, logs)
  sms_webhooks.py – Payment callback, delivery reports, two-way STOP
"""

# ── Constants ────────────────────────────────────────────────────────────────
from .constants import *  # noqa: F403

# ── Helpers ──────────────────────────────────────────────────────────────────
from .helpers import *  # noqa: F403

# ── Auth views ───────────────────────────────────────────────────────────────
from .auth import (  # noqa: F401
    welcome_page,
    logout_view,
    login_view,
    switch_workspace,
    custom_password_change,
    custom_404,
    custom_500,
)

# ── Health check (no auth required) ──────────────────────────────────────────
from .health import healthz  # noqa: F401

# ── Dashboard views ──────────────────────────────────────────────────────────
from .dashboard import (  # noqa: F401
    profile_view,
    signature_preview,
    dashboard,
    school_admin_dashboard,
    school_settings,
    term_dates,
    add_event,
    delete_event,
)

# ── Student management views ─────────────────────────────────────────────────
from .students_mgmt import (  # noqa: F401
    add_student,
    admin_add_student,
    admin_graduates_export,
    admin_removed_export,
    admin_search_fields,
    admin_search_form_reset,
    admin_student_analytics,
    admin_student_delete,
    admin_student_profile_card,
    admin_student_profile_edit,
    admin_student_profile_save,
    admin_student_search_submit,
    api_streams_for_grade,
    class_lists,
    teacher_search_student,
    teacher_search_fields,
    teacher_search_submit,
    teacher_search_reset,
    teacher_student_profile_card,
    teacher_student_analytics,
    teacher_report_forms,
    teacher_report_forms_display,
    get_section_info,
    get_streams_for_grade,
    printouts_hub,
    class_list_printout,
    api_streams_for_grade_printout,
    score_sheet,
    analysis_report,
    analysis_report_pdf,
    report_forms,
    report_forms_display,
    merit_list,
    api_exams_for_class,
    api_subjects_for_grade,
    api_teacher_for_subject,
    api_analysis_data,
)

# ── Exam & mark entry views ──────────────────────────────────────────────────
from .exams import (  # noqa: F401
    select_exam,
    select_exam_primary,
    clear_mark,
    save_mark,
    batch_save_marks,
    update_maximum_marks,
    return_mark_sheet,
    manage_exams,
    send_results,
    edit_exam,
    subject_paper_ratios,
    analyse_exam,
    review_stream_submission,
    review_submission,
    publish_results_overview,
    quick_publish_stream,
    save_exam_min_subjects,
    send_exam_reminders,
    upload_results,
    manage_assessment_locks,
)

# ── Results & report views ───────────────────────────────────────────────────
from .reports import (  # noqa: F401
    results_list,
    report_card_select,
    individual_report,
    report_card_lookup,
    report_card_lookup_search,
    report_card_lookup_card,
    bulk_report_cards,
    report_card_poll_status,
)

# ── Faculty & comments views ─────────────────────────────────────────────────
from .faculty import (  # noqa: F401
    manage_master_comments,
    manage_headteacher_comments,
    admin_comments,
    manage_faculty_matrix,
    faculty_grade_streams,
    learner_profile,
    teachers_list_printout,
    download_teachers_list_pdf,
    teacher_classes,
    teacher_load_comments,
    teacher_class_comments,
)

# ── PDF export views ─────────────────────────────────────────────────────────
from .pdf_exports import (  # noqa: F401
    download_broadsheet_pdf,
    download_bulk_report_pdf,
    download_classlist_pdf,
    download_generated_pdf,
    download_individual_report_pdf,
    download_merit_list_pdf,
    download_score_sheet_pdf,
    individual_report_print_html,
    pdf_progress,
    cancel_bulk_pdf,
    start_bulk_report_pdf,
)

# ── Class/stream management ──────────────────────────────────────────────────
from .classes_manage import (  # noqa: F401
    manage_classes,
    manage_streams,
    manage_subjects,
    api_class_list,
    class_list_page,
    add_new_class,
    api_grade_subjects,
    api_check_grade_streams,
    combine_streams,
    split_streams,
    api_split_preview,
)

# ── Grading configuration ────────────────────────────────────────────────────
from .grading_config import (  # noqa: F401
    grading_configuration,
)

# ── CSV upload views ─────────────────────────────────────────────────────────
from .csv_upload import (  # noqa: F401
    premium_csv_upload_page,
    premium_csv_upload_fragment,
    csv_upload_api,
    csv_upload_progress,
)

# ── SMS & Parent Communications ──────────────────────────────────────────────
from .sms_ui import communications  # noqa: F401
from .sms_api import (  # noqa: F401
    api_sms_wallet,
    api_sms_packages,
    api_sms_purchase,
    api_sms_purchase_status,
    api_sms_transactions,
    api_sms_receipt,
    api_sms_preview,
    api_sms_send,
    api_sms_campaigns,
    api_sms_campaign_cancel,
    api_sms_campaign_resend_failed,
    api_sms_logs,
    api_sms_log_resend,
    api_sms_templates,
    api_sms_template_detail,
    api_sms_optouts,
    api_sms_optout_detail,
    api_sms_settings,
    api_sms_fees,
    api_sms_exams,
    api_sms_students,
    api_sms_quick,
)
from .sms_webhooks import (  # noqa: F401
    webhook_payment,
    webhook_delivery,
    webhook_incoming,
)
