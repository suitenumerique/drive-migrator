import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from '@testing-library/react';

import { fetchAPI } from '@/api/fetchApi';
import { AdminOrganization } from '@/hooks/useAdminContext';

import { AdminBoard } from './AdminBoard';

jest.mock('@/api/fetchApi', () => ({ fetchAPI: jest.fn() }));
jest.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string) => key,
    i18n: { language: 'fr' },
  }),
}));
const mockToast = jest.fn();

jest.mock('@gouvfr-lasuite/cunningham-react', () => ({
  Alert: ({ children }: { children: React.ReactNode }) => (
    <div role="alert">{children}</div>
  ),
  Button: ({
    children,
    onClick,
  }: {
    children: React.ReactNode;
    onClick?: () => void;
  }) => (
    <button type="button" onClick={onClick}>
      {children}
    </button>
  ),
  Input: () => <input />,
  Loader: () => <div>loading</div>,
  Pagination: () => null,
  Select: () => null,
  Tooltip: ({
    children,
    content,
  }: {
    children: React.ReactNode;
    content: React.ReactNode;
  }) => (
    <>
      {children}
      <span role="tooltip">{content}</span>
    </>
  ),
  useToastProvider: () => ({ toast: mockToast }),
  VariantType: { ERROR: 'error', SUCCESS: 'success' },
}));
jest.mock('@gouvfr-lasuite/ui-kit', () => ({
  Filter: () => null,
}));
jest.mock('./ManagersModal', () => ({
  ManagersModal: () => null,
}));

const mockFetchAPI = fetchAPI as jest.MockedFunction<typeof fetchAPI>;

const organization = (id: string): AdminOrganization => ({
  id,
  name: id,
  last_sync: null,
});

const stats = {
  last_sync: null,
  resana: 1,
  connected: 0,
  not_migrated: 1,
  locked: 0,
  drive: 0,
  archive: 0,
  pending: 0,
  failure: 0,
};

const row = (title: string) => ({
  id: title,
  title,
  status: 'NONE',
  queue: null,
  target: null,
  connected_count: 0,
  managers_count: 1,
  source_files_count: 1,
  migrated_files_count: null,
  migrated_at: null,
});

const response = (status: number, body: object) =>
  ({
    ok: status >= 200 && status < 300,
    status,
    json: () => Promise.resolve(body),
  }) as Response;

const board = (organizationId: string) => (
  <AdminBoard
    organizations={[organization('org-1'), organization('org-2')]}
    organizationId={organizationId}
    onOrganizationChange={jest.fn()}
    onSyncRequest={jest.fn()}
    syncing={false}
    syncFeedback={{ kind: 'idle' }}
    onDismissSyncFeedback={jest.fn()}
    onReconnect={jest.fn()}
    dataRevision={0}
  />
);

describe('AdminBoard', () => {
  beforeEach(() => {
    mockFetchAPI.mockReset();
    mockToast.mockReset();
  });

  it('shows an error instead of an empty list when the workspaces call fails', async () => {
    mockFetchAPI.mockImplementation((url) => {
      if (String(url).startsWith('admin/stats')) {
        return Promise.resolve(response(200, stats));
      }
      return Promise.resolve(response(500, {}));
    });

    render(board('org-1'));

    expect(
      await screen.findByText(
        'Le service est momentanément indisponible, veuillez réessayer dans quelques instants.',
      ),
    ).toBeInTheDocument();
    expect(
      screen.queryByText('Aucun espace ne correspond à ces critères.'),
    ).not.toBeInTheDocument();
  });

  it('shows the locked count and filters the list on it', async () => {
    Element.prototype.scrollIntoView = jest.fn();
    mockFetchAPI.mockImplementation((url) =>
      Promise.resolve(
        String(url).startsWith('admin/stats')
          ? response(200, { ...stats, locked: 3 })
          : response(200, { count: 0, results: [] }),
      ),
    );

    render(board('org-1'));

    await screen.findByText('Verrouillés dans Resana');
    const tile = screen
      .getAllByRole('button')
      .find((button) => within(button).queryByText('Verrouillés dans Resana'));
    expect(tile).toBeDefined();
    await waitFor(() => {
      expect(tile).toHaveTextContent('3');
    });

    fireEvent.click(tile as HTMLButtonElement);

    await waitFor(() => {
      expect(
        mockFetchAPI.mock.calls.some(([url]) =>
          String(url).includes('status=LOCKED'),
        ),
      ).toBe(true);
    });
  });

  it('hides the previous organization rows before the next list arrives', async () => {
    let resolveNext: ((value: Response) => void) | undefined;
    mockFetchAPI.mockImplementation((url) => {
      const path = String(url);
      if (path.startsWith('admin/stats')) {
        return Promise.resolve(response(200, stats));
      }
      if (path.includes('organization=org-1')) {
        return Promise.resolve(
          response(200, { count: 1, results: [row('Ancien')] }),
        );
      }
      return new Promise<Response>((resolve) => {
        resolveNext = resolve;
      });
    });

    const { rerender } = render(board('org-1'));
    expect(await screen.findByText('Ancien')).toBeInTheDocument();

    rerender(board('org-2'));

    await waitFor(() => {
      expect(screen.queryByText('Ancien')).not.toBeInTheDocument();
    });
    expect(resolveNext).toBeDefined();
  });

  it('shows the full workspace title in a tooltip when it is truncated', async () => {
    const title =
      "Commission d'études des accréditations nationales — session de printemps 2026";
    const scrollWidth = jest
      .spyOn(HTMLElement.prototype, 'scrollWidth', 'get')
      .mockReturnValue(420);
    const clientWidth = jest
      .spyOn(HTMLElement.prototype, 'clientWidth', 'get')
      .mockReturnValue(120);
    mockFetchAPI.mockImplementation((url) =>
      Promise.resolve(
        String(url).startsWith('admin/stats')
          ? response(200, stats)
          : response(200, { count: 1, results: [row(title)] }),
      ),
    );

    render(board('org-1'));

    expect(await screen.findByRole('tooltip')).toHaveTextContent(title);
    scrollWidth.mockRestore();
    clientWidth.mockRestore();
  });

  it('raises a toast when the refresh succeeds', async () => {
    mockFetchAPI.mockImplementation((url) =>
      Promise.resolve(
        String(url).startsWith('admin/stats')
          ? response(200, stats)
          : response(200, { count: 0, results: [] }),
      ),
    );
    const dismiss = jest.fn();

    render(
      <AdminBoard
        organizations={[organization('org-1'), organization('org-2')]}
        organizationId="org-1"
        onOrganizationChange={jest.fn()}
        onSyncRequest={jest.fn()}
        syncing={false}
        syncFeedback={{ kind: 'success' }}
        onDismissSyncFeedback={dismiss}
        onReconnect={jest.fn()}
        dataRevision={0}
      />,
    );

    await waitFor(() => {
      expect(mockToast).toHaveBeenCalledWith(
        'Les espaces Resana ont été actualisés.',
        'success',
      );
    });
    expect(dismiss).toHaveBeenCalled();
    expect(
      screen.queryByRole('button', { name: 'Fermer' }),
    ).not.toBeInTheDocument();
  });
});
