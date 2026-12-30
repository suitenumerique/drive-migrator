# Connectors

The connectors in this repository. None is mandatory: each instance enables
the ones it wants, see
[Running your own instance](../running-your-own-instance.md#choose-the-connectors).

## Sources

| Platform | `SOURCE_BACKEND` | Settings |
|---|---|---|
| [Osmose](./osmose.md) | `core.sources.osmose.backend.OsmoseSourceBackend` | `OSMOSE_*` |
| [Resana](./resana.md) | `core.sources.resana.backend.ResanaSourceBackend` | `RESANA_*`, and `EXTRA_API_URL_MODULES=core.sources.resana.urls` |
| [Local folder](./filesystem.md) | `core.sources.filesystem.FileSystemSourceBackend` | `FILESYSTEM_SOURCE_ROOT` |

## Destinations

| Platform | Entry of `DESTINATION_BACKENDS` | Settings |
|---|---|---|
| [Archive (zip)](./archive.md) | `core.destinations.archive.backend.ArchiveDestinationBackend` | `AWS_*` |
| [La Suite Drive](./drive.md) | `core.destinations.drive.backend.DriveDestinationBackend` | `DRIVE_*`, and `MENSHEN_*` for the token exchange |
| [Resana](./resana.md) | `core.destinations.resana.backend.ResanaDestinationBackend` | `RESANA_*` |

## Add yours

- [Adding a connector](../adding-a-connector.md): write the code
- [Documenting a connector](./documenting-a-connector.md): write its page, from
  the [template](./TEMPLATE.md)
