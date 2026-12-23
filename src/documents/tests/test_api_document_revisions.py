from __future__ import annotations

import datetime
from io import StringIO
from unittest import mock

from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import override_settings
from rest_framework import status
from rest_framework.test import APITestCase

from documents import bulk_edit
from documents.models import Correspondent
from documents.models import CustomField
from documents.models import CustomFieldInstance
from documents.models import Document
from documents.models import DocumentRevision
from documents.models import DocumentType
from documents.models import Note
from documents.models import StoragePath
from documents.models import Tag
from documents.revisions import create_revision
from documents.revisions import verify_document_revisions
from paperless_testing.dirs import DirectoriesMixin
from paperless_testing.factories import UserFactory
from paperless_testing.permissions import grant_global
from paperless_testing.permissions import grant_object


class TestDocumentRevisionsApi(DirectoriesMixin, APITestCase):
    def setUp(self) -> None:
        super().setUp()
        self.user = UserFactory(username="rev_admin", superuser=True)
        self.client.force_authenticate(user=self.user)

    def _create_doc(
        self,
        *,
        title: str = "Invoice 1",
        checksum: str = "sum-1",
        content: str = "Line 1\nLine 2",
        owner=None,
    ) -> Document:
        doc = Document.objects.create(
            title=title,
            checksum=checksum,
            mime_type="application/pdf",
            content=content,
            owner=owner or self.user,
            created=datetime.date(2026, 1, 15),
        )
        doc.source_path.parent.mkdir(parents=True, exist_ok=True)
        doc.source_path.write_bytes(b"%PDF-1.4\n%%EOF")
        doc.thumbnail_path.parent.mkdir(parents=True, exist_ok=True)
        doc.thumbnail_path.write_bytes(b"thumb")
        return doc

    def test_patch_creates_baseline_and_metadata_revisions_with_comment(self) -> None:
        correspondent = Correspondent.objects.create(name="Acme Corp")
        tag = Tag.objects.create(name="Accounting")
        doc = self._create_doc()

        with mock.patch("documents.search.get_backend"):
            resp = self.client.patch(
                f"/api/documents/{doc.id}/",
                {
                    "title": "Invoice 1 Revised",
                    "correspondent": correspondent.id,
                    "tags": [tag.id],
                    "revision_comment": "Assigned vendor and tag",
                },
                format="json",
            )

        self.assertEqual(resp.status_code, status.HTTP_200_OK)

        list_resp = self.client.get(f"/api/documents/{doc.id}/revisions/")
        self.assertEqual(list_resp.status_code, status.HTTP_200_OK)
        revs = list_resp.data
        self.assertEqual(len(revs), 2)
        self.assertEqual(revs[0]["revision_number"], 2)
        self.assertEqual(revs[0]["change_type"], DocumentRevision.ChangeType.METADATA)
        self.assertEqual(revs[0]["comment"], "Assigned vendor and tag")
        self.assertEqual(revs[0]["snapshot"]["title"], "Invoice 1 Revised")
        self.assertEqual(
            revs[0]["snapshot"]["correspondent"],
            {"id": correspondent.id, "name": "Acme Corp"},
        )
        self.assertEqual(
            revs[0]["snapshot"]["tags"],
            [{"id": tag.id, "name": "Accounting"}],
        )
        self.assertEqual(revs[1]["revision_number"], 1)
        self.assertEqual(revs[1]["change_type"], DocumentRevision.ChangeType.INITIAL)
        self.assertEqual(revs[1]["snapshot"]["title"], "Invoice 1")
        self.assertEqual(revs[0]["previous_hash"], revs[1]["revision_hash"])

    def test_manual_checkpoint_diff_and_restore_non_destructive(self) -> None:
        doc_type = DocumentType.objects.create(name="Invoice")
        storage_path = StoragePath.objects.create(name="Archive", path="{title}")
        cf = CustomField.objects.create(
            name="Amount",
            data_type=CustomField.FieldDataType.STRING,
        )
        doc = self._create_doc(title="Draft v1", content="Alpha\nBeta\nGamma")
        CustomFieldInstance.objects.create(
            document=doc,
            field=cf,
            value_text="100 EUR",
        )

        checkpoint_resp = self.client.post(
            f"/api/documents/{doc.id}/revisions/",
            {"comment": "Initial approved state"},
            format="json",
        )
        self.assertEqual(checkpoint_resp.status_code, status.HTTP_201_CREATED)
        r1_id = checkpoint_resp.data["id"]

        with mock.patch("documents.search.get_backend"):
            self.client.patch(
                f"/api/documents/{doc.id}/",
                {
                    "title": "Draft v2",
                    "document_type": doc_type.id,
                    "storage_path": storage_path.id,
                    "content": "Alpha\nBeta updated\nGamma\nDelta",
                    "custom_fields": [{"field": cf.id, "value": "250 EUR"}],
                },
                format="json",
            )

        revs_resp = self.client.get(f"/api/documents/{doc.id}/revisions/")
        self.assertEqual(len(revs_resp.data), 2)
        r2_id = revs_resp.data[0]["id"]

        diff_resp = self.client.get(
            f"/api/documents/{doc.id}/revisions/diff/?from={r1_id}&to={r2_id}",
        )
        self.assertEqual(diff_resp.status_code, status.HTTP_200_OK)
        changed_fields = {
            item["field"] for item in diff_resp.data["metadata_changes"]
        }
        self.assertEqual(
            changed_fields,
            {"title", "document_type", "storage_path", "custom_fields"},
        )
        self.assertTrue(diff_resp.data["content_changed"])
        self.assertIn("-Beta", diff_resp.data["content_diff"])
        self.assertIn("+Beta updated", diff_resp.data["content_diff"])
        self.assertEqual(diff_resp.data["lines_added"], 2)
        self.assertEqual(diff_resp.data["lines_removed"], 1)

        with mock.patch("documents.search.get_backend"):
            restore_resp = self.client.post(
                f"/api/documents/{doc.id}/revisions/{r1_id}/restore/",
                {"comment": "Revert to approved baseline"},
                format="json",
            )
        self.assertEqual(restore_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(restore_resp.data["warnings"], [])
        restored_rev = restore_resp.data["revision"]
        self.assertEqual(restored_rev["revision_number"], 3)
        self.assertEqual(
            restored_rev["change_type"],
            DocumentRevision.ChangeType.RESTORE,
        )
        self.assertEqual(restored_rev["restored_from_revision"], r1_id)

        doc.refresh_from_db()
        self.assertEqual(doc.title, "Draft v1")
        self.assertIsNone(doc.document_type)
        self.assertEqual(doc.content, "Alpha\nBeta\nGamma")
        self.assertEqual(
            CustomFieldInstance.objects.get(document=doc, field=cf).value,
            "100 EUR",
        )

    def test_restore_older_file_version_creates_new_version(self) -> None:
        root = self._create_doc(title="Contract", checksum="root-sum", content="v0")
        v1 = Document.objects.create(
            title="Contract",
            checksum="v1-sum",
            mime_type="application/pdf",
            root_document=root,
            version_index=1,
            version_label="Signed",
            content="v1",
        )
        v1.source_path.parent.mkdir(parents=True, exist_ok=True)
        v1.source_path.write_bytes(b"v1-bytes")

        r1 = create_revision(
            root,
            file_version=root,
            change_type=DocumentRevision.ChangeType.INITIAL,
            actor=self.user,
            comment="Original file",
        )
        assert r1 is not None
        create_revision(
            root,
            file_version=v1,
            change_type=DocumentRevision.ChangeType.FILE_VERSION,
            actor=self.user,
            comment="Uploaded v1",
        )

        with mock.patch("documents.search.get_backend"):
            resp = self.client.post(
                f"/api/documents/{root.id}/revisions/{r1.id}/restore/",
                {},
                format="json",
            )
        self.assertEqual(resp.status_code, status.HTTP_200_OK)

        versions = list(
            Document.objects.filter(root_document=root).order_by("version_index"),
        )
        self.assertEqual(len(versions), 2)
        self.assertEqual(versions[-1].checksum, "root-sum")
        self.assertEqual(versions[-1].content, "v0")
        self.assertEqual(versions[-1].version_label, "Restored r1")

    def test_sealing_revision_protects_file_version_from_delete_and_content_edit(
        self,
    ) -> None:
        root = self._create_doc(title="Doc", checksum="root-sum", content="root")
        v1 = Document.objects.create(
            title="Doc",
            checksum="v1-sum",
            mime_type="application/pdf",
            root_document=root,
            version_index=1,
            content="v1-content",
        )
        r1 = create_revision(
            root,
            file_version=v1,
            change_type=DocumentRevision.ChangeType.FILE_VERSION,
            actor=self.user,
            comment="Final v1",
        )
        assert r1 is not None

        lock_resp = self.client.post(
            f"/api/documents/{root.id}/revisions/{r1.id}/lock/",
            {},
            format="json",
        )
        self.assertEqual(lock_resp.status_code, status.HTTP_200_OK)
        self.assertTrue(lock_resp.data["is_locked"])

        delete_resp = self.client.delete(
            f"/api/documents/{root.id}/versions/{v1.id}/",
        )
        self.assertEqual(delete_resp.status_code, status.HTTP_409_CONFLICT)

        patch_resp = self.client.patch(
            f"/api/documents/{root.id}/?version={v1.id}",
            {"content": "tampered"},
            format="json",
        )
        self.assertEqual(patch_resp.status_code, status.HTTP_409_CONFLICT)
        v1.refresh_from_db()
        self.assertEqual(v1.content, "v1-content")

    def test_document_lock_blocks_edits_deletes_and_bulk_ops_until_unlocked(
        self,
    ) -> None:
        doc = self._create_doc(title="Tax Return", checksum="tax-sum")

        lock_resp = self.client.post(
            f"/api/documents/{doc.id}/revisions/lock/",
            {"comment": "GoBD archive lock"},
            format="json",
        )
        self.assertEqual(lock_resp.status_code, status.HTTP_200_OK)
        self.assertTrue(lock_resp.data["is_locked"])
        self.assertEqual(lock_resp.data["change_type"], DocumentRevision.ChangeType.SEAL)

        doc.refresh_from_db()
        self.assertTrue(doc.revision_locked)

        self.assertEqual(
            self.client.patch(
                f"/api/documents/{doc.id}/",
                {"title": "Modified"},
                format="json",
            ).status_code,
            status.HTTP_409_CONFLICT,
        )
        self.assertEqual(
            self.client.delete(f"/api/documents/{doc.id}/").status_code,
            status.HTTP_409_CONFLICT,
        )
        self.assertEqual(
            self.client.post(
                f"/api/documents/{doc.id}/notes/",
                {"note": "blocked"},
                format="json",
            ).status_code,
            status.HTTP_409_CONFLICT,
        )
        self.assertEqual(
            self.client.post(
                "/api/documents/delete/",
                {"documents": [doc.id]},
                format="json",
            ).status_code,
            status.HTTP_409_CONFLICT,
        )

        # Non-owner cannot unlock even with change permission
        other = UserFactory(username="editor")
        grant_global(other, "view_document", "change_document")
        grant_object(other, doc, "view_document", "change_document")
        self.client.force_authenticate(user=other)
        self.assertEqual(
            self.client.post(
                f"/api/documents/{doc.id}/revisions/unlock/",
                {"comment": "Attempt unlock"},
                format="json",
            ).status_code,
            status.HTTP_403_FORBIDDEN,
        )

        # Owner can unlock; previously sealed revisions stay locked
        self.client.force_authenticate(user=self.user)
        unlock_resp = self.client.post(
            f"/api/documents/{doc.id}/revisions/unlock/",
            {"comment": "Correction approved"},
            format="json",
        )
        self.assertEqual(unlock_resp.status_code, status.HTTP_200_OK)
        self.assertFalse(unlock_resp.data["revision_locked"])
        self.assertTrue(
            DocumentRevision.objects.filter(document=doc, is_locked=True).exists(),
        )

        with mock.patch("documents.search.get_backend"):
            patch_after_unlock = self.client.patch(
                f"/api/documents/{doc.id}/",
                {"title": "Tax Return Corrected"},
                format="json",
            )
        self.assertEqual(patch_after_unlock.status_code, status.HTTP_200_OK)

    def test_verify_endpoint_and_management_command_detect_tampering(self) -> None:
        doc = self._create_doc(title="Clean")
        r1 = create_revision(doc, actor=self.user, comment="r1")
        r2 = create_revision(doc, actor=self.user, comment="r2")
        assert r1 is not None and r2 is not None

        verify_resp = self.client.get(f"/api/documents/{doc.id}/revisions/verify/")
        self.assertEqual(verify_resp.status_code, status.HTTP_200_OK)
        self.assertTrue(verify_resp.data["valid"])
        self.assertEqual(verify_resp.data["revision_count"], 2)

        out = StringIO()
        call_command("verify_revisions", document=doc.id, stdout=out)

        # ORM blocks direct mutation of existing revisions
        r1.comment = "tampered"
        with self.assertRaises(ValidationError):
            r1.save()

        # Simulate raw SQL tampering
        DocumentRevision.objects.filter(pk=r1.pk).update(comment="sql-tampered")
        tampered_resp = self.client.get(
            f"/api/documents/{doc.id}/revisions/verify/",
        )
        self.assertEqual(tampered_resp.status_code, status.HTTP_200_OK)
        self.assertFalse(tampered_resp.data["valid"])
        self.assertEqual(tampered_resp.data["errors"][0]["code"], "hash_mismatch")

        with self.assertRaises(CommandError):
            call_command("verify_revisions", document=doc.id, stdout=StringIO())

    def test_bulk_edit_records_revisions_and_skips_locked_documents(self) -> None:
        corr = Correspondent.objects.create(name="Bank")
        unlocked = self._create_doc(title="Unlocked", checksum="u-1")
        locked = self._create_doc(title="Locked", checksum="l-1")
        locked.revision_locked = True
        locked.save(update_fields=["revision_locked"])

        with mock.patch("documents.bulk_edit.bulk_update_documents"):
            bulk_edit.set_correspondent([unlocked.id, locked.id], corr.id)

        unlocked.refresh_from_db()
        locked.refresh_from_db()
        self.assertEqual(unlocked.correspondent_id, corr.id)
        self.assertIsNone(locked.correspondent_id)
        self.assertEqual(unlocked.revisions.count(), 2)
        self.assertTrue(verify_document_revisions(unlocked)["valid"])

    def test_revision_permissions_and_disabled_setting(self) -> None:
        doc = self._create_doc(title="Private")
        viewer = UserFactory(username="viewer_only")
        grant_global(viewer, "view_document")
        grant_object(viewer, doc, "view_document")
        self.client.force_authenticate(user=viewer)

        self.assertEqual(
            self.client.get(f"/api/documents/{doc.id}/revisions/").status_code,
            status.HTTP_200_OK,
        )
        self.assertEqual(
            self.client.post(
                f"/api/documents/{doc.id}/revisions/",
                {"comment": "Blocked"},
                format="json",
            ).status_code,
            status.HTTP_403_FORBIDDEN,
        )

        self.client.force_authenticate(user=self.user)
        with override_settings(REVISIONS_ENABLED=False):
            self.assertEqual(
                self.client.get(f"/api/documents/{doc.id}/revisions/").status_code,
                status.HTTP_400_BAD_REQUEST,
            )

    def test_ui_settings_exposes_revisions_enabled(self) -> None:
        resp = self.client.get("/api/ui_settings/")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertTrue(resp.data["settings"]["revisions_enabled"])

    def test_notes_blocked_when_document_locked_and_backfill_command(self) -> None:
        doc = self._create_doc(title="With Note")
        note = Note.objects.create(document=doc, note="Check")
        self.assertEqual(note.document_id, doc.id)

        out = StringIO()
        call_command(
            "verify_revisions",
            document=doc.id,
            backfill_baselines=True,
            stdout=out,
        )
        self.assertEqual(doc.revisions.count(), 1)

        self.client.post(
            f"/api/documents/{doc.id}/revisions/lock/",
            {},
            format="json",
        )
        self.assertEqual(
            self.client.delete(
                f"/api/documents/{doc.id}/notes/?id={note.id}",
            ).status_code,
            status.HTTP_409_CONFLICT,
        )
        self.assertTrue(Note.objects.filter(pk=note.id).exists())
