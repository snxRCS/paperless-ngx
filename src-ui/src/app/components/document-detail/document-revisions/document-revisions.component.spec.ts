import { DatePipe } from '@angular/common'
import { provideHttpClient, withInterceptorsFromDi } from '@angular/common/http'
import { provideHttpClientTesting } from '@angular/common/http/testing'
import { ComponentFixture, TestBed } from '@angular/core/testing'
import { of } from 'rxjs'
import {
  DocumentRevision,
  DocumentRevisionChangeType,
} from 'src/app/data/document-revision'
import { DocumentService } from 'src/app/services/rest/document.service'
import { ToastService } from 'src/app/services/toast.service'
import { DocumentRevisionsComponent } from './document-revisions.component'

const mockRevisions: DocumentRevision[] = [
  {
    id: 2,
    document: 1,
    revision_number: 2,
    parent_revision: 1,
    restored_from_revision: null,
    restored_from_revision_number: null,
    file_version: 1,
    change_type: DocumentRevisionChangeType.Metadata,
    comment: 'Updated title',
    snapshot: {
      title: 'Invoice Updated',
      checksum: 'abcdef123456',
      tags: [{ id: 1, name: 'Finance' }],
    },
    previous_hash: 'hash1',
    revision_hash: 'hash2',
    is_locked: false,
    locked_at: null,
    locked_by: null,
    created_at: '2026-12-23T08:00:00Z',
    created_by: { id: 1, username: 'admin' },
  },
  {
    id: 1,
    document: 1,
    revision_number: 1,
    parent_revision: null,
    restored_from_revision: null,
    restored_from_revision_number: null,
    file_version: 1,
    change_type: DocumentRevisionChangeType.Initial,
    comment: 'Initial',
    snapshot: {
      title: 'Invoice',
      checksum: 'abcdef123456',
      tags: [],
    },
    previous_hash: '',
    revision_hash: 'hash1',
    is_locked: true,
    locked_at: '2026-12-23T07:59:00Z',
    locked_by: { id: 1, username: 'admin' },
    created_at: '2026-12-23T07:58:00Z',
    created_by: { id: 1, username: 'admin' },
  },
]

describe('DocumentRevisionsComponent', () => {
  let component: DocumentRevisionsComponent
  let fixture: ComponentFixture<DocumentRevisionsComponent>
  let documentService: DocumentService
  let toastService: ToastService

  beforeEach(async () => {
    await TestBed.configureTestingModule({
      imports: [DocumentRevisionsComponent],
      providers: [
        DatePipe,
        provideHttpClient(withInterceptorsFromDi()),
        provideHttpClientTesting(),
      ],
    }).compileComponents()

    fixture = TestBed.createComponent(DocumentRevisionsComponent)
    documentService = TestBed.inject(DocumentService)
    toastService = TestBed.inject(ToastService)
    component = fixture.componentInstance
  })

  it('should load revisions and pre-select latest pair for comparison', () => {
    const spy = jest
      .spyOn(documentService, 'getRevisions')
      .mockReturnValue(of(mockRevisions))

    component.documentId = 1
    fixture.detectChanges()

    expect(spy).toHaveBeenCalledWith(1)
    expect(component.revisions()).toHaveLength(2)
    expect(component.selectedFromId()).toBe(1)
    expect(component.selectedToId()).toBe(2)
  })

  it('should create a manual checkpoint and reload revisions', () => {
    jest
      .spyOn(documentService, 'getRevisions')
      .mockReturnValue(of(mockRevisions))
    const createSpy = jest
      .spyOn(documentService, 'createRevision')
      .mockReturnValue(of({ ...mockRevisions[0], id: 3, revision_number: 3 }))

    component.documentId = 1
    component.canEdit = true
    component.checkpointComment = 'Approved'
    component.checkpointLock = true
    component.createCheckpoint()

    expect(createSpy).toHaveBeenCalledWith(1, 'Approved', true)
    expect(component.checkpointComment).toBe('')
    expect(component.checkpointLock).toBe(false)
  })

  it('should verify hash chain integrity and display status', () => {
    jest
      .spyOn(documentService, 'getRevisions')
      .mockReturnValue(of(mockRevisions))
    const verifySpy = jest
      .spyOn(documentService, 'verifyRevisions')
      .mockReturnValue(
        of({
          valid: true,
          revision_count: 2,
          locked_count: 1,
          document_revision_locked: false,
          head_revision_number: 2,
          head_revision_hash: 'hash2',
          errors: [],
        })
      )
    const toastSpy = jest.spyOn(toastService, 'showInfo')

    component.documentId = 1
    component.verifyIntegrity()

    expect(verifySpy).toHaveBeenCalledWith(1)
    expect(component.verification().valid).toBe(true)
    expect(toastSpy).toHaveBeenCalled()
  })

  it('should compare revisions and populate diff', () => {
    jest
      .spyOn(documentService, 'getRevisions')
      .mockReturnValue(of(mockRevisions))
    const diffSpy = jest
      .spyOn(documentService, 'diffRevisions')
      .mockReturnValue(
        of({
          from_revision: {
            id: 1,
            revision_number: 1,
            change_type: DocumentRevisionChangeType.Initial,
            comment: 'Initial',
            created_at: '2026-12-23T07:58:00Z',
          },
          to_revision: {
            id: 2,
            revision_number: 2,
            change_type: DocumentRevisionChangeType.Metadata,
            comment: 'Updated title',
            created_at: '2026-12-23T08:00:00Z',
          },
          metadata_changes: [
            {
              field: 'title',
              label: 'Title',
              old: 'Invoice',
              new: 'Invoice Updated',
            },
          ],
          content_changed: true,
          content_diff: '--- r1\n+++ r2\n@@ -1 +1 @@\n-old\n+new',
          lines_added: 1,
          lines_removed: 1,
        })
      )

    component.documentId = 1
    component.compareRevisions(1, 2)

    expect(diffSpy).toHaveBeenCalledWith(1, 1, 2)
    expect(component.diff().metadata_changes).toHaveLength(1)
    expect(component.getDiffLines()).toContain('+new')
  })

  it('should restore revision and emit documentChanged', () => {
    jest
      .spyOn(documentService, 'getRevisions')
      .mockReturnValue(of(mockRevisions))
    const restoreSpy = jest
      .spyOn(documentService, 'restoreRevision')
      .mockReturnValue(
        of({
          revision: {
            ...mockRevisions[0],
            id: 3,
            revision_number: 3,
            change_type: DocumentRevisionChangeType.Restore,
          },
          warnings: [],
        })
      )
    const changedSpy = jest.spyOn(component.documentChanged, 'emit')

    component.documentId = 1
    component.canEdit = true
    component.restoreRevision(mockRevisions[1])

    expect(restoreSpy).toHaveBeenCalledWith(1, 1)
    expect(changedSpy).toHaveBeenCalled()
  })

  it('should lock and unlock document revisions', () => {
    jest
      .spyOn(documentService, 'getRevisions')
      .mockReturnValue(of(mockRevisions))
    const lockSpy = jest
      .spyOn(documentService, 'lockDocumentRevisions')
      .mockReturnValue(of({ ...mockRevisions[0], is_locked: true }))
    const unlockSpy = jest
      .spyOn(documentService, 'unlockDocumentRevisions')
      .mockReturnValue(of({ revision_locked: false }))
    const changedSpy = jest.spyOn(component.documentChanged, 'emit')

    component.documentId = 1
    component.canEdit = true
    component.canUnlock = true
    component.lockComment = 'Archive'
    component.lockDocument()

    expect(lockSpy).toHaveBeenCalledWith(1, 'Archive')
    expect(changedSpy).toHaveBeenCalledTimes(1)

    component.revisionLocked = true
    component.lockComment = 'Need edit'
    component.unlockDocument()

    expect(unlockSpy).toHaveBeenCalledWith(1, 'Need edit')
    expect(changedSpy).toHaveBeenCalledTimes(2)
  })
})
