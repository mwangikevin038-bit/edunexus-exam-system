from django.urls import path
from . import views

urlpatterns = [
    # ── Health check (no auth) ───────────────────────────────────────────
    path('healthz', views.healthz, name='healthz'),

    # ── Dashboard & profile ───────────────────────────────────────────────
    path('dashboard/', views.dashboard, name='dashboard_alt'),
    path('profile/', views.profile_view, name='home_alt'),
    path('signature/preview/', views.signature_preview, name='signature_preview'),
    path('password-change/',
         views.custom_password_change,
         name='password_change'),
    path('school-admin/school-settings/',
         views.school_settings,
         name='school_settings'),
    path('school-admin/term-dates/',
         views.term_dates,
         name='term_dates'),

    # ── Student management ────────────────────────────────────────────────
    path('add-student/', views.add_student, name='add_student'),
    path('class-lists/', views.class_lists, name='class_lists'),
    path('class-lists/search/', views.teacher_search_student, name='teacher_search_student'),
    path('class-lists/search/fields/', views.teacher_search_fields, name='teacher_search_fields'),
    path('class-lists/search/submit/', views.teacher_search_submit, name='teacher_search_submit'),
    path('class-lists/search/reset/', views.teacher_search_reset, name='teacher_search_reset'),
    path('class-lists/search/profile/<int:student_id>/', views.teacher_student_profile_card, name='teacher_student_profile_card'),
    path('class-lists/search/analytics/<int:student_id>/', views.teacher_student_analytics, name='teacher_student_analytics'),
    path('teacher-report-forms/', views.teacher_report_forms, name='teacher_report_forms'),
    path('teacher-report-forms/display/', views.teacher_report_forms_display, name='teacher_report_forms_display'),
    path('teacher-report-forms/comments/', views.teacher_load_comments, name='teacher_load_comments'),
    path('teacher-class-comments/', views.teacher_class_comments, name='teacher_class_comments'),
    path('class-lists/download-pdf/', views.download_classlist_pdf, name='download_classlist_pdf'),
    path('printouts/', views.printouts_hub, name='printouts_hub'),
    path('printouts/class-list/', views.class_list_printout, name='class_list_printout'),
    path('printouts/score-sheet/', views.score_sheet, name='score_sheet'),
    path('printouts/score-sheet/download-pdf/', views.download_score_sheet_pdf, name='download_score_sheet_pdf'),
    path('printouts/analysis-report/', views.analysis_report, name='analysis_report'),
    path('printouts/report-forms/', views.report_forms, name='report_forms'),
    path('printouts/report-forms/display/', views.report_forms_display, name='report_forms_display'),
    path('printouts/merit-list/', views.merit_list, name='merit_list'),
    path('printouts/merit-list/download-pdf/', views.download_merit_list_pdf, name='download_merit_list_pdf'),
    path('printouts/api/exams/', views.api_exams_for_class, name='api_exams_for_class'),
    path('printouts/api/streams/', views.api_streams_for_grade_printout, name='api_streams_for_grade_printout'),
    path('printouts/api/subjects/', views.api_subjects_for_grade, name='api_subjects_for_grade'),
    path('printouts/api/teacher/', views.api_teacher_for_subject, name='api_teacher_for_subject'),
    path('printouts/api/analysis-data/', views.api_analysis_data, name='api_analysis_data'),
    path('printouts/api/analysis-report-pdf/', views.analysis_report_pdf, name='analysis_report_pdf'),
    path('learner/<int:student_id>/', views.learner_profile, name='learner_profile'),

    # ── Marks & exams ─────────────────────────────────────────────────────
    path('select-exam/', views.select_exam, name='select_exam'),
    path('select-exam-primary/', views.select_exam_primary, name='select_exam_primary'),
    path('api/clear-mark/', views.clear_mark, name='clear_mark'),
    path('api/save-mark/', views.save_mark, name='save_mark'),
    path('api/batch-save-marks/', views.batch_save_marks, name='batch_save_marks'),
    path('api/update-maximum-marks/', views.update_maximum_marks, name='update_maximum_marks'),
    path('api/return-sheet/', views.return_mark_sheet, name='return_mark_sheet'),

    # ── Results & reports ─────────────────────────────────────────────────
    path('results/', views.results_list, name='results_list'),
    path('results/download-pdf/', views.download_broadsheet_pdf, name='download_broadsheet_pdf'),
    path('report-cards/', views.report_card_select, name='report_card_select'),
    path('report-card-lookup/', views.report_card_lookup, name='report_card_lookup'),
    path('report-card-lookup/search/', views.report_card_lookup_search, name='report_card_lookup_search'),
    path('report-card-lookup/card/<int:student_id>/', views.report_card_lookup_card, name='report_card_lookup_card'),
    path('report/<int:student_id>/', views.individual_report, name='individual_report'),
    path('report/<int:student_id>/download-pdf/', views.download_individual_report_pdf, name='download_individual_report_pdf'),
    path('report/<int:student_id>/print-html/', views.individual_report_print_html, name='individual_report_print_html'),
    path('bulk-reports/', views.bulk_report_cards, name='bulk_report_cards'),
    path('bulk-reports/download-pdf/', views.download_bulk_report_pdf, name='download_bulk_report_pdf'),
    path('bulk-reports/generate-pdf/', views.start_bulk_report_pdf, name='start_bulk_report_pdf'),
    path('api/pdf-progress/<str:job_id>/', views.pdf_progress, name='pdf_progress'),
    path('api/pdf-cancel/<str:job_id>/', views.cancel_bulk_pdf, name='cancel_bulk_pdf'),
    path('api/pdf-download/<str:job_id>/', views.download_generated_pdf, name='download_generated_pdf'),
    path('bulk-reports/poll-status/', views.report_card_poll_status, name='report_card_poll_status'),

    # ── Comments ──────────────────────────────────────────────────────────
    path('manage-master-comments/', views.manage_master_comments, name='manage_master_comments'),
    path('manage-headteacher-comments/', views.manage_headteacher_comments, name='manage_headteacher_comments'),
    path('school-admin/comments/', views.admin_comments, name='admin_comments'),

    # ── Workspace switching (admin only) ──────────────────────────
    path('switch-workspace/', views.switch_workspace, name='switch_workspace'),

    # ── API endpoints ─────────────────────────────────────────────
    path('api/streams-for-grade/', views.api_streams_for_grade, name='api_streams_for_grade'),

    # ── School admin ──────────────────────────────────────────────────────
    path('school-admin/', views.school_admin_dashboard, name='school_admin_dashboard'),
    path('school-admin/grading-config/', views.grading_configuration, name='grading_configuration'),
    path('school-admin/faculty/', views.manage_faculty_matrix, name='manage_faculty_matrix'),
    path('school-admin/faculty/grade-streams/', views.faculty_grade_streams, name='faculty_grade_streams'),
    path('printouts/teachers-list/', views.teachers_list_printout, name='teachers_list_printout'),
    path('school-admin/faculty/teachers-list-pdf/', views.download_teachers_list_pdf, name='download_teachers_list_pdf'),
    path('school-admin/faculty/<int:teacher_id>/classes/', views.teacher_classes, name='teacher_classes'),
    path('school-admin/locks/', views.manage_assessment_locks, name='manage_assessment_locks'),
    path('school-admin/registration/', views.admin_add_student, name='admin_add_student'),
    path('school-admin/registration/search-fields/', views.admin_search_fields, name='admin_search_fields'),
    path('school-admin/registration/search-submit/', views.admin_student_search_submit, name='admin_student_search_submit'),
    path('school-admin/registration/search-reset/', views.admin_search_form_reset, name='admin_search_form_reset'),
    path('school-admin/registration/removed-export/', views.admin_removed_export, name='admin_removed_export'),
    path('school-admin/registration/graduates-export/', views.admin_graduates_export, name='admin_graduates_export'),
    path('school-admin/registration/profile/<int:student_id>/', views.admin_student_profile_card, name='admin_student_profile_card'),
    path('school-admin/registration/profile/<int:student_id>/edit/', views.admin_student_profile_edit, name='admin_student_profile_edit'),
    path('school-admin/registration/profile/<int:student_id>/save/', views.admin_student_profile_save, name='admin_student_profile_save'),
    path('school-admin/registration/profile/<int:student_id>/delete/', views.admin_student_delete, name='admin_student_delete'),
    path('school-admin/registration/analytics/<int:student_id>/', views.admin_student_analytics, name='admin_student_analytics'),
    path('school-admin/exams/', views.manage_exams, name='manage_exams'),
    path('school-admin/exams/send-results/', views.send_results, name='send_results'),
    path('school-admin/exams/edit/', views.edit_exam, name='edit_exam'),
    path('school-admin/exams/subject-paper-ratios/', views.subject_paper_ratios, name='subject_paper_ratios'),
    path('school-admin/exams/analyse/', views.analyse_exam, name='analyse_exam'),
    path('school-admin/exams/review/', views.review_stream_submission, name='review_stream_submission'),
    path('school-admin/exams/review-submission/', views.review_submission, name='review_submission'),
    path('school-admin/exams/publish-results/', views.publish_results_overview, name='publish_results_overview'),
    path('school-admin/exams/quick-publish-stream/', views.quick_publish_stream, name='quick_publish_stream'),
    path('school-admin/exams/save-min-subjects/', views.save_exam_min_subjects, name='save_exam_min_subjects'),
    path('school-admin/exams/send-reminders/', views.send_exam_reminders, name='send_exam_reminders'),
    path('school-admin/exams/upload-results/', views.upload_results, name='upload_results'),
    path('school-admin/classes/', views.manage_classes, name='manage_classes'),
    path('school-admin/classes/<int:grade_id>/streams/', views.manage_streams, name='manage_streams'),
    path('school-admin/classes/<int:grade_id>/streams/combine/', views.combine_streams, name='combine_streams'),
    path('school-admin/classes/<int:grade_id>/streams/split/', views.split_streams, name='split_streams'),
    path('school-admin/api/classes/<int:grade_id>/split-preview/', views.api_split_preview, name='api_split_preview'),
    path('school-admin/classes/<int:grade_id>/streams/<str:stream_name>/subjects/', views.manage_subjects, name='manage_subjects'),
    path('school-admin/api/class-list/', views.api_class_list, name='api_class_list'),
    path('school-admin/class-list/', views.class_list_page, name='class_list_page'),
    path('school-admin/add-new-class/', views.add_new_class, name='add_new_class'),
    path('school-admin/api/grade-subjects/', views.api_grade_subjects, name='api_grade_subjects'),
    path('school-admin/api/check-grade-streams/', views.api_check_grade_streams, name='api_check_grade_streams'),

    # ── Events ──────────────────────────────────────────────────────────
    path('school-admin/events/add/', views.add_event, name='add_event'),
    path('school-admin/events/<int:event_id>/delete/', views.delete_event, name='delete_event'),

    # ── Premium CSV Onboarding Engine ────────────────────────────────────
    path('school-admin/csv-onboard/', views.premium_csv_upload_page, name='premium_csv_upload'),
    path('school-admin/csv-onboard/fragment/', views.premium_csv_upload_fragment, name='premium_csv_upload_fragment'),
    path('api/csv-upload/', views.csv_upload_api, name='csv_upload_api'),
    path('api/csv-upload/progress/', views.csv_upload_progress, name='csv_upload_progress'),
    path('api/section-info/', views.get_section_info, name='get_section_info'),
    path('api/streams-for-grade/', views.get_streams_for_grade, name='get_streams_for_grade'),

    # ── SMS & Parent Communications ──────────────────────────────────────
    # Hub page (5-tab premium view)
    path('school-admin/communications/', views.communications, name='communications'),

    # Wallet / billing
    path('api/sms/wallet', views.api_sms_wallet, name='api_sms_wallet'),
    path('api/sms/packages', views.api_sms_packages, name='api_sms_packages'),
    path('api/sms/purchase', views.api_sms_purchase, name='api_sms_purchase'),
    path('api/sms/purchase/status', views.api_sms_purchase_status, name='api_sms_purchase_status'),
    path('api/sms/transactions', views.api_sms_transactions, name='api_sms_transactions'),
    path('api/sms/transactions/<int:tx_id>/receipt', views.api_sms_receipt, name='api_sms_receipt'),

    # Compose / dispatch
    path('api/sms/preview', views.api_sms_preview, name='api_sms_preview'),
    path('api/sms/send', views.api_sms_send, name='api_sms_send'),
    path('api/sms/quick', views.api_sms_quick, name='api_sms_quick'),

    # Campaigns & delivery logs
    path('api/sms/campaigns', views.api_sms_campaigns, name='api_sms_campaigns'),
    path('api/sms/campaigns/<int:campaign_id>/cancel', views.api_sms_campaign_cancel, name='api_sms_campaign_cancel'),
    path('api/sms/campaigns/<int:campaign_id>/resend-failed', views.api_sms_campaign_resend_failed, name='api_sms_campaign_resend_failed'),
    path('api/sms/logs', views.api_sms_logs, name='api_sms_logs'),
    path('api/sms/logs/<int:log_id>/resend', views.api_sms_log_resend, name='api_sms_log_resend'),

    # Templates / opt-outs / settings / audience data
    path('api/sms/templates', views.api_sms_templates, name='api_sms_templates'),
    path('api/sms/templates/<int:template_id>', views.api_sms_template_detail, name='api_sms_template_detail'),
    path('api/sms/opt-outs', views.api_sms_optouts, name='api_sms_optouts'),
    path('api/sms/opt-outs/<int:opt_out_id>', views.api_sms_optout_detail, name='api_sms_optout_detail'),
    path('api/sms/settings', views.api_sms_settings, name='api_sms_settings'),
    path('api/sms/fees', views.api_sms_fees, name='api_sms_fees'),
    path('api/sms/exams', views.api_sms_exams, name='api_sms_exams'),
    path('api/sms/students', views.api_sms_students, name='api_sms_students'),

    # Anonymous provider webhooks (payment callback / DLR / two-way STOP)
    path('api/webhooks/payments/sms', views.webhook_payment, name='webhook_payment'),
    path('api/webhooks/sms/delivery', views.webhook_delivery, name='webhook_delivery'),
    path('api/webhooks/sms/incoming', views.webhook_incoming, name='webhook_incoming'),
]