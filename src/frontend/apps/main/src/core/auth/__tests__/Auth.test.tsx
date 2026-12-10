import { render, waitFor } from '@testing-library/react';

import { fetchAPI } from '@/api/fetchApi';
import { MIGRATION_RETURN_STORAGE_KEY } from '@/core/migrationTarget';

import { Auth } from '../Auth';

jest.mock('@/api/fetchApi', () => ({ fetchAPI: jest.fn() }));
jest.mock('@gouvfr-lasuite/cunningham-react', () => ({
  Loader: () => <div>loading</div>,
}));
jest.mock('next/navigation', () => ({
  usePathname: () => window.location.pathname,
  useRouter: () => ({ replace: jest.fn() }),
}));

const mockFetchAPI = fetchAPI as jest.MockedFunction<typeof fetchAPI>;

describe('Auth', () => {
  beforeEach(() => {
    mockFetchAPI.mockReset();
    sessionStorage.clear();
  });

  it('keeps the query string in the return path when redirecting to login', async () => {
    window.history.pushState({}, '', '/download-archive/?workspaceId=ws-1');
    mockFetchAPI.mockResolvedValueOnce({ ok: false, status: 401 } as Response);

    render(<Auth>content</Auth>);

    await waitFor(() =>
      expect(sessionStorage.getItem(MIGRATION_RETURN_STORAGE_KEY)).toBe(
        '/download-archive/?workspaceId=ws-1',
      ),
    );
  });
});
