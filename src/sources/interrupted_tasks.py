"""Task list entries of tasks whose worker is gone (#185).

``PaperlessTask`` rows get their final status from Celery signals. If the
whole worker is killed (container restart, power loss), no signal is sent and
the entry would stay "started" forever. Killed pool processes (time limit, out
of memory) are not affected: the worker's main process reports those.

Only the entries shown in the task list are changed here, never a document or
the backlog.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from django.utils import timezone

from documents.models import PaperlessTask

if TYPE_CHECKING:
    from collections.abc import Collection

#: Seconds to wait for other Celery workers to report their running tasks.
INSPECT_TIMEOUT = 3.0

Status = PaperlessTask.Status


def close_requeued(task_ids: Collection[str]) -> int:
    """Close the entries of consumptions the backlog has taken back.

    The backlog handles these files itself (it retries them or lists them as
    problems), so there is nothing to do for the user: the entries are
    acknowledged, too. Entries that already have a result are left alone.
    """
    return PaperlessTask.objects.filter(
        task_id__in=task_ids,
        status__in=[Status.PENDING, Status.STARTED],
    ).update(
        status=Status.REVOKED,
        date_done=timezone.now(),
        acknowledged=True,
        result_data={
            "reason": "Interrupted by a restart, the file was taken back "
            "into the backlog of its source.",
        },
    )


def close_started() -> int:
    """A worker starts: close "started" entries no running worker works on.

    Called before the starting worker takes its first task, so every running
    task is reported by another worker. Queued ("pending") tasks survive a
    restart in the broker and are not touched. If the workers cannot be asked,
    this raises and nothing is changed. Should a worker answer too late, the
    entry of its task still gets the real result when the task ends.
    """
    started = set(
        PaperlessTask.objects.filter(status=Status.STARTED).values_list(
            "task_id",
            flat=True,
        ),
    )
    if not started:
        return 0
    from celery import current_app

    replies = current_app.control.inspect(timeout=INSPECT_TIMEOUT).active() or {}
    running = {task["id"] for tasks in replies.values() for task in tasks}
    return PaperlessTask.objects.filter(
        task_id__in=started - running,
        status=Status.STARTED,
    ).update(
        status=Status.REVOKED,
        date_done=timezone.now(),
        result_data={
            "reason": "Interrupted by a restart of the worker before completion.",
        },
    )
