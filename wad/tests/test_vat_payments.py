"""What an active VAT payer's month owes, and recording it as paid (wad/vat_payments.py)."""

from __future__ import annotations

import datetime
import decimal

import pytest

from wad import tax_payments, vat_payments
from wad.calendar_utils import today_in_poland
from wad.models import VatReturn
from wad.tests.test_vat import NOVEMBER, VatTestCase

D = decimal.Decimal

IN_TIME = datetime.date(2026, 12, 18)


class OwedTests(VatTestCase):
    """The month is November 2026, with one purchase not deducted: 1 000.00 PLN, so 230 to pay."""

    def setUp(self) -> None:
        super().setUp()
        self._purchase("1000.00", deduct=False)

    def _owed(self) -> vat_payments.Owed:
        found = vat_payments.year_owed(self.seller, 2026, set(), today_in_poland(), numbers=[NOVEMBER])

        return found[NOVEMBER]

    def _pays(self, paid_on: datetime.date = IN_TIME) -> None:
        vat_payments.record(self.seller, self._owed(), paid_on.isoformat())

    def test_a_month_owes_what_it_comes_to_until_paid(self) -> None:
        assert (self._owed().rest, self._owed().is_settled) == (D(230), False)

        self._pays()

        assert (self._owed().rest, self._owed().is_settled, self._owed().paid_on) == (D(0), True, IN_TIME)

    def test_a_filed_month_owes_what_its_file_states(self) -> None:
        filed = self._filed()
        VatReturn.objects.filter(pk=filed.pk).update(to_pay=250)

        assert self._owed().to_pay == 250

    def test_a_month_that_waits_owes_an_amount_not_known(self) -> None:
        self._purchase(None, deduct=False)

        assert (self._owed().rest, self._owed().is_settled) == (None, False)
        with pytest.raises(tax_payments.RefusedError, match="the VAT for November is not known yet"):
            self._pays()

    def test_a_correction_leaves_the_difference_owed(self) -> None:
        self._pays()
        self._purchase("100.00", deduct=False)

        assert self._owed().rest == D(23)
        self._pays()
        assert (len(self._owed().payments), self._owed().paid) == (2, D(253))

    def test_a_payment_of_another_amount_is_recorded_as_made(self) -> None:
        """A transfer made before a correction raised the month to 253.00, and one made before it lowered it."""
        for paid, rest, overpaid in (("230.00", 23, 0), ("276.00", 0, 23)):
            with self.subTest(paid):
                self.seller.vat_payments.all().delete()
                self.seller.purchases.all().delete()
                self._purchase("1100.00", deduct=False)

                vat_payments.record(self.seller, self._owed(), IN_TIME.isoformat(), paid)

                assert (self._owed().paid, self._owed().rest) == (D(paid), D(rest))
                assert self._owed().overpayment == D(overpaid)

    def test_a_month_already_paid_takes_no_payment(self) -> None:
        self._pays()

        with pytest.raises(tax_payments.RefusedError, match="VAT for November already paid"):
            self._pays()

    def test_interest_may_be_owed_from_the_day_after_the_due_date(self) -> None:
        due = self._owed().due_on
        assert self._owed().interest_from(due) is None
        assert self._owed().interest_from(due + datetime.timedelta(days=1)) == due + datetime.timedelta(days=1)

        self._pays()
        assert self._owed().interest_from(today_in_poland()) is None

    def test_a_payment_made_late_may_owe_interest(self) -> None:
        due = self._owed().due_on
        self._pays(due + datetime.timedelta(days=1))

        assert self._owed().interest_from(today_in_poland()) == due + datetime.timedelta(days=1)

    def test_removing_leaves_the_month_owed(self) -> None:
        self._pays()
        vat_payments.remove(self.seller, datetime.date(2026, NOVEMBER, 1))

        assert self._owed().rest == D(230)
