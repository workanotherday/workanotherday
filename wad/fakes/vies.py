"""A fake of VIES's REST service, which a buyer's VAT number is checked in (`wad.vies.ask`).

It answers every number valid but one whose digits begin with `NOT_VALID_DIGITS`, such as DE
999000000 or ATU99900000, which it answers not valid, so either answer can be tried. A country code
VIES does not know, or an empty number, gets VIES's own refusal of the input. It keeps nothing.
"""

from __future__ import annotations

import datetime
import json

import httpx

from wad.countries import EU_COUNTRY_CODES, vat_prefix

NOT_VALID_DIGITS = "999"

COUNTRY_CODES = frozenset(vat_prefix(country) for country in EU_COUNTRY_CODES)


def transport() -> httpx.MockTransport:
    """The fake as the transport of the client `wad.vies.ask` opens."""
    return httpx.MockTransport(handle)


def handle(request: httpx.Request) -> httpx.Response:
    """VIES's answer to `POST check-vat-number`, shaped as its own answers are."""
    try:
        body = json.loads(request.content)
    except ValueError:
        body = {}

    country = str(body.get("countryCode", "")) if isinstance(body, dict) else ""
    number = str(body.get("vatNumber", "")) if isinstance(body, dict) else ""
    if country not in COUNTRY_CODES or not number:
        return httpx.Response(200, json={"actionSucceed": False, "errorWrappers": [{"error": "INVALID_INPUT"}]})

    digits = "".join(character for character in number if character.isdigit())
    answer = {
        "countryCode": country,
        "vatNumber": number,
        "requestDate": datetime.datetime.now(tz=datetime.UTC).isoformat(),
        "valid": not digits.startswith(NOT_VALID_DIGITS),
        "requestIdentifier": "",
        "name": "---",
        "address": "---",
    }

    return httpx.Response(200, json=answer)
