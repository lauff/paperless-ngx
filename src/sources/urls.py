"""URLs of the sources app, mounted under ``/api/sources/``."""

from django.urls import include
from django.urls import path
from rest_framework.routers import SimpleRouter

from sources.views import AdapterTypesView
from sources.views import DeletedFileRetryView
from sources.views import DocumentSourcesView
from sources.views import DocumentStoragePathView
from sources.views import DriveFilterOptionsView
from sources.views import FileChangeViewSet
from sources.views import FileDeletionViewSet
from sources.views import FilenameDatesPreviewView
from sources.views import FilenameDatesView
from sources.views import FileOperationRetryView
from sources.views import FoundPhotosView
from sources.views import IgnoredItemViewSet
from sources.views import IgnoreFilesPreviewView
from sources.views import IgnoreFilesView
from sources.views import IndexedDocumentsView
from sources.views import OAuthCallbackView
from sources.views import PathRuleViewSet
from sources.views import PhotoSearchView
from sources.views import SourceAccountViewSet
from sources.views import SourceDriveViewSet
from sources.views import SourcesStatusView
from sources.views import StorageMovePreviewView
from sources.views import StorageMoveView
from sources.views import StoragePathCheckPreviewView
from sources.views import StoragePathCheckView
from sources.views import StoragePathOrderView
from sources.views import StoragePathsView
from sources.views import StoragePathView

app_name = "sources"

router = SimpleRouter()
router.register("accounts", SourceAccountViewSet, basename="account")
router.register("drives", SourceDriveViewSet, basename="drive")
router.register("rules", PathRuleViewSet, basename="rule")
router.register("ignored", IgnoredItemViewSet, basename="ignored")
router.register("file-changes", FileChangeViewSet, basename="file-change")
router.register("file-deletions", FileDeletionViewSet, basename="file-deletion")

urlpatterns = [
    path("status/", SourcesStatusView.as_view(), name="status"),
    path("adapters/", AdapterTypesView.as_view(), name="adapters"),
    path(
        "filter-options/",
        DriveFilterOptionsView.as_view(),
        name="filter-options",
    ),
    path("oauth/callback/", OAuthCallbackView.as_view(), name="oauth-callback"),
    path(
        "documents/indexed/",
        IndexedDocumentsView.as_view(),
        name="documents-indexed",
    ),
    path(
        "documents/<int:document_id>/",
        DocumentSourcesView.as_view(),
        name="document",
    ),
    path(
        "documents/<int:document_id>/file-operation/retry/",
        FileOperationRetryView.as_view(),
        name="document-file-operation-retry",
    ),
    path(
        "documents/<int:document_id>/deleted-file/retry/",
        DeletedFileRetryView.as_view(),
        name="document-deleted-file-retry",
    ),
    path(
        "documents/<int:document_id>/storage-path/",
        DocumentStoragePathView.as_view(),
        name="document-storage-path",
    ),
    path("filename-dates/", FilenameDatesView.as_view(), name="filename-dates"),
    path(
        "filename-dates/preview/",
        FilenameDatesPreviewView.as_view(),
        name="filename-dates-preview",
    ),
    path("ignore-files/", IgnoreFilesView.as_view(), name="ignore-files"),
    path(
        "ignore-files/preview/",
        IgnoreFilesPreviewView.as_view(),
        name="ignore-files-preview",
    ),
    path("photos/", FoundPhotosView.as_view(), name="photos"),
    path("photos/search/", PhotoSearchView.as_view(), name="photo-search"),
    path("storage-moves/", StorageMoveView.as_view(), name="storage-moves"),
    path(
        "storage-moves/preview/",
        StorageMovePreviewView.as_view(),
        name="storage-moves-preview",
    ),
    path("storage-paths/", StoragePathsView.as_view(), name="storage-paths"),
    path(
        "storage-paths/order/",
        StoragePathOrderView.as_view(),
        name="storage-paths-order",
    ),
    path(
        "storage-path-checks/",
        StoragePathCheckView.as_view(),
        name="storage-path-checks",
    ),
    path(
        "storage-path-checks/preview/",
        StoragePathCheckPreviewView.as_view(),
        name="storage-path-checks-preview",
    ),
    path(
        "storage-paths/<int:pk>/",
        StoragePathView.as_view(),
        name="storage-path",
    ),
    path("onedrive/", include("sources_onedrive.urls")),
    path("agent/", include("sources_windows_agent.urls")),
    *router.urls,
]
