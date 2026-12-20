"""The add-ons (wad.addons): the application without any, the hooks for signing up and for the export, those for
the sidebar, Settings and the dashboard, what they are told of a payment and an account, and what an account
keeps of their kinds of reminder email (the emails themselves are in test_reminders)."""

from __future__ import annotations

import datetime
import decimal
import io
import threading
import zipfile
from typing import TYPE_CHECKING
from unittest import mock

import pytest
from django import forms
from django.contrib.auth.models import User
from django.core.exceptions import ImproperlyConfigured
from django.db import transaction
from django.template import Template
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from wad import accounts, addons, daily_run, dashboard, export, invoicing, notifications, purchases
from wad.accounts import SignupForm
from wad.addons import Addon, EmailKind, SettingsCard
from wad.context_processors import Section
from wad.mcp import tools
from wad.models import EmailReminders, Invoice, Purchase, Seller
from wad.tests.factories import give_admin_access, make_contract, store_invoice

if TYPE_CHECKING:
    from django.http import HttpRequest

    from wad.tests.http import Publisher

D = decimal.Decimal

TODAY = datetime.date(2026, 12, 14)


class WithoutAddonsTests(TestCase):
    """An instance given no add-on lists nothing of one's."""

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="seller", email="seller@example.com", is_staff=True)
        self.client.force_login(self.user)
        give_admin_access(self.client, self.user)
        Seller.objects.create(user=self.user, name="Example Seller", country="PL", taxes_enabled=True)

    def test_the_sidebar_has_the_application_s_pages_alone(self) -> None:
        page = self.client.get(reverse("settings"))

        listed = {section["key"]: section["pages"] for section in page.context["nav_sections"]}
        (admin, _) = page.context["nav_foot"]
        assert listed["taxes"] == []
        assert [each["label"] for each in admin["pages"]] == ["Accounts", "Contribution bases"]

    def test_settings_offers_the_application_s_emails_alone(self) -> None:
        page = self.client.get(reverse("settings"))

        kinds = [kind for kind, *_ in page.context["email_reminders"]]
        assert kinds == ["tax_dates", "overdue_invoices"]

    def test_the_bell_and_the_dashboard_are_drawn(self) -> None:
        notifications.current(self.user, TODAY)
        due = dashboard.taxes_due(self.user, TODAY)

        assert due is not None
        assert all(not date.url for date in due.dates)

    def test_the_tools_are_the_application_s_own(self) -> None:
        assert tools.catalogue() == tools.TOOLS

    def test_there_is_no_run_at_night(self) -> None:
        (run,) = daily_run.runs()

        assert run._at == daily_run.REMIND_AT


class Colour(Addon):
    """A stand-in that asks for a colour at sign-up, and keeps it."""

    def __init__(self) -> None:
        self.name = "colour"
        self.asked: list[tuple[str, dict]] = []

    def signup_fields(self) -> dict[str, forms.Field]:
        return {"colour": forms.CharField(error_messages={"required": "Enter a colour."})}

    def signed_up(self, user: User, answers: dict) -> None:
        self.asked.append((user.email, answers))
        if answers["colour"] == "none":
            raise RuntimeError

    def export_user(self, user: User) -> dict[str, object]:
        return {"colour_of": user.email}

    def export_seller(self, seller: Seller) -> dict[str, object]:
        return {"colour_of_seller": seller.name}


class SignupTests(TestCase):
    """An add-on's field in the sign-up form, and its part of making the account."""

    EMAIL = "new@example.com"

    def setUp(self) -> None:
        self.addon = Colour()
        self.enterContext(mock.patch.object(addons, "installed", return_value=[self.addon]))

    def _sign_up(self, colour: str):  # noqa: ANN202
        posted = {"email": self.EMAIL, "password1": "a-long-and-unusual-passphrase", "colour": colour}

        return self.client.post(reverse("account_signup"), posted)

    def test_its_field_is_drawn_above_the_button(self) -> None:
        page = self.client.get(reverse("account_signup")).content.decode()

        assert page.index('name="password1"') < page.index('name="colour"') < page.index("Create account</button>")

    def test_the_form_is_refused_where_its_field_is(self) -> None:
        refused = self._sign_up("")

        assert "Enter a colour." in refused.content.decode()
        assert not User.objects.exists()
        assert self.addon.asked == []

    def test_it_is_given_the_account_and_the_answer_to_its_field_alone(self) -> None:
        """Not the password."""
        self._sign_up("red")

        assert User.objects.get().email == self.EMAIL
        assert self.addon.asked == [(self.EMAIL, {"colour": "red"})]

    def test_no_account_is_made_where_it_fails(self) -> None:
        with pytest.raises(RuntimeError):
            self._sign_up("none")

        assert self.addon.asked
        assert not User.objects.exists()

    def test_what_it_keeps_of_the_account_and_its_sellers_is_exported_last(self) -> None:
        user = User.objects.create_user(username="seller", email=self.EMAIL)
        Seller.objects.create(user=user, name="Example Seller", country="PL")

        with zipfile.ZipFile(io.BytesIO(), "w") as zipped:
            records = export._records(user, [], {}, zipped)

        (seller,) = records["sellers"]
        assert list(records.items())[-1] == ("colour_of", self.EMAIL)
        assert list(seller.items())[-1] == ("colour_of_seller", "Example Seller")

    def test_the_export_gives_no_key_in_place_of_its_own(self) -> None:
        user = User.objects.create_user(username="seller", email=self.EMAIL)

        Seller.objects.create(user=user, name="Example Seller", country="PL")

        for hook, key in (("export_user", "sellers"), ("export_seller", "purchases")):
            with (
                self.subTest(hook=hook),
                mock.patch.object(self.addon, hook, return_value={key: []}),
                zipfile.ZipFile(io.BytesIO(), "w") as zipped,
                pytest.raises(ImproperlyConfigured, match=key),
            ):
                export._records(user, [], {}, zipped)


class Parcels(Addon):
    """A stand-in with a page, shown to the staff alone, which notes what it is told of."""

    icons = {"parcel": '<path d="M12 22V12"/>'}  # noqa: RUF012

    def __init__(self) -> None:
        self.name = "parcels"
        self.cleared: list[tuple[Invoice | Purchase, datetime.date | None]] = []
        self.deleting: list[tuple[User, bool]] = []

    def sections(self, user: User) -> list[Section]:
        if not user.is_staff:
            return []

        return [Section("parcels", "Parcels", "buyer_list", "parcel", frozenset({"buyer_list"}))]

    def settings_cards(self, request: HttpRequest) -> list[SettingsCard]:
        card = Template('<section class="card">{{ card.count }} parcels, {{ card.colour }}</section>')

        return [SettingsCard(card, {"count": 3, "colour": request.GET.get("colour", "any colour")})]  # ty: ignore[invalid-argument-type]

    def waiting_links(self, user: User) -> list[tuple[str, str]]:
        return [("Pack parcels", "/parcels/"), ("Send parcels", "/parcels/send/")] if user.is_staff else []

    def payment_cleared(self, record: Invoice | Purchase) -> None:
        self.cleared.append((record, type(record).objects.get(pk=record.pk).paid_on))

    def account_deleting(self, user: User) -> None:
        in_transaction = not transaction.get_autocommit()
        self.deleting.append((User.objects.get(pk=user.pk), in_transaction))


class PagesTests(TestCase):
    """What an add-on puts on the application's pages: a section of the sidebar, a card on Settings and
    buttons beside Waiting for payment."""

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="seller", email="seller@example.com", is_staff=True)
        self.seller = Seller.objects.create(user=self.user, name="Example Seller", country="PL", taxes_enabled=True)
        self.client.force_login(self.user)
        self.addon = Parcels()
        self.enterContext(mock.patch.object(addons, "installed", return_value=[self.addon]))

    def _not_staff(self) -> None:
        self.user.is_staff = False
        self.user.save()

    def _issued(self) -> Invoice:
        contract = make_contract(
            self.user,
            name="Example contract",
            seller=self.seller,
            start_date=datetime.date(2026, 1, 1),
            end_date=datetime.date(2026, 12, 31),
            max_working_days=216,
        )
        invoice = store_invoice(contract, month=datetime.date(2026, 11, 1))
        Invoice.objects.filter(pk=invoice.pk).update(state=Invoice.State.ISSUED)

        return invoice

    def test_its_section_follows_taxes(self) -> None:
        page = self.client.get(reverse("settings"))

        assert [section["key"] for section in page.context["nav_sections"]][-2:] == ["taxes", "parcels"]
        assert "Parcels" in page.content.decode()

    def test_its_section_has_its_own_icon(self) -> None:
        page = self.client.get(reverse("settings")).content.decode()

        assert '<path d="M12 22V12"/></svg><span>Parcels</span>' in page

    def test_an_icon_the_application_has_stops_the_start(self) -> None:
        self.addon.icons = {"bell": ""}

        with pytest.raises(ImproperlyConfigured, match="bell"):
            addons.check_installed()

    def test_its_section_is_there_without_taxes(self) -> None:
        Seller.objects.update(taxes_enabled=False)

        page = self.client.get(reverse("settings"))

        assert [section["key"] for section in page.context["nav_sections"]][-2:] == ["sellers", "parcels"]

    def test_its_section_is_marked_on_its_own_page(self) -> None:
        marked = {
            name: self.client.get(reverse(name)).context["nav_sections"][-1]["current"]
            for name in ("buyer_list", "settings")
        }

        assert marked == {"buyer_list": True, "settings": False}

    def test_an_account_it_gives_no_section_has_none(self) -> None:
        self._not_staff()

        page = self.client.get(reverse("settings"))

        assert "parcels" not in [section["key"] for section in page.context["nav_sections"]]

    def test_its_card_comes_last_on_settings(self) -> None:
        page = self.client.get(reverse("settings")).content.decode()

        card = page.index("3 parcels, any colour")
        assert page.index('id="email-reminders"') < card < page.index("Download export")

    def test_its_card_is_drawn_by_the_request(self) -> None:
        page = self.client.get(reverse("settings"), {"colour": "red"}).content.decode()

        assert "3 parcels, red" in page

    def test_its_buttons_are_beside_waiting_for_payment(self) -> None:
        self._issued()

        page = self.client.get(reverse("index")).content.decode()

        heading = page.index("<h2>Waiting for payment</h2>")
        first = page.index('<a href="/parcels/" class="btn btn-secondary">Pack parcels</a>')
        second = page.index('<a href="/parcels/send/" class="btn btn-secondary">Send parcels</a>')
        assert heading < first < second < page.index("<table", heading)

    def test_an_account_it_gives_no_buttons_has_none(self) -> None:
        self._issued()
        self._not_staff()

        page = self.client.get(reverse("index")).content.decode()

        assert "<h2>Waiting for payment</h2>" in page
        assert "parcels" not in page


class ToldTests(TestCase):
    """What an add-on is told of: a payment date cleared, and an account deleted."""

    # Assigned by the autouse publisher fixture.
    publisher: Publisher

    PAID_ON = datetime.date(2026, 12, 10)

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="seller", email="seller@example.com")
        self.seller = Seller.objects.create(user=self.user, name="Example Seller", country="PL", taxes_enabled=True)
        self.addon = Parcels()
        self.enterContext(mock.patch.object(addons, "installed", return_value=[self.addon]))

    def test_an_invoice_s_payment_cleared(self) -> None:
        """Once it is saved. Not a payment recorded, or moved to another day."""
        contract = make_contract(
            self.user,
            name="Example contract",
            seller=self.seller,
            start_date=datetime.date(2026, 1, 1),
            end_date=datetime.date(2026, 12, 31),
            max_working_days=216,
        )
        invoice = store_invoice(contract, month=datetime.date(2026, 11, 1))
        for day in (8, 9):
            self.publisher.add_rate("CHF", datetime.date(2026, 12, day), "4.5000")

        invoicing.record_payment(invoice, self.PAID_ON - datetime.timedelta(days=1))
        invoicing.record_payment(invoice, self.PAID_ON)
        assert self.addon.cleared == []

        invoicing.record_payment(invoice, None)
        assert self.addon.cleared == [(invoice, None)]

    def test_a_purchase_saved_without_a_payment_date(self) -> None:
        """Whether or not it had one before. Not one saved with a date."""
        fields = {
            "supplier_name": "Example Supplier",
            "supplier_country": "DE",
            "invoice_number": "1",
            "invoice_date": self.PAID_ON,
            "received_on": self.PAID_ON,
            "service_end": self.PAID_ON,
            "amount": D("100.00"),
            "currency": "EUR",
            "deduct": True,
        }
        purchase = Purchase(seller=self.seller)

        purchases.store(purchase, {**fields, "paid_on": self.PAID_ON})
        assert self.addon.cleared == []

        purchases.store(purchase, {"paid_on": None})
        purchases.store(purchase, {"description": "Servers"})
        assert self.addon.cleared == [(purchase, None), (purchase, None)]

    def test_an_account_deleted(self) -> None:
        """While the account is still there, and in the transaction that deletes it."""
        accounts.delete_account(self.user)

        ((told, in_transaction),) = self.addon.deleting
        assert told.email == "seller@example.com"
        assert in_transaction
        assert not User.objects.exists()

    def test_an_account_it_fails_to_let_go_of_stays(self) -> None:
        with (
            mock.patch.object(self.addon, "account_deleting", side_effect=RuntimeError),
            pytest.raises(RuntimeError),
        ):
            accounts.delete_account(self.user)

        assert User.objects.get() == self.user
        assert Seller.objects.get() == self.seller


class SameNameTests(SimpleTestCase):
    """Two add-ons, or an add-on and the application, that give one name to two things."""

    def test_names_of_their_own_are_joined(self) -> None:
        assert addons.joined({"email": 1}, [{"colour": 2}, {}, {"size": 3}]) == {"email": 1, "colour": 2, "size": 3}

    def test_a_name_taken_is_refused(self) -> None:
        for added in ([{"email": 2}], [{"colour": 2}, {"colour": 3}]):
            with (
                self.subTest(added=added),
                pytest.raises(ImproperlyConfigured, match=r"there already: (email|colour)\."),
            ):
                addons.joined({"email": 1}, added)

    def test_the_sign_up_form_takes_no_field_in_place_of_its_own(self) -> None:
        addon = mock.Mock(spec=Addon)
        addon.signup_fields.return_value = {"email": forms.CharField()}

        with (
            mock.patch.object(addons, "installed", return_value=[addon]),
            pytest.raises(ImproperlyConfigured, match="email"),
        ):
            SignupForm()


class NightTests(SimpleTestCase):
    """An add-on that fails at night stops neither the others nor the reminders."""

    def setUp(self) -> None:
        self.failing = mock.Mock(spec=Addon)
        self.failing.name = "failing"
        self.failing.run_night.side_effect = RuntimeError
        self.failing.check_night.side_effect = RuntimeError
        self.other = mock.Mock(spec=Addon)
        self.enterContext(mock.patch.object(addons, "installed", return_value=[self.failing, self.other]))

    def test_the_others_work_the_night(self) -> None:
        stop = threading.Event()

        with self.assertLogs("wad.daily_run", "ERROR") as logged:
            daily_run.run_night(stop)

        self.other.run_night.assert_called_once_with(stop)
        assert logged.output[0].startswith("ERROR:wad.daily_run:Add-on failing failed at night\nTraceback")

    def test_the_reminders_go_out(self) -> None:
        stop = threading.Event()
        stop.set()

        with (
            self.assertLogs("wad.daily_run", "ERROR") as logged,
            mock.patch.object(daily_run, "remind") as remind,
        ):
            daily_run.run_reminders(TODAY, stop)

        self.other.check_night.assert_called_once()
        remind.assert_called_once_with(TODAY, stop)
        assert logged.output[0].startswith("ERROR:wad.daily_run:Add-on failing could not check its night\nTraceback")


class Letters(Addon):
    """A stand-in that sends the kinds of email it is given, some of them to staff alone."""

    def __init__(self, name: str, kinds: dict[str, EmailKind], of_staff: dict[str, EmailKind] | None = None) -> None:
        self.name = name
        self.email_kinds = kinds
        self.of_staff = of_staff

    def email_kinds_for(self, user: User) -> dict[str, EmailKind]:
        return super().email_kinds_for(user) if self.of_staff is None or not user.is_staff else self.of_staff


class EmailKindTests(TestCase):
    """The add-ons' kinds of reminder email on Settings, and the account's choice of them."""

    ONE = EmailKind("One", "One: every day.")
    TWO = EmailKind("Two", "")

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="seller", email="seller@example.com")
        self.client.force_login(self.user)

    def _install(self, *installed: Addon) -> None:
        self.enterContext(mock.patch.object(addons, "installed", return_value=list(installed)))

    def _settings(self) -> str:
        return " ".join(self.client.get(reverse("settings")).content.decode().split())

    def _off(self) -> list[str]:
        return EmailReminders.objects.get(user=self.user).addon_kinds_off

    def test_one_turned_off_and_on_leaves_the_other(self) -> None:
        self._install(Letters("first", {"one": self.ONE}), Letters("second", {"two": self.TWO}))

        for data in ({"kind": "one"}, {"kind": "two"}, {"kind": "two"}, {"kind": "one", "on": "1"}):
            self.client.post(reverse("save_email_reminders"), data)

        assert self._off() == ["two"]

    def test_they_follow_the_application_s_in_the_order_of_the_add_ons(self) -> None:
        """Each with its label, and the hint with the sentences of those that have one."""
        self._install(Letters("first", {"two": self.TWO}), Letters("second", {"one": self.ONE}))

        page = self.client.get(reverse("settings"))

        assert [key for key, *_ in page.context["email_reminders"]] == ["tax_dates", "overdue_invoices", "two", "one"]
        body = " ".join(page.content.decode().split())
        assert body.index(">Two</label>") < body.index(">One</label>")
        assert "Tax dates: 5 days before. Overdue invoices: the day after the due date. One: every day.<" in body

    def test_a_kind_offered_to_some_is_shown_and_saved_for_them_alone(self) -> None:
        self._install(Letters("first", {}, of_staff={"one": self.ONE}))

        assert ">One</label>" not in self._settings()
        assert self.client.post(reverse("save_email_reminders"), {"kind": "one"}).status_code == 400

        self.user.is_staff = True
        self.user.save()

        assert ">One</label>" in self._settings()
        assert self.client.post(reverse("save_email_reminders"), {"kind": "one"}).status_code == 302
        assert self._off() == ["one"]

    def test_a_kind_with_a_reason_is_disabled_and_not_saved(self) -> None:
        """The reason is said once, under the last in a row of the kinds it holds for."""
        kinds = {key: EmailKind(key.title(), "", "Add a letterbox first.") for key in ("one", "two")}
        self._install(Letters("first", kinds), Letters("second", {"three": EmailKind("Three", "")}))

        body = self._settings()

        disabled = {key: f'id="{key}" name="on" value="1" class="check" checked disabled>' in body for key in kinds}
        assert disabled == {"one": True, "two": True}
        assert 'id="three" name="on" value="1" class="check" checked>' in body
        assert body.count("Add a letterbox first.") == 1
        assert '>Two</label> <span class="reason">Add a letterbox first.</span> </form>' in body

        refused = self.client.post(reverse("save_email_reminders"), {"kind": "one"})

        assert refused.status_code == 400
        assert "Not saved. Add a letterbox first." in refused.content.decode() + str(refused.headers)
        assert not EmailReminders.objects.exists()

    def test_a_key_taken_is_refused(self) -> None:
        """By another add-on's kind or the application's."""
        one = Letters("first", {"one": self.ONE})
        for other in ({"one": self.TWO}, {"tax_dates": self.TWO}):
            with (
                self.subTest(other=other),
                mock.patch.object(addons, "installed", return_value=[one, Letters("second", other)]),
                pytest.raises(ImproperlyConfigured, match=next(iter(other))),
            ):
                self._settings()
