"""The register's entries kept elsewhere before the first month in Work Another Day.

The taxpayer has been in business since January of the year before the year under test, and joins
in July of the year under test, so January to June were kept in another tool. Their entries are
typed in or uploaded as that tool's JPK_EWP, and count wherever the register is read: the register,
the month's ryczałt, the health band, the PIT-28, the JPK_EWP and the MCP tools.
"""

from __future__ import annotations

import dataclasses
import datetime
import decimal
from unittest import mock

from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from lxml import etree

from wad import entries, ewidencja, jpk, obligations, pit28, uploads
from wad.calendar_utils import today_in_poland
from wad.invoicing import next_number
from wad.jpk import NAMESPACE
from wad.models import ContributionDeclaration, ContributionPayment, Filing, RegisterEntry, Seller, TaxPayment
from wad.tests.factories import draft_form, store_invoice
from wad.tests.http import NBP_API
from wad.tests.pages import said
from wad.tests.taxpayer import YEAR, month
from wad.tests.test_mcp import CallerMixin
from wad.tests.test_obligations import LOWER_AMOUNT, MIDDLE_AMOUNT, PageTestCase
from wad.tests.test_parties import SellerFormTestCase

D = decimal.Decimal

JOINED = datetime.date(YEAR, 7, 1)

KSEF_NUMBER = "5206611611-20260315-0A1B2C3D4E5F-7A"


class EntriesTestCase(PageTestCase):
    def setUp(self) -> None:
        super().setUp()

        self.seller.first_month = JOINED
        self.seller.save()

    def _entry(self, **fields: object) -> RegisterEntry:
        """An entry of the months kept elsewhere: March's invoice at 12%, unless told otherwise."""
        values: dict[str, object] = {
            "entered_on": datetime.date(YEAR, 3, 31),
            "revenue_date": datetime.date(YEAR, 3, 31),
            "document": "FV/3/2026",
            "amount": D("70000.00"),
            "rate": D(12),
            **fields,
        }

        return RegisterEntry.objects.create(seller=self.seller, **values)

    def _post(self, **fields: str):  # noqa: ANN202
        """Add an entry through its form, with March's invoice's columns unless told otherwise."""
        data = {"revenue_date": f"{YEAR}-03-31", "document": "FV/3/2026", "amount": "70000.00", "rate": "12", **fields}

        return self.client.post(reverse("register_entry_create", kwargs={"pk": self.seller.pk}), data)

    def _register_page(self, year: int = YEAR):  # noqa: ANN202
        return self.client.get(reverse("ewidencja", kwargs={"pk": self.seller.pk, "year": year}))

    def _file(self, *rows: ewidencja.Entry, nip: str | None = None) -> bytes:
        """The other tool's JPK_EWP of the year, holding these rows."""
        if nip is not None:
            self.seller.nip = nip
        numbered = tuple(dataclasses.replace(row, position=position) for position, row in enumerate(rows, start=1))
        year = ewidencja.Year(seller=self.seller, year=YEAR, entries=numbered, social_paid=D(0), health_paid=D(0))
        xml = jpk.render(year, produced_at=datetime.datetime(YEAR, 7, 2, tzinfo=datetime.UTC))
        self.seller.refresh_from_db()

        return xml

    def _upload(self, xml: bytes, name: str = "JPK_EWP.xml"):  # noqa: ANN202
        return self.client.post(
            reverse("register_entries_upload", kwargs={"pk": self.seller.pk}),
            {"file": SimpleUploadedFile(name, xml, content_type="text/xml")},
            follow=True,
        )


class RegisterTests(EntriesTestCase):
    def test_an_entry_is_a_row_of_the_register_in_date_order(self) -> None:
        self._issued(7)
        entry = self._entry(ksef_number=KSEF_NUMBER, buyer_country="DE", buyer_tax_id="DE123456789", note="Usługi")

        register = ewidencja.register(self.seller, YEAR)

        first, second = register.entries
        assert (first.position, first.document, first.amount, first.rate) == (1, "FV/3/2026", D("70000.00"), D(12))
        assert first.kind is ewidencja.EntryKind.EARLIER
        assert (first.ksef_number, first.counterparty_country, first.counterparty_tax_id) == (
            KSEF_NUMBER,
            "DE",
            "123456789",
        )
        assert first.note == "Usługi"
        assert first.entry_id == entry.pk
        assert first.invoice_id is None
        assert second.position == 2
        assert register.revenue == D("110000.00")

    def test_an_fx_difference_is_entered_as_one(self) -> None:
        self._entry(kind=RegisterEntry.Kind.DIFFERENCE, revenue_date=datetime.date(YEAR, 8, 5), amount=D("-120.00"))

        (entry,) = ewidencja.register(self.seller, YEAR).entries

        assert entry.kind is ewidencja.EntryKind.DIFFERENCE
        assert entry.amount == D("-120.00")

    def test_its_year_is_a_year_of_the_register(self) -> None:
        self._entry()

        assert ewidencja.years(self.seller) == [YEAR]

    def test_the_page_lists_it_and_links_to_its_form(self) -> None:
        entry = self._entry()

        response = self._register_page()

        self.assertContains(response, reverse("register_entry_edit", kwargs={"pk": entry.pk}))
        self.assertContains(response, "FV/3/2026")

    def test_the_first_months_year_offers_to_add_one(self) -> None:
        add = reverse("register_entry_create", kwargs={"pk": self.seller.pk})

        self.assertContains(self._register_page(), add)
        self.assertNotContains(self._register_page(YEAR - 1), add)

    def test_only_an_invoice_issued_elsewhere_is_offered_where_the_first_month_is_the_start_month(self) -> None:
        """No register was kept elsewhere, so there is nothing to upload or import, but an invoice
        issued elsewhere since is entered all the same."""
        self.seller.first_month = None
        self.seller.save()

        page = self._register_page()
        self.assertContains(page, reverse("register_entry_create", kwargs={"pk": self.seller.pk}))
        self.assertNotContains(page, "Upload JPK_EWP")

        self._post(revenue_date=f"{YEAR}-03-31")

        assert RegisterEntry.objects.get().revenue_date == datetime.date(YEAR, 3, 31)


class FiguresTests(EntriesTestCase):
    def test_a_month_before_it_states_the_entrys_przychod_and_ryczalt(self) -> None:
        self._entry()

        march = self._month(3)

        assert march.handled_elsewhere
        assert march.revenue == D("70000.00")
        assert march.tax == 8400
        assert [entry.document for entry in march.revenue_entries] == ["FV/3/2026"]

    def test_it_moves_the_health_band_of_the_months_after_it(self) -> None:
        """The band is read off the year's revenue since January, which the entry is part of."""
        self._issued(7)
        assert self._month(7).health == LOWER_AMOUNT

        self._entry()

        assert self._month(7).health == MIDDLE_AMOUNT
        assert self._month(7).declared_revenue == D("110000.00")

    def test_the_pit_28_counts_it(self) -> None:
        self._issued(7)
        self._entry()

        figures = pit28.figures_of(obligations.schedule(self.seller, YEAR, set()))

        assert figures.revenue == D("110000.00")

    def test_the_month_page_lists_it_and_links_to_its_form(self) -> None:
        entry = self._entry()

        response = self._month_page(3)

        self.assertContains(response, "Document")
        self.assertContains(response, reverse("register_entry_edit", kwargs={"pk": entry.pk}))


class FormTests(EntriesTestCase):
    def test_an_entry_typed_in_goes_into_the_register_of_its_year(self) -> None:
        response = self._post(
            ksef_number=KSEF_NUMBER.lower(), buyer_country="de", buyer_tax_id=" DE123 ", note="Usługi"
        )

        self.assertRedirects(response, reverse("ewidencja", kwargs={"pk": self.seller.pk, "year": YEAR}))
        entry = RegisterEntry.objects.get()
        assert entry.kind == RegisterEntry.Kind.DOCUMENT
        assert entry.entered_on == entry.revenue_date == datetime.date(YEAR, 3, 31)
        assert (entry.ksef_number, entry.buyer_country, entry.buyer_tax_id) == (KSEF_NUMBER, "DE", "DE123")
        assert entry.amount == D("70000.00")
        assert entry.rate == D(12)

    def test_the_entry_date_is_kept_where_typed(self) -> None:
        self._post(entered_on=f"{YEAR}-04-02")

        assert RegisterEntry.objects.get().entered_on == datetime.date(YEAR, 4, 2)

    def test_construction_with_vat_asks_for_its_issue_date(self) -> None:
        """Its VAT is due in the month it was issued in, whose JPK_V7M then goes elsewhere."""
        self.seller.vat_registered_from = datetime.date(YEAR, 1, 1)
        self.seller.save()
        fields = {
            "revenue_date": f"{YEAR}-08-31",
            "document": "FV/8/2025",
            "rate": "5.50",
            "buyer_country": "PL",
            "buyer_tax_id": "5261040828",
        }

        self.assertContains(self._post(**fields), "Enter the invoice&#x27;s issue date.")
        assert not RegisterEntry.objects.exists()

        # One whose seller registered after its revenue may have been issued with VAT.
        Seller.objects.filter(pk=self.seller.pk).update(vat_registered_from=datetime.date(YEAR, 9, 1))
        self.assertContains(self._post(**fields), "Enter the invoice&#x27;s issue date.")

        self._post(**fields, entered_on=f"{YEAR}-09-02")
        assert RegisterEntry.objects.get().entered_on == datetime.date(YEAR, 9, 2)

    def test_construction_changed_with_its_date_left_as_it_was_asks_to_check_it(self) -> None:
        """The date it was entered, or of the przychód where none was. Once asked, it isn't again."""
        self.seller.vat_registered_from = datetime.date(YEAR, 1, 1)
        self.seller.save()
        entry = self._entry(buyer_country="PL", buyer_tax_id="5261040828")
        form = {
            "revenue_date": f"{YEAR}-03-31",
            "document": "FV/3/2026",
            "amount": "70000.00",
            "buyer_country": "PL",
            "buyer_tax_id": "5261040828",
        }
        asked = "Check that invoice FV/3/2026 was issued on {}, the date in Entered on."

        for rate, entered_on, expected in (
            ("12", f"{YEAR}-03-31", []),
            ("5.50", f"{YEAR}-03-31", [asked.format(f"31 March {YEAR}")]),
            ("5.50", f"{YEAR}-03-31", []),
            ("5.50", f"{YEAR}-04-02", []),
            ("12", f"{YEAR}-04-02", []),
            ("5.50", f"{YEAR}-04-02", [asked.format(f"2 April {YEAR}")]),
            ("12", f"{YEAR}-04-02", []),
            ("5.50", f"{YEAR}-04-03", []),
        ):
            with self.subTest(rate=rate, entered_on=entered_on):
                saved = self.client.post(
                    reverse("register_entry_edit", kwargs={"pk": entry.pk}),
                    {**form, "rate": rate, "entered_on": entered_on},
                )
                assert said(saved) == expected

    def test_a_document_from_the_first_month_on_is_an_invoice_issued_elsewhere(self) -> None:
        """Such as one to a buyer in Poland, which can't be issued here: the month's przychód and
        ryczałt count it as they count an invoice issued here."""
        self._post(revenue_date=f"{YEAR}-08-31", document="FV/8/2025", amount="10000.00", buyer_country="PL")

        entry = RegisterEntry.objects.get()
        assert (entry.kind, entry.revenue_date, entry.buyer_country, entry.issued_elsewhere) == (
            RegisterEntry.Kind.DOCUMENT,
            datetime.date(YEAR, 8, 31),
            "PL",
            True,
        )
        assert self._month(8).revenue == D("10000.00")

    def test_the_date_s_hint_gives_both_ranges(self) -> None:
        page = self.client.get(reverse("register_entry_create", kwargs={"pk": self.seller.pk}))

        self.assertContains(
            page, f"Invoice issued elsewhere: from 1 July {YEAR}. Previous register: 1 January to 30 June {YEAR}."
        )

    def test_an_earlier_document_is_not_one_issued_elsewhere(self) -> None:
        self._post()

        assert not RegisterEntry.objects.get().issued_elsewhere

    def test_an_invoice_issued_elsewhere_before_the_business_started_is_refused(self) -> None:
        """The first month is the month it started, part way through."""
        self.seller.business_started_on = datetime.date(YEAR, 7, 20)
        self.seller.save()

        for day in (f"{YEAR}-06-10", f"{YEAR}-07-10"):
            with self.subTest(day=day):
                response = self._post(revenue_date=day)

                self.assertContains(response, f"Enter 20 July {YEAR} or later.")
        assert not RegisterEntry.objects.exists()

    def test_a_january_first_month_names_no_previous_register(self) -> None:
        """The year has no months kept elsewhere for a document to be dated in."""
        self.seller.first_month = datetime.date(YEAR, 1, 1)
        self.seller.save()

        page = self.client.get(reverse("register_entry_create", kwargs={"pk": self.seller.pk}))

        self.assertContains(page, f"Invoice issued elsewhere: from 1 January {YEAR}.")
        self.assertNotContains(page, "Previous register:")

    def test_cancel_goes_back_to_the_register_add_entry_was_opened_from(self) -> None:
        add = reverse("register_entry_create", kwargs={"pk": self.seller.pk})

        self.assertContains(self._register_page(YEAR + 1), f"{add}?year={YEAR + 1}")
        page = self.client.get(add, {"year": str(YEAR + 1)})
        refused = self.client.post(f"{add}?year={YEAR + 1}", {"revenue_date": f"{YEAR}-08-31", "rate": "12"})

        back = reverse("ewidencja", kwargs={"pk": self.seller.pk, "year": YEAR + 1})
        for response in (page, refused):
            self.assertContains(response, f'<a href="{back}" class="btn btn-secondary">Cancel</a>')

        # No year a calendar could hold goes back to the first month's.
        first = reverse("ewidencja", kwargs={"pk": self.seller.pk, "year": YEAR})
        for named in ("\u00b2", "12345", "0000", "x"):
            with self.subTest(named=named):
                self.assertContains(
                    self.client.get(add, {"year": named}), f'<a href="{first}" class="btn btn-secondary">Cancel</a>'
                )

    def test_a_document_dated_after_today_is_refused(self) -> None:
        tomorrow = today_in_poland() + datetime.timedelta(days=1)

        response = self._post(revenue_date=tomorrow.isoformat())

        self.assertContains(response, "Enter today or earlier.")
        assert not RegisterEntry.objects.exists()

    def test_a_date_before_the_first_months_year_is_refused(self) -> None:
        response = self._post(revenue_date=f"{YEAR - 1}-12-31")

        self.assertContains(response, f"Enter 1 January {YEAR} or later.")

    def test_a_date_before_the_business_started_is_refused(self) -> None:
        self.seller.business_started_on = datetime.date(YEAR, 2, 10)
        self.seller.save()

        response = self._post(revenue_date=f"{YEAR}-02-09")

        self.assertContains(response, f"Enter 10 February {YEAR} or later.")

    def test_an_fx_difference_may_fall_after_the_first_month(self) -> None:
        self._post(difference="1", revenue_date=f"{YEAR}-08-05", amount="-120,50")

        entry = RegisterEntry.objects.get()
        assert entry.kind == RegisterEntry.Kind.DIFFERENCE
        assert entry.amount == D("-120.50")
        assert entry.note == ""
        (row,) = ewidencja.register(self.seller, YEAR).entries
        assert row.note == ewidencja.EXCHANGE_DIFFERENCE_NOTE

    def test_a_first_month_in_january_takes_an_fx_difference_or_an_invoice_issued_elsewhere(self) -> None:
        """Nothing of its year was kept elsewhere: a difference on last year's invoice paid since,
        or an invoice issued elsewhere since."""
        self.seller.first_month = datetime.date(YEAR, 1, 1)
        self.seller.save()

        page = self.client.get(reverse("register_entry_create", kwargs={"pk": self.seller.pk}))
        self.assertContains(page, 'id="difference" name="difference" value="1">')

        self._post(revenue_date=f"{YEAR}-01-20", difference="1")
        self._post(revenue_date=f"{YEAR}-01-31", document="FV/1/2025")

        assert sorted(RegisterEntry.objects.values_list("kind", flat=True)) == [
            RegisterEntry.Kind.DIFFERENCE,
            RegisterEntry.Kind.DOCUMENT,
        ]

    def test_an_invoice_issued_here_is_refused(self) -> None:
        """Its entries are in the register already, and copying them over would count them twice."""
        record = self._issued(3)

        self.assertContains(
            self._post(document=record.number),
            f"Invoice {record.number} is issued here, so it is in the register already.",
        )
        self.assertContains(
            self._post(document=record.number, difference="1"),
            f"Invoice {record.number} is issued here. Record its payment on it.",
        )
        assert not RegisterEntry.objects.exists()

    def test_an_invoice_already_in_the_register_is_refused(self) -> None:
        """Imported from KSeF or typed in, a second entry of it would count its przychód twice."""
        imported = self._entry(source=RegisterEntry.Source.KSEF, ksef_number=KSEF_NUMBER)
        self._entry(document="FV/2/2026", revenue_date=datetime.date(YEAR, 2, 28))

        self.assertContains(self._post(), "Invoice FV/3/2026 is already in the register.")
        self.assertContains(
            self._post(document="FV/2/2026", revenue_date=f"{YEAR}-02-28", amount="100.00"),
            "Invoice FV/2/2026 is already in the register.",
        )
        assert RegisterEntry.objects.filter(document="FV/3/2026").get() == imported
        assert RegisterEntry.objects.filter(document="FV/2/2026").count() == 1

    def test_an_invoice_already_in_the_register_is_refused_in_any_month(self) -> None:
        """Typed in again with another date, before the first month or from it on, it would count
        its przychód twice all the same."""
        self._entry(document="11/2026", revenue_date=datetime.date(YEAR, 6, 30))

        self.assertContains(
            self._post(document="11/2026", revenue_date=f"{YEAR}-05-31"), "Invoice 11/2026 is already in the register."
        )
        self.assertContains(
            self._post(document="11/2026", revenue_date=f"{YEAR}-12-31"), "Invoice 11/2026 is already in the register."
        )
        assert RegisterEntry.objects.get().revenue_date == datetime.date(YEAR, 6, 30)

    def test_entries_of_their_own_on_an_invoice_in_the_register_are_added(self) -> None:
        """Its row at another rate, a correction lowering it and its FX difference all carry its
        number. So does a correction entered before it, which leaves the invoice itself to add, and
        last year's invoice of a numbering that starts again each year."""
        self._entry()
        self._entry(document="FV/2/2026", revenue_date=datetime.date(YEAR, 2, 28), amount=D("-300.00"))
        self._entry(
            document="FV/1", entered_on=datetime.date(YEAR - 1, 3, 31), revenue_date=datetime.date(YEAR - 1, 3, 31)
        )

        self._post(rate="8.5", amount="1000.00")
        self._post(amount="-500.00")
        self._post(difference="1", revenue_date=f"{YEAR}-08-05", amount="-20.00")
        self._post(document="FV/2/2026", revenue_date=f"{YEAR}-02-28", amount="3000.00")
        self._post(document="FV/1")

        assert RegisterEntry.objects.filter(document="FV/3/2026").count() == 4
        assert RegisterEntry.objects.filter(document="FV/2/2026").count() == 2
        assert RegisterEntry.objects.filter(document="FV/1").count() == 2

    def test_a_correction_already_in_the_register_is_refused(self) -> None:
        """A correction carrying the invoice's number is entered again where its amount is the
        same: in its currency, or in PLN against a row stated only in PLN, as an uploaded one is."""
        self.publisher.add_rate("EUR", datetime.date(YEAR, 3, 30), "4.3000")
        self._entry(amount=D("-500.00"))
        self._entry(document="FV/2/2026", amount=D("-430.00"), currency="EUR", currency_amount=D("-100.00"))
        self._entry(document="FV/1/2026", amount=D("-430.00"), source=RegisterEntry.Source.UPLOADED)

        self.assertContains(self._post(amount="-500.00"), "Invoice FV/3/2026 is already in the register.")
        self.assertContains(
            self._post(document="FV/2/2026", amount="-100.00", currency="EUR"),
            "Invoice FV/2/2026 is already in the register.",
        )
        self.assertContains(
            self._post(document="FV/1/2026", amount="-100.00", currency="EUR"),
            "Invoice FV/1/2026 is already in the register.",
        )
        assert RegisterEntry.objects.count() == 3

    def test_a_correction_of_the_same_figure_in_another_currency_is_added(self) -> None:
        """EUR 100 off the invoice is not the PLN 100 off it entered already."""
        self.publisher.add_rate("EUR", datetime.date(YEAR, 3, 30), "4.3000")
        self._entry(amount=D("-100.00"))

        self._post(amount="-100.00", currency="EUR")

        assert RegisterEntry.objects.get(currency="EUR").amount == D("-430.00")

    def test_a_correction_converted_to_nothing_in_pln_is_not_an_invoice_of_nothing(self) -> None:
        """HUF 0.01 off the invoice is 0.00 PLN, as the uploaded invoice of nothing is, but lowers it."""
        self.publisher.add_rate("HUF", datetime.date(YEAR, 3, 30), "0.011000")
        self._entry(amount=D("0.00"), source=RegisterEntry.Source.UPLOADED)

        self._post(amount="-0.01", currency="HUF")

        assert RegisterEntry.objects.get(currency="HUF").amount == D("0.00")

    def test_an_invoice_entered_at_nothing_in_pln_is_in_the_register(self) -> None:
        """A row of no amount, as an upload or an import may hold, is the invoice too."""
        self._entry(amount=D("0.00"))

        self.assertContains(self._post(), "Invoice FV/3/2026 is already in the register.")
        assert RegisterEntry.objects.count() == 1

    def test_an_entry_changed_under_its_own_number_is_saved(self) -> None:
        """Only another entry of the number, at the rate, in the year is the invoice entered again."""
        entry = self._entry()
        other = self._entry(document="FV/2/2026", revenue_date=datetime.date(YEAR, 3, 15))
        edit = reverse("register_entry_edit", kwargs={"pk": entry.pk})
        data = {"revenue_date": f"{YEAR}-03-31", "document": "FV/3/2026", "amount": "71000.00", "rate": "12"}

        self.assertRedirects(
            self.client.post(edit, data), reverse("ewidencja", kwargs={"pk": self.seller.pk, "year": YEAR})
        )
        self.assertContains(
            self.client.post(edit, {**data, "document": other.document}),
            "Invoice FV/2/2026 is already in the register.",
        )
        entry.refresh_from_db()
        assert (entry.document, entry.amount) == ("FV/3/2026", D("71000.00"))

    def test_a_row_of_an_invoice_with_a_row_in_another_month_is_changed(self) -> None:
        """An uploaded invoice whose lines arose in two months holds a row in each: changing one
        leaves it the same invoice it was, so it is saved. Moved into the other row's month, it
        would be that row entered again."""
        self._entry(document="FV/7/2026", revenue_date=datetime.date(YEAR, 1, 31), source=RegisterEntry.Source.UPLOADED)
        entry = self._entry(
            document="FV/7/2026", revenue_date=datetime.date(YEAR, 2, 28), source=RegisterEntry.Source.UPLOADED
        )
        edit = reverse("register_entry_edit", kwargs={"pk": entry.pk})
        data = {"revenue_date": f"{YEAR}-02-28", "document": "FV/7/2026", "amount": "70000.00", "rate": "12"}

        self.assertRedirects(
            self.client.post(edit, {**data, "note": "Second line"}),
            reverse("ewidencja", kwargs={"pk": self.seller.pk, "year": YEAR}),
        )
        self.assertContains(
            self.client.post(edit, {**data, "revenue_date": f"{YEAR}-01-31"}),
            "Invoice FV/7/2026 is already in the register.",
        )
        entry.refresh_from_db()
        assert (entry.note, entry.revenue_date) == ("Second line", datetime.date(YEAR, 2, 28))

    def test_an_entry_date_before_the_business_started_is_refused(self) -> None:
        """A year mistyped as 0026 would otherwise fail the JPK_EWP's schema much later."""
        response = self._post(entered_on="0026-03-31")

        self.assertContains(response, f"Enter 1 January {YEAR - 1} or later.")

    def test_an_fx_difference_still_to_come_is_refused(self) -> None:
        tomorrow = datetime.date.today() + datetime.timedelta(days=2)  # noqa: DTZ011

        response = self._post(difference="1", revenue_date=tomorrow.isoformat())

        self.assertContains(response, "Enter today or earlier.")

    def test_each_column_is_checked_as_the_file_takes_it(self) -> None:
        response = self._post(
            document="", ksef_number="FV-1", buyer_country="XX", buyer_tax_id="9" * 51, amount="0", rate="2"
        )

        for message in (
            "Enter the document number.",
            "Enter a valid KSeF number.",
            "Choose a country.",
            "Enter at most 50 characters.",
            "Enter an amount other than 0.",
            "Choose a rate.",
        ):
            self.assertContains(response, message)
        assert not RegisterEntry.objects.exists()

    def test_a_tax_number_on_an_invoice_issued_elsewhere_needs_its_country(self) -> None:
        """Which says whether the invoice belongs in a VAT-UE. One of an earlier month needs none, the
        VAT-UE of that month being filed already."""
        july = f"{YEAR}-07-31"
        refusal = "Choose the buyer&#x27;s country."

        self.assertContains(self._post(revenue_date=july, buyer_tax_id="DE253821484"), refusal)
        assert self._post(revenue_date=july, buyer_tax_id="DE253821484", buyer_country="DE").status_code == 302
        assert self._post(revenue_date=july, document="FV/8").status_code == 302
        assert self._post(document="FV/9", buyer_tax_id="DE253821484").status_code == 302

    def test_a_character_no_file_can_hold_is_refused(self) -> None:
        """Pasted with the text, where no page shows it."""
        for field in ("document", "buyer_tax_id", "note"):
            with self.subTest(field=field):
                response = self._post(**{field: "FV\x02 9"})

                assert response.context["errors"] == {field: "Remove the hidden character, or type the text again."}
        assert not RegisterEntry.objects.exists()

    def test_an_amount_that_is_not_one_is_refused(self) -> None:
        """A part of a grosz is refused rather than rounded into the column."""
        for typed in ("1e5", "12.345", "abc"):
            with self.subTest(typed=typed):
                self.assertContains(self._post(amount=typed), "Enter an amount such as 1234.56.")
        assert not RegisterEntry.objects.exists()

    def test_an_amount_is_taken_to_the_grosz(self) -> None:
        for typed, kept in (("1.230", D("1.23")), (".5", D("0.50")), ("12,5", D("12.50"))):
            with self.subTest(typed=typed):
                self._post(amount=typed)

                assert RegisterEntry.objects.get().amount == kept
                RegisterEntry.objects.all().delete()

    def test_the_form_keeps_what_was_typed(self) -> None:
        response = self._post(document="FV/9/2026", revenue_date=JOINED.isoformat(), amount="")

        self.assertContains(response, 'value="FV/9/2026"')

    def test_an_entry_is_changed_through_its_form(self) -> None:
        entry = self._entry()

        response = self.client.post(
            reverse("register_entry_edit", kwargs={"pk": entry.pk}),
            {"revenue_date": f"{YEAR}-04-30", "document": "FV/4/2026", "amount": "500.00", "rate": "8.5"},
        )

        self.assertRedirects(response, reverse("ewidencja", kwargs={"pk": self.seller.pk, "year": YEAR}))
        entry.refresh_from_db()
        assert (entry.document, entry.amount, entry.rate) == ("FV/4/2026", D("500.00"), D("8.5"))

    def test_the_form_opens_at_twelve_percent(self) -> None:
        response = self.client.get(reverse("register_entry_create", kwargs={"pk": self.seller.pk}))

        self.assertContains(response, "<h1", count=1)
        self.assertContains(response, '<option value="12.00" selected>')

    def test_its_form_shows_its_rate(self) -> None:
        entry = self._entry(rate=D(10))

        response = self.client.get(reverse("register_entry_edit", kwargs={"pk": entry.pk}))

        self.assertContains(response, '<option value="10.00" selected>')

    def test_its_form_shows_it(self) -> None:
        entry = self._entry(kind=RegisterEntry.Kind.DIFFERENCE)

        response = self.client.get(reverse("register_entry_edit", kwargs={"pk": entry.pk}))

        self.assertContains(response, 'value="FV/3/2026"')
        self.assertContains(response, 'value="70000.00"')
        self.assertContains(response, 'name="difference" value="1" checked')
        self.assertContains(response, reverse("register_entry_delete", kwargs={"pk": entry.pk}))

    def test_an_entry_is_deleted(self) -> None:
        entry = self._entry()

        response = self.client.post(reverse("register_entry_delete", kwargs={"pk": entry.pk}))

        self.assertRedirects(
            response, reverse("ewidencja", kwargs={"pk": self.seller.pk, "year": YEAR}), fetch_redirect_response=False
        )
        assert not RegisterEntry.objects.exists()


class FilingTests(EntriesTestCase):
    def _produce(self, **data: str):  # noqa: ANN202
        return self.client.post(reverse("filing_create", kwargs={"pk": self.seller.pk, "year": YEAR}), data)

    def test_the_file_holds_the_entries_kept_elsewhere(self) -> None:
        self._issued(7)
        self._entry(ksef_number=KSEF_NUMBER, buyer_country="DE", buyer_tax_id="DE123456789")

        self._produce()

        filing = Filing.objects.get()
        assert filing.entry_count == 2
        root = etree.fromstring(bytes(filing.xml))
        first = root.find(f"{{{NAMESPACE}}}EWPWiersz")
        assert first is not None
        assert [first.findtext(f"{{{NAMESPACE}}}K_{column}") for column in (4, 5, 6, 7, 8, 9)] == [
            "FV/3/2026",
            KSEF_NUMBER,
            "DE",
            "123456789",
            "70000.00",
            "12",
        ]

    def test_nothing_is_asked_where_the_year_has_no_months_kept_elsewhere(self) -> None:
        self.seller.first_month = None
        self.seller.save()
        self._issued(7)

        self._produce()

        assert Filing.objects.exists()


class NumberTests(EntriesTestCase):
    def test_a_draft_cannot_take_an_entrys_number(self) -> None:
        """Art. 106e ust. 1 pkt 2 VAT: KSeF refuses a number it holds already (error 440)."""
        self._entry()
        draft = store_invoice(self.contract, month=month(8))

        response = self.client.post(
            reverse("invoice_edit", kwargs={"pk": draft.pk}), draft_form(draft, number="FV/3/2026")
        )

        assert response.context["errors"] == {"number": "That number is already used."}

    def test_the_next_number_steps_past_an_entrys(self) -> None:
        series = f"{YEAR}05"
        self._entry(document=f"{series}-1")

        assert next_number(self.user, month(5)) == f"{series}-2"


class McpTests(CallerMixin, EntriesTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.authorise()

    def test_the_register_states_it(self) -> None:
        self._entry()

        found = self.found("get_register", {"seller_id": str(self.seller.id), "year": YEAR})

        (entry,) = found["entries"]
        assert entry["kind"] == "earlier"
        assert entry["invoice_id"] is None
        assert entry["document"] == "FV/3/2026"
        assert D(found["revenue"]) == D("70000.00")

    def test_the_register_names_revenue_that_may_be_counted_twice(self) -> None:
        """An invoice entered again, and a month's total beside its invoices: those the Register tab
        warns of, by the numbers its rows carry."""
        self._entry(document=f"March {YEAR}", amount=D("140000.00"))
        self._entry(document="FV 3/2026")
        self._entry(ksef_number=KSEF_NUMBER)

        found = self.found("get_register", {"seller_id": str(self.seller.id), "year": YEAR})

        positions = {entry["document"]: entry["position"] for entry in found["entries"]}
        assert found["counted_twice"] == [
            {
                "month": 3,
                "position": positions["FV 3/2026"],
                "document": "FV 3/2026",
                "amount": "70000.00",
                "repeats": [{"documents": ["FV/3/2026"], "amount": "70000.00"}],
            },
            {
                "month": 3,
                "position": positions[f"March {YEAR}"],
                "document": f"March {YEAR}",
                "amount": "140000.00",
                "repeats": [{"documents": ["FV 3/2026", "FV/3/2026"], "amount": "140000.00"}],
            },
        ]
        self.client.force_login(self.user)
        on_the_tab = self._register_page().context["counted_twice"]
        assert [each["document"] for each in found["counted_twice"]] == [each.entry.document for each in on_the_tab]

    def test_the_register_names_none_where_nothing_repeats(self) -> None:
        """Two invoices of one amount under two numbers, which the Register tab says nothing of either."""
        self._entry()
        self._entry(document="FV/4/2026")

        found = self.found("get_register", {"seller_id": str(self.seller.id), "year": YEAR})

        assert found["counted_twice"] == []
        self.client.force_login(self.user)
        assert self._register_page().context["counted_twice"] == ()

    def test_the_month_states_it(self) -> None:
        self._entry()

        found = self.found("get_month", {"seller_id": str(self.seller.id), "year": YEAR, "month": 3})

        assert D(found["revenue"]) == D("70000.00")


class SellerFormTests(SellerFormTestCase):
    """The seller form keeps the start date and the first month from leaving an entry outside what
    its form takes, where it would be read beside the invoices issued here."""

    def setUp(self) -> None:
        super().setUp()

        self._post(reverse("seller_create"), first_month_month="7", first_month_year=str(YEAR))
        self.seller = Seller.objects.get()
        RegisterEntry.objects.create(
            seller=self.seller,
            entered_on=datetime.date(YEAR, 3, 31),
            revenue_date=datetime.date(YEAR, 3, 31),
            document="FV/3",
            amount=D(1),
            rate=D(12),
        )

    def _first_month(self, month: int):  # noqa: ANN202
        return self._post(
            reverse("seller_edit", kwargs={"pk": self.seller.pk}),
            first_month_month=str(month),
            first_month_year=str(YEAR),
        )

    def test_a_first_month_before_an_entry_is_refused(self) -> None:
        response = self._first_month(3)

        assert response.context["errors"] == {
            "first_month_month": f"1 entry you added is dated March {YEAR} or later. Choose a later month or delete it."
        }
        self.seller.refresh_from_db()
        assert self.seller.first_month == datetime.date(YEAR, 7, 1)

    def test_a_first_month_in_a_later_year_than_an_entry_is_refused(self) -> None:
        """An entry of the months before the first month is dated in the first month's year."""
        response = self._post(
            reverse("seller_edit", kwargs={"pk": self.seller.pk}),
            first_month_month="1",
            first_month_year=str(YEAR + 1),
        )

        assert response.context["errors"] == {
            "first_month_month": f"1 entry you added is dated before 1 January {YEAR + 1}. Change or delete it first."
        }
        self.seller.refresh_from_db()
        assert self.seller.first_month == datetime.date(YEAR, 7, 1)

    def test_an_invoice_issued_elsewhere_stays_one_as_the_first_month_moves(self) -> None:
        """It is no earlier entry an invoice issued here would repeat: the first month moves past
        it and back again, the entry changed in its form meanwhile."""
        RegisterEntry.objects.update(
            entered_on=datetime.date(YEAR, 9, 30), revenue_date=datetime.date(YEAR, 9, 30), issued_elsewhere=True
        )
        entry = RegisterEntry.objects.get()

        for first in (3, 10, 7):
            with self.subTest(first=first):
                response = self._first_month(first)
                if first == 10:
                    self.client.post(
                        reverse("register_entry_edit", kwargs={"pk": entry.pk}),
                        {
                            "revenue_date": f"{YEAR}-09-30",
                            "document": "FV/3",
                            "amount": "1.00",
                            "rate": "12",
                            "note": "Fixed",
                        },
                    )
                    entry.refresh_from_db()
                    assert (entry.note, entry.issued_elsewhere) == ("Fixed", True)

                self.assertNotContains(response, "you added", status_code=302)
                self.seller.refresh_from_db()
                assert self.seller.first_month == datetime.date(YEAR, first, 1)

    def test_an_invoice_issued_elsewhere_before_the_new_start_date_is_refused(self) -> None:
        RegisterEntry.objects.update(
            entered_on=datetime.date(YEAR, 9, 30), revenue_date=datetime.date(YEAR, 9, 1), issued_elsewhere=True
        )

        response = self._post(
            reverse("seller_edit", kwargs={"pk": self.seller.pk}),
            business_started_on=f"{YEAR}-09-15",
            first_month_month="9",
            first_month_year=str(YEAR),
        )

        assert list(response.context["errors"]) == ["business_started_on"]

    def test_a_start_date_after_an_entry_is_refused_under_it(self) -> None:
        response = self._post(
            reverse("seller_edit", kwargs={"pk": self.seller.pk}),
            business_started_on=f"{YEAR}-05-01",
            first_month_month="7",
            first_month_year=str(YEAR),
        )

        assert response.context["errors"] == {
            "business_started_on": f"1 entry you added is dated before 1 May {YEAR}. Change or delete it first."
        }

    def test_entries_before_the_start_date_are_named_before_those_from_the_first_month_on(self) -> None:
        """February's entry is before the new start date, and March's in the new first month: only
        February's is counted, under the start date."""
        RegisterEntry.objects.create(
            seller=self.seller,
            entered_on=datetime.date(YEAR, 2, 10),
            revenue_date=datetime.date(YEAR, 2, 10),
            document="FV/2",
            amount=D(1),
            rate=D(12),
        )

        response = self._post(
            reverse("seller_edit", kwargs={"pk": self.seller.pk}),
            business_started_on=f"{YEAR}-03-01",
            first_month_month="3",
            first_month_year=str(YEAR),
        )

        assert response.context["errors"] == {
            "business_started_on": f"1 entry you added is dated before 1 March {YEAR}. Change or delete it first."
        }

    def test_both_fields_moved_are_refused_by_the_first_month_sent(self) -> None:
        """An FX difference of 10 August fits the new start date, but no month before August is
        kept elsewhere any more. It is named against August, the month sent, under the first month,
        though the stored July would strand it beside the new start date too."""
        RegisterEntry.objects.update(
            kind=RegisterEntry.Kind.DIFFERENCE,
            entered_on=datetime.date(YEAR, 8, 10),
            revenue_date=datetime.date(YEAR, 8, 10),
        )

        response = self._post(
            reverse("seller_edit", kwargs={"pk": self.seller.pk}),
            business_started_on=f"{YEAR}-08-01",
            first_month_month="8",
            first_month_year=str(YEAR),
        )

        assert response.context["errors"] == {
            "first_month_month": (
                f"1 entry you added is dated August {YEAR} or later. Choose a later month or delete it."
            )
        }

    def test_a_start_date_after_an_entrys_entry_date_is_refused(self) -> None:
        """Entered on 25 March for March's revenue, which the entry form takes from that day on only."""
        RegisterEntry.objects.update(entered_on=datetime.date(YEAR, 3, 25))

        response = self._post(
            reverse("seller_edit", kwargs={"pk": self.seller.pk}),
            business_started_on=f"{YEAR}-03-28",
            first_month_month="7",
            first_month_year=str(YEAR),
        )

        assert "business_started_on" in response.context["errors"]

    def test_a_start_date_at_fault_is_named_though_the_first_month_moved_too(self) -> None:
        response = self._post(
            reverse("seller_edit", kwargs={"pk": self.seller.pk}),
            business_started_on=f"{YEAR}-05-01",
            first_month_month="8",
            first_month_year=str(YEAR),
        )

        assert list(response.context["errors"]) == ["business_started_on"]

    def test_a_first_month_after_every_entry_is_taken(self) -> None:
        self._first_month(4)

        self.seller.refresh_from_db()
        assert self.seller.first_month == datetime.date(YEAR, 4, 1)


class StartDateTests(SellerFormTestCase):
    """The seller form keeps the start date from leaving a payment or a DRA of a month before it,
    whose page is gone: the payment would still be deducted, with nowhere to remove it."""

    def setUp(self) -> None:
        super().setUp()

        self._post(reverse("seller_create"), first_month_month="7", first_month_year=str(YEAR))
        self.seller = Seller.objects.get()

    def _start(self, started: str):  # noqa: ANN202
        return self._post(
            reverse("seller_edit", kwargs={"pk": self.seller.pk}),
            business_started_on=started,
            first_month_month="7",
            first_month_year=str(YEAR),
        )

    def _paid(self, year: int, month: int) -> None:
        ContributionPayment.objects.create(
            seller=self.seller,
            covers=datetime.date(year, month, 1),
            paid_on=datetime.date(year, month, 28),
            social=D(100),
        )

    def test_a_date_after_months_with_payments_or_a_dra_is_refused_naming_them(self) -> None:
        self._paid(YEAR - 1, 12)
        self._paid(YEAR, 1)
        ContributionPayment.objects.create(
            seller=self.seller, settles_year=YEAR - 1, paid_on=datetime.date(YEAR, 5, 20), health=D(50)
        )
        ContributionDeclaration.objects.create(seller=self.seller, month=datetime.date(YEAR, 2, 1), health=D(400))
        TaxPayment.objects.create(
            seller=self.seller, covers=datetime.date(YEAR, 3, 1), paid_on=datetime.date(YEAR, 4, 20), amount=D(300)
        )

        response = self._start(f"{YEAR}-04-10")

        assert response.context["errors"] == {
            "business_started_on": (
                f"You recorded payments or a DRA for December {YEAR - 1}, January, February and March {YEAR} "
                f"and the {YEAR - 1} rozliczenie. Remove them first or enter an earlier date."
            )
        }
        self.seller.refresh_from_db()
        assert self.seller.business_started_on == datetime.date(2020, 1, 1)

    def test_a_payment_left_before_the_date_stored_keeps_nothing_else_from_being_saved(self) -> None:
        """Left there before such a date was refused: its page is gone, so the form can't ask for it to
        be removed first. Turning the taxes off, changing the date and turning them on is refused."""
        self._paid(YEAR, 1)
        Seller.objects.filter(pk=self.seller.pk).update(business_started_on=datetime.date(YEAR, 4, 10))

        assert self._start(f"{YEAR}-04-10").status_code == 302

        Seller.objects.filter(pk=self.seller.pk).update(taxes_enabled=False)

        assert "January" in self._start(f"{YEAR}-04-10").context["errors"]["business_started_on"]

    def test_a_date_within_the_earliest_month_paid_is_taken(self) -> None:
        """December of the year before, paid as Joining mid-year asks for it, is a month it ran in."""
        self._paid(YEAR - 1, 12)

        self._start(f"{YEAR - 1}-12-15")

        self.seller.refresh_from_db()
        assert self.seller.business_started_on == datetime.date(YEAR - 1, 12, 15)


def _row(day: datetime.date, document: str, amount: str, **fields: object) -> ewidencja.Entry:
    """A row of the other tool's register, at 12% unless told otherwise."""
    row = ewidencja.Entry(
        position=0,
        entered_on=day,
        revenue_date=day,
        document=document,
        amount=D(amount),
        rate=D(12),
        kind=ewidencja.EntryKind.INVOICE,
    )

    return dataclasses.replace(row, **fields)


class MostEntriesTests(EntriesTestCase):
    """A seller's year holds a limited number of entries, whichever way they come in."""

    def setUp(self) -> None:
        super().setUp()
        self.enterContext(mock.patch.object(entries, "MOST_ENTRIES", 2))

    def _months(self, *months: int) -> bytes:
        return self._file(*[_row(datetime.date(YEAR, month, 28), f"FV/{month}", "1.00") for month in months])

    def test_a_file_making_the_year_too_long_leaves_it_as_it_was(self) -> None:
        self._entry()
        self._upload(self._months(1))

        response = self._upload(self._months(1, 2))

        self.assertContains(response, f"Not uploaded: the register of {YEAR} can hold 2 entries. This would make 3.")
        assert set(RegisterEntry.objects.values_list("document", flat=True)) == {"FV/3/2026", "FV/1"}

    def test_a_file_replacing_the_last_upload_fits(self) -> None:
        self._upload(self._months(1, 2))
        self._upload(self._months(2, 4))

        assert set(RegisterEntry.objects.values_list("document", flat=True)) == {"FV/2", "FV/4"}

    def test_an_entry_typed_into_a_full_year_is_refused(self) -> None:
        self._upload(self._months(1, 2))

        self.assertContains(self._post(), f"The register of {YEAR} is full, with 2 entries.")
        assert RegisterEntry.objects.count() == 2

    def test_an_entry_of_a_year_over_the_limit_can_be_changed(self) -> None:
        """As one from before the limit can be."""
        self._upload(self._months(1, 2))
        entry = self._entry()

        self.client.post(
            reverse("register_entry_edit", kwargs={"pk": entry.pk}),
            {"revenue_date": f"{YEAR}-03-31", "document": "FV/3/2026", "amount": "5.00", "rate": "12"},
        )

        entry.refresh_from_db()
        assert entry.amount == D("5.00")

    def test_an_entry_moved_into_a_full_year_is_refused(self) -> None:
        self._upload(self._months(1, 2))
        entry = self._entry(
            kind=RegisterEntry.Kind.DIFFERENCE,
            entered_on=datetime.date(YEAR + 1, 1, 5),
            revenue_date=datetime.date(YEAR + 1, 1, 5),
        )

        response = self.client.post(
            reverse("register_entry_edit", kwargs={"pk": entry.pk}),
            {
                "revenue_date": f"{YEAR}-03-31",
                "document": "FV/3/2026",
                "amount": "5.00",
                "rate": "12",
                "difference": "1",
            },
        )

        self.assertContains(response, "is full, with 2 entries.")


class UploadTests(EntriesTestCase):
    def test_an_unlabelled_row_dated_as_a_typed_fx_difference_is_refused(self) -> None:
        """Read as a document, it may be the typed difference with other figures."""
        day = datetime.date(YEAR, 2, 10)
        self._entry(kind=RegisterEntry.Kind.DIFFERENCE, document="FV/1", entered_on=day, revenue_date=day, amount=D(30))

        response = self._upload(self._file(_row(day, "FV/1", "35.00")))

        self.assertContains(response, "Not uploaded: row 1, FV/1, differs from the entry typed in for it.")
        assert RegisterEntry.objects.count() == 1

    def test_an_invoice_comes_in_beside_an_fx_difference_typed_in_with_its_ksef_number(self) -> None:
        day = datetime.date(YEAR, 3, 10)
        self._entry(
            kind=RegisterEntry.Kind.DIFFERENCE,
            document="FV/1",
            entered_on=day,
            revenue_date=day,
            amount=D(30),
            ksef_number=KSEF_NUMBER,
        )

        self._upload(self._file(_row(datetime.date(YEAR, 1, 31), "FV/1", "4180.00", ksef_number=KSEF_NUMBER)))

        assert sorted(RegisterEntry.objects.values_list("kind", "amount")) == [
            (RegisterEntry.Kind.DIFFERENCE, D(30)),
            (RegisterEntry.Kind.DOCUMENT, D("4180.00")),
        ]

    def test_the_rows_before_the_first_month_are_added(self) -> None:
        xml = self._file(
            _row(
                datetime.date(YEAR, 1, 31),
                "FV/1",
                "1000.00",
                ksef_number=KSEF_NUMBER,
                counterparty_country="DE",
                counterparty_tax_id="DE123456789",
                note="Usługi",
            ),
            _row(datetime.date(YEAR, 3, 4), "FV/1", "-12.34", note="Różnica kursowa od należności"),
            _row(datetime.date(YEAR, 6, 30), "FV/6", "2000.00", rate=D("8.5")),
            _row(datetime.date(YEAR, 7, 31), "FV/7", "3000.00"),
        )

        response = self._upload(xml)

        self.assertContains(response, "Added 3 entries. Left out 1 row from other months or already in the register.")
        january, difference, june = RegisterEntry.objects.order_by("revenue_date")
        assert january.source == RegisterEntry.Source.UPLOADED
        assert january.kind == RegisterEntry.Kind.DOCUMENT
        assert (january.document, january.amount, january.rate) == ("FV/1", D("1000.00"), D(12))
        assert (january.ksef_number, january.buyer_country, january.buyer_tax_id) == (KSEF_NUMBER, "DE", "DE123456789")
        assert january.note == "Usługi"
        assert difference.kind == RegisterEntry.Kind.DIFFERENCE
        assert difference.amount == D("-12.34")
        assert june.rate == D("8.5")
        assert ewidencja.register(self.seller, YEAR).revenue == D("2987.66")

    def test_construction_uploaded_asks_to_check_its_issue_date(self) -> None:
        """The file states the day it was entered. From a seller that charges VAT alone."""
        row = _row(
            datetime.date(YEAR, 6, 30),
            "FV/6",
            "2000.00",
            rate=D("5.5"),
            counterparty_country="PL",
            counterparty_tax_id="5261040828",
        )
        asked = "For invoices with VAT at 5.5%, check that Entered on is the issue date."
        self.assertNotContains(self._upload(self._file(row)), asked)

        RegisterEntry.objects.all().delete()
        Seller.objects.filter(pk=self.seller.pk).update(vat_registered_from=datetime.date(YEAR, 7, 1))
        self.assertContains(self._upload(self._file(row)), f"Added 1 entry. {asked}")

    def test_a_row_of_an_invoice_issued_here_is_left_out(self) -> None:
        record = self._issued(3)

        response = self._upload(
            self._file(
                _row(datetime.date(YEAR, 1, 31), "FV/1", "1000.00"),
                _row(datetime.date(YEAR, 3, 31), record.number, "40000.00"),
            )
        )

        self.assertContains(response, "Added 1 entry. Left out 1")
        assert list(RegisterEntry.objects.values_list("document", flat=True)) == ["FV/1"]

    def test_uploading_again_replaces_the_last_uploads_entries_and_keeps_those_typed(self) -> None:
        typed = self._entry(document="FV/TYPED")
        self._upload(self._file(_row(datetime.date(YEAR, 1, 31), "FV/1", "1000.00")))

        self._upload(self._file(_row(datetime.date(YEAR, 2, 28), "FV/2", "500.00")))

        assert sorted(RegisterEntry.objects.values_list("document", flat=True)) == ["FV/2", typed.document]

    def test_uploading_the_same_file_again_adds_nothing(self) -> None:
        """The register keeps the entries it holds, as they were."""
        xml = self._file(
            _row(datetime.date(YEAR, 1, 31), "FV/1", "1000.00"), _row(datetime.date(YEAR, 7, 31), "FV/7", "3000.00")
        )
        self._upload(xml)
        before = list(RegisterEntry.objects.values_list("pk", flat=True))

        response = self._upload(xml)

        self.assertContains(
            response,
            "Not uploaded: nothing to add. The file&#x27;s 2 rows are from other months or already in the register.",
        )
        assert list(RegisterEntry.objects.values_list("pk", flat=True)) == before

    def test_uploading_again_counts_only_the_rows_it_adds_and_removes(self) -> None:
        """A row the last upload brought in alike in every column stays as it is."""
        self._upload(
            self._file(
                _row(datetime.date(YEAR, 1, 31), "FV/1", "1000.00"), _row(datetime.date(YEAR, 2, 28), "FV/2", "500.00")
            )
        )
        kept = RegisterEntry.objects.get(document="FV/1")

        response = self._upload(
            self._file(
                _row(datetime.date(YEAR, 1, 31), "FV/1", "1000.00"), _row(datetime.date(YEAR, 3, 31), "FV/3", "700.00")
            )
        )

        self.assertContains(
            response, "Added 1 entry. Removed 1 entry. Left out 1 row from other months or already in the register."
        )
        assert sorted(RegisterEntry.objects.values_list("document", flat=True)) == ["FV/1", "FV/3"]
        assert RegisterEntry.objects.get(document="FV/1").pk == kept.pk

    def test_a_file_dropping_a_row_says_what_it_removed(self) -> None:
        self._upload(
            self._file(
                _row(datetime.date(YEAR, 1, 31), "FV/1", "1000.00"), _row(datetime.date(YEAR, 2, 28), "FV/2", "500.00")
            )
        )

        response = self._upload(self._file(_row(datetime.date(YEAR, 1, 31), "FV/1", "1000.00")))

        self.assertContains(response, "Removed 1 entry. Left out 1 row from other months or already in the register.")
        self.assertNotContains(response, "Added")
        assert list(RegisterEntry.objects.values_list("document", flat=True)) == ["FV/1"]

    def test_a_file_of_another_taxpayer_is_refused(self) -> None:
        response = self._upload(self._file(_row(datetime.date(YEAR, 1, 31), "FV/1", "1000.00"), nip="7402934665"))

        self.assertContains(response, "Not uploaded: the file is for NIP 7402934665, not yours (5206611611).")
        assert not RegisterEntry.objects.exists()

    def test_a_file_with_nothing_before_the_first_month_changes_nothing(self) -> None:
        self._upload(self._file(_row(datetime.date(YEAR, 1, 31), "FV/1", "1000.00")))

        response = self._upload(self._file(_row(datetime.date(YEAR, 8, 31), "FV/8", "1000.00")))

        self.assertContains(
            response,
            "Not uploaded: nothing to add. The file&#x27;s only row is from other months or already in the register.",
        )
        assert list(RegisterEntry.objects.values_list("document", flat=True)) == ["FV/1"]

    def test_a_document_typed_in_is_left_out(self) -> None:
        """Typed in before the file was uploaded, it would otherwise be counted twice."""
        self._entry(document="FV/1", revenue_date=datetime.date(YEAR, 1, 31))

        response = self._upload(
            self._file(
                _row(datetime.date(YEAR, 1, 31), "FV/1", "70000.00"), _row(datetime.date(YEAR, 2, 28), "FV/2", "1.00")
            )
        )

        self.assertContains(response, "Added 1 entry. Left out 1")
        assert sorted(RegisterEntry.objects.values_list("document", "source")) == [
            ("FV/1", RegisterEntry.Source.TYPED),
            ("FV/2", RegisterEntry.Source.UPLOADED),
        ]

    def test_a_typed_entry_stands_for_one_row_alike_in_every_figure(self) -> None:
        """An invoice's two rates and its difference are three rows; a fourth like one of them is not one
        of those typed in."""
        january = datetime.date(YEAR, 1, 31)
        february = datetime.date(YEAR, 2, 5)
        self._entry(document="FV/1", revenue_date=january, amount=D("1000.00"), rate=D(12))
        self._entry(document="FV/1", revenue_date=january, amount=D("200.00"), rate=D("8.5"))
        self._entry(document="FV/1", revenue_date=february, amount=D("-3.00"), rate=D(12))
        typed = [
            _row(january, "FV/1", "1000.00"),
            _row(january, "FV/1", "200.00", rate=D("8.5")),
            _row(february, "FV/1", "-3.00"),
        ]

        self.assertContains(self._upload(self._file(*typed)), "Not uploaded: nothing to add.")
        self.assertContains(
            self._upload(self._file(*typed, _row(february, "FV/1", "-3.00"))),
            "Not uploaded: row 4, FV/1, differs from the entry typed in for it.",
        )
        assert not RegisterEntry.objects.filter(source=RegisterEntry.Source.UPLOADED).exists()

    def test_a_file_declaring_entities_is_refused(self) -> None:
        xml = self._file(_row(datetime.date(YEAR, 1, 31), "FV/1", "1000.50"))
        declared = xml.replace(b"?>\n", b'?>\n<!DOCTYPE JPK [<!ENTITY e "">]>\n', 1).replace(
            b">1000.50<", b">1000&e;.50<"
        )

        self.assertContains(self._upload(declared), "Not uploaded: choose a JPK_EWP(4) file.")
        assert not RegisterEntry.objects.exists()

    def test_more_than_one_file_is_refused(self) -> None:
        """Whichever comes first: a file beside the one taken is stored as nothing, and said."""
        xml = self._file(_row(datetime.date(YEAR, 1, 31), "FV/1", "1000.00"))
        url = reverse("register_entries_upload", kwargs={"pk": self.seller.pk})

        for files in (
            {"file": SimpleUploadedFile("a.xml", xml), "other": SimpleUploadedFile("b.xml", xml)},
            {"other": SimpleUploadedFile("b.xml", xml), "file": SimpleUploadedFile("a.xml", xml)},
            {"file": [SimpleUploadedFile("a.xml", xml), SimpleUploadedFile("b.xml", xml)]},
        ):
            with self.subTest(files=list(files)):
                self.assertContains(self.client.post(url, files, follow=True), "Not uploaded: choose one file.")
        assert not RegisterEntry.objects.exists()

    def test_a_typed_invoice_with_other_figures_in_the_file_is_refused(self) -> None:
        """The other tool's corrected figure would otherwise be counted beside the typed one."""
        january = datetime.date(YEAR, 1, 31)
        self._entry(document="FV/1", revenue_date=january, amount=D("1000.00"))

        response = self._upload(self._file(_row(january, "FV/1", "900.00")))

        self.assertContains(
            response, "Not uploaded: row 1, FV/1, differs from the entry typed in for it. Change or delete that entry"
        )
        assert not RegisterEntry.objects.filter(source=RegisterEntry.Source.UPLOADED).exists()

    def test_an_uploaded_entry_changed_since_is_replaced_too(self) -> None:
        self._upload(self._file(_row(datetime.date(YEAR, 1, 31), "FV/1", "1000.00")))
        RegisterEntry.objects.update(kind=RegisterEntry.Kind.DIFFERENCE, revenue_date=datetime.date(YEAR, 8, 5))

        self._upload(self._file(_row(datetime.date(YEAR, 1, 31), "FV/1", "1000.00")))

        assert RegisterEntry.objects.get().revenue_date == datetime.date(YEAR, 1, 31)

    def test_an_amount_parted_by_a_comment_is_read_whole(self) -> None:
        xml = self._file(_row(datetime.date(YEAR, 1, 31), "FV/1", "1000.50"))

        self._upload(xml.replace(b">1000.50<", b">1000<!-- parted -->.50<"))

        assert RegisterEntry.objects.get().amount == D("1000.50")

    def test_an_amount_too_large_to_keep_is_refused(self) -> None:
        response = self._upload(self._file(_row(datetime.date(YEAR, 1, 31), "FV/1", "1000000000000.00")))

        self.assertContains(response, "Not uploaded: the amount in row 1 is too large.")
        assert not RegisterEntry.objects.exists()

    def test_a_first_month_in_january_offers_no_upload(self) -> None:
        """No month of its year was kept elsewhere, so no row of a file could be taken."""
        self.seller.first_month = datetime.date(YEAR, 1, 1)
        self.seller.save()
        url = reverse("register_entries_upload", kwargs={"pk": self.seller.pk})

        self.assertNotContains(self._register_page(), url)
        assert self.client.post(url).status_code == 404

    def test_a_file_that_is_not_a_jpk_ewp_is_refused(self) -> None:
        for xml in (b"not xml", b"<JPK/>"):
            with self.subTest(xml=xml):
                self.assertContains(self._upload(xml), "Not uploaded: choose a JPK_EWP(4) file.")

    def test_a_file_the_schema_refuses_is_refused(self) -> None:
        xml = self._file(_row(datetime.date(YEAR, 1, 31), "FV/1", "1000.00"))

        response = self._upload(xml.replace(b"<jpk:K_9>12</jpk:K_9>", b"<jpk:K_9>2</jpk:K_9>"))

        self.assertContains(response, "Not uploaded: the file is not a valid JPK_EWP(4) file.")

    def test_a_file_refused_throughout_is_given_up_on(self) -> None:
        """Finding what the schema refuses in every one of its rows would take minutes."""
        filed = self._file(_row(datetime.date(YEAR, 1, 31), "FV/1", "1.00"))
        start, end = filed.index(b"<jpk:EWPWiersz>"), filed.index(b"<jpk:EWPCtrl>")
        row = b"<jpk:EWPWiersz/>"
        rows = (uploads.LARGEST_RECORDS - len(filed)) // len(row)
        response = self._upload(filed[:start] + row * rows + filed[end:])

        self.assertContains(response, "Not uploaded: the file is not a valid JPK_EWP(4) file.")

    def test_no_file_is_refused(self) -> None:
        response = self.client.post(reverse("register_entries_upload", kwargs={"pk": self.seller.pk}), follow=True)

        self.assertContains(response, "Not uploaded: choose a file.")

    def test_a_file_too_large_is_refused(self) -> None:
        """Also one cut off as it came in, at the most a request may send."""
        for largest in (uploads.LARGEST_RECORDS, uploads.LARGEST):
            with self.subTest(largest):
                self.assertContains(self._upload(b" " * (largest + 1)), "Not uploaded: choose a file under 2 MB.")

    def test_a_busy_year_is_taken(self) -> None:
        """5,000 invoices, each with every column filled in."""
        row = _row(
            datetime.date(YEAR, 1, 31),
            "FV/123/01/2026",
            "12345.50",
            ksef_number=KSEF_NUMBER,
            counterparty_country="DE",
            counterparty_tax_id="123456789",
            note="Software development services",
        )

        assert len(self._file(*[row] * 5000)) < uploads.LARGEST_RECORDS

    def test_the_register_offers_it(self) -> None:
        self.assertContains(self._register_page(), reverse("register_entries_upload", kwargs={"pk": self.seller.pk}))
        self.assertNotContains(
            self._register_page(YEAR - 1), reverse("register_entries_upload", kwargs={"pk": self.seller.pk})
        )

    def test_an_uploaded_entrys_country_outside_the_list_is_kept(self) -> None:
        entry = self._entry(buyer_country="AQ")

        response = self.client.post(
            reverse("register_entry_edit", kwargs={"pk": entry.pk}),
            {
                "revenue_date": f"{YEAR}-03-31",
                "document": "FV/3/2026",
                "amount": "1.00",
                "rate": "12",
                "buyer_country": "AQ",
            },
        )

        assert response.status_code == 302
        entry.refresh_from_db()
        assert entry.buyer_country == "AQ"


class CurrencyEntryTests(EntriesTestCase):
    """A document typed in its own currency, converted to PLN at NBP's rate for the working day
    before the date of the przychód, as an invoice issued here is, and then taking its payment."""

    def setUp(self) -> None:
        super().setUp()

        # NBP's rate for the working day before 31 March, the date of the przychód.
        self.publisher.add_rate("EUR", datetime.date(YEAR, 3, 30), "4.3000")

    def _in_eur(self, **fields: str):  # noqa: ANN202
        return self._post(currency="EUR", amount="1000.00", **fields)

    def _edit(self, entry: RegisterEntry, **fields: str):  # noqa: ANN202
        data = {
            "revenue_date": entry.revenue_date.isoformat(),
            "document": entry.document,
            "amount": f"{entry.currency_amount}",
            "currency": entry.currency,
            "rate": "12",
            **fields,
        }

        return self.client.post(reverse("register_entry_edit", kwargs={"pk": entry.pk}), data)

    def _record_payment(self, entry: RegisterEntry) -> None:
        RegisterEntry.objects.filter(pk=entry.pk).update(
            paid_on=datetime.date(YEAR, 4, 10), payment_rate=D("4.2500"), payment_rate_date=datetime.date(YEAR, 4, 9)
        )
        entry.refresh_from_db()

    def test_an_amount_in_another_currency_is_converted(self) -> None:
        self._in_eur()

        entry = RegisterEntry.objects.get()
        assert (entry.amount, entry.currency, entry.currency_amount) == (D("4300.00"), "EUR", D("1000.00"))
        assert (entry.revenue_rate, entry.revenue_rate_date) == (D("4.3000"), datetime.date(YEAR, 3, 30))
        assert entry.takes_payment

    def test_its_form_shows_the_amount_in_its_currency_and_in_pln(self) -> None:
        self._in_eur()
        entry = RegisterEntry.objects.get()

        response = self.client.get(reverse("register_entry_edit", kwargs={"pk": entry.pk}))

        self.assertContains(response, 'value="1000.00"')
        self.assertContains(response, '<option value="EUR" selected>EUR</option>', html=True)
        self.assertContains(response, '<span class="money">PLN 4\u2009300.00</span> at NBP 4.3000 (30 Mar)')

    def test_an_amount_in_pln_is_kept_as_typed(self) -> None:
        self._post(currency="PLN")

        entry = RegisterEntry.objects.get()
        assert (entry.amount, entry.currency, entry.currency_amount, entry.revenue_rate) == (
            D("70000.00"),
            "",
            None,
            None,
        )
        assert not entry.takes_payment

    def test_a_negative_amount_in_another_currency_takes_no_payment(self) -> None:
        self._post(currency="EUR", amount="-100.00")

        entry = RegisterEntry.objects.get()
        assert entry.amount == D("-430.00")
        assert not entry.takes_payment

    def test_an_fx_difference_in_another_currency_is_refused(self) -> None:
        response = self._in_eur(difference="1")

        self.assertContains(response, "Enter an FX difference in PLN.")
        assert not RegisterEntry.objects.exists()

    def test_nbp_unreachable_adds_nothing(self) -> None:
        self.publisher.unreachable(NBP_API)

        response = self._in_eur()

        self.assertContains(response, "exchange rate could not be fetched. Try again later.")
        assert not RegisterEntry.objects.exists()

    def test_a_paid_entry_keeps_its_currency(self) -> None:
        self._in_eur()
        entry = RegisterEntry.objects.get()
        self._record_payment(entry)

        response = self._edit(entry, currency="PLN", amount="4300.00")

        self.assertContains(response, "Remove the payment date first.")
        entry.refresh_from_db()
        assert entry.currency == "EUR"

    def test_a_paid_entry_keeps_a_positive_amount(self) -> None:
        """A negative amount takes no payment, so the payment would stay with no way to remove it."""
        self._in_eur()
        entry = RegisterEntry.objects.get()
        self._record_payment(entry)

        response = self._edit(entry, amount="-100.00")

        self.assertContains(response, "Remove the payment date first.")
        entry.refresh_from_db()
        assert entry.currency_amount == D("1000.00")

    def test_a_paid_entry_takes_no_number_with_an_fx_difference_typed_in(self) -> None:
        """Its payment gives it an FX difference, which the typed one would count twice."""
        self._in_eur()
        entry = RegisterEntry.objects.get()
        self._record_payment(entry)
        self._entry(
            kind=RegisterEntry.Kind.DIFFERENCE,
            document="FV/4/2026",
            entered_on=datetime.date(YEAR, 4, 10),
            revenue_date=datetime.date(YEAR, 4, 10),
            amount=D("-50.00"),
        )

        response = self._edit(entry, document="FV/4/2026")

        self.assertContains(response, "Invoice FV/4/2026 already has an FX difference entry. Delete it first.")
        entry.refresh_from_db()
        assert entry.document == "FV/3/2026"

    def test_a_date_taken_only_under_the_write_lock_saves_nothing_unconverted(self) -> None:
        """The start date moved while the form was being saved: the date refused when NBP would
        have been asked is taken under the lock, so the amount was never converted."""
        self.seller.business_started_on = datetime.date(YEAR, 4, 1)
        self.seller.save()
        convert = entries.conversion

        def business_started_earlier(*arguments: object, **keywords: bool) -> entries.Conversion:
            converted = convert(*arguments, **keywords)  # ty: ignore[invalid-argument-type]
            Seller.objects.filter(pk=self.seller.pk).update(business_started_on=datetime.date(YEAR - 1, 1, 1))
            return converted

        with mock.patch.object(entries, "conversion", business_started_earlier):
            response = self._in_eur(revenue_date=f"{YEAR}-03-15")

        self.assertContains(response, "Not converted. Try again.")
        assert not RegisterEntry.objects.exists()

    def test_a_date_out_of_range_is_refused_in_its_field(self) -> None:
        """Refused as any date outside the months kept elsewhere is, before NBP is asked."""
        for field, refusal in (
            ("revenue_date", f"Enter 1 January {YEAR} or later."),
            ("paid_on", f"Enter a date from 31 March {YEAR} to today."),
        ):
            with self.subTest(field=field):
                response = self._in_eur(**{field: "0001-01-01"})

                self.assertContains(response, refusal)
                assert not RegisterEntry.objects.exists()

    def test_an_entry_imported_in_a_currency_off_the_list_keeps_it(self) -> None:
        """KSeF may bring a currency NBP quotes that the list leaves out: its form offers it, and
        saving the form converts it in it."""
        self.publisher.add_rate("JPY", datetime.date(YEAR, 3, 30), "0.026000")
        entry = self._entry(
            source=RegisterEntry.Source.KSEF, amount=D("2600.00"), currency="JPY", currency_amount=D("100000.00")
        )

        page = self.client.get(reverse("register_entry_edit", kwargs={"pk": entry.pk}))
        self._edit(entry, note="Corrected note")

        self.assertContains(page, '<option value="JPY" selected>JPY</option>', html=True)
        entry.refresh_from_db()
        assert (entry.currency, entry.amount, entry.note) == ("JPY", D("2600.00"), "Corrected note")

    def test_a_paid_entry_is_dated_by_the_day_it_was_paid_at_the_latest(self) -> None:
        self._in_eur()
        entry = RegisterEntry.objects.get()
        self._record_payment(entry)

        response = self._edit(entry, revenue_date=f"{YEAR}-04-30")

        self.assertContains(response, f"Enter the payment date, 10 April {YEAR}, or earlier.")

    def test_it_can_be_added_with_the_day_it_was_paid(self) -> None:
        self.publisher.add_rate("EUR", datetime.date(YEAR, 4, 9), "4.2500")

        self._in_eur(paid_on=f"{YEAR}-04-10")

        entry = RegisterEntry.objects.get()
        assert (entry.paid_on, entry.payment_rate) == (datetime.date(YEAR, 4, 10), D("4.2500"))
        assert entry.payment_rate_date == datetime.date(YEAR, 4, 9)
        (difference,) = [
            each
            for each in ewidencja.register(self.seller, YEAR).entries
            if each.kind == ewidencja.EntryKind.DIFFERENCE
        ]
        assert (difference.revenue_date, difference.amount) == (datetime.date(YEAR, 4, 10), D("-50.00"))

    def test_a_payment_from_the_day_it_was_entered_is_taken(self) -> None:
        """Entered on 10 March and paid on the 20th, before March's revenue arose on the 31st, which
        is when its difference does."""
        self.publisher.add_rate("EUR", datetime.date(YEAR, 3, 19), "4.2500")

        self._in_eur(entered_on=f"{YEAR}-03-10", paid_on=f"{YEAR}-03-20")

        entry = RegisterEntry.objects.get()
        assert (entry.paid_on, entry.payment_rate) == (datetime.date(YEAR, 3, 20), D("4.2500"))
        assert entry.difference_date == datetime.date(YEAR, 3, 31)

    def test_a_paid_entry_is_entered_by_the_day_it_was_paid_at_the_latest(self) -> None:
        """Paid before its revenue arose, it is refused in the entry date's field, whether that is
        moved after the payment or cleared, and the date of the przychód stands."""
        self.publisher.add_rate("EUR", datetime.date(YEAR, 3, 19), "4.2500")
        self._in_eur(entered_on=f"{YEAR}-03-10", paid_on=f"{YEAR}-03-20")
        entry = RegisterEntry.objects.get()

        for entered_on in (f"{YEAR}-03-25", ""):
            with self.subTest(entered_on=entered_on):
                response = self._edit(entry, entered_on=entered_on)
                assert response.context["errors"] == {
                    "entered_on": f"Enter the payment date, 20 March {YEAR}, or earlier."
                }

        self._edit(entry, entered_on=f"{YEAR}-03-15")
        entry.refresh_from_db()
        assert entry.entered_on == datetime.date(YEAR, 3, 15)

    def test_a_payment_date_with_an_entry_date_out_of_range_is_refused(self) -> None:
        """In the entry date's field, before NBP is asked about the payment."""
        self.seller.business_started_on = datetime.date(YEAR, 1, 1)
        self.seller.save()

        response = self._in_eur(entered_on="0001-01-01", paid_on="0001-01-02")

        self.assertContains(response, f"Enter 1 January {YEAR} or later.")
        assert not RegisterEntry.objects.exists()

    def test_a_payment_before_nbps_first_table_is_refused(self) -> None:
        self.seller.business_started_on = datetime.date.min
        self.seller.save()

        response = self._in_eur(entered_on="0001-01-01", paid_on="0001-01-01")

        assert response.context["errors"] == {"paid_on": "NBP has no exchange rate for this date."}
        assert not RegisterEntry.objects.exists()

    def test_a_payment_date_is_refused_for_an_amount_in_pln_or_a_negative_one(self) -> None:
        for fields, refusal in (
            ({"currency": "PLN"}, "Leave empty for an invoice in PLN."),
            ({"currency": "EUR", "amount": "-100.00"}, "Leave empty for a negative amount."),
        ):
            with self.subTest(refusal=refusal):
                response = self._post(paid_on=f"{YEAR}-04-10", **fields)

                self.assertContains(response, refusal)
                assert not RegisterEntry.objects.exists()

    def test_a_payment_date_before_the_przychod_is_refused(self) -> None:
        response = self._in_eur(paid_on=f"{YEAR}-03-15")

        self.assertContains(response, f"Enter a date from 31 March {YEAR} to today.")
        assert not RegisterEntry.objects.exists()

    def test_a_payment_day_nbp_has_no_rate_for_adds_nothing(self) -> None:
        response = self._in_eur(paid_on=f"{YEAR}-04-10")

        self.assertContains(response, "NBP has no exchange rate for this date.")
        assert not RegisterEntry.objects.exists()

    def test_a_typed_fx_difference_on_it_is_refused_once_its_payment_is_recorded(self) -> None:
        """The register works its difference out from the payment, so a typed one would count twice."""
        self._in_eur()
        self._record_payment(RegisterEntry.objects.get())

        response = self._post(difference="1", document="FV/3/2026", revenue_date=f"{YEAR}-04-10", amount="50.00")

        self.assertContains(
            response, "Invoice FV/3/2026 has a payment date, so its FX difference is in the register already."
        )
        assert not RegisterEntry.objects.filter(kind=RegisterEntry.Kind.DIFFERENCE).exists()

    def test_a_typed_fx_difference_dated_before_it_is_refused_once_its_payment_is_recorded(self) -> None:
        """Whatever its date, the typed difference would be a second one on the invoice."""
        self._in_eur()
        self._record_payment(RegisterEntry.objects.get())

        response = self._post(difference="1", document="FV/3/2026", revenue_date=f"{YEAR}-03-20", amount="50.00")

        self.assertContains(
            response, "Invoice FV/3/2026 has a payment date, so its FX difference is in the register already."
        )
        assert not RegisterEntry.objects.filter(kind=RegisterEntry.Kind.DIFFERENCE).exists()

    def test_a_typed_fx_difference_dated_before_it_is_refused(self) -> None:
        """An FX difference arises on the invoice's payment, which comes after its date of
        przychód."""
        self._in_eur()

        response = self._post(difference="1", document="FV/3/2026", revenue_date=f"{YEAR}-03-20", amount="50.00")

        self.assertContains(response, f"Enter 31 March {YEAR} or later.")
        assert not RegisterEntry.objects.filter(kind=RegisterEntry.Kind.DIFFERENCE).exists()

    def test_a_typed_fx_difference_dated_before_an_invoice_in_pln_is_refused(self) -> None:
        """An invoice held in PLN alone, as an upload brings it in, takes no payment here, but its
        FX difference still can't come before it."""
        self._post()

        response = self._post(difference="1", document="FV/3/2026", revenue_date=f"{YEAR}-03-20", amount="50.00")

        self.assertContains(response, f"Enter 31 March {YEAR} or later.")
        assert not RegisterEntry.objects.filter(kind=RegisterEntry.Kind.DIFFERENCE).exists()

    def test_a_typed_fx_difference_is_dated_against_the_invoice_of_its_ksef_number(self) -> None:
        """An older invoice of the same number in PLN, stating no KSeF number, leaves the
        difference dated against the invoice its KSeF number names."""
        self._entry(revenue_date=datetime.date(YEAR, 1, 31), entered_on=datetime.date(YEAR, 1, 31), rate=D("8.5"))
        self._in_eur(ksef_number=KSEF_NUMBER)

        response = self._post(
            difference="1", document="FV/3/2026", ksef_number=KSEF_NUMBER, revenue_date=f"{YEAR}-03-20", amount="50.00"
        )

        self.assertContains(response, f"Enter 31 March {YEAR} or later.")
        assert not RegisterEntry.objects.filter(kind=RegisterEntry.Kind.DIFFERENCE).exists()

    def test_a_typed_fx_difference_naming_a_paid_invoice_by_its_ksef_number_is_refused(self) -> None:
        """Typed under another invoice's number, its KSeF number still names the paid invoice,
        whose payment gives it its difference already."""
        self._in_eur(ksef_number=KSEF_NUMBER)
        self._record_payment(RegisterEntry.objects.get())
        self._entry(document="FV/9/2026")

        response = self._post(
            difference="1", document="FV/9/2026", ksef_number=KSEF_NUMBER, revenue_date=f"{YEAR}-03-31", amount="50.00"
        )

        self.assertContains(
            response, "Invoice FV/3/2026 has a payment date, so its FX difference is in the register already."
        )
        assert not RegisterEntry.objects.filter(kind=RegisterEntry.Kind.DIFFERENCE).exists()

    def test_a_document_changed_into_an_fx_difference_dated_before_it_is_saved(self) -> None:
        """The entry changed is no longer the invoice its own difference is dated against."""
        entry = self._entry()
        data = {
            "difference": "1",
            "revenue_date": f"{YEAR}-03-20",
            "document": "FV/3/2026",
            "amount": "50.00",
            "rate": "12",
        }

        response = self.client.post(reverse("register_entry_edit", kwargs={"pk": entry.pk}), data)

        self.assertRedirects(response, reverse("ewidencja", kwargs={"pk": self.seller.pk, "year": YEAR}))
        entry.refresh_from_db()
        assert (entry.kind, entry.revenue_date) == (RegisterEntry.Kind.DIFFERENCE, datetime.date(YEAR, 3, 20))

    def test_a_typed_fx_difference_on_it_is_added_while_no_payment_is_recorded(self) -> None:
        """An invoice corrected later takes no payment date; its difference, worked out on the
        invoice as corrected, is typed in."""
        self._in_eur()

        self._post(difference="1", document="FV/3/2026", revenue_date=f"{YEAR}-04-10", amount="50.00")

        difference = RegisterEntry.objects.get(kind=RegisterEntry.Kind.DIFFERENCE)
        assert (difference.document, difference.amount) == ("FV/3/2026", D("50.00"))
