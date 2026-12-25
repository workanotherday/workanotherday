from __future__ import annotations

from typing import TYPE_CHECKING

from django.db import migrations, models

if TYPE_CHECKING:
    from django.apps.registry import Apps

# The other member states of the EU.
EU = [
    "AT",
    "BE",
    "BG",
    "CY",
    "CZ",
    "DE",
    "DK",
    "EE",
    "ES",
    "FI",
    "FR",
    "GR",
    "HR",
    "HU",
    "IE",
    "IT",
    "LT",
    "LU",
    "LV",
    "MT",
    "NL",
    "PT",
    "RO",
    "SE",
    "SI",
    "SK",
]


def treat_stored_invoices(apps: Apps, _schema_editor: object) -> None:
    """Give each invoice of a seller in Poland the VAT treatment `invoicing.vat_treatment` works out, so
    that a draft saved unchanged after this is still unchanged and keeps its XML.

    One to a private person has none. Nor has one to a buyer in Poland past a draft, which could not
    be issued here. A draft charged VAT by this loses its PLN figures, which opening it works out
    again with the VAT's.
    """
    invoices = apps.get_model("wad", "Invoice").objects
    sales = invoices.filter(seller_country="PL", corrects__isnull=True).exclude(
        buyer_tax_id="", buyer_is_business=False
    )

    abroad = sales.exclude(buyer_country="PL")
    abroad.exclude(buyer_country__in=EU).update(vat_treatment="np I")
    abroad.filter(buyer_country__in=EU).update(vat_treatment="np II")

    drafts = sales.filter(buyer_country="PL", state="draft")
    drafts.update(vat_treatment="zw")
    drafts.filter(seller__vat_registered_from__lte=models.F("period_end")).update(
        vat_treatment="23",
        revenue_pln=None,
        revenue_rate=None,
        revenue_rate_table="",
        revenue_rate_date=None,
    )

    # Each after the document it corrects, whose treatment it takes.
    corrections = invoices.filter(corrects__isnull=False).order_by("created_at").values_list("pk", "corrects")
    for correction, corrected in list(corrections):
        treatment = invoices.values_list("vat_treatment", flat=True).get(pk=corrected)
        invoices.filter(pk=correction).update(vat_treatment=treatment)


class Migration(migrations.Migration):
    dependencies = [
        ("wad", "0011_contract_time_not_tracked"),
    ]

    operations = [
        migrations.AddField(
            model_name="invoice",
            name="vat_treatment",
            field=models.CharField(blank=True, default="", max_length=5),
        ),
        migrations.AddField(
            model_name="invoice",
            name="vat_pln",
            field=models.DecimalField(blank=True, decimal_places=2, max_digits=14, null=True),
        ),
        migrations.AlterField(
            model_name="vatreturn",
            name="output_vat",
            field=models.BigIntegerField(blank=True, null=True),
        ),
        migrations.RunPython(treat_stored_invoices, migrations.RunPython.noop),
    ]
