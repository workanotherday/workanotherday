"""A party's identifiers as the forms take them: the NIP, and the PESEL, REGON and nazwa skrócona a DRA states."""

from __future__ import annotations

import datetime
import re
from typing import ClassVar
from unittest import mock

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.urls import reverse

from wad import views
from wad.models import Buyer, Purchase, Seller
from wad.nip import bare_nip, valid_nip
from wad.parties import pesel_born, pesel_of_woman, valid_pesel, valid_regon

NIP = "5206611611"
PESEL = "85031401237"
REGON = "123456785"
STARTED = "2020-01-01"


class NipTests(TestCase):
    def test_a_nip_whose_check_digit_holds_is_valid(self) -> None:
        assert valid_nip(NIP)

    def test_a_typo_breaks_the_check_digit(self) -> None:
        assert not valid_nip("5206611612")

    def test_no_tenth_digit_completes_nine_whose_weighted_sum_leaves_ten(self) -> None:
        """No NIP is issued with such a body, so not even 0, which 10 would be written as, holds."""
        for check in "0123456789":
            assert not valid_nip(f"520661167{check}"), check

    def test_anything_the_invoice_schema_refuses_is_refused(self) -> None:
        assert not valid_nip("520661161")
        assert not valid_nip("52066116110")
        assert not valid_nip("520661161a")
        assert not valid_nip("520-661-16-11")
        # The schema's own pattern: no leading zero, and the second and third digits not both zero.
        assert not valid_nip("0206611614")


class BareNipTests(TestCase):
    def test_the_ways_a_nip_is_written_are_taken_off(self) -> None:
        """Dashes as CEIDG prints it, spaces, and the PL prefix of a VAT number."""
        for written in (NIP, " 5206611611 ", "520-661-16-11", "520 661 16 11", "PL5206611611", "pl 520-661-16-11"):
            assert bare_nip(written) == NIP, written

    def test_what_is_left_is_checked_as_it_is(self) -> None:
        """A letter, a dot or a digit of another script stays, for `valid_nip` to refuse."""
        for written in ("520661161a", "520.661.16.11", "5206611611\uff14", ""):
            assert bare_nip(written) == written, written

    def test_a_prefix_split_by_a_separator_is_no_prefix(self) -> None:
        assert bare_nip("P-L 5206611611") == "PL5206611611"
        assert not valid_nip(bare_nip("P-L 5206611611"))


class PeselTests(TestCase):
    def test_a_pesel_whose_check_digit_holds_is_valid(self) -> None:
        assert valid_pesel(PESEL)

    def test_a_typo_breaks_the_check_digit(self) -> None:
        assert not valid_pesel("85031401238")

    def test_a_check_digit_of_zero_holds(self) -> None:
        """The weighted sum already a multiple of ten leaves 10 - 0, which is written 0."""
        assert valid_pesel("85031400090")

    def test_the_tenth_digit_tells_a_woman_from_a_man(self) -> None:
        """The example of gov.pl's "Czym jest numer PESEL": 810203PPP6K is a woman's."""
        assert pesel_of_woman("81020300060")
        assert not pesel_of_woman(PESEL)

    def test_anything_but_eleven_digits_is_refused(self) -> None:
        assert not valid_pesel("8503140123")
        assert not valid_pesel("850314012370")
        assert not valid_pesel("8503140123a")
        # A fullwidth seven, which would complete the PESEL as an ASCII one.
        assert not valid_pesel("8503140123\uff17")

    def test_its_month_carries_the_century_of_birth(self) -> None:
        """The month as is in the 1900s, 20 more for each century after, and 80 more in the 1800s."""
        assert pesel_born("85031401237") == datetime.date(1985, 3, 14)
        assert pesel_born("05231400000") == datetime.date(2005, 3, 14)
        assert pesel_born("05431400000") == datetime.date(2105, 3, 14)
        assert pesel_born("05631400000") == datetime.date(2205, 3, 14)
        assert pesel_born("85831400000") == datetime.date(1885, 3, 14)

    def test_digits_that_are_no_date_give_none(self) -> None:
        assert pesel_born("85133000000") is None
        assert pesel_born("85023000000") is None
        assert pesel_born("85001400000") is None
        assert pesel_born("85x31400000") is None

    def test_a_pesel_whose_date_of_birth_is_no_date_is_refused(self) -> None:
        """Its check digit holds, but nobody was born on 30 February 1985."""
        assert not valid_pesel("85023000006")


class RegonTests(TestCase):
    def test_a_nine_digit_regon_whose_check_digit_holds_is_valid(self) -> None:
        assert valid_regon(REGON)

    def test_a_typo_breaks_the_check_digit(self) -> None:
        assert not valid_regon("123456784")

    def test_a_fourteen_digit_regon_of_a_local_unit_is_valid(self) -> None:
        assert valid_regon("12345678500010")

    def test_a_local_unit_of_no_valid_entity_is_refused(self) -> None:
        """Its own check digit holds, and the nine-digit REGON it opens with does not."""
        assert not valid_regon("12345678400014")

    def test_anything_but_nine_or_fourteen_digits_is_refused(self) -> None:
        assert not valid_regon("12345678")
        assert not valid_regon("1234567850")
        assert not valid_regon("12345678a")
        # A fullwidth five, which would complete the REGON as an ASCII one.
        assert not valid_regon("12345678\uff15")


class SellerFormTestCase(TestCase):
    def setUp(self) -> None:
        self.user = User.objects.create_user(username="owner")
        self.client.force_login(self.user)

    def _post(self, url: str, **overrides: str | list[str]):  # noqa: ANN202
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


class SellerFormTests(SellerFormTestCase):
    def test_each_hint_is_named_from_its_fields_label(self) -> None:
        """What a screen reader says for the mark is the label as the page writes it."""
        page = self.client.get(reverse("seller_create")).content.decode()

        for name in (
            "About the email address",
            "About other tax numbers",
            "About the KSeF token",
            "About taxes",
            "About the tax office",
        ):
            assert f'aria-label="{name}"' in page, name

    def test_the_payers_identity_is_stored(self) -> None:
        self._post(reverse("seller_create"), pesel=PESEL, regon=REGON, short_name="SARNIECKI SOFTWARE")

        seller = Seller.objects.get()

        assert seller.pesel == PESEL
        assert seller.regon == REGON
        assert seller.short_name == "SARNIECKI SOFTWARE"

    def test_a_seller_may_exist_before_it_files_a_dra(self) -> None:
        """Missing is reported where a DRA is asked for, as a JPK_EWP's identity is."""
        self._post(reverse("seller_create"))

        seller = Seller.objects.get()

        assert (seller.pesel, seller.regon, seller.short_name) == ("", "", "")

    def test_the_pkd_codes_find_my_business_put_in_are_stored(self) -> None:
        """Only what is a PKD code, in a version of PKD there is."""
        self._post(reverse("seller_create"), pkd_codes="6210B  7022Z", pkd_version="2025")

        seller = Seller.objects.get()
        assert (seller.pkd_codes, seller.pkd_version) == (["6210B", "7022Z"], "2025")

        self._post(reverse("seller_edit", args=[seller.pk]), pkd_codes="6210B <b> J", pkd_version="2030")

        seller.refresh_from_db()
        assert (seller.pkd_codes, seller.pkd_version) == (["6210B"], "")

    def test_a_form_that_sends_no_pkd_codes_keeps_those_stored(self) -> None:
        """The form sends none where the lookup is not offered, or with invoicing off, which hides
        the NIP; the night run keeps them too."""
        self._post(reverse("seller_create"))
        seller = Seller.objects.get()
        Seller.objects.filter(pk=seller.pk).update(pkd_codes=["6210B"], pkd_version="2025")

        self._post(reverse("seller_edit", args=[seller.pk]))

        seller.refresh_from_db()
        assert (seller.pkd_codes, seller.pkd_version) == (["6210B"], "2025")

    def test_a_seller_moved_abroad_keeps_no_pkd_codes(self) -> None:
        self._post(reverse("seller_create"), pkd_codes="6210B", pkd_version="2025")
        seller = Seller.objects.get()

        self._post(reverse("seller_edit", args=[seller.pk]), country="DE", nip="", taxes_enabled="")

        seller.refresh_from_db()
        assert (seller.pkd_codes, seller.pkd_version) == ([], "")

    def test_the_form_carries_them_hidden_beside_the_lookup(self) -> None:
        """Hidden, as nobody types them, and only where Find my business is offered."""
        self._post(reverse("seller_create"), pkd_codes="6210B 7022Z", pkd_version="2025")
        url = reverse("seller_edit", args=[Seller.objects.get().pk])

        assert 'name="pkd_codes"' not in self.client.get(url).content.decode()

        with override_settings(CEIDG_API_KEY="made-up-key"):
            page = self.client.get(url).content.decode()

        assert '<input type="hidden" id="pkd_codes" name="pkd_codes" value="6210B 7022Z" data-register>' in page
        assert '<input type="hidden" id="pkd_version" name="pkd_version" value="2025" data-register>' in page

    def test_a_nip_with_a_typo_is_refused(self) -> None:
        """Ten digits whose check digit does not hold are a typo, not a NIP of the wrong length."""
        response = self._post(reverse("seller_create"), nip="5206611612")

        self.assertContains(response, "Check the NIP for a typo.")
        self.assertContains(response, 'value="5206611612"')
        assert not Seller.objects.exists()

    def test_a_nip_of_the_wrong_length_is_refused(self) -> None:
        """Separators or a prefix alone, and a digit of another script, among them."""
        for nip in ("520661161", "52066116110", "520661161a", "5206611611\uff14", "PL", "---", "P-L 5206611611"):
            response = self._post(reverse("seller_create"), nip=nip)

            self.assertContains(response, "Enter a valid NIP: 10 digits.")
            assert not Seller.objects.exists()

    def test_a_nip_written_with_dashes_or_a_pl_prefix_is_stored_bare(self) -> None:
        """As CEIDG and invoices print one, and as a VAT-UE states it."""
        for written in ("520-661-16-11", "PL 5206611611"):
            Seller.objects.all().delete()

            self._post(reverse("seller_create"), nip=written)

            assert Seller.objects.get().nip == NIP, written

    def test_the_nip_field_takes_more_than_ten_characters(self) -> None:
        """A NIP pasted with its dashes is not cut short before it is sent."""
        page = self.client.get(reverse("seller_create")).content.decode()

        nip_field = re.search(r'<input[^>]*\sid="nip"[^>]*>', page)
        assert nip_field is not None
        assert "maxlength" not in nip_field.group()

    def test_a_pesel_with_a_typo_is_refused(self) -> None:
        """Eleven digits whose check digit does not hold are a typo, not a PESEL of the wrong length."""
        response = self._post(reverse("seller_create"), pesel="85031401238")

        self.assertContains(response, "Check the PESEL for a typo.")
        self.assertContains(response, 'value="85031401238"')
        assert not Seller.objects.exists()

    def test_a_date_of_birth_the_pesel_contradicts_is_refused(self) -> None:
        """A filing whose date of birth is not the tax office's is refused (error 414), and the PESEL
        holds the date of birth the office has."""
        response = self._post(reverse("seller_create"), pesel=PESEL, date_of_birth="1985-03-15")

        assert response.context["errors"] == {"date_of_birth": "Doesn't match your PESEL, which says 14 March 1985."}
        assert not Seller.objects.exists()

    def test_a_date_of_birth_the_pesel_holds_is_stored(self) -> None:
        self._post(reverse("seller_create"), pesel=PESEL, date_of_birth="1985-03-14")

        assert Seller.objects.get().date_of_birth == datetime.date(1985, 3, 14)

    def test_a_pesel_whose_date_of_birth_is_no_date_is_refused(self) -> None:
        """Its check digit holds, but nobody was born on 30 February 1985."""
        response = self._post(reverse("seller_create"), pesel="85023000006", date_of_birth="1985-02-28")

        assert response.context["errors"] == {"pesel": "Check the PESEL for a typo."}
        assert not Seller.objects.exists()

    def test_a_pesel_with_a_typo_is_not_compared_with_the_date_of_birth(self) -> None:
        """Its own message says what is wrong with it."""
        response = self._post(reverse("seller_create"), pesel="85031401238", date_of_birth="1990-01-01")

        assert "date_of_birth" not in response.context["errors"]

    def test_a_pesel_of_the_wrong_length_is_refused(self) -> None:
        """A digit of another script is no digit of a PESEL, whatever the check digit comes to."""
        for pesel in ("8503140123", "8503140123a", "8503140123\uff17", "8503140123\uff18"):
            response = self._post(reverse("seller_create"), pesel=pesel)

            self.assertContains(response, "Enter a valid PESEL: 11 digits.")
            assert not Seller.objects.exists()

    def test_a_regon_with_a_typo_is_refused(self) -> None:
        response = self._post(reverse("seller_create"), regon="123456784")

        self.assertContains(response, "Enter a valid REGON: 9 or 14 digits.")
        assert not Seller.objects.exists()

    def test_the_nazwa_skrocona_is_stored_with_its_spacing_tidied(self) -> None:
        """One name typed with a double space is still the one name ZUS holds."""
        self._post(reverse("seller_create"), short_name="  SARNIECKI  SOFTWARE ")

        assert Seller.objects.get().short_name == "SARNIECKI SOFTWARE"

    def test_a_nazwa_skrocona_longer_than_the_dra_takes_is_refused(self) -> None:
        response = self._post(reverse("seller_create"), short_name="X" * 32)

        self.assertContains(response, "Nazwa skrócona must be at most 31 characters.")
        assert not Seller.objects.exists()

    def test_naming_another_country_drops_them(self) -> None:
        """They name a Polish payer to ZUS, the way the NIP names a Polish taxpayer."""
        seller = Seller.objects.create(
            user=self.user,
            name="Sarniecki Software",
            address="ul. X 1",
            country="PL",
            nip=NIP,
            pesel=PESEL,
            regon=REGON,
            short_name="Sarniecki Software",
        )

        self._post(reverse("seller_edit", kwargs={"pk": seller.pk}), country="NL", nip="")
        seller.refresh_from_db()

        assert (seller.pesel, seller.regon, seller.short_name) == ("", "", "")


class VatRegistrationTests(SellerFormTestCase):
    """The VAT choice of the Invoicing card: an active VAT payer, and since when."""

    REGISTERED: ClassVar = {"vat_registered": "1", "vat_registered_from": "2026-10-01", "email": "me@example.com"}

    def test_the_date_is_stored_and_shown(self) -> None:
        self._post(reverse("seller_create"), **self.REGISTERED)
        seller = Seller.objects.get()

        assert seller.vat_registered_from == datetime.date(2026, 10, 1)
        assert seller.keeps_vat

        page = self.client.get(reverse("seller_edit", kwargs={"pk": seller.pk}))
        self.assertContains(
            page, '<button type="button" data-value="1" aria-current="true">Active VAT payer</button>', html=True
        )
        self.assertContains(page, 'value="2026-10-01"')

    def test_not_registered_takes_the_date_off(self) -> None:
        self._post(reverse("seller_create"), **self.REGISTERED)
        seller = Seller.objects.get()

        self._post(reverse("seller_edit", kwargs={"pk": seller.pk}), **{**self.REGISTERED, "vat_registered": ""})
        seller.refresh_from_db()

        assert seller.vat_registered_from is None

    def test_the_date_and_the_email_are_required(self) -> None:
        response = self._post(reverse("seller_create"), vat_registered="1", email="")

        assert response.context["errors"] == {
            "vat_registered_from": "Enter the date.",
            "email": "Enter your email.",
        }

    def test_a_seller_moved_abroad_loses_it(self) -> None:
        self._post(reverse("seller_create"), **self.REGISTERED)
        seller = Seller.objects.get()

        self._post(reverse("seller_edit", kwargs={"pk": seller.pk}), **{**self.REGISTERED, "country": "NL", "nip": ""})
        seller.refresh_from_db()

        assert seller.vat_registered_from is None

    def test_a_registration_is_refused_while_it_leaves_a_purchase_out(self) -> None:
        """Cleared, or moved past the purchase's tax point, with taxes on."""
        self._post(reverse("seller_create"), **self.REGISTERED)
        seller = Seller.objects.get()
        self._purchase(seller)
        url = reverse("seller_edit", kwargs={"pk": seller.pk})

        cleared = self._post(url, **{**self.REGISTERED, "vat_registered": ""})
        moved = self._post(url, **{**self.REGISTERED, "vat_registered_from": "2026-11-01"})

        assert cleared.context["errors"] == {
            "vat_registered": "Choose Active VAT payer, or delete your purchases first."
        }
        assert moved.context["errors"] == {"vat_registered_from": "You have a purchase taxed on 31 October 2026."}

    def test_a_purchase_added_while_the_form_is_saved_is_not_left_out(self) -> None:
        """One committed after the form was checked and before its write lock."""
        self._post(reverse("seller_create"), **self.REGISTERED)
        seller = Seller.objects.get()

        def purchase_added_meanwhile(*_args: object) -> None:
            self._purchase(seller)

        with mock.patch.object(views, "_ready_to_save", side_effect=purchase_added_meanwhile):
            response = self._post(
                reverse("seller_edit", kwargs={"pk": seller.pk}),
                **{**self.REGISTERED, "vat_registered_from": "2026-11-01", "name": "Renamed"},
            )

        assert response.context["errors"] == {"vat_registered_from": "You have a purchase taxed on 31 October 2026."}
        stored = Seller.objects.get()
        assert (stored.name, stored.vat_registered_from) == (seller.name, seller.vat_registered_from)

    @staticmethod
    def _purchase(seller: Seller) -> None:
        """A purchase taxed on 31 October 2026."""
        day = datetime.date(2026, 10, 31)
        Purchase.objects.create(
            seller=seller,
            supplier_name="Cloud Inc.",
            supplier_country="US",
            invoice_number="1",
            invoice_date=day,
            service_end=day,
            amount=10,
            currency="PLN",
            deduct=True,
        )


class InsuredElsewhereTests(SellerFormTestCase):
    """The job or pension beside the business, asked for under the reliefs."""

    JOB: ClassVar = {
        "insured_elsewhere": "job",
        "insured_elsewhere_from": "2025-03-01",
        "insured_elsewhere_until": "2026-09-10",
    }

    def _stored(self) -> tuple[str, datetime.date | None, datetime.date | None]:
        seller = Seller.objects.get()

        return seller.insured_elsewhere, seller.insured_elsewhere_from, seller.insured_elsewhere_until

    def test_it_is_stored_and_shown(self) -> None:
        self._post(reverse("seller_create"), **self.JOB)

        assert self._stored() == ("job", datetime.date(2025, 3, 1), datetime.date(2026, 9, 10))

        page = self.client.get(reverse("seller_edit", args=[Seller.objects.get().pk]))
        self.assertContains(
            page,
            '<option value="job" selected>A job (umowa o pracę) paying at least the minimum wage</option>',
            html=True,
        )
        self.assertContains(page, 'value="2025-03-01"')
        self.assertContains(page, 'value="2026-09-10"')

    def test_the_last_day_may_be_left_open(self) -> None:
        self._post(reverse("seller_create"), **{**self.JOB, "insured_elsewhere_until": ""})

        assert self._stored() == ("job", datetime.date(2025, 3, 1), None)

    def test_unticked_it_is_taken_off(self) -> None:
        """The form then sends none of the three."""
        self._post(reverse("seller_create"), **self.JOB)
        self._post(reverse("seller_edit", args=[Seller.objects.get().pk]))

        assert self._stored() == ("", None, None)

    def test_a_seller_moved_abroad_loses_it(self) -> None:
        self._post(reverse("seller_create"), **self.JOB)
        self._post(reverse("seller_edit", args=[Seller.objects.get().pk]), **{**self.JOB, "country": "NL", "nip": ""})

        assert self._stored() == ("", None, None)

    def test_taxes_turned_off_keep_it(self) -> None:
        self._post(reverse("seller_create"), **self.JOB)
        self.client.post(
            reverse("seller_edit", args=[Seller.objects.get().pk]),
            data={"name": "S", "address": "ul. X 1", "country": "PL", "nip": NIP, "invoicing_enabled": "1"},
        )

        assert not Seller.objects.get().taxes_enabled
        assert self._stored()[0] == "job"

    def test_what_is_wrong_is_refused(self) -> None:
        late = views.today_in_poland().year + 11
        for sent, refused in (
            ({"insured_elsewhere": ""}, {"insured_elsewhere": "Choose a job or a pension."}),
            ({"insured_elsewhere": "zlecenie"}, {"insured_elsewhere": "Choose a job or a pension."}),
            ({"insured_elsewhere_from": ""}, {"insured_elsewhere_from": "Enter the first day."}),
            ({"insured_elsewhere_from": "2025-02-30"}, {"insured_elsewhere_from": "Enter a valid date."}),
            ({"insured_elsewhere_until": "x"}, {"insured_elsewhere_until": "Enter a valid date."}),
            (
                {"insured_elsewhere_until": "2025-02-28"},
                {"insured_elsewhere_until": "Enter 1 March 2025 or later."},
            ),
            ({"insured_elsewhere_until": "9999-12-31"}, {"insured_elsewhere_until": f"Enter a date before {late}."}),
            (
                {"insured_elsewhere_from": "9999-12-31", "insured_elsewhere_until": ""},
                {"insured_elsewhere_from": f"Enter a date before {late}."},
            ),
        ):
            with self.subTest(sent=sent):
                response = self._post(reverse("seller_create"), **{**self.JOB, **sent})

                assert response.context["errors"] == refused
                assert not Seller.objects.exists()

    def test_a_refused_form_shows_what_it_sent(self) -> None:
        response = self._post(reverse("seller_create"), **{**self.JOB, "insured_elsewhere_from": ""})

        self.assertContains(response, 'value="2026-09-10"')
        self.assertContains(
            response,
            '<option value="job" selected>A job (umowa o pracę) paying at least the minimum wage</option>',
            html=True,
        )


class SuspensionTests(SellerFormTestCase):
    """The suspensions of the business, a row each, asked for under the job or pension."""

    TWO: ClassVar = {"suspended_on": ["2026-05-10", "2025-02-01"], "resumed_on": ["", "2025-03-01"]}

    def _stored(self) -> list[tuple[str, str | None]]:
        return [
            (each.suspended_on.isoformat(), each.resumed_on.isoformat() if each.resumed_on else None)
            for each in Seller.objects.get().suspensions.all()
        ]

    def test_they_are_stored_and_shown(self) -> None:
        self._post(reverse("seller_create"), **self.TWO)

        assert self._stored() == [("2025-02-01", "2025-03-01"), ("2026-05-10", None)]

        page = self.client.get(reverse("seller_edit", args=[Seller.objects.get().pk]))
        self.assertContains(page, '<input type="checkbox" id="suspended" class="check" checked>', html=True)
        self.assertContains(page, 'id="suspended_on-2"')
        for day in ("2025-02-01", "2025-03-01", "2026-05-10"):
            self.assertContains(page, f'value="{day}"')

    def test_a_seller_without_one_has_the_box_unticked(self) -> None:
        self._post(reverse("seller_create"))

        assert self._stored() == []
        page = self.client.get(reverse("seller_edit", args=[Seller.objects.get().pk]))
        self.assertContains(page, '<input type="checkbox" id="suspended" class="check">', html=True)

    def test_one_is_changed_and_one_taken_off(self) -> None:
        self._post(reverse("seller_create"), **self.TWO)
        edit = reverse("seller_edit", args=[Seller.objects.get().pk])
        kept = Seller.objects.get().suspensions.get(suspended_on="2026-05-10").pk

        self._post(edit, suspended_on=["2026-05-10"], resumed_on=[""])
        assert self._stored() == [("2026-05-10", None)]
        assert Seller.objects.get().suspensions.get().pk == kept

        self._post(edit, suspended_on=["2026-05-10"], resumed_on=["2026-08-21"])
        assert self._stored() == [("2026-05-10", "2026-08-21")]

        self._post(edit)
        assert self._stored() == []

    def test_a_seller_moved_abroad_loses_them(self) -> None:
        self._post(reverse("seller_create"), **self.TWO)
        self._post(reverse("seller_edit", args=[Seller.objects.get().pk]), **{**self.TWO, "country": "NL", "nip": ""})

        assert self._stored() == []

    def test_taxes_turned_off_keep_them(self) -> None:
        self._post(reverse("seller_create"), **self.TWO)
        self.client.post(
            reverse("seller_edit", args=[Seller.objects.get().pk]),
            data={"name": "S", "address": "ul. X 1", "country": "PL", "nip": NIP, "invoicing_enabled": "1"},
        )

        assert not Seller.objects.get().taxes_enabled
        assert len(self._stored()) == 2

    def test_what_is_wrong_is_refused(self) -> None:
        late = views.today_in_poland().year + 11
        for periods, refused in (
            ([("", "")], {"suspended_on-1": "Enter the first suspended day."}),
            ([("2026-02-30", "x")], dict.fromkeys(("suspended_on-1", "resumed_on-1"), "Enter a valid date.")),
            ([("9999-12-31", "")], {"suspended_on-1": f"Enter a date before {late}."}),
            (
                [("2019-12-31", "")],
                {"suspended_on-1": "Enter 1 January 2020, when the business started, or later."},
            ),
            (
                [("2026-05-10", "2026-06-08")],
                {"resumed_on-1": "Enter 9 June 2026 or later: a suspension lasts at least 30 days."},
            ),
            (
                [("2026-05-10", "2026-05-01")],
                {"resumed_on-1": "Enter 9 June 2026 or later: a suspension lasts at least 30 days."},
            ),
            (
                [("2026-02-01", "2026-02-20")],
                {"resumed_on-1": "Enter 1 March 2026 or later: a suspension lasts at least 28 days."},
            ),
            (
                [("2026-02-01", "2026-03-02")],
                {"resumed_on-1": "Enter 3 March 2026 or later: a suspension lasts at least 30 days."},
            ),
            (
                [("2026-06-20", "2026-09-01"), ("2026-05-01", "2026-06-20")],
                {"suspended_on-1": "Enter a day after 20 June 2026, when the business resumed."},
            ),
            (
                [("2026-05-01", ""), ("2026-07-01", "")],
                {"resumed_on-1": "Enter a day before 1 July 2026, when the next suspension starts."},
            ),
            (
                [("2026-05-01", ""), ("2026-05-01", "2026-07-01")],
                {"suspended_on-2": "Enter another day: two suspensions start on this one."},
            ),
        ):
            with self.subTest(periods=periods):
                sent = {
                    "suspended_on": [first for first, _ in periods],
                    "resumed_on": [last for _, last in periods],
                }
                response = self._post(reverse("seller_create"), **sent)

                assert response.context["errors"] == refused
                assert not Seller.objects.exists()

    def test_the_shortest_ones_are_taken(self) -> None:
        """30 days, and all of a February, however long (art. 23 ust. 1 and 3 Prawo przedsiębiorców). The
        next can start the day after the business resumed."""
        self._post(
            reverse("seller_create"),
            suspended_on=["2026-02-01", "2026-05-10", "2026-06-10", "2024-02-01"],
            resumed_on=["2026-03-01", "2026-06-09", "", "2024-03-01"],
        )

        assert len(self._stored()) == 4

    def test_a_refused_form_shows_what_it_sent(self) -> None:
        response = self._post(reverse("seller_create"), suspended_on=["", "2026-07-01"], resumed_on=["2026-06-09", ""])

        self.assertContains(response, '<input type="checkbox" id="suspended" class="check" checked>', html=True)
        self.assertContains(response, 'value="2026-06-09"')
        self.assertContains(response, 'value="2026-07-01"')
        self.assertContains(response, 'id="suspended_on-1-error"')

    def test_one_changed_in_another_tab_is_not_undone(self) -> None:
        self._post(reverse("seller_create"))
        seller = Seller.objects.get()
        edit = reverse("seller_edit", args=[seller.pk])
        drawn = self.client.get(edit).context["suspensions_drawn"]
        seller.suspensions.create(suspended_on=datetime.date(2026, 5, 10))

        response = self._post(edit, suspensions_drawn=drawn)

        assert response.context["errors"] == {"suspended": views.DATE_MOVED}
        self.assertContains(response, 'value="2026-05-10"')
        assert self._stored() == [("2026-05-10", None)]

        self._post(edit, suspensions_drawn=response.context["suspensions_drawn"])
        assert self._stored() == []


class VatUeRegistrationTests(SellerFormTestCase):
    """The day the taxpayer's VAT-UE registration took effect, kept with the taxes."""

    def test_the_date_is_stored(self) -> None:
        self._post(reverse("seller_create"), vat_ue_registered_from="2026-03-01")

        assert Seller.objects.get().vat_ue_registered_from == datetime.date(2026, 3, 1)

    def test_a_date_that_is_not_one_is_refused(self) -> None:
        response = self._post(reverse("seller_create"), vat_ue_registered_from="2026-02-30")

        self.assertContains(response, "Enter a valid date.")
        assert not Seller.objects.exists()

    def test_a_seller_abroad_keeps_none(self) -> None:
        seller = Seller.objects.create(
            user=self.user,
            name="Sarniecki Software",
            country="PL",
            nip=NIP,
            vat_ue_registered_from=datetime.date(2026, 3, 1),
        )

        self._post(reverse("seller_edit", kwargs={"pk": seller.pk}), country="DE", nip="")

        seller.refresh_from_db()
        assert seller.vat_ue_registered_from is None


class TaxOfficeTests(SellerFormTestCase):
    """The office a JPK_EWP and a PIT-28 go to, chosen by name from PIT-28's list."""

    def test_the_form_offers_the_offices_by_name(self) -> None:
        page = self.client.get(reverse("seller_create")).content.decode()

        assert '<option value="0225" data-note="dolnośląskie" >Urząd Skarbowy Wrocław-Krzyki</option>' in page
        assert page.count("data-note=") == 379

    def test_the_office_chosen_is_stored_by_its_code(self) -> None:
        self._post(reverse("seller_create"), kod_urzedu="0225")

        assert Seller.objects.get().kod_urzedu == "0225"

    def test_the_stored_office_is_chosen_when_the_form_opens(self) -> None:
        seller = Seller.objects.create(
            user=self.user, name="Sarniecki Software", address="ul. X 1", country="PL", nip=NIP, kod_urzedu="0225"
        )

        response = self.client.get(reverse("seller_edit", kwargs={"pk": seller.pk}))

        self.assertContains(response, '<option value="0225" data-note="dolnośląskie" selected>')

    def test_an_office_pit_28_does_not_take_is_refused(self) -> None:
        """A specialised office, which JPK_EWP knows and which takes no PIT: refused here, rather
        than when the year's return is produced."""
        response = self._post(reverse("seller_create"), kod_urzedu="0271")

        self.assertContains(response, "Choose a tax office from the list.")
        assert not Seller.objects.exists()

    def test_four_digits_of_no_office_are_refused(self) -> None:
        response = self._post(reverse("seller_create"), kod_urzedu="9999")

        self.assertContains(response, "Choose a tax office from the list.")
        assert not Seller.objects.exists()

    def test_a_refused_form_keeps_the_office_chosen(self) -> None:
        response = self._post(reverse("seller_create"), kod_urzedu="0225", pesel="85031401238")

        self.assertContains(response, '<option value="0225" data-note="dolnośląskie" selected>')

    def test_none_may_be_chosen_yet(self) -> None:
        """Missing is reported where a JPK_EWP or a PIT-28 is asked for, as the names are."""
        self._post(reverse("seller_create"), kod_urzedu="")

        assert Seller.objects.get().missing_for_jpk == ["first name", "last name", "date of birth", "tax office"]

    def test_an_office_outside_the_home_voivodeship_is_refused(self) -> None:
        """The office is the one for where the taxpayer lives (Ordynacja podatkowa, art. 17)."""
        response = self._post(reverse("seller_create"), kod_urzedu="0225", residence_voivodeship="mazowieckie")

        self.assertContains(response, "Choose an office in your województwo.")
        assert not Seller.objects.exists()

    def test_an_office_inside_the_home_voivodeship_is_stored(self) -> None:
        self._post(reverse("seller_create"), kod_urzedu="0225", residence_voivodeship="dolnośląskie")

        assert Seller.objects.get().kod_urzedu == "0225"

    def test_with_no_home_voivodeship_any_listed_office_is_stored(self) -> None:
        self._post(reverse("seller_create"), kod_urzedu="0225", residence_voivodeship="")

        assert Seller.objects.get().kod_urzedu == "0225"


class HomeAddressTests(SellerFormTestCase):
    """Where the taxpayer lives, which PIT-28 states, in the form's own parts."""

    ADDRESS: ClassVar = {
        "residence_voivodeship": "mazowieckie",
        "residence_county": "M. ST.  WARSZAWA",
        "residence_commune": "M. ST. WARSZAWA",
        "residence_street": "ul. Krucza",
        "residence_building": "149",
        "residence_unit": "7",
        "residence_town": "Warszawa",
        "residence_postcode": "00-522",
    }

    def test_the_form_asks_for_it_with_taxes(self) -> None:
        page = self.client.get(reverse("seller_create")).content.decode()

        assert "Home address" in page
        for field in self.ADDRESS:
            assert f'name="{field}"' in page, field

    def test_the_address_is_stored_with_its_spacing_tidied(self) -> None:
        self._post(reverse("seller_create"), **self.ADDRESS)

        seller = Seller.objects.get()
        assert seller.residence_county == "M. ST. WARSZAWA"
        assert seller.residence_postcode == "00-522"
        assert seller.missing_for_pit28 == ["first name", "last name", "date of birth", "tax office"]

    def test_the_voivodeship_is_chosen_from_the_sixteen(self) -> None:
        page = self.client.get(reverse("seller_create")).content.decode()

        assert page.count('<option value="dolnośląskie" >dolnośląskie</option>') == 1
        for name in ("małopolskie", "łódzkie", "śląskie", "zachodniopomorskie"):
            assert f'<option value="{name}" >{name}</option>' in page, name

    def test_the_stored_voivodeship_is_chosen_when_the_form_opens(self) -> None:
        seller = Seller.objects.create(
            user=self.user,
            name="Sarniecki Software",
            address="ul. X 1",
            country="PL",
            nip=NIP,
            residence_voivodeship="łódzkie",
        )

        response = self.client.get(reverse("seller_edit", kwargs={"pk": seller.pk}))

        self.assertContains(response, '<option value="łódzkie" selected>łódzkie</option>')

    def test_a_voivodeship_off_the_list_is_refused(self) -> None:
        response = self._post(reverse("seller_create"), residence_voivodeship="Mazovia")

        self.assertContains(response, "Choose a województwo from the list.")
        assert not Seller.objects.exists()

    def test_a_powiat_the_register_puts_in_another_voivodeship_is_refused(self) -> None:
        response = self._post(
            reverse("seller_create"), residence_voivodeship="mazowieckie", residence_county="wrocławski"
        )

        self.assertContains(response, "Choose a powiat in your województwo.")
        self.assertContains(response, 'id="residence_county-error"')
        assert not Seller.objects.exists()

    def test_a_gmina_the_register_puts_in_another_powiat_is_refused(self) -> None:
        response = self._post(
            reverse("seller_create"),
            residence_voivodeship="dolnośląskie",
            residence_county="wrocławski",
            residence_commune="Wrocław",
        )

        self.assertContains(response, "Choose a gmina in your powiat.")
        assert not Seller.objects.exists()

    def test_the_register_s_powiat_gmina_town_and_street_are_stored(self) -> None:
        place = {
            "residence_voivodeship": "dolnośląskie",
            "residence_county": "wrocławski",
            "residence_commune": "Długołęka",
            "residence_town": "Mirków",
        }
        self._post(reverse("seller_create"), **place, residence_street="Wrocławska")

        seller = Seller.objects.get()
        assert [getattr(seller, field) for field in place] == list(place.values())

    def test_a_town_and_street_not_in_the_register_are_stored_as_typed(self) -> None:
        """Many villages have no streets in the register, and some addresses are not in it."""
        self._post(
            reverse("seller_create"),
            residence_voivodeship="dolnośląskie",
            residence_county="wrocławski",
            residence_commune="Długołęka",
            residence_town="Nowy Mirków",
            residence_street="Leśna Polana",
        )

        seller = Seller.objects.get()
        assert (seller.residence_town, seller.residence_street) == ("Nowy Mirków", "Leśna Polana")

    def test_each_stored_part_is_the_one_option_its_dropdown_opens_with(self) -> None:
        """The rest come from the server as the list opens, so a part not in the register shows too."""
        seller = Seller.objects.create(
            user=self.user,
            name="Sarniecki Software",
            address="ul. X 1",
            country="PL",
            nip=NIP,
            **{field: value.replace("  ", " ") for field, value in self.ADDRESS.items()},
        )

        page = self.client.get(reverse("seller_edit", kwargs={"pk": seller.pk})).content.decode()

        for field in ("residence_county", "residence_commune", "residence_town", "residence_street"):
            assert f'data-options="{reverse("address_options", args=[field])}"' in page, field
        assert '<option value="M. ST. WARSZAWA" selected>M. ST. WARSZAWA</option>' in page
        assert '<option value="ul. Krucza" selected>ul. Krucza</option>' in page

    def test_a_postcode_not_written_as_poland_writes_one_is_refused(self) -> None:
        response = self._post(reverse("seller_create"), residence_postcode="00522")

        self.assertContains(response, "Enter the postcode as 00-000.")
        assert not Seller.objects.exists()

    def test_an_address_part_longer_than_pit_28_takes_is_refused_at_its_field(self) -> None:
        """Rather than by the return's schema when it is produced, far from the field."""
        response = self._post(reverse("seller_create"), residence_town="W" * 57)

        self.assertContains(response, "Enter at most 56 characters.")
        assert not Seller.objects.exists()

    def test_naming_another_country_drops_it(self) -> None:
        """A taxpayer living elsewhere files no PIT-28 here."""
        seller = Seller.objects.create(
            user=self.user,
            name="Sarniecki Software",
            address="ul. X 1",
            country="PL",
            nip=NIP,
            **{field: value.replace("  ", " ") for field, value in self.ADDRESS.items()},
        )

        self._post(reverse("seller_edit", kwargs={"pk": seller.pk}), country="NL", nip="")
        seller.refresh_from_db()

        assert [getattr(seller, field) for field in self.ADDRESS] == [""] * len(self.ADDRESS)


class BuyerTaxNumberTests(TestCase):
    def setUp(self) -> None:
        self.user = User.objects.create_user(username="owner")
        self.client.force_login(self.user)

    def test_a_polish_buyers_nip_with_a_typo_is_refused(self) -> None:
        """The invoice prints a Polish buyer's tax number as its NIP."""
        response = self.client.post(
            reverse("buyer_create"), {"name": "Modrzewiak IT", "country": "PL", "tax_id": "5206611612"}
        )

        self.assertContains(response, "Check the NIP for a typo.")
        self.assertContains(response, 'id="tax_id-error"')
        assert not Buyer.objects.exists()

    def test_a_polish_buyers_nip_is_stored(self) -> None:
        self.client.post(reverse("buyer_create"), {"name": "Modrzewiak IT", "country": "PL", "tax_id": NIP})

        assert Buyer.objects.get().tax_id == NIP

    def test_a_polish_buyers_nip_of_separators_alone_is_refused(self) -> None:
        """Rather than taken for no NIP, which would clear the one stored."""
        buyer = Buyer.objects.create(user=self.user, name="Modrzewiak IT", country="PL", tax_id=NIP)

        for written in ("PL", "---"):
            response = self.client.post(
                reverse("buyer_edit", kwargs={"pk": buyer.pk}),
                {"name": "Modrzewiak IT", "country": "PL", "tax_id": written},
            )

            self.assertContains(response, "Enter a valid NIP: 10 digits.")
            buyer.refresh_from_db()
            assert buyer.tax_id == NIP

    def test_a_polish_buyers_nip_written_with_dashes_or_a_pl_prefix_is_stored_bare(self) -> None:
        """The invoice states the NIP alone, which is what the schema takes."""
        self.client.post(
            reverse("buyer_create"), {"name": "Modrzewiak IT", "country": "PL", "tax_id": "PL 520-661-16-11"}
        )

        assert Buyer.objects.get().tax_id == NIP

    def test_a_buyer_elsewhere_has_its_tax_number_taken_as_written(self) -> None:
        """Whatever its own country issues, which is not a NIP."""
        self.client.post(reverse("buyer_create"), {"name": "Muster AG", "country": "CH", "tax_id": "CHE-123.456.788"})

        assert Buyer.objects.get().tax_id == "CHE-123.456.788"
