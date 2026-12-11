from urllib.parse import urlencode

from django.conf import settings
from django.contrib.sites.models import Site
from django.core import mail
from django.template.loader import render_to_string
from django.utils.text import slugify
from django.utils.translation import gettext_lazy as _

from celery.utils.log import get_task_logger

from core.backends.destination import DestinationRegistry
from core.backends.source import SourceManager
from core.models import Workspace
from core.processing.rejected_files import REJECTED_FILES_S3_KEY

logger = get_task_logger(__name__)


def _destination_label(name: str) -> str:
    """Label of a destination, its slug once it is no longer configured."""
    try:
        return DestinationRegistry.get(name).label
    except ValueError:
        return name


class MailsManager:
    def get_recipients(self, user):
        if settings.APP_EMAIL_FORCE_TO:
            return [settings.APP_EMAIL_FORCE_TO]
        return [user.email]

    def send_migration_mail(
        self, user, workspace: Workspace, template_name: str, context: dict
    ):
        """Render and send a migration-related email.

        `template_name` selects mail/html/{template_name}.html and
        mail/text/{template_name}.txt. `context` must include a "title" key
        (used both as the email subject and in the template). Any destination
        backend (archive, resana, drive, ...) can reuse this without duplicating
        the render/send boilerplate.
        """
        title = context["title"]
        logger.info(f"Sending '{template_name}' mail to {user.email}")
        source_label = SourceManager().get_backend().label
        template_vars = {
            "site": Site.objects.get_current(),
            "email": user.email,
            "workspace_name": workspace.title,
            "source_label": source_label,
            "failed_files_count": len(workspace.download_errors)
            + len(workspace.upload_errors),
            "rejected_files_links": self._rejected_files_links(workspace),
            **context,
        }
        msg_html = render_to_string(f"mail/html/{template_name}.html", template_vars)
        msg_plain = render_to_string(f"mail/text/{template_name}.txt", template_vars)
        message = mail.EmailMultiAlternatives(
            title,
            msg_plain,
            settings.EMAIL_FROM,
            self.get_recipients(user),
        )
        message.attach_alternative(msg_html, "text/html")
        if failed_files_csv := workspace.get_failed_files_csv(source_label):
            message.attach(
                # pylint: disable-next=fixme
                # TODO: French only until the backend ships translations (.po).
                f"fichiers-non-migres-{slugify(workspace.title)}.csv",
                failed_files_csv,
                "text/csv",
            )
        message.send(fail_silently=False)

    @staticmethod
    def _rejected_files_links(workspace: Workspace) -> list[dict]:
        """Link the frontend page downloading each destination's zip of refused
        files: it fetches a short-lived S3 URL once the user is authenticated."""
        return [
            {
                "label": _destination_label(name),
                "url": f"{settings.LOGIN_REDIRECT_URL}/download-rejected-files/?"
                + urlencode({"workspaceId": workspace.id, "destination": name}),
            }
            for name, metadata in workspace.destination_metadata.items()
            if metadata.get(REJECTED_FILES_S3_KEY)
        ]

    def send_fail_mail(
        self, user, workspace: Workspace, source_token_expired: bool = False
    ):
        title = _(f"Migration ou export l'espace {workspace.title} échoué")
        self.send_migration_mail(
            user,
            workspace,
            "fail",
            {"title": title, "source_token_expired": source_token_expired},
        )

    def send_token_error_mail(self, user, workspace: Workspace, service_label: str):
        """Ask the user to log in again to the service whose token expired,
        then relaunch the migration of the workspace, ready to run again."""
        title = _(
            "Reconnectez-vous à %(service)s pour relancer la migration de "
            "l'espace %(title)s"
        ) % {"service": service_label, "title": workspace.title}
        self.send_migration_mail(
            user,
            workspace,
            "token_error",
            {"title": title, "service_label": service_label},
        )
