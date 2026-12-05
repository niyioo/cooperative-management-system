"""Safeguards: second approval for hand payments, approvals capped at the request, and members kept informed."""
import datetime
from decimal import Decimal

import pytest
from django.core import mail
from django.core.management import call_command
from django.utils import timezone

from apps.common.exceptions import DomainError
from apps.ledger import services as ledger
from apps.ledger.models import Transaction
from apps.loans import services
from apps.loans.models import LoanGuarantor
from apps.members import services as members
from apps.members.models import Member, MemberStatus
from apps.notifications.models import Notification
from apps.savings import services as savings
from apps.savings.models import SavingsAccount
from tests.factories import MemberFactory, add_guarantors

from .test_disbursement_repayment import active_loan

pytestmark = pytest.mark.django_db
D = Decimal
DASHBOARD = "/api/v1/admin/dashboard/"


@pytest.mark.hand_payment_approval
def test_hand_payments_wait_for_a_second_official(accountant, treasurer, chairman, approved, borrower):
    account = SavingsAccount.objects.get(member=borrower, product__code="REGULAR")
    before = ledger.posted_balance(account)
    entry = savings.post_contribution(accountant, account=account, amount=D("5000"), period=timezone.localdate().replace(day=1))
    assert entry.status == "PENDING" and ledger.posted_balance(account) == before
    ledger.approve_entry(treasurer, entry)
    assert ledger.posted_balance(account) == before + D("5000")

    loan = active_loan(approved, treasurer, chairman)
    owed = services.outstanding(loan)
    services.record_repayment(accountant, loan, amount=D("10000"), value_date=timezone.localdate(), description="By hand")
    assert Transaction.objects.get(loan=loan, txn_type="LOAN_REPAYMENT").status == "PENDING"
    assert services.outstanding(loan) == owed  # nothing counts until approved


def test_an_official_can_lower_but_not_raise_what_was_asked(loan_officer, chairman, borrower, product):
    application = services.create_application(loan_officer, member=borrower, product=product, amount_requested=D("100000"),
                                              term_months=10, purpose="Rent")
    add_guarantors(loan_officer, application)
    services.submit_application(loan_officer, application)
    for g in application.guarantors.all():
        services.respond_to_guarantee(g.guarantor.user, g, accept=True)
    services.start_review(loan_officer, application)
    with pytest.raises(DomainError) as more:
        services.approve_application(chairman, application, approved_amount=D("150000"))
    assert more.value.code == "more_than_requested"
    with pytest.raises(DomainError) as longer:
        services.approve_application(chairman, application, approved_term_months=12)
    assert longer.value.code == "longer_than_requested"
    assert services.approve_application(chairman, application, approved_amount=D("80000"), approved_term_months=8).status == "APPROVED"


def test_members_who_left_service_cannot_guarantee(borrower):
    retired = MemberFactory(employment_status=Member.EmploymentStatus.RETIRED)
    with pytest.raises(DomainError) as error:
        services.find_guarantor(borrower, retired.membership_number)
    assert error.value.code == "guarantor_not_active"


def test_the_member_is_told_when_an_officer_changes_bank_details_or_email(secretary, django_capture_on_commit_callbacks):
    member = MemberFactory(user__email="tolu.ade@example.com")
    with django_capture_on_commit_callbacks(execute=True):
        members.update_member(secretary, member, bank_account_number="0099887766", email="tolu.new@example.com")
    note = Notification.objects.get(recipient=member.user, title="Your account details were changed")
    assert "bank account number" in note.body and "email address" in note.body
    sent_to = sorted(address for m in mail.outbox for address in m.to)
    assert sent_to == ["tolu.ade@example.com", "tolu.new@example.com"]


def test_guarantors_are_told_when_a_loan_defaults(super_admin, treasurer, chairman, approved):
    loan = active_loan(approved, treasurer, chairman, disbursed_on=timezone.localdate() - datetime.timedelta(days=200))
    services.mark_default(super_admin, loan, reason="Six months unpaid")
    guarantors = [g.guarantor for g in LoanGuarantor.objects.filter(application=loan.application)]
    assert guarantors
    for guarantor in guarantors:
        assert Notification.objects.filter(recipient=guarantor.user, title__contains="is in default").exists()


def test_unanswered_guarantee_requests_are_chased_weekly(loan_officer, borrower, product):
    application = services.create_application(loan_officer, member=borrower, product=product, amount_requested=D("60000"),
                                              term_months=6, purpose="Rent")
    [friend] = add_guarantors(loan_officer, application)
    services.submit_application(loan_officer, application)
    LoanGuarantor.objects.filter(application=application).update(created_at=timezone.now() - datetime.timedelta(days=4))
    call_command("send_reminders")
    call_command("send_reminders")
    title = f"Please answer {borrower.full_name}'s guarantee request"
    assert Notification.objects.filter(recipient=friend.user, title=title).count() == 1


def test_dashboard_lists_members_to_activate_and_without_a_login(as_user, super_admin, secretary):
    MemberFactory(status=MemberStatus.PENDING)
    never = MemberFactory(user__email="never.signed@example.com")
    never.user.set_unusable_password()
    never.user.save()
    approvals = as_user(super_admin).get(DASHBOARD).data["approvals"]
    assert approvals["members_to_activate"] >= 1
    assert as_user(secretary).get(DASHBOARD).data["approvals"]["no_login_yet"] >= 1


def test_dashboard_asks_for_next_years_christmas_savings(as_user, treasurer, christmas, monkeypatch):
    monkeypatch.setattr("django.utils.timezone.localdate", lambda: datetime.date(2026, 11, 20))
    assert as_user(treasurer).get(DASHBOARD).data["approvals"]["cycles_to_set_up"] == 1
