import pytest
from rest_framework.test import APIClient

from tests.factories import DEFAULT_PASSWORD, MemberFactory, UserFactory, make_officer


@pytest.fixture(autouse=True)
def _no_guarantee_limit(request, db):
    """
    EMDI runs without a guarantee limit (BR-31) or a society-wide borrowing limit
    (BR-32); both are optional settings. Tests that cover them are marked
    @pytest.mark.guarantee_limit (2x) or @pytest.mark.borrowing_limit (3x).
    EMDI also has hand-recorded contributions and repayments approved by a second
    official; tests marked @pytest.mark.hand_payment_approval cover that, the rest
    use the default maker-checker types.
    """
    from apps.configuration.models import CooperativeSettings, default_maker_checker_types

    CooperativeSettings.load()
    hand = ["SAVINGS_CONTRIBUTION", "LOAN_REPAYMENT"] if request.node.get_closest_marker("hand_payment_approval") else []
    CooperativeSettings.objects.update(
        guarantor_savings_multiple=2 if request.node.get_closest_marker("guarantee_limit") else None,
        loan_savings_multiple=3 if request.node.get_closest_marker("borrowing_limit") else None,
        maker_checker_types=[*default_maker_checker_types(), *hand],
    )


@pytest.fixture
def api():
    return APIClient()


@pytest.fixture
def password():
    return DEFAULT_PASSWORD


@pytest.fixture
def member(db):
    return MemberFactory()


@pytest.fixture
def super_admin(db):
    return make_officer("Super Administrator", email="admin@example.com")


@pytest.fixture
def officer_factory(db):
    return make_officer


@pytest.fixture
def user_factory(db):
    return UserFactory


@pytest.fixture
def member_factory(db):
    return MemberFactory


def auth(client, user):
    """Authenticate an APIClient with a real access token for `user`."""
    from apps.accounts.tokens import issue_tokens

    access, _, _ = issue_tokens(user)
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {access}")
    return client


@pytest.fixture
def as_user(api):
    return lambda user: auth(api, user)


# ---------------------------------------------------------------------------
# Officers by role, and savings set-up shared by savings and ledger tests
# ---------------------------------------------------------------------------

@pytest.fixture
def treasurer(db):
    return make_officer("Treasurer")


@pytest.fixture
def accountant(db):
    return make_officer("Accountant")


@pytest.fixture
def secretary(db):
    return make_officer("Cooperative Secretary")


@pytest.fixture
def this_year():
    from django.utils import timezone

    return timezone.localdate().year


@pytest.fixture
def christmas(db):
    from apps.savings.models import SavingsProduct

    return SavingsProduct.objects.get(code="CHRISTMAS")


@pytest.fixture
def regular(db):
    from apps.savings.models import SavingsProduct

    return SavingsProduct.objects.get(code="REGULAR")


@pytest.fixture
def open_cycle(db, christmas, this_year, super_admin):
    """Christmas Savings for the current year, opened (accounts for active members)."""
    from apps.savings import services

    cycle = services.create_cycle(super_admin, product=christmas, year=this_year, expected_monthly_contribution=5000)
    services.open_cycle(super_admin, cycle)
    cycle.refresh_from_db()
    return cycle
