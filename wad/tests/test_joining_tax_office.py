"""Joining mid-year's Check e-Urząd Skarbowy.

An optional step: the XLSX file of "Szczegóły transakcji PPE" that e-Urząd Skarbowy exports is
imported on the page, and each earlier month's Ryczałt and Wpłata are drawn beside Work Another
Day's figures. The tax office's figures are kept: Ryczałt paid's total becomes each month's one
Wpłata, nothing where the file holds its Ryczałt with no Wpłata, or its ryczałt worked out where the
file has no row for it or several Wpłata. Nothing of the file is stored.

The taxpayer of Ryczałt paid's tests: in business since January of the year before the year under
test, billing at 12%, joining in July of the year under test, with an invoice in March and in May,
4 800 zł of ryczałt each.
"""

from __future__ import annotations

import datetime
import decimal

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.forms.models import model_to_dict
from django.urls import reverse

from wad import joining, views
from wad.fakes.ppe import Row, payment, ryczalt
from wad.models import ContributionPayment, RegisterEntry, Seller, TaxPayment
from wad.templatetags.money import money
from wad.tests.clock import today_is
from wad.tests.pages import refused
from wad.tests.taxpayer import YEAR
from wad.tests.test_joining_ryczalt import MONTHLY, NOT_NEEDED, RyczaltTestCase
from wad.tests.test_ppe_import import xlsx

D = decimal.Decimal

MARCH = datetime.date(YEAR, 3, 1)
MAY = datetime.date(YEAR, 5, 1)


def rows(differences: tuple[joining.Difference, ...]) -> list[tuple[datetime.date, str, D, D | None, str]]:
    """Each difference as its month, what it compares, both figures and why they differ."""
    return [(each.month, each.what, each.theirs, each.ours, each.details) for each in differences]


class TaxOfficeTestCase(RyczaltTestCase):
    def _import(self, content: bytes):  # noqa: ANN202
        return self.client.post(
            self._url("joining_tax_office"),
            {"import": "1", "file": SimpleUploadedFile("ppe.xlsx", content)},
        )


class StepTests(TaxOfficeTestCase):
    def test_the_hub_lists_it_last_as_optional_and_does_not_count_it(self) -> None:
        response = self._hub()

        self.assertContains(response, "0 of 5 steps done")
        self.assertContains(
            response,
            f'<a href="{self._url("joining_tax_office")}" class="link text-sm font-semibold text-ink">'
            "Check e-Urząd Skarbowy</a>\n"
            '                    <span class="chip chip-quiet">Optional</span>',
        )
        progress = joining.progress(self.seller)
        assert progress.steps[-1].url_name == "joining_tax_office"
        assert progress.steps[-1].optional
        assert progress.required == 5

    def test_its_page_says_how_to_export_the_file_and_imports_it_on_the_page(self) -> None:
        response = self.client.get(self._url("joining_tax_office"))

        self.assertContains(response, '<h2>Check e-Urząd Skarbowy</h2><span class="chip chip-quiet">Optional</span>')
        self.assertContains(response, "<p>Compare the tax office's figures with Work Another Day's.</p>")
        self.assertContains(
            response, "In e-Urząd Skarbowy, open Rozliczenia, then Szczegóły transakcji PPE under Konto osobiste."
        )
        self.assertContains(response, "Ryczałt paid is then set to the payments the tax office received.")
        self.assertContains(response, '<label for="ppe-file" class="form-label">XLSX file</label>')
        self.assertContains(
            response,
            '<button type="submit" name="import" value="1" formenctype="multipart/form-data"'
            ' class="btn btn-secondary">Import</button>',
        )
        self.assertNotContains(response, "<caption")
        before = self._url("joining_ryczalt")
        self.assertContains(response, f'<a href="{before}" class="btn btn-secondary">Back</a>')

    def test_continue_opens_the_done_page_and_stores_nothing(self) -> None:
        """The last step."""
        response = self.client.post(self._url("joining_tax_office"))

        self.assertRedirects(response, self._url("joining_done"), fetch_redirect_response=False)
        assert self._stored() is None

    def test_a_first_month_in_january_leaves_it_out(self) -> None:
        self.seller.first_month = datetime.date(YEAR, 1, 1)
        self.seller.save()

        assert "joining_tax_office" not in [step.url_name for step in joining.progress(self.seller).steps]
        assert self.client.get(self._url("joining_tax_office")).status_code == 404

    def test_another_users_seller_finds_it_not(self) -> None:
        """Neither its page nor its import, which reads no file of it."""
        self.client.force_login(User.objects.create_user(username="stranger"))

        assert self.client.get(self._url("joining_tax_office")).status_code == 404
        assert self._import(xlsx(payment(3, YEAR, "4800"))).status_code == 404
        assert self._stored() is None


class TwoRatesTests(TaxOfficeTestCase):
    """Not needed while the year holds two rates, as Ryczałt paid isn't: it checks the ryczałt and
    the total paid, which only the PIT-28 reads."""

    def setUp(self) -> None:
        super().setUp()

        self._second_rate()

    def test_the_hub_greys_it_with_why_and_its_page_is_not_found(self) -> None:
        response = self._hub()

        self.assertContains(
            response,
            '<div class="text-sm font-semibold text-subtle">'
            '<span role="link" aria-disabled="true">Check e-Urząd Skarbowy</span>'
            f'<span class="reason font-normal">{NOT_NEEDED}</span></div>',
        )
        # Earlier revenue is in progress, the entry at the other rate dated in the months handled
        # elsewhere not checked yet.
        self.assertContains(response, "0 of 4 steps done")
        assert joining.progress(self.seller).steps[-1].skipped
        assert self.client.get(self._url("joining_tax_office")).status_code == 404

    def test_an_import_sent_from_a_page_drawn_before_goes_to_the_hub(self) -> None:
        response = self._import(xlsx(payment(3, YEAR, "4800")))

        refused(response, to=self._url("joining"))
        self.assertContains(self._hub(), f"Not saved: {YEAR} now has two ryczałt rates.")
        assert self._stored() is None


class ImportTests(TaxOfficeTestCase):
    def test_the_differences_are_kept_in_the_tab(self) -> None:
        """Drawn by an import, they replace what the tab keeps (static/js/kept-differences.js), and
        the step drawn again shows what it keeps."""
        slot = f'data-unmarked data-keeps="{self.seller.pk}:tax-office"'

        imported = self._import(xlsx(ryczalt(3, YEAR, "4800"), payment(3, YEAR, "4800")))
        drawn = self.client.get(self._url("joining_tax_office"))

        self.assertContains(imported, f'<div {slot} data-kept="new">')
        self.assertContains(drawn, f'<div {slot} data-kept="shown"></div>', html=True)
        self.assertContains(drawn, "js/kept-differences.")

    def test_the_total_becomes_what_the_tax_office_received_and_the_differences_are_drawn(self) -> None:
        """March paid as worked out, May short: the total is the two payments, and Ryczałt paid is
        done. Each month with rows in the file has its Ryczałt and its Wpłata compared."""
        response = self._import(
            xlsx(ryczalt(3, YEAR, "4800"), payment(3, YEAR, "4800"), ryczalt(5, YEAR, "4500"), payment(5, YEAR, "4500"))
        )

        assert response.status_code == 200
        assert self._stored() == D("9300.00")
        assert self._status() is joining.Status.DONE
        self.assertContains(
            response, f'<p class="mt-3 notice notice-success">Ryczałt paid set to {money(D("9300"))}.</p>'
        )
        assert rows(response.context["differences"]) == [
            (MARCH, "Ryczałt", D("4800.00"), MONTHLY, ""),
            (MARCH, "Paid", D("4800.00"), MONTHLY, ""),
            (MAY, "Ryczałt", D("4500.00"), MONTHLY, joining.RYCZALT_DIFFERS),
            (MAY, "Paid", D("4500.00"), MONTHLY, joining.TAX_PAID_DIFFERS),
        ]
        self.assertContains(response, '<caption class="sr-only">Differences</caption>')
        self.assertContains(response, '<th class="label text-right py-3 px-3">Tax office</th>')
        # The list of steps beside the card shows Ryczałt paid done.
        self.assertContains(response, 'Ryczałt paid<span class="sr-only">, done</span>')

    def test_a_month_missing_from_the_file_keeps_its_worked_out_ryczalt(self) -> None:
        """The export may not reach back: May, with nothing in the file, is counted at the ryczałt
        worked out and named. Months owing nothing aren't named."""
        response = self._import(xlsx(payment(3, YEAR, "4000")))

        assert self._stored() == D("4000") + MONTHLY
        self.assertContains(
            response,
            f"Ryczałt paid set to {money(D('4000') + MONTHLY)}. Nothing in the file for May {YEAR}: counted at"
            " the ryczałt worked out here.</p>",
        )
        assert rows(response.context["differences"]) == [
            (MARCH, "Paid", D("4000.00"), MONTHLY, joining.TAX_PAID_DIFFERS)
        ]

    def test_a_month_whose_ryczalt_is_in_the_file_with_no_payment_is_counted_as_not_paid(self) -> None:
        """The export reaches back to March, holding its Ryczałt, and has no Wpłata for it: March
        counts nothing and is named as not paid. May, with nothing in the file, keeps its ryczałt
        worked out."""
        response = self._import(xlsx(ryczalt(3, YEAR, "4800")))

        assert self._stored() == MONTHLY
        self.assertContains(
            response,
            f"Ryczałt paid set to {money(MONTHLY)}. No payment in the file for March {YEAR}: counted as not paid."
            f" Nothing in the file for May {YEAR}: counted at the ryczałt worked out here.</p>",
        )
        assert rows(response.context["differences"]) == [(MARCH, "Ryczałt", MONTHLY, MONTHLY, "")]

    def test_a_month_with_several_payments_is_named_and_left_at_its_worked_out_ryczalt(self) -> None:
        """One figure can't be told from two transfers: May is counted at its ryczałt worked out, and
        its payments' sum compared with it."""
        response = self._import(xlsx(payment(3, YEAR, "4800"), payment(5, YEAR, "2000"), payment(5, YEAR, "2500")))

        assert self._stored() == 2 * MONTHLY
        self.assertContains(response, f"Several payments for May {YEAR}: counted at the ryczałt worked out here.")
        assert rows(response.context["differences"])[-1] == (
            MAY,
            "Paid",
            D("4500.00"),
            MONTHLY,
            joining.SEVERAL_TAX_PAYMENTS,
        )

    def test_a_month_paid_on_its_page_is_left_out_of_the_total_and_compared_with_that_payment(self) -> None:
        self._paid_on_page(3, "4750.00")

        response = self._import(xlsx(payment(3, YEAR, "4800"), payment(5, YEAR, "4800")))

        assert self._stored() == MONTHLY
        assert rows(response.context["differences"])[0] == (
            MARCH,
            "Paid",
            D("4800.00"),
            D("4750.00"),
            joining.PAGE_PAID_DIFFERS,
        )
        assert TaxPayment.objects.get(seller=self.seller).amount == D("4750.00")

    def test_an_import_marks_the_step_done_and_leaves_the_count_of_required_steps(self) -> None:
        """The hub shows Done in place of Optional, as the list of steps beside the
        step's page does at once. Ryczałt paid is done by the import too, and counted."""
        response = self._import(xlsx(payment(3, YEAR, "4800"), payment(5, YEAR, "4800")))

        self.assertContains(
            response, 'aria-current="step">Check e-Urząd Skarbowy<span class="sr-only">, done</span></a>'
        )
        hub = self._hub()
        self.assertContains(
            hub,
            f'<a href="{self._url("joining_tax_office")}" class="link text-sm font-semibold text-ink">'
            "Check e-Urząd Skarbowy</a>\n"
            '                    <span class="chip chip-paid">Done</span>',
        )
        self.assertContains(hub, "1 of 5 steps done")

    def test_a_total_worked_out_in_whole_zlote_stays_done_once_read_back(self) -> None:
        """Ryczałt and no Wpłata for both months: the total, counted as nothing paid, is worked out
        without grosze and read back with them, and the hub, drawn afresh, still shows it done."""
        self._import(xlsx(ryczalt(3, YEAR, "4800"), ryczalt(5, YEAR, "4800")))

        assert self._stored() == D("0.00")
        self.assertContains(self._hub(), '<span class="chip chip-paid">Done</span>', count=2)
        assert joining.progress(self.seller).steps[-1].done

    def test_another_total_saved_in_ryczalt_paid_leaves_it_not_done(self) -> None:
        """The total is no longer the one the tax office's file set."""
        self._import(xlsx(payment(3, YEAR, "4800"), payment(5, YEAR, "4800")))

        self._save(paid="no", total_paid="1000")

        self.seller.refresh_from_db()
        assert not joining.progress(self.seller).steps[-1].done
        self.assertContains(self._hub(), '<span class="chip chip-quiet">Optional</span>', count=2)

    def test_it_replaces_a_total_entered_in_ryczalt_paid_whose_save_from_before_is_refused(self) -> None:
        """The tax office's figures are kept. A Ryczałt paid page drawn before the import showed
        another total, so its save is refused."""
        self._save(paid="no", total_paid="1000")
        revision = self._revision()

        self._import(xlsx(payment(3, YEAR, "4800"), payment(5, YEAR, "4800")))

        assert self._stored() == 2 * MONTHLY
        response = self.client.post(self._url(), {"revision": revision, "paid": "no", "total_paid": "1000"})
        self.assertContains(response, views.RYCZALT_CHANGED)
        assert self._stored() == 2 * MONTHLY

    def test_rows_of_other_months_are_passed_over(self) -> None:
        """July is kept here, and the year before is no month handled elsewhere."""
        response = self._import(xlsx(payment(3, YEAR, "4800"), payment(7, YEAR, "999"), payment(12, YEAR - 1, "1")))

        assert self._stored() == 2 * MONTHLY
        assert [each.month for each in response.context["differences"]] == [MARCH]

    def test_the_status_of_a_row_not_counted_is_not_read(self) -> None:
        """A Wpłata not booked yet for a month kept here, or for another year, and a Ryczałt row not
        settled for an earlier month, which is compared but never counted: the file imports."""
        response = self._import(
            xlsx(
                payment(3, YEAR, "4800"),
                payment(5, YEAR, "4800"),
                Row("Wpłata", f"08.{YEAR}", "100", status="Oczekująca"),
                Row("Wpłata", f"03.{YEAR + 1}", "100", status=""),
                Row("Ryczałt", f"05.{YEAR}", "4800", status="Nierozliczona"),
            )
        )

        assert self._stored() == 2 * MONTHLY
        assert rows(response.context["differences"])[-2:] == [
            (MAY, "Ryczałt", MONTHLY, MONTHLY, ""),
            (MAY, "Paid", MONTHLY, MONTHLY, ""),
        ]

    def test_the_status_of_a_payment_only_compared_is_not_read(self) -> None:
        """A Wpłata not booked yet for March, paid on its page and left out of the total, and for
        May, which has two and so counts its ryczałt worked out: the file imports."""
        self._paid_on_page(3, "4800.00")

        response = self._import(
            xlsx(
                Row("Wpłata", f"03.{YEAR}", "4800", status="Oczekująca"),
                Row("Wpłata", f"05.{YEAR}", "2400", status="Oczekująca"),
                payment(5, YEAR, "2400"),
            )
        )

        assert self._stored() == MONTHLY
        assert rows(response.context["differences"]) == [
            (MARCH, "Paid", MONTHLY, MONTHLY, ""),
            (MAY, "Paid", MONTHLY, MONTHLY, ""),
        ]

    def test_nothing_of_the_file_is_kept_beyond_the_total(self) -> None:
        """No record of any kind is written, and the seller changes in its total and the digests
        marking Ryczałt paid and the step done alone."""
        before = model_to_dict(Seller.objects.get(pk=self.seller.pk))
        entries = RegisterEntry.objects.count()

        self._import(xlsx(ryczalt(3, YEAR, "4800"), payment(3, YEAR, "4800"), payment(5, YEAR, "4800")))

        after = model_to_dict(Seller.objects.get(pk=self.seller.pk))
        assert {field for field in after if after[field] != before[field]} == {
            "earlier_ryczalt_paid",
            "joining_ryczalt_checked",
            "joining_tax_office_checked",
        }
        assert RegisterEntry.objects.count() == entries
        assert not TaxPayment.objects.exists()
        assert not ContributionPayment.objects.exists()


class RefusalTests(TaxOfficeTestCase):
    def _refused(self, response, message: str) -> None:  # noqa: ANN001
        """Said under the upload row, nothing stored and nothing compared."""
        assert response.status_code == 200
        self.assertContains(response, f'<p class="mt-3 notice notice-error">{message}</p>', html=True)
        assert "differences" not in response.context
        assert self._stored() is None

    def test_another_nip_is_refused(self) -> None:
        self._refused(
            self._import(xlsx(payment(3, YEAR, "4800"), nip="1234563218")),
            "Not imported: the file is for NIP 1234563218, not yours (5206611611).",
        )

    def test_a_file_with_no_row_for_an_earlier_month_is_refused(self) -> None:
        self._refused(
            self._import(xlsx(payment(7, YEAR, "4800"))),
            "Not imported: no row in the file is for a month before your first month in Work Another Day.",
        )

    def test_a_payment_the_tax_office_has_not_booked_is_refused(self) -> None:
        """The one Wpłata for an earlier month with no page payment: counted, it could put ryczałt the
        tax office never credited into the PIT-28."""
        self._refused(
            self._import(xlsx(Row("Wpłata", f"03.{YEAR}", "4800", status="Oczekująca"))),
            "Not imported: row 6's status is Oczekująca. Import again once the tax office has booked it.",
        )

    def test_a_file_that_is_not_an_xlsx_is_refused(self) -> None:
        self._refused(self._import(b"not a zip"), "Not imported: choose an XLSX file exported from e-Urząd Skarbowy.")

    def test_no_file_is_refused(self) -> None:
        self._refused(
            self.client.post(self._url("joining_tax_office"), {"import": "1"}), "Not imported: choose a file."
        )

    def test_a_total_more_than_a_payment_holds_is_refused(self) -> None:
        self._refused(self._import(xlsx(payment(3, YEAR, "99999999999"))), views.TOTAL_TOO_LARGE_IMPORTED)

    def test_an_import_once_the_wizard_is_gone_goes_to_the_dashboard(self) -> None:
        """The first month moved to the month the business started: nothing handled elsewhere."""
        self.seller.first_month = datetime.date(YEAR - 1, 1, 1)
        self.seller.save()

        response = self._import(xlsx(payment(3, YEAR, "4800")))

        refused(response, to=reverse("index"))
        assert self._stored() is None


class SuspendedTests(TaxOfficeTestCase):
    """May suspended whole, its ryczałt falling due after the business resumes on 1 August: by 20
    September."""

    def setUp(self) -> None:
        super().setUp()

        self._suspend(MAY, datetime.date(YEAR, 8, 1))

    def test_ryczalt_still_to_fall_due_is_counted_as_not_paid(self) -> None:
        with today_is(datetime.date(YEAR, 7, 10)):
            response = self._import(xlsx(payment(3, YEAR, "4800")))

        assert self._stored() == MONTHLY
        self.assertContains(response, f"No payment in the file for May {YEAR}: counted as not paid.")
        self.assertNotContains(response, "Nothing in the file")

    def test_once_due_it_is_counted_at_the_ryczalt_worked_out(self) -> None:
        with today_is(datetime.date(YEAR, 10, 10)):
            response = self._import(xlsx(payment(3, YEAR, "4800")))

        assert self._stored() == 2 * MONTHLY
        self.assertContains(response, f"Nothing in the file for May {YEAR}")

    def test_paid_early_it_is_counted_as_paid(self) -> None:
        with today_is(datetime.date(YEAR, 7, 10)):
            response = self._import(xlsx(payment(3, YEAR, "4800"), payment(5, YEAR, "4800")))

        assert self._stored() == 2 * MONTHLY
        self.assertNotContains(response, "not paid")
