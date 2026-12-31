from django.core.management.base import BaseCommand
from candidates.tasks import send_pending_approval_3day_reminders


class Command(BaseCommand):
    help = (
        "Send consolidated reminder emails (with tracker format and CV attachments) to "
        "hiring managers / job creators for candidate applications pending approval for 3+ days."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--days',
            type=int,
            default=3,
            help='Number of days after upload before sending a reminder (default: 3).',
        )
        parser.add_argument(
            '--dry-run',
            action='store_true',
            help='Check how many pending applications qualify without sending emails.',
        )

    def handle(self, *args, **options):
        days = options['days']
        dry_run = options['dry_run']

        if days < 0:
            self.stderr.write(self.style.ERROR("--days must be a non-negative integer."))
            return

        result = send_pending_approval_3day_reminders(days=days, dry_run=dry_run)

        if dry_run:
            self.stdout.write(
                self.style.WARNING(
                    f"[DRY RUN] Found {result['pending_found']} pending application(s) older than {days} day(s)."
                )
            )
            return

        self.stdout.write(
            self.style.SUCCESS(
                f"Done: found {result['pending_found']} pending application(s), "
                f"sent {result['sent_emails']} consolidated reminder email(s) "
                f"covering {result['notified_applications']} application(s)."
            )
        )
        for err in result.get('errors', []):
            self.stderr.write(self.style.WARNING(f"Warning/Error: {err}"))
