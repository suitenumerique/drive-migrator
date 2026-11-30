import uuid

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0030_extrataskinfo_has_integrity_check_passed"),
    ]

    operations = [
        migrations.CreateModel(
            name="Token",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4,
                        editable=False,
                        help_text="primary key for the record as UUID",
                        primary_key=True,
                        serialize=False,
                        verbose_name="id",
                    ),
                ),
                (
                    "created_at",
                    models.DateTimeField(
                        auto_now_add=True,
                        help_text="date and time at which a record was created",
                        verbose_name="created on",
                    ),
                ),
                (
                    "updated_at",
                    models.DateTimeField(
                        auto_now=True,
                        help_text="date and time at which a record was last updated",
                        verbose_name="updated on",
                    ),
                ),
                (
                    "backend",
                    models.CharField(
                        help_text="Slug of the platform this credential belongs to.",
                        max_length=64,
                    ),
                ),
                (
                    "access_token",
                    models.TextField(
                        blank=True,
                        default="",
                        help_text="Encrypted with core.encryption.encrypt_token.",
                    ),
                ),
                (
                    "refresh_token",
                    models.TextField(
                        blank=True,
                        default="",
                        help_text="Encrypted with core.encryption.encrypt_token.",
                    ),
                ),
                (
                    "expires_at",
                    models.DateTimeField(
                        blank=True,
                        help_text="Expiry datetime of the stored access token.",
                        null=True,
                    ),
                ),
                (
                    "extra_info",
                    models.JSONField(
                        blank=True,
                        default=dict,
                        help_text="Platform-specific values. Secrets are encrypted with core.encryption.encrypt_token.",
                    ),
                ),
                (
                    "user",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="tokens",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
            options={
                "indexes": [
                    models.Index(
                        fields=["user", "backend", "-created_at"],
                        name="token_user_backend_idx",
                    )
                ],
            },
        ),
        migrations.CreateModel(
            name="MigrationRun",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4,
                        editable=False,
                        help_text="primary key for the record as UUID",
                        primary_key=True,
                        serialize=False,
                        verbose_name="id",
                    ),
                ),
                (
                    "created_at",
                    models.DateTimeField(
                        auto_now_add=True,
                        help_text="date and time at which a record was created",
                        verbose_name="created on",
                    ),
                ),
                (
                    "updated_at",
                    models.DateTimeField(
                        auto_now=True,
                        help_text="date and time at which a record was last updated",
                        verbose_name="updated on",
                    ),
                ),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("PENDING", "Pending"),
                            ("SUCCESS", "Success"),
                            ("FAILURE", "Failure"),
                            ("CLEARED", "Cleared"),
                        ],
                        default="PENDING",
                        max_length=10,
                    ),
                ),
                ("destination_statuses", models.JSONField(blank=True, default=dict)),
                ("destination_metadata", models.JSONField(blank=True, default=dict)),
                ("members", models.JSONField(blank=True, default=list)),
                ("is_truncated", models.BooleanField(default=False)),
                ("source_lock_state", models.JSONField(blank=True, default=dict)),
                ("download_errors", models.JSONField(blank=True, default=list)),
                ("upload_errors", models.JSONField(blank=True, default=list)),
                (
                    "source_token",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="source_migration_runs",
                        to="core.token",
                    ),
                ),
                (
                    "user",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="migration_runs",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "workspace",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="migration_runs",
                        to="core.workspace",
                    ),
                ),
                (
                    "destination_tokens",
                    models.ManyToManyField(
                        blank=True,
                        related_name="destination_migration_runs",
                        to="core.token",
                    ),
                ),
            ],
            options={
                "ordering": ["-created_at"],
                "indexes": [
                    models.Index(
                        fields=["workspace", "created_at"],
                        name="migration_run_ws_created_idx",
                    )
                ],
            },
        ),
        migrations.AddField(
            model_name="extrataskinfo",
            name="migration_run",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="task_infos",
                to="core.migrationrun",
            ),
        ),
    ]
