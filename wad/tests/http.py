from __future__ import annotations

import contextlib
import datetime
import io
import json
from typing import TYPE_CHECKING, NoReturn
from unittest import mock

import httpx
import requests

from wad.fakes import vies as fake_vies

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

HOLIDAY_API = "date.nager.at"
NBP_API = "api.nbp.pl"
CEIDG_API = "dane.biznes.gov.pl"
VIES_API = "ec.europa.eu"


def holiday_entry(
    date: datetime.date,
    name: str = "Public holiday",
    regions: tuple[str, ...] = (),
    types: tuple[str, ...] = ("Public",),
) -> dict[str, object]:
    """A holiday as the holiday API lists it: of the whole country, or of `regions` alone."""
    return {
        "date": date.isoformat(),
        "localName": name,
        "global": not regions,
        "counties": list(regions) or None,
        "types": list(types),
    }


class Publisher:
    """Stands in for every server the application talks to.

    One router for all of them, so a test that needs a holiday and a test that needs a
    schema arrange themselves the same way, and a request nobody arranged for is refused
    rather than quietly leaving the machine.

    Registering is done per test: `add_holiday`, `add_rate` and the rest describe what
    the third party says. Nothing serves a schema unless a test publishes one, because the
    application checks its documents against the copies it keeps and asks nobody for them.
    VIES alone answers unarranged, as the fake VIES does (`wad/fakes/vies.py`), since every
    save of a buyer in another member state asks it.
    """

    def __init__(self) -> None:
        self._holidays: dict[tuple[str, int], list[dict[str, object]]] = {}
        self._malformed: dict[tuple[str, int], object] = {}
        self._refused_years: set[int] = set()
        self._bad_requests: set[tuple[str, int]] = set()
        self._documents: dict[str, bytes] = {}
        self._rates: dict[tuple[str, datetime.date], object] = {}
        self._businesses: dict[str, object] = {}
        self._ceidg_status: int | None = None
        self._vies_answer: tuple[int, object] | None = None
        self._unreachable: set[str] = set()
        self._failing: dict[str, int] = {}
        self._hosts: dict[str, Callable[[httpx.Request], httpx.Response]] = {}
        self.requests: list[httpx.Request] = []

    def add_holiday(
        self,
        country: str,
        date: datetime.date,
        name: str = "Public holiday",
        regions: tuple[str, ...] = (),
        types: tuple[str, ...] = ("Public",),
    ) -> None:
        """Register a holiday for the holiday API to report, as `holiday_entry` describes it."""
        self._holidays.setdefault((country, date.year), []).append(holiday_entry(date, name, regions, types))

    def add_country_year(self, country: str, year: int) -> None:
        """Register a country-year the API knows about but has no holidays for."""
        self._holidays.setdefault((country, year), [])

    def refuses_years(self, *years: int) -> None:
        """Have the holiday API refuse these years and no others, for every country, as it does those
        past the last it covers."""
        self._refused_years = set(years)

    def answers_bad_request(self, country: str, year: int) -> None:
        """Have the holiday API answer a country-year with a 400 that does not say the year is at fault."""
        self._bad_requests.add((country, year))

    def answers_with(self, country: str, year: int, payload: object) -> None:
        """Have the holiday API answer with something of the test's choosing.

        For payloads a well-behaved API would not send, which is the case the parsing has
        to survive without storing anything it cannot account for.
        """
        self._malformed[(country, year)] = payload

    def publish(self, url: str, body: bytes) -> None:
        """Register a document a publisher serves at url, for the check of the stored schemas."""
        self._documents[url] = body

    def add_rate(self, currency: str, date: datetime.date, mid: str, table: str = "1/A/NBP/2026") -> None:
        """Register the table A rate NBP reports for a currency on one date.

        A date with no rate registered answers 404, which is what NBP itself answers for a
        weekend or a public holiday, so a test describes the working days by registering
        them.

        The rate is written as text and served as text, so what the application parses is
        the digits the test wrote rather than whatever a float made of them on the way
        through.
        """
        self._rates[(currency.upper(), date)] = (
            f'{{"table":"A","currency":"{currency.lower()}","code":"{currency.upper()}",'
            f'"rates":[{{"no":"{table}","effectiveDate":"{date.isoformat()}","mid":{mid}}}]}}'
        )

    def add_business(self, nip: str, *entries: dict) -> None:
        """Register the entries CEIDG holds under a NIP, in the order it lists them. A NIP with
        none registered answers 204, as CEIDG answers a NIP it holds nothing under. CEIDG has no test
        service, so the tests' entries are shaped as its live answers were."""
        self._businesses[nip] = list(entries)

    def lists_for(self, nip: str, firma: object) -> None:
        """Have CEIDG answer a NIP with `firma` as given, for an answer a well-behaved register would
        not send."""
        self._businesses[nip] = firma

    def ceidg_answers(self, status: int) -> None:
        """Have CEIDG answer every lookup with this status and no entries, as it refuses a key or a caller."""
        self._ceidg_status = status

    def vies_answers(self, status: int, body: object) -> None:
        """Have VIES answer every check with this status and JSON body, for an error or an answer the
        fake VIES, which otherwise answers here, does not give."""
        self._vies_answer = (status, body)

    def serves(self, host: str, handler: Callable[[httpx.Request], httpx.Response]) -> None:
        """Have every request to a host answered by `handler`, for a host whose answers a stand-in of
        its own describes (an add-on's sources)."""
        self._hosts[host] = handler

    def unreachable(self, host: str) -> None:
        """Take a host off the air, which is the one thing a live server cannot be asked for."""
        self._unreachable.add(host)

    def fails(self, host: str, times: int) -> None:
        """Have a host answer its next requests with a server error, as one that is up fails now and then."""
        self._failing[host] = times

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)

        if self._failing.get(request.url.host, 0) > 0:
            self._failing[request.url.host] -= 1
            return httpx.Response(500, request=request)

        if request.url.host in self._unreachable:
            message = f"No route to {request.url.host}."
            raise httpx.ConnectError(message)

        services = {
            HOLIDAY_API: self._holiday,
            NBP_API: self._rate,
            CEIDG_API: self._business,
            VIES_API: self._vies,
        }
        if request.url.host in services:
            return services[request.url.host](request)

        if request.url.host in self._hosts:
            return self._hosts[request.url.host](request)

        if str(request.url) in self._documents:
            return httpx.Response(200, content=self._documents[str(request.url)], request=request)

        message = f"Nothing stands in for {request.url} in this test."
        raise httpx.ConnectError(message)

    def send(self, request: requests.PreparedRequest, **_kwargs: object) -> requests.Response:
        """Answer a request made through requests, as allauth asks for an AI assistant's document, as
        `handle` answers one made through httpx."""
        try:
            answer = self.handle(
                httpx.Request(
                    str(request.method),
                    str(request.url),
                    headers={name: str(value) for name, value in request.headers.items()},
                )
            )
        except httpx.ConnectError as error:
            raise requests.ConnectionError(str(error)) from error

        response = requests.Response()
        response.status_code = answer.status_code
        response.headers.update(answer.headers)
        response.raw = io.BytesIO(answer.content)
        response.url = str(request.url)

        return response

    def _rate(self, request: httpx.Request) -> httpx.Response:
        currency, date = request.url.path.rstrip("/").split("/")[-2:]
        body = self._rates.get((currency.upper(), datetime.date.fromisoformat(date)))
        if body is None:
            return httpx.Response(404, request=request)

        return httpx.Response(
            200,
            content=str(body).encode(),
            headers={"content-type": "application/json"},
            request=request,
        )

    def _business(self, request: httpx.Request) -> httpx.Response:
        if self._ceidg_status is not None:
            return httpx.Response(self._ceidg_status, request=request)

        nip = request.url.params.get("nip", "")
        if nip not in self._businesses:
            return httpx.Response(204, request=request)

        return httpx.Response(200, json={"firma": self._businesses[nip]}, request=request)

    def _vies(self, request: httpx.Request) -> httpx.Response:
        if self._vies_answer is None:
            return fake_vies.handle(request)

        status, body = self._vies_answer
        return httpx.Response(status, json=body, request=request)

    def _holiday(self, request: httpx.Request) -> httpx.Response:
        year, country = request.url.path.rstrip("/").split("/")[-2:]
        wanted = (country, int(year))

        if int(year) in self._refused_years:
            errors = {"year": [f"The specified year '{year}' is not supported."]}
            return httpx.Response(400, json={"status": 400, "errors": errors}, request=request)

        if wanted in self._bad_requests:
            errors = "Invalid country code for the requested year."
            return httpx.Response(400, json={"status": 400, "errors": errors}, request=request)

        if wanted in self._malformed:
            known = self._malformed[wanted]
        elif wanted in self._holidays:
            known = self._holidays[wanted]
        else:
            return httpx.Response(404, request=request)

        return httpx.Response(
            200,
            content=json.dumps(known).encode(),
            headers={"content-type": "application/json"},
            request=request,
        )


@contextlib.contextmanager
def serving[P: Publisher](publisher: P) -> Generator[P]:
    """Put the stand-in where the application's outbound requests go.

    The application builds its own httpx clients, so the transport is replaced rather than
    passed in. What arrives at it is a real request built by real client code, and what
    comes back is a real response: only the wire is missing.
    """
    with (
        mock.patch("httpx.HTTPTransport.handle_request", side_effect=publisher.handle),
        mock.patch("requests.adapters.HTTPAdapter.send", side_effect=publisher.send),
    ):
        yield publisher


def _refused(*_args: object, **_kwargs: object) -> NoReturn:
    message = "The network is refused in this test."
    raise OSError(message)


@contextlib.contextmanager
def no_network() -> Generator[None]:
    """Refuse every name lookup and every connection made through Python's socket module.

    The stand-in answers what reaches httpx; this answers whatever Python code would open
    round it. What C libraries open themselves it cannot see, which for lxml is what the
    schema resolver refuses. The reverse lookup is refused too: Django's SMTP backend asks for
    the machine's own name through it before connecting.
    """
    with (
        mock.patch("socket.getaddrinfo", side_effect=_refused),
        mock.patch("socket.gethostbyaddr", side_effect=_refused),
        mock.patch("socket.socket.connect", side_effect=_refused),
        mock.patch("socket.socket.connect_ex", side_effect=_refused),
    ):
        yield
