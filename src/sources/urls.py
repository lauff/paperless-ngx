"""URLs of the sources app, mounted under ``/api/sources/``."""

from django.urls import path

from sources.views import SourcesStatusView

app_name = "sources"

urlpatterns = [
    path("status/", SourcesStatusView.as_view(), name="status"),
]
