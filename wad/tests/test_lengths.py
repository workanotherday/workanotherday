"""No form keeps a text longer than its column states, which SQLite itself would not refuse."""

from __future__ import annotations

import datetime

from django.db import models
from django.urls import reverse

from wad import lengths, parties
from wad.models import Buyer, Contract, Invoice, InvoiceLine, Seller
from wad.tests.factories import chosen_parties, draft_form, make_contract, store_invoice
from wad.tests.test_parties import SellerFormTestCase
from wad.tests.test_setup import SETUP, SetupTestCase


def _texts(model: type[models.Model]) -> list[str]:
    """The text columns of a model, but for those whose value is one of a list's."""
    return [
        field.name
        for field in model._meta.concrete_fields
        if isinstance(field, models.CharField | models.TextField) and not field.choices
    ]


def _too_long(model: type[models.Model], name: str) -> str:
    return "9" * (lengths.longest(model, name) + 1)


def _assert_within(model: type[models.Model]) -> None:
    """Nothing stored is longer than its column states."""
    for name in _texts(model):
        for value in model.objects.values_list(name, flat=True):
            assert len(value) <= lengths.longest(model, name), name


class PartyTests(SellerFormTestCase):
    def test_no_text_of_a_seller_is_stored_too_long(self) -> None:
        for name in _texts(Seller):
            with self.subTest(name):
                self._post(reverse("seller_create"), **{name: _too_long(Seller, name)})

                _assert_within(Seller)

    def test_no_text_of_a_buyer_is_stored_too_long(self) -> None:
        for name in _texts(Buyer):
            with self.subTest(name):
                self._post(reverse("buyer_create"), nip="", **{"country": "CH", name: _too_long(Buyer, name)})

                _assert_within(Buyer)

    def test_a_text_too_long_is_refused_under_its_field(self) -> None:
        for name in ("name", "address", "tax_ids", "first_name", "last_name", "residence_building", "residence_unit"):
            with self.subTest(name):
                response = self._post(reverse("seller_create"), **{name: _too_long(Seller, name)})

                self.assertContains(response, f'id="{name}-error"')
                self.assertContains(response, f"Enter at most {lengths.longest(Seller, name)} characters.")

    def test_a_ksef_token_too_long_is_refused(self) -> None:
        response = self._post(reverse("seller_create"), ksef_token="9" * (parties.KSEF_TOKEN_LENGTH + 1))

        self.assertContains(response, f"Enter at most {parties.KSEF_TOKEN_LENGTH} characters.")
        self.assertNotContains(response, "Enter the token again.")
        assert not Seller.objects.exists()

    def test_a_pkd_code_sent_many_times_is_kept_once(self) -> None:
        self._post(reverse("seller_create"), pkd_codes="62.01.Z " * 1000, pkd_version="2007")

        assert Seller.objects.get().pkd_codes == ["62.01.Z"]


class SetupTests(SetupTestCase):
    def test_a_clients_name_longer_than_a_contracts_names_the_contract_in_part(self) -> None:
        name = "A" * lengths.longest(Buyer, "name")

        self.client.post(reverse("setup"), {**SETUP, "buyer-name": name})

        assert Buyer.objects.get().name == name
        _assert_within(Contract)
        assert name.startswith(Contract.objects.get().name)


class ContractTests(SellerFormTestCase):
    def test_a_name_too_long_is_refused(self) -> None:
        response = self.client.post(
            reverse("contract_create"),
            {
                **chosen_parties(self.user, "NL", "CH"),
                "name": _too_long(Contract, "name"),
                "max_working_days": "200",
                "start_date": "2026-01-01",
                "end_date": "2026-12-31",
            },
        )

        self.assertContains(response, "Enter at most 200 characters.")
        assert not Contract.objects.exists()


class DraftTests(SellerFormTestCase):
    def setUp(self) -> None:
        super().setUp()
        contract = make_contract(
            self.user,
            seller_country="NL",
            buyer_country="CH",
            start_date=datetime.date(2026, 1, 1),
            end_date=datetime.date(2026, 12, 31),
        )
        self.draft = store_invoice(contract, month=contract.start_date, currency="EUR")
        self.url = reverse("invoice_edit", kwargs={"pk": self.draft.pk})

    def test_no_text_of_a_draft_is_stored_too_long(self) -> None:
        for name in _texts(Invoice):
            with self.subTest(name):
                self.client.post(self.url, draft_form(self.draft, **{name: _too_long(Invoice, name)}))

                _assert_within(Invoice)

    def test_a_text_too_long_is_refused_under_its_field(self) -> None:
        for name in ("number", "account_holder", "bic", "payment_reference"):
            with self.subTest(name):
                response = self.client.post(self.url, draft_form(self.draft, **{name: _too_long(Invoice, name)}))

                self.assertContains(response, f'id="{name}-error"')
                self.assertContains(response, f"Enter at most {lengths.longest(Invoice, name)} characters.")

    def test_a_lines_description_too_long_is_refused(self) -> None:
        response = self.client.post(
            self.url,
            draft_form(self.draft, description=_too_long(InvoiceLine, "description"), quantity="1", price="1"),
        )

        self.assertContains(response, "Enter at most 512 characters.")
        _assert_within(InvoiceLine)
