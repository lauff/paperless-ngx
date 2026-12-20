"""URLs of the OneDrive adapter, mounted under ``/api/sources/onedrive/``."""

from django.urls import path

from sources_onedrive.views import webhook

app_name = "sources_onedrive"

urlpatterns = [
    path("webhook/", webhook, name="webhook"),
]
