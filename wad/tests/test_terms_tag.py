import datetime
import decimal

from django.contrib.auth.models import User
from django.template import Context, Template
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from lxml.html import fragment_fromstring

from wad.models import Purchase
from wad.tests.clock import today_is
from wad.tests.factories import make_buyer, make_contract, make_seller, store_invoice
from wad.tests.pages import marked_terms, unmarked


class TermsTagTests(SimpleTestCase):
    """{% terms %}: the glossary's terms marked in a page's text, as the guide's chapters mark them."""

    def test_the_text_is_kept_and_each_term_marked_at_its_first_use(self) -> None:
        """A variable's text is read as it says, escaped once."""
        page = Template("{% load terms %}<p>{% terms %}{{ text }} The NIP again.{% endterms %}</p>").render(
            Context({"text": "Your NIP & REGON's <fields>."})
        )
        paragraph = fragment_fromstring(page)
        marked = [term.text for term in paragraph.find_class("term-written")]
        for panel in paragraph.find_class("term-panel"):
            panel.drop_tree()

        assert marked == ["NIP", "REGON"]
        assert paragraph.text_content() == "Your NIP & REGON's <fields>. The NIP again."
        assert "&lt;fields&gt;" in page

    def _marked(self, content: str) -> list[str | None]:
        """The terms marked in the content, in order, its text checked to be written as it was."""
        page = Template("{% load terms %}{% terms %}" + content + "{% endterms %}").render(Context())
        assert unmarked(page) == content

        return [term.text for term in fragment_fromstring(f"<div>{page}</div>").find_class("term-written")]

    def test_the_terms_in_the_text_of_markup_are_marked(self) -> None:
        """In a heading, a table's heading and a label naming its field too."""
        assert self._marked(
            '<h2>DRA</h2><table><tr><th>Przychód</th></tr></table><label for="nip">NIP *</label><p><b>ZUS</b>, DRA</p>'
        ) == ["DRA", "Przychód", "NIP", "ZUS"]

    def test_the_social_contributions_are_marked_by_their_short_name(self) -> None:
        """As the tax pages head a column with them, beside the funds."""
        assert self._marked("<table><tr><th>Społ. + FP + FS</th></tr></table>") == ["Społ.", "FP", "FS"]

    def test_what_cannot_hold_a_button_or_is_not_prose_is_left_as_written(self) -> None:
        for content in (
            '<a href="/x/">NIP</a>',
            '<button type="button"><span>NIP</span></button>',
            '<div role="link">NIP</div>',
            "<details><summary>NIP</summary></details>",
            '<select name="x"><option>NIP</option></select>',
            '<span class="hint"><span class="hint-panel">NIP</span></span>',
            '<div class="explainer"><div class="explainer-panel">NIP</div></div>',
            '<p class="field-error"><span>NIP</span></p>',
            '<span class="figures">/TI/N123/OKR/</span>',
            '<table><caption class="sr-only">Składki</caption></table>',
            '<span aria-hidden="true">NIP</span>',
            "<div data-unmarked><p>NIP</p></div>",
            "<script>if (a < b && c) ZUS();</script>",
        ):
            with self.subTest(content=content):
                assert self._marked(content) == []

    def test_a_label_naming_no_field_is_marked_after_the_field_it_holds(self) -> None:
        """Before it, the term's button would be taken for the field."""
        assert self._marked('<label><input type="checkbox">Chorobowe</label>') == ["Chorobowe"]
        assert self._marked('<label>NIP <input name="nip"></label>') == []

    def test_each_card_and_dialog_marks_its_terms_afresh(self) -> None:
        """What is around a card goes on after it as if the card were not there."""
        assert self._marked(
            '<p>NIP</p><div class="p-5 card"><p>NIP, DRA</p><p>NIP</p></div><p>NIP, DRA</p><dialog>NIP</dialog>'
        ) == ["NIP", "NIP", "DRA", "DRA", "NIP"]

    def test_a_term_is_found_across_the_references_in_it_which_stay_as_written(self) -> None:
        page = Template(
            "{% load terms %}<p>{% terms %}R&amp;D, ulga&nbsp;na&nbsp;start &middot; &oacute;NIP{% endterms %}</p>"
        )
        page = page.render(Context())

        paragraph = fragment_fromstring(page)
        assert [term.text for term in paragraph.find_class("term-written")] == ["ulga\xa0na\xa0start"]
        assert page.startswith("<p>R&amp;D, <span")
        assert page.endswith(" &middot; &oacute;NIP</p>")

    def test_a_tag_inside_another_marks_its_own_text_afresh(self) -> None:
        """The outer one leaves the inner one's text as it is, and does not mark its terms after it."""
        page = Template(
            "{% load terms %}<div>{% terms %}<p>NIP</p>"
            "<p>{% terms %}NIP, DRA{% endterms %}</p><p>DRA</p>{% endterms %}</div>"
        ).render(Context())

        assert marked_terms(page) == ["NIP", "NIP", "DRA"]

    def test_nothing_is_marked_when_told_not_to(self) -> None:
        page = Template("{% load terms %}{% terms when=shown %}<p>NIP</p>{% endterms %}")

        assert page.render(Context({"shown": []})) == "<p>NIP</p>"

    def test_a_part_drawn_alone_names_its_panels_by_its_prefix(self) -> None:
        page = Template('{% load terms %}<p>{% terms prefix="law-" %}NIP{% endterms %}</p>').render(Context())

        assert fragment_fromstring(page).find_class("term-panel")[0].get("id") == "law-term-1"

    def test_a_block_inside_it_is_filled_by_the_template_extending_it(self) -> None:
        base = Template("{% load terms %}<div>{% terms %}{% block info %}{% endblock %}{% endterms %}</div>")
        page = Template("{% extends base %}{% block info %}<p>The NIP.</p>{% endblock %}").render(
            Context({"base": base})
        )

        assert marked_terms(page) == ["NIP"]

    def test_a_term_named_in_skip_is_left_as_written(self) -> None:
        """In any of its forms, the other terms marked as ever."""
        page = Template('{% load terms %}<p>{% terms skip="VAT" %}{{ text }}{% endterms %}</p>').render(
            Context({"text": "39 zł + VAT, for a VAT-exempt NIP."})
        )
        paragraph = fragment_fromstring(page)

        assert [term.text for term in paragraph.find_class("term-written")] == ["NIP"]

    def test_every_panel_on_a_page_has_an_id_of_its_own(self) -> None:
        """Numbered across the page, an included template's blocks too, however often it is included."""
        partial = Template("{% load terms %}{% terms %}NIP{% endterms %}")
        page = Template(
            "{% load terms %}<div>{% terms %}NIP{% endterms %}{% include partial %}{% include partial only %}</div>"
        ).render(Context({"partial": partial}))

        panels = fragment_fromstring(page).find_class("term-panel")
        assert [panel.get("id") for panel in panels] == ["term-1", "term-2", "term-3"]

    def test_each_render_numbers_its_panels_afresh(self) -> None:
        """Two pages drawn with one context each start from one, so a page's ids are the same however
        often it is drawn."""
        page = Template("{% load terms %}<p>{% terms %}NIP{% endterms %}</p>")
        context = Context()

        renders = [page.render(context), page.render(context)]

        assert all('id="term-1"' in render for render in renders)


class MarkedPagesTests(TestCase):
    """The pages whose terms the base template marks (wad/base.html), and the parts drawn alone."""

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="test", email="jan@example.com")
        self.client.force_login(self.user)

    def _marked(self, url: str, query: dict[str, str] | None = None) -> list[str]:
        return marked_terms(self.client.get(url, query).as_drawn)  # ty: ignore[missing-attribute]

    def test_a_forms_labels_are_marked(self) -> None:
        marked = self._marked(reverse("seller_create"))

        assert {"NIP", "KSeF", "REGON", "PESEL", "Ulga na start", "Preferencyjne składki", "Chorobowe"} <= set(marked)

    def test_a_tables_headings_are_marked(self) -> None:
        make_seller(self.user, country="PL")

        assert self._marked(reverse("seller_list")) == ["NIP", "KSeF"]

    def test_us_in_a_name_is_the_country(self) -> None:
        """Where the glossary has it as the tax office."""
        seller = make_seller(self.user)
        seller.name = "Acme US"
        seller.save()

        assert "US" not in self._marked(reverse("seller_edit", args=[seller.pk]))
        assert "US" not in self._marked(reverse("seller_list"))

    def test_a_name_someone_typed_is_left_as_written(self) -> None:
        """RSA, in the glossary a ZUS report, in the name of everything that has one."""
        seller = make_seller(self.user, country="PL")
        seller.name = "RSA Software"
        seller.nip = "5206611611"
        seller.business_started_on = datetime.date(2025, 1, 1)
        seller.taxes_enabled = True
        seller.vat_registered_from = datetime.date(2025, 1, 1)
        seller.save()
        buyer = make_buyer(self.user)
        buyer.name = "RSA Example"
        buyer.save()
        contract = make_contract(
            self.user,
            seller=seller,
            buyer=buyer,
            name="RSA support",
            start_date=datetime.date(2026, 1, 1),
            end_date=datetime.date(2026, 12, 31),
        )
        store_invoice(contract, month=datetime.date(2026, 1, 1))
        purchase = Purchase.objects.create(
            seller=seller,
            supplier_name="RSA Hosting",
            supplier_country="DE",
            invoice_number="1",
            invoice_date=datetime.date(2026, 1, 5),
            service_end=datetime.date(2026, 1, 5),
            currency="EUR",
            amount=decimal.Decimal(10),
            deduct=True,
        )
        year = {"pk": seller.pk, "year": 2026}

        with today_is(datetime.date(2026, 2, 5)):
            for url in (
                reverse("index"),
                reverse("seller_list"),
                reverse("seller_edit", args=[seller.pk]),
                reverse("buyer_list"),
                reverse("buyer_edit", args=[buyer.pk]),
                reverse("contract_list"),
                reverse("calendar", args=[contract.pk]),
                reverse("contract_settings", args=[contract.pk]),
                reverse("invoices"),
                reverse("obligations", kwargs=year),
                reverse("month", kwargs={**year, "month": 1}),
                reverse("purchase_list", kwargs=year),
                reverse("purchase_edit", args=[purchase.pk]),
                reverse("register_entry_create", args=[seller.pk]),
                reverse("vat_month", kwargs={**year, "month": 1}),
            ):
                with self.subTest(url=url):
                    response = self.client.get(url)

                    assert "RSA" in response.content.decode()
                    assert "RSA" not in marked_terms(response.as_drawn)  # ty: ignore[missing-attribute]

    def test_an_invoice_is_left_as_it_prints(self) -> None:
        contract = make_contract(
            self.user, seller_country="PL", start_date=datetime.date(2026, 1, 1), end_date=datetime.date(2026, 12, 31)
        )
        invoice = store_invoice(contract, month=datetime.date(2026, 1, 1))
        page = self.client.get(reverse("invoice_detail", args=[invoice.pk])).as_drawn  # ty: ignore[missing-attribute]

        document = page[page.index('<article class="invoice-page') : page.index("</article>")]
        assert marked_terms(page)
        assert not marked_terms(document)

    def test_each_step_of_setup_marks_its_terms(self) -> None:
        """Once in each, but the question on ulga na start, asked in one of two ways."""
        marked = self._marked(reverse("setup"))

        assert {"NIP", "KSeF", "Ryczałt"} <= set(marked)
        assert marked.count("ulga na start") == 2
        assert "ZUS" in marked

    def test_setups_reliefs_name_their_panels_apart_from_the_pages(self) -> None:
        """Drawn alone as the answers change, without ulga na start, which the question marks."""
        page = self.client.get(
            reverse("setup_reliefs"),
            {"business_started_on": "2026-01-01", "ulga_na_start": "1", "preferential_contributions": "1"},
        ).content.decode()

        assert marked_terms(page) == ["Preferencyjne składki", "Pełne składki"]
        assert 'id="relief-term-1"' in page
