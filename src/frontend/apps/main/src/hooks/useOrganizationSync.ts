import { useCallback, useEffect, useRef, useState } from 'react';

import { fetchAPI } from '@/api/fetchApi';
import { lastSyncAdvanced } from '@/app/org-admin/sync';
import { RESANA_RETURN_STORAGE_KEY } from '@/core/migrationTarget';
import { redirectTo } from '@/core/navigation';
import { AdminContextResult, AdminOrganization } from '@/hooks/useAdminContext';

const POLL_MS = 5000;
const UNAVAILABLE =
  'Le service est momentanément indisponible, veuillez réessayer dans quelques instants.';
const SYNC_FAILED = "L'actualisation a échoué. Veuillez réessayer.";
const RESANA_LOGIN_FAILED =
  "La connexion à Resana n'a pas abouti. Veuillez réessayer.";

type SyncState = 'pending' | 'success' | 'failure';

/** State of a queued refresh, or null when it cannot be read right now. */
async function fetchSyncState(
  organizationId: string,
  taskId: string,
): Promise<SyncState | null> {
  try {
    const response = await fetchAPI(
      `admin/organizations/${encodeURIComponent(organizationId)}/synchronize/${encodeURIComponent(taskId)}`,
      undefined,
      { logoutOn401: false },
    );
    if (!response.ok) {
      return null;
    }
    const body = (await response.json()) as { state?: SyncState };
    return body.state ?? null;
  } catch {
    return null;
  }
}
// Used when the POST does not say how long the backend holds its sync lock.
const DEFAULT_TIMEOUT_MS = 900_000;

export type SyncFeedback =
  | { kind: 'idle' }
  | { kind: 'syncing' }
  | { kind: 'success' }
  | { kind: 'timeout' }
  | { kind: 'reconnect' }
  | { kind: 'error'; messageKey: string };

type Options = {
  organizationId: string;
  organizations: AdminOrganization[];
  refreshContext: () => Promise<AdminContextResult>;
  onSyncComplete: () => void;
};

export function useOrganizationSync({
  organizationId,
  organizations,
  refreshContext,
  onSyncComplete,
}: Options) {
  const [feedback, setFeedback] = useState<SyncFeedback>({ kind: 'idle' });
  const pollRef = useRef<ReturnType<typeof setInterval> | null>(null);
  const timeoutRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const inFlightRef = useRef(false);
  // Identifies the sync in progress: a response of an earlier sync, which
  // may arrive after a retry, must not touch the current one.
  const syncRef = useRef<object | null>(null);

  const organizationIdRef = useRef(organizationId);
  const stopPolling = useCallback(() => {
    if (pollRef.current) {
      clearInterval(pollRef.current);
      pollRef.current = null;
    }
    if (timeoutRef.current) {
      clearTimeout(timeoutRef.current);
      timeoutRef.current = null;
    }
  }, []);

  useEffect(() => () => stopPolling(), [stopPolling]);

  useEffect(() => {
    organizationIdRef.current = organizationId;
    syncRef.current = null;
    stopPolling();
    inFlightRef.current = false;
    setFeedback({ kind: 'idle' });
  }, [organizationId, stopPolling]);

  const pollContext = useCallback(
    async (baseline: string | null, sync: object) => {
      const next = await refreshContext();
      if (next.kind !== 'ready') {
        return;
      }
      const current = next.data.organizations.find(
        (item) => item.id === organizationId,
      );
      if (
        organizationIdRef.current !== organizationId ||
        syncRef.current !== sync
      ) {
        return;
      }
      if (lastSyncAdvanced(baseline, current?.last_sync)) {
        stopPolling();
        inFlightRef.current = false;
        setFeedback({ kind: 'success' });
        onSyncComplete();
      }
    },
    [onSyncComplete, organizationId, refreshContext, stopPolling],
  );

  // A failed task never moves last_sync: read its state so the admin does
  // not wait for the timeout. An unreadable state keeps polling.
  const poll = useCallback(
    async (baseline: string | null, taskId: string | null, sync: object) => {
      if (taskId) {
        const state = await fetchSyncState(organizationId, taskId);
        if (
          organizationIdRef.current !== organizationId ||
          syncRef.current !== sync
        ) {
          return;
        }
        if (state === 'failure') {
          stopPolling();
          inFlightRef.current = false;
          setFeedback({ kind: 'error', messageKey: SYNC_FAILED });
          return;
        }
      }
      await pollContext(baseline, sync);
    },
    [organizationId, pollContext, stopPolling],
  );

  const startSync = useCallback(async () => {
    if (inFlightRef.current) {
      return;
    }
    inFlightRef.current = true;
    const org = organizations.find((item) => item.id === organizationId);
    const baseline = org?.last_sync ?? null;
    setFeedback({ kind: 'syncing' });
    let response: Response;
    let errorName: string | undefined;
    let taskId: string | null = null;
    let timeoutMs = DEFAULT_TIMEOUT_MS;
    try {
      response = await fetchAPI(
        `admin/organizations/${encodeURIComponent(organizationId)}/synchronize`,
        { method: 'POST' },
        { logoutOn401: false },
      );
      if (response.status === 403) {
        const body = (await response.json()) as { error_name?: string };
        errorName = body.error_name;
      } else if (response.ok) {
        const body = (await response.json()) as {
          task_id?: string;
          timeout_seconds?: number;
        };
        taskId = body.task_id ?? null;
        if (
          typeof body.timeout_seconds === 'number' &&
          body.timeout_seconds > 0
        ) {
          timeoutMs = body.timeout_seconds * 1000;
        }
      }
    } catch {
      inFlightRef.current = false;
      setFeedback({ kind: 'error', messageKey: UNAVAILABLE });
      return;
    }
    if (response.status === 403 && errorName === 'ResanaTokenRequired') {
      inFlightRef.current = false;
      setFeedback({ kind: 'reconnect' });
      return;
    }
    if (response.status === 403) {
      const messageKey =
        errorName === 'FeatureNotEnabled'
          ? "L'administration n'est pas disponible."
          : errorName === 'NotOrganizationAdmin'
            ? 'Vous n’administrez pas cette organisation.'
            : UNAVAILABLE;
      inFlightRef.current = false;
      setFeedback({ kind: 'error', messageKey });
      return;
    }
    if (!response.ok) {
      inFlightRef.current = false;
      setFeedback({ kind: 'error', messageKey: UNAVAILABLE });
      return;
    }
    stopPolling();
    const sync = {};
    syncRef.current = sync;
    // A slow server must not pile up ticks: skip one while the previous
    // tick of this sync is still waiting for its answers.
    let busy = false;
    const tick = () => {
      if (busy) {
        return;
      }
      busy = true;
      void poll(baseline, taskId, sync).finally(() => {
        busy = false;
      });
    };
    pollRef.current = setInterval(tick, POLL_MS);
    timeoutRef.current = setTimeout(() => {
      stopPolling();
      inFlightRef.current = false;
      setFeedback({ kind: 'timeout' });
    }, timeoutMs);
    tick();
  }, [organizationId, organizations, poll, stopPolling]);

  // Log in to Resana again and come back to this page, not to /connect.
  const reconnect = useCallback(async () => {
    sessionStorage.setItem(
      RESANA_RETURN_STORAGE_KEY,
      `${window.location.pathname}${window.location.search}`,
    );
    try {
      const response = await fetchAPI('resana/auth/connect', undefined, {
        logoutOn401: false,
      });
      if (response.ok) {
        const body = (await response.json()) as { authorize_url: string };
        redirectTo(body.authorize_url);
        return;
      }
    } catch {
      // Reported below.
    }
    sessionStorage.removeItem(RESANA_RETURN_STORAGE_KEY);
    setFeedback({ kind: 'error', messageKey: UNAVAILABLE });
  }, []);

  // The Resana login started by reconnect came back with an error.
  const reportResanaLoginFailure = useCallback(() => {
    setFeedback({ kind: 'error', messageKey: RESANA_LOGIN_FAILED });
  }, []);

  return {
    syncing: feedback.kind === 'syncing',
    feedback,
    dismissFeedback: () => setFeedback({ kind: 'idle' }),
    startSync,
    reconnect,
    reportResanaLoginFailure,
  };
}
