# Archive connector

Zips a workspace and stores the zip on S3. The user gets a download link by
mail.

| | |
|---|---|
| Direction | Destination |
| Path | `core.destinations.archive.backend.ArchiveDestinationBackend` |
| Stored name | `archive` |
| Maintainer | The maintainers of this repository |

## Requirements

An S3-compatible storage with an existing bucket.

## Enable it

```bash
DESTINATION_BACKENDS=core.destinations.archive.backend.ArchiveDestinationBackend
AWS_S3_ENDPOINT_URL=https://s3.example.com
AWS_S3_ACCESS_KEY_ID=<key>
AWS_S3_SECRET_ACCESS_KEY=<secret>
AWS_STORAGE_BUCKET_NAME=migrator
```

| Variable | Default | Effect |
|---|---|---|
| `AWS_S3_ENDPOINT_URL` | | Address of the storage, as the backend reaches it |
| `AWS_S3_DOWNLOAD_URL` | | Set it when the browser reaches the storage at another address |
| `AWS_S3_ACCESS_KEY_ID`, `AWS_S3_SECRET_ACCESS_KEY` | | Credentials |
| `AWS_STORAGE_BUCKET_NAME` | `main-media-storage` | The bucket |

These settings also serve the zips of files refused by other destinations.

## Who can migrate what

No account is needed. Only the user who started the migration can download the
archive.

## What is migrated

| | Migrated | Notes |
|---|---|---|
| Files | Yes | |
| Folders | Yes | |
| Members | As a list | In `users_list_by_migrator.csv` (name, first name, email), at the root |
| Rights on folders and files | No | |

## What changes on the platform

The migrator does not delete archives: set a retention rule on the bucket. A
new archive of the same workspace replaces the previous one.

## Known limits

- The worker disk must hold up to three times the size of the workspace.
- A download link lasts 5 minutes. The page the mail points to creates a new
  one each time.

## Troubleshooting

| Symptom | Cause | What to do |
|---|---|---|
| The download link does not open | The browser cannot reach `AWS_S3_ENDPOINT_URL` | Set `AWS_S3_DOWNLOAD_URL` |

## For developers

The zip is written by `ArchiveManager` in `core/processing/folder_helper.py`,
then rewritten so that accented names are read as UTF-8 by every tool.
