# Development guide

How to work on the migrator itself. For the rules on commits, changelog and AI
use, see [CONTRIBUTING.md](../CONTRIBUTING.md).

## Find your way

| Path | Content |
|---|---|
| `src/backend/core/processing/` | The migration pipeline |
| `src/backend/core/backends/` | The contracts of sources and destinations |
| `src/backend/core/sources/`, `destinations/` | The connectors |
| `src/backend/core/api/`, `core/urls.py` | The API |
| `src/backend/core/services/` | Starting a run |
| `src/backend/main/configurations/` | The settings, one file per domain |
| `src/frontend/apps/main/` | The Next.js interface |
| `src/mail/` | The mail templates, in MJML |
| `src/helm/` | The Helm chart |

Keep these layers apart:

- **The pipeline** knows the contracts, not the platforms. Do not add a
  platform name to it: add a hook to the contract instead. The remaining
  exceptions are
  [listed here](./adding-a-connector.md#platforms-the-core-knows-by-name).
- **A connector** knows its platform, and nothing about other connectors.
- **Anything that can differ between two instances** is a setting: an address,
  a link, a contact, a limit. Its default must suit no operator in particular.

## Run it

Two setups exist:

- **Standalone**, with a bundled Keycloak and MinIO: see the
  [README](../README.md#get-started).
- **With a local Drive**, to test a real destination: follow the
  [step-by-step guide](./local-setup-with-drive.md).

To run a migration in the standalone setup, complete
`env.d/development/common` first:

```bash
APP_WORK_DIR=/workdir
AWS_S3_ACCESS_KEY_ID=dinum
AWS_STORAGE_BUCKET_NAME=impress-media-storage
AWS_S3_DOWNLOAD_URL=http://localhost:9000
OIDC_TOKENS_ENCRYPTION_KEY=<a Fernet key>
```

The comment above `OIDC_TOKENS_ENCRYPTION_KEY` in that file gives the command
that generates a key. Then:

1. Create `data/workdir` if it is missing.
2. Put a folder with a few files in
   `data/demo-data/impress@impress.world/`: each folder is a workspace.
3. Run `make run-frontend-dev` to restart the containers with these values.
4. In the Django admin, create the `read-only-mode` flag, inactive.
5. On the home page, choose the zip archive and log in. The next page asks for a
   Resana login: open <http://localhost:3000/dashboard/> in the same tab instead.

### Useful commands

| Command | Effect |
|---|---|
| `make logs` | Follow the API logs |
| `docker compose logs -f celery-dev` | Follow the migrations |
| `make run-celery-dev` | Restart the worker. It does not reload the code by itself |
| `make makemigrations`, `make migrate` | Create and apply Django migrations |
| `make mails-build` | Compile the mail templates |
| `make shell` | Open a Django shell |

Mails sent in development are caught by <http://localhost:1081>.

## Test and lint

```bash
make test                                         # all backend tests, in parallel
bin/pytest core/tests/processing                  # some of them
make lint                                         # ruff and pylint
docker compose run --rm -w /app/src/frontend node yarn app:test
make frontend-lint
make frontend-format-check
```

Several tests render mails: run `make mails-install mails-build` once before
them, unless you ran `make bootstrap`.

Backend tests never call a real platform. HTTP calls are mocked with
`responses`, and `core/factories.py` creates the objects. In particular:

- `core/tests/processing/test_export_task.py` covers the order of the
  pipeline;
- `core/tests/backends/` covers the contracts. A change there affects every
  connector, including those kept outside this repository.

### What the CI checks

- Backend: ruff, tests, and no `print(` in the added Python lines.
- Frontend: build, tests, TypeScript and ESLint.
- Commits: a [gitmoji](https://gitmoji.dev/), a scope and a lowercase title,
  no `wip`, no `fixup!`.
- `CHANGELOG.md`: modified by the pull request, lines under 80 characters.

pylint and the frontend formatting are not checked by the CI: run them
locally.

On a first contribution, the CI only starts once a maintainer approves it. Run
the tests and linters locally, and give their result in the pull request.

## Common changes

### Change the pipeline

Start from `export` in `core/processing/tasks.py`. Three properties must hold:

- **`finalize_export` always runs**, so that the source is unlocked even after a
  failure.
- **A run always ends.** `SUCCESS`, `FAILURE` or `CLEARED`: at most one run per
  workspace is in progress, so a stuck run blocks its workspace.
- **No silent loss.** A file that did not arrive is reported to the user, in
  `download_errors` or `upload_errors`.

### Change a contract

Give a new hook a default that keeps existing connectors working. Changing a
signature breaks connectors kept in other repositories: say so in the
changelog.

### Change a model

Deployments run old and new code side by side for a moment. Add a column
first, and remove the old one in a later release. If operators must act, write
it in [UPGRADE.md](../UPGRADE.md).

### Add a setting

Follow [Backend settings layout](./backend-settings.md#adding-a-new-setting).
If the interface needs it, expose it in
`core/api/views/migration_config.py`, which the frontend reads through
`useMigrationConfig`. Prefer this to a `NEXT_PUBLIC_*` variable, which is
fixed when the image is built.

### Log something

Logs are JSON in production. Do not log tokens, file names or paths: file
names can be personal data. Pass `log_path=False` to a `RetryingSession` call
whose URL holds a file name.

## Before the pull request

For a change to the pipeline or a contract, open an issue first.
[CONTRIBUTING.md](../CONTRIBUTING.md#what-goes-in-one-commit) explains how to
split the work into commits that are easy to review.
