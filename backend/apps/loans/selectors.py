from datetime import timedelta
from decimal import Decimal

from django.db.models import Q, Sum
from django.utils import timezone

from apps.configuration.models import CooperativeSettings
from apps.ledger.choices import TransactionStatus
from apps.ledger.selectors import ZERO, net_by

from .models import Loan, LoanApplication, LoanGuarantor, RepaymentAllocation


def member_loan_position(member):
    """Outstanding = debits (disbursement, interest, penalties) - credits (repayments)."""
    nets = net_by("loan", member=member)
    loans = Loan.objects.filter(member=member).exclude(status=Loan.Status.CANCELLED).select_related("product")
    entries = [
        {
            "id": str(loan.pk),
            "reference": loan.reference,
            "product": loan.product.name,
            "principal": loan.principal,
            "total_interest": loan.total_interest,
            "outstanding": -nets.get(loan.pk, ZERO),
            "status": loan.status,
            "disbursed_on": loan.disbursed_on,
            "maturity_date": loan.maturity_date,
        }
        for loan in loans.order_by("-disbursed_on")
    ]
    active = [e for e in entries if e["status"] in Loan.RUNNING_STATUSES]
    open_applications = LoanApplication.objects.filter(
        member=member, status__in=LoanApplication.OPEN_STATUSES
    ).count()
    return {
        "active_count": len(active),
        "active_principal": sum((e["principal"] for e in active), ZERO),
        "outstanding": sum((e["outstanding"] for e in active), ZERO),
        "open_applications": open_applications,
        "loans": entries,
    }


def _paid_map(loan_ids):
    rows = (
        RepaymentAllocation.objects.filter(
            installment__loan_id__in=loan_ids, repayment__transaction__status=TransactionStatus.POSTED
        )
        .values("installment")
        .annotate(principal=Sum("principal_amount"), interest=Sum("interest_amount"))
    )
    return {r["installment"]: (r["principal"], r["interest"]) for r in rows}


def _instalment_rows(loan, paid, today, grace):
    rows = []
    for inst in loan.installments.all():
        principal_paid, interest_paid = paid.get(inst.pk, (ZERO, ZERO))
        due = inst.principal_due + inst.interest_due
        settled = principal_paid + interest_paid
        remaining = due - settled
        if remaining <= 0:
            status = "PAID"
        elif inst.due_date + timedelta(days=grace) < today:
            status = "OVERDUE"
        elif inst.due_date <= today:
            status = "DUE"
        else:
            status = "PARTIAL" if settled > 0 else "UPCOMING"
        rows.append(
            {
                "number": inst.number,
                "due_date": inst.due_date,
                "principal_due": inst.principal_due,
                "interest_due": inst.interest_due,
                "total_due": due,
                "paid": settled,
                "remaining": remaining,
                "status": status,
            }
        )
    return rows


def loan_schedule(loan, today=None):
    today = today or timezone.localdate()
    grace = CooperativeSettings.load().loan_overdue_grace_days
    return _instalment_rows(loan, _paid_map([loan.pk]), today, grace)


def arrears_from_rows(rows, today):
    overdue = [r for r in rows if r["status"] == "OVERDUE"]
    oldest = overdue[0]["due_date"] if overdue else None
    return {
        "amount": sum((r["remaining"] for r in overdue), ZERO),
        "instalments": len(overdue),
        "oldest_due_date": oldest,
        "days_overdue": (today - oldest).days if oldest else 0,
    }


def loan_arrears(loan, today=None):
    today = today or timezone.localdate()
    return arrears_from_rows(loan_schedule(loan, today), today)


def next_instalment(rows):
    return next((r for r in rows if r["remaining"] > 0), None)


def overdue_loans(today=None):
    """Running loans with at least one overdue instalment, worst first."""
    today = today or timezone.localdate()
    grace = CooperativeSettings.load().loan_overdue_grace_days
    loans = list(
        Loan.objects.filter(status__in=Loan.RUNNING_STATUSES, first_due_date__lt=today - timedelta(days=grace))
        .select_related("member", "product")
        .prefetch_related("installments")
    )
    paid = _paid_map([l.pk for l in loans])
    outstanding = {}
    for loan_id, net in net_by("loan", loan__in=loans).items():
        outstanding[loan_id] = -net
    result = []
    for loan in loans:
        arrears = arrears_from_rows(_instalment_rows(loan, paid, today, grace), today)
        if arrears["amount"] > 0:
            result.append({"loan": loan, "arrears": arrears, "outstanding": outstanding.get(loan.pk, ZERO)})
    result.sort(key=lambda r: (-r["arrears"]["days_overdue"], -r["arrears"]["amount"]))
    return result


def running_guarantees(member):
    """Accepted guarantees by `member` on loans that are still running (they stay liable until repaid)."""
    return (
        LoanGuarantor.objects.filter(
            guarantor=member,
            status=LoanGuarantor.Status.ACCEPTED,
            application__loans__status__in=Loan.RUNNING_STATUSES,
        )
        .select_related("application__member")
        .distinct()
    )


def guarantor_problem(member):
    """Why `member` cannot stand (or keep standing) as a guarantor right now, or None."""
    from apps.closures.models import AccountClosureRequest
    from apps.members.models import MemberStatus

    if not member.is_full_member:
        return f"{member.full_name} is a Christmas saver, not a member."
    if member.status != MemberStatus.ACTIVE:
        return f"{member.full_name} is not an active member."
    if member.employment_status != member.EmploymentStatus.ACTIVE:
        return f"{member.full_name} has left service ({member.get_employment_status_display().lower()}), so nothing can be deducted from their pay."
    if AccountClosureRequest.objects.filter(member=member, status__in=AccountClosureRequest.OPEN_STATUSES).exists():
        return f"{member.full_name} has asked to close their account."
    return None


def guarantee_exposure(member, exclude=None):
    """
    What `member` already stands behind: their accepted shares on applications
    still in progress and on loans that are still running.
    """
    accepted = LoanGuarantor.objects.filter(guarantor=member, status=LoanGuarantor.Status.ACCEPTED).filter(
        Q(application__status__in=[LoanApplication.Status.SUBMITTED, LoanApplication.Status.UNDER_REVIEW,
                                   LoanApplication.Status.APPROVED])
        | Q(application__loans__status__in=Loan.RUNNING_STATUSES)
    )
    if exclude is not None:
        accepted = accepted.exclude(pk=exclude.pk)
    return sum((amount for _, amount in set(accepted.values_list("pk", "amount_guaranteed"))), ZERO)


def guarantee_limit(member):
    """The most `member` may guarantee in total (BR-31), or None when there is no limit."""
    from .eligibility import eligible_savings

    multiple = CooperativeSettings.load().guarantor_savings_multiple
    if multiple is None:
        return None
    return (eligible_savings(member) * multiple).quantize(Decimal("0.01"))


def guarantee_room(member, exclude=None):
    """How much more `member` may guarantee, or None when there is no limit."""
    limit = guarantee_limit(member)
    return None if limit is None else limit - guarantee_exposure(member, exclude=exclude)


def payroll_loan_deductions(period):
    """
    What payroll should deduct for running loans in the month starting `period`:
    each loan's instalments due that month. A loan whose first instalment falls in
    the month is new to payroll; one whose last instalment falls in it ends, so
    payroll must stop deducting it afterwards. Members who have left service are
    not deducted through payroll and are left out.
    """
    from apps.members.models import Member

    end = period.replace(year=period.year + (period.month == 12), month=period.month % 12 + 1)
    loans = (
        Loan.objects.filter(status__in=Loan.RUNNING_STATUSES, installments__due_date__gte=period, installments__due_date__lt=end,
                            member__employment_status=Member.EmploymentStatus.ACTIVE)
        .distinct().select_related("member", "member__department", "product").order_by("member__membership_number", "reference")
    )
    rows = []
    for loan in loans:
        due = [i for i in loan.installments.all() if period <= i.due_date < end]
        rows.append({
            "loan_id": str(loan.pk),
            "reference": loan.reference,
            "member_id": str(loan.member_id),
            "membership_number": loan.member.membership_number,
            "staff_number": loan.member.staff_number or "",
            "ippis_number": loan.member.ippis_number or "",
            "name": loan.member.full_name,
            "product": loan.product.name,
            "amount": sum((i.principal_due + i.interest_due for i in due), ZERO),
            "starts": period <= loan.first_due_date < end,
            "ends": period <= loan.maturity_date < end,
        })
    return rows


def left_service_to_settle():
    """
    Members who have retired, resigned, transferred or died but are still members,
    with what remains to settle: running loans, savings to pay out, loans they guarantee.
    """
    from apps.ledger.services import posted_balance
    from apps.members.models import Member, MemberStatus
    from apps.savings.models import SavingsAccount

    members = (
        Member.objects.exclude(employment_status=Member.EmploymentStatus.ACTIVE)
        .exclude(status__in=[MemberStatus.CLOSED])
        .select_related("department").order_by("membership_number")
    )
    result = []
    for member in members:
        loans = list(Loan.objects.filter(member=member, status__in=Loan.RUNNING_STATUSES))
        savings = sum((posted_balance(a) for a in SavingsAccount.objects.filter(member=member, status=SavingsAccount.Status.ACTIVE)), ZERO)
        guarantees = running_guarantees(member).count()
        if loans or savings > 0 or guarantees:
            result.append({
                "member_id": str(member.pk),
                "membership_number": member.membership_number,
                "name": member.full_name,
                "employment_status": member.get_employment_status_display(),
                "running_loans": len(loans),
                "savings": savings,
                "guarantees": guarantees,
            })
    return result
