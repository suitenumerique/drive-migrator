import { render } from '@testing-library/react';
import { StrictMode } from 'react';

import {
  MIGRATION_TARGET_STORAGE_KEY,
  RESANA_RETURN_STORAGE_KEY,
} from '@/core/migrationTarget';

import ConnectResana from '../page';

const mockReplace = jest.fn();
let mockSearch = '';

jest.mock('next/navigation', () => ({
  useRouter: () => ({ replace: mockReplace }),
  useSearchParams: () => new URLSearchParams(mockSearch),
}));

const renderPage = (search: string) => {
  mockSearch = search;
  render(
    <StrictMode>
      <ConnectResana />
    </StrictMode>,
  );
};

describe('ConnectResana', () => {
  beforeEach(() => {
    mockReplace.mockReset();
    sessionStorage.clear();
  });

  it('goes back once to the page that started the login', () => {
    sessionStorage.setItem(MIGRATION_TARGET_STORAGE_KEY, 'archive-zip');
    sessionStorage.setItem(
      RESANA_RETURN_STORAGE_KEY,
      '/org-admin/?organization=12',
    );

    renderPage('resana_connected=1');

    expect(mockReplace.mock.calls).toEqual([['/org-admin/?organization=12']]);
  });

  it('passes a failed login on to that page', () => {
    sessionStorage.setItem(
      RESANA_RETURN_STORAGE_KEY,
      '/org-admin/?organization=12',
    );

    renderPage('resana_error=1');

    expect(mockReplace.mock.calls).toEqual([
      ['/org-admin/?organization=12&resana_error=1'],
    ]);
  });

  it('goes back to /connect without a return path', () => {
    sessionStorage.setItem(MIGRATION_TARGET_STORAGE_KEY, 'archive-zip');

    renderPage('resana_connected=1');

    expect(mockReplace.mock.calls).toEqual([
      ['/connect?target=archive-zip&resana_connected=1'],
    ]);
  });
});
