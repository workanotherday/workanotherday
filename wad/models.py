from __future__ import annotations

import calendar
import datetime
import decimal
import hashlib
import secrets
import string
import uuid
import zlib
from typing import TYPE_CHECKING, ClassVar, Final, NamedTuple, Self

from django.conf import settings
from django.core.serializers.json import DjangoJSONEncoder
from django.db import models

from wad import nrb
from wad.calendar_utils import now_in_poland, today_in_poland
from wad.countries import EU_COUNTRY_CODES
from wad.ksef.invoice import VatTreatment
from wad.regions import region_name

if TYPE_CHECKING:
    from django.db.models import QuerySet
    from django_stubs_ext.db.models.manager import RelatedManager

# An API token is in GitHub's classic format: the prefix, random base62 characters, and their CRC32
# in base62, so a secret scanner with a rule for the prefix can find one that leaked and check it
# offline.
API_TOKEN_PREFIX = "wad_"  # noqa: S105
API_TOKEN_RANDOM_LENGTH = 30
API_TOKEN_CHECKSUM_LENGTH = 6
BASE62 = string.digits + string.ascii_uppercase + string.ascii_lowercase

# The longest name an API token can be given.
API_TOKEN_NAME_LENGTH = 100

# KSeF covers sellers established in Poland.
POLAND = "PL"

# The rate art. 12 ust. 1 pkt 2b lit. b of the ryczalt act sets for services related to
# software, which is where a contract's rate starts. Art. 12 ust. 1 sets the others, and they
# follow the PKWiU classification of the services performed, so a contract doing something else
# is on another of them; carried as a number so an invoice keeps the rate it was issued under.
RYCZALT_RATE: Final = decimal.Decimal("12.00")


class RyczaltRate(NamedTuple):
    """The rate a contract's or an entry's revenue is taxed at, as a form offers it: a number, or the
    8.5% that `rises` to 12.5% on what the services of art. 12 ust. 1 pkt 4 of the ryczałt act earn over
    100,000 zł a year (`ewidencja.over_limit`).

    Asked for, since nothing else tells those services from the others at 8.5% (pkt 5)."""

    rate: decimal.Decimal
    rises: bool = False

    @property
    def percent(self) -> str:
        """The rate as a page names it, short enough for the narrow menu of an entry's rate."""
        percent = f"{self.rate.normalize():f}%"

        return f"{percent} / 12.5%" if self.rises else percent


RISING_RATE: Final = RyczaltRate(decimal.Decimal("8.50"), rises=True)

# The statutory rates a contract can be taxed at, highest first, as the form offers them: those
# of art. 12 ust. 1 but the 2% JPK_EWP has no column for (wad/jpk.py). The 12.5% of pkt 4 is not a
# rate of its own, being that of the part over 100,000 zł a year of what takes 8.5% up to it.
#
# Each with the kind of service it is for, as the form names it, from art. 12 ust. 1 of the
# consolidated text (Dz.U. 2025 poz. 843, https://eli.gov.pl/eli/DU/2025/843), which no amendment
# changes for 2026. Where a rate covers several kinds, the one named is the commonest for a contractor
# billing a client:
# - 17%, pkt 1: the free professions art. 4 ust. 1 pkt 11 lists, adwokaci and radcy prawni among
#   them.
# - 15%, pkt 2 lit. m: management consulting (PKWiU 70), among legal (69), advertising (73),
#   financial and other services.
# - 14%, pkt 2a lit. b: architecture and engineering (PKWiU 71), beside health care (86) and
#   specialised design (74.1).
# - 12%, pkt 2b: software, IT consulting and the management of IT systems (parts of PKWiU 58.2
#   and 62).
# - 10%, pkt 3: buying and selling property on one's own account (PKWiU 68.10.1).
# - 8.5% rising to 12.5%, pkt 4: scientific research and development (PKWiU 72), the one of them
#   likeliest billed by the day, named in full so that nobody takes software for it, and the rental
#   of business assets, property (68.20.1), vehicles and containers (parts of 77), beside
#   accommodation (55), residential care (87) and the letting of intellectual property other than
#   copyright works (77.40).
# - 8.5%, pkt 5 lit. a: any service no other rate covers.
# - 5.5%, pkt 6 lit. a: construction works, beside manufacturing and haulage in vehicles that carry over
#   2 tonnes.
# - 3%, pkt 7 lit. b: trade, beside catering.
RYCZALT_RATES: Final = {
    RyczaltRate(decimal.Decimal("17.00")): "Lawyers",
    RyczaltRate(decimal.Decimal("15.00")): "Business consulting",
    RyczaltRate(decimal.Decimal("14.00")): "Engineering",
    RyczaltRate(decimal.Decimal("12.00")): "IT services",
    RyczaltRate(decimal.Decimal("10.00")): "Property trading",
    RISING_RATE: "Scientific R&D, rental",
    RyczaltRate(decimal.Decimal("8.50")): "Other services",
    RyczaltRate(decimal.Decimal("5.50")): "Construction",
    RyczaltRate(decimal.Decimal("3.00")): "Trade",
}

# The rate construction works are taxed at. With VAT, they need what an invoice here can't have: over
# 15,000 zł gross, the words "mechanizm podzielonej płatności" (art. 106e ust. 1 pkt 18a of the VAT act,
# items 98 to 144 of its annex 15), and for any amount to a business, VAT due when the invoice is issued,
# not when the period billed ends (art. 19a ust. 5 pkt 3 lit. a). The rate covers other work too
# (`RYCZALT_RATES`), which nothing here tells apart.
CONSTRUCTION_RATE: Final = decimal.Decimal("5.50")

# The rates an entry of the register can carry, named as above: those and 12.5%, at which another
# register has entered the part over 100,000 zł already.
ENTRY_RYCZALT_RATES: Final = {
    **RYCZALT_RATES,
    RyczaltRate(decimal.Decimal("12.50")): "Part over 100 000 zł",
}

# What every PLN figure here is stated to, and what a rate applied to an amount is rounded to.
GROSZ: Final = decimal.Decimal("0.01")

# The rate an active VAT payer charges a buyer in Poland, and accounts for the VAT on services bought
# abroad at (art. 41 ust. 1 in connection with art. 146ef of the VAT act).
VAT_RATE: Final = decimal.Decimal("0.23")

# Wypadkowe, as a percentage of the base. Art. 28 ust. 1 of the ustawa o ubezpieczeniu społecznym z
# tytułu wypadków przy pracy i chorób zawodowych (Dz.U. 2025 poz. 1644) sets it, for a payer reporting
# at most nine insured, at half the highest rate set for a group of activities in the contribution
# year, whatever the payer's activity: 3.33 percent since 1 April 2018, so 1.67. A DRA here declares
# one insured, the payer, so every seller pays it. The contribution year starts on 1 April, when a
# change to the highest rate would change this.
ACCIDENT_RATE: Final = decimal.Decimal("1.67")

# The longest surname, first name and nazwa skrócona a DRA's blok II takes, ZUS's KEDU schema
# limiting the names more tightly than a JPK_EWP does.
DRA_SURNAME_LENGTH: Final = 31
DRA_FIRST_NAME_LENGTH: Final = 22
DRA_SHORT_NAME_LENGTH: Final = 31

# Each part of the taxpayer's residence, by its field, at the length PIT-28's AdresPol takes it.
RESIDENCE_LENGTHS: Final = {
    "residence_voivodeship": 36,
    "residence_county": 36,
    "residence_commune": 36,
    "residence_street": 65,
    "residence_building": 9,
    "residence_unit": 10,
    "residence_town": 56,
    "residence_postcode": 6,
}


def generate_api_token() -> str:
    random_part = "".join(secrets.choice(BASE62) for _ in range(API_TOKEN_RANDOM_LENGTH))

    return API_TOKEN_PREFIX + random_part + api_token_checksum(random_part)


def api_token_checksum(random_part: str) -> str:
    """The CRC32 of an API token's random part, in base62, padded with zeros to its fixed length."""
    checksum = zlib.crc32(random_part.encode())
    digits = ""
    while checksum:
        checksum, digit = divmod(checksum, len(BASE62))
        digits = BASE62[digit] + digits

    return digits.rjust(API_TOKEN_CHECKSUM_LENGTH, "0")


CALENDAR_TOKEN_LENGTH = 20
CALENDAR_TOKEN_ALPHABET = string.ascii_lowercase + string.digits


def generate_calendar_token() -> str:
    return "".join(secrets.choice(CALENDAR_TOKEN_ALPHABET) for _ in range(CALENDAR_TOKEN_LENGTH))


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def has_taxed_seller(user: object) -> bool:
    """Whether this user keeps the taxes of a taxpayer established in Poland here.

    What the tax pages and their section in the sidebar are for.
    An account whose sellers are all established elsewhere, or keep their taxes elsewhere, owes
    none of it here, so none of it is offered - and here rather than in each of those, so that
    what is navigable and what may be opened agree.
    """
    return Seller.objects.filter(user=user, country=POLAND, taxes_enabled=True).exists()


class ApiToken(models.Model):
    """A bearer token an account reaches the MCP endpoint with. Only its hash is kept.

    An account holds as many as it has clients, each named for the one holding it, so one can be
    removed without cutting off the others. A token reaches only the read tools unless `can_write`,
    chosen when it is created and never changed after: to change it, the token is removed and
    another created.

    `last_used_on` is a day rather than a moment, so it is written once a day rather than on
    every request.
    """

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="api_tokens")
    name = models.CharField(max_length=API_TOKEN_NAME_LENGTH)
    token_hash = models.CharField(max_length=64, unique=True)
    created_at = models.DateTimeField(default=now_in_poland, editable=False)
    last_used_on = models.DateField(null=True, blank=True)
    can_write = models.BooleanField(default=False)

    def __str__(self) -> str:
        return f"ApiToken: {self.user.username}, {self.name}"


class UserKey(models.Model):
    """The account's data key, which seals its KSeF tokens, kept only wrapped under its password.

    `wrapped` is the data key encrypted under a key derived from the password with Argon2id over
    `salt`, at the cost the three `argon2_` fields record (wad/keys.py), so this row opens nothing
    without the password.
    """

    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="user_key")
    salt = models.BinaryField(max_length=16)
    wrapped = models.BinaryField()
    argon2_memory_kib = models.PositiveIntegerField()
    argon2_iterations = models.PositiveIntegerField()
    argon2_lanes = models.PositiveIntegerField()

    def __str__(self) -> str:
        return f"UserKey: {self.user.username}"


# How long an invitation can be taken up for.
INVITE_LIFETIME = datetime.timedelta(days=14)


class Invite(models.Model):
    """An invitation to sign up, for one email address and good for one account.

    Only its hash is kept, so the link it was sent as cannot be read back out of a database.
    """

    email = models.EmailField()
    token_hash = models.CharField(max_length=64, unique=True)
    created_at = models.DateTimeField(default=now_in_poland, editable=False)
    expires_at = models.DateTimeField()
    used_at = models.DateTimeField(null=True, blank=True)
    used_by = models.ForeignKey(  # ty: ignore[deprecated]
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.CASCADE, related_name="invites_used"
    )

    def __str__(self) -> str:
        return f"Invite: {self.email}"


class CalendarToken(models.Model):
    """The credential a calendar client subscribes with, and what the feed under it carries.

    Two kinds of date go out on one URL and they are not wanted by the same people: the days
    off booked against contracts, and the dates a taxpayer's years carry. Either can be left
    out without the URL changing, so a client already subscribed reads the choice as it stands
    on its next poll. Both left out is a calendar that goes out empty, which is how a
    subscription is silenced without being replaced.

    Only the token's hash is kept, so a copy of the database opens no feed, and the URL is shown
    only when it is created.
    """

    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="calendar_token")
    token_hash = models.CharField(max_length=64, unique=True)
    includes_time_off = models.BooleanField(default=True)
    includes_deadlines = models.BooleanField(default=True)

    def __str__(self) -> str:
        return f"CalendarToken: {self.user.username}"


# The longest key a notification is stored under (`wad.notifications.Notification.key`).
NOTIFICATION_KEY_LENGTH = 100


class NotificationState(models.Model):
    """What an account did with one of the bell's notifications, stored under the notification's
    key (`wad.notifications`): when it was seen, and when it was emailed. The notifications
    themselves are worked out from the records each time, so a row outlives one that is settled,
    and one that comes back is neither new nor emailed again.

    A row is written once the notification is seen or emailed, by an upsert naming only its own
    field, so the bell and the reminder run never write over each other.
    """

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="notification_states")
    key = models.CharField(max_length=NOTIFICATION_KEY_LENGTH)
    seen_at = models.DateTimeField(null=True, blank=True)
    emailed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints: ClassVar = [
            models.UniqueConstraint(fields=["user", "key"], name="unique_notification_state_per_user_key"),
        ]

    def __str__(self) -> str:
        return f"NotificationState: {self.user.username}, {self.key}"


class EmailReminders(models.Model):
    """Which kinds of reminder email the account gets (`wad.notifications.send_reminders`). An
    account without a row gets every kind."""

    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="email_reminders")
    tax_dates = models.BooleanField(default=True)
    overdue_invoices = models.BooleanField(default=True)
    # The kinds the add-ons send (`addons.Addon.email_kinds_for`) that the account turned off, by their keys.
    addon_kinds_off = models.JSONField(default=list, blank=True)

    def __str__(self) -> str:
        return f"EmailReminders: {self.user.username}"

    def gets(self, addon_kind: str) -> bool:
        """Whether the account gets one of the add-ons' kinds."""
        return addon_kind not in self.addon_kinds_off


class WrongCodes(models.Model):
    """How many wrong two-factor codes the account was given on a day (`throttle.count_wrong_code`),
    from the app or recovery codes, at login or asked for again. A row only for an account given one,
    deleted with the next wrong code any account is given on a later day.

    Kept here and not in the cache, which drops counts when it is full and loses them all when the
    process restarts."""

    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="wrong_codes")
    day = models.DateField()
    count = models.PositiveIntegerField(default=0)

    # Whether a password reset has started the count again that day (`throttle.forgive_wrong_codes`).
    forgiven = models.BooleanField(default=False)

    def __str__(self) -> str:
        return f"WrongCodes: {self.user.username}, {self.count} on {self.day}"


class MailLimit(models.Model):
    """How many invoice and reminder emails the account can send its buyers in a day, where staff
    set it on the Accounts page. An account without a row has the default (`DefaultMailLimit`)."""

    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="mail_limit")
    per_day = models.PositiveIntegerField()

    def __str__(self) -> str:
        return f"MailLimit: {self.user.username}, {self.per_day}"


class DefaultMailLimit(models.Model):
    """How many invoice and reminder emails an account without its own `MailLimit` can send its
    buyers in a day, as staff set it on the Accounts page. One row, written the first time it is
    set; until then the setting EMAILS_PER_DAY."""

    ONLY = 1

    id = models.PositiveSmallIntegerField(primary_key=True, default=ONLY)
    per_day = models.PositiveIntegerField()

    def __str__(self) -> str:
        return f"DefaultMailLimit: {self.per_day}"


class KsefEnvironment(models.TextChoices):
    """The three KSeF the Ministry of Finance runs, which are separate systems.

    A token, a certificate and a set of permissions belong to the one they were created
    in and open nothing in the others, so the choice of environment carries the choice of
    credential with it.
    """

    TEST = "TEST", "Test"
    DEMO = "DEMO", "Demo"
    PRODUCTION = "PRODUCTION", "Production"


class TaxForm(models.TextChoices):
    """How a Polish taxpayer's income tax is worked out, chosen once a year for the whole business.

    Ryczałt is the only one built. Liniowy and skala are named on the form as coming.
    """

    RYCZALT = "ryczalt", "Ryczałt"


class InsuredElsewhere(models.TextChoices):
    """What beside the business insures a sole trader, leaving the business owing ZUS the health
    contribution alone (ustawa o sus).

    A job whose base is the minimum wage or more, art. 9 ust. 1 and 1a, two part-time ones counted
    together. A right to an emerytura or a renta, art. 9 ust. 5, but for a renta z tytułu
    niezdolności do pracy, under which ust. 4c keeps the social contributions due, and a renta
    socjalna, which is no renta here (example 30 of ZUS's guide for sole traders).
    """

    JOB = "job", "A job (umowa o pracę) paying at least the minimum wage"
    EMERYTURA = "emerytura", "An emerytura"
    RENTA = "renta", "A renta, except z tytułu niezdolności do pracy or socjalna"


class Seller(models.Model):
    """A taxpayer the user issues invoices as.

    One seller may bill several contracts, so its identity and its credential live here
    rather than being repeated per contract. Its KSeF token is a secret: the standing power
    to issue invoices under this NIP until revoked, stored sealed and never sent back to the
    browser.

    A seller entered only so a contract kept for its days off has one invoices nothing here,
    and a Polish one may keep its taxes elsewhere: two switches, so neither asks for what it
    does not use.
    """

    # The reverse relations Django adds at runtime, declared for the type checker.
    contribution_payments: RelatedManager[ContributionPayment]
    contribution_holidays: RelatedManager[ContributionHoliday]
    sick_leaves: RelatedManager[SickLeave]
    contribution_declarations: RelatedManager[ContributionDeclaration]
    zus_registrations: RelatedManager[ZusRegistration]
    tax_payments: RelatedManager[TaxPayment]
    register_entries: RelatedManager[RegisterEntry]
    filings: RelatedManager[Filing]
    tax_returns: RelatedManager[TaxReturn]
    vat_ue_returns: RelatedManager[VatUeReturn]
    vat_payments: RelatedManager[VatPayment]
    vat_returns: RelatedManager[VatReturn]
    purchases: RelatedManager[Purchase]
    contracts: RelatedManager[Contract]
    invoices: RelatedManager[Invoice]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="sellers")
    name = models.CharField(max_length=512)
    # Required by the form while invoicing is enabled, and by an invoice before it is issued.
    address = models.CharField(max_length=512, blank=True, default="")
    country = models.CharField(max_length=2, default=POLAND)

    # Whether invoices are issued as this seller here. Off, every contract under it has its
    # invoicing off too.
    invoicing_enabled = models.BooleanField(default=True)

    # Whether this taxpayer's ryczałt, składki, revenue register and JPK_EWP are kept here, and
    # under which form of taxation. Only a seller established in Poland has them, and only while
    # it invoices here; every contract under it then has its invoicing on, so all of its revenue
    # reaches the register.
    taxes_enabled = models.BooleanField(default=False)
    tax_form = models.CharField(max_length=10, choices=TaxForm.choices, default=TaxForm.RYCZALT)
    nip = models.CharField(max_length=10, blank=True, default="")
    # Any other identifiers, printed on the document as written below the NIP, which is printed
    # from its own field and sent to KSeF as structured data. A NIP written here too is printed once.
    tax_ids = models.TextField(blank=True, default="")

    # The credential this taxpayer issues with, in the KSeF the deployment talks to. A token
    # opens only the environment it was created in, so a deployment pointed elsewhere needs a
    # different one here. The token a rehearsal authenticates with is not kept: demo revokes
    # its credentials along with its data, so one stored here would be stale before it was
    # wanted, and it is asked for at the moment it is used instead.
    #
    # Sealed under the owner's data key (wad/keys.py), which only the owner's password or a
    # logged-in session opens, so a copy of the database alone does not open it.
    # Empty when there is none.
    ksef_token_sealed = models.BinaryField(blank=True, default=b"")

    # Where a buyer's reply to an invoice lands: the Reply-To of every invoice mailed for this
    # seller, which comes from the instance's own address under the seller's name.
    email = models.EmailField(blank=True, default="")

    # Who the taxpayer is as a person, which JPK_EWP asks for and an invoice does not: its
    # Podmiot1 identifies a sole trader by name and date of birth rather than by the trading
    # name printed on the document. kod_urzedu is the tax office the file is addressed to,
    # from the enumeration the schema imports.
    first_name = models.CharField(max_length=30, blank=True, default="")
    last_name = models.CharField(max_length=81, blank=True, default="")
    date_of_birth = models.DateField(null=True, blank=True)
    kod_urzedu = models.CharField(max_length=4, blank=True, default="")

    # The day the taxpayer's registration as a VAT-UE taxpayer (VAT-R part C.3) took effect, as the
    # office's VAT-5UE confirms it. It gates nothing: a month with services to EU businesses owes
    # its VAT-UE whether or not the taxpayer registered, and its page says registration was due.
    vat_ue_registered_from = models.DateField(null=True, blank=True)

    # The day the taxpayer's registration as an active VAT payer (czynny) took effect, filing JPK_V7M
    # monthly. Empty while it is not registered. Purchases from foreign suppliers are entered from
    # this day (`wad/purchases.py`), and a registration on or before the day the 2026 books were
    # opened makes JPK_EWP due for 2026 (`obligations.owes_jpk_ewp`).
    vat_registered_from = models.DateField(null=True, blank=True)

    # The days the registrations since taken off or moved later took effect, in order
    # (`vat_exemption.former_registrations`). The exemption one ended can't be used again until a full
    # year after that one, if it was used (art. 113 ust. 11 of the VAT act).
    former_vat_registrations = models.JSONField(default=list, blank=True)

    # The VAT the last JPK_V7M filed elsewhere carried over (its P_62), which the first month covered
    # here takes over where it is later than the registration. Empty until answered, and set aside
    # when the start date or the first month changes, as the joining wizard's answers are.
    vat_carried_in = models.PositiveBigIntegerField(null=True, blank=True)

    # Where the taxpayer lives now, which PIT-28 states (part B, AdresZamieszkania) and nothing
    # else here does. Kept apart from the address printed on invoices, which may be another one
    # and is two rows of free text that cannot be split reliably into these. A Polish address, in
    # the form's own parts: a taxpayer filing PIT-28 lives in Poland.
    residence_voivodeship = models.CharField(
        max_length=RESIDENCE_LENGTHS["residence_voivodeship"], blank=True, default=""
    )
    residence_county = models.CharField(max_length=RESIDENCE_LENGTHS["residence_county"], blank=True, default="")
    residence_commune = models.CharField(max_length=RESIDENCE_LENGTHS["residence_commune"], blank=True, default="")
    residence_street = models.CharField(max_length=RESIDENCE_LENGTHS["residence_street"], blank=True, default="")
    residence_building = models.CharField(max_length=RESIDENCE_LENGTHS["residence_building"], blank=True, default="")
    residence_unit = models.CharField(max_length=RESIDENCE_LENGTHS["residence_unit"], blank=True, default="")
    residence_town = models.CharField(max_length=RESIDENCE_LENGTHS["residence_town"], blank=True, default="")
    residence_postcode = models.CharField(max_length=RESIDENCE_LENGTHS["residence_postcode"], blank=True, default="")

    # Who the payer is to ZUS, which a DRA states beside the name and date of birth above. A
    # DRA whose blok II differs from what ZUS registered is imported into ePłatnik with a ZUS
    # ZIPA beside it, a change to that registration, so each is copied from eZUS rather than
    # derived: the nazwa skrócona ZUS holds need not be the trading name above. Kept as typed;
    # ZUS holds names in capitals, and the DRA is where they are written that way.
    pesel = models.CharField(max_length=11, blank=True, default="")
    regon = models.CharField(max_length=14, blank=True, default="")
    short_name = models.CharField(max_length=31, blank=True, default="")

    # The day the business started, which is the day it started owing contributions. A month
    # is insured because the activity was carried on in it, not because it billed anything: a
    # taxpayer who started in January and raised a first invoice in March still owes January
    # and February. Without it the schedule can only start where the revenue does.
    business_started_on = models.DateField(null=True, blank=True)

    # The business's PKD codes as CEIDG holds them, its main one first ("6210B"), and the version of
    # PKD they are in ("2007" or "2025"). Filled by Find my business. Empty where the register was
    # never asked.
    pkd_codes = models.JSONField(default=list, blank=True)
    pkd_version = models.CharField(max_length=4, blank=True, default="")

    # The first of the first month whose taxes are kept here, asked when taxes are turned on. A
    # taxpayer who joins mid-year filed and paid the months before it elsewhere, so none of them is
    # listed as owing anything, and neither is a year before it. Never before the month the
    # business started. Empty where it was never asked, which `taxes_from` reads as that month.
    first_month = models.DateField(null=True, blank=True)

    # Where the contributions are paid. Held as the digits alone, however it was entered, and
    # checked on the way in against what ZUS says one of its numbers contains. There is no
    # field beside it for the mikrorachunek podatkowy, that one being computed from the NIP.
    zus_account = models.CharField(max_length=32, blank=True, default="")

    # What this payer is insured under, which decides what every month from the start date
    # onwards is charged on. The two reliefs are elections made once and then spent: ulga na
    # start covers six months of art. 18 Prawo przedsiębiorców, preferencyjne składki the 24
    # months of art. 18a ustawy o sus that art. 18aa runs from the end of them. Which month
    # each covers follows arithmetically from the day the business started, so the dates are
    # worked out rather than recorded - a hand-kept history of them would be a second copy of
    # the start date, free to disagree with it.
    ulga_na_start = models.BooleanField(default=False)
    preferential_contributions = models.BooleanField(default=False)
    # Whether the two above are an answer. Only the setup wizard's ZUS step, set up later, leaves
    # them unanswered: both are then stored unticked, which would read as neither relief taken and
    # charge a new business's ulga na start months in full. Saving the seller form with its taxes
    # on answers them, ticking none being an answer too, and every other way a seller is made
    # starts answered.
    reliefs_chosen = models.BooleanField(default=True)

    # Chorobowe is voluntary, art. 11 ust. 2 ustawy o sus, and owed only where it was elected.
    # Not dated for the reason the reliefs are not: what a month was actually assessed at is
    # in the payment recorded for it, whatever the elections now say.
    chorobowe = models.BooleanField(default=False)

    # What else insures the payer (`InsuredElsewhere`), from which day and, where it has ended or
    # will, to which: a job's last day. Empty where the business alone does. One period is kept, so
    # a second job after a break takes the first's place.
    insured_elsewhere = models.CharField(max_length=9, choices=InsuredElsewhere.choices, blank=True, default="")
    insured_elsewhere_from = models.DateField(null=True, blank=True)
    insured_elsewhere_until = models.DateField(null=True, blank=True)

    # Whether the joining mid-year wizard's First month was saved (wad/joining.py). Set aside with the
    # wizard's other answers when the start date or the first month changes (`joining.set_aside`).
    joining_first_month_confirmed = models.BooleanField(default=False)

    # Whether the joining mid-year wizard's Paid for <year before> was saved (wad/joining.py), which
    # puts the step in progress until December's składki are recorded. Cleared with the wizard's
    # other answers.
    joining_year_before_saved = models.BooleanField(default=False)

    # Whether Paid for <year before> says December's składki of the year before were paid in that
    # December, or not paid: the first month's year then has no payment of them to deduct, and the
    # step is done without one. Cleared with the wizard's other answers.
    joining_no_december_payment = models.BooleanField(default=False)

    # Paid to ZUS's answer to whether every month handled elsewhere was paid in full in the month
    # after it (wad/joining.py): kept only to show the answer again, nothing where it is not
    # answered. Cleared with the wizard's other answers.
    joining_zus_answer = models.BooleanField(null=True, default=None)

    # Earlier revenue's answer to where the register of the months handled elsewhere was kept
    # (`views.REVENUE_WAYS`), saved by Continue and by the way in it gives: kept only to show the
    # answer again, nothing where it is not answered. Cleared with the wizard's other answers.
    joining_register_kept = models.CharField(max_length=5, blank=True, default="")

    # The digest of the entries Earlier revenue's check was passed for (`joining.revenue_revision`),
    # by Continue on the check or the answer that there was no revenue: the step is done while the
    # entries' digest is still this one. Empty until then, and cleared with the wizard's other
    # answers.
    joining_revenue_checked = models.CharField(max_length=64, blank=True, default="")

    # The ryczałt paid for the months handled elsewhere that have no payment recorded on their
    # page, as Ryczałt paid stores it (wad/joining.py): one total, which the first month's year adds
    # to the ryczałt paid its PIT-28 states (P_236). Nothing until the step is saved, and cleared
    # with the wizard's other answers.
    earlier_ryczalt_paid = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)

    # The digest of the months Ryczałt paid's total was saved for (`joining.RyczaltPaid.figures`),
    # by the step or Check e-Urząd Skarbowy: the step is done while the months' digest is still
    # this one. Empty until then, and cleared with the wizard's other answers.
    joining_ryczalt_checked = models.CharField(max_length=64, blank=True, default="")

    # Whether Check DRAs imported a KEDU file, which marks the step done. Cleared with the wizard's
    # other answers.
    joining_dras_checked = models.BooleanField(default=False)

    # The digest of the months and the total Check e-Urząd Skarbowy stored
    # (`joining.RyczaltPaid.revision`): the step is done while the digest is still this one. Empty
    # until then, and cleared with the wizard's other answers.
    joining_tax_office_checked = models.CharField(max_length=64, blank=True, default="")

    # The wizard's answers given for other dates, each set with the start date and first month it was
    # given for (`joining.set_aside`): going back to those dates takes them up again.
    joining_set_aside = models.JSONField(default=list, blank=True, encoder=DjangoJSONEncoder)

    created_at = models.DateTimeField(default=now_in_poland, editable=False)

    class Meta:
        ordering: ClassVar = ["name"]

    def __str__(self) -> str:
        return self.name

    @property
    def mikrorachunek(self) -> str:
        """Where this taxpayer's ryczałt is paid. Empty until it has a NIP to generate it from.

        Nothing but a Polish taxpayer has one, so naming another country leaves it empty the
        way it leaves the NIP itself empty.
        """
        return nrb.mikrorachunek(self.nip) if self.country == POLAND else ""

    @property
    def can_reach_ksef(self) -> bool:
        """Whether this seller has everything KSeF needs of it."""
        return self.country == POLAND and bool(self.nip and self.name and self.address and self.ksef_token_sealed)

    @property
    def keeps_taxes(self) -> bool:
        """Whether this taxpayer's Polish taxes are kept here."""
        return self.country == POLAND and self.taxes_enabled

    @property
    def taxes_from(self) -> datetime.date | None:
        """The first of the first month whose obligations are listed here: `first_month`, or the
        month the business started where none was asked. Nothing without a start date."""
        if self.business_started_on is None:
            return None

        return self.first_month or self.business_started_on.replace(day=1)

    def handled_elsewhere(self, month: datetime.date) -> bool:
        """Whether `month`, its first day, was invoiced, filed and paid elsewhere: the taxpayer keeps
        its taxes here from a first month after the month its business started, and `month` comes
        before it. A first month that is the month the business started leaves nothing elsewhere."""
        started = self.business_started_on
        first = self.first_month
        if not self.keeps_taxes or started is None or first is None or first <= started.replace(day=1):
            return False

        return month < first

    @property
    def on_ryczalt(self) -> bool:
        """Whether this taxpayer is taxed on ryczałt here, so each of its contracts has a rate."""
        return self.keeps_taxes and self.tax_form == TaxForm.RYCZALT

    @property
    def keeps_vat(self) -> bool:
        """Whether this taxpayer's VAT is kept here: its taxes are, and it is registered as an active
        VAT payer, from a day that may still be to come."""
        return self.keeps_taxes and self.vat_registered_from is not None

    def charges_vat_on(self, day: datetime.date) -> bool:
        """Whether its sale in Poland whose VAT falls due on `day` is taxed: it is registered as an
        active VAT payer by then. Before that the sale is exempt (art. 113 of the VAT act)."""
        return self.vat_registered_from is not None and self.vat_registered_from <= day

    @property
    def missing_for_jpk(self) -> list[str]:
        """What this seller still needs before a JPK_EWP can name it. Empty when it needs nothing.

        Each is named rather than counted, because each is something its owner can go and
        fill in, and the file is refused until all of them are there.
        """
        required = [
            (self.nip, "NIP"),
            (self.first_name, "first name"),
            (self.last_name, "last name"),
            (self.date_of_birth, "date of birth"),
            (self.kod_urzedu, "tax office"),
        ]

        return [description for value, description in required if not value]

    @property
    def missing_for_pit28(self) -> list[str]:
        """What this seller still needs before a PIT-28 can name it, named as `missing_for_jpk` names
        what a register needs: the same identity, and where the taxpayer lives. A street and a
        flat number are not among them, a village address having neither.
        """
        required = [
            (self.residence_voivodeship, "województwo"),
            (self.residence_county, "powiat"),
            (self.residence_commune, "gmina"),
            (self.residence_building, "house number"),
            (self.residence_town, "town"),
            (self.residence_postcode, "postcode"),
        ]

        return self.missing_for_jpk + [description for value, description in required if not value]

    @property
    def missing_for_jpk_v7m(self) -> list[str]:
        """What this seller still needs before a JPK_V7M can name it: what a register needs, and the
        email its Podmiot1 requires."""
        return self.missing_for_jpk + ([] if self.email else ["email"])

    @property
    def missing_for_vat_ue(self) -> list[str]:
        """What this seller still needs before a VAT-UE can name it: what a register needs, its
        Podmiot1 naming the taxpayer by the same four details and no address."""
        return self.missing_for_jpk

    @property
    def missing_for_dra(self) -> list[str]:
        """What this seller still needs before a month's DRA can be written as a file.

        Named the way `missing_for_jpk` names what a register needs. A name longer than the DRA
        takes is named too: the form's columns are wider than its fields, and a name cut to fit
        is a name ZUS does not hold. Measured in the capitals the DRA writes it in, which can be
        longer than the name as typed: "ß" is "SS".
        """
        required = [
            (self.nip, "NIP"),
            (self.regon, "REGON"),
            (self.pesel, "PESEL"),
            (self.short_name, "nazwa skrócona"),
            (self.last_name, "last name"),
            (self.first_name, "first name"),
            (self.date_of_birth, "date of birth"),
        ]
        missing = [description for value, description in required if not value]

        if len(self.short_name.upper()) > DRA_SHORT_NAME_LENGTH:
            missing.append(f"nazwa skrócona of at most {DRA_SHORT_NAME_LENGTH} characters")
        if len(self.last_name.upper()) > DRA_SURNAME_LENGTH:
            missing.append(f"last name of at most {DRA_SURNAME_LENGTH} characters")
        if len(self.first_name.upper()) > DRA_FIRST_NAME_LENGTH:
            missing.append(f"first name of at most {DRA_FIRST_NAME_LENGTH} characters")

        return missing

    @property
    def missing_for_contributions(self) -> list[str]:
        """What this seller still needs before a month's contributions can be worked out.

        Named the way `missing_for_jpk` names what a register needs, and for the same reason:
        each is something its owner can go and fill in, and a month says nothing until they
        have. Not having taken a relief is an answer, but only once it was given: reliefs the
        setup wizard left for later (`reliefs_chosen`) are missing until the seller form is saved.
        """
        required = [
            (self.business_started_on, "the day the business started"),
            (self.reliefs_chosen, "the ZUS reliefs"),
        ]

        return [description for value, description in required if not value]


class ContributionPayment(models.Model):
    """A ZUS payment, as the taxpayer made it.

    Entered by hand: ZUS publishes no filing API for a sole trader, so nothing here can go and
    look. Kept against the seller rather than a contract, because contributions are a fact
    about the taxpayer and one taxpayer may bill several contracts.

    The date is the day the payment was made, and that is the field that matters. Art. 11
    ust. 1 and ust. 1a both work on a cash basis, so what a year deducts is what was paid
    during it - not what the year was assessed at, and not the month the payment was for.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    seller = models.ForeignKey(Seller, on_delete=models.CASCADE, related_name="contribution_payments")
    paid_on = models.DateField()
    # Recorded by the month it was made in alone, as the joining mid-year wizard asks for it:
    # paid_on is the first of that month, and the day it was made isn't known.
    month_only = models.BooleanField(default=False)

    # The first of the month whose DRA this settles, where it is known. It decides nothing
    # about the deduction, which follows paid_on above: what it says is that the month has been
    # settled, which is what the schedule shows. Empty on a payment recorded against no
    # particular month.
    covers = models.DateField(null=True, blank=True)

    # The year whose annual health settlement this pays, where it pays one. The settlement
    # recomputes every insured month of a year at the band the year ended in, so it belongs to
    # the year rather than to any of its months - it rides in the DRA for April without being
    # April's contribution. Empty on every other payment.
    settles_year = models.PositiveIntegerField(null=True, blank=True)

    # Split, because they are deducted differently: the four social insurances in full under
    # art. 11 ust. 1, FP and FS not at all (art. 26 ust. 1 pkt 2 lit. a of the PIT act names the
    # insurances alone), and the health contribution at half under art. 11 ust. 1a.
    social = models.DecimalField(max_digits=12, decimal_places=2, default=decimal.Decimal(0))
    funds = models.DecimalField(max_digits=12, decimal_places=2, default=decimal.Decimal(0))
    health = models.DecimalField(max_digits=12, decimal_places=2, default=decimal.Decimal(0))

    # What an earlier month's overpayment for zasiłek chorobowy covered of the month's składki społeczne,
    # and of its FP and FS, so that less of each was transferred (`contributions.credited`). Where part of
    # that overpayment paid the earlier month's own składka zdrowotna, credited_health is that part, which
    # this payment's health is more by.
    credited_social = models.DecimalField(max_digits=12, decimal_places=2, default=decimal.Decimal(0))
    credited_funds = models.DecimalField(max_digits=12, decimal_places=2, default=decimal.Decimal(0))
    credited_health = models.DecimalField(max_digits=12, decimal_places=2, default=decimal.Decimal(0))

    created_at = models.DateTimeField(default=now_in_poland, editable=False)

    class Meta:
        ordering: ClassVar = ["-paid_on", "-created_at"]

    def __str__(self) -> str:
        return f"ZUS {self.paid_on}: {self.social} + {self.funds} + {self.health}"

    @property
    def total(self) -> decimal.Decimal:
        """The whole transfer: what settles a month's DRA."""
        return self.social + self.funds + self.health


class ContributionHoliday(models.Model):
    """A month ZUS granted wakacje składkowe for, art. 17a ustawy o sus.

    On application, one calendar month a year is free of the payer's own pension, disability,
    accident and sickness contributions and of FP and FS, the state paying all of them. The
    base is not pro-rated - it stays the lowest one applicable to the payer - and the health
    contribution is not covered, so a granted month still owes it in full.

    Dated rather than derived, unlike everything on the seller: which month is claimed is a
    choice made in an application ZUS grants or refuses, and no rule produces it. One a year is
    the statutory limit and a month owing no social contributions cannot be claimed at all, both of which
    are checked where the month is recorded; the schema carries only the per-month uniqueness.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    seller = models.ForeignKey(Seller, on_delete=models.CASCADE, related_name="contribution_holidays")

    # The first of the granted month, the day in it carrying no meaning.
    month = models.DateField()

    # Recorded with December's składki of the year before the first month's year, on that year's
    # Overview, which has no month page to record the grant on, and taken off with them. A grant
    # recorded on a month page stands alone.
    with_december_payment = models.BooleanField(default=False)

    created_at = models.DateTimeField(default=now_in_poland, editable=False)

    class Meta:
        ordering: ClassVar = ["-month"]
        constraints: ClassVar = [
            models.UniqueConstraint(fields=["seller", "month"], name="unique_holiday_per_month"),
        ]

    def __str__(self) -> str:
        return f"Wakacje składkowe {self.month:%Y-%m}"


class SickLeave(models.Model):
    """The days of a month ZUS pays the seller zasiłek chorobowy or świadczenie rehabilitacyjne for,
    which the lowest base falls by (art. 18 ust. 10 ustawy o sus, and art. 4 pkt 4, which counts
    the świadczenie among the zasiłki).

    Entered rather than worked out: only ZUS says which days it pays for, after the 90 days of
    waiting (art. 4 ust. 1 pkt 2 ustawy zasiłkowej) and its other conditions. Calendar days, as the
    base is divided by them, so days off booked in a contract, which are working days, are not these.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    seller = models.ForeignKey(Seller, on_delete=models.CASCADE, related_name="sick_leaves")

    # The first of the month, the day in it carrying no meaning.
    month = models.DateField()
    days = models.PositiveSmallIntegerField()

    # When this number of days was entered: a payment recorded or made before then was made without them
    # (`contributions.overpaid`).
    entered_at = models.DateTimeField(default=now_in_poland, editable=False)

    class Meta:
        ordering: ClassVar = ["-month"]
        constraints: ClassVar = [
            models.UniqueConstraint(fields=["seller", "month"], name="unique_sick_leave_per_month"),
        ]

    def __str__(self) -> str:
        return f"Zasiłek {self.month:%Y-%m}: {self.days}"


class ContributionDeclaration(models.Model):
    """A month's ZUS DRA as it was filed: the day it went, and the health contribution it declared.

    Filed every month by the 20th, art. 47 ust. 1 pkt 4 ustawy o sus, under ulga na start too,
    when it declares the health contribution alone. The exemption a payer insuring only
    themselves once had, art. 47 ust. 2a, was repealed with effect from 2022, and ryczałt has
    no exception of its own. The DRA is filed in eZUS, which offers no interface a sole trader
    can reach, so what is kept here is that it went, and the składka zdrowotna it declared: the
    annual settlement charges the year's contribution less what the monthly DRAs declared
    (art. 81 ust. 2j ustawy o świadczeniach), which a payment recorded late or a corrected invoice
    can move away from what this application works out for the month afterwards.

    Separate from the payment because the two are separate acts, and doing one is no evidence
    of the other: a transfer ZUS receives with no declaration behind it is allocated against
    the last one it holds. One per month, a correcting DRA replacing what is recorded rather
    than joining it, the way a corrected PIT-28 does.

    A month before the seller's first month in Work Another Day filed its DRA elsewhere, at a figure
    worked out there, and such a DRA is entered for that figure alone, so its date may be missing.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    seller = models.ForeignKey(Seller, on_delete=models.CASCADE, related_name="contribution_declarations")

    # The first of the month the DRA declares, the day in it carrying no meaning.
    month = models.DateField()
    # Empty on a DRA filed elsewhere and entered for its health contribution alone, which is no
    # record of the month having been filed here.
    filed_on = models.DateField(null=True, blank=True)

    # The health contribution the DRA declared: recorded with its filing, or entered alone for a
    # month before the first month in Work Another Day. Empty on a filing recorded before the
    # figure was kept, which takes the figure worked out.
    health = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    # Whether `health` was worked out here for a month handled elsewhere paid without its DRA's
    # figure entered, by the joining mid-year wizard's Paid to ZUS or a payment recorded on the
    # month's page, rather than entered or imported from the DRA. It is what the payment was
    # divided by, so it is taken off with the month's last payment.
    worked_out = models.BooleanField(default=False)
    # The przychód from 1 January to the end of the month that the DRA stated (blok XI, p13), less
    # the social contributions paid by then, kept with the figure an import took. Empty where no DRA
    # was imported, where it stated none or set the band by the year before's przychód, and on a DRA
    # imported before this was kept.
    revenue = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)

    created_at = models.DateTimeField(default=now_in_poland, editable=False)

    class Meta:
        ordering: ClassVar = ["-month"]
        constraints: ClassVar = [
            models.UniqueConstraint(fields=["seller", "month"], name="unique_declaration_per_month"),
        ]

    def __str__(self) -> str:
        return f"ZUS DRA {self.month:%Y-%m} (filed {self.filed_on or 'elsewhere'})"


class ZusRegistration(models.Model):
    """The ZUS ZWUA, with ZUS ZUA or ZUS ZZA, a change of regime or of kod tytułu ubezpieczenia asks
    for, recorded as filed: the change, by the day it takes effect and the regimes it moves from and
    to, with the kod tytułu of each, and the day the forms went.

    Filed in eZUS, like the DRA, so all that is kept is that they went. Keyed by both regimes and
    both codes as well as the day: a start date, reliefs, or a job or a pension entered differently
    after the forms went can change what is left or joined that same day, which takes other forms,
    and those recorded no longer stand for that change.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    seller = models.ForeignKey(Seller, on_delete=models.CASCADE, related_name="zus_registrations")

    # The day the change takes effect, which both forms are dated.
    effective_on = models.DateField()
    # The regimes the change moves from and to, as `contributions.Regime` names them.
    leaves = models.CharField(max_length=20)
    joins = models.CharField(max_length=20)
    # The kod tytułu ubezpieczenia of the ZUS ZWUA, and of the ZUS ZUA or ZUS ZZA.
    leaves_code = models.CharField(max_length=8)
    joins_code = models.CharField(max_length=8)
    filed_on = models.DateField()

    created_at = models.DateTimeField(default=now_in_poland, editable=False)

    class Meta:
        ordering: ClassVar = ["-effective_on"]
        constraints: ClassVar = [
            models.UniqueConstraint(
                fields=["seller", "effective_on", "leaves", "joins", "leaves_code", "joins_code"],
                name="unique_registration_per_change",
            ),
        ]

    def __str__(self) -> str:
        return f"ZUS registration {self.effective_on:%Y-%m-%d} (filed {self.filed_on})"


class TaxPayment(models.Model):
    """A ryczałt payment, as the taxpayer made it.

    Entered by hand for a plainer reason than a contribution is: a ryczałt payment is a
    transfer to the mikrorachunek podatkowy and nothing is filed with it, so there is no
    submission anywhere to go and read back.

    Unlike a contribution it changes no base and no monthly figure, art. 11 deducting
    contributions rather than tax. What it settles is the balance PIT-28 states, which is the
    year's tax less the ryczałt already paid for that year's months - so the month covered
    decides which year a payment belongs to, where a contribution's own year is the one it was
    paid in.

    The balance itself, the transfer a filed PIT-28 leaves to make (art. 21 ust. 2), is one of
    these too, against the year rather than a month (`settles_year`).
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    seller = models.ForeignKey(Seller, on_delete=models.CASCADE, related_name="tax_payments")

    # The first of the month the payment is for, the day in it carrying no meaning. A month
    # may be settled in more than one transfer, so several payments can name the same one.
    # Empty on the balance of a year's PIT-28.
    covers = models.DateField(null=True, blank=True)
    # The year whose PIT-28 balance this pays, where it pays one. It is no month's ryczałt, so
    # the return, which takes off what was paid for the months, does not count it. Empty on
    # every other payment.
    settles_year = models.PositiveIntegerField(null=True, blank=True)
    paid_on = models.DateField()
    amount = models.DecimalField(max_digits=12, decimal_places=2)

    created_at = models.DateTimeField(default=now_in_poland, editable=False)

    class Meta:
        ordering: ClassVar = ["-covers", "-paid_on"]

    def __str__(self) -> str:
        if self.covers is None:
            return f"PIT-28 {self.settles_year}: {self.amount}"

        return f"Ryczałt {self.covers:%Y-%m}: {self.amount}"


class VatPayment(models.Model):
    """A transfer of a month's VAT to the mikrorachunek podatkowy, as an active VAT payer made it.

    Apart from `TaxPayment`, whose every reader counts it as ryczałt paid: one of these among them
    would lower the balance PIT-28 states.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    seller = models.ForeignKey(Seller, on_delete=models.CASCADE, related_name="vat_payments")
    # The first of the month whose VAT it pays. A correction that raises the month's VAT is paid by
    # another, so several can name the same one.
    covers = models.DateField()
    paid_on = models.DateField()
    amount = models.DecimalField(max_digits=12, decimal_places=2)

    created_at = models.DateTimeField(default=now_in_poland, editable=False)

    class Meta:
        ordering: ClassVar = ["-covers", "-paid_on"]

    def __str__(self) -> str:
        return f"VAT {self.covers:%Y-%m}: {self.amount}"


class RegisterEntry(models.Model):
    """A row of the revenue register that is not an invoice issued here, held as JPK_EWP holds one.

    A taxpayer who joins mid-year kept the register elsewhere until the first month in Work
    Another Day, and there is one register a tax year (art. 15 ust. 1 of the ryczałt act): the
    year's JPK_EWP, its PIT-28, the health band and the settlement read the earlier months'
    entries as much as the later ones. They come over as the records the other tool kept rather
    than as totals, since totals can produce neither the file nor a month's ryczałt.

    Each column but `rate_rises` is the JPK_EWP column it becomes, and none is worked out here: the
    amount is already in PLN and the rate is the one it was taxed at. A document is dated before the first
    month, its months having been kept elsewhere, or is an invoice issued elsewhere since
    (`issued_elsewhere`). An FX difference on an earlier invoice paid later is an entry of its
    own, as JPK_EWP records one, and may fall in a later month.

    The one exception is a document in another currency, imported from KSeF or typed in: its
    amount is converted here, as an invoice issued here is, and it takes the day it was paid, from
    which the register works its FX difference out (`exchange_difference`). An uploaded row that
    replaces one keeps its currency and payment, but its amount is the one the other tool filed.
    """

    class Kind(models.TextChoices):
        DOCUMENT = "document", "Document"
        DIFFERENCE = "difference", "FX difference"

    # How it came in: typed into its form, read off a JPK_EWP uploaded from the other tool, which
    # a later upload replaces, or read off an invoice in KSeF, which a later import replaces.
    class Source(models.TextChoices):
        TYPED = "typed", "Typed"
        UPLOADED = "uploaded", "Uploaded"
        KSEF = "ksef", "KSeF"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    seller = models.ForeignKey(Seller, on_delete=models.CASCADE, related_name="register_entries")
    kind = models.CharField(max_length=10, choices=Kind.choices, default=Kind.DOCUMENT)
    source = models.CharField(max_length=10, choices=Source.choices, default=Source.TYPED)
    # An entry imported from KSeF and changed in its form since, which the next import keeps rather
    # than replacing: the rate, which no invoice states, is what a change to one usually is. An
    # upload still replaces it with the other tool's row, which is what was filed.
    changed = models.BooleanField(default=False)
    # A document typed in on the Register tab dated in a month kept here: an invoice issued outside
    # Work Another Day, such as one to a private person. It stays one wherever the first month
    # moves, where an earlier entry the first month passes over would repeat an invoice issued here
    # (`entries.stranding`).
    issued_elsewhere = models.BooleanField(default=False)

    # K_2, K_3 and K_4: the day it was entered, the day the revenue arose, and the number of the
    # document it was entered on, which for a difference is the invoice it arose on.
    entered_on = models.DateField()
    revenue_date = models.DateField()
    document = models.CharField(max_length=256)

    # K_5 to K_7, each optional in the file and so blank where it was left out.
    ksef_number = models.CharField(max_length=50, blank=True, default="")
    buyer_country = models.CharField(max_length=2, blank=True, default="")
    buyer_tax_id = models.CharField(max_length=50, blank=True, default="")

    # K_8 and K_9. Negative for a correction lowering an invoice, or a loss on exchange.
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    rate = models.DecimalField(max_digits=5, decimal_places=2)
    # Whether that rate rises over 100,000 zł a year (`RISING_RATE`), which the file doesn't state.
    rate_rises = models.BooleanField(default=False)

    # K_10.
    note = models.CharField(max_length=256, blank=True, default="")

    # The currency a document was issued in and its net amount in it, which `amount` is converted
    # from at NBP's rate for the working day before the revenue date (art. 11a ust. 1 PIT), as for
    # an invoice issued here. Blank for an entry stated in PLN, and for an uploaded one unless it
    # replaced one in another currency.
    currency = models.CharField(max_length=3, blank=True, default="")
    currency_amount = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    revenue_rate = models.DecimalField(max_digits=12, decimal_places=6, null=True, blank=True)
    revenue_rate_date = models.DateField(null=True, blank=True)

    # The day the money landed on such an invoice in another currency, and NBP's rate for the
    # working day before it (art. 24c ust. 4 PIT), as `Invoice.paid_on` and `payment_rate` hold.
    paid_on = models.DateField(null=True, blank=True)
    payment_rate = models.DecimalField(max_digits=12, decimal_places=6, null=True, blank=True)
    payment_rate_date = models.DateField(null=True, blank=True)

    created_at = models.DateTimeField(default=now_in_poland, editable=False)
    # When it was added, or a change last put it in another month's VAT (`vat_months`): a JPK_V7M made
    # before then was made without it.
    vat_months_changed_at = models.DateTimeField(default=now_in_poland, editable=False)

    class Meta:
        ordering: ClassVar = ["revenue_date", "document"]
        verbose_name_plural = "register entries"

    def __str__(self) -> str:
        return f"{self.document} {self.revenue_date}: {self.amount}"

    @property
    def taxed_at(self) -> RyczaltRate:
        """The rate as its form offers it."""
        return RyczaltRate(self.rate, self.rate_rises)

    @property
    def may_be_construction(self) -> bool:
        """Whether it is an invoice to a business in Poland at the `CONSTRUCTION_RATE`. Its VAT may then be due
        in the month it was issued in (`entered_on`), not that of its revenue."""
        return (
            self.kind == self.Kind.DOCUMENT
            and self.rate == CONSTRUCTION_RATE
            and self.buyer_country == POLAND
            and bool(self.buyer_tax_id)
        )

    @property
    def needs_issue_date(self) -> bool:
        """Whether `entered_on` has to be the day it was issued: it `may_be_construction`, and its seller
        charges VAT by now, so it may have been issued with VAT even where its revenue came before that."""
        return self.may_be_construction and self.seller.charges_vat_on(today_in_poland())

    @property
    def vat_months(self) -> set[datetime.date]:
        """The months, by their first days, whose JPK_V7M may have to state it: its revenue's where it was
        `issued_elsewhere`, and where it `may_be_construction` issued with VAT, one from the earlier register
        too, the one it was issued in."""
        days = [self.revenue_date] if self.issued_elsewhere else []
        if self.may_be_construction and self.seller.charges_vat_on(self.entered_on):
            days.append(self.entered_on)

        return {day.replace(day=1) for day in days}

    @property
    def takes_payment(self) -> bool:
        """Whether its payment is recorded on it: a document for an amount owed in a currency
        other than PLN, whose FX difference the register works out. A negative one, a correction
        lowering an invoice, is settled with the invoice it corrects."""
        return (
            self.kind == self.Kind.DOCUMENT
            and self.currency not in ("", "PLN")
            and self.currency_amount is not None
            and self.currency_amount > 0
        )

    @property
    def payment_pln(self) -> decimal.Decimal | None:
        """What the net amount was worth on the day it was paid, or nothing until it is paid."""
        if self.payment_rate is None or self.currency_amount is None:
            return None

        return (self.currency_amount * self.payment_rate).quantize(GROSZ, rounding=decimal.ROUND_HALF_UP)

    @property
    def exchange_difference(self) -> decimal.Decimal | None:
        """What art. 24c PIT adds to or takes off revenue once the money has landed, as
        `Invoice.exchange_difference` says it: what it was worth when paid, less what it was
        booked at. Nothing until it is paid."""
        paid = self.payment_pln
        if paid is None:
            return None

        return paid - self.amount

    @property
    def payable_from(self) -> datetime.date:
        """The first day a payment of it can be recorded on, as `Invoice.payable_from` says it: the
        day it was entered, which an imported invoice's issue date is, or the day its revenue arose
        where that is earlier."""
        return min(self.entered_on, self.revenue_date)

    @property
    def difference_date(self) -> datetime.date | None:
        """The day its exchange difference arises, as `Invoice.difference_date` says it."""
        return max(self.paid_on, self.revenue_date) if self.paid_on else None


class Purchase(models.Model):
    """A supplier's invoice to an active VAT payer, in one month's JPK_V7M (`vat_month`). Checked and
    converted by `wad/purchases.py`.

    One from abroad is for services: import of services, on which the buyer accounts for the VAT itself
    (art. 17 ust. 1 pkt 4 of the VAT act), worked out from `amount_pln` and not kept. One from Poland
    (`domestic`) charges its VAT, which is only deducted. A supplier's correction is a purchase of its
    own, negative where it lowers the invoice.
    """

    # The reverse relations Django adds at runtime, declared for the type checker.
    file: PurchaseFile
    corrections: RelatedManager[Purchase]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    seller = models.ForeignKey(Seller, on_delete=models.CASCADE, related_name="purchases")

    supplier_name = models.CharField(max_length=256)
    supplier_country = models.CharField(max_length=2)
    # A member state's VAT number without its prefix, in capitals, Poland's being the NIP, or another
    # country's tax number as typed. Always there for a supplier in a member state.
    supplier_vat_number = models.CharField(max_length=30, blank=True, default="")
    description = models.CharField(max_length=256, blank=True, default="")

    invoice_number = models.CharField(max_length=256)
    invoice_date = models.DateField()
    # The day the invoice came in, where it came later than its date: JPK_V7M's DataWplywu.
    received_on = models.DateField(null=True, blank=True)

    # The last day of the period billed, or the day a one-off service was delivered.
    service_end = models.DateField()
    # What an imported invoice states as that day, as `service_end` can be changed: for an advance, the day of
    # its last payment, when the VAT on it fell due, whatever period it is for (`reading._service_end`). Empty for
    # one typed, or imported before this was kept, until the next import.
    stated_service_end = models.DateField(null=True, blank=True)
    paid_on = models.DateField(null=True, blank=True)

    # The number KSeF gave an invoice from Poland, or nothing for one issued outside it.
    ksef_number = models.CharField(max_length=50, blank=True, default="")
    # Imported from KSeF (`wad/purchase_import.py`), so it stays as the invoice states it: only the
    # answers about its VAT, the period's end, the payment date and the month change (`purchases.submitted`).
    from_ksef = models.BooleanField(default=False)
    # The one invoice an imported correction names, where it is here: its VAT is deducted as that
    # invoice's is, in the same month where that is later (`purchases.answer`).
    corrects = models.ForeignKey("self", on_delete=models.SET_NULL, null=True, blank=True, related_name="corrections")
    # What the correction names that invoice by, as it can be imported first: its issue date, its number, and
    # its KSeF number where it has one.
    corrects_date = models.DateField(null=True, blank=True)
    corrects_number = models.CharField(max_length=256, blank=True, default="")
    corrects_ksef_number = models.CharField(max_length=50, blank=True, default="")

    # The invoice's total to pay. From Poland, with its VAT and any line without VAT. From abroad, with
    # any VAT of the supplier's own country on it and no Polish VAT: the base is all the supplier
    # receives (art. 29a ust. 1 of the VAT act), and the tax ust. 6 pkt 1 leaves out is read as Polish
    # VAT alone. No ruling on another country's VAT was found; this never understates it.
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    currency = models.CharField(max_length=3)

    # What an invoice from Poland states: the net of its lines with VAT, and their VAT. Two totals, as
    # JPK_V7M doesn't split either by rate. Empty for one from abroad.
    net = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    vat_charged = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)

    # Whether its VAT is deducted, as the purchase is used for the business alone, or for a car
    # (`car`). Empty while it is not answered.
    deduct = models.BooleanField(null=True, blank=True)
    # Bought for a car used privately too: half the VAT is deducted (art. 86a ust. 1 of the VAT act).
    car = models.BooleanField(default=False)
    # A fixed asset (art. 22a ust. 1 of the PIT act), which JPK_V7M states apart from the rest.
    fixed_asset = models.BooleanField(default=False)
    # The first of the month chosen to deduct the VAT of an invoice from Poland in, or nothing for the
    # usual one (`usual_vat_month`).
    deducted_in = models.DateField(null=True, blank=True)

    # What the amount, and the net of an invoice from Poland, are worth in PLN, frozen as an invoice's
    # revenue is: at NBP's rate for the last working day before `converted_on`, or at the rate an
    # imported invoice states, which has no table and no date. All but that an invoice in PLN has no
    # rate, or none. Wide enough for the largest amount at any rate.
    amount_pln = models.DecimalField(max_digits=18, decimal_places=2, null=True, blank=True)
    net_pln = models.DecimalField(max_digits=18, decimal_places=2, null=True, blank=True)
    # The VAT of an invoice from Poland in PLN, which it states in any currency (art. 106e ust. 11 of
    # the VAT act), so it is never converted here.
    vat_charged_pln = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    rate = models.DecimalField(max_digits=12, decimal_places=6, null=True, blank=True)
    rate_table = models.CharField(max_length=30, blank=True, default="")
    rate_date = models.DateField(null=True, blank=True)

    created_at = models.DateTimeField(default=now_in_poland, editable=False)

    class Meta:
        ordering: ClassVar = ["invoice_date", "invoice_number"]
        constraints: ClassVar = [
            models.UniqueConstraint(
                fields=["seller", "ksef_number"],
                condition=~models.Q(ksef_number=""),
                name="one_purchase_per_ksef_number",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.supplier_name} {self.invoice_number}"

    @property
    def domestic(self) -> bool:
        """Whether the supplier is in Poland, and so charges the VAT itself."""
        return self.supplier_country == POLAND

    @property
    def own_rate(self) -> bool:
        """Whether its PLN amounts are at the rate the invoice states, and not at NBP's."""
        return self.rate is not None and not self.rate_table

    @property
    def lowers_vat(self) -> bool:
        """Whether this is a correction taking VAT off an invoice from Poland."""
        return self.vat_charged is not None and self.vat_charged < 0

    @property
    def received(self) -> datetime.date:
        """The day the invoice came in."""
        return self.received_on or self.invoice_date

    @property
    def tax_point(self) -> datetime.date:
        """The day the VAT became due (art. 19a ust. 1, 3 and 8 of the VAT act): the day it was paid
        where that came before the service ended, and the day the service ended otherwise. What a
        supplier in Poland is taxed on as it invoices it, such as phone, energy, rent and leasing
        (ust. 5 pkt 4), is entered with the invoice's date as that end."""
        return min(self.paid_on, self.service_end) if self.paid_on else self.service_end

    @property
    def usual_vat_month(self) -> datetime.date:
        """The first of the month whose JPK_V7M states the purchase where no other is chosen.

        VAT due from the buyer is stated for its tax point. VAT charged in Poland is deducted once it
        fell due with the supplier and the invoice was received (art. 86 ust. 10 and 10b pkt 1 of the
        VAT act), and a correction lowering it takes it off in the month it was received (ust. 19a).
        """
        if not self.domestic:
            day = self.tax_point
        elif self.lowers_vat:
            day = self.received
        else:
            day = max(self.tax_point, self.received)

        return day.replace(day=1)

    @property
    def vat_month(self) -> datetime.date:
        """The first of the month whose JPK_V7M states the purchase."""
        return (self.deducted_in if self.domestic else None) or self.usual_vat_month

    @property
    def converted_on(self) -> datetime.date:
        """The day the PLN amount is worked out for: the tax point (art. 31a ust. 1 of the VAT act),
        or the day a supplier in Poland issued the invoice, where that came first (ust. 2)."""
        return min(self.invoice_date, self.tax_point) if self.domestic else self.tax_point

    @property
    def payment_date_missing(self) -> bool:
        """Whether the month, or the tax point of a purchase from abroad, may change once the payment
        date is known: there is none, and the invoice is dated before the period's end, so it may have
        been paid before that end too. One from Poland, deducted no sooner than it was received, asks
        only where the period ends in a later month than that."""
        if self.paid_on is not None:
            return False
        if self.domestic:
            asked = self.deduct is not False and not self.lowers_vat
            return asked and self.received.replace(day=1) < self.service_end.replace(day=1)

        return self.invoice_date < self.service_end

    @property
    def from_eu(self) -> bool:
        """Whether the supplier is a business in another member state, which puts the purchase in
        K_29 and K_30 of the JPK_V7M rather than in K_27 and K_28."""
        return self.supplier_country in EU_COUNTRY_CODES and bool(self.supplier_vat_number)

    @property
    def vat(self) -> decimal.Decimal | None:
        """The VAT the buyer accounts for on a purchase from abroad, to the grosz. Nothing until there
        is a PLN amount, or where the supplier charges it (`vat_charged_pln`)."""
        if self.amount_pln is None or self.domestic:
            return None

        return (self.amount_pln * VAT_RATE).quantize(GROSZ, rounding=decimal.ROUND_HALF_UP)


class PurchaseFile(models.Model):
    """The PDF of a purchase's invoice, kept apart from it so that reading purchases loads none."""

    purchase = models.OneToOneField(Purchase, on_delete=models.CASCADE, related_name="file", primary_key=True)
    name = models.CharField(max_length=255)
    content = models.BinaryField()

    def __str__(self) -> str:
        return self.name


class TaxDocument(models.Model):
    """A document filed with the Ministry of Finance: produced here, then sent or recorded by hand.

    A JPK_EWP and a PIT-28 go through the same states, and what may happen to one in each is the
    same: a refused document goes again as it was, one in flight waits for the Ministry's answer,
    and one filed stays. So the states and what they allow are kept here once, and
    `wad.submission` moves either through them.

    The bytes are kept as produced for the reason an invoice's XML is: the figures they are made
    of are recomputed every time they are read, and what was filed has to stay reproducible.
    """

    class State(models.TextChoices):
        PRODUCED = "produced", "Produced"
        SENDING = "sending", "Sending"
        FILED = "filed", "Filed"
        REJECTED = "rejected", "Rejected"

    # A refusal is the outcome of a submission that did not take, and it is almost always
    # about who is filing rather than about what is in the document, so the same document is
    # what goes again. Being in flight is in neither set: what the gateway made of a document
    # has to be established before anything else happens to it.
    SENDABLE_STATES: ClassVar = frozenset({State.PRODUCED, State.REJECTED})

    # What the document is, as a sentence names it ("JPK_EWP for 2026 ..."), and what a
    # sentence calls one of them ("Delete this file").
    FORM: ClassVar[str]
    NOUN: ClassVar[str]

    # What a document whose send lapsed says, put back to unsent (`submission.lapsed`).
    LAPSED: ClassVar[str]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    year = models.PositiveIntegerField()

    xml = models.BinaryField()
    xml_sha256 = models.CharField(max_length=64)
    produced_at = models.DateTimeField()

    state = models.CharField(max_length=10, choices=State.choices, default=State.PRODUCED)

    # The reference the gateway gave the document. It is what makes an interrupted send
    # resolvable by asking what became of the document, rather than by submitting a second
    # one for the same period.
    reference_number = models.CharField(max_length=64, blank=True, default="")
    sent_at = models.DateTimeField(null=True, blank=True)
    error = models.TextField(blank=True, default="")

    upo = models.TextField(blank=True, default="")
    filed_on = models.DateField(null=True, blank=True)

    class Meta:
        abstract = True

    # Where a document stands, as the end of a sentence that names it ("JPK_EWP for 2026 ...").
    STATE_PHRASES: ClassVar = {
        State.PRODUCED: "is not filed yet",
        State.SENDING: "is with the Ministry",
        State.FILED: "is already filed",
        State.REJECTED: "was rejected",
    }

    @property
    def state_phrase(self) -> str:
        """Where this document stands, in words a message can end a sentence with."""
        return self.STATE_PHRASES[self.state]  # ty: ignore[invalid-argument-type]

    @property
    def period(self) -> dict[str, int]:
        """The period this document is for, as the fields that hold it: what a query for the
        period's other documents filters on."""
        return {"year": self.year}

    @property
    def period_name(self) -> str:
        """The period as a sentence names it ("2026", "November 2026")."""
        return str(self.year)

    @property
    def title(self) -> str:
        """The document as a sentence names it ("PIT-28 for 2026")."""
        return f"{self.FORM} for {self.period_name}"

    def claim_condition(self, *, correction: bool) -> models.Q:  # noqa: ARG002
        """What else must hold of this document for it to be claimed for sending, beyond what
        holds of every kind (`submission.claim_for_sending`). Nothing, but for a VAT-UEK and a
        JPK_V7M."""
        return models.Q()

    def claim_refusal(self) -> str:
        """What a claim `claim_condition` refused says, where the kind has a sentence of its own for
        it. Nothing, but for a JPK_V7M."""
        return ""

    def is_on_stale_baseline(self) -> bool:
        """Whether this correction was produced against a filed document that another has
        superseded since. Never, but for a `MonthlyDocument`."""
        return False

    @property
    def is_filed(self) -> bool:
        """Whether this document is with the tax office."""
        return self.state == self.State.FILED

    @property
    def is_in_flight(self) -> bool:
        """Whether the gateway has it and has not yet said what it made of it."""
        return self.state == self.State.SENDING

    @property
    def is_sendable(self) -> bool:
        """Whether this may be handed to the gateway now."""
        return self.state in self.SENDABLE_STATES

    @property
    def is_accepted(self) -> bool:
        """Whether the gateway accepted this document (`accepted`, which this reads off one row)."""
        return self.state == self.State.FILED and bool(self.reference_number) and not self.error

    @classmethod
    def accepted(cls) -> models.Q:
        """The documents the gateway accepted: filed, holding its reference and no refusal.

        One sent, refused and then filed elsewhere keeps the refusal, and one recorded by hand has
        no reference. Its date and UPO are the Ministry's.
        """
        return models.Q(state=cls.State.FILED, error="") & ~models.Q(reference_number="")


class Filing(TaxDocument):
    """A JPK_EWP as it was produced: the bytes, what identifies them, and when.

    A year may hold several. A correction is itself a thing that was filed, so a second one
    supersedes the first without replacing it, and both stay downloadable.

    It goes out through the Ministry's document gateway, which answers with the UPO once it
    has processed the document, and `filed_on` is the day it was handed over rather than the
    day the receipt came back. Both can also be entered by hand, for a file that went out
    through the Ministry's own client instead.
    """

    FORM: ClassVar = "JPK_EWP"
    NOUN: ClassVar = "file"
    # The JPK gateway gives a reference before the upload, so a send that lapsed without one
    # never uploaded anything.
    LAPSED: ClassVar = "The file did not reach the Ministry. Send it again."

    seller = models.ForeignKey(Seller, on_delete=models.CASCADE, related_name="filings")

    # What the register said when the file was made, so the list reads without rendering every
    # year again - and so a figure that has since moved is visibly the one that was filed.
    revenue = models.DecimalField(max_digits=14, decimal_places=2)
    entry_count = models.PositiveIntegerField()

    class Meta:
        ordering: ClassVar = ["-year", "-produced_at"]

    def __str__(self) -> str:
        return f"JPK_EWP {self.year} ({self.produced_at:%Y-%m-%d})"


class RecordableDocument(TaxDocument):
    """A document produced here, with its bytes, or filed elsewhere and recorded by hand.

    One recorded by hand is a document filed in e-Urząd Skarbowy or sent from elsewhere, which is a
    date and a UPO and no bytes, there being no copy here of the document that went.
    """

    xml = models.BinaryField(blank=True, default=b"")
    xml_sha256 = models.CharField(max_length=64, blank=True, default="")
    produced_at = models.DateTimeField(null=True, blank=True)  # ty: ignore[incompatible-attribute-override]

    created_at = models.DateTimeField(default=now_in_poland, editable=False)

    class Meta:
        abstract = True

    @property
    def is_recorded_by_hand(self) -> bool:
        """Whether this is a document filed elsewhere, of which nothing is kept here but that it went."""
        return not self.xml


class EdeklaracjeDocument(RecordableDocument):
    """A return filed through e-Deklaracje, or filed elsewhere and recorded by hand."""

    # e-Deklaracje takes the whole return in the call that answers with its reference, so a send
    # that lapsed without one may have delivered it.
    LAPSED: ClassVar = "The return may have reached the Ministry. Send it again to get the UPO."

    # Each kind's own foreign key, under a related name of its own.
    seller: Seller

    # Whether a send of this return lost its answer after the return went out, so the Ministry
    # may hold it with nothing here to say so. Its bytes may be the return filed for the period, so
    # it is deleted only once the reader confirms that e-Urząd Skarbowy doesn't show it, and sending
    # them again collects its UPO (an identical document is answered with the original's). Cleared
    # by a refusal of the return sent again, which an identical return the Ministry had accepted
    # would not get, but not by a refusal of its authorisation, the kwota typed again making it
    # another document; a refusal because a return for the period is filed (411) tells the reader
    # to check which before deleting.
    may_have_arrived = models.BooleanField(default=False)

    # How many times the return was claimed for sending. Unlike `sent_at`, a lost answer doesn't clear
    # it, so a page confirming that e-Urząd Skarbowy doesn't show the return names the send it was
    # drawn after, and a later one is not deleted by it.
    sends = models.PositiveIntegerField(default=0)

    class Meta:
        abstract = True


class MonthlyDocument(models.Model):
    """What a `TaxDocument` for one month has beside what every one has: its month, and the filed
    document it corrects (`based_on`), which must still be the month's latest filed one when the
    correction is sent."""

    # The month's newest filed document first: the latest filed, then the latest made, so two
    # filed on one day do not tie.
    LATEST_FILED: ClassVar = ("-filed_on", "-created_at")

    # What the document it is mixed into has, declared for the type checker.
    seller: Seller
    year: models.PositiveIntegerField
    based_on_id: uuid.UUID | None

    month = models.PositiveSmallIntegerField()
    based_on = models.ForeignKey("self", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")

    class Meta:
        abstract = True

    @property
    def period(self) -> dict[str, int]:
        return {"year": self.year, "month": self.month}

    @property
    def period_name(self) -> str:
        return f"{datetime.date(self.year, self.month, 1):%B %Y}"

    @classmethod
    def latest_filed(cls, seller: Seller, year: int, month: int) -> models.QuerySet[Self]:
        """A month's latest filed document, as a query of that one or none."""
        filed = cls.objects.filter(seller=seller, year=year, month=month, state=TaxDocument.State.FILED)

        return filed.order_by(*cls.LATEST_FILED)[:1]

    def claim_condition(self, *, correction: bool) -> models.Q:
        """A correction is sent only while the document it was produced against is still the month's
        latest filed one."""
        if not correction:
            return models.Q()

        return models.Q(based_on=models.Subquery(self.latest_filed(self.seller, self.year, self.month).values("pk")))

    def is_on_stale_baseline(self) -> bool:
        """Whether this document's baseline is no longer the month's latest filed document."""
        latest = self.latest_filed(self.seller, self.year, self.month).first()

        return latest is not None and latest.pk != self.based_on_id


class TaxReturn(EdeklaracjeDocument):
    """A PIT-28: one produced here, with its bytes, or one filed elsewhere and recorded by hand.

    A year may hold several, as it may JPK_EWPs: a correction is a return of its own.

    The three figures are what the return stated, read by the tab without parsing it. A return
    recorded by hand states none.
    """

    FORM: ClassVar = "PIT-28"
    NOUN: ClassVar = "return"

    seller = models.ForeignKey(Seller, on_delete=models.CASCADE, related_name="tax_returns")  # ty: ignore[invalid-assignment]

    # Przychód (P_63), the ryczałt due (P_232), and what was left to pay (P_237) or, negative,
    # overpaid (P_238).
    revenue = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    ryczalt = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    balance = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)

    class Meta:
        ordering: ClassVar = ["-year", "-created_at"]

    def __str__(self) -> str:
        return f"PIT-28 {self.year} ({self.state})"


class VatUeReturn(MonthlyDocument, EdeklaracjeDocument):
    """A VAT-UE or a VAT-UEK for one month: produced here, with its bytes, or one filed elsewhere
    and recorded by hand.

    Both forms are one model, a VAT-UEK being the month's correction, told apart by the namespace
    of the document stored (`wad.vatue.purpose_of`). A month may hold several.

    `rows` is the month as it stands after this document, `[[country, number, złote], ...]` in
    order: what a VAT-UE states, what a VAT-UEK leaves once its changes are applied, and for one
    recorded by hand what the month came to when it was recorded. None on one recorded to stop
    the month being tracked here: a correction filed elsewhere that this cannot state, or a return
    of a month an invoice sent elsewhere (`stops_tracking`).

    A VAT-UEK states differences from what was filed, unlike a PIT-28 correction, which restates
    the whole return, so it names the filed document it was produced against (`based_on`): one
    filed since makes its "Było" wrong, and it is not sent then.
    """

    FORM: ClassVar = "VAT-UE"
    NOUN: ClassVar = "return"

    seller = models.ForeignKey(Seller, on_delete=models.CASCADE, related_name="vat_ue_returns")  # ty: ignore[invalid-assignment]

    rows = models.JSONField(null=True, blank=True, default=list)

    class Meta:
        ordering: ClassVar = ["-year", "-month", "-created_at"]

    def __str__(self) -> str:
        return f"VAT-UE {self.year}-{self.month:02} ({self.state})"

    @property
    def stops_tracking(self) -> bool:
        """Whether this records that the month is no longer tracked here."""
        return self.rows is None


class VatReturn(MonthlyDocument, RecordableDocument):
    """A month's JPK_V7M: produced here, with its bytes, or one filed elsewhere and recorded by hand.

    A month may hold several, a correction being a file of its own. The figures are the month's as
    it stands after the document, on a correction of its records alone too, whose file states none:
    the VAT due (P_38), the VAT deducted (P_48), what is to pay (P_51), what is asked back to the bank
    account (P_54) and what the next month takes over (P_62). `carried_in` is what it took over itself (P_39).

    `records` and `declaration` are digests of the two parts of the file as the month stood, read
    by `wad.vat` to say whether it has changed since. One recorded by hand has neither, as the month
    is no longer checked here, nor the two figures it was not asked for.
    """

    FORM: ClassVar = "JPK_V7M"
    NOUN: ClassVar = "file"
    LAPSED: ClassVar = Filing.LAPSED

    seller = models.ForeignKey(Seller, on_delete=models.CASCADE, related_name="vat_returns")  # ty: ignore[invalid-assignment]

    output_vat = models.BigIntegerField(null=True, blank=True)
    input_vat = models.BigIntegerField(null=True, blank=True)
    to_pay = models.PositiveBigIntegerField()
    refund = models.PositiveBigIntegerField(default=0)
    carried_over = models.PositiveBigIntegerField()
    carried_in = models.PositiveBigIntegerField()

    records = models.CharField(max_length=64, blank=True, default="")
    declaration = models.CharField(max_length=64, blank=True, default="")

    class Meta:
        ordering: ClassVar = ["-year", "-month", "-created_at"]

    def __str__(self) -> str:
        return f"JPK_V7M {self.year}-{self.month:02} ({self.state})"

    def claim_condition(self, *, correction: bool) -> models.Q:
        """Beside what holds of any month's correction, a file is sent only while its month is filed
        here and the VAT it carried in is what the month before carries over (`vat.claim_condition`)."""
        from wad import vat  # vat reads the documents here

        return super().claim_condition(correction=correction) & vat.claim_condition(self)

    def claim_refusal(self) -> str:
        from wad import vat  # vat reads the documents here

        return vat.claim_refusal(self)


class HealthContributionYear(models.Model):
    """The three monthly bases a year's health contribution is worked out from.

    Art. 81 ust. 2f of the ustawa o świadczeniach opieki zdrowotnej sets the base at 60, 100
    or 180 percent of the average wage, according to revenue accumulated from the start of
    the year. The percentages and the two revenue thresholds are in the act; the wage they
    are taken from is announced every January, so these three figures change annually.

    Kept as data rather than as constants for that reason, and because copies of them
    disagree: figures from a reform proposal that never took effect circulate alongside the
    ones ZUS published. A year nobody has entered is a year this application says it cannot
    place the contribution in, rather than one it guesses at.

    National figures, so one row per year for the whole instance rather than one per seller.
    """

    # The percentages of the wage art. 81 ust. 2f sets the bases at, in the order revenue reaches
    # them.
    SHARES: ClassVar = (60, 100, 180)

    year = models.PositiveIntegerField(unique=True)

    # 60, 100 and 180 percent of the average wage, in the order revenue reaches them.
    lower_base = models.DecimalField(max_digits=12, decimal_places=2)
    middle_base = models.DecimalField(max_digits=12, decimal_places=2)
    upper_base = models.DecimalField(max_digits=12, decimal_places=2)

    class Meta:
        ordering: ClassVar = ["-year"]

    def __str__(self) -> str:
        return f"Health contribution bases for {self.year}"

    @classmethod
    def bases(cls, wage: decimal.Decimal) -> tuple[decimal.Decimal, ...]:
        """The three bases a year's contribution is worked out from, given the announced wage.

        One announced figure decides all three, so they are worked out rather than entered:
        three typed separately can disagree with each other and with the wage they came from,
        and nothing downstream would notice. What checks the wage itself is ZUS's published
        contribution, 9 percent of each of these.
        """
        return tuple(cls.base(wage, share) for share in cls.SHARES)

    @staticmethod
    def base(wage: decimal.Decimal, share: int) -> decimal.Decimal:
        """One band's monthly base: `share` percent of the wage, to the grosz."""
        return (wage * share / 100).quantize(GROSZ, rounding=decimal.ROUND_HALF_UP)


class SocialContributionYear(models.Model):
    """The two announced wages a year's social contribution bases are worked out from.

    A sole trader insured for themselves is charged on a base the statute states as a share of
    a national figure, and which figure depends on the regime: art. 18a ust. 1 ustawy o sus
    sets the preferential base at 30 percent of the minimum wage, and art. 18 ust. 8 sets the
    full base at 60 percent of the prognozowane przeciętne wynagrodzenie miesięczne. The
    minimum wage is set by regulation of the Council of Ministers each year and the forecast
    wage by obwieszczenie in Monitor Polski, so both are announced annually and both are data here.

    The minimum wage can step mid-year, and has twice recently: 3 490 to 3 600 in July 2023
    and 4 242 to 4 300 in July 2024. The preferential base steps with it, and so does the
    threshold Fundusz Pracy is owed from, so a year holds both figures and the month decides
    which of them is in force.

    Kept as data for the reason the health bases are: a year nobody has entered is a year this
    application says it cannot work a contribution out for, rather than one it guesses at from
    the year before.

    National figures, so one row per year for the whole instance rather than one per seller.
    """

    # The shares the two bases are set at, by art. 18a ust. 1 and art. 18 ust. 8.
    PREFERENTIAL_SHARE: ClassVar = decimal.Decimal("0.30")
    FULL_SHARE: ClassVar = decimal.Decimal("0.60")

    # The month a mid-year rise has taken effect in, both times there has been one.
    JULY: ClassVar = 7

    year = models.PositiveIntegerField(unique=True)

    # The minimum wage from January, and the one from July where the year holds a second.
    minimum_wage = models.DecimalField(max_digits=12, decimal_places=2)
    minimum_wage_from_july = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)

    forecast_average_wage = models.DecimalField(max_digits=12, decimal_places=2)

    class Meta:
        ordering: ClassVar = ["-year"]

    def __str__(self) -> str:
        return f"Social contribution wages for {self.year}"

    def minimum_wage_in(self, month: datetime.date) -> decimal.Decimal:
        """The minimum wage in force in a month of this year."""
        if self.minimum_wage_from_july is not None and month.month >= self.JULY:
            return self.minimum_wage_from_july

        return self.minimum_wage

    def preferential_base_in(self, month: datetime.date) -> decimal.Decimal:
        """What art. 18a ust. 1 charges a month of the preferential period on."""
        return (self.minimum_wage_in(month) * self.PREFERENTIAL_SHARE).quantize(
            GROSZ,
            rounding=decimal.ROUND_HALF_UP,
        )

    @property
    def full_base(self) -> decimal.Decimal:
        """What art. 18 ust. 8 charges a month of full contributions on, the year through.

        One figure for the year: the forecast wage is announced once and does not step.
        """
        return (self.forecast_average_wage * self.FULL_SHARE).quantize(GROSZ, rounding=decimal.ROUND_HALF_UP)


class ViesResult(models.TextChoices):
    """What VIES answered about a buyer's VAT number: valid, not valid (not allocated or not
    active), or nothing, when it or the member state behind it could not be reached."""

    VALID = "valid", "Valid"
    NOT_VALID = "not_valid", "Not valid"
    NOT_ANSWERED = "not_answered", "No answer"


class Buyer(models.Model):
    """Someone the user invoices.

    tax_id is the identifier sent as structured data: a VAT number without its country
    prefix for an EU business, and whatever the buyer's own country issues otherwise. A private
    person has none, and a business outside the EU may have none.
    """

    # The reverse relations Django adds at runtime, declared for the type checker.
    contracts: RelatedManager[Contract]
    invoices: RelatedManager[Invoice]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="buyers")
    name = models.CharField(max_length=512)
    # Optional, as only an invoice needs it, and one is not issued without it.
    address = models.CharField(max_length=512, blank=True, default="")
    country = models.CharField(max_length=2)
    tax_id = models.CharField(max_length=50, blank=True, default="")
    tax_ids = models.TextField(blank=True, default="")
    # Whether it is a business, asked because one outside the EU may have no tax number. Null where
    # that was never answered. A tax number makes it a business whatever stands here (`business`).
    is_business = models.BooleanField(null=True)

    # Where invoices are sent. Art. 106gb ust. 4 requires an invoice to be made available to
    # a buyer without a Polish NIP in a manner agreed with them, and for this application
    # that manner is mail to this address.
    email = models.EmailField(blank=True, default="")

    # What VIES last said of the VAT number of a buyer in another member state (`wad.vies.check`):
    # the number asked about, with its prefix, the answer and the day. Empty for any other buyer.
    vies_number = models.CharField(max_length=60, blank=True, default="")
    vies_result = models.CharField(max_length=12, choices=ViesResult.choices, blank=True, default="")
    vies_checked_on = models.DateField(null=True, blank=True)

    created_at = models.DateTimeField(default=now_in_poland, editable=False)

    class Meta:
        ordering: ClassVar = ["name"]

    def __str__(self) -> str:
        return self.name

    @property
    def business(self) -> bool | None:
        """Whether it is a business rather than a private person. None where nothing says."""
        return True if self.tax_id else self.is_business


class TimeUnit(models.TextChoices):
    """What a contract's time is tracked in, and so what it is billed in, or that it is not tracked.

    `DAY` and `HOUR` are units of an invoice's line too (`LineUnit`): a month's first line bills so
    many of the contract's unit at its rate. `NONE` is no line's unit (`Contract.line_unit`).
    """

    DAY = "day", "Days"
    HOUR = "hour", "Hours"
    NONE = "none", "Not tracked"


class Contract(models.Model):
    # The reverse relations Django adds at runtime, declared for the type checker.
    time_off: RelatedManager[TimeOff]
    logged_hours: RelatedManager[LoggedHours]
    invoices: RelatedManager[Invoice]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="contracts")
    name = models.CharField(max_length=200)

    # In days, every weekday of the term is worked unless it is booked off (`TimeOff`). In hours,
    # each day's hours are logged (`LoggedHours`), weekends included. Not tracked, it has no
    # calendar, rate or cap, and is billed by its invoices' own lines. What is recorded fixes it
    # (`unit_lock_reason`).
    unit = models.CharField(max_length=4, choices=TimeUnit, default=TimeUnit.DAY)  # ty: ignore[invalid-argument-type]

    # The cap for a full calendar year, in days. A year the contract only runs through part of
    # carries that part of the cap, so a term shorter than a year is never measured against the
    # whole. Empty is no cap: a contract that bills whatever days are worked has nothing to count
    # the days off against, and the calendar counts the days without a budget.
    max_working_days = models.PositiveIntegerField(null=True, blank=True)
    # The cap for each calendar month, in hours. Empty is no cap, as for days. Only the cap in
    # the contract's unit applies, and the other is kept empty.
    max_hours_per_month = models.PositiveIntegerField(null=True, blank=True)
    # A day's work: what a half or a full day off takes off in days, and what Fill weekdays
    # logs on each weekday in hours. Fixed once a day off is booked (`day_length_lock_reason`).
    working_hours_per_day = models.PositiveIntegerField(default=8)
    start_date = models.DateField()
    end_date = models.DateField()

    # Who invoices for this contract are issued by. The seller's country is where the work is
    # done from, and a Polish seller's invoices go to KSeF.
    seller = models.ForeignKey(Seller, on_delete=models.PROTECT, related_name="contracts")

    # Whether this contract is invoiced here. Off, it is kept for its days off, invoiced by an
    # agency or elsewhere; a seller that does not invoice has it off on every contract, and one
    # whose taxes are kept here has it on on every contract.
    invoicing_enabled = models.BooleanField(default=True)

    # Whether its invoices are mailed to the buyer from here, or sent by hand.
    email_invoices = models.BooleanField(default=True)

    # What a day or an hour of this contract's work is billed at, in its unit, and the currency
    # it is billed in. The
    # engagement agrees both and every month bills the same arithmetic against them, so naming
    # them here is what lets a contract's first invoice be raised without them being typed,
    # and a rate that changes mid-term be stated once. Each invoice keeps its own copy: a line
    # carries the price it was issued at, and an invoice its own currency.
    rate = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    currency = models.CharField(max_length=3, blank=True, default="")

    # The rate this contract's revenue is taxed at under Poland's ryczalt od przychodow
    # ewidencjonowanych while its seller is taxed on ryczałt here, which `taxed_at` reads. Kept,
    # and not applied, while the seller is not, so turning taxes off and on again loses no rate.
    # Named on the contract because the rate follows the classification of the services, which
    # the engagement settles once; each invoice keeps its own copy of it.
    ryczalt_rate = models.DecimalField(max_digits=4, decimal_places=2, null=True, blank=True)
    # Whether that rate is the 8.5% that rises over 100,000 zł a year (`RISING_RATE`), kept and
    # copied beside it.
    rate_rises = models.BooleanField(default=False)

    # Whether the services billed are ones an active VAT payer's JPK_V7M marks GTU_12 on each sale:
    # consulting, management, legal, marketing and others, by their PKWiU (par. 10 ust. 3 pkt 2 lit. b
    # of the JPK_VAT regulation, Dz.U. 2021 poz. 1179; the guide's VAT section lists them).
    # Programming is not one.
    gtu_12 = models.BooleanField(default=False)

    # Whether the client is a related party (podmiot powiązany), whose sales the JPK_V7M marks TP: by
    # holding 25% of shares, by influence or by family (par. 10 ust. 4 pkt 3 of the JPK_VAT regulation,
    # art. 32 ust. 2 pkt 1 of the VAT act, art. 23m ust. 1 pkt 4 and 5 and ust. 2 of the PIT act).
    related_party = models.BooleanField(default=False)

    # What the covering message says when an invoice for this contract is mailed to the buyer.
    # Per contract because the wording is addressed to one client and often agreed with them,
    # down to a reference they need it to quote. Empty leaves the message the application
    # writes itself; either way the document is the attachment and states its own terms.
    invoice_email_subject = models.CharField(max_length=200, blank=True, default="")
    invoice_email_body = models.TextField(blank=True, default="")

    # What a reminder of an overdue invoice says, written and filled in as the covering message
    # is. Empty leaves the reminder the application writes itself.
    reminder_email_subject = models.CharField(max_length=200, blank=True, default="")
    reminder_email_body = models.TextField(blank=True, default="")

    # Who the work is billed to. A contract is with one client, so naming them here is
    # what lets each month's invoice start out addressed correctly. The buyer's country is
    # the client's.
    buyer = models.ForeignKey(Buyer, on_delete=models.PROTECT, related_name="contracts")

    def __str__(self) -> str:
        return self.name

    @property
    def tracked_in_hours(self) -> bool:
        return self.unit == TimeUnit.HOUR

    @property
    def tracks_time(self) -> bool:
        """Whether its time is tracked, in days or in hours."""
        return self.unit != TimeUnit.NONE

    @property
    def line_unit(self) -> str:
        """The unit an invoice line starts in where nothing else says: the contract's, or an item
        where its time is not tracked."""
        return self.unit if self.tracks_time else LineUnit.ITEM

    @property
    def time_off_in_term(self) -> QuerySet[TimeOff]:
        """The days off booked inside the term. A term edited inward leaves those outside it behind,
        which no page shows and nothing counts."""
        return self.time_off.filter(date__range=(self.start_date, self.end_date))

    @property
    def logged_hours_in_term(self) -> QuerySet[LoggedHours]:
        """The hours logged inside the term, as `time_off_in_term` gives the days off."""
        return self.logged_hours.filter(date__range=(self.start_date, self.end_date))

    @property
    def day_length_lock_reason(self) -> str:
        """What fixes the hours in a working day, as the form says it. Empty while nothing does.

        A day off is stored in hours, so another length of day would change how much of a day each
        one booked takes off, and the days invoiced with it.
        """
        return "Days off are booked on this contract." if self.time_off_in_term.exists() else ""

    def unit_lock_reason(self, unit: str) -> str:
        """What is recorded that keeps the contract from changing to `unit`, as the form says it
        under the greyed choice. Empty while nothing does, and for the unit it has.

        A day off booked or an hour logged fixes the unit: days off do not convert into hours or
        back, and time not tracked has neither. An invoice drawn up keeps days from changing to hours
        and back: its lines count the days or the hours it bills, which a month read in the other unit
        would contradict.
        """
        if unit == self.unit:
            return ""
        if self.day_length_lock_reason:
            return self.day_length_lock_reason
        if self.logged_hours_in_term.exists():
            return "Hours are logged on this contract."
        if TimeUnit.NONE not in (unit, self.unit) and self.invoices.exists():
            return "This contract has invoices."

        return ""

    @property
    def home_country(self) -> str:
        """Where the work is done from: the seller's country, whose holidays the calendar shows."""
        return self.seller.country

    @property
    def client_country(self) -> str:
        """Where the client is: the buyer's country, whose holidays the calendar shows too."""
        return self.buyer.country

    @property
    def taxed_at(self) -> decimal.Decimal | None:
        """The ryczałt rate this contract's revenue is taxed at here. Nothing where it is not."""
        return self.ryczalt_rate if self.seller.on_ryczalt else None

    @property
    def rate_fields(self) -> dict[str, object]:
        """What an invoice of this contract keeps of how its revenue is taxed."""
        return {"ryczalt_rate": self.taxed_at, "rate_rises": self.taxed_at is not None and self.rate_rises}

    @property
    def issues_through_ksef(self) -> bool:
        """Whether invoices for this contract go through Poland's KSeF.

        Since 1 April 2026 a taxpayer established in Poland issues every invoice to a business
        through KSeF, foreign buyers included. Only a private person is outside it (art. 106ga
        ust. 2 pkt 4 of the VAT act), so a buyer that nothing says is one counts as a business.
        Whether the invoice has what KSeF needs is a question asked before issuing, not this.
        """
        return self.seller.country == POLAND and not self.to_private_person

    @property
    def domestic(self) -> bool:
        """Whether a seller in Poland bills a buyer there: the sale is exempt from VAT, or charged it."""
        return self.seller.country == POLAND == self.buyer.country

    @property
    def to_private_person(self) -> bool:
        """Whether a seller in Poland bills a private person, whose invoices can't be issued here, so
        that its months are invoiced elsewhere. Such a sale is usually taxed in Poland (art. 28c of the
        VAT act). Some, such as consulting for a person living outside the EU, are not (art. 28l), which
        nothing here tells apart."""
        return self.seller.country == POLAND and self.buyer.business is False

    def has_taxed_construction(self, day: datetime.date) -> bool:
        """Whether its sale whose period ends on `day`, or with the contract before that, is at the
        `CONSTRUCTION_RATE` and charges VAT, so that its invoice can't be issued here."""
        return (
            self.taxed_at == CONSTRUCTION_RATE and self.domestic and self.seller.charges_vat_on(min(day, self.end_date))
        )

    def invoiced_elsewhere(self, month: datetime.date) -> bool:
        """Whether `month`, its first day, is invoiced elsewhere: the contract is `to_private_person` or
        `has_taxed_construction` that month, or its seller handled the month elsewhere."""
        ends = month.replace(day=calendar.monthrange(month.year, month.month)[1])

        return self.to_private_person or self.has_taxed_construction(ends) or self.seller.handled_elsewhere(month)


class TimeOff(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    contract = models.ForeignKey(Contract, on_delete=models.CASCADE, related_name="time_off")
    date = models.DateField()
    hours = models.PositiveIntegerField()

    class Meta:
        constraints: ClassVar = [
            models.UniqueConstraint(fields=["contract", "date"], name="unique_contract_date"),
        ]

    def __str__(self) -> str:
        return f"{self.contract.name} - {self.date}"


class LoggedHours(models.Model):
    """The hours worked on one day of a contract tracked in hours.

    Kept in half hours from 0.5 to 24. A day with no hours has no row, so a day's hours set to
    nothing are deleted rather than stored as zero.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    contract = models.ForeignKey(Contract, on_delete=models.CASCADE, related_name="logged_hours")
    date = models.DateField()
    hours = models.DecimalField(max_digits=3, decimal_places=1)

    class Meta:
        ordering: ClassVar = ["date"]
        constraints: ClassVar = [
            models.UniqueConstraint(fields=["contract", "date"], name="unique_logged_hours_contract_date"),
            models.CheckConstraint(condition=models.Q(hours__gt=0, hours__lte=24), name="logged_hours_within_a_day"),
        ]

    def __str__(self) -> str:
        return f"{self.contract.name} - {self.date}: {self.hours}h"


class Invoice(models.Model):
    """An invoice, from draft through to whatever KSeF made of it.

    The invoice is a row rather than a rendering of one, which is what makes duplicate
    issuance preventable. A duplicate is not a stray row: it is a second legally binding
    invoice needing a correction invoice to unwind. Moving out of DRAFT is a
    compare-and-swap on this row, so only one request can ever start sending it. Row
    locking is not the guard because SQLite silently ignores it.

    Everything needed to render the invoice lives here rather than in the browser, so a
    send that fails can be retried, and an invoice already issued can be looked at again.

    The seller and buyer are copied in when the invoice is created, and copied again onto a
    draft whenever either is saved (`invoicing.refresh_drafts`). Editing a party afterwards
    must not alter an invoice already issued under the details it had at the time.

    A correction invoice is a row here as well, and `corrects` is the whole of what makes it
    one. It is numbered, issued, sent, frozen and printed exactly like the invoice it
    corrects, because that is what a faktura korygująca is.
    """

    class State(models.TextChoices):
        DRAFT = "draft", "Draft"
        SENDING = "sending", "Sending"
        ACCEPTED = "accepted", "Accepted"
        REJECTED = "rejected", "Rejected"
        # Where an invoice outside KSeF comes to rest. No other system returns a verdict on
        # it, so this records the owner's own act of issuing, after which the buyer holds a
        # copy and the invoice is as fixed as one KSeF has accepted.
        ISSUED = "issued", "Issued"

    class CorrectionCause(models.TextChoices):
        """The two kinds of correction art. 14 ust. 1m PIT tells apart, which it dates apart.

        A mistake restates revenue that arose when the invoice said it did, so it goes back into
        that period. Anything else - a discount agreed later, a service refused, a return - is a
        change that happened when it happened, and belongs to the period the korekta was issued
        in.
        """

        MISTAKE = "mistake", "A mistake on the invoice"
        LATER_EVENT = "later_event", "A later event"

    # An invoice stays open until it has left the issuer's hands. In flight its bytes are
    # already with KSeF; accepted, it is binding; issued, the buyer holds a copy. Each of
    # those is corrected by issuing a correction invoice against it, because changing this
    # copy would only make it disagree with the one that counts. A draft has gone nowhere,
    # and a rejected invoice was never issued at all.
    EDITABLE_STATES: ClassVar = frozenset({State.DRAFT, State.REJECTED})

    # The two ways an invoice becomes one: KSeF accepting it, or its owner issuing it
    # outside KSeF. Being in flight is in neither set, because an invoice whose fate is
    # unknown is neither open to change nor a document anybody should be holding.
    ISSUED_STATES: ClassVar = frozenset({State.ACCEPTED, State.ISSUED})

    # Every state an invoice is in once it has left the issuer's hands: in flight, accepted or
    # issued. Its month's days are then billed as they stand, and only a correction changes them.
    # The complement of EDITABLE_STATES, so a state added later falls in one set or the other.
    SENT_STATES: ClassVar = frozenset(State) - EDITABLE_STATES

    # The reverse relations Django adds at runtime, declared for the type checker.
    corrections: RelatedManager[Invoice]
    lines: RelatedManager[InvoiceLine]
    deliveries: RelatedManager[Delivery]
    reminders: RelatedManager[PaymentReminder]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    contract = models.ForeignKey(Contract, on_delete=models.PROTECT, related_name="invoices")
    # Denormalised from the contract so invoice numbers can be made unique per issuer,
    # which a constraint cannot express through a join.
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="invoices")

    # The document this one corrects, where it is a faktura korygująca. Issuing one is the
    # only way to unwind an invoice already issued, because the copy the buyer and KSeF hold
    # is the invoice and changing this row would only make the two disagree.
    #
    # It names the document being corrected rather than the head of the chain, so a korekta
    # of a korekta corrects the state as it then stood: the lines this row carries are the
    # state after the correction, and the ones the document it corrects carries are the state
    # before it. Both go into the XML, and FA(3) takes the difference between them.
    corrects = models.ForeignKey(
        "self",
        on_delete=models.PROTECT,
        related_name="corrections",
        null=True,
        blank=True,
    )
    # Why the correction was issued, which FA(3) carries as PrzyczynaKorekty. Required by
    # this application although the schema leaves it optional and art. 106j has not asked for
    # it since 1 January 2022: it is the only thing on the document that says what happened,
    # and a correction whose reason nobody wrote down is one nobody can account for later.
    correction_reason = models.CharField(max_length=256, blank=True, default="")
    # Which kind of correction it is, which decides the period its revenue belongs to. The
    # reason above says what happened in words nobody can compute with; this says which of the
    # two art. 14 ust. 1m dates differently. Empty on a document that corrects nothing.
    correction_cause = models.CharField(max_length=11, blank=True, default="", choices=CorrectionCause)  # ty: ignore[invalid-argument-type]

    number = models.CharField(max_length=200)
    issue_date = models.DateField()
    due_date = models.DateField(null=True, blank=True)
    currency = models.CharField(max_length=3)
    period_start = models.DateField()
    period_end = models.DateField()

    # Referenced for provenance, and copied below because an invoice already issued must
    # not change when the party it names is later edited.
    seller = models.ForeignKey(Seller, on_delete=models.PROTECT, related_name="invoices", null=True, blank=True)
    buyer = models.ForeignKey(Buyer, on_delete=models.PROTECT, related_name="invoices", null=True, blank=True)

    seller_name = models.CharField(max_length=512)
    seller_address = models.CharField(max_length=512)
    seller_nip = models.CharField(max_length=10, blank=True, default="")
    # Snapshotted alongside the buyer's, because whether the sale is reverse-charged is a
    # statement about these two countries and has to keep meaning what it meant when the
    # invoice was drawn up.
    seller_country = models.CharField(max_length=2, blank=True, default="")
    buyer_name = models.CharField(max_length=512)
    buyer_address = models.CharField(max_length=512)
    buyer_country = models.CharField(max_length=2)
    buyer_tax_id = models.CharField(max_length=50, blank=True, default="")
    # `Buyer.business`. Null on an invoice to a buyer without a tax number from before that was asked.
    buyer_is_business = models.BooleanField(null=True)

    # How the sale is treated for VAT: one of `VatTreatment`, worked out by `invoicing.vat_treatment`
    # and never typed. One for the whole invoice, as one buyer billed for services at one rate never
    # mixes them. Empty for a seller outside Poland and for a private person.
    vat_treatment = models.CharField(max_length=5, blank=True, default="")

    # Identifiers the parties print on their invoices, which KSeF has no field for: it
    # carries the structured NIP and tax identifier instead, which the document prints above
    # these unless they already state it. Kept so a stored invoice can be reproduced exactly.
    seller_tax_ids = models.TextField(blank=True, default="")
    buyer_tax_ids = models.TextField(blank=True, default="")

    # Sent as well as printed: the note as an additional description, the account and its
    # bank in the payment block. The copy KSeF holds is the invoice, so a buyer who reads it
    # there has to find the same terms as one holding the paper, and be able to pay from them.
    vat_note = models.TextField(blank=True, default="")
    iban = models.CharField(max_length=64, blank=True, default="")
    bic = models.CharField(max_length=16, blank=True, default="")

    # Printed only. FA(3) says an account belongs to somebody other than the seller with its
    # factoring fields rather than by naming a holder beside it, and keeps no field for a
    # payment reference - the number the invoice carries is what identifies it.
    account_holder = models.CharField(max_length=512, blank=True, default="")
    payment_reference = models.CharField(max_length=200, blank=True, default="")

    state = models.CharField(max_length=10, choices=State.choices, default=State.DRAFT)

    # What this invoice's revenue is worth in PLN, frozen the same way the XML is: art. 11a
    # ust. 1 PIT names one rate for it, and re-deriving that later is a chance to derive
    # something different. The rate and the table are empty for an invoice already in PLN,
    # which is converted at no rate, and the whole set is empty until NBP has answered.
    #
    # Everything downstream - the monthly ryczalt, the health contribution bracket, JPK_EWP,
    # PIT-28 - is a sum over revenue_pln, which is why it is a column rather than a
    # calculation.
    ryczalt_rate = models.DecimalField(max_digits=4, decimal_places=2, null=True, blank=True)
    # Whether that rate rises over 100,000 zł a year, as its contract had it (`Contract.rate_rises`).
    rate_rises = models.BooleanField(default=False)
    revenue_pln = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    revenue_rate = models.DecimalField(max_digits=12, decimal_places=6, null=True, blank=True)
    revenue_rate_table = models.CharField(max_length=30, blank=True, default="")
    revenue_rate_date = models.DateField(null=True, blank=True)
    # The VAT in PLN, at the same rate and written with it. Not revenue. Empty where the invoice
    # charges none.
    vat_pln = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)

    # The day the money landed, and what the revenue was worth on it. Art. 6 ust. 1c of the
    # ryczalt act applies art. 24c PIT, so the two values differ by an exchange difference
    # that adjusts revenue in its own right. Entered by hand, because nothing here watches a
    # bank account.
    paid_on = models.DateField(null=True, blank=True)
    payment_pln = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    payment_rate = models.DecimalField(max_digits=12, decimal_places=6, null=True, blank=True)
    payment_rate_table = models.CharField(max_length=30, blank=True, default="")
    payment_rate_date = models.DateField(null=True, blank=True)

    # Set when the invoice is first frozen for sending, and reused on every retry. A
    # fresh timestamp per attempt would change the XML, and with it the digest the
    # verification code resolves to, turning one invoice into two.
    xml = models.BinaryField(null=True, blank=True)
    xml_sha256 = models.CharField(max_length=64, blank=True, default="")
    frozen_at = models.DateTimeField(null=True, blank=True)

    # Returned by KSeF while the invoice is in flight. They are what makes an
    # interrupted send resolvable by asking KSeF what happened, rather than by sending
    # the invoice a second time.
    session_reference = models.CharField(max_length=200, blank=True, default="")
    invoice_reference = models.CharField(max_length=200, blank=True, default="")
    session_state = models.TextField(blank=True, default="")
    # On the demo, whether this invoice went to KSeF's test environment, sent with a real KSeF
    # token, rather than to the fake KSeF. Set when it is claimed for sending, and read by
    # everything that asks KSeF about it afterwards, so it is held by one KSeF all its life.
    demo_real_ksef = models.BooleanField(default=False)

    ksef_number = models.CharField(max_length=50, blank=True, default="")
    upo = models.TextField(blank=True, default="")
    error = models.TextField(blank=True, default="")

    created_at = models.DateTimeField(default=now_in_poland, editable=False)
    sent_at = models.DateTimeField(null=True, blank=True)
    settled_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering: ClassVar = ["-issue_date", "-created_at"]
        constraints: ClassVar = [
            # An invoice number has to identify the invoice unambiguously for whoever
            # issued it, so the series runs across all of one user's contracts.
            models.UniqueConstraint(fields=["user", "number"], name="unique_invoice_number_per_user"),
        ]

    def __str__(self) -> str:
        return f"{self.number} ({self.state})"

    @property
    def net_total(self) -> decimal.Decimal:
        """What the invoice comes to before VAT, which is its revenue."""
        return sum((line.net_value for line in self.lines.all()), decimal.Decimal(0))

    @property
    def vat_rate(self) -> str:
        """The rate of the VAT the invoice charges, in percent. Empty where it charges none."""
        return self.vat_treatment if self.vat_treatment == VatTreatment.STANDARD else ""

    @property
    def vat_total(self) -> decimal.Decimal:
        """The VAT the invoice charges: its lines' added up (art. 106e ust. 10 of the VAT act)."""
        return sum((line.vat for line in self.lines.all()), decimal.Decimal(0))

    @property
    def gross_total(self) -> decimal.Decimal:
        """What the invoice asks the buyer to pay: the net total and the VAT."""
        return sum((line.net_value + line.vat for line in self.lines.all()), decimal.Decimal(0))

    @property
    def is_correction(self) -> bool:
        """Whether this document corrects another one rather than billing a period."""
        return self.corrects_id is not None

    @property
    def follows_later_event(self) -> bool:
        """Whether this corrects something that happened after the invoice rather than a mistake.

        Which is what art. 14 ust. 1m dates to the period the korekta was issued in.
        """
        return self.correction_cause == self.CorrectionCause.LATER_EVENT

    @property
    def difference(self) -> decimal.Decimal | None:
        """What this correction adds to or takes off the document it corrects, before VAT.

        The lines are the state after the correction, so the figure the korekta itself states
        is what they come to less what the corrected document came to. It is the amount that goes
        into the register. Nothing for an invoice that corrects nothing.
        """
        if self.corrects is None:
            return None

        return self.net_total - self.corrects.net_total

    @property
    def gross_difference(self) -> decimal.Decimal | None:
        """What this correction adds to or takes off what is owed, VAT included: FA(3)'s P_15."""
        if self.corrects is None:
            return None

        return self.gross_total - self.corrects.gross_total

    @property
    def original(self) -> Invoice:
        """The invoice at the head of this chain, which is the one being corrected.

        A korekta of a korekta still corrects the invoice that was originally issued: that is
        the document art. 106j names, the one KSeF is told about, and the number the printed
        correction states.
        """
        invoice = self
        while invoice.corrects is not None:
            invoice = invoice.corrects

        return invoice

    @property
    def issued_corrections(self) -> list[Invoice]:
        """Every correction issued against this invoice, in the order they were issued.

        A chain rather than a set. A document carries at most one correction that has not been
        rejected, so a second change to the same invoice corrects the first correction, and
        following the chain down finds all of them.
        """
        chain: list[Invoice] = []
        current = self

        while (correction := current.corrections.filter(state__in=self.ISSUED_STATES).first()) is not None:
            chain.append(correction)
            current = correction

        return chain

    @property
    def total_after_corrections(self) -> decimal.Decimal:
        """What is owed on this invoice now, VAT included: the last issued correction's lines, or its own."""
        return self._as_corrected.gross_total

    @property
    def net_after_corrections(self) -> decimal.Decimal:
        """What this invoice's revenue comes to now, in its currency: `total_after_corrections` before VAT."""
        return self._as_corrected.net_total

    @property
    def _as_corrected(self) -> Invoice:
        """The document that states this invoice as it now stands: its last issued correction, or itself."""
        return [self, *self.issued_corrections][-1]

    @property
    def revenue_after_corrections(self) -> decimal.Decimal | None:
        """This invoice's PLN revenue with every issued correction counted in.

        Each correction's own figure is the difference it made, so what the invoice has
        brought in is its figure plus all of them. Nothing where any one of them is missing: a
        sum with a hole in it is not a smaller sum.
        """
        figures = [self.revenue_pln, *(correction.revenue_pln for correction in self.issued_corrections)]
        if any(figure is None for figure in figures):
            return None

        return sum(figures, decimal.Decimal(0))  # ty: ignore[no-matching-overload]

    # Where an invoice stands, as the end of a sentence that names it ("Invoice 202611-1 ...").
    STATE_PHRASES: ClassVar = {
        State.DRAFT: "is a draft",
        State.SENDING: "is being sent to KSeF",
        State.ACCEPTED: "is already issued",
        State.REJECTED: "was rejected by KSeF",
        State.ISSUED: "is already issued",
    }

    @property
    def state_phrase(self) -> str:
        """Where this invoice stands, in words a message can end a sentence with."""
        return self.STATE_PHRASES[self.state]  # ty: ignore[invalid-argument-type]

    @property
    def is_editable(self) -> bool:
        """Whether this invoice may still be rewritten or discarded."""
        return self.state in self.EDITABLE_STATES

    @property
    def is_issued(self) -> bool:
        """Whether this has been issued, so a copy of it stands as an invoice."""
        return self.state in self.ISSUED_STATES

    @property
    def is_in_flight(self) -> bool:
        """Whether KSeF has it and has not yet said what it made of it."""
        return self.state == self.State.SENDING

    @property
    def keeps_file(self) -> bool:
        """Whether its stored file must stay as it is, because KSeF may hold it.

        So it is for any invoice past a draft, and for a rejected one saved unchanged: KSeF's copy is
        recognised by the digest of this file (`sending._duplicate_refusal`). KSeF answered about the
        file if it settled the invoice after the file was made. An edit discards the file, so one made
        after a rejection is later than it.
        """
        if self.state != self.State.DRAFT:
            return True

        return self.settled_at is not None and self.frozen_at is not None and self.settled_at >= self.frozen_at

    @property
    def awaits_upo(self) -> bool:
        """Whether KSeF accepted it and its receipt is still to be fetched, by its reference. An
        invoice accepted as a duplicate has no receipt, and keeps no reference."""
        return self.state == self.State.ACCEPTED and not self.upo and bool(self.invoice_reference)

    @property
    def is_paid(self) -> bool:
        """Whether the money for this invoice has landed, so it carries a value on receipt.

        Never for a correction, which is not settled on its own: what is paid is the invoice
        as corrected, and the day it lands is recorded against that invoice.
        """
        return self.is_issued and self.paid_on is not None and not self.is_correction

    @property
    def revenue_date(self) -> datetime.date:
        """The day this invoice's revenue arose, which is not the day it was issued.

        Art. 14 ust. 1e PIT: where the parties settle the service in periods, the revenue
        date is the last day of the settlement period. The provision takes that period from
        the contract or from the invoice itself, so the end of the period printed here
        establishes it, and neither the issue date nor the payment date bears on it.

        That decides which month's ryczalt this belongs to, which tax year it falls in, and
        which day's exchange rate converts it.

        A correction is dated by art. 14 ust. 1m instead, which asks what caused it. One that
        puts a mistake right restates revenue that arose when the corrected document said it
        did, so it takes that document's date - reopening a month already settled, which is what
        correcting a mistake does. One caused by something that happened afterwards is revenue
        of the period the korekta was issued in, which is often another month and sometimes
        another year.

        The date it takes is the corrected document's own rather than the period printed on
        both, because a korekta of a korekta restates what the first one booked: where that one
        was itself caused by a later event, the month to go back to is the month it landed in.
        """
        if self.corrects is not None:
            return self.issue_date if self.follows_later_event else self.corrects.revenue_date

        return self.period_end

    @property
    def vat_date(self) -> datetime.date:
        """The day that decides which month's VAT-UE and JPK_V7M states this.

        The revenue date, as VAT too falls due at the end of the period billed (art. 19a ust. 3 of the
        VAT act), but for a correction of an invoice that charges VAT. One that lowers the price belongs
        to the month it is issued in, whatever caused it (art. 29a ust. 13 and 14, for a correction
        through KSeF). One that raises it belongs to the month the cause arose in (ust. 17): for a
        mistake, the month of the document it corrects. For a later event nothing here records that
        month, so the month of its issue date is filed elsewhere (`vatue.filed_elsewhere`).
        """
        if self.corrects is None or not self.vat_rate:
            return self.revenue_date

        lowers = self.gross_pln is not None and self.gross_pln < 0

        return self.issue_date if lowers or self.follows_later_event else self.corrects.vat_date

    @property
    def gross_pln(self) -> decimal.Decimal | None:
        """Its revenue and its VAT in PLN, or for a correction the difference it makes to them. Nothing
        until they are converted."""
        return None if self.revenue_pln is None else self.revenue_pln + (self.vat_pln or 0)

    @property
    def goes_to_ksef(self) -> bool:
        """Whether this invoice is issued through KSeF.

        A draft goes there when its own copy of the parties is a Polish seller billing anyone but
        a private person, as `Contract.issues_through_ksef` says of the contract. Anything past
        a draft answers from what became of it: an invoice issued by hand is not KSeF's, one sent
        there is, whatever the parties are now.
        """
        if self.state == self.State.DRAFT:
            return self.seller_country == POLAND and not self.to_private_person

        return self.state != self.State.ISSUED

    @property
    def domestic(self) -> bool:
        """Whether its own copy of the parties is a seller in Poland billing a buyer there, as
        `Contract.domestic` says of the contract."""
        return self.seller_country == POLAND == self.buyer_country

    @property
    def to_private_person(self) -> bool:
        """Whether its own copy of the parties is a seller in Poland billing a private person, as
        `Contract.to_private_person` says of the contract."""
        return self.seller_country == POLAND and not self.buyer_tax_id and self.buyer_is_business is False

    @property
    def has_taxed_construction(self) -> bool:
        """Whether it charges VAT at the `CONSTRUCTION_RATE`, as `Contract.has_taxed_construction` says of
        the contract."""
        return self.ryczalt_rate == CONSTRUCTION_RATE and bool(self.vat_rate)

    @property
    def converts_to_pln(self) -> bool:
        """Whether this invoice's revenue has to be stated in PLN.

        Read from the invoice's own copy of the seller's country, the same value the frozen
        XML was rendered from, so re-pointing the contract at another seller afterwards
        cannot change what an issued invoice was.
        """
        return self.seller_country == POLAND

    @property
    def exchange_difference(self) -> decimal.Decimal | None:
        """What art. 24c PIT adds to or takes off revenue once the money has landed.

        Nothing until both values are known, nor before the revenue arises (`difference_date`): an
        invoice in PLN paid early has both values sooner. Positive where the revenue as booked was
        worth less than what arrived, which increases revenue; negative the other way, which
        reduces it in the year it arises, ryczalt having no cost category for it to become
        instead.

        Measured against the revenue as corrected, because what was booked for this invoice is
        what its corrections left standing, and what arrived is a payment of that.
        """
        if self.payment_pln is None or self.revenue_date > today_in_poland():
            return None

        booked = self.revenue_after_corrections
        if booked is None:
            return None

        return self.payment_pln - booked

    @property
    def payable_from(self) -> datetime.date:
        """The first day a payment of it can be recorded on: the day it was issued, which may be
        before its period ends, or the day its revenue arose where that is earlier."""
        return min(self.issue_date, self.revenue_date)

    @property
    def difference_date(self) -> datetime.date | None:
        """The day its exchange difference arises, or nothing until it is paid.

        The day the money landed, or the day the revenue arose where the money came first: art. 24c
        measures the revenue due against its value when received, so until there is revenue there is
        nothing to measure. The rate is that of the day the money landed either way (ruling
        IPPB5/423-213/09-2/AM, on the same rule in art. 15a of the CIT act).
        """
        return max(self.paid_on, self.revenue_date) if self.paid_on else None

    @property
    def delivered_at(self) -> datetime.datetime | None:
        """When the buyer was handed this, or nothing where they have not been.

        The earliest attempt that went rather than the most recent: art. 106gb ust. 4 is met
        when the invoice reaches them, and sending it again afterwards does not move the day
        it did. By the same token a failed retry does not unsend what went, so the failures
        around it are passed over here - they are read from the attempts themselves, which
        the invoice's own page lists.

        Read off the rows already loaded, so a list showing this for every invoice on it does
        not ask the database once per row.
        """
        sent = [attempt.attempted_at for attempt in self.deliveries.all() if attempt.delivered]

        return min(sent) if sent else None


class LineUnit(models.TextChoices):
    """What an invoice line's quantity counts, as KSeF is sent it: a contract's unit, or another."""

    DAY = "day", "Day"
    HOUR = "hour", "Hour"
    MONTH = "month", "Month"
    ITEM = "item", "Item"


class InvoiceLine(models.Model):
    """One billed item on an invoice."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    invoice = models.ForeignKey(Invoice, on_delete=models.CASCADE, related_name="lines")
    position = models.PositiveIntegerField()
    description = models.CharField(max_length=512)
    quantity = models.DecimalField(max_digits=12, decimal_places=6)
    # One of `LineUnit`.
    unit = models.CharField(max_length=50, default="day")
    unit_net_price = models.DecimalField(max_digits=14, decimal_places=2)

    class Meta:
        ordering: ClassVar = ["position"]
        constraints: ClassVar = [
            models.UniqueConstraint(fields=["invoice", "position"], name="unique_invoice_line_position"),
        ]

    def __str__(self) -> str:
        return f"{self.description} ({self.quantity} {self.unit})"

    @property
    def net_value(self) -> decimal.Decimal:
        return (self.quantity * self.unit_net_price).quantize(
            decimal.Decimal("0.01"),
            rounding=decimal.ROUND_HALF_UP,
        )

    @property
    def vat(self) -> decimal.Decimal:
        """The VAT on the net value, rounded line by line as KSeF is sent it. 0 where none is charged."""
        if not self.invoice.vat_rate:
            return decimal.Decimal("0.00")

        return (self.net_value * VAT_RATE).quantize(GROSZ, rounding=decimal.ROUND_HALF_UP)


class InvoiceEmail(models.Model):
    """An attempt to mail an invoice to its buyer, and what became of it.

    Every attempt is a row, and one that failed is worth keeping as much as one that
    succeeded - it is the reason an invoice is still undelivered, or its buyer not reminded.

    The document is not kept. Everything an issued invoice states is frozen, so the same PDF
    renders again on demand; the digest is here so that a document rendered later can be told
    apart from the one that actually went, if the two ever stop matching.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)

    # The address as it was at the time, rather than a reference to the buyer: editing a
    # buyer afterwards must not change where an invoice is recorded as having gone.
    recipient = models.EmailField()
    attempted_at = models.DateTimeField(default=now_in_poland, editable=False)

    # What the mail server was told to call this message, which is the only handle there is
    # for finding it again in a provider's own delivery log.
    message_id = models.CharField(max_length=200, blank=True, default="")
    pdf_sha256 = models.CharField(max_length=64, blank=True, default="")

    # Empty where the message was handed over. Nothing here can say it was read, or even
    # that it was accepted past the first server: what is recorded is that this application
    # sent it and nothing objected.
    error = models.TextField(blank=True, default="")

    class Meta:
        abstract = True
        ordering: ClassVar = ["-attempted_at"]

    def __str__(self) -> str:
        outcome = "failed" if self.error else "sent"
        return f"{self.invoice.number} to {self.recipient} ({outcome})"  # ty: ignore[missing-attribute]

    @property
    def delivered(self) -> bool:
        """Whether this attempt handed the message over."""
        return not self.error


class Delivery(InvoiceEmail):
    """An attempt to put an invoice into the buyer's hands.

    Art. 106gb ust. 4 requires an invoice to be made available outside KSeF to a buyer with
    no Polish NIP, in a manner agreed with them. Performing that is half of it: whether it
    was performed for a given month is otherwise answerable only from a sent-mail folder,
    which is not a record this application can show anybody.

    A buyer who says nothing arrived is sent it again, which is another row rather than a
    correction of this one.
    """

    invoice = models.ForeignKey(Invoice, on_delete=models.CASCADE, related_name="deliveries")

    class Meta(InvoiceEmail.Meta):
        verbose_name_plural = "deliveries"


class PaymentReminder(InvoiceEmail):
    """An attempt to remind the buyer of an overdue invoice, with the invoice attached again.

    Sent by hand, from the invoice's page or the bell's line for it, never on a schedule: only
    the account holder knows whether the money has in fact arrived when no payment is recorded.
    """

    invoice = models.ForeignKey(Invoice, on_delete=models.CASCADE, related_name="reminders")


class Holiday(models.Model):
    """A holiday the holiday API lists for a country (`wad.services`), one a date."""

    class Kind(models.TextChoices):
        NATIONWIDE = "nationwide", "Nationwide"
        # A public holiday, of `regions` alone.
        REGIONAL = "regional", "Regional"
        # Listed, but no public holiday anywhere: a day off for schools, banks or public offices, one
        # employers may give, or one only observed.
        NOT_PUBLIC = "not_public", "Not a public holiday"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    country_code = models.CharField(max_length=2)
    year = models.PositiveIntegerField()
    date = models.DateField()
    name = models.CharField(max_length=200)
    kind = models.CharField(max_length=10, choices=Kind.choices, default=Kind.NATIONWIDE)
    # The regions a regional holiday is one in, as the API codes them (ISO 3166-2, "DE-BY").
    regions = models.JSONField(default=list, blank=True)
    fetched_at = models.DateTimeField()

    class Meta:
        constraints: ClassVar = [
            models.UniqueConstraint(
                fields=["country_code", "year", "date"],
                name="unique_country_year_date",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.name} ({self.country_code} {self.date})"

    @property
    def is_nationwide(self) -> bool:
        """Whether it is a public holiday of the whole country, the only kind booked or skipped in bulk."""
        return self.kind == self.Kind.NATIONWIDE

    @property
    def label(self) -> str:
        """What keeps it from being a public holiday of the whole country, with the regions it is one in."""
        if self.is_nationwide:
            return ""

        label = str(self.Kind(self.kind).label)
        return f"{label}: {', '.join(sorted(map(region_name, self.regions)))}" if self.regions else label

    @property
    def labelled_name(self) -> str:
        """Its name as a calendar's day says it, without the regions, which can be dozens."""
        return self.name if self.is_nationwide else f"{self.name} ({self.Kind(self.kind).label.lower()})"


class NbpRate(models.Model):
    """A table A rate as NBP answered for a day (`wad.nbp.rate_before`), kept on the demo.

    Every account the demo creates is seeded with a history converted on the same days, so each
    answer is kept for the instance and NBP is asked for it once. A rate for a day that has passed
    does not change.
    """

    currency = models.CharField(max_length=3)
    # The day asked about: the rate is the one of the last working day before it.
    day = models.DateField()

    mid = models.DecimalField(max_digits=12, decimal_places=6)
    table = models.CharField(max_length=32)
    effective_date = models.DateField()

    class Meta:
        constraints: ClassVar = [
            models.UniqueConstraint(fields=["currency", "day"], name="unique_rate_per_currency_day"),
        ]

    def __str__(self) -> str:
        return f"{self.currency} before {self.day}: {self.mid} ({self.table})"


class Clock(models.Model):
    """How far the business clock of an instance with the fakes on runs ahead of the real one
    (wad/fakes/clock.py). One row, written the first time the clock is set."""

    ONLY = 1

    id = models.PositiveSmallIntegerField(primary_key=True, default=ONLY)
    offset = models.DurationField()

    def __str__(self) -> str:
        return f"Clock: {self.offset} ahead"


class Town(models.Model):
    """A town or village in GUS's TERYT register, under the gmina, powiat and województwo it lies
    in, which the home address offers its powiat, gmina and town from (`wad/teryt.py`).

    By name throughout, as PIT-28 states each part and the seller stores it: the województwo as the
    sixteen are written in `wad/tax_offices.py`, the rest as the register writes them. Two places
    of one name in one gmina are one row, as a return cannot tell them apart either. Loaded whole
    by a migration from the file `manage.py build_teryt` writes, and never written otherwise.
    """

    voivodeship = models.CharField(max_length=RESIDENCE_LENGTHS["residence_voivodeship"])
    county = models.CharField(max_length=RESIDENCE_LENGTHS["residence_county"])
    commune = models.CharField(max_length=RESIDENCE_LENGTHS["residence_commune"])
    name = models.CharField(max_length=RESIDENCE_LENGTHS["residence_town"])

    class Meta:
        indexes: ClassVar = [models.Index(fields=["voivodeship", "county", "commune"], name="town_in_commune")]

    def __str__(self) -> str:
        return f"{self.name}, gmina {self.commune}"


class Street(models.Model):
    """A street of a `Town` in GUS's TERYT register, named as an address writes it (`wad/teryt.py`)."""

    town = models.ForeignKey(Town, on_delete=models.CASCADE, related_name="streets")
    name = models.CharField(max_length=RESIDENCE_LENGTHS["residence_street"])

    def __str__(self) -> str:
        return self.name
