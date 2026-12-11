import { Checkbox, Switch } from '@gouvfr-lasuite/cunningham-react';
import React, { PropsWithChildren, ReactNode } from 'react';
import { useController, useFormContext } from 'react-hook-form';
import { useTranslation } from 'react-i18next';

import './Workspace.scss';

export enum WorkspaceStatus {
  NONE = 'NONE',
  PENDING = 'PENDING',
  SUCCESS = 'SUCCESS',
  FAILURE = 'FAILURE',
}

// Integrity check of the latest run, null when that run was not checked.
export interface WorkspaceIntegrity {
  migrated_files_count: number;
  source_files_count: number;
  // null when no destination was checked file by file (e.g. archive).
  sent_files_count: number | null;
  is_check_passed: boolean | null;
}

export interface Workspace {
  id: string;
  title: string;
  status: WorkspaceStatus;
  source_type?: string;
  destination_statuses: Record<string, WorkspaceStatus>;
  destination_metadata: Record<string, Record<string, unknown>>;
  is_truncated: boolean;
  integrity: WorkspaceIntegrity | null;
}

// Some source files did not make it, or the check found an unexplained loss.
// Sent files include those still under malware analysis, which are no loss.
export const hasIntegrityGap = (integrity: WorkspaceIntegrity | null) =>
  !!integrity &&
  ((integrity.sent_files_count ?? integrity.migrated_files_count) !==
    integrity.source_files_count ||
    integrity.is_check_passed === false);

export const Workspace = ({ workspace }: { workspace: Workspace }) => {
  const { t } = useTranslation();

  const methods = useFormContext();
  const fieldName = `${workspace.id}`;

  const { field } = useController({ name: fieldName });

  return (
    <GenericWorkspace
      onClick={() => {
        methods.setValue(fieldName, !methods.getValues(fieldName), {
          shouldValidate: true,
        });
      }}
      workspace={workspace}
      childrenBefore={
        <Checkbox
          aria-label={t('Selectionner le workspace ' + workspace.title)}
          checked={field.value as boolean}
          name={fieldName}
        />
      }
    />
  );
};

export const WorkspacePreExport = ({
  workspace,
  destinations,
}: {
  workspace: Workspace;
  destinations: { name: string; label: string }[];
}) => {
  const { t } = useTranslation();
  const { register, ...methods } = useFormContext();
  const fieldPrefix = `workspaces.${workspace.id}`;
  const error = (methods.formState.errors as any).workspaces?.[workspace.id];

  return (
    <div>
      <GenericWorkspace
        workspace={workspace}
        className="suite__workspace--pre-export"
      >
        <div className="suite__workspace__switches">
          {destinations.map((dest) => (
            <Switch
              key={dest.name}
              label={t(dest.label)}
              {...register(fieldPrefix)}
              value={dest.name}
            />
          ))}
        </div>
      </GenericWorkspace>
      {error && (
        <div className="clr-danger-text suite__workspace__error">{error}</div>
      )}
    </div>
  );
};

export const GenericWorkspace = ({
  workspace,
  children,
  childrenBefore,
  className,
  ...props
}: { workspace: Workspace } & React.HTMLAttributes<HTMLDivElement> &
  PropsWithChildren & { childrenBefore?: ReactNode }) => {
  return (
    // eslint-disable-next-line jsx-a11y/no-static-element-interactions,jsx-a11y/click-events-have-key-events
    <div className={'suite__workspace ' + className} {...props}>
      {childrenBefore}
      <div className="clr-primary-text">{workspace.title}</div>
      {children}
    </div>
  );
};
