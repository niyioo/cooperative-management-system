"""
Contributions and loan repayments recorded one at a time by hand need a second
official's approval, like withdrawals and payouts: one officer cannot record money
that was never paid. Spreadsheet batches were already approved as a whole.
Applies to the society's existing settings; it can be changed under Settings.
"""
from django.db import migrations

HAND_PAYMENTS = ["SAVINGS_CONTRIBUTION", "LOAN_REPAYMENT"]


def apply(apps, schema_editor):
    for coop in apps.get_model("configuration", "CooperativeSettings").objects.all():
        coop.maker_checker_types = list(dict.fromkeys([*coop.maker_checker_types, *HAND_PAYMENTS]))
        coop.save(update_fields=["maker_checker_types"])


def revert(apps, schema_editor):
    for coop in apps.get_model("configuration", "CooperativeSettings").objects.all():
        coop.maker_checker_types = [t for t in coop.maker_checker_types if t not in HAND_PAYMENTS]
        coop.save(update_fields=["maker_checker_types"])


class Migration(migrations.Migration):
    dependencies = [("configuration", "0010_official_society_name")]

    operations = [migrations.RunPython(apply, revert)]
