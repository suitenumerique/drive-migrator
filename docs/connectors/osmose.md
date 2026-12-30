# Osmose connector

Reads Osmose workspaces through its API, with a technical account.

| | |
|---|---|
| Direction | Source |
| Path | `core.sources.osmose.backend.OsmoseSourceBackend` |
| Stored name | `osmose` |
| Maintainer | The maintainers of this repository |

> Written from the code. Requirements on the Osmose side and tested versions
> are to be completed by someone with access to a platform.

## Requirements

An Osmose account able to read the workspaces to migrate, and an RSA key pair
accepted by the platform: the migrator signs its own tokens.

## Enable it

```bash
SOURCE_BACKEND=core.sources.osmose.backend.OsmoseSourceBackend
```

| Variable | Default | Effect |
|---|---|---|
| `OSMOSE_API_ENDPOINT` | | Address of the API |
| `OSMOSE_BASE_ENDPOINT` | | Base address of the file downloads |
| `OSMOSE_PKI_RSA_PRIVATE_KEY`, `OSMOSE_PKI_RSA_PRIVATE_KEY_PASSPHRASE` | | Key signing the tokens |
| `OSMOSE_JWT_SUB`, `OSMOSE_JWT_ISS` | | Account and issuer written in the tokens |
| `OSMOSE_JWT_IP_MASK` | | Optional IP restriction written in the tokens |
| `OSMOSE_BACKEND_ACCEPT_404` | `False` | Does not retry a download that answers 404 |
| `OSMOSE_BACKEND_DEBUG` | `False` | Writes API answers to `/tmp`. They hold personal data: never in production |
| `OSMOSE_RETRY_MAX_ATTEMPTS`, `OSMOSE_RETRY_WAIT_MULTIPLIER`, `OSMOSE_RETRY_WAIT_MIN` | `5`, `2`, `2` | Retries |

## Who can migrate what

A user sees the workspaces they administer on Osmose. They are matched by
email. Workspace models are hidden.

## What is migrated

| | Migrated | Notes |
|---|---|---|
| Files | Yes | The documents of kind `filedocument` |
| Folders | Yes | Osmose categories |
| Members | Yes | Passed to the destination, which decides what to do |
| Rights on folders and files | No | |

Other content (wikis, calendars, discussions) is left behind.

## What changes on the platform

Nothing: the connector only reads.

## Known limits

- At most 1000 workspaces per user.

## Troubleshooting

| Symptom | Cause | What to do |
|---|---|---|
| No workspace is listed | No Osmose member has the user's email, or they administer none | Check the account on Osmose |

## For developers

`osmose_real_backend.py` is the HTTP client. `backend.py` converts its objects
to the types of the contract.
