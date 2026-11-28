"""Bounded inspection of saved inbox, push and Telegram delivery outcomes."""

from datetime import date, datetime, time, timedelta

from django.db.models import (
    Case, CharField, Count, Exists, F, IntegerField, Max, Min, OuterRef, Q, QuerySet, Subquery, TextField, Value, When,
)
from django.db.models.functions import Cast, Coalesce, Concat, Substr
from django.utils import timezone
from django.utils.translation import gettext as _

# The message identity lives in models.py beside StudentNotification; the
# history helpers below consume it and must not redefine it.
from .models import (
    MobilePushDevice,
    NOTIFICATION_IDENTITY_FIELDS,
    PushDelivery,
    StudentNotification,
    TelegramAccount,
    TelegramNotificationDelivery,
    notification_message_identity,
)
from .mobile_push_queries import missing_push_device_exists
from .utils.search import normalized_contains_q

PUSH_PENDING_STATUSES = (PushDelivery.Status.QUEUED, PushDelivery.Status.SENDING, PushDelivery.Status.TICKETED)
TELEGRAM_PENDING_STATUSES = (TelegramNotificationDelivery.Status.QUEUED, TelegramNotificationDelivery.Status.SENDING)


def _delivery_count(model, foreign_key: str, statuses=None):
    query = model.objects.filter(**{foreign_key: OuterRef("pk")})
    if statuses:
        query = query.filter(status__in=statuses)
    return Coalesce(Subquery(query.order_by().values(foreign_key).annotate(n=Count("pk")).values("n")[:1]), 0)


def notification_message_scope(notification: StudentNotification) -> dict[str, object]:
    """Row filter selecting every recipient of one message.

    New rows carry the indexed ``group_key``; legacy rows without one fall back
    to the identity tuple so an old message still resolves completely.
    """

    if notification.group_key:
        return {"group_key": notification.group_key}
    return notification_message_identity(notification)


def attach_recipient_delivery(rows):
    """Attach per-channel counts and the status to an already-fetched page.

    Two grouped queries for the page's ids replace ten correlated subqueries or
    a group-by over every recipient column.
    """

    ids = [row.pk for row in rows]
    if not ids:
        return rows
    now = timezone.now()
    push = {
        row["notification_id"]: row
        for row in PushDelivery.objects.filter(notification_id__in=ids)
        .values("notification_id")
        .annotate(
            total=Count("pk"),
            sent=Count("pk", filter=Q(status=PushDelivery.Status.DELIVERED)),
            failed=Count("pk", filter=Q(status=PushDelivery.Status.FAILED)),
            skipped=Count("pk", filter=Q(status=PushDelivery.Status.SKIPPED)),
            pending=Count("pk", filter=Q(status__in=PUSH_PENDING_STATUSES)),
        )
    }
    telegram = {
        row["student_notification_id"]: row
        for row in TelegramNotificationDelivery.objects.filter(student_notification_id__in=ids)
        .values("student_notification_id")
        .annotate(
            total=Count("pk"),
            sent=Count("pk", filter=Q(status=TelegramNotificationDelivery.Status.SENT)),
            failed=Count("pk", filter=Q(status=TelegramNotificationDelivery.Status.FAILED)),
            skipped=Count("pk", filter=Q(status=TelegramNotificationDelivery.Status.SKIPPED)),
            pending=Count("pk", filter=Q(status__in=TELEGRAM_PENDING_STATUSES)),
        )
    }
    for row in rows:
        push_row = push.get(row.pk, {})
        telegram_row = telegram.get(row.pk, {})
        inbox_visible = row.inbox_visible and row.inbox_withdrawn_at is None
        row.history_inbox_total = 1 if inbox_visible else 0
        row.history_inbox_done = (
            1
            if inbox_visible
            and row.scheduled_for <= now
            and row.cancelled_at is None
            and row.withdrawn_at is None
            else 0
        )
        row.history_push_total = push_row.get("total", 0)
        row.history_push_sent = push_row.get("sent", 0)
        row.history_push_failed = push_row.get("failed", 0)
        row.history_push_skipped = push_row.get("skipped", 0)
        row.history_push_pending = push_row.get("pending", 0)
        row.history_telegram_total = telegram_row.get("total", 0)
        row.history_telegram_sent = telegram_row.get("sent", 0)
        row.history_telegram_failed = telegram_row.get("failed", 0)
        row.history_telegram_skipped = telegram_row.get("skipped", 0)
        row.history_telegram_pending = telegram_row.get("pending", 0)
        total = row.history_inbox_total + row.history_push_total + row.history_telegram_total
        succeeded = row.history_inbox_done + row.history_push_sent + row.history_telegram_sent
        failed = row.history_push_failed + row.history_telegram_failed
        skipped = row.history_push_skipped + row.history_telegram_skipped
        pending = row.history_push_pending + row.history_telegram_pending
        row.history_total = total
        row.history_succeeded = succeeded
        row.history_failed = failed
        row.history_skipped = skipped
        row.history_pending = pending
        row.history_processed = succeeded + failed + skipped
        if row.withdrawn_at is not None:
            status = "withdrawn"
        elif row.cancelled_at is not None:
            status = "cancelled"
        elif row.scheduled_for > now:
            status = "queued"
        elif pending > 0:
            status = "running"
        elif failed > 0 and succeeded == 0:
            status = "failed"
        elif failed > 0 or skipped > 0:
            status = "partial"
        else:
            status = "completed"
        row.history_status = status
    return rows


def notification_history_queryset() -> QuerySet:
    now = timezone.now()
    query = StudentNotification.objects.annotate(
        history_push_total=_delivery_count(PushDelivery, "notification_id"),
        history_push_sent=_delivery_count(PushDelivery, "notification_id", [PushDelivery.Status.DELIVERED]),
        history_push_failed=_delivery_count(PushDelivery, "notification_id", [PushDelivery.Status.FAILED]),
        history_push_skipped=_delivery_count(PushDelivery, "notification_id", [PushDelivery.Status.SKIPPED]),
        history_push_pending=_delivery_count(PushDelivery, "notification_id", [
            PushDelivery.Status.QUEUED, PushDelivery.Status.SENDING, PushDelivery.Status.TICKETED,
        ]),
        history_telegram_total=_delivery_count(TelegramNotificationDelivery, "student_notification_id"),
        history_telegram_sent=_delivery_count(TelegramNotificationDelivery, "student_notification_id", [TelegramNotificationDelivery.Status.SENT]),
        history_telegram_failed=_delivery_count(TelegramNotificationDelivery, "student_notification_id", [TelegramNotificationDelivery.Status.FAILED]),
        history_telegram_skipped=_delivery_count(TelegramNotificationDelivery, "student_notification_id", [TelegramNotificationDelivery.Status.SKIPPED]),
        history_telegram_pending=_delivery_count(TelegramNotificationDelivery, "student_notification_id", [
            TelegramNotificationDelivery.Status.QUEUED, TelegramNotificationDelivery.Status.SENDING,
        ]),
        history_inbox_total=Case(When(
            inbox_visible=True,
            inbox_withdrawn_at__isnull=True,
            then=Value(1),
        ), default=Value(0), output_field=IntegerField()),
        history_inbox_done=Case(When(
            inbox_visible=True,
            inbox_withdrawn_at__isnull=True,
            scheduled_for__lte=now,
            cancelled_at__isnull=True,
            withdrawn_at__isnull=True,
            then=Value(1),
        ), default=Value(0), output_field=IntegerField()),
        history_missing_push=Exists(missing_push_device_exists()),
        history_telegram_account=Exists(TelegramAccount.objects.filter(user_id=OuterRef("student_id"), is_active=True)),
    ).annotate(
        history_materializing=Case(When(
            Q(is_manual_redelivery=False, cancelled_at__isnull=True, withdrawn_at__isnull=True, scheduled_for__lte=now,
              student__is_active=True, student__application_status="active", student__role__role="student")
            & (Q(history_missing_push=True, push_expires_at__gt=now)
               | Q(history_telegram_total=0, history_telegram_account=True)), then=Value(True)), default=Value(False)),
        history_total=F("history_inbox_total") + F("history_push_total") + F("history_telegram_total"),
        history_succeeded=F("history_inbox_done") + F("history_push_sent") + F("history_telegram_sent"),
        history_failed=F("history_push_failed") + F("history_telegram_failed"),
        history_skipped=F("history_push_skipped") + F("history_telegram_skipped"),
        history_pending=F("history_push_pending") + F("history_telegram_pending"),
    ).annotate(
        history_processed=F("history_succeeded") + F("history_failed") + F("history_skipped"),
        history_status=Case(
            When(withdrawn_at__isnull=False, then=Value("withdrawn")),
            When(cancelled_at__isnull=False, then=Value("cancelled")),
            When(Q(scheduled_for__gt=now) | Q(history_materializing=True), then=Value("queued")),
            When(history_pending__gt=0, then=Value("running")),
            When(history_failed__gt=0, history_succeeded=0, then=Value("failed")),
            When(Q(history_failed__gt=0) | Q(history_skipped__gt=0), then=Value("partial")),
            default=Value("completed"),
        ),
    )
    return query


def original_notification(notification: StudentNotification) -> StudentNotification:
    if notification.is_manual_redelivery:
        if notification.redelivery_of_id is None:
            raise ValueError(_("The original notification is no longer available."))
        return StudentNotification.objects.get(pk=notification.redelivery_of_id)
    return notification


def original_audience(notification: StudentNotification, *, audience: str = "group", upper_pk: int | None = None) -> QuerySet:
    original = original_notification(notification)
    query = StudentNotification.objects.filter(is_manual_redelivery=False)
    if audience == "recipient":
        query = query.filter(pk=original.pk)
    else:
        if original.notification_type == "announcement" and original.announcement_id is None:
            raise ValueError(_("The original notification is no longer available."))
        query = query.filter(**notification_message_identity(original))
    return query.filter(pk__lte=upper_pk) if upper_pk else query


def _notification_history_rows(
    *,
    operation: str = "",
    search: str = "",
    kinds: tuple[str, ...] = (),
    since: date | None = None,
    until: date | None = None,
    notification_announcement: int | None = None,
    redelivery_job=None,
) -> QuerySet:
    """Row-level filters shared by the grouped list and its count."""

    query = StudentNotification.objects.all()
    if operation:
        _family, _separator, kind = operation.partition(":")
        if kind:
            query = query.filter(notification_type=kind)
    if notification_announcement:
        query = query.filter(announcement_id=notification_announcement)
    if redelivery_job:
        query = query.filter(redelivery_job_id=redelivery_job)
    if since:
        query = query.filter(created_at__gte=timezone.make_aware(datetime.combine(since, time.min)))
    if until and until < date.max:
        query = query.filter(created_at__lt=timezone.make_aware(datetime.combine(until + timedelta(days=1), time.min)))
    # The search box matches either a message title or the operation label, so a
    # term like the Arabic word for "announcement" finds those messages even when
    # the title itself does not contain it.
    search_match = Q()
    if search:
        search_match |= normalized_contains_q(("title_ar", "title_en"), search)
    if kinds:
        search_match |= Q(notification_type__in=kinds)
    if search or kinds:
        query = query.filter(search_match)
    return query


class PrecountedQuerySet:
    """Paginator input with a known count and a sliced underlying queryset."""

    def __init__(self, queryset, count: int):
        self.queryset = queryset
        self._count = count

    def count(self) -> int:
        return self._count

    def __getitem__(self, item):
        return self.queryset[item]


def notification_history_group_count(**filters) -> int:
    """Count messages without running the grouped aggregate when possible."""

    status = filters.pop("status", "") or ""
    if status:
        # Status depends on per-channel aggregates, so that filter keeps the
        # grouped query.
        return notification_history_groups(status=status, **filters).count()
    return (
        _notification_history_rows(**filters)
        .values("group_key")
        .distinct()
        .count()
    )


def notification_history_groups(
    *,
    operation: str = "",
    status: str = "",
    search: str = "",
    kinds: tuple[str, ...] = (),
    since: date | None = None,
    until: date | None = None,
    notification_announcement: int | None = None,
    redelivery_job=None,
) -> QuerySet:
    """One row per notification message: recipients plus channel outcomes.

    Grouping happens in SQL on the indexed ``group_key`` hash, so the history
    page paginates messages without grouping the whole table on four text
    columns. Every count is a distinct aggregate over the group's deliveries.
    """
    now = timezone.now()
    query = _notification_history_rows(
        operation=operation,
        search=search,
        kinds=kinds,
        since=since,
        until=until,
        notification_announcement=notification_announcement,
        redelivery_job=redelivery_job,
    )
    groups = (
        query.values("group_key")
        .annotate(
            group_id=Min("pk"),
            recipients=Count("pk", distinct=True),
            title_ar=Min("title_ar"),
            title_en=Min("title_en"),
            notification_type=Min("notification_type"),
            display_body_ar=Max("body_ar"),
            display_body_en=Max("body_en"),
            created_first=Min("created_at"),
            created_last=Max("created_at"),
            scheduled_count=Count("pk", filter=Q(scheduled_for__gt=now), distinct=True),
            cancelled_count=Count("pk", filter=Q(cancelled_at__isnull=False), distinct=True),
            withdrawn_count=Count("pk", filter=Q(withdrawn_at__isnull=False), distinct=True),
            redelivered_count=Count("pk", filter=Q(is_manual_redelivery=True), distinct=True),
            inbox_total=Count("pk", filter=Q(inbox_visible=True, inbox_withdrawn_at__isnull=True), distinct=True),
            inbox_done=Count("pk", filter=Q(
                inbox_visible=True,
                inbox_withdrawn_at__isnull=True,
                scheduled_for__lte=now,
                cancelled_at__isnull=True,
                withdrawn_at__isnull=True,
            ), distinct=True),
            inbox_withdrawn=Count("pk", filter=Q(inbox_withdrawn_at__isnull=False), distinct=True),
            web_push_withdrawn=Count("pk", filter=Q(web_push_withdrawn_at__isnull=False), distinct=True),
            mobile_push_withdrawn=Count("pk", filter=Q(mobile_push_withdrawn_at__isnull=False), distinct=True),
            telegram_withdrawn=Count("pk", filter=Q(telegram_withdrawn_at__isnull=False), distinct=True),
            push_total=Count("push_deliveries", distinct=True),
            push_sent=Count("push_deliveries", filter=Q(push_deliveries__status=PushDelivery.Status.DELIVERED), distinct=True),
            push_failed=Count("push_deliveries", filter=Q(push_deliveries__status=PushDelivery.Status.FAILED), distinct=True),
            push_skipped=Count("push_deliveries", filter=Q(push_deliveries__status=PushDelivery.Status.SKIPPED), distinct=True),
            push_pending=Count("push_deliveries", filter=Q(push_deliveries__status__in=PUSH_PENDING_STATUSES), distinct=True),
            telegram_total=Count("telegram_deliveries", distinct=True),
            telegram_sent=Count("telegram_deliveries", filter=Q(
                telegram_deliveries__status=TelegramNotificationDelivery.Status.SENT,
            ), distinct=True),
            telegram_failed=Count("telegram_deliveries", filter=Q(
                telegram_deliveries__status=TelegramNotificationDelivery.Status.FAILED,
            ), distinct=True),
            telegram_skipped=Count("telegram_deliveries", filter=Q(
                telegram_deliveries__status=TelegramNotificationDelivery.Status.SKIPPED,
            ), distinct=True),
            telegram_pending=Count("telegram_deliveries", filter=Q(
                telegram_deliveries__status__in=TELEGRAM_PENDING_STATUSES,
            ), distinct=True),
        )
    ).annotate(
        group_total=F("inbox_total") + F("push_total") + F("telegram_total"),
        group_succeeded=F("inbox_done") + F("push_sent") + F("telegram_sent"),
        group_failed=F("push_failed") + F("telegram_failed"),
        group_skipped=F("push_skipped") + F("telegram_skipped"),
        group_pending=F("push_pending") + F("telegram_pending"),
    ).annotate(
        group_processed=F("group_succeeded") + F("group_failed") + F("group_skipped"),
    ).annotate(
        group_status=Case(
            When(recipients=F("withdrawn_count"), then=Value("withdrawn")),
            When(Q(inbox_withdrawn=F("recipients")) & Q(group_total=0), then=Value("withdrawn")),
            When(recipients=F("cancelled_count"), then=Value("cancelled")),
            When(Q(scheduled_count=F("recipients")) & Q(group_processed=0) & Q(group_pending=0), then=Value("queued")),
            When(group_pending__gt=0, then=Value("running")),
            When(Q(group_failed__gt=0) & Q(group_succeeded=0), then=Value("failed")),
            When(Q(group_failed__gt=0) | Q(group_skipped__gt=0), then=Value("partial")),
            When(Q(group_processed=0) & Q(group_total=0), then=Value("queued")),
            default=Value("completed"),
            output_field=CharField(),
        ),
    )
    if status == "delivery_failed":
        return groups.filter(group_failed__gt=0).order_by("-created_last", "-group_id")
    if status:
        return groups.filter(group_status=status).order_by("-created_last", "-group_id")
    return groups.order_by("-created_last", "-group_id")


def notification_message_recipients(group_id: int, *, search: str = "") -> tuple[StudentNotification | None, QuerySet]:
    """Return one message's recipient rows from any notification id in the group.

    The page links use the group's smallest id; any id of the same message
    resolves to the same recipients, so a stale link still lands on the message.
    ``search`` narrows the recipients of that one message, never the group.
    """
    notification = StudentNotification.objects.filter(pk=group_id).only(
        *NOTIFICATION_IDENTITY_FIELDS, "pk", "group_key",
    ).first()
    if notification is None:
        return None, StudentNotification.objects.none()
    recipients = StudentNotification.objects.filter(
        **notification_message_scope(notification),
    ).select_related("student")
    if search:
        recipients = recipients.filter(normalized_contains_q(
            ("student__username", "student__first_name", "student__last_name", "student__email"),
            search,
        ))
    return notification, recipients.order_by("-created_at", "pk")


def notification_materializing_ids(notification_ids: list[int]) -> set[int]:
    """Return saved notifications still awaiting normal channel fan-out."""
    if not notification_ids:
        return set()
    return set(notification_history_queryset().filter(
        pk__in=notification_ids,
        history_materializing=True,
    ).values_list("pk", flat=True))


def notification_channel_history(notification_id: int) -> QuerySet:
    fields = (
        "row_id", "row_channel", "row_target", "row_status", "row_error",
        "row_attempts", "row_content", "row_created", "row_deletion_status",
        "row_deletion_error",
    )
    pushes = PushDelivery.objects.filter(notification_id=notification_id).order_by().annotate(
        row_id=Cast("pk", TextField()), row_channel=Value("push"),
        row_target=Concat(
            Case(
                When(device__platform=MobilePushDevice.Platform.IOS, then=Value(str(dict(MobilePushDevice.Platform.choices)[MobilePushDevice.Platform.IOS]))),
                When(device__platform=MobilePushDevice.Platform.ANDROID, then=Value(str(dict(MobilePushDevice.Platform.choices)[MobilePushDevice.Platform.ANDROID]))),
                default=Value(str(_("Device"))), output_field=TextField(),
            ),
            Value(" " + str(_("device")) + " #"), Cast("device_id", TextField()),
            output_field=TextField(),
        ),
        row_status=F("status"), row_error=Substr("error_message", 1, 500), row_attempts=F("attempt_count"),
        row_content=Value("", output_field=TextField()), row_created=F("created_at"),
        row_deletion_status=Value("", output_field=TextField()),
        row_deletion_error=Value("", output_field=TextField()),
    ).values(*fields)
    telegram = TelegramNotificationDelivery.objects.filter(student_notification_id=notification_id).order_by().annotate(
        row_id=Cast("pk", TextField()), row_channel=Value("telegram"), row_target=Value(str(_("Telegram account"))),
        row_status=F("status"), row_error=Substr("last_error", 1, 500), row_attempts=F("attempt_count"),
        row_content=F("content_snapshot"), row_created=F("created_at"),
        row_deletion_status=F("telegram_deletion_status"),
        row_deletion_error=Substr("telegram_deletion_error", 1, 500),
    ).values(*fields)
    return pushes.union(telegram, all=True).order_by("-row_created", "row_channel", "row_id")
