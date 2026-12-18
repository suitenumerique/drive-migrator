export enum WorkspaceStatus {
  NONE = 'NONE',
  PENDING = 'PENDING',
  SUCCESS = 'SUCCESS',
  FAILURE = 'FAILURE',
}

// Integrity check of the latest run, null when that run was not checked.
export interface WorkspaceIntegrity {
  migrated_files_count: number;
  source_files_count: number;
  // null when no destination was checked file by file (e.g. archive).
  sent_files_count: number | null;
  is_check_passed: boolean | null;
}

export interface Workspace {
  id: string;
  title: string;
  status: WorkspaceStatus;
  source_type?: string;
  destination_statuses: Record<string, WorkspaceStatus>;
  destination_metadata: Record<string, Record<string, unknown>>;
  is_truncated: boolean;
  integrity: WorkspaceIntegrity | null;
  // The user may resume its failed Drive migration.
  is_resumable: boolean;
  // Why the user may not resume its failed migration, if resumption is on.
  resume_blocker: ResumeBlocker | null;
}

export type ResumeBlocker = 'not_drive' | 'other_user';

// Some source files did not make it, or the check found an unexplained loss.
// Sent files include those still under malware analysis, which are no loss.
export const hasIntegrityGap = (integrity: WorkspaceIntegrity | null) =>
  !!integrity &&
  ((integrity.sent_files_count ?? integrity.migrated_files_count) !==
    integrity.source_files_count ||
    integrity.is_check_passed === false);
