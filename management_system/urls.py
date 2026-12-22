from django.contrib.auth import views as auth_views
from django.urls import include, path
from management_system import password_reset as password_reset_views
from management_system.content_cache_views import (
    content_cache_invalidate,
    content_cache_manage,
)
from management_system.views import (
    ProfileDetail, CreateUser, DeleteUser, UpdateUser, CreateCourse, DeleteCourse,
    UpdateCourse, DeleteLesson, DeleteQuiz,
    about_page, academic_offerings_by_scope, academic_payment_document, academic_setup,
    academic_year_activate, academic_year_create, academic_year_delete, academic_year_edit,
    academic_year_level_delete, academic_year_level_weekdays, add_holiday, add_meeting,
    admin_panel, api_create_folder, api_delete_file, api_delete_files_batch, api_delete_folder,
    api_delete_m3u8_file, api_download_file, api_get_file_metadata, api_get_storage_stats,
    api_list_files, api_move_file, api_quiz_status, api_rename_file, api_search_files,
    application_analytics_dashboard, application_decision, application_delete,
    application_document, application_review, applications_dashboard, attendance_correction,
    attendance_management, attendance_policy_save, attendance_reconcile,
    bulk_application_decision, bulk_delete_courses, bulk_delete_lessons, bulk_delete_quizzes,
    bulk_delete_users, bulk_promotion_results, calendar_management, command_palette_search,
    content_qa_dashboard, copy_course_offerings, course_dashboard, course_offering_create,
    course_offering_delete, course_offering_edit, create_lesson, create_quiz,
    delete_attendance, delete_holiday, delete_meeting, delete_quiz_submission, download_qr,
    duplicate_course, duplicate_lesson, duplicate_quiz, evaluation_result_override,
    exceptional_course_assign, export_application_analytics_csv, export_evaluation_xlsx,
    export_grades_matrix_xlsx, export_quiz_submissions_csv, export_quiz_summary_csv,
    export_report_csv, export_report_xlsx, export_submission_csv, export_users_csv,
    generate_audio_download, grades_matrix_dashboard, historical_intake, historical_promote,
    index, lesson_dashboard, lesson_detail, lesson_document, lesson_manifest, level_create,
    level_delete, level_edit, levels_dashboard, media_gate_refresh, media_job_attachment_retry,
    media_job_cleanup, media_job_publish_retry, media_job_retry, media_job_source_complete,
    media_job_status, media_job_status_batch, media_job_stop, media_jobs_collection,
    media_processing_status, navigate_folder, payments_matrix_dashboard, portal,
    profile_academic_payment, profile_missing_documents, program_page, progress_dashboard,
    progress_heartbeat, promotion_formula, promotion_history, promotion_result, quiz_dashboard,
    quiz_detail, quiz_exceptional_opening, quiz_json_preview, quiz_recalculation_status,
    quiz_settings, quiz_snapshot, quiz_start, r2_management_dashboard, recalculate_quizzes,
    record_attendance, regenerate_qr, regrade_quiz_question, report_dashboard, robots_txt,
    scan_preview, scanner, signup, signup_settings, sitemap_xml, start_viewing_session,
    student_archive, student_calendar, student_erase, student_lookup, student_overview,
    submission_dashboard, submission_user, take_exam, update_lesson, update_quiz, upload_file,
    user_bulk_create, user_dashboard, user_profile, user_unlock, view_course_details,
    view_courses, view_lesson_details,
)
from management_system.direct_upload_views import (
    direct_upload_authorize,
    direct_upload_discard,
    direct_upload_limits,
)
from management_system.live_playback_views import (
    live_lecture_heartbeat,
    live_lecture_join,
    live_lecture_manifest,
    live_lecture_segment,
    live_lecture_view_status,
)
from management_system.admin_operation_views import admin_operation_download, admin_operation_status
from management_system.job_monitor_views import background_jobs, background_job_detail, background_job_status_batch, notification_group_recipients, notification_redelivery
from management_system.forms import UserLoginForm
from management_system.pwa_views import PwaLoginView, PwaLogoutView
from management_system.telegram_views import (
    telegram_account_unlink,
    telegram_accounts,
    telegram_attachment,
    telegram_admin_unlink,
    telegram_broadcast_confirm,
    telegram_broadcast_confirm_page,
    telegram_broadcast_cancel,
    telegram_broadcast_create,
    telegram_broadcast_detail,
    telegram_broadcast_recipient_delete,
    telegram_broadcasts,
    telegram_config,
    telegram_conversation_claim_view,
    telegram_conversation_detail,
    telegram_conversation_message_delete,
    telegram_conversation_mark_read,
    telegram_conversation_release_view,
    telegram_conversation_reply,
    telegram_conversations,
    telegram_conversations_mark_all_read,
    telegram_start_conversation,
    telegram_unlink,
)
from management_system.notification_views import (
    announcement_cancel,
    announcement_retry,
    notification_group_withdraw,
    notification_withdraw,
    notifications_management,
    notifications_recipient_count,
    student_notification_live,
    student_notification_open,
    student_notification_panel,
    student_notification_read,
    student_notification_read_all,
    student_notifications,
    student_quiz_reminder_preference,
)
from management_system import gallery_views as graduation_gallery_views
from management_system import portal_views as portal_extra_views
from management_system.student_experience_views import (
    student_experience_override,
    student_experience_settings,
    student_quizzes,
)
from management_system.support_chat_views import (
    student_support_attachment,
    student_support_chat,
    student_support_message_delete,
    student_support_send,
)

urlpatterns = [
    path("", include("management_system.pwa_urls")),
    path('dashboard/background-jobs/', background_jobs, name='background-jobs'),
    path('dashboard/notification-history/', background_jobs, {"notifications_only": True}, name='notification-history'),
    path(
        'dashboard/notification-history/group/<int:group_id>/recipients/',
        notification_group_recipients,
        name='notification-group-recipients',
    ),
    path('dashboard/notification-history/<str:source>/<int:source_id>/redeliver/', notification_redelivery, name='notification-redelivery'),
    path('dashboard/notification-history/notification/<int:notification_id>/withdraw/', notification_withdraw, name='notification-withdraw'),
    path(
        'dashboard/notification-history/group/<int:group_id>/withdraw/',
        notification_group_withdraw,
        name='notification-group-withdraw',
    ),
    path('dashboard/background-jobs/status/', background_job_status_batch, name='background-job-status-batch'),
    path('dashboard/background-jobs/<str:family>/<str:job_id>/', background_job_detail, name='background-job-detail'),
    path("offerings/<int:offering_id>/quizzes/<int:quiz_id>/snapshot/", quiz_snapshot, name="quiz-snapshot"),
    path(
        'login/',
        PwaLoginView.as_view(
            template_name="login.html",
            authentication_form=UserLoginForm
            ),
        name='user_login'
    ),
    path(
        'password-reset/',
        password_reset_views.PasswordResetView.as_view(),
        name='password_reset',
    ),
    path(
        'password-reset/sent/',
        auth_views.PasswordResetDoneView.as_view(
            template_name="password_reset/done.html"
        ),
        name='password_reset_done',
    ),
    path(
        'password-reset/complete/',
        auth_views.PasswordResetCompleteView.as_view(
            template_name="password_reset/complete.html"
        ),
        name='password_reset_complete',
    ),
    path(
        'password-reset/<uidb64>/<token>/',
        password_reset_views.PasswordResetConfirmView.as_view(),
        name='password_reset_confirm',
    ),
    path('', index, name="home"),
    path('portal/', portal, name="student-portal"),
    path('about/', about_page, name="about"),
    path('program/', program_page, name="program"),
    path('profile/', ProfileDetail.as_view(), name="view-profile"),
    path('profile/<int:user_id>/', ProfileDetail.as_view(), name="check-profile"),
    path('profile/missing-documents/', profile_missing_documents, name="profile-missing-documents"),
    path('profile/academic-payment/', profile_academic_payment, name="profile-academic-payment"),
    path('profile/telegram/unlink/', telegram_unlink, name="telegram-unlink"),
    path('courses/', view_courses, name="courses"),
    path('quizzes/', student_quizzes, name="student-quizzes"),
    path('offerings/<int:offering_id>/', view_course_details, name="course-details"),
    path('offerings/<int:offering_id>/quiz/<int:quiz_id>/start/', quiz_start, name="quiz-start"),
    path('offerings/<int:offering_id>/quiz/<int:quiz_id>/', take_exam, name="quiz-details"),
    path('offerings/<int:offering_id>/lesson/<int:lesson_id>/', view_lesson_details, name="lesson-details"),
    path('api/offerings/<int:offering_id>/quiz-status/', api_quiz_status, name="api-quiz-status"),
    path('offerings/<int:offering_id>/lesson/<int:lesson_id>/<int:file_index>/document/', lesson_document, name="lesson-document"),
    path('offerings/<int:offering_id>/lesson/<int:lesson_id>/audio/download/', generate_audio_download, name="audio-download"),

    # Notifications (student inbox and header bell)
    path('notifications/', student_notifications, name="student-notifications"),
    path('notifications/panel/', student_notification_panel, name="student-notification-panel"),
    path('notifications/live/', student_notification_live, name="student-notification-live"),
    path('notifications/read-all/', student_notification_read_all, name="student-notification-read-all"),
    path('notifications/exam-reminders/', student_quiz_reminder_preference, name="student-quiz-reminder-preference"),
    path('notifications/<int:notification_id>/open/', student_notification_open, name="student-notification-open"),
    path('notifications/<int:notification_id>/read/', student_notification_read, name="student-notification-read"),

    # In-app support chat (new student experience only)
    path('support/', student_support_chat, name="student-support"),
    path('support/send/', student_support_send, name="student-support-send"),
    path(
        'support/messages/<int:message_id>/delete/',
        student_support_message_delete,
        name="student-support-message-delete",
    ),
    path(
        'support/attachments/<int:attachment_id>/',
        student_support_attachment,
        name="student-support-attachment",
    ),
    
    # Admin Routes
    path('dashboard/', admin_panel, name="admin-panel"),
    
    # Users Dashboard
    path('dashboard/users/', user_dashboard, name="user-dashboard"),
    path('dashboard/users/create/', CreateUser.as_view(), name="user-create"),
    path('dashboard/users/bulk-create/', user_bulk_create, name="user-bulk-create"),
    path('dashboard/users/export-csv/', export_users_csv, name="export-users-csv"),
    path('dashboard/users/<int:user_id>/', user_profile, name="user-profile"),
    path(
        'dashboard/users/<int:user_id>/student-experience-override/',
        student_experience_override,
        name="student-experience-override",
    ),
    path('dashboard/users/<int:user_id>/delete/', DeleteUser.as_view(), name="user-delete"),
    path('dashboard/users/<int:user_id>/unlock/', user_unlock, name="user-unlock"),
    path('dashboard/users/<int:user_id>/archive/', student_archive, name="student-archive"),
    path('dashboard/users/<int:user_id>/erase/', student_erase, name="student-erase"),
    path('dashboard/users/<int:user_id>/update/', UpdateUser.as_view(), name="user-update"),
    path('dashboard/users/historical-intake/', historical_intake, name="historical-intake"),
    path('dashboard/users/historical-intake/<int:summary_id>/promote/', historical_promote, name="historical-promote"),
    path('dashboard/users/<int:user_id>/exceptional-courses/', exceptional_course_assign, name="exceptional-course-assign"),
    path('dashboard/users/<int:user_id>/telegram/unlink/', telegram_admin_unlink, name="telegram-admin-unlink"),
    
    # Courses Dashboard
    path('dashboard/courses/', course_dashboard, name="course-dashboard"),
    path('dashboard/courses/create/', CreateCourse.as_view(), name="course-create"),
    path('dashboard/courses/<int:course_id>/', view_courses, name="course-view"),
    path('dashboard/courses/<int:course_id>/delete/', DeleteCourse.as_view(), name="course-delete"),
    path('dashboard/courses/<int:course_id>/update/', UpdateCourse.as_view(), name="course-update"),
    path('dashboard/courses/<int:course_id>/duplicate/', duplicate_course, name="course-duplicate"),
    
    # Lesson Dashboard
    path('dashboard/lessons/', lesson_dashboard, name="lesson-dashboard"),
    path('dashboard/lessons/<int:lesson_id>/', lesson_detail, name="lesson-view"),
    path('dashboard/lessons/create/', create_lesson, name="lesson-create"),
    path('dashboard/lessons/<int:lesson_id>/update/', update_lesson, name="lesson-update"),
    path('dashboard/lessons/<int:lesson_id>/delete/', DeleteLesson.as_view(), name="lesson-delete"),
    path('dashboard/lessons/<int:lesson_id>/duplicate/', duplicate_lesson, name="lesson-duplicate"),
    path('dashboard/folder/', navigate_folder, name="navigate-folder-root"),
    path('dashboard/folder/<path:folder_id>/', navigate_folder, name="navigate-folder"),

    # Quiz Dashboard
    path('dashboard/quizzez/', quiz_dashboard, name="quiz-dashboard"),
    path('dashboard/quizzez/recalculate/', recalculate_quizzes, name="quiz-recalculate"),
    path('dashboard/quizzez/recalculate/<uuid:job_id>/', quiz_recalculation_status, name="quiz-recalculation-status"),
    path('api/admin-operations/<uuid:job_id>/status/', admin_operation_status, name="admin-operation-status"),
    path('api/admin-operations/<uuid:job_id>/download/', admin_operation_download, name="admin-operation-download"),
    path('dashboard/quizzez/import/preview/', quiz_json_preview, name="quiz-json-preview"),
    path('dashboard/quizzez/<int:quiz_id>/', quiz_detail, name="quiz-view"),
    path('dashboard/quizzez/<int:quiz_id>/questions/<int:question_id>/regrade/', regrade_quiz_question, name="quiz-question-regrade"),
    path('dashboard/quizzez/<int:quiz_id>/exceptional-opening/', quiz_exceptional_opening, name="quiz-exceptional-opening"),
    path('dashboard/quizzez/create/', create_quiz, name="quiz-create"),
    path('dashboard/quizzez/<int:quiz_id>/update/', update_quiz, name="quiz-update"),
    path('dashboard/quizzez/<int:quiz_id>/delete/', DeleteQuiz.as_view(), name="quiz-delete"),
    path('dashboard/quizzez/<int:quiz_id>/duplicate/', duplicate_quiz, name="quiz-duplicate"),

    # Submission Dashboard
    path('dashboard/quizzez/<int:quiz_id>/view-submission/', submission_dashboard, name="submission-dashboard"),
    path('dashboard/quizzez/<int:quiz_id>/view-submission/<int:user_id>/', submission_user, name="submission-user"),
    path('dashboard/quizzez/<int:quiz_id>/view-submission/<int:grade_id>/delete/', delete_quiz_submission, name="quiz-submission-delete"),
    path('dashboard/quizzez/<int:quiz_id>/export-csv/', export_quiz_submissions_csv, name="export-quiz-submissions-csv"),
    path('dashboard/quizzez/<int:quiz_id>/summary-csv/', export_quiz_summary_csv, name="export-quiz-summary-csv"),
    path('dashboard/grade/<int:grade_id>/export-csv/', export_submission_csv, name="export-submission-csv"),
    path('dashboard/reports/grades/', grades_matrix_dashboard, name="grades-matrix-dashboard"),
    path('dashboard/reports/grades/export-xlsx/', export_grades_matrix_xlsx, name="export-grades-matrix-xlsx"),
    path('dashboard/reports/payments/', payments_matrix_dashboard, name="payments-matrix-dashboard"),
    path('dashboard/reports/payments/<int:payment_id>/', academic_payment_document, name="academic-payment-document"),
    path('dashboard/reports/analytics/', application_analytics_dashboard, name="application-analytics"),
    path('dashboard/reports/analytics/export-csv/', export_application_analytics_csv, name="export-application-analytics-csv"),

    # Upload Videos
    path('dashboard/upload-files/', upload_file, name="upload-files"),
    path('api/media/jobs/', media_jobs_collection, name="media-job-create"),
    path('api/media/jobs/<uuid:job_uuid>/source-complete/', media_job_source_complete, name="media-job-source-complete"),
    path('api/media/jobs/<uuid:job_uuid>/', media_job_status, name="media-job-status"),
    path('api/media/jobs/status-batch/', media_job_status_batch, name="media-job-status-batch"),
    path('api/media/jobs/<uuid:job_uuid>/stop/', media_job_stop, name="media-job-stop"),
    path('api/media/jobs/<uuid:job_uuid>/cleanup/', media_job_cleanup, name="media-job-cleanup"),
    path('api/media/jobs/<uuid:job_uuid>/retry/', media_job_retry, name="media-job-retry"),
    path('api/media/jobs/<uuid:job_uuid>/attachment-retry/', media_job_attachment_retry, name="media-job-attachment-retry"),
    path('api/media/jobs/<uuid:job_uuid>/publish-retry/', media_job_publish_retry, name="media-job-publish-retry"),
    path('dashboard/media-processing/', media_processing_status, name="media-processing-status"),
    
    # R2 File Management
    path('dashboard/r2-management/', r2_management_dashboard, name="r2-management-dashboard"),
    path('api/r2/files/list/', api_list_files, name="api-list-files"),
    path('api/r2/files/delete/', api_delete_file, name="api-delete-file"),
    path('api/r2/files/delete-m3u8/', api_delete_m3u8_file, name="api-delete-m3u8-file"),
    path('api/r2/files/delete-batch/', api_delete_files_batch, name="api-delete-files-batch"),
    path('api/r2/files/rename/', api_rename_file, name="api-rename-file"),
    path('api/r2/files/move/', api_move_file, name="api-move-file"),
    path('api/r2/files/metadata/', api_get_file_metadata, name="api-get-file-metadata"),
    path('api/r2/files/download/', api_download_file, name="api-download-file"),
    path('api/r2/files/search/', api_search_files, name="api-search-files"),
    path('api/r2/folder/create/', api_create_folder, name="api-create-folder"),
    path('api/r2/folder/delete/', api_delete_folder, name="api-delete-folder"),
    path('api/r2/stats/', api_get_storage_stats, name="api-storage-stats"),
    
    # Bulk Operations
    path('api/bulk-delete/users/', bulk_delete_users, name="bulk-delete-users"),
    path('api/bulk-delete/courses/', bulk_delete_courses, name="bulk-delete-courses"),
    path('api/bulk-delete/lessons/', bulk_delete_lessons, name="bulk-delete-lessons"),
    path('api/bulk-delete/quizzes/', bulk_delete_quizzes, name="bulk-delete-quizzes"),

    path('dashboard/academic/copy/', copy_course_offerings, name="copy-course-offerings"),

    # Academic Setup
    path('dashboard/levels/', levels_dashboard, name="levels-dashboard"),
    path('dashboard/levels/create/', level_create, name="level-create"),
    path('dashboard/levels/<int:level>/edit/', level_edit, name="level-edit"),
    path('dashboard/levels/<int:level>/delete/', level_delete, name="level-delete"),
    path('dashboard/academic/', academic_setup, name="academic-setup"),
    path('dashboard/academic/year/create/', academic_year_create, name="academic-year-create"),
    path('dashboard/academic/year/<int:year_id>/edit/', academic_year_edit, name="academic-year-edit"),
    path('dashboard/academic/year/<int:year_id>/activate/', academic_year_activate, name="academic-year-activate"),
    path('dashboard/academic/year/<int:year_id>/delete/', academic_year_delete, name="academic-year-delete"),
    path('dashboard/academic/year-level/<int:scope_id>/weekdays/', academic_year_level_weekdays, name="academic-year-level-weekdays"),
    path('dashboard/academic/year-level/<int:scope_id>/delete/', academic_year_level_delete, name="academic-year-level-delete"),
    path('dashboard/academic/year-level/<int:scope_id>/offerings/', academic_offerings_by_scope, name="academic-offerings-by-scope"),
    path('dashboard/academic/offering/create/', course_offering_create, name="course-offering-create"),
    path('dashboard/academic/offering/<int:offering_id>/edit/', course_offering_edit, name="course-offering-edit"),
    path('dashboard/academic/offering/<int:offering_id>/delete/', course_offering_delete, name="course-offering-delete"),
    path('dashboard/academic/promotion-formula/', promotion_formula, name="promotion-formula"),
    path('dashboard/academic/promotion-formula/result/<int:result_id>/override/', evaluation_result_override, name="evaluation-result-override"),
    path('dashboard/academic/promotion-formula/result/<int:result_id>/promote/', promotion_result, name="promotion-result"),
    path('dashboard/academic/promotion-formula/promote/', bulk_promotion_results, name="bulk-promotion-results"),
    path('dashboard/academic/promotion-history/', promotion_history, name="promotion-history"),
    path('dashboard/telegram/', telegram_config, name="telegram-config"),
    path('dashboard/telegram/accounts/', telegram_accounts, name="telegram-accounts"),
    path('dashboard/telegram/accounts/<int:user_id>/unlink/', telegram_account_unlink, name="telegram-account-unlink"),
    path('dashboard/telegram/conversations/', telegram_conversations, name="telegram-conversations"),
    path('dashboard/telegram/conversations/read-all/', telegram_conversations_mark_all_read, name="telegram-conversations-mark-all-read"),
    path('dashboard/telegram/conversations/<int:conversation_id>/', telegram_conversation_detail, name="telegram-conversation-detail"),
    path('dashboard/telegram/conversations/<int:conversation_id>/reply/', telegram_conversation_reply, name="telegram-conversation-reply"),
    path('dashboard/telegram/conversations/<int:conversation_id>/read/', telegram_conversation_mark_read, name="telegram-conversation-mark-read"),
    path('dashboard/telegram/conversations/<int:conversation_id>/claim/', telegram_conversation_claim_view, name="telegram-conversation-claim"),
    path('dashboard/telegram/conversations/<int:conversation_id>/release/', telegram_conversation_release_view, name="telegram-conversation-release"),
    path('dashboard/telegram/conversations/<int:conversation_id>/messages/<int:message_id>/delete/', telegram_conversation_message_delete, name="telegram-conversation-message-delete"),
    path('dashboard/telegram/conversations/start/<int:user_id>/', telegram_start_conversation, name="telegram-start-conversation"),
    path('dashboard/telegram/attachments/<int:attachment_id>/', telegram_attachment, name="telegram-attachment"),
    path('dashboard/telegram/broadcasts/', telegram_broadcasts, name="telegram-broadcasts"),
    path('dashboard/telegram/broadcasts/new/', telegram_broadcast_create, name="telegram-broadcast-create"),
    path('dashboard/telegram/broadcasts/<int:broadcast_id>/confirm/', telegram_broadcast_confirm_page, name="telegram-broadcast-confirm-page"),
    path('dashboard/telegram/broadcasts/<int:broadcast_id>/confirm/send/', telegram_broadcast_confirm, name="telegram-broadcast-confirm"),
    path('dashboard/telegram/broadcasts/<int:broadcast_id>/cancel/', telegram_broadcast_cancel, name="telegram-broadcast-cancel"),
    path('dashboard/telegram/broadcasts/<int:broadcast_id>/recipients/<int:recipient_id>/delete/', telegram_broadcast_recipient_delete, name="telegram-broadcast-recipient-delete"),
    path('dashboard/telegram/broadcasts/<int:broadcast_id>/', telegram_broadcast_detail, name="telegram-broadcast-detail"),

    # App notifications (admin composer and sent history)
    path('dashboard/notifications/', notifications_management, name="notifications-management"),
    path('dashboard/notifications/recipient-count/', notifications_recipient_count, name="notifications-recipient-count"),
    path('dashboard/notifications/<int:announcement_id>/cancel/', announcement_cancel, name="announcement-cancel"),
    path('dashboard/notifications/<int:announcement_id>/retry/', announcement_retry, name="announcement-retry"),

    # Phase 3 - Student Applications
    path('signup/', signup, name="signup"),
    path('dashboard/applications/', applications_dashboard, name="applications-dashboard"),
    path('dashboard/signup-settings/', signup_settings, name="signup-settings"),
    path('dashboard/quiz-settings/', quiz_settings, name="quiz-settings"),
    path('dashboard/student-experience/', student_experience_settings, name="student-experience-settings"),
path('dashboard/content-cache/', content_cache_manage, name="content-cache"),
path('dashboard/content-cache/invalidate/', content_cache_invalidate, name="content-cache-invalidate"),
    path('dashboard/applications/<int:user_id>/', application_review, name="application-review"),
    path('dashboard/applications/<int:user_id>/document/<str:document_type>/', application_document, name="application-document"),
    path('dashboard/applications/<int:user_id>/delete/', application_delete, name="application-delete"),
    path('dashboard/applications/<int:user_id>/<str:decision>/', application_decision, name="application-decision"),
    path('api/bulk-application-decision/', bulk_application_decision, name="bulk-application-decision"),

    # Phase 5 - Attendance Calendar, QR, and Scanning
    path('dashboard/calendar/', calendar_management, name="calendar-management"),
    path('dashboard/calendar/meeting/add/', add_meeting, name="add-meeting"),
    path('dashboard/calendar/meeting/<int:meeting_id>/delete/', delete_meeting, name="delete-meeting"),
    path('dashboard/calendar/holiday/add/', add_holiday, name="add-holiday"),
    path('dashboard/calendar/holiday/<int:holiday_id>/delete/', delete_holiday, name="delete-holiday"),
    path('my-calendar/', student_calendar, name="student-calendar"),
    path('my-qr/', download_qr, name="download-qr"),
    path('dashboard/users/<int:user_id>/regenerate-qr/', regenerate_qr, name="regenerate-qr"),
    path('scanner/', scanner, name="scanner"),
    path('scanner/lookup/', student_lookup, name="student-lookup"),
    path('scan/<str:token>/', scan_preview, name="scan-preview"),
    path('scan/<str:token>/<str:action>/', record_attendance, name="record-attendance"),
    path('dashboard/attendance/', attendance_management, name="attendance-management"),
    path('dashboard/attendance/policy/', attendance_policy_save, name="attendance-policy-save"),
    path('dashboard/attendance/reconcile/', attendance_reconcile, name="attendance-reconcile"),
    path('dashboard/attendance/<int:record_id>/correct/', attendance_correction, name="attendance-correction"),
    path('dashboard/attendance/<int:record_id>/delete/', delete_attendance, name="attendance-delete"),

    # Phase 6 - Online Lecture Progress Tracking
    path('api/offerings/<int:offering_id>/lesson/<int:lesson_id>/start-session/<int:file_index>/', start_viewing_session, name="start-viewing-session"),
    path('offerings/<int:offering_id>/lesson/<int:lesson_id>/manifest/<int:file_index>/', lesson_manifest, name="lesson-manifest"),
    path('offerings/<int:offering_id>/lesson/<int:lesson_id>/manifest/<int:file_index>/gate/', media_gate_refresh, name="media-gate-refresh"),
    path('api/progress/heartbeat/', progress_heartbeat, name="progress-heartbeat"),
    path(
        'api/offerings/<int:offering_id>/live/<uuid:lecture_session_id>/join/',
        live_lecture_join,
        name="live-lecture-join",
    ),
    path(
        'api/live/heartbeat/',
        live_lecture_heartbeat,
        name="live-lecture-heartbeat",
    ),
    path(
        'live/<uuid:lecture_session_id>/manifest.m3u8',
        live_lecture_manifest,
        name="live-lecture-manifest",
    ),
    path(
        'live/<uuid:lecture_session_id>/status/',
        live_lecture_view_status,
        name="live-lecture-view-status",
    ),
    path(
        'live/<uuid:lecture_session_id>/segments/<int:sequence>.ts',
        live_lecture_segment,
        name="live-lecture-segment",
    ),
    path('api/direct-upload/authorize/', direct_upload_authorize, name="direct-upload-authorize"),
    path('api/direct-upload/discard/', direct_upload_discard, name="direct-upload-discard"),
    path('api/direct-upload/limits/', direct_upload_limits, name="direct-upload-limits"),
    path('dashboard/progress/', progress_dashboard, name="progress-dashboard"),

    # Phase 7 - Reports and Exports
    path('dashboard/reports/', report_dashboard, name="report-dashboard"),
    path('dashboard/reports/export-csv/', export_report_csv, name="export-report-csv"),
    path('dashboard/reports/export-xlsx/', export_report_xlsx, name="export-report-xlsx"),
    path('dashboard/academic/promotion-formula/export-xlsx/', export_evaluation_xlsx, name="export-evaluation-xlsx"),

    # Graduation gallery (student albums + management)
    path('graduates/', graduation_gallery_views.graduates, name="graduates"),
    path('graduates/<int:scope_id>/', graduation_gallery_views.graduation_gallery_detail, name="graduation-gallery-detail"),
    path('dashboard/galleries/', graduation_gallery_views.graduation_gallery_manage, name="graduation-gallery-manage"),
    path('api/gallery/upload-authorize/', graduation_gallery_views.gallery_upload_authorize, name="gallery-upload-authorize"),
    path('api/gallery/jobs/<uuid:job_id>/', graduation_gallery_views.gallery_job_status, name="gallery-job-status"),
    path('dashboard/galleries/jobs/<uuid:job_id>/retry/', graduation_gallery_views.gallery_job_retry, name="gallery-job-retry"),
    path('api/gallery/items/<int:item_id>/delete/', graduation_gallery_views.gallery_item_delete, name="gallery-item-delete"),

    # Download-our-app page (login-gated) and admin publishing
    path('download-app/', portal_extra_views.download_app, name="download-app"),
    path('download-app/file/', portal_extra_views.download_app_file, name="download-app-file"),
    path('dashboard/app-releases/', portal_extra_views.app_release_manage, name="app-release-manage"),
    path('dashboard/app-releases/<int:release_id>/delete/', portal_extra_views.app_release_delete, name="app-release-delete"),
    path('dashboard/banners/', portal_extra_views.banner_manage, name="banner-manage"),
    path('dashboard/banners/<int:banner_id>/toggle/', portal_extra_views.banner_toggle, name="banner-toggle"),
    path('dashboard/banners/<int:banner_id>/delete/', portal_extra_views.banner_delete, name="banner-delete"),

    path('dashboard/command-palette/search/', command_palette_search, name="command-palette-search"),
    path('dashboard/users/<int:user_id>/overview/', student_overview, name="student-overview"),
    path('dashboard/content-qa/', content_qa_dashboard, name="content-qa"),

    # Logout
    path('logout/', PwaLogoutView.as_view(next_page='home'), name='logout'),

    # P8-T04 - SEO
    path('robots.txt', robots_txt, name="robots-txt"),
    path('sitemap.xml', sitemap_xml, name="sitemap-xml"),
]
