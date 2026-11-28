"""Background processing for graduation-gallery uploads."""

from __future__ import annotations

import hashlib
import logging
import os
import tempfile
import time
import zipfile
from datetime import timedelta
from io import BytesIO
from django.db.models import Q
from django.utils import timezone

from celery import shared_task
from django.conf import settings
from django.db import transaction
from django.utils.translation import gettext as _

from . import graduation_gallery as gg
from .models import GraduationGalleryItem, GraduationGalleryJob
from .utils.storage_operations import (
    delete_from_bucket,
    get_r2_client,
)

logger = logging.getLogger(__name__)

GALLERY_TASK_NAME = "management_system.gallery_tasks.process_gallery_job"
_CHUNK = 200
# A processing job refreshes updated_at at least this often; a row older than
# the lease belongs to a worker that died and may be reclaimed. One single-file
# upload has no midpoint heartbeat, so the lease must exceed the largest
# plausible 500 MB download plus upload on a slow link (about one hour).
LEASE_SECONDS = 3600
_HEARTBEAT_SECONDS = 60


def requeue_gallery_job(job) -> None:
    """Return a failed or abandoned job to the queue so a worker can claim it."""
    GraduationGalleryJob.objects.filter(
        pk=job.pk,
        status__in=(
            GraduationGalleryJob.Status.FAILED,
            GraduationGalleryJob.Status.PROCESSING,
        ),
    ).update(status=GraduationGalleryJob.Status.QUEUED, updated_at=timezone.now())


def enqueue_gallery_job(public_id) -> None:
    """Queue one gallery job on the default queue after commit."""
    process_gallery_job.delay(str(public_id))


@shared_task(
    name="management_system.gallery_tasks.recover_stale_gallery_jobs",
    ignore_result=True,
)
def recover_stale_gallery_jobs(limit: int = 50) -> dict:
    """Requeue gallery jobs whose worker disappeared or whose dispatch was lost."""
    now = timezone.now()
    stale_before = now - timedelta(seconds=LEASE_SECONDS)
    dispatch_before = now - timedelta(seconds=120)
    bounded = max(1, min(int(limit), 200))
    candidate_ids = list(
        GraduationGalleryJob.objects.filter(
            Q(status=GraduationGalleryJob.Status.PROCESSING, updated_at__lt=stale_before)
            | Q(status=GraduationGalleryJob.Status.QUEUED, updated_at__lt=dispatch_before)
        )
        .order_by("updated_at", "pk")
        .values_list("public_id", flat=True)[:bounded]
    )
    recovered = 0
    for public_id in candidate_ids:
        updated = GraduationGalleryJob.objects.filter(
            Q(status=GraduationGalleryJob.Status.PROCESSING, updated_at__lt=stale_before)
            | Q(status=GraduationGalleryJob.Status.QUEUED, updated_at__lt=dispatch_before),
            public_id=public_id,
        ).update(status=GraduationGalleryJob.Status.QUEUED, updated_at=now)
        if updated:
            enqueue_gallery_job(public_id)
            recovered += 1
    return {"recovered": recovered}


def _bucket() -> str:
    return getattr(settings, "R2_BUCKET_NAME", "") or ""


def _cache_control() -> str:
    max_age = int(getattr(settings, "GALLERY_R2_PUBLIC_CACHE_MAX_AGE", 31536000) or 31536000)
    return f"public, max-age={max_age}, immutable"


def _put_bytes(client, bucket: str, key: str, data: bytes, content_type: str) -> None:
    client.upload_fileobj(
        BytesIO(data),
        bucket,
        key,
        ExtraArgs={"ContentType": content_type, "CacheControl": _cache_control()},
    )


def _head_object(client, bucket: str, key: str) -> dict | None:
    try:
        return client.head_object(Bucket=bucket, Key=key)
    except Exception:
        return None


def _claim_job(public_id: str):
    now = timezone.now()
    stale_before = now - timedelta(seconds=LEASE_SECONDS)
    with transaction.atomic():
        job = (
            GraduationGalleryJob.objects.select_for_update(skip_locked=True)
            .filter(
                Q(
                    public_id=public_id,
                    status=GraduationGalleryJob.Status.QUEUED,
                )
                | Q(
                    public_id=public_id,
                    status=GraduationGalleryJob.Status.PROCESSING,
                    updated_at__lt=stale_before,
                )
            )
            .order_by("pk")
            .first()
        )
        if job is None:
            return None
        job.status = GraduationGalleryJob.Status.PROCESSING
        job.save(update_fields=["status", "updated_at"])
        return job


def _fail_job(job, message: str):
    job.status = job.__class__.Status.FAILED
    job.last_error = (message or "")[:2000]
    job.save(update_fields=["status", "last_error", "updated_at"])


def _iter_zip_entries(zf: zipfile.ZipFile):
    count = 0
    for info in zf.infolist():
        if count >= gg.MAX_ZIP_ENTRIES:
            break
        name = info.filename or ""
        base = os.path.basename(name)
        if info.is_dir() or not base:
            continue
        if "/__MACOSX/" in f"/{name}" or base.startswith("."):
            continue
        count += 1
        yield info, base


@shared_task(
    bind=True,
    acks_late=True,
    reject_on_worker_lost=True,
    max_retries=2,
    name=GALLERY_TASK_NAME,
)
def process_gallery_job(self, job_public_id: str):
    """Process one staged gallery upload into public R2 keys + item rows."""
    job = _claim_job(job_public_id)
    if job is None:
        return {"status": "ignored", "public_id": str(job_public_id)}
    bucket = _bucket()
    if not bucket:
        _fail_job(job, str(_("Storage is not configured.")))
        return {"status": "failed", "public_id": str(job_public_id)}
    client = get_r2_client()
    if client is None:
        _fail_job(job, str(_("Storage is not configured.")))
        return {"status": "failed", "public_id": str(job_public_id)}
    try:
        meta = _head_object(client, bucket, job.staging_key)
        if not meta or not int(meta.get("ContentLength", 0) or 0):
            _fail_job(job, str(_("The uploaded file is missing or empty.")))
            return {"status": "failed", "public_id": str(job_public_id)}
        if int(meta.get("ContentLength", 0) or 0) > gg.MAX_ZIP_BYTES:
            _fail_job(job, str(_("Zip files must be 2 GB or smaller.")))
            return {"status": "failed", "public_id": str(job_public_id)}
        with tempfile.NamedTemporaryFile(delete=True) as tmp:
            client.download_fileobj(bucket, job.staging_key, tmp)
            tmp.flush()
            tmp.seek(0)
            if job.is_zip:
                result = _process_zip(client, bucket, job, tmp.name)
            else:
                result = _process_single_path(
                    client, bucket, job, job.original_filename, tmp.name
                )
        processed = result["processed"]
        failed = result["failed"]
        total = result["total"]
        job.total_files = total
        job.processed_files = processed
        job.failed_files = failed
        if processed:
            job.status = GraduationGalleryJob.Status.COMPLETED
            job.last_error = result.get("error", "")[:2000]
            job.save(update_fields=["status", "total_files", "processed_files", "failed_files", "last_error", "updated_at"])
            try:
                delete_from_bucket(client, bucket, job.staging_key)
            except Exception:
                logger.warning("gallery staging cleanup failed", extra={"public_id": str(job.public_id)})
        else:
            _fail_job(job, result.get("error") or str(_("No usable images or videos were found.")))
            job.total_files = total
            job.processed_files = 0
            job.failed_files = failed
            job.save(update_fields=["total_files", "processed_files", "failed_files"])
        return {"status": job.status, "public_id": str(job_public_id), "processed": processed, "failed": failed}
    except Exception as exc:
        logger.exception("gallery job failed", extra={"public_id": str(job_public_id)})
        try:
            job.refresh_from_db()
            if self.request.retries >= self.max_retries:
                _fail_job(job, str(_("Processing failed. Please retry with a smaller file.")))
                return {"status": "failed", "public_id": str(job_public_id)}
            # Hand the job back to the queue so the autoretry can claim it
            # instead of seeing FAILED and returning "ignored".
            requeue_gallery_job(job)
        except Exception:
            pass
        raise self.retry(exc=exc, countdown=30)


def _upload_image(client, bucket: str, job, filename: str, raw: bytes):
    display_bytes, width, height, original_mime = gg.optimize_gallery_image(raw)
    scope = job.academic_year_level
    suffix = hashlib.sha256(raw).hexdigest()[:6]
    display_key, original_key = gg.build_image_keys(
        scope.academic_year.name, int(scope.level.ordering), filename, suffix
    )
    _put_bytes(client, bucket, display_key, display_bytes, "image/webp")
    _put_bytes(client, bucket, original_key, raw, original_mime)
    return GraduationGalleryItem(
        academic_year_level_id=job.academic_year_level_id,
        kind=GraduationGalleryItem.Kind.IMAGE,
        display_key=display_key,
        original_key=original_key,
        original_filename=(filename or "image")[:255],
        byte_size=len(raw),
        width=width,
        height=height,
        uploaded_by_id=job.created_by_id,
    )


def _upload_video(client, bucket: str, job, filename: str, raw: bytes):
    # MP4/MOV/M4V all start with an ISO base-media ftyp box; an extension-only
    # check would publish any bytes as video/mp4.
    if len(raw) < 12 or raw[4:8] != b"ftyp":
        raise ValueError(_("Video content could not be read."))
    ext = os.path.splitext(filename or "")[1].lower() or ".mp4"
    if ext == ".mov":
        content_type = "video/quicktime"
    elif ext == ".m4v":
        content_type = "video/x-m4v"
    else:
        ext = ".mp4"
        content_type = "video/mp4"
    original_key = gg.build_original_key(
        job.academic_year_level.academic_year.name,
        int(job.academic_year_level.level.ordering),
        filename,
        hashlib.sha256(raw).hexdigest()[:6],
    )
    _put_bytes(client, bucket, original_key, raw, content_type)
    return GraduationGalleryItem(
        academic_year_level_id=job.academic_year_level_id,
        kind=GraduationGalleryItem.Kind.VIDEO,
        display_key=original_key,
        original_key=original_key,
        original_filename=(filename or "video.mp4")[:255],
        byte_size=len(raw),
        width=None,
        height=None,
        uploaded_by_id=job.created_by_id,
    )


def _process_single_path(client, bucket: str, job, filename: str, tmp_path: str) -> dict:
    """Process one non-zip upload without loading a large video into memory."""
    kind = gg.classify_upload(filename, job.content_type or "")
    size = os.path.getsize(tmp_path)
    if kind == "image" and size > gg.MAX_SINGLE_IMAGE_BYTES:
        return {"total": 1, "processed": 0, "failed": 1, "error": str(_("Image files must be 25 MB or smaller."))}
    if kind == "video" and size > gg.MAX_SINGLE_VIDEO_BYTES:
        return {"total": 1, "processed": 0, "failed": 1, "error": str(_("Video files must be 500 MB or smaller."))}
    try:
        if kind == "image":
            with open(tmp_path, "rb") as fh:
                raw = fh.read(gg.MAX_SINGLE_IMAGE_BYTES + 1)
            item = _upload_image(client, bucket, job, filename, raw)
        elif kind == "video":
            item = _upload_video_path(client, bucket, job, filename, tmp_path, size)
        else:
            return {"total": 1, "processed": 0, "failed": 1, "error": str(_("Only JPG, PNG, WebP images or MP4 videos are allowed."))}
        item.save()
        return {"total": 1, "processed": 1, "failed": 0, "error": ""}
    except ValueError as exc:
        return {"total": 1, "processed": 0, "failed": 1, "error": str(exc)}


def _upload_video_path(
    client, bucket: str, job, filename: str, tmp_path: str, size: int
) -> GraduationGalleryItem:
    """Stream one video from disk: validate the ftyp box, hash, upload_file."""
    with open(tmp_path, "rb") as fh:
        header = fh.read(12)
    if len(header) < 12 or header[4:8] != b"ftyp":
        raise ValueError(_("Video content could not be read."))
    ext = os.path.splitext(filename or "")[1].lower() or ".mp4"
    if ext == ".mov":
        content_type = "video/quicktime"
    elif ext == ".m4v":
        content_type = "video/x-m4v"
    else:
        ext = ".mp4"
        content_type = "video/mp4"
    hasher = hashlib.sha256()
    with open(tmp_path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            hasher.update(chunk)
    original_key = gg.build_original_key(
        job.academic_year_level.academic_year.name,
        int(job.academic_year_level.level.ordering),
        filename,
        hasher.hexdigest()[:6],
    )
    client.upload_file(
        tmp_path,
        bucket,
        original_key,
        ExtraArgs={"ContentType": content_type, "CacheControl": _cache_control()},
    )
    return GraduationGalleryItem(
        academic_year_level_id=job.academic_year_level_id,
        kind=GraduationGalleryItem.Kind.VIDEO,
        display_key=original_key,
        original_key=original_key,
        original_filename=(filename or "video.mp4")[:255],
        byte_size=size,
        uploaded_by_id=job.created_by_id,
    )


def _process_single(client, bucket: str, job, filename: str, raw: bytes) -> dict:
    kind = gg.classify_upload(filename, job.content_type or "")
    if kind == "image" and len(raw) > gg.MAX_SINGLE_IMAGE_BYTES:
        return {"total": 1, "processed": 0, "failed": 1, "error": str(_("Image files must be 25 MB or smaller."))}
    if kind == "video" and len(raw) > gg.MAX_SINGLE_VIDEO_BYTES:
        return {"total": 1, "processed": 0, "failed": 1, "error": str(_("Video files must be 500 MB or smaller."))}
    try:
        if kind == "image":
            item = _upload_image(client, bucket, job, filename, raw)
        elif kind == "video":
            item = _upload_video(client, bucket, job, filename, raw)
        else:
            return {"total": 1, "processed": 0, "failed": 1, "error": str(_("Only JPG, PNG, WebP images or MP4 videos are allowed."))}
        item.save()
        return {"total": 1, "processed": 1, "failed": 0, "error": ""}
    except ValueError as exc:
        return {"total": 1, "processed": 0, "failed": 1, "error": str(exc)}


def _read_entry_bounded(archive: zipfile.ZipFile, info, limit: int) -> bytes:
    """Decompress at most ``limit`` + 1 bytes, ignoring a forged header size."""

    with archive.open(info, "r") as handle:
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise ValueError("entry exceeds its expanded-byte budget")
    return data


def _extract_entry_path(archive: zipfile.ZipFile, info, limit: int) -> tuple[str, int]:
    """Write one zip entry to a bounded temp file without buffering it twice."""
    fd, path = tempfile.mkstemp(prefix="gallery-zip-")
    written = 0
    try:
        with os.fdopen(fd, "wb") as out, archive.open(info, "r") as source:
            while True:
                chunk = source.read(1024 * 1024)
                if not chunk:
                    break
                written += len(chunk)
                if written > limit:
                    raise ValueError("entry exceeds its expanded-byte budget")
                out.write(chunk)
        return path, written
    except Exception:
        try:
            os.unlink(path)
        except OSError:
            pass
        raise


def _process_zip(client, bucket: str, job, tmp_path: str) -> dict:
    items: list[GraduationGalleryItem] = []
    failed = 0
    total = 0
    error = ""
    expanded_bytes = 0
    last_touch = time.monotonic()
    try:
        archive = zipfile.ZipFile(tmp_path)
    except zipfile.BadZipFile:
        return {"total": 0, "processed": 0, "failed": 0, "error": str(_("The zip file could not be read."))}
    with archive:
        for info, base in _iter_zip_entries(archive):
            total += 1
            kind = gg.classify_upload(base, "")
            if kind not in ("image", "video"):
                failed += 1
                continue
            limit = gg.MAX_SINGLE_IMAGE_BYTES if kind == "image" else gg.MAX_SINGLE_VIDEO_BYTES
            if info.file_size > limit:
                failed += 1
                continue
            # Enforce the aggregate decompressed budget before reading anything.
            if expanded_bytes + max(0, info.file_size) > gg.MAX_ZIP_EXPANDED_BYTES:
                failed += 1
                error = str(_("The archive exceeds the expanded-size budget; remaining files were skipped."))
                break
            try:
                if kind == "video":
                    entry_path, entry_size = _extract_entry_path(archive, info, limit)
                else:
                    raw = _read_entry_bounded(archive, info, limit)
                    entry_path, entry_size = None, len(raw)
            except (ValueError, OSError, RuntimeError, zipfile.BadZipFile):
                failed += 1
                continue
            if expanded_bytes + entry_size > gg.MAX_ZIP_EXPANDED_BYTES:
                if entry_path:
                    try:
                        os.unlink(entry_path)
                    except OSError:
                        pass
                failed += 1
                error = str(_("The archive exceeds the expanded-size budget; remaining files were skipped."))
                break
            expanded_bytes += entry_size
            try:
                if kind == "image":
                    items.append(_upload_image(client, bucket, job, base, raw))
                else:
                    items.append(
                        _upload_video_path(client, bucket, job, base, entry_path, entry_size)
                    )
            except (ValueError, OSError):
                failed += 1
            finally:
                if entry_path:
                    try:
                        os.unlink(entry_path)
                    except OSError:
                        pass
            if len(items) >= _CHUNK:
                GraduationGalleryItem.objects.bulk_create(items, batch_size=_CHUNK, ignore_conflicts=True)
                items = []
                job.save(update_fields=["updated_at"])
                last_touch = time.monotonic()
            elif time.monotonic() - last_touch >= _HEARTBEAT_SECONDS:
                job.save(update_fields=["updated_at"])
                last_touch = time.monotonic()
    if items:
        GraduationGalleryItem.objects.bulk_create(items, batch_size=_CHUNK, ignore_conflicts=True)
    processed = total - failed
    if processed and failed and not error:
        error = str(_("Some files were skipped because they are not supported images or videos."))
    return {"total": total, "processed": processed, "failed": failed, "error": error}
