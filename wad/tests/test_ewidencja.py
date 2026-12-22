"""The revenue register, the JPK_EWP built from it, and the figures a return is built on.

The register is not a report about an obligation, it is the obligation: art. 15 requires it to
be kept, and from 1 January 2027 to be kept in software able to produce the XML. So what these
tests hold it to is what the Ministry of Finance's own schema holds it to.
"""

from __future__ import annotations

import datetime
import decimal

import pytest
from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from lxml import etree

from wad import ewidencja, jpk
from wad.invoicing import fill_gaps
from wad.models import RYCZALT_RATE, ContributionPayment, Invoice, RegisterEntry, Seller
from wad.templatetags.money import money
from wad.tests.factories import store_correction, store_invoice
from wad.tests.http import NBP_API, no_network
from wad.tests.taxpayer import TODAY, YEAR, TaxpayerTestCase, last_day, month

D = decimal.Decimal

PRODUCED_AT = datetime.datetime(2028, 2, 15, 10, 30, tzinfo=datetime.UTC)

# A KSeF number of the shape the schema's pattern demands: six hex characters, six more, then
# two. A shorter placeholder validates nowhere.
KSEF_NUMBER = "5206611611-20260813-0100AA-BBCCDD-EF"


class EntryTests(TaxpayerTestCase):
    def test_an_issued_invoice_becomes_one_entry(self) -> None:
        self._issued(3)

        register = ewidencja.register(self.seller, YEAR)

        assert len(register.entries) == 1
        entry = register.entries[0]
        assert entry.position == 1
        assert entry.revenue_date == last_day(3)
        assert entry.entered_on == TODAY
        assert entry.amount == D("40000.00")
        assert entry.rate == RYCZALT_RATE
        assert entry.kind == ewidencja.EntryKind.INVOICE

    def test_an_invoice_stays_an_invoice_whatever_its_lines_say(self) -> None:
        """The note is the services as the lines name them, so a line reading like a correction's
        note or a difference's must not make the entry one."""
        record = self._issued(3)
        record.lines.update(description=ewidencja.EXCHANGE_DIFFERENCE_NOTE)

        entry = ewidencja.register(self.seller, YEAR).entries[0]

        assert entry.note == ewidencja.EXCHANGE_DIFFERENCE_NOTE
        assert entry.kind == ewidencja.EntryKind.INVOICE

    def test_a_draft_is_not_revenue_yet(self) -> None:
        """A draft is a document nobody holds, so there is nothing to enter."""
        self._rate(last_day(3), "4.0000")
        store_invoice(self.contract, month=month(3))

        assert ewidencja.register(self.seller, YEAR).entries == ()

    def test_the_counterparty_is_carried_into_the_entry(self) -> None:
        """K_6 and K_7 are optional, and the application holds both, so they are stated."""
        self._issued(3)

        entry = ewidencja.register(self.seller, YEAR).entries[0]

        assert entry.counterparty_country == "CH"
        assert entry.counterparty_tax_id == "CHE-123.456.789"

    def test_a_member_state_vat_number_is_entered_without_its_prefix(self) -> None:
        """K_6 gives the country, so K_7 is the number alone, as FA(3) and KSeF's invoices state it.
        The buyer's number is taken typed with its prefix or without, Greece's as EL or GR."""
        record = self._issued(3)

        for country, stored, entered in (
            ("DE", "DE284719356", "284719356"),
            ("DE", "de 284 719 356", "284719356"),
            ("DE", "284719356", "284719356"),
            ("GR", "EL123456789", "123456789"),
            ("PL", "PL1234563218", "1234563218"),
            ("PL", "123-456-32-18", "1234563218"),
        ):
            Invoice.objects.filter(pk=record.pk).update(buyer_country=country, buyer_tax_id=stored)

            assert ewidencja.register(self.seller, YEAR).entries[0].counterparty_tax_id == entered

    def test_a_member_state_tax_id_that_is_not_its_vat_number_is_entered_as_it_was_typed(self) -> None:
        """A German Steuernummer, a Polish REGON, or ten digits whose NIP check digit does not
        hold are no VAT number to take a prefix off, so they stay as they were typed."""
        record = self._issued(3)

        for country, stored in (
            ("DE", "12/345/67890"),
            ("PL", "123456785"),
            ("PL", "PL123456785"),
            ("PL", "PL1234563219"),
        ):
            Invoice.objects.filter(pk=record.pk).update(buyer_country=country, buyer_tax_id=stored)

            assert ewidencja.register(self.seller, YEAR).entries[0].counterparty_tax_id == stored

    def test_a_carried_entry_states_a_member_state_vat_number_without_its_prefix(self) -> None:
        """An entry typed in or brought over identifies its buyer the same way as an invoice."""
        RegisterEntry.objects.create(
            seller=self.seller,
            entered_on=datetime.date(YEAR, 3, 31),
            revenue_date=datetime.date(YEAR, 3, 31),
            document="FV/3/2026",
            amount=D("70000.00"),
            rate=D(12),
            buyer_country="DE",
            buyer_tax_id="DE284719356",
        )

        assert ewidencja.register(self.seller, YEAR).entries[0].counterparty_tax_id == "284719356"

    def test_entries_are_numbered_in_the_order_revenue_arose(self) -> None:
        """Lp. runs with the register, not with whatever order the rows came back in."""
        self._issued(5)
        self._issued(2)
        self._issued(9)

        register = ewidencja.register(self.seller, YEAR)

        assert [entry.position for entry in register.entries] == [1, 2, 3]
        assert [entry.revenue_date.month for entry in register.entries] == [2, 5, 9]

    def test_a_year_holds_only_its_own_revenue(self) -> None:
        """The revenue date decides the year, and it is not the year of the invoice date."""
        self._issued(12)

        assert len(ewidencja.register(self.seller, YEAR).entries) == 1
        assert ewidencja.register(self.seller, YEAR + 1).entries == ()

    def test_an_invoice_with_no_pln_figure_is_left_out_and_named(self) -> None:
        """A register quietly reading zero is worse than one visibly short a row."""
        record = store_invoice(self.contract, month=month(3))
        Invoice.objects.filter(pk=record.pk).update(state=Invoice.State.ISSUED)

        assert ewidencja.register(self.seller, YEAR).entries == ()
        assert [invoice.number for invoice in ewidencja.unconverted(ewidencja.incomplete(self.seller), YEAR)] == [
            record.number
        ]

    def test_an_invoice_notes_the_services_it_bills(self) -> None:
        """The name of the service is what art. 109 ust. 3a of the VAT act adds to the value and
        the date the register already holds, for services supplied outside Poland."""
        self._issued(3)

        assert ewidencja.register(self.seller, YEAR).entries[0].note == "Software development services"

    def test_an_invoice_of_several_lines_notes_each_service(self) -> None:
        self._rate(last_day(3), "4.0000")
        record = store_invoice(
            self.contract,
            month=month(3),
            lines=[("Software development services", D(10), D("1000.00")), ("Travel", D(1), D("200.00"))],
        )
        Invoice.objects.filter(pk=record.pk).update(state=Invoice.State.ISSUED)

        assert ewidencja.register(self.seller, YEAR).entries[0].note == "Software development services; Travel"

    def test_a_service_billed_on_several_lines_is_named_once(self) -> None:
        """Saying it twice would spend the room K_10 has on nothing."""
        self._rate(last_day(3), "4.0000")
        record = store_invoice(
            self.contract,
            month=month(3),
            lines=[
                ("Software development services", D(10), D("1000.00")),
                ("Travel", D(1), D("200.00")),
                ("Software development services", D(2), D("1500.00")),
            ],
        )
        Invoice.objects.filter(pk=record.pk).update(state=Invoice.State.ISSUED)

        assert ewidencja.register(self.seller, YEAR).entries[0].note == "Software development services; Travel"

    def test_a_note_longer_than_the_schema_takes_is_cut_with_a_mark(self) -> None:
        """K_10 is a token of at most 256 characters, and a record cut short says so."""
        self._rate(last_day(3), "4.0000")
        record = store_invoice(self.contract, month=month(3), lines=[("x" * 300, D(1), D("1000.00"))])
        Invoice.objects.filter(pk=record.pk).update(state=Invoice.State.ISSUED)

        note = ewidencja.register(self.seller, YEAR).entries[0].note
        assert len(note) == ewidencja.NOTE_LENGTH
        assert note.endswith(ewidencja.CUT_MARKER)

    def test_a_note_that_fits_exactly_is_not_cut(self) -> None:
        self._rate(last_day(3), "4.0000")
        description = "x" * ewidencja.NOTE_LENGTH
        record = store_invoice(self.contract, month=month(3), lines=[(description, D(1), D("1000.00"))])
        Invoice.objects.filter(pk=record.pk).update(state=Invoice.State.ISSUED)

        assert ewidencja.register(self.seller, YEAR).entries[0].note == description

    def test_a_difference_on_the_day_the_revenue_arose_follows_its_invoice(self) -> None:
        """Paid on the last day of the month it billed, the invoice and its difference share the
        day and the document, and the invoice comes first whatever the notes say."""
        record = self._issued(3)
        self._paid(record, last_day(3), "4.1000")

        assert [entry.note for entry in ewidencja.register(self.seller, YEAR).entries] == [
            "Software development services",
            ewidencja.EXCHANGE_DIFFERENCE_NOTE,
        ]

    def test_a_contract_not_on_ryczalt_is_not_in_the_register(self) -> None:
        """Ryczalt is what the ewidencja przychodow exists for."""
        self.contract.ryczalt_rate = None
        self.contract.save()
        self._issued(3)

        assert ewidencja.register(self.seller, YEAR).entries == ()


class MissingPaymentRateTests(TaxpayerTestCase):
    """A payment recorded while NBP was out of reach: its difference is missing until it is filled."""

    PAID_ON = datetime.date(YEAR, 5, 20)

    def setUp(self) -> None:
        super().setUp()

        self.record = self._issued(3)
        self.publisher.unreachable(NBP_API)
        self.client.post(
            reverse("invoice_payment", kwargs={"pk": self.record.pk}), {"paid_on": self.PAID_ON.isoformat()}
        )
        self.record.refresh_from_db()
        assert (self.record.paid_on, self.record.payment_pln) == (self.PAID_ON, None)

    def _nbp_answers(self) -> None:
        self.publisher._unreachable.clear()
        self._rate(self.PAID_ON, "4.2000")

    def test_the_register_names_the_invoice_until_nbp_answers(self) -> None:
        page = reverse("ewidencja", kwargs={"pk": self.seller.pk, "year": YEAR})

        self.assertContains(self.client.get(page), "FX difference: NBP's rate could not be fetched.")

        self._nbp_answers()
        self.assertNotContains(self.client.get(page), "could not be fetched")
        assert ewidencja.register(self.seller, YEAR).entries[-1].amount == D("2000.00")

    def test_the_year_s_file_waits_for_it(self) -> None:
        self.client.post(reverse("filing_create", kwargs={"pk": self.seller.pk, "year": YEAR}))

        assert not self.seller.filings.exists()

    def test_the_invoice_s_page_fills_it(self) -> None:
        self._nbp_answers()

        self.client.get(reverse("invoice_detail", kwargs={"pk": self.record.pk}))
        self.record.refresh_from_db()

        assert self.record.exchange_difference == D("2000.00")

    def test_a_year_with_nothing_but_the_payment_is_known(self) -> None:
        """Paid after New Year, it is a row the next year's register is short, not this one's."""
        Invoice.objects.filter(pk=self.record.pk).update(paid_on=datetime.date(YEAR + 1, 1, 5))
        missing = ewidencja.incomplete(self.seller)

        assert YEAR + 1 in ewidencja.years(self.seller)
        assert ewidencja.unconverted(missing, YEAR) == []
        assert ewidencja.unconverted(missing, YEAR + 1) == [self.record]


class ContractRateTests(TaxpayerTestCase):
    """A ryczałt rate corrected on the contract reaches the drafts, and nothing issued."""

    def test_saving_the_contract_sets_its_rate_on_its_drafts(self) -> None:
        issued = self._issued(3)
        self._rate(last_day(4), "4.0000")
        draft = store_invoice(self.contract, month=month(4), lines=[("Work", D(10), D("1000.00"))])
        correction = store_invoice(self.contract, month=month(3), lines=[("Work", D(9), D("1000.00"))])
        Invoice.objects.filter(pk=correction.pk).update(corrects=issued)

        response = self.client.post(
            reverse("contract_settings", kwargs={"pk": self.contract.pk}),
            {
                "name": "FENNWERK",
                "start_date": self.contract.start_date.isoformat(),
                "end_date": self.contract.end_date.isoformat(),
                "seller": str(self.seller.pk),
                "buyer": str(self.buyer.pk),
                "invoicing_enabled": "1",
                "rate": "1000",
                "currency": "CHF",
                "ryczalt_rate": "8.50",
            },
        )

        assert response.status_code == 302, response.content
        for record, rate in ((draft, D("8.50")), (issued, RYCZALT_RATE), (correction, RYCZALT_RATE)):
            record.refresh_from_db()
            assert record.ryczalt_rate == rate


class MissingRateTests(TaxpayerTestCase):
    """An invoice stored before its contract was on ryczalt states no rate, and without one it
    is absent from the register whatever its revenue says."""

    def _stored_before_ryczalt(self, number: int = 3) -> Invoice:
        """An issued invoice with no rate, as one stored before the field existed has."""
        record = self._issued(number)
        Invoice.objects.filter(pk=record.pk).update(ryczalt_rate=None)
        record.refresh_from_db()

        return record

    def test_an_invoice_with_no_rate_is_named_as_missing(self) -> None:
        """Nothing else reports it: it is not in the register and its revenue is established."""
        record = self._stored_before_ryczalt()

        assert ewidencja.register(self.seller, YEAR).entries == ()
        assert [invoice.number for invoice in ewidencja.unconverted(ewidencja.incomplete(self.seller), YEAR)] == [
            record.number
        ]

    def test_opening_it_gives_it_the_rate_its_contract_carries(self) -> None:
        record = self._stored_before_ryczalt()

        self.client.get(reverse("invoice_detail", kwargs={"pk": record.pk}))
        record.refresh_from_db()

        assert record.ryczalt_rate == RYCZALT_RATE
        assert len(ewidencja.register(self.seller, YEAR).entries) == 1

    def test_a_rate_already_on_the_invoice_is_left_alone(self) -> None:
        """An invoice keeps the rate it was issued under, whatever the contract says later."""
        record = self._issued(3)
        Invoice.objects.filter(pk=record.pk).update(ryczalt_rate=D("8.50"))

        self.client.get(reverse("invoice_detail", kwargs={"pk": record.pk}))
        record.refresh_from_db()

        assert record.ryczalt_rate == D("8.50")

    def test_a_contract_not_on_ryczalt_supplies_no_rate(self) -> None:
        """There is nothing missing here, so there is nothing to fill in or to report."""
        record = self._stored_before_ryczalt()
        self.contract.ryczalt_rate = None
        self.contract.save()

        self.client.get(reverse("invoice_detail", kwargs={"pk": record.pk}))
        record.refresh_from_db()

        assert record.ryczalt_rate is None
        assert ewidencja.unconverted(ewidencja.incomplete(self.seller), YEAR) == []


class FillingGapsTests(TaxpayerTestCase):
    """What opening the register spends on NBP while it fills in what it can.

    Every one of these runs while somebody waits for the page, holding one of the worker's few
    threads, so the bound on what a page load asks for is the bound on how long both are held.
    """

    def _unconverted(self, number: int, year: int = YEAR) -> Invoice:
        """An issued invoice with no PLN figure, no rate having been published for its month."""
        record = store_invoice(self.contract, month=datetime.date(year, number, 1))
        Invoice.objects.filter(pk=record.pk).update(state=Invoice.State.ISSUED)
        record.refresh_from_db()

        return record

    def _open(self, year: int = YEAR):  # noqa: ANN202
        """Read the register for a year, having forgotten what storing the invoices asked for.

        What these tests are about is the cost of the page load, so the requests it makes are
        the requests they count.
        """
        self.publisher.requests.clear()

        return self.client.get(reverse("ewidencja", kwargs={"pk": self.seller.pk, "year": year}))

    def _asked_dates(self) -> list[datetime.date]:
        """The days NBP was asked for a rate on, read off the requests that reached it."""
        return [
            datetime.date.fromisoformat(request.url.path.rstrip("/").split("/")[-1])
            for request in self.publisher.requests
            if request.url.host == "api.nbp.pl"
        ]

    def test_only_the_year_being_read_is_asked_about(self) -> None:
        """An invoice of another year is a gap another page fills. Asking about the whole
        history would spend a request per invoice ever issued on every page load."""
        self._unconverted(6, year=YEAR - 1)
        wanted = self._unconverted(6)
        self._rate(last_day(6), "4.0000")

        self._open()
        wanted.refresh_from_db()

        assert wanted.revenue_pln is not None
        assert all(asked.year == YEAR for asked in self._asked_dates())

    def test_nbp_being_unreachable_costs_one_request_rather_than_one_per_invoice(self) -> None:
        """NBP unreachable for one invoice is NBP unreachable for the next, so the rest of the
        year is left for the page to be opened again rather than walked into the same timeout."""
        for number in (3, 4, 5):
            self._unconverted(number)
        self.publisher.unreachable("api.nbp.pl")

        self._open()

        assert len(self._asked_dates()) == 1

    def test_a_correction_is_filled_with_the_invoice_it_follows(self) -> None:
        """However the two are numbered: the user's own numbers can sort after a correction's."""
        for each, number in ((3, f"{YEAR}03-1"), (4, "FV-1")):
            with self.subTest(number):
                invoice, correction = self._unconverted(each), self._unconverted(each)
                Invoice.objects.filter(pk=invoice.pk).update(number=number, ryczalt_rate=None)
                Invoice.objects.filter(pk=correction.pk).update(
                    number=f"{YEAR}0{each}-KOR-2",
                    corrects=invoice,
                    correction_cause=Invoice.CorrectionCause.MISTAKE,
                    ryczalt_rate=None,
                )
                self._rate(last_day(each), "4.0000")

                assert self._open().context["unconverted"] == []

    def test_a_correction_is_filled_after_the_documents_it_follows(self) -> None:
        """Those of another year included, and however many digits their numbers have. What comes
        after them is filled too."""
        invoice = self._unconverted(12, year=YEAR - 1)
        previous = invoice
        for sequence in (9, 10):
            correction = self._unconverted(1)
            Invoice.objects.filter(pk=correction.pk).update(
                number=f"{YEAR - 1}12-KOR-{sequence}",
                corrects=previous,
                correction_cause=Invoice.CorrectionCause.LATER_EVENT,
                issue_date=datetime.date(YEAR, 2, sequence),
            )
            previous = correction
        self._unconverted(4)
        self._rate(datetime.date(YEAR - 1, 12, 31), "4.0000")
        self._rate(last_day(4), "4.0000")

        response = self._open()

        assert response.context["unconverted"] == []
        assert len(response.context["register"].entries) == 3

    def test_a_correction_of_revenue_still_to_arise_leaves_the_rest_to_be_filled(self) -> None:
        """An invoice issued before its month is over has no rate yet, which is no outage."""
        ahead, correction = self._unconverted(3), self._unconverted(3)
        Invoice.objects.filter(pk=ahead.pk).update(period_end=TODAY + datetime.timedelta(days=30))
        Invoice.objects.filter(pk=correction.pk).update(
            corrects=ahead,
            correction_cause=Invoice.CorrectionCause.LATER_EVENT,
            issue_date=datetime.date(YEAR, 3, 10),
        )
        later = self._unconverted(4)
        self._rate(last_day(4), "4.0000")

        self._open()
        later.refresh_from_db()

        assert later.revenue_pln is not None

    def test_a_rate_nbp_never_published_holds_up_only_what_needs_it(self) -> None:
        """NBP answering that it has no rate is not an outage, and it is asked about the day once."""
        invoice = self._unconverted(12, year=YEAR - 1)
        corrections = [self._unconverted(1), self._unconverted(1)]
        for correction, corrected in zip(corrections, [invoice, corrections[0]], strict=True):
            Invoice.objects.filter(pk=correction.pk).update(
                corrects=corrected,
                correction_cause=Invoice.CorrectionCause.LATER_EVENT,
                issue_date=datetime.date(YEAR, 2, 10),
            )
        later = self._unconverted(4)
        self._rate(last_day(4), "4.0000")

        response = self._open()
        later.refresh_from_db()

        assert later.revenue_pln is not None
        assert {each.pk for each in response.context["unconverted"]} == {each.pk for each in corrections}
        asked = self._asked_dates()
        assert len(asked) == len(set(asked))

    def test_a_payment_day_nbp_never_published_a_rate_for_holds_up_no_other_invoice(self) -> None:
        paid = self._issued(3)
        Invoice.objects.filter(pk=paid.pk).update(paid_on=datetime.date(YEAR, 5, 20))
        later = self._unconverted(4)
        self._rate(last_day(4), "4.0000")

        self._open()
        later.refresh_from_db()

        assert later.revenue_pln is not None

    def test_a_correction_with_its_figures_costs_a_vat_return_no_query(self) -> None:
        invoice, correction = self._issued(3), self._issued(4)
        Invoice.objects.filter(pk=correction.pk).update(
            corrects=invoice, correction_cause=Invoice.CorrectionCause.MISTAKE
        )
        sold = list(Invoice.objects.select_related("contract", "corrects__corrects"))

        with self.assertNumQueries(0):
            fill_gaps(sold, YEAR, payments=False)

    def test_a_payment_without_its_rate_holds_up_no_sale_of_a_vat_return(self) -> None:
        """A VAT return states no payment, so none is asked about."""
        paid = self._issued(3)
        Invoice.objects.filter(pk=paid.pk).update(paid_on=datetime.date(YEAR, 5, 20))
        paid.refresh_from_db()
        sale = self._unconverted(4)
        self._rate(last_day(4), "4.0000")
        self.publisher.requests.clear()

        fill_gaps([paid, sale], YEAR, payments=False)

        assert (paid.payment_pln, sale.revenue_pln is None) == (None, False)
        assert all(asked.month == 4 for asked in self._asked_dates())

    def test_what_could_not_be_filled_is_named_on_the_page(self) -> None:
        """The rows the register is short are the rows it reports, and they are the ones just
        asked about rather than a second reading of the database."""
        record = self._unconverted(3)
        self.publisher.unreachable("api.nbp.pl")

        response = self._open()

        assert [invoice.number for invoice in response.context["unconverted"]] == [record.number]

    def test_a_figure_filled_in_is_no_longer_reported_as_missing(self) -> None:
        """Filled on the way in and reported from the same rows, so the page cannot say an
        invoice is short a figure it has just been given."""
        self._unconverted(3)
        self._rate(last_day(3), "4.0000")

        response = self._open()

        assert response.context["unconverted"] == []
        assert len(response.context["register"].entries) == 1


class ExchangeDifferenceEntryTests(TaxpayerTestCase):
    """Art. 6 ust. 1c applying art. 24c: a difference is revenue with no invoice behind it."""

    def test_a_positive_difference_is_its_own_entry_dated_the_day_of_payment(self) -> None:
        record = self._issued(3, mid="4.0000")
        self._paid(record, datetime.date(YEAR, 5, 20), "4.1000")

        register = ewidencja.register(self.seller, YEAR)

        assert len(register.entries) == 2
        difference = register.entries[1]
        assert difference.revenue_date == datetime.date(YEAR, 5, 20)
        assert difference.amount == D("1000.00")
        assert difference.note == ewidencja.EXCHANGE_DIFFERENCE_NOTE

    def test_a_negative_difference_is_entered_as_a_negative_amount(self) -> None:
        """Not as a cost: ryczalt has no cost category for it to become."""
        record = self._issued(3, mid="4.0000")
        self._paid(record, datetime.date(YEAR, 5, 20), "3.9000")

        register = ewidencja.register(self.seller, YEAR)

        assert register.entries[1].amount == D("-1000.00")
        assert register.revenue == D("39000.00")

    def test_it_carries_the_rate_of_the_invoice_it_arose_on(self) -> None:
        """The rate follows the activity the difference relates to, not the difference."""
        record = self._issued(3, mid="4.0000")
        self._paid(record, datetime.date(YEAR, 5, 20), "4.1000")

        assert ewidencja.register(self.seller, YEAR).entries[1].rate == RYCZALT_RATE

    def test_it_names_the_invoice_it_arose_on(self) -> None:
        """K_4 is required and a difference has no document, so the invoice identifies it."""
        record = self._issued(3, mid="4.0000")
        self._paid(record, datetime.date(YEAR, 5, 20), "4.1000")

        assert ewidencja.register(self.seller, YEAR).entries[1].document == record.number

    def test_a_difference_of_nothing_is_not_entered(self) -> None:
        """Both days converted alike, so there is nothing to record."""
        record = self._issued(3, mid="4.0000")
        self._paid(record, datetime.date(YEAR, 5, 20), "4.0000")

        assert len(ewidencja.register(self.seller, YEAR).entries) == 1

    def test_a_difference_falls_in_the_year_the_money_landed(self) -> None:
        """Which can be the year after the invoice's own, and then it belongs to that one."""
        record = self._issued(12, mid="4.0000")
        self._paid(record, datetime.date(YEAR + 1, 2, 3), "4.1000")

        assert len(ewidencja.register(self.seller, YEAR).entries) == 1
        later = ewidencja.register(self.seller, YEAR + 1)
        assert len(later.entries) == 1
        assert later.entries[0].note == ewidencja.EXCHANGE_DIFFERENCE_NOTE

    def test_a_difference_only_year_is_a_year_the_register_knows(self) -> None:
        """A payment after New Year puts revenue into a year no invoice period touches, and
        that year has to be listed or its register and its file cannot be reached."""
        record = self._issued(12, mid="4.0000")
        self._paid(record, datetime.date(YEAR + 1, 2, 3), "4.1000")

        assert ewidencja.years(self.seller) == [YEAR + 1, YEAR]

    def test_a_payment_with_no_difference_adds_no_year(self) -> None:
        """Nothing was realised, so there is nothing for the later year to hold."""
        record = self._issued(12, mid="4.0000")
        self._paid(record, datetime.date(YEAR + 1, 2, 3), "4.0000")

        assert ewidencja.years(self.seller) == [YEAR]

    def test_it_is_a_difference_on_its_invoice(self) -> None:
        """Its kind, which a month page names it by, beside the invoice's own entry."""
        record = self._issued(3, mid="4.0000")
        self._paid(record, datetime.date(YEAR, 5, 20), "4.1000")

        invoice, difference = ewidencja.register(self.seller, YEAR).entries

        assert (invoice.kind, invoice.document) == (ewidencja.EntryKind.INVOICE, record.number)
        assert (difference.kind, difference.document) == (ewidencja.EntryKind.DIFFERENCE, record.number)


class AnnualFiguresTests(TaxpayerTestCase):
    def test_a_correction_of_no_amount_at_another_rate_leaves_the_year_at_one_rate(self) -> None:
        """Last year's invoice at 8.5% with a description changed this year: a row, and nothing to tax."""
        invoice = self._issued(3)
        self._issued(4)
        Invoice.objects.filter(pk=invoice.pk).update(period_end=datetime.date(YEAR - 1, 12, 31), ryczalt_rate=D("8.50"))
        invoice.refresh_from_db()
        store_correction(
            invoice, "0.00", cause=Invoice.CorrectionCause.LATER_EVENT, issued_on=datetime.date(YEAR, 2, 10)
        )

        register = ewidencja.register(self.seller, YEAR)

        assert [entry.rate for entry in register.entries] == [D("8.50"), RYCZALT_RATE]
        assert register.rates == (RYCZALT_RATE,)
        assert register.tax == D(4800)

    def test_revenue_is_the_total_of_the_entries(self) -> None:
        self._issued(3)
        self._issued(4)

        assert ewidencja.register(self.seller, YEAR).revenue == D("80000.00")

    def test_deductions_take_social_in_full_and_health_at_half(self) -> None:
        """Art. 11 ust. 1 and art. 11 ust. 1a respectively."""
        self._issued(3)
        ContributionPayment.objects.create(
            seller=self.seller,
            paid_on=datetime.date(YEAR, 4, 20),
            social=D("1600.00"),
            health=D("900.00"),
        )

        register = ewidencja.register(self.seller, YEAR)

        assert register.deductions == D("2050.00")
        assert register.taxable == D("37950.00")

    def test_only_payments_made_in_the_year_are_deducted(self) -> None:
        """Cash basis, so the day of payment decides the year rather than the month covered."""
        self._issued(3)
        ContributionPayment.objects.create(
            seller=self.seller, paid_on=datetime.date(YEAR, 12, 20), social=D("1000.00"), health=D("0.00")
        )
        ContributionPayment.objects.create(
            seller=self.seller, paid_on=datetime.date(YEAR + 1, 1, 20), social=D("9999.00"), health=D("0.00")
        )

        assert ewidencja.register(self.seller, YEAR).social_paid == D("1000.00")

    def test_the_tax_is_rounded_to_whole_zlote(self) -> None:
        """Art. 63 par. 1 Ordynacji podatkowej. 12% of 40 000 is 4 800 exactly; shift it."""
        self._issued(3, days="10")
        ContributionPayment.objects.create(
            seller=self.seller, paid_on=datetime.date(YEAR, 4, 20), social=D("0.03"), health=D("0.00")
        )

        register = ewidencja.register(self.seller, YEAR)

        assert register.taxable == D("39999.97")
        # The base rounds to 40 000, and 12% of that is 4 800 exactly.
        assert register.base == D("40000.00")
        assert register.tax == D(4800)

    def test_the_base_is_rounded_before_the_rate_is_applied(self) -> None:
        """Art. 63 par. 1 rounds the base as well as the tax: 4 170.83 rounds to 4 171, whose
        12% rounds to 501, where 12% of the unrounded base would have rounded to 500."""
        self._issued(3)
        ContributionPayment.objects.create(
            seller=self.seller, paid_on=datetime.date(YEAR, 4, 20), social=D("35829.17"), health=D("0.00")
        )

        register = ewidencja.register(self.seller, YEAR)

        assert register.taxable == D("4170.83")
        assert register.tax == D(501)

    def test_a_year_at_more_than_one_rate_states_no_tax(self) -> None:
        """Art. 11 ust. 3 apportions the deductions between the rates, and nothing here does,
        so no figure is stated rather than a wrong one."""
        self._issued(3)
        self.contract.ryczalt_rate = D("8.50")
        self.contract.save()
        self._issued(4)

        assert ewidencja.register(self.seller, YEAR).tax is None

    def test_deductions_larger_than_revenue_do_not_make_a_loss(self) -> None:
        """Ryczalt is a tax on revenue, and there is no loss to carry anywhere."""
        self._issued(3)
        ContributionPayment.objects.create(
            seller=self.seller, paid_on=datetime.date(YEAR, 4, 20), social=D("99999.00"), health=D("0.00")
        )

        register = ewidencja.register(self.seller, YEAR)

        assert register.taxable == D(0)
        assert register.tax == D(0)

    def test_a_year_of_one_rate_reports_that_rate(self) -> None:
        self._issued(3)

        assert ewidencja.register(self.seller, YEAR).rates == (RYCZALT_RATE,)


class RenderTests(TaxpayerTestCase):
    def _document(self):  # noqa: ANN202
        register = ewidencja.register(self.seller, YEAR)
        return etree.fromstring(jpk.render(register, produced_at=PRODUCED_AT))

    def _text(self, path: str) -> str | None:
        found = self._document().find(path, {"": jpk.NAMESPACE, "etd": jpk.ETD})
        return found.text if found is not None else None

    def test_the_header_names_the_form_and_the_year(self) -> None:
        self._issued(3)
        document = self._document()

        code = document.find(f"{{{jpk.NAMESPACE}}}Naglowek/{{{jpk.NAMESPACE}}}KodFormularza")
        assert code is not None
        assert code.text == "JPK_EWP"
        assert code.get("kodSystemowy") == "JPK_EWP (4)"
        assert code.get("wersjaSchemy") == "1-0"
        assert self._text(f"{{{jpk.NAMESPACE}}}Naglowek/{{{jpk.NAMESPACE}}}DataOd") == f"{YEAR}-01-01"
        assert self._text(f"{{{jpk.NAMESPACE}}}Naglowek/{{{jpk.NAMESPACE}}}DataDo") == f"{YEAR}-12-31"

    def test_an_invoice_row_carries_its_services_in_k_10(self) -> None:
        self._issued(3)

        assert self._text(f"{{{jpk.NAMESPACE}}}EWPWiersz/{{{jpk.NAMESPACE}}}K_10") == "Software development services"

    def test_the_taxpayer_identity_is_in_the_imported_namespace(self) -> None:
        """The trap. Written in the document's own namespace these four are rejected."""
        self._issued(3)
        document = self._document()

        person = document.find(f"{{{jpk.NAMESPACE}}}Podmiot1/{{{jpk.NAMESPACE}}}OsobaFizyczna")
        assert person is not None
        assert [child.tag for child in person] == [
            f"{{{jpk.ETD}}}NIP",
            f"{{{jpk.ETD}}}ImiePierwsze",
            f"{{{jpk.ETD}}}Nazwisko",
            f"{{{jpk.ETD}}}DataUrodzenia",
        ]

    def test_the_totals_state_the_row_count_and_the_sum(self) -> None:
        self._issued(3)
        self._issued(4)
        document = self._document()

        totals = document.find(f"{{{jpk.NAMESPACE}}}EWPCtrl")
        assert totals is not None
        assert totals[0].text == "2"
        assert totals[1].text == "80000.00"

    def test_an_optional_field_with_nothing_in_it_is_left_out(self) -> None:
        """The schema gives them no empty form, and absent is what "not stated" looks like."""
        record = self._issued(3)
        assert not record.ksef_number

        row = self._document().find(f"{{{jpk.NAMESPACE}}}EWPWiersz")
        assert row is not None
        assert f"{{{jpk.NAMESPACE}}}K_5" not in [child.tag for child in row]

    def test_a_ksef_number_is_stated_where_there_is_one(self) -> None:
        record = self._issued(3)
        Invoice.objects.filter(pk=record.pk).update(state=Invoice.State.ACCEPTED, ksef_number=KSEF_NUMBER)

        row = self._document().find(f"{{{jpk.NAMESPACE}}}EWPWiersz")
        assert row is not None
        assert row.find(f"{{{jpk.NAMESPACE}}}K_5").text == KSEF_NUMBER

    def test_one_buyer_has_one_identifier_in_every_row(self) -> None:
        """An invoice issued here to a buyer whose number was typed with its prefix, and one
        brought over from KSeF to the same buyer, state the same K_6 and K_7."""
        RegisterEntry.objects.create(
            seller=self.seller,
            entered_on=datetime.date(YEAR, 2, 28),
            revenue_date=datetime.date(YEAR, 2, 28),
            document="FV/2026/2/1",
            amount=D("40000.00"),
            rate=D(12),
            ksef_number=KSEF_NUMBER,
            buyer_country="DE",
            buyer_tax_id="284719356",
        )
        record = self._issued(3)
        Invoice.objects.filter(pk=record.pk).update(buyer_country="DE", buyer_tax_id="DE284719356")

        rows = self._document().findall(f"{{{jpk.NAMESPACE}}}EWPWiersz")

        assert [
            (row.find(f"{{{jpk.NAMESPACE}}}K_6").text, row.find(f"{{{jpk.NAMESPACE}}}K_7").text) for row in rows
        ] == [("DE", "284719356"), ("DE", "284719356")]

    def test_a_negative_difference_is_rendered_with_its_minus(self) -> None:
        record = self._issued(3, mid="4.0000")
        self._paid(record, datetime.date(YEAR, 5, 20), "3.9000")

        rows = self._document().findall(f"{{{jpk.NAMESPACE}}}EWPWiersz")

        assert rows[1].find(f"{{{jpk.NAMESPACE}}}K_8").text == "-1000.00"
        assert rows[1].find(f"{{{jpk.NAMESPACE}}}K_10").text == ewidencja.EXCHANGE_DIFFERENCE_NOTE

    def test_a_year_holding_both_kinds_of_entry_validates(self) -> None:
        """An invoice and the difference on its receivable."""
        record = self._issued(3, mid="4.0000")
        self._paid(record, datetime.date(YEAR, 5, 20), "4.1000")

        jpk.validate(jpk.render(ewidencja.register(self.seller, YEAR), produced_at=PRODUCED_AT))

    def test_the_same_year_renders_to_the_same_bytes_twice(self) -> None:
        """The timestamp is passed in, so nothing about the file wanders between renders."""
        self._issued(3)
        register = ewidencja.register(self.seller, YEAR)

        assert jpk.render(register, produced_at=PRODUCED_AT) == jpk.render(register, produced_at=PRODUCED_AT)


class SchemaTests(TestCase):
    """A year carrying every field JPK_EWP(4) has for it, against the stored schema.

    The register is built by hand rather than out of the database, so every optional field of
    an invoice row can be filled in at once. The network is refused: the schema and what it
    imports are read from their stored copies, and the Ministry serves them to Polish
    addresses alone.
    """

    def test_a_rendered_year_validates_with_the_network_refused(self) -> None:
        seller = Seller(
            name="Sarniecki Software",
            nip="5206611611",
            first_name="Tomasz",
            last_name="Sarniecki",
            date_of_birth=datetime.date(1985, 3, 14),
            kod_urzedu="0225",
        )
        # Both kinds of entry in one document: an invoice with every optional field filled in,
        # and a negative exchange difference beside it.
        register = ewidencja.Year(
            seller=seller,
            year=YEAR,
            entries=(
                ewidencja.Entry(
                    position=1,
                    entered_on=datetime.date(YEAR, 4, 3),
                    revenue_date=datetime.date(YEAR, 3, 31),
                    document="202503-1",
                    amount=D("40000.00"),
                    rate=RYCZALT_RATE,
                    kind=ewidencja.EntryKind.INVOICE,
                    ksef_number=KSEF_NUMBER,
                    counterparty_country="CH",
                    counterparty_tax_id="CHE-123.456.789",
                ),
                ewidencja.Entry(
                    position=2,
                    entered_on=datetime.date(YEAR, 5, 20),
                    revenue_date=datetime.date(YEAR, 5, 20),
                    document="202503-1",
                    amount=D("-1000.00"),
                    rate=RYCZALT_RATE,
                    kind=ewidencja.EntryKind.DIFFERENCE,
                    note=ewidencja.EXCHANGE_DIFFERENCE_NOTE,
                ),
            ),
            social_paid=D("0.00"),
            health_paid=D("0.00"),
        )

        xml = jpk.render(register, produced_at=PRODUCED_AT)

        with no_network():
            jpk.validate(xml)


class UnfilableTests(TaxpayerTestCase):
    """What is refused by name rather than as a schema violation nobody can read."""

    def test_a_year_with_no_entries_has_no_file(self) -> None:
        """LiczbaWierszy must be greater than zero, so an empty year cannot be expressed."""
        register = ewidencja.register(self.seller, YEAR)

        with pytest.raises(jpk.UnfilableError, match=f"No invoices in the register for {YEAR}"):
            jpk.render(register, produced_at=PRODUCED_AT)

    def test_a_taxpayer_missing_its_identity_is_refused_with_the_list(self) -> None:
        self._issued(3)
        self.seller.first_name = ""
        self.seller.kod_urzedu = ""
        self.seller.save()

        register = ewidencja.register(self.seller, YEAR)

        with pytest.raises(jpk.UnfilableError, match="Enter the seller's first name and tax office"):
            jpk.render(register, produced_at=PRODUCED_AT)

    def test_a_rate_the_schema_cannot_state_is_refused(self) -> None:
        """Art. 12 ust. 1 sets ten rates and K_9's dictionary holds nine of them."""
        self.contract.ryczalt_rate = D("2.00")
        self.contract.save()
        self._issued(3)

        register = ewidencja.register(self.seller, YEAR)

        with pytest.raises(jpk.UnfilableError, match="does not accept revenue at 2%"):
            jpk.render(register, produced_at=PRODUCED_AT)


class OwnershipTests(TaxpayerTestCase):
    def test_another_users_register_is_not_reachable(self) -> None:
        self._issued(3)
        other = User.objects.create_user(username="stranger")
        self.client.force_login(other)

        assert self.client.get(reverse("ewidencja", kwargs={"pk": self.seller.pk, "year": YEAR})).status_code == 404


class PageTests(TaxpayerTestCase):
    def _page(self, year: int = YEAR):  # noqa: ANN202
        return self.client.get(reverse("ewidencja", kwargs={"pk": self.seller.pk, "year": year}))

    def test_the_register_is_shown_with_its_total(self) -> None:
        self._issued(3)

        response = self._page()

        self.assertContains(response, "Ewidencja przychodów")
        self.assertContains(response, money(D("40000.00")))

    def test_the_completeness_caveat_is_stated_rather_than_implied(self) -> None:
        """The file has to cover all revenue, and nothing here can tell whether it does: the
        card's mark says so, and the guide's section says more."""
        self._issued(3)

        response = self._page()

        self.assertContains(response, "issued here, and the entries you add.")
        self.assertContains(response, "/guide/taxes/#register")

    def test_entries_are_listed_newest_first_each_keeping_its_number(self) -> None:
        """Lp. runs with the register, oldest first, so the newest entry carries the highest."""
        self._issued(3)
        self._issued(4)

        body = self._page().content.decode()

        assert body.index(">2</td>") < body.index(">1</td>")

    def test_an_entry_leads_to_the_invoice_it_is_based_on(self) -> None:
        record = self._issued(3)

        self.assertContains(self._page(), reverse("invoice_detail", kwargs={"pk": record.pk}))

    def test_an_entry_made_in_another_year_says_which(self) -> None:
        """December's invoice is entered in January, in December's year's register."""
        self._issued(12)
        Invoice.objects.update(issue_date=datetime.date(YEAR + 1, 1, 5))

        response = self._page()

        self.assertContains(response, f"5 Jan {YEAR + 1}")
        self.assertContains(response, ">31 Dec</td>")

    def test_an_invoice_with_no_figure_is_named_on_the_page(self) -> None:
        record = store_invoice(self.contract, month=month(3))
        Invoice.objects.filter(pk=record.pk).update(state=Invoice.State.ISSUED)

        response = self._page()

        self.assertContains(response, "No PLN figure yet")
        self.assertContains(response, record.number)

    def test_the_page_carries_the_register_and_nothing_else(self) -> None:
        """The register is the obligation art. 15 requires to be kept, and this page is that
        rather than a place the year's other figures are also kept. What the year comes to is
        read on the year's own page, so neither the annual figures nor the contributions that
        deduct against them are repeated here."""
        self._issued(3)
        ContributionPayment.objects.create(
            seller=self.seller, paid_on=datetime.date(YEAR, 4, 20), social=D("1600.00"), health=D("900.00")
        )

        response = self._page()

        self.assertContains(response, "Suma przychodów")
        self.assertNotContains(response, f"PIT-28 for {YEAR}")
        self.assertNotContains(response, "Podstawa")
        self.assertNotContains(response, "ZUS paid in")

    def test_the_years_with_something_in_them_are_offered(self) -> None:
        self._issued(3)

        self.assertContains(self._page(), reverse("ewidencja", kwargs={"pk": self.seller.pk, "year": YEAR}))

    def _second_taxpayer(self) -> Seller:
        return Seller.objects.create(
            user=self.user,
            name="Second",
            address="ul. Druga 2",
            country="PL",
            invoicing_enabled=True,
            taxes_enabled=True,
        )

    def test_a_seller_that_has_issued_nothing_is_still_offered_it(self) -> None:
        """These are obligations rather than reports of one, so they are somewhere to go before
        there is anything in them. A page that appears only once it has content cannot be found
        by anyone wondering whether it exists."""
        second = self._second_taxpayer()

        response = self.client.get(reverse("ewidencja", kwargs={"pk": second.pk, "year": TODAY.year}))

        self.assertContains(response, f"Nothing entered for {TODAY.year}.")

    def test_the_seller_list_leads_to_no_tax_year(self) -> None:
        """Taxes in the sidebar goes to a year, and the seller is chosen beside it, so a row
        repeats nothing."""
        self._second_taxpayer()

        response = self.client.get(reverse("seller_list"))

        self.assertNotContains(response, reverse("obligations", kwargs={"pk": self.seller.pk, "year": TODAY.year}))
