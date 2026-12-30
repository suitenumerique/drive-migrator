# Architecture

This document explains how a migration flows through the code. Read it before
touching `src/backend/core/`. For the local setup, see the
[README](../README.md), or [this guide](./local-setup-with-drive.md) to run it
with a local Drive.

## Overview

The migrator reads a workspace from a **source** platform and writes it to a
**destination**. A migration of one workspace to one destination is a **run**.

Which platforms are available depends on the instance: each deployment enables
one source and one or more destinations in its settings. The limit to one
source is a current one: the goal is to allow several
([#409](https://github.com/suitenumerique/drive-migrator/issues/409)). This page
describes the code, whatever the instance. For the deployment choices, see
[Running your own instance](./running-your-own-instance.md).

```mermaid
flowchart LR
    UI[Next.js frontend] -- REST --> API[Django API]
    API -- export task --> Celery[Celery worker]
    Source[(Source backend)] -- tree and files --> Celery
    Celery -- local work dir --> Disk[(APP_WORK_DIR)]
    Celery -- migrated files --> Destination[(Destination backends)]
```

| Component | Where | Role |
|---|---|---|
| Frontend | `src/frontend/apps/main/` | Lists the workspaces, starts migrations, shows their status |
| API | `src/backend/core/api/`, `core/urls.py` | DRF views, prefix `api/v1.0/` |
| Worker | `src/backend/core/processing/tasks.py` | The `export` Celery task, one per run |
| Source backends | `src/backend/core/sources/` | Read the workspace tree and download its files |
| Destination backends | `src/backend/core/destinations/` | Receive the files |
| Admin | `src/backend/core/admin.py` | Follow runs, integrity reports, feature flags |
| Settings | `src/backend/main/configurations/` | What an instance can configure |

The API serves the migrator's own interface. It is not a public API: it can
change at any release. In development, its OpenAPI schema is at
`/v1.0/swagger.json`, and most responses are not described in it yet.

The frontend calls the API through a hand-written client
(`src/frontend/apps/main/src/api/fetchApi.ts`). `make tsclient` can generate a
client from the OpenAPI schema ([tsclient.md](./tsclient.md)), but the frontend
does not use it.

## Pluggable backends

Sources and destinations are loaded from settings by their Python path, so an
instance picks its platforms without code change. The class can come from this
repository ([list](./connectors/README.md)) or from another package. The
interface does not follow these settings yet, see
[the frontend](./adding-a-connector.md#the-frontend).

This section gives the outline of the two contracts.
[Adding a connector](./adding-a-connector.md) covers them in detail, with the
optional hooks.

### Source: `SOURCE_BACKEND`

A single source per deployment for now, contract in `core/backends/source.py`
(`AbstractSourceBackend`):

- `get_workspaces(user)`: called by `GET synchronize/` to fill the DB with the
  workspaces the user can see. Workspaces gone from the source are kept.
- `get_workspace_structure(run)`: the full tree as `SourceFolder` /
  `SourceFile` dataclasses. The root folder is virtual.
- `download_file(file, path)`: writes one file to disk, retries included.

Its `source_type` is stored on each `Workspace`: never rename it once
workspaces exist.

### Destinations: `DESTINATION_BACKENDS`

A list of backends, contract in `core/backends/destination.py`
(`AbstractDestinationBackend`), loaded and cached by `DestinationRegistry`.
Each one has a `name`, stored in `MigrationRun.destination`, and implements
`export(run, local_folder_path, source_ids)`, called once every file is on
disk.

A destination ends the run itself with
`run.finish(MigrationRun.Status.SUCCESS)`. When the platform imports in the
background, `export` leaves the run `PROCESSING`, and something else has to
finish it.

## Lifecycle of a migration

The four steps below are the same for every connector. What the core still does
for one platform only is gathered in
[Platform-specific steps](#platform-specific-steps).

### 1. Synchronize

`GET api/v1.0/synchronize/` calls `SourceManager.synchronize(user)`: one
`Workspace` row per source workspace, linked to the user (`User.workspaces`).
While `read-only-mode` is active, it answers 200 and synchronizes nothing, see
[feature flags](#feature-flags).

### 2. Start

`POST api/v1.0/workspaces/process` (`core/api/views/workspaces_process.py`)
receives `{"workspaces": {workspace id: [destination names]}}` and:

1. Refuses when the `allow-new-tasks` feature flag is off.
2. Checks that each workspace has exactly one known destination. The API takes
   a list, but refuses more than one name.
3. Checks that the migration can succeed before queuing it: the user has an
   account on the destination, if it requires one
   (`AccountPolicy.USER_CREATED`), and their tokens are valid.
4. Creates a `MigrationRun`, `PENDING`, with the user's latest credentials
   (`core/services/migration_runs.py`).
5. Queues `export.delay(...)` and creates an `ExtraTaskInfo` linking the
   Celery `TaskResult`, the run, the workspace and the user.

A workspace that already shows a run, finished or not, is refused. This check
runs workspace by workspace, so a batch can be partly queued before it is
refused.

To let a user migrate a workspace again, an administrator runs **Restore to
migrate anew from scratch** on it in the Django admin. It clears the finished
runs, whatever their outcome, and deletes nothing on the destination.

The `set_workspaces_status_none` command clears the runs of **every**
workspace.

### 3. The `export` task

`core/processing/tasks.py`, one task per run:

```
run.mark_processing               stops here if the run was cleared meanwhile
begin_export                      source: lock / grant access
get_workspace_structure           source tree
IntegrityTracker(tree)            snapshot before truncation
truncate_folder_files             MIGRATION_FILE_LIMIT_PER_WORKSPACE (0 = no limit)
_export_workspace
  FolderCreator.create_folder     download the files to APP_WORK_DIR/workspace_<id>
  prepare_export                  source: workspace.members
  destination.export              the destination of the run
IntegrityTracker.save             report on ExtraTaskInfo
finalize_export                   source: unlock (always)
```

Key points:

- **The whole workspace goes through the local disk**: every file is downloaded
  to `APP_WORK_DIR` before any destination runs. The worker runs with
  `--concurrency=1`, so the disk must hold the largest workspace, and up to
  three times its size for the archive: the folder, the zip and its rewritten
  `.utf8` copy coexist for a moment.
- **Paths** are computed while downloading (`processing/folder_creator.py`):
  names are sanitized and truncated, duplicates get a suffix, and a name
  escaping its folder (e.g. `..`) is refused and recorded as a failed file.
- **Downloads are sequential** in the task. A failed download is recorded in
  `MigrationRun.download_errors` and never aborts the run, unless every file
  failed or the source token expired.
- **One run, one destination.** An exception in the destination fails the run.
  Migrating to a second destination takes another run, once an administrator
  has restored the workspace.
- **Refused files are handed back.** A destination can record the files it
  refuses: they are zipped, and the user gets a link
  (`processing/rejected_files.py`).

### 4. End of the task

Celery signals at the bottom of `tasks.py`:

- `task_success`: `migration_finished` usage event, local folder deleted.
- `task_failure`: run set to `FAILURE`, usage event, local folder deleted,
  failure mail to the user.

The destination sends the success mail, before it finishes the run. Mail
templates are MJML files in `src/mail/`, compiled with `make mails-build`.

### Platform-specific steps

These parts of the core name a platform. They only run when an instance enables
the connector. To add a platform, see
[what the core knows by name](./adding-a-connector.md#platforms-the-core-knows-by-name).

| Step | Platform | What happens |
|---|---|---|
| Start | Resana source | The user's Resana session is checked |
| Start | Resana destination | The user must exist on Resana |
| Start | Drive destination, user modes | The user's token is checked, refreshed or exchanged |
| End | Resana source | A mail tells the user which folders had their access limited, and which files were found twice |
| End | Resana source, Drive destination | If a token expired before a Drive folder was created, the run is `CLEARED` instead of `FAILURE`, and a mail asks the user to log in again and relaunch |
| End | Drive destination | If the folder of a resumed run was deleted, the run and those it resumes are `CLEARED`, so that the user can start over |
| End | Resana destination | The run ends, and the mail is sent, when `refresh_resana_jobs` sees the import job finished |

**Resuming a failed run** only exists for Drive, which saves each folder and
file it creates in `MigratedItem`. The user who launched the run can:

- **resume** it (`POST workspaces/{id}/resume/`): a new run reuses the Drive
  folder and skips the files already sent;
- **restart** it (`POST workspaces/{id}/restart/`): the failed run is cleared,
  and a new one starts from scratch, in another folder.

Both need the `resume-failed-migrations` flag.

## Data model

`core/models.py`:

| Model | Purpose |
|---|---|
| `User` | OIDC user (`sub`) and the workspaces they can migrate |
| `Organization` | A source organization and its admins, for the organization admin page |
| `Workspace` | A source workspace: `source_id`, `source_type`, `members`, Resana lock state, integrity tracking override |
| `Token` | A login of a user on a platform, encrypted. Each login adds a row |
| `MigrationRun` | One migration of a workspace to one destination: status, user, tokens, metadata, file errors, and the run it resumes |
| `MigratedItem` | A folder or file a run created on the destination. Only Drive fills it |
| `ExtraTaskInfo` | Links the Celery `TaskResult` to the run, the workspace and the user, and stores the integrity report |
| `FeatureFlag` | See [feature flags](#feature-flags) |
| `ResanaEmailMapping` | Email domain to Resana organization |

### Statuses of a run

| Status | Meaning |
|---|---|
| `PENDING` | Queued |
| `PROCESSING` | The task runs, or an async destination is still importing |
| `SUCCESS`, `FAILURE` | Finished |
| `CLEARED` | Hidden from the workspace, kept as history |

A database constraint allows one run in progress (`PENDING` or `PROCESSING`)
per workspace. The API shows the run in progress, or else the latest run not
cleared, and names both in-progress statuses `PENDING`.

`Workspace` and `User` still have the columns that `MigrationRun` and `Token`
replaced (`status`, `destination_statuses`, `oidc_access_token`...). Do not use
them.

### Feature flags

`admin-reporting` and `resume-failed-migrations` are created by a migration, as
inactive. For the other flags, a missing row counts as active, except for
`file-integrity-tracking`. On a fresh database, create `read-only-mode` as
inactive in the admin, or nothing synchronizes.

| Flag | If missing | When active |
|---|---|---|
| `allow-new-tasks` | Active | Migrations can be started |
| `read-only-mode` | Active | `synchronize/` does nothing, and the frontend adapts |
| `auto-validate-new-users` | Active | New users are active at once; otherwise they wait on `/account-pending` |
| `file-integrity-tracking` | Inactive | Integrity check for workspaces following the flag |
| `admin-reporting` | Inactive | The organization admin page (`/org-admin`) and its API |
| `resume-failed-migrations` | Active | A failed run to Drive can be resumed or restarted |

#### Enabling a flag for chosen users

To test a feature in production with a few users, leave the flag inactive and
add these users to its **Users** list in the admin. The flag is then on for
them, and keeps its global value for everyone else. Opening the feature to all
means activating the flag; the list can then be emptied.

`FeatureFlag.values_for(user)` resolves every flag for a user in one query:
active, or `user` in the list, and a missing row counts as on.
`is_feature(name, user)` and `GET api/v1.0/feature-flags` (for the signed-in
user) go through it. Only `allow-new-tasks`, `read-only-mode` and
`resume-failed-migrations` read the list: `admin-reporting` and
`file-integrity-tracking` have their own check, and
`auto-validate-new-users` is read before the user exists.

## Authentication

An instance needs up to three kinds of access. Only the first one is the same
everywhere: the other two depend on the connectors it enables.

| Access | Needed | Set by |
|---|---|---|
| The user logs in to the migrator | Always | `OIDC_*` settings, any OpenID Connect provider that returns an email |
| The migrator reads the source | If the source requires it | The source connector |
| The migrator writes to the destination | If the destination requires it | The destination connector |

A connector gets its access in one of these ways:

- **None**, as for the local folder and the archive.
- **A technical account**, set by the operator and shared by all migrations.
- **The user's login to the migrator**, when the platform accepts the same
  login provider. Its token is used as is, or exchanged for another one
  (`core/menshen.py`).
- **A separate login** of the user on the platform.

The [page of each connector](./connectors/README.md) says which ones it
supports and how to set them.

Users' tokens are stored encrypted in `Token` rows (`core/encryption.py`),
because a migration runs in the background, after the user has left. A run
keeps the tokens it started with.

## Cross-cutting concerns

- **HTTP retries**: calls to platform APIs go through `RetryingSession`
  (`core/retrying_session.py`), which retries transient errors with
  exponential backoff (`*_RETRY_*` settings per platform). In a web request,
  `limited_retries(...)` caps the attempts so the request answers in time.
  Exceptions: the login flows (`core/sources/resana/migrator_auth.py`,
  `core/authentication/backends.py`), the Osmose file downloads and S3.
- **Storage**: S3 compatible (MinIO in development). Used by the archive
  destination, the Resana import and the rejected files archive.
- **Integrity check**: opt-in per-file report, see
  [migration-integrity-check.md](./migration-integrity-check.md).
- **Usage events**, such as `migration_started`, are optional. They all go
  through `posthog_capture` (`core/analytics.py`), which does nothing without a
  `POSTHOG_KEY`. PostHog is the only tool supported today.
- **Observability**: the Django admin for runs and their reports, Celery Flower,
  and optionally Sentry (`SENTRY_DSN`).
- **Operations commands** (`core/management/commands/`):
  `refresh_resana_jobs` (a Helm CronJob every minute, by hand in local),
  `set_workspaces_status_none` (clears every run),
  `keep_resana_sessions_alive` (keeps the Resana logins of waiting runs valid;
  meant to run every 15 minutes, but the Helm chart does not schedule it),
  `celery_liveness` / `celery_readiness` (Kubernetes probes).
