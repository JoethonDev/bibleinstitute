# Quiz Appeals - approved functional specification

Project: Bible Institute LMS. Status: approved design / implementation pending.
Base: codex/lms-expansion-aligned (3cebbc95d0b86e7cb09478379ba57273eb105a2d).
This is the consolidated policy from rounds 1-6 and George's final clarification.
The final clarification supersedes any earlier recommendation that exceptional
access is granted only once, cannot be replaced, or loses priority to the
global opening. See [implementation plan](QUIZ_APPEALS_IMPLEMENTATION_PLAN.md).

## 1. Core distinction and source of truth

- One appeal per student per quiz, lifetime, including declined and withdrawn
  appeals. This constraint applies ONLY to the appeal request.
- An appeal is an administrative decision record, NOT an access authorization
  record. Approval is final; no re-approval/reversal or extension of that
  decision. The student's access remains governed by existing exceptional
  opening functionality.
- The existing `QuizStudentOpening` model is the sole per-student schedule
  override. It already has one row per quiz/student. The existing
  `grant_quiz_openings` operation creates or updates that row.
- Authorized administrators may grant exceptional openings repeatedly, without
  a new appeal, irrespective of whether an appeal exists, was approved,
  declined, withdrawn or has expired. Do not impose appeal-specific time,
  attempt-history or count restrictions on the existing manual grant path;
  existing write authorization/grade/enrollment restrictions remain intact.
- A grant replaces the current individual opening and closing timestamps,
  including when a previous exceptional opening is currently active. Do NOT
  add its duration to the old closing date, stack independent allowances, or
  keep the old window active. It may lengthen or shorten the window.
- Approval calls this same grant operation for the requesting student, with
  opening = approval timestamp and closing = approval timestamp + selected
  duration. If a previous individual opening exists, replace it atomically.
- An individual override takes precedence over the global quiz schedule
  according to existing `quiz_window` semantics. An existing scheduled,
  active or expired override must not silently fall back to the global window.
  Do not change the global quiz dates for other students.
- A started attempt keeps its persisted server-owned deadline even after
  subsequent opening replacement. A new permitted attempt uses the latest
  effective window; follow existing normal attempt and grade constraints.
  Multiple openings do not mean multiple grades or guaranteed retakes.
- Preserve the original appeal approval window as historical facts. Current
  availability and reminder timing come from the current QuizStudentOpening,
  not the historical appeal fields. No duplicate access table/engine.

Example: a student's 24-hour appeal is approved Monday 10:00; the opening
expires Tuesday 10:00. An admin manually opens it again Monday 16:00 for six
hours. The new effective window is Monday 16:00-22:00; Tuesday 10:00 is no
longer the effective deadline for new attempts. The one appeal stays approved
with its original decision facts. Another independent grant is allowed later.
An attempt already started keeps its originally persisted deadline.

## 2. Eligibility and links

New appeals require all of the following:

1. Authenticated active student with current writable enrollment/access to the
   published quiz's offering (including valid targeted enrollment).
2. Global quiz is actually closed. A future quiz or globally open quiz cannot
   be appealed. The latest actual global closing date controls the window,
   not the student's exceptional deadline or notification time.
3. Submit after closing through the end of the tenth following calendar day
   in Africa/Cairo. Closing day remainder is eligible. For example, close on
   7 December at 22:00 -> deadline 18 December 00:00 Cairo, exclusive.
   Compute from local date and timezone-aware midnight, not 240 hours.
4. Student has never STARTED any attempt (normal or exceptional), not merely
   never submitted. Reading instructions is not starting. A blank/abandoned
   attempt counts as started for appeal eligibility. Prior Grade, Submission
   or durable start fact prevents an appeal.
5. No appeal for that student/quiz in any state.

The individual opening is separate from the global-close appeal eligibility
rule. An active individual window does not itself consume an appeal. Show the
student the available normal action (Start quiz) first when an individual
opening is active. A valid pending appeal may still be approved if a manual
individual grant exists (approval replaces that grant). Do not use a later
manual opening to move the 10-day appeal cutoff.

Generic authenticated appeal page lists only eligible quizzes. A notification
deep link selects the specified quiz; preserve query selection through login.
Do not substitute another quiz when the supplied quiz is invalid. For a
known, owned quiz show a reason-specific message (not closed, too old, already
started, existing request). Out-of-scope quiz/appeal must be denied without
leaking content. If an existing request exists, show its status rather than
a new form even after the submission cutoff. A global reschedule permits a
fresh eligibility window only for students with no previous appeal.

## 3. Student workflow and state

Add one integrated Quiz Appeals page with New Appeal and My Appeals tabs.
Use existing student UI/navigation, mobile-responsive and RTL/LTR patterns;
support both current student shell modes. Form: eligible quiz plus required
trimmed plain text reason, maximum 1000 characters, no attachments. Student
identity, level, timestamps and offering are server-derived.

States: PENDING, APPROVED, DECLINED, WITHDRAWN. Available, In progress,
Completed, Expired and Temporarily unavailable are derived access/attempt
states, not persisted appeal decisions. Display the decision separately from
current individual availability (including a later manual opening). A
declined/withdrawn appeal may coexist with an independently granted opening.

Student may edit the reason or withdraw only while PENDING, even after the
original submission deadline. Editing keeps original creation timestamp and
queue order; store update/version information. Withdrawal is terminal and
consumes the single appeal. Confirm irreversible withdrawal. No extra
notification on edit/withdraw; history and pending counter update immediately.
No new request after withdrawal. No pending auto-expiration. After review
show status, review timestamp, optional note and current access action when
available. Show success on screen and history, not separate submit receipt.

Integrate with the existing quiz list and home quiz summary; count one quiz
once. Show eligible Submit appeal action for missed quizzes and current
individual access deadline/Start quiz when available. Do not add a separate
student home widget. An approved historical appeal does not promise current
access if overwritten, unpublished, ineligible or expired.

## 4. Administrator workflow

Existing admin dashboard displays pending count and a dedicated Quiz Appeals
section with SQL pagination, filters by quiz, academic level, student and
status. Pending oldest first (created_at, pk); no automatic expiry. Review
one request at a time; show student, level, quiz, original closed timestamp,
submitted/updated timestamp, latest reason, attempt facts and warnings.

Only active authorized administrators may review requests in their existing
academic scope. Staff/moderator/student must not acquire academic override
rights. Use existing capability, object-scope and authentication checks.

- Approve: revalidate active student, writable and published quiz eligibility,
  global quiz currently closed, never started and still pending. Do NOT
  reapply the 10-day create cutoff to a valid pending appeal. Default 24h,
  presets 1h/6h/24h/48h, custom integer hours 1-168 inclusive. Approval starts
  now. Replace the existing individual opening using the normal grant path.
- Decline: any authorized pending request, optional plain-text note. Include
  rejection note in student's notification if provided.
- If quiz globally reopened, block approval until globally closed; preserve
  pending. If student becomes invalid while pending, show warning and permit
  decline, not approval. Keep original closing-date snapshot.
- Decisions irreversible; no bulk review; do not delete appeal history.
  This restriction is NOT a restriction on the existing independent admin
  exceptional opening operation.
- Serialize submission, edit, withdrawal, approval/rejection and attempt
  start using consistent database lock ordering. Stale review after a student
  edit is rejected until refreshed. The first successful terminal transition
  wins; no duplicate notices.

## 5. Quiz runtime and academic rules

Preserve existing question content, duration and grading. Use the current
QuizStudentOpening override for new attempts even when global access is open;
normal access remains unchanged for students with no override. Use latest
quiz duration before starting. Persist effective deadline at start:
min(start timestamp + duration, current effective closing); duration 0 means
window close only, as in existing runtime. Do not dynamically extend, shorten
or reset an already-started attempt's deadline when individual/global window
or quiz duration changes. Current account/enrollment/publication permissions
remain independently authoritative; unpublish/ineligibility stops access
without pausing or extending deadline. Republish/restore can allow resume
before persisted deadline subject to existing rules.

Warn before start if remaining time is less than quiz duration and still
allow start. At deadline reject late answers server-side and finalize saved
answers through existing reconciliation/grading. Browser timer is advisory.
Preserve existing no-real-answer grading policy: no invented zero grade or
blank submission; retain proof that the student started. Existing normal
quiz behaviour and allowed retry rules remain unchanged. Track exceptional
attempt source for admin results/reports based on actual attempt start, not
whether an appeal was or is approved. Same scoring, maximum score and
academic reporting; no grade deduction. A normal submission cannot be relabeled
exceptional because an opening is granted later.

Never expose correct-answer review to students who have never started the
quiz, even when global quiz closes and the unsolved-answer setting is enabled.
Preserve existing result visibility for other students, subject to existing
review/answer-secrecy rules. Review any past answer exposure as a limitation
of reusing the same questions; do not retroactively conceal grades/results.
Enforce access and answer secrecy in both web shells, mobile API, list/detail,
start, question data, autosave, resume and submit routes.

## 6. Notifications and reminders

Reuse existing Telegram / Web Push / persistent Notification Inbox delivery,
preferences and retries. Do not introduce email, a new service, an additional
worker, or Expo/native push scope for new appeal events. Render Arabic/English
using existing language conventions (Arabic default, respect explicit English).

| Event | Recipient | Action |
| --- | --- | --- |
| Existing quiz announcement | Eligible student | Start quiz + quiz-specific appeal link; appeal invalid until closed |
| New appeal | All active authorized admin reviewers in scope | Review request in authenticated dashboard |
| Approved | Requesting student | Start quiz; approval duration/deadline |
| Declined | Requesting student | View appeal; optional review note |
| 24h/1h exceptional reminder | Eligible student | Start quiz |
| Edit, withdrawal, expiration, receipt | None | On-screen/history only |

For approval do not also send a redundant generic opening notice for the same
grant; combine opening and approval notification using existing dispatch.
Existing manual opening announcements remain functional. No sensitive student
reason in admin messages; name/level/quiz only. Telegram uses links, not
approval callbacks. Push open targets authorized details; where secondary
actions are unsupported, click opens the quiz and its appeal action is visible.
Inbox is authoritative; provider failures do not roll back decisions.

Reminders reuse existing quiz reminder scheduler/institute, quiz and student
preferences. Approved exceptional windows use 24h and 1h when applicable
(skip offsets <= opening; identical-to-approval due time is covered by the
approval message). Preserve configured normal reminder behavior and existing
attempt exclusion policy. Reminder identity includes current opening/window
generation as well as quiz, recipient and offset, so earlier normal or
exceptional reminders never suppress an independent grant. Recheck window,
publication, access, completion, preferences and due offset before delivery;
cancel obsolete queued deliveries on replacement. A delayed tick sends only
the latest relevant due reminder; skip obsolete offsets and duplicate events.
Use existing durable event/delivery ledger and grouping, per recipient/channel.

## 7. Data protection and scope

Add persistent appeal record in existing management_system app; enforce unique
student/quiz, validated statuses and final transitions, protected quiz FK and
reasonable scoped indexes. Prevent hard deletion of quizzes with appeal
history (including bulk deletion); reuse existing archiving where available.
Do not impose new delete policies on unrelated records. Keep reasons plain
text/escaped; protect student ownership and admin object scope independent of
deep link. Use existing CSRF, POST mutations, login redirect and permissions.
No public token required. Keep sensitive data out of log and push payloads
except approved recipient fields and rejection note.

No restructuring of Django app or existing files. Existing Bootstrap, HTMX,
Alpine, Django templates, Celery, Redis, PostgreSQL, translations and UI
conventions remain. No new dependencies. Implementation and verification status
is tracked in [the handoff](QUIZ_APPEALS_HANDOFF.md).

## 8. Final interpretation notes

- The latest clarification overrides earlier Round 4 no-extension/normal
  precedence wording ONLY for exceptional access grants, not appeal decisions.
  Regrant by existing admin opening action replaces the current override.
- The 10-day calendar cutoff starts Day 1 on the day after global closure.
- Withdrawal consumes the single appeal; edits/withdrawals while pending remain
  possible after cutoff, without new notices.
- Existing runtime discards empty expired snapshots; historical discarded starts
  may have no surviving evidence. A durable first-start fact is necessary.
  Implement the evidence/backfill and identify gaps honestly; never invent
  historical attempts or weaken the never-started rule silently.
- Existing quiz answer review with unsolved-answer release enabled is changed
  only as required to prevent never-started students from seeing answers.
