"""Malformed and hostile input, which the suite otherwise says nothing about.

An ordinary request can carry any of it, and none may cause a 500, corrupt a record silently,
or produce output that can be read as something other than data.
"""

import datetime
import decimal

from django.contrib.auth.models import User
from django.db import connection
from django.test import TestCase
from django.urls import reverse

from wad import keys
from wad.drafting import MAX_LINES, can_invoice_month, month_end
from wad.ical import MAX_LINE_OCTETS, _fold, escape, export_time_off
from wad.models import ApiToken, Buyer, Contract, Invoice, InvoiceLine, Seller, TimeOff, hash_token
from wad.tests.clock import today_is
from wad.tests.factories import chosen_parties, draft_form, log_in, make_contract, seal_token, store_invoice, today
from wad.tests.pages import refused

CONTRACT_START = datetime.date(2026, 1, 1)
CONTRACT_END = datetime.date(2026, 12, 31)


class HostileInputTestCase(TestCase):
    def setUp(self) -> None:
        self.user = User.objects.create_user(username="owner")
        ApiToken.objects.create(user=self.user, token_hash=hash_token("tok"))
        self.client.force_login(self.user)
        self.buyer = Buyer.objects.create(
            user=self.user,
            name="Example AG",
            address="Bahnhofstrasse 1",
            country="CH",
            tax_id="CHE-123",
        )
        self.contract = self._contract("Acme")

    def _contract(self, name: str) -> Contract:
        return make_contract(
            self.user,
            name=name,
            seller_country="NL",
            buyer_country="CH",
            max_working_days=200,
            working_hours_per_day=8,
            start_date=CONTRACT_START,
            end_date=CONTRACT_END,
            buyer=self.buyer,
        )


class RyczaltRateTests(HostileInputTestCase):
    """The rate is chosen from a list, so anything else posted is refused rather than raising."""

    def test_a_rate_that_is_not_a_number_is_refused(self) -> None:
        """A signalling NaN parses, and comparing one raises even for equality."""
        seller = Seller.objects.create(
            user=self.user,
            name="Sarniecki Software",
            address="ul. X",
            country="PL",
            nip="5206611611",
            taxes_enabled=True,
        )
        data = {
            "name": "New",
            "seller": str(seller.pk),
            "buyer": str(self.buyer.pk),
            "max_working_days": "200",
            "start_date": "2026-01-01",
            "end_date": "2026-12-31",
        }

        for rate in ("sNaN", "NaN", "Infinity", "twelve", ""):
            with self.subTest(rate=rate):
                response = self.client.post(reverse("contract_create"), {**data, "ryczalt_rate": rate})

                self.assertContains(response, "Choose a ryczałt rate.")
        assert not Contract.objects.filter(name="New").exists()


class ContractFormTests(HostileInputTestCase):
    def _create(self, **overrides: str):  # noqa: ANN202
        data = {
            "name": "New",
            **chosen_parties(self.user, "NL", "CH"),
            "max_working_days": "200",
            "working_hours_per_day": "8",
            "start_date": "2026-01-01",
            "end_date": "2026-12-31",
        }
        data.update(overrides)
        return self.client.post(reverse("contract_create"), data)

    def test_a_working_day_of_no_hours_is_refused(self) -> None:
        """Zero hours divides into every statistic, so such a contract could never be opened."""
        response = self._create(working_hours_per_day="0")

        assert response.status_code == 200
        self.assertContains(response, "Enter hours from 1 to 24.")
        assert not Contract.objects.filter(name="New").exists()

    def test_working_hours_that_are_not_a_number_are_refused(self) -> None:
        response = self._create(working_hours_per_day="abc")

        assert response.status_code == 200
        self.assertContains(response, "Enter hours from 1 to 24.")
        assert not Contract.objects.filter(name="New").exists()

    def test_an_absurd_working_day_is_refused(self) -> None:
        response = self._create(working_hours_per_day="99")

        assert response.status_code == 200
        self.assertContains(response, "Enter hours from 1 to 24.")

    def test_an_omitted_working_day_falls_back_to_eight(self) -> None:
        response = self._create(working_hours_per_day="")

        assert response.status_code == 302
        assert Contract.objects.get(name="New").working_hours_per_day == 8

    def test_a_seller_or_buyer_that_is_not_an_id_is_not_chosen(self) -> None:
        for party in ("abc", "1.5", "9" * 20, "9" * 5000):
            for field, error in (("seller", "Choose a seller."), ("buyer", "Choose a buyer.")):
                with self.subTest(field=field, party=party[:20]):
                    response = self._create(**{field: party})

                    self.assertContains(response, error)
        assert not Contract.objects.filter(name="New").exists()

    def test_more_working_days_than_a_year_has_are_refused(self) -> None:
        for days in ("367", "9" * 18, "9" * 20):
            with self.subTest(days=days):
                self.assertContains(self._create(max_working_days=days), "Working days must be at most 366.")
        assert not Contract.objects.filter(name="New").exists()

        self._create(max_working_days="366")

        assert Contract.objects.get(name="New").max_working_days == 366

    def test_a_created_contract_holds_dates_not_strings(self) -> None:
        """Comparisons against these dates are made on objects the view has not reloaded."""
        self._create(name="Dated")
        contract = Contract.objects.get(name="Dated")

        assert isinstance(contract.start_date, datetime.date)


class ToggleDayTests(HostileInputTestCase):
    def test_a_date_that_is_not_a_date_is_not_found(self) -> None:
        response = self.client.post(
            reverse("toggle_day", kwargs={"pk": self.contract.pk, "date": "not-a-date"}),
        )

        assert response.status_code == 404

    def test_a_date_that_does_not_exist_is_not_found(self) -> None:
        response = self.client.post(
            reverse("toggle_day", kwargs={"pk": self.contract.pk, "date": "2026-02-31"}),
        )

        assert response.status_code == 404


class BulkModeTests(HostileInputTestCase):
    def test_an_unknown_mode_is_refused_rather_than_ignored(self) -> None:
        """Doing nothing and reporting success reads exactly like a button that broke."""
        response = self.client.post(reverse("bulk_book", kwargs={"pk": self.contract.pk}), {"mode": "everything"})

        assert response.status_code == 404
        assert not TimeOff.objects.exists()


class InvoiceFormTests(HostileInputTestCase):
    """A draft's form, each field refused under itself and nothing stored."""

    def setUp(self) -> None:
        super().setUp()
        self.record = store_invoice(self.contract, month=CONTRACT_START, currency="EUR")

    def _save(self, **overrides: object):  # noqa: ANN202
        return self.client.post(
            reverse("invoice_edit", kwargs={"pk": self.record.pk}), draft_form(self.record, **overrides)
        )

    def _refused(self, response, field: str) -> str:  # noqa: ANN001
        """The message under one field of the form as it comes back; the draft as it was."""
        assert response.status_code == 200
        stored = Invoice.objects.get(pk=self.record.pk)
        assert (stored.number, stored.net_total) == (self.record.number, self.record.net_total)

        return response.context["errors"][field]

    def test_an_invoice_needs_a_number(self) -> None:
        assert self._refused(self._save(number=" "), "number") == "Enter the number."

    def test_an_invoice_needs_a_listed_currency(self) -> None:
        """Nothing, or a code off the list (one NBP quotes included), is refused."""
        for currency in ("", "XYZ", "JPY"):
            with self.subTest(currency=currency):
                assert self._refused(self._save(currency=currency), "currency") == "Choose a currency."

    def test_an_invoice_is_dated_the_day_it_is_sent(self) -> None:
        """KSeF takes an earlier date as an invoice issued offline."""
        yesterday = (today() - datetime.timedelta(days=1)).isoformat()

        assert self._refused(self._save(issue_date=yesterday), "issue_date") == "Issue date must be today."
        assert self._refused(self._save(issue_date="tomorrow"), "issue_date") == "Enter a valid date."

    def test_a_quantity_that_is_not_a_number_is_refused(self) -> None:
        """Decimal accepts NaN, which stores and then raises when the document is drawn."""
        response = self._save(quantity=["NaN"])

        assert self._refused(response, "line-1-quantity") == "Enter the quantity as a number."

    def test_an_infinite_price_is_refused(self) -> None:
        assert self._refused(self._save(price=["Infinity"]), "line-1-price") == "Enter the price as a number."

    def test_two_negatives_do_not_multiply_into_a_plausible_total(self) -> None:
        response = self._save(quantity=["-5"], price=["-100"])

        assert self._refused(response, "line-1-quantity") == "Enter a quantity of 0 or more."
        assert response.context["errors"]["line-1-price"] == "Enter a price of 0 or more."

    def test_a_price_too_large_for_its_column_is_refused(self) -> None:
        assert (
            self._refused(self._save(price=["1" + "0" * 30]), "line-1-price")
            == "Price must be at most 999 999 999 999."
        )

    def test_a_figure_is_digits_with_a_point(self) -> None:
        """What Decimal reads beyond that, the form's running total would not count."""
        for typed in ("1e3", "1_000", "sNaN", "Infinity", "0,5", "\u0661\u0662"):
            assert self._refused(self._save(price=[typed]), "line-1-price") == "Enter the price as a number."

    def test_a_vat_rate_that_is_no_number_is_refused(self) -> None:
        assert self._refused(self._save(vat_rate="sNaN"), "vat_rate") == "VAT rate must be 0."

    def test_a_figure_finer_than_its_column_is_refused(self) -> None:
        """Stored, it would be rounded into the column, and the document state a total nobody typed."""
        assert self._refused(self._save(price=["100.005"]), "line-1-price") == (
            "Price can have at most 2 decimal places."
        )
        assert self._refused(self._save(quantity=["1.0000001"]), "line-1-quantity") == (
            "Quantity can have at most 6 decimal places."
        )

    def test_a_form_saved_untouched_is_no_edit(self) -> None:
        """Its IBAN comes back in fours, as the form shows it, so the draft keeps its frozen XML."""
        Invoice.objects.filter(pk=self.record.pk).update(due_date=today(), xml=b"<Faktura/>", xml_sha256="digest")

        assert self._save().status_code == 302
        self.record.refresh_from_db()
        assert self.record.xml_sha256 == "digest"

    def test_lines_sent_short_of_a_field_are_refused(self) -> None:
        """A line short of one cannot be told from its neighbours, so none is guessed at."""
        response = self._save(description=["One", "Two"], quantity=["1", "2"], price=["3"])

        assert self._refused(response, "lines") == "Each line needs a description, quantity and price."

    def test_payment_terms_are_whole_days(self) -> None:
        """Terms the form cannot move the due date by would save the old one as if applied."""
        for typed in ("1.5", "x", "--3", "12345"):
            assert self._refused(self._save(payment_terms=typed), "payment_terms") == (
                "Payment terms must be a whole number of days."
            )

    def test_terms_the_form_cannot_take_are_left_blank(self) -> None:
        """A due date typed further off than they reach stands as it is, and saves again."""
        due = today() + datetime.timedelta(days=10000)
        Invoice.objects.filter(pk=self.record.pk).update(due_date=due)

        response = self.client.get(reverse("invoice_edit", kwargs={"pk": self.record.pk}))

        assert (response.context["payment_terms"], response.context["due_date"]) == ("", due)
        assert self._save(payment_terms="", due_date=due.isoformat()).status_code == 302

    def test_payment_terms_before_the_issue_date_are_taken(self) -> None:
        """A due date before the issue date reads back as negative terms, and saves again."""
        assert self._save(payment_terms="-3").status_code == 302

    def test_an_iban_stored_as_typed_is_no_edit_saved_compact(self) -> None:
        """An IBAN stored with its spaces is the same account as the compact one a save writes."""
        Invoice.objects.filter(pk=self.record.pk).update(
            due_date=today(), iban="CH93 0076 2011 6238 5295 7", xml=b"<Faktura/>", xml_sha256="digest"
        )

        assert self._save().status_code == 302
        self.record.refresh_from_db()
        assert (self.record.xml_sha256, self.record.iban) == ("digest", "CH9300762011623852957")

    def test_an_invoice_needs_a_line(self) -> None:
        response = self._save(description=[], quantity=[], price=[])

        assert self._refused(response, "lines") == "Add a line."

    def _lines(self, count: int) -> dict[str, object]:
        """The form's three columns for so many lines."""
        return {"description": ["Hosting"] * count, "quantity": ["1"] * count, "price": ["10.00"] * count}

    def _stored_lines(self) -> int:
        return InvoiceLine.objects.filter(invoice=self.record).count()

    def test_an_invoice_is_saved_with_the_most_lines(self) -> None:
        assert self._save(**self._lines(MAX_LINES)).status_code == 302
        assert self._stored_lines() == MAX_LINES

    def test_an_invoice_with_more_lines_is_refused(self) -> None:
        """Under the lines alone, whatever else is wrong with them, and with what was typed kept."""
        response = self._save(**self._lines(MAX_LINES + 1) | {"price": ["x"] * (MAX_LINES + 1)})

        assert self._refused(response, "lines") == "An invoice can have up to 100 lines."
        assert list(response.context["errors"]) == ["lines"]
        assert len(response.context["lines"]) == MAX_LINES + 1

    def test_a_draft_stored_with_more_lines_opens_and_is_saved_once_it_has_fewer(self) -> None:
        """Its form says how many it can have, and Save is refused until then."""
        line = ("Hosting", decimal.Decimal(1), decimal.Decimal("10.00"))
        self.record = store_invoice(self.contract, month=CONTRACT_START, lines=[line] * (MAX_LINES + 1))
        message = "An invoice can have up to 100 lines."

        assert self.client.get(reverse("invoice_detail", kwargs={"pk": self.record.pk})).status_code == 200
        opened = self.client.get(reverse("invoice_edit", kwargs={"pk": self.record.pk}))
        self.assertContains(opened, message)
        assert len(opened.context["lines"]) == MAX_LINES + 1

        assert self._refused(self._save(), "lines") == message
        assert self._stored_lines() == MAX_LINES + 1

        assert self._save(**self._lines(MAX_LINES)).status_code == 302
        assert self._stored_lines() == MAX_LINES

    def test_a_line_needs_a_description(self) -> None:
        assert self._refused(self._save(description=[" "]), "line-1-description") == "Enter a description."

    def test_a_vat_rate_is_zero(self) -> None:
        """These invoices cover services taxed outside Poland, which carry no Polish VAT."""
        assert self._refused(self._save(vat_rate="23"), "vat_rate") == "VAT rate must be 0."
        assert self._refused(self._save(vat_rate="NaN?"), "vat_rate") == "VAT rate must be 0."

    def test_a_note_too_long_to_serialize_is_refused(self) -> None:
        """FA(3) caps a description at 256, and the schema rejects the whole invoice over it."""
        assert self._refused(self._save(vat_note="x" * 257), "vat_note") == "Note must be at most 256 characters."

    def test_a_note_at_the_limit_is_kept(self) -> None:
        response = self._save(vat_note="x" * 256)

        assert response.status_code == 302
        assert Invoice.objects.get().vat_note == "x" * 256

    def test_an_account_number_that_fails_its_check_digits_is_refused(self) -> None:
        """Nothing downstream looks at an IBAN, so an invoice would be issued stating it."""
        assert self._refused(self._save(iban="NL00 BANK 0000 0000 00"), "iban") == "Enter a valid IBAN."

    def test_an_invoice_names_where_it_is_paid(self) -> None:
        assert self._refused(self._save(iban=""), "iban") == "Enter the IBAN."
        assert self._refused(self._save(account_holder=""), "account_holder") == "Enter the account holder."

    def test_a_valid_account_number_is_kept_compact(self) -> None:
        """However it was typed: the form and the document write it in fours."""
        response = self._save(iban="pl61 1090 1014 0000 0712 1981 2874")

        assert response.status_code == 302
        assert Invoice.objects.get().iban == "PL61109010140000071219812874"

    def test_what_was_typed_comes_back_in_the_form(self) -> None:
        page = self._save(number="", iban="NL00 BANK", description=["Typed"], quantity=["2"], price=["3"]).content

        assert b'value="NL00 BANK"' in page
        assert b'value="Typed"' in page
        assert b'id="line-1-price"' in page


class InvoiceMonthTests(HostileInputTestCase):
    """The month Create invoice draws a draft up for, which the pages offering it check too.

    A POST can name any month, so every month the pages do not offer has to be refused here.
    The months are worked out from today rather than written down, because which of them is
    over is a question about when the suite runs.
    """

    def setUp(self) -> None:
        super().setUp()
        self.this_month = today().replace(day=1)
        self.last_month = (self.this_month - datetime.timedelta(days=1)).replace(day=1)
        self.before_the_contract = (self.last_month - datetime.timedelta(days=1)).replace(day=1)
        self.next_month = (self.this_month + datetime.timedelta(days=31)).replace(day=1)

        # Starts the month before this one, so the month before that is over and outside it
        # while next month is inside it and not over. The two reasons a month can be refused
        # are then tested one at a time.
        self.contract.start_date = self.last_month
        self.contract.end_date = self.this_month + datetime.timedelta(days=400)
        self.contract.save()

    def _create(self, year: int, month: int):  # noqa: ANN202
        url = reverse("invoice_create", kwargs={"pk": self.contract.pk, "year": year, "month": month})

        return self.client.post(url)

    def _refused(self, response) -> str:  # noqa: ANN001
        message = refused(response, to=reverse("invoice_list", kwargs={"pk": self.contract.pk}))
        assert not Invoice.objects.exists()

        return message

    def test_a_month_the_contract_covers_is_drawn_up(self) -> None:
        """The control: the period is the month, clamped to the contract that was running."""
        response = self._create(self.last_month.year, self.last_month.month)

        assert response.status_code == 302
        record = Invoice.objects.get()
        assert record.period_start == self.last_month
        assert record.period_end == self.this_month - datetime.timedelta(days=1)

    def test_a_month_with_a_draft_opens_it_again(self) -> None:
        """Pressed again from a page the browser kept, or a second tab, it draws up no second one."""
        first = self._create(self.last_month.year, self.last_month.month)

        again = self._create(self.last_month.year, self.last_month.month)

        assert again["Location"] == first["Location"]
        assert Invoice.objects.count() == 1

    def test_a_draft_its_contract_no_longer_covers_still_opens(self) -> None:
        """The contract's dates moved after it was drawn up; it is opened, not refused."""
        first = self._create(self.last_month.year, self.last_month.month)
        self.contract.start_date = self.this_month
        self.contract.save()

        again = self._create(self.last_month.year, self.last_month.month)

        assert again["Location"] == first["Location"]

    def test_a_month_issued_can_have_another_drawn_up(self) -> None:
        self._create(self.last_month.year, self.last_month.month)
        Invoice.objects.update(state=Invoice.State.ISSUED)

        self._create(self.last_month.year, self.last_month.month)

        assert sorted(Invoice.objects.values_list("number", flat=True)) == [
            f"{self.last_month:%Y%m}-1",
            f"{self.last_month:%Y%m}-2",
        ]

    def test_a_month_the_contract_never_reached_is_refused(self) -> None:
        """Such a month clamps to a period that starts after it ends.

        Stored, that invoice can be listed and printed but never rendered as FA(3), because
        no period runs backwards. It has to be refused instead of recorded and left stuck.
        """
        response = self._create(self.before_the_contract.year, self.before_the_contract.month)

        assert "was not running in" in self._refused(response)

    def test_a_month_that_is_not_over_is_refused(self) -> None:
        """The days it would bill have not been worked yet."""
        response = self._create(self.next_month.year, self.next_month.month)

        assert "is not over yet" in self._refused(response)

    def test_a_month_is_invoiceable_on_its_last_day(self) -> None:
        """The last day is the last day worked, so the month can be billed without waiting.

        Frozen to a last day rather than run against the real one, which is a last day on
        one day in thirty.
        """
        with today_is(month_end(self.this_month.year, self.this_month.month)):
            assert can_invoice_month(self.this_month.year, self.this_month.month)

    def test_a_month_is_not_invoiceable_the_day_before_it_ends(self) -> None:
        """The other side of the boundary, which is still a day of work short."""
        with today_is(month_end(self.this_month.year, self.this_month.month) - datetime.timedelta(days=1)):
            assert not can_invoice_month(self.this_month.year, self.this_month.month)

    def test_a_month_that_does_not_exist_is_refused(self) -> None:
        """Said in a sentence, rather than as whatever the calendar module raises."""
        response = self._create(self.last_month.year, 13)

        assert self._refused(response) == f"Not created: {self.last_month.year}-13 is not a month."


class InvoiceNumberScopeTests(HostileInputTestCase):
    """An invoice number is unique per user, so it can name another contract's invoice."""

    def test_saving_under_another_contracts_number_does_not_rewrite_it(self) -> None:
        other = self._contract("Other")
        theirs = store_invoice(self.contract, month=CONTRACT_START, currency="EUR")
        mine = store_invoice(other, month=datetime.date(2026, 2, 1), currency="EUR")

        response = self.client.post(
            reverse("invoice_edit", kwargs={"pk": mine.pk}),
            draft_form(mine, number=theirs.number, description=["work on the other contract"]),
        )

        assert response.context["errors"] == {"number": "That number is already used."}
        theirs.refresh_from_db()
        assert theirs.contract == self.contract
        lines = theirs.lines.all()
        assert [line.description for line in lines] == ["Software development services"]

    def test_saving_again_under_its_own_number_updates_it(self) -> None:
        record = store_invoice(self.contract, month=CONTRACT_START, currency="EUR")

        response = self.client.post(
            reverse("invoice_edit", kwargs={"pk": record.pk}),
            draft_form(record, description=["corrected"], quantity=["2"], price=["3"]),
        )

        assert response.status_code == 302
        assert Invoice.objects.count() == 1
        record.refresh_from_db()
        lines = record.lines.all()
        assert [line.description for line in lines] == ["corrected"]


class CalendarExportTests(HostileInputTestCase):
    def test_a_name_cannot_break_out_of_the_calendar(self) -> None:
        """These feeds are subscribed to by other people's calendar clients."""
        contract = self._contract("Ok\r\nEND:VCALENDAR\r\nBEGIN:VCALENDAR\r\nX-EVIL:1")
        entry = TimeOff.objects.create(contract=contract, date=datetime.date(2026, 3, 2), hours=8)

        ics = export_time_off(contract, [entry])

        # Counted as lines: the name is still in there, escaped onto one of them, and
        # what matters is that it is no longer structure.
        lines = ics.split("\r\n")
        assert lines.count("BEGIN:VCALENDAR") == 1
        assert lines.count("END:VCALENDAR") == 1
        assert lines.count("X-EVIL:1") == 0

    def test_structural_characters_are_escaped(self) -> None:
        assert escape("a,b;c\\d\ne") == "a\\,b\\;c\\\\d\\ne"

    def test_a_long_name_is_folded_at_the_octet_limit(self) -> None:
        contract = self._contract("N" * 200)

        ics = export_time_off(contract, [])

        assert all(len(line.encode()) <= 75 for line in ics.split("\r\n"))

    def test_the_filename_survives_a_name_containing_quotes(self) -> None:
        contract = self._contract('ok"; filename="evil.html')

        response = self.client.get(reverse("export_calendar", kwargs={"pk": contract.pk}))

        disposition = response.headers["Content-Disposition"]

        # The quotes the name carries are escaped, so the header still has exactly one
        # filename parameter and the whole name is inside it.
        assert disposition.startswith("attachment; filename=")
        assert '\\"' in disposition
        assert "evil.html_time_off.ics" in disposition


class KsefTokenAtRestTests(TestCase):
    def test_the_token_is_not_readable_in_the_database(self) -> None:
        """A copy of the volume should not be the power to issue invoices under a NIP."""
        user = User.objects.create_user(username="owner")
        seller = Seller.objects.create(
            user=user,
            name="Sarniecki Software",
            address="ul. X",
            country="PL",
            nip="5206611611",
        )
        data_key = seal_token(seller, "the-real-token")

        with connection.cursor() as cursor:
            cursor.execute("SELECT ksef_token_sealed FROM wad_seller WHERE id = %s", [seller.pk.hex])
            stored = bytes(cursor.fetchone()[0])

        assert b"the-real-token" not in stored
        assert keys.unseal(Seller.objects.get(pk=seller.pk), data_key) == "the-real-token"

    def test_an_empty_token_stays_empty(self) -> None:
        """Emptiness is what can_reach_ksef reads, so it must survive the round trip."""
        user = User.objects.create_user(username="owner")
        seller = Seller.objects.create(user=user, name="Sarniecki Software", address="ul. X", country="PL")

        assert not Seller.objects.get(pk=seller.pk).ksef_token_sealed


class StaleDraftTests(HostileInputTestCase):
    """A draft outlives the day it was written on; KSeF requires the two to agree."""

    def setUp(self) -> None:
        super().setUp()
        self.seller = Seller.objects.create(
            user=self.user,
            name="Sarniecki Software",
            address="ul. X",
            country="PL",
            nip="5206611611",
        )
        seal_token(self.seller, "tok")
        self.contract = make_contract(
            self.user,
            name="PL work",
            max_working_days=200,
            working_hours_per_day=8,
            start_date=CONTRACT_START,
            end_date=CONTRACT_END,
            seller=self.seller,
            buyer=self.buyer,
        )

    def test_a_draft_dated_before_today_is_not_sent(self) -> None:
        """Dated earlier, KSeF treats it as issued offline and wants a certificate we have not got."""
        record = store_invoice(self.contract, month=CONTRACT_START)
        yesterday = today() - datetime.timedelta(days=1)
        Invoice.objects.filter(pk=record.pk).update(issue_date=yesterday)

        response = self.client.post(reverse("invoice_send_stored", kwargs={"pk": record.pk}))

        page = reverse("invoice_detail", kwargs={"pk": record.pk})
        assert refused(response, to=page, field="issue") == "Not sent: the issue date must be today."
        record.refresh_from_db()
        assert record.state == Invoice.State.DRAFT


class SnapshotIdentityTests(HostileInputTestCase):
    """A stored invoice answers from its own copies, not from rows that moved on."""

    def _polish_invoice(self) -> Invoice:
        seller = Seller.objects.create(
            user=self.user,
            name="Sarniecki Software",
            address="ul. X",
            country="PL",
            nip="5206611611",
        )
        # Sealed under the session's data key, which a send opens it with.
        seal_token(seller, "tok", log_in(self.client, self.user))
        contract = make_contract(
            self.user,
            name="PL work",
            max_working_days=200,
            working_hours_per_day=8,
            start_date=CONTRACT_START,
            end_date=CONTRACT_END,
            seller=seller,
            buyer=self.buyer,
        )
        return store_invoice(contract, month=CONTRACT_START)

    def test_the_annotation_survives_the_contract_being_repointed(self) -> None:
        """Editing a party must not redraw a document that has already been issued."""
        record = self._polish_invoice()
        self.buyer.country = "PL"
        self.buyer.save()

        content = self.client.get(reverse("invoice_detail", kwargs={"pk": record.pk})).content.decode()

        assert "VAT reverse charge" in content

    def test_sending_stops_when_the_seller_changed_nip(self) -> None:
        """The frozen XML names one taxpayer; the credential would open a session as another."""
        record = self._polish_invoice()
        seller = record.seller
        seller.nip = "1234563218"  # ty: ignore[invalid-assignment]
        seller.save()  # ty: ignore[missing-union-attribute]

        response = self.client.post(reverse("invoice_send_stored", kwargs={"pk": record.pk}))

        page = reverse("invoice_detail", kwargs={"pk": record.pk})
        assert "5206611611" in refused(response, to=page, field="issue")
        record.refresh_from_db()
        assert record.state == Invoice.State.DRAFT


class CalendarFoldingTests(TestCase):
    def test_folding_never_drops_a_character(self) -> None:
        """Slicing encoded bytes at the limit cuts multi-byte characters in half."""
        for text in ("ż" * 60, "€" * 60, "😀" * 60, "a" * 200, "Zażółć gęślą jaźń " * 8):
            for prefix in ("X-WR-CALNAME:", "X-WR-CALNAME:A", "SUMMARY:AB"):
                folded = _fold(prefix + text)

                assert folded.replace("\r\n ", "") == prefix + text
                assert all(len(line.encode()) <= MAX_LINE_OCTETS for line in folded.split("\r\n"))

    def test_a_short_line_is_left_alone(self) -> None:
        assert _fold("SUMMARY:Time Off (8h)") == "SUMMARY:Time Off (8h)"
