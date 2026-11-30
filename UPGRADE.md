# Upgrade

All instructions to upgrade this project from one release to the next will be
documented in this file. Upgrades must be run sequentially, meaning you should
not skip minor/major releases while upgrading (fix releases can be skipped).

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

For most upgrades, you just need to run the django migrations with
the following command inside your docker container:

`python manage.py migrate`

(Note : in your development environment, you can `make migrate`.)

## [Unreleased]

- Migration `0037_copy_tokens_and_migration_runs` turns every stored run into
  a `MigrationRun`. A run still exporting while it applies would stay
  `PENDING` for ever, and keep its workspace from being migrated again: the
  old code finishes it on the `Workspace` only. Before `migrate`, stop the
  workers that run exports and wait until no migration is in progress. A run
  stuck anyway must be cleared by hand: `MigrationRun.clear()` in a Django
  shell.
- The admin organization refresh runs on a new Celery queue, `admin-sync`,
  consumed by the new `celeryAdminSync` worker of the Helm chart.
  `commonEnvVars` is empty in the chart, so add a `celeryAdminSync` block to
  the values of each environment, with the same `envVars` and `image` as
  `celery` (see `src/helm/env.d/dev/values.yaml.gotmpl`). Without it the
  worker has no configuration, nothing consumes the `admin-sync` queue and a
  refresh never ends. Keep `--concurrency=1`: two refreshes at once can mix
  up the members of two spaces.
- Migration `0031_organization_admin_reporting` runs
  `CREATE EXTENSION IF NOT EXISTS unaccent`. The database role used by the
  migration must be allowed to create it: a superuser, or, from
  PostgreSQL 13 (`unaccent` is a trusted extension), a role with the `CREATE`
  privilege on the database. Otherwise have a DBA run
  `CREATE EXTENSION IF NOT EXISTS unaccent;` on the database before
  `python manage.py migrate`.
