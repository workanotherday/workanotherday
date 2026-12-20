"""The agreement test: each persona of wad/fakes/elsewhere.py seeded as seed_dev seeds it, then set
up and brought over through the setup wizard and the joining mid-year wizard with the test client,
the way a user walks them, with the documents the persona downloads from /fake/; and what Work
Another Day brings over held against the history's records, which elsewhere.py works out on its own.

Every persona is seeded on 4 December 2026, whose month is the first month of every
persona but Ola, who joins in January 2027. Tomasz is also seeded on 2 June 2026, his first month
then June. NBP's rates move from day to day, so the FX differences come out as gains and losses;
every rate a history or an import asks for is of a day before the real today, so the stand-in for
NBP answers it, never the fake NBP.
"""

from __future__ import annotations

import collections
import copy
import dataclasses
import datetime
import decimal
import io
import pathlib
import tempfile
from typing import TYPE_CHECKING, ClassVar, cast

import lxml.html
from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from lxml import etree

from wad import ewidencja, joining, obligations
from wad.calendar_utils import today_in_poland
from wad.fakes import edeklaracje as fake_edeklaracje
from wad.fakes import elsewhere, ppe
from wad.fakes import gateway as fake_gateway
from wad.management.commands import seed_dev
from wad.models import Filing, RegisterEntry, Seller, TaxReturn
from wad.templatetags.money import money
from wad.tests.clock import today_is
from wad.tests.factories import log_in
from wad.tests.pages import said
from wad.tests.test_elsewhere import rate

if TYPE_CHECKING:
    from django.test.client import _MonkeyPatchedWSGIResponse as Response
    from lxml.html import HtmlElement

    from wad.tests.http import Publisher

D = decimal.Decimal

SEEDED = datetime.date(2026, 12, 4)
# A day in June, the first month a seed starts a history in; on the 1st, a Monday, Tomasz's last
# invoice is paid at the rate of its revenue day, leaving no FX difference in June.
JUNE = datetime.date(2026, 6, 2)
# The first working day of January, when the joining year can be filed.
JANUARY = datetime.date(2027, 1, 4)

# The rate every persona's contract has, IT services.
RATE = "12.00"

Kind = ewidencja.EntryKind

# A row of a differences table: its month, what it compares, the file's figure and Work Another Day's,
# nothing where it has none.
TableRow = tuple[datetime.date, str, D, D | None]


@dataclasses.dataclass(frozen=True)
class Pressed:
    """What pressing a button sends: to its address (`action`), nothing where neither the button nor
    its form names one, so the page's own; encoded as `enctype`; with `fields`, of the form's
    fields a person can fill in, `names`."""

    action: str | None
    enctype: str
    fields: dict[str, str]
    names: frozenset[str]


def pressed(response: Response, button: str, *, within: str = "") -> Pressed:
    """What pressing the button labelled `button` on the page sends, which must be one a person can
    press, not disabled: the button's own address and encoding (`formaction`, `formenctype`), or
    else its form's, the form being the one its `form` attribute names where it names one; each
    field's value as drawn, a field naming another form left to that one, a box only where it is
    ticked, a menu's chosen option, and the button's own name and value where it has them. A button
    of type "button", such as one opening a dialog, sends nothing and is not the one pressed. `within`
    names the element holding the button, such as one of several dialogs each with its own Save."""
    page = lxml.html.fromstring(response.content.decode())
    [element] = [
        each
        for each in (page.get_element_by_id(within) if within else page).iter("button")
        if " ".join(each.text_content().split()) == button and each.get("type") != "button"
    ]
    named = element.get("form")
    form = page.get_element_by_id(named) if named else next(element.iterancestors("form"))
    assert isinstance(form, lxml.html.FormElement)
    assert element.get("disabled") is None, f"{button} is disabled"

    own = form.get("id")
    owned = copy.deepcopy(form)
    for each in elements(owned, ".//*[@form]"):
        if each.get("form") != own:
            each.drop_tree()
    if own:
        owned.extend(
            copy.deepcopy(each) for each in elements(page, "//*[@form=$id]", id=own) if form not in each.iterancestors()
        )
    fields = {name: value for name, value in owned.form_values() if name != "csrfmiddlewaretoken"}
    if element.get("name"):
        fields[element.get("name", "")] = element.get("value", "")

    named_fields = elements(owned, ".//input[@name] | .//select[@name] | .//textarea[@name]")

    return Pressed(
        action=element.get("formaction") or form.get("action"),
        enctype=element.get("formenctype") or form.get("enctype") or "application/x-www-form-urlencoded",
        fields=fields,
        names=frozenset(each.get("name", "") for each in named_fields if each.get("disabled") is None),
    )


def elements(element: HtmlElement, path: str, **variables: str) -> list[HtmlElement]:
    """The elements `path` finds from `element`, with its `variables`."""
    return cast("list[HtmlElement]", element.xpath(path, **variables))  # ty: ignore[invalid-argument-type]


def differing(differences: tuple[joining.Difference, ...]) -> set[tuple[datetime.date, str]]:
    """The rows of a differences table that say Gap, by month and what."""
    return {(each.month, each.what) for each in differences if each.details}


def table(differences: tuple[joining.Difference, ...]) -> list[TableRow]:
    """Every row of a differences table, by month and what."""
    return sorted((each.month, each.what, each.theirs, each.ours) for each in differences)


def earlier_rows(records: elsewhere.Records) -> list[elsewhere.Row]:
    """The records' register rows dated in the months handled elsewhere."""
    business = records.business

    return [row for row in records.register if business.months[0] <= row.revenue_on < business.first_month]


def zus_paid(records: elsewhere.Records, month: datetime.date) -> list[elsewhere.Transfer]:
    """The bank statement's transfers of a month's składki."""
    return [
        each
        for each in records.transfers
        if each.payee == elsewhere.ZUS and each.covers == month and each.settles is None
    ]


def tax_paid(records: elsewhere.Records) -> D:
    """What the bank statement transferred to the tax office for the months handled elsewhere."""
    months = records.business.months

    return sum(
        (each.amount for each in records.transfers if each.payee == elsewhere.TAX_OFFICE and each.covers in months),
        D(0),
    )


def brought_over_zus(
    records: elsewhere.Records, *, left_out: tuple[datetime.date, ...] = ()
) -> list[elsewhere.Transfer]:
    """The bank statement's transfers to ZUS that the wizard brings over: those for the months
    handled elsewhere of the first month's year, but those `left_out`; the year before's December
    where it was paid in the first month's year; and the year before's rozliczenie."""
    first = records.business.first_month
    december = datetime.date(first.year - 1, 12, 1)
    earlier = [month for month in records.business.months if month.year == first.year and month not in left_out]

    return [
        each
        for each in records.transfers
        if each.payee == elsewhere.ZUS
        and (
            (each.covers in earlier and each.settles is None)
            or (each.covers == december and each.day.year == first.year)
            or each.settles == first.year - 1
        )
    ]


def dra_table(records: elsewhere.Records, *, unworked: tuple[datetime.date, ...] = ()) -> list[TableRow]:
    """Check DRAs' table as the records give it, every figure Work Another Day's agreeing with the
    DRA's but what was paid, which is the bank statement's. For each month's latest DRA, the year
    before's December's included: its składka zdrowotna (not December's, whose przychód isn't kept
    here); its składki społeczne; what was paid for it, nothing where nothing was; and on April's,
    the rozliczenie of the year before against what was paid on it. A month `unworked`, insured in
    part, has no składki społeczne worked out here and no payment recorded."""
    first = records.business.first_month
    december = datetime.date(first.year - 1, 12, 1)
    latest: dict[datetime.date, elsewhere.eplatnik.Declared] = {}
    for each in sorted(records.dras, key=lambda each: each.number):
        latest[each.month] = each

    rows = []
    for month, declared in latest.items():
        if month != december and month.year != first.year:
            continue

        own = declared.insurances + declared.funds + declared.health
        if month != december:
            rows.append((month, "Składka zdrowotna", declared.health, declared.health))
        social = own - declared.health
        if month in unworked:
            rows.extend([(month, "Społeczne + FP + FS", social, None), (month, "Paid", own, None)])
            continue

        rows.append((month, "Społeczne + FP + FS", social, social))
        paid = zus_paid(records, month)
        rows.append((month, "Paid", own, sum((each.amount for each in paid), D(0)) if paid else None))
        if declared.settles:
            settled = [each.amount for each in records.transfers if each.settles == december.year]
            rows.append((month, "Rozliczenie", declared.total - own, sum(settled, D(0))))

    return sorted(rows)


def tax_office_table(records: elsewhere.Records) -> list[TableRow]:
    """Check e-Urząd Skarbowy's table as the records give it, Work Another Day's ryczałt agreeing with
    the tax office's: for each month handled elsewhere, its Ryczałt against the ryczałt worked out,
    and the Wpłata for it, where there is any, against the same."""
    rows = []
    for month in records.business.months:
        due = sum((-each.amount for each in records.taxes if each.month == month and each.kind == ppe.RYCZALT), D(0))
        paid = [each.amount for each in records.taxes if each.month == month and each.kind == ppe.PAYMENT]
        if due:
            rows.append((month, "Ryczałt", due, due))
        if paid:
            rows.append((month, "Paid", sum(paid, D(0)), due))

    return sorted(rows)


def reliefs(taxpayer: elsewhere.Taxpayer) -> dict[str, str]:
    """The ZUS reliefs ticked as the seller's forms send them, as the taxpayer took them."""
    ticked = {}
    if taxpayer.ulga:
        ticked["ulga_na_start"] = "on"
    if taxpayer.preferential:
        ticked["preferential_contributions"] = "on"

    return ticked


def month_field(month: datetime.date) -> str:
    return f"{month:%Y-%m}"


class JourneyTestCase(TestCase):
    """A persona's account seeded as seed_dev seeds it, with the fakes on in a database of their
    own, and the steps of its journey as a user takes them, each against its records."""

    persona: ClassVar[str]
    publisher: Publisher

    def setUp(self) -> None:
        super().setUp()

        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.path = pathlib.Path(directory) / "fakes.sqlite3"
        self.enterContext(override_settings(FAKE_SUBMISSIONS=True, FAKES_DB_PATH=self.path))

    # The seed and the records.

    def _seed(self, day: datetime.date) -> None:
        """Seed the persona's account on `day` as seed_dev does (`_elsewhere`), NBP's rates published
        on every weekday up to it, and log in holding a data key, as logging in leaves one. The seed
        says nothing: every history billing in EUR has its FX differences. The holidays the pages
        ask for are none."""
        for country in ("PL", "DE"):
            for year in range(day.year - 1, day.year + 2):
                self.publisher.add_country_year(country, year)

        when = day
        while when.year >= day.year - 1:
            if when.weekday() < 5:
                self.publisher.add_rate("EUR", when, f"{rate(when):.4f}")
            when -= datetime.timedelta(days=1)

        persona = elsewhere.persona(self.persona)
        self.user = User.objects.create_user(username=persona.username, email=persona.email, password="dev")
        out = io.StringIO()
        command = seed_dev.Command(stdout=out)
        command.today = day
        command._elsewhere(self.user, persona, start=True)

        assert out.getvalue() == ""
        log_in(self.client, self.user)

    def _records(self) -> elsewhere.Records:
        """The persona's records as Your business elsewhere on /fake/ shows them today."""
        history = elsewhere.kept().history(self.user)
        assert history is not None

        return history.as_of(today_in_poland())

    def _download(self, name: str) -> SimpleUploadedFile:
        """A document from Your business elsewhere on /fake/, as the file a user would choose."""
        response = self.client.get(reverse(name))
        assert response.status_code == 200, name
        filename = response["Content-Disposition"].split('filename="')[1].rstrip('"')

        return SimpleUploadedFile(filename, response.content, content_type=response["Content-Type"])

    def _advance(self, day: datetime.date) -> None:
        """Move the business clock to `day` on /fake/."""
        response = self.client.post(reverse("fake_clock_advance"), {"day": day.isoformat()})

        assert said(response) == [f"Today is {day:%-d %b %Y}."]

    def _press(self, url: str, button: str, /, **typed: str | SimpleUploadedFile) -> Response:
        """Open the page at `url` and press the button labelled `button` (`_press_on`)."""
        return self._press_on(self.client.get(url), url, button, **typed)

    def _press_on(self, page: Response, url: str, button: str, /, **typed: str | SimpleUploadedFile) -> Response:
        """Press the button labelled `button` on `page`, the page at `url` as drawn, its form sent where
        the button or the form sends it, or else to the page itself, with what is `typed`, each a
        field of that form a person can fill in, and every other field as drawn. A file chosen among
        what is typed goes only where the form is sent as one."""
        sent = pressed(page, button)
        assert typed.keys() <= sent.names, f"{button} sends no {sorted(typed.keys() - sent.names)}"
        if any(isinstance(value, SimpleUploadedFile) for value in typed.values()):
            assert sent.enctype == "multipart/form-data", f"{button} sends no file"

        return self.client.post(sent.action or url, {**sent.fields, **typed})

    # The setup wizard.

    def _set_up(self, records: elsewhere.Records, *, later: tuple[str, ...] = ()) -> Seller:
        """Send the setup wizard with the persona's details as its records state them: the business
        and its owner, taxes on ryczałt from the first month, About you, the ZUS answers, and the
        client the persona invoices most with a contract in days at 12%, each step `later` left for
        later."""
        business = records.business
        taxpayer = records.taxpayer
        address = taxpayer.address
        number = f"{address.building}/{address.unit}" if address.unit else address.building
        clients = collections.Counter(sale.client for sale in business.sales)
        client = clients.most_common(1)[0][0] if clients and "client" not in later else None
        first = business.first_month

        data: dict[str, object] = {
            "country": "PL",
            "jdg": "yes",
            "nip": taxpayer.nip,
            "name": taxpayer.business_name,
            "address": f"{address.street} {number}\n{address.postcode} {address.town}",
            "invoicing_enabled": "1",
            "email": self.user.email,
            "regon": taxpayer.regon,
            "first_name": taxpayer.first_name,
            "last_name": taxpayer.last_name,
            "business_started_on": taxpayer.started.isoformat(),
            "taxes_enabled": "1",
            "tax_form": "ryczalt",
            "first_month_month": str(first.month),
            "first_month_year": str(first.year),
            "date_of_birth": taxpayer.born.isoformat(),
            "pesel": taxpayer.pesel,
            **taxpayer.home,
            "kod_urzedu": taxpayer.tax_office,
            "short_name": taxpayer.short_name,
            "zus_account": taxpayer.zus_account,
            "reliefs_excluded": "yes" if taxpayer.excluded else "no",
            **reliefs(taxpayer),
            "chorobowe": "1" if taxpayer.chorobowe else "",
            "later": list(later),
        }
        if client is not None:
            data |= {
                "buyer-name": client.name,
                "buyer-country": client.country,
                "buyer-address": client.address,
                "buyer-tax_id": client.tax_number,
                "start_date": first.isoformat(),
                "end_date": f"{first.year + 1}-12-31",
                "unit": "day",
                "max_working_days": "220",
                "rate": "1000",
                "currency": client.currency,
                "ryczalt_rate": RATE,
            }

        response = self.client.post(reverse("setup"), data)

        assert response.status_code == 302, response.context and response.context.get("errors")
        seller = Seller.objects.get(user=self.user)
        assert joining.applies(seller)

        return seller

    def _choose_reliefs(self, seller: Seller, taxpayer: elsewhere.Taxpayer) -> None:
        """Tick the reliefs the taxpayer took on the seller's page, and Save."""
        edit = reverse("seller_edit", kwargs={"pk": seller.pk})
        response = self._press(edit, "Save", **reliefs(taxpayer))

        assert response.status_code == 302, response.context and response.context.get("errors")
        assert response["Location"] == edit

    # The joining mid-year wizard's steps.

    def _url(self, name: str, seller: Seller) -> str:
        return reverse(name, kwargs={"pk": seller.pk})

    def _continue(self, seller: Seller, name: str, then: str, query: str = "", **typed: str) -> None:
        """Open a step (at `query`, an answer chosen) and press Continue with what is `typed`, every
        other field as drawn: saved, it opens the step `then`."""
        response = self._press(f"{self._url(name, seller)}{query}", "Continue", **typed)

        self._assert_opens(seller, response, then)

    def _continue_on(self, page: Response, seller: Seller, name: str, then: str) -> None:
        """Press Continue on a step's page as an import drew it (`page`): it opens the step `then`."""
        self._assert_opens(seller, self._press_on(page, self._url(name, seller), "Continue"), then)

    def _assert_opens(self, seller: Seller, response: Response, then: str) -> None:
        assert response.status_code == 302, response.context and response.context.get("errors")
        assert response["Location"] == self._url(then, seller)

    def _first_month(self, seller: Seller, month: datetime.date, then: str = "joining_revenue") -> None:
        self._continue(seller, "joining_first_month", then, first_month=month_field(month))

    def _earlier_revenue(self, seller: Seller, way: str) -> None:
        """Answer where the register was kept: the way in for it opens, or the check for none."""
        then = "joining_revenue_check" if way == "none" else "joining_revenue_entries"
        self._continue(seller, "joining_revenue", then, query=f"?from={way}")

    def _on_way_in(self, seller: Seller, way: str, button: str, **typed: str | SimpleUploadedFile) -> list[str]:
        """Press a button of Earlier revenue's way in for `way`, which comes back to the way in, and
        give what the step said."""
        url = f"{self._url('joining_revenue_entries', seller)}?from={way}"
        response = self._press(url, button, **typed)

        assert response.status_code == 302, response.context and response.context.get("errors")
        assert response["Location"].startswith(url)
        return said(response)

    def _upload_register(self, seller: Seller) -> list[str]:
        """Upload the previous program's JPK_EWP from /fake/."""
        return self._on_way_in(seller, "app", "Upload", file=self._download("fake_elsewhere_register"))

    def _save_token(self, seller: Seller) -> None:
        assert self._on_way_in(seller, "ksef", "Save token", ksef_token="any token") == ["Token saved."]

    def _import_from_ksef(self, seller: Seller) -> list[str]:
        return self._on_way_in(seller, "ksef", "Import from KSeF")

    def _add_entry(self, seller: Seller, *, difference: bool, **typed: str) -> None:
        """Press Add entry with its Type chosen and what is `typed`. Choosing the Type hides the
        other Type's fields, and an invoice in PLN hides Paid on (static/js/joining-revenue.js); a
        field hidden sends nothing."""
        url = f"{self._url('joining_revenue_entries', seller)}?from=typed"
        page = self.client.get(url)
        sent = pressed(page, "Add entry")
        fields = {**sent.fields, "difference": "1" if difference else "", **typed}
        drawn = lxml.html.fromstring(page.content.decode())
        hidden = elements(drawn, "//*[@data-kind != $kind]//*[@name]", kind="difference" if difference else "invoice")
        if difference or fields.get("currency") == "PLN":
            hidden += elements(drawn, "//*[@data-foreign]//*[@name]")
        for each in hidden:
            fields.pop(each.get("name", ""), None)

        response = self.client.post(sent.action or url, fields)

        assert response.status_code == 302, response.context and response.context.get("errors")
        assert response["Location"].startswith(url)

    def _add_invoices(self, seller: Seller, invoices: list[elsewhere.Issued]) -> None:
        """Type each invoice in with Add entry, as the Invoices issued elsewhere card lists it: its
        number, revenue date, net amount in its currency, rate, and the day it was paid where Paid
        on shows."""
        for issued in invoices:
            sale = issued.sale
            typed = {
                "document": sale.number,
                "revenue_date": sale.revenue_on.isoformat(),
                "amount": f"{sale.amount}",
                "currency": sale.currency,
                "rate": f"{sale.rate:.2f}",
            }
            if issued.paid_on is not None:
                typed["paid_on"] = issued.paid_on.isoformat()

            self._add_entry(seller, difference=False, **typed)

    def _add_differences(self, seller: Seller, rows: list[elsewhere.Row]) -> None:
        """Type each FX difference of the previous register in with Add entry as an FX difference:
        the invoice's number, the day it was paid, and the amount in PLN."""
        for row in rows:
            self._add_entry(
                seller,
                difference=True,
                document=row.document,
                revenue_date=row.revenue_on.isoformat(),
                amount=f"{row.amount}",
                rate=f"{row.rate:.2f}",
            )

    def _record_payments(self, seller: Seller, way: str, invoices: list[elsewhere.Issued]) -> None:
        """Open each invoice's entry from the entries listed under the way in for `way`, and Record
        payment with the day the card says it was paid."""
        url = f"{self._url('joining_revenue_entries', seller)}?from={way}"
        listed = lxml.html.fromstring(self.client.get(url).content.decode())
        for issued in invoices:
            [link] = elements(listed, "//table//a[normalize-space() = $number]", number=issued.sale.number)
            entry = link.get("href", "")
            assert issued.paid_on is not None
            response = self._press(entry, "Record payment", paid_on=issued.paid_on.isoformat())

            assert response.status_code == 302, said(response)
            assert response["Location"] == entry
            assert said(response) == []

    def _check_revenue(self, seller: Seller, records: elsewhere.Records, then: str) -> None:
        """Continue from the way in, or the question where there is none, to the check, which lists
        every month handled elsewhere with the records' count and przychód; then Continue."""
        rows = earlier_rows(records)
        expected = []
        for month in records.business.months:
            held = [row for row in rows if row.revenue_on.replace(day=1) == month]
            expected.append((month, len(held), sum((row.amount for row in held), D(0))))

        seller.refresh_from_db()
        if seller.joining_register_kept != "none":
            self._continue(seller, "joining_revenue_entries", "joining_revenue_check")
        page = self.client.get(self._url("joining_revenue_check", seller))

        assert [(each.month, each.count, each.revenue) for each in page.context["months"]] == expected
        self._continue(seller, "joining_revenue_check", then)

    def _paid_for_year_before(self, seller: Seller, records: elsewhere.Records, then: str) -> None:
        """December's składki and the rozliczenie as the bank statement has them: December's tick
        where it was paid in December itself, the rozliczenie left empty where none was paid."""
        year = records.business.first_month.year - 1
        [december] = zus_paid(records, datetime.date(year, 12, 1))
        typed = (
            {"december_month": month_field(december.day), "december_amount": f"{december.amount}"}
            if december.day.year > year
            else {"december_amount": "", "december_none": "1"}
        )
        settlement = [each for each in records.transfers if each.settles == year]
        typed |= (
            {"settlement_month": month_field(settlement[0].day), "settlement_amount": f"{settlement[0].amount}"}
            if settlement
            else {"settlement_amount": ""}
        )

        self._continue(seller, "joining_year_before", then, **typed)

    def _paid_to_zus(self, seller: Seller, records: elsewhere.Records) -> str:
        """Paid to ZUS answered against the bank statement: Yes where every month shows the
        statement's amount and month, otherwise No, each month that differs saved in its dialog with
        the statement's, a month not paid yet emptied, and Continue pressed on the page the last
        dialog came back to. A month without a Change has no dialog. Gives the answer."""
        url = self._url("joining_zus", seller)
        page = self.client.get(f"{url}?paid=no")
        changed = False
        for month in records.business.months:
            dialog = f"change-{month:%m}-dialog"
            if f'id="{dialog}"' not in page.content.decode():
                continue

            sent = pressed(page, "Save", within=dialog)
            amount, paid_in = f"amount_{month:%m}", f"paid_in_{month:%m}"
            paid = zus_paid(records, month)
            typed = {
                amount: f"{sum(each.amount for each in paid)}" if paid else "",
                paid_in: month_field(max(each.day for each in paid)) if paid else sent.fields[paid_in],
            }
            if all(sent.fields[field] == value for field, value in typed.items()):
                continue

            response = self.client.post(sent.action or url, {**sent.fields, **typed})
            assert response.status_code == 302, response.context and response.context.get("errors")
            page = self.client.get(response["Location"])
            changed = True

        if not changed:
            self._continue(seller, "joining_zus", "joining_dras", query="?paid=yes")
            return "yes"

        self._continue_on(page, seller, "joining_zus", "joining_dras")

        return "no"

    def _check_dras(self, seller: Seller, then: str) -> tuple[joining.Difference, ...]:
        """Import the DRAs from /fake/ in Check DRAs, give its differences table, and Continue from the
        page the import drew."""
        response = self._press(self._url("joining_dras", seller), "Import", file=self._download("fake_elsewhere_dras"))

        assert response.status_code == 200
        assert "refusal" not in response.context, response.context["refusal"]
        self._continue_on(response, seller, "joining_dras", then)

        return response.context["differences"]

    def _ryczalt_paid(self, seller: Seller, records: elsewhere.Records) -> str:
        """Ryczałt paid answered against the bank statement: Yes where its total is the one worked
        out, otherwise No with the statement's total. Gives the answer."""
        worked_out = self.client.get(self._url("joining_ryczalt", seller)).context["held"].total
        paid = tax_paid(records)
        answer = "yes" if paid == worked_out else "no"
        typed = {"total_paid": f"{paid}"} if answer == "no" else {}

        self._continue(seller, "joining_ryczalt", "joining_tax_office", query=f"?paid={answer}", **typed)

        return answer

    def _check_tax_office(self, seller: Seller) -> Response:
        """Import the tax account from /fake/ in Check e-Urząd Skarbowy; the step drawn with its
        result or why the file was refused."""
        url = self._url("joining_tax_office", seller)
        response = self._press(url, "Import", file=self._download("fake_elsewhere_payments"))

        assert response.status_code == 200
        return response

    def _done(self, seller: Seller) -> joining.BroughtOver:
        """The Done page's Brought over, every required step done."""
        response = self.client.get(self._url("joining_done", seller))

        assert response.status_code == 200
        assert not response.context["progress"].left
        return response.context["brought"]

    def _assert_brought_over(
        self,
        records: elsewhere.Records,
        brought: joining.BroughtOver,
        *,
        ryczalt: D | None,
        left_out: tuple[datetime.date, ...] = (),
    ) -> None:
        """The Done page's Brought over states the records: the entries of the months handled
        elsewhere and their przychód, the FX differences dated before the first month counted and
        those dated in it not; the składki the bank statement paid for those months but the ones
        `left_out`, for the year before's December and its rozliczenie, as one payment for each
        month's, the wizard recording a month's składki as one amount however many transfers made
        it up; and the ryczałt paid, `ryczalt`."""
        rows = earlier_rows(records)
        transfers = brought_over_zus(records, left_out=left_out)

        assert (brought.entries, brought.revenue) == (len(rows), sum((row.amount for row in rows), D(0)))
        assert brought.contributions is not None
        assert len(brought.contributions) == len({(each.covers, each.settles) for each in transfers})
        assert brought.contributions_paid == sum((each.amount for each in transfers), D(0))
        assert brought.ryczalt == ryczalt

    # The year after.

    def _file(self, seller: Seller, year: int) -> tuple[list[tuple[datetime.date, str, D]], D]:
        """Produce and send the year's JPK_EWP and PIT-28 to the fakes, and give what they received:
        the JPK_EWP's rows (revenue date, document and przychód) and the PIT-28's P_236."""
        page = {"pk": seller.pk, "year": year}
        produced = self.client.post(reverse("filing_create", kwargs=page))
        assert said(produced) == [], said(produced)
        filing = Filing.objects.get(seller=seller, year=year)
        sent = self.client.post(reverse("filing_send", kwargs={"pk": filing.pk}), {"revenue": "0"})
        assert sent.status_code == 200, sent.content
        filing.refresh_from_db()
        jpk = fake_gateway.Gateway(self.path).xml(filing.reference_number, owner=self.user.pk)
        assert jpk is not None
        rows = [
            (
                datetime.date.fromisoformat(row.findtext("{*}K_3") or ""),
                row.findtext("{*}K_4") or "",
                D(row.findtext("{*}K_8") or ""),
            )
            for row in etree.fromstring(jpk).iterfind("{*}EWPWiersz")
        ]

        produced = self.client.post(reverse("tax_return_create", kwargs=page), {"pouczenia": "on", "after": ""})
        assert said(produced) == [], said(produced)
        tax_return = TaxReturn.objects.get(seller=seller, year=year)
        sent = self.client.post(reverse("tax_return_send", kwargs={"pk": tax_return.pk}), {"revenue": "0"})
        assert sent.status_code == 200, sent.content
        tax_return.refresh_from_db()
        pit28 = fake_edeklaracje.Edeklaracje(self.path).xml(tax_return.reference_number, owner=self.user.pk)
        assert pit28 is not None

        return rows, D(etree.fromstring(pit28).findtext(".//{*}P_236") or "")

    def _assert_filed(
        self, records: elsewhere.Records, filed: tuple[list[tuple[datetime.date, str, D]], D], *, ryczalt: D
    ) -> None:
        """The JPK_EWP filed for the joining year holds every row of the records of that year, the FX
        differences included, the one dated in the first month among them; the PIT-28's ryczałt paid
        (P_236) is `ryczalt`, the ryczałt brought over, in whole złoty."""
        rows, p236 = filed
        year = records.business.first_month.year
        expected = [
            (row.revenue_on, row.document, row.amount) for row in records.register if row.revenue_on.year == year
        ]

        assert collections.Counter(rows) == collections.Counter(expected)
        assert any(
            row.kind == Kind.DIFFERENCE and row.revenue_on >= records.business.first_month for row in records.register
        )
        assert p236 == ewidencja.whole_zlote(ryczalt)


class AgnieszkaTests(JourneyTestCase):
    """joiner-ksef: earlier revenue from KSeF plus typed entries, every figure clean."""

    persona = "joiner-ksef"

    def _join(self) -> tuple[Seller, elsewhere.Records]:
        """Seed on 4 December, set up, and walk every step: KSeF's invoices imported from April, each
        in EUR given the day it was paid on its entry, but the one corrected later; those before and
        the correction typed in, each in EUR with the day it was paid, so Work Another Day works out
        their FX differences; the FX differences on the corrected invoice and on the invoice of the
        year before typed in, as the guide says; December 2025 and its rozliczenie as the bank
        statement says; Paid to ZUS and Ryczałt paid answered against the bank statement; each check
        imported."""
        self._seed(SEEDED)
        records = self._records()
        seller = self._set_up(records)
        self._first_month(seller, records.business.first_month)

        self._earlier_revenue(seller, "ksef")
        self._save_token(seller)
        imported = self._import_from_ksef(seller)
        of_year = [each for each in records.sales if each.sale.revenue_on.year == SEEDED.year]
        in_ksef = [each for each in of_year if each.ksef_number and not each.sale.corrects]
        [correction] = [each for each in of_year if each.sale.corrects]
        assert imported == [
            (
                f"Added {len(in_ksef)} entries. This invoice could not be imported. Add it yourself: "
                f"{correction.sale.number}. Enter the payment date on each foreign-currency invoice."
            )
        ]
        corrected = correction.sale.corrects
        self._record_payments(
            seller,
            "ksef",
            [
                each
                for each in in_ksef
                if each.sale.currency != "PLN" and each.paid_on is not None and each.sale.number != corrected
            ],
        )
        self._add_invoices(
            seller,
            [
                dataclasses.replace(each, paid_on=None) if each.sale.number == corrected else each
                for each in of_year
                if each not in in_ksef
            ],
        )
        worked_out = {each.sale.number for each in of_year} - {corrected}
        self._add_differences(
            seller,
            [
                row
                for row in records.register
                if row.kind == Kind.DIFFERENCE and row.revenue_on.year == SEEDED.year and row.document not in worked_out
            ],
        )
        self.unpaid = self.client.get(self._url("joining_revenue_check", seller)).context["unpaid"]
        self._check_revenue(seller, records, "joining_year_before")
        self._paid_for_year_before(seller, records, "joining_zus")
        self.zus = self._paid_to_zus(seller, records)
        self.dras = self._check_dras(seller, "joining_ryczalt")
        self.ryczalt = self._ryczalt_paid(seller, records)
        self.tax_office = self._check_tax_office(seller)
        self._continue_on(self.tax_office, seller, "joining_tax_office", "joining_done")
        self.brought = self._done(seller)

        return seller, records

    def test_every_figure_matches_and_the_year_files_in_january(self) -> None:
        """The check notes no invoice without a payment date; Paid to ZUS and Ryczałt paid show the
        bank statement, so both are answered Yes; every row of the DRAs and of the tax account
        matches, the month paid in two transfers named; the Done page states the records; in
        January the JPK_EWP holds every row of 2026 and the PIT-28 the ryczałt paid."""
        with today_is(SEEDED):
            seller, records = self._join()
            self._advance(JANUARY)
            filed = self._file(seller, SEEDED.year)

        assert self.unpaid == 0
        assert self.zus == "yes"
        assert table(self.dras) == dra_table(records)
        assert differing(self.dras) == set()
        assert self.ryczalt == "yes"
        assert table(self.tax_office.context["differences"]) == tax_office_table(records)
        assert differing(self.tax_office.context["differences"]) == set()
        assert self.tax_office.context["imported"] == (
            f"Ryczałt paid set to {money(tax_paid(records))}. Several payments for "
            f"{records.business.tax_split:%B %Y}: counted at the ryczałt worked out here."
        )
        self._assert_brought_over(records, self.brought, ryczalt=tax_paid(records))
        self._assert_filed(records, filed, ryczalt=tax_paid(records))

    def test_the_joining_year_settles_its_health_contribution_as_blok_xii_does(self) -> None:
        """In January, the rozliczenie składki zdrowotnej the Overview states for 2026 is worked out as
        the fake's blok XII works out the year before's: 9% of the year's base, rounded once, the base
        being the twelve months times the share of the wage of the band the year ended in, the band
        of the last DRA filed elsewhere; less the year's monthly contributions."""
        with today_is(SEEDED):
            seller, records = self._join()
            self._advance(JANUARY)
            schedule = obligations.schedule(seller, SEEDED.year, set())

        tables = elsewhere._Tables()
        [ended] = [each for each in records.dras if each.month == records.business.months[-1]]
        [band] = [
            band
            for band in (elsewhere.LOWER, elsewhere.MIDDLE, elsewhere.UPPER)
            if tables.health_base(SEEDED.year, band) == ended.health_base
        ]
        owed = elsewhere._percent(tables.year_health_base(SEEDED.year, band, 12), elsewhere.HEALTH_RATE)
        assert schedule.health_monthly is not None
        assert schedule.health_provision == owed - schedule.health_monthly


class TomaszTests(JourneyTestCase):
    """joiner-jpk: earlier revenue by JPK_EWP upload, every difference planted, a tax payment pending."""

    persona = "joiner-jpk"

    def _join(self, day: datetime.date) -> tuple[Seller, elsewhere.Records]:
        """Seed on `day`, set up, and walk every step: the register uploaded, and the FX difference of
        the invoice paid in the first month, not in the file, typed in; December 2025 as the bank
        statement says, the rozliczenie refunded and so left empty; Paid to ZUS and Ryczałt paid
        answered against the bank statement; Check DRAs imported; Check e-Urząd Skarbowy imported
        while the last payment is Oczekująca, then again once the clock has passed the day it is
        booked. Keeps the records as of `day`, which Check DRAs was walked with, and gives the
        seller and the records as of the day the clock was moved to."""
        self._seed(day)
        self.seeded = records = self._records()
        business = records.business
        seller = self._set_up(records)
        self._first_month(seller, business.first_month)

        self._earlier_revenue(seller, "app")
        self.uploaded = self._upload_register(seller)
        self.after_file = [row for row in records.register if row.entered_on >= business.first_month]
        self._add_differences(seller, self.after_file)
        self._check_revenue(seller, records, "joining_year_before")
        self._paid_for_year_before(seller, records, "joining_zus")
        self.zus = self._paid_to_zus(seller, records)
        self.dras = self._check_dras(seller, "joining_ryczalt")
        self.ryczalt = self._ryczalt_paid(seller, records)
        self.pending = self._check_tax_office(seller)
        history = elsewhere.kept().history(self.user)
        assert history is not None
        self._advance(max(each.settled_on for each in history.booked if each.settled_on is not None))
        self.tax_office = self._check_tax_office(seller)
        self._continue_on(self.tax_office, seller, "joining_tax_office", "joining_done")
        self.brought = self._done(seller)

        return seller, self._records()

    def _assert_planted(self, records: elsewhere.Records) -> D:
        """What the journey met is what the persona plants, and nothing else; gives the ryczałt
        brought over. `records` are as of the day the clock was moved to.

        - The register's rows of the year come in, the year before's left out; its FX differences
          keep their sign, gains and losses, beside the one typed in.
        - Paid to ZUS is answered No, the months short and in two transfers typed in as paid.
        - Check DRAs, against the records it was walked with, names January's payment 100.00 short
          and March's two transfers, which come to less than the DRA, and every other row matches;
          April's health contribution is its korekta's.
        - Ryczałt paid is answered No, February never paid.
        - Check e-Urząd Skarbowy refuses the file while the last payment is Oczekująca; once it is
          booked, every row matches, and February, whose Ryczałt the file holds with no payment, is
          counted as not paid, so the total is the bank statement's.
        """
        year = records.business.first_month.year
        january, february, march, april = (datetime.date(year, month, 1) for month in (1, 2, 3, 4))
        in_file = [row for row in records.register_rows if row.revenue_on.year == year]
        of_year = [row for row in records.register if row.kind == Kind.DIFFERENCE and row.revenue_on.year == year]
        differences = RegisterEntry.objects.filter(
            seller__user=self.user, kind=RegisterEntry.Kind.DIFFERENCE
        ).values_list("amount", flat=True)

        assert self.uploaded == [
            f"Added {len(in_file)} entries. Left out 1 row from other months or already in the register."
        ]
        assert [row.kind for row in self.after_file] == [Kind.DIFFERENCE]
        assert sorted(differences) == sorted(row.amount for row in of_year)
        assert {amount > 0 for amount in differences} == {True, False}

        assert self.zus == "no"
        assert table(self.dras) == dra_table(self.seeded)
        assert differing(self.dras) == {(january, "Paid"), (march, "Paid")}
        [corrected] = [each for each in self.seeded.dras if each.month == april and each.number == "02"]
        assert [each.theirs for each in self.dras if each.month == april and each.what == "Składka zdrowotna"] == [
            corrected.health
        ]

        assert self.ryczalt == "no"
        assert "Oczekująca" in self.pending.context["refusal"]
        assert [each.kind for each in records.taxes if each.month == february] == [ppe.RYCZALT]
        assert table(self.tax_office.context["differences"]) == tax_office_table(records)
        assert differing(self.tax_office.context["differences"]) == set()
        assert self.tax_office.context["imported"] == (
            f"Ryczałt paid set to {money(tax_paid(records))}. No payment in the file for {february:%B %Y}: counted "
            "as not paid."
        )

        return tax_paid(records)

    def test_on_4_december_only_the_planted_differences_show_and_the_year_files_in_january(self) -> None:
        """Every plant met as planted and nothing else (`_assert_planted`); the Done page states the
        records; in January the JPK_EWP holds every row of 2026 and the PIT-28 the ryczałt brought
        over."""
        with today_is(SEEDED):
            seller, records = self._join(SEEDED)
            self._advance(JANUARY)
            filed = self._file(seller, SEEDED.year)

        ryczalt = self._assert_planted(records)
        self._assert_brought_over(records, self.brought, ryczalt=ryczalt)
        self._assert_filed(records, filed, ryczalt=ryczalt)

    def test_on_2_june_only_the_planted_differences_show(self) -> None:
        """Early in the first month a seed starts a history in: every plant is in by then, and met as
        planted and nothing else (`_assert_planted`); the Done page states the records."""
        with today_is(JUNE):
            _, records = self._join(JUNE)

        ryczalt = self._assert_planted(records)
        self._assert_brought_over(records, self.brought, ryczalt=ryczalt)


class KasiaTests(JourneyTestCase):
    """joiner-typed: entries typed in at two rates, started part way through February."""

    persona = "joiner-typed"

    def test_two_rates_leave_the_ryczalt_steps_out_and_the_rest_matches(self) -> None:
        """Every invoice typed in, the workshop at 8.5%, which the check names as outside the
        contract's rate; Ryczałt paid and Check e-Urząd Skarbowy not needed, so Check DRAs leads to
        Done; Paid to ZUS answered No, the unpaid November emptied, February, insured in part,
        without a Change; every row of the DRAs matches, February's with no składki społeczne
        worked out; the Done page states the records but February's składki, which can't be
        recorded here, and nothing of ryczałt paid, none being recorded on the months' pages."""
        with today_is(SEEDED):
            self._seed(SEEDED)
            records = self._records()
            business = records.business
            february = business.months[0]
            seller = self._set_up(records)
            self._first_month(seller, business.first_month)

            self._earlier_revenue(seller, "typed")
            self._add_invoices(
                seller,
                [each for each in records.sales if business.months[0] <= each.sale.revenue_on < business.first_month],
            )
            mismatch = self.client.get(self._url("joining_revenue_check", seller)).context["mismatch"]
            self._check_revenue(seller, records, "joining_zus")
            zus = self._paid_to_zus(seller, records)
            dras = self._check_dras(seller, "joining_done")
            not_needed = [
                self.client.get(self._url(name, seller)).status_code
                for name in ("joining_ryczalt", "joining_tax_office")
            ]
            brought = self._done(seller)

        [workshop] = [each.sale for each in records.sales if each.sale.rate == elsewhere.OTHER_SERVICES]
        assert mismatch.rates == ((elsewhere.OTHER_SERVICES, (workshop.revenue_on.replace(day=1),)),)
        assert zus == "no"
        assert table(dras) == dra_table(records, unworked=(february,))
        assert differing(dras) == {(february, "Społeczne + FP + FS"), (february, "Paid")}
        assert not_needed == [404, 404]
        self._assert_brought_over(records, brought, left_out=(february,), ryczalt=D(0))


class PawelTests(JourneyTestCase):
    """joiner-none: no earlier revenue, About you, ZUS, Client and Contract set up later."""

    persona = "joiner-none"

    def test_the_reliefs_chosen_later_make_paid_to_zus_answerable_and_the_rest_matches(self) -> None:
        """Set up with four steps left for later, so Paid to ZUS says the reliefs are not chosen
        until the seller's page chooses them; no revenue, so Ryczałt paid stores 0; Paid to ZUS
        answered No, the unpaid November emptied; every row of the DRAs matches; there is no tax
        account to download, so Check e-Urząd Skarbowy is passed by; the Done page states the
        records."""
        with today_is(SEEDED):
            self._seed(SEEDED)
            records = self._records()
            seller = self._set_up(records, later=("about-you", "zus", "client", "contract"))
            self._first_month(seller, records.business.first_month)

            self._earlier_revenue(seller, "none")
            self._check_revenue(seller, records, "joining_zus")
            unanswerable = self.client.get(self._url("joining_zus", seller)).context["reason"]
            self._choose_reliefs(seller, records.taxpayer)
            zus = self._paid_to_zus(seller, records)
            dras = self._check_dras(seller, "joining_ryczalt")
            ryczalt = self._ryczalt_paid(seller, records)
            payments = self.client.get(reverse("fake_elsewhere_payments")).status_code
            self._continue(seller, "joining_tax_office", "joining_done")
            brought = self._done(seller)

        assert unanswerable == obligations.NO_RELIEFS
        assert zus == "no"
        assert table(dras) == dra_table(records)
        assert differing(dras) == set()
        assert ryczalt == "yes"
        assert payments == 404
        self._assert_brought_over(records, brought, ryczalt=D(0))


class OlaTests(JourneyTestCase):
    """joiner-january: first month January 2027, December 2026 paid in December."""

    persona = "joiner-january"

    def test_december_paid_in_december_finishes_the_wizard_with_nothing_brought_over(self) -> None:
        """Seeded on 4 December and set up on 4 January: First month and Paid for 2026 alone, the
        latter answered with the tick for December paid in December, which leads to Done; nothing
        is brought over."""
        with today_is(SEEDED):
            self._seed(SEEDED)
            self._advance(JANUARY)
            records = self._records()
            seller = self._set_up(records)
            self._first_month(seller, records.business.first_month, then="joining_year_before")
            self._paid_for_year_before(seller, records, "joining_done")
            steps = [step.url_name for step in joining.progress(seller).steps]
            brought = self._done(seller)

        assert steps == ["joining_first_month", "joining_year_before"]
        assert brought_over_zus(records) == []
        assert (brought.entries, brought.revenue, brought.contributions, brought.ryczalt) == (None, None, (), None)
