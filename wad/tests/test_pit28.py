"""PIT-28 as the electronic form: what the return states, and what it refuses to state.

The return is worked out from the form's own rules, so these read the positions it writes and
check them against the arithmetic of the paper form and against the Overview, which states the
same year.
"""

from __future__ import annotations

import calendar
import dataclasses
import datetime
import decimal

import pytest
from lxml import etree

from wad import ewidencja, obligations, pit28
from wad.models import ContributionPayment, Invoice, TaxPayment
from wad.tests.clock import today_is
from wad.tests.factories import store_correction, store_invoice
from wad.tests.taxpayer import TaxpayerTestCase

D = decimal.Decimal

# The latest tax year a form is published for, and a day once it is over.
FORM_YEAR = 2026
AFTER_IT = datetime.date(FORM_YEAR + 1, 3, 2)

FORM = pit28.FORMS[FORM_YEAR]

# Where the taxpayer lives, fictional and shaped as the form takes it.
RESIDENCE = {
    "residence_voivodeship": "mazowieckie",
    "residence_county": "M. ST. WARSZAWA",
    "residence_commune": "M. ST. WARSZAWA",
    "residence_street": "ul. Krucza",
    "residence_building": "149",
    "residence_unit": "7",
    "residence_town": "Warszawa",
    "residence_postcode": "00-522",
}


class ReturnTestCase(TaxpayerTestCase):
    """The taxpayer of the register's tests, with a home address, in the year PIT-28(28) is for."""

    def setUp(self) -> None:
        super().setUp()

        # Pinned to the form's year rather than to the year the run falls in, as the register's
        # tests are: the contract runs around it, and the business started before it.
        for field, value in RESIDENCE.items():
            setattr(self.seller, field, value)
        self.seller.business_started_on = datetime.date(FORM_YEAR - 1, 1, 1)
        self.seller.save()
        self.contract.start_date = datetime.date(FORM_YEAR - 1, 1, 1)
        self.contract.end_date = datetime.date(FORM_YEAR + 1, 12, 31)
        self.contract.save()

    def _issued_in(
        self, number: int, *, days: str = "10", price: str = "1000.00", mid: str = "4.0000", year: int = FORM_YEAR
    ) -> Invoice:
        """An invoice for a month of the form's year, or of `year`, issued, at NBP's rate the day before it ends."""
        last = datetime.date(year, number, calendar.monthrange(year, number)[1])
        self._rate(last, mid)
        record = store_invoice(
            self.contract,
            month=datetime.date(year, number, 1),
            lines=[("Software development services", D(days), D(price))],
        )
        Invoice.objects.filter(pk=record.pk).update(state=Invoice.State.ISSUED)
        record.refresh_from_db()

        return record

    def _issued_at(self, rate: str, number: int, *, rises: bool = False, **options: str) -> Invoice:
        """An invoice at a rate of its own, and whether it rises over 100 000 zł."""
        record = self._issued_in(number, **options)  # ty: ignore[invalid-argument-type]
        record.ryczalt_rate, record.rate_rises = D(rate), rises
        record.save()

        return record

    def _contributed(self, on: datetime.date, *, social: str, health: str) -> None:
        ContributionPayment.objects.create(seller=self.seller, paid_on=on, social=D(social), health=D(health))

    def _paid_ryczalt(self, number: int, amount: str) -> None:
        covers = datetime.date(FORM_YEAR, number, 1)
        TaxPayment.objects.create(seller=self.seller, covers=covers, paid_on=covers, amount=D(amount))

    def _schedule(self) -> obligations.Schedule:
        return obligations.schedule(self.seller, FORM_YEAR, frozenset(), today=AFTER_IT)

    def _render(self, **options: object) -> bytes:
        return pit28.render(self._schedule(), **options)  # ty: ignore[invalid-argument-type]


def _positions(xml: bytes) -> dict[str, str]:
    """Every position the return states, by name, as written."""
    root = etree.fromstring(xml)
    found = root.find(f"{{{FORM.namespace}}}PozycjeSzczegolowe")
    assert found is not None

    return {etree.QName(each).localname: each.text or "" for each in found}


def _text(xml: bytes, path: str) -> str:
    """What the element at `path` holds, its parts named without the form's namespace."""
    steps = "/".join(f"{{{FORM.namespace}}}{step}" for step in path.split("/"))

    return etree.fromstring(xml).findtext(steps) or ""


class RenderTests(ReturnTestCase):
    def test_a_year_at_one_rate_with_both_contributions_paid_validates_and_states_exactly_the_form(self) -> None:
        """40 000 zł of revenue at 12%, 1 600 zł of social contributions and 900 zł of health, half
        of which comes off, and 4 000 zł of ryczałt paid: positions as the paper form works them."""
        self._issued_in(3)
        self._contributed(datetime.date(FORM_YEAR, 4, 20), social="1600.00", health="900.00")
        self._paid_ryczalt(3, "4000.00")
        schedule = self._schedule()

        xml = self._render()

        pit28.validate(xml)
        months = {f"P_{239 + index}": str(month.tax) for index, month in enumerate(schedule.months)}
        assert _positions(xml) == {
            "P_30": "40000.00",
            "P_35": "40000.00",
            "P_57": "40000.00",
            "P_63": "40000.00",
            "P_81": "100.00",
            "P_98": "1600.00",
            "P_100": "38400.00",
            "P_104": "1600.00",
            "P_105": "450.00",
            "P_107": "450.00",
            "P_114": "1600.00",
            "P_125": "450.00",
            "P_137": "37950.00",
            "P_144": "37950.00",
            "P_177": "37950.00",
            "P_183": "37950.00",
            "P_202": "37950",
            "P_217": "4554.00",
            "P_224": "4554.00",
            "P_228": "4554.00",
            "P_230": "4554.00",
            "P_232": "4554",
            "P_235": "3",
            "P_236": "4000",
            "P_237": "554",
            **months,
        }
        assert len(months) == 12

    def test_the_return_states_what_the_overview_does(self) -> None:
        self._issued_in(3)
        self._issued_in(7, mid="4.2000")
        self._contributed(datetime.date(FORM_YEAR, 5, 20), social="1774.89", health="1031.17")
        self._paid_ryczalt(3, "4500.00")
        schedule = self._schedule()

        positions = _positions(self._render())

        assert D(positions["P_63"]) == schedule.register.revenue
        assert D(positions["P_232"]) == schedule.annual_tax
        assert D(positions["P_237"]) == schedule.balance
        assert tuple(pit28.figures_of(schedule)) == (
            schedule.register.revenue,
            schedule.annual_tax,
            schedule.balance,
        )

    def test_the_ryczalt_paid_for_the_months_handled_elsewhere_counts_as_paid(self) -> None:
        """Joined in July: the total Ryczałt paid stored for January to June comes into P_236
        beside August's payment recorded on its page, and the balance follows."""
        self.seller.first_month = datetime.date(FORM_YEAR, 7, 1)
        self.seller.earlier_ryczalt_paid = D("4700.00")
        self.seller.save()
        self._issued_in(3)
        self._issued_in(8)
        self._paid_ryczalt(8, "4800.00")
        schedule = self._schedule()

        xml = self._render()

        pit28.validate(xml)
        positions = _positions(xml)
        assert positions["P_236"] == "9500"
        assert schedule.paid == D("9500.00")
        assert D(positions["P_237"]) == schedule.balance

    def test_the_header_and_the_taxpayer_are_the_forms(self) -> None:
        self._issued_in(3)

        xml = self._render()

        root = etree.fromstring(xml)
        code = root.find(f"{{{FORM.namespace}}}Naglowek/{{{FORM.namespace}}}KodFormularza")
        assert code is not None
        assert code.text == "PIT-28"
        assert dict(code.attrib) == {
            "kodSystemowy": "PIT-28 (28)",
            "kodPodatku": "PPE",
            "rodzajZobowiazania": "Z",
            "wersjaSchemy": "1-1E",
        }
        assert _text(xml, "Naglowek/CelZlozenia") == pit28.Purpose.FIRST
        assert _text(xml, "Naglowek/Rok") == str(FORM_YEAR)
        assert _text(xml, "Naglowek/KodUrzedu") == "0225"
        assert _text(xml, "Podmiot1/OsobaFizyczna/NIP") == "5206611611"
        assert _text(xml, "Podmiot1/OsobaFizyczna/DataUrodzenia") == "1985-03-14"
        assert _text(xml, "Podmiot1/AdresZamieszkania/AdresPol/Gmina") == "M. ST. WARSZAWA"
        assert _text(xml, "Podmiot1/AdresZamieszkania/AdresPol/NrLokalu") == "7"
        assert _text(xml, "Pouczenia") == "1"
        assert "P_7" not in _positions(xml)

    def test_the_year_before_is_a_pit_28_27_with_the_same_positions(self) -> None:
        """2025's return is PIT-28(27), whose positions are PIT-28(28)'s: only the header's constants
        and the namespace differ, and it validates against its own schema."""
        self._issued_in(3, year=FORM_YEAR - 1)
        earlier = pit28.FORMS[FORM_YEAR - 1]

        xml = pit28.render(obligations.schedule(self.seller, FORM_YEAR - 1, frozenset(), today=AFTER_IT))

        pit28.validate(xml)
        root = etree.fromstring(xml)
        assert etree.QName(root).namespace == earlier.namespace == "http://crd.gov.pl/wzor/2025/10/10/13916/"
        code = root.find(f"{{{earlier.namespace}}}Naglowek/{{{earlier.namespace}}}KodFormularza")
        assert code is not None
        assert code.get("kodSystemowy") == "PIT-28 (27)"
        assert code.get("wersjaSchemy") == "1-1E"
        assert root.findtext(f"{{{earlier.namespace}}}Naglowek/{{{earlier.namespace}}}WariantFormularza") == "27"
        positions = root.find(f"{{{earlier.namespace}}}PozycjeSzczegolowe")
        assert positions is not None
        assert positions.findtext(f"{{{earlier.namespace}}}P_63") == "40000.00"

    def test_the_voivodeship_is_written_in_capitals(self) -> None:
        """As the Ministry's own forms write it; the seller holds it as Polish writes the name."""
        self._issued_in(3)

        xml = self._render()

        address = f"{{{FORM.namespace}}}Podmiot1/{{{FORM.namespace}}}AdresZamieszkania/{{{FORM.namespace}}}AdresPol"
        assert etree.fromstring(xml).findtext(f"{address}/{{{FORM.namespace}}}Wojewodztwo") == "MAZOWIECKIE"

    def test_an_address_without_a_street_or_a_flat_leaves_both_out(self) -> None:
        self.seller.residence_street = ""
        self.seller.residence_unit = ""
        self.seller.save()
        self._issued_in(3)

        xml = self._render()

        pit28.validate(xml)
        address = etree.fromstring(xml).find(
            f"{{{FORM.namespace}}}Podmiot1/{{{FORM.namespace}}}AdresZamieszkania/{{{FORM.namespace}}}AdresPol"
        )
        assert address is not None
        assert [etree.QName(each).localname for each in address] == [
            "KodKraju",
            "Wojewodztwo",
            "Powiat",
            "Gmina",
            "NrDomu",
            "Miejscowosc",
            "KodPocztowy",
        ]

    def test_a_correction_says_so_twice(self) -> None:
        """CelZlozenia 2, and P_7 naming art. 81 Ordynacji podatkowej as the kind."""
        self._issued_in(3)

        xml = self._render(purpose=pit28.Purpose.CORRECTION)

        pit28.validate(xml)
        assert _text(xml, "Naglowek/CelZlozenia") == "2"
        assert _positions(xml)["P_7"] == "1"
        assert pit28.purpose_of(xml) == pit28.Purpose.CORRECTION

    def test_an_overpaid_year_states_the_overpayment(self) -> None:
        self._issued_in(3)
        self._paid_ryczalt(3, "5000.00")

        positions = _positions(self._render())

        assert positions["P_238"] == "200"
        assert "P_237" not in positions

    def test_a_year_settled_exactly_states_nothing_to_pay(self) -> None:
        """The form takes one of P_237 and P_238, so a balance of nothing is P_237 at 0."""
        self._issued_in(3)
        self._paid_ryczalt(3, "4800.00")

        xml = self._render()

        pit28.validate(xml)
        positions = _positions(xml)
        assert positions["P_237"] == "0"
        assert "P_238" not in positions

    def test_the_months_are_the_ones_the_business_ran(self) -> None:
        """Part Q from the month the business started, in whole złote, a month that owed nothing
        included."""
        self.seller.business_started_on = datetime.date(FORM_YEAR, 9, 1)
        self.seller.save()
        self._issued_in(10)

        xml = self._render()

        pit28.validate(xml)
        months = {name: value for name, value in _positions(xml).items() if 239 <= int(name[2:]) <= 250}
        assert months == {"P_247": "0", "P_248": "4800", "P_249": "0", "P_250": "0"}

    def test_contributions_beyond_the_revenue_come_off_no_more_than_it(self) -> None:
        self._issued_in(3, days="1", price="100.00")
        self._contributed(datetime.date(FORM_YEAR, 4, 20), social="1600.00", health="900.00")

        xml = self._render()

        pit28.validate(xml)
        positions = _positions(xml)
        assert positions["P_98"] == "400.00"
        assert positions["P_100"] == "0.00"
        assert positions["P_105"] == "450.00"
        assert "P_125" not in positions
        assert positions["P_144"] == "0.00"
        assert positions["P_232"] == "0"

    def test_a_rate_that_comes_to_half_a_grosz_is_rounded_as_the_form_rounds_it(self) -> None:
        """At 5.5% a base of 9 zł is 0.495 zł: 0.50 in part L, and so 1 zł due, which the Overview
        states too."""
        self.contract.ryczalt_rate = D("5.50")
        self.contract.save()
        self._issued_in(3, days="1", price="2.25")

        xml = self._render()

        positions = _positions(xml)
        assert positions["P_198"] == "9"
        assert positions["P_213"] == "0.50"
        assert positions["P_232"] == "1"
        assert self._schedule().annual_tax == D(1)


def _sum(positions: dict[str, str], *names: str) -> decimal.Decimal:
    """What the positions come to, one left out stating nothing."""
    return sum((D(positions.get(name, "0")) for name in names), D(0))


class SeveralRatesTests(ReturnTestCase):
    """A year at several rates, each in its own column of the form."""

    def _stated(self) -> dict[str, str]:
        """The year's positions, once the return passed what holds for every one: the schema, each
        total of the form being the sum it names, and the balance being the Overview's."""
        xml = self._render()
        pit28.validate(xml)
        stated = _positions(xml)
        at = pit28.RATES.values()

        for total, parts in (
            ("P_35", [each.own for each in at]),
            ("P_63", [each.total for each in at]),
            ("P_144", [each.deducted for each in at]),
            ("P_183", [each.adjusted for each in at]),
            ("P_224", [each.tax for each in at]),
        ):
            assert D(stated[total]) == _sum(stated, *parts), total
        assert _sum(stated, "P_237") - _sum(stated, "P_238") == ewidencja.whole_zlote(self._schedule().balance)
        assert D(stated["P_232"]) == self._schedule().annual_tax

        return stated

    def _corrected(self, record: Invoice, pln: str, *, on: datetime.date) -> None:
        """A price cut agreed after the invoice was issued, for this much in PLN."""
        store_correction(record, pln, cause=Invoice.CorrectionCause.LATER_EVENT, issued_on=on)

    def test_two_rates_state_exactly_the_form(self) -> None:
        """120 000 zł at 12% and 60 000 zł at 8.5% are 66.67% and 33.33% of the year. The 19 000 zł of
        social contributions split by those shares (F.1), and so does half the 10 000 zł of health
        (F.2). Each base is rounded on its own (K), and only the sum of the ryczałt is (N)."""
        self._issued_at("12.00", 3, days="30")
        self._issued_at("8.50", 4, days="15")
        self._contributed(datetime.date(FORM_YEAR, 5, 20), social="19000.00", health="10000.00")
        self._paid_ryczalt(3, "14000.00")
        months = {f"P_{239 + index}": str(month.tax) for index, month in enumerate(self._schedule().months)}

        assert self._stated() == {
            "P_28": "60000.00",
            "P_30": "120000.00",
            "P_35": "180000.00",
            "P_55": "60000.00",
            "P_57": "120000.00",
            "P_63": "180000.00",
            "P_79": "33.33",
            "P_81": "66.67",
            "P_98": "19000.00",
            "P_100": "161000.00",
            "P_104": "19000.00",
            "P_105": "5000.00",
            "P_107": "5000.00",
            "P_112": "6332.70",
            "P_114": "12667.30",
            "P_123": "1666.50",
            "P_125": "3333.50",
            "P_135": "52000.80",
            "P_137": "103999.20",
            "P_144": "156000.00",
            "P_175": "52000.80",
            "P_177": "103999.20",
            "P_183": "156000.00",
            "P_200": "52001",
            "P_202": "103999",
            "P_215": "4420.09",
            "P_217": "12479.88",
            "P_224": "16899.97",
            "P_228": "16899.97",
            "P_230": "16899.97",
            "P_232": "16900",
            "P_235": "3",
            "P_236": "14000",
            "P_237": "2900",
            **months,
        }

    def test_shares_rounded_down_are_stated_so(self) -> None:
        """A third is 33.33% for each, 99.99% together. The figures are those the Ministry's interactive
        PIT-28(27) works out of the same year."""
        for rate, number in (("17.00", 2), ("15.00", 3), ("12.00", 4)):
            self._issued_at(rate, number, days="9.37", price="1033.33", mid="4.3219")
        self._contributed(datetime.date(FORM_YEAR, 5, 20), social="1773.45", health="831.13")

        stated = self._stated()

        assert (stated["P_104"], stated["P_107"]) == ("1773.45", "415.57")
        assert {stated[name] for name in ("P_81", "P_85", "P_86")} == {"33.33"}
        assert {stated[name] for name in ("P_114", "P_118", "P_119")} == {"591.09"}
        assert {stated[name] for name in ("P_125", "P_128", "P_129")} == {"138.51"}
        assert {stated[name] for name in ("P_137", "P_141", "P_142")} == {"41116.33"}
        assert (stated["P_144"], stated["P_224"], stated["P_232"]) == ("123348.99", "18091.04", "18091")

    def test_shares_rounded_up_are_stated_so(self) -> None:
        """100 000 zł, 50 000 zł and 30 000 zł are 55.56%, 27.78% and 16.67%, 100.01% together. As the
        Ministry's interactive PIT-28(27) works out the same year."""
        self._issued_at("8.50", 3, days="25")
        self._issued_at("12.00", 4, days="12.5")
        self._issued_at("17.00", 5, days="7.5")
        self._contributed(datetime.date(FORM_YEAR, 5, 20), social="19000.00", health="10000.00")

        stated = self._stated()

        assert (stated["P_79"], stated["P_81"], stated["P_86"]) == ("55.56", "27.78", "16.67")
        assert (stated["P_112"], stated["P_114"], stated["P_119"]) == ("10556.40", "5278.20", "3167.30")
        assert (stated["P_123"], stated["P_125"], stated["P_129"]) == ("2778.00", "1389.00", "833.50")
        assert (stated["P_200"], stated["P_202"], stated["P_207"]) == ("86666", "43333", "25999")
        assert (stated["P_144"], stated["P_224"], stated["P_232"]) == ("155997.60", "16986.40", "16986")

    def test_odd_amounts_at_three_rates_state_what_the_ministrys_form_does(self) -> None:
        """Research over 100 000 zł beside programming, in PLN converted from invoices in another
        currency, as the interactive PIT-28(27) works it out."""
        self._issued_at("8.50", 3, rises=True, days="20.5", price="1033.33", mid="4.3219")
        self._issued_at("8.50", 4, rises=True, days="12.5", price="987.65", mid="4.2371")
        self._issued_at("12.00", 5, days="17.25", price="1011.11", mid="4.2893")
        self._contributed(datetime.date(FORM_YEAR, 5, 20), social="17831.47", health="9843.21")
        self._paid_ryczalt(3, "6000.00")
        self._paid_ryczalt(5, "7000.00")

        stated = self._stated()

        assert (stated["P_55"], stated["P_57"], stated["P_59"]) == ("100000.00", "74812.47", "43861.64")
        assert (stated["P_79"], stated["P_81"], stated["P_83"]) == ("45.73", "34.21", "20.06")
        assert (stated["P_112"], stated["P_114"], stated["P_116"]) == ("8154.33", "6100.15", "3576.99")
        assert (stated["P_123"], stated["P_125"], stated["P_126"]) == ("2250.65", "1683.68", "987.27")
        assert (stated["P_135"], stated["P_137"], stated["P_139"]) == ("89595.02", "67028.64", "39297.38")
        assert (stated["P_200"], stated["P_202"], stated["P_204"]) == ("89595", "67029", "39297")
        assert (stated["P_215"], stated["P_217"], stated["P_219"]) == ("7615.58", "8043.48", "4912.13")
        assert (stated["P_224"], stated["P_232"], stated["P_237"]) == ("20571.19", "20571", "7571")

    def test_the_part_over_100_000_is_in_the_column_of_the_business_and_not_of_private_rental(self) -> None:
        """130 000 zł of research: 100 000 zł at 8.5% and 30 000 zł at 12.5%, beside 50 000 zł at 12%.
        P_54 and P_58 are private rental's."""
        self._issued_at("8.50", 3, rises=True, days="20")
        self._issued_at("8.50", 4, rises=True, days="12.5")
        self._issued_at("12.00", 5, days="12.5")
        self._contributed(datetime.date(FORM_YEAR, 5, 20), social="12000.00", health="6000.00")

        stated = self._stated()

        assert (stated["P_28"], stated["P_30"], stated["P_31"]) == ("100000.00", "50000.00", "30000.00")
        assert (stated["P_55"], stated["P_57"], stated["P_59"]) == ("100000.00", "50000.00", "30000.00")
        assert (stated["P_79"], stated["P_81"], stated["P_83"]) == ("55.56", "27.78", "16.67")
        assert (stated["P_200"], stated["P_202"], stated["P_204"]) == ("91666", "45833", "27500")
        assert (stated["P_215"], stated["P_217"], stated["P_219"]) == ("7791.61", "5499.96", "3437.50")
        assert stated["P_232"] == "16729"
        rental = {
            "P_54",
            "P_58",
            "P_78",
            "P_82",
            "P_111",
            "P_115",
            "P_134",
            "P_138",
            "P_199",
            "P_203",
            "P_214",
            "P_218",
        }
        assert not rental & set(stated)

    def test_the_health_contribution_alone_is_split_too(self) -> None:
        """What a taxpayer insured by a job pays: no social contributions, so parts E.1 and F.1 stay empty."""
        self._issued_at("12.00", 3, days="30")
        self._issued_at("8.50", 4, days="15")
        self._contributed(datetime.date(FORM_YEAR, 5, 20), social="0.00", health="10000.00")

        stated = self._stated()

        assert not {"P_98", "P_104", "P_112", "P_114"} & set(stated)
        assert (stated["P_123"], stated["P_125"]) == ("1666.50", "3333.50")
        assert (stated["P_200"], stated["P_202"]) == ("58334", "116667")

    def test_deductions_larger_than_the_year_leave_every_rate_with_nothing_to_tax(self) -> None:
        self._issued_at("12.00", 3, days="1")
        self._issued_at("8.50", 4, days="2")
        self._contributed(datetime.date(FORM_YEAR, 5, 20), social="19000.00", health="10000.00")

        stated = self._stated()

        assert (stated["P_104"], stated["P_144"], stated["P_232"]) == ("12000.00", "0.00", "0")

    def test_a_price_cut_comes_off_its_own_rate(self) -> None:
        """8 000 zł off the 12% invoice after it was issued."""
        march = self._issued_at("12.00", 3)
        self._issued_at("8.50", 4)
        self._corrected(march, "-8000.00", on=datetime.date(FORM_YEAR, 5, 5))

        stated = self._stated()

        assert (stated["P_55"], stated["P_57"], stated["P_63"]) == ("40000.00", "32000.00", "72000.00")

    @today_is(AFTER_IT)
    def test_a_price_cut_december_left_comes_off_the_year(self) -> None:
        """December's 8.5% is less than the cut, whose rest December leaves for the return."""
        self._issued_at("12.00", 12)
        october = self._issued_at("8.50", 10)
        self._issued_at("8.50", 12, days="1")
        self._corrected(october, "-20000.00", on=datetime.date(FORM_YEAR, 12, 20))
        assert self._schedule().months[-1].cut_left == D("16000.00")

        stated = self._stated()

        assert (stated["P_55"], stated["P_57"]) == ("24000.00", "40000.00")
        assert D(stated["P_232"]) < self._schedule().tax

    def test_a_rate_corrected_to_nothing_has_no_column(self) -> None:
        march = self._issued_at("12.00", 3)
        self._issued_at("8.50", 4)
        self._corrected(march, "-40000.00", on=datetime.date(FORM_YEAR, 4, 30))

        stated = self._stated()

        assert (stated["P_55"], stated["P_63"], stated["P_79"]) == ("40000.00", "40000.00", "100.00")
        assert not {"P_30", "P_57", "P_81"} & set(stated)

    def test_a_rate_below_nothing_is_refused_though_the_year_is_not(self) -> None:
        """An invoice of the year before, paid in the year at a loss, at a rate the year has no other
        przychód at. The form takes no minus, and the other rate's przychód is not lowered by it."""
        self._issued_at("12.00", 3)
        self._issued_at("8.50", 12, year=FORM_YEAR - 1)  # ty: ignore[invalid-argument-type]
        before = Invoice.objects.get(ryczalt_rate=D("8.50"))
        self._paid(before, datetime.date(FORM_YEAR, 1, 15), "3.9000")

        assert self._schedule().register.revenue_at(D("8.50")) < 0
        assert pit28.refusal(self._schedule()) == (
            f"Przychód at 8.5% for {FORM_YEAR} is negative. Check it in the Register. If it is right, file your PIT-28 "
            "in e-Urząd Skarbowy."
        )
        with pytest.raises(pit28.ElsewhereError, match="is negative"):
            self._render()

    def test_a_rate_of_10_percent_is_named_so(self) -> None:
        """And not 1E+1%."""
        before = self._issued_at("10.00", 12, year=FORM_YEAR - 1)  # ty: ignore[invalid-argument-type]
        self._paid(before, datetime.date(FORM_YEAR, 1, 15), "3.9000")

        assert pit28.refusal(self._schedule()).startswith(f"Przychód at 10% for {FORM_YEAR} is negative.")

    def test_a_correction_claiming_back_over_10_000_is_refused_at_several_rates_too(self) -> None:
        """4 800 zł and 3 400 zł of ryczałt."""
        self._issued_at("12.00", 3)
        self._issued_at("8.50", 4)
        self._paid_ryczalt(3, "18200.00")
        assert pit28.refusal(self._schedule(), purpose=pit28.Purpose.CORRECTION) == ""

        self._paid_ryczalt(4, "1.00")

        assert "needs written reasons" in pit28.refusal(self._schedule(), purpose=pit28.Purpose.CORRECTION)


class OppTests(ReturnTestCase):
    def test_the_most_the_act_allows_is_asked_for(self) -> None:
        """1.5% of 4 554 zł is 68.31 zł, rounded down to tens of groszy."""
        self._issued_in(3)
        self._contributed(datetime.date(FORM_YEAR, 4, 20), social="1600.00", health="900.00")

        xml = self._render(opp=pit28.Opp(krs="0009999999", purpose="Cel szczegółowy", consent=True))

        pit28.validate(xml)
        positions = _positions(xml)
        assert positions["P_253"] == "0009999999"
        assert positions["P_254"] == "68.3"
        assert positions["P_255"] == "Cel szczegółowy"
        assert positions["P_256"] == "1"
        assert pit28.opp_of(xml) == pit28.Opp(krs="0009999999", purpose="Cel szczegółowy", consent=True)

    def test_neither_a_purpose_nor_the_consent_is_required(self) -> None:
        self._issued_in(3)

        xml = self._render(opp=pit28.Opp(krs="0009999999", purpose="", consent=False))

        pit28.validate(xml)
        positions = _positions(xml)
        assert "P_255" not in positions
        assert "P_256" not in positions

    def test_a_year_with_no_tax_gives_nothing(self) -> None:
        """No revenue, so no ryczałt, and 1.5% of nothing is not asked for."""
        xml = self._render(opp=pit28.Opp(krs="0009999999", purpose="", consent=True))

        pit28.validate(xml)
        assert "P_253" not in _positions(xml)
        assert pit28.opp_of(xml) is None

    def test_the_amount_rounds_down(self) -> None:
        assert pit28.opp_amount(D(4554)) == D("68.3")
        assert pit28.opp_amount(D(6)) == D("0")
        assert pit28.opp_amount(D(7)) == D("0.1")


class RefusalTests(ReturnTestCase):
    def _refused(self, schedule: obligations.Schedule | None = None) -> str:
        with pytest.raises(pit28.UnfilableError) as raised:
            pit28.render(schedule or self._schedule())

        assert pit28.refusal(schedule or self._schedule()) == str(raised.value)

        return str(raised.value)

    def test_a_year_with_no_form_is_refused(self) -> None:
        formless = min(pit28.FORMS) - 1
        self.seller.business_started_on = datetime.date(formless, 1, 1)
        self.seller.save()
        schedule = obligations.schedule(self.seller, formless, frozenset(), today=AFTER_IT)

        with pytest.raises(pit28.UnfilableError, match=f"PIT-28 for {formless} can't be produced here"):
            pit28.render(schedule)

    def test_a_seller_without_a_home_address_is_told_what_to_enter(self) -> None:
        self.seller.residence_voivodeship = ""
        self.seller.residence_postcode = ""
        self.seller.save()

        assert self._refused() == "Enter the seller's województwo and postcode."

    def test_a_seller_without_a_tax_office_is_told_so_first(self) -> None:
        self.seller.kod_urzedu = ""
        self.seller.residence_town = ""
        self.seller.save()

        assert self._refused() == "Enter the seller's tax office and town."

    def test_a_year_before_the_business_is_refused(self) -> None:
        self.seller.business_started_on = datetime.date(FORM_YEAR + 1, 1, 1)
        self.seller.save()

        assert (
            self._refused()
            == f"The business did not run in {FORM_YEAR}. Check the business start date on the seller's page."
        )

    def test_a_year_before_the_first_month_is_refused_as_filed_as_before(self) -> None:
        """The business ran in the year, which was handled elsewhere: its start date is right."""
        self.seller.first_month = datetime.date(FORM_YEAR + 1, 1, 1)
        self.seller.save()

        assert self._refused() == f"File PIT-28 for {FORM_YEAR} as you did before."

    def test_a_year_whose_revenue_comes_to_less_than_nothing_is_refused(self) -> None:
        self._issued_in(3)
        schedule = self._schedule()
        (entry,) = schedule.register.entries
        below = dataclasses.replace(
            schedule,
            register=dataclasses.replace(schedule.register, entries=(dataclasses.replace(entry, amount=D(-1)),)),
        )

        assert (
            self._refused(below)
            == f"Przychód at 12% for {FORM_YEAR} is negative. Check it in the Register. If it is right, file your "
            "PIT-28 in e-Urząd Skarbowy."
        )

    def test_a_correction_claiming_back_over_10_000_is_refused(self) -> None:
        """It goes with written reasons (art. 81 par. 2b Ordynacji podatkowej), which nothing here sends."""
        self._issued_in(3)
        self._paid_ryczalt(3, "14800.00")
        assert pit28.refusal(self._schedule(), purpose=pit28.Purpose.CORRECTION) == ""

        self._paid_ryczalt(4, "1.00")
        refusal = pit28.refusal(self._schedule(), purpose=pit28.Purpose.CORRECTION)

        assert refusal == (
            "A correction claiming back more than 10 000 zł needs written reasons. File it in e-Urząd Skarbowy."
        )
        with pytest.raises(pit28.UnfilableError, match="needs written reasons"):
            self._render(purpose=pit28.Purpose.CORRECTION)
        assert pit28.refusal(self._schedule()) == ""

    def test_what_was_paid_of_the_filed_return_counts_towards_what_a_correction_claims_back(self) -> None:
        self._issued_in(3)
        self._paid_ryczalt(3, "4800.00")

        def pay(amount: int) -> str:
            """Pay a part of the balance, and say what a correction is then refused for."""
            TaxPayment.objects.create(
                seller=self.seller, settles_year=FORM_YEAR, paid_on=datetime.date(FORM_YEAR + 1, 4, 1), amount=D(amount)
            )

            return pit28.refusal(self._schedule(), purpose=pit28.Purpose.CORRECTION)

        assert pay(10_000) == ""
        assert "needs written reasons" in pay(1)

    def test_a_year_that_can_be_stated_says_nothing(self) -> None:
        self._issued_in(3)

        assert pit28.refusal(self._schedule()) == ""


def test_the_downloaded_return_is_named_by_the_nip_and_the_year() -> None:
    assert pit28.filename("5206611611", FORM_YEAR) == "PIT-28-5206611611-2026.xml"
