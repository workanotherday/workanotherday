"""The currencies a contract and an invoice may be stated in."""

from unittest import TestCase

import httpx
import pytest

from wad import nbp
from wad.countries import COUNTRIES
from wad.currencies import COUNTRY_CURRENCIES, CURRENCIES, CURRENCY_CODES

TABLE_A_URL = "https://api.nbp.pl/api/exchangerates/tables/A/?format=json"


class ListTests(TestCase):
    def test_each_country_starts_a_contract_in_a_listed_currency(self) -> None:
        """A buyer's country maps only to a currency the form offers, and only countries the form offers map."""
        assert set(COUNTRY_CURRENCIES.values()) <= CURRENCY_CODES
        assert set(COUNTRY_CURRENCIES) <= {code for code, _ in COUNTRIES}

    def test_every_listed_currency_is_some_country_s(self) -> None:
        """Each one is where some buyer's contract starts, so none is on the list by mistake."""
        assert set(COUNTRY_CURRENCIES.values()) == CURRENCY_CODES

    def test_the_list_is_in_order_of_its_codes(self) -> None:
        """The dropdown reads in code order, as the country list does."""
        codes = [code for code, _ in CURRENCIES]

        assert codes == sorted(codes)


class PublishedTableTests(TestCase):
    """NBP itself, so a currency it stops quoting arrives as a failing live run.

    A listed currency without a table A rate is one whose revenue a Polish seller could invoice
    and never restate in PLN.
    """

    @pytest.mark.live
    def test_nbp_quotes_every_listed_currency_but_pln(self) -> None:
        """Today's table A has a mid rate for each, PLN being what the table is quoted in."""
        response = httpx.get(TABLE_A_URL, timeout=nbp.TIMEOUT)
        response.raise_for_status()

        quoted = {rate["code"] for rate in response.json()[0]["rates"]}

        assert CURRENCY_CODES - {nbp.PLN} <= quoted
