# <Platform> connector

One or two sentences: what it reads or writes, through which API, and with
which account (technical account, or the user's own login).

| | |
|---|---|
| Direction | Source, destination, or both |
| Path | `core.sources.<platform>.backend.<Class>` |
| Stored name | `source_type` or `name`, never to be changed |
| Maintainer | Name, organization, GitHub account |

## Requirements

What the administrator of the platform must create or allow before anything
works: account, API client, scopes, network access. Name the versions of the
platform it was tested with.

## Enable it

A block to copy, with example values and no real secret:

```bash
SOURCE_BACKEND=core.sources.<platform>.backend.<Class>
<PLATFORM>_API_URL=https://api.example.com
```

| Variable | Default | Effect |
|---|---|---|
| `<PLATFORM>_API_URL` | none, required | |

Add any scheduled command or extra worker it needs.

## Who can migrate what

For a source: which workspaces a user sees, and which ones are hidden.
For a destination: the account the user needs, and who creates it.

## What is migrated

| | Migrated | Notes |
|---|---|---|
| Files | | |
| Folders | | |
| Members | | Which access they get |
| Rights on folders and files | | |

Say what is left behind: versions, comments, links...

## What changes on the platform

For a source: does the run lock or modify the workspace? What stays changed
afterwards?
For a destination: what a failed run leaves behind.

## Known limits

Sizes, file types, name lengths, rate limits, token lifetimes.

## Troubleshooting

| Symptom | Cause | What to do |
|---|---|---|

Name who to contact for a problem on the platform side, if it is public.
See [Who supports what](../running-your-own-instance.md#who-supports-what).

## For developers

What a reader cannot guess from the code: API quirks, undocumented endpoints,
choices made and why. Link the API documentation if it is public.
