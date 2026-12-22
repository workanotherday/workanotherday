"""The businesses run elsewhere that the seeded joining accounts play (wad/fakes/elsewhere.py):
their definitions, the documents built from them, the business clock showing their records, the card
on /fake/, the seed and the fake CEIDG.

The day is 4 December 2026, the first month December for every persona but Ola. NBP's
rates move from day to day here, so the FX differences come out as gains and losses.
"""

from __future__ import annotations

import dataclasses
import datetime
import decimal
import io
import pathlib
import tempfile
import zipfile
from io import StringIO
from typing import TYPE_CHECKING
from unittest import mock

import pytest
from allauth.account.models import EmailAddress
from django.contrib.auth.models import User
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from lxml import etree

from wad import accounts, ceidg, contributions, dra_import, entries, jpk, nrb, parties, ppe_import, teryt
from wad.fakes import ceidg as fake_ceidg
from wad.fakes import elsewhere, ppe
from wad.fakes.ksef import Ksef
from wad.management.commands import seed_dev
from wad.models import RegisterEntry, Seller
from wad.nip import valid_nip
from wad.tests.clock import today_is

if TYPE_CHECKING:
    from wad.tests.http import Publisher

D = decimal.Decimal

DAY = datetime.date(2026, 12, 4)

AGNIESZKA, TOMASZ, KASIA, PAWEL, OLA = (each.key for each in elsewhere.PERSONAS)

# The day each persona's documents are read on: the seed's, and for Ola the first working day of
# January, once December's DRA is filed and she can join.
READ_ON = {OLA: datetime.date(2027, 1, 7)}


def rate(day: datetime.date) -> D:
    """NBP's EUR rate on a day, moving from day to day."""
    return D("4.2000") + D(day.toordinal() % 9) / 100


def rates(business: elsewhere.Business) -> dict[tuple[str, datetime.date], D]:
    """The rates the history converts at: for each day it names, the rate of the day before."""
    return {
        (currency, day): rate(day - datetime.timedelta(days=1)) for currency, day in elsewhere.rates_needed(business)
    }


def history(key: str, on: datetime.date = DAY) -> elsewhere.History:
    """A persona's history, seeded on `on`, its invoices in KSeF under made-up numbers."""
    business = elsewhere.persona(key).build(on)
    numbers = {
        sale.number: f"{business.taxpayer.nip}-{sale.issued:%Y%m%d}-{position:06X}-0A0B0C-1D"
        for position, sale in enumerate(business.sales)
        if business.in_ksef(sale)
    }

    return elsewhere.work_out(business, rates(business), numbers)


def seller_of(user: User, business: elsewhere.Business) -> Seller:
    """The seller the persona's setup would make."""
    taxpayer = business.taxpayer

    return Seller.objects.create(
        user=user,
        name=taxpayer.business_name,
        address=str(taxpayer.address),
        country="PL",
        nip=taxpayer.nip,
        regon=taxpayer.regon,
        pesel=taxpayer.pesel,
        first_name=taxpayer.first_name,
        last_name=taxpayer.last_name,
        short_name=taxpayer.short_name,
        date_of_birth=taxpayer.born,
        kod_urzedu=taxpayer.tax_office,
        business_started_on=taxpayer.started,
        first_month=business.first_month,
        taxes_enabled=True,
        ulga_na_start=taxpayer.ulga,
        preferential_contributions=taxpayer.preferential,
        chorobowe=taxpayer.chorobowe,
        **dict(taxpayer.home),
    )


class FakesOnTestCase(TestCase):
    """The fakes on, with a database of their own."""

    publisher: Publisher

    def setUp(self) -> None:
        super().setUp()

        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.path = pathlib.Path(directory) / "fakes.sqlite3"
        self.enterContext(override_settings(FAKE_SUBMISSIONS=True, FAKES_DB_PATH=self.path))
        self.histories = elsewhere.Elsewhere(self.path)

    def _seeded(self, key: str, username: str = "") -> User:
        """An account playing a persona, its history kept and its invoices sent to the fake KSeF."""
        persona = elsewhere.persona(key)
        user = User.objects.create_user(username=username or persona.username, password="pw")
        business = persona.build(DAY)
        numbers = elsewhere.send_to_ksef(Ksef(self.path), user.pk, business)
        self.histories.keep(user, business, rates(business), numbers, complete=True)

        return user


class PersonaTests(TestCase):
    def test_every_taxpayer_is_one_the_setup_wizard_takes(self) -> None:
        """Valid NIP, REGON, PESEL (its date of birth in it) and bank account, a tax office of the
        list, a home address the TERYT register holds, in the województwo, powiat and gmina given,
        and a przychód to authorise a return with."""
        for each in elsewhere.PERSONAS:
            with self.subTest(persona=each.key):
                business = each.build(DAY)
                taxpayer = business.taxpayer
                home = taxpayer.home

                assert valid_nip(taxpayer.nip)
                assert taxpayer.nip == each.nip
                assert parties.valid_regon(taxpayer.regon)
                assert parties.valid_pesel(taxpayer.pesel)
                assert taxpayer.pesel[:6] == f"{taxpayer.born:%y%m%d}"
                assert taxpayer.tax_office_name
                assert len(taxpayer.short_name) <= 31
                assert nrb.valid(taxpayer.iban)
                assert business.returned_revenue > 0
                assert teryt.place(home["residence_town"], home["residence_street"]) == {
                    "residence_voivodeship": home["residence_voivodeship"],
                    "residence_county": home["residence_county"],
                    "residence_commune": home["residence_commune"],
                }

    def test_agnieszkas_invoices_are_in_ksef_from_april_2026_and_one_month_is_paid_in_two(self) -> None:
        """Monthly EUR invoices from a tool sending to KSeF, December's issued on 2 January, one
        correction, one PLN invoice; one month's ryczałt in two transfers, everything else whole."""
        records = history(AGNIESZKA).as_of(DAY)
        sales = {each.sale.number: each for each in records.sales}

        assert not sales["FV/2026/03/1"].in_ksef
        assert sales["FV/2026/04/1"].in_ksef
        assert sales["FV/2025/12/1"].sale.issued == datetime.date(2026, 1, 2)
        assert sales["FV/2026/10/K1"].sale.corrects == "FV/2026/09/1"
        assert sales["FV/2026/08/2"].sale.currency == "PLN"
        ryczalt, *payments = [each.amount for each in records.taxes if each.month == datetime.date(2026, 7, 1)]
        assert len(payments) == 2
        assert payments[0] == D(1000)
        assert sum(payments) == -ryczalt
        assert all(
            len([each for each in records.taxes if each.month == month and each.kind == ppe.PAYMENT]) == 1
            for month in {each.month for each in records.taxes}
            if month != datetime.date(2026, 7, 1)
        )
        differences = [row.amount for row in records.register if row.kind == elsewhere.ewidencja.EntryKind.DIFFERENCE]
        assert any(amount > 0 for amount in differences)
        assert any(amount < 0 for amount in differences)

    def test_tomasz_plants_each_difference_on_any_seed_day_from_june(self) -> None:
        """January's składki 100.00 short, March's in two transfers coming to less than the DRA, the
        DRA of April, when his health band rises, corrected, February's ryczałt never paid, the year
        before refunded, and the last month's ryczałt paid the day before the seed, every one there
        on the seed's day itself."""
        january, february, march, april = (datetime.date(2026, month, 1) for month in (1, 2, 3, 4))
        for on in (datetime.date(2026, 6, 1), datetime.date(2026, 7, 15), DAY):
            with self.subTest(on=on):
                built = history(TOMASZ, on)
                records = built.as_of(on)
                zus = [each for each in records.transfers if each.payee == elsewhere.ZUS]
                dras = {(each.month, each.number): each for each in records.dras}
                last = built.business.months[-1]

                split = [each.amount for each in zus if each.covers == march]
                assert len(split) == 2
                assert D(0) < dras[march, "01"].total - sum(split) < 1
                [short] = [each for each in zus if each.covers == january]
                assert dras[january, "01"].total - short.amount == D("100.00")
                pending = [each for each in records.taxes if each.kind == ppe.PAYMENT and each.month == last]
                assert [each.status for each in pending] == ["Oczekująca"]
                assert dras[april, "02"].health > dras[april, "01"].health
                assert not any(number == "02" for month, number in dras if month != april)
                tax = [each.covers for each in built.transfers if each.payee == elsewhere.TAX_OFFICE]
                assert february not in tax
                assert "<p27>" in dras[april, "02"].settles
                [paid] = [
                    each for each in built.transfers if each.payee == elsewhere.TAX_OFFICE and each.covers == last
                ]
                assert paid.day == on - datetime.timedelta(days=1)

    def test_agnieszka_kasia_and_pawel_plant_theirs_on_the_first_seed_day_of_june(self) -> None:
        """Agnieszka's correction and ryczałt in two transfers, Kasia's two rates, Paweł's two DRAs."""
        on = datetime.date(2026, 6, 1)
        agnieszka = history(AGNIESZKA, on).as_of(on)
        kasia = history(KASIA, on).as_of(on)
        pawel = history(PAWEL, on)

        assert [each.sale.corrects for each in agnieszka.sales if each.sale.corrects] == ["FV/2026/03/1"]
        assert len([each for each in agnieszka.taxes if each.kind == ppe.PAYMENT and each.month.month == 1]) == 2
        assert {each.sale.rate for each in kasia.sales} == {D(12), D("8.5")}
        assert [each.month.month for each in pawel.dras] == [4, 5]

    def test_the_settlement_states_its_figures(self) -> None:
        """Blok XII states the year before's base, the contribution on it and the contributions
        declared, the difference being what April's DRA adds to pay."""
        april = next(each for each in history(AGNIESZKA).dras if each.month == datetime.date(2026, 4, 1))
        block = etree.fromstring(april.settles)

        base, owed, declared, due = (D(block.findtext(f"p{number}") or "") for number in (23, 24, 25, 26))
        assert base > 0
        assert owed == (base * 9 / 100).quantize(D("0.01"), rounding=decimal.ROUND_HALF_UP)
        assert owed - declared == due
        assert april.total == april.insurances + april.funds + april.health + due

    def test_the_year_s_base_is_the_months_times_the_band_s_share_of_the_wage(self) -> None:
        """2025's as ZUS's guide to the DRA (May 2026, pp. 34 and 38) states them, rounded once: twelve
        monthly bases of 5129.51 would come to 61 554.12."""
        tables = elsewhere._Tables()

        assert tables.year_health_base(2025, elsewhere.LOWER, 12) == D("61554.10")
        assert tables.year_health_base(2025, elsewhere.UPPER, 12) == D("184662.29")
        assert tables.year_health_base(2025, elsewhere.LOWER, 2) == D("10259.02")

    def test_blok_xii_states_the_year_s_base_rounded_once(self) -> None:
        """Tomasz was insured all of 2025 and ended it in the lowest band: blok XII states 61 554.10
        and 9% of it, not twelve monthly bases of 5129.51, 61 554.12."""
        april = next(each for each in history(TOMASZ).dras if each.month == datetime.date(2026, 4, 1) and each.settles)
        block = etree.fromstring(april.settles)

        assert (block.findtext("p23"), block.findtext("p24")) == ("61554.10", "5539.87")

    def test_a_pending_payment_waits_three_working_days_past_a_holiday(self) -> None:
        """Seeded on 10 November 2026, Tomasz's October ryczałt paid on Monday 9 November is booked
        on Friday 13 November, Independence Day (11 November) not being a working day."""
        on = datetime.date(2026, 11, 10)
        built = history(TOMASZ, on)

        def october(day: datetime.date) -> str:
            return next(
                each.status
                for each in built.as_of(day).taxes
                if each.kind == ppe.PAYMENT and each.month == datetime.date(2026, 10, 1)
            )

        assert [october(datetime.date(2026, 11, day)) for day in (10, 12, 13)] == [
            "Oczekująca",
            "Oczekująca",
            "Rozliczona",
        ]

    def test_kasia_bills_at_two_rates_and_her_start_month_is_insured_in_part(self) -> None:
        records = history(KASIA).as_of(DAY)
        february = records.dras[0]

        assert {each.sale.rate for each in records.sales} == {D(12), D("8.5")}
        assert not any(each.in_ksef for each in records.sales)
        assert february.month == datetime.date(2026, 2, 1)
        assert february.base == (D("1441.80") * 12 / 28).quantize(D("0.01"))
        workshop = datetime.date(2026, 9, 1)
        assert (
            sum(each.sale.amount for each in records.sales if each.sale.revenue_on.replace(day=1) == workshop) <= 10_000
        )

    def test_pawel_has_no_revenue_and_pays_the_health_contribution_alone(self) -> None:
        records = history(PAWEL).as_of(DAY)

        assert records.sales == ()
        assert records.taxes == ()
        assert [(each.month, each.insurances) for each in records.dras] == [(datetime.date(2026, 10, 1), 0)]

    def test_olas_december_is_paid_in_december(self) -> None:
        built = history(OLA)

        assert built.business.first_month == datetime.date(2027, 1, 1)
        [december] = [
            each for each in built.transfers if each.covers == datetime.date(2026, 12, 1) and each.payee == "ZUS"
        ]
        assert december.day == datetime.date(2026, 12, 28)


class SuspensionTests(TestCase):
    def test_a_suspended_business_owes_here_what_its_history_declares(self) -> None:
        """Kasia, suspended from 20 April to 14 July: the same months without a DRA, the same reduced
        bases and bands, worked out apart."""
        business = elsewhere.persona(KASIA).build(DAY)
        first, last = datetime.date(2026, 4, 20), datetime.date(2026, 7, 14)
        business = dataclasses.replace(
            business, taxpayer=dataclasses.replace(business.taxpayer, suspended=((first, last),))
        )
        records = elsewhere.work_out(business, rates(business), {})
        seller = seller_of(User.objects.create_user(username="owner"), business)
        seller.suspensions.create(suspended_on=first, resumed_on=last + datetime.timedelta(days=1))

        declared = {each.month.month: each for each in records.dras if each.month.year == 2026}

        assert not {5, 6} & set(declared)
        assert {4, 7, 8} <= set(declared)
        for month, dra in declared.items():
            social = contributions.social(seller, 2026, month)
            assert social is not None
            assert (social.base, social.insurances, social.funds) == (dra.base, dra.insurances, dra.funds)
        assert contributions.regime_on(seller, datetime.date(2026, 5, 1)) is contributions.Regime.SUSPENDED


class DocumentTests(TestCase):
    """Each persona's documents, as of the day it would bring them over, pass the readers of the
    wizard's steps: the register its upload, the DRAs Check DRAs' import, the tax account Check
    e-Urząd Skarbowy's."""

    def setUp(self) -> None:
        super().setUp()

        self.user = User.objects.create_user(username="owner")

    def _read_on(self, key: str) -> datetime.date:
        return READ_ON.get(key, DAY)

    def test_the_register_uploads_its_fx_differences_with_their_sign(self) -> None:
        """Every row of the earlier months comes in, the FX differences as such, and each month's
        przychód is the file's; the rows of the year before and after the first month are left out."""
        for key in (AGNIESZKA, TOMASZ):
            with self.subTest(persona=key), today_is(DAY):
                records = history(key).as_of(DAY)
                seller = seller_of(self.user, records.business)
                xml = records.register_file()
                assert xml is not None
                jpk.validate(xml)
                rows = [row for row in records.register_rows if row.revenue_on < records.business.first_month]
                earlier = [row for row in rows if row.revenue_on.year == DAY.year]

                uploaded = entries.upload(seller, xml)

                assert uploaded.added == len(earlier)
                assert uploaded.left_out == len(records.register_rows) - len(earlier)
                saved = RegisterEntry.objects.filter(seller=seller)
                differences = sorted(each.amount for each in saved if each.kind == RegisterEntry.Kind.DIFFERENCE)
                assert differences == sorted(
                    row.amount for row in earlier if row.kind == elsewhere.ewidencja.EntryKind.DIFFERENCE
                )
                assert sum(each.amount for each in saved) == sum(row.amount for row in earlier)
                seller.delete()

    def test_toms_register_puts_decembers_invoice_in_this_year_by_its_entry_date(self) -> None:
        """Left out on upload, being revenue of the year before."""
        records = history(TOMASZ).as_of(DAY)

        assert records.register_rows[0].document == "1/12/2025"
        assert records.register_rows[0].revenue_on == datetime.date(2025, 12, 31)

    def test_the_dras_import_as_one_kedu_file_latest_first(self) -> None:
        for each in elsewhere.PERSONAS:
            day = self._read_on(each.key)
            with self.subTest(persona=each.key), today_is(day):
                records = history(each.key).as_of(day)
                seller = seller_of(self.user, records.business)
                xml = records.dras_file()
                assert xml is not None
                root = etree.fromstring(xml)
                months = [document.findtext("{*}I/{*}p2/{*}p2") or "" for document in root.iterfind("{*}ZUSDRA")]

                imported = dra_import.import_dras(seller, xml)

                assert months == sorted(months, reverse=True)
                assert len(imported.read) + imported.left_out == len(records.dras)
                if each.key != OLA:
                    assert {filed.month for filed in imported.read} == {document.month for document in records.dras}
                assert {document.get("status_weryfikacji") for document in root.iterfind("{*}ZUSDRA")} == {"P"}
                seller.delete()

    def test_the_tax_account_reads_as_the_sellers(self) -> None:
        """Its NIP, every Ryczałt and Wpłata row, and every payment booked but Tomasz's last."""
        for each in elsewhere.PERSONAS:
            day = self._read_on(each.key)
            with self.subTest(persona=each.key):
                records = history(each.key).as_of(day)
                content = records.payments_file()
                if each.key == PAWEL:
                    assert content is None
                    continue
                assert content is not None

                statement = ppe_import.read(content)

                ppe_import.check_payer(statement, records.taxpayer.nip)
                assert len(statement.transactions) == len(records.taxes)
                pending = [
                    row for row in statement.transactions if row.kind == ppe_import.Kind.PAYMENT and not row.booked
                ]
                assert [row.status for row in pending] == (["Oczekująca"] if each.key == TOMASZ else [])

    def test_the_tax_account_is_laid_out_as_the_tax_office_exports_it(self) -> None:
        """Inline strings, no references, the title rows, the headings with Kwota (PLN), a Ryczałt
        row negative in whole złoty before its Wpłata, and the footer."""
        records = history(AGNIESZKA).as_of(DAY)
        content = records.payments_file()
        assert content is not None
        november = records.taxes[0]

        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            sheet = etree.fromstring(archive.read("xl/worksheets/sheet1.xml"))
            assert "xl/sharedStrings.xml" not in archive.namelist()
        rows = [
            [cell.findtext("{*}is/{*}t") or cell.findtext("{*}v") or "" for cell in row.iterfind("{*}c")]
            for row in sheet.iterfind("{*}sheetData/{*}row")
        ]

        assert sheet.find(".//{*}row[@r]") is None
        assert sheet.find(".//{*}c[@r]") is None
        assert rows[:8] == [
            ["e-Urząd Skarbowy"],
            [],
            ["Szczegóły transakcji\u00a0PPE"],
            ["AGNIESZKA WIŚNIANECKA"],
            ["PESEL: 91041751242"],
            ["NIP: 9473162596"],
            [],
            list(ppe.EXPORT_HEADINGS),
        ]
        assert november.amount < 0
        assert november.amount == november.amount.to_integral_value()
        assert rows[8] == [
            "Ryczałt",
            "11.2026",
            f"{november.amount}",
            "Rozliczona",
            "46377",
            "Termin płatności",
            "",
        ]
        assert rows[9] == ["Wpłata", "11.2026", f"{-november.amount}", "Rozliczona", "46358", "Data wpłaty", ""]
        assert rows[-3][0].startswith("Wygenerowano: ")
        assert rows[-1][0].startswith("Raport ma charakter informacyjny")


class ClockTests(FakesOnTestCase):
    """What is dated after the business clock's today is not there yet, on the card or in the
    documents, and appears once /fake/ moves the clock past it."""

    def test_olas_december_payment_appears_once_the_clock_reaches_28_december(self) -> None:
        user = self._seeded(OLA)
        self.client.force_login(user)

        with today_is(DAY):
            before = self.client.get(reverse("fakes")).content.decode()
            advanced = self.client.post(reverse("fake_clock_advance"), {"day": "2026-12-28"})
            after = self.client.get(reverse("fakes")).content.decode()

        assert advanced.status_code == 302
        assert "Składki ZUS 11/2026" not in before
        assert "Składki ZUS 12/2026" not in before
        assert "Składki ZUS 11/2026" in after
        assert "28 Dec 2026" in after
        assert "Składki ZUS 12/2026" in after

    def test_the_dras_filed_after_today_are_not_in_the_file_yet(self) -> None:
        user = self._seeded(TOMASZ)
        self.client.force_login(user)

        with today_is(DAY):
            months = self._months(self.client.get(reverse("fake_elsewhere_dras")).content)
            self.client.post(reverse("fake_clock_advance"), {"day": "2026-12-07"})
            later = self._months(self.client.get(reverse("fake_elsewhere_dras")).content)

        assert months[0] == "2026-10"
        assert later[0] == "2026-11"

    def test_toms_last_payment_is_pending_for_three_working_days_then_settled(self) -> None:
        """Paid on Thursday 3 December, Oczekująca until Tuesday 8 December, so Check e-Urząd
        Skarbowy refuses the file until then."""
        user = self._seeded(TOMASZ)
        self.client.force_login(user)

        with today_is(DAY):
            pending = self._november_payment()
            self.client.post(reverse("fake_clock_advance"), {"day": "2026-12-07"})
            still = self._november_payment()
            self.client.post(reverse("fake_clock_advance"), {"day": "2026-12-08"})
            settled = self._november_payment()

        assert (pending.status, still.status, settled.status) == ("Oczekująca", "Oczekująca", "Rozliczona")
        assert not pending.booked
        assert settled.booked

    def _november_payment(self) -> ppe_import.Transaction:
        statement = ppe_import.read(self.client.get(reverse("fake_elsewhere_payments")).content)

        return next(
            row
            for row in statement.transactions
            if row.kind == ppe_import.Kind.PAYMENT and row.month == datetime.date(2026, 11, 1)
        )

    @staticmethod
    def _months(xml: bytes) -> list[str]:
        return [document.findtext("{*}I/{*}p2/{*}p2") or "" for document in etree.fromstring(xml).iterfind("{*}ZUSDRA")]


class CardTests(FakesOnTestCase):
    """Your business elsewhere on /fake/: only for an account with a history, and only its own."""

    def test_the_card_shows_the_accounts_records_and_its_downloads(self) -> None:
        user = self._seeded(AGNIESZKA)
        self.client.force_login(user)

        with today_is(DAY):
            response = self.client.get(reverse("fakes"))

        self.assertContains(response, "<h2>Your business elsewhere</h2>", html=False)
        self.assertContains(response, "Agnieszka Wiśnianecka")
        self.assertContains(response, "9473162596")
        self.assertContains(response, "WISNIANECKA SOFTWARE")
        self.assertContains(response, "PL10 1090 1014 0000 0712 1982 4753")
        self.assertContains(response, "Przychód in your PIT return for 2025")
        self.assertContains(response, "DE284719356, Torstraße 140, 10119 Berlin")
        self.assertContains(response, "172\u2009480.00")
        self.assertContains(response, "FV/2026/11/1")
        self.assertContains(response, "Not in KSeF")
        self.assertContains(response, "Bank statement")
        self.assertContains(response, reverse("fake_elsewhere_register"))
        self.assertContains(response, reverse("fake_elsewhere_dras"))
        self.assertContains(response, reverse("fake_elsewhere_payments"))

    def test_the_downloads_are_named_as_the_services_name_them(self) -> None:
        user = self._seeded(AGNIESZKA)
        self.client.force_login(user)

        with today_is(DAY):
            register = self.client.get(reverse("fake_elsewhere_register"))
            dras = self.client.get(reverse("fake_elsewhere_dras"))
            payments = self.client.get(reverse("fake_elsewhere_payments"))

        assert register["Content-Disposition"] == 'attachment; filename="JPK_EWP_2026_9473162596.xml"'
        assert dras["Content-Disposition"] == 'attachment; filename="KEDU_9473162596_20261204.xml"'
        assert payments["Content-Disposition"] == 'attachment; filename="Szczegoly_transakcji_PPE_04-12-2026.xlsx"'
        assert payments["Content-Type"] == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

    def test_an_account_without_a_history_has_no_card_and_no_downloads(self) -> None:
        self._seeded(AGNIESZKA)
        self.client.force_login(User.objects.create_user(username="other"))

        with today_is(DAY):
            page = self.client.get(reverse("fakes")).content.decode()
            downloads = [
                self.client.get(reverse(name)).status_code
                for name in ("fake_elsewhere_register", "fake_elsewhere_dras", "fake_elsewhere_payments")
            ]

        assert "Your business elsewhere" not in page
        assert "9473162596" not in page
        assert downloads == [404, 404, 404]

    def test_each_account_sees_only_its_own(self) -> None:
        self._seeded(AGNIESZKA)
        self.client.force_login(self._seeded(TOMASZ))

        with today_is(DAY):
            page = self.client.get(reverse("fakes")).content.decode()
            register = self.client.get(reverse("fake_elsewhere_register")).content.decode()

        assert "8372159646" in page
        assert "9473162596" not in page
        assert "9473162596" not in register

    def test_a_document_with_nothing_in_it_yet_is_not_offered(self) -> None:
        """Paweł invoiced nothing, so he has no register and no ryczałt."""
        self.client.force_login(self._seeded(PAWEL))

        with today_is(DAY):
            page = self.client.get(reverse("fakes")).content.decode()
            payments = self.client.get(reverse("fake_elsewhere_payments"))

        assert reverse("fake_elsewhere_dras") in page
        assert reverse("fake_elsewhere_payments") not in page
        assert payments.status_code == 404

    def test_without_the_fakes_there_is_nothing(self) -> None:
        self.client.force_login(self._seeded(AGNIESZKA))

        with override_settings(FAKE_SUBMISSIONS=False):
            statuses = [
                self.client.get(reverse(name)).status_code
                for name in ("fakes", "fake_elsewhere_register", "fake_elsewhere_dras", "fake_elsewhere_payments")
            ]

        assert statuses == [404, 404, 404, 404]

    def test_deleting_the_account_deletes_its_history(self) -> None:
        user = self._seeded(AGNIESZKA)
        deleted = User(pk=user.pk, username=user.username, date_joined=user.date_joined)

        accounts.delete_account(user)

        assert self.histories.kept(deleted) is None
        assert Ksef(self.path).invoices(deleted.pk) == []

    def test_an_account_made_afresh_under_the_same_id_sees_no_history(self) -> None:
        """The fakes' database outlives the application's, which may give the id to another account."""
        user = self._seeded(AGNIESZKA)
        made = user.date_joined + datetime.timedelta(days=1)
        User.objects.filter(pk=user.pk).update(username="someone", date_joined=made)
        user.refresh_from_db()
        self.client.force_login(user)

        with today_is(DAY):
            page = self.client.get(reverse("fakes")).content.decode()
            register = self.client.get(reverse("fake_elsewhere_register"))

        assert "Your business elsewhere" not in page
        assert register.status_code == 404


class CeidgTests(FakesOnTestCase):
    """Find my business answers a seeded persona's NIP with its register entry."""

    def test_a_seeded_personas_nip_is_its_own_business(self) -> None:
        self._seeded(TOMASZ)

        business = ceidg.lookup("8372159646")

        assert business is not None
        assert (business.name, business.first_name, business.last_name) == (
            "Jesionczyk Data Consulting",
            "Tomasz",
            "Jesionczyk",
        )
        assert business.regon == "964057189"
        assert business.address == "ul. Głogowska 108/12\n60-243 Poznań"
        assert business.started_on == datetime.date(2023, 2, 1)
        assert business.status == ceidg.Status.ACTIVE
        assert (business.pkd, business.pkd_version) == (("6210B",), "2025")

    def test_any_other_nip_and_an_unseeded_persona_keep_the_made_up_entry(self) -> None:
        self._seeded(TOMASZ)

        for nip in ("5206611611", "9473162596"):
            with self.subTest(nip=nip):
                business = ceidg.lookup(nip)

                assert business is not None
                assert business.regon == fake_ceidg.regon(nip)

    def test_the_next_answer_chosen_applies_to_a_persona_too(self) -> None:
        self._seeded(TOMASZ)
        fake_ceidg.Ceidg(self.path).answer_next(fake_ceidg.Outcome.SUSPENDED)

        business = ceidg.lookup("8372159646")

        assert business is not None
        assert business.status == ceidg.Status.SUSPENDED
        assert business.regon == "964057189"


def _publish_rates(publisher: Publisher, *, until: datetime.date = DAY, moving: bool = True) -> None:
    """NBP's EUR rate on every weekday from the year before the seed to `until`, moving from day to
    day or the same on every day."""
    day = datetime.date(DAY.year - 1, 1, 1)
    while day <= until:
        if day.weekday() < 5:
            publisher.add_rate("EUR", day, f"{rate(day) if moving else D('4.25'):.4f}")
            publisher.add_rate("CHF", day, "4.5000")
        day += datetime.timedelta(days=1)


@override_settings(DEBUG=True, LOCAL=True)
class SeedTests(FakesOnTestCase):
    """`seed_dev` makes the five joining accounts and, with the fakes on, their histories."""

    def setUp(self) -> None:
        super().setUp()

        self.enterContext(today_is(DAY))
        self.enterContext(mock.patch.object(seed_dev, "RATE_PAUSE_SECONDS", 0))

    def _seed(self, *, moving: bool = True, until: datetime.date = DAY) -> str:
        """Seed with NBP's rates published to `until`, moving or not."""
        _publish_rates(self.publisher, until=until, moving=moving)
        out = StringIO()
        call_command("seed_dev", stdout=out, no_color=True)

        return out.getvalue()

    def test_each_persona_gets_an_account_with_no_seller_and_its_history(self) -> None:
        output = self._seed()

        for each in elsewhere.PERSONAS:
            with self.subTest(persona=each.key):
                user = User.objects.get(username=each.username)
                assert user.check_password(seed_dev.PASSWORD)
                assert EmailAddress.objects.get(user=user, email=each.email).verified
                assert not Seller.objects.filter(user=user).exists()
                built = self.histories.history(user)
                assert built is not None
                assert built.business.persona == each.key
                assert built.business.seeded_on == DAY
                assert f"  {each.email}: {each.purpose}." in output

    def test_the_invoices_their_tools_sent_are_in_the_fake_ksef_under_their_accounts(self) -> None:
        self._seed()
        ksef = Ksef(self.path)

        for key in (AGNIESZKA, TOMASZ):
            with self.subTest(persona=key):
                user = User.objects.get(username=elsewhere.persona(key).username)
                built = self.histories.history(user)
                assert built is not None
                held = {each.number for each in ksef.invoices(user.pk)}
                sent = {sale.number for sale in built.business.sales if built.business.in_ksef(sale)}
                assert held == sent
                assert set(built.ksef_numbers) == sent

    def test_seeding_again_keeps_the_histories_and_sends_nothing_more(self) -> None:
        self._seed()
        ksef = Ksef(self.path)
        sent = len(ksef.invoices())
        histories = {
            each.key: self.histories.history(User.objects.get(username=each.username)) for each in elsewhere.PERSONAS
        }

        with today_is(DAY + datetime.timedelta(days=3)):
            self._seed()

        assert len(ksef.invoices()) == sent
        for each in elsewhere.PERSONAS:
            built = self.histories.history(User.objects.get(username=each.username))
            assert built == histories[each.key]

    def test_without_the_fakes_the_accounts_have_no_history_and_the_seed_says_so(self) -> None:
        with override_settings(FAKE_SUBMISSIONS=False):
            output = self._seed()

        assert "No histories for the joining accounts: the fakes are off" in output
        assert User.objects.filter(username__in=[each.username for each in elsewhere.PERSONAS]).count() == 5
        assert not self.path.exists()

    def test_a_seed_day_outside_june_to_december_starts_no_history(self) -> None:
        with today_is(datetime.date(2027, 3, 10)):
            output = self._seed()

        assert "No new histories for the joining accounts: they are made for a day from June to December" in output
        for each in elsewhere.PERSONAS:
            assert self.histories.history(User.objects.get(username=each.username)) is None

    def test_a_seed_cut_short_is_taken_up_from_its_own_day_in_a_later_month(self) -> None:
        """Agnieszka's correction refused by a failing send once the invoices before it were
        accepted: seeded again in January, the history is still the one of 4 December, and KSeF
        holds that history's invoices, its correction once."""
        issued_elsewhere = elsewhere.fa3.issued_elsewhere

        def cut_short(ksef: Ksef, owner: int, xml: bytes, *, nip: str) -> str:
            if b"<RodzajFaktury>KOR</RodzajFaktury>" in xml:
                message = "cut short"
                raise RuntimeError(message)
            return issued_elsewhere(ksef, owner, xml, nip=nip)

        with (
            mock.patch.object(elsewhere.fa3, "issued_elsewhere", side_effect=cut_short),
            pytest.raises(RuntimeError, match="cut short"),
        ):
            self._seed()
        user = User.objects.get(username="agnieszka")
        self.client.force_login(user)
        unfinished = self.client.get(reverse("fakes")).content.decode()
        with today_is(datetime.date(2027, 1, 8)):
            self._seed(until=datetime.date(2027, 1, 8))

        assert "Your business elsewhere" not in unfinished
        # Logged in again: seeding sets the password again, which ends the session.
        user.refresh_from_db()
        self.client.force_login(user)
        assert "Your business elsewhere" in self.client.get(reverse("fakes")).content.decode()
        built = self.histories.history(user)
        assert built is not None
        assert built.business.seeded_on == DAY
        held = [each.number for each in Ksef(self.path).invoices(user.pk)]
        assert sorted(held) == sorted(sale.number for sale in built.business.sales if built.business.in_ksef(sale))
        assert held.count("FV/2026/10/K1") == 1

    def test_a_database_seeded_afresh_drops_what_the_fakes_held_under_a_joining_accounts_id(self) -> None:
        """Seeded again once the application's database is emptied, with the fakes off: the ids come
        round again, and none of the earlier accounts' history or invoices is the new ones'."""
        self._seed()
        before = User.objects.get(username="agnieszka").pk
        assert Ksef(self.path).invoices(before)
        call_command("flush", interactive=False, verbosity=0)

        with override_settings(FAKE_SUBMISSIONS=False):
            self._seed()

        user = User.objects.get(username="agnieszka")
        assert user.pk == before
        assert Ksef(self.path).invoices(user.pk) == []
        assert self.histories.history(user) is None

    def test_a_history_without_fx_differences_is_warned_of(self) -> None:
        """NBP's rate the same on every day, as the fake NBP's is past the real today."""
        output = " ".join(self._seed(moving=False).split())

        assert "agnieszka@example.com's history has no FX differences" in output
        assert "tomasz@example.com's history has no FX differences" in output

    def test_with_rates_moving_tomasz_has_an_fx_difference_in_his_first_month(self) -> None:
        output = self._seed()
        built = self.histories.history(User.objects.get(username="tomasz"))

        assert built is not None
        assert any(
            row.kind == elsewhere.ewidencja.EntryKind.DIFFERENCE and row.entered_on >= built.business.first_month
            for row in built.rows
        )
        assert "FX difference" not in output
