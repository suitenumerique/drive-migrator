"""Merge each GED organization with the portal organization of the same name.

Before the fix, the animator sync stored an organization under its GED uuid
and the admin sync stored it again under its portal id (source_id = portal_id).
The org sync then moved every space to the portal row, so no space links the
two rows any more: the exact name is the only key left.

A pair is merged only when the name is unique on both sides. The kept row is
the GED one (source_id = uuid), which takes the portal id, the portal row's
workspaces, admins and last_sync; the portal row is deleted. Ambiguous names
are left for the syncs, which reconcile them through a shared space.
"""

from collections import defaultdict

from django.db import migrations

import structlog

logger = structlog.get_logger(__name__)


def _unique_by_name(rows):
    by_name = defaultdict(list)
    for row in rows:
        by_name[row.name].append(row)
    return {name: group[0] for name, group in by_name.items() if len(group) == 1}


def merge_duplicate_organizations(apps, schema_editor):
    Organization = apps.get_model("core", "Organization")
    Workspace = apps.get_model("core", "Workspace")

    ged_rows = _unique_by_name(Organization.objects.filter(portal_id__isnull=True))
    portal_rows = _unique_by_name(
        row
        for row in Organization.objects.filter(portal_id__isnull=False)
        if row.source_id == row.portal_id
    )
    for name, ged in ged_rows.items():
        portal = portal_rows.get(name)
        if portal is None:
            continue
        portal_id = portal.portal_id
        moved = Workspace.objects.filter(organization=portal).update(organization=ged)
        ged.admins.add(*portal.admins.all())
        last_syncs = [v for v in (ged.last_sync, portal.last_sync) if v is not None]
        ged.last_sync = max(last_syncs) if last_syncs else None
        portal.delete()
        ged.portal_id = portal_id
        ged.save()
        logger.info(
            "organization_merged",
            kept_organization_id=str(ged.pk),
            portal_id=portal_id,
            ged_id=ged.source_id,
            workspaces_moved=moved,
            origin="migration_0032",
        )


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0031_organization_admin_reporting"),
    ]

    operations = [
        migrations.RunPython(
            merge_duplicate_organizations, migrations.RunPython.noop
        ),
    ]
