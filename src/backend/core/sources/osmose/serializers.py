from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from core.models import Workspace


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
        ]

    def get_is_resumable(self, obj) -> bool:
        """Whether the requesting user may resume the failed migration."""
        request = self.context.get("request")
        return request is not None and obj.resumable_run(request.user) is not None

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
