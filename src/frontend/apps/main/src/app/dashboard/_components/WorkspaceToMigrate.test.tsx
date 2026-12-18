import { fireEvent, render, screen, waitFor } from '@testing-library/react';

import { Workspace, WorkspaceStatus } from '@/components/Workspace/Workspace';

import { WorkspacesToMigrate } from './WorkspaceToMigrate';

const mockFetchApi = jest.fn();
const mockPush = jest.fn();
const mockConfirmationModal = jest.fn();

jest.mock('@/hooks/useApi', () => ({
  useApi: () => ({ fetchApi: mockFetchApi }),
}));
jest.mock('@/hooks/useFeatureFlags', () => ({
  FeatureFlags: { ALLOW_NEW_TASKS: 'allow-new-tasks' },
  useFeatureFlags: () => ({ flags: { 'allow-new-tasks': true } }),
}));
jest.mock('@/hooks/useMigrationConfig', () => ({
  useMigrationConfig: () => ({ helpContactEmail: '' }),
}));
jest.mock('next/navigation', () => ({
  useRouter: () => ({ push: mockPush }),
}));
jest.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));
jest.mock('@/cunningham', () => ({
  getFrontendTheme: () => 'default',
  tokens: {
    themes: { default: { globals: { breakpoints: { mobile: '0' } } } },
  },
}));
jest.mock('./MigrationConfirmModal', () => ({
  MigrationConfirmModal: () => null,
}));
jest.mock('./SharedAccessModal', () => ({ SharedAccessModal: () => null }));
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
  Loader: () => <div>loading</div>,
  Tooltip: ({ children }: { children: React.ReactNode }) => children,
  VariantType: { WARNING: 'warning' },
  useModals: () => ({ confirmationModal: mockConfirmationModal }),
}));

beforeAll(() => {
  window.matchMedia = jest.fn().mockReturnValue({ matches: false });
});

beforeEach(() => {
  mockFetchApi.mockReset().mockResolvedValue({ ok: true });
  mockPush.mockReset();
  mockConfirmationModal.mockReset();
});

const failedWorkspace = (isResumable: boolean): Workspace => ({
  id: 'ws-1',
  title: 'Projets',
  status: WorkspaceStatus.FAILURE,
  destination_statuses: { drive: WorkspaceStatus.FAILURE },
  destination_metadata: {},
  is_truncated: false,
  integrity: null,
  is_resumable: isResumable,
});

const renderWith = (workspace: Workspace) =>
  render(
    <WorkspacesToMigrate
      workspaces={{
        [WorkspaceStatus.NONE]: [],
        [WorkspaceStatus.PENDING]: [],
        [WorkspaceStatus.FAILURE]: [workspace],
        [WorkspaceStatus.SUCCESS]: [],
      }}
    />,
  );

describe('WorkspacesToMigrate resume', () => {
  it('resumes a failed Drive migration once confirmed', async () => {
    mockConfirmationModal.mockResolvedValue('yes');
    renderWith(failedWorkspace(true));

    fireEvent.click(screen.getByText('Reprendre'));

    await waitFor(() => expect(mockPush).toHaveBeenCalledWith('/finish'));
    expect(mockFetchApi).toHaveBeenCalledWith(
      'workspaces/ws-1/resume/',
      { method: 'POST' },
      { closableError: true },
    );
  });

  it('warns that changes made since the failure may not be resumed', async () => {
    mockConfirmationModal.mockResolvedValue(null);
    renderWith(failedWorkspace(true));

    fireEvent.click(screen.getByText('Reprendre'));

    await waitFor(() => expect(mockConfirmationModal).toHaveBeenCalled());
    const [{ children: message }] = mockConfirmationModal.mock.calls[0] as [
      { children: React.ReactNode },
    ];
    render(<>{message}</>);
    expect(
      screen.getByText(/déplacés, renommés, modifiés ou supprimés/),
    ).toBeInTheDocument();
  });

  it('does not resume when the confirmation is cancelled', async () => {
    mockConfirmationModal.mockResolvedValue(null);
    renderWith(failedWorkspace(true));

    fireEvent.click(screen.getByText('Reprendre'));

    await waitFor(() => expect(mockConfirmationModal).toHaveBeenCalled());
    expect(mockFetchApi).not.toHaveBeenCalled();
    expect(mockPush).not.toHaveBeenCalled();
  });

  it('offers no resumption the API does not allow', () => {
    renderWith(failedWorkspace(false));

    expect(screen.queryByText('Reprendre')).not.toBeInTheDocument();
  });
});
