from __future__ import annotations

import contextlib
import datetime
import logging
from typing import TYPE_CHECKING, Any, NamedTuple, cast

import httpx

if TYPE_CHECKING:
    from collections.abc import Iterable

from django.core.cache import cache
from django.db import transaction
from django.utils import timezone

from wad import tls
from wad.models import Contract, Holiday

logger = logging.getLogger(__name__)

NAGER_API_URL = "https://date.nager.at/api/v3/PublicHolidays/{year}/{country_code}"
# Measured on the real clock, as is when a holiday was fetched: it is the age of a copy of what
# the service publishes, which a business clock moved on (wad/fakes/clock.py) does not age.
CACHE_MAX_AGE = datetime.timedelta(days=30)

# Holidays are asked for while somebody is waiting for a page, holding one of the worker's few
# threads, so a slow third party is a slow page and a thread fewer for everyone else. Short
# enough that an outage costs a noticeable pause rather than a broken page.
HOLIDAY_API_TIMEOUT = 5

# How long the service is not asked again, for any year or country, after it did not answer or answered
# with a server error. Holidays come from what is stored until then.
NOT_ANSWERING_SECONDS = 60
NOT_ANSWERING_KEY = "holidays:not-answering"

# How long a year the service refuses is not asked for again. In December 2026 it answered for 1976 to
# 2076, and any other year with a 400 that names the year, whatever the country. A day, as the last
# year it covers moves on.
REFUSED_YEAR_SECONDS = 24 * 60 * 60

HOLIDAY_NAME_LENGTH = 200

# The API's type of a public holiday. A day may have others beside it, and one without it is a day
# off for some at most: Bank, School, Authorities, Optional or Observance.
PUBLIC_TYPE = "Public"

# The countries date.nager.at publishes public holidays for (its /api/v3/AvailableCountries, read
# 5 December 2026). Any other it answers with nothing at all, which is not an outage: their holidays
# are not asked for, and the contract's calendar says they are not available.
HOLIDAY_COUNTRIES = frozenset(
    {
        "AD",
        "AG",
        "AI",
        "AL",
        "AM",
        "AO",
        "AR",
        "AT",
        "AU",
        "AW",
        "AX",
        "BA",
        "BB",
        "BD",
        "BE",
        "BF",
        "BG",
        "BH",
        "BI",
        "BJ",
        "BL",
        "BM",
        "BO",
        "BQ",
        "BR",
        "BS",
        "BW",
        "BY",
        "BZ",
        "CA",
        "CC",
        "CD",
        "CF",
        "CG",
        "CH",
        "CI",
        "CK",
        "CL",
        "CM",
        "CN",
        "CO",
        "CR",
        "CU",
        "CV",
        "CW",
        "CX",
        "CY",
        "CZ",
        "DE",
        "DJ",
        "DK",
        "DM",
        "DO",
        "DZ",
        "EC",
        "EE",
        "EG",
        "ER",
        "ES",
        "ET",
        "FI",
        "FK",
        "FM",
        "FO",
        "FR",
        "GA",
        "GB",
        "GD",
        "GE",
        "GF",
        "GG",
        "GH",
        "GI",
        "GL",
        "GM",
        "GN",
        "GP",
        "GQ",
        "GR",
        "GT",
        "GW",
        "GY",
        "HK",
        "HN",
        "HR",
        "HT",
        "HU",
        "ID",
        "IE",
        "IM",
        "IQ",
        "IS",
        "IT",
        "JE",
        "JM",
        "JP",
        "KE",
        "KH",
        "KI",
        "KM",
        "KN",
        "KR",
        "KY",
        "KZ",
        "LC",
        "LI",
        "LR",
        "LS",
        "LT",
        "LU",
        "LV",
        "LY",
        "MA",
        "MC",
        "MD",
        "ME",
        "MF",
        "MG",
        "MH",
        "MK",
        "ML",
        "MN",
        "MP",
        "MQ",
        "MR",
        "MS",
        "MT",
        "MW",
        "MX",
        "MZ",
        "NA",
        "NC",
        "NE",
        "NF",
        "NG",
        "NI",
        "NL",
        "NO",
        "NR",
        "NU",
        "NZ",
        "PA",
        "PE",
        "PF",
        "PG",
        "PH",
        "PL",
        "PM",
        "PN",
        "PR",
        "PT",
        "PW",
        "PY",
        "RO",
        "RS",
        "RU",
        "RW",
        "SB",
        "SC",
        "SD",
        "SE",
        "SG",
        "SH",
        "SI",
        "SJ",
        "SK",
        "SL",
        "SM",
        "SN",
        "SO",
        "SR",
        "SS",
        "ST",
        "SV",
        "SX",
        "SY",
        "SZ",
        "TC",
        "TD",
        "TG",
        "TK",
        "TN",
        "TO",
        "TR",
        "TT",
        "TV",
        "TZ",
        "UA",
        "UG",
        "US",
        "UY",
        "VA",
        "VC",
        "VE",
        "VG",
        "VI",
        "VN",
        "VU",
        "WF",
        "WS",
        "YE",
        "ZA",
        "ZM",
        "ZW",
    }
)

# Northern Ireland, which JPK_EWP and FA(3) code apart from the rest of the United Kingdom, has the
# holidays Nager.Date publishes under GB, as a buyer entered as the United Kingdom does.
HOLIDAY_FEEDS = {"XI": "GB"}

# The region of its feed such a country is, whose own holidays are of the whole of it.
HOLIDAY_FEED_REGIONS = {"XI": "GB-NIR"}


def holiday_feed(country_code: str) -> str:
    """The code Nager.Date publishes a country's holidays under, or nothing where it publishes
    none (`HOLIDAY_COUNTRIES`)."""
    feed = HOLIDAY_FEEDS.get(country_code, country_code)
    return feed if feed in HOLIDAY_COUNTRIES else ""


def holidays_as_in(country_code: str, holidays: Iterable[Holiday]) -> list[Holiday]:
    """A feed's holidays as the country has them: one of the region it is there (`HOLIDAY_FEED_REGIONS`) is
    nationwide. The change is not saved, as the rows are the feed's, which other countries read."""
    holidays = list(holidays)
    region = HOLIDAY_FEED_REGIONS.get(country_code)

    for holiday in holidays:
        if region in holiday.regions:
            holiday.kind = Holiday.Kind.NATIONWIDE
            holiday.regions = []

    return holidays


def _get_holidays(client: httpx.Client, country_code: str, year: int) -> tuple[list[Holiday], bool]:
    """One country-year, fetched over a client the caller decides the lifetime of.

    A span of years shares one, because opening a client builds a TLS context and reads the
    system's certificates, and doing that once per year of a long contract costs more than
    the requests do.
    """
    cached = list(Holiday.objects.filter(country_code=country_code, year=year))

    if cached:
        newest = max(h.fetched_at for h in cached)
        if timezone.now() - newest < CACHE_MAX_AGE:
            return cached, False

    url = NAGER_API_URL.format(year=year, country_code=country_code)
    try:
        response = client.get(url)
        response.raise_for_status()
        holidays_data = response.json()
        fetched = _parse_holidays(country_code, year, holidays_data)
    except (httpx.HTTPError, ValueError, TypeError, KeyError) as error:
        logger.warning("Could not refresh holidays for %s %s", country_code, year, exc_info=True)
        _remember_failure(error, year)
        return cached, True

    # Replaced together, so a year is never half-written: an exception between the delete
    # and the insert would otherwise leave nothing where the cache used to be.
    with transaction.atomic():
        Holiday.objects.filter(country_code=country_code, year=year).delete()
        Holiday.objects.bulk_create(fetched)

    return fetched, False


def _remember_failure(error: Exception, year: int) -> None:
    """Keep what a failed request says of the next ones: that the service is not answering, or that it
    refuses the year. Any other failure is of the one country-year alone, which is asked for again."""
    response = error.response if isinstance(error, httpx.HTTPStatusError) else None

    if response is not None and _refuses_year(response):
        cache.set(_refused_year_key(year), value=True, timeout=REFUSED_YEAR_SECONDS)
    elif isinstance(error, httpx.TransportError) or (response is not None and response.is_server_error):
        cache.set(NOT_ANSWERING_KEY, value=True, timeout=NOT_ANSWERING_SECONDS)


def _refuses_year(response: httpx.Response) -> bool:
    """Whether the answer is the service's 400 naming the year, which no other 400 is taken for."""
    if response.status_code != httpx.codes.BAD_REQUEST:
        return False

    try:
        answer = response.json()
    except ValueError:
        return False

    errors = answer.get("errors") if isinstance(answer, dict) else None
    return isinstance(errors, dict) and "year" in errors


def _refused_year_key(year: int) -> str:
    return f"holidays:refused:{year}"


def holiday_year_refused(year: int) -> bool:
    """Whether the service refused the year, of any country, when it was last asked for it."""
    return cache.get(_refused_year_key(year), False)


def _parse_holidays(country_code: str, year: int, payload: object) -> list[Holiday]:
    """Read the API's answer, raising rather than storing anything it cannot account for.

    The API can return several holidays on one date, and only one of them can be kept:
    the date is what the calendar marks, and the constraint allows one row per date. The one
    kept is the public holiday of the most regions, or the first of those alike.

    Britain's New Year's Day is listed for each of its regions rather than for the country, so a date
    that is a public holiday in every region the year's list names is nationwide. A list that names
    a single region, as Italy's does South Tyrol, says nothing of how many there are.
    """
    if not isinstance(payload, list) or not all(_is_holiday_entry(entry) for entry in payload):
        message = "Holiday API returned something other than a list of holidays."
        raise TypeError(message)

    # Established by the check above, which the checker cannot follow through `all`. A key
    # that is missing or a date that is none still raises, and the caller treats that the same
    # as the API being unreachable.
    entries = cast("list[dict[str, Any]]", payload)

    by_date: dict[datetime.date, list[dict[str, Any]]] = {}
    for entry in entries:
        by_date.setdefault(datetime.date.fromisoformat(str(entry["date"])), []).append(entry)

    every_region = {region for entry in entries for region in entry["counties"] or ()}
    now = timezone.now()
    holidays = []
    for date, listed in by_date.items():
        public = [entry for entry in listed if PUBLIC_TYPE in entry["types"]]
        kept = max(public or listed, key=lambda entry: (entry["global"], len(entry["counties"] or ())))
        regions = {region for entry in public for region in entry["counties"] or ()}

        if not public:
            kind = Holiday.Kind.NOT_PUBLIC
        elif kept["global"] or (len(every_region) > 1 and regions == every_region):
            kind = Holiday.Kind.NATIONWIDE
        else:
            kind = Holiday.Kind.REGIONAL

        holidays.append(
            Holiday(
                country_code=country_code,
                year=year,
                date=date,
                name=str(kept["localName"])[:HOLIDAY_NAME_LENGTH],
                kind=kind,
                regions=sorted(regions) if kind == Holiday.Kind.REGIONAL else [],
                fetched_at=now,
            )
        )

    return holidays


def _is_holiday_entry(entry: object) -> bool:
    """Whether what decides a holiday's kind is of the sort of value the API gives."""
    if not isinstance(entry, dict):
        return False

    counties, types = entry["counties"], entry["types"]
    return (
        isinstance(entry["global"], bool)
        and isinstance(types, list)
        and (counties is None or (isinstance(counties, list) and all(isinstance(code, str) for code in counties)))
    )


def get_holidays_for_years(country_code: str, years: Iterable[int]) -> tuple[list[Holiday], bool]:
    """A country's holidays across multiple years, and whether any year's are stale (`_read_years`)."""
    holidays, stale_years = _read_years(country_code, years)

    return holidays, bool(stale_years)


def _read_years(country_code: str, years: Iterable[int]) -> tuple[list[Holiday], set[int]]:
    """Fetch holidays for a country across multiple years in one query, with the years that are stale.

    Fetches only the years that aren't freshly cached, over a single client: a contract
    spanning a decade is a decade of requests, and a client per request would spend more on
    opening connections than on making them. The client is opened on the first year that
    actually needs fetching, so a span already cached opens none. A country with no holidays
    published (`holiday_feed`) has none, and that is not stale.

    A year not freshly cached is given as it is cached, and is stale, where the service refuses it or
    is not answering (`_remember_failure`).
    """
    feed = holiday_feed(country_code)
    if not feed:
        return [], set()

    years = list(years)
    cached = list(Holiday.objects.filter(country_code=feed, year__in=years))

    # Group by year to check staleness per year
    by_year = {}
    for h in cached:
        by_year.setdefault(h.year, []).append(h)

    now = timezone.now()
    all_holidays = []
    stale_years = set()

    with contextlib.ExitStack() as connections:
        client = None

        for year in years:
            year_holidays = by_year.get(year, [])
            if year_holidays:
                newest = max(h.fetched_at for h in year_holidays)
                if now - newest < CACHE_MAX_AGE:
                    all_holidays.extend(year_holidays)
                    continue

            if cache.get(NOT_ANSWERING_KEY) or holiday_year_refused(year):
                all_holidays.extend(year_holidays)
                stale_years.add(year)
                continue

            if client is None:
                client = connections.enter_context(httpx.Client(timeout=HOLIDAY_API_TIMEOUT, verify=tls.context()))

            hh, stale = _get_holidays(client, feed, year)
            all_holidays.extend(hh)
            if stale:
                stale_years.add(year)

    return holidays_as_in(country_code, all_holidays), stale_years


def get_overlapping_holidays(
    home_holidays: Iterable[Holiday], client_holidays: Iterable[Holiday]
) -> set[datetime.date]:
    """Return dates that appear in both holiday lists (weekday or not)."""
    home_dates = {h.date for h in home_holidays}
    client_dates = {h.date for h in client_holidays}
    return home_dates & client_dates


class ContractHolidays(NamedTuple):
    """A contract's two holiday calendars, cut down to the period it covers, or to one year of it."""

    home: list[Holiday]
    client: list[Holiday]
    stale: bool


class YearHolidays(NamedTuple):
    """A country's holidays dated in one year, and the years whose lists were neither had nor kept."""

    holidays: list[Holiday]
    stale: bool
    missing: set[int]


def holidays_in_year(contract: Contract, country_code: str, year: int) -> YearHolidays:
    """A country's holidays dated in one year of a contract's term.

    The years beside it are read too (`_read_term`).
    """
    found, stale_years = _read_term(contract, country_code, year, year)

    return YearHolidays(
        holidays=[holiday for holiday in found if holiday.date.year == year],
        stale=bool(stale_years),
        missing=stale_years - {holiday.year for holiday in found},
    )


def _read_term(contract: Contract, country_code: str, first: int, last: int) -> tuple[list[Holiday], set[int]]:
    """A country's holidays listed for these years of a contract's term, with the years that are stale.

    The lists beside them are read too, as a year's can hold a day of the one beside it: the United
    States' for 2028 has New Year's Day observed on 31 December 2027. The one before is read only
    where the term runs through it, and the one after wherever the term reaches 31 December. One
    of them the service refuses is not stale, as no later try would have it.
    """
    years = [*range(first, last + 1)]
    if first > contract.start_date.year:
        years.append(first - 1)
    if contract.end_date >= datetime.date(last, 12, 31):
        years.append(last + 1)

    found, stale_years = _read_years(country_code, years)

    return found, {each for each in stale_years if first <= each <= last or not holiday_year_refused(each)}


def contract_holidays(contract: Contract, year: int | None = None) -> ContractHolidays:
    """Both countries' holidays within a contract's dates: in one year of its term, or in all of them."""
    if year is None:
        years = contract.start_date.year, contract.end_date.year
        home, home_stale = _read_term(contract, contract.home_country, *years)
        client, client_stale = _read_term(contract, contract.client_country, *years)
    else:
        home, home_stale, _ = holidays_in_year(contract, contract.home_country, year)
        client, client_stale, _ = holidays_in_year(contract, contract.client_country, year)

    return ContractHolidays(
        home=[h for h in home if contract.start_date <= h.date <= contract.end_date],
        client=[h for h in client if contract.start_date <= h.date <= contract.end_date],
        stale=bool(home_stale or client_stale),
    )
