import datetime
from urllib.parse import quote

from django.conf import settings
from django.contrib.auth.models import User
from django.shortcuts import resolve_url
from django.test import TestCase
from django.urls import reverse

from wad.tests.factories import make_contract


class LoginRequiredMiddlewareTests(TestCase):
    """Where a visitor who is not logged in is sent, and so where logging in returns them to."""

    def setUp(self) -> None:
        self.contract = make_contract(
            User.objects.create_user(username="owner"),
            name="Acme 2026",
            seller_country="NL",
            buyer_country="CH",
            max_working_days=200,
            start_date=datetime.date(2026, 1, 1),
            end_date=datetime.date(2026, 12, 31),
        )
        self.page = reverse("calendar", kwargs={"pk": self.contract.pk})
        self.action = reverse("toggle_day", kwargs={"pk": self.contract.pk, "date": "2026-03-02"})
        self.login = resolve_url(settings.LOGIN_URL)

    def test_a_page_returns_to_itself(self) -> None:
        response = self.client.get(self.page)

        self.assertRedirects(response, f"{self.login}?next={self.page}", fetch_redirect_response=False)

    def test_an_htmx_action_returns_to_the_page_it_was_asked_from(self) -> None:
        """A day clicked on a calendar whose session ran out comes back to the calendar.

        The action itself takes only a POST, so returning to it would be a GET it refuses.
        """
        response = self.client.post(
            self.action, HTTP_HX_REQUEST="true", HTTP_HX_CURRENT_URL=f"http://testserver{self.page}?year=2026"
        )

        assert response.status_code == 204
        assert response["HX-Redirect"] == f"{self.login}?next={quote(f'{self.page}?year=2026', safe='/')}"

    def test_an_htmx_action_from_another_site_returns_nowhere_in_particular(self) -> None:
        response = self.client.post(
            self.action, HTTP_HX_REQUEST="true", HTTP_HX_CURRENT_URL="https://example.com/contracts/"
        )

        assert response["HX-Redirect"] == self.login

    def test_any_other_action_returns_nowhere_in_particular(self) -> None:
        response = self.client.post(self.action)

        self.assertRedirects(response, self.login, fetch_redirect_response=False)
