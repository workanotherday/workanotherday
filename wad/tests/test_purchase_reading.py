"""What Add purchase is filled in with from an invoice's PDF (wad/purchase_reading.py), read from the
XML attached to it (wad/factur_x.py), and what it makes of a PDF that is malformed or hostile."""

import subprocess
import sys
import tempfile
import zlib
from pathlib import Path
from typing import Any
from unittest.mock import patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client
from django.urls import reverse

from wad import factur_x, pdf_attachment, purchase_reading, purchases, turns, uploads, views
from wad.models import Purchase, Seller
from wad.tests.invoice_pdfs import MINIMUM, cii, line, pdf, vat
from wad.tests.test_purchases import PurchaseTestCase

# What the invoice `cii` makes fills in.
FILLED = {
    "supplier_name": "Hosting GmbH",
    "supplier_country": "DE",
    "supplier_vat_number": "811111111",
    "description": "Server",
    "invoice_number": "R-200",
    "invoice_date": "2026-12-01",
    "service_end": "2026-11-30",
    "amount": "100.10",
    "currency": "EUR",
}


class PurchaseReadingTestCase(PurchaseTestCase):
    def _sent(self, content: bytes | None):  # noqa: ANN202
        data = {} if content is None else {"file": SimpleUploadedFile("invoice.pdf", content)}
        return self.client.post(reverse("purchase_read", kwargs={"pk": self.seller.pk}), data)

    def _read(self, content: bytes) -> dict[str, Any]:
        response = self._sent(content)
        assert response.status_code == 200

        return response.json()

    def _fields(self, **invoice: Any) -> dict[str, str]:  # noqa: ANN401
        return self._read(pdf(cii(**invoice)))["fields"]

    def _notes(self, **invoice: Any) -> list[str]:  # noqa: ANN401
        return self._read(pdf(cii(**invoice)))["notes"]


class FieldTests(PurchaseReadingTestCase):
    """What each of the form's fields is filled in with."""

    def test_an_invoice_to_the_business_without_vat(self) -> None:
        """Everything the XML has is filled in, with nothing to say. Its due date is nowhere: Paid on
        is the user's, and so is Deduct VAT."""
        assert self._read(pdf(cii())) == {"fields": FILLED, "notes": []}

    def test_an_amount_of_a_million_digits_is_no_amount(self) -> None:
        """Arithmetic raises on one, and the rest of the invoice is read all the same."""
        huge = "9" * 1_000_001
        for figures in (
            {"total": huge},
            {"taxes": vat("19.00", huge), "tax_total": "19.02"},
            {"taxes": vat(huge, "19.02"), "tax_total": "19.02"},
            {"tax_total": huge},
        ):
            with self.subTest(next(iter(figures))):
                assert self._fields(**figures)["supplier_name"] == FILLED["supplier_name"]

    def test_nothing_is_stored(self) -> None:
        self._read(pdf(cii()))

        assert not Purchase.objects.exists()

    def test_what_is_filled_in_is_taken_on_saving(self) -> None:
        purchase = self._added(**self._fields(), paid_on="", deduct="no")

        assert (purchase.supplier_vat_number, str(purchase.amount)) == ("811111111", "100.10")

    def test_every_name_the_xml_is_attached_under(self) -> None:
        for name in ("factur-x.xml", "zugferd-invoice.xml", "ZUGFeRD-invoice.xml", "xrechnung.xml"):
            with self.subTest(name):
                assert self._read(pdf(cii(), name=name))["fields"] == FILLED

    def test_what_the_xml_does_not_say_is_left_out(self) -> None:
        """As in the standard's smaller profiles, which have no lines or periods."""
        fields = self._fields(profile=MINIMUM, lines=(), ends="", supplier_vat_number="", issued="")

        assert fields == {
            "supplier_name": "Hosting GmbH",
            "supplier_country": "DE",
            "invoice_number": "R-200",
            "amount": "100.10",
            "currency": "EUR",
        }

    def test_what_the_form_cannot_hold_is_left_out(self) -> None:
        """An unknown country, days that don't exist or are written otherwise, and a total without a
        currency the form has, which would be taken for one in EUR."""
        fields = self._fields(country="XX", issued="20261301", ends="2026-11", lines=(), currency="ABC")

        assert fields == {
            "supplier_name": "Hosting GmbH",
            "supplier_vat_number": "DE811111111",
            "invoice_number": "R-200",
        }

    def test_a_total_that_is_no_amount(self) -> None:
        for total in ("", "0.00", "1e5", "NaN", "100.123", "9" * 60):
            with self.subTest(total):
                assert "amount" not in self._fields(total=total)

    def test_a_total_written_to_more_places(self) -> None:
        assert self._fields(total="86.1400")["amount"] == "86.14"

    def test_a_number_outside_the_eu_stays_as_written(self) -> None:
        fields = self._fields(country="US", supplier_vat_number="EU 999 999 999")

        assert fields["supplier_vat_number"] == "EU 999 999 999"

    def test_a_long_list_of_items_names_the_first(self) -> None:
        """Each item once, and how many more there are where they don't all fit."""
        short = [line("Server"), line("Address"), line("Server")]
        long = [line(f"Server number {number} of many") for number in range(9)]

        assert self._fields(lines=short)["description"] == "Server, Address"
        assert self._fields(lines=long)["description"] == "Server number 0 of many and 8 more"
        assert self._fields(lines=[line("x" * 300)])["description"] == "x" * 100


class PeriodTests(PurchaseReadingTestCase):
    """The day the service period ends: the invoice's, or else its lines' where they agree."""

    def test_the_invoices_own_period(self) -> None:
        lines = [line("Server", ends="20261129"), line("Support")]

        assert self._fields(lines=lines, ends="20261130")["service_end"] == "2026-11-30"

    def test_the_lines_period(self) -> None:
        lines = [line("Server", ends="20261130"), line("Address", ends="20261130"), line("Support")]

        assert self._fields(lines=lines, ends="")["service_end"] == "2026-11-30"

    def test_lines_that_end_on_different_days(self) -> None:
        """Two purchases, so neither the day nor the total of either is filled in, even where the
        invoice states a period around them."""
        lines = [line("Server", ends="20261130"), line("Domain", ends="20271130")]

        for ends in ("", "20271130"):
            with self.subTest(ends):
                read = self._read(pdf(cii(lines=lines, ends=ends)))

                assert read["notes"] == [purchase_reading.SEVERAL_PERIODS]
                assert not {"service_end", "amount"} & read["fields"].keys()
                assert read["fields"]["currency"] == "EUR"


class NoteTests(PurchaseReadingTestCase):
    """What the user is told of the invoice."""

    def test_vat_that_is_not_polish_stays_in_the_total(self) -> None:
        read = self._read(pdf(cii(taxes=vat("19.00", "19.02"), tax_total="19.02", total="119.12")))

        assert read["notes"] == [purchase_reading.ASK_FOR[True, True]]
        assert read["fields"]["amount"] == "119.12"

    def test_vat_that_may_be_polish_leaves_the_total_to_the_user(self) -> None:
        """At one of Poland's rates, whoever the supplier is, or at a rate the XML doesn't state."""
        for taxes in (vat("23.00", "23.02"), vat("19.00", "15.02") + vat("8", "8.00"), vat("", "23.02"), ""):
            with self.subTest(taxes):
                read = self._read(pdf(cii(taxes=taxes, tax_total="23.02", total="123.12")))

                assert read["notes"] == [purchase_reading.ASK_FOR[True, True], purchase_reading.WITHOUT_POLISH_VAT]
                assert "amount" not in read["fields"]
                assert read["fields"]["currency"] == "EUR"

    def test_vat_the_rows_do_not_add_up_to_is_at_a_rate_not_known(self) -> None:
        """So the total is the user's to enter, as the rest may be Polish VAT."""
        for tax_total in ("23.02", "0.00"):
            with self.subTest(tax_total):
                read = self._read(pdf(cii(taxes=vat("19.00", "19.02"), tax_total=tax_total, total="123.12")))

                assert read["notes"] == [purchase_reading.ASK_FOR[True, True], purchase_reading.WITHOUT_POLISH_VAT]
                assert "amount" not in read["fields"]

    def test_vat_stated_in_another_currency_too(self) -> None:
        """The rows, in the invoice's currency, are not held to it."""
        charged = self._fields(
            taxes=vat("19.00", "10.00") + vat("7", "9.02"), tax_total="19.02", tax_total_pln="79.88", total="119.12"
        )

        assert charged["amount"] == "119.12"
        assert self._read(pdf(cii(tax_total_pln="0.00"))) == {"fields": FILLED, "notes": []}

    def test_vat_stated_in_another_currency_alone(self) -> None:
        read = self._read(pdf(cii(taxes="", tax_total="", tax_total_pln="79.88", total="119.12")))

        assert read["notes"] == [purchase_reading.ASK_FOR[True, True], purchase_reading.WITHOUT_POLISH_VAT]
        assert "amount" not in read["fields"]

    def test_the_buyers_number_is_missing_or_anothers(self) -> None:
        for number in ("", "PL7010022132", "DE811111111"):
            with self.subTest(number):
                assert self._notes(buyer_vat_number=number) == [purchase_reading.ASK_FOR[False, False]]

    def test_the_buyers_number_is_known_however_it_is_written(self) -> None:
        for number in ("5206611611", "pl 520-661-16-11"):
            with self.subTest(number):
                assert self._notes(buyer_vat_number=number) == []

    def test_a_profile_without_the_buyers_number_is_not_held_to_it(self) -> None:
        assert self._notes(profile=MINIMUM, buyer_vat_number="") == []

    def test_vat_and_no_number_are_said_together(self) -> None:
        notes = self._notes(taxes=vat("21", "21.02"), tax_total="21.02", buyer_vat_number="")

        assert notes == [purchase_reading.ASK_FOR[True, False]]

    def test_a_credit_note_fills_in_nothing(self) -> None:
        """Told by its kind, its total written without a minus, or by the total."""
        for invoice in ({"type_code": "381"}, {"total": "-100.10"}):
            with self.subTest(invoice):
                assert self._read(pdf(cii(**invoice))) == {"fields": {}, "notes": [purchases.CREDIT_NOTE]}

    def test_a_polish_supplier_fills_in_nothing(self) -> None:
        assert self._read(pdf(cii(country="PL"))) == {"fields": {}, "notes": [purchase_reading.POLISH_SUPPLIER]}


class LastPurchaseTests(PurchaseReadingTestCase):
    """What the last purchase from the same supplier fills in."""

    def test_deduct_vat_is_the_last_ones(self) -> None:
        """The last by its invoice's date, whichever was added last."""
        self._added(invoice_number="R-2", invoice_date="2026-12-03", deduct="no")
        self._added(invoice_number="R-1", invoice_date="2026-12-02", deduct="yes")

        assert self._fields(supplier="HOSTING GMBH")["deduct"] == "no"

    def test_deduct_vat_is_asked_again_after_a_car(self) -> None:
        """Yes alone would deduct the whole VAT, not the half of the last one."""
        self._added(invoice_number="R-1", deduct="yes", car="1")

        assert "deduct" not in self._fields()

    def test_a_vat_number_the_invoice_lacks(self) -> None:
        self._added(supplier_vat_number="DE 822 222 222")

        assert self._fields(supplier_vat_number="")["supplier_vat_number"] == "822222222"
        assert self._fields()["supplier_vat_number"] == "811111111"
        assert "supplier_vat_number" not in self._fields(supplier_vat_number="", country="AT")

    def test_the_vat_number_tells_the_supplier_before_its_name(self) -> None:
        """The last purchase is from another supplier of the same name."""
        self._added(supplier_name="Hosting", invoice_number="R-1", invoice_date="2026-12-02", deduct="yes")
        self._added(supplier_vat_number="DE822222222", invoice_number="R-2", invoice_date="2026-12-03", deduct="no")

        assert self._fields()["deduct"] == "yes"
        assert "deduct" not in self._fields(supplier_vat_number="DE833333333")

    def test_the_name_tells_a_supplier_whose_last_purchase_has_no_vat_number(self) -> None:
        self._added(supplier_country="US", supplier_vat_number="")

        assert self._fields(country="US", supplier_vat_number="EU999999999")["deduct"] == "yes"

    def test_another_supplier_fills_in_nothing(self) -> None:
        self._added(supplier_name="Cloud GmbH", supplier_vat_number="DE822222222")

        assert "deduct" not in self._fields()

    def test_another_sellers_purchases_are_not_looked_at(self) -> None:
        purchase = self._added()
        purchase.seller = Seller.objects.create(user=self.user, name="Other", country="PL")
        purchase.save()

        assert "deduct" not in self._fields()


class UnreadableTests(PurchaseReadingTestCase):
    """A PDF with no invoice in it that can be read, whatever is wrong with it."""

    def _unread(self, content: bytes) -> None:
        assert self._read(content) == {"fields": {}, "notes": [purchase_reading.UNREADABLE]}

    def test_a_pdf_without_xml(self) -> None:
        self._unread(pdf())
        self._unread(pdf(cii(), name="terms.xml"))

    def test_xml_that_is_no_invoice(self) -> None:
        for xml in (b"", b"not XML", b"<Invoice/>", cii()[:-20]):
            with self.subTest(xml[:20]):
                self._unread(pdf(xml))

    def test_xml_that_declares_a_document_type(self) -> None:
        """Entities, here a file's content and one that expands a billionfold."""
        declared = b'<!DOCTYPE x [<!ENTITY a SYSTEM "file:///etc/passwd">]>'
        laughs = b'<!DOCTYPE x [<!ENTITY a "ha">' + b"".join(
            f'<!ENTITY {name} "{f"&{before};" * 100}">'.encode() for before, name in ("ab", "bc", "cd", "de")
        )
        for doctype, entity in ((declared, b"&a;"), (laughs + b"]>", b"&e;")):
            with self.subTest(doctype[:30]):
                head, _, rest = cii(number="NUMBER").partition(b"<rsm:CrossIndustryInvoice")
                self._unread(pdf(head + doctype + b"<rsm:CrossIndustryInvoice" + rest.replace(b"NUMBER", entity)))

    def test_a_malformed_pdf(self) -> None:
        """Said without a word of the file in the log."""
        whole = pdf(cii())
        for content in (b"%PDF-1.7 an invoice", whole[:400]):
            with self.subTest(len(content)), self.assertLogs("wad.factur_x", "WARNING") as logged:
                self._unread(content)

            assert logged.output == ["WARNING:wad.factur_x:An invoice's PDF could not be read: exit code 1"]

    def test_an_attachment_larger_than_an_invoice(self) -> None:
        self._unread(pdf(cii() + b" " * pdf_attachment.LARGEST))

    def test_a_small_pdf_that_unpacks_to_gigabytes(self) -> None:
        """An attachment of 2 GB in 2 MB, refused as it passes what may be unpacked."""
        spaces = _packed(b" " * 1024 * 1024, times=2048)
        with self.assertLogs("wad.factur_x", "WARNING"):
            self._unread(pdf(spaces).replace(b"/Type /EmbeddedFile\n", b"/Type /EmbeddedFile /Filter /FlateDecode\n"))

    def test_a_small_pdf_that_fills_its_reader_s_memory(self) -> None:
        """A cross-reference table of 1.8 million objects in 5 KB."""
        with self.assertLogs("wad.factur_x", "WARNING") as logged:
            self._unread(_crowded(1_800_000))

        assert logged.output == ["WARNING:wad.factur_x:An invoice's PDF could not be read: exit code 1"]

    def test_a_small_pdf_that_keeps_its_reader_busy(self) -> None:
        """One of 600,000, whose process is stopped once it has taken the time it may: here a second,
        less than it needs."""
        reader = Path(self.enterContext(tempfile.TemporaryDirectory())) / "reader.py"
        reader.write_text(
            factur_x.ATTACHMENT_READER.read_text().replace(
                f"CPU_SECONDS = {pdf_attachment.CPU_SECONDS}", "CPU_SECONDS = 1"
            )
        )
        with (
            patch.object(factur_x, "ATTACHMENT_READER", reader),
            self.assertLogs("wad.factur_x", "WARNING") as logged,
        ):
            self._unread(_crowded(600_000))

        assert logged.output == ["WARNING:wad.factur_x:An invoice's PDF could not be read: exit code -9"]

    def test_a_pdf_that_takes_too_long(self) -> None:
        with patch.object(factur_x, "SECONDS", 0.01), self.assertLogs("wad.factur_x", "WARNING") as logged:
            self._unread(pdf(cii()))

        assert logged.output == ["WARNING:wad.factur_x:An invoice's PDF took too long to read"]

    def test_the_largest_pdf_is_read(self) -> None:
        content = pdf(cii())

        assert self._read(content + b"\n%" + b"x" * (uploads.LARGEST - len(content) - 2))["fields"] == FILLED

    def test_a_pdf_whose_turn_does_not_come(self) -> None:
        """Others are read one at a time, and this one is given up on rather than waited for."""
        with (
            patch.object(turns, "TURN", 0),
            factur_x._ATTACHING,
            patch.object(factur_x.subprocess, "run") as started,
        ):
            assert self._read(pdf(cii())) == {"fields": {}, "notes": [purchase_reading.BUSY]}

        started.assert_not_called()
        assert self._read(pdf(cii()))["fields"] == FILLED

    def test_a_crash_of_the_reader_leaves_no_image_of_its_memory(self) -> None:
        """The process takes the limit on core dumps itself, whatever the machine's is."""
        code = (
            "import resource, runpy, sys\n"
            "runpy.run_path(sys.argv[1], run_name='__main__')\n"
            "print(resource.getrlimit(resource.RLIMIT_CORE))"
        )
        done = subprocess.run(
            [sys.executable, "-c", code, str(factur_x.ATTACHMENT_READER)], input=pdf(), capture_output=True, check=True
        )

        assert done.stdout == b"(0, 0)\n"


class RequestTests(PurchaseReadingTestCase):
    """Whose request is answered, and which file is taken."""

    def test_one_account_is_limited_to_so_many_an_hour(self) -> None:
        """A file refused before it is read doesn't count, and the next is not read."""
        with patch.object(views, "PURCHASE_READS", 1):
            self._sent(b"PK an archive")
            assert self._sent(pdf(cii())).json()["fields"] == FILLED

            refused = self._sent(pdf(cii()))

        assert refused.status_code == 429
        assert refused.json() == {"fields": {}, "notes": [views.TOO_MANY_READS]}

    def test_which_fields_a_pdf_filled_in_comes_back_with_a_form_refused(self) -> None:
        """So another PDF still replaces them (static/js/purchase-pdf.js)."""
        response = self._add(invoice_date="", pdf_filled='{"invoice_number": "R-100"}')

        self.assertContains(response, 'value="{&quot;invoice_number&quot;: &quot;R-100&quot;}"')

    def test_the_files_the_form_refuses(self) -> None:
        for content, refusal in (
            (None, "Choose a PDF file."),
            (b"PK an archive", "Choose a PDF file."),
            (b"%PDF-" + b"0" * uploads.LARGEST, "Choose a file under 5 MB."),
        ):
            with self.subTest(refusal):
                assert self._sent(content).json() == {"errors": {"file": refusal}}

    def test_a_seller_whose_vat_is_not_kept_here(self) -> None:
        Seller.objects.filter(pk=self.seller.pk).update(vat_registered_from=None)

        assert self._sent(pdf(cii())).status_code == 404

    def test_a_visitor_and_a_request_from_elsewhere(self) -> None:
        address = reverse("purchase_read", kwargs={"pk": self.seller.pk})
        assert Client().post(address).status_code == 302

        strict = Client(enforce_csrf_checks=True)
        strict.force_login(self.user)
        assert strict.post(address).status_code == 403

    def test_only_the_form_adding_a_purchase_reads_its_pdf(self) -> None:
        address = reverse("purchase_read", kwargs={"pk": self.seller.pk})
        purchase = self._added()

        added = self.client.get(reverse("purchase_create", kwargs={"pk": self.seller.pk}))
        changed = self.client.get(reverse("purchase_edit", kwargs={"pk": purchase.pk}))

        self.assertContains(added, f'data-reads="{address}"')
        self.assertNotContains(changed, "data-reads")

    def test_only_a_post_is_answered(self) -> None:
        assert self.client.get(reverse("purchase_read", kwargs={"pk": self.seller.pk})).status_code == 405


def _packed(part: bytes, *, times: int) -> bytes:
    """A part repeated, compressed as a PDF's streams are."""
    packer = zlib.compressobj(9)

    return b"".join(packer.compress(part) for _ in range(times)) + packer.flush()


def _crowded(objects: int) -> bytes:
    """A PDF of nothing but a cross-reference stream listing so many objects, all at one place."""
    entry = b"\x01\x00\x10"
    stream = _packed(entry * 100_000, times=objects // 100_000)
    described = b"/Type /XRef /Size %d /W [1 1 1] /Root 2 0 R /Filter /FlateDecode /Length %d" % (objects, len(stream))
    head = b"%PDF-1.7\n"

    return b"%s1 0 obj\n<<%s>>\nstream\n%s\nendstream\nendobj\nstartxref\n%d\n%%%%EOF\n" % (
        head,
        described,
        stream,
        len(head),
    )
