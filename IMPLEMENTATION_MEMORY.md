# Current implementation handoff

## Round 11 - crash-recoverable reconciliation, quiz closing toast, account unlock and Arabic catalog repair (26 December 2026)

No new migration, dependency, model, setting, deployment-gate change or shared-doc change; `LIVE_STREAMING_DEPLOYMENT_ENABLED` remains default false and docs/v2/08 plus docs/v2/09 remain byte-identical.

Crash-recoverable attendance reconciliation: `management_system/live_streaming.py` now calls the existing idempotent `finalize_live_attendance_for_session(..., revoke_awarded=True)` after the storage flock and DB transaction are released for every accepted fragment on a stopped session with `complete_revision > 0`, including exact duplicate retries and restored-receipt file recovery. A crash after the fragment transaction but before finalization is therefore repaired when the recorder retries the already committed fragment; active-session fragments and repairs still do not finalize. `management_system/tests/test_live_streaming_validation.py` adds a crash-retry regression covering revocation and repeated idempotency.

Quiz closing toast: `views.take_exam` supplies `quiz_closing_epoch_ms`; `student_next/quiz.html` and legacy `display_quiz.html` include shared `partials/quiz_closing_toast.html`, `static/css/quiz_closing_toast.css` and `static/js/quiz_closing_toast.js`. Opening or remaining on a ready/exam quiz within five minutes of its effective closing shows a fixed-bottom, non-modal, pointer-events-none countdown toast (gold; urgent under one minute) driven by server time. A `quiz-closing-toast-visible` body class adds matching bottom padding so questions and choices can scroll clear of the toast. Labels are translated in Arabic with English fallback.

Account unlock: `login_lockout.unlock_account` now clears User lockout fields plus cached/database web username rate-limit windows (`login_rate_limit.clear_username_rate_limit`); mobile API behavior is left unchanged. `user_profile` computes `login_rate_limited` and exposes the existing logged Unlock account action to admins only (`can_manage_users`) for locked, failed-attempt, or username-rate-limited accounts; user detail shows `Rate limited` when applicable. Global IP throttling remains time-windowed as before.

Arabic catalog repair: replaced 34 corrupted question-mark `msgstr` blocks in `locale/ar/LC_MESSAGES/django.po` (including the login rate-limit message, content-cache labels and the new toast/unlock strings) with proper Arabic and recompiled `locale/ar/LC_MESSAGES/django.mo` via `msgfmt -c`; no `??` msgstr remains. The English catalog was left unchanged.

Changed files: `management_system/live_streaming.py`, `management_system/tests/test_live_streaming_validation.py`, `management_system/views.py`, `management_system/login_lockout.py`, `management_system/login_rate_limit.py`, `management_system/templates/partials/user_detail_content.html`, `management_system/templates/partials/quiz_closing_toast.html` (new), `management_system/templates/display_quiz.html`, `management_system/templates/student_next/base.html`, `management_system/templates/student_next/quiz.html`, `management_system/static/css/quiz_closing_toast.css` (new), `management_system/static/js/quiz_closing_toast.js` (new), `locale/ar/LC_MESSAGES/django.po`, `locale/ar/LC_MESSAGES/django.mo`, `IMPLEMENTATION_MEMORY.md` and `project_memory.md`.

Verification on disposable Docker PostgreSQL 16/Redis 7 (`lms-v2-fixes-net`, database `lms_v2_fixes`, containers removed after run): fresh `manage.py migrate` through 0152 OK; `manage.py check` clean; `manage.py makemigrations --check --dry-run` -> `No changes detected`; `manage.py test management_system.tests --noinput` -> 106 tests OK; disposable smoke verified lockout/rate-limit cache and DB clearing, admin-only Unlock/Rate limited rendering, rendered Arabic translations, new/legacy/exam quiz toast markup and the closing epoch; Node toast state check passed including reserved body-space class; `compileall` and `node --check` passed; `git diff --check` clean apart from CRLF notices; `audit_text_encoding` reports only the same 27 pre-existing typography lines in docs/v2/06, shared 08/09 and `live_timing/deterministic_timing.py`; shared 08/09 hashes remain `7fbf8e8ef9849d9121772b49af9772abac783014` and `0c5244366af1f9670b61811f9fea57d91dd1052b`. No merge or deploy; remaining hardware/R2/worker/Nginx/browser/threshold gates are unchanged.

## Round 10 - missing-sequence outage bounds, late-fragment attendance and per-day matrix filtering (26 December 2026)

BI-R04/BI-R05/BI-R06 plus 720p documentation reconciliation; no new migration, dependency, model, settings, locale or shared-doc change. `LIVE_STREAMING_DEPLOYMENT_ENABLED` remains default false and all existing runtime/hardware gates remain unchanged.

BI-R04: `management_system/live_attendance.py` evaluates missing sequence ranges against the remaining eligible timeline instead of reviewing every missing sequence. Each missing inclusive sequence range is bounded by nearest prior/next committed fragment timing (`previous end` to `next start`, leading 0/trailing `actual_elapsed_ms` only when consistent). Malformed, non-integer, inverted, duplicate, out-of-range, in-missing-range or otherwise inconsistent bounds fail closed to `REASON_COMPLETION_EVIDENCE_MISSING`; a reliable bound is acceptable only when its entire interval lies inside confirmed unrecovered outage time (empty intersection with eligible ranges). Overlapping outages stay merged/subtracted once; no outage is inferred from missing sequences; watched union math and all reason precedence are unchanged. Finalization now selects fragment `sequence` alongside timing/evidence fields.

BI-R05: `management_system/live_streaming.py` calls `finalize_live_attendance_for_session(..., revoke_awarded=True)` only after a newly committed fragment (`created=True`) on an already stopped session with `complete_revision > 0`, and only after the DB transaction commits and the global storage flock is released. Active-session fragments, exact duplicates and existing-receipt file restores do not finalize; `ingest_requested_fragment` inherits the path through `ingest_fragment`; repairs remain non-live evidence. Late normal fragments resolve missing-sequence review without adding watched credit; late black/non-MTrack fragments revoke awards to pending review and clear `awarded_at`.

BI-R06: `management_system/attendance_matrix.py` filters membership per canonical attendance day/meeting in SQL. `complete` needs a two-action day or an awarded live day; `incomplete` needs a one-action day with no awarded live attendance for that same offering/date, so a live award on another date no longer resolves an incomplete day. `scanned`/`not_scanned`/`absent`, source/action presentation-only filters, SQL pagination and no-synthetic-record behavior are preserved.

720p reconciliation: `docs/v2/06_LIVE_STREAMING.md` and `docs/v2/00_LMS_IMPLEMENTATION_PLAN.md` now record the final target H.264 1280x720, 12 FPS, 1024 kbps, GOV 24 where supported and mono AAC 128 kbps per room across DVR channels 1, 2, 5, primary only with no fallback resolution; superseded primary/fallback target wording is removed and the operator ONVIF snapshot stays clearly labeled as current observed state, not the approved target. Shared docs 08/09 remain byte-identical.

Changed files: `management_system/live_attendance.py`, `management_system/live_streaming.py`, `management_system/attendance_matrix.py`, `management_system/tests/test_live_streaming_validation.py`, `docs/v2/00_LMS_IMPLEMENTATION_PLAN.md`, `docs/v2/06_LIVE_STREAMING.md`, `IMPLEMENTATION_MEMORY.md`, `project_memory.md`. Verification on disposable Docker PostgreSQL 16/Redis 7 (`lms-v2-bi-r4-net`/`lms_v2_r4`, removed after run): fresh `manage.py migrate` through `0152` OK; `manage.py check` clean; `manage.py makemigrations --check --dry-run` -> `No changes detected`; `manage.py test management_system.tests --noinput` -> 105 tests OK (10 new focused tests covering BI-R04/R05/R06); `python -m compileall -q management_system learning_platform/settings.py` OK; `git diff --check` clean apart from CRLF notices; `audit_text_encoding` reports only the same 27 pre-existing typography lines in `docs/v2/06`, shared `08`/`09` and `live_timing/deterministic_timing.py`. Shared 08/09 hashes remain `7fbf8e8ef9849d9121772b49af9772abac783014` and `0c5244366af1f9670b61811f9fea57d91dd1052b`. Known remaining risks/gates: real R2/academic-backup copy/restore, physical camera/M-Track hardware, real Celery/beat/Nginx/browser acceptance, approved live attendance threshold/outage policy and two-room fault rehearsal; operator must configure threshold/outages. Next safe step: review the Round 10 diff and run the remaining staging/hardware acceptance checks before enabling the deployment gate.

## Round 9 - live attendance credit, gap-overlap review and completion revision revocation (24 December 2026)

BI-R01/BI-R02/BI-R03 focused correction round without new dependencies or migrations. Implemented one canonical awarded-live-attendance key query in `management_system/utils/attendance.py` (`awarded_live_attendance_keys`) joining `LiveLectureAttendanceEvidence.AWARDED` through `lecture_session.schedule.meeting` to `(student_id, course_offering_id, meeting_date)`; offline day grading now accepts `live_awarded=True` and returns one full on-time day credit. Integrated that single credit into `attendance_scores_for_students`, attendance matrix status/page rows (plus KPI support in `views.py`), offline reports/CSV rows (`utils/reports.py`), XLSX workbook attendance/daily sheets (`report_export.py`), student course progress `attendance_scanned` (`utils/student_data.py`) and academic evaluation. A student/day is credited once across live awards and scan records, `fully_scanned` remains scan-only, no `AttendanceRecord` is created, and online recorded-lesson attendance scoring is untouched. Matrix drawer displays the existing translated `Awarded` pill via `cell.live_awarded`.

BI-R02: `compute_eligible_timeline` now intersects merged source/transport manifest gaps with computed eligible ranges; only overlapping remaining gaps set `completion_gaps_unresolved`/`PENDING_REVIEW`, so gaps wholly inside confirmed platform outages do not hold attendance.

BI-R03: `complete_live_session` still preserves awards/idempotency for exact same-revision/manifest retries, but an accepted changed next revision calls `finalize_live_attendance_for_session(..., revoke_awarded=True)` so awards are re-evaluated or revoked against the new authoritative manifest while `awarded_at` is preserved if still qualifying.

Changed files: `management_system/utils/attendance.py`, `management_system/attendance_matrix.py`, `management_system/utils/reports.py`, `management_system/report_export.py`, `management_system/utils/student_data.py`, `management_system/live_attendance.py`, `management_system/live_streaming.py`, `management_system/views.py`, `management_system/templates/partials/attendance_management_content.html`, `management_system/tests/test_live_streaming_validation.py`, `docs/v2/00_LMS_IMPLEMENTATION_PLAN.md`, `docs/v2/06_LIVE_STREAMING.md` (camera resolution wording superseded by Round 10; shared 08/09 unchanged), this memory file, `project_memory.md`. No migration or dependency change; shared docs 08/09 hashes remain `7fbf8e8ef9849d9121772b49af9772abac783014` and `0c5244366af1f9670b61811f9fea57d91dd1052b`.

Verification on disposable Docker PostgreSQL 16/Redis 7 (`lms-v2-corr-net`/`lms_v2_corr`, removed after run): fresh `manage.py migrate` through `0152` OK; `manage.py check` clean; `manage.py makemigrations --check --dry-run` -> `No changes detected`; `manage.py test management_system.tests` -> 95 tests OK (including 3 new correction tests; full suite includes existing live contract/backup/validation tests); `audit_text_encoding` reported only 27 pre-existing typography lines across `docs/v2/06` (historical non-camera lines), shared docs `08`/`09` and `live_timing/deterministic_timing.py`; no changed/new line is flagged; local `node --check management_system/static/js/liveLecturePlayer.js` passed; `git diff --check` only CRLF notices. Remaining gates unchanged: real R2/academic-backup copy/restore, physical camera/M-Track hardware, real Celery/beat/Nginx/browser and two-room fault rehearsal; operator must configure live threshold and confirm platform outages; `LIVE_STREAMING_DEPLOYMENT_ENABLED` remains default false. No commit/push/deploy yet.

## Round 8 - live attendance awarding and platform-outage eligibility (24 December 2026)

Worktree `bibleinstitute-v2` on `implementation/lecture-automation-v2` (baseline `403cb16`); no commit, push, stage, branch, deploy or production migration. Shared `docs/v2/08` and `09` remain untouched.

Implemented BI-01/BI-02 without a second attendance system or new dependency: `AttendancePolicy.live_attendance_threshold_percent` is nullable with no default (validated 1..100 by model clean and a database check constraint, exposed in `AttendancePolicyForm`, the attendance settings template and admin; blank stays unconfigured). `LiveLectureAttendanceEvidence` keeps its existing identity/range fields and adds nullable `eligible_duration_ms`, `eligible_watched_ms`, `attendance_percent`, `threshold_percent`, `awarded_at`, `evaluated_at`, bounded `outcome_reason`, and terminal `AWARDED`/`NOT_AWARDED` statuses. `LiveLecturePlatformOutage` stores explicit admin-confirmed half-open `[start_ms, end_ms)` rows tied to a session with `confirmed_at`, nullable/protected `confirmed_by`, bounded `note`/`source` and start/interval/max-duration check constraints; minimal admin registration is admin-only and sets confirmer attribution. No outage row is inferred from heartbeats, disconnects, gaps or fragments.

New `management_system/live_attendance.py` owns the one eligibility/evaluation/finalization rule. Eligible timeline starts `[0, session.actual_elapsed_ms)`, excludes only merged confirmed outage intervals not covered by `LiveLectureFragment` records with `created_at <= actual_stop_utc` and valid clipped intervals, clips outage intervals to the terminal session and leaves repairs out of live availability. Watched ranges are merged and intersected with the eligible timeline (dedupe, outage exclusion, post-stop clipping, no lease/connection credit); percent is `ROUND_HALF_UP` to 2 decimals. Missing threshold on otherwise valid evidence transitions/retains `PENDING_THRESHOLD` with `threshold_not_configured` and computed evidence; unresolved/completion-gap/black/non-MTrack-audio/zero-eligible/invalid-outage/invalid-threshold conditions stay `PENDING_REVIEW` with safe reason and never award; otherwise `>= threshold` awards once and `< threshold` records `NOT_AWARDED`. Routine and default calls preserve already awarded rows; explicit `revoke_awarded=True` (admin outage changes) re-evaluates them, preserves `awarded_at` if still qualifying and revokes plus clears it when eligibility changes. Repeated/concurrent finalization is idempotent under transaction + row locks and keyset evidence batches (500 per batch, session-scoped). `stop_live_session` and `complete_live_session` invoke finalization in their existing transaction paths; `LiveLecturePlatformOutageAdmin.save_model/delete_model/delete_queryset` re-finalize affected stopped sessions with `revoke_awarded=True`; a `LiveLectureSessionAdmin` action re-evaluates selected stopped sessions with the default award-preserving behavior so operators can apply a threshold configured after stop. Existing `_clip_attendance_at_stop`, post-stop heartbeat rejection and pending mid-live heartbeat behavior remain. Recorded offline/online attendance scoring, playback contracts, public routes and shared contract payloads are unchanged.

Changed files: `management_system/models.py`, `management_system/live_attendance.py` (new), `management_system/live_streaming.py`, `management_system/forms.py`, `management_system/admin.py`, `management_system/templates/partials/attendance_management_content.html`, `management_system/migrations/0152_live_attendance_awarding_outage.py` (new), `management_system/tests/test_live_streaming_validation.py`, `locale/ar/LC_MESSAGES/django.po` and `.mo` (27 new entries only; manual append plus host `msgfmt -c` because `refresh_arabic_catalog` could not run cleanly in the Windows executor and its attempted refresh was restored from backup to avoid unrelated churn), `docs/v2/00_LMS_IMPLEMENTATION_PLAN.md`, `IMPLEMENTATION_MEMORY.md` and `project_memory.md`. No edits to migrations 0146-0151; the follow-up admin re-finalization work added no schema or migration.

Verification on disposable Docker PostgreSQL 16/Redis 7 (migration rehearsal `lms-v2-agentb-att-net`/`lms_v2_att`; latest full follow-up run `lms-v2-agentb-att2-net`/`lms_v2_att2`): fresh `manage.py migrate` applied through `0152` OK; `manage.py check` -> no issues; `manage.py makemigrations --check --dry-run` -> `No changes detected`; `python -m compileall -q management_system learning_platform/settings.py` OK; `manage.py test management_system.tests --noinput` -> 92 tests OK (including 14 new tests: 11 attendance/outage/idempotency/concurrency plus 3 admin outage/action/revocation tests); `msgfmt -c` Arabic catalog compile OK. Migration rehearsal on disposable `lms_v2_att`: with one existing policy row, migrated `0152 -> 0151` dropped only the new field/table/constraints while preserving `policy_rows=1`, then `0151 -> 0152` restored table, field and all four named constraints (policy row count stayed 1; reversed field value reset to NULL as expected, post-forward update with 80.00 and NULL succeeded); schema and migration are unchanged by the admin follow-up. `audit_text_encoding` exits nonzero only on the same pre-existing 29 typography lines in shared `06`/`08`/`09` and `live_timing/deterministic_timing.py`; all changed/new files are clean. Shared `08` hash `7fbf8e8ef9849d9121772b49af9772abac783014` and `09` hash `0c5244366af1f9670b61811f9fea57d91dd1052b` unchanged. No real camera/M-Track hardware, R2/backup bucket, Celery/beat worker, Nginx/browser or two-room capacity test; `LIVE_STREAMING_DEPLOYMENT_ENABLED` remains default false. No default threshold was invented: operators must configure one (and run the stopped-session admin re-evaluation action for already-stopped sessions); outage rows require explicit admin confirmation. Disposable containers/networks were removed after validation.

## Round 7 - real HTTPS Recorder/LMS joint smoke evidence (22 December 2026)

Documentation-only update; no code, migrations, dependencies, commits or pushes. LMS worktree `756508966dd802213ea5bd373257815fc2085313` (`implementation/lecture-automation-v2`) was exercised against pushed Recorder `a8c2a6a51388366a612b9c48fd9b071174d1a9f8` (Recorder working tree untouched; executed from a temp `git archive` extraction). Shared `08`/`09` hashes remain `7fbf8e8ef9849d9121772b49af9772abac783014` and `0c5244366af1f9670b61811f9fea57d91dd1052b`.

Round 6 had found an open-payload mismatch: Recorder `HttpLmsAutomationClient.open_live_session` serialized `LiveOpenSessionRequest` with `model_dump(exclude_none=True)`, sending local-only default `intended_parts: []`; LMS `_normalize_open_payload` requires the exact frozen key set without `intended_parts` and returned HTTP 400 `invalid_session`. Fixed at Recorder `a8c2a6a` (`app/services/lms_automation_client.py` now uses `model_dump(exclude_none=True, exclude={"intended_parts"})`), keeping `intended_parts` local for journal/mapping. Round 7 proxy capture confirmed the wire body keys are exactly `audio, capture_anchor_utc, capture_run_id, channel, effective_stop_utc, offering_id, recording_session_id, room, scheduled_start_utc, version, video` with `has_intended_parts=false` and `offering_id=1` preserved.

Fresh disposable Docker stack only (network/containers `lms-v2-joint-net`, `lms-v2-joint-pg` PostgreSQL 16, `lms-v2-joint-redis` Redis 7, `lms-v2-joint-app` `lms-load-app:local` on a random loopback port, DB `lms_joint_smoke` migrated through `0151`, seeded disposable admin/year/level/course/offering/meeting/draft lesson/live schedule only, temp self-signed HTTPS reverse proxy for the HTTPS-required Recorder client, dummy env values, no real credentials/R2/backup/Celery/Nginx/browser/hardware). Temp scripts/fixtures/certs/archive lived under `C:\Users\George\AppData\Local\Temp\opencode\lms-joint-smoke`; both repos were not edited by the smoke.

Results: missing `X-Key` open -> HTTP `401 authentication_required`; Recorder calendar fetch -> `200` parsed seeded event; direct unmodified Recorder client open -> `201` (`accepted_deadline_version=1`) and exact retry -> `200` same session ID; fragment upload -> `201 committed_ranges=[[0,0]]`, retry -> `200`, conflicting duplicate -> `409 fragment_conflict`, tampered-body checksum -> `400 fragment_checksum_mismatch`; deadline v2 -> `200 accepted_deadline_version=2`; stop (`scheduled`) -> `200 capture_state=stopped live_state=ended`; completion revision 1 (`[[0,1]]`, duration 12000, source gap `[[6000,12000]]`, `["part-a"]`) -> `200` remote `waiting_for_sources`; status requested `r1-o-1` (`original_fragment`, seq 1, null times) and `r1-m-6000-12000` (`muxed_repair`, `[6000,12000)`); repair upload -> `201` durable `muxed_repair` receipt, retry -> `200`; unavailable (`source_missing`) -> `201` durable `unavailable` receipt `sha256:null`, retry -> `200`; conflicting unavailable -> `409 source_request_conflict`; final status -> `200`, `requested_sources=[]`, remote `review_required`, stage `source_unavailable`, error `live_source_unavailable`, `publication_receipt=null`. Recorder pydantic responses parsed with no schema errors; dummy API key appeared `0` times in Django logs. All `lms-v2-joint-*` containers, temp network and temp root were removed; `git status --short` clean and `git diff --check` clean after this docs update.

Remaining risks/blockers: real R2 and distinct `LIVE_ACADEMIC_MEDIA_BACKUP_BUCKET` credentials/copy-and-restore checks, Celery/beat workers, Nginx runtime, browser/student end-to-end flows, physical camera/M-Track hardware, approved live attendance threshold/outage policy, and two-room capacity/fault rehearsal remain unexecuted. Processing/publication was intentionally not run past the verified source-request boundary; `LIVE_STREAMING_DEPLOYMENT_ENABLED` stays false until those gates pass.

## Live V2 superseded revisions, VPS temp cleanup and deployment config checks (22 December 2026, Round 6 continuation)

Active work continued on `implementation/lecture-automation-v2` at `b8434b9`; no commit/push, no new migration, no new dependency, and no change to shared `08`/`09` (git hashes `7fbf8e8ef9849d9121772b49af9772abac783014` and `0c5244366af1f9670b61811f9fea57d91dd1052b`). Prior Round 5 content below is preserved as history.

Changed files this round: `management_system/live_processing.py` (shared superseded-revision constant use, bounded atomic supersede helpers preserving evidence and cancelling queued/awaiting old child media jobs, revision checks in process claim/final/review/error paths, record/schedule/backup/publish/retry/recovery guards, `ensure_live_processing_job` supersedes stale session jobs, status reports stale non-published jobs as `superseded_revision`, repair reuse across `revision <= job.revision` only when non-overlapping current fragments/current-revision repairs), `management_system/live_streaming.py` (superseded constants, cleanup eligibility filters ignore old-revision active processing/media/unresolved requests, path-safe bounded `cleanup_eligible_live_session_media` under shared V2 lock + session row lock rechecking `live_safe_to_delete_local`, removing only named fragment/repair/live-source `.ts` files with counts/bytes, symlink/traversal/missing handling), `management_system/media_tasks.py` (recovery bounded stale-job supersede scan and stale queued/processing checks; guard/cancel stale live child jobs in `process_media_job`; idempotent `cleanup_published_live_media` task with `session_id` direct mode, bounded `limit` keyset scan by `session_id`, optional `chain_next`, per-session failure isolation and summary), `management_system/media_processing.py` (live publish rejects superseded revision with `LIVE_SUPERSEDED_ERROR`), `learning_platform/settings.py` (media queue route and daily 03:45 beat entry `limit=20, chain_next=True` for cleanup), tracked `management_system/tests/test_live_academic_backup.py` (4 superseded-revision tests and 7 cleanup tests), `management_system/tests/test_live_streaming_validation.py` (revision-2 prior-repair reuse test), and `docs/v2/00_LMS_IMPLEMENTATION_PLAN.md` (Round 6 evidence). No deferred cleanup marker/migration was needed; the task is idempotent over existing files and bounded by keyset scan plus beat continuation.

Decisions/invariants: processing/recovery never processes or redispatches a revision older than `session.complete_revision`; stale non-published jobs are atomically marked `FAILED`/`superseded_revision`/`live_processing_superseded_revision` with source/timing/review evidence preserved, while `PUBLISHED` old revisions are excluded from all mutation paths and retain valid publication history. Current revision 2 jobs are created normally through `ensure_live_processing_job`; fragments are session-wide and received repairs from earlier revisions are reused only when they do not overlap current fragments or current-revision repairs. Cleanup reuses `live_safe_to_delete_local` as the sole eligibility rule (with old-revision references ignored consistently) and never touches R2/DB publication/backup records, recorded media, original audio, active/unpublished sessions, unrelated session directories, unrelated files or symlink targets; shared V2 lock and session lock revalidated before removal; missing files idempotent; failures preserve failed files and do not fail other sessions.

Verification this round (fresh disposable network `lms-v2-r2-net`, PostgreSQL 16 `lms-v2-r2-pg` database `lms_v2_r2`, Redis 7 `lms-v2-r2-redis`, all removed after validation): `manage.py migrate` fresh through 0151 OK; `manage.py check` clean; `manage.py makemigrations --check --dry-run` -> `No changes detected`; `manage.py test management_system.tests` -> 78 tests OK (66 prior plus 12 new: superseded revision safety, repair reuse, bounded temp cleanup and gate/symlink/lock/bounded scan tests); `node --check management_system/static/js/liveLecturePlayer.js` OK; shared 08/09 hashes unchanged; `git diff --check` clean; `audit_text_encoding` exits nonzero only for the same pre-existing 29 typography lines in shared `docs/v2/06`, byte-identical shared `08`/`09`, and `management_system/live_timing/deterministic_timing.py`. Read-only deployment config validation with temporary non-secret files under temp (no real certs/volumes/network touched): `docker compose --env-file .env -f compose.application.yml -f compose.infrastructure.yml config` -> exit 0, rendered `live_stream_data` mounts and `LIVE_STREAMING_DEPLOYMENT_ENABLED: "false"`; `nginx:1.27.5-alpine` `nginx -t` against checked-in `nginx.conf`/`default.conf`/`monitoring.conf`/`proxy_params.conf` and `cloudflare-ranges.conf` content with temporary self-signed certs, runtime upstream/cloudflare/monitoring files and temporary htpasswd -> exit 0, syntax OK/test successful (temporary runtime upstream used `127.0.0.1:8000 resolve` for syntax validation).

Known risks/blockers: real configured distinct `LIVE_ACADEMIC_MEDIA_BACKUP_BUCKET` copy and independent restore check remain unexecuted; live attendance threshold/outage policy remains unapproved; real Celery/beat workers, Nginx runtime DNS/upstream (`lms-app-blue`/green), browser/student end-to-end and two-room capacity rehearsal remain unrun; cleanup removes only VPS temporary artifacts and never R2/backup or protected original media. `LIVE_STREAMING_DEPLOYMENT_ENABLED` remains default false. Next safe step: run the staging backup/restore and real worker/Nginx acceptance checks before any deployment gate enablement.

## Live V2 recovery, backup lock, publication gates and review (22 December 2026, continuation)

Active task: finish the LMS PR #12 P1 recovery/publication/review/cleanup-gating units on `implementation/lecture-automation-v2` (worktree `bibleinstitute-v2`, baseline `6d76ea2`), preserving the existing recorded-media paths. Prior content below is retained as history; this section is the current handoff.

Changed files: `management_system/models.py` (LiveLectureProcessingJob fields `owner_id`, `heartbeat_at`, `attempt_count`, `backup_dispatched_at`, `review_evidence`), new migration `management_system/migrations/0151_live_processing_recovery_ownership.py` (also normalizes four existing live check-constraint expressions whose model/migration state had drifted; no semantic change, no edits to 0146-0150), `management_system/live_streaming.py` (canonical UTC/publication/R2/academic-backup receipt validators, `live_output_keys`, `live_safe_to_delete_local` now validates current child jobs and their R2/academic-backup receipts, live status uses it; added missing `_range_size` helper used by attendance stop clipping), `management_system/live_processing.py` (owner claim/heartbeat/attempt, saved operational auto-timing reuse, idempotent manual failed-source retry, manual retry respects deployment gate, live_child key/digest helper, backup/publication under V2 lock with durable dispatch marker and specific blocker mapping, review-evidence/interval validation for missing audio/black/silence/repairs, remote status receipt/blocker preservation, imported missing `_source_request_specs`), `management_system/media_processing.py` (live publication validates canonical R2/backup receipts, all intended parts/lessons, canonical publication receipt before saving), `management_system/media_tasks.py` (stale PROCESSING/source-assembly owner recovery with no auto rerun and operator log, backup/publication recovery re-dispatch while V2 lock free and stale, backup task returns status), `management_system/admin.py` (LiveLectureProcessingJob readonly/new fields, retry failed live source action, idempotent no-op published backup retry), `management_system/live_playback.py` (pending-review start when fragments contain black/non-MTrack evidence), `learning_platform/settings.py` (`LIVE_PROCESSING_OWNER_STALE_SECONDS`, default 3600), tracked test modules updated with hoisted top-level imports: `management_system/tests/test_live_academic_backup.py` (shared fixtures, owner recovery, backup/publication lifecycle, real-PostgreSQL concurrent backup/publication and manual retry, concurrent duplicate/conflicting fragment ingestion with synthetic MPEG-TS), `management_system/tests/test_live_request_contract.py` (publication receipt validation including R2/academic-backup checks, two-part visibility/retry/crash recovery, safe-to-delete gating with current receipt validation, X-Key HTTP ingest/status/source-request/repair/unavailable contract using synthetic MPEG-TS), `management_system/tests/test_live_streaming_validation.py` (missing-audio/black/repair review, attendance pending/caps/delayed-stop, viewing-session replacement, lease expiry, resume playlist/offset and media-gap waiting; `.gitignore` ignores new `**/test_*.py`, so tests remain in tracked modules), and `docs/v2/00_LMS_IMPLEMENTATION_PLAN.md` (Round 5 plus ASCII punctuation cleanup in that file).

Decisions/invariants: recovery only marks orphaned PROCESSING parents (no children) failed when owner liveness is false or heartbeat lease is stale; it preserves source/timing/review evidence and requires manual retry, never auto-runs failed work. Duplicate deliveries cannot create duplicate children or reclaim a live PROCESSING job; lock-busy leaves QUEUED/REVIEW recoverable. Manual failed-source retry queues once under a row lock, respects the deployment gate, keeps reviewed timing on the existing review path, and reuses preserved auto timing only when the source SHA-256 still matches. Backup and publication share the same V2 filesystem lock as encode/source processing; lock-busy is deferred with `backup_dispatched_at` cleared, never failed. Recovery dispatches stale `academic_backup_required`/`publication_ready` work only while the lock is free and deduplicates via row lock + 60s marker. Specific blockers are preserved in status: `academic_backup_unconfigured`, `academic_backup_invalid_destination`, `academic_backup_copy_failed`, `academic_backup_size_mismatch`, `academic_backup_hash_mismatch`, `academic_backup_manifest_mismatch`, `academic_backup_manifest_invalid`, `academic_backup_receipt_stale`, `r2_receipt_invalid`, `publication_failed` plus stable error codes. Publication receipts require exact six-key shape, matching revision/lesson/intended part IDs, strict booleans, and parseable UTC; R2/backup receipts are shape/digest/UTC validated in live publish paths; lesson/links/part relationships and all children attached are required before publish. Missing-audio intervals are fragment/repair evidence only; auto holds on missing audio anywhere or black/silence inside kept ranges; admin-approved keep ranges must exclude missing-audio/silence intervals, may explicitly approve remaining black, retain full source timeline, and never mark missing audio valid; successful camera/M-Track repairs alone do not hold. `safe_to_delete_local` is computed eligibility only, never deletion: requires matching valid publication receipt and matching current verified R2/academic-backup receipts against the current child jobs (revision, lesson, intended parts, session prefix, output count, key digest, all attached), stopped/ended capture, 24 elapsed hours, no open live viewer lease, no active processing/media work, and no pending source requests; protected originals/used raw media remain untouched. Attendance has no approved LMS threshold and remains pending; no threshold was invented.

Verification on 22 Dec 2026 (isolated Docker networks `lms-v2-agentb-net` and review rerun `lms-v2-agentb2-net`, disposable PostgreSQL 16 and Redis 7, fresh databases `lms_v2_agentb`/`lms_v2_agentb2`): `manage.py check` clean; `manage.py makemigrations --check --dry-run` -> `No changes detected`; `manage.py migrate` applied all through 0151 on fresh PG; migration 0151 reverse to 0150 and forward re-apply with one saved live processing row preserved row count 1 and non-dropped fields (new columns dropped/redefaulted as expected for reverse rehearsal); rerun on `lms-v2-agentb2` fresh migrate through 0151; `manage.py test management_system.tests` -> 66 tests OK (includes real PostgreSQL `TransactionTestCase` threaded concurrent duplicate and conflicting fragment ingestion, backup/publication serialization, concurrent manual retry dispatch, X-Key HTTP ingest/status/source-request/repair/unavailable contract, safe-delete receipt gating, viewing-session replacement/lease expiry/resume playlist/media-gap waiting, review and attendance tests); `node --check management_system/static/js/liveLecturePlayer.js` OK; `git diff --check` clean; `audit_text_encoding` still exits nonzero only for pre-existing typography in shared `docs/v2/06`, byte-identical shared `08`/`09`, and `management_system/live_timing/deterministic_timing.py` (changed files/tests and edited 00 plan are clean). Shared 08/09 git hashes remain `7fbf8e8ef9849d9121772b49af9772abac783014` and `0c5244366af1f9670b61811f9fea57d91dd1052b`. Tests use synthetic MPEG-TS and in-memory fake R2; no real R2/backup bucket write or restore was performed, and no real Celery worker/Nginx/browser/two-room load rehearsal was run. `LIVE_STREAMING_DEPLOYMENT_ENABLED` remains default false.

Known risks/blockers: real configured distinct `LIVE_ACADEMIC_MEDIA_BACKUP_BUCKET` credentials and independent restore check remain unexecuted; original source review's "both audio sources missing" wording maps to fragment/repair `audio_origin=missing` evidence intervals, but real recorder/device media was not used; no approved live attendance threshold/outage policy exists; cleanup/deletion is eligibility-only (no deletion code added); real worker restart/lease recovery with Celery/Redis liveness and Nginx protected delivery remain unrun. Next safe step: configure a staging distinct backup bucket and run the documented operator capture-output backup/restore check, then run real worker/Nginx browser acceptance before enabling the deployment gate. Containers/volumes from this round are disposable and destroyed after validation; no repo artifacts were generated.

## Live lecture V2 ingest (22 December 2026)

Active work: partial LMS implementation of live lecture streaming from
`docs/v2/00_LMS_IMPLEMENTATION_PLAN.md`, `06_LIVE_STREAMING.md` and
`08_SHARED_STREAMING_CONTRACT.md`. The worktree starts at the verified
`1b9c73ae61f0dc4164cdba62a578f2e7269b18a8` on
`implementation/lecture-automation-v2`.

Observed: `/api/automation/` already has machine-only `X-Key` authentication,
rate-limited auth failures, `{"error_code": ...}` error envelopes, and a
verified scheduled-lecture upload/status/publish pipeline. There are no live
ingest routes or durable live session/fragment models. `AcademicYearLevelMeeting`
maps dates to offerings but has no room or camera assignment. Existing recorded
playback is separately authorized through `media_delivery` and
`progress_activity`; keep those contracts unchanged. `MEDIA_WORK_DIR` is a
private volume mounted to processing workers, not the web slots or Nginx.

Implemented in this worktree: separate machine-authenticated, idempotent
session/fragment/status/deadline/stop/complete routes using the exact 08 v1
contract; an explicit local-admin meeting/room/channel schedule and one global
default-off admin switch plus a deployment-only fail-closed gate defaulting
false; checksummed fragment receipts and atomic durable writes on a named
volume; backward-compatible calendar events containing stable meeting and
offering IDs, local date, and the optional configured room/channel mapping;
plus an HLS manifest/player path gated by current enrollment,
an opaque cookie lease and an Nginx internal X-Accel file route. A second
student device replaces the previous live lease, each lease expires after 60
seconds, and bounded unique watched intervals persist as attendance evidence.
The last reported live position is retained separately from the unique watched
interval union and used to resume on a later join. A singleton settings-row
lock serializes free-space checks and fragment writes across concurrent rooms.
Evidence stays pending because there is no approved live attendance threshold.
The exact fragment metadata is one compact JSON object in
`X-Fragment-Metadata`, capped at 2,048 encoded bytes. Nginx reads the shared
volume read-only and its internal alias cannot be requested directly.

Remaining: no FFprobe/TS decoding/keyframe/codec validation before playback;
no deterministic source repair, `MediaProcessingJob` creation, publication,
part visibility verification, R2/academic backup checks, deletion gate or
operator retry path. Source/transport gaps and generated black/silence are
held for review in status. The HLS playlist/player and heartbeat timeline
mapping are not verified in a real browser or with the recorder. Do not claim
full end-to-end completion, attendance credit, safe cleanup or production
readiness.

Architecture question found before implementation: a safe room/offering mapping
is absent from the current calendar schema. Add only the smallest explicit
schedule assignment that binds an existing meeting to a room and source channel;
do not infer it from client data. Authorization boundaries are the existing
automation key for recorder ingest and existing offering access for any student
surface. The calendar model has no meeting start/end time, so recorder times
remain locally configured; it must match the stable meeting ID and Cairo-local
date rather than display titles. Lock the session row for sequence uniqueness and stop/deadline updates,
then lock the singleton settings row to serialize disk-reserve checks across
sessions; write each short fragment to a same-volume temporary file, fsync and
atomically rename before committing its receipt. Bound request memory and
enforce a 10 GiB free-space reserve. The shared metadata header/response
contract in docs/v2/08 is byte-identical to the recorder implementation branch.

Verification observed so far: `python -m compileall -q` over the changed
Python modules and migration succeeded; `node --check
management_system/static/js/liveLecturePlayer.js` succeeded; `git diff
--check` succeeded. `python manage.py check` could not run because Django is
not installed in the executor, and offline `uv pip install` could not find
Django in its cache. No Django migration drift check, ORM smoke, HTTP smoke,
container build, Nginx config check, or browser test has run. No migration has
been applied to a database. No production migration, media cleanup or
deployment is in scope.

## Quiz dashboard row actions restored (6 December 2026)

Regression: the quiz dashboard sets `submission_view=True`, and the condensed
`partials/table_and_pagination.html` action cell handled that as the whole row
action branch. Quiz rows therefore showed only Details and View Submissions;
Edit and Delete disappeared, and the per-row Recalculate/Reconcile buttons were
unreachable inside the never-taken `{% else %}` branch. Course and lesson list
rows still rendered Edit/Delete through that branch; the student dashboard uses
its own row template and kept View/Edit/Deactivate.

Fix: one action cluster. Recalculate/Reconcile render first for quiz rows when
`caps.manage_academic_setup`; Details and View Submissions stay in the quiz
branch; Edit (`caps.manage_content`) and Delete (`caps.delete_content`) are
shared by quiz, course and lesson rows; submission rows keep View/Export/Delete
submission only.

Changed file: `management_system/templates/partials/table_and_pagination.html`.
No view, URL, model, migration or translated-string change.

Verification: `manage.py check` clean; `audit_text_encoding` passed (1,133
files); `git diff --check` only the existing line-ending warning; a Django
template render smoke over the real template asserted 18 outcomes: quiz admin
has Edit/Delete/Details/Submissions/Recalculate/Reconcile, quiz staff has Edit
but no Delete/Submissions/Recalculate, course and lesson rows still have Edit
(and lesson Delete for admin), and submission rows have no Edit/Delete.

Risk: rendered with the real template and capabilities, not against a running
database-backed instance. Next safe step: open the quiz dashboard as admin and
staff and confirm the edit form opens in the page region.

## Monitoring subdomains with basic auth (30 November 2026)

`nginx/monitoring.conf` exposes `metrics`, `alerts` and `logs` under
`bibleinstitute-eg.org` through the shared `lms_monitoring` network. Nginx
joins that network in `compose.infrastructure.yml`; the monitoring ports stay
bound to `127.0.0.1` for SSH tunnels. One `auth_basic` file at
`nginx/auth/monitoring.htpasswd` protects all three hosts, and the existing
Cloudflare origin guard still applies. DNS records must be proxied and the
origin certificate must cover the three names. The hash file is gitignored;
`setup_infrastructure.sh` creates the directory and warns when it is missing.

## Monitoring env ownership (30 November 2026)

`enable_pg_stats.sh --apply` is run with sudo per the runbook. Its env writer
replaced `.env` and `.compose.env` with root-owned 600 files, so the deploy
user could not read `PG_EXPORTER_DSN` and `setup_monitoring_stack.sh` refused
to start. `write_env_key` now preserves the target file's owner before the
atomic replace. Existing hosts: `sudo chown deploy:deploy .env .compose.env`.

Follow-up: `compose.monitoring.yml` passed `--config.expand-env`, which
Alertmanager v0.28.1 does not support, and the generated YAML kept literal
`${...}` placeholders. Removed the flag; `setup_monitoring_stack.sh` now
writes the actual values (single-quote YAML escaping for the SMTP password),
sets the config to 600, and masks secrets in `--dry-run`.

## Exam reminder spacing and submission review CSS (30 November 2026)

Two UI defects from round-trip verification:

- The student "Exam reminders" card on My learning has no page CSS. Added
  `.sn-reminder-card` padding/margin and explicit eyebrow/h2/p margins in
  `student_next.css`; the copy is no longer flush with the card edge.
- HTMX navigation to an admin quiz submission showed the graded answer review
  unstyled until a refresh. `quiz_review.css` was linked only in
  `submission_detail.html`'s `{% block style %}`; an HTMX swap never reloads
  `<head>`. The stylesheet now loads from `admin_panel.html` with the other
  shell modules, and the child block/link was removed. No other admin template
  uses `{% block style %}`.

Changed files: `management_system/static/css/student_next.css`,
`management_system/templates/admin_panel.html`,
`management_system/templates/submission_detail.html`. No view, model,
migration, or translated-string change.

Verification: `manage.py check` clean; `audit_text_encoding` passed (1132
files); a Playwright fixture using the real `student_next.css` measured 20 px
top / 21 px inline card padding, 4 px eyebrow-heading, 5 px heading-copy and
12 px copy-button gaps at 1400 px and 390 px; a second fixture using the real
`admin_workspace.css` + `quiz_review.css` measured the review card at
`padding: 15px 16px`, `border: 1px`, grade input `84px` and styled pills; a
template check asserted one shell `quiz_review.css` link, no page-level block,
and `hx-select="#page-region"` on the submission navigation trigger.

Risk: the real HTMX swap was not exercised in a browser because no local
PostgreSQL/app stack was running; the fix is verified at the template-load and
stylesheet-render level. Next safe step: with Docker up, open a submission from
the submissions table and confirm no refresh is needed.

## Nginx Cloudflare origin guard (30 November 2026)

Incident: after the `nginx.conf`/`default.conf` refresh, every Cloudflare
visitor received 403 `access forbidden by rule`. The runtime include enabled
`real_ip_header CF-Connecting-IP`, so `$remote_addr` became the visitor; the
`allow <cloudflare ranges> / deny all` list then tested that visitor address
and denied it. Direct clients were denied as intended, but proxied clients
were denied too.

Fix: the runtime include is now http-context and keeps real_ip for logs and
limits, but origin access uses `geo $realip_remote_addr $origin_allowed`.
Every server block tests `if ($origin_allowed = 0) { return 403; }`, so the
guard checks the original peer while `$remote_addr` stays the visitor.
`nginx/nginx.conf` includes the runtime file at http level; `nginx/default.conf`
and the monitoring template use the guard. `deploy/update_cloudflare_ranges.sh`
generates the new shape; its cleanup trap no longer exits 1 on a missing
backup.

Verified: `nginx -t` with the new config; a trusted peer plus spoofed
`CF-Connecting-IP` returns 301 (not 403); a peer outside the geo list returns
403; the generator dry-run exits 0.

Rollout on an existing host: pull, migrate any monitoring block that still
includes `nginx-cloudflare.conf`, install `nginx/cloudflare-ranges.conf` as
`runtime/nginx-cloudflare.conf`, `nginx -t` + reload, then rerun the app
deploy. The weekly `lms-cf-ranges.timer` now regenerates the same shape.

## Student exam all-questions view (30 November 2026)

Scope: new student theme only (`student_next/quiz.html`). The exam now opens
with every question visible on one scrolling page. A two-button "All questions"
/ "One at a time" switch above the first question changes the layout without a
reload; the choice is remembered per browser in `localStorage` key
`sn-exam-view` (default `all`). One-at-a-time keeps the existing single-card
flow. Only students in exam mode see this; preview/review pages are unchanged.

Behaviour:

- All view: all cards visible, Previous/Next hidden, header shows
  "Answered X of Y", the numbered card stays on desktop as a jump list and is
  fully hidden at <=900 px; the card's "Current" legend entry is hidden too.
- One view: existing behaviour (single card, pager, "Question X of Y",
  numbered card and Current state).
- Clicking a number in all view scrolls to and focuses that question; switching
  to one view opens the last number selected. Submit, autosave, snapshot
  restore and the all-answer validation are unchanged.
- Removed the server-side `hidden` from non-first question cards so the default
  all-question page works without JavaScript; the form starts with
  `is-view-all` so the CSS matches the default before the deferred script runs.

Review follow-up (security/performance/mobile layout):

- No new server endpoint, data or trust boundary. Every question card was
  already in the exam DOM (hidden after the first), so the all view discloses
  nothing new. The stored value is normalized to `all`/`one`; localStorage
  access is guarded, and no new HTML/URL sink was introduced.
- The answered counter and number lookup are now incremental: O(n) on load,
  O(1) per answer and per nav update, instead of rescanning all cards on every
  keystroke. This matters at the `MAX_QUESTIONS` limit of 200.
- The toggle is 40 px tall, wraps, and uses the existing global
  `:focus-visible` outline. Screenshot review caught the mobile flex-shrink
  regression from the new grid wrapper; `.sn-question-wrap` now takes
  `width: 100%` at <=900 px so cards fill the column in both directions.
- A 200-question, 4x-CPU-throttled mobile benchmark measured 0.505 s total
  task / 0.239 s layout (typical 20-question quizzes are about a tenth of
  that). A `content-visibility: auto` experiment cut it to 0.203 s / 0.090 s
  but made far programmatic scroll jumps land up to 6,195 px off, so it was
  not adopted.

Changed files: `management_system/templates/student_next/quiz.html`,
`management_system/templates/student_next/partials/quiz_questions.html`,
`management_system/static/js/student_next/quiz.js`,
`management_system/static/css/student_next.css`, Arabic catalog
`locale/ar/LC_MESSAGES/django.{po,mo}`. No view, model or migration change.

Verification:

- Playwright/Chromium against the real `student_next.css`, `quiz.js` and
  `quiz_runtime.js` on a minimal exam page: 33/33 checks covering default all,
  answered header, restored snapshot answers, pager visibility, toggle and
  persistence across reload, numbered-card jump/current handoff, mobile card
  hidden in all and visible in one, and zero page errors.
- Narrow-layout checks at 360 px and 390 px, English and Arabic RTL: 27/27
  checks for no horizontal overflow, full-width question cards, 40 px toggle
  targets, all/one question visibility, hidden/visible numbered card, visible
  submit, no page errors. Desktop, mobile English and mobile Arabic screenshots
  were inspected against the theme.
- `manage.py check` clean; `makemigrations --check --dry-run` no changes;
  both templates compile; `node --check` clean; CSS braces balanced;
  `msgfmt -c` clean; catalog 0 fuzzy/0 untranslated; `audit_text_encoding`
  1,174 files; `git diff --check` clean apart from the existing line-ending
  warning.
- `refresh_arabic_catalog` ran twice with a stable PO hash. New labels:
  "All questions" = "كل الأسئلة", "One at a time" = "سؤال واحد في كل مرة",
  "Question view" = "عرض الأسئلة". The refresh also filled four fuzzy entries
  from the uncommitted content-cache/login-rate work and "IP address".

Known risks: the refresh retains 19 question-mark msgstr entries in the
uncommitted content-cache UI; they predate this change and were left untouched.
A stored one-at-a-time choice can briefly show all cards before the deferred
script applies on a slow device. At the 200-question maximum, the all view
still lays out and paints every card on mobile; virtualization or
`content-visibility` was rejected because it broke far scroll jumps.

Next safe step: review the working-tree diff and, when deploying, run
`collectstatic` (the derived asset version changes) and one real student exam
on desktop and mobile.

## Exam-page cache and top-of-file imports (28 November 2026)

Scope: the last measured optimization target (the quiz GET page that pushed the
150-lecture + 150-exam mixed run to a 10.1 s p99) plus the repository rule that
application imports stay at the top of the module.

Exam page:

- `management_system/views.py` gained `_exam_question_payloads(quiz_id)`, which
  caches `Question.serialize()` results per quiz under the content-cache topic
  `exam-questions` (300 s). `take_exam` copies each payload, runs
  `prepare_exam_question` on the copy (per-request item shuffle), strips the
  five answer fields and shuffles the question order, so behaviour and answer
  secrecy are unchanged.
- Invalidation reuses the existing hooks: `Question.save/delete` and the quiz
  question-removal action delete `exam-questions` as well as `quiz-questions`;
  `content_cache.TOPICS` lists the new family so the superadmin page can clear
  it.
- Warm-cache measurement inside the load app container (20-question quiz, real
  ORM path): 11 statements, zero `management_system_question` SELECTs, 24.2 ms
  wall, 37 ms in-view, 19 ms template render. The first hit per Gunicorn
  process compiles the legacy exam templates (2.5 s cold); subsequent hits are
  the warm numbers.
- A defect introduced while inserting the helper was caught by the first
  profile: the edit split `@login_required` from `take_exam` and attached it to
  the helper. The decorator is restored on `take_exam`; the profile now
  returns 200 for a real student.

Import hygiene (user instruction: no imports inside functions):

- Hoisted to module top: `content_cache` in `models.py`/`views.py`,
  `invalidate_student_experience_mode_cache` via the new
  `student_experience/cache.py` (models cannot import `mode.py` directly
  without a cycle), `login_lockout` helpers in `pwa_views.py`, `forms.py`,
  `utils.network` in `pwa_views.py`/`web_push.py`, `can_view_jobs` in
  `notification_views.py`, `TelegramMessage` in `student_notifications.py`,
  `telegram.support`/`telegram_tasks` in `support_chat.py`,
  `TelegramAccount`/`TelegramBotConfig`/`stored_token`/`telebot` in `tasks.py`,
  `tasks.send_account_lock_alert`/`translation` in `login_lockout.py`,
  `revoke_user_mobile_access` in `account_deletion.py`, `media_gate.period_seconds`
  in `media_delivery.py`, `uuid` in `views.py` (the media drawer fragment used a
  function-local `UUID`), `subprocess`/`tempfile` in the Arabic catalog command,
  `redis`/`settings` in `learning_platform/celery.py`, and `Vapid`/`serialization`
  in `learning_platform/settings.py`.
- Remaining lazy imports, by design: the three `management_system` imports in
  `learning_platform/celery.py` signal handlers (the module loads from
  `learning_platform/__init__.py` before the Django app registry exists), and
  the standalone `deploy/` and `load_tests/` scripts that import Django after
  setting `sys.path`/`django.setup()`.
- Verification: AST sweep over `management_system/` and `learning_platform/`
  reports only those three; `manage.py check` clean; Ruff
  F401/F811/F821/F841 clean on every touched module; the app container boots
  and serves `/healthz/` 200.

Load fixture state: the disposable stack is up as 6 workers x 2 threads with
PostgreSQL/Redis/Celery/beat/nginx. `load_tests/k6/quiz-users.json` holds 440
fresh level-2/3 users (excluding already-submitted ones) and
`load_tests/k6/cookies.json` holds 746 app-created sessions.

The k6 harness now has `KPI=strict` (aggregate p99 < 1500 ms, p95 < 1000 ms,
every route p99 < 1500 ms, zero failed requests, 100% checks) and a
`student_lifecycle` scenario covering courses, course, lesson, quiz hub, quiz
attempt on the first iteration, notifications, calendar and profile. The final
acceptance is two sequential 5-minute runs: 150 browse + 150 exam, then 300
lifecycle VUs.

Mixed-run results are recorded in `docs/pending/OPTIMIZATION_REPORT_2026-11-28.html`.
The single consolidated final document is
`docs/pending/FINAL_OPTIMIZATION_RESULT_2026-11-28.html` (configuration, proven
numbers, the two 5-minute acceptance definitions and their invalid status).
The 5-minute acceptance runs completed with **native k6** on the host (2 CPUs,
4 GB monitor; the generator no longer ran inside the 8 GB Docker VM):
browse 150 VUs 111.4 rps / p99 27.6 ms / 0 failed; quiz 150 VUs p99 202.8 ms /
0 failed / 1,350 checks; lifecycle 300 VUs 1,048 rps / p99 1,017 ms / 0 failed /
177,672 checks, every read route p99 < 1,400 ms. The lifecycle quiz-write routes
measured p99 2.3-2.5 s, but the app log (2 s threshold) recorded no slow quiz
handler, so that tail is the 2-CPU k6 generator. The engine failures were the
8 GB WSL VM OOM-killing the k6 container (kernel OOM log). The stack is stopped;
the `lms_load_pg` volume is kept. Results are in
`docs/pending/FINAL_OPTIMIZATION_RESULT_2026-11-28.html`.

## HTMX double Alpine initialization crash (28 November 2026)

Reported: `Uncaught TypeError: Cannot convert undefined or null to object` in
Alpine 3.13.3 when navigating the admin by HTMX (for example to a quiz
submission); a full refresh of the same URL worked.

Cause: Alpine 3.13.3 registers `initTree` as an on-added-nodes hook, so every
node HTMX inserts (page region, OOB sidebar/mobile nav, Telegram panel, drawer
body) is initialized once by Alpine's mutation observer. `admin_shell.js` and
`student_next/shell.js` then called `Alpine.initTree()` on the same content.
Each `x-for` initialization registers its own cleanup, so a double-initialized
table column picker registered two cleanups and rendered its rows twice; on the
next swap the second cleanup ran `Object.values(el._x_lookup)` after the first
had deleted it and threw. Browser Back/Forward also restored duplicated rows.

Fix: removed every redundant manual `Alpine.initTree()` call. `admin_shell.js`
keeps `closeAdminMenu`, focus/scroll/animation and the chat-panel scroll; the
drawer keeps `htmx.process` (HTMX attributes) and Alpine's observer binds the
Alpine directives. `student_next/shell.js` keeps only the dismissed-alert
restore on swap. No template, view, model or migration change.

Verification: Playwright/Chromium harness with the real vendored htmx 4.0.0 and
Alpine 3.13.3, the real `<meta htmx-config>` (`morphIgnore` `data-`, `x-`, `@`,
`:`), the real `admin_shell.js`, an OOB sidebar and a column-picker `x-for`.
HEAD: two component inits per render, four rendered column rows, two
`Cannot convert undefined or null to object` page errors across forward/Back.
Fixed: one init per render, two rows, no console/page errors, list and sidebar
Alpine bindings still work after swaps, and Back/Forward restore correctly.
`node --check` both files; `audit_text_encoding` 1158 files; `git diff --check`
clean.

Same-class follow-up fixes found by the repo-wide sweep:

- `direct_upload.js` and `password_tools.js` listened for `htmx:afterSwap`, the
  htmx 2/3 event name. htmx 4 only dispatches `htmx:after:swap`, so forms
  inserted by an HTMX navigation never received the direct uploader or the
  password generator. Both now listen for `htmx:after:swap`.
- `direct_upload.js` and `gallery_lightbox.js` read `event.target`, which in
  htmx 4 is the clicked source element, not the swapped region. Both now use
  `event.detail.ctx.target` with a document fallback, so swapped upload forms,
  password forms and gallery cells are enhanced.
- Stale comments that named the removed `Alpine.initTree()` and the old
  `afterSwap` event were corrected (`tableManager.js`, `lessonForm.js`).

Audited and left unchanged because they already guard or use the htmx 4
contract: the other `htmx:after:swap` handlers (`academic_setup`, `applications`,
`application_analytics`, `city_select`, `country_select`, `media_status`,
`scanner`, `student_banner`, `telegram_chat_pagination`, `calendar_day_sheet`,
`lesson_media`) either use `ctx.target`, rebind idempotently through
`data-*`-bound flags, or scan globally; every Alpine component/store registers
inside `alpine:init`; `backgroundJobsMonitor` and `progressTracker` work as
global function `x-data` references (verified in Alpine 3.13.3); no manual
`Alpine.initTree()` call remains.

Follow-up verification: Playwright/Chromium with real htmx 4, an HTMX
navigation injecting an upload form, a password form and a gallery cell. HEAD:
none bound (`directUploadBound`/`passwordTools`/`galleryBound` absent, lightbox
stays closed). Fixed: all three bound, the password tool widget renders, and
the lightbox opens with media. `node --check` on all changed scripts;
`audit_text_encoding` 1162 files; `git diff --check` only the repository's
existing line-ending warnings.

Risk: browser-verified against the vendored runtimes but not against the
running instance (no database in this environment). Deploy requires
`collectstatic`; the derived `STATIC_ASSET_VERSION` changes with the file
mtime, so clients pick up the new scripts.

## Infrastructure programme tooling (28 November 2026)

Status: Phases 2, 3, 4, 5, 7, 8 and the Phase 6/9 harness are implemented in
the working tree (commit `591cfe3` plus this unit's uncommitted files). Phase 1
(TLS renewal) was rejected by the user because certificates come from
Cloudflare. Phase 10 Task 4 is deferred. No production host, provider, database
or migration was touched; nothing is pushed.

Added, all local/operator-run:

- Phase 2: `deploy/pg_backup_lib.sh`, `backup_postgres.sh`,
  `restore_postgres.sh`, `install_backup_timer.sh`. Weekly full + daily
  incremental K2 chains, age encryption, two local and two remote chains,
  restore drill, and sanitized status metrics to `BACKUP_PUSH_URL`. Chain
  mechanics were proved on a real `postgres:18` container: full -> incremental
  -> `pg_combinebackup` -> `pg_verifybackup` -> start -> 5500 rows.
- Phase 3: `nginx/nginx.conf`, rewritten `default.conf` + `proxy_params.conf`,
  `cloudflare-ranges.conf` and `update_cloudflare_ranges.sh`. Cloudflare-only
  ingress with loopback health allowance, JSON logs, request id, rate limits,
  upstream keepalive with `resolve`, 60 s timeouts and the 30 MB body cap.
  `nginx -t` passes in `nginx:1.27.5-alpine`; the live range list is 15 IPv4 +
  7 IPv6.
- Phase 4: `compose.monitoring.yml`, `monitoring/alloy/config.alloy`,
  `monitoring/vmalert/alerts.yml`, `deploy/enable_pg_stats.sh`,
  `deploy/setup_monitoring_stack.sh`. VictoriaMetrics/VictoriaLogs/vmalert/
  Alertmanager/Alloy/exporters/cAdvisor, loopback-only UIs, one alert route from
  available email/Telegram credentials. Alloy `validate` passes.
- Phase 5: approved CPU/memory shares and limits in both compose files; Postgres
  at 2.5 CPU/1024 shares/512M shm.
- Phase 7: read-only `management_system/management/commands/check_edge_rules.py`
  compares the live transform/firewall entrypoints with the committed pair.
- Phase 8: `upload_limit_rows()` in `direct_uploads.py` is the one server-owned
  upload table, rendered on Media -> Upload files with nine purposes; four
  Arabic catalog entries compiled.
- Phase 6/9 harness, this unit: `load_tests/preflight.py` (env/marker guard, no
  Django import), `load_tests/compose.load.yml` (disposable PG18 + Redis + an
  `app` matrix profile built from this repo), `load_tests/.env.example`,
  `load_tests/init/01-marker.sql`, `load_tests/k6/{config.js,lib/auth.js,
  scenarios.js,README.md}`, `load_tests/run_matrix.py` (workers x threads cells,
  k6 in `grafana/k6:0.57.0`, health gate, data reconcile, hashed report),
  `load_tests/reconcile_load_data.py` (persisted-data oracle) and
  `load_tests/smoke/phase09_query_audit.py` (EXPLAIN ANALYZE + repeated-SQL
  audit). `.gitignore` excludes `load_tests/.env`, `users.json` and reports.

Verification performed in this unit:

- Built `lms-load-app:local` from the current tree and ran the load stack.
- `load_tests/preflight.py`: passes with the marker
  (`lms-load-disposable:v1`, 2026-11-28 09:18:02+00) and refuses a missing
  `--confirm-disposable`, a `lms`/`postgres` database and user, a non-allowlisted
  host, a production domain or secret, and provider keys.
- Seeder on the compose stack: 250 offerings, 2000 lessons, 2250 quizzes, 65000
  questions, 100 students, sample offerings/quizzes/lessons per level, committed
  gate token pair. `reconcile_load_data.py` clean (102 users, 275 enrollments,
  15 grades, 300 answers, 60 progress rows, zero violations).
- Matrix smoke cell w3-t4, 3 VUs, 15 s: k6 passed, p95 11.8 ms, 5.8 req/s,
  reconcile clean. This validates the runner, network alias, CSRF/session path
  and the oracle, not capacity.
- `phase09_query_audit.py --counts` on the seeded DB: all EXPLAIN paths under
  0.3 ms; student pages return 200 with 13 (courses), 7 (course), 8 (lesson) and
  14 (quiz) statements and zero normalized statements repeated four or more
  times. The guard also refused a non-`lms_load_*` database in a real run.

Heavy run (28 November 2026, same 4-vCPU stack, no Docker limit change,
native Windows k6, 100,002 students):

- Calibration at 3 x 4: 20/50/100/150/200 VUs passed gold (45.6 to 380 RPS,
  p95 16 to 355 ms); 300 VUs kept 391 RPS but p95 rose to 1.83 s (gold fail).
- Ten-cell matrix at 200 VUs: 4 workers x 2 threads won at 408.4 RPS, p95
  208 ms, p99 1.45 s. 6 x 2 reached 402.6 RPS; 2 x 8 failed gold at p95 1.23 s.
- Peak at 250 VUs, 4 x 2: 437 RPS, p95 825 ms, p99 2.26 s; one repeat missed a
  gold route gate, so 250 is past the knee.
- Quiz at 50 VUs (targeted active pool): 500/500 checks, p95 117 ms, p99 1.55 s;
  three quiz runs added 138 grades and 2,760 answers; reconcile zero violations.
- Media and heartbeat-abuse scenarios have no valid numbers: no local HLS
  fixture, so start-session and heartbeat never ran. The harness now gates on
  failed checks (a previous media run passed with 33,300 failed checks) and
  sleeps on fixture failure instead of hot-looping.
- Query audit at 100k: courses 13, course 7, lesson 8, quiz 11 statements, no
  repeated SQL; `online_attendance_batch` is the expensive report query at
  57.8 ms / 4,389 shared buffers.
- Report: `docs/pending/LOAD_TEST_REPORT_2026-11-28.html` (ignored), with three
  measured sequence diagrams, calibration/matrix/peak tables, the sweet spot and
  the Phase 9/10 pain-point list.

Decisions and invariants: load targets must be `lms_load_*` on an allowlisted
local host with the harness marker; Secure cookies are off only because the
harness is plain HTTP loopback; k6's exit status is the gate; the reconcile
oracle is independent of the request path; failed cells and failed repeats are
kept in the report.

Remaining: the VPS re-measurement of the winning cell (4 x 2) and Phases 2/3/4/7
execution (backup, ingress, monitoring, edge check), the local HLS fixture for
the media/heartbeat-abuse scenarios, PG/k6 telemetry per matrix cell, the
fresh-VM recovery drill, and Phase 10 operator evidence (48 h and real
provider/device checks). No claim of programme completion while those are open.

Next safe step: run the 4 x 2 cell at 200 VUs on the VPS, record PG connections,
CPU and the p99 tail, then execute the Phase 2/3/4 checklist there. Do not
change the 3 x 4 production default from PC numbers alone.

## Final independent reviews applied (27 November 2026)

Four independent read-only reviews covered the whole implementation:
authorisation/security (applied earlier), academic/data correctness,
jobs/performance/APIs, and UI/i18n/deploy/maintainability. Every confirmed
finding is fixed in the working tree; nothing is staged, committed, pushed or
deployed.

Academic/data fixes:

- Partial-failure promotion repeats the failed courses at the source level in
  the destination year (`_failed_destination_offerings`) while the normal
  enrollment still advances. Preloaded offering facts are reused; only missing
  courses are queried.
- Promotion re-reads the active year under `lock_academic_transition`; if it
  changed after chunk facts were loaded, the facts are reloaded so destination
  scopes, payments and offerings match the fresh year.
- `build_course_context` accepts `lesson_detail_ids`; the lesson page passes
  the current lesson, so lessons after page 1 show real progress. Offline
  students get per-lesson progress, while their course ring still prefers
  attendance.
- Attendance `scanned`/`complete`/`incomplete` membership uses the complete
  entrance/exit pair; display-only source/action filters no longer change it.
- `unpack_quiz_form` ignores a posted `total_grade` and always computes it from
  the question grades.

UI/i18n/deploy fixes:

- `DeleteCourse`, `DeleteLesson` and `DeleteQuiz` return the existing 409
  message on `ProtectedError` for DELETE as well as POST.
- Staff no longer see delete/deactivate controls, the bulk delete bar or the
  View Submissions button; they follow `caps.delete_content`/`caps.grade`.
- Academic setup write buttons, modals, activate/edit/delete and weekday forms
  follow `caps.manage_academic_setup`; the calendar Add Holiday/Meeting modals
  follow `can_manage_holidays`/`can_edit_meetings`.
- The rail logo links to the actor's first permitted section. The install-app
  page shows the student offline library only to students through
  `has_active_role(request.user, ("student",))`.
- Notification history is reachable by Admin and Staff through the
  announcements capability; Background jobs stays Super-Admin-only.
- `refresh_arabic_catalog` now passes `locale=["ar"]`, dedupes by
  `(msgctxt, msgid)` before msgmerge, preserves the reviewed translation of an
  unchanged key, extracts JavaScript `gettext` strings with xgettext (Django
  reads JS as Python in the django domain), skips `.min.js` bundles, and keeps
  single-`%` runtime twins of `%%` template labels without the python-format
  flag. It no longer restores arbitrary catalog entries by substring (the old
  `function` resurrection path), does not approve fuzzy guesses (new fuzzy
  entries stay flagged for review; the command stops with `CommandError` until
  they are translated), parses escaped quotes inside PO strings,
  keeps the header stable and writes normalized blocks (byte-idempotent). The
  missing JavaScript and Python strings are translated. The catalog is 3607
  entries, 0 fuzzy, 0 untranslated, no duplicate msgids, `msgfmt -c` clean; a
  fresh extraction matches it exactly and two runs are byte-identical. The
  junk `locale/a` and `locale/r` directories from the old `locale="ar"` call
  are deleted.

Jobs/performance/API fixes:

- Media cleanup recovery matches `public_id`, not pk, when it dispatches a
  recovered cleanup.
- Lesson link reads share the one `parse_lesson_links` cluster.
- Gallery zip entries stream to bounded temp files instead of buffering each
  entry.
- Browser push scan/claim honours `subscription.enabled_at`.
- Media recovery consults the worker liveness key before waiting out the
  heartbeat grace.
- Direct-upload finalize publishes inside the storage-lock transaction and
  deletes its final object when the status write fails; staging deletion runs
  on commit.

Residual gaps closed after the reports:

- Manifest rename is now copy -> record rewrite -> delete. `R2Manager`
  `copy_m3u8_with_segments` copies every child and the rewritten manifest and
  returns the old children; `delete_m3u8_originals` removes them only after
  `_execute_file_rename` has rewritten references and committed the deleting
  cursor. A crash mid-copy resumes idempotently, and a failed reference write
  keeps the old files. `batch4_jobs.py` now has three manifest-order checks
  (49/49).
- Direct-upload finalize reserves the exact `final_key` in a committed
  transaction before publishing, holds the capability row across the publish,
  reuses the reserved key on retry, and deletes a previously reserved final
  object on cancel, expiry and purge. A hard crash leaves a PENDING row naming
  the object, so the sweep can remove it and a retry publishes exactly once.
  A concurrent terminal failure does not delete a shared reserved key; the
  FAILED row keeps it tracked for the bounded purge, and the purge deletes
  objects before rows so an empty pending sweep cannot strand bytes. A
  concurrent finalize that loses the reservation re-checks FINALIZED and
  returns the winner's key. `phase08_direct_uploads.py` cases 11a-11e prove the
  crash, sweep, retry, purge-only and failed-delete paths; the phase08 smoke
  passes 16/16 and signup upload 8/8 on a fresh disposable database.
- The Arabic catalog command now keys entries by `(msgctxt, msgid)`, preserves
  contextual translations, extracts `msgctxt` blocks, deletes the stale `.mo`
  before compiling, and passes `locale=["ar"]` to `compilemessages` (the
  string form iterated to junk locales). The `Offline`/`Completed` ambiguity
  is resolved by context: plain `Offline` is "حضوري", student navigation is
  "دون اتصال", progress `Completed` is "مكتمل". Catalog: 3607 entries, 0
  duplicates, 0 fuzzy/untranslated; a fresh post-fix extraction matches it
  exactly (0 missing, 0 extra).
- Protected course/lesson/quiz delete uses one `ProtectedDeleteMixin` for both
  Django paths (POST `form_valid` and DELETE) and returns the existing 409.
  `FormBase.form_valid` now writes the success message only after the operation
  succeeds, so a refused POST leaves no false toast; delete classes also carry
  the `delete` action label. `protected_academic_delete.py` exercises both
  methods and the message storage and passes 12/12 on a disposable
  `protected_delete` database.
- Lesson and quiz dashboards now return the existing 400 contract
  (`No active academic year is configured.`) when no year is active instead
  of raising `DoesNotExist` and returning 500.

Verification on the disposable PostgreSQL/Redis at leaf `0144`: 12 durable
smokes - Batch 1 34/34, 2 29/29, 3 23/23, 4 49/49, 5 14/14, 6 20/20,
7 24/24, 8 123/123, 9 21/21, 9-review 11/11, 10 36/36, 11 33/33 (417 checks).
Protected delete 12/12 on its own disposable database. Phase 8 direct upload
16/16 and signup upload 8/8 on a fresh disposable database. Review probes:
academic UI 29/29; UI controls 9/9; storage race 24/24; manifest order 67
assertions; business 35/36 where the only failure is the superseded
"source-level offering does not unblock" assertion - promotion now succeeds as
intended; cleanup recovery 1/1. `manage.py check` clean;
`makemigrations --check` no changes; 989-file encoding audit; 235/235
templates; Ruff F-checks; `msgfmt -c`; no fuzzy/untranslated or duplicate
msgids; the Django 5.1.4 target image passes `check` and
`makemigrations --check`; `git diff --check` has only line-ending warnings.
No new migration is required by these fixes; the release set stays `0135`-
`0144`.

Post-fix independent review verdicts:

- Storage/upload review: found the purge-only byte leak and the concurrent
  finalize "expired" race; both are fixed. Final recheck: no new defect;
  race probe 24/24, manifest-order probe 67 assertions, phase08 direct upload
  16/16.
- Auth/UI/academic review: found the false success toast on a refused
  protected POST; fixed. Final recheck: no new protected-delete defect;
  protected delete 12/12, role route matrix 123/123, UI probes 29/29 and 9/9,
  partial-failure probe 38/38, business probe 35/36 (one superseded assertion).
- Catalog/i18n review: found fuzzy approval, `.min.js` resurrection, escaped
  quote parsing and non-idempotent writes; all fixed. Final recheck: no new
  defect; fresh extraction matches exactly, two runs are byte-identical,
  3607 entries, 0 duplicates/fuzzy/untranslated, all 114 JavaScript strings
  resolve in Arabic, quoted/minified/fuzzy probes behave correctly.
- The final full suite remains 417 checks green; protected delete 12/12 and
  phase08 direct upload 16/16 on their disposable databases. No reviewer left
  a confirmed finding open.

Next safe step: release-window checks (apply `0135`-`0144`, rerun
`deploy/setup_env.sh`, `collectstatic`, blue/green deploy), then confirm the
media-gate drift check and one real student/lesson/quiz path. Live providers,
a real browser pass and production-scale `EXPLAIN` remain unverified.

## Whole fix plan complete (27 November 2026)

All 152 approved findings in `docs/current/FULL_APP_FIX_PLAN_2026-11-26.html`
are implemented across Batches 1-11, each smoke-verified and each carrying an
independent read-only review with applied review fixes. The four
declined findings (SEC-01, SEC-11, SEC-14, JOB-13) remain declined. No
migration was applied outside the disposable PostgreSQL at
`127.0.0.1:15435` (leaf `0144`).

Verification: 12 durable smokes on that disposable database - Batch 1 34/34,
2 29/29, 3 23/23, 4 49/49, 5 14/14, 6 20/20, 7 24/24, 8 123/123, 9 21/21,
9-review 11/11, 10 36/36, 11 33/33 (417 checks). `manage.py check` clean;
`makemigrations --check` no changes; 989-file encoding audit clean; Arabic
catalog compiles with no fuzzy/untranslated entries; 235 templates compile;
all six stylesheets parse with balanced braces; Ruff F-checks, Node syntax
checks and `git diff --check` clean. Nothing is staged, committed, pushed or
deployed.

Release window: apply migrations `0135`-`0144`, rerun `deploy/setup_env.sh`
(the per-service worker env files and `POSTGRES_PASSWORD` are required), run
`collectstatic`, deploy blue/green, then confirm the media-gate drift check
and one real student/lesson/quiz/notification path. Live provider calls, a
real browser pass and production-scale `EXPLAIN` remain unverified here.
The Part 1 role matrix is now enforced by one capability map
(`utils/decorators.py`) and checked by an HTTP route matrix for all five roles.
`management_system/management/commands/refresh_arabic_catalog.py` keeps the
JS, percent and `msgctxt` catalog entries on future refreshes. Both single-file
and m3u8 manifest renames copy, rewrite references and only then delete the old
object, so a reference failure never points at deleted bytes. `manage.py check`
and the Batch 8 route matrix also pass inside the Django 5.1.4 target image.
Known documentation drift: `docs/reference/MODULE_MAP.md` is generated and may
still list removed helpers; regenerate it when the reference docs are rebuilt.

## Batch 11 - maintainability (27 November 2026)

Status: 14 of 14 implemented, independently reviewed and smoke-verified.
Plan: `docs/current/FULL_APP_FIX_PLAN_2026-11-26.html`.

Review fixes (same unit): `iter_lesson_links` keeps the raw JSON index for the
lesson page and the mobile media payload, so a malformed entry earlier in the
list cannot shift later valid parts; content QA inspects the raw list and can
flag non-mapping entries again; the single-submission CSV uses the shared
filename sanitizer; the mobile course payload reports `management` for
admin/staff instead of `exceptional`; the now-unused `check_role_permission`
helper is deleted; the evaluation-export filename uses the one sanitizer; and a
calendar comment names the current header builder.

- MAINT-01: `utils.helpers.parse_lesson_links(raw)` is the one display-path
  reader of `Lesson.links`; it returns only mapping entries and never raises on
  an empty, non-list or malformed payload. The student lesson page (the
  unguarded `json.loads`), HLS segment parsing, progress part names, student
  data, content QA, Telegram lesson/notification links and the media read paths
  all use it. Cleanup and reference-rewrite paths keep their explicit
  fail-closed parsing because reading a bad row as "no links" there could
  delete or rewrite media that is still referenced.
- MAINT-02: one `_cancel_pending_deliveries` backs both lesson and quiz
  cancellation and now also skips queued `WebPushDelivery` rows, so
  unpublishing leaves no browser-push delivery queued forever.
- MAINT-03: `academic_access.offering_access_annotations` +
  `offering_access_kind` are the one access vocabulary
  (management/current/historical/targeted/exceptional) for the legacy courses
  page, the new learning shell and the student/mobile course payload. A
  completed enrollment in the active year is "historical" in every shell now;
  the legacy pill branch treats targeted like exceptional (unchanged visual).
- MAINT-05: `AdminPermissionView`, `render_dashboard` and the decorators never
  fetch the request user by username; they use `request.user`.
- MAINT-07: `quiz_grading.regrade_submission(grade, corrections)` owns the
  manual-correction write and the "sum of non-removed submission grades"
  total; `submission_user` keeps its locks/validation and calls it.
- MAINT-08: `media_processing.media_jobs_visible_to` filters with the same
  `job_is_visible_to` rule; the status list, jobs list and drawer lookup use
  the shared predicate.
- MAINT-09: `render_dashboard`'s docstring is the first statement and its
  duplicate management gate is gone (callers keep `capability_required`).
- MAINT-10: both context processors log their fallback with an event and still
  degrade to the empty result.
- MAINT-11: `calendar_grid.weekday_header_labels(firstweekday)` is the one
  header builder; admin uses Monday-first, the student shell Sunday-first with
  the same `firstweekday` as its grid, so labels cannot drift from columns.
- MAINT-12: `urls.py` imports the 154 view callables it routes explicitly
  instead of `from management_system.views import *`.
- MAINT-13: closed by the approved plan ("keep the four lint-edited migrations
  as they are"); no further rewrite.
- MAINT-14: `job_monitor.progress_percent`/`progress_label` replace the three
  copy-pasted percent rules and three label copies in the projections.
- MAINT-15: `utils.helpers.safe_download_filename` is the ASCII filename
  segment for CSV/XLSX/PDF exports and the PWA document name; the two private
  sanitizers (`csv_export`, `pwa_views`) are deleted.
- MAINT-16: the student quiz window labels use the canonical
  `utils.timezones.format_human_datetime`, matching the quiz index and
  notifications.

Verification: `load_tests/smoke/batch11_maintainability.py` 33/33 (source
contracts for every item plus runtime: parser edge cases and raw-index
alignment, Monday/Sunday header order, ASCII filename rules,
current/historical/targeted/management access kinds through real ORM
annotations, a legacy `/courses/` render showing the canonical `Historical`
label, the manual-correction total, and the mobile/web malformed-links
indexes). All earlier smokes green on the same disposable database
(Batch 1 34/34, 2 29/29, 3 23/23, 4 45/45, 5 14/14, 6 20/20, 7 24/24, 8 5/5,
9 21/21, 9-review 11/11, 10 35/35). `manage.py check` clean; no migration drift;
988-file encoding audit clean; 235 templates compile; `git diff --check`
clean. No migration.

Changed files: `academic_access.py`, `student_notifications.py`,
`calendar_grid.py`, `job_monitor.py`, `media_processing.py`, `quiz_grading.py`,
`context_processors.py`, `views.py`, `urls.py`, `pwa_views.py`,
`content_qa.py`, `evaluation_export.py`, `utils/decorators.py`,
`student_experience/{learning,lesson,quiz,calendar}.py`,
`utils/{helpers,csv_export,student_data}.py`, `utils/hls_parser.py`,
`utils/r2_references.py` (read path), `telegram_tasks.py`,
`telegram/notifications.py`, `grade_matrix.py`, `report_export.py`,
`templates/course_view.html`,
`templates/partials/calendar_month_grid.html`, `project_memory.md`, and the
smoke `load_tests/smoke/batch11_maintainability.py`.

Next safe step: release-window checks (apply migrations `0138`-`0144`, rerun
`deploy/setup_env.sh`, collectstatic, blue/green deploy) and live provider
verification; the whole fix plan is implemented.

## Batch 10 - dead code (27 November 2026)

Status: 19 of 19 implemented, independently reviewed and smoke-verified.
Plan: `docs/current/FULL_APP_FIX_PLAN_2026-11-26.html`.

Review fixes (same unit): the first catalog pass was reverted after the review
proved it had dropped 60 JavaScript `gettext` strings and six template labels
containing `%` (Django extracts those as `%%`); the catalog was rebuilt from the
HEAD set with a source-presence filter (4457 -> 3790 entries), every used
string verified at runtime in Arabic, and the doubled-`%%` labels mapped back to
their runtime single-`%` form. The CSS pass had been based on the deployed
image's older stylesheet, which predated the quiz hub; the 47-line quiz-hub
block (groups, rows, shortcuts and their two media queries) was restored from
HEAD, and a whole-HEAD live-selector audit now reports zero missing live rules
in all four stylesheets. The app-release validation branch again returns before
the upload check, and a page-two next quiz now carries its detail URL.

- DEAD-01: the Arabic catalog was rebuilt from the HEAD set and pruned with a
  source-presence filter over every template, script and Python module
  (4457 -> 3790 active msgids, 667 dead entries removed), 16 fuzzy/stale
  entries were translated, and `django.mo` was recompiled.
  `msgattrib --untranslated` and `--only-fuzzy` are empty; `msgfmt -c` passes;
  the JS and `%` labels resolve in Arabic at runtime. A future catalog refresh
  must extract the JavaScript strings and map Django's doubled `%%` template
  labels back to their single-`%` runtime form; a plain
  `makemessages -e html,py,js` drops both classes again.
- DEAD-02/03/04/05: 409 top-level rules were removed from the four app
  stylesheets after a reference scan over every template, script and Python
  module (and the local prototype, which stays intact). Selector lists were
  trimmed per selector, never per rule; a rule-by-rule check confirms every
  surviving rule has exactly its live selectors and identical declarations.
  `app_admin.css` 1763 -> 607 lines, `student_next.css` 1779 -> 1699 (the
  47-line quiz-hub block was restored after review), `app.css` 2223 -> 1825,
  `app_student.css` 2478 -> 2103. No dynamic class family (`--`/`__`) or
  prototype class was removed, and no live HEAD selector is missing from any
  of the four files.
- DEAD-06/07: the orphan `student_proposal.css` and `templates/index.html` were
  deleted (no Python, template, URL or asset reference).
- DEAD-09/10/11/12/13/14/15/16/17/18/19: removed the ignored
  `report_enrollments(course_offering_id)` parameter (and its call arguments),
  `login_required_with_permission`, `progress_merge.merge_ranges`,
  `helpers.format_file_size`, `storage_operations.get_file_metadata`,
  `QuizTypeForm`, `SESSION_APPLICANT_METADATA_KEY`,
  `purpose_limits_for_template`, the two dead media enqueue helpers, five dead
  limit/flag constants, both Telegram role tables and the two dead settings
  (`WEB_PUSH_MAX_ATTEMPTS`, `MEDIA_SUCCESSFUL_JOB_RETENTION_DAYS`) with their
  `.env.example`/Compose lines.
- DEAD-20: removed the dead command-palette `rerender()`, the unused
  `extra_head`/`page_class` blocks in the student shell (no child overrides
  them), six unused `Role`/`Course`/`PromotionFormula`/`Question` helpers, the
  unused `actor` parameter of `_pending_applications_queue`, the unused
  `quiz_types` parameter of the evaluation export schema, and one duplicate
  redirect in the app-release view.

Verification: `load_tests/smoke/batch10_dead.py` 35/35 (symbol and file
absence, stylesheet balance and dead-rule removal, Arabic typography retained,
catalog clean, templates compile). Batch 1-9 smokes all green on the same
disposable database (Batch 1 34/34, 2 29/29, 3 23/23, 4 45/45, 5 14/14,
6 20/20, 7 24/24, 8 5/5, 9 21/21 and the 11/11 Batch 9 review smoke).
`manage.py check` clean; no migration drift; 991-file encoding audit clean;
`node --check command_palette.js`; 235 templates compile; all six stylesheets
parse with zero errors; `git diff --check` clean. No migration.

Changed files: `management_system/views.py`, `portal_views.py`,
`admin_today.py`, `evaluation_export.py`, `models.py`, `forms.py`,
`utils/decorators.py`, `utils/helpers.py`, `utils/reports.py`,
`utils/progress_merge.py`, `utils/storage_operations.py`,
`direct_uploads.py`, `direct_upload_views.py`, `legacy_user_import.py`,
`web_push.py`, `media_gate.py`, `media_tasks.py`, `telegram/policy.py`,
`telegram/support.py`, `learning_platform/settings.py`, `.env.example`,
`compose.application.yml`, `static/js/command_palette.js`,
`static/css/app_admin.css`, `app.css`, `app_student.css`, `student_next.css`,
`templates/student_next/base.html`, the deleted `static/css/student_proposal.css`
and `templates/index.html`, Arabic catalog, and the smoke
`load_tests/smoke/batch10_dead.py`.

Next safe step: apply the independent review findings, then start Batch 11
(maintainability).

## Batch 4 - notifications, Telegram and background jobs (27 November 2026)

Status: 25 of 25 implemented, independently reviewed and smoke-verified.
Plan: `docs/current/FULL_APP_FIX_PLAN_2026-11-26.html`.

Review fixes (same unit, after two independent reviews): media recovery uses
the real `last_heartbeat_at`/`finished_at` columns (the model has no
`updated_at`); the attachment claim stamps its heartbeat so the beat cannot
double-claim it, and the retry gate reads it; the gallery retry imports its
lease; the audio stages share the media budget and the budget is a
`MEDIA_JOB_BUDGET_SECONDS` setting that derives the Celery annotations; the
publication recovery waits for every sibling file and the retry task returns
waiting; the web regrade callers no longer hold the Quiz row for the run; the
redelivery job counts and cancels `WebPushDelivery` rows, resend-all includes
subscriptions enabled later, and broadcast `UNKNOWN` counts as unconfirmed;
the Telegram claim respects `push_expires_at`; support deletion survives an
undecryptable bot token; the broadcast claim heartbeat is refreshed while
sending; abandoned webhook claims are closed after an hour and a recorded
delivery failure no longer spends retries.

Fixed:

- JOB-01: `recover_stale_gallery_jobs` requeues stale PROCESSING and lost
  QUEUED rows every 5 minutes; the retry view accepts a processing job past the
  1-hour lease.
- JOB-02: a single large video is validated, hashed in chunks and uploaded with
  `upload_file` from the temp file; it is no longer read into `raw` plus
  `BytesIO`.
- JOB-03: media recovery filters staleness/cooldown in SQL, so dispatched rows
  leave the window and rows past the first 100 are examined.
- JOB-04: `retry_media_attachment` is `acks_late`/`reject_on_worker_lost`; the
  claim and the admin retry gate accept a PENDING row whose
  `last_heartbeat_at` is older than the 300-second
  `ATTACHMENT_RETRY_LEASE_SECONDS`, the claim stamps a fresh heartbeat, and the
  media beat recovery re-enqueues a stranded attachment retry.
- JOB-05: the media beat recovery re-enqueues `publication_pending` automation
  jobs past the 60-second grace; a failed publication still moves to
  `publish_failed`, so the branch cannot loop forever.
- JOB-06: the web-push dispatcher takes a 30-minute cache lock and returns early
  when a run is in flight.
- JOB-07: one `MEDIA_JOB_BUDGET_SECONDS` (default 4 h, env-configurable)
  wall-clock budget covers every adaptive re-encode and every audio/video
  attempt; each FFmpeg timeout (including the audio intermediate and MP3) is
  capped by the remaining budget, the cancellation check raises at the
  deadline, and `CELERY_TASK_ANNOTATIONS` derives the task soft/hard limits
  from the same setting.
- JOB-08: a stale broadcast SENDING row becomes the new terminal `UNKNOWN`
  status instead of being requeued, so a lost SENT write cannot resend the
  message; `failed_count` reports it as unconfirmed and failed-only redelivery
  still reaches it. Migration `0143`.
- JOB-09: `rotate_token` catches `SoftTimeLimitExceeded`; a timeout after the
  provider push republishes the committed pair so the edge cannot stay on a
  rolled-back token pair.
- JOB-10: the reminder scheduler carries a 20-second elapsed budget into each
  quiz's student loop; idempotency keys make the next tick continue.
- JOB-11: quiz regrade commits per 100-question batch, locks only that batch's
  definition rows (never the Quiz row for the whole regrade), and updates the
  Grade totals in a final statement.
- JOB-12: the viewing-session cleanup chain stops after 20 slices, then waits
  for the daily beat.
- JOB-14: due scheduled announcements use the same recovery grace as the
  immediate branch.
- NOT-01: Telegram materialization requires `push_expires_at > now` and a
  7-day maximum age, so a newly linked account gets no historical backlog.
- NOT-02: the webhook enqueues any unprocessed row (including a duplicate
  retry) and a 60-second beat task recovers rows committed without a worker.
- NOT-03: failed-only redelivery plans `WebPushDelivery` rows only for
  subscriptions whose root delivery failed (resend-all plans all eligible
  subscriptions), queued web deliveries block a duplicate, and the generic
  web-push materializer excludes manual redelivery copies.
- NOT-04: a broadcast recipient retry counts the delivery rows already written
  (text first, then each attachment) and resumes after them, so an attachment
  failure no longer resends the text or a delivered attachment.
- NOT-05: an inactive bot pauses before claiming, so delivery attempts are not
  consumed and rows stay queued.
- NOT-06: support-message deletion groups copies by the `TelegramMessage`
  sending bot and deletes with each bot; the active bot is only the legacy
  fallback for rows without a recorded config.
- NOT-07: the in-app support chat has a per-account 20/minute send limit and
  coalesces Telegram admin digests above 3/minute; the limiter fails open on a
  cache outage so support stays reachable.
- NOT-08: processed webhook payloads are scrubbed and rows older than 30 days
  are purged by a daily task.
- NOT-09: browser push TTL follows `push_expires_at` (capped at 24 hours).
- NOT-10: already correct - materialization and claim both bound by
  `subscription.enabled_at`; verified, no change.
- NOT-11: web-push scan and claim require an active application status.
- NOT-12: a new-shell notification toast submits the existing open form so the
  item is marked read.

Verification: `load_tests/smoke/batch4_jobs.py` 45/45 (gallery recovery and
streaming, a real media-recovery run and Telegram-claim query against the
disposable database, media SQL/heartbeat recovery, attachment/publication
recovery, media wall-clock budget and settings annotations, broadcast UNKNOWN
and lease refresh, gate timeout reconcile, reminder budget, per-batch regrade,
Telegram backlog/webhook recovery and abandoned-claim close, inactive-bot
pause, Telegram expiry bound, web-push single-flight/TTL/application-status/
enabled_at bounds/manual-copy exclusion and redelivery accounting, broadcast
resume, per-bot deletion guard, cleanup chain bound, announcement grace, toast
form submit, payload scrub/purge, and a real cache limiter run). Batch 1 smoke
34/34, Batch 2 29/29, Batch 3 23/23 on the same disposable database.
`manage.py check` clean; no migration drift; 981-file encoding audit clean;
Node syntax check clean. Migration `0143_broadcast_recipient_unknown` applied
to the disposable PostgreSQL (leaf 0143; not applied outside it).

Changed files: `gallery_tasks.py`, `gallery_views.py`, `media_tasks.py`,
`media_processing.py`, `media_gate.py`, `telegram/notifications.py`,
`telegram/broadcasts.py`, `telegram_views.py`, `telegram_tasks.py`,
`web_push.py`, `web_push_tasks.py`, `notification_redelivery.py`,
`support_chat.py`, `support_chat_views.py`, `attendance_tasks.py`,
`announcements.py`, `quiz_grading.py`, `quiz_reminders.py`, `models.py`,
`views.py`, `migrations/0143_broadcast_recipient_unknown.py`,
`student_next/notification_center.js`, Arabic catalog, `learning_platform/settings.py`,
`.env.example`, and the smoke `load_tests/smoke/batch4_jobs.py`.

Next safe step: start Batch 5 (API contracts).

## Batch 9 - page contracts (27 November 2026)

Status: 11 of 11 implemented, independently reviewed and smoke-verified.
Plan: `docs/current/FULL_APP_FIX_PLAN_2026-11-26.html`.

Review fixes (same unit, after the independent review):

- PAGE-06: lesson Previous/Next and "Lesson N of M" now come from the full
  ordered outline (`created_date`, `pk`) with bounded `LIMIT 1`/`COUNT`
  queries, so lessons past the first 20 keep both neighbours and their
  position. The lesson-wide next quiz walks the remaining quiz pages instead
  of reading page 1 only, and each paged row carries its detail URL. The
  duplicated hero-progress guard was removed.
- PAGE-08: the selected calendar scope uses the same per-language
  `name_ar`/`name_en`/ordering fallback as the scope options.
- PAGE-10: failed academic-year drafts store every value with `getlist` and
  are rebuilt as a `QueryDict`, so a multi-level year is not silently reduced
  to one level on the next save. The edit draft is popped once at page build
  and the year list opens on the page holding that year, so the failed values
  render once instead of reappearing later as current data.
- PAGE-07: the legacy calendar scope form posts an absolute `YYYY-M` month, so
  switching scope no longer jumps to the same month of a different year.
- PAGE-10: the app-release validation branch returns before the upload check,
  so an empty version name can no longer publish a release.

- PAGE-01: the shared filter bar carries the active publication-status tab as a
  hidden field, so a search stays inside the selected tab.
- PAGE-02: academic setup ignores non-numeric/oversized `scope` and
  `academic_year` values and validates the copy redirect target.
- PAGE-03: the promotion Students chip counts the normal full-year roster, the
  same population the preview and attendance matrix use.
- PAGE-04: the attendance Scanned KPI uses the exact capped meeting pairs plus
  the selected source/action filters.
- PAGE-05: Continue orders by the newest `LectureWatchSession.last_active_at`
  instead of the newest progress row id.
- PAGE-06: the course outline pages lessons and quizzes 20 at a time with
  visible pagers, and never claims completion while another page exists.
- PAGE-07: the legacy calendar uses `enrollment_scope`; `scope` now means the
  AcademicYearLevel in both shells.
- PAGE-08: the new calendar uses the level `display_name` fallback.
- PAGE-09: the calendar description no longer promises deadlines it does not
  render.
- PAGE-10: failed app-release, academic-year create/edit and attendance-policy
  forms keep the submitted values through a one-use session draft.
- PAGE-11: the HTMX course filter context carries
  `is_management_student_view`, so admins do not see the student-only link.

Verification: `load_tests/smoke/batch9_pages.py` 21/21 (all changed templates
compile, the new labels resolve, and every contract is asserted) and the
rollback-only runtime smoke `load_tests/smoke/batch9_review.py` 11/11 (25-lesson
navigation at lessons 2/20/25, the calendar label fallback, the two-level year
create draft, a failed edit landing on its own page and never resurfacing, and
the absolute legacy month). Batch 1-8 smokes green on the same disposable
database. `manage.py check` clean; no migration drift; 986-file encoding audit
clean. No migration.

Changed files: `views.py`, `portal_views.py`, `student_experience/course.py`,
`student_experience/lesson.py`, `utils/student_data.py`,
`templates/partials/components/aw_filter_bar.html`,
`templates/partials/promotion_evaluation_content.html`,
`templates/partials/app_release_form_fields.html`,
`templates/partials/quiz_form_content.html`,
`templates/student_next/partials/course_workspace.html`,
`templates/student_calendar.html`,
`templates/student_next/calendar.html`, `static/css/student_next.css`, Arabic
catalog, and the smokes `load_tests/smoke/batch9_pages.py` and
`load_tests/smoke/batch9_review.py`.

Next safe step: Batch 10 (dead code); completed above.

## Batch 8 - roles and permissions (27 November 2026)

Status: 1 of 1 implemented, independently reviewed and smoke-verified. Plan:
`docs/current/FULL_APP_FIX_PLAN_2026-11-26.html`.

Review fixes (same unit): the last private admin-string gate (Telegram
self-unlink) and the user-edit admin-field restriction use `is_admin`; an
announcement whose creator is no longer an active admin is cancelled before
the population fan-out (matching broadcasts/redelivery) instead of sending.

- MAINT-04: every private `role.role == "admin"` gate now calls the one
  canonical `is_admin` (active + authenticated + admin) or
  `can_manage_academic_setup`: announcements, Telegram broadcasts, support
  deletion, notification withdrawal/redelivery, promotion formulas and saves,
  enrollment state, academic copy, the Telegram unlink control, and media-job
  visibility. Each module keeps its own exception type. Teacher stays removed
  and existing Staff accounts stay Staff.
- Enforced matrix (implemented in this unit after the role review): one
  capability map in `utils/decorators.py` drives views, navigation and durable
  jobs. Admin: Today, Students, Applications, Courses, Lessons, Quizzes,
  Attendance, Calendar, Gallery, Announcements/Telegram, Users and roles;
  Academic setup write; Reports/Promotion/Payments; no Media/R2, Background
  jobs, App releases or Audit. Staff: Today, Students, Applications, Courses,
  Lessons, Quizzes, Attendance (scan and correct), Calendar (including
  holidays), Gallery, Announcements/Telegram; read-only Academic setup,
  Courses and Lessons; no grading, Reports/Promotion/Payments, Users/roles,
  Media/R2, Background jobs or App releases. Moderator: Attendance scanning
  and read-only Academic setup, Courses, Lessons and Calendar. Student: own
  active-enrollment scope. Media/R2, Background jobs and App releases/settings
  are Super Admin-only. Existing Staff accounts stay Staff; Teacher stays
  removed.
- Application/Students split: Staff may decide applications and edit student
  records, but user creation, roles, account security and contact PII
  (phone/confessor/church) stay Admin-only; the edit form removes those fields
  for Staff. A role change plus an application-status change in one save is
  refused with a clear message instead of hitting the student-only guard.

Verification: `load_tests/smoke/batch8_roles.py` 115/115 (capability matrix for
Admin/Staff/Moderator/Super Admin, module gates, a real HTTP route matrix over
18 routes for five roles, media-job visibility, the Telegram unlink and
user-form gates, and an announcement from a deactivated admin cancelled without
fan-out). Batch 1 34/34, Batch 2 29/29, Batch 3 23/23, Batch 4 45/45,
Batch 5 14/14, Batch 6 20/20, Batch 7 24/24. The same route matrix and
`manage.py check`/`makemigrations --check` pass inside the Django 5.1.4 target
image against the disposable database.

Changed files: `announcements.py`, `telegram_views.py`, `views.py`,
`academic_enrollment.py`, `academic_formula.py`,
`academic_evaluation.py`, `telegram/broadcasts.py`,
`telegram/support.py`, `notification_withdrawal.py`,
`notification_redelivery.py`, `academic_copy.py`, `media_processing.py`,
`views.py`, and the smoke `load_tests/smoke/batch8_roles.py`.

Next safe step: start Batch 9 (page contracts).

## Batch 7 - UI, localization and accessibility (27 November 2026)

Status: 12 of 12 implemented, independently reviewed and smoke-verified.
Plan: `docs/current/FULL_APP_FIX_PLAN_2026-11-26.html`.

Review fixes (same unit): page-region focus is skipped for input/change/keyup
swaps so live filters keep the caret; Escape returns focus to the column-picker
trigger; sortable headers are real `<button>` elements inside a plain `<th>`,
so `aria-sort` is exposed on a columnheader (the keydown handler is gone); the
quiz-import preview also prefixes the `answer_<n>` id family; the import
summary renders "No limit" for a zero duration.

- UI-01: both exam shells branch on the attempt duration; duration 0 renders a
  no-limit sentence instead of "0 minutes".
- UI-02: sortable headers carry `aria-sort` (ascending/descending/none) and a
  delegated Enter/Space handler triggers the HTMX sort, so they work without a
  mouse.
- UI-03: the drawer focus trap queries the whole drawer, so the close button is
  reachable and Shift+Tab wraps inside the dialog.
- UI-04: the quiz-import preview prefixes every question id/`for` with
  `preview-`, so it cannot duplicate the editor inputs; a normal editor render
  keeps unprefixed ids.
- UI-05: the legacy matching select has an accessible name that includes the
  left-hand item.
- UI-06: both matching review tables have visually hidden column headers.
- UI-07: the column picker is a labelled `group` instead of a `menu`, and focus
  moves to its first checkbox.
- UI-08: Student 360 uses the notification type's display label and picks the
  title by the page language.
- UI-09: "Page not found." was added to the Arabic catalog and compiled.
- UI-10: offline-library save errors use the existing translated `T` table for
  both languages.
- UI-11: the lesson media-type select and the promotion scope field have
  accessible names.
- UI-12: `#page-region` is programmatically focusable and focused after a page
  swap (not table/filter swaps), with no distracting outline.

Verification: `load_tests/smoke/batch7_ui.py` 24/24 (all ten changed templates
compile, the new Arabic labels resolve, and every markup/JS contract is
asserted). Batch 1 34/34, Batch 2 29/29, Batch 3 23/23, Batch 4 45/45, Batch 5
14/14, Batch 6 16/16. `manage.py check` clean; no migration drift; 984-file
encoding audit clean; `node --check` on the changed scripts.

Changed files: `templates/display_quiz.html`, `student_next/quiz.html`,
`partials/table_and_pagination.html`, `partials/quiz_import_result.html`,
`questions_rendering.html`, `partials/student_overview_content.html`,
`partials/lesson_editor_content.html`,
`partials/promotion_evaluation_content.html`, `partials/page_region.html`,
`admin_panel.html`, `static/js/admin_shell.js`,
`static/pwa/offline-library.js`, `static/css/admin_workspace.css`, Arabic
catalog, and the smoke `load_tests/smoke/batch7_ui.py`.

Next safe step: apply the independent review findings, then start Batch 8
(roles).

## Batch 6 - performance (27 November 2026)

Status: 13 of 13 implemented, independently reviewed and smoke-verified.
Plan: `docs/current/FULL_APP_FIX_PLAN_2026-11-26.html`.

Review fixes (same unit): the 90-day jobs window is injected only when neither
`since` nor `until` is supplied (an until-only filter and a cleared field now
work); attendance keeps the newest 60 meetings and a future academic year opens
on its first 90 days; the legacy course header counts the full section instead
of the page; the notification page cache keys the clamped page number; the
unused Telegram message-count query is removed and the row shows the sorted
`last_message_at`; the matrix export reports the row count it actually writes.

- PERF-02: the quiz dashboard counts submissions and active questions with two
  independent `Coalesce(Subquery(...), 0)` counts instead of joining both child
  relations before a `COUNT(DISTINCT)`.
- PERF-03: the grouped notification-history page cache stores the evaluated page
  rows for 60 seconds per filter/page/language (approved alternative); the
  paginator still reports the true group count, so page 2+ and filters work.
- PERF-04: `Submission` gained the partial `submission_ungraded_idx` on
  `is_graded=False` (migration `0144`).
- PERF-05: attendance opens on the last 90 days (clamped to the academic year)
  and caps the matrix at 60 meetings, with a translated "showing X of Y" hint;
  the record scope still uses the exact capped meeting pairs.
- PERF-06: the Telegram inbox orders by the indexed `last_message_at` and
  computes `message_count` for the page's conversations in one grouped query
  instead of aggregating every message before sorting.
- PERF-07: background jobs and notification history default to a 90-day
  `since` window; an explicit date (including a cleared field) still wins.
- PERF-08: the combined report caches the published lesson/part denominator for
  300 seconds and replaces the 350-branch OR with one `lesson_id__in` +
  `part_id__in` superset query, pairing exact parts in Python.
- PERF-09: the grades-matrix XLSX is now a durable `GRADES_MATRIX_EXPORT` job
  on the admin queue with a private artifact and the existing status/download
  include; the view is POST-only and the page submits a CSRF form.
- PERF-10: the payments matrix counts are cached for 60 seconds per scope and
  normalized search.
- PERF-11: the levels dashboard uses four independent Subquery counts instead
  of multiplying year links, offerings, courses and enrollments.
- PERF-12: `TelegramMessage.text` gained a normalized trigram GIN index
  (`tg_message_text_trgm_idx`, migration `0144`) and the inbox search uses the
  canonical `normalized_contains` lookup.
- PERF-13: the legacy My-courses page paginates 20 offerings before building
  course progress, with a Bootstrap pager.
- PERF-14: the redelivery attempt list is capped at 12 rows with a documented
  `shortcut:` (approved alternative; each row still carries the per-recipient
  annotations).

Verification: `load_tests/smoke/batch6_performance.py` 20/20 (the three new
indexes exist in PostgreSQL, the query shapes, the report cache helper run, the
matrix conflict key normalization, the templates, the date-window edge cases
and the documented cap). Batch 1 34/34, Batch 2 29/29, Batch 3 23/23, Batch 4
45/45, Batch 5 14/14. `manage.py check` clean; no migration drift; 984-file
encoding audit clean; Arabic catalog compiled with the new labels. Migration
`0144_batch6_performance` applied to the disposable PostgreSQL; the trigram
index is created with the same `lms_arabic_search_normalize` expression as the
existing search indexes.

Changed files: `views.py`, `telegram_views.py`, `job_monitor_views.py`,
`progress_activity.py`, `grade_matrix.py`, `admin_operations.py`,
`admin_operation_tasks.py`, `attendance_matrix.py`, `models.py`,
`utils/decorators.py` (Batch 5 review), `templates/course_view.html`,
`templates/partials/attendance_management_content.html`,
`templates/partials/grade_matrix_content.html`, Arabic catalog,
`migrations/0144_batch6_performance.py`, and the smoke
`load_tests/smoke/batch6_performance.py`.

Next safe step: apply the independent review findings, then start Batch 7
(UI, localization and accessibility).

## Batch 5 - API and page contracts (27 November 2026)

Status: 5 of 5 closed and independently reviewed. Plan:
`docs/current/FULL_APP_FIX_PLAN_2026-11-26.html`.

Review fixes (same unit): `Coalesce` is imported from
`django.db.models.functions` (the first import made the app unimportable);
`is_api_path` is one shared test used by `api_login_required` and the JSON error
handler, so `/ar/api/...` also receives JSON; `start_viewing_session` and
`media_gate_refresh` use the API login gate; create-folder normalizes the
trailing slash once and validates/creates the same key.

- API-04: offline-library validation loads the accessible offerings and the
  published lessons in two `IN` queries instead of two SELECTs per saved item;
  the 100-item cap, de-duplication and `lesson_is_available` check stay.
- API-05: `utils.decorators.api_login_required` answers an unauthenticated API
  path with `401 {"error": {"code": "authentication_required", ...}}` and keeps
  the login redirect for browser pages; `capability_required` uses it, so the
  R2 list and admin-operation status pollers no longer follow an HTML login
  redirect.
- API-06: already correct in the current tree - `is_scope_graduate` returns
  True for management and `gallery_has_access` is the one predicate used by the
  album list, detail and mobile paths; no change.
- API-08: gallery job status and retry resolve through
  `_gallery_job_for_actor` (the actor's graduation scopes for management,
  otherwise the creator) and return 404 for an out-of-scope or foreign job.
- API-09: R2 create-folder requires
  `R2Manager._is_safe_object_key(folder_path.rstrip("/"))` before
  `guarded_storage_write`, so unsafe markers cannot be created.

Verification: `load_tests/smoke/batch5_api.py` 14/14 (JSON 401 for both API
paths, the localized API envelope, the media endpoint gates, the browser
redirect, the gallery access predicate, scoped/foreign gallery jobs, the
safe-key rule, and one bulk offering + one bulk lesson query for 100 offline
items). Batch 1 34/34, Batch 2 29/29, Batch 3 23/23, Batch 4 45/45 on the same
disposable database. `manage.py check` clean; no migration drift; 981-file
encoding audit clean. No migration was added.

Known limit: `gallery_item_delete` is routed under `/api/gallery/...` but
redirects; an anonymous post now gets the JSON 401 instead of a login redirect.
It is the only redirect-shaped API route and is management-only, so this is
accepted.

Changed files: `pwa_views.py`, `utils/decorators.py`, `error_views.py`,
`gallery_views.py`, `views.py`, and the smoke `load_tests/smoke/batch5_api.py`.

Next safe step: start Batch 6 (performance).

## Batch 3 - academic and data integrity (27 November 2026)

Status: 25 of 25 implemented; independent review applied. Plan:
`docs/current/FULL_APP_FIX_PLAN_2026-11-26.html`.

Review fixes (same unit): the payable target now includes both the prior level
(repeat) and the next level (promotion); bulk acceptance uses the canonical
scope setter per user; the CSV report validates its scope and offering like the
HTML/XLSX paths; the intake duplicate rule applies only to upload-family keys so
the manual edit form still corrects records; the overall formula threshold uses
the quantized score; the folder-rename reference flag is persisted in the job
cursor so a resumed attempt cannot roll back after a rewrite; bulk application
locking selects `role` with the user; the unused chunk course-result query and
the duplicate UNEVALUABLE check were removed; historical promotion refuses an
active-year source; the aggregate course list renders `final_status`; withdrawal
computes the upper pk before the pending count; APK delete refuses to drop the
row when storage is not configured.

- BUS-01: the payable scope now derives from the highest prior-year normal
  level whether that enrollment is still ACTIVE (year just activated) or
  COMPLETED; completed scopes are excluded. The promotion destination is
  offered again.
- BUS-02: Applications list, tab counts, bulk selection, expected-status map
  and both single/bulk status writers are constrained to `role=student`; a
  non-student target is rejected. Activation no longer rewrites an arbitrary
  account's role.
- BUS-03/BUS-16/BUS-17: the aggregate failed/unevaluable counts use
  `final_status` (overrides now affect the aggregate), an UNEVALUABLE aggregate
  is refused before promotion, and pass/fail uses the same quantized percent
  shown in the UI.
- BUS-04: each student's promotion rechecks formula completeness after the
  transition lock and reloads the locked course results instead of trusting
  stale chunk facts.
- BUS-05: activation uses `set_user_normal_enrollment_scope` (deactivates
  siblings) and a COMPLETED enrollment cannot be reopened.
- BUS-06: source/action filters are display-only; grading, totals and score use
  the complete entrance/exit pair.
- BUS-07: a custom `download_id` is accepted when it passes the canonical
  downloadable-audio validation (folder and extension), not only when it equals
  the manifest sibling.
- BUS-08/BUS-10: report scope/offering ids and progress offering/lesson ids are
  validated; bad report pairs return 400 instead of mixing scopes or raising.
- BUS-09: a lesson rename no longer bumps the publication version or
  re-announces; offering/opening changes and publication transitions still do.
- BUS-12 was already labeled "Progress in this view"; no change needed.
- BUS-13: quiz question totals exclude archived (`removed_at`) questions.
- BUS-14: archived-year online attendance windows end at the academic year's
  `ends_on`, not at now.
- BUS-15: single-result promotion locks only its own row
  (`select_for_update(of=("self",))`).
- DATA-02: historical intake rejects the active academic year as a
  previous-studies source and refuses to complete an ACTIVE enrollment.
- DATA-03: last-level exceptional materialization dedupes
  (student, offering) keys before bulk_create.
- DATA-04: a second row for the same student and source scope in the same
  intake file is rejected instead of silently overwriting.
- DATA-05: message withdrawal freezes `upper_pk` at confirmation, so later
  redelivery/publication rows are not withdrawn.
- DATA-06: resending a closed exam keeps a valid future push expiry and
  withdraws push for the copy; the inbox copy remains.
- DATA-07: folder rename rewrites record references after verification and
  before deleting originals; a later delete failure leaves extra old files but
  never broken links. It does not roll back after the rewrite.
- DATA-08: APK deletion removes the object first and keeps the row on failure;
  the last release's object is removed too, while a shared key is preserved.
- DATA-09: intake row handling catches `Enrollment.DoesNotExist` and
  `IntegrityError` and finishes PARTIAL with row errors.
- DATA-10: migration 0035's reverse clears the FK fields but keeps Level rows,
  so admin-entered names are not deleted.

Verification: `load_tests/smoke/batch3_academic.py` 23/23 (payment destination,
application role guard, attendance full-pair score with a filtered display,
report 400s, progress invalid parameter, plus source assertions for promotion,
intake, storage order, redelivery, download keys, lesson rename, quiz counts,
archived windows and migration 0035). Batch 1 smoke 34/34 and Batch 2 smoke
29/29 still pass on the same disposable database. `manage.py check`, no
migration drift, `compileall`, and the 978-file encoding audit are green.

Changed files: `management_system/payments.py`,
`academic_enrollment.py`, `academic_evaluation.py`, `attendance_matrix.py`,
`historical_intake.py`, `views.py`, `media_delivery.py`,
`notification_withdrawal.py`, `notification_views.py`,
`notification_redelivery.py`, `storage_jobs.py`, `portal_views.py`,
`utils/reports.py`, `migrations/0035_backfill_levels.py`, and the durable smoke
`load_tests/smoke/batch3_academic.py`.

Known limits: the file-rename job (not the cited folder-rename finding) still
deletes the old object inside the manager before rewriting references; a DB
failure there leaves stale links and only a warning. `UserUpdateForm` saving a
role change and an application-status change in one request can still hit the
student-only status guard after the role changed; split the save or handle it in
the Batch 8 role work. The promotion, storage-rename, redelivery and APK paths
are source-asserted rather than exercised end to end; no live provider or
blue/green deploy was run. The disposable PostgreSQL 18 and Redis containers are
still up on 127.0.0.1:15435/16379 for the next batch.

Next safe step: Batch 4 (notifications, Telegram and background jobs, 25
findings).

## Batch 2 - security and credentials (26 November 2026)

Status: 9 of 9 closed. Plan:
`docs/current/FULL_APP_FIX_PLAN_2026-11-26.html`.

- RUN-13 (Batch 1) is fully closed. `deploy/setup_env.sh` writes four
  per-service files (`.env.celery`, `.env.beat`, `.env.media`, `.env.admin`)
  from the full `.env` using a deny-list, so a newly added key lands in every
  worker until classified. Media, admin and beat lose the VAPID pair and
  `WEB_PUSH_ENABLED`, the Expo token, the Cloudflare token, SMTP credentials
  and the automation key; beat also loses R2 credentials. Compose attaches the
  matching file to each worker and keeps the full `.env` for the web slots.
  `.dockerignore` now excludes `.env.*`, the deploy refuses to start without
  the four files, and `setup_infrastructure.sh` gives the same clear rerun
  message.
- SEC-02 closed: `SignupForm.clean()` and `SignupDetailsForm.clean_password`
  call Django's configured `validate_password`, so self-service signup and
  profile changes reject short/common/numeric/similar passwords. Admin paths
  keep the approved "any length" rule. `password_tools.js` adds a generator
  (letters+digits or letters+digits+symbols) to password fields in the signup
  and profile forms, never the login form; loaded by all three shells.
- SEC-04 closed: User gained `failed_login_count` and `locked_until`
  (migration `0142`). Five failures lock the account for 30 minutes; the login
  form refuses a locked account before authentication, a successful login
  clears the counters, and an admin unlock button on the user page clears the
  lock (POST `user-unlock`, logged with the actor). The student gets an in-app
  "Account locked" notice with a Request unlock action (Telegram deep link
  when a bot is configured, otherwise support) and a Telegram message in the
  linked bot conversation. The Telegram send is a new autodiscovered task,
  `management_system.tasks.send_account_lock_alert`.
- SEC-06 closed: Nginx caps every request body at 30 MB instead of 2 GiB
  (direct uploads still go straight to R2), and signup has a per-IP cache
  throttle of 10/hour that fails open so registration survives a Redis outage.
- SEC-07 closed: anonymous direct-upload capabilities now count per session
  (8) and per IP (30/hour); the cap is checked before any capability is minted,
  the anonymous path fails closed when the cache is unavailable, and the
  hourly sweep purges terminal rows older than 7 days in bounded batches.
- SEC-08 closed: one shared `public_https_endpoint()` resolves the hostname at
  registration and again before each push send, rejecting private, loopback,
  link-local, multicast, reserved and unspecified addresses. A transient
  resolution failure retries the delivery instead of disabling the
  subscription.
- SEC-09 closed by the approved decision: Staff keeps holiday editing, and the
  final role matrix records it; no code change.
- SEC-10 closed: `user_profile` exposes `can_view_contact_pii` only to an
  admin. Staff no longer sees phone, confessor name/phone or church on the
  page, and the Students search scope no longer matches phone or identity
  number for non-admins (`user_scope.include_contact`).
- SEC-12 closed: `palette_results` takes the actor and applies the same
  creator scope as the media page; no actor returns no media results.
- SEC-13 closed: `start_viewing_session` is POST-only and
  `progressTracker.js` sends the CSRF token; the Phase 7 contract smoke now
  issues a POST.

Verification: `load_tests/smoke/batch2_security.py` 29/29 (weak signup/profile
passwords rejected, strong accepted; staff PII hidden and admin visible; staff
contact search disabled; palette media scoping; GET 405 and CSRF 403; 30 MB
cap; IP counter and fail-closed upload path; expired-row purge; DNS rejection;
generator wiring; five failures lock, locked login refused, admin unlock,
login restored; lock notice created). Batch 1 smoke still 34/34; the Phase 7
contract smoke passes; `nginx -t` passes with the 30 MB cap; `manage.py check`,
no migration drift (0142 is the leaf), `compileall`, both JS syntax checks,
both deploy scripts, and the 978-file encoding audit are green.

Known limits: the Telegram lock message was not sent live (no bot token in the
test environment); the password generator was syntax-checked, not clicked in a
browser; the lock expires after 30 minutes even without an admin, which is a
deliberate availability safety valve; an in-flight push with a transient DNS
failure retries under the delivery backoff.

Next safe step: Batch 3 (academic correctness and data integrity, 25 findings).
New untracked files: `management_system/login_lockout.py`,
`management_system/utils/network.py`,
`management_system/static/js/password_tools.js`,
`management_system/static/css/password_tools.css`,
`management_system/migrations/0142_user_failed_login_count_user_locked_until.py`,
`load_tests/smoke/batch2_security.py`.

## Batch 1 - release blockers and deploy safety (26 November 2026)

Requested: start fixing every approved Part 1 (role model) and Part 2 (152
findings) item, with subagent review and a timed checkpoint. Started
18:39:52; Batch 1 first green run 18:57. Plan:
`docs/current/FULL_APP_FIX_PLAN_2026-11-26.html`.

Batch 1 status: 17 of 18 findings closed; RUN-13 is partial by the approved
decision ("split env per service after the key map is approved"); RUN-04/05/15
are implemented but only source-verified because no blue/green deploy was run.

Closed:

- RUN-01: the Docker build now passes `DJANGO_ALLOWED_HOSTS=build.invalid`
  beside the build secret. The image built successfully from the current tree.
- RUN-02: unprefixed `/healthz/` route; both Compose web healthchecks and the
  deploy smoke target it. The deploy smoke default now uses
  `DJANGO_SITE_DOMAIN` so TLS and Host both match the certificate.
- RUN-03: `/healthz/` runs `SELECT 1` plus a cache round-trip and returns 503
  with a detail-free body on failure. Verified 200 normally and 503 with Redis
  pointed at a dead port.
- RUN-04: the deploy takes `pg_dump -Fc` before `migrate`, refuses an empty or
  unreadable archive, and stores it under `runtime/backups/`. The dump and
  `pg_restore -l` command shape was verified on the disposable PostgreSQL
  (463 KB archive).
- RUN-05: the deploy captures the four worker image IDs before the build and
  retags/recreates them on every post-start failure path. Not exercised in a
  live deploy.
- RUN-06: both web healthchecks use `start_interval: 5s`; the deploy loop
  reports the real interval. Compose config resolves.
- RUN-07: `warn()` is defined in `deploy/setup_infrastructure.sh`.
- RUN-08: `management_system/cache.py` adds `SafeRedisCache`; a Redis outage
  returns a miss/no-op instead of raising. `IGNORE_EXCEPTIONS` was rejected
  because it is a django-redis option, not a Django `RedisCache` option (it
  crashed the connection pool in the first run). Passkey and signed-URL
  callers still fail closed on a missing entry.
- RUN-09: `CELERY_BROKER_TRANSPORT_OPTIONS["visibility_timeout"]` is
  `MEDIA_JOB_TIMEOUT_SECONDS + 1800` (9000 s).
- RUN-10: the static map carries the full Cache-Control policy, `expires 7d`
  is gone, and HSTS is repeated inside the location. `nginx -t` passes.
- RUN-11: the deploy preflight requires `DJANGO_TRUST_X_FORWARDED_PROTO=true`.
- RUN-12: `setup_env.sh` prompts and writes the SMTP settings. Settings default
  to the console backend only with DEBUG; production defaults to SMTP and an
  explicit console backend raises `ImproperlyConfigured` (verified). The
  default From address follows `DJANGO_SITE_DOMAIN`.
- RUN-14: the Dockerfile builds wheels in a builder stage, runtime keeps only
  `libpq5`, and the final image runs as uid/gid 10001. Verified in the built
  image: `id` is 10001, `collectstatic` path is writable, `gcc` absent, ffmpeg
  present in the media target. The deploy repairs static and media volume
  ownership before collectstatic.
- RUN-15: the deploy requires the default Celery worker to answer
  `active_queues()` for the `celery` queue, and beat to have a zero restart
  count plus a live broker connection.
- RUN-16: the port-80 redirect uses the fixed canonical host
  `bibleinstitute-eg.org` via `$server_name`; `$host` is never reflected.
- PERF-01: a level or offering view now reports SQL totals
  (records/students/completed) and lists no raw rows; rows are listed only
  after narrowing to a lesson or a student, ordered by the
  `(student_id, lesson_id, part_id)` fact keys. On a 10,003-row fixture the
  old joined-name sort read 20,151 buffers and took 10.0 ms; the fact-key
  sort read 151 buffers and took 2.7 ms, and the level view now runs no row
  sort at all.
- DATA-01: the Students row action and bulk action deactivate and keep every
  academic record; the actor is never deactivated. Application delete
  deactivates an account that owns history and still deletes a never-used
  applicant. A superuser gets a JSON archive and can erase only after typing
  the exact username within 10 minutes; a wrong username does not consume the
  archive marker, and a protected history row returns a message instead of a
  500. Verified with 26/26 smoke checks.

Changed files: `Dockerfile`, `compose.application.yml`,
`compose.infrastructure.yml`, `nginx/default.conf`, `deploy/setup_env.sh`,
`deploy/setup_infrastructure.sh`, `deploy/blue_green_deploy.sh`,
`learning_platform/settings.py`, `learning_platform/urls.py`,
`management_system/views.py`, `management_system/admin_tables.py`,
`management_system/urls.py`, `management_system/account_deletion.py` (new),
`management_system/cache.py` (new),
`management_system/templates/partials/user_detail_content.html`,
`management_system/templates/partials/tables/user_rows.html`,
`management_system/templates/partials/table_and_pagination.html`,
`management_system/templates/partials/progress_dashboard_content.html`,
`management_system/static/js/alpine/components/tableManager.js`,
`locale/ar/LC_MESSAGES/django.po`/`.mo`, and the durable smoke
`load_tests/smoke/batch1_accounts_health.py` (new). No model or migration
change.

Verification (disposable PostgreSQL 18 `lms-batch1-pg` on 127.0.0.1:15435,
Redis 7.4 `lms-batch1-redis`, full chain through leaf `0141`; containers
removed after the run):

- `load_tests/smoke/batch1_accounts_health.py` 26/26: health 200 and no-store;
  single and bulk deactivation keep history; self-deactivation refused;
  application delete deactivates a history account and still deletes a
  bare applicant; archive is superuser-only; archive JSON; wrong username
  refused without consuming the marker; right username erases; the erase card
  renders only for a superuser; level view reports totals with no row sort;
  lesson view lists fact-key-ordered rows; cache backend and broker timeout
  settings present.
- Image build succeeded (`lms-batch1-check`); runtime uid 10001; no gcc;
  ffmpeg present; `docker build --check` clean.
- `nginx -t` passes with a disposable cert and the runtime includes.
- `docker compose config --quiet` passes for both Compose files (with a test
  `POSTGRES_PASSWORD`).
- `bash -n` passes for the three changed deploy scripts.
- `manage.py check` 0 issues; `makemigrations --check --dry-run` no changes;
  `compileall`; `node --check` on the table component; encoding audit 972
  files; Arabic catalog compiled and the new labels resolve.

Decisions and invariants: app-level delete never removes an account or its
academic history; only a superuser erase does, after an archive and a typed
username; bulk user deactivation skips the actor; the level progress view
reports totals instead of paginating an unbounded set; cache degradation may
return a miss but never changes an authorization decision; the health endpoint
exposes only ok/unavailable.

Known limits: no live blue/green deploy, so the backup, worker rollback and
health-wait paths are source-verified only; host Django is 5.2.17, not the
5.1.4 target, so the disposable run is behavior evidence, not target-runtime
proof; RUN-13 still attaches the full `.env` to the workers, and the approved
per-service key-map split is the remaining part (PostgreSQL no longer receives
it); existing deployments must rerun `deploy/setup_env.sh` so `.compose.env`
contains `POSTGRES_PASSWORD` (the deploy preflight now refuses without it); the
superuser archive includes the student's history rows, which is intentional for
that role.

The interactive Part 2 HTML is left as the historical question record: its
decision cards quote the original Teacher options. The authoritative role
model is Part 1 of the fix plan and the entry above (Teacher removed; Staff is
the middle role with Gallery read/write).

Review fixes (same unit, 19:00-19:05). Two read-only review agents checked
application/security logic and deploy/runtime behavior; the confirmed findings
were fixed in place:

- Authentication limiters no longer fail open on a cache outage. `cache.py`
  exposes `ping()`/`cache_available()`; mobile login and biometric limits return
  limited, OTP returns a translated 503, and the media-gate refresh returns 503
  instead of a 500 (`None > 60`). PWA subscribe and Expo provider throttles
  degrade safely instead of raising.
- One deactivation rule: `deactivate_account` revokes mobile access; the bulk
  user path now updates in SQL and calls the existing bulk revoke.
- `_user_storage_keys` is the single document/Telegram key collector shared by
  application delete and superuser erase; erase now deletes those objects after
  commit and consumes the archive marker only after a successful delete.
- `HISTORY_SOURCES` gained `LectureWatchSession`, `QuizStudentOpening` and
  `QuizAnswerSnapshot`, so those accounts are archived/deactivated too.
- Django admin `UserAdmin` delete is disabled; the workspace erase is the only
  hard-delete door. Archive and erase now use `login_required`, so anonymous
  browser hits redirect instead of 403.
- Deploy: worker images are also restored on the two Nginx failure paths;
  `HEALTH_RETRIES=9` (45 s with `start_interval: 5s`); pre-migration dumps keep
  the last 5; `POSTGRES_PASSWORD` is checked in `.compose.env` itself, not the
  `.env` fallback; the generated monitoring vhost has its own port-80 redirect.
- Progress totals are cached for 5 minutes (the exact count still scans the
  filtered set once); the fact-key comment no longer claims the unique index
  serves the level join.

Verification after the review fixes: the smoke is 34/34 (adds cache fail-closed
for login/biometric/OTP, anonymous archive redirect, Django admin delete off,
erase storage cleanup with a real key, inactive-row refresh). `manage.py check`,
no migration drift, `compileall`, `node --check`, `bash -n`, both Compose configs
and the 972-file encoding audit are green. New untracked files that must be
added when committing: `management_system/account_deletion.py`,
`management_system/cache.py`, `load_tests/smoke/batch1_accounts_health.py`.
Nothing was staged (repository rule).

Deploy review follow-up (19:06-19:15). The deploy reviewer found one silent
release bug and several safe-to-fix gaps; all confirmed items were fixed:

- `COMPOSE_ENV_FILE` was assigned after `resolve_runtime_dir()` already used it
  under `set -u`, so a host with an absolute `LMS_RUNTIME_DIR` silently deployed
  into `./runtime` (nothing switched, success reported). The assignment now sits
  before the first `read_env_setting` call; a probe printed
  `/tmp/lms-custom-runtime` from `.compose.env` and `./runtime` without it.
- Health wait is 13x5 s (65 s), so it observes the first post-start-period
  probe; `restore_prior_worker_images` is now also called on the missing-target
  CID, admin/media missing, and malformed-upstream die paths; a failed pg_dump
  removes its partial file; the redundant `.env` password preflight line was
  removed (the `.compose.env` check is authoritative).
- `media-worker` gained `REDIS_CACHE_URL`, matching the anchor environment.
- `setup_infrastructure.sh` now gives the clear "rerun setup_env.sh" message
  instead of the raw Compose interpolation error; `setup_env.sh` warns when the
  SMTP username or password is blank.
- `mobile_otp` also refuses when `incr` returns None, not only when the cache
  probe is down.

Accepted/documented: the port-80 canonical host is `bibleinstitute-eg.org` by
design (a staging or renamed host must edit `nginx/default.conf`); the health
gate intentionally fails while Redis is down, so a Redis blip blocks a release;
a bare `docker compose up` on a root-owned existing static volume degrades
collectstatic to a warning (the deploy repairs it); the media-worker per-service
env split (RUN-13) remains the approved key-map deferral.

Next safe step: Batch 2 (SEC-02, SEC-04, SEC-06, SEC-07, SEC-08, SEC-09,
SEC-10, SEC-12, SEC-13) after the deploy review returns.

## Whole-application review (26 November 2026)

Requested: a fresh-context swarm review of the whole application (not the
uncommitted diff), in three batches of four agents, with each finding confirmed
by the primary, and one HTML report. Report:
[docs/current/FULL_APP_REVIEW_2026-11-26.html](docs/current/FULL_APP_REVIEW_2026-11-26.html)
(local, gitignored). This is a review only: no finding below was fixed in this
unit.

Result: 156 confirmed findings - 5 blockers, 26 high, 77 medium, 48 low.
Seven mobile-API findings (SEC-03, SEC-05, API-01, API-02, API-03, API-07,
MAINT-06) were removed from the report at the user's direction because the
mobile API is deprecated and will be removed; their saved decisions and notes
remain in the browser/export and no web finding was removed. Twelve read-only
agents covered security, business correctness, performance, dead code,
runtime/deploy, jobs, frontend/i18n/a11y, notifications, data integrity,
maintainability, APIs and page contracts. The primary re-read every finding
against the current tree and narrowed several dead-code claims (live
`quiz-actions-cell`, `gg-manage-img`, `lesson-editor__drive`; `structured_data`
is a live block) and merged duplicates.

Blockers (release-stopping):

- The Docker build runs `manage.py` with `DEBUG=false` and no
  `DJANGO_ALLOWED_HOSTS`, so the new settings guard aborts image builds
  (`Dockerfile:27`, `settings.py:132-135`).
- Every URL is language-prefixed, so `/` is a 404 while the Compose healthcheck
  and deploy smoke probe `/` (`urls.py:41-52`, `compose.application.yml:102`).
- Historical-intake accounts are created active with the shared password
  `123456789` (`historical_intake.py:624-637`).
- Progress dashboard paginates a whole-level 3-join set with no window and no
  usable index (`views.py:8999-9046`).
- Bulk/Single student delete cascades every academic record (grades,
  attendance, progress, payments) with no history guard
  (`admin_tables.py:396-403`, CASCADE FKs in models.py).

High-signal high findings include: the payment-scope regression from the
previous unit (a student whose prior-year enrollment is still ACTIVE is offered
no payable destination scope), application activate/decline accepting any
account and rewriting its role, course overrides not reaching the aggregate,
bulk promotion using stale facts, attendance filters changing scores, the
unbounded attendance year and notification-history aggregate, no browser login
throttle, workers/beat not rolled back, and Telegram/Web Push duplicate and
lost-message paths.

Verification: report rebuilt from the confirmed data (156 cards), HTML parsed
with zero unclosed tags, encoding audit passes (965 files; the report is ASCII +
Arabic only), and the card/stat counts match. The report uses a larger reading
scale (17px body, 20px finding titles), an eye-comfort light/dark theme, a
recommended fix order, worked examples, a per-blocker/high example, a second
"Alternative" recommendation on every finding, a free-text "Your solution / note"
box per finding, per-finding Approve/Decline decisions stored only in the
browser (localStorage), an export button that downloads the decisions and notes
as JSON, and decision-based filtering.

Next safe step: fix the five blockers first, then the 26 high findings, before
any deploy. The report is filterable by severity, area and decision.

Decision export (26 November 2026): `docs/current/full-app-review-decisions-v1.json`
has 152 approved and 4 declined (SEC-01, SEC-11, SEC-14, JOB-13) with 24 notes.
Part 2 is one consolidated file, `..._PART2.html`: eight tabs (Summary,
24 decisions, Recommended, 1. Permissions, 2. Your matrix, Plan, 4 declined,
Export), all 24 notes as decisions ordered blocker to low (note, worked example,
three options, a proposed rule written from the note, recommended option
pre-selected), then the role matrix in the user's Read/Write/Own vocabulary. The
Recommended tab shows the rule the user dictated (Super Admin full; Admin RW on
Applications, Academic setup, Courses, Lessons, Submissions, Attendance,
Calendar, Promotion, Reports, Payments, Gallery, Announcements, Users, Students;
Moderator R on courses/lessons/academic setup and RW on attendance for scanning;
Student Own on nine student areas). Teacher was then removed by the user's
answers; Staff is the middle role and gained Gallery RW. Part 1 is 240
R/W/O checkboxes per role and area plus the six scope questions; Part 2 is 80
selects (None/Read/Write/Read+Write/Own) seeded from the same rule, with a matrix
note and reset-to-instruction. Phone shows the table with horizontal scroll and
a hint; the card layout was discarded at the user's request. Permissions and
assignment store under `permVersion` 2, are exported with the decisions, and the
review report's saved decisions and notes are untouched. It replaces the earlier
split matrix/questions files, which were deleted. No application code or
migration was changed by this review or Part 2.

Full fix plan (26 November 2026): `docs/current/FULL_APP_FIX_PLAN_2026-11-26.html`
(53 KB, local). Part 1 is the final permission model: Super Admin full; Admin RW
on 16 areas and none on Media/R2, Background jobs, App releases, Audit; Staff RW
on Today, Students, Applications, Courses, Lessons, Quizzes, Attendance, Calendar,
Gallery, Announcements and R on Academic setup; Moderator RW Attendance and R on
Academic setup, Courses, Lessons, Calendar; Student Own on nine areas; Teacher
removed, no assignment table. Part 2 maps all 152 approved findings into 11
batches with exit checks (1 release blockers, 2 security, 3 academic/data,
4 notifications/jobs, 5 API contracts, 6 performance, 7 UI/i18n, 8 roles, 9 page
contracts, 10 dead code, 11 maintainability) and records the 24 Part 2 decisions
inside their batches. 4 declined items stay declined. The plan changes no
application code; the next unit starts batch 1.

## All accepted findings fixed (25 November 2026)

Requested: fix every still-open accepted finding, then run three validation
subagents. This batch closes the remaining 47, so the register is 72 accepted /
72 fixed / 0 partial / 0 still open (16 declined unchanged).

Data and schema (migration `0138_protect_media_bot_and_phone`, depends on 0137):

- `TelegramNotificationDelivery.bot_config` and
  `TelegramBroadcastDeliveryMessage.bot_config` record the sending bot; the
  withdrawal and broadcast-deletion paths build that bot (active bot only as a
  legacy fallback), so bot rotation no longer breaks deletion.
- `TelegramWebhookUpdate.processing_started_at` claims an update before any
  provider call; a retry returns immediately and a failure still records
  terminal `processed_at`, so an autoretry never replays a reply.
- `User.phone_normalized` is derived in `User.save()` from the canonical
  `normalize_phone` and indexed; the migration backfills existing phones and
  Telegram phone linking filters that column instead of scanning every account.
- `user_name_order_idx` on (last_name, first_name, username).
- Dropped three redundant indexes: `academic_payment_student_idx`,
  `promo_formula_scope_idx`, `lecture_watch_day_date_idx`.
- Migration `0139_notification_group_key` adds `StudentNotification.group_key`
  (sha256 of the message identity) and its index; `0140_backfill_notification_group_key`
  hashes existing rows in committed batches (`atomic = False`);
  `models.student_notification_group_key` is filled on save and at the four
  bulk fan-out sites (announcements, redelivery, reminders, event scheduling).
  The identity lives once in models (`NOTIFICATION_GROUP_FIELDS`,
  `notification_message_identity`): titles are excluded so a rename does not
  split a message, and a support reply adds its own idempotency key so
  generic-bodied replies stay separate. `notification_history_groups` groups on
  the indexed column; the recipient drawer fetches plain rows and attaches
  channel counts with two grouped queries.
- Migration `0141_canonical_level_names` materializes the existing "Level N"
  fallback for unnamed levels instead of leaving silent empty strings.

Correctness/security fixes in this batch:

- OPEN-07/08 were already done in the previous unit (aggregate override,
  PROTECT + translated 409).
- Promotion, year activation and snapshot reconciliation: one transaction-level
  advisory lock (`lock_academic_transition`) before any row lock removes the
  year/promotion deadlock; the daily reconcile task stops after a 30-second
  per-invocation budget.
- Withdrawal: already-DELETED Telegram rows are never updated again and resume
  keeps the persisted totals/Telegram counters (`execute_notification_withdrawal`).
- Broadcast claim: the stale SENDING reset and the recipient claim share one
  `select_for_update(skip_locked)` transaction; promotion destination creation
  catches the unique-constraint race.
- Telegram: stale SENDING digests become `UNKNOWN` and are never re-sent; digest
  resolution persists the appended "Answered by" text; gallery claim accepts a
  stale PROCESSING lease, refreshes `updated_at` during a zip, requeues before
  an autoretry and has an admin Retry action.
- Settings/deploy: `DJANGO_DEBUG=true`, wildcard `DJANGO_ALLOWED_HOSTS` and
  `GUNICORN_TIMEOUT>60` are refused by `deploy/blue_green_deploy.sh`; settings
  refuse wildcard ALLOWED_HOSTS when DEBUG is false; password reset uses
  `DJANGO_SITE_DOMAIN`/a configured host, never the request Host.
- Mobile profile PATCH requires the current password; `is_admin` (active,
  authenticated, admin role) is the one admin predicate used by capability
  helpers and durable executors; automation auth failure now fails closed.
- Uploads: direct-upload finalize does the download/validate/publish with no row
  lock and takes the storage-path lock before the authorization row; APK
  validation requires `AndroidManifest.xml` + `classes*.dex`; gallery originals
  publish the MIME decoded by Pillow and videos must carry an ISO `ftyp` box;
  gallery signed URLs default to one hour (24 h cap) and cache no longer
  outlives the signature.
- UI: admin drawer/lightbox/Bootstrap modals share a pin counter, restore
  scroll and focus, and trap Tab; the student gallery and PDF fullscreen use
  the same snap-and-restore; the student lightbox sits above the toast stacks;
  the quiz deadline auto-submit flushes the snapshot before `requestSubmit`.
- Cleanup: one `parse_bool` rule (JSON strict vs HTML text), one `to_centiseconds`
  conversion, explicit model imports in `views.py` instead of `import *`, the
  unused `FileValidator` facade and 19 dead top-level functions deleted, and
  the five Ruff leftovers plus the E731 lambda fixed.

Reviewer follow-up (same unit, performance review):

- Fixed a live 500 the aggregate rewrite introduced: payment/attendance tab
  counts now read `.get(level.pk, 0)`, so a level with no matching students no
  longer raises KeyError.
- The notification drawer fetches its 25 rows with no GROUP BY and attaches
  channel counts with two grouped queries; `notification_history_queryset`
  keeps the bounded annotation only for the per-recipient job list and the
  materializing check. The grouped page's count is now a distinct `group_key`
  count (Paginator wrapper) instead of a second full aggregate; a status filter
  still uses the grouped count.
- The drawer and withdrawal candidate lookup filter by `group_key` (legacy rows
  fall back to the identity tuple), so the new index is used.
- `refresh_pending_quiz_event_snapshots` recomputes and bulk-updates
  `group_key`, so a single-row save after a quiz-text refresh cannot split the
  message.
- Withdrawal reuses one bot cache for the whole job instead of building a bot
  per recipient; the gallery lease is 3600 s so a long single-file transfer
  cannot be reclaimed; an HTMX page swap force-releases a modal pin.
- `deploy/entrypoint.sh` keeps collectstatic but a failure is a warning, so a
  static-volume problem cannot fail the slot health gate; migration 0139 sets
  `atomic = False` so the backfill commits per batch.

Reviewer follow-up (security/compliance review):

- Withdrawing with no channel ticked is rejected instead of silently meaning
  every channel; the button label says "from the selected channels".
- Exam-reminder idempotency keys use the hour value, not the list position, so
  editing the configured offsets cannot mark the wrong reminder as sent; the
  three offset validation messages are translated.
- The deploy preflight now reads `COMPOSE_ENV_FILE` (the file Compose
  interpolates) before `.env` and strips inline comments.
- The message identity is one definition in models.py (see above); a title
  edit no longer splits a group, and a support reply is separated by its
  idempotency key.
- `send_support_digest` treats UNKNOWN as terminal, so a later call cannot
  revive and re-send a lost-response digest.
- Migrations split: `0139` schema, `0140` backfill (`atomic = False`), `0141`
  level names; a failed backfill can be re-run.
- Gallery keys are deterministic per uploaded bytes, so a retried job
  overwrites and deduplicates instead of creating duplicate album items.
- Failed and in-flight finalize re-checks the authorization status before
  publishing; the stale comment is corrected.
- `has_active_role` is shared by the role helpers and gallery management;
  password-reset links refuse a scheme-less domain and its docstring matches
  the code; two remaining inline centisecond conversions use the canonical
  helper; copy flags default to False when unchecked.

Verification (disposable PostgreSQL 18 `lms-protect-pg`, Redis 7.4, fresh
databases migrated through leaf `0141`):

- `notification_grouping_withdrawal.py` 36/36 (one row per message after the
  group_key move, channel withdrawals, job resume counters).
- `quiz_reminders.py` 44/44.
- `protected_academic_delete.py` 7/7, `promotion_override.py` 8/8.
- `finding_regressions.py` 19/19 (new): parse_bool contracts, group-key
  stability and support separation, deterministic gallery keys, normalized-phone
  matching and ambiguity, completed-level payment exclusion, decoded image MIME,
  video magic rejection, APK structure.
- `manage.py check` 0 issues; `makemigrations --check` no changes; Arabic
  `msgfmt -c` clean; encoding audit 963 files; 236 templates compile;
  `compileall`; Ruff F401/F841/F811/F821/E731 clean; `git diff --check` clean.

Known limits: no live Telegram/Cloudflare/R2/provider call was made; the
at-most-once webhook claim accepts that a crash before the provider call loses
that update's reply rather than replaying it; direct-upload finalize can publish
two objects when two callers race and the loser deletes its own copy; the
notification group count still runs the paginator count plus the page
aggregate, now over an indexed hash column instead of text grouping. Browser
painting of the pin/focus changes and real concurrency races were not measured.
The local `.env` still sets `GUNICORN_TIMEOUT=1800` and `DJANGO_DEBUG=True` for
development; the deploy script rejects both in production.

Next safe step: apply `0138`-`0140` in the release window, then spot-check a
grouped notification row, Telegram withdrawal with a rotated bot, a phone-linked
Telegram account, and one gallery upload through the admin page.

## Media storage keys, concurrent renames and privacy shield (25 November 2026)

Requested: force the level segment of academic media keys to English, allow
independent renames when they are not the same item or related, fix the
overlapping R2 folder cards, and prevent screenshots (web best-effort).

Implemented:

- `media_processing.canonical_academic_media_folder` resolves the first segment
  of a folder whose second segment is `Academic Year - ...` to the matching
  `Level.name_en`; a blank English name falls back to `Level <ordering>`. The
  course and lesson segments stay Arabic. Unknown Arabic level names are
  rejected, unknown English/custom folders are kept. Both `media_job_create` and
  `automation_api._canonical_folder` use it. Existing R2 keys are not rewritten
  (explicit user decision); new jobs store the English level.
- `storage_coordination.assert_media_outputs_available` checks only the active
  media job's own manifest/audio/PDF/download/segment base paths. A rename of a
  different file in the same media folder is allowed; the job's own base, its
  segment folders and an enclosing folder are blocked. `enqueue_storage_rename`
  disables the broad media-folder check and uses this precise rule, so
  independent rename jobs queue side by side.
- R2 folder cards: the label is a shrinking, wrapping flex item and the folder
  icon/menu no longer shrink, preventing long names such as "Downloadable
  Files" from painting over the icon.
- Web screenshot deterrence: `media_privacy.css`, `media_privacy.js` and
  `partials/media_privacy_shield.html` hide media while the page is unfocused or
  in a background tab, block the media context menu/drag and hide media when
  printing. Loaded in the new shell, the legacy shell and the offline library.
  A browser cannot block the operating-system screenshot tool; true prevention
  requires the native mobile app (`expo-screen-capture`), which was not changed.

Changed files: `management_system/media_processing.py`, `automation_api.py`,
`views.py`, `storage_coordination.py`, `storage_jobs.py`,
`static/css/admin_workspace.css`, `static/css/media_privacy.css` (new),
`static/js/media_privacy.js` (new),
`templates/partials/media_privacy_shield.html` (new),
`student_next/base.html`, `base.html`, `pwa/offline_library.html`, Arabic
catalog, `project_memory.md`, this file, and the durable smokes
`load_tests/smoke/media_level_key.py` and
`load_tests/smoke/storage_rename_concurrency.py`.

Verification:

- `media_level_key.py` 6/6: Arabic level -> English, blank English -> Level 4,
  English kept, unknown English kept, non-academic untouched, unknown Arabic
  rejected.
- `storage_rename_concurrency.py` 5/5: a different file can be renamed during a
  media job; a second independent rename queues; the job's own base and an
  enclosing folder are blocked; a sibling folder is allowed.
- `node --check` on the privacy script; templates load; CSS braces 1044/1044;
  `msgfmt -c`; `manage.py check`, `makemigrations --check`, encoding audit,
  `compileall`, Ruff and `git diff --check` are green (the three `views.py`
  F401/F841 lines are the pre-existing OPEN-87 leftovers).

Known limits: no browser/Playwright available, so the R2 card overlap and the
privacy shield were not visually measured; the web shield deters but does not
stop OS screenshots. Existing Arabic-level keys remain until a separate storage
rewrite is authorized. The register still has 25 fixed, 0 partial and 47 open;
next are OPEN-08 and OPEN-07.

## Partial findings closed (25 November 2026)

Requested: fix all ten findings that were still partial after validation, and
explain "still open". "Still open" means the validation confirmed the defect is
present in the current code; it is not the decisions-file `accepted` flag.
After this batch: 72 accepted, 25 fixed, 0 partial, 47 still open.

Fixed in this batch:

- OPEN-03/04/05: `storage_ownership.PRIVATE_STORAGE_PREFIXES` is one canonical
  private union shared by the generic storage browser and `media_gate`
  (`PRIVATE_MEDIA_PREFIXES` derives from it). It covers applications,
  admin-operations, galleries, Raw Files, gallery-staging, direct-upload
  staging/final, Telegram Support/Broadcast, app-releases, historical-intake and
  legacy-imports. Every private prefix is admin-only in the generic browser;
  `admin-operations/` is denied to every browser role; transitions stay in the
  same private namespace (applications keep the same student owner).
- OPEN-12: `web_push._send_one` re-reads `web_push_withdrawn_at` and
  `cancelled_at` after the claim instead of trusting the cached notification.
- OPEN-15/54/55: the Arabic catalog was re-extracted and translated. `msgfmt`
  reports 4386 translated messages with no untranslated or fuzzy entries; the
  named admin/upload labels resolve in Arabic. The prior catalog did not contain
  the newer media-gate, direct-upload, session-cleanup and admin labels.
- OPEN-17: `SECURE_PROXY_SSL_HEADER` is set only when
  `DJANGO_TRUST_X_FORWARDED_PROTO` is explicitly true. `.env.example` and
  `deploy/setup_env.sh` carry the flag; direct deployments stay safe.
- OPEN-51: `start_quiz_attempt`, `submit_answers`, `save_snapshot` and
  `reconcile_snapshots` all take the Quiz row lock, closing the start/submit
  snapshot race.
- OPEN-66: `CORS_ALLOW_ALL_ORIGINS` is controlled only by
  `DJANGO_CORS_ALLOW_ALL_ORIGINS`; DEBUG alone no longer enables it.
- OPEN-73: `REMEDIATION_CHECKLIST.md` records the 0131 accepted-loss gate with a
  pre-apply row count and archive step.
- OPEN-82: `render_dashboard` no longer emits the duplicate per-page INFO line;
  the monitoring vhost writes `access_log /dev/stdout lms_safe`.
- OPEN-83: nine dead `aw-*` selectors were removed and the smoke now calls
  `_online_attendance_outcome`; the `online_attendance_score_for_lesson` wrapper
  is gone.

Changed files: `management_system/storage_ownership.py`, `media_gate.py`,
`web_push.py`, `quiz_attempts.py`, `progress_activity.py`,
`utils/helpers.py`, `learning_platform/settings.py`, `.env.example`,
`deploy/setup_env.sh`, `deploy/setup_infrastructure.sh`,
`management_system/static/css/admin_workspace.css`,
`load_tests/smoke/phase08_attendance_cleanup.py`,
`load_tests/smoke/notification_grouping_withdrawal.py`,
`load_tests/smoke/storage_prefix_union.py` (new), Arabic catalog,
`docs/current/REMEDIATION_CHECKLIST.md`, the decisions JSON/HTML, the validation
report, `project_memory.md` and this file. No migration was added.

Verification:

- `storage_prefix_union.py` 18/18: union completeness, gate parity, encoded
  private keys, admin/staff/student management, namespace transitions, list
  filtering.
- `notification_grouping_withdrawal.py` 36/36, including the new post-claim
  withdrawal recheck.
- `phase08_attendance_cleanup.py` passes with the canonical
  `_online_attendance_outcome`; `phase07_gate --contract-only` passes.
- Settings checks: proxy header `None` by default and the tuple when the flag is
  true; CORS allow-all false with DEBUG on and false flag, true with the
  explicit flag.
- `msgfmt -c` and `compilemessages -l ar`: 4386 translated, no untranslated or
  fuzzy entries; named labels verified via `gettext`.
- `manage.py check`, `makemigrations --check` (no changes), encoding audit 949
  files, `compileall`, Ruff and `git diff --check` clean; CSS braces 1041/1041.
- `question_removal.py` 29/29, `quiz_reminders.py` 44/44, `media_key_boundary.py`
  17/17 and `phase08_direct_uploads.py` (including cases 8 and 10) remain green.

Known limits: the storage browser is now stricter for staff; dedicated gallery,
app-release, support and intake flows keep their own capabilities. The live
Cloudflare rule must be republished because the private prefix list grew (the
drift check will report it). Existing deployments must add
`DJANGO_TRUST_X_FORWARDED_PROTO=True` where Nginx terminates TLS, otherwise
Django stops trusting the forwarded scheme. `bash -n` for the two deploy
scripts could not run in this session (`/bin/bash` is unavailable); the edits
are heredoc/one-line shell changes and were reviewed, but the shell syntax gate
is open. No browser or concurrency runtime was run; the quiz lock change is
source-reviewed, not raced.

Next safe step: OPEN-08 (PROTECT/409) and OPEN-07 (aggregate override), then the
Telegram idempotency and remaining concurrency findings in the validation
report.

## Open findings validation and priority fix batch (25 November 2026)

Requested: re-validate the 71 accepted findings against the current tree, mark
the ones already fixed, and continue with the next findings.

Validation: six read-only batches covered all accepted findings. Result after
this batch: 72 accepted, 12 fixed, 10 partial, 50 still open. The full per-ID
status and evidence are in `docs/current/OPEN_FINDINGS_VALIDATION_2026-11-25.md`
(local, gitignored). `docs/current/open-findings-decisions.json` now carries
`fixed`/`fixed_evidence` for OPEN-06, 11, 14, 29, 31, 46, 69, 70, 76, 77, 78 and
88; the HTML decision page seeds the same fixed markers and counts them.

Fixed in this batch:

- OPEN-29: `attendance_tasks.reconcile_daily_attendance` now reconciles
  yesterday and today, so a late entrance or a missed worker run is repaired;
  the operation stays idempotent and bounded to two days.
- OPEN-46: `views.attendance_correction` validates every field before writing,
  runs inside `transaction.atomic()` with a `select_for_update(of=("self",))`
  re-read, and catches `IntegrityError`. Invalid action/date/unscheduled/
  duplicate requests no longer fall through to `save()`.
- OPEN-11: every named unscoped lock now uses `select_for_update(of=("self",))`:
  the 2-second heartbeat `ViewingSession`, aggregate `EvaluationResult` and
  `Enrollment` locks, the destination `AcademicYearLevel`, historical-intake
  offerings, images, and Telegram conversations. Related shared Lesson/
  Offering/Year rows are no longer locked by these statements.
- OPEN-69: `expire_abandoned_direct_uploads` locks the stale PENDING rows with
  `skip_locked`, commits `EXPIRED`, and only then deletes staged bytes. A crash
  can leak bytes but cannot leave a PENDING row pointing at deleted bytes.
- OPEN-77/78/76: `validate_media_storage_key` runs at `resolve_media_link` and
  rejects absolute paths, backslashes, NUL/control characters, query/fragment
  markers, dot components and URLs before boto3. `normalize_segment_key`
  rejects a leading slash instead of stripping it. HLS manifest reads are capped
  at 2 MiB in both the heartbeat parser and the gate playlist builder, and
  `download_from_bucket` accepts a `max_bytes` cap that refuses the object
  before reading it.
- OPEN-06: direct-upload finalize accepts `expected_document_type` and compares
  it with the capability metadata before publishing and before the FINALIZED
  short-circuit. Authorize-time metadata now wins over later caller metadata,
  so the document type and applicant binding cannot be rewritten. A wrong field
  returns `document_type_mismatch` without burning the capability;
  `finalize_application_documents` passes the field it is finalizing.
- Previously fixed and now marked: OPEN-14, OPEN-31, OPEN-70, OPEN-88.

Changed files: `management_system/attendance_tasks.py`, `views.py`,
`progress_activity.py`, `academic_enrollment.py`, `academic_evaluation.py`,
`historical_intake.py`, `telegram/support.py`, `media_segment_keys.py`,
`media_delivery.py`, `utils/hls_parser.py`, `utils/storage_operations.py`,
`direct_uploads.py`, `utils/application_uploads.py`, Arabic catalog,
`load_tests/smoke/attendance_correction.py` (new),
`load_tests/smoke/media_key_boundary.py` (new),
`load_tests/smoke/phase08_direct_uploads.py`, the decisions JSON/HTML,
`docs/current/OPEN_FINDINGS_VALIDATION_2026-11-25.md`, `project_memory.md` and
this file. No migration was added in this batch.

Verification:

- `load_tests/smoke/attendance_correction.py` 10/10: invalid action/date/
  out-of-year/unscheduled/duplicate requests leave the row unchanged; a valid
  correction writes once; yesterday's reconciliation is repaired while two days
  ago is not; the scoped lock queries render `FOR UPDATE OF`.
- `load_tests/smoke/media_key_boundary.py` 17/17: relative and Arabic/space keys
  accepted; absolute, dot, backslash, query, fragment, NUL, double-slash and URL
  keys rejected; declared/streamed oversized manifests refused before/while
  reading; a normal manifest returns.
- `load_tests/smoke/phase08_direct_uploads.py` passes all cases, including
  case 8's terminal-before-delete assertion and case 10's document-type
  binding, metadata authority and FINALIZED rejection.
- `phase07_gate.py --contract-only` passes. `question_removal.py` 29/29,
  `quiz_reminders.py` 44/44 and `notification_grouping_withdrawal.py` 35/35
  remain green from the earlier units.
- `manage.py check`, `makemigrations --check` (no changes), encoding audit,
  `compileall`, Ruff and `git diff --check` are green for this batch; the three
  `views.py` F401/F841 findings are the pre-existing OPEN-87 leftovers.

Known limits: validation is source-level; no concurrency, browser, provider or
production-data run was performed. The stricter media-key rule rejects any
legacy lesson link that stored a leading slash or injection characters; those
objects now return an authorization error until the stored key is corrected.
The permanent-delete question path can make a concurrent student submit fail
its foreign key rather than orphan it. Fifty accepted findings remain open;
the validation report lists them and the next order.

Next safe step: OPEN-08 (PROTECT migration + 409) and OPEN-07 (aggregate
override), then OPEN-26/28/33 (Telegram idempotency) and OPEN-03/05 (one
private-prefix union).

## OPEN-31: quiz question removal keeps submitted answers (25 November 2026)

Requested: OPEN-31 in `docs/current/OPEN_FINDINGS_2026-11-25.html` - the quiz
editor hard-deleted questions that already had submitted answers, leaving
`Submission.question` NULL, hiding the old answer everywhere and making
`Submission.serialize()`/`assign_grade()` reachable `AttributeError`s. The
decisions JSON marked it undecided; the user chose: ask per removal, keep the
old question/answer visible in the student result, management submission,
editor Removed list and CSV, exclude earned marks and quiz points, and mark the
finding accepted in the JSON and HTML.

Implemented:

- `Question.removed_at` (migration `0136_question_removed_at`, depends on
  `0135`) marks a question removed after answers exist. It is not a soft-delete
  of the quiz content: the question leaves every exam/attempt/count/total path
  but its row and its `Submission` rows stay.
- `update_quiz` now computes removed questions from active questions only. If
  any removed question has saved answers and no `removal_choice` was posted, it
  writes nothing, restores the posted form and shows a confirmation card with
  each old question, type, points, correct answer and submitted-answer count.
  The operator chooses Preserve (default) or Delete permanently. Preserve sets
  `removed_at` on questions that have saved answers and hard-deletes the rest;
  Delete permanently is admin-only (`can_delete_content`), deletes those saved
  answers and then the questions. Both paths keep the existing quiz total
  calculation (the posted active question grades), so the removed points leave
  `Quiz.total_grade`; `regrade_quiz_submissions` recalculates every
  `Grade.total_grade` without the archived questions.
- The editor shows a read-only Removed questions list (text, type, points,
  correct answer, submitted count, removed date). Active question counts and the
  editor form exclude archived questions.
- Every attempt path excludes removed questions: student preview/exam/closed
  views, `quiz_attempts` normalization/submission/reconciliation, mobile
  `student_quiz_data` (graded students still receive the archived question they
  answered with `removed=True`), duplicate/copy paths, and server-side question
  selection.
- Every count/total path excludes them: grade regrading and totals, manual
  correction total, academic evaluation points/earned/unresolved/mismatch,
  admin Today ungraded queue, quiz dashboard `question_count`, course/quiz
  question counts, content detail and academic audit. Student/admin review
  still includes the archived submissions and shows "Removed from quiz - not
  counted"; manual grading inputs are not rendered or accepted for them.
- CSV exports include archived questions/answers with a Status column and
  marked submission headers; the stored per-question earned value remains
  visible while the row total uses the recalculated grade.
- `Submission.serialize()`/`assign_grade()` now tolerate a null question for
  legacy orphan rows (inert answer, no crash).

Changed files: `management_system/models.py`,
`migrations/0136_question_removed_at.py` (new),
`quiz_grading.py`, `quiz_attempts.py`, `academic_evaluation.py`,
`academic_copy.py`, `admin_today.py`, `views.py`, `utils/student_data.py`,
`utils/csv_export.py`, `student_experience/course.py`,
`student_experience/quiz.py`, `management/commands/audit_academic_levels.py`,
`templates/partials/quiz_form_content.html`,
`templates/partials/quiz_review_cards.html`,
`templates/questions_rendering.html`, `static/css/quiz_review.css`, Arabic
catalog, `project_memory.md`, this file, `docs/current/open-findings-decisions.json`,
`docs/current/OPEN_FINDINGS_2026-11-25.html`, and the durable smoke
`load_tests/smoke/question_removal.py`.

Verification (disposable PostgreSQL 18 `lms-open31-pg` + Redis 7.4, full chain
to leaf `0136`, rolled back):

- `load_tests/smoke/question_removal.py` 28/28: the first save asks and writes
  nothing; the confirmation lists the old question/answer; Preserve archives
  the question and keeps its saved answer; quiz total 20 -> 10 and student total
  17 -> 10; active question list and `normalize_answers` drop it; the editor
  Removed list renders; the student result and management submission show the
  old question/answer and the removed badge; no manual-grade input for it;
  the ungraded queue ignores it; the exam payload excludes it while the graded
  payload keeps it with `removed=True`; full and single-submission CSV keep and
  mark it; permanent delete removes the question and its saved answers and
  recalculates the total; staff cannot edit a quiz with submissions; a legacy
  null-question submission serializes and assigns inertly.
- Migration `0136` applied, reversed to `0135`, re-applied.
- Regression: `quiz_reminders.py` 44/44, `notification_grouping_withdrawal.py`
  35/35 on the same disposable stack.
- `manage.py check` 0 issues; `makemigrations --check` no changes;
  `audit_text_encoding` 944 files; `msgfmt -c` clean; templates load;
  `compileall` clean. Ruff F401/F811/F821/F841 reports only the three
  pre-existing `views.py` leftovers also listed in OPEN-87; no new findings.

Known limits: a live `QuizAnswerSnapshot` answer to a removed question is
discarded at submit (no `Submission` exists yet, so no confirmation is
requested); the question is then hard-deleted if it had no saved answers. The
permanent-delete path locks the removed question rows before deleting their
saved answers, so a concurrent submit waits and then fails its foreign key
instead of creating a new orphan. Archived questions are read-only; restoring
one means adding it again as a new question. The stored per-question CSV earned
value is shown for archived questions even though it is not in the total; the
Status/header marks that. Browser and live provider checks were not run.

Next safe step: deploy `0136`, open a quiz with submissions, remove one question
and confirm Preserve, then check the student result, management submission and
CSV.

## Notification history grouping and channel withdrawal (25 November 2026)

Requested: one row per notification message in Notification history (the page
was splitting one send into 2-3 rows), with the option to withdraw a grouped
message from all or some channels.

Implemented:

- Group identity no longer includes localized bodies or per-student windows.
  `NOTIFICATION_GROUP_FIELDS` is type + source ids + title; private support
  messages keep their body through `SUPPORT_GROUP_FIELDS`. One quiz reminder to
  200 students with different local times is now one row, and the 24h/2h
  occurrences of the same quiz merge into that row. `notification_message_identity`
  follows the same rule, so the group row, recipient drawer and withdrawal all
  target the same rows.
- `notification_history_groups` groups by conditional body expressions
  (`group_body_ar/en`), keeps a representative body for display
  (`display_body_ar/en = Max(...)`), and reports per-channel withdrawn counts.
- `StudentNotification` gained `inbox_withdrawn_at`, `web_push_withdrawn_at`,
  `mobile_push_withdrawn_at`, `telegram_withdrawn_at`; `withdrawn_at` remains
  the all-channel marker. Migration `0135_notification_channel_withdrawal`
  (depends on `0134`) is additive.
- `notification_withdrawal.withdraw_student_notification(..., channels=None)`
  accepts `inbox`, `web_push`, `mobile_push`, `telegram` and sets only those
  timestamps. All-channel withdrawal also sets `withdrawn_at`/`cancelled_at` and
  preserves the previous behaviour. Queued deliveries are skipped per selected
  channel; Telegram deletion runs only for the Telegram channel; the mobile
  recall count only applies to mobile push. Invalid or empty selections are
  rejected. `execute_notification_withdrawal` reads `job.input["channels"]`
  (absent means all) and `message_withdrawal_candidates` counts only recipients
  missing a selected channel.
- Delivery gates honour the new timestamps: inbox queryset and history inbox
  counts exclude inbox-withdrawn rows; Web Push scan/claim/materialization and
  `_send_one`; Telegram claim, materialize, send authorization and retry; Expo
  mobile materialize, claim, retry recovery and stale recovery. The mobile
  `notification_withdrawals` cursor now returns ids withdrawn on mobile push as
  well as the all-channel marker.
- The grouped history row shows per-channel withdrawn pills and one Withdraw
  form with Inbox / Browser push / Mobile push / Telegram checkboxes (all
  checked by default). The form posts the selection; the job stores it, and the
  conflict key includes the selected channels so different selections are
  separate jobs. A missing `channels` field still means all channels for old
  clients.
- Group status marks a group withdrawn when every recipient is fully withdrawn,
  or when the inbox was the only channel and every inbox copy was withdrawn.

Changed files: `management_system/models.py`,
`migrations/0135_notification_channel_withdrawal.py` (new),
`notification_history.py`, `notification_withdrawal.py`,
`notification_views.py`, `job_monitor.py`, `mobile_push.py`,
`mobile_notifications.py`, `telegram/notifications.py`, `web_push.py`,
`utils/student_data.py`, `templates/partials/notification_history_groups.html`,
`static/css/admin_workspace.css`, Arabic catalog, `project_memory.md`, this file,
and the durable smoke `load_tests/smoke/notification_grouping_withdrawal.py`.

Verification (disposable PostgreSQL 18 `lms-notif-group-pg` + Redis 7.4, full
chain to leaf `0135`, rolled back):

- `load_tests/smoke/notification_grouping_withdrawal.py` 35/35: one row for
  three recipients with different bodies; support messages stay separate; group
  recipient resolution; Telegram-only, mobile-only, browser-only and inbox-only
  withdrawals touch only their channel and leave `withdrawn_at` unset until the
  last channel; queued deliveries are skipped per channel; the Expo recall
  field is set; Web Push materialization excludes the withdrawn channel; the
  group reports per-channel withdrawn counts; the grouped page renders the
  channel checkboxes; the HTTP withdrawal creates a job with
  `channels=["telegram"]`; invalid channels queue nothing; the executor applies
  only the selected channel and completes.
- `manage.py check` 0 issues; `makemigrations --check` no changes; Arabic
  catalog compiles (`msgfmt -c`); Ruff F401/F811/F821/F841 clean; templates
  load; `compileall` and `git diff --check` clean. The earlier reminder smoke
  (44/44) predates this unit; its affected paths are the inbox queryset and the
  Web Push gates, both covered by this unit's checks.

Known limits: a browser notification already displayed cannot be removed from
the server; withdrawing browser push cancels queued deliveries and stops future
ones only. Mobile push removal is performed by the app on its next sync through
the withdrawal cursor. Channel-specific withdrawals do not record a per-row
actor; the durable `AdminOperationJob` records the operator and the selected
channels. Grouping by title + source means a later re-publication of the same
lesson/quiz event can merge into the existing row. An admin resend creates a
fresh notification copy without channel timestamps, so an explicitly resent
message can reach a channel that was previously withdrawn.

Next safe step: deploy `0135`, open Notification history, confirm a large send
is one row, and withdraw one channel to confirm the row pills and the job
report.

## Exam reminders (25 November 2026) - previous task

Requested: remind students who have not taken an exam before it closes, through
web push and Telegram, capped in number, switchable per student and per quiz,
and stoppable by the student from their learning page and from a Telegram button
without affecting lesson/quiz-opening notifications.

Implemented:

- `StudentNotification.NotificationType.QUIZ_REMINDER` and
  `TelegramNotificationDelivery.NotificationType.QUIZ_REMINDER`; both existing
  `*_source_matches_type` check constraints extended (migration
  `0134_quiz_reminders`, depends on `0133`).
- `QuizSettings.exam_reminders_enabled` (default on) and
  `exam_reminder_offsets` (default `"24, 2"`, 1-5 comma-separated hours before
  closing). `models.parse_exam_reminder_offsets` is the one parser (whole hours
  1..720, unique, descending, max 5); `QuizSettings.clean` normalizes the value
  and rejects invalid input with a translated field error.
- `Quiz.reminders_enabled` (default on) with an admin checkbox in the quiz
  editor, and `User.quiz_reminders_enabled` (default on) with a POST switch on
  both My Learning shells.
- New `management_system/quiz_reminders.py`: `schedule_quiz_reminders` runs
  every 5 minutes through `management_system.tasks.schedule_exam_reminders`
  (beat entry `schedule-exam-reminders`). It scans only published quizzes in
  published, active-year offerings whose own or per-student closing is inside
  the largest offset horizon, then creates at most one reminder per student per
  due offset keyed `quiz:<id>:user:<id>:reminder:<n>`. Submitted students are
  excluded by `eligible_quiz_students`; live `QuizAnswerSnapshot` attempts and
  opted-out accounts are excluded here. An offset earlier than the student's own
  opening never fires; per-student `QuizStudentOpening` closings are honoured.
- Delivery reuses the existing channel workers (no new provider code): Web Push
  materializes `WebPushDelivery` rows, Telegram materializes
  `TelegramNotificationDelivery` rows and sends the stored Arabic reminder text
  with an inline "Stop exam reminders" button (`reminderoff` callback). The send
  boundary rechecks every switch and the submission rule: Web Push filters the
  claim by the per-student flag, `Quiz.reminders_enabled` and the global switch,
  excludes reminders with a `Grade`, and repeats the `Grade` check in `_send_one`
  after claiming; Telegram batches the same Grade pairs once and passes them, the
  global flag and the per-student flag into `_authorized_delivery`. Expo mobile
  push excludes the reminder type, including on admin redelivery copies.
- `student_quiz_reminder_preference` (POST `/notifications/exam-reminders/`,
  route `student-quiz-reminder-preference`) validates `enabled` in {0,1},
  updates only `User.quiz_reminders_enabled`, and redirects to a safe `next`
  (default `/courses/`). CSRF is enforced.
- Reminders are inbox-visible and grouped under the inbox "Quizzes" tab
  (`utils/student_data._STUDENT_NOTIFICATION_FILTERS` now maps to tuples;
  `_student_inbox_counts` counts both quiz types). New-shell notification icons
  treat a reminder like a quiz opening.
- `notification_redelivery` now keeps a reminder copy's push expiry at the
  closing time, like quiz openings.

Changed files: `management_system/models.py`,
`migrations/0134_quiz_reminders.py` (new), `quiz_reminders.py` (new),
`tasks.py`, `notification_views.py`, `urls.py`, `views.py` (quiz create/update
checkbox + rejected-form state), `forms.py` (QuizSettingsForm), `admin.py`,
`telegram/notifications.py`, `telegram/navigation.py`, `telegram_tasks.py`,
`web_push.py`, `mobile_push.py`, `notification_redelivery.py`,
`utils/student_data.py`, `templates/student_next/courses.html`,
`templates/course_view.html`, `templates/partials/quiz_form_content.html`,
`templates/partials/quiz_settings_content.html`,
`templates/student_next/partials/notification_history_items.html`,
`templates/student_next/partials/notification_panel.html`,
`static/css/student_next.css`, `learning_platform/settings.py`, Arabic catalog
(`django.po`/`django.mo`), `project_memory.md`, this file, and the durable
smoke `load_tests/smoke/quiz_reminders.py`.

Decisions and invariants:

- "Taken" means a submitted `Grade` (canonical `eligible_quiz_students`); a
  live-but-unsaved attempt is excluded too, and an expired untouched attempt
  counts as not taken.
- Each configured offset sends exactly once per student per quiz; the number of
  offsets is the maximum number of sends. A worker outage catches up one
  reminder per tick and never exceeds the cap.
- Opt-out is per student and per quiz only for this reminder type; lesson,
  quiz-opening, announcement and support notifications are untouched.
- `QuizSettings.exam_reminder_offsets` is validated in the form/model, not by a
  regex DB constraint, so SQLite and PostgreSQL behave the same.

Verification (disposable PostgreSQL 18 container `lms-quiz-reminder-pg` on a
random loopback port, Redis 7.4 container, full migration chain to leaf `0134`):

- `load_tests/smoke/quiz_reminders.py` 44/44 checks pass (rolled back): one
  due-offset reminder; submitted/opted-out/in-progress/disabled-quiz/draft/
  archived/closed/future-opening/too-early-offset all excluded; per-student
  extended closing defers; rerun idempotent; two offsets produce two reminders
  and a third tick produces none; Web Push and Telegram materialize; opt-out,
  per-quiz disable and the global switch block an already-materialized Telegram
  send; submission blocks Telegram and Web Push sends (including a delivery
  claimed before submission, and a reminder that was still claimable); skipped
  Web Push deliveries are counted instead of retried; ordinary non-reminder Web
  Push deliveries still claim; stored Arabic text and the `reminderoff` button
  are correct; CSRF 403, invalid value 400, off/on 302 with the flag flipped;
  Quizzes inbox tab includes reminders; Telegram stop callback disables
  reminders, answers the callback and removes the button; both learning shells
  render the switch.
- Temporary admin check 8/8 plus a final 5/5 recheck after the layout change:
  Quiz Settings renders and saves `"24, 2"`, rejects invalid offsets, quiz
  create/update expose the per-quiz checkbox, and a disabled quiz renders it
  unchecked. The page now has one Save action below both cards.
- `manage.py check` 0 issues; `makemigrations --check --dry-run` no changes;
  `audit_text_encoding` 940 files; `msgfmt -c` on the Arabic catalog;
  `compileall` and the eight changed templates load; Ruff F401/F811/F821/F841
  clean on the new and changed modules; `git diff --check` clean.
- Query shape: each candidate quiz does one openings query, one existing-reminder
  keys query, one audience query and bounded `bulk_create` batches; no
  per-student read. Not measured at 10k students (no data seeded).

Known limits: no live provider send (no bot token/VAPID in this environment) and
no Expo run; the scheduler was exercised by direct calls, not by Celery Beat. A
Web Push delivery already claimed as `sending` when the student opts out or
submits can still complete; the claim (`_claim_due`) and post-claim `_send_one`
checks make that window milliseconds rather than the 15-second scheduler tick.
Migration `0134` replaces two check constraints, so PostgreSQL validates the
existing `StudentNotification` and `TelegramNotificationDelivery` rows; the added
fields are cheap, but apply it in the release window. Host Django is 5.2.17, not
the 5.1.4 target. The working tree remains unstaged and undeployed.

Next safe step: deploy with `0134`, confirm the new beat task logs
`exam_reminders_created` for a real quiz closing within 24 hours, and open My
Learning plus one Telegram reminder to confirm the switch and stop button.

## Two-pass deep audit (23 November 2026) - previous task

24 parallel read-only audit agents (12 per pass) covered every subsystem plus
commands/scripts, mobile/automation APIs, templates/email/PWA, CSS/RTL, i18n,
concurrency, validators, quality, observability and fix verification. Full ranked
findings are in `docs/current/DEEP_AUDIT_2026-11-23.html` (gitignored, local only).

Applied 35 bounded fixes in the working tree, uncommitted and undeployed:
- pass 1 (15): gettext `_` shadowing (passkey/pwa); strict checkbox parsing for
  four portal toggles; per-row R2 bucket in upload sweep; mobile
  `require_all_answers`; CSV injection + N+1 in single-submission export; passkey
  redirect allowlist from configured hosts; canonical client IP for passkey
  limits; admin recovery queue route; biometric installation ownership; quiz
  import duration default; labelled exam inputs; 4 MiB body ceiling; throttled
  heartbeat active seconds; online-student and zero-denominator evaluation.
- pass 2 (15): preserve aggregate overrides; caption semantics and R2 `hidden`
  contract; sanitized R2 API errors; removed duplicate `.sn-toast` rule; nav
  aria-labels; quiz-submit body guard; strict automation key; `.dockerignore`
  secret exclusions; CSV metadata sanitizing; OTP expiration on mobile
  revocation; external-link rel; language selector labels; error-page RTL; five
  Arabic quiz translations compiled.
- verification follow-up (4): 4 MiB upload cap actually applied in .env,
  setup_env.sh and .env.example; remaining CSV metadata cells sanitized with
  first-wins duplicate ordering; accurate deduplicated zero-denominator message;
  import-duration display fallback 60 -> 0.

Key open risks (source-proven, not runtime-reproduced): private R2 prefixes
manageable by staff; cascading content deletes; aggregate override ignored by
promotion; AcademicYear/EvaluationResult deadlock and unscoped `select_for_update`;
Web Push withdrawal race; bot rotation breaking Telegram deletion; permanently
non-converging 1 Hz heartbeat retry; ~163 remaining untranslated Arabic msgids.

Refuted/narrowed: pass-1 NOTIF-01 (update id is local webhook pk, not provider
id); ACAD-01 applies only to aggregate overrides; automated lesson deletion is
already guarded; cross-purpose direct-upload token reuse is blocked.

Verification: ruff/py_compile/node --check/Django check/template loads/CSS brace
checks/compilemessages/audit_text_encoding all pass. No DB, provider, browser or
migration runtime was available; do not claim runtime acceptance.

Read [AGENTS.md](AGENTS.md), [CODING_GUIDE.md](CODING_GUIDE.md) and
[project_memory.md](project_memory.md). The
[approved checklist](docs/current/REMEDIATION_CHECKLIST.md) owns cleanup policy.
Earlier detailed evidence is preserved in the
[pre-correction handoff](docs/archive/2026-11-06/history/IMPLEMENTATION_MEMORY_BEFORE_REVIEW_FIXES.md)
and the [5 November archive](docs/archive/2026-11-05/history/IMPLEMENTATION_MEMORY.md).
Historical open/done statements there are superseded by the current disposition.

## Runaway progress-heartbeat retry loop (2026-11-23)

Reported: `app-lms-app-blue-1` was saturated; three gunicorn workers at ~30-35%
CPU, recycling on `--max-requests 2000` about every 1-2 minutes, from ~40
`POST /api/progress/heartbeat/` per second. Ten stuck sessions kept resending
`ended: true` with an incrementing sequence for days.

Verified cause, client side `progressTracker.js`: `buildProgressQueuePending`
cleared `bufferedEnded` when it built the ended payload, then the acknowledgement
handler set `latest.bufferedEnded = latest.bufferedEnded || reconciled.ended`.
`reconciled.ended` is `Boolean(payload.ended)`, so every acknowledged end
re-armed the flag; `closed` requires `!bufferedEnded` and could never become
true, `progressQueueHasWork` stayed true, and `dispatchProgressQueue` rescheduled
itself with `setTimeout(..., 0)` for as long as the page stayed open. Each round
carried a fresh sequence, so it was not an exact replay.

Verified cause, server side `progress_activity.apply_progress_heartbeat`: only
`credit_watch_sample` (live sessions) refreshed `last_heartbeat`, so the
two-second throttle never applied to an ended session; `ended_at` only bounded
the seven-day replay window, and every empty ended replay was accepted as `ok`
with a sequence bump.

Fixes:

- `progressTracker.js`: removed the acknowledgement line that re-armed
  `bufferedEnded`, so an acknowledged end closes the entry and removes it from
  the queue. The reschedule delay is now `PROGRESS_QUEUE_RETRY_DELAY_MS` (1000)
  instead of 0, so any future stuck queue retries at most once per second
  instead of at network speed.
- `progress_activity.py`: a heartbeat that repeats `ended` on an already ended
  session with no ranges and no active seconds returns
  `status=rejected, reason=session_ended, terminal=True`, which the client
  already treats as terminal. Late flushes that still carry ranges are accepted
  inside the seven-day window as before. This also stops tabs still running the
  old JavaScript as soon as they send their next replay.
- `load_tests/smoke/phase08_progress_queue.js`: new assertion that an
  acknowledged ended entry reports no more work, posts once and is removed.
  Proven red on the old code (5 posts, entry kept, work remained) and green now.
- `load_tests/smoke/phase08_heartbeat.py`: two new checks (empty ended replay is
  refused terminally; a late flush with ranges is still accepted) and a repair:
  the tool seeded `hls:segments:<raw key>` while `hls_parser` hashes the cache
  key, so it was failing on a cache miss before this unit.

Verification: disposable PostgreSQL 18 + Redis 7.4 containers
(`lms-phase08-hb` on 55435, `lms-phase08-redis` on 56385), full migration chain
to `0133`. `phase08_heartbeat` 13/13 checks pass, `phase08_progress
--contract-only` 15/15. `manage.py check` clean, `makemigrations --check` no
changes, `audit_text_encoding` 935 files, `node --check` on both changed JS
files, `git diff --check` clean. Host Django is 5.2.17, not the 5.1.4 target.

Known limit: an acknowledged end now shows the existing "this session can no
longer accept it" notice to a tab running the old JavaScript. Ranges the server
reports as outside the media timeline are still retried until the page closes,
now capped at one request per second.

Next safe step: deploy, then confirm `/api/progress/heartbeat/` request rate
falls within a minute of the switch as old tabs receive the terminal answer.

## Residual progress-heartbeat flood from uncreditable ranges (2026-11-25)

Production evidence: `/api/progress/heartbeat/` served about 14-17 requests per
second from retries. Stuck `ViewingSession` rows showed sequences of 593, 1727,
2863 and 3892 with `superseded_at` or `ended_at` set and stored
acknowledgements of `credit_budget_exhausted` or `partial_progress`.

Root cause: a non-live (superseded, ended or expired) session never refreshed
`last_heartbeat`, so the two-second report floor in `progress_activity.py` did
not apply. Its acknowledgement also stayed `status=ok` with a suffix that could
never be credited, and the browser queue re-posted every stored suffix at
`PROGRESS_QUEUE_RETRY_DELAY_MS` (1000 ms) and on every page load.

Changes:

- `management_system/progress_activity.py::apply_progress_heartbeat`: a
  non-live accepted sample now sets and saves `last_heartbeat` (added to the
  final `update_fields`), so replay traffic is covered by the existing
  two-second floor. A remainder is answered `status="rejected"`,
  `terminal=True` when it can never be credited: `outside_media_timeline`,
  `heartbeat["ended"]`, or `not live_window`. A live session whose budget can
  still grow keeps `status="ok"`, `terminal=False` and `remaining_ranges`. The
  returned `ProgressHeartbeatResult` now also carries the acknowledgement's
  `status`, `reason` and `terminal` next to `stored_acknowledgement`.
- `management_system/static/js/alpine/components/progressTracker.js`:
  `progressQueueReconcilePending` returns `deferRetry` for ok
  `credit_budget_exhausted`/`partial_progress` answers and drops remaining
  ranges on `outside_media_timeline`; `dispatchProgressQueueLocked` returns
  `!reconciled.deferRetry`, so a budget-deferred entry stays in localStorage
  with its buffered ranges and is retried by the next normal 60-second
  heartbeat or page load. Any acknowledgement with `terminal` now removes the
  queue entry instead of leaving a terminal entry in localStorage forever.
- Review follow-up (same unit): an HTTP 400/401/403/404/410 refusal now removes
  the queue entry instead of writing a permanent tombstone (which counted
  toward the 100-entry cap and could eventually block every new save); a legacy
  `terminal` tombstone is removed when a reconcile pass meets it; the first
  session no longer repeats the init queue reconcile (`if (hadSession)`), and
  overlapping reconcile passes are serialized, so a page load posts a stored
  entry once. Stored-acknowledgement results now also copy the stored
  `status`/`reason`/`terminal` into the result fields.

Contract: `rejected` + `terminal=true` for outside-timeline and non-live
remainders; `ok` + `terminal=false` + `remaining_ranges` only while the session
is live; a late flush that fits the frozen earned budget stays `ok` and is
persisted; exact duplicate replay still returns the stored acknowledgement.

Tests: `load_tests/smoke/phase08_progress_queue.js` adds deferred-budget,
terminal-removal, terminal-`status=ok`, HTTP-refusal removal, legacy-tombstone
cleanup, single-post-per-load and first-session-no-repeat assertions;
`load_tests/smoke/phase08_heartbeat.py` adds live-partial-retryable,
late-flush-with-budget, non-live `last_heartbeat` refresh, superseded
budget-exhausted terminal, terminal-ack-exact-replay, live outside-timeline
terminal and ended-with-remainder terminal checks.

Verification (disposable PostgreSQL 18 `lms-phase08-hb` on host port 15435,
because 55435 sits inside this Windows session's excluded TCP range, plus Redis
7.4 `lms-phase08-redis` on 56385 and the full chain to leaf `0134`):
`phase08_heartbeat` 20/20 checks, `phase08_progress --contract-only` 15/15,
`node load_tests/smoke/phase08_progress_queue.js`, `node --check`,
`compileall`, `manage.py check`, `makemigrations --check --dry-run`,
`audit_text_encoding` (940 files) and `git diff --check` all pass. Both
disposable containers were removed afterwards.

Corrections to the brief applied here: its replacement block omitted the
`reason = ""` initializer (an `UnboundLocalError` on an empty acknowledgement,
caught by the disposable run), and the superseded-session fixture must zero
`LectureProgress.edge_slack_remaining_seconds`, because the 60-second head
start otherwise absorbs the second report and it is accepted. The ended-request
fixture reports `partial_progress` (some budget still existed before the
request) and is still terminal, so its check asserts that reason. No model or
migration change.

Known limit: a live session whose ranges are budget-deferred still retries once
per normal 60-second heartbeat, not every second; a tab running the old cached
JavaScript against a live budget-exhausted session is bounded by the two-second
server floor until the page closes, and its next non-live replay receives the
terminal answer.

Next safe step: deploy server and static assets together, then confirm the
`/api/progress/heartbeat/` rate falls within a minute and no new session climbs
past a few sequence numbers.

## Quiz hub, attempt definition and policy toggles (2026-11-21)

Task recorded (2026-11-21): students needed a fast way to find every quiz,
split into pending and completed and grouped by course, reachable from the
navigation and from a compact home shortcut without crowding the home page.
An opened-but-untouched quiz had to stop counting as an attempt; a released
answer key for students who never submitted had to be optional; and requiring
every question before submission had to be a default-on toggle.

Implemented:

- New `/quizzes/` route (`student-quizzes`) with `student_quizzes` in
  `student_experience_views.py`. `student_experience/quizzes.py` owns the
  bounded index: readable offerings, published quizzes (all statuses for the
  management preview), one grade/opening/snapshot read per population, and
  `quiz_attempt_status_from` for every row. Pending groups the
  open/in-progress/upcoming/closed-unsolved rows by course in action order;
  completed holds submitted grades with score. `quiz_home_summary` supplies
  the two home counts.
- New shell: `student_next/quizzes.html`, a "Quizzes" nav item, the
  `sn-quiz-shortcuts` pending/completed strip on My learning, and CSS for both
  surfaces. Legacy shell: `quizzes.html`, a navbar "Quizzes" link and the two
  shortcut buttons on `course_view.html`.
- `QuizSettings` singleton (migration `0133_quiz_settings`, depends on
  `0132`): `release_answers_to_unsolved` (default off) and
  `require_all_answers` (default on). Admin page
  `/dashboard/quiz-settings/` (`quiz_settings` view, `QuizSettingsForm`,
  `quiz_settings.html`, Curriculum nav entry, Django admin fallback) uses
  `can_manage_academic_setup`.
- `answers_releasable(grade, mode=...)` now releases the key to a graded
  student always, and to a closed-and-unsolved student only when the toggle is
  on. Web quiz detail (new and legacy shells) and the mobile
  `student_quiz_data` payload use the same rule. The new shell renders a
  read-only release page; the legacy shell reveals the existing
  `sd-answer-reveal` block and changes the closed banner.
- `quiz_attempts._has_answered_question` treats an empty snapshot, `-`, and
  empty structured JSON as unanswered. `reconcile_snapshots` now discards such
  snapshots without creating a Grade, and `submit_answers` rejects an empty
  submission with a translated validation message (caught by `take_exam`).
  `take_exam` re-resolves the quiz state after reconciliation, so an expired
  untouched attempt returns to "Start quiz" while the window is still open.
- `require_all_answers` is passed to both exam forms as `data-require-all` /
  `data-require-all-text`. `student_next/quiz.js` hides the "Submit anyway"
  confirm action while unanswered questions remain; the legacy inline
  submission script does the same for its modal and dialog. Timed auto-submit
  and server-side reconciliation still grade partial answers, as the setting
  help text states.

Verification (fresh disposable PostgreSQL 18 `lms_quizreview`, port 55434,
Redis 56381, full chain through leaf `0133`): `tmp/quiz_index/smoke.py` runs 58
checks, all pass - settings defaults; release off/on and the closed-window
rule; server-side completeness rejection; home and index counts; course
grouping and action ordering; draft exclusion; zero-answer reconciliation
leaving no Grade and the snapshot deleted; partial snapshot grading; empty
submit rejected without losing the snapshot; answered submit graded; new/legacy
pages 200 and rendering the seeded course; home shortcut strip; new exam form
`data-require-all` 1/0; released-answer page and legacy `sd-answer-reveal`
gating; opened-untouched expired attempt returning to Start; admin settings page
read/save; query counts on the seeded page: index 9, home 14, quiz detail 11
(including auth/session). `manage.py check` 0 issues,
`makemigrations --check --dry-run` no changes, `audit_text_encoding` 935 files,
`node --check quiz.js`, `msgfmt -c`, `compileall`, and `git diff --check` pass.

Review pass (2026-11-21): management preview status moved to the shared
`management_quiz_status`; the index uses `active_enrollment_scope` /
`can_write_offering_from_scope` instead of duplicating the write predicate;
the index is capped at 2,000 rows and no longer runs an unused question-count
query; the batch reads narrow grades to `quiz_id`/`total_grade`, openings to
their window and snapshots to `deadline_at` so answer payloads never load for a
list; dates use `format_human_datetime`; unused context keys were removed.
Answer release now also requires the quiz window itself to be closed, so a
student whose own attempt expired while peers can still take the quiz never
receives the key. The smoke was re-run after these edits on the fresh
disposable database and all 58 checks pass; the review run also caught and
fixed a `gettext` shadowing bug (`status, _ = ...`) before it reached a page.

Known limits/risks: a real Chromium pass (`tmp/quiz_index/browser_merge.py`)
checked 18 behaviours: the home shortcut strip, new pending/completed pages,
release off/on, the exam force-all dialog with its confirm action hidden, no
horizontal overflow at 390px, the seven-item mobile navigation, the legacy
quizzes page, the legacy force-all confirm hidden, and the admin settings page.
The disposable PostgreSQL is not the compose data volume; no migration was
applied to the compose database. The `release_answers_to_unsolved` toggle
defaults off so reopening a quiz never leaks its key; enabling it is an
explicit operator choice. `require_all_answers` is enforced by both the browser
and the web submission path (the server rejects a partial early submit), while
timed attempts still finalize partial answers through the
deadline/reconciliation path. The mobile API does not pass the flag yet, so the
mobile client keeps its own "submit anyway" confirmation; the mobile app was
not exercised against this change.

Next safe step: on a running instance, open My learning, use the new Quizzes
shortcut and nav tab in both shells, then verify the two toggles from
Curriculum -> Quiz Settings.

## App release management 500 (2026-11-21)

Production `GET /dashboard/app-releases/` raised `NameError: name 'settings' is
not defined` at `portal_views.app_release_manage` (the new
`EXPO_PUSH_ACCESS_TOKEN` check). `portal_views.py` used `settings` in the release
page and the release-delete cleanup without importing it. Added
`from django.conf import settings`; no other change.

Verified with Ruff `F821` on `portal_views.py`, `compileall`,
`manage.py check`, and a disposable PostgreSQL/Redis HTTP check: the release
page, `?new=1` inline form and the `?fragment=form` drawer all return 200 as an
admin. No migration or data change.

## HLS cache-key warning and media-gate 401 (2026-11-21)

The production warning `CacheKeyWarning: Cache key contains characters ...`
came from `utils/hls_parser._segments_for_key` using the raw R2 manifest key
(Arabic, spaces, slashes) as the cache key. The key is now
`hls:segments:<sha256>`; existing entries expire naturally within the one-hour
TTL. Verified with a pure check (hashed key regex, LocMem set/get emits no
`CacheKeyWarning`), Ruff, compileall and `manage.py check`.

The `media-gate-refresh` 401 in the same log is the normal three-hour viewing
session expiry. `progressTracker.refreshMediaGate` handles 401/403 by calling
`startSession({refresh: true, forceReload: true})`, which creates and signs a
new session; it is a recovery path, not a playback failure. No code change was
needed.

## Prior task record: curriculum dashboard search routing fix

Task recorded (2026-11-16): searching a course, lesson or quiz dashboard sent the
request to the previously visited dashboard instead of the current one.

- Root cause: `partials/components/aw_filter_bar.html` marked the search input
  `hx-preserve`. HTMX 4 restores a preserved element by id across an
  `hx-select="#page-region"` page navigation, so after visiting Lessons the
  Quizzes page kept the lessons input and its `hx-get`, while
  `hx-include=".filters-fields"` still read the current page's selects. That is
  exactly the reported `/dashboard/lessons/?name=...&academic_year=4&course=&level=&quiz_type=`
  produced from the Quizzes page.
- Fix: removed `hx-preserve` from the shared filter-bar search (it swaps only
  `#table-container`, so it never replaces itself) and documented why. Scoped the
  quiz submission search id to `submission-search-{{ quiz_id }}`, with its label
  and clear action, because that search does replace its own region and must keep
  `hx-preserve`; a shared id restored the previously opened quiz's `hx-get`.
- Files: `management_system/templates/partials/components/aw_filter_bar.html`,
  `management_system/templates/partials/submission_dashboard_content.html`.
  No Python, model, migration, URL or JavaScript change.
- Verification: Chromium run of the real rendered filter bar with the bundled
  `htmx-4.0.0.min.js` and the sidebar navigation contract. With `hx-preserve`
  restored, the search request reproduces the reported URL; with the fix it
  requests `/dashboard/quizzez/?name=test&academic_year=4&course=&level=&quiz_type=`.
  Rendered-template assertions pass (no `hx-preserve` in the shared bar; scoped
  submission ids and URL). `python manage.py check` passes (0 issues) and
  `python manage.py audit_text_encoding` passes (867 files).
- Known gap: PostgreSQL and Docker are not running in this environment, so no
  HTTP smoke against live dashboard data was possible; the browser proof used
  the real template output served by a local harness.
- Next safe step when returning to this item: confirm on a running instance by opening Lessons, using the
  sidebar to open Quizzes and searching; the request must stay on
  `/dashboard/quizzez/`.

## Infrastructure scale and operations plan: approved review amendments

Current task (2026-11-17): the user replaced the earlier phase order with one
production release carrying Trains 1-4: Phase 5 runtime settings, Phase 7 edge
gate shipped dormant, Phase 8 progress/attendance, and Phase 8 Task 5 direct
R2 uploads (Train 4 provider enablement is also in scope; Cloudflare access is
an operator gate). The user instructed: implement everything needed to reach
those trains without waiting for infrastructure. The primary commits locally
and the user pushes and runs `deploy/blue_green_deploy.sh`; no push, deploy or
production migration is performed here. The plans' prerequisite gates are
waived for this release by that explicit instruction and the waiver is recorded
here, not silently dropped.

### Signup direct-upload contract (implemented in `bb6b778`)

Signup was the last Task 5 caller and is now migrated. It already created the
user before uploading documents, so no "applicant pending namespace" was needed:
the capability is minted before the account exists and finalized against the new
`user.pk`.

- `direct_uploads.finalize_direct_upload` accepts `applicant_session`; when set
  it requires `actor_id IS NULL` and a matching `metadata["applicant_session"]`
  and refuses before any provider work otherwise.
- `direct_upload_views.direct_upload_authorize` allows an anonymous request
  **only** for `application_document`, binds it to a hashed session key and
  bounds it with a cache counter (8 capabilities per hour per session). Every
  other purpose still returns 401 for an anonymous caller; a cache outage fails
  open so signup never depends on Redis.
- `SignupForm` routes `identity_front`, `identity_back` and `profile` through
  `direct_document_field`, enforces the required ones in `clean()` against a
  file **or** a capability, and includes the capability in the national-ID and
  passport rules.
- `signup` finalizes the token map with `applicant_session` and merges the
  result into the existing upload loop; `signup.html` opts in to the uploader.
- Check (`tmp/signup_direct/check.py`, transient): missing required documents
  are rejected, capability-only documents are accepted, a national ID still
  requires the back document and accepts its capability, the anonymous authorize
  succeeds for a signup document with an applicant-bound target, and a
  non-document purpose is refused. Re-verified after the change: Django check,
  no migration drift, the direct-upload smoke, the application-document
  vertical, the payment and CSV form checks, and the encoding audit.

Note the JavaScript dependency the migrated callers introduced: publishing an APK
and sending a support-chat attachment now require the uploader script (a plain
form post is refused with a translated message), while every other migrated
caller keeps a working body-file path.

Telegram broadcast is migrated too, which closes Task 5's browser file-byte
paths: the uploader now captures every file of a multi-file picker
synchronously, clears the picker, and appends one `direct_upload_token_<field>`
per file so a multi-value field submits repeatedly. The broadcast view reads
them with `getlist`, finalizes each capability into `Telegram Broadcast/`, and
sets `form.cleaned_data["attachments"]` before the draft is created; the widget
carries the purpose and the template opts in. Check
(`tmp/broadcast_direct/check.py`, transient): the widget is annotated, a
token-only broadcast passes validation, a finalized capability becomes an
uploaded file, and a rejected capability surfaces its error.

Honest limit on Task 5, and the user's ruling (2026-11-17): keep the
no-JavaScript body path **only for signup**, because registration must work on
any browser. Implemented in `a3979de`: every other migrated caller builds its
form without `request.FILES` and refuses a body file through one shared
`body_upload_rejection` rule with an actionable translated message - admin user
edit, application review, missing documents, academic payment, legacy CSV,
historical intake, Telegram reply and Telegram broadcast. `request.FILES` now
appears only in the three signup lines plus the deliberate support-chat
rejection (16 -> 4 references). The plan's stricter "remove every body path" is
therefore satisfied everywhere except signup by explicit product decision.
Anonymous applicant capabilities are bound to a hashed session key at authorize
time and re-homed into `applications/<user id>/<document_type>/` at finalize;
an end-to-end signup POST (form + token + user creation) is still unverified and
is the next check to write.

### Next unit: background upload + persistent applicant attachments (implemented in `c0f263c`)

User request (2026-11-17): upload attachments in the background while the form is
being filled, and keep already-uploaded signup documents when the visitor leaves
and returns, including after a rejected submission. User answers: a **two-hour**
signup window, an explicit **Remove** button, and a cleanup for orphaned
uploads.

Implemented:

- `direct_upload.js` uploads on `change` (background), keeps the capability in
  `sessionStorage` keyed by form action + field, rehydrates the hidden
  `direct_upload_token_*` inputs on load, and only waits for in-flight transfers
  at submit. Each picker gets an injected status line and a Remove button that
  calls the discard endpoint and cleans local state. Multi-file pickers still
  emit one token per file.
- `POST /api/direct-upload/discard/` verifies the same actor or
  applicant-session binding as finalize before expiring the row and deleting the
  staged object; the JS derives the discard URL from the authorize URL when a
  template carries only the latter.
- `APPLICANT_UPLOAD_TTL_SECONDS` is two hours for signup-only capabilities;
  authenticated flows keep the 15-minute upload URL and 30-minute finalize
  grace.
- `direct_upload_tasks.expire_abandoned_uploads` runs hourly on the admin queue
  and sweeps orphaned capabilities and their staged bytes, so an abandoned
  signup cannot leave objects behind indefinitely.
- `base.html`, `admin_panel.html` and `student_next/base.html` supply the
  translated `Uploaded`/`Remove` labels; both msgids already existed in the
  Arabic catalog.
- `phase08_signup_upload.py` gained three checks: the capability lives two
  hours, discard expires it and deletes staging, and a discarded capability
  cannot be finalized. All eight checks pass.
- `phase08_uploader_browser.py` closes the browser gap: with Playwright and
  Chromium it serves the real signup page from `runserver` on the disposable
  database while stubbing authorize, the PUT and discard at the browser boundary,
  so no real storage or network side effect happens. Seven checks pass - the page
  exposes an annotated picker, picking a file uploads in the background, the
  picker shows the uploaded state, a reload restores the capability, the Remove
  control is available after reload, Remove calls the discard endpoint, and
  Remove clears the stored capability.

### Live edge test (2026-11-17): the gate path design does not work as specified

Proved against the live zone with a REAL R2 manifest
(`First Year/Academic Year - 2025-2026/Semester 1/Arts/Lecture - 1/Lecture1_part1_audio.m3u8`,
1421 segments), a local disposable lesson/student, a locally published token and
a temporary rule rewrite. The edge rule was restored to fail-closed afterwards
(`/` and `/g/AAAA.../Audio%20Segments/x.ts` both 403).

Findings, each from a single-variable rule change:

1. **The URL rewrite runs BEFORE the WAF custom phase.** Allowing when
   `http.request.uri.path` starts with `/First%20Year/` returned 200 for the
   gated URL, and allowing when it starts with `/g/<token>/` also returned 200 -
   because after the rewrite that prefix is gone and the negated predicate is
   therefore true. So by the time a custom rule evaluates, the token has already
   been stripped from the path.
2. **`raw.http.request.uri.path` does not carry the pre-rewrite value** here
   either, so the canonical `media_gate.waf_expression` token clause can never
   match. A rule built from it blocks every gated segment.
3. **The `%20` segment wildcard does not match.** A space form
   (`*/Audio Segments/*.ts`) and a `contains()` form were also rejected or did
   not match (`contains` returned provider error 20127).
4. **`media_gate.push_waf_rule` cannot rotate with this credential.** The
   per-rule endpoint returns `405` code `10405` "method not allowed for this
   authentication scheme"; updating the rule through the entrypoint `PUT` works.

Consequences: switching to `edge_gate` today would break all playback, so the
mode must stay `worker`. The design needs one of:

- **(a) token in the query string** - the playlist emits
  `/Course/.../seg.ts?t=<token>`, no rewrite rule at all, and the WAF clause
  checks the query plus `ends_with(path, ".ts")`. This removes the ordering
  dependence entirely and is the recommended fix.
- **(b) keep the path prefix and drop the rewrite**, mapping the bucket so the
  object key already contains `/g/<token>/...` - not possible with R2 keys.
- **(c) a phase that runs before the transform and can block** - Cloudflare does
  not offer a blocking custom rule before `http_request_transform`.

Also to fix regardless: rotation must publish through the entrypoint, and
`waf_expression` needs a predicate vocabulary that this plan accepts.

### Ready to deploy (2026-11-17)

Second whole-suite pass on the tree at `1950b50` (after the payment, CSV,
intake, Telegram-reply and quiz-limit units): `manage.py check` 0 issues,
`makemigrations --check` no changes, all five changed JavaScript files pass
`node --check`, the Phase 7 gate and player contracts pass, the Phase 8 queue,
progress, heartbeat, attendance and direct-upload smokes pass, the Phase 5
session check passes, and the three caller-level checks (payment form, CSV form
plus read cap, application document vertical) still pass. `audit_text_encoding`
passes over 924 files.

Pre-push audit of the 24 release commits (`4b651bc..b84de53`): no `cfut_`
token, no `CLOUDFLARE_API_TOKEN=` value, no `POSTGRES_PASSWORD` value, no R2
secret and no private key in any added line; no `.sqlite3`, `.log`, `runtime/`
or `tmp/` file tracked; `.env`, `.compose.env`, `tmp/`, `runtime/` and `docs/`
all correctly ignored; no added file over 200 KB; and every runtime artifact is
tracked (direct-upload modules, the browser uploader, `deploy/setup_edge_rules.py`,
migrations 0127-0130 and the three new smokes). 64 files changed, 9,324
insertions. Both remotes still resolve to `3273e0d`, so nothing is pushed and
no deploy has happened; signup work is deliberately deferred until it is.

Final whole-suite pass on the tree at `3d6254c` (nothing changed after it):
`manage.py check` 0 issues, `makemigrations --check` no changes, the disposable
database at leaf `0130` and a clean-zero database also migrated 0129 -> 0130,
and all seven smoke tools green - Phase 7 gate and player, Phase 8 queue,
progress contract, heartbeat, attendance/cleanup and direct uploads, plus the
Phase 5 session check. This is the state to push.

The user asked to stop widening scope and ship. This is the deployable set.

- Branch `codex/lms-expansion-aligned`, 15 local commits on top of `4b651bc`,
  nothing pushed and nothing deployed. Latest `6ee7521`.
- Migrations applied by the normal blue/green step: `0127` (MediaGateToken,
  edge_gate choice), `0128` (progress/attendance state, 4 indexes, 5 checks),
  `0129` (DirectUploadAuthorization), `0130` (per-purpose bucket). All are
  additive; old code ignores them, so the pre-switch slot keeps working.
- Server `.env`/`.compose.env` additions before deploying:
  `DJANGO_CONN_MAX_AGE`, `NOTIFICATION_REDELIVERY_INTERVAL_SECONDS`, the four
  Gunicorn keys, `MEDIA_EDGE_BASE_URL`, `MEDIA_GATE_PERIOD_SECONDS`,
  `MEDIA_GATE_ALLOW_SHORT_PERIOD`, `CLOUDFLARE_ZONE_ID`,
  `CLOUDFLARE_WAF_RULESET_ID`, `CLOUDFLARE_WAF_RULE_ID`,
  `CLOUDFLARE_WAF_HOST`, and the private `CLOUDFLARE_API_TOKEN`.
- Post-deploy checks: `manage.py media_gate_status` (mode must still read
  `worker`), publish one APK and one support attachment, replace one student
  document, play a lesson and confirm progress saves and resumes.
- Rollback is a redeploy of the previous commit plus a slot switch; the schema
  is additive and the new code paths are inert without the env keys.
- Behavior changes to watch after the switch: heartbeat cadence 60s with the
  new receipt accounting, cached_db sessions, and the APK/support-chat upload
  paths now require JavaScript (a body file is refused there).
- Deliberately NOT in this ship, do not claim otherwise: signup, academic
  payment, Telegram reply/broadcast, historical intake, legacy user CSV and
  quiz JSON still send bytes through Django; heartbeat concurrency and
  replay-after-crash have no database evidence; `edge_gate` is not enabled and
  the allowed path is unproven until a deploy publishes a real token.
- Phase 5 analysis and session evidence (this round, disposable PostgreSQL 18
  plus Redis): the application boots and serves with the new runtime settings -
  `runserver` against the disposable stack returned HTTP 200 for `/login/` with
  a CSRF token and the new `direct_upload.js` included. `load_tests/smoke/
  phase05_sessions.py` then proved the backend contract twice: engine
  `cached_db`, cache alias `default`, the session row present in
  `django_session`, the entry present in Redis, the session still loading after
  the cache entry is deleted (a Redis outage is a performance problem, not a
  logout), and the cache repopulated from the database afterwards. It refuses a
  non-`phase08` database name and removes its fixture. Still unmeasured: total
  PostgreSQL connections under real Gunicorn concurrency for `CONN_MAX_AGE=60`
  (3 workers x 4 threads x two slots plus workers against the default
  `max_connections=100`), which needs the deploy or a load run. Arithmetic for
  that decision (configured values, not a measurement): each Gunicorn thread
  holds at most one connection, so one slot is 3 x 4 = 12; steady state is
  12 + 2 (celery) + 2-4 (media worker, including its audio sibling thread) + 1
  (admin worker) + 1 (beat) = 20, and the blue/green overlap is 24 + 8 = 32.
  PostgreSQL reports the default `max_connections=100` because Compose sets no
  override, so the peak is near 32 percent with roughly 65 connections left for
  deploy migrations, future exporters and headroom; the D8 rule for PgBouncer
  is above 70 percent, so none is needed. If an operator raises the concurrency
  variables, recompute before relying on that headroom.
- Heartbeat integration evidence (disposable PostgreSQL, real
  `apply_progress_heartbeat`, manifest timeline seeded in Redis so no provider
  call happens). The durable tool is `load_tests/smoke/phase08_heartbeat.py`
  (`--confirm-disposable --report`, requires `PHASE08_DISPOSABLE=1`, PostgreSQL
  and a database name containing `phase08`; it refuses otherwise and rolls back
  its fixture). Two consecutive full runs pass nine checks: the first sample
  credits the bounded 15s slack first (`accepted_ranges=[[0,15.05]]`,
  `remaining_ranges=[[15.05,30]]`, `last_sequence=1`,
  `reason=partial_progress`, persisted `merged_ranges=[[0.0,15.07]]`,
  `unique_seconds=15`, `percent=25`), an exact duplicate returns the stored
  acknowledgement, an overlapping second sample credits only the new second,
  an older sequence resyncs instead of crediting, a sequence gap resyncs, the
  persisted percent matches what was credited, and total credit stays inside
  the server-time ceiling. This closes the progress accounting gate for the
  edge path; concurrent-writer contention and a mid-request crash are still not
  simulated.

State at this entry:

- Migrations created and rehearsed on an isolated disposable PostgreSQL 18
  (`lms_phase08_disposable` on 127.0.0.1:55433, separate project/volume):
  `0127_phase07_media_gate_state` (MediaGateToken, edge_gate choice,
  nonempty-token check) and `0128_phase08_progress_attendance_state`
  (attendance policy fields, LectureProgress slack, ViewingSession window/
  receipt/mode fields, 4 indexes, 5 checks) and
  `0129_phase08_direct_upload_authorization` (DirectUploadAuthorization).
  Evidence: clean-zero apply 0001-0129; forward/backward/forward rehearsal of
  0127-0129; 0127 applied in 2.25s and 0128 in 3.41s total on a seeded
  500,000-session, 100,000-progress fixture, so the mutually blocking window is
  a few seconds and no concurrent index creation is required.
  `makemigrations --check` is green.
- Phase 5 implemented: `DJANGO_CONN_MAX_AGE` (default 60, nonnegative,
  `ImproperlyConfigured` otherwise) and `CONN_HEALTH_CHECKS` as top-level
  `DATABASES["default"]` alias keys, never in `OPTIONS` (an earlier
  subagent put them in `OPTIONS`, which psycopg rejects; the primary corrected
  it and verified a real `SELECT 1`). `SESSION_ENGINE=cached_db` with
  `SESSION_CACHE_ALIAS=default`, 7-day cookie unchanged.
  `NOTIFICATION_REDELIVERY_INTERVAL_SECONDS` default 45, inclusive 30..60, used
  only by `refresh-notification-redeliveries`. Gunicorn defaults 3 workers x 4
  threads, timeout 60, graceful 30, keepalive 5, max-requests 2000/200,
  `/dev/shm` temp dir on both web slots. `deploy/setup_env.sh` carries the 17
  new non-secret keys and keeps `CLOUDFLARE_API_TOKEN` in the private `.env`
  only.
- Phase 7 provider state (2026-11-17): the `cdn.bibleinstitute-eg.org` R2
  custom domain is attached to the media bucket and its certificate is
  `active`, so the host serves. Two rules were created with a scoped operator
  token and are live: the fail-closed WAF custom rule (ruleset
  `68ba189cd73b42e39a33cb7f0154bb82`, rule
  `677f06d09c78479a863e4d72cf6ca088`) built from the canonical
  `media_gate.waf_expression`, and the gate-prefix rewrite (transform ruleset
  `85e5458c54264f29926f0c861ff90f8a`). Verified through the public hostname
  with the resolver pinned to a Cloudflare address: `/`,
  `/applications/1/...`, `/Telegram%20Support/...`, `/app-releases/...` and an
  unknown gate token all return **403**, so private prefixes are not exposed by
  the new domain. The rule currently carries a random placeholder token, so the
  gate fails closed until the application publishes its first real pair; the
  rotation task `PATCH`es that rule by id. Free plan has no `regex_replace`, so
  the rewrite uses `substring(http.request.uri.path, 19)`; keep
  `media_gate.TOKEN_RE` and that offset in step. The ids and
  `MEDIA_EDGE_BASE_URL` are recorded in the local ignored `.env`
  (`CLOUDFLARE_ZONE_ID`, `CLOUDFLARE_WAF_RULESET_ID`,
  `CLOUDFLARE_WAF_RULE_ID`, `CLOUDFLARE_WAF_HOST`). Still open: the allowed
  path can only be proven after a deploy publishes the first token; `edge_gate`
  mode is still not enabled; and the operator token was pasted into chat, so it
  must be revoked. Cache rule and rate-limit rule are now created too: cache
  ruleset `03e39eab4b6240d1a788bef26bf4f529` (edge TTL 86400) and rate-limit
  ruleset `e62dcd2113ba4e7abbf8f2856633b819` (300 requests per 10 seconds,
  block 10 seconds). Free plan counts rate limits per colocation, so
  `cf.colo.id` is a mandatory characteristic and the effective ceiling is per
  IP per colo - record that before promising a global per-IP ceiling. A
  regression pass after both rules still returns 403 for `/`,
  `/applications/...`, `/Telegram Support/...` and an unknown gate token.
- Phase 7 server side: `media_delivery_mode.effective_segment_delivery_mode`
  now reads the stored row before falling back to `CLOUD_WORKER`, so
  `edge_gate` survives Phase 10's removal of `CLOUD_WORKER`;
  `media_gate.rule_matches_publication` compares the committed row, not the
  cached pair; `mobile_api.media_session` pins mobile sessions to `worker`/
  `direct_r2` and never stores `edge_gate`; new read-only
  `media_gate_status` command. Rotation/publish/cache-on-commit and the
  `/gate/` route were already present. Production mode remains `worker`, so
  all of this is inert.
- Phase 8 fixes applied by the primary: `saved_prefix_ack` now reports every
  unconfirmed suffix after a gap and bounds itself by fragments instead of
  dropping later ranges; `unique_seconds`/`calculate_percent` use exact
  centisecond and decimal math so an exact 80 percent is complete;
  `_fit_acknowledgement` trims an oversized acknowledgement inside the 16 KiB
  bound instead of raising after the progress save (the now-unreachable
  `ack_too_large` mappings were removed); the cleanup dry-run reports exact
  backlog counts while the scheduled worker keeps bounded sampling; the
  attendance report renders an em dash instead of `None` for rows without
  online facts. `phase08_progress.py --contract-only` gained three checks
  (all unconfirmed suffixes, exact percent boundary, bounded acknowledgement
  fitting) and passes.
- Phase 8 Task 5 partial: `direct_uploads.py` owns the capability, staging and
  validate-then-publish rules with one hard-limit table; `direct_upload_views.py`
  exposes `/api/direct-upload/authorize/` and `/api/direct-upload/limits/`;
  `static/js/direct_upload.js` performs authorize -> PUT -> hidden
  `direct_upload_token_<field>` inside the ordinary form POST;
  `partials/app_release_form_fields.html` is the first migrated caller (APK,
  500 MiB, private staging, published under `app-releases/`). The staging
  prefix is `direct-upload-staging/`, which the Phase 7 expression already
  denies. Support chat is migrated too (`82c0c63`): the composer authorizes,
  PUTs and posts only the token; `send_student_message` accepts a finalized key
  plus its validated spec and rejects a body file combined with a capability;
  `record_finalized_attachment` deletes the object when the row cannot be
  created. Admin document replacement is migrated (`8da6390`): the user profile  and application review forms annotate their pickers through
  `forms.direct_document_field`, and `finalize_application_documents` validates
  the stored bytes with `validate_application_file`, builds the private webp
  preview from those same bytes, and hands the keys to
  `stage_application_documents(finalized=...)` so nothing is uploaded twice.
  **Not migrated yet**: signup, Telegram broadcast and quiz JSON. Do not claim
  Task 5 complete. Quiz JSON needs no R2 staging: the picker reads the file into
  a text field that is posted with the quiz form and parsed by the canonical
  `parse_quiz_import`, so there is no file-body path to remove. The real defect
  the plan named - the client allowing 2 MiB while `MAX_PAYLOAD_BYTES` is
  512 KiB - is fixed: both quiz views pass `quiz_import_max_bytes` from the
  server constant, the import panel carries it, and the client reads it instead
  of hardcoding a larger number. Telegram admin reply is migrated: the composer
  carries
  `direct_upload_token_attachment`, the view materializes the stored bytes into
  an uploaded-file object **before** form validation (the form's own rule is
  "text or one attachment", so injecting afterwards would have rejected a
  token-only reply), and the existing reply service receives an ordinary file.
  Telegram broadcast stays on the body path on purpose: its composer accepts
  multiple attachments, and the shared uploader produces one capability per
  file input, so a partial migration there would upload only the first file.
  Historical intake is migrated: the view accepts either
  the browser file or `direct_upload_token_intake_file`, finalizes the
  capability, reads the stored bytes through the same bounded helper (10 MiB
  cap) and hands the existing parser, preview and durable intake job an ordinary
  uploaded-file object, so the intake contract is untouched. Legacy user CSV is
  migrated: `CSVUploadForm.csv_file` became `required=False` with the requirement enforced
  in `clean()`, and the view finalizes the capability then reads the stored
  bytes through the new bounded `read_finalized_object` helper (2 MiB cap) before
  the existing parser and durable job run unchanged. A focused check confirms
  the CSV-less submission is rejected while capability-only and body-file
  submissions pass, and that the read cap refuses an oversized object.
  Academic payment is migrated too: `AcademicPaymentForm.payment` became
  `required=False` with the requirement enforced in `clean()` against either a
  file or `direct_upload_token_payment`, the view finalizes the token through
  the same helper, and a focused check confirms a receipt-less submission is
  rejected while both the capability-only and body-file submissions pass.
  Legacy student layout stays supported (user instruction, 2026-11-17): the
  uploader script loads in all three shells (`base.html`, `admin_panel.html`,
  `student_next/base.html`), and both the legacy `profile.html` missing-document
  and payment forms carry `data-direct-upload` alongside their `student_next`
  counterparts, so legacy students keep working unchanged. Next-caller
  constraint discovered: `SignupForm` declares `identity_front` and `profile`
  as `required=True` and makes `identity_back` conditionally required, so those
  fields must become `required=False` with a `clean()` that accepts either the
  file or `direct_upload_token_<field>` before the view can finalize; the
  admin/profile/payment forms are already `required=False`. Also: the document
  file inputs are not written out literally in the templates - the only
  template that mentions `identity_front` renders the stored key, not a picker -
  so the picker annotation comes from the form widgets (`direct_document_field`
  in `forms.py`) plus one `data-direct-upload` attribute on each page's
  `<form>`; do not look for literal `<input type="file" name="identity_front">`.
  Any HTMX form must keep the uploader's `requestSubmit` follow-up, because
  `form.submit()` would bypass HTMX and force a full reload.
- Arabic catalog: complete for this release (`64ab3f5` plus the queue fix in
  this round). 53 entries were appended for the gate diagnostics and admin
  form, the bounded cleanup output, the direct-upload limits/errors, the four
  progress-queue states and the remaining untranslated labels. `msgfmt -c` is
  clean and reports 4152 translated messages with none untranslated or fuzzy;
  `msgattrib --untranslated` emits no file. Regression found and fixed: the
  earlier restore-from-HEAD to avoid `makemessages` reference churn dropped an
  uncommitted catalog entry ("This browser could not save progress for later.
  Keep this page open until it syncs."), which `phase08_progress_queue.js`
  caught. Lesson: never restore the catalog from HEAD while uncommitted
  translations exist; copy the working tree first.
- Evidence added after the first release commit (`51098ab`): full-mode
  `phase08_attendance_cleanup.py` passes on the disposable PostgreSQL - online
  attendance policy fields, 7/14-day score boundaries, grouped online
  attendance for 3 students in 3 queries, and bounded cleanup preserving
  active/replayable sessions and progress history. Its forward-migration guard
  now inspects `information_schema` columns instead of one migration filename,
  because the Phase 8 migration was split into `0128`. Full-mode
  `phase08_progress.py` proves the isolated connection but NOT the 100-request
  concurrency, replay-after-crash or superseded-window scenarios the plan
  requires; those remain open.


- Current implementation focus: Cloudflare edge-gated HLS delivery with a
  PostgreSQL-published current/previous token pair, Redis in the user's Docker
  stack as the short-lived cache, an authorized refresh endpoint, and bounded
  web/iOS player refresh. No D1 or Cloudflare-hosted Redis is used. The explicit
  Cloudflare `Bible` connection is the correct account: active zone
  `bibleinstitute-eg.org`, R2 bucket `lecture-storage`. Read-only inspection
  found no `cdn.bibleinstitute-eg.org` DNS record, Worker route, custom R2 domain
  or relevant edge ruleset; `r2.dev` is disabled. No Cloudflare resource was
  changed. The private token is never requested in chat.
- Phase 7 local source is partial in the current dirty checkout: token model,
  rotation module/task, manifest builder and authorized refresh route exist;
  player refresh, status command, migration and phase smoke are incomplete.
  `lesson_media.js` uses Video.js/VHS plus native HLS, so implementation must
  use that installed player seam, not add hls.js. Phase 7 is offline-prep only;
  acceptance gates remain open.
- Migration safety preflight: `.env` names `SQLITE_SOURCE_PATH=db.sqlite3`,
  but that file is absent at the repository root. `POSTGRES_HOST=postgres` is
  not reachable from the host, and Docker shows only the unrelated
  `sukun-review-c049a734` PostgreSQL container. Do not add/apply the forward
  migration until the SQLite source/verified backup and actual migration state
  are established. No existing container or volume was touched.

- User runtime instruction (2026-11-17): run local application, database and
  supporting service runtimes in Docker, with runtime-dependent checks in the
  matching container environment. Use explicitly isolated disposable resources;
  do not connect checks to existing/shared containers or real data volumes.
  Host-specific SSH/systemd/TLS validation stays on a disposable Linux VM when
  the phase requires it. Apply this to the next PostgreSQL validation attempt.

- Phase 8 preflight: Django settings select PostgreSQL, but host-side
  `manage.py showmigrations` fails because the configured Compose hostname
  `postgres` is not resolvable from Windows. `docker ps` shows only the
  unrelated `sukun-review-c049a734` PostgreSQL container; it was not touched.
  Active/applied migration state and required baseline counts are unknown.
  Do not run migrations until an isolated LMS PostgreSQL target and the
  required backup/count evidence are available.
- Superpowers execution is inline per user instruction. The installed skill
  package has no `task-start` or `task-done` scripts; use its `task-brief`
  extractor and maintain the plan ledger manually. Do not create a branch or
  worktree. No subagents are used.
- The phase dependency gates are not being waived: local code preparation may
  proceed, but Phase 8 remains incomplete until Phases 1-7 and its own real
  PostgreSQL/Redis/provider/browser validation pass. Existing staged cache
  deletions and unrelated working-tree edits remain untouched.

- Phase 1 status: local implementation prepared; full gate is open pending a
  disposable Linux host and operator ACME/SSH evidence. The user-selected order
  is recorded above. Source inventory found
  no host bootstrap or repository-owned TLS renewal job. Existing deployment
  scripts consume `NGINX_TLS_CERT_DIR/fullchain.pem` and `privkey.pem`; preserve
  those mount paths and keep Phase 1 changes outside application Compose/Nginx
  files.
- Phase 1 unit status: bootstrap and local input/idempotency checks passed on
  Debian 12 and Ubuntu 24.04. SSH apply/rerun, per-device login and console
  recovery are implemented but await a disposable VM. TLS hook and isolated
  fixture are implemented; the fixture awaits Linux `flock` and a disposable
  Docker host. Existing ACME client, timer owner and renewal event remain
  unknown. The user confirms an Nginx certificate is already available; no
  certificate or private-key contents were requested. Phase 2 has not started.
- Phase 8 Task 1 files currently changed: `management_system/models.py`,
  `management_system/media_delivery.py`, `management_system/progress_activity.py`,
  `management_system/utils/progress_merge.py`, and
  `load_tests/smoke/phase08_progress.py`. Result payloads now support exact
  persisted-ack replay; web and mobile both call the shared result serializer.
  Model/session contracts and centisecond range behavior pass contract-only
  assertions. No migration or database integration has run. The smoke's
  `--contract-only` output explicitly does not claim database validation.
- Phase 8 Task 3 files: `management_system/static/js/alpine/components/progressTracker.js`,
  both base templates, both lesson player partials, the Arabic catalog and the
  focused Node smoke. Queue keys bind student/lesson/part/original session;
  pending payloads persist before fetch, old sessions reconcile across lesson
  navigation, only confirmed ranges are removed, and uncredited active time is
  not replayed. Both player shells expose translated pending/storage/limit/
  terminal/account/activity status. Red/green Node checks cover partial ranges,
  stale resync, replay activity, old-lesson dispatch and template/catalog
  wiring. `node --check`, `manage.py check`, `audit_text_encoding`,
  `compilemessages --locale ar` and `git diff --check` pass. Real cross-browser,
  Web Locks, offline/reload and device behavior remain unverified.
- Phase 8 Task 4 source files: `management_system/models.py`, `forms.py`,
  `admin.py`, `progress_activity.py`, `utils/reports.py`, `report_export.py`,
  both management report templates, `views.py`, `session_cleanup.py`,
  `attendance_tasks.py`, `management/commands/cleanup_sessions.py`, settings,
  Arabic catalog, and `load_tests/smoke/phase08_attendance_cleanup.py`.
  Online attendance now scores distinct published media parts, requires every
  part at 80% or more, uses the latest part completion, and reports only for
  active online student enrollments. The report helper uses at most three
  grouped queries per 500-student batch; offline scan scores are unchanged and
  completed online enrollments show no score. Session cleanup uses a PostgreSQL
  advisory lease, batches at most 5,000 child rows and 500 parents, preserves
  events/progress, and schedules on the admin queue. Django check, Python syntax,
  report template compilation, Arabic catalog compilation, 903-file encoding
  audit, Task 4 contract smoke, Task 3 Node smoke, and diff check pass.
  Disposable PostgreSQL fixtures, migration state, EXPLAIN, contention/WAL and
  large-backlog behavior remain unverified. The full smoke refuses the current
  database name because it lacks the `phase08` marker; `makemigrations --check
  --dry-run` also cannot resolve host `postgres` and proposes 0127 for Phase 8
  fields because the prerequisite Phase 7 migration 0127 is not present. Do not
  create/run the Phase 8 migration until Phase 7 and a verified disposable
  database baseline are available.
- Phase 8 Task 5 direct-R2 upload implementation has not started; Phase 8 is not
  complete.
- Phase 1 files: `deploy/bootstrap_host.sh`, `deploy/renew_tls.sh`,
  `load_tests/smoke/phase01_host.sh`, `load_tests/smoke/phase01_host_remote.sh`,
  `load_tests/smoke/phase01_tls.sh`, `load_tests/compose.tls.yml`,
  `load_tests/local_services/tls/nginx.conf`,
  `docs/current/VPS_MIGRATION_RUNBOOK.md`,
  `docs/current/INFRA_SCALE_PROGRESS.html`, and the Phase 1 row in
  `docs/pending/README.md`. Existing application Compose/Nginx files, models,
  migrations, environment files and real databases were not changed.
- Phase 1 safety details: Docker settings merge existing JSON and do not
  restart an active daemon; APT package installs prohibit removals, and the
  bootstrap stops before package changes when a conflicting Docker package is
  installed. An existing CLI also requires an active, responding local Engine;
  remote smoke does not treat a missing Engine as a pass. SSH confirmation
  uses the effective `sshd -T -C` result and a separate sudo-capable key
  session. An existing differing
  `99-lms-hardening.conf` is rejected without overwrite; identical managed
  config is a no-op. Host test snapshots compare content, inode, mode, owner
  and mtime on managed files. A daemon/data directory without a Docker CLI is
  rejected before package changes, and swap/fstab staging removes the new file
  on ordinary staging failures. Unattended-upgrades clears both origin lists
  before enabling the security-only origin, and the host verifier requires
  exactly one effective security `Allowed-Origins` entry with no residual
  `Origins-Pattern` entries. The inactive `/swapfile` check also rejects a
  dangling symlink. Certificate renewal targets an explicit Compose service,
  validates chain/names/key/expiry, and distinguishes pre-install failure from
  a rollback that restores the previous pair and served certificate. No renewal
  timer was added while ownership is unknown.
- Phase 1 local verification: all five Bash scripts pass `bash -n` in
  read-only Debian 12 and Ubuntu 24.04 containers. Bootstrap dry-run output is
  identical on two runs per OS; help and invalid-key rejection pass. Four
  embedded Python blocks parse; a disposable Python 3.11 helper check passed
  for config merge/preservation, conflicting SSH stanza rejection, malformed
  block preservation and no-op reruns. APT parsed the security-only override
  on both OS images; a Debian 12 `apt-config` check confirms the host smoke
  assertion rejects added `Allowed-Origins` and `Origins-Pattern` entries.
  Final follow-up checks: all five scripts pass Git Bash `bash -n`; an Ubuntu
  24.04 disposable check accepted `apt-get --no-remove`, detected a dangling
  swap link, and rejected added APT origins; Docker Compose `config --quiet`
  passes. `python manage.py audit_text_encoding` passes (878 files), 25 local
  Markdown links resolve, the HTML tracker has ten phase records with
  parseable inline JavaScript, and the whitespace scan found no trailing-space
  hits. Local TLS fixture execution is unavailable because
  Windows Git Bash lacks `flock`; its preflight exits before creating a
  container. `shellcheck` is unavailable and was not installed.
- Phase 1 environment/data evidence: Docker 28.5.1 client/server; existing
  container `sukun-review-c049a734` was only listed. Ephemeral `docker run
  --rm` containers were used for package/config checks and exited automatically;
  no application container or volume, database, provider or host service was
  changed. Debian 12, Ubuntu 24.04 and Python 3.11 test images were pulled for
  disposable syntax/config checks only. A temporary self-check script was removed from the
  workspace after its assertions passed. The temporary synthetic Ed25519 key
  could not be removed from TEMP: automatic command review blocked the explicit
  cleanup command without returning a reason; the user can remove only the two
  listed test-key files in TEMP after checking the path.
- Before Phase 1 implementation, committed the pre-existing application-code
  changes only as `4b651bc` (`Save pending application code changes`). No
  documentation was included. Existing staged `__pycache__` deletions and the
  uncommitted handoff/project-map edits remain untouched.
- Pre-start checks: `python manage.py check` passed under local Django 5.2.17;
  `requirements.txt` pins Django 5.1.4, so this is not target-runtime proof.
  `makemigrations --check --dry-run` reported no changes but could not check
  migration history because host `postgres` did not resolve. `audit_text_encoding`
  passed for 864 files. Three changed JavaScript files passed `node --check`;
  13 changed Python files parsed with `ast`.
- Phase 1 operator gates still need a disposable Debian 12/Ubuntu 24.04 VM,
  device public keys and deploy username, exact repository SSH URL, read-only
  GitHub deploy-key registration, and the existing DNS-01 ACME client/timer
  facts and narrowly scoped credential stored privately. Local preparation is
  complete; ask for these through a private local path or have the operator run
  the documented commands and return sanitized output.
- The phase ledger and progressive tracker are `.superpowers/sdd/phase-01-host-and-tls/progress.md`
  and `docs/current/INFRA_SCALE_PROGRESS.html` (the repo ignores `docs/**`).

- Execution pack: `docs/superpowers/plans/2026-11-16-infra-scale/README.md`
  plus ten `phase-01` through `phase-10` Markdown plans. No new user business
  decision blocks planning. Credentials, disposable Linux/device access,
  provider verification and live observation are explicit later operator gates.
- Source-grounded planning corrections: first-boot proxy maintenance upstream;
  actual overlap deadline rather than deploy-lock timeout; explicit isolated
  named volumes/PG18 data directory; same-backup count reference; tiny local
  fixtures before the full Phase6 harness; proper allowed Phase5infra/Phase9
  query scope. Baseline marks later capabilities pending; final suite requires them.
- G1 amendment A6: forward delivery-choice migration state, lock-before-provider
  publication including bootstrap/drift, DB-failure reconciliation, guarded120s
  test period with30s cache/tick and one300s-maximum TTL. Extend deny coverage
  to all real staging/private roots and correct Cloudflare phase ordering.
- Progress details: earned consumption excludes slack consumption; ended_at
  caps accrual; only latest identical receipt is exact, older sequences resync
  requested ranges without activity replay. Delayed first-time closed-window
  activity is not credited to today. Upload publishes the exact validated bytes,
  including quiz JSON picker512KiB canonical parser limit (old UI2MiB mismatched).
- Planning validation: ten plans plus index (1591 lines) passed the inline Python
  checker for75 local Markdown links/anchors, required headers/tasks/gates,
  unchecked step status, fences, scope restrictions, parent order, G1 HTML and
  superseded contracts. Focused independent source/plan reviews covered all
  ten phases; corrected early TLS fixture dependency, combined-chain backup
  verification and fragmented-acknowledgement bounds (200fragments/16KiB).
  `python manage.py audit_text_encoding` passed (864files), and
  `git diff --check -- IMPLEMENTATION_MEMORY.md` passed at the planning
  checkpoint. Phase 1 local implementation is recorded above; no runtime
  migration/load/restore/provider/device/48-hour acceptance is complete, and
  Phase 1 host/TLS validation remains open.

- Changed documents: `docs/pending/INFRA_SCALE_AND_OPERATIONS_PLAN.md`,
  `docs/pending/G1_EDGE_GATE_IMPLEMENTATION_CONTRACT.md` (new amendment A5),
  `docs/pending/G1_EDGE_GATE_FINAL_PROPOSAL.html`, `docs/pending/README.md`
  and this handoff. No application files, migration, database, .env, provider
  configuration, stage, commit, branch, push or deployment changed.
- User decisions: nightly K2 backups remain; up to one day of lost changes is
  accepted. <=5-minute PostgreSQL recovery is from an intact local chain and
  includes combine/verification/start/data checks; remote recovery is timed
  separately. No continuous WAL archive/PITR requirement.
- Testing stays on the user's PC: disposable isolated PG/Redis/volumes and
  local provider sinks, no real delivery/storage side effects during load.
  Report actual same-PC generator limits and final capacity after every phase,
  including legacy removal. Added correctness/worker/upload/CGNAT scenarios
  and explicit initial per-scenario acceptance thresholds.
- Progress rules: cumulative server-time allowance, one bounded slack per
  student/lesson/part, nonoverlapping evidence windows and atomic progress/
  sequence/receipt writes. Browser retries are account/session-bound with exact
  acknowledgements, partial acceptance and original-window 7-day replay.
  These are required future changes, not implemented runtime behavior.
- Cleanup bounds child rows, transaction duration and task time; no unbounded
  parent cascade. Upload unit covers browser file payloads directly to R2 with
  shared server-owned hard limits displayed in dashboard/pickers. Current
  source has a 500 MiB APK limit and 10 MiB application document limit; do not
  replace them with the old assumed 250 MB proxied allowance.
- G1 final state: direct testing and one-time off-peak edge enablement, followed
  by legacy delivery/selector/config/schema removal after bounded pending
  progress drain. No permanent return-to-worker fallback. Preserve academic
  records and delayed receipts; final forward migrations must remain runnable.
- Added fresh-host prerequisites, effective SSH validation, TLS DNS-01 renewal,
  dual-stack firewall checks, external host availability and Docker API log
  collection. No live replication/dual-writer migration work or new resource
  sizing requirement: old host is down during a move, one steady web slot,
  <=5-minute deployment overlap and off-peak heavy operations as user directed.
- Verification: inline Python documentation checks passed (phases 1-10 in
  order, all 8 selected review decisions, 23 local Markdown links, HTML tag/
  anchor/document-link checks and superseded-rule scan). `git diff --check --
  IMPLEMENTATION_MEMORY.md` passed. `python manage.py audit_text_encoding`
  passed (853 text files). The four pending documents are Git-ignored under
  existing rules; they were edited in place and not force-added. Runtime/load/
  restore/provider acceptance remains unrun and required when its phase executes.
- Next safe step: follow [VPS_MIGRATION_RUNBOOK.md](docs/current/VPS_MIGRATION_RUNBOOK.md)
  on the explicitly disposable VM, return sanitized host/TLS evidence and the
  ACME owner/timer details, then close the Phase 1 gate before starting Phase 2.

## Infrastructure plan section 2 (G1 edge gate): APPROVED plan

Documentation-only. No application code, migration, `.env` value, Cloudflare
setting or R2 object changed.

- The G1 design was approved by the user on 2026-11-16 and consolidated into one
  canonical plan: `docs/pending/G1_EDGE_GATE_FINAL_PROPOSAL.html` (title now
  "approved plan"; the filename stays because the sandbox cannot rename files).
  The earlier review and draft contract are superseded.
- Approved parameters: random 16 character token (`secrets.token_urlsafe(12)`,
  never a timestamp); 30 minute rotation with one grace token, so a leaked link
  lives 30-60 min; Postgres row as the only source of truth with a Redis
  read-through copy (300 s TTL, written after commit); one authenticated
  `/gate/` JSON endpoint returning `token` and `refresh_at`; hls.js `xhrSetup`
  rewrite for seamless web playback; iOS native HLS fallback (manifest refetch,
  swap `src`, seek); one Free rate-limiting rule (300 requests per 10 s per IP,
  block 10 s); a drift check every 5 min that re-pushes and alerts on mismatch.
  No sockets, no SSE, no push for the token; notifications stay on the existing
  Web Push pipeline; presence comes from heartbeats.
- PWA-only decision: no native app, so `mobile_api` and the mobile viewing-session
  channel are out of scope and untouched. iOS still needs the native-HLS fallback
  because WebKit has no MSE.
- `docs/pending/G1_EDGE_GATE_IMPLEMENTATION_CONTRACT.md` was rewritten as the
  implementation appendix: file scope (now includes `views.py`, `urls.py`,
  `progressTracker.js`, `lesson_media.js`), shared functions, rotation state
  machine, gate endpoint, client contract, invariants, per-file instructions,
  operator prerequisites, verification and rollout.
- Superseded files replaced with tombstones (the sandbox cannot delete):
  `docs/pending/INFRA_PLAN_G1_EDGE_GATE_REVIEW.md` and
  `docs/pending/infra_plan_g1_edge_gate_review.html`. The index rows in
  `docs/pending/README.md` now mark the plan as approved and the two files as
  superseded.
- Verification: approved plan HTML parses with zero unbalanced tags (17 sections,
  4 SVG figures), both style blocks brace-balanced, both inline scripts pass
  `node --check`, ASCII-only byte scan clean, `audit_text_encoding` passes (851
  files). A headless render is still impossible here (sandbox denies browser
  launch), so the visual result is unverified.
- Current gates: Phase 8 cumulative plausibility and durable replay replace
  verified-segment evidence; no bitmap table. The shared-zone host is resolved
  as `cdn.bibleinstitute-eg.org`. Phase 8 must pass before the one-time Phase 10
  edge enablement and eventual legacy removal (A5). Old operational choices and
  direct_r2/worker rollback promises are superseded by the parent programme.
- Next safe step follows the sequential infrastructure programme above. The
  later Phase 7 contract still stages at `MEDIA_GATE_PERIOD_SECONDS=120` with
  all acceptance checks; this documentation does not implement or enable it.

## Background jobs page 500 on PostgreSQL (UNION type mismatch)

Reported: `/management/background-jobs/` returned 500 on PostgreSQL with
`ProgrammingError: UNION types text and timestamp with time zone cannot be
matched` from `Paginator(monitored_jobs(**data), PAGE_SIZE)`.

- Root cause: `management_system/job_monitor.py::_projection()` set
  `monitor_next_poll = Value(None, output_field=DateTimeField())`. Django renders
  that as a bare `NULL`, so PostgreSQL's `select_common_type()` resolves the first
  all-unknown UNION pair (`management` + `quiz`, with `media`/`gallery` also
  `NULL`) to `TEXT`; the `announcement` branch's `scheduled_for` (timestamptz) then
  cannot be matched. This was pure SQL typing, not data or permissions.
- Fix: `next_poll = Cast(Value(None), output_field=DateTimeField())`, so every
  non-scheduled family emits `(NULL)::timestamp with time zone` and the UNION
  column stays timestamptz. `Cast` was already imported; no migration, caller,
  template or API change.
- Verification (disposable PostgreSQL 18 in Docker, `lms_probe` on
  `127.0.0.1:55432`, migrations 0001-0125 applied):
  - The pre-fix file reproduced the exact `ProgrammingError` through
    `monitored_jobs().count()`; the fixed file passed 33 checks: every family's
    count/list, default union count and page, `Paginator` page 1 and page 999,
    cross-family `selection`, search/status filters, and a seeded queued
    `Announcement` (`monitor_next_poll` came back tz-aware, `readable_job()`
    produced its Arabic label/phase).
  - HTTP with a real admin session: `background-jobs`, `notification-history`,
    `?family=announcement`, `?page=2`, the announcement detail page and
    `background-job-status-batch` all returned 200.
  - `manage.py check` passed before the fix (and again immediately after) with
    no other changes in these files. `makemigrations --check --dry-run` reported
    no changes. `audit_text_encoding --skip-checks` passed (853 files) and
    `compileall` is clean.
  - A later `manage.py check` run failed on unrelated in-flight edits in
    `management_system/{models,portal_views,urls}.py` made by another session
    during this task; `job_monitor.py` was not involved.
- Known limits: the production Docker stack was not reachable from this
  machine, so the page was verified on a disposable migrated database, not the
  live data volume. The SQL shape is unchanged apart from the typed NULL, so no
  index or plan change is expected.
- Next safe step: deploy/reload the app and open Background Jobs; the page and
  its announcement rows should load.

## Option B HLS segment delivery (302 to 60s R2 presigned URL) with self-healing player

Requested / approved scope:
- Implement Option B (`302` redirects to 60s default Cloudflare R2 presigned URLs via `MEDIA_PRESIGNED_URL_SECONDS=60`) while preserving `CLOUD_WORKER`, `WORKER_RECEIPT_SECRET`, `worker.js`, and `/api/worker/receipt/` (`worker_receipt`), controlled by an admin toggle in Site & Apps -> Media Delivery (`MediaDeliverySettings`) instead of clearing `CLOUD_WORKER` in `.env`.
- Ensure every `.ts` segment fetch in Option B hits Django with a server-HMAC token bound to `(audience, session_id, token_expires_at, segment_key)` so `VerifiedSegmentRequest` is recorded exclusively server-side inside the authorized `GET` segment endpoint and cannot be forged through APIs (`worker_receipt` rejects with `403` when `CLOUD_WORKER` is blank).
- Ensure the web player recovers automatically from segment/manifest/session failures without requiring a full page refresh, and surfaces an inline translated Retry control if retries exhaust.

Changes and decisions:
- `management_system/models.py`, `management_system/migrations/0126_media_delivery_settings.py`, `management_system/forms.py`, `management_system/portal_views.py`, `management_system/admin.py`, `management_system/admin_navigation.py`, `management_system/urls.py`, `management_system/templates/{media_delivery_settings.html,partials/media_delivery_settings_content.html}`, `locale/ar/LC_MESSAGES/django.{po,mo}`:
  - Added `MediaDeliverySettings` (`direct_r2` vs `worker`, cached with `on_commit` invalidation), `MediaDeliverySettingsForm` (rejecting `worker` when `CLOUD_WORKER` is blank), `media_delivery_settings` view (`can_manage_academic_setup`), Site & Apps nav item `Media Delivery` (`/dashboard/media-delivery/`), Django admin registration, and compiled Arabic translations.
- `learning_platform/settings.py`, `.env.example`, `learning_platform/urls.py`:
  - Kept `CLOUD_WORKER` and `WORKER_RECEIPT_SECRET` for legacy Worker mode; added `MEDIA_PRESIGNED_URL_SECONDS` (default `60`, clamped `30..300`) and unprefixed `/media/seg/<str:session_id>/<path:segment_key>` (`media-segment`).
- `management_system/media_delivery.py`, `management_system/views.py`, `management_system/mobile_api.py`:
  - Added `effective_segment_delivery_mode()`, `use_legacy_worker_segments()`, `normalize_segment_key()`, `verify_media_token()`, and `authorize_and_presign_segment()` enforcing active web session ownership (`request.user == session.student`) or active non-revoked `mobile_session`, `session.ended_at is None`, session/token expiry, canonical offering/lesson access (`get_accessible_offering_or_403` + `lesson_is_available`), manifest folder containment, and HMAC digest validation before generating a 60s R2 `get_object` presigned URL and writing `VerifiedSegmentRequest` on `GET` only (never `HEAD`).
  - Updated `build_manifest_playlist()` to consult `use_legacy_worker_segments()`: emits `${CLOUD_WORKER}/media/...` when `worker` mode + `CLOUD_WORKER` configured, or `/media/seg/...` (`direct_r2` mode or blank `CLOUD_WORKER`).
  - Preserved legacy `worker_receipt()` at `/api/worker/receipt/` with constant-time `hmac.compare_digest` secret verification and `session.ended_at is None` check (disabled `403` when `CLOUD_WORKER` is blank; still processes in-flight Worker receipts when `CLOUD_WORKER` is configured). Added `Cache-Control: private, no-store` to manifest, segment `302`, and `401`/`403`/`404`/`503` JSON error responses.
- `management_system/static/js/alpine/components/progressTracker.js`, `management_system/static/js/lesson_media.js`, `management_system/templates/course_detail.html`, `management_system/templates/student_next/partials/lesson_runtime.html`, `management_system/static/css/{app_student,student_next}.css`:
  - Replaced single-shot refresh lockout and 80%-lifetime error sleep with bounded exponential backoff (`2s -> 4s -> 8s -> 15s`, max 5 auto-retries), automatic recovery on `'online'` / tab visibility return, JSON content-type checks on `startSession()`, live timestamp/playing-state preservation across reloads, expanded Video.js/native error recovery (`401`/`403`/`404`/`408`/`410`/`429`/`5xx`/`status 0`/`MediaError` codes `2`/`3`/`4`), and an inline translated `"Retry"` button (`media-recovery-failed`) inside `.media-reload-overlay`.
- Verification & operations note:
  - R2 bucket CORS must allow `GET` and `HEAD` from the LMS origin so browser Video.js/VHS XHR can follow `302` redirects directly to R2.
  - PostgreSQL/Docker is not running locally in this environment; verify against PostgreSQL + R2 CORS before release.
  - Verified on disposable SQLite (`tmp/option_b_verify/smoke.py`) and mocked DOM/VideoJS Node harness (`tmp/option_b_verify/verify_js_recovery.mjs`), plus `manage.py check`, `makemigrations --check --dry-run`, `audit_text_encoding`, `compileall`, and `node --check`.

## Admin and staff access to student_next views

Requested / approved scope:
- Enable `student_next` automatically on student routes for `admin` and `staff` accounts (`role in {"admin", "staff"}`; `moderator` remains excluded) whenever `StudentExperienceSettings` resolves `StudentMode.NEW`, while keeping `/login/`, `/portal/`, `/dashboard/`, and `/profile/<user_id>/` management workflows untouched.
- Grant management read-only access across all Academic Years and Levels, reuse existing `student_next/*` templates, keep filters page-local (`courses` and `my-calendar` only), and omit Support chat and student-only Offline Library.

Changes and decisions:
- `management_system/student_experience/mode.py`, `middleware.py`, `navigation.py`, `render.py`, `context_processors.py`:
  - Included `"admin"` and `"staff"` in `_NEW_MODE_ROLES`, added `is_management_student_view(user)`, kept `StudentExperienceMiddleware._should_redirect` strictly scoped to `role == "student"`, omitted `support` and `offline` from `student_navigation()` for management users, exposed `is_management_student_view` via `student_shell_context()`, and allowed `student_banners` for `student`, `admin`, and `staff`.
- `management_system/utils/student_data.py`, `management_system/student_experience/{learning.py,course.py,quiz.py,calendar.py,profile.py}`, `management_system/views.py`:
  - `build_learning_context()` dispatches `admin`/`staff` to `_management_learning_context(request)` across all years/levels with page-local `year` (defaults to active year), `level`, and `filter` (`all`, `published`, `unpublished`), preserving filters in `pagination_query` and skipping student progress/next-actions/due-soon queries.
  - `student_course_quiz_data(..., include_drafts=...)`, `build_course_workspace_context()`, and `build_quiz_presentation_context()` support `management_preview` / `include_drafts=True` while `take_exam` POST remains forbidden (`403`) for non-students.
  - `student_calendar_data(..., include_management=False)` + `build_calendar_context()` let management switch `?scope=<id>` across up to 50 `AcademicYearLevel` rows without changing the `False` default used by mobile API callers.
  - `ProfileDetail` routes own `/profile/` to `student_next/profile.html` (`show_student_records=False`, hiding student Documents, Payments, and Profile health gaps) while `/profile/<user_id>/` continues rendering management `profile.html`.
- `management_system/templates/student_next/{base.html,courses.html,calendar.html,lesson.html,quiz.html,profile.html,download_app.html}`, `student_next/partials/{learning_list.html,course_workspace.html,lesson_body.html,quiz_questions.html}`, `partials/quiz_review_cards.html`, `partials/components/admin_topbar.html`, `static/css/student_next.css`, `locale/ar/LC_MESSAGES/django.{po,mo}`:
  - Added header `"Admin"` switch in `student_next/base.html` and `"Student View"` item in `admin_topbar.html`; omitted the student `sn-context-strip` on `courses.html` when `is_management_view`; added page-local Year/Level `<select>` filters inside `learning_list.html` and Scope `<select>` in `calendar.html` (preserving query args across pagination and month navigation); hid student-only progress/due-soon/need-help/offline-library/save-offline/documents/payments UI and score rings in `management_preview` / `mode == "preview"`; rendered clean grade pills without `"Under review"` / `"Your answer: No answer submitted"` in `quiz_review_cards.html`; compiled 4 new Arabic translations (`Drafts`, `Student View`, `All academic years`, `Total grade`).
- Verification (disposable SQLite via `tmp/admin_student_view/smoke.py`; PostgreSQL/Docker not available locally):
  - `tmp/admin_student_view/smoke.py`: passed (`ALL_CHECKS_PASSED`, `admin_courses_queries=11` under `DEBUG=True`), verifying `admin` and `staff` login redirect preservation, `/dashboard/` -> `/courses/` link, `/courses/` without student `sn-context-strip`, page-local Year/Level/Drafts filters, HTMX partial updates, published/draft course & lesson previews without progress/save-offline/need-help controls, read-only quiz preview across `open`/`upcoming`/`closed`/`draft` states (`GET` 200 without score ring or student-submission noise, `POST` 403), `/my-calendar/?scope=` preservation, own `/profile/` vs `/profile/<student_id>/`, `403` on `/support/` and `/offline-library/`, `moderator` exclusion, Arabic RTL rendering, legacy mode fallback, and student regression checks.
  - Note: PostgreSQL/Docker was not run in this environment; verify against PostgreSQL in Docker before release.

## Student UI course content cards and full-page lesson navigation

Reported:
- The new student UI (`student_next`) needed separate card containers for lectures/lessons and quizzes (matching the rounded inner row cards and pill badges in the prototype screenshot).
- Pressing a lesson on the course page had to open a dedicated full page (`student_next/lesson.html`) instead of swapping inline into `#display-page`.

Changes and decisions:
- `management_system/student_experience/course.py`: added `_lesson_media_summary()` (loaded `links` via `.only(..., "links")` with zero extra queries) and one bounded `Question` count query (`question_count`) for the visible `<= 20` quizzes.
- `management_system/templates/student_next/partials/course_workspace.html`, `partials/ring.html`: split the single course-content section into two `<section class="sn-card sn-content-card">` containers (Lectures & lessons, Quizzes) with `.sn-section-head` and `.sn-card-body > .sn-content-list`, replaced `.sn-content-label` + `.sn-content-go` with `.sn-pill` status badges, added media summary / question counts, removed inline `#display-page`, changed lesson links to standard full-page `<a href="...">` navigation without `hx-get`/`hx-target="#display-page"`, hid `.sn-course-hero-progress` under `management_preview`, and handled `value=None` in `ring.html` without rendering a bare `%`.
- `management_system/templates/student_next/course.html`, `lesson.html`, `partials/lesson_body.html`, `views.py`: removed `lesson_runtime.html` from `course.html`, rendered `lesson.description` in `lesson.html`, removed the unused `show_nav` / `HX-Target == "display-page"` -> `lesson_content.html` branch in `views.py::view_lesson_details`, and deleted obsolete `student_next/partials/lesson_content.html`. Legacy `course_detail.html` and `lesson_stream.html` remain untouched.
- `management_system/static/css/student_next.css`: styled `.sn-content-card`, `.sn-content-row` rounded cards, `.sn-content-state` icon boxes, mobile pill layout, and `.sn-reading + .sn-lesson-parts` spacing; removed obsolete `.sn-content-group*`, `.sn-content-label`, `.sn-content-go`, `.sn-content-empty-hint`, `.sn-lesson-content`, `.sn-lesson-navigation`, and `.sn-course-page .sn-content-panel` rules.
- `locale/ar/LC_MESSAGES/django.po`, `django.mo`: added `"Lectures and lessons"` -> `"المحاضرات والدروس"` and compiled with `compilemessages -l ar`.
- Verification (PostgreSQL unavailable on `localhost:5432`, so ORM execution against live PostgreSQL was not run):
  - `python manage.py compilemessages -l ar`, `python manage.py audit_text_encoding` (843 text files), `python manage.py check` (0 issues), `python manage.py makemigrations --check --dry-run` (No changes detected), and `python -m compileall management_system/student_experience management_system/views.py` all passed.
  - Focused verification script (`_lesson_media_summary`, EN/AR template rendering of `student_next/course.html` and `student_next/lesson.html`, `TemplateDoesNotExist` check on `lesson_content.html`, legacy template loading, and mocked `view_lesson_details` dispatch under `HX-Target=body#display-page`) exited 0 (`VERIFICATION_ALL_PASSED`).

## Self-hosted Bootstrap and Font Awesome vendor assets

Reported:
- Every external/online frontend script, stylesheet, and font request needed to be downloaded, served from the server, and cached cleanly.

Changes and decisions:
- Audited `management_system/templates/`, `management_system/static/`, `learning_platform/`, `nginx/`, and `worker.js`: the only remaining online frontend script/stylesheet/font dependencies were Bootstrap 5.3.3 (`cdn.jsdelivr.net`) and Font Awesome 6.7.2 (`cdnjs.cloudflare.com`) in `management_system/templates/base.html` and `management_system/templates/admin_panel.html` (`htmx`, `alpine`, `chartjs`, `jsqr`, `pdfjs`, and `videojs` were already vendored locally).
- Vendored SRI-verified upstream assets under `management_system/static/vendor/`:
  - `vendor/bootstrap/5.3.3/css/bootstrap.rtl.min.css` (232,911 bytes), `vendor/bootstrap/5.3.3/css/bootstrap.min.css` (232,803 bytes), `vendor/bootstrap/5.3.3/js/bootstrap.bundle.min.js` (80,721 bytes).
  - `vendor/fontawesome/6.7.2/css/all.min.css` (73,890 bytes) and all 8 `webfonts/fa-*.{ttf,woff2}` files (`fa-brands-400`, `fa-regular-400`, `fa-solid-900`, `fa-v4compatibility`).
- Replaced CDN `<link>`/`<script>` tags in `management_system/templates/base.html` and `management_system/templates/admin_panel.html` with `{% static 'vendor/...' %}?v={{ static_asset_version }}` and dropped `integrity`/`crossorigin`/`referrerpolicy`. Versioned `?v=` URLs receive `expires 7d` + `Cache-Control: public, immutable` in `nginx/default.conf`, while unversioned `../webfonts/*` font fetches from `all.min.css` receive `expires 7d` + `public, max-age=0, must-revalidate`; `service_worker.js` also caches `/static/` on demand for PWA clients.
- Verification (local Django / staticfiles checks; no live Nginx/Docker container run here):
  - `python manage.py findstatic ...` resolved all 12 new vendored files under `management_system/static/vendor/`.
  - `git grep` confirmed zero remaining `cdn.jsdelivr`/`cdnjs.cloudflare`/`unpkg.com`/`fonts.googleapis`/`fonts.gstatic` references or external `<script src>` / `<link rel="stylesheet">` tags in `management_system/templates/`.
  - Rendered `base.html` and `admin_panel.html` in both `ar` (RTL) and `en` (LTR) and served all 12 files through `django.contrib.staticfiles.views.serve` (HTTP 200, `?v=18e7acdebb9c8dd4-45`, zero external scripts/stylesheets).
  - Ran `tmp/htmx_history/harness.py` (7/7), `tmp/quiz_spacing/harness.py` (6/6), and `tmp/submission_detail/smoke.py` (14/14).

## Scheduled notifications, announcement scheduling, Expo push toggle and offline PDF fonts

Reported:
- Scheduled lesson/quiz publishing timing needed end-to-end verification and any gaps closed (unpublishing a future published lesson left pending notifications alive).
- Admin announcements (`Announcement`) needed an optional future `scheduled_for` date/time plus cancellation before dispatch.
- Admins needed an admin-dashboard switch to disable Expo mobile push without disrupting Web Push, Telegram, or the student bell.
- Offline PDF viewer font assets (`standard_fonts/`) needed service-worker precaching parity with the online pdf.js configuration for Arabic/standard PDF rendering.

Changes and decisions:
- Lesson unpublish fix (`views.py::_edit_lesson`): moving an already-published lesson to `draft` or `archived` now calls `cancel_future_lesson_publication_events(saved)`, cancelling pending future `StudentNotification`, `PushDelivery`, and `TelegramNotificationDelivery` rows consistently with `update_quiz`.
- Scheduled announcements (`models.py::Announcement`, `announcements.py`, `forms.py::AnnouncementForm`, `notification_views.py`, `urls.py`, `admin_navigation.py`, `job_monitor.py`, `aw_ui.py`, `notifications_management_content.html`, `learning_platform/settings.py`):
  - Migration `0125_announcement_schedule_and_mobile_push_settings` adds `Announcement.scheduled_for` (`DateTimeField`, nullable), `Announcement.Status.CANCELLED`, `announcement_sched_idx`, and `MobilePushSettings`.
  - `AnnouncementForm.scheduled_for` accepts an optional Cairo local `datetime-local` value validated strictly in the future via `parse_application_datetime`. When set, `send_announcement` stores `scheduled_for` and does not enqueue immediate fan-out; `recover-pending-announcements` runs every 15s and `pending_announcement_ids` selects due `QUEUED` scheduled announcements without waiting for `ANNOUNCEMENT_RECOVERY_GRACE`. `_claim_announcement` refuses rows whose `scheduled_for > now` or status is `CANCELLED`.
  - `cancel_announcement` + `announcement-cancel` POST route (`can_manage_academic_setup`, CSRF, `select_for_update`) cancel `QUEUED` announcements before fan-out starts.
- Expo mobile push switch (`models.py::MobilePushSettings`, `admin.py`, `mobile_push_queries.py`, `mobile_push.py`, `notification_redelivery.py`, `portal_views.py`, `app_release_manage_content.html`):
  - `MobilePushSettings` singleton (`expo_push_enabled`, default `True`) managed from `Site & Apps -> App Releases` (`app-release-manage` POST `push_policy=1` and `/admin/`).
  - `is_expo_push_enabled()` gates `mobile_push._configured()` so `dispatch_due_mobile_push` and `process_mobile_push_receipts` become no-ops when disabled, and `expo_push_toggle_enabled()` stops `notification_redelivery` from queueing `PushDelivery` rows while keeping Web Push, Telegram, and in-app inbox active.
- Offline PDF standard fonts (`templates/pwa/service_worker.js`):
  - `PRECACHE_URLS` now precaches all 14 files under `vendor/pdfjs/3.11.174/standard_fonts/` using unversioned paths matching `window.pdfViewerAssets.standardFontDataUrl` so `caches.match(request)` hits offline.
- Arabic translation catalog (`locale/ar/LC_MESSAGES/django.po`, `django.mo`): updated with the 16 new UI/validation strings and compiled via `compilemessages`.
- Verification (disposable SQLite via `tmp/` harnesses; PostgreSQL/Docker/Redis unavailable offline):
  - `tmp/scheduled_notifications/harness.py`: 34/34 checks passed (quiz/lesson opening scheduling across inbox/Telegram/mobile/web push, immediate lesson without `opening_date`, admin `quiz-create` and `lesson-create` HTTP POSTs, HTTP `lesson-update` unpublish cancellation, moving future date cancellation, scheduled `Announcement` HTTP create/hold-before-due/recovery-and-fanout-after-due/HTTP cancel, `app-release-manage` HTTP Expo push flag off/on blocking `PushDelivery` & receipts while keeping Web Push/Telegram/inbox, and `/service-worker.js` unversioned `standard_fonts/` precache check).
  - Re-ran existing harnesses: `tmp/offline_pdf/harness.py` 15/15, `tmp/pdf_quiz_filters/smoke.py` 27/27, `tmp/telegram_digest/smoke.py` 24/24, `tmp/submission_detail/smoke.py` 14/14, `tmp/pwa_save_media/smoke.py` 16/16, `tmp/htmx_history/harness.py` 7/7, `tmp/quiz_spacing/harness.py` 6/6.

## Offline lesson PDFs open inside the installed app

Reported: lesson PDFs had to be saved like audio and then opened only inside
the app while offline. Saving already worked (`pwa_save_media` stores the PDF
as an encrypted blob), but opening used an `<iframe src="blob:...">` plus an
"open file" link with `target="_blank"`, so on phones the document went to the
device PDF viewer or a new tab and the reader could fail on a blank frame.

- `static/pwa/offline-library.js`: a saved document is decrypted into memory and
  rendered page by page on a canvas by the vendored pdf.js reader, with in-viewer
  previous/next controls and a page counter. There is no blob URL, iframe, new
  tab or `target="_blank"` link for documents; `closeViewer()` cancels the render
  and destroys the document so the decrypted buffer is released. Audio keeps its
  existing `<audio>` path.
- `templates/pwa/offline_library.html` loads
  `static/vendor/pdfjs/3.11.174/pdf.min.js` and supplies
  `window.pdfViewerAssets` (worker, cmaps, standard fonts).
- `templates/pwa/service_worker.js` precaches `pdf.min.js` and
  `pdf.worker.min.js` with `pwa_version` and serves `/static/` cache-first, so
  the reader itself is available offline; images, CSS and the library script
  keep the same on-demand refresh.
- `static/pwa/pwa.css`: `.pwa-pdf*` viewer styles replace the removed iframe and
  open-link rules.
- `views.lesson_document` keeps `allow_unpublished=True` (management only inside
  `resolve_media_link`) so the lesson editor can still preview a draft PDF; the
  endpoint is otherwise restricted to `allowed_types=("book",)` and streams the
  same-origin document.
- Verification: `tmp/offline_pdf/harness.py` 15/15 - saves the PDF through
  `PWALibrary.save`, registers the real service worker, reloads with the network
  forced offline, opens the item and asserts a rendering canvas (11585 dark
  pixels), "Page 1 of 2" -> next page re-renders, no iframe, no link, no popup,
  and the document is released on close.
  `tmp/pwa_save_media/smoke.py` 16/16 (PDF bytes, attachment name, media header,
  413/403/404/503 paths, audio unchanged) and `tmp/pdf_quiz_filters/smoke.py`
  27/27 still pass. `manage.py check`, `makemigrations --check --dry-run`,
  `compileall`, `audit_text_encoding`, `node --check` (including the rendered
  service worker) and `git diff --check` are clean.
- Known limits: cmaps (169 CJK files) are not precached; `standard_fonts/`
  (14 files) are precached on install without query strings to match
  `standardFontDataUrl`. iOS Safari and a real device were not exercised
  (no runnable stack), and no PostgreSQL, Redis, or live Telegram bot was used.

## Support digest media, quiz spacing, submission detail and HTMX history

Reported: support alerts arriving in Telegram showed only text instead of the
student's image/audio; the MCQ answer rows in the quiz editor had no spacing;
the admin submissions view was broken; modal buttons stopped responding after
HTMX navigation; all admin POST actions needed a readable audit.

- `telegram/support.py`: `send_support_digest` now delivers one attachment
  through `_send_digest`. A Telegram-hosted attachment reuses its
  `telegram_file_id`; a website upload has no file id, so its bounded private
  bytes are read from `TELEGRAM_R2_BUCKET_NAME` and re-uploaded as an
  `InputFile`. The digest text becomes the caption (truncated to
  `CAPTION_MAX_LENGTH`). A rejected media endpoint retries the same bytes as a
document and any other failure still sends the text digest, so an alert is
  never lost. The support bucket has no media-bucket fallback.
- `static/css/admin_workspace.css`: `.mcq-choices` is a column flex list with an
  8px gap and collapses when empty, so stacked answer rows are separated in both
  the server-rendered and `buildChoiceRow()` editors.
- `views.submission_user` (GET) answers through `render_page(...)` with
  `partials/submission_detail_content.html` instead of a bare `render()`. The
  row button targets `#display-page` and selects `#page-region`; the detail page
  previously returned the whole shell, so the swap found no region and the row
  appeared to do nothing. `page_region_breadcrumbs=False` keeps the full page
  and the fragment consistent (the template renders no breadcrumbs).
- `partials/page_region.html` and `admin_panel.html` mark `#page-region` with
  `hx-history-elt`. HTMX 4 restore requests carry no `HX-Request` header, so the
  server answers with the full page; without the marker the runtime replaced the
  whole `<body>`, dropping the head scripts (`admin_shell.js`, Alpine) and every
  cached shell reference, which left the confirmation modal and drawer dead
  after Back/Forward.
- Audit report: `docs/current/ADMIN_POST_ACTIONS_2026-11-13.md` lists all 76
  POST-capable admin routes with gate, effect and control, generated by
  `tmp/admin_post_audit/inventory.py` and `tmp/admin_post_audit/facts.py`.
- Verification (no database needed): `tmp/telegram_digest/smoke.py` 23/23
  (file-id reuse, R2 re-upload, voice endpoint, document fallback, oversize and
  provider failures, unsupported types, caption truncation);
  `tmp/quiz_spacing/harness.py` 6/6 browser measurements (block layout 0px ->
  8px gaps, 8px input/button gap, empty list hidden);
  `tmp/submission_detail/smoke.py` 14/14 (render_page contract, context, and a
  rendered `#page-region` carrying the review form and no shell);
  `tmp/htmx_history/harness.py` 7/7 (shell script runs once with the marker, the
  rail and modal survive, confirmations still record after Back).
  `manage.py check`, `makemigrations --check --dry-run`, `compileall`,
  `audit_text_encoding` (841 files), `node --check` and `git diff --check` clean;
  `tmp/pdf_quiz_filters/smoke.py` still 25/25.
- Known gaps: the history restore replaces only `#page-region`, so the rail's
  active highlight can lag after browser Back until the next navigation; the
  student shell (`student_next/base.html`) has no `hx-history-elt` because its
  navigation targets `#display-page` inside page templates, and no runnable
  stack was available to verify a student-side change. Nothing here was
  verified against PostgreSQL or a live Telegram bot.

## Secure lesson-PDF streaming and quiz dashboard filters (13 November 2026)

Reported bug: opening a lesson PDF handed the browser a presigned R2 URL, so
the reader fetched the document straight from object storage instead of the
app authorizing and streaming it.

- `stream_lesson` and `media_delivery.resolve_book_url` are removed. The book
  link in `view_lesson_details` now reverses `lesson-document`
  (`offerings/<offering>/lesson/<lesson>/<file_index>/document/`).
- New `views.lesson_document` (GET-only) authorizes through the canonical
  `resolve_media_link(allowed_types=("book",))`, so the published and
  availability gates apply, then reads the object with `open_book_document`
  (bounded Range) and streams it from the app origin with
  `Content-Disposition: inline`, `Accept-Ranges`, `X-Content-Type-Options:
  nosniff`, `Cache-Control: private, no-store`. Forbidden/not-found/invalid/
  unavailable map to 403/404/400/503 and an unsatisfiable range to 416.
- `static/js/lesson_media.js` passes `viewer.dataset.url` to pdf.js directly
  (pdf.js sends same-origin credentials) - no JSON hop and no storage URL.
  The PWA save path already streamed through `pwa_save_media`; it is unchanged.
- Quizzes dashboard filters: `admin_tables.content_scope(..., view=...)`
  normalizes the new `level` (`Level.ordering`, validated against stored rows)
  and `quiz_type` (`QuizType.code`, validated against `QUIZ_TYPE_CODES`) for the
  quiz view only, and `quiz_queryset` applies both predicates. Counts, sorting,
  signed bulk selections and durable quiz jobs therefore see the same rows.
  `views._quiz_content_filter_fields` adds the two selects to the shared
  `aw_filter_bar`; option labels match the existing Quiz Type column
  (`name_en`) and level labels use `Level.display_name`.
- Verification: `manage.py check` clean, `makemigrations --check --dry-run` no
  changes, `compileall` and `node --check` clean, `audit_text_encoding` passed
  (840 files). `tmp/pdf_quiz_filters/smoke.py` runs 25 checks: route reversal,
  streamed bytes/headers/range/closed body, 206 response, 403/404/400/503/416
  mapping, no object-store URL in the response, compiled filter SQL for the
  level/quiz-type predicates, and the rendered filter bar selects/selected
  options. The four filter labels already exist in the Arabic catalog.
- Not verified: no PostgreSQL or Docker engine was available (`Docker Desktop`
  did not start its VM and local SQLite migrations are blocked by the pgcrypto
  guard in migration 0053), so a live lesson-PDF open, filter clicks and
  `EXPLAIN` were not run. Next safe step with the dev stack up: open a book
  lesson and confirm the network panel shows only same-origin `document/`
  requests (with 206 ranges) and no `r2`/presigned host, then apply both quiz
  filters and check the row count matches the tab counts.

## Quiz edits only re-announce real scope changes (11 November 2026)

Editing a published quiz used to bump `Quiz.publication_event_version` and
re-schedule opening events whenever any copied fact changed (name, quiz type,
total grade, opening date, closing date, duration), so fixing a typo pushed a
new notification to every enrolled student.

- `student_notifications.classify_quiz_announcement_change` is now the one
  rule. It returns `reannounce` for a different course offering or a closing
  date extended at minute precision, `withdraw` for a shortened or moved
  window, and `refresh` for name/type/total-grade/duration edits. Minute
  precision matters: the admin form submits `%Y-%m-%dT%H:%M`, so a stored
  timestamp with seconds must not read as a shortened window.
- `update_quiz` (`views.py`) bumps the publication version only on a publish
  transition or `reannounce`; publishing still schedules, unpublishing still
  cancels, `withdraw` cancels quietly, and `refresh` calls
  `refresh_pending_quiz_event_snapshots`, which rewrites only the queued
  `title_ar/body_ar/title_en/body_en` of future, uncancelled events in bounded
  batches. No new `StudentNotification` row, no push, no key change.
- The queued text keeps its own `effective_opening_at`/`effective_closing_at`
  window, so a refresh never rewrites the window or the idempotency key.
- The quiz create form already defaults the duration to `0`
  (`create_quiz` context `duration_minutes: 0`, template
  `default_if_none:0`, model `default=0`); verified in the browser and left
  unchanged.
- Verification (`tmp/quiz_notify/smoke_quiz_notifications.py`, disposable
  PostgreSQL 18 on port 55449): 37 checks, all passing - rename and duration
  edits create no rows and keep the three pending events with refreshed text;
  extending the closing date, moving the offering and republishing each bump
  the version and add one event per student; shortening withdraws the pending
  events without adding rows; the create form renders `value="0"`. Browser
  pass on the create and update pages (including structured questions):
  duration `0` on create, no console errors.

## Shared graded-answer review for students and management (11 November 2026)

The management quiz-submission page used to render the legacy exam markup
(`questions_rendering.html`) while a new-UI student saw the graded review
cards, so an administrator reviewing a submission did not see what the
student saw.

- `management_system/templates/partials/quiz_review_cards.html` is now the one
  review implementation. `student_next/partials/quiz_questions.html`
  (`mode == "view"`) and `partials/submission_detail_content.html`
  (`submission_user`) both include it, so per-question verdicts
  (Correct / Partially correct / Incorrect / Under review), awarded/points,
  given answer, correct answer and structured answer lists are identical on
  both surfaces.
- The partial takes one optional flag, `review_can_grade`. When set it also
  emits the hidden `questions[n][id]` and the `questions[n][manual_grade]`
  input, which is still the `unpack_quiz_form` / `submission_user` POST
  contract. The student page passes nothing and renders no grading control.
- Styles moved out of `static/css/student_next.css` into
  `static/css/quiz_review.css`, loaded by `student_next/base.html` and by
  `submission_detail.html` (`{% block style %}`). `.sn-review-embed` bridges
  the `--sn-*` tokens to the `--aw-*` workspace palette, so one rule set
  serves both shells; pills are re-styled only inside the embed.
- Dead `.sn-review`, `.sn-review-row`, `.sn-review-num`, `.sn-review-points`,
  `.sn-review-warn` and `.sn-review-explanation` rules (no template used them)
  were deleted rather than moved.
- Management can now correct an auto-graded question too, because every card
  carries a grade input; the POST handler already validated `0..question.grade`
  and recomputed `Grade.total_grade`.
- Verification (`tmp/quiz_review/`): 23 checks against disposable PostgreSQL
  18 on port 55445 - both pages render 6 identical review cards, the legacy
  `sd-q-card` markup is gone, grading fields exist only on the management page,
  and a correction moved the MCQ to 0, the written question to 4 and the quiz
  total to 13. Browser pass on the same database: 6 cards each, computed styles
  applied in both shells, no console errors; screenshots in
  `tmp/quiz_review/shots/` at 1280 and 390 width. `manage.py check` clean,
  `makemigrations --check --dry-run` no changes, `audit_text_encoding` passed.

## In-app support chat for the new student UI (11 November 2026)

The new student experience now has one support conversation (`/support/`)
that replaces contacting support outside the LMS while staying unified with
the existing Telegram support thread. Both surfaces write the same rows:
`TelegramConversation` / `TelegramMessage` / `TelegramAttachment` remain the
single source of truth, so a message sent from Telegram appears in the app and
a message sent in the app appears in the admin chat workspace.

- New domain module `management_system/support_chat.py` owns the whole rule:
  `conversation_for_student`, `visible_messages` (excludes DIGEST rows and
  student-deleted rows), `newest_messages`/`older_messages`/`messages_after`
  (`(created_at, pk)` cursor, 20 per page, 30 per poll),
  `message_presentation` (opaque "Bible Institute team" identity),
  `send_student_message`, `delete_student_message`, `student_attachment`
  and `stream_support_attachment`.
- New views `management_system/support_chat_views.py` and routes
  `student-support`, `student-support-send`,
  `student-support-message-delete`, `student-support-attachment`. The page
  requires student role and `StudentMode.NEW`; a legacy-mode student is
  redirected to the notification inbox and any POST is refused with 403.
- Student input is text (4000 chars), one JPEG/PNG image, or one audio
  recording capped at 60 seconds. Attachment rules stay canonical in
  `management_system/telegram/attachments.py`:
  `classify_uploaded_file` and `probe_audio_seconds` were made public and now
  accept the audio cap, so the chat passes `CHAT_AUDIO_MAX_SECONDS = 60` while
  the Telegram reply keeps 300. Recorded WebM has no container duration, and a
  video-only file yields no duration, so the probe falls back to the last audio
  packet and a browser recording is only reclassified as voice once a duration
  proves it holds audio.
- Admin replies work without a Telegram account: `reply_to_conversation`,
  `reply_with_attachment_to_conversation` accept `bot=None` and finalize
  web-only as SENT with no `telegram_chat_id`; the admin workspace no longer
  requires an active bot unless the student is Telegram-linked. Every reply
  calls `student_notifications.create_support_reply_notification`, which stores
  a `support_message` notification with a generic title/body and an
  idempotency key per outbound message.
- Web Push reuses the PWA worker: `StudentNotification.NavigationType.SUPPORT`
  plus `SUPPORT_MESSAGE` type, and `notification_views._notification_target_url`
  / `web_push._notification_url` resolve to the chat. The lock-screen payload
  stays generic ("New message from the Bible Institute team") and never
  contains conversation text. Notification inbox/panel now show a message icon
  for this kind.
- App-originated messages alert admins through
  `telegram_tasks.send_web_support_digest`, which reuses `send_support_digest`
  and skips silently when no bot is configured.
- Front end: `templates/student_next/support.html` is a standalone
  full-screen document with only a back-to-learning control; it does not
  extend the student shell, so no topbar, navigation, footer, push or biometric
  prompt appears. `support_chat.js` owns the 5s poll/backoff, older-page load,
  fetch send, MediaRecorder with a 60s cap, image preparation, and delete.
  The `.sn-chat*` styles remain shared; the support shell fills `100dvh`.
- Support attachments prefer `TELEGRAM_R2_BUCKET_NAME` and fall back to the
  existing `R2_BUCKET_NAME` when the dedicated bucket is not configured.
  Images are normalized to JPEG/PNG in the browser (including large and
  non-JPEG/PNG images), and recordings use the actual MediaRecorder MIME type
  (`.webm`, `.m4a`, `.ogg`, or `.mp3`) instead of always claiming WebM.
- Student deletion still hides the durable row from the student immediately;
  `telegram_tasks.delete_web_support_digest` then best-effort deletes the
  Telegram digest copies (and the original Telegram message when applicable)
  after commit.
- Migration `0124_support_chat` adds `TelegramMessage.student_deleted_at`,
  the `support_message`/`support` choices and their constraint branches.
  Reversing it requires no `support_message` notifications to exist, because
  the older route-ids constraint cannot represent them.
- Verification on disposable PostgreSQL (`scc_smoke`, removed afterwards):
  70 functional checks (`tmp/support_chat/smoke_support_chat.py`) covering
  page/poll/older cursors, sends, MIME spoof rejection, real ffprobe duration
  caps, soft delete, role/CSRF/mode authorization, notification and push
  payloads, linked-Telegram replies and the admin thread, plus a 28-check
  Playwright walk (`tmp/support_chat/browser_check.py`) for infinite scroll,
  text/image/voice sending, delete, polling, inbox link, English/RTL and the
  390x844 mobile layout. Chat page costs 9 queries. `manage.py check`,
  `makemigrations --check`, migration forward/backward rehearsal and
  `audit_text_encoding` pass; Arabic and English catalogs are compiled.

## PWA, offline library, Web Push and passkeys (11 November 2026)

Implemented `docs/pending/PWA_OFFLINE_LIBRARY_PUSH_PASSKEY_SPEC.md`:

- Root `/manifest.webmanifest`, `/service-worker.js` and localized
  `/offline-library/`, `/pwa/offline-shell/` routes. The service worker caches
  only public shell assets and serves a generic offline shell; every other
  navigation/API/media request is network-only. Student shell, login page and
  app page register the PWA. The old APK/Download-the-app UI is removed from
  both student shells; the release record and admin history remain, but no
  student link points at the APK.
- Audio/PDF offline saves use `management_system.pwa_views.pwa_save_media`,
  which reuses `media_delivery.resolve_media_link`,
  `open_audio_download`/`open_book_document`, and
  `MobileDownloadPolicy.in_app_download_enabled`. The browser encrypts bytes
  with a non-extractable AES-GCM key in IndexedDB, stores only ciphertext in a
  per-account Cache Storage bucket, and requires a local WebAuthn user
  verification before reads. Metadata stays in IndexedDB; `/offline-library/`
  revalidates access online and removes revoked entries. Logout clears local
  media and deactivates server push subscriptions; account switches clear the
  prior partition.
- Browser Web Push is independent of Expo: `WebPushSubscription` and
  `WebPushDelivery`, VAPID settings, authenticated subscribe/unsubscribe/status
  endpoints, a generic lock-screen payload, and a 15-second Celery beat task.
  `StudentNotification` stays the logical source; no grades/content are sent.
- Passkeys use Duo Labs `webauthn`: discoverable resident credentials, one-use
  cached challenges, exact RP ID/origin verification, user verification,
  signature/counter checks, multiple named credentials per account and a
  fresh-auth gate for add/revoke. The login page offers passkey sign-in for all
  browser roles; profile/account security has enrollment and revocation. The
  password path and password recovery are unchanged.
- Dependencies approved by the user: `pywebpush==2.5.0` and
  `webauthn==3.0.1`; settings/env/compose fields added. Migration
  `0120_pwa_push_passkey` is additive and was applied/reversed/re-applied on a
  disposable PostgreSQL 16 database.
- Query budgets were re-measured on a disposable PostgreSQL dataset with
  100,002 users and 120,003 notifications: notifications fell from 8 to 6
  total statements (3 view statements, target <=4) and the cursor fragment
  from 7 to 4 (1 view statement, target <=3); quiz ready/result fell from
  18/17 to 10/10 (7 view statements, target <=10). Evidence:
  `docs/pending/STUDENT_VIEW_QUERY_BUDGET_EVIDENCE.md`. Migration `0121`
  adds student/history indexes.
- Structured ordering/matching answers no longer require JavaScript: the
  exam templates render textarea fallbacks (`A | B` order, `Left = Right`
  lines); the shared runtime upgrades them to the hidden JSON field when JS
  runs. No-JS submission was graded 10/10 on the seeded quiz.
- Alpine 3.13.3 is vendored locally at
  `static/vendor/alpine/alpine-3.13.3.min.js`; the old jsDelivr URLs were
  removed from all three shells. Browser verification showed Alpine 3.13.3
  active and zero CDN requests.
- `PWA_MEDIA_MAX_BYTES=0` means no application-level per-file cap; the browser
  and operating-system storage quota remains the hard limit. Offline files are
  still stored only on the device (encrypted Cache Storage plus IndexedDB
  metadata/key), and the browser is asked for persistent storage. The current
  encryption path buffers one complete file before encryption.
- Student UI polish: the header notification panel now has a capped flex
  layout with a scrollable item list and fixed footer; progress-ring labels
  are absolutely centered; profile/course/lesson next-action cards show a
  Lesson/Quiz kind and no underlined links; and student file pickers use a
  localized themed visual layer over the native input. A student-only dialog
  automatically asks for notification permission when the device has no active
  browser subscription; the native backdrop covers the full viewport and both
  `Later` and successful enablement remove the page scroll lock. The
  notification page keeps its inline toggle and suppresses the dialog. The
  new shell navigation and the legacy student navbar expose an Offline tab to
  `/offline-library/`; the service worker serves the cached shell for that
  route while offline, and the generic offline fallback links to the localized
  offline library.
- Web Push no longer backfills the historical inbox. `WebPushSubscription`
  stores `enabled_at`; materialization and claim both require
  `notification.created_at >= subscription.enabled_at` and a due
  `scheduled_for`, so enabling or re-enabling notifications only delivers
  events created after opt-in. Migration `0122_web_push_enabled_at` adds the
  field. Payloads now show the real localized `StudentNotification` title and
  body (body capped at 500 characters); the offline library renders saved
  audio and PDF inline instead of opening a modal. The installed PWA shows an
  "Installed on this device" state and hides the install action when running
  standalone, and the auto notification prompt is dismissed for the rest of
  the browser/app session only. The biometric prompt is new-shell/profile-only
  and registers a default-label passkey; the old passkey management section is
  removed, legacy student pages expose neither notification nor biometric
  prompts, and the legacy notification page no longer shows the browser-push
  toggle.
- Admin HTMX search persistence: the shared `aw_filter_bar` and every
  self-replacing search input now carry `hx-preserve` (applications,
  application analytics city search, notification recipients, Telegram
  searches). The Applications page keeps its value and focus across the
  workspace `outerHTML` swap. All HTMX search inputs were audited; inputs that
  swap only a result list (not their form) are unaffected.
- Global student-view forcing: `StudentExperienceSettings.force_all` lets the
  admin force the selected global mode for every student, ignoring per-account
  overrides. The Student Experience settings page has a force/release toggle
  and the mode cache now stores `{mode, force_all}` under a v2 key. Migration
  `0123_student_experience_force_all` adds the field.
- `deploy/setup_env.sh` copies the non-secret PWA/WebAuthn settings and the
  public VAPID key into `.compose.env`; the private VAPID key remains only in
  `.env`. `compose.application.yml` no longer overrides the private key from
  Compose interpolation, so it reaches the app through the `.env` service
  env_file and is not blanked when `.compose.env` is used. The setup script
  also prompts for the RP/origin/display/contact values and enables both
  features by default; it generates a VAPID key pair with OpenSSL and a small
  stdlib Python encoder when either half is missing, without printing the
  private key.

Query-budget evidence (disposable PostgreSQL 16, 100,002 users, 120,003
notifications for one student):

| Path | Before | After | Median | View statements | Target |
|---|---:|---:|---:|---:|---:|
| `/en/notifications/` | 8 | 6 | 35.6 ms | 3 | <=4 |
| `?fragment=1` cursor | 7 | 4 | 9.1 ms | 1 | <=3 |
| notification panel | 5 | 5 | 27.4 ms | 2 | n/a |
| quiz ready | 18 | 10 | 16.0 ms | 7 | <=10 |
| quiz result | 17 | 10 | 15.7 ms | 7 | <=10 |

Total counts include session, auth user and role; the notification page also
includes one shell banner. The plan budgets are view statements. Migration
`0121_notification_student_indexes` adds `(student, -created_at, -id)` and
`(student, notification_type, -created_at)` indexes. `EXPLAIN ANALYZE` on the
adversarial 120k-one-student count used a parallel sequential scan at 23.3 ms
(4163 shared buffers); the 20-row page used the new student index at 0.039 ms
(4 buffers). The full disposable audit report is under
`%TEMP%\student-audit\`; the tracked summary is in
`docs/pending/STUDENT_VIEW_IMPLEMENTATION_AUDIT.md`.
- Verification: `manage.py check`, `makemigrations --check`, template compile,
  JS syntax, `msgfmt -c`, `audit_text_encoding`, disposable PostgreSQL
  migration rehearsal, browser service-worker/manifest checks, encrypted
  offline save with a synthetic push/media route and virtual authenticator,
  offline navigation/decryption, passkey registration/login, and mocked Web
  Push delivery all pass. Real provider delivery, production HTTPS origins,
  iOS Safari, and real R2 media still require device/staging verification.

Known limits: audio/PDF decryption is best-effort device protection, not DRM;
the APK backend route still exists but is not linked; VAPID keys must be
generated per environment before enabling push; passkey endpoints require the
exact configured origin and RP ID; no PostgreSQL `EXPLAIN` was needed because
the new delivery/credential reads are bounded by limit/index.

## Repair unit (11 November 2026) - opt-in new student UI

Repaired the new `student_next` experience after the audit above. The global mode
remains `legacy`; only accounts with an explicit `new` override render the new
shell. Legacy templates and legacy CSS/assets remain the default for every other
student.

Changed areas: `templates/student_next/*` (shell, learning/course/lesson, quiz,
calendar, profile, notifications, graduates/album, download), new `sn-*` CSS and
`static/js/student_next/*`, `student_experience/{learning,course,lesson,calendar,
profile,quiz,navigation,render}.py`, `student_experience/middleware.py`,
`context_processors.py`, `Calendar` firstweekday, `StudentBanner.severity` +
migration 0119, admin global-mode page and Site & Apps nav, and the Arabic
catalog. Shared behavior-only changes are `lesson_media.js`,
`gallery_lightbox.js`, the `display_quiz.html`/`quiz_runtime.html` shared quiz
runtime (pre-existing in this tree), and `take_exam`'s `select_related`.

Repair outcome: new pages are responsive at 1440/1024/768/390 in English and
Arabic, use no legacy shell assets, and have no duplicate IDs, unlabelled visible
controls or horizontal overflow. Course outline -> lesson HTMX, lesson media
runtime, notification panel, alert dismissal, calendar selection, quiz
start/submit dialog, profile tabs, language switch and gallery lightbox were
verified live. Legacy pages still return 200 with Bootstrap and three banners.

Second review: three independent reviewers (code/security/legacy, live UI/UX,
plan conformance) found no authorization blocker. Their blocking UI defects were
fixed: mobile quiz result now shows answers, mobile notification popover is
viewport-fixed, Arabic scores/ordering use bidi isolation, profile tabs switch
and support arrow keys, alert close stays top-end, album/photo/video plurals are
correct, calendar controls mirror in RTL, and the empty course stage is compact.
Code-review fixes: announcement cards now use the canonical per-student inbox
(`student_notifications_queryset`), profile health derives from the same gaps as
the canonical completeness list, hero CTA follows the next-action kind, help-text
IDs match `aria-describedby`, form widget classes match CSS, the icon settings
loader uses `get_or_create`, the shell context helper is shared, quiz has a native
submit fallback, and invalid document/payment uploads preserve the bound form and
show an error.

Verification: `manage.py check` clean; `makemigrations --check --dry-run` no
changes; `audit_text_encoding` passed (800 files); `msgfmt -c` clean; JS syntax
checked; 60-page browser matrix across the four widths/EN-AR passed with only the
disposable lesson fixture's expected R2 400/404 media errors. Query counts
(including auth/context): courses 16, course 14, lesson 15, quiz 18, calendar 9,
profile 18, notifications 8, graduates 7, album 9, download 5; no per-row N+1
found.

Remaining risk / next safe step: do not set the global mode to `new` until the
following are either accepted or closed: (1) `display_quiz.html` is a legacy
template changed by the pre-existing shared quiz-runtime extraction; it was
verified functionally but no normalized baseline exists; (2) staff/admin preview
through an override is deliberately not supported - use a test student account;
(3) notification/quiz query counts exceed the plan budgets (8 vs 4, 18 vs 10 with
middleware/context); (4) structured ordering/matching quiz answers still require
JavaScript even though a native submit fallback now exists; (5) PostgreSQL
`EXPLAIN`, 1/20/50-offering scale runs and the plan's in-repo B13 audit scripts
were not produced - the browser/query evidence is disposable SQLite in `%TEMP%`.
Re-run the matrix against PostgreSQL before global enablement.

## Audit unit (10 November 2026) - new student UI against the plan and prototype

Audited the opt-in authenticated student experience against
`docs/pending/STUDENT_VIEW_TRANSFORMATION_PLAN.md` and
`prototype/student-redesign`. Report:
[docs/pending/STUDENT_VIEW_IMPLEMENTATION_AUDIT.md](docs/pending/STUDENT_VIEW_IMPLEMENTATION_AUDIT.md).
No application, template, static asset, schema or data change was made.

Method: disposable SQLite schema in `%TEMP%`, seeded two academic years, six
offerings, nine lessons, four quizzes, grades/submissions, banners,
notifications, meetings, gallery items and an app release; live Django server on
127.0.0.1:8911; Chromium at 1440 and 390, English and Arabic; a second student
account in legacy mode; HTTP checks with the Django test client. R2, real
SQLite and PostgreSQL were not used, so media playback and production query
plans are not part of this evidence.

Result: the mode resolver, routes, access checks, quiz state machine and
notification filters work, and legacy pages still render with their own shell
and assets. The presentation layer is not a prototype port. The stylesheet is a
direct `st-*` -> `sn-*` copy of the prototype, while many templates use older
or invented class names. The audit counted 74 template class tokens with no CSS
rule and 157 defined component classes with no template consumer.

Blocking defects: calendar month grid has no layout; notification popover is
unstyled; the course workspace cannot play a lesson opened through HTMX because
the lesson runtime is only loaded on the direct lesson page; quiz, graduates,
album and download have no `.sn-page` container; course/lesson overflow at
390px; progress rings have no SVG; filter chips are unstyled links; profile
has no top navigation because `ProfileDetail.get_context_data` bypasses
`render_student_page`, plus a duplicate `id_payment`; alerts render all three
banners as info and do not persist dismissal; the public-page guard, global
admin mode page and `StudentBanner.severity` are not implemented.

Superseded by the repair unit above; keep this audit as historical evidence. The
global setting remains `legacy`.

## Current implementation attempt (10 November 2026) - authenticated student experience

Implemented the authenticated student redesign from
`prototype/student-redesign`, following
`docs/pending/STUDENT_VIEW_TRANSFORMATION_PLAN.md`. The student shell applies
only to authenticated accounts selected by the mode resolver; public pages
remain unchanged. Admin surfaces keep their normal shell, with the one
per-account override control now authorized on the existing Users detail page.
The plan file was not edited; its SHA-256 remained
`A2BE058FCAAABF6ABFB888E0EA1840614B8C6CA721988BD446F6E070E6DAA2DA` at final
check. In a follow-up, the user explicitly authorized the per-account
override selector on the existing admin Users detail page. The current unit
adds only that control; the global settings UI and the plan's public-page guard
remain out of scope.

Review follow-up completed: all five findings were addressed without changing
the senior-owned plan or schema. Course progress still computes full offering
totals, but consumes lessons and progress in 100-lesson batches and retains
lesson details only for the visible outline IDs (at most 20). New and legacy
live exams now use one snapshot/structured-answer/timer runtime. Both calendar
surfaces use the extracted canonical grid and agenda builders. New-profile
context is built by `student_experience/profile.py`; the legacy context body,
authorization, locking and POST transaction remain intact. Unused course quiz
context values and the calendar's unused translation import were removed.
Preserved the public-page guard, account rollout behavior, admin quiz/correction
path, and the Users-detail account override.

Final connected-code review found no remaining actionable security, query-bound,
plan-reuse or runtime-duplication findings in the student rollout. It removed a
broad exception that hid profile recommendation failures and an unused
notification-query import. The unrelated attendance scanner edits currently in
the worktree are preserved and excluded from the student-experience commit.

Changed files:

- `management_system/models.py`,
  `management_system/migrations/0118_student_experience_mode.py`, and
  `management_system/management/commands/student_experience_mode.py` add a
  legacy-by-default global setting, an inherit/legacy/new user override that
  is not editable in forms, and a rollout command. Mode resolution only
  selects the new mode for student-role accounts. Global cache invalidation
  runs after the settings transaction commits.
- `management_system/student_experience/` contains mode resolution, shell
  navigation/rendering, and bounded learning, course, lesson, and calendar
  contexts. `management_system/views.py`, `notification_views.py`,
  `gallery_views.py`, and `portal_views.py` choose the new shell only for an
  opted-in student. `management_system/academic_access.py` accepts a bounded,
  annotated offering queryset while applying the same canonical read access
  predicate in SQL. `management_system/utils/student_data.py` exposes the
  authorized-offering quiz read used by the course context while preserving
  the access-checked legacy/mobile entrypoint.
- `management_system/forms.py` adds student-next widget classes without
  changing the inherited form validation contracts.
- The B2 per-account selector uses `StudentExperienceOverrideForm`,
  `student_experience_views.py`, the dedicated
  `student-experience-override` route and an `aw-*` card on the existing Users
  detail page. Only an admin with `can_manage_academic_setup` can change a
  student account; the endpoint validates the enum, locks the target user and
  writes only `student_experience_override`. The separate user-edit form and
  application/document transaction remain unchanged.
- `management_system/templates/student_next/`,
  `management_system/static/css/student_next.css`, and
  `management_system/static/js/student_next/` implement the isolated shell,
  pages, fragments and interactions. The new CSS is scoped to the student
  shell; legacy templates and static assets remain the default.
- `locale/ar/LC_MESSAGES/django.po` and `django.mo` include Arabic catalog
  entries for new shell labels, placeholder messages, and six-form Arabic
  plural messages.
- `project_memory.md` now maps the mode, command, context package and shell.
- `management_system/utils/student_data.py` now streams the course-wide lesson
  and progress aggregates per 100-lesson batch. `course.py` requests detail
  only for its first 20 visible lesson IDs; `learning.py` no longer requests
  lesson-level detail. Existing helper callers in profile/overview paths were
  checked and retain aggregate behavior.
- `management_system/calendar_grid.py` owns the canonical day shape and
  agenda filter. Both admin calendar callers normalize holidays to `{id,name}`
  records before invoking it; the student builder adds only its `selected`
  presentation field.
- `management_system/student_experience/quiz.py` owns new-mode quiz display
  values. `templates/partials/quiz_runtime.html` and
  `static/js/student_experience/quiz_runtime.js` are included by both student
  exam templates; the new `student_next/quiz.js` now owns navigator UI only.
- `management_system/student_experience/profile.py` owns new-mode profile
  context and shared form selection. `ProfileDetail` dispatches to the builder;
  its legacy context implementation is restored to the pre-transformation
  behavior.

Access and behavior invariants preserved: course/offering access still uses
`academic_access`; lessons keep published and availability gates; quiz state,
timers, snapshots, submission and answer secrecy stay in `take_exam` and
existing quiz helpers; protected media, progress, profile writes, gallery
authorization and notification actions keep their existing owners. Upcoming
quiz pages expose metadata only. The public home and about pages retain their
public templates. `/portal/` routes an opted-in student to My Learning and
keeps the legacy destination otherwise. New-mode login honors safe `next`
values and defaults to My Learning.

Rollout commands (not executed against a real account or global setting):

- `python manage.py student_experience_mode --username <username> --override new`
- `python manage.py student_experience_mode --global-mode new`

The global setting remains `legacy`; this unit changed no account override.
The first per-account selection is an explicit admin action from the Users
detail page. A global rollout remains a separate decision.

Verification on 10 November 2026:

- Migration 0118 was reversed to 0117 and reapplied on the isolated tmpfs
  PostgreSQL container; full local `manage.py migrate` then applied Django
  auth/admin/session tables needed for HTTP smoke. `showmigrations` reports
  0118 applied. No SQLite source or production database was accessed.
- `python manage.py check`: passed. `python manage.py makemigrations --check
  --dry-run`: no changes. `python -m compileall -q management_system`, Node
  `--check` on all three new JavaScript files, `python manage.py
  audit_text_encoding` (784 text files), and `git diff --check`: passed.
- Per-account admin control: Python compilation, template loading, route
  reversal, form isolation/choices, invalid-choice rejection, Arabic catalog
  lookup, and `compilemessages -l ar` passed. On the disposable tmpfs
  PostgreSQL database with 0118 applied, HTTP smoke verified admin card
  visibility, valid save/redirect, missing-CSRF 403, invalid-choice 400,
  staff denial, non-student target denial and GET 405. All fixtures rolled
  back; user count was zero before and after. No schema or production data was
  changed. The B2 `makemigrations --check --dry-run` found no model changes but
  warned that the configured default host `postgres` could not resolve.
- Arabic catalog audit found and translated 248 previously untranslated
  student-shell labels plus the new placeholder/plural messages. `python
  manage.py compilemessages -l ar` passed; runtime catalog audit found no
  untranslated shell strings or missing plural entries.
- Rollback-only PostgreSQL HTTP smoke passed for new and legacy course pages,
  lesson page and HTMX fragment, `/portal/`, login with safe/unsafe/missing
  `next`, an authenticated public about page, and the anonymous public home.
  The per-account rollout command changed only its fixture user. All smoke
  fixtures rolled back; global mode remained legacy. The new lesson request
  used 8 view SQL statements (excluding auth/session middleware; budget <=10).
- Earlier in the same implementation, the new course workspace measured 10
  view SQL statements (budget <=10), My Learning measured 7 for one offering
  (budget <=12), and profile, notifications, calendar, graduates, and
  download-app new-mode routes returned HTTP 200. Upcoming quiz rendering
  returned no questions or answer key. The CSS/template/icon isolation audits
  passed, and all 21 new templates loaded.
- Review-fix verification: Python compilation, Node syntax checks for both
  quiz scripts, `manage.py check`, five changed-template loads,
  `audit_text_encoding` (792 files), and `git diff --check` passed. The shared
  calendar builder passed a day-shape/agenda smoke. `makemigrations --check
  --dry-run` reported no changes; its migration-history probe warned that the
  configured default hostname `postgres` does not resolve from the host.
- Final review verification: `manage.py check`, AST parsing of 25 changed Python
  files, Node syntax checks for the shared quiz runtime and all three student
  scripts, eight affected template loads, the 792-file encoding audit, and
  `git diff --check` passed. `makemigrations --check --dry-run` reported no
  model drift with the same unreachable-host warning. The remaining line-ending
  warning in `git diff --check` belongs to the unrelated scanner.js edit.
- A rollback-only PostgreSQL smoke on the confirmed tmpfs container used 205
  lessons and three progress rows: aggregate totals covered all 205 parts,
  lesson details contained only the 20 requested IDs, and the helper issued
  three bounded progress queries plus the lesson scan (4 queries total).
  Post-rollback counts were zero for users, levels, offerings, lessons and
  lecture progress. No authenticated browser walkthrough or representative
  production-cardinality `EXPLAIN` was run.
- Post-smoke PostgreSQL counts remain zero for users, levels, academic years,
  year-level links, offerings, enrollments, lessons, quizzes, questions,
  submissions, grades, attendance records, and lecture progress. The seeded
  mode row is still legacy; the override field is `editable=False`.

Database assumption/evidence: verification used only the disposable
`lms-student-next-pg-tmpfs` PostgreSQL container on 127.0.0.1:55434, mounted as
tmpfs. The configured Docker service hostname `postgres` is unreachable from
the Windows host. Redis is also unreachable from this session; request-mode
resolution falls back to PostgreSQL and cache invalidation commit/rollback was
checked with LocMemCache. No populated-data PostgreSQL EXPLAIN or visual browser
walkthrough was run, so large-table plans and pixel-level browser parity remain
open release evidence. Do not run the feature against production or alter the
real SQLite database.

Next safe step: an admin can select the first named student from that student's
Users detail page, then review the account's authenticated course, lesson,
calendar, profile and live quiz pages. The global mode remains legacy until
separately authorized. Repeat query/`EXPLAIN` review against representative
PostgreSQL population data before a broad rollout.

## Plan unit (10 November 2026) - student view transformation plan

Created [the student view transformation plan](docs/pending/STUDENT_VIEW_TRANSFORMATION_PLAN.md)
and indexed it in `docs/pending/README.md`. It proposes keeping the legacy
student UI beside a new `student_next` UI, with a global legacy/new setting and
an admin-controlled per-account override, defaulting to legacy. New mode hides
the public/static pages for signed-in students until logout and uses the admin
workspace component/form/Bootstrap-removal discipline as its reference. The
plan requires strict legacy/new template, CSS and JS separation with a frozen
legacy baseline, new-mode `student_experience` read models, mode-aware
rendering, `SnFormMixin` widget classes instead of crispy, no
Bootstrap/Font Awesome in the new shell, preservation of the existing HTMX
targets and Alpine behavior, HTMX fragment/root best practices, bounded query
budgets, a migration/rollback rehearsal, and a separate legacy removal gate.
No application, template, static asset, schema, permission, provider or
dependency change was made as part of writing the plan. `docs/**` is ignored by the current
`.gitignore`, so the new plan is available locally but not tracked until the
repository policy changes.

## Latest implementation unit (10 November 2026) - media worker CPU utilization

The media worker was capped at 2 CPUs but used about one: `process_media_job`
ran one job (prefetch 1) and `run_media_job` sequenced every FFmpeg stage, the
encoder had no thread budget (FFmpeg auto-detected host cores, not the CFS
quota), and `MEDIA_WORKER_CONCURRENCY` was defined but read by nothing.

Changed:

- `management_system/media_processing.py`: `run_media_job` starts the audio
  deliverables (AAC intermediate, audio HLS, MP3) on one worker thread beside
  the video HLS encode (real video sources only). The audio thread touches no
  DB/Redis: it checks the job's shared stop events, while the main thread keeps
  polling the job and reporting progress/heartbeats. Uploads stay in the main
  thread and keep the existing order (video segments, audio segments, MP3).
  Sibling failure/cancellation stops the other stage within about one progress
  tick and the primary failure (or `MediaJobCancelled`) is re-raised; the
  internal abort signal never reaches the job record. `media_encode_threads()`
  derives the encoder `-threads` and `-filter_threads` budget from cgroup v2
  `cpu.max` / cgroup v1 CFS quota (rounded up, capped at 16), with
  `MEDIA_ENCODE_THREADS` as an override.
- `compose.application.yml`: media-worker runs
  `--concurrency=${MEDIA_WORKER_CONCURRENCY:-2}` with prefetch 1 and exports
  `MEDIA_ENCODE_THREADS`; comments record the 2-CPU/2-job contract and the
  memory/disk assumptions.
- `learning_platform/settings.py`, `.env.example`: default
  `MEDIA_WORKER_CONCURRENCY=2` and new `MEDIA_ENCODE_THREADS=0` (0 = derive from
  the container quota). Compose owns the worker's actual concurrency; the
  setting documents the default and is not read by application code.

Invariants preserved: one atomic claim per job, `select_for_update` lifecycle
transitions, private staging verification, exact output keys/cleanup, the
`MediaProcessingPhase.UPLOAD_OUTPUT` transition, staging deletion and
publication flow, and per-job temporary directories (the thread is joined
before cleanup). No new dependency.

Verification (10 November 2026): `python manage.py check` passed;
`makemigrations --check --dry-run` reported no changes; changed files pass
`ast.parse`; `audit_text_encoding` reports no violation in the changed files
(it still fails on pre-existing `docs/pending/*` PRD lines, untouched here).
A disposable harness (`tmp_media_smoke`, deleted after use) ran the real
`run_media_job` with real FFmpeg audio stages and a libopenh264 stand-in for
the unavailable local libx264: parallel success (audio overlapped the video
window, 1.9 s wall), video-only and MP3-only branches, `-threads 2` in the
generated command, thread-budget override, audio-failure and video-failure
propagation (0.7 s), and operator cancellation. Local limits: the machine has
12 cores and no cgroup quota (budget fell back to 12), so the 2-core server
behavior and real x264 speed are not measured here.

### Chain and exposure audit (10 November 2026)

Media job exposure was showing less than the database holds: the detail drawer
rendered an empty status pill and hid the progress bar because
`_media_job_ui_state` never set `status_label`/`percent`/`progress_label`; a
failed job displayed the phase it died in ("Encoding") instead of "Failed"; the
live Redis hash could describe a previous attempt (or a crashed worker) and
override DB phase/progress; and the drawer always offered Retry/Stop even when
the row hid them.

Fixed in `management_system/views.py` and
`partials/drawer/media_job_detail.html`: the UI state now exposes the database
status label, a bounded percentage and a phase/percent label; terminal jobs
report Failed/Stopped/Complete; `_live_media_progress` applies Redis values only
when the job is active and the hash attempt equals `attempt_count`; and the
drawer shows the persisted row in detail (outputs/manifests/MP3/count with a
bounded 50-key list, attachment and lesson status, staging timestamps, attempts
and failure history, cleanup state) with the same can_* gates as the row.
New drawer labels are in the Arabic catalogue and `django.mo` was recompiled.

Chain audit on a disposable PostgreSQL 18 database (real ORM paths, no storage
calls; audit script deleted after the run): concurrent `_attach_outputs` from
two workers keeps all links and both media types (3 runs), a video part and an
audio part sharing a curated `part_id` coexist without either type replacing
the other, re-attaching the same outputs fails with `attachment_collision` and
leaves the lesson unchanged, automation parts stay in p01/p02 order when p02
finishes first, concurrent publication publishes the lesson exactly once
(version 1) and the fan-out stays idempotent (one StudentNotification row).
Known harmless artifact: two concurrent fan-outs can both log
`student_count=1` because `bulk_create(ignore_conflicts=True)` hides conflicts
from the pre-insert count; rows remain unique by `idempotency_key`.

### Deploy continuity and durable job ownership (10 November 2026)

A redeploy recreates the media worker, so an in-flight FFmpeg job previously
waited for the 120-second heartbeat recovery before it was queued again, and a
worker killed during an upload could leave exact R2 keys that made the retry
fail as an `output_collision`.

Changed:

- Migration `0115_mediaprocessingjob_worker_id`: `MediaProcessingJob.worker_id`
  records the claiming worker instance (`MEDIA_WORKER_ID`, the container
  hostname by default). `claim_queued_job` writes it; `requeue_stalled_job`
  clears it; the row and the admin drawer/API expose it.
- `media_processing.release_worker_jobs()` locks and returns one stopping
  worker's active jobs to `queued`, clears the claim/heartbeat and leaves
  `last_dispatched_at = NULL` so the next recovery dispatches them. A job with
  a pending operator stop is completed as cancelled instead of restarted.
- `learning_platform/celery.py`: `worker_shutting_down` (SIGTERM sent by Docker
  before the container exits) releases this worker's jobs and deletes their
  live Redis hashes; `worker_ready` enqueues one bounded
  `recover_pending_media_jobs` pass on the media queue, guarded by a 20-second
  Redis `SET NX` key so the containers starting in one deploy do not each add a
  pass. Queued-but-never-dispatched jobs are therefore picked up immediately
  instead of waiting for the next beat tick.
- `media_tasks.process_media_job`: before a fresh attempt re-encodes, it deletes
  the job's own recorded `output_keys` (bounded exact-key helper). Leftovers
  from a killed upload can no longer collide with the retry; a storage failure
  only logs a warning and never blocks the attempt.
- Compose media-worker: `stop_grace_period: 60s` so the released tasks can stop
  FFmpeg and delete their partial outputs before Docker sends SIGKILL;
  `MEDIA_WORKER_ID` is passed through (empty means container hostname).
- Migration `0116_mediaprocessingjob_interrupted_count`: worker releases are
  recorded separately from processing failures. `claim_queued_job`,
  `record_job_failure`, the operator retry gate and the admin `can_retry` gate
  compare effective attempts (`attempt_count - interrupted_count`), so any
  number of deploys/crashes leaves the three real processing attempts intact.
- Redis worker liveness: `media:worker:<worker_id>` (45-second TTL, refreshed by
  a daemon thread every 15 seconds, deleted on graceful shutdown). Recovery
  requeues an active job immediately when its owner's key is gone, guarded by
  the requirement that the recovering worker's own key exists (so a Redis
  restart cannot misread every key as dead); the 120-second heartbeat rule
  remains the fallback.
- `run_media_job` logs a bounded capacity snapshot per job (free disk and
  `MemAvailable`) and warns below 4 GiB free disk, so the two-job headroom is
  visible in `docker logs` instead of being assumed.
- `deploy/blue_green_deploy.sh`: after the admin-worker check, the deploy now
  verifies the recreated media worker is running and answering as a consumer of
  the `media` queue.

Hard kills without SIGTERM (OOM, host crash) are detected by the missing
liveness key (within its 45-second TTL plus the 60-second beat tick); if Redis
was also restarted, the heartbeat rule (120 seconds) still recovers the job.
Interrupted runs never consume a processing attempt.

The drawer now shows every persisted operational field: job id, source key,
ETag, SHA-256, upload deadline, last dispatch, stop request/acknowledgement,
interrupted runs, cleanup groups/result and the complete failure history, with
up to 200 output keys listed. `docs/pending/lms_student_intelligence_architecture_prd.md`
was normalized to ASCII punctuation so `audit_text_encoding` passes for the
whole tree (746 files).

Verification (disposable PostgreSQL 18, container removed afterwards): the
migration applies, claim stores worker/attempt, a foreign worker cannot release
the claim, shutdown release yields `queued` with no worker/dispatch/heartbeat,
the next worker resumes at attempt 2, a stop-pending job is cancelled not
requeued, beat recovery clears the worker, the retry deletes exactly its own
recorded keys (and a storage failure does not block it), and the API/drawer
expose the worker. The follow-up audit on a second disposable database covered
four deploy interruptions without consuming an attempt, the attempt limit after
three real failures, the Redis liveness mark/guard, immediate resumption of a
dead worker's fresh-heartbeat job, the live worker's job being left alone, and
the full drawer fields. `manage.py check`, `makemigrations --check --dry-run`
("No changes detected"), `audit_text_encoding` (746 files) and compose YAML
parsing pass.

Encoder scaling was measured in a `debian:bookworm-slim` container capped at
`--cpus=2` with the production profile (854x480, 120 s, `-preset fast`,
CRF 23, 448k cap, HLS 6 s): `-threads 1` took 22.8 s and `-threads 2` took
13.1 s, a 1.74x gain. The production server still needs its own measurement.

Risks / next safe step: two concurrent jobs need disk headroom for two staged
sources plus segments (the new per-job capacity log reports it) and 2 GiB
memory headroom (the same log reports `MemAvailable`); deployments that never
set the new env vars keep the compose defaults. Deploy, then measure one real
lesson with `docker exec app-media-worker-1 ps -o pid,nlwp,pcpu,cmd -C ffmpeg`
and `cat /sys/fs/cgroup/cpu.stat` before/after to confirm two encoder threads
and low throttling; tune `MEDIA_ENCODE_THREADS`/concurrency from that evidence.

## Implementation unit (10 November 2026) - chat workspace and stale-asset root cause

### Reported 1: empty band under the admin body on short pages

Not reproducible on the current tree. Measured in Chromium on the disposable
schema at 1919x1031 and 1366x768 for `background-jobs` and
`attendance-management`: `.aw-shell` and `.aw-rail` bottoms equal the viewport
bottom in every case, and the deployed
`https://bibleinstitute-eg.org/static/css/admin_workspace.css` is byte-identical
to the working tree (it already carries `.aw-shell { min-height: 100vh }`). The
operator screenshots therefore show an older stylesheet, not a layout defect.

Root cause of "a fix that never reaches the browser": nginx serves `/static/`
with `Cache-Control: public, immutable` for any non-empty `?v=` value
(`map $arg_v` in `nginx/default.conf`) while `STATIC_ASSET_VERSION` was the
constant `dev` from `.env`. An immutable response is never revalidated, so every
client kept the pre-fix CSS and JS for the 7-day `expires` window.

Fix: `learning_platform/settings.py` now derives `STATIC_ASSET_VERSION` from the
newest modification time plus file count of the owned `css`/`js` trees
(`management_system/static`, `static`) when the env var is unset or `dev`; an
explicit non-`dev` value still wins for release pipelines. The token changes on
the next deploy that ships a changed asset and stays stable otherwise. No
template, static path or nginx rule changed.

### Reported 2: Telegram chat broken under HTMX/Alpine and on refresh

Proven root causes:

- `partials/telegram_chat_panel.html` included
  `partials/telegram_conversation_list.html` while every trigger swapped the
  panel with `hx-swap="innerHTML"`. Opening a conversation injected a **second**
  conversation list (duplicate id) inside the panel, so the panel grid received
  three children (list, thread, context) in a two-column track.
- The conversation page used a separate `aw-chat-panel--full` grid with a third
  copy of the list, so HTMX and a hard refresh produced different DOM.
- No `hx-push-url` on a row: the address bar stayed on the inbox, so refresh
  lost the open conversation.
- The start-conversation modal search fetched the whole inbox page on every
  keystroke and used `hx-select` to throw it away.
- The post-swap handler only re-initialised Alpine for `#display-page`,
  `#page-region` and `#content`, never for the swapped chat panel.

Reworked contract (one canonical structure):

- New `partials/telegram_chat_layout.html`: conversations column plus the
  panel. Both the inbox and the conversation page include it; the column is a
  page sibling of the panel on both routes, so a panel swap cannot duplicate it.
  `chat_push_url` is `true` on the inbox (filters are page state) and `false`
  on a conversation page (the URL keeps the conversation).
- `partials/telegram_chat_panel.html` owns its root
  `<section id="telegram-chat-panel" class="aw-chat-panel is-open">`; the empty
  state is the same root with `is-empty`. Every panel trigger (row link, claim,
  release, mark-read, reply composer, message reply/delete) now uses
  `hx-target="#telegram-chat-panel"` + `hx-select="#telegram-chat-panel"` +
  `hx-swap="outerHTML"`, so the open/empty class always matches its content and
  a full-page response can never be poured into the panel.
- Conversation rows push the clean detail URL (`hx-push-url`), so refresh and
  Back render the same workspace; Back restores the empty inbox.
- `telegram_conversations` gained `?fragment=linked-users` returning only
  `partials/telegram_linked_user_list.html`; the modal search and its clear
  action use it.
- `active` conversation id: the list marks the open row (`is-active` +
  `aria-current`) and carries `active` in its poll URL, so a poll keeps the
  highlight. `active` is excluded from `pagination_query`.
- `_conversation_detail_context` gained `include_conversation_list` (default
  false); only the page render builds the list context. Panel 12 queries (was
  17), items 12 (was 17), poll 10 (was 15).
- `admin_shell.js` re-initialises Alpine on the swapped panel and pins the
  thread to the newest message; `telegram_chat_pagination.js` disconnects
  observers whose scroll root was detached by a swap.
- CSS section 20 rewritten: `.aw-chat-layout` is grid `300px | 1fr` with
  `flex: 1 1 auto` inside a viewport-height `.aw-page--chat`; the panel is
  `1fr | 320px` when open and one column when empty (2 columns on screen when
  empty, 3 when a conversation is open). `.aw-chat-list`, `.aw-chat-thread` and
  `.aw-chat-context` each own `overflow-y: auto` with hidden scrollbars and
  `overscroll-behavior: contain`. Chat head no longer squeezes the name
  (wrapping actions, truncated identity); composer uses a 2-row textarea and a
  single truncated limits line whose full text stays in `title` and
  `aria-describedby`.
- `TelegramSupportReplyForm.message` textarea `rows` 4 -> 2.
- Message bubble anatomy (10 November follow-up): one bubble now reads
  head -> text -> timestamp -> flags -> actions. `.aw-msg-head` carries the
  author (`telegram_display_identity` for a student, "Admin (@handle)" for an
  operator), a separator and the delivery/origin pills; `.aw-msg-text` is the
  body; `.aw-msg-time` is its own muted line with `created_at` and `sent_at`;
  `.aw-msg-flags` holds the awaiting/answered, digest-alert, Telegram-deletion,
  delivery-error and removed-by states; `.aw-msg-actions` holds reply and the two
  delete forms. The old `.aw-msg-meta` soup (sender, timestamp, both pills,
  handle, sent time and every alert on one line) is gone. Empty flag/action rows
  collapse via `:not(:has(> *))`, so a plain sent reply has no dead row.
- Page band under `#display-page` (10 November follow-up): `.aw-workspace`
  gained `flex: 1 1 auto`, so the page claims the rest of the `.aw-main` column
  instead of ending above a bare canvas band. Measured on `background-jobs`:
  workspace bottom == viewport bottom at 950x900, 1280x800 and 1919x959 (before:
  862/900, 790/800, 681/959). No element overflows the page at those widths
  (`wideElements` 0 at 950; at wider sizes only the rail tooltips, which are
  invisible and clipped by `html { overflow-x: hidden }`); the wide table keeps
  scrolling inside `.aw-table-wrap`. The canvas that remains below a short page
  card is the page's own bottom padding plus the prototype's empty canvas - the
  card is content-height by design and was not stretched.
- Same check applied to `notification-history` (18 seeded notifications with
  long Arabic titles, 950x900 / 1280x800 / 1919x959): no horizontal overflow
  (0 elements wider than the page at 950; only the invisible rail tooltips
  above), the long title wraps inside its `.aw-break` cell, and the page is
  taller than the viewport so the fill question does not apply. The table is
  capped at `max-height: 68vh` exactly like the prototype `.table-wrap`, so a
  full page scrolls rows inside the table and scrolls the page for the pager;
  the cap is already removed below 991.98px. Not changed: it is prototype
  parity and shared by every admin table.
- Real defect found there and fixed: `partials/background_jobs_content.html`
  wrapped the whole table card in `{% if jobs_page %}`. A `Page` with zero
  objects is falsy, so any filter that matched nothing rendered the head and the
  filters and then nothing at all - no table, no empty state (reproduced with
  `notification-history?q=no-such-notification-zzz`). The guard is now
  `jobs_page is not None`, and the page renders its table card with the empty
  row. The same template also gained notification-specific labels instead of
  job wording: "No notifications match these filters." (with the bell icon),
  "Matching notifications: %(count)s", caption "Notification history" and pager
  aria "Notification history pages"; the jobs page keeps its own four labels.
  Arabic entries were added and the catalogue recompiled (`msgfmt -c` clean).

### Notification history grouped by message (10 November 2026)

The page listed one row per recipient, so a broadcast to 11,219 students was
11,219 rows. It now lists one row per **message**; opening a row lists that
message's recipients.

- Group key: `NOTIFICATION_GROUP_FIELDS` in `notification_history.py`
  (notification_type, entity_id, offering_id, announcement_id, both effective
  windows, title/body in both languages). `notification_message_identity()` is
  the one helper for that tuple and `original_audience()` now uses it too, so
  grouping and redelivery target the same set.
- `notification_history_groups()` groups in SQL and returns one row per message:
  `group_id=Min(pk)`, recipients, distinct inbox/push/Telegram totals by status,
  created first/last, scheduled/cancelled/withdrawn/redelivery counts and a
  `group_status` Case (`withdrawn`/`cancelled` when every recipient is,
  `queued` when all are still scheduled, `running`, `failed`, `partial`,
  `completed`). Filters: operation, group status (including
  `delivery_failed`), title-or-kind search, since/until, announcement and
  redelivery job.
- New page partial `partials/notification_history_groups.html`: one flex row per
  message (2-line title + kind, recipient count and outcome badges, status pill,
  progress bar, created) and a "View recipients" button. The recipients open in
  the **shared peek drawer** (`data-aw-drawer` on the button, message title as
  the drawer title), not inline.
- New fragment route `notification-group-recipients`
  (`/dashboard/notification-history/group/<id>/recipients/`) answers three
  shapes from one bounded page of 25 recipients: the drawer body
  (`partials/notification_group_recipients.html`, search box + list container),
  the search result (`?fragment=list`, `<ul>` + rows + sentinel) and the next
  scroll page (`?fragment=more&page=N`, `<li>` rows + sentinel only, so it
  appends inside the existing list). `?search=` narrows **within** that message
  by name/username/email; non-HTMX hits redirect and unknown ids 404.
- Scroll pagination lives in the shared shell: `admin_shell.js` observes
  `[data-aw-load-more][data-url]` and swaps the sentinel (`outerHTML`) when it
  scrolls into view, then rescans after every swap and after the drawer body is
  populated. Requests are serialized per sentinel, so the drawer never fires a
  second page while one is in flight. No pager is rendered inside the drawer.
- Projections `readable_notification_group` and
  `readable_notification_recipient` live in `job_monitor.py` beside
  `readable_job`; each recipient row links to the existing per-recipient detail
  page.
- The jobs route is untouched: it still renders the flat table (and the
  `is not None` empty-state fix above). The notification route no longer renders
  that table.
- Drawer head titles are clamped to two lines (`#aw-drawer-title`), so a long
  message title never eats the list below it.
- Fixed while verifying: `NormalizedContains` emitted `LIKE %s` without an
  ESCAPE clause on non-PostgreSQL, so any search containing `_` (usernames,
  storage keys) matched nothing locally while working on PostgreSQL, whose LIKE
  defaults to backslash escaping. The non-PostgreSQL branch now emits
  `ESCAPE '\\'`, so both backends agree.
- Arabic: "Search messages", "Delivery progress", "Each row is one message...",
  "View recipients", "View the recipients of %(title)s", "Recipients:
  %(count)s", "Search recipients", "Loading more recipients...", "This message
  has no saved recipients.", "No recipients match this search.", "cancelled",
  "pending", "redelivered", "withdrawn" added and compiled.

Verification: `tmp/ui-audit/verify_notification_groups.py` (3 seeded messages /
49 recipient rows, 31 in the largest): 3 grouped rows and no flat rows, one
drawer trigger per message, drawer body with 25 rows + search + a
`fragment=more&page=2` sentinel, next page appending 6 rows with no second list
and no trailing sentinel, list-shaped search responses (name, username, literal
`%`), guards (302/404), filters (title, queued, delivery_failed, operation) and
the untouched jobs page. `tmp/ui-audit/verify_notification_drawer.py` (Chromium):
opens the drawer from the row, 25 rows, scrolling the drawer body appends to 31
and clears the sentinel, search narrows to 1 without closing, clearing restores
25, Escape closes, no console errors. Query budget: grouped page 8 statements,
drawer body 6. `manage.py check` clean; `makemigrations --check` no changes;
195 templates compile; `node --check` on `admin_shell.js`; admin sweep
36/36 -> 200; scoped encoding audit clean. Screenshots:
`tmp/ui-audit/notif-groups-1919.png`, `notif-drawer-1919.png`,
`notif-drawer-scrolled-1512.png`, `notif-drawer-390.png`.

Known cost: the group key includes the two body texts, so one page load
aggregates the whole `StudentNotification` table (11,219 rows on production) and
sorts the groups. That is a bounded admin read, but if the table grows by an
order of magnitude the next step is a content-hash group column with an index
(a migration), not a wider query.

### Notification withdrawal ("unsend") from the history (10 November 2026)

Withdrawal already existed as a per-recipient admin action, but its only button
lived on a recipient's delivery detail page, so it was invisible from the
notification history. The history now exposes it.

- Per message: each grouped row carries a **Withdraw** action
  (`notification-group-withdraw`, POST) that hides once every recipient is
  withdrawn. It counts the pending recipients, creates the durable
  `AdminOperationJob` kind `NOTIFICATION_WITHDRAWAL`
  (new migration `0117_alter_adminoperationjob_kind.py`), enqueues it on the
  admin queue, and redirects to that job's status page so progress is visible.
  Repeating it while a job runs returns the same job (conflict key
  `notification_withdrawal:<message id>`); with nothing left it returns to the
  history with an informational message.
- Per recipient: `execute_notification_withdrawal` in
  `notification_withdrawal.py` walks the message's not-yet-withdrawn rows by
  primary-key batch (100) and calls the existing canonical
  `withdraw_student_notification` for each, so inbox hiding, queued
  push/Telegram cancellation and 48-hour bot deletion keep exactly one rule. It
  commits progress and the cursor through `assert_admin_operation_progress`,
  resumes from `job.cursor`, and finishes COMPLETED, PARTIAL or FAILED with the
  withdrawn/skipped/failed and Telegram deleted/expired/failed counters.
- Keep per-recipient withdrawal available from the recipient detail page; it is
  the same service, so a single student can still be withdrawn without a job.
- Provider reality (unchanged): the inbox row disappears, pending sends are
  cancelled, Telegram copies are removed only inside the 48-hour window, and a
  delivered mobile push is dismissed by the app on its next sync.
- Arabic labels added and compiled: "Withdraw", "Notification withdrawal", the
  confirmation, "Withdrawing this notification for %(count)s recipient(s)...",
  "Every recipient of this notification is already withdrawn.", "You are no
  longer allowed to withdraw notifications.", "Invalid notification message."

Verification: `tmp/ui-audit/verify_notification_withdrawal.py` (disposable
schema) - the row exposes the action, the POST creates the job with the
recipient total and hands it to the admin queue, `run_admin_operation` finishes
it COMPLETED with 31/31 (and 8/8 on the queued message in an earlier run), every
recipient row gains `withdrawn_at`/`withdrawn_by`, queued push and Telegram rows
become `skipped`, the group reports its withdrawn count and drops the action,
a repeat does not queue a second job, and a student gets 403. No broker exists
in the disposable environment, so the verifier stubs `enqueue_admin_operation`
and runs the real task function; the view path is the same one every other
admin operation uses. `manage.py check` clean, `makemigrations --check` no
changes, 197 templates compile, chat/notification/drawer/overflow suites green,
admin sweep 36/36 -> 200, scoped encoding audit clean.

### Scanner records immediately and phones keep their labels (10 November 2026)

Two units: the admin scanner no longer asks for a mode per scan, and phone
layouts no longer drop control labels.

**Phone labels (option A1).** `admin_workspace.css` used to hide every
`.aw-page-actions .aw-btn span` at `max-width: 720px`, leaving icon-only
buttons whose icons are `aria-hidden`, so the controls had no visible and no
accessible name (measured: 3 unnamed page actions on attendance and students,
2 on background jobs, 1 on notification history; labels returned at 721px).
The rule now keeps the label in a compact form (10.5px, tighter padding, icon
14px, wrap allowed); the same treatment keeps the promotion stepper step names
(previously `display: none` under 720px), and the quiz table-tools
`.column-controls` wraps instead of clipping the second action. The topbar
`Create`/notifications/background-jobs buttons already carried `aria-label`, so
the intentional topbar compaction (breadcrumb, user name, search placeholder,
Ctrl-K hint) is unchanged. Audit: `tmp/ui-audit/audit_admin_mobile.py` walks all
admin routes at 390px and 720px; unnamed visible controls are now 0 on every
page audited, and the phone screenshots keep every action readable.

**Scanner (immediate save, exit as a one-shot toggle).** The camera opens on
load (the previous "Open Camera" button only appears when the browser blocks
auto-start, e.g. a permission or gesture rule). A decoded `/scan/<token>/`
code is posted with fetch to the existing `record_attendance` endpoint
(`POST /scan/<token>/entrance|exit/`) instead of navigating to
`scan_preview`; the response prints in `#scan-feedback` over the running
camera (name, action, course, time; error tone for 400/409), a short WebAudio
tone and vibration fire, and the recent-scans table gets the new row prepended
(bounded to 6). `#scan-mode-toggle` arms exit for exactly one scan, shows the
armed state in the chip/toggle/frame, and returns to entrance after the attempt
whether it succeeded or was rejected. The same decoded code is skipped for five
seconds client-side (`CODE_CACHE_MS`), a single request is kept in flight with a
one-slot pending queue, and the detection downscale is 720px. `scan_preview`
stays unchanged for direct links; the manual lookup form now posts with fetch,
gets `{token, student}` from a JSON branch in `student_lookup`, and records
immediately with the current mode. `record_attendance` answers now include
`student {name, username}` and `course`, including on 400/409 payloads, so the
banner can name the student for rejections.

**JavaScript catalogue language.** `/jsi18n/` sat outside `i18n_patterns`, so
its language came from the session cookie: an English page received the Arabic
catalogue and every `gettext()` string drawn by JS (scanner feedback included)
rendered Arabic. The route now lives inside the localized patterns;
`{% url 'javascript-catalog' %}` yields `/en/jsi18n/` or `/ar/jsi18n/` and the
catalogue matches the page language (verified: "Entrance" -> "Entrance" in en,
-> Arabic in ar).

Files: `views.py` (record_attendance payload, student_lookup JSON branch),
`static/js/scanner.js` (rewritten), `templates/partials/scanner_content.html`,
`static/css/admin_workspace.css` (A1 labels, stepper labels, tool wrapping,
scanner feedback/mode styles), `learning_platform/urls.py` (catalogue route),
`locale/ar/LC_MESSAGES/django.po` + compiled `.mo` (13 new entries).

Verification: `tmp/ui-audit/verify_scanner_flow.py` drives a fake Chromium
camera with a stubbed `jsQR` queue at 1440x900 and 390x844: camera starts with
no button press, one entrance POST per code, the same code is not posted again
inside five seconds, exit arms and posts `exit` then resets to entrance, the
duplicate entrance returns the error banner and keeps one row, the manual
lookup records and stays on the scanner, recent rows prepend and stay bounded,
and page actions/stepper keep their labels on phones. Also green: `manage.py
check`, `makemigrations --check` (no changes), chat/notification/drawer/
overflow/withdrawal suites, admin sweep 35 routes -> 200, `node --check` on both
admin scripts, scoped encoding audit (536 files). Screenshots:
`tmp/ui-audit/scanner-immediate-1440.png`, `phone-quiz-labels.png`,
`phone-scanner-ar.png`.

Risk: iOS Safari can require a gesture before `getUserMedia`, which is why the
fallback button remains; the five-second code cache is per page load and does
not replace the server's duplicate rule.

Review pass after the first push (same day) found and fixed four defects the
browser test could not catch:

- a failed `video.play()` or a second start request left an orphan camera
  stream running (the camera indicator stayed on); every start now stops an
  existing stream and a failure stops the tracks it just opened;
- an HTML answer (login redirect for an expired session) was parsed as `{}`
  and counted as a recorded scan; only a `status=recorded` JSON answer is
  treated as success, and a 403 shows "Your session ended. Sign in again and
  reload the scanner." without writing anything;
- the live recent row printed the raw `scan` enum value instead of the display
  label; the response now carries `source_label`;
- a deliberate lookup inside the five-second cache window failed silently; it
  now reports "This student was scanned a moment ago." while a camera re-read
  of the same code stays quiet.

Also hardened: a malformed percent-escaped token skips the rejection message
(now caught), the action placeholder is replaced before the token so a crafted
token cannot consume it, the lookup error path distinguishes a refused session
from an unknown student, and `get_student_attendance_context` prefetches
`course_offering__course` so naming the course in the banner adds no query per
scan.

### Fixed: opening the drawer left a gap under the shell (10 November 2026)

Reported as an empty band and a stray scrollbar when the drawer opens on the
attendance and notification-history pages.

Root cause: the drawer locked the page with `body.aw-drawer-open
{ overflow: hidden }`, which removes the scrollport the sticky rail and sidebar
pin to. The page kept its scroll offset, so both columns were laid out at that
offset (measured: rail top -206, bottom 724 in a 930px viewport) and the shell
stopped 206px above the bottom - the visible band. `scrollbar-gutter: stable`
then also reserved the 17px gutter while the scrollbar was gone, shrinking the
shell to 1909px under a 1926px overlay (a seam at the inline end).

Fix: the page is locked by pinning it to the top instead of hiding the overflow
in place. `admin_shell.js` remembers `scrollY`, adds `html.aw-scroll-locked`,
scrolls to 0 while the drawer covers the page, and restores the offset on close;
the CSS locks `overflow` on the html/body pair and releases the gutter while
locked (`scrollbar-gutter: auto`), so the shell keeps the full window width and
the rail/sidebar keep spanning the viewport. No template or query changed.

Evidence (`tmp/ui-audit/verify_all_drawers.py`, Chromium, page scrolled to
180-240px before opening, at 1919x987 and 1440x900): every drawer entry point -
attendance row, notification recipients, app-release form, banner form, media
job, Telegram broadcast and the calendar day agenda - opens with `scrollY` 0,
rail and sidebar spanning the full viewport, `documentElement.scrollWidth ==
innerWidth` (no horizontal overflow), drawer content `scrollWidth <=
clientWidth`, and no descendant painting outside the drawer; Escape restores the
operator's scroll position and the rail still spans the viewport.
`tmp/ui-audit/verify_drawer_overflow.py` covers the two reported pages with the
same assertions plus a horizontal-overflow check after close. `manage.py check`
clean, `makemigrations --check` no changes, `node --check admin_shell.js`, all
other suites green, admin sweep 36/36 -> 200, scoped encoding audit clean.

### Fixed: table rows leaked the clipped table height into the page scroll (10 November 2026)

Reported as "adding rows to `tbody` adds empty space instead of scrolling
inside the table" on background jobs and attendance (any list table).

Root cause: `app.css` defines `.visually-hidden { position: absolute; ... }`,
and the shared table markup renders one hidden label per row
(`<span class="visually-hidden">: <row label></span>`) plus a hidden `<caption>`.
Nothing inside `.aw-table-wrap` was a positioned ancestor, so those boxes took
the viewport as their containing block: an absolutely positioned box is **not
clipped by an ancestor that is not in its containing-block chain**, so their
document-positioned 1x1 boxes extended the page scroll height by the hidden part
of every row. The wrap itself scrolled correctly all along - the page simply
grew underneath it, which is why the "space" scaled with the row count and the
page could scroll far past the card.

Fix: `body.aw-admin .aw-table-wrap` and `body.aw-admin .aw-matrix-wrap` are now
`position: relative`, so the scroll region is the containing block for its
absolute descendants and clips them like everything else. No markup, JS or
query changed.

Evidence (`tmp/ui-audit/verify_table_overflow.py`, background jobs with 25 rows):
`documentElement.scrollHeight` went 1754 -> **1133** at 1919x1034 (content
height), 1815 -> **1103** at 1440x900 and 2530 -> **1208** at 1150x1034; the
wrap still scrolls internally (scrollHeight 1429 vs clientHeight 703 at 1919),
scrolling it to the end reveals the last row, and `window.scrollY` stays 0.
Forcing `position: static` on the wrap in the console re-creates 1815 and
restoring the rule returns 1103, which pins the cause to that rule. The users
page (1059/1027) and the attendance/grade matrix wrapper (styled
`position: relative`) are covered too. `manage.py check` clean,
`makemigrations --check` no changes, 197 templates compile, admin sweep
36/36 -> 200, scoped encoding audit clean.
- Mobile: `.aw-page--chat` height is `calc(100dvh - var(--aw-chat-offset))`
  where the token is the top bar plus the active breakpoint's workspace padding
  (116 default, 134 at 991.98, 122 at 720). Below 1180px the student rail is
  hidden; below 900px the workspace shows **one pane at a time** - the inbox
  fills the screen with the conversations column and an open conversation fills
  it with the thread. The empty panel is hidden, the page head yields its height
  while a conversation is open, and a phone-only back control in the chat head
  (`.aw-chat-back`, chevron mirrored for RTL, canonical `#display-page` +
  `#page-region` navigation) returns to the inbox. The page head description is
  hidden at 720 and chat inputs use 16px there so iOS does not zoom on focus.
  The width queries are declared after every base chat rule, because rules that
  set `display` (rail, empty panel, head) otherwise win on source order.

Arabic: added "Conversations", "Quick links", "Search conversations",
"Student context" and "Back to conversations"; the chat template labels now
resolve in Arabic (`tmp/ui-audit/check_chat_msgids.py` reports 0 missing).
`django.mo` was compiled with `manage.py compilemessages -l ar` after
`msgfmt -c` passed, which also clears the previously stale catalog.

Verification (host Python 3.11 / Django 5.2, disposable SQLite
`chat_repro.sqlite3`, Chromium 157):

- `manage.py check` clean; `makemigrations --check --dry-run` -> no changes;
  193/193 templates compile; scoped `audit_text_encoding` clean
  (`management_system` 485, `locale` 2, `learning_platform` 6 files). The
  repo-wide audit remains red only on the pre-existing
  `docs/pending/lms_student_intelligence_architecture_prd.md`.
- `tmp/ui-audit/verify_chat_layout.py`: 60 assertions over the inbox, the
  conversation page, panel/items/poll fragments, list pagination (25/page),
  active-row survival, linked-user fragment and the non-HTMX redirects.
- `tmp/ui-audit/verify_chat_dom.py`: AR and EN, 0 duplicate ids, 0 unlabelled
  fields, 0 nameless buttons, no multi-line `{# #}` comment.
- `tmp/ui-audit/verify_chat_layout.py` also asserts the bubble anatomy (head,
  text, time order; a delivery pill and a `<time>` on every bubble; no
  `.aw-msg-meta`), and `tmp/ui-audit/probe_jobs_overflow.py` reports the
  page/viewport bottoms and any overflowing element.
- `tmp/ui-audit/smoke_chat_posts.py`: reply, mark-read, claim and release each
  return exactly one panel root, no list and no full page.
- `tmp/ui-audit/review_chat_queries.py`: query budget above.
- `tmp/ui-audit/verify_chat_browser.py` (Chromium, real dev server): shell and
  rail reach the viewport bottom at 1919x1031 and 1366x768; inbox is two
  columns with an internally scrolling list and no document scroll; opening the
  45-message conversation yields three non-overlapping columns in one row,
  thread scrolls and opens at the newest message, URL follows the conversation;
  the message poller actually fires after the panel swap and never injects a
  full page; Back restores the empty inbox; hard refresh renders the same three
  columns; search narrows and restores the list; 1919/1280/1024 widths keep the
  list and thread side by side, and at 390x844 and 768x1024 the inbox fills the
  screen with the conversations pane, tapping a row swaps to the thread (page
  head hidden, back control visible, composer inside the viewport), the thread
  scrolls to the newest message, the document does not scroll, and the back
  control restores the conversations pane. No horizontal overflow at any width.
- Admin route sweep 36/36 -> 200.

Database: none. No model, migration, schema, data, permission, route or
dependency change. The disposable `chat_repro.sqlite3` (gitignored) is local
verification data seeded by `tmp/ui-audit/seed_chat.py`; re-running the chat
scripts needs that seed.

Known limits: real Telegram send/receive, media and attachments were not
exercised (no bot token; that path is unchanged). The conversation list stops
polling after loading page 2+ (pre-existing bounded behaviour). Filtering the
list on a conversation page intentionally does not push a URL, so the active
row highlight is not restored by that later list swap (the panel head still
identifies the student).

## Latest documentation unit (9 November 2026) - student PWA specification

Created and indexed [the PWA specification](docs/pending/PWA_OFFLINE_LIBRARY_PUSH_PASSKEY_SPEC.md).
It maps current Django/mobile owners and describes the student-facing scope:
installability, Web Push, a page for explicitly downloaded audio/PDFs and
WebAuthn passkey login. The document includes diagrams, proposed source
changes, browser/server tools, candidate dependencies requiring explicit
approval, proposed .env variables and self-test steps.

Follow-up (10 November 2026): the user confirmed that the PWA/offline library
remain student-only while passkeys cover all browser accounts. Offline media is
encrypted at rest and unlocked by one local user-verification step; biometric
or OS PIN/passcode is accepted. Keep access available through backgrounding and
inactivity until explicit logout/account switch; disable offline media if
secure encryption/unlock support is unavailable. Best-effort protection does
not prevent screenshots or extraction after decryption. Clear downloads on
logout/account switch and remove revoked media on the next online access check.
Recheck server media authorization on every request; password login may access
online media. Push covers all eligible student notifications with global opt-in,
generic lock-screen text and authenticated related-page navigation. Use native
PDF viewing where available and browser quota reporting. Production WebAuthn
origin: https://bibleinstitute-eg.org; staging origin remains to be supplied.
VAPID subject URI is optional. The user has not approved candidate dependency
additions.

No application code, dependency, .env, migration, deployment or database was
changed. The pending spec is git-ignored by the repository policy. The scoped
encoding audit ran on docs/pending and found no violation in this spec; it
exited nonzero for 60 existing typographic-character lines in
lms_student_intelligence_architecture_prd.md. The file-specific audit argument
is unsupported because --path requires a directory. Next safe step: review
candidate libraries and browser/authenticator local encryption support before
requesting package approval or implementing; obtain the staging origin.
The related pending index is docs/pending/README.md.

## Previous documentation unit (8 November 2026) - student intelligence review

Created [the review](docs/pending/STUDENT_INTELLIGENCE_PRD_REVIEW.md), indexed in
`docs/pending/README.md`. It fact-checks the PRD against current source, records
the owner's decisions D1-D10, and measures the revised gate, pgvector, PG18
Arabic FTS and a Celery burst in a disposable sandbox. Decisions: weekly quizzes
lock from attempt start until submission while finals lock while visible;
submission unlocks; exact scan plus `arabic` FTS for MVP; single web slot outside
deploys; subject-scoped canonical reuse with review; transcripts blocked with the
assistant during assessments; 4 questions per message and 12 per hour; one-subject
pilot. The gate is one SQL statement (1.55 ms p50 weekly scope, 1.71 ms diploma
scope) and matched a Python reference 300/300. No implementation was started.

The implementation branch lives in a separate worktree:
`D:\Bible Institue\LMS\lms\bibleinstitute-student-intelligence`, branch
`feature/student-intelligence` at 8f45e13, with the instruction files, docs and
sandbox copied in and `.env` deliberately not copied. Sandbox evidence is
`tmp/study_intel_sandbox/` (disposable, not tests). No application, schema,
dependency, provider, commit or migration change. The repo-wide
`audit_text_encoding` remains red only on the PRD's typographic punctuation
(pre-existing).

## Student experience prototype (9 November 2026)

Created the standalone [student-redesign prototype](prototype/student-redesign/README.md)
with [route/contract audit](prototype/student-redesign/CONTRACT-AUDIT.md). It
covers ten dynamic authenticated student views (My learning, course workspace,
lesson, quiz states, calendar, profile/QR, notifications, graduates, graduation
album and Android app download) plus a review hub. Public
Home/About/Program, the admin workspace and all Django code were left untouched.
The prototype is static, uses no external dependency and introduces no route,
schema, data, permission or provider change. Generated pages are built by
`prototype/student-redesign/_build/build.py`; real Arabic pages are generated by
`_build/translate_ar.py` into `prototype/student-redesign/ar/`.

Resolved decisions: `/courses/` remains the landing page; graduates and app
download are included; the later production port keeps the existing `sd-*` /
Psalmodia layer; progress/average values use existing bounded facts or fall back
to counts/omit; mobile uses bottom tabs at 720px and below.

Review pass (9 November 2026): all 16 operator comments are included. Arabic now
uses a larger Tahoma/Segoe UI reading stack; filled buttons and pills use
stronger contrast; My learning has collapsible year groups with previous years;
the wide next-meeting card is present; course content is direct lectures plus a
separate quiz group; lesson parts are stacked with no
tabs and a PDF viewer with production-style controls; the quiz has no exit X or
Save and exit, has high-contrast selection, unanswered-question validation and
detailed question/answer review; calendar stays on the active scope.
Second review: lesson About/Lesson outline removed; quiz navigator is side-column
on desktop and below-question on mobile; ordering/matching review is line-by-line
with the student answer; warning/info student alerts added with per-banner
dismiss; course row separators strengthened and Arabic content text enlarged.

Validation: 11 English and 11 Arabic pages at 1440/1024/768/390/360 with no body
overflow or console errors; Arabic pages are `lang="ar"` / `dir="rtl"` with no
untranslated visible English except technical tokens; language switch, quiz
states, gallery lightbox and other interaction probes pass; HTML parser finds no
duplicate IDs or missing local links; `node --check` passes; scoped
`audit_text_encoding --path prototype/student-redesign` passes all prototype text
files. The repo-wide encoding audit remains red only on the pre-existing
`docs/pending/lms_student_intelligence_architecture_prd.md` typography.

## Admin UI rebuild program (started 9 November 2026)

The operator approved the full audit recommendations: rework the admin UI/UX to
match `prototype/admin-redesign` exactly, admin only, with business logic,
schema, routes and permissions unchanged. Two settled decisions from that
approval:

- `crispy-bootstrap5` is removed from the admin rendering path and replaced by
  one `aw_field.html` partial plus one form mixin that assigns `aw-*` widget
  classes in Python. The package stays installed only until the non-admin
  surfaces migrate; that removal is its own tracked step.
- Every prototype surface that is absent today must exist in its prototype
  place (drawers, context strips, KPI strips, tabs, steppers), and page content
  must not absorb what belongs in a drawer.

Controlling documents: [the phased plan](docs/current/ADMIN_UI_REBUILD_PLAN.md)
and [the parity audit](docs/current/ADMIN_UI_PARITY_AUDIT_2026-11-09.md).
Phases: P0 foundations (typography, primitives, form contract), P1 shared shell,
P2 Telegram, P3 People, P4 Curriculum, P5 Academic and Attendance, P6 Media,
Reports and Site plus UI kit, P7 removal and full review.

### Completed unit: P0.1 Arabic typography layer (9 November 2026)

- `management_system/static/css/admin_workspace.css` gained section 1b
  "Language typography": 30 rule blocks, 55 `html[lang="ar"]` selectors.
- Arabic now uses the approved reading stack (Tahoma, Segoe UI, Arial) - the
  same decision as the student redesign - with a 15px base and 1.75 line-height.
- Tracking and uppercase are reset for Arabic on every selector that set them:
  eyebrow, sidebar label, sidebar heading, field labels, KPI label, table head,
  matrix head, meta label, storage stat, level group row, message meta.
- Title tracking is neutralised (`aw-page-title` `letter-spacing: 0`,
  `line-height: 1.35`, clamp 26-34px); `aw-kpi-value` is 30px with zero tracking.
- Small labels move above the Arabic legibility floor: eyebrow, side label, KPI
  label and table head 11px; field labels 11.5px.
- Reading and control sizes step up: page description 13.5px, table 12.5px,
  buttons 13/12/13.5, inputs min-height 40px at 13.5px, sidebar links 40px at
  13.5px, chat conversation and message text 12.5px.
- The Latin scale is untouched: base 13.5px, the Latin UI and display stacks and
  every prototype token remain exactly as ported.

Verification: `manage.py check` reports no issues; stylesheet braces balance
(791/791); the new block is Arabic-scoped only (0 Arabic characters added to the
stylesheet); `audit_text_encoding` does not flag the stylesheet.

Next safe step: P0.3 form-rendering contract (`partials/components/aw_field.html`
plus the form mixin in `management_system/forms.py`), then remove crispy from the
nine admin templates that load it. P0.2 primitives are added with their first
consumer rather than in advance, so no unused CSS is introduced.

### Completed unit: P0.3 admin form-rendering contract (9 November 2026)

- `management_system/forms.py` owns widget classes now: `AwFormMixin` walks
  `self.fields` and assigns `aw-input` / `aw-select` / `aw-textarea` /
  `aw-check-input` by widget type through `apply_aw_widget_classes`, preserving
  existing attrs (placeholder, `dir`, `min`, `step`, `accept`, `type`) and
  replacing retired Bootstrap names (`form-control`, `form-select`,
  `form-control-sm`, `form-select-sm`, `form-check-input`). Hidden inputs are
  skipped. Canonical bases `AwForm` and `AwModelForm` sit on the mixin.
- New partials: `partials/components/aw_field.html` (one bound field: label,
  required marker, control, hint, errors; checkbox branch renders the control
  beside its label as `.aw-field--check` + `.aw-check`) and
  `partials/components/aw_form_fields.html` (all visible fields, then hidden).
- Converted forms: `UserCreationForm` and `CourseForm` to `AwModelForm`
  (`UserUpdateForm` inherits), `ApplicationAdminForm` and `SignupSettingsForm`
  to `AwModelForm`, `CSVUploadForm` to `AwForm`. Student and public forms
  (`UserLoginForm`, `SignupForm`, `SignupDetailsForm`,
  `MissingApplicationDocumentsForm`, `AcademicPaymentForm`) are untouched.
  `CanonicalUserAdminForm` is used only by Django admin (`admin.py`), not the
  workspace, and was left alone.
- Converted templates: `signup_settings_content`, `dashboard_form_content`,
  `application_review_content`, `user_detail_content`,
  `user_bulk_form_content`. Each renders
  `<div class="aw-form-grid">{% include "partials/components/aw_form_fields.html" with form=... %}</div>`
  and its action row now uses `.aw-form-actions` instead of Bootstrap
  `mt-3 d-flex`. `{% load crispy_forms_tags %}`, `as_crispy_field` and
  `form|crispy` are gone from the admin shell and the five wrapper templates.
- CSS: `.aw-field` label now sets `margin-bottom: 0` so Bootstrap's reboot
  margin no longer doubles the 4px label gap; added `.aw-field--check`,
  `.aw-check`, `.aw-check input` and `.aw-check-list` beside the existing field
  rules. No new legacy class was introduced.

Verification: `manage.py check` clean; all 179 project templates compile;
`verify_forms.py` reports every sampled widget carrying an `aw-*` class with no
retired class; `render_field.py` renders text, textarea, select and checkbox
fields with the canonical structure, the required marker only on required
fields and the checkbox branch inline; zero `crispy` references remain outside
student/public templates; the five converted partials contain zero
`form-control`/`form-select`/`form-label`/`as_crispy` references;
`audit_text_encoding` clean.

Known open item: `display_quiz.html` still loads `crispy_forms_tags` without
using it. It is the shared student exam template, so it is deferred to the
student surface pass rather than touched here.

Next safe step: Phase 1 shared shell components (pager footer always visible
with info first, bulk bar under the table, drawer trigger contract, real tab
and stepper states, filter-bar consolidation, icon unification in shared
partials).

### Completed unit: P1 shared shell - pager and bulk bar (9 November 2026)

- `partials/pagination.html` rewritten to the prototype anatomy:
  - the footer always renders when `page_obj` exists, so a single-page list
    still reports "Showing 1-5 of 5"; previously the whole footer was gated on
    `has_other_pages`.
  - `.aw-page-info` now precedes the `<nav>` (prototype renders the range on the
    start side and the pager on the end side).
  - chevrons come from the shared sprite (`#i-chevron-left` / `-right`, RTL
    mirrored through `request.LANGUAGE_CODE`) instead of Font Awesome, and the
    "Previous"/"Next" words and Bootstrap `d-none d-md-inline me-1` utilities are
    gone.
  - the ellipsis is a non-interactive `.is-gap` span, not a disabled button.
  - every existing argument is preserved: `pagination_query`, `page_param`,
    `base_url`, `item_label`, `aria_label`, `wrapper_class`, and the HTMX
    pass-through set.
- `partials/table_and_pagination.html`: the `.aw-bulkbar` moved out of the white
  `aw-table-tools` row to directly after the pagination include, so it is a
  sticky bar at the table foot as in the prototype. It is guarded by
  `{% if view != "application" %}` because the applications branch has no
  Alpine root yet; selection, delete, clear, quiz recalculation and the signed
  token are unchanged. The selection label now uses `.aw-count`, and the
  clear/delete controls use sprite icons.
- `admin_workspace.css`: `.aw-bulkbar` is `position: sticky; bottom: 0;
  z-index: 4` with an inline `.aw-count`; the duplicate mobile sticky rule and
  the unused `.aw-bulkbar .aw-clear` rule were removed. Added
  `.aw-table-foot--spaced` for standalone footers and replaced the two
  Bootstrap `wrapper_class="mt-3"` callers (attendance, grade matrix).
- Drawer trigger contract recorded in the plan: `data-aw-drawer` plus optional
  title/subtitle, response body inserted into `#aw-drawer-body` with HTMX and
  Alpine re-initialised; 403 and session-expiry states already handled by
  `admin_shell.js`.

Verification: `manage.py check` clean; 179/179 templates compile;
`render_pager.py` asserts the always-visible footer, info-before-pager order,
sprite chevrons, `is-gap` ellipsis, single-page range and RTL chevron
direction; `assert_bulkbar.py` asserts the bar sits after the pager, outside the
tools row, declared once and guarded for applications; `audit_text_encoding`
clean.

Next safe step: Phase 2 Telegram rebuild (three columns with the student context
rail, list search plus All/Unread/Pending chips wired to the existing
`search`/`status` parameters, reduced row and bubble anatomy, composer inside the
thread column, chat head reduced to the prototype actions).

### Completed unit: P2 Telegram rebuild (9 November 2026)

- Layout is now the prototype surface: `.aw-chat-layout` (290px conversation
  column + fluid panel) with the panel itself split into thread and a 285px
  student context rail. The rail lives inside `#telegram-chat-panel`, so the
  existing panel fragment keeps owning it with no new endpoint.
- Conversation column: `.aw-chat-list-head` carries a search field and the
  All / Unread / Processed chips. Search is live (`input changed delay:250ms`)
  and both controls target `#telegram-conversation-list` with
  `hx-select`/`hx-swap`/`hx-push-url`, using the `search` and `status` query
  parameters the view already supported. Unread shows `unread_count`.
- Row anatomy reduced to the prototype set: avatar, name + time, one-line
  preview, one status pill. Username, level, message count, chevron and the
  second pill are gone; the status branch logic is unchanged.
- Thread: `.aw-chat-thread`, `.aw-msg--in/out` bubbles with a `.aw-msg-meta`
  line, `{% ifchanged %}` day separators, attachments as image/video/audio/
  link. The per-message header row (role + content type + timestamp) and the
  `text-white` direction utilities are gone.
- Composer: `.aw-composer` with `.aw-composer-row` (textarea + send),
  `.aw-composer-actions` (attach + voice recorder) and a hidden `.aw-file-input`.
  Every hx-*, csrf, `reply_to_message_id`, `supportVoiceRecorder` hook and the
  polling controller are byte-for-byte preserved.
- Chat head reduced to avatar + name/level/@username + Student 360 link + the
  existing claim/release/mark-read forms. The Refresh and Back links and the
  two metadata stacks moved into the rail as real `aw-kv` rows (Phone, Email,
  Level, Created, Last message) plus quick links (Student 360, Attendance,
  Grades, Payments) and the admin-only note.
- `telegram_forms.py`: reply widgets moved off Bootstrap names to `aw-textarea`
  and `aw-file-input` (centralized in Python, as agreed).
- JS: `telegram_chat_pagination.js` now dedupes on `[data-chat-user-id]`;
  the conversation poller queries `.aw-chat-list-ul`, which the markup emits.
- Icons: added sprite symbols `i-paperclip`, `i-microphone`, `i-stop`, `i-reply`
  and replaced the Font Awesome paperclip/microphone/stop/reply/alert icons in
  the chat surfaces. Added `.aw-avatar > img` (object-fit round image) and
  `.aw-spin`, which removed all inline `style` attributes from the chat markup.
- Filter-chip filtering, row selection and claim/read/delete endpoints are
  unchanged; no view, model, url, queryset or permission changed.

Verification: `manage.py check` clean; 179/179 templates compile; `node --check`
passes on the chat JS; `verify_telegram.py` reports no `tg-chat-*` in templates
or JS, all five required ids present, the aw-chat class contract present in
markup and zero Bootstrap utility classes; `audit_text_encoding` clean;
stylesheet braces 836/836.

Deferred cleanup (tracked, not a runtime defect): the legacy `tg-chat-*` rules
in `app_admin.css:1274-2130` (855 lines) are now dead and must be deleted in P7.
Templates and JS no longer reference them.

### Completed unit: P3 People (9 November 2026)

Applications
- `applications_dashboard_content.html`: the two extra filter cards are gone.
  The tab strip is a bare `aw-tabs` on the canvas and one `aw-card` with
  `aw-card-body--flush` owns the search row (`aw-table-tools`), the
  `#applications-workspace` body, the table and the footer. The hidden
  `#application-bulk-result` block and every hx/data hook are unchanged.
- `application_review_content.html`: identity band (`aw-identity` with an
  `aw_avatar` xl, name, username/email/phone meta, status + study mode +
  identity chips), an `aw-context-strip` (application number, submitted,
  reviewed by), then `aw-grid--main-rail`: main = edit card, application
  summary (`aw-kv` rows) and documents; rail = Decision card (note and
  enrollment scope always visible, out of the Alpine edit toggle) plus a
  Review checklist. Decision/activate/decline/reopen/delete form contracts are
  unchanged.
- `table_and_pagination.html` **application branches only**: checkbox header
  and cells use `aw-cell-check`, the name cell is an `aw-cell-main` identity
  block, status renders through `aw_status_pill`, actions use `aw-row-actions`.
  Every other view branch is untouched and still carries its legacy classes for
  Phases 4-6.

Students and settings
- `tables/user_rows.html`: `aw-cell-main` identity, `aw-cell-check` and
  `aw-row-actions` replace `column-checkbox` / `column-actions`.
- `dashboard_form_content.html`: `aw-editor-grid` with the form card in the main
  column and an `aw-editor-rail` summary built only from context that exists.
- `signup_settings_content.html`: three named cards (Signup state, Public form
  copy, Closed page) with the new `.aw-switch` toggle for `is_open`; the rail is
  omitted because the view supplies no preview data (noted in the template).
- `historical_intake_content.html`: every Bootstrap row/gutter/column/form-check
  construction replaced by `aw-form-grid` + `aw-field`; the records table uses
  `aw-cell-main` plus pills and keeps the inline promotion form compact.
- `user_detail_content.html`: identity band plus one merged summary card, with
  the actions moved into the page head slot.

CSS added (first consumers in this phase): `.aw-switch` + `.aw-switch-track`
(RTL-aware), `.aw-identity`, `.aw-identity-main`, `.aw-identity-meta`,
`.aw-identity-chips`, `.aw-mt-2`, `.aw-mt-3`, `.aw-doc-image`, `.aw-doc-frame`.

Integration fixes applied by the lead after the two workers returned: replaced
the remaining `ps-inline-form` with `aw-inline-form` in the review page,
converted the document utilities (`img-fluid rounded border`,
`ratio ratio-4x3`, `mt-2`) to `aw-doc-image` / `aw-doc-frame` / `aw-mt-2`,
swapped the signup-settings inline `style="grid-column"` for a plain
`aw-stack`, replaced the last Font Awesome spinners on these pages with
`aw-spin` sprite icons, and removed the stacked legacy column classes from
`user_rows.html`.

Deliberately not built (no data or endpoint exists; reported instead of faked):
applications Export action and pending-count warning strip; signup public-page
preview rail; a historical-record View drawer (needs a new fragment endpoint).

Verification: `manage.py check` clean; 179/179 templates compile;
`verify_people.py` reports no legacy utility classes in the eight People
templates, the required ids present, and the aw contract present (`aw-tabs`,
`aw-table-tools`, `aw-cell-main`, `aw-switch`, `aw-editor-grid`, `aw-identity`,
`aw-form-grid`); `audit_text_encoding` clean; stylesheet braces 854/854.

### Completed unit: P4 Curriculum (9 November 2026)

Lesson editor
- The editor form now wraps the page head so the primary submit renders in
  `.aw-page-actions`; the two stacked autosave banners became one compact head
  indicator bound to the same `isSaving` / `lastSaved` state.
- Left column is a stack of "Lesson Details" and "Media parts". Each attached
  media link renders `.video-container.aw-part-card` > `.aw-part-head` (part
  badge, type tag, move up/down, remove) > `.aw-part-body` (`.aw-file-row`
  icon/name/key plus type, part and download fields). The Drive browser moved
  inside the card as a `<details>` whose summary is the `.aw-dropzone`; an
  action row offers "Attach existing file" and "Upload files".
- `lessonForm.js` changed only the `appendLessonFile` markup string so the
  JS-generated card and the server card are element-for-element identical
  (36 elements, same tag/class/attribute order). No method, event, selector or
  data flow changed.
- Rail keeps Publish checklist and Danger zone. Media-jobs and student-preview
  cards were omitted because the view context supplies no such data.

Quiz editor and lists
- `quiz_form_content.html`: head actions (Save) plus a compact autosave chip,
  one details card with the field grid, and rail cards for schedule, summary
  and checklist. The standalone Submit/Reset card is gone.
- `questions_rendering.html`: question cards are `.aw-q-card` >
  `.aw-q-head` (`.aw-q-num`, type select, points input, remove icon) >
  `.aw-q-body` (name, choices, add choice) **inside admin branches only**. The
  shared student exam branch is untouched: a guard-interval check proves every
  changed line lies inside an `{% if not is_student %}` block.
- `submission_dashboard_content.html`: page description, `aw-context-strip`
  (quiz, close date, submission count) and the canonical single-row filter bar.
- `content_qa_content.html`: each KPI now pairs its own label with its own
  value; issue groups render as cards with a count, pill and sample rows.
- `table_and_pagination.html` curriculum branches: `aw-cell-main` identity,
  sprite sort icons, `aw-row-actions`; the application branches were frozen.

CSS added with their first consumers: `.aw-dropzone` (container + hover/drag
state), `.aw-tag`, `.aw-q-card`, `.aw-q-head`, `.aw-q-num`, `.aw-q-body`,
`.aw-input--points`.

Arabic catalogue: 14 new msgids were appended to
`locale/ar/LC_MESSAGES/django.po` with Arabic translations (Media parts,
Add part, Attach existing file, dropzone hints, quiz-status note, total-grade
note, and the Content QA labels). A duplicate entry was detected and removed.
The catalogue parses cleanly (`msgfmt -c` reaches the write step with no format
error), but `.mo` compilation is blocked by this session's process-write policy,
so the compiled catalog is stale until someone runs
`python manage.py compilemessages` (no deploy step runs it today).

Deliberately not built: the admin submission detail still renders the student
exam shell (`display_quiz.html`); converting it needs its own change because it
is shared with the live student exam. Media-jobs and student-preview rail cards
have no view data. "Add part" has no JS method today, so the head control links
to the existing Drive picker instead of inventing behaviour.

Verification: `manage.py check` clean; 179/179 templates compile;
`verify_curriculum.py` reports the editor primitives present and no legacy
residue in the two editors; `node --check` passes on `lessonForm.js`; the
student-branch guard check reports every changed line in the shared question
partial inside an admin-only block; `audit_text_encoding` clean; stylesheet
braces 864/864.

### Completed unit: four reported admin defects (9 November 2026)

1. Stale quiz-operation message shown on entry without an operator action.
   - Root cause: the discovery endpoint (`GET /dashboard/quizzez/recalculate/`)
     fell back to the operator's **last completed** job, so every page load
     re-polled it and re-rendered the finished message. A browser without the
     sessionStorage marker replayed it forever.
   - Fix: discovery now advertises only `queued`/`running` jobs
     (`views.py`, `recalculate_quizzes`). A finished job stays reachable through
     its status URL for a client that is already tracking it.
   - UX: the status strip gained a dismiss button and auto-clears 12s after a
     terminal state (`tableManager.js`: `dismissRecalculationStatus()`,
     `clearStatusLater()`, `statusTimer` cleared in `destroy`).

2. Quiz row actions were a wall of wide text buttons that wrapped.
   - `table_and_pagination.html` action cell is now one compact `.aw-row-actions`
     cluster of `.aw-icon-btn` controls (9 icon buttons, 0 wide buttons),
     each with `title` + `aria-label`; destructive controls use
     `.aw-icon-btn.is-danger` (new CSS rule). Every action, `hx-*`, confirm
     message, CSRF token and Alpine handler is preserved, and the duplicate
     delete row for submissions was merged into the same cluster.

3. Blank area and horizontal scrollbar below the shell on short pages.
   - `admin_panel.html` marks the document root `class="aw-html"`; the stylesheet
     paints that root with the admin canvas colour, sets `min-height: 100%` and
     `overflow-x: hidden`, so a short page no longer shows a white band below
     the shell and no element can put a horizontal scrollbar on the window
     (wide tables still scroll inside `.aw-table-wrap`).

4. `Duration (minutes)`: 0 now means "no time limit", and the default is 0.
   - `Quiz.duration_minutes` default 60 -> 0 plus
     `migrations/0110_alter_quiz_duration_minutes_default.py` (chained after
     0113 because a later migration already existed locally; `makemigrations
     --check` reports no changes).
   - `quiz_attempts.py`: a zero duration sets `deadline = closing` instead of
     `now + 0`, so the attempt is bounded only by the quiz window.
   - Import/create defaults moved from 60 to 0 (`views.py` three call sites,
     `quiz_import.py` display projection).
   - Admin quiz form: value defaults to 0, a hint explains "0 means no time
     limit: the attempt is bounded only by the quiz closing date", and the rail
     summary renders "No limit" instead of 0.
   - Student-facing copy: the notification body and the Telegram quiz briefing
     now say "No time limit..." when the duration is 0 instead of "0 minutes".

Verification: `manage.py check` clean; `makemigrations --check` -> "No changes
detected"; 179/179 templates compile; `node --check` passes on `tableManager.js`;
`verify_four_fixes.py` asserts all four fixes in source (discovery filter,
dismiss/auto-hide, icon cluster with every label preserved, aw-html guard,
model default + migration + deadline branch + form presentation); stylesheet
braces 866/866; `audit_text_encoding` clean.

Open notes: six new msgids were added to `locale/ar/LC_MESSAGES/django.po`
("No limit", the two no-time-limit sentences, the 0-means-no-limit hint,
"Please enter a duration", "Dismiss"); `django.mo` is still stale because this
session's process-write policy blocks `msgfmt`/`compilemessages`. The student API
payload still sends `duration_minutes: 0`; the mobile app should treat 0 as
"no limit" when it renders that field.

### Completed unit: admin submission detail separated from the student exam (9 November 2026)

- New `templates/submission_detail.html` (extends `admin_panel.html`) and
  `partials/submission_detail_content.html`. The page renders the workspace
  head, a context strip (student, quiz, final grade), an answers card that
  includes `questions_rendering.html` with the unchanged `questions[...]` field
  names, a correction submit action when the operator may grade, and a rail with
  the submission summary.
- `submission_user` (views.py) now renders `submission_detail.html`. It also
  fixes a data bug: the page used `request.user.username` as the *student* label,
  so the admin saw their own username; it now uses the graded student's full
  name or username.
- The POST branch, `unpack_quiz_form`, the grading transaction and the
  correction field names are untouched. `display_quiz.html` is byte-identical
  (`git status` clean), so the student exam, preview and taken-view routes are
  unaffected.
- Two new msgids: "Quiz submission", "Back to submissions" (plus "Answers",
  "Submission" and the manual-correction note). Arabic entries still need to be
  added and compiled.

Verification: seeded a quiz, question, submission and grade on the disposable
schema and requested the route as an admin. `/ar/...` and `/en/...` both return
200; the response contains `aw-dashboard-page`, `aw-context-strip`,
`aw-editor-rail`, `id="quiz-form"`, `questions[0]` and the "Submit Correction"
action, and contains **no** `sd-frame` and **no** `app_student.css`, i.e. the
student exam shell is gone from the admin page.

Follow-up for the review pass: `display_quiz.html` still carries an
`extended_view == 'admin_panel.html'` branch that no caller reaches now
(`extended_view` is only passed as `base.html`); it can be deleted safely
because it never matches on the student path.

### Completed unit: scanner result moved into the admin shell (9 November 2026)

- `templates/scan_preview.html` used to `{% extends 'base.html' %}` and render
  the public/student `sd-page` + `container` layout, so scanning an ID dropped
  the operator out of the workspace.
- It now extends `admin_panel.html` and renders an `aw-dashboard-page` with a
  page head, a context strip (username, study mode, academic year, date), two
  cards (course, record attendance) and the policy note.
- Preserved exactly: the `record-attendance` POST URLs for entrance and exit,
  both CSRF tokens, the ids `entrance-form`, `exit-form`, `entrance-btn`,
  `exit-btn`, `record-error`, `record-status`, the disabled reasons, and the
  inline recorder script contract. The script's class toggles now use
  `aw-btn--primary` / `aw-btn--gold` / `aw-btn--outline` instead of the
  Bootstrap/sd button classes.
- Decision recorded: the graduation gallery is **not** an admin surface. The
  admin navigation points at `graduation-gallery-manage` (already on the admin
  shell); `graduates/<scope_id>/` is the student/public album, so converting it
  would break the student experience and was deliberately left alone.

Verification: template compiles; rendered `/en/scan/<token>/` and
`/ar/scan/<token>/` as an admin on the disposable schema, both 200, both
containing `aw-dashboard-page`, `aw-context-strip`, `entrance-form` and
`record-status`, and containing neither `sd-page` nor `container py-4`.

### Completed unit: JS-created question cards match the server card (9 November 2026)

- `quizForm.js` `buildQuestionCard` now emits the same anatomy the server
  renders: `.aw-q-card` > `.aw-q-head` (`.aw-q-num`, `.aw-select.question-type`,
  `.aw-input--points` grade, `.aw-icon-btn.is-danger` remove) > `.aw-q-body`
  (hidden id, `.aw-field` name, answers section, correct-answer section).
- `buildChoiceRow` emits `.aw-choice-row` with `aw-input` + an icon remove
  button. Every functional hook is unchanged: `.question-card`,
  `[data-question-card]`, `.question-type`, `[data-choice-row]`, the
  `questions[...]` names and `data-action` values.
- `reindexQuestions` now also rewrites `.aw-q-num` so the visible number follows
  DOM order after add/remove, and the one `.card-body` parent lookup became
  `.aw-q-body, .card-body` so server cards and JS cards both resolve.
- Structured editors (order/match) keep their existing markup; they are already
  skinned by the admin stylesheet.

Verification: `node --check` passes; hook census confirms `aw-q-card`,
`aw-q-head`, `aw-q-num` (2), `aw-q-body` (2), `aw-choice-row`, plus the preserved
`question-card` (12), `data-choice-row` (4) and `question-type` (6) hooks.

### Completed unit: P5 Academic and Attendance (9 November 2026)

Shared primitive added first: a delegated tab controller in `admin_shell.js`
(`[data-aw-tabs]` root, `[data-aw-tab]` buttons, `[data-aw-tabpanel]` panels;
toggles `is-active`, `aria-selected`, `tabindex`, `hidden`). No page needs an
inline script and HTMX swaps keep working. CSS gained `.aw-tabpanel[hidden]`,
`.aw-drawer-table` / `.aw-drawer-scroll`, `.aw-th-sub`, `.aw-dl`, the
`.aw-cal-joined` joined month surface (with a phone min-height override), and the
calendar's inline-form rule now targets `.aw-inline-form`.

Academic
- `academic_setup_content.html`: real tabs with counts and panels; the previous
  `href="#..."` anchors are buttons wired to the controller. Default tab is
  derived from context (scope -> offerings, year -> levels, else years).
  Existing ids `#academic-years`, `#year-levels`, `#course-offerings` stayed on
  the inner cards, so every HTMX link and redirect target is unchanged. Year
  snapshot cards use `aw-kv`; weekday cells render `.aw-chip--teal` from real
  `meeting_weekdays` data.
- `levels_content.html`: prototype level cards (head, level pill, meta grid,
  divider, enrollments row); dropdown `href="#"` triggers became buttons bound
  to the same modal targets. Weekday chips were omitted because the levels view
  projects counts only - reported, not invented.

Promotion
- `promotion_evaluation_content.html`: real stepper. Each stage is a button with
  `data-aw-tab`; exactly one carries `is-active` and completed stages carry
  `is-done`, derived from context (`selected_scope`, `preview_rows`,
  `results_page_obj`). Promote is never marked done because no scope-level
  completion flag exists. The five stage sections became panels; every form,
  id, hx attribute and field name is unchanged. Added the context strip
  (year, level, formula kind, evaluation end) and made the results override form
  compact. The results action bar moved into the promote panel with its ids.
- `promotion_history_content.html`: context strip, `aw-cell-main` identity with
  an avatar and a Student 360 link, outcome pills, and the canonical filter
  tools. No KPI grid because the view supplies no aggregates.

Attendance, calendar, scanner
- `attendance_management_content.html`: the matrix now has **one column per
  meeting** (`Student` + N meeting columns + 5 counters + Score, colspan
  `meetings|length|add:7`) with `.aw-attend-cell--full/--partial/--none/--absent`
  and accessible status labels. The day detail renders per student in a
  full-width `<details>` with `.aw-drawer-table` (Date, Course, Entrance, Exit,
  By, Grade, Action) instead of the old Bootstrap collapse columns. The
  duplicated guidance line is printed once. Head actions (Scanner, Calendar,
  Reconcile, Settings) and one `aw-filter-bar` replaced the eight scattered
  filter fields. The 4-KPI grid was not built: only `student_count` and
  `meeting_count` exist.
- `calendar_month_grid.html` / `calendar_management_content.html`: admin month
  renders inside `.aw-cal-joined` (one bordered surface, collapsed interior
  borders); toolbar regrouped; every `.aw-calmg-*` hook, data attribute and
  modal kept. `calendar_day_sheet.js` no longer bails above 575.98px, so the day
  sheet opens on desktop (still a Bootstrap modal; a true drawer needs a
  fragment endpoint).
- `scanner_content.html`: camera card with frame/box/hint, checklist, aw form
  controls, same ids and handler contract.

Python-side widget centralization finished: `AcademicYearForm`,
`CourseOfferingForm`, `AcademicYearLevelWeekdayForm`, `AttendancePolicyForm`,
`HistoricalIntakeForm`, `ExceptionalCourseAssignmentForm`,
`HistoricalExistingBulkForm`, `OfferingCopyForm`, `QuizTypeForm`,
`PromotionFormulaForm`, `PromotionRuleForm`, `QuizExceptionalOpeningForm`,
`AnnouncementForm` and `LessonEditorForm` now inherit `AwForm`/`AwModelForm`.
Removed the post-`super()` re-assignment of `form-select`/`form-check-input` in
`OfferingCopyForm`, which was overriding the mixin.

Verification: `manage.py check` clean; 181/181 templates compile; the disposable
schema now carries a seeded academic year, so the **whole admin route sweep
passes 36/36 with status 200** (previously five routes raised
`AcademicYear.DoesNotExist` on an unconfigured database); `node --check` passes
on `calendar_day_sheet.js` and `admin_shell.js`; stylesheet braces 880/880;
`audit_text_encoding` clean; all phase verifiers (Phase 5, Curriculum, People,
four fixes, Telegram) report green.

Known items: four new scanner msgids need Arabic entries ("Scanner checklist",
"Align the QR inside the frame", "If the QR code is rejected, use the manual
lookup.", "A repeated scan is rejected and the recorded entrance or exit is
kept."); `views.py` still passes `matrix_column_count` which no template
consumes now; a true attendance-day drawer still needs a fragment endpoint.

### Fixed: admin dashboard 500 on the pending-applications queue (9 November 2026)

- Symptom: `GET /dashboard/` raised `FieldError: Field User.role cannot be both
  deferred and traversed using select_related at the same time` from
  `admin_today._pending_applications_queue`.
- Cause: the queue queryset combined `.select_related("role")` with
  `.only("id", "first_name", "last_name", "username", "date_joined", "city")`.
  Django refuses to traverse a relation whose FK column was deferred by `only()`.
  The queue never reads `role`, so the join was unnecessary.
- Why earlier smoke tests missed it: the query only executes when at least one
  pending application exists (`if count:`), and the disposable database had
  none.
- Fix: dropped `.select_related("role")`; the queue reads identity, city and
  date columns only. No other queue pairs `select_related` with an `only()`
  that omits the joined key (audited all five queues).
- Evidence: reproduced the exact exception with the old query shape and
  confirmed the new query returns rows; seeded a pending applicant and
  requested `/en/dashboard/` and `/ar/dashboard/` -> both 200 with the
  applicant rendered in the queue; full admin route sweep **36/36 -> 200**;
  `manage.py check` clean.

### Completed unit: P6 Media, Reports and Site (9 November 2026)

- Rebuilt: media jobs, media upload, R2 management and file list, gallery
  manage, combined report, grades matrix, payments matrix, progress, analytics,
  the transcript wrapper, app releases and banners.
- Media: upload now uses `.aw-dropzone` (three files reference it), file and
  folder grids use `.aw-file-grid` / `.aw-folder-grid`, R2 keeps every
  `#stat-*`, rename/info/create-folder and `data-r2-*` hook.
- Reports: `aw-context-strip` present across the report pages (14 partials now
  use it), `aw-kpi` strips where the views supply counts, canonical
  `aw-filter-bar` toolbars, `aw-cell-main` identity cells, and the grades matrix
  two-row header offset moved out of inline styles into
  `.aw-table thead th.aw-th-subhead`.
- Analytics city filter: kept the Bootstrap dropdown because the multi-select
  behaviour is owned by `application_analytics.js`; its row markup now uses
  `aw-check` instead of `form-check`. This is the one remaining Bootstrap
  component hook in an admin template and is recorded as accepted.
- Two speculative primitives (`.aw-chart` CSS bars and `.aw-donut`) were added
  during this phase and then removed: no template used them, and the existing
  report charts remain canvas-based. No dead CSS was left behind.
- Not built: the UI-kit page (a review artefact, not an admin destination) and a
  dedicated transcripts context (the route still wraps the grades matrix until a
  transcript-specific view exists).

Verification: all 13 Phase 6 templates compile; `verify_phase6.py` reports no
legacy utility classes outside the accepted analytics dropdown, no inline
sticky offsets, and the dropzone/KPI/context-strip/file-grid contract present;
`manage.py check` clean; **181/181 templates compile** and the admin route sweep
is **36/36 -> 200**; stylesheet braces 884/884; `audit_text_encoding` clean.

Integration fixes after the workers returned (found in their reports):

- Added the missing `.aw-score--good/--mid/--bad` tones the grades matrix now
  emits (three percentage bands plus a legend).
- Fixed `.aw-th-subhead`: the rule was scoped to `.aw-table`, but the grades
  matrix is `.aw-matrix`, so the two-row sticky header overlapped on scroll.
  The selector now covers both tables.
- Removed the dead `.analytics-city-option .form-check-input` / `.form-check-label`
  rules from `app_admin.css` (the city rows use `aw-check` now).
- `BannerForm` (`portal_views.py`) moved from `form-control`/`form-check` widget
  classes to `aw-input`/`aw-textarea`, so the banner publish form no longer
  renders Bootstrap controls.
- Added the two new head-copy msgids to the Arabic catalogue ("Publish Android
  builds, enforce a minimum version, and control saving." and "Short,
  dismissible messages that appear above student pages.").

Recorded decisions from this phase:

- The analytics city multi-select keeps the Bootstrap dropdown because the
  multi-select behaviour lives in `application_analytics.js`; its rows are
  `aw-check` now. Accepted as the only Bootstrap component hook in an admin
  template.
- Two breadcrumb trails still render per page: the top bar owns domain/section
  crumbs and the body renders the resource trail from `partials/breadcrumbs.html`
  (many wrappers override the block with the same include). This is a
  whole-app navigation decision, not a per-page defect, so it is deferred to the
  review pass rather than changed silently mid-phase.
- The UI-kit page is not built; a transcript-specific view/context does not
  exist, so the transcripts route keeps wrapping the grades matrix.

Media integration notes (from the media worker's handoff):

- Jobs/Upload are plain `aw-tab` anchors, not the delegated panel controller:
  the upload workspace is a separate view with its own context and there is no
  merged route or fragment to switch between them client-side.
- `r2Manager.js` deletes nodes via `.closest('.col')` and drives the Bootstrap
  modal API, so `.col` wrappers and the three modal dialogs stay; the file and
  folder menus were converted to `aw-menu` + `data-aw-menu-trigger` because
  `r2Manager.js` never calls the Bootstrap dropdown API.
- `r2_browse.html` (an include the worker could not edit) was cleaned by the
  lead: `mb-3`/`mt-3` utilities replaced with `aw-mt-2`/`aw-mt-3` and the Font
  Awesome chevron replaced with the sprite.
- `drive_files.html` deliberately keeps `.card-title` and `.card-body`: both are
  JS hooks read by `addFile()`, not styling. Removing them would break file
  selection, so the Bootstrap-looking classes stay with a documented reason.
- Follow-up (JS, not done): `media_upload.js` still generates
  `list-group-item`, `.progress` and `badge` markup for selected files and job
  cards; converting it is the same kind of change already applied to
  `quizForm.js`.
- Arabic catalogue: eleven media/gallery msgids added ("Jobs", the upload
  dropzone copy, "Processing jobs", "Queue rules", "Pipeline", the gallery
  publish line, "Album rules" and the four album rule sentences). `msgfmt -c`
  reaches the write step with no parse or duplicate error; `.mo` still needs
  `compilemessages` outside this sandbox.

### Completed unit: Engagement and Today cockpit (9 November 2026)

Today (Overview)
- `views.py` `today_kpis` is now a decision cockpit: four tiles are the live
  queues (pending applications, failed media, ungraded answers, unread Telegram)
  read from the bounded queue counts, plus active students and attendance today.
  Each tile carries a `meta` line and an optional destination `url`;
  content-inventory tiles (courses/lessons/quizzes/offerings) are gone.
- `admin_today._queue` gained `tone` and `action_label`, and the four queues set
  amber/red/blue/teal with "Review queue", "Open pipeline", "Open Content QA",
  "Open inbox" instead of a generic "View".
- `today_content.html` renders `.aw-kpi-meta`, wraps linked tiles in
  `.aw-kpi-link`, and uses the per-queue tone class and action label.
- CSS: `.aw-attn-icon--teal/--blue/--gold` tone variants and `.aw-kpi-link`.

Engagement
- Announcements and delivery detail rebuilt: real Compose/History tab panels via
  the delegated controller, `.aw-form-grid` composer with `aw-check` level rows,
  canonical filter bar and sortable history, delivery detail on `aw-kv` rows,
  `aw_status_pill`, `.aw-progress` and recipient `.aw-table` rows.
- Telegram accounts: context strip, KPI tiles, `aw-cell-main` identity and the
  canonical filter bar.
- Broadcasts (content/list/detail/confirm): KPI strip where aggregates exist,
  status tabs, filter bar, identity-first columns, status pills.
- Bot configuration: status card, settings grid and `aw-switch` booleans.
- All nine Engagement templates compile with no legacy utility classes and the
  full aw contract (tab panels, context strip, KPI, identity cells, filter bar,
  switch).

Verification: `manage.py check` clean; 181/181 templates compile;
`verify_engagement.py` 9/9 compile with no legacy residue; admin route sweep
**36/36 -> 200**; Today renders 200 with the new decision KPIs and queue labels;
stylesheet braces 889/889; encoding clean; Arabic catalogue parses (11 new
Today/queue msgids added).

Remaining admin surfaces (from the coverage matrix): `content_detail_content`
(lesson/quiz detail, 6 legacy hits), `student_overview_content` (Student 360
identity hero and real tabs), `background_job_detail_content` (1 legacy hit).
Structural gaps unchanged: definition/endpoint-dependent drawers, UI-kit page,
transcripts view, two breadcrumb trails, `media_upload.js` generated markup.

### Backend unblocking and shared-component fixes (9 November 2026)

These were the "blocked by backend" gaps that stopped pages from matching the
prototype. All resolved with bounded queries; no route, model or migration
change.

- Media jobs: the view now returns one aggregate of job counts by status for the
  actor's search scope (`status_counts`, `total_count`) and builds a `media_kpis`
  list. The template renders Total + Queued / Processing (processing + uploading
  + verifying) / Completed (succeeded) / Failed, replacing the previous
  Total + Page tiles. One extra statement; route still 5 queries.
- Attendance: the view computes `scanned_student_count` (distinct students with
  at least one attendance record for the scoped meeting dates) and an
  `attendance_kpis` list; the page gained the 4-tile strip Students / Scanned /
  Not scanned / Meetings with meta lines. Route stays at 13 queries.
- Scanner: the view used to pass `{}`, which is why the page was static copy. It
  now passes a bounded `recent_scans` feed (six rows, one query) and `last_scan`;
  the template renders a Recent scans table with identity cells and action pills,
  plus an honest empty state. Route +1 query.
- Shared status pill: `aw_status_tone` remapped **explicit** tones through the
  status dictionary, so every `tone="green|red|amber|..."` override rendered
  muted. The filter now passes known tone names through unchanged and only maps
  raw status values. Verified: tone green/red/amber -> green/red/amber, status
  `active` -> green, unknown -> muted.
- Widget classes moved out of Bootstrap for the remaining admin forms:
  `TelegramBroadcastForm` textarea/select (`aw-textarea` / `aw-select`, keeping
  the `tg-broadcast-*` hooks), `JobFilters` search/date/select fields and
  `RedeliveryForm.audience` in `job_monitor_views.py` (`aw-input` / `aw-select`).
- `backgroundJobsMonitor.js` now mirrors the job percentage onto the workspace
  `.aw-progress` bar (inner span width + `aria-valuenow`) as well as the legacy
  native `<progress>`, so polling still animates the new bar.
- Arabic catalogue: eight media/attendance/scanner labels and thirteen Telegram
  labels added (Jobs for this search, In this scope, At least one scan, In this
  window, Recent scans, Time, No scans recorded yet., Admin-only report,
  Eligible accounts, Needs review, of accounts, Broadcast, Confirmed, Activated,
  Admin-only config, Bot ID, Deactivated, Last validated, Not connected, Private
  chats only).

Verification: `manage.py check` clean; 181/181 templates compile; admin route
sweep 36/36 -> 200; query-count review unchanged (max 24, same two repeated-
statement routes); stylesheet braces 889/889; encoding clean; Engagement
verifier green; `node --check` passes on the jobs monitor.

Still blocked (need a product decision or a new endpoint, not a data query):
report population aggregates (average grade, attendance %, at-risk, unevaluable,
distribution buckets) have no canonical definition or scope in the report view;
a transcript view needs its own context; the remaining right-hand drawers
(attendance day, broadcast detail, R2 rename, banner create, release publish)
each need their own fragment.

Resolved in the follow-up pass:

- Promotion scope size: `promotion_formula` now passes `scope_student_count`
  (distinct students with an active enrollment in the selected scope, the same
  notion the attendance matrix uses) and the context strip shows it. Verified
  with `?scope=<pk>` -> 200 and the Students chip present.
- Drawer pattern proven end to end on the media job peek:
  - `media_processing_status` gained a `?fragment=job&job=<uuid>` branch that
    returns `partials/drawer/media_job_detail.html`, applies the same actor
    scoping as the list (staff see only their own jobs), redirects to the owning
    page when the request is not an HTMX fetch, and returns 404 for a missing or
    malformed id.
  - The row gained a `data-aw-drawer` icon trigger with title/subtitle, so the
    shared drawer component and `admin_shell.js` controller are used by a page
    for the first time.
  - Verified: page 200 with the trigger, fragment 200 with content, direct hit
    302, bad uuid 404.
- New template: `partials/drawer/media_job_detail.html` (read-only summary,
  progress and retry/stop actions reusing the existing endpoints and hooks).

Verification: `manage.py check` clean; 182/182 templates compile; admin route
sweep 36/36 -> 200; query review max 25 (Today; the +1 came from the seeded
failed-media row being rendered), media page 6, promotion 5; stylesheet braces
889/889; encoding clean; Engagement verifier green.

### Last admin surfaces closed (9 November 2026)

- Student 360 (`student_overview_content.html`): identity hero (avatar, name,
  username, role/application/level/account chips, capability-gated User details
  / Message / History actions), one context strip (level, year, enrollment
  status, count, joined, last login, masked phone), and five real tab panels on
  the delegated controller (Overview, Academics, Attendance, Finance,
  Engagement). All 13 existing cards, 12 empty states and the inline pager are
  preserved; no KPI or count was invented because the view supplies none.
  Rendered with a real student id: 200, hero + 5 panels + strip present.
- Content detail and background job detail: both now compile with **zero legacy
  utility classes**. The background job card keeps all five `data-job-*` hooks
  (verified against HEAD: 5 before, 5 after, none lost).
- Correction to the review: `prototype/admin-redesign/` contains no
  `content-detail.html` and no `background-jobs.html`. Content detail is an
  internal detail surface aligned to `submission-detail.html` anatomy, and the
  background jobs page is an admin addition outside the prototype, so neither is
  a parity gap. The review report's parity list should be read with this note.
- UI kit: **not built, by explicit user request** ("no need to implement UI kit
  in case it is for showcase"). The route, view and navigation entry were
  reverted and no reference remains. Two placeholder templates
  (`templates/ui_kit.html`, `templates/partials/ui_kit_content.html`) contain a
  removal note only and should be deleted where the filesystem allows unlinking.

Coverage after this pass: every admin page partial now has zero legacy utility
classes. The seven partials not rebuilt are `background_jobs_content` (addition),
`dashboard_content` (shell), `submission_detail_content` (new), the two student
gallery surfaces, the student lesson stream, and the UI kit placeholder.

Verification: `manage.py check` clean; **184/184 templates compile**; admin route
sweep 36/36 -> 200; query review unchanged (max 25, same two repeated-statement
routes); stylesheet braces 889/889; encoding clean; `"Student 360"` added to the
Arabic catalogue.

### Fixed: collapsed sidebar layout and post-HTMX toggle (9 November 2026)

Reported symptoms: collapsing the sidebar squeezed the whole workspace into a
narrow strip next to an empty column; the toggle stopped working after an HTMX
navigation; console reported `aria-hidden` on a focused sidebar and on the
command palette.

Root causes and fixes:

1. **Grid placement.** `.aw-shell.is-sidebar-collapsed` used
   `grid-template-columns: rail 0 1fr` *and* `display: none` on `.aw-sidebar`.
   Removing the aside from the grid made `.aw-main` auto-place into the second
   (0-width) column, so the workspace rendered in a sliver and the third column
   stayed empty. Collapsed mode now keeps a slim column
   (`--aw-sidebar-collapsed-w`, 56px), sets `.aw-sidebar { width: 56px }`,
   centers the head and hides only the head text, the section label and the
   section nav, so the toggle stays visible and reachable.
2. **Post-swap Alpine.** `admin_shell.js` re-initialized the swapped page and the
   persistent OOB regions inside one `try`. A throw while initializing the page
   skipped `#aw-sidebar-body`, leaving the freshly swapped toggle without an
   Alpine binding (dead button). Each tree now has its own guard. The after-swap
   handler also accepts `#content` (table, form and pagination links), not only
   `#display-page` / `#page-region`, so body-region navigation re-initializes the
   persistent regions too.
3. **ARIA.** The sidebar carried `x-bind:aria-hidden`, which hides an element
   that holds focus (the collapse button lives inside it). The binding was
   removed; the collapsed state is purely visual and the toggle keeps
   `aria-expanded`. A global `hide.bs.modal` capture handler blurs a focused
   descendant before Bootstrap sets `aria-hidden` on the dialog, which clears the
   command-palette warning.

Verification: `manage.py check` clean; `node --check admin_shell.js` passes;
stylesheet braces 891/891; 184/184 templates compile; admin route sweep
36/36 -> 200. Rendered shell confirmed to keep `#content` inside `.aw-main` with
21 sidebar links and the toggle present.

Follow-ups found by the detail-page worker and closed in the same pass:

- `background_jobs_content.html` filter grid moved off Bootstrap
  (`row g-3 align-items-end`, `col-12 col-md-6 col-xl-4`, `col-12`) onto
  `.aw-form-grid` + `.aw-form-actions`; its poll-error line now uses
  `.aw-field-error` instead of `text-danger small`.
- `notification_delivery_content.html` header comment corrected: the monitor now
  mirrors the percentage onto `.aw-progress`, so the note no longer claims it
  only writes the native element.
- Arabic entry added for the new content-detail description msgid
  `%(kind)s in %(course)s` -> `%(kind)s في %(course)s`.

Tracked, not changed: a precise scan
(`tmp/ui-audit/scan_bootstrap_classes.py`) still finds Bootstrap tokens in 25
admin partials. Most are functional JS hooks (`d-none` toggled by
media/scanner/upload scripts), the column-picker Bootstrap dropdown with
`form-check-input` in `table_and_pagination.html`, and `me-1` icon spacing in
`shortcuts_help`. Converting those needs JS changes and should be its own pass.

The column picker was converted after all (it was the last Bootstrap *component*
in the shared table shell, used by every list page): `.dropdown` /
`dropdown-toggle` / `dropdown-menu` / `dropdown-item` / `form-check-input` are
now `.aw-menu-wrap` + `data-aw-menu-trigger` + `.aw-menu` + `.aw-menu-item`,
driven by the existing delegated `admin_shell.js` controller. The Alpine model
(`x-model="col.visible"`, `saveColumnPreferences()`, `resetColumns()`) and the
`i-columns` / `i-refresh` sprite icons are unchanged. Verified on the users,
courses and lessons pages: the menu wrapper, trigger, menu element, Alpine model
and reset action all render, and no Bootstrap dropdown remains.

Cosmetic token pass (same day, after the column picker):

- `academic_setup_content.html`: `aw-icon-btn text-danger` -> `aw-icon-btn
  is-danger`, so destructive row actions use the workspace danger treatment.
- `content_qa_content.html`: dropped the trailing `mb-0` from the `aw-mt-2`
  meta lines.
- `submission_dashboard_content.html`: form-level `mb-0` -> `aw-m-0`.
- `user_bulk_form_content.html`: `fw-bold` -> `aw-section-title`,
  `mb-0 small` -> `aw-small aw-m-0`, `mb-0`/`mb-0 mt-2` -> `aw-m-0`/`aw-m-0 aw-mt-2`.
- New CSS: `.aw-m-0` (declared before the directional utilities so a combined
  `aw-m-0 aw-mt-2` keeps its top spacing), `.aw-section-title`, and
  `.aw-check-input` geometry. The last one matters because `AwFormMixin` maps
  every `CheckboxInput` to `aw-check-input`, but only `.aw-check input` was
  styled, so standalone booleans rendered unstyled.
- Bootstrap-token scan is down from 25 to 21 admin partials. The remainder is
  `d-none` toggled by feature scripts (media, scanner, upload, R2), the bulk-bar
  select-all `form-check-input`, and one `ms-2` on a button. JPG/`text-break`
  family tokens are cosmetic only.

Attendance day drawer: evaluated and deliberately not built. The existing
`<details>` block contains per-record correction links plus two CSRF-protected
delete forms per meeting; loading those into a fetched drawer would leave the
drawer open while `hx-target="#content"` replaced the page underneath. The inline
disclosure is the safer equivalent, so the prototype's drawer is not reproduced
here by design.

### Banner create drawer (9 November 2026)

Second real use of the shared drawer, and the first **form** in one:

- `banner_form_fields.html` is the single definition of the publish form. The
  inline card includes it only when `show_form` is true, and the drawer fragment
  includes the same file, so the two paths can never drift.
- `banner_manage` gained `?fragment=form` (returns
  `partials/drawer/banner_form.html`, redirects to the page when the request is
  not an HTMX fetch) and passes `show_form`, which is true for a POST (validation
  errors stay on the page) or `?new=1`.
- The page head is now the `aw-page-head` wrapper with an `aw-page-actions`
  block: a `data-aw-drawer` "New banner" button plus a `<noscript>` link to
  `?new=1`, so the form is still reachable without JavaScript.
- Because the inline card is rendered only in those cases, the form's field ids
  never appear twice in the same document.

Verified: page 200 with the drawer trigger and no inline card; fragment 200 with
`<form>`; direct hit 302; `?new=1` 200 with the inline card; page head contains
the actions; `<div>` open/close counts balanced (66/66). 186/186 templates
compile; sweep 36/36 -> 200; DOM audit clean; encoding clean.

### Pagination parity verified (9 November 2026)

- All 32 admin templates that carry a page object include
  `partials/pagination.html`; the scan found **no hand-rolled admin pager**. The
  only remaining `pagination` class in the project is `notifications.html`, a
  student page outside admin scope.
- Anatomy against the prototype footer: range text start-side, pager end-side,
  sprite chevrons, disabled prev/next as non-links, `aria-current` on the active
  page, non-interactive ellipsis gap. Ours adds `nav > ul` semantics with an
  accessible label and RTL-aware chevrons.
- Placement verified on users, courses and background-jobs: the footer is inside
  the table card. Lists with no rows render the empty state rather than an empty
  pager, so sampled pages with an empty database showed no footer - that is the
  intended behaviour, not a regression.

### Calendar day agenda moved into the shared drawer (9 November 2026)

The prototype opens a day's agenda in a drawer; the admin calendar used a
Bootstrap modal. `admin_shell.js` now exposes a small programmatic API for
components that already own their markup:

```js
window.awDrawer.open({ title, subtitle, html, trigger });
window.awDrawer.close();
```

It reuses the existing drawer machinery (overlay, Escape, focus return, HTMX and
Alpine init), so no second overlay implementation exists.

`calendar_day_sheet.js` uses that API when present and falls back to the
Bootstrap modal otherwise. This matters because the same script drives the
student calendar, which does not load `admin_shell.js`: the admin calendar now
shows the agenda in the drawer, while the student calendar keeps its dialog
untouched. The cloned markup is **moved**, not copied - the staging node is
emptied first, otherwise every id inside the agenda would exist twice while the
drawer is open.

Verified: admin calendar (after the `?academic_year=` redirect) returns 200 with
the drawer shell, the shell script and the staging modal; the student calendar
returns 200 with the modal and without the drawer shell or the shell script.
DOM and markup audits stay clean; 187/187 templates compile; sweep 36/36 -> 200;
max 23 queries; braces 926/926; JS encoding audit passes.

Fourth drawer, and the first read-only one driven from a list row:

- `telegram_broadcasts` gained `?fragment=broadcast&id=<pk>` returning
  `partials/drawer/broadcast_peek.html`: redirects to the list for a non-HTMX
  hit, and returns 404 for a non-numeric or unknown id.
- The list row's "View" link became a `data-aw-drawer` button with the status as
  the drawer subtitle; the full delivery report (which owns the polling monitor)
  stays reachable through an "Open full report" action inside the drawer, so no
  Alpine component is loaded into a fragment that the drawer cannot initialise.
- Drawer content: status pill, target, academic year, recipients, delivered,
  failed, skipped, created, completed, author, a truncated message body and the
  report link.

Two defects found and fixed while verifying against real data:

- The first label used `{% translate "Audience" %}` while the metrics row used
  `{% translate "Recipients" %}`; both map to the same Arabic word, so the drawer
  showed "المستلمون" twice. The first row is now "Target".
- `{{ broadcast.academic_year }}` rendered empty for a year whose `name` is blank.
  The row now uses `{% firstof ...name ...starts_on|date:"Y" %}`, so it falls back
  to the starting year.

Verified: list 200 with the trigger, fragment 200 with eight kv rows and the
report link, direct hit 302, malformed id 404, unknown id 404. 189/189 templates
compile; sweep 36/36 -> 200; DOM and markup audits clean; braces 926/926;
encoding clean.

### Android release publish drawer (9 November 2026)

Third drawer, reusing the banner pattern:

- `app_release_form_fields.html` is the single definition of the multipart
  publish form (version name, version code, APK upload, notes). The inline card
  includes it only when `show_form`, and the drawer fragment includes the same
  file, so field ids never appear twice.
- `app_release_manage` gained `?fragment=form` (returns
  `partials/drawer/app_release_form.html`, redirects to the page for a non-HTMX
  hit) and passes `show_form`, true only for `?new=1`.
- The page head is the `aw-page-head` wrapper with a "Publish build" drawer
  button plus a `<noscript>` link to `?new=1`.

Verified: page 200 with trigger and no inline form, head actions present;
fragment 200 with `<form>`, `enctype="multipart/form-data"` and a CSRF token;
direct hit 302; `?new=1` 200 with the inline form. 188/188 templates compile;
sweep 36/36 -> 200; DOM and markup audits clean; braces 926/926; encoding clean.

### Quiz durations: existing rows set to 0 (no limit) by data migration (10 November 2026)

`duration_minutes = 0` means "no time limit": `quiz_attempts` sets
`deadline = closing` when the value is falsy, the student payload sends 0 and
every notification/admin label says "No limit". New quizzes already default to 0
via `0110_alter_quiz_duration_minutes_default`; existing rows still carried their
old per-quiz limits.

`migrations/0114_quiz_duration_zero_data.py` closes that gap with one bounded
UPDATE:

```python
Quiz.objects.exclude(duration_minutes=0).update(duration_minutes=0)
```

It depends on `0110_alter_quiz_duration_minutes_default` (the current leaf), so
the graph keeps a single leaf and `makemigrations --check` still reports no
changes. The reverse is `RunPython.noop` on purpose - the previous durations are
not recorded anywhere, so restoring them would be a guess. The UPDATE only
touches `duration_minutes`; attempts, snapshots, answers, grades and deadlines
already stored per attempt are untouched.

Verified by executing the migration's forward function against the disposable
schema: quizzes at 60 and 45 became 0, an existing 0 stayed 0, and a second run
changed nothing (`tmp/ui-audit/check_duration_migration.py`).

### Fixed: attendance 500, filter chrome, chat layout and drawer/agenda styling (10 November 2026)

- **Attendance 500 (regression from the KPI strip).** `attendance_matrix_meetings`
  returns column **dicts**, but the new KPI code read `meeting.date`. With a
  real scope selected the view crashed with
  `AttributeError: 'dict' object has no attribute 'date'`. Now reads
  `meeting["date"]`; verified with `?academic_year=1&level=1` -> 200.
- **Saved filter presets removed.** `static/js/filter_presets.js` injected a
  localStorage preset select plus Save/Delete into every `.aw-filter-bar`; it
  was deleted, its script tag removed from `admin_panel.html`, and
  `.aw-filter-bar` gained `gap: 10px` so stacked filter rows no longer touch.
  No template or view references it.
- **Telegram chat layout.** `.aw-chat-panel` is now height-bounded
  (`calc(100dvh - 208px)`, max `calc(100dvh - 150px)`, `overflow: hidden`), the
  thread scrolls internally (`overscroll-behavior: contain`) and the student
  context stays a 300px side rail down to 1024px instead of being hidden below
  1180px; below 1024 it stacks with a top border. `.aw-chat-context` scrolls on
  its own.
- **Chat media.** Images and video are capped at `max-height: 260px`; images are
  wrapped in a button and both media types open the new full-screen lightbox
  (`window.awDrawer`-independent, delegated in `admin_shell.js`, Escape/backdrop
  close, `aw-lightbox` styles). The photo no longer opens a new tab. One new
  msgid: "Open full screen".
- **Calendar day agenda in the drawer.** The month-cell styles are compact by
  design, so `#aw-drawer-body` now gets a readable variant (row layout, borders,
  uppercase level label, holiday chip, add-action row) instead of inheriting the
  10px cell typography.
- **Modal opening no longer shifts the shell.** Bootstrap pads the body when a
  dialog opens; `body.aw-admin.modal-open { padding-right: 0 !important }` plus
  `scrollbar-gutter: stable` keeps the grid in place.

Verification: `manage.py check` clean; 187/187 templates compile; 36/36 admin
routes 200; attendance with a scope 200; DOM and markup audits clean; stylesheet
braces 948/948; template encoding audit clean; `node --check` on the shell script;
max 25 queries.

### Fixed: multi-line `{# ... #}` comments leaked into the admin shell (10 November 2026)

Reported: raw comment text appeared at the top of every admin page and the shell
layout broke - content pushed to one side with an empty column.

Cause: Django's `{# ... #}` comment closes on the **same line**. A THREE-LINE
`{# ... #}` block added to `partials/components/admin_sidebar.html` (the
"no aria-hidden binding" note) was therefore not a comment at all: the text
rendered inside `.aw-shell`, and that stray text node became an anonymous grid
item in a three-column grid, pushing `.aw-main` out of its column.

Fix and prevention:

- Converted every multi-line hash comment to `{% comment %}...{% endcomment %}`:
  `admin_sidebar.html`, `promotion_evaluation_content.html`,
  `signup_settings_content.html` and two blocks in `user_detail_content.html`.
- Added `tmp/ui-audit/audit_hash_comments.py`, which fails on any `{#` without a
  matching `#}` on the same line (currently 0 findings).
- Extended `tmp/ui-audit/audit_markup.py` to treat a literal `{#` in rendered
  output as a template leak; it did not catch this class before.
- Added `tmp/ui-audit/check_shell_clean.py`, which asserts `.aw-shell` has
  exactly its three element children (rail, sidebar, main), no stray text nodes
  and no leaked template syntax. Clean on all eight sampled pages.

This is the second occurrence of this class in the project; the single-line rule
is now enforced by an audit rather than by memory.

### Telegram chat: duplicate bubbles and wrong-side student text fixed (10 November 2026)

Reported: a student's message appeared on the admin side, and an admin reply
appeared twice.

Cause: the support digest is stored as an **outbound** row whose text contains
the student's message (`Support message from ... / Level: ... / <student text>`),
and after a reply `_digest_answer_text` appends `Answered by @admin` to that same
text. When the signed-in admin had a linked Telegram account, the conversation
view rendered their own digest rows in the timeline, so the student's text
appeared inside a right-side bubble and the reply text appeared twice - once
appended inside the digest, once as the real outbound message.

Fix (presentation only; send/receive logic untouched):

- `_conversation_detail_context` always excludes `content_type=DIGEST` from the
  timeline and annotates each inbound message with `digest_alert` (the newest
  digest announcing it, scoped to the admin's own chat when known). The dead
  `own_admin_chat_id` context key was removed.
- `telegram_message_items.html` no longer renders digest bubbles. Alert state
  (removed / edited / expired / unavailable / failed) appears on the inbound
  message, and "Delete alert from Telegram" posts the existing delete endpoint
  with the digest id, so the alert is still removable from Telegram.

Media verified, not assumed: an inbound photo and an admin photo reply each
render one `img.aw-msg-image`. Admin media sent through the bot is already
archived to R2 by `store_attachment` inside
`reply_with_provider_media_to_conversation`, which is why it has a preview.

Reproduction: `tmp/ui-audit/repro_chat_duplicate.py` builds a conversation with
an inbound photo, a text reply, an admin photo reply and a resolved digest, then
asserts 3 bubbles, student text once, admin reply once, no digest header, 2
images and 1 alert delete action.

Verification: 187/187 templates compile; `manage.py check` clean; 36/36 admin
routes 200; DOM and markup audits clean; Telegram verifier green; encoding clean;
Arabic catalogue recompiled for the two new labels. Shipped as `b379e38`.

### Markup quality gate and the `None` cell fix (9 November 2026)

New audit: `tmp/ui-audit/audit_markup.py` renders all 35 admin routes and checks
for placeholder links (`href=""` / `href="#"`), template syntax leaking into the
output, POST forms without a CSRF token, empty `class=""` attributes, and images
without `alt`.

First run found one real defect: the courses table rendered the literal text
**"None"** in two cells, because the shared cell renderer printed `{{ value }}`
directly and two columns are null in the data. Fixed centrally in
`table_and_pagination.html` with `{{ value|default_if_none:"-" }}`, so every list
page now shows a dash instead of "None" for a null cell.

After the fix: **0 placeholder links, 0 template leaks, 0 POST forms without
CSRF, 0 empty class attributes, 0 images without alt** across all admin routes.

Verification: 186/186 templates compile; `manage.py check` clean; admin route
sweep 36/36 -> 200; DOM audit clean (0/0/0/0); stylesheet braces 926/926; query
review unchanged (max 25); encoding clean.

`tmp/ui-audit/audit_rtl_css.py` scans `admin_workspace.css` for physical,
direction-sensitive declarations (`margin-left/right`, `padding-left/right`,
bare `left:`/`right:`, `text-align: left/right`, `border-left/right`).

Result: **zero hits**. The workspace stylesheet uses logical properties
throughout (`margin-inline-start`, `inset-inline-end`, `text-align: start/end`,
`border-inline`), so the Arabic RTL layout mirrors from the same rules as the
English LTR layout without a separate override sheet. The legacy `app_admin.css`
and `app.css` still contain physical declarations, but they are the files the
rebuild is replacing.

### Cosmetic Bootstrap tokens cleared from the admin surfaces (9 November 2026)

After the `hidden` migration the remaining Bootstrap utility tokens were
presentation-only but still spread over fourteen admin templates. All were
replaced with named workspace utilities, added on demand (each has a live
consumer): `.aw-ta-c`, `.aw-ta-e`, `.aw-text-danger`, `.aw-text-warning`,
`.aw-strong`, `.aw-break`, `.aw-mb-2`, `.aw-mb-3`, `.aw-mt-1`, `.aw-me-2`,
`.aw-ms-1`, `.aw-ps-3`, `.aw-flex--between`, `.aw-p-1`, `.aw-self-start`,
`.aw-self-center`.

Files converted: promotion evaluation, content detail, notification delivery,
table and pagination, lesson editor, background jobs list, quiz form, admin panel,
levels, promotion history, announcements, polling toggle, admin operation status,
quiz import result and the drive picker.

Result: the token scan is down from **14 files / ~200 tokens to 1 file / 57
tokens**. The single remaining file is `templates/questions_rendering.html`, and
its tokens sit in the **student branch** (`{% else %}` of
`{% if not is_student and mode == "edit" %}`, plus one shared `<label>`). The
admin branch of that same partial already uses `aw-input`, so converting the rest
would either alter student markup or leave `aw-*` classes unstyled outside
`body.aw-admin`. It is deliberately left as the student boundary.

Verification: 184/184 templates compile; `manage.py check` clean; admin route
sweep 36/36 -> 200; DOM audit clean (0/0/0/0 across 64 renders); stylesheet braces
926/926; encoding clean; query review unchanged (max 25). A double-prefix scan
(`aw-aw-`) confirmed the mass replacements did not corrupt existing class names.

### Visibility contract unified on the `hidden` attribute (9 November 2026)

Every script-toggled region in the admin now uses the HTML `hidden` attribute
instead of Bootstrap's `d-none` class, and the stylesheet makes that attribute
authoritative:

```css
body.aw-admin [hidden] { display: none !important; }
```

That rule matters because several `aw-*` classes set `display`, which outranks
the UA `[hidden]` rule; without it a hidden element with `display:flex` would
still render.

Converted together (markup and script in the same unit, so no half state):

- Scanner: `scanner.js` (7 toggles) + `scanner_content.html` (4 regions). The
  video's inline `style="position: absolute; inset: 0"` moved into
  `.aw-scan-frame .scanner-video`, so no inline layout style remains.
- R2: `r2Manager.js` (11 toggles, including the optional-chain assignment that
  had to become an explicit `if (panel) panel.hidden = true`) +
  `r2_management_content.html` (3 regions). The operation panel's inline
  `style="flex-direction:column;align-items:stretch"` became `.aw-alert--stack`.
- Applications: `applications.js` (select-all button and the bulk summary) +
  the dashboard partial's status alert.
- Lesson editor: `lessonForm.js` (both the template string and the toggle) + the
  download-key field and the delete form.
- Quiz form: the hidden delete form.
- Media processing: the CSRF form.
- Report dashboard: the row condition now emits `hidden`.
- Scanner preview: both status alerts and the four inline-script toggles.

Result: **zero `d-none` occurrences** in `management_system/templates` and in
`management_system/static/js`. Remaining Bootstrap utility tokens are cosmetic
only (34 `text-center`, 15 `mb-0`, 15 `fw-semibold`, 14 `w-100`, 13
`text-danger`, 13 `text-break`, 13 `mb-2`, ...) spread over 14 files; they render
identically to the aw equivalents and are tracked, not defects.

Verification: `node --check` passes on scanner, applications, lessonForm and
r2Manager; `manage.py check` clean; 184/184 templates compile; admin route sweep
36/36 -> 200; DOM audit clean (0/0/0/0 across 64 renders); stylesheet braces
910/910; encoding clean.

### Command palette moved onto the workspace primitives (9 November 2026)

The quick-jump palette was the last Bootstrap component in the admin shell. It
now renders with aw classes while keeping the Bootstrap *modal* shell (show/hide
and focus trap are Bootstrap's job and are used by other dialogs too).

- Template: input `form-control` -> `aw-input`; results `list-group` ->
  `aw-cmd-results`; hint `form-text text-muted` -> `aw-field-hint`; the title
  icon is the `i-search` sprite. The `#command-palette-input`,
  `#command-palette-results`, `#command-palette-hint` and
  `data-search-url` hooks are unchanged.
- `command_palette.js`: section headers -> `aw-cmd-section`; rows ->
  `aw-cmd-item` with `is-active` instead of `active`; hit link -> `aw-cmd-hit`
  with `aw-cmd-hit-top` / `aw-cmd-title` / `aw-cmd-sub`; pin button ->
  `aw-cmd-star` with `is-pinned` (replacing `text-warning` / `text-muted`);
  empty, loading and error rows -> `aw-cmd-empty` (error adds `is-error`); the
  hint now uses the `hidden` attribute. `rerenderKeep` toggles `is-active`, and
  keyboard navigation still selects rows through `[role="option"]`, so no
  selector depended on the Bootstrap class.
- New CSS block `.aw-cmd-*` (results list, item, active/hover, section,
  empty/error, hit, top row, title row, sub, star, pinned star).

Kept deliberately: the Bootstrap modal wrapper and its `btn-close`, the
`.cmd-type` pill, and the `.cmd-star` transform from `app_admin.css`.

Consequence: the `#command-palette-results .list-group-item*` rules in
`app_admin.css` are now dead. They cannot be unlinked from this session; they are
cosmetic no-ops and should be removed with the `tg-chat-*` block.

Verification: `node --check command_palette.js` passes; the DOM audit stays clean
(0 duplicate ids, 0 unlabelled fields, 0 nameless buttons, 0 tables without `th`);
184/184 templates compile; admin route sweep 36/36 -> 200; query review unchanged
(max 25); stylesheet braces 908/908; encoding clean. The Bootstrap-token scan is
down to 19 admin partials; the only remaining `list-group` is in
`course_detail.html`, which is a student surface.

### Rendered-DOM accessibility audit (9 November 2026)

New reusable check: `tmp/ui-audit/audit_dom.py` renders every admin route in
English and Arabic on the disposable schema and reports duplicate ids, form
fields with no accessible name, buttons with no accessible name, and tables with
no header cell.

First run (64 page renders) found: 14 unlabelled fields, 8 nameless buttons, and
**36 tables with no `th`** - the last one came from the shell-wide
`shortcuts_help.html` modal, which rendered a Bootstrap `table table-sm` with a
`tbody` only, so every page in the app carried an unlabelled table.

Fixed:

- `shortcuts_help.html`: `table table-sm mb-0` -> `aw-table aw-m-0` with a
  `thead` of two visually-hidden `th` (Shortcut / Action); the hint moved to
  `aw-field-hint aw-m-0` and the title icon to the `i-keyboard` sprite.
- `table_and_pagination.html`: the select-all and per-row checkboxes are now
  `aw-check-input` (which the new CSS geometry actually styles) with explicit
  `aria-label`s, and the "select all matching" button has a static
  `aria-label` because its text is filled by Alpine at runtime; its FA icon
  became the `i-check` sprite and the stray `ms-2` was dropped.
- `telegram_accounts_content.html`: the search field gained `aria-label`.

After: **0 duplicate ids, 0 unlabelled fields, 0 nameless buttons, 0 tables
without `th`** across all 64 renders (the only non-200 is `calendar-management`,
which redirects when no month is supplied). Five Arabic entries were added for
the new labels (Shortcut, Select all rows on this page, Select row, Select all
rows matching the filter, Search accounts).

`media_upload.js` produced Bootstrap markup after the template was converted, so
the upload page still showed Bootstrap rows and bars at runtime:

- Selected files were `li.list-group-item.d-flex` with a `badge`; they are now
  `li.aw-file-row` containing an `.aw-cell-main` identity block and an
  `.aw-pill.aw-pill--green` state.
- Job cards were `div.progress > div.progress-bar`; they are now
  `.aw-progress > span` with the percentage mirrored onto the wrapper's
  `aria-valuenow`. `setCardProgress` updates the span width and the wrapper.
- `d-none` toggles became the `hidden` attribute (`validationErrors`,
  `fileList`, retry buttons, job error) and the two template placeholders in
  `upload_video_content.html` use `hidden` instead of `d-none`.
- `text-muted`, `fw-semibold`, `mb-2`, `mt-1`, `small` and `gap-2` were replaced
  with `aw-muted`, `aw-small`, `aw-mt-2` and the `aw-cell-main-text` structure.

Verified: `node --check` passes; the upload page returns 200 with both toggled
regions carrying `hidden`, no `d-none` anywhere in the page, and the dropzone
present. Bootstrap-token scan is now 20 admin partials, and the only remaining
`list-group` is the command palette.

The command palette stays on Bootstrap deliberately: it is a `modal` overlay
whose item markup (`list-group-item`, `btn btn-link`, `active`) is keyed to
custom `.cmd-palette` CSS and its own keyboard navigation. Converting it is a
design task with new CSS, not a class swap, so it is recorded rather than
half-converted.

### Review pass (9 November 2026)

Full report: [admin UI rebuild review](docs/current/ADMIN_UI_REBUILD_REVIEW_2026-11-09.md).
Evidence was produced on the disposable schema with seeded data.

- Performance: 31 routes measured with `CaptureQueriesContext`; **max 24
  statements** (Today), no route above 24. Only two routes repeat a statement
  four or more times: Today (11 counts, one per queue by design) and
  `historical-intake` (4 repeated academic-year-level selects - the one real
  N+1-shaped repetition, recorded as a follow-up).
- Security: capability matrix verified for admin/staff/moderator/student on ten
  routes; no non-admin reaches an admin-only page; `scanner` for moderator is
  correct by policy. A state-changing POST without a CSRF token returns 403.
  Zero `|safe`/`mark_safe` in templates. `promotion-formula` is gated by
  `can_view_reports` (staff read-only) while its write path raises
  `PermissionDenied` internally, so there is no escalation - recorded as a
  product decision, not a defect.
- Parity: shell geometry, page anatomy, context strips (14 partials), canonical
  filter bars, table footers, sticky bulk bar, Telegram three-column layout,
  editor part/question cards, admin submission detail, academic/promotion tab
  panels and stepper, per-meeting attendance matrix, joined calendar surface.
  Data/endpoint-dependent regions remain deliberately unbuilt and are listed.
- Dead code removed in this pass: `matrix_column_count` context key (unused
  after the matrix rewrite) and the dead `extended_view == 'admin_panel.html'`
  branch in `display_quiz.html` (the only caller passes `base.html`, so student
  output cannot change).
- Dead code tracked, not removable from this session (shell writes are denied):
  the contiguous `tg-chat-*` block in `app_admin.css:1274-2130`. The exact
  one-command cleanup is recorded in the review report.
- Still open: `compilemessages` for the new msgids; `media_upload.js` generated
  markup; the two-breadcrumb-trail decision; UI-kit page; transcript view;
  attendance day drawer endpoint.

Verification after the review edits: `manage.py check` clean; 181/181 templates
compile; admin route sweep 36/36 -> 200; query-count re-measurement unchanged
(max 24, two routes with repeats); stylesheet braces 884/884; encoding clean;
Curriculum, Phase 5 and Phase 6 verifiers green.

## Current task disposition

Admin workspace port ([plan revision 1.3](docs/pending/ADMIN_WORKSPACE_PORT_PLAN.md))
is in progress in the current working tree, uncommitted. Completed units:
Phase 0 baseline/guardrails, Phase 1 shell and navigation, Phase 2 shared
primitives, the P-04 Students vertical slice (filters, signed selection,
row projection, scoped export) and the P-01 Today cockpit. Remaining: the
page-conversion phases 3-9, Phase 10 legacy removal and Phase 11 release
acceptance. No model, migration, data, storage, queue, provider or dependency
change was made in these units.

The 8 November documentation unit that revised plan 1.3 is complete and is
preserved below as the earlier disposition. Validation for the overview port
units: encoding audit, Django checks, template rendering, route/fragment smoke,
role matrix and query counts are recorded in the latest unit section.

Latest documentation unit (8 November 2026): created
[TELEGRAM_SUPPORT_CHAT_ENHANCEMENT_SPEC.md](docs/pending/TELEGRAM_SUPPORT_CHAT_ENHANCEMENT_SPEC.md)
and indexed it in docs/pending/README.md. The user confirmed cumulative
message-prefix answering, active-year normal enrollment as the current-level
source with an unassigned label when unavailable/ambiguous, preserving each
admin digest while appending the responder, and website status visibility.
The spec integrates the work into P-33/T08.2 and covers browser voice capture,
Telegram admin voice/media replies, source mapping, bot identity, storage,
authorization, UX, failure handling and acceptance evidence. Source inspection
found the current media handlers are asymmetric and the web polling path does
not refresh older changed digest rows. Official Telegram API documentation
shows the 48-hour restriction is for deletion; the current code also blocks
editing its own bot-sent digests after 48 hours. The spec records that as a
source/API mismatch and requires a non-production provider check. No
application code, schema, database, provider, or dependency changes were made.
Markdown fences and relative links resolve. The encoding audit passed for 678
text files. No app runtime or provider checks were run. Next safe step:
integrate the reviewed contract into the P-33/T08.2 task and settle the media
archive limit, browser audio fallback, recording duration, and bot-rotation
policy before implementation.


Latest completed unit (8 November 2026) - admin workspace base, Students, Today.

Implemented:

- One shell: `admin_panel.html` owns `.aw-shell`, the 9-domain rail, the
  contextual sidebar, the sticky top bar, the off-canvas mobile navigation and
  the single peek drawer. `#display-page`, `#page-region`, `#content`,
  `#admin-sidebar`, `#mobileAdminMenu`, `#toast-stack`, `#globalConfirmModal`
  and every table/palette/notification hook are preserved. The legacy
  `admin-layout`/`ad-shell` shell, the 33-link `admin_nav_links.html` list and
  the raw URL-name `admin_breadcrumbs.html` fallback are deleted; no second
  navigation source remains.
- `management_system/admin_navigation.py` is the only navigation model:
  capability-filtered domains/sections with URL names and route aliases,
  quick-create actions and top-bar actions. It performs no queries and holds no
  role strings. Active state, breadcrumbs and mobile state resolve through it.
- Persistent shell updates: admin page navigation declares
  `hx-select-oob="#aw-rail-nav,#aw-sidebar-body,#aw-mobile-nav,#aw-topbar-crumbs"`;
  `render_page()` appends those regions (from the same model and the resolved
  route) to every `#display-page` response, so cross-domain navigation updates
  the rail, sidebar, mobile nav and top-bar crumb. Filter/table/drawer swaps
  stay single-region responses and never rebuild navigation.
- Shared primitives: `partials/components/aw_*` (icon sprite ported once,
  avatar, status pill, page head, filter bar, empty) plus scoped
  `static/css/admin_workspace.css` tokens/components (admin-only `body.aw-admin`
  theme owner, overlay inheritance, logical properties, 991.98/720/575.98
  breakpoints, documented `!important` set). `proto.css` is not imported.
- Tables: the canonical `table_and_pagination.html` gained `aw-*` skin classes,
  optional `row_template` support and the shared empty state; the Students row
  template renders avatar/name/application pill/mode/role/dates and row actions.
  Pagination keeps its query/target contract with `aw-*` skin classes.
- Students (P-04): `user_scope`/`user_queryset` now normalize search, role,
  application decision, study mode and account state; `user_tab_counts` returns
  accurate per-dimension counts in one aggregate each; the signed selection
  token embeds the same scope; the CSV export consumes that scope; columns are
  Students/Application/Mode/Role/Joined/Last login with SQL sorting.
- Today (P-01): `management_system/admin_today.py` builds capability- and
  ownership-filtered queues (pending applications, failed media jobs, ungraded
  answers, unread Telegram support) with one count plus one <=5-row sample each,
  bounded upcoming meetings/holidays, an active-student count and `as_of`.
  The page head, KPI grid, attention list, upcoming, quick actions and recent
  activity replace the old 20-aggregate KPI wall; the shared aggregates stay
  behind the existing per-date cache and the cockpit renders through
  `render_page()`.
- `admin_shell.js` gained one delegated menu controller, one drawer lifecycle
  (fence stale loads, Escape, focus restore, no detached work across
  navigation) and Alpine initialisation for the OOB navigation regions;
  `shortcuts.js` keeps `g`+letter navigation across the new link classes.

Verification (host Django 5.2.17, disposable PostgreSQL 18.6
`lms-disposable-pg` 127.0.0.1:55432 / `lms_remediation_20261105`, leaf 0111):

- `manage.py check`, `makemigrations --check --dry-run` (no changes),
  `py_compile`/focused Ruff (F401/F811/F821/F841) on changed Python,
  `node --check` on changed JS, encoding audit (680 files), `git diff --check`.
- Route/fragment smoke: Today, Students, Courses, Lessons, Quizzes direct and
  HTMX page navigation return one shell or `#page-region` + OOB regions, no
  `<html>` in fragments, no duplicate ids, no `admin-layout`.
- Role matrix (capability functions, no DB writes): admin 9 domains, staff 7
  domains without admin-only sections, moderator only Scanner, student none;
  quick-create filtered; denied routes fall back to the first permitted section;
  18 route aliases resolve to the correct active section.
- Students slice: filters return only matching rows, invalid values are ignored,
  tab counts equal filtered counts, signed selection round-trips and rejects a
  foreign view, CSV rows equal the filtered population, student role 403,
  staff actions hidden. Full page = 12 SQL statements (count + page + 2 tab
  counts + auth/session), no per-row query.
- Today: queue counts equal their canonical destination counts, queue samples
  are bounded to 5, non-admin actors lose admin queues, staff media ownership
  filtering verified, adapter = 7 SQL statements (4 counts + active students +
  upcoming meetings/holidays), page cold 23 / warm 10 SQL with LocMem cache.

Second wave (same day, still uncommitted):

- Applications list and review now render through `render_page()` with
  `partials/applications_dashboard_content.html` and
  `partials/application_review_content.html`; the review detail trail stays
  inside `#content` (`page_region_breadcrumbs=False`) because its decision forms
  swap that root. The list consumes view `filter_tabs` (counts equal the
  filtered list), page head and Signup Settings action; the shared table
  application branch now renders avatar/name, mode, submitted date and the
  shared status pill (8 columns). `applications.js` bulk-result tones and
  `filter_presets.js` (selector plus appended controls) use the aw components.
- Historical intake and signup settings partials converted; intake gained a
  JS-free anchor tab strip (`historical-single/existing/csv/records`). The
  pre-existing duplicate-id defect (two unprefixed forms on one page) is fixed
  by `HistoricalExistingBulkForm(auto_id="id_existing_%s")`; POST names are
  unchanged and every label `for` resolves.
- Student 360: page head, context strip, anchor tabs and 13 cards; bounded
  client pager, read-only/audit/phone-masking contracts unchanged.
- Scanner now renders inside the admin shell through
  `partials/scanner_content.html` plus `render_page()`; camera ids and the
  `d-none` show/hide contract are unchanged. `/scan/<token>/` intentionally
  keeps the focused base shell.
- Courses/lessons/quizzes: courses annotate distinct offering/lesson/quiz
  counts; quizzes annotate question count; lessons and quizzes gained canonical
  publication-status filters with accurate tab counts and a level/year/offering
  filter bar (year changes swap the page so offering options refresh). The
  legacy `year_filter`, `academic_year_filter`, `naming_filter` and
  `course_filter` partials are deleted; no caller remains.
- Shared surface: `partials/breadcrumbs.html` rewritten to aw classes,
  `partials/admin_operation_status.html` skinned, shortcuts modal skinned, and
  every multi-line `{# ... #}` comment converted to `{% comment %}` (Django
  comments are single-line; multi-line ones leaked visible text into HTML). The
  leak was present in the aw components, file card/menu partials and several
  in-flight page drafts; all are clean now.

Second-wave verification (same disposable environment): route/fragment sweep
passed for applications list (`?status=pending`) and detail, historical intake,
signup settings AR/EN, Student 360 AR/EN and scanner; contract-token diffs kept
every id/hx/name/action (the only replaced applications tokens are four
hardcoded tab `hx-get` URLs now built from `filter_tabs`); every admin GET route
renders 200 with no duplicate ids (POST-only offering edit is skipped); shell,
Students and Today suites rerun clean; no repeated SQL statement appears four or
more times (no N+1). Representative page statement counts: Today 23 cold / 10
warm, Students 9, Courses 8, Lessons 11, Quizzes 10, Applications list 6,
Applications detail 10, Historical intake 11, Signup settings 9, Content QA 11,
Scanner 3, Student 360 21 fixed. `applications.js` and `filter_presets.js` pass
`node --check`; encoding audit 680 files.

Third wave (same day, still uncommitted):

- Student editor and user detail converted; bodies extracted to
  `partials/dashboard_form_content.html` and `partials/user_detail_content.html`.
  `FormBase.render_to_response` now returns the `#page-region` fragment for
  HTMX requests (direct URLs keep the shell), and `user_profile` renders through
  `render_page()`. `FormBase.view_name`/`action` moved to `gettext_lazy` so
  English editor pages no longer render Arabic h1/back labels.
- Content detail and Content QA converted (`partials/content_detail_content.html`,
  `partials/content_qa_content.html`); `lesson_detail` and `quiz_detail` now
  return page-region fragments, and the QA `#content` root moved into the
  partial so direct and fragment responses share one root. Content QA's
  open-all helper uses the aw card selector.
- Lesson editor converted (`partials/lesson_editor_content.html`) and
  `_render_lesson_editor` returns page-region fragments; every media/autosave
  hook (`#videos-input`, `#lectures-display`, part fields, draft key) survived
  the token diff.
- Moved contract tokens verified against HEAD for all extracted partials:
  applications 39/43 (four hardcoded tab URLs replaced by view-built URLs),
  review 31/31, lesson editor 45/45, content detail 18/18, dashboard form 21/21,
  user detail 22/22.
- Browser evidence (Playwright 1.49 / Chromium 131, dev server on disposable DB):
  24 page/viewport/locale combinations (10 AR pages + Today/Students EN at
  1440x900 and 390x844) returned 200 with one shell, one `#content`, zero
  document overflow, desktop rail and mobile toggle present, and zero console
  errors, page errors or failed local requests. Cross-domain HTMX navigation
  from Today to People then Students updated the rail (People active), the
  contextual sidebar (Students active) and the URL. Quick-create and account
  menus, palette open/Escape, and the mobile offcanvas (open, close on
  navigation) also pass. Screenshots: `C:\Users\George\AppData\Local\Temp\
  lms_shots2`.
- Encoding audit note: the repo-wide `audit_text_encoding` is currently red only
  because an unrelated docs file appeared during the session
  (`docs/pending/lms_student_intelligence_architecture_prd.md`, created
  18:27, 60 non-ASCII lines, not authored by this work). It was not modified.
  Scoped audits pass: `management_system` 470 files, `locale` 2 files, and the
  handoff/instruction Markdown files were checked manually (0 violations).

Fourth wave (same day, still uncommitted):

- Quiz editor and quiz-submissions list converted; bodies extracted to
  `partials/quiz_form_content.html` and
  `partials/submission_dashboard_content.html`. `create_quiz`/`update_quiz` now
  return page-region fragments through `render_page()`, and
  `submission_dashboard` sets `content_template_name` so `render_dashboard()`
  returns the same fragment contract. Every editor hook survived (`#quiz-form`
  translations wrapper, `.questions-container` include, import panel ids,
  disabled fieldsets/status select, autosave x-data, export POST forms).
- The lesson editor wrapper/partial split from the third wave was confirmed by
  its owner; create/update routes pass the route/fragment sweep.
- A temporary draft quiz fixture (disposable DB only) proved update and
  submission-detail fragments in AR/EN: direct 200 with one shell/`#content`, no
  duplicate ids, HTMX returns `#page-region` + OOB regions with no `<html>` or
  shell. The fixture was deleted in the same run (0 rows remain).
- Browser check of the new pages (Playwright/Chromium, 1440 and 390):
  `/ar/quizzez/create/`, `/en/quizzez/create/`, `/ar/lessons/create/`,
  `/ar/lessons/668/`, `/ar/content-qa/` -> 200, one shell, one `#content`,
  zero document overflow, zero console/page errors; screenshots in
  `C:\Users\George\AppData\Local\Temp\lms_shots2`.
- New reference document:
  [ADMIN_WORKSPACE_NAVIGATION_AND_SHELL.md](docs/reference/ADMIN_WORKSPACE_NAVIGATION_AND_SHELL.md)
  explains the navigation model, capability funnel, shell/OOB lifecycle,
  `render_page`/`render_dashboard` contract and the extension recipe with
  diagrams; it is linked from `docs/reference/README.md`.

Fifth wave (same day, still uncommitted):

- Academic: `partials/academic_setup_content.html`, `levels.html` split into
  `partials/levels_content.html`, `calendar_management.html` split into
  `partials/calendar_management_content.html`, and
  `partials/calendar_cell_admin.html` icons. `levels_dashboard` and the calendar
  GET path now render through `render_page()`; their fragment sweeps pass. The
  student calendar partials and `calendar_day_sheet.js` selectors were left
  untouched by design.
- Media: `partials/media_processing_status_content.html`,
  `upload_video.html` split into `partials/upload_video_content.html`, and
  `partials/graduation_gallery_manage_content.html`; `upload_file` now renders
  through `render_page()`. Every media/gallery polling, staging, data-media-*,
  scope and delete hook survived the token diff.
- Reports: `partials/report_dashboard_content.html`,
  `partials/grade_matrix_content.html`, `partials/payment_matrix_content.html`.
  Their views already used `render_page()`; sweeps pass for combined/grades/
  payments in AR and EN. No summary metric was invented: grade distribution,
  at-risk, attendance percentage and payments coverage remain reported
  projections.
- Promotion: `partials/promotion_evaluation_content.html` (single `#content`
  root; the previous markup had unbalanced closing tags and the formula/preview
  outside the root) and `partials/promotion_history_content.html`. Five-step
  stepper is anchor-only with no fabricated active/done state; every formset,
  override/promote/export action and pagination contract preserved.
- Attendance: `partials/attendance_management_content.html` and
  `attendance_correction.html` split into
  `partials/attendance_correction_content.html`; the correction GET path now
  uses `render_page()`. The view gate stays `can_view_reports` (source of truth
  over the plan table). Fixed a pre-existing policy paragraph that printed raw
  `%(limit)s` placeholders.
- Backend fix: `promotion_formula` no longer raises a 500 when "preview" is
  posted for a scope without a saved formula; it renders an empty saved-results
  section. This was a pre-existing template-independent defect reproduced
  through the real route.
- Hygiene: stripped UTF-8 BOMs that had been written by earlier shell edits
  from nine changed files (including `admin_panel.html` and
  `pagination.html`), so pages no longer emit U+FEFF before the doctype or
  inside pagination markup. Added the remaining Arabic catalog entries
  ("Fully scanned", "Weight (%)", "Min. Pass (%)", "Total weight: 0%", academic
  descriptions, "Legend") and rebuilt both MO catalogs.
- Verification: all admin GET routes render 200 with one shell/`#content` and no
  duplicate ids; converted-route sweep passes for the full set (shell pages,
  applications, academic, levels, calendar target, promotion, media, upload,
  gallery, attendance, reports, editors); moved-token diffs keep 29/29 levels,
  48/48 calendar, 36/36 upload, 11/11 correction, 66/66 promotion, 19/19 history,
  54/54 quiz editor, 26/26 submissions. Browser check (Chromium, 1440/390)
  covered 14 wave-3 pages at both widths plus EN variants: 200, one shell, one
  `#content`, zero document overflow, zero console/page errors. Screenshots in
  `C:\Users\George\AppData\Local\Temp\lms_shots2`.
- Remaining waves: engagement (announcements + Telegram), R2 storage,
  submission-detail admin branch (`display_quiz`), then Phase 10 legacy
  `ad-*`/dead-CSS removal and Phase 11 full release matrix.

Sixth wave (same day, partially verified):

- Site & Apps converted and integrated: `partials/banner_manage_content.html`
  and `partials/app_release_manage_content.html` (15/15 and 40/40 contract
  tokens preserved). The six pre-existing Arabic gaps for release labels were
  added and both catalogs rebuilt; banners/releases route sweep passed before
  the environment loss.
- Reports part 2 converted: `partials/progress_dashboard_content.html`,
  `partials/progress_activity_sessions.html`,
  `partials/application_analytics_content.html`. Static integration review
  passed (31/31 and 40/40 contract tokens preserved, no missing msgids, all
  changed templates compile) and the fresh-database route/fragment sweep now
  passes for `/dashboard/progress/`, `/dashboard/reports/analytics/` in AR and
  EN, so these pages are runtime-verified as well.
- Fixed a latent template defect found by the compile sweep:
  `partials/admin_operation_status.html` had an unclosed `{% if %}` in its
  x-data attribute, so any page that included it during an active job would
  raise a template error. It now closes correctly and compiles.

Environment restored from scratch (same day, after the user's Docker cleanup):
Docker Desktop had come back empty, so a new disposable PostgreSQL was created
and the whole baseline was re-established instead of trusting earlier evidence.

- Container: `lms-workspace-db` = `postgres:16-alpine`, database
  `lms_workspace_dev`, user `lms_user`, password `local_dev_password`
  (disposable only; never production/SQLite). `manage.py migrate` applied the
  full chain through `0111_mobile_push_device_language`; `setup_db` created the
  canonical roles.
- Port note (2026-11-09): host port 55432 fell into a Windows excluded TCP range
  (55377-55476) for this non-elevated session and could not be bound. The same
  volume is served as `lms-workspace-db-run` on host port 5433, and all
  verification used `POSTGRES_PORT=5433`. Clearing the excluded range needs
  elevation; the database contents are identical.
- Synthetic verification rows (disposable, no real data): `qa_admin`,
  `qa_staff`, `qa_student` (password `LocalDevPass!234`), academic year
  `2026/2027` active, levels First/Second, one published `QA Course` offering
  and one published `QA Lesson`.
- Re-created verification scripts (Temp was also cleaned): `lms_route_sweep2.py`,
  `lms_render_all2.py`, `lms_browser_baseline.py`, `lms_msgid_check2.py`,
  `lms_compile_templates.py`, `lms_token_partial.py`, `lms_runserver2.ps1`.
- Fresh baseline evidence: core converted-route sweep passes (Today, Students,
  Courses, Lessons, Quizzes, Applications, Historical intake, Signup settings,
  Student 360); every admin GET route renders 200 with one shell, one `#content`
  and no duplicate ids; browser (Chromium, 1440/390, AR/EN) on Today/Students is
  200 with zero overflow, zero console/page errors, and cross-domain HTMX
  navigation updates rail + sidebar + URL; screenshots in
  `C:\Users\George\AppData\Local\Temp\lms_shots_baseline`.
- Environment notes: Redis is not running, so the dashboard cache logs
  read/write failures (non-fatal, as before); host Django is 5.2.17 while the
  project target is 5.1.4.

Engagement wave (same day, in progress, uncommitted):

- Converted and integrated: `partials/notifications_management_content.html`,
  `partials/telegram_accounts_content.html`, `telegram_config.html`,
  `partials/telegram_broadcast_list.html`. Token diffs preserve 18/18, 29/29,
  11/11 and 10/10 contract hooks; no new msgids were needed.
- `telegram_config.html` and `telegram_broadcasts.html` were split into
  `partials/telegram_config_content.html` / `partials/telegram_broadcasts_content.html`
  and their GET/POST render paths now use `render_page()`, so
  `/dashboard/telegram/` and `/dashboard/telegram/broadcasts/` pass the
  route/fragment sweep (previously full-shell fragments). Notifications and
  Telegram accounts already passed.
- Authorized structure decision for the Telegram inbox: keep the existing
  column/switch-target structure and `#telegram-chat-panel` innerHTML contract;
  do not add an `aw-chat-layout` three-track grid, a `#telegram-chat-context`
  OOB target, or new hx targets. The aw skin is applied to the existing
  elements, context details stay inside the existing panel, and profile images
  are wrapped rather than replaced by initials.
- R2 storage converted and integrated: `r2_management.html`,
  `partials/r2_browse.html`, `partials/r2_file_list.html`; the page body was
  extracted to `partials/r2_management_content.html` (with `{% load i18n %}`)
  and `r2_management_dashboard` now returns page-region fragments. Token diff
  preserved 45/45, 9/9 and 9/9 hooks; route/fragment sweep passes for
  `/dashboard/r2-management/`.
- Telegram broadcast compose/confirm/detail and the shared polling toggle were
  converted and integrated: `telegram_broadcast.html`,
  `telegram_broadcast_confirm.html`, `telegram_broadcast_detail.html`,
  `partials/background_polling_toggle.html`, plus the new content partials
  `partials/telegram_broadcast_content.html`,
  `partials/telegram_broadcast_confirm_content.html`,
  `partials/telegram_broadcast_detail_content.html`. Their views now use
  `render_page()`, and the broadcast list header was converted to the aw page
  head. The compose route passes the fragment sweep; confirm/detail were
  verified with a temporary broadcast row (created, exercised, deleted).
- Telegram inbox converted and integrated: `telegram_conversations.html`,
  `telegram_conversation_detail.html`, and the six conversation/message/panel/
  linked-user partials. The two page views were split into
  `partials/telegram_conversations_content.html` and
  `partials/telegram_conversation_detail_content.html` and now return
  page-region fragments; the panel/items/message fragment branches are unchanged
  and still render their own partials. The structure decision was honored: no
  three-track `aw-chat-layout`, no `#telegram-chat-context` target, no new hx
  target; aw classes were added alongside the `tg-*` JS hooks, profile images
  are wrapped in `aw-avatar`, and the reply/claim/release/delete/mark-read
  contracts and multi-stage pollers were preserved token-for-token. List sweep
  passes; detail and its HTMX fragment were verified with a temporary
  conversation row (created, exercised, deleted).
- Submission detail admin branch: `display_quiz.html` now adds, only when
  `extended_view == 'admin_panel.html'`, the workspace root class, a page head
  ("Quiz Details", quiz name and student) and a final-grade context strip. The
  shared student exam markup is untouched (token diff 0 removed/0 added; the new
  blocks are inside the admin-only conditional). Verified with temporary
  quiz/question/grade/submission rows (created, exercised, deleted): 200, one
  shell, one `#content`, page head and grade strip present. Accepted exception:
  this shared template still returns the full shell for HTMX page navigation
  (the client selects `#page-region`), because splitting it would risk the
  student exam branch; the strict fragment sweep does not apply to this route.
- Protocol evidence (fresh DB): one consolidated fragment sweep over 40
  converted routes (shell pages, People, Curriculum, Academic/levels/calendar,
  Attendance, Promotion, Media/upload/R2/gallery, Reports/analytics, Engagement
  including the Telegram inbox/config/accounts/broadcasts/compose, Site & Apps,
  Scanner) ends `ROUTE SWEEP PASSED`. One consolidated browser matrix over 38
  routes at 1440x900 and 390x844 (AR, plus Today/Students EN) returns 200 with
  one shell, one `#content`, zero document overflow and zero console/page
  errors; the R2 stats API made `networkidle` time out, and a DOM-load rerun at
  both widths confirms 200/shell/content/overflow 0. Screenshots in
  `C:\Users\George\AppData\Local\Temp\lms_shots_matrix`.
- Background jobs / notification history converted and integrated:
  `partials/background_jobs_content.html`, `partials/background_job_detail_content.html`
  and `partials/notification_delivery_content.html`. The list keeps every
  `backgroundJobsMonitor` row contract (`data-job-record`, `data-job-field`,
  the single `<progress>`, poll error); the detail page keeps the summary
  `data-job-*` root, progress element and polling/redelivery/withdraw forms; the
  delivery sections keep every id, hx chain, form and pagination arguments.
  Verified against an existing job row: detail returns 200 with the aw shell and
  returns a page-region fragment for HTMX, monitor attributes present. The
  student notification inbox partials (`notification_history_items.html`,
  `notification_history_page.html`) were deliberately NOT converted: they are
  student-owned (`ps-notif-*` under `base.html`), and aw CSS is scoped to
  `body.aw-admin`; recorded as a scope decision.
- Leftover converted-page classes cleaned: `partials/application_analytics_content.html`
  and `partials/telegram_message_list.html` no longer carry stray `ad-*` visual
  classes; `ad-table` remains only as the documented table hook.
- Phase 10 scan: 161 distinct `ad-*` names remain across 45 files, but they are
  the preserved theme showcase/reference templates, the shared `ad-table`/
  `ad-table-shell` JS hooks, JS-generated markup (`lessonForm.js`,
  `media_upload.js`, `r2Manager.js`), and two surfaces still being converted
  (`user_bulk_form.html`, `drive_files.html`). Mass CSS deletion is therefore
  not safe until those final surfaces land; the remaining removal is a bounded
  follow-up rather than a wholesale stylesheet delete.
- Final two surfaces converted and integrated: `user_bulk_form.html` (body split
  to `partials/user_bulk_form_content.html`, `user_bulk_create` moved to
  `render_page`) and the shared `drive_files.html` folder/file picker. Token
  diffs preserved 12/12 and 6/6 hooks; the drive picker keeps `#drive-files`,
  `.col`, `.card-body`, `.card-title`, `.file-icon`, `data-id` and
  `@click="addFile"`; bulk-create and the pages that include the picker pass the
  fragment sweep.
- Phase 10 disposition: the remaining `ad-*` names are the documented
  `ad-table`/`ad-table-shell` JS hooks, the preserved `theme_showcase`
  reference templates, calendar/file-picker classes that are JS/CSS hooks, and
  JS-generated markup in `lessonForm.js`/`media_upload.js`/`r2Manager.js`.
  Mass stylesheet deletion is therefore unsafe and was not done. The dead
  `partials/empty_state.html` component (zero callers) was deleted and the last
  stray `ad-icon--danger` class in the shell replaced with a Bootstrap utility.
- Phase 11 evidence: all admin GET routes render 200 with one shell, one
  `#content` and no duplicate ids; a 40-route fragment sweep passes; a 38-page
  browser matrix (1440x900 and 390x844, AR plus EN samples) reports zero console
  and page errors; the final four surfaces (bulk import, background jobs,
  notification history, job detail) pass at both widths with zero body overflow
  and zero console errors. Note on measurement: in RTL, wide tables inside an
  internal `aw-table-wrap` scroll container can make
  `document.documentElement.scrollWidth` exceed the viewport while
  `document.body.scrollWidth` stays exact and `window.scrollX` cannot change
  (body uses `overflow-x: clip`), so the acceptance measure uses body width.
- Remaining: Phase 11 completion for any future page, and then the Telegram
  support chat enhancement spec.

Review pass (2026-11-08): full review report at
[ADMIN_WORKSPACE_REVIEW_2026-11-08.md](docs/current/ADMIN_WORKSPACE_REVIEW_2026-11-08.md).
Fix applied during the review: the five `request.user.role.role == 'admin'`
checks in the shared table partial now use `aw_capabilities` +
`caps.manage_academic_setup` (the exact `recalculate_quizzes` decorator); dead
`partials/components/mobile_menu.html` and `partials/empty_state.html` were
deleted (no callers); the shell's last `ad-icon--danger` became a Bootstrap
utility; leftover `ad-*` visual classes were removed from the analytics and
Telegram message partials; `render_dashboard` lost its mutable default argument;
and the latent unclosed `{% if %}` in `partials/admin_operation_status.html` was
fixed. Prototype parity re-verified token-for-token (tokens, radii, fonts,
rail/sidebar/topbar geometry, no `proto.css` import, overlay token scoping).
Security probe re-ran on the fresh DB: signed selection round trip plus foreign
view/actor rejection, export parity, strict filter parsing, capability matrix
(admin 9 domains, staff without admin domains, student none), 403/200 role
checks - all pass. Query audit over 24 converted routes: 4-23 statements, no
repeated statement four or more times. Review finding P-2 was then implemented:
`aw_page_head_main.html` now owns the eyebrow/title/description (plus an optional
`page_head_note`) and `aw_page_head.html` owns the actions slot; fifteen pages
were migrated with their existing action markup kept byte-for-byte, and only
`display_quiz.html` keeps its own admin head because it is the shared student
exam template. Exactly one `.aw-page-head-main` and one `<h1>` now render per
page (12-render browser spot check at 1440/390, zero console errors). The missing
"Job details" Arabic/English msgid used by the job detail card was added and both
catalogs rebuilt. Remaining review findings, recorded and not silently dropped:
~84 `aw-*` selectors are a reserved component inventory with no current
reference; the dead file components and the unrouted theme showcase were later
deleted, and shared question rows keep their Bootstrap student exam markup and
receive the admin skin through a conditional wrapper.

Admin selector decision and responsive pass (2026-11-09, product-approved):

- Every runtime admin hook was renamed off `ad-*`, including the interactive
  calendar. Tables keep only `aw-table`/`aw-table-wrap`; the promotion editor
  uses `aw-rules-table` with its legacy geometry restored; the calendar moved to
  `aw-calmg-*`/`aw-calendar-*`/`aw-legend-swatch` with a 422-line
  `body.aw-admin` parity block, updated `calendar_day_sheet.js` and no legacy
  fallback; `media_upload.js` emits `aw-card`/`aw-card-body`/`aw-btn`/
  `aw-row-actions`/`aw-alert`; `application_analytics.js` now reads
  `.aw-card-body` (its old selector silently missed); dead `.ad-tab` and
  `.ad-filters` fallbacks were removed, and generated preset ids became
  `aw-preset-*` while the saved-filter storage key stayed unchanged so existing
  presets survive.
- Calendar parity evidence: before/after screenshots pixel-identical at
  1440/1024/834/390, zero computed-style differences on 15 measured elements,
  DOM contract unchanged (ids 132, data-* 261, hx-* 218, names 26, state classes
  70); student calendar still emits only `sd-*`.
- Responsive matrix (2026-11-09): twelve widths - 1920x1080, 1470x900 (MacBook
  Air 13-inch M4 default scaled), 1440x900, 1366x768, 1280x800, 1180x820,
  1024x768, 834x1112, 768x1024, 430x932, 390x844 and 360x800 - across eleven
  representative pages plus the calendar. Every combination returned 200 with
  one shell and one `#content`, zero body overflow and zero console/page errors;
  rail/sidebar show above 991.98px, mobile toggle at or below it; the calendar
  keeps seven columns at every width with working day sheet and modals.
  Screenshots in `C:\Users\George\AppData\Local\Temp\lms_shots_responsive` and
  `lms_cal_shots_after`.
- Defect found and fixed by the matrix: the mobile menu toggle was visible on
  desktop because the later `.aw-icon-btn` display rule beat the base
  `.aw-mobile-toggle` rule at equal specificity. It is now scoped through
  `body.aw-admin .aw-topbar .aw-mobile-toggle` for both hide and mobile-show.
- Environment limit: the R2 stats endpoint waits about 78 seconds when the
  worker/Redis stack is absent, so the provider page is excluded from the timed
  responsive matrix and needs a worker-backed run.

Telegram support chat spec decisions confirmed by the product owner
(2026-11-09, recorded in the spec document): unique active normal full-year
enrollment for the current level with "Level not assigned" otherwise; archive
Telegram-origin media only within the provider `getFile` range; 5-minute voice
cap with OGG/Opus, MP3 and M4A, labeled audio/document fallback and no
transcoding; one media item per reply; old-bot digest copies become uneditable
after rotation; failed admin digests get automatic bounded retry with at most
three attempts and lost-response idempotency handling.

UI leftovers closed (2026-11-09): the shared `questions_rendering.html` now adds
`.aw-quiz-editor` only when `is_student` is false, and a scoped
`body.aw-admin .aw-quiz-editor` block skins its cards, buttons and form controls
without touching the student exam markup; the admin quiz editor, import result
and submission detail therefore match the workspace. Scanner preview alerts are
`aw-alert` with a new success tone, and the lesson media part cards (server
template and `lessonForm.js` generator) use `aw-part-card`/`aw-part-head`/
`aw-part-body`/`aw-part-foot` with `aw-select`/`aw-input`/`aw-pill`/`aw-btn`.
`display_quiz` info alerts only render for student upcoming/ready states, so no
admin change was needed. Verified: 116/116 templates compile, quiz/lesson/
scanner route sweep passes, `manage.py check` clean, encoding clean, and a
browser check at 1440/390 shows one `.aw-quiz-editor`, zero overflow and zero
console errors.

Lesson delete affordance (2026-11-09): the editor danger zone now renders a
Delete lesson button for `caps.delete_content` (admin-only, the same
`can_delete_content` gate the `DeleteLesson` view enforces). Because HTML forbids
nested forms, the button uses `form="aw-lesson-delete-form"` and the actual POST
form is declared after the editor form with CSRF and a form-level confirm
message. `lesson_id` was added to the editor context. Verified with a temporary
lesson: admin sees the button and POST deletes (302, row gone); staff sees
nothing and a direct POST returns 403; CSRF is enforced by the form. The stale
comment claiming a row action existed was replaced.

Dead-code removal (2026-11-09, product instruction: no dead code or legacy):

- Deleted the unused file components, the unrouted `theme_showcase` directory,
  `admin_proposal.html` and `admin_proposal.css` after a repo-wide reference scan
  showed only self-references.
- CSS was pruned from evidence, not guesswork: a live-class audit combined
  rendered HTML from 39 admin routes, all template source classes, JS-emitted
  classes and the dynamic families (`aw-avatar--*`, `aw-btn--*`, `aw-pill--*`,
  `aw-kpi--*`). It removed 78 unreferenced `aw-*` selectors (118 selector
  fragments, 114 rules) from `admin_workspace.css` and every `ad-*` selector
  (672 fragments, 595 rules) from `app_admin.css`, using a tinycss2 parse/rewrite
  with brace validation. Sizes are now 103,442 and 54,624 bytes; both parse with
  zero errors and zero remaining `ad-*` selectors. The saved-filter storage key
  and every live JS hook (`tg-*`, `.row-checkbox`, `.video-container`,
  `.card-title`, `.file-icon`, `data-*` contracts) were kept.
- Visual regression after pruning: 1470x900 Today/Students/Reports/Telegram inbox
  and 1440x900 quiz editor/calendar/lesson editor render with zero console errors
  and zero body overflow. Reports, inbox and quiz editor are pixel-identical;
  Today differs only in its clock label and Students only in last-login
  timestamps (both changed by the test session), while the calendar crop differs
  only because the temporary fixture chips were deleted.

Telegram support chat U1-U5 (2026-11-09, migration 0112):

- U1 level projection: `telegram.support.current_level_labels()` resolves the
  unique active, normal, full-year enrollment in the active academic year with
  one bounded query and returns the translated "Level not assigned" label for
  missing or ambiguous cases. The label feeds the conversation list page, the
  thread header and the digest snapshot line ("Level: ...").
- U2 canonical answer state: `TelegramMessage` gained `answered_by`,
  `answered_at`, `answer_reply`, frozen `covered_message_ids` on queued replies,
  the sending `bot_config`, an `answered_at` index and an `unavailable`
  resolution choice. Migration `0112_telegram_support_answer_state` applied to
  the disposable database.
- U3 shared prefix operation: `telegram/support.py` freezes the still-unanswered
  inbound IDs from conversation start through the selected source, rejects
  overlapping queued/sending coverage, and writes attribution only after the
  student send is confirmed. Replies to an already answered message are
  follow-ups with empty coverage.
- U4 website target: the reply form and view now carry the internal
  `TelegramMessage` primary key; `_valid_reply_target` validates the inbound row
  inside the conversation. Telegram adapters keep chat ID plus provider reply
  target. Provider IDs are never used as the website target.
- U5 digest and refresh: every delivered admin digest for every covered source is
  kept and annotated with "Answered by @admin"; the 48-hour edit gate was
  removed for edits (deletion keeps its own limit), the sending bot config is
  recorded and a rotated bot marks the copy `unavailable`. The message poll
  carries a state token and returns an OOB replacement when answer or digest
  state changed without new message IDs. Deleting a sent answer clears only its
  attributed inbound rows and reopens the conversation only when the latest
  inbound is pending again.
- Verification: fake-bot ORM probe passed all cases - level projection, covered
  IDs [1,2], inbound 1 and 2 answered by the admin, inbound 3 pending,
  conversation stays open/claimed, both digests edited with the original text
  plus the answer line, third digest untouched. HTTP probe passed level in
  header, answered and pending badges, PK reply target, stale-state OOB refresh
  and unchanged-state append-only. `manage.py check`, migration check, template
  compile, route sweep and encoding audit are clean.
- U6 media/voice completed: the validator accepts OGG/Opus, MP3, M4A and WebM
  with magic-byte checks, 20 MB and a server-side ffprobe limit of 300 seconds;
  `TelegramAttachment.duration_seconds` was added (migration 0113 applied).
  Web uploads and Telegram-origin media both use one shared reply operation;
  Telegram admin media requires a digest reply, enforces the document MIME
  allowlist and the 20 MB `getFile` archive cap, archives a private R2 copy and
  preserves the provider file ID server-side. The composer gained a fake-tested
  recorder (start/stop/preview/use/discard, no auto-send, track and object-URL
  cleanup) and the raw file input is visually hidden behind the styled label.
  Review document: docs/current/TELEGRAM_SUPPORT_MEDIA_REVIEW_2026-11-09.md.
- Verification: fake-bot media probe passed all nine cases (voice classification,
  301s rejection, web voice send/content type/attribution, provider voice relay,
  archived attachment, Telegram admin media); Playwright with a fake microphone
  passed start/stop/preview/attach with zero console errors; template compile,
  `manage.py check`, migration check, Telegram route sweep and encoding audit are
  clean.
- Next Telegram work: live provider acceptance with a non-production bot and the
  Redis/worker stack (digest edits beyond 48 hours, delivery/unknown paths,
  Telegram-origin large media, native mobile push).

Infrastructure follow-up (2026-11-09): support audio duration validation runs
synchronously in the web process, so the runtime image now inherits the media
stage (FFmpeg/FFprobe) and `FFPROBE_BINARY` is configurable in settings,
`.env.example`, `.env` and both Compose environment blocks. The native FFmpeg
media pipeline remains limited to the media queue. `docker build --check` passes
and `docker compose ... config` resolves the new variable in every app service.

Email flow hardening (2026-11-09): all four transactional emails
(`password_reset`, `application_received`, `application_activated`,
`application_declined`) now extend one RTL-aware table template with the
workspace palette (cream, teal, gold, paper), the institute emblem, a centered
CTA and a copied-link fallback. Subjects are Arabic for reset, received,
approved and not-approved. `tasks.py` now reads the canonical site domain from
settings instead of a second module-level env read, and application status
emails share one broker-failure fallback in `utils/email.py` so a missing
Celery broker cannot break signup or a decision. Validation used the locmem
backend and eager Celery: password reset returned 302 and sent one Arabic email;
received/approved/not-approved tasks each sent Arabic RTL HTML; HTTP decline and
activate decisions returned 302, changed status and sent the matching Arabic
email; English renders LTR with no Arabic leakage; a forced broker failure still
delivered the application email synchronously. Remaining email gate: `.env`
still has empty `DJANGO_EMAIL_HOST_USER`/`DJANGO_EMAIL_HOST_PASSWORD`, and the
`noreply@bibleinstitute.edu` sender must be an authenticated/verified mailbox or
a transactional provider must be configured; the plain-text alternative is still
empty and should be added before release.

Known follow-ups (not done): provider acceptance (R2 stats/search, Telegram
delivery, media workers) remains
separate from template verification and needs the Redis/worker stack; the
app_admin.css file still carries live shared rules
for Telegram/media/progress components even though all its legacy `ad-*`
selectors were removed.

Decisions recorded: background jobs and notification history live under the
Overview domain; the top-bar bell links to the existing authorized admin queue
pages without an invented unread badge; the sidebar footer shows the actor chip
instead of a fabricated active-year query; page-level invalid forms keep the
existing 200 + bound-error re-render because the vendored HTMX runtime does not
swap non-2xx responses; the students tab strip covers the application decision
only, while account state is an explicit, separately labelled filter.

Open/blocked decisions (not implemented, not silently removed): student
directory scope (student-only versus all-user management); level/enrollment
columns and filters need a canonical current-level definition across years;
student bulk Message/Export-selected/Deactivate need named channel, selection,
limits and authorization contracts; Today missing-scan and receipt-coverage
metrics need numerator/denominator and eligibility decisions; Today system
health and the attendance-week chart have no bounded existing source; Courses
"Updated" needs an update-time definition; lesson media/duration and quiz
average projections remain open; Student 360 standing/year-progress/attendance
metric definitions remain open; the admin bell attention inbox needs its own
persistence contract.

Remaining environment limits: no browser harness is configured in this session,
so visual EN/AR/RTL screenshots and console-error acceptance remain open; no
staff fixture exists in the disposable database (staff path verified through the
capability functions and settings review); Redis is not running, so the
dashboard cache reports read/write failures and warm-cache evidence used LocMem;
the host runtime is Django 5.2.17 while the project target is 5.1.4.

Next safe step: convert the remaining admin pages in dependency order, starting
with the People pages (applications, historical intake, signup settings,
student 360/editor), then Curriculum/Media/Reports/Engagement, keeping the same
shell, primitives and response contracts and reviewing each complete diff.


Latest completed user instruction (8 November 2026): implement B01-B05/F01 from
[the dated bug register](docs/pending/QUIZ_LESSON_NOTIFICATION_BUGS_2026-11-06.md),
then conduct a full pre-merge review. Feature and follow-up changes are applied
in the current working tree; they are not deployed or merged. The R2 dashboard
`load_stats` reference is removed, exception tracebacks are preserved in the
privacy-safe request log, and quiz duration has no 480-minute product cap;
negative durations are rejected. Migration 0108 carries the final duration
field type.
The pre-existing dirty notification/jobs and remediation work described below
was preserved; this turn stayed within the latest quiz/lesson/notification and
attendance request. No stage, commit, push, production migration or real SQLite
operation was performed.

Active follow-up (8 November 2026): user requested top-of-file imports,
post-send notification withdrawal across Telegram, the student inbox and mobile
push, plus a corrected and documented Telegram support lifecycle for multiple
admins. The implementation and source review are complete. Preserve both
repositories' pre-existing dirty state; no staging or commit was performed.

Additional 8 November follow-up: mobile push language is now stored per
MobilePushDevice using the existing normalized Accept-Language request. The
mobile app restores its per-device language before registration and repeats
registration after language changes (including tokenless opt-outs). The push
worker selects the matching Arabic/English notification snapshot with a
non-empty fallback. Migration 0111 defaults existing device rows to Arabic.
Migrations 0109-0111 were applied to the verified disposable PostgreSQL database
after a fresh custom-format backup; production and SQLite were not touched.

Current pre-merge repair (8 November 2026): enforce the current effective quiz
window before reusing a saved attempt; keep upcoming/closed status authoritative
over any snapshot; serialize per-student schedule changes with attempt creation;
remove duplicate web/mobile snapshot reads and the unused quiz-open helper; make
the quiz-status API error generic; and verify the deadline index plan. Preserve
the existing staged changes; no database migration is run outside the verified
disposable PostgreSQL database.

Follow-up backend files: `management_system/models.py`, `mobile_api.py`,
`mobile_urls.py`, `mobile_push.py`, `notification_history.py`,
`notification_redelivery.py`, `notification_views.py`, `job_monitor.py`,
`job_monitor_views.py`, `telegram/broadcasts.py`, `telegram/notifications.py`,
`telegram/support.py`, `telegram_views.py`, `urls.py`, and the notification,
Telegram chat/conversation/message and broadcast templates. New files:
`management_system/mobile_notifications.py`,
`management_system/notification_withdrawal.py`,
`management_system/telegram/deletion.py`, and migrations 0109, 0110 and 0111.
Mobile files: `app/_layout.tsx`, `src/notifications/register.ts`,
`docs/MOBILE_DEVELOPER_CONTRACT.md`,
`docs/MOBILE_AUTHENTICATION_EXTENSION_PLAN.md`,
`docs/STUDENT_WEB_MOBILE_EXTRACTION_PLAN.md`, and
`docs/REACT_NATIVE_EXPO_ARCHITECTURE_AND_BEST_PRACTICES.md`. Handoff docs:
`project_memory.md`, this file, the dated bug register and
`docs/current/TELEGRAM_SUPPORT_LIFECYCLE.md`. No unrelated staged or dirty
files were staged, reset or overwritten.

Implemented contract: upcoming quizzes show a distinct scheduled state and
withhold questions until explicit start; lesson `opening_date` is optional and
gates student/media/Telegram access; quiz duration defaults to 60 minutes and
each attempt has a persisted deadline clamped to its effective close; human
dates include weekday and timezone where appropriate; notification text
distinguishes available window from allowed attempt time; student attendance
counts paired `SCAN` entrance/exit records regardless of timing under the
existing `attendance_scanned` progress key and omits score, while authorized
management reporting shows both count and score.

Preflight/runtime boundary: host Django 5.2.17 while the project target is
5.1.4. Disposable PostgreSQL is `lms-disposable-pg`, localhost:55432, database
`lms_remediation_20261105`, PostgreSQL 18.6. The pre-feature dump is
`C:\Users\George\AppData\Local\Temp\lms-before-quiz-lesson-attendance-20261107.dump`
(430056 bytes; the earlier preflight listed 842 entries). Only this disposable
PostgreSQL database received migrations 0107 and 0108. The follow-up dump
before 0108 is `C:\Users\George\AppData\Local\Temp\lms-before-duration-cap-20261108.dump`
(430553 bytes; SHA256 `12E79F977432B33B89649F886E0F272A388EB305412607C5FFB7CC3A5E35E7D1`).
The original SQLite path and production were not touched.

## Latest completed unit

8 November 2026: implemented the quiz/lesson/notification and attendance fixes
from B01-B05/F01. New quiz attempts start only through the explicit web/mobile
start action; question payloads are withheld before opening; deadlines are
server-owned and capped at effective closing. Future lessons are gated at
student detail, media/progress and Telegram access. Human-readable date strings,
clearer event copy, and student scanned-day count versus authorized score are
wired through their owning callers.

Exact source/document files changed for this unit:

- `management_system/academic_copy.py`, `attendance_matrix.py`,
  `course_content.py`, `forms.py`, `media_delivery.py`, `mobile_api.py`,
  `mobile_urls.py`, `models.py`, `progress_activity.py`, `quiz_attempts.py`,
  `quiz_import.py`, `report_export.py`, `student_notifications.py`,
  `telegram/navigation.py`, `telegram/notifications.py`, `telegram_tasks.py`,
  `urls.py`, `views.py`.
- `management_system/static/css/app.css`, `static/css/app_student.css`,
  `static/js/alpine/components/quizJsonImport.js`,
  `static/js/alpine/components/tableManager.js`.
- `management_system/templates/content_detail.html`, `course_detail.html`,
  `display_quiz.html`, `lesson_form.html`,
  `partials/attendance_management_content.html`,
  `partials/quiz_import_result.html`, `partials/report_dashboard_content.html`,
  `profile.html`, `quiz_form.html`.
- `management_system/utils/attendance.py`, `helpers.py`, `lesson_access.py`,
  `quiz_access.py`, `reports.py`, `student_data.py`, `timezones.py`.
- `locale/ar/LC_MESSAGES/django.po`, `django.mo`,
  `locale/en/LC_MESSAGES/django.po`, `django.mo`, `project_memory.md`,
  `IMPLEMENTATION_MEMORY.md`, and the local ignored report
  `docs/pending/QUIZ_LESSON_NOTIFICATION_BUGS_2026-11-06.md`.
- New migration: `management_system/migrations/0107_scheduled_lessons_timed_quiz_attempts.py`.

Migration 0107 adds optional lesson `opening_date`, 60-minute-default quiz
`duration_minutes`, quiz publication event versioning, and required snapshot
`deadline_at`. Legacy snapshots backfill to their effective close because
historical start times are unknown. It was applied only to disposable
PostgreSQL `lms_remediation_20261105`; there were no snapshots to backfill.
Pre/post counts match: User 8, Level 5, AcademicYear 2, AcademicYearLevel 4,
CourseOffering 1, Enrollment 2, Lesson 3, Quiz 0, Question 0, Submission 0,
Grade 0, AttendanceRecord 0, LectureProgress 0, QuizAnswerSnapshot 0. No null
snapshot deadlines remain.

Validation:

- Target image `lms-fix15-runtime` (Django 5.1.4) with a read-only workspace
  mount: `manage.py check`, `manage.py makemigrations --check --dry-run`, and
  rollback-only PostgreSQL ORM/HTTP probes passed. The 0108 duration probe
  accepted 0 and 481, rejected negative input and rolled back its fixtures.
- Synthetic HTTP 500 probe confirmed `NameError` traceback logging with a
  sanitized request path. Post-0108 schema is PostgreSQL `integer` with a
  non-negative database constraint; migration leaf is 0108. Academic row
  counts before and after 0108 match.
- Focused probe covered upcoming web detail with no question text, no pre-open
  start (403), future lesson DTO/detail denial, strict opening/closing edges,
  22:30 start capped at 23:00, accepted-answer finalization, date formatting,
  bilingual snapshots/Telegram wording, and student overview/report/matrix
  attendance output.
- Host Django 5.2.17: `manage.py check`, migration drift, `compilemessages -l
  ar -l en`, `audit_text_encoding` (649 files), `compileall` and `git diff
  --check` passed. No unit-test module or dependency was added.

Remaining proof after the pre-merge re-review: authenticated mobile API start,
real browser/device and provider rendering, concurrent attempts and worker
restarts, broader edge cases, CSV/XLSX and role-gate parity, and release-volume
measurements on persistent application tables. The synthetic PostgreSQL plan
and disposable migration rehearsal are recorded below. The updated mobile
client passed `node node_modules/typescript/bin/tsc --noEmit` in the sibling
checkout. The project target is Django 5.1.4; the target-image system checks and
migrations are now verified. No production deployment or production migration
was run.

Pre-merge re-review (8 November 2026): fixed the quiz schedule/start race by
locking Quiz only during attempt creation and exceptional-window updates. Save,
submit and reconciliation lock each student's snapshot, and reconciliation
locks due snapshots before reading answers; this avoids serializing every
student's autosave on one quiz row. Migration 0110 adds the
deadline index, and the synthetic PostgreSQL plan uses it for both the periodic
due-quiz scan and the per-quiz locked batch. Lesson redelivery rechecks current
availability. Quiz detail reuses its loaded snapshot, and the unused
`is_quiz_open`, `student_quiz_attempt_status` and `build_report_data` wrappers
are removed. `api_quiz_status` logs exception details and returns a generic
client error while preserving authenticated access denials as HTTP 403.
Telegram retry and stale-send recovery lock the notification before its
delivery row, so withdrawal wins over a later retry; stale support replies
become `UNKNOWN` rather than being resent. Recovery batches are bounded.
The unused `views.py` import found by review was removed. No nested imports were
found in 252 first-party Python files.

The 8 November disposable PostgreSQL backup is
`C:\Users\George\AppData\Local\Temp\lms-before-0110-0111-review-20261108.dump`
(430581 bytes; SHA256
`DD383BDDE38AE43FD7F6713C67111A0EB7BF37A331E998DBE79924103CD5A6C2`).
Migrations 0109-0111 applied successfully on `lms_remediation_20261105` with
the target Django 5.1.4 runtime; migration leaf is 0111. Core pre/post counts
match: User 8, Level 5, AcademicYear 2, AcademicYearLevel 4, CourseOffering 1,
Enrollment 2, Lesson 3, Quiz 0, Question 0, Submission 0, Grade 0,
AttendanceRecord 0, LectureProgress 0, QuizAnswerSnapshot 0, TelegramMessage
0, TelegramBroadcastRecipient 5, and TelegramNotificationDelivery 11. The new
broadcast message table has 0 rows (no old provider message IDs to backfill),
both existing mobile device rows have the new Arabic default, no constraints
are unvalidated, and the deadline index exists.

Target-image `manage.py check --tag models --tag urls --tag security`,
`makemigrations --check --dry-run`, bilingual `msgfmt --check`,
`audit_text_encoding` (659 files), focused Ruff `F401`/`F821`, full first-party
AST/import scan, and `git diff --check HEAD` pass. Repo-wide Ruff still finds
three pre-existing unused imports in historical migrations 0035, 0044 and 0095;
those files were not changed. Synthetic PostgreSQL 18.6 plans with 1,000,000
snapshot rows and 10,000 overdue rows use the deadline index: the 50-quiz scan
returned in 2.4 ms, and the per-quiz locked 100-row batch in 0.7 ms. These are
temporary-table measurements, not a production-table benchmark. Django checks
used a read-only source mount, an internal Docker network, dummy secrets and a
disabled SQLite source path.

Source review found no remaining quiz/attendance authorization blocker. The
staff/admin report gate hides score from students and moderators; paired scans
count regardless of timing. One non-blocking reliability gap remains: failed
Telegram support digests stay visible in the web conversation history but have
no automatic or operator retry action. Automatic retries can duplicate a
message when Telegram accepted it but the response was lost; decide whether to
add a safe manual retry workflow before relying on these alerts. Outbound
Telegram rows also do not retain the sending bot identity, so deletion uses the
active bot and may fail after switching to a different bot. Real two-admin and
browser concurrency, Telegram and mobile-provider behavior, native push
dismissal, and release-volume measurements remain unverified. No live provider
calls, production migration, stage, commit, push or deployment occurred.

## Previous completed unit

The first requested modification is complete: the admin jobs and notification
history page is present with search/filtering, polling pause/resume, readable
saved content and delivery outcomes, and failed-only retry/resend-all actions.
This follow-up review also corrected storage path/row lock order for private
application uploads, included academic payment receipts in reference rewrites,
and protected gallery/APK references, gallery jobs and APK publish/delete paths
from generic storage rename/delete races. These follow-up code changes passed
static checks and the PostgreSQL, worker and focused HTTP checks recorded below.
Runtime used a secret-free source copy in an OS-isolated, loopback-only
container namespace; no host source or SQLite file was mounted into
target-controlled processes.

## Earlier completed unit

7 November 2026: completed the requested saved notification history and
redelivery workflow on top of the background jobs page. Admins can search/filter
all saved inbox notifications and inspect original Arabic/English text, action,
read state and paginated per-channel outcomes. Exact Telegram text is shown when
captured; old attempts without a snapshot are identified. Expo ticketed pushes
remain active until receipt confirmation. Provider IDs, tokens and chat IDs are
not rendered. A browser-level toggle pauses/resumes polling, remembers the
choice across reloads, and resumes immediately. Toggle strings are rendered by
Django so the unprefixed JavaScript catalog cannot show Arabic in an explicit
English session.

Admins can enqueue failed-only retry or resend-all from saved notification and
Telegram broadcast details. Failed-only retries only latest failed channel
attempts and creates no duplicate inbox entry; resend-all creates new visible
inbox copies. Prior attempts and broadcast root outcomes remain unchanged.
Pending/recovered channels are not duplicated. Audience selection is frozen;
actor, source and recipient eligibility are checked again before dispatch.
Provider receipt/send outcomes, not queue acceptance, set terminal progress.
Normal system-notification materialization and existing provider workers remain
the owners of the ordinary send path.

Feature owners: management_system/job_monitor.py, job_monitor_views.py,
notification_history.py, notification_redelivery.py, admin_operation_tasks.py,
admin_operations.py, models.py, mobile_push.py, telegram/broadcasts.py,
telegram/notifications.py and telegram_views.py. UI/routes: urls.py,
templates/background_jobs.html, partials/background_jobs_content.html,
partials/background_job_detail_content.html, partials/notification_delivery_content.html,
partials/background_polling_toggle.html, telegram_broadcast_detail.html and
static/js/alpine/components/backgroundJobsMonitor.js. Updated project_memory.md,
docs/current/README.md and [feature handoff](docs/current/BACKGROUND_JOBS_PAGE.md).

Migrations 0104-0106 store notification redelivery lineage/visibility and
provider text snapshots, broadcast skipped progress and broadcast-root lineage.
They were applied/rehearsed only on disposable PostgreSQL after the pre-0106
backup at `C:\Users\George\AppData\Local\Temp\lms-notification-redelivery-0106.dump`
(SHA256 `598F65AF3F22BBCC4DED1D5F77187B134CA24279E771F86AAF91F3F64D15923C`).
All 62 management-model counts matched during migration rehearsal. Final ORM,
worker and HTTP acceptance used target Django 5.1.4 and fake Expo/Telegram
adapters: failed-only selection, no recovered-channel duplicates, resend-all
inbox and provider completion, ticket-to-receipt transition, source-ineligibility
skips for both channels, broadcast lineage, role denial, CSRF, escaping and
private credential exclusion passed. No real provider sends were made.

Live local WSGI/Chromium passed notification search/detail at EN/AR, 390/1440,
saved message content, responsive overflow, translated toggle labels, paused
state across reload, no status polling while paused and an immediate status
request on resume for both notification-job and Telegram-broadcast details.
Fixture cleanup returned every management-model count to its saved baseline.
Synthetic Telegram dispatch messages from earlier probe runs were identified by
task name and argument and removed from the dedicated validation Redis queue;
the final acceptance probe patches broadcast wake dispatch and leaves no test
messages in that queue.

Target checks after the feature: Django system check clean; no migration drift;
encoding audit passed 646 text files; backgroundJobsMonitor.js passes Node
syntax check; catalog msgfmt validation and scratch Python compilation pass;
locale diff-check is clean. Repository-wide diff-check is being closed with the
final integrated review. No application test module or dependency was added.
Disposable database leaf is 0106. No production migrations, provider calls,
staging, commit, push or deployment.

Scratch verification: TEMP/lms_notification_acceptance.py,
lms_notification_browser.py and lms_notification_acceptance_manifest.json.
See [background jobs and notification history](docs/current/BACKGROUND_JOBS_PAGE.md)
for route, behavior, migration and verification details.

## Previous completed unit

6 November 2026: added the requested searchable/filterable background jobs page.
Admin navigation -> Background jobs (`/ar/dashboard/background-jobs/`, English
counterpart `/en/dashboard/background-jobs/`). Admin-only unified view of
management, quiz, media, gallery, announcement and confirmed Telegram batches.
Search operation labels, requester, reference or target; filter category,
operation, status and inclusive Cairo-local dates. 25 rows per SQL page. Live
status polling reads visible IDs only, pauses hidden, backs off failures and
stops at terminal/teardown. Media stage, attachment and cleanup remain distinct.
The existing list/detail query, 10,000-history EXPLAIN and previous browser
verification are documented in the feature handoff and prior archived memory.

## Previous completed unit

6 November 2026: user requested "Fix all then review" for all 15 findings in the
[cleanup behavior review](docs/current/CLEANUP_REVIEW_2026-11-06.md).
All 15 are corrected and re-reviewed. The complete mapping, caller coverage,
changed contracts, evidence, commands and practical limits are in
[CLEANUP_FIXES_REVIEW_2026-11-06.md](docs/current/CLEANUP_FIXES_REVIEW_2026-11-06.md).

Comparison branch was fetched again after implementation:
`personal/codex/lms-expansion-aligned` remains
`68b41f8118b281d936acaf3902883e61842c970e`.
Target is `upgrade-clean-codebase`, HEAD `dce5a23`, plus the existing dirty tree.
No stage, commit, push, branch, deployment or production migration.

## Corrections and ownership

- `admin_operations.py`: savepoint-safe concurrent creation, frozen-input
  equivalence, current actor/role checks, atomic progress/lease fencing and one
  heartbeat per task. `admin_operation_tasks.py` owns heartbeat lifecycle and
  explicit storage-usage dispatch. `admin_operation_views.py` permits shared
  calculation status to the report-capable users who see it on the page.
- `academic_evaluation.py`: retry preserves actual overrides only; stale
  publication rolls back, current counters survive final cleanup; override
  exclusion locks the academic scope before checking active calculation.
- `academic_enrollment.py`: each promotion's effects/history/cursor share one
  transaction and stale progress raises. `academic_copy.py`: committed outcome
  replay returns success. Historical intake, legacy import, report/evaluation/
  quiz exports, attendance and storage executors recheck fresh active actors.
- `legacy_user_import.py`: duplicate content remains idempotent across display
  filenames/upload keys and a losing duplicate artifact is cleaned up.
- `storage_jobs.py`: incomplete folder rename restores originals, preserving
  changed/late source files; reference-update failure attempts restoration.
  STORAGE_USAGE_REFRESH owns bounded provider work and timestamped snapshots.
  `views.py` uses snapshot GET and CSRF-protected queued refresh POST, validates
  frozen promotion IDs/scope and exposes exact owner-bound promotion progress,
  including the owner's archived-source redirect. Copy/export conflicts surface
  validation errors to the operator.
- `admin.py`: UserAdmin retains both LMS admin and Django permission gates.
- `adminOperationStatus.js`, `r2Manager.js`, status/dashboard templates and every
  status include: terminal error/details, bounded rows, one initial fetch,
  serialized polling, hidden/focus/teardown, cached usage refresh and timestamp.
  Arabic/English django catalogs include the new translated messages.
- `deploy/blue_green_deploy.sh`: build/recreate admin-worker and require its
  Celery node to answer as an admin-queue consumer before traffic switch.
  `requirements.txt`: pin already-installed Kombu to 5.4.2, compatible with the
  existing Celery/Redis/tzdata pins. No new package was introduced.
- Three whitespace-only corrections in models.py, progress_activity.py and
  quizForm.js make diff checking clean. The project map, checklist, completion
  report, current index and review documents now agree on this disposition.

## Verification

- 7 November follow-up review: AST parse passes for seven changed Python modules;
  focused Ruff passes for storage coordination, application uploads, R2
  references, storage jobs, gallery views and portal views. Ruff's focused
  changed-view check reports only the known pre-existing E741 at line 1967 (`l`
  in the academic-year list).
  `git diff --check`, Node syntax for the jobs monitor, and `msgfmt --check
  --check-format` for English and Arabic catalogs pass.
- 7 November isolated runtime follow-up: hardened, fresh PostgreSQL 18 and Redis
  ran without host ports or Docker volumes. `manage.py check` passed,
  `makemigrations --check --dry-run` reported no changes, and the fresh database
  migrated through `management_system.0106_broadcast_redelivery_lineage`. One
  pre-existing warning occurred in migration 0009 for a naive quiz datetime;
  migration completed successfully. PostgreSQL probes passed Arabic escaped
  JSON reference rewriting and updates to lesson links, viewing sessions,
  application documents, academic payment receipts, gallery keys and APK keys.
  The folder rewrite changed 9 references in 18 SQL statements; a 501-lesson
  boundary probe changed 1,002 lesson/session references in 20 SQL statements
  (71 ms on the disposable database). Advisory-lock probes confirmed concurrent
  sibling writes and parent-folder exclusion of child writes. Admin job search,
  status and notification-history queryset projections each executed one SQL
  statement for the synthetic row. These timings/counts are fixture evidence,
  not a production-scale benchmark.
- Focused Django HTTP checks passed: anonymous redirect, staff 403, admin page
  access, staff resend denial and GET method rejection, job search/filter,
  status-batch progress and malformed selection rejection, failed-delivery
  history filtering, and notification detail with bilingual saved content,
  provider failure, exact Telegram snapshot and retry/resend controls. Arabic
  remained the default despite an English Accept-Language header; an explicit
  English URL worked. A prefork Celery worker on the admin queue at concurrency
  1/prefetch 1 consumed the provider-free
  `refresh_notification_redeliveries` task and changed a synthetic ledger row
  from waiting to completed in PostgreSQL. No provider credentials or external
  network were available. Cloudflare R2/provider operations and browser checks
  were not repeated in this follow-up. The Django Test Client query wrapper did
  not capture request-thread statements; direct queryset capture supplied the
  one-statement projection counts above.

- Counterexamples now pass on real PostgreSQL and target Django 5.1.4: competing
  inserts, stale formula writes, stale/live canonical promotion, revoked actors,
  recovery status/override rules, conflicting inputs, Django grants, copy replay.
- Target-runtime HTTP/storage checks pass: changed and late source rollback,
  normal rename/reference rewrite, snapshot-only GET, real queued task dispatch,
  private sample filtering/prefix denial, CSRF, exact promotion redirect/card,
  archived owner-bound redirect and shared staff calculation polling.
- Linux prefork Celery/Redis kill/recover: 2,000 synthetic students, 20 offerings,
  42,000 results. Killed after 2,000 units; final progress/row count 42,000;
  ordinary statuses recomputed, one actual override preserved, completed
  duplicate delivery has no effect. Fixture records and unique container removed.
- Real 120-second heartbeat extends during a 42-second no-progress phase and
  denies duplicate takeover. Its temporary job/account are removed.
- Chromium: EN/AR at 390/1440, terminal details/one fetch/stop, serialized calls,
  hidden/focus/teardown; usage miss -> POST -> poll -> snapshot -> stop.
- Updated 48-group sweep passes. Four scratch probes were adjusted from their
  superseded idempotency/grant/provider expectations; originals retained.
- Query capture: progress/actor/token fence = one UPDATE; snapshot read = one
  SELECT without provider work. EXPLAIN inspected; small job table selects
  sequential scans. This is not a fresh 10,000-student benchmark.
- Local runtime image `lms-fix15-runtime` builds with the exact repository
  requirements via a scratch offline-wheel transport and passes pip check.
  Bash deployment syntax passes. No fleet deployment was attempted.
- Final target check passes, no migration drift; encoding audit passes 632
  files, 336 local links resolve, catalogs/integrity/lint pass, and diff check
  is clean. Terminal errors survive network failure; unexpected worker errors
  retain the frozen job language. Final check log: lms_fix15_final_checks.log.

Scripts/logs are under `C:\Users\George\AppData\Local\Temp\` with prefix
`lms_fix15_`; the report names each. They are focused disposable verification
artifacts, not application test modules. No replacement unit suite was added.

## Database and data safety

Disposable PostgreSQL 18.6: `lms-disposable-pg`, 127.0.0.1:55432,
`lms_remediation_20261105`, applied leaf 0103. Redis: `lms-validation-redis`,
56379; worker validation used isolated broker/cache DBs and unique queues.
No schema changes/migrations/data transformations were needed. Most fixtures
rolled back; committed race/worker/heartbeat fixtures were explicitly removed.
PostgreSQL sequences may advance. No production/provider mutation.

The 7 November storage and notification runtime follow-up used separate fresh
PostgreSQL/Redis containers with tmpfs only, no mounts or published ports, and
read-only, capability-dropped, resource-limited application/worker containers.
All migrations through 0106 applied to the fresh database. Only synthetic
validation rows were created; the database, broker and fixtures were destroyed
with the disposable containers. No real SQLite path, production database or
provider was accessed. The secret-free source copy remains at
`C:\Users\George\AppData\Local\Temp\lms-review-sandbox-0e54010f19c44eaab35083b6abf41597`:
its resolved path was verified inside Temp, but automatic approval review
rejected recursive removal. The copy contains no `.env`, `.compose.env` or
SQLite database.

The real SQLite file was previously deleted at explicit user instruction after
verified backup at
`C:\Users\George\AppData\Local\Temp\lms-sqlite-backup-remediation-20261105.sqlite3`,
md5 `1d2147563fc15fad19b4cf2f0d78e275`. This task did not access or recreate it.
Untracked 0102/0103 and unrelated dirty work remain preserved.

## Preserved policies and deferred work

Arabic default with explicit per-device English; session renewal at most daily;
trusted Cloudflare/direct ingress only; canonical academic/access rules;
promotion per student, intake per row, legacy CSV/copy all-or-nothing; private
storage/artifacts, bounded jobs and promoted-history immutability remain policy.
Do not reintroduce unit suites or add dependencies. Keep all 16 design references.

The [quiz/lesson/notification register](docs/pending/QUIZ_LESSON_NOTIFICATION_BUGS_2026-11-06.md)
(B01-B05/F01, including attendance count-versus-score and timing decisions) is
implemented in the current working tree. Native-client, provider, broader
browser/concurrency and performance evidence remains open as described above.
The separate [admin workspace plan review](docs/pending/ADMIN_WORKSPACE_PORT_PLAN_REVIEW.md)
is addressed by plan revision 1.3 as documentation only; runtime implementation
remains pending. Its prior findings are preserved as dated review evidence.

## Next safe step and limits

The in-app support chat and migration 0124 are in the current working tree,
applied only to a disposable PostgreSQL database and verified there; the
worktree remains unstaged. The next safe step is an admin-side walk of a
website-originated conversation on the real staging stack (real R2 bucket, real
VAPID keys, live Telegram bot) to confirm storage, push delivery and
cross-surface ordering with production-like configuration.

The quiz/lesson/notification fixes and migration 0107 are in the current working
tree, unapplied outside the disposable database; the worktree remains unstaged.
Before release, update/verify the separate native client, run browser/device and
provider checks, test concurrency/recovery and export/authorization parity, and
measure PostgreSQL plans at representative scale. Production rollout remains
separate: verify environment, secrets/ingress, backup/import reconciliation,
worker capacity and the migration plan before any authorized release.

## Edge gate redesign: two rules, token in the transform filter (2026-11-17)

The gate now runs as two rules instead of one dynamic WAF rule:

1. `http_request_transform` holds two rewrite rules, in this order:
   - `lms_media_gate_sentinel` (static): a host request whose path does not
     start with `/g/` is rewritten to the constant key
     `__lms_media_denied__/missing.ts`, which does not exist in the bucket.
   - `lms_media_gate_rewrite` (rotating): the filter carries the current and
     previous token plus the `*/Audio%20Segments/*.ts` /
     `*/Video%20Segments/*.ts` pattern, and rewrites the path to
     `substring(http.request.uri.path, 19)`.
2. `http_request_firewall_custom` holds one static deny rule
   (`lms_media_gate`): block when the path still starts with `/g/`, or is not a
   media segment, or starts with one of the private prefixes. It carries no
   token state and is published once.

Order matters: this zone applies the LAST matching rewrite rule, so the sentinel
must be evaluated first and the tokenized strip last. The reverse order strips
the gate path and then resolves it to the sentinel key, which refuses every
segment (measured live).

Measured live on 2026-11-17 with the production builders, after waiting for the
phase entrypoint to read back and a 12 second settle:

| configuration | current | previous | stale | raw key | root | private |
| --- | --- | --- | --- | --- | --- | --- |
| sentinel + strip + deny (production) | 200 | 200 | 403 | 403 | 403 | 403 |
| strip + deny | 200 | 200 | 403 | 200 | 403 | 403 |
| strip only | 200 | 200 | 404 | 200 | 404 | 404 |
| sentinel + strip only | 200 | 200 | 404 | 404 | 404 | 404 |

The second row is the decisive one: without the sentinel a plain bucket URL is
served with 200 and the token is decorative. Earlier contradictory readings came
from curling before the provider had applied the ruleset; every row in this
table was measured after the entrypoint read back with the expected refs.

Provider facts re-confirmed: a rewrite target must be a function call
(`concat("/__lms_media_denied__", "/missing.ts")`); a bare string literal is
rejected with `20089`, and so are `substring("literal", 0)` and
`lower("literal")`.

Code state: `media_gate` exposes `transform_expression`, `transform_rule`,
`sentinel_rule`, `transform_rules`, `static_waf_expression`, `static_waf_rule`,
`push_transform_rule`, `ensure_deny_rule`, `gate_rule_published`,
`deny_rule_published`, `repair_gate_from_committed_pair` and
`rule_matches_publication`. `push_waf_rule`, `fetch_rule_expression` and the
`CLOUDFLARE_WAF_RULESET_ID` / `CLOUDFLARE_WAF_RULE_ID` settings are removed;
publication goes through the phase entrypoint `PUT` and preserves sibling rules.

Bootstrap: `deploy/setup_edge_rules.py --apply-waf --apply-rewrite` publishes
the deny rule and the sentinel only, so a fresh zone denies every media request.
The first rotation publishes the tokenized strip with the committed pair.

Live zone state at this commit: the deny rule `lms_media_gate` is published, the
transform phase holds `lms_media_gate_sentinel` only, and `/`,
`/applications/1/x.png`, `/g/AAAAAAAAAAAAAAAA/...` and a raw segment URL all
return 403. The tokenized strip is not published yet because the local database
has no committed `MediaGateToken` row (migrations 0127-0130 are not applied
locally) and the delivery mode is still `worker`.

`load_tests/smoke/phase07_gate.py --contract-only` now also asserts the rule
order, the constant sentinel target, the 19 character offset and that the deny
rule holds no token state.

## Edge-only delivery, runtime proof and release gate (2026-11-18)

### One delivery path

Migration `0131_edge_only_delivery` drops `VerifiedSegmentRequest`,
`ViewingSession.segment_delivery_mode` and `MediaDeliverySettings` in that order.
With it, `media_delivery_mode.py`, both media-delivery templates, the selector
form/view/admin/nav entry, `media_segment`, `worker_receipt`, both routes, the
`/media/seg` route, the mode arguments in `create_viewing_session`,
`progress_activity`, `mobile_api` and the smokes, plus `CLOUD_WORKER`,
`WORKER_RECEIPT_SECRET`, `MEDIA_PRESIGNED_URL_SECONDS` and the root `worker.js`
are gone. `media_gate._edge_mode_enabled` is gone, so rotation and drift no
longer skip. `MEDIA_WORKER_HMAC_SECRET` stays: it still signs the viewing-session
token, despite the legacy name.

### Runtime (compose stack: PostgreSQL 18.6, Redis 7.4, gunicorn 23.0.0)

- Network `lms_network` and volume `lms_static_data` are external; both must be
  created before the first `up`.
- Full chain from an empty database: 149 migrations, 13.2 seconds, leaf 0131.
- **The web slots could not start at all**: `--keepalive` is not a gunicorn flag
  and gunicorn exited with `unrecognized arguments: --keepalive`. Both slots now
  pass `--keep-alive`. A blue/green deploy would have replaced a healthy slot
  with a crash loop and then failed its own health gate.
- Connections: 200-300 requests from 12-16 concurrent clients held the peak at
  16-17 backends (12 web threads plus Celery and Beat) against
  `max_connections=100`. Idle backends persist because `CONN_MAX_AGE=60`, so the
  pool is bounded by threads, not by request rate.
- Sessions: `cached_db` rewrote 1 row for 240-300 authenticated requests, so
  ordinary reads do not touch the session row.
- Static files: the image has no `collectstatic` step; `deploy/blue_green_deploy.sh`
  runs it (412 files locally). A bare `docker compose up` serves no CSS or JS.
- `.env` sets `GUNICORN_TIMEOUT=1800`, overriding the 60 second default: a stuck
  worker holds its connection for 30 minutes. Use 60 unless a route needs more.
- Compose warns about `$` sequences inside `.env` values; keep such secrets in
  `env_file` and out of the interpolated `environment:` block.
- `manage.py check --deploy` flags `SECURE_HSTS_SECONDS` and
  `SECURE_SSL_REDIRECT`; nginx performs the redirect and HSTS is still unset. The
  DEBUG and secure-cookie warnings come from the local `.env` only, because
  production writes `DJANGO_DEBUG=False` and the cookie settings follow DEBUG.

### Edge gate proof from the committed pair

Inside the compose network: rotation published the pair, `check_media_gate_drift`
through Celery returned `matched`, and the live checks returned 200 for the
current token, 200 for the previous token, 403 for a stale token, 403 for the raw
bucket key, 403 for root and 403 for a private prefix.

`media_delivery` used `cache` without importing it ever since the playlist cache
landed in `ead58bb`, so the cache was silently dead behind two `except Exception`
guards. The import is restored and the proof now asserts a cache hit with
identical rendered output.

### Phase 8 evidence on PostgreSQL

On the disposable database at leaf 0131 all four tools pass: `phase08_heartbeat`
(accepted range, exact replay acknowledgement, overlap credits only the new
second, stale and gap resync, server-time ceiling), `phase08_progress` (schema,
bounded acknowledgement, replay-only expired session), `phase08_attendance_cleanup`
(3 students grouped in 3 queries, bounded cleanup, max transaction 0.016s) and
`phase08_direct_uploads` (10 cases against the real bucket: size caps, owner
binding, validator rejection, idempotent finalize, expiry sweep).

### Next safe step

Apply `0127`-`0131` in the release window, run `collectstatic`, start the new
slot, then confirm `check_media_gate_drift` returns `matched` before switching
traffic.

## Playback-speed credit model (2026-11-21)

The flat 2x earn rate banked a surplus for a 1x viewer, and that surplus could
be spent on parts they never watched. The budget now accrues at the speed the
client reports, clamped to 1.00-2.00:

- `POST` progress payload gains `playback_rate`; `normalize_progress_heartbeat`
  clamps it to `[1, 2]`, defaults to 1, and folds `playback_rate_centi` into the
  replay digest.
- `ViewingSession.edge_credit_rate` stores the fastest speed the session has
  reported, so switching to 2x mid-lecture widens the allowance from then on.
- `edge_credit_budget_centiseconds(start, end, consumed, head_start, rate)`
  earns `rate x elapsed`; `LectureProgress.edge_slack_remaining_seconds` is the
  one-off head start, now 60 s, shared across sessions of the same part.
- One report accepts at most 120 s. A report arriving less than 2 s after the
  previous one returns `status=resync, reason=throttled` with its ranges intact
  and no write, so the client retries the same sequence.
- `management_system/static/js/alpine/components/progressTracker.js` sends the
  media element's `playbackRate`, rounded to two decimals, inside the queued
  payload.

Migration `0132_viewingsession_edge_credit_rate_and_more` adds
`edge_credit_rate` and changes the head-start default to 60. Applied to the
disposable database (leaf `0132`) and to the compose database.

What a student can now do: a 1x viewer can claim exactly the wall-clock time
they watched, with no accumulating surplus. A 2x viewer is exact. A forged
`playback_rate=2` still buys at most 2x, which is where the ceiling was before,
so integrity did not loosen.

Verification on PostgreSQL: `phase08_heartbeat` (11 checks, now including
"rate 1.00 credited 20 s for 20 s of server time", "a 2x report credits 30 s and
persists rate 2.00", and "a report inside two seconds is deferred, not lost"),
`phase08_progress` (budget at 1x = 1000/1500 and at 2x = 2000/1700), attendance
and direct uploads all pass. `check`, `makemigrations --check` and
`audit_text_encoding` are clean.

Cloudflare credential: the new zone token was proven against the live zone -
transform and firewall entrypoints read and written, `rotate_token` published a
fresh pair, `check_media_gate_drift` returned `matched`, and the live matrix
returned 200 for the current token, 200 for the previous one and 403 for a stale
token, the raw bucket key, root and a private prefix. `GET /zones/{id}` returns
`9109` because the token has no zone-read scope; the application never calls it,
only `deploy/setup_edge_rules.py` does when it resolves the zone by name.

Mobile needs no compatibility route: the app follows `manifest_url`, which now
carries `/g/<token>/...`. The removed `/media/seg` and worker-receipt endpoints
were server-side, not client-called.

Next: push `codex/lms-expansion-aligned` and deploy with the order recorded
above (migrate, collectstatic, switch, then confirm drift matched).
