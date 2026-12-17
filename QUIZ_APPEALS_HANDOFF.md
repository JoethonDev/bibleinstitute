# Quiz appeals - local handoff

17 December 2026 | feature/quiz-appeals | checkpoint based on b0ea51b

**Continue locally before deployment.** Read [the specification](QUIZ_APPEALS_SPECIFICATION.md)
and [the acceptance matrix](QUIZ_APPEALS_IMPLEMENTATION_PLAN.md#g-acceptance-matrix-planned-not-executed).
Use the existing branch. No merge or deployment has been performed.

## What is in the checkpoint

- Student submission, pending edit/withdrawal and history at /quizzes/appeals/.
  Admin review, filters, dashboard count and drawer at /dashboard/quiz-appeals/.
  Both paths use management_system/utils/quiz_access.py. Filing closes at the
  start of Cairo day D+11 for a global close on D. Withdrawal consumes the appeal.
- One appeal per student and quiz. Independent manual grants remain repeatable.
  Approval and manual grants update QuizStudentOpening. The latest grant sets
  the new-start window. A live snapshot owns its persisted deadline.
- quiz_attempts.py records new starts even when cleanup later drops an empty
  snapshot. The review drawer and filing checks use shared evidence from
  history, grades, live snapshots and answers linked to a quiz through a question.
- Reporting, answer visibility, notification routing, push, Telegram and
  reminder changes are included. Verify these paths end to end.
- 0146_quiz_appeals follows 0145_login_rate_window. It creates QuizAppeal
  and QuizAttemptHistory, adds notification relationships, updates constraints
  and choices, and adds indexes. No data migration or database access here.

## Resume in this order

1. Rehearse 0146 below. Then use a verified disposable copy of representative
   PostgreSQL data at 0145. Record counts, foreign keys and sequences before
   and after. Preserve the original SQLite file and existing Docker volumes.
   Add a separate forward backfill for distinct proven student/quiz pairs
   before enabling appeals. Include retained grades, snapshots and submissions.
   Inspect orphan answers and any retained logs. Leave unsupported timestamps
   and sources null. Resolve the rollout policy for previously deleted blank
   starts with the owner. A current opening cannot prove a historical source.
2. Run plan section G with two database connections. Race duplicate filing,
   edit/withdraw vs approval, and start vs replacement. Check stale versions,
   enrollment changes, unpublished quizzes, deadline persistence, empty cleanup,
   protected deletion, normal grading and answer secrecy on web and mobile.
3. Exercise both student shells, admin drawer and history in Arabic and English.
   Check cross-student IDs, staff/moderator denial, invalid forms and deep links.
   Extract and translate new strings, then compile and inspect .po and .mo
   changes. No catalogs were updated here. Use a development image with GNU
   gettext for makemessages and compilemessages.
4. Verify admin recipients, student decisions, email, inbox, push and Telegram
   with isolated destinations. Exercise retries, worker downtime and grant
   replacement. Check that obsolete reminders never go out.
5. Measure SQL count and EXPLAIN (ANALYZE, BUFFERS) on disposable data at
   10,000 students. Review uses 25 rows/page with correlated EXISTS and one
   opening lookup per nonempty page. Check submission joins and the student
   selector's 2,000-row cap. No timings or query plans measured yet.
6. Keep additive schema and real appeal records on application rollback.
   Do not reverse 0146 on populated environments. Review before opening a PR
   against codex/lms-expansion-aligned.

## Disposable smoke check from repository root (Bash or Git Bash)

Use a clean checkout without real .env files or provider keys. These containers
use a unique network and no existing volumes. Stop on the first error. Run the
cleanup commands when finished. This empty database checks schema only.

```bash
set -e
run="appeals-$(date +%s)"
docker build -t "$run" .
docker network create "$run"
docker run -d --name "$run-db" --network "$run" --network-alias postgres \
  -e POSTGRES_DB=lms_database -e POSTGRES_USER=lms_user \
  -e POSTGRES_PASSWORD=local-only postgres:18
docker run -d --name "$run-cache" --network "$run" --network-alias redis redis:7.4-alpine
docker exec "$run-db" sh -c 'until pg_isready -h 127.0.0.1 -U lms_user -d lms_database; do sleep 1; done'
appeal_manage() {
  docker run --rm --network "$run" -e POSTGRES_HOST=postgres \
    -e POSTGRES_PASSWORD=local-only -e DJANGO_DEBUG=true \
    -e DJANGO_SECRET_KEY=disposable-only -e DJANGO_ALLOWED_HOSTS=localhost,127.0.0.1 \
    "$run" python manage.py "$@"
}
appeal_manage check
appeal_manage makemigrations --check --dry-run
appeal_manage audit_text_encoding
appeal_manage migrate management_system 0145 --noinput
appeal_manage migrate --plan
appeal_manage migrate --noinput
appeal_manage showmigrations management_system
```

Cleanup in the same shell after inspection.

```bash
docker rm -fv "$run-db" "$run-cache"
docker network rm "$run"
docker image rm "$run"
```

## Verification here

Python compileall on management_system, node --check on static/pwa/push.js
and git diff --cached --check passed. Host manage.py check could not import
Django. Docker was unavailable. PostgreSQL, browser, provider, worker,
translation compilation and Django runtime checks remain unverified.

## Files in this checkpoint

```text
QUIZ_APPEALS_HANDOFF.md
IMPLEMENTATION_MEMORY.md
QUIZ_APPEALS_IMPLEMENTATION_PLAN.md
QUIZ_APPEALS_SPECIFICATION.md
management_system/admin_navigation.py
management_system/forms.py
management_system/migrations/0146_quiz_appeals.py
management_system/mobile_push.py
management_system/models.py
management_system/notification_redelivery.py
management_system/notification_views.py
management_system/pwa_views.py
management_system/quiz_attempts.py
management_system/quiz_reminders.py
management_system/static/pwa/push.js
management_system/student_experience/navigation.py
management_system/student_experience/quizzes.py
management_system/student_experience/render.py
management_system/student_notifications.py
management_system/telegram/navigation.py
management_system/telegram/notifications.py
management_system/templates/admin_quiz_appeals.html
management_system/templates/base.html
management_system/templates/display_quiz.html
management_system/templates/notifications.html
management_system/templates/partials/admin_quiz_appeals_content.html
management_system/templates/partials/drawer/quiz_appeal.html
management_system/templates/partials/notification_history_items.html
management_system/templates/partials/notification_panel.html
management_system/templates/partials/quiz_appeal_pagination.html
management_system/templates/partials/submission_detail_content.html
management_system/templates/partials/today_content.html
management_system/templates/partials/web_push_toggle.html
management_system/templates/pwa/service_worker.js
management_system/templates/quiz_appeals.html
management_system/templates/quizzes.html
management_system/templates/student_next/base.html
management_system/templates/student_next/partials/notification_history_items.html
management_system/templates/student_next/partials/notification_panel.html
management_system/templates/student_next/quiz.html
management_system/templates/student_next/quizzes.html
management_system/urls.py
management_system/utils/csv_export.py
management_system/utils/helpers.py
management_system/utils/quiz_access.py
management_system/utils/student_data.py
management_system/views.py
management_system/web_push.py
project_memory.md
```
