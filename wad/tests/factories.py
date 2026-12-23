"""Test data built the way the application builds it.

Invoices are created through the same helper the invoice endpoints use, so what the tests
exercise is what ships. A fixture builder of its own would be a second implementation of
numbering, party copying and line storage, free to agree with the tests while disagreeing
with the app.
"""

from __future__ import annotations

import decimal
import time
import uuid
from typing import TYPE_CHECKING

from allauth.account.internal.flows.login import AUTHENTICATION_METHODS_SESSION_KEY, record_authentication
from allauth.mfa.models import Authenticator
from allauth.mfa.totp.internal.auth import TOTP, format_hotp_value, generate_totp_secret, hotp_value
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from django.http import HttpRequest
from django.test import override_settings
from django.urls import reverse

from wad import keys
from wad.calendar_utils import today_in_poland
from wad.drafting import DraftLine, draw_up
from wad.invoicing import formatted_iban, restate_payment
from wad.models import Buyer, Contract, Invoice, RegisterEntry, Seller

if TYPE_CHECKING:
    import datetime
    from collections.abc import Sequence

    from django.contrib.auth.models import User
    from django.test import Client

LINES = [("Software development services", decimal.Decimal(18), decimal.Decimal("800.00"))]
# An account an invoice can be paid into, its check digits right.
IBAN = "CH9300762011623852957"

PARTY_ADDRESS = "1 Main Street\n1000 City"


def make_seller(user: User, country: str = "NL") -> Seller:
    """A seller established in a country, with the address an invoice needs of it."""
    return Seller.objects.create(user=user, name="Seller", address=PARTY_ADDRESS, country=country)


def make_buyer(user: User, country: str = "CH") -> Buyer:
    """A buyer established in a country, with the address an invoice needs of it."""
    return Buyer.objects.create(user=user, name="Buyer", address=PARTY_ADDRESS, country=country)


def make_contract(
    user: User,
    *,
    seller: Seller | None = None,
    buyer: Buyer | None = None,
    seller_country: str | None = None,
    buyer_country: str | None = None,
    **fields: object,
) -> Contract:
    """A contract, with a seller and a buyer made for it where none is given.

    A party made here is established in the country named for it, in the Netherlands and in
    Switzerland otherwise. A country named beside a party given has to be that party's: a
    contract's countries are its parties'.
    """
    if seller is None:
        seller = make_seller(user, seller_country or "NL")
    elif seller_country is not None and seller.country != seller_country:
        message = f"The seller is established in {seller.country}, not {seller_country}."
        raise ValueError(message)

    if buyer is None:
        buyer = make_buyer(user, buyer_country or "CH")
    elif buyer_country is not None and buyer.country != buyer_country:
        message = f"The buyer is established in {buyer.country}, not {buyer_country}."
        raise ValueError(message)

    return Contract.objects.create(user=user, seller=seller, buyer=buyer, **fields)


def chosen_parties(user: User, seller_country: str = "NL", buyer_country: str = "CH") -> dict[str, str]:
    """A seller and a buyer made in the two countries, as the contract form submits its choice of them."""
    return {"seller": str(make_seller(user, seller_country).pk), "buyer": str(make_buyer(user, buyer_country).pk)}


def seal_token(seller: Seller, token: str, data_key: bytes | None = None) -> bytes:
    """Store a KSeF token on a seller as the seller form does, and give the key it is sealed under.

    The data key is made here unless one is given. Deriving it from a password is what makes
    logging in slow, and the tests of logging in exercise that on their own.
    """
    data_key = data_key or AESGCM.generate_key(bit_length=keys.KEY_LENGTH * 8)
    keys.seal(seller, token, data_key)
    seller.save()

    return data_key


def log_in(client: Client, user: User, data_key: bytes | None = None) -> bytes:
    """Log a test client in holding a data key, as logging in with the password leaves one.

    Its two halves go where logging in puts them, one in the session and one in the cookie.
    """
    data_key = data_key or AESGCM.generate_key(bit_length=keys.KEY_LENGTH * 8)
    client.force_login(user)

    kept, carried = keys.split(user, data_key)
    session = client.session
    session[keys.SESSION_FIELD] = kept
    session.save()
    client.cookies[keys.COOKIE_NAME] = carried

    return data_key


def confirm_who_is_there(client: Client, user: User, *, seconds_ago: int = 0) -> None:
    """Leave in the client's session what giving the password, and for an account with two-factor
    authentication a second factor, leaves there (`accounts.confirmed_recently`), with nothing given since."""
    request = HttpRequest()
    request.session = client.session
    record_authentication(request, user, "password")
    for factor in Authenticator.objects.filter(user=user):
        record_authentication(request, user, "mfa", id=factor.pk, type=factor.type)
    records = request.session[AUTHENTICATION_METHODS_SESSION_KEY]
    request.session[AUTHENTICATION_METHODS_SESSION_KEY] = [
        {**record, "at": record["at"] - seconds_ago} for record in records
    ]
    request.session.save()


def give_admin_access(client: Client, user: User) -> None:
    """Make the account staff with an authenticator app set up, and give the app's code in the
    client's session, as staff do before using the Admin section (`accounts.has_admin_access`).

    The client must be logged in as the account. The code is worked out as the app would, and a
    tolerance of one period either side keeps one made just before the period turns good.
    """
    user.is_staff = True
    user.save()
    secret = generate_totp_secret()
    TOTP.activate(user, secret)

    with override_settings(MFA_TOTP_TOLERANCE=1):
        response = client.post(
            reverse("mfa_reauthenticate"), {"code": format_hotp_value(hotp_value(secret, int(time.time()) // 30))}
        )

    assert response.status_code == 302, response.status_code


def today() -> datetime.date:
    """The date an invoice has to carry, which KSeF requires to be the day it is sent.

    The day in Poland, because that is the day KSeF is keeping. For the hour or two between
    midnight in Warsaw and midnight in UTC the two are different dates, and a UTC date in that
    window is yesterday as far as KSeF is concerned - which makes the invoice one issued
    offline, needing a second QR code and a certificate to produce it.
    """
    return today_in_poland()


def draft_form(record: Invoice, **changes: object) -> dict[str, object]:
    """A draft's form as it stands, dated today, with what a test changes: what Save on it posts."""
    lines = list(record.lines.all())
    form = {
        "number": record.number,
        "currency": record.currency,
        "issue_date": today().isoformat(),
        "due_date": (record.due_date or today()).isoformat(),
        "description": [line.description for line in lines],
        "quantity": [str(line.quantity) for line in lines],
        "unit": [line.unit for line in lines],
        "price": [str(line.unit_net_price) for line in lines],
        "vat_rate": "0",
        "vat_note": record.vat_note,
        "account_holder": record.account_holder,
        # In fours, as the form shows it.
        "iban": formatted_iban(record.iban),
        "bic": record.bic,
        "payment_reference": record.payment_reference,
    }

    return {**form, **changes}


def enter_revenue(seller: Seller, day: datetime.date) -> RegisterEntry:
    """An entry of 1 PLN in the seller's register, so its year has something to file."""
    return RegisterEntry.objects.create(
        seller=seller,
        entered_on=day,
        revenue_date=day,
        document="FV/1",
        amount=decimal.Decimal(1),
        rate=decimal.Decimal(12),
    )


def store_invoice(
    contract: Contract,
    *,
    month: datetime.date,
    currency: str = "CHF",
    lines: Sequence[DraftLine | tuple[str, decimal.Decimal, decimal.Decimal]] = LINES,
    number: str | None = None,
) -> Invoice:
    """Draw up a draft for a contract's month, as Create invoice does, dated today.

    The period comes from the month and the contract, because that is what decides it in
    the application; passing one in would let a test assert a period no request can
    produce. Its payment details are filled in, so it can be issued. A line given without a unit
    is in the contract's.
    """
    fields = {
        "issue_date": today(),
        "currency": currency,
        "account_holder": "Seller",
        "iban": IBAN,
    }

    if number is not None:
        fields["number"] = number

    in_units = [line if isinstance(line, DraftLine) else DraftLine(*line, contract.line_unit) for line in lines]

    return draw_up(contract, month, fields, in_units)


def issue_outside_ksef(record: Invoice) -> None:
    """Have a draft of a Polish seller stand as issued without KSeF, as one issued to a buyer without
    a tax number does from before such a buyer was asked about. Its page issues none that way now."""
    Invoice.objects.filter(pk=record.pk).update(state=Invoice.State.ISSUED)
    record.refresh_from_db()
    restate_payment(record)


def store_correction(corrected: Invoice, pln: str, *, cause: str, issued_on: datetime.date) -> Invoice:
    """An issued correction of an invoice, for a cause, its own PLN figure the difference."""
    correction = Invoice.objects.get(pk=corrected.pk)
    correction.id = uuid.uuid4()
    correction._state.adding = True
    correction.number = f"{corrected.number}-KOR"
    correction.corrects = corrected
    correction.correction_cause = cause
    correction.correction_reason = "Wrong number of days"
    correction.issue_date = issued_on
    correction.revenue_pln = decimal.Decimal(pln)
    correction.state = Invoice.State.ISSUED
    correction.paid_on = None
    correction.save()

    return correction
