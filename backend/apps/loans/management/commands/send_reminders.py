"""
Nightly reminders, each at most once a week:
  - members whose loan repayments are overdue (after the grace period);
  - members who have not answered a guarantee request after three days, since
    the loan cannot be approved until they do.
The office installation runs it after the backup.

    python manage.py send_reminders
"""
from datetime import timedelta

from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone

from apps.loans.models import LoanApplication, LoanGuarantor
from apps.loans.selectors import overdue_loans
from apps.notifications import services as notifications
from apps.notifications.models import Notification

REMIND_EVERY = timedelta(days=7)
GUARANTEE_WAIT = timedelta(days=3)


def _reminded(member, title, since):
    return Notification.objects.filter(recipient=member.user_id, title=title, created_at__gte=since).exists()


class Command(BaseCommand):
    help = "Remind members of overdue repayments and unanswered guarantee requests (at most weekly each)."

    def handle(self, *args, **options):
        now = timezone.now()
        since = now - REMIND_EVERY
        overdue = guarantees = 0

        for row in overdue_loans():
            loan, arrears = row["loan"], row["arrears"]
            title = f"Repayment overdue on loan {loan.reference}"
            if _reminded(loan.member, title, since):
                continue
            with transaction.atomic():
                notifications.notify_member(
                    loan.member, category=notifications.Category.LOAN, title=title,
                    body=(f"{notifications.naira(arrears['amount'])} of your {loan.product.name} repayments is overdue "
                          f"by {arrears['days_overdue']} day(s). Please pay it, or speak to the Treasurer if your deduction "
                          "was missed."),
                    link=notifications.link("loan", id=loan.pk), email=True,
                )
            overdue += 1

        waiting = (
            LoanGuarantor.objects.filter(status=LoanGuarantor.Status.PENDING, created_at__lte=now - GUARANTEE_WAIT,
                                         application__status=LoanApplication.Status.SUBMITTED)
            .select_related("guarantor", "application__member")
        )
        for request in waiting:
            applicant = request.application.member
            title = f"Please answer {applicant.full_name}'s guarantee request"
            if _reminded(request.guarantor, title, since):
                continue
            with transaction.atomic():
                notifications.notify_member(
                    request.guarantor, category=notifications.Category.LOAN, title=title,
                    body=(f"{applicant.full_name} asked you to guarantee {notifications.naira(request.amount_guaranteed)} "
                          f"of loan application {request.application.reference}. Their loan cannot be approved until you "
                          "accept or decline."),
                    link=notifications.link("guarantees"), email=True,
                )
            guarantees += 1

        self.stdout.write(f"{overdue} overdue reminder(s), {guarantees} guarantee reminder(s) sent.")
