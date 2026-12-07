import { useCallback, useEffect, useState } from 'react';

import { fetchAPI } from '@/api/fetchApi';
import { useAuth } from '@/core/auth/Auth';

export type AdminOrganization = {
  id: string;
  name: string;
  last_sync: string | null;
};

export type AdminContextData = {
  is_organization_admin: boolean;
  features: { admin_reporting: boolean };
  user: { name: string | null; email: string };
  organizations: AdminOrganization[];
};

export type AdminContextResult =
  | { kind: 'ready'; data: AdminContextData }
  | { kind: 'disabled' }
  | { kind: 'error' };

let cached: AdminContextResult | null = null;

// Mounted hooks, told when the cached result changes, so the header shows a
// newly administered organization without a reload.
const listeners = new Set<(result: AdminContextResult) => void>();

function setCached(result: AdminContextResult): AdminContextResult {
  cached = result;
  listeners.forEach((listener) => listener(result));
  return result;
}

export function resetAdminContext(): void {
  cached = null;
}

export async function loadAdminContext(options?: {
  force?: boolean;
}): Promise<AdminContextResult> {
  if (!options?.force && cached) {
    return cached;
  }
  // Never rejects: a network or parse error is an error result.
  try {
    const response = await fetchAPI('admin/context', undefined, {
      logoutOn401: false,
    });
    if (response.status === 403) {
      const body = (await response.json()) as { error_name?: string };
      const result: AdminContextResult =
        body.error_name === 'FeatureNotEnabled'
          ? { kind: 'disabled' }
          : { kind: 'error' };
      if (result.kind === 'disabled') {
        setCached(result);
      }
      return result;
    }
    if (!response.ok) {
      return { kind: 'error' };
    }
    const data = (await response.json()) as AdminContextData;
    return setCached({ kind: 'ready', data });
  } catch {
    return { kind: 'error' };
  }
}

// Refreshes the organizations the user administers from Resana. Never
// rejects: on failure the backend keeps the stored organizations, which
// admin/context still returns.
export async function syncAdministeredOrganizations(): Promise<void> {
  try {
    await fetchAPI(
      'admin/organizations/synchronize',
      { method: 'POST' },
      { logoutOn401: false },
    );
  } catch {
    // Keep the stored organizations.
  }
}

// Syncs the administered organizations, then reads the context again.
export async function refreshAdministeredOrganizations(): Promise<AdminContextResult> {
  await syncAdministeredOrganizations();
  return loadAdminContext({ force: true });
}

// With syncOrganizations, the organizations are refreshed from Resana before
// the context is read, and loading stays true until both are done.
export function useAdminContext(options?: { syncOrganizations?: boolean }) {
  const syncOrganizations = options?.syncOrganizations ?? false;
  const { isAuthenticated, isAuthPending } = useAuth();
  const [result, setResult] = useState<AdminContextResult | null>(cached);
  const [loading, setLoading] = useState(syncOrganizations || !cached);

  useEffect(() => {
    if (isAuthPending) {
      return;
    }
    if (!isAuthenticated) {
      resetAdminContext();
      setResult(null);
      setLoading(false);
      return;
    }
    let cancelled = false;
    setLoading(syncOrganizations || cached === null);
    const load = syncOrganizations
      ? refreshAdministeredOrganizations()
      : loadAdminContext();
    void load.then((next) => {
      if (!cancelled) {
        setResult(next);
        setLoading(false);
      }
    });
    return () => {
      cancelled = true;
    };
  }, [isAuthenticated, isAuthPending, syncOrganizations]);

  useEffect(() => {
    listeners.add(setResult);
    return () => {
      listeners.delete(setResult);
    };
  }, []);

  // Background refresh: the page keeps showing the current result (no
  // loading state), and a transient error does not replace a ready one.
  const refresh = useCallback(async () => {
    const next = await loadAdminContext({ force: true });
    setResult((previous) =>
      next.kind === 'error' && previous?.kind === 'ready' ? previous : next,
    );
    return next;
  }, []);

  return { result, loading: isAuthPending || loading, refresh };
}
