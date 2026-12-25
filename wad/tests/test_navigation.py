import datetime
import re
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest import mock

from allauth.mfa.models import Authenticator
from allauth.mfa.recovery_codes.internal.auth import RecoveryCodes
from allauth.mfa.totp.internal.auth import TOTP, generate_totp_secret
from django.conf import settings
from django.contrib.auth.models import User
from django.template.loader import render_to_string
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from wad.addons import Addon
from wad.calendar_utils import today_in_poland
from wad.models import Buyer, Seller
from wad.tests.factories import chosen_parties, make_contract, make_seller, store_invoice
from wad.tests.served import template_files

if TYPE_CHECKING:
    from wad.tests.http import Publisher

TODAY = today_in_poland()
# The W in the logo's mark, drawn inline in the header and footer and in the favicon's file.
MARK = 'd="M8.2 10.5 11.8 22 16 12.8 20.2 22 23.8 10.5"'
START = datetime.date(2026, 1, 1)
END = datetime.date(2026, 12, 31)


class SidebarVisibilityTests(TestCase):
    """Who gets the shell. A visitor who is not logged in gets the public frame instead."""

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="test", email="jan@example.com")

    def test_account_holder_sees_every_section(self) -> None:
        self.client.force_login(self.user)

        response = self.client.get("/contracts/")

        self.assertContains(response, 'href="/contracts/"')
        self.assertContains(response, 'href="/sellers/"')
        self.assertContains(response, 'href="/buyers/"')
        self.assertContains(response, 'href="/settings/"')

    def test_anonymous_gets_no_sidebar(self) -> None:
        response = self.client.get(reverse("guide"))

        assert response.context["nav_sections"] == []
        self.assertNotContains(response, 'id="sidebar"')

    def test_the_account_menu_names_the_account_and_logs_out(self) -> None:
        """Logging out is in the menu under the address, as a button posting the form."""
        self.client.force_login(self.user)

        body = self.client.get("/contracts/").content.decode()
        menu = body[body.index('id="account-menu"') : body.index("</header>")]

        assert "jan@example.com" in menu
        assert reverse("settings") in menu
        assert f'action="{reverse("account_logout")}"' in menu
        assert body.count("Log out") == 1

    def test_the_account_menu_names_the_account_on_a_page_with_an_email_of_its_own(self) -> None:
        """An invoice's page holds an `email` (its step of emailing the buyer); the menu names the
        logged-in account all the same."""
        self.client.force_login(self.user)
        request = self.client.get("/contracts/").wsgi_request

        menu = render_to_string("wad/_account_menu.html", {"user": self.user, "email": "Email to buyer"}, request)

        assert "jan@example.com" in menu
        assert "Email to buyer" not in menu

    def test_anonymous_keeps_login_in_the_header(self) -> None:
        response = self.client.get(reverse("guide"))
        header = response.content.decode().split("<main")[0]

        assert "Log in" in header

    def test_anonymous_finds_the_guide_in_the_header(self) -> None:
        """The guide is public, so a visitor reaches it from the login page and the signup page alike."""
        for path in (reverse("account_signup"), reverse("account_login")):
            response = self.client.get(path)
            assert response.status_code == 200, path
            body = response.content.decode()
            header = body[body.index("<body") : body.index("<main")]

            assert f'href="{reverse("guide")}"' in header, path

    def test_the_login_page_offers_no_way_to_log_in_above_it(self) -> None:
        """It is on the way there already."""
        body = self.client.get(reverse("account_login")).content.decode()
        header = body[body.index("<body") : body.index("<main")]

        assert reverse("index") in header
        assert "Log in" not in header


class FrameTests(TestCase):
    """Every page has the same header and footer, for a visitor and once logged in alike."""

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="test", email="jan@example.com")

    def _header_and_footer(self, path: str) -> tuple[str, str]:
        response = self.client.get(path, follow=True)
        assert response.status_code == 200, path
        body = response.content.decode()
        return body[body.index("<header") : body.index("</header>")], body[body.index("<footer") :]

    def _pages(self) -> list[str]:
        return [reverse("account_login"), reverse("guide"), reverse("account_signup")]

    def test_a_visitor_gets_the_logo_the_guide_and_the_glossary_on_every_page(self) -> None:
        """The header leads to the guide and a way to log in, and under the logo home, as the footer's
        does; the footer to the guide and the glossary too."""
        for path in self._pages():
            header, footer = self._header_and_footer(path)

            assert f'<a href="{reverse("index")}" class="flex items-center gap-2' in header, path
            assert f'<a href="{reverse("index")}" class="flex items-center gap-1.5' in footer, path
            assert MARK in header, path
            assert MARK in footer, path
            assert f'href="{reverse("guide")}"' in header, path
            assert f'href="{reverse("guide")}"' in footer, path
            assert f'href="{reverse("glossary")}" class="link">Glossary</a>' in footer, path
            assert "Log in" not in footer, path

    def test_once_logged_in_every_page_has_the_account_menu_and_the_footer(self) -> None:
        """The app's pages and the guide alike, with nothing in the footer about logging in. Both logos
        lead home."""
        self.client.force_login(self.user)

        for path in ("/", "/contracts/", reverse("settings"), reverse("guide")):
            header, footer = self._header_and_footer(path)

            assert f'<a href="{reverse("index")}" class="flex items-center gap-2' in header, path
            assert f'<a href="{reverse("index")}" class="flex items-center gap-1.5' in footer, path

            assert MARK in header, path
            assert MARK in footer, path
            assert 'id="account-menu"' in header, path
            assert f'href="{reverse("guide")}"' in header, path
            assert f'href="{reverse("glossary")}"' in footer, path
            assert "Log in" not in footer, path

    def test_a_page_drawn_without_a_request_leads_home(self) -> None:
        """A server error's page knows no visitor, so its logo leads where an account holder's does."""
        page = render_to_string("500.html")
        header = page[page.index("<header") : page.index("</header>")]

        assert f'<a href="{reverse("index")}" class="flex items-center gap-2' in header

    def test_the_guide_is_marked_in_the_header_only_while_reading_it(self) -> None:
        """The header's Guide reads as the page you are on in the guide, and as a plain link elsewhere."""
        guide_header, _ = self._header_and_footer(reverse("guide"))
        login_header, _ = self._header_and_footer(reverse("account_login"))

        assert f'href="{reverse("guide")}" class="header-control' in guide_header
        assert 'aria-current="page"' in guide_header
        assert 'aria-current="page"' not in login_header

    def test_the_guide_is_not_in_the_sidebar(self) -> None:
        """The header carries it on every page, so the sidebar's foot holds Settings alone."""
        self.client.force_login(self.user)

        body = self.client.get("/contracts/").content.decode()
        sidebar = body[body.index('id="sidebar"') : body.index("</aside>")]

        assert f'href="{reverse("guide")}"' not in sidebar

    def test_the_footer_sits_at_the_bottom_of_the_window(self) -> None:
        """The body is a column as tall as the window, and the page grows to fill it, in both frames."""
        for logged_in in (False, True):
            if logged_in:
                self.client.force_login(self.user)
            body = self.client.get("/contracts/" if logged_in else reverse("guide")).content.decode()

            assert '<body class="min-h-dvh flex flex-col' in body
            assert '<main class="flex-1' in body
            assert body.index("</main>") < body.index("<footer")

    def test_the_drawer_takes_the_header_out_of_reach_with_the_page(self) -> None:
        """An open drawer covers the header too, so both are marked for static/js/shell.js."""
        self.client.force_login(self.user)

        body = self.client.get("/contracts/").content.decode()

        assert body.count("data-under-drawer") == 2
        assert "data-under-drawer" in body[body.index("<header") : body.index(">", body.index("<header"))]

    def test_the_mark_on_the_page_is_the_favicons(self) -> None:
        """The page draws the mark inline, to colour it, so it must stay the shape the favicon file draws."""
        logo = (Path(settings.BASE_DIR) / "static" / "img" / "logo.svg").read_text()

        assert MARK in logo

    def test_the_favicon_is_the_logo(self) -> None:
        """The SVG for browsers that draw one, and a PNG of it for the rest; both are served."""
        body = self.client.get(reverse("guide")).content.decode()

        assert re.search(r'<link rel="icon" type="image/svg\+xml" href="/static/img/logo\.(\w+\.)?svg">', body)
        assert re.search(
            r'<link rel="icon" type="image/png" sizes="256x256" href="/static/favicon\.(\w+\.)?png">', body
        )
        assert (Path(settings.BASE_DIR) / "static" / "img" / "logo.svg").is_file()
        assert (Path(settings.BASE_DIR) / "static" / "favicon.png").is_file()


class LinkingAddon(Addon):
    """An add-on with a site of its own, which says what each hook was given."""

    footer_note = "Trial"

    def home(self, app_origin: str) -> str:
        return f"{app_origin}/its-site/"

    def visitor_links(self, app_origin: str) -> list[tuple[str, str]]:
        return [("For visitors", f"{app_origin}/for-visitors/")]

    def footer_links(self, app_origin: str) -> list[tuple[str, str]]:
        return [("For everyone", f"{app_origin}/for-everyone/")]

    def account_links(self) -> list[tuple[str, str]]:
        return [("For accounts", "/for-accounts/")]


class SecondLinkingAddon(LinkingAddon):
    def home(self, app_origin: str) -> str:
        return f"{app_origin}/second-site/"

    def visitor_links(self, app_origin: str) -> list[tuple[str, str]]:
        return [("Second's for visitors", f"{app_origin}/seconds-for-visitors/")]

    def footer_links(self, app_origin: str) -> list[tuple[str, str]]:
        return [("Second's for everyone", f"{app_origin}/seconds-for-everyone/")]


class AddonFrameTests(TestCase):
    """What an add-on adds to the header, the footer and the account menu of every page."""

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="test", email="jan@example.com")
        installed = mock.Mock(return_value=[LinkingAddon("its_addon", sys.modules[__name__])])
        self.enterContext(mock.patch("wad.templatetags.addons.addons", installed=installed))

    def _header_and_footer(self) -> tuple[str, str]:
        page = self.client.get(reverse("guide")).content.decode()
        return page[page.index("<header") : page.index("</header>")], page[page.index("<footer") :]

    def test_a_visitor_s_logos_lead_to_its_site(self) -> None:
        header, footer = self._header_and_footer()

        assert '<a href="/its-site/" class="flex items-center gap-2' in header
        assert '<a href="/its-site/" class="flex items-center gap-1.5' in footer

    def test_once_logged_in_the_footer_s_alone_does(self) -> None:
        self.client.force_login(self.user)
        header, footer = self._header_and_footer()

        assert f'<a href="{reverse("index")}" class="flex items-center gap-2' in header
        assert '<a href="/its-site/" class="flex items-center gap-1.5' in footer

    def test_its_links_for_visitors_are_in_their_header_and_footer_alone(self) -> None:
        header, footer = self._header_and_footer()
        self.client.force_login(self.user)
        once_logged_in = "".join(self._header_and_footer())

        assert header.count('<a href="/for-visitors/"') == footer.count('<a href="/for-visitors/"') == 1
        assert header.index("For visitors") < header.index("Guide")
        assert "For visitors" not in once_logged_in

    def test_its_links_for_everyone_end_the_footer(self) -> None:
        _, footer = self._header_and_footer()
        self.client.force_login(self.user)
        _, once_logged_in = self._header_and_footer()

        for each in (footer, once_logged_in):
            assert each.count('<a href="/for-everyone/" class="link">For everyone</a>') == 1
            assert each.index("Glossary") < each.index("For everyone")

    def test_its_links_for_accounts_are_in_the_account_menu(self) -> None:
        visitor, _ = self._header_and_footer()
        self.client.force_login(self.user)
        header, footer = self._header_and_footer()

        menu = header[header.index('id="account-menu"') :]
        assert '<a href="/for-accounts/" role="menuitem" class="menu-item">For accounts</a>' in menu
        assert "/for-accounts/" not in visitor + footer

    def test_a_page_for_another_site_gives_it_the_application_s_address(self) -> None:
        """So the add-on can tell its own pages from the application's, and link into the application."""
        footer = render_to_string("500.html", {"app_origin": "https://app.example.com"}).split("<footer")[1]

        assert 'href="https://app.example.com/its-site/"' in footer
        assert 'href="https://app.example.com/for-everyone/"' in footer
        assert f'href="https://app.example.com{reverse("guide")}"' in footer

    def test_its_note_is_beside_the_logo_in_a_visitor_s_footer_alone(self) -> None:
        """And on a server error's page, which knows no visitor."""
        _, footer = self._header_and_footer()
        error = render_to_string("500.html")
        self.client.force_login(self.user)
        _, once_logged_in = self._header_and_footer()

        assert footer.count("<span>Trial</span>") == 1
        assert error.count("<span>Trial</span>") == 1
        assert "Trial" not in once_logged_in


class SeveralAddonsFrameTests(SimpleTestCase):
    def test_the_logo_leads_to_the_first_that_has_a_site_and_every_one_s_links_are_shown_in_order(self) -> None:
        """One without links, as most add-ons are, adds nothing and hides nothing."""
        module = sys.modules[__name__]
        installed = [
            Addon("without_links", module),
            LinkingAddon("its_addon", module),
            SecondLinkingAddon("second", module),
        ]
        with mock.patch("wad.templatetags.addons.addons", installed=mock.Mock(return_value=installed)):
            header, footer = render_to_string("500.html").split("<footer")

        assert re.findall(r'<a href="([^"]+)" class="header-control', header) == [
            "/for-visitors/",
            "/seconds-for-visitors/",
            reverse("guide"),
        ]
        assert re.findall(r'<a href="([^"]+)"', footer) == [
            "/its-site/",
            "/for-visitors/",
            "/seconds-for-visitors/",
            reverse("guide"),
            reverse("glossary"),
            "/for-everyone/",
            "/seconds-for-everyone/",
        ]


class SidebarActiveSectionTests(TestCase):
    """The section covering the current page is the one marked."""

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
            start_date=TODAY - datetime.timedelta(days=100),
            end_date=TODAY + datetime.timedelta(days=100),
        )

    def _marked_labels(self, path: str) -> list[str]:
        response = self.client.get(path)
        assert response.status_code == 200
        sections = response.context["nav_sections"] + response.context["nav_foot"]
        return [section["label"] for section in sections if section["current"] or section["holds_current"]]

    def test_the_dashboard_marks_dashboard(self) -> None:
        assert self._marked_labels(reverse("index")) == ["Dashboard"]

    def test_contract_list_marks_contracts(self) -> None:
        assert self._marked_labels("/contracts/") == ["Contracts"]

    def test_calendar_marks_contracts(self) -> None:
        assert self._marked_labels(f"/contracts/{self.contract.pk}/") == ["Contracts"]

    def test_contract_settings_marks_contracts(self) -> None:
        assert self._marked_labels(f"/contracts/{self.contract.pk}/settings/") == ["Contracts"]

    def test_invoice_list_marks_contracts(self) -> None:
        assert self._marked_labels(f"/contracts/{self.contract.pk}/invoices/") == ["Contracts"]

    def test_the_invoices_list_marks_invoices(self) -> None:
        assert self._marked_labels(reverse("invoices")) == ["Invoices"]

    def test_an_invoices_pages_mark_invoices_whichever_contract_it_bills(self) -> None:
        """An invoice is opened from the dashboard, the list and its contract's tab alike, so its
        pages are under Invoices rather than under its contract."""
        record = store_invoice(self.contract, month=(TODAY.replace(day=1) - datetime.timedelta(days=1)).replace(day=1))

        for url_name in ("invoice_detail", "invoice_edit"):
            assert self._marked_labels(reverse(url_name, kwargs={"pk": record.pk})) == ["Invoices"], url_name

    def test_the_tax_tabs_and_the_pages_they_open_mark_taxes(self) -> None:
        seller = self.contract.seller
        Seller.objects.filter(pk=seller.pk).update(
            country="PL",
            taxes_enabled=True,
            business_started_on=datetime.date(2024, 1, 1),
            vat_registered_from=datetime.date(2026, 10, 1),
        )
        year = {"pk": seller.pk, "year": 2026}

        for url_name, kwargs in (
            ("vat_list", year),
            ("vat_month", {**year, "month": 10}),
            ("purchase_list", year),
            ("purchase_create", {"pk": seller.pk}),
            ("register_entry_create", {"pk": seller.pk}),
        ):
            assert self._marked_labels(reverse(url_name, kwargs=kwargs)) == ["Taxes"], url_name

    def test_seller_list_marks_sellers(self) -> None:
        assert self._marked_labels("/sellers/") == ["Sellers"]

    def test_seller_create_marks_sellers(self) -> None:
        assert self._marked_labels("/sellers/new/") == ["Sellers"]

    def test_buyer_list_marks_buyers(self) -> None:
        assert self._marked_labels("/buyers/") == ["Buyers"]

    def test_settings_marks_settings(self) -> None:
        assert self._marked_labels("/settings/") == ["Settings"]

    def test_what_settings_opens_about_logging_in_marks_settings(self) -> None:
        """Changing the password needs one to change, so the account is given one."""
        self.user.set_password("devtoken")
        self.user.save()
        self.client.force_login(self.user)

        for url_name in ("account_change_password", "account_reauthenticate"):
            assert self._marked_labels(reverse(url_name)) == ["Settings"], url_name

    def test_the_code_asked_for_on_the_way_to_two_factor_marks_settings(self) -> None:
        """allauth asks for the app's code rather than the password once the app is set up."""
        TOTP.activate(self.user, generate_totp_secret())
        self.client.force_login(self.user)

        assert self._marked_labels(reverse("mfa_reauthenticate")) == ["Settings"]

    def test_replacing_the_app_marks_settings(self) -> None:
        """Opened once a recovery code is given again."""
        TOTP.activate(self.user, generate_totp_secret())
        self.client.force_login(self.user)
        code = RecoveryCodes.activate(self.user).get_unused_codes()[0]
        self.client.post(reverse("mfa_reauthenticate"), {"code": code})

        assert self._marked_labels(reverse("mfa_replace_totp")) == ["Settings"]

    def test_page_outside_every_section_marks_nothing(self) -> None:
        assert self._marked_labels(reverse("account_set_password")) == []

    def test_a_contracts_page_marks_the_contract_under_contracts(self) -> None:
        """The contract's own entry is the page you are on; Contracts holds it."""
        response = self.client.get(f"/contracts/{self.contract.pk}/settings/")
        contracts = response.context["nav_sections"][2]

        assert (contracts["current"], contracts["holds_current"]) == (False, True)
        assert [page["current"] for page in contracts["pages"]] == [True]
        self.assertContains(response, "nav-holds-current")
        self.assertContains(response, 'class="nav-item py-1.5 flex items-baseline justify-between gap-2 nav-current"')

    def test_the_contract_list_marks_contracts_itself(self) -> None:
        contracts = self.client.get("/contracts/").context["nav_sections"][2]

        assert (contracts["current"], contracts["holds_current"]) == (True, False)


class SidebarContractsTests(TestCase):
    """Under Contracts, the contracts running today, folded away until asked for."""

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="test")
        self.client.force_login(self.user)

    def _contract(
        self, name: str, start: datetime.date, end: datetime.date, currency: str = "", *, invoicing: bool = True
    ) -> None:
        make_contract(
            self.user, name=name, start_date=start, end_date=end, currency=currency, invoicing_enabled=invoicing
        )

    def _pages(self) -> list[tuple[str, str]]:
        contracts = self.client.get("/contracts/").context["nav_sections"][2]
        return [(page["label"], page["note"]) for page in contracts["pages"]]

    def test_only_the_contracts_running_today_are_listed(self) -> None:
        day = datetime.timedelta(days=1)
        self._contract("Running", TODAY - day, TODAY + day, "EUR")
        self._contract("Ended", TODAY - 10 * day, TODAY - day)
        self._contract("Starting later", TODAY + day, TODAY + 10 * day)

        assert self._pages() == [("Running", "")]

    def test_a_contract_invoiced_elsewhere_says_so(self) -> None:
        self._contract("Acme", TODAY, TODAY, invoicing=False)

        assert self._pages() == [("Acme", "Invoicing off")]

    def test_the_list_starts_folded(self) -> None:
        self._contract("Acme", TODAY, TODAY)

        body = self.client.get("/contracts/").content.decode()

        assert re.search(r'<div id="contracts-list" hidden', body)
        assert re.search(r'data-toggles="contracts-list"[^>]*aria-expanded="false"', body)

    def test_the_toggle_is_named_for_the_active_contracts(self) -> None:
        self._contract("Acme", TODAY, TODAY)

        body = self.client.get("/contracts/").content.decode()

        assert re.search(r'data-toggles="contracts-list"[^>]*aria-label="Show active contracts"', body)

    def test_the_list_stays_open_as_it_was_last_left(self) -> None:
        """The shell's script writes the cookie as the list is opened or folded."""
        self._contract("Acme", TODAY, TODAY)
        self.client.cookies["wad-nav-contracts"] = "open"

        body = self.client.get("/contracts/").content.decode()

        assert '<div id="contracts-list" class=' in body
        assert re.search(r'data-toggles="contracts-list"[^>]*aria-expanded="true"', body)

    def test_a_contracts_page_leaves_the_list_folded_as_it_was_left(self) -> None:
        """Contracts has a page of its own, so it is marked while the contract it holds is folded
        away. Admin, which has none, shows its list instead (SidebarAdminTests)."""
        self._contract("Acme", TODAY, TODAY)
        self.client.cookies["wad-nav-contracts"] = "folded"
        contract = self.user.contracts.get()  # ty: ignore[missing-attribute]

        body = self.client.get(reverse("calendar", kwargs={"pk": contract.pk})).content.decode()

        assert re.search(r'<div id="contracts-list" hidden', body)
        assert "nav-holds-current" in body

    def test_with_no_contract_running_there_is_nothing_to_fold(self) -> None:
        self.assertNotContains(self.client.get("/contracts/"), "contracts-list")


class SidebarTaxesTests(TestCase):
    """Taxes for an account keeping a Polish taxpayer's taxes, and Settings at the foot for everyone."""

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="test")
        self.client.force_login(self.user)

    def _labels(self) -> tuple[list[str], list[str]]:
        context = self.client.get("/contracts/").context
        return [s["label"] for s in context["nav_sections"]], [s["label"] for s in context["nav_foot"]]

    def test_an_account_without_taxes_has_neither(self) -> None:
        Seller.objects.create(user=self.user, name="Abroad", country="NL")

        assert self._labels() == (["Dashboard", "Invoices", "Contracts", "Buyers", "Sellers"], ["Settings"])

    def test_a_taxed_seller_brings_taxes(self) -> None:
        Seller.objects.create(user=self.user, name="Sarniecki Software", country="PL", taxes_enabled=True)

        assert self._labels() == (
            ["Dashboard", "Invoices", "Contracts", "Buyers", "Sellers", "Taxes"],
            ["Settings"],
        )

    def test_the_bases_are_under_taxes(self) -> None:
        """The figures every account with Taxes is worked out from, marked under it while open."""
        Seller.objects.create(user=self.user, name="Sarniecki Software", country="PL", taxes_enabled=True)

        response = self.client.get(reverse("contribution_bases", kwargs={"year": TODAY.year}))
        taxes = response.context["nav_sections"][-1]

        assert [page["label"] for page in taxes["pages"]] == ["Contribution bases"]
        assert (taxes["current"], taxes["holds_current"], taxes["pages"][0]["current"]) == (False, True, True)


class SidebarAdminTests(TestCase):
    """Admin, at the foot above Settings for staff alone, folding Accounts and the bases under it;
    greyed, saying why, for staff without the authenticator app outside a local instance."""

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="test", is_staff=True)
        self.client.force_login(self.user)
        TOTP.activate(self.user, generate_totp_secret())

    def _sidebar(self, path: str = "/contracts/") -> Any:  # noqa: ANN401
        return self.client.get(path).context

    def _without_app(self) -> None:
        Authenticator.objects.filter(user=self.user).delete()

    def test_staff_find_admin_above_settings(self) -> None:
        """With the app, whether or not its code was given in this session: without it, the
        admin pages ask for it."""
        foot = self._sidebar()["nav_foot"]

        assert [section["label"] for section in foot] == ["Admin", "Settings"]
        assert foot[0]["url"] == reverse("admin_accounts")
        assert foot[0]["icon"] == "shield"
        assert foot[0]["reason"] == ""
        assert [page["label"] for page in foot[0]["pages"]] == ["Accounts", "Contribution bases"]

    def test_staff_without_the_app_find_admin_greyed_saying_why(self) -> None:
        """Not a link, and nothing folded under it."""
        self._without_app()

        response = self.client.get("/contracts/")
        admin = response.context["nav_foot"][0]
        body = response.content.decode()

        assert (admin["label"], admin["reason"], admin["pages"]) == ("Admin", "Requires two-factor authentication.", [])
        assert '<div class="nav-item" role="link" aria-disabled="true">' in body
        assert '<span class="reason">Requires two-factor authentication.</span>' in body
        assert f'href="{reverse("admin_accounts")}"' not in body

    def test_staff_without_the_app_find_the_bases_under_taxes(self) -> None:
        """Read-only there, as for any account with Taxes."""
        self._without_app()
        Seller.objects.create(user=self.user, name="Sarniecki Software", country="PL", taxes_enabled=True)

        context = self._sidebar(reverse("contribution_bases", kwargs={"year": TODAY.year}))
        taxes = context["nav_sections"][-1]

        assert [page["label"] for page in taxes["pages"]] == ["Contribution bases"]
        assert (taxes["holds_current"], taxes["pages"][0]["current"]) == (True, True)

    @override_settings(LOCAL=True)
    def test_a_local_instance_never_greys_it(self) -> None:
        """Staff need no app there (`accounts.has_admin_access`)."""
        self._without_app()
        Seller.objects.create(user=self.user, name="Sarniecki Software", country="PL", taxes_enabled=True)

        context = self._sidebar()

        assert context["nav_foot"][0]["reason"] == ""
        assert [page["label"] for page in context["nav_foot"][0]["pages"]] == [
            "Accounts",
            "Contribution bases",
        ]
        assert [page["label"] for page in context["nav_sections"][-1]["pages"]] == []

    def test_everyone_else_has_settings_alone(self) -> None:
        self.user.is_staff = False
        self.user.save()
        Seller.objects.create(user=self.user, name="Sarniecki Software", country="PL", taxes_enabled=True)

        body = self.client.get("/contracts/").content.decode()

        assert [section["label"] for section in self._sidebar()["nav_foot"]] == ["Settings"]
        assert reverse("admin_accounts") not in body

    def test_staff_with_taxes_find_the_bases_under_admin_alone(self) -> None:
        """Listed once: Taxes does not hold the bases."""
        Seller.objects.create(user=self.user, name="Sarniecki Software", country="PL", taxes_enabled=True)

        context = self._sidebar(reverse("contribution_bases", kwargs={"year": TODAY.year}))
        taxes = context["nav_sections"][-1]
        admin = context["nav_foot"][0]

        assert taxes["label"] == "Taxes"
        assert [page["label"] for page in taxes["pages"]] == []
        assert (taxes["current"], taxes["holds_current"]) == (False, False)
        assert (admin["current"], admin["holds_current"]) == (False, True)
        assert [page["current"] for page in admin["pages"]] == [False, True]

    def test_staff_without_taxes_find_the_bases_under_admin(self) -> None:
        context = self._sidebar()

        assert [section["label"] for section in context["nav_sections"]] == [
            "Dashboard",
            "Invoices",
            "Contracts",
            "Buyers",
            "Sellers",
        ]
        assert context["nav_foot"][0]["pages"][1]["url"] == reverse("bases")

    def test_accounts_is_marked_under_admin_while_open(self) -> None:
        admin = self._sidebar(reverse("admin_accounts"))["nav_foot"][0]

        assert (admin["current"], admin["holds_current"]) == (False, True)
        assert [page["current"] for page in admin["pages"]] == [True, False]

    def test_admin_lands_on_accounts_with_its_list_open(self) -> None:
        """Admin has no page of its own: its link is Accounts, and the list shows there even when
        it was last left folded, with no button to fold it, so Accounts is the page filled and
        Admin is not."""
        self.client.cookies["wad-nav-admin"] = "folded"
        url = self._sidebar()["nav_foot"][0]["url"]

        response = self.client.get(url)
        body = " ".join(response.content.decode().split())

        assert url == reverse("admin_accounts")
        assert response.context["nav_foot"][0]["pages_open"]
        assert not response.context["nav_foot"][0]["foldable"]
        assert '<div id="admin-list" class=' in body
        assert 'data-toggles="admin-list"' not in body
        assert re.search(rf'<a href="{url}" class="nav-item flex items-center gap-3 flex-1 nav-holds-current" >', body)
        assert re.search(rf'<a href="{url}" class="nav-item py-1\.5 [^"]* nav-current" aria-current="page">', body)

    def test_the_bases_under_admin_show_its_list_too(self) -> None:
        self.client.cookies["wad-nav-admin"] = "folded"

        admin = self._sidebar(reverse("contribution_bases", kwargs={"year": TODAY.year}))["nav_foot"][0]

        assert (admin["pages_open"], admin["foldable"]) == (True, False)

    def test_elsewhere_admin_is_folded_as_it_was_left(self) -> None:
        self.client.cookies["wad-nav-admin"] = "folded"

        response = self.client.get("/contracts/")
        admin = response.context["nav_foot"][0]

        assert (admin["pages_open"], admin["foldable"]) == (False, True)
        assert re.search(r'data-toggles="admin-list"[^>]*aria-expanded="false"', response.content.decode())


class SidebarDesignTests(TestCase):
    """Design, the components' page, is at the bottom of the sidebar's sections, above the rule over
    Settings, in development only."""

    def setUp(self) -> None:
        self.client.force_login(User.objects.create_user(username="test"))

    def test_it_is_not_listed_outside_development(self) -> None:
        assert self.client.get("/contracts/").context["nav_bottom"] == []

    @override_settings(DEBUG=True)
    def test_it_is_listed_above_the_rule_in_development(self) -> None:
        context = self.client.get("/contracts/").context

        assert [(section["label"], section["url"]) for section in context["nav_bottom"]] == [("Design", "/design/")]
        assert [section["label"] for section in context["nav_foot"]] == ["Settings"]

    @override_settings(DEBUG=True)
    def test_it_is_marked_while_open(self) -> None:
        assert self.client.get("/design/").context["nav_bottom"][0]["current"]


class ContractRowTests(TestCase):
    """Each contract's row reaches the pages that belong to that contract."""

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

    def test_the_row_opens_the_calendar(self) -> None:
        """The row carries no buttons: its name is the one link, to the calendar."""
        response = self.client.get("/contracts/")

        self.assertContains(response, reverse("calendar", kwargs={"pk": self.contract.pk}))
        self.assertNotContains(response, reverse("contract_settings", kwargs={"pk": self.contract.pk}))
        self.assertNotContains(response, reverse("invoice_list", kwargs={"pk": self.contract.pk}))

    def test_edit_and_invoices_are_reached_from_the_calendar(self) -> None:
        """With no buttons on the row, the pages it does not lead to are found from the calendar."""
        body = self.client.get(f"/contracts/{self.contract.pk}/").content.decode()

        assert reverse("contract_settings", kwargs={"pk": self.contract.pk}) in body
        assert reverse("invoice_list", kwargs={"pk": self.contract.pk}) in body


class SidebarStickyTests(TestCase):
    def test_the_sidebar_sticks_while_the_page_scrolls(self) -> None:
        """Sticking needs its own height, the window's under the header, so it does not stretch to the row.
        The header's height is a variable, as the demo's band makes it taller."""
        user = User.objects.create_user(username="test")
        self.client.force_login(user)

        body = self.client.get("/contracts/").content.decode()
        sidebar = body[body.index('id="sidebar"') : body.index("<main")]

        assert "md:sticky" in sidebar
        assert "md:top-(--header-height)" in sidebar
        assert "md:h-[calc(100dvh-var(--header-height))]" in sidebar


class CalendarPageTests(TestCase):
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
        self.other = make_contract(
            self.user,
            name="Globex",
            seller_country="NL",
            buyer_country="DE",
            max_working_days=200,
            working_hours_per_day=8,
            start_date=datetime.date(2026, 1, 1),
            end_date=datetime.date(2026, 12, 31),
        )

    def _page(self) -> str:
        response = self.client.get(f"/contracts/{self.contract.pk}/")
        assert response.status_code == 200
        return response.content.decode()

    def test_only_this_contract_is_shown(self) -> None:
        """The sidebar reaches the other contracts, so the page does not switch between them."""
        page = self._page()
        main = page[page.index("<main") :]

        assert "Acme" in main
        assert "Globex" not in main

    def test_the_calendar_does_not_create_invoices(self) -> None:
        """That belongs on the Invoices page, next to the invoices it adds to."""
        page = self._page()

        assert "monthly-dialog" not in page
        assert "Create invoice" not in page
        assert "Monthly summary" not in page

    def test_invoices_are_added_from_the_invoices_page(self) -> None:
        response = self.client.get(reverse("invoice_list", kwargs={"pk": self.contract.pk}))
        page = response.content.decode()

        assert page.count('data-opens="monthly-dialog"') == 1
        assert re.search(r">\s*New invoice\s*</button>", page) is not None
        assert reverse("monthly_summary", kwargs={"pk": self.contract.pk}) in page

    def test_a_country_with_no_holidays_published_is_named(self) -> None:
        """Rather than shown with an empty calendar, or as holidays that could not be loaded."""
        Buyer.objects.filter(contracts=self.contract).update(country="IN")
        for year in (2026, 2027):
            self.publisher.add_country_year("NL", year)

        page = self._page()

        assert "No public holidays available for India." in page
        assert "Holidays may be out of date." not in page

    def test_a_country_with_holidays_published_is_not_named(self) -> None:
        assert "No public holidays available" not in self._page()


class PartyRowTests(TestCase):
    def setUp(self) -> None:
        self.user = User.objects.create_user(username="test")
        self.client.force_login(self.user)
        self.seller = Seller.objects.create(
            user=self.user, name="Sarniecki Software", address="ul. Przykladowa 1", country="PL"
        )

    def test_a_party_is_a_row_leading_to_its_page(self) -> None:
        """Its name is the link to its page; nothing else on the row is one."""
        body = self.client.get("/sellers/").content.decode()

        assert (
            f'<a href="{reverse("seller_edit", kwargs={"pk": self.seller.pk})}" class="link font-medium">'
            "Sarniecki Software</a>"
        ) in body
        assert "before:absolute" not in body

    def test_an_empty_list_still_says_so(self) -> None:
        self.seller.delete()

        self.assertContains(self.client.get("/sellers/"), "No sellers yet")

    def test_a_row_names_what_the_party_is_to_the_application(self) -> None:
        """A seller's NIP and whether its token is stored, and how many contracts each bills; a
        buyer's tax number and where its invoices go, each saying none where it has none."""
        buyer = Buyer.objects.create(user=self.user, name="Muster AG", country="CH", email="ap@muster.example")
        make_contract(self.user, seller=self.seller, buyer=buyer, name="One", start_date=START, end_date=END)
        make_contract(self.user, seller=self.seller, buyer=buyer, name="Two", start_date=START, end_date=END)

        sellers = self.client.get("/sellers/").content.decode()
        buyers = self.client.get("/buyers/").content.decode()

        assert '<td class="py-3 px-5 text-muted">Poland</td>' in sellers
        assert sellers.count('<span class="text-subtle">none</span>') == 2
        assert '<td class="py-3 px-5 text-right figures">2</td>' in sellers
        assert '<td class="py-3 px-5 text-muted">Switzerland</td>' in buyers
        assert '<td class="py-3 px-5 text-muted"><span class="text-subtle">none</span></td>' in buyers
        assert '<td class="py-3 px-5 text-muted">ap@muster.example</td>' in buyers
        assert '<td class="py-3 px-5 text-right figures">2</td>' in buyers

    def test_the_lists_go_by_name(self) -> None:
        """Counting each party's contracts must not lose the order they are listed in."""
        Seller.objects.create(user=self.user, name="Zeta", country="NL")
        Seller.objects.create(user=self.user, name="Alpha", country="NL")

        body = self.client.get("/sellers/").content.decode()

        assert re.findall(r'class="link font-medium">([^<]*)</a>', body) == ["Alpha", "Sarniecki Software", "Zeta"]


class PartyFormTests(TestCase):
    """A seller's or a buyer's page: the form, named for the party, with Delete under it."""

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="test")
        self.client.force_login(self.user)
        self.seller = Seller.objects.create(user=self.user, name="Sarniecki Software", country="NL")

    def _page(self, url_name: str, **kwargs: object) -> str:
        return self.client.get(reverse(url_name, kwargs=kwargs)).content.decode()

    def _delete(self, page: str) -> str:
        start = page.index('class="btn btn-danger"')
        return page[page.rindex("<", 0, start) : page.index("</form>", start)]

    def test_a_party_is_named_and_a_new_one_says_what_it_makes(self) -> None:
        assert ">Sarniecki Software</h1>" in self._page("seller_edit", pk=self.seller.pk)
        assert ">New seller</h1>" in self._page("seller_create")
        assert ">New buyer</h1>" in self._page("buyer_create")

    def test_a_new_party_has_nothing_to_delete(self) -> None:
        assert "btn-danger" not in self._page("seller_create")
        assert "btn-danger" not in self._page("buyer_create")

    def test_a_party_in_use_on_nothing_is_deleted_after_a_question(self) -> None:
        """Delete opens a dialog asking for the name, as a contract's does."""
        page = self._page("seller_edit", pk=self.seller.pk)

        assert 'data-opens="delete-dialog">Delete seller</button>' in self._delete(page)
        assert "disabled" not in self._delete(page)
        assert 'id="delete-dialog"' in page

    def test_a_party_on_a_contract_cannot_be_deleted_and_says_why(self) -> None:
        """Greyed, the reason under it, and no form for it to send."""
        make_contract(self.user, seller=self.seller, name="One", start_date=START, end_date=END)
        make_contract(self.user, seller=self.seller, name="Two", start_date=START, end_date=END)

        page = self._page("seller_edit", pk=self.seller.pk)

        assert "disabled>Delete seller</button>" in self._delete(page)
        assert '<span class="reason">In use on 2 contracts.</span>' in self._delete(page)
        assert 'id="delete-dialog"' not in page

    def test_a_party_on_an_invoice_says_so_first(self) -> None:
        """The invoice is what keeps it for good, so it is the reason given."""
        contract = make_contract(self.user, name="One", start_date=START, end_date=END)
        store_invoice(contract, month=datetime.date(2026, 3, 1))

        page = self._page("buyer_edit", pk=contract.buyer.pk)

        assert "disabled>Delete buyer</button>" in self._delete(page)
        assert '<span class="reason">In use on 1 invoice.</span>' in self._delete(page)

    def test_a_new_buyer_starts_with_no_country_chosen(self) -> None:
        """A seller starts in Poland, as most here are; a buyer anywhere, until chosen."""
        buyer = self._page("buyer_create")
        seller = self._page("seller_create")

        assert '<option value="">Choose a country</option>' in buyer
        assert (
            "selected>"
            not in buyer[buyer.index('id="country"') : buyer.index("</select>", buyer.index('id="country"'))]
        )
        assert '<option value="PL" selected>Poland</option>' in seller

    def test_the_quick_add_dialogs_say_what_they_make(self) -> None:
        page = self._page("contract_create")

        assert (
            '<h2 id="new-seller-dialog-title" class="min-w-0 break-words text-lg font-semibold">New seller</h2>' in page
        )
        assert (
            '<h2 id="new-buyer-dialog-title" class="min-w-0 break-words text-lg font-semibold">New buyer</h2>' in page
        )
        assert page.count('<p class="mt-1 text-sm text-muted">The rest can be filled in later.</p>') == 2


class BreadcrumbTests(TestCase):
    def test_no_page_has_breadcrumbs(self) -> None:
        """The sidebar is the way back, so no template draws a trail."""
        trails = [path.name for path in template_files() if "crumbs" in path.read_text()]

        assert not trails, trails


class ValidationStylingTests(TestCase):
    """A refused save has to read as one, on every form that can refuse."""

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="test")
        self.client.force_login(self.user)

    def _refuse(self, url_name: str) -> str:
        response = self.client.post(reverse(url_name), data={"name": ""})
        assert response.status_code == 200, "the save must be refused, not accepted"
        return response.content.decode()

    def test_a_refused_contract_reads_as_an_error(self) -> None:
        make_seller(self.user)

        body = self._refuse("contract_create")

        assert "notice notice-error" in body

    def test_a_refused_seller_reads_the_same_way(self) -> None:
        body = self._refuse("seller_create")

        assert "notice notice-error" in body
        assert "border-l-[3px]" not in body


class RefusedContractKeepsItsInputTests(TestCase):
    """A refused save comes back with what was typed, so nothing has to be entered twice."""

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

    def _refuse(self, **overrides: str) -> str:
        data = {
            "name": "Acme",
            **chosen_parties(self.user, "NL", "CH"),
            "max_working_days": "not a number",
            "working_hours_per_day": "8",
            "start_date": "2027-03-01",
            "end_date": "2027-11-30",
            **overrides,
        }
        response = self.client.post(reverse("contract_settings", kwargs={"pk": self.contract.pk}), data=data)
        assert response.status_code == 200, "the save must be refused, not accepted"
        return response.content.decode()

    def test_the_dates_survive(self) -> None:
        """A date filter cannot format the posted string, and would blank the field."""
        body = self._refuse()

        assert 'value="2027-03-01"' in body
        assert 'value="2027-11-30"' in body

    def test_the_stored_dates_are_not_restored_over_them(self) -> None:
        body = self._refuse()

        assert 'value="2026-01-01"' not in body
        assert 'value="2026-12-31"' not in body

    def test_the_other_fields_survive_too(self) -> None:
        body = self._refuse(name="Renamed")

        assert 'value="Renamed"' in body
        assert "Working days must be a whole number above 0." in body

    def test_an_unedited_form_still_shows_the_stored_dates(self) -> None:
        body = self.client.get(reverse("contract_settings", kwargs={"pk": self.contract.pk})).content.decode()

        assert 'value="2026-01-01"' in body
        assert 'value="2026-12-31"' in body


class FieldNoteTests(TestCase):
    """Fields whose effect is not obvious from the label say what they do."""

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="test")
        self.client.force_login(self.user)

    def _form(self, url_name: str) -> str:
        response = self.client.get(reverse(url_name))
        assert response.status_code == 200
        return response.content.decode()

    def test_the_two_tax_id_fields_are_told_apart(self) -> None:
        """One is structured data for KSeF, the other is printed text. Easily confused, so
        the printed ones are named as the other tax numbers."""
        body = self._form("buyer_create")

        assert '<label for="tax_id">Tax number</label>' in body
        assert "In the EU, the VAT number without the country prefix." in body
        assert '<label for="tax_ids">Other tax numbers</label>' in body
        assert "One per line." in body

    def test_the_cap_says_the_days_off_it_leaves(self) -> None:
        """Beside the field, against this year's weekdays (static/js/tracking.js)."""
        chosen_parties(self.user)
        body = self._form("contract_create")

        assert '<span id="cap-off" class="field-addon"><span id="cap-left"></span></span>' in body
        assert re.search(r'<form id="contract-form"[^>]* data-weekdays="26[0-2]"', body)

    def test_what_a_switch_takes_away_sits_under_it(self) -> None:
        """Enable invoicing hides the rate and the email, and Email invoices hides the wording."""
        chosen_parties(self.user)
        body = self._form("contract_create")
        start = body.index('<div data-needs-invoicing class="flex flex-col gap-5">')
        invoicing = body[start : body.index("</section>", start)]
        start = body.index("data-needs-parties data-needs-invoicing data-needs-email>")
        email = body[start : body.index('<div class="flex flex-wrap gap-3">', start)]

        for field in ('id="rate"', 'id="currency"', 'id="email_invoices"'):
            assert field in invoicing, field
        for field in ('id="invoice_email_subject"', 'id="invoice_email_body"'):
            assert field in email, field


class RequiredFieldMarkingTests(TestCase):
    """Required fields are starred; the star and the attribute must never disagree."""

    LABEL = re.compile(r'<label for="([a-z_]+)"[^>]*>(.*?)</label>', re.DOTALL)
    TAG = re.compile(r"<(?:input|select|textarea)\b[^>]*>", re.DOTALL)

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="test")
        self.client.force_login(self.user)

    def _form(self, url_name: str, **kwargs: object) -> str:
        response = self.client.get(reverse(url_name, kwargs=kwargs) if kwargs else reverse(url_name))
        assert response.status_code == 200
        body = response.content.decode()
        return body[body.index("<form") : body.rindex("</form>")]

    def _starred_and_required(self, form: str) -> tuple[set[str], set[str]]:
        starred = {m.group(1) for m in self.LABEL.finditer(form) if "*" in m.group(2)}
        required = set()
        for tag in self.TAG.finditer(form):
            ident = re.search(r'id="([a-z_]+)"', tag.group(0))
            if ident and re.search(r"\srequired[\s>]", tag.group(0)):
                required.add(ident.group(1))
        return starred, required

    def _forms(self) -> dict[str, str]:
        """Every form that makes something, the setup wizard first, which an account with a seller
        no longer sees, and the contract form, which one with no seller does not see yet."""
        forms = {"setup": self._form("setup")}
        make_seller(self.user)

        return forms | {
            url_name: self._form(url_name) for url_name in ("contract_create", "seller_create", "buyer_create")
        }

    def test_every_star_matches_a_required_field(self) -> None:
        for url_name, form in self._forms().items():
            starred, required = self._starred_and_required(form)

            assert starred, f"{url_name} marks nothing as required"
            assert starred == required, f"{url_name}: starred {starred}, required {required}"

    def test_no_form_explains_the_star(self) -> None:
        """A red asterisk against a label says it on its own, so a legend above the fields only
        spends a line saying what the next line shows."""
        for url_name, form in self._forms().items():
            assert not re.search(r'aria-hidden="true">\*</span>\s*required', form), f"{url_name} still explains it"

    def test_optional_fields_are_not_marked(self) -> None:
        """Two markings for one thing would leave unmarked fields ambiguous."""
        form = self._form("seller_create")

        assert "(optional)" not in form

    def test_the_ksef_token_is_not_starred(self) -> None:
        """It may come later, an invoice not being issued without it, so a star would be a lie.
        The NIP an invoicing seller states is."""
        starred, _ = self._starred_and_required(self._form("seller_create"))

        assert "nip" in starred
        assert "ksef_token" not in starred
