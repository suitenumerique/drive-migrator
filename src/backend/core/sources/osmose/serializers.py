from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from core.models import FeatureFlag, MigrationRun, Token, Workspace
from core.utils import is_feature


class WorkspaceIntegritySerializer(serializers.Serializer):  # pylint: disable=abstract-method
    """File counts and result of the integrity check of the latest run."""

    migrated_files_count = serializers.IntegerField()
    source_files_count = serializers.IntegerField()
    # None when no destination was checked file by file (e.g. archive).
    sent_files_count = serializers.IntegerField(allow_null=True)
    is_check_passed = serializers.BooleanField(allow_null=True)


class WorkspaceSerializer(serializers.ModelSerializer):
    """A workspace and its latest migration runs.

    Prefetch prefetch_migration_runs_by_relevance() to serialize a list.
    """

    status = serializers.ChoiceField(
        choices=Workspace.Status.choices, source="run_status", read_only=True
    )
    destination_statuses = serializers.DictField(
        source="run_destination_statuses", read_only=True
    )
    destination_metadata = serializers.DictField(
        source="run_destination_metadata", read_only=True
    )
    is_truncated = serializers.BooleanField(source="run_is_truncated", read_only=True)
    integrity = serializers.SerializerMethodField()
    is_resumable = serializers.SerializerMethodField()
    resume_blocker = serializers.SerializerMethodField()

    class Meta:
        model = Workspace
        fields = [
            "id",
            "title",
            "status",
            "source_id",
            "source_type",
            "destination_statuses",
            "destination_metadata",
            "is_truncated",
            "integrity",
            "is_resumable",
            "resume_blocker",
        ]

    def _resume_enabled(self, user) -> bool:
        # Read once for the whole list, and only when a migration failed.
        if "resume_enabled" not in self.context:
            self.context["resume_enabled"] = is_feature(
                FeatureFlag.Name.RESUME_FAILED_MIGRATIONS, user
            )
        return self.context["resume_enabled"]

    def get_is_resumable(self, obj) -> bool:
        """Whether the requesting user may resume, or restart, the failed
        migration."""
        request = self.context.get("request")
        if request is None or obj.resumable_run(request.user) is None:
            return False
        return self._resume_enabled(request.user)

    @extend_schema_field(
        serializers.ChoiceField(choices=["not_drive", "other_user"], allow_null=True)
    )
    def get_resume_blocker(self, obj) -> str | None:
        """Why the requesting user may not resume the failed migration, None
        when there is none, or when resumption is off."""
        request = self.context.get("request")
        run = obj.current_migration_run()
        if (
            request is None
            or run is None
            or run.status != MigrationRun.Status.FAILURE
            or obj.resumable_run(request.user) is not None
            or not self._resume_enabled(request.user)
        ):
            return None
        if run.destination != Token.Backend.DRIVE:
            return "not_drive"
        return "other_user"

    @extend_schema_field(WorkspaceIntegritySerializer(allow_null=True))
    def get_integrity(self, obj):
        """None unless the queryset was annotated by with_latest_integrity() and
        the latest run has an integrity report."""
        migrated = getattr(obj, "integrity_migrated", None)
        if migrated is None:
            return None
        return {
            "migrated_files_count": migrated,
            "source_files_count": obj.integrity_source,
            "sent_files_count": obj.integrity_sent,
            "is_check_passed": obj.has_integrity_check_passed,
        }
