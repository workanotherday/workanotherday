"""/design/: every shared component, served only in development to anyone (wad/design.py), and the
date format its tables print."""

import datetime
import re
import runpy
from typing import TYPE_CHECKING

from django.contrib.auth.models import User
from django.test import SimpleTestCase, TestCase, override_settings
from lxml.html import document_fromstring

from wad import design
from wad.design import DIFFERENCES, EMAILS, ERRORS, OUTCOMES
from wad.templatetags.money import money
from wad.templatetags.wad_filters import short_date
from wad.tests.clock import today_is

if TYPE_CHECKING:
    from lxml.html import HtmlElement


class ImportTests(SimpleTestCase):
    """No query is allowed in this class of test, as a database not migrated yet could answer none."""

    @override_settings(FAKE_CLOCK=True, FAKE_TODAY=datetime.date(2027, 1, 15))
    def test_importing_it_reads_no_clock(self) -> None:
        """The URLs import it before `migrate` has made the clock's table, so a specimen whose date
        defaulted to now stopped a new database started on WAD_FAKE_TODAY from being made."""
        assert runpy.run_path(design.__file__)["ERRORS"] == ERRORS


class DesignPageTests(TestCase):
    def test_it_is_not_there_outside_development(self) -> None:
        """Logged in or not, outside development it is a page that does not exist."""
        visitor = self.client.get("/design/")
        self.client.force_login(User.objects.create_user(username="test", email="jan@example.com"))
        account_holder = self.client.get("/design/")

        assert visitor.status_code == 404
        assert account_holder.status_code == 404

    @override_settings(DEBUG=True)
    def test_a_visitor_sees_the_components_without_logging_in(self) -> None:
        response = self.client.get("/design/")

        assert response.status_code == 200
        self.assertContains(response, 'class="btn btn-primary"')
        self.assertContains(response, 'class="chip chip-overdue"')
        self.assertContains(response, 'id="specimen-confirm-dialog"')
        self.assertNotContains(response, 'id="sidebar"')

    @override_settings(DEBUG=True)
    def test_the_account_menu_is_drawn_beside_the_headers_own_under_ids_of_its_own(self) -> None:
        """Each button opens the menu its aria-controls names, so two on a page need two ids."""
        self.client.force_login(User.objects.create_user(username="test", email="jan@example.com"))

        response = self.client.get("/design/")

        self.assertContains(response, 'aria-controls="account-menu"')
        self.assertContains(response, 'id="account-menu" role="menu" hidden')
        self.assertContains(response, 'aria-controls="specimen-account-menu"')
        self.assertContains(response, 'id="specimen-account-menu" role="menu" hidden')

    @override_settings(DEBUG=True)
    def test_the_bell_is_drawn_beside_the_headers_own_under_ids_of_its_own(self) -> None:
        """The header's bell loads its list; the specimen's holds its lines already."""
        self.client.force_login(User.objects.create_user(username="test", email="jan@example.com"))

        response = self.client.get("/design/")

        self.assertContains(response, 'id="notifications-menu" role="menu" hidden')
        self.assertContains(response, 'hx-get="/notifications/"', count=1)
        self.assertContains(response, 'aria-controls="specimen-bell-menu"')
        self.assertContains(response, 'id="specimen-bell-menu" role="menu" hidden')

    @override_settings(DEBUG=True)
    def test_the_bells_list_is_drawn_in_each_state(self) -> None:
        """A line in each state, two of them new, more than three invoices overdue as one line, and
        nothing to do. Read in the specimen's year, whose dates go without it."""
        with today_is(datetime.date(2026, 11, 20)):
            response = self.client.get("/design/")

        self.assertContains(response, '<span class="chip chip-overdue shrink-0">204 days late</span>', count=2)
        self.assertContains(response, "Due 6 Nov &middot; Beispiel GmbH &middot; Sarniecki Software", count=2)
        self.assertContains(response, '<span class="block text-ink font-semibold">PIT-28 for 2025</span>', count=2)
        self.assertContains(response, '<span class="block text-ink">Invoice 202610-2 rejected by KSeF</span>', count=2)
        self.assertContains(response, "5 invoices overdue", count=1)
        self.assertContains(response, "No notifications.", count=1)

    @override_settings(DEBUG=True)
    def test_the_specimen_bell_carries_its_count_and_marks_nothing_seen(self) -> None:
        """Its two new lines on its badge; it is drawn, not opened, so it posts nowhere."""
        response = self.client.get("/design/")

        body = response.content.decode()
        self.assertContains(
            response,
            '<span id="specimen-bell-badge" class="notifications-badge"><span aria-hidden="true">2</span>'
            '<span class="sr-only">2 new</span></span>',
        )
        assert 'aria-describedby="specimen-bell-badge"' in body
        assert "hx-post" not in body.split('id="specimen-bell-button"', 1)[1].split(">", 1)[0]

    @override_settings(DEBUG=True)
    def test_one_sidebar_draws_every_state_of_an_entry(self) -> None:
        """A visitor's page has no sidebar of its own, so every mark counted is the specimen's:
        Invoices and Beispiel GmbH current, Contracts open and holding it, Admin folded, and in a
        foot of its own Admin greyed saying why."""
        response = self.client.get("/design/")

        self.assertContains(response, "nav-current", count=2)
        self.assertContains(response, "nav-holds-current", count=1)
        self.assertContains(response, 'id="specimen-contracts-list" class=')
        self.assertContains(response, 'id="specimen-admin-list" hidden')
        self.assertContains(response, '<div class="nav-item" role="link" aria-disabled="true">', count=1)
        self.assertContains(response, '<span class="reason">Requires two-factor authentication.</span>')

    @override_settings(DEBUG=True)
    def test_the_month_in_days_is_drawn_by_the_calendars_own_templates(self) -> None:
        """Each day a cell the calendar draws, carrying what its popup says, and pressing one
        books nothing: there is no address to post to."""
        response = self.client.get("/design/")
        month = response.content.decode().split('id="calendar"')[1]

        # November: six empty cells before the 1st and six after the 30th; December: one and three.
        assert month.count('<div class="h-9 w-9"></div>') == 16
        assert 'data-home-country="Poland" data-client-country="Germany"' in month
        assert 'class="day day-work day-off day-marked" data-home="Example holiday" data-booked="Booked off"' in month
        assert 'class="day day-work day-client day-past" data-client="Day of Prayer and Repentance (regional)"' in month
        assert "hx-post" not in month

    @override_settings(DEBUG=True)
    def test_the_month_in_hours_is_drawn_by_the_calendars_own_templates(self) -> None:
        """Hours up to the day before today, none on the holiday at home, March over the cap."""
        response = self.client.get("/design/")
        page = response.content.decode()

        assert 'data-hours-month="November"' in page
        assert 'aria-label="Hours on 17 November" value="9.5"' in page
        assert 'aria-label="Hours on 11 November" value=""' in page
        assert 'aria-label="Hours on 20 November" value=""' in page
        assert '<span data-strip-hours class="text-sm font-semibold figures text-red-700">172</span>' in page

    @override_settings(DEBUG=True)
    def test_the_month_after_the_contract_is_drawn_outside_it(self) -> None:
        response = self.client.get("/design/")

        self.assertContains(response, '<div class="card p-4 month-outside">')
        self.assertContains(response, "Outside of contract", count=1)

    @override_settings(DEBUG=True)
    def test_the_calendars_summary_is_drawn_with_room_left_and_over_the_limit(self) -> None:
        response = self.client.get("/design/")

        self.assertContains(response, 'id="specimen-summary"')
        self.assertContains(response, "of 40 days off left in 2026")
        self.assertContains(response, 'id="specimen-summary-over"')
        self.assertContains(response, "1.5</span>")
        self.assertContains(response, "days off more than needed in 2026")

    @override_settings(DEBUG=True)
    def test_the_dashboards_cards_are_drawn_by_its_own_template(self) -> None:
        response = self.client.get("/design/")

        self.assertContains(response, '<span class="chip chip-none">Not invoiced</span>')
        self.assertContains(response, "Invoicing off")
        self.assertNotContains(response, ">Calendar</span>")
        self.assertContains(response, "Over the limit in November")

    @override_settings(DEBUG=True)
    def test_the_info_box_says_what_to_do_after_its_icon_then_how(self) -> None:
        """The hub's intro on its own, linking to the guide, and a step's opening its card."""
        page = self.client.get("/design/").content.decode()

        boxes = page.split('<div class="info-box"><svg ')[1:]
        assert len(boxes) == 2
        assert all('<path d="M12 16v-4"/>' in box.split("</svg>")[0] for box in boxes)
        assert "</svg><div><p>Bring over your records from before November 2026.</p><p>" in boxes[0]
        assert '<a href="#notices" class="link">user guide</a>' in boxes[0]
        assert "</svg><div><p>Compare your DRAs with Work Another Day's figures.</p><p>" in boxes[1]

    @override_settings(DEBUG=True)
    def test_steps_in_any_order_mark_each_steps_own_state(self) -> None:
        """Done steps ticked, steps not done an empty circle, each saying so in words for a screen
        reader, which the marks are hidden from, an optional one saying it is optional; the one in
        hand bold and current; and a step not needed greyed, not a link, saying why under its name."""
        page = self.client.get("/design/").content.decode()
        steps = page.split('<h3 class="mt-8 text-[15px] font-semibold">Steps in any order</h3>')[1].split("</ol>")[0]

        assert steps.count('<li class="step step-done">') == 2
        assert steps.count('<li class="step step-open">') == 3
        assert steps.count('<li class="step step-skipped">') == 2
        assert steps.count('<span class="sr-only">, done</span></a>') == 2
        assert steps.count('<span class="sr-only">, not done</span></a>') == 2
        assert (
            'class="text-sm leading-7 font-semibold text-ink" aria-current="step">'
            'Check DRAs<span class="sr-only">, optional</span></a>'
        ) in steps
        assert (
            '<div class="text-sm leading-7 text-subtle" role="link" aria-disabled="true">Ryczałt paid'
            '<span class="reason leading-normal">Not needed: two ryczałt rates in 2026.</span></div>'
        ) in steps

    @override_settings(DEBUG=True)
    def test_the_hubs_rows_carry_each_steps_status(self) -> None:
        """Done, in progress with its warning under it, not started, optional with no status, and
        not needed with its reason."""
        page = _between_tags(self.client.get("/design/").content.decode())
        hub = page.split('<ul class="mt-6 card max-w-[44rem] divide-y divide-line">')[1].split("</ul>")[0]

        assert hub.count('<span class="chip chip-paid">Done</span>') == 2
        assert '<span class="chip chip-draft">In progress</span></div><p class="mt-3 notice">' in hub
        assert '<span class="chip chip-none">Not started</span>' in hub
        assert 'Check DRAs</a><span class="chip chip-quiet">Optional</span></li>' in hub
        assert '<span class="reason font-normal">Not needed: 2026 has two ryczałt rates.' in hub

    @override_settings(DEBUG=True)
    def test_a_file_read_on_the_page_sits_beside_its_button_with_the_result_under_it(self) -> None:
        page = _between_tags(self.client.get("/design/").content.decode())

        assert page.count('<div class="file-upload"><input type="file"') == 3
        assert (
            'class="file-input"><button type="button" class="btn btn-secondary">Upload</button></div>'
            '<p class="mt-3 notice notice-success">'
        ) in page
        assert '<p class="mt-3 notice notice-error">Not imported: the file is for NIP 5260001234.</p>' in page

    @override_settings(DEBUG=True)
    def test_four_long_answers_are_a_grid(self) -> None:
        self.assertContains(
            self.client.get("/design/"),
            '<div class="segmented segmented-grid" role="group" aria-labelledby="specimen-register-label">'
            '<a href="#segmented" aria-current="true">In an invoicing or accounting app</a>',
        )

    @override_settings(DEBUG=True)
    def test_the_differences_table_says_why_a_row_differs_behind_its_chip(self) -> None:
        """Closing the step's card, after its Import row: a row per difference from the specimen's
        data, each that differs with its Gap chip a button opening a panel that says why, the one
        that agrees with a plain OK chip, and a dash for a figure Work Another Day has none
        of. The table is marked as clipping, so the panel opens over the page. Read as a document,
        so where each part sits is what is checked."""
        page = document_fromstring(self.client.get("/design/").content.decode())
        upload = page.get_element_by_id("specimen-step-upload")
        table = next(each for each in page.iter("table") if each.findtext("caption") == "Differences")
        rows = table.findall("./tbody/tr")

        upload_part, table_part = _card_part(upload), _card_part(table)
        assert table_part.getparent() is upload_part.getparent(), "the table is in the step's own card"
        assert table_part.getprevious() is upload_part, "the table comes right after the Import row"
        holder = table.getparent()
        assert holder is not None
        assert holder.get("data-clips") is not None

        assert len(rows) == len(DIFFERENCES)
        for tr, row in zip(rows, DIFFERENCES, strict=True):
            month, what, theirs, ours, check = tr.findall("./td")
            buttons = check.findall(".//button")

            assert month.text_content() == f"{row['month']:%B %Y}"
            assert what.text_content() == row["what"]
            assert theirs.text_content() == f"PLN{money(row['theirs'])}"
            assert ours.text_content() == (f"PLN{money(row['ours'])}" if row["ours"] is not None else "\u2014")
            if row["details"]:
                [button] = buttons
                panel = page.get_element_by_id(button.attrib["aria-controls"])
                assert button.text_content() == "Gap"
                assert "chip-button" in button.get("class", "")
                assert button.get("aria-expanded") == "false"
                assert panel.get("hidden") is not None
                assert panel.text_content() == row["details"]
            else:
                assert not buttons
                assert check.text_content() == "OK"

    @override_settings(DEBUG=True)
    def test_the_guides_text_marks_a_glossary_term(self) -> None:
        response = self.client.get("/design/")

        self.assertContains(response, '<article class="guide mt-4 max-w-3xl" data-unmarked>')
        self.assertContains(response, 'class="term-button"')

    @override_settings(DEBUG=True)
    def test_every_term_on_it_opens_a_panel_of_its_own(self) -> None:
        panels = re.findall(r'id="([\w-]*term-\d+)"', self.client.get("/design/").content.decode())

        assert panels
        assert len(panels) == len(set(panels))

    @override_settings(DEBUG=True)
    def test_the_holiday_comparison_lists_the_calendars_own_holidays_in_a_large_dialog(self) -> None:
        """Built from the month's holidays and days off: a holiday on a weekend says so, and one
        booked off says that. Read in the specimen month's year, whose days name no year."""
        with today_is(datetime.date(*design.MONTH, design.TODAY)):
            response = self.client.get("/design/")
        page = response.content.decode()
        dialog = page.split('id="specimen-holiday-dialog" class="dialog dialog-large"')[1].split("</dialog>")[0]

        assert ">1 Nov</td>" in dialog
        assert '<span class="text-subtle">Weekend</span>' in dialog
        assert "Day of Prayer and Repentance" in dialog
        assert "Regional: Saxony" in dialog
        assert dialog.count('<span class="chip chip-quiet">Booked off</span>') == 1

    @override_settings(DEBUG=True)
    def test_an_account_holder_sees_them_in_the_shell(self) -> None:
        self.client.force_login(User.objects.create_user(username="test", email="jan@example.com"))

        response = self.client.get("/design/")

        self.assertContains(response, 'id="sidebar"')

    @override_settings(DEBUG=True)
    def test_the_refused_field_is_drawn_as_the_application_draws_one(self) -> None:
        response = self.client.get("/design/")

        self.assertContains(response, 'aria-invalid="true" aria-describedby="specimen-amount-error"')
        self.assertContains(response, ERRORS["specimen-amount"], count=2)

    @override_settings(DEBUG=True)
    def test_a_button_comes_back_with_the_message_it_stands_for(self) -> None:
        """Each specimen button posts back without logging in, and the page that comes back shows
        its message where the application puts it: a toast in the page's toast stack, a notice or
        a refusal at the head of the page. A plain visit has neither."""
        for outcome, place in [
            ("toast", "toasts"),
            ("logout", "toasts"),
            ("payment", "toasts"),
            ("notice", "head"),
            ("refuse", "head"),
        ]:
            with self.subTest(outcome):
                page = self.client.post(f"/design/?outcome={outcome}", follow=True).content.decode()

                assert OUTCOMES[outcome] in _feedback(page)[place]
                assert OUTCOMES[outcome] not in _feedback(self.client.get("/design/").content.decode())[place]

    @override_settings(DEBUG=True)
    def test_the_specimen_logs_nobody_out(self) -> None:
        """The account menu drawn for show posts its Log out back to the page."""
        response = self.client.get("/design/")
        menu = response.content.decode().split('id="specimen-account-menu"')[1].split("</form>")[0]

        assert 'action="/design/?outcome=logout"' in menu

    @override_settings(DEBUG=True)
    def test_the_page_opens_at_its_top_with_its_refused_form_unfocused(self) -> None:
        """The specimen's error summary and refused field sit inside data-unfocused, which the page's
        script passes over when it focuses a refused form."""
        page = self.client.get("/design/").content.decode()
        form = page.split('<section id="form" class="mt-10 scroll-mt-20" data-unfocused>')[1].split("</section>")[0]

        assert "data-error-summary" in form
        assert 'aria-invalid="true"' in form

    @override_settings(DEBUG=True)
    def test_the_live_toasts_keep_their_id(self) -> None:
        """The page's toast stack is found by its id; the toasts' section has one of its own."""
        page = self.client.get("/design/").content.decode()

        assert page.count('id="toasts"') == 1
        assert 'id="toast-specimens"' in page

    @override_settings(DEBUG=True)
    def test_a_day_with_nothing_to_say_is_out_of_the_tab_order(self) -> None:
        """Pressing a specimen day books nothing; one with a holiday or a booking keeps its focus
        for its popup."""
        page = self.client.get("/design/").content.decode()

        assert 'data-date="2026-11-02" class="day day-work day-past" tabindex="-1">' in page
        assert 'data-date="2026-11-11" class="day day-work day-home day-past" data-home="Independence Day">' in page
        assert "hx-post" not in page.split('id="calendar"')[1]

    @override_settings(DEBUG=True)
    def test_the_month_in_hours_shows_its_total(self) -> None:
        self.assertContains(
            self.client.get("/design/"), '<span id="month-total" class="text-sm text-muted">103 of 160 hours</span>'
        )

    @override_settings(DEBUG=True)
    def test_every_account_email_is_drawn_in_a_sandboxed_frame_with_its_text_version(self) -> None:
        """Its HTML escaped into the frame's srcdoc, so the page's stylesheet does not reach it, its
        links opening a new window, which the sandbox allows none of, so a link pressed leaves it in
        place; the invitation twice more, at a phone's width and inverted."""
        response = self.client.get("/design/")
        emails = response.content.decode().split('id="emails"')[1]

        assert emails.count("<iframe srcdoc=") == len(EMAILS) + 2
        assert emails.count(' sandbox class="block w-full ') == len(EMAILS) + 2
        assert emails.count("&lt;head&gt;\n&lt;base target=&quot;_blank&quot;&gt;") == len(EMAILS) + 2
        assert 'title="You are invited to Work Another Day at 390 pixels"' in emails
        assert 'title="You are invited to Work Another Day, inverted"' in emails
        assert emails.count("Text version") == len(EMAILS)
        assert 'srcdoc="&lt;!doctype html&gt;' in emails
        assert "<h2>Two-factor authentication turned off</h2>" in emails
        assert "Logging in now takes only your password." in emails


class ShortDateTests(TestCase):
    """The date tables and running text print: day and month, the year only when it is not this one."""

    def test_this_years_date_has_no_year(self) -> None:
        with today_is(datetime.date(2026, 11, 20)):
            assert short_date(datetime.date(2026, 11, 11)) == "11 Nov"

    def test_another_years_date_has_its_year(self) -> None:
        with today_is(datetime.date(2026, 11, 20)):
            assert short_date(datetime.date(2027, 1, 1)) == "1 Jan 2027"


def _feedback(page: str) -> dict[str, str]:
    """Where a page shows what was done: its toast stack, and the notices at its head (between its
    title and the sections' links)."""
    return {
        "toasts": page.split('<div id="toasts" class="toasts">')[1].split("<template", maxsplit=1)[0],
        "head": page.split(">Design</h1>")[1].split('<nav class="mt-4', maxsplit=1)[0],
    }


def _between_tags(page: str) -> str:
    """A page with the whitespace between its tags taken out, so what follows what is read whatever
    the template's indentation."""
    return re.sub(r">\s+<", "><", page)


def _card_part(element: HtmlElement) -> HtmlElement:
    """The child of the card holding `element` that `element` sits in."""
    while (parent := element.getparent()) is not None and parent.get("class") != "card":
        element = parent

    return element
