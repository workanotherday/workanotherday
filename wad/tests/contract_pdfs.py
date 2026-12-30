"""A made-up contract as an add-on reads it from a PDF, and a stand-in for that add-on. Any PDF will do
(`invoice_pdfs.pdf`), as the stand-in finds the same in each."""

from __future__ import annotations

import dataclasses
import datetime
import decimal
from typing import TYPE_CHECKING, Any

from wad.contract_reading import Contract
from wad.tests.invoice_pdfs import FindsTheSame

if TYPE_CHECKING:
    from django.contrib.auth.models import User

    from wad.addons import PdfReader
    from wad.contract_reading import Found

CONTRACT = Contract(
    seller_nip="PL 520-661-16-11",
    buyer_name="Muster GmbH",
    buyer_address="Musterstr. 1\n10115 Berlin",
    buyer_country="DE",
    buyer_business=True,
    buyer_tax_id="DE 811 111 111",
    buyer_email="billing@example.com",
    start_date=datetime.date(2027, 1, 1),
    end_date=datetime.date(2027, 12, 31),
    unit="day",
    rate=decimal.Decimal("750.50"),
    currency="EUR",
    hours_per_day=7,
    max_working_days=220,
)


def contract(**stated: Any) -> Contract:  # noqa: ANN401
    """CONTRACT, but for what is given."""
    return dataclasses.replace(CONTRACT, **stated)


BY_THE_HOUR = contract(unit="hour", max_working_days=None, max_hours_per_month=160, rate=decimal.Decimal(95))
PRIVATE = contract(
    buyer_name="Jan Muster", buyer_address="", buyer_business=False, buyer_tax_id="", buyer_email="jan@example.com"
)


class ReadsContracts(FindsTheSame["Found"]):
    """A stand-in for an add-on that reads the PDFs of contracts."""

    NOTE = "The PDF is read elsewhere."

    def contract_reader(self, user: User) -> PdfReader[Found] | None:  # noqa: ARG002
        return self._reader()
