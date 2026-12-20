"""Getting to a tax year, and moving between the years and the pages one year holds.

A tax year is one page of three tabs: its Overview, the register the figures are read off, and
the JPK_EWP produced from it. Each carries the year it is read at, and the seller where more
than one keeps its taxes here, as controls of their own; switching either keeps the tab being
read.
"""

from __future__ import annotations

import datetime

from django.urls import reverse

from wad.models import CalendarToken, Seller, generate_calendar_token, hash_token
from wad.tests.taxpayer import TODAY, YEAR, TaxpayerTestCase

PAGES = ("obligations", "ewidencja", "filing_list")


class TaxYearNavTests(TaxpayerTestCase):
    def setUp(self) -> None:
        super().setUp()

        # Poland's holidays, which the year page needs for its deadlines.
        for year in (YEAR, YEAR + 1):
            self.publisher.add_country_year("PL", year)

    def _page(self, name: str, year: int = YEAR):  # noqa: ANN202
        return self.client.get(reverse(name, kwargs={"pk": self.seller.pk, "year": year}))

    def test_the_year_page_leads_to_the_register_and_the_files(self) -> None:
        """The other two are its tabs."""
        self._issued(3)

        response = self._page("obligations")

        self.assertContains(response, reverse("ewidencja", kwargs={"pk": self.seller.pk, "year": YEAR}))
        self.assertContains(response, reverse("filing_list", kwargs={"pk": self.seller.pk, "year": YEAR}))

    def test_the_register_and_the_files_lead_back_to_the_year(self) -> None:
        """Each is a tab of the year, so the Overview is the tab beside it."""
        self._issued(3)

        for name in ("ewidencja", "filing_list"):
            response = self._page(name)

            self.assertContains(response, reverse("obligations", kwargs={"pk": self.seller.pk, "year": YEAR}))

    def test_switching_the_year_stays_on_the_page_being_read(self) -> None:
        """A year is switched to for a reason, and that reason is the page it is switched from."""
        self._issued(3)

        response = self._page("ewidencja", TODAY.year)

        self.assertContains(response, reverse("ewidencja", kwargs={"pk": self.seller.pk, "year": YEAR}))

    def test_the_year_now_is_always_one_of_the_years(self) -> None:
        """It is the year being paid for month by month, whether or not anything is in it yet."""
        self._issued(3)

        response = self._page("obligations", YEAR)

        self.assertContains(response, reverse("obligations", kwargs={"pk": self.seller.pk, "year": TODAY.year}))

    def test_a_year_reached_directly_is_offered_even_with_nothing_in_it(self) -> None:
        """Otherwise the page being read is missing from its own year control."""
        response = self._page("ewidencja", 2019)

        self.assertContains(response, reverse("ewidencja", kwargs={"pk": self.seller.pk, "year": 2019}))

    def test_a_year_outside_the_bounds_is_not_found(self) -> None:
        for name in PAGES:
            for year in (0, 1989, 2101, 9999):
                with self.subTest(page=name, year=year):
                    assert self._page(name, year).status_code == 404

        assert self.publisher.requests == []

    def test_every_year_from_the_first_month_is_offered_on_every_years_page(self) -> None:
        """A first month last year lists all of last year's months as owing, invoiced or not, so
        last year is offered on this year's page too, beside the year before it, whose payments
        made last year are entered on it. The control is the same whichever year is read."""
        self.publisher.add_country_year("PL", YEAR - 1)
        self.seller.first_month = datetime.date(YEAR, 1, 1)
        self.seller.save()
        offered = [str(TODAY.year), str(YEAR), str(YEAR - 1)]

        for year in (TODAY.year, YEAR, YEAR - 1):
            with self.subTest(year=year):
                response = self._page("obligations", year)

                assert [link.label for link in response.context["year_links"]] == offered

    def test_the_tab_being_read_is_marked(self) -> None:
        """The tabs read as tabs: the one open says so, for a screen reader too."""
        for name, label in (("obligations", "Overview"), ("ewidencja", "Register"), ("filing_list", "JPK_EWP")):
            with self.subTest(page=name):
                url = reverse(name, kwargs={"pk": self.seller.pk, "year": YEAR})

                self.assertContains(self._page(name), f'<a href="{url}" class="tab" aria-current="page">{label}</a>')

    def test_one_taxpayer_is_no_choice(self) -> None:
        """The seller is chosen beside the year only where there is more than one to choose."""
        self.assertNotContains(self._page("obligations"), 'aria-label="Seller"')

    def test_choosing_another_taxpayer_keeps_the_tab_and_the_year(self) -> None:
        """Their years are read side by side, so a choice of seller is a choice of whose year."""
        other = Seller.objects.create(
            user=self.user, name="Second", address="ul. Druga 2", country="PL", taxes_enabled=True
        )
        elsewhere = Seller.objects.create(user=self.user, name="Abroad", country="NL", taxes_enabled=True)

        response = self._page("ewidencja")

        self.assertContains(response, 'aria-label="Seller"')
        self.assertContains(response, reverse("ewidencja", kwargs={"pk": other.pk, "year": YEAR}))
        self.assertNotContains(response, reverse("ewidencja", kwargs={"pk": elsewhere.pk, "year": YEAR}))


class TaxesEntryTests(TaxpayerTestCase):
    """Asking for taxes without naming a taxpayer, which is what the sidebar does."""

    def test_one_polish_taxpayer_goes_straight_to_the_year_being_paid_for(self) -> None:
        response = self.client.get(reverse("taxes"))

        self.assertRedirects(
            response,
            reverse("obligations", kwargs={"pk": self.seller.pk, "year": TODAY.year}),
            fetch_redirect_response=False,
        )

    def test_several_taxpayers_go_to_the_first_by_name(self) -> None:
        """The others are a choice beside the year, on the page itself."""
        first = Seller.objects.create(
            user=self.user, name="AAA First", address="ul. Druga 2", country="PL", taxes_enabled=True
        )

        response = self.client.get(reverse("taxes"))

        self.assertRedirects(
            response,
            reverse("obligations", kwargs={"pk": first.pk, "year": TODAY.year}),
            fetch_redirect_response=False,
        )

    def test_a_taxpayer_established_elsewhere_has_no_year_to_go_to(self) -> None:
        """There is no ewidencja przychodow to keep outside Poland, so there is nowhere to send them."""
        self.seller.country = "NL"
        self.seller.save()

        response = self.client.get(reverse("taxes"))

        self.assertRedirects(response, reverse("seller_list"), fetch_redirect_response=False)

    def test_the_section_is_offered_only_where_there_is_a_polish_taxpayer(self) -> None:
        """A section leading nowhere it can act on is worse than no section."""
        self.assertContains(self.client.get(reverse("contract_list")), reverse("taxes"))

        self.seller.country = "NL"
        self.seller.save()

        self.assertNotContains(self.client.get(reverse("contract_list")), reverse("taxes"))

    def test_a_polish_seller_with_taxes_off_has_no_taxes(self) -> None:
        """No Taxes in the sidebar, no tax pages and no składki: a seller entered so a contract
        has one owes nothing here."""
        self.seller.taxes_enabled = False
        self.seller.save()

        pages = [
            reverse("obligations", kwargs={"pk": self.seller.pk, "year": TODAY.year}),
            reverse("month", kwargs={"pk": self.seller.pk, "year": TODAY.year, "month": 1}),
            reverse("ewidencja", kwargs={"pk": self.seller.pk, "year": TODAY.year}),
            reverse("filing_list", kwargs={"pk": self.seller.pk, "year": TODAY.year}),
        ]

        self.assertNotContains(self.client.get(reverse("contract_list")), reverse("taxes"))
        self.assertRedirects(self.client.get(reverse("taxes")), reverse("seller_list"), fetch_redirect_response=False)
        for page in pages:
            with self.subTest(page=page):
                assert self.client.get(page).status_code == 404
        self.assertNotContains(self.client.get(reverse("seller_list")), pages[0])

    def test_a_seller_with_taxes_off_puts_no_dates_in_the_calendar(self) -> None:
        """Its ryczałt and składki are not owed here, so the feed carries none of their dates."""
        token = generate_calendar_token()
        CalendarToken.objects.create(user=self.user, token_hash=hash_token(token))
        feed = reverse("calendar_feed", kwargs={"token": token})
        assert "składki" in self.client.get(feed).content.decode()

        self.seller.taxes_enabled = False
        self.seller.save()

        assert "składki" not in self.client.get(feed).content.decode()
