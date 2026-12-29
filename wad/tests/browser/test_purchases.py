"""What the VAT choice of the seller form and the purchase form's Deduct VAT send, and the purchase's
form filled in from its invoice's PDF (static/js/purchase-pdf.js), in a browser."""

from __future__ import annotations

import datetime
from typing import TYPE_CHECKING
from unittest import mock

import pytest
from django.urls import reverse
from playwright.sync_api import expect

from wad import addons, purchase_reading, purchases
from wad.models import Purchase, Seller, VatReturn
from wad.tests.browser.conftest import choose, dropdown
from wad.tests.clock import today_is
from wad.tests.factories import seal_token
from wad.tests.invoice_pdfs import Reads, cii, invoice, pdf, vat
from wad.tests.ksef import talking_to
from wad.tests.supplier_invoices import supplier_invoice, taken

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from django.contrib.auth.models import User
    from playwright.sync_api import Page

    from wad.tests.browser.conftest import HeldRequests, PageErrors

pytestmark = pytest.mark.browser


def test_a_seller_becomes_an_active_vat_payer_and_adds_a_purchase(logged_in: Page, user: User) -> None:
    """Choosing Active VAT payer shows its date, which is sent; VAT-exempt hides it again. The
    purchase's form then sends the country chosen and the answer pressed."""
    page = logged_in
    seller = Seller.objects.create(
        user=user,
        name="Sarniecki Software",
        address="ul. X 1, 00-001 Warszawa",
        country="PL",
        nip="5206611611",
        email="me@example.com",
        business_started_on=datetime.date(2026, 1, 1),
        taxes_enabled=True,
    )

    page.goto(reverse("seller_edit", kwargs={"pk": seller.pk}))
    since = page.get_by_label("From *")
    expect(since).to_be_hidden()
    page.get_by_role("button", name="Active VAT payer").click()
    expect(since).to_be_visible()
    page.get_by_role("button", name="VAT-exempt").click()
    expect(since).to_be_hidden()
    page.get_by_role("button", name="Active VAT payer").click()
    since.fill("2026-03-01")
    page.get_by_role("button", name="Save", exact=True).click()
    expect(page.get_by_text("Seller saved.")).to_be_visible()

    seller.refresh_from_db()
    assert seller.vat_registered_from == datetime.date(2026, 3, 1)

    with today_is(datetime.date(2026, 4, 2)):
        page.goto(reverse("purchase_create", kwargs={"pk": seller.pk}))
        page.get_by_label("Name *").fill("Cloud Inc.")
        choose(page, "supplier_country", "Canada")
        page.get_by_label("Number *", exact=True).fill("INV-1")
        page.get_by_label("Total *").fill("100")
        choose(page, "currency", "PLN")
        page.get_by_label("Invoice date *").fill("2026-04-01")
        page.get_by_label("Service period ends *").fill("2026-03-31")
        page.get_by_role("group", name="Deduct VAT").get_by_role("button", name="No").click()
        page.get_by_role("button", name="Add purchase").click()
        expect(page.get_by_role("link", name="INV-1")).to_be_visible()

    purchase = Purchase.objects.get()
    assert (purchase.supplier_country, purchase.currency, purchase.deduct) == ("CA", "PLN", False)


@pytest.fixture
def add_purchase(logged_in: Page, user: User) -> Iterator[Page]:
    """Add purchase, opened on 16 December 2026 by an active VAT payer whose last purchase from Hosting
    GmbH had its VAT deducted."""
    seller = Seller.objects.create(
        user=user,
        name="Sarniecki Software",
        address="ul. X 1, 00-001 Warszawa",
        country="PL",
        nip="5206611611",
        business_started_on=datetime.date(2026, 1, 1),
        taxes_enabled=True,
        vat_registered_from=datetime.date(2026, 10, 1),
    )
    Purchase.objects.create(
        seller=seller,
        supplier_name="Hosting GmbH",
        supplier_country="DE",
        supplier_vat_number="811111111",
        invoice_number="R-100",
        invoice_date=datetime.date(2026, 11, 1),
        service_end=datetime.date(2026, 10, 31),
        amount="100",
        currency="PLN",
        amount_pln="100",
        deduct=True,
    )

    with today_is(datetime.date(2026, 12, 16)):
        logged_in.goto(reverse("purchase_create", kwargs={"pk": seller.pk}))
        yield logged_in


def _choose_pdf(page: Page, content: bytes) -> None:
    page.locator("#file").set_input_files({"name": "invoice.pdf", "mimeType": "application/pdf", "buffer": content})


def test_a_pdf_fills_in_the_form_and_is_saved_with_it(add_purchase: Page) -> None:
    """What the invoice says goes into the fields, the lists and Deduct VAT drawn with it, and the file
    stays chosen, so Add purchase sends both."""
    page = add_purchase
    notice = page.locator("#pdf-notice")
    expect(notice).to_be_hidden()

    _choose_pdf(page, pdf(cii(currency="PLN")))

    expect(notice).to_have_text("Filled in from the PDF. Check the details.")
    expect(page.get_by_label("Name *")).to_have_value("Hosting GmbH")
    expect(dropdown(page, "supplier_country")).to_contain_text("Germany")
    expect(dropdown(page, "currency")).to_contain_text("PLN")
    expect(page.get_by_label("Service period ends *")).to_have_value("2026-11-30")
    expect(page.get_by_label("Paid on")).to_have_value("")
    deduct = page.get_by_role("group", name="Deduct VAT")
    expect(deduct.get_by_role("button", name="Yes")).to_have_attribute("aria-current", "true")

    page.get_by_role("button", name="Add purchase").click()
    expect(page.get_by_role("link", name="R-200")).to_be_visible()

    purchase = Purchase.objects.get(invoice_number="R-200")
    assert (str(purchase.amount), purchase.currency, purchase.deduct) == ("100.10", "PLN", True)
    assert purchase.file.name == "invoice.pdf"


def test_no_pdf_chosen_empties_what_the_last_one_filled_in(add_purchase: Page) -> None:
    """But not what was typed."""
    page = add_purchase
    page.get_by_label("Description").fill("Web server")
    _choose_pdf(page, pdf(cii(currency="USD")))
    expect(page.get_by_label("Total *")).to_have_value("100.10")

    page.get_by_label("PDF", exact=True).set_input_files([])

    expect(page.locator("#pdf-notice")).to_be_hidden()
    for label in ("Name *", "Total *", "Invoice date *", "Service period ends *"):
        expect(page.get_by_label(label)).to_have_value("")
    expect(dropdown(page, "currency")).to_contain_text("EUR")
    expect(page.locator("#deduct-value")).to_have_value("")
    expect(page.get_by_label("Description")).to_have_value("Web server")


def test_a_pdf_an_addon_reads_shows_the_words_each_field_was_read_from(add_purchase: Page) -> None:
    """The add-on's note shows before a file is chosen. The words are under their field, once where two
    fields drawn as one share them, and go as it is typed into, or as the PDF is taken away."""
    page = add_purchase
    addon = Reads(
        purchase_reading.Found(
            invoice(),
            {
                "supplier_country": "10115 Berlin, <b>Germany</b>",
                "number": "Invoice no. R-200",
                "issued_on": "Date: 1 Dec 2026",
                "total": "Total EUR 100.10",
                "currency": "Total EUR 100.10",
            },
        )
    )
    file_field = page.locator("#file-field")
    words = page.locator("form .field-note", has_text='"')
    expect(file_field.get_by_text(Reads.NOTE)).to_have_count(0)

    with mock.patch.object(addons, "installed", return_value=[addon]):
        page.reload()
        expect(file_field.get_by_text(Reads.NOTE)).to_be_visible()
        expect(page.locator("#file")).to_have_accessible_name(f"PDF {Reads.NOTE}")
        expect(words).to_have_count(0)

        _choose_pdf(page, pdf())

        expect(page.locator("#pdf-notice")).to_have_text("Filled in from the PDF. Check the details.")
        expect(page.get_by_label("Number *", exact=True)).to_have_value("R-200")
        expect(words).to_have_text(
            [
                '"10115 Berlin, <b>Germany</b>"',
                '"Invoice no. R-200"',
                '"Total EUR 100.10"',
                '"Date: 1 Dec 2026"',
            ]
        )
        expect(page.locator("#invoice_number + .field-note")).to_have_text('"Invoice no. R-200"')
        expect(page.locator("[data-dropdown-drawn]:has(#supplier_country) + .field-note")).to_be_visible()
        expect(page.locator("[data-fields-row]:has(#amount) + .field-note")).to_be_visible()

        choose(page, "supplier_country", "Germany")
        expect(words).to_have_count(4)
        page.get_by_label("Number *", exact=True).fill("R-201")
        expect(page.locator("#invoice_number + .field-note")).to_have_count(0)
        page.get_by_label("Total *").fill("100")
        expect(page.locator("[data-fields-row]:has(#amount) + .field-note")).to_be_visible()
        choose(page, "currency", "USD")
        expect(words).to_have_count(2)

        page.locator("#file").set_input_files([])

    expect(words).to_have_count(0)
    expect(page.get_by_label("Invoice date *")).to_have_value("")
    expect(page.get_by_label("Number *", exact=True)).to_have_value("R-201")


def test_another_pdf_takes_the_words_of_the_last_one_away(add_purchase: Page) -> None:
    """Also those of a currency that stays as the user typed the total beside it."""
    page = add_purchase
    polish_vat = invoice(vat_rates=frozenset({None}), currency="USD")
    addon = Reads(purchase_reading.Found(polish_vat, {"number": "No. R-200", "currency": "US dollars"}))
    words = page.locator("form .field-note", has_text='"')
    with mock.patch.object(addons, "installed", return_value=[addon]):
        page.reload()
        _choose_pdf(page, pdf())
        expect(words).to_have_text(['"No. R-200"', '"US dollars"'])
        page.get_by_label("Total *").fill("100")

        _choose_pdf(page, pdf(cii(number="R-201")))

        expect(page.get_by_label("Number *", exact=True)).to_have_value("R-201")
        expect(words).to_have_count(0)
        expect(dropdown(page, "currency")).to_contain_text("USD")


def test_what_was_typed_stays(add_purchase: Page) -> None:
    """A total typed keeps the currency beside it. The rest is filled in around what was typed."""
    page = add_purchase
    page.get_by_label("Number *", exact=True).fill("MINE-1")
    page.get_by_label("Total *").fill("55")
    page.get_by_role("group", name="Deduct VAT").get_by_role("button", name="No").click()

    _choose_pdf(page, pdf(cii(currency="USD")))

    expect(page.get_by_label("Name *")).to_have_value("Hosting GmbH")
    expect(page.get_by_label("Number *", exact=True)).to_have_value("MINE-1")
    expect(page.get_by_label("Total *")).to_have_value("55")
    expect(dropdown(page, "currency")).to_contain_text("EUR")
    expect(page.locator("#deduct-value")).to_have_value("no")


def test_another_pdf_replaces_what_the_last_one_filled_in(add_purchase: Page) -> None:
    """But not what was changed since. One that can't be read empties it, so no purchase is saved with
    one invoice's details and another's PDF."""
    page = add_purchase
    number = page.get_by_label("Number *", exact=True)
    total = page.get_by_label("Total *")
    _choose_pdf(page, pdf(cii()))
    expect(total).to_have_value("100.10")
    page.get_by_label("Description").fill("Web server")

    _choose_pdf(page, pdf(cii(number="R-201", total="200", currency="USD", supplier="Cloud Inc.", country="US")))

    expect(number).to_have_value("R-201")
    expect(total).to_have_value("200.00")
    expect(dropdown(page, "currency")).to_contain_text("USD")
    expect(page.get_by_label("Description")).to_have_value("Web server")

    _choose_pdf(page, pdf())

    expect(page.locator("#pdf-notice")).to_have_text(purchase_reading.UNREADABLE)
    expect(number).to_have_value("")
    expect(total).to_have_value("")
    expect(page.get_by_label("Description")).to_have_value("Web server")
    expect(page.locator("#deduct-value")).to_have_value("")
    expect(page.get_by_role("group", name="Deduct VAT").locator("[aria-current=true]")).to_have_count(0)


def test_another_pdf_after_a_refused_save_replaces_what_the_last_one_filled_in(add_purchase: Page) -> None:
    """The form drawn again still knows what the PDF filled in and what was typed. One that can't be
    read then leaves nothing of the first invoice's."""
    page = add_purchase
    number = page.get_by_label("Number *", exact=True)
    _choose_pdf(page, pdf(cii(currency="USD")))
    expect(number).to_have_value("R-200")
    page.get_by_label("Description").fill("Web server")
    page.get_by_label("Invoice date *").fill("")
    page.get_by_role("button", name="Add purchase").click()
    expect(page.locator("#file-field .field-error")).to_have_text("Choose the PDF again.")
    expect(number).to_have_value("R-200")

    _choose_pdf(page, pdf(cii(number="R-201", total="200", currency="PLN", ends="", lines=())))

    expect(number).to_have_value("R-201")
    expect(page.get_by_label("Total *")).to_have_value("200.00")
    expect(dropdown(page, "currency")).to_contain_text("PLN")
    expect(page.get_by_label("Service period ends *")).to_have_value("")
    expect(page.get_by_label("Description")).to_have_value("Web server")

    page.get_by_label("Invoice date *").fill("")
    page.get_by_role("button", name="Add purchase").click()
    expect(page.locator("#file-field .field-error")).to_have_text("Choose the PDF again.")
    _choose_pdf(page, pdf())

    expect(page.locator("#pdf-notice")).to_have_text(purchase_reading.UNREADABLE)
    expect(number).to_have_value("")
    expect(page.get_by_label("Name *")).to_have_value("")
    expect(page.get_by_label("Total *")).to_have_value("")
    expect(dropdown(page, "currency")).to_contain_text("EUR")


def test_a_pdfs_currency_goes_with_its_total(add_purchase: Page) -> None:
    """A PDF whose total is left to the user still gives its currency, which goes back as another PDF is
    chosen, unless a total was typed beside it."""
    page = add_purchase
    total = page.get_by_label("Total *")
    with_polish_vat = pdf(cii(taxes=vat("23", "23.02"), tax_total="23.02", total="123.12", currency="USD"))
    _choose_pdf(page, with_polish_vat)
    expect(dropdown(page, "currency")).to_contain_text("USD")
    expect(total).to_have_value("")

    _choose_pdf(page, pdf())
    expect(page.locator("#pdf-notice")).to_have_text(purchase_reading.UNREADABLE)
    expect(dropdown(page, "currency")).to_contain_text("EUR")

    _choose_pdf(page, with_polish_vat)
    expect(dropdown(page, "currency")).to_contain_text("USD")
    total.fill("100.10")
    _choose_pdf(page, pdf(cii(number="R-201", currency="PLN")))

    expect(page.get_by_label("Number *", exact=True)).to_have_value("R-201")
    expect(total).to_have_value("100.10")
    expect(dropdown(page, "currency")).to_contain_text("USD")


def test_a_currency_chosen_stays(add_purchase: Page) -> None:
    """A total in another currency is then left out, and one in the same is filled in. EUR, chosen again
    after a PDF's, is as much a choice as any."""
    page = add_purchase
    number = page.get_by_label("Number *", exact=True)
    total = page.get_by_label("Total *")
    choose(page, "currency", "PLN")

    _choose_pdf(page, pdf(cii(currency="USD")))
    expect(number).to_have_value("R-200")
    expect(total).to_have_value("")
    expect(dropdown(page, "currency")).to_contain_text("PLN")

    _choose_pdf(page, pdf(cii(number="R-201", currency="PLN")))
    expect(number).to_have_value("R-201")
    expect(total).to_have_value("100.10")

    choose(page, "currency", "EUR")
    _choose_pdf(page, pdf(cii(number="R-202", currency="USD")))
    expect(number).to_have_value("R-202")
    expect(total).to_have_value("")
    expect(dropdown(page, "currency")).to_contain_text("EUR")


def test_the_currency_follows_the_country_until_one_is_chosen(add_purchase: Page) -> None:
    """PLN from a supplier in Poland and EUR from any other, also after a refused save, but not one the
    user chose."""
    page = add_purchase
    currency = page.locator("#currency")
    expect(currency).to_have_value("EUR")

    choose(page, "supplier_country", "Poland")
    expect(currency).to_have_value("PLN")
    expect(page.get_by_label("VAT in PLN *")).to_be_hidden()

    page.get_by_role("button", name="Add purchase", exact=True).click()
    expect(page.locator("[data-error-summary]")).to_be_visible()
    expect(currency).to_have_value("PLN")
    choose(page, "supplier_country", "Germany")
    expect(currency).to_have_value("EUR")

    choose(page, "currency", "USD")
    choose(page, "supplier_country", "Poland")
    expect(currency).to_have_value("USD")


def test_a_pdfs_currency_stays_when_the_country_changes(add_purchase: Page) -> None:
    page = add_purchase
    _choose_pdf(page, pdf(cii()))
    expect(page.locator("#pdf-notice")).to_contain_text("Filled in from the PDF")
    read = page.locator("#currency").input_value()

    choose(page, "supplier_country", "Poland")

    expect(page.locator("#currency")).to_have_value(read)


def test_the_payment_date_is_asked_before_deduct_vat_is_answered(add_purchase: Page) -> None:
    """Where the period ends in a later month, as the list of imported ones sends the user to enter it."""
    page = add_purchase
    choose(page, "supplier_country", "Poland")
    page.get_by_label("Invoice date *").fill("2026-03-02")
    page.get_by_label("Service period ends *").fill("2026-03-31")
    expect(page.get_by_label("Paid on")).to_be_hidden()

    page.get_by_label("Service period ends *").fill("2026-04-30")
    expect(page.get_by_label("Paid on")).to_be_visible()
    page.locator("#deduct").get_by_role("button", name="No", exact=True).click()
    expect(page.get_by_label("Paid on")).to_be_hidden()


def test_what_to_know_of_the_invoice_is_listed(add_purchase: Page) -> None:
    """A line each, under the one saying the form was filled in."""
    page = add_purchase

    _choose_pdf(page, pdf(cii(taxes=vat("23", "23.02"), total="123.12", buyer_vat_number="")))

    expect(page.locator("#pdf-notice p")).to_have_text(
        [
            "Filled in from the PDF. Check the details.",
            purchase_reading.ASK_FOR[True, False],
            purchase_reading.WITHOUT_POLISH_VAT,
        ]
    )
    expect(page.get_by_label("Total *")).to_have_value("")


def test_a_pdf_the_server_refuses_or_never_gets(add_purchase: Page, page_errors: PageErrors) -> None:
    """A file that is no PDF is said under the field, and a lost connection in the notice. Another file
    chosen takes either away."""
    page = add_purchase
    field = page.locator("#file-field")
    notice = page.locator("#pdf-notice")

    _choose_pdf(page, b"PK an archive")
    expect(field.locator(".field-error")).to_have_text("Choose a PDF file.")
    expect(notice).to_be_hidden()

    page.route("**/purchases/read/", lambda route: route.abort())
    page_errors.expect_failure("/purchases/read/")
    _choose_pdf(page, pdf(cii()))
    expect(notice).to_have_text("Not read. Choose the PDF again, or enter the details below.")
    expect(field.locator(".field-error")).to_have_count(0)

    page.unroute("**/purchases/read/")
    _choose_pdf(page, pdf(cii()))
    expect(notice).to_have_text("Filled in from the PDF. Check the details.")


def test_an_answer_for_a_pdf_no_longer_chosen_is_dropped(
    add_purchase: Page, hold: Callable[[str], HeldRequests]
) -> None:
    """The first file's answer comes after the second's."""
    page = add_purchase
    held = hold("/purchases/read/")
    number = page.get_by_label("Number *", exact=True)

    _choose_pdf(page, pdf(cii(number="FIRST")))
    first = held.next()
    _choose_pdf(page, pdf(cii(number="SECOND")))
    held.release()
    expect(number).to_have_value("SECOND")

    with page.expect_response("**/purchases/read/"):
        first.continue_()
    expect(number).to_have_value("SECOND")


def test_unusual_amounts_are_confirmed_until_one_changes(add_purchase: Page) -> None:
    """The tick comes with the form refused, and is of the amounts it was put to."""
    page = add_purchase
    choose(page, "supplier_country", "Poland")
    for name, value in {
        "supplier_name": "Sklep Sp. z o.o.",
        "supplier_vat_number": "1234563218",
        "invoice_number": "KOR/1",
        "amount": "-73",
        "net": "-100",
        "vat_charged": "-23",
        "invoice_date": "2026-11-20",
        "service_end": "2026-11-20",
    }.items():
        page.locator(f"#{name}").fill(value)
    page.get_by_role("group", name="Deduct VAT").get_by_role("button", name="Yes").click()
    tick = page.get_by_label("The amounts are as on the invoice")
    expect(tick).to_have_count(0)

    page.get_by_role("button", name="Add purchase").click()
    expect(tick).to_be_visible()
    tick.check()
    page.locator("#amount").fill("-70")
    page.locator("#amount").blur()
    expect(tick).not_to_be_checked()

    tick.check()
    page.get_by_role("button", name="Add purchase").click()
    expect(page.get_by_role("link", name="KOR/1")).to_be_visible()


def test_a_supplier_in_poland_is_asked_for_more(add_purchase: Page) -> None:
    """What only its invoice has is shown for Poland alone. The month follows the dates, and where its
    JPK_V7M is filed the first one after it is chosen."""
    page = add_purchase
    VatReturn.objects.create(
        seller=Seller.objects.get(),
        year=2026,
        month=11,
        state=VatReturn.State.FILED,
        filed_on=datetime.date(2026, 12, 10),
        to_pay=0,
        carried_in=0,
        carried_over=0,
    )
    page.reload()
    net, month, paid_on = (page.locator(f"#{name}") for name in ("net", "deducted_in", "paid_on"))
    vat_in_pln = page.locator("#vat_charged_pln")

    choose(page, "supplier_country", "Germany")
    expect(net).to_be_hidden()
    expect(paid_on).to_be_visible()
    choose(page, "supplier_country", "Poland")
    expect(net).to_be_visible()
    expect(vat_in_pln).to_be_hidden()
    choose(page, "currency", "EUR")
    expect(vat_in_pln).to_be_visible()
    choose(page, "currency", "PLN")
    expect(vat_in_pln).to_be_hidden()

    def enter(name: str, value: str) -> None:
        page.locator(f"#{name}").fill(value)
        page.locator(f"#{name}").blur()

    for name, value in {
        "supplier_name": "Sklep Sp. z o.o.",
        "supplier_vat_number": "1234563218",
        "invoice_number": "FV/1",
        "amount": "123",
        "net": "100",
        "vat_charged": "23",
        "invoice_date": "2026-11-20",
        "service_end": "2026-11-20",
    }.items():
        enter(name, value)
    expect(paid_on).to_be_hidden()
    page.get_by_role("group", name="Deduct VAT").get_by_role("button", name="Yes").click()
    expect(month).to_have_value("2026-12")

    enter("service_end", "2027-11-19")
    expect(paid_on).to_be_visible()
    expect(month).to_have_value("")
    enter("service_end", "2026-11-20")
    page.get_by_label("Fixed asset in your wykaz").check()
    page.get_by_role("button", name="Add purchase").click()
    expect(page.get_by_role("link", name="FV/1")).to_be_visible()

    purchase = Purchase.objects.get(supplier_country="PL")
    assert (purchase.deducted_in, purchase.fixed_asset) == (datetime.date(2026, 12, 1), True)


def test_a_new_vat_or_currency_asks_for_the_vat_in_pln_again(add_purchase: Page) -> None:
    """What was entered is of the VAT and the currency before. Any other change leaves it."""
    page = add_purchase
    stored = Purchase.objects.create(
        seller=Seller.objects.get(),
        supplier_name="Sklep Sp. z o.o.",
        supplier_country="PL",
        supplier_vat_number="1234563218",
        invoice_number="FV/1",
        invoice_date=datetime.date(2026, 11, 20),
        service_end=datetime.date(2026, 11, 20),
        amount="123.00",
        net="100.00",
        vat_charged="23.00",
        vat_charged_pln="98.90",
        currency="EUR",
        deduct=True,
    )
    address = reverse("purchase_edit", kwargs={"pk": stored.pk})
    in_pln = page.locator("#vat_charged_pln")

    page.goto(address)
    page.locator("#description").fill("Phone")
    page.locator("#description").blur()
    expect(in_pln).to_have_value("98.90")
    choose(page, "currency", "USD")
    expect(in_pln).to_have_value("")

    page.goto(address)
    expect(in_pln).to_have_value("98.90")
    page.locator("#vat_charged").fill("22")
    page.locator("#vat_charged").blur()
    expect(in_pln).to_have_value("")


def test_purchases_are_imported_from_ksef_and_answered(add_purchase: Page, user: User, data_key: bytes) -> None:
    """Each imported purchase is answered in the list, by pressing. One whose period ends later can be
    paid already: its form then asks for the day, which moves its month."""
    page = add_purchase
    seller = Seller.objects.get()
    seal_token(seller, "test-token", data_key)
    day = datetime.date(2026, 11, 20)
    phone = supplier_invoice(
        "FV/1", {"P_13_1": "100.00", "P_14_1": "23.00", "P_15": "123.00"}, issued=day, buyer_nip=seller.nip
    )
    yearly = supplier_invoice(
        "FV/2",
        {"P_13_1": "100.00", "P_14_1": "23.00", "P_14_1W": "97.75", "P_15": "123.00"},
        issued=day,
        buyer_nip=seller.nip,
        currency="EUR",
        dated="<OkresFa><P_6_Od>2026-12-01</P_6_Od><P_6_Do>2027-11-30</P_6_Do></OkresFa>",
        lines=["<P_7>Hosting</P_7><KursWaluty>4.25</KursWaluty>"],
    )

    page.goto(reverse("purchase_list", kwargs={"pk": seller.pk, "year": 2026}))
    with talking_to() as ksef:
        for xml in (phone, yearly):
            taken(ksef, user.pk, xml, day)
        page.get_by_role("button", name="Import from KSeF").click()
        expect(page.get_by_text("Added 2 purchases.")).to_be_visible()

    page.get_by_role("group", name="Deduct VAT on FV/1").get_by_role("button", name="Half for a car").click()
    page.get_by_role("button", name="Save", exact=True).click()
    expect(page.get_by_role("group", name="Deduct VAT on FV/1")).to_have_count(0)
    expect(page.get_by_text("Deducted in November 2027.")).to_be_visible()

    page.get_by_role("link", name="enter the payment date").click()
    paid_on, month = page.get_by_label("Paid on"), page.locator("#deducted_in")
    expect(paid_on).to_be_visible()
    page.get_by_role("group", name="Deduct VAT").get_by_role("button", name="Yes").click()
    expect(month.locator("option:checked")).to_have_text("November 2027")
    paid_on.fill("2026-12-10")
    paid_on.blur()
    expect(month.locator("option:checked")).to_have_text("December 2026")
    page.get_by_role("button", name="Save", exact=True).click()
    expect(page.get_by_text("Deduct VAT?")).to_have_count(0)

    first, second = Purchase.objects.filter(from_ksef=True).order_by("invoice_number")
    assert (first.deduct, first.car) == (True, True)
    assert (second.deduct, second.car, second.vat_month) == (True, False, datetime.date(2026, 12, 1))
    assert (second.currency, second.vat_charged) == ("EUR", 23)
    assert str(second.vat_charged_pln) == "97.75"


def test_a_correction_offers_the_month_of_an_invoice_deducted_much_later(add_purchase: Page) -> None:
    page = add_purchase
    seller = Seller.objects.get()
    bought, correction = (
        Purchase.objects.create(
            seller=seller,
            supplier_name="Sklep Sp. z o.o.",
            supplier_country="PL",
            supplier_vat_number="1234563218",
            invoice_number=number,
            invoice_date=datetime.date(2026, 11, 20),
            service_end=datetime.date(2027, 11, 30),
            ksef_number=f"1234563218-20261120-0{position}00A0C0FFEE-12",
            from_ksef=True,
            amount=sign * 123,
            net=sign * 100,
            vat_charged=sign * 23,
            vat_charged_pln=sign * 23,
            currency="PLN",
        )
        for position, (number, sign) in enumerate((("FV/1", 1), ("KOR/1", -1)), 1)
    )
    Purchase.objects.filter(pk=correction.pk).update(corrects=bought)
    purchases.answer(bought, deduct=True)

    page.goto(reverse("purchase_edit", kwargs={"pk": correction.pk}))

    month = page.locator("#deducted_in")
    expect(month.locator("option")).to_have_text(
        ["November 2026", "December 2026", "January 2027", "February 2027", "November 2027"]
    )
    expect(month).to_have_value("2027-11")
    page.get_by_role("button", name="Save", exact=True).click()
    page.wait_for_url("**/2027/purchases/")
    correction.refresh_from_db()
    assert correction.vat_month == datetime.date(2027, 11, 1)


@pytest.fixture
def lease(add_purchase: Page) -> Purchase:  # noqa: ARG001
    """One imported from KSeF on 20 November 2026, whose period ends in March 2027."""
    return Purchase.objects.create(
        seller=Seller.objects.get(),
        supplier_name="Leasing Sp. z o.o.",
        supplier_country="PL",
        supplier_vat_number="1234563218",
        invoice_number="FV/1",
        invoice_date=datetime.date(2026, 11, 20),
        service_end=datetime.date(2027, 3, 31),
        stated_service_end=datetime.date(2027, 3, 31),
        ksef_number="1234563218-20261120-0100A0C0FFEE-12",
        from_ksef=True,
        amount=123,
        net=100,
        vat_charged=23,
        vat_charged_pln=23,
        currency="PLN",
    )


def test_an_imported_lease_is_deducted_from_the_month_it_was_received_in(add_purchase: Page, lease: Purchase) -> None:
    """Its period ends later, so its form says which date to enter, which brings the months forward. The
    date the invoice states can be put back."""
    page = add_purchase

    page.goto(reverse("purchase_edit", kwargs={"pk": lease.pk}))

    note = page.get_by_text("For phone, energy, rent, leasing or similar, enter the invoice date.")
    end, month = page.get_by_label("Service period ends"), page.locator("#deducted_in")
    put_back = page.get_by_role("button", name="Use 31 March 2027, as on the invoice")
    expect(note).to_be_visible()
    expect(put_back).to_be_hidden()
    page.get_by_role("group", name="Deduct VAT").get_by_role("button", name="Yes").click()
    expect(month.locator("option:checked")).to_have_text("March 2027")
    end.fill("2026-11-20")
    end.blur()
    expect(note).to_be_hidden()
    expect(month.locator("option")).to_have_text(["November 2026", "December 2026", "January 2027", "February 2027"])
    page.get_by_role("button", name="Save", exact=True).click()
    page.wait_for_url("**/2026/purchases/")

    lease.refresh_from_db()
    assert (lease.service_end, lease.vat_month) == (datetime.date(2026, 11, 20), datetime.date(2026, 11, 1))

    page.goto(reverse("purchase_edit", kwargs={"pk": lease.pk}))
    expect(note).to_be_hidden()
    put_back.click()
    expect(end).to_have_value("2027-03-31")
    expect(end).to_be_focused()
    expect(put_back).to_be_hidden()
    expect(note).to_be_visible()
    expect(month.locator("option:checked")).to_have_text("March 2027")


def test_the_month_in_the_list_follows_the_tick(add_purchase: Page, lease: Purchase) -> None:
    page = add_purchase
    page.goto(reverse("purchase_list", kwargs={"pk": lease.seller.pk, "year": 2026}))
    later = page.get_by_text("Deducted in March 2027.")
    sooner = page.get_by_text("Deducted in November 2026.")
    tick = page.get_by_label("Phone, energy, rent, leasing or similar (deduct in November 2026)")
    expect(later).to_be_visible()
    expect(sooner).to_be_hidden()

    tick.check()
    expect(sooner).to_be_visible()
    expect(later).to_be_hidden()
    tick.uncheck()
    expect(later).to_be_visible()


def test_half_for_a_car_asks_for_what_yes_does(add_purchase: Page) -> None:
    page = add_purchase
    choose(page, "supplier_country", "Poland")
    for name in ("invoice_date", "service_end"):
        page.locator(f"#{name}").fill("2026-11-20")
    month, fixed_asset = page.locator("#deducted_in"), page.get_by_label("Fixed asset in your wykaz")
    deduct = page.get_by_role("group", name="Deduct VAT")
    expect(fixed_asset).to_be_hidden()

    deduct.get_by_role("button", name="Half for a car").click()
    expect(month.locator("option:checked")).to_have_text("November 2026")
    expect(fixed_asset).to_be_visible()
    deduct.get_by_role("button", name="No", exact=True).click()
    expect(fixed_asset).to_be_hidden()


def test_the_amounts_are_reached_in_the_order_of_an_invoice(add_purchase: Page) -> None:
    """By keyboard, passing the hints and terms in their labels."""
    page = add_purchase
    choose(page, "supplier_country", "Poland")
    choose(page, "currency", "EUR")
    page.locator("#net").focus()

    reached = ["net"]
    for _ in range(20):
        if reached[-1] == "invoice_date":
            break
        page.keyboard.press("Tab")
        field = page.evaluate("document.activeElement.matches('input') ? document.activeElement.id : ''")
        if field:
            reached.append(field)

    assert reached == ["net", "vat_charged", "amount", "vat_charged_pln", "invoice_date"]
