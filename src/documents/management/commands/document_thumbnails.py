import logging
import shutil

from documents.management.commands.base import PaperlessCommand
from documents.models import Document
from paperless.parsers.registry import get_parser_registry
from sources.access import local_original  # FORK(sources)
from sources.access import releases_leases  # FORK(sources)

logger = logging.getLogger("paperless.management.thumbnails")


@releases_leases  # FORK(sources): runs in worker processes, not in a task
def _process_document(doc_id: int) -> None:
    document: Document = Document.objects.get(id=doc_id)
    parser_class = get_parser_registry().get_parser_for_file(
        document.mime_type,
        document.original_filename or "",
        local_original(document),  # FORK(sources)
    )

    if parser_class is None:
        logger.warning(
            "%s: No parser for mime type %s",
            document,
            document.mime_type,
        )
        return

    with parser_class() as parser:
        # FORK(sources): originals of indexed documents come from their source
        thumb = parser.get_thumbnail(local_original(document), document.mime_type)
        shutil.move(thumb, document.thumbnail_path)


class Command(PaperlessCommand):
    help = "This will regenerate the thumbnails for all documents."

    supports_progress_bar = True
    supports_multiprocessing = True

    def add_arguments(self, parser) -> None:
        super().add_arguments(parser)
        parser.add_argument(
            "-d",
            "--document",
            default=None,
            type=int,
            required=False,
            help=(
                "Specify the ID of a document, and this command will only "
                "run on this specific document."
            ),
        )

    def handle(self, *args, **options):
        logging.getLogger().handlers[0].level = logging.ERROR

        if options["document"]:
            documents = Document.objects.filter(pk=options["document"])
        else:
            documents = Document.objects.all()

        ids = list(documents.values_list("id", flat=True))

        for result in self.process_parallel(
            _process_document,
            ids,
            description="Regenerating thumbnails...",
        ):
            if result.error:  # pragma: no cover
                self.console.print(
                    f"[red]Failed document {result.item}: {result.error}[/red]",
                )
