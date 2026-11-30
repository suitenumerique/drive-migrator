from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0032_copy_tokens_and_migration_runs"),
    ]

    operations = [
        migrations.AddConstraint(
            model_name="migrationrun",
            constraint=models.UniqueConstraint(
                condition=models.Q(("status", "SUCCESS")),
                fields=("workspace",),
                name="uniq_migration_run_success",
            ),
        ),
        migrations.AddConstraint(
            model_name="migrationrun",
            constraint=models.UniqueConstraint(
                condition=models.Q(("status", "PENDING")),
                fields=("workspace",),
                name="uniq_migration_run_pending",
            ),
        ),
    ]
