"""Importing the DRAs of the months before the first month from a KEDU file.

ePłatnik's Dokumenty w ZUS exports ZUS's copies of the payer's DRAs to a KEDU file, in 5.5 or a
later version. Each month handled elsewhere takes the składka zdrowotna its latest DRA declared,
which the annual settlement takes off (art. 81 ust. 2j).

The taxpayer has been in business since January of the year before the year under test, and joins
in July of the year under test.
"""

from __future__ import annotations

import datetime
import decimal
import functools
from unittest import mock

from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse

from wad import contributions, dra_import, obligations, schema, tax_payments, turns
from wad.calendar_utils import today_in_poland
from wad.fakes import eplatnik
from wad.fakes.eplatnik import NAMESPACES, kedu, settlement
from wad.models import ContributionDeclaration, ContributionPayment, Seller, SocialContributionYear
from wad.tests.pages import refused, said
from wad.tests.taxpayer import YEAR
from wad.tests.test_earlier_payments import DECLARED, WHOLE, EarlierTestCase, YearBeforeTestCase
from wad.tests.test_obligations import FUNDS, INSURANCES

D = decimal.Decimal

NIP = "5206611611"

# The taxpayer's DRAs, each declaring DECLARED unless told otherwise.
dra = functools.partial(
    eplatnik.dra, year=YEAR, nip=NIP, pesel="85031401237", short_name="SARNIECKI SOFTWARE", health=str(DECLARED)
)


class FileTests(EarlierTestCase):
    """What a file has to be for anything in it to be read."""

    def test_every_version_read_is_one_its_schema_takes(self) -> None:
        for version, namespace in NAMESPACES.items():
            with self.subTest(version=version):
                name, _ = dra_import.SCHEMAS[namespace]

                schema.validate(kedu(dra(3), version=version), name=name, what=f"KEDU {version}")

    def test_a_file_that_is_not_xml_is_refused(self) -> None:
        with self.assertRaisesMessage(dra_import.ImportRefusedError, dra_import.CHOOSE):
            dra_import.import_dras(self.seller, b"not xml")

    def test_another_document_is_refused(self) -> None:
        with self.assertRaisesMessage(dra_import.ImportRefusedError, dra_import.CHOOSE):
            dra_import.import_dras(self.seller, b'<JPK xmlns="http://jpk.mf.gov.pl/wzor/2022/02/17/02171/"/>')

    def test_a_kedu_before_5_5_is_refused(self) -> None:
        older = kedu(dra(3)).replace(NAMESPACES["5.7"].encode(), b"http://www.zus.pl/2018/KEDU_5")

        with self.assertRaisesMessage(dra_import.ImportRefusedError, dra_import.OLDER):
            dra_import.import_dras(self.seller, older)

    def test_a_file_its_schema_refuses_is_refused(self) -> None:
        broken = kedu(dra(3, health="500"))

        with self.assertRaisesMessage(dra_import.ImportRefusedError, "The file is not a valid KEDU 5.7 file."):
            dra_import.import_dras(self.seller, broken)

    def test_a_document_type_is_refused(self) -> None:
        declared = kedu(dra(3)).replace(b"<KEDU ", b'<!DOCTYPE KEDU [<!ENTITY x "1">]><KEDU ', 1)

        with self.assertRaisesMessage(dra_import.ImportRefusedError, dra_import.CHOOSE):
            dra_import.import_dras(self.seller, declared)

    def test_a_file_with_no_dra_is_refused(self) -> None:
        """Only a DRA cz. II, the annual one of Mały ZUS Plus, from ZUS's test data for EWD 2.27."""
        annual = (
            '<ZUSDRA2 id_dokumentu="1"><I><p1>01</p1><p2>2023</p2></I>'
            f"<II><p1>{NIP}</p1></II>"
            "<III><p1>3000.00</p1><p2>500.00</p2><p3>1500.00</p3></III>"
            "<IV><p1>1000.00</p1><p2>500.00</p2><p3>1000.00</p3><p4>500.00</p4><p5>1000.00</p5><p6>500.00</p6></IV>"
            "<V><p1>2023-04-12</p1></V></ZUSDRA2>"
        )

        with self.assertRaisesMessage(dra_import.ImportRefusedError, "The file has no DRA."):
            dra_import.import_dras(self.seller, kedu(annual))

    def test_another_payers_dra_is_refused(self) -> None:
        with self.assertRaisesMessage(
            dra_import.ImportRefusedError, f"The file is for NIP 1234563218, not yours ({NIP})."
        ):
            dra_import.import_dras(self.seller, kedu(dra(3), dra(4, nip="1234563218")))

        assert not ContributionDeclaration.objects.exists()


class ImportTests(EarlierTestCase):
    def test_each_month_before_the_first_takes_its_dras_figure(self) -> None:
        imported = dra_import.import_dras(self.seller, kedu(*(dra(month) for month in range(1, 7))))

        assert (imported.year, imported.recorded, imported.left_out, imported.no_health) == (YEAR, 6, 0, ())
        assert [each.month for each in imported.read] == [datetime.date(YEAR, month, 1) for month in range(1, 7)]
        elsewhere = {month.month: month.health for month in self._schedule().months if month.handled_elsewhere}
        assert elsewhere == dict.fromkeys(range(1, 7), DECLARED)
        assert self._schedule().health_monthly is not None

    def test_each_version_is_read(self) -> None:
        for version in NAMESPACES:
            with self.subTest(version=version):
                dra_import.import_dras(self.seller, kedu(dra(3, health="512.34"), version=version))

                assert self._month(3).health == D("512.34")
                ContributionDeclaration.objects.all().delete()

    def test_a_dra_in_a_set_is_read(self) -> None:
        """ePłatnik may group documents in a zestaw."""
        grouped = f'<zestaw id_zestawu="1">{dra(3)}</zestaw>'

        dra_import.import_dras(self.seller, kedu(grouped))

        assert self._month(3).health == DECLARED

    def test_a_correction_replaces_the_dra_before_it(self) -> None:
        """Whatever order the file holds them in."""
        imported = dra_import.import_dras(
            self.seller, kedu(dra(3, health="530.00", number="02"), dra(3, health="500.00"))
        )

        assert self._month(3).health == D("530.00")
        assert imported.recorded == 1
        assert imported.left_out == 1

    def test_the_day_zus_received_it_is_kept_or_else_the_day_it_was_filled_in(self) -> None:
        dra_import.import_dras(
            self.seller,
            kedu(dra(3, received_on=f"{YEAR}-04-15", filled_on=f"{YEAR}-04-14"), dra(4, filled_on=f"{YEAR}-05-12")),
        )

        assert self._month(3).dra_filed_on == datetime.date(YEAR, 4, 15)
        assert self._month(4).dra_filed_on == datetime.date(YEAR, 5, 12)

    def test_a_day_before_the_month_was_over_is_not_kept(self) -> None:
        dra_import.import_dras(self.seller, kedu(dra(3, filled_on=f"{YEAR}-03-15")))

        declaration = ContributionDeclaration.objects.get()
        assert (declaration.health, declaration.filed_on) == (DECLARED, None)

    def test_a_figure_typed_in_is_replaced(self) -> None:
        ContributionDeclaration.objects.create(seller=self.seller, month=datetime.date(YEAR, 3, 1), health=D("1.00"))

        dra_import.import_dras(self.seller, kedu(dra(3)))

        assert ContributionDeclaration.objects.get().health == DECLARED

    def test_a_figure_the_skladki_were_divided_by_is_replaced_and_divides_them_again(self) -> None:
        """The payment keeps its total, the bank's fact, and is divided by
        the DRA's figure as ZUS divides it."""
        ContributionDeclaration.objects.create(seller=self.seller, month=datetime.date(YEAR, 3, 1), health=D("498.35"))
        self._pay(3, obligations.Kind.SKLADKI, str(WHOLE), datetime.date(YEAR, 4, 20))
        before = ContributionPayment.objects.get()
        assert before.health != DECLARED

        imported = dra_import.import_dras(self.seller, kedu(dra(3), dra(4)))

        assert (imported.recorded, imported.left_out, imported.no_health) == (2, 0, ())
        assert self._month(3).health == DECLARED
        assert self._month(4).health == DECLARED
        payment = ContributionPayment.objects.get()
        assert (payment.social, payment.funds, payment.health) == (INSURANCES, FUNDS, DECLARED)
        assert payment.total == before.total == WHOLE
        assert payment.paid_on == before.paid_on

    def test_a_part_payment_is_divided_again_in_proportion(self) -> None:
        ContributionDeclaration.objects.create(seller=self.seller, month=datetime.date(YEAR, 3, 1), health=D("498.35"))
        self._pay(3, obligations.Kind.SKLADKI, "1000.00", datetime.date(YEAR, 4, 20))

        dra_import.import_dras(self.seller, kedu(dra(3, health="830.58")))

        owed = contributions.social(self.seller, YEAR, 3)
        assert owed is not None
        payment = ContributionPayment.objects.get()
        assert (payment.social, payment.funds, payment.health) == obligations.split_paid(
            D("1000.00"), owed, D("830.58")
        )
        assert payment.total == D("1000.00")

    def test_the_same_figure_again_leaves_the_skladki_as_they_were_divided(self) -> None:
        """A setting changed since, chorobowe here, would divide them otherwise: the same figure
        is no new DRA, and moves no deduction."""
        ContributionDeclaration.objects.create(seller=self.seller, month=datetime.date(YEAR, 3, 1), health=DECLARED)
        self._pay(3, obligations.Kind.SKLADKI, str(WHOLE), datetime.date(YEAR, 4, 20))
        self.seller.chorobowe = not self.seller.chorobowe
        self.seller.save()

        dra_import.import_dras(self.seller, kedu(dra(3)))

        payment = ContributionPayment.objects.get()
        assert (payment.social, payment.funds, payment.health) == (INSURANCES, FUNDS, DECLARED)

    def test_a_new_figure_the_skladki_cannot_be_divided_again_by_is_not_kept(self) -> None:
        """With the reliefs not chosen, March's social contributions can't be worked out: its
        składki stay split by the figure kept, and so does the figure."""
        ContributionDeclaration.objects.create(seller=self.seller, month=datetime.date(YEAR, 3, 1), health=D("498.35"))
        self._pay(3, obligations.Kind.SKLADKI, str(WHOLE), datetime.date(YEAR, 4, 20))
        before = ContributionPayment.objects.get()
        self.seller.reliefs_chosen = False
        self.seller.save()

        imported = dra_import.import_dras(self.seller, kedu(dra(3), dra(4)))

        assert (imported.recorded, imported.unsplit) == (1, (datetime.date(YEAR, 3, 1),))
        assert ContributionDeclaration.objects.get(month=datetime.date(YEAR, 3, 1)).health == D("498.35")
        payment = ContributionPayment.objects.get()
        assert (payment.social, payment.funds, payment.health) == (before.social, before.funds, before.health)

    def test_the_same_figure_beside_recorded_skladki_is_no_change(self) -> None:
        ContributionDeclaration.objects.create(seller=self.seller, month=datetime.date(YEAR, 3, 1), health=DECLARED)
        self._pay(3, obligations.Kind.SKLADKI, str(WHOLE), datetime.date(YEAR, 4, 20))

        imported = dra_import.import_dras(self.seller, kedu(dra(3)))

        assert imported.recorded == 1
        assert self._month(3).health == DECLARED
        payment = ContributionPayment.objects.get()
        assert (payment.social, payment.funds, payment.health) == (INSURANCES, FUNDS, DECLARED)

    def test_a_dra_declaring_no_ryczalt_or_no_figure_is_named(self) -> None:
        no_figure = dra(4).replace(f"<p17>{DECLARED}</p17>", "")

        imported = dra_import.import_dras(self.seller, kedu(dra(3, ryczalt=False), no_figure, dra(5)))

        assert imported.no_health == (datetime.date(YEAR, 3, 1), datetime.date(YEAR, 4, 1))
        assert self._month(3).health is None
        assert self._month(4).health is None
        assert self._month(5).health == DECLARED

    def test_a_dra_inside_a_signature_is_not_read(self) -> None:
        """A signature's Object takes any element, unchecked by the schema."""
        signature = (
            '<ds:Signature xmlns:ds="http://www.w3.org/2000/09/xmldsig#"><ds:SignedInfo>'
            '<ds:CanonicalizationMethod Algorithm="http://www.w3.org/2001/10/xml-exc-c14n#"/>'
            '<ds:SignatureMethod Algorithm="http://www.w3.org/2001/04/xmldsig-more#rsa-sha256"/>'
            '<ds:Reference URI=""><ds:DigestMethod Algorithm="http://www.w3.org/2001/04/xmlenc#sha256"/>'
            "<ds:DigestValue>AA==</ds:DigestValue></ds:Reference></ds:SignedInfo>"
            f"<ds:SignatureValue>AA==</ds:SignatureValue><ds:Object>{dra(3, health='999.00', number='09')}</ds:Object>"
            "</ds:Signature>"
        )
        signed = kedu(dra(3)).replace(b"</KEDU>", f"{signature}</KEDU>".encode())

        dra_import.import_dras(self.seller, signed)

        assert self._month(3).health == DECLARED

    def test_a_month_of_a_five_digit_year_is_refused(self) -> None:
        """The schema takes it; no DRA has one."""
        distant = kedu(dra(3)).replace(f"<p2>{YEAR}-03</p2>".encode(), b"<p2>10000-03</p2>")

        with self.assertRaisesMessage(dra_import.ImportRefusedError, dra_import.CHOOSE):
            dra_import.import_dras(self.seller, distant)

    def test_a_filing_date_already_kept_stays(self) -> None:
        filed = datetime.date(YEAR, 4, 9)
        ContributionDeclaration.objects.create(seller=self.seller, month=datetime.date(YEAR, 3, 1), filed_on=filed)

        dra_import.import_dras(self.seller, kedu(dra(3, received_on=f"{YEAR}-04-15")))

        assert ContributionDeclaration.objects.get().filed_on == filed

    def test_a_day_zus_received_it_that_cannot_be_read_is_not_replaced_by_another(self) -> None:
        dra_import.import_dras(self.seller, kedu(dra(3, received_on="10000-04-15", filled_on=f"{YEAR}-04-14")))

        assert ContributionDeclaration.objects.get().filed_on is None

    def test_a_day_that_has_not_arrived_is_not_kept(self) -> None:
        tomorrow = today_in_poland() + datetime.timedelta(days=1)

        dra_import.import_dras(self.seller, kedu(dra(3, received_on=tomorrow.isoformat())))

        assert ContributionDeclaration.objects.get().filed_on is None

    def test_a_month_whose_skladki_are_recorded_takes_its_filing_date_too(self) -> None:
        ContributionDeclaration.objects.create(seller=self.seller, month=datetime.date(YEAR, 3, 1), health=D("498.35"))
        self._pay(3, obligations.Kind.SKLADKI, str(WHOLE), datetime.date(YEAR, 4, 20))

        dra_import.import_dras(self.seller, kedu(dra(3, received_on=f"{YEAR}-04-15")))

        declaration = ContributionDeclaration.objects.get()
        assert (declaration.health, declaration.filed_on) == (DECLARED, datetime.date(YEAR, 4, 15))

    def test_the_first_month_is_read_as_it_stands(self) -> None:
        """Moved to March since the page was opened: April is kept here now."""
        Seller.objects.filter(pk=self.seller.pk).update(first_month=datetime.date(YEAR, 3, 1))

        imported = dra_import.import_dras(self.seller, kedu(dra(2), dra(4)))

        assert (imported.recorded, imported.left_out) == (1, 1)
        assert ContributionDeclaration.objects.get().month == datetime.date(YEAR, 2, 1)

    def test_months_not_handled_elsewhere_are_left_out(self) -> None:
        """July on is kept here, and two years before is no year this reads."""
        imported = dra_import.import_dras(self.seller, kedu(dra(3), dra(7), dra(12, year=YEAR - 2)))

        assert (imported.recorded, imported.left_out) == (1, 2)
        assert ContributionDeclaration.objects.get().month == datetime.date(YEAR, 3, 1)

    def test_a_file_with_nothing_for_those_months_is_refused(self) -> None:
        message = "No DRA in the file is for a month before your first month in Work Another Day."

        with self.assertRaisesMessage(dra_import.ImportRefusedError, message):
            dra_import.import_dras(self.seller, kedu(dra(7), dra(8)))


class RevenueTests(EarlierTestCase):
    """The przychód a DRA states since 1 January (blok XI, p13), kept with its figure."""

    def _kept(self, number: int = 3) -> D | None:
        return ContributionDeclaration.objects.get(month=datetime.date(YEAR, number, 1)).revenue

    def test_it_is_kept_from_every_version(self) -> None:
        for version in NAMESPACES:
            with self.subTest(version=version):
                dra_import.import_dras(self.seller, kedu(dra(3, revenue="66423.42"), version=version))

                assert self._kept() == D("66423.42")
                ContributionDeclaration.objects.all().delete()

    def test_the_latest_correction_stands(self) -> None:
        dra_import.import_dras(self.seller, kedu(dra(3, revenue="90000.00")))
        dra_import.import_dras(
            self.seller, kedu(dra(3, revenue="60000.00", number="02"), dra(3, revenue="90000.00", number="01"))
        )

        assert self._kept() == D("60000.00")

    def test_a_band_set_by_the_year_before_states_none(self) -> None:
        """p14 ticked: p15 is the year before's przychód, and p13 is left empty, or states a sum the
        band does not follow."""
        dra_import.import_dras(self.seller, kedu(dra(3, year_before="250000.00")))
        assert self._kept() is None

        dra_import.import_dras(self.seller, kedu(dra(3, revenue="0.00", year_before="250000.00")))
        assert self._kept() is None

    def test_another_form_of_taxation_states_none(self) -> None:
        dra_import.import_dras(self.seller, kedu(dra(3, revenue="90000.00")))
        dra_import.import_dras(self.seller, kedu(dra(3, ryczalt=False, number="02")))

        assert self._kept() is None

    def test_it_is_kept_from_a_dra_leaving_out_its_health_contribution(self) -> None:
        """Blok XI's p17 is optional. The month's figure stays unknown, and paying the month and
        marking it unpaid again keeps the przychód."""
        dra_import.import_dras(self.seller, kedu(dra(3, revenue="90000.00", health="")))

        declaration = ContributionDeclaration.objects.get()
        assert (declaration.health, declaration.filed_on, declaration.revenue) == (None, None, D("90000.00"))

        ContributionDeclaration.objects.update(health=DECLARED, worked_out=True)
        obligations.take_off_worked_out(self.seller, declaration.month)
        declaration.refresh_from_db()
        assert (declaration.health, declaration.revenue) == (None, D("90000.00"))

    def test_kept_alone_it_does_not_hold_the_start_date(self) -> None:
        """The month's page has nothing to clear then. A składka zdrowotna declared does hold it."""
        april = datetime.date(YEAR, 4, 1)
        dra_import.import_dras(self.seller, kedu(dra(3, revenue="90000.00", health="")))
        assert tax_payments.stranding(self.seller, started=april) == ""

        dra_import.import_dras(self.seller, kedu(dra(3, revenue="90000.00")))
        assert tax_payments.stranding(self.seller, started=april) != ""

    def test_a_correction_stating_none_leaves_no_empty_dra(self) -> None:
        dra_import.import_dras(self.seller, kedu(dra(3, revenue="90000.00", health="")))
        dra_import.import_dras(self.seller, kedu(dra(3, health="", number="02")))

        assert not ContributionDeclaration.objects.exists()

    def test_another_figure_entered_by_hand_drops_it(self) -> None:
        """It is another DRA's. The same figure again keeps it."""
        dra_import.import_dras(self.seller, kedu(dra(3, revenue="90000.00")))
        self._declare(3)
        assert self._kept() == D("90000.00")

        self._declare(3, "498.35")
        assert self._kept() is None


class TotalAndSettlementTests(EarlierTestCase):
    """The total to transfer (blok IX, p2) and April's settlement of the year before (blok XII),
    read for Check DRAs to compare."""

    def test_the_total_is_read(self) -> None:
        imported = dra_import.import_dras(self.seller, kedu(dra(3, total="2288.29"), dra(5)))

        assert [(each.total, each.own_total) for each in imported.read] == [
            (D("2288.29"), D("2288.29")),
            (None, None),
        ]

    def test_aprils_settlement_is_read_in_each_version(self) -> None:
        """5.7 moved blok XII's ryczałt fields and totals two places on."""
        for version in NAMESPACES:
            with self.subTest(version=version):
                april = dra(4, total="3522.85", settles=settlement("1234.56", year=YEAR - 1, version=version))

                imported = dra_import.import_dras(self.seller, kedu(april, version=version))

                (read,) = imported.read
                assert read.settlement == D("1234.56")
                # ZUS adds what the settlement is to pay to April's total.
                assert read.own_total == D("2288.29")

    def test_a_settlement_ending_in_a_refund_is_to_pay_nothing(self) -> None:
        for version in NAMESPACES:
            with self.subTest(version=version):
                april = dra(4, total="2288.29", settles=settlement(refund="321.00", year=YEAR - 1, version=version))

                (read,) = dra_import.import_dras(self.seller, kedu(april, version=version)).read

                assert read.settlement == 0
                assert read.own_total == D("2288.29")

    def test_a_settlement_on_another_months_dra_is_not_read(self) -> None:
        """Only April's DRA carries one; the schema allows blok XII on any."""
        march = dra(3, total="2288.29", settles=settlement("1234.56", year=YEAR - 1))

        (read,) = dra_import.import_dras(self.seller, kedu(march)).read

        assert read.settlement is None
        assert read.own_total == D("2288.29")

    def test_a_settlement_of_another_year_is_not_read(self) -> None:
        april = dra(4, total="2288.29", settles=settlement("1234.56", year=YEAR - 2))

        (read,) = dra_import.import_dras(self.seller, kedu(april)).read

        assert read.settlement is None
        assert read.own_total == D("2288.29")

    def test_a_correction_replaces_the_settlement_too(self) -> None:
        """A korekta replaces the DRA before it whole."""
        first = dra(4, total="3522.85", settles=settlement("1234.56", year=YEAR - 1))
        corrected = dra(4, number="02", total="2788.29")

        (read,) = dra_import.import_dras(self.seller, kedu(first, corrected)).read

        assert (read.number, read.settlement, read.total) == (2, None, D("2788.29"))


class DecemberTests(YearBeforeTestCase):
    """December of the year before: its składki are recorded on that year's Overview, and its DRA
    divides them again."""

    def _owed(self) -> contributions.Social:
        owed = contributions.social(self.seller, YEAR - 1, 12)
        assert owed is not None
        return owed

    def test_its_payment_is_divided_again_by_its_dras_figure(self) -> None:
        whole = self._owed().total + DECLARED
        self._december(str(whole), health="450.00")

        imported = dra_import.import_dras(self.seller, kedu(dra(12, year=YEAR - 1)))

        assert (imported.recorded, imported.left_out) == (1, 0)
        assert [each.month for each in imported.read] == [datetime.date(YEAR - 1, 12, 1)]
        payment = ContributionPayment.objects.get()
        assert (payment.social, payment.funds, payment.health) == (
            self._owed().insurances,
            self._owed().funds,
            DECLARED,
        )
        assert payment.total == whole
        # The year before keeps no DRA figures.
        assert not ContributionDeclaration.objects.exists()

    def test_the_same_figure_again_leaves_it_as_it_was_divided(self) -> None:
        """A setting changed since, a PESEL or chorobowe here, moves no deduction."""
        owed = self._owed()
        self._december(str(owed.total + DECLARED), health=str(DECLARED))
        self.seller.chorobowe = not self.seller.chorobowe
        self.seller.pesel = "60031400028"
        self.seller.save()

        imported = dra_import.import_dras(self.seller, kedu(dra(12, year=YEAR - 1)))

        assert (imported.recorded, imported.december_unrecorded) == (1, None)
        payment = ContributionPayment.objects.get()
        assert (payment.social, payment.funds, payment.health) == (owed.insurances, owed.funds, DECLARED)

    def test_it_is_read_in_each_version(self) -> None:
        self._december("2300.00", health="450.00")

        for version in NAMESPACES:
            with self.subTest(version=version):
                dra_import.import_dras(self.seller, kedu(dra(12, health="512.34", year=YEAR - 1), version=version))

                payment = ContributionPayment.objects.get()
                assert payment.health == obligations.split_paid(D("2300.00"), self._owed(), D("512.34"))[2]
                assert payment.total == D("2300.00")

    def test_december_under_wakacje_skladkowe_stays_all_health(self) -> None:
        """Its Overview records the grant with the payment, so December owed no social contributions."""
        self.client.post(
            self._url("december_record"),
            {"paid_on": datetime.date(YEAR, 1, 20).isoformat(), "amount": "500.00", "holiday": "1"},
        )

        imported = dra_import.import_dras(self.seller, kedu(dra(12, year=YEAR - 1)))

        payment = ContributionPayment.objects.get()
        assert (payment.social, payment.funds, payment.health) == (0, 0, D("500.00"))
        assert (imported.recorded, imported.december_unrecorded) == (1, None)

    def test_a_part_payment_rounding_to_health_alone_is_divided_again(self) -> None:
        """Without wakacje składkowe recorded, December owed its social contributions, however
        little of the payment their share comes to."""
        self._december("0.01", health="2000.00")
        recorded = ContributionPayment.objects.get()
        assert (recorded.social, recorded.funds, recorded.health) == (0, 0, D("0.01"))

        imported = dra_import.import_dras(self.seller, kedu(dra(12, year=YEAR - 1)))

        payment = ContributionPayment.objects.get()
        assert (payment.social, payment.funds, payment.health) == (D("0.01"), 0, 0)
        assert (payment.social, payment.funds, payment.health) == obligations.split_paid(
            D("0.01"), self._owed(), DECLARED
        )
        assert imported.recorded == 1

    def test_december_under_wakacje_skladkowe_with_no_bases_is_all_health(self) -> None:
        """The grant recorded with it says December owed no social contributions, the year's
        bases or not."""
        self.client.post(
            self._url("december_record"),
            {"paid_on": datetime.date(YEAR, 1, 20).isoformat(), "amount": "500.00", "holiday": "1"},
        )
        SocialContributionYear.objects.filter(year=YEAR - 1).delete()

        imported = dra_import.import_dras(self.seller, kedu(dra(12, year=YEAR - 1)))

        payment = ContributionPayment.objects.get()
        assert (payment.social, payment.funds, payment.health) == (0, 0, D("500.00"))
        assert (imported.recorded, imported.december_unrecorded) == (1, None)

    def test_a_december_dra_with_no_ryczalt_figure_is_read_and_records_nothing(self) -> None:
        """It still compares its total with what was paid, so it is not counted as left out."""
        imported = dra_import.import_dras(self.seller, kedu(dra(12, year=YEAR - 1, ryczalt=False)))

        assert (imported.recorded, imported.left_out, imported.no_health) == (0, 0, ())
        assert imported.december_unrecorded == datetime.date(YEAR - 1, 12, 1)
        assert len(imported.read) == 1

    def test_with_no_payment_recorded_nothing_is(self) -> None:
        """Its figure is not kept: the Overview's December form still asks for it."""
        imported = dra_import.import_dras(self.seller, kedu(dra(12, year=YEAR - 1)))

        assert (imported.recorded, imported.left_out) == (0, 0)
        assert imported.december_unrecorded == datetime.date(YEAR - 1, 12, 1)
        assert not ContributionPayment.objects.exists()
        assert not ContributionDeclaration.objects.exists()

    def test_a_business_started_in_the_first_months_year_has_no_december_to_read(self) -> None:
        self.seller.business_started_on = datetime.date(YEAR, 2, 1)
        self.seller.save()

        with self.assertRaisesMessage(
            dra_import.ImportRefusedError,
            "No DRA in the file is for a month before your first month in Work Another Day.",
        ):
            dra_import.import_dras(self.seller, kedu(dra(12, year=YEAR - 1)))


class PageTests(EarlierTestCase):
    def _import(self, xml: bytes):  # noqa: ANN202
        return self.client.post(
            reverse("declarations_import", kwargs={"pk": self.seller.pk}),
            {"file": SimpleUploadedFile("dra.xml", xml, content_type="application/xml")},
        )

    def test_the_overview_offers_the_import(self) -> None:
        response = self.client.get(self._year_url())

        self.assertContains(response, 'data-opens="dras-dialog"')
        self.assertContains(response, reverse("declarations_import", kwargs={"pk": self.seller.pk}))

    def test_a_year_with_no_months_handled_elsewhere_does_not(self) -> None:
        self.seller.first_month = self.seller.business_started_on.replace(day=1)  # ty: ignore[missing-union-attribute]
        self.seller.save()

        self.assertNotContains(self.client.get(self._year_url()), "dras-dialog")

    def test_an_import_says_what_it_did(self) -> None:
        ContributionDeclaration.objects.create(seller=self.seller, month=datetime.date(YEAR, 3, 1), health=D("498.35"))
        self._pay(3, obligations.Kind.SKLADKI, str(WHOLE), datetime.date(YEAR, 4, 20))

        response = self._import(kedu(dra(1), dra(2, ryczalt=False), dra(3), dra(4), dra(4, number="02"), dra(9)))

        self.assertRedirects(response, self._year_url(), fetch_redirect_response=False)
        assert said(response) == [
            (
                "Recorded 3 DRAs. Left out 2 DRAs for other months or replaced by a correction. "
                "February's DRA has no składka zdrowotna for ryczałt. "
                "Check the DRA you filed, then enter its figure on the month's page."
            )
        ]

    def test_an_import_names_one_dra_left_out_and_each_month_with_no_figure(self) -> None:
        response = self._import(kedu(dra(1), dra(2, ryczalt=False), dra(3, ryczalt=False), dra(9)))

        assert said(response) == [
            (
                "Recorded 1 DRA. Left out 1 DRA for other months or replaced by a correction. "
                "The DRAs for February and March have no składka zdrowotna for ryczałt. "
                "Check the DRAs you filed, then enter each figure on its month's page."
            )
        ]

    def test_an_import_names_the_months_whose_skladki_cannot_be_divided_again(self) -> None:
        ContributionDeclaration.objects.create(seller=self.seller, month=datetime.date(YEAR, 3, 1), health=D("498.35"))
        self._pay(3, obligations.Kind.SKLADKI, str(WHOLE), datetime.date(YEAR, 4, 20))
        self.seller.reliefs_chosen = False
        self.seller.save()

        response = self._import(kedu(dra(3)))

        assert said(response) == [
            (
                "Składka zdrowotna not changed for March: their recorded składki can't be split "
                "by the new figure. Mark them as unpaid, then import again."
            )
        ]

    def test_a_december_dra_recording_nothing_says_so(self) -> None:
        """No składki for December of the year before are recorded, so its figure divides nothing."""
        response = self._import(kedu(dra(12, year=YEAR - 1)))

        assert said(response) == [f"Nothing recorded from December {YEAR - 1}'s DRA."]

    def test_a_refused_file_says_why(self) -> None:
        response = self._import(b"not xml")

        assert refused(response, to=self._year_url()) == "Not imported: choose a KEDU file exported from ePłatnik."

    def test_an_import_recording_nothing_says_only_what_it_left(self) -> None:
        response = self._import(kedu(dra(3, ryczalt=False)))

        assert said(response) == [
            (
                "March's DRA has no składka zdrowotna for ryczałt. "
                "Check the DRA you filed, then enter its figure on the month's page."
            )
        ]

    def test_a_file_too_large_is_refused(self) -> None:
        response = self._import(b" " * (2 * 1024 * 1024 + 1))

        assert refused(response, to=self._year_url()) == "Not imported: choose a file under 2 MB."

    def test_more_than_one_file_is_refused(self) -> None:
        xml = kedu(dra(3))
        url = reverse("declarations_import", kwargs={"pk": self.seller.pk})

        response = self.client.post(
            url, {"file": SimpleUploadedFile("a.xml", xml), "other": SimpleUploadedFile("b.xml", xml)}
        )

        assert refused(response, to=self._year_url()) == "Not imported: choose one file."
        assert not ContributionDeclaration.objects.exists()

    def test_it_goes_to_the_year_it_filled(self) -> None:
        """The first month moved to the year after while the file was being read: the import fills
        that year and goes to it, not to the year the request began with."""
        read = turns.read

        def moved(*given: object) -> list[dra_import.Filed]:
            Seller.objects.filter(pk=self.seller.pk).update(first_month=datetime.date(YEAR + 1, 3, 1))
            return read(*given)  # ty: ignore[invalid-argument-type]

        with mock.patch.object(turns, "read", moved):
            response = self._import(kedu(dra(2, year=YEAR + 1)))

        self.assertRedirects(response, self._year_url(YEAR + 1), fetch_redirect_response=False)
        assert ContributionDeclaration.objects.get().month == datetime.date(YEAR + 1, 2, 1)

    def test_no_file_is_refused(self) -> None:
        response = self.client.post(reverse("declarations_import", kwargs={"pk": self.seller.pk}))

        assert refused(response, to=self._year_url()) == "Not imported: choose a file."
