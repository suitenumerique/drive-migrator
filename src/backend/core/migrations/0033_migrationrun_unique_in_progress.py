from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0032_copy_tokens_and_migration_runs"),
    ]

    operations = [
        migrations.AddConstraint(
            model_name="migrationrun",
            constraint=models.UniqueConstraint(
                condition=models.Q(
                    (
                        "status__in",
                        ["PENDING", "FETCHING", "FETCHED", "PUSHING", "PUSHED"],
                    )
                ),
                fields=("workspace",),
                name="uniq_migration_run_in_progress",
                violation_error_message="A migration of this workspace is already in progress.",
            ),
        ),
    ]
