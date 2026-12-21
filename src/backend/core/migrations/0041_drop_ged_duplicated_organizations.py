from django.db import migrations


def drop_ged_duplicated_organizations(apps, schema_editor):
    """Drop the organizations the animator sync stored under their GED id.

    The admin sync stores the same organization under its portal id, so they
    showed twice. Only rows with no portal id, no admin and Resana workspaces
    are dropped. Their workspaces are unlinked; the next admin sync links them
    to the portal row.
    """
    organization = apps.get_model("core", "Organization")
    workspace = apps.get_model("core", "Workspace")
    duplicates = set(
        organization.objects.filter(
            portal_id__isnull=True,
            admins__isnull=True,
            workspaces__source_type="resana",
        ).values_list("pk", flat=True)
    )
    workspace.objects.filter(organization__in=duplicates).update(organization=None)
    organization.objects.filter(pk__in=duplicates).delete()


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0040_featureflag_resume_failed_migrations"),
    ]

    operations = [
        migrations.RunPython(
            drop_ged_duplicated_organizations, migrations.RunPython.noop
        ),
    ]
