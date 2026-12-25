import datetime
import decimal
import itertools
import re
from typing import Any
from unittest import mock

from django.conf import settings
from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import resolve, reverse

from wad import nbp
from wad.calendar_utils import today_in_poland, worked_in
from wad.invoicing import record_revenue, refresh_drafts
from wad.ksef.submission import claim_for_sending, freeze, record_acceptance, record_rejection
from wad.models import RYCZALT_RATE, Buyer, Contract, Invoice, InvoiceLine, Seller
from wad.templatetags.money import money
from wad.tests.factories import issue_outside_ksef, make_contract, seal_token, store_invoice
from wad.tests.http import NBP_API, Publisher
from wad.tests.pages import refused, said

TODAY = today_in_poland()
LAST_MONTH = (TODAY.replace(day=1) - datetime.timedelta(days=1)).replace(day=1)
PERIOD = (LAST_MONTH, TODAY.replace(day=1) - datetime.timedelta(days=1))


# The month's own work, which every invoice here bills.
BILLED: dict[str, str] = {
    "description": "Software development services",
    "days": "18",
    "unit": "day",
    "rate": "800.00",
}

# A line billing something other than a day of the work, which the form takes as readily.
EXPENSE: dict[str, str] = {"description": "Travel", "days": "1", "unit": "item", "rate": "320.00"}


def _form(lines: list[dict[str, str]] | None = None, **overrides: str) -> dict[str, object]:
    """A draft's form as Save posts it, its lines given as the dicts above."""
    form: dict[str, object] = {
        "number": "202608-1",
        "issue_date": TODAY.isoformat(),
        "payment_terms": "30",
        "due_date": (TODAY + datetime.timedelta(days=30)).isoformat(),
        "currency": "CHF",
        "vat_note": "Reverse charge applies.",
        "account_holder": "Sarniecki Software",
        "iban": "PL61 1090 1014 0000 0712 1981 2874",
        "bic": "",
        "payment_reference": "",
    }
    billed = lines if lines is not None else [BILLED]
    form["description"] = [line["description"] for line in billed]
    form["quantity"] = [line["days"] for line in billed]
    form["unit"] = [line["unit"] for line in billed]
    form["price"] = [line["rate"] for line in billed]
    form.update(overrides)

    return form


class InvoiceViewTestCase(TestCase):
    def setUp(self) -> None:
        super().setUp()

        self.user = User.objects.create_user(username="owner", password="pw")
        self.seller = Seller.objects.create(
            user=self.user,
            name="Sarniecki Software",
            address="ul. Przykladowa 1, 00-001 Warszawa",
            country="PL",
            nip="5206611611",
        )
        seal_token(self.seller, "tok")
        self.buyer = Buyer.objects.create(
            user=self.user,
            name="Example AG",
            address="Bahnhofstrasse 1, 8001 Zurich",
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

    def _draft(self) -> Invoice:
        return store_invoice(self.contract, month=LAST_MONTH)

    def _domestic_draft(self) -> Invoice:
        """An invoice to a Polish buyer, which is taxed in Poland and carries no annotation.

        The contract's client country is its buyer's, and the stored invoice copies the buyer
        in and answers from its own copy afterwards.
        """
        self.buyer.country = "PL"
        self.buyer.save()

        return self._draft()

    def _private_draft(self) -> Invoice:
        """An invoice to a private person, which has no VAT treatment here."""
        self.buyer.tax_id = ""
        self.buyer.is_business = False
        self.buyer.save()

        return self._draft()

    def _save(self, lines: list[dict[str, str]] | None = None, **overrides: str):  # noqa: ANN202
        """Save the month's draft's form with these details, drawing the draft up first where there
        is none yet, as Create invoice and then Save on its form do."""
        record = Invoice.objects.filter(contract=self.contract, corrects__isnull=True).first() or self._draft()

        return self.client.post(reverse("invoice_edit", kwargs={"pk": record.pk}), _form(lines, **overrides))


class SaveTests(InvoiceViewTestCase):
    def test_saving_goes_back_to_the_invoices_page_saying_so(self) -> None:
        response = self._save()

        record = Invoice.objects.get()
        self.assertRedirects(
            response, reverse("invoice_detail", kwargs={"pk": record.pk}), fetch_redirect_response=False
        )
        assert said(response) == ["Invoice saved."]
        assert record.state == Invoice.State.DRAFT

    def test_saving_keeps_the_details_that_only_appear_on_the_document(self) -> None:
        """These never reach KSeF, but without them a stored invoice cannot be reproduced."""
        self._save()

        record = Invoice.objects.get()
        assert record.iban == "PL61109010140000071219812874"
        assert record.vat_note == "Reverse charge applies."
        assert record.due_date == TODAY + datetime.timedelta(days=30)

    def test_saving_twice_updates_one_invoice(self) -> None:
        self._save()
        self._save(currency="EUR")

        assert Invoice.objects.count() == 1
        assert Invoice.objects.get().currency == "EUR"

    def test_editing_a_saved_invoice_discards_its_frozen_bytes(self) -> None:
        """Bytes frozen from the old details would send an invoice nobody agreed to."""
        self._save()
        record = Invoice.objects.get()
        Invoice.objects.filter(pk=record.pk).update(xml=b"<stale/>", xml_sha256="a" * 64)

        self._save(currency="EUR")

        record.refresh_from_db()
        assert not record.xml

    def test_a_line_is_saved_and_printed_in_its_own_unit(self) -> None:
        self._save(lines=[BILLED, EXPENSE | {"days": "2"}])

        record = Invoice.objects.get()
        assert [line.unit for line in record.lines.all()] == ["day", "item"]
        page = self.client.get(reverse("invoice_detail", kwargs={"pk": record.pk}))
        self.assertContains(page, '<span class="money">18</span>&nbsp;days')
        self.assertContains(page, '<span class="money">2</span>&nbsp;items')

    def test_a_change_of_a_unit_alone_is_an_edit(self) -> None:
        """Saved, and the bytes frozen in the other unit discarded."""
        self._save(lines=[BILLED, EXPENSE])
        record = Invoice.objects.get()
        Invoice.objects.filter(pk=record.pk).update(xml=b"<stale/>", xml_sha256="a" * 64)

        self._save(lines=[BILLED, EXPENSE | {"unit": "month"}])

        record.refresh_from_db()
        assert not record.xml
        assert [line.unit for line in record.lines.all()] == ["day", "month"]

    def test_resaving_identical_details_keeps_the_frozen_bytes(self) -> None:
        """Rewriting them per attempt would let one invoice become two."""
        self._save()
        record = Invoice.objects.get()
        Invoice.objects.filter(pk=record.pk).update(xml=b"<frozen/>", xml_sha256="b" * 64)

        self._save()

        record.refresh_from_db()
        assert bytes(record.xml) == b"<frozen/>"  # ty: ignore[invalid-argument-type]

    def test_an_accepted_invoice_cannot_be_changed(self) -> None:
        """Accepted, it is binding, and KSeF holds the bytes this would have rewritten."""
        self._save()
        record = Invoice.objects.get()
        claim_for_sending(record)
        record_acceptance(record, ksef_number="5206611611-20260813-AABBCC-DD", upo="<UPO/>")

        response = self._save(currency="EUR")

        page = reverse("invoice_detail", kwargs={"pk": Invoice.objects.get().pk})
        assert refused(response, to=page).startswith("Not editable:")


class ListAndDetailTests(InvoiceViewTestCase):
    def test_the_list_shows_a_stored_invoice(self) -> None:
        record = self._draft()

        response = self.client.get(reverse("invoice_list", kwargs={"pk": self.contract.pk}))

        assert record.number.encode() in response.content
        assert b"Draft" in response.content

    def test_a_stored_invoice_has_a_page_of_its_own(self) -> None:
        """This is what makes a draft released after a failed send recoverable."""
        record = self._draft()

        response = self.client.get(reverse("invoice_detail", kwargs={"pk": record.pk}))

        assert response.status_code == 200
        assert b"Example AG" in response.content
        assert b'data-opens="send-dialog"' in response.content

    def test_the_document_is_rendered_by_the_server(self) -> None:
        record = self._draft()

        content = self.client.get(reverse("invoice_detail", kwargs={"pk": record.pk})).content

        assert money(decimal.Decimal("14400.00")).encode() in content
        assert b"Software development services" in content

    def test_the_document_writes_the_iban_in_groups_of_four(self) -> None:
        record = self._draft()
        record.iban = "PL61109010140000071219812874"
        record.save()

        content = self.client.get(reverse("invoice_detail", kwargs={"pk": record.pk})).content

        assert b'<span class="figures">PL61 1090 1014 0000 0712 1981 2874</span>' in content

    def test_an_accepted_invoice_shows_its_ksef_number_and_link(self) -> None:
        record = self._draft()
        freeze(record)
        claim_for_sending(record)
        record_acceptance(record, ksef_number="5206611611-20260813-AABBCC-DD", upo="<UPO/>")

        content = self.client.get(reverse("invoice_detail", kwargs={"pk": record.pk})).content

        assert b"5206611611-20260813-AABBCC-DD" in content
        assert b"/invoice/5206611611/" in content

    def test_another_user_cannot_read_an_invoice(self) -> None:
        record = self._draft()
        other = User.objects.create_user(username="other", password="pw")
        self.client.force_login(other)

        assert self.client.get(reverse("invoice_detail", kwargs={"pk": record.pk})).status_code == 404
        assert self.client.get(reverse("invoice_list", kwargs={"pk": self.contract.pk})).status_code == 404


class DeleteTests(InvoiceViewTestCase):
    def test_a_draft_can_be_discarded(self) -> None:
        record = self._draft()

        response = self.client.post(reverse("invoice_delete", kwargs={"pk": record.pk}))

        assert response.status_code == 302
        assert not Invoice.objects.exists()

    def test_an_accepted_invoice_cannot_be_discarded(self) -> None:
        """Deleting our copy would not undo what KSeF already holds."""
        record = self._draft()
        claim_for_sending(record)
        record_acceptance(record, ksef_number="5206611611-20260813-AABBCC-DD", upo="<UPO/>")

        response = self.client.post(reverse("invoice_delete", kwargs={"pk": record.pk}))

        assert refused(response, to=reverse("invoice_detail", kwargs={"pk": record.pk}))
        assert Invoice.objects.filter(pk=record.pk).exists()

    def test_a_draft_sent_after_the_check_is_kept(self) -> None:
        """Another request claims it for KSeF between the delete's check and its write."""
        record = self._draft()
        checks = itertools.count()

        def editable_then_claimed() -> bool:
            if next(checks) == 0:
                claim_for_sending(Invoice.objects.get(pk=record.pk))
                return True

            return Invoice.objects.get(pk=record.pk).state in Invoice.EDITABLE_STATES

        with mock.patch.object(
            Invoice, "is_editable", new_callable=mock.PropertyMock, side_effect=editable_then_claimed
        ):
            response = self.client.post(reverse("invoice_delete", kwargs={"pk": record.pk}))

        assert refused(response, to=reverse("invoice_detail", kwargs={"pk": record.pk}))
        assert Invoice.objects.get(pk=record.pk).state == Invoice.State.SENDING


class ReverseChargeAnnotationTests(InvoiceViewTestCase):
    def test_a_draft_already_carries_the_annotation(self) -> None:
        """Art. 106e ust. 1 pkt 18 requires the words on the invoice, not on the receipt,
        so they must not wait for KSeF to accept anything.
        """
        record = self._draft()

        content = self.client.get(reverse("invoice_detail", kwargs={"pk": record.pk})).content.decode()
        annotation = content.split("VAT reverse charge")[0].rsplit("<div", 1)[-1]

        assert "VAT reverse charge" in content
        assert "display:none" not in annotation

    def test_a_domestic_contract_carries_no_annotation(self) -> None:
        """The buyer only settles the tax when the sale is taxed in their country."""
        record = self._domestic_draft()

        content = self.client.get(reverse("invoice_detail", kwargs={"pk": record.pk})).content.decode()

        assert "VAT reverse charge" not in content

    def test_a_private_person_is_left_no_tax_to_settle(self) -> None:
        assert "VAT reverse charge" not in self._detail(self._private_draft())

    def test_an_invoice_issued_before_the_buyer_was_asked_about_keeps_it(self) -> None:
        self.buyer.tax_id = ""
        self.buyer.save()
        record = self._draft()
        issue_outside_ksef(record)
        self.buyer.is_business = False
        self.buyer.save()
        refresh_drafts(self.buyer)

        assert "VAT reverse charge" in self._detail(record)

    def _detail(self, record: Invoice) -> str:
        return self.client.get(reverse("invoice_detail", kwargs={"pk": record.pk})).content.decode()


class VatPresentationTests(InvoiceViewTestCase):
    def _vat_cell(self, record: Invoice) -> str:
        content = self.client.get(reverse("invoice_detail", kwargs={"pk": record.pk})).content.decode()

        return content.split(">VAT</td>")[1].split("</td>")[0]

    def test_an_out_of_scope_sale_shows_no_amount_rather_than_a_zero(self) -> None:
        """A zero reads as a 0% rate, which is a different treatment from out of scope."""
        vat_cell = self._vat_cell(self._draft())

        assert vat_cell.endswith("N/A")
        assert "0.00" not in vat_cell

    def test_a_private_person_s_invoice_still_shows_an_amount(self) -> None:
        assert "0.00" in self._vat_cell(self._private_draft())

    def test_an_exempt_sale_says_so(self) -> None:
        assert self._vat_cell(self._domestic_draft()).endswith("Exempt")


class TemplateCommentTests(InvoiceViewTestCase):
    def test_no_template_comment_leaks_onto_the_document(self) -> None:
        """Django's {# #} is single-line only, so a wrapped comment prints as body text."""
        record = self._draft()

        for name in ("invoice_detail", "invoice_edit"):
            url = reverse(name, kwargs={"pk": record.pk})
            content = self.client.get(url).content

            assert b"{#" not in content
            assert b"{% comment" not in content


class RemoveLineTests(InvoiceViewTestCase):
    def test_the_bin_says_what_it_does_to_a_screen_reader_and_on_hover(self) -> None:
        record = self._draft()

        page = self.client.get(reverse("invoice_edit", kwargs={"pk": record.pk})).content.decode()
        bin_ = re.search(r"<button[^>]*data-removes-line[^>]*>", page)

        assert bin_ is not None
        assert 'aria-label="Remove line"' in bin_.group()
        assert 'data-tip="Remove line"' in bin_.group()


class NotesBlockTests(InvoiceViewTestCase):
    NOTES = 'class="bg-bg border-l-[3px] border-[#333]'

    def test_the_notes_block_is_shown_for_its_own_sake(self) -> None:
        """It carries a required statement, so it cannot depend on the seller adding a note."""
        record = self._draft()

        content = self.client.get(reverse("invoice_detail", kwargs={"pk": record.pk})).content.decode()

        assert self.NOTES in content
        assert "odwrotne obci" in content

    def test_the_notes_block_is_left_out_when_there_is_nothing_to_say(self) -> None:
        record = self._private_draft()

        content = self.client.get(reverse("invoice_detail", kwargs={"pk": record.pk})).content.decode()

        assert self.NOTES not in content

    def test_a_sellers_own_note_sits_alongside_the_statement(self) -> None:
        record = self._draft()
        Invoice.objects.filter(pk=record.pk).update(vat_note="Services under framework agreement 2026/04.")

        content = self.client.get(reverse("invoice_detail", kwargs={"pk": record.pk})).content.decode()

        assert "odwrotne obci" in content
        assert "framework agreement 2026/04" in content


class ReverseChargeNoteTests(InvoiceViewTestCase):
    def test_the_note_starts_empty(self) -> None:
        """The annotation says what is required; a legal basis is the seller's to add or not."""
        month = {"year": LAST_MONTH.year, "month": LAST_MONTH.month}
        response = self.client.post(reverse("invoice_create", kwargs={"pk": self.contract.pk, **month}))

        assert response.status_code == 302
        assert Invoice.objects.get().vat_note == ""

    def test_the_annotation_stands_on_its_own(self) -> None:
        """It is what art. 106e ust. 1 pkt 18 requires, so it does not depend on the note."""
        record = self._draft()

        content = self.client.get(reverse("invoice_detail", kwargs={"pk": record.pk})).content.decode()

        assert "odwrotne obci" in content
        assert "VAT reverse charge" in content

    def test_a_note_the_seller_wrote_is_still_printed(self) -> None:
        self._save(vat_note="Place of supply outside Poland.")
        record = Invoice.objects.get()

        content = self.client.get(reverse("invoice_detail", kwargs={"pk": record.pk})).content.decode()

        assert "Place of supply outside Poland." in content


class PartyDisplayTests(InvoiceViewTestCase):
    """The parties are shown, not asked for: they belong to the contract and the buyer."""

    PARTY_FIELDS = ("from_name", "from_address", "from_tax_ids", "to_name", "to_address", "to_tax_ids", "buyer")

    def setUp(self) -> None:
        super().setUp()
        self.record = self._draft()

    def _form(self) -> str:
        return self.client.get(reverse("invoice_edit", kwargs={"pk": self.record.pk})).content.decode()

    def _page(self) -> str:
        return self.client.get(reverse("invoice_detail", kwargs={"pk": self.record.pk})).content.decode()

    def test_no_party_field_is_offered(self) -> None:
        body = self._form()

        for name in (*self.PARTY_FIELDS, "to_ksef_tax_id"):
            assert f'name="{name}"' not in body, name

    def test_the_contracts_parties_are_shown_on_the_invoices_page(self) -> None:
        page = self._page()

        for shown in (self.seller.name, self.seller.address, self.buyer.name, self.buyer.address):
            assert shown in page

    def test_fields_that_are_not_a_party_stay_editable(self) -> None:
        body = self._form()

        for name in ("number", "currency", "iban", "vat_note"):
            start = body.index(f'name="{name}"')
            assert "readonly" not in body[start : body.index(">", start)], name

    def test_the_browser_keeps_nothing(self) -> None:
        script = (settings.BASE_DIR / "static" / "js" / "invoice-form.js").read_text()

        assert "localStorage" not in script


class PartyCountryTests(InvoiceViewTestCase):
    """The country closes each party's address on the face of the document.

    It is stored apart from the address as a code, and it is the part of the address the
    invoice actually asserts: it decides whether the sale is reverse-charged and it is what
    goes to KSeF as structured data.
    """

    def _document(self, page: str) -> str:
        """The face of the document, which is where a country is printed. Scoped to it because
        the pages around it name countries of their own - what KSeF is, for one."""
        return page.split('class="invoice-page', 1)[1]

    def _stored(self) -> str:
        record = self._draft()
        page = self.client.get(reverse("invoice_detail", kwargs={"pk": record.pk})).content.decode()

        return self._document(page)

    def test_a_stored_invoice_prints_both_countries(self) -> None:
        content = self._stored()

        assert "Poland" in content
        assert "Switzerland" in content

    def test_an_issued_invoice_keeps_the_country_it_was_drawn_up_against(self) -> None:
        """Moving the buyer afterwards must not redraw a document that has been issued."""
        record = self._draft()
        self.buyer.country = "DE"
        self.buyer.save()

        content = self._document(self.client.get(reverse("invoice_detail", kwargs={"pk": record.pk})).content.decode())

        assert "Switzerland" in content
        assert "Germany" not in content

    def test_a_country_nobody_named_prints_nothing(self) -> None:
        """An invoice may name no seller at all, and an empty line is not an address."""
        record = self._draft()
        Invoice.objects.filter(pk=record.pk).update(seller_country="", buyer_country="")

        content = self._document(self.client.get(reverse("invoice_detail", kwargs={"pk": record.pk})).content.decode())

        assert "Poland" not in content
        assert "Switzerland" not in content


class PrefillFromLastInvoiceTests(InvoiceViewTestCase):
    """What a month's new draft says before anybody edits it: read back from the last invoice."""

    def _created(self, contract: Contract | None = None) -> Invoice:
        """Last month's draft, as Create invoice draws it up.

        The one `_save` stored is issued first: Create invoice opens a month's draft again rather
        than drawing up a second one beside it.
        """
        contract = contract or self.contract
        Invoice.objects.filter(contract=contract, state=Invoice.State.DRAFT).update(state=Invoice.State.ISSUED)
        response = self.client.post(
            reverse("invoice_create", kwargs={"pk": contract.pk, "year": LAST_MONTH.year, "month": LAST_MONTH.month})
        )

        return Invoice.objects.get(pk=resolve(response["Location"]).kwargs["pk"])

    def _lines(self, record: Invoice) -> list[tuple[str, decimal.Decimal, decimal.Decimal]]:
        return [(line.description, line.quantity, line.unit_net_price) for line in record.lines.all()]

    def _units(self, record: Invoice) -> list[str]:
        return [line.unit for line in record.lines.all()]

    def _state_terms(self, *, rate: str, currency: str) -> None:
        """Say what the contract bills a day at, as its form would."""
        self.contract.rate = decimal.Decimal(rate) if rate else None
        self.contract.currency = currency
        self.contract.save()

    def _month_line(
        self, price: str, description: str = BILLED["description"]
    ) -> tuple[str, decimal.Decimal, decimal.Decimal]:
        """The month's own line: last month's description, the days the calendar counts, at a price."""
        worked = decimal.Decimal(str(worked_in(self.contract, LAST_MONTH.year, LAST_MONTH.month)))

        return (description, worked, decimal.Decimal(price))

    def test_a_first_invoice_has_nothing_to_carry_over(self) -> None:
        """Its payment details are its form's to fill in, and it cannot be issued until they are."""
        self._state_terms(rate="", currency="")

        record = self._created()

        assert (record.currency, record.iban, record.account_holder, record.vat_note) == ("EUR", "", "", "")
        assert self._lines(record) == [self._month_line("0", "")]
        assert record.due_date == TODAY + datetime.timedelta(days=30)
        page = self.client.get(reverse("invoice_detail", kwargs={"pk": record.pk})).content.decode()
        assert "The invoice has no account holder or IBAN." in page
        assert "Line 1 has no description or price." in page
        assert f'href="{reverse("invoice_edit", kwargs={"pk": record.pk})}" class="btn btn-primary' in page

    def test_the_reusable_details_carry_over(self) -> None:
        self._save()

        record = self._created()

        assert record.currency == "CHF"
        assert record.iban == "PL61109010140000071219812874"
        assert record.vat_note == "Reverse charge applies."
        assert record.account_holder == "Sarniecki Software"

    def test_the_lines_carry_over_with_their_rates(self) -> None:
        """The first is the month's own, counting its days."""
        self._save()

        assert self._lines(self._created()) == [self._month_line("800.00")]

    def test_payment_terms_are_recovered_from_the_dates(self) -> None:
        """They are not stored, but the gap between issue and due says what they were."""
        self._save(due_date=(TODAY + datetime.timedelta(days=14)).isoformat())

        record = self._created()

        assert (record.issue_date, record.due_date) == (TODAY, TODAY + datetime.timedelta(days=14))

    def test_the_next_number_comes_from_the_numbers_already_taken(self) -> None:
        """The series belongs to the invoiced month, which only the server can count."""
        series = f"{LAST_MONTH.year}{LAST_MONTH.month:02d}"
        self._save(number=f"{series}-1")

        assert self._created().number == f"{series}-2"

    def test_the_contracts_rate_seeds_a_first_invoice(self) -> None:
        """With nothing billed yet, what the contract states is the whole of it."""
        self._state_terms(rate="900.00", currency="EUR")

        record = self._created()

        assert record.currency == "EUR"
        assert self._lines(record) == [self._month_line("900.00", "")]

    def test_the_contracts_rate_outranks_the_last_invoice(self) -> None:
        """A rate moved on the contract is what the next month is billed at."""
        self._save()
        self._state_terms(rate="900.00", currency="CHF")

        record = self._created()

        assert record.currency == "CHF"
        assert self._lines(record) == [self._month_line("900.00")]

    def test_only_the_month_s_own_line_takes_the_contracts_rate(self) -> None:
        """A line billing something other than days keeps the price it was billed at.

        The form takes any number of lines at prices of their own, and the day rate stamped
        onto an expense would read as an ordinary carry-over while overcharging it.
        """
        self._save(lines=[BILLED, EXPENSE])
        self._state_terms(rate="900.00", currency="CHF")

        assert self._lines(self._created()) == [
            self._month_line("900.00"),
            ("Travel", decimal.Decimal(1), decimal.Decimal("320.00")),
        ]

    def test_each_line_keeps_its_unit(self) -> None:
        self._save(lines=[BILLED, EXPENSE, EXPENSE | {"unit": "hour"}])

        assert self._units(self._created()) == ["day", "item", "hour"]

    def test_the_months_own_line_is_in_the_contracts_unit(self) -> None:
        """Whatever last month's first line was in. Its price was not a day's then, so without a rate
        on the contract it does not stand."""
        self._save(lines=[EXPENSE])
        self._state_terms(rate="", currency="")

        record = self._created()

        assert self._units(record) == ["day"]
        assert self._lines(record) == [self._month_line("0", "Travel")]

    def test_a_currency_change_leaves_last_months_figures_behind(self) -> None:
        """Prices agreed in one currency do not mean the same thing restated in another."""
        self._save()
        self._state_terms(rate="", currency="EUR")

        record = self._created()

        assert record.currency == "EUR"
        assert self._lines(record) == [self._month_line("0")]

    def test_a_currency_change_still_states_the_contracts_own_rate(self) -> None:
        """The rate is agreed in the contract's currency, so it survives the change."""
        self._save(lines=[BILLED, EXPENSE])
        self._state_terms(rate="900.00", currency="EUR")

        assert self._lines(self._created()) == [
            self._month_line("900.00"),
            ("Travel", decimal.Decimal(1), decimal.Decimal(0)),
        ]

    def test_a_contract_stating_no_rate_leaves_the_last_invoice_standing(self) -> None:
        self._save()
        self._state_terms(rate="", currency="")

        record = self._created()

        assert record.currency == "CHF"
        assert self._lines(record) == [self._month_line("800.00")]

    def test_another_contracts_invoices_do_not_carry_over(self) -> None:
        other = make_contract(
            self.user,
            name="Other",
            seller_country="PL",
            buyer_country="CH",
            max_working_days=220,
            start_date=datetime.date(2020, 1, 1),
            end_date=datetime.date(2030, 12, 31),
        )
        self._save()

        record = self._created(other)

        assert (record.iban, record.account_holder) == ("", "")


class EditableStateTests(InvoiceViewTestCase):
    """What may still be rewritten, and what KSeF has taken out of the owner's hands."""

    def test_a_draft_can_be_rewritten(self) -> None:
        self._save()

        assert self._save(currency="EUR").status_code == 302
        assert Invoice.objects.get().currency == "EUR"

    def test_an_invoice_in_flight_cannot(self) -> None:
        """Its bytes are already with KSeF, so the record must match what was sent."""
        self._save()
        claim_for_sending(Invoice.objects.get())

        response = self._save(currency="EUR")

        page = reverse("invoice_detail", kwargs={"pk": Invoice.objects.get().pk})
        assert refused(response, to=page).startswith("Not editable:")

    def test_an_accepted_invoice_cannot(self) -> None:
        """It is binding; putting it right takes a correction invoice, not an edit."""
        self._save()
        record = Invoice.objects.get()
        claim_for_sending(record)
        record_acceptance(record, ksef_number="5206611611-20260813-AABBCC-DD", upo="<UPO/>")

        page = reverse("invoice_detail", kwargs={"pk": record.pk})
        assert refused(self._save(currency="EUR"), to=page).startswith("Not editable:")

    def test_a_rejected_invoice_can_be_rewritten(self) -> None:
        self._save()
        record = Invoice.objects.get()
        claim_for_sending(record)
        record_rejection(record, error="Rejected by KSeF.")

        assert self._save(currency="EUR").status_code == 302

    def test_rewriting_a_rejected_invoice_returns_it_to_draft(self) -> None:
        """The verdict was about the invoice KSeF was given, which no longer exists."""
        self._save()
        record = Invoice.objects.get()
        claim_for_sending(record)
        record_rejection(record, error="Rejected by KSeF.")

        self._save(currency="EUR")

        record.refresh_from_db()
        assert record.state == Invoice.State.DRAFT
        assert record.error == ""

    def test_saving_a_rejected_invoice_unchanged_returns_it_to_draft(self) -> None:
        """KSeF can reject an invoice over a failure of its own, which nothing on the invoice puts
        right. The same bytes go out again."""
        self._save()
        record = Invoice.objects.get()
        freeze(record)
        claim_for_sending(record)
        record_rejection(record, error="500 Nieznany błąd")
        digest = record.xml_sha256

        self._save()

        record.refresh_from_db()
        assert record.state == Invoice.State.DRAFT
        assert record.error == ""
        assert record.xml_sha256 == digest


class IssuedStateTests(InvoiceViewTestCase):
    """An invoice outside KSeF comes to rest when its owner says it has gone out."""

    def setUp(self) -> None:
        super().setUp()
        # Outside KSeF, the seller being outside Poland: nothing external decides this invoice's fate.
        self.seller.country = "DE"
        self.seller.save()
        self._save()
        self.record = Invoice.objects.get()

    def _issue(self):  # noqa: ANN202
        return self.client.post(reverse("invoice_mark_issued", kwargs={"pk": self.record.pk}))

    def test_a_draft_can_be_marked_issued(self) -> None:
        response = self._issue()

        self.record.refresh_from_db()
        assert response.status_code == 302
        assert self.record.state == Invoice.State.ISSUED

    def test_a_draft_dated_another_day_is_not_marked_issued(self) -> None:
        """Its page says so and leads to the form, which saves it with today's date."""
        Invoice.objects.filter(pk=self.record.pk).update(issue_date=TODAY - datetime.timedelta(days=1))

        response = self._issue()

        page = reverse("invoice_detail", kwargs={"pk": self.record.pk})
        assert refused(response, to=page, field="issue") == "Not issued: the issue date must be today."
        self.record.refresh_from_db()
        assert self.record.state == Invoice.State.DRAFT
        shown = self.client.get(page)
        self.assertContains(shown, "The issue date must be today.")
        self.assertNotContains(shown, 'data-opens="issue-dialog"')

    def test_an_issued_invoice_cannot_be_changed(self) -> None:
        """The buyer holds a copy, so rewriting this one would only make the two disagree."""
        self._issue()

        response = self._save(currency="EUR")

        page = reverse("invoice_detail", kwargs={"pk": Invoice.objects.get().pk})
        assert refused(response, to=page).startswith("Not editable:")
        self.record.refresh_from_db()
        assert self.record.currency == "CHF"

    def test_an_issued_invoice_cannot_be_reopened(self) -> None:
        """The form is refused as well as the save, so there is no way in to be turned back from."""
        self._issue()

        response = self.client.get(reverse("invoice_edit", kwargs={"pk": self.record.pk}))

        assert refused(response, to=reverse("invoice_detail", kwargs={"pk": self.record.pk}))

    def test_it_cannot_be_issued_twice(self) -> None:
        self._issue()

        assert refused(self._issue(), to=reverse("invoice_detail", kwargs={"pk": self.record.pk}), field="issue")

    def test_it_cannot_be_issued_twice_at_once(self) -> None:
        """Another request issues it between this one's check and its write."""

        def issued_meanwhile() -> bool:
            Invoice.objects.filter(pk=self.record.pk).update(state=Invoice.State.ISSUED)
            return False

        with mock.patch.object(Invoice, "goes_to_ksef", new_callable=mock.PropertyMock, side_effect=issued_meanwhile):
            response = self._issue()

        assert refused(response, to=reverse("invoice_detail", kwargs={"pk": self.record.pk}), field="issue")

    def test_an_issued_invoice_cannot_be_deleted(self) -> None:
        """Deleting it would drop the only record of a document somebody else is holding."""
        self._issue()

        response = self.client.post(reverse("invoice_delete", kwargs={"pk": self.record.pk}))

        assert refused(response, to=reverse("invoice_detail", kwargs={"pk": self.record.pk}))
        assert Invoice.objects.filter(pk=self.record.pk).exists()

    def test_the_page_offers_neither_edit_nor_delete_once_it_is_issued(self) -> None:
        """Nor carries their endpoints, so the page does not describe acts it would refuse."""
        self._issue()

        response = self.client.get(reverse("invoice_detail", kwargs={"pk": self.record.pk}))

        self.assertNotContains(response, reverse("invoice_edit", kwargs={"pk": self.record.pk}))
        self.assertNotContains(response, reverse("invoice_delete", kwargs={"pk": self.record.pk}))
        self.assertNotContains(response, reverse("invoice_mark_issued", kwargs={"pk": self.record.pk}))

    def test_issuing_is_confirmed_before_it_happens(self) -> None:
        """It cannot be undone, edited or deleted, so a misclick has to be caught here."""
        response = self.client.get(reverse("invoice_detail", kwargs={"pk": self.record.pk}))

        self.assertContains(response, "You can't change or delete it afterwards.")

    def test_the_detail_page_offers_it(self) -> None:
        response = self.client.get(reverse("invoice_detail", kwargs={"pk": self.record.pk}))

        self.assertContains(response, "Mark as issued")
        self.assertContains(response, reverse("invoice_mark_issued", kwargs={"pk": self.record.pk}))

    def test_the_detail_page_reports_the_state(self) -> None:
        self._issue()

        self.assertContains(self.client.get(reverse("invoice_detail", kwargs={"pk": self.record.pk})), "Issued")


class KsefInvoiceIsNotIssuedByHandTests(InvoiceViewTestCase):
    def test_a_ksef_contract_refuses_the_shortcut(self) -> None:
        """Sending is what issues these, so marking one by hand would be a second story."""
        self._save()
        record = Invoice.objects.get()

        response = self.client.post(reverse("invoice_mark_issued", kwargs={"pk": record.pk}))

        assert refused(response, to=reverse("invoice_detail", kwargs={"pk": record.pk}), field="issue")
        record.refresh_from_db()
        assert record.state == Invoice.State.DRAFT

    def test_the_detail_page_does_not_offer_it(self) -> None:
        self._save()
        record = Invoice.objects.get()

        response = self.client.get(reverse("invoice_detail", kwargs={"pk": record.pk}))

        self.assertNotContains(response, "Mark as issued")

    def test_an_invoice_outside_ksef_can_still_be_discarded(self) -> None:
        """Its first step is issuing by hand, and Delete is the page's, beside Edit."""
        self.seller.country = "DE"
        self.seller.save()
        self._save()
        record = Invoice.objects.get()

        response = self.client.get(reverse("invoice_detail", kwargs={"pk": record.pk}))

        self.assertContains(response, 'data-opens="issue-dialog"')
        self.assertContains(response, reverse("invoice_delete", kwargs={"pk": record.pk}))


class EditStoredInvoiceTests(InvoiceViewTestCase):
    """Reopening a stored invoice updates it rather than raising a second one beside it."""

    def setUp(self) -> None:
        super().setUp()
        self._save()
        self.record = Invoice.objects.get()

    def _form(self):  # noqa: ANN202
        return self.client.get(reverse("invoice_edit", kwargs={"pk": self.record.pk}))

    def test_the_form_opens_on_the_invoices_own_details(self) -> None:
        body = self._form().content.decode()

        assert f'id="number" name="number" class="field figures w-full" value="{self.record.number}"' in body
        assert f'<option value="{self.record.currency}" selected>' in body
        assert 'value="PL61 1090 1014 0000 0712 1981 2874"' in body
        assert 'id="line-1-description" name="description" class="field w-full" value="Software development' in body

    def test_each_line_opens_on_its_unit_and_an_added_one_on_item(self) -> None:
        """The last of the selects is the empty line's that Add line copies."""
        self._save(lines=[BILLED, EXPENSE | {"unit": "month"}])

        chosen = re.findall(r'<option value="(day|hour|month|item)" selected>', self._form().content.decode())

        assert chosen == ["day", "month", "item"]

    def test_a_refused_form_keeps_the_units_chosen(self) -> None:
        response = self._save(lines=[BILLED | {"unit": "hour"}, EXPENSE | {"rate": ""}])

        assert response.context["errors"] == {"line-2-price": "Enter the price."}
        assert [line["unit"] for line in response.context["lines"]] == ["hour", "item"]

    def test_the_issue_date_opens_on_today_and_the_due_date_moves_with_it(self) -> None:
        """An invoice is dated the day it is sent; the due date keeps the terms it was given."""
        Invoice.objects.filter(pk=self.record.pk).update(
            issue_date=TODAY - datetime.timedelta(days=3), due_date=TODAY + datetime.timedelta(days=11)
        )

        body = self._form().content.decode()

        assert f'value="{TODAY.isoformat()}"' in body
        assert 'value="14" inputmode="numeric"' in body
        assert f'value="{(TODAY + datetime.timedelta(days=14)).isoformat()}"' in body

    def test_saving_updates_the_same_invoice(self) -> None:
        response = self._save(number=self.record.number, currency="EUR")

        assert response.status_code == 302
        assert Invoice.objects.count() == 1
        self.record.refresh_from_db()
        assert self.record.currency == "EUR"

    def test_the_detail_page_offers_the_edit(self) -> None:
        response = self.client.get(reverse("invoice_detail", kwargs={"pk": self.record.pk}))

        self.assertContains(response, reverse("invoice_edit", kwargs={"pk": self.record.pk}))

    def test_a_rejected_invoice_can_be_reopened(self) -> None:
        """This is the only way back to draft, so without it a rejection would be a dead end."""
        claim_for_sending(self.record)
        record_rejection(self.record, error="Rejected by KSeF.")

        assert self._form().status_code == 200

        self._save(number=self.record.number, currency="EUR")

        self.record.refresh_from_db()
        assert self.record.state == Invoice.State.DRAFT

    def test_an_invoice_in_flight_cannot_be_reopened(self) -> None:
        claim_for_sending(self.record)

        assert refused(self._form(), to=reverse("invoice_detail", kwargs={"pk": self.record.pk}))

    def test_an_accepted_invoice_cannot_be_reopened(self) -> None:
        claim_for_sending(self.record)
        record_acceptance(self.record, ksef_number="5206611611-20260813-AABBCC-DD", upo="<UPO/>")

        response = self._form()

        assert refused(response, to=reverse("invoice_detail", kwargs={"pk": self.record.pk}))
        self.assertNotContains(
            self.client.get(reverse("invoice_detail", kwargs={"pk": self.record.pk})),
            reverse("invoice_edit", kwargs={"pk": self.record.pk}),
        )

    def test_another_user_cannot_reopen_it(self) -> None:
        other = User.objects.create_user(username="other", password="pw")
        self.client.force_login(other)

        assert self._form().status_code == 404


class UnissuedMarkTests(InvoiceViewTestCase):
    """The mark that says a document is not an invoice.

    A draft renders as a complete invoice, number and all, so without this a printed copy
    reads as the real thing. The browser's print command cannot be taken away, which is why
    the mark travels with the document rather than guarding the button.
    """

    def _detail(self, record: Invoice) -> str:
        return self.client.get(reverse("invoice_detail", kwargs={"pk": record.pk})).content.decode()

    def _accepted(self) -> Invoice:
        record = self._draft()
        freeze(record)
        claim_for_sending(record)
        record_acceptance(record, ksef_number="5206611611-20260813-AABBCC-DD", upo="<UPO/>")

        return record

    def _issued(self) -> Invoice:
        self.buyer.tax_id = ""
        self.buyer.save()
        record = self._draft()
        issue_outside_ksef(record)

        return record

    def test_a_draft_says_what_it_is(self) -> None:
        body = self._detail(self._draft())

        assert "Not issued" in body
        assert "This is not an invoice." in body

    def test_an_invoice_in_flight_is_marked(self) -> None:
        """Its fate is unknown, so a copy of it is not something anybody should be holding."""
        record = self._draft()
        claim_for_sending(record)

        assert "Not issued" in self._detail(record)

    def test_a_rejected_invoice_is_marked(self) -> None:
        """KSeF refused it, so it was never an invoice to begin with."""
        record = self._draft()
        claim_for_sending(record)
        record_rejection(record, error="Refused.")

        assert "Not issued" in self._detail(record)

    def test_an_accepted_invoice_is_not_marked(self) -> None:
        assert "Not issued" not in self._detail(self._accepted())

    def test_an_issued_invoice_is_not_marked(self) -> None:
        record = self._issued()

        assert record.state == Invoice.State.ISSUED
        assert "Not issued" not in self._detail(record)

    def test_the_mark_travels_with_the_document(self) -> None:
        """Sat in the page chrome, or hidden in print, it would not reach whoever gets a copy."""
        body = self._detail(self._draft())
        mark = body.index("Not issued")
        enclosing = body[body.rindex("<div", 0, mark) : mark]

        assert body.index('class="invoice-page') < mark
        assert "print:hidden" not in enclosing

    def test_an_answer_from_ksef_redraws_the_page(self) -> None:
        """KSeF answers while the page is open, so the page asks after the invoice in flight and
        is drawn again once it has an answer. These tests run no JavaScript (wad/tests/browser/
        does), so what is checked is that the page names where to ask and the script reloads on
        an answer."""
        record = self._draft()
        claim_for_sending(record)
        script = (settings.BASE_DIR / "static" / "js" / "invoice.js").read_text()

        assert f'data-polls="{reverse("invoice_status", kwargs={"pk": record.pk})}"' in self._detail(record)
        assert "if (answer.state !== 'sending') {\n                    window.location.reload();" in script
        assert "data-poll-error" in self._detail(record)
        assert "error.textContent = answer.error || '';" in script

    def test_printed_the_page_is_the_document_alone(self) -> None:
        """Its steps, actions and PLN figure are the owner's business, not the buyer's."""
        body = self._detail(self._draft())

        assert '<aside class="flex flex-col gap-6 lg:order-2 print:hidden">' in body
        assert '<div class="flex flex-wrap items-start justify-between gap-3 print:hidden">' in body

    def test_a_page_that_stops_asking_says_so(self) -> None:
        """The spinner would otherwise turn for as long as the page is open."""
        script = (settings.BASE_DIR / "static" / "js" / "invoice.js").read_text()

        assert "else status.replaceChildren('Still processing. Reload this page later to check.');" in script
        assert "data-polls" not in self._detail(self._draft())


class VerificationStampTests(InvoiceViewTestCase):
    """The KSeF stamp on the printed document."""

    def _accepted_page(self) -> str:
        self._save()
        record = Invoice.objects.get()
        freeze(record)
        claim_for_sending(record)
        record_acceptance(record, ksef_number="5206611611-20260813-AABBCC-DD", upo="<UPO/>")

        return self.client.get(reverse("invoice_detail", kwargs={"pk": record.pk})).content.decode()

    def test_the_verification_link_opens_away_from_the_invoice(self) -> None:
        """Following it must not navigate the reader off the document they are checking."""
        body = self._accepted_page()
        start = body.index("<a", body.index("Verify this invoice"))
        anchor = body[start : body.index(">", start)]

        assert 'target="_blank"' in anchor
        assert 'rel="noopener"' in anchor

    def test_the_stamp_reads_smaller_than_the_document_body(self) -> None:
        body = self._accepted_page()
        start = body.rindex("<div", 0, body.index('data-part="stamp"'))
        stamp = body[start : body.index(">", start)]

        assert "text-[11px]" in stamp
        assert "text-sm" not in stamp
        assert "text-xs" not in stamp


class RevenueInPlnTests(InvoiceViewTestCase):
    """The PLN revenue frozen onto an invoice, which every Polish figure is a sum over.

    The seller in this fixture is Polish and bills in CHF, so every invoice here has to be
    restated in PLN before any threshold, rate or return can be reasoned about.
    """

    # Assigned by the autouse publisher fixture.
    publisher: Publisher

    # 18 days at 800 CHF, restated at 4.3189: 14 400 x 4.3189 is 62 192.16.
    NET_TOTAL = decimal.Decimal("14400.00")
    REVENUE_PLN = decimal.Decimal("62192.16")

    def _publish(self, mid: str = "4.3189", table: str = "189/A/NBP/2026") -> None:
        """Have NBP publish a rate for the working day before the revenue date."""
        self.publisher.add_rate("CHF", PERIOD[1] - datetime.timedelta(days=1), mid, table)

    def test_the_revenue_date_is_the_end_of_the_service_period(self) -> None:
        """Art. 14 ust. 1e: the last day of the settlement period, not the day of issue."""
        record = self._draft()

        assert record.revenue_date == PERIOD[1]
        assert record.issue_date != record.revenue_date

    def test_saving_freezes_the_rate_and_the_amount(self) -> None:
        self._publish()

        record = self._draft()

        assert record.revenue_pln == self.REVENUE_PLN
        assert record.revenue_rate == decimal.Decimal("4.3189")
        assert record.revenue_rate_table == "189/A/NBP/2026"
        assert record.revenue_rate_date == PERIOD[1] - datetime.timedelta(days=1)

    def test_the_rate_is_the_one_before_the_period_ended_not_before_it_was_issued(self) -> None:
        """The one fact this whole conversion turns on, and the easy one to get wrong.

        The invoice is issued in the month after the one it bills, so the day before its
        issue date has a rate of its own. Taking that one would convert September's revenue
        at an October rate.
        """
        self._publish()
        self.publisher.add_rate("CHF", TODAY - datetime.timedelta(days=1), "9.9999", "wrong")

        record = self._draft()

        assert record.revenue_rate_table == "189/A/NBP/2026"

    def test_an_invoice_in_pln_needs_no_rate(self) -> None:
        record = store_invoice(self.contract, month=LAST_MONTH, currency="PLN")

        assert record.revenue_pln == self.NET_TOTAL
        assert record.revenue_rate is None
        assert record.revenue_rate_table == ""
        assert self.publisher.requests == []

    def test_a_seller_outside_poland_gets_no_figure(self) -> None:
        """Revenue no Polish provision counts is not revenue this converts."""
        self.seller.country = "NL"
        self.seller.save()

        record = self._draft()

        assert record.revenue_pln is None
        assert self.publisher.requests == []

    def test_nbp_being_unreachable_still_stores_the_invoice(self) -> None:
        """An invoice is a legal record whether or not a rate could be looked up for it."""
        self.publisher.unreachable(NBP_API)

        record = self._draft()

        assert record.revenue_pln is None
        assert record.revenue_rate is None
        assert Invoice.objects.filter(pk=record.pk).exists()

    def test_a_figure_that_could_not_be_established_is_filled_in_later(self) -> None:
        """So an outage costs a page load rather than a permanently missing figure."""
        record = self._draft()
        assert record.revenue_pln is None

        self._publish()
        self.client.get(reverse("invoice_detail", kwargs={"pk": record.pk}))

        record.refresh_from_db()
        assert record.revenue_pln == self.REVENUE_PLN

    def test_a_frozen_figure_is_never_derived_again(self) -> None:
        """The point of freezing it. NBP restating a rate must not restate an issued invoice."""
        self._publish()
        record = self._draft()
        asked = len(self.publisher.requests)

        self._publish(mid="9.9999", table="restated")
        self.client.get(reverse("invoice_detail", kwargs={"pk": record.pk}))

        record.refresh_from_db()
        assert record.revenue_pln == self.REVENUE_PLN
        assert record.revenue_rate_table == "189/A/NBP/2026"
        assert len(self.publisher.requests) == asked

    def test_editing_a_draft_restates_it(self) -> None:
        """A different total is a different revenue, so the frozen amount follows it."""
        self._publish()
        self._save()

        self._save(lines=[BILLED | {"days": "9"}])

        record = Invoice.objects.get()
        assert record.revenue_pln == self.REVENUE_PLN / 2

    def test_an_edit_landing_while_nbp_is_asked_keeps_its_own_figure(self) -> None:
        """Two overlapping saves of one draft: the later edit commits while the earlier one
        waits on NBP, and converts its own lines. The earlier one's figure, for lines that are
        gone, must not be written over it."""
        self._publish()
        self._save()
        convert = nbp.convert
        pending = [True]

        def converting(*args: Any, **kwargs: Any) -> nbp.Conversion:  # noqa: ANN401
            if pending:
                pending.pop()
                other = Invoice.objects.get()
                InvoiceLine.objects.filter(invoice=other).update(quantity=18)
                record_revenue(other)

            return convert(*args, **kwargs)

        with mock.patch("wad.nbp.convert", side_effect=converting):
            self._save(lines=[BILLED | {"days": "9"}])

        record = Invoice.objects.get()
        assert record.net_total == self.NET_TOTAL
        assert record.revenue_pln == self.REVENUE_PLN

    def test_resaving_unchanged_details_asks_nbp_nothing(self) -> None:
        self._publish()
        self._save()
        asked = len(self.publisher.requests)
        assert asked

        self._save()

        assert len(self.publisher.requests) == asked

    def test_a_draft_repointed_out_of_poland_loses_the_figure(self) -> None:
        """A stale PLN amount beside a Dutch seller states a revenue no provision counts."""
        self._publish()
        self._save()
        assert Invoice.objects.get().revenue_pln == self.REVENUE_PLN

        self.seller.country = "NL"
        self.seller.save()
        self._save()

        record = Invoice.objects.get()
        assert record.revenue_pln is None
        assert record.revenue_rate is None
        assert record.revenue_rate_table == ""

    def test_the_ryczalt_rate_is_copied_off_the_contract(self) -> None:
        """A JPK_EWP row states the rate its revenue was taxed at, so the invoice keeps it."""
        self.seller.taxes_enabled = True
        self.seller.save()
        self.contract.ryczalt_rate = RYCZALT_RATE
        self.contract.save()

        record = self._draft()

        assert record.ryczalt_rate == RYCZALT_RATE

    def test_taking_the_contract_off_ryczalt_leaves_a_stored_rate_alone(self) -> None:
        """An invoice already issued was taxed at the rate of its own year, whatever changes."""
        self.seller.taxes_enabled = True
        self.seller.save()
        self.contract.ryczalt_rate = RYCZALT_RATE
        self.contract.save()
        record = self._draft()

        self.contract.ryczalt_rate = None
        self.contract.save()

        record.refresh_from_db()
        assert record.ryczalt_rate == RYCZALT_RATE

    def _issued(self) -> Invoice:
        """Issued outside KSeF: the card is about an issued invoice."""
        self.buyer.tax_id = ""
        self.buyer.save()
        record = self._draft()
        issue_outside_ksef(record)

        return record

    def _page(self, record: Invoice) -> str:
        return self.client.get(reverse("invoice_detail", kwargs={"pk": record.pk})).content.decode()

    def test_the_page_shows_the_figure_and_the_rate_it_came_from(self) -> None:
        self._publish()

        page = self._page(self._issued())

        assert "Przychód in PLN" in page
        assert money(self.REVENUE_PLN) in page
        assert f"NBP 4.3189 ({PERIOD[1] - datetime.timedelta(days=1):%-d %b})" in page

    def test_a_draft_is_shown_no_figure(self) -> None:
        """Its revenue is what an issued invoice books."""
        self._publish()

        assert "Przychód in PLN" not in self._page(self._draft())

    def test_the_figure_is_not_printed_on_the_document(self) -> None:
        """With no VAT to state, no element of art. 106e asks for a PLN amount."""
        self._publish()

        page = self._page(self._issued())
        document = page[page.index('class="invoice-page') :]

        assert "Przychód" not in document
        assert money(self.REVENUE_PLN) not in document

    def test_a_seller_outside_poland_is_shown_nothing_about_it(self) -> None:
        """Rather than being shown a Polish figure as something they have failed to fill in."""
        self.seller.country = "NL"
        self.seller.save()

        assert "Przychód in PLN" not in self._page(self._issued())

    def test_a_figure_that_could_not_be_established_says_so(self) -> None:
        """An empty row would read as nothing owed rather than as nothing known."""
        page = self._page(self._issued())

        assert '<dd class="text-subtle">No NBP rate yet</dd>' in page


class PaymentDateTests(InvoiceViewTestCase):
    """The day the money landed, and the exchange difference art. 24c PIT makes of it."""

    publisher: Publisher

    REVENUE_PLN = decimal.Decimal("62192.16")
    # 14 400 at 4.4000, which is 63 360.00.
    PAYMENT_PLN = decimal.Decimal("63360.00")

    def setUp(self) -> None:
        super().setUp()
        # As a buyer invoiced outside KSeF before it was asked about has.
        self.buyer.tax_id = ""
        self.buyer.save()

        # Today rather than yesterday, so that the working day before it is never the working
        # day before the period ended: on the first of a month the two are the same date, and
        # one rate would be registered over the other, leaving the difference below at zero.
        self.paid_on = TODAY
        self.publisher.add_rate("CHF", PERIOD[1] - datetime.timedelta(days=1), "4.3189", "189/A/NBP/2026")
        self.publisher.add_rate("CHF", self.paid_on - datetime.timedelta(days=1), "4.4000", "220/A/NBP/2026")

        self._save()
        self.record = Invoice.objects.get()

    def _issue(self) -> None:
        issue_outside_ksef(self.record)

    def _pay(self, paid_on: str):  # noqa: ANN202
        return self.client.post(reverse("invoice_payment", kwargs={"pk": self.record.pk}), {"paid_on": paid_on})

    def test_recording_a_payment_converts_at_the_rate_before_it(self) -> None:
        self._issue()

        response = self._pay(self.paid_on.isoformat())

        self.record.refresh_from_db()
        assert response.status_code == 302
        assert self.record.paid_on == self.paid_on
        assert self.record.payment_pln == self.PAYMENT_PLN
        assert self.record.payment_rate == decimal.Decimal("4.4000")
        assert self.record.payment_rate_table == "220/A/NBP/2026"

    def test_the_exchange_difference_is_what_the_two_days_are_apart(self) -> None:
        """Positive here, so it increases revenue rather than becoming a cost."""
        self._issue()

        self._pay(self.paid_on.isoformat())

        self.record.refresh_from_db()
        assert self.record.exchange_difference == self.PAYMENT_PLN - self.REVENUE_PLN

    def test_there_is_no_difference_until_the_money_has_landed(self) -> None:
        self._issue()

        assert self.record.exchange_difference is None

    def test_clearing_the_date_clears_the_conversion_with_it(self) -> None:
        """The two must never disagree: a date with a stale amount beside it states a false one."""
        self._issue()
        self._pay(self.paid_on.isoformat())

        self._pay("")

        self.record.refresh_from_db()
        assert self.record.paid_on is None
        assert self.record.payment_pln is None
        assert self.record.payment_rate is None
        assert self.record.payment_rate_table == ""
        assert self.record.exchange_difference is None

    def test_recording_another_date_replaces_the_first(self) -> None:
        """And is converted at the rate before it."""
        moved = self.paid_on - datetime.timedelta(days=1)
        self.publisher.add_rate("CHF", moved - datetime.timedelta(days=1), "4.5000")
        self._issue()
        self._pay(self.paid_on.isoformat())

        self._pay(moved.isoformat())

        self.record.refresh_from_db()
        assert self.record.paid_on == moved
        assert self.record.payment_rate == decimal.Decimal("4.5000")

    def test_recording_a_payment_without_a_date_is_refused(self) -> None:
        """An empty date clears a payment already recorded; with none recorded there is nothing
        to clear, so the empty form is asking for a date it was not given."""
        self._issue()

        response = self._pay("")

        assert (
            refused(response, to=reverse("invoice_detail", kwargs={"pk": self.record.pk}), field="paid_on")
            == "Enter the payment date."
        )
        self.record.refresh_from_db()
        assert self.record.paid_on is None

    def test_a_draft_has_not_been_paid(self) -> None:
        """Nothing has gone out, so there is nothing for a payment to be settling."""
        response = self._pay(self.paid_on.isoformat())

        assert refused(response, to=reverse("invoice_detail", kwargs={"pk": self.record.pk}))
        self.record.refresh_from_db()
        assert self.record.paid_on is None

    def test_a_day_that_has_not_arrived_is_refused(self) -> None:
        self._issue()

        response = self._pay((TODAY + datetime.timedelta(days=1)).isoformat())

        assert refused(response, to=reverse("invoice_detail", kwargs={"pk": self.record.pk}), field="paid_on")
        self.record.refresh_from_db()
        assert self.record.paid_on is None

    def test_a_day_before_the_revenue_arose_is_refused(self) -> None:
        """On an invoice issued after its period, the revenue date is the first day it takes."""
        self._issue()

        response = self._pay((self.record.revenue_date - datetime.timedelta(days=1)).isoformat())

        assert refused(response, to=reverse("invoice_detail", kwargs={"pk": self.record.pk}), field="paid_on")
        self.record.refresh_from_db()
        assert self.record.paid_on is None

    def test_the_revenue_date_itself_is_allowed(self) -> None:
        """The boundary is inclusive: money can land on the last day of the period."""
        self._issue()
        revenue_date = self.record.revenue_date
        self.publisher.add_rate("CHF", revenue_date - datetime.timedelta(days=1), "4.3189", "189/A/NBP/2026")

        response = self._pay(revenue_date.isoformat())
        self.record.refresh_from_db()

        assert response.status_code == 302
        assert self.record.paid_on == revenue_date

    def test_the_form_offers_no_earlier_day(self) -> None:
        """Bounded in the browser as well, so the refusal is not the first anyone hears of it."""
        self._issue()

        response = self.client.get(reverse("invoice_detail", kwargs={"pk": self.record.pk}))

        self.assertContains(response, f'min="{self.record.revenue_date:%Y-%m-%d}"')

    def test_something_that_is_not_a_date_is_refused(self) -> None:
        self._issue()

        assert refused(
            self._pay("the fifteenth"), to=reverse("invoice_detail", kwargs={"pk": self.record.pk}), field="paid_on"
        )

    def test_a_seller_outside_poland_has_no_rate_to_apply(self) -> None:
        self.seller.country = "NL"
        self.seller.save()
        self._save()
        self.record.refresh_from_db()
        self._issue()

        response = self._pay(self.paid_on.isoformat())

        assert refused(response, to=reverse("invoice_detail", kwargs={"pk": self.record.pk}))

    def test_the_page_offers_the_field_once_the_invoice_is_issued(self) -> None:
        self._issue()

        response = self.client.get(reverse("invoice_detail", kwargs={"pk": self.record.pk}))

        self.assertContains(response, reverse("invoice_payment", kwargs={"pk": self.record.pk}))
        self.assertContains(response, 'name="paid_on"')

    def test_a_draft_is_not_offered_the_field(self) -> None:
        """Nor carries its endpoint, so the page does not describe an act it would refuse."""
        response = self.client.get(reverse("invoice_detail", kwargs={"pk": self.record.pk}))

        self.assertNotContains(response, reverse("invoice_payment", kwargs={"pk": self.record.pk}))

    def test_a_receipt_value_that_could_not_be_established_says_so(self) -> None:
        """The date is kept either way, because it is what a later attempt converts."""
        self._issue()
        self.publisher.unreachable(NBP_API)

        self._pay(self.paid_on.isoformat())

        self.record.refresh_from_db()
        assert self.record.paid_on == self.paid_on
        assert self.record.payment_pln is None

        response = self.client.get(reverse("invoice_detail", kwargs={"pk": self.record.pk}))
        self.assertContains(response, '<dd class="text-subtle">No NBP rate yet</dd>')
        self.assertNotContains(response, "FX difference")

    def test_the_page_shows_the_difference(self) -> None:
        self._issue()
        self._pay(self.paid_on.isoformat())

        response = self.client.get(reverse("invoice_detail", kwargs={"pk": self.record.pk}))

        self.assertContains(response, "FX difference")
        self.assertContains(response, f"PLN +{money(decimal.Decimal('1167.84'))}")
        self.assertContains(response, f"Paid {self.paid_on.day} {self.paid_on:%b}.")

    def _issue_correction(self) -> Invoice:
        """A correction of the invoice, drawn up as its page does and then taken as issued."""
        self.client.post(
            reverse("invoice_correct", kwargs={"pk": self.record.pk}),
            {
                "reason": "Day count corrected to the days worked",
                "cause": Invoice.CorrectionCause.MISTAKE,
                "position": ["1"],
                "description": ["Software development services"],
                "days": ["16"],
                "rate": ["800.00"],
            },
        )

        correction = Invoice.objects.get(corrects=self.record)
        Invoice.objects.filter(pk=correction.pk).update(state=Invoice.State.ISSUED)
        correction.refresh_from_db()

        return correction

    def test_a_corrected_invoice_shows_what_its_corrections_leave(self) -> None:
        """What the exchange difference is measured from."""
        self._issue()
        self._issue_correction()
        self.record.refresh_from_db()

        page = self.client.get(reverse("invoice_detail", kwargs={"pk": self.record.pk})).content.decode()

        assert "After corrections" in page
        assert money(self.record.revenue_after_corrections) in page

    def test_a_corrections_difference_names_its_currency_before_its_sign(self) -> None:
        """As every signed amount on the page does: PLN +79.05 and PLN -51.25 alike."""
        self._issue()
        correction = self._issue_correction()

        page = self.client.get(reverse("invoice_detail", kwargs={"pk": self.record.pk})).content.decode()

        assert correction.difference is not None
        assert correction.difference < 0
        assert f"{correction.currency} {money(correction.difference)}</span>" in page

    def test_an_issued_invoice_with_a_payment_is_paid(self) -> None:
        self._issue()
        self._pay(self.paid_on.isoformat())

        self.record.refresh_from_db()
        assert self.record.is_paid

    def test_an_issued_invoice_without_a_payment_is_not_paid(self) -> None:
        self._issue()

        assert not self.record.is_paid

    def test_a_draft_with_a_payment_date_is_not_paid(self) -> None:
        """The form refuses one, so the date is put there directly."""
        self.record.paid_on = self.paid_on

        assert not self.record.is_paid

    def test_a_correction_with_a_payment_date_is_not_paid(self) -> None:
        """A correction is settled as part of the invoice it corrects, never on its own."""
        self._issue()
        correction = self._issue_correction()
        correction.paid_on = self.paid_on

        assert not correction.is_paid
