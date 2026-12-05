"""
Remind members whose loan repayments are overdue (after the grace period), at most
once a week per loan. Run nightly; the office installation does it after the backup.

    python manage.py send_overdue_reminders
"""
from datetime import timedelta

from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone

from apps.loans.selectors import overdue_loans
from apps.notifications import services as notifications
from apps.notifications.models import Notification

REMIND_EVERY = timedelta(days=7)


class Command(BaseCommand):
    help = "Remind members of overdue loan repayments (at most weekly per loan)."

    def handle(self, *args, **options):
        since = timezone.now() - REMIND_EVERY
        sent = 0
        for row in overdue_loans():
            loan, arrears = row["loan"], row["arrears"]
            title = f"Repayment overdue on loan {loan.reference}"
            if Notification.objects.filter(recipient=loan.member.user_id, title=title, created_at__gte=since).exists():
                continue
            with transaction.atomic():
                notifications.notify_member(
                    loan.member, category=notifications.Category.LOAN, title=title,
                    body=(f"{notifications.naira(arrears['amount'])} of your {loan.product.name} repayments is overdue "
                          f"by {arrears['days_overdue']} day(s). Please pay it, or speak to the Treasurer if your deduction "
                          "was missed."),
                    link=notifications.link("loan", id=loan.pk), email=True,
                )
            sent += 1
        self.stdout.write(f"{sent} reminder(s) sent.")
