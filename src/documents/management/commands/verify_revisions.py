from __future__ import annotations

from django.core.management.base import CommandError

from documents.management.commands.base import PaperlessCommand
from documents.models import Document
from documents.revisions import ensure_baseline_revision
from documents.revisions import verify_document_revisions


class Command(PaperlessCommand):
    """
    Verify cryptographic revision hash chains across stored documents, and
    optionally create initial baseline revisions for documents without history.
    """

    help = "Verify document revision hash chains for tamper-evidence."

    supports_progress_bar = True
    supports_multiprocessing = False

    def add_arguments(self, parser) -> None:
        parser.add_argument(
            "--document",
            type=int,
            default=None,
            help="Verify only the specified root document ID.",
        )
        parser.add_argument(
            "--backfill-baselines",
            action="store_true",
            default=False,
            help="Create initial baseline revisions for documents that have none.",
        )

    def handle(self, *args, **options) -> None:
        doc_id = options["document"]
        backfill = options["backfill_baselines"]

        queryset = Document.objects.filter(root_document__isnull=True).order_by("id")
        if doc_id is not None:
            queryset = queryset.filter(pk=doc_id)
            if not queryset.exists():
                raise CommandError(f"Root document #{doc_id} does not exist.")

        checked = 0
        failed: list[tuple[int, list[dict[str, object]]]] = []
        backfilled = 0

        for document in self.track(
            queryset,
            description="Verifying document revisions...",
        ):
            if backfill and not document.revisions.exists():
                ensure_baseline_revision(document)
                backfilled += 1

            result = verify_document_revisions(document)
            checked += 1
            if not result["valid"]:
                failed.append((document.pk, result["errors"]))

        if backfill:
            self.console.print(
                f"Created baseline revisions for {backfilled} document(s).",
            )

        if failed:
            for failed_doc_id, errors in failed:
                self.console.print(
                    f"[red]Document #{failed_doc_id} failed verification: "
                    f"{errors}[/red]",
                )
            raise CommandError(
                f"Revision verification failed for {len(failed)} of "
                f"{checked} document(s).",
            )

        self.console.print(
            f"[green]Verified {checked} document(s); all revision chains are "
            "intact.[/green]",
        )
