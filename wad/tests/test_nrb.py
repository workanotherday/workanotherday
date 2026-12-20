"""The accounts a taxpayer pays its own obligations to.

Every account here is made up, and belongs to a NIP nobody has. The check digits were worked out
apart from the code under test: a derivation checked only against itself would agree with itself
while addressing transfers to nobody.
"""

from __future__ import annotations

import pathlib

from django.contrib.auth.models import User
from django.contrib.staticfiles import finders
from django.test import TestCase
from django.urls import reverse

from wad import nrb
from wad.models import Seller

# The taxpayer these tests are written for, a NIP nobody has, and its tax and contribution
# accounts, spaces and all. The check digits were worked out apart from the code under test, as
# 98 minus the remainder of the rest of the number and 252100 ("PL00") by 97. The same sum gives
# the digits MF's generator and ZUS put on the accounts of real NIPs.
NIP = "5206611611"
MIKRORACHUNEK = "96 1010 0071 2222 5206 6116 1100"
ZUS_ACCOUNT = "06 6000 0002 0260 0152 0661 1611"

# Somebody else, whose NIP nobody has either, and their contribution account, worked out alike.
OTHER_NIP = "6306658995"
OTHER_ZUS_ACCOUNT = "67 6000 0002 0260 0163 0665 8995"

STARTED = "2020-01-01"


class MikrorachunekTests(TestCase):
    """A tax account is a function of the NIP, so this is the function."""

    def test_it_is_the_number_worked_out_for_the_nip(self) -> None:
        assert nrb.formatted(nrb.mikrorachunek(NIP)) == MIKRORACHUNEK

    def test_it_passes_the_check_it_carries(self) -> None:
        """The check digits are the account's own, so a generated number has to satisfy them."""
        for nip in (NIP, OTHER_NIP):
            assert nrb.valid(nrb.mikrorachunek(nip))

    def test_anything_that_is_not_a_nip_generates_nothing(self) -> None:
        """A NIP or none: a number generated from something else, a NIP stored with a wrong check
        digit among them, addresses a stranger, and another script's digit is no digit of an
        account number."""
        for value in (
            "",
            "123",
            "52066116114",
            "5206611612",
            "520661161a",
            "abcdefghij",
            "520661161\u00b2",
            "520661161\uff14",
        ):
            assert nrb.mikrorachunek(value) == ""


class ZusAccountTests(TestCase):
    """The three checks ZUS publishes for a number it is supposed to have issued."""

    def test_an_account_shaped_as_zus_shapes_one_is_accepted(self) -> None:
        for account, nip in ((ZUS_ACCOUNT, NIP), (OTHER_ZUS_ACCOUNT, OTHER_NIP)):
            assert nrb.valid_zus_account(account, nip=nip)

    def test_it_is_the_same_number_however_it_was_written(self) -> None:
        """A payer copying it off a statement has the PL prefix; off a letter, the spaces."""
        for written in (
            "PL06600000020260015206611611",
            "06 6000 0002 0260 0152 0661 1611",
            "pl06 6000000202600152 0661 1611",
        ):
            assert nrb.valid_zus_account(written, nip=NIP)

    def test_another_payers_account_is_refused(self) -> None:
        """Correct in every other way, which is what makes it worth checking the NIP."""
        assert not nrb.valid_zus_account(OTHER_ZUS_ACCOUNT, nip=NIP)

    def test_a_transposed_digit_is_refused(self) -> None:
        assert not nrb.valid_zus_account("06 6000 0002 0260 0150 2661 1611", nip="")

    def test_an_account_that_is_not_a_zus_account_is_refused(self) -> None:
        """The taxpayer's own mikrorachunek: right length, right check digits, wrong recipient.

        The constant is what catches it, and it is what catches a letter demanding
        contributions to an account of its author's choosing.
        """
        assert not nrb.valid_zus_account(nrb.mikrorachunek(NIP), nip=NIP)

    def test_a_number_the_wrong_length_is_refused(self) -> None:
        assert not nrb.valid_zus_account("06 6000 0002 0260 0152 0661 161", nip="")
        assert not nrb.valid_zus_account("06 6000 0002 0260 0152 0661 16110", nip="")

    def test_an_account_is_enterable_before_the_nip_beside_it(self) -> None:
        assert nrb.valid_zus_account(ZUS_ACCOUNT, nip="")


class FormattingTests(TestCase):
    def test_it_is_written_in_fours_after_the_check_digits(self) -> None:
        assert nrb.formatted("06600000020260015206611611") == "06 6000 0002 0260 0152 0661 1611"

    def test_the_prefix_and_the_spaces_it_was_written_with_come_off(self) -> None:
        assert nrb.digits("PL06 6000 0002 0260 0152 0661 1611") == "06600000020260015206611611"

    def test_something_that_is_not_an_account_is_left_as_it_is(self) -> None:
        """A number stored before it was checked is still worth showing to whoever fixes it."""
        assert nrb.formatted("46 6000") == "46 6000"


class SellerAccountTests(TestCase):
    """What the seller holds: the ZUS account entered, the tax account derived from the NIP."""

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="op", password="pw")
        self.client.force_login(self.user)

    def _seller(self, **overrides: object) -> Seller:
        fields: dict[str, object] = {
            "name": "Sarniecki Software",
            "address": "ul. X 1",
            "country": "PL",
            "nip": NIP,
            **overrides,
        }

        return Seller.objects.create(user=self.user, **fields)

    def _post(self, url: str, **overrides: str):  # noqa: ANN202
        data = {
            "name": "Sarniecki Software",
            "address": "ul. X 1",
            "country": "PL",
            "nip": NIP,
            "business_started_on": STARTED,
            "first_month_month": "1",
            "first_month_year": "2020",
            "invoicing_enabled": "1",
            "taxes_enabled": "1",
            **overrides,
        }
        return self.client.post(url, data=data)

    def test_the_tax_account_follows_the_nip(self) -> None:
        """The reason it is not a field: a corrected NIP takes the account with it, where a
        stored copy would keep addressing transfers to the NIP that was mistyped."""
        seller = self._seller()
        assert nrb.formatted(seller.mikrorachunek) == MIKRORACHUNEK

        seller.nip = OTHER_NIP
        account = nrb.digits(seller.mikrorachunek)

        assert OTHER_NIP in account
        assert NIP not in account

    def test_a_taxpayer_without_a_nip_has_no_tax_account(self) -> None:
        assert self._seller(nip="").mikrorachunek == ""

    def test_a_seller_established_elsewhere_has_none_either(self) -> None:
        """A mikrorachunek is Polish, as the NIP it is generated from is."""
        assert self._seller(country="CH").mikrorachunek == ""

    def test_the_zus_account_is_stored_as_its_digits(self) -> None:
        """Entered off a letter or a statement, so one number written two ways is one number."""
        self._post(reverse("seller_create"), zus_account="PL06 6000 0002 0260 0152 0661 1611")

        assert Seller.objects.get().zus_account == "06600000020260015206611611"

    def test_another_payers_zus_account_is_reported(self) -> None:
        response = self._post(reverse("seller_create"), zus_account=OTHER_ZUS_ACCOUNT)

        assert response.context["errors"] == {
            "zus_account": "Enter the ZUS account ZUS gave you: 26 digits, ending with the NIP."
        }
        assert not Seller.objects.exists()

    def test_a_refused_zus_account_is_shown_back_grouped(self) -> None:
        """Written the way the stored one is, so one form does not show a number two ways."""
        response = self._post(reverse("seller_create"), zus_account=nrb.digits(OTHER_ZUS_ACCOUNT))

        self.assertContains(response, f'value="{OTHER_ZUS_ACCOUNT}"')

    def test_a_zus_account_too_short_to_group_is_shown_back_as_typed(self) -> None:
        """Stripped of its spaces it would be a run of digits too long to find the mistake in."""
        typed = "PL06 6000 0002 0260 0152 0661 161"
        response = self._post(reverse("seller_create"), zus_account=typed)

        self.assertContains(response, f'value="{typed}"')

    def test_the_form_groups_the_zus_account_once_it_is_entered(self) -> None:
        """These tests run no JavaScript (wad/tests/browser/ does), so what is checked is that the form
        carries the script that does, static/js/taxpayer.js, shared with the setup wizard."""
        response = self.client.get(reverse("seller_create"))

        self.assertContains(response, "js/taxpayer.")
        script = finders.find("js/taxpayer.js")
        assert isinstance(script, str)
        assert "zusAccount?.addEventListener('change'" in pathlib.Path(script).read_text()

    def test_a_seller_may_exist_before_zus_has_given_it_an_account(self) -> None:
        self._post(reverse("seller_create"))

        assert Seller.objects.get().zus_account == ""

    def test_naming_another_country_drops_it(self) -> None:
        """It goes with the NIP it is checked against, the way the KSeF token does."""
        seller = self._seller(zus_account="06600000020260015206611611")

        self._post(reverse("seller_edit", kwargs={"pk": seller.pk}), country="CH", nip="")
        seller.refresh_from_db()

        assert seller.zus_account == ""

    def test_the_form_shows_the_derived_account_to_copy(self) -> None:
        seller = self._seller()

        response = self.client.get(reverse("seller_edit", kwargs={"pk": seller.pk}))

        self.assertContains(response, MIKRORACHUNEK)
        self.assertContains(response, f'data-copies="{seller.mikrorachunek}" aria-label="Copy the mikrorachunek"')

    def test_a_refused_save_offers_the_account_of_the_nip_it_shows(self) -> None:
        """The NIP field holds what was sent, so the account beside it is that NIP's, not the
        stored one's; a NIP that is not one has none to offer."""
        seller = self._seller()
        other = "1234563218"

        corrected = self._post(reverse("seller_edit", kwargs={"pk": seller.pk}), nip=other, pesel="1")
        mistyped = self._post(reverse("seller_edit", kwargs={"pk": seller.pk}), nip="123", pesel="1")

        self.assertContains(corrected, f'data-copies="{nrb.mikrorachunek(other)}"')
        self.assertNotContains(corrected, MIKRORACHUNEK)
        self.assertContains(mistyped, "Needs a NIP")
        self.assertNotContains(mistyped, "data-copies=")

    def test_a_refused_save_offers_no_account_for_ten_digits_that_are_no_nip(self) -> None:
        """Ten digits the form refuses as a NIP, its check digit wrong among them, are no payment
        destination, and a digit of another script pasted in (a superscript two, a fullwidth four)
        is refused as the rest are rather than saved or failing the page."""
        seller = self._seller()

        for nip, error in (
            ("0000000000", "Check the NIP for a typo."),
            ("5206611612", "Check the NIP for a typo."),
            ("123456321\u00b2", "Enter a valid NIP: 10 digits."),
            ("520661161\uff14", "Enter a valid NIP: 10 digits."),
        ):
            with self.subTest(nip=nip):
                response = self._post(reverse("seller_edit", kwargs={"pk": seller.pk}), nip=nip)

                assert response.status_code == 200
                self.assertContains(response, error)
                self.assertContains(response, "Needs a NIP")
                self.assertNotContains(response, "data-copies=")
