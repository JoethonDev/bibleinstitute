"""Batch 4 smoke: gallery/media/Telegram/web-push recovery and bounds."""
import io
import os
import sys
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import django

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "learning_platform.settings")
django.setup()

from django.core.cache import cache

from management_system import attendance_tasks, web_push_tasks
from management_system.telegram import notifications as telegram_notifications

results = []


def check(name, condition, detail=""):
    results.append((name, bool(condition), detail))
    print(("PASS " if condition else "FAIL ") + name + ((" | " + str(detail)) if detail else ""))


repo = Path(__file__).resolve().parents[2]


def source(path):
    return (repo / path).read_text(encoding="utf-8")


gallery = source("management_system/gallery_tasks.py")
gallery_views = source("management_system/gallery_views.py")
media = source("management_system/media_tasks.py")
telegram = source("management_system/telegram/notifications.py")
web_push = source("management_system/web_push.py")
web_push_tasks_src = source("management_system/web_push_tasks.py")
views = source("management_system/views.py")
notif_js = source("management_system/static/js/student_next/notification_center.js")
announcements_src = source("management_system/announcements.py")

# JOB-01/02/03
check("gallery recovery task exists", "recover_stale_gallery_jobs" in gallery and "recover-stale-gallery-jobs" in source("learning_platform/settings.py"))
check("gallery retry accepts a stale processing job", "GraduationGalleryJob.Status.PROCESSING" in gallery_views and "updated_at__lt=stale_before" in gallery_views)
check("single video is streamed from disk", "_process_single_path" in gallery and "client.upload_file(" in gallery)
check("media recovery filters staleness in SQL", "last_dispatched_at__lte=now - grace" in media and "last_heartbeat_at__lte=now - heartbeat_grace" in media)

# NOT-01/NOT-02
check("telegram materializer bounds the backlog", "scheduled_for__gte=now - timedelta(days=7)" in telegram and "push_expires_at__gt=now" in telegram)
check("webhook enqueues an unprocessed duplicate", "if update.processed_at is None and update.processing_started_at is None" in source("management_system/telegram_views.py"))
check("webhook recovery task is scheduled", "recover_pending_telegram_updates" in source("management_system/telegram_tasks.py") and "recover-pending-telegram-updates" in source("learning_platform/settings.py"))

# NOT-05: an inactive bot must not claim/consume attempts.
with mock.patch.object(telegram_notifications.TelegramBotConfig.objects, "filter", return_value=mock.Mock(first=lambda: None)), \
     mock.patch.object(telegram_notifications, "_claim_due_ids") as claim:
    result = telegram_notifications.process_due_notifications()
check("inactive bot leaves deliveries queued", claim.call_count == 0 and result["failed"] == 0, result)

# JOB-06: one dispatcher at a time.
cache.delete(web_push_tasks.WEB_PUSH_DISPATCH_LOCK)
with mock.patch.object(web_push_tasks, "dispatch_due_web_push_records") as dispatch:
    cache.add(web_push_tasks.WEB_PUSH_DISPATCH_LOCK, "1", timeout=1800)
    web_push_tasks.dispatch_due_web_push.run(limit=10)
    check("web push dispatcher yields to an in-flight run", dispatch.call_count == 0)
    cache.delete(web_push_tasks.WEB_PUSH_DISPATCH_LOCK)
    web_push_tasks.dispatch_due_web_push.run(limit=10)
    check("web push dispatcher runs when free", dispatch.call_count == 1, dispatch.call_count)
cache.delete(web_push_tasks.WEB_PUSH_DISPATCH_LOCK)

# JOB-12: the self-rearming cleanup chain is bounded.
with mock.patch.object(attendance_tasks, "cleanup_expired_viewing_sessions", return_value={"lease_acquired": True, "has_backlog": True}), \
     mock.patch.object(attendance_tasks.cleanup_viewing_sessions, "apply_async") as apply_async:
    attendance_tasks.cleanup_viewing_sessions.run(chain=20)
check("cleanup chain stops at the bound", apply_async.call_count == 0, apply_async.call_count)

# NOT-08/NOT-09/NOT-10/NOT-11/NOT-12
check("web push rechecks application status", web_push.count('notification__student__application_status="active"') >= 1 and 'student__application_status="active"' in web_push)
check("web push TTL follows expiry", "notification.push_expires_at - now" in web_push)
check("web push retains the enabled_at bound", "enabled_at__lte=OuterRef" in web_push and "created_at__gte=F" in web_push)
check("notification toast submits the open form", 'form.method = "post"' in notif_js and "form.submit()" in notif_js)
check("scheduled announcements use the recovery grace", "scheduled_for__lte=now,\n                updated_at__lt=now - ANNOUNCEMENT_RECOVERY_GRACE" in announcements_src)
check("webhook payload is scrubbed after processing", "payload={}" in source("management_system/telegram_tasks.py"))
check("webhook rows are purged on a schedule", "purge_telegram_webhook_updates" in source("management_system/telegram_tasks.py") and "purge-telegram-webhook-updates" in source("learning_platform/settings.py"))

# Remaining Batch 4 findings.
processing = source("management_system/media_processing.py")
grading = source("management_system/quiz_grading.py")
reminders = source("management_system/quiz_reminders.py")
broadcasts = source("management_system/telegram/broadcasts.py")
redelivery = source("management_system/notification_redelivery.py")
gate = source("management_system/media_gate.py")
tg_tasks = source("management_system/telegram_tasks.py")
support = source("management_system/support_chat.py")
views_src = source("management_system/views.py")

check(
    "JOB-04 attachment retry is redelivered and reclaims a stale pending row",
    "acks_late=True" in media[
        media.index("def retry_media_attachment") - 400: media.index("def retry_media_attachment")
    ]
    and "ATTACHMENT_RETRY_LEASE_SECONDS" in processing
    and "attachment_stale_before" in media
    and "ATTACHMENT_RETRY_LEASE_SECONDS" in views_src,
)
check(
    "JOB-05 publication_pending has a beat recovery branch",
    "publication_rows" in media and "PUBLICATION_PENDING_ERROR" in media and "retry_automation_publication.apply_async" in media,
)
check(
    "JOB-07 one wall-clock budget caps every encode attempt",
    "MEDIA_JOB_BUDGET_SECONDS" in processing
    and "deadline_cancellation_check" in processing
    and "_attempt_timeout" in processing,
)
check(
    "JOB-08 stale broadcast sends become UNKNOWN, not requeued",
    "UNKNOWN" in broadcasts
    and "status=TelegramBroadcastRecipient.Status.UNKNOWN" in broadcasts
    and "unconfirmed" in broadcasts
    and 'UNKNOWN = "unknown"' in source("management_system/models.py"),
)
check(
    "JOB-09 a soft timeout republishes the committed gate pair",
    "SoftTimeLimitExceeded" in gate and "rotation_timeout" in gate and "_reconcile_committed_pair()" in gate,
)
check(
    "JOB-10 reminder scheduling carries an elapsed budget",
    "REMINDER_BUDGET_SECONDS" in reminders and "deadline: float" in reminders and "time.monotonic() >= deadline" in reminders,
)
check(
    "JOB-11 quiz regrade commits per question batch",
    "QUESTION_BATCH_SIZE" in grading
    and "_regrade_question_batch" in grading
    and "Quiz.objects.select_for_update" not in grading,
)
check(
    "NOT-03 failed-only redelivery plans Web Push per failed subscription",
    "WebPushDelivery" in redelivery
    and "latest_web" in redelivery
    and "is_manual_redelivery=False" in web_push,
)
check(
    "NOT-04 a broadcast retry resumes after the rows already sent",
    "sent_rows = recipient.messages.count()" in broadcasts
    and "attachments[max(0, sent_rows - 1):]" in broadcasts,
)
check(
    "NOT-06 support deletion uses each sending bot",
    "bot_config_id" in tg_tasks and "bots[config.pk]" in tg_tasks,
)

# NOT-07: per-account send limit and digest coalescing (real cache calls).
from management_system import support_chat

fake_user = mock.Mock(pk=987654321)
send_key = f"support-chat:send:{fake_user.pk}"
digest_key = f"support-chat:digest:{fake_user.pk}"
cache.delete(send_key)
cache.delete(digest_key)
send_results = [support_chat.allow_student_send(fake_user) for _ in range(support_chat.CHAT_SEND_LIMIT + 1)]
digest_results = [support_chat.allow_admin_digest(fake_user) for _ in range(support_chat.CHAT_DIGEST_LIMIT + 1)]
check(
    "NOT-07 support chat burst is rate limited and digests coalesce",
    all(send_results[:-1])
    and send_results[-1] is False
    and all(digest_results[:-1])
    and digest_results[-1] is False,
    (send_results[-1], digest_results[-1]),
)
cache.delete(send_key)
cache.delete(digest_key)

# Review fixes (Batch 4 independent reviews).
from django.conf import settings
from management_system import media_tasks
from management_system.telegram.notifications import _claim_due_ids

recovered = media_tasks.recover_pending_media_jobs.run(limit=5)
check(
    "media recovery runs against the real job model",
    isinstance(recovered, dict) and "attachment_recovered" in recovered,
    recovered,
)
check("telegram claim runs against the real delivery model", _claim_due_ids(5) == [])
check(
    "JOB-04/05 recovery uses the real heartbeat/finished columns",
    "last_heartbeat_at__lte=attachment_stale_before" in media
    and "finished_at__lte=now - grace" in media
    and "updated_at__lte=now - grace" not in media,
)
check("JOB-04 media UI retry gate reads the claim heartbeat", "job.last_heartbeat_at" in views_src)
check(
    "JOB-04 attachment claim stamps its lease",
    "job.last_heartbeat_at = timezone.now()" in processing,
)
check(
    "JOB-04 gallery retry imports its lease",
    "LEASE_SECONDS, enqueue_gallery_job" in source("management_system/gallery_views.py"),
)
check(
    "JOB-07 audio stages share the wall-clock budget",
    processing.count("deadline=deadline,") >= 4,
)
check(
    "JOB-07 budget is configurable and drives the worker limits",
    hasattr(settings, "MEDIA_JOB_BUDGET_SECONDS")
    and settings.CELERY_TASK_ANNOTATIONS[
        "management_system.media_tasks.process_media_job"
    ]["soft_time_limit"]
    == settings.MEDIA_JOB_BUDGET_SECONDS + 1800,
)
check(
    "JOB-05 publication recovery waits for every sibling file",
    "publication_rows" in media
    and "automation_lesson_media_complete" in media[
        media.index("publication_rows"):media.index("publication_rows") + 900
    ],
)
check(
    "JOB-11 web callers do not hold the quiz row for the whole regrade",
    'Quiz.objects.select_for_update().only("pk"), pk=quiz_id' not in views_src,
)
check(
    "NOT-03 redelivery accounts for and cancels web push rows",
    '(WebPushDelivery, "notification__redelivery_job")' in redelivery
    and "WebPushDelivery.objects.filter(notification__in=cancelled" in redelivery,
)
check(
    "NOT-03 resend-all includes subscriptions enabled later",
    "s.enabled_at <= original.created_at" not in redelivery,
)
check(
    "NOT-05 telegram claim respects the notification expiry",
    "student_notification__push_expires_at__gt=now" in telegram,
)
check(
    "NOT-06 one unusable bot token does not abort other copies",
    "bots[config.pk] = None" in tg_tasks,
)
check(
    "JOB-08 the broadcast claim is refreshed while sending",
    "touch_recipient()" in broadcasts,
)
check(
    "NOT-02 abandoned webhook claims are closed and not retried",
    "processing_started_at__lt=now - timedelta(hours=1)" in tg_tasks
    and "raise TelegramDeliveryError" not in tg_tasks,
)

# Manifest rename: copy and verify first, rewrite records, delete originals last.
from management_system.utils.r2_manager import R2Manager


class _Body:
    def __init__(self, data):
        self._buffer = io.BytesIO(data)

    def read(self):
        return self._buffer.read()

    def close(self):
        return None


class _FakeR2:
    def __init__(self):
        self.objects = {
            "old/lesson.m3u8": b"#EXTM3U\nVideo Segments/lesson_000.ts\nVideo Segments/lesson_001.ts\n",
            "old/Video Segments/lesson_000.ts": b"segment-0",
            "old/Video Segments/lesson_001.ts": b"segment-1",
        }
        self.copies = []
        self.deletes = []

    def get_object(self, Bucket, Key):
        if Key not in self.objects:
            raise KeyError(Key)
        return {"Body": _Body(self.objects[Key])}

    def head_object(self, Bucket, Key):
        if Key not in self.objects:
            raise KeyError(Key)
        return {"ContentLength": len(self.objects[Key])}

    def copy_object(self, Bucket, CopySource, Key):
        self.objects[Key] = self.objects[CopySource["Key"]]
        self.copies.append(Key)

    def put_object(self, Bucket, Key, Body, ContentType=None):
        self.objects[Key] = Body
        self.copies.append(Key)

    def delete_objects(self, Bucket, Delete):
        for item in Delete["Objects"]:
            self.objects.pop(item["Key"], None)
            self.deletes.append(item["Key"])
        return {"Errors": []}

    def delete_object(self, Bucket, Key):
        self.objects.pop(Key, None)
        self.deletes.append(Key)


fake = _FakeR2()
manager = R2Manager(fake, "bucket")
ok, error, created, old_children = manager.copy_m3u8_with_segments(
    "old/lesson.m3u8", "new/lesson.m3u8"
)
check(
    "manifest rename copies every child and the manifest",
    ok and "new/lesson.m3u8" in fake.objects and "new/Video Segments/lesson_000.ts" in fake.objects,
    (ok, error, created),
)
check(
    "manifest rename leaves every original in place until records move",
    fake.deletes == []
    and "old/lesson.m3u8" in fake.objects
    and "old/Video Segments/lesson_000.ts" in fake.objects,
    fake.deletes,
)
ok, error = manager.delete_m3u8_originals("old/lesson.m3u8", old_children)
check(
    "manifest originals are deleted only after the rewrite step",
    ok
    and not any(key.startswith("old/") for key in fake.objects)
    and all(key.startswith("new/") for key in fake.objects),
    (ok, error, sorted(fake.objects)),
)
rename_source = source("management_system/storage_jobs.py")
file_rename = rename_source[
    rename_source.index("def _execute_file_rename("):
    rename_source.index("def execute_storage_rename(")
]
check(
    "file rename rewrites references before deleting originals",
    file_rename.index("rewrite_storage_references(")
    < file_rename.index("delete_m3u8_originals("),
)

passed = sum(1 for _n, ok, _d in results if ok)
print(f"\n{passed}/{len(results)} checks passed")
raise SystemExit(0 if passed == len(results) else 1)
