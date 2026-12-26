"""The limit of the VAT exemption (art. 113 of the VAT act), coming back to it, and issuing an exempt invoice."""

from __future__ import annotations

import datetime
import decimal
import re

import pytest
from django.test import SimpleTestCase, override_settings
from django.urls import reverse

from wad import drafting, notifications, vat_exemption
from wad.invoicing import contract_missing, draft_missing, missing_sentence, refresh_drafts, sale_refusal
from wad.ksef import submission
from wad.models import Buyer, Contract, Invoice, RegisterEntry, Seller, VatReturn
from wad.templatetags.money import money
from wad.tests.clock import today_is
from wad.tests.factories import make_buyer, make_contract, store_correction, store_invoice
from wad.tests.taxpayer import YEAR, last_day, month
from wad.tests.test_vat_treatment import PolishSaleTestCase

D = decimal.Decimal
MARCH = 3
NIP = "5261040828"
OVER = f"{vat_exemption.OVER} {vat_exemption.REGISTER}"
LIMIT = vat_exemption.LIMIT if YEAR >= 2026 else vat_exemption.LIMIT_BEFORE_2026


class ProportionTests(SimpleTestCase):
    def test_a_business_started_during_the_year_has_the_part_of_the_limit_left_of_it(self) -> None:
        """Art. 113 ust. 9. The days counted from the start on, that day included."""
        for started, expected in (
            (None, D(240000)),
            (datetime.date(2025, 6, 1), D(240000)),
            (datetime.date(2026, 1, 1), D(240000)),
            (datetime.date(2026, 7, 2), D("120328.76")),
            (datetime.date(2026, 12, 31), D("657.53")),
        ):
            with self.subTest(started=started):
                assert vat_exemption._in_proportion(D(240000), started, 2026) == expected


class ExemptSaleTestCase(PolishSaleTestCase):
    """An exempt seller, in business since before the year, with a client in Poland."""

    def setUp(self) -> None:
        super().setUp()

        self._registered(None)
        self._started(datetime.date(YEAR - 3, 1, 1))
        self._buyer_in("PL", NIP, business=True)

    def _entry(self, amount: object, day: datetime.date, *, country: str = "PL", tax_id: str = NIP) -> None:
        RegisterEntry.objects.create(
            seller=self.seller,
            entered_on=day,
            revenue_date=day,
            document=f"E/{RegisterEntry.objects.count()}",
            buyer_country=country,
            buyer_tax_id=tax_id,
            amount=D(str(amount)),
            rate=D(12),
            issued_elsewhere=True,
        )

    def _refused(self, record: Invoice) -> str:
        return vat_exemption.refusal(Invoice.objects.get(pk=record.pk))


class LimitTests(ExemptSaleTestCase):
    def test_the_limit_itself_can_be_reached_and_not_a_grosz_more(self) -> None:
        self._entry(LIMIT - 10000, month(1))
        record = self._draft()
        assert self._refused(record) == ""

        self._entry("0.01", month(1))
        assert self._refused(record) == OVER

    def test_a_seller_registered_from_a_later_day_is_sent_to_check_it(self) -> None:
        """The sale that crosses the limit is taxed already, so the registration should be dated by it."""
        self._registered(month(MARCH + 1))
        self._entry(LIMIT, month(1))
        check = "Your VAT registration starts after this invoice's period ends. Check its date on the seller's page."
        assert self._refused(self._draft()) == f"{vat_exemption.OVER} {check}"

        self._entry(LIMIT + 1, datetime.date(YEAR - 1, 5, 31))
        assert self._refused(self._draft()) == (
            f"Your sales in Poland in {YEAR - 1} went over the VAT exemption limit. {check}"
        )

    def test_a_correction_after_the_registration_moved_to_before_the_invoice_says_only_to_check_it(self) -> None:
        issued = self._issue(self._draft())
        self._entry(LIMIT, month(1))
        self._registered(month(MARCH))

        assert self._refused(self._corrected(issued, "11", "1000.00")) == (
            f"{vat_exemption.OVER} Check the VAT registration date on the seller's page."
        )

    def test_only_sales_in_poland_of_the_year_count(self) -> None:
        self._entry(LIMIT, month(1), country="DE")
        self._entry(LIMIT, month(1), country="")
        self._entry(LIMIT, datetime.date(YEAR - 1, 12, 31))
        self._entry(LIMIT, datetime.date(YEAR + 1, 1, 1))
        self._buyer_in("US", "12-3456789")
        self._issue(self._draft(("1", str(LIMIT)), number=1))
        self._buyer_in("PL", NIP)

        assert self._refused(self._draft()) == ""

    def test_the_first_year_has_its_part_of_the_limit(self) -> None:
        """From 1 July there are 184 days of the year left, 1 July included."""
        self._started(datetime.date(YEAR, 7, 1))
        days = datetime.date(YEAR, 12, 31).timetuple().tm_yday
        most = (LIMIT * 184 / days).quantize(D("0.01"), rounding=decimal.ROUND_DOWN)

        assert self._refused(self._draft(("1", str(most)), number=7)) == ""
        assert self._refused(self._draft(("1", str(most + D("0.01"))), number=7)) == OVER

    def test_a_year_over_the_limit_takes_the_next_one_too(self) -> None:
        """Sales of 2025 are held to the limit of 2026 there."""
        most = LIMIT
        self._entry(most, datetime.date(YEAR - 1, 5, 31))
        record = self._draft()
        assert self._refused(record) == ""

        self._entry("0.01", datetime.date(YEAR - 1, 5, 31))
        assert self._refused(record).startswith(f"Your sales in Poland in {YEAR - 1} went over")

    def test_a_correction_that_raises_nothing_is_not_held_to_it(self) -> None:
        issued = self._issue(self._draft())
        self._entry(LIMIT, month(1))

        assert self._refused(self._corrected(issued, "9", "1000.00")) == ""
        assert self._refused(self._draft()) == OVER

    def test_a_correction_gives_its_part_of_the_limit_back(self) -> None:
        self._entry(LIMIT - 10000, month(1))
        issued = self._issue(self._draft())
        assert self._refused(self._draft()) == OVER

        self._corrected(issued, "0", "1000.00")
        assert self._refused(self._draft()) == ""

    def test_a_correction_for_a_later_event_counts_in_the_year_it_is_issued(self) -> None:
        """Not in the year of the period it restates."""
        issued = self._issue(self._draft())
        day = datetime.date(YEAR + 1, 1, 15)
        store_correction(issued, "500.00", cause=Invoice.CorrectionCause.LATER_EVENT, issued_on=day)

        assert [vat_exemption.year(self.seller, of).sold for of in (YEAR, YEAR + 1)] == [D(10000), D(500)]

    def test_an_invoice_being_sent_counts_so_two_cant_pass_together(self) -> None:
        """Both were checked while there was room for either."""
        self._entry(LIMIT - 10000, month(1))
        first, second = self._draft(), self._draft()
        assert (self._refused(first), self._refused(second)) == ("", "")
        submission.claim_for_sending(first)

        with pytest.raises(submission.InvoiceStateError, match="over the VAT exemption limit"):
            submission.claim_for_sending(second)

        second.refresh_from_db()
        assert second.state == Invoice.State.DRAFT

    def test_an_amount_not_converted_yet_waits(self) -> None:
        record = self._draft(currency="EUR")
        Invoice.objects.filter(pk=record.pk).update(revenue_pln=None)

        assert self._refused(record) == vat_exemption.NO_RATE


class RegisteredBeforeTests(ExemptSaleTestCase):
    """A seller that has been registered for VAT, and is set back to VAT-exempt."""

    REGISTERED = datetime.date(YEAR - 1, MARCH, 1)

    def _sold(self, day: datetime.date, amount: decimal.Decimal | int = 1000) -> Invoice:
        """An invoice issued for the month `day` begins."""
        return self._issue(store_invoice(self.contract, month=day, currency="PLN", lines=[("Work", D(1), D(amount))]))

    def _saved(self, *registrations: datetime.date | None) -> list[str]:
        """The former registrations stored once the seller's page is saved with each of these in turn."""
        for registered in registrations:
            self._save_seller(registered)
        self.seller.refresh_from_db()

        return self.seller.former_vat_registrations

    def _too_early(self, year: int) -> str:
        return f"You can't be VAT-exempt again before 1 January {year}. {vat_exemption.REGISTER}"

    def test_sales_with_vat_count_too(self) -> None:
        """Art. 113 ust. 1 counts all sales. Those issued elsewhere, in the register, have always counted."""
        for issued_here in (True, False):
            with self.subTest(issued_here=issued_here):
                self._registered(self.REGISTERED)
                if issued_here:
                    sale = self._sold(self.REGISTERED, LIMIT + 1)
                    assert sale.vat_treatment == "23"
                else:
                    Invoice.objects.all().delete()
                    self._entry(LIMIT + 1, self.REGISTERED)
                assert vat_exemption.year(self.seller, YEAR - 1).sold == 0

                self._registered(None)
                assert vat_exemption.year(self.seller, YEAR - 1).sold == LIMIT + 1
                assert self._refused(self._draft()) == (
                    f"Your sales in Poland in {YEAR - 1} went over the VAT exemption limit. {vat_exemption.REGISTER}"
                )

    def test_sales_with_vat_after_an_exempt_one_don_t_end_its_exemption(self) -> None:
        """Its price is raised for a later event, the year after the seller went over the limit."""
        exempt = self._issue(self._draft())
        self._registered(month(MARCH + 1))
        self._sold(month(MARCH + 1), vat_exemption.LIMIT + 1)
        self._sold(datetime.date(YEAR + 1, 1, 1), vat_exemption.LIMIT)
        raised = store_correction(
            exempt, "500.00", cause=Invoice.CorrectionCause.LATER_EVENT, issued_on=datetime.date(YEAR + 1, 2, 1)
        )

        for registered in (month(MARCH + 1), None):
            with self.subTest(registered=registered):
                self._registered(registered)

                assert self._refused(raised) == ""

    def test_a_correction_counts_with_the_sale_it_corrects(self) -> None:
        """A sale with VAT in January, raised in April, against an exempt one in March whose price is raised."""
        self._registered(month(1))
        sale = self._sold(month(1))
        self._registered(None)
        exempt = self._issue(self._draft())
        event = Invoice.CorrectionCause.LATER_EVENT
        store_correction(sale, str(LIMIT - 11000), cause=event, issued_on=month(MARCH + 1))
        raised = store_correction(exempt, "0.01", cause=event, issued_on=month(MARCH + 2))

        assert self._refused(raised) == OVER

    def test_the_exemption_can_t_be_used_again_until_a_full_year_after_the_one_it_ended_in(self) -> None:
        """Art. 113 ust. 11."""
        self._registered(self.REGISTERED)
        self._sold(self.REGISTERED)
        self._sold(month(MARCH - 1))
        self._saved(None)

        assert self._refused(self._draft()) == self._too_early(YEAR + 1)
        for day in (self.REGISTERED - datetime.timedelta(days=28), datetime.date(YEAR + 1, 1, 1)):
            with self.subTest(day=day):
                assert self._refused(self._sold(day)) == ""

    def test_a_registration_put_right_stops_nothing(self) -> None:
        """Its invoice with VAT is corrected to nothing after it is taken off."""
        self._registered(self.REGISTERED)
        sale = self._sold(self.REGISTERED)
        self._saved(None)
        assert self._refused(self._draft()) == self._too_early(YEAR + 1)

        self._corrected(sale, "0", "1000.00")
        assert self._refused(self._draft()) == ""

    def test_a_jpk_v7m_shows_the_registration_was_used(self) -> None:
        """One accepted, and one sent before the registration was taken off and still being checked."""
        self._registered(datetime.date(YEAR - 1, MARCH, 15))
        document = VatReturn.objects.create(
            seller=self.seller, year=YEAR - 1, month=MARCH, to_pay=0, carried_in=0, carried_over=0, state="filed"
        )
        self._saved(None)
        for changed, expected in (
            ({}, self._too_early(YEAR + 1)),
            ({"state": "sending"}, self._too_early(YEAR + 1)),
            ({"state": "rejected"}, ""),
            ({"state": "filed", "month": MARCH - 1}, ""),
        ):
            with self.subTest(**changed):
                VatReturn.objects.filter(pk=document.pk).update(**changed)

                assert self._refused(self._draft()) == expected

    def test_an_earlier_registration_still_stops_an_invoice_after_a_second_one(self) -> None:
        """The second one from March, used and then put right."""
        self._registered(self.REGISTERED)
        self._sold(self.REGISTERED)
        self._saved(None, month(MARCH))
        sale = self._sold(month(MARCH))
        self._saved(None)

        assert self._refused(self._draft()) == self._too_early(YEAR + 2)
        assert self._refused(self._draft(number=MARCH - 1)) == self._too_early(YEAR + 1)

        self._corrected(sale, "0", "1000.00")
        assert self._refused(self._draft()) == self._too_early(YEAR + 1)

    def test_a_mistaken_date_is_not_held_to_what_a_later_registration_did(self) -> None:
        """Entered a year early, then moved to the right day, and later taken off."""
        self._registered(self.REGISTERED)
        self._saved(month(MARCH))
        self._sold(month(MARCH))
        self._saved(None)

        assert self._refused(self._draft(number=MARCH - 1)) == ""
        assert self._refused(self._draft()) == self._too_early(YEAR + 2)

    def test_a_mistaken_date_during_the_right_registration_is_not_held_to_what_it_did(self) -> None:
        """Entered a year late and taken off, then entered right, with a sale after both days."""
        self._registered(self.REGISTERED)
        self._saved(None, datetime.date(YEAR - 2, MARCH, 1))
        self._sold(self.REGISTERED)
        self._saved(None)

        assert self._refused(self._draft()) == ""
        assert self._refused(self._sold(datetime.date(YEAR - 1, 12, 1))) == self._too_early(YEAR)

    def test_an_earlier_day_entered_by_mistake_doesn_t_end_a_real_registration(self) -> None:
        """Taken off again, moved to the day meant, or saved again before that."""
        self._registered(self.REGISTERED)
        self._sold(self.REGISTERED)
        self._saved(None)
        mistaken = datetime.date(YEAR - 3, MARCH, 1)
        later = mistaken + datetime.timedelta(days=1)
        for then in ([None], [month(MARCH + 1), None], [mistaken, None], [later, None]):
            with self.subTest(then=then):
                self._saved(mistaken, *then)

                assert self._refused(self._draft()) == self._too_early(YEAR + 1)

    def test_a_far_day_entered_by_mistake_stops_nothing(self) -> None:
        self._registered(datetime.date(9998, 1, 1))
        self._saved(None)

        assert self._refused(self._draft()) == ""

    def test_the_days_of_the_registrations_taken_off_or_moved_later_are_stored(self) -> None:
        first, second = self.REGISTERED, month(MARCH)
        earlier = first - datetime.timedelta(days=1)
        for registrations, expected in (
            ([first], []),
            ([earlier], []),
            ([None], [first]),
            ([None, None], [first]),
            ([second], [first]),
            ([None, first, None], [first]),
            ([second, None], [first, second]),
            ([None, earlier, None], [earlier]),
            ([None, earlier, second], [earlier]),
            ([second, None, earlier, first], [earlier]),
            ([None, datetime.date.max, None, datetime.date.max, None], [first, datetime.date.max]),
        ):
            with self.subTest(registrations=registrations):
                Seller.objects.filter(pk=self.seller.pk).update(former_vat_registrations=[])
                self._registered(first)

                assert self._saved(*registrations) == [day.isoformat() for day in expected]


class DraftTests(ExemptSaleTestCase):
    def test_an_exempt_invoice_can_be_issued_here(self) -> None:
        contract = Contract.objects.get(pk=self.contract.pk)

        assert (sale_refusal(contract), sale_refusal(self._draft())) == ("", "")
        assert not contract.invoiced_elsewhere(month(MARCH))

    def test_a_first_invoice_is_in_pln(self) -> None:
        Contract.objects.filter(pk=self.contract.pk).update(currency="")
        contract = Contract.objects.get(pk=self.contract.pk)

        assert drafting.create(contract, YEAR, MARCH).currency == "PLN"

    def test_the_nip_and_the_start_date_are_missing_from_the_contract_and_the_draft(self) -> None:
        Buyer.objects.filter(pk=self.buyer.pk).update(tax_id="", is_business=True)
        self._started(None)
        record = Invoice.objects.get(pk=self._draft().pk)
        Invoice.objects.filter(pk=record.pk).update(buyer_tax_id="", buyer_is_business=True)
        record = Invoice.objects.get(pk=record.pk)

        for missing in (
            contract_missing(Contract.objects.get(pk=self.contract.pk), last_day(MARCH)),
            draft_missing(record),
        ):
            sentence = missing_sentence(missing)
            assert "business start date" in sentence
            assert "The buyer has no NIP." in sentence

    def test_the_start_date_is_missing_from_a_month_before_the_registration_alone(self) -> None:
        """The card names it before the draft does, whose sale is exempt."""
        self._started(None)
        self._registered(month(MARCH))
        contract = Contract.objects.get(pk=self.contract.pk)

        for number, asked in ((MARCH - 1, True), (MARCH, False)):
            with self.subTest(number=number):
                for missing in (
                    contract_missing(contract, last_day(number)),
                    draft_missing(self._draft(number=number)),
                ):
                    assert ("business start date" in missing_sentence(missing)) is asked

    def test_a_start_date_that_changes_the_provision_discards_the_xml_stating_the_old_one(self) -> None:
        Seller.objects.filter(pk=self.seller.pk).update(ksef_token_sealed=b"sealed")
        record = Invoice.objects.get(pk=self._draft().pk)
        submission.freeze(record)

        for started, kept in ((datetime.date(YEAR - 2, 5, 1), True), (datetime.date(YEAR, 2, 3), False)):
            with self.subTest(started=started):
                self._started(started)
                self.seller.refresh_from_db()
                refresh_drafts(self.seller)

                assert bool(Invoice.objects.get(pk=record.pk).xml) is kept

    def test_a_month_in_the_register_is_not_invoiced_again(self) -> None:
        self._entry(5000, last_day(MARCH))
        contract = Contract.objects.get(pk=self.contract.pk)

        assert drafting.invoiced_elsewhere(contract, month(MARCH))
        assert not drafting.invoiced_elsewhere(contract, month(MARCH + 1))
        with pytest.raises(drafting.InvoiceInputError, match="is already in the register"):
            drafting.create(contract, YEAR, MARCH)

    def test_a_month_in_the_register_is_invoiced_again_once_confirmed(self) -> None:
        """The entry may be for something else, such as a correction that raises an invoice."""
        self._entry(500, last_day(MARCH))
        contract = Contract.objects.get(pk=self.contract.pk)
        self.client.force_login(self.user)
        create = reverse("invoice_create", kwargs={"pk": contract.pk, "year": YEAR, "month": MARCH})
        summary = self.client.get(reverse("monthly_summary", kwargs={"pk": contract.pk})).content.decode()

        assert f"March {YEAR} is already in the register. Create an invoice too?" in summary
        assert summary.count('name="confirmed"') == 2  # The phone's list and the table.

        self.client.post(create)
        assert not contract.invoices.exists()
        self.client.post(create, {"confirmed": "1"})
        assert contract.invoices.get().period_start == month(MARCH)

    def test_an_entry_without_the_client_s_nip_is_not_the_client_s(self) -> None:
        """It may be a private person's, whose own month it counts for."""
        contract = Contract.objects.get(pk=self.contract.pk)
        self._entry(500, last_day(MARCH), tax_id="")
        assert not drafting.invoiced_elsewhere(contract, month(MARCH))

        person = make_buyer(self.user, "PL")
        Buyer.objects.filter(pk=person.pk).update(is_business=False)
        private = make_contract(
            self.user, seller=self.seller, buyer=person, start_date=month(MARCH), end_date=last_day(MARCH)
        )
        assert drafting.in_register(Contract.objects.get(pk=private.pk), month(MARCH))
        assert drafting.create(contract, YEAR, MARCH).vat_treatment == "zw"

    def test_an_entry_naming_no_buyer_is_not_the_client_s(self) -> None:
        self._entry(500, last_day(MARCH), country="", tax_id="")

        assert not drafting.invoiced_elsewhere(Contract.objects.get(pk=self.contract.pk), month(MARCH))

    def test_a_rejected_invoice_saved_after_the_start_date_changed_states_the_new_provision(self) -> None:
        Seller.objects.filter(pk=self.seller.pk).update(ksef_token_sealed=b"sealed")
        record = Invoice.objects.get(pk=self._draft().pk)
        submission.freeze(record)
        Invoice.objects.filter(pk=record.pk).update(state=Invoice.State.REJECTED)

        for started, kept in ((datetime.date(YEAR - 2, 5, 1), True), (datetime.date(YEAR, 2, 3), False)):
            with self.subTest(started=started):
                self._started(started)
                Invoice.objects.filter(pk=record.pk).update(state=Invoice.State.REJECTED)
                record = Invoice.objects.get(pk=record.pk)
                stored = {
                    name: getattr(record, name)
                    for name in ("number", "currency", "issue_date", "due_date", "vat_note", "account_holder", "iban")
                }
                lines = [
                    drafting.DraftLine(line.description, line.quantity, line.unit_net_price, line.unit)
                    for line in record.lines.all()
                ]
                drafting.save(record, stored, lines)

                assert bool(Invoice.objects.get(pk=record.pk).xml) is kept

    def test_the_first_draft_at_an_advisory_rate_says_what_can_t_be_exempt(self) -> None:
        self.client.force_login(self.user)
        for rate, said in (("12.00", False), ("15.00", True), ("17.00", True)):
            with self.subTest(rate=rate):
                Contract.objects.filter(pk=self.contract.pk).update(ryczalt_rate=D(rate))
                self.contract.refresh_from_db()
                record = self._draft()
                page = self.client.get(reverse("invoice_detail", kwargs={"pk": record.pk})).content.decode()
                assert ("legal or advisory (doradztwo)" in page) is said

        self._issue(record)
        page = self.client.get(reverse("invoice_detail", kwargs={"pk": self._draft().pk})).content.decode()
        assert "legal or advisory (doradztwo)" not in page

    def test_the_send_refuses_one_over_the_limit(self) -> None:
        self._entry(LIMIT, month(1))
        record = self._draft()
        Invoice.objects.filter(pk=record.pk).update(account_holder="X", iban="PL61109010140000071219812874")
        Seller.objects.filter(pk=self.seller.pk).update(ksef_token_sealed=b"sealed")
        self.client.force_login(self.user)

        self.client.post(reverse("invoice_send_stored", kwargs={"pk": record.pk}))
        page = self.client.get(reverse("invoice_detail", kwargs={"pk": record.pk})).content.decode()

        record.refresh_from_db()
        assert record.state == Invoice.State.DRAFT
        assert "over the VAT exemption limit" in page


class ShownTests(ExemptSaleTestCase):
    """How much of the limit is used, on the year's Overview and by the bell."""

    def _overview(self) -> str:
        page = self.client.get(reverse("obligations", kwargs={"pk": self.seller.pk, "year": YEAR})).content.decode()

        return " ".join(re.sub(r"<[^>]+>", "", page).split())

    def _bell(self, year: int = YEAR) -> list[notifications.Notification]:
        found = notifications.current(self.user, datetime.date(year, 7, 1))

        return [each for each in found if each.kind == notifications.Kind.VAT_EXEMPTION]

    def test_the_overview_says_so_only_where_there_are_such_sales(self) -> None:
        self.client.force_login(self.user)
        assert "VAT exemption limit used" not in self._overview()

        self._issue(self._draft())
        used = f"PLN {money(10000)} of PLN {money(LIMIT)}".split()
        assert f"VAT exemption limit used: {' '.join(used)}" in self._overview()

    def test_the_bell_says_so_from_80_per_cent_and_again_once_over(self) -> None:
        self._entry(LIMIT * 8 / 10 - D("0.01"), month(1))
        assert self._bell() == []

        self._entry("0.01", month(1))
        near = self._bell()
        assert [each.title for each in near] == ["VAT exemption limit nearly reached"]
        assert near[0].about == f"PLN {money(LIMIT * 8 / 10)} of PLN {money(LIMIT)} in {YEAR}"
        assert near[0].url == reverse("obligations", kwargs={"pk": self.seller.pk, "year": YEAR})

        self._entry(LIMIT * 2 / 10, month(1))
        assert [each.key for each in self._bell()] == [each.key for each in near]

        self._entry("0.01", month(1))
        over = self._bell()
        assert [each.title for each in over] == ["VAT exemption limit exceeded"]
        assert over[0].url == reverse("seller_edit", kwargs={"pk": self.seller.pk})
        assert over[0].key != near[0].key

    def test_a_year_over_the_limit_is_listed_the_next_year_and_one_near_it_is_not(self) -> None:
        self._entry(vat_exemption.LIMIT, month(1))
        assert self._bell(YEAR + 1) == []

        self._entry("0.01", month(1))
        assert [each.key.rsplit(":", 2)[1:] for each in self._bell(YEAR + 1)] == [[str(YEAR), "over"]]
        assert self._bell(YEAR + 2) == []

    def test_registering_for_vat_ends_it(self) -> None:
        self._entry(LIMIT + 1, month(1))
        self._registered(month(8))

        assert self._bell() == []

    def test_a_seller_whose_taxes_are_kept_elsewhere_has_the_bell_too(self) -> None:
        """It has no Overview, so the bell leads to its own page."""
        Seller.objects.filter(pk=self.seller.pk).update(taxes_enabled=False)
        self._issue(self._draft(("1", str(LIMIT))))

        assert [each.url for each in self._bell()] == [reverse("seller_edit", kwargs={"pk": self.seller.pk})]


class PageTests(ExemptSaleTestCase):
    """What the pages offer for an exempt sale, as they do for any other issued here."""

    def setUp(self) -> None:
        super().setUp()

        Seller.objects.filter(pk=self.seller.pk).update(ksef_token_sealed=b"sealed")

    def _page(self, name: str, **kwargs: object) -> str:
        return self.client.get(reverse(name, kwargs=kwargs)).content.decode()

    def test_an_exempt_invoice_is_corrected_from_its_page(self) -> None:
        issued = self._issue(self._draft())
        page = reverse("invoice_correct", kwargs={"pk": issued.pk})
        assert page in self._page("invoice_detail", pk=issued.pk)

        self.client.post(
            page,
            {
                "reason": "Wrong number of days",
                "cause": Invoice.CorrectionCause.MISTAKE,
                "position": ["1"],
                "description": ["Work"],
                "days": ["8"],
                "rate": ["1000.00"],
            },
        )

        correction = Invoice.objects.get(corrects=issued)
        assert (correction.vat_treatment, correction.difference, correction.vat_total) == ("zw", D(-2000), D(0))
        assert vat_exemption.refusal(correction) == ""

    def test_a_month_in_the_register_is_offered_only_in_the_contract_s_months(self) -> None:
        """There it is confirmed first. The one before it, which is not there, is offered on the contract's
        Invoices tab."""
        february, march = (
            reverse("invoice_create", kwargs={"pk": self.contract.pk, "year": YEAR, "month": number})
            for number in (MARCH - 1, MARCH)
        )
        with today_is(datetime.date(YEAR, MARCH + 1, 1)):
            assert march in self._page("index")
            assert march in self._page("invoice_list", pk=self.contract.pk)
            self._entry(5000, last_day(MARCH))

            dashboard = self._page("index")
            listed = self._page("invoice_list", pk=self.contract.pk)
            summary = self._page("monthly_summary", pk=self.contract.pk)

        assert march not in dashboard
        assert "In register" in dashboard
        assert (february in listed, march in listed) == (True, False)
        assert (february in summary, march in summary) == (True, True)

    def test_one_in_another_currency_waits_for_the_end_of_its_period(self) -> None:
        """Its amount in PLN, which counts into the limit, is known only from then. One in PLN doesn't wait,
        where nothing else makes it."""
        Seller.objects.filter(pk=self.seller.pk).update(taxes_enabled=False)
        self.contract.refresh_from_db()
        waits = f"This invoice can be issued from {last_day(MARCH):%-d %B %Y}."

        drafts = [(self._draft(currency=currency), waiting) for currency, waiting in (("EUR", True), ("PLN", False))]

        with today_is(datetime.date(YEAR, MARCH, 20)), override_settings(DEBUG=False):
            for record, waiting in drafts:
                with self.subTest(currency=record.currency):
                    assert (waits in self._page("invoice_detail", pk=record.pk)) is waiting

                    self.client.post(reverse("invoice_send_stored", kwargs={"pk": record.pk}))
                    said = self._page("invoice_detail", pk=record.pk)
                    assert (f"Not sent: t{waits[1:]}" in said) is waiting
                    assert Invoice.objects.get(pk=record.pk).state == Invoice.State.DRAFT
