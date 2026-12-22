"""Filling a seller in from CEIDG by its NIP: the register's answer read, and the form's endpoint.

The entries are shaped as the live register's answers were, with made-up people in them.
"""

import datetime
import logging
import pathlib
import tempfile

import httpx
import pytest
from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.urls import reverse

from wad import ceidg, parties, views
from wad.fakes import ceidg as fake_ceidg
from wad.nip import valid_nip
from wad.tests.http import CEIDG_API, Publisher

NIP = "5206611611"
OTHER_NIP = "1234563218"
KEY = "made-up-key"

# The seller form's button, as the page draws it.
BUTTON = 'id="ceidg-fill"'

BUSINESS_ADDRESS = {
    "ulica": "ul. Krucza",
    "budynek": "149",
    "lokal": "7",
    "miasto": "Warszawa",
    "gmina": "Warszawa",
    "powiat": "Warszawa",
    "wojewodztwo": "MAZOWIECKIE",
    "kraj": "PL",
    "kod": "00-522",
    "terc": "1465011",
    "simc": "0918123",
    "ulic": "00001",
}
CORRESPONDENCE_ADDRESS = {
    "ulica": "ul. Krzycka",
    "budynek": "912",
    "miasto": "Wrocław",
    "gmina": "Wrocław",
    "powiat": "Wrocław",
    "wojewodztwo": "DOLNOŚLĄSKIE",
    "kraj": "PL",
    "kod": "53-020",
    "terc": "0264011",
    "simc": "0986283",
}


def business_entry(status: str = "AKTYWNY", started: str = "2021-03-01", **changes: object) -> dict:
    """A sole trader's entry, as the register's `firma` lists one."""
    entry = {
        "id": "00000000-0000-0000-0000-000000000001",
        "nazwa": "Tomasz Sarniecki Software",
        "adresDzialalnosci": BUSINESS_ADDRESS,
        "adresKorespondencyjny": CORRESPONDENCE_ADDRESS,
        "wlasciciel": {"imie": "Tomasz", "nazwisko": "Sarniecki", "nip": NIP, "regon": "946102739"},
        "obywatelstwa": [{"symbol": "PL", "kraj": "Polska"}],
        "rokPkd": "2007",
        "pkd": [{"kod": "6201Z", "nazwa": "Działalność związana z oprogramowaniem"}],
        "dataRozpoczecia": started,
        "status": status,
        "numerStatusu": 1,
        "link": "https://dane.biznes.gov.pl/api/ceidg/v3/firma/00000000-0000-0000-0000-000000000001",
    }

    return {**entry, **changes}


def _found() -> ceidg.Business:
    business = ceidg.lookup(NIP)
    assert business is not None
    return business


@override_settings(CEIDG_API_KEY=KEY)
class LookupTests(TestCase):
    # Assigned by the autouse publisher fixture.
    publisher: Publisher

    def test_reads_what_the_form_asks_for(self) -> None:
        self.publisher.add_business(NIP, business_entry())

        business = ceidg.lookup(NIP)

        assert business == ceidg.Business(
            name="Tomasz Sarniecki Software",
            first_name="Tomasz",
            last_name="Sarniecki",
            regon="946102739",
            address="ul. Krucza 149/7\n00-522 Warszawa",
            building="149",
            unit="7",
            started_on=datetime.date(2021, 3, 1),
            suspended_on=None,
            status=ceidg.Status.ACTIVE,
            pkd=("6201Z",),
            pkd_version="2007",
        )

    def test_asks_once_with_the_key_and_the_nip(self) -> None:
        self.publisher.add_business(NIP, business_entry())

        ceidg.lookup(NIP)

        [request] = self.publisher.requests
        assert request.url.host == CEIDG_API
        assert request.url.params["nip"] == NIP
        assert request.headers["Authorization"] == f"Bearer {KEY}"

    def test_a_nip_the_register_holds_nothing_under_is_none(self) -> None:
        """The register answers 204 for it."""
        assert ceidg.lookup(NIP) is None

    def test_an_empty_list_is_none(self) -> None:
        self.publisher.add_business(NIP)

        assert ceidg.lookup(NIP) is None

    def test_an_active_entry_is_taken_over_the_others(self) -> None:
        self.publisher.add_business(
            NIP,
            business_entry("WYKRESLONY", "2024-01-01", nazwa="Closed"),
            business_entry("ZAWIESZONY", "2023-01-01", nazwa="Suspended"),
            business_entry("AKTYWNY", "2015-01-01", nazwa="Active"),
        )

        business = ceidg.lookup(NIP)

        assert business is not None
        assert business.name == "Active"

    def test_the_day_it_was_suspended_is_read_only_while_it_is(self) -> None:
        for status, day in (("ZAWIESZONY", datetime.date(2025, 5, 10)), ("AKTYWNY", None)):
            with self.subTest(status=status):
                self.publisher.add_business(NIP, business_entry(status, dataZawieszenia="2025-05-10"))

                assert _found().suspended_on == day

    def test_then_a_suspended_one_then_one_not_started_then_a_closed_one(self) -> None:
        self.publisher.add_business(
            NIP,
            business_entry("WYKRESLONY", nazwa="Closed"),
            business_entry("OCZEKUJE_NA_ROZPOCZECIE_DZIALANOSCI", nazwa="Waiting"),
            business_entry("ZAWIESZONY", nazwa="Suspended"),
        )
        assert _found().name == "Suspended"

        self.publisher.add_business(
            NIP,
            business_entry("WYKRESLONY", nazwa="Closed"),
            business_entry("OCZEKUJE_NA_ROZPOCZECIE_DZIALANOSCI", nazwa="Waiting"),
        )
        assert _found().status == ceidg.Status.NOT_STARTED

        self.publisher.add_business(NIP, business_entry("WYKRESLONY", nazwa="Closed"))
        assert _found().status == ceidg.Status.CLOSED

    def test_of_one_status_the_latest_start_is_taken(self) -> None:
        self.publisher.add_business(
            NIP,
            business_entry("WYKRESLONY", "2012-05-01", nazwa="First"),
            business_entry("WYKRESLONY", "2019-09-01", nazwa="Second"),
            business_entry("WYKRESLONY", "2016-02-01", nazwa="Between"),
        )

        assert _found().name == "Second"

    def test_of_entries_tied_on_both_the_first_listed_is_taken(self) -> None:
        """The register can hold two active entries under one NIP. Nothing tells them apart, and
        the user checks the filled form anyway."""
        self.publisher.add_business(NIP, business_entry(nazwa="Listed first"), business_entry(nazwa="Listed second"))

        assert _found().name == "Listed first"

    def test_a_partner_in_a_civil_partnership_alone_is_no_business(self) -> None:
        self.publisher.add_business(NIP, business_entry("WYLACZNIE_W_FORMIE_SPOLKI"))

        assert ceidg.lookup(NIP) is None

    def test_a_status_the_register_adds_later_is_passed_over(self) -> None:
        self.publisher.add_business(
            NIP, business_entry("NOWY_STATUS", nazwa="Unknown"), business_entry("WYKRESLONY", nazwa="Closed")
        )

        assert _found().name == "Closed"

    def test_without_a_business_address_the_correspondence_address_is_taken(self) -> None:
        """Many sole traders have no fixed business address."""
        for business_address in ({}, None, dict.fromkeys(BUSINESS_ADDRESS, "")):
            self.publisher.add_business(NIP, business_entry(adresDzialalnosci=business_address))

            business = _found()
            assert (business.address, business.building, business.unit) == (
                "ul. Krzycka 912\n53-020 Wrocław",
                "912",
                "",
            )

        self.publisher.add_business(
            NIP, {key: value for key, value in business_entry().items() if key != "adresDzialalnosci"}
        )
        assert _found().address == "ul. Krzycka 912\n53-020 Wrocław"

    def test_a_building_number_holding_a_slash_is_kept_apart_from_the_unit(self) -> None:
        """The row joins the building and the unit with a "/", which a building such as 12/14 holds too."""
        self.publisher.add_business(
            NIP, business_entry(adresDzialalnosci=BUSINESS_ADDRESS | {"budynek": "12/14", "lokal": "5"})
        )

        business = _found()

        assert (business.address, business.building, business.unit) == (
            "ul. Krucza 12/14/5\n00-522 Warszawa",
            "12/14",
            "5",
        )

    def test_a_place_with_no_streets_is_addressed_by_its_name(self) -> None:
        village = {"budynek": "123", "miasto": "Zawoja", "kod": "34-222", "kraj": "PL"}
        self.publisher.add_business(NIP, business_entry(adresDzialalnosci=village))

        assert _found().address == "Zawoja 123\n34-222 Zawoja"

    def test_no_address_at_all_leaves_it_empty(self) -> None:
        self.publisher.add_business(NIP, business_entry(adresDzialalnosci={}, adresKorespondencyjny={}))

        assert _found().address == ""

    def test_only_the_first_given_name_is_taken(self) -> None:
        """The form asks for the first given name only, as a DRA and JPK_EWP take it."""
        owner = {"imie": "Anna  Maria", "nazwisko": "Kowalska-Nowak", "nip": NIP, "regon": "946102739"}
        self.publisher.add_business(NIP, business_entry(wlasciciel=owner))

        business = ceidg.lookup(NIP)

        assert business is not None
        assert business.first_name == "Anna"
        assert business.last_name == "Kowalska-Nowak"

    def test_the_pkd_codes_come_main_one_first_each_once_with_their_version(self) -> None:
        """The register lists the main code among the others too."""
        listed = [{"kod": "6290Z"}, {"kod": "6210B"}, {"kod": "7022Z"}]
        self.publisher.add_business(NIP, business_entry(rokPkd="2025", pkd=listed, pkdGlowny={"kod": "6210B"}))

        business = _found()

        assert (business.pkd, business.pkd_version) == (("6210B", "6290Z", "7022Z"), "2025")

    def test_only_pkd_codes_are_taken(self) -> None:
        """What is not one is left out, so a business with no code that is one has none known."""
        self.publisher.add_business(NIP, business_entry(pkd=[{"kod": "6210B"}, {"kod": "X"}, {"nazwa": "No code"}]))
        assert _found().pkd == ("6210B",)

        self.publisher.add_business(NIP, business_entry(pkd=[{"kod": "brak"}]))
        assert _found().pkd == ()

    def test_values_are_taken_as_the_register_holds_them(self) -> None:
        """Not re-cased: the user edits what they want different."""
        owner = {"imie": "JAN", "nazwisko": "KLONOWIAK", "nip": NIP, "regon": "946102739"}
        self.publisher.add_business(NIP, business_entry(nazwa="JAN KLONOWIAK USŁUGI", wlasciciel=owner))

        business = ceidg.lookup(NIP)

        assert business is not None
        assert (business.name, business.first_name, business.last_name) == ("JAN KLONOWIAK USŁUGI", "JAN", "KLONOWIAK")

    def test_what_the_register_leaves_out_is_empty(self) -> None:
        entry = {"nazwa": "Bare", "wlasciciel": {"nip": NIP}, "status": "AKTYWNY"}
        self.publisher.add_business(NIP, entry)

        business = ceidg.lookup(NIP)

        assert business == ceidg.Business(
            name="Bare",
            first_name="",
            last_name="",
            regon="",
            address="",
            building="",
            unit="",
            started_on=None,
            suspended_on=None,
            status=ceidg.Status.ACTIVE,
            pkd=(),
            pkd_version="",
        )

    def test_too_many_requests_is_unreachable(self) -> None:
        self.publisher.ceidg_answers(429)

        with pytest.raises(ceidg.CeidgUnreachableError, match="HTTP 429"):
            ceidg.lookup(NIP)

    def test_a_server_error_is_unreachable(self) -> None:
        self.publisher.fails(CEIDG_API, 1)

        with pytest.raises(ceidg.CeidgUnreachableError):
            ceidg.lookup(NIP)

    def test_no_connection_is_unreachable(self) -> None:
        self.publisher.unreachable(CEIDG_API)

        with pytest.raises(ceidg.CeidgUnreachableError, match="could not be asked"):
            ceidg.lookup(NIP)

    def test_an_answer_that_cannot_be_read_is_unreachable(self) -> None:
        for entry in ({"status": "AKTYWNY", "dataRozpoczecia": "not a date"}, "not an entry"):
            self.publisher.add_business(NIP, entry)  # ty: ignore[invalid-argument-type]

            with pytest.raises(ceidg.CeidgUnreachableError, match="could not be read"):
                ceidg.lookup(NIP)

    def test_entries_that_are_not_a_list_are_unreachable_not_none(self) -> None:
        """Read as no entries, they would tell the user the register holds nothing under their NIP."""
        for firma in ({}, "", None):
            self.publisher.lists_for(NIP, firma)

            with pytest.raises(ceidg.CeidgUnreachableError, match="could not be read"):
                ceidg.lookup(NIP)

    def test_a_refused_key_is_logged_as_an_error_without_the_nip_or_the_key(self) -> None:
        """A revoked key does not pass on its own, so it has to reach the error reports."""
        self.publisher.ceidg_answers(401)

        with (
            self.assertLogs("wad.ceidg", logging.ERROR) as logged,
            pytest.raises(ceidg.CeidgUnreachableError) as raised,
        ):
            ceidg.lookup(NIP)

        written = " ".join(logged.output) + str(raised.value)
        assert "401" in written
        assert NIP not in written
        assert KEY not in written


class AvailableTests(TestCase):
    def test_offered_with_a_key(self) -> None:
        with override_settings(CEIDG_API_KEY=KEY):
            assert ceidg.available()

        assert not ceidg.available()

    @override_settings(FAKE_SUBMISSIONS=True)
    def test_offered_with_the_fakes_on_without_one(self) -> None:
        """The demo turns the fakes on, so it is offered there too."""
        assert ceidg.available()


class FakeTestCase(TestCase):
    """The fakes on, with the fakes' database in a directory that goes with the test."""

    # Assigned by the autouse publisher fixture.
    publisher: Publisher

    def setUp(self) -> None:
        super().setUp()

        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.path = pathlib.Path(directory) / "fakes.sqlite3"
        self.enterContext(override_settings(FAKE_SUBMISSIONS=True, FAKES_DB_PATH=self.path))
        self.fake = fake_ceidg.Ceidg(self.path)


class FakeTests(FakeTestCase):
    @override_settings(CEIDG_API_KEY=KEY)
    def test_the_fakes_on_ask_the_fake_whatever_the_key(self) -> None:
        business = ceidg.lookup(NIP)

        assert business is not None
        assert business.status == ceidg.Status.ACTIVE
        assert business.name
        assert self.publisher.requests == []

    def test_the_fake_answers_what_the_seller_form_takes(self) -> None:
        for nip in (NIP, OTHER_NIP):
            business = ceidg.lookup(nip)

            assert business is not None
            assert parties.valid_regon(business.regon)
            assert len(business.address.splitlines()) == 2
            assert business.first_name in business.name
            assert business.started_on is not None
            assert (business.pkd, business.pkd_version) == (("6210B",), "2025")
            assert business == ceidg.lookup(nip)

        assert ceidg.lookup(NIP) != ceidg.lookup(OTHER_NIP)

    def test_the_fake_refuses_a_nip_that_is_not_one_leaving_the_answer_chosen(self) -> None:
        """Refused as the register refuses one, before the answer chosen applies, so it waits for a
        NIP that is one."""
        nip = "5206611612"
        assert not valid_nip(nip)
        self.fake.answer_next(fake_ceidg.Outcome.NOT_FOUND)

        assert self.fake.transport().handle_request(_request(nip)).status_code == 400
        assert self.fake.next() == fake_ceidg.Outcome.NOT_FOUND

    def test_a_suspended_or_closed_business_is_dated_as_the_register_dates_it(self) -> None:
        """The day it was suspended, or the days it closed and left the register, none before it started."""
        suspended = fake_ceidg.entry(NIP, fake_ceidg.Outcome.SUSPENDED)
        closed = fake_ceidg.entry(NIP, fake_ceidg.Outcome.CLOSED)

        assert suspended["status"] == "ZAWIESZONY"
        assert suspended["dataRozpoczecia"] < suspended["dataZawieszenia"]
        assert closed["status"] == "WYKRESLONY"
        assert closed["dataRozpoczecia"] < closed["dataZakonczenia"] < closed["dataWykreslenia"]
        assert {key: value for key, value in suspended.items() if not key.startswith(("data", "status"))} == {
            key: value for key, value in closed.items() if not key.startswith(("data", "status"))
        }


class FakeAnswerTests(FakeTestCase):
    """The answer chosen for the fake's next lookup, as the seller form's and the setup wizard's
    Find my business get it from their endpoint."""

    def setUp(self) -> None:
        super().setUp()

        self.client.force_login(User.objects.create_user(username="owner"))

    def _look_up(self) -> tuple[int, dict]:
        response = self.client.post(reverse("seller_lookup"), {"nip": NIP})

        return response.status_code, response.json()

    def _answered(self, outcome: fake_ceidg.Outcome) -> tuple[int, dict]:
        """The answer to a lookup with `outcome` chosen, after which the fake finds the business again."""
        self.fake.answer_next(outcome)

        answered = self._look_up()

        assert self.fake.next() == fake_ceidg.Outcome.FOUND
        assert self._look_up()[1]["status"] == "Active"

        return answered

    def test_by_default_the_business_is_found_active(self) -> None:
        status, answer = self._look_up()

        assert status == 200
        assert (answer["notice"], answer["status"], answer["state"]) == ("", "Active", "active")
        assert answer["fields"]["regon"] == fake_ceidg.regon(NIP)
        assert self.publisher.requests == []

    def test_not_found_is_said_as_for_a_nip_the_register_does_not_hold(self) -> None:
        assert self._answered(fake_ceidg.Outcome.NOT_FOUND) == (
            200,
            {"errors": {"nip": views.CEIDG_NOT_FOUND}, "searched": True},
        )

    def test_unreachable_is_said_as_for_a_register_not_answering(self) -> None:
        with self.assertLogs("wad.views", logging.WARNING) as logged:
            answered = self._answered(fake_ceidg.Outcome.UNREACHABLE)

        assert answered == (502, {"error": views.CEIDG_UNREACHABLE})
        assert logged.output == ["WARNING:wad.views:A CEIDG lookup failed: CEIDG could not be asked."]

    def test_a_suspended_business_fills_the_form_saying_so(self) -> None:
        status, answer = self._answered(fake_ceidg.Outcome.SUSPENDED)

        assert status == 200
        assert (answer["notice"], answer["status"], answer["state"]) == (
            "Business suspended.",
            "Suspended",
            "suspended",
        )
        entry = fake_ceidg.entry(NIP, fake_ceidg.Outcome.SUSPENDED)
        assert answer["fields"]["name"] == entry["nazwa"]
        assert answer["fields"]["suspended_on"] == entry["dataZawieszenia"]

    def test_a_closed_business_fills_the_form_saying_so(self) -> None:
        status, answer = self._answered(fake_ceidg.Outcome.CLOSED)

        assert status == 200
        assert (answer["notice"], answer["status"], answer["state"]) == ("Business closed.", "Closed", "closed")
        assert answer["fields"]["name"] == fake_ceidg.entry(NIP)["nazwa"]

    def test_without_the_fakes_the_register_is_asked_and_the_answer_chosen_waits(self) -> None:
        """Production never runs with the fakes (settings refuse them there), so its lookups go to
        the register under the key, whatever the fakes' database holds."""
        self.fake.answer_next(fake_ceidg.Outcome.CLOSED)
        self.publisher.add_business(NIP, business_entry())

        with override_settings(FAKE_SUBMISSIONS=False, CEIDG_API_KEY=KEY):
            status, answer = self._look_up()

        assert (status, answer["status"], answer["fields"]["name"]) == (200, "Active", "Tomasz Sarniecki Software")
        assert [request.url.host for request in self.publisher.requests] == [CEIDG_API]
        assert self.fake.next() == fake_ceidg.Outcome.CLOSED

    def test_without_the_fakes_or_a_key_there_is_no_lookup(self) -> None:
        with override_settings(FAKE_SUBMISSIONS=False):
            response = self.client.post(reverse("seller_lookup"), {"nip": NIP})

        assert response.status_code == 404


def _request(nip: str) -> httpx.Request:
    return httpx.Request("GET", ceidg.URL, params={"nip": nip})


@override_settings(CEIDG_API_KEY=KEY)
class EndpointTests(TestCase):
    # Assigned by the autouse publisher fixture.
    publisher: Publisher

    def setUp(self) -> None:
        self.client.force_login(User.objects.create_user(username="owner"))

    def _look_up(self, nip: str = NIP) -> dict:
        response = self.client.post(reverse("seller_lookup"), {"nip": nip})
        self.last_status = response.status_code
        return response.json()

    def test_answers_with_the_form_fields(self) -> None:
        self.publisher.add_business(NIP, business_entry())

        answer = self._look_up(f" {NIP} ")

        assert self.last_status == 200
        assert answer == {
            "fields": {
                "name": "Tomasz Sarniecki Software",
                "address": "ul. Krucza 149/7\n00-522 Warszawa",
                "address_building": "149",
                "address_unit": "7",
                "regon": "946102739",
                "first_name": "Tomasz",
                "last_name": "Sarniecki",
                "business_started_on": "2021-03-01",
                "pkd_codes": "6201Z",
                "pkd_version": "2007",
            },
            "notice": "",
            "status": "Active",
            "state": "active",
        }

    def test_leaves_out_what_the_register_does_not_hold(self) -> None:
        self.publisher.add_business(NIP, {"nazwa": "Bare", "wlasciciel": {"nip": NIP}, "status": "AKTYWNY"})

        assert self._look_up()["fields"] == {"name": "Bare"}

    def test_says_when_the_business_is_not_trading(self) -> None:
        for status, notice, shown in (
            ("ZAWIESZONY", "Business suspended.", "Suspended"),
            ("OCZEKUJE_NA_ROZPOCZECIE_DZIALANOSCI", "Business not started yet.", "Not started"),
            ("WYKRESLONY", "Business closed.", "Closed"),
        ):
            self.publisher.add_business(NIP, business_entry(status))

            answer = self._look_up()

            assert (answer["notice"], answer["status"]) == (notice, shown)
            assert answer["fields"]["name"] == "Tomasz Sarniecki Software"

    def test_a_nip_written_with_dashes_or_a_pl_prefix_is_looked_up_bare(self) -> None:
        """As CEIDG and invoices print one, and as a VAT-UE states it."""
        self.publisher.add_business(NIP, business_entry())

        for written in ("520-661-16-11", "PL 520 661 16 11", "pl5206611611"):
            answer = self._look_up(written)

            assert self.last_status == 200, written
            assert answer["fields"]["name"] == "Tomasz Sarniecki Software"

    def test_a_nip_that_is_not_one_is_refused_without_asking(self) -> None:
        for nip, error in (
            ("", "Enter the NIP."),
            ("5206611612", "Check the NIP for a typo."),
            ("12345", "Enter a valid NIP: 10 digits."),
            ("52066116AB", "Enter a valid NIP: 10 digits."),
            ("PL", "Enter a valid NIP: 10 digits."),
            ("5206611611\uff14", "Enter a valid NIP: 10 digits."),
        ):
            answer = self._look_up(nip)

            assert self.last_status == 200
            assert answer == {"errors": {"nip": error}}

        assert self.publisher.requests == []

    def test_a_nip_not_in_the_register_is_said_under_the_nip(self) -> None:
        answer = self._look_up()

        assert self.last_status == 200
        assert answer == {"errors": {"nip": views.CEIDG_NOT_FOUND}, "searched": True}

    def test_a_register_not_answering_is_said_in_the_notice(self) -> None:
        self.publisher.unreachable(CEIDG_API)

        with self.assertLogs("wad.views", logging.WARNING) as logged:
            answer = self._look_up()

        assert self.last_status == 502
        assert answer == {"error": views.CEIDG_UNREACHABLE}
        assert NIP not in " ".join(logged.output)

    def test_one_address_is_limited_to_a_few_lookups_an_hour(self) -> None:
        self.publisher.add_business(NIP, business_entry())
        for _ in range(views.CEIDG_LOOKUPS):
            self._look_up()
            assert self.last_status == 200

        answer = self._look_up()

        assert self.last_status == 429
        assert answer == {"error": views.TOO_MANY_LOOKUPS}
        assert len(self.publisher.requests) == views.CEIDG_LOOKUPS

    def test_only_posted(self) -> None:
        assert self.client.get(reverse("seller_lookup"), {"nip": NIP}).status_code == 405

    def test_not_served_without_a_key(self) -> None:
        with override_settings(CEIDG_API_KEY=""):
            response = self.client.post(reverse("seller_lookup"), {"nip": NIP})

        assert response.status_code == 404
        assert self.publisher.requests == []

    def test_a_visitor_logged_out_is_sent_to_log_in(self) -> None:
        self.client.logout()

        response = self.client.post(reverse("seller_lookup"), {"nip": NIP})

        assert response.status_code == 302
        assert self.publisher.requests == []


class ButtonTests(TestCase):
    def setUp(self) -> None:
        self.client.force_login(User.objects.create_user(username="owner"))

    def test_the_seller_form_offers_it_with_a_key(self) -> None:
        with override_settings(CEIDG_API_KEY=KEY):
            self.assertContains(self.client.get(reverse("seller_create")), BUTTON)

    @override_settings(FAKE_SUBMISSIONS=True)
    def test_and_with_the_fakes_on_without_one(self) -> None:
        """The demo's included, and a local instance explored with the fakes on."""
        self.assertContains(self.client.get(reverse("seller_create")), BUTTON)
        self.assertContains(self.client.get(reverse("setup")), BUTTON)

    def test_hidden_without_a_key(self) -> None:
        self.assertNotContains(self.client.get(reverse("seller_create")), BUTTON)

    @override_settings(CEIDG_API_KEY=KEY)
    def test_the_buyer_form_does_not_offer_it(self) -> None:
        self.assertNotContains(self.client.get(reverse("buyer_create")), BUTTON)

    @override_settings(CEIDG_API_KEY=KEY)
    def test_the_setup_wizard_offers_it_saying_the_business_was_found(self) -> None:
        """With the register's status shown beside the name once it answers."""
        response = self.client.get(reverse("setup"))

        self.assertContains(response, BUTTON)
        self.assertContains(response, 'data-found="Found your business."')
        self.assertContains(response, 'id="ceidg-status" hidden')
