# Developer documentation

These pages explain how the migrator works, how to change it, how to add a
connector and how to run your own instance.

## Code and instances

The project keeps two things apart, and so does this documentation:

- **The code**, in this repository: a migration pipeline, a contract for
  connectors, and the connectors themselves. No connector is mandatory.
- **An instance**: one deployment of that code by an operator, who chooses the
  source, the destinations, the login provider and the help links.

DINUM runs one instance. Its choices (which connectors are on, which platforms
it targets) are configuration, not properties of the project. A software
vendor or an administration can run its own instance, with its own connectors.

## Understand

- [Architecture](./architecture.md): how a migration goes through the code

## Contribute to the migrator

- [Development guide](./development.md): run it, test it, change it
- [Local setup with La Suite Drive](./local-setup-with-drive.md)
- [CONTRIBUTING.md](../CONTRIBUTING.md): commits, pull requests, rules on
  AI-assisted contributions
- [AGENTS.md](../AGENTS.md): instructions for coding agents

## Build a connector

- [Adding a connector](./adding-a-connector.md): a source or a destination,
  step by step
- [Documenting a connector](./connectors/documenting-a-connector.md), with a
  template
- [Existing connectors](./connectors/README.md): one page each

## Run an instance

- [Running your own instance](./running-your-own-instance.md): choose the
  connectors, the login, the help links

## Reference

- [Backend settings layout](./backend-settings.md)
- [Migration integrity check](./migration-integrity-check.md)
- [TypeScript API client](./tsclient.md)
