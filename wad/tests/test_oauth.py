"""An AI assistant connecting by logging in (wad/oauth.py), walked as ChatGPT and Claude walk it: from the
401 of /mcp to the documents it leads to, the consent page, the token and the call."""

from __future__ import annotations

import base64
import datetime
import hashlib
import html
import json
import re
from typing import TYPE_CHECKING, Any
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from allauth.account.models import EmailAddress
from allauth.idp.oidc.models import Client as Assistant
from allauth.idp.oidc.models import Token
from allauth.mfa.recovery_codes.internal.auth import RecoveryCodes
from allauth.mfa.totp.internal.auth import TOTP, generate_totp_secret
from django.conf import settings
from django.contrib.auth.models import User
from django.core import mail
from django.db import connection
from django.http import QueryDict
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from wad import oauth, throttle
from wad.calendar_utils import today_in_poland
from wad.mcp import protocol, tools
from wad.tests.factories import confirm_who_is_there

if TYPE_CHECKING:
    import httpx

    from wad.tests.http import Publisher

PASSWORD = "correct horse battery staple"

ORIGIN = "http://testserver"
MCP = f"{ORIGIN}/mcp"

# The documents as their makers serve them, read on 15 December 2026.
CHATGPT = {
    "client_id": "https://chatgpt.com/oauth/client.json",
    "client_uri": "https://chatgpt.com/",
    "redirect_uris": ["https://chatgpt.com/connector_platform_oauth_redirect"],
    "client_name": "ChatGPT",
    "logo_uri": "https://persistent.oaistatic.com/sonic/misc/openai-logo.png",
    "token_endpoint_auth_method": "private_key_jwt",
    "token_endpoint_auth_methods_supported": ["none", "private_key_jwt"],
    "grant_types": ["authorization_code", "refresh_token", "urn:ietf:params:oauth:grant-type:jwt-bearer"],
    "response_types": ["code"],
    "token_endpoint_auth_signing_alg": "RS256",
    "jwks_uri": "https://chatgpt.com/oauth/jwks.json",
}
CLAUDE_CODE = {
    "client_id": "https://claude.ai/oauth/claude-code-client-metadata",
    "client_name": "Claude Code",
    "client_uri": "https://claude.ai",
    "redirect_uris": ["http://localhost/callback", "http://127.0.0.1/callback"],
    "grant_types": ["authorization_code", "refresh_token"],
    "response_types": ["code"],
    "token_endpoint_auth_method": "none",
}

VERIFIER = "a-verifier-the-assistant-keeps-to-itself-until-the-token"
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).rstrip(b"=").decode()


class AssistantTestCase(TestCase):
    """An account, an assistant's maker serving its document, and the steps between them."""

    # Assigned by the autouse publisher fixture.
    publisher: Publisher

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="owner", email="owner@example.com", password=PASSWORD)
        EmailAddress.objects.create(user=self.user, email=self.user.email, primary=True, verified=True)
        self.client.force_login(self.user)
        confirm_who_is_there(self.client, self.user)
        # The assistant's own servers, which hold no cookie of the user's.
        self.assistant = Client()

        for document in (CHATGPT, CLAUDE_CODE):
            self.publisher.publish(str(document["client_id"]), json.dumps(document).encode())

    def asked(self, document: dict[str, Any] = CHATGPT, **changes: str) -> dict[str, str]:
        """What the assistant sends the user to the consent page with."""
        return {
            "response_type": "code",
            "client_id": document["client_id"],
            "redirect_uri": document["redirect_uris"][0],
            "scope": "read write",
            "state": "a-state",
            "code_challenge": CHALLENGE,
            "code_challenge_method": "S256",
            "resource": MCP,
        } | changes

    def page(self, document: dict[str, Any] = CHATGPT, **changes: str) -> Any:  # noqa: ANN401
        return self.client.get(reverse("idp:oidc:authorization"), self.asked(document, **changes))

    def press(self, page: Any, action: str = "grant", can_write: str = "") -> dict[str, str]:  # noqa: ANN401
        """Press a button of the consent page, and read what the assistant is told."""
        signed = re.search(r'name="request" value="([^"]+)"', page.content.decode())
        assert signed is not None, page.content
        response = self.client.post(
            reverse("idp:oidc:authorization"),
            {"request": signed.group(1), "action": action, "can_write": can_write},
        )

        return self.told(response)

    def told(self, response: Any) -> dict[str, str]:  # noqa: ANN401
        assert response.status_code == 302, response.content

        return {name: values[0] for name, values in parse_qs(urlsplit(response["Location"]).query).items()}

    def exchange(self, code: str, document: dict[str, Any] = CHATGPT, **changes: str) -> Any:  # noqa: ANN401
        return self.assistant.post(
            reverse("idp:oidc:token"),
            {
                "grant_type": "authorization_code",
                "code": code,
                "client_id": document["client_id"],
                "redirect_uri": document["redirect_uris"][0],
                "code_verifier": VERIFIER,
                "resource": MCP,
            }
            | changes,
        )

    def refresh(self, refresh_token: str) -> Any:  # noqa: ANN401
        return self.assistant.post(
            reverse("idp:oidc:token"),
            {
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "client_id": CHATGPT["client_id"],
                "resource": MCP,
            },
        )

    def connect(self, can_write: str = "") -> dict[str, Any]:
        """Connect ChatGPT, and return the tokens it is given."""
        response = self.exchange(self.press(self.page(), can_write=can_write)["code"])
        assert response.status_code == 200, response.content

        return response.json()

    def ask(self, token: str, method: str = protocol.LIST_TOOLS, params: dict | None = None) -> Any:  # noqa: ANN401
        return self.assistant.post(
            reverse("mcp"),
            {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
            content_type="application/json",
            headers={"Authorization": f"Bearer {token}"} if token else {},
        )


class DiscoveryTests(AssistantTestCase):
    def test_a_request_without_a_token_leads_to_the_consent_page(self) -> None:
        """The 401 names the first document, that one the server, and the server's own the endpoints,
        each under the address the one before gave."""
        challenge = self.ask("")["WWW-Authenticate"]
        found = re.search(r'resource_metadata="([^"]+)"', challenge)
        assert found is not None
        resource = self.assistant.get(found.group(1)).json()
        [issuer] = resource["authorization_servers"]
        server = self.assistant.get(f"{issuer}/.well-known/oauth-authorization-server").json()

        assert 'scope="read write"' in challenge
        assert resource["resource"] == MCP
        assert server["issuer"] == issuer == ORIGIN
        assert server["authorization_endpoint"] == ORIGIN + reverse("idp:oidc:authorization")
        assert server["token_endpoint"] == ORIGIN + reverse("idp:oidc:token")
        # What ChatGPT and Claude each require before they use their published document.
        assert server["client_id_metadata_document_supported"] is True
        assert server["token_endpoint_auth_methods_supported"] == ["none"]
        assert server["code_challenge_methods_supported"] == ["S256"]
        assert server["authorization_response_iss_parameter_supported"] is True

    def test_the_first_document_is_found_with_the_path_of_mcp_too(self) -> None:
        plain = self.assistant.get("/.well-known/oauth-protected-resource")
        pathed = self.assistant.get("/.well-known/oauth-protected-resource/mcp")

        assert plain.json() == pathed.json()
        assert pathed["Access-Control-Allow-Origin"] == "*"

    def test_a_token_that_does_not_work_is_answered_the_same(self) -> None:
        response = self.ask("rubbish")

        assert response.status_code == 401
        assert "resource_metadata=" in response["WWW-Authenticate"]

    def test_nothing_else_of_the_provider_is_served(self) -> None:
        for path in ("clients", "userinfo", "device", "device/code", "logout", "introspect", "api/token"):
            with self.subTest(path=path):
                assert self.client.get(f"/oauth/{path}").status_code == 404


class ConsentPageTests(AssistantTestCase):
    def test_it_names_the_assistant_the_account_and_the_way_back(self) -> None:
        page = self.page()

        self.assertContains(page, "Connect ChatGPT")
        self.assertContains(page, "owner@example.com")
        self.assertContains(page, "You will return to chatgpt.com.")
        self.assertContains(page, "Read and change")

    def test_an_assistant_on_the_computer_is_warned_about(self) -> None:
        """Claude Code listens on a port of its own choosing, which its document leaves out."""
        page = self.page(CLAUDE_CODE, redirect_uri="http://localhost:51823/callback")

        self.assertContains(page, "Connect only if you started this from Claude Code on this computer (localhost).")

    def test_an_assistant_asking_only_to_read_is_offered_no_more(self) -> None:
        """Nor given more by a form that says otherwise."""
        page = self.page(scope="read")

        self.assertNotContains(page, "Read and change")
        assert self.exchange(self.press(page, can_write="1")["code"]).json()["scope"] == "read"

    def test_the_way_back_is_not_stopped_by_the_browser(self) -> None:
        """A browser holds the redirect after a form to form-action, which would keep the user here."""
        directives = self.page()["Content-Security-Policy"].split("; ")

        assert not [each for each in directives if each.startswith("form-action")]
        assert "frame-ancestors 'none'" in directives
        assert len(directives) == len(settings.SECURE_CSP) - 1

    def test_a_visitor_logs_in_on_the_way(self) -> None:
        """And lands on the consent page, with all the assistant asked for still with it."""
        self.client.logout()
        to_login = self.page()
        assert to_login["Location"].startswith(f"{reverse('account_login')}?next=")
        following = parse_qs(urlsplit(to_login["Location"]).query)["next"][0]

        response = self.client.post(
            reverse("account_login"),
            {"login": self.user.email, "password": PASSWORD, "next": following},
            follow=True,
        )

        self.assertContains(response, "Connect ChatGPT")
        assert "code" in self.press(response)

    def test_a_session_not_confirmed_lately_gives_the_password_on_the_way(self) -> None:
        """For an assistant that only reads too, and lands on the page with all it was asked."""
        for scope in ("read", "read write"):
            with self.subTest(scope=scope):
                confirm_who_is_there(self.client, self.user, seconds_ago=301)
                asked = self.page(scope=scope)
                assert asked["Location"].startswith(f"{reverse('account_reauthenticate')}?next=")

                given = self.client.post(
                    reverse("account_reauthenticate"),
                    {"password": PASSWORD, "next": parse_qs(urlsplit(asked["Location"]).query)["next"][0]},
                    follow=True,
                )

                self.assertContains(given, "Connect ChatGPT")
                told = self.press(given)
                assert (told["state"], told["iss"]) == ("a-state", ORIGIN)
                assert self.exchange(told["code"]).status_code == 200

    def test_pressed_too_late_it_asks_and_comes_back_to_the_page(self) -> None:
        """With nothing given to the assistant, whose question is all still there."""
        page = self.page()
        fields = dict(re.findall(r'name="(request|asked)" value="([^"]+)"', page.content.decode()))
        confirm_who_is_there(self.client, self.user, seconds_ago=301)

        response = self.client.post(
            reverse("idp:oidc:authorization"),
            {"request": fields["request"], "asked": html.unescape(fields["asked"]), "action": "grant"},
            follow=True,
        )

        self.assertContains(response, "Confirm your password")
        assert not Token.objects.exists()
        following = parse_qs(urlsplit(response.redirect_chain[-1][0]).query)["next"][0]
        assert parse_qs(urlsplit(following).query) == {name: [value] for name, value in self.asked().items()}

    def test_what_is_posted_back_leads_nowhere_but_the_page(self) -> None:
        """From a visitor too, who was never asked anything."""
        page = reverse("idp:oidc:authorization")
        confirm_who_is_there(self.client, self.user, seconds_ago=301)
        for client in (Client(), self.client):
            for asked in (
                "//evil.example/",
                "@evil.example",
                "#//evil.example",
                "a=1\r\nSet-Cookie: b=2",
                "\\evil.example",
            ):
                with self.subTest(asked=asked):
                    response = client.post(page, {"request": "forged", "asked": asked, "action": "grant"})

                    back = urlsplit(response["Location"])
                    assert (response.status_code, back.scheme, back.netloc, back.path) == (302, "", "", page)
                    assert "\n" not in response["Location"]
                    assert "b" not in response.cookies

    def test_an_account_with_two_factor_authentication_gives_a_code_on_the_way(self) -> None:
        """Never the password, not even one just given."""
        TOTP.activate(self.user, generate_totp_secret())
        code = RecoveryCodes.activate(self.user).get_unused_codes()[0]
        confirm_who_is_there(self.client, self.user, seconds_ago=301)
        self.client.post(reverse("account_reauthenticate"), {"password": PASSWORD})

        asked = self.page()
        assert asked["Location"].startswith(f"{reverse('mfa_reauthenticate')}?next=")
        following = parse_qs(urlsplit(asked["Location"]).query)["next"][0]
        given = self.client.post(reverse("mfa_reauthenticate"), {"code": code, "next": following}, follow=True)

        self.assertContains(given, "Connect ChatGPT")
        assert "code" in self.press(given)

    def test_cancel_goes_back_without_a_code(self) -> None:
        assert self.press(self.page(), action="cancel") == {
            "error": "access_denied",
            "state": "a-state",
            "iss": ORIGIN,
        }
        assert not Token.objects.exists()

    def test_cancel_pressed_late_asks_for_nothing(self) -> None:
        page = self.page()
        confirm_who_is_there(self.client, self.user, seconds_ago=301)

        assert self.press(page, action="cancel")["error"] == "access_denied"

    def test_the_way_back_names_this_server(self) -> None:
        """Which the server's document promises of every answer, a refusal included."""
        assert self.press(self.page()).keys() == {"code", "state", "iss"}

        refused = self.told(self.page(scope="everything"))
        assert (refused["error"], refused["iss"]) == ("invalid_scope", ORIGIN)

    def test_the_form_is_protected_from_other_sites(self) -> None:
        enforcing = Client(enforce_csrf_checks=True)
        enforcing.force_login(self.user)
        confirm_who_is_there(enforcing, self.user)
        page = enforcing.get(reverse("idp:oidc:authorization"), self.asked())
        signed = re.search(r'name="request" value="([^"]+)"', page.content.decode())
        assert signed is not None

        response = enforcing.post(reverse("idp:oidc:authorization"), {"request": signed.group(1), "action": "grant"})

        assert response.status_code == 403
        assert not Token.objects.exists()

    def test_the_user_is_always_asked(self) -> None:
        """Whatever the assistant says about asking, and whether or not it is connected already."""
        self.connect()
        before = Token.objects.count()

        for prompt in ("none", "consent", "none consent"):
            with self.subTest(prompt=prompt):
                response = self.page(prompt=prompt)

                assert "code=" not in response.get("Location", ""), response["Location"]
                assert Token.objects.count() == before

    def test_a_visitor_is_never_given_a_code(self) -> None:
        """Asked for without a page, by the assistant or by whoever sent the visitor, too."""
        self.client.logout()

        for scope in ("read", "openid", "openid read"):
            with self.subTest(scope=scope):
                response = self.page(prompt="none", scope=scope)

                assert response["Location"].startswith(reverse("account_login"))
                assert not Token.objects.exists()


class RefusalTests(AssistantTestCase):
    def _refused(self, response: Any) -> None:  # noqa: ANN401
        self.assertContains(response, "Not connected", status_code=response.status_code)
        assert not Token.objects.exists()

    def test_an_assistant_not_known_here_is_refused(self) -> None:
        """And its document is not asked for: fetching any address given would let anyone have this
        server call it."""
        for address in (
            "https://evil.example/oauth/client.json",
            "https://chatgpt.com/oauth/someone-elses/client.json",
            "https://claude.ai/oauth/mcp-oauth-client-metadata/confidential_client",
            "ChatGPT",
        ):
            with self.subTest(address=address):
                self._refused(self.page(client_id=address))

        assert not self.publisher.requests
        assert not Assistant.objects.exists()

    def test_an_assistant_whose_document_cannot_be_read_is_refused(self) -> None:
        self.publisher.unreachable("chatgpt.com")

        with self.assertLogs("allauth.idp.oidc.internal.cimd", "WARNING"):
            self._refused(self.page())

    def test_the_user_is_sent_nowhere_the_document_does_not_name(self) -> None:
        """To the letter: what is added to an address it names can change what the page there does."""
        [published] = CHATGPT["redirect_uris"]
        for address in (
            "",
            "https://evil.example/callback",
            f"{published}?next=https://evil.example",
            f"{published}#there",
            f"{published};there",
            published.replace("https://", "https://someone@"),
            published.replace("https://", "http://"),
            published.replace("chatgpt.com", "chatgpt.com:8443"),
        ):
            with self.subTest(address=address):
                self._refused(self.page(redirect_uri=address))

        local = "http://localhost:51823/callback"
        for address in (f"{local}?a=b", local.replace("localhost", "evil.example"), local.replace("51823", "99999")):
            with self.subTest(address=address):
                self._refused(self.page(CLAUDE_CODE, redirect_uri=address))

    def test_a_token_for_anything_but_mcp_is_refused(self) -> None:
        self._refused(self.page(resource="https://elsewhere.example/mcp"))

    def test_the_proof_of_who_asked_is_required(self) -> None:
        asked = self.asked()
        del asked["code_challenge"], asked["code_challenge_method"]

        told = self.told(self.client.get(reverse("idp:oidc:authorization"), asked))

        assert told["error"] == "invalid_request"
        assert told["iss"] == ORIGIN


class MalformedTests(AssistantTestCase):
    """What anyone can send to the three addresses without logging in. Each is refused rather than
    failing, which would be an error report for every one a crawler sends."""

    def test_the_consent_page_refuses_it(self) -> None:
        for changes in (
            {"client_id": "https://["},
            {"client_id": ""},
            {"resource": "http://["},
            {"resource": ""},
        ):
            with self.subTest(changes=changes):
                assert self.page(CHATGPT, **changes).status_code == 400

        address = reverse("idp:oidc:authorization")
        asked = f"client_id={CHATGPT['client_id']}"
        assert self.client.head(address, {"client_id": "https://["}).status_code == 405
        for query in ("", "x=%zz", f"{asked}&x=%zz", "x=%00", "x=%FF"):
            with self.subTest(query=query):
                assert self.client.get(f"{address}?{query}").status_code == 400

    def test_the_token_endpoints_refuse_it(self) -> None:
        known = CHATGPT["client_id"]
        for name in ("token", "revoke"):
            address = reverse(f"idp:oidc:{name}")
            for data, error in (
                ({}, "invalid_client"),
                ({"client_id": "https://["}, "invalid_client"),
                ({"client_id": known, "resource": "http://["}, "invalid_target"),
            ):
                with self.subTest(name=name, data=data):
                    response = self.assistant.post(address, data, headers={"Authorization": "Basic x"})

                    assert response.status_code == 400
                    assert response.json() == {"error": error}

            with self.subTest(name=name, query=True):
                response = self.assistant.post(f"{address}?x=%zz", {"client_id": known})

                assert response.json() == {"error": "invalid_request"}
            assert self.assistant.get(address).status_code == 405


class TokenTests(AssistantTestCase):
    def test_a_connected_assistant_reads_the_accounts_records(self) -> None:
        given = self.connect()

        response = self.ask(given["access_token"], protocol.CALL_TOOL, {"name": "list_contracts", "arguments": {}})

        assert given["token_type"] == "Bearer"
        assert given["expires_in"] == 3600
        assert response.json()["result"]["isError"] is False

    def test_read_is_listed_only_the_tools_that_read(self) -> None:
        """And told how to be given the rest, in words that hold for a connection."""
        token = self.connect()["access_token"]

        listed = {tool["name"] for tool in self.ask(token).json()["result"]["tools"]}
        refused = self.ask(token, protocol.CALL_TOOL, {"name": "book_time_off", "arguments": {}}).json()["result"]

        assert listed == {tool.name for tool in tools.catalogue() if not (tool.writes or tool.staff)}
        assert refused["isError"] is True
        assert refused["content"][0]["text"] == protocol.READ_ONLY_CONNECTION

    def test_read_and_change_is_listed_every_tool_but_those_of_staff(self) -> None:
        given = self.connect(can_write="1")

        assert given["scope"] == "read write"
        listed = {tool["name"] for tool in self.ask(given["access_token"]).json()["result"]["tools"]}
        assert listed == {tool.name for tool in tools.catalogue() if not tool.staff}

    def test_a_code_works_once_and_with_the_proof_alone(self) -> None:
        code = self.press(self.page())["code"]

        assert self.exchange(code, code_verifier="b" * 50).json() == {"error": "invalid_grant"}
        assert self.exchange(code).status_code == 200
        assert self.exchange(code).status_code == 400

    def test_a_token_is_not_changed_for_one_to_something_else(self) -> None:
        code = self.press(self.page())["code"]

        response = self.exchange(code, resource="https://elsewhere.example/mcp")

        assert response.status_code == 400
        assert response.json() == {"error": "invalid_target"}

    def test_a_token_given_out_for_another_address_is_refused(self) -> None:
        given = self.connect()
        for token in Token.objects.all():
            token.set_resources(["https://elsewhere.example/mcp"])
            token.save()

        assert self.ask(given["access_token"]).status_code == 401

    def test_a_token_is_for_mcp_where_the_assistant_does_not_say(self) -> None:
        """And one that says nothing of what it is for is refused."""
        asked = self.asked()
        del asked["resource"]
        page = self.client.get(reverse("idp:oidc:authorization"), asked)
        given = self.exchange(self.press(page)["code"]).json()

        assert self.ask(given["access_token"]).status_code == 200
        for token in Token.objects.all():
            assert token.get_resources() == [MCP]
            token.set_resources([])
            token.save()
        assert self.ask(given["access_token"]).status_code == 401

    def test_a_refresh_token_used_again_ends_the_connection(self) -> None:
        """Whoever asked first, the assistant or somebody who copied its token: the replacement stops
        working too, and another connection is left alone."""
        other = self.connect()
        given = self.connect()
        renewed = self.refresh(given["refresh_token"]).json()
        Token.objects.filter(type=oauth.SPENT).update(created_at=timezone.now() - oauth.REUSE_GRACE)

        assert self.refresh(given["refresh_token"]).json()["error"] == "invalid_grant"

        assert self.ask(renewed["access_token"]).status_code == 401
        assert self.refresh(renewed["refresh_token"]).json()["error"] == "invalid_grant"
        assert self.ask(other["access_token"]).status_code == 200

    def test_a_token_spent_long_ago_still_ends_the_connection(self) -> None:
        """The spent ones are kept for as long as the connection goes on, past the 90 days one unused
        would be."""
        given = self.connect()
        renewed = self.refresh(given["refresh_token"]).json()
        long_ago = timezone.now() - datetime.timedelta(days=89)
        Token.objects.filter(type=oauth.SPENT).update(created_at=long_ago, expires_at=timezone.now())

        renewed = self.refresh(renewed["refresh_token"]).json()
        oauth.delete_expired()
        self.refresh(given["refresh_token"])

        assert self.ask(renewed["access_token"]).status_code == 401
        assert not Token.objects.filter(type=oauth.SPENT).exists()

    def test_a_refresh_token_sent_along_with_a_code_is_not_spent(self) -> None:
        given = self.connect()
        code = self.press(self.page())["code"]

        assert self.exchange(code, refresh_token=given["refresh_token"]).status_code == 200

        assert self.refresh(given["refresh_token"]).status_code == 200

    def test_the_assistants_document_is_read_before_the_database_is_locked(self) -> None:
        """Once, even where it cannot be read: the one kept is used then."""
        given = self.connect()
        Assistant.objects.update(data={"client_metadata": CHATGPT, "updated_at": 0})
        self.publisher.unreachable("chatgpt.com")
        self.publisher.requests.clear()
        # The test itself runs in transactions, which are the ones open when the request begins.
        outside = len(connection.savepoint_ids)
        opened = []
        handle = self.publisher.handle

        def watched(request: httpx.Request) -> httpx.Response:
            opened.append(len(connection.savepoint_ids))
            return handle(request)

        with (
            patch.object(self.publisher, "handle", watched),
            self.assertLogs("allauth.idp.oidc.internal.cimd", "WARNING"),
        ):
            assert self.refresh(given["refresh_token"]).status_code == 200

        assert opened == [outside]

    def test_mcp_named_twice_is_named(self) -> None:
        asked = QueryDict(mutable=True)
        asked.update(self.asked())
        asked.setlist("resource", [MCP, MCP])
        page = self.client.get(f"{reverse('idp:oidc:authorization')}?{asked.urlencode()}")
        given = self.exchange(self.press(page)["code"]).json()

        assert self.ask(given["access_token"]).status_code == 200

    def test_a_refresh_token_sent_twice_at_once_leaves_the_connection(self) -> None:
        """As two of an assistant's processes do: the second is refused, and the first goes on."""
        given = self.connect()
        renewed = self.refresh(given["refresh_token"]).json()

        assert self.refresh(given["refresh_token"]).json()["error"] == "invalid_grant"

        assert self.ask(renewed["access_token"]).status_code == 200
        assert self.refresh(renewed["refresh_token"]).status_code == 200

    def test_an_expired_token_is_replaced_with_the_same_access(self) -> None:
        given = self.connect(can_write="1")
        Token.objects.filter(type=Token.Type.ACCESS_TOKEN).update(expires_at=timezone.now())
        assert self.ask(given["access_token"]).status_code == 401

        renewed = self.refresh(given["refresh_token"]).json()

        assert renewed["scope"] == "read write"
        assert self.ask(renewed["access_token"]).status_code == 200
        # Replaced, so a copy of the one before opens nothing.
        assert self.refresh(given["refresh_token"]).json()["error"] == "invalid_grant"

    def test_a_refresh_token_is_no_way_in(self) -> None:
        assert self.ask(self.connect()["refresh_token"]).status_code == 401

    def test_tokens_are_kept_as_hashes(self) -> None:
        given = self.connect()

        stored = json.dumps(list(Token.objects.values("hash", "data")))

        assert given["access_token"] not in stored
        assert given["refresh_token"] not in stored

    def test_a_closed_account_and_a_changed_password_end_it(self) -> None:
        for change in ("closed", "password"):
            with self.subTest(change=change):
                given = self.connect()
                if change == "closed":
                    User.objects.filter(pk=self.user.pk).update(is_active=False)
                else:
                    self.user.set_password("another correct horse")
                    self.user.save()

                assert self.ask(given["access_token"]).status_code == 401
                assert self.refresh(given["refresh_token"]).status_code == 400

                User.objects.filter(pk=self.user.pk).update(is_active=True)
                self.user.refresh_from_db()
                self.client.force_login(self.user)
                confirm_who_is_there(self.client, self.user)

    def test_a_password_set_from_the_emailed_link_ends_it(self) -> None:
        """The tokens, and a code not exchanged yet."""
        given = self.connect()
        code = self.press(self.page())["code"]
        visitor = Client()
        visitor.post(reverse("account_reset_password"), {"email": self.user.email})
        link = re.search(r"/accounts/password/reset/key/\S+", str(mail.outbox[-1].body))
        assert link is not None

        visitor.post(visitor.get(link.group())["Location"], {"password1": "another correct horse"})

        assert User.objects.get(pk=self.user.pk).check_password("another correct horse")
        assert self.ask(given["access_token"]).status_code == 401
        assert self.refresh(given["refresh_token"]).json()["error"] == "invalid_grant"
        assert self.exchange(code).json()["error"] == "invalid_grant"
        assert oauth.connections(User.objects.get(pk=self.user.pk)) == []

    def test_the_assistant_can_end_it(self) -> None:
        given = self.connect()

        response = self.assistant.post(
            reverse("idp:oidc:revoke"), {"token": given["refresh_token"], "client_id": CHATGPT["client_id"]}
        )

        assert response.status_code == 200
        assert self.ask(given["access_token"]).status_code == 401
        assert oauth.connections(self.user) == []


class LimitTests(AssistantTestCase):
    def test_two_accounts_calling_from_one_address_are_counted_apart(self) -> None:
        """As those whose assistants call from its maker's servers are."""
        first = self.connect()["access_token"]
        other = User.objects.create_user(username="other", email="other@example.com")
        self.client.force_login(other)
        confirm_who_is_there(self.client, other)
        second = self.connect()["access_token"]

        with patch.object(throttle, "TOOL_CALLS", 1):
            assert self.ask(first).status_code == 200
            assert self.ask(second).status_code == 200
            assert self.ask(first).status_code == 429


class SettingsTests(AssistantTestCase):
    def _disconnect(self, grant: str) -> Any:  # noqa: ANN401
        return self.client.post(reverse("assistant_disconnect", kwargs={"grant": grant}))

    def test_none_is_connected_at_first(self) -> None:
        self.assertContains(self.client.get(reverse("settings")), "None connected.")

    def test_a_connected_assistant_is_listed_with_its_access(self) -> None:
        self.connect(can_write="1")

        [found] = oauth.connections(self.user)
        page = self.client.get(reverse("settings"))

        assert (found.name, found.can_write, found.last_active) == ("ChatGPT", True, today_in_poland())
        self.assertContains(page, "Disconnect ChatGPT?")
        self.assertNotContains(page, "None connected.")

    def test_it_stays_one_connection_as_its_tokens_are_replaced(self) -> None:
        """Under the same grant, so Disconnect on a page opened before still finds it."""
        given = self.connect()
        [before] = oauth.connections(self.user)
        renewed = self.refresh(given["refresh_token"]).json()

        [after] = oauth.connections(self.user)
        response = self._disconnect(before.grant)

        assert after.grant == before.grant
        self.assertRedirects(response, reverse("settings"))
        assert self.ask(renewed["access_token"]).status_code == 401
        assert self.refresh(renewed["refresh_token"]).status_code == 400
        assert not Token.objects.exists()

    def test_disconnecting_one_leaves_another(self) -> None:
        self.connect()
        [first] = oauth.connections(self.user)
        second = self.connect()

        self._disconnect(first.grant)

        assert self.ask(second["access_token"]).status_code == 200
        assert len(oauth.connections(self.user)) == 1

    def test_one_that_is_gone_is_not_found(self) -> None:
        assert self._disconnect("0" * 32).status_code == 404

    def test_a_connection_that_no_longer_works_is_not_listed(self) -> None:
        self.connect()
        Token.objects.filter(type=Token.Type.REFRESH_TOKEN).update(expires_at=timezone.now())

        assert oauth.connections(self.user) == []

    def test_one_is_kept_for_ninety_days_unused(self) -> None:
        self.connect()

        expires = Token.objects.get(type=Token.Type.REFRESH_TOKEN).expires_at

        assert expires is not None
        assert (expires - timezone.now()).days in {89, 90}

    def test_expired_tokens_are_deleted(self) -> None:
        given = self.connect()
        self.refresh(given["refresh_token"])
        oldest = Token.objects.filter(type=Token.Type.ACCESS_TOKEN).order_by("pk").first()
        assert oldest is not None
        Token.objects.filter(pk=oldest.pk).update(expires_at=timezone.now() - datetime.timedelta(minutes=1))

        oauth.delete_expired()

        assert not Token.objects.filter(pk=oldest.pk).exists()
        assert len(oauth.connections(self.user)) == 1
