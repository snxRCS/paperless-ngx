import {
  Component,
  EventEmitter,
  Input,
  OnDestroy,
  Output,
  inject,
  signal,
} from '@angular/core'
import { FormsModule } from '@angular/forms'
import { NgbTooltipModule } from '@ng-bootstrap/ng-bootstrap'
import { Subject, finalize, first, takeUntil } from 'rxjs'
import { BootstrapIconComponent } from 'src/app/components/common/bootstrap-icon/bootstrap-icon.component'
import { ConfirmButtonComponent } from 'src/app/components/common/confirm-button/confirm-button.component'
import {
  DocumentRevision,
  DocumentRevisionChangeType,
  DocumentRevisionDiff,
  DocumentRevisionVerificationResult,
} from 'src/app/data/document-revision'
import { CustomDatePipe } from 'src/app/pipes/custom-date.pipe'
import { DocumentService } from 'src/app/services/rest/document.service'
import { ToastService } from 'src/app/services/toast.service'

@Component({
  selector: 'pngx-document-revisions',
  templateUrl: './document-revisions.component.html',
  styleUrl: './document-revisions.component.scss',
  imports: [
    FormsModule,
    NgbTooltipModule,
    BootstrapIconComponent,
    ConfirmButtonComponent,
    CustomDatePipe,
  ],
})
export class DocumentRevisionsComponent implements OnDestroy {
  private readonly documentService = inject(DocumentService)
  private readonly toastService = inject(ToastService)
  private readonly destroy$ = new Subject<void>()

  readonly DocumentRevisionChangeType = DocumentRevisionChangeType

  private _documentId: number
  @Input()
  set documentId(id: number) {
    if (this._documentId !== id) {
      this._documentId = id
      this.resetTransientState()
      this.loadRevisions()
    }
  }
  get documentId(): number {
    return this._documentId
  }

  @Input() revisionLocked: boolean = false
  @Input() canEdit: boolean = false
  @Input() canUnlock: boolean = false

  @Output() documentChanged = new EventEmitter<void>()

  readonly loading = signal(false)
  readonly busy = signal(false)
  readonly revisions = signal<DocumentRevision[]>([])
  readonly verification = signal<DocumentRevisionVerificationResult | null>(
    null
  )
  readonly diff = signal<DocumentRevisionDiff | null>(null)
  readonly diffLoading = signal(false)
  readonly selectedFromId = signal<number | null>(null)
  readonly selectedToId = signal<number | null>(null)

  checkpointComment: string = ''
  checkpointLock: boolean = false
  lockComment: string = ''

  ngOnDestroy(): void {
    this.destroy$.next()
    this.destroy$.complete()
  }

  private resetTransientState(): void {
    this.verification.set(null)
    this.diff.set(null)
    this.selectedFromId.set(null)
    this.selectedToId.set(null)
    this.checkpointComment = ''
    this.checkpointLock = false
    this.lockComment = ''
  }

  loadRevisions(): void {
    if (!this._documentId) return
    this.loading.set(true)
    this.documentService
      .getRevisions(this._documentId)
      .pipe(
        first(),
        finalize(() => this.loading.set(false)),
        takeUntil(this.destroy$)
      )
      .subscribe({
        next: (revisions) => {
          this.revisions.set(revisions)
          if (revisions.length >= 2) {
            const latestId = revisions[0].id
            const previousId = revisions[1].id
            if (this.selectedToId() === null) {
              this.selectedToId.set(latestId)
            }
            if (this.selectedFromId() === null) {
              this.selectedFromId.set(previousId)
            }
          } else if (revisions.length === 1) {
            this.selectedFromId.set(revisions[0].id)
            this.selectedToId.set(revisions[0].id)
          }
        },
        error: (error) => {
          this.toastService.showError(
            $localize`Error loading document revisions`,
            error
          )
        },
      })
  }

  createCheckpoint(): void {
    if (
      !this._documentId ||
      !this.canEdit ||
      this.revisionLocked ||
      this.busy()
    ) {
      return
    }
    this.busy.set(true)
    const comment = this.checkpointComment.trim()
    const lock = this.checkpointLock
    this.documentService
      .createRevision(this._documentId, comment, lock)
      .pipe(
        first(),
        finalize(() => this.busy.set(false)),
        takeUntil(this.destroy$)
      )
      .subscribe({
        next: (revision) => {
          this.checkpointComment = ''
          this.checkpointLock = false
          this.toastService.showInfo(
            $localize`Created revision #${revision.revision_number}.`
          )
          this.loadRevisions()
        },
        error: (error) => {
          this.toastService.showError(
            $localize`Error creating revision checkpoint`,
            error
          )
        },
      })
  }

  verifyIntegrity(): void {
    if (!this._documentId || this.busy()) return
    this.busy.set(true)
    this.documentService
      .verifyRevisions(this._documentId)
      .pipe(
        first(),
        finalize(() => this.busy.set(false)),
        takeUntil(this.destroy$)
      )
      .subscribe({
        next: (result) => {
          this.verification.set(result)
          if (result.valid) {
            this.toastService.showInfo(
              $localize`Revision hash chain verified (${result.revision_count} revisions).`
            )
          } else {
            this.toastService.showError(
              $localize`Revision chain verification detected ${result.errors.length} issue(s).`
            )
          }
        },
        error: (error) => {
          this.toastService.showError(
            $localize`Error verifying revision chain`,
            error
          )
        },
      })
  }

  compareRevisions(fromId?: number, toId?: number): void {
    const resolvedFrom = fromId ?? this.selectedFromId()
    const resolvedTo = toId ?? this.selectedToId()
    if (!this._documentId || !resolvedFrom || !resolvedTo) return

    this.selectedFromId.set(resolvedFrom)
    this.selectedToId.set(resolvedTo)
    this.diffLoading.set(true)
    this.documentService
      .diffRevisions(this._documentId, resolvedFrom, resolvedTo)
      .pipe(
        first(),
        finalize(() => this.diffLoading.set(false)),
        takeUntil(this.destroy$)
      )
      .subscribe({
        next: (diffResult) => {
          this.diff.set(diffResult)
        },
        error: (error) => {
          this.toastService.showError(
            $localize`Error comparing revisions`,
            error
          )
        },
      })
  }

  compareWithLatest(revision: DocumentRevision): void {
    const list = this.revisions()
    if (!list.length) return
    const latest = list[0]
    const targetTo =
      latest.id === revision.id && list.length > 1 ? list[1].id : latest.id
    this.compareRevisions(revision.id, targetTo)
  }

  sealRevision(revision: DocumentRevision): void {
    if (
      !this._documentId ||
      !this.canEdit ||
      revision.is_locked ||
      this.busy()
    ) {
      return
    }
    this.busy.set(true)
    this.documentService
      .lockRevision(this._documentId, revision.id)
      .pipe(
        first(),
        finalize(() => this.busy.set(false)),
        takeUntil(this.destroy$)
      )
      .subscribe({
        next: () => {
          this.toastService.showInfo(
            $localize`Sealed revision #${revision.revision_number} and earlier revisions.`
          )
          this.loadRevisions()
        },
        error: (error) => {
          this.toastService.showError($localize`Error sealing revision`, error)
        },
      })
  }

  restoreRevision(revision: DocumentRevision): void {
    if (
      !this._documentId ||
      !this.canEdit ||
      this.revisionLocked ||
      this.busy()
    ) {
      return
    }
    this.busy.set(true)
    this.documentService
      .restoreRevision(this._documentId, revision.id)
      .pipe(
        first(),
        finalize(() => this.busy.set(false)),
        takeUntil(this.destroy$)
      )
      .subscribe({
        next: (res) => {
          this.toastService.showInfo(
            $localize`Restored revision #${revision.revision_number} as revision #${res.revision.revision_number}.`
          )
          if (res.warnings?.length) {
            this.toastService.showInfo(res.warnings.join(' '))
          }
          this.loadRevisions()
          this.documentChanged.emit()
        },
        error: (error) => {
          this.toastService.showError(
            $localize`Error restoring revision`,
            error
          )
        },
      })
  }

  lockDocument(): void {
    if (
      !this._documentId ||
      !this.canEdit ||
      this.revisionLocked ||
      this.busy()
    ) {
      return
    }
    this.busy.set(true)
    this.documentService
      .lockDocumentRevisions(this._documentId, this.lockComment.trim())
      .pipe(
        first(),
        finalize(() => this.busy.set(false)),
        takeUntil(this.destroy$)
      )
      .subscribe({
        next: () => {
          this.lockComment = ''
          this.toastService.showInfo(
            $localize`Document locked against modifications and deletion.`
          )
          this.loadRevisions()
          this.documentChanged.emit()
        },
        error: (error) => {
          this.toastService.showError($localize`Error locking document`, error)
        },
      })
  }

  unlockDocument(): void {
    if (
      !this._documentId ||
      !this.canUnlock ||
      !this.revisionLocked ||
      this.busy()
    ) {
      return
    }
    this.busy.set(true)
    this.documentService
      .unlockDocumentRevisions(this._documentId, this.lockComment.trim())
      .pipe(
        first(),
        finalize(() => this.busy.set(false)),
        takeUntil(this.destroy$)
      )
      .subscribe({
        next: () => {
          this.lockComment = ''
          this.toastService.showInfo($localize`Document revision lock removed.`)
          this.loadRevisions()
          this.documentChanged.emit()
        },
        error: (error) => {
          this.toastService.showError(
            $localize`Error unlocking document`,
            error
          )
        },
      })
  }

  getChangeTypeLabel(changeType: DocumentRevisionChangeType | string): string {
    switch (changeType) {
      case DocumentRevisionChangeType.Initial:
        return $localize`Initial`
      case DocumentRevisionChangeType.Metadata:
        return $localize`Metadata`
      case DocumentRevisionChangeType.Content:
        return $localize`Content`
      case DocumentRevisionChangeType.FileVersion:
        return $localize`File version`
      case DocumentRevisionChangeType.Manual:
        return $localize`Checkpoint`
      case DocumentRevisionChangeType.Restore:
        return $localize`Restored`
      case DocumentRevisionChangeType.Seal:
        return $localize`Sealed`
      default:
        return changeType
    }
  }

  formatDiffValue(value: any): string {
    if (value === null || value === undefined) {
      return '—'
    }
    if (Array.isArray(value)) {
      if (value.length === 0) return '—'
      return value
        .map((item) => {
          if (item && typeof item === 'object') {
            if ('field_name' in item) {
              return `${item.field_name}: ${item.value ?? '—'}`
            }
            if ('name' in item) {
              return String(item.name)
            }
          }
          return JSON.stringify(item)
        })
        .join(', ')
    }
    if (typeof value === 'object') {
      if ('name' in value) {
        return String(value.name)
      }
      return JSON.stringify(value)
    }
    return String(value)
  }

  getDiffLines(): string[] {
    const text = this.diff()?.content_diff ?? ''
    return text ? text.split('\n') : []
  }
}
