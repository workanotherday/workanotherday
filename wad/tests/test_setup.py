"""The setup wizard: a new account's business, its first client and the contract with them, saved
once at Create, and where an account with no seller yet is sent."""

from __future__ import annotations

import datetime
import decimal
import pathlib
import re
import tempfile
from unittest import mock

import lxml.html
from django.conf import settings
from django.contrib.auth.models import User
from django.contrib.staticfiles import finders
from django.test import TestCase, override_settings
from django.urls import reverse

from wad import addons, keys, parties, views
from wad.calendar_utils import today_in_poland
from wad.contract_reading import Found
from wad.fakes import ceidg as fake_ceidg
from wad.models import Buyer, Contract, Seller
from wad.tests.clock import today_is
from wad.tests.contract_pdfs import CONTRACT, ReadsContracts
from wad.tests.factories import log_in, make_seller
from wad.tests.pages import said

D = decimal.Decimal

# What the wizard sends for a Polish business that invoices, a client in Switzerland and a contract
# in days: the seller's fields as its own form names them, the client's after `buyer-`, the
# contract's as the contract form names them.
SETUP = {
    "country": "PL",
    "jdg": "yes",
    "nip": "5206611611",
    "name": "Jan Kowalski",
    "address": "ul. Prosta 1\n00-001 Warszawa",
    "invoicing_enabled": "1",
    "email": "jan@example.com",
    "buyer-name": "Alderpine Systems",
    "buyer-country": "CH",
    "buyer-type": "business",
    "buyer-email": "ap@alderpine.example",
    "start_date": "2026-01-01",
    "end_date": "2026-12-31",
    "unit": "day",
    "max_working_days": "220",
    "rate": "700",
    "currency": "CHF",
}


# What the tax steps add for a Polish JDG keeping its taxes here: who the owner is and when the
# business started on Business, then Taxes, About you and ZUS, and the contract's ryczałt rate.
TAXES = {
    "regon": "123456785",
    "first_name": "Jan",
    "last_name": "Kowalski",
    "business_started_on": "2025-06-01",
    "taxes_enabled": "1",
    "tax_form": "ryczalt",
    "first_month_month": "1",
    "first_month_year": "2026",
    "date_of_birth": "1990-03-14",
    "pesel": "90031412341",
    "residence_voivodeship": "mazowieckie",
    "residence_town": "Warszawa",
    "residence_postcode": "00-001",
    "kod_urzedu": "1435",
    "short_name": "KOWALSKI",
    "zus_account": "06 6000 0002 0260 0152 0661 1611",
    "reliefs_excluded": "no",
    "ulga_na_start": "on",
    "preferential_contributions": "on",
    "chorobowe": "1",
    "ryczalt_rate": "8.50",
}


class SetupTestCase(TestCase):
    def setUp(self) -> None:
        self.user = User.objects.create_user(username="new")
        self.client.force_login(self.user)

    def _create(self, **changes: str | list[str] | None):  # noqa: ANN202
        """Create with SETUP as changed, a field changed to None left out."""
        data = {field: value for field, value in {**SETUP, **changes}.items() if value is not None}

        return self.client.post(reverse("setup"), data)


class RoutingTests(SetupTestCase):
    def test_an_account_with_no_seller_lands_on_it(self) -> None:
        self.assertRedirects(self.client.get(reverse("index")), reverse("setup"))

    def test_a_new_contract_with_no_seller_sets_up_first(self) -> None:
        self.assertRedirects(self.client.get(reverse("contract_create")), reverse("setup"))

    def test_an_account_with_a_seller_never_sees_it(self) -> None:
        """Its contract form offers the seller, and adds the rest in its dialogs."""
        make_seller(self.user, "PL")

        self.assertRedirects(self.client.get(reverse("setup")), reverse("index"))
        self.assertRedirects(self.client.post(reverse("setup"), SETUP), reverse("index"))
        self.assertTemplateUsed(self.client.get(reverse("contract_create")), "wad/contract_form.html")
        assert Seller.objects.count() == 1


class FormTests(SetupTestCase):
    def test_the_parties_are_asked_for_as_their_own_forms_ask(self) -> None:
        """The seller's fields by its own names, the client's after `buyer-`, and no contract name."""
        response = self.client.get(reverse("setup"))

        self.assertTemplateUsed(response, "wad/setup.html")
        for field in ("country", "nip", "name", "address", "email", "ksef_token", "invoicing_enabled", "tax_ids"):
            self.assertContains(response, f'name="{field}"')
        for field in ("buyer-name", "buyer-country", "buyer-address", "buyer-tax_id", "buyer-email"):
            self.assertContains(response, f'name="{field}"')
        self.assertContains(response, 'name="name"', count=1)

    def test_the_tax_steps_ask_as_the_seller_form_asks(self) -> None:
        """Each field the seller form shares with them, by the seller form's own name, and the
        contract's ryczałt rate as the contract form lists the rates, 12% chosen to start with."""
        response = self.client.get(reverse("setup"))

        for field in TAXES.keys() - {"tax_form"}:
            self.assertContains(response, f'name="{field}"')
        self.assertContains(response, '<option value="12.00" selected>12% · IT services</option>', html=True)
        self.assertContains(
            response,
            '<button type="button" aria-disabled="true">Skala<span class="soon">Soon</span></button>',
            html=True,
        )

    def test_the_limit_is_named_as_the_contract_form_names_it(self) -> None:
        wizard = self.client.get(reverse("setup"))
        make_seller(self.user)
        contract_form = self.client.get(reverse("contract_create"))

        for response in (wizard, contract_form):
            self.assertContains(response, "Max working days a year</label>")
            self.assertContains(response, "Max hours a month</label>")

    def test_the_reliefs_are_asked_as_one_question_counting_poland_alone(self) -> None:
        """Either case rules both reliefs out, so one Yes or No answers both. The employer case
        counts from the start of the year before the start date to that date, which
        static/js/setup.js writes in once there is one, as art. 18 ust. 1 Prawo przedsiębiorców and
        art. 18a ust. 2 pkt 2 ustawy o systemie ubezpieczeń społecznych count it. Both leave
        out what another country's social insurance covered, but ZUS says so of a business only in the
        EU, the EEA and Switzerland, so one elsewhere is named and is a question for ZUS."""
        response = self.client.get(reverse("setup"))

        self.assertContains(response, "Does either of these apply to you?")
        self.assertContains(
            response,
            "You ran another business in Poland, or outside the EU, the EEA and Switzerland, in the 60 months before "
            "<span data-started-on>your start date</span>.",
        )
        self.assertContains(
            response,
            "<span data-employment-window>Before your start date, in that year or the year before</span>, you were "
            "employed in Poland by a client you now do the same work for.",
        )
        self.assertContains(
            response,
            "A job abroad, or a business in the EU, the EEA or Switzerland, doesn't count if another country's social "
            "insurance covered it. If you ran a business elsewhere abroad, ask ZUS before you answer.",
        )
        self.assertNotContains(response, 'name="ran_business"')

    def test_the_zus_step_offers_a_job_or_a_pension_unticked(self) -> None:
        response = self.client.get(reverse("setup"))

        self.assertContains(response, '<input type="checkbox" id="insured" class="check">', html=True)
        self.assertContains(response, f"{reverse('guide_chapter', args=('taxes',))}#insured-elsewhere")

    def test_every_step_is_listed_and_only_the_first_page_shows(self) -> None:
        page = self.client.get(reverse("setup")).content.decode()

        for step in ("business", "invoicing", "taxes", "about-you", "zus", "client", "contract", "check"):
            assert f'data-step="{step}"' in page
        assert 'data-page="business" data-step="business">' in page
        assert 'data-page="check" data-step="check" hidden>' in page

    def test_check_shows_the_answer_to_the_jdg_question(self) -> None:
        """It decides whether Taxes, About you and ZUS are asked, so a wrong answer is caught on
        Check: a row under the NIP that static/js/setup.js fills with Yes or No in Poland."""
        page = self.client.get(reverse("setup")).content.decode()
        script = (settings.BASE_DIR / "static" / "js" / "setup.js").read_text()

        rows = re.findall(r'data-shows="([^"]+)"', page)
        assert rows[rows.index("nip") + 1] == "jdg"
        assert (
            '<dt class="text-subtle">JDG</dt><dd class="min-w-0 whitespace-pre-line break-words" data-shows="jdg">'
            in page
        )
        assert "jdg: () => (polish() ? (jdg() ? 'Yes' : 'No') : '')," in script

    def test_check_writes_a_year_by_the_server_s_today_and_both_where_a_term_crosses_one(self) -> None:
        """docs/design.md's rule, against the year the page was drawn in rather than the browser's:
        a date of another year carries it, and a term running into another year carries both, or
        it reads as running backwards."""
        page = self.client.get(reverse("setup")).content.decode()
        script = (settings.BASE_DIR / "static" / "js" / "setup.js").read_text()
        formatter = script[script.index("const date = (value, withYear = false) => {") :]
        formatter = formatter[: formatter.index("};")]

        assert f'data-this-year="{today_in_poland().year}"' in page
        assert "withYear || year !== thisYear" in formatter
        assert "getFullYear" not in formatter
        assert "const crosses = start.slice(0, 4) !== end.slice(0, 4);" in script
        assert "return `${date(start, crosses)} to ${date(end, crosses)}`;" in script
        for row in (
            "started: () => date(shown('business_started_on')),",
            "date_of_birth: () => date(shown('date_of_birth')),",
            "term: () => term(shown('start_date'), shown('end_date')),",
        ):
            assert row in script

    def test_a_suspended_or_closed_business_is_set_up_as_the_register_says(self) -> None:
        """Suspended months owe no składki, which Taxes can't tell, so a suspended business has
        Taxes answered No with a note while Yes is chosen; a closed one is refused on Continue.
        Check names any status but Active. static/js/setup.js acts on what the lookup said
        (#ceidg_status), kept for a form the server refused."""
        page = self.client.get(reverse("setup")).content.decode()
        script = (settings.BASE_DIR / "static" / "js" / "setup.js").read_text()

        rows = re.findall(r'data-shows="([^"]+)"', page)
        assert rows[rows.index("started") + 1] == "status"
        assert '<input type="hidden" id="ceidg_status" name="ceidg_status" value="">' in page
        assert (
            '<p class="notice mt-3" data-suspended hidden>Your business is suspended. Choose No, or a first month '
            "after you resume trading.</p>" in page
        )
        assert "if (event.detail.state === 'suspended') answer(" in script
        assert (
            "if (field.id === 'nip' && polish() && ceidgStatus.value === 'closed') "
            'return "A closed business can\'t be set up.";'
        ) in script
        # A late answer and Create go back to Business; a failed lookup keeps what was found.
        assert "if (event.detail.state === 'closed' && current.dataset.step !== 'business') refuseClosed();" in script
        assert "if (current.dataset.step === 'check' && polish() && ceidgStatus.value === 'closed') {" in script
        assert "ceidgStatus.value = event.detail.found ? " not in script
        assert "statusLabel.textContent = 'Status at last lookup';" in script

    def test_invoicing_turned_off_for_a_jdg_says_what_goes_with_it(self) -> None:
        """Taxes are asked only while invoicing is on, so turning it off drops Taxes, About you and
        ZUS: a line under the box says so, shown by static/js/setup.js for a JDG with it off, and
        read out as it shows."""
        response = self.client.get(reverse("setup"))
        script = (settings.BASE_DIR / "static" / "js" / "setup.js").read_text()

        self.assertContains(
            response,
            '<p class="field-note" data-jdg-without-invoicing hidden>'
            "Without invoicing, Work Another Day can't manage your ryczałt, ZUS and JPK_EWP.</p>",
            html=True,
        )
        page = lxml.html.fromstring(response.content.decode())
        [note] = [each for each in page.iter("p") if each.get("data-jdg-without-invoicing") is not None]
        region = note.getparent()
        assert region is not None
        assert region.get("aria-live") == "polite"
        order = [each.get("id") or each.tag for each in region.iter("input", "p")]
        assert order.index("invoicing_enabled") < order.index("p")
        assert "'[data-jdg-without-invoicing]': () => jdg() && !invoicing.checked," in script

    def test_leaving_once_anything_is_entered_asks_first(self) -> None:
        """Nothing is kept until Create, so the browser's leave-page question is asked once a
        field the form sends has changed, a dropdown's unnamed search field not being one. Create
        sent lets the page go once, so a load stopped before the answer asks again. A fresh page
        has nothing entered yet."""
        page = self.client.get(reverse("setup")).content.decode()
        script = (settings.BASE_DIR / "static" / "js" / "setup.js").read_text()

        assert "data-entered" not in page
        assert "if (event.target.name) entered = true;" in script
        assert "form.addEventListener('input', enter);" in script
        assert "form.addEventListener('change', enter);" in script
        assert "creating = event.target === form && !event.defaultPrevented;" in script
        assert "creating = false;\n            return;" in script
        assert "if (entered) event.preventDefault();" in script


class NotTradingTests(SetupTestCase):
    """A business Find my business reports as suspended or closed, with the fakes on: the lookup
    answers the notice the wizard shows (static/js/seller-lookup.js), and
    setup is completed all the same."""

    def setUp(self) -> None:
        super().setUp()

        directory = self.enterContext(tempfile.TemporaryDirectory())
        path = pathlib.Path(directory) / "fakes.sqlite3"
        self.enterContext(override_settings(FAKE_SUBMISSIONS=True, FAKES_DB_PATH=path))
        self.fake = fake_ceidg.Ceidg(path)

    def test_a_refused_form_shows_the_status_the_lookup_found(self) -> None:
        """Check reads it off the chip, which only a lookup filled before."""
        response = self.client.post(
            reverse("setup"), {"country": "PL", "ceidg_found": "1", "ceidg_status": "suspended"}
        )

        self.assertContains(response, '<div id="ceidg-status">')
        self.assertContains(response, '<span class="chip chip-due">Suspended</span>')

    def test_a_refused_form_leaves_an_active_status_unsaid(self) -> None:
        """A business trading is the usual case, so its status row stays hidden."""
        response = self.client.post(reverse("setup"), {"country": "PL", "ceidg_found": "1", "ceidg_status": "active"})

        self.assertContains(response, '<div id="ceidg-status" hidden>')

    def test_a_business_not_trading_is_said_and_set_up(self) -> None:
        for outcome, notice, status in (
            (fake_ceidg.Outcome.SUSPENDED, "Business suspended.", "Suspended"),
            (fake_ceidg.Outcome.CLOSED, "Business closed.", "Closed"),
        ):
            with self.subTest(outcome=outcome):
                self.user = User.objects.create_user(username=outcome)
                self.client.force_login(self.user)
                self.fake.answer_next(outcome)

                answer = self.client.post(reverse("seller_lookup"), {"nip": SETUP["nip"]}).json()
                response = self._create(**answer["fields"], ceidg_found="1")

                assert (answer["notice"], answer["status"]) == (notice, status)
                seller = Seller.objects.get(user=self.user)
                self.assertRedirects(
                    response,
                    reverse("calendar", kwargs={"pk": Contract.objects.get(seller=seller).pk}),
                    fetch_redirect_response=False,
                )
                assert (seller.name, seller.regon) == (answer["fields"]["name"], answer["fields"]["regon"])


class CreateTests(SetupTestCase):
    def test_the_seller_client_and_contract_are_made_together(self) -> None:
        """The contract takes the client's name, and opens on its calendar."""
        response = self._create()

        contract = Contract.objects.get(user=self.user)
        self.assertRedirects(response, reverse("calendar", kwargs={"pk": contract.pk}), fetch_redirect_response=False)
        assert contract.name == "Alderpine Systems"
        seller = contract.seller
        assert (seller.name, seller.country, seller.nip, seller.address, seller.email, seller.invoicing_enabled) == (
            "Jan Kowalski",
            "PL",
            "5206611611",
            "ul. Prosta 1\n00-001 Warszawa",
            "jan@example.com",
            True,
        )
        assert not seller.taxes_enabled
        assert (contract.buyer.name, contract.buyer.country, contract.buyer.email) == (
            "Alderpine Systems",
            "CH",
            "ap@alderpine.example",
        )
        assert (contract.max_working_days, contract.rate, contract.currency) == (220, D(700), "CHF")
        assert contract.invoicing_enabled
        assert contract.email_invoices

    def test_a_client_in_poland_is_made_and_invoiced_here(self) -> None:
        """The wizard asks for no VAT registration, so its seller is exempt."""
        response = self._create(**{"buyer-country": "PL", "buyer-tax_id": "7783142084", "currency": "PLN"})

        assert Contract.objects.get(user=self.user).domestic
        assert [text.partition(". ")[0] for text in said(response)] == [
            "Contract created.",
            "If your services are legal or advisory (doradztwo), you can't be VAT-exempt",
        ]

    def test_a_business_that_does_not_invoice_keeps_what_it_typed(self) -> None:
        """Its address and NIP are asked for before invoicing is, and kept for when it is turned on.
        The contract is not invoiced, and its hidden rate is neither checked nor kept: it bills in
        the client's currency."""
        self._create(invoicing_enabled=None, email=None, rate="a lot", currency="XXX")

        contract = Contract.objects.get(user=self.user)
        assert not contract.seller.invoicing_enabled
        assert (contract.seller.address, contract.seller.nip) == ("ul. Prosta 1\n00-001 Warszawa", "5206611611")
        assert not contract.invoicing_enabled
        assert (contract.rate, contract.currency) == (None, "CHF")

    def test_a_nip_written_as_ceidg_prints_it_is_stored_bare(self) -> None:
        self._create(nip="520-661-16-11")

        assert Seller.objects.get(user=self.user).nip == "5206611611"

    def test_a_business_abroad_has_no_nip(self) -> None:
        """Its other tax numbers are asked for in place of the NIP, and a NIP sent anyway is dropped."""
        self._create(country="DE", tax_ids="VAT ID: DE123456789")

        seller = Seller.objects.get(user=self.user)
        assert (seller.country, seller.nip, seller.tax_ids) == ("DE", "", "VAT ID: DE123456789")

    def test_a_client_set_up_later_leaves_the_contract_out_too(self) -> None:
        """What the steps left out held is not sent; the dashboard then asks for the first contract."""
        data = {key: value for key, value in SETUP.items() if not key.startswith("buyer-")}
        for field in ("start_date", "end_date", "unit", "max_working_days", "rate", "currency"):
            del data[field]

        response = self.client.post(reverse("setup"), {**data, "later": ["client", "contract"]})

        self.assertRedirects(response, reverse("index"), fetch_redirect_response=False)
        assert Seller.objects.filter(user=self.user).count() == 1
        assert not Buyer.objects.exists()
        assert not Contract.objects.exists()
        self.assertContains(self.client.get(reverse("index")), "Add your first contract")

    def test_a_contract_set_up_later_still_makes_the_client(self) -> None:
        self._create(later="contract", start_date=None, end_date=None)

        assert Buyer.objects.get(user=self.user).name == "Alderpine Systems"
        assert not Contract.objects.exists()

    def test_the_ksef_token_is_sealed_as_the_seller_form_seals_it(self) -> None:
        data_key = log_in(self.client, self.user)

        self._create(ksef_token="typed-into-the-wizard")

        assert keys.unseal(Seller.objects.get(user=self.user), data_key) == "typed-into-the-wizard"

    def test_a_token_typed_without_the_data_key_asks_to_log_in_again(self) -> None:
        response = self._create(ksef_token="typed-into-the-wizard")

        self.assertContains(self.client.get(response["Location"]), "Log in again to save the KSeF token.")
        assert not Seller.objects.exists()

    def test_a_business_keeping_its_taxes_here_gives_the_contract_its_ryczalt_rate(self) -> None:
        """As the contract form does, so no contract under a seller on ryczałt is without one."""
        self._create(
            taxes_enabled="1",
            business_started_on="2026-01-01",
            first_month_month="1",
            first_month_year="2026",
            ryczalt_rate="8.5",
        )

        contract = Contract.objects.get(user=self.user)
        assert contract.seller.on_ryczalt
        assert contract.ryczalt_rate == D("8.5")

    def test_the_contract_takes_the_rate_that_rises(self) -> None:
        self._create(**{**TAXES, "ryczalt_rate": "8.50-rising"})

        contract = Contract.objects.get(user=self.user)
        assert (contract.ryczalt_rate, contract.rate_rises) == (D("8.5"), True)

    def test_a_second_tab_sending_it_meanwhile_makes_nothing_twice(self) -> None:
        """The other tab's seller is saved after this one was checked, as its VIES check answers."""

        def other_tab(*_: object) -> None:
            if not Seller.objects.filter(user=self.user).exists():
                make_seller(self.user, "PL")

        with mock.patch.object(views, "_ready_to_save", side_effect=other_tab):
            response = self._create()

        self.assertRedirects(response, reverse("index"), fetch_redirect_response=False)
        assert Seller.objects.filter(user=self.user).count() == 1
        assert not Buyer.objects.exists()
        assert not Contract.objects.exists()


class TaxStepsTests(SetupTestCase):
    def test_a_jdg_keeping_its_taxes_here_is_saved_with_them(self) -> None:
        """What Business, Taxes, About you and ZUS asked, as the seller form would save it, and the
        contract's ryczałt rate."""
        self._create(**TAXES)

        seller = Seller.objects.get(user=self.user)
        assert seller.on_ryczalt
        assert (seller.regon, seller.first_name, seller.last_name) == ("123456785", "Jan", "Kowalski")
        assert (seller.business_started_on, seller.first_month) == (
            datetime.date(2025, 6, 1),
            datetime.date(2026, 1, 1),
        )
        assert (seller.date_of_birth, seller.pesel, seller.kod_urzedu) == (
            datetime.date(1990, 3, 14),
            "90031412341",
            "1435",
        )
        assert (seller.residence_voivodeship, seller.residence_town, seller.residence_postcode) == (
            "mazowieckie",
            "Warszawa",
            "00-001",
        )
        assert (seller.short_name, seller.zus_account) == ("KOWALSKI", "06600000020260015206611611")
        assert (seller.ulga_na_start, seller.preferential_contributions, seller.chorobowe) == (True, True, True)
        assert seller.reliefs_chosen
        assert Contract.objects.get(user=self.user).ryczalt_rate == D("8.5")

    def test_the_pkd_codes_find_my_business_put_in_are_kept_for_a_jdg(self) -> None:
        """Hidden fields beside the NIP; a business that is no JDG, which CEIDG does not hold, keeps
        none."""
        self._create(pkd_codes="6210B 7022Z", pkd_version="2025")

        seller = Seller.objects.get(user=self.user)
        assert (seller.pkd_codes, seller.pkd_version) == (["6210B", "7022Z"], "2025")

        for made in (Contract, Buyer, Seller):
            made.objects.filter(user=self.user).delete()
        self._create(jdg="no", pkd_codes="6210B", pkd_version="2025")

        seller = Seller.objects.get(user=self.user)
        assert (seller.pkd_codes, seller.pkd_version) == ([], "")

    def test_taxes_no_keeps_none_of_them(self) -> None:
        """No sends Taxes' answer empty, and an answer that is not "1" is no Yes either; what the
        steps after it held is dropped with it, and the contract has no ryczałt rate. What Business
        asked of the JDG is kept, for when taxes are turned on."""
        for answer in ("", "0"):
            with self.subTest(answer):
                self._create(**{**TAXES, "taxes_enabled": answer, "first_month_year": ""})

                seller = Seller.objects.get(user=self.user)
                assert not seller.taxes_enabled
                assert (seller.pesel, seller.short_name, seller.chorobowe, seller.first_month) == ("", "", False, None)
                assert (seller.regon, seller.first_name, seller.last_name) == ("123456785", "Jan", "Kowalski")
                assert seller.business_started_on == datetime.date(2025, 6, 1)
                assert Contract.objects.get(user=self.user).ryczalt_rate is None
                for made in (Contract, Buyer, Seller):
                    made.objects.filter(user=self.user).delete()

    def test_taxes_are_kept_only_for_a_polish_jdg_that_invoices(self) -> None:
        """The wizard asks Taxes of no other business, so taxes sent for one are not kept, nor is
        anything of the steps that follow. What Business asks of a JDG is kept for a JDG alone."""
        for changes, regon in (
            ({"jdg": "no"}, ""),
            ({"country": "DE"}, ""),
            ({"invoicing_enabled": None}, "123456785"),
        ):
            with self.subTest(changes):
                self._create(**{**TAXES, **changes})

                seller = Seller.objects.get(user=self.user)
                assert not seller.taxes_enabled
                assert (seller.pesel, seller.short_name, seller.ulga_na_start) == ("", "", False)
                assert seller.regon == regon
                assert Contract.objects.get(user=self.user).ryczalt_rate is None
                for made in (Contract, Buyer, Seller):
                    made.objects.filter(user=self.user).delete()

    def test_a_field_no_step_asks_for_is_not_kept(self) -> None:
        """The VAT-UE registration is on the seller form alone, and other tax numbers are asked
        only abroad."""
        self._create(**TAXES, vat_ue_registered_from="2026-01-01", tax_ids="VAT ID: PL5206611611")

        seller = Seller.objects.get(user=self.user)
        assert (seller.vat_ue_registered_from, seller.tax_ids) == (None, "")

    def test_what_issuing_invoices_needs_is_not_kept_with_invoicing_off(self) -> None:
        """Invoicing asks for the email and the KSeF token only while it is on, so neither is
        checked nor kept with it off: the token does not ask to log in again for its data key."""
        response = self._create(invoicing_enabled=None, email="not an address", ksef_token="typed")

        self.assertRedirects(
            response, reverse("calendar", kwargs={"pk": Contract.objects.get().pk}), fetch_redirect_response=False
        )
        seller = Seller.objects.get(user=self.user)
        assert seller.email == ""
        assert not seller.ksef_token_sealed

    def test_chorobowe_is_yes_only_as_the_wizard_sends_yes(self) -> None:
        self._create(**{**TAXES, "chorobowe": "0"})

        assert not Seller.objects.get(user=self.user).chorobowe

    def test_a_job_beside_the_business_is_kept(self) -> None:
        self._create(**TAXES, insured_elsewhere="job", insured_elsewhere_from="2025-03-01", insured_elsewhere_until="")

        seller = Seller.objects.get(user=self.user)
        assert (seller.insured_elsewhere, seller.insured_elsewhere_from, seller.insured_elsewhere_until) == (
            "job",
            datetime.date(2025, 3, 1),
            None,
        )

    def test_a_job_with_no_first_day_is_refused(self) -> None:
        response = self._create(**TAXES, insured_elsewhere="job", insured_elsewhere_from="")

        assert response.context["errors"] == {"insured_elsewhere_from": "Enter the first day."}
        self.assertContains(response, '<input type="checkbox" id="insured" class="check" checked>', html=True)

    def test_about_you_set_up_later_leaves_its_fields_empty(self) -> None:
        self._create(**TAXES, later=["about-you"])

        seller = Seller.objects.get(user=self.user)
        assert seller.on_ryczalt
        assert (seller.date_of_birth, seller.pesel, seller.residence_town, seller.kod_urzedu) == (None, "", "", "")
        assert seller.short_name == "KOWALSKI"

    def test_about_you_continued_with_nothing_typed_in_is_set_up_later(self) -> None:
        """These tests run no JavaScript (wad/tests/browser/ does), so what is checked is the
        wizard's script: Continue on an About you holding no date of birth, PESEL or tax office,
        a date only partly typed counting as typed, and only the business's address as the home
        address, takes Set up later's own path, which marks the step Later in the list and says
        so on Check. An empty one goes at once; one holding something waits for the register's
        answer for the home address and is checked again, as the answer can clear the tax
        office."""
        script = finders.find("js/setup.js")
        assert isinstance(script, str)
        text = pathlib.Path(script).read_text()

        assert "const blank = id => !byId(id).value.trim() && !byId(id).validity.badInput;" in text
        assert (
            "['date_of_birth', 'pesel', 'kod_urzedu'].every(blank) && "
            "(sameAddress.checked || [...levels, ...homeParts].every(blank))"
        ) in text
        assert (
            "if (current.dataset.step === 'about-you' && !aboutYouEmpty()) {\n            const mine = visit;" in text
        )
        assert (
            "            if (waited !== placed) return;\n"
            "        }\n"
            "        if (current.dataset.step === 'about-you' && aboutYouEmpty()) {\n"
            "            setUpLater();\n"
            "            return;\n"
            "        }\n"
            "        if (passes(current)) move(1);"
        ) in text
        assert "buttons.later.addEventListener('click', setUpLater);" in text

    def test_zus_set_up_later_leaves_its_fields_empty(self) -> None:
        """The reliefs unticked, as a seller form left empty."""
        self._create(**TAXES, later=["zus"])

        seller = Seller.objects.get(user=self.user)
        assert (seller.short_name, seller.zus_account) == ("", "")
        assert (seller.ulga_na_start, seller.preferential_contributions, seller.chorobowe) == (False, False, False)
        assert seller.pesel == "90031412341"

    def test_zus_set_up_later_leaves_the_reliefs_not_chosen(self) -> None:
        """Unticked for want of an answer rather than as one, so no month states składki
        społeczne until the seller form answers them, as it does with none ticked."""
        self._create(**TAXES, later=["zus"])

        seller = Seller.objects.get(user=self.user)
        assert not seller.reliefs_chosen
        assert seller.missing_for_contributions == ["the ZUS reliefs"]

    def test_zus_sent_as_later_without_the_tax_steps_leaves_the_reliefs_chosen(self) -> None:
        """Taxes' No asks no ZUS step, so there is nothing left open: turning the taxes on asks
        for the reliefs on the seller form with them."""
        self._create(**{**TAXES, "taxes_enabled": ""}, later=["zus"])

        assert Seller.objects.get(user=self.user).reliefs_chosen

    def test_chorobowe_no_is_sent_empty(self) -> None:
        self._create(**{**TAXES, "chorobowe": ""})

        assert not Seller.objects.get(user=self.user).chorobowe

    def test_a_business_that_started_before_the_first_month_is_pointed_to_joining_mid_year(self) -> None:
        """After its contract is created, beside the notice saying so, in amber, as the Taxes step
        says it: something to be aware of rather than something done. It links to the wizard's hub."""
        response = self._create(**TAXES)

        hub = reverse("joining", kwargs={"pk": Seller.objects.get(user=self.user).pk})
        page = self.client.get(response["Location"]).content.decode()
        assert "Contract created." in page
        assert (
            '<div class="notice  flex items-start justify-between gap-3" role="status">\n        <p>Your business '
            f'started in June 2025. <a href="{hub}" class="link">Bring over your earlier records</a>.</p>'
        ) in page

    def test_a_business_that_started_in_its_first_month_is_not(self) -> None:
        response = self._create(**{**TAXES, "business_started_on": "2026-01-15"})

        self.assertNotContains(self.client.get(response["Location"]), "Bring over your earlier records")

    def test_without_a_contract_the_welcome_page_points_there(self) -> None:
        """In the notice after Create, and in the wizard's card, which stays on later visits."""
        response = self._create(**TAXES, later="contract", start_date=None, end_date=None)

        self.assertRedirects(response, reverse("index"), fetch_redirect_response=False)
        hub = reverse("joining", kwargs={"pk": Seller.objects.get(user=self.user).pk})
        self.assertContains(self.client.get(reverse("index")), f'href="{hub}"', count=2)
        self.assertContains(
            self.client.get(reverse("index")),
            f'<a href="{hub}" class="btn btn-primary">Bring over your earlier records</a>',
        )

    def test_the_welcome_card_mentions_invoices_only_where_a_seller_invoices(self) -> None:
        self._create(later="contract", start_date=None, end_date=None)
        self.assertContains(self.client.get(reverse("index")), "Each contract has its own calendar and invoices.")

        Seller.objects.filter(user=self.user).update(invoicing_enabled=False)
        self.assertContains(self.client.get(reverse("index")), "Each contract has its own calendar.")


class ReliefsTests(SetupTestCase):
    """The months the ZUS step lists under its questions, worked out by `contributions`."""

    def _reliefs(self, **query: str) -> str:
        return self.client.get(reverse("setup_reliefs"), query).content.decode()

    def test_each_period_is_a_part_of_the_bar_as_long_as_its_months(self) -> None:
        """Six months of ulga, twenty-four of preferencyjne składki, and a year of pełne składki,
        which go on for good; each named under its part with its months."""
        with today_is(datetime.date(2026, 12, 16)):
            page = self._reliefs(business_started_on="2026-08-01", ulga_na_start="1", preferential_contributions="1")

        assert 'style="--relief-columns: 6fr 24fr 12fr"' in page
        for name, months in (
            ("Ulga na start", "Aug 2026 to Jan 2027"),
            ("Preferencyjne składki", "Feb 2027 to Jan 2029"),
            ("Pełne składki", "from Feb 2029"),
        ):
            assert f"{name}</span>" in page, name
            assert f'<span class="block text-xs text-subtle">{months}</span>' in page, months

    def test_today_falls_where_it_is_by_the_day(self) -> None:
        """16 December is four months and fifteen days of 31 into a bar of 42 months."""
        with today_is(datetime.date(2026, 12, 16)):
            page = self._reliefs(business_started_on="2026-08-01", ulga_na_start="1", preferential_contributions="1")

        assert 'style="left: 10.68%"' in page

    def test_pelne_skladki_reach_past_today(self) -> None:
        """Begun 83 months ago, the bar shows pełne składki to a little past today rather than a
        year, so today is on it."""
        with today_is(datetime.date(2026, 12, 16)):
            page = self._reliefs(business_started_on="2020-01-01", ulga_na_start="1", preferential_contributions="1")

        assert 'style="--relief-columns: 6fr 24fr 57fr"' in page
        assert 'style="left: 95.96%"' in page

    def test_a_relief_not_ticked_is_not_a_part_and_a_start_to_come_has_no_today(self) -> None:
        with today_is(datetime.date(2026, 12, 16)):
            page = self._reliefs(business_started_on="2030-03-01", preferential_contributions="1")

        assert "Ulga na start" not in page
        assert '<span class="block text-xs text-subtle">Mar 2030 to Feb 2032</span>' in page
        assert "relief-today" not in page

    def test_nothing_is_drawn_without_a_start_date(self) -> None:
        """Nor for one no seller takes: its reliefs would run past the last date there is."""
        for started in ("", "not a date", "9999-12-01"):
            assert 'class="reliefs"' not in self._reliefs(business_started_on=started, ulga_na_start="1")


class RefusedTests(SetupTestCase):
    def test_what_is_wrong_is_said_under_each_field_and_nothing_is_made(self) -> None:
        """In the order the steps ask for them, the contract's name being the client's."""
        response = self._create(nip="123", **{"buyer-name": ""}, end_date="2025-01-01")

        assert list(response.context["errors"].items()) == [
            ("nip", "Enter a valid NIP: 10 digits."),
            ("buyer-name", "Enter a name."),
            ("end_date", "End date must be after the start date."),
        ]
        self.assertContains(response, 'id="nip-error"')
        self.assertContains(response, 'id="buyer-name-error"')
        self.assertContains(response, 'value="Jan Kowalski"')
        assert not Seller.objects.exists()
        assert not Buyer.objects.exists()
        assert not Contract.objects.exists()

    def test_the_ksef_token_comes_back_as_every_other_answer(self) -> None:
        """A refusal opens the first step holding an error, out of sight of Invoicing, and Check
        counts the token from its field: the field holds it again, so the next Create saves it."""
        response = self._create(ksef_token="typed-into-the-wizard", end_date="2025-01-01")

        token = re.search(r'<input type="password" id="ksef_token"[^>]*>', response.content.decode())
        assert token is not None
        assert 'value="typed-into-the-wizard"' in token.group()
        self.assertNotContains(response, "Enter the token again.")

    def test_the_page_holding_the_token_is_not_cached(self) -> None:
        response = self._create(ksef_token="typed-into-the-wizard", end_date="2025-01-01")

        assert "no-store" in response["Cache-Control"]

    def test_a_step_set_up_later_comes_back_set_up_later(self) -> None:
        response = self._create(name="", later="contract")

        page = response.content.decode()
        assert '<input type="hidden" name="later" value="contract">' in page
        assert '<input type="hidden" name="later" value="client" disabled>' in page

    def test_a_step_set_up_later_is_not_checked(self) -> None:
        self._create(later=["client", "contract"], **{"buyer-name": ""}, end_date="")

        assert Seller.objects.filter(user=self.user).exists()

    def test_business_asks_for_the_address_and_nip_whatever_invoicing_says(self) -> None:
        """Business asks for both before invoicing is chosen."""
        response = self._create(invoicing_enabled=None, email=None, address="", nip="")

        assert response.context["errors"] == {"address": "Enter the address.", "nip": "Enter the NIP."}
        assert not Seller.objects.exists()

    def test_a_business_abroad_needs_no_nip(self) -> None:
        self._create(country="DE", nip="", invoicing_enabled=None, email=None)

        assert Seller.objects.get(user=self.user).country == "DE"

    def test_a_date_of_birth_the_pesel_contradicts_is_refused(self) -> None:
        """About you holds both, so a slip in either is caught before the first filing is refused."""
        response = self._create(**{**TAXES, "date_of_birth": "1985-03-10"})

        assert response.context["errors"] == {"date_of_birth": "Doesn't match your PESEL, which says 14 March 1990."}
        self.assertContains(response, 'id="date_of_birth-error"')
        assert not Seller.objects.exists()

    def test_a_start_date_too_far_ahead_is_refused(self) -> None:
        """Its reliefs would run past the last date there is."""
        latest = parties.latest_start()
        response = self._create(**{**TAXES, "business_started_on": f"{latest.year + 1}-01-01"})

        assert response.context["errors"]["business_started_on"] == f"Enter a date before {latest.year + 1}."
        assert not Seller.objects.exists()

    def test_the_first_months_message_links_to_its_month(self) -> None:
        """The error summary's link moves to the field its message is under."""
        response = self._create(**{**TAXES, "first_month_year": ""})

        self.assertContains(response, '<a href="#first_month_month" data-focuses>Enter the year.</a>', html=True)
        self.assertContains(response, 'id="first_month_month-error"')

    def test_the_error_box_lists_only_what_is_still_wrong(self) -> None:
        """The box at the head of a refused form names fields on later steps too, so each message
        links to a field the page holds, and static/js/setup.js checks each one again whenever a
        page opens or Continue checks one: a message stays while its
        field holds what the server refused, whether or not the field is drawn as refused, and goes
        once it holds something else that passes the browser's check, or once the field is no
        longer read, its step or the part of the page holding it left out, as the first month is
        with Taxes answered No, or a cap in the unit not chosen. The box goes with the last one."""
        response = self._create(**{**TAXES, "pesel": "90031412342", "rate": "650,50", "first_month_year": "2020"})
        page = lxml.html.fromstring(response.content.decode())
        script = (settings.BASE_DIR / "static" / "js" / "setup.js").read_text()

        [box] = [each for each in page.iter("div") if each.get("data-error-summary") is not None]
        tags = {each.get("id"): each.tag for each in page.iter()}
        links = [(link.get("href") or "", link.text) for link in box.iter("a")]
        assert links == [
            ("#first_month_month", "Enter June 2025 or later."),
            ("#pesel", "Check the PESEL for a typo."),
            ("#rate", "Day rate must be a number above 0."),
        ]
        for href, _ in links:
            assert tags[href.removeprefix("#")] in {"input", "select"}
        assert "if (field) refusedAs.set(field, [held(field), link.textContent.trim()]);" in script
        assert "const message = read(field) && refusal(field);" in script
        assert (
            "const read = field => Boolean(pageOf(field)) && !field.disabled && !field.closest('[data-unit][hidden]');"
        ) in script
        assert "errorSummary.toggleAttribute('hidden', !errorSummary.querySelector('li:not([hidden])'));" in script
        assert "buttons.later.hidden = !current.hasAttribute('data-skippable');\n        recheck();" in script
        assert "feedback.showFieldErrors(page, refused);\n        recheck();" in script

    @override_settings(CEIDG_API_KEY="key")
    def test_which_fields_find_my_business_filled_comes_back(self) -> None:
        """So a lookup after the refusal still replaces them (static/js/seller-lookup.js)."""
        response = self._create(name="", ceidg_filled='{"address": "ul. Prosta 1"}')

        self.assertContains(response, 'value="{&quot;address&quot;: &quot;ul. Prosta 1&quot;}"')

    def test_ulga_na_start_is_offered_after_no(self) -> None:
        """Taking it is the taxpayer's choice, asked only once neither case rules it out, Yes to
        start with, and kept on a form sent back (static/js/setup.js ticks the boxes from it)."""
        hidden = "<div data-ulga-question hidden>"

        self.assertContains(self.client.get(reverse("setup")), hidden)
        self.assertContains(
            self.client.get(reverse("setup")),
            '<input type="hidden" id="use_ulga" name="use_ulga" value="yes">',
            html=True,
        )

        sent_back = self._create(name="", reliefs_excluded="no", use_ulga="no")

        self.assertNotContains(sent_back, hidden)
        self.assertContains(sent_back, '<input type="hidden" id="use_ulga" name="use_ulga" value="no">', html=True)

    def test_the_home_address_starts_as_the_business_s(self) -> None:
        """Ticked to start with, and as it was sent on a form sent back (static/js/setup.js takes
        the address from the business's while it is)."""
        box = '<input type="checkbox" class="check" id="home_is_business" name="home_is_business" value="1" checked>'

        self.assertContains(self.client.get(reverse("setup")), box, html=True)
        self.assertContains(self._create(name="", home_is_business="1"), box, html=True)
        self.assertNotContains(self._create(name=""), box, html=True)

    @override_settings(CEIDG_API_KEY="key")
    def test_the_details_wait_for_find_my_business(self) -> None:
        """What follows the NIP shows once the lookup has been used (static/js/setup.js); a form
        sent back shows it at once, its fields being what the user has to put right."""
        assert "data-after-lookup>" in self.client.get(reverse("setup")).content.decode()

        refused = self._create(name="")

        assert "data-after-lookup data-shown>" in refused.content.decode()

    def test_a_form_sent_back_asks_before_leaving_at_once(self) -> None:
        """It holds what was entered before Create, so static/js/setup.js asks before leaving it
        even before another field is touched."""
        refused = self._create(name="")

        assert re.search(r'<form id="setup"[^>]* data-entered[ >]', refused.content.decode())

    @override_settings(CEIDG_API_KEY="", DEMO=False)
    def test_the_details_show_at_once_without_the_lookup(self) -> None:
        """Where Find my business is not offered there is nothing to wait for."""
        assert "data-after-lookup data-shown>" in self.client.get(reverse("setup")).content.decode()

    @override_settings(CEIDG_API_KEY="key")
    def test_a_business_find_my_business_found_comes_back_found(self) -> None:
        """So the JDG question, which a business found in CEIDG has answered, stays out of sight
        (static/js/setup.js)."""
        response = self._create(name="", ceidg_found="1")

        self.assertContains(response, 'name="ceidg_found" value="1"')

    def test_a_jdgs_regon_and_start_date_are_checked_with_its_taxes_off(self) -> None:
        """They are kept then too, so a wrong one is refused rather than found on turning taxes on.
        A start date left out is not: only taxes need one."""
        latest = parties.latest_start()
        response = self._create(
            **{**TAXES, "taxes_enabled": "", "regon": "12345", "business_started_on": f"{latest.year + 1}-01-01"}
        )

        assert response.context["errors"] == {
            "business_started_on": f"Enter a date before {latest.year + 1}.",
            "regon": "Enter a valid REGON: 9 or 14 digits.",
        }
        assert not Seller.objects.exists()

        self._create(**{**TAXES, "taxes_enabled": "", "business_started_on": ""})

        assert Seller.objects.get(user=self.user).business_started_on is None

    def test_taxes_on_need_the_start_date_and_the_ryczalt_rate(self) -> None:
        response = self._create(**{**TAXES, "business_started_on": "", "ryczalt_rate": ""})

        assert response.context["errors"]["business_started_on"] == "Enter the business start date."
        assert response.context["errors"]["ryczalt_rate"] == "Choose a ryczałt rate."
        assert not Seller.objects.exists()

    def test_a_tax_step_set_up_later_comes_back_set_up_later(self) -> None:
        response = self._create(**TAXES, name="", later=["about-you", "zus"])

        page = response.content.decode()
        assert '<input type="hidden" name="later" value="about-you">' in page
        assert '<input type="hidden" name="later" value="zus">' in page

    def test_the_upload_of_a_contract_is_offered_only_where_an_addon_reads_it(self) -> None:
        page = self.client.get(reverse("setup"))
        for script in ("data-reads", "setup-pdf", "contract-fill", "pdf-upload", "contract-note"):
            self.assertNotContains(page, script)

        with mock.patch.object(addons, "installed", return_value=[ReadsContracts(Found(CONTRACT))]):
            page = self.client.get(reverse("setup"))
            refused = self._create(name="", contract_filled='{"unit": "hour"}')

        self.assertContains(page, f'data-reads="{reverse("contract_read")}"', count=1)
        self.assertContains(page, f'<p id="file-note" class="field-note">{ReadsContracts.NOTE}</p>', html=True)
        self.assertContains(refused, 'value="{&quot;unit&quot;: &quot;hour&quot;}"')
