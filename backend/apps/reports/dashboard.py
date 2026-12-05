"""
The officer dashboard. Each section appears only if the officer may see that
module, so a Secretary's dashboard shows members and closures but no balances.
"""
from datetime import date, timedelta

from django.db.models import Count, Q, Sum
from django.db.models.functions import TruncMonth
from django.utils import timezone

from apps.accounts.perms import P
from apps.closures.models import AccountClosureRequest
from apps.dividends.models import DividendCalculationRun, DividendCycle, MemberDividend
from apps.ledger.choices import BatchStatus, TransactionStatus, TransactionType
from apps.ledger.models import Transaction, TransactionBatch
from apps.ledger.selectors import SIGNED_AMOUNT, ZERO
from apps.ledger.serializers import TransactionSerializer
from apps.loans.models import Loan, LoanApplication
from apps.loans.selectors import overdue_loans
from apps.members.models import Member, MemberStatus
from apps.notifications.selectors import visible_announcements
from apps.savings.models import MonthlyContributionChange, ProductKind, SavingsCycle
from apps.savings.statutory import add_months, month_summary, this_month

T = TransactionType
TREND_SERIES = {
    "savings_contributions": ([T.SAVINGS_CONTRIBUTION], P.VIEW_SAVINGS),
    "loan_disbursements": ([T.LOAN_DISBURSEMENT], P.VIEW_LOANS),
    "loan_repayments": ([T.LOAN_REPAYMENT], P.VIEW_LOANS),
    "investment_contributions": ([T.INVESTMENT_CONTRIBUTION], P.VIEW_INVESTMENTS),
}


def _posted():
    return Transaction.objects.posted()


def _net(queryset):
    return queryset.aggregate(total=Sum(SIGNED_AMOUNT))["total"] or ZERO


def _months(count=12):
    today = timezone.localdate()
    months = []
    year, month = today.year, today.month
    for _ in range(count):
        months.append(date(year, month, 1))
        month -= 1
        if month == 0:
            year, month = year - 1, 12
    return list(reversed(months))


def officer_dashboard(user):
    can = user.has_perm
    data = {
        "generated_at": timezone.now(),
        "announcements": [
            {"id": str(a.pk), "title": a.title, "body": a.body, "is_important": a.is_important, "publish_at": a.publish_at}
            for a in visible_announcements(for_officers=True)[:5]
        ],
    }
    today = timezone.localdate()

    if can(P.VIEW_MEMBER):
        counts = Member.objects.filter(membership_type=Member.Type.MEMBER).aggregate(
            total=Count("id"), active=Count("id", filter=Q(status=MemberStatus.ACTIVE))
        )
        counts["christmas_savers"] = Member.objects.filter(
            membership_type=Member.Type.CHRISTMAS_SAVER, status=MemberStatus.ACTIVE
        ).count()
        data["members"] = counts

    if can(P.VIEW_SAVINGS):
        savings = _posted().filter(savings_account__isnull=False)
        data["savings"] = {
            "total": _net(savings),
            "christmas": _net(savings.filter(savings_account__product__kind=ProductKind.CYCLE, savings_account__cycle__year=today.year)),
            "other": _net(savings.filter(savings_account__product__kind=ProductKind.REGULAR)),
            "christmas_year": today.year,
        }
        monthly = month_summary()
        behind = monthly.pop("behind")
        top = [
            {"account_id": str(a.pk), "member": a.member.full_name, "membership_number": a.member.membership_number,
             "arrears": p["arrears"], "months_behind": p["months_behind"]}
            for a, p in behind[:5]
        ]
        data["savings"]["monthly_contributions"] = monthly
        data["savings"]["contribution_arrears"] = {"members": monthly["arrears_members"], "amount": monthly["arrears_amount"], "top": top}

    if can(P.VIEW_LOANS):
        running = Loan.objects.filter(status__in=Loan.RUNNING_STATUSES)
        overdue = overdue_loans()
        data["loans"] = {
            "running_count": running.count(),
            "running_principal": running.aggregate(total=Sum("principal"))["total"] or ZERO,
            "outstanding": -_net(_posted().filter(loan__status__in=Loan.RUNNING_STATUSES)),
            "overdue_count": len(overdue),
            "overdue_amount": sum((o["arrears"]["amount"] for o in overdue), ZERO),
            "overdue_members": [
                {"loan_id": str(o["loan"].pk), "reference": o["loan"].reference, "member": o["loan"].member.full_name,
                 "membership_number": o["loan"].member.membership_number, "arrears": o["arrears"]["amount"],
                 "days_overdue": o["arrears"]["days_overdue"]}
                for o in overdue[:5]
            ],
            "recent_applications": [
                {"id": str(a.pk), "reference": a.reference, "member": a.member.full_name, "product": a.product.name,
                 "amount_requested": a.amount_requested, "status": a.status, "status_label": a.get_status_display(),
                 "submitted_at": a.submitted_at}
                for a in LoanApplication.objects.exclude(status=LoanApplication.Status.DRAFT)
                .select_related("member", "product").order_by("-submitted_at")[:5]
            ],
        }

    if can(P.VIEW_INVESTMENTS):
        data["investments"] = {"total": _net(_posted().filter(investment_account__isnull=False))}

    if can(P.VIEW_DIVIDENDS):
        liability = MemberDividend.objects.filter(
            status=MemberDividend.Status.APPROVED, run__status=DividendCalculationRun.Status.APPROVED
        ).aggregate(total=Sum("net_amount"))["total"] or ZERO
        latest = DividendCycle.objects.exclude(status=DividendCycle.Status.CANCELLED).order_by("-financial_year").first()
        data["dividends"] = {
            "liability": liability,
            "latest_cycle": (
                {"id": str(latest.pk), "financial_year": latest.financial_year, "rate": latest.rate,
                 "status": latest.status, "status_label": latest.get_status_display()}
                if latest else None
            ),
        }

    if can(P.VIEW_ALL_TRANSACTIONS):
        data["transactions"] = {
            "posted_count": _posted().count(),
            "recent": TransactionSerializer(
                Transaction.objects.exclude(status=TransactionStatus.REJECTED)
                .select_related("savings_account__product", "savings_account__cycle", "loan", "investment_account__product", "member")
                .order_by("-created_at")[:8],
                many=True,
            ).data,
        }

    approvals = {}
    if can(P.APPROVE_TRANSACTION):
        approvals["entries"] = Transaction.objects.pending().filter(batch__isnull=True).count()
    if can(P.APPROVE_BATCH):
        approvals["batches"] = TransactionBatch.objects.filter(status=BatchStatus.SUBMITTED).count()
    if can(P.REVIEW_LOAN_APPLICATION):
        approvals["applications_to_review"] = LoanApplication.objects.filter(status=LoanApplication.Status.SUBMITTED).count()
    if can(P.APPROVE_LOAN_APPLICATION):
        approvals["applications_to_decide"] = LoanApplication.objects.filter(status=LoanApplication.Status.UNDER_REVIEW).count()
    if can(P.DISBURSE_LOAN):
        approvals["loans_to_disburse"] = LoanApplication.objects.filter(status=LoanApplication.Status.APPROVED).count()
    if can(P.POST_SAVINGS_CONTRIBUTION):
        # New monthly amounts the payroll office must be told about before next month's deduction.
        upcoming = add_months(this_month(), 1)
        approvals["contribution_changes"] = MonthlyContributionChange.objects.filter(
            effective_from=upcoming, account__product__kind=ProductKind.REGULAR, account__product__is_mandatory=True
        ).count()
        data["contribution_changes_period"] = upcoming.strftime("%Y-%m")
        # Loans payroll must start deducting, or stop after, next month.
        from apps.loans.selectors import payroll_loan_deductions

        approvals["loan_deduction_changes"] = sum(1 for r in payroll_loan_deductions(upcoming) if r["starts"] or r["ends"])
    if can(P.POST_SAVINGS_WITHDRAWAL):
        from apps.loans.selectors import left_service_to_settle

        approvals["left_service"] = len(left_service_to_settle())
    if can(P.MANAGE_BATCHES):
        # Uploaded and checked, but never sent for approval: nothing posts until it is.
        approvals["batches_to_submit"] = TransactionBatch.objects.filter(status=BatchStatus.VALIDATED, created_by=user).count()
    if can(P.APPROVE_DIVIDENDS):
        approvals["dividends_to_approve"] = DividendCycle.objects.filter(status=DividendCycle.Status.CALCULATED).count()
        approvals["dividends_to_publish"] = DividendCycle.objects.filter(status=DividendCycle.Status.APPROVED).count()
    if can(P.PAY_DIVIDENDS):
        approvals["dividends_to_pay"] = DividendCycle.objects.filter(status=DividendCycle.Status.PUBLISHED).count()
    if can(P.MANAGE_SAVINGS_CYCLES):
        # Christmas deductions are refused when no cycle is open for them: set next year's up before January.
        from apps.savings.models import SavingsProduct

        today = timezone.localdate()
        missing = 0
        for product in SavingsProduct.objects.filter(kind=ProductKind.CYCLE, is_active=True):
            cycles = SavingsCycle.objects.filter(product=product)
            if today.month >= 11 and not cycles.filter(year=today.year + 1).exists():
                missing += 1
            elif today.month <= 10 and not cycles.filter(year=today.year, status=SavingsCycle.Status.OPEN).exists():
                missing += 1
        approvals["cycles_to_set_up"] = missing
    if can(P.CHANGE_MEMBER_STATUS):
        # Registered from a paper form as Pending: they wait for someone to activate them.
        approvals["members_to_activate"] = Member.objects.filter(status=MemberStatus.PENDING, applied_online=False).count()
    if can(P.CHANGE_MEMBER):
        # Active members with an email who never set a password (their link may have expired).
        approvals["no_login_yet"] = (
            Member.objects.filter(status=MemberStatus.ACTIVE, user__last_login__isnull=True, user__password__startswith="!")
            .exclude(user__email__endswith="@no-email.invalid").count()
        )
    if can(P.CLOSE_SAVINGS_CYCLE):
        approvals["cycles_to_close"] = SavingsCycle.objects.filter(
            status=SavingsCycle.Status.OPEN, end_date__lt=timezone.localdate()).count()
    if can(P.MANAGE_BATCHES) and can(P.POST_SAVINGS_WITHDRAWAL):
        from apps.savings.services import open_payout_batch

        approvals["cycles_to_pay"] = sum(
            1 for c in SavingsCycle.objects.filter(status=SavingsCycle.Status.CLOSED) if not open_payout_batch(c))
    # What a second official sent back in the last two weeks.
    since = timezone.now() - timedelta(days=14)
    sent_back = (
        Transaction.objects.filter(created_by=user, status=TransactionStatus.REJECTED, batch__isnull=True,
                                   approved_at__gte=since).exclude(approved_by=user).count()
        + TransactionBatch.objects.filter(created_by=user, status=BatchStatus.REJECTED, updated_at__gte=since,
                                          transactions__approved_by__isnull=False).distinct().count()
    )
    if sent_back:
        approvals["rejected"] = sent_back
    online = Member.objects.filter(status=MemberStatus.PENDING, applied_online=True)
    if can(P.CHANGE_MEMBER):
        approvals["applications_to_recommend"] = online.filter(recommendation="").count()
    if can(P.CHANGE_MEMBER_STATUS):
        approvals["applications_to_approve"] = online.filter(recommendation="RECOMMENDED").exclude(recommended_by=user).count()
    if can(P.VIEW_CLOSURE_REQUESTS):
        approvals["closure_requests"] = AccountClosureRequest.objects.filter(status__in=AccountClosureRequest.OPEN_STATUSES).count()
    data["approvals"] = approvals

    series = {name: types for name, (types, perm) in TREND_SERIES.items() if can(perm)}
    if series:
        months = _months()
        rows = (
            _posted()
            .filter(value_date__gte=months[0], txn_type__in=[t for types in series.values() for t in types])
            .annotate(month=TruncMonth("value_date"))
            .values("month", "txn_type")
            .annotate(total=Sum("amount"))
        )
        totals = {(r["month"], r["txn_type"]): r["total"] for r in rows}
        data["trends"] = [
            {"month": m.strftime("%Y-%m"), **{name: sum((totals.get((m, t), ZERO) for t in types), ZERO) for name, types in series.items()}}
            for m in months
        ]
    return data
