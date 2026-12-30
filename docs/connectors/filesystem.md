# Local folder connector

Reads workspaces from a directory. Made for development and tests, and for
content already downloaded from a platform.

| | |
|---|---|
| Direction | Source |
| Path | `core.sources.filesystem.FileSystemSourceBackend` |
| Stored name | `filesystem` |
| Maintainer | The maintainers of this repository |

## Requirements

A directory readable by the backend and the worker, at the same path.

## Enable it

```bash
SOURCE_BACKEND=core.sources.filesystem.FileSystemSourceBackend
FILESYSTEM_SOURCE_ROOT=/demo-data
```

| Variable | Default | Effect |
|---|---|---|
| `FILESYSTEM_SOURCE_ROOT` | `/demo-data` | Root of the directory |

```
/demo-data/
  jane@example.com/       one directory per user, named after their email
    Project A/            one workspace
      _users.csv          optional members: name,first name,email, no header
      report.pdf
```

## Who can migrate what

A user sees the workspaces of the directory named after their email, and only
those.

## What is migrated

| | Migrated | Notes |
|---|---|---|
| Files | Yes | |
| Folders | Yes | |
| Members | Yes | From `_users.csv` |
| Rights on folders and files | No | |

## What changes on the platform

Nothing: the directory is only read.

## Known limits

A path is the id of a file: renaming a file between a failed run and its
resumption sends it again.

## Troubleshooting

| Symptom | Cause | What to do |
|---|---|---|
| No workspace is listed | The directory name differs from the user's email, or `read-only-mode` is active | Check both |

## For developers

The shortest complete source: a good file to read first.
