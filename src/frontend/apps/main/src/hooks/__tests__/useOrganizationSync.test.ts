import { act, renderHook } from '@testing-library/react';

import { fetchAPI } from '@/api/fetchApi';
import { RESANA_RETURN_STORAGE_KEY } from '@/core/migrationTarget';
import { redirectTo } from '@/core/navigation';
import { AdminOrganization } from '@/hooks/useAdminContext';

import { useOrganizationSync } from '../useOrganizationSync';

jest.mock('@/api/fetchApi', () => ({ fetchAPI: jest.fn() }));
jest.mock('@/core/navigation', () => ({ redirectTo: jest.fn() }));

const mockFetchAPI = fetchAPI as jest.MockedFunction<typeof fetchAPI>;

/** URLs of the POST calls that queue a refresh, without the state polls. */
const syncPosts = () =>
  mockFetchAPI.mock.calls
    .filter(([, init]) => init?.method === 'POST')
    .map(([input]) => String(input));

const organizations: AdminOrganization[] = [
  { id: 'org-a', name: 'Alpha', last_sync: null },
  { id: 'org-b', name: 'Beta', last_sync: null },
];

const ready = {
  kind: 'ready' as const,
  data: {
    is_organization_admin: true,
    features: { admin_reporting: true },
    user: { name: null, email: 'a@example.com' },
    organizations,
  },
};

describe('useOrganizationSync', () => {
  beforeEach(() => {
    jest.useFakeTimers();
    mockFetchAPI.mockReset();
    mockFetchAPI.mockResolvedValue({
      ok: true,
      status: 202,
      json: () => Promise.resolve({ task_id: 'task-1' }),
    } as Response);
  });

  afterEach(() => {
    jest.useRealTimers();
  });

  it('drops an in-flight sync when the organization changes', async () => {
    const refreshContext = jest.fn().mockResolvedValue(ready);
    const { result, rerender } = renderHook(
      ({ organizationId }) =>
        useOrganizationSync({
          organizationId,
          organizations,
          refreshContext,
          onSyncComplete: jest.fn(),
        }),
      { initialProps: { organizationId: 'org-a' } },
    );

    await act(async () => {
      await result.current.startSync();
    });
    expect(result.current.feedback.kind).toBe('syncing');

    rerender({ organizationId: 'org-b' });

    expect(result.current.feedback.kind).toBe('idle');

    await act(async () => {
      await result.current.startSync();
    });

    const posts = syncPosts();
    expect(posts).toHaveLength(2);
    expect(posts[1]).toContain('admin/organizations/org-b/synchronize');
  });

  it('reports success once last_sync advances, then stops polling', async () => {
    const synced = {
      ...ready,
      data: {
        ...ready.data,
        organizations: organizations.map((item) =>
          item.id === 'org-a'
            ? { ...item, last_sync: '2026-12-07T10:00:00Z' }
            : item,
        ),
      },
    };
    const refreshContext = jest
      .fn()
      .mockResolvedValueOnce(ready)
      .mockResolvedValue(synced);
    const onSyncComplete = jest.fn();
    const { result } = renderHook(() =>
      useOrganizationSync({
        organizationId: 'org-a',
        organizations,
        refreshContext,
        onSyncComplete,
      }),
    );

    await act(async () => {
      await result.current.startSync();
    });
    expect(result.current.feedback.kind).toBe('syncing');
    expect(onSyncComplete).not.toHaveBeenCalled();

    await act(async () => {
      jest.advanceTimersByTime(5000);
      await Promise.resolve();
    });

    expect(result.current.feedback.kind).toBe('success');
    expect(onSyncComplete).toHaveBeenCalledTimes(1);

    const calls = refreshContext.mock.calls.length;
    act(() => {
      jest.advanceTimersByTime(30_000);
    });
    expect(refreshContext).toHaveBeenCalledTimes(calls);
  });

  it('times out when last_sync never advances, and allows a retry', async () => {
    const refreshContext = jest.fn().mockResolvedValue(ready);
    const onSyncComplete = jest.fn();
    const { result } = renderHook(() =>
      useOrganizationSync({
        organizationId: 'org-a',
        organizations,
        refreshContext,
        onSyncComplete,
      }),
    );

    await act(async () => {
      await result.current.startSync();
    });
    await act(async () => {
      jest.advanceTimersByTime(900_000);
      await Promise.resolve();
    });

    expect(result.current.feedback.kind).toBe('timeout');
    expect(onSyncComplete).not.toHaveBeenCalled();

    await act(async () => {
      await result.current.startSync();
    });
    expect(syncPosts()).toHaveLength(2);
    expect(result.current.feedback.kind).toBe('syncing');
  });

  it('times out after the delay the backend returns', async () => {
    mockFetchAPI.mockResolvedValue({
      ok: true,
      status: 202,
      json: () => Promise.resolve({ task_id: 'task-1', timeout_seconds: 60 }),
    } as Response);
    const { result } = renderHook(() =>
      useOrganizationSync({
        organizationId: 'org-a',
        organizations,
        refreshContext: jest.fn().mockResolvedValue(ready),
        onSyncComplete: jest.fn(),
      }),
    );

    await act(async () => {
      await result.current.startSync();
    });
    act(() => {
      jest.advanceTimersByTime(59_000);
    });
    expect(result.current.feedback.kind).toBe('syncing');

    act(() => {
      jest.advanceTimersByTime(1_000);
    });
    expect(result.current.feedback.kind).toBe('timeout');
  });

  it('stops waiting and reports an error when the task fails', async () => {
    mockFetchAPI.mockImplementation((input) =>
      Promise.resolve(
        String(input).endsWith('/synchronize/task-1')
          ? ({
              ok: true,
              status: 200,
              json: () => Promise.resolve({ state: 'failure' }),
            } as Response)
          : ({
              ok: true,
              status: 202,
              json: () => Promise.resolve({ task_id: 'task-1' }),
            } as Response),
      ),
    );
    const refreshContext = jest.fn().mockResolvedValue(ready);
    const { result } = renderHook(() =>
      useOrganizationSync({
        organizationId: 'org-a',
        organizations,
        refreshContext,
        onSyncComplete: jest.fn(),
      }),
    );

    await act(async () => {
      await result.current.startSync();
    });

    expect(result.current.feedback).toEqual({
      kind: 'error',
      messageKey: "L'actualisation a échoué. Veuillez réessayer.",
    });
    expect(String(mockFetchAPI.mock.calls[1][0])).toContain(
      'admin/organizations/org-a/synchronize/task-1',
    );
    expect(refreshContext).not.toHaveBeenCalled();

    act(() => {
      jest.advanceTimersByTime(30_000);
    });
    expect(mockFetchAPI).toHaveBeenCalledTimes(2);
  });

  it('ignores a late failure of an earlier sync after a retry', async () => {
    const json = (body: unknown, status = 200) =>
      ({ ok: true, status, json: () => Promise.resolve(body) }) as Response;
    let resolveLate: (response: Response) => void = () => {};
    const statusAnswers: Promise<Response>[] = [
      new Promise((resolve) => {
        resolveLate = resolve;
      }),
    ];
    mockFetchAPI.mockImplementation((input) =>
      String(input).includes('/synchronize/')
        ? (statusAnswers.shift() ?? Promise.resolve(json({ state: 'pending' })))
        : Promise.resolve(json({ task_id: 'task-1' }, 202)),
    );
    const { result } = renderHook(() =>
      useOrganizationSync({
        organizationId: 'org-a',
        organizations,
        refreshContext: jest.fn().mockResolvedValue(ready),
        onSyncComplete: jest.fn(),
      }),
    );

    // Sync A: its first state read hangs until A times out.
    await act(async () => {
      await result.current.startSync();
    });
    act(() => {
      jest.advanceTimersByTime(900_000);
    });
    expect(result.current.feedback.kind).toBe('timeout');

    // Sync B starts, then the hanging read of A answers failure.
    await act(async () => {
      await result.current.startSync();
    });
    await act(async () => {
      resolveLate(json({ state: 'failure' }));
      await Promise.resolve();
    });

    expect(result.current.feedback.kind).toBe('syncing');
  });

  it('skips a tick while the previous one is still waiting', async () => {
    let statusCalls = 0;
    mockFetchAPI.mockImplementation((input) => {
      if (String(input).includes('/synchronize/')) {
        statusCalls += 1;
        return new Promise<Response>(() => {});
      }
      return Promise.resolve({
        ok: true,
        status: 202,
        json: () => Promise.resolve({ task_id: 'task-1' }),
      } as Response);
    });
    const { result } = renderHook(() =>
      useOrganizationSync({
        organizationId: 'org-a',
        organizations,
        refreshContext: jest.fn().mockResolvedValue(ready),
        onSyncComplete: jest.fn(),
      }),
    );

    await act(async () => {
      await result.current.startSync();
    });
    act(() => {
      jest.advanceTimersByTime(30_000);
    });

    expect(statusCalls).toBe(1);
  });

  it('keeps waiting while the task is pending', async () => {
    mockFetchAPI.mockImplementation((input) =>
      Promise.resolve(
        String(input).endsWith('/synchronize/task-1')
          ? ({
              ok: true,
              status: 200,
              json: () => Promise.resolve({ state: 'pending' }),
            } as Response)
          : ({
              ok: true,
              status: 202,
              json: () => Promise.resolve({ task_id: 'task-1' }),
            } as Response),
      ),
    );
    const refreshContext = jest.fn().mockResolvedValue(ready);
    const { result } = renderHook(() =>
      useOrganizationSync({
        organizationId: 'org-a',
        organizations,
        refreshContext,
        onSyncComplete: jest.fn(),
      }),
    );

    await act(async () => {
      await result.current.startSync();
    });

    expect(result.current.feedback.kind).toBe('syncing');
    expect(refreshContext).toHaveBeenCalled();
  });

  it('asks the admin to reconnect when the Resana token is invalid', async () => {
    mockFetchAPI.mockResolvedValueOnce({
      ok: false,
      status: 403,
      json: () => Promise.resolve({ error_name: 'ResanaTokenRequired' }),
    } as Response);
    const refreshContext = jest.fn().mockResolvedValue(ready);
    const { result } = renderHook(() =>
      useOrganizationSync({
        organizationId: 'org-a',
        organizations,
        refreshContext,
        onSyncComplete: jest.fn(),
      }),
    );

    await act(async () => {
      await result.current.startSync();
    });

    expect(result.current.feedback).toEqual({ kind: 'reconnect' });
    expect(result.current.syncing).toBe(false);
    expect(refreshContext).not.toHaveBeenCalled();
  });

  it('stores the return path before it opens the Resana login', async () => {
    window.history.replaceState(null, '', '/org-admin/?organization=org-a');
    let storedAtFetch: string | null = null;
    mockFetchAPI.mockImplementationOnce(() => {
      storedAtFetch = sessionStorage.getItem(RESANA_RETURN_STORAGE_KEY);
      return Promise.resolve({
        ok: true,
        status: 200,
        json: () =>
          Promise.resolve({ authorize_url: 'https://keycloak.example/auth' }),
      } as Response);
    });
    const { result } = renderHook(() =>
      useOrganizationSync({
        organizationId: 'org-a',
        organizations,
        refreshContext: jest.fn().mockResolvedValue(ready),
        onSyncComplete: jest.fn(),
      }),
    );

    await act(async () => {
      await result.current.reconnect();
    });

    expect(storedAtFetch).toBe('/org-admin/?organization=org-a');
    expect(redirectTo).toHaveBeenCalledWith('https://keycloak.example/auth');
    sessionStorage.clear();
  });

  it('reports a failed Resana login', () => {
    const { result } = renderHook(() =>
      useOrganizationSync({
        organizationId: 'org-a',
        organizations,
        refreshContext: jest.fn().mockResolvedValue(ready),
        onSyncComplete: jest.fn(),
      }),
    );

    act(() => {
      result.current.reportResanaLoginFailure();
    });

    expect(result.current.feedback).toEqual({
      kind: 'error',
      messageKey: "La connexion à Resana n'a pas abouti. Veuillez réessayer.",
    });
  });

  it('keeps no return path when the Resana login cannot start', async () => {
    mockFetchAPI.mockResolvedValueOnce({
      ok: false,
      status: 500,
      json: () => Promise.resolve({}),
    } as Response);
    const { result } = renderHook(() =>
      useOrganizationSync({
        organizationId: 'org-a',
        organizations,
        refreshContext: jest.fn().mockResolvedValue(ready),
        onSyncComplete: jest.fn(),
      }),
    );

    await act(async () => {
      await result.current.reconnect();
    });

    expect(mockFetchAPI.mock.calls[0][0]).toBe('resana/auth/connect');
    expect(sessionStorage.getItem(RESANA_RETURN_STORAGE_KEY)).toBeNull();
    expect(result.current.feedback.kind).toBe('error');
  });

  it('reports a network error and lets the admin retry', async () => {
    mockFetchAPI.mockRejectedValueOnce(new TypeError('Failed to fetch'));
    const { result } = renderHook(() =>
      useOrganizationSync({
        organizationId: 'org-a',
        organizations,
        refreshContext: jest.fn().mockResolvedValue(ready),
        onSyncComplete: jest.fn(),
      }),
    );

    await act(async () => {
      await result.current.startSync();
    });
    expect(result.current.feedback.kind).toBe('error');

    await act(async () => {
      await result.current.startSync();
    });
    expect(syncPosts()).toHaveLength(2);
    expect(result.current.feedback.kind).toBe('syncing');
  });
});
