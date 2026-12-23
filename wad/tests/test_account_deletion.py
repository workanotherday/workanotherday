"""Deleting an account: every row it owns goes, another account's stay, and nothing goes unasked.

Made by the stranger of test_isolation's two accounts, each holding one of every record, with
the rows an account gathers outside its records added: its data key, an API token, the invite
it signed up with, its address and a confirmation of it, its authenticator app and recovery
codes, and its sessions.
"""

from __future__ import annotations

import datetime
import functools
import re
import uuid
from typing import TYPE_CHECKING

from allauth.account.models import EmailAddress, EmailConfirmation
from allauth.idp.oidc.models import Client as Assistant
from allauth.mfa.models import Authenticator
from allauth.mfa.recovery_codes.internal.auth import RecoveryCodes
from allauth.mfa.totp.internal.auth import TOTP, generate_totp_secret
from django.apps import apps
from django.contrib.auth import SESSION_KEY
from django.contrib.auth.models import User
from django.contrib.sessions.models import Session
from django.db.models import Q
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from wad import keys, throttle
from wad.calendar_utils import now_in_poland
from wad.ksef.sending import SEND_LAPSES
from wad.models import (
    INVITE_LIFETIME,
    ApiToken,
    Contract,
    Filing,
    Invite,
    Invoice,
    Seller,
    UserKey,
    VatReturn,
    hash_token,
)
from wad.submission import CLAIM_LAPSES
from wad.tests.factories import confirm_who_is_there, log_in
from wad.tests.pages import refused
from wad.tests.test_isolation import IsolationTestCase

if TYPE_CHECKING:
    from django.db.models import Model

PASSWORD = "a long password nobody guesses"


def _paths_to_user(model: type[Model], passed: tuple[type[Model], ...] = ()) -> list[str]:
    """Every chain of foreign keys from a model to the user, as a query names it."""
    paths = []
    for field in model._meta.get_fields():
        if not (field.many_to_one or field.one_to_one) or not field.concrete:
            continue

        target = field.related_model
        if target is User:
            paths.append(field.name)
        elif target is not model and target not in passed:
            paths.extend(f"{field.name}__{rest}" for rest in _paths_to_user(target, (*passed, model)))  # ty: ignore[invalid-argument-type]

    return paths


@functools.cache
def reaching_the_user() -> dict[type[Model], list[str]]:
    """Every model a row of which can belong to a user, installed apps' included."""
    return {model: paths for model in apps.get_models() if (paths := _paths_to_user(model))}


def _rows(user_pk: int) -> dict[str, list]:
    """Every row belonging to the user with this id, by any chain of foreign keys, and the user."""
    found: dict[str, list] = {
        model.__name__: list(
            model.objects.filter(functools.reduce(Q.__or__, (Q(**{path: user_pk}) for path in paths)))
            .distinct()
            .order_by("pk")
            .values()
        )
        for model, paths in reaching_the_user().items()
    }
    found["User"] = list(User.objects.filter(pk=user_pk).values())
    found["Session"] = sorted(_sessions(user_pk))

    return found


def _sessions(user_pk: int) -> list[str]:
    return [
        session.session_key
        for session in Session.objects.all()
        if session.get_decoded().get(SESSION_KEY) == str(user_pk)
    ]


class DeletionTests(IsolationTestCase):
    def setUp(self) -> None:
        super().setUp()

        for account in (self.owner, self.stranger):
            self._complete(account.user)

        # A korekta of the korekta, so the invoices protect one another two deep.
        self.second_correction = Invoice.objects.get(pk=self.stranger.correction.pk)
        self.second_correction.id = uuid.uuid4()
        self.second_correction._state.adding = True
        self.second_correction.number = f"{self.stranger.correction.number}-2"
        self.second_correction.corrects = self.stranger.correction
        self.second_correction.save()

        # The owner logged in elsewhere, and the stranger in two browsers, this one holding the key.
        Client().force_login(self.owner.user)
        Client().force_login(self.stranger.user)
        log_in(self.client, self.stranger.user, keys.unlock(self.stranger.user, PASSWORD))
        confirm_who_is_there(self.client, self.stranger.user)

    def _complete(self, user: User) -> None:
        """Give an account the rows it gathers beyond its records, as signing up and using it does."""
        user.email = f"{user.username}@example.com"
        user.set_password(PASSWORD)
        user.save()

        address = EmailAddress.objects.create(user=user, email=user.email, primary=True, verified=True)
        EmailConfirmation.create(address)
        Invite.objects.create(
            email=user.email,
            token_hash=hash_token(f"invite-{user.username}"),
            expires_at=timezone.now() + INVITE_LIFETIME,
            used_at=timezone.now(),
            used_by=user,
        )
        keys.create(user, PASSWORD)
        ApiToken.objects.create(user=user, token_hash=hash_token(f"api-{user.username}"))
        TOTP.activate(user, generate_totp_secret())
        RecoveryCodes.activate(user)
        throttle.count_wrong_code(user)
        # allauth lets an account own an assistant's description, though none does here.
        Assistant.objects.create(id=f"owned-{user.username}", owner=user)

    def _delete(self, email: str | None = None):  # noqa: ANN202
        return self.client.post(
            reverse("account_delete"), {"email": self.stranger.user.email if email is None else email}
        )

    def test_every_model_holding_an_accounts_rows_is_looked_at(self) -> None:
        """What makes the two tests below mean something: the walk reaches every kind of row.

        Each account holds at least one row of every model that can belong to a user, the
        records behind `PROTECT` among them, so a row of any kind left behind would be found.
        """
        reaching = reaching_the_user()

        assert {
            Invoice,
            Contract,
            Seller,
            UserKey,
            ApiToken,
            Invite,
            EmailAddress,
            EmailConfirmation,
            Authenticator,
        } <= reaching.keys()
        for account in (self.owner, self.stranger):
            for kind, rows in _rows(account.user.pk).items():
                with self.subTest(user=account.user.username, kind=kind):
                    assert rows, kind

    def test_it_removes_every_row_of_the_account(self) -> None:
        user_pk = self.stranger.user.pk

        response = self._delete()

        assert response.status_code == 302, response.content
        for kind, rows in _rows(user_pk).items():
            assert rows == [], kind

    def test_it_leaves_another_accounts_rows_as_they_were(self) -> None:
        before = _rows(self.owner.user.pk)

        self._delete()

        assert _rows(self.owner.user.pk) == before

    def test_it_logs_out_and_clears_the_key_cookie(self) -> None:
        response = self._delete()

        assert response["Location"] == reverse("account_login")
        assert response.cookies[keys.COOKIE_NAME].value == ""
        assert response.cookies[keys.COOKIE_NAME]["max-age"] == 0
        assert self.client.get(reverse("settings")).status_code == 302

    def test_it_says_the_account_is_gone_on_the_login_page(self) -> None:
        """Logged out, the account's own pages are out of reach, so the login page says it."""
        page = self.client.get(self._delete()["Location"])

        assert page.status_code == 200
        self.assertContains(page, "Account deleted.")
        self.assertTemplateUsed(page, "account/login.html")

    def test_it_is_refused_without_the_address_typed_in(self) -> None:
        """Without it, with another, and for an account with no address, with nothing typed."""
        before = _rows(self.stranger.user.pk)

        for typed in ("", "   ", "owner@example.com"):
            with self.subTest(typed=typed):
                response = self._delete(typed)

                assert refused(response, to=reverse("settings")).startswith("Not deleted: ")

        User.objects.filter(pk=self.stranger.user.pk).update(email="")
        assert refused(self._delete(""), to=reverse("settings")).startswith("Not deleted: ")
        User.objects.filter(pk=self.stranger.user.pk).update(email=self.stranger.user.email)

        assert _rows(self.stranger.user.pk) == before
        assert self.client.get(reverse("settings")).status_code == 200

    def test_it_is_refused_while_a_document_is_in_flight(self) -> None:
        """An invoice with KSeF, or a file with the gateway, whose outcome is not yet known.

        Deleting it would leave a document with legal effect recorded nowhere. Said so, with
        nothing deleted, and the account goes once the outcome is in.
        """
        before = _rows(self.stranger.user.pk)

        documents = (
            (Invoice, self.stranger.invoice, f"invoice {self.stranger.invoice.number} is still being sent to KSeF"),
            (Filing, self.stranger.filing, f"the Ministry is still processing JPK_EWP for {self.stranger.filing.year}"),
            (
                VatReturn,
                self.stranger.vat_return,
                f"the Ministry is still processing JPK_V7M for {self.stranger.vat_return.period_name}",
            ),
        )
        for model, record, what in documents:
            with self.subTest(model=model.__name__):
                settled = model.objects.get(pk=record.pk).state
                model.objects.filter(pk=record.pk).update(state=model.State.SENDING)

                response = self._delete()

                assert refused(response, to=reverse("settings")) == (
                    f"Not deleted: {what}. Open it to check its status, then try again."
                )
                model.objects.filter(pk=record.pk).update(state=settled)
                assert _rows(self.stranger.user.pk) == before

        assert self._delete().status_code == 302

    def test_on_the_demo_a_document_whose_send_has_stopped_does_not_keep_the_account(self) -> None:
        """Nothing sent there has legal effect, and an invoice in KSeF's test environment can stay
        in flight for good once the Ministry clears it, as a JPK_EWP whose send stopped part way
        does with the fake gateway. One whose send may still be running keeps it, so that send
        writes nothing for an account that has gone."""
        lapses = ((Invoice, self.stranger.invoice, SEND_LAPSES), (Filing, self.stranger.filing, CLAIM_LAPSES))

        with self.settings(DEMO=True):
            for model, record, lapse in lapses:
                with self.subTest(model=model.__name__):
                    claimed = now_in_poland() - lapse
                    document = model.objects.filter(pk=record.pk)
                    document.update(state=model.State.SENDING, sent_at=claimed + datetime.timedelta(minutes=1))

                    running = self._delete()
                    document.update(sent_at=claimed - datetime.timedelta(minutes=1))

                    assert refused(running, to=reverse("settings")).startswith("Not deleted: ")
                    assert User.objects.filter(pk=self.stranger.user.pk).exists()

            stopped = self._delete()

        assert stopped.status_code == 302
        assert not User.objects.filter(pk=self.stranger.user.pk).exists()

    def test_the_address_is_compared_as_typed_by_a_person(self) -> None:
        """Around spaces and in any case, as the address is the same address."""
        response = self._delete(f"  {self.stranger.user.email.upper()} ")

        assert response.status_code == 302
        assert not User.objects.filter(pk=self.stranger.user.pk).exists()

    def test_an_address_equal_only_when_case_folded_is_another(self) -> None:
        """Case folding takes "strasse" for "straße", another domain, so typing it deletes nothing."""
        User.objects.filter(pk=self.stranger.user.pk).update(email="stranger@straße.example")

        response = self._delete("stranger@strasse.example")

        assert refused(response, to=reverse("settings")).startswith("Not deleted: ")
        assert User.objects.filter(pk=self.stranger.user.pk).exists()

    def test_the_page_asks_first_and_points_at_the_export(self) -> None:
        """Delete account opens a dialog stating the five years tax records are kept for, whose
        button can be pressed once the address is typed in; the export link is on the page."""
        body = self.client.get(reverse("settings")).content.decode()

        dialog = re.search(r'<dialog id="delete-dialog".*?</dialog>', body, re.DOTALL)
        assert 'data-opens="delete-dialog"' in body
        assert dialog is not None
        assert 'action="/settings/delete/"' in dialog.group()
        assert "You must keep your tax records for five years, so download the export first." in dialog.group()
        assert "export" in dialog.group()
        assert f'data-expected="{self.stranger.user.email}" data-enables="delete-dialog-confirm"' in dialog.group()
        assert re.search(r'<button type="submit" id="delete-dialog-confirm"[^>]*disabled>', dialog.group())
        assert f'href="{reverse("account_export")}"' in body


class SellerDialogTests(TestCase):
    def test_a_polish_sellers_dialog_says_to_download_the_export_first(self) -> None:
        user = User.objects.create_user(username="owner", email="owner@example.com")
        self.client.force_login(user)

        for country, says in (("PL", True), ("DE", False)):
            with self.subTest(country=country):
                seller = Seller.objects.create(user=user, name=f"Seller {country}", address="1 Street", country=country)
                page = self.client.get(reverse("seller_edit", kwargs={"pk": seller.pk})).content.decode()

                told = "You must keep your tax records for five years, so download the export in Settings first."
                assert (told in page) == says
