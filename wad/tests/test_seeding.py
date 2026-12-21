"""A demo account's year of history (wad/seeding.py), seeded as the account is made from its invitation.

The history goes through what the pages use: every invoice is sent to the fake KSeF and accepted,
paid as Record payment records it, and its ZUS and ryczałt are what the schedule states. So what
is checked here is what a visitor reads off the pages: every month that fell due is settled, last
year's JPK_EWP is left to the visitor, last month waits for the visitor to invoice it, and so does
this month.
"""

from __future__ import annotations

import datetime
import logging
import pathlib
import re
import shutil
import tempfile
from decimal import Decimal
from io import StringIO

import pytest
from allauth.account.models import EmailAddress
from django.contrib.auth.models import User
from django.core import mail
from django.core.cache import cache
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import Client, SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from wad import ewidencja, keys, nbp, notifications, obligations, pit28, seeding, vatue
from wad.accounts import SEED_FAILED, TOO_MANY_SIGNUPS, invite, local_address
from wad.calendar_utils import POLAND_TZ
from wad.fakes import edeklaracje as fake_edeklaracje
from wad.fakes import ksef as fake_ksef
from wad.mail import undeliverable_reason
from wad.management.commands import seed_demo
from wad.management.commands.seed_dev import INVITED_EMAIL
from wad.management.commands.seed_dev import PASSWORD as PASSWORD_DEV
from wad.models import (
    Contract,
    ContributionDeclaration,
    ContributionPayment,
    Filing,
    Invite,
    Invoice,
    NbpRate,
    Seller,
    SocialContributionYear,
    TaxReturn,
    TimeOff,
    VatUeReturn,
)
from wad.nip import PATTERN as NIP_PATTERN
from wad.tests.clock import now_is, today_is
from wad.tests.emails import html_of
from wad.tests.http import Publisher, serving

INVITED = "Visitor@example.com"
PASSWORD = "a long enough password"
RATE = "4.5000"
EUR_RATE = "4.2500"

# The proxy's own address, which ends X-Forwarded-For for every visitor.
PROXY_IP = "198.51.100.7"

# A day late in a month, after its 20th: last year complete, this year's January to September
# invoiced, and October left uninvoiced to the first client, its ZUS paid on 20 November.
SEEDED_ON = datetime.date(2026, 11, 26)

# The invoices an account signed up for on SEEDED_ON has: the first client's, January last year to
# September, and the second's, July last year to October.
SEEDED_INVOICES = 21 + 16


def _publish_rates(publisher: Publisher, until: datetime.date) -> None:
    """A CHF and a EUR rate on every weekday from the start of the year before `until` up to the
    day before it."""
    day = datetime.date(until.year - 1, 1, 1)
    while day < until:
        if day.weekday() < 5:
            publisher.add_rate(seeding.CURRENCY, day, RATE)
            publisher.add_rate(seeding.EU_CURRENCY, day, EUR_RATE)
        day += datetime.timedelta(days=1)


def _check_digit_holds(nip: str) -> bool:
    """Whether a NIP's tenth digit is the weighted sum of the nine before it modulo 11."""
    weighted = sum(int(digit) * weight for digit, weight in zip(nip, (6, 5, 7, 2, 3, 4, 5, 6, 7), strict=False))

    return weighted % 11 == int(nip[-1])


def _publish_holidays(publisher: Publisher, years: range) -> None:
    """Both countries' holidays for `years`, which the account's pages read."""
    for country in ("PL", "CH"):
        for year in years:
            publisher.add_country_year(country, year)


def _deletion_stopped(_user: User) -> None:
    message = "Deletion stopped for the test."
    raise RuntimeError(message)


@override_settings(DEMO=True)
class DemoSeedTestCase(TestCase):
    """The demo, with the fakes keeping what they receive in a store of the test's own."""

    publisher: Publisher

    def setUp(self) -> None:
        super().setUp()

        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.path = pathlib.Path(directory) / "fakes.sqlite3"
        self.enterContext(override_settings(FAKE_SUBMISSIONS=True, FAKES_DB_PATH=self.path))
        self.ksef = fake_ksef.Ksef(self.path)

    def _sign_up(self, on: datetime.date = SEEDED_ON, email: str = INVITED, token: str = "") -> User | None:
        """Follow an invitation's link on `on` and post the form it opens, as a browser would.

        The link is a new invitation of `email`'s, or the one `token` was sent with. Gives the
        account made, if one was.
        """
        with today_is(on):
            self.client.get(f"{reverse('account_signup')}?invite={token or invite(email)}")
            self.response = self.client.post(reverse("account_signup"), {"password1": PASSWORD})

        return User.objects.filter(email=email.lower()).first()

    def _invoice(self, contract: Contract, month: datetime.date, on: datetime.date) -> Invoice:
        """Create invoice on `month`, then Send, on `on`, in the session the sign-up logged in; then
        ask about it as its page does once it is back from sending."""
        with today_is(on):
            kwargs = {"pk": contract.pk, "year": month.year, "month": month.month}
            self.client.post(reverse("invoice_create", kwargs=kwargs))
            record = Invoice.objects.get(contract=contract, period_start=month)
            self.client.post(reverse("invoice_send_stored", kwargs={"pk": record.pk}))
            self.client.get(reverse("invoice_status", kwargs={"pk": record.pk}))

        record.refresh_from_db()

        return record


class SignedUpOnceTestCase(DemoSeedTestCase):
    """An account signed up for on SIGNED_UP_ON, once for the class, which takes a second and a
    half: each test starts from the account as the sign-up left it, in the database and in the
    fakes' store, and what a test adds to either goes with it."""

    SIGNED_UP_ON: datetime.date

    @classmethod
    def setUpTestData(cls) -> None:
        super().setUpTestData()

        directory = cls.enterClassContext(tempfile.TemporaryDirectory())
        cls.seeded_fakes = pathlib.Path(directory) / "fakes.sqlite3"
        client = Client()
        with (
            override_settings(FAKE_SUBMISSIONS=True, FAKES_DB_PATH=cls.seeded_fakes),
            serving(Publisher()) as publisher,
            today_is(cls.SIGNED_UP_ON),
        ):
            _publish_rates(publisher, cls.SIGNED_UP_ON)
            client.get(f"{reverse('account_signup')}?invite={invite(INVITED)}")
            response = client.post(reverse("account_signup"), {"password1": PASSWORD})

        cls.redirected = (response.status_code, response["Location"])
        # The session's cookie and the one carrying half the account's key, as the browser keeps them.
        cls.cookies = {name: morsel.value for name, morsel in client.cookies.items()}
        cls.user = User.objects.get(email=INVITED.lower())
        cls.seller = Seller.objects.get(user=cls.user)
        cls.contract = Contract.objects.get(user=cls.user, name=seeding.CHF_CONTRACT_NAME)
        cls.eu_contract = Contract.objects.get(user=cls.user, name=seeding.EU_CONTRACT_NAME)

    def setUp(self) -> None:
        super().setUp()

        shutil.copyfile(self.seeded_fakes, self.path)
        for name, value in self.cookies.items():
            self.client.cookies[name] = value
        self.invoices = list(Invoice.objects.filter(contract=self.contract).order_by("period_start"))
        self.eu_invoices = list(Invoice.objects.filter(contract=self.eu_contract).order_by("period_start"))


class SeededAccountTests(SignedUpOnceTestCase):
    """An account signed up for on 26 November 2026."""

    SIGNED_UP_ON = SEEDED_ON

    def _schedule(self, year: int) -> obligations.Schedule:
        with today_is(SEEDED_ON):
            return obligations.schedule(self.seller, year, holidays=frozenset())

    def test_the_account_is_made_and_logged_in(self) -> None:
        assert self.redirected == (302, reverse("index"))
        assert self.client.session["_auth_user_id"] == str(self.user.pk)

    def test_last_year_and_this_year_to_september_are_invoiced_and_nothing_since(self) -> None:
        months = [record.period_start for record in self.invoices]

        assert months == [datetime.date(2025, month, 1) for month in range(1, 13)] + [
            datetime.date(2026, month, 1) for month in range(1, 10)
        ]

    def test_every_invoice_was_accepted_by_the_fake_ksef_under_the_account(self) -> None:
        """Sent as Send sends them, so the fake holds each, under this account alone."""
        received = self.ksef.invoices(self.user.pk)
        invoices = self.invoices + self.eu_invoices

        assert {record.state for record in invoices} == {Invoice.State.ACCEPTED}
        assert all(record.ksef_number for record in invoices)
        assert sorted(each.ksef_number for each in received) == sorted(record.ksef_number for record in invoices)

    def test_the_eu_client_is_billed_by_the_hour_from_july_last_year_to_last_month(self) -> None:
        """October included, issued on 2 November: the month whose VAT-UE is the visitor's to send
        before its 25th."""
        months = [record.period_start for record in self.eu_invoices]
        october = self.eu_invoices[-1]
        line = october.lines.get()

        assert months == [datetime.date(2025, month, 1) for month in range(7, 13)] + [
            datetime.date(2026, month, 1) for month in range(1, 11)
        ]
        assert october.issue_date == datetime.date(2026, 11, 2)
        assert october.currency == seeding.EU_CURRENCY
        assert (october.buyer_country, october.buyer_tax_id) == (seeding.EU_BUYER_COUNTRY, seeding.EU_BUYER_TAX_ID)
        assert line.quantity == 3 * seeding.EU_HOURS  # four Tuesdays, one in the week off on 14 October
        assert line.unit_net_price == seeding.HOUR_RATE
        assert all(record.revenue_pln is not None for record in self.eu_invoices)

    def test_each_months_vat_ue_is_filed_on_the_20th_after_it(self) -> None:
        """October's too, its 25th having passed, so no VAT-UE is late; the seller is registered
        from the month the second client started."""
        filed = VatUeReturn.objects.filter(seller=self.seller).order_by("year", "month")

        assert self.seller.vat_ue_registered_from == datetime.date(2025, 7, 1)
        assert [(each.year, each.month) for each in filed] == [(2025, month) for month in range(7, 13)] + [
            (2026, month) for month in range(1, 11)
        ]
        assert all(each.is_filed for each in filed)
        assert [each.filed_on for each in filed][-1] == datetime.date(2026, 11, 20)
        for each in filed:
            assert vatue.kept(each.rows) == vatue.month(self.seller, each.year, each.month).rows
            assert vatue.kept(each.rows)[0].country == "DE"

    def test_each_invoice_is_dated_two_days_after_its_month_and_bills_the_days_worked(self) -> None:
        """Drawn up as Create invoice draws one up: the weekdays less the days booked off, at the contract's rate."""
        february = self.invoices[1]
        line = february.lines.get()

        assert february.issue_date == datetime.date(2025, 3, 2)
        assert february.due_date == datetime.date(2025, 4, 1)
        assert line.quantity == 15  # 20 weekdays less the week off
        assert line.unit_net_price == seeding.DAY_RATE
        assert february.currency == seeding.CURRENCY

    def test_every_invoice_has_its_pln_figure_and_the_register_is_complete(self) -> None:
        assert all(record.revenue_pln is not None for record in self.invoices)
        assert ewidencja.incomplete(self.seller) == []

    def test_every_invoice_is_paid(self) -> None:
        """Paid three days before it is due, which for September's, the latest, was 29 October."""
        assert self.invoices[-1].paid_on == datetime.date(2026, 10, 29)
        assert all(record.payment_pln is not None for record in self.invoices)

    def test_every_month_of_last_year_is_settled_and_declared(self) -> None:
        last_year = self._schedule(2025)

        assert [month.month for month in last_year.months] == list(range(1, 13))
        for month in last_year.months:
            assert month.is_settled, month.month
            assert month.is_declared, month.month
            assert not month.is_open, month.month

    def test_this_year_is_settled_to_october_whose_20th_has_come(self) -> None:
        this_year = self._schedule(2026)

        assert [month.month for month in this_year.months if not month.is_open] == list(range(1, 11))
        assert this_year.next_due is not None
        assert this_year.next_due.month == 11

    def test_october_uninvoiced_owes_ryczalt_on_the_eu_invoice_alone_and_has_its_zus_paid(self) -> None:
        """What a taxpayer who has not invoiced October to the first client yet would have done by
        20 November: filed its DRA, paid its contributions, and paid the ryczałt on the second
        client's invoice, the only revenue invoiced."""
        october = self._schedule(2026).months[9]

        assert october.revenue == self.eu_invoices[-1].revenue_pln
        assert october.tax
        assert october.paid == october.tax
        assert october.is_declared
        assert october.contributions_paid == october.dra_total
        assert october.is_settled

    def test_the_contributions_paid_are_the_ones_the_schedule_states(self) -> None:
        """Social on the full base of each year, whose wages are entered for both."""
        for year in (2025, 2026):
            for month in self._schedule(year).months[:10]:
                assert month.social is not None, (year, month.month)
                assert month.contributions_paid == month.dra_total, (year, month.month)
                assert month.paid == month.tax, (year, month.month)

    def test_last_years_dates_are_settled_and_its_jpk_ewp_left_to_the_visitor(self) -> None:
        """PIT-28 filed when filing opened and the health settlement paid when due. 2025 owes no
        JPK_EWP, the file being listed from the 2027 year, but one can be produced for it."""
        deadlines = {deadline.kind: deadline for deadline in self._schedule(2025).deadlines}

        assert deadlines[obligations.DeadlineKind.RETURN].settled_on == datetime.date(2026, 2, 15)
        assert deadlines[obligations.DeadlineKind.SETTLEMENT].settled_on == datetime.date(2026, 5, 20)
        assert obligations.DeadlineKind.FILING not in deadlines
        assert not Filing.objects.filter(seller=self.seller).exists()

    def test_the_bell_holds_a_short_list(self) -> None:
        """One to three lines, at most one late, on the day of the sign-up and as November falls due:
        October and then November not invoiced yet, and November's transfers and DRA."""
        for day in (SEEDED_ON, datetime.date(2026, 12, 1), datetime.date(2026, 12, 17)):
            lines = notifications.current(self.user, day)

            assert 1 <= len(lines) <= 3, (day, [line.key for line in lines])
            assert len([line for line in lines if line.late_days]) <= 1, (day, [line.key for line in lines])

    def test_the_jpk_ewp_can_be_produced_for_last_year(self) -> None:
        """What the visitor is left to do: the register is complete and the year is over."""
        with today_is(SEEDED_ON):
            self.client.post(reverse("filing_create", kwargs={"pk": self.seller.pk, "year": 2025}))

        assert Filing.objects.filter(seller=self.seller, year=2025).count() == 1

    def test_last_years_pit_28_is_filed_and_a_correction_of_it_goes_to_the_fake(self) -> None:
        """Seeded after 30 April, the return is recorded as filed on 15 February, so nothing is late,
        and what the visitor produces and sends is a correction of it: a PIT-28(27), accepted by the
        fake with a UPO, whatever przychód is typed."""
        _publish_holidays(self.publisher, range(2025, 2028))
        filed = TaxReturn.objects.get(seller=self.seller)
        assert filed.filed_on == datetime.date(2026, 2, 15)

        # Later in the day than the sign-up, so the correction is the year's newest return.
        with now_is(datetime.datetime.combine(SEEDED_ON, datetime.time(15), tzinfo=POLAND_TZ)):
            self.client.post(
                reverse("tax_return_create", kwargs={"pk": self.seller.pk, "year": 2025}),
                {"pouczenia": "on", "after": str(filed.pk)},
            )
            correction = TaxReturn.objects.exclude(pk=filed.pk).get()
            sent = self.client.post(
                reverse("tax_return_send", kwargs={"pk": correction.pk}), {"revenue": "1", "after": str(correction.pk)}
            )
            self.client.post(reverse("tax_return_status", kwargs={"pk": correction.pk}))

        correction.refresh_from_db()
        assert sent.status_code == 200, sent.json()
        assert pit28.purpose_of(bytes(correction.xml)) == pit28.Purpose.CORRECTION
        assert b'kodSystemowy="PIT-28 (27)"' in bytes(correction.xml)
        assert correction.is_accepted
        assert correction.filed_on == SEEDED_ON
        assert [each.status for each in fake_edeklaracje.Edeklaracje(self.path).returns(self.user.pk)] == ["accepted"]

    def test_the_seller_sends_with_the_fakes_token_sealed_under_the_accounts_key(self) -> None:
        data_key = keys.unlock(self.user, PASSWORD)

        assert keys.unseal(self.seller, data_key) == seeding.FAKE_KSEF_TOKEN

    def test_the_seller_has_a_nip_of_its_own_with_the_zus_account_it_gives(self) -> None:
        """Not seed_dev's: KSeF's test environment shows whoever logs in with a NIP everything filed under it."""
        assert self.seller.nip != seeding.SELLER_NIP
        assert _check_digit_holds(self.seller.nip)
        assert self.seller.zus_account == seeding.zus_account(self.seller.nip)
        assert {record.seller_nip for record in self.invoices} == {self.seller.nip}

    def test_the_buyer_is_mailed_at_the_login_address_so_an_invoice_can_be_emailed(self) -> None:
        assert self.contract.buyer.email == INVITED.lower()
        assert undeliverable_reason(self.invoices[-1]) == ""

    def test_october_can_be_invoiced_and_sent_to_ksef_at_once(self) -> None:
        """What the visitor tries first, from the session the sign-up logged in."""
        october = self._invoice(self.contract, datetime.date(2026, 10, 1), on=SEEDED_ON)

        assert october.issue_date == SEEDED_ON
        assert october.state == Invoice.State.ACCEPTED

    def test_octobers_revenue_converts_at_a_rate_kept_at_sign_up(self) -> None:
        """So an NBP out of reach once the account is made leaves it nothing to wait on."""
        self.publisher.unreachable("api.nbp.pl")

        october = self._invoice(self.contract, datetime.date(2026, 10, 1), on=SEEDED_ON)

        assert october.revenue_pln is not None

    def test_once_october_is_invoiced_its_ryczalt_is_short(self) -> None:
        """Its revenue arose on 31 October, whenever it was invoiced, so its ryczałt fell due on 20
        November, when only the second client's invoice was paid for, as it would be for a taxpayer
        invoicing the first this late. Before it is invoiced, nothing is late
        (test_the_accounts_pages_open)."""
        _publish_holidays(self.publisher, range(2025, 2028))
        self._invoice(self.contract, datetime.date(2026, 10, 1), on=SEEDED_ON)

        with today_is(SEEDED_ON):
            page = self.client.get(
                reverse("month", kwargs={"pk": self.seller.pk, "year": 2026, "month": 10})
            ).content.decode()

        ryczalt = next(
            each for each in self._schedule(2026).months[9].obligations if each.kind == obligations.Kind.RYCZALT
        )
        assert ryczalt.shortfall > 0
        assert "Transfer the remaining" in page

    def test_no_day_is_booked_off_this_month(self) -> None:
        booked = TimeOff.objects.filter(contract=self.contract)

        assert booked.exists()
        assert not booked.filter(date__year=2026, date__month=11).exists()
        assert not any(day.date.weekday() >= 5 for day in booked)

    def test_both_years_stay_inside_the_contracts_cap(self) -> None:
        for year in (2025, 2026):
            worked = sum(
                float(record.lines.get().quantity) for record in self.invoices if record.period_start.year == year
            )
            assert worked <= self.contract.max_working_days, year  # ty: ignore[unsupported-operator]

    def test_the_accounts_pages_open(self) -> None:
        """The pages a visitor goes to first, each with the history behind it, and none saying
        anything is late."""
        _publish_holidays(self.publisher, range(2025, 2028))
        pages = [
            reverse("index"),
            reverse("obligations", kwargs={"pk": self.seller.pk, "year": 2025}),
            reverse("obligations", kwargs={"pk": self.seller.pk, "year": 2026}),
            reverse("ewidencja", kwargs={"pk": self.seller.pk, "year": 2025}),
            reverse("filing_list", kwargs={"pk": self.seller.pk, "year": 2025}),
            reverse("invoice_list", kwargs={"pk": self.contract.pk}),
            reverse("invoice_detail", kwargs={"pk": self.invoices[-1].pk}),
        ]

        with today_is(SEEDED_ON):
            responses = [self.client.get(page) for page in pages]

        assert [response.status_code for response in responses] == [200] * len(pages)
        for page, response in zip(pages, responses, strict=True):
            assert "chip-overdue" not in response.content.decode(), page


class RandomNipTests(SimpleTestCase):
    def test_every_one_is_a_nip_the_seller_form_and_the_invoice_schema_take(self) -> None:
        """Drawn many times, as a check digit of 10, which no NIP has, comes up about one draw in eleven."""
        drawn = [seeding.random_nip() for _ in range(500)]

        for nip in drawn:
            assert NIP_PATTERN.fullmatch(nip), nip
            assert _check_digit_holds(nip), nip


class SeedRatesTests(DemoSeedTestCase):
    """NBP's rates, which the demo keeps once fetched, so a sign-up after the first asks NBP nothing."""

    def test_a_second_account_asks_nbp_nothing(self) -> None:
        _publish_rates(self.publisher, SEEDED_ON)
        self._sign_up()
        asked = len(self.publisher.requests)
        self.client.logout()

        second = self._sign_up(email="second@example.com")

        assert asked > 0
        assert len(self.publisher.requests) == asked
        assert second is not None
        assert Invoice.objects.filter(user=second, revenue_pln__isnull=False).count() == SEEDED_INVOICES
        assert len({seller.nip for seller in Seller.objects.all()}) == 2

    def test_rates_fetched_before_the_first_sign_up_leave_it_nothing_to_ask(self) -> None:
        _publish_rates(self.publisher, SEEDED_ON)
        with today_is(SEEDED_ON):
            call_command("fetch_demo_rates", stdout=StringIO())
        asked = len(self.publisher.requests)

        self._sign_up()

        assert len(self.publisher.requests) == asked

    def test_last_months_rate_out_of_reach_does_not_stop_a_sign_up(self) -> None:
        """At the turn of a month every rate of the history can be kept while last month's is not
        yet. The seed does not need the first client's, so NBP out of reach then still makes the
        account."""
        _publish_rates(self.publisher, SEEDED_ON)
        self._sign_up()
        self.client.logout()
        last_month = NbpRate.objects.filter(day=datetime.date(2026, 10, 31), currency=seeding.CURRENCY)
        last_month.delete()
        self.publisher.unreachable("api.nbp.pl")

        second = self._sign_up(email="second@example.com")

        assert second is not None
        assert Invoice.objects.filter(user=second).count() == SEEDED_INVOICES
        assert not last_month.exists()

    def test_nbp_out_of_reach_makes_no_account_and_keeps_the_invitation(self) -> None:
        """The rates are fetched before the account is made: the visitor is told to try again, with the same link."""
        self.publisher.unreachable("api.nbp.pl")

        with self.assertLogs("wad.accounts", level=logging.WARNING) as logged:
            user = self._sign_up()

        assert user is None
        assert SEED_FAILED in self.response.content.decode()
        assert Invite.objects.get(email=INVITED.lower()).used_at is None
        assert len(logged.output) == 1
        assert logged.output[0].startswith(
            "WARNING:wad.accounts:No account made: NBP did not answer for a rate its history needs"
        )
        assert not NbpRate.objects.exists()

    def test_the_same_link_signs_up_once_nbp_answers_again(self) -> None:
        token = invite(INVITED)
        self.publisher.unreachable("api.nbp.pl")
        with self.assertLogs("wad.accounts", level=logging.WARNING):
            self._sign_up(token=token)

        self.publisher._unreachable.clear()
        _publish_rates(self.publisher, SEEDED_ON)
        user = self._sign_up(token=token)

        assert user is not None
        assert Invoice.objects.filter(user=user).count() == SEEDED_INVOICES


class FailedSeedTests(DemoSeedTestCase):
    """A seed stopped part way, after the fake KSeF was sent some of the history."""

    def test_the_account_and_what_the_fakes_hold_for_it_are_deleted(self) -> None:
        _publish_rates(self.publisher, SEEDED_ON)
        self.ksef.answer_next(fake_ksef.Outcome.ACCEPT)
        sent = seeding.ksef.send
        calls: list[int] = []

        def refused_on_the_third(record: Invoice, token: str) -> None:
            calls.append(record.pk)  # ty: ignore[invalid-argument-type]
            if len(calls) == 3:
                self.ksef.answer_next(fake_ksef.Outcome.REFUSE, "Refused for the test.")
            sent(record, token)

        with (
            pytest.MonkeyPatch.context() as patch,
            self.assertLogs("wad.accounts", level=logging.ERROR) as logged,
        ):
            patch.setattr(seeding.ksef, "send", refused_on_the_third)
            user = self._sign_up()

        assert user is None
        assert not Seller.objects.exists()
        assert not Invoice.objects.exists()
        assert self.ksef.invoices() == []
        assert SEED_FAILED in self.response.content.decode()
        assert "KSeF did not accept invoice 202503-1" in "\n".join(logged.output)
        assert Invite.objects.get(email=INVITED.lower()).used_at is None

    def test_an_invoice_left_in_flight_does_not_keep_the_account(self) -> None:
        """A send that fails once KSeF has its session leaves the invoice in flight, which on the
        fake has no legal effect, so the account goes all the same."""
        _publish_rates(self.publisher, SEEDED_ON)

        def dropped(*_args: object, **_kwargs: object) -> None:
            message = "The fake's store went away."
            raise RuntimeError(message)

        with (
            pytest.MonkeyPatch.context() as patch,
            self.assertLogs("wad.accounts", level=logging.ERROR) as logged,
        ):
            patch.setattr(fake_ksef.Session, "send_invoice", dropped)
            user = self._sign_up()

        assert user is None
        assert not User.objects.exists()
        assert not Invoice.objects.exists()
        assert self.ksef.sessions() == []
        assert SEED_FAILED in self.response.content.decode()
        assert len(logged.output) == 1

    def test_an_account_that_cannot_be_deleted_either_stays_unable_to_log_in(self) -> None:
        """The failure is raised rather than the page saying no account was made, since one was."""
        _publish_rates(self.publisher, SEEDED_ON)

        def stopped(*_args: object, **_kwargs: object) -> None:
            message = "Stopped for the test."
            raise RuntimeError(message)

        with pytest.MonkeyPatch.context() as patch, self.assertLogs("wad.accounts", level=logging.ERROR):
            patch.setattr(seeding, "pay_contributions", stopped)
            patch.setattr("wad.accounts.delete_account", _deletion_stopped)
            with pytest.raises(RuntimeError, match="Deletion stopped"):
                self._sign_up()

        user = User.objects.get(email=INVITED.lower())
        assert not user.is_active

    def test_the_account_cannot_log_in_until_its_history_is_seeded(self) -> None:
        """Made inactive and let in once the seed is done, so nobody uses it half built."""
        _publish_rates(self.publisher, SEEDED_ON)
        seed = seeding.seed_account
        active: list[bool] = []

        def watched(user: User, data_key: bytes, today: datetime.date) -> None:
            active.append(User.objects.get(pk=user.pk).is_active)
            seed(user, data_key, today)

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(seeding, "seed_account", watched)
            user = self._sign_up()

        assert active == [False]
        assert user is not None
        assert user.is_active


class UnknownContributionsTests(DemoSeedTestCase):
    def test_a_month_whose_contributions_cannot_be_worked_out_is_neither_declared_nor_paid(self) -> None:
        """Last year with no wages entered: its months state no social figure, so a taxpayer would
        have nothing to declare or pay, and its months are left open."""
        _publish_rates(self.publisher, SEEDED_ON)
        SocialContributionYear.objects.filter(year=2025).delete()

        user = self._sign_up()

        seller = Seller.objects.get(user=user)
        assert not ContributionDeclaration.objects.filter(seller=seller, month__year=2025).exists()
        assert not ContributionPayment.objects.filter(seller=seller, covers__year=2025).exists()
        assert ContributionDeclaration.objects.filter(seller=seller, month__year=2026).count() == 10


class EdgeOfTheYearTests(SignedUpOnceTestCase):
    """Signed up in January, after the 20th: the latest month over is last December, which is
    left uninvoiced, and its ZUS has fallen due."""

    JANUARY = datetime.date(2027, 1, 25)
    SIGNED_UP_ON = JANUARY

    def _schedule(self) -> obligations.Schedule:
        return obligations.schedule(self.seller, 2026, holidays=frozenset(), today=self.JANUARY)

    def test_last_year_is_invoiced_to_november_and_this_year_not_at_all(self) -> None:
        """November was issued on 2 December and paid on 29 December."""
        assert [record.period_start for record in self.invoices] == [
            datetime.date(2026, month, 1) for month in range(1, 12)
        ]
        assert self.invoices[-1].issue_date == datetime.date(2026, 12, 2)
        assert self.invoices[-1].paid_on == datetime.date(2026, 12, 29)

    def test_december_owes_ryczalt_on_the_eu_invoice_alone_and_has_its_zus_paid(self) -> None:
        """As October does in November: the DRA filed and the contributions paid on 20 January,
        and the ryczałt on the second client's invoice, the only revenue invoiced, so nothing of
        last year is open."""
        last_year = self._schedule()
        december = last_year.months[-1]
        eu_december = Invoice.objects.get(
            contract__name=seeding.EU_CONTRACT_NAME, period_start=datetime.date(2026, 12, 1)
        )

        assert december.revenue == eu_december.revenue_pln
        assert december.paid == december.tax
        assert december.is_declared
        assert december.contributions_paid == december.dra_total
        assert last_year.next_due is None

    def test_the_return_and_the_health_settlement_are_left_for_later(self) -> None:
        """PIT-28 is filed from 15 February, by when December is invoiced, and the health
        settlement is paid in May."""
        assert not TaxReturn.objects.filter(seller=self.seller).exists()
        assert not ContributionPayment.objects.filter(seller=self.seller, settles_year__isnull=False).exists()

    def test_nothing_is_shown_late(self) -> None:
        _publish_holidays(self.publisher, range(2026, 2028))
        pages = [
            reverse("index"),
            reverse("obligations", kwargs={"pk": self.seller.pk, "year": 2026}),
            reverse("invoice_list", kwargs={"pk": self.contract.pk}),
        ]

        with today_is(self.JANUARY):
            responses = [self.client.get(page) for page in pages]

        for page, response in zip(pages, responses, strict=True):
            assert response.status_code == 200, page
            assert "chip-overdue" not in response.content.decode(), page

    def test_last_years_jpk_ewp_takes_december_once_it_is_invoiced(self) -> None:
        """December invoiced in January is revenue of last year, dated 31 December, so the JPK_EWP
        produced after it holds all twelve months."""
        december = self._invoice(self.contract, datetime.date(2026, 12, 1), on=self.JANUARY)
        with today_is(self.JANUARY):
            self.client.post(reverse("filing_create", kwargs={"pk": self.seller.pk, "year": 2026}))

        assert december.state == Invoice.State.ACCEPTED
        register = ewidencja.register(self.seller, 2026)
        assert {entry.revenue_date.month for entry in register.entries} == set(range(1, 13))
        assert Filing.objects.filter(seller=self.seller, year=2026).count() == 1

    def test_on_new_years_day_the_history_runs_to_november(self) -> None:
        """December is over and left uninvoiced; November's money landed on 29 December."""
        assert seeding.history(datetime.date(2027, 1, 1))[-1] == seeding.Billed(
            month=datetime.date(2026, 11, 1), issued_on=datetime.date(2026, 12, 2), paid_on=datetime.date(2026, 12, 29)
        )


class ReturnOpenTests(DemoSeedTestCase):
    """Signed up once PIT-28 filing has opened, when the month left uninvoiced is this year's January."""

    FEBRUARY = datetime.date(2027, 2, 20)

    def test_last_year_is_complete_and_its_return_left_to_send(self) -> None:
        """Until 30 April the visitor files the year's first PIT-28 themselves, through the fake."""
        _publish_rates(self.publisher, self.FEBRUARY)
        _publish_holidays(self.publisher, range(2026, 2029))

        user = self._sign_up(on=self.FEBRUARY)
        seller = Seller.objects.get(user=user)
        with today_is(self.FEBRUARY):
            self.client.post(
                reverse("tax_return_create", kwargs={"pk": seller.pk, "year": 2026}), {"pouczenia": "on", "after": ""}
            )
            produced = TaxReturn.objects.get(seller=seller)
            self.client.post(
                reverse("tax_return_send", kwargs={"pk": produced.pk}), {"revenue": "0", "after": str(produced.pk)}
            )
            self.client.post(reverse("tax_return_status", kwargs={"pk": produced.pk}))

        invoiced = Invoice.objects.filter(user=user, contract__name=seeding.CHF_CONTRACT_NAME).order_by("period_start")
        assert [record.period_start for record in invoiced] == [datetime.date(2026, month, 1) for month in range(1, 13)]
        produced.refresh_from_db()
        assert pit28.purpose_of(bytes(produced.xml)) == pit28.Purpose.FIRST
        assert produced.is_accepted
        assert produced.filed_on == self.FEBRUARY


class HealthBandTests(DemoSeedTestCase):
    """Signed up on 25 March, when February, left uninvoiced, is the month whose revenue takes the
    year past the first health threshold."""

    MARCH = datetime.date(2026, 3, 25)

    def test_februarys_zus_is_paid_at_the_band_invoiced_and_a_correction_is_suggested_once_invoiced(self) -> None:
        """Seeded at what the schedule states without February's revenue, so nothing is wrong until
        February is invoiced; after that the higher band is worked out, but February's DRA declared
        the lower one, which is what ZUS charged, so the month owes nothing more and says a
        corrected DRA may be due, as it would to a taxpayer who invoiced February this late."""
        _publish_rates(self.publisher, self.MARCH)
        user = self._sign_up(on=self.MARCH)
        seller = Seller.objects.get(user=user)

        def february() -> obligations.Month:
            return obligations.schedule(seller, 2026, holidays=frozenset(), today=self.MARCH).months[1]

        seeded = february()
        chf = Contract.objects.get(user=user, name=seeding.CHF_CONTRACT_NAME)
        self._invoice(chf, datetime.date(2026, 2, 1), on=self.MARCH)
        invoiced = february()

        skladki = next(each for each in invoiced.obligations if each.kind == obligations.Kind.SKLADKI)

        assert seeded.dra_total is not None
        assert seeded.contributions_paid == seeded.dra_total
        assert invoiced.bracket != seeded.bracket
        assert invoiced.dra_total == seeded.dra_total
        assert invoiced.health_differs
        assert not skladki.shortfall


class OpenSignupTests(DemoSeedTestCase):
    """Signing up on the demo without an invitation: any address, which has to be confirmed from the
    email the sign-up sends it before the account logs in, so the demo mails only an address its
    owner confirmed."""

    VISITOR = "Stranger@example.com"

    def _sign_up_openly(self, email: str = VISITOR, **headers: str):  # noqa: ANN202
        with today_is(SEEDED_ON):
            return self.client.post(
                reverse("account_signup"),
                {"email": email, "password1": PASSWORD},
                headers=headers,
            )

    def _log_in(self):  # noqa: ANN202
        with today_is(SEEDED_ON):
            return self.client.post(reverse("account_login"), {"login": self.VISITOR, "password": PASSWORD})

    def test_the_page_asks_for_the_address(self) -> None:
        body = self.client.get(reverse("account_signup")).content.decode()

        assert re.search(r'<input[^>]*name="email"', body)
        assert "You will log in as" not in body

    def test_the_account_is_seeded_and_waits_for_its_address_to_be_confirmed(self) -> None:
        """Made with its history, but not logged in, and holding no key for a login that cannot
        follow: the address is mailed its link to confirm it."""
        _publish_rates(self.publisher, SEEDED_ON)

        response = self._sign_up_openly()

        user = User.objects.get(email=self.VISITOR.lower())
        self.assertRedirects(response, reverse("account_email_verification_sent"), fetch_redirect_response=False)
        assert user.is_active
        assert Invoice.objects.filter(user=user).count() == SEEDED_INVOICES
        assert not EmailAddress.objects.get(user=user).verified
        assert "_auth_user_id" not in self.client.session
        assert keys.HELD_FIELD not in self.client.session
        assert [message.to for message in mail.outbox] == [[self.VISITOR.lower()]]
        assert "/accounts/confirm-email/" in str(mail.outbox[0].body)
        assert "Confirm email address" in html_of(mail.outbox[0])
        self.assertContains(self.client.get(response["Location"]), "Check your email")

    def test_once_confirmed_the_account_logs_in_with_its_key_and_sends(self) -> None:
        """Logging in before the address is confirmed does not; once it is, the password opens the
        data key the sign-up made, so the seeded seller's token unseals and last month is sent."""
        _publish_rates(self.publisher, SEEDED_ON)
        self._sign_up_openly()
        self._log_in()
        assert "_auth_user_id" not in self.client.session
        link = re.search(r"https?://\S+(/accounts/confirm-email/\S+/)", str(mail.outbox[0].body))
        assert link is not None

        confirmed = self.client.post(link.group(1))
        logged_in = self._log_in()

        user = User.objects.get(email=self.VISITOR.lower())
        self.assertRedirects(confirmed, reverse("account_login"), fetch_redirect_response=False)
        assert EmailAddress.objects.get(user=user).verified
        self.assertRedirects(logged_in, reverse("index"), fetch_redirect_response=False)
        chf = Contract.objects.get(user=user, name=seeding.CHF_CONTRACT_NAME)
        october = self._invoice(chf, datetime.date(2026, 10, 1), on=SEEDED_ON)
        assert october.state == Invoice.State.ACCEPTED

    def test_an_address_with_an_account_is_told_so_by_email_and_not_on_the_page(self) -> None:
        """The page says what it says for a new address, so it tells nobody who has an account."""
        _publish_rates(self.publisher, SEEDED_ON)
        self._sign_up_openly()
        mail.outbox.clear()
        # Past allauth's limit of one email to an address every three minutes.
        cache.clear()

        response = self._sign_up_openly()

        self.assertRedirects(response, reverse("account_email_verification_sent"), fetch_redirect_response=False)
        assert User.objects.count() == 1
        assert [message.to for message in mail.outbox] == [[self.VISITOR.lower()]]
        assert mail.outbox[0].subject == "You already have a Work Another Day account"
        assert "http://testserver/accounts/password/reset/" in str(mail.outbox[0].body)

    @override_settings(ACCOUNT_RATE_LIMITS={"signup": "3/d/ip"}, CLIENT_IP_HEADER="Fly-Client-IP")
    def test_a_fourth_sign_up_from_one_address_in_a_day_is_refused(self) -> None:
        """Each try counts, a typo too. The page says when to come back, holding the address typed,
        and makes nothing; another visitor still signs up, through the same proxy address."""
        visitor = {"Fly-Client-IP": "203.0.113.1", "X-Forwarded-For": f"203.0.113.1, {PROXY_IP}"}
        for _ in range(3):
            self._sign_up_openly(email="", **visitor)

        refused = self._sign_up_openly(**visitor)
        page = refused.content.decode()

        assert refused.status_code == 429
        assert TOO_MANY_SIGNUPS in page
        assert f'value="{self.VISITOR}"' in page
        assert not User.objects.exists()
        _publish_rates(self.publisher, SEEDED_ON)
        self._sign_up_openly(**{"Fly-Client-IP": "203.0.113.2", "X-Forwarded-For": f"203.0.113.2, {PROXY_IP}"})
        assert User.objects.filter(email=self.VISITOR.lower()).exists()

    def test_an_invitation_still_fixes_the_address(self) -> None:
        """Followed on the demo, as off it: the invited address, confirmed by the link."""
        _publish_rates(self.publisher, SEEDED_ON)

        user = self._sign_up()

        assert user is not None
        assert EmailAddress.objects.get(user=user).verified
        assert self.client.session["_auth_user_id"] == str(user.pk)


class OffTheDemoTests(TestCase):
    def test_an_account_signed_up_for_starts_empty(self) -> None:
        self.client.get(f"{reverse('account_signup')}?invite={invite(INVITED)}")
        self.client.post(reverse("account_signup"), {"password1": PASSWORD})

        user = User.objects.get(email=INVITED.lower())
        assert not Seller.objects.filter(user=user).exists()


class KeptRateTests(TestCase):
    """`nbp.rate_before` on the demo, which keeps what NBP answers for the next account."""

    publisher: Publisher

    DAY = datetime.date(2026, 11, 20)

    def setUp(self) -> None:
        super().setUp()

        self.publisher.add_rate("CHF", self.DAY - datetime.timedelta(days=1), "4.8512", table="226/A/NBP/2026")

    @override_settings(DEMO=True)
    def test_a_rate_is_asked_of_nbp_once(self) -> None:
        first = nbp.rate_before("CHF", self.DAY)
        asked = len(self.publisher.requests)
        second = nbp.rate_before("CHF", self.DAY)

        assert first == second
        assert second.mid == Decimal("4.8512")
        assert second.table == "226/A/NBP/2026"
        assert len(self.publisher.requests) == asked

    @override_settings(DEMO=True)
    def test_a_rate_nbp_did_not_answer_for_is_asked_again(self) -> None:
        self.publisher.unreachable("api.nbp.pl")
        with pytest.raises(nbp.RateUnreachableError):
            nbp.rate_before("CHF", self.DAY)

        self.publisher._unreachable.clear()

        assert nbp.rate_before("CHF", self.DAY).mid == Decimal("4.8512")

    def test_off_the_demo_nothing_is_kept(self) -> None:
        nbp.rate_before("CHF", self.DAY)

        assert not NbpRate.objects.exists()


class FetchDemoRatesTests(TestCase):
    publisher: Publisher

    def test_off_the_demo_it_refuses(self) -> None:
        with pytest.raises(CommandError, match="only runs with WAD_DEMO=1"):
            call_command("fetch_demo_rates", stdout=StringIO())

    @override_settings(DEMO=True)
    def test_it_keeps_a_rate_for_every_month_and_every_payment_of_the_history(self) -> None:
        """The first client's 21 months invoiced, last month, which the visitor invoices, and the 21
        payments that have landed; and the second's 16 months and 15 payments."""
        _publish_rates(self.publisher, SEEDED_ON)

        with today_is(SEEDED_ON):
            call_command("fetch_demo_rates", stdout=StringIO())

        assert NbpRate.objects.count() == 22 + 21 + 16 + 15

    @override_settings(DEMO=True)
    def test_with_every_rate_kept_it_prints_nothing(self) -> None:
        _publish_rates(self.publisher, SEEDED_ON)
        out = StringIO()

        with today_is(SEEDED_ON):
            call_command("fetch_demo_rates", stdout=out)

        assert out.getvalue() == ""

    @override_settings(DEMO=True)
    def test_last_months_rate_out_of_reach_is_said_and_stops_nothing(self) -> None:
        """At the turn of a month, with the history's rates kept: the first invoice's is fetched
        when it is drawn up."""
        _publish_rates(self.publisher, SEEDED_ON)
        with today_is(SEEDED_ON):
            call_command("fetch_demo_rates", stdout=StringIO())
        NbpRate.objects.filter(day=datetime.date(2026, 10, 31), currency=seeding.CURRENCY).delete()
        self.publisher.unreachable("api.nbp.pl")
        out = StringIO()

        with today_is(SEEDED_ON):
            call_command("fetch_demo_rates", stdout=out)

        assert out.getvalue() == (
            "Every rate a new account's history converts at is kept. Last month's was not fetched: "
            "the first invoice fetches it.\n"
        )

    @override_settings(DEMO=True)
    def test_nbp_out_of_reach_says_sign_ups_fetch_what_is_missing(self) -> None:
        self.publisher.unreachable("api.nbp.pl")

        with today_is(SEEDED_ON), pytest.raises(CommandError, match="Signing up fetches what is missing"):
            call_command("fetch_demo_rates", stdout=StringIO())


@override_settings(LOCAL=True)
class SeedDemoTests(DemoSeedTestCase):
    """`manage.py seed_demo`: the ready account and the invitation `make run` gives a local demo."""

    def _make(self) -> None:
        with today_is(SEEDED_ON):
            call_command("seed_demo", stdout=StringIO())

    def test_the_account_has_the_history_a_sign_up_starts_with(self) -> None:
        """Seeded by what seeds a sign-up, and let in once seeded."""
        _publish_rates(self.publisher, SEEDED_ON)

        self._make()

        user = User.objects.get(email=seed_demo.EMAIL)
        invoices = Invoice.objects.filter(user=user)
        assert user.is_active
        assert invoices.count() == SEEDED_INVOICES
        assert {record.state for record in invoices} == {Invoice.State.ACCEPTED}

    def test_the_password_opens_the_key_the_seller_token_is_sealed_under(self) -> None:
        """So sending to KSeF works once logged in with the printed password."""
        _publish_rates(self.publisher, SEEDED_ON)

        self._make()

        user = User.objects.get(email=seed_demo.EMAIL)
        seller = Seller.objects.get(user=user)
        assert keys.unseal(seller, keys.unlock(user, PASSWORD_DEV)) == seeding.FAKE_KSEF_TOKEN

    def test_it_logs_in_with_the_password(self) -> None:
        """Its address is confirmed, as an invitation confirms one, so the login page lets it in."""
        _publish_rates(self.publisher, SEEDED_ON)

        self._make()
        with today_is(SEEDED_ON):
            response = self.client.post(reverse("account_login"), {"login": seed_demo.EMAIL, "password": PASSWORD_DEV})

        self.assertRedirects(response, reverse("index"), fetch_redirect_response=False)

    @override_settings(MAIL_CATCHER=True)
    def test_the_mailed_invitation_signs_up_an_account_seeded_alike(self) -> None:
        """The link is a real invitation: following it signs up, and the account starts with the same history."""
        _publish_rates(self.publisher, SEEDED_ON)

        self._make()
        [message] = mail.outbox
        link = next(line.strip() for line in message.body.splitlines() if "invite=" in line)
        link = link.removeprefix(local_address())
        with today_is(SEEDED_ON):
            self.client.get(link)
            self.client.post(reverse("account_signup"), {"password1": PASSWORD})

        user = User.objects.get(email=INVITED_EMAIL)
        assert link.startswith("/accounts/signup/?invite=")
        assert Invoice.objects.filter(user=user).count() == SEEDED_INVOICES
        assert Invite.objects.get(email=INVITED_EMAIL).used_by == user

    def test_nbp_out_of_reach_makes_no_account(self) -> None:
        """The rates are fetched before the account is made, as at sign-up."""
        self.publisher.unreachable("api.nbp.pl")

        with (
            self.assertLogs("wad.accounts", level=logging.WARNING) as logged,
            pytest.raises(CommandError, match="No account made: its history could not be seeded"),
        ):
            self._make()

        assert not User.objects.exists()
        assert len(logged.output) == 1
        assert logged.output[0].startswith(
            "WARNING:wad.accounts:No account made: NBP did not answer for a rate its history needs"
        )

    def test_a_second_run_leaves_the_account_as_it_is(self) -> None:
        """`make run` seeds only a demo database it has just made, so a second seed is refused."""
        _publish_rates(self.publisher, SEEDED_ON)
        self._make()

        with pytest.raises(CommandError, match=r"demo@example\.com has an account already"):
            self._make()

        assert Invoice.objects.count() == SEEDED_INVOICES

    @override_settings(DEMO=False)
    def test_off_the_demo_it_refuses(self) -> None:
        """Only the demo seeds an account at sign-up."""
        with pytest.raises(CommandError, match="only runs on a local demo"):
            self._make()

    @override_settings(LOCAL=False)
    def test_on_a_deployed_demo_it_refuses(self) -> None:
        """Its password is public knowledge."""
        with pytest.raises(CommandError, match="only runs on a local demo"):
            self._make()

        assert not User.objects.exists()


class SocialContributionWagesTests(TestCase):
    def test_last_years_wages_are_there_already(self) -> None:
        """2025's, from which ZUS published a full base of 5 203,80 and a preferential one of 1 399,80."""
        announced = SocialContributionYear.objects.get(year=2025)

        assert announced.full_base == Decimal("5203.80")
        assert announced.preferential_base_in(datetime.date(2025, 7, 1)) == Decimal("1399.80")
