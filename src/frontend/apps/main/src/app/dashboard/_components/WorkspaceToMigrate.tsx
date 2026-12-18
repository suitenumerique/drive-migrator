'use client';

import {
  Alert,
  Button,
  Loader,
  VariantType,
  useModals,
} from '@gouvfr-lasuite/cunningham-react';
import Image from 'next/image';
import { useRouter } from 'next/navigation';
import { useEffect, useMemo, useState } from 'react';
import { FormProvider, Resolver, useForm } from 'react-hook-form';
import { useTranslation } from 'react-i18next';

import { MigrationConfirmModal } from '@/app/dashboard/_components/MigrationConfirmModal';
import {
  SharedAccessModal,
  SharedAccessMode,
} from '@/app/dashboard/_components/SharedAccessModal';
import { WorkspaceSelectCard } from '@/app/dashboard/_components/WorkspaceSelectCard';
import { WorkspaceByStatus } from '@/app/dashboard/page';
import emptySpacesIllustration from '@/assets/images/empty-spaces-illustration.svg?url';
import { Workspace, WorkspaceStatus } from '@/components/Workspace/Workspace';
import { ArrowLeftIcon } from '@/components/icons/ArrowLeftIcon';
import {
  MIGRATION_TARGET_STORAGE_KEY,
  MigrationTarget,
  getMigrationDestination,
  isMigrationTarget,
} from '@/core/migrationTarget';
import { useApi } from '@/hooks/useApi';
import { FeatureFlags, useFeatureFlags } from '@/hooks/useFeatureFlags';
import { useMigrationConfig } from '@/hooks/useMigrationConfig';

import './WorkspaceToMigrate.scss';

type IForm = Record<string, boolean>;

export const WorkspacesToMigrate = ({
  workspaces,
}: {
  workspaces: WorkspaceByStatus;
}) => {
  const { flags } = useFeatureFlags();
  const router = useRouter();
  const { helpContactEmail } = useMigrationConfig();
  const { t } = useTranslation();
  const { fetchApi } = useApi();
  const modals = useModals();
  const [isDownloading, setIsDownloading] = useState(false);
  const [isMigrating, setIsMigrating] = useState(false);
  const [isSharedAccessModalOpen, setIsSharedAccessModalOpen] = useState(false);
  const [isConfirmModalOpen, setIsConfirmModalOpen] = useState(false);
  const [sharedAccessMode, setSharedAccessMode] =
    useState<SharedAccessMode>('manual');
  const [pendingFormData, setPendingFormData] = useState<IForm | null>(null);
  const [migrationTarget, setMigrationTarget] =
    useState<MigrationTarget>('lasuite-fichiers');

  useEffect(() => {
    const stored = sessionStorage.getItem(MIGRATION_TARGET_STORAGE_KEY);
    if (isMigrationTarget(stored)) {
      setMigrationTarget(stored);
    }
  }, []);

  const isArchiveZipTarget = migrationTarget === 'archive-zip';

  const selectableWorkspaces = workspaces[WorkspaceStatus.NONE];
  const pendingWorkspaces = workspaces[WorkspaceStatus.PENDING];
  const failedWorkspaces = workspaces[WorkspaceStatus.FAILURE];
  const migratedWorkspaces = workspaces[WorkspaceStatus.SUCCESS];
  const listingWorkspaces = useMemo(
    () => [
      ...selectableWorkspaces,
      ...pendingWorkspaces,
      ...failedWorkspaces,
      ...migratedWorkspaces,
    ],
    [
      selectableWorkspaces,
      pendingWorkspaces,
      failedWorkspaces,
      migratedWorkspaces,
    ],
  );

  const defaultValues = useMemo(
    () =>
      Object.fromEntries(
        selectableWorkspaces.map((workspace) => [workspace.id, false]),
      ),
    [selectableWorkspaces],
  );

  const resolver: Resolver<IForm> = (data) => {
    const oneChecked = Object.values(data).some(Boolean);

    if (oneChecked) {
      return {
        values: data,
        errors: {} as Record<string, never>,
      };
    }

    return {
      values: {} as Record<string, never>,
      errors: {
        root: {
          type: 'validate',
          message: 'error',
        },
      },
    };
  };

  const methods = useForm<IForm>({
    defaultValues,
    values: defaultValues,
    resolver,
  });

  const selectAll = () => {
    selectableWorkspaces.forEach((workspace) => {
      methods.setValue(workspace.id, true, { shouldValidate: true });
    });
  };

  const deselectAll = () => {
    selectableWorkspaces.forEach((workspace) => {
      methods.setValue(workspace.id, false, { shouldValidate: true });
    });
  };

  const downloadSelection = async () => {
    const selectedIds = Object.entries(methods.getValues())
      .filter(([, value]) => value)
      .map(([id]) => id);

    if (selectedIds.length === 0) {
      return;
    }

    setIsDownloading(true);
    try {
      await fetchApi(
        'workspaces/process',
        {
          method: 'POST',
          headers: {
            'Content-Type': 'application/json',
          },
          body: JSON.stringify({
            workspaces: Object.fromEntries(
              selectedIds.map((id) => [id, ['archive']]),
            ),
          }),
        },
        { closableError: true },
      );

      router.push('/finish');
    } finally {
      setIsDownloading(false);
    }
  };

  const openSharedAccessModal = (data: IForm) => {
    setPendingFormData(data);
    setSharedAccessMode('manual');
    setIsSharedAccessModalOpen(true);
  };

  const continueToConfirmModal = () => {
    setIsSharedAccessModalOpen(false);
    setIsConfirmModalOpen(true);
  };

  const confirmMigration = async () => {
    if (!pendingFormData) {
      return;
    }

    const selectedIds = Object.entries(pendingFormData)
      .filter(([, value]) => value)
      .map(([id]) => id);

    if (selectedIds.length === 0) {
      return;
    }

    const destination = getMigrationDestination(migrationTarget);

    setIsMigrating(true);
    try {
      await fetchApi(
        'workspaces/process',
        {
          method: 'POST',
          headers: {
            'Content-Type': 'application/json',
          },
          body: JSON.stringify({
            workspaces: Object.fromEntries(
              selectedIds.map((id) => [id, [destination]]),
            ),
          }),
        },
        { closableError: true },
      );

      setIsConfirmModalOpen(false);
      router.push('/finish');
    } finally {
      setIsMigrating(false);
    }
  };

  const resumeMigration = async (workspace: Workspace) => {
    const decision = await modals.confirmationModal({
      title: t('Reprendre la migration ?'),
      children: (
        <>
          <p>
            {t(
              'La migration de {{title}} reprendra là où elle s’est arrêtée : les fichiers déjà migrés ne seront pas envoyés à nouveau.',
              { title: workspace.title },
            )}
          </p>
          <p>
            {t(
              'Si des dossiers ou des fichiers ont été déplacés, renommés, modifiés ou supprimés depuis l’échec, dans l’espace d’origine ou dans Fichiers, la reprise peut échouer ou ne pas en tenir compte : un fichier modifié garde son ancienne version, un dossier renommé garde son ancien nom. La migration devra alors être recommencée depuis le début.',
            )}
          </p>
        </>
      ),
    });
    if (decision !== 'yes') {
      return;
    }
    await fetchApi(
      `workspaces/${workspace.id}/resume/`,
      { method: 'POST' },
      { closableError: true },
    );
    router.push('/finish');
  };

  const canMigrate = flags?.[FeatureFlags.ALLOW_NEW_TASKS];
  const watchedValues = methods.watch();
  const isSomethingSelected = selectableWorkspaces.some(
    (workspace) => watchedValues[workspace.id],
  );
  const selectedCount = Object.values(pendingFormData ?? watchedValues).filter(
    Boolean,
  ).length;

  if (flags === undefined) {
    return (
      <div className="container__loader">
        <Loader />
      </div>
    );
  }

  if (listingWorkspaces.length === 0) {
    return (
      <div className="workspaces-empty">
        <div className="workspaces-empty__content">
          <Image
            src={emptySpacesIllustration}
            alt=""
            className="workspaces-empty__illustration"
            width={120}
            height={96}
            priority
          />
          <h1 className="workspaces-empty__title">
            {t('Aucun espace à migrer')}
          </h1>
          <p className="workspaces-empty__description">
            {t(
              'Vous ne pouvez migrer que les espaces dont vous êtes animateur.',
            )}
          </p>
          <Button
            variant="primary"
            color="brand"
            fullWidth
            onClick={() => router.push('/')}
          >
            {t('Retour')}
          </Button>
        </div>
      </div>
    );
  }

  return (
    <div className="workspaces-to-migrate">
      <Button
        variant="tertiary"
        color="neutral"
        icon={<ArrowLeftIcon width={16} height={16} aria-hidden />}
        onClick={() => router.push('/')}
      >
        {t('Retour')}
      </Button>
      <div className="workspaces-to-migrate__header">
        <div className="workspaces-to-migrate__intro">
          <h2 className="workspaces-to-migrate__title">
            {t('Sélectionnez les espaces à migrer')}
          </h2>
          {flags?.[FeatureFlags.READ_ONLY_MODE] && !isArchiveZipTarget ? (
            <Alert
              className="workspaces-to-migrate__alert"
              type={VariantType.ERROR}
            >
              {t('Vous ne possédez pas les droits pour migrer les espaces')}
            </Alert>
          ) : (
            <p className="workspaces-to-migrate__description">
              {t(
                'Pour chaque espace sélectionné, un dossier partagé reprenant les mêmes membres sera créé dans Fichiers.',
              )}
            </p>
          )}
        </div>

        {selectableWorkspaces.length > 0 && (
          <Button
            className="workspaces-to-migrate__select-all"
            variant="tertiary"
            color="brand"
            size="medium"
            onClick={isSomethingSelected ? deselectAll : selectAll}
          >
            {isSomethingSelected
              ? t('Tout désélectionner')
              : t('Tout sélectionner')}
          </Button>
        )}
      </div>

      <FormProvider {...methods}>
        {!canMigrate && !isArchiveZipTarget && (
          <Alert
            type={VariantType.WARNING}
            className="workspaces-to-migrate__alert"
          >
            {flags?.[FeatureFlags.READ_ONLY_MODE]
              ? t(
                  'Les migrations ne sont désormais plus possibles, la plateforme Resana est désormais décomissionnée.',
                )
              : t(
                  'Les migrations sont temporairement suspendues pour cause de maintenance, veuillez réessayer plus tard.',
                )}
          </Alert>
        )}

        {failedWorkspaces.length > 0 && (
          <Alert
            type={VariantType.ERROR}
            className="workspaces-to-migrate__alert"
          >
            <p>
              {t(
                "Si un espace est en erreur, c'est qu'il y a eu un problème inattendu lors de la migration. Contactez le support du Migrateur pour obtenir de l'aide.",
              )}
              {helpContactEmail && (
                <>
                  {' '}
                  <a
                    className="alert__link"
                    href={`mailto:${helpContactEmail}`}
                  >
                    {helpContactEmail}
                  </a>
                </>
              )}
            </p>
          </Alert>
        )}

        <form
          className="workspaces-to-migrate__form"
          onSubmit={(event) => {
            void methods.handleSubmit(openSharedAccessModal)(event);
          }}
        >
          <div className="workspaces-to-migrate__grid">
            {listingWorkspaces.map((workspace) => (
              <WorkspaceSelectCard
                key={workspace.id}
                workspace={workspace}
                pending={workspace.status === WorkspaceStatus.PENDING}
                failed={workspace.status === WorkspaceStatus.FAILURE}
                onResume={
                  canMigrate && workspace.is_resumable
                    ? () => void resumeMigration(workspace)
                    : undefined
                }
                migrated={workspace.status === WorkspaceStatus.SUCCESS}
              />
            ))}
          </div>

          <div className="workspaces-to-migrate__footer">
            {isArchiveZipTarget && (
              <Button
                type="button"
                variant={isArchiveZipTarget ? 'primary' : 'bordered'}
                color="brand"
                disabled={!isSomethingSelected || isDownloading}
                onClick={() => void downloadSelection()}
              >
                {t('Télécharger la sélection')}
              </Button>
            )}
            {!isArchiveZipTarget && (
              <Button
                type="submit"
                variant="primary"
                color="brand"
                disabled={!methods.formState.isValid || !canMigrate}
              >
                {t('Migrer')}
              </Button>
            )}
          </div>
        </form>

        <SharedAccessModal
          isOpen={isSharedAccessModalOpen}
          onClose={() => setIsSharedAccessModalOpen(false)}
          onContinue={continueToConfirmModal}
          selectedMode={sharedAccessMode}
          onSelectMode={setSharedAccessMode}
        />
        <MigrationConfirmModal
          isOpen={isConfirmModalOpen}
          onClose={() => setIsConfirmModalOpen(false)}
          onConfirm={() => void confirmMigration()}
          selectedCount={selectedCount}
          isConfirming={isMigrating}
        />
      </FormProvider>
    </div>
  );
};
