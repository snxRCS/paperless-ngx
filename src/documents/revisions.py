from __future__ import annotations

import datetime
import difflib
import logging
import shutil
from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING
from typing import Any

from django.conf import settings
from django.db import transaction
from django.db.models import Max
from django.db.models import Q
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from rest_framework import status
from rest_framework.exceptions import APIException
from rest_framework.exceptions import ValidationError

from documents.file_handling import create_source_path_directory
from documents.file_handling import generate_filename
from documents.file_handling import generate_unique_filename
from documents.file_handling import validate_path_in_root
from documents.media_lock import media_lock
from documents.models import Correspondent
from documents.models import CustomField
from documents.models import CustomFieldInstance
from documents.models import Document
from documents.models import DocumentRevision
from documents.models import DocumentType
from documents.models import StoragePath
from documents.models import Tag
from documents.versioning import get_latest_version_for_root
from documents.versioning import get_root_document

if TYPE_CHECKING:
    from collections.abc import Iterable

    from django.contrib.auth.models import User

if settings.AUDIT_LOG_ENABLED:
    from auditlog.models import LogEntry

logger = logging.getLogger("paperless.revisions")

SNAPSHOT_DIFF_FIELDS: tuple[tuple[str, str], ...] = (
    ("title", "Title"),
    ("created", "Created"),
    ("correspondent", "Correspondent"),
    ("document_type", "Document type"),
    ("storage_path", "Storage path"),
    ("archive_serial_number", "Archive serial number"),
    ("owner_id", "Owner"),
    ("tags", "Tags"),
    ("custom_fields", "Custom fields"),
    ("file_version_id", "File version"),
    ("version_label", "Version label"),
    ("original_filename", "Original filename"),
    ("mime_type", "MIME type"),
    ("page_count", "Page count"),
    ("checksum", "Original checksum"),
    ("archive_checksum", "Archive checksum"),
)


class RevisionLockedError(APIException):
    status_code = status.HTTP_409_CONFLICT
    default_detail = _("Document or revision is locked and cannot be modified.")
    default_code = "revision_locked"


@dataclass(frozen=True, slots=True)
class RestoreResult:
    revision: DocumentRevision
    document: Document
    warnings: list[str]


def _serialize_custom_field_value(value: Any) -> Any:
    if isinstance(value, datetime.datetime):
        return value.date().isoformat()
    if isinstance(value, datetime.date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, list):
        return list(value)
    return value


def _serialize_created_date(value: datetime.date | datetime.datetime | str) -> str:
    if isinstance(value, datetime.datetime):
        return value.date().isoformat()
    if isinstance(value, datetime.date):
        return value.isoformat()
    return str(value)


def build_document_snapshot(
    document: Document,
    *,
    file_version: Document | None = None,
) -> dict[str, Any]:
    """
    Build a deterministic JSON-serializable snapshot of a root document's
    metadata, custom fields, tags, OCR content, and active file version.
    """
    root_doc = (
        Document.objects.select_related(
            "correspondent",
            "document_type",
            "storage_path",
            "owner",
        )
        .prefetch_related("tags", "custom_fields__field")
        .get(pk=get_root_document(document).pk)
    )
    active_file = (
        file_version
        if file_version is not None
        else get_latest_version_for_root(root_doc)
    )
    tags_payload = [
        {"id": tag.pk, "name": tag.name}
        for tag in sorted(root_doc.tags.all(), key=lambda item: item.pk)
    ]
    custom_fields_payload = [
        {
            "field": cf.field_id,
            "field_name": cf.field.name,
            "data_type": cf.field.data_type,
            "value": _serialize_custom_field_value(cf.value),
        }
        for cf in sorted(
            root_doc.custom_fields.all(),
            key=lambda item: item.field_id,
        )
    ]
    return {
        "title": root_doc.title or "",
        "created": _serialize_created_date(root_doc.created),
        "correspondent": (
            {
                "id": root_doc.correspondent_id,
                "name": root_doc.correspondent.name,
            }
            if root_doc.correspondent is not None
            else None
        ),
        "document_type": (
            {
                "id": root_doc.document_type_id,
                "name": root_doc.document_type.name,
            }
            if root_doc.document_type is not None
            else None
        ),
        "storage_path": (
            {
                "id": root_doc.storage_path_id,
                "name": root_doc.storage_path.name,
            }
            if root_doc.storage_path is not None
            else None
        ),
        "archive_serial_number": root_doc.archive_serial_number,
        "owner_id": root_doc.owner_id,
        "tags": tags_payload,
        "custom_fields": custom_fields_payload,
        "content": active_file.content or "",
        "file_version_id": active_file.pk,
        "version_label": active_file.version_label,
        "original_filename": active_file.original_filename,
        "mime_type": active_file.mime_type,
        "page_count": active_file.page_count,
        "checksum": active_file.checksum,
        "archive_checksum": active_file.archive_checksum,
    }


def _create_revision_locked(
    root_doc: Document,
    *,
    file_version: Document | None = None,
    change_type: DocumentRevision.ChangeType = DocumentRevision.ChangeType.MANUAL,
    actor: User | None = None,
    comment: str = "",
    restored_from_revision: DocumentRevision | None = None,
    lock: bool = False,
    only_if_changed: bool = False,
    snapshot_override: dict[str, Any] | None = None,
) -> DocumentRevision | None:
    latest = (
        DocumentRevision.objects.filter(document=root_doc)
        .order_by("-revision_number", "-id")
        .first()
    )
    snapshot = (
        snapshot_override
        if snapshot_override is not None
        else build_document_snapshot(root_doc, file_version=file_version)
    )
    if only_if_changed and latest is not None and latest.snapshot == snapshot:
        return None

    active_file_id = snapshot.get("file_version_id")
    resolved_file: Document | None = file_version
    if resolved_file is None and active_file_id is not None:
        resolved_file = Document.objects.filter(pk=active_file_id).first()

    now = timezone.now().replace(microsecond=0)
    next_num = (latest.revision_number + 1) if latest is not None else 1
    prev_hash = latest.revision_hash if latest is not None else ""

    resolved_actor = (
        actor if actor and getattr(actor, "is_authenticated", True) else None
    )
    revision = DocumentRevision(
        document=root_doc,
        file_version=resolved_file,
        revision_number=next_num,
        parent_revision=latest,
        restored_from_revision=restored_from_revision,
        change_type=change_type,
        comment=(comment or "")[:512],
        snapshot=snapshot,
        previous_hash=prev_hash,
        created_at=now,
        created_by=resolved_actor,
        is_locked=lock,
        locked_at=now if lock else None,
        locked_by=resolved_actor if lock else None,
    )
    revision.save()
    return revision


def create_revision(
    document: Document,
    *,
    file_version: Document | None = None,
    change_type: DocumentRevision.ChangeType = DocumentRevision.ChangeType.MANUAL,
    actor: User | None = None,
    comment: str = "",
    restored_from_revision: DocumentRevision | None = None,
    lock: bool = False,
    only_if_changed: bool = False,
) -> DocumentRevision | None:
    """
    Create and persist a hash-chained DocumentRevision for the root document.
    """
    if not settings.REVISIONS_ENABLED:
        return None

    root_id = get_root_document(document).pk
    with transaction.atomic():
        root_doc = Document.objects.select_for_update().get(pk=root_id)
        return _create_revision_locked(
            root_doc,
            file_version=file_version,
            change_type=change_type,
            actor=actor,
            comment=comment,
            restored_from_revision=restored_from_revision,
            lock=lock,
            only_if_changed=only_if_changed,
        )


def ensure_baseline_revision(
    document: Document,
    *,
    actor: User | None = None,
) -> DocumentRevision | None:
    """
    Ensure at least one baseline revision exists before a mutation occurs,
    preserving pre-existing state for legacy documents.
    """
    if not settings.REVISIONS_ENABLED:
        return None

    root_id = get_root_document(document).pk
    with transaction.atomic():
        root_doc = Document.objects.select_for_update().get(pk=root_id)
        existing = (
            DocumentRevision.objects.filter(document=root_doc)
            .order_by("-revision_number", "-id")
            .first()
        )
        if existing is not None:
            return existing
        return _create_revision_locked(
            root_doc,
            change_type=DocumentRevision.ChangeType.INITIAL,
            actor=actor or root_doc.owner,
            comment="Initial baseline revision",
        )


def is_file_version_locked(root_doc: Document, version_doc: Document) -> bool:
    """
    True when any locked revision points to ``version_doc`` as its file version.
    """
    return DocumentRevision.objects.filter(
        document=root_doc,
        file_version=version_doc,
        is_locked=True,
    ).exists()


def ensure_document_unlocked(document: Document) -> None:
    """Raise RevisionLockedError if the root document has revision_locked enabled."""
    root_doc = get_root_document(document)
    if root_doc.revision_locked:
        raise RevisionLockedError(
            _("Document is revision-locked and cannot be modified."),
        )


def locked_root_document_ids(doc_ids: Iterable[int]) -> list[int]:
    """
    Return sorted root document IDs among ``doc_ids`` that are revision-locked.
    """
    ids = list(doc_ids)
    if not ids:
        return []
    direct_locked = set(
        Document.global_objects.filter(
            pk__in=ids,
            root_document__isnull=True,
            revision_locked=True,
        ).values_list("pk", flat=True),
    )
    via_version_locked = set(
        Document.global_objects.filter(
            pk__in=ids,
            root_document__isnull=False,
            root_document__revision_locked=True,
        ).values_list("root_document_id", flat=True),
    )
    return sorted(direct_locked | via_version_locked)


def lock_revision_chain(
    document: Document,
    target_revision: DocumentRevision,
    *,
    actor: User | None = None,
) -> list[DocumentRevision]:
    """
    Seal ``target_revision`` and all preceding unsealed revisions so history and
    referenced file versions cannot be deleted or modified in-place.
    """
    root_id = get_root_document(document).pk
    locked: list[DocumentRevision] = []
    now = timezone.now().replace(microsecond=0)
    resolved_actor = (
        actor if actor and getattr(actor, "is_authenticated", True) else None
    )
    with transaction.atomic():
        root_doc = Document.objects.select_for_update().get(pk=root_id)
        revisions = list(
            DocumentRevision.objects.filter(
                document=root_doc,
                revision_number__lte=target_revision.revision_number,
                is_locked=False,
            ).order_by("revision_number", "id"),
        )
        for rev in revisions:
            rev.is_locked = True
            rev.locked_at = now
            rev.locked_by = resolved_actor
            rev.save(update_fields=["is_locked", "locked_at", "locked_by"])
            locked.append(rev)
    return locked


def lock_document_revisions(
    document: Document,
    *,
    actor: User | None = None,
    comment: str = "",
) -> DocumentRevision:
    """
    Seal all revisions up to the current head, set ``revision_locked=True`` on
    the root document, and append a sealed ``SEAL`` revision.
    """
    if not settings.REVISIONS_ENABLED:
        raise ValidationError(_("Document revisions are disabled."))

    root_id = get_root_document(document).pk
    now = timezone.now().replace(microsecond=0)
    resolved_actor = (
        actor if actor and getattr(actor, "is_authenticated", True) else None
    )
    with transaction.atomic():
        root_doc = Document.objects.select_for_update().get(pk=root_id)
        if not DocumentRevision.objects.filter(document=root_doc).exists():
            _create_revision_locked(
                root_doc,
                change_type=DocumentRevision.ChangeType.INITIAL,
                actor=resolved_actor or root_doc.owner,
                comment="Initial baseline revision",
            )

        for rev in DocumentRevision.objects.filter(
            document=root_doc,
            is_locked=False,
        ).order_by("revision_number", "id"):
            rev.is_locked = True
            rev.locked_at = now
            rev.locked_by = resolved_actor
            rev.save(update_fields=["is_locked", "locked_at", "locked_by"])

        root_doc.revision_locked = True
        root_doc.modified = timezone.now()
        root_doc.save(update_fields=["revision_locked", "modified"])

        seal_rev = _create_revision_locked(
            root_doc,
            change_type=DocumentRevision.ChangeType.SEAL,
            actor=resolved_actor,
            comment=comment.strip() or "Document revision-locked",
            lock=True,
        )
        assert seal_rev is not None

        if settings.AUDIT_LOG_ENABLED:
            LogEntry.objects.log_create(
                instance=root_doc,
                changes={"Revision Lock": [False, True]},
                action=LogEntry.Action.UPDATE,
                actor=resolved_actor,
                additional_data={
                    "reason": seal_rev.comment,
                    "revision_id": seal_rev.pk,
                    "revision_number": seal_rev.revision_number,
                },
            )
    return seal_rev


def unlock_document_revisions(
    document: Document,
    *,
    actor: User | None = None,
    comment: str = "",
) -> Document:
    """
    Remove the document-level ``revision_locked`` flag while keeping previously
    sealed historical revisions immutable.
    """
    if not settings.REVISIONS_ENABLED:
        raise ValidationError(_("Document revisions are disabled."))

    root_id = get_root_document(document).pk
    resolved_actor = (
        actor if actor and getattr(actor, "is_authenticated", True) else None
    )
    reason = comment.strip() or "Document revision-unlocked"
    with transaction.atomic():
        root_doc = Document.objects.select_for_update().get(pk=root_id)
        if not root_doc.revision_locked:
            return root_doc
        root_doc.revision_locked = False
        root_doc.modified = timezone.now()
        root_doc.save(update_fields=["revision_locked", "modified"])

        if settings.AUDIT_LOG_ENABLED:
            LogEntry.objects.log_create(
                instance=root_doc,
                changes={"Revision Lock": [True, False]},
                action=LogEntry.Action.UPDATE,
                actor=resolved_actor,
                additional_data={"reason": reason},
            )
    return root_doc


def diff_revisions(
    from_revision: DocumentRevision,
    to_revision: DocumentRevision,
) -> dict[str, Any]:
    """
    Compute metadata and unified OCR text differences between two revisions.
    """
    from_snap = from_revision.snapshot or {}
    to_snap = to_revision.snapshot or {}

    metadata_changes: list[dict[str, Any]] = []
    for field_key, field_label in SNAPSHOT_DIFF_FIELDS:
        old_val = from_snap.get(field_key)
        new_val = to_snap.get(field_key)
        if old_val != new_val:
            metadata_changes.append(
                {
                    "field": field_key,
                    "label": field_label,
                    "old": old_val,
                    "new": new_val,
                },
            )

    old_content = str(from_snap.get("content") or "")
    new_content = str(to_snap.get("content") or "")
    content_changed = old_content != new_content
    diff_lines = list(
        difflib.unified_diff(
            old_content.splitlines(keepends=True),
            new_content.splitlines(keepends=True),
            fromfile=f"revision-{from_revision.revision_number}",
            tofile=f"revision-{to_revision.revision_number}",
        ),
    )
    lines_added = sum(
        1 for line in diff_lines if line.startswith("+") and not line.startswith("+++")
    )
    lines_removed = sum(
        1 for line in diff_lines if line.startswith("-") and not line.startswith("---")
    )

    return {
        "from_revision": {
            "id": from_revision.pk,
            "revision_number": from_revision.revision_number,
            "change_type": from_revision.change_type,
            "comment": from_revision.comment,
            "created_at": from_revision.created_at,
        },
        "to_revision": {
            "id": to_revision.pk,
            "revision_number": to_revision.revision_number,
            "change_type": to_revision.change_type,
            "comment": to_revision.comment,
            "created_at": to_revision.created_at,
        },
        "metadata_changes": metadata_changes,
        "content_changed": content_changed,
        "content_diff": "".join(diff_lines),
        "lines_added": lines_added,
        "lines_removed": lines_removed,
    }


def verify_document_revisions(document: Document) -> dict[str, Any]:
    """
    Verify sequence continuity, cryptographic hash chain linkage, and locked
    file references across every revision of ``document``.
    """
    root_doc = get_root_document(document)
    revisions = list(
        DocumentRevision.objects.filter(document=root_doc)
        .select_related("file_version")
        .order_by("revision_number", "id"),
    )

    errors: list[dict[str, Any]] = []
    expected_prev_hash = ""
    expected_number = 1
    locked_count = 0

    for rev in revisions:
        if rev.is_locked:
            locked_count += 1

        if rev.revision_number != expected_number:
            errors.append(
                {
                    "revision_id": rev.pk,
                    "revision_number": rev.revision_number,
                    "code": "sequence_gap",
                    "detail": (
                        f"Expected revision number {expected_number}, "
                        f"found {rev.revision_number}."
                    ),
                },
            )
            expected_number = rev.revision_number

        if rev.previous_hash != expected_prev_hash:
            errors.append(
                {
                    "revision_id": rev.pk,
                    "revision_number": rev.revision_number,
                    "code": "previous_hash_mismatch",
                    "detail": (
                        "Previous revision hash does not match chain predecessor."
                    ),
                },
            )

        recomputed = rev.compute_hash()
        if rev.revision_hash != recomputed:
            errors.append(
                {
                    "revision_id": rev.pk,
                    "revision_number": rev.revision_number,
                    "code": "hash_mismatch",
                    "detail": "Stored revision_hash does not match computed hash.",
                },
            )

        snap = rev.snapshot or {}
        if rev.is_locked and snap.get("file_version_id") is not None:
            if rev.file_version is None:
                errors.append(
                    {
                        "revision_id": rev.pk,
                        "revision_number": rev.revision_number,
                        "code": "locked_file_version_missing",
                        "detail": (
                            "File version referenced by locked revision is missing."
                        ),
                    },
                )
            elif (
                snap.get("checksum")
                and rev.file_version.checksum != snap.get("checksum")
            ):
                errors.append(
                    {
                        "revision_id": rev.pk,
                        "revision_number": rev.revision_number,
                        "code": "file_checksum_mismatch",
                        "detail": (
                            "Referenced file version checksum no longer matches snapshot."
                        ),
                    },
                )

        expected_prev_hash = rev.revision_hash
        expected_number += 1

    head = revisions[-1] if revisions else None
    return {
        "valid": len(errors) == 0,
        "revision_count": len(revisions),
        "locked_count": locked_count,
        "document_revision_locked": root_doc.revision_locked,
        "head_revision_number": head.revision_number if head is not None else None,
        "head_revision_hash": head.revision_hash if head is not None else None,
        "errors": errors,
    }


def _clone_file_version_non_destructive(
    root_doc: Document,
    source_file_doc: Document,
    *,
    content_override: str | None = None,
    version_label_override: str | None = None,
) -> Document:
    """
    Create a new version row on ``root_doc`` representing ``source_file_doc``
    so restoring an earlier file version or locked OCR content never deletes
    or mutates existing versions.

    Caller must hold ``media_lock()`` and an atomic transaction with a row lock
    on ``root_doc``.
    """
    next_version_index = (
        Document.global_objects.filter(
            root_document_id=root_doc.pk,
        ).aggregate(max_index=Max("version_index"))["max_index"]
        or 0
    ) + 1

    new_version = Document(
        root_document=root_doc,
        version_index=next_version_index,
        version_label=(
            version_label_override
            if version_label_override is not None
            else source_file_doc.version_label
        ),
        checksum=source_file_doc.checksum,
        archive_checksum=source_file_doc.archive_checksum,
        content=(
            content_override
            if content_override is not None
            else (source_file_doc.content or "")
        ),
        page_count=source_file_doc.page_count,
        mime_type=source_file_doc.mime_type,
        original_filename=source_file_doc.original_filename,
        owner_id=root_doc.owner_id,
        created=root_doc.created,
        title=root_doc.title,
        added=timezone.now(),
        modified=timezone.now(),
    )
    new_version.save()

    write_paths = False
    if source_file_doc.filename and source_file_doc.source_path.is_file():
        generated_filename = generate_unique_filename(new_version)
        if len(str(generated_filename)) > Document.MAX_STORED_FILENAME_LENGTH:
            generated_filename = generate_filename(new_version, use_format=False)
        new_version.filename = str(generated_filename)
        validate_path_in_root(new_version.source_path, settings.ORIGINALS_DIR)
        create_source_path_directory(new_version.source_path)
        shutil.copy2(source_file_doc.source_path, new_version.source_path)
        write_paths = True

    if source_file_doc.thumbnail_path.is_file():
        create_source_path_directory(new_version.thumbnail_path)
        shutil.copy2(source_file_doc.thumbnail_path, new_version.thumbnail_path)

    if (
        source_file_doc.has_archive_version
        and source_file_doc.archive_path is not None
        and source_file_doc.archive_path.is_file()
    ):
        generated_archive = generate_unique_filename(
            new_version,
            archive_filename=True,
        )
        if len(str(generated_archive)) > Document.MAX_STORED_FILENAME_LENGTH:
            generated_archive = generate_filename(
                new_version,
                archive_filename=True,
                use_format=False,
            )
        new_version.archive_filename = str(generated_archive)
        validate_path_in_root(new_version.archive_path, settings.ARCHIVE_DIR)
        create_source_path_directory(new_version.archive_path)
        shutil.copy2(source_file_doc.archive_path, new_version.archive_path)
        write_paths = True

    if write_paths:
        new_version.save(write_file_paths=True)

    return new_version


def _parse_restored_custom_field_value(
    field: CustomField,
    raw_value: Any,
    warnings: list[str],
) -> Any:
    if raw_value is None:
        return None
    if field.data_type == CustomField.FieldDataType.DATE and isinstance(raw_value, str):
        return datetime.date.fromisoformat(raw_value)
    if field.data_type == CustomField.FieldDataType.DOCUMENTLINK and isinstance(
        raw_value,
        list,
    ):
        existing_ids = set(
            Document.objects.filter(pk__in=raw_value).values_list("pk", flat=True),
        )
        missing_ids = [doc_id for doc_id in raw_value if doc_id not in existing_ids]
        if missing_ids:
            warnings.append(
                f"Custom field '{field.name}' skipped missing linked "
                f"documents {missing_ids}.",
            )
        return [doc_id for doc_id in raw_value if doc_id in existing_ids]
    return raw_value


def restore_revision(
    document: Document,
    target_revision: DocumentRevision,
    *,
    actor: User | None = None,
    comment: str = "",
    restore_metadata: bool = True,
    restore_content: bool = True,
    restore_file_version: bool = True,
) -> RestoreResult:
    """
    Non-destructively restore metadata, OCR content, and/or file version from
    ``target_revision`` by updating the head state (or cloning a new version)
    and appending a new ``RESTORE`` revision.
    """
    if not settings.REVISIONS_ENABLED:
        raise ValidationError(_("Document revisions are disabled."))

    root_id = get_root_document(document).pk
    warnings: list[str] = []
    resolved_actor = (
        actor if actor and getattr(actor, "is_authenticated", True) else None
    )

    with media_lock(), transaction.atomic():
        root_doc = Document.objects.select_for_update().get(pk=root_id)
        if root_doc.revision_locked:
            raise RevisionLockedError(
                _("Document is revision-locked and cannot be modified."),
            )

        if not DocumentRevision.objects.filter(document=root_doc).exists():
            _create_revision_locked(
                root_doc,
                change_type=DocumentRevision.ChangeType.INITIAL,
                actor=resolved_actor or root_doc.owner,
                comment="Initial baseline revision",
            )

        snap = target_revision.snapshot or {}
        if restore_metadata:
            root_doc.title = str(snap.get("title") or "")
            created_raw = snap.get("created")
            if isinstance(created_raw, str) and created_raw:
                root_doc.created = datetime.date.fromisoformat(created_raw[:10])

            correspondent_data = snap.get("correspondent")
            if isinstance(correspondent_data, dict) and correspondent_data.get("id"):
                correspondent = Correspondent.objects.filter(
                    pk=correspondent_data["id"],
                ).first()
                if correspondent is None:
                    warnings.append(
                        f"Correspondent #{correspondent_data['id']} no longer "
                        "exists and was cleared.",
                    )
                root_doc.correspondent = correspondent
            else:
                root_doc.correspondent = None

            doc_type_data = snap.get("document_type")
            if isinstance(doc_type_data, dict) and doc_type_data.get("id"):
                doc_type = DocumentType.objects.filter(
                    pk=doc_type_data["id"],
                ).first()
                if doc_type is None:
                    warnings.append(
                        f"Document type #{doc_type_data['id']} no longer "
                        "exists and was cleared.",
                    )
                root_doc.document_type = doc_type
            else:
                root_doc.document_type = None

            storage_path_data = snap.get("storage_path")
            if isinstance(storage_path_data, dict) and storage_path_data.get("id"):
                storage_path = StoragePath.objects.filter(
                    pk=storage_path_data["id"],
                ).first()
                if storage_path is None:
                    warnings.append(
                        f"Storage path #{storage_path_data['id']} no longer "
                        "exists and was cleared.",
                    )
                root_doc.storage_path = storage_path
            else:
                root_doc.storage_path = None

            restored_asn = snap.get("archive_serial_number")
            if (
                restored_asn is not None
                and Document.global_objects.filter(
                    archive_serial_number=restored_asn,
                )
                .exclude(pk=root_doc.pk)
                .exists()
            ):
                raise ValidationError(
                    {
                        "archive_serial_number": [
                            _(
                                "Archive Serial Number %(asn)s is already "
                                "assigned to another document.",
                            )
                            % {"asn": restored_asn},
                        ],
                    },
                )
            root_doc.archive_serial_number = restored_asn
            root_doc.save()

            tag_entries = snap.get("tags") or []
            requested_tag_ids = [
                entry["id"]
                for entry in tag_entries
                if isinstance(entry, dict) and entry.get("id") is not None
            ]
            existing_tags = list(Tag.objects.filter(pk__in=requested_tag_ids))
            existing_tag_ids = {tag.pk for tag in existing_tags}
            missing_tag_ids = [
                tag_id for tag_id in requested_tag_ids if tag_id not in existing_tag_ids
            ]
            if missing_tag_ids:
                warnings.append(
                    f"Tags {missing_tag_ids} no longer exist and were skipped.",
                )
            root_doc.tags.set(existing_tags)

            cf_entries = snap.get("custom_fields") or []
            restored_field_ids: set[int] = set()
            for entry in cf_entries:
                if not isinstance(entry, dict) or entry.get("field") is None:
                    continue
                field_obj = CustomField.objects.filter(pk=entry["field"]).first()
                if field_obj is None:
                    warnings.append(
                        f"Custom field #{entry['field']} no longer exists "
                        "and was skipped.",
                    )
                    continue
                restored_field_ids.add(field_obj.pk)
                value_field = CustomFieldInstance.get_value_field_name(
                    field_obj.data_type,
                )
                parsed_val = _parse_restored_custom_field_value(
                    field_obj,
                    entry.get("value"),
                    warnings,
                )
                CustomFieldInstance.objects.update_or_create(
                    document=root_doc,
                    field=field_obj,
                    defaults={value_field: parsed_val},
                )
            CustomFieldInstance.objects.filter(document=root_doc).exclude(
                field_id__in=restored_field_ids,
            ).hard_delete()
            CustomFieldInstance.deleted_objects.filter(document=root_doc).delete()

        current_file_doc = get_latest_version_for_root(root_doc)
        active_file_doc = current_file_doc
        restored_content = str(snap.get("content") or "")
        target_file_id = snap.get("file_version_id")

        if (
            restore_file_version
            and target_file_id is not None
            and target_file_id != current_file_doc.pk
        ):
            source_file_doc = (
                Document.objects.filter(pk=target_file_id)
                .filter(Q(pk=root_doc.pk) | Q(root_document_id=root_doc.pk))
                .first()
            )
            if source_file_doc is not None:
                active_file_doc = _clone_file_version_non_destructive(
                    root_doc,
                    source_file_doc,
                    content_override=(
                        restored_content if restore_content else None
                    ),
                    version_label_override=(
                        f"Restored r{target_revision.revision_number}"
                    ),
                )
            else:
                warnings.append(
                    f"Original file version #{target_file_id} is no longer "
                    "available; kept current file.",
                )
                if (
                    restore_content
                    and (current_file_doc.content or "") != restored_content
                ):
                    if is_file_version_locked(root_doc, current_file_doc):
                        active_file_doc = _clone_file_version_non_destructive(
                            root_doc,
                            current_file_doc,
                            content_override=restored_content,
                            version_label_override=(
                                f"Restored r{target_revision.revision_number}"
                            ),
                        )
                    else:
                        current_file_doc.content = restored_content
                        current_file_doc.save(update_fields=["content", "modified"])
        elif restore_content and (current_file_doc.content or "") != restored_content:
            if is_file_version_locked(root_doc, current_file_doc):
                active_file_doc = _clone_file_version_non_destructive(
                    root_doc,
                    current_file_doc,
                    content_override=restored_content,
                    version_label_override=(
                        f"Restored r{target_revision.revision_number}"
                    ),
                )
            else:
                current_file_doc.content = restored_content
                current_file_doc.save(update_fields=["content", "modified"])

        root_doc.modified = timezone.now()
        Document.objects.filter(pk=root_doc.pk).update(modified=root_doc.modified)

        revision = _create_revision_locked(
            root_doc,
            file_version=active_file_doc,
            change_type=DocumentRevision.ChangeType.RESTORE,
            actor=resolved_actor,
            comment=(
                comment.strip()
                or f"Restored from revision #{target_revision.revision_number}"
            ),
            restored_from_revision=target_revision,
        )
        assert revision is not None

        if settings.AUDIT_LOG_ENABLED:
            LogEntry.objects.log_create(
                instance=root_doc,
                changes={
                    "Revision Restored": [
                        None,
                        target_revision.revision_number,
                    ],
                },
                action=LogEntry.Action.UPDATE,
                actor=resolved_actor,
                additional_data={
                    "reason": revision.comment,
                    "restored_from_revision_id": target_revision.pk,
                    "revision_id": revision.pk,
                },
            )

    from documents.search import get_backend
    from documents.signals import document_updated

    refreshed_root = Document.objects.get(pk=root_id)
    document_updated.send(sender=restore_revision, document=refreshed_root)
    get_backend().add_or_update(refreshed_root)

    return RestoreResult(
        revision=revision,
        document=refreshed_root,
        warnings=warnings,
    )


def ensure_baseline_revisions_bulk(
    doc_ids: Iterable[int],
    *,
    actor: User | None = None,
) -> None:
    """Ensure baseline revisions exist for all root documents in ``doc_ids``."""
    if not settings.REVISIONS_ENABLED:
        return
    ids = list(doc_ids)
    if not ids:
        return
    root_ids = list(
        Document.objects.filter(pk__in=ids, root_document__isnull=True)
        .exclude(revisions__isnull=False)
        .values_list("pk", flat=True)
        .distinct(),
    )
    for root_id in root_ids:
        doc = Document.objects.filter(pk=root_id).first()
        if doc is not None:
            ensure_baseline_revision(doc, actor=actor)


def record_bulk_revisions(
    doc_ids: Iterable[int],
    *,
    change_type: DocumentRevision.ChangeType = DocumentRevision.ChangeType.METADATA,
    actor: User | None = None,
    comment: str = "",
) -> None:
    """Create revisions for changed root documents after a bulk edit operation."""
    if not settings.REVISIONS_ENABLED:
        return
    ids = list(doc_ids)
    if not ids:
        return
    root_ids = sorted(
        {
            get_root_document(doc).pk
            for doc in Document.objects.select_related("root_document").filter(
                pk__in=ids,
            )
        },
    )
    for root_id in root_ids:
        doc = Document.objects.filter(pk=root_id).first()
        if doc is not None:
            create_revision(
                doc,
                change_type=change_type,
                actor=actor,
                comment=comment,
                only_if_changed=True,
            )
