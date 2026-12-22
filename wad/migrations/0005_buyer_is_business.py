from __future__ import annotations

from typing import TYPE_CHECKING

from django.db import migrations, models

if TYPE_CHECKING:
    from django.apps.registry import Apps


def tax_numbers_say_business(apps: Apps, _schema_editor: object) -> None:
    """A buyer with a tax number is a business, on its invoices too. Said here as saving either says
    it, so that an invoice saved unchanged after this is still unchanged and keeps its XML. A buyer
    without a number is left unanswered."""
    apps.get_model("wad", "Buyer").objects.exclude(tax_id="").update(is_business=True)
    apps.get_model("wad", "Invoice").objects.exclude(buyer_tax_id="").update(buyer_is_business=True)


class Migration(migrations.Migration):
    dependencies = [
        ("wad", "0004_remove_contract_external_calendar_url"),
    ]

    operations = [
        migrations.AddField(
            model_name="buyer",
            name="is_business",
            field=models.BooleanField(null=True),
        ),
        migrations.AddField(
            model_name="invoice",
            name="buyer_is_business",
            field=models.BooleanField(null=True),
        ),
        migrations.RunPython(tax_numbers_say_business, migrations.RunPython.noop),
    ]
