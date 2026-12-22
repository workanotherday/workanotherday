"""VAT-UE and VAT-UEK: which invoices a month reports, the rows they come to, what stops a month
from being produced, and the two documents as the forms take them.

The rows are read from the invoices themselves, so these issue invoices to buyers in several
member states and set the PLN figure each was converted to, which is all a row is made of.
"""

from __future__ import annotations

import datetime
import decimal
import itertools
import json
import logging
from unittest import mock

import pytest

from wad import countries, ewidencja, vatue, vies
from wad.models import RYCZALT_RATE, Buyer, Contract, Invoice, RegisterEntry, VatUeReturn, ViesResult
from wad.schema import SchemaValidationError
from wad.tests.factories import store_correction, store_invoice
from wad.tests.http import VIES_API, Publisher
from wad.tests.taxpayer import TODAY, YEAR, TaxpayerTestCase, last_day, month

D = decimal.Decimal
Row = vatue.Row

NOVEMBER = 11

GERMAN = ("DE", "253821484")
GREEK = ("GR", "092395199")
AUSTRIAN = ("AT", "U12345675")


class VatUeTestCase(TaxpayerTestCase):
    """The register's taxpayer, billing businesses in other member states as well as its Swiss one."""

    _names = itertools.count(1)

    def _contract(self, country: str, tax_id: str, *, name: str = "", **fields: object) -> Contract:
        """A contract with a new buyer established in `country`, under the taxpayer."""
        label = name or f"Buyer {next(self._names)}"
        buyer = Buyer.objects.create(
            user=self.user, name=label, address="1 Main Street", country=country, tax_id=tax_id
        )
        terms: dict[str, object] = {
            "name": f"{label} contract",
            "start_date": datetime.date(YEAR - 1, 1, 1),
            "end_date": datetime.date(YEAR + 1, 12, 31),
            "ryczalt_rate": RYCZALT_RATE,
            **fields,
        }

        return Contract.objects.create(user=self.user, seller=self.seller, buyer=buyer, **terms)

    def _sale(
        self, contract: Contract, number: int, pln: str | None, *, state: str = Invoice.State.ISSUED, **fields: object
    ) -> Invoice:
        """An invoice for a month of the year under test, in a state, worth `pln` in PLN."""
        record = store_invoice(contract, month=month(number), currency="EUR")
        Invoice.objects.filter(pk=record.pk).update(state=state, revenue_pln=None if pln is None else D(pln), **fields)
        record.refresh_from_db()

        return record

    def _correction(self, corrected: Invoice, pln: str, *, cause: str, issued_on: datetime.date = TODAY) -> Invoice:
        """An issued correction of an invoice, for a cause, its own PLN figure the difference."""
        return store_correction(corrected, pln, cause=cause, issued_on=issued_on)

    def _rows(self, number: int = NOVEMBER, year: int = YEAR) -> tuple[Row, ...]:
        return vatue.rows(self.seller, year, number)


class RowsTests(VatUeTestCase):
    def test_each_buyer_is_a_row_greece_written_el(self) -> None:
        self._sale(self._contract(*GERMAN), NOVEMBER, "4000.00")
        self._sale(self._contract(*GREEK), NOVEMBER, "2500.00")
        self._sale(self._contract(*AUSTRIAN), NOVEMBER, "1200.00")

        assert self._rows() == (
            Row("AT", "U12345675", 1200),
            Row("DE", "253821484", 4000),
            Row("EL", "092395199", 2500),
        )

    def test_two_invoices_for_one_buyer_are_one_row(self) -> None:
        self._sale(self._contract(*GERMAN), NOVEMBER, "4000.40")
        self._sale(self._contract(*GERMAN), NOVEMBER, "1000.40")

        assert self._rows() == (Row("DE", "253821484", 5001),)

    def test_a_number_written_with_or_without_its_prefix_is_one_row(self) -> None:
        self._sale(self._contract("NL", "NL123456789B01"), NOVEMBER, "100.00")
        self._sale(self._contract("NL", "123456789b01"), NOVEMBER, "200.00")
        self._sale(self._contract("FR", "FR24365542273"), NOVEMBER, "300.00")
        self._sale(self._contract("FR", "24 365 542 273"), NOVEMBER, "400.00")
        self._sale(self._contract("AT", "atu12345675"), NOVEMBER, "500.00")

        assert self._rows() == (
            Row("AT", "U12345675", 500),
            Row("FR", "24365542273", 700),
            Row("NL", "123456789B01", 300),
        )

    def test_the_month_total_is_rounded_half_up_to_whole_zlote(self) -> None:
        """Art. 63 § 1 of the Ordynacja, applied once to the buyer's month: a half away from zero
        either way, as ROUND_HALF_UP rounds."""
        for number, pln in ((1, "1000.49"), (2, "1000.50"), (3, "-1000.49"), (4, "-1000.50")):
            self._sale(self._contract(*GERMAN), number, pln)

        assert [self._rows(number)[0].amount for number in (1, 2, 3, 4)] == [1000, 1001, -1000, -1001]

    def test_a_credit_note_for_a_mistake_goes_back_into_the_invoices_month(self) -> None:
        invoice = self._sale(self._contract(*GERMAN), NOVEMBER, "4000.00")

        self._correction(invoice, "-1000.00", cause=Invoice.CorrectionCause.MISTAKE)

        assert self._rows() == (Row("DE", "253821484", 3000),)

    def test_a_reduction_for_a_later_event_goes_into_its_own_month_as_a_negative_row(self) -> None:
        invoice = self._sale(self._contract(*GERMAN), NOVEMBER, "4000.00")

        self._correction(invoice, "-1000.00", cause=Invoice.CorrectionCause.LATER_EVENT)

        assert self._rows() == (Row("DE", "253821484", 4000),)
        assert vatue.month(self.seller, TODAY.year, TODAY.month).rows == (Row("DE", "253821484", -1000),)

    def test_a_row_coming_to_nothing_is_left_out(self) -> None:
        """An invoice and a credit note for its mistake in one month report nothing."""
        invoice = self._sale(self._contract(*GERMAN), NOVEMBER, "4000.00")
        self._correction(invoice, "-4000.00", cause=Invoice.CorrectionCause.MISTAKE)

        assert self._rows() == ()

    def test_buyers_outside_the_eu_in_poland_or_without_a_vat_number_are_left_out(self) -> None:
        self._sale(self._contract("CH", "CHE-123.456.789"), NOVEMBER, "100.00")
        self._sale(self._contract("GB", "GB123456789"), NOVEMBER, "100.00")
        self._sale(self._contract("PL", "5206611611"), NOVEMBER, "100.00")
        self._sale(self._contract("DE", ""), NOVEMBER, "100.00")

        assert self._rows() == ()
        assert not vatue.month(self.seller, YEAR, NOVEMBER).sold

    def test_an_invoice_on_a_contract_with_no_ryczalt_rate_is_reported(self) -> None:
        """The register leaves such an invoice out, which is why the rows are not read from it."""
        self._sale(self._contract(*GERMAN, ryczalt_rate=None), NOVEMBER, "4000.00")

        assert self._rows() == (Row("DE", "253821484", 4000),)

    def test_the_rows_agree_with_the_register_where_both_hold_the_invoices(self) -> None:
        self._sale(self._contract(*GERMAN), NOVEMBER, "4000.20")
        invoice = self._sale(self._contract(*AUSTRIAN), NOVEMBER, "1500.00")
        self._correction(invoice, "-250.30", cause=Invoice.CorrectionCause.MISTAKE)
        self._sale(self.contract, NOVEMBER, "999.00")

        register: dict[tuple[str, str], D] = {}
        for entry in ewidencja.register(self.seller, YEAR).entries:
            if entry.revenue_date.month == NOVEMBER and entry.counterparty_country in vatue.MEMBER_STATES:
                key = (
                    countries.vat_prefix(entry.counterparty_country),
                    countries.bare_vat_number(entry.counterparty_country, entry.counterparty_tax_id).upper(),
                )
                register[key] = register.get(key, D(0)) + entry.amount

        assert {(row.country, row.number): row.amount for row in self._rows()} == {
            key: int(ewidencja.whole_zlote(amount)) for key, amount in register.items()
        }

    def test_the_page_shows_each_rows_buyers_and_invoices(self) -> None:
        contract = self._contract(*GERMAN, name="Kernfeld Systeme GmbH")
        first = self._sale(contract, NOVEMBER, "100.00")
        second = self._sale(self._contract(*GERMAN, name="Kernfeld Systeme GmbH"), NOVEMBER, "200.00")

        (line,) = vatue.month(self.seller, YEAR, NOVEMBER).lines

        assert line.buyers == ("Kernfeld Systeme GmbH",)
        assert line.invoices == (first, second)

    def test_a_seller_whose_taxes_are_kept_elsewhere_reports_nothing(self) -> None:
        self._sale(self._contract(*GERMAN), NOVEMBER, "4000.00")
        self.seller.taxes_enabled = False
        self.seller.save()

        assert vatue.month(self.seller, YEAR, NOVEMBER) == vatue.Month(YEAR, NOVEMBER)


class RefusalTests(VatUeTestCase):
    def _refusal(self) -> str:
        return vatue.refusal(self.seller, vatue.month(self.seller, YEAR, NOVEMBER))

    def test_an_invoice_not_issued_yet_stands_in_the_way(self) -> None:
        draft = self._sale(self._contract(*GERMAN), NOVEMBER, None, state=Invoice.State.DRAFT)

        assert self._refusal() == f"Issue or delete invoice {draft.number} first."

    def test_an_invoice_with_ksef_stands_in_the_way(self) -> None:
        sending = self._sale(self._contract(*GERMAN), NOVEMBER, None, state=Invoice.State.SENDING)

        assert self._refusal() == f"Invoice {sending.number} is still being sent to KSeF. Try again in a few minutes."

    def test_an_invoice_with_no_pln_figure_stands_in_the_way(self) -> None:
        first = self._sale(self._contract(*GERMAN), NOVEMBER, None)
        second = self._sale(self._contract(*AUSTRIAN), NOVEMBER, None)

        assert self._refusal() == f"No PLN amount yet for invoices {first.number} and {second.number}."
        with pytest.raises(vatue.UnfilableError):
            self._rows()

    def test_an_invoice_issued_before_its_period_ended_stands_in_the_way(self) -> None:
        early = self._sale(
            self._contract(*GERMAN), NOVEMBER, "100.00", issue_date=last_day(NOVEMBER) - datetime.timedelta(days=1)
        )

        assert self._refusal() == (
            f"Invoice {early.number} was issued before the end of the period it bills. "
            "File this month's VAT-UE in e-Urząd Skarbowy."
        )

    def test_an_invoice_paid_before_its_period_ended_stands_in_the_way(self) -> None:
        paid = self._sale(self._contract(*GERMAN), NOVEMBER, "100.00", paid_on=datetime.date(YEAR, NOVEMBER, 20))

        assert self._refusal() == (
            f"Invoice {paid.number} was paid before the end of the period it bills. "
            "File this month's VAT-UE in e-Urząd Skarbowy."
        )

    def test_an_invoice_paid_in_an_earlier_month_stands_in_the_way_of_both(self) -> None:
        """The payment is taxed in the month it came in (art. 19a ust. 8), here in another year, and
        the invoice would be stated in the month its period ended in."""
        paid = self._sale(self._contract(*GERMAN), 1, "100.00", paid_on=datetime.date(YEAR - 1, 12, 20))
        reason = (
            f"Invoice {paid.number} was paid before the end of the period it bills. "
            "File this month's VAT-UE in e-Urząd Skarbowy."
        )

        assert [
            vatue.refusal(self.seller, vatue.month(self.seller, *each)) for each in ((YEAR - 1, 12), (YEAR, 1))
        ] == [
            reason,
            reason,
        ]
        assert vatue.months(self.seller, YEAR - 1)[12].incomplete
        assert not vatue.months(self.seller, YEAR)[1].incomplete

    def test_a_price_raised_for_a_later_event_stands_in_the_way(self) -> None:
        invoice = self._sale(self._contract(*GERMAN), NOVEMBER, "100.00")
        raised = self._correction(
            invoice, "50.00", cause=Invoice.CorrectionCause.LATER_EVENT, issued_on=datetime.date(YEAR, 12, 10)
        )

        assert vatue.refusal(self.seller, vatue.month(self.seller, YEAR, 12)) == (
            f"Correction {raised.number} raises the price because of a later event. "
            "File this month's VAT-UE in e-Urząd Skarbowy."
        )

    def test_a_vat_number_not_built_as_its_states_stands_in_the_way(self) -> None:
        """A Polish NIP typed for a German buyer, which the schema's pattern alone would take."""
        invoice = self._sale(self._contract("DE", "5206611611"), NOVEMBER, "100.00")

        assert self._refusal() == (
            f"The buyer's VAT number on invoice {invoice.number} has the wrong format. "
            "File this month's VAT-UE in e-Urząd Skarbowy."
        )

    def test_a_business_without_a_vat_number_sends_the_month_elsewhere(self) -> None:
        """A correction restating one, say. An invoice from before its buyer was asked about says
        nothing of it, so it is left out."""
        self._sale(self._contract(*GERMAN), NOVEMBER, "100.00")
        invoice = self._sale(self._contract("DE", ""), NOVEMBER, "100.00")
        unanswered = self._refusal()

        Invoice.objects.filter(pk=invoice.pk).update(buyer_is_business=True)

        assert unanswered == ""
        assert self._refusal() == (
            f"The buyer on invoice {invoice.number} has no tax number. File this month's VAT-UE in e-Urząd Skarbowy."
        )

    def test_a_seller_missing_a_detail_the_form_names_it_by_is_refused(self) -> None:
        self._sale(self._contract(*GERMAN), NOVEMBER, "100.00")
        self.seller.date_of_birth = None
        self.seller.kod_urzedu = ""

        assert self._refusal() == "Enter the seller's date of birth and tax office."

    def test_a_month_the_forms_do_not_take_is_refused(self) -> None:
        assert vatue.refusal(self.seller, vatue.Month(2020, 12)) == (
            "VAT-UE for December 2020 can't be produced here. File it in e-Urząd Skarbowy."
        )
        with pytest.raises(vatue.UnfilableError):
            vatue.render(self.seller, 2031, 1, [Row("DE", "253821484", 1)])


class SaleOutsideTheRowsTests(VatUeTestCase):
    """A sale the month's rows never hold: an invoice issued elsewhere, or one to a buyer in Monaco or
    without a VAT number."""

    def _entry(self, country: str, tax_id: str, **fields: object) -> RegisterEntry:
        day = last_day(NOVEMBER)
        values: dict[str, object] = {"issued_elsewhere": True, "document": "X/1", **fields}

        return RegisterEntry.objects.create(
            seller=self.seller,
            entered_on=day,
            revenue_date=day,
            amount=D("100.00"),
            rate=RYCZALT_RATE,
            buyer_country=country,
            buyer_tax_id=tax_id,
            **values,
        )

    def _status(self) -> vatue.Status | None:
        found = vatue.standings(self.seller, YEAR, frozenset(), TODAY).get(NOVEMBER)

        return found[1].status if found else None

    def _file(self) -> None:
        """The month filed with the rows it has now."""
        VatUeReturn.objects.create(
            seller=self.seller,
            year=YEAR,
            month=NOVEMBER,
            state=VatUeReturn.State.FILED,
            filed_on=TODAY,
            rows=vatue.stored(vatue.month(self.seller, YEAR, NOVEMBER).rows),
        )

    def test_an_invoice_issued_elsewhere_sends_its_month_elsewhere(self) -> None:
        """The month's only sale to an EU business, which the seller owes a VAT-UE for all the same."""
        assert not vatue.applies(self.seller)

        self._entry(*GERMAN)
        read = vatue.month(self.seller, YEAR, NOVEMBER)

        assert read.elsewhere == ("Invoice X/1 was issued elsewhere. File this month's VAT-UE in e-Urząd Skarbowy.",)
        assert vatue.months(self.seller, YEAR) == {NOVEMBER: read}
        assert vatue.applies(self.seller)
        assert self._status() in {vatue.Status.DUE, vatue.Status.LATE}

    def test_a_filed_month_an_invoice_issued_elsewhere_is_added_to_is_corrected(self) -> None:
        self._sale(self._contract(*GERMAN), NOVEMBER, "100.00")
        self._file()

        assert self._status() is vatue.Status.FILED

        self._entry(*AUSTRIAN)

        assert self._status() is vatue.Status.CORRECTION

    def test_a_number_with_a_member_states_prefix_needs_no_country(self) -> None:
        """An entry kept before the form asked for one."""
        self._entry("", "DE253821484", document="X/1")
        self._entry("", "FR 24365542273", document="X/2")
        self._entry("", "ATU12345675", document="X/3")
        self._entry("", "de-253821484", document="X/4")
        self._entry("", "ATU 12345675", document="X/5")
        self._entry("", "FR AB 123456789", document="X/6")
        self._entry("", "GR094259216", document="X/7")

        assert len(vatue.month(self.seller, YEAR, NOVEMBER).elsewhere) == 7
        assert vatue.applies(self.seller)

    def test_a_mistyped_number_with_a_member_states_prefix_still_sends_its_month_elsewhere(self) -> None:
        """A digit short or one too many, an Austrian number without its U, a French one without half
        its key."""
        mistyped = (
            "DE25382148",
            "de 2538214840",
            "BE 123456789",
            "ATU1234567",
            "AT12345675",
            "ES B1234567",
            "ESB123456789",
            "FR AB 12345678",
            "FR B 123456789",
            "GR09425921",
            "NL123456789B1",
        )
        for number, tax_id in enumerate(mistyped):
            self._entry("", tax_id, document=f"X/{number}")

        assert len(vatue.month(self.seller, YEAR, NOVEMBER).elsewhere) == len(mistyped)

    def test_an_entry_a_vat_ue_does_not_report_refuses_nothing(self) -> None:
        """One with no VAT number, to a buyer outside the EU or in Poland, an FX difference, or a
        month's before the first kept here."""
        self._entry("DE", "")
        self._entry("", "5206611611")
        self._entry("", "SIREN 552 100 554")
        self._entry("", "HRB12345")
        self._entry("CH", "CHE-123.456.789")
        self._entry("PL", "5206611611")
        self._entry(*GERMAN, kind=RegisterEntry.Kind.DIFFERENCE)
        self._entry(*GERMAN, issued_elsewhere=False)

        assert vatue.months(self.seller, YEAR) == {}
        assert not vatue.applies(self.seller)

    def test_a_buyer_in_monaco_sends_the_month_elsewhere(self) -> None:
        """Reported by its French VAT number (art. 2 pkt 3 lit. a of the VAT act)."""
        self._sale(self._contract(*GERMAN), NOVEMBER, "100.00")
        self._file()
        invoice = self._sale(self._contract("MC", "FR24365542273"), NOVEMBER, "100.00")
        read = vatue.month(self.seller, YEAR, NOVEMBER)

        assert read.elsewhere == (
            f"Invoice {invoice.number} is to a buyer in Monaco. File this month's VAT-UE in e-Urząd Skarbowy.",
        )
        assert read.rows == (Row("DE", "253821484", 100),)
        assert self._status() is vatue.Status.CORRECTION

    def test_a_business_without_a_vat_number_leaves_a_filed_month_to_correct(self) -> None:
        self._sale(self._contract(*GERMAN), NOVEMBER, "100.00")
        self._file()

        self._sale(self._contract("DE", ""), NOVEMBER, "100.00", buyer_is_business=True)

        assert self._status() is vatue.Status.CORRECTION


class UninvoicedTests(VatUeTestCase):
    def test_a_contract_with_an_eu_business_and_no_invoice_for_the_month_is_named(self) -> None:
        silent = self._contract(*GERMAN, name="Kernfeld")
        self._sale(self._contract(*AUSTRIAN), NOVEMBER, "100.00")

        assert vatue.uninvoiced(self.seller, vatue.Month(YEAR, NOVEMBER)) == [silent]

    def test_one_with_a_business_still_to_give_its_vat_number_is_named(self) -> None:
        silent = self._contract("DE", "")
        Buyer.objects.filter(contracts=silent).update(is_business=True)

        assert vatue.uninvoiced(self.seller, vatue.Month(YEAR, NOVEMBER)) == [silent]

    def test_a_contract_not_running_or_not_invoiced_here_or_outside_the_eu_is_not(self) -> None:
        self._contract(*GERMAN, end_date=datetime.date(YEAR, NOVEMBER - 1, 31))
        self._contract(*GERMAN, invoicing_enabled=False)
        self._contract("DE", "")

        private = self._contract("DE", "")
        Buyer.objects.filter(contracts=private).update(is_business=False)

        # The taxpayer's Swiss contract has no invoice for November either.
        assert vatue.uninvoiced(self.seller, vatue.Month(YEAR, NOVEMBER)) == []


class DocumentTests(VatUeTestCase):
    """The two forms as rendered, each checked against its schema."""

    def test_a_vat_ue_states_the_rows_and_validates(self) -> None:
        rows = [Row("DE", "253821484", 4000), Row("EL", "092395199", -250)]

        xml = vatue.render(self.seller, YEAR, NOVEMBER, rows)

        vatue.validate(xml)
        assert vatue.purpose_of(xml) == vatue.Purpose.FIRST
        assert vatue.rows_of(xml) == tuple(rows)
        assert b"<Miesiac>11</Miesiac>" in xml
        assert b'kodSystemowy="VAT-UE (5)"' in xml
        assert b"<etd:NIP>5206611611</etd:NIP>" in xml
        assert xml.rstrip().endswith(b"<Pouczenie>1</Pouczenie>\n</Deklaracja>")

    def test_a_month_before_october_is_written_without_a_leading_zero(self) -> None:
        xml = vatue.render(self.seller, YEAR, 3, [Row("DE", "253821484", 1)])

        vatue.validate(xml)
        assert b"<Miesiac>3</Miesiac>" in xml

    def test_a_vat_uek_lists_the_changed_rows_only_and_validates(self) -> None:
        """A total changed has both halves, a buyer missed only "Jest", and one reported in error
        only "Było"; a buyer whose total stands is not repeated."""
        filed = [Row("AT", "U12345675", 1000), Row("DE", "253821484", 4000), Row("EL", "092395199", 2500)]
        now = [Row("AT", "U12345675", 1000), Row("DE", "253821484", 4500), Row("NL", "123456789B01", 300)]

        xml = vatue.render_correction(self.seller, YEAR, NOVEMBER, filed, now)

        vatue.validate(xml)
        assert vatue.purpose_of(xml) == vatue.Purpose.CORRECTION
        assert b'kodSystemowy="VATUEK (5)"' in xml
        assert vatue.changes_of(xml) == (
            vatue.Change(filed=Row("DE", "253821484", 4000), now=Row("DE", "253821484", 4500)),
            vatue.Change(filed=Row("EL", "092395199", 2500), now=None),
            vatue.Change(filed=None, now=Row("NL", "123456789B01", 300)),
        )

    def test_a_changed_number_is_one_row_off_and_one_on(self) -> None:
        corrected = vatue.changes([Row("DE", "253821483", 100)], [Row("DE", "253821484", 100)])

        assert corrected == (
            vatue.Change(filed=Row("DE", "253821483", 100), now=None),
            vatue.Change(filed=None, now=Row("DE", "253821484", 100)),
        )

    def test_rows_that_are_what_was_filed_leave_nothing_to_correct(self) -> None:
        rows = [Row("DE", "253821484", 4000)]

        with pytest.raises(vatue.UnfilableError, match="nothing has changed since"):
            vatue.render_correction(self.seller, YEAR, NOVEMBER, rows, rows)

    def test_a_document_with_its_authorisation_still_in_fails_its_schema(self) -> None:
        """The authorisation is appended only when sending, and the gateway takes it off first."""
        xml = vatue.render(self.seller, YEAR, NOVEMBER, [Row("DE", "253821484", 1)])
        signed = xml.replace(b"</Deklaracja>", b"<DaneAutoryzujace/></Deklaracja>")

        with pytest.raises(SchemaValidationError):
            vatue.validate(signed)

    def test_the_file_is_named_by_form_nip_and_month(self) -> None:
        assert vatue.filename("5206611611", 2026, 3, vatue.Purpose.FIRST) == "VAT-UE-5206611611-2026-03.xml"
        assert vatue.filename("5206611611", 2026, 11, vatue.Purpose.CORRECTION) == "VAT-UEK-5206611611-2026-11.xml"


class StandingTests(VatUeTestCase):
    DUE = datetime.date(YEAR, 12, 28)

    def _standing(self, *documents: VatUeReturn, today: datetime.date) -> vatue.Standing:
        read = vatue.month(self.seller, YEAR, NOVEMBER)

        return vatue.standing(read, documents, due_on=self.DUE, today=today)

    def _filed(self, rows: list[list[object]] | None, filed_on: datetime.date) -> VatUeReturn:
        return VatUeReturn.objects.create(
            seller=self.seller,
            year=YEAR,
            month=NOVEMBER,
            state=VatUeReturn.State.FILED,
            filed_on=filed_on,
            rows=rows,
        )

    def test_a_month_with_rows_is_due_once_over_and_late_after_its_date(self) -> None:
        self._sale(self._contract(*GERMAN), NOVEMBER, "100.00")

        assert self._standing(today=datetime.date(YEAR, NOVEMBER, 30)).status is vatue.Status.NOT_DUE
        assert self._standing(today=self.DUE).status is vatue.Status.DUE
        assert self._standing(today=self.DUE + datetime.timedelta(days=1)).status is vatue.Status.LATE

    def test_a_month_with_nothing_to_report_owes_nothing(self) -> None:
        assert self._standing(today=self.DUE).status is vatue.Status.NOTHING

    def test_a_filed_month_that_changed_needs_a_correction(self) -> None:
        self._sale(self._contract(*GERMAN), NOVEMBER, "100.00")
        filed = self._filed([["DE", "253821484", 100]], datetime.date(YEAR, 12, 20))

        assert self._standing(filed, today=self.DUE).status is vatue.Status.FILED

        self._sale(self._contract(*AUSTRIAN), NOVEMBER, "50.00")

        assert self._standing(filed, today=self.DUE).status is vatue.Status.CORRECTION

    def test_a_filed_month_a_later_months_invoice_was_paid_in_needs_a_correction(self) -> None:
        """The payment is taxed on the day it came, which no row here states."""
        self._sale(self._contract(*GERMAN), NOVEMBER, "100.00")
        filed = self._filed([["DE", "253821484", 100]], datetime.date(YEAR, 12, 20))
        self._sale(self._contract(*AUSTRIAN), 12, "50.00", paid_on=datetime.date(YEAR, NOVEMBER, 28))

        assert self._standing(filed, today=self.DUE).status is vatue.Status.CORRECTION

    def test_the_latest_filed_document_is_the_one_that_counts(self) -> None:
        self._sale(self._contract(*GERMAN), NOVEMBER, "100.00")
        first = self._filed([["DE", "253821484", 90]], datetime.date(YEAR, 12, 20))
        second = self._filed([["DE", "253821484", 100]], datetime.date(YEAR, 12, 22))

        standing = self._standing(second, first, today=self.DUE)

        assert standing.filed == second
        assert standing.status is vatue.Status.FILED

    def test_a_month_no_longer_checked_here_asks_for_nothing(self) -> None:
        self._sale(self._contract(*GERMAN), NOVEMBER, "100.00")
        filed = self._filed([["DE", "253821484", 90]], datetime.date(YEAR, 12, 20))
        stopped = self._filed(None, datetime.date(YEAR, 12, 22))

        standing = self._standing(filed, stopped, today=self.DUE)

        assert standing.status is vatue.Status.FILED
        assert not standing.is_tracked

    def test_the_return_is_due_on_the_25th_moved_off_a_weekend_or_a_day_off(self) -> None:
        # 25 December 2026 is a Friday and a holiday, the 26th a Saturday and a holiday, the 27th a Sunday.
        holidays = {datetime.date(2026, 12, 25), datetime.date(2026, 12, 26)}

        assert vatue.due_on(2026, 11, holidays) == datetime.date(2026, 12, 28)
        assert vatue.due_on(2026, 12, set()) == datetime.date(2027, 1, 25)


class VatNumberFormatTests(VatUeTestCase):
    def test_a_number_built_as_its_states_is_taken_with_or_without_its_prefix(self) -> None:
        for country, number in (
            ("NL", "123456789B01"),
            ("NL", "NL123456789B01"),
            ("FR", "24365542273"),
            ("FR", "FR24365542273"),
            ("AT", "atu12345675"),
            ("GR", "EL092395199"),
            ("ES", "A12345678"),
            ("ES", "12345678Z"),
            ("IE", "1234567WA"),
            ("DK", "12 34 56 78"),
        ):
            assert countries.vat_number_refusal(country, number) == "", (country, number)

    def test_a_number_not_built_as_its_states_is_refused_saying_how_they_are(self) -> None:
        assert countries.vat_number_refusal("DE", "5206611611") == "Enter a valid VAT number: 9 digits."
        assert countries.vat_number_refusal("AT", "12345678") == "Enter a valid VAT number: U followed by 8 digits."
        assert countries.vat_number_refusal("ES", "123456789") == (
            "Enter a valid VAT number: 9 characters, starting or ending with a letter."
        )

    def test_another_states_number_is_refused_though_built_as_this_ones(self) -> None:
        assert countries.vat_number_refusal("NL", "BE0123456789") == (
            "Enter a Dutch VAT number, or change the buyer's country."
        )

    def test_a_french_number_whose_key_reads_as_another_states_prefix_is_taken(self) -> None:
        """A French key is any two characters, so DE before a SIREN is a French number."""
        assert countries.vat_number_refusal("FR", "DE123456789") == ""
        assert countries.vat_number_refusal("FR", "FRDE123456789") == ""

    def test_every_member_state_but_poland_has_its_structure(self) -> None:
        assert countries.VAT_NUMBER_FORMATS.keys() == vatue.MEMBER_STATES


def _buyer_of(invoice: Invoice) -> Buyer:
    """The invoice's buyer as the database holds it now."""
    assert invoice.buyer is not None
    return Buyer.objects.get(pk=invoice.buyer.pk)


class ViesTests(VatUeTestCase):
    """What VIES last said of each row's VAT number, kept on the buyer, and the check made again as
    a return is produced. The stand-in answers as the fake VIES: valid but for a number whose digits
    begin with 999."""

    # Assigned by the autouse publisher fixture.
    publisher: Publisher

    def _checked(self, invoice: Invoice, result: str, on: datetime.date = TODAY) -> Buyer:
        """Keep an answer of VIES's on the invoice's buyer, for the number the invoice states."""
        buyer = invoice.buyer
        assert buyer is not None
        buyer.vies_number = countries.eu_vat_number(buyer.country, buyer.tax_id).upper()
        buyer.vies_result = result
        buyer.vies_checked_on = on
        buyer.save()

        return buyer

    def _asked(self) -> list[dict]:
        return [json.loads(request.content) for request in self.publisher.requests if request.url.host == VIES_API]

    def test_a_number_vies_last_said_is_not_valid_sends_the_month_elsewhere(self) -> None:
        """The row is still stated, so the month's page can mark it."""
        invoice = self._sale(self._contract(*GERMAN, name="Kernfeld GmbH"), NOVEMBER, "100.00")
        buyer = self._checked(invoice, ViesResult.NOT_VALID)

        read = vatue.month(self.seller, YEAR, NOVEMBER)

        assert read.unconfirmed == (
            "The VAT number of Kernfeld GmbH is not valid in VIES. File this month's VAT-UE in e-Urząd Skarbowy.",
        )
        assert vatue.refusal(self.seller, read) == read.unconfirmed[0]
        assert read.rows == (Row("DE", "253821484", 100),)
        assert read.lines[0].vies_check == buyer

    def test_no_answer_from_vies_stands_in_nothing_s_way(self) -> None:
        """VIES and its member states are down for hours on end, and the 25th does not move for it:
        the month is produced, and its page says to check the number by hand."""
        invoice = self._sale(self._contract(*GERMAN), NOVEMBER, "100.00")
        self._checked(invoice, ViesResult.NOT_ANSWERED)

        read = vatue.month(self.seller, YEAR, NOVEMBER)

        assert vatue.refusal(self.seller, read) == ""
        assert read.lines[0].unanswered

    def test_a_check_of_another_number_is_not_the_rows(self) -> None:
        """A buyer whose number changed since the invoice: its answer is for the number it has now."""
        invoice = self._sale(self._contract(*GERMAN), NOVEMBER, "100.00")
        buyer = self._checked(invoice, ViesResult.NOT_VALID)
        Buyer.objects.filter(pk=buyer.pk).update(vies_number="DE111111111")

        read = vatue.month(self.seller, YEAR, NOVEMBER)

        assert read.lines[0].vies_check is None
        assert vatue.refusal(self.seller, read) == ""

    def test_the_latest_check_of_the_number_is_the_rows(self) -> None:
        older = self._sale(self._contract(*GERMAN), NOVEMBER, "100.00")
        newer = self._sale(self._contract(*GERMAN), NOVEMBER, "50.00")
        self._checked(older, ViesResult.NOT_VALID, on=TODAY - datetime.timedelta(days=3))
        latest = self._checked(newer, ViesResult.VALID)

        read = vatue.month(self.seller, YEAR, NOVEMBER)

        assert read.lines[0].vies_check == latest
        assert read.unconfirmed == ()

    def test_a_number_not_valid_outlasts_a_check_vies_did_not_answer(self) -> None:
        """Whichever of its buyers either was kept on, and though VIES does not answer again."""
        first = self._sale(self._contract(*GERMAN), NOVEMBER, "100.00")
        second = self._sale(self._contract(*GERMAN), NOVEMBER, "50.00")
        self._checked(first, ViesResult.NOT_ANSWERED)
        refused = self._checked(second, ViesResult.NOT_VALID, on=TODAY - datetime.timedelta(days=3))

        assert vatue.month(self.seller, YEAR, NOVEMBER).lines[0].vies_check == refused

        self.publisher.unreachable(VIES_API)
        with self.assertLogs("wad.vies", logging.WARNING):
            vatue.recheck(vatue.month(self.seller, YEAR, NOVEMBER).lines)

        assert vatue.month(self.seller, YEAR, NOVEMBER).unconfirmed
        assert _buyer_of(first).vies_result == ViesResult.NOT_VALID

    def test_producing_checks_each_number_again_once_and_keeps_the_answer_on_its_buyers(self) -> None:
        """Two buyers with one number share one question, which VIES's terms allow once a day."""
        first = self._sale(self._contract(*GERMAN), NOVEMBER, "100.00")
        second = self._sale(self._contract(*GERMAN), NOVEMBER, "50.00")
        self._sale(self._contract(*GREEK), NOVEMBER, "70.00")
        self._checked(first, ViesResult.NOT_ANSWERED, on=TODAY - datetime.timedelta(days=1))

        vatue.recheck(vatue.month(self.seller, YEAR, NOVEMBER).lines)

        assert sorted(self._asked(), key=lambda asked: asked["countryCode"]) == [
            {"countryCode": "DE", "vatNumber": "253821484"},
            {"countryCode": "EL", "vatNumber": "092395199"},
        ]
        for invoice in (first, second):
            buyer = _buyer_of(invoice)
            assert (buyer.vies_number, buyer.vies_result, buyer.vies_checked_on) == (
                "DE253821484",
                ViesResult.VALID,
                TODAY,
            )

    def test_vies_taking_too_long_leaves_the_other_numbers_unasked(self) -> None:
        """Kept as not answered, so the page says to check them by hand, and asked again next time."""
        self._sale(self._contract(*GERMAN), NOVEMBER, "100.00")
        self._sale(self._contract(*GREEK), NOVEMBER, "70.00")

        with mock.patch("wad.vatue.time") as time:
            time.monotonic.side_effect = [0, 0, vies.TIMEOUT]
            vatue.recheck(vatue.month(self.seller, YEAR, NOVEMBER).lines)

        assert [asked["countryCode"] for asked in self._asked()] == ["DE"]
        assert [line.unanswered for line in vatue.month(self.seller, YEAR, NOVEMBER).lines] == [False, True]

        vatue.recheck(vatue.month(self.seller, YEAR, NOVEMBER).lines)

        assert [asked["countryCode"] for asked in self._asked()] == ["DE", "EL"]

    def test_a_number_is_asked_for_only_as_long_as_the_month_has_left(self) -> None:
        self._sale(self._contract(*GERMAN), NOVEMBER, "100.00")
        self._sale(self._contract(*GREEK), NOVEMBER, "70.00")

        with (
            mock.patch("wad.vatue.time") as time,
            mock.patch("wad.vies.ask", return_value=ViesResult.VALID) as ask,
        ):
            time.monotonic.side_effect = [0, 0, vies.TIMEOUT - 1]
            vatue.recheck(vatue.month(self.seller, YEAR, NOVEMBER).lines)

        assert ask.call_args_list == [mock.call("DE", "253821484", vies.TIMEOUT), mock.call("EL", "092395199", 1)]

    def test_an_answer_kept_while_vies_was_asked_about_another_number_stays(self) -> None:
        """By another request, such as the buyer's form."""
        self._sale(self._contract(*GERMAN), NOVEMBER, "100.00")
        greek = self._sale(self._contract(*GREEK), NOVEMBER, "70.00")

        def answered(*_: object) -> ViesResult:
            self._checked(greek, ViesResult.NOT_VALID)
            return ViesResult.VALID

        with mock.patch("wad.vatue.time") as time, mock.patch("wad.vies.ask", side_effect=answered):
            time.monotonic.side_effect = [0, 0, vies.TIMEOUT]
            vatue.recheck(vatue.month(self.seller, YEAR, NOVEMBER).lines)

        assert _buyer_of(greek).vies_result == ViesResult.NOT_VALID
        assert vatue.month(self.seller, YEAR, NOVEMBER).unconfirmed

    def test_a_number_answered_today_is_not_asked_again(self) -> None:
        invoice = self._sale(self._contract(*GERMAN), NOVEMBER, "100.00")
        self._checked(invoice, ViesResult.VALID)

        vatue.recheck(vatue.month(self.seller, YEAR, NOVEMBER).lines)

        assert self._asked() == []

    def test_a_number_vies_now_says_is_not_valid_is_kept_and_refuses_the_month(self) -> None:
        self._sale(self._contract("DE", "999582762", name="Kernfeld GmbH"), NOVEMBER, "100.00")

        vatue.recheck(vatue.month(self.seller, YEAR, NOVEMBER).lines)

        assert vatue.refusal(self.seller, vatue.month(self.seller, YEAR, NOVEMBER)) == (
            "The VAT number of Kernfeld GmbH is not valid in VIES. File this month's VAT-UE in e-Urząd Skarbowy."
        )

    def test_a_number_no_buyer_has_any_longer_sends_the_month_elsewhere_unasked(self) -> None:
        """Changed since the invoice, most likely for being wrong: VIES's answer for it would have no
        buyer to be kept on, so the month is refused without asking, and its page stays refused."""
        invoice = self._sale(self._contract("DE", "999582762"), NOVEMBER, "100.00")
        Buyer.objects.filter(pk=_buyer_of(invoice).pk).update(tax_id="253821484")
        read = vatue.month(self.seller, YEAR, NOVEMBER)

        vatue.recheck(read.lines)

        assert read.unconfirmed == (
            (
                f"The VAT number of {invoice.buyer_name} changed after invoice {invoice.number} was issued. "
                "File this month's VAT-UE in e-Urząd Skarbowy."
            ),
        )
        assert self._asked() == []

    def test_vies_not_answering_is_kept_and_refuses_nothing(self) -> None:
        self._sale(self._contract(*GERMAN), NOVEMBER, "100.00")
        self.publisher.unreachable(VIES_API)

        with self.assertLogs("wad.vies", logging.WARNING):
            vatue.recheck(vatue.month(self.seller, YEAR, NOVEMBER).lines)

        read = vatue.month(self.seller, YEAR, NOVEMBER)
        assert read.lines[0].unanswered
        assert vatue.refusal(self.seller, read) == ""
