# Quiz Appeals - implementation and validation plan

Status: documentation only; no runtime implementation yet.
Canonical [functional specification](QUIZ_APPEALS_SPECIFICATION.md).
Parent: codex/lms-expansion-aligned, 3cebbc95d0b86e7cb09478379ba57273eb105a2d.
Read [AGENTS.md](AGENTS.md), [CODING_GUIDE.md](CODING_GUIDE.md),
[project_memory.md](project_memory.md) and [IMPLEMENTATION_MEMORY.md](IMPLEMENTATION_MEMORY.md)
before implementation. Follow existing single-app architecture; do not split
views or introduce service layers. The plan names existing owners observed at
the parent revision, not new directories.

## A. Source findings and decisions

| Existing owner | Observed behavior / implication |
| --- | --- |
| [models.py](management_system/models.py) | QuizStudentOpening unique (quiz, student), mutable opening_date/closing_date, grantor; QuizAnswerSnapshot unique (quiz, user), deadline_at; Grade unique (user, quiz). Use these existing models and add only missing persistent facts. |
| [utils/quiz_access.py](management_system/utils/quiz_access.py) | quiz_window and quiz_status_from prefer an individual row over global schedule. grant_quiz_openings creates or bulk-updates rows under quiz row lock; preserve this precedence and reuse grant. answers_releasable currently releases an unsolved key when policy permits; tighten never-started case. |
| [views.py](management_system/views.py) | quiz_exceptional_opening uses can_manage_academic_setup, QuizExceptionalOpeningForm, grant_quiz_openings and schedule_quiz_opening_events. Do not add appeal restriction to it; use the shared operation for an approval instead of invoking an HTTP view. quiz_start, take_exam, quiz_snapshot, quiz_detail, submission_dashboard and deletion callers need review. |
| [quiz_attempts.py](management_system/quiz_attempts.py) | start_quiz_attempt persists deadline_at and supports duration_minutes=0. submit_answers/save_snapshot currently check the latest quiz_window again. reconcile_snapshots discards blank attempts and deletes snapshots; never-started cannot be inferred solely from Grade/live snapshot. |
| [utils/helpers.py](management_system/utils/helpers.py) | get_student_quiz_status and get_student_quiz_status_map share status computation; batched maps avoid N+1. is_quiz_in_user_window is existing domain authorization; preserve. |
| [utils/student_data.py](management_system/utils/student_data.py) | student_quiz_data, course quiz rows, API status, notifications payload, home data consume preloaded opening and snapshot facts; audit all. |
| [student_experience/quizzes.py](management_system/student_experience/quizzes.py) | quiz_home_summary and build_quiz_index_context already read individual openings and snapshot status. Extend these, not a duplicate summary. |
| [mobile_api.py](management_system/mobile_api.py) | quiz_detail, quiz_start, quiz_status, quiz_submit, quiz_snapshot_save rely on shared data/attempt logic; no independent appeal client app requested, but access, deadlines, secrecy must be consistent. |
| [student_notifications.py](management_system/student_notifications.py) | schedule_quiz_opening_events has window-qualified event identities, cancels stale future events, fans out eligible students. Reuse targeted primitives for approval; do not re-fanout the entire cohort for one approval. |
| [quiz_reminders.py](management_system/quiz_reminders.py) | Honors current individual opening already. _reminder_key and sent map currently key by student/quiz/offset without window identity. _next_due_index selects earliest due unsent; extend to avoid obsolete reminders, use window-specific identity and preserve normal configured offsets. |
| [utils/decorators.py](management_system/utils/decorators.py) | Existing capability model; use academic setup override permission plus existing object scope. |
| [urls.py](management_system/urls.py) | Existing quiz and management routes; add named routes with offering association and authenticated redirection. |

## B. Data contract and migration

1. New QuizAppeal model in existing models.py:
   quiz (PROTECT), student, reason (max 1000), enum status (PENDING, APPROVED,
   DECLINED, WITHDRAWN), quiz_closed_at snapshot, created_at, updated_at,
   reviewed_by, reviewed_at, review_note, withdrawn_at, approved_opening_at or
   reviewed_at, approved_closing_at (immutable original approval facts).
   Do not use approved_closing_at as the current access deadline. Enforce one
   appeal per student/quiz, review and withdrawal field consistency, valid
   approved interval and no approved timestamps on other states. Follow
   existing student retention/deletion rules, without deleting quiz history.
   Index scoped pending queue/status-created_at; avoid duplicate indexes.
   Store a version or compare original updated_at precisely for stale reviews.
2. Existing QuizStudentOpening remains the single live grant. Do NOT add a
   second grant table or unique appeal-to-opening authorization. Keep repeated
   manual upserts unrestricted by appeals. Reuse opening and closing timestamps
   (or a monotonically updated generation if needed for delivery identity);
   audit collisions on identical windows and keep replays idempotent.
3. Add durable first-start evidence for (quiz, student) because snapshots are
   deleted at reconciliation/submission. Prefer a small unique durable record
   in existing models.py (for example QuizAttemptHistory with first_started_at
   and last/actual attempt source facts where required) over keeping old
   mutable answer snapshots forever. Persist in same transaction as new
   attempts; does not change normal attempt or retry rules. Record normal vs
   exceptional source from the effective window at start. Preserve this fact
   when an empty snapshot is discarded or a grade is deleted/corrected.
   Keep the live snapshot deadline_at; attach actual start provenance (e.g.
   source mode and opening timestamps) to the snapshot and transfer it into
   durable completed attempt/Grade metadata. Report exceptional origin even
   after later grant replacement. No guessed attribution of historical grades.
   If existing retained tracking facts prove the start, reuse instead of a
   redundant ledger. This is required only where the current model cannot
   represent never-started and immutable attempt provenance.
4. Add additive forward migrations; do not rewrite shared migrations.
   Backfill provable starts from existing Grade, Submission and live snapshot
   evidence, inspecting any durable existing logs. Never infer a missing
   timestamp or exceptional source from the latest opening. Represent unknown
   historical timestamps/provenance explicitly. Deleted blank historical
   snapshots may be unrecoverable; flag this migration gap for review before
   enabling appeals, require an explicit rollout policy if exact historical
   guarantees cannot be met. No synthetic starts and no silent claim that
   historical absence proves never-started. No production migrations.
5. Extend existing notification types/navigation/check constraints and
   recipient rules as necessary. StudentNotification uses a User FK and
   academic event-specific constraints; verify whether authorized admin inbox,
   web subscriptions and Telegram deliveries already accept admin users.
   Extend existing durable ledger and authenticated admin notification UI
   where needed instead of a parallel service; don't fake student roles.
   Keep existing normal notification grouping, retries and withdrawal behavior.

## C. Business operations and locking

Place reusable rules in existing utils/quiz_access.py or the existing owning
module, endpoints in existing views.py/student_experience_views.py as fits
current routing, form validation in forms.py. No new service hierarchy.

- Canonical eligible/reason code predicate checks published, active writable
  scope, global closed, Cairo exclusive midnight deadline, durable never-start
  and no appeal. Use existing batch/read scopes for list; GET validation is
  advisory, repeat on POST. Pending review validation omits original time
  cutoff and checks current eligibility. An existing active individual
  opening does not prevent approval. Both direct links and history preserve
  authorized ownership.
- Create atomic under canonical Quiz schedule lock and per-student pair
  serialization. Current attempted facts must be read after acquiring lock.
  Unique constraint catches double submit, return existing record not 500.
  Revalidate permissions immediately before transition. Use fixed lock order
  (quiz schedule -> student/appeal pair -> live snapshot/opening as needed),
  compatible with current PostgreSQL FOR SHARE start/save/submit and FOR UPDATE
  schedule/grant/reconcile operations. Review should take quiz write lock
  first, never lock appeal then wait for quiz; avoid FOR SHARE -> FOR UPDATE
  upgrades holding conflicting locks. Verify enrollment mutation boundary,
  duplicate start and save/manual/reconcile races on PostgreSQL, not SQLite.
- Edit/withdraw under lock, require owner and PENDING; edit checks trimmed
  length, preserves created_at. Terminal withdrawal updates status/withdrawn_at.
  Admin approval/rejection locks row, checks stale version, verifies current
  scope; first valid transition wins. Stale form yields localized conflict and
  refresh/review. No repeated notifications.
- Approve atomically call existing grant_quiz_openings with one authorized
  student and current approval timestamps. Override existing row whether
  active or expired. Save immutable appeal review fields; no global quiz
  changes. A failed grant cannot leave APPROVED. Durable notification event
  identity written with transition; schedule external dispatch after commit.
  Never roll back approved access due to provider failure.
- Existing manual quiz_exceptional_opening continues independently; no
  check for an appeal or appeal state, no count limit. Do not add appeal's
  1-168h constraint or never-started policy to manual opens. New grant replaces
  previous window, including overlapping active windows. Honor pre-existing
  manual form and eligible student/grade rules.
- Amend status/attempt logic to resolve a live snapshot before mutable-window
  checks for an existing attempt. Preserve account/enrollment/publication
  checks, no late payload acceptance. Existing attempt's persisted deadline
  remains authoritative even if a new opening shifts schedule. For new start
  resolve latest override once, use duration including zero case, persist
  snapshot source/deadline and durable first-start evidence atomically.
  A grade remains unique; no additional attempt permitted solely due to an
  appeal/grant. Existing allowed restart behavior after blank expiration is
  not broadened or reduced by appeal eligibility. Reconcile saved answers
  idempotently; preserve blank no-grade behavior, but retain started fact.
- Keep correct-answer review guard centralized and update all callers,
  including web JSON/templates, mobile DTO and question serializer. Inspect
  legacy question payloads for correct answers in nested config. Never-started
  students cannot see key even if unsolved release is enabled. Submitted
  students maintain existing review behavior.

## D. UI, routing and reports

- Student route named student-quiz-appeals, suggested /quizzes/appeals/ with
  ?quiz=ID and ?appeal=ID. Dedicated named POST routes for submit, edit,
  withdraw; GET cannot mutate. Use request.user; validate object ownership
  and offering associations. Preserve login next URL with query params.
- One responsive page: New Appeal + My Appeals. Prefill only eligible requested
  quiz; invalid direct link explains reason or current status. Empty state.
  Input label, 1000 character limit, bound validation errors, submission
  confirmation, pending edit/withdraw confirmation, history. Display appeal
  decision separately from current access state if admin independently regrants.
- Extend existing student quizzes templates (quizzes.html and
  student_next/quizzes.html), home summary, detail and start warnings. Use
  existing partials/HTMX/Alpine/JS and both shells; update mobile access data
  where necessary without launching a new mobile UI. Normal access and
  exceptional are counted once. Show current dates, not stale appeal dates.
- Add admin dashboard pending count, review table with scope/status/quiz/level/
  student filters, database pagination and oldest-first order; reuse existing
  workspace tables and review modal/drawer. No bulk action. Show current
  opening and original approval facts separately, changed reason, invalidity
  warning, duration presets and custom bounds. Include optional decline note.
- Extend existing academic reports, submission detail and exports as needed
  to identify actual exceptional attempts. Do not recalculate old scores or
  historical promotions. Hard-delete paths including bulk deletion must
  handle protected quiz FK gracefully, with translated message.
- Add all strings in locale/ar/LC_MESSAGES/django.po and
  locale/en/LC_MESSAGES/django.po; compile messages and verify translated
  content, Arabic default/RTL, English LTR, mobile layout and keyboard actions.
  Arabic title: طلبات الاعتذار عن الاختبارات.

## E. Notification integration

Existing StudentNotification, TelegramNotificationDelivery, Web Push ledger,
notification_views.py, utils/student_data.py, notification_history.py,
notification_redelivery.py, web_push.py/web_push_tasks.py,
telegram/notifications.py and existing task paths own delivery. Inspect
recipient predicates, role scopes, action serialization/link safety,
channel-level preferences and provider response state. No new workers.

- Add authenticated quiz-specific appeal action to existing announcements;
  inspect action_label/action_url and navigation type and add support for
  secondary action where needed. Preserve existing start action and mobile
  notification contract; pushes may link to quiz page where both buttons
  are visible. Do not expose quiz contents in link by authorization alone.
- Submit event: one per recipient (authorized active admin), name/level/quiz,
  generic lock-screen content where possible, no appeal reason. In-app admin
  notification available on dashboard; admin Telegram and Web Push respect
  existing linked account/subscription and preferences. Do not notify
  students about their own submission.
- Approve: one transactional decision notice with original grant duration,
  localized current start link, no duplicate generic opening announcement.
  If later override supersedes it, resolve link using current access; do
  not rewrite historical decision. Decline: one notice plus optional note,
  view appeal. No edit/withdraw/expired notices. Decision notices independent
  of quiz reminder toggle; respect channel-specific settings.
- Use durable idempotency identities by appeal/event/recipient, plus existing
  channel delivery deduplication. Ensure approval event and grant are durable
  before external dispatch; provider failure handled by existing retry/
  redelivery policy. Group identity and original audience remain consistent.
- Extend existing 5-minute reminder scan. Current code loads QuizSettings
  offsets (configured normal reminders, default may differ from 24/1);
  preserve configured normal behavior. For appeal-granted exceptional window
  use approved offsets 24 and 1, skip if due time <= opening (approval itself
  conveys initial information). Subsequent unrelated manual grants retain
  configured existing reminder rules, but use fresh window identity.
  Use effective opening/closing and generation in dedup and sent tracking;
  old quiz:student:offset key must not suppress later window. Transition
  existing keys carefully without duplicating already delivered reminders for
  the same current window (use recorded effective timestamps). Candidate
  horizon covers both configured offsets and approved exceptional offsets.
  Cancel stale queued reminder/opening deliveries when window superseded;
  recheck effective window and recipient at provider boundaries. If worker
  downtime crosses multiple offsets, emit at most latest applicable due notice,
  never obsolete 24h or expired notifications. Preserve user, quiz and global
  reminder enablement, active-snapshot/submitted exclusions and bounded batches.
  Grant-specific reminders should never modify the existing grade/attempt rules.

## F. Performance, security and data preservation

Target existing 10,000 student scale; one student appeal creation/review should
not re-fanout all students. Bounded SQL filtered/paginated admin list and
counts; avoid per-row eligibility, FK or grade queries by annotating/Exists
and select_related. Student eligibility in assigned quiz scope, close-date
range, Exists for started/appeal. Recipient selection and delivery batch with
existing job conventions. For large tables record query count and PostgreSQL
EXPLAIN on representative fixtures, not production. Existing reminder batch/
time limits stay enforced. No tenant-wide scans on notification links.

No client-supplied identity, deadline or scope trust. CSRF, POST, scoped
permission checks and HTML escaping. Do not expose appeal reason in admin
external notifications/log. Ensure stale notification requests do not imply
access. Validate all duration inputs including booleans/nonintegers/out-of-range.
No destructive reset, no new dependency, no production DB changes. Verify
actual migration heads and use disposable PostgreSQL/Docker. Real SQLite source
is never destroyed or replaced.

## G. Acceptance matrix (planned, not executed)

Use existing focused ORM/audit/http/browser smoke verification and disposable
integration checks, not a new unit-test suite or application test_*.py files
unless explicitly authorized under repository verification policy.

| Scenario | Required result |
| --- | --- |
| Before global close / future quiz | Invalid appeal; valid Start quiz if already open |
| Closed at local date D | Eligible from close until midnight after D+10; exact exclusive boundary and DST/Cairo cases |
| Global close changed/reopened | New eligible period based on latest actual global close for new applicants only; pending original snapshot unchanged |
| Grade, submission, live or expired blank start | Cannot appeal; durable start fact remains even after cleanup or grade deletion |
| Never started (only instructions) | Eligible if other rules pass; correct answer not exposed |
| Duplicate submit in two tabs | One appeal, one admin event; existing request shown |
| Pending older than 10 days | Review/edit/withdraw allowed; approval revalidates current conditions |
| Withdrawal and resubmission | Terminal withdrawn; no second appeal |
| Student edits during admin review | Stale review conflicts; refreshed latest reason visible |
| Concurrent approval/decline or withdrawal | First terminal transition wins, no duplicate opening or notification |
| Manual grant with no/declined/withdrawn/approved appeal | Works exactly like existing independent grant |
| Existing active opening replaced by appeal approval | Single updated QuizStudentOpening; old window is no longer current |
| Manual grant after approval or expiry, repeated again | Unlimited independent eligible grants, one appeal; latest row wins, historical approval unchanged |
| Exceptional vs global window | Individual row wins, including future/expired override; other students unchanged |
| Already-running attempt during replacement | Persisted deadline unchanged; current authorization still enforced |
| New attempt after replacement | Uses latest effective window/duration, zero duration uses close |
| Insufficient time | Warn, permit start; timer clamped |
| Network loss, late save, manual/auto submit collision | Saved authorized answers finalized once, late answers rejected, no synthetic grade for blank |
| Quiz unpublished, enrollment lost, account disabled | No new/resumed input; clock continues; saved answer recovery follows existing policy |
| Approval/decline notification with provider failure | Decision committed; inbox/delivery retry state truthful |
| Pending admin notification | All and only authorized active reviewers, no student reason |
| Old reminder already sent in previous window | New window can receive its own due reminder; obsolete prior delivery canceled |
| 1/6/24/48/168 hour approval and worker delay | Approval only / 1h / 1h / 24h+1h / 24h+1h respectively, actual remaining time and prefs checked |
| Arabic/English + direct/HTMX + legacy/new shell | Correct messages, statuses, links, responsive and RTL |
| Grade and reports | Identical scoring, exactly one grade, stable actual exceptional source |
| Unauthorized IDs, staff/moderator/student review, XSS/CSRF | Denied/escaped; no leak or mutation |
| Hard delete with appeal history | No loss; translated protected-object message |
| Normal quiz users without appeals | Unchanged except approved never-started answer secrecy |

## H. Delivery order and verification

1. Inspect all owning functions, current migration heads and caller map.
   Verify database/backup and exact historical start facts. Confirm unresolved
   historical gap treatment before launch. Record actual baseline behavior.
2. Add schema/constraints/backfills; validate migration rehearsal on isolated
   PostgreSQL, preserve counts/FKs/unique grades and snapshots.
3. Add transactional appeal operations and existing grant integration; verify
   concurrent writes/lock order, enrollment/object authorization and stale UI.
4. Extend shared runtime, durable starts, provenance and answer release.
   Verify web/mobile APIs, deadline persistence, grading and normal flow.
5. Add student/admin UI, routes, report and delete handling; browser smoke
   both shells/RTL; meaningful scope/pagination/query checks.
6. Extend existing notification event types, actions and reminder identity;
   verify actual admin recipient delivery, restart/retry and old-window
   supersession with isolated providers. Do not label mock delivery as live.
7. Compile translations and run appropriate repository checks in matching
   Docker environment (service names/compose target confirmed from repo):
   python manage.py check
   python manage.py makemigrations --check --dry-run
   python manage.py audit_text_encoding
   python manage.py compilemessages
   Run focused ORM/HTTP/browser/worker/migration checks and record commands
   and results, migration counts, constraints and performance evidence.
8. Review narrow git diff, update actual project map and compact handoff
   once ownership/runtime changes, preserve original data on rollback.
   Additive fields/tables remain on code rollback; never reverse away real
   appeals merely to roll back app. Open implementation PR against
   codex/lms-expansion-aligned only when requested and verification gates
   are satisfied.

This feature branch contains the specification and plan only. No runtime
implementation, database schema, migrations, translations, test execution,
or deployment is claimed. Critical open implementation evidence: historical
discarded attempts, actual admin inbox/channel eligibility, persisted deadline
behavior under mutable openings, and PostgreSQL concurrency.
