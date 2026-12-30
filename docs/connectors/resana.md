# Resana connector

## Workspace tree and downloads

`get_workspace_structure` builds the tree in two passes
(`core/sources/resana/backend.py`).

The first pass is the Interstis GED `explore` API. One call returns one
level, so each child folder is another call. The root folder is virtual.
GED explore omits a file that still has its own droit: folder `saveDroit`
does not lift a file-level droit.

The second pass runs when `source_lock_state` holds the workspace slug
recorded by `begin_export`. Those missing files are listed from the PHP
portal and attached to the GED folder with the same name path.
`list_files` pages `getPerimeterElements` (`tabInformation`) by 500 until
a short page. A page whose ids were already returned is an error, so an
ignored offset cannot drop the rest of the folder. An empty JSON list
falls back to `listeActualitesPerimetre`, the HTML listing animators use.
The portal default inbox (`defaut == "1"`) is not migrated.

A PHP file with no droit and the same display name as a GED file is that
same file and is skipped. A file with a droit that shares the name is
kept as `name (id).ext`, so the Drive upload does not overwrite the
visible file. A path that matches two GED folders is not migrated: its
files are not filed into the first match. Both cases are stored on
`source_lock_state["duplicate_files"]` and named in the starter's mail.
A path that matches no GED folder is logged at warning and left
unmigrated. As far as we understand, that case should not happen.

`download_file` then follows the mark on the `SourceFile`. A file with
`raw_data["php"]` is streamed from
`GET /public/document/downloadFichier/{id}` with the workspace slug
(`ResanaLockClient.download_file`). It lands on the same local path as a
GED file, and Drive upload is unchanged. Any other file is downloaded
from the Interstis GED API by uuid.

The portal answers a failed download with the login page or a JSON object
that has an `error` key. Those bodies are rejected. A response with
`Content-Disposition: attachment` is the document itself and is kept,
including a real `.html` or `.json` file.
