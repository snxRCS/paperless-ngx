import { User } from './user'

export enum DocumentRevisionChangeType {
  Initial = 'initial',
  Metadata = 'metadata',
  Content = 'content',
  FileVersion = 'file_version',
  Manual = 'manual',
  Restore = 'restore',
  Seal = 'seal',
}

export interface DocumentRevisionNamedRef {
  id: number
  name: string
}

export interface DocumentRevisionCustomFieldSnapshot {
  field: number
  field_name?: string
  data_type?: string
  value: any
}

export interface DocumentRevisionSnapshot {
  title?: string
  created?: string
  correspondent?: DocumentRevisionNamedRef | null
  document_type?: DocumentRevisionNamedRef | null
  storage_path?: DocumentRevisionNamedRef | null
  archive_serial_number?: number | null
  owner_id?: number | null
  tags?: DocumentRevisionNamedRef[]
  custom_fields?: DocumentRevisionCustomFieldSnapshot[]
  content?: string
  file_version_id?: number | null
  version_label?: string | null
  original_filename?: string | null
  mime_type?: string | null
  page_count?: number | null
  checksum?: string | null
  archive_checksum?: string | null
}

export interface DocumentRevision {
  id: number
  document: number
  revision_number: number
  parent_revision?: number | null
  restored_from_revision?: number | null
  restored_from_revision_number?: number | null
  file_version?: number | null
  change_type: DocumentRevisionChangeType
  comment: string
  snapshot: DocumentRevisionSnapshot
  previous_hash: string
  revision_hash: string
  is_locked: boolean
  locked_at?: string | null
  locked_by?: User | null
  created_at: string
  created_by?: User | null
}

export interface DocumentRevisionSummary {
  id: number
  revision_number: number
  change_type: DocumentRevisionChangeType
  comment: string
  created_at: string
}

export interface DocumentRevisionMetadataDiff {
  field: string
  label: string
  old: any
  new: any
}

export interface DocumentRevisionDiff {
  from_revision: DocumentRevisionSummary
  to_revision: DocumentRevisionSummary
  metadata_changes: DocumentRevisionMetadataDiff[]
  content_changed: boolean
  content_diff: string
  lines_added: number
  lines_removed: number
}

export interface DocumentRevisionVerificationError {
  revision_id: number
  revision_number: number
  code: string
  detail: string
}

export interface DocumentRevisionVerificationResult {
  valid: boolean
  revision_count: number
  locked_count: number
  document_revision_locked: boolean
  head_revision_number?: number | null
  head_revision_hash?: string | null
  errors: DocumentRevisionVerificationError[]
}

export interface DocumentRevisionRestoreRequest {
  comment?: string
  restore_metadata?: boolean
  restore_content?: boolean
  restore_file_version?: boolean
}

export interface DocumentRevisionRestoreResponse {
  revision: DocumentRevision
  warnings: string[]
}
