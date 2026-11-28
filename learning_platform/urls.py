"""
URL configuration for learning_platform project.

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/5.1/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""
from django.contrib import admin
from django.urls import path, include
from django.conf.urls.i18n import i18n_patterns
from django.views.i18n import JavaScriptCatalog
from django.views.generic import RedirectView
from django.templatetags.static import static
from management_system.telegram_views import telegram_webhook
from management_system import error_views, pwa_views
from management_system.views import healthz

urlpatterns = [
    path("favicon.ico", RedirectView.as_view(url=static("login-logo.png"), permanent=False)),
    path("manifest.webmanifest", pwa_views.pwa_manifest, name="pwa-manifest"),
    path("service-worker.js", pwa_views.pwa_service_worker, name="pwa-service-worker"),
    # Unprefixed on purpose: the deploy health gate must not depend on a
    # language redirect or a public page that answers without a query.
    path("healthz/", healthz, name="healthz"),
    path('admin/', admin.site.urls),
    path("i18n/", include("django.conf.urls.i18n")),
    path(
        "api/mobile/v1/",
        include(("management_system.mobile_urls", "mobile-v1"), namespace="mobile-v1"),
    ),
    path("api/automation/", include("management_system.automation_urls")),
    path("api/telegram/webhook/", telegram_webhook, name="telegram-webhook"),
    
]

urlpatterns += i18n_patterns(
    path('', include('management_system.urls')),
    # Language-specific JavaScript catalogue: the unprefixed /jsi18n/ resolved
    # its language from the session cookie, so an English page served Arabic
    # gettext strings. The prefixed route follows the page language.
    path(
        "jsi18n/",
        JavaScriptCatalog.as_view(domain="django", packages=["management_system"]),
        name="javascript-catalog",
    ),
    # prefix_default_language=False
)

handler400 = error_views.bad_request
handler403 = error_views.permission_denied
handler404 = error_views.not_found
handler500 = error_views.server_error
