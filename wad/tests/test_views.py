import datetime
import decimal
import re
from typing import TYPE_CHECKING, cast

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from lxml import etree
from lxml.html import document_fromstring

from wad import guide, jpk
from wad.calendar_utils import today_in_poland, worked_in
from wad.currencies import CURRENCIES
from wad.models import (
    RYCZALT_RATE,
    Buyer,
    Contract,
    Holiday,
    Invoice,
    LoggedHours,
    TimeOff,
    TimeUnit,
    VatReturn,
)
from wad.tests.clock import today_is
from wad.tests.factories import chosen_parties, make_buyer, make_contract, make_seller, store_invoice
from wad.tests.http import HOLIDAY_API
from wad.tests.pages import refused

if TYPE_CHECKING:
    from wad.tests.http import Publisher


class IndexTests(TestCase):
    def test_a_visitor_is_sent_to_log_in(self) -> None:
        """The dashboard's address is the home page for everyone."""
        response = self.client.get("/")

        self.assertRedirects(response, f"{reverse('account_login')}?next=/")

    def test_a_logged_in_user_lands_on_the_dashboard(self) -> None:
        user = User.objects.create_user(username="auth")
        make_contract(user, start_date=datetime.date(2026, 1, 1), end_date=datetime.date(2026, 12, 31))
        self.client.force_login(user)

        response = self.client.get("/")

        self.assertTemplateUsed(response, "wad/dashboard.html")


class NoSiteTests(TestCase):
    """An instance whose add-ons name no site it belongs to links only into itself."""

    def test_a_visitor_s_page_links_only_into_the_application(self) -> None:
        page = document_fromstring(self.client.get(reverse("guide")).content)

        def links(part: str) -> list[str | None]:
            return [link.get("href") for link in page.iterfind(f".//{part}//a")]

        assert links("header") == [reverse("index"), reverse("guide"), reverse("account_login")]
        assert links("footer") == [reverse("index"), reverse("guide"), reverse("glossary")]

    def test_an_account_s_menu_has_settings_alone(self) -> None:
        self.client.force_login(User.objects.create_user(username="auth"))

        page = document_fromstring(self.client.get(reverse("settings")).content)

        assert [link.get("href") for link in page.iterfind(".//a[@role='menuitem']")] == [reverse("settings")]


# The origin the test client asks at.
TESTSERVER = "http://testserver"


class AppSearchEngineTests(TestCase):
    """What the application tells a search engine: only the guide, the glossary and the export format
    are for anyone, each at the address it was asked at."""

    def test_robots_allow_only_the_guide_the_glossary_and_the_export_format(self) -> None:
        response = self.client.get("/robots.txt")

        assert response["Content-Type"] == "text/plain"
        assert response.content.decode() == (
            f"User-agent: *\nAllow: /guide/\nAllow: /glossary/\nAllow: /export-format/\nAllow: /static/\nDisallow: /\n"
            f"Sitemap: {TESTSERVER}/sitemap.xml\n"
        )

    @override_settings(DEMO=True)
    def test_the_demo_s_robots_allow_nothing_and_it_has_no_sitemap(self) -> None:
        assert self.client.get("/robots.txt").content.decode() == "User-agent: *\nDisallow: /\n"
        assert self.client.get("/sitemap.xml").status_code == 404

    def test_the_sitemap_lists_every_chapter_the_glossary_and_the_export_format(self) -> None:
        sitemap = etree.fromstring(self.client.get("/sitemap.xml").content)
        namespace = {"s": "http://www.sitemaps.org/schemas/sitemap/0.9"}
        listed = [location.text for location in sitemap.iterfind("s:url/s:loc", namespace)]

        assert listed == [
            *(f"{TESTSERVER}{chapter.url}" for chapter in guide.CHAPTERS),
            f"{TESTSERVER}{reverse('glossary')}",
            f"{TESTSERVER}{reverse('export_format')}",
        ]

    def test_every_chapter_the_glossary_and_the_export_format_describe_themselves(self) -> None:
        for path in (*(chapter.url for chapter in guide.CHAPTERS), reverse("glossary"), reverse("export_format")):
            with self.subTest(path=path):
                head = document_fromstring(self.client.get(path).content).find("head")
                assert head is not None
                description = cast("list[str]", head.xpath("meta[@name='description']/@content"))

                assert len(description) == 1
                assert description[0]
                assert head.xpath("link[@rel='canonical']/@href") == [f"{TESTSERVER}{path}"]
                assert head.xpath("meta[@property='og:url']/@content") == [f"{TESTSERVER}{path}"]


class ExportFormatPageTests(TestCase):
    def test_it_answers_head_for_a_check_of_the_links_to_it(self) -> None:
        assert self.client.head(reverse("export_format")).status_code == 200

    def test_the_export_format_page_names_every_part_of_the_zip(self) -> None:
        """Data Act article 26(b): each file the export writes, and each key of records.json."""
        page = " ".join(self.client.get(reverse("export_format")).content.decode().split())

        for path in ("invoices/", "invoices/UPO/", "filings/", "filings/UPO/", "tax_returns/UPO/", "records.json"):
            assert f"<code>{path}" in page, path
        for key in ("email", "email_addresses", "exported_at", "sellers", "buyers", "contracts"):
            assert f"<code>{key}</code>" in page, key
        assert f"{jpk.SYSTEM_CODE}, schema version {jpk.SCHEMA_VERSION}" in page


class GuideSupportAddressTests(TestCase):
    """Without the phone and the recovery codes, the guide's two-factor section names the address to
    write to, where the instance has one (SUPPORT_EMAIL)."""

    def two_factor(self) -> str:
        guide = self.client.get(reverse("guide_chapter", kwargs={"name": "account"}))

        return guide.content.decode().split('id="two-factor"')[1].split("<h2")[0]

    @override_settings(SUPPORT_EMAIL="help@example.com")
    def test_it_names_the_instance_s_address(self) -> None:
        assert "write to help@example.com" in self.two_factor()

    def test_it_names_none_where_there_is_none(self) -> None:
        assert "write to" not in self.two_factor()


class ContractListTests(TestCase):
    def setUp(self) -> None:
        self.user = User.objects.create_user(username="test")
        self.client.force_login(self.user)

    def _page(self, today: datetime.date = datetime.date(2026, 11, 16)) -> str:
        with today_is(today):
            response = self.client.get("/contracts/")

        assert response.status_code == 200
        return response.content.decode()

    def test_shows_user_contracts(self) -> None:
        """Each row names the contract, its countries, its rate, its term and the days off the
        year's cap leaves: 261 weekdays in 2026 less 200 worked is 61, three and a half booked."""
        contract = make_contract(
            self.user,
            name="Acme 2026",
            seller_country="NL",
            buyer_country="CH",
            max_working_days=200,
            rate=decimal.Decimal(800),
            currency="EUR",
            start_date=datetime.date(2026, 1, 1),
            end_date=datetime.date(2026, 12, 31),
        )
        for day in (5, 6, 7):
            TimeOff.objects.create(contract=contract, date=datetime.date(2026, 3, day), hours=8)
        TimeOff.objects.create(contract=contract, date=datetime.date(2026, 3, 10), hours=4)

        page = self._page()

        assert (
            f'<a href="{reverse("calendar", kwargs={"pk": contract.pk})}" class="link font-medium">Acme 2026</a>'
            in page
        )
        assert "Netherlands to Switzerland" in page
        assert '<span>EUR</span><span class="money">800.00</span>' in page
        assert "1 Jan 2026 to 31 Dec 2026" in page
        assert '<strong class="text-ink">57.5</strong> of 61' in page

    def test_a_contract_with_no_cap_states_none(self) -> None:
        make_contract(
            self.user,
            name="Acme 2026",
            max_working_days=None,
            start_date=datetime.date(2026, 1, 1),
            end_date=datetime.date(2026, 12, 31),
        )

        page = self._page()

        assert "Acme 2026" in page
        assert "</strong> of" not in page

    def test_running_starting_later_and_ended_each_have_a_card(self) -> None:
        """Running by name, starting later soonest first, ended most recent first and folded."""
        for name, start, end in (
            ("Zeta", datetime.date(2026, 1, 1), datetime.date(2026, 12, 31)),
            ("Alpha", datetime.date(2025, 6, 1), datetime.date(2027, 5, 31)),
            ("Later two", datetime.date(2027, 3, 1), datetime.date(2027, 12, 31)),
            ("Later one", datetime.date(2027, 1, 4), datetime.date(2027, 12, 31)),
            ("Ended long ago", datetime.date(2023, 1, 1), datetime.date(2024, 6, 30)),
            ("Ended lately", datetime.date(2024, 7, 1), datetime.date(2026, 9, 30)),
        ):
            make_contract(self.user, name=name, max_working_days=200, start_date=start, end_date=end)

        page = self._page()

        names = re.findall(r'class="link font-medium">([^<]*)</a>', page)
        assert names == ["Alpha", "Zeta", "Later one", "Later two", "Ended lately", "Ended long ago"]
        assert page.index("<h2>Running</h2>") < page.index("<h2>Starting later</h2>") < page.index("<h2>Ended</h2>")
        assert '<details class="card fold-card overflow-hidden">' in page

    def test_a_contract_starting_later_counts_its_first_year(self) -> None:
        """Nothing is left of a year it is not in, so the days off are its first year's."""
        make_contract(
            self.user,
            name="Fennwerk",
            max_working_days=230,
            start_date=datetime.date(2027, 1, 1),
            end_date=datetime.date(2027, 12, 31),
        )

        assert '<strong class="text-ink">31</strong> of 31' in self._page()

    def test_a_cap_above_the_years_weekdays_leaves_no_days_off(self) -> None:
        """2026 has 261 weekdays, so a cap of 262 leaves none, not fewer than none."""
        make_contract(
            self.user,
            name="Every day",
            max_working_days=262,
            start_date=datetime.date(2026, 1, 1),
            end_date=datetime.date(2026, 12, 31),
        )

        assert '<strong class="text-ink">0</strong> of 0' in self._page()

    def test_a_contract_running_to_the_last_day_there_is_is_listed(self) -> None:
        """Only the year now is counted, however far the term runs."""
        make_contract(
            self.user,
            name="For good",
            max_working_days=200,
            start_date=datetime.date(2026, 1, 1),
            end_date=datetime.date(9999, 12, 31),
        )

        page = self._page()

        assert "1 Jan 2026 to 31 Dec 9999" in page
        assert '<strong class="text-ink">61</strong> of 61' in page

    def test_a_section_with_nothing_in_it_is_left_out(self) -> None:
        make_contract(
            self.user,
            name="Acme",
            start_date=datetime.date(2026, 1, 1),
            end_date=datetime.date(2026, 12, 31),
        )

        page = self._page()

        assert "<h2>Running</h2>" in page
        assert "Starting later" not in page
        assert "<h2>Ended</h2>" not in page

    def test_the_seller_column_is_there_only_for_more_than_one_seller(self) -> None:
        """One seller's name on every row says nothing."""
        seller = make_seller(self.user, "PL")
        for name in ("One", "Two"):
            make_contract(
                self.user,
                seller=seller,
                name=name,
                start_date=datetime.date(2026, 1, 1),
                end_date=datetime.date(2026, 12, 31),
            )
        assert ">Seller</th>" not in self._page()

        make_contract(
            self.user, name="Three", start_date=datetime.date(2026, 1, 1), end_date=datetime.date(2026, 12, 31)
        )

        assert ">Seller</th>" in self._page()

    def test_a_contract_invoiced_elsewhere_has_no_rate(self) -> None:
        make_contract(
            self.user,
            name="Agency",
            invoicing_enabled=False,
            rate=decimal.Decimal(800),
            currency="EUR",
            start_date=datetime.date(2026, 1, 1),
            end_date=datetime.date(2026, 12, 31),
        )

        page = self._page()

        assert "Invoicing off" in page
        assert "800.00" not in page

    def test_a_contract_in_hours_shows_an_hourly_rate_and_no_days_off(self) -> None:
        """It books no days off, so that cell is empty, and its rate is an hour's and says so, so
        the column is a rate, not a day's."""
        make_contract(
            self.user,
            name="Support",
            unit=TimeUnit.HOUR,
            rate=decimal.Decimal(95),
            currency="CHF",
            start_date=datetime.date(2026, 1, 1),
            end_date=datetime.date(2026, 12, 31),
        )

        page = self._page()

        assert "in hours" not in page
        assert '<span class="money">95.00/h</span>' in page
        assert ">Rate</th>" in page
        assert ">Day rate</th>" not in page

    def test_an_account_without_contracts_says_so(self) -> None:
        page = self._page()

        assert "No contracts yet." in page
        assert f'<a href="{reverse("contract_create")}" class="btn btn-secondary">New contract</a>' in page

    def test_does_not_show_other_users_contracts(self) -> None:
        other = User.objects.create_user(username="other")
        make_contract(
            other,
            name="Secret Corp",
            seller_country="NL",
            buyer_country="CH",
            max_working_days=200,
            start_date=datetime.date(2026, 1, 1),
            end_date=datetime.date(2026, 12, 31),
        )
        response = self.client.get("/contracts/")
        self.assertNotContains(response, "Secret Corp")


class ContractCreateTests(TestCase):
    def setUp(self) -> None:
        self.user = User.objects.create_user(username="test")
        self.client.force_login(self.user)
        self.valid_data = {
            "name": "Acme 2026",
            **chosen_parties(self.user, "NL", "CH"),
            "max_working_days": "200",
            "working_hours_per_day": "8",
            "start_date": "2026-01-01",
            "end_date": "2026-12-31",
        }

    def test_get_renders_create_form(self) -> None:
        response = self.client.get("/contracts/new/")
        assert response.status_code == 200
        self.assertContains(response, "New contract")
        self.assertTemplateUsed(response, "wad/contract_form.html")

    def test_post_creates_contract_and_redirects(self) -> None:
        response = self.client.post("/contracts/new/", self.valid_data)
        contract = Contract.objects.get(name="Acme 2026")
        self.assertRedirects(response, f"/contracts/{contract.pk}/")
        assert contract.user == self.user
        assert contract.home_country == "NL"
        assert contract.max_working_days == 200

    def test_the_countries_are_the_parties(self) -> None:
        """The form asks for no country: a contract's are its seller's and its buyer's."""
        self.client.post("/contracts/new/", {**self.valid_data, **chosen_parties(self.user, "DE", "US")})

        contract = Contract.objects.get(name="Acme 2026")

        assert (contract.home_country, contract.client_country) == ("DE", "US")

    def test_a_contract_without_a_seller_or_a_buyer_cannot_be_saved(self) -> None:
        """Both are required, and both are named when both are missing."""
        data = {**self.valid_data, "seller": "", "buyer": ""}

        response = self.client.post("/contracts/new/", data)

        assert response.status_code == 200
        self.assertContains(response, "Choose a seller.")
        self.assertContains(response, "Choose a buyer.")
        assert not Contract.objects.exists()

    def test_another_users_parties_are_no_choice(self) -> None:
        """A party of somebody else's is refused as no party at all, rather than linked."""
        other = User.objects.create_user(username="other")

        response = self.client.post("/contracts/new/", {**self.valid_data, **chosen_parties(other)})

        self.assertContains(response, "Choose a seller.")
        self.assertContains(response, "Choose a buyer.")
        assert not Contract.objects.exists()

    def test_post_missing_name_shows_error(self) -> None:
        data = {**self.valid_data, "name": ""}
        response = self.client.post("/contracts/new/", data)
        assert response.status_code == 200
        self.assertContains(response, "Enter a name.")
        assert not Contract.objects.exists()

    def test_post_end_before_start_shows_error(self) -> None:
        data = {**self.valid_data, "start_date": "2026-12-31", "end_date": "2026-01-01"}
        response = self.client.post("/contracts/new/", data)
        assert response.status_code == 200
        self.assertContains(response, "End date must be after the start date.")

    def test_a_cap_left_empty_is_no_cap(self) -> None:
        self.client.post("/contracts/new/", {**self.valid_data, "max_working_days": ""})

        contract = Contract.objects.get(name="Acme 2026")

        assert contract.max_working_days is None

    def test_a_cap_that_is_not_a_positive_number_is_refused(self) -> None:
        for given, error in (
            ("0", "Working days must be a whole number above 0."),
            ("many", "Working days must be a whole number above 0."),
        ):
            with self.subTest(given=given):
                response = self.client.post("/contracts/new/", {**self.valid_data, "max_working_days": given})

                self.assertContains(response, error)
                assert not Contract.objects.exists()

    def test_post_defaults_working_hours_to_8(self) -> None:
        data = {**self.valid_data}
        del data["working_hours_per_day"]
        self.client.post("/contracts/new/", data)
        contract = Contract.objects.get(name="Acme 2026")
        assert contract.working_hours_per_day == 8


class ContractEditTests(TestCase):
    def setUp(self) -> None:
        self.user = User.objects.create_user(username="test")
        self.client.force_login(self.user)
        self.contract = make_contract(
            self.user,
            name="Acme 2026",
            seller_country="NL",
            buyer_country="CH",
            max_working_days=200,
            start_date=datetime.date(2026, 1, 1),
            end_date=datetime.date(2026, 12, 31),
        )

    def test_get_shows_edit_form(self) -> None:
        response = self.client.get(f"/contracts/{self.contract.pk}/settings/")
        assert response.status_code == 200
        self.assertContains(response, "Acme 2026")

    def test_post_updates_contract(self) -> None:
        data = {
            "name": "Acme 2027",
            **chosen_parties(self.user, "DE", "US"),
            "max_working_days": "180",
            "working_hours_per_day": "6",
            "start_date": "2027-01-01",
            "end_date": "2027-12-31",
        }
        response = self.client.post(f"/contracts/{self.contract.pk}/settings/", data)
        self.assertRedirects(response, f"/contracts/{self.contract.pk}/")
        self.contract.refresh_from_db()
        assert self.contract.name == "Acme 2027"
        assert (self.contract.home_country, self.contract.client_country) == ("DE", "US")
        assert self.contract.max_working_days == 180
        assert self.contract.working_hours_per_day == 6

    def test_a_cap_emptied_is_no_cap(self) -> None:
        data = {
            "name": "Acme 2026",
            **chosen_parties(self.user, "NL", "CH"),
            "max_working_days": "",
            "start_date": "2026-01-01",
            "end_date": "2026-12-31",
        }

        self.client.post(f"/contracts/{self.contract.pk}/settings/", data)

        self.contract.refresh_from_db()
        assert self.contract.max_working_days is None

    def test_a_contract_with_no_cap_opens_its_form_with_the_field_empty(self) -> None:
        """Empty rather than None printed into it, which would be refused when saved again."""
        self.contract.max_working_days = None
        self.contract.save()

        response = self.client.get(f"/contracts/{self.contract.pk}/settings/")

        assert re.search(r'name="max_working_days"[^>]*value=""', response.content.decode())

    def test_a_contract_with_a_cap_opens_its_form_with_it(self) -> None:
        response = self.client.get(f"/contracts/{self.contract.pk}/settings/")

        assert re.search(r'name="max_working_days"[^>]*value="200"', response.content.decode())
        assert re.search(r'name="max_hours_per_month"[^>]*value=""', response.content.decode())

    def test_post_validation_error_preserves_form(self) -> None:
        data = {
            "name": "",
            **chosen_parties(self.user, "NL", "CH"),
            "max_working_days": "200",
            "start_date": "2026-01-01",
            "end_date": "2026-12-31",
        }
        response = self.client.post(f"/contracts/{self.contract.pk}/settings/", data)
        assert response.status_code == 200
        self.assertContains(response, "Enter a name.")

    def test_other_user_cannot_view(self) -> None:
        other = User.objects.create_user(username="other")
        self.client.force_login(other)
        response = self.client.get(f"/contracts/{self.contract.pk}/settings/")
        assert response.status_code == 404

    def test_other_user_cannot_edit(self) -> None:
        other = User.objects.create_user(username="other")
        self.client.force_login(other)
        response = self.client.post(
            f"/contracts/{self.contract.pk}/settings/",
            {
                "name": "Hacked",
                **chosen_parties(self.user, "NL", "CH"),
                "max_working_days": "200",
                "start_date": "2026-01-01",
                "end_date": "2026-12-31",
            },
        )
        assert response.status_code == 404
        self.contract.refresh_from_db()
        assert self.contract.name == "Acme 2026"


class ContractDeletionTests(TestCase):
    """A contract is deleted only with its name typed in, which the server checks.

    The question is the dialog's, and a post made without it would skip it.
    """

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="test")
        self.client.force_login(self.user)
        self.contract = make_contract(
            self.user,
            name="Acme 2026",
            seller_country="PL",
            buyer_country="CH",
            max_working_days=200,
            start_date=datetime.date(2026, 1, 1),
            end_date=datetime.date(2026, 12, 31),
            ryczalt_rate=RYCZALT_RATE,
        )
        TimeOff.objects.create(contract=self.contract, date=datetime.date(2026, 3, 2), hours=8)

    def _delete(self, **data: str):  # noqa: ANN202
        return self.client.post(f"/contracts/{self.contract.pk}/delete/", data)

    def test_the_name_deletes_the_contract_and_its_days_off(self) -> None:
        """Typed exactly as stored, the contract goes with its days off and the list is shown."""
        response = self._delete(name="Acme 2026")

        self.assertRedirects(response, "/contracts/")
        assert not Contract.objects.exists()
        assert not TimeOff.objects.exists()

    def test_the_name_is_compared_as_typed_by_a_person(self) -> None:
        """Around spaces and in any case, as the address is for the account."""
        response = self._delete(name="  acme 2026 ")

        assert response.status_code == 302
        assert not Contract.objects.exists()

    def test_anything_but_the_name_deletes_nothing(self) -> None:
        """Refused back on the edit page, with the reason at its top and the contract as stored."""
        edit_url = f"/contracts/{self.contract.pk}/settings/"
        for data in ({}, {"name": ""}, {"name": "Acme"}, {"name": "Acme 2026 2"}):
            with self.subTest(data=data):
                response = self._delete(**data)

                assert refused(response, to=edit_url) == "Not deleted: type the contract's name to delete it."
                page = self.client.get(edit_url)
                self.assertContains(page, "Not deleted: type the contract&#x27;s name to delete it.")
                self.assertContains(page, 'value="Acme 2026"')
                self.assertContains(page, '<option value="12.00" selected>12% · IT services</option>')
                assert Contract.objects.filter(pk=self.contract.pk).exists()
                assert TimeOff.objects.filter(contract=self.contract).exists()

    def test_the_page_asks_first_and_takes_the_name(self) -> None:
        """Delete opens a dialog whose Delete is pressed only once the contract's name is typed."""
        body = self.client.get(f"/contracts/{self.contract.pk}/settings/").content.decode()

        dialog = re.search(r'<dialog id="delete-dialog".*?</dialog>', body, re.DOTALL)
        assert dialog is not None
        assert "Delete Acme 2026?" in dialog.group()
        form = re.search(
            rf'<form[^>]*action="/contracts/{self.contract.pk}/delete/"[^>]*>(.*?)</form>', dialog.group(), re.DOTALL
        )
        assert form is not None
        assert 'name="name"' in form.group(1)
        assert 'data-expected="Acme 2026" data-enables="delete-confirm"' in form.group(1)
        assert re.search(r'<button type="submit" id="delete-confirm"[^>]* disabled>', form.group(1))
        assert re.search(r'<button type="button" class="btn btn-danger" data-opens="delete-dialog">', body)

    def test_a_contract_with_invoices_offers_no_delete(self) -> None:
        """Any invoice holds the contract, so Delete is greyed, saying how many it has."""
        store_invoice(self.contract, month=datetime.date(2026, 3, 1))

        body = self.client.get(f"/contracts/{self.contract.pk}/settings/").content.decode()

        assert re.search(r'<button type="button" class="btn btn-danger" data-opens="delete-dialog" disabled>', body)
        assert '<span class="reason">Has 1 invoice.</span>' in body


class ContractRateTests(TestCase):
    """What a contract bills a day at, which every month's invoice starts from."""

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="test")
        self.client.force_login(self.user)
        self.valid_data = {
            "name": "Acme 2026",
            **chosen_parties(self.user, "NL", "CH"),
            "max_working_days": "200",
            "start_date": "2026-01-01",
            "end_date": "2026-12-31",
            "invoicing_enabled": "1",
        }

    def _create(self, **fields: str):  # noqa: ANN202
        return self.client.post("/contracts/new/", {**self.valid_data, **fields})

    def test_the_rate_and_its_currency_are_stored(self) -> None:
        self._create(rate="750.50", currency="EUR")

        contract = Contract.objects.get(name="Acme 2026")

        assert contract.rate == decimal.Decimal("750.50")
        assert contract.currency == "EUR"

    def test_a_currency_is_stored_uppercased(self) -> None:
        self._create(rate="750", currency="eur")

        assert Contract.objects.get(name="Acme 2026").currency == "EUR"

    def test_a_contract_may_state_neither(self) -> None:
        """A contract kept for its calendar alone says nothing about what it is worth."""
        self._create()

        contract = Contract.objects.get(name="Acme 2026")

        assert contract.rate is None
        assert contract.currency == ""

    def test_a_rate_without_a_currency_is_refused(self) -> None:
        """An amount of money means nothing without the currency it is an amount of."""
        response = self._create(rate="750")

        self.assertContains(response, "Choose a currency.")
        assert not Contract.objects.exists()

    def test_a_currency_without_a_rate_is_kept(self) -> None:
        """What the contract bills in is settled before what it bills."""
        self._create(currency="EUR")

        contract = Contract.objects.get(name="Acme 2026")

        assert contract.rate is None
        assert contract.currency == "EUR"

    def test_a_rate_that_is_not_a_number_is_refused(self) -> None:
        response = self._create(rate="soon", currency="EUR")

        self.assertContains(response, "Day rate must be a number above 0.")
        assert not Contract.objects.exists()

    def test_a_rate_of_nothing_is_refused(self) -> None:
        """Zero and below are not rates anybody agreed, and they bill an empty invoice."""
        response = self._create(rate="0", currency="EUR")

        self.assertContains(response, "Day rate must be a number above 0.")
        assert not Contract.objects.exists()

    def test_a_rate_larger_than_an_invoice_can_carry_is_refused(self) -> None:
        response = self._create(rate="1000000000000000", currency="EUR")

        self.assertContains(response, "Day rate must be at most 999 999 999 999.")
        assert not Contract.objects.exists()

    def test_a_rate_finer_than_the_column_holds_is_refused(self) -> None:
        """Stored, 750.999 comes back as 751.00 - a rate nobody agreed to."""
        response = self._create(rate="750.999", currency="EUR")

        self.assertContains(response, "Day rate can have at most 2 decimal places.")
        assert not Contract.objects.exists()

    def test_a_rate_that_would_round_to_nothing_is_refused(self) -> None:
        """0.004 is positive and stores as 0.00, which is the rate the check exists to keep out."""
        response = self._create(rate="0.004", currency="EUR")

        self.assertContains(response, "Day rate can have at most 2 decimal places.")
        assert not Contract.objects.exists()

    def test_a_currency_off_the_list_is_refused(self) -> None:
        """NBP quotes the yen, but only the European currencies and the dollar are offered."""
        for currency in ("euros", "JPY", "XYZ"):
            with self.subTest(currency=currency):
                response = self._create(rate="750", currency=currency)

                self.assertContains(response, "Choose a currency.")
                assert not Contract.objects.exists()

    def test_every_listed_currency_is_taken(self) -> None:
        """PLN among them, which a Polish seller's revenue needs no rate for."""
        for code, _ in CURRENCIES:
            with self.subTest(currency=code):
                self._create(rate="750", currency=code)

                assert Contract.objects.get(name="Acme 2026").currency == code
                Contract.objects.all().delete()

    def test_the_form_offers_the_list(self) -> None:
        """The currency is a dropdown of exactly the list the server takes, in its order."""
        body = self.client.get("/contracts/new/").content.decode()

        offered = re.findall(r'<option value="([A-Z]{3})"[^>]*>\1</option>', body)
        assert offered == [code for code, _ in CURRENCIES]

    def test_each_buyer_names_the_currency_a_new_contract_starts_in(self) -> None:
        """The buyer's country's currency where it is on the list, and none where it is not."""
        expected = {"DE": "EUR", "CH": "CHF", "GB": "GBP", "PL": "PLN", "JP": ""}
        buyers = {
            country: Buyer.objects.create(user=self.user, name=f"Buyer {country}", address="Street 1", country=country)
            for country in expected
        }

        body = self.client.get("/contracts/new/").content.decode()

        for country, buyer in buyers.items():
            with self.subTest(country=country):
                assert re.search(rf'<option value="{buyer.pk}"[^>]* data-currency="{expected[country]}"', body)

    def test_only_a_new_contract_takes_its_buyer_currency(self) -> None:
        """An existing contract keeps the currency it was stored with when its buyer changes."""
        self._create(currency="EUR")
        contract = Contract.objects.get(name="Acme 2026")

        new_page = self.client.get("/contracts/new/").content.decode()
        edit_page = self.client.get(f"/contracts/{contract.pk}/settings/").content.decode()

        assert 'name="currency_chosen"' in new_page
        assert 'name="currency_chosen"' not in edit_page

    def test_a_form_returned_with_errors_knows_whether_the_currency_was_chosen_by_hand(self) -> None:
        """A currency the buyer set keeps following the buyer; one chosen by hand stays chosen."""
        for posted, returned in (("1", 'value="1"'), ("", 'value=""')):
            with self.subTest(chosen=posted):
                response = self._create(currency="EUR", currency_chosen=posted, end_date="2025-01-01")

                self.assertContains(response, "End date must be after the start date.")
                self.assertContains(response, f'name="currency_chosen" {returned}')

    def test_the_edit_form_shows_what_was_stored(self) -> None:
        self._create(rate="750.50", currency="EUR")
        contract = Contract.objects.get(name="Acme 2026")

        response = self.client.get(f"/contracts/{contract.pk}/settings/")

        self.assertContains(response, 'value="750.50"')
        self.assertContains(response, '<option value="EUR" selected>')

    def test_editing_moves_the_rate(self) -> None:
        self._create(rate="750", currency="EUR")
        contract = Contract.objects.get(name="Acme 2026")

        self.client.post(
            f"/contracts/{contract.pk}/settings/",
            {**self.valid_data, "rate": "800", "currency": "EUR"},
        )
        contract.refresh_from_db()

        assert contract.rate == decimal.Decimal(800)

    def test_editing_can_take_the_rate_away(self) -> None:
        self._create(rate="750", currency="EUR")
        contract = Contract.objects.get(name="Acme 2026")

        self.client.post(f"/contracts/{contract.pk}/settings/", self.valid_data)
        contract.refresh_from_db()

        assert contract.rate is None
        assert contract.currency == ""


class CalendarSummaryTests(TestCase):
    """The card above the calendar in days, which is where the day cap becomes user-visible."""

    # Assigned by the autouse publisher fixture.
    publisher: Publisher

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="test")
        self.client.force_login(self.user)

        # A year with nothing registered is answered with a 404 and logged as a failed
        # refresh, so every year these contracts touch is given one holiday to return.
        for year in (2026, 2027):
            self.publisher.add_holiday("NL", datetime.date(year, 5, 5), "Bevrijdingsdag")
            self.publisher.add_holiday("CH", datetime.date(year, 8, 1), "Nationalfeiertag")

    def _contract(self, start: datetime.date, end: datetime.date, max_working_days: int | None = 216) -> Contract:
        return make_contract(
            self.user,
            name="Test",
            seller_country="NL",
            buyer_country="CH",
            max_working_days=max_working_days,
            working_hours_per_day=8,
            start_date=start,
            end_date=end,
        )

    def _year(self, contract: Contract, year: int):  # noqa: ANN202
        return self.client.get(f"/contracts/{contract.pk}/?year={year}")

    def test_a_contract_straddling_a_year_shows_one_year_at_a_time(self) -> None:
        """Each year is picked above the card, and its part of the annual cap is pro-rated."""
        contract = self._contract(datetime.date(2026, 10, 1), datetime.date(2027, 6, 30))

        first = self._year(contract, 2026)
        second = self._year(contract, 2027)

        assert first.status_code == 200
        # Three months of the annual cap, then six
        self.assertContains(first, "At most 54 working days, 1 Oct to 31 Dec")
        self.assertContains(second, "At most 108 working days, 1 Jan to 30 Jun")
        self.assertContains(first, f'<a href="/contracts/{contract.pk}/?year=2027" aria-current="false">2027</a>')
        self.assertContains(second, f'<a href="/contracts/{contract.pk}/?year=2027" aria-current="true">2027</a>')

    def test_a_year_outside_the_term_shows_the_nearest_one(self) -> None:
        contract = self._contract(datetime.date(2026, 10, 1), datetime.date(2027, 6, 30))

        assert self._year(contract, 2030).context["year"] == 2027
        assert self._year(contract, 1999).context["year"] == 2026
        assert self.client.get(f"/contracts/{contract.pk}/?year=next").status_code == 200

    def test_a_contract_inside_one_year_has_its_cap_pro_rated(self) -> None:
        contract = self._contract(datetime.date(2026, 2, 1), datetime.date(2026, 6, 30))

        response = self._year(contract, 2026)

        self.assertContains(response, "At most 90 working days, 1 Feb to 30 Jun")

    def test_a_full_calendar_year_states_the_cap_whole(self) -> None:
        contract = self._contract(datetime.date(2026, 1, 1), datetime.date(2026, 12, 31))

        response = self._year(contract, 2026)

        self.assertContains(response, "At most 216 working days a year")
        self.assertNotContains(response, "1 Jan to 31 Dec")

    def test_the_card_says_the_days_off_left(self) -> None:
        """2026 has 261 weekdays: a cap of 250 leaves 11 days off, one of them booked."""
        contract = self._contract(datetime.date(2026, 1, 1), datetime.date(2026, 12, 31), max_working_days=250)
        TimeOff.objects.create(contract=contract, date=datetime.date(2026, 3, 16), hours=8)  # Monday

        summary = self._year(contract, 2026).context["summary"]

        assert (summary.figure, summary.of, summary.over) == ("10", "of 11 days off left in 2026", False)
        assert summary.bar == 91
        assert summary.sums == (("Weekdays", "261"), ("Booked off", "1"), ("Working days", "260"))

    def test_days_off_past_the_cap_are_said_by_how_many(self) -> None:
        """Past the limit the figure is by how much, in red, with the bar empty."""
        contract = self._contract(datetime.date(2026, 1, 1), datetime.date(2026, 12, 31), max_working_days=261)
        TimeOff.objects.create(contract=contract, date=datetime.date(2026, 3, 16), hours=4)  # Monday

        response = self._year(contract, 2026)
        summary = response.context["summary"]

        assert (summary.figure, summary.of, summary.over, summary.bar) == (
            "0.5",
            "days off more than needed in 2026",
            True,
            0,
        )
        self.assertContains(response, "text-red-700")

    def test_a_cap_met_exactly_leaves_nothing(self) -> None:
        contract = self._contract(datetime.date(2026, 1, 1), datetime.date(2026, 12, 31), max_working_days=261)

        summary = self._year(contract, 2026).context["summary"]

        assert (summary.figure, summary.of, summary.over, summary.bar) == ("0", "of 0 days off left in 2026", False, 0)

    def test_a_contract_with_no_cap_counts_its_working_days(self) -> None:
        """The days are counted; nothing that measures them against a cap is drawn."""
        contract = self._contract(datetime.date(2026, 2, 1), datetime.date(2026, 6, 30), max_working_days=None)
        TimeOff.objects.create(contract=contract, date=datetime.date(2026, 4, 6), hours=8)  # Monday

        response = self._year(contract, 2026)
        summary = response.context["summary"]

        assert (summary.figure, summary.of, summary.bar) == ("106", "working days in 2026", None)
        assert summary.sums == (("Weekdays", "107"), ("Booked off", "1"))
        for drawn in ("days off left", "At most"):
            self.assertNotContains(response, drawn)

    def test_the_months_outside_the_term_are_greyed(self) -> None:
        contract = self._contract(datetime.date(2026, 2, 1), datetime.date(2026, 6, 30))
        TimeOff.objects.create(contract=contract, date=datetime.date(2026, 4, 6), hours=8)  # Monday

        response = self._year(contract, 2026)
        months = response.context["months"]

        assert [month["outside"] for month in months] == [True] + [False] * 5 + [True] * 6
        assert months[3]["off"] == "1"
        self.assertContains(response, "Outside of contract", count=7)
        self.assertContains(response, '<span class="chip chip-quiet">1 off</span>')

    def test_each_day_is_drawn_as_what_it_is(self) -> None:
        """A weekday booked off, half of one, a holiday, a weekend, and a day outside the term."""
        contract = self._contract(datetime.date(2026, 2, 1), datetime.date(2026, 6, 30))
        TimeOff.objects.create(contract=contract, date=datetime.date(2026, 4, 6), hours=8)
        TimeOff.objects.create(contract=contract, date=datetime.date(2026, 4, 7), hours=4)

        page = self._year(contract, 2026).content.decode()

        assert re.search(r'<button type="button" id="day-2026-04-06"[^>]* class="day day-work day-off day-past"', page)
        assert re.search(
            r'id="day-2026-04-07"[^>]* class="day day-work day-half day-past"[^>]* data-booked="Half day off"', page
        )
        assert re.search(
            r'id="day-2026-05-05"[^>]* class="day day-work day-home day-past"[^>]* data-home="Bevrijdingsdag"', page
        )
        assert '<div class="day day-disabled">4</div>' in page  # Saturday 4 April
        assert "day-2026-01-30" not in page


class HoursCalendarTests(TestCase):
    """The calendar of a contract in hours: one month, the year's months above it, and its card."""

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="test")
        self.client.force_login(self.user)
        self.contract = make_contract(
            self.user,
            name="Support",
            seller_country="NL",
            buyer_country="CH",
            unit=TimeUnit.HOUR,
            max_working_days=None,
            max_hours_per_month=20,
            start_date=datetime.date(2026, 3, 15),
            end_date=datetime.date(2026, 12, 31),
        )
        for day, hours in ((datetime.date(2026, 3, 16), "8"), (datetime.date(2026, 3, 17), "15.5")):
            LoggedHours.objects.create(contract=self.contract, date=day, hours=decimal.Decimal(hours))
        LoggedHours.objects.create(contract=self.contract, date=datetime.date(2026, 4, 1), hours=decimal.Decimal(6))

    def test_the_month_asked_for_is_drawn_with_its_card(self) -> None:
        response = self.client.get(f"/contracts/{self.contract.pk}/?year=2026&month=3")
        summary = response.context["summary"]

        assert response.context["month"] == datetime.date(2026, 3, 1)
        assert (summary.figure, summary.of, summary.over, summary.bar) == (
            "3.5",
            "hours over the limit in March",
            True,
            0,
        )
        assert summary.sums == (("Logged", "23.5"), ("In 2026", "29.5"), ("Months over", "1"))
        self.assertContains(response, "At most 20 hours a month")
        self.assertContains(response, 'value="15.5"')
        self.assertContains(response, "Clear March")

    def test_a_month_within_its_cap_says_what_is_left(self) -> None:
        summary = self.client.get(f"/contracts/{self.contract.pk}/?year=2026&month=4").context["summary"]

        assert (summary.figure, summary.of, summary.over, summary.bar) == ("14", "of 20 hours left in April", False, 70)

    def test_the_strip_marks_each_month_against_the_cap(self) -> None:
        strip = self.client.get(f"/contracts/{self.contract.pk}/?year=2026&month=4").context["strip"]

        assert [each["outside"] for each in strip[:3]] == [True, True, False]
        assert (strip[2]["hours"], strip[2]["over"], strip[2]["bar"]) == ("23.5", True, 100)
        assert (strip[3]["hours"], strip[3]["current"], strip[3]["bar"]) == ("6", True, 30)

    def test_the_weeks_add_up_only_what_has_begun(self) -> None:
        """A week still to come has nothing to add up yet."""
        with today_is(datetime.date(2026, 3, 18)):
            weeks = self.client.get(f"/contracts/{self.contract.pk}/?year=2026&month=3").context["weeks"]

        assert [week["total"] for week in weeks] == ["", "", "0 h", "23.5 h", "", ""]

    def test_a_month_outside_the_term_is_not_drawn(self) -> None:
        """The term's first month is drawn instead, and there is no way to the month before it."""
        response = self.client.get(f"/contracts/{self.contract.pk}/?year=2026&month=1")

        assert response.context["month"] == datetime.date(2026, 3, 1)
        assert response.context["before"] == ""
        assert response.context["after"] == f"/contracts/{self.contract.pk}/?year=2026&month=4"

    def test_with_no_cap_the_card_counts_the_hours(self) -> None:
        self.contract.max_hours_per_month = None
        self.contract.save()

        summary = self.client.get(f"/contracts/{self.contract.pk}/?year=2026&month=3").context["summary"]

        assert (summary.figure, summary.of, summary.bar) == ("23.5", "hours logged in March", None)
        assert summary.sums == (("Days worked", "2"), ("In 2026", "29.5"))


class ToggleDayTests(TestCase):
    def setUp(self) -> None:
        self.user = User.objects.create_user(username="test")
        self.client.force_login(self.user)
        self.contract = make_contract(
            self.user,
            name="Test",
            seller_country="NL",
            buyer_country="CH",
            max_working_days=200,
            working_hours_per_day=8,
            start_date=datetime.date(2026, 1, 1),
            end_date=datetime.date(2026, 12, 31),
        )

    def test_toggle_books_a_day_off(self) -> None:
        # First click in the cycle (none -> a day off). 2026-01-05 is a Monday.
        response = self.client.post(f"/contracts/{self.contract.pk}/toggle/2026-01-05/")
        assert response.status_code == 302
        entry = TimeOff.objects.get(contract=self.contract, date="2026-01-05")
        assert entry.hours == 8

    def test_toggle_removes_existing_half_day(self) -> None:
        TimeOff.objects.create(contract=self.contract, date="2026-01-05", hours=4)
        self.client.post(f"/contracts/{self.contract.pk}/toggle/2026-01-05/")
        assert not TimeOff.objects.filter(contract=self.contract, date="2026-01-05").exists()

    def test_toggle_half_day_creates_half_day(self) -> None:
        self.client.post(f"/contracts/{self.contract.pk}/toggle/2026-01-05/half/")
        entry = TimeOff.objects.get(contract=self.contract, date="2026-01-05")
        assert entry.hours == 4

    def test_toggle_half_on_full_switches_to_half(self) -> None:
        TimeOff.objects.create(contract=self.contract, date="2026-01-05", hours=8)
        self.client.post(f"/contracts/{self.contract.pk}/toggle/2026-01-05/half/")
        entry = TimeOff.objects.get(contract=self.contract, date="2026-01-05")
        assert entry.hours == 4

    def test_toggle_on_a_day_off_makes_it_half(self) -> None:
        TimeOff.objects.create(contract=self.contract, date="2026-01-05", hours=8)
        self.client.post(f"/contracts/{self.contract.pk}/toggle/2026-01-05/")
        entry = TimeOff.objects.get(contract=self.contract, date="2026-01-05")
        assert entry.hours == 4

    def test_toggle_cycle_none_full_half_none(self) -> None:
        """As the calendar says: a day off, then half of one, then working again."""
        url = f"/contracts/{self.contract.pk}/toggle/2026-01-05/"
        # none -> full
        self.client.post(url)
        entry = TimeOff.objects.get(contract=self.contract, date="2026-01-05")
        assert entry.hours == 8
        # full -> half
        self.client.post(url)
        entry.refresh_from_db()
        assert entry.hours == 4
        # half -> none
        self.client.post(url)
        assert not TimeOff.objects.filter(contract=self.contract, date="2026-01-05").exists()

    def test_toggle_weekend_is_ignored(self) -> None:
        # 2026-01-03 is a Saturday
        response = self.client.post(f"/contracts/{self.contract.pk}/toggle/2026-01-03/")
        assert response.status_code == 302
        assert not TimeOff.objects.filter(contract=self.contract).exists()

    def test_a_weekend_cannot_be_booked_as_a_half_or_a_full_day_either(self) -> None:
        for portion in ("half", "full"):
            with self.subTest(portion=portion):
                response = self.client.post(f"/contracts/{self.contract.pk}/toggle/2026-01-03/{portion}/")

                assert response.status_code == 302
                assert not TimeOff.objects.filter(contract=self.contract).exists()

    def test_toggle_outside_contract_period_is_ignored(self) -> None:
        response = self.client.post(f"/contracts/{self.contract.pk}/toggle/2025-12-31/")
        assert response.status_code == 302
        assert not TimeOff.objects.filter(contract=self.contract).exists()

    def test_get_not_allowed(self) -> None:
        response = self.client.get(f"/contracts/{self.contract.pk}/toggle/2026-01-05/")
        assert response.status_code == 405

    def test_other_user_cannot_toggle(self) -> None:
        other = User.objects.create_user(username="other")
        self.client.force_login(other)
        response = self.client.post(f"/contracts/{self.contract.pk}/toggle/2026-01-05/")
        assert response.status_code == 404

    def test_htmx_request_returns_html_not_redirect(self) -> None:
        response = self.client.post(
            f"/contracts/{self.contract.pk}/toggle/2026-01-05/",
            HTTP_HX_REQUEST="true",
        )
        assert response.status_code == 200
        content = response.content.decode()
        assert re.search(r'<button type="button" id="day-2026-01-05"[^>]*day-off[^>]* hx-swap-oob="true"', content)
        assert (
            '<span id="off-2026-01" class="flex gap-1.5" hx-swap-oob="true"><span class="chip chip-quiet">1 off</span>'
            in content
        )
        assert re.search(r'<section id="summary"[^>]* hx-swap-oob="true"', content)
        assert "of 61 days off left in 2026" in content

    def test_without_htmx_the_calendar_of_the_day_s_year_is_opened(self) -> None:
        response = self.client.post(f"/contracts/{self.contract.pk}/toggle/2026-01-05/")

        assert response["Location"] == f"/contracts/{self.contract.pk}/?year=2026"


def _seed_holiday(country: str, date: datetime.date, name: str = "Public holiday") -> None:
    """Put a holiday in the cache, so the bulk actions have something deterministic to act on."""
    Holiday.objects.update_or_create(
        country_code=country,
        year=date.year,
        date=date,
        defaults={"name": name, "fetched_at": timezone.now()},
    )


# Today for the bulk booking tests: early enough in its year that every holiday below is in it, as
# a booking is of the year the calendar shows.
BULK_TODAY = datetime.date(2026, 3, 2)


def _next_weekday(offset_days: int) -> datetime.date:
    """A weekday this many days after BULK_TODAY, inside the contracts the bulk booking tests make."""
    date = BULK_TODAY + datetime.timedelta(days=offset_days)
    while date.weekday() >= 5:
        date += datetime.timedelta(days=1)
    return date


class BulkBookTests(TestCase):
    def setUp(self) -> None:
        self.user = User.objects.create_user(username="test")
        self.client.force_login(self.user)
        self.enterContext(today_is(BULK_TODAY))
        self.overlap = _next_weekday(10)
        self.home_only = _next_weekday(40)
        self.client_only = _next_weekday(70)
        _seed_holiday("NL", self.overlap)
        _seed_holiday("CH", self.overlap)
        _seed_holiday("NL", self.home_only)
        _seed_holiday("CH", self.client_only)
        self.contract = make_contract(
            self.user,
            name="Test",
            seller_country="NL",
            buyer_country="CH",
            max_working_days=200,
            working_hours_per_day=8,
            start_date=BULK_TODAY,
            end_date=self.client_only + datetime.timedelta(days=30),
        )

    def test_books_overlapping_weekday_holidays(self) -> None:
        response = self.client.post(f"/contracts/{self.contract.pk}/bulk-book/", {"mode": "overlap", "year": "2026"})
        assert response.status_code == 302
        assert [entry.date for entry in TimeOff.objects.filter(contract=self.contract)] == [self.overlap]

    def test_a_holiday_on_a_weekend_is_not_booked(self) -> None:
        """Only the weekdays among the holidays are booked: a weekend is no working day to take off."""
        saturday = self.client_only + datetime.timedelta(days=5 - self.client_only.weekday())
        _seed_holiday("NL", saturday)
        _seed_holiday("CH", saturday)

        self.client.post(f"/contracts/{self.contract.pk}/bulk-book/", {"mode": "union", "year": "2026"})

        assert TimeOff.objects.filter(contract=self.contract, date=self.overlap).exists()
        assert not TimeOff.objects.filter(contract=self.contract, date=saturday).exists()

    def test_does_not_duplicate_existing(self) -> None:
        # Book once
        self.client.post(f"/contracts/{self.contract.pk}/bulk-book/", {"mode": "overlap", "year": "2026"})
        count1 = TimeOff.objects.filter(contract=self.contract).count()
        # Book again
        self.client.post(f"/contracts/{self.contract.pk}/bulk-book/", {"mode": "overlap", "year": "2026"})
        count2 = TimeOff.objects.filter(contract=self.contract).count()
        assert count1 == count2

    def test_the_holiday_comparison_names_each_country(self) -> None:
        """Each country's column is headed by its name, not its code."""
        response = self.client.get(reverse("holiday_comparison", kwargs={"pk": self.contract.pk}))

        self.assertContains(response, "Netherlands</th>")
        self.assertContains(response, "Switzerland</th>")
        self.assertNotContains(response, "NL</th>")

    def test_get_not_allowed(self) -> None:
        response = self.client.get(f"/contracts/{self.contract.pk}/bulk-book/")
        assert response.status_code == 405

    def test_other_user_cannot_book(self) -> None:
        other = User.objects.create_user(username="other")
        self.client.force_login(other)
        response = self.client.post(f"/contracts/{self.contract.pk}/bulk-book/", {"mode": "overlap", "year": "2026"})
        assert response.status_code == 404


class ClearTimeOffTests(TestCase):
    def setUp(self) -> None:
        self.user = User.objects.create_user(username="test")
        self.client.force_login(self.user)
        self.enterContext(today_is(BULK_TODAY))
        self.overlap = _next_weekday(10)
        self.home_only = _next_weekday(40)
        _seed_holiday("NL", self.overlap)
        _seed_holiday("CH", self.overlap)
        _seed_holiday("NL", self.home_only)
        self.contract = self._contract("Test")

    def _contract(self, name: str) -> Contract:
        return make_contract(
            self.user,
            name=name,
            seller_country="NL",
            buyer_country="CH",
            max_working_days=200,
            working_hours_per_day=8,
            start_date=BULK_TODAY,
            end_date=self.home_only + datetime.timedelta(days=30),
        )

    def test_clears_matching_holiday_bookings(self) -> None:
        # Book overlapping holidays, then clear them
        self.client.post(f"/contracts/{self.contract.pk}/bulk-book/", {"mode": "overlap", "year": "2026"})
        count_before = TimeOff.objects.filter(contract=self.contract).count()
        assert count_before > 0
        self.client.post(f"/contracts/{self.contract.pk}/clear/", {"mode": "overlap", "year": "2026"})
        assert TimeOff.objects.filter(contract=self.contract).count() == 0

    def test_does_not_clear_non_matching_bookings(self) -> None:
        # Book all holidays (union), then clear only overlapping
        self.client.post(f"/contracts/{self.contract.pk}/bulk-book/", {"mode": "union", "year": "2026"})
        assert TimeOff.objects.filter(contract=self.contract).count() == 2
        self.client.post(f"/contracts/{self.contract.pk}/clear/", {"mode": "overlap", "year": "2026"})
        assert [entry.date for entry in TimeOff.objects.filter(contract=self.contract)] == [self.home_only]

    def test_does_not_clear_other_contracts(self) -> None:
        other_contract = self._contract("Other")
        self.client.post(f"/contracts/{self.contract.pk}/bulk-book/", {"mode": "overlap", "year": "2026"})
        self.client.post(f"/contracts/{other_contract.pk}/bulk-book/", {"mode": "overlap", "year": "2026"})
        self.client.post(f"/contracts/{self.contract.pk}/clear/", {"mode": "overlap", "year": "2026"})
        assert not TimeOff.objects.filter(contract=self.contract).exists()
        assert TimeOff.objects.filter(contract=other_contract).exists()

    def test_get_not_allowed(self) -> None:
        response = self.client.get(f"/contracts/{self.contract.pk}/clear/")
        assert response.status_code == 405

    def test_other_user_cannot_clear(self) -> None:
        other = User.objects.create_user(username="other")
        self.client.force_login(other)
        response = self.client.post(f"/contracts/{self.contract.pk}/clear/")
        assert response.status_code == 404


class InvoiceViewTests(TestCase):
    # Assigned by the autouse publisher fixture.
    publisher: Publisher

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="test")
        self.client.force_login(self.user)
        today = datetime.datetime.now(tz=datetime.UTC).date()
        self.past_year = today.year - 1
        self.future_year = today.year + 1

        # These pages render a calendar, which asks for both countries' holidays.
        # Registering them keeps the pages rendering the normal path rather than the one taken
        # when the API cannot be reached.
        for year in (self.past_year, self.future_year):
            self.publisher.add_holiday("NL", datetime.date(year, 1, 1), "Nieuwjaarsdag")
            self.publisher.add_holiday("CH", datetime.date(year, 1, 1), "Neujahrstag")
        self.contract = make_contract(
            self.user,
            name="Test",
            seller_country="NL",
            buyer_country="CH",
            max_working_days=200,
            working_hours_per_day=8,
            start_date=datetime.date(self.past_year, 1, 1),
            end_date=datetime.date(self.future_year, 12, 31),
        )

    def _url(self, year: int | None = None, month: int = 1) -> str:
        year = year if year is not None else self.past_year
        return f"/contracts/{self.contract.pk}/invoice/{year}/{month}/"

    def _refused(self, response) -> str:  # noqa: ANN001
        """What Create invoice said, back on the page it was pressed on: the contract's Invoices
        tab, the test client naming no page it came from."""
        message = refused(response, to=reverse("invoice_list", kwargs={"pk": self.contract.pk}))
        assert not Invoice.objects.exists()

        return message

    def test_an_ended_month_is_drawn_up_as_a_draft_and_opened(self) -> None:
        response = self.client.post(self._url(month=1))

        record = Invoice.objects.get()
        self.assertRedirects(
            response, reverse("invoice_detail", kwargs={"pk": record.pk}), fetch_redirect_response=False
        )
        assert (record.state, record.period_start, record.issue_date) == (
            Invoice.State.DRAFT,
            datetime.date(self.past_year, 1, 1),
            today_in_poland(),
        )

    def test_its_first_line_is_the_month_worked(self) -> None:
        """Its weekdays less what was booked off, at the contract's rate, for a description to be typed."""
        self.client.post(self._url(month=2))

        (line,) = Invoice.objects.get().lines.all()
        assert line.description == ""
        assert line.quantity == worked_in(self.contract, self.past_year, 2)

    def test_the_drafts_form_offers_the_currencies_the_server_takes(self) -> None:
        self.client.post(self._url(month=1))
        record = Invoice.objects.get()

        body = self.client.get(reverse("invoice_edit", kwargs={"pk": record.pk})).content.decode()

        offered = re.findall(r'<option value="([A-Z]{3})"[^>]*>\1</option>', body)
        assert offered == [code for code, _ in CURRENCIES]

    def test_nothing_is_drawn_up_by_opening_it(self) -> None:
        """Drawing up stores a document, so it is a POST: a link followed or prefetched stores nothing."""
        response = self.client.get(self._url(month=1))

        assert response.status_code == 405
        assert not Invoice.objects.exists()

    def test_an_in_progress_month_is_refused(self) -> None:
        """A month with days still to be worked has nothing to bill yet.

        Frozen to the middle of the month rather than run against the real date. A month is
        invoiceable from its last working day, so on its last days the current month can be.
        """
        with today_is(datetime.date(self.past_year, 6, 15)):
            response = self.client.post(self._url(year=self.past_year, month=6))

        assert self._refused(response) == (f"Not created: June {self.past_year} can't be invoiced yet.")

    def test_a_future_month_is_refused(self) -> None:
        assert self._refused(self.client.post(self._url(year=self.future_year, month=1))).startswith("Not created")

    def test_a_month_before_the_contract_is_refused(self) -> None:
        response = self.client.post(self._url(year=self.past_year - 5, month=1))

        assert "was not running in" in self._refused(response)

    def test_a_month_that_is_no_month_is_refused(self) -> None:
        response = self.client.post(self._url(month=13))

        assert self._refused(response) == f"Not created: {self.past_year}-13 is not a month."

    def test_a_refusal_goes_back_to_the_page_it_was_pressed_on(self) -> None:
        page = f"http://testserver{reverse('invoices')}"

        response = self.client.post(self._url(month=13), headers={"Referer": page})

        assert refused(response, to=page) == f"Not created: {self.past_year}-13 is not a month."

    def test_another_site_is_not_gone_back_to(self) -> None:
        response = self.client.post(self._url(month=13), headers={"Referer": "https://elsewhere.example/"})

        assert self._refused(response).startswith("Not created")

    def test_other_user_cannot_create(self) -> None:
        other = User.objects.create_user(username="other")
        self.client.force_login(other)

        response = self.client.post(self._url(month=1))

        assert response.status_code == 404
        assert not Invoice.objects.exists()

    @override_settings(DEBUG=True)
    def test_future_month_allowed_when_debug(self) -> None:
        response = self.client.post(self._url(year=self.future_year, month=1))

        assert response.status_code == 302
        assert Invoice.objects.get().period_start == datetime.date(self.future_year, 1, 1)

    def test_monthly_summary_shows_invoice_link_for_ended_month(self) -> None:
        response = self.client.get(f"/contracts/{self.contract.pk}/monthly-summary/")
        self.assertContains(response, "Create invoice")
        self.assertContains(response, f"/invoice/{self.past_year}/1/")

    def test_monthly_summary_hides_invoice_link_for_future_months(self) -> None:
        response = self.client.get(f"/contracts/{self.contract.pk}/monthly-summary/")
        self.assertNotContains(response, f"/invoice/{self.future_year}/1/")

    @override_settings(DEBUG=True)
    def test_monthly_summary_shows_invoice_link_for_all_months_when_debug(self) -> None:
        response = self.client.get(f"/contracts/{self.contract.pk}/monthly-summary/")
        self.assertContains(response, f"/invoice/{self.future_year}/1/")

    def test_the_calendar_carries_no_per_month_invoice_links(self) -> None:
        """Invoices are raised from the Invoices page, not embedded in the calendar."""
        response = self.client.get(f"/contracts/{self.contract.pk}/")

        self.assertNotContains(response, f"/invoice/{self.past_year}/1/")


class HolidayAvailabilityTests(TestCase):
    """The calendar tells apart holidays it could not load from a year that has none.

    Both branches are asserted here because they look identical on the page otherwise: an
    empty calendar is what an outage and a quiet year both produce.
    """

    # Assigned by the autouse publisher fixture.
    publisher: Publisher

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="test")
        self.client.force_login(self.user)
        self.contract = make_contract(
            self.user,
            name="Acme",
            seller_country="NL",
            buyer_country="CH",
            max_working_days=200,
            working_hours_per_day=8,
            start_date=datetime.date(2026, 1, 1),
            end_date=datetime.date(2026, 12, 31),
        )
        self.url = f"/contracts/{self.contract.pk}/"
        # The lists after the contract's year, which can hold its last day.
        for country in ("NL", "CH"):
            self.publisher.add_country_year(country, 2027)

    def test_loaded_holidays_are_shown_without_a_warning(self) -> None:
        self.publisher.add_holiday("NL", datetime.date(2026, 5, 5), "Bevrijdingsdag")
        self.publisher.add_holiday("CH", datetime.date(2026, 8, 1), "Nationalfeiertag")

        response = self.client.get(self.url)

        self.assertContains(response, "Bevrijdingsdag")
        self.assertNotContains(response, "Holidays may be out of date.")

    def test_an_unreachable_api_says_so_rather_than_drawing_an_empty_year(self) -> None:
        """Silence would present a year nobody could fetch as a year with no holidays in it."""
        self.publisher.unreachable(HOLIDAY_API)

        response = self.client.get(self.url)

        self.assertContains(response, "Holidays may be out of date.")

    def test_the_calendar_asks_only_for_the_year_it_shows_and_the_ones_beside_it(self) -> None:
        Contract.objects.update(end_date=datetime.date(2030, 12, 31))
        for year in range(2026, 2031):
            self.publisher.add_holiday("NL", datetime.date(year, 5, 5), f"Bevrijdingsdag {year}")
            self.publisher.add_country_year("CH", year)

        response = self.client.get(self.url, {"year": "2028"})

        self.assertContains(response, "Bevrijdingsdag 2028")
        self.assertNotContains(response, "Holidays may be out of date.")
        assert [request.url.path for request in self.publisher.requests] == [
            f"/api/v3/PublicHolidays/{year}/{country}" for country in ("NL", "CH") for year in (2028, 2027, 2029)
        ]

    def test_a_year_the_api_does_not_cover_is_said_to_have_no_holidays_available(self) -> None:
        """No later try would have them, so they are not said to be out of date, on the first view or the next."""
        Contract.objects.update(end_date=datetime.date(2077, 12, 31))
        self.publisher.refuses_years(2077)

        with self.assertLogs("wad.services", "WARNING"):
            first = self.client.get(self.url, {"year": "2077"})
        second = self.client.get(self.url, {"year": "2077"})

        for response in (first, second):
            self.assertContains(response, "No public holidays available for 2077.")
            self.assertNotContains(response, "Holidays may be out of date.")
        assert [request.url.path for request in self.publisher.requests].count("/api/v3/PublicHolidays/2077/NL") == 1

    def test_a_refused_year_with_holidays_kept_is_out_of_date_rather_than_without_any(self) -> None:
        self.publisher.refuses_years(2026)
        Holiday.objects.create(
            country_code="NL",
            year=2026,
            date=datetime.date(2026, 5, 5),
            name="Bevrijdingsdag",
            fetched_at=timezone.now() - datetime.timedelta(days=60),
        )

        with self.assertLogs("wad.services", "WARNING"):
            response = self.client.get(self.url)

        self.assertContains(response, "Bevrijdingsdag")
        self.assertContains(response, "Holidays may be out of date.")
        self.assertNotContains(response, "No public holidays available for 2026.")

    def test_the_comparison_covers_the_whole_term(self) -> None:
        Contract.objects.update(end_date=datetime.date(2027, 12, 31))
        for year in (2026, 2027):
            self.publisher.add_holiday("NL", datetime.date(year, 5, 5), f"Bevrijdingsdag {year}")
            self.publisher.add_holiday("CH", datetime.date(year, 8, 1), f"Nationalfeiertag {year}")
        for country in ("NL", "CH"):
            self.publisher.add_country_year(country, 2028)

        response = self.client.get(reverse("holiday_comparison", kwargs={"pk": self.contract.pk}))

        for year in (2026, 2027):
            self.assertContains(response, f"Bevrijdingsdag {year}")
            self.assertContains(response, f"Nationalfeiertag {year}")
        self.assertNotContains(response, "Holidays may be out of date.")

    def test_the_comparison_names_the_regions_of_a_regional_holiday(self) -> None:
        self.publisher.add_holiday("CH", datetime.date(2026, 6, 4), "Fronleichnam", ("CH-UR", "CH-LU"))
        self.publisher.add_holiday("CH", datetime.date(2026, 9, 10), "Genfer Bettag", ("CH-GE",))
        self.publisher.add_holiday("NL", datetime.date(2026, 5, 5), "Bevrijdingsdag", types=("School",))

        response = self.client.get(reverse("holiday_comparison", kwargs={"pk": self.contract.pk}))

        self.assertContains(response, "Fronleichnam")
        self.assertContains(response, "Regional: Lucerne, Uri")
        self.assertContains(response, "Not a public holiday", count=1)

    def test_the_comparison_says_when_some_holidays_could_not_be_had(self) -> None:
        self.publisher.unreachable(HOLIDAY_API)

        with self.assertLogs("wad.services", "WARNING"):
            response = self.client.get(reverse("holiday_comparison", kwargs={"pk": self.contract.pk}))

        self.assertContains(response, "Holidays may be out of date.")

    def test_a_day_booked_in_northern_ireland_keeps_its_holiday(self) -> None:
        """Its holidays are kept under GB, which the redrawn day is looked up by too."""
        Buyer.objects.filter(contracts=self.contract).update(country="XI")
        self.publisher.add_holiday("GB", datetime.date(2026, 3, 17), "Saint Patrick's Day")
        self.client.get(self.url)

        response = self.client.post(
            reverse("toggle_day", kwargs={"pk": self.contract.pk, "date": "2026-03-17"}), HTTP_HX_REQUEST="true"
        )

        self.assertContains(response, "Saint Patrick")


class RyczaltFieldTests(TestCase):
    """The rate a contract is taxed at under ryczałt, asked for only under a seller taxed on it."""

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="test")
        self.client.force_login(self.user)
        self.seller = make_seller(self.user, "PL")
        self.seller.taxes_enabled = True
        self.seller.save()
        self.valid_data = {
            "name": "FENNWERK",
            "seller": str(self.seller.pk),
            "buyer": str(make_buyer(self.user).pk),
            "max_working_days": "216",
            "working_hours_per_day": "8",
            "start_date": "2026-10-01",
            "end_date": "2027-06-30",
        }

    def _create(self, **overrides: str):  # noqa: ANN202
        return self.client.post("/contracts/new/", {**self.valid_data, **overrides})

    def test_the_rate_chosen_is_stored_as_a_number(self) -> None:
        """A number rather than a flag, so an issued invoice keeps the rate of its own year."""
        self._create(ryczalt_rate="8.50")

        assert Contract.objects.get().ryczalt_rate == decimal.Decimal("8.50")

    def test_gtu_12_is_asked_of_an_active_vat_payer(self) -> None:
        """Stored only under one, whose option says so for the form to show the box."""
        self._create(ryczalt_rate="12.00", gtu_12="1")
        assert not Contract.objects.get().gtu_12

        self.seller.vat_registered_from = datetime.date(2026, 10, 1)
        self.seller.save()
        contract = Contract.objects.get()
        edit = f"/contracts/{contract.pk}/settings/"
        form = {**self.valid_data, "ryczalt_rate": "12.00"}
        self.client.post(edit, {**form, "gtu_12": "1"})

        contract.refresh_from_db()
        assert contract.gtu_12
        page = self.client.get(edit)
        self.assertContains(page, " data-vat")
        self.assertContains(page, 'name="gtu_12" value="1" checked')

        self.client.post(edit, form)
        contract.refresh_from_db()
        assert not contract.gtu_12

    def test_a_related_party_is_asked_of_an_active_vat_payer(self) -> None:
        self._create(ryczalt_rate="12.00", related_party="1")
        contract = Contract.objects.get()
        assert not contract.related_party

        self.seller.vat_registered_from = datetime.date(2026, 10, 1)
        self.seller.save()
        edit = f"/contracts/{contract.pk}/settings/"
        form = {**self.valid_data, "ryczalt_rate": "12.00"}
        for chosen in ({"related_party": "1"}, {}):
            with self.subTest(chosen=chosen):
                self.client.post(edit, {**form, **chosen})
                contract.refresh_from_db()

                assert contract.related_party is bool(chosen)
                page = self.client.get(edit).content.decode()
                assert ('name="related_party" value="1" checked' in page) is bool(chosen)

    def test_gtu_12_says_what_changing_it_does_to_the_months_filed(self) -> None:
        """Only once an invoice of the contract is in a JPK_V7M filed from here."""
        self.seller.vat_registered_from = datetime.date(2026, 10, 1)
        self.seller.save()
        self._create(ryczalt_rate="12.00")
        contract = Contract.objects.get()
        edit = f"/contracts/{contract.pk}/settings/"
        warning = "If you change these, correct the months already filed."
        invoice = store_invoice(contract, month=datetime.date(2026, 10, 1), currency="EUR")
        Invoice.objects.filter(pk=invoice.pk).update(state=Invoice.State.ISSUED)
        filed = VatReturn.objects.create(
            seller=self.seller,
            year=2026,
            month=11,
            state=VatReturn.State.FILED,
            filed_on="2026-12-10",
            xml=b"<JPK/>",
            to_pay=0,
            carried_over=0,
            carried_in=0,
        )

        self.assertNotContains(self.client.get(edit), warning)

        VatReturn.objects.filter(pk=filed.pk).update(month=10)
        self.assertContains(self.client.get(edit), warning)

        VatReturn.objects.filter(pk=filed.pk).update(xml=b"")
        self.assertNotContains(self.client.get(edit), warning)

    def test_a_new_contract_starts_at_twelve_percent(self) -> None:
        """The rate for services related to software, and every statutory rate offered beside it."""
        body = self.client.get("/contracts/new/").content.decode()

        assert '<option value="12.00" selected>12% · IT services</option>' in body
        assert '<option value="8.50" >8.5% · Other services</option>' in body
        assert "Set by the PKWiU of the service you bill." in body
        assert 'href="/guide/taxes/#month-by-month"' in body

    def test_a_rate_the_act_does_not_set_is_refused(self) -> None:
        response = self._create(ryczalt_rate="11.00")

        self.assertContains(response, "Choose a ryczałt rate.")
        assert not Contract.objects.exists()

    def test_the_rate_is_asked_for_only_under_a_seller_taxed_on_ryczalt(self) -> None:
        """Only that seller's option says so, which is what shows the field, and a contract under
        any other seller stores no rate whatever the form was submitted with."""
        untaxed = make_seller(self.user, "PL")
        abroad = make_seller(self.user, "NL")

        body = self.client.get("/contracts/new/").content.decode()
        for seller in (untaxed, abroad):
            self._create(name=f"Under {seller.country}", seller=str(seller.pk), ryczalt_rate="12.00")

        options = {
            seller: body[body.index(f'value="{seller.pk}"') :].split(">", 1)[0]
            for seller in (self.seller, untaxed, abroad)
        }
        assert "data-ryczalt" in options[self.seller]
        assert "data-ryczalt" not in options[untaxed]
        assert "data-ryczalt" not in options[abroad]
        assert list(Contract.objects.values_list("ryczalt_rate", flat=True)) == [None, None]

    def test_the_edit_form_shows_the_stored_rate(self) -> None:
        """Reopening the form and saving it must not move the rate back to the default."""
        self._create(ryczalt_rate="5.50")
        contract = Contract.objects.get()

        body = self.client.get(f"/contracts/{contract.pk}/settings/").content.decode()

        assert '<option value="5.50" selected>5.5% · Construction</option>' in body

    def test_the_sellers_taxes_keep_its_contracts_rates(self) -> None:
        """Turned off, a rate is kept and not applied; turned on again it is the rate it was, and a
        contract without one starts at 12%."""
        self._create(ryczalt_rate="8.50")
        contract = Contract.objects.get()
        unrated = make_contract(
            self.user,
            seller=self.seller,
            name="Unrated",
            max_working_days=200,
            start_date=datetime.date(2026, 10, 1),
            end_date=datetime.date(2027, 6, 30),
        )
        form = {
            "name": self.seller.name,
            "country": "PL",
            "address": "ul. X 1",
            "nip": "5206611611",
            "invoicing_enabled": "1",
            "business_started_on": "2026-01-01",
            "first_month_month": "1",
            "first_month_year": "2026",
        }

        self.client.post(reverse("seller_edit", kwargs={"pk": self.seller.pk}), form)
        contract = Contract.objects.get(pk=contract.pk)
        assert contract.ryczalt_rate == decimal.Decimal("8.50")
        assert contract.taxed_at is None

        self.client.post(reverse("seller_edit", kwargs={"pk": self.seller.pk}), {**form, "taxes_enabled": "1"})
        contract = Contract.objects.get(pk=contract.pk)
        assert contract.taxed_at == decimal.Decimal("8.50")
        assert Contract.objects.get(pk=unrated.pk).taxed_at == RYCZALT_RATE

    def test_an_invoice_under_a_seller_with_taxes_off_carries_no_rate(self) -> None:
        """The contract keeps its rate, and the invoice states the one applied, which is none."""
        self._create(ryczalt_rate="8.50", invoicing_enabled="1")
        contract = Contract.objects.get()
        self.seller.taxes_enabled = False
        self.seller.save()

        record = store_invoice(contract, month=datetime.date(2026, 10, 1), currency="EUR")

        assert record.ryczalt_rate is None
