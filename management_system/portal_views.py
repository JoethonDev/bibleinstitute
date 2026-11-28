"""Student download-app page, banner strip, and their admin-only manage pages."""

from __future__ import annotations

import logging
import zipfile

from django import forms
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST

from .announcements import AnnouncementError, clean_announcement_action
from .direct_uploads import DirectUploadError, finalize_direct_upload
from .mobile_versioning import MAX_VERSION_CODE, is_valid_update_url, normalize_platform
from .models import DirectUploadAuthorization, MobileAppRelease, MobileAppUpdatePolicy, MobileDownloadPolicy, MobilePushSettings, StudentBanner
from .models import StudentMode
from .student_experience.mode import resolve_student_mode
from .student_experience.render import render_student_page
from .storage_coordination import assert_storage_namespace_available, guarded_storage_write, lock_storage_namespace
from .utils.decorators import (
    capability_required,
    can_manage_announcements,
    can_manage_releases,
    has_active_role,
)
from .utils.helpers import generate_breadcrumb, pagination_query_string, render_page
from .utils.storage_operations import get_r2_client
from .utils.validators import parse_bool

APK_MAX_BYTES = 500 * 1024 * 1024
APK_PREFIX = "app-releases"

logger = logging.getLogger(__name__)


def _delete_orphan_apk(client, bucket: str, key: str) -> None:
    """Remove only the just-uploaded object after a failed release insert."""

    try:
        client.delete_object(Bucket=bucket, Key=key)
    except Exception:
        # Cleanup failure must stay observable without hiding the original error.
        logger.warning(
            "apk orphan cleanup failed",
            extra={"event": "apk_orphan_cleanup_failed", "apk_key": key},
            exc_info=True,
        )
APK_MIME_TYPES = {"application/vnd.android.package-archive", "application/octet-stream"}


class BannerForm(forms.ModelForm):
    class Meta:
        model = StudentBanner
        fields = ["title", "body", "severity", "action_label", "action_url"]
        widgets = {
            "title": forms.TextInput(attrs={"class": "aw-input", "required": True, "maxlength": 200}),
            "body": forms.Textarea(attrs={"class": "aw-textarea", "required": True, "rows": 3, "maxlength": 500}),
            "severity": forms.Select(attrs={"class": "aw-select"}),
            "action_label": forms.TextInput(attrs={"class": "aw-input", "maxlength": 80}),
            "action_url": forms.TextInput(attrs={"class": "aw-input", "maxlength": 2048}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["title"].label = _("Title")
        self.fields["body"].label = _("Message")
        self.fields["severity"].label = _("Severity")
        self.fields["action_label"].label = _("Button label (optional)")
        self.fields["action_url"].label = _("Button link (optional)")

    def clean(self):
        cleaned = super().clean() or {}
        try:
            label, url = clean_announcement_action(
                cleaned.get("action_label"), cleaned.get("action_url")
            )
        except AnnouncementError as exc:
            raise forms.ValidationError(str(exc))
        cleaned["action_label"] = label
        cleaned["action_url"] = url
        return cleaned


def _validate_apk(upload) -> None:
    """Raise a translated message when the uploaded build is not an APK."""
    name = (getattr(upload, "name", "") or "").lower()
    if not name.endswith(".apk"):
        raise ValueError(_("Only .apk files are allowed."))
    content_type = (getattr(upload, "content_type", "") or "").split(";")[0].strip().lower()
    if content_type and content_type not in APK_MIME_TYPES:
        raise ValueError(_("Unexpected file type. Upload the Android .apk build."))
    if (getattr(upload, "size", 0) or 0) > APK_MAX_BYTES:
        raise ValueError(_("The app file must be 500 MB or smaller."))
    header = upload.read(4)
    try:
        upload.seek(0)
    except (AttributeError, OSError):
        pass
    if header[:2] != b"PK":
        raise ValueError(_("The file is not a valid Android package."))
    # A PK signature only proves "zip". An Android package always carries a
    # manifest and at least one classes*.dex entry.
    try:
        with zipfile.ZipFile(upload) as archive:
            names = set(archive.namelist())
    except (zipfile.BadZipFile, OSError, ValueError):
        raise ValueError(_("The file is not a valid Android package.")) from None
    finally:
        try:
            upload.seek(0)
        except (AttributeError, OSError):
            pass
    has_dex = any(
        name.startswith("classes") and name.endswith(".dex") for name in names
    )
    if "AndroidManifest.xml" not in names or not has_dex:
        raise ValueError(_("The file is not a valid Android package."))


def _safe_version(value: str) -> str:
    slug = "".join(ch if (ch.isalnum() or ch in ("-", "_", ".")) else "-" for ch in (value or "").strip())
    while "--" in slug:
        slug = slug.replace("--", "-")
    return slug.strip("-.") or "app"


@login_required
def download_app(request):
    release = MobileAppRelease.objects.order_by("-version_code", "-pk").first()
    if resolve_student_mode(request) == StudentMode.NEW:
        return render_student_page(
            request,
            page="download-app",
            template="student_next/download_app.html",
            context={"release": release},
        )
    return render(request, "download_app.html", {
        "release": release,
        "show_offline_library": has_active_role(request.user, ("student",)),
    })


@login_required
def download_app_file(request):
    release = MobileAppRelease.objects.order_by("-version_code", "-pk").first()
    if release is None:
        raise Http404
    bucket = getattr(settings, "R2_BUCKET_NAME", "") or ""
    client = get_r2_client()
    if not bucket or client is None:
        raise Http404
    filename = f"BibleInstituteApp-{_safe_version(release.version_name)}.apk"
    try:
        url = client.generate_presigned_url(
            "get_object",
            Params={
                "Bucket": bucket,
                "Key": release.apk_key,
                "ResponseContentDisposition": f'attachment; filename="{filename}"',
            },
            ExpiresIn=3600,
        )
    except Exception:
        raise Http404
    return redirect(url)


def _parse_policy_code(value) -> int | None:
    try:
        code = int((value or "").strip() or 0)
    except (TypeError, ValueError, AttributeError):
        return None
    if code < 0 or code > MAX_VERSION_CODE:
        return None
    return code


def _save_update_policy(request):
    """Validate and save one platform policy from the release-manage form."""
    platform = normalize_platform(request.POST.get("policy_platform"))
    if platform is None:
        messages.error(request, _("Choose a valid platform for the update policy."))
        return redirect("app-release-manage")
    try:
        is_enabled = parse_bool(request.POST.get(f"policy_{platform}_enabled"), text=True)
    except ValueError:
        messages.error(request, _("Invalid request format."))
        return redirect("app-release-manage")
    min_code = _parse_policy_code(request.POST.get(f"policy_{platform}_min_code"))
    latest_code = _parse_policy_code(request.POST.get(f"policy_{platform}_latest_code"))
    min_name = (request.POST.get(f"policy_{platform}_min_name") or "").strip()[:50]
    latest_name = (request.POST.get(f"policy_{platform}_latest_name") or "").strip()[:50]
    update_url = (request.POST.get(f"policy_{platform}_update_url") or "").strip()[:2048]
    if min_code is None or latest_code is None:
        messages.error(request, _("Version codes must be zero or a positive number."))
        return redirect("app-release-manage")
    if latest_code < min_code:
        messages.error(request, _("The latest version must be at or above the minimum version."))
        return redirect("app-release-manage")
    if is_enabled and (min_code > 0 or latest_code > 0):
        if not update_url or not is_valid_update_url(update_url):
            messages.error(request, _("A valid https update link is required when versioning is enabled."))
            return redirect("app-release-manage")
    elif update_url and not is_valid_update_url(update_url):
        messages.error(request, _("The update link must be a valid https URL."))
        return redirect("app-release-manage")
    policy, _created = MobileAppUpdatePolicy.objects.get_or_create(platform=platform)
    policy.is_enabled = is_enabled
    policy.min_version_code = min_code
    policy.latest_version_code = latest_code
    policy.min_version_name = min_name
    policy.latest_version_name = latest_name
    policy.update_url = update_url
    policy.updated_by = request.user if getattr(request.user, "is_authenticated", False) else None
    try:
        policy.full_clean()
    except Exception as exc:
        messages.error(request, str(exc))
        return redirect("app-release-manage")
    policy.save()
    messages.success(request, _("Update policy for %(platform)s saved.") % {"platform": platform})
    return redirect("app-release-manage")


def _save_download_policy(request):
    """Save the in-app vs on-device download master switches."""
    policy = MobileDownloadPolicy.load()
    try:
        policy.in_app_download_enabled = parse_bool(
            request.POST.get("in_app_download_enabled"), text=True
        )
        policy.device_download_enabled = parse_bool(
            request.POST.get("device_download_enabled"), text=True
        )
    except ValueError:
        messages.error(request, _("Invalid request format."))
        return redirect("app-release-manage")
    policy.updated_by = request.user if getattr(request.user, "is_authenticated", False) else None
    policy.save()
    messages.success(request, _("Download policy saved."))
    return redirect("app-release-manage")


def _save_push_policy(request):
    """Save the Expo mobile push master switch."""
    push_settings = MobilePushSettings.load()
    try:
        push_settings.expo_push_enabled = parse_bool(
            request.POST.get("expo_push_enabled"), text=True
        )
    except ValueError:
        messages.error(request, _("Invalid request format."))
        return redirect("app-release-manage")
    push_settings.updated_by = request.user if getattr(request.user, "is_authenticated", False) else None
    push_settings.save()
    messages.success(
        request,
        _("Expo mobile push enabled.") if push_settings.expo_push_enabled else _("Expo mobile push disabled."),
    )
    return redirect("app-release-manage")


@capability_required(can_manage_releases)
def app_release_manage(request):
    if request.method == "POST":
        if request.POST.get("policy_platform"):
            return _save_update_policy(request)
        if request.POST.get("download_policy"):
            return _save_download_policy(request)
        if request.POST.get("push_policy"):
            return _save_push_policy(request)
        version_name = (request.POST.get("version_name") or "").strip()[:50]
        release_notes = (request.POST.get("release_notes") or "").strip()[:2000]
        try:
            version_code = int(request.POST.get("version_code") or 0)
        except (TypeError, ValueError):
            version_code = 0
        upload_token = (request.POST.get("direct_upload_token_apk") or "").strip()
        request.session["app_release_draft"] = {
            "version_name": version_name,
            "version_code": request.POST.get("version_code") or "",
            "release_notes": release_notes,
        }

        def release_failed(message):
            messages.error(request, message)
            return redirect(f"{reverse('app-release-manage')}?new=1")

        if not version_name or version_code <= 0:
            return release_failed(_("Version name and a positive version code are required."))
        if MobileAppRelease.objects.filter(version_code=version_code).exists():
            return release_failed(_("This version code is already published."))
        if not upload_token:
            return release_failed(_("Choose the .apk file to publish."))
        bucket = getattr(settings, "R2_BUCKET_NAME", "") or ""
        client = get_r2_client()
        if not bucket or client is None:
            return release_failed(_("Storage is not configured."))
        try:
            finalized = finalize_direct_upload(
                actor=request.user,
                token=upload_token,
                validator=_validate_apk,
                expected_purpose=DirectUploadAuthorization.Purpose.APK,
                final_folder=APK_PREFIX,
            )
        except DirectUploadError as exc:
            return release_failed(exc.message)
        except ValueError as exc:
            return release_failed(str(exc))
        key = finalized.key
        try:
            with transaction.atomic():
                lock_storage_namespace(APK_PREFIX)
                assert_storage_namespace_available(APK_PREFIX)
                MobileAppRelease.objects.create(
                    version_name=version_name,
                    version_code=version_code,
                    apk_key=key,
                    file_size=finalized.size,
                    release_notes=release_notes,
                    uploaded_by=request.user,
                )
        except IntegrityError:
            # A concurrent publish won the unique version code after the
            # pre-check; remove only this attempt's object and keep the old build.
            _delete_orphan_apk(client, bucket, key)
            return release_failed(_("This version code is already published."))
        except ValidationError as exc:
            _delete_orphan_apk(client, bucket, key)
            return release_failed(str(exc))
        except Exception:
            logger.exception(
                "app release save failed",
                extra={"event": "app_release_save_failed", "apk_key": key},
            )
            _delete_orphan_apk(client, bucket, key)
            return release_failed(_("The release could not be saved. Please retry."))
        request.session.pop("app_release_draft", None)
        messages.success(request, _("App version %(version)s published.") % {"version": version_name})
        return redirect("app-release-manage")
    releases_page_obj = Paginator(
        MobileAppRelease.objects.order_by("-version_code", "-pk"),
        25,
    ).get_page(request.GET.get("page", 1))
    policies = {}
    for platform in ("android", "ios"):
        policies[platform], _created = MobileAppUpdatePolicy.objects.get_or_create(platform=platform)

    # Drawer fragment: the publish form for the shared peek drawer. A direct
    # browser hit returns to the page instead of rendering a bare fragment.
    if request.GET.get("fragment") == "form":
        if request.headers.get("HX-Request") != "true":
            return redirect("app-release-manage")
        return render(request, "partials/drawer/app_release_form.html")

    release_draft = request.session.pop("app_release_draft", None)
    return render_page(request, "app_release_manage.html", "partials/app_release_manage_content.html", {
        "releases_page_obj": releases_page_obj,
        "release_draft": release_draft,
        "update_policies": policies,
        "download_policy": MobileDownloadPolicy.load(),
        "push_settings": MobilePushSettings.load(),
        "expo_token_configured": bool(getattr(settings, "EXPO_PUSH_ACCESS_TOKEN", "").strip()),
        # The inline card is the no-JS path (?new=1); the normal path opens the
        # shared drawer instead.
        "show_form": request.GET.get("new") == "1" or bool(release_draft),
        "pagination_query": pagination_query_string(request),
        "pagination_aria_label": _("Page navigation"),
        "breadcrumb_items": generate_breadcrumb([
            (_("Admin"), reverse("admin-panel")),
            (_("App Releases"), None),
        ]),
    })


@capability_required(can_manage_releases)
@require_POST
def app_release_delete(request, release_id: int):
    try:
        with guarded_storage_write(APK_PREFIX):
            release = get_object_or_404(MobileAppRelease, pk=release_id)
            key = release.apk_key
            shared = MobileAppRelease.objects.filter(apk_key=key).exclude(pk=release.pk).exists()
            if key and not shared:
                client = get_r2_client()
                bucket = getattr(settings, "R2_BUCKET_NAME", "") or ""
                if client is None or not bucket:
                    raise ValidationError(
                        _("Storage is not configured; the release was kept.")
                    )
                client.delete_object(Bucket=bucket, Key=key)
            # The object is gone before the row: a provider failure keeps the
            # release row and can be retried; even the last release is removed.
            release.delete()
    except ValidationError as exc:
        messages.error(request, str(exc))
        return redirect("app-release-manage")
    except Exception:  # noqa: BLE001 - provider boundary
        messages.error(
            request,
            _("The build file could not be deleted. The release was kept; try again."),
        )
        return redirect("app-release-manage")
    messages.success(request, _("App release deleted."))
    return redirect("app-release-manage")


@capability_required(can_manage_announcements)
def banner_manage(request):
    if request.method == "POST":
        form = BannerForm(request.POST)
        if form.is_valid():
            form.save()
            messages.success(request, _("Banner published."))
            return redirect("banner-manage")
        # Keep the bound values and every field/nonfield error on the page.
    else:
        form = BannerForm()

    # Drawer fragment: the publish form for the shared peek drawer. A direct
    # browser hit returns to the page instead of rendering a bare fragment.
    if request.GET.get("fragment") == "form":
        if request.headers.get("HX-Request") != "true":
            return redirect("banner-manage")
        return render(request, "partials/drawer/banner_form.html", {"form": form})

    page_obj = Paginator(
        StudentBanner.objects.order_by("-created_at", "-pk"),
        25,
    ).get_page(request.GET.get("page", 1))
    return render_page(request, "banner_manage.html", "partials/banner_manage_content.html", {
        "page_obj": page_obj,
        "pagination_query": pagination_query_string(request),
        "pagination_aria_label": _("Page navigation"),
        "form": form,
        # The inline card is the no-JS path (?new=1) and the error path; the
        # normal path opens the shared drawer instead.
        "show_form": request.method == "POST" or request.GET.get("new") == "1",
        "breadcrumb_items": generate_breadcrumb([
            (_("Admin"), reverse("admin-panel")),
            (_("Banners"), None),
        ]),
    })


@capability_required(can_manage_announcements)
@require_POST
def banner_toggle(request, banner_id: int):
    banner = get_object_or_404(StudentBanner, pk=banner_id)
    banner.is_active = not banner.is_active
    banner.save(update_fields=["is_active"])
    messages.success(request, _("Banner updated."))
    return redirect("banner-manage")


@capability_required(can_manage_announcements)
@require_POST
def banner_delete(request, banner_id: int):
    get_object_or_404(StudentBanner, pk=banner_id).delete()
    messages.success(request, _("Banner deleted."))
    return redirect("banner-manage")
