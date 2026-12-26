"""The year's VAT tab and a month's VAT page: producing a JPK_V7M or its correction, downloading and
deleting it, sending it, recording one filed elsewhere, and the VAT the first month takes over.
"""

from __future__ import annotations

import contextlib
import datetime
import html
import logging
import re
from typing import TYPE_CHECKING
from unittest import mock

from django.db import transaction
from django.urls import reverse
from lxml import etree

from wad import jpk_v7m, submission, vat, views
from wad.fakes.gateway import Outcome
from wad.jpk_gateway import metadata
from wad.models import Buyer, Invoice, Purchase, VatReturn, ViesResult
from wad.schema import SchemaValidationError
from wad.tests import gateway
from wad.tests.clock import today_is
from wad.tests.http import VIES_API
from wad.tests.pages import confirm_unrecord, current_step, refused
from wad.tests.test_vat import (
    AMERICAN,
    CORRECTS_BOTH,
    DECEMBER,
    GERMAN,
    NOVEMBER,
    OCTOBER,
    POLISH,
    TODAY,
    VatTestCase,
    parts_of,
)

if TYPE_CHECKING:
    import decimal
    from collections.abc import Callable, Generator

FILE_ELSEWHERE = "File this month's JPK_V7M elsewhere."

MINUTE = datetime.timedelta(minutes=1)


def _link(document: Invoice | Purchase) -> str:
    """An invoice's or a purchase's number as a page links it."""
    if isinstance(document, Purchase):
        page, number = "purchase_edit", document.invoice_number
    else:
        page, number = "invoice_detail", document.number

    return f'<a href="{reverse(page, kwargs={"pk": document.pk})}" class="link figures">{number}</a>'


class PageTestCase(VatTestCase):
    """The same taxpayer, logged in, reading and pressing what the pages draw."""

    def setUp(self) -> None:
        super().setUp()
        self.client.force_login(self.user)
        self.publisher.add_holiday("PL", datetime.date(2026, DECEMBER, 25))
        for year in (2025, 2027, 2028):
            self.publisher.add_country_year("PL", year)

    def _url(self, name: str = "vat_month", month: int = NOVEMBER, year: int = 2026) -> str:
        kwargs: dict[str, object] = {"pk": self.seller.pk, "year": year}
        if name != "vat_list":
            kwargs["month"] = month

        return reverse(name, kwargs=kwargs)

    def _page(self, month: int = NOVEMBER, year: int = 2026) -> str:
        response = self.client.get(self._url(month=month, year=year))
        assert response.status_code == 200

        return html.unescape(response.content.decode())

    def _newest(self, month: int = NOVEMBER) -> str:
        newest = next(iter(self._documents(month)), None)

        return str(newest.pk) if newest else ""

    def _press(self, month: int = NOVEMBER, **data: str):  # noqa: ANN202
        """Post the produce form as the page draws it."""
        return self.client.post(self._url("vat_create", month), {"after": self._newest(month), **data})

    def _record_filing(self, month: int = NOVEMBER, **data: str):  # noqa: ANN202
        """Post a form recording a filing as the page draws it."""
        return self.client.post(
            self._url("vat_record", month),
            {"after": self._newest(month), "filed_on": TODAY.isoformat(), "refund": "0", **data},
        )

    def _done(self, response, month: int = NOVEMBER) -> None:  # noqa: ANN001
        self.assertRedirects(response, self._url(month=month), fetch_redirect_response=False)

    def _chip(self, page: str) -> str:
        """The chip beside the month's heading."""
        found = re.search(r'<h2>JPK_V7M for .*?<span class="chip[^"]*">(.*?)</span>', page, re.DOTALL)
        assert found is not None

        return found.group(1)

    def _figures(self, page: str) -> dict[str, tuple[str, str]]:
        """The declaration as the page states it: each field with its words and its amount."""
        rows = re.findall(r"<td[^>]*>(P_\d+)</td>\s*<td[^>]*>(.*?)</td>\s*<td[^>]*>(.*?)</td>", page)

        return {field: (words, amount.replace("\N{THIN SPACE}", " ")) for field, words, amount in rows}


def offers(page: str, label: str) -> bool:
    """Whether the page carries a button of that label that can be pressed."""
    tag = re.search(rf"<button([^>]*)>{label}</button>", page)

    return tag is not None and " disabled" not in tag.group(1)


def selected(page: str, name: str) -> str | None:
    """The value chosen in the select of that name, or None for a page without it."""
    found = re.search(rf'<select[^>]*name="{name}".*?</select>', page, re.DOTALL)
    if found is None:
        return None

    chosen = re.search(r'<option value="([^"]*)" selected', found.group())

    return chosen.group(1) if chosen else ""


def is_ticked(page: str, name: str) -> bool:
    """Whether the checkbox of that id is ticked."""
    return re.search(rf'<input[^>]*id="{name}"[^>]* checked', page) is not None


def field(page: str, name: str) -> str | None:
    """What the field of that id holds, or None for a page without it."""
    tag = re.search(rf'<input[^>]*id="{name}"[^>]*>', page)
    if tag is None:
        return None

    value = re.search(r'value="([^"]*)"', tag.group())

    return value.group(1) if value else ""


class TabTests(PageTestCase):
    def _rows(self, year: int = 2026) -> dict[str, tuple[str, str, str]]:
        """The tab's rows by month: the VAT to pay, when it is due and the chips."""
        page = html.unescape(self.client.get(self._url("vat_list", year=year)).content.decode())
        rows = re.findall(
            r'<td[^>]*><a[^>]*class="link">(\w+)</a></td>\s*<td[^>]*>(.*?)</td>\s*<td[^>]*>(.*?)</td>'
            r"\s*<td[^>]*>(.*?)</td>",
            page,
        )

        return {
            month: (to_pay, due, ", ".join(re.findall(r'class="chip[^"]*">(.*?)<', chips)))
            for month, to_pay, due, chips in rows
        }

    def test_each_month_says_its_vat_to_pay_its_date_and_where_it_stands(self) -> None:
        """A waiting month has no amount. 25 December 2026 is a holiday and then a weekend."""
        self._purchase("1000.00", deduct=False)

        assert self._rows() == {
            "November": ("230.00", "28 Dec 2026", "15 days late"),
            "December": ("", "25 Jan 2027", "Due 25 Jan"),
        }

        self._filed()
        assert self._rows() == {
            "November": ("230.00", "28 Dec 2026", "Filed 12 Jan, Unpaid"),
            "December": ("0.00", "25 Jan 2027", "Due 25 Jan"),
        }

        self._purchase("100.00", deduct=False)
        # What was filed counts until the correction is.
        assert self._rows()["November"] == ("230.00", "28 Dec 2026", "Correction needed, Unpaid")
        assert self._rows(2027) == {"January": ("", "25 Feb 2027", "Not due yet")}

    def test_a_year_with_no_month_kept_here_says_so(self) -> None:
        page = self.client.get(self._url("vat_list", year=2025)).content.decode()

        assert "No JPK_V7M to file for 2025." in page

    def test_only_an_active_vat_payer_has_the_tab_and_its_pages(self) -> None:
        tab = f'href="{self._url("vat_list")}"'
        overview = reverse("obligations", kwargs={"pk": self.seller.pk, "year": 2026})
        assert tab in self.client.get(overview).content.decode()
        document = self._produced()

        self._seller(vat_registered_from=None)

        assert tab not in self.client.get(overview).content.decode()
        for url in (
            self._url("vat_list"),
            self._url(),
            reverse("vat_return_download", kwargs={"pk": document.pk}),
        ):
            assert self.client.get(url).status_code == 404, url
        for url in (
            self._url("vat_create"),
            self._url("vat_carry"),
            self._url("vat_record"),
            self._url("vat_payment_record"),
            self._url("vat_payment_remove"),
            reverse("vat_return_delete", kwargs={"pk": document.pk}),
            reverse("vat_return_send", kwargs={"pk": document.pk}),
            reverse("vat_return_status", kwargs={"pk": document.pk}),
        ):
            assert self.client.post(url).status_code == 404, url
        assert self._documents() == [document]

    def test_the_month_page_links_to_its_vat(self) -> None:
        link = f'href="{self._url()}"'
        month_page = reverse("month", kwargs={"pk": self.seller.pk, "year": 2026, "month": NOVEMBER})
        october = reverse("month", kwargs={"pk": self.seller.pk, "year": 2026, "month": OCTOBER})

        assert link in self.client.get(month_page).content.decode()
        assert self._url(month=OCTOBER) not in self.client.get(october).content.decode()

    def test_a_year_with_a_file_is_one_to_choose(self) -> None:
        VatReturn.objects.create(
            seller=self.seller,
            year=2023,
            month=5,
            state=VatReturn.State.FILED,
            filed_on=datetime.date(2023, 6, 20),
            to_pay=0,
            carried_over=0,
            carried_in=0,
        )

        assert self._url("vat_list", year=2023) in self.client.get(self._url("vat_list")).content.decode()


class MonthPageTests(PageTestCase):
    def test_the_page_states_the_sales_the_purchases_and_the_declaration(self) -> None:
        invoice = self._sale(GERMAN, "4000.49", name="Kernfeld Systeme GmbH")
        purchase = self._purchase("1000.00")

        page = self._page()

        assert "Kernfeld Systeme GmbH" in page
        assert reverse("invoice_detail", kwargs={"pk": invoice.pk}) in page
        assert "Example Cloud Ireland Ltd" in page
        assert reverse("purchase_edit", kwargs={"pk": purchase.pk}) in page
        assert self._figures(page) == {
            "P_11": ("Sales abroad", "4 000.00"),
            "P_12": ("Of which to EU businesses", "4 000.00"),
            "P_29": ("Purchases from EU businesses", "1 000.00"),
            "P_30": ("VAT on purchases from EU businesses", "230.00"),
            "P_37": ("Total net", "5 000.00"),
            "P_38": ("Total VAT", "230.00"),
            "P_42": ("Purchases deducted", "1 000.00"),
            "P_43": ("VAT on purchases deducted", "230.00"),
            "P_48": ("Total VAT deducted", "230.00"),
            "P_51": ("VAT to pay", "0.00"),
        }
        assert self._chip(page) == "15 days late"
        assert "False or missing data is punishable under the Kodeks karny skarbowy." in page
        assert offers(page, "Produce JPK_V7M")

    def test_purchases_from_poland_are_listed_with_what_is_deducted(self) -> None:
        """Net and VAT as charged, like the sales, and the half in the figures."""
        self._polish_purchase("2000.00", fixed_asset=True, supplier_name="Komputery sp. z o.o.")
        self._polish_purchase("300.00", car=True, supplier_name="Paliwa S.A.")
        self._polish_purchase("50.00", deduct=False, supplier_name="Hotel Klonowy")

        page = self._page()
        listed = " ".join(page.split("<h2>Purchases</h2>")[1].split("</table>")[0].split())

        assert "Hotel Klonowy" not in page
        for supplier, net, charged, deducted in (
            ("Komputery sp. z o.o.", "2 000.00", "460.00", "Yes"),
            ("Paliwa S.A.", "300.00", "69.00", "Half"),
        ):
            row = listed.split(f">{supplier}</td>")[1].split("</tr>")[0]
            assert [each.split("<")[0] for each in row.split('money">')[1:]] == [net, charged]
            assert f">{deducted}</td>" in row
        assert self._figures(page) == {
            "P_38": ("Total VAT", "0.00"),
            "P_40": ("Fixed assets deducted", "2 000.00"),
            "P_41": ("VAT on fixed assets deducted", "460.00"),
            "P_42": ("Other purchases deducted", "150.00"),
            "P_43": ("VAT on other purchases deducted", "35.00"),
            "P_48": ("Total VAT deducted", "495.00"),
            "P_51": ("VAT to pay", "0.00"),
            "P_53": ("Excess VAT", "495.00"),
            "P_62": ("Excess carried over to December", "495.00"),
        }

    def test_a_purchase_not_answered_is_waited_for(self) -> None:
        for number in ("FV/7", "FV/8"):
            self._polish_purchase("100.00", deduct=None, invoice_number=number)

        page = self._page()

        first, second = map(_link, Purchase.objects.order_by("invoice_number"))
        assert f"Choose whether to deduct the VAT on purchases {first} and {second}." in page

    def test_a_number_found_elsewhere_in_the_reason_is_linked_where_it_is_named(self) -> None:
        for number in ("VAT", "FV/1", "FV/11"):
            self._polish_purchase("100.00", deduct=None, invoice_number=number)

        page = self._page()

        first, second, third = map(_link, Purchase.objects.order_by("invoice_number"))
        assert f"Choose whether to deduct the VAT on purchases {first}, {second} and {third}." in page

    def test_the_invoice_of_a_vat_number_changed_since_is_linked(self) -> None:
        invoice = self._sale(GERMAN, "100.00", name="Kernfeld")
        Buyer.objects.filter(pk=invoice.buyer_id).update(tax_id="111111111")

        assert f"changed after invoice {_link(invoice)} was issued." in self._page()

    def test_the_excess_names_the_months_it_comes_from_and_goes_to(self) -> None:
        self._seller(vat_registered_from=datetime.date(2026, OCTOBER, 1))
        self._elsewhere(OCTOBER, carried_over=7)

        figures = self._figures(self._page())

        assert figures["P_39"] == ("Excess carried over from October", "7.00")
        assert figures["P_62"] == ("Excess carried over to December", "7.00")

    def test_every_month_kept_here_has_a_page_and_no_other_does(self) -> None:
        for month in (OCTOBER, 0, 13):
            assert self.client.get(self._url(month=month)).status_code == 404, month

    def test_a_month_not_kept_here_is_left_as_it_was(self) -> None:
        """Nothing is converted on the way to finding no page."""
        with mock.patch("wad.views._fill_vat_gaps") as fills:
            assert self.client.get(self._url(month=OCTOBER)).status_code == 404
            fills.assert_not_called()
            self._page()

        fills.assert_called_once_with(self.seller, 2026, NOVEMBER)

    def test_a_month_not_over_can_be_neither_produced_nor_recorded(self) -> None:
        with today_is(datetime.date(2026, NOVEMBER, 20)):
            page = self._page()
            response = self._press()

        assert "From 1 December 2026." in page
        assert "Filed elsewhere" not in page
        assert self._chip(page) == "Not due yet"
        assert refused(response, to=self._url()) == "Not produced: from 1 December 2026."

    def test_sales_in_poland_are_shown_with_their_vat(self) -> None:
        """The column is there only for them, and what they add is to be paid."""
        self._sale(("US", "12-3456789"), "3000.00", name="American")
        heading = '<th class="label text-right py-3 px-5">VAT</th>'
        assert heading not in self._page()

        self._sale(("PL", "5261040828"), "1000.00", name="Polna")
        page = self._page()

        figures = self._figures(page)
        assert figures["P_19"] == ("Sales in Poland with 23% VAT", "1 000.00")
        assert figures["P_20"] == ("VAT on sales in Poland", "230.00")
        assert figures["P_51"] == ("VAT to pay", "230.00")
        assert heading in page
        listed = page.split("<h2>Sales</h2>")[1].split("</table>")[0]
        assert listed.count('<td class="py-2.5 px-5 text-right money">230.00</td>') == 1

    def test_a_month_that_waits_says_for_what_in_place_of_its_figures(self) -> None:
        """December waits for November's file, and so can't be recorded as filed elsewhere either."""
        page = self._page(DECEMBER)

        assert current_step(page) == "Produce"
        # In the figures' place, and under the greyed button.
        assert page.count("File JPK_V7M for November 2026 first.") == 2
        assert self._figures(page) == {}
        assert "Filed elsewhere" not in page
        assert refused(self._press(DECEMBER), to=self._url(month=DECEMBER)) == (
            "Not produced: file JPK_V7M for November 2026 first."
        )

    def test_a_refused_month_offers_only_to_record_it(self) -> None:
        invoice = self._sale(("MC", "FR24365542273"), "4000.00")

        page = self._page()

        assert page.count(f"Invoice {_link(invoice)} is to a buyer in Monaco. {FILE_ELSEWHERE}") == 2
        assert self._figures(page) == {}
        assert current_step(page) == "File"
        with today_is(datetime.date(2026, NOVEMBER, 30)):
            assert current_step(self._page()) == "Produce"
        # The invoice is left out of the sales, which are not said to be none.
        assert "No sales to report." not in page
        assert "Filed elsewhere" in page
        assert field(page, "to_pay") == ""
        assert field(page, "carried_over") == "0"
        assert field(page, "carried_in") == "0"
        assert field(page, "filed_on") == TODAY.isoformat()


class ProduceTests(PageTestCase):
    def test_producing_keeps_a_file_to_download(self) -> None:
        self._purchase("1000.00")

        self._done(self._press())

        [document] = self._documents()
        page = self._page()
        assert "By 28 Dec 2026." in page
        assert not offers(page, "Produce JPK_V7M")
        download = reverse("vat_return_download", kwargs={"pk": document.pk})
        assert download in page
        response = self.client.get(download)
        assert response.content == bytes(document.xml)
        assert jpk_v7m.filename_of(document) in response["Content-Disposition"]

    def test_a_contract_with_no_invoice_yet_asks_for_the_tick(self) -> None:
        self._contract(*AMERICAN, name="Alderpine")

        page = self._page()
        response = self._press()

        assert "No November invoice for <span data-unmarked>Alderpine contract</span> yet." in page
        assert "Nothing else to report for November" in page
        assert refused(response, to=self._url(), field="complete") == vat.UNCONFIRMED_REFUSAL
        assert self._documents() == []

        self._done(self._press(complete="on"))
        assert len(self._documents()) == 1

    def test_a_polish_clients_invoice_is_asked_for_as_any_other(self) -> None:
        self._contract("PL", "5206611611", name="Polna")

        assert "No November invoice for <span data-unmarked>Polna contract</span> yet." in self._page()

    def test_a_private_persons_invoice_is_asked_for_in_the_register(self) -> None:
        """Issued elsewhere, it is missing from the file until it is added."""
        contract = self._contract("PL", "", name="Roe")
        Buyer.objects.filter(contracts=contract).update(is_business=False)

        self._asked_for_in_the_register("Roe")

    def test_a_construction_invoice_is_asked_for_in_the_register(self) -> None:
        """With VAT at the 5.5% rate, it is issued elsewhere too."""
        self._contract("PL", "5206611611", name="Polna", ryczalt_rate="5.50")

        self._asked_for_in_the_register("Polna")

    def _asked_for_in_the_register(self, name: str) -> None:
        register = reverse("ewidencja", kwargs={"pk": self.seller.pk, "year": 2026})
        named = f"No November invoice for <span data-unmarked>{name} contract</span>"
        assert f'{named} in the <a href="{register}" class="link">register</a> yet.' in self._page()
        assert refused(self._press(), to=self._url(), field="complete") == vat.UNCONFIRMED_REFUSAL

    def test_producing_checks_the_eu_buyers_in_vies_again(self) -> None:
        """Before the file is made, so it states no number VIES has come to call not valid."""
        invoice = self._sale(("DE", "999582762"), "100.00", name="Kernfeld")

        assert offers(self._page(), "Produce JPK_V7M")

        refusal = refused(self._press(), to=self._url())
        page = self._page()

        reason = "he VAT number of Kernfeld is not valid in VIES. File this month's JPK_V7M elsewhere."
        assert refusal == f"Not produced: t{reason}"
        assert f"T{reason}" in page
        assert invoice.number in page
        assert not offers(page, "Produce JPK_V7M")
        assert self._figures(page) == {}
        assert self._documents() == []

    def test_no_answer_from_vies_is_produced_and_said_on_the_page(self) -> None:
        self._sale(("DE", "253821484"), "100.00", name="Kernfeld")
        self.publisher.unreachable(VIES_API)

        with self.assertLogs("wad.vies", logging.WARNING):
            self._done(self._press())

        assert len(self._documents()) == 1
        assert "VIES didn't answer for <span data-unmarked>Kernfeld</span>." in self._page()

        self._documents()[0].delete()
        self._filed()

        assert "VIES didn't answer" not in self._page()

    def test_a_filed_month_keeps_its_figures_whatever_vies_says_since(self) -> None:
        invoice = self._sale(("DE", "253821484"), "100.00")
        self._filed()
        Buyer.objects.filter(pk=invoice.buyer_id).update(
            vies_number="DE253821484", vies_result=ViesResult.NOT_VALID, vies_checked_on=TODAY
        )

        page = self._page()

        assert self._figures(page)["P_12"][1] == "100.00"
        assert "is not valid in VIES" not in page

    def test_a_purchase_without_its_payment_date_asks_for_the_tick(self) -> None:
        """Listed in January, it is named on November's page with the day that matters there."""
        purchase = self._purchase("100.00", service_end=datetime.date(2027, 1, 14))

        page = self._page()
        response = self._press()

        link = f'<a href="{reverse("purchase_edit", kwargs={"pk": purchase.pk})}" class="link figures">'
        supplier = "<span data-unmarked>Example Cloud Ireland Ltd</span>"
        named = f"Enter the payment date of {link}{purchase.invoice_number}</a> from {supplier}"
        assert f"{named} if you paid it by 30 November 2026." in page
        assert "Nothing else to report for November" in page
        assert refused(response, to=self._url(), field="complete") == vat.UNCONFIRMED_REFUSAL
        assert self._documents() == []

        self._done(self._press(complete="on"))
        assert len(self._documents()) == 1

    def test_a_filed_month_names_no_purchase_without_its_payment_date(self) -> None:
        self._filed()
        self._purchase("100.00", service_end=datetime.date(2027, 1, 14))

        page = self._page()

        assert "Enter the payment date of" not in page
        assert self._chip(page) == "Filed 12 Jan"

    def test_a_second_press_makes_no_second_file(self) -> None:
        self._done(self._press())

        response = self._press(after="")

        assert refused(response, to=self._url()) == (
            "Not produced: JPK_V7M for November 2026 has changed since you opened this page. Check it and try again."
        )
        assert len(self._documents()) == 1

    def test_a_file_its_schema_refuses_logs_the_elements_alone(self) -> None:
        """The validator's message quotes the taxpayer's details."""
        error = SchemaValidationError("Email: 'me@example.com' is not valid", elements=("Email",))

        with (
            mock.patch.object(jpk_v7m, "validate", side_effect=error),
            self.assertLogs("wad.views", "ERROR") as logged,
        ):
            response = self._press()

        assert refused(response, to=self._url()).startswith("Not produced: some of the seller's details")
        assert logged.records[0].getMessage() == f"A JPK_V7M for seller {self.seller.pk} failed its schema at Email"
        assert self._documents() == []

    def test_a_file_the_month_moved_on_from_is_marked(self) -> None:
        self._done(self._press())
        moved = "The month changed after you produced this file."
        assert moved not in self._page()

        purchase = self._purchase("1000.00")
        assert (
            f"{moved} If you already filed it elsewhere, record it under Filed elsewhere. "
            "Otherwise delete it and produce it again."
        ) in self._page()

        Purchase.objects.filter(pk=purchase.pk).delete()
        self._sale(("MC", "FR24365542273"), "4000.00")
        assert "Otherwise delete it and file the month elsewhere." in self._page()

    def test_a_file_of_a_month_that_waits_says_to_hold_it(self) -> None:
        """December's file states what November carries over, which is unknown once November is not
        filed after all; and an invoice not issued yet may still belong in it."""
        november = self._filed()
        self._produced(DECEMBER)
        assert "Don't file this yet." not in self._page(DECEMBER)

        self._record_filing(vat_return=str(november.pk), unrecord="1")
        assert self._held("File JPK_V7M for November 2026 first.") in self._page(DECEMBER)

        self._record_filing(vat_return=str(november.pk))
        draft = self._sale(GERMAN, None, DECEMBER, state=Invoice.State.DRAFT)
        assert self._held(f"Issue or delete invoice {draft.number} first.") in self._page(DECEMBER)

    def _held(self, wait: str) -> str:
        return f"Don't file this yet. {wait} If you already filed it elsewhere, record it under Filed elsewhere."


class RefundTests(PageTestCase):
    """November 2026, with 2300 to deduct, no sale, and nothing due."""

    def setUp(self) -> None:
        super().setUp()
        self._polish_purchase("10000.00")

    def test_a_month_with_excess_vat_offers_to_carry_it_over_or_ask_it_back(self) -> None:
        page = self._page()

        assert selected(page, "excess") == "carry"
        assert field(page, "asked_back") == "2300"
        assert "Paid within 180 days of filing" in page

        self._sale(AMERICAN, "4000.00")

        assert "Paid within 40 days of filing" in self._page()

    def test_a_month_without_excess_vat_offers_nothing(self) -> None:
        self._sale(POLISH, "10000.00")

        page = self._page()

        assert offers(page, "Produce JPK_V7M")
        assert 'name="excess"' not in page

    def test_the_excess_is_carried_over_unless_asked_back(self) -> None:
        self._done(self._press(excess="carry", asked_back="2300"))

        (document,) = self._documents()
        assert (document.refund, document.carried_over) == (0, 2300)

    def test_a_part_asked_back_is_stated_by_the_file_and_the_page(self) -> None:
        self._done(self._press(excess="refund", asked_back="1 000"))

        (document,) = self._documents()
        assert (document.refund, document.carried_over) == (1000, 1300)
        page = self._page()
        figures = self._figures(page)
        assert figures["P_54"] == ("Refund to your bank account", "1 000.00")
        assert figures["P_58"] == ("Refund due within 180 days", "")
        assert figures["P_62"] == ("Excess carried over to December", "1 300.00")
        assert "Delete this file" not in page

        self._done(self._record_filing(vat_return=str(document.pk)))

        page = self._page()
        assert self._figures(page) == figures
        assert self._chip(page) == "Filed 12 Jan"

    def test_a_correction_doesnt_ask_again(self) -> None:
        self._filed(refund=1000)
        self._polish_purchase("100.00")

        page = self._page()

        assert offers(page, "Produce correction")
        assert 'name="excess"' not in page
        assert self._figures(page)["P_54"] == ("Refund to your bank account", "1 000.00")

        self._done(self._press())

        assert self._documents()[0].refund == 1000

    def test_an_amount_the_month_does_not_have_is_refused_at_the_field_and_kept(self) -> None:
        """With the tick, which would have to be given again."""
        self._contract(*AMERICAN)
        for typed in ("", "0", "2301", "10.50", "some"):
            with self.subTest(typed=typed):
                response = self._press(excess="refund", asked_back=typed, complete="on")

                said = "Enter an amount in whole złote, no more than the excess VAT."
                assert refused(response, to=self._url(), field="asked_back") == said
                page = self._page()
                assert said in page
                assert selected(page, "excess") == "refund"
                assert field(page, "asked_back") == typed
                assert is_ticked(page, "complete")

        assert self._documents() == []

    def test_the_refund_is_kept_where_the_tick_is_missing(self) -> None:
        self._contract(*AMERICAN)

        self._press(excess="refund", asked_back="1000")

        page = self._page()
        assert "Tick the box to confirm there is nothing else to report." in page
        assert selected(page, "excess") == "refund"
        assert field(page, "asked_back") == "1000"
        assert not is_ticked(page, "complete")

    def test_the_amount_is_still_all_of_it_after_a_refusal_with_carry_over_chosen(self) -> None:
        """The browser doesn't send the hidden amount."""
        self._contract(*AMERICAN)

        self._press(excess="carry")

        page = self._page()
        assert "Tick the box to confirm there is nothing else to report." in page
        assert selected(page, "excess") == "carry"
        assert field(page, "asked_back") == "2300"

    def test_a_month_left_with_less_than_the_refund_is_recorded_as_corrected_elsewhere(self) -> None:
        self._filed(refund=1000)
        self._polish_purchase("-6500.00")

        page = self._page()

        assert "The excess VAT is now less than the refund you asked for." in page
        assert not offers(page, "Produce correction")
        assert current_step(page) == "File"
        assert self._chip(page) == "Correction needed"
        assert [field(page, name) for name in ("to_pay", "refund", "carried_over")] == ["0", "1000", "1300"]

        self._done(self._record_filing(carried_in="0", to_pay="0", refund="805", carried_over="0"))

        page = self._page()
        assert self._chip(page) == "Filed 12 Jan"
        assert self._figures(page)["P_54"] == ("Refund to your bank account", "805.00")


class DeleteTests(PageTestCase):
    def _delete(self, document: VatReturn):  # noqa: ANN202
        return self.client.post(reverse("vat_return_delete", kwargs={"pk": document.pk}))

    def test_a_file_not_filed_is_deleted_and_a_filed_one_is_not(self) -> None:
        document = self._produced()
        assert "Delete JPK_V7M for November 2026?" in self._page()

        self._done(self._delete(document))
        assert self._documents() == []

        document = self._filed()
        assert "Delete JPK_V7M" not in self._page()
        assert refused(self._delete(document), to=self._url()) == "Not deleted: this file has been filed."

        VatReturn.objects.filter(pk=document.pk).update(state=VatReturn.State.SENDING, filed_on=None)
        assert refused(self._delete(document), to=self._url()) == (
            "Not deleted: the Ministry is still processing this file."
        )
        assert self._documents() == [document]


class RecordTests(PageTestCase):
    def test_a_file_produced_here_is_recorded_as_filed_and_not_filed_after_all(self) -> None:
        document = self._produced()

        self._done(self._record_filing(vat_return=str(document.pk), upo="<UPO>kept</UPO>"))

        document.refresh_from_db()
        assert (document.state, document.filed_on, document.upo) == (VatReturn.State.FILED, TODAY, "<UPO>kept</UPO>")
        page = self._page()
        assert "Filed 12 Jan" in self._chip(page)
        assert offers(page, "Show UPO")
        assert offers(page, "Mark as not filed")
        assert "Already filed, and nothing has changed since." in page

        self._done(self._record_filing(vat_return=str(document.pk), unrecord="1"))

        document.refresh_from_db()
        assert (document.state, document.filed_on, document.upo) == (VatReturn.State.PRODUCED, None, "")

    def test_a_month_filed_elsewhere_states_the_figures_typed(self) -> None:
        self._sale(("MC", "FR24365542273"), "4000.00")

        self._done(self._record_filing(to_pay="1 840", refund="60", carried_over="99999999999999", carried_in="0"))

        [document] = self._documents()
        assert document.is_recorded_by_hand
        assert (document.to_pay, document.refund, document.carried_over) == (1840, 60, 10**14 - 1)
        assert document.carried_in == 0
        page = self._page()
        assert self._figures(page) == {
            "P_51": ("VAT to pay", "1 840.00"),
            "P_54": ("Refund to your bank account", "60.00"),
            "P_62": ("Excess carried over to December", "99 999 999 999 999.00"),
        }
        assert self._chip(page) == "Filed 12 Jan"
        assert reverse("vat_return_download", kwargs={"pk": document.pk}) not in page
        assert self.client.get(reverse("vat_return_download", kwargs={"pk": document.pk})).status_code == 404
        assert current_step(page) == "Pay"

    def test_deleting_the_record_asks_first(self) -> None:
        """The dialog sends what the record's own form would."""
        self._elsewhere()
        says = "The filing date, amounts and UPO you entered for November 2026 are deleted."

        self._done(confirm_unrecord(self.client, self._page(), says))
        assert self._documents() == []

    def test_its_correction_is_recorded_with_its_own_figures(self) -> None:
        """December took over 7 from November. Once November's is corrected to 9, December says it has
        to be corrected elsewhere, and its form holds the figures filed last and the new carry."""
        self._elsewhere(NOVEMBER, carried_over=7)
        self._elsewhere(DECEMBER, carried_in=7, to_pay=40, carried_over=0)
        moved = "The VAT carried over from November changed. Correct December elsewhere."
        assert moved not in self._page(DECEMBER)
        self._elsewhere(NOVEMBER, carried_over=9)

        page = self._page(DECEMBER)

        assert moved in page
        assert current_step(page) == "File"
        assert self._chip(page) == "Correction needed"
        assert "Corrected elsewhere" in page
        assert [field(page, name) for name in ("to_pay", "carried_over", "carried_in")] == ["40", "0", "9"]

        self._done(self._record_filing(DECEMBER, to_pay="38", carried_over="0", carried_in="9"), DECEMBER)

        newest, first = self._documents(DECEMBER)
        assert (newest.based_on, newest.carried_in, newest.to_pay) == (first, 9, 38)
        page = self._page(DECEMBER)
        assert moved not in page
        assert self._figures(page)["P_39"] == ("Excess carried over from November", "9.00")

    def test_what_was_typed_is_kept_beside_what_is_wrong_with_it(self) -> None:
        good = {"to_pay": "10", "carried_over": "0", "carried_in": "0"}
        too_early = "Enter a date from 1 December 2026 to today."
        for name, typed, said in (
            ("filed_on", "", "Enter a valid date."),
            ("filed_on", "2026-11-30", too_early),
            ("filed_on", "2027-01-13", too_early),
            ("to_pay", "", "Enter an amount in whole złote."),
            ("to_pay", "-5", "Enter an amount in whole złote."),
            ("refund", "", "Enter an amount in whole złote."),
            ("carried_over", "1.50", "Enter an amount in whole złote."),
            ("carried_in", "some", "Enter an amount in whole złote."),
            ("to_pay", "1" * 15, "Enter an amount in whole złote."),
        ):
            with self.subTest(name=name, typed=typed):
                response = self._record_filing(NOVEMBER, **{**good, name: typed})

                assert refused(response, to=self._url(), field=name) == said
                page = self._page()
                assert said in page
                assert field(page, name) == typed

        assert self._documents() == []

    def test_a_form_naming_another_months_file_finds_nothing(self) -> None:
        november = self._filed()

        for named in (str(november.pk), "not-an-id"):
            assert self._record_filing(DECEMBER, vat_return=named).status_code == 404, named


class CorrectionTests(PageTestCase):
    def test_a_filed_month_that_changed_gets_a_correction_of_both_parts(self) -> None:
        filed = self._filed()
        assert not offers(self._page(), "Produce correction")
        self._purchase("1000.00", deduct=False)

        page = self._page()

        assert self._chip(page) == "Correction needed"
        assert offers(page, "Produce correction")
        assert self._figures(page)["P_51"] == ("VAT to pay", "230.00")

        self._done(self._press())

        correction = self._documents()[0]
        assert correction.based_on == filed
        assert parts_of(correction) == CORRECTS_BOTH
        page = self._page()
        assert "JPK_V7M correction" in page
        assert "Due now." in page
        assert "Delete JPK_V7M correction for November 2026?" in page

    def test_a_correction_of_a_month_gone_elsewhere_is_recorded_from_what_was_filed(self) -> None:
        self._purchase("1000.00", deduct=False)
        self._filed()
        invoice = self._sale(("MC", "FR24365542273"), "4000.00")

        page = self._page()

        assert f"Invoice {_link(invoice)} is to a buyer in Monaco." in page
        assert "Corrected elsewhere" in page
        assert field(page, "to_pay") == "230"


class PayTests(PageTestCase):
    """November 2026, with one purchase not deducted: 230 to pay by 28 December, read on 12 January."""

    def setUp(self) -> None:
        super().setUp()
        self._purchase("1000.00", deduct=False)

    def _pay(self, paid_on: str = "2026-12-18", month: int = NOVEMBER, amount: str = "230.00"):  # noqa: ANN202
        return self.client.post(self._url("vat_payment_record", month), {"paid_on": paid_on, "amount": amount})

    def _step(self, month: int = NOVEMBER) -> str:
        """The Pay step in words."""
        step = self._page(month).split(">Pay</h2>")[1].split("</li>")[0]

        return " ".join(re.sub(r"<[^>]+>", " ", step).split())

    def _tab(self) -> str:
        return self.client.get(self._url("vat_list")).content.decode()

    def test_a_filed_month_is_paid_on_the_day_entered_and_unpaid_after_all(self) -> None:
        assert current_step(self._page()) == "Produce"
        self._filed()
        assert current_step(self._page()) == "Pay"
        assert "230.00 To the tax office, by 28 Dec." in self._step()

        self._done(self._pay())
        page = self._page()
        assert current_step(page) is None
        assert "230.00 Paid on 18 Dec." in self._step()
        assert "Interest" not in page
        assert not offers(page, "Record payment")
        assert 'id="vat-transfer-dialog"' not in page
        assert ">Paid</span>" in self._tab()

        self._done(self.client.post(self._url("vat_payment_remove")))
        assert offers(self._page(), "Record payment")
        assert ">Unpaid</span>" in self._tab()

    def test_the_transfer_is_stated_field_by_field(self) -> None:
        """The amount is the one left to pay, ungrouped, and the title names the form's symbol."""
        self._purchase("10000.00", deduct=False)
        dialog = self._page().split('id="vat-transfer-dialog"')[1]

        assert "VAT for November" in dialog
        assert "A przelew podatkowy, due 28 December." in dialog
        assert 'data-copies="2530.00"' in dialog
        assert f'data-copies="/TI/N{self.seller.nip}/OKR/26M11/SFP/JPK-V7M"' in dialog
        assert '<span class="money">JPK-V7M</span>' in dialog

    def test_a_correction_leaves_the_difference_to_transfer(self) -> None:
        self._filed()
        self._pay()
        self._purchase("100.00", deduct=False)
        assert "Transfer the remaining" not in self._step(), "what was filed counts until the correction is"

        self._filed()

        assert "Paid 230.00 . Total: 253.00 . Transfer the remaining 23.00 ." in self._step()
        assert "Interest may be owed from 29 December 2026." in self._step()
        page = self._page()
        assert 'data-copies="23.00"' in page
        assert (current_step(page), offers(page, "Mark as unpaid")) == ("Pay", True)

        assert field(page, "vat_amount") == "23.00"
        self._done(self._pay("2027-01-12", amount="23.00"))
        assert self.seller.vat_payments.count() == 2
        # The rest went after the due date.
        assert "Paid on 12 Jan. Interest may be owed from 29 December 2026." in self._step()

    def test_a_transfer_made_before_a_correction_is_recorded_at_its_own_amount(self) -> None:
        """230.00 went in time, and was recorded only once the correction raised the month to 253.00."""
        self._filed()
        self._purchase("100.00", deduct=False)
        self._filed()
        assert field(self._page(), "vat_amount") == "253.00"

        self._done(self._pay())

        assert "Paid 230.00 . Total: 253.00 . Transfer the remaining 23.00 ." in self._step()
        assert "Interest may be owed from 29 December 2026." in self._step()

    def test_a_payment_submitted_twice_is_recorded_once(self) -> None:
        """One of less than is owed, which leaves the month taking another payment: the second finds one
        the form did not show. What it typed is not kept, so the form offers what is left."""
        self._purchase("100.00", deduct=False)
        form = {"paid_on": "2026-12-18", "amount": "230.00", "paid_before": field(self._page(), "vat_paid_before")}
        self._done(self.client.post(self._url("vat_payment_record"), form))

        again = self.client.post(self._url("vat_payment_record"), form)
        assert "November's payments changed. Check what is left to pay." in refused(again, to=self._url())

        assert "Paid 230.00 . Total: 253.00 . Transfer the remaining 23.00 ." in self._step()
        assert field(self._page(), "vat_amount") == "23.00"

    def test_two_transfers_of_one_day_and_amount_are_both_recorded(self) -> None:
        """Each from a form that shows what was paid before it."""
        for paid_before in ("0.00", "100.00"):
            assert field(self._page(), "vat_paid_before") == paid_before
            form = {"paid_on": "2026-12-18", "amount": "100.00", "paid_before": paid_before}
            self._done(self.client.post(self._url("vat_payment_record"), form))

        assert "Paid 200.00 . Total: 230.00 . Transfer the remaining 30.00 ." in self._step()

    def test_an_amount_that_is_no_payment_is_refused_at_the_field_and_kept(self) -> None:
        for amount in ("", "0", "12.345", "abc"):
            with self.subTest(amount):
                refused(self._pay(amount=amount), to=self._url(), field="vat_amount")
                assert field(self._page(), "vat_amount") == amount

        assert not self.seller.vat_payments.exists()

    def test_a_correction_that_lowers_the_vat_leaves_it_overpaid(self) -> None:
        self._filed()
        self._pay()
        Purchase.objects.update(deduct=True)
        self._filed()

        assert "Paid 230.00 . Total: 0.00 . Overpaid by 230.00 ." in self._step()
        assert current_step(self._page()) is None

    def test_a_month_past_its_date_may_owe_interest(self) -> None:
        assert "Interest may be owed from 29 December 2026." in self._step()
        with today_is(datetime.date(2026, 12, 28)):
            assert "Interest" not in self._step()

    def test_a_month_that_waits_has_no_amount_to_pay(self) -> None:
        self._pay()
        self._purchase(None, deduct=False)
        assert "Paid 230.00 . Total not known yet." in self._step()

        self.client.post(self._url("vat_payment_remove"))
        assert "Amount not known yet. Due 28 Dec." in self._step()
        assert not offers(self._page(), "Record payment")
        assert "the VAT for November is not known yet" in refused(self._pay(), to=self._url())

    def test_a_month_with_nothing_to_pay_says_so(self) -> None:
        Purchase.objects.all().delete()
        assert self._step().startswith("0.00 Nothing to pay.")
        with today_is(datetime.date(2026, 11, 20)):
            assert "Nothing to pay so far." in self._step()

        assert "VAT for November is 0" in refused(self._pay(), to=self._url())

    def test_a_day_before_the_month_is_refused_at_the_field_and_kept(self) -> None:
        response = self._pay("2026-10-31")

        refused(response, to=self._url(), field="vat_paid_on")
        assert field(self._page(), "vat_paid_on") == "2026-10-31"
        assert not self.seller.vat_payments.exists()

    def test_the_month_page_states_the_vat_and_whether_it_is_paid(self) -> None:
        self._filed()
        self._pay()
        url = reverse("month", kwargs={"pk": self.seller.pk, "year": 2026, "month": NOVEMBER})
        line = self.client.get(url).content.decode().split(">VAT</a>")[1].split("</div>")[0]

        assert re.findall(r">([^<>]*\S)</span>", line) == ["230.00", "Filed 12 Jan", "Paid"]

    def test_a_month_not_kept_here_takes_no_payment(self) -> None:
        assert self._pay(month=OCTOBER).status_code == 404
        assert self._pay(month=13).status_code == 404


class CarryTests(PageTestCase):
    """The first month kept here where the seller was registered before it."""

    def setUp(self) -> None:
        super().setUp()
        self._seller(
            vat_registered_from=datetime.date(2024, 5, 1),
            business_started_on=datetime.date(2024, 5, 1),
            first_month=datetime.date(2026, NOVEMBER, 1),
        )

    def _carry(self, typed: str, month: int = NOVEMBER):  # noqa: ANN202
        return self.client.post(self._url("vat_carry", month), {"vat_carried_in": typed})

    def test_the_month_waits_for_it_and_takes_it_over(self) -> None:
        label = "Excess VAT carried over from October 2026 (P_62)"
        page = self._page()
        assert label in page
        assert field(page, "vat_carried_in") == ""
        assert page.count("Enter the VAT carried over from October 2026.") == 2
        assert "Filed elsewhere" not in page

        self._done(self._carry("1 250"))

        self.seller.refresh_from_db()
        assert self.seller.vat_carried_in == 1250
        page = self._page()
        assert field(page, "vat_carried_in") == "1250"
        assert self._figures(page)["P_39"] == ("Excess carried over from October", "1 250.00")
        assert offers(page, "Produce JPK_V7M")

    def test_an_amount_not_in_whole_zlote_is_refused(self) -> None:
        response = self._carry("12,50")

        assert refused(response, to=self._url(), field="vat_carried_in") == "Enter an amount in whole złote."
        assert field(self._page(), "vat_carried_in") == "12,50"
        self.seller.refresh_from_db()
        assert self.seller.vat_carried_in is None

    def test_a_first_month_moved_before_it_is_saved_does_not_take_it(self) -> None:
        """Moved to December by a save that took the write lock first: what was typed is October's
        excess, and December takes over November's."""
        atomic = transaction.atomic

        @contextlib.contextmanager
        def moved_first() -> Generator[None]:
            self._seller(first_month=datetime.date(2026, DECEMBER, 1))
            with atomic():
                yield

        with mock.patch.object(views.transaction, "atomic", moved_first):
            response = self._carry("1250")

        assert response.status_code == 404
        self.seller.refresh_from_db()
        assert self.seller.vat_carried_in is None

    def test_only_the_first_month_asks_for_it(self) -> None:
        assert self._carry("5", DECEMBER).status_code == 404

        self._seller(vat_registered_from=datetime.date(2026, NOVEMBER, 1))
        assert field(self._page(), "vat_carried_in") is None
        assert self._carry("5").status_code == 404


class SendTests(PageTestCase):
    """The File step sending a file through the JPK gateway, and what came of it. How the gateway is
    talked to is tested with the JPK_EWP's (test_jpk_gateway.py)."""

    def setUp(self) -> None:
        super().setUp()
        self.gateway = self.enterContext(gateway.talking_to())
        self._sale(GERMAN, "4000.49")
        self.document = self._produced()

    def _send(self, document: VatReturn | None = None, revenue: str = "480 000,00"):  # noqa: ANN202
        """Post the send form as the page draws it."""
        return self.client.post(
            reverse("vat_return_send", kwargs={"pk": (document or self.document).pk}), {"revenue": revenue}
        )

    def _ask(self, document: VatReturn | None = None):  # noqa: ANN202
        return self.client.post(reverse("vat_return_status", kwargs={"pk": (document or self.document).pk}))

    def _reload(self) -> VatReturn:
        self.document.refresh_from_db()

        return self.document

    def _claimed(self, *, ago: datetime.timedelta) -> None:
        """Leave the file as a send whose worker died before the gateway gave it a reference."""
        VatReturn.objects.filter(pk=self.document.pk).update(
            state=VatReturn.State.SENDING, sent_at=submission.before_now(ago)
        )

    @contextlib.contextmanager
    def _once_read(self, happens: Callable[[], object]) -> Generator[None]:
        """Have something happen to the file after a send has read it and before the send claims it."""
        read = views._authorising_revenue

        def meanwhile(typed: object) -> decimal.Decimal:
            happens()

            return read(typed)

        with mock.patch.object(views, "_authorising_revenue", side_effect=meanwhile):
            yield

    def _refused(self, document: VatReturn, reason: str) -> None:
        """Pressing Send answers with the reason and sends nothing, and the page gives it in place of
        the form."""
        response = self._send(document)

        assert (response.status_code, response.json()["error"]) == (409, reason)
        assert self.gateway.requests == []
        page = self._page(document.month)
        assert reason in page
        assert 'id="send-form"' not in page

    def test_a_file_not_yet_sent_asks_for_the_figure_of_two_years_before(self) -> None:
        page = self._page()

        assert "Przychód in your PIT return for 2025" in page
        assert offers(page, "Send")
        assert f'data-sends="{reverse("vat_return_status", kwargs={"pk": self.document.pk})}"' in page
        assert "data-in-flight" not in page
        assert "js/filing." in page
        assert current_step(page) == "File"

    def test_the_file_sent_is_the_one_produced_under_its_forms_codes(self) -> None:
        self._send()

        assert self.gateway.document() == bytes(self.document.xml)
        [form_code] = etree.fromstring(self.gateway.metadata()).iter(f"{{{metadata.NAMESPACE}}}FormCode")
        assert form_code.text == "JPK_VAT"
        assert dict(form_code.attrib) == {"systemCode": "JPK_V7M (3)", "schemaVersion": "1-0E"}
        assert self.gateway.declares("FileName") == jpk_v7m.filename_of(self.document)
        assert b"480000.00" in self.gateway.authorisation()

    def test_a_file_sent_waits_for_its_upo_and_is_filed_on_the_day_it_was_sent(self) -> None:
        sent = self._send()

        assert sent.status_code == 200
        assert sent.json()["in_flight"]
        page = self._page()
        assert "Sent. Waiting for the UPO." in page
        assert "data-in-flight" in page
        assert 'id="send-form"' not in page
        assert "Filed elsewhere" not in page

        with today_is(TODAY + datetime.timedelta(days=1)):
            assert not self._ask().json()["in_flight"]

        document = self._reload()
        assert (document.state, document.filed_on) == (VatReturn.State.FILED, TODAY)
        assert document.upo == self.gateway.reported(document.reference_number)["Upo"]
        page = self._page()
        assert self._chip(page) == "Filed 12 Jan"
        assert offers(page, "Show UPO")
        assert html.escape(document.upo, quote=False) in self.client.get(self._url()).content.decode()
        # The Ministry has it, so it is corrected rather than taken back.
        assert "Mark as not filed" not in page

    def test_a_correction_goes_after_it(self) -> None:
        self._send()
        self._ask()
        self._purchase("1000.00", deduct=False)
        correction = self._produced()

        assert offers(self._page(), "Send")
        self._send(correction)
        self._ask(correction)

        correction.refresh_from_db()
        assert correction.is_accepted
        assert self.gateway.document() == bytes(correction.xml)
        assert self._chip(self._page()) == "Filed 12 Jan"

    def test_a_file_the_ministry_rejects_says_why_and_can_go_again(self) -> None:
        self.gateway.answer_next(Outcome.REFUSE)
        self._send()
        self._ask()

        page = self._page()
        assert "Rejected: Weryfikacja negatywna - błąd w danych autoryzujących (code 419)" in page
        assert offers(page, "Send again")

        self._send()
        self._ask()

        assert self._reload().is_accepted

    def test_a_figure_that_is_not_an_amount_is_the_fields_error(self) -> None:
        response = self._send(revenue="")

        assert response.status_code == 200
        assert response.json()["errors"] == {"revenue": views.AUTHORISING_REFUSED}
        assert self.gateway.requests == []

    def test_a_gateway_that_cannot_be_reached_leaves_the_file_unsent(self) -> None:
        with gateway.unreachable("open_session"), self.assertLogs("wad.jpk_gateway.sending", "WARNING"):
            response = self._send()

        assert (response.status_code, response.json()["error"]) == (
            502,
            "Could not reach the Ministry. Try again later.",
        )
        page = self._page()
        assert "Could not reach the Ministry. Try again later." in page
        assert offers(page, "Send")

    def test_a_status_that_cannot_be_asked_for_leaves_the_file_in_flight(self) -> None:
        self._send()

        with gateway.unreachable("status"), self.assertLogs("wad.jpk_gateway.sending", "WARNING"):
            response = self._ask()

        assert response.status_code == 502
        assert self._reload().is_in_flight

    def test_a_seller_with_no_email_sends_nothing(self) -> None:
        """A JPK_V7M states it, which a JPK_EWP does not."""
        self._seller(email="")

        response = self._send()

        assert (response.status_code, response.json()["error"]) == (409, "Enter the seller's email.")
        assert self.gateway.requests == []

    def test_a_claim_that_lapsed_is_offered_again_and_goes(self) -> None:
        for released_by in ("page", "send"):
            with self.subTest(released_by=released_by):
                self._claimed(ago=submission.CLAIM_LAPSES + MINUTE)
                if released_by == "page":
                    page = self._page()
                    assert submission.lapsed(VatReturn) in page
                    assert offers(page, "Send")

                assert self._send().json()["in_flight"]

    def test_a_file_whose_claim_lapsed_is_not_sent_once_the_month_moved(self) -> None:
        """Sent from a page open since before, which read nothing that would release the claim."""
        self._claimed(ago=submission.CLAIM_LAPSES + MINUTE)
        self._purchase("1000.00")

        self._refused(self.document, views.OUTDATED_VAT)

    def test_a_file_whose_claim_lapses_as_it_is_sent_does_not_go_unchecked(self) -> None:
        """The claim still stood when the send read the file, and the month moved since."""
        self._claimed(ago=submission.CLAIM_LAPSES - MINUTE)
        self._purchase("1000.00")

        with self._once_read(lambda: self._claimed(ago=submission.CLAIM_LAPSES + MINUTE)):
            response = self._send()

        assert (response.status_code, response.json()["error"]) == (
            409,
            "JPK_V7M for November 2026 is with the Ministry.",
        )
        assert self.gateway.requests == []

    def test_a_file_deleted_as_it_is_sent_or_asked_after_says_so(self) -> None:
        """Deleted in another tab, once the request found it."""
        release = submission.release_lapsed_claims

        def deleted(model: type[VatReturn], *args: object, **period: int) -> None:
            release(model, *args, **period)
            VatReturn.objects.all().delete()

        for pressed in (self._send, self._ask):
            with self.subTest(pressed.__name__):
                VatReturn.objects.all().delete()
                document = self._produced()
                with mock.patch.object(views, "release_lapsed_claims", side_effect=deleted):
                    response = pressed(document)

                assert (response.status_code, response.json()["error"]) == (
                    409,
                    "JPK_V7M for November 2026 was deleted.",
                )

        assert self.gateway.requests == []

    def test_a_file_deleted_before_its_send_is_claimed_says_so(self) -> None:
        with self._once_read(lambda: VatReturn.objects.all().delete()):
            response = self._send()

        assert (response.status_code, response.json()["error"]) == (409, "JPK_V7M for November 2026 was deleted.")
        assert self.gateway.requests == []

    def test_a_file_recorded_by_hand_has_nothing_to_send(self) -> None:
        self.document.delete()
        self._elsewhere()
        [recorded] = self._documents()

        response = self._send(recorded)

        assert (response.status_code, response.json()["error"]) == (409, "JPK_V7M for November 2026 is already filed.")
        assert self.gateway.requests == []

    def test_a_file_the_month_moved_on_from_is_not_sent(self) -> None:
        self._purchase("1000.00")

        self._refused(self.document, views.OUTDATED_VAT)

    def test_a_file_whose_month_goes_elsewhere_is_not_sent(self) -> None:
        """December's invoice paid in November, which changes no figure of November's here."""
        self._sale(GERMAN, "100.00", DECEMBER, paid_on=datetime.date(2026, NOVEMBER, 20))

        self._refused(self.document, views.OUTDATED_VAT_ELSEWHERE)

    def test_a_file_whose_month_waits_is_not_sent(self) -> None:
        draft = self._sale(GERMAN, None, state=Invoice.State.DRAFT)

        self._refused(self.document, views.WAITING_VAT.format(wait=f"Issue or delete invoice {draft.number} first."))

    def test_a_file_the_month_was_filed_without_is_not_sent(self) -> None:
        """Another file of the month was filed since, which this one neither is nor corrects."""
        VatReturn.objects.create(
            seller=self.seller,
            year=2026,
            month=NOVEMBER,
            state=VatReturn.State.FILED,
            filed_on=TODAY,
            to_pay=0,
            carried_over=0,
            carried_in=0,
            created_at=self.document.created_at - datetime.timedelta(hours=1),
        )

        self._refused(self.document, views.OUTDATED_VAT)

    def test_a_file_waits_for_the_one_it_takes_its_carry_from(self) -> None:
        """December states what November carried over, which is settled once November is filed, and
        may have changed by then."""
        VatReturn.objects.filter(pk=self.document.pk).update(state=VatReturn.State.FILED, filed_on=TODAY)
        december = self._produced(DECEMBER)

        self._claimed(ago=MINUTE)
        self._refused(december, views.WAITING_VAT.format(wait="File JPK_V7M for November 2026 first."))

        VatReturn.objects.filter(pk=self.document.pk).update(state=VatReturn.State.FILED, carried_over=9)
        self._refused(december, views.OUTDATED_VAT)

    def test_a_file_waits_for_a_correction_of_the_month_it_takes_its_carry_from(self) -> None:
        """November is still filed with the carry December states, which its correction may change."""
        VatReturn.objects.filter(pk=self.document.pk).update(state=VatReturn.State.FILED, filed_on=TODAY)
        december = self._produced(DECEMBER)
        self._purchase("1000.00", deduct=False)
        self.document = self._produced()

        self._claimed(ago=MINUTE)

        self._refused(december, "The Ministry is still processing JPK_V7M for November 2026.")

    def test_a_lapsed_claim_of_the_month_before_holds_nothing_up(self) -> None:
        """Sent from a page open since before November's correction lapsed: the Ministry never had it."""
        VatReturn.objects.filter(pk=self.document.pk).update(state=VatReturn.State.FILED, filed_on=TODAY)
        december = self._produced(DECEMBER)
        self._purchase("1000.00", deduct=False)
        self.document = self._produced()
        self._claimed(ago=submission.CLAIM_LAPSES + MINUTE)

        assert self._send(december).json()["in_flight"]

    def test_a_file_in_flight_is_neither_deleted_nor_recorded_nor_sent_nor_followed_by_another(self) -> None:
        self._send()
        in_flight = self._reload()
        sent = len(self.gateway.requests)
        self._purchase("1000.00")

        assert not offers(self._page(), "Produce JPK_V7M")
        assert [
            refused(response, to=self._url())
            for response in (
                self.client.post(reverse("vat_return_delete", kwargs={"pk": in_flight.pk})),
                self._record_filing(vat_return=str(in_flight.pk)),
                self._press(),
            )
        ] == [
            "Not deleted: the Ministry is still processing this file.",
            "Not recorded: this file is with the Ministry.",
            "Not produced: the Ministry is still processing a file for November 2026.",
        ]
        assert self._send().status_code == 409

        assert self._documents() == [in_flight]
        assert self._reload().is_in_flight
        assert len(self.gateway.requests) == sent

    def test_a_file_whose_upload_was_lost_goes_back_to_unsent(self) -> None:
        with gateway.unreachable("store"), self.assertLogs("wad.jpk_gateway.sending", "WARNING"):
            self._send()
        VatReturn.objects.filter(pk=self.document.pk).update(
            sent_at=submission.before_now(submission.SESSION_LAPSES + MINUTE)
        )

        assert not self._ask().json()["in_flight"]
        assert (self._reload().state, self._reload().error) == (VatReturn.State.PRODUCED, VatReturn.LAPSED)

    def test_a_file_held_a_day_is_settled_by_hand(self) -> None:
        """Marked as not sent, then, sent again and held again, recorded as filed."""
        for fields, state in (
            ({"unrecord": "1"}, VatReturn.State.PRODUCED),
            ({"filed_on": TODAY.isoformat(), "upo": "<Potwierdzenie/>"}, VatReturn.State.FILED),
        ):
            self.gateway.answer_next(Outcome.PROCESS)
            self._send()
            VatReturn.objects.filter(pk=self.document.pk).update(
                sent_at=submission.before_now(submission.LONG_WAIT + MINUTE)
            )
            reference = self._reload().reference_number
            assert reference in self._page()

            self.client.post(
                reverse("vat_record", kwargs={"pk": self.seller.pk, "year": 2026, "month": NOVEMBER}),
                {"vat_return": self.document.pk, "after": self.document.pk, "reference": reference, **fields},
            )

            assert self._reload().state == state

    def test_sending_and_asking_are_posts(self) -> None:
        """Both change the file, which a prefetch must not."""
        for name in ("vat_return_send", "vat_return_status"):
            assert self.client.get(reverse(name, kwargs={"pk": self.document.pk})).status_code == 405, name
