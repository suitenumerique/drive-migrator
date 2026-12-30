# Adding a connector

A connector is a Python class that reads from a platform (a **source**) or
writes to one (a **destination**). This guide builds one of each, for an
imaginary platform called Acme. Read [Architecture](./architecture.md) first
for the pipeline they plug into.

## Before you start

### Decide where the code lives

| | In this repository | In your own package |
|---|---|---|
| Who can use it | Any instance that enables it | The instances that install your package |
| Review | By the maintainers | Yours |
| Core changes | Possible in the same pull request | Need a pull request here first |

Both use the same contract. In both cases, writing a connector does not enable
it: each instance does that in its configuration.

For a connector meant for this repository, open an issue before writing code.
State the platform, how it authenticates, its permission model, and who will
maintain the connector.

### Check what the platform offers

A **source** API must let you list the workspaces a user may migrate, read a
full folder tree with stable ids, and download a file.

A **destination** API must let you create folders, upload files, and tell a
refused file (too large, forbidden type) from an outage.

Authentication drives most of the work:

- **Technical account**: the connector reads its credentials from settings.
  Nothing to change in the core. The rest of this guide uses this case.
- **A token exchanged for the user's login**: when the platform trusts the same
  login provider, a Menshen server can exchange the user's token for one to
  the platform. See [Exchange the user's token](#exchange-the-users-token).
- **A login of its own** on the platform, as Resana has: the most work. See
  [Platforms the core knows by name](#platforms-the-core-knows-by-name).

With a technical account, `get_workspaces(user)` is the only access control:
it must return only the workspaces this user is allowed to migrate.

### Pick a connector to start from

| Yours looks like | Start from |
|---|---|
| A source, any kind | `core/sources/filesystem.py`, the shortest complete one |
| An HTTP source with a technical account | The Acme example below |
| A source with a login per user | `core/sources/resana/` |
| A destination that uploads files one by one | `core/destinations/drive/` |
| A destination that takes a whole archive | `core/destinations/archive/` |
| A destination that imports in the background | `core/destinations/resana/` |

## Step 1: declare the settings

`RetryingSession`, the HTTP client used by the connectors, reads three
settings named after a prefix. Declare them with the credentials:

```python
# main/configurations/acme.py
from configurations import values


class AcmeMixin:
    """Acme API access and retry tuning."""

    ACME_API_URL = values.Value("", environ_name="ACME_API_URL", environ_prefix=None)
    ACME_API_TOKEN = values.Value(
        "", environ_name="ACME_API_TOKEN", environ_prefix=None
    )
    ACME_RETRY_MAX_ATTEMPTS = values.IntegerValue(
        3, environ_name="ACME_RETRY_MAX_ATTEMPTS", environ_prefix=None
    )
    ACME_RETRY_WAIT_MULTIPLIER = values.IntegerValue(
        2, environ_name="ACME_RETRY_WAIT_MULTIPLIER", environ_prefix=None
    )
    ACME_RETRY_WAIT_MIN = values.IntegerValue(
        2, environ_name="ACME_RETRY_WAIT_MIN", environ_prefix=None
    )
```

In this repository:

- export the mixin and add it to `Base`, as described in
  [Backend settings layout](./backend-settings.md#adding-a-new-setting), and
  add a line to its table of mixins;
- add the variables, commented out, to `env.d/development/common.dist`.

Give your connector its own settings, even for something Drive already has. For
example, do not read `DRIVE_AUTH_MODE` to decide how to log in to Acme: an
instance can enable both, with different modes.

## Step 2: write a source

Subclass `AbstractSourceBackend` (`core/backends/source.py`):

```python
# core/sources/acme/backend.py
import logging
import os

from django.conf import settings

from core.backends.source import (
    AbstractSourceBackend,
    SourceFile,
    SourceFolder,
    SourceWorkspace,
)
from core.retrying_session import RetryingSession

logger = logging.getLogger(__name__)


class AcmeSourceBackend(AbstractSourceBackend):
    """Source backend for Acme, read with a technical account."""

    source_type = "acme"
    label = "Acme"

    def __init__(self):
        self.session = RetryingSession("ACME", logger)
        self.session.headers["Authorization"] = f"Bearer {settings.ACME_API_TOKEN}"

    def _get(self, path, **kwargs):
        response = self.session.get(
            f"{settings.ACME_API_URL}{path}", timeout=30, **kwargs
        )
        response.raise_for_status()
        return response

    def get_workspaces(self, user) -> list[SourceWorkspace]:
        spaces = self._get("/spaces", params={"manager": user.email}).json()
        return [SourceWorkspace(id=s["id"], title=s["title"]) for s in spaces]

    def get_workspace_structure(self, run) -> SourceFolder:
        tree = self._get(f"/spaces/{run.workspace.source_id}/tree").json()
        return self._to_folder(tree)

    def download_file(self, file: SourceFile, destination_path: str) -> None:
        with self._get(file.download_url, stream=True) as response:
            with open(destination_path, "wb") as local_file:
                for chunk in response.iter_content(chunk_size=8192):
                    local_file.write(chunk)

    def prepare_export(self, run, local_folder_path: str) -> None:
        workspace = run.workspace
        members = self._get(f"/spaces/{workspace.source_id}/members").json()
        workspace.members = [
            {"name": m["last_name"], "firstName": m["first_name"], "email": m["email"]}
            for m in members
        ]
        workspace.save()

    def _to_folder(self, node) -> SourceFolder:
        folder = SourceFolder(name=node["name"], id=node["id"])
        folder.children = [self._to_folder(child) for child in node["folders"]]
        for item in node["files"]:
            name, extension = os.path.splitext(item["name"])
            folder.files.append(
                SourceFile(
                    id=item["id"],
                    name=name,
                    extension=extension,
                    download_url=f"/files/{item['id']}",
                )
            )
        return folder
```

### Rules for a source

- **`source_type` is stored on each workspace.** Never change it once an
  instance has synchronized workspaces. `label` appears in mails.
- **The constructor takes no argument.** The core creates a new object each
  time it needs the backend, so do not keep state between calls.
- **Workspace ids are unique across the whole instance.** `source_id` has a
  unique constraint, shared by all source types.
- **File and folder ids are stable between two runs.** Resuming a failed
  migration uses them to skip what was already sent.
- **The root folder is virtual.** Its name is ignored; its files and children
  land at the top of the workspace.
- **Return names as they are.** `FolderCreator` sanitizes them, truncates long
  paths and renames duplicates.
- **`download_file` raises on failure.** The file is recorded as failed and
  the run goes on. If every file fails, the run fails. Raising
  `SourceTokenExpired` stops the run at once.
- **Retry the streamed body yourself.** `RetryingSession` retries the request,
  not a connection cut while the body is read. The example does not cover it:
  see `_retry_on_transient_error` in `core/sources/resana/interstis_client.py`.
- **Keep `get_workspaces` fast.** It runs inside a web request, where each HTTP
  call gets a single attempt.

### Optional hooks

| Hook | When | Use it to |
|---|---|---|
| `begin_export(run)` | Before the tree is read | Lock the workspace, or gain access to it |
| `prepare_export(run, path)` | After the downloads | Fill `run.workspace.members` |
| `finalize_export(run)` | Always, even after a failure | Undo `begin_export`. Must not raise |

The organization methods (`get_administered_organizations`,
`get_organization_workspaces`) only serve the organization admin page. Their
defaults suit a source without organizations.

## Step 3: write a destination

Subclass `AbstractDestinationBackend` (`core/backends/destination.py`). When
`export` is called, every downloaded file is on the local disk:

```python
# core/destinations/acme/backend.py
import logging
import os

from django.conf import settings
from django.utils.translation import gettext_lazy as _

from core.backends.destination import AbstractDestinationBackend, RejectedFile
from core.mails_manager import MailsManager
from core.models import MigrationRun
from core.processing.rejected_files import RejectedFilesArchive
from core.retrying_session import RetryingSession

logger = logging.getLogger(__name__)

TOO_LARGE = "too_large"


class AcmeDestinationBackend(AbstractDestinationBackend):
    """Destination backend for Acme, written with a technical account."""

    name = "acme"
    label = "Acme"

    def describe_rejection(self, code: str) -> str:
        if code == TOO_LARGE:
            return "Fichier trop volumineux"
        return super().describe_rejection(code)

    def export(
        self, run, local_folder_path: str, source_ids: dict[str, str] | None = None
    ) -> None:
        # Backends are cached and shared: keep the state of a run in local variables.
        session = RetryingSession("ACME", logger)
        session.headers["Authorization"] = f"Bearer {settings.ACME_API_TOKEN}"

        root_id = self._create_folder(session, run.workspace.title, None)
        run.destination_metadata["folder_id"] = root_id
        run.save(update_fields=["destination_metadata", "updated_at"])

        rejected = []
        try:
            self._upload_tree(session, local_folder_path, "", root_id, rejected)
        finally:
            # Before the mail, which links the zip of the refused files.
            RejectedFilesArchive(run, self).build(local_folder_path, rejected)

        title = _("Votre espace {title} est prêt sur Acme !").format(
            title=run.workspace.title
        )
        MailsManager().send_migration_mail(
            run.user, run, "acme_ready", {"title": title}
        )
        run.finish(MigrationRun.Status.SUCCESS)

    def _create_folder(self, session, name: str, parent_id: str | None) -> str:
        response = session.post(
            f"{settings.ACME_API_URL}/folders",
            json={"name": name, "parent_id": parent_id},
            timeout=30,
        )
        response.raise_for_status()
        return response.json()["id"]

    def _upload_tree(  # noqa: PLR0913
        self, session, root, relative_dir, parent_id, rejected
    ):
        folder_path = os.path.join(root, relative_dir)
        for entry in sorted(os.scandir(folder_path), key=lambda e: e.name):
            relative_path = os.path.join(relative_dir, entry.name)
            if entry.is_dir():
                folder_id = self._create_folder(session, entry.name, parent_id)
                self._upload_tree(session, root, relative_path, folder_id, rejected)
                continue
            with open(entry.path, "rb") as local_file:
                response = session.post(
                    f"{settings.ACME_API_URL}/folders/{parent_id}/files",
                    params={"name": entry.name},
                    data=local_file,
                    timeout=300,
                )
            if response.status_code == 413:
                # Only this file is refused: record it and go on.
                rejected.append(RejectedFile(relative_path, TOO_LARGE))
                continue
            response.raise_for_status()
```

### Rules for a destination

- **`name` is stored on each run.** Never change it once an instance has used
  it. `label` is shown to users.
- **`export` ends the run.** Call `run.finish(MigrationRun.Status.SUCCESS)`
  last. If you forget it, the run stays `PROCESSING` and its workspace cannot
  be migrated again. To fail, raise: the task sets `FAILURE` and sends the
  mail.
- **Keep nothing on `self`.** The registry creates each destination once and
  reuses it for every run.
- **Save metadata as you go**, on `run.destination_metadata`, so that a failed
  run still tells what it left on the platform.
- **Separate a refused file from an outage.** Record a refusal as a
  `RejectedFile` and go on: the user gets these files back in a zip. Raise for
  anything that would hit every file.
- **Replay a POST only when it is safe.** `RetryingSession` retries GET, HEAD
  and OPTIONS. Pass `retry=True` for another call only if repeating it cannot
  create a duplicate.
- **Decide what to do with members.** `run.workspace.members` holds
  `name`, `firstName` and `email`. Sharing with them gives access to files, so
  document the rule you apply. The example shares with nobody.

### The end mail

`send_migration_mail(user, run, "acme_ready", ...)` renders
`mail/html/acme_ready.html` and `mail/text/acme_ready.txt`. In this
repository, write `src/mail/mjml/acme_ready.mjml`, starting from
`drive_ready.mjml`, then run `make mails-build`.

### Destinations that import later

Some platforms take an archive or a job, and import it later. There are two
cases:

- **The migrator only delivers.** The run succeeds once the platform, or the
  service in front of it, has accepted the files. What happens next is out of
  the migrator's reach, and belongs to
  [the team that operates the target](./running-your-own-instance.md#who-supports-what).
  Word the end screen accordingly: the files were sent, not imported.
- **The migrator follows the import.** The run stays in progress until the
  import ends, as below.

To send a zip, reuse `ArchiveManager` (`core/processing/folder_helper.py`). It
holds the files only: the archive destination adds the list of members itself.

If the same workspace can be sent twice, handle the answer "already there"
explicitly, so that a new attempt neither fails nor creates a duplicate.

To follow the import, `export` starts the job, stores its id in
`run.destination_metadata` and returns without calling `finish`. Something must
then poll the job and finish the run. Nothing in the core calls
`poll_completion`: Resana does it with its own management command,
`refresh_resana_jobs`, run every minute.

### Optional hooks

| Hook | Use it to |
|---|---|
| `describe_rejection(code)` | Explain a refusal to the user |
| `get_account_policy()`, `user_account_exists(user)`, `get_account_creation_url()` | Require an account on the platform before migrating |
| `check_integrity(...)` | Take part in the [integrity check](./migration-integrity-check.md) |

`get_download_url`, `get_error_details` and `retry` are part of the contract
but the core does not call them. Resuming a failed migration only works for
Drive.

## Step 4: test it

Put the tests in `core/tests/sources/` or `core/tests/destinations/`. Mock the
platform with [`responses`](https://github.com/getsentry/responses), and call
`DestinationRegistry.clear_cache()` when you override `DESTINATION_BACKENDS`.
Cover at least:

- the workspaces returned for a user, and those left out;
- nested folders, a file without extension, two files with the same name;
- a failed download, a refused file, an outage during the upload;
- the final status of the run, and its mail.

Then try it by hand on a local setup, against the real platform. Pair it with a
local connector: a new source with the archive destination, or the filesystem
source with a new destination.

## Step 5: document it

Write the page of your connector in `docs/connectors/`, in the same pull
request. [Documenting a connector](./connectors/documenting-a-connector.md)
explains how, and gives the template.

## Permissions

Today a migration carries the **list of members** of a workspace, not the
rights on each folder or file.

[Issue #99](https://github.com/suitenumerique/drive-migrator/issues/99) covers
the copy of access rights. Its first step adds a map of these rights to the
archive, for the platforms that import it. If your connector needs the rights,
start from this issue rather than from a format of your own. `core/permissions/`
holds a first model, which the pipeline does not use yet.

## Exchange the user's token

`TokenExchangeMixin` (`core/menshen.py`) exchanges the user's login token for a
token to another service, and stores it encrypted in a `Token` row.
`DriveUserExchangedTokenBackend` in `core/destinations/drive/drive_backend.py`
is the example to follow.

For a new platform:

1. Ask the operator of Menshen for an exchange rule from the migrator to the
   platform. Declare the audience and the scope as settings of your connector.
2. Add a value to `Token.Backend`, with its Django migration. Do not add token
   columns to `User`: tokens live in `Token`.
3. Exchange the token when the migration is launched, not when the task runs:
   a run can wait in the queue longer than the login lasts. Do it in
   `WorkspacesProcessAPIView.validation`, so that a refusal shows at once.
4. Attach the token to the run in `start_migration_run`, as
   `destination_token`, and use this one in `export`.

The user's login token itself is still read and refreshed by
`DriveUserTokenBackend`, even for another platform. That code is not specific
to Drive: moving it out is a change of its own, in a separate pull request.

## Platforms the core knows by name

A connector with a technical account runs without touching the core. These
parts still name Resana or Drive, and need a change if yours goes further:

| If your connector needs | Change |
|---|---|
| A token per user | `Token.Backend` (with a Django migration), and `start_migration_run` in `core/services/migration_runs.py`, which attaches tokens to a run |
| To check that token before launch | `WorkspacesProcessAPIView.validation` |
| A clear message when it expires | `synchronize.py`, and `get_retryable_failure_reason` in `processing/tasks.py`, which only handle the Resana and Drive exceptions |
| To resume a failed run | `Workspace.resumable_run`, and the use of `MigratedItem` as in the Drive destination |
| To appear in the interface | See below |

Extra API routes, such as a login callback, need no core change: list the URL
module in `EXTRA_API_URL_MODULES`.

### The frontend

The API lists the destinations an instance enabled
(`GET api/v1.0/available-destinations/`), but the interface does not build its
choices from it. The home page offers Resana as only source, and Drive or an
archive as destinations. To show another platform, change:

- `src/app/page.tsx`: the source and destination options;
- `src/core/migrationTarget.ts`: the destination sent to the API, and whether
  it needs a ProConnect login;
- `src/app/dashboard/_components/`: `WorkspaceToMigrate.tsx` and
  `MigrationConfirmModal.tsx` describe what happens in Drive, and ask about
  member access. `WorkspaceSelectCard.tsx` names the destinations;
- `src/app/connect/page.tsx`: the logins asked before a migration;
- `src/app/finish/page.tsx`: the end screen;
- `src/i18n/translations.json`, and a logo in `src/assets/icons/`.

The texts often treat "not an archive" as "Drive". Test each destination by its
name, so that yours does not inherit the texts of Drive.

These paths are relative to `src/frontend/apps/main/`. Making this list come
from the API would let instances differ without a code change: discuss it in an
issue first.

## Enable it on an instance

```bash
SOURCE_BACKEND=core.sources.acme.backend.AcmeSourceBackend
DESTINATION_BACKENDS=core.destinations.archive.backend.ArchiveDestinationBackend,core.destinations.acme.backend.AcmeDestinationBackend
```

Any importable class works, including one from your own package. See
[Running your own instance](./running-your-own-instance.md#use-a-connector-from-your-own-package).

## Propose it in small steps

Prefer several small pull requests to a large one:

1. a change to the core, if you need one, on its own;
2. the connector, its settings, its tests and its page;
3. the interface.

Avoid building on a pull request that is not merged yet: the contract still
changes, and you may have to rework yours.

## Checklist

Required, for a connector in this repository:

- [ ] An issue describes the platform, its login and its permission model
- [ ] Settings are declared, with a neutral default
- [ ] Tests cover the cases of step 4, with no call to the real platform
- [ ] The connector page exists, with known limits, members and permissions
- [ ] No token, file name or personal data in the logs
- [ ] A maintainer is named
- [ ] `CHANGELOG.md` has a line

Expected once it is used for real migrations:

- [ ] An expired login gives the user a clear message
- [ ] Interrupted downloads are retried
- [ ] Refused files are explained by `describe_rejection`
- [ ] The destination implements `check_integrity`
- [ ] The interface offers the platform
