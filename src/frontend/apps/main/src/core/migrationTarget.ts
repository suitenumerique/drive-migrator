export type MigrationTarget = 'lasuite-fichiers' | 'archive-zip';

export const MIGRATION_TARGET_STORAGE_KEY = 'migration_target';
export const MIGRATION_RETURN_STORAGE_KEY = 'migration_return';
// Page to open after the Resana login instead of /connect, e.g. /org-admin.
export const RESANA_RETURN_STORAGE_KEY = 'resana_return';

export const isMigrationTarget = (
  value: string | null,
): value is MigrationTarget =>
  value === 'lasuite-fichiers' || value === 'archive-zip';

export const needsProConnect = (target: MigrationTarget) =>
  target === 'lasuite-fichiers';

export const getConnectPath = (target: MigrationTarget) =>
  `/connect?target=${target}`;

/** Send the user to the Resana login of the migration target they chose. */
export const reconnectToResana = () => {
  const stored = sessionStorage.getItem(MIGRATION_TARGET_STORAGE_KEY);
  const target = isMigrationTarget(stored) ? stored : 'lasuite-fichiers';
  window.location.replace(getConnectPath(target));
};

/** The stored return path of the Resana login, cleared once read. */
export const takeResanaReturnPath = (): string | null => {
  const path = sessionStorage.getItem(RESANA_RETURN_STORAGE_KEY);
  sessionStorage.removeItem(RESANA_RETURN_STORAGE_KEY);
  // A same-origin path only: never a protocol-relative or absolute URL.
  return path?.startsWith('/') && !path.startsWith('//') ? path : null;
};

export const getMigrationDestination = (
  target: MigrationTarget,
): 'archive' | 'drive' => (target === 'archive-zip' ? 'archive' : 'drive');
