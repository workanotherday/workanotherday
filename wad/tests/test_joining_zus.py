"""Joining mid-year's Paid to ZUS: what each month handled elsewhere was paid, worked out where
nothing is recorded, and whether all of it was paid in full in the month shown.

The taxpayer of the earlier payments' tests: in business since January of the year before the year
under test, on pełne składki, joining in July of the year under test. January to June are handled
elsewhere, and with no revenue each owes its full składki społeczne and the lowest band's składka
zdrowotna.
"""

from __future__ import annotations

import datetime
import decimal

from django.contrib.auth.models import User
from django.urls import reverse
from django.utils.http import urlencode

from wad import dra_import, joining, obligations, tax_payments, views
from wad.calendar_utils import today_in_poland
from wad.fakes.eplatnik import kedu
from wad.models import ContributionDeclaration, ContributionPayment, HealthContributionYear
from wad.templatetags.money import money
from wad.tests.taxpayer import YEAR, month
from wad.tests.test_dra_import import dra
from wad.tests.test_earlier_payments import EarlierTestCase
from wad.tests.test_mcp import CallerMixin
from wad.tests.test_obligations import FUNDS, INSURANCES, LOWER_AMOUNT, MIDDLE_AMOUNT, SOCIAL_TOTAL

D = decimal.Decimal

# What a month handled elsewhere comes to with nothing recorded: its whole DRA.
WHOLE = SOCIAL_TOTAL + LOWER_AMOUNT

EARLIER = range(1, 7)

QUESTION = "Did you pay all of these in full, in the month shown?"
FIGURES_CHANGED = "Not saved: your figures changed since you opened this page. Check them again."


def _next(number: int) -> datetime.date:
    """The first of the month after a month of the year under test."""
    return month(number + 1)


class PaidToTestCase(EarlierTestCase):
    def _step_url(self, name: str = "joining_zus") -> str:
        return reverse(name, kwargs={"pk": self.seller.pk})

    def _step(self, paid: str = ""):  # noqa: ANN202
        return self.client.get(self._step_url() + (f"?paid={paid}" if paid else ""))

    def _save(self, paid: str, **fields: str):  # noqa: ANN202
        """Continue on a page drawn now with that answer: with the digest of what it shows. The
        seller is read again, for the answer saved."""
        response = self.client.post(self._step_url(), {"revision": self._revision(paid), "paid": paid, **fields})
        self.seller.refresh_from_db()

        return response

    def _revision(self, paid: str = "") -> str:
        return self._step(paid).context["revision"]

    def _dialog(self, number: int, *, amount: str | None = None, paid_in: str | None = None, page=None):  # noqa: ANN001, ANN202
        """Save in a month's dialog on `page`, or the page drawn now under No: its amount and month
        paid as drawn, but the ones given, sent with the months the page holds changed."""
        page = page or self._step("no")
        [row] = [each for each in page.context["rows"] if each["month"].month == number]
        fields = {
            "revision": page.context["revision"],
            **dict(page.context["kept"]),
            row["amount_field"]: row["shown_amount"] if amount is None else amount,
            row["month_field"]: row["shown_month"] if paid_in is None else paid_in,
        }

        return self.client.post(reverse("joining_zus_month", kwargs={"pk": self.seller.pk, "month": number}), fields)

    def _continue(self, page):  # noqa: ANN001, ANN202
        """Continue on `page`: its answer, digest and the months it holds changed. The seller is
        read again, for the answer saved."""
        fields = {"revision": page.context["revision"], "paid": page.context["answer"], **dict(page.context["kept"])}
        response = self.client.post(self._step_url(), fields)
        self.seller.refresh_from_db()

        return response

    def _change(self, number: int, *, amount: str | None = None, paid_in: str | None = None):  # noqa: ANN202
        """Save in a month's dialog, on the page drawn now under No (`_dialog`), then Continue on
        the page it comes back to. The dialog's response; the seller is read again, for the answer
        saved."""
        response = self._dialog(number, amount=amount, paid_in=paid_in)
        if response.status_code == 302:
            self._continue(self.client.get(response.url))
        self.seller.refresh_from_db()

        return response

    def _kept_url(self, revision: str, **fields: str) -> str:
        """The step's address under No with the months changed in their dialogs and not saved, on
        the page whose digest is `revision`."""
        return f"{self._step_url()}?{urlencode({'paid': 'no', 'revision': revision, **fields})}"

    def _figures(self) -> dict[int, D]:
        return {
            each.month.month: each.health
            for each in ContributionDeclaration.objects.filter(seller=self.seller, health__isnull=False)
        }  # ty: ignore[invalid-explicit-return]

    def _mark_unpaid(self, number: int):  # noqa: ANN202
        """Mark as unpaid on the month's page: its składki payments taken off."""
        return self.client.post(
            reverse("payments_remove", kwargs={"pk": self.seller.pk, "year": YEAR, "month": number, "kind": "skladki"})
        )

    def _payments(self, number: int) -> list[ContributionPayment]:
        return list(ContributionPayment.objects.filter(seller=self.seller, covers=month(number)))

    def _status(self) -> joining.Status | None:
        self.seller.refresh_from_db()

        return next(step for step in joining.progress(self.seller).steps if step.url_name == "joining_zus").status


class WhoTests(PaidToTestCase):
    def test_it_is_a_step_between_paid_for_the_year_before_and_check_dras(self) -> None:
        names = [step.name for step in joining.progress(self.seller).steps]

        assert names == [
            "First month",
            "Earlier revenue",
            f"Paid for {YEAR - 1}",
            "Paid to ZUS",
            "Check DRAs",
            "Ryczałt paid",
            "Check e-Urząd Skarbowy",
        ]
        self.assertContains(self.client.get(self._step_url("joining")), "Paid to ZUS")
        assert self._step().status_code == 200

    def test_it_is_left_out_for_a_first_month_in_january(self) -> None:
        """No month of the first month's year was handled elsewhere."""
        self.seller.first_month = month(1)
        self.seller.save()

        self.assertNotContains(self.client.get(self._step_url("joining")), "Paid to ZUS")
        assert self._step().status_code == 404
        saved = self.client.post(self._step_url(), {"paid": "yes"})
        self.assertRedirects(saved, self._step_url("joining"), fetch_redirect_response=False)
        self.assertContains(self.client.get(self._step_url("joining")), views.STEP_GONE)
        self.seller.refresh_from_db()
        assert self.seller.joining_zus_answer is None

    def test_another_users_seller_finds_it_not(self) -> None:
        self.client.force_login(User.objects.create_user(username="stranger"))

        assert self._step().status_code == 404


class PageTests(PaidToTestCase):
    def test_each_month_is_its_whole_dra_paid_the_month_after(self) -> None:
        response = self._step()

        rows = response.context["rows"]
        assert [row["month"] for row in rows] == [month(number) for number in EARLIER]
        assert [row["amount"] for row in rows] == [WHOLE] * 6
        assert [row["paid_in"] for row in rows] == [_next(number) for number in EARLIER]
        self.assertContains(response, f"Check what you paid ZUS for January to June {YEAR}.")
        self.assertContains(
            response,
            "<p>Compare the amounts and months with your bank statement. If you haven't paid for June yet,"
            " answer No and clear its amount.</p>",
        )
        self.assertContains(response, '<div class="overflow-x-auto">')
        self.assertContains(response, QUESTION)
        self.assertContains(response, money(WHOLE), count=6)
        self.assertContains(response, f'<td class="py-3 pl-4 whitespace-nowrap">February {YEAR}</td>', html=True)

    def test_nothing_is_chosen_until_answered(self) -> None:
        response = self._step()

        self.assertNotContains(response, 'aria-current="true">Yes')
        self.assertNotContains(response, 'aria-current="true">No')
        self.assertContains(response, '<input type="hidden" name="paid" value="">', html=True)
        self.assertNotContains(response, 'data-opens="change-')

    def test_no_offers_to_change_each_month(self) -> None:
        response = self._step("no")

        self.assertContains(response, 'aria-current="true">No</a>')
        self.assertContains(response, '<input type="hidden" name="paid" value="no">', html=True)
        self.assertContains(
            response,
            '<button type="button" class="btn btn-secondary btn-row" data-opens="change-03-dialog">Change</button>',
        )
        self.assertContains(response, 'data-opens="change-', count=6)
        self.assertContains(
            response, '<h2 id="change-03-dialog-title" class="min-w-0 break-words text-lg font-semibold">'
        )
        self.assertContains(response, f"Change payment for March {YEAR}")
        self.assertContains(response, f'<form method="post" action="{self._step_url()}3/" novalidate>')
        self.assertContains(response, f'value="{WHOLE}"', count=6)
        self.assertContains(response, f'<option value="{YEAR}-02" selected>February {YEAR}</option>', html=True)

    def test_the_answer_stored_is_shown(self) -> None:
        self._save("yes")

        response = self._step()

        self.assertContains(response, 'aria-current="true">Yes</a>')
        self.assertNotContains(response, 'data-opens="change-')

    def test_a_month_paid_in_may_be_any_from_its_own_to_this_one(self) -> None:
        rows = self._step("no").context["rows"]

        assert rows[0]["months"][0] == month(1)
        assert rows[5]["months"][0] == month(6)
        assert rows[5]["months"][-1] == today_in_poland().replace(day=1)


class YesTests(PaidToTestCase):
    def test_it_records_each_months_dra_figure_and_payment_as_its_month_page_shows_them(self) -> None:
        """The składka zdrowotna worked out, stored as the DRA's figure, and the whole DRA paid on
        the 1st of the month after, split as the month page records a payment."""
        response = self._save("yes")

        self.assertRedirects(response, self._step_url("joining_dras"), fetch_redirect_response=False)
        assert self._figures() == dict.fromkeys(EARLIER, LOWER_AMOUNT)
        for number in EARLIER:
            (payment,) = self._payments(number)
            assert payment.paid_on == _next(number)
            assert (payment.social, payment.funds, payment.health) == (INSURANCES, FUNDS, LOWER_AMOUNT)
            shown = self._month(number)
            assert shown.health == LOWER_AMOUNT
            assert shown.contributions_paid == shown.dra_total == WHOLE
        self.seller.refresh_from_db()
        assert self.seller.joining_zus_answer is True

    def test_the_payments_carry_into_the_first_month(self) -> None:
        """Paid in February to July: the months handled elsewhere earned nothing to deduct them
        from, so July takes what February to June paid as carried in, and June's as its own."""
        self._save("yes")

        deductible = INSURANCES + (LOWER_AMOUNT / 2).quantize(D("0.01"), rounding=decimal.ROUND_HALF_UP)
        july = self._month(7)
        assert july.carried_in == deductible * 5
        assert july.deductible == deductible

    def test_each_month_is_worked_out_with_the_months_before_it_paid(self) -> None:
        """61 000 of przychód by May reaches the middle band with nothing recorded, but less the
        składki społeczne paid from February to May it stays in the lowest, as its DRA declared."""
        self._issued(3)
        self._issued(5, mid="4.2000", days="5")
        assert self._month(5).health_worked_out == MIDDLE_AMOUNT

        rows = self._step().context["rows"]
        self._save("yes")

        assert rows[4]["amount"] == WHOLE
        assert self._figures()[5] == LOWER_AMOUNT
        assert self._payments(5)[0].health == LOWER_AMOUNT

    def test_a_figure_and_a_payment_already_recorded_are_kept(self) -> None:
        """March's DRA figure entered on its page is the one its payment is made of; April's
        payment recorded on its page stands, with its day."""
        self._declare(3, "700.00")
        self._declare(4, "600.00")
        self._pay(4, obligations.Kind.SKLADKI, "2000.00", datetime.date(YEAR, 5, 14))

        rows = self._step().context["rows"]
        self._save("yes")

        assert rows[2]["amount"] == SOCIAL_TOTAL + D("700.00")
        assert (rows[3]["amount"], rows[3]["paid_in"]) == (D("2000.00"), month(5))
        assert self._figures()[3] == D("700.00")
        assert self._figures()[4] == D("600.00")
        (march,) = self._payments(3)
        assert (march.social, march.funds, march.health) == (INSURANCES, FUNDS, D("700.00"))
        (april,) = self._payments(4)
        assert (april.paid_on, april.total) == (datetime.date(YEAR, 5, 14), D("2000.00"))

    def test_a_payment_recorded_without_a_figure_is_divided_by_the_band_worked_out(self) -> None:
        """Recorded while March was kept here, divided by that month's figures then. 2 500.00 pays
        no band's whole DRA: the składka zdrowotna worked out here is the DRA figure recorded, and
        the payment is divided by it, its total and day kept, as a figure entered on its page
        divides it."""
        owed = self._month(3).social
        assert owed is not None
        ContributionPayment.objects.create(
            seller=self.seller,
            covers=month(3),
            paid_on=datetime.date(YEAR, 4, 14),
            social=D("1000.00"),
            health=D("1500.00"),
        )

        self._save("yes")

        assert self._figures()[3] == LOWER_AMOUNT
        (march,) = self._payments(3)
        assert (march.paid_on, march.total) == (datetime.date(YEAR, 4, 14), D("2500.00"))
        assert (march.social, march.funds, march.health) == obligations.split_paid(D("2500.00"), owed, LOWER_AMOUNT)

    def test_several_payments_without_a_figure_are_taken_together_as_the_whole_dra(self) -> None:
        """Together they pay the middle band's whole DRA: each keeps its total and day, divided by
        that band's figure."""
        owed = self._month(3).social
        assert owed is not None
        for day, amount in ((10, D("1000.00")), (20, SOCIAL_TOTAL + MIDDLE_AMOUNT - D("1000.00"))):
            ContributionPayment.objects.create(
                seller=self.seller, covers=month(3), paid_on=datetime.date(YEAR, 4, day), health=amount
            )

        self._save("yes")

        assert self._figures()[3] == MIDDLE_AMOUNT
        for payment in self._payments(3):
            assert (payment.social, payment.funds, payment.health) == obligations.split_paid(
                payment.total, owed, MIDDLE_AMOUNT
            )

    def test_a_payment_recorded_below_the_social_ones_is_divided_by_the_band_worked_out(self) -> None:
        """Short of even the składki społeczne, as the month page lets one be recorded: divided in
        proportion, and the step done."""
        owed = self._month(3).social
        assert owed is not None
        ContributionPayment.objects.create(seller=self.seller, covers=month(3), paid_on=month(4), health=D("1000.00"))

        response = self._save("yes")

        self.assertRedirects(response, self._step_url("joining_dras"), fetch_redirect_response=False)
        assert self._figures()[3] == LOWER_AMOUNT
        (march,) = self._payments(3)
        assert (march.social, march.funds, march.health) == obligations.split_paid(D("1000.00"), owed, LOWER_AMOUNT)
        assert self._status() is joining.Status.DONE

    def test_several_payments_below_the_social_ones_are_divided_either_way(self) -> None:
        """No field can change them here, so under Yes and No alike they are divided by the band
        worked out, each keeping its total."""
        owed = self._month(3).social
        assert owed is not None
        for day in (10, 20):
            ContributionPayment.objects.create(
                seller=self.seller, covers=month(3), paid_on=datetime.date(YEAR, 4, day), health=D("500.00")
            )
        divided = obligations.split_paid(D("500.00"), owed, LOWER_AMOUNT)

        for paid in ("yes", "no"):
            with self.subTest(paid):
                response = self._save(paid)

                self.assertRedirects(response, self._step_url("joining_dras"), fetch_redirect_response=False)
                assert self._figures()[3] == LOWER_AMOUNT
                assert [(each.social, each.funds, each.health) for each in self._payments(3)] == [divided, divided]

    def test_the_bands_count_the_social_ones_a_recorded_payment_is_divided_into(self) -> None:
        """April's payment, recorded as all health, is the whole DRA divided into its social ones:
        counted in May, they keep 65 600 of przychód by May below the middle band. Counted as
        recorded, May would be in the middle band."""
        self._issued(3)
        self._issued(5, mid="5.1200", days="5")
        ContributionPayment.objects.create(seller=self.seller, covers=month(4), paid_on=month(5), health=WHOLE)
        assert self._month(5).health_worked_out == MIDDLE_AMOUNT

        rows = self._step().context["rows"]
        self._save("yes")

        assert rows[4]["amount"] == WHOLE
        assert self._figures()[5] == LOWER_AMOUNT
        assert self._payments(5)[0].health == LOWER_AMOUNT

    def test_saved_again_it_changes_nothing(self) -> None:
        self._save("yes")

        self._save("yes")

        assert ContributionPayment.objects.count() == 6
        assert ContributionDeclaration.objects.count() == 6


class NoTests(PaidToTestCase):
    def test_a_changed_amount_and_month_without_a_figure_is_divided_by_the_band_worked_out(self) -> None:
        """March paid 2 500.00 in April, no band's whole DRA: the składka zdrowotna worked out here
        becomes its DRA's figure, and the payment is divided by it. The months left as shown are
        taken as Yes takes them, and the answer is No. The dialog goes back to the step under No,
        March's change kept in its address."""
        owed = self._month(3).social
        assert owed is not None
        revision = self._revision("no")

        response = self._change(3, amount="2500.00", paid_in=f"{YEAR}-04")

        self.assertRedirects(
            response,
            self._kept_url(revision, amount_03="2500.00", paid_in_03=f"{YEAR}-04"),
            fetch_redirect_response=False,
        )
        (march,) = self._payments(3)
        assert march.paid_on == month(4)
        assert (march.social, march.funds, march.health) == obligations.split_paid(D("2500.00"), owed, LOWER_AMOUNT)
        assert self._figures()[3] == LOWER_AMOUNT
        assert self._payments(1)[0].total == WHOLE
        assert self._figures()[1] == LOWER_AMOUNT
        self.seller.refresh_from_db()
        assert self.seller.joining_zus_answer is False

    def test_a_changed_amount_of_a_whole_dra_at_another_band_takes_that_band(self) -> None:
        """March paid its składki społeczne and the middle band's składka zdrowotna, its DRA's,
        though the przychód entered so far keeps it in the lowest: that band's is its figure."""
        self._change(3, amount=str(SOCIAL_TOTAL + MIDDLE_AMOUNT))

        (march,) = self._payments(3)
        assert (march.social, march.funds, march.health) == (INSURANCES, FUNDS, MIDDLE_AMOUNT)
        assert self._figures()[3] == MIDDLE_AMOUNT

    def test_a_changed_amount_replaces_the_figure_worked_out_for_the_one_before(self) -> None:
        """Every month recorded by Yes at the figure worked out; March changed afterwards to its
        whole DRA at the middle band, then back, takes each time the figure its payment gives."""
        self._save("yes")

        self._change(3, amount=str(SOCIAL_TOTAL + MIDDLE_AMOUNT))

        assert self._figures()[3] == MIDDLE_AMOUNT
        assert self._payments(3)[0].health == MIDDLE_AMOUNT

        self._change(3, amount=str(WHOLE))

        assert self._figures()[3] == LOWER_AMOUNT
        assert self._payments(3)[0].health == LOWER_AMOUNT
        assert self._status() is joining.Status.DONE

    def test_a_short_payment_is_divided_by_the_band_as_on_its_page(self) -> None:
        """100.00 short of March's whole DRA, it pays no band in full: March takes the figure worked
        out here, and the payment is divided in proportion, as the same payment recorded on April's
        page is."""
        short = WHOLE - D("100.00")
        owed = self._month(3).social
        assert owed is not None

        self._change(3, amount=str(short))
        self._change(4, amount="")
        self._pay(4, obligations.Kind.SKLADKI, str(short), datetime.date(YEAR, 5, 10))

        divided = obligations.split_paid(short, owed, LOWER_AMOUNT)
        (march,) = self._payments(3)
        (april,) = self._payments(4)
        assert (march.social, march.funds, march.health) == divided
        assert (april.social, april.funds, april.health) == divided
        assert (self._figures()[3], self._figures()[4]) == (LOWER_AMOUNT, LOWER_AMOUNT)

    def test_a_changed_amount_with_a_figure_is_divided_by_it(self) -> None:
        """In proportion to the DRA's parts, as ZUS divides a payment."""
        self._declare(3, "700.00")
        owed = self._month(3).social
        assert owed is not None

        self._change(3, amount="2000.00")

        (march,) = self._payments(3)
        assert (march.social, march.funds, march.health) == obligations.split_paid(D("2000.00"), owed, D("700.00"))
        assert march.total == D("2000.00")
        assert self._figures()[3] == D("700.00")

    def test_a_recorded_payment_moved_to_another_month_keeps_its_split(self) -> None:
        """With its DRA figure: the split it holds stays."""
        self._declare(4, "600.00")
        self._pay(4, obligations.Kind.SKLADKI, "2000.00", datetime.date(YEAR, 5, 14))
        before = self._payments(4)[0]

        self._change(4, paid_in=f"{YEAR}-06")

        (april,) = self._payments(4)
        assert april.paid_on == month(6)
        assert (april.social, april.funds, april.health) == (before.social, before.funds, before.health)

    def test_a_recorded_payment_without_a_figure_keeps_its_fp_and_fs_past_their_age(self) -> None:
        """Recorded with them before the PESEL was entered, which says a woman past 55: divided again,
        by the band worked out, it keeps their share, which isn't deducted."""
        owed = self._month(4).social
        assert owed is not None
        ContributionPayment.objects.create(
            seller=self.seller,
            covers=month(4),
            paid_on=datetime.date(YEAR, 5, 14),
            social=INSURANCES,
            funds=FUNDS,
            health=D("600.00"),
        )
        self.seller.pesel = "60031400028"
        self.seller.save()

        self._save("yes")

        (april,) = self._payments(4)
        paid = SOCIAL_TOTAL + D("600.00")
        assert (april.social, april.funds, april.health) == obligations.split_paid(paid, owed, LOWER_AMOUNT)

    def test_a_whole_dra_with_fp_and_fs_past_their_age_gives_its_band(self) -> None:
        """A woman past 55 whose DRA declared them at a higher band than the one worked out here."""
        self.seller.pesel = "60031400028"
        self.seller.save()

        self._change(3, amount=str(SOCIAL_TOTAL + MIDDLE_AMOUNT))

        (march,) = self._payments(3)
        assert (march.social, march.funds, march.health) == (INSURANCES, FUNDS, MIDDLE_AMOUNT)
        assert self._figures()[3] == MIDDLE_AMOUNT

    def test_a_recorded_payment_moved_without_a_figure_is_divided_as_if_left(self) -> None:
        """Without its DRA figure, the payment moved is divided by the band worked out, as one left
        where it was is: the move changes its day and nothing else."""
        owed = self._month(4).social
        assert owed is not None
        ContributionPayment.objects.create(
            seller=self.seller,
            covers=month(4),
            paid_on=datetime.date(YEAR, 5, 14),
            social=D("1000.00"),
            health=D("1500.00"),
        )

        self._change(4, paid_in=f"{YEAR}-06")

        (april,) = self._payments(4)
        assert april.paid_on == month(6)
        assert (april.social, april.funds, april.health) == obligations.split_paid(D("2500.00"), owed, LOWER_AMOUNT)
        assert self._figures()[4] == LOWER_AMOUNT

    def test_a_month_left_as_shown_keeps_the_amount_confirmed(self) -> None:
        """April cleared, unpaid: 65 600 of przychód by May less the składki społeczne paid by then
        now reaches the middle band, but May was paid the amount shown, its DRA's, so that is what is
        recorded. Continue sent again from the same page changes nothing."""
        self._issued(3)
        self._issued(5, mid="5.1200", days="5")
        page = self.client.get(self._dialog(4, amount="").url)

        saved = self._continue(page)
        again = self._continue(page)

        self.assertRedirects(saved, self._step_url("joining_dras"), fetch_redirect_response=False)
        self.assertRedirects(again, self._step_url("joining_dras"), fetch_redirect_response=False)
        assert self._month(5).health_worked_out == MIDDLE_AMOUNT
        (may,) = self._payments(5)
        assert (may.total, may.health) == (WHOLE, LOWER_AMOUNT)
        assert self._figures()[5] == LOWER_AMOUNT
        assert not self._payments(4)
        assert ContributionPayment.objects.count() == 5

    def test_a_short_month_takes_the_band_an_earlier_months_change_gives(self) -> None:
        """April cleared, unpaid: 65 600 of przychód by May less the składki społeczne paid by then
        now reaches the middle band. May's payment, recorded short without a figure, pays no band
        in full, so it takes that band, and is divided by it."""
        self._issued(3)
        self._issued(5, mid="5.1200", days="5")
        owed = self._month(5).social
        assert owed is not None
        ContributionPayment.objects.create(seller=self.seller, covers=month(5), paid_on=month(6), health=D("1000.00"))

        self._change(4, amount="")

        assert self._month(5).health_worked_out == MIDDLE_AMOUNT
        (may,) = self._payments(5)
        assert (may.social, may.funds, may.health) == obligations.split_paid(D("1000.00"), owed, MIDDLE_AMOUNT)
        assert self._figures()[5] == MIDDLE_AMOUNT

    def test_a_short_months_band_leaves_out_its_own_payment(self) -> None:
        """65 600 of przychód by May, April paid in June: May reaches the middle band unless its own
        payment, recorded short in May without a figure, counts. Moved to June, it takes the
        middle band, as recording it again on May's page would."""
        self._issued(3)
        self._issued(5, mid="5.1200", days="5")
        owed = self._month(5).social
        assert owed is not None
        ContributionPayment.objects.create(
            seller=self.seller,
            covers=month(4),
            paid_on=datetime.date(YEAR, 6, 10),
            social=INSURANCES,
            funds=FUNDS,
            health=LOWER_AMOUNT,
        )
        ContributionPayment.objects.create(
            seller=self.seller,
            covers=month(5),
            paid_on=datetime.date(YEAR, 5, 20),
            social=INSURANCES,
            funds=FUNDS,
            health=D("1000.00"),
        )
        paid = SOCIAL_TOTAL + D("1000.00")

        self._change(5, paid_in=f"{YEAR}-06")

        (may,) = self._payments(5)
        assert may.paid_on == month(6)
        assert (may.social, may.funds, may.health) == obligations.split_paid(paid, owed, MIDDLE_AMOUNT)
        assert self._figures()[5] == MIDDLE_AMOUNT

    def test_a_worked_out_figure_no_band_gives_is_worked_out_again(self) -> None:
        """March's figure, worked out here for its payment at an amount no band's is, takes the
        band's on the next save, and its payment is divided by it."""
        figure = LOWER_AMOUNT - D("100.00")
        owed = self._month(3).social
        assert owed is not None
        paid = SOCIAL_TOTAL + figure
        insurances, funds, health = obligations.split_paid(paid, owed, figure)
        ContributionPayment.objects.create(
            seller=self.seller, covers=month(3), paid_on=month(4), social=insurances, funds=funds, health=health
        )
        ContributionDeclaration.objects.create(seller=self.seller, month=month(3), health=figure, worked_out=True)

        self._save("yes")

        assert self._figures()[3] == LOWER_AMOUNT
        (march,) = self._payments(3)
        assert (march.total, march.health) == (paid, obligations.split_paid(paid, owed, LOWER_AMOUNT)[2])

    def test_without_the_bases_a_worked_out_figure_divides_a_change(self) -> None:
        """The year's health bases taken off after the step was saved: March, moved to another
        month and then changed, keeps the figure worked out for it and is divided by it."""
        self._save("yes")
        HealthContributionYear.objects.filter(year=YEAR).delete()
        owed = self._month(3).social
        assert owed is not None

        self._change(3, paid_in=f"{YEAR}-05")

        (march,) = self._payments(3)
        assert (march.paid_on, march.health) == (month(5), LOWER_AMOUNT)

        self._change(3, amount="2000.00")

        (march,) = self._payments(3)
        assert (march.social, march.funds, march.health) == obligations.split_paid(D("2000.00"), owed, LOWER_AMOUNT)
        assert self._figures()[3] == LOWER_AMOUNT

    def test_a_month_of_several_payments_links_to_its_page(self) -> None:
        """One month and one amount can't stand for them: they are changed on the month's page."""
        for day in (10, 20):
            ContributionPayment.objects.create(
                seller=self.seller, covers=month(3), paid_on=datetime.date(YEAR, 4, day), health=D("1500.00")
            )

        response = self._step("no")

        self.assertNotContains(response, 'id="amount_03"')
        self.assertContains(
            response,
            f'<a href="{self._month_url(3)}" class="link">Change on the month&#x27;s page</a>',
            html=True,
        )

    def test_an_emptied_month_records_no_figure_and_has_no_payment(self) -> None:
        """June's składki, due in July, not paid yet, nor its DRA filed: June takes the składka
        zdrowotna worked out here, and the step is done."""
        self._change(6, amount="")

        assert not self._payments(6)
        assert 6 not in self._figures()
        june = self._month(6)
        assert (june.health, june.dra_total, june.dra_reason) == (LOWER_AMOUNT, WHOLE, "")
        assert not self._schedule().undeclared
        assert self._status() is joining.Status.DONE

    def test_an_emptied_month_stays_unpaid_when_the_step_is_saved_again(self) -> None:
        """Opened again from the hub, June shows as not paid with its amount empty, and Continue,
        under No as drawn or under Yes, records no payment for it."""
        self._change(6, amount="")

        response = self._step()
        row = response.context["rows"][5]
        assert (row["unpaid"], row["amount"], row["shown_amount"]) == (True, None, "")
        self.assertContains(response, '<td class="py-3 px-4 text-right text-muted">Not paid</td>', html=True, count=1)
        self.assertContains(
            response,
            '<input type="text" id="amount_06" name="amount_06" inputmode="decimal" placeholder="0.00"'
            ' autocomplete="off" value="" class="field field-joined min-w-0 flex-1 figures">',
            html=True,
        )
        self.assertNotContains(response, "If you haven't paid for June yet")

        for paid in ("no", "yes"):
            with self.subTest(paid):
                saved = self._save(paid)

                self.assertRedirects(saved, self._step_url("joining_dras"), fetch_redirect_response=False)
                assert not self._payments(6)
                assert 6 not in self._figures()
                assert ContributionPayment.objects.count() == 5

    def test_a_month_left_unpaid_can_be_paid_later(self) -> None:
        """Its amount typed in under No records its payment."""
        self._change(6, amount="")

        self._change(6, amount=str(WHOLE), paid_in=f"{YEAR}-07")

        (june,) = self._payments(6)
        assert (june.paid_on, june.total, june.health) == (month(7), WHOLE, LOWER_AMOUNT)

    def test_an_emptied_month_takes_its_recorded_payment_off(self) -> None:
        self._declare(6, "600.00")
        self._pay(6, obligations.Kind.SKLADKI, "2000.00", datetime.date(YEAR, 7, 14))

        self._change(6, amount="")

        assert not self._payments(6)
        assert self._figures()[6] == D("600.00")

    def test_an_amount_below_the_social_ones_is_divided_by_the_band_worked_out(self) -> None:
        """As the month page divides it."""
        typed = SOCIAL_TOTAL - D("0.01")
        owed = self._month(3).social
        assert owed is not None
        revision = self._revision("no")

        response = self._change(3, amount=str(typed))

        self.assertRedirects(
            response,
            self._kept_url(revision, amount_03=f"{typed:.2f}", paid_in_03=f"{YEAR}-04"),
            fetch_redirect_response=False,
        )
        (march,) = self._payments(3)
        assert (march.social, march.funds, march.health) == obligations.split_paid(typed, owed, LOWER_AMOUNT)
        assert self._figures()[3] == LOWER_AMOUNT

    def test_an_amount_that_is_not_one_is_refused_in_its_dialog(self) -> None:
        """Nothing is saved, and the month's dialog comes back with what was typed, its field in
        error, and no box at the page's head."""
        response = self._change(3, amount="abc")

        assert response.status_code == 200
        assert response.context["errors"] == {"amount_03": tax_payments.AMOUNT_REFUSED}
        self.assertContains(response, 'value="abc"')
        self.assertContains(response, 'aria-invalid="true"', count=1)
        self.assertContains(response, 'id="amount_03-error"')
        self.assertNotContains(response, "data-error-summary")
        assert not ContributionPayment.objects.exists()
        assert not ContributionDeclaration.objects.exists()
        self.seller.refresh_from_db()
        assert self.seller.joining_zus_answer is None

    def test_an_amount_or_a_month_that_is_not_one_is_refused(self) -> None:
        response = self._change(2, amount="abc", paid_in=f"{YEAR - 1}-12")

        assert response.context["errors"] == {
            "amount_02": tax_payments.AMOUNT_REFUSED,
            "paid_in_02": "Choose a month from the list.",
        }
        assert not ContributionPayment.objects.exists()

    def test_an_amount_in_scientific_notation_is_refused(self) -> None:
        """Read as one, a typo such as 1e2 would be saved as 100.00."""
        response = self._change(2, amount="1e2")

        assert response.context["errors"] == {"amount_02": tax_payments.AMOUNT_REFUSED}
        assert not ContributionPayment.objects.exists()

    def test_continue_under_no_takes_each_month_as_shown(self) -> None:
        """With no month changed in its dialog, Continue takes each as shown: June, emptied and saved
        before, stays unpaid, and every other month is recorded as Yes records it, under the answer
        No."""
        self._change(6, amount="")

        response = self._save("no")

        self.assertRedirects(response, self._step_url("joining_dras"), fetch_redirect_response=False)
        assert not self._payments(6)
        assert [self._payments(number)[0].total for number in EARLIER if number != 6] == [WHOLE] * 5
        assert self.seller.joining_zus_answer is False

    def test_continue_on_a_refused_dialogs_page_saves_the_step(self) -> None:
        """Drawn again at the dialog's address, the page still posts Continue to the step, so March,
        refused in its dialog, keeps its payment."""
        response = self._change(3, amount="abc")

        self.assertContains(response, f'<form method="post" action="{self._step_url()}" ')
        saved = self._save("no")

        self.assertRedirects(saved, self._step_url("joining_dras"), fetch_redirect_response=False)
        assert self._payments(3)[0].total == WHOLE

    def test_a_months_dialog_saves_nothing_until_continue(self) -> None:
        """March changed in its dialog, Continue not pressed: no payment, figure or answer is
        recorded, so the step stays not done and June, not paid yet, isn't recorded as paid. The
        step comes back under No with March as typed and every other month as shown, and its form
        sends March's change."""
        revision = self._revision("no")

        response = self._dialog(3, amount="2500.00", paid_in=f"{YEAR}-05")

        assert not ContributionPayment.objects.exists()
        assert not ContributionDeclaration.objects.exists()
        self.seller.refresh_from_db()
        assert self.seller.joining_zus_answer is None
        assert self._status() is joining.Status.NOT_STARTED
        self.assertRedirects(
            response,
            self._kept_url(revision, amount_03="2500.00", paid_in_03=f"{YEAR}-05"),
            fetch_redirect_response=False,
        )

        page = self.client.get(response.url)

        rows = page.context["rows"]
        assert [(row["amount"], row["paid_in"]) for row in rows] == [
            (D("2500.00") if number == 3 else WHOLE, month(5) if number == 3 else _next(number)) for number in EARLIER
        ]
        assert (rows[2]["shown_amount"], rows[2]["shown_month"]) == ("2500.00", f"{YEAR}-05")
        # Sent by the step's form and the five other months' dialogs.
        self.assertContains(page, '<input type="hidden" name="amount_03" value="2500.00">', html=True, count=6)
        self.assertContains(page, f'<input type="hidden" name="paid_in_03" value="{YEAR}-05">', html=True, count=6)

    def test_continue_saves_every_month_changed_in_its_dialog(self) -> None:
        """March changed, then June emptied from the page March's dialog came back to: June's
        dialog sends March's change along, and Continue records both, every other month as shown."""
        owed = self._month(3).social
        assert owed is not None
        march = self._dialog(3, amount="2500.00")

        june = self._dialog(6, amount="", page=self.client.get(march.url))

        self.assertRedirects(
            june,
            self._kept_url(
                self._revision("no"),
                amount_03="2500.00",
                paid_in_03=f"{YEAR}-04",
                amount_06="",
                paid_in_06=f"{YEAR}-07",
            ),
            fetch_redirect_response=False,
        )
        page = self.client.get(june.url)
        assert [row["unpaid"] for row in page.context["rows"]] == [number == 6 for number in EARLIER]
        assert not ContributionPayment.objects.exists()

        saved = self._continue(page)

        self.assertRedirects(saved, self._step_url("joining_dras"), fetch_redirect_response=False)
        (paid,) = self._payments(3)
        assert (paid.social, paid.funds, paid.health) == obligations.split_paid(D("2500.00"), owed, LOWER_AMOUNT)
        assert not self._payments(6)
        assert [self._payments(number)[0].total for number in (1, 2, 4, 5)] == [WHOLE] * 4
        assert self.seller.joining_zus_answer is False
        assert self._status() is joining.Status.DONE

    def test_a_refused_dialog_keeps_the_months_changed_before(self) -> None:
        """March changed, then April refused in its dialog: the page drawn again still sends
        March's change, so Continue on it records March as typed and April as shown."""
        march = self._dialog(3, amount="2500.00")

        april = self._dialog(4, amount="abc", page=self.client.get(march.url))

        assert april.context["errors"] == {"amount_04": tax_payments.AMOUNT_REFUSED}
        assert april.context["kept"] == [("amount_03", "2500.00"), ("paid_in_03", f"{YEAR}-04")]
        self._continue(april)
        assert self._payments(3)[0].total == D("2500.00")
        assert self._payments(4)[0].total == WHOLE

    def test_yes_leaves_out_the_months_changed_under_no(self) -> None:
        """Yes says every month was paid as shown: a change sent with it is not recorded."""
        self._save("yes", amount_03="2500.00", paid_in_03=f"{YEAR}-04")

        assert self._payments(3)[0].total == WHOLE

    def test_an_address_holding_no_amount_draws_the_month_as_it_stands(self) -> None:
        response = self.client.get(self._kept_url(self._revision("no"), amount_03="abc", paid_in_03=f"{YEAR}-04"))

        assert response.context["rows"][2]["amount"] == WHOLE
        assert response.context["kept"] == []
        assert "errors" not in response.context

    def test_changes_kept_from_a_page_drawn_before_a_payment_was_recorded_are_dropped(self) -> None:
        """March changed in its dialog, then a payment recorded for April elsewhere: the address
        kept from before draws every month as it stands and says why, so Continue can't record
        March's change over what was recorded since."""
        march = self._dialog(3, amount="2500.00")
        ContributionPayment.objects.create(seller=self.seller, covers=month(4), paid_on=month(5), health=D("1000.00"))

        page = self.client.get(march.url)

        assert page.context["kept"] == []
        assert page.context["rows"][2]["amount"] == WHOLE
        self.assertContains(page, views.FIGURES_CHANGED)

    def test_changes_kept_for_a_month_no_longer_offered_are_dropped_with_a_notice(self) -> None:
        """March changed in its dialog, then paid in two payments elsewhere, which the step no
        longer offers to change: the address kept from before still says why March's change is
        gone."""
        march = self._dialog(3, amount="2500.00")
        for paid_in in (4, 5):
            ContributionPayment.objects.create(
                seller=self.seller, covers=month(3), paid_on=month(paid_in), health=D("500.00")
            )

        page = self.client.get(march.url)

        assert page.context["kept"] == []
        self.assertContains(page, views.FIGURES_CHANGED)

    def test_changes_kept_for_a_month_no_longer_listed_are_dropped_with_a_notice(self) -> None:
        """A change kept for December, which the step doesn't list, as after the first month moved,
        from a page drawn before: the step still says why it is gone."""
        response = self.client.get(self._kept_url("stale", amount_12="100.00", paid_in_12=f"{YEAR + 1}-01"))

        assert response.context["kept"] == []
        self.assertContains(response, views.FIGURES_CHANGED)

    def test_no_drawn_again_keeps_the_months_changed(self) -> None:
        """March changed in its dialog: the No link of the page it comes back to keeps March's
        change, so choosing No again doesn't lose it."""
        march = self._dialog(3, amount="2500.00")

        page = self.client.get(march.url)

        assert page.context["no_query"] == march.url.split("?", 1)[1]

    def test_a_months_dialog_divides_another_month_below_the_social_ones_as_recorded(self) -> None:
        """March's change, saved with Continue, takes April as shown: its payment keeps its total,
        divided by the band worked out."""
        owed = self._month(4).social
        assert owed is not None
        for number in (3, 4):
            ContributionPayment.objects.create(
                seller=self.seller, covers=month(number), paid_on=month(number + 1), health=D("1000.00")
            )
        revision = self._revision("no")

        march = self._change(3, amount=str(WHOLE))

        self.assertRedirects(
            march,
            self._kept_url(revision, amount_03=f"{WHOLE:.2f}", paid_in_03=f"{YEAR}-04"),
            fetch_redirect_response=False,
        )
        assert self._payments(3)[0].total == WHOLE
        (april,) = self._payments(4)
        assert (april.social, april.funds, april.health) == obligations.split_paid(D("1000.00"), owed, LOWER_AMOUNT)
        assert self._figures()[4] == LOWER_AMOUNT

    def test_a_month_whose_change_is_no_longer_offered_is_refused(self) -> None:
        """Its dialog sent once the month holds several payments, which only its page changes."""
        page = self._step("no")
        for day in (10, 20):
            ContributionPayment.objects.create(
                seller=self.seller, covers=month(3), paid_on=datetime.date(YEAR, 4, day), health=D("1500.00")
            )

        response = self.client.post(
            reverse("joining_zus_month", kwargs={"pk": self.seller.pk, "month": 3}),
            {"revision": page.context["revision"], "amount_03": "100.00", "paid_in_03": f"{YEAR}-04"},
        )

        self.assertContains(response, FIGURES_CHANGED)
        assert sorted(each.total for each in self._payments(3)) == [D("1500.00"), D("1500.00")]
        assert self.seller.joining_zus_answer is None

    def test_a_dialog_drawn_before_another_months_save_is_refused(self) -> None:
        """Two tabs: June emptied in one, then March changed in the other from the page drawn
        before."""
        page = self._step("no")
        self._change(6, amount="")

        response = self.client.post(
            reverse("joining_zus_month", kwargs={"pk": self.seller.pk, "month": 3}),
            {"revision": page.context["revision"], "amount_03": "2500.00", "paid_in_03": f"{YEAR}-04"},
        )

        self.assertContains(response, FIGURES_CHANGED)
        assert self._payments(3)[0].total == WHOLE

    def test_no_answer_is_refused(self) -> None:
        response = self.client.post(self._step_url(), {"revision": self._revision()})

        assert response.context["errors"] == {"paid": "Choose Yes or No."}
        self.assertContains(response, 'id="paid-error"')
        assert not ContributionPayment.objects.exists()


class UnpaidBandTests(PaidToTestCase):
    """A month left unpaid has no DRA filed yet, so its składka zdrowotna follows the band its
    przychód reaches, whatever was entered after Paid to ZUS was saved. June's
    invoice of 80 000 przychód puts June in the middle band."""

    def test_revenue_added_after_moves_it_into_the_higher_band(self) -> None:
        self._change(6, amount="")

        self._issued(6, days="20")

        june = self._month(6)
        assert (june.health, june.dra_total) == (MIDDLE_AMOUNT, SOCIAL_TOTAL + MIDDLE_AMOUNT)
        assert self._schedule().health_monthly is not None
        self.assertContains(self._month_page(6), f'value="{SOCIAL_TOTAL + MIDDLE_AMOUNT}"')
        assert self._status() is joining.Status.DONE

    def test_revenue_deleted_after_moves_it_back_into_the_lower_band(self) -> None:
        invoice = self._issued(6, days="20")
        self._change(6, amount="")
        assert self._month(6).health == MIDDLE_AMOUNT

        invoice.delete()

        june = self._month(6)
        assert (june.health, june.dra_total) == (LOWER_AMOUNT, WHOLE)
        self.assertContains(self._month_page(6), f'value="{WHOLE}"')

    def test_its_page_shows_the_band_and_does_not_say_filed_elsewhere(self) -> None:
        """No DRA was filed for it yet; a month paid in full still says so, its figure from the
        DRA."""
        self._change(6, amount="")

        june = self._month(6)
        assert june.bracket is not None
        response = self._month_page(6)

        self.assertNotContains(response, "Filed elsewhere.")
        self.assertContains(response, f"the {june.bracket.share}% band</div>")
        self.assertContains(
            response, f'Przychód for the band: <span class="money">{money(june.declared_revenue)}</span>'
        )
        may = self._month_page(5)
        self.assertContains(may, "From the DRA")
        self.assertNotContains(may, "Przychód for the band:")

    def test_a_figure_entered_from_its_dra_stands(self) -> None:
        """Filed but not paid: the DRA's figure is what the month declared."""
        self._change(6, amount="")
        self._declare(6, "600.00")

        self._issued(6, days="20")

        assert self._month(6).health == D("600.00")

    def test_paid_later_on_its_page_it_keeps_the_figure_it_was_paid_at(self) -> None:
        """The payment is divided by the składka zdrowotna worked out when it is recorded, which
        becomes the month's DRA figure, as Paid to ZUS records one for a month paid."""
        self._change(6, amount="")
        self._issued(6, days="20")

        self._pay(6, obligations.Kind.SKLADKI, str(SOCIAL_TOTAL + MIDDLE_AMOUNT), datetime.date(YEAR, 7, 14))

        (june,) = self._payments(6)
        assert (june.social, june.funds, june.health) == (INSURANCES, FUNDS, MIDDLE_AMOUNT)
        assert self._figures()[6] == MIDDLE_AMOUNT
        assert self._status() is joining.Status.DONE

    def test_paid_later_on_its_page_at_another_bands_whole_dra_it_takes_that_band(self) -> None:
        """June's składki społeczne and the middle band's składka zdrowotna, its DRA's, though the
        przychód entered so far keeps it in the lowest: that band's is its figure, as Paid to ZUS
        takes it."""
        self._change(6, amount="")

        self._pay(6, obligations.Kind.SKLADKI, str(SOCIAL_TOTAL + MIDDLE_AMOUNT), datetime.date(YEAR, 7, 14))

        (june,) = self._payments(6)
        assert (june.social, june.funds, june.health) == (INSURANCES, FUNDS, MIDDLE_AMOUNT)
        assert self._figures()[6] == MIDDLE_AMOUNT

    def test_part_paid_later_on_its_page_and_the_step_saved_again_keeps_its_split(self) -> None:
        """2 000.00 paid towards June's 2 286.64: divided in proportion to the figure worked out,
        and Continue pressed again under No, June as drawn, takes it as divided rather than as the
        whole DRA."""
        self._change(6, amount="")
        owed = self._month(6).social
        assert owed is not None

        self._pay(6, obligations.Kind.SKLADKI, "2000.00", datetime.date(YEAR, 7, 14))
        saved = self._save("no")

        self.assertRedirects(saved, self._step_url("joining_dras"), fetch_redirect_response=False)
        (june,) = self._payments(6)
        assert (june.social, june.funds, june.health) == obligations.split_paid(D("2000.00"), owed, LOWER_AMOUNT)
        assert self._figures()[6] == LOWER_AMOUNT
        assert self._status() is joining.Status.DONE

    def test_paid_on_its_page_and_marked_unpaid_it_follows_its_band_again(self) -> None:
        """The figure the payment was divided by goes with the payment."""
        self._change(6, amount="")
        self._pay(6, obligations.Kind.SKLADKI, str(WHOLE), datetime.date(YEAR, 7, 14))
        self._mark_unpaid(6)

        self._issued(6, days="20")

        assert not self._payments(6)
        assert self._month(6).health == MIDDLE_AMOUNT

    def test_paid_in_the_step_and_emptied_later_it_follows_its_band_again(self) -> None:
        """Yes records June's payment and the figure it is divided by; June emptied later under
        No takes both off."""
        self._save("yes")
        self._change(6, amount="")

        self._issued(6, days="20")

        assert not self._payments(6)
        assert self._month(6).health == MIDDLE_AMOUNT
        assert self._status() is joining.Status.DONE

    def test_a_figure_entered_from_its_dra_stays_once_its_payment_is_taken_off(self) -> None:
        self._save("yes")
        self._declare(6, "600.00")
        self._change(6, amount="")

        self._issued(6, days="20")

        assert self._month(6).health == D("600.00")

    def test_a_figure_imported_from_its_dra_stays_once_its_payment_is_taken_off(self) -> None:
        self._save("yes")
        dra_import.import_dras(self.seller, kedu(dra(6, health="600.00")))
        self._change(6, amount="")

        self._issued(6, days="20")

        assert self._month(6).health == D("600.00")

    def test_a_filing_recorded_once_kept_here_stays_once_its_payment_is_taken_off(self) -> None:
        """June paid in the step, then the first month moved to June: its filing recorded there
        declares its own figure, which outlives the payment."""
        self._save("yes")
        self.seller.first_month = month(6)
        self.seller.save()
        self.client.post(
            reverse("declaration_record", kwargs={"pk": self.seller.pk, "year": YEAR, "month": 6}),
            {"filed_on": datetime.date(YEAR, 7, 10).isoformat(), "health": "600.00"},
        )
        self._mark_unpaid(6)

        self._issued(6, days="20")

        assert self._month(6).health == D("600.00")

    def test_a_figure_worked_out_for_a_payment_goes_with_it_and_a_filing_day_stays(self) -> None:
        """June's DRA recorded as filed while kept here, its figure cleared once the first month
        moved to July, then June paid in the step: marked unpaid, June keeps its filing day and
        takes the figure worked out now, as a filing recorded without a figure does."""
        self.seller.first_month = month(6)
        self.seller.save()
        self.client.post(
            reverse("declaration_record", kwargs={"pk": self.seller.pk, "year": YEAR, "month": 6}),
            {"filed_on": datetime.date(YEAR, 7, 10).isoformat(), "health": "600.00"},
        )
        self.seller.first_month = month(7)
        self.seller.save()
        self.client.post(reverse("declaration_remove", kwargs={"pk": self.seller.pk, "year": YEAR, "month": 6}))
        self._save("yes")
        assert ContributionDeclaration.objects.get(seller=self.seller, month=month(6)).worked_out

        self._mark_unpaid(6)
        self.seller.first_month = month(6)
        self.seller.save()
        self._issued(6, days="20")

        declaration = ContributionDeclaration.objects.get(seller=self.seller, month=month(6))
        assert (declaration.filed_on, declaration.health) == (datetime.date(YEAR, 7, 10), None)
        june = self._month(6)
        assert june.is_declared
        assert (june.health_declared, june.health) == (None, MIDDLE_AMOUNT)

    def test_a_figure_worked_out_for_a_payment_is_not_exported_once_it_goes(self) -> None:
        """Nothing is left to read as a DRA's figure: the row goes with the payment."""
        self._change(6, amount="")
        self._pay(6, obligations.Kind.SKLADKI, str(WHOLE), datetime.date(YEAR, 7, 14))

        self._mark_unpaid(6)

        assert not ContributionDeclaration.objects.filter(seller=self.seller, month=month(6)).exists()

    def test_before_the_step_is_answered_it_asks_for_its_dras_figure(self) -> None:
        june = self._month(6)

        assert (june.health, june.dra_reason) == (None, obligations.UNDECLARED)


class UnansweredTests(PaidToTestCase):
    """What can't be worked out shows why, and no question."""

    def test_reliefs_not_chosen_show_the_reason_and_refuse_a_save(self) -> None:
        self.seller.reliefs_chosen = False
        self.seller.save()

        response = self._step()
        saved = self.client.post(self._step_url(), {"revision": response.context["revision"], "paid": "yes"})

        self.assertContains(response, obligations.NO_RELIEFS.replace("'", "&#x27;"))
        self.assertNotContains(response, QUESTION)
        self.assertContains(saved, "Not saved: choose your ZUS reliefs on the seller&#x27;s page.")
        assert not ContributionDeclaration.objects.exists()
        self.seller.refresh_from_db()
        assert self.seller.joining_zus_answer is None

    def test_missing_health_bases_show_the_reason(self) -> None:
        HealthContributionYear.objects.filter(year=YEAR).delete()

        response = self._step()

        self.assertContains(response, obligations.NO_BASES.format(year=YEAR))
        self.assertNotContains(response, QUESTION)

    def test_every_figure_entered_needs_no_health_bases(self) -> None:
        HealthContributionYear.objects.filter(year=YEAR).delete()
        self._declare_all()

        response = self._step()

        self.assertContains(response, QUESTION)
        assert [row["amount"] for row in response.context["rows"]] == [SOCIAL_TOTAL + D("500.00")] * 6

    def test_a_start_moved_into_a_paid_month_divides_its_payment_by_the_days_insured(self) -> None:
        """Recorded while March was insured whole, and with no DRA figure: divided again as any other
        such payment is, its total kept."""
        ContributionPayment.objects.create(
            seller=self.seller, covers=month(3), paid_on=month(4), social=D("1000.00"), health=D("500.00")
        )
        self.seller.business_started_on = datetime.date(YEAR, 3, 15)
        self.seller.save()
        owed = self._month(3).social
        assert owed is not None

        self._save("no")

        (march,) = self._payments(3)
        assert (march.social, march.funds, march.health) == obligations.split_paid(D("1500.00"), owed, LOWER_AMOUNT)
        assert march.total == D("1500.00")

    def test_a_month_started_part_way_through_is_answered_for_as_any_other(self) -> None:
        """Started on 15 March without ulga na start: March's składki społeczne are charged for 17
        of its 31 days, and its składka zdrowotna whole."""
        self.seller.business_started_on = datetime.date(YEAR, 3, 15)
        self.seller.ulga_na_start = False
        self.seller.save()

        response = self._step("no")
        self._save("no")

        self.assertContains(response, 'id="amount_03"')
        assert response.context["rows"][0]["amount"] == D("1479.03")
        (march,) = self._payments(3)
        assert (march.social, march.funds, march.health) == (D("904.74"), D("75.94"), LOWER_AMOUNT)
        assert self._status() is joining.Status.DONE


class IntroTests(PaidToTestCase):
    """The info box says to clear the last month only where that can be done."""

    ADVICE = "answer No and clear its amount"

    def test_not_where_the_last_month_holds_several_payments(self) -> None:
        for day in (10, 20):
            ContributionPayment.objects.create(
                seller=self.seller, covers=month(6), paid_on=datetime.date(YEAR, 7, day), health=D("1500.00")
            )

        response = self._step()

        self.assertContains(response, "<p>Compare the amounts and months with your bank statement.</p>")
        self.assertNotContains(response, self.ADVICE)

    def test_not_where_no_month_can_be_answered_for(self) -> None:
        self.seller.reliefs_chosen = False
        self.seller.save()

        self.assertNotContains(self._step(), self.ADVICE)


class StaleTests(PaidToTestCase):
    """Continue on a page drawn before what it shows changed: refused, nothing saved, and the step
    drawn again as it stands."""

    def test_a_figure_entered_on_a_month_page_meanwhile_stays(self) -> None:
        revision = self._revision("yes")
        self._declare(3, "700.00")

        response = self.client.post(self._step_url(), {"revision": revision, "paid": "yes"})

        assert response.status_code == 200
        self.assertContains(response, FIGURES_CHANGED)
        assert not ContributionPayment.objects.exists()
        assert self._figures() == {3: D("700.00")}
        assert response.context["rows"][2]["amount"] == SOCIAL_TOTAL + D("700.00")
        self.assertContains(response, 'aria-current="true">Yes</a>')

    def test_the_figure_worked_out_entered_from_its_dra_meanwhile_refuses_it(self) -> None:
        """The same amount, but now the DRA's, which a change is divided by rather than worked out
        again."""
        self._save("yes")
        page = self._step("no")
        self._declare(3, str(LOWER_AMOUNT))

        response = self.client.post(
            reverse("joining_zus_month", kwargs={"pk": self.seller.pk, "month": 3}),
            {"revision": page.context["revision"], "amount_03": "2500.00", "paid_in_03": f"{YEAR}-04"},
        )

        self.assertContains(response, FIGURES_CHANGED)
        assert self._payments(3)[0].total == WHOLE

    def test_an_entry_added_meanwhile_refuses_it(self) -> None:
        """Its przychód moves March into the middle band the page's figures were worked out
        without."""
        revision = self._revision("yes")
        self._issued(3, days="20")

        response = self.client.post(self._step_url(), {"revision": revision, "paid": "yes"})

        self.assertContains(response, FIGURES_CHANGED)

    def test_continue_pressed_again_after_a_save_goes_through(self) -> None:
        revision = self._revision("yes")
        self.client.post(self._step_url(), {"revision": revision, "paid": "yes"})

        response = self.client.post(self._step_url(), {"revision": revision, "paid": "yes"})

        self.assertRedirects(response, self._step_url("joining_dras"), fetch_redirect_response=False)
        assert ContributionPayment.objects.count() == 6

    def test_a_save_once_the_wizard_is_gone_goes_to_the_dashboard(self) -> None:
        revision = self._revision("yes")
        self.seller.first_month = datetime.date(YEAR - 1, 1, 1)
        self.seller.save()

        response = self.client.post(self._step_url(), {"revision": revision, "paid": "yes"})

        self.assertRedirects(response, reverse("index"), fetch_redirect_response=False)
        assert not ContributionPayment.objects.exists()


class StatusTests(PaidToTestCase):
    def test_not_started_until_answered(self) -> None:
        assert self._status() is joining.Status.NOT_STARTED

    def test_done_once_answered_with_every_figure(self) -> None:
        self._save("yes")

        assert self._status() is joining.Status.DONE
        self.assertContains(self._step(), 'Paid to ZUS<span class="sr-only">, done</span>')

    def test_clear_on_a_month_page_leaves_it_done(self) -> None:
        """June paid, and its figure cleared on its page: June takes the figure its
        payment gives, so the step stays done and the dashboard doesn't offer Joining mid-year."""
        self._save("yes")

        self.client.post(reverse("declaration_remove", kwargs={"pk": self.seller.pk, "year": YEAR, "month": 6}))

        assert self._status() is joining.Status.DONE
        self.assertNotContains(
            self.client.get(self._step_url("joining")), '<span class="chip chip-draft">In progress</span>'
        )

    def test_a_new_first_month_forgets_the_answer_and_keeps_the_records(self) -> None:
        self._save("yes")

        self.client.post(self._step_url("joining_first_month"), {"first_month": f"{YEAR}-08"})

        self.seller.refresh_from_db()
        assert self.seller.joining_zus_answer is None
        assert ContributionPayment.objects.count() == 6
        assert self._status() is joining.Status.NOT_STARTED


class PaidInTests(CallerMixin, PaidToTestCase):
    """The step asks for the month a payment was made in, not its day."""

    def test_a_month_paid_as_shown_names_the_month_paid_in_and_no_day(self) -> None:
        """March's DRA paid in April is shown as paid in April on March's page and in the year's
        ZUS payments, never on the 1st."""
        self._save("yes")

        (march,) = self._payments(3)
        assert march.month_only
        month_page = self._month_page(3)
        self.assertContains(month_page, f'Paid <span class="money">{money(WHOLE)}</span> in April.')
        self.assertNotContains(month_page, "on 1 Apr")
        overview = self._page()
        self.assertContains(overview, '<td class="py-2.5 px-5">April</td>', html=True)
        self.assertNotContains(overview, "1 Apr")

    def test_a_payment_recorded_with_its_day_keeps_it(self) -> None:
        self._declare(4, "600.00")
        self._pay(4, obligations.Kind.SKLADKI, "2000.00", datetime.date(YEAR, 5, 14))

        self._save("yes")

        (april,) = self._payments(4)
        assert not april.month_only
        self.assertContains(self._month_page(4), f'Paid <span class="money">{money(D("2000.00"))}</span> on 14 May.')

    def test_a_day_in_the_month_of_one_brought_over_by_month_is_not_the_last(self) -> None:
        """April paid in May by month and on 14 May: either may have come last, so May is named.
        Paid again on 3 June, the day is known again."""
        self._declare(4, "600.00")
        ContributionPayment.objects.create(
            seller=self.seller, covers=month(4), paid_on=month(5), month_only=True, health=D("1000.00")
        )
        ContributionPayment.objects.create(
            seller=self.seller, covers=month(4), paid_on=datetime.date(YEAR, 5, 14), health=D("1000.00")
        )

        self.assertContains(self._month_page(4), f'Paid <span class="money">{money(D("2000.00"))}</span> in May.')
        april = self._month(4)
        assert (april.contributions_paid_on, april.contributions_month_only) == (month(5), True)

        ContributionPayment.objects.create(
            seller=self.seller, covers=month(4), paid_on=datetime.date(YEAR, 6, 3), health=D("1000.00")
        )

        self.assertContains(self._month_page(4), f'Paid <span class="money">{money(D("3000.00"))}</span> on 3 Jun.')

    def test_a_payment_moved_to_another_month_no_longer_has_a_day(self) -> None:
        self._declare(4, "600.00")
        self._pay(4, obligations.Kind.SKLADKI, "2000.00", datetime.date(YEAR, 5, 14))

        self._change(4, paid_in=f"{YEAR}-06")

        (april,) = self._payments(4)
        assert (april.paid_on, april.month_only) == (month(6), True)
        self.assertContains(self._month_page(4), f'Paid <span class="money">{money(D("2000.00"))}</span> in June.')

    def test_a_month_kept_here_since_names_no_day_either(self) -> None:
        """A first month moved back to January lists March as owed, its payment still the one
        brought over by month."""
        self._save("yes")
        self._declare_all()
        self.seller.first_month = month(1)
        self.seller.save()

        self.assertContains(self._month_page(3), "Paid in April.")

    def test_the_mcp_tools_say_the_day_is_not_known(self) -> None:
        self._declare(4, "600.00")
        self._pay(4, obligations.Kind.SKLADKI, "2000.00", datetime.date(YEAR, 5, 14))
        self._save("yes")
        self.authorise()

        payments = self.found("list_payments", {"seller_id": str(self.seller.id), "year": YEAR})["contributions"]
        march = self.found("get_month", {"seller_id": str(self.seller.id), "year": YEAR, "month": 3})

        assert {each["covers"]: (each["paid_on"], each["month_only"]) for each in payments} == {
            **{month(number).isoformat(): (_next(number).isoformat(), True) for number in EARLIER if number != 4},
            month(4).isoformat(): (datetime.date(YEAR, 5, 14).isoformat(), False),
        }
        skladki = next(each for each in march["obligations"] if each["kind"] == obligations.Kind.SKLADKI)
        assert (skladki["paid_on"], skladki["month_only"]) == (month(4).isoformat(), True)


class HealthCountingTests(PaidToTestCase):
    def test_with_nothing_more_paid_it_is_the_schedules_own(self) -> None:
        self._issued(3)
        self._issued(5, mid="4.2000", days="5")
        built = self._schedule()

        counted = obligations.health_counting(built, {})

        assert counted == {each.date: each.health_worked_out for each in built.months}

    def test_a_payment_taken_away_counts_against_the_band(self) -> None:
        """60 000.50 of przychód by May with 10 000 of social insurances paid in April recorded: taking
        that payment away puts May in the middle band."""
        self._issued(3)
        self._issued(5, mid="4.0001", days="5")
        ContributionPayment.objects.create(seller=self.seller, paid_on=month(4), social=D("10000.00"))
        built = self._schedule()

        counted = obligations.health_counting(built, {month(4): D("-10000.00")})

        assert built.months[4].health_worked_out == LOWER_AMOUNT
        assert counted[month(5)] == MIDDLE_AMOUNT


class SuspendedTests(PaidToTestCase):
    """The business suspended in the months handled elsewhere: one suspended whole owes no składki,
    so it is not asked about."""

    def _months(self) -> list[int]:
        return [row["month"].month for row in self._step().context["rows"]]

    def test_a_month_suspended_whole_is_not_listed(self) -> None:
        self._suspend(month(2), month(4))

        assert self._months() == [1, 4, 5, 6]

    def test_a_month_suspended_in_part_is_listed_with_what_it_owes(self) -> None:
        self._suspend(datetime.date(YEAR, 2, 15), month(4))

        assert self._months() == [1, 2, 4, 5, 6]
        february = self._step().context["rows"][1]
        assert february["amount"] < WHOLE

    def test_yes_records_nothing_for_a_suspended_month_and_is_done(self) -> None:
        self._suspend(month(2), month(4))

        response = self._save("yes")

        assert response.status_code == 302
        assert self._payments(2) == self._payments(3) == []
        assert set(self._figures()) == {1, 4, 5, 6}
        assert self._status() == joining.Status.DONE

    def test_a_payment_recorded_for_a_suspended_month_stays_and_does_not_hold_the_step_up(self) -> None:
        ContributionPayment.objects.create(
            seller=self.seller, covers=month(2), paid_on=datetime.date(YEAR, 3, 20), health=D("300.00")
        )
        self._suspend(month(2), month(4))

        self._save("yes")

        assert self._payments(2)[0].total == D("300.00")
        assert self._status() == joining.Status.DONE

    def test_the_last_month_suspended_is_not_named_as_perhaps_unpaid(self) -> None:
        self._suspend(month(6), month(7))

        response = self._step()

        self.assertContains(response, f"Check what you paid ZUS for January to May {YEAR}.")
        self.assertNotContains(response, "yet, answer No")

    def test_a_suspended_month_is_not_changed_in_a_dialog(self) -> None:
        self._suspend(month(2), month(4))
        page = self._step("no")
        fields = {"revision": page.context["revision"], "amount_02": "100.00", "month_02": f"{YEAR}-03"}

        response = self.client.post(reverse("joining_zus_month", kwargs={"pk": self.seller.pk, "month": 2}), fields)

        self.assertContains(response, FIGURES_CHANGED)

    def test_a_suspension_recorded_meanwhile_refuses_the_save(self) -> None:
        revision = self._revision("yes")
        self._suspend(month(2), month(4))

        response = self.client.post(self._step_url(), {"revision": revision, "paid": "yes"})

        self.assertContains(response, FIGURES_CHANGED)
        assert not ContributionPayment.objects.exists()

    def test_with_every_month_suspended_the_step_is_left_out(self) -> None:
        self._suspend(datetime.date(YEAR - 1, 6, 1), month(7))

        names = [step.name for step in joining.progress(self.seller).steps]

        assert names == ["First month", "Earlier revenue", f"Paid for {YEAR - 1}", "Check DRAs"]
        assert self._step().status_code == 404
        saved = self.client.post(self._step_url(), {"paid": "yes"})
        self.assertRedirects(saved, self._step_url("joining"), fetch_redirect_response=False)

    def test_every_step_with_every_month_suspended_can_be_done(self) -> None:
        self._suspend(datetime.date(YEAR - 1, 1, 1), month(7))
        self.seller.joining_first_month_confirmed = True
        self.seller.joining_revenue_checked = joining.revenue_revision(self.seller)
        self.seller.save()

        assert joining.unfinished(self.seller) is None
        response = self.client.get(self._step_url("joining_done"))
        self.assertNotContains(response, "Składki paid")
        self.assertNotContains(response, "Ryczałt paid")
