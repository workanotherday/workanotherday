"""The Model Context Protocol endpoint: what it refuses, and what it answers.

The transport is hand-written, so the tests that matter most are the ones holding it to the
binding: which status a refusal carries, which error code goes with it, and that a request
missing the headers the revision mirrors its body into is turned away rather than acted on.

Both eras are exercised. A client speaking the handshake-based revisions has to get a
handshake, and one speaking the per-request revision has to get its headers checked, and the
same tool call has to come back the same way through either.
"""

from __future__ import annotations

import datetime
import decimal
import json
import uuid
from typing import Any, ClassVar
from unittest.mock import patch

from django.contrib.auth.models import User
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from wad import feedback, invoicing, nbp, obligations, tax_payments, throttle
from wad.calendar_utils import today_in_poland
from wad.drafting import MAX_LINES
from wad.mcp import protocol, tools
from wad.models import (
    RYCZALT_RATE,
    ApiToken,
    Buyer,
    Contract,
    ContributionDeclaration,
    ContributionPayment,
    HealthContributionYear,
    Holiday,
    Invoice,
    InvoiceLine,
    LoggedHours,
    PaymentReminder,
    Purchase,
    RegisterEntry,
    Seller,
    SocialContributionYear,
    TaxPayment,
    TaxReturn,
    TimeOff,
    TimeUnit,
    VatReturn,
    hash_token,
)
from wad.tests.clock import today_is
from wad.tests.factories import make_contract, store_invoice
from wad.tests.pages import refused
from wad.tests.taxpayer import TODAY, YEAR, TaxpayerTestCase, last_day, month
from wad.tests.test_obligations import FUNDS, INSURANCES, LOWER, LOWER_AMOUNT, MIDDLE, UPPER, PageTestCase

D = decimal.Decimal

ENDPOINT = "/mcp"
TOKEN = "mcptesttoken12345678"
LEGACY = "2025-11-25"

CLIENT_INFO = {"name": "test-client", "version": "1.0.0"}


def _explodes(user: User, arguments: dict) -> dict:
    """A tool that fails in a way nothing accounted for, carrying a row in its message."""
    del user, arguments
    message = "row 42: Beispiel GmbH"
    raise RuntimeError(message)


# Substituted for the real lookup, because the catalogue holds the function itself and
# patching the module attribute would leave the registered tool untouched.
EXPLODING = tools.Tool(
    name="list_contracts",
    title="Explodes",
    group=tools.Group.CONTRACTS,
    summary="Explodes",
    description="Explodes",
    schema={"type": "object", "properties": {}, "required": [], "additionalProperties": False},
    answer=_explodes,
)


def modern(method: str, params: dict | None = None, *, identifier: object = 1) -> tuple[dict, dict]:
    """A request in the revision that carries its metadata per request, and its headers."""
    body = {
        "jsonrpc": "2.0",
        "id": identifier,
        "method": method,
        "params": {
            **(params or {}),
            "_meta": {
                protocol.META_VERSION: protocol.MODERN,
                protocol.META_CLIENT: CLIENT_INFO,
                "io.modelcontextprotocol/clientCapabilities": {},
            },
        },
    }

    headers = {"MCP-Protocol-Version": protocol.MODERN, "Mcp-Method": method}
    if method == protocol.CALL_TOOL:
        headers["Mcp-Name"] = str((params or {}).get("name", ""))

    return body, headers


def legacy(method: str, params: dict | None = None, *, identifier: object = 1) -> tuple[dict, dict]:
    """A request in a revision that opens with a handshake and sends no `_meta`."""
    body: dict[str, Any] = {"jsonrpc": "2.0", "id": identifier, "method": method}
    if params is not None:
        body["params"] = params

    return body, {"MCP-Protocol-Version": LEGACY}


class CallerMixin:
    """An account reached the way a client reaches it: by bearer token, with no session."""

    user: User
    client: Any

    def authorise(self, *, can_write: bool = False) -> None:
        ApiToken.objects.create(user=self.user, token_hash=hash_token(TOKEN), can_write=can_write)
        self.client.logout()

    def send(self, body: dict, headers: dict, *, token: str | None = TOKEN) -> Any:  # noqa: ANN401
        """POST one message to the endpoint."""
        sent = dict(headers)
        if token is not None:
            sent["Authorization"] = f"Bearer {token}"

        return self.client.post(
            ENDPOINT,
            data=json.dumps(body),
            content_type="application/json",
            headers=sent,
        )

    def ask(self, body: dict, headers: dict) -> dict:
        """Send a request that is expected to be answered, and return the JSON-RPC body."""
        response = self.send(body, headers)

        assert response.status_code == 200, response.content

        return json.loads(response.content)

    def call(self, name: str, arguments: dict | None = None) -> dict:
        """Call one tool and return its result, whether it succeeded or not."""
        return self.ask(*modern(protocol.CALL_TOOL, {"name": name, "arguments": arguments or {}}))["result"]

    def found(self, name: str, arguments: dict | None = None) -> dict:
        """Call one tool and return what it found, insisting that it did not fail."""
        result = self.call(name, arguments)

        assert result["isError"] is False, result["content"]

        return result["structuredContent"]


class AuthorisationTests(CallerMixin, TaxpayerTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.authorise()

    def test_a_request_without_a_token_is_challenged(self) -> None:
        body, headers = modern(protocol.DISCOVER)

        response = self.send(body, headers, token=None)

        assert response.status_code == 401
        assert response["WWW-Authenticate"].startswith("Bearer")

    def test_a_wrong_token_is_refused(self) -> None:
        body, headers = modern(protocol.DISCOVER)

        assert self.send(body, headers, token="nottherightone").status_code == 401

    def test_a_deactivated_account_is_refused(self) -> None:
        User.objects.filter(pk=self.user.pk).update(is_active=False)
        body, headers = modern(protocol.DISCOVER)

        assert self.send(body, headers).status_code == 401

    def test_a_session_does_not_authorise_the_endpoint(self) -> None:
        """The bearer token is the whole of the authentication, which is what makes the CSRF
        exemption safe: a cookie a browser would send anyway carries no authority here."""
        self.client.force_login(self.user)
        body, headers = modern(protocol.DISCOVER)

        assert self.send(body, headers, token=None).status_code == 401

    def test_the_endpoint_is_reached_without_a_csrf_token(self) -> None:
        enforcing = self.client_class(enforce_csrf_checks=True)
        body, headers = modern(protocol.DISCOVER)

        response = enforcing.post(
            ENDPOINT,
            data=json.dumps(body),
            content_type="application/json",
            headers={**headers, "Authorization": f"Bearer {TOKEN}"},
        )

        assert response.status_code == 200

    def test_each_of_the_accounts_tokens_authorises_it(self) -> None:
        ApiToken.objects.create(user=self.user, name="Second", token_hash=hash_token("anothertoken"))
        body, headers = modern(protocol.DISCOVER)

        assert self.send(body, headers).status_code == 200
        assert self.send(body, headers, token="anothertoken").status_code == 200

    def test_a_token_is_marked_used_on_the_day(self) -> None:
        """The other tokens of the account are left as they were."""
        ApiToken.objects.create(user=self.user, name="Unused", token_hash=hash_token("anothertoken"))

        self.send(*modern(protocol.DISCOVER))

        assert ApiToken.objects.get(token_hash=hash_token(TOKEN)).last_used_on == today_in_poland()
        assert ApiToken.objects.get(name="Unused").last_used_on is None

    def test_the_day_is_written_once_a_day(self) -> None:
        """The first request of a day writes it, and the rest of that day's write nothing."""
        ApiToken.objects.update(last_used_on=today_in_poland() - datetime.timedelta(days=1))

        with CaptureQueriesContext(connection) as first:
            self.send(*modern(protocol.DISCOVER))
        with CaptureQueriesContext(connection) as second:
            self.send(*modern(protocol.DISCOVER))

        assert ApiToken.objects.get().last_used_on == today_in_poland()
        assert [query for query in first.captured_queries if query["sql"].startswith('UPDATE "wad_apitoken"')]
        assert not [query for query in second.captured_queries if query["sql"].startswith('UPDATE "wad_apitoken"')]


class TransportTests(CallerMixin, TaxpayerTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.authorise()

    def test_get_is_not_allowed(self) -> None:
        """The revision has no GET stream, so there is nothing for one to open."""
        assert self.client.get(ENDPOINT, headers={"Authorization": f"Bearer {TOKEN}"}).status_code == 405

    def test_delete_is_not_allowed(self) -> None:
        """No session is minted, so there is none to terminate."""
        assert self.client.delete(ENDPOINT, headers={"Authorization": f"Bearer {TOKEN}"}).status_code == 405

    def test_a_body_that_is_not_json_is_a_parse_error(self) -> None:
        response = self.client.post(
            ENDPOINT,
            data="{not json",
            content_type="application/json",
            headers={"Authorization": f"Bearer {TOKEN}", "MCP-Protocol-Version": protocol.MODERN},
        )

        assert response.status_code == 400
        assert json.loads(response.content)["error"]["code"] == -32700

    def test_a_message_that_is_not_jsonrpc_is_refused(self) -> None:
        response = self.send({"id": 1, "method": protocol.DISCOVER}, {})

        assert response.status_code == 400
        assert json.loads(response.content)["error"]["code"] == protocol.INVALID_REQUEST

    def test_a_notification_is_accepted_with_no_body(self) -> None:
        response = self.send({"jsonrpc": "2.0", "method": "notifications/initialized"}, {})

        assert response.status_code == 202
        assert response.content == b""

    def test_an_unknown_method_is_a_not_found(self) -> None:
        """404 with a JSON-RPC body, which is what tells it apart from a host without the
        endpoint at all."""
        response = self.send(*modern("resources/list"))

        assert response.status_code == 404
        assert json.loads(response.content)["error"]["code"] == protocol.METHOD_NOT_FOUND

    def test_an_unsupported_version_names_the_ones_that_are(self) -> None:
        body, headers = modern(protocol.DISCOVER)
        body["params"]["_meta"][protocol.META_VERSION] = "1900-01-01"
        headers["MCP-Protocol-Version"] = "1900-01-01"

        response = self.send(body, headers)

        assert response.status_code == 400
        error = json.loads(response.content)["error"]
        assert error["code"] == protocol.UNSUPPORTED_VERSION
        assert error["data"]["supported"] == list(protocol.SUPPORTED)
        assert error["data"]["requested"] == "1900-01-01"

    def test_a_missing_method_header_is_a_mismatch(self) -> None:
        body, headers = modern(protocol.LIST_TOOLS)
        del headers["Mcp-Method"]

        response = self.send(body, headers)

        assert response.status_code == 400
        assert json.loads(response.content)["error"]["code"] == protocol.HEADER_MISMATCH

    def test_a_method_header_disagreeing_with_the_body_is_a_mismatch(self) -> None:
        """The gap this closes is a proxy routing on the header while this acts on the body."""
        body, headers = modern(protocol.LIST_TOOLS)
        headers["Mcp-Method"] = protocol.DISCOVER

        response = self.send(body, headers)

        assert response.status_code == 400
        assert json.loads(response.content)["error"]["code"] == protocol.HEADER_MISMATCH

    def test_a_name_header_disagreeing_with_the_body_is_a_mismatch(self) -> None:
        body, headers = modern(protocol.CALL_TOOL, {"name": "list_contracts", "arguments": {}})
        headers["Mcp-Name"] = "list_sellers"

        response = self.send(body, headers)

        assert response.status_code == 400
        assert json.loads(response.content)["error"]["code"] == protocol.HEADER_MISMATCH

    def test_a_name_header_sent_base64_is_read_as_what_it_wraps(self) -> None:
        body, headers = modern(protocol.CALL_TOOL, {"name": "list_contracts", "arguments": {}})
        headers["Mcp-Name"] = "=?base64?bGlzdF9jb250cmFjdHM=?="

        assert self.send(body, headers).status_code == 200

    def test_a_version_header_disagreeing_with_the_body_is_a_mismatch(self) -> None:
        """The version is mirrored like the rest, so it is checked like the rest."""
        body, headers = modern(protocol.LIST_TOOLS)
        headers["MCP-Protocol-Version"] = "2025-11-25"

        response = self.send(body, headers)

        assert response.status_code == 400
        assert json.loads(response.content)["error"]["code"] == protocol.HEADER_MISMATCH

    def test_the_headers_are_not_asked_of_a_handshake_revision(self) -> None:
        """Those revisions mirror nothing into headers, so their absence is not a fault."""
        response = self.send(*legacy(protocol.LIST_TOOLS))

        assert response.status_code == 200

    def test_a_handshake_version_declared_in_meta_is_not_held_to_modern_headers(self) -> None:
        """Declaring a version in `_meta` does not make a client speak the revision that
        defines header mirroring; it would then be refused for omitting headers its own
        revision never defined."""
        body, headers = legacy(protocol.LIST_TOOLS)
        body["params"] = {"_meta": {protocol.META_VERSION: LEGACY}}

        response = self.send(body, headers)

        assert response.status_code == 200
        result = json.loads(response.content)["result"]
        assert "resultType" not in result
        assert "_meta" not in result
        assert "ttlMs" not in result
        assert "cacheScope" not in result

    def test_an_unknown_method_is_an_ordinary_error_for_a_handshake_revision(self) -> None:
        """404 is what 2026-07-28 requires; to a client speaking an older revision it is how
        a missing endpoint reads, so that one is told in the body of a 200."""
        response = self.send(*legacy("resources/list"))

        assert response.status_code == 200
        assert json.loads(response.content)["error"]["code"] == protocol.METHOD_NOT_FOUND

    @override_settings(DEBUG=False, CSRF_TRUSTED_ORIGINS=["https://wad.example.com"])
    def test_a_request_from_an_unexpected_origin_is_refused(self) -> None:
        """A browser is the only thing that sets Origin, and none should be reaching this."""
        body, headers = modern(protocol.DISCOVER)
        headers["Origin"] = "https://evil.example"

        assert self.send(body, headers).status_code == 403

    @override_settings(DEBUG=False, CSRF_TRUSTED_ORIGINS=["https://testserver"])
    def test_a_request_from_a_trusted_origin_is_answered(self) -> None:
        body, headers = modern(protocol.DISCOVER)
        headers["Origin"] = "https://testserver"

        assert self.send(body, headers).status_code == 200

    def test_a_flood_of_calls_is_cut_off(self) -> None:
        """The limit itself is patched down: what is under test is that the endpoint honours
        it, not that a loop can count to six hundred."""
        body, headers = modern(protocol.LIST_TOOLS)

        with patch.object(throttle, "TOOL_CALLS", 2):
            assert self.send(body, headers).status_code == 200
            assert self.send(body, headers).status_code == 200

            assert self.send(body, headers).status_code == 429

    def test_an_unauthenticated_flood_is_cut_off_too(self) -> None:
        """Posting rubbish tokens is the cheapest way to make the deployment work, so an address that
        has sent too many is refused without looking another up."""
        body, headers = modern(protocol.LIST_TOOLS)

        with patch.object(throttle, "REFUSED_CALLS", 2):
            assert self.send(body, headers, token="rubbish").status_code == 401
            assert self.send(body, headers, token="rubbish").status_code == 401

            with self.assertNumQueries(0):
                assert self.send(body, headers, token="rubbish").status_code == 429

    def test_a_refused_address_starts_again_the_next_hour(self) -> None:
        """However steadily it goes on, as the address of an assistant's maker does."""
        body, headers = modern(protocol.LIST_TOOLS)

        with patch.object(throttle, "REFUSED_CALLS", 1), patch("wad.throttle.time.time") as now:
            now.return_value = 7199
            assert self.send(body, headers, token="rubbish").status_code == 401
            assert self.send(body, headers).status_code == 429

            now.return_value = 7200
            assert self.send(body, headers).status_code == 200


class VersionTests(CallerMixin, TaxpayerTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.authorise()

    def test_discovery_states_what_is_spoken_and_what_is_offered(self) -> None:
        result = self.ask(*modern(protocol.DISCOVER))["result"]

        assert result["resultType"] == "complete"
        assert result["supportedVersions"] == list(protocol.SUPPORTED)
        assert result["capabilities"] == {"tools": {}}
        assert result["instructions"]
        assert result["_meta"][protocol.META_SERVER]["name"] == protocol.SERVER_NAME

    def test_discovery_and_the_catalogue_say_how_long_they_may_be_kept(self) -> None:
        """The revision requires both hints on both, and a client refuses a result lacking them."""
        for method in (protocol.DISCOVER, protocol.LIST_TOOLS):
            result = self.ask(*modern(method))["result"]

            assert result["ttlMs"] == protocol.CACHE_TTL_MS
            assert result["cacheScope"] == "private"

    def test_the_handshake_is_answered_at_the_version_it_asked_for(self) -> None:
        body, headers = legacy(protocol.INITIALIZE, {"protocolVersion": LEGACY, "capabilities": {}})

        result = self.ask(body, headers)["result"]

        assert result["protocolVersion"] == LEGACY
        assert result["serverInfo"]["name"] == protocol.SERVER_NAME
        assert result["capabilities"] == {"tools": {}}

    def test_a_handshake_asking_for_an_unknown_version_is_answered_at_the_newest(self) -> None:
        """The handshake has no way to be told no and retried, so it is told what is spoken."""
        body, headers = legacy(protocol.INITIALIZE, {"protocolVersion": "1900-01-01", "capabilities": {}})

        assert self.ask(body, headers)["result"]["protocolVersion"] == protocol.MODERN

    def test_a_handshake_revision_gets_no_result_type(self) -> None:
        """Its schema has no such field, and a client is entitled to refuse one that does."""
        result = self.ask(*legacy(protocol.LIST_TOOLS))["result"]

        assert "resultType" not in result
        assert "_meta" not in result


class CatalogueTests(CallerMixin, TaxpayerTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.authorise()

    def test_every_tool_that_reads_is_listed_with_a_schema(self) -> None:
        """To a token that can only read, which is listed none of the tools that write, nor, its account
        not being staff's, those of staff alone."""
        listed = self.ask(*modern(protocol.LIST_TOOLS))["result"]["tools"]

        assert [tool["name"] for tool in listed] == [
            tool.name for tool in tools.catalogue() if not (tool.writes or tool.staff)
        ]
        for tool in listed:
            assert tool["description"]
            assert tool["inputSchema"]["type"] == "object"
            assert tool["annotations"] == {"readOnlyHint": True, "idempotentHint": True}

    def test_the_order_does_not_move_between_requests(self) -> None:
        """A client is entitled to cache the list, and a model is shown it on every turn."""
        first = self.ask(*modern(protocol.LIST_TOOLS))["result"]["tools"]
        second = self.ask(*modern(protocol.LIST_TOOLS, identifier=2))["result"]["tools"]

        assert first == second

    def test_every_tool_is_named_for_whether_it_writes(self) -> None:
        """A tool's name is what a person approving the call reads, so one that reads says so."""
        for tool in tools.catalogue():
            assert tool.writes is not tool.name.startswith(("list_", "get_")), tool.name

    def test_an_unknown_tool_is_a_protocol_error(self) -> None:
        body, headers = modern(protocol.CALL_TOOL, {"name": "delete_everything", "arguments": {}})

        response = self.send(body, headers)

        assert response.status_code == 400
        assert json.loads(response.content)["error"]["code"] == protocol.INVALID_PARAMS

    def test_a_failure_inside_a_tool_comes_back_as_a_result(self) -> None:
        """Which is what a model is shown and can correct, unlike a protocol error."""
        result = self.call("get_contract_year", {"contract_id": "not-a-uuid"})

        assert result["isError"] is True
        assert "list_contracts" in result["content"][0]["text"]

    def test_a_year_past_what_a_date_can_hold_is_refused_rather_than_crashing(self) -> None:
        """Every schedule reaches into the year after, so an unbounded year would raise inside
        date arithmetic and reach the client as an HTML 500 with no JSON-RPC envelope."""
        for year in (9999, 0, -1):
            result = self.call("get_tax_year", {"seller_id": str(self.seller.id), "year": year})

            assert result["isError"] is True, year
            assert str(tools.LAST_YEAR) in result["content"][0]["text"]

    def test_every_tool_taking_a_year_advertises_its_range(self) -> None:
        """So a well-behaved client never sends one that has to be refused."""
        for tool in tools.catalogue():
            year = tool.schema["properties"].get("year")
            if year is not None:
                assert year["minimum"] == tools.FIRST_YEAR, tool.name
                assert year["maximum"] == tools.LAST_YEAR, tool.name

    def test_an_unexpected_failure_inside_a_tool_is_still_a_json_rpc_result(self) -> None:
        """Anything a tool did not account for has to reach the model as a result it can react
        to, rather than escaping the view as an HTML error page."""
        with (
            patch.object(tools, "find", return_value=EXPLODING),
            self.assertLogs("wad.mcp.protocol", level="ERROR") as logged,
        ):
            result = self.call("list_contracts")

        assert result["isError"] is True

        # The exception's own text is logged and not returned: these carry row contents, and
        # what goes back to a caller should not be somebody's invoice.
        assert "Beispiel GmbH" not in result["content"][0]["text"]
        assert "list_contracts" in result["content"][0]["text"]
        assert "Beispiel GmbH" in "".join(logged.output)

    def test_a_result_carries_its_structure_and_the_text_of_it(self) -> None:
        result = self.call("list_contracts")

        assert result["structuredContent"]["contracts"]
        assert json.loads(result["content"][0]["text"]) == result["structuredContent"]


class OwnershipTests(CallerMixin, TaxpayerTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.authorise()

        stranger = User.objects.create_user(username="stranger")
        self.theirs = make_contract(
            stranger,
            name="Not yours",
            seller_country="NL",
            buyer_country="DE",
            max_working_days=200,
            start_date=datetime.date(YEAR, 1, 1),
            end_date=datetime.date(YEAR, 12, 31),
        )
        self.their_seller = Seller.objects.create(user=stranger, name="Theirs", address="Elsewhere", country="PL")

    def test_only_the_callers_contracts_are_listed(self) -> None:
        found = self.found("list_contracts")

        assert [contract["name"] for contract in found["contracts"]] == [self.contract.name]

    def test_another_accounts_contract_is_not_reachable(self) -> None:
        result = self.call("get_contract_year", {"contract_id": str(self.theirs.id)})

        assert result["isError"] is True

    def test_another_accounts_seller_is_not_reachable(self) -> None:
        result = self.call("get_tax_year", {"seller_id": str(self.their_seller.id), "year": YEAR})

        assert result["isError"] is True

    def test_only_the_callers_sellers_are_listed(self) -> None:
        found = self.found("list_sellers")

        assert [seller["name"] for seller in found["sellers"]] == [self.seller.name]

    def test_a_seller_states_what_its_dra_file_still_needs(self) -> None:
        """Named like what a register and a contribution need, so a model can say what to fill in."""
        found = self.found("list_sellers")

        assert found["sellers"][0]["missing_for_dra"] == ["REGON", "PESEL", "nazwa skrócona"]

    def test_a_seller_states_its_pkd_codes(self) -> None:
        """As CEIDG holds them, the main one first, with their version of PKD."""
        Seller.objects.filter(pk=self.seller.pk).update(pkd_codes=["6210B", "7022Z"], pkd_version="2025")

        (seller,) = self.found("list_sellers")["sellers"]

        assert (seller["pkd_codes"], seller["pkd_version"]) == (["6210B", "7022Z"], "2025")


class CalendarToolTests(CallerMixin, TaxpayerTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.authorise()

        # Every country-year the contract touches is registered, so a year with no holiday
        # in it is a year the API knows and reports none for rather than one it 404s on.
        for year in (YEAR - 1, YEAR, YEAR + 1):
            self.publisher.add_country_year("PL", year)
            self.publisher.add_country_year("CH", year)

        self.publisher.add_holiday("PL", datetime.date(YEAR, 5, 1), "Swieto Pracy")
        self.publisher.add_holiday("CH", datetime.date(YEAR, 5, 1), "Tag der Arbeit")
        self.publisher.add_holiday("CH", datetime.date(YEAR, 8, 1), "Bundesfeier")

        TimeOff.objects.create(contract=self.contract, date=datetime.date(YEAR, 6, 1), hours=8)
        TimeOff.objects.create(contract=self.contract, date=datetime.date(YEAR, 6, 2), hours=4)

    def test_a_day_off_after_a_shortened_end_is_left_out(self) -> None:
        Contract.objects.filter(pk=self.contract.pk).update(end_date=datetime.date(YEAR, 6, 1))

        found = self.found("list_time_off", {"contract_id": str(self.contract.id)})

        assert [entry["date"] for entry in found["days"]] == [datetime.date(YEAR, 6, 1).isoformat()]
        assert found["total_hours"] == 8

    def test_a_contract_states_its_term_and_its_cap(self) -> None:
        found = self.found("list_contracts")
        contract = found["contracts"][0]

        assert contract["max_working_days"] == self.contract.max_working_days
        assert contract["home_country"] == "PL"
        assert contract["client_country"] == "CH"
        assert contract["seller"]["name"] == self.seller.name

    def test_a_contract_states_what_it_bills_a_day_at(self) -> None:
        self.contract.rate = decimal.Decimal("800.00")
        self.contract.currency = "EUR"
        self.contract.save()

        contract = self.found("list_contracts")["contracts"][0]

        assert contract["rate"] == "800.00"
        assert contract["currency"] == "EUR"

    def test_a_year_counts_the_days_booked_against_the_cap(self) -> None:
        found = self.found("get_contract_year", {"contract_id": str(self.contract.id), "year": YEAR})
        year = found["years"][0]

        assert year["year"] == YEAR
        assert year["time_off_days"] == 1.5
        assert year["budget_remaining"] == year["budget"] - 1.5

    def test_a_contract_with_no_cap_states_its_days_and_no_budget(self) -> None:
        """Null for the cap and for what is measured against it, which zero would misstate as a cap reached."""
        self.contract.max_working_days = None
        self.contract.save()

        assert self.found("list_contracts")["contracts"][0]["max_working_days"] is None

        year = self.found("get_contract_year", {"contract_id": str(self.contract.id), "year": YEAR})["years"][0]

        assert year["time_off_days"] == 1.5
        assert year["effective_working_days"] == year["total_weekdays"] - 1.5
        for figure in ("max_working_days", "days_over_or_under", "budget", "budget_remaining"):
            assert year[figure] is None, figure

    def test_a_year_the_contract_does_not_run_through_is_refused(self) -> None:
        result = self.call("get_contract_year", {"contract_id": str(self.contract.id), "year": 1999})

        assert result["isError"] is True

    def test_time_off_states_half_days_as_halves(self) -> None:
        found = self.found("list_time_off", {"contract_id": str(self.contract.id)})

        assert [day["portion"] for day in found["days"]] == ["1", "0.5"]
        assert found["total_days"] == "1.5"

    def test_time_off_can_be_narrowed_to_a_range(self) -> None:
        found = self.found(
            "list_time_off",
            {
                "contract_id": str(self.contract.id),
                "from_date": datetime.date(YEAR, 6, 2).isoformat(),
            },
        )

        assert [day["date"] for day in found["days"]] == [datetime.date(YEAR, 6, 2).isoformat()]

    def test_a_malformed_date_is_returned_to_the_caller(self) -> None:
        result = self.call("list_time_off", {"contract_id": str(self.contract.id), "from_date": "the first of June"})

        assert result["isError"] is True
        assert "YYYY-MM-DD" in result["content"][0]["text"]

    def test_both_calendars_are_laid_side_by_side(self) -> None:
        found = self.found("list_holidays", {"contract_id": str(self.contract.id), "year": YEAR})

        by_date = {holiday["date"]: holiday for holiday in found["holidays"]}
        may_day = by_date[datetime.date(YEAR, 5, 1).isoformat()]
        assert may_day["home_name"] == "Swieto Pracy"
        assert may_day["client_name"] == "Tag der Arbeit"
        assert may_day["is_overlap"] is True

        swiss = by_date[datetime.date(YEAR, 8, 1).isoformat()]
        assert swiss["home_name"] == ""
        assert swiss["is_overlap"] is False

    def test_a_holiday_both_countries_mark_is_an_overlap_even_on_a_weekend(self) -> None:
        """Folding the weekend into the field would report a date both calendars carry as no
        overlap, in a row printing both their names for it."""
        saturday = next(date for date in (datetime.date(YEAR, 11, day) for day in range(1, 29)) if date.weekday() == 5)
        self.publisher.add_holiday("PL", saturday, "Sobota")
        self.publisher.add_holiday("CH", saturday, "Samstag")
        Holiday.objects.filter(country_code__in=("PL", "CH"), year=YEAR).delete()

        found = self.found("list_holidays", {"contract_id": str(self.contract.id), "year": YEAR})

        row = next(h for h in found["holidays"] if h["date"] == saturday.isoformat())
        assert row["home_name"] == "Sobota"
        assert row["client_name"] == "Samstag"
        assert row["is_overlap"] is True
        assert row["is_weekend"] is True

    def test_a_year_outside_the_term_is_refused_by_every_contract_tool(self) -> None:
        """An empty list reads as a fact about the year rather than as a question that does
        not apply to it."""
        for name in ("get_contract_year", "get_monthly_summary", "list_holidays"):
            result = self.call(name, {"contract_id": str(self.contract.id), "year": 1999})

            assert result["isError"] is True, name
            assert "does not run through" in result["content"][0]["text"], name

    def test_a_year_asked_about_is_fetched_without_the_rest_of_the_term(self) -> None:
        """Only it and the years beside it, and its figures are the same as in the whole term's answer."""
        Contract.objects.filter(pk=self.contract.pk).update(end_date=datetime.date(YEAR + 3, 12, 31))
        arguments = {"contract_id": str(self.contract.id)}

        for name in ("get_contract_year", "list_holidays"):
            Holiday.objects.all().delete()
            self.publisher.requests.clear()
            year = self.found(name, arguments | {"year": YEAR})

            asked = [request.url.path for request in self.publisher.requests]
            assert asked == [
                f"/api/v3/PublicHolidays/{each}/{country}"
                for country in ("PL", "CH")
                for each in (YEAR, YEAR - 1, YEAR + 1)
            ], name

            term = self.found(name, arguments)
            if name == "get_contract_year":
                assert year["years"] == [entry for entry in term["years"] if entry["year"] == YEAR]
                assert len(term["years"]) > 1
            else:
                assert year["holidays"] == [row for row in term["holidays"] if row["date"].startswith(str(YEAR))]
                assert year["holidays"]

    def test_a_month_states_its_net_working_days(self) -> None:
        found = self.found("get_monthly_summary", {"contract_id": str(self.contract.id), "year": YEAR})

        june = next(entry for entry in found["months"] if entry["month"] == 6)
        assert june["time_off_days"] == 1.5
        assert june["net_working_days"] == june["weekdays"] - 1.5


class HoursToolTests(CallerMixin, TaxpayerTestCase):
    """A contract tracked in hours, as the tools state it."""

    def setUp(self) -> None:
        super().setUp()
        self.authorise()

        self.hourly = make_contract(
            self.user,
            name="Hourly",
            unit=TimeUnit.HOUR,
            max_hours_per_month=20,
            start_date=datetime.date(YEAR, 1, 1),
            end_date=datetime.date(YEAR, 12, 31),
            seller=self.seller,
            buyer=self.buyer,
            rate=decimal.Decimal("95.00"),
            currency="CHF",
        )
        LoggedHours.objects.create(contract=self.hourly, date=datetime.date(YEAR, 6, 1), hours=decimal.Decimal(8))
        LoggedHours.objects.create(contract=self.hourly, date=datetime.date(YEAR, 6, 6), hours=decimal.Decimal("4.5"))
        LoggedHours.objects.create(contract=self.hourly, date=datetime.date(YEAR, 7, 1), hours=decimal.Decimal("8.5"))

    def _hourly(self) -> dict:
        return next(each for each in self.found("list_contracts")["contracts"] if each["id"] == str(self.hourly.id))

    def test_a_contract_states_its_unit_and_its_cap_in_it(self) -> None:
        contract = self._hourly()

        assert contract["unit"] == "hour"
        assert contract["max_hours_per_month"] == 20
        assert contract["max_working_days"] is None
        assert contract["rate"] == "95.00"

    def test_the_day_cap_is_refused_for_a_contract_in_hours(self) -> None:
        result = self.call("get_contract_year", {"contract_id": str(self.hourly.id)})

        assert result["isError"] is True
        assert "tracked in hours" in result["content"][0]["text"]

    def test_a_month_states_its_hours_against_the_cap(self) -> None:
        found = self.found("get_monthly_summary", {"contract_id": str(self.hourly.id), "year": YEAR})

        june, july = (entry for entry in found["months"] if entry["month"] in (6, 7))
        assert (june["hours"], june["max_hours_per_month"], june["hours_over_or_under"]) == ("12.5", 20, "7.5")
        assert july["hours"] == "8.5"
        assert len(found["months"]) == 12

    def test_the_hours_are_listed_day_by_day(self) -> None:
        found = self.found(
            "list_logged_hours",
            {"contract_id": str(self.hourly.id), "from_date": datetime.date(YEAR, 6, 2).isoformat()},
        )

        assert found["days"] == [
            {"date": datetime.date(YEAR, 6, 6).isoformat(), "hours": "4.5"},
            {"date": datetime.date(YEAR, 7, 1).isoformat(), "hours": "8.5"},
        ]
        assert found["total_hours"] == "13.0"


class UntrackedToolTests(CallerMixin, TaxpayerTestCase):
    """A contract whose time is not tracked, as the tools state it."""

    def setUp(self) -> None:
        super().setUp()
        self.authorise(can_write=True)

        self.untracked = make_contract(
            self.user,
            name="Retainer",
            unit=TimeUnit.NONE,
            start_date=datetime.date(YEAR, 1, 1),
            end_date=datetime.date(YEAR, 12, 31),
            seller=self.seller,
            buyer=self.buyer,
            currency="CHF",
        )

    def test_it_states_no_unit_cap_or_rate(self) -> None:
        contracts = self.found("list_contracts")["contracts"]
        contract = next(each for each in contracts if each["id"] == str(self.untracked.id))

        assert (contract["unit"], contract["currency"]) == ("none", "CHF")
        assert contract["max_working_days"] is contract["max_hours_per_month"] is contract["rate"] is None

    def test_the_tools_counting_time_are_refused(self) -> None:
        """Those that read it say what to call instead."""
        contract = {"contract_id": str(self.untracked.id)}
        monday = datetime.date(YEAR, 6, 1).isoformat()

        for name in ("get_contract_year", "get_monthly_summary"):
            result = self.call(name, contract)

            assert result["isError"] is True
            assert result["content"][0]["text"] == (
                "The contract's time is not tracked, so it has no days or hours. Call list_invoices for what it billed."
            )

        for name, arguments in (
            ("book_time_off", {"dates": [monday]}),
            ("log_hours", {"entries": [{"date": monday, "hours": 8}]}),
        ):
            result = self.call(name, contract | arguments)

            assert result["isError"] is True
            assert result["content"][0]["text"] == "Retainer is not tracked. Nothing was saved."


class InvoiceToolTests(CallerMixin, TaxpayerTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.authorise()
        self.invoice = self._issued(3)

    def test_invoices_are_listed_with_their_totals(self) -> None:
        found = self.found("list_invoices")

        listed = found["invoices"][0]
        assert listed["number"] == self.invoice.number
        assert listed["state"] == Invoice.State.ISSUED
        assert listed["net_total"] == "10000.00"
        assert listed["period_end"] == last_day(3).isoformat()

    def test_invoices_can_be_narrowed_to_a_contract(self) -> None:
        found = self.found("list_invoices", {"contract_id": str(self.contract.id)})

        assert len(found["invoices"]) == 1

    def test_an_unknown_state_is_returned_to_the_caller(self) -> None:
        result = self.call("list_invoices", {"state": "posted"})

        assert result["isError"] is True
        assert "draft" in result["content"][0]["text"]

    def test_an_invoice_states_its_lines_and_its_conversion(self) -> None:
        found = self.found("get_invoice", {"invoice_id": str(self.invoice.id)})

        assert found["lines"][0]["description"] == "Software development services"
        assert found["lines"][0]["net_value"] == "10000.00"
        assert found["seller"]["nip"] == self.seller.nip
        assert found["buyer"]["name"] == self.buyer.name
        assert found["conversion"]["revenue_pln"] == "40000.00"
        assert found["conversion"]["revenue_rate"] == "4.000000"

    def test_an_invoice_states_the_payment_reminders_sent_for_it(self) -> None:
        PaymentReminder.objects.create(invoice=self.invoice, recipient="ap@example.com", error="SMTP 550")

        (reminder,) = self.found("get_invoice", {"invoice_id": str(self.invoice.id)})["reminders"]

        assert (reminder["recipient"], reminder["delivered"], reminder["error"]) == (
            "ap@example.com",
            False,
            "SMTP 550",
        )

    def test_an_unknown_invoice_is_returned_to_the_caller(self) -> None:
        result = self.call("get_invoice", {"invoice_id": "00000000-0000-0000-0000-000000000000"})

        assert result["isError"] is True


class TaxToolTests(CallerMixin, TaxpayerTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.authorise()

        # The schedule moves its dates off days off work, so it reads Poland's holidays for
        # the year and for the following spring, where the return and the settlement fall.
        for year in (YEAR, YEAR + 1, TODAY.year, TODAY.year + 1):
            self.publisher.add_country_year("PL", year)

        self.invoice = self._issued(3)

    def test_a_year_states_its_revenue_month_by_month(self) -> None:
        found = self.found("get_tax_year", {"seller_id": str(self.seller.id), "year": YEAR})

        assert found["revenue"] == "40000.00"
        march = next(entry for entry in found["months"] if entry["month"] == 3)
        assert march["revenue"] == "40000.00"

        # The 20th of the month after, or the first working day after it where that is a
        # Saturday or a day off work, under art. 12 § 5 Ordynacji podatkowej.
        due = datetime.date.fromisoformat(march["due_on"])
        assert due >= datetime.date(YEAR, 4, 20)
        assert due.weekday() < 5

    def test_a_year_states_the_band_it_settles_at(self) -> None:
        """Beside the months' band, the one health_settled is worked out at: a negative exchange
        difference takes the year from 80 000 back to 59 000, so its months stay at 100% and the
        year settles at 60%. The bases are entered so the bands don't move with the calendar."""
        HealthContributionYear.objects.update_or_create(
            year=YEAR, defaults={"lower_base": LOWER, "middle_base": MIDDLE, "upper_base": UPPER}
        )
        self._issued(4)
        # Recorded on the invoice's page, which takes a session rather than the token.
        self.client.force_login(self.user)
        self._paid(self.invoice, datetime.date(YEAR, 5, 20), "1.9000")
        self.client.logout()

        found = self.found("get_tax_year", {"seller_id": str(self.seller.id), "year": YEAR})

        assert found["bracket_revenue"] == "59000.00"
        assert found["bracket"]["share"] == 100
        assert found["settled_bracket"]["share"] == 60

    def test_a_month_that_cannot_be_worked_out_says_so_rather_than_saying_nothing(self) -> None:
        """An unknown rendered as a zero would be a wrong answer rather than a missing one.

        Unknown because nobody entered the wages the year's social bases come from.
        """
        SocialContributionYear.objects.filter(year=YEAR).delete()

        found = self.found("get_tax_year", {"seller_id": str(self.seller.id), "year": YEAR})

        march = next(entry for entry in found["months"] if entry["month"] == 3)
        assert march["contributions_total"] is None
        assert march["contributions_unknown_because"]

    def test_a_month_states_both_of_its_transfers(self) -> None:
        found = self.found("get_month", {"seller_id": str(self.seller.id), "year": YEAR, "month": 3})

        assert [each["kind"] for each in found["obligations"]] == ["ryczalt", "skladki"]
        assert found["mikrorachunek"] == self.seller.mikrorachunek

    def test_a_month_outside_the_year_is_returned_to_the_caller(self) -> None:
        """A year before the business started has no months, so no month of it can be asked for."""
        self.publisher.add_country_year("PL", 1999)
        self.publisher.add_country_year("PL", 2000)

        result = self.call("get_month", {"seller_id": str(self.seller.id), "year": 1999, "month": 3})

        assert result["isError"] is True

    def test_a_month_out_of_range_is_returned_to_the_caller(self) -> None:
        result = self.call("get_month", {"seller_id": str(self.seller.id), "year": YEAR, "month": 13})

        assert result["isError"] is True

    def test_a_seller_outside_poland_owes_none_of_this(self) -> None:
        Seller.objects.filter(pk=self.seller.pk).update(country="NL")

        result = self.call("get_tax_year", {"seller_id": str(self.seller.id), "year": YEAR})

        assert result["isError"] is True
        assert "Poland" in result["content"][0]["text"]

    def test_a_contract_states_its_rate_and_the_one_applied(self) -> None:
        """Kept while the seller's taxes are off, a rate is stated but not applied."""
        Contract.objects.filter(pk=self.contract.pk).update(ryczalt_rate=RYCZALT_RATE)

        Seller.objects.filter(pk=self.seller.pk).update(taxes_enabled=False)
        (off,) = self.found("list_contracts")["contracts"]
        Seller.objects.filter(pk=self.seller.pk).update(taxes_enabled=True)
        (on,) = self.found("list_contracts")["contracts"]

        assert (off["ryczalt_rate"], off["taxed_at"]) == ("12.00", None)
        assert (on["ryczalt_rate"], on["taxed_at"]) == ("12.00", "12.00")

    def test_a_seller_with_taxes_off_has_none_to_state(self) -> None:
        """As its tax pages are not found, no tool states its year, register, payments or files."""
        Seller.objects.filter(pk=self.seller.pk).update(taxes_enabled=False)

        for name in ("get_tax_year", "list_deadlines", "get_register", "list_payments", "list_filings"):
            with self.subTest(name=name):
                result = self.call(name, {"seller_id": str(self.seller.id), "year": YEAR})

                assert result["isError"] is True
                assert "taxes switched off" in result["content"][0]["text"]

    def test_the_register_lists_what_gave_rise_to_revenue(self) -> None:
        found = self.found("get_register", {"seller_id": str(self.seller.id), "year": YEAR})

        assert found["revenue"] == "40000.00"
        assert [entry["document"] for entry in found["entries"]] == [self.invoice.number]
        assert found["entries"][0]["revenue_date"] == last_day(3).isoformat()
        assert found["missing_rows"] == []

    def test_the_register_names_an_invoice_it_is_short_a_row_for(self) -> None:
        Invoice.objects.filter(pk=self.invoice.pk).update(revenue_pln=None)

        found = self.found("get_register", {"seller_id": str(self.seller.id), "year": YEAR})

        assert [row["number"] for row in found["missing_rows"]] == [self.invoice.number]
        assert "NBP" in found["missing_rows"][0]["reason"]

    def test_the_years_dates_are_moved_off_days_off_work(self) -> None:
        found = self.found("list_deadlines", {"seller_id": str(self.seller.id), "year": obligations.JPK_EWP_FROM})

        due = {deadline["kind"]: deadline["on"] for deadline in found["deadlines"]}
        assert due["return"] == due["filing"]
        for deadline in found["deadlines"]:
            assert datetime.date.fromisoformat(deadline["on"]).weekday() < 5

    def test_no_file_is_listed_before_the_2027_year(self) -> None:
        year = obligations.JPK_EWP_FROM - 1
        Seller.objects.filter(pk=self.seller.pk).update(business_started_on=datetime.date(year, 1, 1))

        found = self.found("list_deadlines", {"seller_id": str(self.seller.id), "year": year})

        assert [deadline["kind"] for deadline in found["deadlines"]] == ["return", "settlement"]

    def test_payments_are_listed_against_what_they_settle(self) -> None:
        self.seller.tax_payments.create(covers=month(3), paid_on=datetime.date(YEAR, 4, 20), amount="4800.00")

        found = self.found("list_payments", {"seller_id": str(self.seller.id), "year": YEAR})

        assert found["ryczalt"][0]["amount"] == "4800.00"
        assert found["ryczalt"][0]["covers"] == month(3).isoformat()

    def test_an_unconverted_invoice_is_named_rather_than_silently_dropped(self) -> None:
        """The register leaves it out and every figure is a sum over the register, so a month
        whose only invoice is unconverted otherwise reads exactly like one that billed
        nothing."""
        Invoice.objects.filter(pk=self.invoice.pk).update(revenue_pln=None)

        year = self.found("get_tax_year", {"seller_id": str(self.seller.id), "year": YEAR})
        assert year["revenue_complete"] is False
        assert [row["number"] for row in year["missing_revenue"]] == [self.invoice.number]
        assert year["revenue"] == "0"

        month = self.found("get_month", {"seller_id": str(self.seller.id), "year": YEAR, "month": 3})
        assert month["revenue_complete"] is False
        assert [row["number"] for row in month["missing_revenue"]] == [self.invoice.number]

    def test_a_complete_year_says_so(self) -> None:
        found = self.found("get_tax_year", {"seller_id": str(self.seller.id), "year": YEAR})

        assert found["revenue_complete"] is True
        assert found["missing_revenue"] == []

    def test_a_month_of_another_month_is_not_reported_as_missing(self) -> None:
        """The warning is per month, so March's gap is not April's."""
        Invoice.objects.filter(pk=self.invoice.pk).update(revenue_pln=None)

        april = self.found("get_month", {"seller_id": str(self.seller.id), "year": YEAR, "month": 4})

        assert april["missing_revenue"] == []
        assert april["revenue_complete"] is True

    def test_dates_worked_out_from_stale_holidays_say_so(self) -> None:
        """With the API unreachable only the weekends are certain, so a deadline can be stated
        on a day off work. The caller is told rather than left to trust it."""
        self.publisher.unreachable("date.nager.at")
        Holiday.objects.filter(country_code="PL").delete()

        # The failed refresh is expected here and is logged as a warning, so it is captured
        # and asserted rather than left to print over the test run.
        with self.assertLogs("wad.services", level="WARNING") as logged:
            for name, arguments in (
                ("get_tax_year", {"seller_id": str(self.seller.id), "year": YEAR}),
                ("get_month", {"seller_id": str(self.seller.id), "year": YEAR, "month": 3}),
                ("list_deadlines", {"seller_id": str(self.seller.id), "year": YEAR}),
            ):
                assert self.found(name, arguments)["holidays_stale"] is True, name

        assert "Could not refresh holidays for PL" in "".join(logged.output)

    def test_fresh_holidays_are_not_reported_stale(self) -> None:
        found = self.found("list_deadlines", {"seller_id": str(self.seller.id), "year": YEAR})

        assert found["holidays_stale"] is False

    def test_a_granted_contribution_holiday_of_another_year_is_not_listed(self) -> None:
        """Listed under the year asked about, it reads as that year's contribution having been
        waived - a month the taxpayer would then not pay."""
        self.seller.contribution_holidays.create(month=datetime.date(YEAR + 1, 5, 1))

        asked = self.found("list_payments", {"seller_id": str(self.seller.id), "year": YEAR})
        assert asked["contribution_holidays"] == []

        every = self.found("list_payments", {"seller_id": str(self.seller.id)})
        assert [h["month"] for h in every["contribution_holidays"]] == [datetime.date(YEAR + 1, 5, 1).isoformat()]

    def test_days_on_zasilek_are_listed_and_state_in_their_month(self) -> None:
        self.seller.sick_leaves.create(month=datetime.date(YEAR, 3, 1), days=10)
        self.seller.sick_leaves.create(month=datetime.date(YEAR + 1, 5, 1), days=4)

        asked = self.found("list_payments", {"seller_id": str(self.seller.id), "year": YEAR})
        assert asked["sick_leaves"] == [{"month": f"{YEAR}-03-01", "days": 10}]

        month = self.found("get_month", {"seller_id": str(self.seller.id), "year": YEAR, "month": 3})
        assert month["social"]["sick_days"] == 10

    def test_a_month_states_what_to_transfer_after_an_overpayment(self) -> None:
        """March paid in full, its days entered after: what they take off is credited to April's składki."""
        march = self.found("get_month", {"seller_id": str(self.seller.id), "year": YEAR, "month": 3})
        social = D(str(march["social"]["total"]))
        ContributionPayment.objects.create(
            seller=self.seller,
            covers=datetime.date(YEAR, 3, 1),
            paid_on=datetime.date(YEAR, 4, 20),
            social=social - D(str(march["social"]["funds"])),
            funds=march["social"]["funds"],
        )
        self.seller.sick_leaves.create(month=datetime.date(YEAR, 3, 1), days=31)

        april = self.found("get_month", {"seller_id": str(self.seller.id), "year": YEAR, "month": 4})
        skladki = april["obligations"][1]
        assert D(str(skladki["credited"])) == social
        assert D(str(skladki["to_transfer"])) == D(str(skladki["amount"])) - social

        ApiToken.objects.update(can_write=True)
        paid = {"seller_id": str(self.seller.id), "year": YEAR, "month": 4, "kind": "skladki"}
        self.found("record_tax_payment", {**paid, "paid_on": today_in_poland().isoformat()})
        listed = self.found("list_payments", {"seller_id": str(self.seller.id)})["contributions"]
        april = next(each for each in listed if each["covers"] == f"{YEAR}-04-01")
        assert D(str(april["credited_social"])) + D(str(april["credited_funds"])) == social
        assert (D(str(april["social"])), D(str(april["credited_health"]))) == (D(0), D(0))
        assert D(str(april["total"])) == D(str(skladki["to_transfer"]))

    def test_a_pit28_payment_is_listed_under_the_year_it_settles(self) -> None:
        """It covers no month, so the year it settles is what places it, as the return's own year."""
        TaxPayment.objects.create(
            seller=self.seller, settles_year=YEAR, paid_on=datetime.date(YEAR + 1, 4, 20), amount=D("1885.00")
        )

        asked = self.found("list_payments", {"seller_id": str(self.seller.id), "year": YEAR})
        assert [(each["covers"], each["settles_year"]) for each in asked["ryczalt"]] == [(None, YEAR)]

        other = self.found("list_payments", {"seller_id": str(self.seller.id), "year": YEAR + 1})
        assert other["ryczalt"] == []

    def test_a_year_defaults_to_the_current_one(self) -> None:
        found = self.found("get_register", {"seller_id": str(self.seller.id)})

        assert found["year"] == today_in_poland().year


def _weekday(year: int, month_number: int, weekday: int) -> datetime.date:
    """The first day of a month falling on a weekday, Monday being 0."""
    first = datetime.date(year, month_number, 1)

    return first + datetime.timedelta(days=(weekday - first.weekday()) % 7)


MONDAY = _weekday(YEAR, 6, 0)
TUESDAY = MONDAY + datetime.timedelta(days=1)
SATURDAY = MONDAY + datetime.timedelta(days=5)

# The host a draft's page is addressed at: the instance's, which a link handed out from outside a
# request is built from.
INSTANCE = "wad.example.com"


class PermissionTests(CallerMixin, TaxpayerTestCase):
    """What a token is offered follows whether it was created to change records."""

    def test_a_token_that_changes_records_is_listed_every_tool_but_those_of_staff(self) -> None:
        self.authorise(can_write=True)

        listed = self.ask(*modern(protocol.LIST_TOOLS))["result"]["tools"]

        assert [tool["name"] for tool in listed] == [tool.name for tool in tools.catalogue() if not tool.staff]

    def test_a_tool_that_writes_says_what_it_does_to_the_record(self) -> None:
        """Stated outright, as the protocol takes a tool that is not read-only to be destructive."""
        self.authorise(can_write=True)

        listed = {tool["name"]: tool for tool in self.ask(*modern(protocol.LIST_TOOLS))["result"]["tools"]}

        assert listed["book_time_off"]["annotations"] == {
            "readOnlyHint": False,
            "idempotentHint": True,
            "destructiveHint": True,
        }
        assert listed["remove_time_off"]["annotations"]["destructiveHint"] is True
        assert listed["log_hours"]["annotations"]["destructiveHint"] is True
        assert listed["create_invoice_draft"]["annotations"] == {
            "readOnlyHint": False,
            "idempotentHint": False,
            "destructiveHint": False,
        }
        for name in (
            "update_invoice_draft",
            "delete_invoice_draft",
            "record_invoice_payment",
            "clear_invoice_payment",
            # Recording a month's ryczałt can clear the total Ryczałt paid stored.
            "record_tax_payment",
            "remove_tax_payment",
        ):
            assert listed[name]["annotations"] == {
                "readOnlyHint": False,
                "idempotentHint": True,
                "destructiveHint": True,
            }, name

    def test_the_instructions_say_what_the_token_lets_the_tools_do(self) -> None:
        """Both in discovery and in the handshake."""
        self.authorise()
        reading = self.ask(*modern(protocol.DISCOVER))["result"]["instructions"]
        greeted = self.ask(*legacy(protocol.INITIALIZE, {"protocolVersion": LEGACY, "capabilities": {}}))

        assert protocol.READS in reading
        assert protocol.WRITES not in reading
        assert greeted["result"]["instructions"] == reading

        ApiToken.objects.update(can_write=True)
        writing = self.ask(*modern(protocol.DISCOVER))["result"]["instructions"]

        assert protocol.WRITES in writing
        assert protocol.READS not in writing

    def test_a_token_that_only_reads_is_refused_every_tool_that_writes(self) -> None:
        """With an error result the model can relay, and nothing changed."""
        hourly = make_contract(
            self.user,
            name="Hourly",
            unit=TimeUnit.HOUR,
            start_date=MONDAY,
            end_date=TUESDAY,
            seller=self.seller,
            buyer=self.buyer,
        )
        TimeOff.objects.create(contract=self.contract, date=TUESDAY, hours=8)
        issued = self._issued(3)
        self._paid(issued, datetime.date(YEAR, 4, 15), "4.2000")
        draft = store_invoice(self.contract, month=month(4))
        invoices = list(Invoice.objects.order_by("pk").values())
        TaxPayment.objects.create(seller=self.seller, covers=month(3), paid_on=datetime.date(YEAR, 4, 15), amount=D(1))
        payments = list(TaxPayment.objects.values())
        purchase = Purchase.objects.create(
            seller=self.seller,
            supplier_name="Cloud Inc.",
            supplier_country="US",
            invoice_number="INV-1",
            invoice_date=month(3),
            service_end=month(3),
            amount=D(1),
            currency="PLN",
            deduct=True,
        )
        purchases = list(Purchase.objects.values())
        self.authorise()
        month_of_tax = {"seller_id": str(self.seller.id), "year": YEAR, "month": 3, "kind": "ryczalt"}
        arguments = {
            "book_time_off": {"contract_id": str(self.contract.id), "dates": [MONDAY.isoformat()]},
            "remove_time_off": {"contract_id": str(self.contract.id), "dates": [TUESDAY.isoformat()]},
            "log_hours": {"contract_id": str(hourly.id), "entries": [{"date": MONDAY.isoformat(), "hours": 8}]},
            "create_invoice_draft": {"contract_id": str(self.contract.id), "year": YEAR, "month": 5},
            "update_invoice_draft": {"invoice_id": str(draft.id), "vat_note": "Changed"},
            "delete_invoice_draft": {"invoice_id": str(draft.id)},
            "record_invoice_payment": {"invoice_id": str(issued.id), "paid_on": datetime.date(YEAR, 4, 20).isoformat()},
            "clear_invoice_payment": {"invoice_id": str(issued.id)},
            "record_tax_payment": {**month_of_tax, "month": 4, "paid_on": datetime.date(YEAR, 5, 15).isoformat()},
            "remove_tax_payment": month_of_tax,
            "create_purchase": {"seller_id": str(self.seller.id), **PurchaseToolTests.PURCHASE},
            "update_purchase": {"purchase_id": str(purchase.id), "amount": 2},
            "delete_purchase": {"purchase_id": str(purchase.id)},
        }

        assert set(arguments) == {tool.name for tool in tools.catalogue() if tool.writes and not tool.staff}
        for name, given in arguments.items():
            result = self.call(name, given)

            assert result["isError"] is True, name
            assert result["content"][0]["text"] == protocol.READ_ONLY, name

        assert list(TimeOff.objects.values_list("date", flat=True)) == [TUESDAY]
        assert not LoggedHours.objects.exists()
        assert list(Invoice.objects.order_by("pk").values()) == invoices
        assert list(TaxPayment.objects.values()) == payments
        assert list(Purchase.objects.values()) == purchases


class Recorded(dict):
    """A tool's arguments, noting which of them the tool reads."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:  # noqa: ANN401
        super().__init__(*args, **kwargs)
        self.read: set[str] = set()

    def __getitem__(self, key: str) -> object:
        self.read.add(key)
        return super().__getitem__(key)

    def __contains__(self, key: object) -> bool:
        self.read.add(str(key))
        return super().__contains__(key)

    def get(self, key: object, default: Any = None) -> Any:  # noqa: ANN401
        self.read.add(str(key))
        return super().get(key, default)


@override_settings(CANONICAL_HOST=INSTANCE)
class ArgumentTests(CallerMixin, TaxpayerTestCase):
    """What each tool takes: every argument it reads, and no other."""

    def setUp(self) -> None:
        super().setUp()
        self.authorise(can_write=True)
        Seller.objects.filter(pk=self.seller.pk).update(
            business_started_on=datetime.date(2025, 1, 1), vat_registered_from=datetime.date(2026, 2, 1)
        )

    def _arguments(self) -> dict[str, dict]:
        """Every argument of each tool that takes any, with a value it accepts."""
        hourly = make_contract(
            self.user,
            seller=self.seller,
            unit=TimeUnit.HOUR,
            start_date=datetime.date(YEAR, 1, 1),
            end_date=datetime.date(YEAR, 12, 31),
        )
        draft = {"invoice_id": str(store_invoice(self.contract, month=month(6)).id)}
        issued = {"invoice_id": str(self._issued(4).id)}
        purchase = Purchase.objects.create(
            seller=self.seller,
            supplier_name="Cloud Inc.",
            supplier_country="US",
            invoice_number="INV-7",
            invoice_date=datetime.date(YEAR, 3, 2),
            service_end=datetime.date(YEAR, 3, 31),
            amount=D(1),
            currency="PLN",
            deduct=True,
        )
        contract = {"contract_id": str(self.contract.id)}
        seller = {"seller_id": str(self.seller.id)}
        days = {"from_date": MONDAY.isoformat(), "to_date": TUESDAY.isoformat()}
        month_of_tax = {**seller, "year": YEAR, "month": 4, "kind": "ryczalt"}
        bought = {
            **PurchaseToolTests.PURCHASE,
            **PurchaseToolTests.POLISH,
            "currency": "EUR",
            "vat_charged_pln": 966,
            "amounts_confirmed": True,
            "ksef_number": "",
            "car": True,
            "fixed_asset": True,
            "deducted_in": "",
            "description": "Hosting",
            "received_on": "2026-04-02",
            "paid_on": "2026-04-03",
        }

        return {
            "get_contract_year": {**contract, "year": YEAR},
            "get_monthly_summary": {**contract, "year": YEAR},
            "list_time_off": {**contract, **days},
            "list_logged_hours": {"contract_id": str(hourly.id), **days},
            "book_time_off": {**contract, "dates": [MONDAY.isoformat()], "half_day": True},
            "remove_time_off": {**contract, "dates": [MONDAY.isoformat()]},
            "log_hours": {"contract_id": str(hourly.id), "entries": [{"date": MONDAY.isoformat(), "hours": 8}]},
            "list_holidays": {**contract, "year": YEAR},
            "list_invoices": {**contract, **seller, "year": YEAR, "state": "draft"},
            "get_invoice": issued,
            "create_invoice_draft": {**contract, "year": YEAR, "month": 5, "confirmed": True},
            "update_invoice_draft": {
                **draft,
                "number": "9/2026",
                "currency": "EUR",
                "due_date": last_day(6).isoformat(),
                "vat_note": "Reverse charge",
                "account_holder": "A",
                "iban": "PL61109010140000071219812874",
                "bic": "WBKPPLPP",
                "payment_reference": "9",
                "lines": [{"description": "Work", "quantity": 1, "price": 1}],
            },
            "delete_invoice_draft": draft,
            "record_invoice_payment": {**issued, "paid_on": last_day(4).isoformat()},
            "clear_invoice_payment": issued,
            "get_tax_year": {**seller, "year": YEAR},
            "get_month": {**seller, "year": YEAR, "month": 4},
            "get_register": {**seller, "year": YEAR},
            "list_deadlines": {**seller, "year": YEAR},
            "list_filings": {**seller, "year": YEAR},
            "list_payments": {**seller, "year": YEAR},
            "record_tax_payment": {**month_of_tax, "paid_on": datetime.date(YEAR, 5, 15).isoformat(), "amount": 1},
            "remove_tax_payment": month_of_tax,
            "list_purchases": {**seller, "year": YEAR},
            "create_purchase": {**seller, **bought},
            "update_purchase": {"purchase_id": str(purchase.id), **bought},
            "delete_purchase": {"purchase_id": str(purchase.id)},
        }

    def test_every_tool_takes_each_argument_it_reads(self) -> None:
        """Its schema names all it reads, and `Tool.run` lets each of them through to it."""
        arguments = self._arguments()

        for tool in tools.catalogue():
            with self.subTest(tool=tool.name):
                given = Recorded(arguments.get(tool.name, {}))
                declared = set(tool.schema["properties"])
                assert set(given) == declared

                try:
                    tool.run(self.user, given)
                except tools.ToolError as error:
                    assert "does not take" not in str(error)  # noqa: PT017

                assert given.read == declared

    def test_an_argument_a_tool_does_not_name_is_refused(self) -> None:
        for tool in tools.catalogue():
            with self.subTest(tool=tool.name):
                result = self.call(tool.name, {"nonsense": 1})

                assert result["isError"] is True
                assert result["content"][0]["text"].startswith(f"{tool.name} does not take nonsense.")

    def test_a_misspelt_half_day_books_nothing(self) -> None:
        arguments = {"contract_id": str(self.contract.id), "dates": [MONDAY.isoformat()], "halfday": True}

        result = self.call("book_time_off", arguments)

        assert result["isError"] is True
        assert result["content"][0]["text"] == (
            "book_time_off does not take halfday. It takes contract_id, dates and half_day."
        )
        assert not TimeOff.objects.exists()


class TimeOffWriteTests(CallerMixin, TaxpayerTestCase):
    """book_time_off and remove_time_off, on a contract tracked in days."""

    def setUp(self) -> None:
        super().setUp()
        self.authorise(can_write=True)

    def _book(self, *dates: datetime.date, **extra: object) -> dict:
        arguments = {"contract_id": str(self.contract.id), "dates": [day.isoformat() for day in dates], **extra}

        return self.call("book_time_off", arguments)

    def _remove(self, *dates: datetime.date) -> dict:
        arguments = {"contract_id": str(self.contract.id), "dates": [day.isoformat() for day in dates]}

        return self.call("remove_time_off", arguments)

    def _booked(self) -> dict[datetime.date, int]:
        return dict(TimeOff.objects.filter(contract=self.contract).values_list("date", "hours"))

    def _refused(self, result: dict, text: str) -> None:
        assert result["isError"] is True, result
        assert text in result["content"][0]["text"]

    def test_whole_days_are_booked_and_answered_as_list_time_off_states_them(self) -> None:
        """From the first date given to the last, whatever order they came in."""
        result = self._book(TUESDAY, MONDAY)

        assert result["isError"] is False
        assert self._booked() == {MONDAY: 8, TUESDAY: 8}
        assert result["structuredContent"] == self.found(
            "list_time_off",
            {"contract_id": str(self.contract.id), "from_date": MONDAY.isoformat(), "to_date": TUESDAY.isoformat()},
        )

    def test_half_days_are_booked_as_halves(self) -> None:
        found = self._book(MONDAY, half_day=True)["structuredContent"]

        assert self._booked() == {MONDAY: 4}
        assert found["total_days"] == "0.5"

    def test_a_day_already_booked_takes_the_length_given(self) -> None:
        """Booking the same twice leaves it as once does."""
        self._book(MONDAY)
        self._book(MONDAY, half_day=True)
        self._book(MONDAY, half_day=True)

        assert self._booked() == {MONDAY: 4}

    def test_days_off_are_made_working_days_again(self) -> None:
        """A day not booked off is left as it is."""
        self._book(MONDAY, TUESDAY)

        result = self._remove(MONDAY, MONDAY + datetime.timedelta(days=2))

        assert result["isError"] is False
        assert self._booked() == {TUESDAY: 8}
        assert [day["date"] for day in result["structuredContent"]["days"]] == [TUESDAY.isoformat()]

    def test_a_weekend_is_refused_and_nothing_is_saved(self) -> None:
        """The weekday given with it is not changed either: one refusal undoes the call."""
        TimeOff.objects.create(contract=self.contract, date=TUESDAY, hours=8)

        self._refused(self._book(MONDAY, SATURDAY), f"{SATURDAY}: Falls on a weekend. Nothing was saved.")
        self._refused(self._remove(TUESDAY, SATURDAY), f"{SATURDAY}: Falls on a weekend. Nothing was saved.")

        assert self._booked() == {TUESDAY: 8}

    def test_a_day_outside_the_term_is_refused(self) -> None:
        outside = _weekday(YEAR + 2, 6, 0)
        TimeOff.objects.create(contract=self.contract, date=TUESDAY, hours=8)

        self._refused(self._book(MONDAY, outside), f"{outside}: Outside the contract's term. Nothing was saved.")
        self._refused(self._remove(TUESDAY, outside), f"{outside}: Outside the contract's term. Nothing was saved.")

        assert self._booked() == {TUESDAY: 8}

    def test_a_contract_tracked_in_hours_is_refused(self) -> None:
        hourly = make_contract(
            self.user,
            name="Hourly",
            unit=TimeUnit.HOUR,
            start_date=MONDAY,
            end_date=TUESDAY,
            seller=self.seller,
            buyer=self.buyer,
        )

        for name in ("book_time_off", "remove_time_off"):
            result = self.call(name, {"contract_id": str(hourly.id), "dates": [MONDAY.isoformat()]})

            self._refused(result, "Hourly is tracked in hours. Nothing was saved.")

        assert not TimeOff.objects.exists()

    def test_malformed_arguments_are_returned_to_the_caller(self) -> None:
        contract_id = str(self.contract.id)
        cases = [
            ({"dates": [MONDAY.isoformat()]}, "contract_id is required."),
            ({"contract_id": contract_id}, "dates is required"),
            ({"contract_id": contract_id, "dates": []}, "dates is required"),
            ({"contract_id": contract_id, "dates": MONDAY.isoformat()}, "dates is required"),
            ({"contract_id": contract_id, "dates": ["the first of June"]}, "YYYY-MM-DD"),
            ({"contract_id": contract_id, "dates": [20260601]}, "YYYY-MM-DD"),
            ({"contract_id": contract_id, "dates": [MONDAY.isoformat()] * 367}, "dates takes at most 366 at once."),
        ]
        for name in ("book_time_off", "remove_time_off"):
            for arguments, text in cases:
                self._refused(self.call(name, arguments), text)

        self._refused(self._book(MONDAY, half_day="yes"), "half_day must be true or false.")
        assert self._booked() == {}

    def test_another_accounts_contract_is_out_of_reach(self) -> None:
        stranger = User.objects.create_user(username="stranger")
        theirs = make_contract(stranger, name="Not yours", start_date=MONDAY, end_date=TUESDAY)
        TimeOff.objects.create(contract=theirs, date=TUESDAY, hours=8)

        for name, day in (("book_time_off", MONDAY), ("remove_time_off", TUESDAY)):
            result = self.call(name, {"contract_id": str(theirs.id), "dates": [day.isoformat()]})

            self._refused(result, "No such contract.")
            assert "Not yours" not in result["content"][0]["text"]

        assert list(TimeOff.objects.filter(contract=theirs).values_list("date", flat=True)) == [TUESDAY]


class LogHoursWriteTests(CallerMixin, TaxpayerTestCase):
    """log_hours, on a contract tracked in hours."""

    def setUp(self) -> None:
        super().setUp()
        self.authorise(can_write=True)
        self.hourly = make_contract(
            self.user,
            name="Hourly",
            unit=TimeUnit.HOUR,
            start_date=datetime.date(YEAR, 1, 1),
            end_date=datetime.date(YEAR, 12, 31),
            seller=self.seller,
            buyer=self.buyer,
        )

    def _log(self, *entries: tuple[datetime.date, object], contract: Contract | None = None) -> dict:
        arguments = {
            "contract_id": str((contract or self.hourly).id),
            "entries": [{"date": day.isoformat(), "hours": hours} for day, hours in entries],
        }

        return self.call("log_hours", arguments)

    def _logged(self) -> dict[datetime.date, decimal.Decimal]:
        return dict(LoggedHours.objects.filter(contract=self.hourly).values_list("date", "hours"))

    def _refused(self, result: dict, text: str) -> None:
        assert result["isError"] is True, result
        assert text in result["content"][0]["text"]

    def test_hours_are_set_and_answered_as_list_logged_hours_states_them(self) -> None:
        """Rounded to the half hour as the page rounds them, a weekend included."""
        result = self._log((MONDAY, 8), (SATURDAY, 7.3))

        assert result["isError"] is False
        assert self._logged() == {MONDAY: decimal.Decimal(8), SATURDAY: decimal.Decimal("7.5")}
        assert result["structuredContent"] == self.found(
            "list_logged_hours",
            {"contract_id": str(self.hourly.id), "from_date": MONDAY.isoformat(), "to_date": SATURDAY.isoformat()},
        )

    def test_a_small_number_of_hours_is_taken_as_half_an_hour(self) -> None:
        """Python writes 0.00005 as 5e-05, which is read as the figure it is, rather than refused as
        a typed exponent."""
        result = self._log((MONDAY, 0.00005))

        assert result["isError"] is False
        assert self._logged() == {MONDAY: decimal.Decimal("0.5")}

    def test_a_day_takes_the_hours_given_and_zero_clears_it(self) -> None:
        self._log((MONDAY, 8), (TUESDAY, 6))

        self._log((MONDAY, 4), (TUESDAY, 0))

        assert self._logged() == {MONDAY: decimal.Decimal(4)}

    def test_hours_that_cannot_be_a_days_are_refused_and_nothing_is_saved(self) -> None:
        """The refusal names the day, and the day given before it keeps what it held too."""
        LoggedHours.objects.create(contract=self.hourly, date=TUESDAY, hours=decimal.Decimal(6))

        for hours in (25, -1, 24.5):
            self._refused(
                self._log((MONDAY, 8), (TUESDAY, hours)), f"{TUESDAY}: Enter hours from 0.5 to 24. Nothing was saved."
            )
        for hours in ("8", True, None):
            self._refused(self._log((MONDAY, 8), (TUESDAY, hours)), "Each entry's hours must be a number.")

        assert self._logged() == {TUESDAY: decimal.Decimal(6)}

    def test_a_day_outside_the_term_is_refused(self) -> None:
        outside = _weekday(YEAR + 1, 6, 0)

        self._refused(
            self._log((MONDAY, 8), (outside, 8)), f"{outside}: Outside the contract's term. Nothing was saved."
        )
        assert self._logged() == {}

    def test_a_day_given_twice_is_refused(self) -> None:
        """Even where its last hours would do: the first may be the one meant."""
        self._refused(self._log((MONDAY, 25), (MONDAY, 8)), f"{MONDAY} is given twice.")
        assert self._logged() == {}

    def test_a_contract_tracked_in_days_is_refused(self) -> None:
        self._refused(self._log((MONDAY, 8), contract=self.contract), "FENNWERK is tracked in days. Nothing was saved.")
        assert not LoggedHours.objects.exists()

    def test_malformed_entries_are_returned_to_the_caller(self) -> None:
        contract_id = str(self.hourly.id)
        cases = [
            ({"entries": [{"date": MONDAY.isoformat(), "hours": 8}]}, "contract_id is required."),
            ({"contract_id": contract_id}, "entries is required"),
            ({"contract_id": contract_id, "entries": []}, "entries is required"),
            ({"contract_id": contract_id, "entries": [MONDAY.isoformat()]}, "an object with a date and hours"),
            ({"contract_id": contract_id, "entries": [{"hours": 8}]}, "Each entry's date must be a date"),
            (
                {"contract_id": contract_id, "entries": [{"date": MONDAY.isoformat(), "hours": 8, "note": "x"}]},
                "An entry does not take note. It takes date and hours.",
            ),
            ({"contract_id": contract_id, "entries": [{"date": "Monday", "hours": 8}]}, "YYYY-MM-DD"),
            (
                {"contract_id": contract_id, "entries": [{"date": MONDAY.isoformat(), "hours": 8}] * 367},
                "entries takes at most 366 at once.",
            ),
        ]
        for arguments, text in cases:
            self._refused(self.call("log_hours", arguments), text)

        assert self._logged() == {}

    def test_another_accounts_contract_is_out_of_reach(self) -> None:
        stranger = User.objects.create_user(username="stranger")
        theirs = make_contract(stranger, name="Not yours", unit=TimeUnit.HOUR, start_date=MONDAY, end_date=TUESDAY)

        result = self._log((MONDAY, 8), contract=theirs)

        self._refused(result, "No such contract.")
        assert "Not yours" not in result["content"][0]["text"]
        assert not LoggedHours.objects.filter(contract=theirs).exists()


@override_settings(CANONICAL_HOST=INSTANCE)
class InvoiceWriteTestCase(CallerMixin, TaxpayerTestCase):
    """A token that changes records, March's invoice issued and April's still a draft."""

    def setUp(self) -> None:
        super().setUp()
        self.authorise(can_write=True)
        self.issued = self._issued(3)
        self._rate(last_day(4), "4.0000")
        self.draft = store_invoice(self.contract, month=month(4), lines=[("Consulting", D(2), D("500.00"))])

    def _refused(self, result: dict, text: str) -> None:
        assert result["isError"] is True, result
        assert text in result["content"][0]["text"]

    def _paid(self, record: Invoice, day: datetime.date, mid: str) -> None:
        """Record that an issued invoice was paid, as the Payment step records it, the client
        holding no session to post it with."""
        self._rate(day, mid)
        invoicing.settle(record, day)
        record.refresh_from_db()

    def _lines(self) -> list[InvoiceLine]:
        """The draft's lines, in order."""
        return list(InvoiceLine.objects.filter(invoice=self.draft).order_by("position"))

    def _as_stored(self, record: Invoice) -> dict:
        """What get_invoice states of the invoice."""
        return self.found("get_invoice", {"invoice_id": str(record.id)})

    def _page(self, record: Invoice) -> str:
        return f"https://{INSTANCE}/invoices/{record.id}/"

    def _strangers_invoice(self, number: int) -> Invoice:
        """A draft of another account's, for a month of the year."""
        stranger = User.objects.create_user(username="stranger")
        contract = make_contract(stranger, name="Not yours", start_date=month(1), end_date=last_day(12))

        return store_invoice(contract, month=month(number), number="NOTYOURS/1")


class CreateInvoiceDraftTests(InvoiceWriteTestCase):
    def _create(self, number: int, contract: Contract | None = None, year: int = YEAR, **more: object) -> dict:
        arguments = {"contract_id": str((contract or self.contract).id), "year": year, "month": number, **more}

        return self.call("create_invoice_draft", arguments)

    def test_a_month_is_drawn_up_as_a_draft_and_answered_with_its_page(self) -> None:
        """As Create invoice draws it up: numbered next in its series and dated today."""
        self._rate(last_day(5), "4.0000")

        result = self._create(5)

        assert result["isError"] is False, result
        record = Invoice.objects.get(contract=self.contract, period_start=month(5))
        assert record.state == Invoice.State.DRAFT
        assert record.number == f"{YEAR}05-1"
        assert record.issue_date == TODAY
        assert result["structuredContent"] == {**self._as_stored(record), "url": self._page(record)}

    def test_a_month_with_a_draft_returns_that_draft(self) -> None:
        """Asked twice, it draws up one draft."""
        found = self._create(4)["structuredContent"]

        assert found["id"] == str(self.draft.id)
        assert Invoice.objects.count() == 2

    def test_the_most_lines_are_carried_over_and_saved_again(self) -> None:
        """All of the last invoice's lines, and one more is refused when the draft is saved, which
        then stays as it was."""
        self._rate(last_day(5), "4.0000")
        self._rate(last_day(6), "4.0000")
        line = ("Hosting", D(1), D("10.00"))
        for number, count in ((5, MAX_LINES), (6, MAX_LINES + 1)):
            store_invoice(self.contract, month=month(number), lines=[line] * count)

            with today_is(datetime.date(YEAR + 1, 1, 1)):
                created = self._create(number + 1)
                draft = created["structuredContent"]
                saved = self.call("update_invoice_draft", {"invoice_id": draft["id"], "vat_note": "Changed"})
            stored = Invoice.objects.get(pk=draft["id"])
            stored_lines = stored.lines.count()
            stored.delete()

            assert created["isError"] is False, created
            assert len(draft["lines"]) == count
            assert stored_lines == count
            if count > MAX_LINES:
                assert saved["isError"] is True
                assert saved["content"][0]["text"] == "lines: An invoice can have up to 100 lines.\nNothing was saved."
                assert stored.vat_note == draft["vat_note"]
            else:
                assert saved["isError"] is False, saved
                assert stored.vat_note == "Changed"

    def test_a_contract_whose_months_are_not_invoiced_here_is_refused(self) -> None:
        """Invoicing switched off, and a private person."""
        Contract.objects.filter(pk=self.contract.pk).update(invoicing_enabled=False)
        self._refused(self._create(5), "Invoicing is off for this contract. Nothing was saved.")

        Contract.objects.filter(pk=self.contract.pk).update(invoicing_enabled=True)
        Buyer.objects.filter(pk=self.buyer.pk).update(is_business=False, tax_id="")
        self._refused(self._create(5), "Invoices to private persons can't be issued here. Nothing was saved.")

        assert not Invoice.objects.filter(period_start=month(5)).exists()

    def test_an_exempt_seller_s_invoice_to_a_buyer_in_poland_is_drawn_up_with_its_vat(self) -> None:
        """Without VAT, so what the buyer owes is the net total. A month in the register is refused."""
        self._rate(last_day(5), "4.0000")
        self.buyer.country, self.buyer.tax_id = "PL", "5261040828"
        self.buyer.save()

        draft = self._create(5)["structuredContent"]
        listed = self.call("list_invoices")["structuredContent"]["invoices"]

        (stated,) = [each for each in listed if each["id"] == draft["id"]]
        for answer in (draft, stated):
            assert (answer["vat_treatment"], answer["vat_total"]) == ("zw", "0.00")
            assert answer["gross_total"] == answer["net_total"] != "0.00"
            assert "vat_pln" in answer
        assert draft["total_after_corrections"] == draft["net_total"]

        RegisterEntry.objects.create(
            seller=self.seller,
            entered_on=last_day(6),
            revenue_date=last_day(6),
            document="6/1",
            buyer_country="PL",
            buyer_tax_id="5261040828",
            amount=D(1000),
            rate=D(12),
            issued_elsewhere=True,
        )
        self._refused(self._create(6), f"{month(6):%B %Y} is already in the register. Nothing was saved.")
        assert self._create(6, confirmed=True)["structuredContent"]["period_start"] == month(6).isoformat()

    def test_a_month_invoiced_elsewhere_is_refused_here_and_on_the_page(self) -> None:
        """One before the seller's first month here, which Create invoice is never offered for."""
        Seller.objects.filter(pk=self.seller.pk).update(first_month=month(3))
        refusal = f"{month(2):%B %Y} was invoiced elsewhere."

        self._refused(self._create(2), f"{refusal} Nothing was saved.")

        self.client.force_login(self.user)
        response = self.client.post(
            reverse("invoice_create", kwargs={"pk": self.contract.pk, "year": YEAR, "month": 2})
        )
        assert (
            refused(response, to=reverse("invoice_list", kwargs={"pk": self.contract.pk})) == f"Not created: {refusal}"
        )

        assert not Invoice.objects.filter(period_start=month(2)).exists()

    def test_a_draft_of_a_month_since_invoiced_elsewhere_still_opens(self) -> None:
        """Drawn up before the seller's first month moved past it: reopening it creates nothing."""
        Seller.objects.filter(pk=self.seller.pk).update(first_month=month(5))

        result = self._create(4)

        assert result["isError"] is False, result
        assert result["structuredContent"]["id"] == str(self.draft.id)
        assert Invoice.objects.count() == 2

    def test_an_instance_with_no_address_for_the_drafts_page_changes_nothing(self) -> None:
        """The address is asked for before the draft is written, and its absence is logged."""
        with (
            override_settings(CANONICAL_HOST=""),
            self.assertLogs("wad.mcp.protocol", level="ERROR") as logged,
        ):
            create = self._create(5)
            update = self.call("update_invoice_draft", {"invoice_id": str(self.draft.id), "vat_note": "Changed"})

        self._refused(create, "The create_invoice_draft tool failed.")
        self._refused(update, "The update_invoice_draft tool failed.")
        assert all("WAD_CANONICAL_HOST must be set" in line for line in logged.output)
        assert not Invoice.objects.filter(period_start=month(5)).exists()
        self.draft.refresh_from_db()
        assert self.draft.vat_note == ""

    def test_a_month_the_contract_has_nothing_to_bill_for_is_refused(self) -> None:
        """One it was not running in, and one with days still to be worked."""
        before = datetime.date(YEAR - 2, 6, 1)
        self._refused(self._create(6, year=YEAR - 2), f"FENNWERK was not running in {before:%B %Y}. Nothing was saved.")

        ahead = datetime.date(YEAR + 1, 12, 1)
        with today_is(ahead):
            self._refused(self._create(12, year=YEAR + 1), f"{ahead:%B %Y} can't be invoiced yet. Nothing was saved.")

        assert Invoice.objects.count() == 2

    def test_malformed_arguments_are_returned_to_the_caller(self) -> None:
        contract_id = str(self.contract.id)
        cases = [
            ({"year": YEAR, "month": 5}, "contract_id is required."),
            ({"contract_id": contract_id, "month": 5}, "year is required."),
            ({"contract_id": contract_id, "year": YEAR}, "month is required"),
            ({"contract_id": contract_id, "year": YEAR, "month": 13}, "month is required"),
            ({"contract_id": contract_id, "year": "last", "month": 5}, "year must be a whole number."),
        ]
        for arguments, text in cases:
            self._refused(self.call("create_invoice_draft", arguments), text)

        assert Invoice.objects.count() == 2

    def test_another_accounts_contract_is_out_of_reach(self) -> None:
        stranger = User.objects.create_user(username="stranger")
        theirs = make_contract(stranger, name="Not yours", start_date=month(1), end_date=last_day(12))

        result = self._create(5, contract=theirs)

        self._refused(result, "No such contract.")
        assert "Not yours" not in result["content"][0]["text"]
        assert not Invoice.objects.filter(contract=theirs).exists()


class UpdateInvoiceDraftTests(InvoiceWriteTestCase):
    def _update(self, record: Invoice | None = None, **changes: object) -> dict:
        return self.call("update_invoice_draft", {"invoice_id": str((record or self.draft).id), **changes})

    def test_the_fields_given_are_saved_and_the_rest_kept(self) -> None:
        """Dated today, as the form dates it, the due date moving with it by its payment terms."""
        Invoice.objects.filter(pk=self.draft.pk).update(
            issue_date=TODAY - datetime.timedelta(days=3), due_date=TODAY + datetime.timedelta(days=27)
        )

        result = self._update(vat_note="Reverse charge", iban="DE89 3704 0044 0532 0130 00")

        assert result["isError"] is False, result
        self.draft.refresh_from_db()
        assert self.draft.vat_note == "Reverse charge"
        assert self.draft.iban == "DE89370400440532013000"
        assert self.draft.number == f"{YEAR}04-1"
        assert self.draft.account_holder == "Seller"
        assert self.draft.issue_date == TODAY
        assert self.draft.due_date == TODAY + datetime.timedelta(days=30)
        assert [(line.description, line.quantity) for line in self._lines()] == [("Consulting", D(2))]
        assert result["structuredContent"] == {**self._as_stored(self.draft), "url": self._page(self.draft)}

    def test_lines_replace_every_line(self) -> None:
        """A figure is taken given as a number or as text."""
        lines = [
            {"description": "Development", "quantity": 18.5, "price": "800"},
            {"description": "Travel", "quantity": "1", "price": 120.25},
        ]

        result = self._update(lines=lines, due_date=(TODAY + datetime.timedelta(days=14)).isoformat())

        assert result["isError"] is False, result
        self.draft.refresh_from_db()
        assert [(line.description, line.quantity, line.unit_net_price) for line in self._lines()] == [
            ("Development", D("18.5"), D("800.00")),
            ("Travel", D(1), D("120.25")),
        ]
        assert self.draft.due_date == TODAY + datetime.timedelta(days=14)
        assert result["structuredContent"]["net_total"] == "14920.25"

    def test_a_line_is_in_the_unit_given_or_the_contracts(self) -> None:
        listed = {tool["name"]: tool for tool in self.ask(*modern(protocol.LIST_TOOLS))["result"]["tools"]}
        line = listed["update_invoice_draft"]["inputSchema"]["properties"]["lines"]["items"]
        assert line["properties"]["unit"]["enum"] == ["day", "hour", "month", "item"]
        assert "unit" not in line["required"]

        development = {"description": "Development", "quantity": 18, "price": 800}
        travel = {"description": "Travel", "quantity": 1, "price": 120, "unit": "item"}
        result = self._update(lines=[development, travel])

        assert result["isError"] is False, result
        assert [line.unit for line in self._lines()] == ["day", "item"]
        assert [line["unit"] for line in result["structuredContent"]["lines"]] == ["day", "item"]

        # Given again without a unit, as every line is replaced.
        del travel["unit"]
        self._update(lines=[development, travel])

        assert [line.unit for line in self._lines()] == ["day", "day"]

    def test_a_line_of_a_contract_not_tracked_is_an_item_where_no_unit_is_given(self) -> None:
        """The contract's own unit, none, is no line's."""
        Contract.objects.filter(pk=self.contract.pk).update(unit=TimeUnit.NONE)
        fee = {"description": "Fee", "quantity": 1, "price": 5000}

        assert self._update(lines=[fee])["isError"] is False
        assert [line.unit for line in self._lines()] == ["item"]

        self._refused(self._update(lines=[{**fee, "unit": "none"}]), "line-1-unit: ")
        assert [line.unit for line in self._lines()] == ["item"]

    def test_the_units_are_kept_where_the_lines_are_not_given(self) -> None:
        InvoiceLine.objects.filter(invoice=self.draft).update(unit="item")

        assert self._update(vat_note="Reverse charge")["isError"] is False
        assert [line.unit for line in self._lines()] == ["item"]

    def test_an_invoice_is_saved_with_the_most_lines(self) -> None:
        """As many as the tool's schema states."""
        listed = {tool["name"]: tool for tool in self.ask(*modern(protocol.LIST_TOOLS))["result"]["tools"]}
        assert listed["update_invoice_draft"]["inputSchema"]["properties"]["lines"]["maxItems"] == MAX_LINES

        result = self._update(lines=[{"description": "Hosting", "quantity": 1, "price": 10}] * MAX_LINES)

        assert result["isError"] is False, result
        assert len(self._lines()) == MAX_LINES

    def test_an_invoice_with_more_lines_is_refused(self) -> None:
        """Before any line is read, so what is wrong with them is not listed."""
        result = self._update(lines=[{"description": None, "unit": "hour"}] * (MAX_LINES + 1))

        assert result["isError"] is True
        assert result["content"][0]["text"] == "lines: An invoice can have up to 100 lines.\nNothing was saved."
        assert [line.description for line in self._lines()] == ["Consulting"]

    def test_more_lines_are_refused_with_what_else_is_wrong(self) -> None:
        result = self._update(lines=[{}] * (MAX_LINES + 1), number="")

        assert result["isError"] is True
        refused = result["content"][0]["text"].splitlines()
        assert "lines: An invoice can have up to 100 lines." in refused
        assert any(line.startswith("number: ") for line in refused), refused

    def test_a_figure_given_as_a_small_or_large_float_is_read_in_full(self) -> None:
        """Python would write both in exponent form, which the form does not read as a number."""
        result = self._update(lines=[{"description": "Hosting", "quantity": 0.00005, "price": 1e11}])

        assert result["isError"] is False, result
        assert [(line.quantity, line.unit_net_price) for line in self._lines()] == [
            (D("0.00005"), D("100000000000.00"))
        ]

    def test_fields_the_form_would_not_take_are_each_named_and_nothing_is_saved(self) -> None:
        """In the order the form has them, a line's under its number."""
        result = self._update(
            iban="DE00 0000",
            account_holder="",
            lines=[{"description": "", "quantity": -1, "unit": "week", "price": "12.345"}],
        )

        assert result["isError"] is True
        assert result["content"][0]["text"] == (
            "line-1-description: Enter a description.\n"
            "line-1-quantity: Enter a quantity of 0 or more.\n"
            "line-1-unit: Choose a unit.\n"
            "line-1-price: Price can have at most 2 decimal places.\n"
            "account_holder: Enter the account holder.\n"
            "iban: Enter a valid IBAN.\n"
            "Nothing was saved."
        )
        self.draft.refresh_from_db()
        assert self.draft.account_holder == "Seller"
        assert [line.description for line in self._lines()] == ["Consulting"]

    def test_a_number_already_used_is_refused_under_the_number(self) -> None:
        self._refused(
            self._update(number=self.issued.number), "number: That number is already used.\nNothing was saved."
        )

        self.draft.refresh_from_db()
        assert self.draft.number == f"{YEAR}04-1"

    def test_an_invoice_no_longer_a_draft_is_refused(self) -> None:
        result = self._update(self.issued, vat_note="Late")

        self._refused(result, f"Invoice {self.issued.number} is already issued. Nothing was saved.")
        self.issued.refresh_from_db()
        assert self.issued.vat_note == ""

    def test_a_correction_is_refused(self) -> None:
        """It has a form of its own."""
        Invoice.objects.filter(pk=self.draft.pk).update(corrects=self.issued)

        result = self._update(vat_note="Corrected")

        self._refused(result, f"Invoice {self.draft.number} is a correction, which is edited on its page. Nothing")
        self.draft.refresh_from_db()
        assert self.draft.vat_note == ""

    def test_malformed_arguments_are_returned_to_the_caller(self) -> None:
        """A field the tool does not change is named rather than passed over."""
        cases: list[tuple[dict[str, object], str]] = [
            ({"issue_date": TODAY.isoformat()}, "update_invoice_draft does not take issue_date."),
            (
                {"payment_terms": 30, "vat_rate": "23"},
                "update_invoice_draft does not take payment_terms and vat_rate.",
            ),
            ({"number": 7}, "number must be a string."),
            ({"lines": "Development"}, "lines must be a list of objects"),
            ({"lines": [{"description": "Development", "quantity": True, "price": 1}]}, "must be a number."),
            ({"lines": [{"description": None, "quantity": 1, "price": 1}]}, "must be a string."),
            (
                {"lines": [{"description": "Development", "quantity": 1, "unit": None, "price": 1}]},
                "Each line's unit must be a string.",
            ),
            (
                {
                    "lines": [
                        {"description": "Development", "quantity": 1, "price": 1, "discount": 5},
                        {"description": "Travel", "quantity": 1, "price": 1, "vat_rate": 0, "currency": "EUR"},
                    ]
                },
                "These cannot be set: line 1 discount, line 2 currency and line 2 vat_rate. A line takes description,",
            ),
        ]
        for changes, text in cases:
            self._refused(self.call("update_invoice_draft", {"invoice_id": str(self.draft.id), **changes}), text)

        self._refused(self.call("update_invoice_draft", {}), "invoice_id is required.")
        self.draft.refresh_from_db()
        assert [line.description for line in self._lines()] == ["Consulting"]

    def test_another_accounts_invoice_is_out_of_reach(self) -> None:
        theirs = self._strangers_invoice(4)

        result = self._update(theirs, vat_note="Mine now")

        self._refused(result, "No such invoice.")
        assert theirs.number not in result["content"][0]["text"]
        theirs.refresh_from_db()
        assert theirs.vat_note == ""


class DeleteInvoiceDraftTests(InvoiceWriteTestCase):
    def _delete(self, record: Invoice) -> dict:
        return self.call("delete_invoice_draft", {"invoice_id": str(record.id)})

    def test_a_draft_is_deleted(self) -> None:
        result = self._delete(self.draft)

        assert result["structuredContent"] == {"deleted": {"id": str(self.draft.id), "number": self.draft.number}}
        assert not Invoice.objects.filter(pk=self.draft.pk).exists()

    def test_an_invoice_no_longer_a_draft_is_refused(self) -> None:
        self._refused(self._delete(self.issued), f"Invoice {self.issued.number} is already issued. Nothing was saved.")

        assert Invoice.objects.filter(pk=self.issued.pk).exists()

    def test_a_correction_is_refused(self) -> None:
        Invoice.objects.filter(pk=self.draft.pk).update(corrects=self.issued)

        result = self._delete(self.draft)

        self._refused(result, f"Invoice {self.draft.number} is a correction, which is deleted on its page. Nothing")
        assert Invoice.objects.filter(pk=self.draft.pk).exists()

    def test_another_accounts_invoice_is_out_of_reach(self) -> None:
        theirs = self._strangers_invoice(4)

        result = self._delete(theirs)

        self._refused(result, "No such invoice.")
        assert theirs.number not in result["content"][0]["text"]
        assert Invoice.objects.filter(pk=theirs.pk).exists()


class InvoicePaymentTests(InvoiceWriteTestCase):
    def _record(self, record: Invoice, paid_on: object) -> dict:
        return self.call("record_invoice_payment", {"invoice_id": str(record.id), "paid_on": paid_on})

    def _clear(self, record: Invoice) -> dict:
        return self.call("clear_invoice_payment", {"invoice_id": str(record.id)})

    def test_a_payment_is_recorded_at_the_rate_before_it_and_answered_as_get_invoice(self) -> None:
        """Which gives the exchange difference against the revenue's rate."""
        paid_on = datetime.date(YEAR, 4, 15)
        self._rate(paid_on, "4.2000")

        result = self._record(self.issued, paid_on.isoformat())

        assert result["isError"] is False, result
        self.issued.refresh_from_db()
        assert self.issued.paid_on == paid_on
        assert self.issued.payment_pln == D("42000.00")
        assert result["structuredContent"] == self._as_stored(self.issued)
        assert result["structuredContent"]["conversion"]["exchange_difference"] == "2000.00"

    def test_the_day_already_recorded_keeps_its_conversion_while_nbp_is_down(self) -> None:
        """An outage cannot take away the rate NBP gave for the day, which is not asked for again."""
        paid_on = datetime.date(YEAR, 4, 15)
        self._paid(self.issued, paid_on, "4.2000")

        with patch("wad.invoicing.nbp.convert", side_effect=nbp.RateUnreachableError("NBP is down")):
            result = self._record(self.issued, paid_on.isoformat())

        assert result["isError"] is False, result
        self.issued.refresh_from_db()
        assert self.issued.payment_pln == D("42000.00")
        assert self.issued.payment_rate == D("4.2000")

    def test_the_day_already_recorded_is_converted_again_at_the_total_it_comes_to_now(self) -> None:
        """Which mends a conversion of a total since moved, as a correction issued mid-lookup leaves one."""
        paid_on = datetime.date(YEAR, 4, 15)
        self._paid(self.issued, paid_on, "4.2000")
        InvoiceLine.objects.filter(invoice=self.issued).update(quantity=D(11))

        result = self._record(self.issued, paid_on.isoformat())

        assert result["isError"] is False, result
        self.issued.refresh_from_db()
        assert self.issued.payment_pln == D("46200.00")

    def test_a_payment_is_cleared_and_clearing_none_leaves_it_as_it_is(self) -> None:
        self._paid(self.issued, datetime.date(YEAR, 4, 15), "4.2000")

        for _ in range(2):
            result = self._clear(self.issued)

            assert result["isError"] is False, result
            self.issued.refresh_from_db()
            assert self.issued.paid_on is None
            assert self.issued.payment_pln is None

    def test_a_document_that_takes_no_payment_is_refused(self) -> None:
        """A draft, a correction, and an invoice whose revenue is not counted in PLN."""
        paid_on = datetime.date(YEAR, 4, 15).isoformat()
        self._refused(self._record(self.draft, paid_on), f"Invoice {self.draft.number} is a draft. Nothing was saved.")
        self._refused(self._clear(self.draft), f"Invoice {self.draft.number} is a draft. Nothing was saved.")

        Invoice.objects.filter(pk=self.draft.pk).update(corrects=self.issued, state=Invoice.State.ISSUED)
        self._refused(self._record(self.draft, paid_on), f"corrects {self.issued.number}, so record the payment")

        Invoice.objects.filter(pk=self.issued.pk).update(seller_country="NL")
        self._refused(self._record(self.issued, paid_on), "not counted in PLN, so no rate applies to it.")

        assert not Invoice.objects.filter(paid_on__isnull=False).exists()

    def test_a_day_the_money_cannot_have_landed_on_is_refused(self) -> None:
        """Still to come, before the revenue arose, or not a day at all."""
        tomorrow = TODAY + datetime.timedelta(days=1)
        self._refused(self._record(self.issued, tomorrow.isoformat()), "Enter a date up to today. Nothing was saved.")

        early = last_day(3) - datetime.timedelta(days=1)
        self._refused(
            self._record(self.issued, early.isoformat()),
            f"Enter a date from {last_day(3):%-d %B %Y} to today. Nothing was saved.",
        )

        # Issued before its month was over: the day it was issued is the first.
        Invoice.objects.filter(pk=self.issued.pk).update(period_end=tomorrow)
        before_issue = self.issued.issue_date - datetime.timedelta(days=1)
        self._refused(
            self._record(self.issued, before_issue.isoformat()),
            f"Enter a date from {self.issued.issue_date:%-d %B %Y} to today. Nothing was saved.",
        )
        Invoice.objects.filter(pk=self.issued.pk).update(period_end=last_day(3))

        for paid_on in (None, "15 April", 20260415):
            self._refused(self._record(self.issued, paid_on), "paid_on must be a date written as YYYY-MM-DD.")

        self.issued.refresh_from_db()
        assert self.issued.paid_on is None

    def test_a_failure_after_the_payment_is_cleared_leaves_it_recorded(self) -> None:
        """The tool runs in a transaction, which the failure rolls back; the failure is logged."""
        paid_on = datetime.date(YEAR, 4, 15)
        self._paid(self.issued, paid_on, "4.2000")

        with (
            patch.object(tools, "get_invoice", side_effect=RuntimeError("answer failed")),
            self.assertLogs("wad.mcp.protocol", level="ERROR") as logged,
        ):
            result = self._clear(self.issued)

        self._refused(result, "The clear_invoice_payment tool failed.")
        assert "The clear_invoice_payment tool failed" in logged.output[0]
        self.issued.refresh_from_db()
        assert self.issued.paid_on == paid_on

    def test_another_accounts_invoice_is_out_of_reach(self) -> None:
        theirs = self._strangers_invoice(3)
        Invoice.objects.filter(pk=theirs.pk).update(state=Invoice.State.ISSUED)

        for result in (self._record(theirs, datetime.date(YEAR, 4, 15).isoformat()), self._clear(theirs)):
            self._refused(result, "No such invoice.")
            assert theirs.number not in result["content"][0]["text"]

        theirs.refresh_from_db()
        assert theirs.paid_on is None


class PurchaseToolTests(CallerMixin, TaxpayerTestCase):
    """list_purchases and the three tools that change purchases, for an active VAT payer."""

    PURCHASE: ClassVar = {
        "supplier_name": "Cloud Inc.",
        "supplier_country": "US",
        "invoice_number": "INV-1",
        "invoice_date": "2026-03-02",
        "service_end": "2026-03-31",
        "amount": 100.5,
        "currency": "PLN",
        "deduct": True,
    }

    def setUp(self) -> None:
        super().setUp()
        self.authorise(can_write=True)
        Seller.objects.filter(pk=self.seller.pk).update(
            business_started_on=datetime.date(2025, 1, 1), vat_registered_from=datetime.date(2026, 2, 1)
        )

    def _create(self, **changed: object) -> dict:
        return self.call("create_purchase", {"seller_id": str(self.seller.id), **self.PURCHASE, **changed})

    def _refused(self, result: dict, text: str) -> None:
        assert result["isError"] is True, result
        assert text in result["content"][0]["text"]

    def test_a_purchase_is_added_changed_listed_and_deleted(self) -> None:
        created = self._create()["structuredContent"]
        assert (created["tax_point"], created["vat"], created["pdf"]) == ("2026-03-31", "23.12", None)

        changed = self.found("update_purchase", {"purchase_id": created["id"], "amount": "200", "deduct": False})
        assert (changed["amount_pln"], changed["deduct"], changed["supplier_name"]) == ("200.00", False, "Cloud Inc.")

        listed = self.found("list_purchases", {"seller_id": str(self.seller.id), "year": 2026})
        assert (changed.pop("same_invoice_ids"), changed.pop("filed_months_changed")) == ([], [])
        assert listed["purchases"] == [changed]

        deleted = self.found("delete_purchase", {"purchase_id": created["id"]})
        assert deleted == {"deleted": {"id": created["id"], "invoice_number": "INV-1"}, "filed_months_changed": []}
        assert not Purchase.objects.exists()

    def test_a_filed_month_a_change_reaches_is_named(self) -> None:
        VatReturn.objects.create(
            seller=self.seller,
            year=2026,
            month=3,
            state=VatReturn.State.FILED,
            filed_on=datetime.date(2026, 4, 20),
            to_pay=0,
            carried_in=0,
            carried_over=0,
        )
        march = ["2026-03-01"]

        created = self.found("create_purchase", {"seller_id": str(self.seller.id), **self.PURCHASE})
        assert created["filed_months_changed"] == march
        purchase = {"purchase_id": created["id"]}
        assert self.found("update_purchase", {**purchase, "amount": "200"})["filed_months_changed"] == march
        assert self.found("update_purchase", {**purchase, "description": "Hosting"})["filed_months_changed"] == []
        assert self.found("delete_purchase", purchase)["filed_months_changed"] == march

    # What an invoice from Poland is entered with: 23% on 1000.00.
    POLISH: ClassVar = {
        "supplier_name": "Biuro Lipowa sp. z o.o.",
        "supplier_country": "PL",
        "supplier_vat_number": "5261040828",
        "amount": 1230,
        "net": 1000,
        "vat_charged": 230,
    }

    def test_a_purchase_from_poland_is_added_and_changed(self) -> None:
        number = "5261040828-20260402-010080DD2B5E-26"
        created = self._create(**self.POLISH, car=True, fixed_asset=True, ksef_number=number)["structuredContent"]

        stated = {
            "tax_point": "2026-03-31",
            "vat_month": "2026-04-01",
            "deducted_in": None,
            "ksef_number": number,
            "net": "1000.00",
            "vat_charged": "230.00",
            "net_pln": "1000.00",
            "vat_charged_pln": "230.00",
            "amount_pln": "1230.00",
            "vat": None,
            "deduct": True,
            "car": True,
            "fixed_asset": True,
        }
        assert {name: created[name] for name in stated} == stated

        changed = self.found(
            "update_purchase", {"purchase_id": created["id"], "car": False, "deducted_in": "2026-06", "net": 999.99}
        )
        assert (changed["car"], changed["fixed_asset"], changed["deducted_in"]) == (False, True, "2026-06-01")
        assert (changed["vat_month"], changed["net_pln"]) == ("2026-06-01", "999.99")

        listed = self.found("list_purchases", {"seller_id": str(self.seller.id), "year": 2026})["purchases"]
        assert [each["id"] for each in listed] == [created["id"]]

    def test_a_new_vat_or_currency_needs_the_vat_in_pln_again(self) -> None:
        """The one stored is of the VAT and the currency it was entered with."""
        created = self._create(**self.POLISH)["structuredContent"]
        self.publisher.add_rate("EUR", datetime.date(2026, 3, 30), "4.2000")

        def update(**fields: object) -> dict:
            return self.call("update_purchase", {"purchase_id": created["id"], **fields})

        self._refused(update(currency="EUR"), "vat_charged_pln: Enter the VAT in PLN.")
        assert Purchase.objects.get().currency == "PLN"

        assert update(currency="EUR", vat_charged_pln=966)["structuredContent"]["vat_charged_pln"] == "966.00"
        self._refused(update(vat_charged=229), "vat_charged_pln: Enter the VAT in PLN.")
        # Sent again as they are, they change nothing.
        unchanged = update(currency="eur", vat_charged=230, description="Desk")["structuredContent"]
        assert (unchanged["description"], unchanged["vat_charged_pln"]) == ("Desk", "966.00")

    def test_a_correction_from_poland_is_negative(self) -> None:
        created = self._create(**{**self.POLISH, "amount": "-123", "net": -100, "vat_charged": -23.0})

        assert created["structuredContent"]["vat_charged_pln"] == "-23.00"

    def test_unusual_amounts_are_saved_once_confirmed(self) -> None:
        self.publisher.add_rate("EUR", datetime.date(2026, 2, 27), "4.2000")
        euro = {**self.POLISH, "currency": "EUR"}
        asked = "amounts_confirmed: At NBP's rate, the VAT is about PLN 966.00. Check the amounts, or confirm them."

        self._refused(self._create(**euro, vat_charged_pln=9660), asked)
        self._refused(self._create(**euro, vat_charged_pln=9660, amounts_confirmed=False), asked)
        created = self._create(**euro, vat_charged_pln=9660, amounts_confirmed=True)["structuredContent"]
        assert created["vat_charged_pln"] == "9660.00"

        def update(**fields: object) -> dict:
            return self.call("update_purchase", {"purchase_id": created["id"], **fields})

        assert update(description="Desk")["structuredContent"]["description"] == "Desk"
        self._refused(update(vat_charged_pln=96600), asked)
        # A new VAT is not checked by the old one in PLN.
        result = update(vat_charged=23)
        self._refused(result, "vat_charged_pln: Enter the VAT in PLN.")
        assert "amounts_confirmed" not in result["content"][0]["text"]

    def test_a_purchase_from_poland_without_its_vat_is_refused_by_field(self) -> None:
        result = self._create(**{**self.POLISH, "net": "", "vat_charged": 0, "supplier_vat_number": "123"})

        for message in ("supplier_vat_number: ", "net: Enter the net amount.", "vat_charged: Enter an amount other"):
            self._refused(result, message)
        assert not Purchase.objects.exists()

    def test_a_purchase_says_its_payment_date_is_missing_until_it_is_given(self) -> None:
        created = self._create()["structuredContent"]
        assert created["payment_date_missing"] is True

        changed = self.found("update_purchase", {"purchase_id": created["id"], "paid_on": "2026-03-02"})
        assert (changed["payment_date_missing"], changed["tax_point"]) == (False, "2026-03-02")

        listed = self.found("list_purchases", {"seller_id": str(self.seller.id), "year": 2026})
        assert listed["purchases"][0]["payment_date_missing"] is False

    def test_a_purchase_names_the_others_its_invoice_is_on(self) -> None:
        first = self._create()["structuredContent"]
        second = self._create(service_end="2026-04-30")["structuredContent"]

        assert (first["same_invoice_ids"], second["same_invoice_ids"]) == ([], [first["id"]])

    def _vat(self, tool: str, number: int = 3, **extra: object) -> dict:
        arguments = {"seller_id": str(self.seller.id), "year": 2026, "month": number, "kind": "vat", **extra}

        return self.call(tool, arguments)

    def test_the_vat_is_recorded_at_what_is_left_to_pay_and_taken_off(self) -> None:
        Seller.objects.filter(pk=self.seller.pk).update(vat_registered_from=datetime.date(2026, 3, 1))
        self._create(deduct=False)

        paid = self._vat("record_tax_payment", paid_on="2026-04-20")
        stated = paid["structuredContent"]
        month = self.found("get_month", {"seller_id": str(self.seller.id), "year": 2026, "month": 3})
        assert stated == {**month, "ryczalt_paid_total_cleared": False}
        assert (stated["vat_to_pay"], stated["vat_paid"], stated["vat_left_to_pay"]) == ("23", "23.00", "0.00")
        assert stated["vat_paid_on"] == "2026-04-20"
        [payment] = self.found("list_payments", {"seller_id": str(self.seller.id), "year": 2026})["vat"]
        assert (payment["covers"], payment["amount"]) == ("2026-03-01", "23.00")
        self._refused(self._vat("record_tax_payment", paid_on="2026-04-21"), "VAT for March already paid")

        removed = self._vat("remove_tax_payment")["structuredContent"]
        assert (removed["vat_paid"], removed["vat_paid_on"], removed["vat_left_to_pay"]) == ("0.00", None, "23.00")
        assert not self.seller.vat_payments.exists()

        self._refused(
            self._vat("record_tax_payment", paid_on="2026-04-20", amount=0), f"amount: {tax_payments.AMOUNT_REFUSED}"
        )
        part = self._vat("record_tax_payment", paid_on="2026-04-20", amount=20)["structuredContent"]
        assert (part["vat_paid"], part["vat_left_to_pay"]) == ("20.00", "3.00")
        self._refused(
            self._vat("record_tax_payment", paid_on="2026-04-20", amount=20), "this payment is already recorded"
        )
        assert self.seller.vat_payments.count() == 1

    def test_vat_not_kept_here_takes_no_payment(self) -> None:
        self._refused(self._vat("record_tax_payment", 1, paid_on="2026-04-20"), "has no JPK_V7M for 01/2026 here.")
        self._refused(self._vat("remove_tax_payment", 1), "has no JPK_V7M for 01/2026 here.")

        Seller.objects.filter(pk=self.seller.pk).update(vat_registered_from=None)
        self._refused(self._vat("record_tax_payment", paid_on="2026-04-20"), "is not an active VAT payer")

    def test_listing_asks_nbp_nothing_and_changes_nothing(self) -> None:
        """A purchase without a PLN amount is listed as it is stored: a token that may only read lists them."""
        created = self._create()["structuredContent"]
        Purchase.objects.filter(pk=created["id"]).update(currency="EUR", amount_pln=None)
        before = len(self.publisher.requests)

        (listed,) = self.found("list_purchases", {"seller_id": str(self.seller.id), "year": 2026})["purchases"]

        assert (listed["amount_pln"], listed["vat"]) == (None, None)
        assert Purchase.objects.get().amount_pln is None
        assert len(self.publisher.requests) == before

    def test_a_purchase_that_is_not_there(self) -> None:
        unknown = {"purchase_id": str(uuid.uuid4())}

        for tool in ("update_purchase", "delete_purchase"):
            with self.subTest(tool=tool):
                self._refused(self.call(tool, unknown), "No such purchase.")

    def test_what_the_form_refuses_is_refused_by_field(self) -> None:
        result = self._create(supplier_country="DE", amount=-1)

        self._refused(result, "supplier_vat_number: Enter the supplier's VAT number.")
        self._refused(result, "amount: Credit notes aren't covered.\nNothing was saved.")
        assert not Purchase.objects.exists()

    def test_a_field_of_the_wrong_kind_or_unknown_is_refused(self) -> None:
        self._refused(self._create(deduct="yes"), "deduct must be true or false.")
        self._refused(self._create(car="yes"), "car must be true or false.")
        self._refused(self._create(**{**self.POLISH, "net": True}), "net must be a number.")
        self._refused(self._create(rate="4.2"), "create_purchase does not take rate.")

    def test_a_seller_not_registered_is_refused(self) -> None:
        Seller.objects.filter(pk=self.seller.pk).update(vat_registered_from=None)

        self._refused(self._create(), "is not an active VAT payer.")


class TaxPaymentWriteTests(CallerMixin, PageTestCase):
    """record_tax_payment and remove_tax_payment, against a year with its bases entered and March's
    invoice issued."""

    def setUp(self) -> None:
        super().setUp()
        self.authorise(can_write=True)
        self._issued(3)

    def _pay(self, number: object, kind: object, paid_on: object, **extra: object) -> dict:
        arguments = {
            "seller_id": str(self.seller.id),
            "year": YEAR,
            "month": number,
            "kind": kind,
            "paid_on": paid_on,
            **extra,
        }

        return self.call("record_tax_payment", arguments)

    def _remove_payment(self, number: int, kind: object) -> dict:
        arguments = {"seller_id": str(self.seller.id), "year": YEAR, "month": number, "kind": kind}

        return self.call("remove_tax_payment", arguments)

    def _get_month(self, number: int) -> dict:
        return self.found("get_month", {"seller_id": str(self.seller.id), "year": YEAR, "month": number})

    def _refused(self, result: dict, text: str) -> None:
        assert result["isError"] is True, result
        assert text in result["content"][0]["text"]

    def _join_in_july(self) -> None:
        """Move the seller's first month here to July, so the months before it were handled elsewhere."""
        self.seller.first_month = month(7)
        self.seller.save()

    def test_the_ryczalt_is_recorded_at_its_figure_and_answered_as_get_month_states_it(self) -> None:
        result = self._pay(3, "ryczalt", datetime.date(YEAR, 4, 15).isoformat())

        assert result["isError"] is False, result
        payment = TaxPayment.objects.get()
        assert (payment.covers, payment.paid_on, payment.amount) == (month(3), datetime.date(YEAR, 4, 15), D(4800))
        assert result["structuredContent"] == {**self._get_month(3), "ryczalt_paid_total_cleared": False}
        ryczalt = result["structuredContent"]["obligations"][0]
        assert (ryczalt["kind"], ryczalt["paid_on"]) == ("ryczalt", f"{YEAR}-04-15")

    def test_zus_is_recorded_split_as_the_page_splits_it(self) -> None:
        result = self._pay(3, "skladki", datetime.date(YEAR, 4, 18).isoformat())

        assert result["isError"] is False, result
        contribution = ContributionPayment.objects.get()
        assert (contribution.covers, contribution.paid_on) == (month(3), datetime.date(YEAR, 4, 18))
        assert (contribution.social, contribution.funds, contribution.health) == (INSURANCES, FUNDS, LOWER_AMOUNT)
        assert not TaxPayment.objects.exists()

    def test_a_transfer_already_recorded_is_refused_and_keeps_its_day(self) -> None:
        self._pay(3, "ryczalt", datetime.date(YEAR, 4, 15).isoformat())

        result = self._pay(3, "ryczalt", datetime.date(YEAR, 4, 16).isoformat())

        self._refused(result, "Not recorded: ryczałt for March already paid. Nothing was saved.")
        assert TaxPayment.objects.get().paid_on == datetime.date(YEAR, 4, 15)

    def test_a_transfer_with_no_figure_is_refused(self) -> None:
        """No revenue is no ryczałt, and no wages entered is no składki."""
        self._refused(
            self._pay(5, "ryczalt", datetime.date(YEAR, 6, 1).isoformat()),
            "Not recorded: no ryczałt due for May. Nothing was saved.",
        )

        SocialContributionYear.objects.all().delete()
        self._refused(
            self._pay(3, "skladki", datetime.date(YEAR, 4, 18).isoformat()),
            "Not recorded: no składki due for March. Nothing was saved.",
        )

        assert not TaxPayment.objects.exists()
        assert not ContributionPayment.objects.exists()

    def test_a_day_outside_the_month_to_today_is_refused(self) -> None:
        """Before the month began, or still to come, as the page refuses it; or not a day at all."""
        for paid_on in (datetime.date(YEAR, 2, 28), TODAY + datetime.timedelta(days=1)):
            self._refused(
                self._pay(3, "ryczalt", paid_on.isoformat()),
                f"paid_on: Enter a date from 1 March {YEAR} to today. Nothing was saved.",
            )

        for paid_on in (None, "15 April", 20260415):
            self._refused(self._pay(3, "ryczalt", paid_on), "paid_on must be a date written as YYYY-MM-DD.")

        assert not TaxPayment.objects.exists()

    @today_is(datetime.date(YEAR + 1, 7, 1))
    def test_a_ryczalt_paid_after_the_pit_28_was_filed_is_refused(self) -> None:
        """It pays what the return left, which is recorded in the app. One paid by that day is the
        month's, and the skladki, which are not the return's, take any day."""
        filed_on = datetime.date(YEAR + 1, 4, 1)
        TaxReturn.objects.create(seller=self.seller, year=YEAR, state=TaxReturn.State.FILED, filed_on=filed_on)
        after = (filed_on + datetime.timedelta(days=1)).isoformat()

        stated = self._get_month(3)
        assert [each["settled_in_return"] for each in stated["obligations"]] == [True, False]
        assert stated["is_settled"] is False

        self._refused(
            self._pay(3, "ryczalt", after),
            f"paid_on: PIT-28 for {YEAR} was filed on 1 April {YEAR + 1}. "
            "Record a later payment under PIT-28 on the year's Overview. Nothing was saved.",
        )
        assert not TaxPayment.objects.exists()

        assert self._pay(3, "skladki", after)["isError"] is False
        assert self._get_month(3)["is_settled"] is True
        assert self._pay(3, "ryczalt", filed_on.isoformat())["isError"] is False
        assert TaxPayment.objects.get().paid_on == filed_on
        assert self._get_month(3)["obligations"][0]["settled_in_return"] is False

    def test_an_amount_is_refused_where_the_month_records_its_own_figure(self) -> None:
        """After the month's own refusals, so a transfer already paid says so first."""
        paid_on = datetime.date(YEAR, 4, 15).isoformat()

        result = self._pay(3, "ryczalt", paid_on, amount="1.00")

        assert result["content"][0]["text"] == f"amount: {tax_payments.AMOUNT_UNASKED} Nothing was saved."
        assert not TaxPayment.objects.exists()

        self._pay(3, "ryczalt", paid_on)
        self._refused(self._pay(3, "ryczalt", paid_on, amount="1.00"), "Not recorded: ryczałt for March already paid.")

    def test_a_total_in_ryczalt_paid_cleared_by_a_months_ryczalt_is_said_to_be(self) -> None:
        """A payment recorded while the month was kept here, taken off once it is handled elsewhere:
        the total stored left it out."""
        self._pay(3, "ryczalt", datetime.date(YEAR, 4, 15).isoformat())
        self._join_in_july()
        Seller.objects.filter(pk=self.seller.pk).update(earlier_ryczalt_paid=D("9600.00"))

        assert self._remove_payment(3, "ryczalt")["structuredContent"]["ryczalt_paid_total_cleared"] is True
        assert self._remove_payment(3, "ryczalt")["structuredContent"]["ryczalt_paid_total_cleared"] is False
        self.seller.refresh_from_db()
        assert self.seller.earlier_ryczalt_paid is None

    def test_the_ryczalt_of_a_month_handled_elsewhere_is_refused_while_ryczalt_paid_takes_it(self) -> None:
        self._join_in_july()

        result = self._pay(3, "ryczalt", datetime.date(YEAR, 4, 15).isoformat(), amount="4800.00")

        self._refused(result, f"{tax_payments.RYCZALT_ELSEWHERE} Nothing was saved.")
        assert not TaxPayment.objects.exists()

    def test_zus_of_a_month_handled_elsewhere_takes_the_amount_paid_once_its_dra_is_entered(self) -> None:
        """Divided by what the DRA declared, as ZUS divides it; without the DRA's figure there is
        nothing to divide by."""
        self._join_in_july()
        paid_on = datetime.date(YEAR, 4, 18).isoformat()

        self._refused(
            self._pay(3, "skladki", paid_on, amount="2288.29"),
            f"{feedback.not_done('recorded', obligations.UNDECLARED)} Nothing was saved.",
        )
        ContributionDeclaration.objects.create(seller=self.seller, month=month(3), health=D("500.00"))
        self._refused(self._pay(3, "skladki", paid_on), f"amount: {tax_payments.AMOUNT_REFUSED}")

        result = self._pay(3, "skladki", paid_on, amount="2288.29")

        assert result["isError"] is False, result
        contribution = ContributionPayment.objects.get()
        assert (contribution.social, contribution.funds, contribution.health) == (INSURANCES, FUNDS, D("500.00"))
        assert result["structuredContent"]["handled_elsewhere"] is True

    def test_a_payment_is_removed_and_removing_none_leaves_the_month_as_it_is(self) -> None:
        for kind in ("ryczalt", "skladki"):
            self._pay(3, kind, datetime.date(YEAR, 4, 15).isoformat())

        for _ in range(2):
            result = self._remove_payment(3, "ryczalt")

            assert result["isError"] is False, result
            assert not TaxPayment.objects.exists()
            assert result["structuredContent"] == {**self._get_month(3), "ryczalt_paid_total_cleared": False}
            assert result["structuredContent"]["obligations"][0]["paid_on"] is None

        assert ContributionPayment.objects.count() == 1
        self._remove_payment(3, "skladki")
        assert not ContributionPayment.objects.exists()

    def test_malformed_arguments_are_returned_to_the_caller(self) -> None:
        paid_on = datetime.date(YEAR, 4, 15).isoformat()
        for kind in ("zus", "", None, ["skladki"]):
            self._refused(self._pay(3, kind, paid_on), "kind must be ryczalt, skladki or vat.")
            self._refused(self._remove_payment(3, kind), "kind must be ryczalt, skladki or vat.")

        for number in (0, 13, "3"):
            self._refused(self._pay(number, "ryczalt", paid_on), "month is required")

        arguments = {"seller_id": str(self.seller.id), "month": 3, "kind": "ryczalt", "paid_on": paid_on}
        self._refused(self.call("record_tax_payment", arguments), "year is required.")
        del arguments["paid_on"]
        self._refused(self.call("remove_tax_payment", arguments), "year is required.")

        assert not TaxPayment.objects.exists()

    def test_a_month_the_year_does_not_have_is_refused(self) -> None:
        """A month before the business started has no obligations to record or remove."""
        self.seller.business_started_on = datetime.date(YEAR, 9, 1)
        self.seller.save()
        outside = f"{self.seller.name} has no obligations in 03/{YEAR}."

        self._refused(self._pay(3, "ryczalt", datetime.date(YEAR, 4, 15).isoformat()), outside)
        self._refused(self._remove_payment(3, "ryczalt"), outside)

    def test_a_seller_with_taxes_off_is_refused(self) -> None:
        Seller.objects.filter(pk=self.seller.pk).update(taxes_enabled=False)

        self._refused(self._pay(3, "ryczalt", datetime.date(YEAR, 4, 15).isoformat()), "taxes switched off")
        self._refused(self._remove_payment(3, "ryczalt"), "taxes switched off")

        assert not TaxPayment.objects.exists()

    def test_another_accounts_seller_is_out_of_reach(self) -> None:
        stranger = User.objects.create_user(username="stranger")
        theirs = Seller.objects.create(user=stranger, name="Not yours", country="PL", taxes_enabled=True)
        TaxPayment.objects.create(seller=theirs, covers=month(3), paid_on=datetime.date(YEAR, 4, 15), amount=D(100))
        arguments = {"seller_id": str(theirs.id), "year": YEAR, "month": 3, "kind": "ryczalt"}

        for name, given in (
            ("record_tax_payment", {**arguments, "month": 4, "paid_on": datetime.date(YEAR, 5, 15).isoformat()}),
            ("remove_tax_payment", arguments),
        ):
            result = self.call(name, given)

            self._refused(result, "No such seller.")
            assert theirs.name not in result["content"][0]["text"]

        assert list(TaxPayment.objects.values_list("seller", flat=True)) == [theirs.pk]
