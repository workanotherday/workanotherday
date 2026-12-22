"""Whether a buyer's VAT number is valid in VIES, the European Commission's check of VAT numbers
against the member states' registers.

A VAT-UE may report only a buyer whose number is "właściwy i ważny" (art. 100 ust. 8 pkt 2 of the
VAT act), and a VIES answer is the evidence of it (Implementing Regulation 282/2011 art. 18 ust. 1
lit. a). So a buyer in another member state with a tax number is checked whenever it is saved,
and again as a month's VAT-UE is produced (`wad.vatue.recheck`).

One call to VIES's REST service, `POST check-vat-number` with the country code and the number
without its prefix (https://ec.europa.eu/taxation_customs/vies/#/technical-information, and the
contract it links, https://ec.europa.eu/assets/taxud/vow-information/swagger_publicVAT.yaml). It
takes no key. It answers `valid` true or false, or, for a request it did not process,
`actionSucceed` false with an error code, with HTTP 200 as often as not.

Its terms (https://ec.europa.eu/taxation_customs/vies/#/help) count checking one number more than
once a day as abusive, and block the address that does it, so a number answered today is not asked
about again that day.

With the fakes on, and so on the demo, VIES is the fake (`wad/fakes/vies.py`).
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import httpx
from django.conf import settings

from wad import tls
from wad.calendar_utils import today_in_poland
from wad.countries import EU_COUNTRY_CODES, bare_vat_number, vat_prefix
from wad.fakes import vies as fake_vies
from wad.models import POLAND, ViesResult

if TYPE_CHECKING:
    from wad.models import Buyer

logger = logging.getLogger(__name__)

URL = "https://ec.europa.eu/taxation_customs/vies/rest-api/check-vat-number"

# Runs while somebody waits on the buyer form. VIES asks the member state's register while the
# request waits, which its help page puts at a few seconds.
TIMEOUT = 10

# The error VIES gives for a number it could not take as one, which no register can hold either.
INVALID_INPUT = "INVALID_INPUT"

# The buyer's fields an answer is kept in, for a caller that saves only those.
FIELDS = ("vies_number", "vies_result", "vies_checked_on")


def applies(buyer: Buyer) -> bool:
    """Whether VIES is asked about the buyer: a business, by its tax number, in a member state other
    than Poland, which is the buyer a VAT-UE reports."""
    return buyer.country in EU_COUNTRY_CODES and buyer.country != POLAND and bool(_bare(buyer))


def number(buyer: Buyer) -> str:
    """The buyer's VAT number as VIES is asked about it and `Buyer.vies_number` keeps it: the prefix
    (EL for Greece), then the rest without spacing, in capitals."""
    return f"{vat_prefix(buyer.country)}{_bare(buyer)}"


def check(buyer: Buyer, *, within: float = TIMEOUT) -> None:
    """Ask VIES about the buyer's VAT number and set its answer on the buyer, which the caller saves.

    A buyer VIES is not asked about has the fields emptied. A number VIES answered today is not
    asked about again; one it did not answer is, since that answer is no check. A number VIES said
    is not valid stays so, with the day of that answer, until VIES answers otherwise.
    `within` is how many seconds VIES has to answer. With none left it is not asked, which counts as
    no answer.
    """
    if not applies(buyer):
        buyer.vies_number = ""
        buyer.vies_result = ""
        buyer.vies_checked_on = None
        return

    today = today_in_poland()
    answered_today = buyer.vies_checked_on == today and buyer.vies_result != ViesResult.NOT_ANSWERED
    if buyer.vies_number == number(buyer) and answered_today:
        return

    result = ask(vat_prefix(buyer.country), _bare(buyer), within) if within > 0 else ViesResult.NOT_ANSWERED
    not_valid = buyer.vies_number == number(buyer) and buyer.vies_result == ViesResult.NOT_VALID
    if not_valid and result == ViesResult.NOT_ANSWERED:
        return

    buyer.vies_number = number(buyer)
    buyer.vies_result = result
    buyer.vies_checked_on = today


def ask(country: str, number: str, within: float = TIMEOUT) -> ViesResult:
    """What VIES says of a VAT number, given as its prefix (EL for Greece) and the rest.

    Never raises: VIES or the member state's register being unreachable, failing or answering
    something unreadable is no answer, logged without the number.
    """
    transport = fake_vies.transport() if settings.FAKE_SUBMISSIONS else None
    try:
        with httpx.Client(timeout=within, verify=tls.context(), transport=transport) as client:
            response = client.post(URL, json={"countryCode": country, "vatNumber": number})
    except httpx.HTTPError as error:
        logger.warning("VIES could not be asked: %s.", type(error).__name__)
        return ViesResult.NOT_ANSWERED

    try:
        answer = response.json()
    except ValueError:
        answer = None

    valid = answer.get("valid") if isinstance(answer, dict) else None
    if response.status_code == httpx.codes.OK and isinstance(valid, bool):
        return ViesResult.VALID if valid else ViesResult.NOT_VALID

    errors = _errors(answer)
    if INVALID_INPUT in errors:
        return ViesResult.NOT_VALID

    logger.warning("VIES did not answer: HTTP %s, %s.", response.status_code, ", ".join(errors) or "no error code")
    return ViesResult.NOT_ANSWERED


def _bare(buyer: Buyer) -> str:
    """The buyer's VAT number as VIES takes it: without its prefix or spacing, in capitals."""
    return bare_vat_number(buyer.country, buyer.tax_id).upper()


def _errors(answer: object) -> list[str]:
    """The error codes of an answer VIES did not process the request in, as far as they can be read."""
    wrappers = answer.get("errorWrappers") if isinstance(answer, dict) else None
    if not isinstance(wrappers, list):
        return []

    return [str(wrapper.get("error")) for wrapper in wrappers if isinstance(wrapper, dict) and wrapper.get("error")]
