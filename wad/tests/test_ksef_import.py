"""Importing the invoices issued in KSeF before the first month in Work Another Day.

The taxpayer of `test_register_entries`: in business since January of the year before the year
under test, joining in July of it. The invoices of January to June were issued by another tool,
which sent them to KSeF; here they are put into the fake KSeF as that tool would, and read back
from it as register entries.
"""

from __future__ import annotations

import dataclasses
import datetime
import decimal
import functools
import os
import time
from typing import TYPE_CHECKING
from unittest import mock

import pytest
from django.conf import settings
from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from ksef2 import (
    Client,
    Environment,
    ExceptionCode,
    FormSchema,
    KSeFApiError,
    KSeFPermissionDeniedError,
    KSeFRateLimitError,
)
from ksef2.clients import ExportedInvoices
from ksef2.raw import spec

from wad import entries, ewidencja, keys, nbp
from wad.calendar_utils import today_in_poland
from wad.fakes import fa3
from wad.fakes.ksef import Ksef, Outcome
from wad.ksef import reading
from wad.models import RYCZALT_RATE, RegisterEntry, RyczaltRate, Seller
from wad.tests.clock import today_is
from wad.tests.factories import log_in, seal_token
from wad.tests.http import NBP_API
from wad.tests.ksef import sandbox_taxpayer, talking_to
from wad.tests.taxpayer import YEAR
from wad.tests.test_register_entries import KSEF_NUMBER, EntriesTestCase, _row

if TYPE_CHECKING:
    from ksef2.clients import OnlineSessionClient
    from ksef2.models import InvoiceStatusInfo

D = decimal.Decimal

TOKEN = "test-token"


NIP = "5206611611"

SELLER = fa3.Business("Sarniecki Software", "PL", NIP, "ul. Przykladowa 1")
GERMAN_BUYER = fa3.Business("Beispiel GmbH", "DE", "123456789", "Teststr. 1")
POLISH_BUYER = fa3.Business("Odra Software sp. z o.o.", "PL", "1234563218", "ul. B 1")

# The taxpayer's invoices another tool issued: 1,000 EUR to a German business unless told otherwise.
invoice_xml = functools.partial(
    fa3.invoice, seller=SELLER, buyer=GERMAN_BUYER, currency="EUR", price="1000.00", service="Software development"
)

# Sending one to the fake KSeF as that tool does.
issued_elsewhere = functools.partial(fa3.issued_elsewhere, nip=NIP)


class ImportTestCase(EntriesTestCase):
    def setUp(self) -> None:
        super().setUp()

        self.data_key = seal_token(self.seller, TOKEN)
        log_in(self.client, self.user, self.data_key)

        self.talking = talking_to()
        self.ksef = self.talking.__enter__()
        self.addCleanup(self.talking.__exit__, None, None, None)

    def _elsewhere(
        self,
        number: str,
        month: int,
        *,
        issued: datetime.date | None = None,
        domestic: bool = False,
        service: str = "Software development",
    ) -> str:
        """An invoice another tool issued for a month of the year, on the 2nd of the next unless
        told otherwise, billing the month: 1,000 EUR with NBP's rate for it published, or 5,000 PLN
        to a Polish buyer."""
        start = datetime.date(YEAR, month, 1)
        end = (start + datetime.timedelta(days=31)).replace(day=1) - datetime.timedelta(days=1)
        if not domestic:
            self.publisher.add_rate("EUR", end - datetime.timedelta(days=1), "4.2000")
        xml = invoice_xml(
            number,
            issued=issued or end + datetime.timedelta(days=2),
            period=(start, end),
            currency="PLN" if domestic else "EUR",
            price="5000.00" if domestic else "1000.00",
            buyer=POLISH_BUYER if domestic else GERMAN_BUYER,
            service=service,
        )

        return issued_elsewhere(self.ksef, self.user.pk, xml)

    def _change_rate(self, entry: RegisterEntry):  # noqa: ANN202
        """Change an entry's rate to 8.5% through its form, the rest as it is."""
        return self.client.post(
            reverse("register_entry_edit", kwargs={"pk": entry.pk}),
            {
                "revenue_date": entry.revenue_date.isoformat(),
                "entered_on": entry.entered_on.isoformat(),
                "document": entry.document,
                "ksef_number": entry.ksef_number,
                "amount": f"{entry.amount}",
                "rate": "8.5",
            },
            follow=True,
        )

    def _import(self, rate: str = "12"):  # noqa: ANN202
        return self.client.post(
            reverse("register_entries_import", kwargs={"pk": self.seller.pk}), {"rate": rate}, follow=True
        )


class ImportTests(ImportTestCase):
    def test_an_import_making_the_year_too_long_leaves_it_as_it_was(self) -> None:
        self._elsewhere("FV/1", 1)
        self._import()
        self._elsewhere("FV/2", 2)

        with mock.patch.object(entries, "MOST_ENTRIES", 1):
            response = self._import()

        self.assertContains(response, f"Not imported: the register of {YEAR} can hold 1 entries. This would make 2.")
        assert RegisterEntry.objects.get().document == "FV/1"

    def test_a_net_amount_too_large_to_keep_is_refused(self) -> None:
        """At a low rate, a net amount whose PLN amount the register takes can itself be too large
        to keep."""
        start, end = datetime.date(YEAR, 1, 1), datetime.date(YEAR, 1, 31)
        self.publisher.add_rate("HUF", end - datetime.timedelta(days=1), "0.010800")
        xml = invoice_xml(
            "FV/1",
            issued=end + datetime.timedelta(days=2),
            period=(start, end),
            currency="HUF",
            price="1000000000000.00",
        )
        issued_elsewhere(self.ksef, self.user.pk, xml)

        response = self._import()

        self.assertContains(response, "invoice FV/1 is too large to import. Check it in KSeF.")
        assert not RegisterEntry.objects.exists()

    def test_the_invoices_before_the_first_month_are_added(self) -> None:
        january = self._elsewhere("FV/1", 1, service="Software development")
        march = self._elsewhere("FV/3", 3, domestic=True, service="Usługi IT")
        # Billing July, the first month, and issued in it.
        self._elsewhere("FV/7", 7, issued=datetime.date(YEAR, 7, 20))

        response = self._import(rate="8.5")

        self.assertContains(
            response, "Added 2 entries. Left out 1 invoice from other months or already in the register."
        )
        first, second = RegisterEntry.objects.order_by("revenue_date")
        assert first.source == RegisterEntry.Source.KSEF
        assert first.kind == RegisterEntry.Kind.DOCUMENT
        assert (first.document, first.ksef_number) == ("FV/1", january)
        assert (first.entered_on, first.revenue_date) == (datetime.date(YEAR, 2, 2), datetime.date(YEAR, 1, 31))
        # 1,000 EUR at 4.2000, NBP's rate for the working day before the end of the month billed.
        assert (first.amount, first.rate) == (D("4200.00"), D("8.5"))
        assert (first.buyer_country, first.buyer_tax_id) == ("DE", "123456789")
        assert first.note == "Software development"
        # The net amount, the VAT on it left out.
        assert (second.ksef_number, second.amount) == (march, D("5000.00"))
        assert (second.buyer_country, second.buyer_tax_id) == ("PL", "1234563218")
        assert ewidencja.register(self.seller, YEAR).revenue == D("9200.00")

    def test_the_invoices_are_added_at_the_rate_that_rises(self) -> None:
        self._elsewhere("FV/1", 1)

        self._import(rate="8.50-rising")

        entry = RegisterEntry.objects.get()
        assert (entry.rate, entry.rate_rises) == (D("8.50"), True)

    def test_an_invoice_issued_here_is_left_out(self) -> None:
        record = self._issued(3)
        self._elsewhere(record.number, 3)
        self._elsewhere("FV/1", 1)

        response = self._import()

        self.assertContains(response, "Added 1 entry. Left out 1")
        assert list(RegisterEntry.objects.values_list("document", flat=True)) == ["FV/1"]

    def test_an_invoice_entered_from_the_other_tool_is_left_out(self) -> None:
        by_ksef_number = self._elsewhere("FV/1", 1)
        self._elsewhere("FV/2", 2)
        self._elsewhere("FV/3", 3)
        self._entry(document="FV 1/2026", ksef_number=by_ksef_number, amount=D("4199.99"))
        self._entry(document="FV/2", source=RegisterEntry.Source.UPLOADED, amount=D("4100.00"))

        response = self._import()

        self.assertContains(response, "Added 1 entry. Left out 2 invoices from other months")
        assert sorted(RegisterEntry.objects.values_list("document", "amount")) == [
            ("FV 1/2026", D("4199.99")),
            ("FV/2", D("4100.00")),
            ("FV/3", D("4200.00")),
        ]

    def test_an_fx_difference_on_an_invoice_does_not_stand_for_it(self) -> None:
        ksef_number = self._elsewhere("FV/1", 1)
        self._entry(
            document="FV/1",
            kind=RegisterEntry.Kind.DIFFERENCE,
            ksef_number=ksef_number,
            revenue_date=datetime.date(YEAR, 3, 4),
            amount=D("-12.00"),
        )

        self.assertContains(self._import(), "Added 1 entry.")

    def test_a_currency_nbp_does_not_quote_in_table_a_is_left_to_the_seller(self) -> None:
        start, end = datetime.date(YEAR, 1, 1), datetime.date(YEAR, 1, 31)
        issued_elsewhere(self.ksef, self.user.pk, invoice_xml("FV/1", issued=end, period=(start, end)))
        self._elsewhere("FV/2", 2)

        response = self._import()

        self.assertContains(response, "Added 1 entry. This invoice could not be imported. Add it yourself: FV/1.")
        assert list(RegisterEntry.objects.values_list("document", flat=True)) == ["FV/2"]

    def test_nbp_is_asked_once_for_a_day_it_quotes_no_rate_for(self) -> None:
        start, end = datetime.date(YEAR, 1, 1), datetime.date(YEAR, 1, 31)
        for number in ("FV/1", "FV/2"):
            issued_elsewhere(self.ksef, self.user.pk, invoice_xml(number, issued=end, period=(start, end)))
        self._elsewhere("FV/3", 3)

        self.assertContains(self._import(), "These could not be imported. Add them yourself: FV/1, FV/2.")
        asked = [request for request in self.publisher.requests if request.url.host == NBP_API]
        # Ten days back for January's rate, then March's at once.
        assert len(asked) == 11

    def test_an_entry_deleted_while_importing_refuses_the_import(self) -> None:
        self._elsewhere("FV/1", 1)
        self._elsewhere("FV/2", 2)
        typed = self._entry(document="FV/1")
        converted = entries._in_pln

        def deleting(sales: list[reading.Sale]) -> object:
            typed.delete()
            return converted(sales)

        with mock.patch.object(entries, "_in_pln", side_effect=deleting):
            response = self._import()

        self.assertContains(response, "Not imported: the register changed while importing. Import again.")
        assert not RegisterEntry.objects.exists()

    def test_an_invoice_entered_under_another_ksef_number_refuses_the_import(self) -> None:
        self._elsewhere("FV/1", 1)
        self._elsewhere("FV/2", 2)
        self._entry(document="FV/1", ksef_number=KSEF_NUMBER)

        response = self._import()

        self.assertContains(
            response,
            "Not imported: invoice FV/1 is in the register with a different KSeF number. "
            "Correct or delete its entry, then import again.",
        )
        assert RegisterEntry.objects.count() == 1

    def test_importing_again_replaces_the_last_imports_entries_and_keeps_the_rest(self) -> None:
        self._elsewhere("FV/1", 1)
        typed = self._entry(document="FV/TYPED")
        self._import()
        RegisterEntry.objects.filter(document="FV/1").update(amount=D(1))

        self._import()

        assert sorted(RegisterEntry.objects.values_list("document", "amount")) == [
            ("FV/1", D("4200.00")),
            (typed.document, typed.amount),
        ]

    def test_an_entry_replaced_keeps_when_its_vat_was_put_in_its_months(self) -> None:
        """So a JPK_V7M filed since asks for no correction, unless the entry is in another month's VAT."""
        self.seller.vat_registered_from = datetime.date(YEAR, 1, 1)
        self.seller.save()
        self._elsewhere("FV/6", 6, domestic=True)
        self._import("5.5")
        first = RegisterEntry.objects.get()
        issued = first.entered_on
        row = _row(
            datetime.date(YEAR, 6, 30),
            "FV/6",
            "5000.00",
            rate=D("5.5"),
            counterparty_country="PL",
            counterparty_tax_id=POLISH_BUYER.tax_id,
        )

        self._import("5.5")
        imported = RegisterEntry.objects.get()
        assert (imported.pk == first.pk, imported.vat_months_changed_at) == (False, first.vat_months_changed_at)

        self._import("12")
        self._import("5.5")
        moved = RegisterEntry.objects.get().vat_months_changed_at
        assert moved > first.vat_months_changed_at

        self._upload(self._file(dataclasses.replace(row, entered_on=issued)))
        assert RegisterEntry.objects.get().vat_months_changed_at == moved
        self._upload(self._file(dataclasses.replace(row, entered_on=issued, note="Site A")))
        assert RegisterEntry.objects.get().vat_months_changed_at == moved

    def test_an_imported_entry_changed_in_its_form_stays(self) -> None:
        self._elsewhere("FV/1", 1)
        self._import()
        entry = RegisterEntry.objects.get()

        self._change_rate(entry)
        response = self._import()

        self.assertContains(response, "Not imported: nothing to add.")
        entry.refresh_from_db()
        assert (entry.source, entry.changed, entry.rate) == (RegisterEntry.Source.KSEF, True, D("8.5"))

    def test_an_entry_replaced_since_it_was_read_is_not_saved_again(self) -> None:
        self._elsewhere("FV/1", 1)
        self._import()
        entry = RegisterEntry.objects.get()
        self._import()

        # Read just before the import replaced it.
        with mock.patch("wad.views._taxpayers_entry", return_value=entry):
            response = self._change_rate(entry)

        assert response.status_code == 404
        assert RegisterEntry.objects.get().rate == D(12)

    def test_corrections_and_advance_invoices_are_left_to_the_seller(self) -> None:
        for number, kind in (("KOR/1", "KOR"), ("ZAL/1", "ZAL")):
            xml = invoice_xml(number, issued=datetime.date(YEAR, 3, 10), period=None)
            issued_elsewhere(self.ksef, self.user.pk, xml.replace(b">VAT<", f">{kind}<".encode()))
        self._elsewhere("FV/1", 1)

        response = self._import()

        self.assertContains(response, "Added 1 entry. These could not be imported. Add them yourself: KOR/1, ZAL/1.")
        assert list(RegisterEntry.objects.values_list("document", flat=True)) == ["FV/1"]

    def test_a_correction_alone_is_only_listed_to_add(self) -> None:
        xml = invoice_xml("KOR/1", issued=datetime.date(YEAR, 3, 10), period=None)
        issued_elsewhere(self.ksef, self.user.pk, xml.replace(b">VAT<", b">KOR<"))

        self.assertContains(
            self._import(),
            "Not imported: nothing to add. This invoice could not be imported. Add it yourself: KOR/1.",
        )

    def test_an_invoice_issued_the_year_before_for_january_is_added(self) -> None:
        """January billed in advance, in December. December's own, and a correction issued then, are
        of the year before: neither added, nor counted, nor listed to enter."""
        december = datetime.date(YEAR - 1, 12, 15)
        january = self._elsewhere("FV/12/2", 1, issued=december)
        billed = (datetime.date(YEAR - 1, 12, 1), datetime.date(YEAR - 1, 12, 31))
        issued_elsewhere(self.ksef, self.user.pk, invoice_xml("FV/12/1", issued=december, period=billed))
        correction = invoice_xml("KOR/12", issued=december, period=None).replace(b">VAT<", b">KOR<")
        issued_elsewhere(self.ksef, self.user.pk, correction)

        response = self._import()

        self.assertContains(response, "Added 1 entry.")
        self.assertNotContains(response, "Left out")
        self.assertNotContains(response, "KOR/12")
        entry = RegisterEntry.objects.get()
        assert (entry.ksef_number, entry.entered_on, entry.revenue_date) == (
            january,
            december,
            datetime.date(YEAR, 1, 31),
        )

    def test_a_correction_issued_the_year_before_for_january_is_listed(self) -> None:
        """The invoice it corrects is added at its own amount, so the correction is left to enter."""
        december = datetime.date(YEAR - 1, 12, 15)
        self._elsewhere("FV/12/2", 1, issued=december)
        january = (datetime.date(YEAR, 1, 1), datetime.date(YEAR, 1, 31))
        xml = invoice_xml("KOR/12", issued=december, period=january).replace(b">VAT<", b">KOR<")
        issued_elsewhere(self.ksef, self.user.pk, xml)

        self.assertContains(
            self._import(), "Added 1 entry. This invoice could not be imported. Add it yourself: KOR/12."
        )

    def test_an_invoice_issued_the_year_before_for_a_month_kept_here_is_not_counted(self) -> None:
        december = datetime.date(YEAR - 1, 12, 15)
        quarter = (datetime.date(YEAR, 7, 1), datetime.date(YEAR, 9, 30))
        issued_elsewhere(self.ksef, self.user.pk, invoice_xml("FV/12", issued=december, period=quarter))

        self.assertContains(self._import(), "Not imported: KSeF has no invoices you issued from 1 January")

    def test_an_unreadable_invoice_is_listed_only_from_the_first_day_on(self) -> None:
        """Only its KSeF number says when it was issued: one of the year before is not to be added."""
        before, since = (f"{self.seller.nip}-{day}-0A1B2C3D4E5F-7A" for day in (f"{YEAR - 1}1231", f"{YEAR}0101"))
        unread = [reading.Sale(ksef_number=before), reading.Sale(ksef_number=since)]

        with mock.patch("wad.ksef.reading.sales", return_value=unread):
            response = self._import()

        self.assertContains(response, f"Add it yourself: {since}.")

    def test_only_invoices_of_the_year_before_are_none(self) -> None:
        billed = (datetime.date(YEAR - 1, 12, 1), datetime.date(YEAR - 1, 12, 31))
        xml = invoice_xml("FV/12", issued=datetime.date(YEAR - 1, 12, 31), period=billed)
        issued_elsewhere(self.ksef, self.user.pk, xml)

        self.assertContains(
            self._import(), f"Not imported: KSeF has no invoices you issued from 1 January to 31 July {YEAR}."
        )

    def test_a_refusal_counts_what_it_left_out_apart_from_what_to_add(self) -> None:
        self._elsewhere("FV/7", 7, issued=datetime.date(YEAR, 7, 20))
        xml = invoice_xml("KOR/1", issued=datetime.date(YEAR, 3, 10), period=None)
        issued_elsewhere(self.ksef, self.user.pk, xml.replace(b">VAT<", b">KOR<"))

        self.assertContains(
            self._import(),
            "Not imported: nothing to add. Left out 1 invoice from other months or already in the register. "
            "This invoice could not be imported. Add it yourself: KOR/1.",
        )

    def test_nothing_to_add_changes_nothing(self) -> None:
        self._elsewhere("FV/7", 7, issued=datetime.date(YEAR, 7, 20))
        typed = self._entry()

        response = self._import()

        self.assertContains(
            response, "Not imported: nothing to add. Left out 1 invoice from other months or already in the register."
        )
        assert list(RegisterEntry.objects.all()) == [typed]

    def test_no_invoices_in_ksef_is_said(self) -> None:
        self.assertContains(
            self._import(), f"Not imported: KSeF has no invoices you issued from 1 January to 31 July {YEAR}."
        )

    def test_an_invoice_the_fake_did_not_accept_is_not_given_a_ksef_number(self) -> None:
        """Sending one the fake refuses, as /fake/ can choose for the next invoice, raises with the
        reason rather than giving an empty KSeF number."""
        self.ksef.answer_next(Outcome.REFUSE, "Bad seller")
        xml = invoice_xml("FV/1", issued=datetime.date(YEAR, 2, 2), period=None)

        with self.assertRaisesMessage(RuntimeError, "The fake KSeF did not accept the invoice: refused Bad seller."):
            issued_elsewhere(self.ksef, self.user.pk, xml)

    def test_an_invoice_sent_twice_is_not_given_a_ksef_number_the_second_time(self) -> None:
        """The fake takes the second as a duplicate of the first, which carries the first one's KSeF
        number, and sending it raises rather than passing that number off as a new invoice's."""
        xml = invoice_xml("FV/1", issued=datetime.date(YEAR, 2, 2), period=None)
        issued_elsewhere(self.ksef, self.user.pk, xml)

        with self.assertRaisesMessage(RuntimeError, "The fake KSeF did not accept the invoice: duplicate"):
            issued_elsewhere(self.ksef, self.user.pk, xml)

    def test_another_accounts_invoices_are_not_read(self) -> None:
        stranger = User.objects.create_user(username="stranger")
        issued_elsewhere(self.ksef, stranger.pk, invoice_xml("FV/1", issued=datetime.date(YEAR, 2, 2), period=None))

        self.assertContains(self._import(), "Not imported: KSeF has no invoices")

    def test_a_token_that_cannot_read_is_to_be_replaced(self) -> None:
        self._elsewhere("FV/1", 1)
        self.ksef.answer_next(Outcome.REFUSE_READ)

        response = self._import()

        self.assertContains(
            response,
            "Not imported: your KSeF token can only send invoices. Generate one with Przeglądanie faktur too "
            "and enter it on the seller&#x27;s page.",
        )
        assert not RegisterEntry.objects.exists()

    def test_a_token_ksef_refuses_is_to_be_replaced(self) -> None:
        self.ksef.answer_next(Outcome.REFUSE_TOKEN)

        self.assertContains(self._import(), "Not imported: KSeF refused your token.")

    def test_an_export_still_being_prepared_is_given_up_on(self) -> None:
        self._elsewhere("FV/1", 1)
        processing = reading.EXPORTING

        def still_exporting(*_args: object) -> object:
            return mock.Mock(status=mock.Mock(code=processing), package=None)

        with mock.patch.object(Ksef, "export_status", still_exporting), mock.patch.object(reading, "WAIT", 0):
            response = self._import()

        self.assertContains(
            response, "Not imported: KSeF is still preparing your invoices. Try again in a few minutes."
        )

    def test_an_export_ksef_cut_short_is_refused_before_it_is_downloaded(self) -> None:
        """And one too large to hold in memory."""
        self._elsewhere("FV/1", 1)

        for package in (
            mock.Mock(is_truncated=True, size=1),
            mock.Mock(is_truncated=False, size=reading.LARGEST_PACKAGE + 1),
        ):
            status = mock.Mock(status=mock.Mock(code=reading.EXPORTED), package=package)
            with (
                self.subTest(size=package.size),
                mock.patch.object(Ksef, "export_status", return_value=status),
                mock.patch.object(Ksef, "package") as downloaded,
            ):
                response = self._import()

                self.assertContains(
                    response, "Not imported: KSeF holds too many invoices to import. Upload a JPK_EWP instead."
                )
                downloaded.assert_not_called()
                assert not RegisterEntry.objects.exists()

    def test_an_export_ready_without_a_package_refuses_the_whole_import(self) -> None:
        """One window's invoices missing would read as invoices no longer in KSeF."""
        self._elsewhere("FV/1", 1)
        export_status = Ksef.export_status
        references: list[str] = []

        def second_without_a_package(ksef: Ksef, environment: str, nip: str, reference: str) -> object:
            if reference not in references:
                references.append(reference)
            if references.index(reference) == 1:
                return mock.Mock(status=mock.Mock(code=reading.EXPORTED), package=None)

            return export_status(ksef, environment, nip, reference)

        with (
            mock.patch.object(Ksef, "export_status", autospec=True, side_effect=second_without_a_package),
            self.assertLogs("wad.ksef.reading", "WARNING"),
        ):
            response = self._import()

        self.assertContains(response, "Not imported: KSeF could not provide your invoices. Try again later.")
        assert not RegisterEntry.objects.exists()

    def test_an_export_downloaded_without_a_package_refuses_the_whole_import(self) -> None:
        """The library looks at an export's status once more to download it, and that look's
        package is the one downloaded."""
        self._elsewhere("FV/1", 1)
        export_status = Ksef.export_status
        asked: list[str] = []

        def ready_then_without_a_package(ksef: Ksef, environment: str, nip: str, reference: str) -> object:
            asked.append(reference)
            if asked.count(reference) == 2:
                return mock.Mock(status=mock.Mock(code=reading.EXPORTED), package=None)

            return export_status(ksef, environment, nip, reference)

        with (
            mock.patch.object(Ksef, "export_status", autospec=True, side_effect=ready_then_without_a_package),
            self.assertLogs("wad.ksef.reading", "WARNING"),
        ):
            response = self._import()

        self.assertContains(response, "Not imported: KSeF could not provide your invoices. Try again later.")
        assert not RegisterEntry.objects.exists()

    def test_an_export_ksef_could_not_prepare_is_logged_with_its_status(self) -> None:
        def failed(*_args: object) -> object:
            return mock.Mock(status=mock.Mock(code=415, description="Błąd odszyfrowania klucza"), package=None)

        with mock.patch.object(Ksef, "export_status", failed), self.assertLogs("wad.ksef.reading", "WARNING") as logs:
            response = self._import()

        self.assertContains(response, "Not imported: KSeF could not provide your invoices. Try again later.")
        assert logs.records[0].getMessage().endswith(": 415 Błąd odszyfrowania klucza")

    def test_a_package_the_library_cannot_open_is_said_as_ksefs_failure(self) -> None:
        """A malformed archive, or one holding a link, which the library refuses to open."""
        self._elsewhere("FV/1", 1)
        unopened = ValueError("Archive entry FV1.xml is a link.")

        with (
            mock.patch.object(ExportedInvoices, "invoices", side_effect=unopened),
            self.assertLogs("wad.ksef.reading", "WARNING"),
        ):
            response = self._import()

        self.assertContains(response, "Not imported: KSeF could not provide your invoices. Try again later.")

    def test_ksef_limiting_the_wait_for_an_export_says_when_to_try_again(self) -> None:
        limited = KSeFRateLimitError(90, "Too many requests")
        with mock.patch.object(Ksef, "export_status", side_effect=limited):
            response = self._import()

        self.assertContains(response, "Not imported: KSeF is limiting requests. Try again in 2 minutes.")

    def test_ksef_limiting_requests_says_when_to_try_again(self) -> None:
        with mock.patch.object(Ksef, "schedule_export", side_effect=KSeFRateLimitError(90, "Too many requests")):
            response = self._import()

        self.assertContains(response, "Not imported: KSeF is limiting requests. Try again in 2 minutes.")

    def test_an_answer_ksef_gives_no_invoices_with_is_said(self) -> None:
        error = KSeFApiError(400, ExceptionCode.VALIDATION_ERROR, "'dateRange' must not exceed 100 days.")
        with mock.patch.object(Ksef, "schedule_export", side_effect=error), self.assertLogs("wad.ksef.reading"):
            response = self._import()

        self.assertContains(response, "Not imported: KSeF could not provide your invoices. Try again later.")

    def test_nbp_unreachable_changes_nothing(self) -> None:
        self._elsewhere("FV/1", 1)
        self.publisher.unreachable(NBP_API)

        response = self._import()

        self.assertContains(response, "Not imported: NBP's exchange rate for invoice FV/1 could not be fetched.")
        assert not RegisterEntry.objects.exists()

    def test_a_seller_without_a_token_is_refused(self) -> None:
        Seller.objects.filter(pk=self.seller.pk).update(ksef_token_sealed=b"")

        self.assertContains(self._import(), "Not imported: add a KSeF token on the seller&#x27;s page.")

    def test_a_session_without_the_data_key_logs_in_again(self) -> None:
        del self.client.cookies[keys.COOKIE_NAME]

        response = self._import()

        self.assertContains(response, "Log in again to import from KSeF.")
        assert "_auth_user_id" not in self.client.session

    def test_a_rate_the_register_does_not_take_is_refused(self) -> None:
        self.assertContains(self._import(rate="13"), "Not imported: choose a rate.")

    def test_a_first_month_in_january_offers_no_import(self) -> None:
        self.seller.first_month = datetime.date(YEAR, 1, 1)
        self.seller.save()

        assert self._import().status_code == 404


class UploadAfterImportTests(ImportTestCase):
    def test_an_upload_replaces_what_an_import_added_for_the_same_invoices(self) -> None:
        by_number = self._elsewhere("FV/1", 1)
        self._elsewhere("FV/2", 2)
        self._import()

        self._upload(self._file(_row(datetime.date(YEAR, 1, 31), "FV/1", "4180.00")))

        assert sorted(RegisterEntry.objects.values_list("document", "source", "amount")) == [
            ("FV/1", RegisterEntry.Source.UPLOADED, D("4180.00")),
            ("FV/2", RegisterEntry.Source.KSEF, D("4200.00")),
        ]
        assert not RegisterEntry.objects.filter(ksef_number=by_number).exists()

    def test_an_upload_replaces_an_imported_entry_changed_since(self) -> None:
        self._elsewhere("FV/1", 1)
        self._import()
        self._change_rate(RegisterEntry.objects.get())

        self._upload(self._file(_row(datetime.date(YEAR, 1, 31), "FV/1", "4180.00")))

        assert list(RegisterEntry.objects.values_list("source", "amount")) == [
            (RegisterEntry.Source.UPLOADED, D("4180.00"))
        ]

    def test_an_fx_difference_uploaded_leaves_the_imported_invoice(self) -> None:
        ksef_number = self._elsewhere("FV/1", 1)
        self._import()

        self._upload(
            self._file(
                _row(
                    datetime.date(YEAR, 3, 4),
                    "FV/1",
                    "-12.00",
                    ksef_number=ksef_number,
                    note="Różnica kursowa od należności",
                )
            )
        )

        assert sorted(RegisterEntry.objects.values_list("kind", "amount")) == [
            (RegisterEntry.Kind.DIFFERENCE, D("-12.00")),
            (RegisterEntry.Kind.DOCUMENT, D("4200.00")),
        ]

    def test_an_fx_difference_uploaded_first_leaves_the_invoice_to_import(self) -> None:
        ksef_number = self._elsewhere("FV/1", 1)
        self._upload(
            self._file(
                _row(
                    datetime.date(YEAR, 3, 4),
                    "FV/1",
                    "-12.00",
                    ksef_number=ksef_number,
                    note="Różnica kursowa od należności",
                )
            )
        )

        self.assertContains(self._import(), "Added 1 entry.")
        assert RegisterEntry.objects.count() == 2

    def test_an_upload_leaves_an_imported_entry_changed_into_an_fx_difference(self) -> None:
        self._elsewhere("FV/1", 1)
        self._import()
        RegisterEntry.objects.update(kind=RegisterEntry.Kind.DIFFERENCE, changed=True)

        self._upload(self._file(_row(datetime.date(YEAR, 1, 31), "FV/1", "4180.00")))

        assert sorted(RegisterEntry.objects.values_list("kind", "source")) == [
            (RegisterEntry.Kind.DIFFERENCE, RegisterEntry.Source.KSEF),
            (RegisterEntry.Kind.DOCUMENT, RegisterEntry.Source.UPLOADED),
        ]

    def test_an_upload_replaces_an_imported_entry_changed_into_the_fx_difference_it_files(self) -> None:
        self._elsewhere("FV/1", 1)
        self._import()
        RegisterEntry.objects.update(
            kind=RegisterEntry.Kind.DIFFERENCE, revenue_date=datetime.date(YEAR, 3, 4), amount=D("-12.00"), changed=True
        )

        self._upload(
            self._file(
                _row(datetime.date(YEAR, 1, 31), "FV/1", "4180.00"),
                _row(datetime.date(YEAR, 3, 4), "FV/1", "-12.00", note="Różnica kursowa od należności"),
            )
        )

        assert sorted(RegisterEntry.objects.values_list("kind", "source")) == [
            (RegisterEntry.Kind.DIFFERENCE, RegisterEntry.Source.UPLOADED),
            (RegisterEntry.Kind.DOCUMENT, RegisterEntry.Source.UPLOADED),
        ]

    def test_an_imported_entry_whose_ksef_number_was_cleared_is_found_by_its_number(self) -> None:
        ksef_number = self._elsewhere("FV/1", 1)
        self._import()
        RegisterEntry.objects.update(ksef_number="", changed=True)

        self._upload(self._file(_row(datetime.date(YEAR, 1, 31), "FV/1", "4180.00", ksef_number=ksef_number)))

        assert list(RegisterEntry.objects.values_list("source", "amount")) == [
            (RegisterEntry.Source.UPLOADED, D("4180.00"))
        ]

    def test_an_invoice_uploaded_under_another_ksef_number_refuses_the_upload(self) -> None:
        first = self._elsewhere("FV/1", 1)
        self._elsewhere("FV/2", 2)
        self._import()

        response = self._upload(self._file(_row(datetime.date(YEAR, 2, 28), "FV/2", "4100.00", ksef_number=first)))

        self.assertContains(response, "Not uploaded: row 1 (FV/2) has a different KSeF number from the entry imported")
        assert set(RegisterEntry.objects.values_list("source", flat=True)) == {RegisterEntry.Source.KSEF}
        assert RegisterEntry.objects.count() == 2


class PageTests(ImportTestCase):
    def test_the_register_offers_it_at_the_contracts_rate(self) -> None:
        self.contract.ryczalt_rate = D("8.5")
        self.contract.save()

        response = self._register_page()

        self.assertContains(response, 'data-opens="import-dialog">Import from KSeF</button>')
        self.assertContains(response, '<option value="8.50" selected>8.5%</option>', html=False)

    def test_without_a_token_it_says_what_it_needs(self) -> None:
        Seller.objects.filter(pk=self.seller.pk).update(ksef_token_sealed=b"")

        response = self._register_page()

        self.assertContains(response, 'data-opens="import-dialog" disabled>Import from KSeF</button>')
        self.assertContains(response, "Requires a KSeF token.")
        self.assertNotContains(response, 'id="import-dialog"')


class ReadingTests(TestCase):
    def test_a_year_is_four_exports_none_over_99_days(self) -> None:
        ranges = reading.windows(datetime.date(2027, 1, 1), datetime.date(2027, 12, 31))

        assert len(ranges) == 4
        assert ranges[0] == (datetime.date(2027, 1, 1), datetime.date(2027, 4, 9))
        assert ranges[-1][1] == datetime.date(2027, 12, 31)
        assert all((end - start).days < 99 for start, end in ranges)

    def test_a_service_done_after_the_issue_date_is_dated_the_issue_date(self) -> None:
        xml = invoice_xml("FV/1", issued=datetime.date(2027, 3, 10), period=None).replace(
            b"</P_2>", b"</P_2><P_6>2027-03-31</P_6>"
        )

        assert reading.read("K", xml).revenue_date == datetime.date(2027, 3, 10)

    def test_a_service_done_before_the_issue_date_is_dated_that_day(self) -> None:
        xml = invoice_xml("FV/1", issued=datetime.date(2027, 4, 2), period=None).replace(
            b"</P_2>", b"</P_2><P_6>2027-03-31</P_6>"
        )

        assert reading.read("K", xml).revenue_date == datetime.date(2027, 3, 31)

    def test_lines_done_on_one_day_date_it(self) -> None:
        xml = invoice_xml("FV/1", issued=datetime.date(2027, 4, 2), period=None).replace(
            b"</P_7>", b"</P_7><P_6A>2027-03-20</P_6A>"
        )

        assert reading.read("K", xml).revenue_date == datetime.date(2027, 3, 20)

    def test_a_line_with_no_day_of_its_own_was_done_on_the_issue_date(self) -> None:
        xml = invoice_xml("FV/1", issued=datetime.date(2027, 4, 2), period=None)
        row = xml[xml.index(b"<FaWiersz>") : xml.index(b"</FaWiersz>") + len(b"</FaWiersz>")]
        xml = xml.replace(row, row.replace(b"</P_7>", b"</P_7><P_6A>2027-03-31</P_6A>") + row)

        assert not reading.read("K", xml).entered

    def test_lines_done_on_different_days_are_left_to_the_seller(self) -> None:
        xml = invoice_xml("FV/1", issued=datetime.date(2027, 4, 2), period=None)
        row = xml[xml.index(b"<FaWiersz>") : xml.index(b"</FaWiersz>") + len(b"</FaWiersz>")]
        xml = xml.replace(
            row,
            row.replace(b"</P_7>", b"</P_7><P_6A>2027-03-20</P_6A>")
            + row.replace(b"</P_7>", b"</P_7><P_6A>2027-03-27</P_6A>"),
        )

        sale = reading.read("K", xml)

        assert sale.revenue_date is None
        assert not sale.entered

    def test_an_invoice_of_ksef_1_0_is_read_too(self) -> None:
        xml = invoice_xml("FV/1", issued=datetime.date(2026, 1, 20), period=None).replace(
            b"http://crd.gov.pl/wzor/2025/06/25/13775/", b"http://crd.gov.pl/wzor/2023/06/29/12648/"
        )

        sale = reading.read("K", xml)

        assert (sale.number, sale.kind, sale.net, sale.currency) == ("FV/1", "VAT", D("1000.00"), "EUR")
        assert sale.entered

    def test_an_invoice_of_another_schema_is_known_by_its_ksef_number(self) -> None:
        sale = reading.read("5206611611-20270310-0A1B2C3D4E5F-7A", b"<Invoice xmlns='urn:oasis'/>")

        assert sale == reading.Sale(ksef_number="5206611611-20270310-0A1B2C3D4E5F-7A")
        assert not sale.entered

    def test_greece_is_greece(self) -> None:
        """A Greek buyer's VAT number has the prefix EL, which is read back as the country GR."""
        greek = fa3.Business("Paradeigma AE", "GR", "123456789", "Odos 1")
        xml = invoice_xml("FV/1", issued=datetime.date(2027, 3, 10), period=None, buyer=greek)

        assert b"<KodUE>EL</KodUE>" in xml
        assert reading.read("K", xml).buyer_country == "GR"

    def test_on_the_demo_a_token_ksef_generated_reads_from_ksefs_test_environment(self) -> None:
        seller = Seller(user=User(pk=1), nip="5206611611")
        token = "20261202-EC-0123456789-0123456789-AB|nip-5206611611|secret"

        with self.settings(DEMO=True, FAKE_SUBMISSIONS=True):
            assert isinstance(reading._client(seller, token), Client)
            assert not isinstance(reading._client(seller, "any-token"), Client)


class CanReadTests(TestCase):
    """Whether a token can read the seller's invoices, asked before it is saved in Joining mid-year
    with one page of today's metadata, through the fake KSeF."""

    def setUp(self) -> None:
        super().setUp()

        user = User.objects.create_user(username="owner")
        self.seller = Seller.objects.create(user=user, name="Sarniecki Software", country="PL", nip="5206611611")
        self.ksef = self.enterContext(talking_to())

    def test_a_token_that_reads_can(self) -> None:
        assert reading.can_read(self.seller, TOKEN)

    def test_a_token_that_can_only_send_cannot(self) -> None:
        """Refused once, as the fake refuses: the next token asked about reads."""
        self.ksef.answer_next(Outcome.REFUSE_READ)

        assert not reading.can_read(self.seller, TOKEN)
        assert reading.can_read(self.seller, TOKEN)

    def test_a_token_ksef_refuses_is_said(self) -> None:
        self.ksef.answer_next(Outcome.REFUSE_TOKEN)

        with pytest.raises(reading.TokenRefusedError, match="KSeF refused your token"):
            reading.can_read(self.seller, TOKEN)

    def test_ksef_unreachable_is_said(self) -> None:
        self.ksef.answer_next(Outcome.UNREACHABLE)

        with pytest.raises(reading.ReadError, match="KSeF could not be reached") as raised:
            reading.can_read(self.seller, TOKEN)

        assert isinstance(raised.value, reading.UnavailableError)

    def test_a_403_without_the_permission_to_issue_is_no_token_that_sends(self) -> None:
        """Only a 403 for the missing permission to read, the one to issue held, is a token that
        still sends."""
        details = spec.ForbiddenProblemDetails(
            title="Forbidden",
            status=403,
            detail="Brak uprawnień.",
            reasonCode="missing-permissions",
            security={"requiredAnyOfPermissions": ["InvoiceRead"], "presentPermissions": []},
            timestamp=datetime.datetime.now(tz=datetime.UTC),
        )
        refused = KSeFPermissionDeniedError(403, "Forbidden", details)
        with (
            mock.patch.object(Ksef, "search", side_effect=refused),
            self.assertLogs("wad.ksef.reading", "WARNING"),
            pytest.raises(reading.ReadError, match="KSeF refused the request") as raised,
        ):
            reading.can_read(self.seller, TOKEN)

        assert not isinstance(raised.value, reading.ForbiddenError)

    def test_a_403_for_another_missing_permission_is_no_token_that_sends(self) -> None:
        """The permission to issue held, but KSeF names another as missing: not the permission to
        read, so nothing says the token still sends."""
        details = spec.ForbiddenProblemDetails(
            title="Forbidden",
            status=403,
            detail="Brak uprawnień.",
            reasonCode="missing-permissions",
            security={"requiredAnyOfPermissions": ["CredentialsManage"], "presentPermissions": ["InvoiceWrite"]},
            timestamp=datetime.datetime.now(tz=datetime.UTC),
        )
        refused = KSeFPermissionDeniedError(403, "Forbidden", details)
        with (
            mock.patch.object(Ksef, "search", side_effect=refused),
            self.assertLogs("wad.ksef.reading", "WARNING"),
            pytest.raises(reading.AccessDeniedError),
        ):
            reading.can_read(self.seller, TOKEN)

    def test_an_export_refused_for_reading_is_told_apart(self) -> None:
        """The import tells a token that can only send from any other failure, to offer the field
        replacing it."""
        self.ksef.answer_next(Outcome.REFUSE_READ)

        with pytest.raises(reading.ForbiddenError):
            reading.sales(
                self.seller, TOKEN, issued_from=datetime.date(2027, 1, 1), issued_to=datetime.date(2027, 1, 31)
            )


class EntryRatesTests(TestCase):
    def test_the_rate_offered_without_a_contract_rate_is_twelve_percent(self) -> None:
        assert entries.chosen_rate("12") == RyczaltRate(RYCZALT_RATE)


@pytest.mark.live
class PublishedKSeFTests(TestCase):
    """An invoice issued in KSeF's test environment by another tool, imported as an entry.

    Everything else here reads the fake KSeF, which is this application's own account of what
    KSeF's export hands over. This reads the real one: a token generated with both permissions,
    an invoice sent with it as another tool would send it, and the import reading it back. The
    invoice is dated today, as KSeF wants of one sent online, and bills last month, so the first
    month is this one.
    """

    ATTEMPTS = 3
    INTERVAL = 5

    def test_an_invoice_issued_elsewhere_comes_back_as_an_entry(self) -> None:
        assert not settings.FAKE_SUBMISSIONS, "KSeF is the fake, so this would prove nothing about KSeF."

        today = today_in_poland()
        if today.month == 1:
            pytest.skip("Last month is in another year, which an import of this one does not read.")

        taxpayer = self.enterContext(sandbox_taxpayer("invoice_write", "invoice_read"))
        first = today.replace(day=1)
        last_month = (first - datetime.timedelta(days=1)).replace(day=1)
        user = User.objects.create_user(username="live-import")
        seller = Seller.objects.create(
            user=user,
            name="Probe Seller",
            address="ul. Testowa 1",
            country="PL",
            nip=taxpayer.nip,
            # Last month, so the import reads one export: KSeF takes about 20 an hour.
            business_started_on=last_month,
            first_month=first,
            taxes_enabled=True,
        )

        with Client(environment=Environment.TEST) as client:
            authenticated = client.authentication.with_token(ksef_token=taxpayer.token, nip=taxpayer.nip)
            session = authenticated.online_session(form_code=FormSchema.FA3)
            xml = invoice_xml(
                f"LIVE/{os.getpid()}",
                issued=today,
                period=(last_month, first - datetime.timedelta(days=1)),
                seller=dataclasses.replace(SELLER, tax_id=taxpayer.nip),
            )
            sent = session.send_invoice(invoice_xml=xml)
            status = self._settled(session, sent.reference_number)
            session.close()
        assert status.code == 200, status

        with self.settings(KSEF_ENVIRONMENT="TEST"):
            imported = self._imported(seller, taxpayer.token)

        assert imported.added == 1
        entry = RegisterEntry.objects.get(seller=seller)
        assert entry.ksef_number.startswith(taxpayer.nip)
        assert entry.revenue_date == first - datetime.timedelta(days=1)
        assert entry.amount > 0

    def _settled(self, session: OnlineSessionClient, reference: str) -> InvoiceStatusInfo:
        """What KSeF made of the invoice, once it has made something of it."""
        for _ in range(self.ATTEMPTS):
            status = session.get_invoice_status(invoice_reference_number=reference).status
            if status.code >= 200:
                return status
            time.sleep(self.INTERVAL)

        raise AssertionError

    def _imported(self, seller: Seller, token: str) -> entries.Imported:
        """Import until KSeF's export holds the invoice, which it may not the moment it is accepted."""
        for attempt in range(self.ATTEMPTS):
            try:
                return entries.import_from_ksef(seller, token, RyczaltRate(RYCZALT_RATE))
            except entries.ImportRefusedError:
                if attempt == self.ATTEMPTS - 1:
                    raise
                time.sleep(self.INTERVAL)

        raise AssertionError


# The day the money for January's invoice landed: NBP's rate for the working day before it is
# registered where a test needs it.
PAID_ON = datetime.date(YEAR, 3, 10)


class PaymentTests(ImportTestCase):
    """The day an invoice imported in another currency was paid, recorded on its entry, from which
    the register works out its FX difference as it does for an invoice issued here."""

    def _imported(self) -> RegisterEntry:
        """January's invoice, 1,000 EUR at 4.2000, imported."""
        self._elsewhere("FV/1", 1)
        self._import()

        return RegisterEntry.objects.get(document="FV/1")

    def _paid_at(self, mid: str, paid_on: datetime.date = PAID_ON) -> None:
        self.publisher.add_rate("EUR", paid_on - datetime.timedelta(days=1), mid)

    def _pay(self, entry: RegisterEntry, paid_on: str):  # noqa: ANN202
        return self.client.post(
            reverse("register_entry_payment", kwargs={"pk": entry.pk}), {"paid_on": paid_on}, follow=True
        )

    def _differences(self, year: int = YEAR) -> list[ewidencja.Entry]:
        register = ewidencja.register(self.seller, year)

        return [entry for entry in register.entries if entry.kind == ewidencja.EntryKind.DIFFERENCE]

    def test_the_import_keeps_the_currency_and_the_net_amount(self) -> None:
        self._elsewhere("FV/1", 1)
        self._elsewhere("FV/3", 3, domestic=True)

        response = self._import()

        self.assertContains(response, "Added 2 entries. Enter the payment date on each foreign-currency invoice.")
        eur, pln = RegisterEntry.objects.order_by("revenue_date")
        assert (eur.currency, eur.currency_amount, eur.takes_payment) == ("EUR", D("1000.00"), True)
        assert (eur.revenue_rate, eur.revenue_rate_date) == (D("4.2000"), datetime.date(YEAR, 1, 30))
        assert (pln.currency, pln.currency_amount, pln.revenue_rate, pln.takes_payment) == ("", None, None, False)

    def test_the_entry_form_offers_the_payment(self) -> None:
        entry = self._imported()

        response = self.client.get(reverse("register_entry_edit", kwargs={"pk": entry.pk}))

        self.assertContains(response, '<dd class="money">EUR 1\u2009000.00</dd>', html=True)
        self.assertContains(response, 'form="payment-form" class="btn btn-secondary">Record payment</button>')

    def test_a_payment_adds_its_fx_difference_to_the_register(self) -> None:
        entry = self._imported()
        self._paid_at("4.3000")

        response = self._pay(entry, PAID_ON.isoformat())

        self.assertRedirects(response, reverse("register_entry_edit", kwargs={"pk": entry.pk}))
        entry.refresh_from_db()
        assert (entry.paid_on, entry.payment_rate) == (PAID_ON, D("4.3000"))
        assert entry.payment_rate_date == PAID_ON - datetime.timedelta(days=1)
        self.assertContains(response, '<dd class="money">PLN +100.00</dd>', html=True)
        # 1,000 EUR at 4.3000 when paid, less 4,200.00 booked, dated the day it was paid at the
        # entry's rate and linking to it.
        (difference,) = self._differences()
        assert (difference.revenue_date, difference.entered_on) == (PAID_ON, PAID_ON)
        assert (difference.document, difference.amount, difference.rate) == ("FV/1", D("100.00"), D("12"))
        assert (difference.entry_id, difference.note) == (entry.pk, ewidencja.EXCHANGE_DIFFERENCE_NOTE)

    def test_a_payment_in_the_next_year_puts_its_difference_there(self) -> None:
        entry = self._imported()
        paid_on = datetime.date(YEAR + 1, 1, 12)
        self._paid_at("4.1000", paid_on)

        with today_is(paid_on):
            self._pay(entry, paid_on.isoformat())

        assert not self._differences()
        (difference,) = self._differences(YEAR + 1)
        assert difference.amount == D("-100.00")
        assert YEAR + 1 in ewidencja.years(self.seller)

    def test_a_payment_before_the_revenue_date_is_dated_with_it(self) -> None:
        """January's invoice, issued and paid in the December before: converted at the rate before
        the day it was paid, its difference arises with its revenue, in January's year."""
        self.seller.business_started_on = datetime.date(YEAR - 1, 1, 1)
        self.seller.save()
        paid_on = datetime.date(YEAR - 1, 12, 28)
        self._elsewhere("FV/1", 1, issued=datetime.date(YEAR - 1, 12, 15))
        self._import()
        entry = RegisterEntry.objects.get(document="FV/1")
        self._paid_at("4.3000", paid_on)

        self._pay(entry, paid_on.isoformat())

        entry.refresh_from_db()
        assert (entry.paid_on, entry.payment_rate) == (paid_on, D("4.3000"))
        (difference,) = self._differences()
        assert (difference.revenue_date, difference.amount) == (datetime.date(YEAR, 1, 31), D("100.00"))
        assert not self._differences(YEAR - 1)
        assert ewidencja.years(self.seller) == [YEAR]

    def test_a_payment_at_the_booked_rate_adds_no_difference(self) -> None:
        entry = self._imported()
        self._paid_at("4.2000")

        self._pay(entry, PAID_ON.isoformat())

        assert not self._differences()

    def test_saving_the_date_empty_takes_the_payment_off(self) -> None:
        entry = self._imported()
        self._paid_at("4.3000")
        self._pay(entry, PAID_ON.isoformat())

        self._pay(entry, "")

        entry.refresh_from_db()
        assert (entry.paid_on, entry.payment_rate, entry.payment_rate_date) == (None, None, None)
        assert not self._differences()

    def test_an_empty_date_with_no_payment_is_refused(self) -> None:
        entry = self._imported()

        response = self._pay(entry, "")

        self.assertContains(response, "Enter the payment date.")

    def test_a_date_before_the_revenue_or_after_today_is_refused(self) -> None:
        entry = self._imported()

        for paid_on in (datetime.date(YEAR, 1, 30), today_in_poland() + datetime.timedelta(days=1)):
            with self.subTest(paid_on=paid_on):
                response = self._pay(entry, paid_on.isoformat())

                self.assertContains(response, f"Enter a date from 31 January {YEAR} to today.")
                entry.refresh_from_db()
                assert entry.paid_on is None

    def test_a_day_nbp_has_no_rate_for_records_nothing(self) -> None:
        entry = self._imported()

        response = self._pay(entry, PAID_ON.isoformat())

        self.assertContains(response, "NBP has no exchange rate for this date.")
        entry.refresh_from_db()
        assert entry.paid_on is None

    def test_nbp_unreachable_records_nothing(self) -> None:
        entry = self._imported()
        self.publisher.unreachable(NBP_API)

        response = self._pay(entry, PAID_ON.isoformat())

        self.assertContains(response, "exchange rate could not be fetched. Try again later.")
        entry.refresh_from_db()
        assert entry.paid_on is None

    def test_an_invoice_in_pln_takes_no_payment(self) -> None:
        self._elsewhere("FV/3", 3, domestic=True)
        self._import()
        entry = RegisterEntry.objects.get()

        response = self._pay(entry, PAID_ON.isoformat())

        assert response.status_code == 404

    def test_importing_again_keeps_the_payment(self) -> None:
        entry = self._imported()
        self._paid_at("4.3000")
        self._pay(entry, PAID_ON.isoformat())

        self._import()

        again = RegisterEntry.objects.get(document="FV/1")
        assert again.pk != entry.pk
        assert (again.paid_on, again.payment_rate) == (PAID_ON, D("4.3000"))
        assert [difference.amount for difference in self._differences()] == [D("100.00")]

    def test_an_upload_replacing_the_entry_keeps_its_payment(self) -> None:
        """The row keeps the amount the other tool filed, which the difference is measured from."""
        entry = self._imported()
        self._paid_at("4.3000")
        self._pay(entry, PAID_ON.isoformat())

        response = self._upload(self._file(_row(datetime.date(YEAR, 1, 31), "FV/1", "4180.00")))

        self.assertContains(response, "Added 1 entry.")
        self.assertNotContains(response, "Removed the payment date")
        uploaded = RegisterEntry.objects.get(document="FV/1")
        assert (uploaded.source, uploaded.amount) == (RegisterEntry.Source.UPLOADED, D("4180.00"))
        assert (uploaded.currency, uploaded.currency_amount, uploaded.revenue_rate) == ("EUR", D("1000.00"), None)
        assert (uploaded.paid_on, uploaded.payment_rate) == (PAID_ON, D("4.3000"))
        assert [difference.amount for difference in self._differences()] == [D("120.00")]

    def test_an_upload_keeps_a_payment_in_the_first_month_the_file_cannot_hold(self) -> None:
        entry = self._imported()
        paid_on = datetime.date(YEAR, 7, 3)
        self._paid_at("4.3000", paid_on)
        self._pay(entry, paid_on.isoformat())

        self._upload(self._file(_row(datetime.date(YEAR, 1, 31), "FV/1", "4200.00")))

        (difference,) = self._differences()
        assert (difference.revenue_date, difference.amount) == (paid_on, D("100.00"))

    def test_uploading_again_keeps_the_payment(self) -> None:
        entry = self._imported()
        self._paid_at("4.3000")
        self._pay(entry, PAID_ON.isoformat())
        xml = self._file(_row(datetime.date(YEAR, 1, 31), "FV/1", "4200.00"))
        self._upload(xml)

        self._upload(xml)

        uploaded = RegisterEntry.objects.get(document="FV/1")
        assert (uploaded.paid_on, uploaded.payment_rate) == (PAID_ON, D("4.3000"))
        assert [difference.amount for difference in self._differences()] == [D("100.00")]

    def test_an_unpaid_entry_replaced_by_an_upload_still_takes_its_payment(self) -> None:
        self._imported()

        self._upload(self._file(_row(datetime.date(YEAR, 1, 31), "FV/1", "4200.00")))

        uploaded = RegisterEntry.objects.get(document="FV/1")
        assert (uploaded.takes_payment, uploaded.paid_on) == (True, None)

    def test_the_files_fx_difference_on_the_invoice_takes_the_place_of_its_payment(self) -> None:
        entry = self._imported()
        self._paid_at("4.3000")
        self._pay(entry, PAID_ON.isoformat())
        difference = _row(
            PAID_ON, "FV/1", "90.00", kind=ewidencja.EntryKind.DIFFERENCE, note=ewidencja.EXCHANGE_DIFFERENCE_NOTE
        )

        response = self._upload(self._file(_row(datetime.date(YEAR, 1, 31), "FV/1", "4200.00"), difference))

        self.assertNotContains(response, "Removed the payment date")
        assert RegisterEntry.objects.get(kind=RegisterEntry.Kind.DOCUMENT).paid_on is None
        assert [difference.amount for difference in self._differences()] == [D("90.00")]

    def test_a_payment_before_the_files_row_is_dropped_and_said(self) -> None:
        """It can't be recorded on the row either, being before its revenue date."""
        entry = self._imported()
        self._paid_at("4.3000")
        self._pay(entry, PAID_ON.isoformat())

        response = self._upload(self._file(_row(datetime.date(YEAR, 3, 31), "FV/1", "4200.00")))

        self.assertContains(response, "Removed the payment date of FV/1. Add its FX difference yourself.")
        uploaded = RegisterEntry.objects.get(document="FV/1")
        assert (uploaded.takes_payment, uploaded.paid_on) == (True, None)
        assert not self._differences()

    def test_the_files_fx_difference_is_found_under_its_own_number_for_the_invoice(self) -> None:
        """The other tool numbered the invoice otherwise: its row is found by KSeF number."""
        entry = self._imported()
        self._paid_at("4.3000")
        self._pay(entry, PAID_ON.isoformat())
        invoice = _row(datetime.date(YEAR, 1, 31), "FV 1/2025", "4200.00", ksef_number=entry.ksef_number)
        difference = _row(
            PAID_ON, "FV 1/2025", "90.00", kind=ewidencja.EntryKind.DIFFERENCE, note=ewidencja.EXCHANGE_DIFFERENCE_NOTE
        )

        self._upload(self._file(invoice, difference))

        uploaded = RegisterEntry.objects.get(kind=RegisterEntry.Kind.DOCUMENT)
        assert (uploaded.takes_payment, uploaded.paid_on) == (False, None)
        assert [difference.amount for difference in self._differences()] == [D("90.00")]

    def test_the_files_fx_difference_is_found_under_the_imported_invoices_ksef_number(self) -> None:
        """The file's invoice row states no KSeF number, its FX difference does."""
        entry = self._imported()
        self._paid_at("4.3000")
        self._pay(entry, PAID_ON.isoformat())
        difference = _row(
            PAID_ON,
            "FV 1/2025",
            "90.00",
            kind=ewidencja.EntryKind.DIFFERENCE,
            note=ewidencja.EXCHANGE_DIFFERENCE_NOTE,
            ksef_number=entry.ksef_number,
        )

        self._upload(self._file(_row(datetime.date(YEAR, 1, 31), "FV/1", "4200.00"), difference))

        uploaded = RegisterEntry.objects.get(kind=RegisterEntry.Kind.DOCUMENT)
        assert (uploaded.takes_payment, uploaded.paid_on) == (False, None)
        assert [difference.amount for difference in self._differences()] == [D("90.00")]

    def test_a_row_two_entries_could_stand_for_takes_neithers_payment_and_names_the_invoice_once(self) -> None:
        self._uploaded_paid()
        self._uploaded_paid()

        response = self._upload(self._file(_row(datetime.date(YEAR, 1, 31), "FV/1", "4200.00")))

        self.assertContains(
            response,
            "Added 1 entry. Removed 2 entries. Removed the payment date of FV/1. Add its FX difference yourself.",
        )
        uploaded = RegisterEntry.objects.get()
        assert (uploaded.currency, uploaded.paid_on) == ("", None)
        assert not self._differences()

    def _uploaded_paid(self, document: str = "FV/1", ksef_number: str = "") -> None:
        """An entry an earlier upload brought in, 1,000 EUR on 31 January, paid at 4.3000."""
        day = datetime.date(YEAR, 1, 31)
        self._entry(
            source=RegisterEntry.Source.UPLOADED,
            document=document,
            ksef_number=ksef_number,
            entered_on=day,
            revenue_date=day,
            amount=D("4200.00"),
            currency="EUR",
            currency_amount=D("1000.00"),
            paid_on=PAID_ON,
            payment_rate=D("4.3000"),
            payment_rate_date=PAID_ON - datetime.timedelta(days=1),
        )

    def test_an_fx_difference_on_another_invoice_of_the_same_number_leaves_the_payment(self) -> None:
        """Its KSeF number is not the invoice row's: it is another invoice's difference."""
        ours = self._elsewhere("X/1", 1)
        theirs = self._elsewhere("X/2", 2)
        self._uploaded_paid()
        difference = _row(
            PAID_ON,
            "FV/1",
            "90.00",
            kind=ewidencja.EntryKind.DIFFERENCE,
            note=ewidencja.EXCHANGE_DIFFERENCE_NOTE,
            ksef_number=theirs,
        )

        self._upload(self._file(_row(datetime.date(YEAR, 1, 31), "FV/1", "4200.00", ksef_number=ours), difference))

        assert RegisterEntry.objects.get(kind=RegisterEntry.Kind.DOCUMENT).paid_on == PAID_ON
        assert sorted(difference.amount for difference in self._differences()) == [D("90.00"), D("100.00")]

    def test_two_invoices_of_one_number_losing_their_payments_are_named_by_ksef_number(self) -> None:
        first = self._elsewhere("X/1", 1)
        second = self._elsewhere("X/2", 2)
        self._uploaded_paid(ksef_number=first)
        self._uploaded_paid(ksef_number=second)
        # Dated after the payment, which can't then be recorded on them.
        day = datetime.date(YEAR, 3, 31)

        response = self._upload(
            self._file(
                _row(day, "FV/1", "4200.00", ksef_number=first), _row(day, "FV/1", "4200.00", ksef_number=second)
            )
        )

        self.assertContains(
            response,
            f"Removed the payment dates of FV/1 ({first}), FV/1 ({second}). Add their FX differences yourself.",
        )

    def test_a_payment_on_an_entry_whose_row_stands_for_another_is_dropped_and_said(self) -> None:
        """The row's KSeF number is the imported entry's, its number the earlier upload's."""
        imported = self._imported()
        day = datetime.date(YEAR, 1, 31)
        self._entry(
            source=RegisterEntry.Source.UPLOADED,
            document="FV 1/2025",
            entered_on=day,
            revenue_date=day,
            amount=D("8400.00"),
            currency="EUR",
            currency_amount=D("2000.00"),
            paid_on=PAID_ON,
            payment_rate=D("4.3000"),
            payment_rate_date=PAID_ON - datetime.timedelta(days=1),
        )

        response = self._upload(self._file(_row(day, "FV 1/2025", "4200.00", ksef_number=imported.ksef_number)))

        self.assertContains(response, "Removed the payment date of FV 1/2025.")
        uploaded = RegisterEntry.objects.get()
        assert (uploaded.currency_amount, uploaded.paid_on) == (D("1000.00"), None)

    def test_a_row_takes_the_payment_of_the_entry_of_its_ksef_number_over_one_of_its_number(self) -> None:
        entry = self._imported()
        self._paid_at("4.3000")
        self._pay(entry, PAID_ON.isoformat())
        self._entry(
            source=RegisterEntry.Source.UPLOADED,
            document="FV/1",
            entered_on=datetime.date(YEAR, 1, 31),
            revenue_date=datetime.date(YEAR, 1, 31),
            amount=D("8400.00"),
            currency="EUR",
            currency_amount=D("2000.00"),
        )

        self._upload(self._file(_row(datetime.date(YEAR, 1, 31), "FV/1", "4200.00", ksef_number=entry.ksef_number)))

        uploaded = RegisterEntry.objects.get(document="FV/1")
        assert (uploaded.currency_amount, uploaded.paid_on) == (D("1000.00"), PAID_ON)
        assert [difference.amount for difference in self._differences()] == [D("100.00")]

    def test_changing_an_uploaded_row_in_another_currency_keeps_the_amount_filed(self) -> None:
        self._imported()
        self._upload(self._file(_row(datetime.date(YEAR, 1, 31), "FV/1", "4180.00")))
        uploaded = RegisterEntry.objects.get(document="FV/1")
        edit = reverse("register_entry_edit", kwargs={"pk": uploaded.pk})
        self.assertContains(self.client.get(edit), '<span class="money">PLN 4\u2009180.00</span>', html=True)

        # NBP is not asked: nothing is converted.
        with mock.patch.object(nbp, "rate_before", side_effect=AssertionError) as asked:
            self.client.post(
                edit,
                {
                    "revenue_date": uploaded.revenue_date.isoformat(),
                    "entered_on": uploaded.entered_on.isoformat(),
                    "document": uploaded.document,
                    "amount": "1000.00",
                    "currency": "EUR",
                    "rate": "12",
                    "note": "Software development",
                },
            )

        asked.assert_not_called()
        uploaded.refresh_from_db()
        assert (uploaded.note, uploaded.amount, uploaded.revenue_rate) == ("Software development", D("4180.00"), None)

    def test_an_invoice_the_file_splits_over_two_rates_loses_its_payment_and_says_so(self) -> None:
        """Neither row is the invoice's net amount, which the difference is measured on."""
        entry = self._imported()
        self._paid_at("4.3000")
        self._pay(entry, PAID_ON.isoformat())
        day = datetime.date(YEAR, 1, 31)

        response = self._upload(self._file(_row(day, "FV/1", "3000.00"), _row(day, "FV/1", "1200.00", rate=D("8.5"))))

        self.assertContains(
            response, "Added 2 entries. Removed the payment date of FV/1. Add its FX difference yourself."
        )
        assert not RegisterEntry.objects.filter(currency="EUR").exists()
        assert not self._differences()

    def test_a_typed_fx_difference_on_an_imported_invoice_paid_is_refused(self) -> None:
        entry = self._imported()
        self._paid_at("4.3000")
        self._pay(entry, PAID_ON.isoformat())

        response = self._post(difference="1", document="FV/1", revenue_date=PAID_ON.isoformat(), amount="100.00")

        self.assertContains(
            response, "Invoice FV/1 has a payment date, so its FX difference is in the register already."
        )
        assert not RegisterEntry.objects.filter(kind=RegisterEntry.Kind.DIFFERENCE).exists()

    def test_a_payment_on_an_invoice_with_a_typed_fx_difference_is_refused(self) -> None:
        entry = self._imported()
        self._entry(
            kind=RegisterEntry.Kind.DIFFERENCE,
            document="FV/1",
            entered_on=PAID_ON,
            revenue_date=PAID_ON,
            amount=D("100.00"),
        )

        response = self._pay(entry, PAID_ON.isoformat())

        self.assertContains(
            response, "Invoice FV/1 already has an FX difference entry. Delete it, then record the payment."
        )
        entry.refresh_from_db()
        assert entry.paid_on is None

    def test_a_payment_on_an_invoice_with_a_typed_fx_difference_dated_before_it_is_refused(self) -> None:
        """An invoice number names one invoice, so the typed difference is the invoice's whatever
        its date, typed in before the invoice was imported say."""
        entry = self._imported()
        early = datetime.date(YEAR, 1, 10)
        self._entry(
            kind=RegisterEntry.Kind.DIFFERENCE, document="FV/1", entered_on=early, revenue_date=early, amount=D("30.00")
        )
        self._paid_at("4.3000")

        response = self._pay(entry, PAID_ON.isoformat())

        self.assertContains(
            response, "Invoice FV/1 already has an FX difference entry. Delete it, then record the payment."
        )
        entry.refresh_from_db()
        assert entry.paid_on is None

    def test_an_entry_changed_while_nbp_is_asked_is_checked_again(self) -> None:
        """Its currency changed meanwhile, so the rate fetched is another currency's: nothing is
        recorded."""
        entry = self._imported()
        self._paid_at("4.3000")
        fetch = entries.payment_rate

        def changed_meanwhile(owed: RegisterEntry, paid_on: datetime.date) -> object:
            rate = fetch(owed, paid_on)
            RegisterEntry.objects.filter(pk=owed.pk).update(currency="USD")
            return rate

        with mock.patch.object(entries, "payment_rate", changed_meanwhile):
            response = self._pay(entry, PAID_ON.isoformat())

        self.assertContains(response, "The entry&#x27;s currency changed. Enter the payment date again.")
        entry.refresh_from_db()
        assert entry.paid_on is None

    def test_an_entry_replaced_while_nbp_is_asked_is_not_found(self) -> None:
        entry = self._imported()
        self._paid_at("4.3000")
        fetch = entries.payment_rate

        def replaced_meanwhile(owed: RegisterEntry, paid_on: datetime.date) -> object:
            rate = fetch(owed, paid_on)
            RegisterEntry.objects.filter(pk=owed.pk).delete()
            return rate

        with mock.patch.object(entries, "payment_rate", replaced_meanwhile):
            response = self._pay(entry, PAID_ON.isoformat())

        assert response.status_code == 404

    def test_an_upload_with_the_fx_difference_of_a_paid_invoice_is_refused(self) -> None:
        """The payment gives the invoice its difference already: a file of the payment month alone
        would add it a second time."""
        entry = self._imported()
        self._paid_at("4.3000")
        self._pay(entry, PAID_ON.isoformat())
        row = _row(
            PAID_ON, "FV/1", "100.00", kind=ewidencja.EntryKind.DIFFERENCE, note=ewidencja.EXCHANGE_DIFFERENCE_NOTE
        )

        response = self._upload(self._file(row))

        self.assertContains(
            response,
            "row 1 is an FX difference on invoice FV/1, which has a payment date. "
            "Remove the payment date or the row, then upload again.",
        )
        assert not RegisterEntry.objects.filter(kind=RegisterEntry.Kind.DIFFERENCE).exists()

    def test_an_upload_with_an_fx_difference_dated_before_a_paid_invoice_is_refused(self) -> None:
        """Whatever its date, the file's difference would be a second one on the invoice."""
        entry = self._imported()
        self._paid_at("4.3000")
        self._pay(entry, PAID_ON.isoformat())
        row = _row(
            datetime.date(YEAR, 1, 20),
            "FV/1",
            "100.00",
            kind=ewidencja.EntryKind.DIFFERENCE,
            note=ewidencja.EXCHANGE_DIFFERENCE_NOTE,
        )

        response = self._upload(self._file(row))

        self.assertContains(
            response,
            "row 1 is an FX difference on invoice FV/1, which has a payment date. "
            "Remove the payment date or the row, then upload again.",
        )
        assert not RegisterEntry.objects.filter(kind=RegisterEntry.Kind.DIFFERENCE).exists()

    def test_an_upload_with_the_fx_difference_of_a_paid_invoice_by_its_ksef_number_is_refused(self) -> None:
        """A row stating the paid invoice's KSeF number is on that invoice, whatever number it
        gives, as an upload finds the invoice a row stands for."""
        entry = self._imported()
        self._paid_at("4.3000")
        self._pay(entry, PAID_ON.isoformat())
        row = _row(
            PAID_ON,
            "FV 1/2026",
            "100.00",
            kind=ewidencja.EntryKind.DIFFERENCE,
            note=ewidencja.EXCHANGE_DIFFERENCE_NOTE,
            ksef_number=entry.ksef_number,
        )

        response = self._upload(self._file(row))

        self.assertContains(
            response,
            "row 1 is an FX difference on invoice FV 1/2026, which has a payment date. "
            "Remove the payment date or the row, then upload again.",
        )
        assert not RegisterEntry.objects.filter(kind=RegisterEntry.Kind.DIFFERENCE).exists()

    def test_an_upload_with_the_fx_difference_of_a_paid_invoice_spelt_with_a_hyphen_is_refused(self) -> None:
        """JPK_EWP takes a KSeF number with a hyphen between the halves of KSeF's own part too: it
        names the same invoice."""
        entry = self._imported()
        self._paid_at("4.3000")
        self._pay(entry, PAID_ON.isoformat())
        hyphenated = f"{entry.ksef_number[:26]}-{entry.ksef_number[26:]}"
        row = _row(
            PAID_ON,
            "FV/1",
            "100.00",
            kind=ewidencja.EntryKind.DIFFERENCE,
            note=ewidencja.EXCHANGE_DIFFERENCE_NOTE,
            ksef_number=hyphenated,
        )

        response = self._upload(self._file(row))

        self.assertContains(
            response,
            "row 1 is an FX difference on invoice FV/1, which has a payment date. "
            "Remove the payment date or the row, then upload again.",
        )
        assert not RegisterEntry.objects.filter(kind=RegisterEntry.Kind.DIFFERENCE).exists()

    def test_an_upload_replaces_an_imported_invoice_beside_its_typed_fx_difference(self) -> None:
        """An invoice corrected later has its FX difference typed in, an entry apart from the
        invoice's own row."""
        self._imported()
        self._entry(
            kind=RegisterEntry.Kind.DIFFERENCE,
            document="FV/1",
            entered_on=PAID_ON,
            revenue_date=PAID_ON,
            amount=D("90.00"),
        )

        self._upload(self._file(_row(datetime.date(YEAR, 1, 31), "FV/1", "4180.00")))

        assert sorted(RegisterEntry.objects.values_list("source", "kind", "amount")) == [
            (RegisterEntry.Source.TYPED, RegisterEntry.Kind.DIFFERENCE, D("90.00")),
            (RegisterEntry.Source.UPLOADED, RegisterEntry.Kind.DOCUMENT, D("4180.00")),
        ]


class CountedTwiceTests(ImportTestCase):
    """An import adding invoices to a month whose total was typed in under another name."""

    def _twice(self) -> list[tuple[str, tuple[str, ...]]]:
        return [
            (each.entry.document, tuple(document for documents, _ in each.others for document in documents))
            for each in ewidencja.counted_twice(ewidencja.register(self.seller, YEAR).entries)
        ]

    def test_a_months_total_typed_in_is_noticed_beside_the_invoices_imported(self) -> None:
        """Both stay: which of them is wrong only the seller can say. The register keeps saying so."""
        self._entry(document=f"March {YEAR}", amount=D("9200.00"))
        self._elsewhere("FV/1", 3)
        self._elsewhere("FV/2", 3, domestic=True)

        response = self._import()

        self.assertContains(response, "Added 2 entries.")
        assert self.seller.register_entries.count() == 3
        assert self._twice() == [(f"March {YEAR}", ("FV/1", "FV/2"))]
        self.assertContains(self._register_page(), "Revenue that may be counted twice")

    def test_an_invoice_typed_in_under_a_slightly_different_number_is_noticed(self) -> None:
        self._entry(document="FV 3/2026", amount=D("4200.00"))
        self._elsewhere("FV/03/2026", 3)

        self._import()

        assert self._twice() == [("FV 3/2026", ("FV/03/2026",))]
