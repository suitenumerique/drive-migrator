import { act, renderHook, waitFor } from '@testing-library/react';

import { fetchAPI } from '@/api/fetchApi';

import {
  refreshAdministeredOrganizations,
  resetAdminContext,
  useAdminContext,
} from '../useAdminContext';

jest.mock('@/api/fetchApi', () => ({ fetchAPI: jest.fn() }));
jest.mock('@/core/auth/Auth', () => ({
  useAuth: () => ({ isAuthenticated: true, isAuthPending: false }),
}));

const mockFetchAPI = fetchAPI as jest.MockedFunction<typeof fetchAPI>;

const context = {
  is_organization_admin: true,
  features: { admin_reporting: true },
  user: { name: null, email: 'a@example.com' },
  organizations: [{ id: 'org-a', name: 'Alpha', last_sync: null }],
};

const okResponse = () =>
  ({
    ok: true,
    status: 200,
    json: () => Promise.resolve(context),
  }) as Response;

describe('useAdminContext', () => {
  beforeEach(() => {
    resetAdminContext();
    mockFetchAPI.mockReset();
  });

  it('refreshes in the background without a loading state', async () => {
    mockFetchAPI.mockResolvedValue(okResponse());
    const { result } = renderHook(() => useAdminContext());
    await waitFor(() => expect(result.current.result?.kind).toBe('ready'));

    const loadingStates: boolean[] = [];
    let refresh: Promise<unknown> = Promise.resolve();
    act(() => {
      refresh = result.current.refresh();
      loadingStates.push(result.current.loading);
    });
    await act(async () => {
      await refresh;
    });

    expect(loadingStates).toEqual([false]);
    expect(result.current.loading).toBe(false);
    expect(mockFetchAPI).toHaveBeenCalledTimes(2);
  });

  it('keeps the ready result when a refresh fails', async () => {
    mockFetchAPI.mockResolvedValueOnce(okResponse());
    const { result } = renderHook(() => useAdminContext());
    await waitFor(() => expect(result.current.result?.kind).toBe('ready'));

    mockFetchAPI.mockRejectedValueOnce(new TypeError('Failed to fetch'));
    await act(async () => {
      const next = await result.current.refresh();
      expect(next.kind).toBe('error');
    });

    expect(result.current.result?.kind).toBe('ready');
  });

  it('does not sync the organizations by default', async () => {
    mockFetchAPI.mockResolvedValue(okResponse());
    const { result } = renderHook(() => useAdminContext());
    await waitFor(() => expect(result.current.result?.kind).toBe('ready'));

    expect(mockFetchAPI).toHaveBeenCalledTimes(1);
    expect(mockFetchAPI.mock.calls[0][0]).toBe('admin/context');
  });

  it('syncs the organizations before reading the context', async () => {
    mockFetchAPI.mockResolvedValue(okResponse());
    const { result } = renderHook(() =>
      useAdminContext({ syncOrganizations: true }),
    );
    expect(result.current.loading).toBe(true);
    await waitFor(() => expect(result.current.result?.kind).toBe('ready'));

    expect(result.current.loading).toBe(false);
    expect(mockFetchAPI.mock.calls.map((call) => call[0])).toEqual([
      'admin/organizations/synchronize',
      'admin/context',
    ]);
    expect(mockFetchAPI.mock.calls[0][1]).toEqual({ method: 'POST' });
  });

  it('reads the context even when the organizations sync fails', async () => {
    mockFetchAPI
      .mockRejectedValueOnce(new TypeError('Failed to fetch'))
      .mockResolvedValueOnce(okResponse());
    const { result } = renderHook(() =>
      useAdminContext({ syncOrganizations: true }),
    );
    await waitFor(() => expect(result.current.result?.kind).toBe('ready'));

    expect(mockFetchAPI).toHaveBeenCalledTimes(2);
  });

  it('syncs even when a context is already cached', async () => {
    mockFetchAPI.mockResolvedValue(okResponse());
    const { result: header } = renderHook(() => useAdminContext());
    await waitFor(() => expect(header.current.result?.kind).toBe('ready'));
    mockFetchAPI.mockClear();

    const { result } = renderHook(() =>
      useAdminContext({ syncOrganizations: true }),
    );
    expect(result.current.loading).toBe(true);
    await waitFor(() => expect(result.current.loading).toBe(false));

    expect(mockFetchAPI.mock.calls.map((call) => call[0])).toEqual([
      'admin/organizations/synchronize',
      'admin/context',
    ]);
  });

  it('shows a sync run elsewhere in mounted hooks', async () => {
    mockFetchAPI.mockResolvedValueOnce({
      ok: true,
      status: 200,
      json: () =>
        Promise.resolve({
          ...context,
          is_organization_admin: false,
          organizations: [],
        }),
    } as Response);
    const { result } = renderHook(() => useAdminContext());
    await waitFor(() => expect(result.current.result?.kind).toBe('ready'));

    mockFetchAPI.mockResolvedValue(okResponse());
    await act(async () => {
      await refreshAdministeredOrganizations();
    });

    expect(result.current.result).toEqual({ kind: 'ready', data: context });
  });
});
