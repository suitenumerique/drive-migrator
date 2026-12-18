from django.db import migrations, models

RESUME_FAILED_MIGRATIONS = "resume-failed-migrations"


def add_resume_failed_migrations_flag(apps, schema_editor):
    """The flag stays off until someone enables it in the Django admin, for
    everyone or for some users: is_feature() treats a missing row as on."""
    feature_flag = apps.get_model("core", "FeatureFlag")
    feature_flag.objects.get_or_create(
        name=RESUME_FAILED_MIGRATIONS, defaults={"is_active": False}
    )


def remove_resume_failed_migrations_flag(apps, schema_editor):
    feature_flag = apps.get_model("core", "FeatureFlag")
    feature_flag.objects.filter(name=RESUME_FAILED_MIGRATIONS).delete()


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0039_migrationrun_resumed_from_migrateditem"),
    ]

    operations = [
        migrations.AlterField(
            model_name="featureflag",
            name="name",
            field=models.CharField(
                choices=[
                    ("allow-new-tasks", "Allow New Tasks"),
                    ("read-only-mode", "Read Only Mode"),
                    ("auto-validate-new-users", "Auto Validate New Users"),
                    ("file-integrity-tracking", "File Integrity Tracking"),
                    ("admin-reporting", "Admin Reporting"),
                    ("resume-failed-migrations", "Resume Failed Migrations"),
                ],
                max_length=32,
                unique=True,
            ),
        ),
        migrations.RunPython(
            add_resume_failed_migrations_flag, remove_resume_failed_migrations_flag
        ),
    ]
