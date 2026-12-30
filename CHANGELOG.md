# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0),
and this project adheres to
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- docs: add connector, development and instance guides
- docs: add one page per connector, with a template
- docs: add guidelines for coding agents

### Changed

- docs: describe migration runs in the architecture page
- docs: explain how to split work into commits in CONTRIBUTING

### Security

- docker: bump nginx-unprivileged to 1.31.6-alpine3.24 #307

## [v0.19.4] - 2026-12-28

### Fixed

- backend: find frozen Resana workspaces in listerMesEspacesV2 (figer=1)

## [v0.19.3] - 2026-12-22

### Changed

- backend: wait 60s instead of 30s for Resana file listings

## [v0.19.2] - 2026-12-22

### Changed

- backend: tell in the fail mail that the migration can be resumed

### Added

- backend: add a restore button on the workspace admin page

## [v0.19.1] - 2026-12-21

### Fixed

- permission on WorkspacesProcessAPIView: is_authenticated #383
- backend: stop the animator sync from storing Resana organizations twice #389
- backend: list every restricted Resana file, 20 per portal page
- backend: only the migration launcher can download its archives
- frontend: tell why a download of someone else's archive is refused
- backend: require a signed-in user on every API view by default
- backend: restrict the Resana email mapping route to staff
- backend: keep only users/me on the users API
- backend: answer 400 when the email mapping route has no email

## [v0.19.0] - 2026-12-18

### Added

- backend: add the Token and MigrationRun models
- backend: read the migration runs of a workspace #368
- backend: show the migration runs in the admin #369
- backend: read the migration runs in the workspace API #371
- backend: read the migration runs in the workspace admin #372
- backend: restore a workspace from the admin to migrate it anew
- backend: resume a failed Drive migration where it stopped
- backend: put resuming a failed migration behind a feature flag
- backend: restart a failed Drive migration from scratch
- frontend: resume or restart a failed Drive migration from its card

### Changed

- backend: migrate workspaces through their migration runs #370

### Fixed

- backend: read the migration runs in the organization reporting #373
- backend: export only a migration run still pending #374
- backend: keep a run cleared while its export ran #375
- backend: answer 404 for the archive of a workspace without one #375

## [v0.18.0] - 2026-12-16

### Added

- frontend: added search to the organization select menu #364
- frontend: show the full admin workspace title in a tooltip
- frontend: show a toast when the Resana refresh succeeds #365
- backend: enable a feature flag for chosen users
- backend: keep the request_id of each migration run to find its logs
- Integrate a new Drive `"user_exchanged_token"` auth mode, exchanging the
  ProConnect token with Menshen

### Fixed

- backend: check a Resana folder droit is gone after releasing it

### Removed

- frontend: remove unused WorkspaceExporting component
- frontend: remove never rendered components
- frontend: remove unused modules and helpers
- frontend: stop exporting symbols used only in their module
- frontend: remove unused dependencies
- backend: remove unused Resana error details and retry endpoints
- backend: remove dead Osmose code
- backend: remove unused helpers

## [v0.17.0] - 2026-12-11

### Added

- backend: mail the user to log in again when a token stops a migration #361

### Fixed

- frontend: fix alert adress link 
- frontend: admin views show connected users instead of managers
- frontend: keep query string when redirecting to login
- backend: let users relaunch a migration stopped by an expired token #361

### Security

- docker: bump Python to 3.14.11-alpine and psycopg to 3.3.10 #355

## [v0.16.1] - 2026-12-08

### Fixed

- frontend: admin route to org-admin

## [v0.16.0] - 2026-12-08

### Added

- backend: add organization admin reporting API #331
- ✨(frontend) add the organization admin view #335
- Show the raised error name in the task result admin list #342

### Changed

- Clarify which support team to contact #344
- Hide task name columns in the task result admin list #342
- Search workspaces by the email of their users in the admin #342

## [v0.15.0] - 2026-12-03

### Added

- Keep the Resana sessions of queued or running migrations alive #341

## [v0.14.1] - 2026-12-01

### Changed

- Document Resana portal downloads and workspace exploration

### Fixed

- Log Resana files whose folder matches no GED folder
- Email Resana duplicate files found after the access mail
- Email Resana duplicate file names and paths for the user to sort
- Download Resana restricted files via the PHP portal, not file grants
- List Resana folder files from tabInformation so restricted ones migrate
- Skip Resana default inbox when granting root folder access
- Grant Resana roots first, recover from child or parent-locked errors
- Send perimeterId on Resana getFolders so locked folders are listed
- Keep Resana debug logs from failing a successful call

## [v0.14.0] - 2026-11-26

### Fixed

- Drop Resana folder permissions and email the list before exporting #321 

### Changed

- Keep Resana folder rights after export; other animators can change them #332
- backend: add has_integrity_check_passed beside the old field #126
- backend: rename boolean API fields to is_/has_ #126
- backend: start the request ids sent by the migrator with its task

## [v0.13.0] - 2026-11-19

### Added

- Add the architecture documentation
- Add a guide to run the migrator with a local La Suite Drive

### Fixed

- Refresh the Resana offline token before its 1 h idle timeout, so long
  migrations no longer fail after 3 h #304
- Fail a Resana migration before locking the workspace when the offline
  token is no longer valid, and ask the user to log in again #304
- Stop downloading as soon as the source token expired, instead of failing
  every remaining file #304
- Unlock the Resana workspace with the last minute of the access token when
  it can no longer be refreshed at the end of a run #304
- Ask to log in to Resana again as soon as its offline token is refused,
  instead of showing the user as connected #304

### Changed

- Split the backend settings into configuration mixins
- Log as JSON with django-structlog, with the request and workspace ids

## [v0.12.1] - 2026-11-03

- Drop name columns from the Drive members CSV
- add unit tests for migration helpers
- Remove unused dependencies in the backend

## [v0.12.0] - 2026-10-29

### Changed

- Show the linked workspace and migration user in the Celery task result
  admin list view
- Run gunicorn with threaded workers, so long streamed downloads are not
  killed by its timeout #243

#### Dependencies

- Upgrade `django-rest-framework` to `3.18.2`

### Fixed

- Check the Resana session before launching a migration, and tell users
  why they must log in again #274

## [v0.11.0] - 2026-10-23

### Added

- Configure per destination whether users must create their account #270

### Fixed

- Retry transient API errors (timeouts, connection errors, 5xx) in the Osmose,
  Resana and Drive API clients #264
- Ask users without a Drive account to log in to Drive before migrating #266

## [v0.10.1] - 2026-10-22

### Added

- Log the Resana and Drive tokens lifetime before each migration and on refresh
- Send the application INFO logs to the console from the web process too,
  level set by `LOGGING_LEVEL_LOGGERS_APP` (libraries:
  `LOGGING_LEVEL_LOGGERS_ROOT`); Celery workers keep their `-l` level for
  tasks and libraries

### Changed

- Indicate that access transfer is not yet available in migration dialog

## [v0.10.0] - 2026-10-19

### Added

- Zip the files a destination refused and link it in the e-mail #257

### Fixed

- Skip files blocked in front of Drive instead of failing the run

## [v0.9.0] - 2026-10-14

### Added

- Attach a CSV of files that failed to migrate to the notification e-mail #256

### Changed

- Use Drive's resource server (external APIs) instead of frontend APIs

#### Dependencies

- Upgrade `Django` to `5.2.17`
- Upgrade `PyJWT` to `2.15.1`

### Fixed

- list locked Resana workspaces the user is Animateur of
- Refuse source files resolving out of their folder in the local workspace
- Reset previous workspace migration errors when a new migration starts #256

## [v0.8.10] - 2026-10-07

### Added

- setup Celery
- setup Flower
- setup S3 configuration
- add 404 page
- add debug toolbar
- add django-filters for API
- use redis as cache provider
- add Storybook
- add sass support
- setup Agent Connect auth
- add optional logout on 401 errors
- setup layout
- add custom button
- add badge
- setup models
- add demo data generation command
- add workspace factory
- add command to set workspaces status to none
- setup API
- add dev purpose APIs
- add Osmose backends
- add mail templates and manager
- add export task
- add workspace API
- add osmose synchronizing page
- add dashboard page
- add exporting configuration pages
- setup admin interface
- add optional osmose backend debug files
- add helm files for local and staging envs
- implement basic Resana API
- add optional setting to cap migrated files per workspace.
- add MFA/OTP support to Resana Keycloak login flow
- add migration user email/name columns and search to workspace admin #143
- add admin actions to reset a user's Resana or Drive connection #198
- add PostHog events for login, sync and migration outcome
- add opt-in per-file migration integrity report #235
- show migrated/source file counts and gaps on workspace cards #235
- lock Resana workspace and grant folder access during migration #215
- add Drive status and root folder id to the workspace admin CSV export
- add workspace size and file types to PostHog migration_finished event

### Changed

- show ProConnect logo on connect page for zip target
- update the name of LaSuite Drive in mail
- update the logo in mail header
- add tooltip for cropped title
- update zip archive download journey
- specify logo fichiers
- derive DRIVE_API_BASE_URL and DRIVE_FRONTEND_URL from DRIVE_BASE_URL #103
- update cunningham tokens
- replace unmaintained retry package with tenacity
- rename the members CSV of archive and Drive exports to
  users_list_by_migrator.csv, so it no longer overwrites a source file #235
- switch Resana source auth to PKCE + bridge flow #190

### Fixed

- patch remaining frontend dependency vulnerabilities
- patch remaining mail dependency vulnerabilities
- patch Handlebars and js-yaml vulnerabilities in the API client generator
- remove vulnerable legacy tooling and crypto polyfills from Storybook
- fix illustration page finish
- fix CI checks (self-hosted runner deps, gitlint job, test-back env vars)
- fix Resana access token refresh crashing with KeyError: 'access_token'
- fix HTML entities not decoded in Resana workspace/folder/file names
- fix standalone bootstrap (OIDC endpoint, CSRF) and update README #105
- secure archive ZIP download link
- fix export crash on folder/file names containing "/" #165
- fix lint-git print() check matching removed lines instead of only added ones
- fix error modal looping infinitely on connect page #138
- use a more complete Resana API endpoint to list workspace users #213
- retry Drive upload-ended notification on transient network timeouts #176
- retry Drive API calls on transient 5xx errors instead of failing #208
- retry Resana file download and skip failing files instead of aborting #175
- skip and list files refused by Drive instead of failing the migration
- declare the file size when creating Drive items, required by recent Drive
- exclude Resana workspaces where user isn't Animateur from migration #110 #160
- exclude Resana personal workspaces from migration by default #163
- fix user.csv not generated for locked Resana workspaces #169
- fix accented filenames mangled in workspace ZIP export #166
- pull MinIO images from Chainguard since quay.io pulls are gated
- share migrated Drive workspaces with the exact member email, not a lookalike

### Removed

- delete unused var in Makefile

[unreleased]: https://github.com/suitenumerique/drive-migrator/compare/v0.19.4...main
[v0.19.4]: https://github.com/suitenumerique/drive-migrator/releases/v0.19.4
[v0.19.3]: https://github.com/suitenumerique/drive-migrator/releases/v0.19.3
[v0.19.2]: https://github.com/suitenumerique/drive-migrator/releases/v0.19.2
[v0.19.1]: https://github.com/suitenumerique/drive-migrator/releases/v0.19.1
[v0.19.0]: https://github.com/suitenumerique/drive-migrator/releases/v0.19.0
[v0.18.0]: https://github.com/suitenumerique/drive-migrator/releases/v0.18.0
[v0.17.0]: https://github.com/suitenumerique/drive-migrator/releases/v0.17.0
[v0.16.1]: https://github.com/suitenumerique/drive-migrator/releases/v0.16.1
[v0.16.0]: https://github.com/suitenumerique/drive-migrator/releases/v0.16.0
[v0.15.0]: https://github.com/suitenumerique/drive-migrator/releases/v0.15.0
[v0.14.1]: https://github.com/suitenumerique/drive-migrator/releases/v0.14.1
[v0.14.0]: https://github.com/suitenumerique/drive-migrator/releases/v0.14.0
[v0.13.0]: https://github.com/suitenumerique/drive-migrator/releases/v0.13.0
[v0.12.1]: https://github.com/suitenumerique/drive-migrator/releases/v0.12.1
[v0.12.0]: https://github.com/suitenumerique/drive-migrator/releases/v0.12.0
[v0.11.0]: https://github.com/suitenumerique/drive-migrator/releases/v0.11.0
[v0.10.1]: https://github.com/suitenumerique/drive-migrator/releases/v0.10.1
[v0.10.0]: https://github.com/suitenumerique/drive-migrator/releases/v0.10.0
[v0.9.0]: https://github.com/suitenumerique/drive-migrator/releases/v0.9.0
[v0.8.10]: https://github.com/suitenumerique/drive-migrator/releases/v0.8.10
