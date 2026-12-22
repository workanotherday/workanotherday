"""Checking a buyer's VAT number in VIES: what is asked, how each answer is read, and where the
answer is kept and shown.

The answers are VIES's own shapes, as its REST service gave them on 2026-12-01 (`wad/vies.py`); the
fake answers in them too (`wad/fakes/vies.py`), and the stand-in answers with the fake unless a
test arranges another answer.
"""

import datetime
import json
import logging
from unittest import mock

import httpx
import pytest
from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.urls import reverse

from wad import vies
from wad.calendar_utils import today_in_poland
from wad.fakes import vies as fake_vies
from wad.models import Buyer, Contract, ViesResult
from wad.tests.factories import PARTY_ADDRESS
from wad.tests.http import VIES_API, Publisher

# VIES's test service, which answers 100 valid and 200 not valid for any member state.
TEST_SERVICE_URL = "https://ec.europa.eu/taxation_customs/vies/rest-api/check-vat-test-service"

NUMBER = "253821484"
NOT_VALID_NUMBER = f"{fake_vies.NOT_VALID_DIGITS}582762"


def _buyer(country: str = "DE", tax_id: str = NUMBER, **fields: object) -> Buyer:
    return Buyer(
        user=User.objects.get_or_create(username="owner")[0], name="Kernfeld", country=country, tax_id=tax_id, **fields
    )


class CheckTests(TestCase):
    # Assigned by the autouse publisher fixture.
    publisher: Publisher

    def _asked(self) -> list[dict]:
        """What each request to VIES posted."""
        return [json.loads(request.content) for request in self.publisher.requests if request.url.host == VIES_API]

    def test_a_valid_number_is_kept_with_its_prefix_and_the_day(self) -> None:
        buyer = _buyer()

        vies.check(buyer)

        assert (buyer.vies_number, buyer.vies_result, buyer.vies_checked_on) == (
            f"DE{NUMBER}",
            ViesResult.VALID,
            today_in_poland(),
        )
        assert self._asked() == [{"countryCode": "DE", "vatNumber": NUMBER}]
        assert str(self.publisher.requests[0].url) == vies.URL

    def test_a_number_vies_does_not_hold_is_not_valid(self) -> None:
        buyer = _buyer(tax_id=NOT_VALID_NUMBER)

        vies.check(buyer)

        assert buyer.vies_result == ViesResult.NOT_VALID

    def test_the_number_goes_without_prefix_spacing_or_lower_case(self) -> None:
        """VIES takes the number alone, in capitals and unbroken, however the form was given it."""
        for country, typed, sent in (
            ("DE", f"DE {NUMBER[:3]} {NUMBER[3:]}", ("DE", NUMBER)),
            ("AT", "atu12345678", ("AT", "U12345678")),
            ("GR", "EL092395199", ("EL", "092395199")),
            ("GR", "GR092395199", ("EL", "092395199")),
            ("NL", "nl123456789b01", ("NL", "123456789B01")),
        ):
            buyer = _buyer(country=country, tax_id=typed)

            vies.check(buyer)

            assert self._asked()[-1] == {"countryCode": sent[0], "vatNumber": sent[1]}
            assert buyer.vies_number == "".join(sent)

    def test_only_a_business_in_another_member_state_is_asked_about(self) -> None:
        """A Polish, a Swiss and a British buyer, and one in the EU with no tax number, are not asked
        about, and an answer kept from before is emptied."""
        for country, tax_id in (
            ("PL", "5206611611"),
            ("CH", "CHE-123.456.789"),
            ("GB", "123456789"),
            ("DE", ""),
            ("DE", " - "),
        ):
            buyer = _buyer(
                country=country,
                tax_id=tax_id,
                vies_number=f"DE{NUMBER}",
                vies_result=ViesResult.VALID,
                vies_checked_on=today_in_poland(),
            )

            assert not vies.applies(buyer)
            vies.check(buyer)

            assert (buyer.vies_number, buyer.vies_result, buyer.vies_checked_on) == ("", "", None)

        assert self._asked() == []

    def test_a_number_answered_today_is_not_asked_about_again(self) -> None:
        """VIES's terms count one number checked twice in a day as abuse."""
        buyer = _buyer()
        vies.check(buyer)

        vies.check(buyer)

        assert len(self._asked()) == 1
        assert buyer.vies_result == ViesResult.VALID

    def test_a_number_answered_on_an_earlier_day_is_asked_about_again(self) -> None:
        yesterday = today_in_poland() - datetime.timedelta(days=1)
        buyer = _buyer(vies_number=f"DE{NUMBER}", vies_result=ViesResult.NOT_VALID, vies_checked_on=yesterday)

        vies.check(buyer)

        assert len(self._asked()) == 1
        assert (buyer.vies_result, buyer.vies_checked_on) == (ViesResult.VALID, today_in_poland())

    def test_another_number_is_asked_about_the_same_day(self) -> None:
        buyer = _buyer()
        vies.check(buyer)

        buyer.tax_id = NOT_VALID_NUMBER
        vies.check(buyer)

        assert len(self._asked()) == 2
        assert (buyer.vies_number, buyer.vies_result) == (f"DE{NOT_VALID_NUMBER}", ViesResult.NOT_VALID)

    def test_no_answer_today_is_asked_again_the_same_day(self) -> None:
        """No answer is no check, so nothing is checked twice."""
        buyer = _buyer(
            vies_number=f"DE{NUMBER}", vies_result=ViesResult.NOT_ANSWERED, vies_checked_on=today_in_poland()
        )

        vies.check(buyer)

        assert len(self._asked()) == 1
        assert buyer.vies_result == ViesResult.VALID

    def test_no_answer_leaves_a_number_not_valid(self) -> None:
        """Kept with the day of VIES's answer, so it goes on blocking the VAT-UE."""
        yesterday = today_in_poland() - datetime.timedelta(days=1)
        buyer = _buyer(vies_number=f"DE{NUMBER}", vies_result=ViesResult.NOT_VALID, vies_checked_on=yesterday)
        self.publisher.unreachable(VIES_API)

        with self.assertLogs("wad.vies", logging.WARNING):
            vies.check(buyer)

        assert (buyer.vies_result, buyer.vies_checked_on) == (ViesResult.NOT_VALID, yesterday)

        buyer.tax_id = NOT_VALID_NUMBER
        with self.assertLogs("wad.vies", logging.WARNING):
            vies.check(buyer)

        assert (buyer.vies_number, buyer.vies_result) == (f"DE{NOT_VALID_NUMBER}", ViesResult.NOT_ANSWERED)

    def test_no_answer_replaces_a_number_valid_before(self) -> None:
        """So the month's page says to check it by hand."""
        yesterday = today_in_poland() - datetime.timedelta(days=1)
        buyer = _buyer(vies_number=f"DE{NUMBER}", vies_result=ViesResult.VALID, vies_checked_on=yesterday)
        self.publisher.unreachable(VIES_API)

        with self.assertLogs("wad.vies", logging.WARNING):
            vies.check(buyer)

        assert (buyer.vies_result, buyer.vies_checked_on) == (ViesResult.NOT_ANSWERED, today_in_poland())


class AnswerTests(TestCase):
    # Assigned by the autouse publisher fixture.
    publisher: Publisher

    def _no_answer(self) -> str:
        """Ask, expecting no answer, and give what was logged, which must not name the number."""
        with self.assertLogs("wad.vies", logging.WARNING) as logged:
            assert vies.ask("DE", NUMBER) == ViesResult.NOT_ANSWERED

        written = " ".join(logged.output)
        assert NUMBER not in written
        return written

    def test_vies_unreachable_is_no_answer(self) -> None:
        self.publisher.unreachable(VIES_API)

        assert "ConnectError" in self._no_answer()

    def test_a_server_error_is_no_answer(self) -> None:
        self.publisher.fails(VIES_API, 1)

        assert "HTTP 500" in self._no_answer()

    def test_a_member_state_down_is_no_answer(self) -> None:
        """VIES says so in a 200, with the request not processed."""
        for error in ("MS_UNAVAILABLE", "SERVICE_UNAVAILABLE", "TIMEOUT", "MS_MAX_CONCURRENT_REQ"):
            self.publisher.vies_answers(200, {"actionSucceed": False, "errorWrappers": [{"error": error}]})

            assert error in self._no_answer()

    def test_an_answer_that_cannot_be_read_is_no_answer(self) -> None:
        for body in ([], "valid", {"valid": "true"}, {"errorWrappers": "MS_UNAVAILABLE"}, {"errorWrappers": ["x"]}):
            self.publisher.vies_answers(200, body)

            assert "no error code" in self._no_answer()

    def test_a_body_that_is_not_json_is_no_answer(self) -> None:
        def page(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, text="<html>", request=request)

        with mock.patch.object(fake_vies, "handle", side_effect=page):
            assert "HTTP 200, no error code" in self._no_answer()

    def test_a_valid_flag_on_an_error_status_is_no_answer(self) -> None:
        self.publisher.vies_answers(500, {"valid": True})

        assert "HTTP 500" in self._no_answer()

    def test_a_number_vies_cannot_take_is_not_valid(self) -> None:
        """INVALID_INPUT: no register holds what VIES cannot take as a number."""
        self.publisher.vies_answers(400, {"actionSucceed": False, "errorWrappers": [{"error": "INVALID_INPUT"}]})

        assert vies.ask("DE", "X") == ViesResult.NOT_VALID


class FakeTests(TestCase):
    # Assigned by the autouse publisher fixture.
    publisher: Publisher

    @override_settings(FAKE_SUBMISSIONS=True)
    def test_with_the_fakes_on_vies_is_the_fake(self) -> None:
        assert vies.ask("DE", NUMBER) == ViesResult.VALID
        assert vies.ask("AT", f"U{fake_vies.NOT_VALID_DIGITS}00000") == ViesResult.NOT_VALID
        assert self.publisher.requests == []

    def test_the_fake_refuses_what_vies_refuses(self) -> None:
        for body in ({"countryCode": "GR", "vatNumber": NUMBER}, {"countryCode": "DE", "vatNumber": ""}, "not json"):
            content = json.dumps(body).encode() if isinstance(body, dict) else body.encode()
            answer = fake_vies.handle(httpx.Request("POST", vies.URL, content=content)).json()

            assert answer == {"actionSucceed": False, "errorWrappers": [{"error": "INVALID_INPUT"}]}


@pytest.mark.live
class PublishedViesTests(TestCase):
    """VIES's own test service, which answers 100 valid and 200 not valid, read as a check is."""

    def test_its_answers_are_read(self) -> None:
        with mock.patch.object(vies, "URL", TEST_SERVICE_URL):
            assert vies.ask("DE", "100") == ViesResult.VALID
            assert vies.ask("DE", "200") == ViesResult.NOT_VALID


class FormTests(TestCase):
    # Assigned by the autouse publisher fixture.
    publisher: Publisher

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="owner")
        self.client.force_login(self.user)

    def _save(self, buyer: Buyer | None = None, **fields: str) -> Buyer:
        data = {"name": "Kernfeld Systeme GmbH", "country": "DE", "address": PARTY_ADDRESS, "tax_id": NUMBER, **fields}
        url = reverse("buyer_edit", kwargs={"pk": buyer.pk}) if buyer else reverse("buyer_create")

        response = self.client.post(url, data)

        assert response.status_code == 302
        return Buyer.objects.get(user=self.user, name=data["name"])

    def test_saving_checks_the_number_and_the_form_and_list_show_the_answer(self) -> None:
        buyer = self._save()

        assert (buyer.vies_number, buyer.vies_result, buyer.vies_checked_on) == (
            f"DE{NUMBER}",
            ViesResult.VALID,
            today_in_poland(),
        )
        today = f"{today_in_poland().day} {today_in_poland():%b}"
        valid = f'<span class="text-muted">Valid on {today}</span>'
        self.assertContains(self.client.get(reverse("buyer_edit", kwargs={"pk": buyer.pk})), valid)
        self.assertContains(self.client.get(reverse("buyer_list")), valid)

    def test_a_number_not_valid_is_saved_and_shown_in_red(self) -> None:
        buyer = self._save(tax_id=NOT_VALID_NUMBER)

        assert buyer.vies_result == ViesResult.NOT_VALID
        self.assertContains(self.client.get(reverse("buyer_list")), '<span class="chip chip-rejected">Not valid on ')
        page = self.client.get(reverse("buyer_edit", kwargs={"pk": buyer.pk}))
        self.assertContains(page, "Check the number with the buyer.")

    def test_a_check_from_another_year_shows_its_year(self) -> None:
        """Without the year it would look as fresh in March as on the day of the check."""
        buyer = self._save()
        checked_on = datetime.date(today_in_poland().year - 1, 12, 1)
        Buyer.objects.filter(pk=buyer.pk).update(vies_checked_on=checked_on)

        valid = f'<span class="text-muted">Valid on 1 Dec {checked_on.year}</span>'
        self.assertContains(self.client.get(reverse("buyer_edit", kwargs={"pk": buyer.pk})), valid)
        self.assertContains(self.client.get(reverse("buyer_list")), valid)

    def test_vies_not_answering_never_stops_the_save(self) -> None:
        self.publisher.unreachable(VIES_API)

        with self.assertLogs("wad.vies", logging.WARNING):
            buyer = self._save()

        assert buyer.vies_result == ViesResult.NOT_ANSWERED
        page = self.client.get(reverse("buyer_edit", kwargs={"pk": buyer.pk}))
        self.assertContains(page, '<span class="chip chip-blocked">No answer on ')
        self.assertContains(page, "Save again later to retry.")

    def test_a_buyer_moved_out_of_the_eu_loses_its_answer(self) -> None:
        buyer = self._save()

        buyer = self._save(buyer, country="CH", tax_id="CHE-123.456.789")

        assert (buyer.vies_number, buyer.vies_result, buyer.vies_checked_on) == ("", "", None)
        self.assertNotContains(self.client.get(reverse("buyer_edit", kwargs={"pk": buyer.pk})), "VIES <span")

    def test_a_form_refused_asks_nothing(self) -> None:
        response = self.client.post(reverse("buyer_create"), {"name": "", "country": "DE", "tax_id": NUMBER})

        assert response.status_code == 200
        assert self.publisher.requests == []

    def test_the_contract_forms_new_buyer_is_checked(self) -> None:
        response = self.client.post(reverse("buyer_quick_add"), {"name": "Kernfeld", "country": "DE", "tax_id": NUMBER})

        assert response.status_code == 200
        assert Buyer.objects.get(user=self.user).vies_result == ViesResult.VALID

    def test_the_setup_wizards_client_is_checked(self) -> None:
        data = {
            "start_date": "2026-01-01",
            "end_date": "2026-12-31",
            "unit": "day",
            "max_working_days": "220",
            "rate": "700",
            "currency": "EUR",
            "name": "Jan Kowalski",
            "country": "PL",
            "nip": "5206611611",
            "address": "ul. Prosta 1\n00-001 Warszawa",
            "buyer-name": "Kernfeld",
            "buyer-country": "DE",
            "buyer-tax_id": NOT_VALID_NUMBER,
        }

        self.client.post(reverse("setup"), data)

        assert Contract.objects.filter(user=self.user).exists()
        assert Buyer.objects.get(user=self.user).vies_result == ViesResult.NOT_VALID
