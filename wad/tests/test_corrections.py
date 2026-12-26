"""Correction invoices: drawing one up, what it does to the register, and what it says.

A korekta is the only way to unwind an invoice already issued, so what these tests hold it to
is the two things that follow from issuing one: the document says what it corrects and by how
much, and the revenue moves in the month the corrected invoice earned it.
"""

from __future__ import annotations

import datetime
import decimal
import html
import itertools
from unittest import mock

import pytest
from django.contrib.auth.models import User
from django.urls import reverse

from wad import ewidencja, views
from wad.drafting import MAX_LINES
from wad.invoicing import refresh_drafts
from wad.ksef.submission import InvoiceStateError, claim_for_sending
from wad.models import RYCZALT_RATE, Invoice, InvoiceLine
from wad.tests.factories import issue_outside_ksef, seal_token, store_invoice
from wad.tests.http import NBP_API
from wad.tests.pages import refused
from wad.tests.taxpayer import TODAY, YEAR, TaxpayerTestCase, last_day, month

D = decimal.Decimal

REASON = "Day count corrected to the days worked"


class CorrectionTestCase(TaxpayerTestCase):
    """A taxpayer with one issued invoice, and the ways a correction of it is drawn up."""

    def setUp(self) -> None:
        super().setUp()

        # A buyer with no tax number, as one invoiced outside KSeF before it was asked about has.
        self.buyer.tax_id = ""
        self.buyer.save()

    def _correct(self, record: Invoice, **overrides: object):  # noqa: ANN202
        """Post a correction of an issued invoice, as its page's form does."""
        payload: dict[str, object] = {
            "reason": REASON,
            # Which of the two art. 14 ust. 1m dates apart it is. A mistake unless a test says
            # otherwise, that being the correction most of these are about.
            "cause": Invoice.CorrectionCause.MISTAKE,
            # The position of the corrected line each row restates, which the form submits
            # with the row rather than leaving to be counted off it.
            "position": ["1"],
            "description": ["Software development services"],
            "days": ["8"],
            "rate": ["1000.00"],
        }
        payload.update(overrides)

        return self.client.post(reverse("invoice_correct", kwargs={"pk": record.pk}), payload)

    def _correction_of(self, record: Invoice, **overrides: object) -> Invoice:
        """The correction that posting one produced, which the response redirects to."""
        response = self._correct(record, **overrides)

        assert response.status_code == 302, response.content
        return Invoice.objects.get(corrects=record)

    def _issue(self, record: Invoice) -> Invoice:
        """Issue a document outside KSeF, as this contract's are."""
        issue_outside_ksef(record)

        return record


class DrawingUpTests(CorrectionTestCase):
    def test_a_correction_is_a_draft_against_the_invoice_it_corrects(self) -> None:
        invoice = self._issued(3, days="10")

        correction = self._correction_of(invoice)

        assert correction.state == Invoice.State.DRAFT
        assert correction.corrects == invoice
        assert correction.is_correction
        assert correction.correction_reason == REASON

    def test_a_description_too_long_is_refused(self) -> None:
        response = self._correct(self._issued(3), description=["9" * 513])

        self.assertContains(response, "Description must be at most 512 characters.")
        assert not Invoice.objects.filter(corrects__isnull=False).exists()

    def _rows(self, count: int) -> dict[str, object]:
        """The form's columns for so many lines."""
        return {
            "position": [str(position) for position in range(1, count + 1)],
            "description": ["Hosting"] * count,
            "days": ["1"] * count,
            "rate": ["10.00"] * count,
        }

    def test_a_correction_has_at_most_as_many_lines_as_an_invoice(self) -> None:
        invoice = self._issued(3)

        self.assertContains(self._correct(invoice, **self._rows(MAX_LINES + 1)), "An invoice can have up to 100 lines.")
        assert not Invoice.objects.filter(corrects__isnull=False).exists()

        assert self._correction_of(invoice, **self._rows(MAX_LINES)).lines.count() == MAX_LINES

    def test_an_invoice_stored_with_more_lines_is_corrected_whole(self) -> None:
        invoice = self._issued(3)
        InvoiceLine.objects.bulk_create(
            InvoiceLine(invoice=invoice, position=position, description="Hosting", quantity=2, unit_net_price=10)
            for position in range(2, MAX_LINES + 2)
        )

        assert self._correction_of(invoice, **self._rows(MAX_LINES + 1)).lines.count() == MAX_LINES + 1

    def test_a_position_that_is_no_number_is_refused(self) -> None:
        """A superscript digit is a digit to `str.isdigit` and no number to `int`, which takes no
        number of 5,000 digits either."""
        invoice = self._issued(3)

        for position in ("²", "9" * 5000, "9" * 30):
            with self.subTest(position[:5]):
                self.assertContains(
                    self._correct(invoice, position=[position], withdraw=[position]), "not in the expected shape"
                )

        assert self._correction_of(invoice, withdraw=["²"]).lines.count() == 1

    def test_it_carries_the_corrected_invoice_s_period_parties_and_rate(self) -> None:
        """A korekta names the same two parties and bills the same period as what it corrects."""
        invoice = self._issued(3)

        correction = self._correction_of(invoice)

        assert correction.period_start == invoice.period_start
        assert correction.period_end == invoice.period_end
        assert correction.currency == invoice.currency
        assert correction.buyer_name == invoice.buyer_name
        assert correction.seller_nip == invoice.seller_nip
        assert correction.ryczalt_rate == RYCZALT_RATE

    def test_an_invoice_issued_without_an_account_is_corrected_as_it_was(self) -> None:
        """The correction states the account the invoice did, which its form cannot change, so the
        account an invoice issued before one was asked for lacks does not hold the correction up."""
        invoice = self._issued(3)
        Invoice.objects.filter(pk=invoice.pk).update(account_holder="", iban="")

        correction = self._issue(self._correction_of(invoice))

        assert correction.is_issued
        assert correction.iban == ""

    def test_a_correction_bringing_a_line_down_to_0_is_issued(self) -> None:
        """Lowering a charge to nothing is one of the things a correction is for, so the price of
        0 that holds an invoice back does not hold a correction back."""
        invoice = self._issued(3)

        correction = self._issue(self._correction_of(invoice, rate=["0"]))

        assert correction.is_issued
        assert [line.unit_net_price for line in correction.lines.all()] == [0]

    def test_a_draft_correction_keeps_the_parties_when_one_is_saved(self) -> None:
        """It restates the corrected invoice, so saving a party leaves it naming them as that did."""
        invoice = self._issued(3)
        correction = self._correction_of(invoice)

        response = self.client.post(
            reverse("buyer_edit", kwargs={"pk": self.buyer.pk}),
            {"name": "Renamed AG", "address": "Paradeplatz 8, 8001 Zurich", "country": "CH", "type": "business"},
        )

        assert response.status_code == 302
        correction.refresh_from_db()
        assert correction.buyer_name == invoice.buyer_name
        assert correction.buyer_address == invoice.buyer_address

    def test_it_is_dated_today_and_numbered_in_the_corrected_month(self) -> None:
        """The number belongs to the invoice's month; the date is the day it was drawn up."""
        invoice = self._issued(3)

        correction = self._correction_of(invoice)

        assert correction.issue_date == TODAY
        assert invoice.number == f"{YEAR}03-1"
        assert correction.number == f"{YEAR}03-KOR-2"

    def test_the_payment_terms_of_the_corrected_invoice_are_kept(self) -> None:
        """A correction adding to an invoice has to say by when the addition is payable."""
        invoice = self._issued(3)
        Invoice.objects.filter(pk=invoice.pk).update(due_date=invoice.issue_date + datetime.timedelta(days=30))
        invoice.refresh_from_db()

        correction = self._correction_of(invoice)

        assert correction.due_date == TODAY + datetime.timedelta(days=30)

    def test_an_invoice_that_was_never_issued_cannot_be_corrected(self) -> None:
        """A draft is still its author's to rewrite, so there is nothing anybody else holds."""
        self._rate(last_day(3), "4.0000")
        draft = Invoice.objects.create(
            contract=self.contract,
            user=self.user,
            number="draft-1",
            issue_date=TODAY,
            currency="CHF",
            period_start=month(3),
            period_end=last_day(3),
        )

        response = self._correct(draft)

        assert refused(response, to=reverse("invoice_detail", kwargs={"pk": draft.pk})) == (
            "Not corrected: invoice draft-1 is a draft."
        )

    def test_a_second_correction_of_the_same_invoice_is_refused(self) -> None:
        """Two drawn up against the same state would each undo the other's arithmetic."""
        invoice = self._issued(3)
        first = self._correction_of(invoice)
        self._issue(first)

        response = self._correct(invoice)

        said = refused(response, to=reverse("invoice_detail", kwargs={"pk": invoice.pk}))
        assert first.number in said
        assert "Correct that correction instead" in said

    def test_a_correction_still_being_drafted_blocks_another(self) -> None:
        invoice = self._issued(3)
        draft = self._correction_of(invoice)

        response = self._correct(invoice)

        assert refused(response, to=reverse("invoice_detail", kwargs={"pk": invoice.pk})) == (
            f"Not corrected: correction {draft.number} is not issued yet. Issue or delete it first."
        )

    def test_a_correction_being_sent_blocks_another(self) -> None:
        """One in flight can be neither issued nor deleted, so the refusal says where it is."""
        invoice = self._issued(3)
        sending = self._correction_of(invoice)
        Invoice.objects.filter(pk=sending.pk).update(state=Invoice.State.SENDING)

        response = self._correct(invoice)

        assert refused(response, to=reverse("invoice_detail", kwargs={"pk": invoice.pk})) == (
            f"Not corrected: correction {sending.number} is being sent to KSeF."
        )

    def test_a_correction_of_a_correction_starts_from_what_the_first_one_left(self) -> None:
        invoice = self._issued(3, days="10")
        first = self._issue(self._correction_of(invoice))

        second = self._correction_of(first, days=["6"])

        assert second.corrects == first
        assert second.original == invoice
        assert second.difference == D("-2000.00")

    def test_a_correction_that_changes_nothing_is_refused(self) -> None:
        invoice = self._issued(3, days="10")

        response = self._correct(invoice, days=["10"])

        assert response.status_code == 200
        assert b"Nothing changed. Change or withdraw a line." in response.content

    def test_a_correction_of_a_description_alone_is_drawn_up(self) -> None:
        correction = self._correction_of(self._issued(3, days="10"), description=["Consulting"], days=["10"])

        assert (correction.difference, correction.revenue_pln) == (D(0), D(0))

    def test_a_correction_of_quantity_and_price_with_the_same_total_is_drawn_up(self) -> None:
        correction = self._correction_of(self._issued(3, days="10"), days=["20"], rate=["500.00"])

        assert (correction.difference, correction.revenue_pln) == (D(0), D(0))

    def test_a_figure_with_more_decimals_than_an_invoice_takes_is_refused(self) -> None:
        invoice = self._issued(3)

        for field, typed, message in (
            ("days", "8.1234567", "Quantity can have at most 6 decimal places."),
            ("rate", "1000.005", "Price can have at most 2 decimal places."),
        ):
            with self.subTest(field):
                self.assertContains(self._correct(invoice, **{field: [typed]}), message)

        assert not Invoice.objects.filter(corrects__isnull=False).exists()

    def test_a_correction_submitted_twice_at_once_is_stored_once(self) -> None:
        """The second passes the check of the page before the first is stored, and is refused under
        the write lock."""
        invoice = self._issued(3)
        self._correct(invoice)
        check = views._correctable

        with mock.patch.object(views, "_correctable", side_effect=["", check(invoice)]):
            response = self._correct(invoice)

        assert "is not issued yet" in refused(response, to=reverse("invoice_detail", kwargs={"pk": invoice.pk}))
        assert Invoice.objects.filter(corrects=invoice).count() == 1

    def test_a_refused_correction_leaves_no_row_and_spends_no_number(self) -> None:
        """A number spent on a document nobody drew up is a gap with nothing to explain it."""
        invoice = self._issued(3, days="10")

        self._correct(invoice, days=["10"])

        assert not Invoice.objects.filter(corrects=invoice).exists()
        assert self._correction_of(invoice).number == f"{YEAR}03-KOR-2"

    def test_a_correction_has_to_say_why(self) -> None:
        invoice = self._issued(3)

        response = self._correct(invoice, reason="")

        assert response.status_code == 200
        assert b"Enter the reason." in response.content

    def test_a_reason_too_long_for_the_schema_is_refused_before_it_is_stored(self) -> None:
        """Refused while it can still be shortened, rather than at send time by the schema."""
        invoice = self._issued(3)

        response = self._correct(invoice, reason="x" * 257)

        assert response.status_code == 200
        assert b"Reason must be at most 256 characters." in response.content
        assert not Invoice.objects.filter(corrects=invoice).exists()

    def test_a_line_billed_for_nothing_is_refused(self) -> None:
        """FA(3) refuses a quantity of zero, and a line at no price was still supplied."""
        invoice = self._issued(3)

        response = self._correct(invoice, days=["0"])

        assert response.status_code == 200
        assert b"Quantity must be more than 0. To remove a line, tick Withdraw." in response.content

    def test_somebody_else_cannot_correct_this_invoice(self) -> None:
        invoice = self._issued(3)
        self.client.force_login(User.objects.create_user(username="stranger"))

        assert self.client.post(reverse("invoice_correct", kwargs={"pk": invoice.pk})).status_code == 404


class DifferenceTests(CorrectionTestCase):
    """What a correction states, which is the difference between the two states."""

    def test_a_reduction_is_a_negative_difference(self) -> None:
        invoice = self._issued(3, days="10")

        correction = self._correction_of(invoice, days=["8"])

        assert invoice.net_total == D("10000.00")
        assert correction.net_total == D("8000.00")
        assert correction.difference == D("-2000.00")

    def test_an_increase_is_a_positive_difference(self) -> None:
        invoice = self._issued(3, days="10")

        correction = self._correction_of(invoice, days=["12"])

        assert correction.difference == D("2000.00")

    def test_withdrawing_every_line_unwinds_the_invoice(self) -> None:
        """The state after is empty, and the difference is the whole of what was billed."""
        invoice = self._issued(3, days="10")

        correction = self._correction_of(invoice, withdraw=["1"])

        assert correction.lines.count() == 0
        assert correction.net_total == D(0)
        assert correction.difference == D("-10000.00")

    def test_a_kept_line_keeps_the_position_it_corrects(self) -> None:
        """Which is what lets the form put a correction back beside what it corrects."""
        invoice = self._issued(3, days="10")

        correction = self._correction_of(
            invoice,
            position=["1", "2"],
            description=["Software development services", "Out of hours support"],
            days=["8", "2"],
            rate=["1000.00", "500.00"],
            withdraw=["1"],
        )

        stored = correction.lines.all()

        assert [(line.position, line.description) for line in stored] == [(2, "Out of hours support")]

    def test_positions_with_a_gap_in_them_are_kept_rather_than_renumbered(self) -> None:
        """A correction of a correction is drawn up against a document that has already had a
        line taken off it, so its rows no longer number 1..n. The position each row restates is
        submitted with the row: counted off the form instead, the middle row here would come
        back as position 2 and restate the figures of a line it does not correct."""
        invoice = self._issued(3, days="10")

        correction = self._correction_of(
            invoice,
            position=["1", "3", "7"],
            description=["First", "Third", "Seventh"],
            days=["8", "2", "1"],
            rate=["1000.00", "500.00", "250.00"],
            withdraw=["3"],
        )

        stored = correction.lines.all()

        assert [(line.position, line.description) for line in stored] == [(1, "First"), (7, "Seventh")]


class RevenueTests(CorrectionTestCase):
    """The PLN figure a correction carries, which is the difference at the invoice's own rate."""

    def test_the_difference_is_converted_at_the_corrected_invoice_s_rate(self) -> None:
        invoice = self._issued(3, days="10", mid="4.0000")

        correction = self._correction_of(invoice, days=["8"])

        assert invoice.revenue_pln == D("40000.00")
        assert correction.revenue_pln == D("-8000.00")
        assert correction.revenue_rate == D("4.0000")
        assert correction.revenue_rate_table == invoice.revenue_rate_table
        assert correction.revenue_rate_date == invoice.revenue_rate_date

    def test_no_rate_is_looked_up_for_a_correction(self) -> None:
        """It restates revenue already converted, so NBP has nothing left to be asked."""
        invoice = self._issued(3, days="10", mid="4.0000")
        self.publisher.unreachable(NBP_API)

        correction = self._correction_of(invoice, days=["8"])

        assert correction.revenue_pln == D("-8000.00")

    def test_unwinding_an_invoice_leaves_the_year_where_it_started(self) -> None:
        """Which only holds while both documents are converted at the same rate."""
        invoice = self._issued(3, days="10", mid="4.0000")
        correction = self._correction_of(invoice, withdraw=["1"])
        self._issue(correction)

        assert correction.revenue_pln == -invoice.revenue_pln  # ty: ignore[unsupported-operator]
        assert ewidencja.register(self.seller, YEAR).revenue == D(0)

    def test_cancelling_an_invoice_in_two_corrections_leaves_nothing(self) -> None:
        """10.00 at 4.3333 is 43.33, and its two halves are 21.67 each once rounded."""
        self._rate(last_day(3), "4.3333")
        invoice = store_invoice(self.contract, month=month(3), lines=[("Work", D(1), D("10.00"))])
        Invoice.objects.filter(pk=invoice.pk).update(state=Invoice.State.ISSUED)

        first = self._issue(self._correction_of(invoice, days=["1"], rate=["5.00"]))
        self._issue(self._correction_of(first, withdraw=["1"]))

        assert ewidencja.register(self.seller, YEAR).revenue == D(0)

    def test_a_correction_of_a_description_books_nothing_where_a_grosz_was_left_over(self) -> None:
        """Corrections once converted each on its own: 10.00 cut to 5.00 at 4.3333 was booked at
        -21.67, a grosz off what 5.00 comes to."""
        self._rate(last_day(3), "4.3333")
        invoice = store_invoice(self.contract, month=month(3), lines=[("Work", D(1), D("10.00"))])
        Invoice.objects.filter(pk=invoice.pk).update(state=Invoice.State.ISSUED)
        first = self._issue(self._correction_of(invoice, days=["1"], rate=["5.00"]))
        Invoice.objects.filter(pk=first.pk).update(revenue_pln=D("-21.67"))

        second = self._correction_of(first, description=["Consulting"], days=["1"], rate=["5.00"])

        assert second.revenue_pln == D(0)

    def test_a_correction_takes_the_rate_of_the_document_it_corrects(self) -> None:
        """Not the contract's, which may have moved onto another rate since."""
        invoice = self._issued(3)
        self.contract.ryczalt_rate = D("8.50")
        self.contract.save()

        correction = self._correction_of(invoice, days=["8"])

        assert correction.ryczalt_rate == RYCZALT_RATE


class RegisterTests(CorrectionTestCase):
    """What a correction does to the ewidencja przychodów."""

    def test_an_issued_correction_is_an_entry_in_the_corrected_month(self) -> None:
        invoice = self._issued(3, days="10", mid="4.0000")
        correction = self._issue(self._correction_of(invoice, days=["8"]))

        entries = ewidencja.register(self.seller, YEAR).entries

        assert [entry.document for entry in entries] == [invoice.number, correction.number]
        assert [entry.revenue_date for entry in entries] == [last_day(3), last_day(3)]
        assert [entry.amount for entry in entries] == [D("40000.00"), D("-8000.00")]
        assert [entry.rate for entry in entries] == [RYCZALT_RATE, RYCZALT_RATE]

    def test_the_entry_names_the_invoice_it_restates(self) -> None:
        """K_4 is the correction's own number, so what ties the two rows together is the note."""
        invoice = self._issued(3, days="10")
        correction = self._issue(self._correction_of(invoice, days=["8"]))

        entry = ewidencja.register(self.seller, YEAR).entries[1]

        assert entry.document == correction.number
        assert entry.note == f"Korekta faktury {invoice.number}: Software development services"
        assert entry.entered_on == correction.issue_date

    def test_the_entry_is_a_correction(self) -> None:
        """Its kind, which a month page names it by, and which its K_4 alone would leave an invoice."""
        invoice = self._issued(3, days="10")
        correction = self._issue(self._correction_of(invoice, days=["8"]))

        entry = ewidencja.register(self.seller, YEAR).entries[1]

        assert (entry.kind, entry.document) == (ewidencja.EntryKind.CORRECTION, correction.number)

    def test_the_entry_names_the_services_as_the_correction_restates_them(self) -> None:
        """A renamed service is recorded under the name the correction gives it, which art. 109
        ust. 3a asks the register to hold and the invoice's own row does not."""
        invoice = self._issued(3, days="10")
        self._issue(self._correction_of(invoice, description=["Software consulting services"]))

        entry = ewidencja.register(self.seller, YEAR).entries[1]

        assert entry.note == f"Korekta faktury {invoice.number}: Software consulting services"

    def test_a_draft_correction_is_not_in_the_register(self) -> None:
        """A document nobody holds has restated nothing."""
        invoice = self._issued(3, days="10", mid="4.0000")
        self._correction_of(invoice, days=["8"])

        register = ewidencja.register(self.seller, YEAR)

        assert len(register.entries) == 1
        assert register.revenue == D("40000.00")

    def test_the_year_s_revenue_follows_the_correction(self) -> None:
        invoice = self._issued(3, days="10", mid="4.0000")
        self._issue(self._correction_of(invoice, days=["8"]))

        assert ewidencja.register(self.seller, YEAR).revenue == D("32000.00")

    def test_a_correction_of_a_correction_is_a_third_entry(self) -> None:
        invoice = self._issued(3, days="10", mid="4.0000")
        first = self._issue(self._correction_of(invoice, days=["8"]))
        self._issue(self._correction_of(first, days=["6"]))

        register = ewidencja.register(self.seller, YEAR)

        assert [entry.amount for entry in register.entries] == [
            D("40000.00"),
            D("-8000.00"),
            D("-8000.00"),
        ]
        assert register.revenue == D("24000.00")


class LaterEventTests(CorrectionTestCase):
    """Art. 14 ust. 1m: a correction caused by something that happened after the invoice.

    Not a restatement of what the month should have said, but revenue of the month the korekta
    was issued in - a discount agreed since, work returned or refused. The month it lands in is
    the whole of what separates it from a correction of a mistake.
    """

    LATER_EVENT = Invoice.CorrectionCause.LATER_EVENT

    def _dated(self, correction: Invoice, day: datetime.date) -> Invoice:
        """Move an issued correction's date, which is the one thing no request can do.

        A correction is dated the day it is drawn up, so a test about one issued months after
        the invoice would otherwise have to wait for the months to pass.
        """
        Invoice.objects.filter(pk=correction.pk).update(issue_date=day)
        correction.refresh_from_db()

        return correction

    def test_it_is_entered_in_the_month_it_was_issued_in(self) -> None:
        invoice = self._issued(3, days="10", mid="4.0000")
        correction = self._dated(
            self._issue(self._correction_of(invoice, days=["8"], cause=self.LATER_EVENT)), month(9)
        )

        entries = ewidencja.register(self.seller, YEAR).entries

        assert [entry.document for entry in entries] == [invoice.number, correction.number]
        assert [entry.revenue_date for entry in entries] == [last_day(3), month(9)]
        assert [entry.amount for entry in entries] == [D("40000.00"), D("-8000.00")]

    def test_a_correction_of_a_mistake_stays_in_the_month_the_invoice_earned_it(self) -> None:
        """The same correction issued for the other reason, to hold the two apart."""
        invoice = self._issued(3, days="10", mid="4.0000")
        correction = self._dated(self._issue(self._correction_of(invoice, days=["8"])), month(9))

        assert correction.revenue_date == last_day(3)
        assert [entry.revenue_date for entry in ewidencja.register(self.seller, YEAR).entries] == [
            last_day(3),
            last_day(3),
        ]

    def test_it_lands_in_the_year_it_was_issued_in(self) -> None:
        """The invoice's year keeps what the invoice earned, and the difference is revenue of
        the year the korekta was issued in - which is a year of its own to file."""
        invoice = self._issued(3, days="10", mid="4.0000")
        correction = self._issue(self._correction_of(invoice, days=["8"], cause=self.LATER_EVENT))

        earned = ewidencja.register(self.seller, YEAR)
        issued_in = ewidencja.register(self.seller, TODAY.year)

        assert correction.revenue_date == TODAY
        assert [entry.document for entry in earned.entries] == [invoice.number]
        assert earned.revenue == D("40000.00")
        assert [entry.document for entry in issued_in.entries] == [correction.number]
        assert issued_in.revenue == D("-8000.00")
        assert TODAY.year in ewidencja.years(self.seller)

    def test_it_is_still_converted_at_the_corrected_invoice_s_rate(self) -> None:
        """The month it lands in is a question about the date. What the difference comes to is
        the same restatement of the same invoice, so no rate of its own is looked up."""
        invoice = self._issued(3, days="10", mid="4.0000")
        self.publisher.unreachable(NBP_API)

        correction = self._correction_of(invoice, days=["8"], cause=self.LATER_EVENT)

        assert correction.revenue_pln == D("-8000.00")
        assert correction.revenue_rate == D("4.0000")

    def test_correcting_one_goes_back_to_the_month_it_landed_in(self) -> None:
        """A korekta of a korekta restates what the first one booked, so a mistake in one that
        followed a later event is put right in that one's month rather than the invoice's."""
        invoice = self._issued(3, days="10", mid="4.0000")
        first = self._dated(self._issue(self._correction_of(invoice, days=["8"], cause=self.LATER_EVENT)), month(9))

        second = self._issue(self._correction_of(first, days=["7"]))

        assert second.revenue_date == month(9)
        assert [entry.revenue_date for entry in ewidencja.register(self.seller, YEAR).entries] == [
            last_day(3),
            month(9),
            month(9),
        ]

    def test_a_correction_has_to_say_what_brought_it_about(self) -> None:
        """It decides which month is settled again, and nothing else on the document says it."""
        invoice = self._issued(3)

        response = self._correct(invoice, cause="")

        assert response.status_code == 200
        assert b"Choose a cause." in response.content
        assert not Invoice.objects.filter(corrects=invoice).exists()

    def test_a_cause_that_is_neither_is_refused(self) -> None:
        """The two are the two the provision names, so a third is not an answer to the question."""
        invoice = self._issued(3)

        response = self._correct(invoice, cause="whenever")

        assert response.status_code == 200
        assert not Invoice.objects.filter(corrects=invoice).exists()

    def test_reopening_a_draft_shows_the_cause_it_was_saved_with(self) -> None:
        """Saving the form again is what a reopened draft does, so an answer it does not show
        is an answer about to be lost."""
        invoice = self._issued(3)
        correction = self._correction_of(invoice, cause=self.LATER_EVENT)

        response = self.client.get(reverse("correction_edit", kwargs={"pk": correction.pk}))

        assert response.context["cause"] == self.LATER_EVENT
        assert "checked" in self._radio(response, self.LATER_EVENT)
        assert "checked" not in self._radio(response, Invoice.CorrectionCause.MISTAKE)

    def test_a_correction_being_drawn_up_has_neither_answer_chosen(self) -> None:
        """It decides which month is settled again, so it is answered rather than accepted."""
        invoice = self._issued(3)

        response = self.client.get(reverse("invoice_correct", kwargs={"pk": invoice.pk}))

        assert "checked" not in self._radio(response, self.LATER_EVENT)
        assert "checked" not in self._radio(response, Invoice.CorrectionCause.MISTAKE)

    def test_each_cause_says_which_month_it_counts_in(self) -> None:
        """A mistake counts in the corrected invoice's month, named; a later event in the month
        of the correction's issue date, which is the day it was last saved."""
        invoice = self._issued(3)

        page = self.client.get(reverse("invoice_correct", kwargs={"pk": invoice.pk})).content.decode()

        assert str(Invoice.CorrectionCause.MISTAKE.label) in page
        assert str(self.LATER_EVENT.label) in page
        assert f"Counts in March {YEAR}." in page
        assert "Counts in the month of its issue date, which is the day you last saved it." in page

    def test_a_mistake_in_a_correction_counts_in_the_month_that_correction_landed_in(self) -> None:
        """A correction caused by a later event landed in the month it was issued in, so putting
        a mistake on it right goes back to that month rather than to the invoice's period."""
        invoice = self._issued(3, days="10", mid="4.0000")
        correction = self._dated(
            self._issue(self._correction_of(invoice, days=["8"], cause=self.LATER_EVENT)), month(9)
        )

        page = self.client.get(reverse("invoice_correct", kwargs={"pk": correction.pk})).content.decode()

        assert f"Counts in September {YEAR}." in page
        assert f"Counts in March {YEAR}." not in page

    def _radio(self, response, cause: str) -> str:  # noqa: ANN001
        """The tag of the radio offering one cause, read out of the rendered form."""
        _, _, rest = response.content.decode().partition(f'value="{cause}"')

        return rest.partition(">")[0]


class PaymentTests(CorrectionTestCase):
    """What is paid is the invoice as corrected, which is what art. 24c measures against."""

    def test_the_payment_converts_the_corrected_amount(self) -> None:
        invoice = self._issued(3, days="10", mid="4.0000")
        self._issue(self._correction_of(invoice, days=["8"]))

        self._paid(invoice, datetime.date(YEAR, 5, 20), "4.1000")

        assert invoice.payment_pln == D("32800.00")
        assert invoice.revenue_after_corrections == D("32000.00")
        assert invoice.exchange_difference == D("800.00")

    def test_a_correction_issued_after_the_payment_restates_it(self) -> None:
        """Nothing else moves when a correction is issued, but what arrived was a payment of it."""
        invoice = self._issued(3, days="10", mid="4.0000")
        self._paid(invoice, datetime.date(YEAR, 5, 20), "4.1000")
        assert invoice.payment_pln == D("41000.00")

        self._issue(self._correction_of(invoice, days=["8"]))
        invoice.refresh_from_db()

        assert invoice.payment_pln == D("32800.00")
        assert invoice.exchange_difference == D("800.00")

    def test_a_correction_issued_while_nbp_is_unreachable_keeps_the_payment_s_conversion(self) -> None:
        invoice = self._issued(3, days="10", mid="4.0000")
        self._paid(invoice, datetime.date(YEAR, 5, 20), "4.1000")
        self.publisher.unreachable(NBP_API)

        self._issue(self._correction_of(invoice, days=["8"]))
        invoice.refresh_from_db()

        assert invoice.payment_pln == D("32800.00")
        assert invoice.exchange_difference == D("800.00")

    def test_the_exchange_difference_is_entered_once_for_the_invoice(self) -> None:
        """The correction has no payment of its own, so it gives rise to no difference."""
        invoice = self._issued(3, days="10", mid="4.0000")
        self._issue(self._correction_of(invoice, days=["8"]))
        self._paid(invoice, datetime.date(YEAR, 5, 20), "4.1000")

        entries = ewidencja.register(self.seller, YEAR).entries

        assert [entry.note for entry in entries].count(ewidencja.EXCHANGE_DIFFERENCE_NOTE) == 1
        assert entries[-1].amount == D("800.00")

    def test_a_payment_cannot_be_recorded_against_a_correction(self) -> None:
        invoice = self._issued(3, days="10")
        correction = self._issue(self._correction_of(invoice, days=["8"]))

        response = self.client.post(
            reverse("invoice_payment", kwargs={"pk": correction.pk}),
            {"paid_on": datetime.date(YEAR, 5, 20).isoformat()},
        )

        assert "record the payment against that invoice" in refused(
            response, to=reverse("invoice_detail", kwargs={"pk": correction.pk})
        )


class BuyerWithoutANumberTests(CorrectionTestCase):
    """A correction of an invoice issued outside KSeF before its buyer was asked about."""

    def setUp(self) -> None:
        super().setUp()
        seal_token(self.seller, "tok")

    def _answered(self, *, business: bool) -> None:
        """Say what the buyer is, as saving its form does."""
        self.buyer.is_business = business
        self.buyer.save()
        refresh_drafts(self.buyer)

    def _page(self, correction: Invoice) -> str:
        return self.client.get(reverse("invoice_detail", kwargs={"pk": correction.pk})).content.decode()

    def test_it_waits_for_the_answer_and_takes_it_when_given(self) -> None:
        invoice = self._issued(3)
        correction = self._correction_of(invoice)
        waiting = self._page(correction)

        self._answered(business=True)

        assert "Choose whether the buyer is a business or a private person." in waiting
        assert 'data-opens="send-dialog"' not in waiting
        assert 'data-opens="send-dialog"' in self._page(correction)
        invoice.refresh_from_db()
        assert invoice.buyer_is_business is None

    def test_it_takes_an_answer_given_before_it_was_drawn_up(self) -> None:
        """Without the VAT number a new invoice in the EU needs, as it restates the one issued."""
        self.buyer.country = "DE"
        self.buyer.save()
        invoice = self._issued(3)
        self._answered(business=True)

        assert 'data-opens="send-dialog"' in self._page(self._correction_of(invoice))

    def test_one_to_a_private_person_is_refused_before_it_is_drawn_up(self) -> None:
        """The invoice's page says how to correct it instead."""
        invoice = self._issued(3)
        self._answered(business=False)
        reason = (
            "nvoices to private persons can't be issued here. To correct this one, issue the correction "
            "elsewhere, then add it on the Register tab."
        )

        page = self._page(invoice)
        response = self.client.get(reverse("invoice_correct", kwargs={"pk": invoice.pk}))

        assert f"I{html.escape(reason)}" in page
        assert "Issue a correction" not in page
        assert refused(response, to=reverse("invoice_detail", kwargs={"pk": invoice.pk})) == f"Not corrected: i{reason}"

    def test_one_submitted_as_its_buyer_is_said_to_be_a_private_person_is_not_stored(self) -> None:
        """The page's check passed first, and the one under the write lock reads the buyer again."""
        invoice = self._issued(3)
        check = views._correctable

        def answered_after(record: Invoice) -> str:
            found = check(record)
            self._answered(business=False)
            return found

        with mock.patch.object(views, "_correctable", side_effect=answered_after):
            response = self._correct(invoice)

        assert "private persons" in refused(response, to=reverse("invoice_detail", kwargs={"pk": invoice.pk}))
        assert not Invoice.objects.filter(corrects=invoice).exists()

    def test_one_drawn_up_before_its_buyer_was_said_to_be_a_private_person_is_refused(self) -> None:
        correction = self._correction_of(self._issued(3))

        self._answered(business=False)
        page = self._page(correction)

        assert "Invoices to private persons can&#x27;t be issued here." in page
        assert 'data-opens="send-dialog"' not in page

    def test_one_already_rehearsed_is_not_sent_once_its_buyer_is_a_private_person(self) -> None:
        """Its bytes, kept, don't say what the buyer is."""
        invoice = self._issued(3)
        self._answered(business=True)
        correction = self._correction_of(invoice)
        Invoice.objects.filter(pk=correction.pk).update(xml=b"<frozen/>", xml_sha256="b" * 64)
        checked = Invoice.objects.get(pk=correction.pk)

        self._answered(business=False)

        assert "Invoices to private persons can&#x27;t be issued here." in self._page(correction)
        with pytest.raises(InvoiceStateError, match="Invoices to private persons can't be issued here"):
            claim_for_sending(checked)
        correction.refresh_from_db()
        assert bytes(correction.xml) == b"<frozen/>"  # ty: ignore[invalid-argument-type]

    def test_it_keeps_what_the_corrected_invoice_says(self) -> None:
        """Its buyer said to be something else since is still the party the invoice was issued to."""
        self._answered(business=True)
        correction = self._correction_of(self._issued(3))

        self._answered(business=False)

        correction.refresh_from_db()
        assert correction.buyer_is_business is True


class EditingTests(CorrectionTestCase):
    def test_a_draft_correction_is_reopened_in_its_own_form(self) -> None:
        """Not the month form, which bills a month a correction does not have."""
        invoice = self._issued(3, days="10")
        correction = self._correction_of(invoice, days=["8"])

        response = self.client.get(reverse("invoice_edit", kwargs={"pk": correction.pk}))

        assert response.status_code == 302
        assert response["Location"] == reverse("correction_edit", kwargs={"pk": correction.pk})

    def test_deleting_a_draft_correction_names_the_invoice_to_start_again_from(self) -> None:
        invoice = self._issued(3, days="10")
        correction = self._correction_of(invoice, days=["8"])

        response = self.client.get(reverse("invoice_detail", kwargs={"pk": correction.pk}))

        self.assertContains(response, f"You can create it again from invoice {invoice.number}.")

    def test_a_reopened_correction_is_headed_as_being_edited(self) -> None:
        invoice = self._issued(3, days="10")
        correction = self._correction_of(invoice, days=["8"])

        response = self.client.get(reverse("correction_edit", kwargs={"pk": correction.pk}))

        self.assertContains(response, f"Edit correction {correction.number}", count=2)

    def test_reopening_shows_what_the_correction_made_of_each_line(self) -> None:
        invoice = self._issued(3, days="10")
        correction = self._correction_of(invoice, days=["8"])

        response = self.client.get(reverse("correction_edit", kwargs={"pk": correction.pk}))

        assert response.status_code == 200
        assert response.context["lines"] == [
            {
                "position": 1,
                "description": "Software development services",
                "days": "8",
                "rate": "1000",
                "withdrawn": False,
            }
        ]
        assert response.context["reason"] == REASON

    def test_a_withdrawn_line_comes_back_ticked_so_it_can_be_put_back(self) -> None:
        invoice = self._issued(3, days="10")
        correction = self._correction_of(invoice, withdraw=["1"])

        response = self.client.get(reverse("correction_edit", kwargs={"pk": correction.pk}))

        assert response.context["lines"] == [
            {
                "position": 1,
                "description": "Software development services",
                "days": "10",
                "rate": "1000",
                "withdrawn": True,
            }
        ]

    def test_saving_again_keeps_the_number_and_the_row(self) -> None:
        invoice = self._issued(3, days="10")
        correction = self._correction_of(invoice, days=["8"])

        response = self.client.post(
            reverse("correction_edit", kwargs={"pk": correction.pk}),
            {
                "reason": "Rate corrected",
                "cause": Invoice.CorrectionCause.MISTAKE,
                "position": ["1"],
                "description": ["Software development services"],
                "days": ["9"],
                "rate": ["1000.00"],
            },
        )
        correction.refresh_from_db()

        assert response.status_code == 302
        assert Invoice.objects.filter(corrects=invoice).count() == 1
        assert correction.number == f"{YEAR}03-KOR-2"
        assert correction.correction_reason == "Rate corrected"
        assert correction.difference == D("-1000.00")
        assert correction.revenue_pln == D("-4000.00")

    def test_a_rejected_correction_saved_unchanged_keeps_its_frozen_xml(self) -> None:
        """It goes out again as the same bytes, as an ordinary invoice does. Changed, it does not."""
        invoice = self._issued(3, days="10")
        correction = self._correction_of(invoice, days=["8"])
        page = reverse("correction_edit", kwargs={"pk": correction.pk})
        typed = {
            "reason": REASON,
            "cause": correction.correction_cause,
            "position": ["1"],
            "description": ["Software development services"],
            "days": ["8"],
            "rate": ["1000.00"],
        }
        Invoice.objects.filter(pk=correction.pk).update(
            state=Invoice.State.REJECTED, error="500", xml=b"<Faktura/>", xml_sha256="digest"
        )

        self.client.post(page, typed)

        correction.refresh_from_db()
        assert (correction.state, correction.error) == (Invoice.State.DRAFT, "")
        assert correction.xml_sha256 == "digest"

        self.client.post(page, typed | {"days": ["9"]})

        correction.refresh_from_db()
        assert (correction.xml, correction.xml_sha256) == (None, "")

    def test_a_correction_issued_after_the_check_is_not_rewritten(self) -> None:
        """Another request issues it between the page's check and the save, which would
        otherwise rewrite an issued document and put it back to a draft."""
        invoice = self._issued(3, days="10")
        correction = self._correction_of(invoice, days=["8"])
        checks = itertools.count()

        def editable_then_issued() -> bool:
            if next(checks) == 0:
                Invoice.objects.filter(pk=correction.pk).update(state=Invoice.State.ISSUED)
                return True

            return Invoice.objects.get(pk=correction.pk).state in Invoice.EDITABLE_STATES

        with mock.patch.object(
            Invoice, "is_editable", new_callable=mock.PropertyMock, side_effect=editable_then_issued
        ):
            response = self.client.post(
                reverse("correction_edit", kwargs={"pk": correction.pk}),
                {
                    "reason": "Rate corrected",
                    "cause": Invoice.CorrectionCause.MISTAKE,
                    "position": ["1"],
                    "description": ["Software development services"],
                    "days": ["9"],
                    "rate": ["1000.00"],
                },
            )
        correction.refresh_from_db()

        assert f"Correction {correction.number} is already issued.".encode() in response.content
        assert correction.state == Invoice.State.ISSUED
        assert correction.correction_reason == REASON
        assert correction.difference == D("-2000.00")

    def test_an_issued_correction_cannot_be_changed(self) -> None:
        invoice = self._issued(3, days="10")
        correction = self._issue(self._correction_of(invoice, days=["8"]))

        response = self.client.get(reverse("correction_edit", kwargs={"pk": correction.pk}))

        assert (
            refused(response, to=reverse("invoice_detail", kwargs={"pk": correction.pk}))
            == f"Not editable: invoice {correction.number} is already issued."
        )

    def test_discarding_a_draft_correction_leaves_the_invoice_correctable(self) -> None:
        invoice = self._issued(3, days="10")
        correction = self._correction_of(invoice, days=["8"])

        self.client.post(reverse("invoice_delete", kwargs={"pk": correction.pk}))

        assert not Invoice.objects.filter(corrects=invoice).exists()
        assert self._correct(invoice, days=["8"]).status_code == 302

    def test_a_drafts_form_will_not_take_a_corrections_number(self) -> None:
        """Its number is in the month's series, and two documents numbered alike are one too many."""
        invoice = self._issued(3, days="10")
        correction = self._correction_of(invoice, days=["8"])
        draft = store_invoice(self.contract, month=month(4))

        response = self.client.post(
            reverse("invoice_edit", kwargs={"pk": draft.pk}),
            {
                "number": correction.number,
                "currency": "CHF",
                "issue_date": TODAY.isoformat(),
                "due_date": TODAY.isoformat(),
                "description": ["Software development services"],
                "quantity": ["10"],
                "unit": ["day"],
                "price": ["1000.00"],
                "account_holder": "Sarniecki Software",
                "iban": "CH9300762011623852957",
            },
        )

        assert response.context["errors"] == {"number": "That number is already used."}
        draft.refresh_from_db()
        assert draft.number != correction.number


class DocumentTests(CorrectionTestCase):
    """What the printed correction says, which is what the buyer is handed."""

    def test_the_document_names_itself_the_invoice_and_the_reason(self) -> None:
        invoice = self._issued(3, days="10")
        correction = self._correction_of(invoice, days=["8"])

        page = self.client.get(reverse("invoice_detail", kwargs={"pk": correction.pk})).content.decode()

        assert "Faktura koryguj" in page
        assert "Corrects invoice" in page
        assert invoice.number in page
        assert REASON in page

    def test_the_document_shows_both_states_and_the_difference(self) -> None:
        invoice = self._issued(3, days="10")
        correction = self._correction_of(invoice, days=["8"])

        response = self.client.get(reverse("invoice_detail", kwargs={"pk": correction.pk}))
        page = response.content.decode()

        assert [line.description for line in response.context["before_lines"]] == ["Software development services"]
        assert "Before correction" in page
        assert "After correction" in page
        assert "CHF -2\u2009000.00" in page

    def test_a_raised_total_shows_its_sign_after_the_currency(self) -> None:
        """As a lowered one does: CHF +2 000.00 beside CHF -2 000.00."""
        invoice = self._issued(3, days="10")
        correction = self._correction_of(invoice, days=["12"])

        page = self.client.get(reverse("invoice_detail", kwargs={"pk": correction.pk})).content.decode()

        assert "CHF +2\u2009000.00" in page

    def test_an_unwound_invoice_says_nothing_remains(self) -> None:
        invoice = self._issued(3, days="10")
        correction = self._correction_of(invoice, withdraw=["1"])

        page = self.client.get(reverse("invoice_detail", kwargs={"pk": correction.pk})).content.decode()

        assert "All lines withdrawn." in page

    def test_the_corrected_invoice_names_what_corrects_it(self) -> None:
        invoice = self._issued(3, days="10")
        correction = self._correction_of(invoice, days=["8"])

        page = self.client.get(reverse("invoice_detail", kwargs={"pk": invoice.pk})).content.decode()

        assert "Corrected by" in page
        assert correction.number in page

    def test_an_invoice_already_corrected_says_why_it_cannot_be_again(self) -> None:
        invoice = self._issued(3, days="10")
        self._issue(self._correction_of(invoice, days=["8"]))

        page = self.client.get(reverse("invoice_detail", kwargs={"pk": invoice.pk})).content.decode()

        assert "Correct that correction instead" in page

    def test_the_invoice_list_shows_a_correction_as_its_difference(self) -> None:
        """Its lines add up to the invoice's new total, which would read as a second invoice."""
        invoice = self._issued(3, days="10")
        self._correction_of(invoice, days=["8"])

        page = self.client.get(reverse("invoice_list", kwargs={"pk": self.contract.pk})).content.decode()

        assert '<span>CHF</span><span class="money">-2\u2009000.00</span>' in page
        assert '<span class="chip chip-quiet">Correction</span>' in page


class NavigationTests(CorrectionTestCase):
    def _under_invoices(self, path: str) -> bool:
        """Whether the sidebar marks Invoices for the page, and no contract under Contracts."""
        invoices, contracts = self.client.get(path).context["nav_sections"][1:3]

        return invoices["current"] and not contracts["holds_current"]

    def test_the_correction_form_is_under_invoices(self) -> None:
        """A korekta is an invoice, reached from the invoice it corrects."""
        invoice = self._issued(3, days="10")

        assert self._under_invoices(reverse("invoice_correct", kwargs={"pk": invoice.pk}))

    def test_reopening_a_correction_is_under_invoices(self) -> None:
        invoice = self._issued(3, days="10")
        correction = self._correction_of(invoice, days=["8"])

        assert self._under_invoices(reverse("correction_edit", kwargs={"pk": correction.pk}))

    def test_an_invoice_and_its_form_are_under_invoices(self) -> None:
        issued = self._issued(3, days="10")
        draft = store_invoice(self.contract, month=month(4))

        assert self._under_invoices(reverse("invoice_detail", kwargs={"pk": issued.pk}))
        assert self._under_invoices(reverse("invoice_edit", kwargs={"pk": draft.pk}))


class ForeignInvoiceTests(CorrectionTestCase):
    """A faktura korygujaca is a document of Polish invoicing, so an invoice issued from
    somewhere else is not offered one - and, that being nothing its owner can go and settle,
    is not told about it either.

    Settled by where the invoice says it was issued from rather than by where the contract
    points now: a document both parties hold is put right by the regime it was issued under,
    and editing the contract afterwards does not reach back into it.
    """

    def _page(self, record: Invoice) -> str:
        return self.client.get(reverse("invoice_detail", kwargs={"pk": record.pk})).content.decode()

    def _abroad(self) -> None:
        """Move the seller, which is what an invoice copies its country from."""
        self.seller.country = "NL"
        self.seller.save()

    def test_the_page_neither_offers_a_correction_nor_explains_itself(self) -> None:
        self._abroad()
        invoice = self._issued(3)

        page = self._page(invoice)

        assert "Issue a correction" not in page
        assert "not corrected by a correction invoice" not in page

    def test_an_invoice_issued_from_poland_is_still_offered_one(self) -> None:
        invoice = self._issued(3)

        assert "Issue a correction" in self._page(invoice)

    def test_drawing_one_up_is_refused(self) -> None:
        """The button being absent is not what stops it: the endpoint answers for itself."""
        self._abroad()
        invoice = self._issued(3)

        response = self._correct(invoice)

        assert refused(response, to=reverse("invoice_detail", kwargs={"pk": invoice.pk})).startswith("Not corrected: ")
        assert not Invoice.objects.filter(corrects=invoice).exists()

    def test_the_form_cannot_be_opened_either(self) -> None:
        self._abroad()
        invoice = self._issued(3)

        assert refused(
            self.client.get(reverse("invoice_correct", kwargs={"pk": invoice.pk})),
            to=reverse("invoice_detail", kwargs={"pk": invoice.pk}),
        )

    def test_moving_the_contract_abroad_leaves_an_issued_polish_invoice_correctable(self) -> None:
        """The document is out, both parties hold it, and the register has taken it. What puts
        it right was settled when it was issued."""
        invoice = self._issued(3)
        self._abroad()

        assert "Issue a correction" in self._page(invoice)
        assert self._correct(invoice).status_code == 302

    def test_moving_the_contract_to_poland_does_not_reach_back_into_a_foreign_invoice(self) -> None:
        self._abroad()
        invoice = self._issued(3)
        self.seller.country = "PL"
        self.seller.save()

        assert "Issue a correction" not in self._page(invoice)
        assert refused(self._correct(invoice), to=reverse("invoice_detail", kwargs={"pk": invoice.pk}))
