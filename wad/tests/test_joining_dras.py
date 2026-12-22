"""The joining mid-year wizard's Check DRAs.

An optional step: a KEDU file exported from ePłatnik is imported on the page, as the Overview's
Import DRAs imports it, and what its DRAs declared is drawn beside what Work Another Day works out
and holds for each month. Nothing of the comparison is stored; an import marks the step done.

The taxpayer has been in business since January of the year before the year under test, on pełne
składki, and joins in July of the year under test.
"""

from __future__ import annotations

import datetime
import decimal
from unittest import mock

from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse

from wad import contributions, dra_import, joining, obligations, turns
from wad.fakes.eplatnik import kedu, settlement
from wad.models import (
    ContributionDeclaration,
    ContributionPayment,
    HealthContributionYear,
    Seller,
    SocialContributionYear,
)
from wad.tests.taxpayer import YEAR
from wad.tests.test_dra_import import dra, suspended_dra
from wad.tests.test_earlier_payments import DECLARED, WHOLE, EarlierTestCase, YearBeforeTestCase
from wad.tests.test_obligations import FUNDS, LOWER_AMOUNT, SOCIAL_TOTAL

D = decimal.Decimal

MARCH = datetime.date(YEAR, 3, 1)
APRIL = datetime.date(YEAR, 4, 1)
DECEMBER_BEFORE = datetime.date(YEAR - 1, 12, 1)

# March's DRA as Work Another Day works it out: its social contributions and the health of its band.
WORKED_OUT = str(SOCIAL_TOTAL + LOWER_AMOUNT)


def rows(differences: tuple[joining.Difference, ...]) -> list[tuple[datetime.date, str, str]]:
    """Each difference as its month, what it compares and why the figures differ."""
    return [(each.month, each.what, each.details) for each in differences]


class DrasTestCase(EarlierTestCase):
    def _step_url(self) -> str:
        return reverse("joining_dras", kwargs={"pk": self.seller.pk})

    def _import(self, xml: bytes):  # noqa: ANN202
        return self.client.post(
            self._step_url(),
            {"import": "1", "file": SimpleUploadedFile("dra.xml", xml, content_type="application/xml")},
        )

    def _skladki_paid(self, covers: datetime.date, total: str) -> None:
        """Record składki paid for a month handled elsewhere, as one transfer, before any DRA figure
        divides it: the import divides it."""
        ContributionPayment.objects.create(
            seller=self.seller,
            covers=covers,
            paid_on=(covers + datetime.timedelta(days=31)).replace(day=20),
            social=D(total),
        )

    def _differences(self, *documents: str) -> tuple[joining.Difference, ...]:
        return joining.differences(dra_import.import_dras(self.seller, kedu(*documents)))


class StepTests(DrasTestCase):
    def test_the_hub_lists_it_as_optional_and_does_not_count_it(self) -> None:
        response = self.client.get(reverse("joining", kwargs={"pk": self.seller.pk}))

        self.assertContains(response, "0 of 5 steps done")
        self.assertContains(
            response,
            f'<a href="{self._step_url()}" class="link text-sm font-semibold text-ink">Check DRAs</a>\n'
            '                    <span class="chip chip-quiet">Optional</span>',
        )
        progress = joining.progress(self.seller)
        assert [step.url_name for step in progress.steps] == [
            "joining_first_month",
            "joining_revenue",
            "joining_year_before",
            "joining_zus",
            "joining_dras",
            "joining_ryczalt",
            "joining_tax_office",
        ]
        assert progress.steps[-3].optional
        assert progress.required == 5

    def test_its_page_says_how_to_export_the_file_and_imports_it_on_the_page(self) -> None:
        response = self.client.get(self._step_url())

        self.assertContains(response, '<h2>Check DRAs</h2><span class="chip chip-quiet">Optional</span>')
        self.assertContains(response, "<p>Compare your DRAs with Work Another Day's figures.</p>")
        self.assertContains(
            response, f"In ePłatnik, open Dokumenty w ZUS, select the DRAs for {YEAR} and choose Eksport."
        )
        self.assertContains(response, '<label for="dras-file" class="form-label">KEDU file</label>')
        self.assertContains(
            response,
            '<button type="submit" name="import" value="1" formenctype="multipart/form-data"'
            ' class="btn btn-secondary">Import</button>',
        )
        self.assertNotContains(response, "<caption")
        # The list of steps beside the card says it is optional rather than not done.
        self.assertContains(response, 'aria-current="step">Check DRAs<span class="sr-only">, optional</span></a>')

    def test_continue_opens_the_next_step_and_stores_nothing(self) -> None:
        """Ryczałt paid."""
        response = self.client.post(self._step_url())

        self.assertRedirects(
            response, reverse("joining_ryczalt", kwargs={"pk": self.seller.pk}), fetch_redirect_response=False
        )
        assert not ContributionDeclaration.objects.exists()

    def test_it_comes_after_paid_to_zus(self) -> None:
        """The step before it, which Back opens."""
        response = self.client.get(self._step_url())

        before = reverse("joining_zus", kwargs={"pk": self.seller.pk})
        self.assertContains(response, f'<a href="{before}" class="btn btn-secondary">Back</a>')

    def test_a_first_month_in_january_leaves_it_out(self) -> None:
        self.seller.first_month = datetime.date(YEAR, 1, 1)
        self.seller.save()

        assert "joining_dras" not in [step.url_name for step in joining.progress(self.seller).steps]
        assert self.client.get(self._step_url()).status_code == 404

    def test_a_seller_the_wizard_does_not_apply_to_does_not_find_it(self) -> None:
        self.seller.first_month = self.seller.business_started_on.replace(day=1)  # ty: ignore[missing-union-attribute]
        self.seller.save()

        assert self.client.get(self._step_url()).status_code == 404


class ImportTests(DrasTestCase):
    def test_it_records_the_dras_and_draws_the_differences_in_the_answer(self) -> None:
        response = self._import(kedu(dra(3, total=str(WHOLE)), dra(9)))

        assert response.status_code == 200
        self.assertContains(
            response,
            '<p class="mt-3 notice notice-success">Recorded 1 DRA. '
            "Left out 1 DRA for other months or replaced by a correction.</p>",
        )
        self.assertContains(response, '<caption class="sr-only">Differences</caption>')
        self.assertContains(response, '<th class="label text-right py-3 px-3">Your DRA</th>')
        self.assertContains(response, f"March {YEAR}")
        self.assertContains(response, joining.BAND_DIFFERS)
        assert rows(response.context["differences"]) == [
            (MARCH, "Składka zdrowotna", joining.BAND_DIFFERS),
            (MARCH, "Społeczne + FP + FS", ""),
            (MARCH, "Paid", "No payment recorded. Check Paid to ZUS."),
        ]
        assert ContributionDeclaration.objects.get().health == DECLARED

    def test_a_figure_not_held_here_is_drawn_as_a_dash(self) -> None:
        """March's payment, not recorded: its row says why in place of an amount."""
        response = self._import(kedu(dra(3, total=str(WHOLE))))

        self.assertContains(
            response,
            '<td class="py-3 px-3 text-right"><span class="text-subtle">&mdash;</span></td>',
            count=1,
        )

    def test_an_import_marks_the_step_done_and_leaves_the_count_of_required_steps(self) -> None:
        """The hub shows Done in place of Optional, as the list of steps beside the
        step's page does at once, and counts only the required steps."""
        response = self._import(kedu(dra(3, total=str(WHOLE))))

        self.assertContains(response, 'aria-current="step">Check DRAs<span class="sr-only">, done</span></a>')
        hub = self.client.get(reverse("joining", kwargs={"pk": self.seller.pk}))
        self.assertContains(
            hub,
            f'<a href="{self._step_url()}" class="link text-sm font-semibold text-ink">Check DRAs</a>\n'
            '                    <span class="chip chip-paid">Done</span>',
        )
        self.assertContains(hub, "0 of 5 steps done")
        self.seller.refresh_from_db()
        step = next(each for each in joining.progress(self.seller).steps if each.url_name == "joining_dras")
        assert (step.done, step.optional) == (True, True)
        assert joining.unfinished(self.seller) is not None

    def test_the_differences_are_kept_in_the_tab(self) -> None:
        """Drawn by an import, they replace what the tab keeps (static/js/kept-differences.js); the
        step drawn again shows what it keeps; a file refused leaves it unshown."""
        slot = f'data-unmarked data-keeps="{self.seller.pk}:dras"'

        imported = self._import(kedu(dra(3, total=str(WHOLE))))
        drawn = self.client.get(self._step_url())
        refused = self._import(kedu(dra(3, nip="1234563218")))

        self.assertContains(imported, f'<div {slot} data-kept="new">')
        self.assertContains(drawn, f'<div {slot} data-kept="shown"></div>', html=True)
        self.assertContains(refused, f"<div {slot}></div>", html=True)
        for response in (imported, drawn, refused):
            self.assertContains(response, "js/kept-differences.")

    def test_a_refused_file_says_why_under_its_row(self) -> None:
        response = self._import(kedu(dra(3, nip="1234563218")))

        self.assertContains(
            response,
            '<p class="mt-3 notice notice-error">Not imported: the file is for NIP 1234563218, '
            f"not yours ({self.seller.nip}).</p>",
        )
        self.assertNotContains(response, "<caption")
        assert not ContributionDeclaration.objects.exists()
        self.seller.refresh_from_db()
        assert not self.seller.joining_dras_checked

    def test_no_file_is_refused(self) -> None:
        response = self.client.post(self._step_url(), {"import": "1"})

        self.assertContains(response, '<p class="mt-3 notice notice-error">Not imported: choose a file.</p>')

    def test_a_file_too_large_is_refused(self) -> None:
        response = self._import(b" " * (2 * 1024 * 1024 + 1))

        self.assertContains(response, "Not imported: choose a file under 2 MB.")


class DifferencesTests(DrasTestCase):
    def test_a_dra_agreeing_with_every_figure(self) -> None:
        self._skladki_paid(MARCH, WORKED_OUT)

        differences = self._differences(dra(3, health=str(LOWER_AMOUNT), total=WORKED_OUT))

        assert rows(differences) == [
            (MARCH, "Składka zdrowotna", ""),
            (MARCH, "Społeczne + FP + FS", ""),
            (MARCH, "Paid", ""),
        ]
        assert [(each.theirs, each.ours) for each in differences] == [
            (LOWER_AMOUNT, LOWER_AMOUNT),
            (SOCIAL_TOTAL, SOCIAL_TOTAL),
            (D(WORKED_OUT), D(WORKED_OUT)),
        ]

    def test_another_health_band(self) -> None:
        (health,) = self._differences(dra(3, health="830.58"))

        assert (health.what, health.theirs, health.ours) == ("Składka zdrowotna", D("830.58"), LOWER_AMOUNT)
        assert health.details == "The DRA uses a different przychód band. Check Earlier revenue."

    def test_a_dra_without_fp_and_fs_names_the_pesel(self) -> None:
        """Past 55 or 60 none are owed, which only the PESEL says."""
        total = str(SOCIAL_TOTAL - FUNDS + LOWER_AMOUNT)

        _, social, _ = self._differences(dra(3, health=str(LOWER_AMOUNT), total=total))
        assert social.details.startswith("Check the PESEL,")

        self.seller.pesel = "60031400028"
        self.seller.save()
        _, social, _ = self._differences(dra(3, health=str(LOWER_AMOUNT), total=total))
        assert (social.ours, social.details) == (SOCIAL_TOTAL - FUNDS, "")

    def test_a_month_beside_a_job_agrees_without_social_contributions(self) -> None:
        self.seller.insured_elsewhere = "job"
        self.seller.insured_elsewhere_from = datetime.date(YEAR - 1, 1, 1)
        self.seller.save()

        _, social, _ = self._differences(dra(3, health=str(LOWER_AMOUNT), total=str(LOWER_AMOUNT)))

        assert (social.theirs, social.ours, social.details) == (0, 0, "")

    def test_other_social_contributions(self) -> None:
        _, social, _ = self._differences(dra(3, health=str(LOWER_AMOUNT), total=str(D("1500.00") + LOWER_AMOUNT)))

        assert (social.what, social.theirs, social.ours) == ("Społeczne + FP + FS", D("1500.00"), SOCIAL_TOTAL)
        assert (
            social.details
            == "Check the PESEL, ZUS reliefs, chorobowe, any job or pension and any suspension on the seller's page, "
            "and wakacje on the month's page."
        )

    def test_paid_against_the_dras_total(self) -> None:
        self._skladki_paid(MARCH, "2000.00")

        *_, paid = self._differences(dra(3, total=str(WHOLE)))

        assert (paid.what, paid.theirs, paid.ours) == ("Paid", WHOLE, D("2000.00"))
        assert paid.details == "The amount paid differs from the DRA's total. Check Paid to ZUS."
        # The import divided the payment by the DRA's figure, keeping what was paid.
        assert ContributionPayment.objects.get().total == D("2000.00")

    def test_several_payments_in_the_month(self) -> None:
        for paid_on in (datetime.date(YEAR, 4, 15), datetime.date(YEAR, 4, 20)):
            ContributionPayment.objects.create(
                seller=self.seller, covers=MARCH, paid_on=paid_on, social=D("900.00"), health=D("100.00")
            )

        *_, paid = self._differences(dra(3, total=str(WHOLE)))

        assert (paid.theirs, paid.ours) == (WHOLE, D("2000.00"))
        assert paid.details == "Paid in several transfers that don't add up to the DRA's total. Check Paid to ZUS."

    def test_no_payment_recorded_is_listed_as_none(self) -> None:
        """March's DRA states a total, and nothing is recorded as paid for March: no figure here,
        which is not a zero."""
        *_, paid = self._differences(dra(3, total=str(WHOLE)))

        assert (paid.what, paid.theirs, paid.ours) == ("Paid", WHOLE, None)
        assert paid.details == "No payment recorded. Check Paid to ZUS."

    def test_no_social_or_paid_row_without_a_total(self) -> None:
        self._skladki_paid(APRIL, "2000.00")

        assert [each.what for each in self._differences(dra(3, total=str(WHOLE)), dra(4))] == [
            "Składka zdrowotna",
            "Społeczne + FP + FS",
            "Paid",
            "Składka zdrowotna",
        ]

    def test_social_contributions_not_worked_out_say_why(self) -> None:
        """Without the year's wages, the DRA's składki społeczne have nothing to set against them."""
        SocialContributionYear.objects.filter(year=YEAR).delete()

        _, social, _ = self._differences(dra(3, health=str(DECLARED), total=str(WHOLE)))

        assert (social.what, social.theirs, social.ours) == ("Społeczne + FP + FS", SOCIAL_TOTAL, None)
        assert social.details == f"No contribution bases for {YEAR} yet."

    def test_a_health_contribution_not_worked_out_says_why(self) -> None:
        HealthContributionYear.objects.filter(year=YEAR).delete()

        (health,) = self._differences(dra(3, health=str(LOWER_AMOUNT)))

        assert (health.what, health.theirs, health.ours) == ("Składka zdrowotna", LOWER_AMOUNT, None)
        assert health.details == f"No contribution bases for {YEAR} yet."

    def test_the_month_the_business_started_mid_month(self) -> None:
        """15 of March's 31 days are insured: 533.84 + 218.79 + 45.67 and FP and FS of 67.00."""
        self.seller.business_started_on = datetime.date(YEAR, 3, 17)
        self.seller.save()

        self._skladki_paid(MARCH, "1363.65")

        differences = self._differences(dra(3, health=str(LOWER_AMOUNT), total="1363.65"))

        assert [(each.what, each.ours, each.details) for each in differences] == [
            ("Składka zdrowotna", LOWER_AMOUNT, ""),
            ("Społeczne + FP + FS", D("865.30"), ""),
            ("Paid", D("1363.65"), ""),
        ]

    def test_aprils_settlement_against_what_was_paid_on_it(self) -> None:
        """Its total holds what the settlement is to pay, which April's own payment leaves out."""
        ContributionPayment.objects.create(
            seller=self.seller, settles_year=YEAR - 1, paid_on=datetime.date(YEAR, 5, 20), health=D("1000.00")
        )
        self._skladki_paid(APRIL, str(WHOLE))

        april = dra(4, total=str(WHOLE + D("1234.56")), settles=settlement("1234.56", year=YEAR - 1))
        differences = self._differences(april)

        assert rows(differences) == [
            (APRIL, "Składka zdrowotna", joining.BAND_DIFFERS),
            (APRIL, "Społeczne + FP + FS", ""),
            (APRIL, "Paid", ""),
            (APRIL, "Rozliczenie", f"The amount paid differs from the DRA's rozliczenie. Check Paid for {YEAR - 1}."),
        ]
        assert (differences[-1].theirs, differences[-1].ours) == (D("1234.56"), D("1000.00"))

    def test_a_settlement_with_no_payment_recorded_is_listed_as_none(self) -> None:
        april = dra(4, total=str(WHOLE + D("1234.56")), settles=settlement("1234.56", year=YEAR - 1))

        *_, settled = self._differences(april)

        assert (settled.what, settled.theirs, settled.ours) == ("Rozliczenie", D("1234.56"), None)
        assert settled.details == f"No payment recorded. Check Paid for {YEAR - 1}."

    def test_a_settlement_ending_in_a_refund_agrees_with_nothing_paid(self) -> None:
        april = dra(4, total=str(WHOLE), settles=settlement(refund="200.00", year=YEAR - 1))

        *_, settled = self._differences(april)

        assert (settled.what, settled.theirs, settled.ours, settled.details) == ("Rozliczenie", 0, 0, "")

    def test_a_dra_with_no_ryczalt_figure_compares_only_what_was_paid(self) -> None:
        self._skladki_paid(MARCH, str(WHOLE))

        assert rows(self._differences(dra(3, ryczalt=False, total=str(WHOLE)))) == [(MARCH, "Paid", "")]


class DecemberDifferencesTests(YearBeforeTestCase, DrasTestCase):
    def test_december_of_the_year_before_compares_its_social_contributions_and_what_was_paid(self) -> None:
        """Its revenue is not kept here, so its health band is not worked out."""
        owed = contributions.social(self.seller, YEAR - 1, 12)
        assert owed is not None
        self._december("2000.00")

        differences = self._differences(dra(12, year=YEAR - 1, total=str(owed.total + DECLARED)))

        assert rows(differences) == [
            (DECEMBER_BEFORE, "Społeczne + FP + FS", ""),
            (DECEMBER_BEFORE, "Paid", f"The amount paid differs from the DRA's total. Check Paid for {YEAR - 1}."),
        ]
        assert (differences[-1].theirs, differences[-1].ours) == (owed.total + DECLARED, D("2000.00"))

    def test_december_under_wakacje_skladkowe_owed_no_social_contributions(self) -> None:
        """Recorded on its Overview as health alone, and its DRA declares health alone: they agree."""
        self.client.post(
            reverse("december_record", kwargs={"pk": self.seller.pk, "year": YEAR - 1}),
            {"paid_on": datetime.date(YEAR, 1, 20).isoformat(), "amount": str(DECLARED), "holiday": "1"},
        )

        differences = self._differences(dra(12, year=YEAR - 1, total=str(DECLARED)))

        assert rows(differences) == [
            (DECEMBER_BEFORE, "Społeczne + FP + FS", ""),
            (DECEMBER_BEFORE, "Paid", ""),
        ]
        assert (differences[0].theirs, differences[0].ours) == (0, 0)

    def test_a_december_part_payment_rounding_to_health_alone_still_owed_social_contributions(self) -> None:
        """Only wakacje składkowe recorded with the payment says December owed none."""
        owed = contributions.social(self.seller, YEAR - 1, 12)
        assert owed is not None
        self._december("0.01", health="2000.00")

        social, _ = self._differences(dra(12, health="2000.00", year=YEAR - 1, total=str(owed.total + D("2000.00"))))

        # Split as health alone before the import and after it.
        payment = ContributionPayment.objects.get()
        assert (payment.social, payment.funds, payment.health) == (0, 0, D("0.01"))
        assert (social.what, social.theirs, social.ours, social.details) == (
            "Społeczne + FP + FS",
            owed.total,
            owed.total,
            "",
        )

    def test_december_under_wakacje_skladkowe_with_no_bases_owed_no_social_contributions(self) -> None:
        self.client.post(
            reverse("december_record", kwargs={"pk": self.seller.pk, "year": YEAR - 1}),
            {"paid_on": datetime.date(YEAR, 1, 20).isoformat(), "amount": str(DECLARED), "holiday": "1"},
        )
        SocialContributionYear.objects.filter(year=YEAR - 1).delete()

        differences = self._differences(dra(12, year=YEAR - 1, total=str(DECLARED)))

        assert rows(differences) == [
            (DECEMBER_BEFORE, "Społeczne + FP + FS", ""),
            (DECEMBER_BEFORE, "Paid", ""),
        ]
        assert (differences[0].theirs, differences[0].ours) == (0, 0)

    def test_december_social_contributions_that_differ_point_to_its_overview(self) -> None:
        social, _ = self._differences(dra(12, year=YEAR - 1, total=str(DECLARED)))

        assert social.details == (
            "Check the PESEL, ZUS reliefs, chorobowe, any job or pension and any suspension on the seller's page, "
            f"and wakacje on the {YEAR - 1} Overview."
        )

    def test_december_with_no_payment_recorded_points_to_paid_for_the_year_before(self) -> None:
        _, paid = self._differences(dra(12, year=YEAR - 1, total=str(DECLARED)))

        assert (paid.what, paid.theirs, paid.ours) == ("Paid", DECLARED, None)
        assert paid.details == f"No payment recorded. Check Paid for {YEAR - 1}."

    def test_december_the_business_started_mid_month(self) -> None:
        """15 of December's 31 days are insured."""
        self.seller.business_started_on = datetime.date(YEAR - 1, 12, 17)
        self.seller.save()

        social, _ = self._differences(dra(12, year=YEAR - 1, total=str(DECLARED)))

        assert social.ours == D("865.30")

    def test_december_social_contributions_not_worked_out_say_why(self) -> None:
        SocialContributionYear.objects.filter(year=YEAR - 1).delete()

        social, _ = self._differences(dra(12, year=YEAR - 1, total=str(DECLARED)))

        assert (social.what, social.ours) == ("Społeczne + FP + FS", None)
        assert social.details == f"No contribution bases for {YEAR - 1} yet."


class ImportedSellerTests(DrasTestCase):
    def test_the_comparison_reads_the_first_month_the_import_read(self) -> None:
        """Moved from July to October while the file was read: August was recorded as a month
        handled elsewhere, and is compared as one."""
        read = turns.read

        def moved(*given: object) -> list[dra_import.Filed]:
            Seller.objects.filter(pk=self.seller.pk).update(first_month=datetime.date(YEAR, 10, 1))
            return read(*given)  # ty: ignore[invalid-argument-type]

        with mock.patch.object(turns, "read", moved):
            response = self._import(kedu(dra(8, total=str(WHOLE))))

        assert rows(response.context["differences"]) == [
            (datetime.date(YEAR, 8, 1), "Składka zdrowotna", joining.BAND_DIFFERS),
            (datetime.date(YEAR, 8, 1), "Społeczne + FP + FS", ""),
            (datetime.date(YEAR, 8, 1), "Paid", "No payment recorded. Check Paid to ZUS."),
        ]


class SuspendedTests(YearBeforeTestCase, DrasTestCase):
    """DRAs of months the business was suspended all through, which owe no składki."""

    def _suspend_april(self) -> None:
        self._suspend(APRIL, datetime.date(YEAR, 5, 1))

    def test_an_april_with_only_the_settlement_agrees(self) -> None:
        self._suspend_april()
        ContributionPayment.objects.create(
            seller=self.seller, settles_year=YEAR - 1, paid_on=datetime.date(YEAR, 5, 20), health=D("1234.56")
        )

        differences = self._differences(suspended_dra(4, total="1234.56", settles=settlement("1234.56", year=YEAR - 1)))

        assert rows(differences) == [(APRIL, "Rozliczenie", "")]

    def test_a_dra_declaring_skladki_names_the_suspension_alone(self) -> None:
        self._suspend_april()

        differences = self._differences(dra(4, health=str(LOWER_AMOUNT), total=WORKED_OUT))

        assert rows(differences) == [
            (APRIL, "Składka zdrowotna", joining.SUSPENDED),
            (APRIL, "Społeczne + FP + FS", joining.SUSPENDED),
            (APRIL, "Paid", joining.SUSPENDED),
        ]
        assert [each.ours for each in differences] == [0, 0, None]
        assert obligations.schedule(self.seller, YEAR, set()).months[3].health == 0

    def test_a_payment_beside_a_dra_of_nothing_names_the_suspension(self) -> None:
        self._skladki_paid(APRIL, "300.00")
        self._suspend_april()

        (paid,) = self._differences(suspended_dra(4, total="0.00"))

        assert (paid.what, paid.theirs, paid.ours, paid.details) == ("Paid", 0, D("300.00"), joining.SUSPENDED)

    def test_december_of_the_year_before(self) -> None:
        self._suspend(DECEMBER_BEFORE, datetime.date(YEAR, 2, 1))

        nothing = self._differences(suspended_dra(12, year=YEAR - 1, total="0.00"))
        declared = self._differences(dra(12, year=YEAR - 1, health=str(LOWER_AMOUNT), total=WORKED_OUT))

        assert nothing == ()
        assert rows(declared) == [
            (DECEMBER_BEFORE, "Społeczne + FP + FS", joining.SUSPENDED),
            (DECEMBER_BEFORE, "Paid", joining.SUSPENDED),
        ]

    def test_a_settlement_of_a_year_suspended_whole_names_the_suspension(self) -> None:
        """Its step is left out, so nothing there can be checked."""
        self._suspend(datetime.date(YEAR - 1, 1, 1), datetime.date(YEAR, 1, 1))

        *_, settled = self._differences(
            dra(4, health=str(LOWER_AMOUNT), total="3000.00", settles=settlement("1234.56", year=YEAR - 1))
        )

        assert (settled.what, settled.ours, settled.details) == ("Rozliczenie", None, joining.SUSPENDED_YEAR)
