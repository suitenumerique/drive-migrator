# Agent guidelines for the migrator

For AI agents that help a human contribute to this repository. The human
documentation is in [docs/](docs/README.md): this file only holds what an
agent needs first, and links to the rest.

## Your human is the contributor

- **Never open a pull request**, whatever you are asked: `CONTRIBUTING.md`
  forbids it. Do not push either. Prepare the change, and leave the rest to
  your human.
- They must be able to explain every line. Keep changes small, say why you
  made each choice, and point out what you are unsure of.
- Remind them to disclose the use of AI in the pull request, and to sign off
  their commits themselves (`git commit --signoff`). The sign-off commits
  them, not you.
- Reviews are done by a small team. Do what was asked and nothing more: no
  drive-by refactoring, no fix of unrelated code. Report it instead.
- For a new connector, a contract or a pipeline change, check that an issue
  exists before coding. If not, offer to draft one.

## Read before you code

| Task | Read |
|---|---|
| Anything in `src/backend/core/` | [Architecture](docs/architecture.md) |
| A new connector | [Adding a connector](docs/adding-a-connector.md), then the closest [existing one](docs/connectors/README.md) |
| The page of a connector | [Documenting a connector](docs/connectors/documenting-a-connector.md) |
| A setting | [Backend settings layout](docs/backend-settings.md) |
| Commands, tests, CI | [Development guide](docs/development.md) |

## Commands

Everything runs in Docker, from the root of the repository:

```bash
bin/pytest core/tests/sources/test_filesystem.py -q   # one file, first
make test                                             # all backend tests, last
make lint                                             # ruff and pylint
make frontend-lint
docker compose run --rm -w /app/src/frontend node yarn app:test
```

If Docker is not available, say which checks you could not run.

## Rules that are easy to break

- **Code and instances are separate.** Anything that can differ between two
  deployments is a setting with a neutral default. Never write a DINUM address,
  contact or text in the code.
- **The pipeline does not name platforms.** Extend the contract in
  `core/backends/` instead.
- **Runs live on `MigrationRun`, logins on `Token`.** `Workspace.status`,
  `Workspace.destination_statuses` and the token columns of `User` are
  leftovers: do not read or write them. A connector or a pull request older
  than `MigrationRun` uses `export(workspace, user, ...)` and
  `set_destination_status`: do not copy it as is.
- **A synchronous destination ends its run** with `run.finish(...)`.
  `finalize_export` never raises.
- **A changed hook signature breaks connectors kept in other repositories.**
- **No token, file name or personal data in logs.** Some older code does it: do
  not copy it.
- **No `print(` in Python**: the CI refuses it, comments aside.
- `CHANGELOG.md` gets a line under 80 characters. Commit titles follow
  `<gitmoji>(scope) lowercase title`.

## Working on a connector

- **Never invent an API.** Endpoints, fields, limits and error codes come from
  documentation or real answers your human gives you. If something is missing,
  ask, and list it as an open question.
- Do not call a real platform, and do not ask for its credentials. Mock it with
  `responses`, from answers with personal data removed.
- `get_workspaces` decides who can migrate what. Have your human check that
  rule explicitly.
- Say plainly what is not migrated, and which access members get.
- In the connector page, mark what comes from the code only and was not tested.

## Do not read whole, do not edit by hand

`uv.lock`, `yarn.lock`, `src/backend/core/templates/mail/` (built from
`src/mail/`), and applied migrations. Search `CHANGELOG.md` and
`translations.json` rather than reading them.

## Keep this file short

Add a line only for something verified, that agents get wrong, and that is not
in `docs/`. If humans need it too, it belongs in `docs/`.
