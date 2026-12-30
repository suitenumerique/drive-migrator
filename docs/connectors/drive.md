# La Suite Drive connector

Recreates a workspace as a folder of [La Suite
Drive](https://github.com/suitenumerique/drive), through its external API.

| | |
|---|---|
| Direction | Destination |
| Path | `core.destinations.drive.backend.DriveDestinationBackend` |
| Stored name | `drive` |
| Maintainer | The maintainers of this repository |

## Requirements

On the Drive instance, the resource server and the external API must be
enabled, with these actions:

| Resource | Actions |
|---|---|
| `items` | `create`, `list`, `retrieve`, `destroy`, `children`, `upload_ended` |
| `item_access` | `create` |
| `item_invitation` | `create` |
| `users` | `get_me`, `list` |

The [local setup guide](../local-setup-with-drive.md#step-2-configure-drive)
shows the matching `EXTERNAL_API` value. The worker must also reach the S3
storage of Drive, where files are sent directly.

## Enable it

Choose first how the migrator authenticates, with `DRIVE_AUTH_MODE`:

| Mode | Files are created by | Needs |
|---|---|---|
| `service_account` (default) | A technical account | `DRIVE_OIDC_*` |
| `user_token` | The user, with their login token | A login provider shared with Drive |
| `user_exchanged_token` | The user, with a token exchanged for a longer one | A Menshen server, `MENSHEN_*` and `DRIVE_TOKEN_EXCHANGE_*` |

```bash
DESTINATION_BACKENDS=core.destinations.drive.backend.DriveDestinationBackend
DRIVE_BASE_URL=https://drive.example.com
DRIVE_AUTH_MODE=user_token
```

| Variable | Default | Effect |
|---|---|---|
| `DRIVE_BASE_URL` | empty | Address of Drive |
| `DRIVE_API_BASE_URL`, `DRIVE_FRONTEND_URL` | `DRIVE_BASE_URL` | Set them when the API and the interface have different addresses |
| `DRIVE_AUTH_MODE` | `service_account` | See above |
| `DRIVE_OIDC_TOKEN_ENDPOINT`, `DRIVE_OIDC_CLIENT_ID`, `DRIVE_OIDC_CLIENT_SECRET` | empty | Technical account |
| `DRIVE_ACCOUNT_POLICY` | `user_created` | In user modes: `user_created` asks the user to log in to Drive once first, `auto_created` lets Drive create the account |
| `DRIVE_SHARE_MEMBERS` | `True` | Shares the folder with the workspace members |
| `DRIVE_RETRY_MAX_ATTEMPTS`, `DRIVE_RETRY_WAIT_MULTIPLIER`, `DRIVE_RETRY_WAIT_MIN` | `3`, `2`, `2` | Retries on network errors |
| `DRIVE_INTEGRITY_ANALYSIS_TIMEOUT`, `DRIVE_INTEGRITY_ANALYSIS_POLL_INTERVAL` | `300`, `10` | Seconds spent waiting for the malware analysis during the [integrity check](../migration-integrity-check.md) |

## Who can migrate what

In user modes, the user becomes the owner of the folder. With `user_created`,
a user without a Drive account cannot start a migration. The technical account
needs no user account.

## What is migrated

| | Migrated | Notes |
|---|---|---|
| Files | Yes | Except those Drive refuses, given back to the user in a zip |
| Folders | Yes | Under one root folder named after the workspace |
| Members | Yes | **Every member becomes owner** of the root folder. Those without an account are invited by email |
| Rights on folders and files | No | |

A `users_list_by_migrator.csv` file with the members' emails is added to the
folder when the source gives members.

With `DRIVE_SHARE_MEMBERS=False`, the folder is shared with nobody. In
`service_account` mode that includes the user who started the migration, so
combine it with a user mode.

## What changes on the platform

A failed run leaves its folder on Drive. The user can resume it, which skips
the files already sent, or restart it, which creates a second folder. This
needs the [`resume-failed-migrations`](../architecture.md#feature-flags) flag.

## Known limits

- A file refused for its extension, its type or its size is skipped, as is one
  blocked by a firewall in front of Drive.
- Each file is read into memory to be sent: size the worker for the largest.

## Troubleshooting

| Symptom | Cause | What to do |
|---|---|---|
| The user is told to log in again | Their token expired before a folder was created | Log in and start again |
| `DriveFolderDeleted` in the logs | The folder of a failed run was deleted on Drive | Start a new migration |
| Every file is refused, the run fails | Drive refuses the file types, or a firewall blocks the requests | Read the refusal codes in `upload_errors` of the run |

## For developers

- In `user_token` mode, the token is refreshed with `OIDC_OP_TOKEN_ENDPOINT` and
  the migrator's own OIDC client.
- In user modes, Drive makes the token holder the owner of the items. In
  `service_account` mode, the migrator shares the root folder with the user.
- `drive_backend.py` is the HTTP client, `backend.py` the connector.
- A file takes three calls: create the item, send the bytes to S3, then
  confirm with `upload-ended`.
- An item creation is never replayed blindly: the migrator chooses the id, and
  checks whether the item exists after an unclear failure.
