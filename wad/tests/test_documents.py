"""The invoice as a document: the page it is drawn on, and the file that comes out.

Two halves, tested apart because they fail apart. The page is Django rendering a template.
The file is that page printed for real, by the same renderer production uses, rather than
asserted against a stand-in for one.
"""

from __future__ import annotations

import datetime
import decimal
import re
import zlib
from typing import TYPE_CHECKING
from unittest import mock

import pytest
from django.contrib.auth.models import User
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from weasyprint import HTML
from weasyprint.formatting_structure.boxes import Box, LineBox, TableCellBox, TextBox

from wad.calendar_utils import today_in_poland
from wad.documents import (
    RenderError,
    invoice_html,
    invoice_pdf,
    printable,
    records_html,
    records_pdf,
    service_period,
    verification_url,
)
from wad.invoicing import record_revenue, vat_treatment
from wad.ksef import fa3
from wad.ksef.submission import freeze
from wad.models import Buyer, Invoice, InvoiceLine, Seller, TimeOff, VatTreatment
from wad.templatetags.wad_filters import nbp_rate, quantity, unit
from wad.tests.clock import today_is
from wad.tests.factories import make_contract, seal_token, store_correction, store_invoice
from wad.tests.pages import refused

if TYPE_CHECKING:
    from collections.abc import Iterator
    from contextlib import AbstractContextManager

    from wad.tests.http import Publisher

D = decimal.Decimal

TODAY = today_in_poland()
LAST_DAY = TODAY.replace(day=1) - datetime.timedelta(days=1)
LAST_MONTH = LAST_DAY.replace(day=1)

# A4 in PostScript points, which is what the page box has to come out as whatever the
# renderer's own default paper happens to be.
A4_POINTS = (595, 842)

# The left margin the document page's @page rule sets, in the CSS pixels WeasyPrint lays out in.
PAGE_MARGIN_LEFT_PX = 18 * 96 / 25.4


def without_stylesheet() -> override_settings:
    """Settings under which the built stylesheet cannot be found, so no document renders.

    A render needs nothing outside the process but the stylesheet, so this is the one way a
    real render fails.
    """
    return override_settings(STATICFILES_FINDERS=[])


def renderer_fails() -> AbstractContextManager[object]:
    """WeasyPrint raising partway through a render, as a layout it cannot handle makes it do.

    No document this application writes is known to provoke one, so the failure is put
    where the renderer would raise it.
    """
    return mock.patch.object(HTML, "write_pdf", side_effect=IndexError("list index out of range"))


def _objects(pdf: bytes) -> bytes:
    """The file with every compressed stream inflated after it, so its objects can be searched.

    The renderer packs the page tree into compressed object streams, where a dictionary such
    as a page's /MediaBox is not in the file's bytes as written.

    pydyf frames each stream with a single newline on either side. A carriage return before the
    closing one is the stream's own last byte, which compressed data ends with now and then.
    """
    streams = re.findall(rb"stream\n(.*?)\nendstream", pdf, flags=re.DOTALL)

    return pdf + b"".join(zlib.decompress(stream) for stream in streams)


class DocumentTestCase(TestCase):
    # Assigned by the autouse publisher fixture.
    publisher: Publisher

    def setUp(self) -> None:
        super().setUp()

        self.user = User.objects.create_user(username="owner", password="pw")
        self.seller = Seller.objects.create(
            user=self.user,
            name="Sarniecki Software",
            address="ul. Przykladowa 1\n00-001 Warszawa",
            country="PL",
            nip="5206611611",
        )
        seal_token(self.seller, "tok")
        self.buyer = Buyer.objects.create(
            user=self.user,
            name="Example AG",
            address="Bahnhofstrasse 1\n8001 Zurich",
            country="CH",
            tax_id="CHE-123.456.789",
        )
        self.contract = make_contract(
            self.user,
            name="FENNWERK",
            seller_country="PL",
            buyer_country="CH",
            max_working_days=220,
            start_date=datetime.date(2020, 1, 1),
            end_date=datetime.date(2030, 12, 31),
            seller=self.seller,
            buyer=self.buyer,
        )
        self.client.force_login(self.user)

        self.invoice = store_invoice(self.contract, month=LAST_MONTH)

    def _printed(self, record: Invoice) -> str:
        """The text the renderer sets on the document's sheet, one piece of text a line."""
        boxes = _laid_out(invoice_html(record))

        return "\n".join(box.text for box in boxes if isinstance(box, TextBox))


class DocumentPageTests(DocumentTestCase):
    """The page handed to the renderer, which can reach nothing but itself."""

    def test_the_document_stands_alone(self) -> None:
        page = invoice_html(self.invoice)

        assert page.startswith("<!DOCTYPE html>")
        assert self.invoice.number in page

    def test_the_stylesheet_travels_with_it(self) -> None:
        """A linked stylesheet would arrive unstyled: there is no server to fetch it from."""
        page = invoice_html(self.invoice)

        assert "<link" not in page
        assert ".invoice-page" in page
        # A rule out of the built stylesheet rather than the page's own additions, so this
        # fails if the file stops being inlined rather than merely being present.
        assert "tabular-nums" in page

    def test_the_paper_is_a4(self) -> None:
        assert "size: A4" in invoice_html(self.invoice)

    def test_the_document_names_its_own_face(self) -> None:
        """Left to the inherited stack, a slim image prints the whole invoice in monospace."""
        assert "Liberation Sans" in invoice_html(self.invoice)

    def test_none_of_the_application_comes_with_it(self) -> None:
        """No navigation, no KSeF panel, nothing to click: it is a document, not a page.

        Markup rather than styles: the whole stylesheet is inlined, so it carries rules for
        parts of the application this page does not contain and never will.
        """
        page = invoice_html(self.invoice)

        assert "<nav" not in page
        assert "<script" not in page
        assert "ksef-send-button" not in page
        assert 'class="crumbs"' not in page

    def test_the_parties_and_their_countries_are_on_it(self) -> None:
        page = invoice_html(self.invoice)

        assert self.seller.name in page
        assert self.buyer.name in page
        assert "Poland" in page
        assert "Switzerland" in page

    def test_a_draft_says_it_is_not_an_invoice(self) -> None:
        assert "NOT ISSUED" in invoice_html(self.invoice).upper()


class TaxNumberTests(DocumentTestCase):
    """The seller's NIP and the buyer's tax number, which art. 106e requires on the document.

    Each is printed from its own field, above the party's tax IDs on the invoice, which hold
    any other identifier as written. Read off the sheet the renderer sets out, which is the
    file a download gives, and off the invoice's page, which draws the same document.
    """

    def _stated(self, **fields: str | bytes | bool | datetime.datetime) -> Invoice:
        """The invoice with its copy of the parties changed, as a draft takes a party's save."""
        stated = Invoice.objects.filter(pk=self.invoice.pk)
        stated.update(**fields)
        stated.update(vat_treatment=vat_treatment(stated.get()))

        return stated.get()

    def _page(self, record: Invoice) -> str:
        return self.client.get(reverse("invoice_detail", kwargs={"pk": record.pk})).content.decode()

    def test_both_numbers_are_printed_from_their_fields(self) -> None:
        """A Swiss buyer is named by the number its own country issues, the UID."""
        printed = self._printed(self.invoice)
        page = self._page(self.invoice)

        assert "NIP 5206611611" in printed
        assert "Tax ID CHE-123.456.789" in printed
        assert "<div>NIP 5206611611</div>" in page
        assert "<div>Tax ID CHE-123.456.789</div>" in page

    def test_a_buyer_in_a_member_state_is_named_by_its_vat_number_in_full(self) -> None:
        """The form keeps it without the country prefix, which the document writes in front."""
        record = self._stated(buyer_country="DE", buyer_tax_id="123456789")

        assert "VAT ID DE123456789" in self._printed(record)

    def test_a_vat_number_stored_with_its_prefix_is_printed_with_it_once(self) -> None:
        """The buyer's form takes one typed with the prefix, and invoices hold such a copy."""
        record = self._stated(buyer_country="DE", buyer_tax_id="DE123456789")

        printed = self._printed(record)

        assert "VAT ID DE123456789" in printed
        assert "DEDE" not in printed

    def test_a_greek_vat_number_carries_the_prefix_el(self) -> None:
        """However it was stored: bare, or with EL or GR, the country code VIES does not use."""
        for stored in ("123456789", "EL123456789", "GR123456789"):
            record = self._stated(buyer_country="GR", buyer_tax_id=stored)

            assert "VAT ID EL123456789" in self._printed(record), stored

    def test_a_polish_buyer_is_named_by_its_nip(self) -> None:
        """A domestic invoice states the buyer's NIP, as it states the seller's."""
        record = self._stated(buyer_country="PL", buyer_tax_id="1234563218")

        printed = self._printed(record)

        assert "NIP 1234563218" in printed
        assert "VAT ID" not in printed

    def test_a_buyer_in_a_member_state_is_given_the_nip_with_its_prefix(self) -> None:
        """Art. 106e ust. 1 pkt 24 lit. a. Tax IDs stating the NIP without PL do not stand in for it."""
        german = {"buyer_country": "DE", "buyer_tax_id": "123456789"}

        assert "VAT ID PL5206611611" in self._printed(self._stated(**german))
        assert "VAT ID PL5206611611" in self._printed(self._stated(**german, seller_tax_ids="NIP: 5206611611"))
        assert "VAT ID PL" not in self._printed(self._stated(**german, seller_tax_ids="VAT UE: PL5206611611"))

    def test_a_business_in_a_member_state_without_a_number_is_given_the_nip_as_its_file_states_it(self) -> None:
        """Only a correction of an invoice issued without the buyer's number goes out like this."""
        record = self._stated(buyer_country="DE", buyer_tax_id="", buyer_is_business=True)
        freeze(record)

        assert record.xml is not None
        assert fa3.states_seller_prefix(bytes(record.xml))
        assert "VAT ID PL5206611611" in self._printed(record)

    def test_a_private_person_in_a_member_state_is_given_the_nip_without_a_prefix(self) -> None:
        """Nor does the draft say that the buyer settles the tax."""
        printed = self._printed(self._stated(buyer_country="DE", buyer_tax_id="", buyer_is_business=False))

        assert "NIP 5206611611" in printed
        assert "VAT ID PL" not in printed
        assert "odwrotne" not in printed

    def test_an_invoice_sent_prints_the_seller_s_number_its_file_states(self) -> None:
        """An invoice sent before the file stated the prefix keeps its NIP without one."""
        record = self._stated(buyer_country="DE", buyer_tax_id="123456789")
        freeze(record)
        assert record.xml is not None
        sent = bytes(record.xml)
        assert "VAT ID PL5206611611" in self._printed(record)

        earlier = sent.replace(b"<PrefiksPodatnika>PL</PrefiksPodatnika>", b"")
        assert earlier != sent
        # A draft's file is made again before it is sent.
        assert "VAT ID PL5206611611" in self._printed(self._stated(xml=earlier))
        record = self._stated(xml=earlier, state=Invoice.State.ACCEPTED)
        printed = self._printed(record)

        assert "NIP 5206611611" in printed
        assert "VAT ID PL" not in printed

    def test_a_rejected_invoice_saved_unchanged_prints_the_number_its_file_states(self) -> None:
        """It is sent again with the file KSeF refused."""
        record = self._stated(buyer_country="DE", buyer_tax_id="123456789")
        freeze(record)
        earlier = bytes(record.xml).replace(b"<PrefiksPodatnika>PL</PrefiksPodatnika>", b"")  # ty: ignore[invalid-argument-type]

        printed = self._printed(self._stated(xml=earlier, settled_at=timezone.now()))

        assert "NIP 5206611611" in printed
        assert "VAT ID PL" not in printed

    def test_an_invoice_issued_outside_ksef_keeps_the_nip_without_a_prefix(self) -> None:
        """Its buyer already holds a copy, and no file says what that copy states."""
        record = self._stated(buyer_country="DE", buyer_tax_id="123456789", state=Invoice.State.ISSUED)

        assert "NIP 5206611611" in self._printed(record)

    def test_the_tax_ids_follow_the_numbers(self) -> None:
        record = self._stated(seller_tax_ids="REGON 123456785", buyer_tax_ids="Handelsregister CH-020.3.000.000-0")

        printed = self._printed(record)

        assert printed.index("NIP 5206611611") < printed.index("REGON 123456785")
        assert printed.index("Tax ID CHE-123.456.789") < printed.index("Handelsregister CH-020.3.000.000-0")

    def test_a_number_the_tax_ids_already_state_is_printed_once(self) -> None:
        """However the party punctuated it, a non-breaking hyphen included, or in another case."""
        record = self._stated(
            seller_tax_ids="NIP: 520\u2011661\u201116\u201111", buyer_tax_ids="UID: che-123.456.789 MWST"
        )

        printed = self._printed(record)

        assert "NIP 5206611611" not in printed
        assert "Tax ID" not in printed
        assert "NIP: 520\u2011661\u201116\u201111" in printed
        assert "UID: che-123.456.789 MWST" in printed

    def test_a_number_the_tax_ids_state_with_its_prefix_is_printed_once(self) -> None:
        """The NIP as a VAT-UE number, with PL before it or apart from it, and a VAT number in full."""
        cases = (
            ({"seller_tax_ids": "VAT UE: PL5206611611"}, "NIP 5206611611"),
            ({"seller_tax_ids": "VAT UE: PL 5206611611"}, "NIP 5206611611"),
            ({"buyer_country": "DE", "buyer_tax_id": "123456789", "buyer_tax_ids": "USt-IdNr.: DE123456789"}, "VAT ID"),
            (
                {"buyer_country": "DE", "buyer_tax_id": "123456789", "buyer_tax_ids": "USt-IdNr.: DE 123456789"},
                "VAT ID",
            ),
        )

        for fields, line in cases:
            assert line not in self._printed(self._stated(**fields)), fields

    def test_a_number_not_stated_whole_is_still_printed(self) -> None:
        """Digits that run on into another identifier, a line broken inside one, a VAT number
        under another country's prefix, with none, with spaces inside it or with + for its *:
        none of them states the number, which is printed from its field, even where that prints
        it twice."""
        german = {"buyer_country": "DE", "buyer_tax_id": "123456789"}
        cases = (
            ({"seller_tax_ids": "Registry no. 052066116110"}, "NIP 5206611611"),
            ({**german, "buyer_tax_ids": "Reg. 12 3456 7890"}, "VAT ID DE123456789"),
            ({**german, "buyer_tax_ids": "Registry no: 123456789-0"}, "VAT ID DE123456789"),
            ({**german, "buyer_tax_ids": "Reg. 9 123 456 789"}, "VAT ID DE123456789"),
            ({**german, "buyer_tax_ids": "Reg. 12\n3456789"}, "VAT ID DE123456789"),
            ({**german, "buyer_tax_ids": "VAT ID: EL 123456789"}, "VAT ID DE123456789"),
            ({**german, "buyer_tax_ids": "VAT ID: 123456789"}, "VAT ID DE123456789"),
            ({**german, "buyer_tax_ids": "USt-IdNr.: DE 123 456 789"}, "VAT ID DE123456789"),
            (
                {"buyer_country": "IE", "buyer_tax_id": "8*12345A", "buyer_tax_ids": "VAT: IE8+12345A"},
                "VAT ID IE8*12345A",
            ),
            (
                {"buyer_country": "GR", "buyer_tax_id": "123456789", "buyer_tax_ids": "GR123456789"},
                "VAT ID EL123456789",
            ),
        )

        for fields, line in cases:
            assert line in self._printed(self._stated(**fields)), fields

    def test_a_party_without_a_number_prints_none(self) -> None:
        """A seller abroad has no NIP; a consumer has no tax number."""
        record = self._stated(seller_country="NL", seller_nip="", buyer_tax_id="")

        printed = self._printed(record)

        assert "NIP" not in printed
        assert "Tax ID" not in printed
        assert "VAT ID" not in printed


class VatTests(DocumentTestCase):
    """What the document says of the VAT of a sale in Poland, read off the sheet the renderer sets out.

    None can be issued here, so its drafts are made as their parties would have them.
    """

    def setUp(self) -> None:
        super().setUp()

        Buyer.objects.filter(pk=self.buyer.pk).update(
            name="Przyklad sp. z o.o.", country="PL", tax_id="5261040828", is_business=True
        )
        self.publisher.add_rate("EUR", LAST_DAY - datetime.timedelta(days=1), "4.3211", "1/A/NBP/2026")

    def _draft(self, *, registered: datetime.date | None = None, currency: str = "PLN") -> Invoice:
        """A draft of 1.5 days at 33.33 and one item at 1000."""
        Seller.objects.filter(pk=self.seller.pk).update(vat_registered_from=registered)
        self.contract.refresh_from_db()
        lines = [("Work", D("1.5"), D("33.33")), ("Travel", D(1), D("1000.00"))]

        return store_invoice(self.contract, month=LAST_MONTH, currency=currency, lines=lines)

    def _corrected(self, record: Invoice) -> Invoice:
        """A draft correction that takes the work off and leaves the travel."""
        correction = store_correction(record, "0", cause=Invoice.CorrectionCause.MISTAKE, issued_on=record.issue_date)
        InvoiceLine.objects.create(
            invoice=correction, position=1, description="Travel", quantity=D(1), unit_net_price=D("1000.00")
        )
        correction = Invoice.objects.get(pk=correction.pk)
        record_revenue(correction)

        return correction

    def _figures(self, record: Invoice) -> str:
        """The sheet's text in one line, with ordinary spaces."""
        return " ".join(self._printed(record).split())

    def test_a_taxed_invoice_states_the_rate_and_the_vat(self) -> None:
        record = self._draft(registered=LAST_MONTH)

        printed = self._figures(record)

        assert "NIP 5261040828" in printed
        assert "NET PRICE NET VAT 23%" in printed
        assert "33.33 50.00 11.50" in printed
        assert "1 000.00 1 000.00 230.00" in printed
        assert "Net PLN 1 050.00 VAT 23% PLN 241.50 Total due PLN 1 291.50" in printed
        for absent in ("in PLN", "odwrotne", "zwolnienie", "N/A"):
            assert absent not in printed

    def test_a_taxed_invoice_in_another_currency_states_its_vat_in_pln_and_the_rate(self) -> None:
        printed = self._figures(self._draft(registered=LAST_MONTH, currency="EUR"))

        assert "VAT 23% EUR 241.50 Total due EUR 1 291.50" in printed
        day = LAST_DAY - datetime.timedelta(days=1)
        assert f"VAT in PLN 1 043.55 NBP rate 4.3211 of {day.day} {day:%B %Y}" in printed

    def test_a_draft_not_converted_yet_states_no_vat_in_pln(self) -> None:
        record = self._draft(registered=LAST_MONTH, currency="EUR")
        Invoice.objects.filter(pk=record.pk).update(vat_pln=None, revenue_pln=None, revenue_rate=None)

        assert "in PLN" not in self._figures(Invoice.objects.get(pk=record.pk))

    def test_the_rate_keeps_every_digit_the_vat_was_converted_at(self) -> None:
        """NBP quotes the forint per 100, so its rate for one has six decimals."""
        self.publisher.add_rate("HUF", LAST_DAY - datetime.timedelta(days=1), "0.011823")

        assert "VAT in PLN 2.86 NBP rate 0.011823 of" in self._figures(
            self._draft(registered=LAST_MONTH, currency="HUF")
        )

    def _started(self, day: datetime.date | None) -> None:
        Seller.objects.filter(pk=self.seller.pk).update(business_started_on=day)

    def test_an_exempt_invoice_states_the_provision(self) -> None:
        self._started(datetime.date(LAST_DAY.year - 1, 5, 4))
        printed = self._figures(self._draft())

        assert "Subtotal PLN 1 050.00 VAT Exempt Total due PLN 1 050.00" in printed
        assert "VAT exempt (zwolnienie z VAT): art. 113 ust. 1 ustawy o VAT" in printed
        for absent in ("odwrotne", "23%", "Net", "N/A"):
            assert absent not in printed

    def test_an_exempt_invoice_names_no_provision_while_the_business_start_date_is_unknown(self) -> None:
        printed = self._figures(self._draft())

        assert "VAT Exempt Total due" in printed
        assert "VAT exempt (zwolnienie z VAT)" in printed
        assert "art. 113" not in printed

    def _sent(self) -> Invoice:
        """A draft with its file made, by a business that started the year before its month, and that
        date then changed to one in the month."""
        self._started(datetime.date(LAST_DAY.year - 1, 5, 4))
        record = self._draft()
        freeze(record)
        self._started(LAST_MONTH.replace(day=2))

        return Invoice.objects.get(pk=record.pk)

    def test_an_exempt_invoice_sent_states_the_provision_its_file_does(self) -> None:
        """The day the business started can be corrected afterwards."""
        record = self._sent()

        assert "art. 113 ust. 9 ustawy o VAT" in self._figures(record)
        record.state = Invoice.State.ACCEPTED
        assert "art. 113 ust. 1 ustawy o VAT" in self._figures(record)

    def test_a_correction_of_a_taxed_invoice_states_net_vat_and_total(self) -> None:
        correction = self._corrected(self._draft(registered=LAST_MONTH, currency="EUR"))

        printed = self._figures(correction)

        assert "Net VAT 23% Total Before correction 1 050.00 241.50 EUR 1 291.50" in printed
        assert "After correction 1 000.00 230.00 EUR 1 230.00" in printed
        assert "Difference -50.00 -11.50 EUR -61.50" in printed
        # 230.00 is 993.85 PLN, less the 1043.55 already stated.
        assert "VAT difference in PLN -49.70 NBP rate 4.3211" in printed

    def test_a_correction_of_an_exempt_invoice_states_one_figure_and_its_provision(self) -> None:
        """The provision the corrected invoice's file states, whatever the seller's start date is now."""
        correction = self._corrected(self._sent())
        # `store_correction` copies the invoice's file, and this one is still a draft without any.
        Invoice.objects.filter(pk=correction.pk).update(state=Invoice.State.DRAFT, xml=None, frozen_at=None)
        printed = self._figures(Invoice.objects.get(pk=correction.pk))

        assert "Before correction PLN 1 050.00 After correction PLN 1 000.00 Difference PLN -50.00" in printed
        assert "art. 113 ust. 1 ustawy o VAT" in printed

    def test_large_amounts_stay_on_the_sheet(self) -> None:
        """The table has one column more than another invoice's."""
        record = self._draft(registered=LAST_MONTH)
        record.lines.update(quantity=D(1), unit_net_price=D("9999999.99"))
        for document in (Invoice.objects.get(pk=record.pk), self._corrected(record)):
            sheet = next(iter(_laid_out(invoice_html(document))))
            cells = [box for box in sheet.descendants() if box.element_tag in ("th", "td")]
            paper = 210 * 96 / 25.4

            assert max(cell.position_x + cell.width for cell in cells) <= paper - PAGE_MARGIN_LEFT_PX

    def test_the_form_and_the_page_of_a_taxed_draft_state_the_same_total(self) -> None:
        record = self._draft(registered=LAST_MONTH)

        form = self.client.get(reverse("invoice_edit", kwargs={"pk": record.pk})).content.decode()
        page = self.client.get(reverse("invoice_detail", kwargs={"pk": record.pk})).content.decode()

        total = "PLN 1\u2009291.50"
        assert f"data-total>{total}</span>" in form
        assert "data-net>PLN 1\u2009050.00</span>" in form
        assert "data-vat>PLN 241.50</span>" in form
        assert "<dd>23%</dd>" in form
        assert total in page

    def test_the_form_names_the_treatment_of_the_other_sales(self) -> None:
        """With the net total alone, as nothing is added to it."""
        exempt = self._draft()
        for record, label in ((exempt, "Exempt"), (self.invoice, "Reverse charge")):
            form = self.client.get(reverse("invoice_edit", kwargs={"pk": record.pk})).content.decode()

            assert f"<dd>{label}</dd>" in form
            assert "data-net>" not in form


class ServicePeriodTests(DocumentTestCase):
    """The period billed, whose end is the day the service was completed (art. 106e ust. 1 pkt 6)."""

    def test_a_whole_month_is_named(self) -> None:
        assert service_period(datetime.date(2026, 6, 1), datetime.date(2026, 6, 30)) == "June 2026"
        assert service_period(datetime.date(2028, 2, 1), datetime.date(2028, 2, 29)) == "February 2028"

    def test_part_of_a_month_is_stated_by_its_days(self) -> None:
        cases = (
            (datetime.date(2026, 6, 10), datetime.date(2026, 6, 30), "10 to 30 June 2026"),
            (datetime.date(2026, 6, 1), datetime.date(2026, 6, 15), "1 to 15 June 2026"),
            (datetime.date(2026, 6, 30), datetime.date(2026, 6, 30), "30 June 2026"),
        )

        for start, end, stated in cases:
            assert service_period(start, end) == stated

    def test_the_document_prints_it(self) -> None:
        self.contract.start_date = LAST_MONTH.replace(day=10)
        self.contract.save()
        self.invoice.delete()
        record = store_invoice(self.contract, month=LAST_MONTH)

        assert f">10 to {record.period_end.day} {LAST_MONTH:%B %Y}<" in invoice_html(record)


class VerificationTests(DocumentTestCase):
    """The link to an accepted invoice in KSeF and its KSeF number."""

    def test_the_ksef_number_stands_directly_below_the_link(self) -> None:
        """Par. 9 ust. 1 pkt 2 of the KSeF regulation (Dz.U. 2025 poz. 1815)."""
        number = "5206611611-20260813-0100AA-BBCCDD-EF"
        freeze(self.invoice)
        Invoice.objects.filter(pk=self.invoice.pk).update(state=Invoice.State.ACCEPTED, ksef_number=number)
        self.invoice.refresh_from_db()

        texts = [box.text for box in _laid_out(invoice_html(self.invoice)) if isinstance(box, TextBox)]
        stamp = texts[texts.index("Verify this invoice") + 1 :]

        assert "".join(stamp[: stamp.index("KSeF number ")]) == verification_url(self.invoice)
        assert stamp[stamp.index("KSeF number ") + 1] == number


class PrintedDocumentTests(DocumentTestCase):
    """What the renderer actually produces, printed for real."""

    def test_a_pdf_comes_out(self) -> None:
        pdf = invoice_pdf(self.invoice)

        assert pdf.startswith(b"%PDF-")

    def test_the_page_box_is_a4(self) -> None:
        """The size comes from the document's own @page rule rather than a default."""
        pdf = _objects(invoice_pdf(self.invoice))

        box = re.search(rb"/MediaBox \[([^\]]*)\]", pdf)
        assert box is not None
        width, height = (round(float(value)) for value in box.group(1).split()[2:])

        assert (width, height) == A4_POINTS

    def test_one_invoice_is_one_sheet(self) -> None:
        assert _pages(invoice_pdf(self.invoice)) == 1


class PrintedLayoutTests(DocumentTestCase):
    """The parts of the stylesheet WeasyPrint drops as written, which the document page restates.

    Read off the boxes the renderer lays out, since a PDF holds no trace of a rule that was
    dropped: the document still comes out, one sheet of A4, only missing its lines or set
    out in one column.
    """

    def _boxes(self) -> Iterator[Box]:
        return _laid_out(invoice_html(self.invoice))

    def _box(self, **attributes: str) -> Box:
        """The first box drawn for the element carrying all of the given attributes."""
        return next(
            box
            for box in self._boxes()
            if box.element is not None and all(box.element.get(name) == value for name, value in attributes.items())
        )

    def test_the_rules_are_drawn(self) -> None:
        """Every border utility takes its style from a variable Tailwind declares through
        @property, so without it the line under the table header is not there at all."""
        header = next(box for box in self._boxes() if box.element_tag == "th")

        assert header.style["border_bottom_style"] == "solid"
        assert header.style["border_bottom_width"] == 2

    def test_the_parties_stand_side_by_side(self) -> None:
        """A4 is wider than the breakpoint the two columns appear at, which WeasyPrint does not
        read: without the page restating it, the buyer is set out under the seller."""
        seller = self._box(**{"data-part": "seller"})
        buyer = self._box(**{"data-part": "buyer"})

        assert seller.content_box_y() == buyer.content_box_y()
        assert seller.content_box_x() < buyer.content_box_x()

    def test_the_seller_name_is_set_on_one_line(self) -> None:
        """WeasyPrint measures the heading's tightened letters narrower than it sets them, so a
        box sized to the name breaks it in two."""
        name = self._box(**{"data-part": "issuer"})

        assert _lines(name) == 1

    def test_a_long_word_of_a_name_stops_short_of_what_is_beside_it(self) -> None:
        self.invoice.seller_name = "Softwareentwicklungsdienstleistungsgesellschaft"

        for part, beside in (("issuer", "dates"), ("seller", "buyer")):
            name = self._box(**{"data-part": part})
            words = [box for box in name.descendants() if isinstance(box, TextBox)]
            right = max(box.position_x + box.width for box in words)

            assert right <= self._box(**{"data-part": beside}).content_box_x()

    def test_lines_too_many_for_one_sheet_start_on_the_first(self) -> None:
        line = self.invoice.lines.get()
        InvoiceLine.objects.bulk_create(
            InvoiceLine(
                invoice=self.invoice,
                position=position,
                description=line.description,
                quantity=line.quantity,
                unit=line.unit,
                unit_net_price=line.unit_net_price,
            )
            for position in range(2, 60)
        )
        self.invoice = Invoice.objects.get(pk=self.invoice.pk)

        assert any(box.element_tag == "th" for box in self._boxes())

    def test_the_lines_of_one_with_vat_keep_their_spacing_on_paper(self) -> None:
        """Only the screen sets them closer together."""
        self.invoice.vat_treatment = VatTreatment.STANDARD

        headers = [box for box in self._boxes() if isinstance(box, TableCellBox) and box.element_tag == "th"]

        assert len(headers) == 5
        assert {round(box.content_box_x() - box.padding_box_x()) for box in headers} == {12}

    def test_the_document_starts_at_the_page_margin(self) -> None:
        """The stylesheet's reset zeroes every margin, the body's included. WeasyPrint drops it
        for its ::backdrop selector, and the body's default margin then sets the whole document
        in from the margin the page already has."""
        name = self._box(**{"data-part": "issuer"})

        assert name.content_box_x() == pytest.approx(PAGE_MARGIN_LEFT_PX)


class DocumentDownloadTests(DocumentTestCase):
    def _url(self, record: Invoice | None = None) -> str:
        return reverse("invoice_document", kwargs={"pk": (record or self.invoice).pk})

    def test_the_owner_is_given_the_file(self) -> None:
        response = self.client.get(self._url())

        assert response.status_code == 200
        assert response["Content-Type"] == "application/pdf"
        assert f'filename="{self.invoice.number}.pdf"' in response["Content-Disposition"]
        assert response.content.startswith(b"%PDF-")

    @override_settings(SUPPORT_EMAIL="help@example.com")
    def test_a_document_that_cannot_be_rendered_is_said_so_rather_than_crashed_on(self) -> None:
        with without_stylesheet():
            response = self.client.get(self._url())

        assert (
            refused(response, to=reverse("invoice_detail", kwargs={"pk": self.invoice.pk}))
            == "Not produced because of an error on our side. Write to help@example.com."
        )

    def test_a_failed_render_names_no_address_where_the_instance_has_none(self) -> None:
        with without_stylesheet():
            response = self.client.get(self._url())

        assert (
            refused(response, to=reverse("invoice_detail", kwargs={"pk": self.invoice.pk}))
            == "Not produced because of an error on our side."
        )

    @override_settings(SUPPORT_EMAIL="help@example.com")
    def test_a_renderer_that_fails_partway_is_said_so_rather_than_crashed_on(self) -> None:
        """The failure is logged for whoever runs the instance, with the invoice it was for."""
        with renderer_fails(), self.assertLogs("wad.views", level="ERROR") as logs:
            response = self.client.get(self._url())

        assert (
            refused(response, to=reverse("invoice_detail", kwargs={"pk": self.invoice.pk}))
            == "Not produced because of an error on our side. Write to help@example.com."
        )
        (record,) = logs.records
        assert record.getMessage() == f"No document could be produced for invoice {self.invoice.number}"
        assert record.exc_info is not None

    def test_the_reason_a_render_failed_is_not_shown_to_the_reader(self) -> None:
        """It names a file on the server, which is neither useful nor theirs to know."""
        with without_stylesheet():
            response = self.client.get(self._url())

        assert b"output.css" not in response.content

    def test_somebody_elses_invoice_is_not_there(self) -> None:
        intruder = User.objects.create_user(username="intruder", password="pw")
        self.client.force_login(intruder)

        assert self.client.get(self._url()).status_code == 404

    def test_the_endpoint_only_reads(self) -> None:
        assert self.client.post(self._url()).status_code == 405


class RenderFailureTests(DocumentTestCase):
    def test_a_missing_stylesheet_is_reported_as_a_render_failure(self) -> None:
        """Not an unstyled document: the caller is deciding what to tell a reader."""
        with without_stylesheet(), pytest.raises(RenderError):
            invoice_pdf(self.invoice)

    def test_a_failure_inside_the_renderer_is_reported_as_a_render_failure(self) -> None:
        """Whatever WeasyPrint raises leaves the document as missing as a missing stylesheet
        does, and the caller answers both the same way."""
        with renderer_fails(), pytest.raises(RenderError, match="could not render invoice"):
            invoice_pdf(self.invoice)

    def test_a_failure_names_a_contract_by_its_id(self) -> None:
        """The error is reported outside the application (wad/error_reports.py), and a contract's name
        is often its client's."""
        contract = self.invoice.contract

        with renderer_fails(), pytest.raises(RenderError) as raised:
            records_pdf(contract, datetime.date(2026, 7, 1), datetime.date(2026, 7, 31))

        assert str(contract.pk) in str(raised.value)
        assert contract.name not in str(raised.value)


class RefusedFetchTests(SimpleTestCase):
    """The renderer fetches nothing, whatever a page names."""

    def test_a_local_file_and_a_host_are_both_refused(self) -> None:
        """A page naming a file on the server and a host to call is printed without either,
        and each refusal is logged as the error WeasyPrint makes of a resource it could not
        load."""
        page = '<img src="file:///etc/hostname"><link rel="stylesheet" href="http://127.0.0.1:1/x.css">'

        with self.assertLogs("weasyprint", level="ERROR") as logs:
            pdf = printable(page).write_pdf()

        assert pdf.startswith(b"%PDF-")
        assert len(logs.records) == 2
        assert all("disallowed protocol" in record.getMessage() for record in logs.records)


class RecordsTestCase(DocumentTestCase):
    """Two months of last year, invoiced and issued, against the contract's calendar."""

    NOVEMBER = datetime.date(2025, 11, 1)
    DECEMBER = datetime.date(2025, 12, 1)

    def setUp(self) -> None:
        super().setUp()

        self.november = self._issued(store_invoice(self.contract, month=self.NOVEMBER))
        self.december = self._issued(store_invoice(self.contract, month=self.DECEMBER))

    def _issued(self, record: Invoice) -> Invoice:
        Invoice.objects.filter(pk=record.pk).update(state=Invoice.State.ISSUED)
        record.refresh_from_db()

        return record


def _laid_out(html: str) -> Iterator[Box]:
    """The boxes of a page's first sheet, as the renderer production uses lays them out.

    WeasyPrint has no public API for its layout, so this and what the tests read off the
    boxes (their style, their position, their line boxes) are its internals. An upgrade that
    breaks these tests with an AttributeError has moved them, not the document.
    """
    page = printable(html).render().pages[0]

    return page._page_box.descendants()


def _lines(box: Box) -> int:
    """How many lines a block's text is set on."""
    return sum(isinstance(child, LineBox) for child in box.children)


def _pages(pdf: bytes) -> int:
    """How many sheets a PDF has: the largest count in its page tree, which may be nested."""
    return max(int(count) for count in re.findall(rb"/Count (\d+)", _objects(pdf)))


def _body(page: str) -> str:
    """The sheets alone, without the title naming the whole stretch above them."""
    return page[page.index("<body>") :]


class RecordsPageTests(RecordsTestCase):
    """The page the records are printed from, one sheet after another."""

    def test_each_month_s_work_comes_before_the_invoices_billing_it(self) -> None:
        page = _body(records_html(self.contract, self.NOVEMBER, self.DECEMBER))

        assert page.index("November 2025") < page.index(self.november.number)
        assert page.index(self.november.number) < page.index("December 2025")
        assert page.index("December 2025") < page.index(self.december.number)

    def test_the_month_a_work_record_is_for_is_set_on_one_line(self) -> None:
        """Its heading is set with the same tightened letters as the invoice's seller name, and
        is as liable to be broken in two by WeasyPrint measuring them narrower than it sets
        them - or set on one line in a column still as tall as two, which leaves a gap
        under it where the column is taller than what it holds."""
        boxes = list(_laid_out(records_html(self.contract, self.NOVEMBER, self.NOVEMBER)))
        heading = next(box for box in boxes if box.element_tag == "h2")
        column = next(box for box in boxes if heading in getattr(box, "children", ()))

        assert _lines(heading) == 1
        assert column.border_height() == pytest.approx(sum(child.margin_height() for child in column.children))

    def test_only_the_months_asked_for_are_in_it(self) -> None:
        page = records_html(self.contract, self.DECEMBER, self.DECEMBER)

        assert self.december.number in page
        assert self.november.number not in page

    def test_an_invoice_never_issued_is_left_out(self) -> None:
        """The draft set up for last month was never handed to anybody, so it is no record."""
        page = records_html(self.contract, LAST_MONTH, LAST_MONTH)

        assert self.invoice.number not in page
        assert "NOT ISSUED" not in page.upper()

    def _correction_of(self, record: Invoice) -> Invoice:
        response = self.client.post(
            reverse("invoice_correct", kwargs={"pk": record.pk}),
            {
                "reason": "Wrong number of days",
                "cause": Invoice.CorrectionCause.MISTAKE,
                "position": ["1"],
                "description": ["Software development services"],
                "days": ["17"],
                "rate": ["800.00"],
            },
        )
        assert response.status_code == 302, response.content

        return Invoice.objects.get(corrects=record)

    def test_a_correction_follows_the_invoice_it_corrects(self) -> None:
        correction = self._issued(self._correction_of(self.november))

        page = _body(records_html(self.contract, self.NOVEMBER, self.DECEMBER))

        assert page.index(self.november.number) < page.index(correction.number) < page.index("December 2025")
        # Each state of the lines in its unit.
        assert ">18</span>&nbsp;days<" in page[page.index("Before correction") : page.index("After correction")]
        assert ">17</span>&nbsp;days<" in page[page.index("After correction") :]

    def test_the_days_worked_are_listed_with_their_hours(self) -> None:
        # December 2025 has 23 weekdays, starting on a Monday. One is booked off in full and
        # one in half.
        TimeOff.objects.create(contract=self.contract, date=datetime.date(2025, 12, 2), hours=8)
        TimeOff.objects.create(contract=self.contract, date=datetime.date(2025, 12, 3), hours=4)

        page = records_html(self.contract, self.DECEMBER, self.DECEMBER)
        rows = dict(re.findall(r">(\d+ December 2025)</td>.*?>(\d+)</td>", page, flags=re.DOTALL))

        assert rows["1 December 2025"] == "8"
        assert "2 December 2025" not in rows
        assert rows["3 December 2025"] == "4"
        assert "6 December 2025" not in rows  # A Saturday
        assert len(rows) == 22
        assert "21.50 days worked" in page
        assert ">172</td>" in page

    def test_a_correction_issued_the_same_day_still_follows_its_invoice(self) -> None:
        """Issued after it, whatever the two numbers make of sorting: this one sorts before it."""
        Invoice.objects.filter(pk=self.november.pk).update(number="INV-2025-11")
        self.november.refresh_from_db()
        correction = self._issued(self._correction_of(self.november))
        assert correction.issue_date == self.november.issue_date
        assert correction.number < self.november.number

        page = _body(records_html(self.contract, self.NOVEMBER, self.NOVEMBER))

        assert page.index(self.november.number) < page.index(correction.number)

    def test_an_invoice_outside_the_term_as_it_now_stands_is_still_on_record(self) -> None:
        """A term edited after the fact leaves the invoices the buyer already holds standing."""
        self.contract.end_date = datetime.date(2025, 10, 31)
        self.contract.save()

        page = _body(records_html(self.contract, self.NOVEMBER, self.DECEMBER))

        assert self.november.number in page
        assert self.december.number in page
        assert "No days were worked this month." in page

    def test_the_total_is_what_the_days_listed_come_to(self) -> None:
        """Time off booked on a Saturday takes nothing off a row, so nothing off the total."""
        TimeOff.objects.create(contract=self.contract, date=datetime.date(2025, 12, 6), hours=8)

        page = records_html(self.contract, self.DECEMBER, self.DECEMBER)

        assert "23 days worked" in page
        assert ">184</td>" in page

    def test_a_stretch_the_contract_never_ran_in_says_so(self) -> None:
        page = records_html(self.contract, datetime.date(2019, 1, 1), datetime.date(2019, 12, 1))

        assert "Nothing is on record" in page


class RecordsDownloadTests(RecordsTestCase):
    def _url(self) -> str:
        return reverse("contract_records", kwargs={"pk": self.contract.pk})

    def _period(self) -> dict[str, str]:
        return {"from": "2025-11", "to": "2025-12"}

    def test_the_owner_is_given_one_file_of_all_of_it(self) -> None:
        response = self.client.get(self._url(), self._period())

        assert response.status_code == 200
        assert response["Content-Type"] == "application/pdf"
        assert 'filename="FENNWERK_2025-11_to_2025-12.pdf"' in response["Content-Disposition"]
        # A work record and an invoice for each of the two months, a sheet apiece.
        assert _pages(response.content) == 4

    def test_a_whole_year_is_every_month_of_it(self) -> None:
        response = self.client.get(self._url(), {"period": "2025"})

        assert response.status_code == 200
        assert 'filename="FENNWERK_2025.pdf"' in response["Content-Disposition"]
        # Twelve work records, and the invoices for November and December.
        assert _pages(response.content) == 14

    def test_a_year_still_under_way_stops_at_the_last_month_that_is_over(self) -> None:
        """March has days in it nobody has worked yet, so it is not on record."""
        with today_is(datetime.date(2026, 3, 15)):
            response = self.client.get(self._url(), {"period": "2026"})

        # January's and February's work records. Nothing has been issued for either.
        assert _pages(response.content) == 2

    def test_a_period_with_no_month_over_yet_is_refused_rather_than_printed_empty(self) -> None:
        with today_is(datetime.date(2026, 3, 15)), without_stylesheet():
            # A render that cannot happen is refused as one, so this refusal is one never asked to print.
            year = self.client.get(self._url(), {"period": "2027"})
            months = self.client.get(self._url(), {"from": "2026-03", "to": "2026-05"})

        assert (
            refused(year, to=reverse("invoice_list", kwargs={"pk": self.contract.pk}))
            == "Not produced: no month of that period is over yet."
        )
        assert (
            refused(months, to=reverse("invoice_list", kwargs={"pk": self.contract.pk}))
            == "Not produced: no month of that period is over yet."
        )

    @override_settings(SUPPORT_EMAIL="help@example.com")
    def test_a_range_of_36_months_is_sent_to_print(self) -> None:
        """The longest range there may be, January 2023 to December 2025, is sent to print."""
        with without_stylesheet():
            # A render that cannot happen is refused as one, so this refusal is one asked to print.
            response = self.client.get(self._url(), {"from": "2023-01", "to": "2025-12"})

        assert (
            refused(response, to=reverse("invoice_list", kwargs={"pk": self.contract.pk}))
            == "Not produced because of an error on our side. Write to help@example.com."
        )

    def test_a_range_longer_than_36_months_is_refused_saying_how_long_one_may_be(self) -> None:
        """One month more, from December 2022, is turned away before anything is rendered."""
        with without_stylesheet():
            # A render that cannot happen is refused as one, so this refusal is one never asked to print.
            response = self.client.get(self._url(), {"from": "2022-12", "to": "2025-12"})

        assert (
            refused(response, to=reverse("invoice_list", kwargs={"pk": self.contract.pk}))
            == "Not produced: choose at most 36 months."
        )

    def test_a_year_that_is_not_one_is_refused(self) -> None:
        for value in ("20x5", "2025-01", "25", ""):
            with self.subTest(value=value):
                response = self.client.get(self._url(), {"period": value})

                assert (
                    refused(response, to=reverse("invoice_list", kwargs={"pk": self.contract.pk}))
                    == "Not produced: choose a year or a range of months."
                )

    def _invoices_page(self, today: datetime.date = datetime.date(2026, 3, 15)) -> str:
        with today_is(today):
            return self.client.get(reverse("invoice_list", kwargs={"pk": self.contract.pk})).content.decode()

    def test_the_dialog_starts_out_on_last_year(self) -> None:
        page = self._invoices_page()

        assert '<option value="2025" selected>' in page
        # And the range on the same months, should it be chosen instead.
        assert '<option value="2025-01" selected>' in page
        assert '<option value="2025-12" selected>' in page

    def test_every_year_the_contract_has_records_for_is_offered(self) -> None:
        page = self._invoices_page()

        assert '<option value="2026"' in page
        assert '<option value="2020"' in page
        assert '<option value="2019"' not in page
        assert '<option value="custom">Custom range</option>' in page

    def test_the_range_offers_only_the_months_of_the_term_that_are_over(self) -> None:
        page = self._invoices_page()

        assert '<option value="2020-01"' in page
        assert '<option value="2019-12"' not in page
        assert '<option value="2026-02"' in page
        assert '<option value="2026-03"' not in page

    def test_the_range_states_how_long_it_may_be(self) -> None:
        """Both month lists offer every month of the term, so the dialog names the limit."""
        assert "Up to 36 months." in self._invoices_page()

    def test_a_month_is_over_on_its_last_day(self) -> None:
        """The day it can be invoiced on, so the day its record can be asked for."""
        assert '<option value="2026-03"' in self._invoices_page(datetime.date(2026, 3, 31))

    def test_a_contract_that_started_this_year_starts_out_on_this_year(self) -> None:
        # Nothing issued before the start either, an issued invoice being on record whatever
        # the term says.
        Invoice.objects.filter(contract=self.contract).delete()
        self.contract.start_date = datetime.date(2026, 1, 1)
        self.contract.save()

        page = self._invoices_page()

        assert '<option value="2026" selected>' in page
        assert '<option value="2025"' not in page
        assert '<option value="2026-01" selected>' in page
        assert '<option value="2026-02" selected>' in page

    def test_the_months_of_invoices_outside_the_term_as_it_now_stands_are_offered(self) -> None:
        self.contract.end_date = datetime.date(2025, 10, 31)
        self.contract.save()

        page = self._invoices_page()

        assert '<option value="2025-11"' in page
        assert '<option value="2025-12"' in page
        assert '<option value="2026-01"' not in page

    def test_a_contract_with_no_month_over_offers_nothing_to_download(self) -> None:
        # Nothing issued before the start either, an issued invoice being on record whatever
        # the term says.
        Invoice.objects.filter(contract=self.contract).delete()
        self.contract.start_date = datetime.date(2026, 3, 1)
        self.contract.save()

        page = self._invoices_page()

        assert reverse("contract_records", kwargs={"pk": self.contract.pk}) not in page

    def test_a_month_that_is_not_one_is_refused(self) -> None:
        for value in ("2025-13", "2025-1", "November", "2025-11-01", ""):
            with self.subTest(value=value):
                response = self.client.get(self._url(), {"from": value, "to": "2025-12"})

                assert refused(response, to=reverse("invoice_list", kwargs={"pk": self.contract.pk})) == (
                    "Not produced: choose a year or a range of months."
                )

    def test_a_stretch_that_ends_before_it_starts_is_refused(self) -> None:
        response = self.client.get(self._url(), {"from": "2025-12", "to": "2025-11"})

        assert (
            refused(response, to=reverse("invoice_list", kwargs={"pk": self.contract.pk}))
            == "Not produced: the range ends before it starts."
        )

    @override_settings(SUPPORT_EMAIL="help@example.com")
    def test_a_document_that_cannot_be_rendered_is_said_so_rather_than_crashed_on(self) -> None:
        with without_stylesheet():
            response = self.client.get(self._url(), self._period())

        assert (
            refused(response, to=reverse("invoice_list", kwargs={"pk": self.contract.pk}))
            == "Not produced because of an error on our side. Write to help@example.com."
        )

    def test_somebody_elses_contract_is_not_there(self) -> None:
        intruder = User.objects.create_user(username="intruder", password="pw")
        self.client.force_login(intruder)

        assert self.client.get(self._url(), self._period()).status_code == 404

    def test_the_endpoint_only_reads(self) -> None:
        assert self.client.post(self._url()).status_code == 405


class QuantityTests(SimpleTestCase):
    """A line's quantity as the document prints it, so the buyer can multiply it by the price."""

    def test_it_keeps_the_places_it_has_of_the_six_it_is_kept_to(self) -> None:
        typed = ("22.000000", "1.500000", "1.234567", "100")

        assert [quantity(decimal.Decimal(each)) for each in typed] == ["22", "1.50", "1.234567", "100"]


class NbpRateTests(SimpleTestCase):
    """NBP's rate as it is shown, so the amount can be converted at it."""

    def test_it_has_four_places_or_as_many_more_as_it_is_kept_to(self) -> None:
        kept = ("4.321100", "4.000000", "0.011823", "0.011000")

        assert [nbp_rate(decimal.Decimal(each)) for each in kept] == ["4.3211", "4.0000", "0.011823", "0.0110"]


class UnitTests(SimpleTestCase):
    """The unit after a line's quantity, which art. 106e ust. 1 pkt 8 requires beside it."""

    def test_it_agrees_with_the_quantity(self) -> None:
        cases = (
            ("18.000000", "day", "days"),
            ("1.000000", "day", "day"),
            ("0.500000", "day", "days"),
            ("7.500000", "hour", "hours"),
            ("1", "month", "month"),
            ("2", "month", "months"),
            ("1", "item", "item"),
            ("3", "item", "items"),
            ("2", "licence, per seat", "licence, per seat"),
        )

        for number, stored, printed in cases:
            assert unit(InvoiceLine(quantity=decimal.Decimal(number), unit=stored)) == printed
