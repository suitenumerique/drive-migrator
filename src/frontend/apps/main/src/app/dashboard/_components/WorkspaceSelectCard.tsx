'use client';

import { Tooltip, VariantType } from '@gouvfr-lasuite/cunningham-react';
import { useEffect, useRef, useState } from 'react';
import { useController, useFormContext } from 'react-hook-form';
import { useTranslation } from 'react-i18next';

import { Badge } from '@/components/Badge/Badge';
import { Button } from '@/components/Button/Button';
import {
  ResumeBlocker,
  Workspace,
  hasIntegrityGap,
} from '@/components/Workspace/Workspace';
import { getFrontendTheme, tokens } from '@/cunningham';

import './WorkspaceSelectCard.scss';

type WorkspaceSelectCardProps = {
  workspace: Workspace;
  migrated?: boolean;
  pending?: boolean;
  failed?: boolean;
  // Shown on a failed card: resumes its migration where it stopped.
  onResume?: () => void;
  // Shown on a failed card without onResume: why it can't be resumed.
  resumeBlocker?: ResumeBlocker | null;
};

export const WorkspaceSelectCard = ({
  workspace,
  migrated = false,
  pending = false,
  failed = false,
  onResume,
  resumeBlocker = null,
}: WorkspaceSelectCardProps) => {
  const { t } = useTranslation();
  const { setValue } = useFormContext();
  const { field } = useController({
    name: workspace.id,
    defaultValue: false,
  });
  const titleRef = useRef<HTMLSpanElement>(null);
  const [isOverflowing, setIsOverflowing] = useState(false);

  const locked = migrated || pending || failed;
  const checked = Boolean(field.value);
  const showCheck = locked || checked;

  useEffect(() => {
    const el = titleRef.current;
    const mobileBreakpoint =
      tokens.themes[getFrontendTheme()].globals.breakpoints.mobile;
    const isMobile = window.matchMedia(
      `(max-width: ${mobileBreakpoint})`,
    ).matches;
    setIsOverflowing(!isMobile && !!el && el.scrollWidth > el.clientWidth);
  }, [workspace.title]);

  const integrity = workspace.integrity;
  const hasGap = hasIntegrityGap(integrity);
  const destinationName = getDestinationName(
    Object.keys(workspace.destination_statuses)[0],
    t,
  );

  // Counts are only meaningful when the destination was checked file by file.
  const integrityDetails = integrity && integrity.sent_files_count !== null && (
    <Tooltip
      className="workspace-select-card__integrity-tooltip"
      // The icon sits on the card's right edge: open towards the free space.
      placement="left"
      content={
        <span className="workspace-select-card__integrity">
          <span>
            {t("Fichiers dans l'espace d'origine : {{count}}", {
              count: integrity.source_files_count,
            })}
          </span>
          <span>
            {t('Fichiers envoyés vers {{destination}} : {{count}}', {
              destination: destinationName,
              count: integrity.sent_files_count,
            })}
          </span>
          <span>
            {t('Fichiers disponibles dans {{destination}} : {{count}}', {
              destination: destinationName,
              count: integrity.migrated_files_count,
            })}
          </span>
          <span className="workspace-select-card__integrity-note">
            {t('État constaté à la fin de la migration')}
          </span>
        </span>
      }
    >
      <button
        type="button"
        className="workspace-select-card__info"
        aria-label={t('Détails de la migration')}
      >
        <span className="material-icons" aria-hidden>
          info
        </span>
      </button>
    </Tooltip>
  );

  const title = (
    <span
      ref={titleRef}
      className="workspace-select-card__title"
      aria-label={isOverflowing ? workspace.title : undefined}
    >
      {workspace.title}
    </span>
  );

  const className = [
    'workspace-select-card',
    locked && 'workspace-select-card--locked',
    !locked && checked && 'workspace-select-card--selected',
  ]
    .filter(Boolean)
    .join(' ');

  const content = (
    <>
      <span
        className={[
          'workspace-select-card__checkbox',
          showCheck && 'workspace-select-card__checkbox--checked',
          locked && 'workspace-select-card__checkbox--locked',
        ]
          .filter(Boolean)
          .join(' ')}
        aria-hidden
      >
        {showCheck && (
          <svg
            xmlns="http://www.w3.org/2000/svg"
            width="11"
            height="11"
            viewBox="0 0 11 11"
            fill="none"
          >
            <path
              d="M4.10247 10.5137C3.8116 10.5137 3.56315 10.3844 3.35712 10.1259L0.218152 6.19916C0.141395 6.10624 0.0848369 6.01534 0.0484782 5.92647C0.0161594 5.83759 0 5.74669 0 5.65378C0 5.4437 0.0686775 5.26999 0.206033 5.13263C0.347427 4.99528 0.525181 4.9266 0.739293 4.9266C0.985724 4.9266 1.19378 5.0377 1.36345 5.25989L4.07823 8.74426L9.33812 0.387826C9.43104 0.246431 9.52598 0.147455 9.62293 0.0908967C9.71989 0.0302989 9.84512 0 9.99864 0C10.2087 0 10.3804 0.0666576 10.5137 0.199973C10.647 0.329248 10.7137 0.498922 10.7137 0.708994C10.7137 0.793831 10.6996 0.880688 10.6713 0.969565C10.643 1.0544 10.5986 1.1453 10.538 1.24226L4.84176 10.1198C4.66401 10.3824 4.41758 10.5137 4.10247 10.5137Z"
              fill="#F6F8F9"
              fillOpacity="0.95"
            />
          </svg>
        )}
      </span>
      {isOverflowing ? (
        <Tooltip
          className="workspace-select-card__tooltip"
          content={workspace.title}
          placement="bottom"
        >
          {title}
        </Tooltip>
      ) : (
        title
      )}
      {migrated && workspace.is_truncated && (
        <Badge variant={VariantType.WARNING}>{t('Migration partielle')}</Badge>
      )}
      {pending && (
        <span className="workspace-select-card__status workspace-select-card__status--pending">
          {t('En cours')}
        </span>
      )}
      {failed && (
        <span className="workspace-select-card__status workspace-select-card__status--failed">
          {t('Échoué')}
          {integrityDetails}
        </span>
      )}
      {failed && onResume && (
        <Button
          className="workspace-select-card__resume"
          size="small"
          variant="bordered"
          onClick={onResume}
        >
          {t('Reprendre')}
        </Button>
      )}
      {failed && !onResume && resumeBlocker && (
        <Tooltip
          placement="left"
          content={
            resumeBlocker === 'not_drive'
              ? t('Seule une migration vers Fichiers peut être reprise.')
              : t(
                  'Seule la personne qui a lancé la migration peut la reprendre.',
                )
          }
        >
          <span className="workspace-select-card__resume-blocked">
            <Button
              className="workspace-select-card__resume"
              size="small"
              variant="bordered"
              disabled
            >
              {t('Reprendre')}
            </Button>
          </span>
        </Tooltip>
      )}
      {migrated && (
        <span
          className={[
            'workspace-select-card__status',
            hasGap
              ? 'workspace-select-card__status--migrated-with-gap'
              : 'workspace-select-card__status--migrated',
          ].join(' ')}
        >
          {hasGap && (
            <>
              <span className="material-icons" aria-hidden>
                warning
              </span>
              <span className="workspace-select-card__sr-only">
                {t('Anomalie détectée')}
              </span>
            </>
          )}
          {t('Migré')}
          {integrityDetails}
        </span>
      )}
    </>
  );

  // Locked cards can't be selected: a plain container, so that the details
  // button inside is neither nested in a button nor disabled.
  if (locked) {
    return <div className={className}>{content}</div>;
  }

  return (
    <button
      type="button"
      className={className}
      aria-pressed={checked}
      onClick={() => setValue(workspace.id, !checked, { shouldValidate: true })}
    >
      {content}
    </button>
  );
};

const getDestinationName = (
  name: string | undefined,
  t: (key: string) => string,
) => {
  const names: Record<string, string> = {
    drive: 'LaSuite Fichiers',
    archive: t('Archive zip'),
    resana: 'Resana',
  };
  return (name && names[name]) || name || '';
};
