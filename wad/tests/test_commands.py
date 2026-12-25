import contextlib
import datetime
import shutil
import time
from decimal import Decimal
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING
from unittest import mock

import pytest
from allauth.account.models import EmailAddress
from allauth.mfa.models import Authenticator
from allauth.mfa.totp.internal.auth import TOTP, format_hotp_value, generate_totp_secret, hotp_value
from django.contrib.auth.models import User
from django.core import mail
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from wad import (
    addons,
    contributions,
    dra,
    ewidencja,
    jpk,
    keys,
    nrb,
    obligations,
    purchases,
    schema,
    vat_exemption,
    vat_payments,
)
from wad.accounts import local_address
from wad.calendar_utils import now_in_poland
from wad.fakes import edeklaracje as fake_edeklaracje
from wad.fakes import elsewhere as fake_elsewhere
from wad.fakes import gateway as fake_gateway
from wad.fakes import ksef as fake_ksef
from wad.jpk_gateway import sending as gateway_sending
from wad.ksef.invoice import VatTreatment
from wad.management.commands import seed_dev
from wad.management.commands.seed_dev import (
    ABROAD_EMAIL,
    ABROAD_MCP_TOKEN,
    CHF_CONTRACT_NAME,
    CONTRACT_NAME,
    DOMESTIC_FEE,
    EMAIL,
    EMPTY_EMAIL,
    ENDED_CONTRACT_NAME,
    EXPIRED_INVITE_EMAIL,
    EXPIRED_INVITE_TOKEN,
    FAKE_KSEF_TOKEN,
    HOURLY_CONTRACT_NAME,
    INVITED_EMAIL,
    KSEF_CONTRACT_NAME,
    MCP_TOKEN,
    PASSWORD,
    RELIEF_CONTRACT_NAME,
    RELIEF_DOMESTIC_BUYER,
    RELIEF_SELLER_NAME,
    RUNNING_CONTRACT_NAME,
    SATURDAY,
    SELLER_NAME,
    TOTP_SECRET,
    TWO_FACTOR_EMAIL,
    UNTRACKED_CONTRACT_NAME,
    USERNAME,
    Command,
)
from wad.models import (
    RYCZALT_RATE,
    ApiToken,
    Buyer,
    CalendarToken,
    Contract,
    ContributionPayment,
    Delivery,
    Filing,
    HealthContributionYear,
    Invite,
    Invoice,
    Seller,
    SocialContributionYear,
    TaxPayment,
    TaxReturn,
    TimeOff,
    VatUeReturn,
    has_taxed_seller,
)
from wad.tests.clock import now_is, today_is
from wad.tests.http import Publisher, no_network, serving

if TYPE_CHECKING:
    from collections.abc import Generator


def _fakes_on(test: TestCase) -> Path:
    """Turn the fakes on for the rest of the test, with a store of their own, and give its path."""
    path = Path(test.enterContext(TemporaryDirectory())) / "fake-submissions" / "db.sqlite3"
    test.enterContext(override_settings(FAKE_SUBMISSIONS=True, FAKES_DB_PATH=path))

    return path


# The business day the seed runs on in the classes that name one. Fixed, so what is seeded and
# what a test works out from today cannot fall either side of a midnight, and so how many months
# of the KSeF contract are over to send is known.
SEEDED_ON = datetime.date(2026, 11, 19)


@contextlib.contextmanager
def _stood_in() -> Generator[Publisher]:
    """What the autouse fixtures give each test, for a class that seeds in setUpTestData, which runs
    before they do: the stand-in for every server, and no pause between the passes that ask NBP again."""
    with serving(Publisher()) as publisher, mock.patch.object(seed_dev, "RATE_PAUSE_SECONDS", 0):
        yield publisher


def _publish_history_rates(publisher: Publisher, until: datetime.date) -> None:
    """A rate on every weekday of the seeded history, so every invoice has its PLN figure and
    last year's register can be filed."""
    day = datetime.date(until.year - 1, 1, 1)
    while day <= until:
        if day.weekday() < SATURDAY:
            publisher.add_rate("CHF", day, "4.5000")
            publisher.add_rate("EUR", day, "4.2500")
            publisher.add_rate("USD", day, "3.6000")
        day += datetime.timedelta(days=1)


@override_settings(DEBUG=True, LOCAL=True)
class SeededDevTests(TestCase):
    """What one run leaves, seeded once for the class: each test starts from what it made, and what
    a test changes goes with the test."""

    @classmethod
    def setUpTestData(cls) -> None:
        super().setUpTestData()

        with _stood_in(), today_is(SEEDED_ON):
            call_command("seed_dev", stdout=StringIO())

    def setUp(self) -> None:
        super().setUp()

        self.enterContext(today_is(SEEDED_ON))

    def _seed(self) -> None:
        call_command("seed_dev", stdout=StringIO())

    def test_the_add_ons_seed_the_dev_user_s_seller(self) -> None:
        """Each run, with the seller whose taxes and invoices the rest of the seed fills in, and the day
        it is worked out from."""
        seeded = []
        first, second = (mock.Mock(spec=addons.Addon) for _ in range(2))
        first.seed.side_effect = lambda *given: seeded.append(("first", *given))
        second.seed.side_effect = lambda *given: seeded.append(("second", *given))

        with mock.patch.object(addons, "installed", return_value=[first, second]):
            self._seed()

        user = User.objects.get(username=USERNAME)
        seller = Seller.objects.get(user=user, name=SELLER_NAME)
        assert seeded == [("first", user, seller, SEEDED_ON), ("second", user, seller, SEEDED_ON)]

    def test_a_month_nbp_gave_no_rate_for_gets_no_vat_ue(self) -> None:
        """Its invoice has no PLN figure, so the month cannot be stated, and waits for it."""
        assert not Invoice.objects.get(contract__name=KSEF_CONTRACT_NAME, state=Invoice.State.ISSUED).revenue_pln
        assert not VatUeReturn.objects.exists()

    def test_creates_staff_user_token_and_contract(self) -> None:
        """A single run creates a staff user, a usable MCP token, and one contract."""
        user = User.objects.get(username=USERNAME)
        assert user.is_staff
        assert ApiToken.objects.get(user=user).name == "Development"
        assert Contract.objects.filter(user=user, name=CONTRACT_NAME).count() == 1

    def test_the_seeded_address_and_password_log_in(self) -> None:
        """Through allauth's login page, without a confirmation email: the address is confirmed."""
        response = self.client.post(reverse("account_login"), {"login": EMAIL, "password": PASSWORD})

        self.assertRedirects(response, reverse("index"))
        assert EmailAddress.objects.get(email=EMAIL).verified
        assert len(mail.outbox) == 0

    def test_the_seeded_mcp_token_reaches_mcp(self) -> None:
        """It is taken as the bearer token."""
        response = self.client.post(
            reverse("mcp"),
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {MCP_TOKEN}",
        )

        assert response.status_code == 200

    def test_idempotent(self) -> None:
        """Running repeatedly does not duplicate the user, token, or contract."""
        self._seed()

        assert User.objects.filter(username=USERNAME).count() == 1
        assert ApiToken.objects.filter(user__username=USERNAME).count() == 1
        assert Contract.objects.filter(name=CONTRACT_NAME).count() == 1

    def test_seeds_the_shapes_a_contract_comes_in(self) -> None:
        """One with no seller at all, one routed through KSeF, one issued outside it, one with
        nothing billed on it yet, one in hours, one whose time is not tracked, and one with a client
        in Poland. Each behaves differently, and a seed with only one of them leaves the rest untested."""
        names = set(Contract.objects.filter(user__username=USERNAME).values_list("name", flat=True))

        assert names == {
            CONTRACT_NAME,
            KSEF_CONTRACT_NAME,
            CHF_CONTRACT_NAME,
            RELIEF_CONTRACT_NAME,
            HOURLY_CONTRACT_NAME,
            UNTRACKED_CONTRACT_NAME,
            RELIEF_DOMESTIC_BUYER["name"],
        }

    def test_the_contract_in_hours_has_hours_logged_and_no_days_off(self) -> None:
        """Up to yesterday, and none of the days off the other contracts carry."""
        hourly = Contract.objects.get(user__username=USERNAME, name=HOURLY_CONTRACT_NAME)
        logged = list(hourly.logged_hours.all())

        assert hourly.tracked_in_hours
        assert logged
        assert all(entry.date < SEEDED_ON for entry in logged)
        assert not hourly.time_off.exists()

    def test_the_contract_in_hours_has_last_month_issued_and_waiting_to_be_paid(self) -> None:
        """Issued two days after the month, as the history's invoices are, billing the hours logged."""
        hourly = Contract.objects.get(user__username=USERNAME, name=HOURLY_CONTRACT_NAME)
        october = datetime.date(2026, 10, 1)
        logged = hourly.logged_hours.filter(date__month=october.month)

        (invoice,) = hourly.invoices.all()

        assert invoice.period_start == october
        assert invoice.state == Invoice.State.ISSUED
        assert invoice.issue_date == datetime.date(2026, 11, 2)
        assert invoice.paid_on is None
        line = invoice.lines.get()
        assert (line.description, line.quantity) == (
            "Software development services",
            sum(entry.hours for entry in logged),
        )

    def test_the_contract_not_tracked_has_two_months_paid_and_the_last_to_invoice(self) -> None:
        untracked = Contract.objects.get(user__username=USERNAME, name=UNTRACKED_CONTRACT_NAME)
        august, september = untracked.invoices.order_by("period_start")

        assert not untracked.tracks_time
        assert (august.period_start, september.period_start) == (datetime.date(2026, 8, 1), datetime.date(2026, 9, 1))
        assert all(invoice.state == Invoice.State.ISSUED and invoice.paid_on for invoice in (august, september))
        assert [line.description for line in september.lines.all()] == [
            "Hosting - September 2026",
            "Backup, per server",
        ]

    def test_seeding_again_adds_no_invoice_once_the_taxes_are_recorded(self) -> None:
        """Its month's ryczałt may be recorded as paid already, which it would leave short."""
        added = Invoice.objects.filter(contract__name__in=(HOURLY_CONTRACT_NAME, UNTRACKED_CONTRACT_NAME))
        added.delete()

        self._seed()

        assert not added.exists()

    def test_every_seeded_seller_with_taxes_invoices_every_contract(self) -> None:
        """Taxes need invoicing, on the seller and on each of its contracts, as the forms store them,
        in every account seeded."""
        assert Seller.objects.filter(taxes_enabled=True).exists()
        assert not Seller.objects.filter(taxes_enabled=True, invoicing_enabled=False).exists()
        assert not Contract.objects.filter(seller__taxes_enabled=True, invoicing_enabled=False).exists()

    def test_seeds_a_history_rather_than_an_empty_contract(self) -> None:
        """A year that is over and one still running, so the annual pages have a year to open.
        The documents are dated when they happened rather than today, which the invoice form
        could not have produced."""
        invoices = Invoice.objects.filter(user__username=USERNAME)
        issued = invoices.filter(state=Invoice.State.ISSUED)

        assert issued.count() >= 12
        assert issued.filter(issue_date__year=SEEDED_ON.year - 1).exists()
        assert invoices.filter(corrects__isnull=False).count() == 1
        assert invoices.filter(state=Invoice.State.DRAFT).count() == 1

    def test_seeds_the_records_the_annual_pages_are_read_from(self) -> None:
        """A taxpayer JPK_EWP can name, contributions to deduct, and a delivery that failed:
        the states worth looking at are the ones nobody would think to create by hand."""
        seller = Seller.objects.get(name=SELLER_NAME)

        assert not seller.missing_for_jpk
        assert not seller.missing_for_dra
        assert ContributionPayment.objects.count() >= 12
        assert TimeOff.objects.exists()
        assert Delivery.objects.filter(error="").exists()
        assert Delivery.objects.exclude(error="").exists()

    def test_seeds_a_taxpayer_partway_through_the_reliefs(self) -> None:
        """The first seller is on full contributions all year, which exercises none of the
        sequence. This one started last month with both reliefs elected, so its year runs
        through ulga na start and its taxes page states a regime that changes."""
        seller = Seller.objects.get(name=RELIEF_SELLER_NAME)
        started = (SEEDED_ON.replace(day=1) - datetime.timedelta(days=1)).replace(day=1)

        assert seller.business_started_on == started
        assert seller.ulga_na_start
        assert seller.preferential_contributions
        assert seller.chorobowe
        assert contributions.regime_on(seller, started) is contributions.Regime.ULGA
        assert not seller.missing_for_dra

    def test_the_relief_seller_has_a_month_whose_dra_is_a_file(self) -> None:
        """Its first month is over and nothing records its DRA as filed, so the month's page
        offers it for ePłatnik."""
        seller = Seller.objects.get(name=RELIEF_SELLER_NAME)
        today = SEEDED_ON
        first = seller.business_started_on
        months = obligations.schedule(seller, first.year, frozenset(), today=today).months  # ty: ignore[missing-union-attribute]
        declared = next(month for month in months if month.month == first.month)  # ty: ignore[missing-union-attribute]

        assert dra.refusal(declared, seller, today=today) == ""
        dra.validate(dra.render(declared, seller, produced_on=today))

    def test_the_seeded_zus_account_is_one_the_form_would_accept(self) -> None:
        """It carries ZUS's constant and the payer's own NIP, so the transfer card states it
        rather than saying nobody has entered one."""
        seller = Seller.objects.get(name=RELIEF_SELLER_NAME)

        assert nrb.valid_zus_account(seller.zus_account, nip=seller.nip)

    def test_the_relief_taxpayer_has_a_contract_to_bill_from(self) -> None:
        """Its own, running from the day the business started, with nothing billed on it yet."""
        contract = Contract.objects.get(name=RELIEF_CONTRACT_NAME)

        assert contract.seller is not None
        assert contract.seller.name == RELIEF_SELLER_NAME
        assert contract.start_date == contract.seller.business_started_on
        assert not Invoice.objects.filter(contract=contract).exists()

    def test_the_relief_taxpayer_has_an_exempt_sale_in_poland_under_the_limit(self) -> None:
        seller = Seller.objects.get(name=RELIEF_SELLER_NAME)
        record = Invoice.objects.get(seller=seller)

        assert (record.state, record.vat_treatment) == (Invoice.State.ISSUED, VatTreatment.EXEMPT)
        assert record.buyer_tax_id == RELIEF_DOMESTIC_BUYER["tax_id"]
        assert vat_exemption.year(seller, SEEDED_ON.year).sold == DOMESTIC_FEE
        assert not vat_exemption.refusal(record)

    def test_seeding_again_leaves_the_history_as_it_was(self) -> None:
        """A second year's worth of invoices on every run would only make the register wrong."""
        seeded = (Invoice.objects.count(), ContributionPayment.objects.count(), Delivery.objects.count())

        self._seed()

        assert (Invoice.objects.count(), ContributionPayment.objects.count(), Delivery.objects.count()) == seeded

    def test_seeding_again_after_a_correction_keeps_one_hand_record(self) -> None:
        """Last year may hold a return produced here beside the one seeded as filed elsewhere; the
        seed records its own once, whatever the year holds besides."""
        seeded = TaxReturn.objects.get(produced_at__isnull=True)
        TaxReturn.objects.create(
            seller=seeded.seller, year=seeded.year, xml=b"<Deklaracja/>", produced_at=timezone.now()
        )

        self._seed()

        assert TaxReturn.objects.filter(produced_at__isnull=True).get() == seeded
        assert TaxReturn.objects.count() == 2

    def test_seeding_again_puts_no_hand_record_beside_a_draft(self) -> None:
        """The seeded record taken off and a first return produced in its place: the seed leaves
        the year as it is."""
        seeded = TaxReturn.objects.get(produced_at__isnull=True)
        seeded.delete()
        draft = TaxReturn.objects.create(
            seller=seeded.seller, year=seeded.year, xml=b"<Deklaracja/>", produced_at=timezone.now()
        )

        self._seed()

        assert list(TaxReturn.objects.all()) == [draft]

    def test_the_dev_user_is_subscribed_to_its_calendar(self) -> None:
        """So the Settings page shows a subscription, carrying both kinds of date."""
        subscription = CalendarToken.objects.get(user__username=USERNAME)

        assert subscription.includes_time_off
        assert subscription.includes_deadlines


@override_settings(DEBUG=True, LOCAL=True)
class SeedDevTests(TestCase):
    """Runs on a database that already holds the dev user, with the seller's token chosen, or on
    another day."""

    publisher: Publisher

    def _seed(self) -> None:
        call_command("seed_dev", stdout=StringIO())

    def test_seeded_in_january_the_relief_seller_started_in_december_and_its_dra_is_a_file(self) -> None:
        """The month it started in falls in the year before, which its DRA is read from."""
        january = datetime.date(2027, 1, 8)

        with today_is(january):
            self._seed()

            seller = Seller.objects.get(name=RELIEF_SELLER_NAME)
            months = obligations.schedule(seller, 2026, frozenset(), today=january).months
            declared = next(month for month in months if month.month == 12)

            assert seller.business_started_on == datetime.date(2026, 12, 1)
            assert not vat_exemption.year(seller, 2026).is_near
            assert dra.refusal(declared, seller, today=january) == ""
            dra.validate(dra.render(declared, seller, produced_on=january))

    def test_seeded_again_in_a_later_month_the_relief_seller_keeps_its_start(self) -> None:
        """Its invoice stays in the business's first month, so the year's months still count it."""
        for day in (SEEDED_ON, SEEDED_ON + datetime.timedelta(days=31)):
            with today_is(day):
                self._seed()

        seller = Seller.objects.get(name=RELIEF_SELLER_NAME)
        record = Invoice.objects.get(seller=seller)

        assert record.period_start == seller.business_started_on == seller.first_month == datetime.date(2026, 10, 1)

    def test_without_the_fakes_the_vat_ue_is_recorded_as_filed_elsewhere(self) -> None:
        """On the 20th after its month, with the rows the month comes to: there is no Ministry here
        to send it to."""
        _publish_history_rates(self.publisher, SEEDED_ON)

        with today_is(SEEDED_ON):
            self._seed()

        filed = VatUeReturn.objects.get()
        assert (filed.year, filed.month) == (2026, 7)
        assert filed.is_filed
        assert filed.is_recorded_by_hand
        assert filed.filed_on == datetime.date(2026, 8, 20)
        assert filed.rows

    def test_promotes_existing_user_to_staff(self) -> None:
        """An existing non-staff user with the dev username is promoted to staff."""
        User.objects.create_user(username=USERNAME, is_staff=False)

        self._seed()

        assert User.objects.get(username=USERNAME).is_staff

    def test_an_exported_token_is_sealed_under_the_dev_users_key(self) -> None:
        """Opened as logging in with the dev password opens it, and not stored as typed."""
        with mock.patch("wad.management.commands.seed_dev.SELLER_KSEF_TOKEN", "sandbox-token"):
            self._seed()

        seller = Seller.objects.get(name=SELLER_NAME)
        assert b"sandbox-token" not in bytes(seller.ksef_token_sealed)
        assert keys.unseal(seller, keys.unlock(seller.user, PASSWORD)) == "sandbox-token"

    def test_seeding_again_without_a_token_keeps_the_one_sealed_before(self) -> None:
        """The key is the dev user's own, opened by the same password each run, so it still opens."""
        with mock.patch("wad.management.commands.seed_dev.SELLER_KSEF_TOKEN", "sandbox-token"):
            self._seed()
        with mock.patch("wad.management.commands.seed_dev.SELLER_KSEF_TOKEN", ""):
            self._seed()

        seller = Seller.objects.get(name=SELLER_NAME)
        assert keys.unseal(seller, keys.unlock(seller.user, PASSWORD)) == "sandbox-token"

    def test_with_the_fakes_on_the_seller_can_send_without_an_exported_token(self) -> None:
        """The fake KSeF takes any token, so the seller is given one and sending is offered."""
        _fakes_on(self)
        with mock.patch("wad.management.commands.seed_dev.SELLER_KSEF_TOKEN", ""):
            self._seed()

        seller = Seller.objects.get(name=SELLER_NAME)
        assert keys.unseal(seller, keys.unlock(seller.user, PASSWORD)) == FAKE_KSEF_TOKEN

    def test_with_the_fakes_on_a_token_sealed_before_is_kept(self) -> None:
        """So turning the fakes off again leaves the seller a token the sandbox takes."""
        with mock.patch("wad.management.commands.seed_dev.SELLER_KSEF_TOKEN", "sandbox-token"):
            self._seed()
        _fakes_on(self)
        with mock.patch("wad.management.commands.seed_dev.SELLER_KSEF_TOKEN", ""):
            self._seed()

        seller = Seller.objects.get(name=SELLER_NAME)
        assert keys.unseal(seller, keys.unlock(seller.user, PASSWORD)) == "sandbox-token"

    def test_with_the_fakes_on_an_exported_token_is_still_the_one_sealed(self) -> None:
        _fakes_on(self)
        with mock.patch("wad.management.commands.seed_dev.SELLER_KSEF_TOKEN", "sandbox-token"):
            self._seed()

        seller = Seller.objects.get(name=SELLER_NAME)
        assert keys.unseal(seller, keys.unlock(seller.user, PASSWORD)) == "sandbox-token"

    def test_without_the_fakes_or_an_exported_token_the_seller_has_none(self) -> None:
        with mock.patch("wad.management.commands.seed_dev.SELLER_KSEF_TOKEN", ""):
            self._seed()

        assert not Seller.objects.get(name=SELLER_NAME).ksef_token_sealed


@override_settings(DEBUG=True, LOCAL=True)
class SubmissionsTestCase(TestCase):
    """What only a service's answer puts a document in, sent to the fakes when they are on.

    Seeded on SEEDED_ON, because how many months of the KSeF contract are over to send depends on it.
    """

    publisher: Publisher

    def setUp(self) -> None:
        super().setUp()

        self.path = _fakes_on(self)
        self.ksef = fake_ksef.Ksef(self.path)
        self.gateway = fake_gateway.Gateway(self.path)

        _publish_history_rates(self.publisher, SEEDED_ON)

    def _seed(self, on: datetime.date = SEEDED_ON) -> str:
        with today_is(on):
            return self._seed_now()

    @staticmethod
    def _seed_now() -> str:
        out = StringIO()
        call_command("seed_dev", stdout=out, no_color=True)

        return out.getvalue()

    def _sent_to_ksef(self) -> list[fake_ksef.ReceivedInvoice]:
        """What the fake KSeF holds of the seeded seller's, without the invoices the joining
        accounts' other tools sent (wad/fakes/elsewhere.py)."""
        return [received for received in self.ksef.invoices() if received.nip == seed_dev.SELLER_NIP]

    def _ksef_invoices(self) -> dict[str, Invoice]:
        """The KSeF contract's invoices by state, but the month issued by hand, whose VAT-UE is filed."""
        return {
            record.state: record
            for record in Invoice.objects.filter(contract__name=KSEF_CONTRACT_NAME).exclude(state=Invoice.State.ISSUED)
        }

    def _log_in(self) -> None:
        """With the password, so the session holds the data key the seller's token is unsealed with."""
        self.client.post(reverse("account_login"), {"login": EMAIL, "password": PASSWORD})


class SeededSubmissionsTests(SubmissionsTestCase):
    """What one run on SEEDED_ON sent to the fakes, seeded once for the class: each test starts from
    what it made, in the database and in a copy of the fakes' store of its own."""

    @classmethod
    def setUpTestData(cls) -> None:
        super().setUpTestData()

        directory = cls.enterClassContext(TemporaryDirectory())
        cls.seeded_fakes = Path(directory) / "db.sqlite3"
        with (
            override_settings(FAKE_SUBMISSIONS=True, FAKES_DB_PATH=cls.seeded_fakes),
            _stood_in() as publisher,
            today_is(SEEDED_ON),
        ):
            _publish_history_rates(publisher, SEEDED_ON)
            call_command("seed_dev", stdout=StringIO())

    def setUp(self) -> None:
        super().setUp()

        self.path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(self.seeded_fakes, self.path)

    def test_the_two_months_before_the_draft_went_to_ksef_one_refused_and_one_in_flight(self) -> None:
        """August refused and September still processing, beside October's draft, and the fake
        holds both as it holds anything it is sent."""
        invoices = self._ksef_invoices()
        refused, in_flight = invoices[Invoice.State.REJECTED], invoices[Invoice.State.SENDING]

        assert invoices[Invoice.State.DRAFT].period_start == datetime.date(2026, 10, 1)
        assert in_flight.period_start == datetime.date(2026, 9, 1)
        assert refused.period_start == datetime.date(2026, 8, 1)
        assert fake_ksef.DEFAULT_REASON in refused.error
        assert {(received.number, received.status) for received in self._sent_to_ksef()} == {
            (refused.number, "refused"),
            (in_flight.number, "processing"),
        }

    def test_the_active_vat_payer_has_one_month_filed_and_paid_and_one_open(self) -> None:
        """Registered in September, with two purchases a month: the German supplier's VAT is deducted,
        with the invoice's PDF kept, and the American's is to pay, 23% of USD 24 at 3.60, beside the
        PLN 3450 on each month's invoice to a client in Poland. October has three purchases in Poland
        too, and one from KSeF waits to be answered. The American's latest, billed ahead, misses its
        payment date. Seeded again, it is as it was."""
        call_command("seed_dev", stdout=StringIO())

        seller = Seller.objects.get(name=seed_dev.VAT_SELLER_NAME)
        bought = [
            (each.tax_point.month, each.supplier_country, each.deduct, hasattr(each, "file"))
            for each in purchases.in_year(seller, 2026)
        ]
        owed = vat_payments.year_owed(seller, 2026, frozenset(), SEEDED_ON, numbers=[9, 10])

        assert not seller.missing_for_jpk_v7m
        assert bought == [
            (9, "US", False, False),
            (9, "DE", True, True),
            (10, "US", False, False),
            (10, "DE", True, True),
            (10, "PL", True, True),
            (10, "PL", True, True),
            (10, "PL", True, True),
            (11, "PL", None, False),
            (12, "US", False, False),
        ]
        assert [each.supplier_name for each, _ in purchases.to_answer(seller)] == [seed_dev.VAT_KSEF_SUPPLIER.name]
        assert [each.invoice_number for each in purchases.missing_payment_date(seller)] == ["US-20261116"]
        assert owed[9].standing.is_settled
        assert (owed[9].to_pay, owed[9].paid_on, owed[9].rest) == (3470, datetime.date(2026, 10, 20), 0)
        filed = seller.vat_returns.get()
        assert filed.filed_on == datetime.date(2026, 10, 20)
        assert b"<DataWytworzeniaJPK>2026-10-20T" in bytes(filed.xml)
        # Less 184 of rent, 28.75 for the car and 1380 for the laptop.
        assert (owed[10].to_pay, owed[10].rest, owed[10].standing.filed) == (1877, 1877, None)
        invoices = Invoice.objects.filter(seller=seller).order_by("period_start")
        assert [(each.vat_treatment, each.gross_total, each.paid_on) for each in invoices] == [
            (VatTreatment.STANDARD, 18450, datetime.date(2026, 10, 29)),
            (VatTreatment.STANDARD, 18450, None),
        ]
        assert [payment.amount for payment in seller.tax_payments.all()] == [DOMESTIC_FEE * RYCZALT_RATE / 100]

    def test_the_invoice_in_flight_is_issued_once_the_fake_accepts_it(self) -> None:
        """Settled from /fake/, then asked about from its page, as the explorer would."""
        in_flight = self._ksef_invoices()[Invoice.State.SENDING]

        assert self.ksef.settle(in_flight.invoice_reference, accepted=True)
        self._log_in()
        response = self.client.get(reverse("invoice_status", kwargs={"pk": in_flight.pk}))

        assert response.status_code == 200
        in_flight.refresh_from_db()
        assert in_flight.state == Invoice.State.ACCEPTED
        assert in_flight.ksef_number

    def test_last_years_jpk_ewp_has_a_correction_refused_and_then_one_in_flight(self) -> None:
        """Refused for its authorising data, code 419, as the gateway refuses a wrong przychód."""
        filings = list(Filing.objects.filter(year=SEEDED_ON.year - 1).order_by("produced_at"))

        assert [filing.state for filing in filings] == [
            Filing.State.FILED,
            Filing.State.REJECTED,
            Filing.State.SENDING,
        ]
        assert "419" in filings[1].error
        assert [document.status for document in self.gateway.documents()] == ["processing", "refused"]

    def test_the_jpk_ewp_in_flight_is_filed_once_the_fake_accepts_it(self) -> None:
        in_flight = Filing.objects.get(state=Filing.State.SENDING)

        assert self.gateway.settle(in_flight.reference_number, accepted=True)
        self._log_in()
        response = self.client.post(reverse("filing_status", kwargs={"pk": in_flight.pk}))

        assert response.status_code == 200
        in_flight.refresh_from_db()
        assert in_flight.state == Filing.State.FILED
        assert in_flight.upo

    def test_seeding_again_sends_nothing_more_and_says_so(self) -> None:
        output = self._seed()

        assert len(self._sent_to_ksef()) == 2
        assert len(self.gateway.documents()) == 2
        assert Filing.objects.count() == 3
        assert f"Nothing sent to KSeF: {self.path} holds invoices sent before." in output
        assert f"Nothing sent to the gateway: {self.path} holds JPK_EWP-" in output

    def test_seeding_again_after_the_seeded_documents_are_deleted_sends_nothing_more(self) -> None:
        """Somebody may delete the draft and whatever was refused, the documents in flight too once
        they are refused from /fake/. The fakes still hold what they were sent."""
        Invoice.objects.filter(
            contract__name=KSEF_CONTRACT_NAME, state__in=[Invoice.State.DRAFT, Invoice.State.REJECTED]
        ).delete()
        Filing.objects.exclude(state=Filing.State.FILED).delete()

        self._seed()

        assert len(self._sent_to_ksef()) == 2
        assert list(self._ksef_invoices()) == [Invoice.State.SENDING]
        assert len(self.gateway.documents()) == 2
        assert list(Filing.objects.values_list("state", flat=True)) == [Filing.State.FILED]

    def test_seeded_after_its_deadline_last_years_pit_28_was_filed_on_15_february(self) -> None:
        assert TaxReturn.objects.get(year=2025).filed_on == datetime.date(2026, 2, 15)

    def test_the_month_before_those_sent_to_ksef_is_issued_and_its_vat_ue_filed_through_the_fake(self) -> None:
        """July, three months before October's draft: issued by hand, paid, and its VAT-UE sent to
        the fake e-Deklaracje as Send sends it and accepted. The seller is registered for VAT-UE
        from the day the contract started."""
        issued = Invoice.objects.get(contract__name=KSEF_CONTRACT_NAME, state=Invoice.State.ISSUED)
        filed = VatUeReturn.objects.get()

        assert issued.period_start == datetime.date(2026, 7, 1)
        assert issued.paid_on is not None
        assert filed.seller.vat_ue_registered_from == datetime.date(2026, 1, 1)
        assert (filed.year, filed.month) == (2026, 7)
        assert filed.is_accepted
        assert filed.rows
        received = fake_edeklaracje.Edeklaracje(self.path).returns()
        assert [(each.name, each.status) for each in received] == [("VAT-UE July 2026", "accepted")]

    def test_seeding_again_sends_no_second_vat_ue(self) -> None:
        self._seed()

        assert VatUeReturn.objects.count() == 1
        assert len(fake_edeklaracje.Edeklaracje(self.path).returns()) == 1


class SeedDevSubmissionsTests(SubmissionsTestCase):
    """Runs on another day, with other answers chosen, or more than once."""

    def test_a_database_seeded_again_from_nothing_is_sent_its_documents_again(self) -> None:
        """A database deleted leaves the fakes' own beside it, holding what the earlier one was sent."""
        self._seed()
        call_command("flush", interactive=False, verbosity=0)

        self._seed()

        assert set(self._ksef_invoices()) == {Invoice.State.DRAFT, Invoice.State.SENDING, Invoice.State.REJECTED}
        assert list(Filing.objects.order_by("produced_at").values_list("state", flat=True)) == [
            Filing.State.FILED,
            Filing.State.REJECTED,
            Filing.State.SENDING,
        ]
        assert len(self._sent_to_ksef()) == 4
        assert len(self.gateway.documents()) == 4

    def test_a_database_seeded_again_from_nothing_months_later_has_a_purchase_to_answer(self) -> None:
        """The invoice the fake KSeF holds from May is from before the new seller was an active VAT payer."""
        self._seed(on=datetime.date(2026, 5, 11))
        call_command("flush", interactive=False, verbosity=0)

        self._seed()

        waiting = purchases.to_answer(Seller.objects.get(name=seed_dev.VAT_SELLER_NAME))
        assert [purchase.supplier_name for purchase, _ in waiting] == [seed_dev.VAT_KSEF_SUPPLIER.name]

    def test_a_file_of_another_year_held_by_the_fake_leaves_last_years_corrections_to_send(self) -> None:
        """Seeded first with the fakes off, then this year's file sent to the fake gateway."""
        with override_settings(FAKE_SUBMISSIONS=False):
            self._seed()
        seller = Seller.objects.get(name=SELLER_NAME)
        with today_is(SEEDED_ON):
            this_year = Command._produced(
                ewidencja.register(seller, SEEDED_ON.year), purpose=jpk.Purpose.FIRST, produced_at=now_in_poland()
            )
            gateway_sending.send(this_year, revenue=Decimal(0))

        self._seed()

        assert list(
            Filing.objects.filter(year=SEEDED_ON.year - 1).order_by("produced_at").values_list("state", flat=True)
        ) == [Filing.State.FILED, Filing.State.REJECTED, Filing.State.SENDING]
        assert len(self.gateway.documents()) == 3

    def test_a_later_run_sends_nothing_more(self) -> None:
        """Seeded in May, the draft bills April, and February and March are sent. Seeded again in
        July, nothing more is sent, though May and June were never invoiced."""
        self._seed(on=datetime.date(2026, 5, 11))
        self._seed(on=datetime.date(2026, 7, 10))

        invoices = self._ksef_invoices()

        assert {state: record.period_start for state, record in invoices.items()} == {
            Invoice.State.DRAFT: datetime.date(2026, 4, 1),
            Invoice.State.SENDING: datetime.date(2026, 3, 1),
            Invoice.State.REJECTED: datetime.date(2026, 2, 1),
        }
        assert len(self._sent_to_ksef()) == 2

    def test_a_send_that_fails_leaves_what_was_chosen_on_the_fakes_page(self) -> None:
        """KSeF's, and then the gateway's, which is sent to only once the invoices are."""
        self.ksef.answer_next(fake_ksef.Outcome.REFUSE_TOKEN)
        self.gateway.answer_next(fake_gateway.Outcome.PROCESS)

        with (
            mock.patch("wad.management.commands.seed_dev.ksef.send", side_effect=RuntimeError("invalid XML")),
            pytest.raises(RuntimeError),
        ):
            self._seed()

        assert self.ksef.next().outcome == fake_ksef.Outcome.REFUSE_TOKEN

        with (
            mock.patch("wad.management.commands.seed_dev.gateway.send", side_effect=RuntimeError("unreachable")),
            pytest.raises(RuntimeError),
        ):
            self._seed()

        assert self.gateway.next() == fake_gateway.Outcome.PROCESS

    def test_what_was_chosen_on_the_fakes_page_is_still_chosen_after_seeding(self) -> None:
        self.ksef.answer_next(fake_ksef.Outcome.REFUSE_TOKEN)
        self.gateway.answer_next(fake_gateway.Outcome.PROCESS)

        self._seed()

        assert self.ksef.next().outcome == fake_ksef.Outcome.REFUSE_TOKEN
        assert self.gateway.next() == fake_gateway.Outcome.PROCESS
        assert {received.status for received in self._sent_to_ksef()} == {"refused", "processing"}

    def test_seeded_before_15_february_the_filed_jpk_ewp_comes_before_its_corrections(self) -> None:
        """Dated now rather than on a 15 February still to come, and in the order they were made."""
        start = datetime.datetime(2027, 1, 20, 10, 0, tzinfo=datetime.UTC)

        with now_is(start):
            self._seed_now()

        filings = list(Filing.objects.order_by("produced_at"))

        assert [filing.state for filing in filings] == [
            Filing.State.FILED,
            Filing.State.REJECTED,
            Filing.State.SENDING,
        ]
        assert filings[0].filed_on == start.date()

    def test_seeded_before_its_deadline_last_years_pit_28_is_left_to_send(self) -> None:
        """As the demo leaves it, so it can be produced and sent to the fake from the first run."""
        self._seed(on=datetime.date(2026, 4, 30))

        assert not TaxReturn.objects.filter(year=2025).exists()

    def test_a_month_before_the_contract_started_is_not_sent(self) -> None:
        """In February the draft bills January, and the contract starts with the year, so the
        months before the draft are not its own: nothing goes to KSeF."""
        self._seed(on=datetime.date(2027, 2, 10))

        assert list(self._ksef_invoices()) == [Invoice.State.DRAFT]
        assert self._sent_to_ksef() == []

    @override_settings(FAKE_SUBMISSIONS=False)
    def test_without_the_fakes_nothing_is_sent(self) -> None:
        """Without them the only services are the real ones, which are never sent a seeded document."""
        self._seed()

        assert not Invoice.objects.filter(state__in=[Invoice.State.SENDING, Invoice.State.REJECTED]).exists()
        assert list(Filing.objects.values_list("state", flat=True)) == [Filing.State.FILED]
        assert not self.path.exists()


# How many of the seeded payments find NBP failing when they are first recorded.
PAYMENTS_FAILING = 3


@override_settings(DEBUG=True, LOCAL=True)
class SeedDevRateTests(TestCase):
    """The PLN figures of the seeded history, from an NBP that fails some of what it is asked."""

    publisher: Publisher

    def setUp(self) -> None:
        super().setUp()

        day = datetime.date(SEEDED_ON.year - 1, 1, 1)
        while day <= SEEDED_ON:
            if day.weekday() < SATURDAY:
                self.publisher.add_rate("CHF", day, "4.5000")
                self.publisher.add_rate("EUR", day, "4.2500")
                self.publisher.add_rate("USD", day, "3.6000")
            day += datetime.timedelta(days=1)

    def _seed(self) -> Seller:
        """With a KSeF token whatever the environment exports, so the seed has no token to ask for
        and what it prints is about NBP alone."""
        out = StringIO()
        with today_is(SEEDED_ON), mock.patch.object(seed_dev, "SELLER_KSEF_TOKEN", "rate-tests"):
            call_command("seed_dev", stdout=out, no_color=True)
        self.output = " ".join(out.getvalue().split())

        return Seller.objects.get(name=SELLER_NAME)

    def test_what_nbp_failed_to_answer_is_asked_again_before_the_taxes_are_recorded(self) -> None:
        """Przychód and payments are all in, so every month of last year is paid."""
        self.publisher.fails("api.nbp.pl", times=6)

        seller = self._seed()

        assert ewidencja.incomplete(seller) == []
        paid = Invoice.objects.filter(seller=seller, paid_on__isnull=False)
        assert paid.exists()
        for record in paid:
            assert record.payment_pln is not None, record.number
        assert TaxPayment.objects.filter(seller=seller, covers__year=SEEDED_ON.year - 1).count() == 12

    def test_payments_nbp_failed_to_convert_are_converted_before_the_taxes_are_recorded(self) -> None:
        """The first payments find NBP failing, so they land with no conversion at first."""
        record_payment = seed_dev.record_payment
        recorded: list[int] = []
        unconverted: list[int] = []

        def failing_at_first(record: Invoice, paid_on: datetime.date | None) -> None:
            recorded.append(record.pk)  # ty: ignore[invalid-argument-type]
            if len(recorded) <= PAYMENTS_FAILING:
                self.publisher.fails("api.nbp.pl", times=1)
            record_payment(record, paid_on)
            if record.payment_pln is None:
                unconverted.append(record.pk)  # ty: ignore[invalid-argument-type]

        with mock.patch.object(seed_dev, "record_payment", side_effect=failing_at_first):
            seller = self._seed()

        paid = Invoice.objects.filter(seller=seller, paid_on__isnull=False)
        assert unconverted
        for record in paid:
            assert record.payment_pln is not None, record.number
        assert TaxPayment.objects.filter(seller=seller, covers__year=SEEDED_ON.year - 1).count() == 12

    def test_an_nbp_out_of_reach_is_given_up_on_after_three_passes_waiting_longer_each_time(self) -> None:
        """The figures stay missing, which the register reports, and the seed still finishes."""
        self.publisher.unreachable("api.nbp.pl")

        with (
            mock.patch.object(seed_dev, "RATE_PAUSE_SECONDS", 2),
            mock.patch.object(seed_dev.time, "sleep") as sleep,
        ):
            seller = self._seed()

        assert sleep.call_args_list == [mock.call(2), mock.call(4)]
        assert ewidencja.incomplete(seller)
        assert "The months they belong to were settled without them" in self.output
        assert "delete the database and seed it again." in self.output

    def test_an_active_vat_payer_with_no_rates_is_left_to_the_next_run(self) -> None:
        """Nothing of it is kept until NBP has the rates of its purchases."""
        with mock.patch.object(purchases, "record_pln"):
            self._seed()
        assert "No Lipowa Software" in self.output
        assert not Seller.objects.filter(name=seed_dev.VAT_SELLER_NAME).exists()

        self._seed()
        assert Seller.objects.get(name=seed_dev.VAT_SELLER_NAME).vat_returns.get().is_filed

    def test_an_invoice_nbp_fails_for_after_the_seed_is_left_to_the_register(self) -> None:
        """Seeding again, with the tax records written, fills nothing and leaves it to the register."""
        self._seed()
        Invoice.objects.filter(contract__name=CHF_CONTRACT_NAME, state=Invoice.State.ISSUED).update(revenue_pln=None)
        self.publisher.unreachable("api.nbp.pl")

        with mock.patch.object(seed_dev.time, "sleep") as sleep:
            self._seed()

        sleep.assert_not_called()
        # Nothing but what is said of the joining accounts on every run.
        joining = [f"{persona.email}: {persona.purpose}." for persona in fake_elsewhere.PERSONAS]
        assert self.output == " ".join(
            ["No histories for the joining accounts: the fakes are off (WAD_FAKE_SUBMISSIONS).", *joining]
        )


@override_settings(DEBUG=True, LOCAL=True)
class SeededAccountsTests(TestCase):
    """The accounts beside the dev user's, seeded once for the class: each test starts from what the run made."""

    @classmethod
    def setUpTestData(cls) -> None:
        super().setUpTestData()

        with _stood_in(), today_is(SEEDED_ON):
            call_command("seed_dev", stdout=StringIO())

    def setUp(self) -> None:
        super().setUp()

        self.enterContext(today_is(SEEDED_ON))

    def _seed(self) -> None:
        call_command("seed_dev", stdout=StringIO())

    def test_every_seeded_account_logs_in_with_the_password(self) -> None:
        for email in (EMAIL, ABROAD_EMAIL, EMPTY_EMAIL):
            with self.subTest(email=email):
                response = self.client.post(reverse("account_login"), {"login": email, "password": PASSWORD})

                self.assertRedirects(response, reverse("index"), fetch_redirect_response=False)
                assert self.client.get(reverse("index"), follow=True).status_code == 200
                self.client.logout()

    def test_the_second_account_is_an_ordinary_user_established_outside_poland(self) -> None:
        """Not staff, offered no tax pages, and with the one address it logs in with."""
        user = User.objects.get(email=ABROAD_EMAIL)

        assert not user.is_staff
        assert not has_taxed_seller(user)
        assert list(EmailAddress.objects.filter(user=user).values_list("email", flat=True)) == [ABROAD_EMAIL]

    def test_the_second_account_has_a_contract_over_and_one_running(self) -> None:
        """Every month of both issued but the running one's latest, which is a draft to edit."""
        user = User.objects.get(email=ABROAD_EMAIL)
        ended = Contract.objects.get(user=user, name=ENDED_CONTRACT_NAME)
        running = Contract.objects.get(user=user, name=RUNNING_CONTRACT_NAME)
        drafts = Invoice.objects.filter(user=user, state=Invoice.State.DRAFT)

        assert ended.end_date < SEEDED_ON <= running.end_date
        assert Invoice.objects.filter(contract=ended).exclude(state=Invoice.State.ISSUED).count() == 0
        assert Invoice.objects.filter(contract=running, state=Invoice.State.ISSUED).exists()
        assert list(drafts) == [Invoice.objects.filter(contract=running).order_by("-period_start").first()]
        assert TimeOff.objects.filter(contract__user=user).exists()

    def test_the_second_accounts_mcp_token_reaches_mcp(self) -> None:
        response = self.client.post(
            reverse("mcp"),
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {ABROAD_MCP_TOKEN}",
        )

        assert response.status_code == 200

    def test_the_empty_account_holds_nothing(self) -> None:
        user = User.objects.get(email=EMPTY_EMAIL)

        assert not Contract.objects.filter(user=user).exists()
        assert not Seller.objects.filter(user=user).exists()
        assert not Buyer.objects.filter(user=user).exists()
        assert not ApiToken.objects.filter(user=user).exists()

    def test_seeding_again_replaces_the_invite_until_it_is_taken_up(self) -> None:
        """Each run makes a fresh token, the last being kept nowhere; once the address has an
        account, no invite is made for it."""
        first = Invite.objects.get(email=INVITED_EMAIL).token_hash
        self._seed()

        assert Invite.objects.get(email=INVITED_EMAIL, used_at__isnull=True).token_hash != first

        User.objects.create_user(username="invited", email=INVITED_EMAIL)
        Invite.objects.all().delete()
        self._seed()

        assert not Invite.objects.filter(email=INVITED_EMAIL).exists()

    def _recovery_codes(self) -> list[str]:
        """The two-factor account's unused recovery codes."""
        recovery = Authenticator.objects.get(user__email=TWO_FACTOR_EMAIL, type=Authenticator.Type.RECOVERY_CODES)

        return recovery.wrap().get_unused_codes()

    def _log_in_with_two_factors(self, code: str) -> None:
        """Log in as the two-factor account: the password, then a code from the app or a recovery code."""
        response = self.client.post(reverse("account_login"), {"login": TWO_FACTOR_EMAIL, "password": PASSWORD})
        self.assertRedirects(response, reverse("mfa_authenticate"), fetch_redirect_response=False)

        response = self.client.post(reverse("mfa_authenticate"), {"code": code})
        self.assertRedirects(response, reverse("index"), fetch_redirect_response=False)

    @override_settings(MFA_TOTP_TOLERANCE=1)
    def test_the_two_factor_account_logs_in_with_a_code_worked_out_from_the_secret(self) -> None:
        """The code oathtool would print for the secret, worked out here the same way: HOTP over the
        current 30-second period. A tolerance of one period either side, so a code made just
        before the period turns is not refused just after."""
        self._log_in_with_two_factors(format_hotp_value(hotp_value(TOTP_SECRET, int(time.time()) // 30)))

        assert self.client.get(reverse("settings")).status_code == 200

    def test_the_staff_account_opens_admin_with_the_password_alone(self) -> None:
        """A local instance asks staff for no second factor, so the dev account opens Admin. The
        two-factor account is an ordinary one."""
        self.client.post(reverse("account_login"), {"login": EMAIL, "password": PASSWORD})

        response = self.client.get(reverse("admin_accounts"))

        assert response.context["admin_access"]
        self.assertContains(response, TWO_FACTOR_EMAIL)
        assert not User.objects.get(email=TWO_FACTOR_EMAIL).is_staff

    def test_the_recovery_codes_are_the_same_on_every_run(self) -> None:
        """Ten of them, the first of which stands in for the app."""
        codes = self._recovery_codes()
        self._seed()

        assert len(codes) == 10
        assert self._recovery_codes() == codes

        self._log_in_with_two_factors(codes[0])

        assert self.client.get(reverse("settings")).status_code == 200

    def test_seeding_again_turns_two_factor_authentication_back_on_with_every_code_unused(self) -> None:
        """As the password is set again, so a run that used a code or turned the app off is undone."""
        codes = self._recovery_codes()
        self._log_in_with_two_factors(codes[0])
        Authenticator.objects.filter(user__email=TWO_FACTOR_EMAIL, type=Authenticator.Type.TOTP).delete()

        self._seed()

        authenticators = Authenticator.objects.filter(user__email=TWO_FACTOR_EMAIL)
        assert {authenticator.type for authenticator in authenticators} == {
            Authenticator.Type.TOTP,
            Authenticator.Type.RECOVERY_CODES,
        }
        recovery = authenticators.get(type=Authenticator.Type.RECOVERY_CODES)
        assert recovery.wrap().get_unused_codes() == codes

    def test_the_link_of_the_expired_invitation_fixes_no_address(self) -> None:
        """Its token is fixed, so the link is the same on every run, and it expired a day ago: the
        page asks for an address, as for anyone signing up."""
        response = self.client.get(f"{reverse('account_signup')}?invite={EXPIRED_INVITE_TOKEN}")

        self.assertNotContains(response, "You will log in as")
        self.assertContains(response, 'name="email"')
        expired = Invite.objects.get(email=EXPIRED_INVITE_EMAIL)
        assert expired.expires_at < timezone.now()
        assert expired.used_at is None


@override_settings(DEBUG=True, LOCAL=True)
class SeedDevAccountsTests(TestCase):
    """Whether the invitation the run makes is mailed."""

    def _seed(self) -> None:
        call_command("seed_dev", stdout=StringIO())

    @override_settings(MAIL_CATCHER=True)
    def test_with_a_mail_catcher_the_invitation_is_mailed_and_its_link_signs_up(self) -> None:
        """The invitation the invite command sends, so the invited address can sign up from its inbox."""
        self._seed()

        [message] = mail.outbox
        link = next(line.strip() for line in message.body.splitlines() if "invite=" in line)
        self.client.get(link.removeprefix(local_address()))
        self.client.post(
            reverse("account_signup"),
            {"email": INVITED_EMAIL, "password1": "a long enough password"},
        )

        assert message.to == [INVITED_EMAIL]
        assert message.subject == "You are invited to Work Another Day"
        assert User.objects.filter(email=INVITED_EMAIL).exists()

    @override_settings(
        MAIL_CATCHER=True,
        MAILERS={
            "default": {
                "BACKEND": "django.core.mail.backends.smtp.EmailBackend",
                "OPTIONS": {"host": "127.0.0.1", "port": 1, "timeout": 5},
            }
        },
    )
    def test_a_catcher_that_cannot_be_reached_is_reported_and_the_seed_goes_on(self) -> None:
        """The server starts only once the seed is done, so a catcher not up yet must not stop it."""
        err = StringIO()

        with no_network():
            call_command("seed_dev", stdout=StringIO(), stderr=err)

        assert err.getvalue().startswith(f"The invitation was not mailed to {INVITED_EMAIL}: ")
        assert Invite.objects.filter(email=INVITED_EMAIL, used_at__isnull=True).exists()

    @override_settings(MAIL_CATCHER=True)
    def test_with_a_mail_catcher_an_address_signed_up_is_not_mailed(self) -> None:
        User.objects.create_user(username="invited", email=INVITED_EMAIL)

        self._seed()

        assert mail.outbox == []

    def test_a_mail_provider_is_not_mailed_the_invitation(self) -> None:
        """The invited address is on a domain that takes no mail, so a provider would bounce it on every run."""
        self._seed()

        assert mail.outbox == []


class LocalAddressTests(SimpleTestCase):
    """Where links handed out by a local instance point, which must be a host it accepts."""

    @override_settings(ALLOWED_HOSTS=[])
    def test_development_names_localhost(self) -> None:
        """Where a browser takes a security key, as it does at no IP address."""
        assert local_address() == "http://localhost:8080"

    @override_settings(ALLOWED_HOSTS=["localhost", "127.0.0.1"])
    def test_a_local_instance_names_a_host_it_answers_to(self) -> None:
        assert local_address() == "http://localhost:8080"

    @override_settings(ALLOWED_HOSTS=["[::1]", "127.0.0.1"])
    def test_an_ipv4_host_comes_before_ipv6_which_make_run_does_not_serve(self) -> None:
        assert local_address() == "http://127.0.0.1:8080"

    @override_settings(ALLOWED_HOSTS=["127.0.0.1"], LOCAL_PORT=7272)
    def test_it_names_the_port_it_is_served_on(self) -> None:
        """`make run` serves the demo on 7272 and says so."""
        assert local_address() == "http://127.0.0.1:7272"

    @override_settings(ALLOWED_HOSTS=[], DEMO=True)
    def test_the_demo_in_development_names_the_application_s_port(self) -> None:
        """`WAD_DEMO=1 make run` serves the demo where the application serves too."""
        assert local_address() == "http://localhost:8080"


class SeedDevDebugGuardTests(TestCase):
    def test_refuses_outside_a_local_instance(self) -> None:
        """On an instance that answers anyone the command aborts rather than plant a known password and token."""
        with pytest.raises(CommandError, match="only runs on a local instance"):
            call_command("seed_dev", stdout=StringIO())

        assert not User.objects.filter(username=USERNAME).exists()


class StaffTests(TestCase):
    """`manage.py staff`: making an account staff, which takes its authenticator app outside a
    local instance, and taking staff away."""

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="holder", email="holder@example.com")

    def _staff(self, *args: str) -> str:
        out = StringIO()
        call_command("staff", *args, stdout=out)

        return out.getvalue()

    def _is_staff(self) -> bool:
        return User.objects.get(pk=self.user.pk).is_staff

    def test_an_account_with_the_app_is_made_staff(self) -> None:
        """Found by its address whatever its case."""
        TOTP.activate(self.user, generate_totp_secret())

        assert self._staff("Holder@Example.com") == "holder@example.com is staff.\n"
        assert self._is_staff()

    def test_an_account_without_the_app_is_refused(self) -> None:
        with pytest.raises(CommandError, match=r"^holder@example.com has no two-factor authentication\. Turn it on"):
            self._staff("holder@example.com")

        assert not self._is_staff()

    @override_settings(LOCAL=True)
    def test_a_local_instance_makes_staff_without_the_app(self) -> None:
        """It asks staff for no second factor (`accounts.has_admin_access`)."""
        self._staff("holder@example.com")

        assert self._is_staff()

    @override_settings(LOCAL=True, DEMO=True)
    def test_the_demo_run_locally_still_takes_the_app(self) -> None:
        with pytest.raises(CommandError, match="has no two-factor authentication"):
            self._staff("holder@example.com")

        assert not self._is_staff()

    def test_remove_takes_staff_away_with_the_app_or_without(self) -> None:
        for app in (False, True):
            User.objects.filter(pk=self.user.pk).update(is_staff=True)
            if app:
                TOTP.activate(self.user, generate_totp_secret())

            assert self._staff("--remove", "holder@example.com") == "holder@example.com is no longer staff.\n", app
            assert not self._is_staff(), app

    def test_an_unknown_address_is_refused(self) -> None:
        with pytest.raises(CommandError, match=r"^No account logs in with nobody@example\.com\.$"):
            self._staff("nobody@example.com")


class HealthContributionTests(TestCase):
    """The one piece of configuration that changes every January and cannot be derived."""

    def _set(self, year: int, wage: str) -> None:
        call_command("health_contribution", f"--year={year}", f"--wage={wage}", stdout=StringIO())

    def test_the_published_years_are_there_already(self) -> None:
        """A fresh instance can place a contribution without anybody entering anything."""
        published = HealthContributionYear.objects.get(year=2026)

        assert published.lower_base == Decimal("5537.18")
        assert published.middle_base == Decimal("9228.64")
        assert published.upper_base == Decimal("16611.55")

    def test_a_year_is_entered(self) -> None:
        self._set(2027, "9700.00")

        assert HealthContributionYear.objects.get(year=2027).middle_base == Decimal("9700.00")

    def test_the_three_bases_are_worked_out_from_the_one_announced_wage(self) -> None:
        """60, 100 and 180 percent of it, so three figures cannot be typed out of agreement."""
        self._set(2027, "9700.00")

        published = HealthContributionYear.objects.get(year=2027)

        assert published.lower_base == Decimal("5820.00")
        assert published.middle_base == Decimal("9700.00")
        assert published.upper_base == Decimal("17460.00")

    def test_the_bases_reproduce_what_zus_published_for_2026(self) -> None:
        """The wage GUS announced for Q4 2025, against the bases ZUS published from it. This is
        what says the right announcement was read: the other figure GUS gives the same day,
        9228.30, produces 5536.98 and would pass unnoticed without a check like this."""
        assert HealthContributionYear.bases(Decimal("9228.64")) == (
            Decimal("5537.18"),
            Decimal("9228.64"),
            Decimal("16611.55"),
        )

    def test_a_year_entered_again_replaces_the_figures(self) -> None:
        """ZUS corrects its own announcements, and two rows for one year would be ambiguous."""
        self._set(2027, "9700.00")
        self._set(2027, "9710.00")

        assert HealthContributionYear.objects.filter(year=2027).count() == 1
        assert HealthContributionYear.objects.get(year=2027).lower_base == Decimal("5826.00")

    def test_the_years_it_knows_are_printed_back(self) -> None:
        """So the write is visible, and so is what the instance can now place."""
        out = StringIO()
        call_command("health_contribution", "--year=2027", "--wage=9700.00", stdout=out)

        assert "2027: 5820.00 / 9700.00 / 17460.00" in out.getvalue()

    def test_a_wage_with_a_part_of_a_grosz_is_refused(self) -> None:
        """No announcement has one, and the bases worked out from it would disagree."""
        with pytest.raises(CommandError, match="not a wage as announced"):
            call_command("health_contribution", "--year=2027", "--wage=9228.607", stdout=StringIO())

        assert not HealthContributionYear.objects.filter(year=2027).exists()

    def test_the_contributions_are_printed_back_to_be_checked_against_zus(self) -> None:
        """9 percent of each base is what ZUS publishes, so it is what catches a wage taken
        from the wrong announcement - the bases themselves are published nowhere to compare."""
        out = StringIO()
        call_command("health_contribution", "--year=2026", "--wage=9228.64", stdout=out)

        assert "498.35 / 830.58 / 1495.04" in out.getvalue()


class SocialContributionTests(TestCase):
    """The two wages that are announced yearly, and the bases the statute takes from them."""

    def _set(self, year: int, minimum_wage: str, forecast_wage: str, from_july: str | None = None) -> str:
        out = StringIO()
        arguments = [f"--year={year}", f"--minimum-wage={minimum_wage}", f"--forecast-wage={forecast_wage}"]
        if from_july is not None:
            arguments.append(f"--minimum-wage-from-july={from_july}")

        call_command("social_contribution", *arguments, stdout=out)

        return out.getvalue()

    def test_the_announced_year_is_there_already(self) -> None:
        """A fresh instance can work a 2026 month out without anybody entering anything."""
        announced = SocialContributionYear.objects.get(year=2026)

        assert announced.minimum_wage == Decimal("4806.00")
        assert announced.minimum_wage_from_july is None
        assert announced.forecast_average_wage == Decimal("9420.00")

    def test_the_bases_are_worked_out_from_the_two_announced_wages(self) -> None:
        """30 and 60 percent of them, so a base cannot be typed out of agreement with the wage
        it comes from. These two are what ZUS published its 2026 contributions from."""
        self._set(2026, "4806.00", "9420.00")
        announced = SocialContributionYear.objects.get(year=2026)

        assert announced.preferential_base_in(datetime.date(2026, 1, 1)) == Decimal("1441.80")
        assert announced.full_base == Decimal("5652.00")

    def test_a_year_is_entered(self) -> None:
        self._set(2027, "4950.00", "9800.00")

        assert SocialContributionYear.objects.get(year=2027).minimum_wage == Decimal("4950.00")

    def test_a_year_entered_again_replaces_the_wages(self) -> None:
        """A minimum wage is proposed before it is fixed, and two rows would be ambiguous."""
        self._set(2027, "4950.00", "9800.00")
        self._set(2027, "5020.00", "9800.00")

        assert SocialContributionYear.objects.filter(year=2027).count() == 1
        assert SocialContributionYear.objects.get(year=2027).minimum_wage == Decimal("5020.00")

    def test_a_july_figure_entered_again_is_cleared(self) -> None:
        """A year re-entered without one no longer steps: keeping the old figure would leave a
        step nobody asked for in a year that has none."""
        self._set(2027, "4950.00", "9800.00", from_july="5100.00")
        self._set(2027, "4950.00", "9800.00")

        assert SocialContributionYear.objects.get(year=2027).minimum_wage_from_july is None

    def test_the_full_base_and_the_components_reproduce_what_zus_published(self) -> None:
        """The 2026 figures ZUS publishes for a payer on full contributions. This is what says
        the wages were read right: nothing else in the output is published anywhere."""
        printed = self._set(2026, "4806.00", "9420.00")

        assert "full base 5652.00: emerytalne 1103.27 / rentowe 452.16 / wypadkowe 94.39" in printed
        assert "chorobowe 138.47 / FP+FS 138.47" in printed

    def test_the_preferential_components_reproduce_what_biznes_gov_pl_published(self) -> None:
        """The same for the preferential base, which biznes.gov.pl publishes component by
        component, the funds among them: they are not owed on a base below the minimum wage."""
        printed = self._set(2026, "4806.00", "9420.00")

        assert "preferential base 1441.80: emerytalne 281.44 / rentowe 115.34 / wypadkowe 24.08" in printed
        assert "chorobowe 35.32 / FP+FS not owed" in printed

    def test_the_years_it_knows_are_printed_back(self) -> None:
        """So the write is visible, and so is what the instance can now work out."""
        printed = self._set(2027, "4950.00", "9800.00")

        assert "2027: minimum wage 4950.00, forecast average wage 9800.00" in printed
        assert "2026: minimum wage 4806.00" in printed

    def test_both_halves_of_a_stepped_year_are_printed(self) -> None:
        """A step is where a year states a plausible wrong base for six months, so both bases
        are printed and the wages they come from are named."""
        printed = self._set(2023, "3490.00", "6935.00", from_july="3600.00")

        assert "2023: minimum wage 3490.00 to June and 3600.00 from July" in printed
        assert "preferential base to June 1047.00" in printed
        assert "preferential base from July 1080.00" in printed


class CheckSchemasTests(TestCase):
    """The check of every stored schema document against what its publisher serves now."""

    # Assigned by the autouse publisher fixture.
    publisher: Publisher

    def _publish_the_stored_copies(self) -> None:
        """Serve every copy at its address, over HTTPS whatever address the schemas name."""
        for name, url in schema.PUBLISHED.items():
            self.publisher.publish(url.replace("http://", "https://", 1), (schema.STORED / name).read_bytes())

    def _check(self) -> str:
        out = StringIO()
        call_command("check_schemas", stdout=out)

        return out.getvalue()

    def test_copies_that_are_what_is_published_pass(self) -> None:
        self._publish_the_stored_copies()

        output = self._check()

        assert output.count("Same") == len(schema.PUBLISHED)
        assert f"All {len(schema.PUBLISHED)} stored schema documents match the published ones." in output

    def test_every_document_is_fetched_over_https(self) -> None:
        """The imports are named over plain HTTP, where a document could be rewritten on the way."""
        self._publish_the_stored_copies()

        self._check()

        assert {request.url.scheme for request in self.publisher.requests} == {"https"}
        assert len(self.publisher.requests) == len(schema.PUBLISHED)

    def test_a_republished_document_fails_naming_it(self) -> None:
        self._publish_the_stored_copies()
        self.publisher.publish("https://www.gov.pl/attachment/67b55c59-e05c-42f0-be4c-28afcca460b6", b"<xsd:schema/>")
        out = StringIO()

        with pytest.raises(CommandError, match="1 differ from what is published and 0 could not be fetched"):
            call_command("check_schemas", stdout=out)

        assert "Differs      Schemat_JPK_EWP(4)_v1-0.xsd" in out.getvalue()

    def test_an_unreachable_publisher_fails_and_the_rest_are_still_compared(self) -> None:
        """What the check reports from outside Poland, where crd.gov.pl drops the connection."""
        self._publish_the_stored_copies()
        self.publisher.unreachable("crd.gov.pl")
        out = StringIO()

        on_crd = sum("crd.gov.pl" in url for url in schema.PUBLISHED.values())
        with pytest.raises(CommandError, match=f"0 differ from what is published and {on_crd} could not be fetched"):
            call_command("check_schemas", stdout=out)

        assert "Not fetched  schemat.xsd: ConnectError: No route to crd.gov.pl." in out.getvalue()
        assert "Same         kedu_5_7.xsd" in out.getvalue()
