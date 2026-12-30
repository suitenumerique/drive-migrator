# Resana connector

Reads Resana workspaces with the user's own Resana login, and can also import
a workspace into Resana with a technical account.

| | |
|---|---|
| Direction | Source and destination |
| Source path | `core.sources.resana.backend.ResanaSourceBackend` |
| Destination path | `core.destinations.resana.backend.ResanaDestinationBackend` |
| Stored name | `resana` for both |
| Maintainer | The maintainers of this repository |

> Written from the code. What must be requested from Interstis is to be
> completed.

## Requirements

- **Source**: a client on the Resana Keycloak, whose redirect address is
  `https://<your API>/api/v1.0/resana-auth/callback`.
- **Destination**: a technical account, and a bucket Resana can read.

## Enable it

As a source:

```bash
SOURCE_BACKEND=core.sources.resana.backend.ResanaSourceBackend
EXTRA_API_URL_MODULES=core.sources.resana.urls
```

| Variable | Default | Effect |
|---|---|---|
| `RESANA_API_ENDPOINT` | | Address of the GED API |
| `RESANA_WEB_ENDPOINT` | | Address of the PHP portal |
| `RESANA_KEYCLOAK_ENDPOINT` | | Keycloak of the user login |
| `RESANA_MIGRATOR_CLIENT_ID`, `RESANA_MIGRATOR_CLIENT_SECRET` | `resana-migrator`, none | Client on this Keycloak |
| `RESANA_MIGRATOR_REDIRECT_URI` | | The callback address above |
| `RESANA_MIGRATOR_REDIRECT_URL_SUCCESS`, `RESANA_MIGRATOR_REDIRECT_URL_FAILURE` | | Frontend pages shown after the login |
| `RESANA_MIGRATE_PERSONAL_WORKSPACES` | `False` | Also lists personal workspaces |
| `RESANA_RETRY_MAX_ATTEMPTS`, `RESANA_RETRY_WAIT_MULTIPLIER`, `RESANA_RETRY_WAIT_MIN` | `3`, `2`, `2` | Retries |

Run `keep_resana_sessions_alive` every 15 minutes, so that the login of a
waiting run does not expire. The Helm chart does not schedule it.

As a destination:

```bash
DESTINATION_BACKENDS=core.destinations.resana.backend.ResanaDestinationBackend
```

| Variable | Effect |
|---|---|
| `RESANA_AUTH_ENDPOINT`, `RESANA_AUTH_USER`, `RESANA_AUTH_PASSWORD` | Technical account |
| `RESANA_API_ENDPOINT`, `RESANA_ALT_API_ENDPOINT` | Addresses of the APIs |
| `RESANA_S3_*` | Bucket where files wait for the import |
| `RESANA_DEFAULT_ORGANIZATION` | Organization of the new workspaces. If empty, it comes from the user's email domain (`ResanaEmailMapping` in the admin) |

Run `refresh_resana_jobs` every minute: it ends the runs. The Helm chart
schedules it.

## Who can migrate what

As a source, a user sees the shared workspaces where they are "animateur".
As a destination, the user must already have a Resana account, and becomes a
manager of the new workspace.

## What is migrated

| | Migrated | Notes |
|---|---|---|
| Files | Yes | Including those with restricted access |
| Folders | Yes | The portal's default inbox is left out |
| Members | Yes, from Resana | Passed to the destination, which decides what to do |
| Rights on folders and files | No | |

To Resana, members are written to an `osmose_users.csv` file in the workspace.

## What changes on the platform

As a source, a run:

- **locks the workspace**, then unlocks it at the end, even after a failure;
- **restricts each top-level folder, and its subfolders, to the user who
  migrates.** This replaces the access set before, and stays after the
  migration: the other members lose access to these folders in Resana. The user
  is told by mail, and the animators can change it back.

The restriction lets the migrator read folders the user could not open (issue
#215, `core/sources/resana/resana_lock_client.py`).

## Known limits

- The login expires on the Resana side: a run that starts too late fails and
  asks the user to log in again.
- When two folders share the same path, their files with restricted access are
  not migrated. The user gets the list by mail.
- To Resana, a failed import job still ends the run as `SUCCESS`, with a
  different mail.

## Troubleshooting

| Symptom | Cause | What to do |
|---|---|---|
| The login route answers 404 | `EXTRA_API_URL_MODULES` is not set | Set it as above |
| A run to Resana stays in progress | `refresh_resana_jobs` does not run | Schedule it |
| The user gets a mail about duplicate files | Two files or folders share a path | See [Workspace tree and downloads](#workspace-tree-and-downloads) |

## For developers

### Login

The source uses a PKCE login on the Resana Keycloak, then a bridge that returns
a session for the API and the portal, MFA included
(`core/api/views/resana_auth.py`, `core/sources/resana/migrator_auth.py`,
`token_manager.py`).

### Workspace tree and downloads

`get_workspace_structure` builds the tree in two passes
(`core/sources/resana/backend.py`).

The first pass is the Interstis GED `explore` API. One call returns one
level, so each child folder is another call. The root folder is virtual.
GED explore omits a file that still has its own droit: folder `saveDroit`
does not lift a file-level droit.

The second pass runs when `source_lock_state` holds the workspace slug
recorded by `begin_export`. Those missing files are listed from the PHP
portal and attached to the GED folder with the same name path.
`list_files` reads `getPerimeterElements` (`tabInformation`) page by page,
moving the offset by the number of files received, until a page is empty. A
page already returned is an error, so an ignored offset cannot drop the rest of
the folder. If the first page is empty, it falls back to
`listeActualitesPerimetre`, the listing animators use.
The portal default inbox (`defaut == "1"`) is not migrated.

A PHP file with no droit and the same display name as a GED file is that
same file and is skipped. A file with a droit that shares the name is
kept as `name (id).ext`, so the Drive upload does not overwrite the
visible file. A path that matches two GED folders is not migrated: its
files are not filed into the first match. Both cases are stored on
`source_lock_state["duplicate_files"]` and named in the starter's mail.
A path that matches no GED folder is logged at warning and left
unmigrated. As far as we understand, that case should not happen.

`download_file` then follows the mark on the `SourceFile`. A file with
`raw_data["php"]` is streamed from
`GET /public/document/downloadFichier/{id}` with the workspace slug
(`ResanaLockClient.download_file`). It lands on the same local path as a
GED file, and Drive upload is unchanged. Any other file is downloaded
from the Interstis GED API by uuid.

The portal answers a failed download with the login page or a JSON object
that has an `error` key. Those bodies are rejected. A response with
`Content-Disposition: attachment` is the document itself and is kept,
including a real `.html` or `.json` file.
