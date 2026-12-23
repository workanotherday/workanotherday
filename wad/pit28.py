"""PIT-28, the annual ryczałt return, as the electronic form the Ministry of Finance publishes.

Rendered from the year as the Overview states it (`wad.obligations.Schedule` and the register it
holds) and checked against the published schema before it is kept, for the reason an invoice is
checked before it is sent: a return refused at filing time is refused near the deadline.

The return this produces is the one this application keeps the figures for: revenue from a
business on the taxpayer's own name, at one rate or several, less the social contributions and half
the health contribution paid in the year. Everything else the form can carry - reliefs and the
attachments that claim them, revenue through a partnership, rental or agricultural revenue, the
adjustments of part H for unpaid invoices and purchases, quarterly payment, a refund account -
is left out, and a year this shape cannot state is refused rather than rendered short.

The form follows the tax year rather than the day it is filed on: a return or a correction for
2026 is a PIT-28(28) whenever it goes. So the forms are kept by the year they are for, and a year
with none is refused.

Every position is written from the form's own rules rather than copied from the Overview, and the
ryczałt the form arrives at is then checked against the Overview's, so the two cannot drift
apart unnoticed. Unlike JPK_EWP's, this schema defines the taxpayer's elements itself, so every
element is in the form's own namespace.
"""

from __future__ import annotations

import decimal
from typing import TYPE_CHECKING, Final, NamedTuple

from lxml import etree

from wad import obligations, schema
from wad.ewidencja import whole_zlote
from wad.feedback import listed
from wad.models import GROSZ

if TYPE_CHECKING:
    from wad.ewidencja import YearShare
    from wad.models import Seller
    from wad.obligations import Schedule

    # The year at each rate it has revenue at, beside the rate's positions.
    type Columns = list[tuple[Positions, YearShare]]

ZERO: Final = decimal.Decimal(0)
HUNDRED: Final = decimal.Decimal(100)

# What art. 21b ust. 1 of the ryczałt act lets a return give an organizacja pożytku publicznego:
# at most 1.5% of the tax due, rounded down to whole tens of groszy, which is the one decimal
# P_254 takes.
OPP_SHARE: Final = decimal.Decimal("0.015")
TEN_GROSZY: Final = decimal.Decimal("0.1")

# The nadpłata above which a correction goes with written reasons (art. 81 par. 2b Ordynacji
# podatkowej, added by Dz.U. 2026 poz. 846 from 1 October 2026). Nothing here sends any.
REASONS_ABOVE: Final = decimal.Decimal(10_000)

# P_239 is January's ryczałt, and each month after it the next position.
FIRST_MONTH_POSITION: Final = 239

# The positions that are no figure of the year's: the kind of correction, and the 1.5% for an OPP.
CHOSEN_POSITIONS: Final = frozenset({"P_7", "P_253", "P_254", "P_255", "P_256"})


class Form(NamedTuple):
    """One year's electronic PIT-28, as the Centralne Repozytorium Wzorów publishes it."""

    namespace: str
    system_code: str
    schema_version: str
    variant: str
    schema: str
    # The Ministry's PDF of the form, and the page its pouczenia are on, which producing the
    # return accepts (Pouczenia 1).
    pdf: str
    pouczenia_page: int

    @property
    def pouczenia_url(self) -> str:
        """The form's PDF, opened at its pouczenia."""
        return f"{self.pdf}#page={self.pouczenia_page}"


# By the tax year a return is for, each at wersjaSchemy 1-1E, the later of the two versions
# published for its year; they differ only in their namespace and version. PIT-28(27), signed on
# 10 October 2025, and PIT-28(28), signed on 14 September 2026, have the same positions in the
# same order, so one renderer writes both: only the header's constants, the wording of the
# pouczenia and what the attachments are differ.
FORMS: Final = {
    2025: Form(
        namespace="http://crd.gov.pl/wzor/2025/10/10/13916/",
        system_code="PIT-28 (27)",
        schema_version="1-1E",
        variant="27",
        schema="PIT-28(27)_v1-1E.xsd",
        pdf="https://www.gov.pl/attachment/c556126b-8438-424c-a374-128bc219d479",
        pouczenia_page=10,
    ),
    2026: Form(
        namespace="http://crd.gov.pl/wzor/2026/09/14/14369/",
        system_code="PIT-28 (28)",
        schema_version="1-1E",
        variant="28",
        schema="PIT-28(28)_v1-1E.xsd",
        pdf="https://www.gov.pl/attachment/89f251c2-a028-473a-bf5c-d07cc4300806",
        pouczenia_page=10,
    ),
}

FORM_CODE: Final = "PIT-28"
TAX_CODE: Final = "PPE"
LIABILITY: Final = "Z"


class Positions(NamedTuple):
    """Where one rate's figures go on the form, part by part.

    Business revenue on the taxpayer's own name at that rate is row 1 of part D, and row 5 sums
    the rows; the share is row 7. F.1 and F.2 apportion the two kinds of deduction, G takes them
    off, I and K carry the result on, and L applies the rate. Part D and K keep separate columns
    for rental revenue at 8.5% and 12.5%, which this skips.
    """

    own: str
    total: str
    share: str
    social: str
    health: str
    deducted: str
    adjusted: str
    base: str
    tax: str


# Art. 12 ust. 1 sets the rates, and these are the ones the form has a column of business revenue
# for, in the form's order. There is no 2% among them: that rate is for agricultural products, row 4
# of part D.
RATES: Final = {
    decimal.Decimal(3): Positions("P_26", "P_52", "P_76", "P_109", "P_121", "P_132", "P_173", "P_197", "P_212"),
    decimal.Decimal("5.5"): Positions("P_27", "P_53", "P_77", "P_110", "P_122", "P_133", "P_174", "P_198", "P_213"),
    decimal.Decimal("8.5"): Positions("P_28", "P_55", "P_79", "P_112", "P_123", "P_135", "P_175", "P_200", "P_215"),
    decimal.Decimal(10): Positions("P_29", "P_56", "P_80", "P_113", "P_124", "P_136", "P_176", "P_201", "P_216"),
    decimal.Decimal(12): Positions("P_30", "P_57", "P_81", "P_114", "P_125", "P_137", "P_177", "P_202", "P_217"),
    decimal.Decimal("12.5"): Positions("P_31", "P_59", "P_83", "P_116", "P_126", "P_139", "P_178", "P_204", "P_219"),
    decimal.Decimal(14): Positions("P_32", "P_60", "P_84", "P_117", "P_127", "P_140", "P_179", "P_205", "P_220"),
    decimal.Decimal(15): Positions("P_33", "P_61", "P_85", "P_118", "P_128", "P_141", "P_180", "P_206", "P_221"),
    decimal.Decimal(17): Positions("P_34", "P_62", "P_86", "P_119", "P_129", "P_142", "P_181", "P_207", "P_222"),
}


class Purpose:
    """What a return is filed as, per the form's CelZlozenia (P_6)."""

    FIRST = "1"
    CORRECTION = "2"


class Opp(NamedTuple):
    """The 1.5% a return asks to be given to an organizacja pożytku publicznego (part T).

    The amount is not among it: it is the most art. 21b ust. 1 of the ryczałt act allows
    (`opp_amount`), worked out from the return's own tax.
    """

    krs: str
    purpose: str
    consent: bool


class UnfilableError(Exception):
    """Raised when a year cannot be stated as a PIT-28 this application produces."""


class ElsewhereError(UnfilableError):
    """Raised for a return to file in e-Urząd Skarbowy instead: one of a year below nothing at one
    rate, or a correction that needs written reasons (`REASONS_ABOVE`)."""


class Figures(NamedTuple):
    """What a return states the year comes to, kept beside it so a list reads without parsing it.

    `balance` is what is left to pay, P_237, or minus the overpayment, P_238.
    """

    revenue: decimal.Decimal
    ryczalt: decimal.Decimal
    balance: decimal.Decimal


def render(schedule: Schedule, *, purpose: str = Purpose.FIRST, opp: Opp | None = None) -> bytes:
    """Render a year as its PIT-28.

    Raises UnfilableError when the year cannot be stated: no form for it, revenue below nothing, in
    all or at one rate, no months of business, a taxpayer the form cannot be filled in for, or a
    correction that needs written reasons.
    """
    form = _refuse_unfilable(schedule, purpose)

    # Prefixed as the e-Deklaracje specification's own examples prefix the form's namespace.
    root = etree.Element(_name(form, "Deklaracja"), nsmap={"tns": form.namespace})
    _header(root, form, schedule, purpose=purpose)
    _taxpayer(root, form, schedule.seller)
    _positions(root, form, schedule, purpose=purpose, opp=opp)
    _element(root, form, "Pouczenia", "1")

    return etree.tostring(root, encoding="UTF-8", xml_declaration=True, pretty_print=True)


def validate(xml: bytes) -> None:
    """Check a PIT-28 against the schema of the form it was rendered as.

    Raises SchemaValidationError describing every violation found.
    """
    form = _form_of(xml)
    schema.validate(xml, name=form.schema, what=form.system_code)


def purpose_of(xml: bytes) -> str:
    """The CelZlozenia a return states, which is what it was produced as."""
    root = etree.fromstring(xml, schema.parser())
    namespace = etree.QName(root).namespace

    return root.findtext(f"{{{namespace}}}Naglowek/{{{namespace}}}CelZlozenia") or ""


def opp_of(xml: bytes) -> Opp | None:
    """The 1.5% a return asks for, read back off it, or nothing where it asks for none."""
    root = etree.fromstring(xml, schema.parser())
    namespace = etree.QName(root).namespace

    def position(name: str) -> str:
        return root.findtext(f"{{{namespace}}}PozycjeSzczegolowe/{{{namespace}}}{name}") or ""

    krs = position("P_253")
    if not krs:
        return None

    return Opp(krs=krs, purpose=position("P_255"), consent=position("P_256") == "1")


def positions_of(xml: bytes) -> list[tuple[str, str]]:
    """Every figure a return states, its PozycjeSzczegolowe by name, in order: what tells two
    returns for the same year apart beyond the year's totals."""
    root = etree.fromstring(xml, schema.parser())
    namespace = etree.QName(root).namespace
    positions = root.find(f"{{{namespace}}}PozycjeSzczegolowe")
    if positions is None:
        return []

    return [(etree.QName(position).localname, position.text or "") for position in positions]


def months_of(xml: bytes) -> dict[int, decimal.Decimal]:
    """The ryczałt a return states for each month of the year (part Q), by the month's number."""
    stated = dict(positions_of(xml))
    positions = {month: f"P_{FIRST_MONTH_POSITION + month - 1}" for month in range(1, 13)}

    return {month: decimal.Decimal(stated[name]) for month, name in positions.items() if name in stated}


def changed_since(schedule: Schedule, xml: bytes) -> bool:
    """Whether the year no longer comes to what a return states, which a correction puts right.

    The figures alone, so the taxpayer's details, which are stated as they were on the day of filing,
    are not asked for, and neither is the 1.5% for an OPP, which is the taxpayer's choice. A year whose
    figures the form cannot state any longer has changed too: the return stated them. A figure of
    nothing says the same as one left out, as January's does once the start date moves past it.
    """
    try:
        _refuse_figures(schedule)
    except UnfilableError:
        return True

    form = _form_of(xml)
    root = etree.Element(_name(form, "Deklaracja"))
    _positions(root, form, schedule, purpose=Purpose.FIRST, opp=None)

    def figures(document: bytes) -> dict[str, decimal.Decimal]:
        stated = {name: decimal.Decimal(text) for name, text in positions_of(document) if name not in CHOSEN_POSITIONS}
        return {name: amount for name, amount in stated.items() if amount}

    return figures(etree.tostring(root)) != figures(xml)


def filename(nip: str, year: int) -> str:
    """What the downloaded return is called."""
    return f"PIT-28-{nip}-{year}.xml"


def figures_of(schedule: Schedule) -> Figures:
    """What the year's return states: its przychód (P_63), ryczałt (P_232) and balance.

    The balance is the form's: the ryczałt less what was paid, both in whole złote (P_236 being
    whole złote), which is the Overview's balance whenever the payments are.
    """
    register = schedule.register
    paid = whole_zlote(schedule.paid)

    return Figures(revenue=register.revenue, ryczalt=register.tax, balance=register.tax - paid)


def opp_amount(ryczalt: decimal.Decimal) -> decimal.Decimal:
    """The most a return with this ryczałt can give an OPP (art. 21b ust. 1 of the ryczałt act):
    1.5% of it, down to tens of groszy."""
    return (ryczalt * OPP_SHARE).quantize(TEN_GROSZY, rounding=decimal.ROUND_DOWN)


def refusal(schedule: Schedule, *, purpose: str = Purpose.FIRST) -> str:
    """Why the year cannot be stated as a PIT-28 filed as `purpose`, or nothing where it can."""
    try:
        _refuse_unfilable(schedule, purpose)
    except UnfilableError as error:
        return str(error)

    return ""


def _refuse_unfilable(schedule: Schedule, purpose: str) -> Form:
    """Say what stops the year from being stated, before any of it is rendered, or the form it is
    stated on.

    Each of these fails at validation too, or renders a return that validates and is wrong, but
    not as a sentence naming what stands in the way.
    """
    year = schedule.year

    # A year that lists no months has no return to produce here, whatever else stands in the way.
    unlisted = obligations.unlisted(schedule.seller, year, "PIT-28")
    if unlisted:
        raise UnfilableError(unlisted)

    form = FORMS.get(year)
    if form is None:
        message = f"PIT-28 for {year} can't be produced here. File it in e-Urząd Skarbowy."
        raise UnfilableError(message)

    _refuse_figures(schedule, purpose)

    missing = schedule.seller.missing_for_pit28
    if missing:
        message = f"Enter the seller's {listed(missing)}."
        raise UnfilableError(message)

    if purpose == Purpose.CORRECTION and _overpaid(schedule) > REASONS_ABOVE:
        message = "A correction claiming back more than 10 000 zł needs written reasons. File it in e-Urząd Skarbowy."
        raise ElsewhereError(message)

    return form


def _refuse_figures(schedule: Schedule, purpose: str = Purpose.FIRST) -> None:
    """Say which of the year's figures the form cannot state, whoever the taxpayer is."""
    year = schedule.year
    register = schedule.register

    unknown = next((rate for rate in register.rates if rate not in RATES), None)
    if unknown is not None:
        message = (
            f"PIT-28 has no column for przychód at {unknown.normalize()}%. Check the ryczałt rate on the contract."
        )
        raise UnfilableError(message)

    # Every amount the form takes is at least nothing.
    if register.revenue < 0:
        message = f"Przychód for {year} is negative. Check the year's invoices and corrections in the Register."
        raise UnfilableError(message)

    # An FX loss on an invoice of the year before, say, at a rate the year bills nothing at. Art. 12
    # ust. 3 taxes each activity at its own rate, and nothing found says whether the loss may lower
    # the revenue at another, so the year is refused rather than stated without it.
    below = next((rate for rate in register.rates if register.revenue_at(rate) < 0), None)
    if below is not None:
        what = "any correction" if purpose == Purpose.CORRECTION else "your PIT-28"
        message = (
            f"Przychód at {below.normalize()}% for {year} is negative. Check it in the Register. If it is right, "
            f"file {what} in e-Urząd Skarbowy."
        )
        raise ElsewhereError(message)


def _overpaid(schedule: Schedule) -> decimal.Decimal:
    """How much more was paid for the year than its ryczałt, or less than nothing: what the return
    states as overpaid, and what was paid of an earlier return's balance, which the form has no
    position for."""
    payments = schedule.seller.tax_payments.filter(settles_year=schedule.year)

    return sum((payment.amount for payment in payments), -figures_of(schedule).balance)


def _form_of(xml: bytes) -> Form:
    """The form a rendered return is, read off its namespace.

    Raises ValueError for a document that is none of the forms kept here.
    """
    namespace = etree.QName(etree.fromstring(xml, schema.parser())).namespace

    form = next((form for form in FORMS.values() if form.namespace == namespace), None)
    if form is None:
        message = f"No PIT-28 form is kept here for the namespace {namespace}."
        raise ValueError(message)

    return form


def _name(form: Form, local: str) -> str:
    return f"{{{form.namespace}}}{local}"


def _element(parent: etree._Element, form: Form, name: str, text: str, **attributes: str) -> etree._Element:
    child = etree.SubElement(parent, _name(form, name), attributes)
    child.text = text
    return child


def _header(root: etree._Element, form: Form, schedule: Schedule, *, purpose: str) -> None:
    header = etree.SubElement(root, _name(form, "Naglowek"))

    _element(
        header,
        form,
        "KodFormularza",
        FORM_CODE,
        kodSystemowy=form.system_code,
        kodPodatku=TAX_CODE,
        rodzajZobowiazania=LIABILITY,
        wersjaSchemy=form.schema_version,
    )
    _element(header, form, "WariantFormularza", form.variant)
    _element(header, form, "CelZlozenia", purpose, poz="P_6")
    _element(header, form, "Rok", str(schedule.year))
    _element(header, form, "KodUrzedu", schedule.seller.kod_urzedu)


def _taxpayer(root: etree._Element, form: Form, seller: Seller) -> None:
    """Part B: who the taxpayer is, by NIP, and where they live now.

    The NIP rather than the PESEL, because a taxpayer who ran a business in the year files under
    it. A Polish address alone, the only kind the seller's page takes: a seller living abroad files
    elsewhere, as the guide says.
    """
    taxpayer = etree.SubElement(root, _name(form, "Podmiot1"), rola="Podatnik")

    person = etree.SubElement(taxpayer, _name(form, "OsobaFizyczna"))
    _element(person, form, "NIP", seller.nip)
    _element(person, form, "ImiePierwsze", seller.first_name)
    _element(person, form, "Nazwisko", seller.last_name)
    _element(person, form, "DataUrodzenia", seller.date_of_birth.isoformat(), poz="P_10")  # ty: ignore[missing-union-attribute]

    residence = etree.SubElement(taxpayer, _name(form, "AdresZamieszkania"), rodzajAdresu="RAD")
    address = etree.SubElement(residence, _name(form, "AdresPol"))
    _element(address, form, "KodKraju", "PL")
    # Stored as Polish writes the name, in lower case; written in the capitals the Ministry's own
    # forms and the registers use. The schema takes either.
    _element(address, form, "Wojewodztwo", seller.residence_voivodeship.upper())
    _element(address, form, "Powiat", seller.residence_county)
    _element(address, form, "Gmina", seller.residence_commune)
    if seller.residence_street:
        _element(address, form, "Ulica", seller.residence_street)
    _element(address, form, "NrDomu", seller.residence_building)
    if seller.residence_unit:
        _element(address, form, "NrLokalu", seller.residence_unit)
    _element(address, form, "Miejscowosc", seller.residence_town)
    _element(address, form, "KodPocztowy", seller.residence_postcode)


class _Positions:
    """PozycjeSzczegolowe as it is written: each position appended in the order it is given.

    An optional amount that comes to nothing is left out, which is how the form states nothing; a
    required one is written whatever it is.
    """

    def __init__(self, root: etree._Element, form: Form) -> None:
        self.form = form
        self.element = etree.SubElement(root, _name(form, "PozycjeSzczegolowe"))

    def text(self, name: str, text: str) -> None:
        _element(self.element, self.form, name, text)

    def amount(self, name: str, value: decimal.Decimal, *, required: bool = False) -> None:
        """An amount in grosze, TKwota2."""
        if value or required:
            self.text(name, _grosze(value))

    def whole(self, name: str, value: decimal.Decimal, *, required: bool = False) -> None:
        """An amount in whole złote, TKwotaC."""
        if value or required:
            self.text(name, f"{value:f}")


def _positions(root: etree._Element, form: Form, schedule: Schedule, *, purpose: str, opp: Opp | None) -> None:
    """PozycjeSzczegolowe: the return's figures, in the schema's order, each part worked out as the
    form says."""
    positions = _Positions(root, form)

    # A. The kind of correction: one under art. 81 Ordynacji podatkowej.
    if purpose == Purpose.CORRECTION:
        positions.text("P_7", "1")

    columns = _columns(schedule)
    _revenue(positions, schedule, columns)
    due = _ryczalt_due(positions, schedule, columns)
    _settlement(positions, schedule)
    _opp_request(positions, due, opp)


def _revenue(positions: _Positions, schedule: Schedule, columns: Columns) -> None:
    """Parts D to J: the revenue, what comes off it and what is left, in all and at each rate.

    A year with no revenue writes no rate's column, only the totals.
    """
    register = schedule.register
    revenue = register.revenue

    # D. Revenue, on the taxpayer's own name (row 1) and in all (row 5), and each rate's share.
    for at, share in columns:
        positions.amount(at.own, share.revenue)
    positions.amount("P_35", revenue, required=True)
    for at, share in columns:
        positions.amount(at.total, share.revenue)
    positions.amount("P_63", revenue, required=True)
    for at, share in columns:
        positions.amount(at.share, share.percent)

    # E. The social contributions paid, which together may not exceed the revenue, and half the
    # health contribution paid, under art. 11 ust. 1 and 1a.
    social = min(register.social_paid, revenue)
    positions.amount("P_98", social)
    positions.amount("P_100", revenue - social, required=True)
    positions.amount("P_104", social)
    positions.amount("P_105", register.health_deduction)
    positions.amount("P_107", register.health_deduction)

    # F. The deductions apportioned to the rates under art. 11 ust. 3 by the shares of part D, the
    # social one (F.1) and then the health one (F.2), neither more than the rate's revenue leaves.
    for at, share in columns:
        positions.amount(at.social, share.social)
    for at, share in columns:
        positions.amount(at.health, share.health)

    # G, I and J. Revenue after the deductions, unchanged by part H, which this does not use.
    deducted = sum((share.taxable for _, share in columns), ZERO)
    for at, share in columns:
        positions.amount(at.deducted, share.taxable)
    positions.amount("P_144", deducted, required=True)
    for at, share in columns:
        positions.amount(at.adjusted, share.taxable)
    positions.amount("P_183", deducted, required=True)


def _ryczalt_due(positions: _Positions, schedule: Schedule, columns: Columns) -> decimal.Decimal:
    """Parts K to O: each rate's base, the ryczałt on it, and the ryczałt due, which this returns,
    having checked it against the Overview's."""
    # K and L. Each base in whole złote, and the rate applied to it, in grosze.
    for at, share in columns:
        positions.whole(at.base, whole_zlote(share.taxable))
    ryczalt = ZERO
    for at, share in columns:
        ryczalt_at = _ryczalt(whole_zlote(share.taxable), share.rate)
        positions.amount(at.tax, ryczalt_at)
        ryczalt += ryczalt_at
    positions.amount("P_224", ryczalt, required=True)
    positions.amount("P_228", ryczalt, required=True)
    positions.amount("P_230", ryczalt, required=True)

    # N. The ryczałt due, the rates' together in whole złote, which has to be the Overview's.
    due = whole_zlote(ryczalt)
    if due != schedule.annual_tax:
        message = f"PIT-28 for {schedule.year} states {due}, the Overview {schedule.annual_tax}."
        raise AssertionError(message)
    positions.whole("P_232", due, required=True)

    # O. Not the exemption of art. 21 ust. 6-13.
    positions.text("P_235", "3")

    return due


def _settlement(positions: _Positions, schedule: Schedule) -> None:
    """Parts P and Q: what was paid towards the ryczałt, what is left or overpaid, and the months."""
    figures = figures_of(schedule)

    # P. One of the two, to pay or overpaid; to pay where it comes to nothing.
    positions.whole("P_236", whole_zlote(schedule.paid))
    if figures.balance >= 0:
        positions.whole("P_237", figures.balance, required=True)
    else:
        positions.whole("P_238", -figures.balance, required=True)

    # Q. Each month's ryczałt in whole złote, for every month the business ran, one that owed
    # nothing included.
    for month in schedule.months:
        positions.whole(f"P_{FIRST_MONTH_POSITION + month.month - 1}", month.tax, required=True)


def _opp_request(positions: _Positions, due: decimal.Decimal, opp: Opp | None) -> None:
    """Part T: the 1.5% for an OPP, where the return has a tax to give it from."""
    given = opp_amount(due)
    if opp is None or not given:
        return

    positions.text("P_253", opp.krs)
    positions.text("P_254", f"{given:f}")
    if opp.purpose:
        positions.text("P_255", opp.purpose)
    if opp.consent:
        positions.text("P_256", "1")


def _columns(schedule: Schedule) -> Columns:
    """The positions of each rate the year has revenue at, with what the year states at it, in the
    form's order. A rate the form has no column for is refused before anything is rendered.
    """
    shares = {share.rate: share for share in schedule.register.by_rate}

    return [(at, shares[rate]) for rate, at in RATES.items() if rate in shares]


def _ryczalt(base: decimal.Decimal, rate: decimal.Decimal) -> decimal.Decimal:
    """The rate applied to the base, in grosze, which is how part L states it (P_211 to P_222)."""
    return (base * rate / HUNDRED).quantize(GROSZ, rounding=decimal.ROUND_HALF_UP)


def _grosze(value: decimal.Decimal) -> str:
    """An amount as the form's TKwota2: two decimal places."""
    return f"{value.quantize(GROSZ):f}"
