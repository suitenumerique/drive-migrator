'use client';

import { Modal, ModalSize } from '@gouvfr-lasuite/cunningham-react';
import { useTranslation } from 'react-i18next';

import { Button } from '@/components/Button/Button';
import { Workspace } from '@/components/Workspace/Workspace';

export type RelaunchAction = 'resume' | 'restart';

type RelaunchMigrationModalProps = {
  // The workspace whose failed migration to relaunch, null when closed.
  workspace: Workspace | null;
  onClose: () => void;
  onRelaunch: (action: RelaunchAction) => void;
  isRelaunching?: boolean;
};

export const RelaunchMigrationModal = ({
  workspace,
  onClose,
  onRelaunch,
  isRelaunching = false,
}: RelaunchMigrationModalProps) => {
  const { t } = useTranslation();

  return (
    <Modal
      isOpen={workspace !== null}
      onClose={isRelaunching ? () => undefined : onClose}
      title={t('Reprendre la migration ?')}
      size={ModalSize.MEDIUM}
      rightActions={
        <>
          <Button
            variant="bordered"
            color="neutral"
            onClick={onClose}
            fullWidth
            disabled={isRelaunching}
          >
            {t('Annuler')}
          </Button>
          <Button
            variant="bordered"
            color="brand"
            onClick={() => onRelaunch('restart')}
            fullWidth
            disabled={isRelaunching}
          >
            {t('Recommencer depuis le début')}
          </Button>
          <Button
            variant="primary"
            color="brand"
            onClick={() => onRelaunch('resume')}
            fullWidth
            disabled={isRelaunching}
          >
            {t('Reprendre')}
          </Button>
        </>
      }
    >
      <p>
        {t(
          'La migration de {{title}} reprendra là où elle s’est arrêtée : les fichiers déjà migrés ne seront pas envoyés à nouveau.',
          { title: workspace?.title },
        )}
      </p>
      <p>
        {t(
          'Si des dossiers ou des fichiers ont été déplacés, renommés, modifiés ou supprimés depuis l’échec, dans l’espace d’origine ou dans Fichiers, la reprise peut échouer ou ne pas en tenir compte : un fichier modifié garde son ancienne version, un dossier renommé garde son ancien nom.',
        )}
      </p>
      <p>
        {t(
          'Recommencer depuis le début envoie à nouveau tous les fichiers dans un nouveau dossier : le dossier de la migration échouée reste dans Fichiers.',
        )}
      </p>
    </Modal>
  );
};
