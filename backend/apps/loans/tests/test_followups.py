"""Nothing left waiting unseen: payroll told about loans, leaving service, rejections, reminders (made-up people)."""
import datetime
from decimal import Decimal

import pytest
from django.core import mail
from django.core.management import call_command
from django.utils import timezone

from apps.ledger import services as ledger
from apps.ledger.choices import TransactionType
from apps.ledger.models import Transaction
from apps.loans import services
from apps.loans.selectors import left_service_to_settle, payroll_loan_deductions
from apps.members import services as members
from apps.members.models import Member
from apps.notifications.models import Notification
from apps.savings import services as savings
from apps.savings.models import SavingsAccount, SavingsCycle
from apps.savings.statutory import add_months, this_month
from tests.factories import MemberFactory, make_officer

from .helpers import give_savings

pytestmark = pytest.mark.django_db
D = Decimal
DASHBOARD = "/api/v1/admin/dashboard/"


@pytest.fixture
def chairman(db):
    return make_officer("Cooperative Chairman")


def running_loan(super_admin, chairman, product, member, *, started, term_months=3):
    loan = services.bring_forward_loan(super_admin, member=member, product=product, outstanding=D("120000"),
                                       term_months=term_months, balance_date=started)
    entry = Transaction.objects.get(loan=loan)
    if entry.status == "PENDING":
        ledger.approve_entry(chairman, entry)
    loan.refresh_from_db()
    return loan


def test_payroll_is_told_when_loan_deductions_start_and_end(super_admin, chairman, product):
    loan = running_loan(super_admin, chairman, product, MemberFactory(), started=this_month() - datetime.timedelta(days=1))
    first, last = loan.first_due_date.replace(day=1), loan.maturity_date.replace(day=1)
    row = lambda month: next(r for r in payroll_loan_deductions(month) if r["reference"] == loan.reference)  # noqa: E731
    assert row(first)["starts"] and not row(first)["ends"] and row(first)["amount"] > 0
    assert row(last)["ends"] and not row(last)["starts"]
    assert not any(r["reference"] == loan.reference for r in payroll_loan_deductions(add_months(last, 1)))


def test_the_treasurers_dashboard_counts_loans_starting_next_month(as_user, treasurer, super_admin, chairman, product):
    loan = running_loan(super_admin, chairman, product, MemberFactory(), started=this_month() - datetime.timedelta(days=1))
    data = as_user(treasurer).get(DASHBOARD).data
    next_month = add_months(this_month(), 1)
    expected = sum(1 for r in payroll_loan_deductions(next_month) if r["starts"] or r["ends"])
    assert data["approvals"]["loan_deduction_changes"] == expected
    assert loan.reference in {r["reference"] for r in payroll_loan_deductions(loan.first_due_date.replace(day=1))}


def test_leaving_service_takes_a_member_off_payroll_and_tells_the_treasurer(
    as_user, treasurer, secretary, super_admin, chairman, product, django_capture_on_commit_callbacks
):
    member = MemberFactory()
    give_savings(member, "50000")
    loan = running_loan(super_admin, chairman, product, member, started=this_month() - datetime.timedelta(days=1))
    with django_capture_on_commit_callbacks(execute=True):
        members.update_member(secretary, member, employment_status=Member.EmploymentStatus.RETIRED)

    assert not any(r["reference"] == loan.reference for r in payroll_loan_deductions(loan.first_due_date.replace(day=1)))
    [row] = [r for r in left_service_to_settle() if r["membership_number"] == member.membership_number]
    assert row["running_loans"] == 1 and row["savings"] == D("50000.00") and row["employment_status"] == "Retired"
    note = Notification.objects.get(recipient=treasurer, title__contains="has left service")
    assert "1 running loan(s)" in note.body and "₦50,000.00" in note.body
    assert treasurer.email in [m.to[0] for m in mail.outbox]
    assert as_user(treasurer).get(DASHBOARD).data["approvals"]["left_service"] == 1


def test_whoever_recorded_a_rejected_payment_is_told(as_user, treasurer, chairman, django_capture_on_commit_callbacks):
    member = MemberFactory()
    account = give_savings(member, "20000")
    entry = ledger.create_entry(treasurer, member=member, txn_type=TransactionType.SAVINGS_WITHDRAWAL, amount=D("5000"),
                                account=account, description="Withdrawal", require_approval=True)
    with django_capture_on_commit_callbacks(execute=True):
        ledger.reject_entry(chairman, entry, reason="Wrong account")
    note = Notification.objects.get(recipient=treasurer)
    assert entry.reference in note.title and "Wrong account" in note.body
    assert [m.to for m in mail.outbox] == [[treasurer.email]]
    assert as_user(treasurer).get(DASHBOARD).data["approvals"]["rejected"] == 1
    assert "rejected" not in as_user(chairman).get(DASHBOARD).data["approvals"]


def test_christmas_savings_after_october_is_on_the_dashboard_until_paid_out(as_user, treasurer, open_cycle):
    SavingsCycle.objects.filter(pk=open_cycle.pk).update(end_date=timezone.localdate() - datetime.timedelta(days=1))
    queue = lambda: as_user(treasurer).get(DASHBOARD).data["approvals"]  # noqa: E731
    assert queue()["cycles_to_close"] == 1
    savings.close_cycle(treasurer, open_cycle)
    assert queue()["cycles_to_close"] == 0 and queue()["cycles_to_pay"] == 1


def test_an_uploaded_batch_not_yet_submitted_is_on_the_dashboard(as_user, treasurer, open_cycle):
    member = MemberFactory()
    account, _ = SavingsAccount.objects.get_or_create(member=member, product=open_cycle.product, cycle=open_cycle)
    Transaction.objects.create(member=member, txn_type="SAVINGS_OPENING_BALANCE", entry_side="CREDIT", amount=D("10000"),
                               savings_account=account, status="POSTED", posted_at=timezone.now())
    SavingsCycle.objects.filter(pk=open_cycle.pk).update(end_date=timezone.localdate() - datetime.timedelta(days=1))
    savings.close_cycle(treasurer, open_cycle)
    savings.prepare_cycle_payout(treasurer, open_cycle)
    approvals = as_user(treasurer).get(DASHBOARD).data["approvals"]
    assert approvals["batches_to_submit"] == 1 and approvals["cycles_to_pay"] == 0


def test_the_borrower_is_told_when_the_loan_is_repaid(super_admin, chairman, accountant, product):
    member = MemberFactory()
    loan = running_loan(super_admin, chairman, product, member, started=this_month() - datetime.timedelta(days=1))
    repayment = services.record_repayment(accountant, loan, amount=services.repayable(loan), value_date=timezone.localdate(),
                                          description="Paid off")
    entry = repayment if isinstance(repayment, Transaction) else Transaction.objects.filter(loan=loan, txn_type="LOAN_REPAYMENT").get()
    if entry.status == "PENDING":
        ledger.approve_entry(chairman, entry)
    loan.refresh_from_db()
    assert loan.status == "COMPLETED"
    assert Notification.objects.filter(recipient=member.user, title=f"Loan {loan.reference} fully repaid").exists()


def test_overdue_borrowers_are_reminded_at_most_weekly(super_admin, chairman, product):
    member = MemberFactory()
    started = this_month() - datetime.timedelta(days=200)
    loan = running_loan(super_admin, chairman, product, member, started=started, term_months=12)
    call_command("send_overdue_reminders")
    call_command("send_overdue_reminders")
    reminders = Notification.objects.filter(recipient=member.user, title=f"Repayment overdue on loan {loan.reference}")
    assert reminders.count() == 1
