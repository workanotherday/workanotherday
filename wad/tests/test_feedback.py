"""What the application says back (wad/feedback.py, docs/design.md).

A form the server would not save comes back with each field in error outlined and its message
under it, listed at the form's head. Something done the page does not show is a toast; something
just done the page goes on to explain is a green notice; something refused goes back to the page
it was pressed on with a red notice, or the message of the field it is about. Saved as it changes,
a refusal is the page's own red toast. A page that cannot be shown says so in the application's
own look.
"""

from __future__ import annotations

import datetime
import decimal
import json
import re
from pathlib import Path
from unittest import TestCase as PlainTestCase

from allauth.account.models import EmailAddress
from django.contrib import messages
from django.contrib.auth.models import User
from django.contrib.messages.storage import default_storage
from django.http import HttpRequest, HttpResponse
from django.template import RequestContext, Template
from django.template.loader import render_to_string
from django.test import Client, RequestFactory, TestCase, override_settings
from django.urls import reverse

from wad import feedback, keys
from wad.middleware import HtmxMessagesMiddleware
from wad.models import Contract, Seller, TimeUnit
from wad.tests.factories import chosen_parties, give_admin_access, make_contract, make_seller
from wad.tests.pages import refused, said
from wad.tests.served import template_files, template_name

TEMPLATE_DIR = Path(__file__).resolve().parent.parent / "templates"
START, END = datetime.date(2026, 1, 1), datetime.date(2026, 12, 31)

# A page with no place for notices: the frame alone.
WITHOUT_NOTICES = '{% extends "wad/base.html" %}'


class FormNotSavedTests(TestCase):
    def setUp(self) -> None:
        self.user = User.objects.create_user(username="op", password="pw")
        self.client.force_login(self.user)

    def _new_seller(self, **data: str):  # noqa: ANN202
        return self.client.post(
            reverse("seller_create"),
            {"name": "", "country": "PL", "invoicing_enabled": "1", "address": "ul. Prosta 1", **data},
        )

    def test_each_field_in_error_is_outlined_with_its_message_under_it(self) -> None:
        """The field carries aria-invalid and names the line under it, which says what to enter."""
        page = self._new_seller(nip="333333333", email="tomasz@example").content.decode()

        for field, message in (
            ("name", "Enter a name."),
            ("nip", "Enter a valid NIP: 10 digits."),
            ("email", "Enter a valid email address."),
        ):
            with self.subTest(field=field):
                field_tag = re.search(rf'<input[^>]*\sid="{field}"[^>]*>', page, re.DOTALL)
                assert field_tag is not None
                assert 'aria-invalid="true"' in field_tag.group()
                assert f'aria-describedby="{field}-error"' in field_tag.group()
                assert re.search(rf'<p class="field-error" id="{field}-error">.*?<span>{message}</span></p>', page)

        address = re.search(r'<textarea[^>]*\sid="address"[^>]*>', page, re.DOTALL)
        assert address is not None
        assert "aria-invalid" not in address.group()

    def test_the_form_opens_at_a_box_listing_each_message_as_a_link_to_its_field(self) -> None:
        """In the order the fields stand on the form, the box focused as the page comes back."""
        page = self._new_seller(nip="333333333", email="tomasz@example").content.decode()

        summary = re.search(r'<div class="notice notice-error error-summary[^"]*"[^>]*>(.*?)</div>', page, re.DOTALL)
        assert summary is not None
        assert "data-error-summary" in summary.group()
        assert 'tabindex="-1"' in summary.group()
        assert re.findall(r'<a href="#(\w+)" data-focuses>([^<]*)</a>', summary.group(1)) == [
            ("name", "Enter a name."),
            ("email", "Enter a valid email address."),
            ("nip", "Enter a valid NIP: 10 digits."),
        ]

    def test_what_was_typed_is_kept_apart_from_a_secret(self) -> None:
        """The KSeF token is not sent back, and the field says to enter it again."""
        page = self._new_seller(nip="5206611611", email="tomasz@example", ksef_token="secret-token").content.decode()

        assert 'value="5206611611"' in page
        assert 'value="tomasz@example"' in page
        assert "secret-token" not in page
        assert "Enter the token again." in page

    def test_a_form_saved_says_nothing_about_a_token(self) -> None:
        page = self.client.get(reverse("seller_create")).content.decode()

        assert "Enter the token again." not in page
        assert "error-summary" not in page

    def test_the_browser_checks_nothing_itself(self) -> None:
        """Fields are checked by the server on Save: the browser's own bubbles are off."""
        page = self.client.get(reverse("seller_create")).content.decode()

        form = re.search(r'<form method="post"[^>]*>', page)
        assert form is not None
        assert "novalidate" in form.group()

    def test_a_dropdown_in_error_is_marked_on_its_select(self) -> None:
        """static/js/dropdown.js carries the marks over to the button it draws."""
        chosen_parties(self.user)
        response = self.client.post(reverse("contract_create"), {"name": "Acme", "start_date": "2026-01-01"})

        select = re.search(r'<select[^>]*\sid="seller"[^>]*>', response.content.decode(), re.DOTALL)
        assert select is not None
        assert 'aria-invalid="true"' in select.group()
        assert response.context["errors"]["seller"] == "Choose a seller."

    def test_two_fields_together_are_reported_on_the_second(self) -> None:
        response = self.client.post(
            reverse("contract_create"),
            {"name": "Acme", "start_date": "2026-12-01", "end_date": "2026-11-30", **chosen_parties(self.user)},
        )

        assert response.context["errors"] == {"end_date": "End date must be after the start date."}

    def test_a_term_in_a_year_no_page_is_for_is_refused(self) -> None:
        response = self.client.post(
            reverse("contract_create"),
            {"name": "Acme", "start_date": "0202-12-01", "end_date": "2101-01-01", **chosen_parties(self.user)},
        )

        refusal = "Enter a date from 1990 to 2100."
        assert response.context["errors"] == {"start_date": refusal, "end_date": refusal}

    def test_the_contract_forms_box_lists_its_messages_as_the_fields_stand(self) -> None:
        """The box's links come in the order of the messages under the fields, which the page
        draws as the fields stand: every field the form shows in error at once."""
        response = self.client.post(
            reverse("contract_create"),
            {
                "name": "",
                "start_date": "someday",
                "end_date": "",
                **chosen_parties(self.user),
                "max_working_days": "-1",
                "working_hours_per_day": "0",
                "invoicing_enabled": "1",
                "rate": "a lot",
                "currency": "XXX",
                "email_invoices": "1",
                "invoice_email_subject": "{nothing}",
                "invoice_email_body": "{}",
            },
        )

        page = response.content.decode()
        summary = re.search(r"<div [^>]*data-error-summary>.*?</div>", page, re.DOTALL)
        assert summary is not None
        linked = re.findall(r'<a href="#([\w-]+)" data-focuses>', summary.group())
        under = re.findall(r'<p class="field-error" id="([\w-]+)-error">', page)
        assert linked == under
        assert linked == [
            "name",
            "start_date",
            "end_date",
            "max_working_days",
            "working_hours_per_day",
            "rate",
            "currency",
            "invoice_email_subject",
            "invoice_email_body",
        ]

    def test_the_contract_form_without_its_parties_asks_only_for_what_it_shows(self) -> None:
        """Nothing past the seller and the buyer shows until both are chosen, so nothing there is
        listed, its link leading nowhere."""
        chosen_parties(self.user)

        response = self.client.post(
            reverse("contract_create"),
            {
                "name": "Acme",
                "start_date": "2026-01-01",
                "end_date": "2026-12-31",
                "max_working_days": "-1",
                "working_hours_per_day": "0",
                "invoicing_enabled": "1",
                "rate": "a lot",
            },
        )

        assert response.context["errors"] == {"seller": "Choose a seller.", "buyer": "Choose a buyer."}

    def test_the_contract_form_does_not_ask_for_what_invoicing_off_hides(self) -> None:
        """The rate and the email wording show only while the contract is invoiced and its invoices
        emailed. Hidden, they are neither checked nor saved."""
        contract = make_contract(
            self.user, start_date=START, end_date=END, rate=decimal.Decimal("500.00"), currency="EUR"
        )

        response = self.client.post(
            reverse("contract_settings", kwargs={"pk": contract.pk}),
            {
                "name": "Acme",
                "start_date": "2026-01-01",
                "end_date": "2026-12-31",
                "seller": str(contract.seller.pk),
                "buyer": str(contract.buyer.pk),
                "rate": "a lot",
                "currency": "XXX",
                "email_invoices": "1",
                "invoice_email_subject": "{nothing}",
            },
        )

        assert response.status_code == 302
        contract.refresh_from_db()
        assert not contract.invoicing_enabled
        assert (contract.rate, contract.currency, contract.invoice_email_subject) == (
            decimal.Decimal("500.00"),
            "EUR",
            "",
        )

    def test_a_contract_made_without_invoicing_bills_in_its_buyers_currency(self) -> None:
        """As the form sets it once the buyer is chosen, the currency being hidden."""
        response = self.client.post(
            reverse("contract_create"),
            {
                "name": "Acme",
                "start_date": "2026-01-01",
                "end_date": "2026-12-31",
                **chosen_parties(self.user, buyer_country="CH"),
                "currency": "XXX",
            },
        )

        assert response.status_code == 302
        contract = Contract.objects.get()
        assert (contract.invoicing_enabled, contract.rate, contract.currency) == (False, None, "CHF")

    def test_the_contract_form_does_not_ask_for_the_wording_of_invoices_not_emailed(self) -> None:
        contract = make_contract(self.user, start_date=START, end_date=END, invoice_email_subject="Invoice {number}")

        response = self.client.post(
            reverse("contract_settings", kwargs={"pk": contract.pk}),
            {
                "name": "Acme",
                "start_date": "2026-01-01",
                "end_date": "2026-12-31",
                "seller": str(contract.seller.pk),
                "buyer": str(contract.buyer.pk),
                "invoicing_enabled": "1",
                "invoice_email_subject": "{nothing}",
            },
        )

        assert response.status_code == 302
        contract.refresh_from_db()
        assert (contract.invoicing_enabled, contract.email_invoices) == (True, False)
        assert contract.invoice_email_subject == "Invoice {number}"


class QuickAddTests(TestCase):
    def setUp(self) -> None:
        self.user = User.objects.create_user(username="op", password="pw")
        self.client.force_login(self.user)

    def test_the_dialog_is_answered_with_each_field_in_error_by_its_name(self) -> None:
        """The dialog's script puts each under its field (static/js/feedback.js)."""
        response = self.client.post(reverse("buyer_quick_add"), {"name": "", "country": "XX", "type": ""})

        assert response.status_code == 200
        assert response.json() == {
            "errors": {
                "name": "Enter a name.",
                "country": "Choose a country.",
                "type": "Choose Business or Private person.",
            }
        }


class DoneTests(TestCase):
    def setUp(self) -> None:
        self.user = User.objects.create_user(username="op", password="pw")
        self.client.force_login(self.user)

    def test_a_seller_created_goes_to_its_page_with_a_toast(self) -> None:
        response = self.client.post(reverse("seller_create"), {"name": "Sarniecki Software", "country": "NL"})

        seller = Seller.objects.get()
        assert response["Location"] == reverse("seller_edit", kwargs={"pk": seller.pk})
        assert said(response) == ["Seller created."]

    def test_a_seller_saved_says_so_in_a_toast_on_its_page(self) -> None:
        """Pale green at the foot of the page, gone after a while (data-fades)."""
        seller = make_seller(self.user)

        response = self.client.post(
            reverse("seller_edit", kwargs={"pk": seller.pk}),
            {"name": "Sarniecki Software", "country": "NL"},
            follow=True,
        )

        page = response.content.decode()
        assert re.search(
            r'<div class="toast toast-done" role="status" data-fades><svg[^>]*>.*?</svg>'
            r"<span>Seller saved.</span></div>",
            page,
            re.DOTALL,
        )
        assert "notice-success" not in page

    def test_a_buyer_deleted_goes_to_the_list_with_a_toast_naming_it(self) -> None:
        response = self.client.post(
            reverse("buyer_create"), {"name": "Muster AG", "country": "CH", "type": "business"}, follow=True
        ).redirect_chain[-1][0]
        buyer_url = response

        deleted = self.client.post(f"{buyer_url}delete/", {"name": "Muster AG"})

        assert deleted["Location"] == reverse("buyer_list")
        assert said(deleted) == ["Muster AG deleted."]

    def test_a_party_is_deleted_only_with_its_name_typed(self) -> None:
        """As a contract is: the dialog asks for the name, and a post without it, or with another,
        is refused on the party's page, the party kept. Any case does."""
        buyer_url = self.client.post(
            reverse("buyer_create"), {"name": "Muster AG", "country": "CH", "type": "business"}, follow=True
        ).redirect_chain[-1][0]
        page = self.client.get(buyer_url).content.decode()

        assert 'data-expected="Muster AG"' in page
        assert 'data-opens="delete-dialog"' in page
        for typed in ({}, {"name": "Muster"}):
            refused_at = self.client.post(f"{buyer_url}delete/", typed)
            assert refused_at["Location"] == buyer_url
            assert said(refused_at) == ["Not deleted: type the buyer's name to delete it."]
        assert self.client.post(f"{buyer_url}delete/", {"name": "muster ag"})["Location"] == reverse("buyer_list")

    def test_a_contract_created_opens_its_calendar_with_a_green_notice(self) -> None:
        """What to do first, at the top of the page, until closed; no toast beside it."""
        response = self.client.post(
            reverse("contract_create"),
            {"name": "Acme", "start_date": "2026-01-01", "end_date": "2026-12-31", **chosen_parties(self.user)},
            follow=True,
        )

        page = response.content.decode()
        assert re.search(
            r'<div class="notice notice-success [^"]*" role="status">\s*'
            r"<p>Contract created.</p>"
            r"\s*<button[^>]*data-dismisses",
            page,
        )
        assert 'class="toast ' not in page.split('<div id="toasts"')[1].split("<template")[0]

    def test_a_contract_in_hours_gets_the_same_notice(self) -> None:
        """The calendar it opens on shows what to do there, in hours as in days."""
        response = self.client.post(
            reverse("contract_create"),
            {
                "name": "Acme",
                "unit": TimeUnit.HOUR,
                "start_date": "2026-01-01",
                "end_date": "2026-12-31",
                **chosen_parties(self.user),
            },
        )

        assert said(response) == ["Contract created."]

    def test_a_contract_saved_says_so_in_a_toast(self) -> None:
        contract = make_contract(self.user, name="Acme", start_date=START, end_date=END)

        response = self.client.post(
            reverse("contract_settings", kwargs={"pk": contract.pk}),
            {
                "name": "Acme",
                "start_date": "2026-01-01",
                "end_date": "2026-12-31",
                "seller": str(contract.seller.pk),
                "buyer": str(contract.buyer.pk),
            },
        )

        assert response["Location"] == reverse("calendar", kwargs={"pk": contract.pk})
        assert said(response) == ["Contract saved."]

    def test_a_contract_deleted_says_so_in_a_toast_on_the_list(self) -> None:
        contract = make_contract(self.user, name="Acme", start_date=START, end_date=END)

        response = self.client.post(reverse("contract_delete", kwargs={"pk": contract.pk}), {"name": "Acme"})

        assert response["Location"] == reverse("contract_list")
        assert said(response) == ["Acme deleted."]
        assert not Contract.objects.exists()


class RefusedTests(TestCase):
    def setUp(self) -> None:
        self.user = User.objects.create_user(username="op", password="pw")
        self.client.force_login(self.user)

    def test_it_goes_back_to_the_page_with_a_red_notice_at_its_top(self) -> None:
        """Until closed or left: it never fades, and it is said once, not again as a toast."""
        contract = make_contract(self.user, name="Acme", start_date=START, end_date=END)
        edit_url = reverse("contract_settings", kwargs={"pk": contract.pk})

        response = self.client.post(reverse("contract_delete", kwargs={"pk": contract.pk}), {"name": "Acme Corp"})

        assert refused(response, to=edit_url) == "Not deleted: type the contract's name to delete it."
        page = self.client.get(edit_url).content.decode()
        assert re.search(
            r'<div class="notice notice-error [^"]*" role="alert">\s*'
            r"<p>Not deleted: type the contract&#x27;s name to delete it.</p>\s*"
            r'<button type="button" class="icon-button" aria-label="Dismiss" data-dismisses>',
            page,
        )
        assert "toast-error" not in page.split('<div id="toasts"')[1].split("<template")[0]
        assert "Not deleted" not in self.client.get(edit_url).content.decode()

    def test_a_field_it_is_about_is_in_error_on_the_page_it_goes_back_to(self) -> None:
        """A date in a step: the field outlined with its message under it, no notice."""
        seller = make_seller(self.user, "PL")
        seller.nip = "5206611611"
        seller.invoicing_enabled = True
        seller.taxes_enabled = True
        seller.business_started_on = datetime.date(2020, 1, 1)
        seller.save()
        year_url = reverse("tax_return_list", kwargs={"pk": seller.pk, "year": 2025})

        response = self.client.post(
            reverse("tax_return_record", kwargs={"pk": seller.pk, "year": 2025}), {"filed_on": "last April"}
        )

        assert refused(response, to=year_url, field="filed_on") == "Enter a valid date."
        page = self.client.get(year_url).content.decode()
        field = re.search(r'<input[^>]*\sid="filed_on"[^>]*>', page, re.DOTALL)
        assert field is not None
        assert 'aria-invalid="true"' in field.group()
        assert '<p class="field-error" id="filed_on-error">' in page
        assert "notice-error" not in page

    def test_a_page_with_no_place_for_notices_still_says_it(self) -> None:
        """As a red toast, kept until closed."""
        request = RequestFactory().get("/")
        request.user = self.user
        request.session = self.client.session
        request._messages = default_storage(request)  # ty: ignore[missing-attribute]
        messages.error(request, "Not deleted: it is on a contract.")

        page = Template(WITHOUT_NOTICES).render(RequestContext(request))

        assert re.search(
            r'<div class="toast toast-error" role="alert"><svg[^>]*>.*?</svg>'
            r"<span>Not deleted: it is on a contract.</span>"
            r'<button type="button" class="icon-button" aria-label="Close" data-dismisses>',
            page,
            re.DOTALL,
        )

    def test_a_change_saved_as_it_is_made_is_answered_for_a_red_toast(self) -> None:
        """Plain text, which static/js/feedback.js shows; the day is left as it was."""
        contract = make_contract(self.user, name="Acme", unit=TimeUnit.HOUR, start_date=START, end_date=END)

        response = self.client.post(
            reverse("toggle_day", kwargs={"pk": contract.pk, "date": "2026-03-02"}), HTTP_HX_REQUEST="true"
        )

        assert response.status_code == 409
        assert response["Content-Type"] == "text/plain; charset=utf-8"
        assert response.content.decode() == "Not saved: Acme is tracked in hours."


class KeptValuesTests(TestCase):
    """A form refused comes back holding what was submitted, an emptied field included."""

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="op", password="pw")
        self.client.force_login(self.user)

    def test_a_field_emptied_stays_empty(self) -> None:
        """Rather than the stored value coming back, to be saved again unnoticed."""
        seller = make_seller(self.user)
        seller.email = "old@example.com"
        seller.save()

        response = self.client.post(
            reverse("seller_edit", kwargs={"pk": seller.pk}), {"name": "", "country": "NL", "email": ""}
        )

        page = response.content.decode()
        assert response.context["errors"] == {"name": "Enter a name."}
        assert "old@example.com" not in page

    def test_a_field_not_sent_keeps_what_is_stored(self) -> None:
        """A field hidden, so disabled and not sent, is one the server keeps as stored."""
        seller = make_seller(self.user, "PL")
        seller.nip = "5206611611"
        seller.save()

        response = self.client.post(reverse("seller_edit", kwargs={"pk": seller.pk}), {"name": "", "country": "PL"})

        assert 'value="5206611611"' in response.content.decode()

    def test_a_contract_dated_with_spaces_around_is_saved(self) -> None:
        """The dates are read as they were checked."""
        response = self.client.post(
            reverse("contract_create"),
            {"name": "Acme", "start_date": " 2026-01-01", "end_date": "2026-12-31 ", **chosen_parties(self.user)},
        )

        contract = Contract.objects.get()
        assert response["Location"] == reverse("calendar", kwargs={"pk": contract.pk})
        assert (contract.start_date, contract.end_date) == (START, END)

    def test_a_rate_is_listed_before_its_currency(self) -> None:
        """As the two stand on the form."""
        response = self.client.post(
            reverse("contract_create"),
            {
                "name": "Acme",
                "start_date": "2026-01-01",
                "end_date": "2026-12-31",
                "invoicing_enabled": "1",
                "rate": "0",
                **chosen_parties(self.user),
            },
        )

        assert list(response.context["errors"]) == ["rate", "currency"]


class RefusedFormValuesTests(TestCase):
    """A form an action refused comes back holding what was typed, under its message."""

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="op", password="pw")
        self.client.force_login(self.user)
        give_admin_access(self.client, self.user)

    def test_every_field_of_the_form_is_as_it_was_typed(self) -> None:
        """Not only the one in error: the others typed with it are what is being saved."""
        url = reverse("contribution_bases", kwargs={"year": 2026})

        response = self.client.post(
            reverse("social_bases_record", kwargs={"year": 2026}),
            {"minimum_wage": "4806.00", "minimum_wage_from_july": "4900.00", "forecast_wage": "nine thousand"},
        )

        assert refused(response, to=url, field="forecast_wage")
        page = self.client.get(url).content.decode()
        for typed in ("4806.00", "4900.00", "nine thousand"):
            assert f'value="{typed}"' in page, typed
        assert "nine thousand" not in self.client.get(url).content.decode()

    def test_a_field_the_page_does_not_draw_is_said_as_a_toast(self) -> None:
        """Say a second tab made the form unnecessary: the message is not lost with it."""
        request = RequestFactory().get("/")
        request.user = self.user
        request.session = self.client.session
        request._messages = default_storage(request)  # ty: ignore[missing-attribute]
        feedback.refuse(request, "Enter a valid date.", "/", field="paid_on")

        page = Template(WITHOUT_NOTICES).render(RequestContext(request))

        assert re.search(
            r'<div class="toast toast-error" role="alert"><svg[^>]*>.*?</svg><span>Enter a valid date.</span>',
            page,
            re.DOTALL,
        )


class RefusalBoundToItsPageTests(TestCase):
    def test_a_refusal_for_another_page_is_a_toast_even_where_its_field_is_drawn(self) -> None:
        """This page draws a field of the same id with a message of its own; the other page's
        refusal is not taken for it, and is said at the foot."""
        request = RequestFactory().get("/sellers/")
        request.user = User.objects.create_user(username="op", password="pw")
        request.session = self.client.session
        request._messages = default_storage(request)  # ty: ignore[missing-attribute]
        feedback.refuse(request, "Enter a date up to today.", "/filings/", field="filed_on")

        page = Template('{% load feedback %}{% field_error "filed_on" %}{% include "wad/_toasts.html" %}').render(
            RequestContext(request, {"errors": {"filed_on": "Enter a valid date."}})
        )

        assert "<span>Enter a valid date.</span></p>" in page
        assert re.search(
            r'<div class="toast toast-error" role="alert"><svg[^>]*>.*?</svg><span>Enter a date up to today.</span>',
            page,
            re.DOTALL,
        )


class NotDoneTests(PlainTestCase):
    def test_the_reason_loses_its_capital(self) -> None:
        assert feedback.not_done("recorded", "This invoice is a draft.") == "Not recorded: this invoice is a draft."

    def test_a_name_in_capitals_keeps_them(self) -> None:
        assert feedback.not_done("issued", "KSeF is down.") == "Not issued: KSeF is down."
        assert feedback.not_done("produced", "NIP missing.") == "Not produced: NIP missing."


class ListedTests(PlainTestCase):
    def test_one_item_is_named_alone(self) -> None:
        assert feedback.listed(["NIP"]) == "NIP"

    def test_the_last_of_several_follows_and(self) -> None:
        assert feedback.listed(["NIP", "REGON", "PESEL"]) == "NIP, REGON and PESEL"


class HtmxMessagesTests(TestCase):
    """An htmx answer is swapped into the page, so what it said rides back on it as toasts."""

    def setUp(self) -> None:
        self.factory = RequestFactory()

    def _answer(self, view_response: HttpResponse, **headers: str) -> HttpResponse:
        request = self.factory.post("/", headers=headers)
        request.session = Client().session
        request._messages = default_storage(request)  # ty: ignore[missing-attribute]

        def view(request: HttpRequest) -> HttpResponse:
            feedback.toast(request, "Seller saved.")
            messages.error(request, "Not saved.")
            return view_response

        return HtmxMessagesMiddleware(view)(request)

    def test_they_ride_back_in_hx_trigger(self) -> None:
        response = self._answer(HttpResponse(), HX_Request="true")

        assert json.loads(response["HX-Trigger"]) == {
            "wad:messages": [{"kind": "done", "text": "Seller saved."}, {"kind": "error", "text": "Not saved."}]
        }

    def test_an_answer_sending_the_browser_on_leaves_them_for_the_page_it_goes_to(self) -> None:
        redirect = HttpResponse(status=204)
        redirect["HX-Redirect"] = "/sellers/"

        assert not self._answer(redirect, HX_Request="true").has_header("HX-Trigger")

    def test_a_page_is_left_to_show_them_itself(self) -> None:
        assert not self._answer(HttpResponse()).has_header("HX-Trigger")


@override_settings(DEBUG=False)
class UnshownPageTests(TestCase):
    def test_a_page_that_is_not_there(self) -> None:
        user = User.objects.create_user(username="op", password="pw")
        self.client.force_login(user)

        response = self.client.get("/no-such-page/")

        self.assertContains(response, "Page not found", status_code=404)
        self.assertContains(
            response, f'href="{reverse("index")}" class="btn btn-secondary mt-4">Go to the dashboard', status_code=404
        )
        self.assertContains(response, 'id="sidebar"', status_code=404)

    def test_a_page_that_is_not_there_leads_a_visitor_to_log_in(self) -> None:
        """For a visitor the dashboard's address sends them to log in, so the way on goes there."""
        response = self.client.get("/no-such-page/")

        self.assertContains(
            response, f'href="{reverse("account_login")}" class="btn btn-secondary mt-4">Log in', status_code=404
        )
        self.assertNotContains(response, "Go to the dashboard", status_code=404)

    def test_a_page_gone_wrong_is_drawn_with_nothing_but_itself(self) -> None:
        page = render_to_string("500.html")

        assert "Something went wrong" in page
        assert "Try again in a moment." in page
        assert "write to" not in page
        assert "Go to the dashboard" in page

    @override_settings(SUPPORT_EMAIL="help@example.com")
    def test_a_page_gone_wrong_names_the_address_to_write_to(self) -> None:
        assert "If it keeps happening, write to help@example.com." in render_to_string("500.html")

    def test_a_form_whose_session_has_gone(self) -> None:
        client = Client(enforce_csrf_checks=True)
        client.force_login(User.objects.create_user(username="op", password="pw"))

        response = client.post(reverse("seller_create"), {"name": "Sarniecki Software", "country": "NL"})

        self.assertContains(response, "Page expired", status_code=403)
        self.assertContains(response, "Go back, reload the page and try again.", status_code=403)
        self.assertNotContains(response, "Go to the dashboard", status_code=403)


class AllauthMessageTests(TestCase):
    """allauth's own messages, kept and reworded (templates/account/messages, mfa/messages)."""

    def test_each_says_it_as_the_rest_of_the_application_does(self) -> None:
        for template, context, text in (
            ("account/messages/password_changed.txt", {}, "Password changed."),
            ("account/messages/password_set.txt", {}, "Password set."),
            ("account/messages/email_confirmed.txt", {"email": "a@example.com"}, "a@example.com confirmed."),
            ("mfa/messages/totp_activated.txt", {}, "Two-factor authentication is on."),
            ("mfa/messages/totp_deactivated.txt", {}, "Two-factor authentication is off."),
            ("mfa/messages/totp_deactivated.txt", {"two_factor_on": True}, "Authenticator app removed."),
            ("mfa/messages/webauthn_added.txt", {}, "Security key added."),
            ("mfa/messages/webauthn_removed.txt", {}, "Two-factor authentication is off."),
            ("mfa/messages/webauthn_removed.txt", {"two_factor_on": True}, "Security key removed."),
            ("mfa/messages/recovery_codes_generated.txt", {}, "New recovery codes generated."),
            ("account/messages/logged_in.txt", {}, "Logged in."),
            ("account/messages/logged_out.txt", {}, "Logged out."),
        ):
            with self.subTest(template=template):
                assert render_to_string(template, context).strip() == text

    def test_a_password_changed_goes_to_settings_with_a_toast(self) -> None:
        user = User.objects.create_user(username="op", email="op@example.com", password="Old-pass-for-it-1")
        EmailAddress.objects.create(user=user, email=user.email, primary=True, verified=True)
        keys.create(user, "Old-pass-for-it-1")
        self.client.post(reverse("account_login"), {"login": "op@example.com", "password": "Old-pass-for-it-1"})

        response = self.client.post(
            reverse("account_change_password"),
            {"oldpassword": "Old-pass-for-it-1", "password1": "New-pass-for-it-2"},
        )

        assert response["Location"] == reverse("settings")
        assert said(response) == ["Password changed."]
        user.refresh_from_db()
        assert user.check_password("New-pass-for-it-2")

    def test_a_login_refused_says_so_at_the_forms_head(self) -> None:
        User.objects.create_user(username="op", email="op@example.com", password="Old-pass-for-it-1")

        response = self.client.post(reverse("account_login"), {"login": "op@example.com", "password": "wrong"})

        page = response.content.decode()
        summary = re.search(r'<div class="notice notice-error error-summary[^"]*"[^>]*>(.*?)</div>', page, re.DOTALL)
        assert summary is not None
        assert "Wrong email or password." in summary.group(1)

    def test_a_field_left_empty_says_what_to_enter(self) -> None:
        """In the application's words, under the field and at the form's head, where Django's own
        would say only that the field is required."""
        page = self.client.post(reverse("account_login"), {"login": "", "password": ""}).content.decode()

        for field, message in (("id_login", "Enter your email."), ("id_password", "Enter your password.")):
            with self.subTest(field=field):
                assert f'<a href="#{field}" data-focuses>{message}</a>' in page
                assert re.search(rf'<p class="field-error" id="{field}-error">.*?{message}', page, re.DOTALL)
        assert "This field is required." not in page

    def test_a_password_refused_says_what_it_needs(self) -> None:
        """Django's checks on a new password, said as the rest of the application says things."""
        user = User.objects.create_user(username="op", email="op@example.com", password="Old-pass-for-it-1")
        EmailAddress.objects.create(user=user, email=user.email, primary=True, verified=True)
        keys.create(user, "Old-pass-for-it-1")
        self.client.post(reverse("account_login"), {"login": "op@example.com", "password": "Old-pass-for-it-1"})

        for password, message in (
            ("short1", "Password must be at least 8 characters."),
            ("password", "Password is too common."),
            ("4815162342", "Password must not be only digits."),
        ):
            with self.subTest(password=password):
                response = self.client.post(
                    reverse("account_change_password"), {"oldpassword": "Old-pass-for-it-1", "password1": password}
                )

                self.assertContains(response, message)

    def test_a_wrong_current_password_says_so(self) -> None:
        user = User.objects.create_user(username="op", email="op@example.com", password="Old-pass-for-it-1")
        EmailAddress.objects.create(user=user, email=user.email, primary=True, verified=True)
        keys.create(user, "Old-pass-for-it-1")
        self.client.post(reverse("account_login"), {"login": "op@example.com", "password": "Old-pass-for-it-1"})

        response = self.client.post(
            reverse("account_change_password"), {"oldpassword": "wrong", "password1": "New-pass-for-it-2"}
        )

        self.assertContains(response, "Wrong password.")


class ConventionTests(PlainTestCase):
    """Checked against the sources, so a page no test renders is covered too."""

    def test_every_form_leaves_the_checking_to_the_server(self) -> None:
        """But the invoice's, whose preview is drawn in the browser from what it holds."""
        unchecked = [
            f"{template_name(path)}: {tag.splitlines()[0]}"
            for path in template_files()
            for tag in re.findall(r"<form\b[^>]*>", path.read_text(), re.DOTALL)
            if "novalidate" not in tag and 'id="invoice-form"' not in tag
        ]

        assert not unchecked, unchecked

    def test_every_page_with_something_to_refuse_says_it_after_its_heading(self) -> None:
        """A page whose actions are refused back onto it, or that a form or action ends on."""
        without = [
            name
            for name in (
                "buyers",
                "calendar",
                "contract_form",
                "contracts",
                "contribution_bases",
                "correction",
                "dashboard",
                "ewidencja",
                "filings",
                "invoice_detail",
                "invoices",
                "month",
                "obligations",
                "party_form",
                "purchase_form",
                "purchase_list",
                "sellers",
                "settings",
                "setup",
            )
            if "wad/_notices.html" not in (TEMPLATE_DIR / "wad" / f"{name}.html").read_text()
        ]

        assert not without, without
