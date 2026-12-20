"""The demo (WAD_DEMO): an instance behind the fakes that every page says is the demo.

Its visitors share one instance, so /fake/, which acts on the whole of it, is not served. Its
invoices are held by the fake KSeF, so nothing points at the Ministry's site to verify them, but
for one sent with a real KSeF token, which goes to KSeF's test environment. Every one of them says
it is the demo's. Where a page states a fact about production, the demo's says its own. What the
switch turns on and refuses at startup is in test_settings.py.
"""

from __future__ import annotations

import datetime
import json
import re
from unittest import mock

from django.contrib.auth.models import User
from django.template.loader import render_to_string
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from wad.documents import invoice_html
from wad.fakes import gateway as fake_gateway
from wad.fakes.ksef import Ksef, Outcome
from wad.ksef import sending
from wad.models import Buyer, Invoice, Seller
from wad.tests.factories import make_contract, make_seller, seal_token
from wad.tests.ksef import sent
from wad.tests.test_fakes import NIP, SwitchedOnTestCase

BAND = "For testing only. Never enter any real data."
MARK = '<span class="demo-mark">Demo</span>'

# In the format of a token KSeF generated; the secret is made up.
GENERATED_TOKEN = f"20261126-EC-1A2B3C4D5E-6F7A8B9C0D-48|nip-{NIP}|exp-20270224|{'0a' * 32}"

# Where every verification link points, whichever KSeF it is addressed to.
MINISTRY_SITE = "ksef.mf.gov.pl"

# What the dashboard of an account on the demo starts with.
DASHBOARD_NOTE = "Try booking days off"

# The mark across the top of the demo's invoices, in the document and so in the PDF.
DOCUMENT_MARK = 'id="not-an-invoice-mark"'


@override_settings(DEMO=True)
class DemoTests(SwitchedOnTestCase):
    """An account on the demo, with a seller and its draft for last month."""

    def _send(self) -> str:
        """Send the draft to the fake KSeF and see it accepted, and return the reference it was filed under."""
        self.client.post(reverse("invoice_send_stored", kwargs={"pk": self.record.pk}))
        self.client.get(reverse("invoice_status", kwargs={"pk": self.record.pk}))
        self.record.refresh_from_db()

        return self.ksef.invoices()[0].reference

    def test_the_fakes_page_is_not_served(self) -> None:
        """Moving the clock or choosing the next answer from it would do so for every visitor."""
        reference = self._send()
        gateway = fake_gateway.Gateway(self.path)

        responses = [
            self.client.get(reverse("fakes")),
            self.client.post(reverse("fake_clock_advance"), {"day": "2099-01-01"}),
            self.client.post(reverse("fake_ksef_next"), {"outcome": "refuse"}),
            self.client.post(reverse("fake_ksef_settle", kwargs={"reference": reference}), {"outcome": "refuse"}),
            self.client.get(reverse("fake_ksef_xml", kwargs={"reference": reference})),
            self.client.post(reverse("fake_gateway_next"), {"outcome": "refuse"}),
            self.client.post(reverse("fake_gateway_settle", kwargs={"reference": "any"}), {"outcome": "refuse"}),
            self.client.get(reverse("fake_gateway_xml", kwargs={"reference": "any"})),
        ]

        assert [response.status_code for response in responses] == [404] * 8
        assert self.ksef.next().outcome == Outcome.ACCEPT
        assert gateway.next() == fake_gateway.Outcome.ACCEPT

    def test_an_accepted_invoice_carries_its_ksef_number_and_no_way_to_verify_it(self) -> None:
        """On its page, in the document the PDF is drawn from, and in what the page polls for."""
        self._send()

        page = self.client.get(reverse("invoice_detail", kwargs={"pk": self.record.pk})).content.decode()
        document = invoice_html(self.record)
        status = self.client.get(reverse("invoice_status", kwargs={"pk": self.record.pk})).json()

        assert self.record.state == Invoice.State.ACCEPTED
        for shown in (page, document):
            assert self.record.ksef_number in shown
            assert "Verify this invoice" not in shown
            assert MINISTRY_SITE not in shown
        assert status["verification_url"] == ""

    def test_an_accepted_rehearsal_reports_no_link_to_verify_it(self) -> None:
        """The fake KSeF took it in place of KSeF demo, whose site has never seen it."""
        url = reverse("invoice_rehearse_stored", kwargs={"pk": self.record.pk})

        rehearsal = self.client.post(url, data=json.dumps({"ksef_token": "any"}), content_type="application/json")

        assert rehearsal.json()["accepted"]
        assert rehearsal.json()["verification_url"] == ""

    def test_off_the_demo_the_same_invoice_carries_the_link(self) -> None:
        """So what the tests above find missing is the demo's doing."""
        self._send()

        with override_settings(DEMO=False):
            document = invoice_html(self.record)

        assert "Verify this invoice" in document
        assert MINISTRY_SITE in document

    def test_an_accepted_invoice_says_it_is_the_demo_s(self) -> None:
        """Across its top, in the document its PDF is drawn from: its KSeF number is the fake's."""
        self._send()

        document = invoice_html(self.record)
        mark = document[document.index(DOCUMENT_MARK) :]

        assert self.record.state == Invoice.State.ACCEPTED
        assert mark.index(">Demo<") < mark.index("This is not an invoice.") < mark.index(self.record.number)

    def test_a_draft_says_it_is_not_issued(self) -> None:
        """Which says more than Demo would: one mark, not two."""
        document = invoice_html(self.record)

        assert document.count(DOCUMENT_MARK) == 1
        assert "Not issued" in document
        assert ">Demo<" not in document

    def test_off_the_demo_an_accepted_invoice_has_no_mark(self) -> None:
        self._send()

        with override_settings(DEMO=False):
            document = invoice_html(self.record)

        assert DOCUMENT_MARK not in document

    def test_a_draft_offers_no_rehearsal(self) -> None:
        """Send reaches KSeF's test environment with a real token, so a second KSeF button would only confuse."""
        url = reverse("invoice_detail", kwargs={"pk": self.record.pk})

        page = self.client.get(url).content.decode()
        with override_settings(DEMO=False):
            elsewhere = self.client.get(url).content.decode()

        assert "Send to KSeF" in page
        assert "Test in KSeF demo" not in page
        assert "data-rehearsal" not in page
        assert "Test in KSeF demo" in elsewhere

    def test_the_dashboard_says_what_to_try(self) -> None:
        """And how to see the invoices in KSeF's test environment: the seller's NIP, and where its token goes."""
        seller = Seller.objects.get(user=self.owner)

        page = " ".join(self.client.get(reverse("index")).content.decode().split()).replace("&#x27;", "'")
        with override_settings(DEMO=False):
            elsewhere = self.client.get(reverse("index")).content.decode()

        assert DASHBOARD_NOTE in page
        assert "JPK_EWP" in page
        assert (
            "To see your invoices in KSeF's test environment, log in at "
            '<a href="https://ap-test.ksef.mf.gov.pl/" target="_blank" rel="noopener" class="link">'
            f"ap-test.ksef.mf.gov.pl</a> with test authentication for NIP {NIP}, generate a token, and enter it on "
            f'<a href="{reverse("seller_edit", kwargs={"pk": seller.pk})}" class="link">Sarniecki Software</a>. '
            "Anyone who logs in there with that NIP can see them."
        ) in page
        assert "Dashboard" in elsewhere
        assert DASHBOARD_NOTE not in elsewhere
        assert "ap-test.ksef.mf.gov.pl" not in elsewhere

    def test_the_dashboard_names_the_sample_contract_s_seller(self) -> None:
        """Not another seller the visitor added, whose token the sample contract would not send
        with, though its name comes first and its contract started earlier."""
        acme = Seller.objects.create(user=self.owner, name="Acme", address="Warszawa", country="PL", nip="1234563218")
        make_contract(
            self.owner,
            name="Backdated",
            start_date=datetime.date(2019, 1, 1),
            end_date=datetime.date(2030, 12, 31),
            seller=acme,
            buyer=Buyer.objects.get(user=self.owner),
        )

        page = self.client.get(reverse("index")).content.decode()

        assert f"for NIP {NIP}," in page
        assert "1234563218" not in page

    def test_the_dashboard_names_the_seller_the_sample_contract_is_moved_to(self) -> None:
        """Its next invoice is drawn up for that seller, so the token goes there."""
        acme = Seller.objects.create(user=self.owner, name="Acme", address="Warszawa", country="PL", nip="1234563218")
        self.record.contract.seller = acme
        self.record.contract.save()

        page = self.client.get(reverse("index")).content.decode()

        assert "for NIP 1234563218," in page
        assert NIP not in page

    def test_the_dashboard_names_no_other_seller_once_the_sample_one_has_no_nip(self) -> None:
        """Its contract still sends as the sample seller, which a token for another NIP cannot open."""
        Seller.objects.filter(user=self.owner).update(nip="")
        Seller.objects.create(user=self.owner, name="Acme", address="Warszawa", country="PL", nip="1234563218")

        page = self.client.get(reverse("index")).content.decode()

        assert DASHBOARD_NOTE in page
        assert "ap-test.ksef.mf.gov.pl" not in page
        assert "1234563218" not in page

    def test_the_seller_s_token_hint_says_where_a_real_token_comes_from(self) -> None:
        """Any token works, and one from KSeF's test environment sends there. Off the demo it links
        to the KSeF the instance sends to, to generate a token there."""
        url = reverse("seller_edit", kwargs={"pk": Seller.objects.get(user=self.owner).pk})

        page = self.client.get(url).content.decode()
        with override_settings(DEMO=False, KSEF_ENVIRONMENT="PRODUCTION"):
            elsewhere = self.client.get(url).content.decode()

        assert 'Any token works on the demo. A token from <a href="https://ap-test.ksef.mf.gov.pl/"' in page
        assert ">KSeF test</a> sends invoices there." in page
        assert "Any token works on the demo." not in elsewhere
        assert "ap-test.ksef.mf.gov.pl" not in elsewhere
        assert "https://ap.ksef.mf.gov.pl/" in elsewhere


@override_settings(DEMO=True)
class RealTokenTests(SwitchedOnTestCase):
    """A seller on the demo whose token KSeF's test environment generated, which sends there.

    What the demo opens as KSeF's test environment is a second fake KSeF here, so it can be told
    apart from the demo's own and nothing leaves the machine.
    """

    def setUp(self) -> None:
        super().setUp()

        self.test_environment = Ksef(self.path.parent / "ksef-test.sqlite3")
        self.opened = self.enterContext(
            mock.patch(
                "wad.ksef.sending.Client",
                side_effect=lambda environment: self.test_environment.client(environment.name),
            )
        )
        self.seller = Seller.objects.get(user=self.owner)
        seal_token(self.seller, GENERATED_TOKEN, self.data_key)

    def _send(self) -> None:
        """Send the draft, and ask about it as its page does once it is back."""
        self.client.post(reverse("invoice_send_stored", kwargs={"pk": self.record.pk}))
        self.client.get(reverse("invoice_status", kwargs={"pk": self.record.pk}))
        self.record.refresh_from_db()

    def test_an_invoice_goes_to_ksef_s_test_environment(self) -> None:
        """With the seller's token, and its answers are that environment's."""
        self._send()

        received = self.test_environment.invoices()
        assert self.opened.call_args.kwargs["environment"].name == "TEST"
        assert self.ksef.invoices() == []
        assert len(received) == 1
        assert sent(self.test_environment) == bytes(self.record.xml)  # ty: ignore[invalid-argument-type]
        assert self.record.demo_real_ksef
        assert self.record.state == Invoice.State.ACCEPTED
        assert self.record.ksef_number == received[0].ksef_number
        assert self.record.upo

    def test_an_accepted_invoice_links_to_ksef_s_test_environment(self) -> None:
        """Where it can be read, in what its page polls for and in the document its PDF is drawn from."""
        self._send()

        status = self.client.get(reverse("invoice_status", kwargs={"pk": self.record.pk})).json()
        document = invoice_html(self.record)

        assert status["verification_url"].startswith(f"https://qr-test.ksef.mf.gov.pl/invoice/{NIP}/")
        assert "Verify this invoice" in document
        assert status["verification_url"] in document

    def test_a_token_ksef_refuses_shows_its_refusal(self) -> None:
        """Not tried again with the fake: the invoice is a draft again, with what KSeF said."""
        self.test_environment.answer_next(Outcome.REFUSE_TOKEN)

        self._send()

        assert self.record.state == Invoice.State.DRAFT
        assert "The token was refused." in self.record.error
        assert self.ksef.sessions() == []
        assert self.test_environment.invoices() == []

    def test_an_invoice_in_flight_is_asked_about_where_it_went(self) -> None:
        """Even once the seller's token is one for the fake: one KSeF holds the invoice all its life."""
        self.test_environment.answer_next(Outcome.PROCESS)
        self._send()
        seal_token(self.seller, "any-token", self.data_key)

        self.client.get(reverse("invoice_status", kwargs={"pk": self.record.pk}))
        self.record.refresh_from_db()
        processing = self.record.state
        self.test_environment.settle(self.test_environment.invoices()[0].reference, accepted=True)
        self.client.get(reverse("invoice_status", kwargs={"pk": self.record.pk}))
        self.record.refresh_from_db()

        assert processing == Invoice.State.SENDING
        assert self.record.state == Invoice.State.ACCEPTED
        assert self.record.ksef_number == self.test_environment.invoices()[0].ksef_number
        assert self.ksef.sessions() == []

    def test_a_correction_goes_where_the_invoice_it_corrects_went(self) -> None:
        """One KSeF's test environment accepted is corrected there, though the token is not a real one now."""
        self._send()

        correction = self._correction()
        sending.send(correction, "any-token")

        assert correction.demo_real_ksef
        assert len(self.test_environment.invoices()) == 2
        assert self.ksef.sessions() == []

    def test_a_correction_of_what_the_fake_accepted_goes_to_the_fake(self) -> None:
        """Though the token is real now: KSeF's test environment never saw the invoice it corrects."""
        seal_token(self.seller, "any-token", self.data_key)
        self._send()

        correction = self._correction()
        sending.send(correction, GENERATED_TOKEN)

        assert not correction.demo_real_ksef
        assert len(self.ksef.invoices()) == 2
        assert self.test_environment.sessions() == []

    def _correction(self) -> Invoice:
        """A draft correcting the accepted invoice, ready to send."""
        correction = Invoice.objects.get(pk=self.record.pk)
        correction.pk = None  # ty: ignore[invalid-assignment]
        correction.number = f"{self.record.number}-KOR"
        correction.corrects = self.record
        correction.correction_reason = "Wrong rate."
        correction.correction_cause = Invoice.CorrectionCause.MISTAKE
        correction.state = Invoice.State.DRAFT
        correction.xml = None
        correction.xml_sha256 = ""
        correction.ksef_number = ""
        correction.demo_real_ksef = False
        correction.save()
        for line in self.record.lines.all():
            line.pk = None  # ty: ignore[invalid-assignment]
            line.invoice = correction
            line.save()

        return correction

    @override_settings(DEMO=False)
    def test_off_the_demo_the_fakes_take_a_real_token_too(self) -> None:
        """A local instance behind the fakes sends nowhere else."""
        self._send()

        assert not self.record.demo_real_ksef
        assert len(self.ksef.invoices()) == 1
        assert self.test_environment.invoices() == []
        self.opened.assert_not_called()


class KsefTokenTests(SimpleTestCase):
    """What the demo takes for a token KSeF generated (`sending.KSEF_TOKEN`)."""

    def test_one_with_an_expiry_is_one(self) -> None:
        assert sending.KSEF_TOKEN.match(GENERATED_TOKEN)

    def test_one_without_an_expiry_is_one(self) -> None:
        assert sending.KSEF_TOKEN.match(f"20251010-EC-1A2B3C4D5E-6F7A8B9C0D-12|nip-{NIP}|{'0a' * 32}")

    def test_anything_else_is_not(self) -> None:
        """The seed's token, any other typed in, a reference number alone, and a generated token not at the start."""
        for token in (
            "fake-ksef-token",
            "any-token",
            "",
            "20261126-EC-1A2B3C4D5E-6F7A8B9C0D-48",
            f"x{GENERATED_TOKEN}",
        ):
            assert not sending.KSEF_TOKEN.match(token), token


class DemoFactsTests(TestCase):
    """The public pages that state facts about production, each saying the demo's own on the demo."""

    def _pages(self, url_name: str, **kwargs: str) -> tuple[str, str]:
        """The page on the demo, and elsewhere."""
        url = reverse(url_name, kwargs=kwargs)

        with override_settings(DEMO=True):
            demo = self.client.get(url).content.decode()
        elsewhere = self.client.get(url).content.decode()

        return demo, elsewhere

    def test_the_guide_sends_nobody_to_the_ministry_to_file_on_the_demo(self) -> None:
        """Klient JPK_WEB would file the demo's JPK_EWP with the Ministry."""
        demo, elsewhere = self._pages("guide_chapter", name="taxes")

        assert "On the demo, any przychód works." in demo
        assert "JPK_WEB" not in demo
        assert "On the demo" not in elsewhere
        assert "JPK_WEB" in elsewhere

    def test_the_guide_says_where_a_token_sends_on_the_demo(self) -> None:
        """Before the steps that generate a production one: any token works, and one from KSeF's
        test environment sends there. Rehearsals, not offered on the demo, are left out."""
        demo, elsewhere = self._pages("guide_chapter", name="ksef")
        sending = "On the demo, your seller already has a token, and any token works."

        assert demo.index(sending) < demo.index("https://ap-test.ksef.mf.gov.pl/") < demo.index("Log in to")
        assert "with test authentication for your seller" in demo
        assert "Trying it out" not in demo
        assert "ap-demo.ksef.mf.gov.pl" not in demo
        assert "On the demo" not in elsewhere
        assert "ap-test.ksef.mf.gov.pl" not in elsewhere
        assert "Trying it out" in elsewhere
        assert "ap-demo.ksef.mf.gov.pl" in elsewhere
        assert "on-demo" not in demo + elsewhere

    def test_the_guide_claims_no_backups_or_submissions_on_the_demo(self) -> None:
        """The account chapter's deleting and privacy sections: on the
        demo only what was sent to KSeF's test environment reaches anyone else, and stays there.
        Matched around the terms the glossary links, which split the sentences in the page."""
        demo, elsewhere = self._pages("guide_chapter", name="account")
        production = [
            "Invoices sent to",
            "for five years from the end of the year",
            "Ministry of Finance: what you send them.",
            "A buyer: the invoices emailed to them.",
        ]

        for fact in production:
            assert fact not in demo, fact
            assert fact in elsewhere, fact
        assert "Other accounts cannot see your records." in demo
        assert "test environment stays there." in demo
        assert "test environment with your seller" in demo
        assert "test environment" not in elsewhere


class BandTests(TestCase):
    """The demo's mark beside the logo on every page of the demo, and the band under the header,
    saying it is for testing only, with no real data, on its dashboard."""

    def test_every_page_of_the_demo_carries_the_mark_and_the_dashboard_the_band(self) -> None:
        """For a visitor and for an account alike, the setup wizard of an account with nothing in it
        and the dashboard of one with a seller and no contract among them."""
        empty = User.objects.create_user(username="empty@example.com", email="empty@example.com")
        seller_only = User.objects.create_user(username="seller@example.com", email="seller@example.com")
        make_seller(seller_only, "PL")
        working = User.objects.create_user(username="working@example.com", email="working@example.com")
        make_contract(working, start_date=datetime.date(2026, 1, 1), end_date=datetime.date(2026, 12, 31))

        with override_settings(DEMO=True):
            pages = {
                name: self.client.get(reverse(name)).content.decode()
                for name in ("account_signup", "guide", "account_login")
            }
            self.client.force_login(empty)
            pages["setup"] = self.client.get(reverse("index"), follow=True).content.decode()
            pages["settings"] = self.client.get(reverse("settings")).content.decode()
            self.client.force_login(seller_only)
            pages["welcome"] = self.client.get(reverse("index")).content.decode()
            self.client.force_login(working)
            pages["dashboard"] = self.client.get(reverse("index")).content.decode()

        for name, page in pages.items():
            with self.subTest(page=name):
                assert MARK in page
                assert (BAND in page) == (name in {"setup", "welcome", "dashboard"})

    def test_the_logo_s_link_still_reads_as_the_name(self) -> None:
        """The mark follows the link rather than sitting in it. On a phone the name gives way to the
        mark, kept for a screen reader."""
        with override_settings(DEMO=True):
            page = self.client.get(reverse("guide")).content.decode()

        assert re.search(rf'<span class="max-sm:sr-only">Work Another Day</span></a>\s*{MARK}', page)

    def test_the_drawer_always_gives_the_name_way_to_the_mark(self) -> None:
        """The drawer is a phone's, and too narrow for the name, the mark and its close button."""
        user = User.objects.create_user(username="working@example.com", email="working@example.com")
        self.client.force_login(user)

        with override_settings(DEMO=True):
            page = self.client.get(reverse("settings")).content.decode()
        drawer = page[page.index('id="sidebar"') : page.index("</aside>")]

        assert re.search(rf'<span class="sr-only">Work Another Day</span></a>\s*{MARK}', drawer)

    def test_a_page_drawn_without_a_request_carries_the_mark(self) -> None:
        """A server error's page is drawn with no context at all, and still says it is the demo."""
        with override_settings(DEMO=True):
            page = render_to_string("500.html")

        assert MARK in page

    def test_an_instance_that_is_not_the_demo_has_neither(self) -> None:
        user = User.objects.create_user(username="working@example.com", email="working@example.com")
        make_contract(user, start_date=datetime.date(2026, 1, 1), end_date=datetime.date(2026, 12, 31))
        self.client.force_login(user)

        page = self.client.get(reverse("index")).content.decode()

        assert "demo-mark" not in page
        assert "demo-band" not in page
        assert "<span>Work Another Day</span></a>" in page
