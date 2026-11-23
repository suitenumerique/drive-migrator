import { act, renderHook, waitFor } from '@testing-library/react';

import { fetchAPI } from '@/api/fetchApi';

import { resetAdminContext, useAdminContext } from '../useAdminContext';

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
});
