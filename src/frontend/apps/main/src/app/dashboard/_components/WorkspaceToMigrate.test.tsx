import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from '@testing-library/react';

import {
  ResumeBlocker,
  Workspace,
  WorkspaceStatus,
} from '@/components/Workspace/Workspace';

import { WorkspacesToMigrate } from './WorkspaceToMigrate';

const mockFetchApi = jest.fn();
const mockPush = jest.fn();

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
    disabled,
  }: {
    children: React.ReactNode;
    onClick?: () => void;
    disabled?: boolean;
  }) => (
    <button type="button" onClick={onClick} disabled={disabled}>
      {children}
    </button>
  ),
  Loader: () => <div>loading</div>,
  Modal: ({
    isOpen,
    title,
    children,
    rightActions,
  }: {
    isOpen: boolean;
    title: string;
    children: React.ReactNode;
    rightActions: React.ReactNode;
  }) =>
    isOpen ? (
      <div role="dialog" aria-label={title}>
        {children}
        {rightActions}
      </div>
    ) : null,
  ModalSize: { MEDIUM: 'medium' },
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
  VariantType: { WARNING: 'warning' },
}));

beforeAll(() => {
  window.matchMedia = jest.fn().mockReturnValue({ matches: false });
});

beforeEach(() => {
  mockFetchApi.mockReset().mockResolvedValue({ ok: true });
  mockPush.mockReset();
});

const failedWorkspace = (
  isResumable: boolean,
  resumeBlocker: ResumeBlocker | null = null,
): Workspace => ({
  id: 'ws-1',
  title: 'Projets',
  status: WorkspaceStatus.FAILURE,
  destination_statuses: { drive: WorkspaceStatus.FAILURE },
  destination_metadata: {},
  is_truncated: false,
  integrity: null,
  is_resumable: isResumable,
  resume_blocker: resumeBlocker,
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

describe('WorkspacesToMigrate relaunch', () => {
  const openModal = () => {
    renderWith(failedWorkspace(true));
    fireEvent.click(screen.getByText('Reprendre'));
  };
  const inModal = () => within(screen.getByRole('dialog'));

  it.each([
    ['Reprendre', 'workspaces/ws-1/resume/'],
    ['Recommencer depuis le début', 'workspaces/ws-1/restart/'],
  ])('relaunches a failed Drive migration with %s', async (label, url) => {
    openModal();

    fireEvent.click(inModal().getByText(label));

    await waitFor(() => expect(mockPush).toHaveBeenCalledWith('/finish'));
    expect(mockFetchApi).toHaveBeenCalledWith(
      url,
      { method: 'POST' },
      { closableError: true },
    );
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
  });

  it('warns that changes made since the failure may not be resumed', () => {
    openModal();

    expect(
      inModal().getByText(/déplacés, renommés, modifiés ou supprimés/),
    ).toBeInTheDocument();
  });

  it('relaunches nothing when cancelled', () => {
    openModal();

    fireEvent.click(inModal().getByText('Annuler'));

    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(mockFetchApi).not.toHaveBeenCalled();
    expect(mockPush).not.toHaveBeenCalled();
  });

  it('offers no relaunch the API does not allow', () => {
    renderWith(failedWorkspace(false));

    expect(screen.queryByText('Reprendre')).not.toBeInTheDocument();
  });

  it.each([
    ['not_drive', 'Seule une migration vers Fichiers peut être reprise.'],
    [
      'other_user',
      'Seule la personne qui a lancé la migration peut la reprendre.',
    ],
  ] as const)('greys out the resumption with why: %s', (blocker, message) => {
    renderWith(failedWorkspace(false, blocker));

    const button = screen.getByText('Reprendre');
    expect(button).toBeDisabled();
    expect(screen.getByRole('tooltip')).toHaveTextContent(message);
    fireEvent.click(button);
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
  });
});
