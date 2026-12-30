# Running your own instance

Anyone can deploy the migrator: an administration, a software vendor, a
hosting provider. This page lists what an operator chooses, and what still
needs a code change. It does not describe the DINUM instance.

## What the project provides

- **Two images**, built by the CI and pushed to Docker Hub:
  `lasuite/osmose-migration-back` and `lasuite/osmose-migration-front`.
- **A Helm chart** in `src/helm/chart/`. Set the image names in your values:
  the chart defaults (`lasuite/migration-backend`, `lasuite/impress-frontend`)
  are not the names the CI publishes.

The Docker Compose file and the Makefile are for development only.

## What you run

| Component | Notes |
|---|---|
| Backend | Django API and admin. Run `python manage.py migrate` at each upgrade |
| Migration worker | Celery, default queue, `--concurrency=1`. Needs a disk, see below |
| `admin-sync` worker | Celery, queue `admin-sync`. Refreshes the organization admin page |
| Frontend | Static files served by nginx |
| PostgreSQL | The role must be allowed to create the `unaccent` extension |
| Redis | Celery broker, cache and sessions |
| S3-compatible storage | Archives and refused files |
| OpenID Connect provider | User login. It must return the user's email |
| SMTP server | End-of-migration mails |

The worker downloads a whole workspace to `APP_WORK_DIR` before sending it.
Size this disk for your largest workspace, and three times that for the
archive destination.

## Choose the connectors

An instance has **one source** and **one or more destinations**:

```bash
SOURCE_BACKEND=core.sources.osmose.backend.OsmoseSourceBackend
DESTINATION_BACKENDS=core.destinations.archive.backend.ArchiveDestinationBackend,core.destinations.drive.backend.DriveDestinationBackend
```

Always set both: by default, the source is Osmose and every destination of the
repository is on.

For now, migrating from two platforms takes two instances. The goal is to allow
several sources on one
([#409](https://github.com/suitenumerique/drive-migrator/issues/409)).

The connectors of the repository, their paths and their settings are in the
[connector list](./connectors/README.md).

### Use a connector from your own package

A connector does not have to be in this repository. The backend loads any
importable class, so you can keep yours in a separate Python package and
install it next to the migrator, without a fork:

```
acme_migrator/
  __init__.py
  source.py            # AcmeSourceBackend
  destination.py       # AcmeDestinationBackend
  mixin.py             # AcmeMixin, the ACME_* settings
  settings.py
  templates/mail/html/acme_ready.html
  templates/mail/text/acme_ready.txt
```

`settings.py` extends the production settings with yours:

```python
from main.settings import Production

from .mixin import AcmeMixin


class AcmeProduction(AcmeMixin, Production):
    INSTALLED_APPS = [*Production.INSTALLED_APPS, "acme_migrator"]
```

Then point the instance to it:

```bash
DJANGO_SETTINGS_MODULE=acme_migrator.settings
DJANGO_CONFIGURATION=AcmeProduction
SOURCE_BACKEND=acme_migrator.source.AcmeSourceBackend
DESTINATION_BACKENDS=acme_migrator.destination.AcmeDestinationBackend
```

The project does not review connectors kept outside this repository.

To ship it, build your own image from the backend one, with your package on
the Python path. Give the same variables to the backend, both workers and the
jobs. The contract can change between releases: pin the image tag you build
from, and run your tests at each upgrade.

## Configure the rest

### Help and support

| Variable | Used for |
|---|---|
| `HELP_DOCUMENTATION_URL` | Documentation link of the help menu |
| `HELP_CONTACT_EMAIL` | Contact address of the help menu and the dashboard |

The defaults are `example.com` addresses: set both. The frontend reads them
from the API when it loads, so they change without rebuilding an image.

### Addresses and login

| Variable | Used for |
|---|---|
| `LOGIN_REDIRECT_URL` | Public address of the frontend. Also the base of the links in mails |
| `LOGIN_REDIRECT_URL_FAILURE`, `LOGOUT_REDIRECT_URL` | Pages after a failed login, and after logout |
| `OIDC_OP_*`, `OIDC_RP_*` | Your OpenID Connect provider and client |
| `OIDC_AUTH_REQUEST_EXTRA_PARAMS` | Extra parameters some providers need |
| `OIDC_REDIRECT_ALLOWED_HOSTS` | Hosts allowed after login |
| `OIDC_TOKENS_ENCRYPTION_KEY` | Fernet key encrypting the stored tokens. Required, keep it secret |
| `DJANGO_ALLOWED_HOSTS`, `DJANGO_CSRF_TRUSTED_ORIGINS` | Your domains |

Serve the frontend and the API on the same origin: the published frontend then
needs no build-time address. On different origins, build your own frontend
image with `NEXT_PUBLIC_API_ORIGIN`.

### Mails

`DJANGO_EMAIL_HOST`, `DJANGO_EMAIL_PORT` and the other `DJANGO_EMAIL_*`
variables set the SMTP server, and `DJANGO_EMAIL_FROM` the sender. The mail
footer shows the name of the `Site` record, editable in the Django admin. On a test instance, `APP_EMAIL_FORCE_TO` sends every mail to one
address.

### Behaviour

| Setting | Effect |
|---|---|
| `MIGRATION_FILE_LIMIT_PER_WORKSPACE` | Migrates only the first N files of a workspace. `0` means no limit |
| `SENTRY_DSN` | Optional error tracking with Sentry. Empty: nothing is sent |
| `POSTHOG_KEY`, `POSTHOG_HOST` | Optional usage statistics with PostHog. No key: nothing is sent. The default host is PostHog's EU cloud: set your own if you host it. Events identify users by their email address |

[Feature flags](./architecture.md#feature-flags) are changed at runtime in the
Django admin. On a new database, create `read-only-mode` as **inactive**:
while it is missing, it counts as active and no workspace is synchronized.

## Who supports what

A migration crosses three systems, often run by three different teams. Support
follows the data: each team answers for the system it operates.

| Where the problem is | Who can help | Why |
|---|---|---|
| Reading from the source | The team that operates the source | Only they see the details of its errors |
| During the migration | The team that operates the migrator instance | They have the runs, their file errors and the logs |
| Once the target has accepted the files | The team that operates the target | The migrator can no longer see or change anything |

- **The source team may only answer its own customer.** If you do not have a
  contract with them, the administration that migrates must open the request.
  Give it what the source team needs: the time, the workspace, the error, and
  the request id. The migrator sends an `X-Request-ID` header with its calls and
  writes it in its logs.
- **The target takes over when it accepts the files**, even through an
  intermediate service, and even if it imports them later. For the migrator, the
  run is then a success.
- **`HELP_CONTACT_EMAIL` is the support of your instance**, not of the source
  or the target. Say in your user documentation whom to contact for each.

## What is not configurable yet

These values are written in the code. An instance that needs others must build
a modified image, or contribute a setting:

| What | Where |
|---|---|
| Source and destinations offered by the interface | `page.tsx`, `core/migrationTarget.ts` |
| Documentation link of the home page, which ignores `HELP_DOCUMENTATION_URL` | `page.tsx` |
| La Suite link of the end screen | `finish/page.tsx` |
| La Suite services menu in the header | `components/Header/LaGaufre.tsx` |
| Legal notice and accessibility statement, in DINUM's name | `legal-notice/page.tsx`, `accessibility/page.tsx` |
| Resana named in several texts | `src/app/`, mainly the dashboard and `org-admin` |
| Frontend theme | `FRONTEND_THEME`, at build time |
| Address of Resana in the mails of the Resana destination | `core/destinations/resana/resana_backend.py` |
| Logo of the mails | `src/mail/mjml/partial/banner.mjml` |

The last two lines are in the backend and the mails. The others are in
`src/frontend/apps/main/src/`, mostly under `app/`. Check at least the legal
pages before you open an instance to users.

## Upgrades

Read [UPGRADE.md](../UPGRADE.md) before each upgrade: some releases need an
action before `migrate`. Versions are listed in the
[changelog](../CHANGELOG.md).
