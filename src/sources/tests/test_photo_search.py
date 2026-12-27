"""Finding photos among the images that are already indexed (#217)."""

from __future__ import annotations

import io
from typing import TYPE_CHECKING
from unittest import mock

import pytest
from django.contrib.auth.models import Permission
from django.contrib.auth.models import User
from PIL import Image
from rest_framework.test import APIClient

from documents.models import Document
from paperless_testing.factories import DocumentFactory
from sources import photo_search
from sources import photos
from sources import tasks
from sources.exceptions import SourceUnavailable
from sources.exceptions import Throttled
from sources.models import DocumentLocation
from sources.models import IgnoredItem
from sources.models import PhotoCheck
from sources.models import PhotoCheckExemption
from sources.models import PhotoSearch
from sources.models import SourceDrive
from sources.tests.test_photos import camera_exif

if TYPE_CHECKING:
    from typing import Any

    from sources.testing.cloud import Cloud
    from sources.testing.cloud import CloudAdapter

SEARCH = "/api/sources/photos/search/"
PHOTOS = "/api/sources/photos/"
LETTER = "This letter has quite a few words, so it is no photo. " * 3


def picture(fmt: str = "JPEG", *, camera: bool = True, noise: bool = False) -> bytes:
    size = (2000, 1500)
    image = (
        Image.effect_noise(size, 90).convert("RGB")
        if noise
        else Image.linear_gradient("L").resize(size).convert("RGB")
    )
    out = io.BytesIO()
    image.save(out, fmt, **({"exif": camera_exif()} if camera else {}))
    return out.getvalue()


PHOTO = picture()
PLAIN = picture(camera=False)


class Counting(io.BytesIO):
    """Counts how much is read of a file."""

    total = 0

    def read(self, size: int | None = -1) -> bytes:
        data = super().read(size)
        Counting.total += len(data)
        return data


class TestSignalsOfStream:
    def signals(self, name: str, data: bytes) -> tuple[int, list[str], int]:
        Counting.total = 0
        score, signals = photos.signals_of_stream(name, Counting(data))
        return score, signals, Counting.total

    def test_reads_only_the_start_of_a_jpeg(self) -> None:
        data = picture(noise=True)
        assert len(data) > 1024 * 1024
        score, signals, read = self.signals("a.JPG", data)
        assert score == 4
        assert signals == ["camera", "exposure", "camera_ratio"]
        assert read == 256 * 1024

    @pytest.mark.parametrize("fmt", ["PNG", "TIFF", "WEBP"])
    def test_other_formats(self, fmt: str) -> None:
        score, signals, _ = self.signals(f"a.{fmt.lower()}", picture(fmt))
        assert "camera" in signals
        assert score >= photos.SUSPECT_SCORE

    def test_reads_only_the_start_of_a_png_without_camera_data(self) -> None:
        data = picture("PNG", camera=False, noise=True)
        score, _, read = self.signals("a.png", data)
        assert score < photos.SUSPECT_SCORE
        assert read == 256 * 1024 < len(data)

    def test_photo_with_a_second_picture(self) -> None:
        """MPO, as phones write it."""
        out = io.BytesIO()
        first = Image.effect_noise((2000, 1500), 90).convert("RGB")
        first.save(
            out,
            "MPO",
            save_all=True,
            append_images=[first.copy()],
            exif=camera_exif(),
        )
        score, _, read = self.signals("a.jpg", out.getvalue())
        assert score >= photos.SUSPECT_SCORE
        assert read == 256 * 1024

    def test_nothing_to_read(self) -> None:
        assert self.signals("a.gif", b"GIF") == (0, [], 0)

    def test_broken(self) -> None:
        with pytest.raises(photos.UnreadableImage):
            self.signals("a.jpg", b"no image")


@pytest.fixture(autouse=True)
def _tasks(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tasks.sync_drive, "apply_async", mock.Mock())
    monkeypatch.setattr(tasks.ignore_files, "delay", tasks.ignore_files)


@pytest.fixture(autouse=True)
def queued(monkeypatch: pytest.MonkeyPatch) -> mock.Mock:
    delay = mock.Mock()
    monkeypatch.setattr(tasks.search_photos, "delay", delay)
    return delay


@pytest.fixture
def client(admin_user: User) -> APIClient:
    client = APIClient()
    client.force_authenticate(admin_user)
    return client


@pytest.fixture
def opened(cloud: Cloud, cloud_adapter: type[CloudAdapter], monkeypatch) -> list[str]:
    """Paths of the files that were read."""
    paths: list[str] = []
    original = cloud_adapter.open_stream

    def open_stream(self, item):
        paths.append(item.path)
        return original(self, item)

    monkeypatch.setattr(cloud_adapter, "open_stream", open_stream)
    return paths


def indexed(
    source: Cloud,
    path: str,
    data: bytes,
    *,
    text: str = "",
    **kwargs: Any,
) -> Document:
    """An indexed file; ``text``: what was recognized in it."""
    document = source.indexed(path, data, **kwargs)
    Document.objects.filter(pk=document.pk).update(content=text)
    return document


def search() -> str:
    photo_search.start()
    return photo_search.run()


def found(group: str) -> list[str]:
    return [location.path for location in photo_search.findings(group)]


class TestSearch:
    def test_groups(self, cloud: Cloud, opened: list[str]) -> None:
        indexed(cloud, "/beach.jpg", PHOTO, text="")
        indexed(cloud, "/receipt.jpg", PHOTO + b"1", text=LETTER)
        indexed(cloud, "/messenger.jpg", PLAIN, text="abc")
        indexed(cloud, "/scan.jpg", PLAIN + b"1", text=LETTER)
        indexed(cloud, "/letter.pdf", b"pdf", text="")
        DocumentFactory(filename="stored.jpg")
        assert search() == photo_search.FINISHED
        assert found("photo") == ["/beach.jpg"]
        assert found("text") == ["/receipt.jpg"]
        assert found("other") == ["/messenger.jpg"]
        assert "/letter.pdf" not in opened
        state = photo_search.progress()
        assert (state.running, state.checked, state.remaining) == (False, 4, 0)
        assert state.finished_at is not None
        # It only looks: nothing was changed
        assert Document.objects.count() == 6
        assert not IgnoredItem.objects.exists()

    def test_scan_without_text_is_not_suggested(self, cloud: Cloud) -> None:
        out = io.BytesIO()
        Image.new("L", (1414, 1000)).save(out, "JPEG", dpi=(300, 300))
        indexed(cloud, "/handwritten.jpg", out.getvalue(), text="")
        search()
        assert not any(found(group) for group in photo_search.Group.values)

    def test_text_of_the_newest_version_counts(self, cloud: Cloud) -> None:
        document = indexed(cloud, "/a.jpg", PHOTO, text="")
        DocumentFactory(root_document=document, filename=None, content=LETTER)
        search()
        assert found("text") == ["/a.jpg"]

    def test_reads_an_image_again_only_after_a_change(
        self,
        cloud: Cloud,
        opened: list[str],
    ) -> None:
        document = indexed(cloud, "/a.jpg", PHOTO, text="")
        search()
        search()
        assert opened == ["/a.jpg"]
        DocumentLocation.objects.filter(document=document).update(sha256="new")
        assert found("photo") == []  # the old result says nothing any more
        search()
        assert opened == ["/a.jpg"] * 2
        assert found("photo") == ["/a.jpg"]

    def test_goes_on_after_the_time_budget(
        self,
        cloud: Cloud,
        opened: list[str],
        monkeypatch: pytest.MonkeyPatch,
        queued: mock.Mock,
    ) -> None:
        for n in range(3):
            indexed(cloud, f"/{n}.jpg", PHOTO + b"%d" % n, text="")
        photo_search.start()
        # deadline, then one look at the clock before each image
        clock = mock.Mock(side_effect=[0, 1, 2, 1000])
        monkeypatch.setattr(photo_search.time, "monotonic", clock)
        queued.reset_mock()
        assert tasks.search_photos() == photo_search.CONTINUE
        queued.assert_called_once()
        state = photo_search.progress()
        assert (state.running, state.checked, state.remaining) == (True, 2, 1)
        monkeypatch.undo()
        assert photo_search.run() == photo_search.FINISHED
        assert PhotoCheck.objects.count() == 3

    def test_unreadable_and_missing_files_do_not_stop_it(self, cloud: Cloud) -> None:
        indexed(cloud, "/broken.jpg", b"broken", text="")
        indexed(cloud, "/gone.jpg", b"gone", text="")
        cloud.backend.delete("/gone.jpg")
        indexed(cloud, "/ok.jpg", PHOTO, text="")
        assert search() == photo_search.FINISHED
        state = photo_search.progress()
        assert (state.checked, state.failed) == (1, 2)
        assert found("photo") == ["/ok.jpg"]

    @pytest.mark.parametrize(
        ("error", "seconds"),
        [(SourceUnavailable("offline"), 300), (Throttled(900), 900)],
    )
    def test_source_that_cannot_be_reached_waits(
        self,
        cloud: Cloud,
        cloud_adapter: type[CloudAdapter],
        monkeypatch: pytest.MonkeyPatch,
        error: Exception,
        seconds: int,
    ) -> None:
        from django.utils import timezone

        from sources.testing.cloud import Cloud as CloudSource

        other = CloudSource(cloud.capture, "Other")
        indexed(cloud, "/a.jpg", PHOTO, text="")
        indexed(other, "/b.jpg", PHOTO, text="")
        original = cloud_adapter.open_stream

        def open_stream(self, item):
            if self.drive.pk == cloud.drive.pk:
                raise error
            return original(self, item)

        monkeypatch.setattr(cloud_adapter, "open_stream", open_stream)
        search()
        assert found("photo") == ["/b.jpg"]
        state = photo_search.progress()
        assert (state.running, state.remaining, state.waiting) == (
            True,
            1,
            ["Business"],
        )
        row = PhotoSearch.objects.get(drive=cloud.drive)
        pause = (row.not_before - timezone.now()).total_seconds()
        assert seconds - 10 < pause <= seconds
        assert not photo_search.due().exists()

        monkeypatch.setattr(cloud_adapter, "open_stream", original)
        PhotoSearch.objects.update(not_before=timezone.now())
        photo_search.run()
        assert found("photo") == ["/a.jpg", "/b.jpg"]
        assert not photo_search.progress().running

    def test_stop(self, cloud: Cloud, opened: list[str]) -> None:
        indexed(cloud, "/a.jpg", PHOTO, text="")
        photo_search.start()
        photo_search.stop()
        assert photo_search.run() == photo_search.FINISHED
        assert opened == []

    def test_stopped_while_an_image_is_read(
        self,
        cloud: Cloud,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        for n in range(3):
            indexed(cloud, f"/{n}.jpg", PHOTO + b"%d" % n, text="")
        photo_search.start()
        check = mock.Mock(side_effect=lambda *args: photo_search.stop())
        monkeypatch.setattr(photo_search, "_check", check)
        photo_search.run()
        check.assert_called_once()

    def test_starting_twice_does_not_begin_anew(self, cloud: Cloud) -> None:
        photo_search.start()
        PhotoSearch.objects.update(position=5, checked=3)
        photo_search.start()
        assert PhotoSearch.objects.get().checked == 3

    def test_only_one_at_a_time(self, cloud: Cloud) -> None:
        with mock.patch("sources.photo_search.FileLock") as lock:
            lock.return_value.acquire.side_effect = photo_search.Timeout("x")
            assert photo_search.run() == photo_search.BUSY

    def test_inactive_sources_are_left_out(self, cloud: Cloud) -> None:
        SourceDrive.objects.update(active=False)
        photo_search.start()
        assert not PhotoSearch.objects.exists()

    def test_periodic_run_resumes(self, cloud: Cloud, queued: mock.Mock) -> None:
        with mock.patch.object(tasks.feed_backlog, "delay"):
            tasks.sync_all_drives()
            queued.assert_not_called()
            photo_search.start()
            queued.reset_mock()
            tasks.sync_all_drives()
            queued.assert_called_once()

    def test_disabled(self, cloud: Cloud, settings) -> None:
        settings.SOURCES_ENABLED = False
        assert tasks.search_photos() == "disabled"


class TestApi:
    def test_search(self, cloud: Cloud, client: APIClient, queued: mock.Mock) -> None:
        indexed(cloud, "/a.jpg", PHOTO, text="")
        data = client.get(SEARCH).data
        assert (data["running"], data["started_at"]) == (False, None)
        data = client.post(SEARCH).data
        assert (data["running"], data["remaining"]) == (True, 1)
        queued.assert_called_once()
        photo_search.run()
        data = client.get(SEARCH).data
        assert data["found"] == {"photo": 1, "text": 0, "other": 0}
        client.post(SEARCH)
        assert client.delete(SEARCH).data["running"] is False

    def test_not_if_syncing_is_off(self, cloud: Cloud, client, settings) -> None:
        settings.SOURCES_ENABLED = False
        assert client.post(SEARCH).status_code == 409

    def test_ignore_and_keep(
        self,
        cloud: Cloud,
        client: APIClient,
        opened: list[str],
    ) -> None:
        cloud.set_mode("move_rename_delete")
        documents = [
            indexed(cloud, f"/{n}.jpg", PHOTO + b"%d" % n, text="") for n in range(3)
        ]
        scan = indexed(cloud, "/scan.jpg", PLAIN, text=LETTER)
        search()
        data = client.get(PHOTOS, {"group": "photo"}).data
        assert data["count"] == 3
        assert data["results"][0] == {
            "document": documents[0].pk,
            "title": documents[0].title,
            "drive_name": "Business",
            "path": "/0.jpg",
            "words": 0,
        }
        with cloud.capture(execute=True):
            response = client.post(
                PHOTOS,
                # Only suggested images count
                {"ignore": [documents[0].pk, scan.pk], "keep": [documents[1].pk]},
                format="json",
            )
        assert response.data == {"ignored": 1, "kept": 1}
        assert IgnoredItem.objects.get().reason == "heuristic"
        assert set(Document.objects.values_list("pk", flat=True)) == {
            documents[1].pk,
            documents[2].pk,
            scan.pk,
        }
        # No file is deleted, also if the trash is emptied
        cloud.empty_trash(documents[0])
        cloud.work()
        assert len(cloud.paths) == 4
        # Neither the ignored nor the kept one is suggested again
        search()
        assert found("photo") == ["/2.jpg"]
        assert len(opened) == 4

    def test_restored_photo_is_not_suggested_again(
        self,
        cloud: Cloud,
        client: APIClient,
    ) -> None:
        document = indexed(cloud, "/a.jpg", PHOTO, text="")
        search()
        with cloud.capture(execute=True):
            client.post(PHOTOS, {"ignore": [document.pk]}, format="json")
        cloud.restore(document)
        assert PhotoCheckExemption.objects.count() == 1
        search()
        assert found("photo") == []

    @pytest.mark.parametrize("data", [{"ignore": [1], "keep": [1]}, {"ignore": ["x"]}])
    def test_invalid(self, client: APIClient, db: None, data: dict) -> None:
        assert client.post(PHOTOS, data, format="json").status_code == 400

    def test_unknown_group(self, client: APIClient, db: None) -> None:
        assert client.get(PHOTOS, {"group": "x"}).status_code == 400

    def test_permissions(self, cloud: Cloud) -> None:
        staff = User.objects.create_user("staff", is_staff=True)
        client = APIClient()
        client.force_authenticate(staff)
        own = indexed(cloud, "/own.jpg", PHOTO, text="", owner=staff)
        other = indexed(
            cloud,
            "/other.jpg",
            PHOTO + b"1",
            text="",
            owner=User.objects.create_user("other"),
        )
        search()
        assert client.get(PHOTOS).data["count"] == 0
        for name in ("view_document", "change_document", "delete_document"):
            staff.user_permissions.add(Permission.objects.get(codename=name))
        client.force_authenticate(User.objects.get(pk=staff.pk))
        data = client.get(PHOTOS).data
        assert [entry["document"] for entry in data["results"]] == [own.pk]
        assert client.get(SEARCH).data["found"]["photo"] == 1
        response = client.post(PHOTOS, {"ignore": [other.pk]}, format="json")
        assert response.data == {"ignored": 0, "kept": 0}

    def test_only_admins(self, db: None) -> None:
        client = APIClient()
        client.force_authenticate(User.objects.create_user("user"))
        for url in (SEARCH, PHOTOS):
            assert client.get(url).status_code == 403
            assert client.post(url).status_code == 403
