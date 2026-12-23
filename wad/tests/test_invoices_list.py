"""The Invoices list: every invoice of every contract, by year, narrowed by contract, state and year.

And the steps on an invoice's page that the KSeF and mail suites do not draw: the payment, and a
seller abroad issuing by hand.
"""

from __future__ import annotations

import datetime
import decimal

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from wad.calendar_utils import today_in_poland
from wad.models import Invoice
from wad.templatetags.money import money
from wad.tests.factories import make_contract, store_invoice
from wad.views import _short_day

TODAY = today_in_poland()
LAST_MONTH = (TODAY.replace(day=1) - datetime.timedelta(days=1)).replace(day=1)
TWO_MONTHS_AGO = (LAST_MONTH - datetime.timedelta(days=1)).replace(day=1)
LAST_YEAR = datetime.date(TODAY.year - 1, 3, 1)
D = decimal.Decimal


class InvoicesListTests(TestCase):
    def setUp(self) -> None:
        self.user = User.objects.create_user(username="owner")
        self.client.force_login(self.user)
        start, end = datetime.date(TODAY.year - 2, 1, 1), datetime.date(TODAY.year + 1, 12, 31)
        self.alderpine = make_contract(
            self.user, name="Alderpine Systems", max_working_days=200, start_date=start, end_date=end
        )
        self.muster = make_contract(self.user, name="Muster AG", max_working_days=200, start_date=start, end_date=end)

    def _issued(self, contract, month: datetime.date, *, paid: bool = False) -> Invoice:  # noqa: ANN001
        record = store_invoice(contract, month=month)
        Invoice.objects.filter(pk=record.pk).update(
            state=Invoice.State.ISSUED, due_date=TODAY + datetime.timedelta(days=5), paid_on=TODAY if paid else None
        )
        record.refresh_from_db()

        return record

    def _get(self, **query: str):  # noqa: ANN202
        return self.client.get(reverse("invoices"), query)

    def test_a_new_account_is_told_how_invoices_come(self) -> None:
        self.client.force_login(User.objects.create_user(username="new"))

        page = self._get().content.decode()

        assert "No invoices yet. You can invoice a month from its last working day." in page
        assert "data-navigates" not in page

    def test_every_contracts_invoices_are_listed_with_their_contract(self) -> None:
        mine = self._issued(self.muster, LAST_MONTH)

        response = self._get()
        rows = [row for year in response.context["years"] for row in year.rows]

        assert mine in [row.invoice for row in rows]
        assert {row.contract for row in rows} == {self.alderpine, self.muster}
        assert ">Contract</th>" in response.content.decode()

    def test_within_a_month_contracts_are_by_name(self) -> None:
        self._issued(self.muster, LAST_MONTH)

        rows = [row for year in self._get().context["years"] for row in year.rows]
        last_month = [row.contract.name for row in rows if row.month == LAST_MONTH]

        assert last_month == ["Alderpine Systems", "Muster AG"]

    def test_a_month_to_invoice_offers_create_invoice(self) -> None:
        page = self._get().content.decode()
        month = {"year": LAST_MONTH.year, "month": LAST_MONTH.month}
        url = reverse("invoice_create", kwargs={"pk": self.alderpine.pk, **month})

        assert f'<form method="post" action="{url}" novalidate>' in page
        assert '<span class="chip chip-none">Not invoiced</span>' in page

    def test_the_filters_narrow_the_list_and_its_sums(self) -> None:
        """The sums under each year follow what is shown."""
        self._issued(self.muster, LAST_MONTH)
        self._issued(self.alderpine, LAST_MONTH, paid=True)

        response = self._get(contract=str(self.muster.pk), state="issued")
        rows = [row for year in response.context["years"] for row in year.rows]
        (year,) = response.context["years"]

        assert [row.contract for row in rows] == [self.muster]
        assert year.invoiced == (("CHF", D("14400.00")),)
        # A seller abroad: whether it is still owed is not recorded here.
        assert (year.outstanding, year.untracked) == ((), True)

    def test_a_state_with_no_invoice_says_none_match(self) -> None:
        self._issued(self.muster, LAST_MONTH)

        page = self._get(state="issued", contract=str(self.alderpine.pk)).content.decode()

        assert "No invoices match." in page

    def test_a_filter_offers_only_what_the_list_holds(self) -> None:
        self._issued(self.muster, LAST_MONTH)

        filters = {each.label: [option.label for option in each.options] for each in self._get().context["filters"]}

        assert filters["Contract"] == ["All contracts", "Alderpine Systems", "Muster AG"]
        assert filters["State"] == ["All states", "Not invoiced", "Issued"]

    def test_a_value_the_list_does_not_offer_is_all(self) -> None:
        response = self._get(contract="nobody", state="everything", year="1999")

        assert all(option.chosen for each in response.context["filters"] for option in each.options[:1])

    def test_a_past_year_asked_for_is_open(self) -> None:
        self._issued(self.muster, LAST_YEAR)

        page = self._get(year=str(LAST_YEAR.year)).content.decode()

        assert f'<div class="card"><div class="card-head"><h2>{LAST_YEAR.year}</h2>' in page

    def test_a_choice_keeps_the_others(self) -> None:
        self._issued(self.muster, LAST_MONTH)

        contract_filter, state_filter, _ = self._get(state="issued").context["filters"]
        muster = next(option for option in contract_filter.options if option.label == "Muster AG")

        assert muster.url == f"{reverse('invoices')}?state=issued&contract={self.muster.pk}"
        assert state_filter.options[0].url == reverse("invoices")

    def test_another_users_invoices_are_not_listed(self) -> None:
        self._issued(self.muster, LAST_MONTH)
        self.client.force_login(User.objects.create_user(username="stranger"))

        assert "No invoices yet." in self._get().content.decode()


class PaymentStepTests(TestCase):
    def setUp(self) -> None:
        self.user = User.objects.create_user(username="owner")
        self.client.force_login(self.user)
        self.contract = make_contract(
            self.user,
            name="Work",
            max_working_days=200,
            start_date=datetime.date(2020, 1, 1),
            end_date=datetime.date(2030, 12, 31),
            email_invoices=False,
        )

    def _page(self, record: Invoice) -> str:
        return self.client.get(reverse("invoice_detail", kwargs={"pk": record.pk})).content.decode()

    def _issued(self, **fields: object) -> Invoice:
        record = store_invoice(self.contract, month=LAST_MONTH)
        Invoice.objects.filter(pk=record.pk).update(state=Invoice.State.ISSUED, **fields)
        record.refresh_from_db()

        return record

    def test_a_draft_issued_by_hand_has_its_payment_to_come(self) -> None:
        """A seller abroad issues by hand; with Email invoices off there is no email step."""
        page = self._page(store_invoice(self.contract, month=LAST_MONTH))

        assert '<h2 class="font-semibold leading-7">Issue</h2>' in page
        assert ">Mark as issued</button>" in page
        assert "Email to buyer" not in page
        assert "Once issued." in page

    def test_a_seller_abroad_is_told_only_when_it_is_due(self) -> None:
        """Its revenue is not counted in PLN, so no payment is recorded here."""
        due = TODAY + datetime.timedelta(days=5)
        page = self._page(self._issued(due_date=due))

        assert f"Due {_short_day(due, TODAY)}." in page
        assert 'name="paid_on"' not in page

    def test_a_polish_sellers_invoice_records_its_payment(self) -> None:
        self.contract.seller.country = "PL"
        self.contract.seller.nip = "5206611611"
        self.contract.seller.save()
        due = TODAY + datetime.timedelta(days=5)
        record = self._issued(due_date=due, seller_country="PL")

        page = self._page(record)

        assert f"Due {_short_day(due, TODAY)}, in 5 days." in page
        assert ">Record payment</button>" in page
        assert f'action="{reverse("invoice_payment", kwargs={"pk": record.pk})}"' in page

    def test_a_late_invoice_says_when_it_was_due(self) -> None:
        due = TODAY - datetime.timedelta(days=3)
        record = self._issued(due_date=due, seller_country="PL")

        page = self._page(record)

        assert '<span class="chip chip-overdue">3 days late</span>' in page
        assert f"Was due {_short_day(due, TODAY)}." in page

    def test_a_paid_invoice_offers_to_change_the_date(self) -> None:
        record = self._issued(paid_on=TODAY, seller_country="PL", revenue_pln=D("100.00"))

        page = self._page(record)

        assert f"Paid {TODAY.day} {TODAY:%b}." in page
        assert '<summary class="btn btn-secondary">Change</summary>' in page
        assert money(D("100.00")) in page

    def test_a_refused_change_keeps_its_fold_open(self) -> None:
        """The refusal is drawn in the fold, so a closed one would hide it."""
        record = self._issued(paid_on=TODAY, seller_country="PL", revenue_pln=D("100.00"))
        tomorrow = TODAY + datetime.timedelta(days=1)

        page = self.client.post(
            reverse("invoice_payment", kwargs={"pk": record.pk}), {"paid_on": tomorrow.isoformat()}, follow=True
        ).content.decode()

        assert "<details open>" in page
        assert '<summary class="btn btn-secondary">Change</summary>' in page
        assert "Enter a date up to today." in page
